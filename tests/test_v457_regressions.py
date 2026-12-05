"""v4.5.7 regressions: a failed replay action keeps its timing and identifiers in report.json (#84)."""

import json
import tempfile
import unittest
from pathlib import Path

from agent import ClientError
from contract import COMMANDS
from explore import PNG
from workflow import replay


class StaleClickClient:
    """A session whose element.click is rejected during stale-target validation, before any tap is sent."""

    def __init__(self):
        self.clicks = 0
        self.taps = 0

    def identify(self):
        return {"target": "ios"}

    def fetch(self, path, *args, **kwargs):
        if path == "/v1/screenshot":
            return PNG + b"\0" * 32
        if path == "/v2/capabilities":
            commands = {name: COMMANDS[name] for name in ("element.find", "element.click", "tree.snapshot")}
            return json.dumps({"target": "ios", "commands": commands}).encode()
        raise AssertionError(path)

    def command(self, action, params):
        if action == "element.find":
            return {"ok": True, "result": {"matched": 1, "nodes": [{"id": "e42"}], "snapshot_id": "snap-7"}}
        if action == "element.click":
            self.clicks += 1
            return {"ok": False, "request_id": "req-34", "error": {
                "code": "stale_snapshot", "message": "The target changed after inspection.",
                "details": {"snapshot_id": "snap-7", "live_snapshot_id": "snap-9", "element_id": "e42",
                            "reason": "target_changed", "field_value": "typed secret", "label": "Cancel files"}}}
        raise AssertionError(action)


class FailedActionReportTest(unittest.TestCase):
    def test_a_rejected_click_is_timed_and_correlatable_without_text(self):
        client = StaleClickClient()
        workflow = {"version": 1, "steps": [{"action": {"selector": {"role": "button", "name": "Cancel"}}}]}
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "out"
            report = replay(client, workflow, {}, output)
            written = (output / "report.json").read_text()

        self.assertEqual(report["status"], "diverged")
        self.assertEqual(report["driver_error"], "stale_snapshot")
        self.assertEqual(report["driver_request_id"], "req-34")
        self.assertEqual(report["driver_error_details"], {
            "reason": "target_changed", "element_id": "e42", "snapshot_id": "snap-7", "live_snapshot_id": "snap-9"})
        step = report["steps"][0]
        self.assertEqual(step["stage"], "action")
        self.assertIsInstance(step["client_action_ms"], float)
        self.assertEqual(step["attempted"], {"command": "element.click", "element_id": "e42", "snapshot_id": "snap-7"})
        self.assertEqual(client.clicks, 1, "the rejected click is not retried")
        self.assertNotIn("typed secret", written)
        self.assertNotIn("Cancel files", written)

    def test_a_click_without_a_live_snapshot_still_names_the_attempted_one(self):
        client = StaleClickClient()
        original = client.command

        def mismatch(action, params):
            result = original(action, params)
            if action == "element.click":
                result["error"]["details"] = {"snapshot_id": "snap-7", "element_id": "e42",
                                              "reason": "snapshot_id_mismatch"}
            return result

        client.command = mismatch
        workflow = {"version": 1, "steps": [{"action": {"selector": {"role": "button", "name": "Cancel"}}}]}
        with tempfile.TemporaryDirectory() as temporary:
            report = replay(client, workflow, {}, Path(temporary) / "out")
        self.assertEqual(report["driver_error_details"]["reason"], "snapshot_id_mismatch")
        self.assertNotIn("live_snapshot_id", report["driver_error_details"])
        self.assertEqual(report["steps"][0]["attempted"]["snapshot_id"], "snap-7")

    def test_unsafe_identifiers_are_dropped(self):
        client = StaleClickClient()
        original = client.command

        def odd(action, params):
            result = original(action, params)
            if action == "element.click":
                result["request_id"] = "has spaces and text"
                result["error"]["details"] = {"snapshot_id": "a b c", "element_id": "e42", "reason": "x" * 200}
            return result

        client.command = odd
        workflow = {"version": 1, "steps": [{"action": {"selector": {"role": "button", "name": "Cancel"}}}]}
        with tempfile.TemporaryDirectory() as temporary:
            report = replay(client, workflow, {}, Path(temporary) / "out")
        self.assertNotIn("driver_request_id", report)
        self.assertEqual(report["driver_error_details"], {"element_id": "e42"})


if __name__ == "__main__":
    unittest.main()
