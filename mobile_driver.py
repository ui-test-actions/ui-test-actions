"""Allowlisted automation commands for Android emulators and iOS simulators."""

import base64
import json
import os
from pathlib import Path
import plistlib
import re
from shlex import quote
import struct
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
import uuid
from xml.etree import ElementTree

from contract import CommandError
from mobile import select_device
from mobile_environment import MobileEnvironment
from semantics import (
    annotate_modal_occlusion,
    normalize_android_role,
    parse_numeric_value,
    supported_actions,
    unified_label,
)


_PACKAGE_ID = re.compile(r"[A-Za-z][A-Za-z_0-9]*(?:\.[A-Za-z_0-9][A-Za-z_0-9-]*)+")
_IME_ID = "dev.uitest.sessionime/.SessionIme"
_IME_PACKAGE = "dev.uitest.sessionime"
_IME_ACTION = "dev.uitest.sessionime.OPERATION"
_MAX_TEXT_BYTES = 16384
_MAX_HIERARCHY_BYTES = 2 << 20
_ANDROID_KEYS = {
    "alt": "ALT_LEFT", "back": "BACK", "backspace": "DEL", "ctrl": "CTRL_LEFT",
    "delete": "FORWARD_DEL", "end": "MOVE_END", "enter": "ENTER", "esc": "ESCAPE",
    "home": "MOVE_HOME", "left": "DPAD_LEFT", "meta": "META_LEFT", "pagedown": "PAGE_DOWN",
    "pageup": "PAGE_UP", "right": "DPAD_RIGHT", "shift": "SHIFT_LEFT", "space": "SPACE",
    "tab": "TAB", "up": "DPAD_UP", "down": "DPAD_DOWN", "devicehome": "HOME",
    "volumeup": "VOLUME_UP", "volumedown": "VOLUME_DOWN", "appswitch": "APP_SWITCH",
    "menu": "MENU", "pause": "BREAK", "insert": "INSERT", "capslock": "CAPS_LOCK",
    "printscreen": "SYSRQ", "numlock": "NUM_LOCK", "scrolllock": "SCROLL_LOCK",
    "-": "MINUS", "+": "PLUS",
}
_ANDROID_KEYS.update({"arrow" + key: _ANDROID_KEYS[key] for key in ("up", "down", "left", "right")})
_ANDROID_KEYS.update({f"f{number}": f"F{number}" for number in range(1, 13)})
_ANDROID_KEYS.update({key: key.upper() for key in "abcdefghijklmnopqrstuvwxyz0123456789"})
_KEY_ALIASES = {
    "control": "ctrl", "command": "meta", "cmd": "meta", "win": "meta", "super": "meta",
    "option": "alt", "escape": "esc", "return": "enter", "page-up": "pageup",
    "page-down": "pagedown", "del": "delete", "spacebar": "space",
}
_ANDROID_ROTATIONS = {
    "portrait": "0", "landscape": "1", "reverse_portrait": "2", "reverse_landscape": "3",
}
_ROTATION_NAMES = {
    "0": "portrait", "1": "landscape", "2": "reverse_portrait", "3": "reverse_landscape",
}
_ANDROID_ROLES = {
    "Button": "button", "CheckBox": "checkbox", "EditText": "textbox", "ImageButton": "button",
    "ImageView": "image", "RadioButton": "radio", "SeekBar": "slider", "Spinner": "combobox",
    "Switch": "switch", "TextView": "text", "ToggleButton": "button", "ScrollView": "scrollarea",
    "ListView": "list", "RecyclerView": "list",
}


def _run(*args, stdin=None, timeout=20):
    try:
        return subprocess.run(
            args, input=stdin, check=True, capture_output=True, timeout=timeout,
        ).stdout
    except subprocess.TimeoutExpired as error:
        raise subprocess.TimeoutExpired(Path(args[0]).name, error.timeout) from None
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{Path(args[0]).name} returned exit code {error.returncode}") from None


def _utf8(text):
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    encoded = text.encode("utf-8")
    if b"\0" in encoded or len(encoded) > _MAX_TEXT_BYTES:
        raise ValueError("text cannot contain NUL or exceed 16 KiB as UTF-8")
    return encoded


def _key(key):
    name = _KEY_ALIASES.get(key.lower(), key.lower())
    if name.startswith("key") and len(name) == 4:
        name = name[3:]
    if name.startswith("digit") and len(name) == 6:
        name = name[5:]
    if name not in _ANDROID_KEYS:
        raise ValueError("Android keyboard key is unsupported")
    return "KEYCODE_" + _ANDROID_KEYS[name]


def _android_sdk_tools():
    home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not home:
        return None, None
    sdk = Path(home)
    bt_dir = sdk / "build-tools"
    tools = sdk / "build-tools" / "35.0.0"
    if not tools.is_dir() and bt_dir.is_dir():
        candidates = sorted(p for p in bt_dir.iterdir() if p.is_dir())
        if candidates:
            tools = candidates[-1]
    plat_dir = sdk / "platforms"
    jar = sdk / "platforms" / "android-35" / "android.jar"
    if not jar.is_file() and plat_dir.is_dir():
        jars = sorted(plat_dir.glob("android-*/android.jar"))
        if jars:
            jar = jars[-1]
    if tools.is_dir() and jar.is_file():
        return tools, jar
    return None, None


def parse_android_windows(text):
    """Parse `dumpsys window windows` output into structured window descriptors."""
    windows = []
    current_focus = ""
    focus_match = re.search(r"mCurrentFocus=Window\{[0-9a-fA-F]+\s+u\d+\s+([^}]+)\}", text)
    if focus_match:
        current_focus = focus_match[1].strip()
    focused_app = ""
    fapp_match = re.search(r"mFocusedApp=ActivityRecord\{[0-9a-fA-F]+\s+u\d+\s+([^\s}]+)", text)
    if fapp_match:
        focused_app = fapp_match[1].strip()
    blocks = re.split(r"(?m)^\s*Window #(\d+)\s+Window\{([0-9a-fA-F]+)\s+u\d+\s+([^}]+)\}:", text)
    # blocks: [prefix, num, handle, title, body, num, handle, title, body, ...]
    total = (len(blocks) - 1) // 4
    for i in range(total):
        idx = int(blocks[1 + i * 4])
        handle = blocks[2 + i * 4]
        title = blocks[3 + i * 4].strip()
        body = blocks[4 + i * 4]
        if "mViewVisibility=0x0" not in body and "mHasSurface=true" not in body:
            continue
        pkg_match = re.search(r"package=([A-Za-z0-9_.-]+)", body)
        owner = pkg_match[1] if pkg_match else title.split("/", 1)[0]
        ty_match = re.search(r"\bty=([A-Z0-9_]+)", body)
        ty = ty_match[1] if ty_match else "APPLICATION"
        frame_match = re.search(r"(?:mFrame|frame|containing)=\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", body)
        bounds = None
        if frame_match:
            x, y, r, b = map(int, frame_match.groups())
            if r > x and b > y:
                bounds = {"x": x, "y": y, "width": r - x, "height": b - y}
        if ty == "INPUT_METHOD":
            wtype = "keyboard"
        elif ty == "STATUS_BAR":
            wtype = "status_bar"
        elif ty == "NAVIGATION_BAR":
            wtype = "navigation_bar"
        elif "DIALOG" in ty or "ALERT" in ty or "POPUP" in ty:
            wtype = "dialog"
        elif "SYSTEM" in ty or owner in (
            "com.android.systemui", "com.google.android.permissioncontroller",
            "com.android.permissioncontroller", "com.google.android.documentsui",
            "com.android.documentsui", "com.google.android.providers.media.module",
            "com.android.intentresolver", "android",
        ):
            wtype = "system_ui"
        else:
            wtype = "application"
        focused = bool(
            (current_focus and title == current_focus)
            or (focused_app and focused_app in title)
            or "mHasFocus=true" in body
        )
        modal = wtype == "dialog" or (focused and "permissioncontroller" in owner)
        windows.append({
            "id": f"android:win:{handle}",
            "title": title[:256],
            "owner_app": owner[:256],
            "type": wtype,
            "bounds": bounds,
            "z_order": total - idx,
            "active": focused,
            "focused": focused,
            "modal": modal,
            "dismissible": modal or wtype in ("dialog", "system_ui"),
        })
    windows.sort(key=lambda w: w["z_order"])
    if windows and not any(w["active"] for w in windows):
        # Fallback when dumpsys window windows omits mCurrentFocus (e.g. Android 15): mark topmost interactive window active.
        for w in reversed(windows):
            if w["type"] in ("application", "dialog") or (
                w["type"] == "system_ui" and w["owner_app"] != "com.android.systemui"
            ):
                w["active"] = True
                w["focused"] = True
                break
    return windows


def parse_android_tree(data, *, windows=None, window_filter=None, include_hidden=True):
    if len(data) > _MAX_HIERARCHY_BYTES or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise RuntimeError("Android UI hierarchy exceeds its safe document limits")
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise RuntimeError("Android UI hierarchy is unavailable or invalid") from None
    active_win = None
    if windows:
        active_win = next((w for w in reversed(windows) if w.get("active")), windows[-1])
    result = []
    focused_id = None
    stack = [(child, None) for child in reversed(list(root))]
    while stack:
        node, parent = stack.pop()
        if node.tag != "node":
            continue
        if len(result) == 4000:
            raise RuntimeError("Android UI hierarchy exceeds 4000 nodes")
        attrs = node.attrib
        class_name = attrs.get("class", "")
        kind = class_name.rsplit(".", 1)[-1]
        secret = attrs.get("password") == "true"
        geometry = re.fullmatch(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", attrs.get("bounds", ""))
        bounds = None
        if geometry:
            x, y, right, bottom = map(int, geometry.groups())
            bounds = {"x": x, "y": y, "width": max(0, right - x), "height": max(0, bottom - y)}
        identifier = str(len(result) + 1)
        role = normalize_android_role(class_name, attrs)
        name = "" if secret else attrs.get("content-desc", "")[:1024]
        text = "" if secret else attrs.get("text", "")[:4096]
        visible = bool(bounds and bounds["width"] and bounds["height"]) and attrs.get("visible-to-user") != "false"
        enabled = attrs.get("enabled") != "false"
        pkg = attrs.get("package", "")[:256]
        res_id = attrs.get("resource-id", "")[:512]

        props = {
            "resource_id": res_id,
            "class": class_name[:256],
            "package": pkg,
            **{flag: attrs.get(flag) == "true" for flag in (
                "clickable", "long-clickable", "scrollable", "enabled", "focusable",
                "focused", "checkable", "checked", "selected", "password",
            )},
        }
        if role == "textbox" or "EditText" in class_name:
            props["editable"] = True
        if role == "slider":
            props["adjustable"] = True
        if role in ("alert", "dialog"):
            props["modal"] = True
        if props.get("focused"):
            focused_id = identifier

        label = "" if secret else unified_label(name, text, attrs.get("hint", ""))
        entry = {
            "id": identifier,
            "parent_id": parent,
            "name": name,
            "label": label[:512],
            "text": text,
            "role": role,
            "native_role": class_name[:256] or kind or "view",
            "visible": visible,
            "bounds": bounds,
            "raw_bounds": bounds,
            "enabled": enabled,
            "resource_id": res_id,
            "properties": props,
            "actions": supported_actions(role, props),
        }
        if res_id and not secret:
            entry["accessibility_id"] = res_id
        if pkg:
            entry["owner_app"] = pkg
        if active_win:
            entry["window_id"] = active_win["id"]
        if not secret:
            num = parse_numeric_value(text)
            if num is not None and role in ("slider", "progress"):
                entry["value"] = text
                entry["numeric_value"] = num
            elif props.get("checkable"):
                entry["value"] = "1" if props.get("checked") else "0"
            native = {k: v for k, v in attrs.items() if k in (
                "class", "package", "resource-id", "content-desc", "hint", "index", "naf",
            ) and v}
            if native:
                entry["native"] = native

        if include_hidden or visible:
            if not window_filter or pkg == window_filter or entry.get("window_id") == window_filter:
                result.append(entry)
        stack.extend((child, identifier) for child in reversed(list(node)))
    annotate_modal_occlusion(result, windows)
    out = {"nodes": result}
    if windows is not None:
        out["windows"] = windows
    if focused_id is not None:
        out["focused_element_id"] = focused_id
    return out


class AndroidTouch:
    """Single-process on-device Android touch injector for precise multi-tap and drags."""

    def __init__(self, driver):
        self.driver = driver
        self.remote_path = f"/data/local/tmp/uitest-touch-{uuid.uuid4().hex[:10]}.dex"
        self.installed = False

    def install(self):
        tools, jar = _android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME build-tools/platforms unavailable for AndroidTouch")
        source = Path(__file__).resolve().parent / "mobile_touch" / "TouchInjector.java"
        if not source.is_file():
            raise RuntimeError("TouchInjector.java source missing")
        with tempfile.TemporaryDirectory(prefix="uitest-touch-") as directory:
            build = Path(directory)
            classes = build / "classes"
            dex = build / "dex"
            classes.mkdir()
            dex.mkdir()
            _run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                 "-d", str(classes), str(source), timeout=40)
            bytecode = sorted(str(f) for f in classes.rglob("*.class"))
            _run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                 "--output", str(dex), *bytecode, timeout=40)
            self.driver.adb("push", str(dex / "classes.dex"), self.remote_path, timeout=20)
            self.installed = True

    def run(self, *args, timeout=20):
        cmd = f"CLASSPATH={quote(self.remote_path)} app_process / dev.uitest.touch.TouchInjector " + " ".join(
            quote(str(a)) for a in args
        )
        return self.driver.adb("shell", cmd, timeout=timeout)

    def tap(self, x, y, count=1, interval_ms=80, hold_ms=40):
        self.run("tap", x, y, count, interval_ms, hold_ms)

    def path(self, points, duration_ms=400, steps=40, hold_ms=0, end_hold_ms=0):
        pts = [f"{px},{py}" for px, py in points]
        self.run("path", duration_ms, steps, hold_ms, end_hold_ms, *pts)

    def multi(self, tracks, duration_ms=450, steps=30):
        encoded = [";".join(f"{pt['x']},{pt['y']}" for pt in track) for track in tracks]
        self.run("multi", duration_ms, steps, *encoded)

    def close(self):
        if self.installed:
            try:
                self.driver.shell("rm", "-f", self.remote_path, timeout=3)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            self.installed = False


class AndroidIme:
    def __init__(self, driver):
        self.driver = driver
        self.installed = False
        self.previous = None
        self.active = False

    def install(self):
        tools, jar = _android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME must point to the SDK to build the test input method")
        source = Path(__file__).resolve().parent / "mobile_ime"
        if self.driver.shell("pm", "list", "packages", _IME_PACKAGE).splitlines().count(
            f"package:{_IME_PACKAGE}".encode()
        ):
            raise RuntimeError("A test IME with the reserved package ID is already installed")
        with tempfile.TemporaryDirectory(prefix="uitest-ime-") as directory:
            build = Path(directory)
            classes = build / "classes"
            dex = build / "dex"
            classes.mkdir()
            dex.mkdir()
            apk = build / "ime.apk"
            key = build / "ime.jks"
            _run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                 "-d", str(classes), str(source / "SessionIme.java"), timeout=40)
            bytecode = sorted(str(file) for file in classes.rglob("*.class"))
            _run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                 "--output", str(dex), *bytecode, timeout=40)
            _run(str(tools / "aapt"), "package", "-f", "-M", str(source / "AndroidManifest.xml"),
                 "-I", str(jar), "-S", str(source / "res"), "-F", str(apk))
            result = subprocess.run(
                [str(tools / "aapt"), "add", str(apk), "classes.dex"], cwd=dex,
                capture_output=True, timeout=20, check=False,
            )
            if result.returncode:
                raise RuntimeError("Android build tools could not add the IME bytecode")
            _run("keytool", "-genkeypair", "-noprompt", "-keystore", str(key), "-storepass", "android",
                 "-keypass", "android", "-alias", "uitest", "-keyalg", "RSA", "-keysize", "2048",
                 "-validity", "2", "-dname", "CN=Temporary UI Test Session Input", timeout=40)
            _run(str(tools / "apksigner"), "sign", "--ks", str(key), "--ks-pass", "pass:android", str(apk))
            self.driver.adb("install", str(apk), timeout=60)
            self.installed = True

    def _broadcast(self, operation, text=None, *, activate=True):
        if activate:
            self.activate()
        args = ["am", "broadcast", "--receiver-foreground", "-a", _IME_ACTION,
                "-p", _IME_PACKAGE, "--es", "operation", operation]
        if text is not None:
            args.extend(("--es", "payload", base64.b64encode(_utf8(text)).decode("ascii")))
        response = self.driver.shell(*args, timeout=5).decode("utf-8", errors="replace")
        match = re.search(r'result=(\d+)(?:, data="([A-Za-z0-9+/=]*)")?', response)
        return (int(match[1]), match[2]) if match else (0, None)

    def activate(self):
        if self.active:
            return
        if self.previous is None:
            self.previous = self.driver.shell("settings", "get", "secure", "default_input_method").decode().strip()
        self.driver.shell("ime", "enable", _IME_ID)
        self.driver.shell("ime", "set", _IME_ID)
        for _ in range(8):
            if self._broadcast("ping", activate=False)[0] == 42:
                self.active = True
                return
            time.sleep(0.125)
        raise RuntimeError("Android test input method did not register with the emulator")

    def execute(self, operation, text=None):
        for _ in range(4):
            code, data = self._broadcast(operation, text)
            if code == 42:
                return base64.b64decode(data or "", validate=True).decode("utf-8")
            if code != 43:
                break
            time.sleep(0.125)
        if code == 43:
            raise CommandError("element_not_actionable", "Focus an editable Android field before inserting text.", 422)
        raise RuntimeError("Android input method or focused application rejected the requested operation")

    def close(self):
        try:
            if self.previous and self.previous not in ("null", _IME_ID):
                self.driver.shell("ime", "set", self.previous, timeout=3)
        finally:
            if self.installed:
                try:
                    if self.previous is not None:
                        self.driver.shell("ime", "disable", _IME_ID, timeout=3)
                finally:
                    self.driver.adb("uninstall", _IME_PACKAGE, timeout=5)


class MobileDriver:
    def __init__(self, legacy, target, *, checked_ios_device=None):
        if target not in {"android", "ios"}:
            raise ValueError("Mobile driver requires Android or iOS")
        self.legacy = legacy
        self.target = target
        self.app_ids = frozenset(
            item.strip() for item in os.environ.get("UI_TEST_APP_IDS", "").split(",") if item.strip()
        )
        if not all(_PACKAGE_ID.fullmatch(item) and item != _IME_PACKAGE for item in self.app_ids):
            raise ValueError("Configured mobile app IDs must be package or bundle IDs")
        self.install_paths = json.loads(os.environ.get("UI_TEST_APP_INSTALLS") or "{}")
        if not isinstance(self.install_paths, dict) or any(
            key not in self.app_ids or not isinstance(path, str) or not path
            for key, path in self.install_paths.items()
        ):
            raise ValueError("Configure app install paths as an object keyed by allowlisted app ID")
        self.url_schemes = frozenset(
            item.strip().lower()
            for item in os.environ.get("UI_TEST_DEEPLINK_SCHEMES", "").split(",")
            if item.strip()
        )
        if not all(re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme) for scheme in self.url_schemes):
            raise ValueError("Configure a comma-separated list of URL schemes")
        if self.url_schemes & {"file", "javascript", "data", "intent"}:
            raise ValueError("Local file, executable and Android intent URL schemes are unsupported")
        self.environment = MobileEnvironment(self, os.environ.get("UI_TEST_APP_ENVIRONMENT") or "{}")
        self.ime = None
        self.touch = None
        self.previous_rotation = None
        self.target_scope = {"scope": "active"}
        self._windows_cache = (0.0, None)
        if target == "android":
            if os.environ.get("UI_TEST_ANDROID_IME", "1") != "0":
                ime = AndroidIme(self)
                try:
                    if not legacy.adb[-1].startswith("emulator-"):
                        raise RuntimeError("The temporary test input method requires an Android emulator")
                    ime.install()
                except subprocess.TimeoutExpired:
                    print("Android Unicode and clipboard are unavailable: test input method setup timed out", flush=True)
                except (OSError, RuntimeError) as error:
                    print(f"Android Unicode and clipboard are unavailable: {error}", flush=True)
                else:
                    self.ime = ime
            if os.environ.get("UI_TEST_ANDROID_TOUCH", "1") != "0" and os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"):
                if os.environ.get("UI_TEST_ANDROID_TOUCH", "1") != "0" and legacy and getattr(legacy, "adb", None):
                    touch = AndroidTouch(self)
                    try:
                        touch.install()
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                    else:
                        self.touch = touch
        else:
            requested = os.environ.get("UI_TEST_DEVICE", "")
            if checked_ios_device:
                self.device = checked_ios_device
            elif self.legacy is None and requested:
                from uuid import UUID
                self.device = str(UUID(requested)).upper()
            else:
                booted = json.loads(_run("xcrun", "simctl", "list", "devices", "booted", "-j", timeout=40))
                available = [
                    item["udid"] for runtime, devices in booted["devices"].items()
                    if ".iOS-" in runtime for item in devices if item["state"] == "Booted"
                ]
                self.device = select_device(requested, available, "booted iOS simulator")

    def capabilities(self):
        commands = list(self.environment.capabilities())
        if self.target == "android":
            commands.extend((
                "pointer.click", "pointer.double_tap", "pointer.long_press",
                "pointer.drag", "pointer.swipe", "pointer.scroll",
                "keyboard.press", "keyboard.visible", "keyboard.dismiss",
                "tree.snapshot", "device.orientation", "device.rotate",
                "device.info", "device.configure",
                "ui.windows", "ui.target", "ui.active_window", "ui.active_application",
                "alert.present", "alert.accept", "alert.deny", "alert.dismiss",
            ))
            if self.touch:
                commands.extend(("pointer.pinch", "pointer.gesture"))
        if self.ime or self.target == "ios":
            commands.extend(("clipboard.get", "clipboard.set"))
            if self.legacy is not None:
                commands.extend(("text.insert", "text.replace", "text.clear"))
        if self.target == "ios" and self.legacy is not None:
            commands.extend(("pointer.pinch", "device.rotate"))
        if self.app_ids:
            commands.extend((
                "app.launch", "app.close", "app.restart", "app.uninstall", "app.metrics",
                "app.status", "app.background", "app.foreground", "app.suspend", "app.resume",
                "app.terminate", "app.kill", "app.wait_ready",
            ))
            if self.target == "android" or self.install_paths:
                commands.append("app.reset")
        if self.install_paths:
            commands.append("app.install")
        if self.url_schemes:
            commands.append("app.deeplink")
        return commands

    def adb(self, *args, timeout=20):
        return _run(*self.legacy.adb, *args, timeout=timeout)

    def shell(self, *args, timeout=20):
        # adb passes this command to a remote POSIX shell.
        return self.adb("shell", " ".join(quote(item) for item in args), timeout=timeout)

    def simctl(self, command, *args, stdin=None, timeout=20):
        return _run("xcrun", "simctl", command, self.device, *args, stdin=stdin, timeout=timeout)

    def _require_simulator_focus(self):
        from AppKit import NSWorkspace

        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if not app or str(app.bundleIdentifier()).lower() != "com.apple.iphonesimulator":
            raise CommandError("focus_required", "Click inside the iOS Simulator before sending text.", 409)

    def _clipboard(self, command, params):
        if self.ime:
            if command == "clipboard.get":
                return {"text": self.ime.execute(command)}
            self.ime.execute(command, params["text"])
            return {}
        if command == "clipboard.get":
            raw = self.simctl("pbpaste")
            if len(raw) > _MAX_TEXT_BYTES:
                raise RuntimeError("iOS pasteboard text exceeds 16 KiB")
            return {"text": raw.decode("utf-8")}
        self.simctl("pbcopy", stdin=_utf8(params["text"]))
        return {}

    def _text(self, params, *, force_replace=False):
        entry = params["text"]
        replace = True if force_replace else bool(params.get("replace"))
        if self.ime:
            self.ime.execute("text.replace" if replace else "text.insert", entry)
            return {}
        self._require_simulator_focus()
        self.simctl("pbcopy", stdin=_utf8(entry))
        if replace:
            self.legacy.gui.hotkey("command", "a")
        self.legacy.gui.hotkey("command", "v")
        return {}

    def _text_clear(self):
        if self.ime:
            self.ime.execute("text.clear")
            return {"cleared": True}
        if self.target == "android":
            self.shell("input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_A")
            self.shell("input", "keyevent", "KEYCODE_DEL")
            return {"cleared": True}
        self._require_simulator_focus()
        self.legacy.gui.hotkey("command", "a")
        self.legacy.gui.press("backspace")
        return {"cleared": True}

    def _ios_pinch(self, params):
        self._require_simulator_focus()
        q = self.legacy.quartz
        start = (params["x"], params["y"])
        end = (params["end_x"], params["end_y"])
        if end == start:
            raise ValueError("Provide distinct start and end positions.")
        duration = max(0.1, params.get("duration_ms", 400) / 1000)
        option = q.kCGEventFlagMaskAlternate

        def mouse(event_type, point, flags=option):
            event = q.CGEventCreateMouseEvent(None, event_type, point, q.kCGMouseButtonLeft)
            q.CGEventSetFlags(event, flags)
            q.CGEventPost(q.kCGHIDEventTap, event)

        def modifier(down):
            event = q.CGEventCreateKeyboardEvent(None, 58, down)
            q.CGEventSetFlags(event, option if down else 0)
            q.CGEventPost(q.kCGHIDEventTap, event)

        mouse(q.kCGEventMouseMoved, start, 0)
        modifier(True)
        try:
            mouse(q.kCGEventMouseMoved, start)
            time.sleep(.12)
            mouse(q.kCGEventLeftMouseDown, start)
            try:
                self.legacy.interpolate((start, end), duration,
                                        lambda x, y: mouse(q.kCGEventLeftMouseDragged, (x, y)))
            finally:
                mouse(q.kCGEventLeftMouseUp, end)
        finally:
            modifier(False)
        return {}

    def _click(self, params):
        if params.get("button", "left") != "left":
            raise ValueError("Android touch supports the primary button only")
        x, y = params["x"], params["y"]
        hold = params.get("hold_ms", 0)
        count = params.get("count", 1)
        interval = params.get("interval_ms", 80)
        if hold and count != 1:
            raise ValueError("Android touch cannot combine a hold with repeated taps")
        if self.touch and (count > 1 or hold > 0):
            try:
                self.touch.tap(x, y, count=count, interval_ms=interval, hold_ms=hold if hold else 40)
                return {"method": "touch_injector"}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        sx, sy = str(x), str(y)
        if hold:
            self.shell("input", "swipe", sx, sy, sx, sy, str(hold))
        elif count == 1:
            self.shell("input", "tap", sx, sy)
        else:
            tap = f"input tap {quote(sx)} {quote(sy)}"
            self.adb("shell", " && ".join([tap] * count))
        return {}

    def _drag(self, params):
        if params.get("button", "left") != "left":
            raise ValueError("Android touch supports the primary button only")
        duration_ms = params.get("duration_ms", 450)
        steps = params.get("steps", max(12, min(60, duration_ms // 12)))
        hold_ms = params.get("hold_ms", 0)
        end_hold_ms = params.get("end_hold_ms", 0)
        if self.touch:
            try:
                if params.get("points"):
                    pts = [(p["x"], p["y"]) for p in params["points"]]
                else:
                    pts = [(params["x"], params["y"]), (params["end_x"], params["end_y"])]
                self.touch.path(pts, duration_ms=duration_ms, steps=steps,
                                hold_ms=hold_ms, end_hold_ms=end_hold_ms)
                return {"method": "touch_injector"}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        points = tuple(str(params[key]) for key in ("x", "y", "end_x", "end_y"))
        self.shell("input", "draganddrop", *points, str(duration_ms))
        return {}

    def _swipe(self, params):
        duration_ms = params.get("duration_ms", 350)
        if self.touch:
            try:
                self.touch.path(
                    [(params["x"], params["y"]), (params["end_x"], params["end_y"])],
                    duration_ms=duration_ms, steps=params.get("steps", 24),
                )
                return {"method": "touch_injector"}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        points = tuple(str(params[key]) for key in ("x", "y", "end_x", "end_y"))
        self.shell("input", "swipe", *points, str(duration_ms))
        return {}

    def _scroll(self, params):
        png = self.legacy.capture()
        width, height = struct.unpack_from(">II", png, 16)
        x, y = params["x"], params["y"]
        end_x = min(width - 1, max(0, x - params.get("dx", 0) * 24))
        end_y = min(height - 1, max(0, y - params.get("dy", 0) * 24))
        if (x, y) == (end_x, end_y):
            raise ValueError("Scroll starts too close to the screen edge or has no distance")
        self.shell("input", "swipe", str(x), str(y), str(end_x), str(end_y), "330")
        return {"end_x": end_x, "end_y": end_y}

    def _keys(self, params):
        keys = tuple(_key(key) for key in params["keys"])
        if len(keys) > 1:
            modifiers = {"KEYCODE_CTRL_LEFT", "KEYCODE_ALT_LEFT", "KEYCODE_SHIFT_LEFT", "KEYCODE_META_LEFT"}
            if any(key not in modifiers for key in keys[:-1]) or len(keys) != len(set(keys)):
                raise ValueError("A keyboard chord requires distinct modifiers followed by one key")
        self.shell("input", "keyevent" if len(keys) == 1 else "keycombination", *keys)
        return {}

    def _android_windows(self, *, use_cache=False):
        now = time.monotonic()
        if use_cache:
            cached_at, cached = self._windows_cache
            if cached is not None and now - cached_at < 2.0:
                return cached
        try:
            raw = self.shell("dumpsys", "window", "windows", timeout=8).decode("utf-8", errors="replace")
            parsed = parse_android_windows(raw)
            self._windows_cache = (now, parsed)
            return parsed
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return []

    def _android_keyboard_visible(self):
        try:
            raw = self.shell("dumpsys", "input_method", timeout=5).decode("utf-8", errors="replace")
            input_view_shown = "mIsInputViewShown=true" in raw
            input_shown = "mInputShown=true" in raw
            bounds = None
            for win in self._android_windows():
                if win["type"] == "keyboard" and win.get("bounds") and win["bounds"].get("height", 0) > 0:
                    bounds = win["bounds"]
                    break
            # SessionIme is headless (onEvaluateInputViewShown=false), so bare mInputShown=true
            # without an actual visible InputMethod view/window must not be treated as a visible keyboard.
            if self.ime and self.ime.active:
                visible = bool(input_view_shown or bounds is not None)
            else:
                visible = bool(input_view_shown or (input_shown and bounds is not None))
            return {"visible": visible, "bounds": bounds}
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return {"visible": False, "bounds": None}

    def _android_keyboard_dismiss(self):
        kb = self._android_keyboard_visible()
        if not kb["visible"]:
            if self.ime and self.ime.active:
                try:
                    self.ime.execute("keyboard.dismiss")
                except (CommandError, RuntimeError):
                    pass
            return {"dismissed": True, "was_visible": False}
        if self.ime and self.ime.active:
            try:
                self.ime.execute("keyboard.dismiss")
            except (CommandError, RuntimeError):
                pass
            time.sleep(0.2)
            after = self._android_keyboard_visible()
            return {"dismissed": not after["visible"], "was_visible": True, "method": "session_ime"}
        self.shell("input", "keyevent", "KEYCODE_BACK")
        time.sleep(0.2)
        after = self._android_keyboard_visible()
        return {"dismissed": not after["visible"], "was_visible": True, "method": "back_key"}

    def _snapshot(self, params=None):
        params = params or {}
        windows = self._android_windows(use_cache=True) if self.target == "android" else None
        scope = params.get("scope") or self.target_scope.get("scope", "active")
        window_filter = params.get("window_id") or self.target_scope.get("window_id") or self.target_scope.get("owner_app")
        include_hidden = params.get("include_hidden", True)
        last_error = None
        for attempt in range(2):
            path = f"/data/local/tmp/uitest-tree-{uuid.uuid4().hex}.xml"
            try:
                script = (
                    f"uiautomator dump {quote(path)} >/dev/null 2>&1 && cat {quote(path)}; "
                    f"s=$?; rm -f {quote(path)}; exit $s"
                )
                data = self.adb("exec-out", "sh", "-c", script, timeout=16)
                return parse_android_tree(
                    data, windows=windows,
                    window_filter=None if scope == "all" else window_filter,
                    include_hidden=include_hidden,
                )
            except RuntimeError as error:
                last_error = error
                if attempt == 0:
                    time.sleep(0.35)
        raise CommandError("driver_not_ready", str(last_error), 503, retryable=True, retry_after_ms=400) from None

    def _android_current_rotation(self):
        try:
            val = self.shell("settings", "get", "system", "user_rotation", timeout=4).decode().strip()
            if val in _ROTATION_NAMES:
                return _ROTATION_NAMES[val]
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        return "portrait"

    def _orientation(self, params):
        orientation = params["orientation"]
        if orientation == "current":
            return {"orientation": self._android_current_rotation(), "verified": True}
        if orientation not in _ANDROID_ROTATIONS and orientation != "auto":
            raise ValueError("Android orientation requires a portrait or landscape direction, or auto")
        if self.previous_rotation is None:
            self.previous_rotation = [
                self.shell("settings", "get", "system", name).decode().strip()
                for name in ("accelerometer_rotation", "user_rotation")
            ]
        if orientation == "auto":
            self.shell("settings", "put", "system", "accelerometer_rotation", "1")
        else:
            self.shell("settings", "put", "system", "accelerometer_rotation", "0")
            self.shell("settings", "put", "system", "user_rotation", _ANDROID_ROTATIONS[orientation])
        wait_ms = params.get("wait_settled_ms", 0)
        if wait_ms > 0 and orientation != "auto" and self.legacy:
            target_landscape = "landscape" in orientation
            deadline = time.monotonic() + wait_ms / 1000.0
            while time.monotonic() < deadline:
                try:
                    png = self.legacy.capture()
                    w, h = struct.unpack_from(">II", png, 16)
                    if (w > h) == target_landscape:
                        return {"orientation": orientation, "viewport": [w, h], "verified": True}
                except (OSError, RuntimeError, struct.error, subprocess.SubprocessError):
                    break
                time.sleep(0.15)
        return {"orientation": orientation}

    def _android_rotate(self, params):
        direction = params["direction"]
        cur = int(_ANDROID_ROTATIONS.get(self._android_current_rotation(), "0"))
        nxt = (cur + (1 if direction == "left" else 3)) % 4
        target_name = _ROTATION_NAMES[str(nxt)]
        return self._orientation({"orientation": target_name, "wait_settled_ms": params.get("wait_settled_ms", 3000)})

    def _android_device_info(self):
        def prop(name):
            try:
                return self.shell("getprop", name, timeout=4).decode("utf-8", errors="replace").strip()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                return ""

        model = prop("ro.product.model") or "Android Device"
        os_ver = prop("ro.build.version.release")
        api_raw = prop("ro.build.version.sdk")
        api_level = int(api_raw) if api_raw.isdigit() else None
        arch = prop("ro.product.cpu.abi")
        serial = self.legacy.adb[-1] if self.legacy and getattr(self.legacy, "adb", None) else ""
        is_emu = serial.startswith("emulator-") or "sdk" in model.lower() or "emulator" in prop("ro.hardware").lower()

        phys_w = phys_h = vp_w = vp_h = 0
        resized = False
        try:
            wm = self.shell("wm", "size", timeout=4).decode("utf-8", errors="replace")
            pm = re.search(r"Physical size:\s*(\d+)x(\d+)", wm)
            om = re.search(r"Override size:\s*(\d+)x(\d+)", wm)
            if pm:
                phys_w, phys_h = int(pm[1]), int(pm[2])
            if om:
                vp_w, vp_h = int(om[1]), int(om[2])
                resized = (vp_w, vp_h) != (phys_w, phys_h)
            else:
                vp_w, vp_h = phys_w, phys_h
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass

        density = 420
        try:
            dm = self.shell("wm", "density", timeout=4).decode("utf-8", errors="replace")
            override_d = re.search(r"Override density:\s*(\d+)", dm)
            phys_d = re.search(r"Physical density:\s*(\d+)", dm)
            if override_d:
                density = int(override_d[1])
            elif phys_d:
                density = int(phys_d[1])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass

        scale = round(density / 160.0, 2) if density else 1.0
        dp_w = round(vp_w / scale) if scale else 0
        dp_h = round(vp_h / scale) if scale else 0
        width_class = "expanded" if dp_w >= 840 else ("medium" if dp_w >= 600 else "compact")
        height_class = "expanded" if dp_h >= 900 else ("medium" if dp_h >= 480 else "compact")
        layout_class = "tablet" if min(dp_w, dp_h) >= 600 else "phone"
        return {
            "platform": "android",
            "model": model,
            "device_id": serial,
            "os_version": os_ver,
            "api_level": api_level,
            "form_factor_hardware": "emulator" if is_emu else "physical",
            "resized_emulator": bool(is_emu and resized),
            "arch": arch,
            "physical_display": {"width": phys_w, "height": phys_h},
            "viewport": {"width": vp_w, "height": vp_h},
            "logical_dp": {"width": dp_w, "height": dp_h},
            "density_dpi": density,
            "scale": scale,
            "orientation": self._android_current_rotation(),
            "window_size_class": {
                "width": width_class, "height": height_class, "layout_class": layout_class,
            },
            "driver": {"name": "android_adb", "version": "2.0"},
            "capabilities": sorted(self.capabilities()),
        }

    def _android_configure(self, params):
        applied = {}
        if "appearance" in params:
            self.shell("cmd", "uimode", "night", "yes" if params["appearance"] == "dark" else "no")
            applied["appearance"] = params["appearance"]
        if "font_scale" in params:
            self.shell("settings", "put", "system", "font_scale", str(params["font_scale"]))
            applied["font_scale"] = params["font_scale"]
        if "orientation" in params:
            applied["orientation"] = self._orientation({"orientation": params["orientation"], "wait_settled_ms": 3000})
        return applied

    def _app_id(self, params):
        identifier = params.get("id")
        if identifier not in self.app_ids:
            raise ValueError("The requested app is outside this session's allowlist")
        return identifier

    def _app_install_path(self, identifier):
        path = self.install_paths.get(identifier)
        if not path:
            raise ValueError("No runner install path was configured for the requested app")
        artifact = Path(path).resolve(strict=True)
        if self.target == "android" and artifact.suffix.lower() == ".apk" and artifact.is_file():
            home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
            if not home:
                raise RuntimeError("ANDROID_HOME must point to the SDK to verify install artifacts")
            tools, _ = _android_sdk_tools()
            tools = tools or (Path(home) / "build-tools" / "35.0.0")
            manifest = _run(str(tools / "aapt"), "dump", "badging", str(artifact))
            if not manifest.startswith(f"package: name='{identifier}' ".encode()):
                raise ValueError("Configured APK package ID does not match the requested app")
            return str(artifact)
        if self.target == "ios" and artifact.suffix.lower() == ".app" and artifact.is_dir():
            with (artifact / "Info.plist").open("rb") as input_file:
                if plistlib.load(input_file).get("CFBundleIdentifier") != identifier:
                    raise ValueError("Configured Simulator app bundle ID does not match the requested app")
            return str(artifact)
        raise ValueError("Use a configured Android .apk file or iOS Simulator .app directory")

    def _install(self, identifier, artifact):
        if self.target == "android":
            self.adb("install", "-r", artifact, timeout=45)
        else:
            self.simctl("install", artifact, timeout=45)
        return {"id": identifier}

    def _android_app_status(self, identifier):
        from process_metrics import android_metrics
        metrics = android_metrics(self.shell, identifier)
        pid = metrics.get("pid")
        foreground = False
        if pid is not None:
            try:
                acts = self.shell("dumpsys", "activity", "activities", timeout=5).decode("utf-8", errors="replace")
                foreground = bool(re.search(
                    rf"(?:mResumedActivity|topResumedActivity).*{re.escape(identifier)}", acts
                ))
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        state = "not_running" if not metrics["running"] else ("foreground" if foreground else "background")
        return {"id": identifier, "running": metrics["running"], "pid": pid,
                "foreground": foreground, "state": state}

    def _android_wait_ready(self, identifier, timeout_ms=15000, require_tree=True, stable_ms=200):
        deadline = time.monotonic() + timeout_ms / 1000.0
        started = time.monotonic()
        last_reason = "not_started"
        while True:
            status = self._android_app_status(identifier)
            if status["running"] and status["foreground"]:
                if not require_tree:
                    return {"id": identifier, "ready": True, "pid": status["pid"],
                            "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                try:
                    tree = self._snapshot()
                    if tree.get("nodes"):
                        if stable_ms > 0:
                            time.sleep(min(stable_ms / 1000.0, 0.5))
                        return {"id": identifier, "ready": True, "pid": status["pid"],
                                "nodes": len(tree["nodes"]),
                                "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                    last_reason = "empty_tree"
                except (CommandError, RuntimeError) as err:
                    last_reason = str(err)
            else:
                last_reason = status["state"]
            if time.monotonic() >= deadline:
                raise CommandError("app_not_ready", f"Android app '{identifier}' did not become ready ({last_reason}).",
                                   503, details={"id": identifier, "state": last_reason},
                                   retryable=True, retry_after_ms=500)
            time.sleep(0.2)

    def _android_resolve_launcher(self, identifier):
        output = self.shell("cmd", "package", "resolve-activity", "--brief", "-a",
                            "android.intent.action.MAIN", "-c",
                            "android.intent.category.LAUNCHER", "-p", identifier).decode().splitlines()
        component = next((line for line in reversed(output) if line.startswith(identifier + "/")), None)
        if not component:
            raise RuntimeError("Android app has no resolved launcher activity")
        return component

    def _android_app(self, command, identifier, params=None):
        params = params or {}
        if command == "app.status":
            return self._android_app_status(identifier)
        if command == "app.wait_ready":
            return self._android_wait_ready(
                identifier,
                timeout_ms=params.get("timeout_ms", 15000),
                require_tree=params.get("require_tree", True),
                stable_ms=params.get("stable_ms", 200),
            )
        if command in ("app.background", "app.suspend"):
            before = self._android_app_status(identifier)
            self.shell("input", "keyevent", "KEYCODE_HOME")
            time.sleep(0.35)
            after = self._android_app_status(identifier)
            return {"id": identifier, "pid": after.get("pid") or before.get("pid"),
                    "state": after["state"], "backgrounded": not after["foreground"]}
        if command in ("app.foreground", "app.resume"):
            component = self._android_resolve_launcher(identifier)
            if b"Status: ok" not in self.shell("am", "start", "-W", "-n", component):
                raise CommandError("app_launch_failed", "Android launcher activity did not resume.", 502)
            if params.get("wait_ready", False):
                return self._android_wait_ready(identifier, timeout_ms=params.get("timeout_ms", 15000))
            return {"id": identifier}
        if command == "app.terminate":
            before = self._android_app_status(identifier)
            self.shell("am", "force-stop", identifier)
            after = self._android_app_status(identifier)
            return {"id": identifier, "previous_pid": before.get("pid"), "running": after["running"]}
        if command == "app.kill":
            preserve = bool(params.get("preserve_state", False))
            before = self._android_app_status(identifier)
            if preserve:
                self.shell("input", "keyevent", "KEYCODE_HOME")
                time.sleep(0.45)
                self.shell("am", "kill", identifier)
                time.sleep(0.25)
                after = self._android_app_status(identifier)
                if after["running"] and before.get("pid") and after.get("pid") == before.get("pid"):
                    # Fallback to kill-all / pid signal when cached process was not reaped yet.
                    try:
                        self.shell("am", "kill", "--user", "all", identifier)
                        time.sleep(0.25)
                        after = self._android_app_status(identifier)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                return {
                    "id": identifier, "previous_pid": before.get("pid"),
                    "running": after["running"],
                    "terminated": not after["running"] or after.get("pid") != before.get("pid"),
                    "mode": "background_kill",
                }
            self.shell("am", "force-stop", identifier)
            after = self._android_app_status(identifier)
            return {"id": identifier, "previous_pid": before.get("pid"),
                    "running": after["running"], "terminated": not after["running"], "mode": "force_stop"}
        if command == "app.reset":
            if self.shell("pm", "clear", identifier).strip() != b"Success":
                raise RuntimeError("Android app data could not be reset")
        elif command == "app.uninstall":
            self.adb("uninstall", identifier, timeout=30)
        else:
            if command in {"app.close", "app.restart"}:
                self.shell("am", "force-stop", identifier)
            if command in {"app.launch", "app.restart"}:
                component = self._android_resolve_launcher(identifier)
                start_args = ["am", "start", "-W"]
                if command == "app.restart":
                    start_args.extend(("-f", "0x10008000"))
                start_args.extend(("-n", component))
                if b"Status: ok" not in self.shell(*start_args):
                    raise CommandError("app_launch_failed", "Android launcher activity did not start.", 502)
                if params.get("wait_ready", False):
                    return self._android_wait_ready(identifier, timeout_ms=params.get("timeout_ms", 15000))
        return {"id": identifier}

    def _launch_simulator(self, identifier, locale, restart=True):
        args = ["--terminate-running-process"] if restart else []
        args.extend((self.device, identifier))
        if locale:
            args.extend(("-AppleLanguages", f'("{locale}")', "-AppleLocale", locale.replace("-", "_")))
        _run("xcrun", "simctl", "launch", *args)

    def _ios_app(self, command, identifier, params=None):
        params = params or {}
        if command == "app.status":
            from process_metrics import simulator_metrics
            m = simulator_metrics(self.simctl, identifier)
            return {"id": identifier, "running": m["running"], "pid": m.get("pid"),
                    "state": "running" if m["running"] else "not_running"}
        if command == "app.reset":
            artifact = self._app_install_path(identifier)
            self.simctl("uninstall", identifier)
            return self._install(identifier, artifact)
        if command in {"app.launch", "app.restart", "app.foreground", "app.resume"}:
            self._launch_simulator(identifier, self.environment.ios_locales.get(identifier),
                                   restart=command == "app.restart")
        elif command in {"app.terminate", "app.kill"}:
            self.simctl("terminate", identifier)
        elif command in {"app.background", "app.suspend"}:
            self.simctl("launch", "com.apple.springboard")
        elif command == "app.wait_ready":
            from process_metrics import simulator_metrics
            deadline = time.monotonic() + params.get("timeout_ms", 15000) / 1000.0
            while time.monotonic() < deadline:
                m = simulator_metrics(self.simctl, identifier)
                if m["running"]:
                    return {"id": identifier, "ready": True, "pid": m.get("pid")}
                time.sleep(0.2)
            raise CommandError("app_not_ready", f"iOS app '{identifier}' did not become ready.", 503,
                               retryable=True, retry_after_ms=500)
        else:
            self.simctl({"app.close": "terminate", "app.uninstall": "uninstall"}[command], identifier)
        return {"id": identifier}

    def _open_url(self, params):
        url = params["url"]
        if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\x00-\x20\x7f]", url):
            raise ValueError("URL must be a single encoded URI of no more than 4096 characters")
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in self.url_schemes or not (parsed.netloc or parsed.path):
            raise ValueError("URL scheme is outside this session's allowlist")
        if self.target == "ios":
            if "id" in params:
                raise ValueError("iOS deep links are dispatched by the Simulator to the registered app")
            self.simctl("openurl", url)
        else:
            intent = ["am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", url]
            if "id" in params:
                intent.extend(("-p", self._app_id(params)))
            if b"Status: ok" not in self.shell(*intent):
                raise RuntimeError("Android could not resolve the configured deep link")
        return {}

    def execute(self, command, params):
        if command not in self.capabilities():
            raise NotImplementedError(f"{command} is unavailable on this mobile session")
        if command == "text.insert":
            return self._text(params)
        if command == "text.replace":
            return self._text(params, force_replace=True)
        if command == "text.clear":
            return self._text_clear()
        if command == "pointer.double_tap":
            return self._click({
                "x": params["x"], "y": params["y"], "count": 2,
                "interval_ms": params.get("interval_ms", 80), "hold_ms": params.get("hold_ms", 0),
            })
        if command == "pointer.long_press":
            return self._click({"x": params["x"], "y": params["y"], "count": 1,
                                "hold_ms": params.get("duration_ms", 800)})
        if command == "pointer.pinch":
            if self.target == "android" and self.touch:
                cx, cy = (params["x"] + params["end_x"]) // 2, (params["y"] + params["end_y"]) // 2
                tracks = [
                    [{"x": params["x"], "y": params["y"]}, {"x": cx, "y": cy}],
                    [{"x": params["end_x"], "y": params["end_y"]}, {"x": cx, "y": cy}],
                ]
                self.touch.multi(tracks, duration_ms=params.get("duration_ms", 400))
                return {"fingers": 2}
            return self._ios_pinch(params)
        if command == "pointer.gesture":
            if self.target == "android" and self.touch:
                tracks = params["tracks"]
                duration = max(100, sum(p["duration_ms"] for p in tracks[0]))
                self.touch.multi(tracks, duration_ms=duration)
                return {"fingers": len(tracks)}
            raise NotImplementedError("pointer.gesture requires TouchInjector or Appium")
        if command == "device.rotate":
            if self.target == "android":
                return self._android_rotate(params)
            self._require_simulator_focus()
            self.legacy.gui.hotkey("command", params["direction"])
            return {"direction": params["direction"]}
        if command == "device.info":
            return self._android_device_info()
        if command == "device.configure":
            return self._android_configure(params)
        if command == "ui.windows":
            return {"windows": self._android_windows()}
        if command == "ui.target":
            self.target_scope = {k: params[k] for k in ("window_id", "owner_app", "scope") if k in params}
            if not self.target_scope:
                self.target_scope = {"scope": "active"}
            return {"target": dict(self.target_scope)}
        if command == "ui.active_window":
            wins = self._android_windows()
            active = next((w for w in reversed(wins) if w.get("active")), wins[-1] if wins else None)
            return {"window": active}
        if command == "ui.active_application":
            wins = self._android_windows()
            active = next((w for w in reversed(wins) if w.get("active")), wins[-1] if wins else None)
            return {
                "owner_app": active["owner_app"] if active else "",
                "window_id": active["id"] if active else None,
            }
        if command == "keyboard.visible":
            return self._android_keyboard_visible()
        if command == "keyboard.dismiss":
            return self._android_keyboard_dismiss()
        if command.startswith("clipboard."):
            return self._clipboard(command, params)
        if command == "app.deeplink":
            return self._open_url(params)
        if command in self.environment.capabilities():
            return self.environment.execute(command, params)
        if command.startswith("app."):
            identifier = self._app_id(params)
            if command == "app.metrics":
                from process_metrics import android_metrics, simulator_metrics
                if self.target == "android":
                    return android_metrics(self.shell, identifier)
                return simulator_metrics(self.simctl, identifier)
            if command == "app.install":
                return self._install(identifier, self._app_install_path(identifier))
            if self.target == "android":
                return self._android_app(command, identifier, params)
            return self._ios_app(command, identifier, params)
        if command == "tree.snapshot":
            return self._snapshot(params)
        handlers = {
            "pointer.click": self._click, "pointer.drag": self._drag, "pointer.swipe": self._swipe,
            "pointer.scroll": self._scroll, "keyboard.press": self._keys, "device.orientation": self._orientation,
        }
        return handlers[command](params)

    def close(self):
        self.environment.close()
        if self.target == "android":
            try:
                if self.touch:
                    self.touch.close()
            finally:
                try:
                    if self.previous_rotation is not None:
                        for name, value in zip(("accelerometer_rotation", "user_rotation"), self.previous_rotation):
                            if value == "null":
                                self.shell("settings", "delete", "system", name, timeout=3)
                            else:
                                self.shell("settings", "put", "system", name, value, timeout=3)
                finally:
                    if self.ime:
                        self.ime.close()
