"""Desktop provisioning, capture/input backend, and driver bootstrap helpers for UI sessions."""

import re
import sys


def _sess():
    mod = sys.modules.get("session")
    if mod is None:
        import session as mod
    return mod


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
    sess = _sess()
    missing = sess._missing_requirements(requirements)
    if not missing:
        return
    sess._run_pip_install(*missing, timeout=timeout)
    import importlib
    import site

    user_site = site.getusersitepackages()
    if site.ENABLE_USER_SITE and sess.os.path.isdir(user_site) and user_site not in sys.path:
        site.addsitedir(user_site)
    importlib.invalidate_caches()


def setup_desktop(target, processes):
    sess = _sess()
    if target == "linux":
        packages = ("xvfb", "xauth", "xdotool", "xclip", "openbox", "wmctrl",
                    "python3-pyatspi", "at-spi2-core", "dbus-x11")
        installed = sess.subprocess.run(
            ["dpkg-query", "-W", "-f", "${db:Status-Status}\n", *packages],
            capture_output=True, text=True, timeout=5,
        )
        if installed.returncode or installed.stdout.splitlines() != ["installed"] * len(packages):
            # Run timeout as root so it signals apt and its children. Terminating sudo alone can leave the dpkg lock held.
            apt = ("sudo", "timeout", "--kill-after=10s", "210s", "apt-get", "-o", "DPkg::Lock::Timeout=60",
                   "-o", "Acquire::Retries=1", "-o", "Acquire::http::Timeout=20", "-o", "Acquire::https::Timeout=20")
            try:
                sess.run(*apt, "install", "-y", "--no-install-recommends", *packages, timeout=225)
            except sess.subprocess.CalledProcessError:
                sess.run(*apt, "update", timeout=225)
                sess.run(*apt, "install", "-y", "--no-install-recommends", *packages, timeout=225)
        sess.os.environ.setdefault("QT_LINUX_ACCESSIBILITY_ALWAYS_ON", "1")
        if not sess.os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
            bus = sess.subprocess.Popen(
                ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                stdout=sess.subprocess.PIPE, text=True,
            )
            processes.append(bus)
            try:
                if not sess.select.select([bus.stdout], [], [], 5)[0]:
                    raise RuntimeError("The accessibility D-Bus did not start.")
                address = bus.stdout.readline().strip()
                if not address:
                    raise RuntimeError("The accessibility D-Bus reported no address.")
                sess.os.environ["DBUS_SESSION_BUS_ADDRESS"] = address
            finally:
                bus.stdout.close()
    if target == "linux" and not sess.os.environ.get("DISPLAY"):
        size = sess.os.environ.get("UI_TEST_DISPLAY_SIZE", "1280x800")
        if not re.fullmatch(r"\d{3,4}x\d{3,4}", size) or any(not 480 <= int(x) <= 3840 for x in size.split("x")):
            raise ValueError("display-size must be WIDTHxHEIGHT with dimensions from 480 to 3840.")
        read_fd, write_fd = sess.os.pipe()
        try:
            processes.append(sess.subprocess.Popen(
                ["Xvfb", "-displayfd", str(write_fd), "-screen", "0", f"{size}x24", "-nolisten", "tcp"],
                pass_fds=(write_fd,),
            ))
        except BaseException:
            sess.os.close(read_fd)
            raise
        finally:
            sess.os.close(write_fd)
        with sess.os.fdopen(read_fd) as pipe:
            if not sess.select.select([pipe], [], [], 8)[0]:
                raise RuntimeError("Xvfb did not report readiness.")
            display = pipe.readline().strip()
        if not display.isdecimal():
            raise RuntimeError("Xvfb did not allocate a display")
        sess.os.environ["DISPLAY"] = f":{display}"
        processes.append(sess.subprocess.Popen(
            ["openbox"], stdout=sess.subprocess.DEVNULL, stderr=sess.subprocess.DEVNULL,
        ))
        wm_ready = sess.time.monotonic() + 5
        while sess.time.monotonic() < wm_ready:
            if sess.subprocess.run(
                ["wmctrl", "-m"], timeout=5, stdout=sess.subprocess.DEVNULL, stderr=sess.subprocess.DEVNULL,
            ).returncode == 0:
                break
            sess.time.sleep(0.1)
    deps = ["Pillow==12.2.0"]
    if target in ("windows", "ios"):
        deps.append("PyAutoGUI==0.9.54")
    if target in ("macos", "ios"):
        deps.append("pyobjc-framework-Quartz==12.1")
    if target == "macos":
        deps.append("pyobjc-framework-ApplicationServices==12.1")
    sess.pip_install(*deps)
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
        sess = _sess()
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
            sess.run("xdotool", "mousemove", str(x), str(y))
            if kind == "click":
                sess.run("xdotool", "click", "1")
            else:
                sess.run("xdotool", "mousedown", "1")
                try:
                    self.interpolate(points, duration, lambda x, y: sess.run("xdotool", "mousemove", str(x), str(y)))
                finally:
                    sess.run("xdotool", "mouseup", "1")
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
        sess = _sess()
        (x1, y1), (x2, y2) = points
        for step in range(1, 13):
            sess.time.sleep(duration / 12)
            move(round(x1 + (x2 - x1) * step / 12), round(y1 + (y2 - y1) * step / 12))

    def type_text(self, text):
        if self.target in ("windows", "ios"):
            self.gui.write(text, interval=0.025)
        elif self.target == "linux":
            _sess().run("xdotool", "type", "--clearmodifiers", "--", text)
        else:
            q = self.quartz
            for character in text:
                for down in (True, False):
                    event = q.CGEventCreateKeyboardEvent(None, 0, down)
                    length = len(character.encode("utf-16-le")) // 2
                    q.CGEventKeyboardSetUnicodeString(event, length, character)
                    q.CGEventPost(q.kCGHIDEventTap, event)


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
    sess = _sess()
    if target in ("android", "ios"):
        from desktop_driver import DesktopDriver
        from mobile_driver import MobileDriver
        mobile = MobileDriver(backend, target, checked_ios_device=checked_ios_device)
        return sess.SimulatorDriver(mobile, DesktopDriver(backend, target)) if target == "ios" else mobile
    from app_processes import DesktopApps
    from desktop_driver import DesktopDriver
    return DesktopApps(DesktopDriver(backend, target), sess.os.environ.get("UI_TEST_DESKTOP_APPS", "{}"))
