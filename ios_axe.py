"""Optional, typed access to a runner-local AXe Simulator bridge."""

from collections import deque
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path
import platform
import re
import select
import shlex
import subprocess
from tempfile import TemporaryDirectory
import time

from contract import CommandError
from ios_sim_bridge import IosSimulatorSnapshotBridge
import mobile_driver as _mobile_driver
from mobile_driver import _run
from semantics import (
    annotate_modal_occlusion,
    normalize_ios_role,
    parse_checked_value,
    parse_numeric_value,
    supported_actions,
    unified_label,
)


MODIFIERS = {"ctrl": 224, "control": 224, "shift": 225, "alt": 226, "option": 226,
             "cmd": 227, "command": 227, "meta": 227}
HID_KEYS = {letter: 4 + i for i, letter in enumerate("abcdefghijklmnopqrstuvwxyz")}
HID_KEYS.update({digit: 30 + i for i, digit in enumerate("1234567890")})
HID_KEYS.update({
    "enter": 40, "return": 40, "escape": 41, "esc": 41, "backspace": 42, "tab": 43, "space": 44,
    "home": 74, "pageup": 75, "delete": 76, "end": 77, "pagedown": 78, "right": 79, "left": 80,
    "down": 81, "up": 82,
})

_SIMULATOR_ORIENTATION_MENUS = {
    "portrait": ("Portrait",),
    "landscape": ("Landscape Right", "Landscape Left"),
    "reverse_landscape": ("Landscape Left", "Landscape Right"),
    "reverse_portrait": ("Portrait Upside Down",),
}


# How long a native text.insert waits for the typed field to show the text before judging it (#56).
# axe serve took a command but gave no reply in time: the command may have run (#67).
_SENT_NO_REPLY = object()
TYPED_TEXT_READBACK_S = 5.0
# After the tap that focuses a field, keys sent before the keyboard is up can be lost; wait up to this long for it.
FOCUS_KEYBOARD_WAIT_S = 2.0
# text.clear read-back (#59): rounds of deletes, and the most deletes per round.
CLEAR_ROUNDS = 3
CLEAR_MAX_KEYS = 400
CLEAR_PROBE = "x"


def frame(node):
    geometry = node.get("frame")
    if not isinstance(geometry, dict):
        return None
    values = [geometry.get(key) for key in ("x", "y", "width", "height")]
    if not all(type(value) in (int, float) and isfinite(value) and abs(value) <= 32768 for value in values):
        return None
    x, y, width, height = map(round, values)
    return (x, y, width, height) if width > 0 and height > 0 else None


def _is_plain_ascii_single_line(text):
    return bool(text) and len(text) <= 256 and all(32 <= ord(ch) <= 126 for ch in text)


def _window_kind(role, subrole="", traits=(), owner_app="", *, is_remote_host=False):
    lower_role = str(role or "").lower()
    lower_sub = str(subrole or "").lower()
    trait_set = {str(t).lower() for t in (traits or ())}
    owner = str(owner_app or "").lower()
    if lower_role in ("alert", "axalert") or "alert" in trait_set:
        return "alert"
    if lower_role in ("popover", "axpopover") or "popover" in lower_sub:
        return "popover"
    if lower_role in ("sheet", "axsheet") or "sheet" in lower_sub:
        return "sheet"
    if lower_role in ("keyboard", "axkeyboard"):
        return "keyboard"
    if "springboard" in owner:
        return "alert" if is_remote_host else "system_ui"
    if any(tok in owner for tok in ("documents", "documentmanager", "fileprovider", "docbrowser",
                                    "mobileslideshow", "photos", "picker", "sharing", "shareui", "sharesheet")):
        return "sheet"
    if "camera" in owner or "quicklook" in owner or "safari" in owner or "passbook" in owner:
        return "system_ui"
    return "application"


def _field_classification(item):
    keys = ("role", "type", "subrole", "role_description", "traits")
    return " ".join(str(item.get(key) or "") for key in keys).lower()


def _secure_field(classification):
    return "secure" in classification or "password" in classification


def source_tree(roots, viewport, limit=2500, *, pid_map=None, include_hidden=True, window_filter=None):
    width, height = viewport or (0, 0)
    pid_map = pid_map or {}
    queue = deque((str(index), None, root, f"ios:win:{index}", None) for index, root in enumerate(roots))
    nodes = []
    windows = []
    focused_id = None
    for index, root in enumerate(roots):
        if not isinstance(root, dict):
            continue
        root_pid = root.get("pid")
        owner = pid_map.get(root_pid, "") or str(root.get("owner_app") or "")
        is_remote_root = bool(root.get("is_remote_host")) or bool(root.get("is_remote"))
        root_role = str(root.get("role") or root.get("type") or "")
        root_bounds = frame(root)
        wtype = _window_kind(root_role, root.get("subrole") or "", root.get("traits") or (),
                             owner, is_remote_host=is_remote_root)
        is_modal_root = wtype in ("alert", "popover", "sheet") or (is_remote_root and wtype == "system_ui")
        win_entry = {
            "id": f"ios:win:{index}",
            "title": "" if _secure_field(_field_classification(root)) else str(root.get("AXLabel") or root.get("title") or owner or f"Window {index}")[:256],
            "owner_app": owner,
            "pid": root_pid if isinstance(root_pid, int) else None,
            "type": wtype,
            "bounds": {"x": root_bounds[0], "y": root_bounds[1],
                       "width": root_bounds[2], "height": root_bounds[3]} if root_bounds else None,
            "z_order": index,
            "active": index == len(roots) - 1,
            "focused": bool(root.get("focused")) or index == len(roots) - 1,
            "modal": is_modal_root,
            "dismissible": is_modal_root,
        }
        if is_remote_root:
            win_entry["is_remote"] = True
        windows.append(win_entry)

    while queue and len(nodes) < limit:
        identifier, parent, item, window_id, inherited_owner = queue.popleft()
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get("role") or item.get("type") or "")
        subrole = str(item.get("subrole") or "")
        role_description = str(item.get("role_description") or "")
        traits = item.get("traits") if isinstance(item.get("traits"), list) else []
        trait_set = {str(t).lower() for t in traits}
        classification = _field_classification(item)
        secure = _secure_field(classification)

        raw_name = item.get("AXLabel") or item.get("title")
        raw_value = item.get("AXValue")
        name = raw_name[:512] if isinstance(raw_name, str) and not secure else ""
        if isinstance(raw_value, str) and not secure:
            text = raw_value[:2048]
            value_str = raw_value[:2048]
        elif type(raw_value) in (int, float, bool) and not secure:
            text = str(raw_value)
            value_str = str(raw_value)
        else:
            text = ""
            value_str = None

        role = normalize_ios_role(raw_role, subrole, role_description, traits, value_str, name)
        item_pid = item.get("pid")
        owner_app = pid_map.get(item_pid, "") or str(item.get("owner_app") or "") or (inherited_owner or "")
        if window_filter and window_id != window_filter and owner_app != window_filter:
            continue

        raw_bounds = frame(item)
        start_x = start_y = end_x = end_y = 0
        if raw_bounds and width > 0 and height > 0:
            x, y, w, h = raw_bounds
            start_x, start_y = max(0, x), max(0, y)
            end_x, end_y = min(width, x + w), min(height, y + h)
        elif raw_bounds:
            x, y, w, h = raw_bounds
            start_x, start_y, end_x, end_y = x, y, x + w, y + h

        explicit_hidden = item.get("hidden") is True
        visible = (not explicit_hidden) and end_x > start_x and end_y > start_y
        if not include_hidden and not visible:
            # Never prune children when an ancestor wrapper reports hidden or zero bounds;
            # reparent visible descendants to the nearest emitted ancestor.
            if not secure and isinstance(item.get("children"), list):
                queue.extend((f"{identifier}.{idx}", parent, child, window_id, owner_app)
                             for idx, child in enumerate(item["children"]))
            continue

        enabled = item.get("enabled") is not False and "notenabled" not in trait_set and "disabled" not in trait_set
        editable = (
            role == "textbox"
            or "textfield" in classification
            or "textview" in classification
            or "textarea" in trait_set
            or "searchfield" in trait_set
        )
        adjustable = role == "slider" or "adjustable" in trait_set
        checkable = role in ("switch", "checkbox", "radio") or "toggle" in trait_set
        checked = parse_checked_value(raw_value, name, traits) if checkable and not secure else None
        selected = True if "selected" in trait_set else (
            False if role in ("tab", "chip", "menuitem") else None
        )
        scrollable = role in ("scrollarea", "list") or "scrollable" in classification
        clickable = (
            role in ("button", "switch", "checkbox", "radio", "tab", "menuitem", "link", "chip")
            or "button" in trait_set
            or "link" in trait_set
        )
        focused = item.get("focused") if isinstance(item.get("focused"), bool) else None
        expanded = item.get("expanded") if isinstance(item.get("expanded"), bool) else None

        properties = {
            "password": secure,
            "editable": editable,
        }
        if checkable:
            properties["checkable"] = True
            if checked is not None:
                properties["checked"] = checked
        if selected is not None:
            properties["selected"] = selected
        if adjustable:
            properties["adjustable"] = True
        if scrollable:
            properties["scrollable"] = True
        if clickable:
            properties["clickable"] = True
        if focused is not None:
            properties["focused"] = focused
        if expanded is not None:
            properties["expanded"] = expanded
        if role in ("alert", "dialog", "popover", "sheet"):
            properties["modal"] = True

        custom_actions = item.get("custom_actions") if isinstance(item.get("custom_actions"), list) else []
        actions = supported_actions(role, properties, custom_actions)
        label = unified_label(name, text, str(item.get("placeholder") or "") if not secure else "")

        node = {
            "id": identifier,
            "parent_id": parent,
            "role": role,
            "native_role": raw_role,
            "name": name,
            "label": label[:512] if label and not secure else "",
            "text": text,
            "enabled": enabled,
            "visible": visible,
            "window_id": window_id,
            "properties": properties,
            "actions": actions,
        }
        if owner_app:
            node["owner_app"] = owner_app
        if value_str is not None and not secure:
            node["value"] = value_str
            num = parse_numeric_value(value_str)
            if num is not None:
                node["numeric_value"] = num
        if visible:
            node["bounds"] = {"x": start_x, "y": start_y, "width": end_x - start_x, "height": end_y - start_y}
        if raw_bounds:
            node["raw_bounds"] = {"x": raw_bounds[0], "y": raw_bounds[1],
                                  "width": raw_bounds[2], "height": raw_bounds[3]}
        resource = item.get("AXUniqueId")
        if isinstance(resource, str) and resource and not secure:
            node["resource_id"] = resource[:256]
            node["accessibility_id"] = resource[:256]
        if not secure:
            native = {}
            for k in ("role", "type", "subrole", "role_description", "traits", "help",
                      "placeholder", "pid", "is_remote", "custom_actions"):
                val = item.get(k)
                if val is not None and val != "" and val != []:
                    native[k] = val
            if native:
                node["native"] = native
        if focused is True:
            focused_id = identifier

        # Detect in-tree alerts, sheets, popovers, and keyboard overlays as windows too.
        if role in ("alert", "sheet", "popover", "keyboard") and parent is not None:
            child_bounds = node.get("bounds") or node.get("raw_bounds")
            windows.append({
                "id": f"ios:overlay:{identifier}",
                "title": (label or role)[:256],
                "owner_app": owner_app,
                "pid": item_pid if isinstance(item_pid, int) else None,
                "type": role,
                "bounds": child_bounds,
                "z_order": len(windows),
                "active": role in ("alert", "sheet", "popover"),
                "focused": role in ("alert", "sheet", "popover"),
                "modal": role in ("alert", "sheet", "popover"),
                "dismissible": role in ("alert", "sheet", "popover"),
                "presenting_window_id": window_id,
            })

        nodes.append(node)
        if not secure and isinstance(item.get("children"), list):
            queue.extend((f"{identifier}.{idx}", identifier, child, window_id, owner_app)
                         for idx, child in enumerate(item["children"]))

    _mark_presented_layers(nodes, (width, height))
    top_level_windows = [w for w in windows if str(w.get("id", "")).startswith("ios:win:")]
    if len(top_level_windows) > 1 and any(w.get("modal") for w in top_level_windows):
        annotate_modal_occlusion(nodes, top_level_windows)
    else:
        annotate_modal_occlusion(nodes)
    result = {"nodes": nodes, "truncated": bool(queue), "windows": windows}
    if focused_id is not None:
        result["focused_element_id"] = focused_id
    return result


def _mark_presented_layers(nodes, viewport):
    """UIKit adds a presented view controller (a page or form sheet, a popover, a modal) as a later full-screen
    sibling of the presenting view, directly under the window. AXe reports both as plain groups and keeps the
    presenting view's controls visible, so `element.click` by selector tapped through an open sheet onto
    whatever lay over the hidden control, and `alert.present` missed the sheet (iOS report D4, D5).
    Under each window node (a child of an application root), the last of two or more full-screen children is
    marked modal when it shows content; annotate_modal_occlusion then occludes the layers beneath it.
    Deeper full-screen overlays, such as a floating toolbar container, are not presentations."""
    width, height = viewport or (0, 0)
    if not width or not height or not nodes:
        return
    children = {}
    for node in nodes:
        children.setdefault(node.get("parent_id"), []).append(node)

    def full_screen(node):
        box = node.get("raw_bounds") or {}
        return (abs(box.get("x", 1e9)) <= 1 and abs(box.get("y", 1e9)) <= 1
                and box.get("width", 0) >= width - 1 and box.get("height", 0) >= height - 1)

    def shows_content(node):
        stack = list(children.get(node["id"], ()))
        while stack:
            item = stack.pop()
            if item.get("role") == "keyboard":
                return False
            if item.get("visible") and item.get("role") not in ("group", "application") and (
                    item.get("name") or (item.get("properties") or {}).get("clickable")):
                return True
            stack.extend(children.get(item["id"], ()))
        return False

    for root in children.get(None, ()):
        for window in children.get(root["id"], ()):
            layers = [child for child in children.get(window["id"], ()) if full_screen(child)]
            if len(layers) >= 2 and shows_content(layers[-1]):
                layers[-1].setdefault("properties", {})["modal"] = True


MASK_CHARACTERS = frozenset("•●∙*")


def _masked(value):
    """True for a secure field's value: mask characters only, or all but the last, which iOS shows for a moment
    after it is typed (Kira ui 46884532646: a Compose passphrase field read back as 19 bullets)."""
    head = value[:-1] if len(value) > 1 else value
    return bool(value) and all(ch in MASK_CHARACTERS for ch in head)


class AxeSimulator:
    # Element-scoped typing passes the target's resource id, so the read-back checks that field (#56).
    accepts_text_target = True

    def __init__(self, binary, mobile, *, xctest=None):
        path = Path(binary)
        if not path.is_absolute() or not path.is_file():
            raise ValueError("ios-axe-path must name a runner-local AXe executable by absolute path.")
        self.binary = str(path)
        self.mobile = mobile
        self.xctest = xctest
        self.viewport = None
        self.capture_size = None
        self.target_scope = {"scope": "active"}
        self._serve_proc = None
        self._serve_buf = bytearray()
        self._serve_failed = False
        self._serve_consecutive_timeouts = 0
        self._pid_cache = (0.0, {})
        self._device_meta_cache = None
        self._last_engine = "axe_oneshot"
        self._active_bundle_id = next(iter(sorted(mobile.app_ids)), "") if getattr(mobile, "app_ids", None) else ""
        self._use_serve = os.environ.get("UI_TEST_AXE_SERVE", "1") != "0"
        self._baseline_remote_pids = None
        self._last_remote_seen_at = 0.0
        self.sim_bridge = IosSimulatorSnapshotBridge(mobile.device)

    def capabilities(self):
        return set(self.mobile.capabilities()) | {
            "tree.snapshot", "pointer.click", "pointer.double_tap", "pointer.long_press",
            "pointer.drag", "pointer.swipe", "pointer.scroll", "pointer.pinch",
            "keyboard.press", "keyboard.dismiss", "keyboard.visible",
            "text.insert", "text.replace", "text.clear",
            "device.rotate", "device.orientation", "device.info", "device.configure",
            "ui.windows", "ui.target", "ui.active_window", "ui.active_application",
            "alert.present", "alert.accept", "alert.deny", "alert.dismiss",
            "app.status", "app.background", "app.foreground", "app.suspend", "app.resume",
            "app.terminate", "app.kill", "app.wait_ready",
        }

    @staticmethod
    def _readline_bounded(stream, timeout_s, buf=None):
        """Read one newline-terminated line using byte-level deadline reads.

        Unlike select() + buffered stream.readline(), this enforces timeout_s across
        partial replies and multi-chunk JSON lines so a stalled pipe can never hang.
        """
        if buf is None:
            buf = bytearray()
        nl = buf.find(b"\n")
        if nl != -1:
            line = bytes(buf[: nl + 1])
            del buf[: nl + 1]
            return line.decode("utf-8", errors="replace")
        if timeout_s is not None and hasattr(stream, "fileno"):
            try:
                fd = stream.fileno()
            except (OSError, ValueError, TypeError):
                fd = None
            if isinstance(fd, int) and fd >= 0:
                deadline = time.monotonic() + max(0.05, float(timeout_s))
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    try:
                        ready, _, _ = select.select([fd], [], [], remaining)
                    except (OSError, ValueError, TypeError):
                        break
                    if not ready:
                        return None
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        return None
                    if not chunk:
                        if buf:
                            line = bytes(buf)
                            buf.clear()
                            return line.decode("utf-8", errors="replace")
                        return ""
                    buf.extend(chunk)
                    nl = buf.find(b"\n")
                    if nl != -1:
                        line = bytes(buf[: nl + 1])
                        del buf[: nl + 1]
                        return line.decode("utf-8", errors="replace")
        raw = stream.readline()
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return raw

    def _start_serve(self, timeout=4.0):
        if self._serve_failed or self._serve_proc and self._serve_proc.poll() is None:
            return
        try:
            self._serve_buf = bytearray()
            proc = subprocess.Popen(
                [self.binary, "serve", "--udid", self.mobile.device],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            ready = ""
            try:
                ready = self._readline_bounded(proc.stdout, timeout, self._serve_buf)
                if ready and '"ready"' in ready:
                    self._serve_proc = proc
                    return
            except (OSError, subprocess.SubprocessError):
                ready = ""
            try:
                proc.terminate()
                proc.wait(timeout=0.4)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError):
                    pass
            finally:
                for pipe in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except (OSError, ValueError):
                            pass
            self._serve_failed = True
        except (OSError, subprocess.SubprocessError):
            self._serve_failed = True

    def _axe_serve(self, *args, timeout=6.0):
        self._start_serve(timeout=min(4.0, max(0.5, float(timeout))))
        if not self._serve_proc or self._serve_proc.poll() is not None:
            return None
        line = " ".join(shlex.quote(str(a)) for a in args) + "\n"
        try:
            stdin = self._serve_proc.stdin
            try:
                stdin.write(line.encode("utf-8"))
            except TypeError:
                stdin.write(line)
            stdin.flush()
            reply = self._readline_bounded(self._serve_proc.stdout, timeout, self._serve_buf)
            if not reply:
                self._serve_consecutive_timeouts += 1
                self._reset_serve()
                if self._serve_consecutive_timeouts >= 2:
                    self._serve_failed = True
                return _SENT_NO_REPLY
            self._serve_consecutive_timeouts = 0
            # AXe serve returns `axe.output.command-result` JSON envelopes:
            # {"schema": "...", "didError": false, "data": {"result": ...}}
            try:
                envelope = json.loads(reply)
            except ValueError:
                return reply.encode("utf-8")
            if isinstance(envelope, dict) and ("didError" in envelope or "schema" in envelope):
                if envelope.get("didError"):
                    return None
                data = envelope.get("data")
                if isinstance(data, dict) and "result" in data:
                    result = data["result"]
                    if isinstance(result, str):
                        return result.encode("utf-8")
                    return json.dumps(result).encode("utf-8")
                return b"{}"
            return reply.encode("utf-8")
        except (OSError, BrokenPipeError):
            self._reset_serve()
            return None

    def _reset_serve(self):
        proc = self._serve_proc
        self._serve_proc = None
        self._serve_buf = bytearray()
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                if proc.poll() is None:
                    proc.wait(timeout=0.35)
            except (OSError, subprocess.SubprocessError):
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except (OSError, subprocess.SubprocessError):
                    pass
            finally:
                if proc.stdout:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass

    def _axe_oneshot(self, *args, timeout=14, stdin=None):
        self._last_engine = "axe_oneshot"
        return _run(self.binary, *args, "--udid", self.mobile.device, stdin=stdin, timeout=max(0.5, float(timeout)))

    def axe(self, *args, timeout=None, stdin=None):
        default_timeout = 35 if (args and args[0] == "type") else 16
        total = max(1.0, float(default_timeout if timeout is None else timeout))
        deadline = time.monotonic() + total
        if self._use_serve and stdin is None and args and args[0] in ("describe-ui", "tap", "swipe", "drag", "touch", "key", "key-combo", "gesture", "button"):
            # Give axe serve enough room for heavy UIKit menus/keyboards while reserving time for a one-shot fallback.
            serve_timeout = min(max(1.0, total * 0.55), 10.0)
            served = self._axe_serve(*args, timeout=serve_timeout)
            if served is _SENT_NO_REPLY:
                if args[0] != "describe-ui":
                    # #67: the input was handed to axe serve and may have run. Sending it again one-shot could tap
                    # or type twice, so the command times out instead and the caller decides from the screen.
                    raise subprocess.TimeoutExpired([self.binary, *args], serve_timeout)
                served = None
            if served is not None:
                self._last_engine = "axe_serve"
                return served
        remaining = deadline - time.monotonic()
        if remaining <= 0.4:
            raise subprocess.TimeoutExpired([self.binary, *args], total)
        return self._axe_oneshot(*args, timeout=min(total, remaining), stdin=stdin)

    def _pid_map(self, *, force=False, timeout=4.0):
        now = time.monotonic()
        cached_at, mapping = self._pid_cache
        if not force and now - cached_at < 15.0 and mapping:
            return mapping
        result = {}
        try:
            out = self.mobile.simctl("spawn", "launchctl", "list", timeout=max(0.5, float(timeout))).decode("utf-8", errors="replace")
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[0].isdigit():
                    pid = int(parts[0])
                    label = parts[2]
                    m = re.match(r"UIKitApplication:([^[]+)", label)
                    if m:
                        result[pid] = m[1]
                    else:
                        m2 = re.match(r"application\.([A-Za-z0-9_.-]+?)\.\d+\.\d+$", label)
                        result[pid] = m2[1] if m2 else re.sub(r"\[.*$", "", label)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            if mapping:
                return mapping
        self._pid_cache = (now, result)
        return result

    def _remote_candidate_entries(self, *, force=True):
        """Return currently running iOS UI view-service / system-sheet (pid, bundle_id) pairs."""
        mapping = self._pid_map(force=force)
        ui_keywords = (
            "documentsapp", "documentmanager", "fileproviderui", "docbrowser",
            "documentbrowser", "uiviewservice", "viewservice", "uiservice", "picker",
            "mobileslideshow", "photos", "share", "sharing", "activity",
            "camera", "safariviewservice", "passbookuiservice", "quicklookui",
        )
        found = []
        seen = set()
        for pid, label in mapping.items():
            clean = re.sub(r"\[.*$", "", str(label or "")).strip()
            low = clean.lower()
            if not low or "." not in low:
                continue
            last_seg = low.rsplit(".", 1)[-1]
            # Skip headless system daemons (*d) that never own a UI hierarchy
            if last_seg.endswith("d") and "viewservice" not in low and "uiservice" not in low and "ui" not in last_seg:
                continue
            if any(k in low for k in ui_keywords):
                if clean not in seen:
                    seen.add(clean)
                    found.append((pid, clean))
        return found

    def _remote_candidate_bundles(self, *, force=True):
        """Return currently running iOS UI view-service / system-sheet bundle IDs from launchctl."""
        return [bid for _, bid in self._remote_candidate_entries(force=force)]

    def _parse_roots(self, source):
        if len(source) > 4_000_000:
            raise RuntimeError("The AXe observation exceeded the size limit.")
        decoded = json.loads(source)
        if isinstance(decoded, dict):
            # Unwrap envelope variants (e.g. {"elements": [...]} / {"roots": [...]} / {"hierarchy": [...]})
            for key in ("elements", "roots", "hierarchy", "nodes", "result"):
                val = decoded.get(key)
                if isinstance(val, list) and val and isinstance(val[0], dict):
                    return val
            if "frame" in decoded or "children" in decoded:
                return [decoded]
        if isinstance(decoded, list) and decoded and isinstance(decoded[0], dict):
            return decoded
        return None

    def observe(self, *, force_oneshot=False, timeout=10.0):
        t_budget = max(1.0, float(timeout))
        deadline = time.monotonic() + t_budget
        try:
            source = self._axe_oneshot("describe-ui", timeout=t_budget) if force_oneshot else self.axe("describe-ui", timeout=t_budget)
        except subprocess.TimeoutExpired as error:
            self._reset_serve()
            raise CommandError("driver_timeout", f"AXe describe-ui timed out after {t_budget:.1f}s: {error}", 504,
                               details={"failed_stage": "axe_describe_ui", "timeout_s": round(t_budget, 2)},
                               retryable=True, retry_after_ms=500) from None
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self._reset_serve()
            raise CommandError("driver_not_ready", f"AXe describe-ui unavailable: {error}", 503,
                               details={"failed_stage": "axe_describe_ui"},
                               retryable=True, retry_after_ms=500) from None
        roots = None
        try:
            roots = self._parse_roots(source)
        except ValueError:
            roots = None
        # If axe serve returned an unrecognized schema/empty payload, fall back cleanly to one-shot describe-ui!
        if roots is None and not force_oneshot and self._last_engine == "axe_serve":
            self._use_serve = False
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                raise CommandError("driver_timeout", "AXe describe-ui fallback exceeded deadline.", 504,
                                   details={"failed_stage": "axe_describe_ui"},
                                   retryable=True, retry_after_ms=500)
            try:
                source = self._axe_oneshot("describe-ui", timeout=rem)
                roots = self._parse_roots(source)
            except subprocess.TimeoutExpired as error:
                raise CommandError("driver_timeout", f"AXe describe-ui timed out: {error}", 504,
                                   details={"failed_stage": "axe_describe_ui"},
                                   retryable=True, retry_after_ms=500) from None
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                raise CommandError("driver_not_ready", f"AXe describe-ui unavailable: {error}", 503,
                                   details={"failed_stage": "axe_describe_ui"},
                                   retryable=True, retry_after_ms=500) from None
        if roots is None:
            raise CommandError("app_not_ready", "AXe did not return an active application hierarchy.", 503,
                               details={"failed_stage": "axe_parse_roots"},
                               retryable=True, retry_after_ms=300)
        return roots

    def _refresh_viewport(self, roots=None):
        try:
            roots = roots if roots is not None else self.observe()
            root_size = frame(roots[0])
            if root_size and root_size[2] > 0 and root_size[3] > 0:
                self.viewport = (root_size[2], root_size[3])
        except (CommandError, RuntimeError, OSError):
            pass
        return self.viewport

    def _simctl_screenshot_bytes(self, fmt, timeout):
        """Capture Simulator screenshot directly from `simctl io ... screenshot -` stdout,
        falling back cleanly to a temporary file if stdout streaming is unsupported or `_run` is mocked."""
        magic = b"\x89PNG\r\n\x1a\n" if fmt == "png" else b"\xff\xd8"
        simctl = _mobile_driver._simctl_argv() if _run is _mobile_driver._DEFAULT_RUN else ("xcrun", "simctl")
        if getattr(self, "_simctl_stdout_ok", None) is not False and _run is _mobile_driver._run:
            try:
                raw = _run(
                    *simctl, "io", self.mobile.device, "screenshot", f"--type={fmt}", "-",
                    timeout=timeout,
                )
                if isinstance(raw, (bytes, bytearray)) and raw.startswith(magic):
                    self._simctl_stdout_ok = True
                    return bytes(raw)
            except (RuntimeError, OSError):
                pass
            self._simctl_stdout_ok = False
        ext = "png" if fmt == "png" else "jpg"
        with TemporaryDirectory(prefix=f"ios-ui-{fmt}-") as directory:
            target = Path(directory) / f"screen.{ext}"
            _run(
                *simctl, "io", self.mobile.device, "screenshot", f"--type={fmt}", str(target),
                timeout=timeout,
            )
            if not target.is_file():
                raise RuntimeError(f"simctl screenshot did not produce a valid {fmt.upper()} frame.")
            raw = target.read_bytes()
            if not raw.startswith(magic):
                raise RuntimeError(f"simctl screenshot did not produce a valid {fmt.upper()} frame.")
            return raw

    def capture(self):
        from PIL import Image

        raw_timeout = os.environ.get("UI_TEST_IOS_CAPTURE_TIMEOUT")
        cap_timeout = 45
        if raw_timeout:
            try:
                cap_timeout = max(10, min(120, int(raw_timeout)))
            except ValueError:
                pass
        raw = None
        for attempt in range(2):
            try:
                raw = self._simctl_screenshot_bytes("png", cap_timeout)
                break
            except (subprocess.TimeoutExpired, RuntimeError, OSError):
                if attempt == 1:
                    raise
                time.sleep(1.0)
        with Image.open(BytesIO(raw)) as image:
            if image.size != self.capture_size or self.viewport is None:
                root_size = frame(self.observe()[0])
                if root_size is None or root_size[:2] != (0, 0):
                    raise RuntimeError("AXe did not report the geometry of the app viewport.")
                width, height = root_size[2:]
                if abs(image.width / width - image.height / height) > .04:
                    raise RuntimeError("The iOS screen and AXe viewport are out of alignment.")
                self.viewport = (width, height)
                self.capture_size = image.size
            if image.size == self.viewport:
                return raw
            scaled = image.resize(self.viewport, Image.Resampling.BILINEAR)
            output = BytesIO()
            scaled.save(output, "PNG", compress_level=1)
            return output.getvalue()

    # simctl screenshots run beside AXe input, at a reduced rate while a command runs.
    live_policy = {"exclusive": False, "min_interval": 0.15, "duty": 0.3, "busy_interval": 1.0}

    def live_capture(self, _max_edge):
        """Frame for live view: a JPEG from CoreSimulator, without the accessibility geometry check of capture()."""
        return self._simctl_screenshot_bytes("jpeg", 15)

    def current_orientation(self):
        vp = self._refresh_viewport()
        if not vp:
            return "unknown"
        return "landscape" if vp[0] > vp[1] else "portrait"

    def _rotate_simulator_menu(self, menu_names):
        if platform.system() != "Darwin":
            raise CommandError("platform_restriction", "iOS Simulator rotation requires macOS.", 422)
        _run("open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", self.mobile.device, timeout=15)
        tried = []
        for menu_name in menu_names:
            tried.append(menu_name)
            script = (
                'tell application "Simulator" to activate\n'
                'delay 0.15\n'
                'tell application "System Events"\n'
                '  tell application process "Simulator"\n'
                '    click menu item "' + menu_name + '" of menu 1 of menu item "Orientation" '
                'of menu 1 of menu bar item "Device" of menu bar 1\n'
                '  end tell\n'
                'end tell\n'
            )
            try:
                _run("osascript", "-e", script, timeout=12)
                return menu_name
            except (RuntimeError, subprocess.SubprocessError):
                continue
        # Fallback: Simulator menu Device -> Rotate Left / Rotate Right
        if any("Landscape" in m for m in menu_names):
            fallback_item = "Rotate Right"
        else:
            fallback_item = "Rotate Left"
        script = (
            'tell application "Simulator" to activate\n'
            'delay 0.15\n'
            'tell application "System Events"\n'
            '  tell application process "Simulator"\n'
            '    click menu item "' + fallback_item + '" of menu 1 of menu bar item "Device" of menu bar 1\n'
            '  end tell\n'
            'end tell\n'
        )
        _run("osascript", "-e", script, timeout=12)
        return fallback_item

    def _wait_orientation_settled(self, expected, wait_ms=4000):
        deadline = time.monotonic() + max(0.3, wait_ms / 1000.0)
        last = "unknown"
        while True:
            self.capture_size = None
            current = self.current_orientation()
            last = current
            if expected == "any" or current == expected:
                time.sleep(0.12)
                self._refresh_viewport()
                return current, True
            if time.monotonic() >= deadline:
                break
            time.sleep(0.06)
        return last, (last == expected)

    def rotate(self, direction, wait_settled_ms=4000):
        before = self.current_orientation()
        menu = "Rotate Left" if direction == "left" else "Rotate Right"
        if platform.system() == "Darwin":
            _run("open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", self.mobile.device, timeout=15)
            script = (
                'tell application "Simulator" to activate\n'
                'delay 0.15\n'
                'tell application "System Events"\n'
                '  tell application process "Simulator"\n'
                '    click menu item "' + menu + '" of menu 1 of menu bar item "Device" of menu bar 1\n'
                '  end tell\n'
                'end tell\n'
            )
            _run("osascript", "-e", script, timeout=12)
        expected = "landscape" if before == "portrait" else "portrait"
        after, verified = self._wait_orientation_settled(expected, wait_settled_ms)
        return {
            "direction": direction,
            "previous_orientation": before,
            "orientation": after,
            "viewport": list(self.viewport) if self.viewport else None,
            "verified": verified,
            "orientation_locked": not verified and after == before,
        }

    def set_orientation(self, orientation, wait_settled_ms=4000):
        if orientation == "current":
            return {"orientation": self.current_orientation(),
                    "viewport": list(self.viewport) if self.viewport else None, "verified": True}
        if orientation == "auto":
            return {"orientation": self.current_orientation(),
                    "viewport": list(self.viewport) if self.viewport else None, "verified": True}
        before = self.current_orientation()
        target_axis = "landscape" if "landscape" in orientation else "portrait"
        if before == target_axis and orientation in ("portrait", "landscape"):
            return {"orientation": before, "previous_orientation": before,
                    "viewport": list(self.viewport) if self.viewport else None, "verified": True}
        menus = _SIMULATOR_ORIENTATION_MENUS[orientation]
        self._rotate_simulator_menu(menus)
        after, verified = self._wait_orientation_settled(target_axis, wait_settled_ms)
        return {
            "orientation": after,
            "requested": orientation,
            "previous_orientation": before,
            "viewport": list(self.viewport) if self.viewport else None,
            "verified": verified,
            "orientation_locked": not verified and after == before,
        }

    def device_info(self):
        meta = self._device_meta_cache
        if meta is None:
            meta = {"model": "iOS Simulator", "os_version": "", "arch": platform.machine()}
            try:
                simctl = _mobile_driver._simctl_argv() if _run is _mobile_driver._DEFAULT_RUN else ("xcrun", "simctl")
                raw = json.loads(_run(*simctl, "list", "devices", "-j", timeout=20))
                for runtime, devices in raw.get("devices", {}).items():
                    for dev in devices:
                        if dev.get("udid") == self.mobile.device:
                            meta["model"] = dev.get("name", meta["model"])
                            ver = runtime.split(".iOS-")[-1].replace("-", ".") if ".iOS-" in runtime else ""
                            meta["os_version"] = ver
                            break
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                pass
            self._device_meta_cache = meta
        vp = self._refresh_viewport() or (0, 0)
        phys = self.capture_size or vp
        scale = round(phys[0] / vp[0], 2) if vp[0] else 1.0
        min_dim = min(vp) if vp[0] and vp[1] else 0
        is_ipad = "ipad" in meta["model"].lower() or min_dim >= 600
        width_class = "expanded" if vp[0] >= 840 else ("medium" if vp[0] >= 600 else "compact")
        height_class = "expanded" if vp[1] >= 900 else ("medium" if vp[1] >= 480 else "compact")
        return {
            "platform": "ios",
            "model": meta["model"],
            "device_id": self.mobile.device,
            "os_version": meta["os_version"],
            "api_level": None,
            "form_factor_hardware": "simulator",
            "arch": meta["arch"],
            "physical_display": {"width": phys[0], "height": phys[1]},
            "viewport": {"width": vp[0], "height": vp[1]},
            "density_dpi": round(160 * scale),
            "scale": scale,
            "orientation": ("landscape" if vp[0] > vp[1] else "portrait") if (vp[0] and vp[1]) else "unknown",
            "window_size_class": {
                "width": width_class,
                "height": height_class,
                "layout_class": "tablet" if is_ipad else "phone",
            },
            "driver": {"name": "ios_axe", "version": "2.1.1"},
            "capabilities": sorted(self.capabilities()),
        }

    def configure_device(self, params):
        applied = {}
        if "appearance" in params:
            self.mobile.simctl("ui", "appearance", params["appearance"])
            applied["appearance"] = params["appearance"]
        if "font_scale" in params:
            scale = params["font_scale"]
            category = (
                "extra-small" if scale < 0.85 else
                "small" if scale < 0.95 else
                "medium" if scale <= 1.05 else
                "large" if scale <= 1.15 else
                "extra-large" if scale <= 1.35 else
                "accessibility-extra-large"
            )
            self.mobile.simctl("ui", "content_size", category)
            applied["font_scale"] = scale
            applied["content_size"] = category
        if "orientation" in params:
            applied["orientation"] = self.set_orientation(params["orientation"])
        return applied

    def _editable_values(self, *, fresh=False):
        """Values of the editable, unmasked text nodes on screen keyed by identity, or None when unreadable.
        [fresh] reads with a one-shot `axe describe-ui` instead of the long-lived `axe serve` session."""
        try:
            tree = source_tree(self.observe(timeout=5.0 if not fresh else 10.0, force_oneshot=fresh), self.viewport,
                               pid_map=self._pid_map())
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return None
        values = {}
        for node in tree["nodes"]:
            props = node.get("properties") or {}
            if not props.get("editable") or props.get("password"):
                continue
            bounds = node.get("raw_bounds") or node.get("bounds") or {}
            key = node.get("resource_id") or "{}@{},{},{},{}".format(
                node.get("role"), *(round(float(bounds.get(k, 0))) for k in ("x", "y", "width", "height")))
            values[key] = str(node.get("value") or node.get("text") or "")
        return values

    def _await_keyboard(self, budget_s=None):
        """Best effort: waits until the software keyboard shows after a focusing tap, so the first keys are not
        lost while it animates in. With a hardware keyboard it never shows, and typing goes ahead after the wait."""
        budget_s = FOCUS_KEYBOARD_WAIT_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget_s
        while time.monotonic() < deadline:
            try:
                if self.keyboard_visible().get("visible"):
                    return True
            except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                pass
            time.sleep(0.2)
        return False

    def _verify_typed_text(self, before, text, budget_s=None, target=None):
        """Reads the typed field back (#56). AXe types through HID key events, and a late key-up on a loaded
        simulator makes iOS repeat the key while `axe type` still succeeds; keys sent before a field has focus
        reach nothing. The text is never retyped, which would hide either.

        With [target] (the resource id of the element the text was typed into) and that field readable after
        typing, that field decides: it must hold the text (and differ from [before] when that is known), or the
        command fails with `text_mismatch`, reason `unchanged` or `different`. [before] may be None when the
        tree could not be read before typing; the field is still checked afterwards.
        Without a readable target, any editable field that changed to include the text verifies it, a field
        that changed to something else fails, and "unverified" means no readable field changed."""
        if before is None and target is None:
            return "unverified"
        budget_s = TYPED_TEXT_READBACK_S if budget_s is None else budget_s
        deadline = time.monotonic() + budget_s
        after = None
        target_seen = False
        changed = {}
        while True:
            after = self._editable_values()
            if target is not None and after is not None and target in after:
                target_seen = True
                value, prior = after[target], (before or {}).get(target)
                if text in value and value != prior:
                    return "verified"
                if _masked(value) and not _masked(text):
                    # A secure field Compose does not mark as one: its value is bullets, which cannot show the text.
                    return "unverified"
            elif not target_seen and before is not None:
                changed = {key: value for key, value in (after or {}).items() if before.get(key) != value}
                if any(text in value for value in changed.values()):
                    return "verified"
            if time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        # Before reporting a mismatch, read once more with a one-shot describe-ui. In the v4.5.2 verify run
        # 46878971038 the screen showed the typed URL while every read for over 6 s still gave the placeholder.
        # A mismatch must hold on a fresh read too; the fresh value is reported with it.
        fresh = self._editable_values(fresh=True) if target is not None else None
        if fresh is not None and target in fresh:
            value, prior = fresh[target], (before or {}).get(target)
            if text in value and value != prior:
                return "verified"
        if fresh is not None and target in fresh and _masked(fresh[target]) and not _masked(text):
            # A secure field Compose does not mark as one shows bullets, which cannot show the text (#61). The fresh
            # read must apply the same rule as the reads above (v4.5.5 reported a correctly typed passphrase as a
            # mismatch when only the fresh read could see the field).
            return "unverified"
        if fresh is not None and target in fresh:
            # The fresh read found the field without the text. It decides even when every earlier read failed:
            # those failures used to fall through to "unverified" (#75: an unfocused tap left the placeholder).
            value, prior = fresh[target], (before or {}).get(target)
            field, reason = target, "unchanged" if prior is not None and value == prior else "different"
        elif target_seen and after is not None and target in after:
            value, prior = after[target], (before or {}).get(target)
            field, reason = target, "unchanged" if prior is not None and value == prior else "different"
        elif changed and not target_seen:
            (field, value), reason = next(iter(changed.items())), "different"
        else:
            return "unverified"
        message = (
            "The field did not change after typing; the text did not arrive, perhaps because the tap did not focus it."
            if reason == "unchanged" else
            "The field does not hold the typed text; iOS may have repeated or dropped a key. "
            "Pass verify_text: false for a field that reformats its input."
        )
        raise CommandError(
            "text_mismatch",
            message,
            409,
            details={"requested": text[:256], "field_value": value[:256], "field": str(field)[:256],
                     "method": "native", "reason": reason,
                     **({"fresh_field_value": fresh[target][:256]} if fresh and target in fresh else {})},
            retryable=False,
        )

    def _field_state(self, target, *, fresh=False):
        """(value, placeholder) of the editable, unmasked field tagged [target], or None when it cannot be read.
        [fresh] reads with a one-shot `axe describe-ui` instead of the long-lived `axe serve` session."""
        try:
            tree = source_tree(self.observe(timeout=10.0 if fresh else 5.0, force_oneshot=fresh), self.viewport,
                               pid_map=self._pid_map())
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return None
        for node in tree["nodes"]:
            props = node.get("properties") or {}
            if node.get("resource_id") != target or not props.get("editable") or props.get("password"):
                continue
            placeholder = str((node.get("native") or {}).get("placeholder") or "")
            return str(node.get("value") or node.get("text") or ""), placeholder
        return None

    def _delete_keys(self, count):
        """[count] backspaces then [count] forward deletes, so the field empties wherever the focusing tap put the
        caret. One `axe key-sequence` call; single key presses if this AXe build has no key-sequence."""
        codes = [str(HID_KEYS["backspace"])] * count + [str(HID_KEYS["delete"])] * count
        try:
            self.axe("key-sequence", "--keycodes", ",".join(codes), timeout=5 + 0.15 * len(codes))
        except (RuntimeError, subprocess.SubprocessError):
            for code in codes:
                self.axe("key", code)

    def _finish_clear(self, target):
        """Makes text.clear true to its name (#59). Compose text fields on iOS ignore Cmd+A, so Cmd+A then
        Backspace deleted one character and the command still answered `cleared: true` (Kira ui 46813955260:
        "Plan the organize test" became "Plan the organize tes", and the next typing was appended to it).

        The field is read back. While it holds text, as many deletes as it has characters are sent, in bounded
        rounds. AXe reports an empty UITextField's placeholder as its value, so a value that deletes no longer
        change is probed: one typed character that leaves the field holding exactly that character proves the
        field was empty, and a backspace removes it again. A field that still holds text fails with
        `409 text_mismatch`, reason `not_cleared`.

        A field that cannot be read before clearing is read once more with a one-shot read. If it still cannot be
        read, nothing has been deleted beyond Cmd+A's single backspace, so the command fails with
        `409 text_mismatch`, reason `unreadable`, instead of answering `cleared: true` (a downstream iOS replay: the
        first read timed out on a loaded simulator, no deletes were sent, "Plan the organize test" became "Plan the
        organize tes" and the next typing was appended to it). A field that cannot be read after its deletes were
        sent is read once more the same way, and stays `unverified` only if that read fails too.
        """
        state = self._field_state(target) or self._field_state(target, fresh=True)
        if state is None:
            raise CommandError(
                "text_mismatch",
                "The field could not be read, so it was not cleared.",
                409,
                details={"requested": "", "field": str(target)[:256], "method": "native", "reason": "unreadable"},
                retryable=False,
            )
        for _ in range(CLEAR_ROUNDS):
            value, placeholder = state
            if value == "" or (placeholder and value == placeholder):
                return {"cleared": True, "text_verification": "verified"}
            sent = min(len(value), CLEAR_MAX_KEYS)
            self._delete_keys(sent)
            state = self._field_state(target) or self._field_state(target, fresh=True)
            if state is None:
                return {"cleared": True, "text_verification": "unverified"}
            if state[0] == "" or (state[1] and state[0] == state[1]):
                return {"cleared": True, "text_verification": "verified"}
            # Enough deletes for every character were sent, yet the field still shows text: its placeholder
            # reported as the value, or text the deletes could not remove. The probe tells them apart at once,
            # with no further round of reads and deletes (a round costs seconds on a loaded simulator).
            if sent == len(value) or state[0] == value:
                empty = self._probe_empty(target, state)
                if empty is None:
                    return {"cleared": True, "text_verification": "unverified"}
                if empty:
                    return {"cleared": True, "text_verification": "verified"}
                if state[0] == value:
                    break  # deletes change nothing: the field keeps its text
        if state is None:
            return {"cleared": True, "text_verification": "unverified"}
        value, placeholder = state
        if value == "" or (placeholder and value == placeholder):
            return {"cleared": True, "text_verification": "verified"}
        raise CommandError(
            "text_mismatch",
            "The field still holds text after clearing it.",
            409,
            details={"requested": "", "field_value": value[:256], "field": str(target)[:256],
                     "method": "native", "reason": "not_cleared"},
            retryable=False,
        )

    def _probe_empty(self, target, before):
        """True when the field holds exactly one typed probe character (so it was empty), False when it holds more,
        None when it cannot be read. [before] is the field's state just read. The probe is deleted again either way."""
        self.axe("type", "--stdin", stdin=CLEAR_PROBE.encode("utf-8"))
        try:
            # Compose fields update their AX value late on a loaded simulator (#56): wait for a change.
            deadline = time.monotonic() + TYPED_TEXT_READBACK_S
            while True:
                state = self._field_state(target)
                if state is not None and (before is None or state[0] != before[0]):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        finally:
            self.key(["backspace"])
        if state is None:
            return None
        return state[0] == CLEAR_PROBE

    def key(self, keys):
        names = [key.lower() for key in keys]
        mods = [MODIFIERS[key] for key in names if key in MODIFIERS]
        keys = [HID_KEYS.get(key) for key in names if key not in MODIFIERS]
        if len(keys) != 1 or keys[0] is None or len(set(mods)) != len(mods):
            raise CommandError("invalid_arguments", "Use supported modifiers and exactly one iOS hardware key.")
        if mods:
            self.axe("key-combo", "--modifiers", ",".join(map(str, mods)), "--key", str(keys[0]))
        else:
            self.axe("key", str(keys[0]))

    def pointer(self, kind, points, duration):
        x, y = points[0]
        if kind == "click":
            return self.execute("pointer.click", {"x": x, "y": y})
        end_x, end_y = points[1]
        return self.execute("pointer.drag", {"x": x, "y": y, "end_x": end_x, "end_y": end_y,
                                            "duration_ms": round(duration * 1000)})

    def type_text(self, text):
        return self.execute("text.insert", {"text": text})

    @staticmethod
    def _detect_keyboard(tree, viewport):
        for node in tree["nodes"]:
            if node.get("role") == "keyboard" and node.get("visible"):
                return {"visible": True, "bounds": node.get("bounds"), "docked_offscreen": False}
        qwerty = {"q", "w", "e", "r", "t", "y", "a", "s", "d", "f"}
        visible_boxes = []
        offscreen_found = False
        matched_keys = set()
        has_predictions = False
        vh = viewport[1] if viewport else 0
        for node in tree["nodes"]:
            lbl = node.get("label") or ""
            role = node.get("role")
            if lbl == "Typing Predictions":
                has_predictions = True
                if node.get("visible") and node.get("bounds"):
                    visible_boxes.append(node["bounds"])
                elif node.get("raw_bounds") and vh and node["raw_bounds"]["y"] >= vh:
                    offscreen_found = True
            elif role == "button" and lbl in qwerty:
                matched_keys.add(lbl)
                if node.get("visible") and node.get("bounds"):
                    visible_boxes.append(node["bounds"])
                elif node.get("raw_bounds") and vh and node["raw_bounds"]["y"] >= vh:
                    offscreen_found = True
        if len(matched_keys) >= 4 or has_predictions:
            if visible_boxes:
                min_x = min(b["x"] for b in visible_boxes)
                min_y = min(b["y"] for b in visible_boxes)
                max_x = max(b["x"] + b["width"] for b in visible_boxes)
                max_y = max(b["y"] + b["height"] for b in visible_boxes)
                return {
                    "visible": True,
                    "bounds": {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y},
                    "docked_offscreen": False,
                }
            if offscreen_found:
                return {"visible": False, "bounds": None, "docked_offscreen": True}
        return {"visible": False, "bounds": None, "docked_offscreen": False}

    def keyboard_visible(self):
        tree = source_tree(self.observe(), self.viewport, pid_map=self._pid_map())
        info = self._detect_keyboard(tree, self.viewport)
        out = {"visible": info["visible"], "bounds": info["bounds"]}
        if info["docked_offscreen"]:
            out["docked_offscreen"] = True
        return out

    @staticmethod
    def _is_keyboard_dismiss_candidate(node, kb_bounds, target_label_lower, *, keyboard_ids=None):
        """Return True iff *node* is a keyboard key or keyboard-accessory dismiss button (#158, #183)."""
        if not node.get("visible") or node.get("enabled") is False:
            return False
        b = node.get("bounds")
        if not isinstance(b, dict) or b.get("width", 0) <= 0 or b.get("height", 0) <= 0:
            return False
        role = str(node.get("role") or "").lower()
        if role not in ("button", "key"):
            return False
        lbl = str(node.get("label") or "").strip().lower()
        if lbl != target_label_lower:
            return False
        owner = str(node.get("owner_app") or "").lower()
        native_role = str(node.get("native_role") or "").lower()
        in_kb_subtree = bool(keyboard_ids and node.get("id") in keyboard_ids)
        if role == "key" or owner == "com.apple.inputui" or "keyboard" in native_role or in_kb_subtree:
            return True
        if kb_bounds:
            fy1, fh = b["y"], b["height"]
            fy2 = fy1 + fh
            ky1 = kb_bounds["y"]
            # Explicit keyboard input-accessory toolbar directly atop the keyboard
            # (never bare "dismiss" or "search" from app sheets or top bars).
            if target_label_lower in ("done", "hide keyboard", "dismiss keyboard"):
                if fh <= 64 and (ky1 - 68) <= fy1 and fy2 <= (ky1 + 8):
                    return True
            # AXe `describe-ui` reports iOS 26 software keyboard keys (such as lowercase "return")
            # as unowned AXButton elements without a keyboard container; allow them strictly when
            # NOT owned by a non-InputUI app so app buttons hidden behind the keyboard are skipped.
            if not owner and fh <= 64 and fy1 >= ky1 - 8:
                if target_label_lower in ("return", "go", "search", "done", "hide keyboard", "dismiss keyboard"):
                    return True
        return False

    @staticmethod
    def _keyboard_subtree_ids(nodes):
        """Return node IDs belonging to explicit keyboard containers in *nodes*."""
        kb_roots = set()
        for n in nodes:
            role = str(n.get("role") or "").lower()
            native_role = str(n.get("native_role") or "").lower()
            owner = str(n.get("owner_app") or "").lower()
            if role == "keyboard" or "keyboard" in native_role or owner == "com.apple.inputui":
                nid = n.get("id")
                if nid is not None:
                    kb_roots.add(nid)
        if not kb_roots:
            return set()
        by_parent = {}
        for n in nodes:
            pid = n.get("parent_id")
            nid = n.get("id")
            if pid is not None and nid is not None:
                by_parent.setdefault(pid, []).append(nid)
        seen = set(kb_roots)
        stack = list(kb_roots)
        while stack:
            cur = stack.pop()
            for child_id in by_parent.get(cur, ()):
                if child_id not in seen:
                    seen.add(child_id)
                    stack.append(child_id)
        return seen

    def dismiss_keyboard(self):
        tree = source_tree(self.observe(), self.viewport, pid_map=self._pid_map())
        kb = self._detect_keyboard(tree, self.viewport)
        initial_was_visible = kb["visible"]
        if not kb["visible"] and not kb["docked_offscreen"]:
            return {"dismissed": True, "was_visible": False}
        # First try tapping a keyboard key or keyboard-accessory dismiss button (#158, #183).
        if kb["visible"]:
            kb_bounds = kb.get("bounds")
            kb_ids = self._keyboard_subtree_ids(tree["nodes"])
            for label in ("Done", "Hide keyboard", "Dismiss keyboard", "Dismiss", "Return", "Go", "Search"):
                if not kb["visible"]:
                    break
                label_lower = label.lower()
                # Prefer explicit keyboard keys/inputui nodes first, then later tree order (topmost layer).
                matched = [
                    (idx, node) for idx, node in enumerate(tree["nodes"])
                    if self._is_keyboard_dismiss_candidate(node, kb_bounds, label_lower, keyboard_ids=kb_ids)
                ]
                matched.sort(
                    key=lambda pair: (
                        0 if (
                            str(pair[1].get("role") or "").lower() == "key"
                            or str(pair[1].get("owner_app") or "").lower() == "com.apple.inputui"
                            or pair[1].get("id") in kb_ids
                        ) else 1,
                        -pair[0],
                    )
                )
                if matched:
                    b = matched[0][1]["bounds"]
                    self.axe("tap", "-x", str(b["x"] + b["width"] // 2), "-y", str(b["y"] + b["height"] // 2))
                    time.sleep(0.25)
                    tree = source_tree(self.observe(), self.viewport, pid_map=self._pid_map())
                    kb = self._detect_keyboard(tree, self.viewport)
                    if not kb["visible"] and not kb["docked_offscreen"]:
                        return {"dismissed": True, "was_visible": initial_was_visible, "method": f"key:{label}"}
                    kb_bounds = kb.get("bounds")
                    kb_ids = self._keyboard_subtree_ids(tree["nodes"])
        last_after = kb
        for key_name in ("return", "escape"):
            try:
                self.key([key_name])
            except (CommandError, RuntimeError):
                continue
            time.sleep(0.25)
            last_after = self._detect_keyboard(
                source_tree(self.observe(), self.viewport, pid_map=self._pid_map()), self.viewport
            )
            if not last_after["visible"] and not last_after["docked_offscreen"]:
                return {"dismissed": True, "was_visible": initial_was_visible, "method": key_name}
        return {"dismissed": not last_after["visible"], "was_visible": initial_was_visible, "method": "escape"}

    def adjust_slider(self, node, percent):
        """Try AXe native slider command when uniquely named/ID'd, else fall back to multi-step drag."""
        aid = node.get("accessibility_id") or node.get("resource_id")
        label = node.get("name") or node.get("label")
        if aid or label:
            args = ["slider", "--value", str(round(percent, 2))]
            if aid:
                args.extend(("--id", aid))
            else:
                args.extend(("--label", label))
            try:
                self.axe(*args, timeout=15)
                return {"method": "axe_slider", "percent": percent}
            except (RuntimeError, subprocess.SubprocessError):
                pass
        return None

    def _app_status_probe(self, identifier, *, force_oneshot=False):
        from process_metrics import mac_process, simulator_metrics

        metrics = None
        try:
            metrics = simulator_metrics(self.mobile.simctl, identifier)
        except (CommandError, subprocess.TimeoutExpired, OSError, RuntimeError) as err:
            # If simctl spawn launchctl list transiently timed out on a busy host, fall back to
            # cached PID mapping (if still alive via mac_process) before surfacing driver_timeout.
            cached_at, mapping = self._pid_cache
            cached_pid = next((p for p, bid in mapping.items() if bid == identifier), None)
            if cached_pid is not None and (time.monotonic() - cached_at) < 120.0:
                try:
                    sample = mac_process(cached_pid)
                except (OSError, subprocess.SubprocessError):
                    sample = None
                if sample is not None:
                    metrics = {"id": identifier, "running": True, **sample, "source": "pid_cache+macos:ps"}
            if metrics is None:
                if isinstance(err, CommandError):
                    raise
                raise CommandError(
                    "driver_timeout" if isinstance(err, subprocess.TimeoutExpired) else "driver_not_ready",
                    f"Unable to query simulator process status for '{identifier}': {err}",
                    504 if isinstance(err, subprocess.TimeoutExpired) else 503,
                    details={"failed_stage": "simulator_launchctl_list", "id": identifier},
                    retryable=True,
                    retry_after_ms=500,
                ) from None
        pid = metrics.get("pid")
        foreground = False
        observed = not metrics["running"]
        source = "simctl" if not metrics["running"] else None
        self._last_probe_roots = None
        if pid:
            try:
                roots = self.observe(force_oneshot=force_oneshot, timeout=14.0)
                self._last_probe_roots = roots
                observed = True
                source = "axe_oneshot" if force_oneshot else self._last_engine
                foreground = any(root.get("pid") == pid for root in roots if isinstance(root, dict))
            except (CommandError, RuntimeError):
                observed = False
                source = None
        state = "not_running" if not metrics["running"] else ("foreground" if foreground else "background")
        return {"id": identifier, "running": metrics["running"], "pid": pid,
                "foreground": foreground, "state": state}, observed, source

    def _app_status(self, identifier, *, force_oneshot=False):
        status, _, _ = self._app_status_probe(identifier, force_oneshot=force_oneshot)
        return status

    def _press_home_best_effort(self):
        if getattr(self, "xctest", None) is not None:
            try:
                self.xctest.button("home")
                return True
            except (OSError, RuntimeError, ValueError):
                pass
        try:
            self.axe("button", "home")
            return True
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False

    def _dismiss_springboard_alert_via_xctest(self):
        """If a SpringBoard permission/system alert is blocking foreground launch, dismiss it via XCTest."""
        if getattr(self, "xctest", None) is None:
            return False
        try:
            xc_tree = self.xctest.snapshot(
                self.viewport,
                bundle_id="",
                limit=400,
                include_hidden=False,
                include_remote=True,
                max_depth=16,
                extra_bundles=["com.apple.springboard"],
            )
        except (OSError, RuntimeError, ValueError):
            return False
        dismiss_order = ("don't allow", "don’t allow", "cancel", "dismiss", "close", "ok")
        sb_buttons = [
            n for n in xc_tree.get("nodes", [])
            if str(n.get("owner_app") or "").lower() == "com.apple.springboard"
            and (n.get("role") == "button" or n.get("properties", {}).get("clickable"))
            and n.get("visible") and n.get("enabled", True) and n.get("bounds")
        ]
        for want in dismiss_order:
            match = next(
                (b for b in sb_buttons if (b.get("label") or b.get("name") or "").strip().lower() == want),
                None,
            )
            if match:
                box = match["bounds"]
                try:
                    self.xctest.tap(box["x"] + box["width"] // 2, box["y"] + box["height"] // 2)
                    time.sleep(0.25)
                    return True
                except (OSError, RuntimeError, ValueError):
                    return False
        return False

    def _dismiss_remote_surfaces(self, identifier=""):
        """Clear wedged AXe serve handles, stray remote camera/picker/share hosts, and blocking alerts."""
        self._reset_serve()
        self._pid_cache = (0.0, {})
        remote_hosts = [
            "com.apple.camera",
            "com.apple.CameraViewService",
            *self._remote_candidate_bundles(),
        ]
        seen = set()
        for bid in remote_hosts:
            if not bid or bid in seen or bid == identifier or bid.lower() == "com.apple.springboard":
                continue
            seen.add(bid)
            try:
                self.mobile.simctl("terminate", bid, timeout=5)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        self._dismiss_springboard_alert_via_xctest()
        self._press_home_best_effort()
        time.sleep(0.2)

    @staticmethod
    def _sanitize_fallback_reason(exc):
        raw = re.sub(r"[\r\n\t]+", " ", str(exc)).strip()
        raw = re.sub(r"(?i)(token|secret|password|bearer)\s*[:=]?\s*\S+", r"\1=[REDACTED]", raw)
        summary = f"{type(exc).__name__}: {raw}" if raw else type(exc).__name__
        return summary[:160]

    def _double_tap(self, x, y, *, interval_ms=80, hold_ms=0):
        """Synthesize a reliable iOS double-tap inside UIKit & Compose's [40ms, 300ms] window (#24, #77)."""
        gap_ms = max(50, min(200, int(interval_ms or 80)))
        gap_s = gap_ms / 1000.0
        attempts = []
        fallback_reason = None

        if getattr(self, "xctest", None) is not None and not hold_ms:
            try:
                self.xctest.tap(x, y, duration=0.0, count=2)
                attempts.append({"backend": "xctest", "accepted": True})
                return {
                    "taps": 2,
                    "x": int(x),
                    "y": int(y),
                    "method": "xctest_double_tap",
                    "interval_ms": gap_ms,
                    "interval_applied": False,
                    "attempts": attempts,
                }
            except (OSError, RuntimeError, ValueError) as exc:
                reason = self._sanitize_fallback_reason(exc)
                fallback_reason = f"xctest_failed:{reason}"
                attempts.append({"backend": "xctest", "accepted": False, "reason": reason})

        sx, sy = str(x), str(y)
        tap_cmd = (
            ("touch", "-x", sx, "-y", sy, "--down", "--up", "--delay", f"{max(0.02, hold_ms / 1000.0):.3f}")
            if hold_ms else ("tap", "-x", sx, "-y", sy)
        )
        if getattr(self, "_use_serve", False):
            first = self._axe_serve(*tap_cmd)
            if first is _SENT_NO_REPLY:
                raise subprocess.TimeoutExpired([self.binary, *tap_cmd], 6.0)  # #67: never tap again blindly
            if first is not None:
                time.sleep(gap_s)
                second = self._axe_serve(*tap_cmd)
                if second is _SENT_NO_REPLY:
                    raise subprocess.TimeoutExpired([self.binary, *tap_cmd], 6.0)
                if second is None:
                    # Tap #1 already landed on the simulator: NEVER replay 2 more taps via axe batch (#183).
                    raise CommandError(
                        "action_outcome_unknown",
                        "AXe serve failed on the second tap after tap 1 already landed.",
                        503,
                        details={"operation": "pointer.double_tap", "taps_sent": 1},
                        retryable=False,
                    )
                self._last_engine = "axe_serve"
                attempts.append({"backend": "axe_serve", "accepted": True})
                res = {
                    "taps": 2,
                    "x": int(x),
                    "y": int(y),
                    "method": "axe_serve_double_tap",
                    "interval_ms": gap_ms,
                    "interval_applied": True,
                    "attempts": attempts,
                }
                if fallback_reason:
                    res["fallback_reason"] = fallback_reason
                return res
            attempts.append({"backend": "axe_serve", "accepted": False, "reason": "axe_serve_unavailable"})
            if not fallback_reason:
                fallback_reason = "axe_serve_unavailable"

        hold_s = max(0.03, hold_ms / 1000.0)
        step = f"touch -x {sx} -y {sy} --down --up --delay {hold_s:.3f}"
        self._axe_oneshot("batch", "--step", step, "--step", step)
        attempts.append({"backend": "axe_batch", "accepted": True})
        res = {
            "taps": 2,
            "x": int(x),
            "y": int(y),
            "method": "axe_batch_double_tap",
            "interval_ms": None,
            "requested_interval_ms": gap_ms,
            "interval_applied": False,
            "timing_controlled": False,
            "attempts": attempts,
        }
        if fallback_reason:
            res["fallback_reason"] = fallback_reason
        return res

    @staticmethod
    def _snapshot_budget_s(*, settle_poll=False):
        if settle_poll:
            return 10.0
        raw = os.environ.get("UI_TEST_IOS_SNAPSHOT_BUDGET_MS")
        if raw:
            try:
                return max(5.0, min(32.0, int(raw) / 1000.0))
            except ValueError:
                pass
        return 26.0

    def _capture_tree_with_xctest(self, *, scope="active", window_filter=None, include_hidden=True,
                                  limit=2500, max_depth=48, force_xctest=False, settle_poll=False):
        t0 = time.monotonic()
        budget_s = self._snapshot_budget_s(settle_poll=settle_poll)
        deadline = t0 + budget_s
        stages_ms = {}
        roots = None
        engine = None
        bridge_has_remote = False
        observe_error = None
        if scope != "all" and getattr(self, "sim_bridge", None) is not None and self.sim_bridge.enabled:
            rem = deadline - time.monotonic()
            if rem > 2.0:
                tb0 = time.monotonic()
                try:
                    bresp = self.sim_bridge.snapshot(
                        max_depth=max_depth,
                        max_nodes=limit,
                        deadline=min(deadline, tb0 + 3.5),
                    )
                except TypeError:
                    bresp = self.sim_bridge.snapshot(max_depth=max_depth, max_nodes=limit)
                stages_ms["sim_bridge_ms"] = round((time.monotonic() - tb0) * 1000, 2)
                if bresp and isinstance(bresp.get("roots"), list) and bresp["roots"]:
                    roots = bresp["roots"]
                    bridge_has_remote = bool(bresp.get("hasRemote"))
                    engine = "ios_sim_bridge"
                    self._last_engine = engine
        if roots is None:
            ta0 = time.monotonic()
            rem = deadline - ta0
            has_xctest = getattr(self, "xctest", None) is not None
            max_axe = (6.5 if settle_poll else (14.0 if has_xctest else 18.0))
            axe_timeout = min(max_axe, max(1.0, rem - (4.0 if has_xctest else 0.5)))
            try:
                try:
                    roots = self.observe(timeout=axe_timeout)
                except TypeError:
                    roots = self.observe()
                engine = self._last_engine
            except CommandError as err:
                stages_ms["axe_ms"] = round((time.monotonic() - ta0) * 1000, 2)
                if getattr(self, "xctest", None) is None or err.code not in ("app_not_ready", "driver_not_ready", "driver_timeout"):
                    details = dict(err.details or {})
                    details["stages_ms"] = dict(stages_ms)
                    details["budget_ms"] = int(budget_s * 1000)
                    raise CommandError(err.code, str(err), err.status, details=details,
                                       retryable=err.retryable, retry_after_ms=err.retry_after_ms) from None
                observe_error = err
                engine = "observe_failed"
            else:
                stages_ms["axe_ms"] = round((time.monotonic() - ta0) * 1000, 2)

        t1 = time.monotonic()
        tree = None
        if roots is not None:
            tp0 = time.monotonic()
            rem_pid = deadline - tp0
            if rem_pid >= 1.5:
                try:
                    pid_map = self._pid_map(force=False, timeout=min(3.0, rem_pid - 0.5))
                except TypeError:
                    pid_map = self._pid_map(force=False)
            else:
                pid_map = self._pid_cache[1] or {}
            stages_ms["pid_map_ms"] = round((time.monotonic() - tp0) * 1000, 2)
            tn0 = time.monotonic()
            tree = source_tree(
                roots, self.viewport, limit=limit,
                pid_map=pid_map, include_hidden=include_hidden,
                window_filter=None if scope == "all" else window_filter,
            )
            t2 = time.monotonic()
            stages_ms["normalize_ms"] = round((t2 - tn0) * 1000, 2)
            tree["performance"] = {
                "engine": engine,
                "extract_ms": round((t1 - t0) * 1000, 2),
                "normalize_ms": stages_ms["normalize_ms"],
                "total_ms": round((t2 - t0) * 1000, 2),
                "cache_hit": False,
                "stages_ms": dict(stages_ms),
            }

        if getattr(self, "xctest", None) is not None:
            from ios_xctest import looks_like_remote_ios_sheet
            explicit_xctest = (
                observe_error is not None
                or force_xctest
                or scope == "all"
                or bool(window_filter)
                or bridge_has_remote
                or (tree is not None and looks_like_remote_ios_sheet(tree))
            )
            new_remote_bundles = []
            recent_remote = (time.monotonic() - getattr(self, "_last_remote_seen_at", 0.0)) <= 10.0
            if not explicit_xctest and not settle_poll:
                # Only trigger opportunistic XCTest escalation on ordinary scope="active" snapshots
                # when a NEW remote UIViewService PID appears beyond the initial idle baseline
                # (or shortly after a remote sheet was actively observed). Idle background daemons
                # sitting in launchctl must NEVER stall ordinary snapshots or settle polls!
                entries = self._remote_candidate_entries(force=False)
                current_pairs = set(entries)
                if getattr(self, "_baseline_remote_pids", None) is None:
                    self._baseline_remote_pids = current_pairs
                else:
                    delta = current_pairs - self._baseline_remote_pids
                    if delta:
                        new_remote_bundles = [bid for _, bid in delta]
                        self._baseline_remote_pids = current_pairs

            should_probe_xctest = explicit_xctest or (not settle_poll and (bool(new_remote_bundles) or recent_remote))
            rem_xc = deadline - time.monotonic()
            if should_probe_xctest and rem_xc >= 1.8:
                tx0 = time.monotonic()
                extra_bundles = (
                    self._remote_candidate_bundles(force=explicit_xctest and rem_xc >= 4.0)
                    if explicit_xctest or recent_remote
                    else new_remote_bundles
                )
                try:
                    fg_bundle = self._active_bundle_id
                    if tree is not None:
                        for w in reversed(tree.get("windows") or ()):
                            if w.get("owner_app") and not str(w["owner_app"]).startswith("com.apple."):
                                fg_bundle = w["owner_app"]
                                break
                    rem_after_cand = max(1.2, deadline - time.monotonic())
                    xc_budget = min(3500 if (explicit_xctest or observe_error is not None) else 2000,
                                    max(500, int((rem_after_cand - 0.6) * 1000)))
                    xc_timeout = min(10.0 if (explicit_xctest or observe_error is not None) else 5.0,
                                     rem_after_cand)
                    xc_kwargs = dict(
                        bundle_id=fg_bundle,
                        limit=limit,
                        include_hidden=include_hidden,
                        include_remote=True,
                        max_depth=max_depth,
                        extra_bundles=extra_bundles,
                        window_filter=None if scope == "all" else window_filter,
                    )
                    if hasattr(self.xctest, "snapshot_raw"):
                        xc_kwargs["budget_ms"] = xc_budget
                        xc_kwargs["timeout"] = xc_timeout
                    xc_tree = self.xctest.snapshot(self.viewport, **xc_kwargs)
                    stages_ms["xctest_ms"] = round((time.monotonic() - tx0) * 1000, 2)
                    xc_probed = xc_tree.get("performance", {}).get("probed_bundles") or []
                    xc_has_remote = (
                        len(xc_probed) > 1
                        or any(w.get("is_remote") or w.get("modal") for w in (xc_tree.get("windows") or ()))
                    )
                    if xc_has_remote:
                        self._last_remote_seen_at = time.monotonic()
                    elif recent_remote:
                        self._last_remote_seen_at = 0.0
                    if xc_tree.get("nodes") or xc_tree.get("windows"):
                        if (
                            observe_error is not None
                            or force_xctest
                            or scope == "all"
                            or bool(window_filter)
                            or bridge_has_remote
                            or (tree is not None and looks_like_remote_ios_sheet(tree))
                            or xc_has_remote
                        ):
                            perf = xc_tree.setdefault("performance", {})
                            perf["escalated_from"] = engine
                            perf["extra_bundles"] = extra_bundles
                            perf["stages_ms"] = dict(stages_ms)
                            perf["total_ms"] = round((time.monotonic() - t0) * 1000, 2)
                            if observe_error is not None:
                                perf["recovered_from_error"] = observe_error.code
                            return xc_tree
                    if tree is not None:
                        tree["performance"]["stages_ms"] = dict(stages_ms)
                        tree["performance"]["total_ms"] = round((time.monotonic() - t0) * 1000, 2)
                except (OSError, RuntimeError, ValueError) as xc_err:
                    stages_ms["xctest_ms"] = round((time.monotonic() - tx0) * 1000, 2)
                    if tree is not None:
                        tree["performance"]["xctest_error"] = str(xc_err)
                        tree["performance"]["stages_ms"] = dict(stages_ms)
                        tree["performance"]["total_ms"] = round((time.monotonic() - t0) * 1000, 2)
                    print(f"XCTest overlay snapshot skipped: {xc_err}", flush=True)
            elif should_probe_xctest and tree is not None:
                tree["performance"]["xctest_skipped"] = "snapshot_budget_exhausted"
                tree["performance"]["stages_ms"] = dict(stages_ms)
                tree["performance"]["total_ms"] = round((time.monotonic() - t0) * 1000, 2)

        if tree is None:
            err = observe_error or CommandError("driver_timeout", "iOS snapshot timed out.", 504, retryable=True, retry_after_ms=500)
            details = dict(err.details or {})
            details["stages_ms"] = dict(stages_ms)
            details["budget_ms"] = int(budget_s * 1000)
            details.setdefault("failed_stage", "xctest_fallback" if "xctest_ms" in stages_ms else "axe_describe_ui")
            raise CommandError(
                err.code,
                str(err),
                err.status,
                details=details,
                retryable=True if err.retryable is None else err.retryable,
                retry_after_ms=err.retry_after_ms or 500,
            ) from None
        return tree

    def wait_ready(self, identifier, timeout_ms=15000, require_tree=True, stable_ms=250):
        deadline = time.monotonic() + timeout_ms / 1000.0
        started = time.monotonic()
        last_reason = "not_started"
        recovered_once = False
        while True:
            self._last_probe_roots = None
            status, observed, _ = self._app_status_probe(identifier)
            if status["running"] and status["foreground"]:
                if not require_tree:
                    return {"id": identifier, "ready": True, "pid": status["pid"],
                            "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                try:
                    roots = getattr(self, "_last_probe_roots", None)
                    if roots is None:
                        roots = self.observe()
                    tree = source_tree(roots, self.viewport, pid_map=self._pid_map())
                    if len(tree["nodes"]) > 1:
                        if stable_ms > 0:
                            time.sleep(min(stable_ms / 1000.0, 0.5))
                        return {"id": identifier, "ready": True, "pid": status["pid"],
                                "nodes": len(tree["nodes"]),
                                "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                    last_reason = "empty_tree"
                except (CommandError, RuntimeError) as err:
                    last_reason = str(err)
                    self._reset_serve()
            elif status["running"] and not observed:
                # AXe failed to observe (e.g. wedged serve or lingering remote surface); try oneshot & XCTest!
                self._reset_serve()
                os_status, os_obs, _ = self._app_status_probe(identifier, force_oneshot=True)
                if os_obs and os_status["foreground"]:
                    continue
                if getattr(self, "xctest", None) is not None:
                    try:
                        xc_tree = self.xctest.snapshot(
                            self.viewport, bundle_id=identifier, limit=500,
                            include_hidden=False, include_remote=True, max_depth=16,
                        )
                        has_modal = any(w.get("modal") for w in (xc_tree.get("windows") or ()))
                        app_nodes = [
                            n for n in xc_tree.get("nodes", [])
                            if str(n.get("owner_app") or "") == identifier
                        ]
                        if len(app_nodes) > 1 and not has_modal:
                            if stable_ms > 0:
                                time.sleep(min(stable_ms / 1000.0, 0.5))
                            return {"id": identifier, "ready": True, "pid": status["pid"],
                                    "nodes": len(app_nodes), "verification_source": "ios_xctest",
                                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1)}
                    except (OSError, RuntimeError, ValueError):
                        pass
                if not recovered_once and (time.monotonic() - started) >= 1.5:
                    recovered_once = True
                    self._dismiss_remote_surfaces(identifier)
                    try:
                        self.mobile._launch_simulator(
                            identifier, self.mobile.environment.ios_locales.get(identifier), restart=False,
                        )
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                last_reason = "app_not_ready"
            else:
                if status["running"] and not recovered_once and (time.monotonic() - started) >= 2.0:
                    recovered_once = True
                    self._dismiss_remote_surfaces(identifier)
                    try:
                        self.mobile._launch_simulator(
                            identifier, self.mobile.environment.ios_locales.get(identifier), restart=False,
                        )
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                last_reason = status["state"]
            if time.monotonic() >= deadline:
                raise CommandError("app_not_ready", f"Application '{identifier}' did not become ready ({last_reason}).",
                                   503, details={"id": identifier, "state": last_reason}, retryable=True,
                                   retry_after_ms=500)
            time.sleep(0.2)

    def execute(self, command, params):
        if command == "tree.snapshot":
            scope = params.get("scope") or self.target_scope.get("scope", "active")
            window_filter = params.get("window_id") or self.target_scope.get("window_id") or self.target_scope.get("owner_app")
            return self._capture_tree_with_xctest(
                scope=scope,
                window_filter=window_filter,
                include_hidden=params.get("include_hidden", True),
                limit=params.get("limit", 2500),
                max_depth=params.get("max_depth", 48),
                force_xctest=(scope == "all"),
                settle_poll=bool(params.get("_settle_poll")),
            )
        if command == "ui.windows":
            tree = self._capture_tree_with_xctest(scope="all", force_xctest=True, max_depth=16)
            return {"windows": tree["windows"]}
        if command == "ui.target":
            self.target_scope = {k: params[k] for k in ("window_id", "owner_app", "scope") if k in params}
            if not self.target_scope:
                self.target_scope = {"scope": "active"}
            return {"target": dict(self.target_scope)}
        if command == "ui.active_window":
            tree = self._capture_tree_with_xctest(scope="all", force_xctest=True, max_depth=16)
            active = next((w for w in reversed(tree["windows"]) if w.get("active")),
                          tree["windows"][-1] if tree["windows"] else None)
            return {"window": active}
        if command == "ui.active_application":
            tree = self._capture_tree_with_xctest(scope="all", force_xctest=True, max_depth=16)
            active = next((w for w in reversed(tree["windows"]) if w.get("owner_app")), None)
            return {
                "owner_app": active["owner_app"] if active else "",
                "pid": active["pid"] if active else None,
                "window_id": active["id"] if active else None,
            }
        if command == "keyboard.visible":
            return self.keyboard_visible()
        if command == "keyboard.dismiss":
            return self.dismiss_keyboard()
        if command == "device.rotate":
            return self.rotate(params["direction"], params.get("wait_settled_ms", 4000))
        if command == "device.orientation":
            return self.set_orientation(params["orientation"], params.get("wait_settled_ms", 4000))
        if command == "device.info":
            return self.device_info()
        if command == "device.configure":
            return self.configure_device(params)
        if command == "device.biometric":
            return self.mobile.execute("device.biometric", params)
        if command in ("text.insert", "text.replace"):
            text = params["text"]
            replace = True if command == "text.replace" else bool(params.get("replace"))
            method = params.get("method", "auto")
            if method == "native" or (method == "auto" and not replace and _is_plain_ascii_single_line(text)):
                verify = not params.get("_sensitive") and params.get("verify_text", True) is not False
                target = params.get("_target_resource_id")
                if target is not None:
                    self._await_keyboard()
                if replace:
                    # `axe type` only appends. Clear first, as text.clear does, or the old value stays in front of
                    # the new one (and the containment read-back below would still call that verified).
                    self.key(["command", "a"])
                    self.key(["backspace"])
                    if target is not None and not params.get("_sensitive"):
                        self._finish_clear(target)
                before = self._editable_values() if verify else None
                if verify and before is None and target is not None:
                    # Without the field's value before typing, a field the keys never reached reads as
                    # `different` instead of `unchanged` (verify run 46891339358). Try once more, one-shot.
                    before = self._editable_values(fresh=True)
                try:
                    self.axe("type", "--stdin", stdin=text.encode("utf-8"))
                except subprocess.TimeoutExpired:
                    # Outcome of timed-out native typing is unknown; never double-type or copy secrets to clipboard (#183).
                    raise
                except (RuntimeError, subprocess.SubprocessError):
                    if method == "native" or params.get("_sensitive"):
                        raise
                else:
                    result = {"method": "native"}
                    if verify:
                        result["text_verification"] = self._verify_typed_text(before, text, target=target)
                    return result
            self.mobile.execute("clipboard.set", {"text": text})
            if replace:
                self.key(["command", "a"])
            self.key(["command", "v"])
            return {"method": "clipboard"}
        if command == "text.clear":
            target = params.get("_target_resource_id")
            if target is not None:
                self._await_keyboard()
            self.key(["command", "a"])
            self.key(["backspace"])
            if target is None:
                return {"cleared": True}
            return self._finish_clear(target)
        if command == "keyboard.press":
            self.key(params["keys"])
        elif command == "pointer.double_tap":
            return self._double_tap(
                params["x"], params["y"],
                interval_ms=params.get("interval_ms", 80),
                hold_ms=params.get("hold_ms", 0),
            )
        elif command == "pointer.long_press":
            delay = max(0.2, params.get("duration_ms", 800) / 1000)
            self.axe("touch", "-x", str(params["x"]), "-y", str(params["y"]),
                     "--down", "--up", "--delay", str(delay))
        elif command == "pointer.click":
            if params.get("button", "left") != "left":
                raise CommandError("invalid_arguments", "The AXe simulator uses touch input.")
            x, y = str(params["x"]), str(params["y"])
            count = params.get("count", 1)
            hold_ms = params.get("hold_ms", 0)
            if count == 2:
                return self._double_tap(
                    params["x"], params["y"],
                    interval_ms=params.get("interval_ms", 80),
                    hold_ms=hold_ms,
                )
            elif count == 3:
                step = f"touch -x {x} -y {y} --down --up --delay 0.03"
                self.axe("batch", "--step", step, "--step", step, "--step", step)
            elif hold_ms:
                self.axe("touch", "-x", x, "-y", y, "--down", "--up", "--delay", str(hold_ms / 1000))
            else:
                self.axe("tap", "-x", x, "-y", y)
        elif command == "pointer.pinch":
            self.axe("gesture", "pinch",
                     "--start-x", str(params["x"]), "--start-y", str(params["y"]),
                     "--end-x", str(params["end_x"]), "--end-y", str(params["end_y"]),
                     "--duration", str(max(0.1, params.get("duration_ms", 400) / 1000)))
        elif command == "pointer.swipe":
            self.axe("swipe",
                     "--start-x", str(params["x"]), "--start-y", str(params["y"]),
                     "--end-x", str(params["end_x"]), "--end-y", str(params["end_y"]),
                     "--duration", str(max(0.1, params.get("duration_ms", 350) / 1000)))
        elif command == "pointer.drag":
            if params.get("button", "left") != "left":
                raise CommandError("invalid_arguments", "The AXe simulator uses touch input.")
            duration = str(max(0.1, params.get("duration_ms", 500) / 1000))
            if params.get("points"):
                pts = [f"{p['x']},{p['y']}" for p in params["points"]]
                self.axe("draw", *pts, "--duration", duration)
            else:
                args = [
                    "drag",
                    "--start-x", str(params["x"]), "--start-y", str(params["y"]),
                    "--end-x", str(params["end_x"]), "--end-y", str(params["end_y"]),
                    "--duration", duration,
                    "--steps", str(params.get("steps", 60)),
                ]
                if params.get("hold_ms"):
                    args.extend(("--hold", str(params["hold_ms"] / 1000)))
                self.axe(*args)
        elif command == "pointer.scroll":
            if params.get("button", "left") != "left":
                raise CommandError("invalid_arguments", "The AXe simulator uses touch input.")
            x, y = params["x"], params["y"]
            if self.viewport is None:
                self._refresh_viewport()
            if self.viewport is None:
                raise CommandError("driver_not_ready", "AXe simulator display viewport is unavailable.", 503, retryable=True)
            width, height = self.viewport
            end_x = min(width - 1, max(0, x - params.get("dx", 0) * 64))
            end_y = min(height - 1, max(0, y - params.get("dy", 0) * 64))
            self.axe("draw", f"{x},{y}", f"{end_x},{end_y}",
                     "--duration", str(max(.1, params.get("duration_ms", 400) / 1000)))
        elif command == "app.status":
            identifier = self.mobile._app_id(params)
            return self._app_status(identifier)
        elif command in ("app.background", "app.suspend"):
            identifier = self.mobile._app_id(params)
            before, _, _ = self._app_status_probe(identifier)
            self.axe("button", "home")
            timeout_s = max(1.0, min(30.0, float(params.get("timeout_ms", 6000)) / 1000.0))
            started = time.monotonic()
            deadline = started + timeout_s
            last_oneshot_at = started
            after, observed, source = self._app_status_probe(identifier)
            while time.monotonic() < deadline:
                if observed and not after["foreground"]:
                    break
                # Persistent axe_serve handles can transiently hold the previous foreground app hierarchy
                # after pressing Home; periodically cross-check with fresh one-shot describe-ui.
                now = time.monotonic()
                if self._last_engine == "axe_serve" and (now - last_oneshot_at) >= 0.75:
                    last_oneshot_at = now
                    os_after, os_obs, os_src = self._app_status_probe(identifier, force_oneshot=True)
                    if os_obs and not os_after["foreground"]:
                        self._reset_serve()
                        after, observed, source = os_after, os_obs, os_src
                        break
                time.sleep(0.25)
                after, observed, source = self._app_status_probe(identifier)
            if (not observed or after["foreground"]) and source != "axe_oneshot":
                os_after, os_obs, os_src = self._app_status_probe(identifier, force_oneshot=True)
                if os_obs:
                    if not os_after["foreground"] and self._serve_proc is not None:
                        self._reset_serve()
                    after, observed, source = os_after, os_obs, os_src
            pid_out = after.get("pid") or before.get("pid")
            if observed and not after["foreground"]:
                return {
                    "id": identifier,
                    "pid": pid_out,
                    "state": after["state"],
                    "backgrounded": True,
                    "transition_pending": False,
                    "verified": True,
                    "verification_source": source or "simctl",
                }
            return {
                "id": identifier,
                "pid": pid_out,
                "state": "transition_pending" if not observed else after["state"],
                "backgrounded": False,
                "transition_pending": True,
                "verified": False,
                "verification_source": source or "unavailable",
            }
        elif command in ("app.foreground", "app.resume"):
            identifier = self.mobile._app_id(params)
            self.mobile._launch_simulator(identifier, self.mobile.environment.ios_locales.get(identifier), restart=False)
            if params.get("wait_ready", True):
                ready = self.wait_ready(identifier, timeout_ms=params.get("timeout_ms", 15000))
                return {"id": identifier, **ready}
            return {"id": identifier}
        elif command == "app.terminate":
            identifier = self.mobile._app_id(params)
            before = self._app_status(identifier)
            self._reset_serve()
            self.mobile.simctl("terminate", identifier)
            time.sleep(0.2)
            after = self._app_status(identifier)
            return {"id": identifier, "previous_pid": before.get("pid"), "running": after["running"]}
        elif command == "app.kill":
            identifier = self.mobile._app_id(params)
            preserve = bool(params.get("preserve_state", False))
            before = self._app_status(identifier)
            if preserve:
                self._press_home_best_effort()
                time.sleep(0.5)
            self._reset_serve()
            self.mobile.simctl("terminate", identifier)
            deadline = time.monotonic() + 5.0
            after = self._app_status(identifier)
            while after["running"] and time.monotonic() < deadline:
                time.sleep(0.15)
                after = self._app_status(identifier)
            return {
                "id": identifier,
                "previous_pid": before.get("pid"),
                "running": after["running"],
                "terminated": not after["running"],
                "mode": "background_then_terminate" if preserve else "terminate",
            }
        elif command == "app.wait_ready":
            identifier = self.mobile._app_id(params)
            return self.wait_ready(
                identifier,
                timeout_ms=params.get("timeout_ms", 15000),
                require_tree=params.get("require_tree", True),
                stable_ms=params.get("stable_ms", 250),
            )
        elif command in ("app.launch", "app.restart"):
            self._pid_cache = (0.0, {})
            identifier = self.mobile._app_id(params)
            self._active_bundle_id = identifier
            if command == "app.restart":
                self._dismiss_remote_surfaces(identifier)
            else:
                self._reset_serve()
            res = self.mobile.execute(command, params)
            if params.get("wait_ready", True):
                ready = self.wait_ready(identifier, timeout_ms=params.get("timeout_ms", 15000))
                return {**res, **ready}
            return res
        else:
            return self.mobile.execute(command, params)
        return {}

    def close(self):
        if getattr(self, "xctest", None) is not None:
            try:
                self.xctest.close()
            except Exception:
                pass
        if getattr(self, "sim_bridge", None) is not None:
            try:
                self.sim_bridge.close()
            except Exception:
                pass
        self._reset_serve()
        self.mobile.close()
