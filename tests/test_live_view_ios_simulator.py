"""Unit tests for the iOS Simulator and macOS live-view measurement harness.

Only the pure parent-side machinery is exercised here: command bookkeeping, typed-text read-back, viewer aggregation,
thread samples and the correctness checks. No simulator, Pillow, AXe or XCTest runner is needed, so these tests run
on every platform with the standard library alone.
"""

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "verification"))

import live
import live_view_ios_simulator as harness  # noqa: E402
from agent import ClientError  # noqa: E402


class FakeClient:
    """Records commands and returns a fixed result, or raises a scripted error."""

    def __init__(self, results=None, errors=None):
        self.results = results or {}
        self.errors = errors or {}
        self.calls = []

    def command(self, name, params, request_id=None, **_kwargs):
        self.calls.append((name, params))
        if name in self.errors:
            raise self.errors[name]
        return {"ok": True, "request_id": request_id, "result": self.results.get(name, {})}


def key_frame(seq, kind="key", age_ms=12, wait_ms=0):
    return live.encode_frame({"v": 1, "seq": seq, "kind": kind, "age_ms": age_ms, "wait_ms": wait_ms}, b"\xff\xd8\xffx")


class CommandRunnerTests(unittest.TestCase):
    def test_latency_and_failures_are_recorded_per_command(self):
        runner = harness.CommandRunner()
        client = FakeClient(results={"tree.snapshot": {"nodes": []}},
                            errors={"pointer.click": ClientError("missing", 404, {"error": {"code": "element_not_found"}})})
        self.assertIsNotNone(runner.run(client, "tree.snapshot", {}))
        self.assertIsNotNone(runner.run(client, "tree.snapshot", {}))
        self.assertIsNone(runner.run(client, "pointer.click", {"x": 1, "y": 1}, optional=True))
        report = runner.report()
        self.assertEqual(report["commands"], 3)
        self.assertEqual(report["command_latency_by_name"]["tree.snapshot"]["count"], 2)
        self.assertEqual(report["command_failures"], [])
        self.assertEqual(len(report["optional_failures"]), 1)
        self.assertIsNotNone(report["command_ms_p50"])

    def test_client_errors_are_classified_with_status_and_code(self):
        runner = harness.CommandRunner()
        client = FakeClient(errors={"pointer.click": ClientError("busy", 429, {"error": {"code": "session_busy"}})})
        self.assertIsNone(runner.run(client, "pointer.click", {"x": 1, "y": 1}))
        failure = runner.report()["command_failures"][0]
        self.assertEqual((failure["status"], failure["code"]), (429, "session_busy"))


class TypedProbeTests(unittest.TestCase):
    def test_exact_read_back_passes(self):
        client = FakeClient()
        runner = harness.CommandRunner()
        typed = {}

        def command(name, params, request_id=None, **_kwargs):
            if name == "text.insert":
                typed[params["text"]] = True
                return {"ok": True, "result": {"text_verification": "verified"}}
            value = next(iter(typed), "") if typed else None
            return {"ok": True, "result": {"nodes": [{"value": value}]}}

        client.command = command
        probe = harness.typed_probe(client, runner, "phase")
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["read_back"], probe["text"])
        self.assertEqual(probe["text_verification"], "verified")

    def test_a_different_value_is_reported_not_swallowed(self):
        client = FakeClient()
        client.command = lambda name, params, request_id=None, **_kwargs: {
            "ok": True, "result": {"nodes": [{"value": "something else"}]}}
        probe = harness.typed_probe(client, harness.CommandRunner(), "phase")
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["reason"], "different")

    def test_a_missing_field_is_reported(self):
        client = FakeClient(results={"element.find": {"nodes": []}})
        probe = harness.typed_probe(client, harness.CommandRunner(), "phase")
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["reason"], "field_missing")


class CommandMixTests(unittest.TestCase):
    def test_the_cycle_maps_to_real_commands(self):
        geometry = {"tap": [10, 20], "swipe": [1, 2, 3, 4]}
        self.assertEqual(harness._command_params("tap", geometry, "x")[0], "pointer.click")
        self.assertEqual(harness._command_params("tap", geometry, "x")[1], {"x": 10, "y": 20})
        self.assertEqual(harness._command_params("swipe", geometry, "x")[1]["end_y"], 4)
        self.assertEqual(harness._command_params("screenshot.capture", geometry, "x")[1]["bind_snapshot"], False)
        self.assertEqual(harness._command_params("text", geometry, "x")[1]["selector"],
                         {"resource_id": "fixture.field"})
        self.assertEqual(harness._command_params("device.biometric", geometry, "x")[1]["action"], "enroll")

    def test_a_finished_window_returns_the_typed_read_back(self):
        client = FakeClient()

        def command(name, params, request_id=None, **_kwargs):
            if name == "element.find":
                return {"ok": True, "result": {"nodes": [{"value": "held"}]}}
            if name == "text.insert":
                return {"ok": True, "result": {"text_verification": "verified"}}
            return {"ok": True, "result": {}}

        client.command = command
        stop = threading.Event()
        stop.set()
        result = harness.ios_command_work(client, {"tap": [1, 1], "swipe": [1, 1, 2, 2]}, "baseline")(stop)
        self.assertIn("typed_readback", result)
        self.assertFalse(result["typed_readback"]["ok"])
        self.assertEqual(result["command_failures"], [])


class SystemSheetTests(unittest.TestCase):
    def test_the_sheet_is_opened_observed_and_dismissed(self):
        answers = [{"present": False}, {"present": True, "type": "alert", "title": "Allow Photos", "buttons": []},
                   {"present": False}]
        client = FakeClient()

        def command(name, params, request_id=None, **_kwargs):
            if name == "alert.present":
                return {"ok": True, "result": answers.pop(0)}
            return {"ok": True, "result": {}}

        client.command = command
        result = harness.system_sheet_work(client, harness.APP_DEFAULT)(threading.Event())
        self.assertTrue(result["deeplink_ok"])
        self.assertTrue(result["present"])
        self.assertTrue(result["dismissed"])
        self.assertTrue(result["cleared"])
        self.assertEqual(result["title"], "Allow Photos")
        self.assertEqual(result["command_failures"], [])

    def test_a_sheet_that_never_appears_is_only_optional(self):
        client = FakeClient(results={"alert.present": {"present": False}})
        runner = harness.system_sheet_work(client, harness.APP_DEFAULT)
        stop = threading.Event()
        stop.set()
        result = runner(stop)
        self.assertFalse(result["present"])
        self.assertIsNone(result["dismissed"])
        self.assertEqual(result["command_failures"], [])


class CrowdTests(unittest.TestCase):
    def test_viewers_aggregate_frames_rate_latency_and_leave(self):
        stop = threading.Event()
        barrier = threading.Barrier(2)
        lock = threading.Lock()
        completed = []

        class Viewer:
            def __init__(self):
                self.seq = 0
                self.left = []

            def live_frame(self, viewer, after, *, edge, fps, wait_ms):
                if self.seq >= 3:
                    # Keep polling like a real viewer until the other one has delivered its third frame.
                    stop.wait(5)
                    return live.encode_frame({"v": 1, "seq": self.seq, "kind": "idle"}, b"")
                barrier.wait(timeout=5)
                self.seq += 1
                with lock:
                    completed.append(viewer)
                    if len(completed) >= 6:
                        stop.set()
                return key_frame(self.seq)

            def live_leave(self, viewer):
                self.left.append(viewer)

        first, second = Viewer(), Viewer()
        result = harness.crowd([first, second], ["viewer-one", "viewer-two"])(stop)
        self.assertEqual(result["viewers"], 2)
        self.assertEqual(result["frames"], 6)
        self.assertGreater(result["fps"], 0)
        self.assertEqual(result["viewer_errors"], [])
        self.assertIsNotNone(result["latency_ms_p50"])
        self.assertGreater(result["left_at"], 0)
        self.assertEqual(first.left, ["viewer-one"])
        self.assertEqual(second.left, ["viewer-two"])


class ThreadLogTests(unittest.TestCase):
    def test_only_new_samples_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "metrics.jsonl")
            log = harness.ThreadLog(path)
            path.write_text(json.dumps({"threads": 4, "capture": False, "names": ["main"]}) + "\n")
            log.begin()
            with path.open("a") as handle:
                handle.write(json.dumps({"threads": 7, "capture": True, "names": ["main", "uita-live-capture"]}) + "\n")
                handle.write("not json\n")
                handle.write(json.dumps({"threads": 6, "capture": False, "names": ["main"]}) + "\n")
            sample = log.end()
            self.assertEqual(sample["samples"], 2)
            self.assertEqual(sample["threads_peak"], 7)
            self.assertTrue(sample["capture_thread_seen"])
            self.assertIn("uita-live-capture", sample["thread_names"])


def valid_ios_report():
    idle = {"live": {"threads_started": 0, "captures": 0, "capturing": False}}
    watched = {"typed_readback": {"ok": True, "text": "live watched", "reason": None},
               "command_failures": [], "command_ms_p50": 4.0}
    return {
        "idle_before": idle,
        "commands_without_viewer": {"typed_readback": {"ok": True, "text": "live baseline"}, "command_failures": []},
        "one_viewer": {"frames": 4, "key_frames": 1, "delta_frames": 3, "fps": 9.8, "latency_ms_p50": 40},
        "one_viewer_with_commands": watched,
        "four_viewers_with_commands": {"typed_readback": {"ok": True, "text": "live crowded"},
                                       "command_failures": []},
        "system_sheet_with_viewer": {"present": True, "left_at": 0.0, "optional_failures": []},
        "retire": {"seconds": 1.7, "capturing": False},
        "live_after_watching": {"captures": 12, "seq": 12},
        "idle_after": {"live": {"captures": 12, "capturing": False}},
        "live_final": {"captures": 12},
    }


class CheckTests(unittest.TestCase):
    def test_a_healthy_report_passes_every_check(self):
        self.assertTrue(all(harness.ios_checks(valid_ios_report()).values()))

    def test_a_capture_before_a_viewer_fails(self):
        report = valid_ios_report()
        report["idle_before"]["live"].update(threads_started=1, captures=1, capturing=True)
        self.assertFalse(harness.ios_checks(report)["no_capture_before_viewer"])

    def test_a_capture_after_the_last_viewer_fails(self):
        report = valid_ios_report()
        report["idle_after"]["live"]["captures"] = 13
        self.assertFalse(harness.ios_checks(report)["no_capture_after_retire"])

    def test_a_slow_retirement_fails(self):
        report = valid_ios_report()
        report["retire"]["seconds"] = 9.0
        self.assertFalse(harness.ios_checks(report)["retired_within_5s"])

    def test_a_busy_session_lock_fails(self):
        report = valid_ios_report()
        report["one_viewer_with_commands"]["command_failures"] = [
            {"command": "pointer.click", "status": 429, "code": "session_busy"}]
        checks = harness.ios_checks(report)
        self.assertFalse(checks["no_live_view_command_failures"])
        self.assertEqual(len(harness.live_view_faults(report)), 1)

    def test_a_gateway_timeout_fails(self):
        report = valid_ios_report()
        report["four_viewers_with_commands"]["command_failures"] = [
            {"command": "screenshot.capture", "status": 504, "code": "backend_timeout"}]
        self.assertFalse(harness.ios_checks(report)["no_live_view_command_failures"])

    def test_an_unrelated_command_failure_still_fails_but_is_not_live_attributable(self):
        report = valid_ios_report()
        report["commands_without_viewer"]["command_failures"] = [
            {"command": "tree.snapshot", "status": 404, "code": "element_not_found"}]
        checks = harness.ios_checks(report)
        self.assertTrue(checks["no_live_view_command_failures"])
        self.assertFalse(checks["no_unexpected_command_failures"])

    def test_a_typed_text_mismatch_while_watching_fails(self):
        report = valid_ios_report()
        report["one_viewer_with_commands"]["typed_readback"] = {"ok": False, "text": "live watched", "reason": "different"}
        self.assertFalse(harness.ios_checks(report)["typed_text_readback_exact"])

    def test_no_frames_is_a_failure(self):
        report = valid_ios_report()
        report["one_viewer"].update(frames=0, key_frames=0, delta_frames=0, fps=0)
        checks = harness.ios_checks(report)
        self.assertFalse(checks["frames_delivered"])
        self.assertFalse(checks["viewers_streamed_deltas_or_keys"])

    def test_desktop_checks_need_screenshot_samples_on_both_sides(self):
        report = {
            "idle_before": {"live": {"threads_started": 0, "captures": 0, "capturing": False}},
            "commands_without_viewer": {"command_latency_by_name": {}, "command_failures": []},
            "one_viewer": {"frames": 3},
            "one_viewer_with_commands": {"command_latency_by_name": {}, "command_failures": []},
            "retire": {"seconds": 1.2, "capturing": False},
            "live_after_watching": {"captures": 3},
            "idle_after": {"live": {"captures": 3, "capturing": False}},
        }
        checks = harness.desktop_checks(report)
        self.assertFalse(checks["screenshot_measured_both_sides"])
        report["commands_without_viewer"]["command_latency_by_name"] = {"screenshot.capture": {"count": 5, "p50": 40}}
        report["one_viewer_with_commands"]["command_latency_by_name"] = {"screenshot.capture": {"count": 4, "p50": 60}}
        self.assertTrue(all(harness.desktop_checks(report).values()))

    def test_emit_writes_json_and_returns_a_status(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "report.json")
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}), mock.patch("builtins.print"):
                self.assertEqual(harness.emit({"mode": "ios"}, {"ok": True}, output, "title"), 0)
                self.assertNotEqual(harness.emit({"mode": "ios"}, {"ok": False}, output, "title"), 0)
            self.assertEqual(json.loads(output.read_text())["checks"], {"ok": False})


if __name__ == "__main__":
    unittest.main()
