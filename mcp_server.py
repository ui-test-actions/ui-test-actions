"""Serve the live UI toolkit over local MCP stdio."""

import argparse
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import sys
from tempfile import mkdtemp
import threading
from urllib.parse import quote

from agent import ClientError
from contract import BATCH_REQUEST, BOOLEAN, COMMANDS, OPERATION_REQUEST, choice, integer, obj, string, validate
from explore import ASSERTION
from ui_sdk import SessionGroup


VERSION = "2025-11-25"
SUPPORTED_VERSIONS = {VERSION, "2025-06-18", "2025-03-26"}
MAX_REQUEST = 256 * 1024
DEVICE = string(64, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
OBJECT = {"type": "object"}
ACTION_FIELDS = OPERATION_REQUEST["properties"]
BATCH_FIELDS = BATCH_REQUEST["properties"]

TOOLS = {
    "ui_sessions": ("List configured runner sessions and their availability.", obj()),
    "ui_capabilities": ("Read the live device's supported commands and argument schemas.", obj(("device",), device=DEVICE)),
    "ui_inspect": (
        "Observe the device's native accessibility tree in full, compact, or summary token-optimized format.",
        obj(("device",), device=DEVICE, **COMMANDS["tree.snapshot"]["properties"]),
    ),
    "ui_diff": (
        "Compute a token-efficient structural diff against a previous snapshot generation.",
        obj(("device",), device=DEVICE, **COMMANDS["tree.diff"]["properties"]),
    ),
    "ui_settle": (
        "Wait for the UI to settle automatically with volatile-widget quarantine.",
        obj(("device",), device=DEVICE, **COMMANDS["ui.settle"]["properties"]),
    ),
    "ui_devices": (
        "List discovered physical devices, emulators, and simulators with readiness metadata.",
        obj(("device",), device=DEVICE, **COMMANDS["device.list"]["properties"]),
    ),
    "ui_reserve_device": (
        "Acquire or renew an exclusive decentralized device lease.",
        obj(("device",), device=DEVICE, **COMMANDS["device.reserve"]["properties"]),
    ),
    "ui_release_device": (
        "Release a decentralized device lease.",
        obj(("device",), device=DEVICE, **COMMANDS["device.release"]["properties"]),
    ),
    "ui_takeover": (
        "Start, release, or inspect Human Takeover pause on the device.",
        obj(("device", "action"), device=DEVICE, action=choice("start", "release", "status"),
            reason=string(512), hold_id=string(128)),
    ),
    "ui_live": (
        "Live view for a person, not for the model: `status` reports whether the device can be watched and who is "
        "watching; `watch` starts the local dashboard on 127.0.0.1 and returns a private link that opens this "
        "device's live screen, for example to hand control to a person during Human Takeover. No frames are returned.",
        obj(("device", "action"), device=DEVICE, action=choice("status", "watch"), open_browser=BOOLEAN),
    ),
    "ui_screenshot": ("Capture the current UI as a PNG image.", obj(("device",), device=DEVICE)),
    "ui_action": ("Execute a typed action from ui_capabilities.", obj(("device", "command"), device=DEVICE, **ACTION_FIELDS)),
    "ui_batch": ("Execute up to 64 typed actions in order on one device with per-step tracking.",
                 obj(("device", "steps"), device=DEVICE, **BATCH_FIELDS)),
    "ui_action_status": ("Query the execution status and result of a prior action or batch request_id.",
                         obj(("device", "request_id"), device=DEVICE, request_id=ACTION_FIELDS["request_id"])),
    "ui_health": ("Read session health, remaining time, and active action state.",
                  obj(("device",), device=DEVICE)),
    "ui_extend": ("Extend a live session within its authorized maximum duration.",
                  obj(("device", "minutes"), device=DEVICE, minutes=integer(1, 60))),
    "ui_assert": ("Wait for one explicit element or pixel condition.",
                  obj(("device", "expect"), device=DEVICE, expect=ASSERTION)),
    "ui_workflow": ("Replay a tested workflow and retain local evidence.",
                    obj(("device", "workflow"), device=DEVICE, workflow=OBJECT, inputs=OBJECT)),
    "ui_coordinate": ("Run an asserted scenario across configured devices.",
                     obj(("scenario",), scenario=OBJECT, inputs=OBJECT)),
}


def tool_result(value, *, error=False, content=None):
    if content is None:
        content = [{"type": "text", "text": json.dumps(value, separators=(",", ":"), ensure_ascii=False)}]
    return {"content": content, "structuredContent": value, "isError": error}


_SAFE_DETAIL_KEYS = frozenset({
    "field", "reason", "dispatched", "matched", "state", "seconds_remaining", "waited_ms",
})
_SAFE_DETAIL_STR_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _safe_mcp_client_error(error):
    """Build a structured MCP error payload without echoing untrusted remote message text."""
    payload = error.payload if isinstance(error.payload, dict) else {}
    data = payload.get("error", {}) if isinstance(payload.get("error"), dict) else {}
    code = data.get("code", "")
    if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
        code = "runner_unavailable" if not error.status else "runner_rejected"
    message = ("The session could not be reached." if not error.status else
               f"The runner returned HTTP {error.status} ({code}).")
    out = {"code": code, "http_status": error.status, "message": message}
    req_id = payload.get("request_id") or data.get("request_id")
    if isinstance(req_id, str) and _SAFE_REQUEST_ID_RE.fullmatch(req_id):
        out["request_id"] = req_id
    if isinstance(data.get("retryable"), bool):
        out["retryable"] = data["retryable"]
    if type(data.get("retry_after_ms")) is int and 0 <= data["retry_after_ms"] <= 600_000:
        out["retry_after_ms"] = data["retry_after_ms"]
    raw_details = data.get("details")
    if isinstance(raw_details, dict):
        safe_details = {}
        for k in _SAFE_DETAIL_KEYS:
            if k not in raw_details:
                continue
            v = raw_details[k]
            if type(v) in (int, float, bool):
                safe_details[k] = v
            elif isinstance(v, str) and _SAFE_DETAIL_STR_RE.fullmatch(v):
                safe_details[k] = v
        if safe_details:
            out["details"] = safe_details
    return out


class MCP:
    def __init__(self, sessions, output_root=None):
        self.sessions = sessions
        self.output_root = output_root
        self.phase = "new"
        self.dashboard = None
        self.dashboard_lock = threading.Lock()

    def watch_link(self, device_name):
        """Start the loopback dashboard once per MCP process. Session tokens stay in this process."""
        with self.dashboard_lock:
            if self.dashboard is None:
                from dashboard import create_server
                server = create_server(self.sessions, Path(mkdtemp(prefix="ui-dashboard-")))
                threading.Thread(target=server.serve_forever, name="uita-mcp-dashboard", daemon=True).start()
                self.dashboard = server
            server = self.dashboard
        return (f"http://127.0.0.1:{server.server_port}/#access={server.dashboard.token}"
                f"&device={quote(device_name, safe='')}")

    def close(self):
        with self.dashboard_lock:
            server, self.dashboard = self.dashboard, None
        try:
            if server is not None:
                try:
                    server.shutdown()
                finally:
                    try:
                        server.server_close()
                    finally:
                        server.dashboard.executor.shutdown(wait=False, cancel_futures=True)
        finally:
            close_sessions = getattr(self.sessions, "close", None)
            if callable(close_sessions):
                close_sessions()

    def output(self):
        if self.output_root is not None:
            self.output_root.mkdir(mode=0o700, exist_ok=True)
        return Path(mkdtemp(prefix="ui-workflow-", dir=self.output_root)) / "result"

    def invoke(self, name, params):
        if not isinstance(name, str) or name not in TOOLS:
            return tool_result({"code": "unknown_tool", "message": "The requested UI tool does not exist."}, error=True)
        try:
            validate(params, TOOLS[name][1], "arguments")
            if name == "ui_sessions":
                return tool_result({"sessions": self.sessions.sessions()})
            if name == "ui_coordinate":
                output = self.output()
                report = self.sessions.coordinate(params["scenario"], output, inputs=params.get("inputs"))
                return tool_result({"report": report, "evidence": str(output)}, error=report["status"] != "passed")

            device = self.sessions.device(params["device"])
            options = {key: value for key, value in params.items() if key != "device"}
            if name == "ui_screenshot":
                image = device.screenshot()
                return tool_result({"device": params["device"], "bytes": len(image)},
                                   content=[{"type": "image", "mimeType": "image/png",
                                             "data": base64.b64encode(image).decode("ascii")}])
            if name == "ui_live":
                status = device.live_status()
                summary = {"device": params["device"], **{key: status.get(key) for key in (
                    "supported", "enabled", "viewers", "max_viewers", "capturing", "fps")}}
                if params["action"] == "status":
                    return tool_result(summary)
                if not status.get("enabled"):
                    return tool_result({**summary, "code": "live_unavailable",
                                        "message": "Live view is not available on this device."}, error=True)
                link = self.watch_link(params["device"])
                opened = False
                if params.get("open_browser"):
                    import webbrowser
                    opened = bool(webbrowser.open(link))
                return tool_result({**summary, "url": link, "opened": opened,
                                    "note": "Loopback only. The link works on this machine while this MCP server "
                                            "runs. Give it only to the person at this machine."})
            if name == "ui_workflow":
                output = self.output()
                report = device.run(params["workflow"], output, inputs=params.get("inputs"))
                return tool_result({"report": report, "evidence": str(output)}, error=report["status"] != "passed")
            if name == "ui_assert":
                result = device.expect(params["expect"])
                return tool_result(result, error=not result["satisfied"])
            if name == "ui_capabilities":
                result = device.capabilities()
            elif name == "ui_inspect":
                result = device.inspect(**options)
            elif name == "ui_diff":
                result = device.diff(**options)
            elif name == "ui_settle":
                result = device.settle(**options)
            elif name == "ui_devices":
                result = device.devices(**options)
            elif name == "ui_reserve_device":
                result = device.reserve_device(**options)
            elif name == "ui_release_device":
                result = device.release_device(**options)
            elif name == "ui_takeover":
                act = params["action"]
                if act == "start":
                    result = device.takeover_start(reason=params.get("reason", "MCP Human Takeover"))
                elif act == "release":
                    result = device.takeover_release(hold_id=params.get("hold_id"))
                else:
                    result = device.takeover_status()
            elif name == "ui_action":
                result = device.action(params["command"], params.get("params"), request_id=params.get("request_id"))
            elif name == "ui_action_status":
                result = device.action_status(params["request_id"])
            elif name == "ui_health":
                result = device.health()
            elif name == "ui_extend":
                result = device.extend(params["minutes"])
            else:
                result = device.batch(params["steps"], request_id=params.get("request_id"),
                                      policy=params.get("policy"), timeout_ms=params.get("timeout_ms"))
            return tool_result(result, error=result.get("ok") is False)
        except ClientError as error:
            return tool_result(_safe_mcp_client_error(error), error=True)
        except (ValueError, KeyError, TypeError, OSError, RecursionError):
            return tool_result({"code": "invalid_arguments", "message": "The UI tool could not use the supplied input."}, error=True)

    @staticmethod
    def error(request_id, code, msg):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": msg}}

    def request(self, message):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return self.error(None, -32600, "Invalid request")
        method = message["method"]
        if "id" not in message:
            if method == "notifications/initialized" and self.phase == "initializing":
                self.phase = "ready"
            return None
        request_id = message["id"]
        params = message.get("params", {})
        if type(request_id) not in (int, str):
            return self.error(None, -32600, "Invalid request ID")
        if not isinstance(params, dict):
            return self.error(request_id, -32602, "Invalid request parameters")
        if method == "initialize" and self.phase == "new":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return self.error(request_id, -32602, "A protocol version is required")
            self.phase = "initializing"
            result = {"protocolVersion": version if version in SUPPORTED_VERSIONS else VERSION,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "ui-test-actions", "version": "1.0.0"}}
        elif method == "ping":
            result = {}
        elif self.phase != "ready":
            return self.error(request_id, -32002, "Initialize the MCP session first")
        elif method == "tools/list":
            if params.get("cursor") is not None:
                return self.error(request_id, -32602, "No additional tool page")
            result = {"tools": [{"name": name, "description": description, "inputSchema": schema}
                                for name, (description, schema) in TOOLS.items()]}
        elif method == "tools/call":
            result = self.invoke(params.get("name"), params.get("arguments", {}))
        else:
            return self.error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def serve(self, source, sink):
        sink_lock = threading.Lock()
        queue_lock = threading.Lock()
        done_cond = threading.Condition(queue_lock)
        device_queues = {}
        active_devices = set()
        in_flight = [0]

        def _write(obj):
            if obj is None:
                return
            encoded = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"
            with sink_lock:
                sink.write(encoded)
                sink.flush()

        def _drain_device(dev_key):
            try:
                while True:
                    with queue_lock:
                        q = device_queues.get(dev_key)
                        if not q:
                            device_queues.pop(dev_key, None)
                            active_devices.discard(dev_key)
                            done_cond.notify_all()
                            return
                        message = q.popleft()
                    try:
                        _write(self.request(message))
                    finally:
                        with queue_lock:
                            in_flight[0] -= 1
                            done_cond.notify_all()
            except BaseException:
                with queue_lock:
                    q = device_queues.pop(dev_key, None)
                    if q:
                        in_flight[0] -= len(q)
                    active_devices.discard(dev_key)
                    done_cond.notify_all()
                raise

        def _wait_all_drained():
            with queue_lock:
                while in_flight[0] > 0 or active_devices:
                    done_cond.wait(timeout=0.5)

        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="uita-mcp") as pool:
            while line := source.readline(MAX_REQUEST + 1):
                if len(line) > MAX_REQUEST:
                    while line and not line.endswith(b"\n"):
                        line = source.readline(MAX_REQUEST + 1)
                    _write(self.error(None, -32600, "Request exceeds the transport limit"))
                    continue
                try:
                    message = json.loads(line)
                except (ValueError, RecursionError):
                    _write(self.error(None, -32700, "Parse error"))
                    continue
                params = message.get("params") if isinstance(message, dict) else None
                args = params.get("arguments") if isinstance(params, dict) else None
                dev_key = args.get("device") if isinstance(args, dict) and isinstance(args.get("device"), str) and args.get("device") else None
                is_async_device_tool = (
                    self.phase == "ready"
                    and isinstance(message, dict)
                    and message.get("jsonrpc") == "2.0"
                    and message.get("method") == "tools/call"
                    and "id" in message
                    and type(message.get("id")) in (int, str)
                    and dev_key is not None
                )
                if is_async_device_tool:
                    with queue_lock:
                        q = device_queues.get(dev_key)
                        if q is None:
                            q = deque()
                            device_queues[dev_key] = q
                        q.append(message)
                        in_flight[0] += 1
                        if dev_key not in active_devices:
                            active_devices.add(dev_key)
                            pool.submit(_drain_device, dev_key)
                else:
                    # Global/multi-device calls (e.g. ui_coordinate, ui_devices) wait for
                    # pending per-device actions to finish so they never race on shared seats.
                    if isinstance(message, dict) and message.get("method") == "tools/call":
                        _wait_all_drained()
                    _write(self.request(message))
            _wait_all_drained()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=Path, required=True)
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    server = None
    try:
        server = MCP(SessionGroup.open(args.sessions), args.output_root)
        server.serve(sys.stdin.buffer, sys.stdout.buffer)
    except (ClientError, OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 1
    finally:
        if server is not None:
            try:
                server.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
