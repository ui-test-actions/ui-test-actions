"""macOS Cocoa Accessibility (AXUIElement / Quartz) backend and host prompt dismissal.

Extracted from `desktop_driver.py` for modularity. All public symbols and helpers are
re-exported by `desktop_driver.py` for 100% backwards compatibility, and patchable
symbols on `desktop_driver` are resolved dynamically at call time.
"""

from collections import deque
from contextlib import nullcontext
import ctypes
import math
import platform
import re
import subprocess
import sys
import time

from semantics import parse_checked_value


# macOS roles whose click is an AXPress that changes AXValue, and how long to wait for that value to change.
MAC_CHECKABLE_ROLES = ("AXCheckBox", "AXRadioButton")
MAC_PRESS_SETTLE_S = 0.6
# AX errors meaning the press was refused before anything happened, so a coordinate click is still safe.
MAC_PRESS_NOT_PERFORMED = (-25201, -25202, -25205, -25206)  # illegal argument, invalid element, unsupported attribute/action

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


def _dd():
    return sys.modules.get("desktop_driver")


def _resolve(name, current, orig=None):
    mod = _dd()
    if mod is not None and hasattr(mod, name):
        val = getattr(mod, name)
        if orig is None or val is not orig:
            return val
    return current


def _box(x, y, width, height):
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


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
        return _box(coordinates.x, coordinates.y, dimensions.width, dimensions.height)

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
        time_mod = _resolve("time", time, _ORIG_TIME)
        checkable_roles = _resolve("MAC_CHECKABLE_ROLES", MAC_CHECKABLE_ROLES, _ORIG_MAC_CHECKABLE_ROLES)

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
                readings = self._frontmost_readings_fast()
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
            deadline = time_mod.monotonic() + 8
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
                while (queue or pending_roots) and len(nodes) < limit and time_mod.monotonic() < deadline:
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
                            clipped_bounds = _box(ix1, iy1, ix2 - ix1, iy2 - iy1)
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
                    elif role in checkable_roles:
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
        time_mod = _resolve("time", time, _ORIG_TIME)
        default_settle = _resolve("MAC_PRESS_SETTLE_S", MAC_PRESS_SETTLE_S, _ORIG_MAC_PRESS_SETTLE_S)
        not_performed = _resolve("MAC_PRESS_NOT_PERFORMED", MAC_PRESS_NOT_PERFORMED, _ORIG_MAC_PRESS_NOT_PERFORMED)

        entry = getattr(self, "_pressable", {}).get(node.get("id"))
        if entry is None:
            return None
        item, role, recorded = entry
        expected = node.get("raw_bounds") or node.get("bounds")
        settle_s = default_settle if settle_s is None else settle_s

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
            if code in not_performed:
                return None
            after = before
            deadline = time_mod.monotonic() + settle_s
            try:
                while True:
                    after = self.string(item, "AXValue", 16)
                    if after != before or time_mod.monotonic() >= deadline:
                        break
                    time_mod.sleep(0.05)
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
            regular_cache = {}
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
                if isinstance(owner_pid, int) and owner_pid > 0:
                    is_reg = regular_cache.get(owner_pid)
                    if is_reg is None:
                        is_reg = self._is_regular_app_pid(owner_pid)
                        regular_cache[owner_pid] = is_reg
                    if is_reg:
                        out.append((owner_pid, str(w.get("kCGWindowOwnerName") or "")))
            return out
        except Exception:
            return []

    _WINDOW_SHEET_CHILD_SCAN_LIMIT = 64

    def _window_has_child_sheet(self, window, wchildren=None):
        """Fallback D11 check: scan direct AXChildren for an AXSheet, stopping on the first match."""
        if wchildren is None:
            wchildren = self.value(window, "AXChildren") or ()
        if not wchildren:
            return False
        if not isinstance(wchildren, (list, tuple)):
            wchildren = tuple(wchildren)
        limit = self._WINDOW_SHEET_CHILD_SCAN_LIMIT
        if len(wchildren) > limit:
            half = limit // 2
            candidates = (*wchildren[:half], *wchildren[-half:])
        else:
            candidates = wchildren
        for child in candidates:
            if self.value(child, "AXRole") == "AXSheet":
                return True
        return False

    def windows(self, *, target_pids=None):
        time_mod = _resolve("time", time, _ORIG_TIME)
        result = []
        self.known_windows.clear()
        deadline = time_mod.monotonic() + 8
        with self.objc.autorelease_pool():
            candidate_pids = []
            seen_pids = set()
            # Include live WindowServer regular-app PIDs first so newly launched apps are never
            # missed when NSWorkspace.runningApplications() has not pumped an NSRunLoop.
            cg_wins = self._cg_normal_window_pids()
            for cg_pid, _ in cg_wins:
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
            front_pid = None
            if self._frontmost_readings_overridden():
                try:
                    front_pid = (self._frontmost_readings() or {}).get("pid")
                except Exception:
                    front_pid = None
            else:
                front_pid, _ = self._ax_focused_app_probe()
                if front_pid is None and cg_wins:
                    front_pid = cg_wins[0][0]
                if front_pid is None:
                    try:
                        ws = self.appkit.NSWorkspace.sharedWorkspace()
                        front = ws.frontmostApplication() if ws is not None else None
                        if front is not None:
                            front_pid = int(front.processIdentifier())
                    except Exception:
                        pass
            scan_pids = set()
            if front_pid is not None:
                scan_pids.add(int(front_pid))
            if target_pids:
                for tpid in target_pids:
                    if tpid is not None:
                        scan_pids.add(int(tpid))
            recent = getattr(self, "_recent_window_action_pid", None)
            if isinstance(recent, tuple) and len(recent) == 2 and time_mod.monotonic() < recent[1]:
                scan_pids.add(int(recent[0]))
            use_batch = self._can_batch_values()
            use_batch_bounds = use_batch and type(self).bounds is MacAccessibility.bounds and "bounds" not in self.__dict__
            win_attrs = ("AXRole", "AXTitle", "AXPosition", "AXSize", "AXModal", "AXSheets")
            for pid in candidate_pids:
                if time_mod.monotonic() >= deadline or len(result) >= 100:
                    break
                owner = None
                can_scan_children_for_pid = front_pid is None or pid in scan_pids
                for window in self.value(self.app(pid), "AXWindows") or ():
                    if time_mod.monotonic() >= deadline or len(result) >= 100:
                        break
                    if use_batch:
                        wvals = self.values(window, win_attrs)
                        role = wvals["AXRole"]
                        if role is not None and role != "AXWindow":
                            continue
                        sheets = wvals["AXSheets"] or ()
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
                        title = self.string(window, "AXTitle", 512)
                        wbounds = self.bounds(window)
                        modal = bool(self.value(window, "AXModal"))
                    identifier = f"mac:{pid}:{hash(window) & 0xffffffffffffffff:x}"
                    self.known_windows[identifier] = (pid, window)
                    if len(sheets) > 0:
                        has_sheet = True
                    elif not modal and can_scan_children_for_pid:
                        has_sheet = self._window_has_child_sheet(window)
                    else:
                        has_sheet = False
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
            pid = self._frontmost_pid_fast()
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

    def _frontmost_readings_overridden(self):
        return (
            "_frontmost_readings" in self.__dict__
            or type(self)._frontmost_readings is not MacAccessibility._frontmost_readings
        )

    def _ax_focused_app_probe(self):
        """Probe 1: read (pid, name) of AXFocusedApplication via live Accessibility Mach IPC."""
        ax_pid = None
        ax_name = ""
        try:
            ax_api = getattr(self, "ax", None)
            sys_fn = getattr(ax_api, "AXUIElementCreateSystemWide", None)
            pid_fn = getattr(ax_api, "AXUIElementGetPid", None)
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
        return ax_pid, ax_name

    def _frontmost_readings_fast(self):
        """Fast foreground probe: try live AXFocusedApplication first, skipping CGWindowList and NSWorkspace.

        Falls back to the full 3-probe `_frontmost_readings_inner()` only when Probe 1 returns None.
        If `_frontmost_readings` is overridden or monkeypatched on the instance or subclass, delegates
        directly to `self._frontmost_readings()` with zero arguments.
        """
        if self._frontmost_readings_overridden():
            return self._frontmost_readings()
        pool_fn = getattr(getattr(self, "objc", None), "autorelease_pool", None)
        ctx = pool_fn() if callable(pool_fn) else nullcontext()
        with ctx:
            ax_pid, ax_name = self._ax_focused_app_probe()
            if ax_pid is not None:
                return {
                    "pid": ax_pid,
                    "name": ax_name,
                    "source": "ax_focused_app",
                    "ax_focused_pid": ax_pid,
                    "ax_focused_name": ax_name,
                    "cg_top_window_pid": None,
                    "cg_top_window_name": "",
                    "nsworkspace_pid": None,
                    "nsworkspace_name": "",
                }
            if (
                "_frontmost_readings_inner" in self.__dict__
                or type(self)._frontmost_readings_inner is not MacAccessibility._frontmost_readings_inner
            ):
                return self._frontmost_readings_inner()
            return self._frontmost_readings_inner(_ax_probe=(ax_pid, ax_name))

    def _frontmost_pid_fast(self):
        readings = self._frontmost_readings_fast()
        return readings.get("pid") if isinstance(readings, dict) else None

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

    def _frontmost_readings_inner(self, *, _ax_probe=None):
        cg_pid = None
        cg_name = ""
        ws_pid = None
        ws_name = ""

        # 1. Live Accessibility server IPC (AXUIElementCreateSystemWide -> AXFocusedApplication)
        if _ax_probe is not None:
            ax_pid, ax_name = _ax_probe
        else:
            ax_pid, ax_name = self._ax_focused_app_probe()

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
        time_mod = _resolve("time", time, _ORIG_TIME)
        deadline = time_mod.monotonic() + timeout_s
        readings = self._frontmost_readings()
        while True:
            if self._is_target_frontmost(target_pid, readings):
                return True, target_pid, readings["name"], readings
            if time_mod.monotonic() >= deadline:
                return False, readings["pid"], readings["name"], readings
            time_mod.sleep(0.04)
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
        subproc = _resolve("subprocess", subprocess, _ORIG_SUBPROCESS)
        time_mod = _resolve("time", time, _ORIG_TIME)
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
                        subproc.run(["osascript", "-e", script], capture_output=True, timeout=6, check=False)
                        self._set_ax_bool(window, "AXMain", True)
                        code = self.ax.AXUIElementPerformAction(window, "AXRaise")
                        verified, front_pid, front_name, readings = self._wait_frontmost(pid, timeout_s=1.0)
                        if verified:
                            method = "system_events"
                    except (OSError, subproc.SubprocessError):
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
                            subproc.run(["open", "-a", bundle_path], capture_output=True, timeout=8, check=False)
                            self._set_ax_bool(window, "AXMain", True)
                            code = self.ax.AXUIElementPerformAction(window, "AXRaise")
                            verified, front_pid, front_name, readings = self._wait_frontmost(pid, timeout_s=1.2)
                            if verified:
                                method = "launch_services"
                        except (OSError, subproc.SubprocessError):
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
                self._recent_window_action_pid = (pid, time_mod.monotonic() + 5.0)
            else:
                self.set_dimensions(window, "AXSize", 2, _Size(params["width"], params["height"]))
                self.set_dimensions(window, "AXPosition", 1, _Point(params["x"], params["y"]))
                return {}
            if code != 0:
                raise OSError("macOS refused the window operation")
            return {}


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
    mac_ax_cls = _resolve("MacAccessibility", MacAccessibility, _ORIG_MAC_ACCESSIBILITY)
    plat = _resolve("platform", platform, _ORIG_PLATFORM)
    prompt_owners = ("usernotificationcenter", "coreservicesuiagent", "securityagent")
    if ax is not None:
        try:
            if isinstance(ax, mac_ax_cls):
                readings = ax._frontmost_readings_fast()
            elif hasattr(ax, "_frontmost_readings"):
                readings = ax._frontmost_readings()
            else:
                readings = None
            name = str((readings or {}).get("name") or "").lower()
            if any(tok in name for tok in prompt_owners) and readings.get("pid"):
                return int(readings["pid"]), True
        except Exception:
            pass
    if plat.system() != "Darwin":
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
    probe = _resolve("_probe_macos_usernotificationcenter_pid", _probe_macos_usernotificationcenter_pid, _ORIG_PROBE_UNC_PID)
    pid, _ = probe(ax=ax)
    return pid


def dismiss_macos_host_network_prompt(*, ax=None, driver=None, click_fn=None, nodes=None, fast_check=False):
    """Safely deny the macOS runner's 'Allow Python to find devices on local networks?' system prompt.

    Only acts when the macOS AX tree specifically displays a local-network prompt for Python
    with a visible 'Don't Allow' / 'Don’t Allow' button, never touching user-app dialogs.
    """
    unwrap = _resolve("_unwrap_desktop_driver", _unwrap_desktop_driver, _ORIG_UNWRAP_DESKTOP_DRIVER)
    probe = _resolve("_probe_macos_usernotificationcenter_pid", _probe_macos_usernotificationcenter_pid, _ORIG_PROBE_UNC_PID)
    find_deny = _resolve("_find_macos_host_network_prompt_deny_button", _find_macos_host_network_prompt_deny_button, _ORIG_FIND_DENY_BUTTON)
    mac_ax_cls = _resolve("MacAccessibility", MacAccessibility, _ORIG_MAC_ACCESSIBILITY)
    plat = _resolve("platform", platform, _ORIG_PLATFORM)
    time_mod = _resolve("time", time, _ORIG_TIME)

    raw_driver = unwrap(driver)
    if ax is None and raw_driver is not None:
        ax = getattr(raw_driver, "ax", None) or getattr(getattr(raw_driver, "window", None), "ax", None)
    unc_pid, quartz_probed = probe(ax) if nodes is None else (None, False)
    if nodes is None and unc_pid is None and (fast_check or (ax is None and quartz_probed)):
        return False
    ax_auto_created = False
    if nodes is None:
        ax_auto_created = ax is None
        if ax is None:
            if plat.system() != "Darwin":
                return False
            try:
                from ApplicationServices import AXIsProcessTrusted
                if not AXIsProcessTrusted():
                    return False
                ax = mac_ax_cls()
            except Exception:
                return False
        if ax_auto_created and unc_pid and unc_pid > 0:
            try:
                snap = ax.tree(limit=120, pid=unc_pid)
            except Exception:
                snap = {}
            nodes = snap.get("nodes") or []
            if find_deny(nodes) is None:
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
            if find_deny(nodes) is None and unc_pid and unc_pid > 0:
                try:
                    snap = ax.tree(limit=120, pid=unc_pid)
                    nodes = snap.get("nodes") or []
                except Exception:
                    pass
    deny_btn = find_deny(nodes)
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
        deadline = time_mod.monotonic() + 0.6
        time_mod.sleep(0.2)
        while ax is not None and time_mod.monotonic() < deadline:
            try:
                after = ax.tree(limit=60, pid=unc_pid) if (unc_pid and unc_pid > 0 and ax_auto_created) else ax.tree(limit=60)
                if find_deny(after.get("nodes") or ()) is None:
                    break
            except Exception:
                break
            time_mod.sleep(0.1)
    return clicked


_ORIG_PLATFORM = platform
_ORIG_SUBPROCESS = subprocess
_ORIG_TIME = time
_ORIG_MAC_CHECKABLE_ROLES = MAC_CHECKABLE_ROLES
_ORIG_MAC_PRESS_SETTLE_S = MAC_PRESS_SETTLE_S
_ORIG_MAC_PRESS_NOT_PERFORMED = MAC_PRESS_NOT_PERFORMED
_ORIG_MAC_ACCESSIBILITY = MacAccessibility
_ORIG_UNWRAP_DESKTOP_DRIVER = _unwrap_desktop_driver
_ORIG_FIND_DENY_BUTTON = _find_macos_host_network_prompt_deny_button
_ORIG_PROBE_UNC_PID = _probe_macos_usernotificationcenter_pid
