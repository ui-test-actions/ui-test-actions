"""Serve the live UI toolkit over local MCP stdio."""

import argparse
import base64
import json
from pathlib import Path
import re
import sys
from tempfile import mkdtemp

from agent import ClientError
from contract import BATCH_REQUEST, BOOLEAN, OBSERVATION_FORMAT, OPERATION_REQUEST, SETTLE_MODE, choice, integer, obj, string, validate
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
        obj(("device",), device=DEVICE, limit=integer(1, 1200), format=OBSERVATION_FORMAT,
            interactive_only=BOOLEAN, visible_only=BOOLEAN, max_depth=integer(1, 64),
            force_refresh=BOOLEAN, ref_all=BOOLEAN),
    ),
    "ui_diff": (
        "Compute a token-efficient structural diff against a previous snapshot generation.",
        obj(("device",), device=DEVICE, from_generation=integer(1, 2147483647),
            from_snapshot_id=string(128), format=OBSERVATION_FORMAT, force_refresh=BOOLEAN),
    ),
    "ui_settle": (
        "Wait for the UI to settle automatically with volatile-widget quarantine.",
        obj(("device",), device=DEVICE, mode=SETTLE_MODE, quiet_ms=integer(50, 5000),
            timeout_ms=integer(100, 30000),
            return_format=choice("none", "compact", "summary", "diff", "full")),
    ),
    "ui_devices": (
        "List discovered physical devices, emulators, and simulators with readiness metadata.",
        obj(("device",), device=DEVICE, platform=choice("all", "android", "ios"), probe=BOOLEAN),
    ),
    "ui_reserve_device": (
        "Acquire or renew an exclusive decentralized device lease.",
        obj(("device",), device=DEVICE, device_key=string(256), agent_id=string(128),
            ttl_ms=integer(5000, 3600000), wait_ms=integer(0, 60000)),
    ),
    "ui_release_device": (
        "Release a decentralized device lease.",
        obj(("device",), device=DEVICE, device_key=string(256), lease_id=string(128),
            fence_token=integer(1, 2147483647)),
    ),
    "ui_takeover": (
        "Start, release, or inspect Human Takeover pause on the device.",
        obj(("device", "action"), device=DEVICE, action=choice("start", "release", "status"),
            reason=string(512), hold_id=string(128)),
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
        content = [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]
    return {"content": content, "structuredContent": value, "isError": error}


class MCP:
    def __init__(self, sessions, output_root=None):
        self.sessions = sessions
        self.output_root = output_root
        self.phase = "new"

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
            if name == "ui_screenshot":
                image = device.screenshot()
                return tool_result({"device": params["device"], "bytes": len(image)},
                                   content=[{"type": "image", "mimeType": "image/png",
                                             "data": base64.b64encode(image).decode("ascii")}])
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
                result = device.inspect(
                    params.get("limit", 200),
                    format=params.get("format", "full"),
                    interactive_only=params.get("interactive_only", False),
                    visible_only=params.get("visible_only", False),
                    max_depth=params.get("max_depth"),
                    force_refresh=params.get("force_refresh", False),
                    ref_all=params.get("ref_all", False),
                )
            elif name == "ui_diff":
                result = device.diff(
                    from_generation=params.get("from_generation"),
                    from_snapshot_id=params.get("from_snapshot_id"),
                    format=params.get("format", "compact"),
                    force_refresh=params.get("force_refresh", False),
                )
            elif name == "ui_settle":
                result = device.settle(
                    mode=params.get("mode", "normal"),
                    quiet_ms=params.get("quiet_ms"),
                    timeout_ms=params.get("timeout_ms"),
                    return_format=params.get("return_format", "none"),
                )
            elif name == "ui_devices":
                result = device.devices(platform=params.get("platform", "all"), probe=params.get("probe", True))
            elif name == "ui_reserve_device":
                result = device.reserve_device(
                    device_key=params.get("device_key"),
                    agent_id=params.get("agent_id"),
                    ttl_ms=params.get("ttl_ms", 60000),
                    wait_ms=params.get("wait_ms", 0),
                )
            elif name == "ui_release_device":
                result = device.release_device(
                    device_key=params.get("device_key"),
                    lease_id=params.get("lease_id"),
                    fence_token=params.get("fence_token"),
                )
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
            data = error.payload.get("error", {}) if isinstance(error.payload, dict) else {}
            code = data.get("code", "") if isinstance(data, dict) else ""
            if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                code = "runner_unavailable" if not error.status else "runner_rejected"
            message = ("The session could not be reached." if not error.status else
                       f"The runner returned HTTP {error.status} ({code}).")
            return tool_result({"code": code, "http_status": error.status, "message": message}, error=True)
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
        while line := source.readline(MAX_REQUEST + 1):
            try:
                if len(line) > MAX_REQUEST:
                    while line and not line.endswith(b"\n"):
                        line = source.readline(MAX_REQUEST + 1)
                    result = self.error(None, -32600, "Request exceeds the transport limit")
                else:
                    result = self.request(json.loads(line))
            except (ValueError, RecursionError):
                result = self.error(None, -32700, "Parse error")
            if result is not None:
                sink.write(json.dumps(result).encode("utf-8") + b"\n")
                sink.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=Path, required=True)
    parser.add_argument("--output-root", type=Path)
    args = parser.parse_args()
    try:
        MCP(SessionGroup.open(args.sessions), args.output_root).serve(sys.stdin.buffer, sys.stdout.buffer)
    except (ClientError, OSError, ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
