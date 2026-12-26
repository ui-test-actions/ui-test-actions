"""Versioned command schemas, structured errors, and validation for agent clients."""

import math
import re
from urllib.parse import urlsplit


def public_error_code(value):
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", value):
        return value
    return "runner_error"


class CommandError(ValueError):
    def __init__(self, code, message, status=400, *, details=None, retryable=None, retry_after_ms=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details
        self.retryable = retryable
        self.retry_after_ms = retry_after_ms


def obj(required=(), **properties):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def integer(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}


def number(low, high):
    return {"type": "number", "minimum": low, "maximum": high}


def string(limit, minimum=1, pattern=None):
    schema = {"type": "string", "minLength": minimum, "maxLength": limit}
    if pattern:
        schema["pattern"] = pattern
    return schema


def choice(*values):
    return {"type": "string", "enum": list(values)}


BOOLEAN = {"type": "boolean"}
COORD = integer(0, 16383)
SIZE = integer(1, 16384)
XY = {"x": COORD, "y": COORD}
END = {"end_x": COORD, "end_y": COORD}
TIME = integer(0, 5000)
TEXT = string(8192, 0)
IDENTIFIER = string(256)
BUTTON = choice("left", "middle", "right")
RECT = obj(("x", "y", "width", "height"), **XY, width=SIZE, height=SIZE)
ELEMENT_FLAGS = obj(**{flag: BOOLEAN for flag in (
    "focused", "selected", "checked", "editable", "checkable", "clickable",
    "scrollable", "password", "adjustable", "expanded", "modal",
)})


def _selector_schema(depth=0):
    props = {
        "id": IDENTIFIER,
        "role": IDENTIFIER,
        "name": string(512),
        "name_contains": string(512),
        "text": string(512),
        "text_contains": string(512),
        "label": string(512),
        "label_contains": string(512),
        "value": string(512, 0),
        "value_contains": string(512),
        "resource_id": IDENTIFIER,
        "accessibility_id": IDENTIFIER,
        "window_id": IDENTIFIER,
        "owner_app": string(255),
        "enabled": BOOLEAN,
        "visible": BOOLEAN,
        "index": integer(0, 2499),
        "properties": ELEMENT_FLAGS,
    }
    if depth > 0:
        nested = _selector_schema(depth - 1)
        props["within"] = nested
        props["has_child"] = nested
    return obj(**props)


SELECTOR = _selector_schema(depth=2)
SIMPLE_SELECTOR = _selector_schema(depth=0)

ELEMENT_EXPECTATION = obj(
    text=string(2048, 0),
    text_contains=string(512),
    label=string(512),
    label_contains=string(512),
    value=string(2048, 0),
    value_contains=string(512),
    numeric_value=number(-1e9, 1e9),
    tolerance=number(0.0, 1e6),
    min_value=number(-1e9, 1e9),
    max_value=number(-1e9, 1e9),
    enabled=BOOLEAN,
    visible=BOOLEAN,
    actionable=BOOLEAN,
    checked=BOOLEAN,
    selected=BOOLEAN,
    focused=BOOLEAN,
    checkable=BOOLEAN,
    editable=BOOLEAN,
    scrollable=BOOLEAN,
    adjustable=BOOLEAN,
    expanded=BOOLEAN,
    role=IDENTIFIER,
    resource_id=IDENTIFIER,
    accessibility_id=IDENTIFIER,
    window_id=IDENTIFIER,
    owner_app=string(255),
    parent_selector=SIMPLE_SELECTOR,
    child_selector=SIMPLE_SELECTOR,
)

ASSERT_STATE = choice(
    "present", "absent", "visible", "hidden", "enabled", "disabled",
    "actionable", "focused", "checked", "unchecked", "selected", "unselected",
)

REQUEST_ID = string(64, 1, r"^[a-zA-Z0-9_.:-]+$")
APP_ID = string(255, 1, r"^[a-zA-Z0-9_.-]+$")
LOCALE = string(35, 0, r"^(?:[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*)?$")
SCOPE = choice("active", "all", "app", "system")
DIRECTION = choice("up", "down", "left", "right")
ORIENTATION = choice("portrait", "landscape", "reverse_portrait", "reverse_landscape", "auto", "current")
TEXT_METHOD = choice("auto", "native", "clipboard")

FILE_NAME = string(100, 1, r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")

NETWORK_PROFILE = obj(delay_ms=integer(0, 5000), jitter_ms=integer(0, 1000),
                      loss_percent=integer(0, 100), rate_kbit=integer(0, 100000),
                      offline=BOOLEAN, seconds=integer(1, 180), seed=integer(0, 2147483647))

TOUCH_POINT = obj(("x", "y", "duration_ms"), **XY, duration_ms=TIME)
PATH_POINT = obj(("x", "y"), **XY)
TRACK = {"type": "array", "minItems": 2, "maxItems": 24, "items": TOUCH_POINT}

ELEMENT_REF = string(32, 2, r"^@?e\d+(?:-s\d+)?$")
SETTLE_MODE = choice("off", "fast", "normal", "strict", "target")
OBSERVATION_FORMAT = choice("full", "compact", "summary")

POST_ACTION_FIELDS = {
    "settle": SETTLE_MODE,
    "settle_quiet_ms": integer(50, 3000),
    "settle_timeout_ms": integer(100, 30000),
    "return_diff": BOOLEAN,
    "return_snapshot": choice("none", "compact", "summary", "full"),
}

ELEMENT_TARGET_FIELDS = {
    "id": IDENTIFIER,
    "snapshot_id": IDENTIFIER,
    "ref": ELEMENT_REF,
    "selector": SELECTOR,
    "index": integer(0, 2499),
}

COMMANDS = {
    # Pointer & gestures
    "pointer.pinch": obj(("x", "y", "end_x", "end_y"), **XY, **END, duration_ms=TIME, **POST_ACTION_FIELDS),
    "pointer.gesture": obj(("tracks",), tracks={"type": "array", "minItems": 1, "maxItems": 5, "items": TRACK},
                           **POST_ACTION_FIELDS),
    "pointer.move": obj(("x", "y"), **XY, duration_ms=TIME),
    "pointer.click": obj(("x", "y"), **XY, button=BUTTON, count=integer(1, 3), hold_ms=TIME,
                         interval_ms=integer(10, 500), **POST_ACTION_FIELDS),
    "pointer.double_tap": obj(("x", "y"), **XY, interval_ms=integer(10, 400), hold_ms=integer(0, 300),
                              **POST_ACTION_FIELDS),
    "pointer.long_press": obj(("x", "y"), **XY, duration_ms=integer(100, 5000), **POST_ACTION_FIELDS),
    "pointer.drag": obj(("x", "y", "end_x", "end_y"), **XY, **END, button=BUTTON, duration_ms=TIME,
                        steps=integer(1, 200), hold_ms=TIME, end_hold_ms=TIME,
                        points={"type": "array", "minItems": 2, "maxItems": 100, "items": PATH_POINT},
                        **POST_ACTION_FIELDS),
    "pointer.swipe": obj(("x", "y", "end_x", "end_y"), **XY, **END, duration_ms=integer(50, 5000),
                         steps=integer(1, 200), **POST_ACTION_FIELDS),
    "pointer.scroll": obj(("x", "y"), **XY, dx=integer(-30, 30), dy=integer(-30, 30), **POST_ACTION_FIELDS),

    # Keyboard & text
    "keyboard.press": obj(("keys",), keys={"type": "array", "minItems": 1, "maxItems": 5,
                                          "items": string(24, 1, r"^[a-zA-Z0-9_+-]+$")},
                          **POST_ACTION_FIELDS),
    "keyboard.dismiss": obj(**POST_ACTION_FIELDS),
    "keyboard.visible": obj(),
    "text.insert": obj(("text",), text=TEXT, replace=BOOLEAN, method=TEXT_METHOD,
                       verify_focus=BOOLEAN, verify_text=BOOLEAN, **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "text.replace": obj(("text",), text=TEXT, method=TEXT_METHOD, verify_focus=BOOLEAN, verify_text=BOOLEAN,
                        **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "text.clear": obj(verify_text=BOOLEAN, **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "clipboard.get": obj(),
    "clipboard.set": obj(("text",), text=TEXT),

    # File exchange
    "files.list": obj(),
    "files.stage": obj(("name", "base64"), name=FILE_NAME, base64=string(44000, 0)),
    "files.read": obj(("name",), name=FILE_NAME),

    # Desktop & unified windows / overlays / alerts
    "windows.list": obj(),
    "windows.focus": obj(("id",), id=IDENTIFIER),
    "windows.move_resize": obj(("id", "x", "y", "width", "height"), id=IDENTIFIER,
                               x=integer(-16384, 16383), y=integer(-16384, 16383), width=SIZE, height=SIZE),
    "windows.close": obj(("id",), id=IDENTIFIER),
    "ui.windows": obj(),
    "ui.target": obj(window_id=IDENTIFIER, owner_app=string(255), scope=SCOPE),
    "ui.active_window": obj(),
    "ui.active_application": obj(),
    "ui.settle": obj(mode=SETTLE_MODE, quiet_ms=integer(50, 5000), timeout_ms=integer(100, 30000),
                     target_selector=SELECTOR,
                     return_format=choice("none", "compact", "summary", "diff", "full")),
    "alert.present": obj(),
    "alert.accept": obj(label=string(256), timeout_ms=integer(100, 15000), **POST_ACTION_FIELDS),
    "alert.deny": obj(label=string(256), timeout_ms=integer(100, 15000), **POST_ACTION_FIELDS),
    "alert.dismiss": obj(timeout_ms=integer(100, 15000), **POST_ACTION_FIELDS),

    # Accessibility tree, diffs & element control / assertions / scrolling
    "tree.snapshot": obj(
        limit=integer(1, 2500), window_id=IDENTIFIER, scope=SCOPE, include_hidden=BOOLEAN,
        format=OBSERVATION_FORMAT, interactive_only=BOOLEAN, visible_only=BOOLEAN,
        max_depth=integer(1, 64), scope_selector=SELECTOR,
        properties={"type": "array", "minItems": 1, "maxItems": 32, "items": IDENTIFIER},
        max_text_len=integer(16, 2048), ref_all=BOOLEAN, force_refresh=BOOLEAN,
        wait_idle_ms=integer(0, 5000),
    ),
    "tree.diff": obj(
        from_generation=integer(1, 2147483647), from_snapshot_id=IDENTIFIER,
        format=OBSERVATION_FORMAT, bounds_tolerance=integer(0, 50),
        full_recovery_ratio=number(0.1, 1.0), force_refresh=BOOLEAN,
        window_id=IDENTIFIER, scope=SCOPE, include_hidden=BOOLEAN,
    ),
    "element.find": obj(("selector",), selector=SELECTOR, window_id=IDENTIFIER, scope=SCOPE, include_hidden=BOOLEAN),
    "element.click": obj(button=BUTTON, count=integer(1, 3), hold_ms=TIME, interval_ms=integer(10, 500),
                         **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.toggle": obj(target_state=BOOLEAN, **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.adjust": obj(value=number(-1e9, 1e9), percent=number(0.0, 100.0),
                          direction=choice("increment", "decrement"), steps=integer(1, 50),
                          **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.set_value": obj(("value",), value=TEXT, replace=BOOLEAN, **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.focus": obj(**ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.perform_action": obj(("action",), action=string(128), args={"type": "object"},
                                  **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.assert": obj(selector=SELECTOR, id=IDENTIFIER, snapshot_id=IDENTIFIER, ref=ELEMENT_REF,
                          index=integer(0, 2499), state=ASSERT_STATE, expected=ELEMENT_EXPECTATION),
    "element.wait": obj(selector=SELECTOR, id=IDENTIFIER, snapshot_id=IDENTIFIER, ref=ELEMENT_REF,
                        index=integer(0, 2499), state=ASSERT_STATE, expected=ELEMENT_EXPECTATION,
                        timeout_ms=integer(100, 30000), interval_ms=integer(50, 2000)),
    "element.scroll": obj(("direction",), direction=DIRECTION, distance=number(0.05, 1.0),
                          duration_ms=integer(100, 3000), **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),
    "element.scroll_into_view": obj(("selector",), selector=SELECTOR, container_selector=SELECTOR,
                                    direction=choice("auto", "down", "up", "left", "right"),
                                    max_scrolls=integer(1, 30), step_distance=number(0.1, 0.95)),
    "element.scroll_to_start": obj(direction=choice("vertical", "horizontal"), max_scrolls=integer(1, 30),
                                   **ELEMENT_TARGET_FIELDS),
    "element.scroll_to_end": obj(direction=choice("vertical", "horizontal"), max_scrolls=integer(1, 30),
                                 **ELEMENT_TARGET_FIELDS),
    "element.drag": obj(target_id=IDENTIFIER, target_selector=SELECTOR, target_ref=ELEMENT_REF,
                        dx=integer(-16383, 16383), dy=integer(-16383, 16383),
                        end_x=COORD, end_y=COORD, duration_ms=TIME, steps=integer(1, 200), hold_ms=TIME,
                        **ELEMENT_TARGET_FIELDS, **POST_ACTION_FIELDS),

    # Screenshots, visual, recording, tracing, performance, network, diagnostics
    "screenshot.capture": obj(wait_stable_ms=integer(0, 5000), timeout_ms=integer(100, 15000),
                              threshold=integer(0, 255), region=RECT, bind_snapshot=BOOLEAN,
                              include_base64=BOOLEAN),
    "recording.start": obj(duration_seconds=integer(2, 30)),
    "recording.stop": obj(),
    "trace.start": obj(capture_text=BOOLEAN),
    "trace.stop": obj(),
    "performance.observations": obj(),
    "network.profile.get": obj(),
    "network.profile.set": NETWORK_PROFILE,
    "network.profile.reset": obj(),
    "diagnostics.sources": obj(),
    "diagnostics.events": obj(("source",), source=string(64, 1, r"^[a-z][a-z0-9_.-]*$")),
    "visual.sample": obj(region=RECT),
    "visual.wait": obj(("baseline",), baseline=IDENTIFIER, condition=choice("changed", "stable"),
                       threshold=integer(1, 255), timeout_ms=integer(100, 30000)),

    # App lifecycle & environment
    "app.status": obj(("id",), id=APP_ID),
    "app.metrics": obj(("id",), id=APP_ID),
    "app.environment.capabilities": obj(),
    "app.locale.set": obj(("id", "locale"), id=APP_ID, locale=LOCALE),
    "app.permission.set": obj(("id", "permission", "state"), id=APP_ID,
                              permission=string(30, 1, r"^[a-z_]+$"), state=choice("granted", "denied", "reset")),
    "app.launch": obj(("id",), id=APP_ID, wait_ready=BOOLEAN, timeout_ms=integer(500, 60000)),
    "app.close": obj(("id",), id=APP_ID),
    "app.restart": obj(("id",), id=APP_ID, wait_ready=BOOLEAN, timeout_ms=integer(500, 60000)),
    "app.wait_ready": obj(("id",), id=APP_ID, timeout_ms=integer(500, 60000), require_tree=BOOLEAN,
                          stable_ms=integer(0, 5000)),
    "app.background": obj(("id",), id=APP_ID),
    "app.foreground": obj(("id",), id=APP_ID, wait_ready=BOOLEAN, timeout_ms=integer(500, 60000)),
    "app.suspend": obj(("id",), id=APP_ID),
    "app.resume": obj(("id",), id=APP_ID, wait_ready=BOOLEAN, timeout_ms=integer(500, 60000)),
    "app.terminate": obj(("id",), id=APP_ID),
    "app.kill": obj(("id",), id=APP_ID, preserve_state=BOOLEAN),
    "app.reset": obj(("id",), id=APP_ID),
    "app.uninstall": obj(("id",), id=APP_ID),
    "app.install": obj(("id",), id=APP_ID, timeout_s=number(30, 1800)),
    "app.deeplink": obj(("url",), id=APP_ID, url=string(4096)),

    # Device metadata, discovery, physical connectivity, orientation & isolation
    "device.info": obj(),
    "device.list": obj(platform=choice("android", "ios", "all"), probe=BOOLEAN),
    "device.readiness": obj(device_id=IDENTIFIER),
    "device.connect": obj(("address",), address=string(256)),
    "device.pair": obj(("address", "code"), address=string(256), code=string(32)),
    "device.reconnect": obj(device_id=IDENTIFIER),
    "device.reserve": obj(device_key=IDENTIFIER, agent_id=IDENTIFIER,
                          ttl_ms=integer(5000, 3600000), wait_ms=integer(0, 60000)),
    "device.heartbeat": obj(device_key=IDENTIFIER, lease_id=IDENTIFIER, fence_token=integer(1, 2147483647)),
    "device.release": obj(device_key=IDENTIFIER, lease_id=IDENTIFIER, fence_token=integer(1, 2147483647)),
    "device.transfer": obj(("to_agent_id",), device_key=IDENTIFIER, from_lease_id=IDENTIFIER,
                           to_agent_id=IDENTIFIER, to_session_id=IDENTIFIER,
                           ttl_ms=integer(5000, 3600000)),
    "device.reservations": obj(),
    "takeover.start": obj(reason=string(512), ttl_ms=integer(5000, 3600000),
                          drain_timeout_ms=integer(100, 30000)),
    "takeover.release": obj(hold_id=IDENTIFIER),
    "takeover.status": obj(),
    "device.rotate": obj(("direction",), direction=choice("left", "right"), wait_settled_ms=integer(0, 10000)),
    "device.orientation": obj(("orientation",), orientation=ORIENTATION, wait_settled_ms=integer(0, 10000)),
    "device.configure": obj(appearance=choice("light", "dark"), font_scale=number(0.5, 3.0), orientation=ORIENTATION),
    "device.biometric": obj(("action",), action=choice("enroll", "unenroll", "match", "reject", "non_match"),
                            biometry=choice("face", "touch")),
}

OPERATION = obj(("command",), command=string(64), params={"type": "object"}, step_id=REQUEST_ID)
OPERATION_REQUEST = obj(("command",), request_id=REQUEST_ID, command=string(64), params={"type": "object"})
BATCH_REQUEST = obj(
    ("steps",),
    request_id=REQUEST_ID,
    policy=choice("stop_on_error", "continue_on_error"),
    timeout_ms=integer(1000, 180000),
    steps={"type": "array", "minItems": 1, "maxItems": 64, "items": OPERATION},
)


def _selector_has_criteria(selector):
    non_meta = set(selector) - {"properties", "index"}
    return bool(non_meta or selector.get("properties"))


def validate(value, schema, label):
    kind = schema["type"]
    if kind == "object" and type(value) is dict:
        fields = schema.get("properties")
        if fields is None:
            return
        missing = [field for field in schema["required"] if field not in value]
        if missing:
            raise CommandError("invalid_arguments", f"{label} is missing required field '{missing[0]}'.",
                               details={"field": f"{label}.{missing[0]}", "reason": "missing_required"})
        if value.keys() - fields.keys():
            raise CommandError("invalid_arguments", f"{label} contains an unknown field.",
                               details={"field": label, "reason": "unknown_field"})
        for key, item in value.items():
            validate(item, fields[key], f"{label}.{key}")
    elif kind == "array" and type(value) is list:
        if not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise CommandError("invalid_arguments", f"{label} has an invalid number of items.",
                               details={"field": label, "reason": "invalid_length",
                                        "min": schema["minItems"], "max": schema["maxItems"]})
        for idx, item in enumerate(value):
            validate(item, schema["items"], f"{label}[{idx}]")
    elif kind == "integer" and type(value) is int:
        if not schema["minimum"] <= value <= schema["maximum"]:
            raise CommandError("invalid_arguments", f"{label} is out of range ({schema['minimum']}..{schema['maximum']}).",
                               details={"field": label, "reason": "out_of_range",
                                        "min": schema["minimum"], "max": schema["maximum"]})
    elif kind == "number" and type(value) in (int, float):
        if (type(value) is float and not math.isfinite(value)) or not schema["minimum"] <= value <= schema["maximum"]:
            raise CommandError("invalid_arguments", f"{label} is out of range ({schema['minimum']}..{schema['maximum']}).",
                               details={"field": label, "reason": "out_of_range",
                                        "min": schema["minimum"], "max": schema["maximum"]})
    elif kind == "string" and type(value) is str:
        if "enum" in schema and value not in schema["enum"]:
            raise CommandError("invalid_arguments", f"{label} is not an allowed value.",
                               details={"field": label, "reason": "invalid_enum", "allowed": schema["enum"]})
        if "minLength" in schema and not schema["minLength"] <= len(value) <= schema["maxLength"]:
            raise CommandError("invalid_arguments", f"{label} has an invalid length.",
                               details={"field": label, "reason": "invalid_length",
                                        "min": schema["minLength"], "max": schema["maxLength"]})
        if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise CommandError("invalid_arguments", f"{label} contains an invalid Unicode character.",
                               details={"field": label, "reason": "invalid_unicode"})
        if "pattern" in schema and not re.fullmatch(schema["pattern"], value):
            raise CommandError("invalid_arguments", f"{label} has an invalid format.",
                               details={"field": label, "reason": "invalid_pattern"})
    elif kind != "boolean" or type(value) is not bool:
        raise CommandError("invalid_arguments", f"{label} must be a JSON {kind}.",
                           details={"field": label, "reason": "wrong_type", "expected": kind})


def validate_operation(operation, commands):
    command = operation["command"]
    if command not in COMMANDS:
        raise CommandError("unknown_command", "The command is not defined.", 404,
                           details={"command": command})
    if command not in commands:
        raise CommandError("unsupported_command", "The active driver does not provide this command.", 422,
                           details={"command": command})
    params = operation.get("params", {})
    validate(params, COMMANDS[command], "params")
    for sel_key in ("selector", "container_selector", "target_selector"):
        if sel_key in params and not _selector_has_criteria(params[sel_key]):
            raise CommandError("invalid_arguments", "Provide at least one selector property.",
                               details={"field": f"params.{sel_key}", "reason": "empty_selector"})
    if command in ("text.insert", "text.replace", "text.clear",
                   "element.scroll", "element.scroll_to_start", "element.scroll_to_end"):
        if ("id" in params) != ("snapshot_id" in params):
            raise CommandError("invalid_arguments", "Provide both id and snapshot_id when targeting by reference.",
                               details={"field": "params.id", "reason": "incomplete_reference"})
    if command in ("element.click", "element.toggle", "element.adjust", "element.set_value",
                   "element.focus", "element.perform_action", "element.drag"):
        has_pair = "id" in params or "snapshot_id" in params
        if has_pair and not ("id" in params and "snapshot_id" in params):
            raise CommandError("invalid_arguments", "Provide both id and snapshot_id when targeting by reference.",
                               details={"field": "params.id", "reason": "incomplete_reference"})
        if not has_pair and "selector" not in params and "ref" not in params:
            raise CommandError("invalid_arguments", "Provide selector, ref (@eN), or id + snapshot_id.",
                               details={"field": "params.selector", "reason": "missing_target"})
    if command in ("element.assert", "element.wait"):
        has_pair = "id" in params or "snapshot_id" in params
        if has_pair and not ("id" in params and "snapshot_id" in params):
            raise CommandError("invalid_arguments", "Provide both id and snapshot_id when targeting by reference.",
                               details={"field": "params.id", "reason": "incomplete_reference"})
        if not has_pair and "selector" not in params and "ref" not in params:
            raise CommandError("invalid_arguments", "Provide selector, ref (@eN), or id + snapshot_id.",
                               details={"field": "params.selector", "reason": "missing_target"})
        if "state" not in params and "expected" not in params:
            raise CommandError("invalid_arguments", "Provide state or expected for element assertion.",
                               details={"field": "params.state", "reason": "missing_condition"})
    if command == "element.adjust":
        if not any(k in params for k in ("value", "percent", "direction")):
            raise CommandError("invalid_arguments", "Provide value, percent, or direction for element.adjust.",
                               details={"field": "params.value", "reason": "missing_adjustment"})
    if command == "element.drag":
        has_target = "target_id" in params or "target_selector" in params or "target_ref" in params
        has_end = "end_x" in params or "end_y" in params
        has_delta = "dx" in params or "dy" in params
        if has_end and not ("end_x" in params and "end_y" in params):
            raise CommandError("invalid_arguments", "Provide both end_x and end_y.",
                               details={"field": "params.end_x", "reason": "incomplete_coordinates"})
        if not (has_target or has_end or has_delta):
            raise CommandError("invalid_arguments", "Provide target, end_x/end_y, or dx/dy for element.drag.",
                               details={"field": "params.dx", "reason": "missing_destination"})
    if command == "pointer.scroll" and not (params.get("dx") or params.get("dy")):
        raise CommandError("invalid_arguments", "Provide a nonzero scroll amount.",
                           details={"field": "params.dy", "reason": "zero_scroll"})
    if command == "app.deeplink":
        try:
            uri = urlsplit(params["url"])
        except ValueError:
            raise CommandError("invalid_arguments", "Provide a valid deep link.",
                               details={"field": "params.url", "reason": "malformed_url"}) from None
        if uri.scheme in ("", "file", "data", "javascript", "intent", "about") or any(
            ord(char) <= 32 or ord(char) == 127 for char in params["url"]
        ):
            raise CommandError("invalid_arguments", "Provide a supported application deep link.",
                               details={"field": "params.url", "reason": "disallowed_scheme"})
    return command, params
