"""Native control for the interactive desktop in a hosted UI session."""

import ctypes  # noqa: F401
import json
import math
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import subprocess
import threading
import time

from desktop_linux_atspi import (  # noqa: F401
    _atspi_cache_mode,
    _atspi_interfaces,
    _clear_atspi_cache,
    _enable_atspi_bulk_cache,
    _linux_atspi_perform_action,
    _linux_resolve_node_by_path,
    _set_atspi_cache_mask,
    linux_tree,
    linux_tree_serve,
)
from desktop_macos import (  # noqa: F401
    MAC_CHECKABLE_ROLES,
    MAC_KEYS,
    MAC_PRESS_NOT_PERFORMED,
    MAC_PRESS_SETTLE_S,
    MacAccessibility,
    _Point,
    _Size,
    _find_macos_host_network_prompt_deny_button,
    _find_macos_usernotificationcenter_pid,
    _probe_macos_usernotificationcenter_pid,
    _unwrap_desktop_driver,
    dismiss_macos_host_network_prompt,
)
from desktop_windows import (  # noqa: F401
    JAB_CLICKABLE_ROLES,
    JAB_CLICK_ACTIONS,
    MAX_CLIPBOARD_BYTES,
    WINDOWS_KEYS,
    WINDOWS_TREE,
    WINDOWS_TREE_CORE,
    WINDOWS_TREE_SERVER,
    WindowsDesktop,
    collect_windows_tree,
    try_windows_jab_click,
)


MOUSE_BUTTONS = {"left": 1, "middle": 2, "right": 3}
POINTER_COMMANDS = ("pointer.move", "pointer.click", "pointer.double_tap", "pointer.long_press",
                    "pointer.drag", "pointer.swipe", "pointer.scroll")
CLIPBOARD_COMMANDS = ("text.insert", "text.replace", "text.clear", "clipboard.get", "clipboard.set")
WINDOW_COMMANDS = ("windows.list", "windows.focus", "windows.move_resize", "windows.close",
                   "ui.windows", "ui.active_window", "ui.active_application")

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
        self._jab_init_attempted = False
        self._win_worker = None
        self._linux_worker = None
        if target == "macos":
            try:
                from ApplicationServices import AXIsProcessTrusted
                if AXIsProcessTrusted():
                    self.ax = MacAccessibility()
            except (ImportError, AttributeError, OSError):
                pass

    def _get_jab(self):
        """Lazily initialize WindowsJavaAccessBridge only when a JVM foreground window is encountered."""
        jab = getattr(self, "jab", None)
        if jab is not None:
            return jab
        if getattr(self, "target", None) != "windows" or getattr(self, "_jab_init_attempted", True):
            return None
        self._jab_init_attempted = True
        try:
            from windows_jab import WindowsJavaAccessBridge
            self.jab = WindowsJavaAccessBridge()
        except Exception:
            self.jab = None
        return self.jab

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
            if proc is not None:
                try:
                    if proc.poll() is None:
                        if proc.stdin:
                            proc.stdin.write("QUIT\n")
                            proc.stdin.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    self._reap_worker(proc)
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
            still = next((w for w in self._ui_windows() if _same_window_id(w["id"], window_id)), None)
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
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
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
            x11 = self._x11() if hasattr(self, "_x11_init_attempted") else None
            if x11 is not None and callable(getattr(x11, "selection_owner", None)):
                try:
                    if x11.selection_owner("CLIPBOARD") == 0:
                        return ""
                except Exception:
                    pass
            try:
                output = os_command("xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING")
            except RuntimeError:
                # An unowned/empty CLIPBOARD (or an app offering only STRING/TEXT) makes xclip exit 1.
                try:
                    output = os_command("xclip", "-selection", "clipboard", "-o")
                except RuntimeError:
                    return ""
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
        if not any(_same_window_id(window["id"], window_id) for window in self.windows()):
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
            moved = next((window for window in self.windows() if _same_window_id(window["id"], window_id)), None)
            return {"window_id": window_id, "bounds": moved["bounds"]} if moved else {"window_id": window_id}
        return {}

    @staticmethod
    def _reap_worker(proc):
        if proc is None:
            return
        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass
        try:
            alive = proc.poll() is None
        except (OSError, ValueError):
            alive = True
        if alive:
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
        reader = getattr(proc, "_uita_win_reader_thread", None)
        if isinstance(reader, threading.Thread) and reader.is_alive():
            reader.join(timeout=0.25)
        stdout = getattr(proc, "stdout", None)
        if stdout is not None:
            try:
                stdout.close()
            except (OSError, ValueError, RuntimeError):
                pass

    @staticmethod
    def _ensure_windows_line_queue(proc):
        """Lazily attach a single persistent daemon stdout reader thread and queue to *proc*."""
        q = getattr(proc, "_uita_win_line_queue", None)
        if isinstance(q, queue.Queue):
            return q
        q = queue.Queue()
        stdout = proc.stdout

        def _reader():
            try:
                while True:
                    line = stdout.readline()
                    if not line:
                        q.put(("eof", None))
                        return
                    if isinstance(line, (bytes, bytearray)):
                        line = line.decode("utf-8", errors="replace")
                    q.put(("line", line))
            except Exception as exc:
                q.put(("err", exc))

        t = threading.Thread(target=_reader, name="uita-win-worker-stdout", daemon=True)
        setattr(proc, "_uita_win_line_queue", q)
        setattr(proc, "_uita_win_reader_thread", t)
        t.start()
        return q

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
                chunk = os.read(fd, 65536)
                if not chunk:
                    if buf:
                        line_bytes = bytes(buf)
                        buf.clear()
                        return line_bytes.decode("utf-8", errors="replace")
                    raise ConnectionResetError("Desktop accessibility worker closed stdout")
                buf.extend(chunk)
        else:
            q = DesktopDriver._ensure_windows_line_queue(proc)
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("Desktop accessibility worker timed out")
            try:
                kind, payload = q.get(timeout=rem)
            except queue.Empty:
                raise TimeoutError("Desktop accessibility worker timed out") from None
            if kind == "err":
                raise payload
            if kind == "eof":
                q.put(("eof", None))
                raise ConnectionResetError("Desktop accessibility worker closed stdout")
            return payload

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
        except (OSError, TimeoutError, ConnectionResetError, ValueError):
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

    @staticmethod
    def _linux_atspi_script():
        helper = Path(__file__).resolve().with_name("desktop_linux_atspi.py")
        return str(helper if helper.is_file() else Path(__file__).resolve())

    def _linux_atspi_do_action(self, node_id, action_name="click", *, timeout=5.0):
        """Invoke an AT-SPI Action on a live node via the persistent Linux AT-SPI worker."""
        if self.win or self.ax:
            return None
        proc = getattr(self, "_linux_worker", None)
        if proc is None or proc.poll() is not None:
            if proc is not None:
                self._reap_worker(proc)
            proc = self._start_line_worker(
                ["/usr/bin/python3", self._linux_atspi_script(), "--atspi-serve"],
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

    _JAB_CLICK_ACTIONS = JAB_CLICK_ACTIONS
    _JAB_CLICKABLE_ROLES = JAB_CLICKABLE_ROLES

    def _try_windows_jab_click(self, node, snapshot=None, *, force=False):
        """Invoke a native Windows Java Access Bridge action on clickable JAB nodes."""
        return try_windows_jab_click(self, node, snapshot, force=force)

    def try_semantic_click(self, node, snapshot=None, *, force=False):
        """Perform a toolkit-native semantic click when coordinates are unreliable (e.g. Linux Java ATK Wrapper,
        Windows Java Access Bridge).

        On macOS a checkbox or radio button is pressed through AXPress: WebKit may report a checkbox frame
        that spans its label, so the centre of that frame can miss the control (#49).
        """
        if self.ax and node.get("role") in ("checkbox", "radiobutton", "radio", "switch"):
            press = getattr(self.ax, "press_checkable", None)
            if callable(press):
                return press(node)
            return None
        if self.win or getattr(self, "target", None) == "windows":
            return self._try_windows_jab_click(node, snapshot, force=force)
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
            data, t1, engine = collect_windows_tree(self, limit)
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
            atspi_script = self._linux_atspi_script()
            data = None
            if use_worker:
                for attempt in range(LINUX_EMPTY_TREE_RETRIES + 1):
                    data = self._query_line_worker(
                        "_linux_worker",
                        ["/usr/bin/python3", atspi_script, "--atspi-serve"],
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
                for attempt in range(LINUX_EMPTY_TREE_RETRIES + 1):
                    encoded = os_command("/usr/bin/python3", atspi_script, "--atspi", str(limit), timeout=14)
                    data = json.loads(encoded.decode("utf-8"))
                    if (isinstance(data, dict) and data.get("nodes")) or (isinstance(data, list) and data) or attempt == LINUX_EMPTY_TREE_RETRIES:
                        break
                    time.sleep(LINUX_EMPTY_TREE_WAIT_S)
                t1 = time.monotonic()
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


if __name__ == "__main__":
    import sys

    if sys.argv[1:2] == ["--atspi"]:
        lim = int(sys.argv[2]) if len(sys.argv) >= 3 and sys.argv[2].isdigit() else 300
        print(json.dumps(linux_tree(limit=lim), ensure_ascii=True))
    elif sys.argv[1:] == ["--atspi-serve"]:
        linux_tree_serve()
    else:
        sys.exit("Expected --atspi [limit] or --atspi-serve")
