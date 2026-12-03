import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from agent import ClientError
from contract import COMMANDS
from workflow import compile_workflow, read_mapping, replay, source_workflow


def capabilities(target="linux"):
    return {"target": target, "commands": COMMANDS}


class WorkflowTest(unittest.TestCase):
    def test_compiles_declared_inputs_and_refuses_unsupported_steps_before_execution(self):
        workflow = {"version": 1, "inputs": ["value"], "steps": [
            {"action": {"command": "text.insert", "params": {"text": {"input": "value"}, "replace": True}}},
            {"action": {"command": "pointer.click", "params": {"x": 15, "y": 19}}},
        ]}
        value = "مرحبًا 🌍"
        compiled = compile_workflow(workflow, {"value": value}, capabilities())
        self.assertEqual(compiled[0]["action"]["params"]["text"], value)
        with self.assertRaisesRegex(ValueError, "declared inputs"):
            compile_workflow(workflow, {}, capabilities())
        with self.assertRaisesRegex(ValueError, "does not provide"):
            compile_workflow(workflow, {"value": value}, {
                "target": "linux", "commands": {"text.insert": COMMANDS["text.insert"]},
            })

    def test_visual_wait_references_only_an_earlier_recorded_frame(self):
        plan = {"version": 1, "steps": [
            {"action": {"command": "visual.sample"}, "save_as": "frame_1"},
            {"action": {"command": "visual.wait", "params": {"baseline": "frame_1", "condition": "changed"}}},
        ]}
        self.assertEqual(compile_workflow(plan, {}, capabilities()), plan["steps"])
        plan["steps"].reverse()
        with self.assertRaisesRegex(ValueError, "earlier saved baseline"):
            compile_workflow(plan, {}, capabilities())

    def test_recorded_coordinates_reject_a_different_target(self):
        source = {"version": 1, "target": "linux", "inputs": [], "events": [
            {"action": {"legacy": {"action": "click", "x": 15, "y": 19}}, "display": [1280, 800]},
        ]}
        plan = source_workflow(source)
        self.assertEqual(compile_workflow(plan, {}, capabilities()), plan["steps"])
        with self.assertRaisesRegex(ValueError, "original target"):
            compile_workflow(plan, {}, capabilities("macos"))

    def test_export_preserves_verified_transitions_and_finish_checks(self):
        check = {"element": {"selector": {"role": "text", "text": "Saved"}, "state": "present"}}
        source = {"version": 1, "status": "passed", "target": "linux", "steps": [
            {"outcome": "already_satisfied", "plan": {"summary": "skipped"}},
            {"outcome": "passed", "plan": {"summary": "save", "action": {"selector": {"name": "Save"}}, "expect": check}},
            {"outcome": "finished", "plan": {"summary": "done", "finish": True, "expect": check}},
        ]}
        workflow = source_workflow(source)
        self.assertEqual(workflow["steps"][-1], {"summary": "done", "expect": check})
        self.assertEqual(compile_workflow(workflow, {}, capabilities("windows")), workflow["steps"])
        source["status"] = "unexpected_state"
        with self.assertRaisesRegex(ValueError, "passed exploration report"):
            source_workflow(source)

    def test_expands_reusable_blocks_with_inputs(self):
        plan = {"version": 1, "inputs": ["shortcut"], "steps": [{"use": "save"}, {"use": "save"}],
                "blocks": {"save": [{"action": {"command": "keyboard.press", "params": {"keys": {"input": "shortcut"}}}}]}}
        stages = compile_workflow(plan, {"shortcut": ["ctrl", "s"]}, capabilities())
        self.assertEqual(len(stages), 2)
        self.assertEqual(stages[1]["action"]["params"]["keys"], ["ctrl", "s"])

    def test_rejects_excessive_document_nesting_before_binding(self):
        nested = []
        for _ in range(45):
            nested = [nested]
        with TemporaryDirectory() as directory:
            path = Path(directory) / "workflow.yaml"
            path.write_text(json.dumps({"steps": nested}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "nested values"):
                read_mapping(path)

    def _run_timeout_replay(self, postcondition_outcome):
        """Simulate an iOS alert confirmation returning 504 driver_timeout (#70) and verify postcondition reporting."""
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24
        dispatched = []

        class FakeClient:
            def identify(self):
                return {"target": "ios"}

            def fetch(self, path, body=None, retries=2):
                if path == "/v2/capabilities":
                    return json.dumps(capabilities("ios")).encode("utf-8")
                if path == "/v1/screenshot":
                    return png
                raise AssertionError(f"Unexpected fetch: {path}")

            def command(self, name, params):
                dispatched.append((name, params))
                if name == "element.perform_action":
                    return {"ok": False, "error": {"code": "driver_timeout", "message": "AXe timed out"}}
                if name == "element.wait":
                    if postcondition_outcome == "observed":
                        return {"ok": True, "result": {"matched": 1}}
                    if postcondition_outcome == "absent":
                        raise ClientError(
                            "Wait timed out",
                            status=408,
                            payload={"ok": False, "error": {"code": "wait_timeout"}},
                        )
                    if postcondition_outcome == "read_timeout":
                        raise ClientError(
                            "Driver timed out during read",
                            status=504,
                            payload={"ok": False, "error": {"code": "driver_timeout"}},
                        )
                raise AssertionError(f"Unexpected command: {name}")

        wf = {
            "version": 1,
            "steps": [
                {
                    "summary": "Confirm native delete alert",
                    "action": {
                        "command": "element.perform_action",
                        "params": {"selector": {"name": "Delete"}, "action": "click"},
                    },
                    "expect": {
                        "element": {
                            "selector": {"resource_id": "gallery.dialog.state", "text": "Dialog: confirmed"},
                            "state": "present",
                        },
                        "timeout_ms": 5000,
                    },
                }
            ],
        }
        with TemporaryDirectory() as td:
            out = Path(td) / "replay-out"
            report = replay(FakeClient(), wf, {}, out)
            disk_report = json.loads((out / "report.json").read_text(encoding="utf-8"))
        return report, disk_report, dispatched

    def test_replay_records_observed_postcondition_after_504_driver_timeout_without_retrying_mutation(self):
        report, disk_report, dispatched = self._run_timeout_replay("observed")
        self.assertEqual(report["status"], "diverged")
        self.assertEqual(report["driver_error"], "driver_timeout")
        self.assertEqual(report["postcondition"]["status"], "observed")
        self.assertEqual(report["steps"][0]["stage"], "action")
        self.assertEqual(report["steps"][0]["postcondition"]["status"], "observed")
        self.assertEqual(disk_report["postcondition"]["status"], "observed")
        # Mutation was issued strictly ONCE (no retry!), followed by read-only element.wait capped at <=2500ms
        mutations = [c for c in dispatched if c[0] == "element.perform_action"]
        reads = [c for c in dispatched if c[0] == "element.wait"]
        self.assertEqual(len(mutations), 1)
        self.assertEqual(len(reads), 1)
        self.assertLessEqual(reads[0][1]["timeout_ms"], 2500)

    def test_replay_records_absent_and_read_timeout_postconditions_accurately(self):
        rep_absent, _, disp_absent = self._run_timeout_replay("absent")
        self.assertEqual(rep_absent["status"], "diverged")
        self.assertEqual(rep_absent["driver_error"], "driver_timeout")
        self.assertEqual(rep_absent["postcondition"]["status"], "absent")
        self.assertEqual(sum(1 for c in disp_absent if c[0] == "element.perform_action"), 1)

        rep_rto, _, disp_rto = self._run_timeout_replay("read_timeout")
        self.assertEqual(rep_rto["status"], "diverged")
        self.assertEqual(rep_rto["driver_error"], "driver_timeout")
        self.assertEqual(rep_rto["postcondition"]["status"], "read_timeout")
        self.assertEqual(rep_rto["postcondition"]["driver_error"], "driver_timeout")
        self.assertEqual(sum(1 for c in disp_rto if c[0] == "element.perform_action"), 1)
