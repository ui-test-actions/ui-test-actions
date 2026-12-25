"""Allowlisted automation commands for Android emulators and iOS simulators."""

import base64
import hashlib
import inspect
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import select
from shlex import quote
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid
from xml.etree import ElementTree

from contract import CommandError
from mobile import select_device
from mobile_environment import MobileEnvironment, is_android_emulator
from physical_devices import (
    android_wireless_connect,
    android_wireless_pair,
    android_reconnect,
    check_usbmuxd_available,
    classify_adb_error,
    discover_all_devices,
    discover_ios_devices,
    ios_physical_install,
    ios_physical_launch,
    ios_physical_screenshot,
    ios_physical_terminate,
    ios_physical_uninstall,
    ios_signing_readiness,
    probe_ios_physical_device,
)
from semantics import (
    _ANDROID_CLASS_ROLES,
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
_A11Y_DAEMON_PACKAGE = "dev.uitest.a11ydaemon"
_A11Y_DAEMON_RUNNER = "dev.uitest.a11ydaemon/.DaemonInstrumentation"
_EMULATOR_HW = frozenset({"ranchu", "goldfish", "cutf_cvm", "vbox86"})
_MAX_TEXT_BYTES = 16384
# A field tapped a moment ago starts input only when the app restarts it; until then the IME answers NO_FOCUS.
IME_FOCUS_WAIT_S = 2.0
# How long a targeted Android insert waits for the accessibility tree to show the committed text.
ANDROID_TYPED_READBACK_S = 3.0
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
_MASK_CHARS = frozenset("•●*∙◦▪")


def _normalize_target_bounds(bounds):
    """Validate and normalize a target bounds dict or 4-tuple into (x, y, width, height) ints."""
    if isinstance(bounds, dict):
        try:
            x = int(bounds["x"])
            y = int(bounds["y"])
            w = int(bounds["width"])
            h = int(bounds["height"])
        except (KeyError, TypeError, ValueError):
            return None
        return (x, y, w, h) if w > 0 and h > 0 else None
    if isinstance(bounds, (tuple, list)) and len(bounds) == 4:
        try:
            x, y, w, h = (int(v) for v in bounds)
        except (TypeError, ValueError):
            return None
        return (x, y, w, h) if w > 0 and h > 0 else None
    return None


def _bounds_match_target(node_bounds, target_bounds):
    """Return True if *node_bounds* and *target_bounds* refer to the same field (center containment)."""
    nb = _normalize_target_bounds(node_bounds)
    tb = _normalize_target_bounds(target_bounds)
    if nb is None or tb is None:
        return False
    nx, ny, nw, nh = nb
    tx, ty, tw, th = tb
    tcx, tcy = tx + tw / 2.0, ty + th / 2.0
    ncx, ncy = nx + nw / 2.0, ny + nh / 2.0
    return (nx <= tcx <= nx + nw and ny <= tcy <= ny + nh) or (tx <= ncx <= tx + tw and ty <= ncy <= ty + th)


def _is_masked_text(value: str) -> bool:
    """Return True when *value* looks like password mask bullets (including Android's last-char flash)."""
    if not value:
        return False
    if all(ch in _MASK_CHARS for ch in value):
        return True
    return len(value) >= 2 and all(ch in _MASK_CHARS for ch in value[:-1])


def _run(*args, stdin=None, timeout=20):
    try:
        return subprocess.run(
            args, input=stdin, check=True, capture_output=True, timeout=timeout,
        ).stdout
    except subprocess.TimeoutExpired as error:
        raise subprocess.TimeoutExpired(Path(args[0]).name, error.timeout) from None
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"{Path(args[0]).name} returned exit code {error.returncode}") from None


_DEFAULT_RUN = _run
_SIMCTL_CACHE = {}
_SIMCTL_CACHE_LOCK = threading.Lock()


def _simctl_argv():
    """Return direct cached simctl binary path on macOS to skip `xcrun` shim overhead.

    Keyed by `DEVELOPER_DIR` so Xcode switches invalidate automatically. Falls back to
    `("xcrun", "simctl")` whenever `_run` is mocked, non-macOS, disabled via
    `UI_TEST_SIMCTL_DIRECT=0`, or `xcrun --find simctl` fails.
    """
    if _run is not _DEFAULT_RUN or sys.platform != "darwin":
        return ("xcrun", "simctl")
    if os.environ.get("UI_TEST_SIMCTL_DIRECT", "1").strip().lower() in ("0", "false", "no", "off"):
        return ("xcrun", "simctl")
    key = os.environ.get("DEVELOPER_DIR", "")
    with _SIMCTL_CACHE_LOCK:
        cached = _SIMCTL_CACHE.get(key)
        if cached is not None:
            return cached
    resolved = ("xcrun", "simctl")
    try:
        proc = subprocess.run(
            ["xcrun", "--find", "simctl"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        candidate = (proc.stdout or "").strip()
        if proc.returncode == 0 and candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            resolved = (candidate,)
    except (OSError, subprocess.SubprocessError):
        pass
    with _SIMCTL_CACHE_LOCK:
        _SIMCTL_CACHE[key] = resolved
    return resolved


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
    visited = 0
    stack = [(child, None) for child in reversed(list(root))]
    while stack:
        node, parent = stack.pop()
        if node.tag != "node":
            continue
        visited += 1
        if visited > 4000:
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
        identifier = str(visited)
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
                parent = identifier
                if props.get("focused"):
                    focused_id = identifier
        if not secret:
            stack.extend((child, parent) for child in reversed(list(node)))
    annotate_modal_occlusion(result, windows)
    out = {"nodes": result}
    if windows is not None:
        out["windows"] = windows
    if focused_id is not None:
        out["focused_element_id"] = focused_id
    return out


def parse_daemon_tree(payload, *, window_filter=None, include_hidden=True):
    """Convert DaemonInstrumentation JSON into canonical semantics nodes, windows, and timing metrics."""
    t_norm0 = time.monotonic()
    raw_windows = payload.get("windows") or []
    raw_nodes = payload.get("nodes") or []
    windows = []
    for w in raw_windows:
        if not isinstance(w, dict):
            continue
        windows.append({
            "id": str(w.get("id") or ""),
            "title": str(w.get("title") or "")[:256],
            "owner_app": str(w.get("owner_app") or "")[:256],
            "type": str(w.get("type") or "application"),
            "bounds": w.get("bounds"),
            "z_order": int(w.get("z_order") or 0),
            "active": bool(w.get("active")),
            "focused": bool(w.get("focused")),
            "modal": bool(w.get("modal")),
            "dismissible": bool(w.get("dismissible")),
        })
    windows.sort(key=lambda w: w["z_order"])
    result = []
    focused_id = None
    parent_remap = {}
    for item in raw_nodes:
        if not isinstance(item, dict):
            continue
        class_name = str(item.get("class") or "")
        kind = class_name.rsplit(".", 1)[-1]
        secret = bool(item.get("password"))
        b = item.get("bounds")
        bounds = None
        if isinstance(b, dict):
            bw, bh = int(b.get("width", 0)), int(b.get("height", 0))
            if bw > 0 and bh > 0:
                bounds = {"x": int(b.get("x", 0)), "y": int(b.get("y", 0)), "width": bw, "height": bh}
        raw_id = str(item.get("id") or str(len(result) + 1))
        raw_parent = item.get("parent_id")
        resolved_parent = parent_remap.get(raw_parent, raw_parent)
        visible = bool(item.get("visible")) and bounds is not None
        if not include_hidden and not visible:
            parent_remap[raw_id] = resolved_parent
            continue
        pkg = str(item.get("package") or "")[:256]
        win_id = str(item.get("window_id") or "")
        if window_filter and pkg != window_filter and win_id != window_filter:
            parent_remap[raw_id] = resolved_parent
            continue

        short_kind = kind.rsplit("$", 1)[-1]
        role = _ANDROID_CLASS_ROLES.get(short_kind)
        if role is None:
            attrs = {
                "class": class_name,
                "package": pkg,
                "resource-id": str(item.get("resource_id") or ""),
                "checkable": "true" if item.get("checkable") else "false",
                "clickable": "true" if item.get("clickable") else "false",
                "scrollable": "true" if item.get("scrollable") else "false",
                "password": "true" if secret else "false",
            }
            role = normalize_android_role(class_name, attrs)
        if item.get("editable") and role == "view":
            role = "textbox"
        if item.get("range") and role == "view":
            role = "slider"
        name = "" if secret else str(item.get("content_desc") or "")[:1024]
        text = "" if secret else str(item.get("text") or "")[:4096]
        hint = "" if secret else str(item.get("hint") or "")[:512]
        res_id = str(item.get("resource_id") or "")[:512]
        identifier = raw_id

        props = {
            "resource_id": res_id,
            "class": class_name[:256],
            "package": pkg,
            "clickable": bool(item.get("clickable")),
            "long-clickable": bool(item.get("long_clickable")),
            "scrollable": bool(item.get("scrollable")),
            "enabled": bool(item.get("enabled", True)),
            "focusable": bool(item.get("focusable")),
            "focused": bool(item.get("focused")),
            "checkable": bool(item.get("checkable")),
            "checked": bool(item.get("checked")),
            "selected": bool(item.get("selected")),
            "password": secret,
        }
        if item.get("editable") or role == "textbox" or "EditText" in class_name:
            props["editable"] = True
        if role == "slider" or item.get("range"):
            props["adjustable"] = True
        if role in ("alert", "dialog"):
            props["modal"] = True
        if props["focused"]:
            focused_id = identifier

        label = "" if secret else unified_label(name, text, hint)
        entry = {
            "id": identifier,
            "parent_id": resolved_parent,
            "name": name,
            "label": label[:512],
            "text": text,
            "role": role,
            "native_role": class_name[:256] or kind or "view",
            "visible": visible,
            "bounds": bounds,
            "raw_bounds": bounds,
            "enabled": props["enabled"],
            "resource_id": res_id,
            "properties": props,
            "actions": supported_actions(role, props),
        }
        if res_id and not secret:
            entry["accessibility_id"] = res_id
        if pkg:
            entry["owner_app"] = pkg
        if win_id:
            entry["window_id"] = win_id
        if not secret:
            rng = item.get("range")
            if isinstance(rng, dict) and rng.get("current") is not None:
                entry["numeric_value"] = float(rng["current"])
                entry["value"] = str(rng["current"])
                if rng.get("min") is not None:
                    entry["min_value"] = float(rng["min"])
                if rng.get("max") is not None:
                    entry["max_value"] = float(rng["max"])
            else:
                num = parse_numeric_value(text)
                if num is not None and role in ("slider", "progress"):
                    entry["value"] = text
                    entry["numeric_value"] = num
                elif props.get("checkable"):
                    entry["value"] = "1" if props.get("checked") else "0"
            native = {k: v for k, v in (
                ("class", class_name), ("package", pkg), ("resource-id", res_id),
                ("content-desc", name), ("hint", hint),
            ) if v}
            if native:
                entry["native"] = native
        result.append(entry)

    annotate_modal_occlusion(result, windows)
    norm_ms = round((time.monotonic() - t_norm0) * 1000, 2)
    out = {
        "nodes": result,
        "windows": windows,
        "event_seq": payload.get("event_seq"),
        "performance": {
            "engine": "a11y_daemon",
            "extract_ms": float(payload.get("extract_ms", 0)),
            "serialize_ms": float(payload.get("serialize_ms", 0)),
            "daemon_total_ms": float(payload.get("total_ms", 0)),
            "normalize_ms": norm_ms,
            "cache_hit": bool(payload.get("cache_hit", False)),
            "event_seq": payload.get("event_seq"),
        },
    }
    if focused_id is not None:
        out["focused_element_id"] = focused_id
    return out


def _android_artifact_cache_dir():
    """Return a private per-user directory for caching compiled Android helper APKs/DEXs and keystore."""
    override = os.environ.get("UI_TEST_APK_CACHE_DIR", "").strip()
    if override:
        base = Path(override)
    else:
        uid = str(os.getuid()) if hasattr(os, "getuid") else "user"
        base = Path(tempfile.gettempdir()) / f"uita-android-cache-{uid}"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(base, 0o700)
        return base
    except OSError:
        return None


def _atomic_copy_to_cache(src: Path, dst: Path) -> None:
    try:
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _cached_debug_keystore(build_dir: Path) -> Path:
    """Reuse a cached debug RSA keystore across sessions instead of regenerating a 2048-bit keypair every run."""
    cache_dir = _android_artifact_cache_dir()
    if cache_dir is not None:
        ks = cache_dir / "uita-debug.jks"
        if ks.is_file() and ks.stat().st_size > 100:
            return ks
        tmp = cache_dir / f"uita-debug.{os.getpid()}.{secrets.token_hex(4)}.jks"
        try:
            _run(
                "keytool", "-genkeypair", "-noprompt", "-keystore", str(tmp), "-storepass", "android",
                "-keypass", "android", "-alias", "uitest", "-keyalg", "RSA", "-keysize", "2048",
                "-validity", "365", "-dname", "CN=Temporary UI Test Session Helper", timeout=40,
            )
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, ks)
            return ks
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    key = build_dir / "debug.jks"
    _run(
        "keytool", "-genkeypair", "-noprompt", "-keystore", str(key), "-storepass", "android",
        "-keypass", "android", "-alias", "uitest", "-keyalg", "RSA", "-keysize", "2048",
        "-validity", "2", "-dname", "CN=Temporary UI Test Session Helper", timeout=40,
    )
    return key


def _android_artifact_fingerprint(kind: str, source_root: Path, tools: Path, jar: Path, keystore: Path | None = None) -> str:
    h = hashlib.sha256()
    h.update(f"{kind}|tools={tools.name}|jar={jar.parent.name}\n".encode("utf-8"))
    if source_root.is_file():
        files = [source_root]
    else:
        files = sorted(p for p in source_root.rglob("*") if p.is_file())
    for p in files:
        rel = p.name if source_root.is_file() else p.relative_to(source_root).as_posix()
        h.update(f"F:{rel}\n".encode("utf-8"))
        h.update(p.read_bytes())
    if keystore is not None and keystore.is_file():
        h.update(b"KS:")
        h.update(keystore.read_bytes())
    return h.hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _device_installed_apk_sha256(driver, package: str) -> str | None:
    """Return the SHA-256 hex digest of an installed package's base APK on-device, or None."""
    try:
        pm_out = driver.shell("pm", "path", package, timeout=5).decode("utf-8", errors="replace")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    apk_path = None
    for line in pm_out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            apk_path = line.removeprefix("package:").strip()
            break
    if not apk_path or not apk_path.startswith("/"):
        return None
    try:
        digest_out = driver.shell("sha256sum", apk_path, timeout=5).decode("utf-8", errors="replace").strip()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    token = digest_out.split()[0] if digest_out else ""
    return token.lower() if len(token) == 64 and all(c in "0123456789abcdef" for c in token.lower()) else None


class AndroidAccessibilityDaemon:
    """Persistent unrooted on-device Accessibility daemon over ADB-forwarded abstract Unix socket."""

    # Pre-flight `ping` threshold before a mutating input command on an idle cached TCP socket (#161).
    IDLE_PING_S = 5.0

    def __init__(self, driver):
        self.driver = driver
        self.installed = False
        self.socket_name = f"uitest-a11y-{uuid.uuid4().hex[:10]}"
        self.token = secrets.token_hex(16)
        self.local_port = None
        self.proc = None
        self._sock = None
        self._rfile = None
        self._wfile = None
        self._io_lock = threading.Lock()
        self._restarting = False
        self._last_ok_at = None

    def _get_io_lock(self):
        lock = self.__dict__.get("_io_lock")
        if lock is None:
            lock = threading.Lock()
            self._io_lock = lock
        return lock

    @staticmethod
    def _allocate_port():
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def build_apk(output_apk: Path):
        tools, jar = _android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME build-tools/platforms unavailable for AndroidAccessibilityDaemon")
        source = Path(__file__).resolve().parent / "mobile_a11y"
        if not (source / "DaemonInstrumentation.java").is_file():
            raise RuntimeError("mobile_a11y/DaemonInstrumentation.java source missing")
        with tempfile.TemporaryDirectory(prefix="uitest-a11y-") as directory:
            build = Path(directory)
            key = _cached_debug_keystore(build)
            cache_dir = _android_artifact_cache_dir()
            cache_apk = None
            if cache_dir is not None:
                fp = _android_artifact_fingerprint("a11y", source, tools, jar, key)
                cache_apk = cache_dir / f"a11y-{fp[:16]}.apk"
                if cache_apk.is_file() and cache_apk.stat().st_size > 1000:
                    shutil.copy2(cache_apk, output_apk)
                    return
            classes = build / "classes"
            dex = build / "dex"
            classes.mkdir()
            dex.mkdir()
            _run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                 "-d", str(classes), str(source / "DaemonInstrumentation.java"), timeout=45)
            bytecode = sorted(str(f) for f in classes.rglob("*.class"))
            _run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                 "--output", str(dex), *bytecode, timeout=45)
            _run(str(tools / "aapt"), "package", "-f", "-M", str(source / "AndroidManifest.xml"),
                 "-I", str(jar), "-F", str(output_apk), timeout=30)
            res = subprocess.run(
                [str(tools / "aapt"), "add", str(output_apk), "classes.dex"],
                cwd=dex, capture_output=True, timeout=20, check=False,
            )
            if res.returncode:
                raise RuntimeError("Could not package classes.dex into accessibility daemon APK")
            zipalign = tools / "zipalign"
            if zipalign.is_file():
                aligned = build / "aligned.apk"
                _run(str(zipalign), "-f", "4", str(output_apk), str(aligned), timeout=20)
                shutil.move(str(aligned), str(output_apk))
            _run(str(tools / "apksigner"), "sign", "--ks", str(key), "--ks-pass", "pass:android", str(output_apk),
                 timeout=30)
            if cache_apk is not None:
                _atomic_copy_to_cache(output_apk, cache_apk)

    def start(self):
        with tempfile.TemporaryDirectory(prefix="uitest-a11y-apk-") as td:
            apk = Path(td) / "a11y-daemon.apk"
            self.build_apk(apk)
            local_sha = _file_sha256(apk)
            remote_sha = _device_installed_apk_sha256(self.driver, _A11Y_DAEMON_PACKAGE)
            if remote_sha == local_sha:
                self.installed = False
            else:
                inst = subprocess.run(
                    [*self.driver.legacy.adb, "install", "-r", "-t", str(apk)],
                    capture_output=True, text=True, timeout=60, check=False,
                )
                if inst.returncode != 0:
                    detail = ((inst.stderr or "") + " " + (inst.stdout or "")).strip()[:300]
                    raise RuntimeError(f"adb install a11y-daemon failed (rc={inst.returncode}): {detail}")
                self.installed = True
        try:
            self.driver.shell("dumpsys", "deviceidle", "whitelist", f"+{_A11Y_DAEMON_PACKAGE}", timeout=5)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        self.local_port = self._allocate_port()
        self.driver.adb("forward", f"tcp:{self.local_port}", f"localabstract:{self.socket_name}", timeout=10)
        cmd = [
            *self.driver.legacy.adb, "shell", "am", "instrument", "-w",
            "-e", "socket", self.socket_name,
            "-e", "token", self.token,
            _A11Y_DAEMON_RUNNER,
        ]
        # Redirect stdout/stderr to DEVNULL (except a small startup stderr buffer file) so an
        # undrained 64 KiB OS pipe buffer can never deadlock am instrument over long sessions.
        stderr_file = tempfile.TemporaryFile(mode="w+b")
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file)
        deadline = time.monotonic() + 15.0
        last_err = None
        try:
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    err_out = ""
                    try:
                        stderr_file.seek(0)
                        err_out = (stderr_file.read(512) or b"").decode("utf-8", errors="replace")[:300]
                    except OSError:
                        pass
                    raise RuntimeError(f"Accessibility daemon exited early (rc={self.proc.returncode}): {err_out}")
                try:
                    reply = self._send("ping", timeout=2.5)
                    if reply.get("ok"):
                        # Warm up the UiAutomation / WindowManager binder over the forwarded
                        # socket before reporting ready so the first mutating action does not
                        # pay cold-boot binder/surface initialization latency (#161).
                        try:
                            self._send("windows", timeout=5.0)
                        except (OSError, RuntimeError, ValueError):
                            pass
                        return reply
                except (OSError, RuntimeError, ValueError) as exc:
                    last_err = exc
                    self._disconnect()
                    time.sleep(0.15)
            raise RuntimeError(f"Accessibility daemon did not respond in time: {last_err}")
        finally:
            try:
                stderr_file.close()
            except OSError:
                pass

    def _connect(self, timeout=5.0):
        if self._sock is not None:
            return
        sock = socket.create_connection(("127.0.0.1", self.local_port), timeout=timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        self._rfile = sock.makefile("rb")
        self._wfile = sock.makefile("wb")

    def _disconnect(self):
        for obj in (self._rfile, self._wfile, self._sock):
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self._rfile = self._wfile = self._sock = None

    def _is_socket_stale(self) -> bool:
        """Detect a peer-closed or errored cached TCP socket before writing a mutating command (#161)."""
        sock = self._sock
        if not isinstance(sock, socket.socket):
            return False
        try:
            if sock.fileno() < 0:
                return True
            if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                return True
            readable, _, errored = select.select([sock], [], [sock], 0.0)
            return bool(readable or errored)
        except (OSError, ValueError):
            return True

    def _ensure_adb_forward_locked(self) -> bool:
        driver = self.__dict__.get("driver")
        local_port = self.__dict__.get("local_port")
        socket_name = self.__dict__.get("socket_name")
        if driver is None or local_port is None or not socket_name:
            return False
        try:
            driver.adb("forward", f"tcp:{local_port}", f"localabstract:{socket_name}", timeout=10)
            return True
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False

    def _preflight_mutating_socket_locked(self) -> None:
        """Verify daemon & forwarded socket health BEFORE writing non-idempotent input (#161).

        Any failure here happens strictly BEFORE the input bytes leave Python, so raising a
        normal RuntimeError lets callers fall back cleanly to TouchInjector / adb shell input
        with zero risk of double-tap and without false `action_outcome_unknown` (HTTP 503).
        """
        proc = self.__dict__.get("proc")
        rc = proc.poll() if proc is not None else None
        if isinstance(rc, int):
            if not self._restart_dead_daemon_locked():
                raise RuntimeError(f"Accessibility daemon exited before input dispatch (rc={rc})")

        if self._is_socket_stale():
            self._disconnect()

        # On a real TCP socket that has been idle beyond IDLE_PING_S, send a sub-millisecond
        # `ping` probe first to catch silent `adb forward` / peer drops before sending input.
        sock = self._sock
        last_ok = self.__dict__.get("_last_ok_at")
        need_ping = (
            isinstance(sock, socket.socket)
            and last_ok is not None
            and (time.monotonic() - last_ok) >= self.IDLE_PING_S
        )
        if not need_ping:
            return

        try:
            sock.settimeout(2.0)
            self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
            self._wfile.flush()
            raw = self._rfile.readline(65536)
            if not raw:
                raise ConnectionResetError("Accessibility daemon closed idle connection")
            pong = json.loads(raw.decode("utf-8"))
            if not isinstance(pong, dict) or not pong.get("ok"):
                raise RuntimeError("Accessibility daemon pre-flight ping rejected")
            self._last_ok_at = time.monotonic()
            return
        except (OSError, ValueError, RuntimeError):
            self._disconnect()

        # Recover idle forward/socket before dispatching input.
        proc = self.__dict__.get("proc")
        rc = proc.poll() if proc is not None else None
        if isinstance(rc, int):
            if not self._restart_dead_daemon_locked():
                raise RuntimeError(f"Accessibility daemon exited before input dispatch (rc={rc})")
            return
        self._ensure_adb_forward_locked()
        try:
            self._connect(timeout=4.0)
            self._sock.settimeout(2.0)
            self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
            self._wfile.flush()
            raw = self._rfile.readline(65536)
            if not raw:
                raise RuntimeError("Accessibility daemon closed connection during pre-flight ping")
            pong = json.loads(raw.decode("utf-8"))
            if not isinstance(pong, dict) or not pong.get("ok"):
                raise RuntimeError("Accessibility daemon rejected pre-flight ping")
            self._last_ok_at = time.monotonic()
        except (OSError, ValueError, RuntimeError):
            self._disconnect()
            raise

    @staticmethod
    def _classify_transport_error(exc: BaseException) -> str:
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(exc, BrokenPipeError):
            return "broken_pipe"
        if isinstance(exc, ConnectionResetError):
            if "closed" in str(exc).lower():
                return "eof"
            return "connection_reset"
        if isinstance(exc, ValueError):
            return "invalid_reply"
        return "io_error"

    def _restart_dead_daemon_locked(self) -> bool:
        """Attempt one bounded restart when the instrumentation process died mid-session."""
        if self.__dict__.get("_restarting") or self.driver is None or getattr(self.driver, "legacy", None) is None:
            return False
        self._restarting = True
        try:
            self._disconnect()
            if self.local_port is not None:
                try:
                    self.driver.adb("forward", "--remove", f"tcp:{self.local_port}", timeout=5)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
                self.local_port = None
            self.socket_name = f"uitest-a11y-{uuid.uuid4().hex[:10]}"
            self.token = secrets.token_hex(16)
            self.local_port = self._allocate_port()
            self.driver.adb("forward", f"tcp:{self.local_port}", f"localabstract:{self.socket_name}", timeout=10)
            cmd = [
                *self.driver.legacy.adb, "shell", "am", "instrument", "-w",
                "-e", "socket", self.socket_name,
                "-e", "token", self.token,
                _A11Y_DAEMON_RUNNER,
            ]
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    return False
                try:
                    self._connect(timeout=1.5)
                    self._sock.settimeout(1.5)
                    self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
                    self._wfile.flush()
                    raw = self._rfile.readline(65536)
                    if raw:
                        data = json.loads(raw.decode("utf-8"))
                        if isinstance(data, dict) and data.get("ok"):
                            self._last_ok_at = time.monotonic()
                            return True
                except (OSError, ValueError, RuntimeError):
                    self._disconnect()
                    time.sleep(0.15)
            return False
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False
        finally:
            self._restarting = False

    def _send(self, command_line: str, timeout: float = 10.0) -> dict:
        op = command_line.partition(" ")[0]
        mutates_input = op in ("tap", "swipe", "path", "multi", "key")
        non_idempotent = mutates_input or op == "set_text"
        last_err = None
        with self._get_io_lock():
            if mutates_input:
                self._preflight_mutating_socket_locked()
            restarted = False
            for attempt in range(2):
                sent = False
                t_send = time.monotonic()
                try:
                    if self._is_socket_stale():
                        self._disconnect()
                    self._connect(timeout=min(timeout, 4.0))
                    self._sock.settimeout(timeout)
                    wire = f"{self.token} {command_line}\n".encode("utf-8")
                    t_send = time.monotonic()
                    sent = True
                    self._wfile.write(wire)
                    self._wfile.flush()
                    # 32 MiB cap prevents silent truncation on high-DPI QHD/tablet PNG screenshots.
                    raw = self._rfile.readline(32 * 1024 * 1024)
                    if not raw:
                        raise ConnectionResetError("Accessibility daemon closed connection")
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("Accessibility daemon returned non-object JSON")
                except (OSError, ValueError, RuntimeError) as exc:
                    last_err = exc
                    self._disconnect()
                    if mutates_input and sent:
                        reason = self._classify_transport_error(exc)
                        elapsed_ms = round((time.monotonic() - t_send) * 1000.0, 1)
                        proc = self.__dict__.get("proc")
                        raw_rc = proc.poll() if proc is not None else None
                        daemon_rc = raw_rc if isinstance(raw_rc, int) else None
                        daemon_alive = (True if raw_rc is None else (False if isinstance(raw_rc, int) else None)) if proc is not None else None
                        details = {
                            "operation": op,
                            "error_type": type(exc).__name__,
                            "reason": reason,
                            "timeout_s": round(float(timeout), 2),
                            "elapsed_ms": elapsed_ms,
                            "daemon_alive": daemon_alive,
                            "daemon_rc": daemon_rc,
                        }
                        print(
                            f"AndroidAccessibilityDaemon {op} outcome unknown: "
                            f"{type(exc).__name__} ({reason}) after {elapsed_ms}ms "
                            f"(timeout={details['timeout_s']}s, daemon_alive={daemon_alive}, rc={daemon_rc})",
                            file=sys.stderr,
                            flush=True,
                        )
                        raise CommandError(
                            "action_outcome_unknown",
                            f"Android input was sent but its outcome could not be confirmed "
                            f"({type(exc).__name__}: {reason} after {elapsed_ms:.0f}ms).",
                            503,
                            details=details,
                            retryable=False,
                        ) from None
                    if attempt == 0 and not (non_idempotent and sent):
                        proc = self.__dict__.get("proc")
                        raw_rc = proc.poll() if proc is not None else None
                        if proc is not None and not isinstance(raw_rc, int):
                            self._ensure_adb_forward_locked()
                            continue
                        if (
                            proc is not None
                            and isinstance(raw_rc, int)
                            and not non_idempotent
                            and op != "quit"
                            and not restarted
                            and self._restart_dead_daemon_locked()
                        ):
                            restarted = True
                            continue
                    raise
                self._last_ok_at = time.monotonic()
                # A well-formed {"ok": false, ...} reply came from a healthy daemon socket:
                # do NOT disconnect the socket or misclassify clean rejections as action_outcome_unknown.
                if not data.get("ok"):
                    raise RuntimeError(f"Daemon error: {data.get('error') or 'invalid'}")
                return data
        raise RuntimeError(str(last_err))

    def snapshot(self, *, force_refresh=False, include_hidden=True, wait_idle_ms=0, wait_quiet_ms=80, max_depth=48,
                 scope=None):
        parts = ["snapshot"]
        if force_refresh:
            parts.append("force=1")
        if not include_hidden:
            parts.append("hidden=0")
        if scope == "active":
            parts.append("scope=active")
        if wait_idle_ms > 0:
            parts.append(f"idle={int(wait_idle_ms)}")
            parts.append(f"quiet={int(wait_quiet_ms)}")
        if max_depth and max_depth < 48:
            parts.append(f"depth={int(max_depth)}")
        t0 = time.monotonic()
        payload = self._send(" ".join(parts), timeout=12.0)
        transport_ms = round((time.monotonic() - t0) * 1000, 2)
        payload["_host_roundtrip_ms"] = transport_ms
        return payload

    def windows(self):
        return self._send("windows", timeout=3.0)

    def status(self):
        return self._send("status", timeout=2.0)

    def invalidate(self):
        try:
            return self._send("invalidate", timeout=2.0)
        except (OSError, RuntimeError, ValueError):
            return None

    def tap(self, x, y, *, hold_ms=0, count=1, interval_ms=80):
        parts = ["tap", f"x={int(x)}", f"y={int(y)}"]
        if hold_ms:
            parts.append(f"hold={int(hold_ms)}")
        if count != 1:
            parts.append(f"count={int(count)}")
            parts.append(f"interval={int(interval_ms)}")
        # Exceed Android InputManagerService INJECTION_TIMEOUT_MILLIS (5s x 2 sync events = 10s)
        # so cold-boot software-rendered (Lavapipe) UI stalls do not trigger premature 503s (#161).
        return self._send(" ".join(parts), timeout=max(12.0, (hold_ms + count * interval_ms) / 1000.0 + 10.0))

    def swipe(self, x1, y1, x2, y2, *, duration_ms=250, steps=16, hold_ms=0, end_hold_ms=0):
        parts = [
            "swipe",
            f"x1={int(x1)}", f"y1={int(y1)}",
            f"x2={int(x2)}", f"y2={int(y2)}",
            f"duration={int(duration_ms)}", f"steps={int(steps)}",
        ]
        if hold_ms:
            parts.append(f"hold={int(hold_ms)}")
        if end_hold_ms:
            parts.append(f"end_hold={int(end_hold_ms)}")
        return self._send(" ".join(parts), timeout=max(12.0, (duration_ms + hold_ms + end_hold_ms) / 1000.0 + 10.0))

    def path(self, points, *, duration_ms=450, steps=24, hold_ms=0, end_hold_ms=0):
        coords = []
        for pt in points:
            if isinstance(pt, dict):
                coords.append(f"{int(pt['x'])},{int(pt['y'])}")
            else:
                coords.append(f"{int(pt[0])},{int(pt[1])}")
        if len(coords) < 2:
            raise ValueError("path requires at least 2 points")
        parts = [
            "path",
            f"points={';'.join(coords)}",
            f"duration_ms={int(duration_ms)}",
            f"steps={int(steps)}",
        ]
        if hold_ms:
            parts.append(f"hold_ms={int(hold_ms)}")
        if end_hold_ms:
            parts.append(f"end_hold_ms={int(end_hold_ms)}")
        return self._send(
            " ".join(parts),
            timeout=max(12.0, (int(duration_ms) + int(hold_ms) + int(end_hold_ms)) / 1000.0 + 10.0),
        )

    def multi(self, tracks, *, duration_ms=350, steps=20):
        if not tracks:
            raise ValueError("multi requires at least 1 track")
        encoded_tracks = []
        for track in tracks:
            pts = []
            for pt in track:
                if isinstance(pt, dict):
                    pts.append(f"{int(pt['x'])},{int(pt['y'])}")
                else:
                    pts.append(f"{int(pt[0])},{int(pt[1])}")
            if len(pts) < 2:
                raise ValueError("Each multi track requires at least 2 points")
            encoded_tracks.append(";".join(pts))
        parts = [
            "multi",
            f"tracks={'|'.join(encoded_tracks)}",
            f"duration_ms={int(duration_ms)}",
            f"steps={int(steps)}",
        ]
        return self._send(
            " ".join(parts),
            timeout=max(12.0, int(duration_ms) / 1000.0 + 10.0),
        )

    def key(self, key_name, *, meta=0, mods=None):
        normalized = str(key_name)
        if normalized and not normalized.startswith("KEYCODE_"):
            normalized = "KEYCODE_" + normalized.upper()
        parts = ["key", f"name={normalized}"]
        if meta:
            parts.append(f"meta={int(meta)}")
        if mods:
            parts.append("mods=" + ",".join(str(m) for m in mods))
        return self._send(" ".join(parts), timeout=max(10.0, (len(mods) if mods else 0) * 1.0 + 10.0))

    def set_text(
        self,
        text: str,
        *,
        replace: bool = True,
        target_rid: str | None = None,
        target_bounds=None,
        wait_ms: int = 0,
        verify: bool = False,
    ) -> dict:
        encoded = base64.b64encode(_utf8(text)).decode("ascii")
        parts = [f"set_text b64={encoded} replace={1 if replace else 0}"]
        if target_rid:
            rid_b64 = base64.b64encode(str(target_rid).encode("utf-8")).decode("ascii")
            parts.append(f"rid={rid_b64}")
        norm_bounds = _normalize_target_bounds(target_bounds)
        if norm_bounds is not None:
            bx, by, bw, bh = norm_bounds
            parts.append(f"bounds={bx},{by},{bw},{bh}")
        if wait_ms and int(wait_ms) > 0:
            parts.append(f"wait_ms={int(wait_ms)}")
        if verify:
            parts.append("verify=1")
        timeout = 5.0 + (max(0, int(wait_ms)) / 1000.0)
        return self._send(" ".join(parts), timeout=timeout)

    def screenshot(self, *, fmt: str = "png", quality: int = 75, max_edge: int = 0) -> bytes | None:
        resp = self._send(
            f"screenshot fmt={fmt} quality={int(quality)} max_edge={int(max_edge)}",
            timeout=8.0,
        )
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        raw_b64 = resp.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            return None
        try:
            return base64.b64decode(raw_b64, validate=True)
        except ValueError:
            return None

    def close(self):
        try:
            if self._sock is not None:
                self._send("quit", timeout=1.5)
        except (OSError, RuntimeError, ValueError):
            pass
        self._disconnect()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    pass
        if self.local_port is not None:
            try:
                self.driver.adb("forward", "--remove", f"tcp:{self.local_port}", timeout=5)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            self.local_port = None
        if self.installed:
            try:
                self.driver.adb("uninstall", _A11Y_DAEMON_PACKAGE, timeout=10)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            self.installed = False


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
        cache_dir = _android_artifact_cache_dir()
        cache_dex = None
        if cache_dir is not None:
            fp = _android_artifact_fingerprint("touch", source, tools, jar)
            cache_dex = cache_dir / f"touch-{fp[:16]}.dex"
            if cache_dex.is_file() and cache_dex.stat().st_size > 200:
                self.driver.adb("push", str(cache_dex), self.remote_path, timeout=20)
                self.installed = True
                return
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
            dex_file = dex / "classes.dex"
            if cache_dex is not None:
                _atomic_copy_to_cache(dex_file, cache_dex)
            self.driver.adb("push", str(dex_file), self.remote_path, timeout=20)
            self.installed = True

    def run(self, *args, timeout=20):
        cmd = f"CLASSPATH={quote(self.remote_path)} app_process / dev.uitest.touch.TouchInjector " + " ".join(
            quote(str(a)) for a in args
        )
        return self.driver.shell("sh", "-c", cmd, timeout=timeout)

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
        already_installed = bool(
            self.driver.shell("pm", "list", "packages", _IME_PACKAGE).splitlines().count(
                f"package:{_IME_PACKAGE}".encode()
            )
        )
        with tempfile.TemporaryDirectory(prefix="uitest-ime-") as directory:
            build = Path(directory)
            apk = build / "ime.apk"
            key = _cached_debug_keystore(build)
            cache_dir = _android_artifact_cache_dir()
            cache_apk = None
            built_from_cache = False
            if cache_dir is not None:
                fp = _android_artifact_fingerprint("ime", source, tools, jar, key)
                cache_apk = cache_dir / f"ime-{fp[:16]}.apk"
                if cache_apk.is_file() and cache_apk.stat().st_size > 1000:
                    shutil.copy2(cache_apk, apk)
                    built_from_cache = True
            if not built_from_cache:
                classes = build / "classes"
                dex = build / "dex"
                classes.mkdir()
                dex.mkdir()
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
                _run(str(tools / "apksigner"), "sign", "--ks", str(key), "--ks-pass", "pass:android", str(apk))
                if cache_apk is not None:
                    _atomic_copy_to_cache(apk, cache_apk)
            if already_installed:
                # Recover cleanly from a stale SessionIme left behind by a crashed session
                # by verifying APK SHA-256 or reinstalling cleanly.
                local_sha = _file_sha256(apk)
                remote_sha = _device_installed_apk_sha256(self.driver, _IME_PACKAGE)
                if remote_sha == local_sha:
                    self.installed = True
                    return
                try:
                    self.driver.adb("uninstall", _IME_PACKAGE, timeout=15)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
            self.driver.adb("install", "-r", str(apk), timeout=60)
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
        deadline = time.monotonic() + IME_FOCUS_WAIT_S
        while True:
            code, data = self._broadcast(operation, text)
            if code == 42:
                return base64.b64decode(data or "", validate=True).decode("utf-8")
            if code != 43 or time.monotonic() >= deadline:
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
        self._touch_init_attempted = False
        self._touch_fallback_allowed = bool(
            target == "android"
            and os.environ.get("UI_TEST_ANDROID_TOUCH", "1") != "0"
            and (os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"))
            and legacy
            and getattr(legacy, "adb", None)
        )
        self.a11y_daemon = None
        self.is_physical_ios = False
        self.previous_rotation = None
        self.target_scope = {"scope": "active"}
        self._windows_cache = (0.0, None)
        self._cached_screen_size = None
        if target == "android":
            if os.environ.get("UI_TEST_ANDROID_IME", "1") != "0":
                ime = AndroidIme(self)
                try:
                    allow_physical_ime = os.environ.get("UI_TEST_ANDROID_IME_PHYSICAL", "0") == "1"
                    if not allow_physical_ime and not is_android_emulator(self):
                        raise RuntimeError("The temporary test input method requires an Android emulator")
                    ime.install()
                except subprocess.TimeoutExpired:
                    print("Android Unicode and clipboard are unavailable: test input method setup timed out", flush=True)
                except (OSError, RuntimeError) as error:
                    print(f"Android Unicode and clipboard are unavailable: {error}", flush=True)
                else:
                    self.ime = ime
            if os.environ.get("UI_TEST_ANDROID_A11Y_DAEMON", "1") != "0" and legacy and getattr(legacy, "adb", None):
                if os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"):
                    daemon = AndroidAccessibilityDaemon(self)
                    try:
                        daemon.start()
                    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
                        print(f"Android Accessibility daemon unavailable (falling back to uiautomator dump): {err}", flush=True)
                        daemon.close()
                    else:
                        self.a11y_daemon = daemon
                        try:
                            legacy.daemon = daemon
                        except Exception:
                            pass
        else:
            requested = os.environ.get("UI_TEST_DEVICE", "")
            if checked_ios_device:
                self.device = checked_ios_device
            elif requested and os.environ.get("UI_TEST_IOS_PHYSICAL") == "1":
                self.device = requested
                self.is_physical_ios = True
            elif self.legacy is None and requested:
                try:
                    from uuid import UUID
                    self.device = str(UUID(requested)).upper()
                except ValueError:
                    self.device = requested
                    self.is_physical_ios = True
            else:
                booted = json.loads(_run(*_simctl_argv(), "list", "devices", "booted", "-j", timeout=40))
                available = [
                    item["udid"] for runtime, devices in booted["devices"].items()
                    if ".iOS-" in runtime for item in devices if item["state"] == "Booted"
                ]
                if requested and requested not in available:
                    # Check whether requested matches a connected physical iOS device
                    phys = [d for d in discover_ios_devices(include_simulators=False)
                            if d["id"].lower() == requested.lower() or str(d.get("coredevice_id") or "").lower() == requested.lower()]
                    if phys:
                        self.device = phys[0]["id"]
                        self.is_physical_ios = True
                    else:
                        self.device = select_device(requested, available, "booted iOS simulator")
                else:
                    self.device = select_device(requested, available, "booted iOS simulator")

    def _can_use_touch_fallback(self):
        if "_touch_fallback_allowed" in self.__dict__:
            return bool(self._touch_fallback_allowed)
        return bool(
            getattr(self, "target", None) == "android"
            and os.environ.get("UI_TEST_ANDROID_TOUCH", "1") != "0"
            and (os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT"))
            and getattr(self, "legacy", None)
            and getattr(self.legacy, "adb", None)
        )

    def _ensure_touch(self):
        touch = getattr(self, "touch", None)
        if touch is not None:
            return touch
        if getattr(self, "_touch_init_attempted", False):
            return None
        if not self._can_use_touch_fallback():
            return None
        self._touch_init_attempted = True
        candidate = AndroidTouch(self)
        try:
            candidate.install()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            self._touch_fallback_allowed = False
            return None
        self.touch = candidate
        return candidate

    def capabilities(self):
        commands = list(self.environment.capabilities())
        commands.extend(("device.list", "device.readiness"))
        if self.target == "android":
            commands.extend((
                "pointer.click", "pointer.double_tap", "pointer.long_press",
                "pointer.drag", "pointer.swipe", "pointer.scroll",
                "keyboard.press", "keyboard.visible", "keyboard.dismiss",
                "tree.snapshot", "device.orientation", "device.rotate",
                "device.info", "device.configure",
                "device.connect", "device.pair", "device.reconnect",
                "ui.windows", "ui.target", "ui.active_window", "ui.active_application",
                "alert.present", "alert.accept", "alert.deny", "alert.dismiss",
            ))
            if self.a11y_daemon is not None or self.touch is not None or self._can_use_touch_fallback():
                commands.extend(("pointer.pinch", "pointer.gesture"))
        if self.ime or (self.target == "ios" and not self.is_physical_ios):
            commands.extend(("clipboard.get", "clipboard.set"))
            if self.legacy is not None:
                commands.extend(("text.insert", "text.replace", "text.clear"))
        if self.target == "ios" and not self.is_physical_ios:
            commands.append("device.biometric")
        if self.target == "ios" and self.legacy is not None and not self.is_physical_ios:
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

    def native_settle_status(self):
        if self.a11y_daemon is not None:
            try:
                return self.a11y_daemon.status()
            except (OSError, RuntimeError, ValueError):
                return None
        return None

    def invalidate_a11y_cache(self):
        self._windows_cache = (0.0, None)
        if self.a11y_daemon is not None:
            self.a11y_daemon.invalidate()

    def adb(self, *args, timeout=20):
        return _run(*self.legacy.adb, *args, timeout=timeout)

    def shell(self, *args, timeout=20):
        # adb passes this command to a remote POSIX shell.
        cmd = " ".join(quote(item) for item in args)
        if (
            _run is _DEFAULT_RUN
            and type(self).adb is MobileDriver.adb
            and "adb" not in self.__dict__
            and getattr(self, "legacy", None) is not None
            and isinstance(getattr(self.legacy, "adb", None), (list, tuple))
            and len(self.legacy.adb) >= 3
            and self.legacy.adb[0] == "adb"
        ):
            try:
                import adb_wire
                rc, stdout, _ = adb_wire.shell_v2(self.legacy.adb[-1], cmd, timeout=timeout)
            except TimeoutError:
                raise subprocess.TimeoutExpired("adb", timeout) from None
            except Exception:
                pass
            else:
                if rc != 0:
                    raise RuntimeError(f"adb returned exit code {rc}")
                return stdout
        return self.adb("shell", cmd, timeout=timeout)

    def simctl(self, command, *args, stdin=None, timeout=20):
        return _run(*_simctl_argv(), command, self.device, *args, stdin=stdin, timeout=timeout)

    def _ios_simulator_biometric(self, params):
        """Control macOS iOS Simulator Face ID / Touch ID via notifyutil (simulator-only, #89)."""
        if self.target != "ios" or self.is_physical_ios:
            raise CommandError(
                "unsupported_command",
                "Simulated biometric control is simulator-only and unavailable on physical Secure Enclave devices.",
                422,
            )
        raw_action = str(params["action"]).strip().lower()
        biometry = str(params.get("biometry") or "face").strip().lower()
        if raw_action not in ("enroll", "unenroll", "match", "reject", "non_match"):
            raise CommandError("invalid_arguments", f"Unsupported biometric action: {raw_action!r}.")
        if biometry not in ("face", "touch"):
            raise CommandError("invalid_arguments", f"Unsupported biometry type: {biometry!r}.")
        sensor = "pearl" if biometry == "face" else "fingerTouch"
        if raw_action in ("enroll", "unenroll"):
            state = "1" if raw_action == "enroll" else "0"
            note = "com.apple.BiometricKit.enrollmentChanged"
            self.simctl("spawn", "notifyutil", "-s", note, state, "-p", note, timeout=20)
        elif raw_action == "match":
            self.simctl("spawn", "notifyutil", "-p", f"com.apple.BiometricKit_Sim.{sensor}.match", timeout=20)
        else:
            self.simctl("spawn", "notifyutil", "-p", f"com.apple.BiometricKit_Sim.{sensor}.nomatch", timeout=20)
        return {
            "ok": True,
            "action": "reject" if raw_action in ("reject", "non_match") else raw_action,
            "biometry": biometry,
            "simulator_only": True,
        }

    def _require_simulator_focus(self):
        from AppKit import NSRunningApplication, NSWorkspace

        bundle = ""
        try:
            import Quartz
            opts = (
                getattr(Quartz, "kCGWindowListOptionOnScreenOnly", 1)
                | getattr(Quartz, "kCGWindowListExcludeDesktopElements", 16)
            )
            for w in Quartz.CGWindowListCopyWindowInfo(opts, getattr(Quartz, "kCGNullWindowID", 0)) or ():
                if w.get("kCGWindowLayer", -1) != 0:
                    continue
                b = w.get("kCGWindowBounds") or {}
                if float(b.get("Width", 0) or 0) <= 1 or float(b.get("Height", 0) or 0) <= 1:
                    continue
                pid = w.get("kCGWindowOwnerPID")
                if isinstance(pid, int) and pid > 0:
                    ra = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                    if ra is not None and ra.bundleIdentifier():
                        bundle = str(ra.bundleIdentifier()).lower()
                    break
        except Exception:
            bundle = ""
        if not bundle:
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            bundle = str(app.bundleIdentifier()).lower() if app and app.bundleIdentifier() else ""
        if bundle != "com.apple.iphonesimulator":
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

    @property
    def accepts_text_target(self):
        return self.target == "android" and (
            self.ime is not None or getattr(self, "a11y_daemon", None) is not None
        )

    @property
    def accepts_text_target_bounds(self):
        return self.accepts_text_target

    def _android_field_values(self):
        """Text of the editable, unmasked nodes on screen keyed by resource id, or None when unreadable."""
        try:
            self.invalidate_a11y_cache()
            tree = self._snapshot({"force_refresh": True})
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return None
        values = {}
        for node in tree.get("nodes", []):
            props = node.get("properties") or {}
            if node.get("resource_id") and props.get("editable") and not props.get("password"):
                values[node["resource_id"]] = str(node.get("text") or "")
        return values

    def _android_field_value_by_bounds(self, target_bounds, *, target_rid=None):
        """Read back the editable, unmasked node matching *target_bounds* (and optional *target_rid*) as (found, value)."""
        tb = _normalize_target_bounds(target_bounds)
        if tb is None:
            return False, None
        try:
            self.invalidate_a11y_cache()
            tree = self._snapshot({"force_refresh": True})
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return False, None
        tx, ty, tw, th = tb
        tcx, tcy = tx + tw / 2.0, ty + th / 2.0
        best = None
        for node in tree.get("nodes", []):
            props = node.get("properties") or {}
            if not props.get("editable"):
                continue
            if target_rid and node.get("resource_id") != target_rid:
                continue
            nb = _normalize_target_bounds(node.get("bounds"))
            if nb is None or not _bounds_match_target(nb, tb):
                continue
            nx, ny, nw, nh = nb
            dist_sq = (nx + nw / 2.0 - tcx) ** 2 + (ny + nh / 2.0 - tcy) ** 2
            score = (dist_sq, nw * nh)
            if best is None or score < best[0]:
                best = (score, node)
        if best is None:
            return False, None
        matched = best[1]
        if (matched.get("properties") or {}).get("password"):
            return False, None
        return True, str(matched.get("text") or "")

    def _android_field_value_for_rid(self, target_rid, target_bounds=None):
        """Read back an editable non-password node for *target_rid*, disambiguating duplicates via *target_bounds* (#174)."""
        use_direct = (
            target_bounds is not None
            and "_android_field_values" not in self.__dict__
            and type(self)._android_field_values is MobileDriver._android_field_values
        )
        if not use_direct:
            values = self._android_field_values()
            if values is None or target_rid not in values:
                return False, None
            return True, values[target_rid]
        tb = _normalize_target_bounds(target_bounds)
        if tb is None:
            values = self._android_field_values()
            if values is None or target_rid not in values:
                return False, None
            return True, values[target_rid]
        try:
            self.invalidate_a11y_cache()
            tree = self._snapshot({"force_refresh": True})
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return False, None
        rid_nodes = [
            node for node in tree.get("nodes", [])
            if node.get("resource_id") == target_rid and (node.get("properties") or {}).get("editable")
        ]
        if not rid_nodes:
            return False, None
        if len(rid_nodes) == 1:
            matched = rid_nodes[0]
            if (matched.get("properties") or {}).get("password"):
                return False, None
            return True, str(matched.get("text") or "")
        tx, ty, tw, th = tb
        tcx, tcy = tx + tw / 2.0, ty + th / 2.0
        best = None
        for node in rid_nodes:
            nb = _normalize_target_bounds(node.get("bounds"))
            if nb is None or not _bounds_match_target(nb, tb):
                continue
            nx, ny, nw, nh = nb
            dist_sq = (nx + nw / 2.0 - tcx) ** 2 + (ny + nh / 2.0 - tcy) ** 2
            score = (dist_sq, nw * nh)
            if best is None or score < best[0]:
                best = (score, node)
        if best is None:
            return False, None
        matched = best[1]
        if (matched.get("properties") or {}).get("password"):
            return False, None
        return True, str(matched.get("text") or "")

    def _verify_android_text(self, target, before, text, replace, *, target_bounds=None, method="ime"):
        """Reads the targeted field back after the IME commit (#63, #174). The commit answers success even when
        the text reached no field, so the field decides. The text is never committed again, which could double it."""
        deadline = time.monotonic() + ANDROID_TYPED_READBACK_S
        found = False
        value = ""
        prior = (before or {}).get(target) if isinstance(before, dict) else before
        while True:
            found, cur = self._android_field_value_for_rid(target, target_bounds=target_bounds)
            if found:
                value = cur
                if _is_masked_text(value) and not _is_masked_text(text):
                    return "unverified"
                matches = value == text if replace else text in value and value != prior
                if matches:
                    return "verified"
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if not found:
            return "unverified"
        if _is_masked_text(value) and not _is_masked_text(text):
            return "unverified"
        reason = "unchanged" if prior is not None and value == prior else "different"
        message = (
            "The field did not change after the input method committed the text; it reached no field."
            if reason == "unchanged" else
            "The field does not hold the committed text. Pass verify_text: false for a field that reformats its input."
        )
        raise CommandError(
            "text_mismatch", message, 409,
            details={"requested": text[:256], "field_value": value[:256], "field": str(target)[:256],
                     "method": method, "reason": reason},
            retryable=False,
        )

    def _verify_android_bounds_text(self, target_bounds, before_value, text, replace, *, method="ime"):
        """Read back an Android editable field identified by bounds when resource_id is absent (#153)."""
        deadline = time.monotonic() + ANDROID_TYPED_READBACK_S
        found = False
        value = ""
        while True:
            found, cur = self._android_field_value_by_bounds(target_bounds)
            if found:
                value = cur
                if _is_masked_text(value) and not _is_masked_text(text):
                    return "unverified"
                matches = value == text if replace else (text in value and value != before_value)
                if matches:
                    return "verified"
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if not found:
            return "unverified"
        if _is_masked_text(value) and not _is_masked_text(text):
            return "unverified"
        reason = "unchanged" if before_value is not None and value == before_value else "different"
        message = (
            "The field did not change after committing the text; it reached no field."
            if reason == "unchanged" else
            "The field does not hold the committed text. Pass verify_text: false for a field that reformats its input."
        )
        tb = _normalize_target_bounds(target_bounds)
        field_desc = f"bounds:{tb[0]},{tb[1]},{tb[2]},{tb[3]}" if tb is not None else "bounds"
        raise CommandError(
            "text_mismatch", message, 409,
            details={"requested": text[:256], "field_value": value[:256], "field": field_desc,
                     "method": method, "reason": reason},
            retryable=False,
        )

    def _daemon_set_text_attempt(
        self,
        text,
        *,
        replace=True,
        target_rid=None,
        target_bounds=None,
        wait_ms=0,
        verify=False,
    ):
        """Attempt fast in-process Android ACTION_SET_TEXT via the warm Accessibility daemon.

        Returns `(applied, verified, masked)`. Any target mismatch, missing focus, or silent
        drop (`set_text_not_reflected`) returns `(False, False, False)` so callers fall back
        cleanly to `AndroidIme` (#153).
        """
        daemon = getattr(self, "a11y_daemon", None)
        if self.target != "android" or daemon is None:
            return False, False, False
        if os.environ.get("UI_TEST_ANDROID_DAEMON_TEXT", "1") == "0":
            return False, False, False
        kwargs = {"replace": replace}
        if target_rid:
            kwargs["target_rid"] = target_rid
        norm_bounds = _normalize_target_bounds(target_bounds)
        if norm_bounds is not None:
            kwargs["target_bounds"] = norm_bounds
        if wait_ms and int(wait_ms) > 0:
            kwargs["wait_ms"] = int(wait_ms)
        if verify:
            kwargs["verify"] = True
        try:
            res = daemon.set_text(text, **kwargs)
            if isinstance(res, dict) and res.get("ok") and res.get("applied"):
                return True, bool(res.get("verified")), bool(res.get("masked"))
            return False, False, False
        except (OSError, RuntimeError, ValueError):
            return False, False, False

    def _try_daemon_set_text(
        self,
        text,
        *,
        replace=True,
        target_rid=None,
        target_bounds=None,
        wait_ms=0,
        verify=False,
    ):
        """Fast in-process Android ACTION_SET_TEXT via the warm Accessibility daemon (~15 ms vs ~300 ms am broadcast)."""
        applied, _, _ = self._daemon_set_text_attempt(
            text,
            replace=replace,
            target_rid=target_rid,
            target_bounds=target_bounds,
            wait_ms=wait_ms,
            verify=verify,
        )
        return applied

    def _text(self, params, *, force_replace=False):
        entry = params["text"]
        replace = True if force_replace else bool(params.get("replace"))
        if self.target == "android":
            target_rid = params.get("_target_resource_id")
            target_bounds = _normalize_target_bounds(params.get("_target_bounds"))
            sensitive = bool(params.get("_sensitive"))
            has_target = bool(target_rid) or target_bounds is not None
            verify = has_target and not sensitive and params.get("verify_text", True) is not False
            wait_ms = 600 if has_target else 0
            daemon_text_env = os.environ.get("UI_TEST_ANDROID_DAEMON_TEXT", "1").strip().lower()
            # Password/sensitive fields cannot be read back for silent ACTION_SET_TEXT drops;
            # prefer AndroidIme's InputConnection when installed unless explicitly forced.
            if sensitive and self.ime is not None and daemon_text_env != "force":
                applied_via_daemon, daemon_verified, daemon_masked = False, False, False
            else:
                applied_via_daemon, daemon_verified, daemon_masked = self._daemon_set_text_attempt(
                    entry,
                    replace=replace,
                    target_rid=target_rid,
                    target_bounds=target_bounds,
                    wait_ms=wait_ms,
                    verify=verify,
                )
            before_rids = None
            before_bounds_val = None
            method = "a11y_daemon"
            if applied_via_daemon:
                if not verify:
                    return {}
                if daemon_verified:
                    self.invalidate_a11y_cache()
                    return {"text_verification": "verified"}
                if daemon_masked:
                    self.invalidate_a11y_cache()
                    return {"text_verification": "unverified"}
            else:
                if not self.ime:
                    raise CommandError(
                        "unsupported_command",
                        "Android text entry requires the accessibility daemon or temporary test IME.",
                        422,
                    )
                if verify:
                    if target_rid:
                        found_before, before_val = self._android_field_value_for_rid(
                            target_rid, target_bounds=target_bounds
                        )
                        before_rids = {target_rid: before_val} if found_before else None
                    elif target_bounds is not None:
                        _, before_bounds_val = self._android_field_value_by_bounds(target_bounds)
                self.ime.execute("text.replace" if replace else "text.insert", entry)
                method = "ime"
            if not verify:
                return {}
            try:
                if target_rid:
                    return {
                        "text_verification": self._verify_android_text(
                            target_rid, before_rids, entry, replace, target_bounds=target_bounds, method=method
                        )
                    }
                return {
                    "text_verification": self._verify_android_bounds_text(
                        target_bounds, before_bounds_val, entry, replace, method=method,
                    )
                }
            finally:
                # The read-back filled the accessibility cache, perhaps while the app was still recomposing (a send
                # button replacing a voice button). The next command starts from a fresh tree, as it did before.
                self.invalidate_a11y_cache()
        self._require_simulator_focus()
        self.simctl("pbcopy", stdin=_utf8(entry))
        if replace:
            self.legacy.gui.hotkey("command", "a")
        self.legacy.gui.hotkey("command", "v")
        return {}

    def _text_clear(self, params=None):
        params = params or {}
        if self.target == "android":
            target_rid = params.get("_target_resource_id")
            target_bounds = _normalize_target_bounds(params.get("_target_bounds"))
            has_target = bool(target_rid) or target_bounds is not None
            prefer_ime_sensitive = bool(params.get("_sensitive")) and self.ime is not None
            verify = has_target and not params.get("_sensitive") and params.get("verify_text", True) is not False
            if not prefer_ime_sensitive and self._try_daemon_set_text(
                "",
                replace=True,
                target_rid=target_rid,
                target_bounds=target_bounds,
                wait_ms=600 if has_target else 0,
                verify=verify,
            ):
                return {"cleared": True, "method": "a11y_daemon"}
            try:
                if self.ime:
                    self.ime.execute("text.clear")
                    return {"cleared": True}
                self.shell("input", "keycombination", "KEYCODE_CTRL_LEFT", "KEYCODE_A")
                self.shell("input", "keyevent", "KEYCODE_DEL")
                return {"cleared": True}
            finally:
                self.invalidate_a11y_cache()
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
        if self.a11y_daemon is not None:
            try:
                return self.a11y_daemon.tap(x, y, hold_ms=hold, count=count, interval_ms=interval)
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        if count > 1 or hold > 0:
            touch = self._ensure_touch()
            if touch:
                try:
                    touch.tap(x, y, count=count, interval_ms=interval, hold_ms=hold if hold else 40)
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
            self.shell("sh", "-c", " && ".join([tap] * count))
        return {}

    def _drag(self, params):
        if params.get("button", "left") != "left":
            raise ValueError("Android touch supports the primary button only")
        duration_ms = params.get("duration_ms", 450)
        steps = params.get("steps", max(12, min(60, duration_ms // 12)))
        hold_ms = params.get("hold_ms", 0)
        end_hold_ms = params.get("end_hold_ms", 0)
        if self.a11y_daemon is not None:
            try:
                if params.get("points"):
                    if callable(getattr(self.a11y_daemon, "path", None)):
                        pts = [(p["x"], p["y"]) for p in params["points"]]
                        return self.a11y_daemon.path(
                            pts, duration_ms=duration_ms, steps=steps,
                            hold_ms=hold_ms, end_hold_ms=end_hold_ms,
                        )
                else:
                    return self.a11y_daemon.swipe(
                        params["x"], params["y"], params["end_x"], params["end_y"],
                        duration_ms=duration_ms, steps=steps, hold_ms=hold_ms, end_hold_ms=end_hold_ms,
                    )
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        touch = self._ensure_touch()
        if touch:
            try:
                if params.get("points"):
                    pts = [(p["x"], p["y"]) for p in params["points"]]
                else:
                    pts = [(params["x"], params["y"]), (params["end_x"], params["end_y"])]
                touch.path(pts, duration_ms=duration_ms, steps=steps,
                           hold_ms=hold_ms, end_hold_ms=end_hold_ms)
                return {"method": "touch_injector"}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        points = tuple(str(params[key]) for key in ("x", "y", "end_x", "end_y"))
        self.shell("input", "draganddrop", *points, str(duration_ms))
        return {}

    def _swipe(self, params):
        duration_ms = params.get("duration_ms", 350)
        if self.a11y_daemon is not None:
            try:
                return self.a11y_daemon.swipe(
                    params["x"], params["y"], params["end_x"], params["end_y"],
                    duration_ms=duration_ms, steps=params.get("steps", 16),
                )
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        touch = self._ensure_touch()
        if touch:
            try:
                touch.path(
                    [(params["x"], params["y"]), (params["end_x"], params["end_y"])],
                    duration_ms=duration_ms, steps=params.get("steps", 24),
                )
                return {"method": "touch_injector"}
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        points = tuple(str(params[key]) for key in ("x", "y", "end_x", "end_y"))
        self.shell("input", "swipe", *points, str(duration_ms))
        return {}

    def _screen_dimensions(self):
        cached = getattr(self, "_cached_screen_size", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] > 0 and cached[1] > 0:
            return cached
        png = self.legacy.capture()
        width, height = struct.unpack_from(">II", png, 16)
        self._cached_screen_size = (int(width), int(height))
        return self._cached_screen_size

    def _scroll(self, params):
        width, height = self._screen_dimensions()
        x, y = params["x"], params["y"]
        end_x = min(width - 1, max(0, x - params.get("dx", 0) * 24))
        end_y = min(height - 1, max(0, y - params.get("dy", 0) * 24))
        if (x, y) == (end_x, end_y):
            raise ValueError("Scroll starts too close to the screen edge or has no distance")
        if self.a11y_daemon is not None:
            try:
                self.a11y_daemon.swipe(x, y, end_x, end_y, duration_ms=300, steps=16)
                return {"end_x": end_x, "end_y": end_y, "method": "daemon_inject"}
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        self.shell("input", "swipe", str(x), str(y), str(end_x), str(end_y), "330")
        return {"end_x": end_x, "end_y": end_y}

    def _keys(self, params):
        keys = tuple(_key(key) for key in params["keys"])
        if len(keys) > 1:
            modifiers = {"KEYCODE_CTRL_LEFT", "KEYCODE_ALT_LEFT", "KEYCODE_SHIFT_LEFT", "KEYCODE_META_LEFT"}
            if any(key not in modifiers for key in keys[:-1]) or len(keys) != len(set(keys)):
                raise ValueError("A keyboard chord requires distinct modifiers followed by one key")
        if self.a11y_daemon is not None:
            try:
                if len(keys) == 1:
                    return self.a11y_daemon.key(keys[0])
                return self.a11y_daemon.key(keys[-1], mods=keys[:-1])
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        self.shell("input", "keyevent" if len(keys) == 1 else "keycombination", *keys)
        return {}

    def _android_windows(self, *, use_cache=False):
        now = time.monotonic()
        if use_cache:
            cached_at, cached = self._windows_cache
            if cached is not None and now - cached_at < 2.0:
                return cached
        if self.a11y_daemon is not None and callable(getattr(self.a11y_daemon, "windows", None)):
            try:
                resp = self.a11y_daemon.windows()
                wins = resp.get("windows") if isinstance(resp, dict) else None
                if isinstance(wins, list) and wins:
                    self._windows_cache = (now, wins)
                    return wins
            except (OSError, RuntimeError, ValueError):
                pass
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

    def _android_press_keycode(self, keycode):
        """Inject an Android keyevent via the warm Accessibility daemon first, falling back to adb shell."""
        if getattr(self, "a11y_daemon", None) is not None:
            try:
                self.a11y_daemon.key(keycode)
                return "daemon_inject"
            except CommandError:
                raise
            except (OSError, RuntimeError, ValueError):
                pass
        self.shell("input", "keyevent", keycode)
        return "adb_shell"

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
        self._android_press_keycode("KEYCODE_BACK")
        time.sleep(0.2)
        after = self._android_keyboard_visible()
        return {"dismissed": not after["visible"], "was_visible": True, "method": "back_key"}

    def _snapshot(self, params=None, *, force_refresh=False):
        params = params or {}
        scope = params.get("scope") or self.target_scope.get("scope", "active")
        window_filter = params.get("window_id") or self.target_scope.get("window_id") or self.target_scope.get("owner_app")
        include_hidden = params.get("include_hidden", True)
        max_depth = params.get("max_depth", 48)
        force_refresh = bool(force_refresh or params.get("force_refresh", False))
        wait_idle_ms = int(params.get("wait_idle_ms", 0))

        # Fast path: persistent on-device Android Accessibility daemon (direct JSON over Unix/TCP socket)
        if self.target == "android" and self.a11y_daemon is not None:
            t_start = time.monotonic()
            try:
                daemon_scope = "active" if (scope == "active" and not window_filter) else None
                try:
                    raw = self.a11y_daemon.snapshot(
                        force_refresh=force_refresh,
                        include_hidden=include_hidden,
                        wait_idle_ms=wait_idle_ms,
                        max_depth=max_depth,
                        scope=daemon_scope,
                    )
                except TypeError:
                    raw = self.a11y_daemon.snapshot(
                        force_refresh=force_refresh,
                        include_hidden=include_hidden,
                        wait_idle_ms=wait_idle_ms,
                        max_depth=max_depth,
                    )
                effective_filter = None if scope == "all" else window_filter
                parsed = parse_daemon_tree(
                    raw,
                    window_filter=effective_filter,
                    include_hidden=include_hidden,
                )
                # If a previously targeted popup/dialog window disappeared, automatically clear stale
                # target_scope window_id and re-parse against the live windows so element.wait recovers.
                if (
                    effective_filter
                    and not parsed.get("nodes")
                    and params.get("window_id") is None
                    and self.target_scope.get("window_id") == effective_filter
                ):
                    live_ids = {w.get("id") for w in parsed.get("windows", [])}
                    live_owners = {w.get("owner_app") for w in parsed.get("windows", [])}
                    if effective_filter not in live_ids and effective_filter not in live_owners:
                        self.target_scope.pop("window_id", None)
                        parsed = parse_daemon_tree(
                            raw,
                            window_filter=self.target_scope.get("owner_app"),
                            include_hidden=include_hidden,
                        )
                total_ms = round((time.monotonic() - t_start) * 1000, 2)
                perf = parsed.get("performance") or {}
                perf["transport_ms"] = round(
                    max(0.0, float(raw.get("_host_roundtrip_ms", total_ms)) - float(perf.get("daemon_total_ms", 0))),
                    2,
                )
                perf["total_ms"] = total_ms
                parsed["performance"] = perf
                if parsed.get("nodes"):
                    return parsed
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
                print(f"Android Accessibility daemon snapshot failed, falling back to uiautomator dump: {err}", flush=True)

        # Fallback path: uiautomator dump XML
        t_start = time.monotonic()
        windows = self._android_windows(use_cache=True) if self.target == "android" else None
        last_error = None
        for attempt in range(2):
            path = f"/data/local/tmp/uitest-tree-{uuid.uuid4().hex}.xml"
            try:
                script = (
                    f"uiautomator dump {quote(path)} >/dev/null 2>&1 && cat {quote(path)}; "
                    f"s=$?; rm -f {quote(path)}; exit $s"
                )
                t_ext0 = time.monotonic()
                data = self.adb("exec-out", "sh", "-c", script, timeout=16)
                t_ext1 = time.monotonic()
                parsed = parse_android_tree(
                    data, windows=windows,
                    window_filter=None if scope == "all" else window_filter,
                    include_hidden=include_hidden,
                )
                t_done = time.monotonic()
                parsed["performance"] = {
                    "engine": "uiautomator_dump",
                    "extract_ms": round((t_ext1 - t_ext0) * 1000, 2),
                    "normalize_ms": round((t_done - t_ext1) * 1000, 2),
                    "total_ms": round((t_done - t_start) * 1000, 2),
                    "cache_hit": False,
                }
                return parsed
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                last_error = error
                if attempt == 0:
                    time.sleep(0.35)
        raise CommandError("driver_not_ready", str(last_error), 503, retryable=True, retry_after_ms=400) from None

    def _android_display_rotation(self):
        try:
            raw = self.shell("dumpsys", "input", timeout=4).decode("utf-8", errors="replace")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None
        viewport = re.search(r"Viewport INTERNAL:[^\n]*?\bdisplayId=0\b[^\n]*?\borientation=([0-3])\b", raw)
        if viewport:
            return _ROTATION_NAMES[viewport[1]]
        rotations = set(re.findall(r"^\s*SurfaceOrientation:\s*([0-3])\s*$", raw, re.M))
        return _ROTATION_NAMES[rotations.pop()] if len(rotations) == 1 else None

    def _android_current_rotation(self):
        observed = self._android_display_rotation()
        if observed is not None:
            return observed
        return self._android_configured_rotation()

    def _android_configured_rotation(self):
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
            actual = self._android_display_rotation()
            return {"orientation": actual or self._android_configured_rotation(), "verified": actual is not None}
        if orientation not in _ANDROID_ROTATIONS and orientation != "auto":
            raise ValueError("Android orientation requires a portrait or landscape direction, or auto")
        wait_ms = params.get("wait_settled_ms", 0)
        before = None
        if wait_ms > 0 and orientation != "auto" and self.legacy:
            # Remember the pre-rotation frame so the settle loop can tell a rotated frame from a stale one (#91).
            try:
                before_rotation = self._android_display_rotation()
                png = self.legacy.capture()
                before = (struct.unpack_from(">II", png, 16), before_rotation)
            except (OSError, RuntimeError, struct.error, subprocess.SubprocessError):
                before = None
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
        if wait_ms > 0 and orientation != "auto" and self.legacy:
            swap_expected = False
            if before and before[1] in _ANDROID_ROTATIONS:
                (bw, bh), before_rotation = before
                swap_expected = bw != bh and (
                    int(_ANDROID_ROTATIONS[before_rotation]) % 2 != int(_ANDROID_ROTATIONS[orientation]) % 2)
            deadline = time.monotonic() + wait_ms / 1000.0
            while time.monotonic() < deadline:
                try:
                    # Confirm the display rotation before capturing, so the frame cannot predate it (#91).
                    if self._android_display_rotation() == orientation:
                        png = self.legacy.capture()
                        w, h = struct.unpack_from(">II", png, 16)
                        if not swap_expected or (w, h) == (before[0][1], before[0][0]):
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
        props = {}
        try:
            keys = (
                "ro.product.model", "ro.build.version.release", "ro.build.version.sdk",
                "ro.product.cpu.abi", "ro.hardware", "ro.kernel.qemu", "ro.boot.qemu",
                "ro.boot.qemu.avd_name", "persist.sys.avd_name",
            )
            script = "; ".join(f'echo "{k}=$(getprop {k})"' for k in keys)
            raw = self.shell("sh", "-c", script, timeout=6).decode("utf-8", errors="replace")
            for line in raw.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    props[k.strip()] = v.strip()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass

        model = props.get("ro.product.model") or "Android Device"
        os_ver = props.get("ro.build.version.release", "")
        api_raw = props.get("ro.build.version.sdk", "")
        api_level = int(api_raw) if api_raw.isdigit() else None
        arch = props.get("ro.product.cpu.abi", "")
        serial = self.legacy.adb[-1] if self.legacy and getattr(self.legacy, "adb", None) else ""
        hw = props.get("ro.hardware", "").lower()
        is_emu = (
            serial.startswith("emulator-")
            or props.get("ro.kernel.qemu") == "1"
            or props.get("ro.boot.qemu") == "1"
            or hw in _EMULATOR_HW
            or "emulator" in hw
        )
        transport = getattr(self.legacy, "transport", None)
        if is_emu:
            transport = "emulator"
        elif transport not in ("usb", "wireless", "loopback"):
            transport = "wireless" if ":" in serial or "._adb-tls-" in serial else "usb"
        avd_name = props.get("ro.boot.qemu.avd_name") or props.get("persist.sys.avd_name") or ""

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

        orientation = self._android_current_rotation()
        if orientation in ("landscape", "reverse_landscape"):
            vp_w, vp_h = vp_h, vp_w
        scale = round(density / 160.0, 2) if density else 1.0
        dp_w = round(vp_w / scale) if scale else 0
        dp_h = round(vp_h / scale) if scale else 0
        width_class = "expanded" if dp_w >= 840 else ("medium" if dp_w >= 600 else "compact")
        height_class = "expanded" if dp_h >= 900 else ("medium" if dp_h >= 480 else "compact")
        layout_class = "tablet" if min(dp_w, dp_h) >= 600 else "phone"
        info = {
            "platform": "android",
            "model": model,
            "device_id": serial,
            "os_version": os_ver,
            "api_level": api_level,
            "form_factor_hardware": "emulator" if is_emu else "physical",
            "transport": transport,
            "resized_emulator": bool(is_emu and resized),
            "arch": arch,
            "physical_display": {"width": phys_w, "height": phys_h},
            "viewport": {"width": vp_w, "height": vp_h},
            "logical_dp": {"width": dp_w, "height": dp_h},
            "density_dpi": density,
            "scale": scale,
            "orientation": orientation,
            "window_size_class": {
                "width": width_class, "height": height_class, "layout_class": layout_class,
            },
            "driver": {
                "name": "android_adb",
                "version": "4.1",
                "a11y_engine": "a11y_daemon" if self.a11y_daemon is not None else "uiautomator_dump",
            },
            "capabilities": sorted(self.capabilities()),
        }
        if avd_name:
            info["avd_name"] = avd_name
        return info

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
        elif self.is_physical_ios:
            # Terminate any running instance on the physical iPhone before installing so iOS
            # `installd` does not stall waiting for the user to close the foreground app.
            try:
                term = ios_physical_terminate(self.device, identifier)
                if isinstance(term, dict) and term.get("previous_pid") is not None:
                    time.sleep(0.5)
            except Exception:
                pass
            ios_physical_install(self.device, artifact)
        else:
            self.simctl("install", artifact, timeout=45)
        return {"id": identifier}

    def _android_app_pid(self, identifier):
        """Lightweight PID lookup without running dumpsys meminfo/cpuinfo/exit-info."""
        try:
            out = self.shell("pidof", identifier, timeout=4).decode("utf-8", errors="replace").strip()
            for tok in out.split():
                if tok.isdigit():
                    return int(tok)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        try:
            ps_out = self.shell("ps", "-A", timeout=5).decode("utf-8", errors="replace")
            for line in ps_out.splitlines():
                cols = line.split()
                if len(cols) >= 9 and cols[-1] == identifier and cols[1].isdigit():
                    return int(cols[1])
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        return None

    def _android_app_status(self, identifier):
        pid = self._android_app_pid(identifier)
        running = pid is not None
        foreground = False
        if running:
            try:
                acts = self.shell("dumpsys", "activity", "activities", timeout=5).decode("utf-8", errors="replace")
                foreground = bool(re.search(
                    rf"(?:mResumedActivity|topResumedActivity).*{re.escape(identifier)}", acts
                ))
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        state = "not_running" if not running else ("foreground" if foreground else "background")
        return {"id": identifier, "running": running, "pid": pid,
                "foreground": foreground, "state": state}

    def _snapshot_force_refresh(self):
        """Invoke self._snapshot with force_refresh=True while tolerating 0/1-arg test stubs."""
        fn = self._snapshot
        try:
            sig = inspect.signature(fn)
        except (ValueError, TypeError):
            try:
                return fn(force_refresh=True)
            except TypeError:
                return fn()
        try:
            sig.bind(force_refresh=True)
        except TypeError:
            try:
                sig.bind({"force_refresh": True})
            except TypeError:
                return fn()
            return fn({"force_refresh": True})
        return fn(force_refresh=True)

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
                    tree = self._snapshot_force_refresh()
                    nodes = tree.get("nodes") if isinstance(tree, dict) else None
                    if nodes:
                        has_owner_metadata = any(
                            isinstance(node, dict) and bool(node.get("owner_app"))
                            for node in nodes
                        )
                        if has_owner_metadata and not any(
                            isinstance(node, dict) and node.get("owner_app") == identifier
                            for node in nodes
                        ):
                            last_reason = "wrong_app_tree"
                        else:
                            if stable_ms > 0:
                                time.sleep(min(stable_ms / 1000.0, 0.5))
                            return {"id": identifier, "ready": True, "pid": status["pid"],
                                    "nodes": len(nodes),
                                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                    else:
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
            self._android_press_keycode("KEYCODE_HOME")
            timeout_s = max(0.5, min(15.0, float(params.get("timeout_ms", 3000)) / 1000.0))
            deadline = time.monotonic() + timeout_s
            time.sleep(0.15)
            after = self._android_app_status(identifier)
            while after["foreground"] and time.monotonic() < deadline:
                time.sleep(0.15)
                after = self._android_app_status(identifier)
            bg_ok = not after["foreground"]
            return {
                "id": identifier,
                "pid": after.get("pid") or before.get("pid"),
                "state": after["state"],
                "backgrounded": bg_ok,
                "transition_pending": not bg_ok,
                "verified": bg_ok,
            }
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
                self._android_press_keycode("KEYCODE_HOME")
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
        _run(*_simctl_argv(), "launch", *args)

    def _ios_app(self, command, identifier, params=None):
        params = params or {}
        if self.is_physical_ios:
            if command == "app.reset":
                artifact = self._app_install_path(identifier)
                ios_physical_uninstall(self.device, identifier)
                return self._install(identifier, artifact)
            if command in {"app.launch", "app.restart", "app.foreground", "app.resume"}:
                if command == "app.restart":
                    ios_physical_terminate(self.device, identifier)
                ios_physical_launch(self.device, identifier)
                return {"id": identifier, "transport": "devicectl"}
            if command in {"app.terminate", "app.kill", "app.close"}:
                return ios_physical_terminate(self.device, identifier)
            if command == "app.uninstall":
                ios_physical_uninstall(self.device, identifier)
                return {"id": identifier}
            if command == "app.status":
                return {"id": identifier, "running": None, "state": "unknown_physical", "transport": "devicectl"}
            raise CommandError("unsupported_capability",
                               f"Command '{command}' requires XCTest/WDA runner on a physical iOS device.", 422)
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
            if self.is_physical_ios:
                if "id" not in params:
                    raise ValueError("Physical iOS deep links require the target app id via devicectl --payload-url")
                ios_physical_launch(self.device, self._app_id(params), payload_url=url)
                return {}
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
        if command == "device.list":
            plat = params.get("platform")
            plat_filter = None if plat in (None, "all") else plat
            return {"devices": discover_all_devices(platform_filter=plat_filter, probe=params.get("probe", True))}
        if command == "device.readiness":
            dev_id = params.get("device_id") or (self.device if self.target == "ios" else (self.legacy.adb[-1] if self.legacy else ""))
            if self.target == "ios":
                if self.is_physical_ios or (dev_id and not re.fullmatch(r"[0-9A-Fa-f-]{36}", dev_id)):
                    details = probe_ios_physical_device(dev_id)
                    details["usbmuxd_available"] = check_usbmuxd_available()
                    details["signing"] = ios_signing_readiness()
                    return details
                return {"platform": "ios", "device_id": dev_id, "form_factor_hardware": "simulator", "ready_for_build": True}
            info = self._android_device_info()
            return {
                "platform": "android", "device_id": info["device_id"],
                "form_factor_hardware": info["form_factor_hardware"],
                "transport": info["transport"], "ready_for_build": True,
                "a11y_engine": info["driver"]["a11y_engine"],
            }
        if command == "device.connect":
            return android_wireless_connect(params["address"])
        if command == "device.pair":
            return android_wireless_pair(params["address"], params["code"])
        if command == "device.reconnect":
            return android_reconnect(params.get("device_id") or (self.legacy.adb[-1] if self.legacy else None))
        read_only_cmd = command in (
            "tree.snapshot", "device.info", "ui.windows", "ui.active_window", "ui.active_application",
            "keyboard.visible", "clipboard.get", "app.status", "app.metrics",
        )
        if self.target == "android" and not read_only_cmd:
            self._windows_cache = (0.0, None)
        daemon_self_invalidating = (
            self.a11y_daemon is not None
            and command in (
                "pointer.click", "pointer.double_tap", "pointer.long_press",
                "pointer.drag", "pointer.swipe", "pointer.scroll",
                "pointer.pinch", "pointer.gesture",
                "keyboard.press", "text.insert", "text.replace", "text.clear",
            )
            and not (command in ("text.insert", "text.replace", "text.clear") and params.get("_sensitive") and self.ime is not None)
        )
        if self.target == "android" and not daemon_self_invalidating and not read_only_cmd:
            self.invalidate_a11y_cache()
        if command in ("device.rotate", "device.orientation", "device.configure"):
            self._cached_screen_size = None
        if command == "text.insert":
            return self._text(params)
        if command == "text.replace":
            return self._text(params, force_replace=True)
        if command == "text.clear":
            return self._text_clear(params)
        if command == "pointer.double_tap":
            return self._click({
                "x": params["x"], "y": params["y"], "count": 2,
                "interval_ms": params.get("interval_ms", 80), "hold_ms": params.get("hold_ms", 0),
            })
        if command == "pointer.long_press":
            return self._click({"x": params["x"], "y": params["y"], "count": 1,
                                "hold_ms": params.get("duration_ms", 800)})
        if command == "pointer.pinch":
            if self.target == "android":
                cx, cy = (params["x"] + params["end_x"]) // 2, (params["y"] + params["end_y"]) // 2
                tracks = [
                    [{"x": params["x"], "y": params["y"]}, {"x": cx, "y": cy}],
                    [{"x": params["end_x"], "y": params["end_y"]}, {"x": cx, "y": cy}],
                ]
                duration_ms = params.get("duration_ms", 400)
                if self.a11y_daemon is not None and callable(getattr(self.a11y_daemon, "multi", None)):
                    try:
                        self.a11y_daemon.multi(tracks, duration_ms=duration_ms)
                        return {"fingers": 2, "method": "daemon_inject"}
                    except CommandError:
                        raise
                    except (OSError, RuntimeError, ValueError):
                        pass
                touch = self._ensure_touch()
                if touch:
                    touch.multi(tracks, duration_ms=duration_ms)
                    return {"fingers": 2}
                raise NotImplementedError("pointer.pinch requires a11y_daemon or TouchInjector on Android")
            return self._ios_pinch(params)
        if command == "pointer.gesture":
            if self.target == "android":
                tracks = params["tracks"]
                duration = max(100, sum(p.get("duration_ms", 0) for p in tracks[0]))
                if self.a11y_daemon is not None and callable(getattr(self.a11y_daemon, "multi", None)):
                    try:
                        self.a11y_daemon.multi(tracks, duration_ms=duration)
                        return {"fingers": len(tracks), "method": "daemon_inject"}
                    except CommandError:
                        raise
                    except (OSError, RuntimeError, ValueError):
                        pass
                touch = self._ensure_touch()
                if touch:
                    touch.multi(tracks, duration_ms=duration)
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
        if command == "device.biometric":
            return self._ios_simulator_biometric(params)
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
            if getattr(self, "legacy", None) is not None and hasattr(self.legacy, "daemon"):
                self.legacy.daemon = None
            try:
                if self.a11y_daemon:
                    self.a11y_daemon.close()
            finally:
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
