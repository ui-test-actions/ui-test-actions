"""Fast, runner-free iOS 27+ bulk native accessibility tree extractor over `remoteAXService`.

Connects directly to Apple's `com.apple.accessibility.axAuditDaemon.remoteAXService` over raw DTX
inside an existing paired `UserspaceRsdTunnel`, sending `AXPTranslatorRequest` keyed-archive
messages (`requestType=1` root resolution + `requestType=2, attributeType=52` deep descendant
snapshot) to fetch the entire accessibility hierarchy—including logical-point bounding rectangles,
labels, identifiers, values, hints, 64-bit traits, visibility, and class/bundle metadata—in a
single bulk snapshot RPC without launching `UitaXCTestRunner`.

Security & Privacy:
- Bounded pure-Python Foundation `NSKeyedArchiver` decoder (size, nesting, and step caps; zero
  dynamic class instantiation).
- Strict secure-field redaction: nodes carrying `AXTraitSecureTextField` (`0x1000000`) or
  `SecureTextField`/`NSSecureTextField` native class names have `value`/`text` cleared and
  children omitted before returning.
"""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
import math
import plistlib
import re
import secrets
import time
from typing import Any


RSD_SVC_REMOTE_AX = "com.apple.accessibility.axAuditDaemon.remoteAXService"

# Bounded archive decode caps
MAX_AX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_AX_TOTAL_RX_BYTES = 40 * 1024 * 1024
MAX_AX_OBJECT_TABLE = 60_000
MAX_AX_NESTING = 512
MAX_AX_DECODE_STEPS = 500_000
MAX_AX_NODES = 512
MAX_AX_TREE_DEPTH = 32

# Native AX attribute IDs requested in bulk snapshot (requestType=2, attributeType=52 -> 95006)
SNAPSHOT_NATIVE_ATTRS = [
    2001,  # Label
    2002,  # Hint
    2003,  # Frame (CGRect in logical points)
    2004,  # 64-bit AXTraits bitmask
    2006,  # Value
    2025,  # Visible / on-screen boolean
    3003,  # Bundle identifier
    5003,  # Native class name (e.g. AXRemoteElement / UITextField)
    5004,  # Native type string
    5019,  # Accessibility identifier
]

SNAPSHOT_KEY_ELEMENT = "UIAccessibilitySnapshotKeyElement"
SNAPSHOT_KEY_ATTRS = "UIAccessibilitySnapshotKeyAttributes"
SNAPSHOT_KEY_CHILDREN = "UIAccessibilitySnapshotKeyChildren"
SNAPSHOT_KEY_CHILDREN_COUNT = "UIAccessibilitySnapshotKeyChildrenCount"

# Apple AXRuntime 64-bit trait bitmasks (AXTraits.h / UIAccessibilityConstants)
AX_TRAIT_BUTTON = 1 << 0
AX_TRAIT_LINK = 1 << 1
AX_TRAIT_IMAGE = 1 << 2
AX_TRAIT_SELECTED = 1 << 3
AX_TRAIT_STATIC_TEXT = 1 << 6
AX_TRAIT_NOT_ENABLED = 1 << 8
AX_TRAIT_SEARCH_FIELD = 1 << 10
AX_TRAIT_ADJUSTABLE = 1 << 12
AX_TRAIT_HEADER = 1 << 16
AX_TRAIT_TEXT_ENTRY = 1 << 21  # 0x200000 (AXTraitIsEditing / UITextInput)
AX_TRAIT_SECURE_TEXT_FIELD = 1 << 24  # 0x1000000
AX_TRAIT_TOGGLE = 1 << 53  # UISwitch / toggle trait on iOS

_NUM_RE = re.compile(r"[-+]?(?:\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|inf|nan)", re.IGNORECASE)


def decode_ax_keyed_archive(data: bytes) -> Any:
    """Safely decode a bounded Foundation `NSKeyedArchiver` binary plist payload."""
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_AX_ARCHIVE_BYTES:
        raise ValueError("Invalid AX archive payload size.")
    archive = plistlib.loads(bytes(data))
    if not isinstance(archive, dict) or archive.get("$archiver") != "NSKeyedArchiver":
        raise ValueError("Payload is not a Foundation NSKeyedArchiver plist.")
    objects = archive.get("$objects")
    top = archive.get("$top")
    if (
        not isinstance(objects, list)
        or len(objects) > MAX_AX_OBJECT_TABLE
        or not isinstance(top, dict)
        or "root" not in top
    ):
        raise ValueError("Malformed NSKeyedArchiver object table.")

    memo: dict[int, Any] = {0: None}
    visiting: set[int] = set()
    pending: list[tuple[str, Any, int]] = [("value", top["root"], 0)]
    values: list[Any] = []
    steps = 0

    while pending:
        op, obj, depth = pending.pop()
        steps += 1
        if steps > MAX_AX_DECODE_STEPS:
            raise ValueError("AX archive decode step limit exceeded.")
        if depth > MAX_AX_NESTING:
            raise ValueError("AX archive decode nesting limit exceeded.")

        if op == "reference":
            visiting.discard(obj)
            memo[obj] = values[-1]
            continue

        if op == "list":
            count = int(obj)
            decoded = values[-count:] if count else []
            if count:
                del values[-count:]
            values.append(decoded)
            continue

        if op == "dict":
            keys_order = obj
            count = len(keys_order)
            decoded = values[-count:] if count else []
            if count:
                del values[-count:]
            fields = dict(zip(keys_order, decoded))
            class_info = fields.pop("$class", {})
            if not isinstance(class_info, dict):
                raise ValueError("Invalid $class descriptor in AX archive.")
            class_name = class_info.get("$classname")

            if "NS.keys" in fields:
                ns_keys = fields["NS.keys"]
                ns_vals = fields.get("NS.objects")
                if not isinstance(ns_keys, list) or not isinstance(ns_vals, list) or len(ns_keys) != len(ns_vals):
                    raise ValueError("AX NSDictionary key/object count mismatch.")
                out_dict: dict[Any, Any] = {}
                for k, v in zip(ns_keys, ns_vals):
                    if isinstance(k, (str, int, float, bool, bytes)):
                        out_dict[k] = v
                values.append(out_dict)
            elif class_name in ("NSArray", "NSMutableArray"):
                arr = fields.get("NS.objects")
                if not isinstance(arr, list):
                    raise ValueError("Invalid NSArray in AX archive.")
                values.append(arr)
            elif class_name in ("NSString", "NSMutableString", "NSAttributedString", "NSMutableAttributedString"):
                values.append(fields.get("NSString", fields.get("NS.string", fields)))
            elif class_name == "NSValue" and "NS.rectval" in fields:
                raw_rect = str(fields["NS.rectval"])
                nums = [float(n) for n in _NUM_RE.findall(raw_rect)]
                if len(nums) != 4:
                    raise ValueError("Invalid NSValue CGRect in AX archive.")
                if nums == [math.inf, math.inf, 0.0, 0.0]:
                    values.append({"unavailable": "CGRectNull"})
                elif all(math.isfinite(n) for n in nums):
                    values.append({"x": nums[0], "y": nums[1], "width": nums[2], "height": nums[3]})
                else:
                    values.append({"unavailable": "non_finite"})
            else:
                values.append(fields)
            continue

        if isinstance(obj, plistlib.UID):
            idx = int(obj.data)
            if idx in memo:
                values.append(memo[idx])
                continue
            if idx in visiting or not (0 <= idx < len(objects)):
                raise ValueError("Cyclic or out-of-range UID reference in AX archive.")
            visiting.add(idx)
            pending.append(("reference", idx, depth))
            pending.append(("value", objects[idx], depth + 1))
        elif isinstance(obj, dict):
            key_list = list(obj.keys())
            pending.append(("dict", key_list, depth))
            for val in reversed(list(obj.values())):
                pending.append(("value", val, depth + 1))
        elif isinstance(obj, list):
            pending.append(("list", len(obj), depth))
            for val in reversed(obj):
                pending.append(("value", val, depth + 1))
        else:
            values.append(obj)

    return values[0] if values else None


def encode_ax_translator_request(
    request_type: int,
    parameters: dict[str, Any],
    *,
    translation: dict[str, Any] | None = None,
    attribute_type: int = 0,
    action_type: int = 0,
) -> bytes:
    """Encode an `AXPTranslatorRequest` as a Foundation binary `NSKeyedArchiver` plist."""
    if request_type not in (1, 2, 5, 6):
        raise ValueError(f"Unsupported read-only AX request type: {request_type!r}")
    if request_type == 2 and translation is None:
        raise ValueError("AX bulk snapshot request (type 2) requires a resolved AXPTranslationObject.")
    if action_type != 0:
        raise ValueError("Read-only AX requests must not carry an action_type.")

    objects: list[Any] = ["$null"]
    classes: dict[str, plistlib.UID] = {}

    def _add(val: Any) -> plistlib.UID:
        objects.append(val)
        return plistlib.UID(len(objects) - 1)

    def _cls(name: str) -> plistlib.UID:
        if name not in classes:
            classes[name] = _add({"$classname": name, "$classes": [name, "NSObject"]})
        return classes[name]

    def _encode(val: Any) -> plistlib.UID:
        if val is None:
            return plistlib.UID(0)
        if isinstance(val, dict):
            return _add({
                "NS.keys": [_encode(k) for k in val.keys()],
                "NS.objects": [_encode(v) for v in val.values()],
                "$class": _cls("NSDictionary"),
            })
        if isinstance(val, list):
            return _add({
                "NS.objects": [_encode(v) for v in val],
                "$class": _cls("NSArray"),
            })
        return _add(val)

    def _encode_handle(obj: dict[str, Any]) -> plistlib.UID:
        # Note: Apple's AccessibilityPlatformTranslation.framework literally spells this key "didPopuldateAppInfo".
        return _add({
            "rawElementData": _encode(obj.get("rawElementData")),
            "bridgeDelegateToken": _encode(obj.get("bridgeDelegateToken")),
            "objectID": _encode(obj.get("objectID", 0)),
            "pid": int(obj.get("pid", 0)),
            "isApplicationElement": bool(obj.get("isApplicationElement", False)),
            "didPopuldateAppInfo": bool(obj.get("didPopuldateAppInfo", False)),
            "$class": _cls("AXPTranslationObject"),
        })

    if request_type == 6:
        px, py = parameters["point"]
        pt_val = _add({
            "NS.pointval": _encode(f"{{{float(px)}, {float(py)}}}"),
            "NS.special": 1,
            "$class": _cls("NSValue"),
        })
        params_uid = _add({
            "NS.keys": [_encode("point"), _encode("displayId")],
            "NS.objects": [pt_val, _encode(int(parameters.get("displayId", 0)))],
            "$class": _cls("NSDictionary"),
        })
        token_uid = _encode_handle({"objectID": secrets.randbits(64)})
    else:
        params_uid = _encode(parameters)
        token_uid = _encode_handle(translation) if translation is not None else plistlib.UID(0)

    eff_attr = attribute_type if attribute_type else (52 if request_type == 2 else 0)
    root_uid = _add({
        "requestType": int(request_type),
        "clientType": 0,
        "actionType": 0,
        "attributeType": int(eff_attr),
        "translation": token_uid,
        "parameters": params_uid,
        "$class": _cls("AXPTranslatorRequest"),
    })
    return plistlib.dumps(
        {
            "$version": 100000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": root_uid},
            "$objects": objects,
        },
        fmt=plistlib.FMT_BINARY,
    )


def _element_identity(token: Any) -> tuple[int, int, bytes]:
    if not isinstance(token, dict):
        return (0, 0, b"")
    pid = int(token.get("pid") or 0)
    oid = int(token.get("objectID") or 0)
    raw = token.get("rawElementData")
    raw_b = bytes(raw) if isinstance(raw, (bytes, bytearray)) else b""
    return (pid, oid, raw_b)


def _infer_role_and_security(traits: int, native_class: str, native_type: str, has_children: bool) -> tuple[str, bool]:
    """Map iOS 64-bit AXTraits + native class strings to normalized ui-test-actions roles."""
    cls_l = (native_class or "").lower()
    type_l = (native_type or "").lower()

    is_secure = bool(
        (traits & AX_TRAIT_SECURE_TEXT_FIELD)
        or "securetextfield" in cls_l
        or "securetext" in type_l
    )
    if is_secure:
        return "secure_textbox", True
    if (traits & AX_TRAIT_SEARCH_FIELD) or "searchbar" in cls_l or "searchfield" in cls_l:
        return "searchbox", False
    if (traits & AX_TRAIT_TEXT_ENTRY) or "textfield" in cls_l or "textview" in cls_l:
        return "textbox", False
    if (traits & AX_TRAIT_TOGGLE) or "uiswitch" in cls_l:
        return "switch", False
    if (traits & AX_TRAIT_ADJUSTABLE) or "uislider" in cls_l:
        return "slider", False
    if (traits & AX_TRAIT_BUTTON) or "button" in cls_l:
        return "button", False
    if traits & AX_TRAIT_LINK:
        return "link", False
    if traits & AX_TRAIT_HEADER:
        return "heading", False
    if (traits & AX_TRAIT_STATIC_TEXT) or "uilabel" in cls_l:
        return "text", False
    if (traits & AX_TRAIT_IMAGE) or "imageview" in cls_l:
        return "image", False
    if "scrollview" in cls_l or "tableview" in cls_l or "collectionview" in cls_l:
        return "scroll_view", False
    if "cell" in cls_l:
        return "cell", False
    if "application" in cls_l:
        return "application", False
    if "window" in cls_l:
        return "window", False
    return ("group" if has_children else "element"), False


def normalize_ax_snapshot_tree(
    snapshot: Any,
    root_token: dict[str, Any],
    *,
    max_nodes: int = MAX_AX_NODES,
    max_depth: int = MAX_AX_TREE_DEPTH,
) -> list[dict[str, Any]]:
    """Flatten a decoded `UIAccessibilitySnapshot` dict into normalized `ui-test-actions` nodes.

    Redacts `value`/`text` and drops children on any secure text field (`AXTraitSecureTextField`).
    """
    if not isinstance(snapshot, dict):
        raise ValueError("AX bulk snapshot unavailable: device returned non-dict/nil payload.")
    expected_root = _element_identity(root_token)
    actual_root = _element_identity(snapshot.get(SNAPSHOT_KEY_ELEMENT))
    if expected_root[0] and actual_root[0] and actual_root[0] != expected_root[0]:
        raise ValueError(f"AX snapshot root PID mismatch: expected={expected_root[0]} actual={actual_root[0]}")

    nodes: list[dict[str, Any]] = []
    # Queue items: (record_dict, parent_node_id, depth, ancestor_object_ids)
    queue: deque[tuple[dict[str, Any], str | None, int, frozenset[int]]] = deque(
        [(snapshot, None, 0, frozenset())]
    )
    truncated = False

    while queue:
        record, parent_id, depth, ancestors = queue.popleft()
        if len(nodes) >= max_nodes:
            truncated = True
            break
        if depth > max_depth:
            continue
        if not isinstance(record, dict) or id(record) in ancestors:
            continue

        token = record.get(SNAPSHOT_KEY_ELEMENT)
        attrs = record.get(SNAPSHOT_KEY_ATTRS)
        children = record.get(SNAPSHOT_KEY_CHILDREN)
        if not isinstance(attrs, dict):
            attrs = {}
        if not isinstance(children, list):
            children = []

        raw_traits = attrs.get(2004, 0)
        traits = int(raw_traits) if isinstance(raw_traits, int) and not isinstance(raw_traits, bool) and raw_traits >= 0 else 0
        native_class = str(attrs.get(5003) or "")
        native_type = str(attrs.get(5004) or "")
        role, is_secure = _infer_role_and_security(traits, native_class, native_type, bool(children))

        raw_label = attrs.get(2001)
        label = str(raw_label) if isinstance(raw_label, str) else ""
        raw_hint = attrs.get(2002)
        hint = str(raw_hint) if isinstance(raw_hint, str) else ""
        raw_ident = attrs.get(5019)
        identifier = str(raw_ident) if isinstance(raw_ident, str) else ""
        raw_value = attrs.get(2006)
        value = "" if is_secure else (str(raw_value) if isinstance(raw_value, (str, int, float)) and not isinstance(raw_value, bool) else "")
        raw_bundle = attrs.get(3003)
        bundle_id = str(raw_bundle) if isinstance(raw_bundle, str) else ""

        raw_frame = attrs.get(2003)
        bounds: dict[str, float] | None = None
        if isinstance(raw_frame, dict) and all(k in raw_frame for k in ("x", "y", "width", "height")):
            fx = float(raw_frame["x"])
            fy = float(raw_frame["y"])
            fw = float(raw_frame["width"])
            fh = float(raw_frame["height"])
            if all(math.isfinite(v) for v in (fx, fy, fw, fh)) and fw >= 0.0 and fh >= 0.0:
                bounds = {"x": round(fx, 1), "y": round(fy, 1), "width": round(fw, 1), "height": round(fh, 1)}

        raw_visible = attrs.get(2025)
        visible = bool(raw_visible) if isinstance(raw_visible, bool) else (
            bool(bounds and bounds["width"] > 0.0 and bounds["height"] > 0.0)
        )
        enabled = not bool(traits & AX_TRAIT_NOT_ENABLED)
        selected = bool(traits & AX_TRAIT_SELECTED)

        node_id = f"ax-{len(nodes)}"
        elem_pid = int(token.get("pid", 0)) if isinstance(token, dict) and token.get("pid") is not None else 0
        external = bool(elem_pid and expected_root[0] and elem_pid != expected_root[0])

        node: dict[str, Any] = {
            "id": node_id,
            "parent_id": parent_id,
            "depth": depth,
            "role": role,
            "native_role": native_class or native_type or role,
            "name": label,
            "label": label,
            "text": "" if is_secure else (value or label),
            "value": value,
            "hint": hint,
            "accessibility_id": identifier,
            "resource_id": identifier,
            "bounds": bounds,
            "visible": visible,
            "enabled": enabled,
            "selected": selected,
            "secure": is_secure,
            "password": is_secure,
            "traits": traits,
            "bundle_id": bundle_id,
            "children": [],
            "attribute_source": "ios_native_remote_ax",
        }
        if external:
            node["process_id"] = elem_pid
            node["external_process_reference"] = True
        if is_secure:
            node["redacted"] = True
            node["properties"] = {"password": True}

        nodes.append(node)
        if parent_id is not None:
            parent_idx = int(parent_id.split("-", 1)[1])
            nodes[parent_idx]["children"].append(node_id)

        # Omit children of secure fields to match uita_sim_bridge.m privacy invariant
        if not is_secure:
            next_ancestors = ancestors | {id(record)}
            for child in children:
                if isinstance(child, dict):
                    queue.append((child, node_id, depth + 1, next_ancestors))

    if truncated and nodes:
        nodes[0]["truncated"] = True
    return nodes


class RemoteAXServiceClient:
    """Async raw-DTX client for `com.apple.accessibility.axAuditDaemon.remoteAXService`."""

    SERVICE_NAME = RSD_SVC_REMOTE_AX

    def __init__(self, rsd: Any, *, connect_timeout_s: float = 12.0, rpc_timeout_s: float = 12.0):
        self.rsd = rsd
        self.connect_timeout_s = max(2.0, float(connect_timeout_s))
        self.rpc_timeout_s = max(2.0, float(rpc_timeout_s))
        self._conn: Any = None
        self._dtx: Any = None
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
        self._fatal: list[str] = []
        self._rx_bytes: int = 0
        self._subscribed: bool = False
        self._rpc_lock = asyncio.Lock()
        self.device_api_version: int | None = None
        self._cached_root: tuple[int, dict[str, Any]] | None = None

    @staticmethod
    def resolve_service_port(rsd: Any) -> int:
        peer_info = getattr(rsd, "peer_info", None) or {}
        services = peer_info.get("Services") if isinstance(peer_info, dict) else None
        if not isinstance(services, dict):
            services = getattr(rsd, "services", None) or {}
        desc = services.get(RSD_SVC_REMOTE_AX)
        if not isinstance(desc, dict) or not str(desc.get("Port", "")).isdigit():
            raise RuntimeError(
                f"{RSD_SVC_REMOTE_AX} is not advertised on this device (requires iOS 27+ Developer Mode + DDI)."
            )
        return int(desc["Port"])

    async def connect(self) -> None:
        if self._dtx is not None:
            return
        from pymobiledevice3.dtx import DTXConnection
        from pymobiledevice3.dtx.service import DTXControlService, dtx_on_invoke

        port = self.resolve_service_port(self.rsd)
        self._queue = asyncio.Queue(maxsize=128)
        self._fatal = []
        self._rx_bytes = 0
        parent = self

        def _fail(msg: str) -> None:
            if not parent._fatal:
                parent._fatal.append(msg)
                with suppress(asyncio.QueueFull):
                    parent._queue.put_nowait(b"")

        class _RemoteAXControlService(DTXControlService):
            @dtx_on_invoke("hostAPIVersion")
            async def host_api_version(self) -> int:
                return 7

            @dtx_on_invoke("processDataFromRemoteDevice:")
            async def on_device_packet(self, data: Any) -> None:
                if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_AX_ARCHIVE_BYTES:
                    _fail("Invalid AX archive packet received from device.")
                    return
                raw = bytes(data)
                parent._rx_bytes += len(raw)
                if parent._rx_bytes > MAX_AX_TOTAL_RX_BYTES or parent._fatal:
                    _fail("AX incoming byte budget exceeded.")
                    return
                try:
                    parent._queue.put_nowait(raw)
                except asyncio.QueueFull:
                    _fail("AX response queue overflow.")

        conn = await asyncio.wait_for(self.rsd.create_service_connection(port), timeout=self.connect_timeout_s)
        dtx = DTXConnection(conn.reader, conn.writer)
        ctrl = _RemoteAXControlService(dtx._control_svc._ctx)
        dtx._control_svc = ctrl
        dtx._services[0] = ctrl
        self._conn = conn
        self._dtx = dtx
        try:
            await asyncio.wait_for(dtx.connect(), timeout=self.connect_timeout_s)
            api_ver = await asyncio.wait_for(dtx._ctrl_channel.invoke("deviceAPIVersion"), timeout=self.rpc_timeout_s)
            if not isinstance(api_ver, int) or api_ver < 20:
                raise RuntimeError(f"Unsupported remoteAXService deviceAPIVersion: {api_ver!r}")
            self.device_api_version = api_ver
            await asyncio.wait_for(
                dtx._ctrl_channel.invoke("clientNeedsAccessibility:", True),
                timeout=self.rpc_timeout_s,
            )
            self._subscribed = True
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        self._cached_root = None
        dtx, self._dtx = self._dtx, None
        conn, self._conn = self._conn, None
        subscribed, self._subscribed = self._subscribed, False
        if dtx is not None:
            if subscribed:
                with suppress(Exception):
                    await asyncio.wait_for(dtx._ctrl_channel.invoke("clientNeedsAccessibility:", False), timeout=2.0)
            with suppress(Exception):
                await asyncio.wait_for(dtx.aclose(), timeout=3.0)
        if conn is not None:
            with suppress(Exception):
                await asyncio.wait_for(conn.close(), timeout=2.0)

    async def __aenter__(self) -> "RemoteAXServiceClient":
        await self.connect()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def _send_ax_request(
        self,
        request_type: int,
        parameters: dict[str, Any],
        *,
        translation: dict[str, Any] | None = None,
        attribute_type: int = 0,
        timeout_s: float | None = None,
    ) -> tuple[dict[str, Any], int]:
        """Send one serialized `AXPTranslatorRequest` and await its matching `AXPTranslatorResponse`."""
        if self._dtx is None:
            raise RuntimeError("RemoteAXServiceClient is not connected.")
        if self._fatal:
            raise RuntimeError(self._fatal[0])

        payload = encode_ax_translator_request(
            request_type,
            parameters,
            translation=translation,
            attribute_type=attribute_type,
        )
        eff_timeout = float(timeout_s or self.rpc_timeout_s)
        self._rx_bytes = 0
        unsolicited_count = 0
        try:
            async with asyncio.timeout(eff_timeout):
                await self._dtx._ctrl_channel.invoke("processDataFromHost:", payload)
                while True:
                    raw = await self._queue.get()
                    if self._fatal:
                        raise RuntimeError(self._fatal[0])
                    if not raw:
                        raise RuntimeError("AX transport terminated while awaiting response.")
                    reply = decode_ax_keyed_archive(raw)
                    if not isinstance(reply, dict):
                        raise RuntimeError("Decoded AX response was not a dictionary.")
                    if reply.get("associatedRequestType") != request_type:
                        unsolicited_count += 1
                        if unsolicited_count > 256:
                            raise RuntimeError("Exceeded unsolicited AX notification budget while awaiting reply.")
                        continue
                    return reply, len(raw)
        except BaseException:
            # Close on any semantic/protocol timeout or task cancellation so late replies can never mis-correlate.
            await self.close()
            raise

    async def snapshot_app(
        self,
        *,
        pid: int | None = None,
        hit_test_point: tuple[float, float] | None = None,
        bundle_id: str | None = None,
        max_depth: int = MAX_AX_TREE_DEPTH,
        max_nodes: int = MAX_AX_NODES,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Fetch a complete, normalized accessibility snapshot for a running app PID (or hit-test point)."""
        t_total = time.monotonic()
        async with self._rpc_lock:
            if self._dtx is None or self._fatal:
                if self._dtx is not None:
                    await self.close()
                await self.connect()

            t_root = time.monotonic()
            root_bytes = 0
            root_token: dict[str, Any] | None = None
            used_cached_root = False
            if pid is not None and int(pid) > 0:
                want_pid = int(pid)
                if self._cached_root is not None and self._cached_root[0] == want_pid:
                    root_token = self._cached_root[1]
                    used_cached_root = True
                else:
                    root_reply, root_bytes = await self._send_ax_request(
                        1,
                        {"pid": want_pid},
                        timeout_s=timeout_s,
                    )
                    cand = root_reply.get("resultData")
                    if not isinstance(cand, dict):
                        raise RuntimeError(
                            f"remoteAXService failed to resolve app handle (error={root_reply.get('error')!r})."
                        )
                    root_token = cand
                    self._cached_root = (want_pid, root_token)
            elif hit_test_point is not None:
                hit_reply, hit_bytes = await self._send_ax_request(
                    6,
                    {"point": [float(hit_test_point[0]), float(hit_test_point[1])], "displayId": 0},
                    timeout_s=timeout_s,
                )
                hit_token = hit_reply.get("resultData")
                if not isinstance(hit_token, dict) or not int(hit_token.get("pid") or 0):
                    raise RuntimeError("remoteAXService hit-test did not resolve an active app PID.")
                hit_pid = int(hit_token["pid"])
                root_reply, app_bytes = await self._send_ax_request(
                    1,
                    {"pid": hit_pid},
                    timeout_s=timeout_s,
                )
                root_bytes = hit_bytes + app_bytes
                cand = root_reply.get("resultData")
                if not isinstance(cand, dict):
                    raise RuntimeError(
                        f"remoteAXService failed to resolve app handle (error={root_reply.get('error')!r})."
                    )
                root_token = cand
                self._cached_root = (hit_pid, root_token)
            else:
                raise ValueError("snapshot_app requires a positive pid or hit_test_point.")
            resolve_root_ms = round((time.monotonic() - t_root) * 1000.0, 1)

            t_snap = time.monotonic()
            snap_params = {
                "parameter": {
                    "attributes": list(SNAPSHOT_NATIVE_ATTRS),
                    "maxDepth": max(4, min(48, int(max_depth))),
                    "maxChildren": max(32, min(512, int(max_nodes))),
                    "maxArrayCount": max(32, min(512, int(max_nodes))),
                    "traverseFromParentsToChildren": True,
                    "snapshotKeyHonorModalViews": False,
                }
            }
            snap_reply, snap_bytes = await self._send_ax_request(
                2,
                snap_params,
                translation=root_token,
                attribute_type=52,
                timeout_s=timeout_s,
            )
            snapshot_obj = snap_reply.get("resultData")
            # If a cached PID handle went stale (e.g. app restarted with same PID), re-resolve once cleanly.
            if used_cached_root and not isinstance(snapshot_obj, dict) and pid is not None and int(pid) > 0:
                self._cached_root = None
                t_re = time.monotonic()
                root_reply, root_bytes = await self._send_ax_request(
                    1,
                    {"pid": int(pid)},
                    timeout_s=timeout_s,
                )
                resolve_root_ms = round((time.monotonic() - t_re) * 1000.0, 1)
                cand = root_reply.get("resultData")
                if not isinstance(cand, dict):
                    raise RuntimeError(
                        f"remoteAXService failed to re-resolve app handle (error={root_reply.get('error')!r})."
                    )
                root_token = cand
                self._cached_root = (int(pid), root_token)
                t_snap = time.monotonic()
                snap_reply, snap_bytes = await self._send_ax_request(
                    2,
                    snap_params,
                    translation=root_token,
                    attribute_type=52,
                    timeout_s=timeout_s,
                )
                snapshot_obj = snap_reply.get("resultData")
            snapshot_rpc_ms = round((time.monotonic() - t_snap) * 1000.0, 1)

            t_dec = time.monotonic()
            nodes = normalize_ax_snapshot_tree(
                snapshot_obj,
                root_token,
                max_nodes=max_nodes,
                max_depth=max_depth,
            )
            decode_ms = round((time.monotonic() - t_dec) * 1000.0, 1)

            resolved_pid = int(root_token.get("pid") or (pid or 0))
            resolved_bundle = bundle_id or (nodes[0].get("bundle_id") if nodes else "") or ""

            return {
                "ok": len(nodes) > 0,
                "engine": "ios_native_remote_ax",
                "service": RSD_SVC_REMOTE_AX,
                "atomic_semantic_tree": True,
                "pid": resolved_pid,
                "bundle_id": resolved_bundle,
                "node_count": len(nodes),
                "nodes": nodes,
                "performance": {
                    "resolve_root_ms": resolve_root_ms,
                    "used_cached_root": used_cached_root,
                    "snapshot_rpc_ms": snapshot_rpc_ms,
                    "decode_ms": decode_ms,
                    "total_ms": round((time.monotonic() - t_total) * 1000.0, 1),
                    "raw_bytes": root_bytes + snap_bytes,
                    "device_api_version": self.device_api_version,
                },
            }
