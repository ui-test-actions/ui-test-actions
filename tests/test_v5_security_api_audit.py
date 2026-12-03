import io
import json
from email.message import Message
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from agent import ClientError
from contract import COMMANDS, CommandError, number, obj, validate
from dashboard import Handler
from diagnose import shape_tree
from exchange import Exchange
from explore import Exploration
from mcp_server import MCP, TOOLS
import ui
from ui_sdk import LiveUI
from workflow import compile_workflow, read_mapping, replay, source_workflow


class SecurityApiAudit(TestCase):
    def test_exchange_validates_direct_call_before_io(self):
        with TemporaryDirectory() as temp:
            exchange = Exchange(Path(temp) / "exchange")
            for name in ("../other", "sub/path", "bad:name", "NUL.txt"):
                with self.subTest(name=name), self.assertRaises(CommandError):
                    exchange.execute("files.stage", {"name": name, "base64": ""})
            self.assertEqual(list(exchange.directory.iterdir()), [])

    def test_unknown_key_is_absent_from_errors_and_details(self):
        with self.assertRaises(CommandError) as caught:
            validate({"private value": True}, obj(), "params")
        self.assertNotIn("private value", str(caught.exception))
        self.assertEqual(caught.exception.details, {"field": "params", "reason": "unknown_field"})

    def test_large_integer_obeys_numeric_schema(self):
        with self.assertRaises(CommandError) as caught:
            validate(10**400, number(0, 1), "ratio")
        self.assertEqual(caught.exception.details["reason"], "out_of_range")

    def test_replay_failure_omits_remote_error_text(self):
        client = Mock()
        client.identify.side_effect = ClientError("private value", 401, {"error": {"code": "private value"}})
        client.fetch.side_effect = ClientError("capture unavailable")
        with TemporaryDirectory() as temp:
            output = Path(temp) / "out"
            report = replay(client, {}, {}, output)
            self.assertEqual(report["driver_error"], "runner_error")
            self.assertNotIn("private value", (output / "report.json").read_text())

    def test_dashboard_checks_single_bearer_and_constant_time_comparison(self):
        handler = Mock()
        handler.server.server_port = 10000
        handler.server.dashboard.token = "a" * 64
        handler.path = "/api/devices"
        handler.headers = Message()
        handler.headers["Host"] = "127.0.0.1:10000"
        bearer = "Bearer " + "a" * 64
        handler.headers["Authorization"] = bearer
        with patch("dashboard.compare_digest", return_value=True) as compare:
            Handler.route(handler)
            compare.assert_called_once_with(bearer, bearer)
        handler.headers["Authorization"] = bearer
        Handler.route(handler)
        self.assertEqual(handler.error.call_args.args[:2], (401, "unauthorized"))

    def test_dashboard_rejects_ambiguous_body_before_reading(self):
        handler = Mock()
        handler.headers = Message()
        handler.headers["Content-Length"] = "2"
        handler.headers["Content-Length"] = "2"
        with self.assertRaises(ValueError):
            Handler.write_api(handler, Mock(), [])
        handler.rfile.read.assert_not_called()

    def test_runner_data_stays_in_browser_text_sinks(self):
        root = Path(__file__).resolve().parents[1]
        for filename in ("dashboard_assets/dashboard.js", "client.html"):
            source = (root / filename).read_text()
            self.assertIn("textContent", source)
            self.assertNotIn("innerHTML", source)
            self.assertNotIn("insertAdjacentHTML", source)

    @skipUnless(find_spec("yaml"), "requires optional YAML parser")
    def test_aliases_are_checked_before_construction(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "plan.yaml"
            path.write_text("base: &base {limit: 1}\ncopy: {<<: *base}\n")
            self.assertEqual(read_mapping(path)["copy"], {"limit": 1})
            path.write_text("items: &items [*items]\n")
            with self.assertRaisesRegex(ValueError, "nested values"):
                read_mapping(path)

    def test_mcp_and_python_sdk_use_http_diff_fields(self):
        self.assertEqual({k: v for k, v in TOOLS["ui_diff"][1]["properties"].items() if k != "device"},
                         COMMANDS["tree.diff"]["properties"])
        group = Mock()
        client = Mock()
        group.device.return_value = LiveUI(client)
        client.command.return_value = {"ok": True}
        result = MCP(group).invoke("ui_diff", {"device": "lab", "window_id": "window", "include_hidden": False})
        self.assertFalse(result["isError"])
        params = client.command.call_args.args[1]
        self.assertEqual(params["window_id"], "window")
        self.assertIs(params["include_hidden"], False)

    def test_cli_forwards_batch_options(self):
        with TemporaryDirectory() as temp:
            batch = Path(temp) / "batch.json"
            steps = [{"command": "device.info", "step_id": "device"}]
            batch.write_text(json.dumps({"request_id": "run", "policy": "continue_on_error",
                                         "timeout_ms": 1500, "steps": steps}))
            with (patch("ui.SessionGroup.open") as group, patch("sys.stdout", io.StringIO()),
                  patch("sys.argv", ["ui", "--sessions", "sessions", "batch", "lab", str(batch)])):
                device = group.return_value.device.return_value
                device.batch.return_value = {"ok": True}
                self.assertEqual(ui.main(), 0)
                device.batch.assert_called_once_with(steps, request_id="run", policy="continue_on_error",
                                                     timeout_ms=1500)

    def test_shape_artifact_omits_arbitrary_nested_values(self):
        node = {"role": "private value", "visible": "private value", "bounds": {"x": 1, "y": 2,
                "height": 3, "width": 4, "label": "private value"}}
        tree = shape_tree({"nodes": [node], "truncated": "private value"})
        self.assertNotIn("private value", json.dumps(tree))
        self.assertEqual(tree["nodes"][0]["bounds"]["width"], 4)

    def test_exploration_exports_typed_text_as_replay_input(self):
        expect = {"pixel": {"x": 1, "y": 1, "rgb": [1, 2, 3]}}
        action = {"command": "text.insert", "params": {"text": "private value"}}
        planner = Mock(side_effect=[{"summary": "Enter value", "action": action, "expect": expect},
                                    {"summary": "Finish", "finish": True, "expect": expect}])
        client = Mock()
        client.identify.return_value = {"target": "linux"}
        client.fetch.return_value = json.dumps({"commands": COMMANDS})
        with TemporaryDirectory() as temp:
            runner = Exploration(client, planner, Path(temp) / "output", "Check form", 2)
            with (patch.object(runner, "observe", return_value={"state": "sample"}),
                  patch.object(runner, "check", side_effect=[False, True, True]),
                  patch.object(runner, "act") as act):
                report = runner.run(None)
            act.assert_called_once_with(action)
            self.assertNotIn("private value", json.dumps(report))
            workflow = source_workflow(report)
            inputs = {workflow["inputs"][0]: "replacement"}
            steps = compile_workflow(workflow, inputs, {"target": "linux", "commands": COMMANDS})
            self.assertEqual(steps[0]["action"]["params"]["text"], "replacement")

    def test_sdk_rejects_invalid_status_id_before_transport(self):
        client = Mock()
        with self.assertRaises(CommandError):
            LiveUI(client).action_status("invalid/id")
        client.action_status.assert_not_called()
