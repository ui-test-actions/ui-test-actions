"""Pure Android accessibility tree/window parsers and target bounds/mask helpers."""

import re
import time
from xml.etree import ElementTree

from semantics import (
    _ANDROID_CLASS_ROLES,
    annotate_modal_occlusion,
    normalize_android_role,
    parse_numeric_value,
    supported_actions,
    unified_label,
)


_MAX_HIERARCHY_BYTES = 2 << 20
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
                "text": "" if secret else str(item.get("text") or ""),
                "content-desc": "" if secret else str(item.get("content_desc") or ""),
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
