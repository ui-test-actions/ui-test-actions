"""Native control for the interactive desktop in a hosted UI session."""

from contextlib import contextmanager, nullcontext
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

from semantics import parse_checked_value


MOUSE_BUTTONS = {"left": 1, "middle": 2, "right": 3}
POINTER_COMMANDS = ("pointer.move", "pointer.click", "pointer.double_tap", "pointer.long_press",
                    "pointer.drag", "pointer.swipe", "pointer.scroll")
CLIPBOARD_COMMANDS = ("text.insert", "text.replace", "text.clear", "clipboard.get", "clipboard.set")
WINDOW_COMMANDS = ("windows.list", "windows.focus", "windows.move_resize", "windows.close",
                   "ui.windows", "ui.active_window", "ui.active_application")
MAX_CLIPBOARD_BYTES = 1024 * 1024
# macOS roles whose click is an AXPress that changes AXValue, and how long to wait for that value to change.
MAC_CHECKABLE_ROLES = ("AXCheckBox", "AXRadioButton")
MAC_PRESS_SETTLE_S = 0.6
# AX errors meaning the press was refused before anything happened, so a coordinate click is still safe.
MAC_PRESS_NOT_PERFORMED = (-25201, -25202, -25205, -25206)  # illegal argument, invalid element, unsupported attribute/action

KEY_ALIASES = {
    "control": "ctrl", "command": "meta", "cmd": "meta", "win": "meta", "super": "meta",
    "option": "alt", "escape": "esc", "return": "enter",
    "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
    "page-up": "pageup", "page-down": "pagedown", "del": "delete", "spacebar": "space",
    "minus": "-", "equal": "=", "leftbracket": "[", "rightbracket": "]", "backslash": "\\",
    "semicolon": ";", "apostrophe": "'", "comma": ",", "period": ".", "slash": "/", "backtick": "`",
}
X11_KEYS = {
    "ctrl": "Control_L", "alt": "Alt_L", "shift": "Shift_L", "meta": "Super_L",
    "esc": "Escape", "enter": "Return", "tab": "Tab", "space": "space",
    "backspace": "BackSpace", "delete": "Delete", "insert": "Insert", "home": "Home",
    "end": "End", "pageup": "Page_Up", "pagedown": "Page_Down", "left": "Left",
    "up": "Up", "right": "Right", "down": "Down", "capslock": "Caps_Lock",
    "menu": "Menu", "printscreen": "Print", "pause": "Pause", "scrolllock": "Scroll_Lock",
    "numlock": "Num_Lock", "-": "minus", "=": "equal", "[": "bracketleft",
    "]": "bracketright", "\\": "backslash", ";": "semicolon", "'": "apostrophe",
    ",": "comma", ".": "period", "/": "slash", "`": "grave",
}
MAC_KEYS = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
    "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
    "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46,
    ".": 47, "tab": 48, "space": 49, "`": 50, "backspace": 51, "esc": 53, "meta": 55,
    "shift": 56, "capslock": 57, "alt": 58, "ctrl": 59, "f17": 64, "f18": 79,
    "f19": 80, "f20": 90, "f5": 96, "f6": 97, "f7": 98, "f3": 99, "f8": 100,
    "f9": 101, "f11": 103, "f13": 105, "f16": 106, "f14": 107, "f10": 109,
    "f12": 111, "f15": 113, "insert": 114, "home": 115, "pageup": 116, "delete": 117,
    "f4": 118, "end": 119, "f2": 120, "pagedown": 121, "f1": 122, "left": 123,
    "right": 124, "down": 125, "up": 126,
}
WINDOWS_KEYS = {"meta": "winleft", "menu": "apps", "printscreen": "printscreen"}
MODIFIERS = ("ctrl", "alt", "shift", "meta")
LINUX_EMPTY_TREE_RETRIES = 3
LINUX_EMPTY_TREE_WAIT_S = 0.3


def os_command(*args, timeout=12, input_data=None, env=None, read=True):
    try:
        return subprocess.run(
            args, input=input_data, check=True, timeout=timeout, env=env,
            stdout=subprocess.PIPE if read else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).stdout
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{Path(args[0]).name} failed with status {error.returncode}") from None
    except subprocess.TimeoutExpired:
        raise subprocess.TimeoutExpired(Path(args[0]).name, timeout) from None


def box(x, y, width, height):
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


class DesktopDriver:
    def __init__(self, legacy, target):
        self.legacy = legacy
        self.target = target
        self.win = WindowsDesktop() if target == "windows" else None
        self.x11_clipboard = target == "linux" and shutil.which("xclip") is not None
        self._x11_session = None
        self._x11_init_attempted = False
        self.x11_windows = target == "linux" and shutil.which("wmctrl") is not None
        if self.x11_windows:
            try:
                os_command("wmctrl", "-m", timeout=2)
            except (RuntimeError, OSError, subprocess.TimeoutExpired):
                self.x11_windows = False
        self.x11_tree = (
            target == "linux" and bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
            and Path("/usr/lib/python3/dist-packages/pyatspi").is_dir()
        )
        self.ax = None
        self.jab = None
        self._win_worker = None
        self._linux_worker = None
        if target == "windows":
            try:
                from windows_jab import WindowsJavaAccessBridge
                self.jab = WindowsJavaAccessBridge()
            except Exception:
                self.jab = None
        if target == "macos":
            try:
                from ApplicationServices import AXIsProcessTrusted
                if AXIsProcessTrusted():
                    self.ax = MacAccessibility()
            except (ImportError, AttributeError, OSError):
                pass

    def _x11(self):
        """Lazily open an in-process X11/XTest session on Linux, returning None to fall back to xdotool."""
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

    def close(self):
        x11 = getattr(self, "_x11_session", None)
        if x11 is not None:
            self._x11_session = None
            try:
                x11.close()
            except Exception:
                pass
        if getattr(self, "jab", None) is not None:
            try:
                self.jab.close()
            except Exception:
                pass
            self.jab = None
        for attr in ("_win_worker", "_linux_worker"):
            proc = getattr(self, attr, None)
            setattr(self, attr, None)
            if proc is not None and proc.poll() is None:
                try:
                    if proc.stdin:
                        proc.stdin.write("QUIT\n")
                        proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
        win_script = getattr(self, "_win_script_path", None)
        if win_script:
            self._win_script_path = None
            try:
                Path(win_script).unlink(missing_ok=True)
            except OSError:
                pass

    def capabilities(self):
        supported = [*POINTER_COMMANDS, "keyboard.press", "device.info"]
        if self.target in ("windows", "macos") or self.x11_clipboard:
            supported.extend(CLIPBOARD_COMMANDS)
        if self.target == "windows" or self.ax or self.x11_windows:
            supported.extend(WINDOW_COMMANDS)
        if self.target == "windows" or self.ax or self.x11_tree:
            supported.append("tree.snapshot")
        return supported

    def execute(self, command, params):
        if command not in self.capabilities():
            raise NotImplementedError("Command is unavailable on this desktop")
        match command:
            case "pointer.move":
                self.move((params["x"], params["y"]), params.get("duration_ms", 0))
            case "pointer.click":
                self.click(params)
            case "pointer.double_tap":
                self.click({"x": params["x"], "y": params["y"], "count": 2,
                            "interval_ms": params.get("interval_ms", 50), "hold_ms": params.get("hold_ms", 0)})
            case "pointer.long_press":
                self.click({"x": params["x"], "y": params["y"], "count": 1,
                            "hold_ms": params.get("duration_ms", 800)})
            case "pointer.drag" | "pointer.swipe":
                self.drag(params)
            case "pointer.scroll":
                self.scroll(params)
            case "keyboard.press":
                self.press(params["keys"])
            case "clipboard.get":
                return {"text": self.clipboard_read()}
            case "clipboard.set":
                self.clipboard_write(params["text"])
            case "text.insert":
                return self.insert(params["text"], params.get("replace", False), sensitive=bool(params.get("_sensitive"))) or {}
            case "text.replace":
                return self.insert(params["text"], True, sensitive=bool(params.get("_sensitive"))) or {}
            case "text.clear":
                return self.insert("", True, sensitive=bool(params.get("_sensitive"))) or {}
            case "tree.snapshot":
                return self.tree(params)
            case "windows.list":
                return {"windows": self.windows()}
            case "ui.windows":
                return {"windows": self._ui_windows()}
            case "ui.active_window":
                wins = self._ui_windows()
                return {"window": next((w for w in wins if w.get("active")), None)}
            case "ui.active_application":
                wins = self._ui_windows()
                active = next((w for w in wins if w.get("active")), None)
                if active is not None:
                    return {"owner_app": active["owner_app"], "pid": active["pid"], "window_id": active["id"]}
                pid = self._foreground_pid()
                return {"owner_app": self._process_name(pid) if pid else "", "pid": pid, "window_id": None}
            case "device.info":
                return self.device_info()
            case "windows.close":
                return self._close_window(params)
            case "windows.focus" | "windows.move_resize":
                return self.window_action(command, params) or {}
        return {}

    WINDOW_CLOSE_WAIT_S = 2.0

    def _close_window(self, params):
        """Ask a window to close and report whether it did. An app can keep a window open (an unsaved
        document asks first, a sheet blocks it), so a sent close request alone is not success (macOS D11)."""
        window_id = params["id"]
        self.window_action("windows.close", params)
        deadline = time.monotonic() + self.WINDOW_CLOSE_WAIT_S
        while True:
            time.sleep(0.15)
            still = next((w for w in self._ui_windows() if w["id"] == window_id), None)
            if still is None:
                return {"closed": True, "window_id": window_id}
            if time.monotonic() >= deadline:
                break
        result = {"closed": False, "window_id": window_id, "reason": "still_open",
                  "hint": "The app kept the window open. Look for a prompt with alert.present or a screenshot."}
        if still.get("blocked"):
            result["blocked"] = True
        return result

    def _foreground(self):
        """Return (window_id, pid) of the foreground window, either part None when it cannot be read."""
        try:
            if self.win:
                return self.win.foreground()
            if self.ax:
                return self.ax.foreground()
            x11 = self._x11()
            if x11 is not None:
                wid = x11.active_window()
                if wid is not None:
                    return wid, None
            # The session installs xdotool and wmctrl, not xprop. xdotool reads _NET_ACTIVE_WINDOW in decimal.
            listing = os_command("xdotool", "getactivewindow", timeout=2).decode("ascii", "replace").strip()
            return (f"0x{int(listing):08x}" if listing.isdigit() and int(listing) else None), None
        except Exception:
            return None, None

    def _foreground_pid(self):
        window_id, pid = self._foreground()
        if pid is None and window_id is not None:
            pid = next((w.get("process_id") for w in self.windows() if _same_window_id(w["id"], window_id)), None)
        return pid

    def _process_name(self, pid):
        cache = self.__dict__.setdefault("_process_names", {})
        if not pid:
            return ""
        if pid not in cache:
            name = ""
            try:
                if self.win:
                    name = self.win.process_name(pid)
                elif self.ax:
                    name = self.ax.process_name(pid)
                else:
                    name = Path(f"/proc/{int(pid)}/comm").read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                name = ""
            if len(cache) > 256:
                cache.clear()
            cache[pid] = name
        return cache[pid]

    def _ui_windows(self):
        """Describe the top-level windows. `owner_app` is the application name and only the foreground window is
        `active` and `focused`. They used to be the pid and the last window listed (macOS D2, Windows D8)."""
        wins = self.windows()
        fg_id, fg_pid = self._foreground()
        result = []
        for idx, win in enumerate(wins):
            pid = win.get("process_id")
            active = fg_id is not None and _same_window_id(win["id"], fg_id)
            result.append({
                "id": win["id"],
                "title": win.get("title", ""),
                "owner_app": win.get("owner_app") or self._process_name(pid) or str(pid or ""),
                "pid": pid,
                "type": "application",
                "bounds": win.get("bounds"),
                "z_order": idx,
                "active": active,
                "focused": active,
                "modal": bool(win.get("modal")),
                "blocked": bool(win.get("blocked")),
                "dismissible": True,
            })
        if fg_id is None and fg_pid is not None:
            # macOS can name the frontmost app before its focused window: mark that app's first window.
            first = next((w for w in result if w["pid"] == fg_pid), None)
            if first is not None:
                first["active"] = first["focused"] = True
        return result

    def device_info(self):
        import platform as _plat
        return {
            "platform": self.target,
            "model": _plat.node() or self.target,
            "device_id": f"desktop-{self.target}",
            "os_version": _plat.release(),
            "api_level": None,
            "form_factor_hardware": "desktop",
            "arch": _plat.machine(),
            "orientation": "landscape",
            "window_size_class": {"width": "expanded", "height": "expanded", "layout_class": "desktop"},
            "driver": {"name": f"desktop_{self.target}", "version": "2.0"},
            "capabilities": sorted(self.capabilities()),
        }

    def cursor(self):
        if self.target == "linux":
            x11 = self._x11()
            if x11 is not None:
                try:
                    return x11.cursor()
                except OSError:
                    pass
            output = os_command("xdotool", "getmouselocation", "--shell").decode("ascii")
            position = dict(line.split("=", 1) for line in output.splitlines())
            return int(position["X"]), int(position["Y"])
        if self.win:
            x, y = self.legacy.gui.position()
            return x, y
        q = self.legacy.quartz
        location = q.CGEventGetLocation(q.CGEventCreate(None))
        return round(location.x), round(location.y)

    def move(self, end, ms=0, held=None, start=None):
        if not ms:
            self.mouse_event("move", end, held)
            return
        if start is None:
            start = self.cursor()
        x1, y1 = start
        x2, y2 = end
        duration = ms / 1000
        steps = min(48, math.ceil(duration * 40))
        mark = time.monotonic()
        for step in range(1, steps + 1):
            position = (round(x1 + (x2 - x1) * step / steps), round(y1 + (y2 - y1) * step / steps))
            time.sleep(max(0, mark + duration * step / steps - time.monotonic()))
            self.mouse_event("move", position, held)

    def click(self, params):
        point = (params["x"], params["y"])
        button = params.get("button", "left")
        count = params.get("count", 1)
        hold = params.get("hold_ms", 0) / 1000
        interval = params.get("interval_ms", 50) / 1000
        self.move(point)
        for index in range(count):
            self.mouse_event("down", point, button, index + 1)
            try:
                if hold:
                    time.sleep(hold)
            finally:
                self.mouse_event("up", point, button, index + 1)
            if index + 1 < count:
                time.sleep(interval)

    def drag(self, params):
        start = (params["x"], params["y"])
        end = (params["end_x"], params["end_y"])
        button = params.get("button", "left")
        self.move(start)
        self.mouse_event("down", start, button)
        try:
            if params.get("hold_ms"):
                time.sleep(params["hold_ms"] / 1000)
            if params.get("points"):
                pts = [(p["x"], p["y"]) for p in params["points"]]
                seg_ms = max(10, params.get("duration_ms", 400) // max(1, len(pts) - 1))
                cur = pts[0]
                for nxt in pts[1:]:
                    self.move(nxt, seg_ms, held=button, start=cur)
                    cur = nxt
                end = pts[-1]
            else:
                self.move(end, params.get("duration_ms", 400), held=button, start=start)
            if params.get("end_hold_ms"):
                time.sleep(params["end_hold_ms"] / 1000)
        finally:
            self.mouse_event("up", end, button)

    def mouse_event(self, action, point, button=None, count=1):
        x, y = point
        if self.target == "linux":
            x11 = self._x11()
            if x11 is not None:
                try:
                    if action == "move":
                        x11.move(x, y)
                    else:
                        x11.mouse_button(MOUSE_BUTTONS[button], action == "down")
                    return
                except OSError:
                    pass
            args = ("mousemove", str(x), str(y)) if action == "move" else ("mouse" + action, str(MOUSE_BUTTONS[button]))
            os_command("xdotool", *args, read=False)
            return
        if self.win:
            if action == "move":
                self.legacy.gui.moveTo(x, y, _pause=False)
            else:
                getattr(self.legacy.gui, "mouse" + action.title())(x, y, button=button, _pause=False)
            return
        q = self.legacy.quartz
        event_button, prefix = {
            "left": (q.kCGMouseButtonLeft, "Left"), "right": (q.kCGMouseButtonRight, "Right"),
            "middle": (q.kCGMouseButtonCenter, "Other"),
        }[button or "left"]
        if action == "move":
            event_name = f"kCGEvent{prefix}MouseDragged" if button else "kCGEventMouseMoved"
        else:
            event_name = f"kCGEvent{prefix}Mouse{action.title()}"
        event = q.CGEventCreateMouseEvent(None, getattr(q, event_name), point, event_button)
        q.CGEventSetIntegerValueField(event, q.kCGMouseEventClickState, count)
        q.CGEventPost(q.kCGHIDEventTap, event)

    def scroll(self, params):
        self.move((params["x"], params["y"]))
        dx, dy = params.get("dx", 0), params.get("dy", 0)
        if self.target == "linux":
            x11 = self._x11()
            for delta, positive, negative in ((dy, 5, 4), (dx, 7, 6)):
                if delta:
                    btn = positive if delta > 0 else negative
                    if x11 is not None:
                        try:
                            x11.click(btn, repeat=abs(delta))
                            continue
                        except OSError:
                            pass
                    os_command(
                        "xdotool", "click", "--repeat", str(abs(delta)), "--delay", "0",
                        str(btn), read=False,
                    )
        elif self.win:
            self.win.scroll(dx, dy)
        else:
            q = self.legacy.quartz
            q.CGEventPost(q.kCGHIDEventTap, q.CGEventCreateScrollWheelEvent(None, q.kCGScrollEventUnitLine, 2, -dy, -dx))

    def press(self, requested):
        keys = [KEY_ALIASES.get(key.lower(), key.lower()) for key in requested]
        if len(keys) != len(set(keys)):
            raise ValueError("A key cannot appear twice in one chord")
        keys.sort(key=lambda key: key not in MODIFIERS)
        if self.target == "linux":
            names = []
            for key in keys:
                if key in X11_KEYS:
                    names.append(X11_KEYS[key])
                elif re.fullmatch(r"[a-z0-9]", key):
                    names.append(key)
                elif re.fullmatch(r"f(?:[1-9]|1[0-9]|2[0-4])", key):
                    names.append(key.upper())
                else:
                    raise ValueError("Unknown key for X11")
            x11 = self._x11()
            if x11 is not None and x11.press_keys(names):
                return
            os_command("xdotool", "key", "--clearmodifiers", "+".join(names), read=False)
        elif self.win:
            names = [WINDOWS_KEYS.get(key, key) for key in keys]
            gui = self.legacy.gui
            if any(not gui.isValidKey(key) for key in names):
                raise ValueError("Unknown key for Windows")
            held = []
            try:
                for name in names:
                    gui.keyDown(name, _pause=False)
                    held.append(name)
            finally:
                for name in reversed(held):
                    gui.keyUp(name, _pause=False)
        else:
            self.mac_press(keys)

    def mac_press(self, keys):
        if any(key not in MAC_KEYS for key in keys):
            raise ValueError("Unknown key for macOS")
        q = self.legacy.quartz
        mask = {
            "ctrl": q.kCGEventFlagMaskControl, "alt": q.kCGEventFlagMaskAlternate,
            "shift": q.kCGEventFlagMaskShift, "meta": q.kCGEventFlagMaskCommand,
        }
        held = []

        def post(key, down):
            flags = 0
            for current in held:
                flags |= mask.get(current, 0)
            event = q.CGEventCreateKeyboardEvent(None, MAC_KEYS[key], down)
            q.CGEventSetFlags(event, flags)
            q.CGEventPost(q.kCGHIDEventTap, event)

        try:
            for key in keys:
                held.append(key)
                post(key, True)
                time.sleep(0.015)
        finally:
            while held:
                post(held.pop(), False)
                time.sleep(0.015)

    def _linux_x11_paste_once(self, text, *, timeout=0.6):
        """Serve a single X11 CLIPBOARD paste via `xclip -loops 1` so password text is
        held only until the target app consumes Ctrl+V, then exits without leaking (#69).
        """
        if "\x00" in text:
            raise ValueError("Clipboard text cannot contain NUL")
        encoded = text.encode("utf-8")
        if len(encoded) > MAX_CLIPBOARD_BYTES:
            raise ValueError("Clipboard text exceeds the session size limit")
        x11 = self._x11() if hasattr(self, "_x11_init_attempted") else None
        prev_owner = None
        if x11 is not None and callable(getattr(x11, "selection_owner", None)):
            try:
                prev_owner = x11.selection_owner("CLIPBOARD")
            except Exception:
                prev_owner = None
        proc = subprocess.Popen(
            ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING", "-loops", "1"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        consumed = False
        try:
            assert proc.stdin is not None
            proc.stdin.write(encoded)
            proc.stdin.close()
            # Wait for xclip to acquire X11 CLIPBOARD ownership before sending Ctrl+V (#154).
            if prev_owner is not None:
                own_deadline = time.monotonic() + 0.4
                while proc.poll() is None and time.monotonic() < own_deadline:
                    try:
                        cur_owner = x11.selection_owner("CLIPBOARD")
                    except Exception:
                        break
                    if cur_owner and cur_owner != prev_owner:
                        break
                    time.sleep(0.005)
            elif proc.poll() is None:
                time.sleep(0.05)
            self.press(["ctrl", "v"])
            try:
                rc = proc.wait(timeout=timeout)
                consumed = (rc == 0)
            except subprocess.TimeoutExpired:
                consumed = False
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        return {"_paste_consumed": consumed}

    def insert(self, text, replace, *, sensitive=False):
        if replace:
            self.press(["meta" if self.target == "macos" else "ctrl", "a"])
        if text:
            if sensitive and self.target == "linux" and not self.win and not self.ax and getattr(self, "x11_clipboard", False):
                try:
                    return self._linux_x11_paste_once(text)
                except OSError:
                    pass
            self.clipboard_write(text)
            self.press(["meta" if self.target == "macos" else "ctrl", "v"])
            if sensitive:
                return {"_paste_consumed": False}
        elif replace:
            self.press(["backspace"])
        return {}

    def clipboard_read(self):
        if self.win:
            return self.win.clipboard_read()
        if self.target == "linux":
            output = os_command("xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING")
        else:
            output = os_command("pbpaste", env={**os.environ, "LC_ALL": "en_US.UTF-8"})
        if len(output) > MAX_CLIPBOARD_BYTES:
            raise RuntimeError("Clipboard text exceeds the session size limit")
        if self.target == "linux":
            # Tk 8.6 can export paired UTF-16 surrogates in X11 UTF8_STRING.
            # Combine adjacent valid pairs and reject other malformed text.
            return output.decode("utf-8", "surrogatepass").encode("utf-16-le", "surrogatepass").decode("utf-16-le")
        return output.decode("utf-8")

    def clipboard_write(self, text):
        if "\x00" in text:
            raise ValueError("Clipboard text cannot contain NUL")
        if len(text.encode("utf-8")) > MAX_CLIPBOARD_BYTES:
            raise ValueError("Clipboard text exceeds the session size limit")
        if self.win:
            self.win.clipboard_write(text)
        elif self.target == "linux":
            os_command("xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING", input_data=text.encode(), read=False)
        else:
            os_command("pbcopy", input_data=text.encode(), env={**os.environ, "LC_ALL": "en_US.UTF-8"}, read=False)

    def windows(self):
        if self.win:
            return self.win.windows()
        if self.ax:
            return self.ax.windows()
        listing = os_command("wmctrl", "-lpGx").decode("utf-8", errors="replace")
        result = []
        for row in listing.splitlines():
            values = row.split(maxsplit=9)
            if len(values) >= 9:
                window_id, _desktop, pid, x, y, width, height, wm_class, _host, *title = values
                window = {
                    "id": window_id, "process_id": max(int(pid), 0), "title": title[0] if title else "",
                    "bounds": box(x, y, width, height),
                }
                if int(pid) <= 0 and wm_class != "N/A":
                    # Some clients (Tk) omit _NET_WM_PID: name the app by its WM_CLASS class instead.
                    window["owner_app"] = wm_class.rsplit(".", 1)[-1]
                result.append(window)
        return result

    def window_action(self, command, params):
        if self.win:
            return self.win.window_action(command, params)
        if self.ax:
            return self.ax.window_action(command, params)
        window_id = params["id"]
        if not re.fullmatch(r"0x[0-9a-fA-F]{1,8}", window_id):
            raise ValueError("Invalid X11 window ID")
        if not any(window["id"] == window_id for window in self.windows()):
            raise LookupError("Window is no longer available")
        if command == "windows.focus":
            os_command("wmctrl", "-ia", window_id, read=False)
            return {"focused": True, "window_id": window_id}
        elif command == "windows.close":
            os_command("wmctrl", "-ic", window_id, read=False)
        else:
            values = ",".join(str(params[key]) for key in ("x", "y", "width", "height"))
            os_command("wmctrl", "-ir", window_id, "-e", "0," + values, read=False)
            # The window manager places the frame, so the client area it reports can be offset by the
            # decorations (Openbox: +1, +20). Answer the geometry it ended at.
            time.sleep(0.15)
            moved = next((window for window in self.windows() if window["id"] == window_id), None)
            return {"window_id": window_id, "bounds": moved["bounds"]} if moved else {"window_id": window_id}
        return {}

    @staticmethod
    def _reap_worker(proc):
        if proc is None:
            return
        for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        else:
            try:
                proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass

    @staticmethod
    def _read_line_with_deadline(proc, timeout):
        """Read one complete newline-terminated line within `timeout` seconds on POSIX and Windows."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        if platform.system() != "Windows":
            import select
            buf = getattr(proc, "_uita_read_buf", None)
            if buf is None:
                buf = bytearray()
                setattr(proc, "_uita_read_buf", buf)
            fd = proc.stdout.fileno()
            while True:
                nl = buf.find(b"\n")
                if nl != -1:
                    line_bytes = bytes(buf[:nl + 1])
                    del buf[:nl + 1]
                    return line_bytes.decode("utf-8", errors="replace")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("Desktop accessibility worker timed out")
                ready, _, _ = select.select([fd], [], [], rem)
                if not ready:
                    raise TimeoutError("Desktop accessibility worker timed out")
                chunk = os.read(fd, 4096)
                if not chunk:
                    if buf:
                        line_bytes = bytes(buf)
                        buf.clear()
                        return line_bytes.decode("utf-8", errors="replace")
                    raise ConnectionResetError("Desktop accessibility worker closed stdout")
                buf.extend(chunk)
        else:
            import threading
            result = []
            err = []

            def _reader():
                try:
                    result.append(proc.stdout.readline())
                except Exception as exc:
                    err.append(exc)

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            t.join(max(0.05, deadline - time.monotonic()))
            if t.is_alive():
                raise TimeoutError("Desktop accessibility worker timed out")
            if err:
                raise err[0]
            line = result[0] if result else ""
            if not line:
                raise ConnectionResetError("Desktop accessibility worker closed stdout")
            return line

    def _start_line_worker(self, argv, *, ready_timeout=12.0):
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        # Wait for the worker's single-line READY handshake within the full deadline.
        try:
            line = self._read_line_with_deadline(proc, ready_timeout).strip()
        except (OSError, TimeoutError, ConnectionResetError):
            line = ""
        if line != "READY":
            self._reap_worker(proc)
            return None
        return proc

    def _query_line_worker(self, attr, argv, limit, *, timeout=10.0):
        proc = getattr(self, attr, None)
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self._reap_worker(proc)
            proc = self._start_line_worker(argv, ready_timeout=12.0)
            setattr(self, attr, proc)
        if proc is None:
            return None
        try:
            proc.stdin.write(f"SNAPSHOT {int(limit)}\n")
            proc.stdin.flush()
            reply = self._read_line_with_deadline(proc, timeout)
            return json.loads(reply.lstrip("\ufeff"))
        except (OSError, ValueError, TimeoutError, ConnectionResetError):
            self._reap_worker(proc)
            setattr(self, attr, None)
            return None

    def _linux_atspi_do_action(self, node_id, action_name="click", *, timeout=5.0):
        """Invoke an AT-SPI Action on a live node via the persistent Linux AT-SPI worker."""
        if self.win or self.ax:
            return None
        proc = getattr(self, "_linux_worker", None)
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self._reap_worker(proc)
            proc = self._start_line_worker(
                ["/usr/bin/python3", str(Path(__file__).resolve()), "--atspi-serve"],
                ready_timeout=10.0,
            )
            self._linux_worker = proc
        if proc is None:
            return None
        safe_id = str(node_id).strip()
        safe_act = re.sub(r"[^a-zA-Z0-9_.-]", "", str(action_name or "click")) or "click"
        try:
            proc.stdin.write(f"DO_ACTION {safe_id} {safe_act}\n")
            proc.stdin.flush()
            reply = self._read_line_with_deadline(proc, timeout)
            parsed = json.loads(reply.lstrip("\ufeff"))
            if isinstance(parsed, dict) and parsed.get("ok"):
                return {
                    "ok": True,
                    "method": "linux_atspi_action",
                    "action": parsed.get("action") or safe_act,
                    "node_id": safe_id,
                }
            return None
        except (OSError, ValueError, TimeoutError, ConnectionResetError):
            self._reap_worker(proc)
            self._linux_worker = None
            return None

    @staticmethod
    def _is_linux_jaw_toolkit(node):
        if not isinstance(node, dict):
            return False
        native = node.get("native") if isinstance(node.get("native"), dict) else {}
        toolkit = str(native.get("toolkit") or "").lower()
        owner = str(node.get("owner_app") or "").lower()
        # Java ATK Wrapper (libatk-wrapper-java, including 0.40's "J2SE-access-bridge") shifts
        # DESKTOP_COORDS/WINDOW_COORDS for nested Swing/AWT/Compose panes (#68).
        if any(tok in toolkit for tok in ("jaw", "java", "swing", "awt", "compose", "j2se", "access-bridge")):
            return True
        if any(tok in owner for tok in ("java", "swing", "awt")):
            return True
        return False

    @staticmethod
    def _is_bounds_outside_window_or_viewport(node, snapshot=None, viewport=None):
        if not isinstance(node, dict):
            return False
        if node.get("offscreen") is True:
            return True
        nb = node.get("bounds")
        if not isinstance(nb, dict):
            return False
        cx = nb["x"] + nb["width"] // 2
        cy = nb["y"] + nb["height"] // 2
        if cx < 0 or cy < 0:
            return True
        if isinstance(snapshot, dict):
            roots = [
                n for n in (snapshot.get("nodes") or ())
                if n.get("parent_id") is None and isinstance(n.get("bounds"), dict)
            ]
            if roots:
                rb = roots[0]["bounds"]
                if not (rb["x"] <= cx <= rb["x"] + rb["width"] and rb["y"] <= cy <= rb["y"] + rb["height"]):
                    return True
                return False
            snap_vp = snapshot.get("viewport")
            if isinstance(snap_vp, (list, tuple)) and len(snap_vp) == 2 and snap_vp[0] > 0 and snap_vp[1] > 0:
                if not (0 <= cx < snap_vp[0] and 0 <= cy < snap_vp[1]):
                    return True
                return False
        if isinstance(viewport, (list, tuple)) and len(viewport) == 2 and viewport[0] > 0 and viewport[1] > 0:
            if not (0 <= cx < viewport[0] and 0 <= cy < viewport[1]):
                return True
        return False

    @classmethod
    def _should_use_linux_atspi_action_click(cls, node, snapshot=None, *, force=False, viewport=None):
        if not isinstance(node, dict) or not str(node.get("id") or "").startswith("atspi:"):
            return False
        native = node.get("native") if isinstance(node.get("native"), dict) else {}
        atspi_actions = native.get("atspi_actions") or node.get("actions") or []
        action_lows = {str(a).strip().lower() for a in atspi_actions if a}
        if not (action_lows & {"click", "press", "activate", "toggle", "jump"}):
            return False
        if force or os.environ.get("UI_TEST_LINUX_ATSPI_ACTION_CLICK") == "1":
            return True
        if cls._is_linux_jaw_toolkit(node):
            return True
        if cls._is_bounds_outside_window_or_viewport(node, snapshot, viewport=viewport):
            return True
        return False

    @classmethod
    def _should_use_linux_atspi_focus(cls, node, snapshot=None, *, force=False, viewport=None):
        if not isinstance(node, dict) or not str(node.get("id") or "").startswith("atspi:"):
            return False
        if force or os.environ.get("UI_TEST_LINUX_ATSPI_ACTION_CLICK") == "1":
            return True
        if cls._is_linux_jaw_toolkit(node):
            return True
        if cls._is_bounds_outside_window_or_viewport(node, snapshot, viewport=viewport):
            return True
        return False

    def _driver_viewport(self):
        sz = getattr(getattr(self, "legacy", None), "size", None)
        if isinstance(sz, (list, tuple)) and len(sz) == 2 and sz[0] > 0 and sz[1] > 0:
            return (int(sz[0]), int(sz[1]))
        return None

    def try_semantic_click(self, node, snapshot=None, *, force=False):
        """Perform a toolkit-native semantic click when coordinates are unreliable (e.g. Linux Java ATK Wrapper).

        On macOS a checkbox or radio button is pressed through AXPress: WebKit may report a checkbox frame
        that spans its label, so the centre of that frame can miss the control (#49).
        """
        if self.ax and node.get("role") in ("checkbox", "radiobutton", "radio", "switch"):
            press = getattr(self.ax, "press_checkable", None)
            if callable(press):
                return press(node)
            return None
        if not self.win and not self.ax:
            if self._should_use_linux_atspi_action_click(node, snapshot, force=force, viewport=self._driver_viewport()):
                return self._linux_atspi_do_action(node["id"], "click")
        return None

    def try_semantic_focus(self, node, snapshot=None, *, force=False):
        """Focus a node via toolkit-native accessibility (e.g. Linux AT-SPI Component.grabFocus for JAW #68)."""
        if not self.win and not self.ax:
            if self._should_use_linux_atspi_focus(node, snapshot, force=force, viewport=self._driver_viewport()):
                return self._linux_atspi_do_action(node["id"], "focus")
        return None

    def tree(self, params=None):
        params = params or {}
        limit = max(1, min(int(params.get("limit") or 600), 2500))
        t0 = time.monotonic()
        if self.win:
            fg_hwnd, fg_pid, fg_class = self.win.foreground_window_info()
            jab = getattr(self, "jab", None)
            jab_data = None
            is_jvm_fg = False
            if fg_hwnd and fg_class:
                try:
                    from windows_jab import is_jvm_window_class
                    is_jvm_fg = is_jvm_window_class(fg_class)
                except Exception:
                    is_jvm_fg = False
            if is_jvm_fg and jab is not None and getattr(jab, "available", False):
                try:
                    jab_data = jab.snapshot_hwnd(fg_hwnd, pid=fg_pid, limit=limit)
                except Exception:
                    jab_data = None
            if jab_data and jab_data.get("nodes"):
                t1 = time.monotonic()
                data = jab_data
                engine = "windows_jab"
            else:
                win_script = getattr(self, "_win_script_path", None)
                if not win_script or not Path(win_script).is_file():
                    import tempfile
                    fd, win_script = tempfile.mkstemp(prefix="uita-win-tree-", suffix=".ps1")
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
                            fh.write(WINDOWS_TREE_SERVER)
                    except Exception:
                        try:
                            Path(win_script).unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    self._win_script_path = win_script
                data = self._query_line_worker(
                    "_win_worker",
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", win_script],
                    limit,
                    timeout=12.0,
                )
                if data is not None:
                    t1 = time.monotonic()
                    engine = "windows_uia_worker"
                else:
                    import tempfile
                    fd, oneshot_script = tempfile.mkstemp(prefix="uita-win-once-", suffix=".ps1")
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
                            fh.write(WINDOWS_TREE)
                        encoded = os_command(
                            "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                            "-File", oneshot_script, timeout=14,
                        )
                    finally:
                        try:
                            Path(oneshot_script).unlink(missing_ok=True)
                        except OSError:
                            pass
                    t1 = time.monotonic()
                    data = json.loads(encoded.decode("utf-8-sig"))
                    engine = "windows_uia"
                if is_jvm_fg and isinstance(data, dict) and len(data.get("nodes") or ()) <= 3:
                    data["jab_hint"] = (
                        "Foreground window is a JVM window (" + fg_class + ") exposing only a shallow UIA frame. "
                        "Bundle jdk.accessibility and enable Java Access Bridge (`jabswitch -enable`) for full semantics."
                    )
        elif self.ax:
            data = self.ax.tree(limit=limit, window_id=params.get("window_id"))
            if (
                os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0"
                and isinstance(data, dict)
                and _find_macos_host_network_prompt_deny_button(data.get("nodes") or ()) is not None
            ):
                if dismiss_macos_host_network_prompt(ax=self.ax, driver=self, nodes=data.get("nodes")):
                    data = self.ax.tree(limit=limit, window_id=params.get("window_id"))
            t1 = time.monotonic()
            engine = "macos_ax"
        else:
            # Right after an app maps its window, the accessibility registry can still list no application,
            # and the worker answers an empty tree. An empty desktop is never the real state of a session,
            # so read it again briefly before answering (Linux report D6).
            use_worker = os.environ.get("UI_TEST_LINUX_ATSPI_WORKER", "1").strip().lower() not in (
                "0", "false", "no", "off",
            )
            data = None
            if use_worker:
                for attempt in range(LINUX_EMPTY_TREE_RETRIES + 1):
                    data = self._query_line_worker(
                        "_linux_worker",
                        ["/usr/bin/python3", str(Path(__file__).resolve()), "--atspi-serve"],
                        limit,
                        timeout=12.0,
                    )
                    if data is None or not isinstance(data, dict) or data.get("nodes") or attempt == LINUX_EMPTY_TREE_RETRIES:
                        break
                    time.sleep(LINUX_EMPTY_TREE_WAIT_S)
            if data is not None:
                t1 = time.monotonic()
                engine = "linux_atspi_worker"
            else:
                encoded = os_command("/usr/bin/python3", str(Path(__file__).resolve()), "--atspi", timeout=14)
                t1 = time.monotonic()
                data = json.loads(encoded.decode("utf-8"))
                engine = "linux_atspi"
        t2 = time.monotonic()
        if isinstance(data, list):
            data = {"nodes": data}
        if isinstance(data, dict):
            if params.get("include_hidden") is False and isinstance(data.get("nodes"), list):
                data["nodes"] = [n for n in data["nodes"] if n.get("visible", True)]
            data["performance"] = {
                "engine": engine,
                "extract_ms": round((t1 - t0) * 1000, 2),
                "normalize_ms": round((t2 - t1) * 1000, 2),
                "total_ms": round((t2 - t0) * 1000, 2),
                "cache_hit": False,
            }
        return data


def _same_window_id(a, b):
    """Compare window ids, treating X11 and Windows hex ids with different zero padding as equal."""
    if a == b:
        return True
    try:
        if str(a).lower().startswith("0x") and str(b).lower().startswith("0x"):
            return int(str(a), 16) == int(str(b), 16)
    except ValueError:
        pass
    return False


class WindowsDesktop:
    def __init__(self):
        wt = wintypes
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.memory = ctypes.WinDLL("kernel32", use_last_error=True)
        self.enum_callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        signatures = (
            (self.user, "OpenClipboard", wt.BOOL, wt.HWND),
            (self.user, "CloseClipboard", wt.BOOL),
            (self.user, "EmptyClipboard", wt.BOOL),
            (self.user, "GetClipboardData", wt.HANDLE, wt.UINT),
            (self.user, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE),
            (self.user, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT),
            (self.user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
             ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID),
            (self.user, "DestroyWindow", wt.BOOL, wt.HWND),
            (self.user, "EnumWindows", wt.BOOL, self.enum_callback, wt.LPARAM),
            (self.user, "IsWindowVisible", wt.BOOL, wt.HWND),
            (self.user, "GetWindowTextLengthW", ctypes.c_int, wt.HWND),
            (self.user, "GetWindowTextW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int),
            (self.user, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int),
            (self.user, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT)),
            (self.user, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD)),
            (self.user, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int),
            (self.user, "SetForegroundWindow", wt.BOOL, wt.HWND),
            (self.user, "GetForegroundWindow", wt.HWND),
            (self.user, "MoveWindow", wt.BOOL, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.BOOL),
            (self.user, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM),
            (self.user, "GetWindow", wt.HWND, wt.HWND, wt.UINT),
            (self.user, "GetAncestor", wt.HWND, wt.HWND, wt.UINT),
            (self.user, "IsWindowEnabled", wt.BOOL, wt.HWND),
            (self.memory, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD),
            (self.memory, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR,
             ctypes.POINTER(wt.DWORD)),
            (self.memory, "CloseHandle", wt.BOOL, wt.HANDLE),
            (self.user, "mouse_event", None, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t),
            (self.memory, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR),
            (self.memory, "GlobalAlloc", wt.HGLOBAL, wt.UINT, ctypes.c_size_t),
            (self.memory, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL),
            (self.memory, "GlobalLock", wt.LPVOID, wt.HGLOBAL),
            (self.memory, "GlobalUnlock", wt.BOOL, wt.HGLOBAL),
            (self.memory, "GlobalSize", ctypes.c_size_t, wt.HGLOBAL),
        )
        for library, name, returns, *types in signatures:
            function = getattr(library, name)
            function.restype = returns
            function.argtypes = types

    @contextmanager
    def clipboard(self):
        owner = self.user.CreateWindowExW(
            0, "Static", "", 0, 0, 0, 0, 0, None, None, self.memory.GetModuleHandleW(None), None,
        )
        if not owner:
            raise OSError("Could not create the Windows clipboard owner")
        try:
            deadline = time.monotonic() + 0.5
            while not self.user.OpenClipboard(owner):
                if time.monotonic() >= deadline:
                    raise OSError("The Windows clipboard is busy")
                time.sleep(0.025)
            try:
                yield
            finally:
                self.user.CloseClipboard()
        finally:
            self.user.DestroyWindow(owner)

    @contextmanager
    def global_buffer(self, handle):
        pointer = self.memory.GlobalLock(handle)
        if not pointer:
            raise OSError("Could not lock clipboard memory")
        try:
            yield pointer
        finally:
            self.memory.GlobalUnlock(handle)

    def clipboard_read(self):
        cf_unicode_text = 13
        with self.clipboard():
            if not self.user.IsClipboardFormatAvailable(cf_unicode_text):
                return ""
            handle = self.user.GetClipboardData(cf_unicode_text)
            if not handle:
                raise OSError("Could not read the Windows clipboard")
            size = self.memory.GlobalSize(handle)
            if size > 2 * MAX_CLIPBOARD_BYTES + 1024:
                raise RuntimeError("Clipboard text exceeds the session size limit")
            with self.global_buffer(handle) as pointer:
                data = ctypes.string_at(pointer, size - size % 2)
        end = next((i for i, unit in enumerate(memoryview(data).cast("H")) if not unit), None)
        if end is None:
            raise OSError("Windows clipboard text is missing its terminator")
        return data[:2 * end].decode("utf-16-le").replace("\r\n", "\n")

    def clipboard_write(self, text):
        cf_unicode_text = 13
        moveable = 0x0002
        native = text.replace("\r\n", "\n").replace("\n", "\r\n")
        data = (native + "\x00").encode("utf-16-le")
        handle = self.memory.GlobalAlloc(moveable, len(data))
        if not handle:
            raise OSError("Could not allocate clipboard memory")
        try:
            with self.global_buffer(handle) as pointer:
                ctypes.memmove(pointer, data, len(data))
            with self.clipboard():
                if not self.user.EmptyClipboard() or not self.user.SetClipboardData(cf_unicode_text, handle):
                    raise OSError("Could not update the Windows clipboard")
                handle = None
        finally:
            if handle:
                self.memory.GlobalFree(handle)

    def scroll(self, dx, dy):
        for flags, delta in ((0x0800, -dy), (0x1000, dx)):
            if delta:
                self.user.mouse_event(flags, 0, 0, (delta * 120) & 0xffffffff, 0)

    def foreground_window_info(self):
        """Return (hwnd, pid, class_name) for the current foreground Windows HWND."""
        try:
            hwnd = self.user.GetForegroundWindow()
            if not hwnd:
                return 0, 0, ""
            pid = wintypes.DWORD(0)
            self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            cls_buf = ctypes.create_unicode_buffer(256)
            length = self.user.GetClassNameW(hwnd, cls_buf, len(cls_buf))
            return int(hwnd), int(pid.value), cls_buf.value[:length] if length > 0 else ""
        except Exception:
            return 0, 0, ""

    def windows(self):
        result = []

        @self.enum_callback
        def collect(window, _):
            if not self.user.IsWindowVisible(window):
                return True
            length = self.user.GetWindowTextLengthW(window)
            if not length:
                return True
            title = ctypes.create_unicode_buffer(min(length, 2048) + 1)
            self.user.GetWindowTextW(window, title, len(title))
            rect = wintypes.RECT()
            if not self.user.GetWindowRect(window, ctypes.byref(rect)):
                return True
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            # A modal dialog disables the window that owns it (MessageBox, a Save prompt).
            owner = self.user.GetWindow(window, 4)  # GW_OWNER
            modal = bool(owner) and not self.user.IsWindowEnabled(owner)
            entry = {
                "id": f"0x{window:x}", "title": title.value, "process_id": pid.value,
                "bounds": box(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                "modal": modal,
            }
            if modal:
                entry["owner_id"] = f"0x{owner:x}"
            result.append(entry)
            return len(result) < 100

        self.user.EnumWindows(collect, 0)
        blocked = {w["owner_id"] for w in result if w.get("owner_id")}
        for w in result:
            if w["id"] in blocked:
                w["blocked"] = True
        return result

    def foreground(self):
        hwnd = self.user.GetForegroundWindow()
        if not hwnd:
            return None, None
        root = self.user.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
        pid = wintypes.DWORD(0)
        self.user.GetWindowThreadProcessId(root, ctypes.byref(pid))
        return f"0x{root:x}", (int(pid.value) or None)

    def process_name(self, pid):
        handle = self.memory.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not self.memory.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            name = buffer.value.replace("/", "\\").rsplit("\\", 1)[-1]
            return name[:-4] if name.lower().endswith(".exe") else name
        finally:
            self.memory.CloseHandle(handle)

    def window_action(self, command, params):
        window_id = params["id"]
        if not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", window_id):
            raise ValueError("Invalid Windows window ID")
        handle = int(window_id, 16)
        if not any(int(window["id"], 16) == handle for window in self.windows()):
            raise LookupError("Window is no longer available")
        if command == "windows.focus":
            self.user.ShowWindow(handle, 9)  # SW_RESTORE
            result = self.user.SetForegroundWindow(handle)
            if not result:
                raise OSError("Windows refused the window operation")
            verified = False
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                if self.user.GetForegroundWindow() == handle:
                    verified = True
                    break
                time.sleep(0.04)
            return {"focused": True, "verified": verified, "window_id": window_id}
        elif command == "windows.close":
            result = self.user.PostMessageW(handle, 0x0010, 0, 0)  # WM_CLOSE
        else:
            result = self.user.MoveWindow(handle, params["x"], params["y"], params["width"], params["height"], True)
        if not result:
            raise OSError("Windows refused the window operation")
        return {}


WINDOWS_TREE_CORE = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$elementType = [System.Windows.Automation.AutomationElement]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$desktop = $elementType::RootElement
# The managed UIA client has no proxies for classic Win32 controls: a Button, Edit or Static is a bare "pane" with
# no state, and menus and list rows are missing (Windows report D3, D5, D9, D10). MSAA (oleacc) describes them.
$msaaSrc = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Accessibility;
public static class UitaMsaa {
    [DllImport("oleacc.dll")] static extern int AccessibleObjectFromWindow(IntPtr hwnd, uint id, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IAccessible acc);
    [DllImport("oleacc.dll")] static extern int AccessibleChildren(IAccessible parent, int start, int count, [Out] object[] children, out int obtained);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    static Guid iid = new Guid("618736E0-3C3D-11CF-810C-00AA00389B71");
    public class Item { public int Role; public int State; public string Name = ""; public string Value = ""; public int X; public int Y; public int W; public int H; public int ChildId; }
    static IAccessible FromWindow(long hwnd, uint objid) {
        IAccessible acc;
        try { return AccessibleObjectFromWindow(new IntPtr(hwnd), objid, ref iid, out acc) == 0 ? acc : null; } catch { return null; }
    }
    static Item Describe(IAccessible acc, object child) {
        var item = new Item();
        try { object role = acc.get_accRole(child); if (role is int) item.Role = (int)role; } catch {}
        try { object state = acc.get_accState(child); if (state is int) item.State = (int)state; } catch {}
        try { item.Name = acc.get_accName(child) ?? ""; } catch {}
        try { item.Value = acc.get_accValue(child) ?? ""; } catch {}
        try { int x, y, w, h; acc.accLocation(out x, out y, out w, out h, child); item.X = x; item.Y = y; item.W = w; item.H = h; } catch {}
        return item;
    }
    public static Item Self(long hwnd) {
        var acc = FromWindow(hwnd, 0xFFFFFFFC);
        return acc == null ? null : Describe(acc, 0);
    }
    // Rows, tabs and menu items are simple MSAA children of their control, not windows that UIA walks.
    public static List<Item> Children(long hwnd, bool menuBar, bool objects, int limit) {
        var result = new List<Item>();
        var acc = FromWindow(hwnd, menuBar ? 0xFFFFFFFD : 0xFFFFFFFC);
        if (acc == null) return result;
        int count = 0;
        try { count = Math.Min(acc.accChildCount, limit); } catch { return result; }
        if (count <= 0) return result;
        var children = new object[count];
        int got;
        try { if (AccessibleChildren(acc, 0, count, children, out got) != 0) return result; } catch { return result; }
        for (int i = 0; i < got && result.Count < limit; i++) {
            if (children[i] is int) {
                var item = Describe(acc, children[i]);
                item.ChildId = (int)children[i];
                result.Add(item);
            } else if (objects && children[i] is IAccessible) {
                // A menu entry that opens a submenu is a child object, not a simple child id.
                var item = Describe((IAccessible)children[i], 0);
                item.ChildId = i + 1;
                result.Add(item);
            }
        }
        return result;
    }
    public static long Foreground() {
        var hwnd = GetForegroundWindow();
        if (hwnd == IntPtr.Zero) return 0;
        var root = GetAncestor(hwnd, 2);
        return (root == IntPtr.Zero ? hwnd : root).ToInt64();
    }
}
'@
$uiaUsings = "using System.Text;`nusing System.Windows;`nusing System.Windows.Automation;`n"
$uiaWalkerSrc = @'
public static class UitaTreeWalker {
    static readonly CacheRequest RootCache = BuildCache(TreeScope.Element | TreeScope.Children);
    static readonly CacheRequest ChildCache = BuildCache(TreeScope.Children);
    static readonly Dictionary<int, string> MsaaRoles = new Dictionary<int, string> {
        {2,"menubar"},{9,"window"},{11,"menu"},{12,"menuitem"},{18,"dialog"},{20,"group"},{22,"toolbar"},{23,"statusbar"},
        {24,"table"},{25,"columnheader"},{28,"row"},{29,"cell"},{30,"link"},{33,"list"},{34,"listitem"},{35,"tree"},
        {36,"treeitem"},{37,"tabitem"},{41,"text"},{42,"edit"},{43,"button"},{44,"checkbox"},{45,"radiobutton"},
        {46,"combobox"},{48,"progressbar"},{51,"slider"},{52,"spinner"},{56,"splitbutton"},{57,"button"},{60,"tab"},{62,"button"}
    };
    static readonly HashSet<string> MsaaContainers = new HashSet<string> { "list","tree","tab","toolbar","statusbar","menu","table" };
    struct Entry { public AutomationElement El; public string ParentId; public bool HasChildren; }
    static CacheRequest BuildCache(TreeScope scope) {
        var cr = new CacheRequest();
        cr.TreeFilter = Automation.ControlViewCondition;
        cr.TreeScope = scope;
        cr.AutomationElementMode = AutomationElementMode.Full;
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.BoundingRectangleProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.NativeWindowHandleProperty);
        cr.Add(AutomationElement.IsPasswordProperty);
        cr.Add(AutomationElement.ProcessIdProperty);
        cr.Add(AutomationElement.IsEnabledProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.Add(AutomationElement.HasKeyboardFocusProperty);
        cr.Add(AutomationElement.IsKeyboardFocusableProperty);
        cr.Add(AutomationElement.FrameworkIdProperty);
        cr.Add(AutomationElement.RuntimeIdProperty);
        cr.Add(AutomationElement.IsValuePatternAvailableProperty);
        cr.Add(AutomationElement.IsTextPatternAvailableProperty);
        cr.Add(AutomationElement.IsInvokePatternAvailableProperty);
        cr.Add(AutomationElement.IsTogglePatternAvailableProperty);
        cr.Add(AutomationElement.IsSelectionItemPatternAvailableProperty);
        cr.Add(AutomationElement.IsExpandCollapsePatternAvailableProperty);
        cr.Add(AutomationElement.IsWindowPatternAvailableProperty);
        cr.Add(ValuePattern.Pattern);
        cr.Add(ValuePattern.ValueProperty);
        cr.Add(ValuePattern.IsReadOnlyProperty);
        cr.Add(TogglePattern.Pattern);
        cr.Add(TogglePattern.ToggleStateProperty);
        cr.Add(SelectionItemPattern.Pattern);
        cr.Add(SelectionItemPattern.IsSelectedProperty);
        cr.Add(ExpandCollapsePattern.Pattern);
        cr.Add(ExpandCollapsePattern.ExpandCollapseStateProperty);
        cr.Add(WindowPattern.Pattern);
        cr.Add(WindowPattern.IsModalProperty);
        return cr;
    }
    static bool BoolProp(AutomationElement el, AutomationProperty prop) {
        try { object v = el.GetCachedPropertyValue(prop, true); return v is bool && (bool)v; } catch { return false; }
    }
    static void AppendStr(StringBuilder sb, string s) {
        sb.Append('"');
        if (s != null) {
            for (int i = 0; i < s.Length; i++) {
                char c = s[i];
                if (c == '"') sb.Append("\\\"");
                else if (c == '\\') sb.Append("\\\\");
                else if (c == '\b') sb.Append("\\b");
                else if (c == '\f') sb.Append("\\f");
                else if (c == '\n') sb.Append("\\n");
                else if (c == '\r') sb.Append("\\r");
                else if (c == '\t') sb.Append("\\t");
                else if (c < 0x20) { sb.Append("\\u"); sb.Append(((int)c).ToString("x4")); }
                else sb.Append(c);
            }
        }
        sb.Append('"');
    }
    static void AppendProp(StringBuilder sb, ref bool firstProp, string k, bool v) {
        if (!firstProp) sb.Append(',');
        firstProp = false;
        sb.Append('"').Append(k).Append("\":").Append(v ? "true" : "false");
    }
    static void AppendMsaaProps(StringBuilder sb, int state, string role, ref bool enabled) {
        bool firstProp = true;
        var psb = new StringBuilder();
        if (role == "checkbox" || role == "radiobutton") {
            AppendProp(psb, ref firstProp, "checkable", true);
            AppendProp(psb, ref firstProp, "checked", (state & 0x10) != 0);
        }
        if ((state & 0x2) != 0) AppendProp(psb, ref firstProp, "selected", true);
        if ((state & 0x4) != 0) AppendProp(psb, ref firstProp, "focused", true);
        if ((state & 0x200) != 0) AppendProp(psb, ref firstProp, "expanded", true);
        else if ((state & 0x400) != 0) AppendProp(psb, ref firstProp, "expanded", false);
        if (role == "edit" && (state & 0x40) == 0) AppendProp(psb, ref firstProp, "editable", true);
        if ((state & 0x1) != 0) enabled = false;
        if (!firstProp) sb.Append(",\"properties\":{").Append(psb.ToString()).Append('}');
    }
    static void AppendNodeJson(List<string> nodes, string id, string parentId, string role, string name, string text,
        bool enabled, bool visible, bool hasBounds, int bx, int by, int bw, int bh, string source, string propsJson) {
        var sb = new StringBuilder(256);
        sb.Append("{\"id\":"); AppendStr(sb, id);
        sb.Append(",\"parent_id\":"); if (parentId == null) sb.Append("null"); else AppendStr(sb, parentId);
        sb.Append(",\"role\":"); AppendStr(sb, role);
        sb.Append(",\"name\":"); AppendStr(sb, name);
        sb.Append(",\"text\":"); AppendStr(sb, text);
        sb.Append(",\"enabled\":").Append(enabled ? "true" : "false");
        sb.Append(",\"visible\":").Append(visible ? "true" : "false");
        sb.Append(",\"bounds\":");
        if (hasBounds) sb.Append("{\"x\":").Append(bx).Append(",\"y\":").Append(by).Append(",\"width\":").Append(bw).Append(",\"height\":").Append(bh).Append('}');
        else sb.Append("null");
        if (source != null) { sb.Append(",\"source\":"); AppendStr(sb, source); }
        if (propsJson != null && propsJson.Length > 0) sb.Append(propsJson);
        sb.Append('}');
        nodes.Add(sb.ToString());
    }
    static void AddMsaaItems(List<string> nodes, long hwnd, bool menuBar, string parentId, int room, bool objects) {
        if (room <= 0) return;
        var items = UitaMsaa.Children(hwnd, menuBar, menuBar || objects, Math.Min(room, 400));
        for (int i = 0; i < items.Count; i++) {
            var it = items[i];
            string role;
            if (!MsaaRoles.TryGetValue(it.Role, out role)) role = "pane";
            bool hb = it.W > 0 && it.H > 0;
            bool enabled = true;
            var psb = new StringBuilder();
            AppendMsaaProps(psb, it.State, role, ref enabled);
            bool visible = ((it.State & 0x8000) == 0) && hb;
            AppendNodeJson(nodes, parentId + ".m" + it.ChildId, parentId, role, it.Name ?? "", it.Value ?? "",
                enabled, visible, hb, it.X, it.Y, it.W, it.H, "msaa", psb.ToString());
        }
    }
    public static string CollectJson(int limit, bool useMsaa) {
        var nodes = new List<string>(Math.Min(limit, 512));
        var queue = new Queue<Entry>();
        bool truncated = false;
        var desktop = AutomationElement.RootElement;
        var walker = TreeWalker.ControlViewWalker;
        AutomationElement root = null;
        if (useMsaa) {
            try { long fg = UitaMsaa.Foreground(); if (fg != 0) root = AutomationElement.FromHandle(new IntPtr(fg)); } catch { root = null; }
        }
        if (root == null) { try { root = AutomationElement.FocusedElement; } catch { root = null; } }
        while (root != null) {
            AutomationElement parent = null;
            try { parent = walker.GetParent(root); } catch { parent = null; }
            if (parent == null || Automation.Compare(parent, desktop)) break;
            root = parent;
        }
        var roots = new List<AutomationElement>();
        if (root != null) roots.Add(root);
        if (root != null && useMsaa) {
            try {
                int rootPid = root.Current.ProcessId;
                var cond = new PropertyCondition(AutomationElement.ClassNameProperty, "#32768");
                var menus = desktop.FindAll(TreeScope.Children, cond);
                for (int i = 0; i < menus.Count; i++) {
                    try {
                        var m = menus[i];
                        if (m.Current.ProcessId == rootPid && !m.Current.IsOffscreen) roots.Add(m);
                    } catch {}
                }
            } catch {}
        }
        for (int i = 0; i < roots.Count; i++) {
            try {
                var cr = roots[i].GetUpdatedCache(RootCache);
                queue.Enqueue(new Entry { El = cr, ParentId = null, HasChildren = true });
            } catch {}
        }
        bool first = true;
        try {
            while (queue.Count > 0 && nodes.Count < limit) {
                var entry = queue.Dequeue();
                var el = entry.El;
                bool hasChildren = entry.HasChildren;
                try {
                    var cached = el.Cached;
                    var ct = cached.ControlType;
                    string prog = (ct != null && ct.ProgrammaticName != null) ? ct.ProgrammaticName : "pane";
                    int dot = prog.LastIndexOf('.');
                    string role = (dot >= 0 ? prog.Substring(dot + 1) : prog).ToLowerInvariant();
                    Rect rect = cached.BoundingRectangle;
                    bool hasBounds = !rect.IsEmpty && !double.IsNaN(rect.X) && !double.IsNaN(rect.Y) &&
                        !double.IsInfinity(rect.X) && !double.IsInfinity(rect.Y) && rect.Width > 0 && rect.Height > 0;
                    int bx = hasBounds ? (int)rect.X : 0, by = hasBounds ? (int)rect.Y : 0;
                    int bw = hasBounds ? (int)rect.Width : 0, bh = hasBounds ? (int)rect.Height : 0;
                    string name = cached.Name ?? "";
                    string value = "";
                    long hwnd = cached.NativeWindowHandle;
                    UitaMsaa.Item item = null;
                    bool editable = false;
                    if (useMsaa && hwnd != 0 && role == "pane") {
                        item = UitaMsaa.Self(hwnd);
                        string mRole;
                        if (item != null && MsaaRoles.TryGetValue(item.Role, out mRole)) {
                            role = mRole;
                            if (role == "edit") {
                                name = item.Name ?? "";
                                if ((item.State & 0x20000000) == 0) value = item.Value ?? "";
                            }
                        } else { item = null; }
                    }
                    bool isPassword = cached.IsPassword || (item != null && (item.State & 0x20000000) != 0);
                    if (isPassword) {
                        name = ""; value = "";
                    } else if (item == null) {
                        try {
                            object pat;
                            if (BoolProp(el, AutomationElement.IsValuePatternAvailableProperty) && el.TryGetCachedPattern(ValuePattern.Pattern, out pat)) {
                                var vp = (ValuePattern)pat;
                                value = vp.Cached.Value ?? "";
                                editable = !vp.Cached.IsReadOnly && (role == "edit" || role == "document" || role == "combobox");
                            } else if (BoolProp(el, AutomationElement.IsTextPatternAvailableProperty) && el.TryGetCurrentPattern(TextPattern.Pattern, out pat)) {
                                value = ((TextPattern)pat).DocumentRange.GetText(2048) ?? "";
                            }
                        } catch {}
                    }
                    if (value.Length > 2048) value = value.Substring(0, 2048);
                    if (name.Length > 512) name = name.Substring(0, 512);
                    int[] rid = el.GetCachedPropertyValue(AutomationElement.RuntimeIdProperty, true) as int[];
                    if (rid == null) { try { rid = el.GetRuntimeId(); } catch { rid = new int[0]; } }
                    string identity = (rid != null && rid.Length > 0) ? string.Join(".", rid) : "";
                    string nodeId = "win:" + cached.ProcessId + ":" + identity;
                    bool enabled = cached.IsEnabled;
                    bool visible = !cached.IsOffscreen;
                    var psb = new StringBuilder();
                    if (isPassword) {
                        psb.Append(",\"properties\":{\"password\":true}");
                    } else if (item != null) {
                        AppendMsaaProps(psb, item.State, role, ref enabled);
                    } else {
                        bool firstProp = true;
                        var inner = new StringBuilder();
                        if (cached.HasKeyboardFocus) AppendProp(inner, ref firstProp, "focused", true);
                        if (editable) AppendProp(inner, ref firstProp, "editable", true);
                        if (role == "pane" && name.Length > 0) {
                            try {
                                bool invokable = BoolProp(el, AutomationElement.IsInvokePatternAvailableProperty);
                                if (!invokable && cached.IsKeyboardFocusable && hasBounds && bh <= 48) {
                                    if (!hasChildren) {
                                        try { el = el.GetUpdatedCache(ChildCache); hasChildren = true; } catch {}
                                    }
                                    try { invokable = (el.CachedChildren == null || el.CachedChildren.Count == 0); } catch {}
                                }
                                if (invokable) { role = "button"; AppendProp(inner, ref firstProp, "clickable", true); }
                            } catch {}
                        }
                        try {
                            object pat;
                            if (BoolProp(el, AutomationElement.IsTogglePatternAvailableProperty) && el.TryGetCachedPattern(TogglePattern.Pattern, out pat)) {
                                var ts = ((TogglePattern)pat).Cached.ToggleState;
                                AppendProp(inner, ref firstProp, "checkable", true);
                                if (ts == ToggleState.On) AppendProp(inner, ref firstProp, "checked", true);
                                else if (ts == ToggleState.Off) AppendProp(inner, ref firstProp, "checked", false);
                            }
                            if (BoolProp(el, AutomationElement.IsSelectionItemPatternAvailableProperty) && el.TryGetCachedPattern(SelectionItemPattern.Pattern, out pat)) {
                                AppendProp(inner, ref firstProp, "selected", ((SelectionItemPattern)pat).Cached.IsSelected);
                            }
                            if (BoolProp(el, AutomationElement.IsExpandCollapsePatternAvailableProperty) && el.TryGetCachedPattern(ExpandCollapsePattern.Pattern, out pat)) {
                                var es = ((ExpandCollapsePattern)pat).Cached.ExpandCollapseState;
                                if (es == ExpandCollapseState.Expanded) AppendProp(inner, ref firstProp, "expanded", true);
                                else if (es == ExpandCollapseState.Collapsed) AppendProp(inner, ref firstProp, "expanded", false);
                            }
                            if (role == "window" && BoolProp(el, AutomationElement.IsWindowPatternAvailableProperty) && el.TryGetCachedPattern(WindowPattern.Pattern, out pat)) {
                                if (((WindowPattern)pat).Cached.IsModal) AppendProp(inner, ref firstProp, "modal", true);
                            }
                        } catch {}
                        if (!firstProp) psb.Append(",\"properties\":{").Append(inner.ToString()).Append('}');
                    }
                    AppendNodeJson(nodes, nodeId, entry.ParentId, role, name, value, enabled, visible, hasBounds, bx, by, bw, bh, null, psb.ToString());
                    if (useMsaa && hwnd != 0 && !isPassword) {
                        if (first && cached.FrameworkId == "Win32") {
                            int before = nodes.Count;
                            string barId = nodeId + ".menubar";
                            AppendNodeJson(nodes, barId, nodeId, "menubar", "", "", true, true, false, 0, 0, 0, 0, "msaa", null);
                            AddMsaaItems(nodes, hwnd, true, barId, limit - nodes.Count, false);
                            if (nodes.Count == before + 1) nodes.RemoveAt(before);
                        }
                        if (item != null && MsaaContainers.Contains(role)) {
                            AddMsaaItems(nodes, hwnd, false, nodeId, limit - nodes.Count, role == "menu");
                        }
                    }
                    first = false;
                    if (!isPassword && nodes.Count + queue.Count < limit) {
                        if (!hasChildren) {
                            try { el = el.GetUpdatedCache(ChildCache); hasChildren = true; } catch { hasChildren = false; }
                        }
                        if (hasChildren) {
                            try {
                                var children = el.CachedChildren;
                                int cCount = children != null ? children.Count : 0;
                                for (int ci = 0; ci < cCount; ci++) {
                                    if (nodes.Count + queue.Count >= limit) { truncated = true; break; }
                                    queue.Enqueue(new Entry { El = children[ci], ParentId = nodeId, HasChildren = false });
                                }
                            } catch {}
                        }
                    } else if (!isPassword && nodes.Count + queue.Count >= limit) {
                        if (!hasChildren) {
                            try { if (walker.GetFirstChild(el) != null) truncated = true; } catch {}
                        } else {
                            try { if (el.CachedChildren != null && el.CachedChildren.Count > 0) truncated = true; } catch {}
                        }
                    }
                } catch (ElementNotAvailableException) {}
            }
        } catch { truncated = true; }
        if (nodes.Count > limit) { nodes.RemoveRange(limit, nodes.Count - limit); truncated = true; }
        bool isTrunc = truncated || queue.Count > 0;
        var outSb = new StringBuilder(nodes.Count * 160 + 48);
        outSb.Append("{\"nodes\":[");
        for (int i = 0; i < nodes.Count; i++) {
            if (i > 0) outSb.Append(',');
            outSb.Append(nodes[i]);
        }
        outSb.Append("],\"truncated\":").Append(isTrunc ? "true" : "false").Append('}');
        return outSb.ToString();
    }
}
'@
$msaa = $false
$uiaFast = $false
try {
    Add-Type -AssemblyName WindowsBase
    Add-Type -ReferencedAssemblies UIAutomationClient, UIAutomationTypes, WindowsBase, Accessibility -TypeDefinition ($uiaUsings + $msaaSrc + "`n" + $uiaWalkerSrc)
    $msaa = $true
    $uiaFast = $true
} catch {
    try {
        Add-Type -ReferencedAssemblies Accessibility -TypeDefinition $msaaSrc
        $msaa = $true
    } catch {}
}
$msaaRoles = @{
    2 = 'menubar'; 9 = 'window'; 11 = 'menu'; 12 = 'menuitem'; 18 = 'dialog'; 20 = 'group'; 22 = 'toolbar'; 23 = 'statusbar'
    24 = 'table'; 25 = 'columnheader'; 28 = 'row'; 29 = 'cell'; 30 = 'link'; 33 = 'list'; 34 = 'listitem'; 35 = 'tree'
    36 = 'treeitem'; 37 = 'tabitem'; 41 = 'text'; 42 = 'edit'; 43 = 'button'; 44 = 'checkbox'; 45 = 'radiobutton'
    46 = 'combobox'; 48 = 'progressbar'; 51 = 'slider'; 52 = 'spinner'; 56 = 'splitbutton'; 57 = 'button'; 60 = 'tab'
    62 = 'button'
}
$msaaContainers = @('list', 'tree', 'tab', 'toolbar', 'statusbar', 'menu', 'table')
function Get-MsaaState($node, [int]$state, [string]$role) {
    $props = @{}
    if ($node.properties) { $props = $node.properties }
    if ($role -eq 'checkbox' -or $role -eq 'radiobutton') {
        $props.checkable = $true
        $props.checked = [bool]($state -band 0x10)
    }
    if ($state -band 0x2) { $props.selected = $true }
    if ($state -band 0x4) { $props.focused = $true }
    if ($state -band 0x200) { $props.expanded = $true } elseif ($state -band 0x400) { $props.expanded = $false }
    if ($role -eq 'edit' -and -not ($state -band 0x40)) { $props.editable = $true }
    if ($props.Count -gt 0) { $node.properties = $props }
    if ($state -band 0x1) { $node.enabled = $false }
}
function Add-MsaaItems($nodes, [long]$hwnd, [bool]$menuBar, [string]$parentId, [int]$room, [bool]$objects = $false) {
    if ($room -le 0) { return }
    foreach ($item in [UitaMsaa]::Children($hwnd, $menuBar, ($menuBar -or $objects), [Math]::Min($room, 400))) {
        $role = $msaaRoles[$item.Role]
        if (-not $role) { $role = 'pane' }
        $bounds = $null
        if ($item.W -gt 0 -and $item.H -gt 0) { $bounds = @{x = $item.X; y = $item.Y; width = $item.W; height = $item.H} }
        $child = @{
            id = "$parentId.m$($item.ChildId)"; parent_id = $parentId; role = $role; name = [string]$item.Name
            text = [string]$item.Value; enabled = $true; visible = -not ($item.State -band 0x8000) -and $bounds -ne $null
            bounds = $bounds; source = 'msaa'
        }
        Get-MsaaState $child $item.State $role
        $nodes.Add($child)
    }
}
function Get-UitaTree([int]$limit) {
    $nodes = [System.Collections.Generic.List[object]]::new()
    $queue = [System.Collections.Queue]::new()
    $truncated = $false
    $root = $null
    # Start from the foreground window. Climbing from the focused element reached the desktop while a menu was open.
    if ($msaa) {
        try {
            $fg = [UitaMsaa]::Foreground()
            if ($fg -ne 0) { $root = $elementType::FromHandle([IntPtr]$fg) }
        } catch { $root = $null }
    }
    if (-not $root) { $root = $elementType::FocusedElement }
    while ($root) {
        $parent = $walker.GetParent($root)
        if (-not $parent -or [System.Windows.Automation.Automation]::Compare($parent, $desktop)) { break }
        $root = $parent
    }
    $roots = @()
    if ($root) { $roots += $root }
    if ($root -and $msaa) {
        # An open popup menu is a top-level #32768 window of its own.
        try {
            $rootPid = $root.Current.ProcessId
            $cond = [System.Windows.Automation.PropertyCondition]::new($elementType::ClassNameProperty, '#32768')
            foreach ($menu in $desktop.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)) {
                if ($menu.Current.ProcessId -eq $rootPid -and -not $menu.Current.IsOffscreen) { $roots += $menu }
            }
        } catch {}
    }
    foreach ($r in $roots) { $queue.Enqueue(@($r, $null)) }
    $first = $true
    try {
    while ($queue.Count -gt 0 -and $nodes.Count -lt $limit) {
        $pair = $queue.Dequeue()
        $element = $pair[0]
        $parentId = $pair[1]
        try {
            $current = $element.Current
            $role = $current.ControlType.ProgrammaticName.Split('.')[-1].ToLowerInvariant()
            $rect = $current.BoundingRectangle
            $bounds = $null
            if (-not $rect.IsEmpty -and $rect.Width -gt 0 -and $rect.Height -gt 0) {
                $bounds = @{x = [int]$rect.X; y = [int]$rect.Y; width = [int]$rect.Width; height = [int]$rect.Height}
            }
            $name = [string]$current.Name
            $value = ''
            $hwnd = [long]$current.NativeWindowHandle
            $item = $null
            $editable = $false
            if ($msaa -and $hwnd -ne 0 -and $role -eq 'pane') {
                $item = [UitaMsaa]::Self($hwnd)
                if ($item -and $msaaRoles[$item.Role]) {
                    $role = $msaaRoles[$item.Role]
                    if ($role -eq 'edit') {
                        # MSAA names an edit box by its label; its content is the value. UIA gave the content as the name.
                        $name = [string]$item.Name
                        if (-not ($item.State -band 0x20000000)) { $value = [string]$item.Value }
                    }
                } else { $item = $null }
            }
            $isPassword = $current.IsPassword -or ($item -and ($item.State -band 0x20000000))
            if ($isPassword) {
                $name = ''
                $value = ''
            } elseif (-not $item) {
                try {
                    $pattern = $null
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pattern)) {
                        $value = [string]$pattern.Current.Value
                        $editable = -not $pattern.Current.IsReadOnly -and ($role -eq 'edit' -or $role -eq 'document' -or $role -eq 'combobox')
                    } elseif ($element.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) {
                        $value = [string]$pattern.DocumentRange.GetText(2048)
                    }
                } catch {}
            }
            if ($value.Length -gt 2048) { $value = $value.Substring(0, 2048) }
            if ($name.Length -gt 512) { $name = $name.Substring(0, 512) }
            $identity = $element.GetRuntimeId() -join '.'
            $nodeId = "win:$($current.ProcessId):$identity"
            $node = @{
                id = $nodeId; parent_id = $parentId; role = $role; name = $name; text = $value
                enabled = $current.IsEnabled; visible = -not $current.IsOffscreen; bounds = $bounds
            }
            if ($current.IsPassword) { $node.properties = @{ password = $true } }
            elseif ($isPassword) { $node.properties = @{ password = $true } }
            if ($item -and -not $isPassword) {
                Get-MsaaState $node $item.State $role
            } elseif (-not $isPassword) {
                $props = @{}
                if ($current.HasKeyboardFocus) { $props.focused = $true }
                if ($editable) { $props.editable = $true }
                if ($role -eq 'pane' -and $name) {
                    # A named pane that can be invoked is a button. Task dialog buttons (Notepad's save prompt) expose
                    # no pattern to the managed client, so a small, focusable, named leaf pane counts as one as well.
                    try {
                        $pattern = $null
                        $invokable = $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)
                        if (-not $invokable -and $current.IsKeyboardFocusable -and $bounds -and $bounds.height -le 48 -and -not $walker.GetFirstChild($element)) {
                            $invokable = $true
                        }
                        if ($invokable) {
                            $node.role = 'button'
                            $props.clickable = $true
                        }
                    } catch {}
                }
                try {
                    $pattern = $null
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
                        $toggle = [string]$pattern.Current.ToggleState
                        $props.checkable = $true
                        if ($toggle -eq 'On') { $props.checked = $true } elseif ($toggle -eq 'Off') { $props.checked = $false }
                    }
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
                        $props.selected = [bool]$pattern.Current.IsSelected
                    }
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pattern)) {
                        $state = [string]$pattern.Current.ExpandCollapseState
                        if ($state -eq 'Expanded') { $props.expanded = $true } elseif ($state -eq 'Collapsed') { $props.expanded = $false }
                    }
                    if ($role -eq 'window' -and $element.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern, [ref]$pattern)) {
                        if ($pattern.Current.IsModal) { $props.modal = $true }
                    }
                } catch {}
                if ($props.Count -gt 0) { $node.properties = $props }
            }
            $nodes.Add($node)
            if ($msaa -and $hwnd -ne 0 -and -not $isPassword) {
                if ($first -and $current.FrameworkId -eq 'Win32') {
                    $bar = @{ id = "$nodeId.menubar"; parent_id = $nodeId; role = 'menubar'; name = ''; text = ''; enabled = $true; visible = $true; bounds = $null; source = 'msaa' }
                    $before = $nodes.Count
                    $nodes.Add($bar)
                    Add-MsaaItems $nodes $hwnd $true $bar.id ($limit - $nodes.Count)
                    if ($nodes.Count -eq $before + 1) { $nodes.RemoveAt($before) }
                }
                if ($item -and $msaaContainers -contains $role) {
                    Add-MsaaItems $nodes $hwnd $false $nodeId ($limit - $nodes.Count) ($role -eq 'menu')
                }
            }
            $first = $false
            if (-not $isPassword) {
                $child = $walker.GetFirstChild($element)
                while ($child -and $nodes.Count + $queue.Count -lt $limit) {
                    $queue.Enqueue(@($child, $nodeId))
                    $child = $walker.GetNextSibling($child)
                }
                if ($child) { $truncated = $true }
            }
        } catch [System.Windows.Automation.ElementNotAvailableException] {}
    }
    } catch { $truncated = $true }
    if ($nodes.Count -gt $limit) { $nodes.RemoveRange($limit, $nodes.Count - $limit); $truncated = $true }
    return @{nodes = @($nodes.ToArray()); truncated = [bool]($truncated -or $queue.Count -gt 0)}
}
function Get-UitaTreeJson([int]$limit) {
    if ($uiaFast) {
        try { return [UitaTreeWalker]::CollectJson($limit, $msaa) } catch {}
    }
    return (ConvertTo-Json -InputObject (Get-UitaTree $limit) -Depth 5 -Compress)
}
"""

WINDOWS_TREE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
""" + WINDOWS_TREE_CORE + r"""
Get-UitaTreeJson 300
"""

WINDOWS_TREE_SERVER = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
""" + WINDOWS_TREE_CORE + r"""
[Console]::Out.WriteLine('READY')
[Console]::Out.Flush()
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $trimmed = $line.Trim()
    if ($trimmed -eq 'QUIT') { break }
    $limit = 300
    if ($trimmed -match '^SNAPSHOT\s+(\d+)$') {
        $limit = [Math]::Max(1, [Math]::Min([int]$Matches[1], 2500))
    }
    try {
        $out = Get-UitaTreeJson $limit
    } catch {
        $out = '{"nodes":[],"truncated":false}'
    }
    [Console]::Out.WriteLine($out)
    [Console]::Out.Flush()
}
"""


class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _Size(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


class MacAccessibility:
    def __init__(self):
        import AppKit
        import ApplicationServices
        import objc

        self.ax = ApplicationServices
        self.appkit = AppKit
        self.objc = objc
        try:
            import Quartz
            self.quartz = Quartz
        except Exception:
            self.quartz = None
        self.known_windows = {}
        self.native = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        self.native.AXValueGetValue.restype = ctypes.c_bool
        self.native.AXValueGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        self.native.AXValueCreate.restype = ctypes.c_void_p
        self.native.AXValueCreate.argtypes = [ctypes.c_int, ctypes.c_void_p]
        self.native.AXUIElementSetAttributeValue.restype = ctypes.c_int
        self.native.AXUIElementSetAttributeValue.argtypes = [ctypes.c_void_p] * 3
        self.cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self.cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        self.cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        self.cf.CFRelease.restype = None
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.cf.CFHash.restype = ctypes.c_ulong
        self.cf.CFHash.argtypes = [ctypes.c_void_p]
        self.cf.CFEqual.restype = ctypes.c_bool
        self.cf.CFEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self.cf.CFGetTypeID.restype = ctypes.c_ulong
        self.cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        self._ax_value_type_id = None
        self._has_ax_value_get_type = False
        self._pressable = {}
        try:
            self.native.AXValueGetTypeID.restype = ctypes.c_ulong
            self.native.AXValueGetTypeID.argtypes = []
            self._ax_value_type_id = int(self.native.AXValueGetTypeID())
        except Exception:
            self._ax_value_type_id = None
        try:
            self.native.AXValueGetType.restype = ctypes.c_int
            self.native.AXValueGetType.argtypes = [ctypes.c_void_p]
            self._has_ax_value_get_type = True
        except Exception:
            self._has_ax_value_get_type = False

    def app(self, pid):
        app = self.ax.AXUIElementCreateApplication(pid)
        self.ax.AXUIElementSetMessagingTimeout(app, 0.3)
        return app

    def value(self, element, name):
        code, result = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        return result if code == 0 else None

    def _is_ax_error_value(self, value):
        """Return True if *value* is None or a kAXValueAXErrorType sentinel from CopyMultipleAttributeValues."""
        if value is None:
            return True
        ax_val_type = getattr(self, "_ax_value_type_id", None)
        if not ax_val_type or not getattr(self, "_has_ax_value_get_type", False):
            return False
        try:
            ptr = self.objc.pyobjc_id(value)
            if isinstance(ptr, int) and ptr > 0 and int(self.cf.CFGetTypeID(ptr)) == ax_val_type:
                # kAXValueAXErrorType == 5
                return int(self.native.AXValueGetType(ptr)) == 5
        except Exception:
            pass
        return False

    def _can_batch_values(self):
        multi = getattr(getattr(self, "ax", None), "AXUIElementCopyMultipleAttributeValues", None)
        return callable(multi) and type(self).value is MacAccessibility.value and "value" not in self.__dict__

    def values(self, element, names):
        """Fetch multiple AX attributes in one Mach IPC round-trip, falling back to single reads."""
        if self._can_batch_values():
            try:
                code, result = self.ax.AXUIElementCopyMultipleAttributeValues(element, list(names), 0, None)
                if code == 0 and result is not None and len(result) == len(names):
                    return {
                        attr_name: (None if self._is_ax_error_value(raw_val) else raw_val)
                        for attr_name, raw_val in zip(names, result)
                    }
            except Exception:
                pass
        return {attr_name: self.value(element, attr_name) for attr_name in names}

    def _bounds_from_values(self, position, size):
        if position is None or size is None:
            return None
        try:
            pos_ptr = self.objc.pyobjc_id(position)
            size_ptr = self.objc.pyobjc_id(size)
        except Exception:
            return None
        if not isinstance(pos_ptr, int) or pos_ptr <= 0 or not isinstance(size_ptr, int) or size_ptr <= 0:
            return None
        ax_val_type = getattr(self, "_ax_value_type_id", None)
        if ax_val_type:
            try:
                if int(self.cf.CFGetTypeID(pos_ptr)) != ax_val_type or int(self.cf.CFGetTypeID(size_ptr)) != ax_val_type:
                    return None
            except Exception:
                return None
        coordinates = _Point()
        dimensions = _Size()
        if not self.native.AXValueGetValue(pos_ptr, 1, ctypes.byref(coordinates)):
            return None
        if not self.native.AXValueGetValue(size_ptr, 2, ctypes.byref(dimensions)):
            return None
        if not all(math.isfinite(n) for n in (coordinates.x, coordinates.y, dimensions.width, dimensions.height)):
            return None
        return box(coordinates.x, coordinates.y, dimensions.width, dimensions.height)

    def bounds(self, element):
        if self._can_batch_values():
            vals = self.values(element, ("AXPosition", "AXSize"))
            return self._bounds_from_values(vals["AXPosition"], vals["AXSize"])
        return self._bounds_from_values(self.value(element, "AXPosition"), self.value(element, "AXSize"))

    @staticmethod
    def _string_from_value(value, attribute, limit):
        if isinstance(value, str):
            return value[:limit]
        # PyObjC hands NSNumber back as an int or float subclass, so an exact type check would miss it (#49).
        if attribute == "AXValue" and isinstance(value, (int, float)):
            return str(int(value) if isinstance(value, bool) else value)[:limit]
        return ""

    def string(self, element, attribute, limit):
        return self._string_from_value(self.value(element, attribute), attribute, limit)

    def _element_seen(self, item, seen_buckets):
        """Deduplicate AXUIElementRef instances across AXChildren/AXVisibleChildren/AXContents.

        Stores (ptr, item) tuples so every raw CoreFoundation pointer in seen_buckets stays
        strongly retained by Python for the full traversal and cannot dangle across CFEqual calls.
        """
        try:
            cf = getattr(self, "cf", None)
            objc = getattr(self, "objc", None)
            if cf is not None and objc is not None and hasattr(objc, "pyobjc_id"):
                ptr = objc.pyobjc_id(item)
                if isinstance(ptr, int) and ptr > 0:
                    bucket_key = int(cf.CFHash(ptr))
                    bucket = seen_buckets.setdefault(bucket_key, [])
                    for entry in bucket:
                        existing_ptr = entry[0] if isinstance(entry, tuple) else entry
                        if existing_ptr == ptr or cf.CFEqual(existing_ptr, ptr):
                            return True
                    bucket.append((ptr, item))
                    return False
        except Exception:
            pass
        key = id(item)
        bucket = seen_buckets.setdefault(0, {})
        if isinstance(bucket, list):
            bucket = {(e[0] if isinstance(e, tuple) else e): (e[1] if isinstance(e, tuple) else None) for e in bucket}
            seen_buckets[0] = bucket
        elif isinstance(bucket, set):
            bucket = {e: None for e in bucket}
            seen_buckets[0] = bucket
        if key in bucket:
            return True
        bucket[key] = item
        return False

    def _iter_children(self, item, role):
        """Collect children across AXChildren, AXVisibleChildren, AXContents, and AXSheets (plus AXWindows for apps)."""
        relations = ["AXChildren", "AXVisibleChildren", "AXContents", "AXSheets"]
        if role == "AXApplication":
            relations.append("AXWindows")
        merged = []
        for rel in relations:
            vals = self.value(item, rel)
            if isinstance(vals, (list, tuple)):
                merged.extend(vals)
            elif vals is not None:
                try:
                    merged.extend(list(vals))
                except TypeError:
                    pass
        return merged

    @staticmethod
    def _intersect_rects(a, b):
        if a is None:
            return b
        if b is None:
            return a
        x1 = max(a[0], b[0])
        y1 = max(a[1], b[1])
        x2 = min(a[2], b[2])
        y2 = min(a[3], b[3])
        return (x1, y1, x2, y2)

    def tree(self, limit=600, *, pid=None, window_id=None):
        from collections import deque

        limit = max(1, min(int(limit or 600), 2500))
        with self.objc.autorelease_pool():
            owner_app = ""
            requested_window = None
            if window_id is not None and pid is None:
                # A window from ui.windows can belong to an app behind the frontmost one (macOS report D3).
                known = self.known_windows.get(window_id)
                if known is not None:
                    pid, requested_window = known
                else:
                    match = re.fullmatch(r"mac:(\d+):[0-9a-f]+", str(window_id))
                    pid = int(match.group(1)) if match else None
            if pid is None:
                readings = self._frontmost_readings()
                pid = readings["pid"]
                if pid is None:
                    return {"nodes": [], "truncated": False}
                owner_app = str(readings.get("name") or "")
            if not owner_app:
                try:
                    ra_cls = getattr(self.appkit, "NSRunningApplication", None)
                    ra = ra_cls.runningApplicationWithProcessIdentifier_(pid) if ra_cls is not None else None
                    if ra is not None:
                        loc = getattr(ra, "localizedName", None)
                        owner_app = str((loc() if callable(loc) else "") or "")
                        if not owner_app:
                            bid_fn = getattr(ra, "bundleIdentifier", None)
                            owner_app = str((bid_fn() if callable(bid_fn) else "") or "")
                except Exception:
                    owner_app = ""
            app = self.app(pid)
            if not owner_app:
                owner_app = self.string(app, "AXTitle", 256)
            root = requested_window or self.value(app, "AXFocusedWindow") or self.value(app, "AXMainWindow")
            if root is None:
                app_wins = self.value(app, "AXWindows") or ()
                root = app_wins[0] if len(app_wins) > 0 else app
            root_window_id = f"mac:{pid}:0"
            deadline = time.monotonic() + 8
            seen = {}
            self._element_seen(root, seen)
            queue = deque([(None, "0", root, None)])
            # The menu bar belongs to the app, not the window, so the walk from the window never reached it and no
            # menu or menu item could be found (macOS report D1). It is read after the window, with only open
            # menus expanded, so a closed menu bar costs its top-level items only.
            pending_roots = deque()
            menubar = self.value(app, "AXMenuBar")
            if menubar is not None and not self._element_seen(menubar, seen):
                pending_roots.append((None, "m", menubar, None))
            pressable = {}
            nodes = []
            truncated = False
            popup_or_root_roles = ("window", "sheet", "dialog", "popover", "menu", "menuitem")
            use_batch = self._can_batch_values()
            use_batch_bounds = use_batch and type(self).bounds is MacAccessibility.bounds and "bounds" not in self.__dict__
            base_attrs = (
                "AXRole", "AXSubrole", "AXPosition", "AXSize", "AXEnabled", "AXHidden",
                "AXTitle", "AXDescription", "AXHelp", "AXValue", "AXIdentifier",
                "AXChildren", "AXVisibleChildren", "AXContents",
            )
            menu_attrs = base_attrs + ("AXSelected",)
            try:
                while (queue or pending_roots) and len(nodes) < limit and time.monotonic() < deadline:
                    if not queue:
                        queue.append(pending_roots.popleft())
                    parent_id, key, item, clip_rect = queue.popleft()
                    in_menu_bar = key == "m" or key.startswith("m.")
                    if use_batch:
                        attrs = self.values(item, menu_attrs if in_menu_bar else base_attrs)
                        role = self._string_from_value(attrs["AXRole"], "AXRole", 128)
                        subrole = self._string_from_value(attrs["AXSubrole"], "AXSubrole", 128)
                        secure = role == "AXSecureTextField" or subrole == "AXSecureTextField"
                        raw_bounds = (
                            self._bounds_from_values(attrs["AXPosition"], attrs["AXSize"])
                            if use_batch_bounds else self.bounds(item)
                        )
                        enabled = attrs["AXEnabled"]
                        explicit_hidden = bool(attrs["AXHidden"])
                        if secure:
                            name = ""
                            text = ""
                            aid = ""
                        else:
                            name = (
                                self._string_from_value(attrs["AXTitle"], "AXTitle", 512)
                                or self._string_from_value(attrs["AXDescription"], "AXDescription", 512)
                                or self._string_from_value(attrs["AXHelp"], "AXHelp", 512)
                            )
                            text = self._string_from_value(attrs["AXValue"], "AXValue", 2048)
                            aid = self._string_from_value(attrs["AXIdentifier"], "AXIdentifier", 256)
                    else:
                        attrs = None
                        role = self.string(item, "AXRole", 128)
                        subrole = self.string(item, "AXSubrole", 128)
                        secure = role == "AXSecureTextField" or subrole == "AXSecureTextField"
                        raw_bounds = self.bounds(item)
                        enabled = self.value(item, "AXEnabled")
                        explicit_hidden = bool(self.value(item, "AXHidden"))
                        name = "" if secure else (
                            self.string(item, "AXTitle", 512)
                            or self.string(item, "AXDescription", 512)
                            or self.string(item, "AXHelp", 512)
                        )
                        text = "" if secure else self.string(item, "AXValue", 2048)
                        aid = "" if secure else self.string(item, "AXIdentifier", 256)
                    role_norm = role.removeprefix("AX").lower()
                    node_id = f"mac:{pid}:{key}"

                    clipped_bounds = raw_bounds
                    offscreen = False
                    if (
                        raw_bounds is not None
                        and clip_rect is not None
                        and role_norm not in popup_or_root_roles
                    ):
                        ix1 = max(raw_bounds["x"], clip_rect[0])
                        iy1 = max(raw_bounds["y"], clip_rect[1])
                        ix2 = min(raw_bounds["x"] + raw_bounds["width"], clip_rect[2])
                        iy2 = min(raw_bounds["y"] + raw_bounds["height"], clip_rect[3])
                        if ix2 > ix1 and iy2 > iy1:
                            clipped_bounds = box(ix1, iy1, ix2 - ix1, iy2 - iy1)
                        else:
                            clipped_bounds = None
                            offscreen = not explicit_hidden

                    visible = clipped_bounds is not None and not explicit_hidden
                    node = {
                        "id": node_id,
                        "parent_id": parent_id,
                        "role": role_norm,
                        "name": name,
                        "text": text,
                        "enabled": True if enabled is None else bool(enabled),
                        "visible": visible,
                        "bounds": clipped_bounds,
                        "window_id": root_window_id,
                    }
                    if raw_bounds is not None and clipped_bounds != raw_bounds:
                        node["raw_bounds"] = raw_bounds
                    if offscreen:
                        node["offscreen"] = True
                    if owner_app:
                        node["owner_app"] = owner_app
                    if aid:
                        node["resource_id"] = aid
                        node["accessibility_id"] = aid
                    extra_attrs = None
                    if use_batch and not secure:
                        if role == "AXWindow":
                            extra_attrs = self.values(
                                item, ("AXSheets",) if subrole == "AXSystemDialog" else ("AXModal", "AXSheets")
                            )
                        elif role == "AXApplication":
                            extra_attrs = self.values(item, ("AXSheets", "AXWindows"))
                    if role == "AXWindow" and (
                        subrole == "AXSystemDialog"
                        or (bool(extra_attrs.get("AXModal")) if extra_attrs is not None else bool(self.value(item, "AXModal")))
                    ):
                        # An NSAlert or app-modal panel: alert.present reads this (macOS report D10).
                        node["properties"] = {"modal": True}
                    if secure:
                        node["properties"] = {"password": True}
                    elif role in MAC_CHECKABLE_ROLES:
                        node["properties"] = {"checkable": True}
                        checked = parse_checked_value(text)
                        if checked is not None:
                            node["properties"]["checked"] = checked
                        if raw_bounds is not None:
                            # Kept (retained) so a click on this snapshot's node can press the same element.
                            pressable[node_id] = (item, role, raw_bounds)
                    nodes.append(node)

                    child_clip = clip_rect
                    if raw_bounds is not None and raw_bounds["width"] >= 20 and raw_bounds["height"] >= 20:
                        own_rect = (
                            raw_bounds["x"],
                            raw_bounds["y"],
                            raw_bounds["x"] + raw_bounds["width"],
                            raw_bounds["y"] + raw_bounds["height"],
                        )
                        if role_norm in ("window", "sheet", "dialog", "popover"):
                            child_clip = own_rect
                        elif role_norm == "scrollarea":
                            child_clip = self._intersect_rects(clip_rect, own_rect)

                    menu_selected = (
                        bool(attrs.get("AXSelected")) if attrs is not None else bool(self.value(item, "AXSelected"))
                    ) if (in_menu_bar and role in ("AXMenuBarItem", "AXMenuItem")) else True
                    if in_menu_bar and role in ("AXMenuBarItem", "AXMenuItem") and not menu_selected:
                        # A closed menu: its items exist in AX but are not on screen.
                        raw_children = ()
                    elif not secure:
                        if attrs is not None:
                            raw_children = []
                            for rel in ("AXChildren", "AXVisibleChildren", "AXContents"):
                                vals = attrs.get(rel)
                                if isinstance(vals, (list, tuple)):
                                    raw_children.extend(vals)
                                elif vals is not None:
                                    try:
                                        raw_children.extend(list(vals))
                                    except TypeError:
                                        pass
                            if extra_attrs is not None:
                                for rel in ("AXSheets", "AXWindows"):
                                    vals = extra_attrs.get(rel)
                                    if isinstance(vals, (list, tuple)):
                                        raw_children.extend(vals)
                                    elif vals is not None:
                                        try:
                                            raw_children.extend(list(vals))
                                        except TypeError:
                                            pass
                        else:
                            raw_children = self._iter_children(item, role)
                    else:
                        raw_children = ()
                    if raw_children:
                        child_idx = 0
                        for child in raw_children:
                            if child is None or self._element_seen(child, seen):
                                continue
                            if len(nodes) + len(queue) >= limit:
                                truncated = True
                                break
                            queue.append((node_id, f"{key}.{child_idx}", child, child_clip))
                            child_idx += 1
            finally:
                # Release all retained AXUIElementRef instances inside the autorelease pool.
                seen.clear()
            prefix = f"mac:{pid}:"
            kept = {k: v for k, v in getattr(self, "_pressable", {}).items() if not k.startswith(prefix)}
            kept.update(pressable)
            self._pressable = kept
            return {"nodes": nodes, "truncated": truncated or bool(queue) or bool(pending_roots)}

    def press_checkable(self, node, settle_s=None):
        """Press a checkbox or radio button from the latest tree through AXPress and report its value change.

        Returns None when the element cannot be confirmed to be the same one (role or frame changed) or the
        press was refused before acting, so the caller may still use a coordinate click. Once the press was
        delivered it never returns None, because a second, coordinate click could toggle the control back.
        """
        entry = getattr(self, "_pressable", {}).get(node.get("id"))
        if entry is None:
            return None
        item, role, recorded = entry
        expected = node.get("raw_bounds") or node.get("bounds")
        settle_s = MAC_PRESS_SETTLE_S if settle_s is None else settle_s

        def same_frame(a, b):
            return isinstance(a, dict) and isinstance(b, dict) and all(
                abs(float(a.get(k, 0)) - float(b.get(k, 0))) <= 1 for k in ("x", "y", "width", "height"))

        with self.objc.autorelease_pool():
            if self.string(item, "AXRole", 128) != role:
                return None
            if not same_frame(recorded, expected) or not same_frame(self.bounds(item), recorded):
                return None
            before = self.string(item, "AXValue", 16)
            code = self.ax.AXUIElementPerformAction(item, "AXPress")
            if code in MAC_PRESS_NOT_PERFORMED:
                return None
            after = before
            deadline = time.monotonic() + settle_s
            try:
                while True:
                    after = self.string(item, "AXValue", 16)
                    if after != before or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            except Exception:
                after = None
        result = {
            "ok": True,
            "method": "ax_press",
            "state_changed": after is not None and after != before,
            "checked_before": parse_checked_value(before),
            "checked": parse_checked_value(after) if after is not None else None,
        }
        if code != 0:
            result["ax_error"] = int(code)
        return result

    def _is_regular_app_pid(self, pid):
        """Return True when pid belongs to a regular foreground-capable macOS application."""
        try:
            ra_cls = getattr(self.appkit, "NSRunningApplication", None)
            reg_policy = getattr(self.appkit, "NSApplicationActivationPolicyRegular", 0)
            if ra_cls is None:
                return True
            ra = ra_cls.runningApplicationWithProcessIdentifier_(pid)
            if ra is None:
                return False
            policy_fn = getattr(ra, "activationPolicy", None)
            if policy_fn is None:
                return True
            return policy_fn() == reg_policy
        except Exception:
            return True

    def _cg_normal_window_pids(self):
        """Return live on-screen normal-layer (layer 0) regular-app (pid, owner_name) pairs ordered front-to-back."""
        cg = getattr(self, "quartz", None) or self.ax
        fn = getattr(cg, "CGWindowListCopyWindowInfo", None)
        if fn is None:
            return []
        try:
            opts = (
                getattr(cg, "kCGWindowListOptionOnScreenOnly", 1)
                | getattr(cg, "kCGWindowListExcludeDesktopElements", 16)
            )
            win_list = fn(opts, getattr(cg, "kCGNullWindowID", 0)) or ()
            out = []
            for w in win_list:
                layer = w.get("kCGWindowLayer", -1)
                if layer != 0:
                    continue
                alpha = w.get("kCGWindowAlpha", 1.0)
                if alpha is not None and float(alpha) <= 0.0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                if float(b.get("Width", 0) or 0) <= 1 or float(b.get("Height", 0) or 0) <= 1:
                    continue
                owner_pid = w.get("kCGWindowOwnerPID")
                if isinstance(owner_pid, int) and owner_pid > 0 and self._is_regular_app_pid(owner_pid):
                    out.append((owner_pid, str(w.get("kCGWindowOwnerName") or "")))
            return out
        except Exception:
            return []

    def windows(self):
        result = []
        self.known_windows.clear()
        deadline = time.monotonic() + 8
        with self.objc.autorelease_pool():
            candidate_pids = []
            seen_pids = set()
            # Include live WindowServer regular-app PIDs first so newly launched apps are never
            # missed when NSWorkspace.runningApplications() has not pumped an NSRunLoop.
            for cg_pid, _ in self._cg_normal_window_pids():
                if cg_pid not in seen_pids:
                    seen_pids.add(cg_pid)
                    candidate_pids.append(cg_pid)
            try:
                for program in self.appkit.NSWorkspace.sharedWorkspace().runningApplications():
                    if program.activationPolicy() != self.appkit.NSApplicationActivationPolicyRegular:
                        continue
                    pid = int(program.processIdentifier())
                    if pid not in seen_pids:
                        seen_pids.add(pid)
                        candidate_pids.append(pid)
            except Exception:
                pass
            use_batch = self._can_batch_values()
            use_batch_bounds = use_batch and type(self).bounds is MacAccessibility.bounds and "bounds" not in self.__dict__
            win_attrs = ("AXRole", "AXTitle", "AXPosition", "AXSize", "AXModal", "AXSheets", "AXChildren")
            for pid in candidate_pids:
                if time.monotonic() >= deadline or len(result) >= 100:
                    break
                owner = None
                for window in self.value(self.app(pid), "AXWindows") or ():
                    if time.monotonic() >= deadline or len(result) >= 100:
                        break
                    if use_batch:
                        wvals = self.values(window, win_attrs)
                        role = wvals["AXRole"]
                        if role is not None and role != "AXWindow":
                            continue
                        sheets = wvals["AXSheets"] or ()
                        wchildren = wvals["AXChildren"] or ()
                        title = self._string_from_value(wvals["AXTitle"], "AXTitle", 512)
                        wbounds = (
                            self._bounds_from_values(wvals["AXPosition"], wvals["AXSize"])
                            if use_batch_bounds else self.bounds(window)
                        )
                        modal = bool(wvals["AXModal"])
                    else:
                        role = self.value(window, "AXRole")
                        if role is not None and role != "AXWindow":
                            continue
                        sheets = self.value(window, "AXSheets") or ()
                        wchildren = self.value(window, "AXChildren") or ()
                        title = self.string(window, "AXTitle", 512)
                        wbounds = self.bounds(window)
                        modal = bool(self.value(window, "AXModal"))
                    identifier = f"mac:{pid}:{hash(window) & 0xffffffffffffffff:x}"
                    self.known_windows[identifier] = (pid, window)
                    has_sheet = len(sheets) > 0 or any(
                        self.value(child, "AXRole") == "AXSheet" for child in wchildren)
                    if owner is None:
                        owner = self.process_name(pid)
                    result.append({
                        "id": identifier, "process_id": pid, "title": title,
                        "bounds": wbounds, "owner_app": owner,
                        "modal": modal,
                        # A sheet blocks its window: close and input wait for the sheet (macOS D11).
                        "blocked": has_sheet,
                    })
        return result

    def process_name(self, pid):
        try:
            running = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
            if running is not None:
                return str(running.localizedName() or running.bundleIdentifier() or "")
        except Exception:
            pass
        return ""

    def foreground(self):
        """The frontmost app's focused window, with the id `windows()` gives it."""
        with self.objc.autorelease_pool():
            pid = self._frontmost_readings().get("pid")
            if pid is None:
                return None, None
            window = self.value(self.app(pid), "AXFocusedWindow")
            if window is None:
                return None, pid
            return f"mac:{pid}:{hash(window) & 0xffffffffffffffff:x}", pid

    def set_dimensions(self, window, name, kind, coordinates):
        value = self.native.AXValueCreate(kind, ctypes.byref(coordinates))
        if not value:
            raise OSError("macOS refused the window geometry")
        try:
            name_ref = self.cf.CFStringCreateWithCString(None, name.encode("ascii"), 0x08000100)
            if not name_ref:
                raise OSError("Could not allocate the macOS accessibility attribute")
            try:
                code = self.native.AXUIElementSetAttributeValue(self.objc.pyobjc_id(window), name_ref, value)
            finally:
                self.cf.CFRelease(name_ref)
        finally:
            self.cf.CFRelease(value)
        if code != 0:
            raise OSError("macOS refused the window geometry")

    def _frontmost_readings(self):
        """Read foreground process from live AX & WindowServer Mach IPC first, then AppKit NSWorkspace.

        In non-RunLoop Python server threads, NSWorkspace.sharedWorkspace().frontmostApplication()
        can remain frozen on an earlier process. Live AXFocusedApplication and CGWindowListCopyWindowInfo
        query WindowServer directly without depending on main-thread NSRunLoop delivery.
        """
        pool_fn = getattr(getattr(self, "objc", None), "autorelease_pool", None)
        ctx = pool_fn() if callable(pool_fn) else nullcontext()
        with ctx:
            return self._frontmost_readings_inner()

    def _frontmost_readings_inner(self):
        ax_pid = None
        ax_name = ""
        cg_pid = None
        cg_name = ""
        ws_pid = None
        ws_name = ""

        # 1. Live Accessibility server IPC (AXUIElementCreateSystemWide -> AXFocusedApplication)
        try:
            sys_fn = getattr(self.ax, "AXUIElementCreateSystemWide", None)
            pid_fn = getattr(self.ax, "AXUIElementGetPid", None)
            if sys_fn is not None and pid_fn is not None:
                sys_wide = sys_fn()
                focused_app = self.value(sys_wide, "AXFocusedApplication")
                if focused_app is not None:
                    res = pid_fn(focused_app, None)
                    if isinstance(res, tuple) and len(res) == 2:
                        err, pid_val = res
                        if err == 0 and isinstance(pid_val, int) and pid_val > 0:
                            ax_pid = pid_val
                    elif isinstance(res, int) and res > 0:
                        ax_pid = res
                    if ax_pid is not None:
                        ax_name = self.string(focused_app, "AXTitle", 256)
        except Exception:
            pass

        # 2. Live WindowServer IPC (top visible normal-layer window)
        cg_wins = self._cg_normal_window_pids()
        if cg_wins:
            cg_pid, cg_name = cg_wins[0]

        # 3. AppKit NSWorkspace (diagnostic + fallback when AX/CG probes are unavailable)
        try:
            ws = self.appkit.NSWorkspace.sharedWorkspace()
            front = ws.frontmostApplication() if ws is not None else None
            if front is not None:
                ws_pid = int(front.processIdentifier())
                ws_name = str(front.localizedName() or "")
        except Exception:
            pass

        resolved_pid = ax_pid if ax_pid is not None else (cg_pid if cg_pid is not None else ws_pid)
        if resolved_pid is None:
            resolved_name = ""
            source = "none"
        else:
            resolved_name = (
                (ax_name if ax_pid == resolved_pid and ax_name else "")
                or (cg_name if cg_pid == resolved_pid and cg_name else "")
                or (ws_name if ws_pid == resolved_pid and ws_name else "")
            )
            source = (
                "ax_focused_app" if ax_pid == resolved_pid else
                ("cg_window_list" if cg_pid == resolved_pid else "nsworkspace")
            )
        return {
            "pid": resolved_pid,
            "name": resolved_name,
            "source": source,
            "ax_focused_pid": ax_pid,
            "ax_focused_name": ax_name,
            "cg_top_window_pid": cg_pid,
            "cg_top_window_name": cg_name,
            "nsworkspace_pid": ws_pid,
            "nsworkspace_name": ws_name,
        }

    def _frontmost_app(self):
        readings = self._frontmost_readings()
        return readings["pid"], readings["name"]

    def _is_target_frontmost(self, target_pid, readings):
        ax_pid = readings["ax_focused_pid"]
        cg_pid = readings["cg_top_window_pid"]
        ws_pid = readings["nsworkspace_pid"]
        if ax_pid == target_pid:
            return True
        if cg_pid == target_pid and ax_pid in (None, target_pid):
            return True
        if ax_pid is None and cg_pid is None and ws_pid == target_pid:
            return True
        return False

    def _wait_frontmost(self, target_pid, timeout_s=0.6):
        deadline = time.monotonic() + timeout_s
        readings = self._frontmost_readings()
        while True:
            if self._is_target_frontmost(target_pid, readings):
                return True, target_pid, readings["name"], readings
            if time.monotonic() >= deadline:
                return False, readings["pid"], readings["name"], readings
            time.sleep(0.04)
            readings = self._frontmost_readings()

    def _set_ax_bool(self, element, attr_name, flag):
        try:
            setter = getattr(self.ax, "AXUIElementSetAttributeValue", None)
            if setter is not None:
                return setter(element, attr_name, bool(flag))
        except Exception:
            pass
        return -1

    def window_action(self, command, params):
        with self.objc.autorelease_pool():
            data = self.known_windows.get(params["id"])
            if not data or self.value(data[1], "AXRole") != "AXWindow":
                raise LookupError("Window is no longer available")
            pid, window = data
            if command == "windows.focus":
                from contract import CommandError

                application = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                if application is None:
                    raise LookupError("Window is no longer available")
                try:
                    if hasattr(application, "unhide"):
                        application.unhide()
                except Exception:
                    pass
                if self.value(window, "AXMinimized"):
                    self._set_ax_bool(window, "AXMinimized", False)

                # Tier 1: NSRunningApplication activation + AXFrontmost + AXMain + AXRaise
                opts = getattr(self.appkit, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
                opts |= getattr(self.appkit, "NSApplicationActivateAllWindows", 1 << 0)
                activated = False
                try:
                    activated = bool(application.activateWithOptions_(opts))
                except Exception:
                    activated = False
                if not activated and hasattr(application, "activate"):
                    try:
                        activated = bool(application.activate())
                    except Exception:
                        pass
                app_ax = self.app(pid)
                self._set_ax_bool(app_ax, "AXFrontmost", True)
                self._set_ax_bool(window, "AXMain", True)
                code = self.ax.AXUIElementPerformAction(window, "AXRaise")
                verified, front_pid, front_name, readings = self._wait_frontmost(pid, timeout_s=0.6)
                method = "cocoa_ax"

                # Tier 2: System Events AppleScript activation (handles macOS 14-26 cooperative activation blocks)
                if not verified:
                    try:
                        script = (
                            f'tell application "System Events" to set frontmost of '
                            f'(first application process whose unix id is {int(pid)}) to true'
                        )
                        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=6, check=False)
                        self._set_ax_bool(window, "AXMain", True)
                        code = self.ax.AXUIElementPerformAction(window, "AXRaise")
                        verified, front_pid, front_name, readings = self._wait_frontmost(pid, timeout_s=1.0)
                        if verified:
                            method = "system_events"
                    except (OSError, subprocess.SubprocessError):
                        pass

                # Tier 3: LaunchServices `open -a <bundlePath>` (bypasses background-CLI activation restriction)
                if not verified:
                    bundle_path = None
                    try:
                        url = application.bundleURL() if hasattr(application, "bundleURL") else None
                        if url is not None and hasattr(url, "path"):
                            bundle_path = str(url.path() or "")
                    except Exception:
                        bundle_path = None
                    if bundle_path:
                        try:
                            subprocess.run(["open", "-a", bundle_path], capture_output=True, timeout=8, check=False)
                            self._set_ax_bool(window, "AXMain", True)
                            code = self.ax.AXUIElementPerformAction(window, "AXRaise")
                            verified, front_pid, front_name, readings = self._wait_frontmost(pid, timeout_s=1.2)
                            if verified:
                                method = "launch_services"
                        except (OSError, subprocess.SubprocessError):
                            pass

                if not verified:
                    target_ax_front = None
                    try:
                        val = self.value(app_ax, "AXFrontmost")
                        if val is not None:
                            target_ax_front = bool(val)
                    except Exception:
                        pass
                    observed_pids = {
                        p for p in (
                            readings["ax_focused_pid"],
                            readings["cg_top_window_pid"],
                            readings["nsworkspace_pid"],
                        )
                        if p is not None
                    }
                    raise CommandError(
                        "window_focus_failed",
                        f"macOS window focus could not bring PID {pid} to the foreground; "
                        f"frontmost process remains PID {front_pid} ({front_name or 'unknown'}) "
                        f"via {readings['source']}.",
                        409,
                        details={
                            "window_id": params["id"],
                            "requested_pid": pid,
                            "frontmost_pid": front_pid,
                            "frontmost_app": front_name,
                            "frontmost_source": readings["source"],
                            "ax_focused_pid": readings["ax_focused_pid"],
                            "ax_focused_app": readings["ax_focused_name"],
                            "cg_top_window_pid": readings["cg_top_window_pid"],
                            "cg_top_window_app": readings["cg_top_window_name"],
                            "nsworkspace_pid": readings["nsworkspace_pid"],
                            "nsworkspace_app": readings["nsworkspace_name"],
                            "target_ax_frontmost": target_ax_front,
                            "conflicting_probes": len(observed_pids) > 1 or bool(target_ax_front),
                            "verified": False,
                            "activate_returned": activated,
                            "ax_raise_code": int(code) if code is not None else None,
                        },
                        retryable=True,
                    )
                if code != 0:
                    raise OSError("macOS refused the window operation")
                return {
                    "focused": True,
                    "verified": True,
                    "window_id": params["id"],
                    "process_id": pid,
                    "frontmost_pid": front_pid,
                    "frontmost_source": readings["source"],
                    "ax_focused_pid": readings["ax_focused_pid"],
                    "cg_top_window_pid": readings["cg_top_window_pid"],
                    "nsworkspace_pid": readings["nsworkspace_pid"],
                    "method": method,
                }
            elif command == "windows.close":
                button = self.value(window, "AXCloseButton")
                if button is None:
                    raise OSError("Window has no accessibility close button")
                code = self.ax.AXUIElementPerformAction(button, "AXPress")
            else:
                self.set_dimensions(window, "AXSize", 2, _Size(params["width"], params["height"]))
                self.set_dimensions(window, "AXPosition", 1, _Point(params["x"], params["y"]))
                return {}
            if code != 0:
                raise OSError("macOS refused the window operation")
            return {}


def _atspi_cache_mode(*, persistent=False):
    """Resolve effective AT-SPI2 cache policy ('default', 'none', or 'all').

    Persistent `--atspi-serve` workers run without a GLib MainLoop, so enabling
    `Atspi.Cache.ALL` freezes stale children and states across snapshots (#155, #156),
    while forcing `Atspi.Cache.NONE` on Java ATK Wrapper triggers synchronous D-Bus
    flooding/timeouts. Default to 'default' (leaving libatspi's mask untouched, matching
    proven v5.5.0 behavior) in persistent mode, keep 'all' for one-shot `--atspi`, and
    allow explicit override via `UI_TEST_LINUX_ATSPI_CACHE` (`default`/`none`/`all`).
    """
    raw = os.environ.get("UI_TEST_LINUX_ATSPI_CACHE", "auto").strip().lower()
    if raw in ("0", "none", "off", "false", "disabled"):
        return "none"
    if raw in ("1", "all", "on", "true", "enabled"):
        return "all"
    if raw == "default":
        return "default"
    return "default" if persistent else "all"


def _clear_atspi_cache(*objs):
    """Clear libatspi client-side caches on accessible roots/apps when supported."""
    for obj in objs:
        if obj is None:
            continue
        clear_fn = getattr(obj, "clear_cache", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass


def _set_atspi_cache_mask(obj, mask):
    if obj is None or mask is None:
        return
    set_mask = getattr(obj, "set_cache_mask", None)
    if callable(set_mask):
        try:
            set_mask(mask)
        except Exception:
            pass


def _enable_atspi_bulk_cache(desktop, pyatspi_mod, *, persistent=False):
    """Configure AT-SPI2 client caching safely for one-shot vs persistent workers (#155, #156).

    In persistent `--atspi-serve` mode (no GLib MainLoop), never enable `Atspi.Cache.ALL`
    by default — leaving libatspi's default mask untouched avoids both stale cached trees
    (#155/#156) and D-Bus timeout storms under `Atspi.Cache.NONE` on Java ATK Wrapper.
    """
    try:
        atspi = getattr(pyatspi_mod, "Atspi", None)
        cache_cls = getattr(atspi, "Cache", None) if atspi is not None else None
        mode = _atspi_cache_mode(persistent=persistent)
        if mode == "default":
            return "default"
        if mode == "none":
            cache_none = getattr(cache_cls, "NONE", None) if cache_cls is not None else None
            _set_atspi_cache_mask(desktop, cache_none)
            return "none"
        if persistent:
            _clear_atspi_cache(desktop)
        cache_all = getattr(cache_cls, "ALL", None) if cache_cls is not None else None
        _set_atspi_cache_mask(desktop, cache_all)
        return "all"
    except Exception:
        return "default"


def _atspi_interfaces(item):
    """Return the AT-SPI interface set for *item*, or None when unavailable (e.g. unit mocks)."""
    getter = getattr(item, "get_interfaces", None)
    if not callable(getter):
        return None
    try:
        raw = getter()
    except Exception:
        return None
    if isinstance(raw, (list, tuple, set, frozenset)) and all(isinstance(x, str) for x in raw):
        return frozenset(raw)
    return None


def linux_tree(limit=300, *, ref_store=None, persistent=False):
    from collections import deque

    import pyatspi

    limit = max(1, min(int(limit or 300), 2500))
    roots = []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        cache_mode = _enable_atspi_bulk_cache(desktop, pyatspi, persistent=persistent)
        atspi = getattr(pyatspi, "Atspi", None)
        cache_cls = getattr(atspi, "Cache", None) if atspi is not None else None
        cache_none = getattr(cache_cls, "NONE", None) if cache_cls is not None else None
        for app in desktop:
            if cache_mode == "none":
                _set_atspi_cache_mask(app, cache_none)
            elif cache_mode == "all" and persistent:
                _clear_atspi_cache(app)
            app_name = ""
            toolkit_name = ""
            try:
                app_name = str(getattr(app, "name", "") or "")
            except Exception:
                pass
            try:
                toolkit_name = str(getattr(app, "toolkitName", "") or "")
            except Exception:
                pass
            for window in app:
                if window.getState().contains(pyatspi.STATE_SHOWING):
                    roots.append((window, app_name, toolkit_name))
    except Exception:
        raise RuntimeError("Could not query the Linux accessibility bus") from None
    active = []
    for entry in roots:
        try:
            if entry[0].getState().contains(pyatspi.STATE_ACTIVE):
                active.append(entry)
        except Exception:
            continue
    if active:
        roots = active
    queue = deque((str(i), item, app_name, toolkit_name) for i, (item, app_name, toolkit_name) in enumerate(roots))
    nodes = []
    truncated = False
    click_action_names = {"click", "press", "activate", "toggle", "jump"}
    # Visit the editor and sibling controls before large nested menu trees.
    while queue and len(nodes) < limit:
        path, item, app_name, toolkit_name = queue.popleft()
        try:
            state = item.getState()
            role = item.getRoleName()
            protected = item.getRole() == pyatspi.ROLE_PASSWORD_TEXT
            ifaces = _atspi_interfaces(item) if cache_mode == "all" else None
            node_id = "atspi:" + path
            atspi_actions = []
            # Action names (e.g. "click", "activate") contain no secret text; collect them
            # even on ROLE_PASSWORD_TEXT so semantic focus/click works for JAW password fields (#68).
            if ifaces is None or "Action" in ifaces:
                try:
                    act_iface = item.queryAction()
                    n_act = min(int(getattr(act_iface, "nActions", 0) or 0), 16)
                    for ai in range(n_act):
                        aname = act_iface.getName(ai)
                        if aname:
                            atspi_actions.append(str(aname))
                except Exception:
                    pass
            visible = state.contains(pyatspi.STATE_SHOWING)
            values = {
                "id": node_id, "role": role, "name": "" if protected else (item.name or "")[:512],
                "parent_id": "atspi:" + path.rsplit(".", 1)[0] if "." in path else None,
                "text": "", "enabled": state.contains(pyatspi.STATE_ENABLED),
                "visible": visible, "bounds": None,
                "properties": {
                    "focused": state.contains(pyatspi.STATE_FOCUSED),
                    "selected": state.contains(pyatspi.STATE_SELECTED),
                    "checked": state.contains(pyatspi.STATE_CHECKED),
                    "editable": state.contains(pyatspi.STATE_EDITABLE),
                    "password": protected,
                },
            }
            if app_name:
                values["owner_app"] = app_name[:256]
            if atspi_actions:
                values["actions"] = atspi_actions
                if any(a.lower() in click_action_names for a in atspi_actions):
                    values["properties"]["clickable"] = True
            native_meta = {}
            if toolkit_name:
                native_meta["toolkit"] = toolkit_name[:128]
            if atspi_actions:
                native_meta["atspi_actions"] = atspi_actions
            if native_meta:
                values["native"] = native_meta
            if visible and (ifaces is None or "Component" in ifaces):
                try:
                    rect = item.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                    if rect.width > 0 and rect.height > 0:
                        values["bounds"] = box(rect.x, rect.y, rect.width, rect.height)
                except Exception:
                    pass
            if not protected:
                if ifaces is None or "Text" in ifaces:
                    try:
                        component = item.queryText()
                        values["text"] = component.getText(0, min(component.characterCount, 2048))
                    except Exception:
                        pass
                room = limit - len(nodes) - len(queue) - 1
                count = min(max(0, room), item.childCount)
                truncated = truncated or count < item.childCount
                queue.extend((f"{path}.{i}", item[i], app_name, toolkit_name) for i in range(count))
            if ref_store is not None:
                ref_store[node_id] = item
            nodes.append(values)
        except Exception:
            # A dynamic application can remove a node while the tree is being read.
            continue
    return {"nodes": nodes, "truncated": truncated or bool(queue)}


def _linux_atspi_perform_action(item, action_name="click"):
    if item is None:
        return {"ok": False, "error": "node_not_found"}
    want = str(action_name or "click").strip().lower()
    if want == "focus":
        try:
            comp = item.queryComponent()
            if comp is not None and bool(comp.grabFocus()):
                return {"ok": True, "action": "focus"}
        except Exception:
            pass
    try:
        act = item.queryAction()
        n = min(int(getattr(act, "nActions", 0) or 0), 32)
    except Exception:
        return {"ok": False, "error": "no_action_interface"}
    fallback_order = ("click", "press", "activate", "toggle", "jump")
    chosen_idx = None
    chosen_name = None
    names = []
    for idx in range(n):
        try:
            nm = str(act.getName(idx) or "")
        except Exception:
            nm = ""
        names.append((idx, nm))
        if nm.strip().lower() == want:
            chosen_idx, chosen_name = idx, nm
            break
    if chosen_idx is None:
        for cand in fallback_order:
            for idx, nm in names:
                if nm.strip().lower() == cand:
                    chosen_idx, chosen_name = idx, nm
                    break
            if chosen_idx is not None:
                break
    if chosen_idx is None:
        return {"ok": False, "error": "action_not_found"}
    try:
        ok = bool(act.doAction(chosen_idx))
        return {"ok": ok, "action": chosen_name}
    except Exception:
        return {"ok": False, "error": "do_action_failed"}


def _linux_resolve_node_by_path(node_id, *, persistent=False):
    import pyatspi

    raw = str(node_id or "").removeprefix("atspi:")
    parts = [int(p) for p in raw.split(".") if p.isdigit()]
    if not parts:
        return None
    roots = []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        cache_mode = _enable_atspi_bulk_cache(desktop, pyatspi, persistent=persistent)
        atspi = getattr(pyatspi, "Atspi", None)
        cache_cls = getattr(atspi, "Cache", None) if atspi is not None else None
        cache_none = getattr(cache_cls, "NONE", None) if cache_cls is not None else None
        for app in desktop:
            if cache_mode == "none":
                _set_atspi_cache_mask(app, cache_none)
            elif cache_mode == "all" and persistent:
                _clear_atspi_cache(app)
            for window in app:
                if window.getState().contains(pyatspi.STATE_SHOWING):
                    roots.append(window)
    except Exception:
        return None
    active = [w for w in roots if w.getState().contains(pyatspi.STATE_ACTIVE)]
    if active:
        roots = active
    if parts[0] >= len(roots):
        return None
    cur = roots[parts[0]]
    for idx in parts[1:]:
        try:
            if idx >= cur.childCount:
                return None
            cur = cur[idx]
        except Exception:
            return None
    return cur


def linux_tree_serve():
    import sys

    import pyatspi  # noqa: F401 - warm import once for persistent worker

    last_refs = {}
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    for line in sys.stdin:
        cmd = line.strip()
        if not cmd:
            continue
        if cmd == "QUIT":
            break
        parts = cmd.split()
        if parts[0] == "DO_ACTION" and len(parts) >= 2:
            node_id = parts[1]
            action_name = parts[2] if len(parts) >= 3 else "click"
            item = last_refs.get(node_id)
            if item is None:
                item = _linux_resolve_node_by_path(node_id, persistent=True)
            try:
                payload = _linux_atspi_perform_action(item, action_name)
                payload["node_id"] = node_id
            except Exception:
                payload = {"ok": False, "error": "do_action_exception", "node_id": node_id}
            sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
            sys.stdout.flush()
            continue
        limit = 300
        if len(parts) >= 2 and parts[0] == "SNAPSHOT" and parts[1].isdigit():
            limit = int(parts[1])
        try:
            last_refs.clear()
            payload = linux_tree(limit=limit, ref_store=last_refs, persistent=True)
        except Exception:
            payload = {"nodes": [], "truncated": False}
        sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
        sys.stdout.flush()


def _unwrap_desktop_driver(driver):
    """Unwrap DesktopApps / SimulatorDriver wrappers to reach the underlying DesktopDriver."""
    cur = driver
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if hasattr(cur, "ax") or hasattr(cur, "win"):
            return cur
        nxt = getattr(cur, "driver", None) or getattr(cur, "window", None)
        if nxt is None or nxt is cur:
            break
        cur = nxt
    return driver


def _find_macos_host_network_prompt_deny_button(nodes):
    """Return the 'Don't Allow' button node if nodes represent macOS's runner Python local-network prompt."""
    if not nodes:
        return None
    has_python_lan_prompt = False
    deny_btn = None
    for n in nodes:
        if not isinstance(n, dict) or not n.get("visible", True):
            continue
        role = str(n.get("role") or "").lower()
        lbl = str(n.get("label") or n.get("name") or n.get("text") or "").strip()
        low = lbl.lower()
        if role in ("statictext", "text", "heading", "window", "dialog", "alert"):
            if "find devices on local networks" in low and "python" in low:
                has_python_lan_prompt = True
        if role == "button" and n.get("enabled", True) and n.get("bounds"):
            if low in ("don’t allow", "don't allow"):
                deny_btn = n
    return deny_btn if (has_python_lan_prompt and deny_btn is not None) else None


def _probe_macos_usernotificationcenter_pid(ax=None):
    """Fast (<1ms) check returning (pid_or_None, quartz_probed_bool) for on-screen macOS system prompt windows."""
    prompt_owners = ("usernotificationcenter", "coreservicesuiagent", "securityagent")
    if ax is not None and hasattr(ax, "_frontmost_readings"):
        try:
            readings = ax._frontmost_readings()
            name = str((readings or {}).get("name") or "").lower()
            if any(tok in name for tok in prompt_owners) and readings.get("pid"):
                return int(readings["pid"]), True
        except Exception:
            pass
    if platform.system() != "Darwin":
        return None, False
    try:
        import Quartz
        try:
            import objc
            pool_ctx = objc.autorelease_pool()
        except Exception:
            pool_ctx = nullcontext()
        with pool_ctx:
            opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
            wins = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or ()
            for w in wins:
                owner = str(w.get("kCGWindowOwnerName") or "").lower()
                layer = int(w.get("kCGWindowLayer") or 0)
                if any(tok in owner for tok in prompt_owners) and layer >= 0:
                    b = w.get("kCGWindowBounds") or {}
                    if float(b.get("Width") or 0) >= 120 and float(b.get("Height") or 0) >= 80:
                        pid = w.get("kCGWindowOwnerPID")
                        return (int(pid) if pid else -1), True
        return None, True
    except Exception:
        return None, False


def _find_macos_usernotificationcenter_pid(ax=None):
    """Fast (<1ms) check returning UserNotificationCenter's PID if it owns the foreground or an on-screen alert window."""
    pid, _ = _probe_macos_usernotificationcenter_pid(ax=ax)
    return pid


def dismiss_macos_host_network_prompt(*, ax=None, driver=None, click_fn=None, nodes=None, fast_check=False):
    """Safely deny the macOS runner's 'Allow Python to find devices on local networks?' system prompt.

    Only acts when the macOS AX tree specifically displays a local-network prompt for Python
    with a visible 'Don't Allow' / 'Don’t Allow' button, never touching user-app dialogs.
    """
    raw_driver = _unwrap_desktop_driver(driver)
    if ax is None and raw_driver is not None:
        ax = getattr(raw_driver, "ax", None) or getattr(getattr(raw_driver, "window", None), "ax", None)
    unc_pid, quartz_probed = _probe_macos_usernotificationcenter_pid(ax) if nodes is None else (None, False)
    if nodes is None and unc_pid is None and (fast_check or (ax is None and quartz_probed)):
        return False
    ax_auto_created = False
    if nodes is None:
        ax_auto_created = ax is None
        if ax is None:
            if platform.system() != "Darwin":
                return False
            try:
                from ApplicationServices import AXIsProcessTrusted
                if not AXIsProcessTrusted():
                    return False
                ax = MacAccessibility()
            except Exception:
                return False
        if ax_auto_created and unc_pid and unc_pid > 0:
            try:
                snap = ax.tree(limit=120, pid=unc_pid)
            except Exception:
                snap = {}
            nodes = snap.get("nodes") or []
            if _find_macos_host_network_prompt_deny_button(nodes) is None:
                try:
                    snap = ax.tree(limit=120)
                    nodes = snap.get("nodes") or []
                except Exception:
                    pass
        else:
            try:
                snap = ax.tree(limit=120)
            except Exception:
                snap = {}
            nodes = snap.get("nodes") or []
            if _find_macos_host_network_prompt_deny_button(nodes) is None and unc_pid and unc_pid > 0:
                try:
                    snap = ax.tree(limit=120, pid=unc_pid)
                    nodes = snap.get("nodes") or []
                except Exception:
                    pass
    deny_btn = _find_macos_host_network_prompt_deny_button(nodes)
    if deny_btn is None:
        return False
    b = deny_btn["bounds"]
    cx, cy = b["x"] + b["width"] // 2, b["y"] + b["height"] // 2
    if click_fn is not None:
        click_fn(cx, cy)
        return True
    clicked = False
    if raw_driver is not None and hasattr(raw_driver, "click"):
        raw_driver.click({"x": cx, "y": cy})
        clicked = True
    elif raw_driver is not None and hasattr(raw_driver, "window") and hasattr(raw_driver.window, "click"):
        raw_driver.window.click({"x": cx, "y": cy})
        clicked = True
    else:
        try:
            import Quartz
            try:
                import objc
                pool_ctx = objc.autorelease_pool()
            except Exception:
                pool_ctx = nullcontext()
            with pool_ctx:
                for ev_type in (Quartz.kCGEventMouseMoved, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
                    ev = Quartz.CGEventCreateMouseEvent(None, ev_type, (cx, cy), Quartz.kCGMouseButtonLeft)
                    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            clicked = True
        except Exception:
            return False
    if clicked:
        # Wait briefly for UserNotificationCenter's alert fade-out before returning to capture/snapshot.
        deadline = time.monotonic() + 0.6
        time.sleep(0.2)
        while ax is not None and time.monotonic() < deadline:
            try:
                after = ax.tree(limit=60, pid=unc_pid) if (unc_pid and unc_pid > 0 and ax_auto_created) else ax.tree(limit=60)
                if _find_macos_host_network_prompt_deny_button(after.get("nodes") or ()) is None:
                    break
            except Exception:
                break
            time.sleep(0.1)
    return clicked


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["--atspi"]:
        print(json.dumps(linux_tree(), ensure_ascii=True))
    elif sys.argv[1:] == ["--atspi-serve"]:
        linux_tree_serve()
    else:
        sys.exit("Expected --atspi or --atspi-serve")
