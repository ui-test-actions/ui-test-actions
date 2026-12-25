"""Normalized cross-platform accessibility semantics, selectors, and assertions."""

from collections import deque
from math import isfinite
import re


CANONICAL_ROLES = frozenset({
    "application", "window", "view", "group", "button", "switch", "checkbox", "radio",
    "slider", "tab", "tablist", "textbox", "scrollarea", "list", "menu", "menuitem",
    "dialog", "alert", "sheet", "popover", "image", "progress", "text", "heading",
    "link", "chip", "combobox", "toolbar", "navigationbar", "keyboard", "webview",
})

_ANDROID_CLASS_ROLES = {
    "Button": "button",
    "AppCompatButton": "button",
    "MaterialButton": "button",
    "ImageButton": "button",
    "AppCompatImageButton": "button",
    "FloatingActionButton": "button",
    "ToggleButton": "switch",
    "Switch": "switch",
    "SwitchCompat": "switch",
    "MaterialSwitch": "switch",
    "CheckBox": "checkbox",
    "AppCompatCheckBox": "checkbox",
    "MaterialCheckBox": "checkbox",
    "RadioButton": "radio",
    "AppCompatRadioButton": "radio",
    "MaterialRadioButton": "radio",
    "SeekBar": "slider",
    "AppCompatSeekBar": "slider",
    "Slider": "slider",
    "RangeSlider": "slider",
    "ProgressBar": "progress",
    "EditText": "textbox",
    "AppCompatEditText": "textbox",
    "TextInputEditText": "textbox",
    "AutoCompleteTextView": "textbox",
    "TextView": "text",
    "AppCompatTextView": "text",
    "MaterialTextView": "text",
    "ImageView": "image",
    "AppCompatImageView": "image",
    "Spinner": "combobox",
    "AppCompatSpinner": "combobox",
    "ScrollView": "scrollarea",
    "HorizontalScrollView": "scrollarea",
    "NestedScrollView": "scrollarea",
    "ListView": "list",
    "RecyclerView": "list",
    "GridView": "list",
    "TabWidget": "tablist",
    "TabLayout": "tablist",
    "TabView": "tab",
    "Toolbar": "toolbar",
    "WebView": "webview",
    "Chip": "chip",
    "AlertDialog": "alert",
    "Dialog": "dialog",
}

_IOS_ROLE_MAP = {
    "AXApplication": "application",
    "Application": "application",
    "XCUIElementTypeApplication": "application",
    "AXWindow": "window",
    "Window": "window",
    "XCUIElementTypeWindow": "window",
    "AXButton": "button",
    "Button": "button",
    "XCUIElementTypeButton": "button",
    "AXSwitch": "switch",
    "Switch": "switch",
    "XCUIElementTypeSwitch": "switch",
    "AXRadioButton": "radio",
    "RadioButton": "radio",
    "XCUIElementTypeRadioButton": "radio",
    "AXSlider": "slider",
    "Slider": "slider",
    "XCUIElementTypeSlider": "slider",
    "AXTab": "tab",
    "Tab": "tab",
    "XCUIElementTypeTab": "tab",
    "AXTabBar": "tablist",
    "AXTabGroup": "tablist",
    "TabGroup": "tablist",
    "TabBar": "tablist",
    "XCUIElementTypeTabBar": "tablist",
    "AXTextField": "textbox",
    "TextField": "textbox",
    "XCUIElementTypeTextField": "textbox",
    "AXSecureTextField": "textbox",
    "SecureTextField": "textbox",
    "XCUIElementTypeSecureTextField": "textbox",
    "AXSearchField": "textbox",
    "SearchField": "textbox",
    "XCUIElementTypeSearchField": "textbox",
    "AXTextView": "textbox",
    "TextView": "textbox",
    "AXTextArea": "textbox",
    "TextArea": "textbox",
    "XCUIElementTypeTextView": "textbox",
    "AXScrollView": "scrollarea",
    "AXScrollArea": "scrollarea",
    "ScrollArea": "scrollarea",
    "ScrollView": "scrollarea",
    "XCUIElementTypeScrollView": "scrollarea",
    "AXTable": "list",
    "Table": "list",
    "XCUIElementTypeTable": "list",
    "AXCollectionView": "list",
    "CollectionView": "list",
    "XCUIElementTypeCollectionView": "list",
    "AXMenu": "menu",
    "Menu": "menu",
    "XCUIElementTypeMenu": "menu",
    "AXMenuItem": "menuitem",
    "MenuItem": "menuitem",
    "XCUIElementTypeMenuItem": "menuitem",
    "AXAlert": "alert",
    "Alert": "alert",
    "XCUIElementTypeAlert": "alert",
    "AXSheet": "sheet",
    "Sheet": "sheet",
    "XCUIElementTypeSheet": "sheet",
    "AXPopover": "popover",
    "Popover": "popover",
    "XCUIElementTypePopover": "popover",
    "AXDialog": "dialog",
    "Dialog": "dialog",
    "XCUIElementTypeDialog": "dialog",
    "AXImage": "image",
    "Image": "image",
    "XCUIElementTypeImage": "image",
    "AXProgressIndicator": "progress",
    "ProgressIndicator": "progress",
    "ActivityIndicator": "progress",
    "XCUIElementTypeProgressIndicator": "progress",
    "XCUIElementTypeActivityIndicator": "progress",
    "AXStaticText": "text",
    "StaticText": "text",
    "XCUIElementTypeStaticText": "text",
    "AXHeading": "heading",
    "Heading": "heading",
    "AXLink": "link",
    "Link": "link",
    "XCUIElementTypeLink": "link",
    "AXToolbar": "toolbar",
    "Toolbar": "toolbar",
    "XCUIElementTypeToolbar": "toolbar",
    "AXNavigationBar": "navigationbar",
    "NavigationBar": "navigationbar",
    "XCUIElementTypeNavigationBar": "navigationbar",
    "AXKeyboard": "keyboard",
    "Keyboard": "keyboard",
    "XCUIElementTypeKeyboard": "keyboard",
    "AXWebArea": "webview",
    "WebView": "webview",
    "XCUIElementTypeWebView": "webview",
    "AXGroup": "group",
    "Group": "group",
    "XCUIElementTypeOther": "group",
}

_DESKTOP_ROLE_MAP = {
    "push button": "button",
    "toggle button": "switch",
    "check box": "checkbox",
    "radio button": "radio",
    "slider": "slider",
    "page tab": "tab",
    "page tab list": "tablist",
    "text": "textbox",
    "entry": "textbox",
    "password text": "textbox",
    "edit": "textbox",
    "document": "textbox",
    "scroll pane": "scrollarea",
    "list": "list",
    "menu": "menu",
    "menu item": "menuitem",
    "dialog": "dialog",
    "alert": "alert",
    "image": "image",
    "progress bar": "progress",
    "label": "text",
    "statictext": "text",
    "heading": "heading",
    "link": "link",
    "combo box": "combobox",
    "combobox": "combobox",
    "tool bar": "toolbar",
    "toolbar": "toolbar",
    "frame": "window",
    "window": "window",
    "application": "application",
    "panel": "group",
    "group": "group",
}

_NUMBER_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(%?)\s*$")


def parse_numeric_value(value):
    """Parse a numeric or percentage accessibility value into a float when unambiguous."""
    if type(value) in (int, float) and isfinite(value):
        return float(value)
    if not isinstance(value, str):
        return None
    match = _NUMBER_RE.fullmatch(value)
    if not match:
        return None
    number = float(match[1])
    if not isfinite(number):
        return None
    return round(number / 100.0, 6) if match[2] == "%" else number


def parse_checked_value(value, name="", traits=()):
    """Infer checked boolean only from genuine OS-provided signals; return None if unknown."""
    lower_traits = {str(t).lower() for t in (traits or ())}
    if isinstance(value, bool):
        return value
    if type(value) in (int, float) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in ("1", "true", "on", "checked", "yes"):
            return True
        if cleaned in ("0", "false", "off", "unchecked", "no"):
            return False
    if isinstance(name, str):
        cleaned_name = name.strip().lower()
        if cleaned_name in ("on", "checked"):
            return True
        if cleaned_name in ("off", "unchecked"):
            return False
    if "selected" in lower_traits:
        return True
    return None


def normalize_ios_role(raw_role, subrole="", role_description="", traits=(), value=None, name=""):
    """Normalize an iOS AX/XCUI role without indiscriminately mapping AXCheckBox to switch."""
    raw = str(raw_role or "")
    sub = str(subrole or "")
    desc = str(role_description or "").lower()
    trait_set = {str(t).lower() for t in (traits or ())}

    if raw in ("AXCheckBox", "CheckBox", "XCUIElementTypeCheckBox"):
        if (
            sub == "AXSwitch"
            or "switch" in desc
            or "toggle" in desc
            or "switch" in sub.lower()
            or ("toggle" in trait_set and (str(name).strip().lower() in ("on", "off") or str(value).strip() in ("0", "1")))
            or (str(name).strip().lower() in ("on", "off") and str(value).strip() in ("0", "1", ""))
        ):
            return "switch"
        return "checkbox"

    if raw in _IOS_ROLE_MAP:
        mapped = _IOS_ROLE_MAP[raw]
        if mapped == "group":
            if "adjustable" in trait_set or "slider" in desc:
                return "slider"
            if "switch" in desc or sub == "AXSwitch":
                return "switch"
            if "checkbox" in desc:
                return "checkbox"
            if "radio" in desc:
                return "radio"
            if "tab" in desc or "tabbar" in trait_set:
                return "tab"
            if "alert" in trait_set or "alert" in desc:
                return "alert"
            if "header" in trait_set:
                return "heading"
            if "button" in trait_set:
                return "button"
            if "searchfield" in trait_set or "textarea" in trait_set:
                return "textbox"
            if "menuitem" in trait_set:
                return "menuitem"
        if mapped == "button":
            if "switch" in desc or sub == "AXSwitch":
                return "switch"
            if "tab" in desc:
                return "tab"
            if "radio" in desc:
                return "radio"
            if "checkbox" in desc:
                return "checkbox"
        return mapped

    if "adjustable" in trait_set or "slider" in desc:
        return "slider"
    if "switch" in desc:
        return "switch"
    if "checkbox" in desc:
        return "checkbox"
    if "radio" in desc:
        return "radio"
    if "searchfield" in trait_set or "textfield" in raw.lower() or "textview" in raw.lower():
        return "textbox"
    if "header" in trait_set:
        return "heading"
    if "button" in trait_set:
        return "button"
    if "link" in trait_set:
        return "link"
    if "image" in trait_set:
        return "image"
    if "alert" in trait_set:
        return "alert"
    cleaned = raw.removeprefix("XCUIElementType").removeprefix("AX").lower()
    return cleaned or "view"


def normalize_android_role(class_name, attrs=None):
    """Normalize an Android class name + UIAutomator attributes into a canonical role."""
    attrs = attrs or {}
    short = str(class_name or "").rsplit(".", 1)[-1].rsplit("$", 1)[-1]
    if short in _ANDROID_CLASS_ROLES:
        return _ANDROID_CLASS_ROLES[short]
    lower = short.lower()
    if "switch" in lower:
        return "switch"
    if "checkbox" in lower:
        return "checkbox"
    if "radiobutton" in lower:
        return "radio"
    if "seekbar" in lower or "slider" in lower:
        return "slider"
    if "progressbar" in lower or "progressindicator" in lower:
        return "progress"
    if "edittext" in lower or "textfield" in lower:
        return "textbox"
    if "button" in lower:
        return "button"
    if "scrollview" in lower:
        return "scrollarea"
    if "recyclerview" in lower or "listview" in lower:
        return "list"
    if "tab" in lower:
        return "tab"
    if "webview" in lower:
        return "webview"
    if "imageview" in lower:
        return "image"
    if "textview" in lower:
        return "text"
    # Compose Android exposes many semantics via android.view.View with checkable/scrollable flags.
    if attrs.get("checkable") == "true":
        desc = (attrs.get("content-desc") or attrs.get("text") or "").lower()
        if "switch" in desc:
            return "switch"
        if "radio" in desc:
            return "radio"
        if "checkbox" in desc:
            return "checkbox"
        return "switch" if attrs.get("clickable") == "true" and not attrs.get("text") else "checkbox"
    if attrs.get("scrollable") == "true":
        return "scrollarea"
    return short.lower() if short else "view"


def normalize_desktop_role(raw_role):
    raw = str(raw_role or "").strip()
    lower = raw.lower()
    if lower in _DESKTOP_ROLE_MAP:
        return _DESKTOP_ROLE_MAP[lower]
    if raw.startswith("AX") and raw in _IOS_ROLE_MAP:
        return _IOS_ROLE_MAP[raw]
    cleaned = raw.removeprefix("AX").lower()
    return _DESKTOP_ROLE_MAP.get(cleaned, cleaned or "view")


def unified_label(name, text, fallback=""):
    """Compute a deterministic cross-platform visible label."""
    for candidate in (name, text, fallback):
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return ""


def supported_actions(role, properties, custom_actions=()):
    """Derive genuinely supported semantic actions from role and normalized properties."""
    actions = []
    if properties.get("clickable") or role in ("button", "switch", "checkbox", "radio", "tab", "menuitem", "link", "chip"):
        actions.append("click")
    if properties.get("checkable") or role in ("switch", "checkbox", "radio"):
        actions.append("toggle")
    if properties.get("adjustable") or role == "slider":
        actions.extend(("adjust", "increment", "decrement", "set_value"))
    if properties.get("editable") or role == "textbox":
        actions.extend(("focus", "set_value", "clear"))
    if properties.get("scrollable") or role in ("scrollarea", "list"):
        actions.extend(("scroll_forward", "scroll_backward"))
    for action in custom_actions or ():
        if isinstance(action, str) and action and action not in actions:
            actions.append(action)
    return actions


def build_index(nodes):
    """Build parent/children lookup tables for scoped selector and assertion evaluation."""
    by_id = {}
    children_by_id = {}
    for node in nodes:
        nid = node.get("id")
        if nid is not None:
            by_id[nid] = node
            if nid not in children_by_id:
                children_by_id[nid] = []
    for node in nodes:
        pid = node.get("parent_id")
        if pid is not None:
            bucket = children_by_id.get(pid)
            if bucket is not None:
                bucket.append(node)
    return by_id, children_by_id


def _role_matches(node, expected):
    if node.get("role") == expected:
        return True
    native_role = node.get("native_role")
    if native_role and native_role == expected:
        return True
    return False


def _string_fields(node, fields):
    values = []
    for field in fields:
        val = node.get(field)
        if isinstance(val, str) and val:
            values.append(val)
    return values


def match_node(node, selector, nodes_by_id=None, children_by_id=None, _depth=0):
    """Evaluate a unified cross-platform selector against a normalized accessibility node."""
    if _depth > 6:
        return False
    deferred_relational = None
    for key, expected in selector.items():
        if key == "index":
            continue
        elif key == "within" or key == "has_child":
            if deferred_relational is None:
                deferred_relational = [(key, expected)]
            else:
                deferred_relational.append((key, expected))
            continue
        elif key == "role":
            if not _role_matches(node, expected):
                return False
        elif key == "text_contains":
            val = node.get("text")
            if not (isinstance(val, str) and expected in val):
                val = node.get("name")
                if not (isinstance(val, str) and expected in val):
                    val = node.get("label")
                    if not (isinstance(val, str) and expected in val):
                        return False
        elif key == "name_contains":
            val = node.get("name")
            if not (isinstance(val, str) and expected in val):
                return False
        elif key == "label":
            if (
                node.get("label") != expected
                and node.get("name") != expected
                and node.get("text") != expected
            ) or not isinstance(expected, str) or not expected:
                if not any(candidate == expected for candidate in _string_fields(node, ("label", "name", "text"))):
                    return False
        elif key == "label_contains":
            val = node.get("label")
            if not (isinstance(val, str) and expected in val):
                val = node.get("name")
                if not (isinstance(val, str) and expected in val):
                    val = node.get("text")
                    if not (isinstance(val, str) and expected in val):
                        return False
        elif key == "value":
            val = node.get("value")
            if val is None:
                val = node.get("text", "")
            if str(val) != str(expected):
                return False
        elif key == "value_contains":
            val = node.get("value")
            if val is None:
                val = node.get("text", "")
            if str(expected) not in str(val):
                return False
        elif key in ("accessibility_id", "resource_id"):
            if expected not in (node.get("accessibility_id"), node.get("resource_id")):
                return False
        elif key == "properties":
            props = node.get("properties", {})
            for flag, want in expected.items():
                actual = props.get(flag, node.get(flag))
                if actual is not want:
                    return False
        else:
            if node.get(key) != expected:
                return False
    if deferred_relational:
        for key, expected in deferred_relational:
            if key == "within":
                if not nodes_by_id:
                    return False
                current_id = node.get("parent_id")
                seen = set()
                found = False
                while current_id is not None and current_id not in seen:
                    seen.add(current_id)
                    ancestor = nodes_by_id.get(current_id)
                    if not ancestor:
                        break
                    if match_node(ancestor, expected, nodes_by_id, children_by_id, _depth + 1):
                        found = True
                        break
                    current_id = ancestor.get("parent_id")
                if not found:
                    return False
            elif key == "has_child":
                if not children_by_id:
                    return False
                queue = deque(children_by_id.get(node.get("id"), ()))
                seen = set()
                found = False
                while queue:
                    child = queue.popleft()
                    cid = child.get("id")
                    if cid in seen:
                        continue
                    seen.add(cid)
                    if match_node(child, expected, nodes_by_id, children_by_id, _depth + 1):
                        found = True
                        break
                    queue.extend(children_by_id.get(cid, ()))
                if not found:
                    return False
    return True


def is_actionable(node, viewport=None, clip_bounds=None):
    """Determine if a node is visible, enabled, non-occluded, and within clipped bounds."""
    if node.get("enabled") is False or node.get("visible") is False or node.get("occluded") is True:
        return False
    bounds = node.get("bounds")
    if not isinstance(bounds, dict) or bounds.get("width", 0) <= 0 or bounds.get("height", 0) <= 0:
        return False
    left, top = bounds["x"], bounds["y"]
    right, bottom = bounds["x"] + bounds["width"], bounds["y"] + bounds["height"]
    if viewport:
        width, height = viewport
        if width > 0 and height > 0:
            left = max(left, 0)
            top = max(top, 0)
            right = min(right, width)
            bottom = min(bottom, height)
    if clip_bounds is not None:
        cl, ct, cr, cb = clip_bounds
        left = max(left, cl)
        top = max(top, ct)
        right = min(right, cr)
        bottom = min(bottom, cb)
    if left >= right or top >= bottom:
        return False
    return True


def classify_node_state(node, viewport=None, active_window_id=None, clip_bounds=None):
    """Classify why a node is or isn't actionable without conflating distinct causes."""
    if node is None:
        return "not_found"
    if active_window_id and node.get("window_id") and node.get("window_id") != active_window_id:
        return "other_window"
    if node.get("occluded") is True:
        return "behind_modal"
    if node.get("visible") is False:
        if node.get("offscreen") is True:
            return "offscreen"
        raw = node.get("raw_bounds")
        if isinstance(raw, dict) and raw.get("width", 0) > 0 and raw.get("height", 0) > 0:
            if clip_bounds is not None:
                cl, ct, cr, cb = clip_bounds
                if raw["x"] + raw["width"] <= cl or raw["x"] >= cr or raw["y"] + raw["height"] <= ct or raw["y"] >= cb:
                    return "offscreen"
            if viewport:
                w, h = viewport
                if w > 0 and h > 0 and (raw["x"] + raw["width"] <= 0 or raw["x"] >= w or raw["y"] + raw["height"] <= 0 or raw["y"] >= h):
                    return "offscreen"
        return "hidden"
    if node.get("enabled") is False:
        return "disabled"
    if not is_actionable(node, viewport, clip_bounds=clip_bounds):
        return "offscreen"
    return "actionable"


def evaluate_node_expectation(node, expected, nodes_by_id=None, children_by_id=None, viewport=None):
    """Check element-scoped expectations on one resolved node. Returns (ok, mismatches)."""
    mismatches = {}
    props = node.get("properties", {})
    for key, want in expected.items():
        if key == "text":
            if node.get("text") != want:
                mismatches[key] = {"expected": want, "observed": node.get("text")}
        elif key == "text_contains":
            if want not in str(node.get("text", "")):
                mismatches[key] = {"expected": want, "observed": node.get("text")}
        elif key == "label":
            actual = unified_label(node.get("label"), node.get("name"), node.get("text"))
            if want not in (actual, node.get("name"), node.get("text")):
                mismatches[key] = {"expected": want, "observed": actual}
        elif key == "label_contains":
            candidates = _string_fields(node, ("label", "name", "text"))
            if not any(want in c for c in candidates):
                mismatches[key] = {"expected": want, "observed": candidates}
        elif key == "value":
            actual = node.get("value") if node.get("value") is not None else node.get("text")
            if str(actual) != str(want):
                mismatches[key] = {"expected": want, "observed": actual}
        elif key == "value_contains":
            actual = node.get("value") if node.get("value") is not None else node.get("text")
            if str(want) not in str(actual or ""):
                mismatches[key] = {"expected": want, "observed": actual}
        elif key == "numeric_value":
            actual = node.get("numeric_value")
            if actual is None:
                actual = parse_numeric_value(node.get("value") or node.get("text"))
            tolerance = expected.get("tolerance", 1e-3)
            if actual is None or abs(actual - float(want)) > float(tolerance):
                mismatches[key] = {"expected": want, "observed": actual}
        elif key == "tolerance":
            continue
        elif key == "min_value":
            actual = node.get("numeric_value")
            if actual is None:
                actual = parse_numeric_value(node.get("value") or node.get("text"))
            if actual is None or actual < float(want):
                mismatches[key] = {"expected": f">= {want}", "observed": actual}
        elif key == "max_value":
            actual = node.get("numeric_value")
            if actual is None:
                actual = parse_numeric_value(node.get("value") or node.get("text"))
            if actual is None or actual > float(want):
                mismatches[key] = {"expected": f"<= {want}", "observed": actual}
        elif key in ("enabled", "visible"):
            if node.get(key) is not want:
                mismatches[key] = {"expected": want, "observed": node.get(key)}
        elif key == "actionable":
            actual = is_actionable(node, viewport)
            if actual is not want:
                mismatches[key] = {"expected": want, "observed": actual}
        elif key in ("checked", "selected", "focused", "checkable", "editable", "scrollable", "adjustable", "expanded"):
            actual = props.get(key, node.get(key))
            if actual is not want:
                mismatches[key] = {"expected": want, "observed": actual}
        elif key in ("window_id", "owner_app", "role", "resource_id", "accessibility_id"):
            if key == "role":
                ok = _role_matches(node, want)
            elif key in ("accessibility_id", "resource_id"):
                ok = want in (node.get("accessibility_id"), node.get("resource_id"))
            else:
                ok = node.get(key) == want
            if not ok:
                mismatches[key] = {"expected": want, "observed": node.get(key)}
        elif key == "parent_selector":
            parent = nodes_by_id.get(node.get("parent_id")) if nodes_by_id else None
            if not parent or not match_node(parent, want, nodes_by_id, children_by_id):
                mismatches[key] = {"expected": want, "observed": parent.get("id") if parent else None}
        elif key == "child_selector":
            children = children_by_id.get(node.get("id"), ()) if children_by_id else ()
            if not any(match_node(child, want, nodes_by_id, children_by_id) for child in children):
                mismatches[key] = {"expected": want, "observed": [c.get("id") for c in children]}
    return (not mismatches), mismatches


def annotate_modal_occlusion(nodes, windows=None):
    """Mark nodes belonging to windows underneath an active modal/alert/popover as occluded."""
    if not windows:
        # Infer modal occlusion from in-tree alert/popover/sheet containers if no window list provided.
        modal_roots = {
            node["id"] for node in nodes
            if node.get("role") in ("alert", "dialog", "popover", "sheet")
            or node.get("properties", {}).get("modal") is True
        }
        if not modal_roots:
            return nodes
        by_id, _ = build_index(nodes)
        for node in nodes:
            if node["id"] in modal_roots:
                node["occluded"] = False
                continue
            cur = node.get("parent_id")
            in_modal = False
            seen = set()
            while cur and cur not in seen:
                seen.add(cur)
                if cur in modal_roots:
                    in_modal = True
                    break
                cur = by_id.get(cur, {}).get("parent_id")
            if not in_modal and node.get("role") not in ("application", "window"):
                node["occluded"] = True
        return nodes

    modal_windows = [w for w in windows if w.get("modal")]
    if not modal_windows:
        return nodes
    top_modal = max(modal_windows, key=lambda w: w.get("z_order", 0))
    top_z = top_modal.get("z_order", 0)
    z_by_id = {w["id"]: w.get("z_order", 0) for w in windows if "id" in w}
    for node in nodes:
        wid = node.get("window_id")
        if wid and wid in z_by_id and z_by_id[wid] < top_z:
            node["occluded"] = True
    return nodes
