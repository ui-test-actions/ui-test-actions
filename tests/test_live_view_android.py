"""Standard-library checks for the Android live-view benchmark harness (no emulator, no Pillow needed)."""

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "verification") not in sys.path:
    sys.path.insert(0, str(ROOT / "verification"))

import live_view_android as harness  # noqa: E402
from agent import ClientError  # noqa: E402
from contract import COMMANDS, validate  # noqa: E402
from live import LiveStream  # noqa: E402
from session_group import validate_group_roster  # noqa: E402


def passing_report():
    """A minimal report that satisfies every correctness check."""
    status = {"captures": 7, "threads_started": 1}
    return {
        "phases": {
            "idle_before": {"live": {"threads_started": 0, "captures": 0, "capturing": False}},
            "commands_without_viewer": {"failures": []},
            "one_viewer": {"fps": 4.5},
            "one_viewer_with_commands": {"failures": []},
            "four_viewers_with_commands": {"failures": []},
            "idle_after": {"live": {"capturing": False, "captures": 7, "threads_started": 1},
                           "capture_threads": []},
        },
        "capture_stopped": {"within_s": 2.1, "status": status},
        "live_after_watching": {"captures": 7, "threads_started": 1, "capturing": True},
        "fifth_viewer": {"status": 429, "code": "live_viewers_full"},
        "conversion": {"raw_framebuffer": {"ok": True}, "session": {"mime": "image/jpeg"},
                       "png_fallback": {"mime": "image/png", "frames": 2}},
        "group": {"isolated": True,
                  "relay": {"seats": {"android": {"frames": 3}, "desktop": {"frames": 2}}}},
    }


class CommandPlanTests(unittest.TestCase):
    def test_the_command_mix_is_valid_for_the_contract(self):
        plan = harness.command_plan((540, 300), (1080, 1920), "dev.uitest.fixture")
        for name, params in plan:
            self.assertIn(name, COMMANDS)
            validate(params, COMMANDS[name], "params")
        self.assertEqual([name for name, _ in plan], [
            "tree.snapshot", "pointer.click", "pointer.swipe", "text.insert",
            "app.background", "app.foreground", "device.biometric"])

    def test_the_text_command_carries_the_unicode_payload(self):
        plan = dict(harness.command_plan((1, 2), (10, 20)))
        self.assertIn("\u2713", plan["text.insert"]["text"])
        self.assertIn("\u0623\u0647\u0644\u0627\u064b", plan["text.insert"]["text"])

    def test_coordinates_stay_inside_the_screen(self):
        plan = dict(harness.command_plan((540, 300), (1080, 1920)))
        swipe = plan["pointer.swipe"]
        for key in ("x", "y", "end_x", "end_y"):
            self.assertGreaterEqual(swipe[key], 0)
        self.assertLess(swipe["y"], 1920)
        self.assertLess(swipe["end_y"], 1920)


class SnapshotTests(unittest.TestCase):
    def test_textbox_center_reads_bounds_from_a_snapshot(self):
        snapshot = {"result": {"nodes": [
            {"role": "text", "bounds": {"x": 0, "y": 0, "width": 10, "height": 10}},
            {"role": "textbox", "bounds": {"x": 100, "y": 200, "width": 300, "height": 80}},
        ]}}
        self.assertEqual(harness.textbox_center(snapshot), (250, 240))

    def test_textbox_center_accepts_an_editable_view_and_a_bare_result(self):
        snapshot = {"nodes": [{"role": "view", "properties": {"editable": True},
                               "bounds": {"x": 4, "y": 6, "width": 20, "height": 10}}]}
        self.assertEqual(harness.textbox_center(snapshot), (14, 11))

    def test_textbox_center_returns_none_without_a_candidate(self):
        self.assertIsNone(harness.textbox_center({"nodes": [{"role": "button"}]}))
        self.assertIsNone(harness.textbox_center({"nodes": [{"role": "textbox",
                                                             "bounds": {"x": 0, "y": 0, "width": 0,
                                                                        "height": 0}}]}))
        self.assertIsNone(harness.textbox_center(None))


class EnvironmentTests(unittest.TestCase):
    def test_the_session_environment_selects_the_real_android_backend(self):
        environment = harness.session_environment("emulator-5554", max_viewers=3, cpu_percent=25,
                                                  duration_minutes=12, startup_timeout=180)
        self.assertEqual(environment["UI_TEST_TARGET"], "android")
        self.assertEqual(environment["UI_TEST_DEVICE"], "emulator-5554")
        self.assertEqual(environment["UI_TEST_TRANSPORT"], "local")
        self.assertEqual(environment["UI_TEST_APP_IDS"], "dev.uitest.fixture")
        self.assertEqual(environment["UI_TEST_LIVE_MAX_VIEWERS"], "3")
        self.assertEqual(environment["UI_TEST_LIVE_CPU_PERCENT"], "25")
        self.assertEqual(environment["UI_TEST_DURATION"], "12")

    def test_the_pillow_blocker_shadows_pillow_and_merges_pythonpath(self):
        with tempfile.TemporaryDirectory() as directory:
            blocker = harness.install_pillow_blocker(directory)
            module = Path(blocker) / "PIL" / "__init__.py"
            self.assertTrue(module.is_file())
            self.assertIn("raise ImportError", module.read_text(encoding="utf-8"))
            environment = harness.with_pillow_blocker({"PYTHONPATH": "existing"}, blocker)
            self.assertEqual(environment["PYTHONPATH"].split(os.pathsep)[0], str(blocker))
            self.assertEqual(environment["PYTHONPATH"].split(os.pathsep)[-1], "existing")
            self.assertEqual(harness.with_pillow_blocker({}, blocker)["PYTHONPATH"], str(blocker))


class RosterAndPermissionsTests(unittest.TestCase):
    def test_the_group_roster_is_accepted_and_forwards_live_settings(self):
        roster = validate_group_roster(harness.group_roster("emulator-5554"), default_transport="local",
                                       default_duration_minutes=15, default_startup_timeout_s=300)
        self.assertEqual([seat["name"] for seat in roster], ["android", "desktop"])
        android = roster[0]
        self.assertEqual(android["target"], "android")
        self.assertEqual(android["device"], "emulator-5554")
        self.assertEqual(android["extra_env"]["UI_TEST_LIVE_VIEW"], "1")
        self.assertEqual(android["extra_env"]["UI_TEST_LIVE_MAX_VIEWERS"], "4")
        self.assertEqual(android["extra_env"]["UI_TEST_APP_IDS"], "dev.uitest.fixture")
        desktop = roster[1]
        self.assertEqual((desktop["target"], desktop["device"]), ("linux", "xvfb-desktop"))

    def test_a_second_session_on_the_same_emulator_is_rejected(self):
        roster = harness.group_roster("emulator-5554")
        roster[1] = {**roster[0], "name": "duplicate"}
        with self.assertRaises(ValueError):
            validate_group_roster(roster)

    @unittest.skipIf(os.name == "nt", "POSIX mode bits are not meaningful on Windows")
    def test_private_permissions_are_reported_exactly(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "sessions.json"
            harness.write_private(manifest, "{}\n")
            seat = root / "seat-android"
            seat.mkdir()
            os.chmod(seat, 0o700)
            token = seat / "token"
            harness.write_private(token, "0" * 64)
            self.assertEqual(harness.permission_problems(manifest, [seat], [token]), [])
            os.chmod(token, 0o644)
            problems = harness.permission_problems(manifest, [seat], [token])
            self.assertEqual(len(problems), 1)
            self.assertEqual(problems[0]["expected"], "0o600")
            self.assertEqual(problems[0]["actual"], "0o644")

    @unittest.skipIf(os.name == "nt", "POSIX mode bits are not meaningful on Windows")
    def test_write_private_never_widens_the_token_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            harness.write_private(path, "secret\n")
            self.assertEqual(harness.private_mode(path), 0o600)


class RelayRouteTests(unittest.TestCase):
    def test_relay_paths_match_the_dashboard_route_and_the_live_limits(self):
        path = harness.relay_path("android", 5, 960, 6, 2000, "relay-0-android")
        segments = path.strip("/").split("/")
        self.assertEqual(segments[:4], ["api", "device", "android", "live"])
        self.assertEqual(len(segments), 9)
        LiveStream.validate(segments[8], int(segments[4]), int(segments[5]), int(segments[6]),
                            int(segments[7]))
        for seat in ("android", "desktop"):
            for viewer in (f"relay-{index}-{seat}" for index in range(3)):
                LiveStream.validate(viewer, 0, harness.EDGE, 6, harness.WAIT_MS)


class RelayIntegrationTests(unittest.TestCase):
    def test_relay_work_polls_both_seats_through_the_authenticated_dashboard(self):
        import dashboard
        import live

        frame = live.encode_frame({"v": 1, "seq": 1, "kind": "key", "mime": "image/jpeg", "age_ms": 10,
                                   "wait_ms": 100, "sw": 64, "sh": 48, "fw": 32, "fh": 24}, b"\xff\xd8\xffx")
        clients = {name: mock.Mock() for name in ("android", "desktop")}
        for client in clients.values():
            client.client.live_frame.return_value = frame
        group = mock.Mock()
        group.device.side_effect = lambda name: clients[name]
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as directory, dashboard.create_server(group, Path(directory)) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                work = harness.relay_work(server.server_port, server.dashboard.token,
                                          ("android", "desktop"), connections=1, wait_ms=200)
                result = {}
                runner = threading.Thread(target=lambda: result.update(work(stop)))
                runner.start()
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if all(clients[name].client.live_frame.call_count >= 2 for name in clients):
                        break
                    time.sleep(0.02)
                stop.set()
                runner.join(timeout=10)
                self.assertFalse(runner.is_alive())
                self.assertEqual(set(result["seats"]), set(clients))
                for name, values in result["seats"].items():
                    self.assertGreaterEqual(values["frames"], 2)
                    self.assertEqual(values["failures"], [])
                clients["android"].client.live_frame.assert_called()
                clients["desktop"].client.live_frame.assert_called()
            finally:
                stop.set()
                server.shutdown()
                worker.join(timeout=10)
                server.dashboard.executor.shutdown()


class CommandRunnerTests(unittest.TestCase):
    def test_failures_are_recorded_and_do_not_stop_the_loop(self):
        stop = threading.Event()

        class FakeClient:
            def command(self, name, params, request_id=None):
                if name == "device.biometric":
                    stop.set()
                    raise ClientError("rejected", 422, {"error": {"code": "unsupported_command"}})
                return {"ok": True}

        work = harness.command_runner(FakeClient(), [("tree.snapshot", {}), ("device.biometric", {})],
                                      "unit", interval=0)
        result = work(stop)
        self.assertEqual(result["commands"], 2)
        self.assertEqual(result["failures"], [{"command": "device.biometric", "status": 422,
                                               "code": "unsupported_command"}])
        self.assertEqual(result["by_command"], {"tree.snapshot": 1, "device.biometric": 1})


class EvaluateChecksTests(unittest.TestCase):
    def test_a_complete_report_passes_every_check(self):
        checks = harness.evaluate_checks(passing_report())
        self.assertTrue(all(checks.values()), checks)
        self.assertEqual(len(checks), 9)

    def test_an_empty_report_fails_every_check(self):
        checks = harness.evaluate_checks({})
        self.assertFalse(any(checks.values()))
        self.assertEqual(len(checks), 9)

    def test_capture_before_a_viewer_fails(self):
        report = passing_report()
        report["phases"]["idle_before"]["live"]["threads_started"] = 1
        self.assertFalse(harness.evaluate_checks(report)["no_capture_before_viewer"])

    def test_capture_that_does_not_stop_fails(self):
        report = passing_report()
        report["capture_stopped"] = {"within_s": 4.0, "status": {"captures": 7, "threads_started": 1}}
        report["phases"]["idle_after"]["capture_threads"] = ["uita-live-captu"]
        self.assertFalse(harness.evaluate_checks(report)["capture_stopped_after"])

    def test_live_caused_command_failures_fail(self):
        report = passing_report()
        report["phases"]["four_viewers_with_commands"]["failures"] = [
            {"command": "pointer.click", "status": 503, "code": "session_busy"}]
        self.assertFalse(harness.evaluate_checks(report)["no_live_caused_command_failures"])
        report = passing_report()
        report["phases"]["one_viewer_with_commands"]["failures"] = [
            {"command": "device.biometric", "status": 422, "code": "unsupported_command"}]
        self.assertTrue(harness.evaluate_checks(report)["no_live_caused_command_failures"])

    def test_a_fifth_viewer_that_is_not_rejected_fails(self):
        report = passing_report()
        report["fifth_viewer"] = {"status": 200, "code": None}
        self.assertFalse(harness.evaluate_checks(report)["fifth_viewer_rate_limited"])

    def test_conversion_checks_need_the_expected_mime(self):
        report = passing_report()
        report["conversion"]["session"]["mime"] = "image/png"
        self.assertFalse(harness.evaluate_checks(report)["raw_framebuffer_jpeg"])
        report = passing_report()
        report["conversion"]["png_fallback"] = {"mime": "image/jpeg", "frames": 3}
        self.assertFalse(harness.evaluate_checks(report)["png_fallback_frames"])

    def test_group_isolation_and_relay_checks(self):
        report = passing_report()
        report["group"] = {"isolated": False, "relay": {"seats": {}}}
        checks = harness.evaluate_checks(report)
        self.assertFalse(checks["group_seats_isolated"])
        self.assertFalse(checks["group_relay_frames"])


class FailureSummaryTests(unittest.TestCase):
    def test_failure_summary_counts_only_command_phases(self):
        report = {"phases": {
            "commands_without_viewer": {"failures": [
                {"command": "device.biometric", "status": 422, "code": "unsupported_command"},
                {"command": "device.biometric", "status": 422, "code": "unsupported_command"}]},
            "one_viewer": {"failures": [{"command": "ignored", "status": 500, "code": "no"}]},
        }}
        self.assertEqual(harness.command_failure_summary(report),
                         {"device.biometric|422|unsupported_command": 2})
        self.assertEqual(harness.command_failure_summary({}), {})


class CounterTests(unittest.TestCase):
    def test_phase_counters_reports_only_the_phase_delta(self):
        values = harness.phase_counters({"captures": 10, "frames": 4, "bytes_sent": 1000},
                                        {"captures": 13, "frames": 6, "bytes_sent": 1600})
        self.assertEqual(values["captures"], 3)
        self.assertEqual(values["frames"], 2)
        self.assertEqual(values["bytes_sent"], 600)
        self.assertEqual(values["deltas"], 0)

    def test_phase_counters_never_go_negative(self):
        values = harness.phase_counters({"captures": 5}, {"captures": 2})
        self.assertEqual(values["captures"], 0)


if __name__ == "__main__":
    unittest.main()
