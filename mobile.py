"""UI input and framebuffer capture on local mobile simulators."""

import io
import json
from shlex import quote
import struct
import subprocess
from uuid import UUID


def output(*args, timeout=20, stderr=None):
    return subprocess.check_output(args, timeout=timeout, stderr=stderr)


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

    def capture(self):
        if self.adb[-1].startswith("emulator-") and not getattr(self, "raw_unavailable", False):
            try:
                image = raw_screencap_image(output(*self.adb, "exec-out", "screencap", timeout=15))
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
        return output(*self.adb, "exec-out", "screencap", "-p")

    # Screen captures run beside adb input and accessibility calls, at a reduced rate while a command runs.
    live_policy = {"exclusive": False, "min_interval": 0.1, "duty": 0.35, "busy_interval": 0.75}

    def live_capture(self, _max_edge):
        """Frame for live view. A local emulator sends its raw framebuffer and skips the PNG encoder in the guest."""
        if self.adb[-1].startswith("emulator-") and not getattr(self, "raw_unavailable", False):
            image = raw_screencap_image(output(*self.adb, "exec-out", "screencap", timeout=10))
            if image is not None:
                return image
            self.raw_unavailable = True
        return output(*self.adb, "exec-out", "screencap", "-p", timeout=10)

    def pointer(self, kind, points, duration):
        coords = " ".join(str(value) for point in points for value in point)
        command = f"tap {coords}" if kind == "click" else f"swipe {coords} {round(duration * 1000)}"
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
