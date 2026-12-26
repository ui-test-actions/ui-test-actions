"""UI input and framebuffer capture on local mobile simulators."""

import io
import json
from shlex import quote
import struct
import subprocess
from uuid import UUID


def output(*args, timeout=20, stderr=None):
    return subprocess.check_output(args, timeout=timeout, stderr=stderr)


_DEFAULT_OUTPUT = output


def raw_screencap_image(data):
    """Decode `screencap` raw output: a 12 or 16 byte header, then RGBA_8888 or RGBX_8888 pixels."""
    if len(data) < 16:
        return None
    width, height, pixel_format = struct.unpack("<III", data[:12])
    if not (0 < width <= 8192 and 0 < height <= 8192) or pixel_format not in (1, 2):
        return None
    header = len(data) - width * height * 4
    if header not in (12, 16):
        return None
    from PIL import Image
    # One pass from the framebuffer's RGBX bytes into an RGB image, without an intermediate copy of the input.
    return Image.frombytes("RGB", (width, height), memoryview(data)[header:], "raw", "RGBX", 0, 1)


def select_device(requested, available, kind):
    if requested:
        if requested not in available:
            raise RuntimeError(f"Requested {kind} is unavailable")
        return requested
    if len(available) != 1:
        raise RuntimeError(f"Expected one {kind}, or set the device input")
    return available[0]


class Android:
    def __init__(self, device):
        listing_raw = output("adb", "devices", "-l").decode("utf-8", errors="replace")
        from physical_devices import parse_adb_devices_long
        parsed = parse_adb_devices_long(listing_raw)
        if device:
            match = next((d for d in parsed if d["id"] == device), None)
            if match and not match["ready"]:
                raise RuntimeError(
                    f"Android device '{device}' is {match['state']}: {match.get('hint', 'reconnect or authorize')}"
                )
        online = [d["id"] for d in parsed if d["ready"]]
        if not online and parsed:
            states = ", ".join(f"{d['id']}={d['state']}" for d in parsed)
            raise RuntimeError(f"No ready Android ADB devices ({states}); authorize USB debugging or reconnect.")
        serial = select_device(device, online, "online ADB device")
        self.adb = ("adb", "-s", serial)
        self.transport = next(entry["transport"] for entry in parsed if entry["id"] == serial)
        self.daemon = None

    def _wire_exec_out(self, command, *, timeout=15.0):
        """Use direct ADB server TCP socket when `output` is not mocked, returning None to fall back."""
        if output is not _DEFAULT_OUTPUT or len(self.adb) < 3 or self.adb[0] != "adb":
            return None
        try:
            import adb_wire
            return adb_wire.exec_out(self.adb[-1], command, timeout=timeout)
        except Exception:
            return None

    def _wire_shell(self, command, *, timeout=20.0, raise_on_nonzero=False):
        if output is not _DEFAULT_OUTPUT or len(self.adb) < 3 or self.adb[0] != "adb":
            return None
        import adb_wire
        try:
            rc, stdout, _ = adb_wire.shell_v2(self.adb[-1], command, timeout=timeout)
            if rc == 0:
                return stdout
            if raise_on_nonzero:
                raise RuntimeError(f"adb shell failed with status {rc}")
            return None
        except adb_wire.AdbWireInterrupted:
            if raise_on_nonzero:
                raise RuntimeError("adb shell interrupted after dispatch; outcome unknown") from None
            return None
        except adb_wire.AdbWireUnavailable:
            return None
        except TimeoutError:
            if raise_on_nonzero:
                raise RuntimeError("adb shell timed out; outcome unknown") from None
            return None
        except RuntimeError:
            if raise_on_nonzero:
                raise
            return None
        except Exception:
            return None

    def capture(self):
        daemon = getattr(self, "daemon", None)
        if daemon is not None:
            try:
                shot = daemon.screenshot(fmt="png", max_edge=0)
                if shot and shot.startswith(b"\x89PNG\r\n\x1a\n"):
                    return shot
            except Exception:
                pass
        if self.adb[-1].startswith("emulator-") and not getattr(self, "raw_unavailable", False):
            try:
                raw_bytes = self._wire_exec_out("screencap", timeout=15.0)
                if raw_bytes is None:
                    raw_bytes = output(*self.adb, "exec-out", "screencap", timeout=15)
                image = raw_screencap_image(raw_bytes)
            except ImportError:
                image = None
            else:
                if image is not None:
                    buf = io.BytesIO()
                    try:
                        image.save(buf, "PNG", compress_level=1)
                    except TypeError:
                        image.save(buf, "PNG")
                    return buf.getvalue()
                self.raw_unavailable = True
        wire_png = self._wire_exec_out("screencap -p", timeout=20.0)
        if wire_png and wire_png.startswith(b"\x89PNG\r\n\x1a\n"):
            return wire_png
        return output(*self.adb, "exec-out", "screencap", "-p")

    # Screen captures run beside adb input and accessibility calls, at a reduced rate while a command runs.
    live_policy = {"exclusive": False, "min_interval": 0.1, "duty": 0.35, "busy_interval": 0.75}

    def live_capture(self, max_edge):
        """Frame for live view: hardware daemon JPEG when attached (PNG when Pillow is absent),
        else direct raw framebuffer / PNG."""
        daemon = getattr(self, "daemon", None)
        if daemon is not None:
            try:
                import PIL.Image  # noqa: F401
                fmt, magic = "jpeg", b"\xff\xd8"
            except ImportError:
                fmt, magic = "png", b"\x89PNG\r\n\x1a\n"
            try:
                shot = daemon.screenshot(fmt=fmt, quality=75, max_edge=int(max_edge or 0))
                if shot and shot.startswith(magic):
                    return shot
            except Exception:
                pass
        if self.adb[-1].startswith("emulator-") and not getattr(self, "raw_unavailable", False):
            try:
                raw_bytes = self._wire_exec_out("screencap", timeout=10.0)
                if raw_bytes is None:
                    raw_bytes = output(*self.adb, "exec-out", "screencap", timeout=10)
                image = raw_screencap_image(raw_bytes)
            except ImportError:
                image = None
            else:
                if image is not None:
                    return image
                self.raw_unavailable = True
        wire_png = self._wire_exec_out("screencap -p", timeout=10.0)
        if wire_png and wire_png.startswith(b"\x89PNG\r\n\x1a\n"):
            return wire_png
        return output(*self.adb, "exec-out", "screencap", "-p", timeout=10)

    def pointer(self, kind, points, duration):
        coords = " ".join(str(value) for point in points for value in point)
        command = f"tap {coords}" if kind == "click" else f"swipe {coords} {round(duration * 1000)}"
        # Do not silently replay a mutating tap/swipe via CLI if adb_wire actually ran it and got rc != 0.
        if self._wire_shell(f"input {command}", raise_on_nonzero=True) is not None:
            return
        output(*self.adb, "shell", f"input {command}")

    def type_text(self, text):
        # Android input interprets %s as a space. Send literal percent signs separately.
        escaped = quote(text.replace(" ", "%s"))
        if "%s" not in text:
            output(*self.adb, "shell", f"input text {escaped}", stderr=subprocess.DEVNULL)
            return
        parts = text.split("%s")
        commands = []
        for index, part in enumerate(parts):
            if index:
                commands.extend(("input text '%'", "input text 's'"))
            if part:
                commands.append("input text " + quote(part.replace(" ", "%s")))
        output(*self.adb, "shell", " && ".join(commands), stderr=subprocess.DEVNULL)


def simulator_startup_output(*args):
    for timeout in (20, 40):
        try:
            return output(*args, timeout=timeout)
        except subprocess.TimeoutExpired:
            if timeout == 40:
                raise


def open_simulator(device):
    udid = selected_simulator(device)
    simulator_startup_output("open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", udid)
    return udid


def selected_simulator(requested):
    if requested:
        try:
            udid = str(UUID(requested)).upper()
            processes = output("xcrun", "simctl", "spawn", udid, "launchctl", "list",
                               timeout=18, stderr=subprocess.DEVNULL)
        except (ValueError, OSError, subprocess.SubprocessError):
            pass
        else:
            for line in processes.splitlines():
                fields = line.split()
                if len(fields) == 3 and fields[0].isdigit() and fields[2] == b"com.apple.SpringBoard":
                    return udid
    booted = json.loads(simulator_startup_output("xcrun", "simctl", "list", "devices", "booted", "-j"))
    devices = [
        item["udid"] for runtime, items in booted["devices"].items()
        if ".iOS-" in runtime for item in items if item["state"] == "Booted"
    ]
    return select_device(requested, devices, "booted iOS simulator")
