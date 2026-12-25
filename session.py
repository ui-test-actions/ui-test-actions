"""Run the UI API and publish its session endpoint."""

import gzip
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import secrets
import select
import socket
import ssl
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlsplit

from automation import Automation, CACHE_SIZE, HARNESS_REVISION, LEDGER_SIZE, REQUEST_ID_LIMIT, error_result
from contract import COMMANDS, CommandError, REQUEST_ID, validate
from exchange import Exchange
from lease import HoldLease
from live import FRAME_TYPE, LiveStream, webp_available, ws_accept_key
from transports import prepare_transport


TARGET_OS = {"linux": "Linux", "windows": "Windows", "macos": "Darwin", "android": "Linux", "ios": "Darwin"}
ROOT = Path(__file__).resolve().parent
# How soon a client may retry after `session_busy`; clients keep retrying while the running action lasts (#50).
BUSY_RETRY_AFTER_MS = 500


def _missing_requirements(requirements):
    """Return requirements not already satisfied at the exact pinned version in this interpreter."""
    import importlib.metadata

    missing = []
    for req in requirements:
        spec = str(req).strip()
        if not spec:
            continue
        match = re.fullmatch(r"([A-Za-z0-9._-]+)(?:==([^\s;]+))?", spec)
        if not match:
            missing.append(spec)
            continue
        pkg_name, pinned = match.group(1), match.group(2)
        try:
            installed = importlib.metadata.version(pkg_name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(spec)
            continue
        if pinned is not None and installed != pinned:
            missing.append(spec)
    return missing


def pip_install(*requirements, timeout=180):
    """Installs requirements into this interpreter and makes them importable in this process.

    Short-circuits immediately when all pinned requirements are already installed, avoiding
    redundant pip subprocess startup on cached or pre-provisioned runners.
    Without a writable site-packages (a system python3), pip installs into the user site. When that directory did
    not exist at interpreter start, site left it off sys.path, so the import right after the install failed
    (x86sim track run 48527019502: Pillow installed, then `No module named 'PIL'`)."""
    missing = _missing_requirements(requirements)
    if not missing:
        return
    run(sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *missing, timeout=timeout)
    import importlib
    import site

    user_site = site.getusersitepackages()
    if site.ENABLE_USER_SITE and os.path.isdir(user_site) and user_site not in sys.path:
        site.addsitedir(user_site)
    importlib.invalidate_caches()


def run(*args, timeout=20, **kwargs):
    return subprocess.run(args, check=True, timeout=timeout, **kwargs)


def duration_setting(name, low, high):
    value = int(os.environ[name])
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def setup_desktop(target, processes):
    if target == "linux":
        import select
        packages = ("xvfb", "xauth", "xdotool", "xclip", "openbox", "wmctrl",
                    "python3-pyatspi", "at-spi2-core", "dbus-x11")
        installed = subprocess.run(
            ["dpkg-query", "-W", "-f", "${db:Status-Status}\n", *packages],
            capture_output=True, text=True, timeout=5,
        )
        if installed.returncode or installed.stdout.splitlines() != ["installed"] * len(packages):
            # Run timeout as root so it signals apt and its children. Terminating sudo alone can leave the dpkg lock held.
            apt = ("sudo", "timeout", "--kill-after=10s", "210s", "apt-get", "-o", "DPkg::Lock::Timeout=60",
                   "-o", "Acquire::Retries=1", "-o", "Acquire::http::Timeout=20", "-o", "Acquire::https::Timeout=20")
            try:
                run(*apt, "install", "-y", "--no-install-recommends", *packages, timeout=225)
            except subprocess.CalledProcessError:
                run(*apt, "update", timeout=225)
                run(*apt, "install", "-y", "--no-install-recommends", *packages, timeout=225)
        os.environ.setdefault("QT_LINUX_ACCESSIBILITY_ALWAYS_ON", "1")
        if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            bus = subprocess.Popen(
                ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                stdout=subprocess.PIPE, text=True,
            )
            processes.append(bus)
            try:
                if not select.select([bus.stdout], [], [], 5)[0]:
                    raise RuntimeError("The accessibility D-Bus did not start.")
                address = bus.stdout.readline().strip()
                if not address:
                    raise RuntimeError("The accessibility D-Bus reported no address.")
                os.environ["DBUS_SESSION_BUS_ADDRESS"] = address
            finally:
                bus.stdout.close()
    if target == "linux" and not os.environ.get("DISPLAY"):
        size = os.environ.get("UI_TEST_DISPLAY_SIZE", "1280x800")
        if not re.fullmatch(r"\d{3,4}x\d{3,4}", size) or any(not 480 <= int(x) <= 3840 for x in size.split("x")):
            raise ValueError("display-size must be WIDTHxHEIGHT with dimensions from 480 to 3840.")
        read_fd, write_fd = os.pipe()
        try:
            processes.append(subprocess.Popen(
                ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", f"{size}x24", "-nolisten", "tcp"],
                pass_fds=(write_fd,),
            ))
        except BaseException:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)
        with os.fdopen(read_fd) as pipe:
            if not select.select([pipe], [], [], 8)[0]:
                raise RuntimeError("Xvfb did not report readiness.")
            display = pipe.readline().strip()
        if not display.isdecimal():
            raise RuntimeError("Xvfb did not allocate a display")
        os.environ["DISPLAY"] = f":{display}"
        processes.append(subprocess.Popen(["openbox"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        wm_ready = time.monotonic() + 5
        while time.monotonic() < wm_ready:
            if subprocess.run(["wmctrl", "-m"], timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(0.1)
    deps = ["Pillow==12.2.0"]
    if target in ("windows", "ios"):
        deps.append("PyAutoGUI==0.9.54")
    if target in ("macos", "ios"):
        deps.append("pyobjc-framework-Quartz==12.1")
    if target == "macos":
        deps.append("pyobjc-framework-ApplicationServices==12.1")
    pip_install(*deps)
    if target == "windows":
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()


class Desktop:
    def __init__(self, target):
        self.target = target
        self._x11_session = None
        self._x11_init_attempted = False
        self._win32_capture = None
        self._win32_init_attempted = False
        if self.target in ("windows", "ios"):
            import pyautogui
            self.gui = pyautogui
            self.gui.FAILSAFE = False
        if self.target in ("macos", "ios"):
            import Quartz
            self.quartz = Quartz

    def _x11(self):
        if self.target != "linux":
            return None
        if not getattr(self, "_x11_init_attempted", False):
            self._x11_init_attempted = True
            try:
                from x11_native import X11Session
                self._x11_session = X11Session.open()
            except Exception:
                self._x11_session = None
        return getattr(self, "_x11_session", None)

    def _win32(self):
        if self.target != "windows":
            return None
        if not getattr(self, "_win32_init_attempted", False):
            self._win32_init_attempted = True
            try:
                from win32_capture import Win32ScreenCapture
                self._win32_capture = Win32ScreenCapture.open()
            except Exception:
                self._win32_capture = None
        return getattr(self, "_win32_capture", None)

    def close(self):
        for attr in ("_x11_session", "_win32_capture"):
            handle = getattr(self, attr, None)
            if handle is not None:
                setattr(self, attr, None)
                try:
                    handle.close()
                except Exception:
                    pass

    def capture(self):
        import io
        from PIL import Image, ImageGrab
        logical_size = None
        if self.target in ("macos", "ios"):
            q = self.quartz
            bounds = q.CGDisplayBounds(q.CGMainDisplayID())
            logical_size = (int(bounds.size.width), int(bounds.size.height))
            image = self.quartz_frame(target_size=logical_size)
        else:
            image = None
        if image is None and self.target == "linux":
            x11 = self._x11()
            if x11 is not None:
                image = x11.capture_image()
        if image is None and self.target == "windows":
            w32 = self._win32()
            if w32 is not None:
                image = w32.capture_image()
        if image is None:
            image = ImageGrab.grab()
        if logical_size is not None and image.size != logical_size:
            image = image.resize(logical_size, Image.Resampling.BILINEAR)
        buffer = io.BytesIO()
        image.save(buffer, "PNG", compress_level=1)
        return buffer.getvalue()

    # Live view grabs the screen without encoding PNG. Screen grabs do not interfere with input or accessibility
    # calls, so frames continue while a command runs, at a reduced rate.
    live_policy = {"exclusive": False, "min_interval": 0.066, "duty": 0.5, "busy_interval": 0.5}

    def live_capture(self, max_edge):
        if self.target in ("macos", "ios"):
            image = self.quartz_frame(max_edge=int(max_edge or 0))
            if image is not None:
                return image
        if self.target == "linux":
            x11 = self._x11()
            if x11 is not None:
                image = x11.capture_image()
                if image is not None:
                    return image
        if self.target == "windows":
            w32 = self._win32()
            if w32 is not None:
                image = w32.capture_image()
                if image is not None:
                    return image
        from PIL import ImageGrab
        return ImageGrab.grab()

    def _quartz_scale_frame(self, q, frame, dst_w, dst_h):
        """Hardware/CoreGraphics downscale before copying pixels to Python (4x-9x less Retina RAM copied)."""
        if not all(hasattr(q, fn) for fn in (
            "CGColorSpaceCreateDeviceRGB", "CGBitmapContextCreate",
            "CGContextSetInterpolationQuality", "CGContextDrawImage",
        )):
            return None
        try:
            from PIL import Image
            cs = q.CGColorSpaceCreateDeviceRGB()
            # kCGImageAlphaNoneSkipFirst (6) | kCGBitmapByteOrder32Little (0x2000) => BGRX
            bitmap_info = 0x2000 | 6
            stride = dst_w * 4
            buf = bytearray(stride * dst_h)
            ctx = q.CGBitmapContextCreate(buf, dst_w, dst_h, 8, stride, cs, bitmap_info)
            if ctx is None:
                return None
            q.CGContextSetInterpolationQuality(ctx, getattr(q, "kCGInterpolationLow", 2))
            q.CGContextDrawImage(ctx, q.CGRectMake(0, 0, dst_w, dst_h), frame)
            return Image.frombytes("RGB", (dst_w, dst_h), bytes(buf), "raw", "BGRX", stride, 1)
        except Exception:
            return None

    def quartz_frame(self, *, target_size=None, max_edge=0):
        """Read the main display through Quartz instead of a `screencapture` process, when permitted.

        When `target_size` or `max_edge` is smaller than the Retina backing store, downscales
        in CoreGraphics before copying pixels into Python. Falls back cleanly to full-frame
        copy or Pillow's screencapture path.
        """
        q = getattr(self, "quartz", None)
        if q is None or getattr(self, "quartz_unavailable", False):
            return None
        try:
            from PIL import Image
            if hasattr(q, "CGPreflightScreenCaptureAccess") and not q.CGPreflightScreenCaptureAccess():
                raise PermissionError("Screen capture access is not granted.")
            frame = None
            if hasattr(q, "CGDisplayCreateImage"):
                frame = q.CGDisplayCreateImage(q.CGMainDisplayID())
            if frame is None and hasattr(q, "CGWindowListCreateImage"):
                frame = q.CGWindowListCreateImage(
                    q.CGRectInfinite,
                    getattr(q, "kCGWindowListOptionOnScreenOnly", 1),
                    getattr(q, "kCGNullWindowID", 0),
                    getattr(q, "kCGWindowImageDefault", 0),
                )
            info = q.CGImageGetBitmapInfo(frame) if frame is not None else 0
            # Accept only 32-bit little-endian pixels with the alpha or padding byte first, which is BGRX in memory.
            if (frame is None or q.CGImageGetBitsPerPixel(frame) != 32 or info & 0x7000 != 0x2000
                    or info & 0x1F not in (2, 4, 6)):
                raise ValueError("Unsupported display pixel format.")
            width, height = int(q.CGImageGetWidth(frame)), int(q.CGImageGetHeight(frame))
            dst_w, dst_h = width, height
            if target_size is not None and target_size[0] > 0 and target_size[1] > 0:
                if target_size[0] < width or target_size[1] < height:
                    dst_w, dst_h = int(target_size[0]), int(target_size[1])
            elif max_edge and max(width, height) > max_edge:
                ratio = max_edge / float(max(width, height))
                dst_w = max(1, int(round(width * ratio)))
                dst_h = max(1, int(round(height * ratio)))
            if (dst_w, dst_h) != (width, height):
                scaled = self._quartz_scale_frame(q, frame, dst_w, dst_h)
                if scaled is not None:
                    return scaled
            stride = q.CGImageGetBytesPerRow(frame)
            data = bytes(q.CGDataProviderCopyData(q.CGImageGetDataProvider(frame)))
            if len(data) < stride * height:
                raise ValueError("Incomplete display frame.")
            return Image.frombuffer("RGB", (width, height), data, "raw", "BGRX", stride, 1)
        except Exception:
            # Fall back to Pillow's screencapture path for the rest of the session.
            self.quartz_unavailable = True
            return None

    def pointer(self, kind, points, duration):
        x, y = points[0]
        if self.target == "windows":
            self.gui.moveTo(x, y)
            if kind == "click":
                self.gui.click()
            else:
                self.gui.dragTo(*points[1], duration=duration, button="left")
        elif self.target == "linux":
            x11 = self._x11()
            if x11 is not None:
                try:
                    x11.move(x, y)
                    if kind == "click":
                        x11.click(1)
                    else:
                        x11.mouse_button(1, True)
                        try:
                            self.interpolate(points, duration, x11.move)
                        finally:
                            x11.mouse_button(1, False)
                    return
                except OSError:
                    pass
            run("xdotool", "mousemove", str(x), str(y))
            if kind == "click":
                run("xdotool", "click", "1")
            else:
                run("xdotool", "mousedown", "1")
                try:
                    self.interpolate(points, duration, lambda x, y: run("xdotool", "mousemove", str(x), str(y)))
                finally:
                    run("xdotool", "mouseup", "1")
        else:
            q = self.quartz

            def post(event, x, y):
                q.CGEventPost(q.kCGHIDEventTap, q.CGEventCreateMouseEvent(None, event, (x, y), q.kCGMouseButtonLeft))

            post(q.kCGEventMouseMoved, x, y)
            post(q.kCGEventLeftMouseDown, x, y)
            try:
                if kind == "swipe":
                    self.interpolate(points, duration, lambda x, y: post(q.kCGEventLeftMouseDragged, x, y))
            finally:
                post(q.kCGEventLeftMouseUp, *points[-1])

    @staticmethod
    def interpolate(points, duration, move):
        (x1, y1), (x2, y2) = points
        for step in range(1, 13):
            time.sleep(duration / 12)
            move(round(x1 + (x2 - x1) * step / 12), round(y1 + (y2 - y1) * step / 12))

    def type_text(self, text):
        if self.target in ("windows", "ios"):
            self.gui.write(text, interval=0.025)
        elif self.target == "linux":
            run("xdotool", "type", "--clearmodifiers", "--", text)
        else:
            q = self.quartz
            for character in text:
                for down in (True, False):
                    event = q.CGEventCreateKeyboardEvent(None, 0, down)
                    length = len(character.encode("utf-16-le")) // 2
                    q.CGEventKeyboardSetUnicodeString(event, length, character)
                    q.CGEventPost(q.kCGHIDEventTap, event)


class Session(ThreadingHTTPServer):
    def __init__(self, digest, backend, target, driver=None, exchange=None, network=None, diagnostics=None,
                 *, transport=None, isolation_store=None, isolation_lease=None, live=None):
        super().__init__(transport.bind if transport else ("127.0.0.1", 0), Handler)
        self.context = transport.context if transport else None
        self.expected_host = None
        if transport and transport.restrict_host:
            self.expected_host = f"{self.server_address[0]}:{self.server_port}"
        self.probe_path = "/_ui_origin/" + secrets.token_hex(16)
        self.digest = digest
        self.backend = backend
        self.target = target
        self.lock = threading.Lock()
        self.deadline_lock = threading.Lock()
        self.id = os.urandom(12).hex()
        self.started_monotonic = time.monotonic()
        self.deadline = 0
        self.max_deadline = None
        self.control_dir = None
        self.isolated_device_key = isolation_lease["device_key"] if isolation_lease else None
        self.last_heartbeat = time.monotonic()
        self.size = (0, 0)
        self.startup = {}
        # Accessibility Access alerts closed during the session (#126), newest last.
        self.system_alerts = []
        self.accessibility_alert_guard = False
        if platform.system() == "Darwin" and target in ("macos", "ios"):
            from macos_tcc import dismissal_enabled
            self.accessibility_alert_guard = dismissal_enabled()
        self.automation = Automation(
            self, driver, exchange, network, diagnostics,
            isolation_store=isolation_store, isolation_lease=isolation_lease,
        )
        self.workers = threading.BoundedSemaphore(48)
        # Last time a command started or finished, for capture paths that wait for a quiet link.
        self.command_activity = 0.0
        self.live = LiveStream(self, **(live or {}))

    def guard_accessibility_alert(self, phase):
        """Close a runner agent's Accessibility Access alert over the app, without answering it (#126)."""
        if not getattr(self, "accessibility_alert_guard", False):
            return None
        try:
            from macos_tcc import dismiss_alerts, log_line
            event = dismiss_alerts()
        except Exception:
            return None
        if event:
            event.update(phase=phase, at_unix_ms=int(time.time() * 1000))
            if len(self.system_alerts) < 32:
                self.system_alerts.append(event)
            print(log_line(event), flush=True)
        return event

    def acquire_command_lock(self):
        """Take the session lock for a command. A live frame capture yields to it instead of causing `session_busy`."""
        # Command activity delays exclusive live captures that wait for a quiet link.
        self.command_activity = time.monotonic()
        if self.lock.acquire(blocking=False):
            return True
        return self.live.acquire_for_command(self.lock)

    def release_command_lock(self):
        self.command_activity = time.monotonic()
        self.lock.release()

    def seconds_remaining(self):
        return max(0, round(self.deadline - time.monotonic()))

    def extend_deadline(self, minutes):
        with self.deadline_lock:
            return self._extend_deadline(minutes)

    def _extend_deadline(self, minutes):
        if type(minutes) is not int or not 1 <= minutes <= 60:
            raise CommandError("invalid_arguments", "minutes must be an integer between 1 and 60.",
                               details={"field": "minutes", "min": 1, "max": 60})
        now = time.monotonic()
        if now >= self.deadline:
            raise CommandError("session_ended", "The session has ended.", 410, details={"seconds_remaining": 0})
        cap = self.max_deadline if self.max_deadline is not None else (self.started_monotonic + 180 * 60)
        proposed = min(self.deadline + minutes * 60, cap)
        added = max(0, round(proposed - self.deadline))
        if added <= 0:
            raise CommandError("extension_limit_reached", "The session has reached its maximum authorized duration.", 409,
                               details={"seconds_remaining": self.seconds_remaining()})
        if self.control_dir is not None:
            try:
                expires_unix = int(time.time() + max(0, proposed - time.monotonic()))
                tmp = self.control_dir / "deadline.tmp"
                tmp.write_text(json.dumps({"expires_unix": expires_unix}), encoding="utf-8")
                tmp.replace(self.control_dir / "deadline")
            except OSError as error:
                raise CommandError("extension_failed", "Could not publish the extended deadline.", 503) from error
        self.deadline = proposed
        self.automation.trace.transport("session_extended", {"added_seconds": added})
        return {
            "ok": True,
            "id": self.id,
            "added_seconds": added,
            "seconds_remaining": self.seconds_remaining(),
            "expires_unix": int(time.time() + max(0, self.deadline - time.monotonic())),
        }

    def close_gracefully(self):
        with self.deadline_lock:
            self.deadline = 0
        self.automation.trace.transport("session_closed")
        if self.control_dir is not None:
            try:
                (self.control_dir / "stop").touch()
            except OSError:
                pass
        return {"ok": True, "id": self.id, "closed": True}

    def process_request(self, request, address):
        if not self.workers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.workers.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.workers.release()

    def finish_request(self, request, address):
        if self.context is None:
            super().finish_request(request, address)
            return
        # Negotiate TLS only after reserving a bounded request worker.
        request.settimeout(5)
        try:
            with self.context.wrap_socket(request, server_side=True) as connection:
                super().finish_request(connection, address)
        except ssl.SSLError:
            pass

    def handle_error(self, request, address):
        # Request bodies, authorization headers and platform arguments are never logged here.
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            print("An HTTP request ended unexpectedly", flush=True)

    def capture(self):
        from struct import unpack
        self.guard_accessibility_alert("capture")
        if self.target == "macos" and os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
            try:
                from desktop_driver import dismiss_macos_host_network_prompt
                dismiss_macos_host_network_prompt(driver=self.automation.driver, fast_check=True)
            except Exception:
                pass
        png = self.backend.capture()
        if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("Backend returned an invalid PNG")
        size = unpack(">II", png[16:24])
        if 0 in size:
            raise RuntimeError("Backend returned an empty screenshot")
        self.size = size
        return png


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.request.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        self.request.settimeout(25)
        super().setup()

    def log_message(self, *_args):
        pass

    def _wants_gzip(self):
        accept = self.headers.get("Accept-Encoding", "") if self.headers else ""
        return "gzip" in accept.lower()

    def reply(self, code, payload, content_type="application/json", *, close=False):
        if isinstance(payload, dict):
            payload = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        encoded_gzip = False
        if (
            200 <= code < 300
            and len(payload) >= 512
            and content_type.startswith(("application/json", "text/"))
            and self._wants_gzip()
        ):
            compressed = gzip.compress(payload, compresslevel=1)
            if len(compressed) < len(payload):
                payload = compressed
                encoded_gzip = True
        if close:
            self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if encoded_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        if close or self.close_connection:
            self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", "timeout=25, max=200")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def origin_allowed(self):
        expected = self.server.expected_host
        if expected is None or self.headers.get_all("Host") == [expected]:
            return True
        self.reply(421, {"error": "Incorrect origin"}, close=True)
        return False

    def body_size(self):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            raise CommandError("invalid_request", "Provide a single valid Content-Length header.")
        return int(lengths[0])

    def read_json(self, size):
        data = self.rfile.read(size)
        if len(data) != size:
            raise CommandError("invalid_json", "The JSON request body was incomplete.")
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise CommandError("invalid_json", "Provide well-formed UTF-8 JSON.") from None

    def authorized(self):
        auth_headers = self.headers.get_all("Authorization", [])
        if len(auth_headers) != 1:
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return False
        scheme, _, token = auth_headers[0].partition(" ")
        if scheme.lower() != "bearer" or not re.fullmatch(r"[0-9a-f]{64}", token):
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return False
        if not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), self.server.digest):
            self.reply(401, {"error": "Invalid session token"}, close=True)
            return False
        session_ids = self.headers.get_all("X-UI-Session-ID", [])
        if len(session_ids) > 1:
            self.reply(400, {"error": {"code": "invalid_request", "message": "Provide at most one X-UI-Session-ID header."}}, close=True)
            return False
        session_id = session_ids[0] if session_ids else None
        if session_id is not None and session_id != self.server.id:
            self.reply(409, {"error": {"code": "session_mismatch", "message": "The endpoint serves a different session."}}, close=True)
            return False
        if time.monotonic() >= self.server.deadline:
            self.reply(410, {"ok": False, "error": {
                "code": "session_ended", "message": "Session ended", "details": {"seconds_remaining": 0},
            }}, close=True)
            return False
        return True

    def do_GET(self):
        if not self.origin_allowed():
            return
        if self.path == self.server.probe_path:
            self.reply(200, self.server.id.encode("ascii"), "text/plain")
        elif self.path == "/":
            self.reply(200, (ROOT / "client.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/live.js":
            self.reply(200, (ROOT / "dashboard_assets" / "live.js").read_bytes(), "text/javascript; charset=utf-8")
        elif urlsplit(self.path).path == "/v2/live/ws":
            self.live_ws()
        elif self.authorized():
            if self.path.startswith("/v2/live/"):
                self.live_get()
            elif self.path == "/v2/capabilities":
                self.reply(200, {
                    "api_version": 2, "id": self.server.id, "target": self.server.target,
                    "harness_revision": HARNESS_REVISION,
                    "screen": {"width": self.server.size[0], "height": self.server.size[1]},
                    "commands": self.server.automation.capabilities(),
                    "live": {"enabled": self.server.live.enabled and not self.server.live.unsupported,
                             "supported": not self.server.live.unsupported,
                             **({"reason": self.server.live.unsupported} if self.server.live.unsupported else {}),
                             "max_viewers": self.server.live.max_viewers,
                             "input": "human_takeover", "frame_type": FRAME_TYPE,
                             "ws": True, "tiles": True,
                             "codecs": ["jpeg", "webp"] if webp_available() else ["jpeg"]},
                    "limits": {"max_batch_steps": 64, "replay_window": CACHE_SIZE,
                               "ledger_window": LEDGER_SIZE, "max_request_bytes": 131072,
                               "max_request_ids": REQUEST_ID_LIMIT},
                })
            elif self.path.startswith("/v2/action/"):
                request_id = self.path[len("/v2/action/"):]
                try:
                    validate(request_id, REQUEST_ID, "request_id")
                except CommandError as error:
                    self.reply(error.status, {"ok": False, "error": error_result(error)})
                    return
                entry = self.server.automation.action_status(request_id)
                if entry is None:
                    self.reply(404, {"ok": False, "error": {
                        "code": "action_not_found",
                        "message": "No action with that request ID was received in this session.",
                        "details": {"request_id": request_id},
                    }})
                else:
                    entry.pop("_fingerprint", None)
                    self.reply(200, entry)
            elif self.path == "/v2/screenshot/latest":
                data = self.server.automation.latest_screenshot
                if data:
                    self.reply(200, data, "image/png")
                else:
                    self.reply(404, {"ok": False, "error": {
                        "code": "screenshot_missing", "message": "Capture a screenshot with screenshot.capture first.",
                    }})
            elif self.path == "/v2/recording":
                data = self.server.automation.recording.latest
                if data:
                    self.reply(200, data, "image/gif")
                else:
                    self.reply(404, {"ok": False, "error": {
                        "code": "recording_missing", "message": "Stop a recording before downloading it.",
                    }})
            elif self.path == "/v1/takeover/status":
                self.reply(200, self.server.automation.dispatch("takeover.status", {}))
            elif self.path == "/v1/health":
                rem = self.server.seconds_remaining()
                status_label = "ending" if rem <= 15 else ("expiring" if rem <= 120 else "healthy")
                self.reply(200, {
                    "ok": True,
                    "status": status_label,
                    "session_id": self.server.id,
                    "target": self.server.target,
                    "seconds_remaining": rem,
                    "expires_unix": int(time.time() + rem),
                    "warning": rem <= 120,
                    "active_action_id": self.server.automation.active_action_id,
                    **{key: value for key, value in self.server.automation.busy_details().items()
                       if key != "active_action_id"},
                    "live_viewers": self.server.live.viewer_count(),
                    "driver_ready": True,
                })
            elif self.path == "/v1/session":
                rem = self.server.seconds_remaining()
                self.reply(200, {
                    "id": self.server.id,
                    "target": self.server.target,
                    "seconds_remaining": rem,
                    "expires_unix": int(time.time() + rem),
                    "warning": rem <= 120,
                    "harness_revision": HARNESS_REVISION,
                })
            elif self.path == "/v1/screenshot":
                if not self.server.acquire_command_lock():
                    # The legacy string stays for older clients; the fields say what holds the session (#50).
                    self.reply(429, {"error": "The session is busy", "retry_after_ms": BUSY_RETRY_AFTER_MS,
                                     **self.server.automation.busy_details()})
                    return
                try:
                    if time.monotonic() >= self.server.deadline:
                        self.reply(410, {"ok": False, "error": {"code": "session_ended", "message": "Session ended"}})
                        return
                    try:
                        screenshot = self.server.capture()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                        print(f"Screenshot backend error: {type(error).__name__}", flush=True)
                        self.reply(502, {"error": "Screenshot failed"})
                        return
                finally:
                    self.server.release_command_lock()
                self.reply(200, screenshot, "image/png")
            else:
                self.reply(404, {"error": "Unknown endpoint"})

    def _drain_small_body(self, limit=4096):
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return True
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            return False
        size = int(lengths[0])
        if size > limit:
            return False
        if size > 0:
            data = self.rfile.read(size)
            if len(data) != size:
                return False
        return True

    def do_POST(self):
        if not self.origin_allowed() or not self.authorized():
            return
        if self.path == "/v1/session/heartbeat":
            drained = self._drain_small_body()
            self.server.last_heartbeat = time.monotonic()
            rem = self.server.seconds_remaining()
            self.reply(200, {
                "ok": True, "session_id": self.server.id,
                "seconds_remaining": rem, "expires_unix": int(time.time() + rem), "warning": rem <= 120,
            }, close=not drained)
            return
        if self.path == "/v1/session/extend":
            body_read = False
            try:
                size = self.body_size()
                if not 1 <= size <= 1024:
                    raise CommandError("invalid_arguments", "Expected a small JSON object with minutes.")
                body = self.read_json(size)
                body_read = True
                if not isinstance(body, dict) or "minutes" not in body:
                    raise CommandError("invalid_arguments", "Provide minutes to extend the session.",
                                       details={"field": "minutes", "reason": "missing_required"})
                self.reply(200, self.server.extend_deadline(body["minutes"]))
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/takeover/start":
            body_read = False
            try:
                size = self.body_size()
                body = self.read_json(size) if size else {}
                body_read = True
                if not isinstance(body, dict):
                    raise CommandError("invalid_arguments", "Expected JSON object.")
                res = self.server.automation.dispatch("takeover.start", {
                    k: body[k] for k in ("reason", "ttl_ms", "drain_timeout_ms") if k in body
                })
                self.reply(200, res)
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/takeover/release":
            body_read = False
            try:
                size = self.body_size()
                body = self.read_json(size) if size else {}
                body_read = True
                if not isinstance(body, dict):
                    raise CommandError("invalid_arguments", "Expected JSON object.")
                res = self.server.automation.dispatch("takeover.release", {
                    k: body[k] for k in ("hold_id",) if k in body
                })
                self.reply(200, res)
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/session/close":
            self._drain_small_body()
            self.reply(200, self.server.close_gracefully(), close=True)
            return
        if self.path in ("/v2/action", "/v2/batch"):
            self.execute_v2()
            return
        if self.path in ("/v2/live/leave", "/v2/live/input", "/v2/live/ws-ticket"):
            self.live_post()
            return
        if self.path != "/v1/input":
            self.reply(404, {"error": "Unknown endpoint"}, close=True)
            return
        try:
            size = self.body_size()
            if not 1 <= size <= 4096:
                raise ValueError("Expected a JSON request of 1–4096 bytes")
            data = self.read_json(size)
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            if not self.server.acquire_command_lock():
                raise self.busy_error("Another command is running.")
            try:
                if time.monotonic() >= self.server.deadline:
                    self.reply(410, {"error": "Session ended"})
                    return
                self.server.automation.snapshot = None
                self.server.automation.trace.legacy(self.guarded_input(data))
            finally:
                self.server.release_command_lock()
        except CommandError as error:
            self.reply(error.status, {"error": error_result(error)})
            return
        except (ValueError, KeyError, TypeError) as error:
            message = str(error) if type(error) is ValueError else "Malformed input"
            self.reply(400, {"error": message})
            return
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"Input backend error: {type(error).__name__}", flush=True)
            self.reply(502, {"error": "Input failed"})
            return
        self.reply(200, {"ok": True})

    def live_query(self, query, *, allow_ticket=False):
        try:
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=12)
        except ValueError:
            raise CommandError("invalid_arguments", "Use viewer, after, edge, fps, wait, delta, tiles and codec query parameters.") from None
        values = dict(pairs)
        allowed = {"viewer", "after", "edge", "fps", "wait", "delta", "tiles", "codec"}
        if allow_ticket:
            allowed.add("ticket")
        if (len(values) != len(pairs) or set(values) - allowed
                or "viewer" not in values or values.get("delta", "1") not in ("0", "1")
                or values.get("tiles", "0") not in ("0", "1")
                or values.get("codec", "jpeg") not in ("jpeg", "webp")):
            raise CommandError("invalid_arguments", "Use viewer, after, edge, fps, wait, delta, tiles and codec query parameters.")
        numbers = {}
        for name, default in (("after", 0), ("edge", 960), ("fps", 8), ("wait", 8000)):
            raw = values.get(name)
            if raw is None:
                numbers[name] = default
            elif re.fullmatch(r"[0-9]{1,16}", raw):
                numbers[name] = int(raw)
            else:
                raise CommandError("invalid_arguments", f"{name} must be a non-negative integer.")
        numbers["delta"] = values.get("delta", "1") == "1"
        numbers["tiles"] = values.get("tiles", "0") == "1"
        numbers["codec"] = values.get("codec", "jpeg")
        if allow_ticket:
            numbers["ticket"] = values.get("ticket", "")
        return values["viewer"], numbers

    def peer_connected(self):
        """Whether the viewer still waits. A waiting browser sends nothing, so a readable socket means it closed."""
        connection = self.connection
        try:
            readable = select.select([connection], [], [], 0)[0]
        except (OSError, ValueError):
            return False
        if not readable:
            return True
        if isinstance(connection, ssl.SSLSocket):
            return False
        try:
            return bool(connection.recv(1, socket.MSG_PEEK))
        except BlockingIOError:
            return True
        except OSError:
            return False

    def live_get(self):
        live = self.server.live
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/v2/live/frame":
                viewer, numbers = self.live_query(parsed.query)
                with live.slot():
                    data = live.next_frame(viewer, after=numbers["after"], edge=numbers["edge"], fps=numbers["fps"],
                                           wait_ms=numbers["wait"], delta=numbers["delta"],
                                           tiles=numbers["tiles"], codec=numbers["codec"],
                                           connected=self.peer_connected)
                    if data is None:
                        self.close_connection = True
                        return
                    self.reply(200, data, FRAME_TYPE)
                return
            if parsed.query:
                raise CommandError("invalid_arguments", "This live endpoint takes no query parameters.")
            if parsed.path == "/v2/live/status":
                self.reply(200, live.status_report())
                return
            if parsed.path == "/v2/live/overlay":
                live.require_available()
                try:
                    overlay = live.overlay()
                except RuntimeError:
                    # A command replaced the snapshot while it was read. The viewer asks again.
                    raise CommandError("overlay_busy", "The snapshot changed while it was read.", 409,
                                       retryable=True) from None
                self.reply(200, overlay)
                return
            raise CommandError("unknown_endpoint", "Unknown live endpoint.", 404)
        except CommandError as error:
            self.reply(error.status, {"ok": False, "error": error_result(error)})

    def live_ws(self):
        """Upgrade an authenticated viewer to an ACK-windowed RFC 6455 binary live stream."""
        live = self.server.live
        parsed = urlsplit(self.path)
        auth_headers = self.headers.get_all("Authorization", [])
        if len(auth_headers) > 1:
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return
        authed = False
        if len(auth_headers) == 1:
            scheme, _, token = auth_headers[0].partition(" ")
            if scheme.lower() == "bearer" and re.fullmatch(r"[0-9a-f]{64}", token):
                candidate = hashlib.sha256(token.encode("utf-8")).hexdigest()
                authed = hmac.compare_digest(candidate, self.server.digest)
        upgraded = False
        try:
            viewer, numbers = self.live_query(parsed.query, allow_ticket=True)
            ticket = numbers.get("ticket", "")
            # Verify caller auth (Bearer or valid ticket existence without consuming) BEFORE
            # disclosing session_id match (409) or session liveness (410).
            if not authed and not live.has_ws_ticket(ticket):
                self.reply(401, {"error": "Unauthorized"}, close=True)
                return
            session_ids = self.headers.get_all("X-UI-Session-ID", [])
            if len(session_ids) > 1:
                self.reply(400, {"error": {"code": "invalid_request", "message": "Provide at most one X-UI-Session-ID header."}}, close=True)
                return
            if session_ids and session_ids[0] != self.server.id:
                self.reply(409, {"error": {"code": "session_mismatch", "message": "The endpoint serves a different session."}}, close=True)
                return
            if time.monotonic() >= self.server.deadline:
                self.reply(410, {"ok": False, "error": {
                    "code": "session_ended", "message": "Session ended", "details": {"seconds_remaining": 0},
                }}, close=True)
                return
            if self.headers.get("Upgrade", "").lower() != "websocket":
                raise CommandError("invalid_arguments", "Expected WebSocket Upgrade header.", 426)
            ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
            if not ws_key or len(ws_key) > 64:
                raise CommandError("invalid_arguments", "Missing Sec-WebSocket-Key header.", 400)
            live.validate(viewer, 0, numbers["edge"], numbers["fps"], 0)
            with live.slot():
                if not authed and not live.consume_ws_ticket(ticket):
                    self.reply(401, {"error": "Unauthorized"}, close=True)
                    return
                accept = ws_accept_key(ws_key)
                response = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
                self.connection.sendall(response)
                upgraded = True
                self.close_connection = True
                live.serve_websocket(
                    self.connection,
                    viewer,
                    edge=numbers["edge"],
                    fps=numbers["fps"],
                    delta=numbers["delta"],
                    tiles=numbers["tiles"],
                    codec=numbers["codec"],
                )
        except CommandError as error:
            if not upgraded:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=True)

    def live_post(self):
        if self.path == "/v2/live/ws-ticket":
            self._drain_small_body()
            try:
                self.reply(200, self.server.live.issue_ws_ticket())
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)})
            return
        body_read = False
        try:
            size = self.body_size()
            if self.headers.get_content_type() != "application/json":
                raise CommandError("invalid_media_type", "Expected application/json.", 415)
            if not 1 <= size <= 16384:
                raise CommandError("request_too_large", "The request must contain 1–16384 bytes.", 413)
            body = self.read_json(size)
            body_read = True
            if not isinstance(body, dict):
                raise CommandError("invalid_arguments", "Expected a JSON object.")
            if self.path == "/v2/live/leave":
                self.reply(200, self.server.live.leave(body.get("viewer")))
            else:
                self.reply(200, self.live_input(body))
        except CommandError as error:
            self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)

    def live_input(self, body):
        """Forward a viewer's pointer or keyboard input. Accepted only from the holder of an active Human Takeover."""
        server = self.server
        automation = server.automation
        server.live.require_available()
        hold = automation.local_takeover
        hold_id = body.get("hold_id")
        if not (hold.get("active") and isinstance(hold_id, str) and isinstance(hold.get("hold_id"), str)
                and hmac.compare_digest(hold_id.encode(), hold["hold_id"].encode())):
            raise CommandError("takeover_required", "Start Human Takeover and send its hold_id before live input.", 423)
        current = automation.dispatch("takeover.status", {}).get("human_takeover") or {}
        if not current.get("active") or current.get("hold_id") != hold["hold_id"]:
            raise CommandError("takeover_expired", "The Human Takeover hold has ended. Start it again.", 423)
        command, params, legacy = self.live_command(body)
        if not server.acquire_command_lock():
            raise self.busy_error("Another command is running.")
        started = time.monotonic()
        try:
            automation.check_live()
            if command:
                result = automation.dispatch(command, params)
                automation.trace.command(command, params, result,
                                         duration_ms=round((time.monotonic() - started) * 1000))
            else:
                result = self.apply_input(legacy)
                automation.trace.legacy(result)
        except ValueError as error:
            raise CommandError("invalid_arguments", str(error)) from None
        except (OSError, RuntimeError, subprocess.SubprocessError, KeyError, TypeError) as error:
            print(f"Live input backend error: {type(error).__name__}", flush=True)
            raise CommandError("input_failed", "The input could not be applied.", 502) from None
        finally:
            server.release_command_lock()
        return {"ok": True, "action": body.get("action"), "command": command or "legacy",
                "result": result if isinstance(result, dict) else {}}

    def live_command(self, body):
        """Map a viewer gesture to the session's semantic command, or to the legacy input path."""
        action = body.get("action")
        fields = {"click": ("x", "y"), "drag": ("x", "y", "end_x", "end_y", "duration_ms"),
                  "text": ("text",), "key": ("keys",)}
        if action not in fields or set(body) - {"hold_id", "action", *fields[action]}:
            raise CommandError("invalid_arguments", "Send click, drag, text or key input with its fields only.")
        params = {name: body[name] for name in fields[action] if name in body}
        driver = self.server.automation.driver
        provided = set(driver.capabilities()) if driver is not None else set()
        if action == "click":
            candidates, legacy = ("pointer.click",), {"action": "click", **params}
        elif action == "drag":
            candidates = ("pointer.drag", "pointer.swipe")
            legacy = {"action": "swipe", **params}
        elif action == "text":
            candidates, legacy = ("text.insert",), {"action": "type", **params}
        else:
            candidates, legacy = ("keyboard.press",), None
        for command in candidates:
            if command in provided:
                validate(params, COMMANDS[command], "params")
                return command, params, None
        if legacy is None or self.server.backend is None:
            raise CommandError("unsupported_input", "This session cannot forward that input.", 422)
        return None, None, legacy

    def busy_error(self, message):
        """A 429 that names the running action, so a client can wait for it instead of giving up (#50)."""
        return CommandError("session_busy", message, 429, details=self.server.automation.busy_details() or None,
                            retryable=True, retry_after_ms=BUSY_RETRY_AFTER_MS)

    def execute_v2(self):
        body_read = False
        try:
            size = self.body_size()
            if self.headers.get_content_type() != "application/json":
                raise CommandError("invalid_media_type", "Expected application/json.", 415)
            max_bytes = 131072 if self.path == "/v2/batch" else 65536
            if not 1 <= size <= max_bytes:
                raise CommandError("request_too_large", f"The request must contain 1–{max_bytes} bytes.", 413)
            request = self.read_json(size)
            body_read = True
            if not self.server.acquire_command_lock():
                raise self.busy_error("Another command is running. Retry the same request ID.")
            try:
                self.server.automation.check_live()
                status, payload = self.server.automation.execute(request, batch=self.path == "/v2/batch")
                cached = getattr(self.server.automation, "_last_encoded_reply", None)
                if cached is not None and cached[0] is payload:
                    payload = cached[1]
            finally:
                self.server.release_command_lock()
        except CommandError as error:
            status, payload = error.status, {"ok": False, "error": error_result(error)}
        self.reply(status, payload, close=not body_read)

    def guarded_input(self, data):
        automation = self.server.automation
        lease = automation.isolation_lease
        expected_key = self.server.isolated_device_key
        if expected_key and (not lease or lease["device_key"] != expected_key):
            raise CommandError("fence_token_stale", "The session no longer owns this device.", 409)
        if lease:
            from device_isolation import IsolationError
            try:
                with automation.isolation_store.guard_mutation(
                    lease["device_key"], lease_id=lease["lease_id"], fence_token=lease["fence_token"],
                ):
                    return self.apply_input(data)
            except IsolationError as error:
                raise CommandError(error.code, str(error), error.status, details=error.details) from error
        if automation.local_takeover.get("active"):
            raise CommandError("human_takeover_active", "Human Takeover is active.", 423)
        return self.apply_input(data)

    def apply_input(self, data):
        kind = data.get("action")
        if kind == "type":
            entry = data.get("text")
            if not isinstance(entry, str) or not re.fullmatch(r"[ -~]{1,256}", entry):
                raise ValueError("Text must be 1–256 printable ASCII characters")
            self.server.backend.type_text(entry)
            return {"action": "type", "text": entry}
        if kind not in ("click", "swipe"):
            raise ValueError("Expected click, swipe, or type")
        coordinates = [("x", "y")] if kind == "click" else [("x", "y"), ("end_x", "end_y")]
        width, height = self.server.size
        points = []
        for x_key, y_key in coordinates:
            x, y = data.get(x_key), data.get(y_key)
            if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
                raise ValueError("Use integer coordinates within the latest screenshot")
            points.append((x, y))
        milliseconds = data.get("duration_ms", 400)
        if type(milliseconds) is not int or not 100 <= milliseconds <= 3000:
            raise ValueError("duration_ms must be between 100 and 3000")
        self.server.backend.pointer(kind, points, milliseconds / 1000)
        return {"action": kind, "duration_ms": milliseconds,
                **{key: data[key] for pair in coordinates for key in pair}}


def launch_app(timeout):
    started = time.monotonic()
    deadline = started + timeout
    observation = {}
    bash = os.environ.get("UI_TEST_BASH", "bash")
    launch = os.environ.get("UI_TEST_LAUNCH")
    if launch:
        print("Starting the application")
        run(bash, "-e", "-c", launch, timeout=timeout)
        observation["launch_command_ms"] = round((time.monotonic() - started) * 1000, 3)
    ready = os.environ.get("UI_TEST_READY")
    if ready:
        print("Waiting for the application readiness check")
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = subprocess.run(
                    [bash, "-c", ready], timeout=remaining, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                break
            if result.returncode == 0:
                observation["workflow_readiness_ms"] = round((time.monotonic() - started) * 1000, 3)
                return observation
            sleep_for = min(1.0, deadline - time.monotonic())
            if sleep_for > 0:
                time.sleep(sleep_for)
        raise RuntimeError(f"Application readiness check timed out after {timeout}s")
    return observation


def stop(*_args):
    raise KeyboardInterrupt


class SimulatorDriver:
    def __init__(self, mobile, window):
        self.mobile = mobile
        self.window = window

    def capabilities(self):
        return set(self.mobile.capabilities()) | set(self.window.capabilities())

    def execute(self, command, params):
        driver = self.mobile if command in self.mobile.capabilities() else self.window
        return driver.execute(command, params)

    def close(self):
        try:
            self.mobile.close()
        finally:
            self.window.close()


def load_driver(backend, target, *, checked_ios_device=None):
    if target in ("android", "ios"):
        from desktop_driver import DesktopDriver
        from mobile_driver import MobileDriver
        mobile = MobileDriver(backend, target, checked_ios_device=checked_ios_device)
        return SimulatorDriver(mobile, DesktopDriver(backend, target)) if target == "ios" else mobile
    from app_processes import DesktopApps
    from desktop_driver import DesktopDriver
    return DesktopApps(DesktopDriver(backend, target), os.environ.get("UI_TEST_DESKTOP_APPS", "{}"))


def _initial_capture(session, startup_timeout, cancelled):
    """Capture the initial frame within the startup budget, retrying transient framebuffer/viewport errors."""
    budget = max(15.0, min(float(startup_timeout), 180.0))
    deadline = time.monotonic() + budget
    max_attempts = 4
    backoffs = (1.0, 2.0, 4.0)
    last_error = None
    for attempt in range(1, max_attempts + 1):
        if cancelled():
            raise RuntimeError("Session startup was cancelled.")
        try:
            return session.capture()
        except (subprocess.TimeoutExpired, RuntimeError, OSError, CommandError) as error:
            if isinstance(error, CommandError) and not error.retryable:
                raise
            last_error = error
            remaining = deadline - time.monotonic()
            if attempt >= max_attempts or remaining <= 0.5:
                raise RuntimeError(
                    f"Initial screenshot capture failed after {attempt} attempt(s): {error}"
                ) from error
            base_delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
            if isinstance(error, CommandError) and error.retry_after_ms:
                base_delay = max(base_delay, error.retry_after_ms / 1000.0)
            delay = min(base_delay, remaining)
            print(
                f"Initial screenshot capture attempt {attempt}/{max_attempts} failed ({error}); "
                f"retrying in {delay:.1f}s within startup budget...",
                flush=True,
            )
            sleep_until = time.monotonic() + delay
            while time.monotonic() < sleep_until:
                if cancelled():
                    raise RuntimeError("Session startup was cancelled.")
                time.sleep(min(0.25, max(0.0, sleep_until - time.monotonic())))
    raise RuntimeError(f"Initial screenshot capture failed: {last_error}")


def live_settings(env):
    """Live view configuration from the action inputs. Live view costs nothing until a viewer attaches."""
    enabled = (env.get("UI_TEST_LIVE_VIEW") or "true").strip().lower()
    if enabled not in ("true", "false", "1", "0"):
        raise ValueError("live-view must be true or false.")
    numbers = {}
    for name, key, default in (("max_viewers", "UI_TEST_LIVE_MAX_VIEWERS", "4"),
                               ("cpu_percent", "UI_TEST_LIVE_CPU_PERCENT", "10")):
        raw = (env.get(key) or default).strip()
        if not re.fullmatch(r"[0-9]{1,3}", raw):
            raise ValueError(f"{key} must be an integer.")
        numbers[name] = int(raw)
    return {"enabled": enabled in ("true", "1"), **numbers}


def selected_x86sim(target, system, env):
    """Return explicit x86Sim CLI executable when Linux x86Sim iOS backend is selected (#85)."""
    selector = (env.get("UI_TEST_IOS_BACKEND") or "").strip().lower()
    path = (env.get("UI_TEST_IOS_X86SIM") or "").strip()
    if selector != "x86sim" and not path:
        return None
    if selector and selector not in ("auto", "x86sim"):
        raise ValueError("UI_TEST_IOS_X86SIM cannot be combined with a non-x86sim UI_TEST_IOS_BACKEND.")
    if target != "ios" or system != "Linux":
        raise ValueError("The x86Sim backend requires an iOS target on Linux.")
    # Refuse a public tunnel before anything starts, naming the inputs that work.
    transport = (env.get("UI_TEST_TRANSPORT") or "auto").strip().lower()
    if transport == "auto":
        named = env.get("UI_TEST_TUNNEL_HOSTNAME") or env.get("UI_TEST_TUNNEL_TOKEN")
        transport = "cloudflare-named" if named else "cloudflare-quick"
    if transport not in ("local", "private"):
        raise ValueError(
            f"The x86Sim backend requires transport: local or transport: private (got {transport}). "
            "Run the agent on the runner with local, or reach it over a private overlay network with private."
        )
    return path or "x86sim"


def main(control):
    signal.signal(signal.SIGTERM, stop)
    target = os.environ["UI_TEST_TARGET"]
    remote_ios_host = (os.environ.get("UI_TEST_REMOTE_IOS_HOST") or "").strip()
    ios_backend = (os.environ.get("UI_TEST_IOS_BACKEND") or "auto").strip().lower()
    if ios_backend not in ("auto", "native", "hybrid", "xctest", "x86sim"):
        raise ValueError(f"Unsupported ios-backend value: {ios_backend!r}")
    if remote_ios_host and target != "ios":
        raise ValueError("remote-ios-host requires target: ios.")
    if ios_backend in ("native", "hybrid") and not remote_ios_host:
        raise ValueError(f"ios-backend={ios_backend!r} requires remote-ios-host.")
    x86sim_path = selected_x86sim(target, platform.system(), os.environ)
    linux_ios = x86sim_path is not None
    external_android = target == "android" and (
        os.environ.get("UI_TEST_DEVICE") or os.environ.get("ADB_SERVER_SOCKET")
    )
    remote_physical_ios = target == "ios" and bool(remote_ios_host)
    if linux_ios and remote_physical_ios:
        raise ValueError("Select either ios-backend=x86sim or remote-ios-host, not both.")
    if not external_android and not remote_physical_ios and not linux_ios and TARGET_OS.get(target) != platform.system():
        raise ValueError("Target must match the operating system of the runner")
    digest = os.environ["UI_TEST_TOKEN_SHA256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("token-sha256 must be a 64-character lowercase SHA-256 hex digest")
    duration = duration_setting("UI_TEST_DURATION", 1, 180)
    startup = duration_setting("UI_TEST_STARTUP_TIMEOUT", 1, 1800)
    live = live_settings(os.environ)
    processes = []
    backend = driver = remote_ios_driver = transport = network = isolation_store = isolation_lease = xctest_proc = None
    with tempfile.TemporaryDirectory(prefix="live-ui-") as directory:
        work = Path(directory)
        try:
            transport = prepare_transport(work)
            device = os.environ.get("UI_TEST_DEVICE", "")
            webdriver_url = os.environ.get("UI_TEST_WEBDRIVER_URL")
            axe_path = os.environ.get("UI_TEST_IOS_AXE")
            xctest_url = os.environ.get("UI_TEST_IOS_XCTEST_URL")
            xctest_run = os.environ.get("UI_TEST_IOS_XCTEST_RUN")
            xctest_token = os.environ.get("UI_TEST_IOS_XCTEST_TOKEN", "")
            if linux_ios:
                if transport.kind not in {"local", "private"}:
                    raise ValueError("The x86Sim backend requires local loopback or authenticated private HTTPS.")
                if (webdriver_url or axe_path or xctest_url or xctest_run
                        or os.environ.get("UI_TEST_IOS_PHYSICAL") == "1"):
                    raise ValueError("Select only the x86Sim backend for this Linux session.")
                from ios_x86sim import X86Sim
                driver = X86Sim(x86sim_path, device, os.environ.get("UI_TEST_APP_IDS", ""))
            if remote_physical_ios and (webdriver_url or axe_path or xctest_run):
                raise ValueError(
                    "remote-ios-host cannot be combined with webdriver-url, ios-axe-path, or ios-xctest-run."
                )
            if axe_path and (target != "ios" or webdriver_url):
                raise ValueError("ios-axe-path requires an iOS Simulator without Appium.")
            if (xctest_url or xctest_run) and target != "ios":
                raise ValueError("ios-xctest-url/ios-xctest-run requires an iOS target.")
            if xctest_run and not axe_path:
                # The runner is started only alongside AXe; alone it would leave the session without a screen backend.
                raise ValueError("ios-xctest-run requires ios-axe-path.")
            native_ios = target == "ios" and bool(
                linux_ios or remote_physical_ios or webdriver_url or axe_path or xctest_url or xctest_run
            )
            checked_ios_device = None
            android_backend = None
            remote_ios_driver = None
            if remote_physical_ios:
                from ios_physical_driver import RemotePhysicalIosDriver

                bundle_env = (os.environ.get("UI_TEST_IOS_PAIRING_BUNDLE_ENV") or "UITA_IOS_PAIRING_BUNDLE").strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", bundle_env):
                    raise ValueError(f"Invalid ios-pairing-bundle-env variable name: {bundle_env!r}")
                pairing_bundle = (os.environ.get(bundle_env) or "").strip()
                raw_app_ids = {
                    item.strip() for item in (os.environ.get("UI_TEST_APP_IDS") or "").split(",") if item.strip()
                }
                raw_app_installs = json.loads(os.environ.get("UI_TEST_APP_INSTALLS") or "{}")
                if not isinstance(raw_app_installs, dict):
                    raise ValueError("app-installs must be a JSON object.")
                raw_auto_launch = (os.environ.get("UI_TEST_IOS_AUTO_LAUNCH") or "auto").strip().lower()
                if raw_auto_launch in ("", "auto"):
                    ios_auto_launch = None
                elif raw_auto_launch in ("1", "true", "yes", "on"):
                    ios_auto_launch = True
                elif raw_auto_launch in ("0", "false", "no", "off"):
                    ios_auto_launch = False
                else:
                    raise ValueError(f"Invalid ios-auto-launch value: {raw_auto_launch!r}")
                remote_ios_driver = RemotePhysicalIosDriver(
                    remote_host=remote_ios_host,
                    pairing_bundle=pairing_bundle,
                    backend_mode=ios_backend,
                    expected_udid=device,
                    target_bundle_id=(os.environ.get("UI_TEST_IOS_TARGET_APP") or "").strip(),
                    app_ids=raw_app_ids,
                    app_installs={str(k): str(v) for k, v in raw_app_installs.items()},
                    runner_ipa=(os.environ.get("UI_TEST_IOS_RUNNER_IPA") or "").strip(),
                    runner_host_ipa=(os.environ.get("UI_TEST_IOS_RUNNER_HOST_IPA") or "").strip(),
                    remote_pairing_port=int(os.environ.get("UI_TEST_IOS_REMOTE_PAIRING_PORT") or "49152"),
                    xctest_port=int(os.environ.get("UI_TEST_IOS_XCTEST_PORT") or "58199"),
                    xctest_in_tunnel=(os.environ.get("UI_TEST_IOS_XCTEST_IN_TUNNEL") or "always").strip(),
                    transport_label=(os.environ.get("UI_TEST_IOS_DEVICE_TRANSPORT") or "auto").strip(),
                    reuse_runner=os.environ.get("UI_TEST_IOS_REUSE_RUNNER", "1") != "0",
                    wan_tuning=os.environ.get("UI_TEST_IOS_WAN_TUNING", "1") != "0",
                    auto_launch=ios_auto_launch,
                    session_duration_minutes=duration,
                )
                checked_ios_device = remote_ios_driver.udid
            if os.environ.get("UI_TEST_DEVICE_ISOLATION") == "1":
                from device_isolation import DeviceLockStore, canonical_device_key
                device_id = checked_ios_device or device or target
                if target == "android" and not device:
                    from mobile import Android
                    android_backend = Android("")
                    device_id = android_backend.adb[-1]
                if target == "ios" and not device and not remote_physical_ios and not linux_ios:
                    from mobile import selected_simulator
                    device_id = selected_simulator("")
                    checked_ios_device = device_id
                isolation_store = DeviceLockStore()
                isolation_lease = isolation_store.reserve(
                    canonical_device_key(target, device_id),
                    agent_id=os.environ.get("UI_TEST_AGENT_ID") or f"uita-{os.getpid()}",
                    ttl_ms=(180 * 60 + startup + 600) * 1000,
                )
            if target != "android" and not native_ios:
                setup_desktop(target, processes)
            if (
                target == "ios"
                and not linux_ios
                and not remote_physical_ios
                and not webdriver_url
                and os.environ.get("UI_TEST_IOS_PHYSICAL") != "1"
            ):
                from mobile import open_simulator
                checked_ios_device = open_simulator(checked_ios_device or device)
            exchange = None
            if target in ("linux", "windows", "macos") and os.environ.get("UI_TEST_FILE_EXCHANGE") == "1":
                exchange = Exchange(work / "files")
                os.environ["UI_TEST_EXCHANGE_DIR"] = str(exchange.directory)
            if network_path := os.environ.get("UI_TEST_NETWORK_CONTROL"):
                from network_control import NetworkControl
                network = NetworkControl(Path(network_path), Path(os.environ["RUNNER_TEMP"]))
                network.execute("network.profile.get", {})
            diagnostics = None
            if logs := os.environ.get("UI_TEST_DIAGNOSTIC_LOGS"):
                from diagnostic_sources import DiagnosticSources
                definition = DiagnosticSources(logs, Path(os.environ["RUNNER_TEMP"]))
                if definition.sources:
                    diagnostics = definition
            startup_observation = launch_app(startup)
            if target == "android" or native_ios:
                try:
                    import PIL  # noqa: F401
                except ImportError:
                    pip_install("Pillow==12.2.0")
            if linux_ios:
                backend = driver
            elif remote_ios_driver is not None:
                try:
                    import pymobiledevice3  # noqa: F401
                except ImportError:
                    pip_install("pymobiledevice3==11.69.1")
                remote_ios_driver.start()
                driver = backend = remote_ios_driver
            elif target == "android":
                from mobile import Android
                if webdriver_url:
                    # Android allows one UiAutomation client. UiAutomator2 needs it, so the daemon must not take it.
                    os.environ["UI_TEST_ANDROID_A11Y_DAEMON"] = "0"
                backend = android_backend or Android(device)
                driver = load_driver(backend, target, checked_ios_device=checked_ios_device)
            else:
                backend = None if native_ios else Desktop(target)
                if native_ios:
                    from mobile_driver import MobileDriver
                    driver = MobileDriver(None, target, checked_ios_device=checked_ios_device)
                else:
                    driver = load_driver(backend, target, checked_ios_device=checked_ios_device)
            if linux_ios or remote_ios_driver is not None:
                pass
            elif webdriver_url:
                if target not in ("android", "ios"):
                    raise ValueError("The loopback Appium adapter requires an Android or iOS target.")
                from webdriver_driver import WebDriverMobile
                driver = WebDriverMobile(
                    webdriver_url, json.loads(os.environ["UI_TEST_WEBDRIVER_CAPS"]), driver, target,
                )
                backend = driver
            elif axe_path:
                from ios_axe import AxeSimulator
                xctest_client = None
                if xctest_run:
                    from ios_xctest import XCTestRunnerProcess
                    first_app = next(iter(sorted(driver.app_ids)), "") if getattr(driver, "app_ids", None) else ""
                    xctest_proc = XCTestRunnerProcess(
                        driver.device,
                        is_physical=getattr(driver, "is_physical_ios", False),
                        bundle_id=first_app,
                    )
                    try:
                        xctest_client = xctest_proc.start(xctestrun_path=xctest_run)
                        print(f"UitaXCTestRunner started inside session on 127.0.0.1:{xctest_proc.port}", flush=True)
                        if first_app and not getattr(driver, "is_physical_ios", False):
                            try:
                                driver.simctl("launch", first_app, timeout=15)
                                time.sleep(0.5)
                            except (OSError, RuntimeError, subprocess.SubprocessError):
                                pass
                    except (OSError, RuntimeError, subprocess.SubprocessError) as xc_err:
                        print(f"UitaXCTestRunner unavailable (continuing with AXe only): {xc_err}", flush=True)
                        xctest_proc.close()
                        xctest_proc = None
                elif xctest_url:
                    from ios_xctest import XCTestClient
                    xctest_client = XCTestClient(xctest_url, token=xctest_token)
                driver = backend = AxeSimulator(axe_path, driver, xctest=xctest_client)
            elif xctest_url:
                from ios_xctest import IosXCTestDriver
                driver = backend = IosXCTestDriver(xctest_url, driver, token=xctest_token)
            with Session(digest, backend, target, driver, exchange, network, diagnostics,
                         transport=transport, isolation_store=isolation_store,
                         isolation_lease=isolation_lease, live=live) as session:
                session.startup = startup_observation
                if platform.system() == "Darwin" and target in ("macos", "ios"):
                    try:
                        from macos_tcc import describe, preflight
                        startup_observation["macos_privacy"] = preflight()
                        print(describe(startup_observation["macos_privacy"]), flush=True)
                    except Exception:
                        pass
                    if session.guard_accessibility_alert("startup"):
                        startup_observation["closed_accessibility_alert"] = True
                if platform.system() == "Darwin" and target in ("macos", "ios") and os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
                    try:
                        from desktop_driver import dismiss_macos_host_network_prompt
                        if dismiss_macos_host_network_prompt(driver=driver):
                            startup_observation["dismissed_host_network_prompt"] = True
                            print("Dismissed macOS runner Python local-network prompt.", flush=True)
                    except Exception:
                        pass
                cancelled = (control / "stop").exists
                _initial_capture(session, startup, cancelled)
                serving = threading.Thread(target=session.serve_forever, daemon=True)
                serving.start()
                try:
                    address = transport.start(session, cancelled)
                    if cancelled():
                        raise RuntimeError("Session startup was cancelled.")
                    if platform.system() == "Darwin" and target in ("macos", "ios") and os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
                        try:
                            from desktop_driver import dismiss_macos_host_network_prompt
                            if dismiss_macos_host_network_prompt(driver=driver, fast_check=True):
                                startup_observation["dismissed_host_network_prompt"] = True
                                print("Dismissed macOS runner Python local-network prompt after transport start.", flush=True)
                        except Exception:
                            pass
                    session.control_dir = control
                    session.deadline = time.monotonic() + duration * 60
                    max_dur = min(180, max(duration, int(os.environ.get("UI_TEST_MAX_DURATION", str(min(180, duration + 60))))))
                    session.max_deadline = time.monotonic() + max_dur * 60
                    print(f"UI_SESSION_URL={address}")
                    print(f"{target} session ready for {duration} minute(s) via {transport.kind}")
                    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                        summary.write(f"### Live UI session\n\n[{target}]({address}) · {transport.kind} · {duration} minute(s)\n")
                    data = {
                        "url": address,
                        "target": target,
                        "transport": transport.kind,
                        **transport.metadata(),
                        "session_id": session.id,
                        "expires_unix": int(time.time() + duration * 60),
                    }
                    unpublished = control / "connection.tmp"
                    unpublished.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    unpublished.replace(control / "connection.json")
                    raw_grace = os.environ.get("UI_TEST_HOLD_STARTUP_GRACE")
                    startup_grace = HoldLease.DEFAULT_STARTUP_GRACE
                    if raw_grace:
                        try:
                            startup_grace = max(15, min(900, int(raw_grace)))
                        except ValueError:
                            pass
                    lease = HoldLease(control, startup_grace=startup_grace)
                    while (remaining := session.deadline - time.monotonic()) > 0 and not (control / "stop").exists():
                        if not lease.active():
                            raise RuntimeError("The GitHub hold step stopped renewing its lease.")
                        transport.maintain(session.deadline, lambda: cancelled() or not lease.active())
                        time.sleep(min(remaining, 0.25))
                finally:
                    with session.deadline_lock:
                        session.deadline = 0
                    session.automation.recording.stop.set()
                    session.live.close()
                    session.shutdown()
        finally:
            if xctest_proc is not None:
                try:
                    xctest_proc.close()
                except Exception as error:
                    print(f"XCTest cleanup failed ({type(error).__name__})", flush=True)
            try:
                if transport:
                    try:
                        transport.close()
                    except Exception:
                        print("The session transport could not confirm cleanup", flush=True)
                if network:
                    try:
                        network.execute("network.profile.reset", {})
                    except Exception:
                        print("The isolated link controller could not confirm reset. Its profile lease will expire.", flush=True)
                if remote_ios_driver is not None:
                    try:
                        remote_ios_driver.close()
                    except Exception:
                        print("The remote iOS driver could not complete cleanup", flush=True)
                if hasattr(driver, "close") and driver is not remote_ios_driver:
                    try:
                        driver.close()
                    except Exception:
                        print("The platform driver could not complete cleanup", flush=True)
                if backend is not None and backend is not driver and backend is not remote_ios_driver and hasattr(backend, "close"):
                    try:
                        backend.close()
                    except Exception:
                        print("The session backend could not complete cleanup", flush=True)
                for process in reversed(processes):
                    try:
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError) as error:
                        print(f"Process cleanup failed for PID {process.pid} ({type(error).__name__})", flush=True)
            finally:
                if isolation_store is not None and isolation_lease is not None:
                    try:
                        isolation_store.release(
                            isolation_lease["device_key"],
                            lease_id=isolation_lease["lease_id"],
                            fence_token=isolation_lease["fence_token"],
                        )
                    except Exception as error:
                        print(f"Device reservation release failed ({type(error).__name__})", flush=True)


if __name__ == "__main__":
    control = Path(sys.argv[1])
    outcome = "failure"
    try:
        main(control)
        outcome = "success"
    finally:
        temporary = control / "outcome.tmp"
        temporary.write_text(outcome, encoding="utf-8")
        temporary.replace(control / "outcome")
