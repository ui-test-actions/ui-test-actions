"""Optional loopback Appium adapter. Only typed automation routes reach Appium."""

import base64
import binascii
import http.client
import json
from math import isfinite
from pathlib import Path
import re
from struct import unpack
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from semantics import (
    annotate_modal_occlusion,
    normalize_android_role,
    normalize_ios_role,
    parse_checked_value,
    parse_numeric_value,
    supported_actions,
    unified_label,
)


MAX_DRIVER_RESPONSE = 16 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"
SESSION = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


class WebDriverConnection:
    def __init__(self, endpoint):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1")
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path.rstrip("/") not in ("", "/wd/hub")
            or parsed.port is None or not 1024 <= parsed.port <= 65535
        ):
            raise ValueError("Appium must be configured on an explicit loopback HTTP address and port.")
        self.host, self.port, self.path = parsed.hostname, parsed.port, parsed.path.rstrip("/")

    def request(self, method, path, payload=None, timeout=20):
        connection = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            content = json.dumps(payload).encode() if payload is not None else None
            connection.request(method, self.path + path, body=content, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            data = response.read(MAX_DRIVER_RESPONSE + 1)
        except http.client.HTTPException:
            raise RuntimeError("Appium did not return a complete response.") from None
        finally:
            connection.close()
        if len(data) > MAX_DRIVER_RESPONSE or response.status >= 300:
            raise RuntimeError(f"Appium request failed (HTTP {response.status}).")
        try:
            decoded = json.loads(data)
            value = decoded["value"]
        except (ValueError, KeyError, TypeError):
            raise RuntimeError("Appium did not return a valid WebDriver response.") from None
        if isinstance(value, dict) and value.get("error"):
            raise RuntimeError("Appium rejected the operation.")
        return value


def _bool_attr(attr, key):
    if key not in attr:
        return None
    val = str(attr[key]).strip().lower()
    if val in ("true", "1"):
        return True
    if val in ("false", "0"):
        return False
    return None


def parse_source(source, scale, *, viewport=None):
    if not isinstance(source, str) or len(source) > 4_000_000 or "<!" in source:
        raise RuntimeError("Appium returned invalid or oversized XML.")
    try:
        root = ET.fromstring(source)
    except ET.ParseError:
        raise RuntimeError("Appium returned invalid page source XML.") from None
    flat = []
    pending = [(root, "0", None)]
    while pending and len(flat) < 2500:
        item, identifier, parent = pending.pop()
        attr = item.attrib
        raw_role = attr.get("type") or attr.get("class") or item.tag
        is_ios = raw_role.startswith("XCUIElementType") or "accessible" in attr
        secure = "SecureTextField" in raw_role or _bool_attr(attr, "password") is True

        raw_name = attr.get("label") or attr.get("content-desc") or attr.get("name") or ""
        raw_text = attr.get("value") or attr.get("text") or ""
        name = "" if secure else raw_name[:512]
        text = "" if secure else raw_text[:2048]
        raw_value = None if secure else (attr.get("value") if "value" in attr else None)

        if is_ios:
            role = normalize_ios_role(raw_role, value=raw_value, name=name)
        else:
            role = normalize_android_role(raw_role, attr)

        visible = attr.get("visible", attr.get("displayed", "true")) == "true"
        enabled = attr.get("enabled", "true") == "true"

        properties = {"password": secure}
        for flag in ("clickable", "scrollable", "focused", "checkable", "checked", "selected", "focusable"):
            parsed_flag = _bool_attr(attr, flag)
            if parsed_flag is not None:
                properties[flag] = parsed_flag
        if role == "textbox" or "EditText" in raw_role or "TextField" in raw_role:
            properties["editable"] = True
        if role == "slider":
            properties["adjustable"] = True
        if role in ("switch", "checkbox", "radio"):
            properties.setdefault("checkable", True)
            if "checked" not in properties and not secure:
                inferred = parse_checked_value(raw_value if raw_value is not None else text, name)
                if inferred is not None:
                    properties["checked"] = inferred
        if role in ("alert", "dialog", "popover", "sheet"):
            properties["modal"] = True

        label = "" if secure else unified_label(name, text, attr.get("hint", ""))
        node = {
            "id": identifier,
            "parent_id": parent,
            "role": role,
            "native_role": raw_role,
            "name": name,
            "label": label[:512],
            "text": text,
            "visible": visible,
            "enabled": enabled,
            "properties": properties,
            "actions": supported_actions(role, properties),
        }
        if raw_value is not None and not secure:
            node["value"] = raw_value[:2048]
            num = parse_numeric_value(raw_value)
            if num is not None:
                node["numeric_value"] = num
        elif text and role in ("slider", "progress") and not secure:
            num = parse_numeric_value(text)
            if num is not None:
                node["value"] = text
                node["numeric_value"] = num

        res_id = attr.get("resource-id") or (attr.get("name") if is_ios and attr.get("name") != attr.get("label") else "")
        if res_id and not secure:
            node["resource_id"] = res_id[:256]
            node["accessibility_id"] = res_id[:256]
        if attr.get("package"):
            node["owner_app"] = attr["package"][:256]
        if not secure:
            native = {k: v for k, v in attr.items() if k in (
                "class", "type", "package", "resource-id", "content-desc", "hint",
                "long-clickable", "bounds", "index", "accessible",
            ) and v}
            if native:
                node["native"] = native

        bounds = BOUNDS.fullmatch(attr.get("bounds", ""))
        if bounds:
            x, y, right, bottom = map(int, bounds.groups())
            width, height = right - x, bottom - y
        else:
            try:
                x, y, width, height = (float(attr.get(field, 0)) for field in ("x", "y", "width", "height"))
            except ValueError:
                x = y = width = height = 0
        if all(map(isfinite, (x, y, width, height))) and width > 0 and height > 0:
            sx, sy = scale
            scaled_bounds = {
                "x": round(x * sx), "y": round(y * sy),
                "width": round(width * sx), "height": round(height * sy),
            }
            node["raw_bounds"] = scaled_bounds
            if visible:
                node["bounds"] = scaled_bounds
        flat.append(node)
        if not secure:
            pending.extend((child, f"{identifier}.{index}", identifier)
                           for index, child in reversed(list(enumerate(item))))
    annotate_modal_occlusion(flat)
    return {"nodes": flat, "truncated": bool(pending)}


class WebDriverMobile:
    def __init__(self, endpoint, capabilities, mobile, target):
        self.connection = WebDriverConnection(endpoint)
        if not isinstance(capabilities, dict) or capabilities.get("platformName", "").lower() != target:
            raise ValueError("Appium capability platformName must match the action target.")
        options = {"appium:noReset": True, "appium:newCommandTimeout": 11000, **capabilities}
        device = mobile.device if target == "ios" else mobile.legacy.adb[-1]
        if options.get("appium:udid", device) != device:
            raise ValueError("Appium and the mobile helper must select the same device.")
        options["appium:udid"] = device
        self.mobile = mobile
        self.target = target
        self.native_capture = False
        self.scale = (1, 1)
        self.viewport = (1, 1)
        result = self.connection.request("POST", "/session", {"capabilities": {"alwaysMatch": options}}, timeout=300)
        identifier = result.get("sessionId") if isinstance(result, dict) else None
        if not isinstance(identifier, str) or not SESSION.fullmatch(identifier):
            raise RuntimeError("Appium did not return a valid session identifier.")
        self.prefix = "/session/" + identifier
        if target == "android":
            # Enable multi-window observation so DocumentsUI, PhotoPicker, and dialogs are visible.
            try:
                self.call("POST", "/appium/settings", {"settings": {"enableMultiWindows": True}}, timeout=5)
            except (RuntimeError, OSError):
                pass

    def capabilities(self):
        extra = {
            "pointer.click", "pointer.double_tap", "pointer.long_press",
            "pointer.drag", "pointer.swipe", "pointer.scroll", "pointer.gesture",
            "tree.snapshot", "device.orientation", "device.info",
        }
        return extra | set(self.mobile.capabilities())

    def call(self, method, path, data=None, timeout=20):
        return self.connection.request(method, self.prefix + path, data, timeout)

    def simulator_image(self):
        with TemporaryDirectory(prefix="ios-webdriver-frame-") as directory:
            image = Path(directory) / "frame.png"
            self.mobile.simctl("io", "screenshot", "--type=png", str(image), timeout=35)
            if image.stat().st_size > MAX_DRIVER_RESPONSE:
                raise RuntimeError("The Simulator framebuffer exceeded the capture limit.")
            return image.read_bytes()

    def capture_image(self):
        if self.native_capture:
            return self.simulator_image()
        try:
            return base64.b64decode(self.call("GET", "/screenshot"), validate=True)
        except TimeoutError:
            if self.target != "ios" or getattr(getattr(self, "mobile", None), "is_physical_ios", False):
                raise
            self.native_capture = True
            print("The Appium screenshot timed out. Using the iOS Simulator framebuffer.", flush=True)
            return self.simulator_image()
        except (TypeError, ValueError, binascii.Error):
            raise RuntimeError("Appium did not return a valid screenshot.") from None

    live_policy = {"exclusive": True, "min_interval": 0.25, "duty": 0.3}

    def live_capture(self, _max_edge):
        return self.capture_image()

    def capture(self):
        image = self.capture_image()
        if not image.startswith(PNG) or len(image) < 24:
            raise RuntimeError("Appium did not return a PNG screenshot.")
        width, height = unpack(">II", image[16:24])
        frame = self.call("GET", "/window/rect", timeout=35 if self.native_capture else 20)
        self.viewport = (frame["width"], frame["height"])
        if not all(0 < value <= 16384 for value in (*self.viewport, width, height)):
            raise RuntimeError("Appium reported an invalid viewport.")
        self.scale = (width / self.viewport[0], height / self.viewport[1])
        if self.native_capture and abs(self.scale[0] - self.scale[1]) > .05:
            raise RuntimeError("The Simulator screen and Appium viewport are out of alignment.")
        return image

    def execute(self, command, params):
        if command == "tree.snapshot":
            return parse_source(self.call("GET", "/source"), self.scale, viewport=self.viewport)
        if command == "pointer.gesture":
            return self.gesture(params["tracks"])
        if command == "pointer.double_tap":
            return self.touch("pointer.click", {
                "x": params["x"], "y": params["y"], "count": 2,
                "interval_ms": params.get("interval_ms", 80), "hold_ms": params.get("hold_ms", 50),
            })
        if command == "pointer.long_press":
            return self.touch("pointer.click", {
                "x": params["x"], "y": params["y"], "count": 1,
                "hold_ms": params.get("duration_ms", 800),
            })
        if command in ("pointer.click", "pointer.drag", "pointer.swipe", "pointer.scroll"):
            return self.touch(command, params)
        if command == "device.orientation" and self.target == "ios":
            orientation = params["orientation"]
            if orientation == "current":
                cur = str(self.call("GET", "/orientation")).lower()
                return {"orientation": cur, "verified": True}
            target_val = "LANDSCAPE" if "landscape" in orientation else "PORTRAIT"
            self.call("POST", "/orientation", {"orientation": target_val})
            cur = str(self.call("GET", "/orientation")).lower()
            return {"orientation": cur, "verified": cur == target_val.lower()}
        if command == "device.info":
            info = self.mobile.execute("device.info", {}) if "device.info" in self.mobile.capabilities() else {}
            info.update({
                "viewport": {"width": self.viewport[0], "height": self.viewport[1]},
                "scale": round(self.scale[0], 2),
                "driver": {"name": f"webdriver_{self.target}", "version": "w3c"},
                "capabilities": sorted(self.capabilities()),
            })
            return info
        return self.mobile.execute(command, params)

    def pointer(self, kind, points, duration):
        x, y = points[0]
        if kind == "click":
            return self.touch("pointer.click", {"x": x, "y": y})
        return self.touch("pointer.drag", {
            "x": x, "y": y, "end_x": points[-1][0], "end_y": points[-1][1],
            "duration_ms": round(duration * 1000),
        })

    def type_text(self, text):
        if "text.insert" in self.mobile.capabilities():
            return self.mobile.execute("text.insert", {"text": text})
        if not self.mobile.legacy:
            raise RuntimeError("Legacy text input is unavailable with this Appium driver.")
        return self.mobile.legacy.type_text(text)

    def point(self, x, y, duration=0):
        if not (0 <= x < self.viewport[0] * self.scale[0] and 0 <= y < self.viewport[1] * self.scale[1]):
            raise ValueError("A gesture point is outside the latest screenshot.")
        return {"type": "pointerMove", "origin": "viewport", "duration": duration,
                "x": int(x / self.scale[0]), "y": int(y / self.scale[1])}

    def send(self, tracks):
        payload = {"actions": [
            {"type": "pointer", "id": f"finger-{index}", "parameters": {"pointerType": "touch"}, "actions": actions}
            for index, actions in enumerate(tracks)
        ]}
        try:
            self.call("POST", "/actions", payload)
        except (RuntimeError, OSError):
            try:
                self.call("DELETE", "/actions", timeout=5)
            except (RuntimeError, OSError):
                pass
            raise
        return {"fingers": len(tracks)}

    def gesture(self, tracks):
        # W3C synchronizes all touch tracks by tick. Match the segment count and timing.
        timeline = [point["duration_ms"] for point in tracks[0]]
        if timeline[0] != 0 or any([point["duration_ms"] for point in track] != timeline for track in tracks):
            raise ValueError("Touch tracks must start at zero and share the same segment timings.")
        if sum(timeline) > 6000:
            raise ValueError("Limit a gesture to six seconds.")
        actions = []
        for track in tracks:
            points = [self.point(point["x"], point["y"], point["duration_ms"]) for point in track]
            actions.append([points[0], {"type": "pointerDown", "button": 0}, *points[1:],
                            {"type": "pointerUp", "button": 0}])
        return self.send(actions)

    def touch(self, command, params):
        if params.get("button", "left") != "left":
            raise ValueError("The native mobile driver supports a single touch button.")
        x, y = params["x"], params["y"]
        start = self.point(x, y)
        down, up = {"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0}
        if command == "pointer.click":
            interval = params.get("interval_ms", 80)
            hold = params.get("hold_ms", 60)
            actions = [start]
            for index in range(params.get("count", 1)):
                if index:
                    actions.append({"type": "pause", "duration": interval})
                actions.extend((down, {"type": "pause", "duration": hold}, up))
        else:
            if command == "pointer.scroll":
                end_x = min(max(0, x - 24 * params.get("dx", 0)), int(self.viewport[0] * self.scale[0]) - 1)
                end_y = min(max(0, y - 24 * params.get("dy", 0)), int(self.viewport[1] * self.scale[1]) - 1)
            else:
                end_x, end_y = params["end_x"], params["end_y"]
            actions = [start, down]
            if params.get("hold_ms"):
                actions.append({"type": "pause", "duration": params["hold_ms"]})
            total_ms = params.get("duration_ms", 350)
            if params.get("points"):
                pts = params["points"]
                seg_ms = max(10, total_ms // max(1, len(pts) - 1))
                for pt in pts[1:]:
                    actions.append(self.point(pt["x"], pt["y"], seg_ms))
            else:
                actions.append(self.point(end_x, end_y, total_ms))
            if params.get("end_hold_ms"):
                actions.append({"type": "pause", "duration": params["end_hold_ms"]})
            actions.append(up)
        return self.send([actions])

    def close(self):
        try:
            self.call("DELETE", "", timeout=8)
        finally:
            self.mobile.close()
