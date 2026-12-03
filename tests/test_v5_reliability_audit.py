"""Deterministic regression tests for session ownership, deadlines and cleanup."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from contract import CommandError
from device_isolation import DeviceLockStore, IsolationError
import lifecycle
from network_control import NetworkControl
from process_metrics import simulator_metrics
from recording import Recording
import session
from settling import settle_ui


class Clock:
    def __init__(self):
        self.now = 0.0

    def read(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 130:
            raise AssertionError("deadline continued moving")


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = DeviceLockStore(self.root)

    def test_contenders_and_guard_exception_release(self):
        gate = threading.Barrier(8)

        def reserve(i):
            gate.wait(timeout=5)
            try:
                return self.store.reserve("device", agent_id=str(i))
            except IsolationError as exc:
                self.assertEqual(exc.code, "device_in_use")

        with ThreadPoolExecutor(max_workers=8) as pool:
            winners = list(filter(None, pool.map(reserve, range(8))))
        self.assertEqual(len(winners), 1)
        lease = winners[0]
        credentials = {key: lease[key] for key in ("lease_id", "fence_token")}
        with self.assertRaises(KeyboardInterrupt):
            with self.store.guard_mutation("device", **credentials):
                with self.assertRaises(IsolationError):
                    self.store.release("device", **credentials)
                with self.assertRaises(IsolationError):
                    self.store.transfer("device", from_lease_id=lease["lease_id"], to_agent_id="other")
                raise KeyboardInterrupt
        self.assertTrue(self.store.release("device", **credentials)["released"])

    def test_crashed_owner_recovered_with_new_fence(self):
        script = (
            "from device_isolation import DeviceLockStore; import os, sys; "
            "DeviceLockStore(sys.argv[1]).reserve('device', agent_id='old'); os._exit(0)"
        )
        subprocess.run([sys.executable, "-B", "-c", script, str(self.root)],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
        lease = self.store.reserve("device", agent_id="new")
        self.assertGreater(lease["fence_token"], 1)

    def test_corrupt_state_fails_closed(self):
        path = self.store._device_dir("device") / "state.json"
        for invalid in ("broken", "{}", '{"fence_token":0,"device_key":"other"}'):
            path.write_text(invalid)
            with self.assertRaises(ValueError):
                self.store.reserve("device", agent_id="new")
            self.assertEqual(path.read_text(), invalid)

    def test_failed_atomic_save_preserves_incumbent(self):
        lease = self.store.reserve("device", agent_id="first")
        with patch("device_isolation.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.release("device", lease_id=lease["lease_id"])
        self.assertFalse(list(self.root.rglob("*.tmp")))
        self.assertEqual(self.store.inspect("device")["lease"]["lease_id"], lease["lease_id"])

    def test_takeover_released_during_activation(self):
        inspect = self.store.inspect

        def release(key):
            self.store.human_takeover_release(key)
            return inspect(key)

        with patch.object(self.store, "inspect", side_effect=release), self.assertRaises(IsolationError):
            self.store.human_takeover_start("device")
        self.assertEqual(inspect("device")["human_takeover"]["state"], "released")

    def test_mutex_wait_counts_toward_lease_expiry(self):
        now = [100]
        mutex = self.store._mutex
        with patch("device_isolation._now_ms", side_effect=lambda: now[0]):
            lease = self.store.reserve("device", agent_id="a", ttl_ms=2)

            def delayed(key):
                now[0] += 10
                return mutex(key)

            with patch.object(self.store, "_mutex", side_effect=delayed), self.assertRaises(IsolationError):
                self.store.heartbeat("device", lease_id=lease["lease_id"], fence_token=lease["fence_token"])

    def test_expired_extension_does_not_keep_hold_alive(self):
        clock = Clock()
        (self.root / "deadline").write_text(json.dumps({"expires_unix": 1070}))
        env = {"UI_TEST_CONNECTION_FILE": str(self.root / "connection.json"),
               "UI_TEST_DURATION": "1", "UI_TEST_PUBLISH_OUTCOME": "success"}
        with patch.dict(os.environ, env, clear=True), patch("lifecycle.signal.signal"), \
             patch("lifecycle.time.monotonic", clock.read), patch("lifecycle.time.sleep", clock.sleep), \
             patch("lifecycle.time.time", lambda: 1000 + clock.now), self.assertRaises(RuntimeError):
            lifecycle.hold()
        self.assertEqual(clock.now, 115)
        self.assertTrue((self.root / "stop").exists())

    def test_unpublished_server_reaped_after_cancel(self):
        child = Mock()
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("server", 10), subprocess.TimeoutExpired("server", 5), 0]
        with patch.dict(os.environ, {"RUNNER_TEMP": str(self.root), "UI_TEST_STARTUP_TIMEOUT": "1"}), \
             patch("lifecycle.signal.signal"), patch("lifecycle.subprocess.Popen", return_value=child), \
             patch("lifecycle.time.sleep", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            lifecycle.start()
        self.assertTrue(list(self.root.glob("ui-session-*/stop")))
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 3)

    def test_deadline_updates_are_atomic_and_serialized(self):
        with session.Session("0"*64, Mock(), "linux") as server:
            server.control_dir = self.root
            original = server.started_monotonic + 30
            server.deadline = original
            with patch.object(Path, "replace", side_effect=OSError), self.assertRaises(CommandError):
                server.extend_deadline(1)
            self.assertEqual(server.deadline, original)
            with self.assertRaises(CommandError):
                server.extend_deadline(True)
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(server.extend_deadline, [1]*8))
            self.assertAlmostEqual(server.deadline, original + 480, places=6)
            self.assertIn("expires_unix", json.loads((self.root / "deadline").read_text()))

    def test_invalid_capture_preserves_coordinate_space(self):
        backend = Mock()
        with session.Session("0"*64, backend, "linux") as server:
            server.size = (123, 234)
            for suffix in (b"", bytes(8) + struct.pack(">II", 0, 200)):
                backend.capture.return_value = b"\x89PNG\r\n\x1a\n" + suffix
                with self.assertRaises(RuntimeError):
                    server.capture()
                self.assertEqual(server.size, (123, 234))

    def test_android_host_requires_explicit_external_configuration(self):
        env = {"UI_TEST_TARGET": "android", "UI_TEST_TOKEN_SHA256": "invalid"}
        with patch.dict(os.environ, env, clear=True), patch("session.signal.signal"), \
             patch("session.platform.system", return_value="Darwin"):
            with self.assertRaisesRegex(ValueError, "operating system"):
                session.main(self.root)
            for key in ("ADB_SERVER_SOCKET", "UI_TEST_DEVICE"):
                with patch.dict(os.environ, {key: "external"}), self.assertRaisesRegex(ValueError, "token-sha256"):
                    session.main(self.root)

    def test_settling_cancellation_propagates_once(self):
        check = Mock(side_effect=[RuntimeError("closed"), None])
        with self.assertRaisesRegex(RuntimeError, "closed"):
            settle_ui(lambda: {}, native_status_fn=lambda: {"event_seq": 1}, check_live_fn=check)
        check.assert_called_once()

    def test_settling_slow_capture_and_convergence(self):
        for delay, expected in ((0, True), (0.06, False)):
            clock = Clock()

            def capture():
                clock.sleep(delay)
                return {"nodes": []}

            with patch("settling.time.monotonic", clock.read), patch("settling.time.sleep", clock.sleep):
                result = settle_ui(capture, quiet_ms=10, timeout_ms=50)
            self.assertEqual(result["settled"], expected)

    def test_recording_refuses_to_encode_while_worker_is_active(self):
        recording = Recording(Mock())
        recording.thread = Mock()
        recording.frames.append(Mock())
        with self.assertRaises(CommandError) as ctx:
            recording.finish()
        self.assertEqual(ctx.exception.code, "recording_busy")
        recording.frames[0].save.assert_not_called()

    def test_slow_controller_reply_has_absolute_deadline(self):
        endpoint = Mock()
        endpoint.lstat.return_value.st_mode = 0o140600
        endpoint.lstat.return_value.st_uid = 123
        controller = NetworkControl.__new__(NetworkControl)
        controller.path = endpoint
        endpoint.__fspath__ = Mock(return_value="/socket")
        with patch("network_control.os.getuid", return_value=123, create=True), \
             patch("network_control.socket.AF_UNIX", 1, create=True), \
             patch("network_control.socket.socket") as factory, \
             patch("network_control.time.monotonic", side_effect=[0, 1, 2.1]):
            sock = factory.return_value.__enter__.return_value
            sock.recv.return_value = b"{"
            with self.assertRaises(CommandError) as ctx:
                controller.execute("network.profile.get", {})
            self.assertIsInstance(ctx.exception.__cause__, TimeoutError)
            sock.recv.assert_called_once()

    def test_missing_ps_sample_keeps_launchctl_provenance(self):
        with patch("process_metrics.mac_process", side_effect=OSError):
            result = simulator_metrics(lambda *a, **kw: b"123 0 UIKitApplication:app.id[main]", "app.id")
        self.assertEqual(result, {"running": True, "id": "app.id", "pid": 123, "source": "simulator:launchctl"})

    def test_tree_with_duplicate_ids_and_invalid_geometry(self):
        from settling import _tree_map

        for dimension in (float("nan"), float("inf"), 0, -1):
            nodes = [{"role": "text", "resource_id": "row", "label": label,
                      "bounds": {"x": 0, "y": 0, "width": dimension, "height": 30}}
                     for label in ("A", "B")]
            snapshot = {"nodes": nodes}
            state = _tree_map(snapshot, set())
            self.assertEqual(len(state), 2)
            nodes[0]["label"] = "changed"
            self.assertNotEqual(state, _tree_map(snapshot, set()))

    def test_unexpected_coordinator_failure_is_persisted(self):
        import coordinate

        client = Mock()
        client.identify.side_effect = RuntimeError("private driver data")
        scenario = {"version": 1, "stages": [{"name": "one", "devices": {
            "a": {"capture": {"value": {"kind": "clipboard_text"}}},
        }}]}
        with self.assertRaises(RuntimeError):
            coordinate.run_scenario(scenario, {"a": client}, {}, self.root / "run")
        report = json.loads((self.root / "run/report.json").read_text())
        self.assertEqual((report["status"], report["error"]), ("failed", "RuntimeError"))
        with self.assertRaises(ValueError):
            coordinate.validate_scenario([], {}, {})

    def test_macos_swipe_interrupt_releases_mouse(self):
        desktop = session.Desktop.__new__(session.Desktop)
        desktop.target = "macos"
        desktop.quartz = Mock()
        desktop.interpolate = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            desktop.pointer("swipe", [(0, 0), (5, 8)], 1)
        args = desktop.quartz.CGEventCreateMouseEvent.call_args.args
        self.assertEqual(args[1:3], (desktop.quartz.kCGEventLeftMouseUp, (5, 8)))

    def test_failed_xvfb_spawn_closes_both_pipe_fds(self):
        fds = os.pipe()
        packages = Mock(returncode=0, stdout="installed\n"*8)
        with patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": "test"}, clear=True), \
             patch("session.subprocess.run", return_value=packages), patch("session.run"), \
             patch("session.os.pipe", return_value=fds), patch("session.subprocess.Popen", side_effect=OSError), \
             self.assertRaises(OSError):
            session.setup_desktop("linux", [])
        for fd in fds:
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_windows_reused_pid_with_new_creation_time_is_stale(self):
        import device_isolation as isolation

        with patch.object(isolation.os, "name", "nt"), \
             patch.object(isolation, "_windows_process_identity", return_value=(True, "win:20")):
            self.assertEqual(isolation._process_start_time(123), "win:20")
            self.assertFalse(isolation._is_process_alive(123, expected_start_time="win:10"))
            self.assertTrue(isolation._is_process_alive(123, expected_start_time="win:20"))

    def test_unused_per_device_lock_can_be_collected(self):
        import gc

        lock = self.store._thread_lock_for("ephemeral")
        self.assertIs(lock, self.store._thread_lock_for("ephemeral"))
        del lock
        gc.collect()
        self.assertNotIn("ephemeral", self.store._THREAD_LOCKS)

    def test_device_contention_prevents_launch_and_driver_setup(self):
        env = {"UI_TEST_TARGET": "android", "UI_TEST_TOKEN_SHA256": "0"*64, "UI_TEST_DEVICE": "serial",
               "UITA_STATE_DIR": str(self.root), "UI_TEST_DEVICE_ISOLATION": "1",
               "UI_TEST_DURATION": "1", "UI_TEST_STARTUP_TIMEOUT": "5"}
        self.store.reserve("android:serial", agent_id="incumbent")
        with patch.dict(os.environ, env, clear=True), patch("session.signal.signal"), \
             patch("session.launch_app") as launch, patch("session.load_driver") as driver, \
             patch("session.prepare_transport"), self.assertRaises(IsolationError):
            session.main(self.root)
        launch.assert_not_called()
        driver.assert_not_called()

    def test_simulator_closes_window_driver_when_mobile_cleanup_fails(self):
        mobile, window = Mock(), Mock()
        mobile.close.side_effect = OSError
        with self.assertRaises(OSError):
            session.SimulatorDriver(mobile, window).close()
        window.close.assert_called_once()

    def test_legacy_input_obeys_takeover_and_lost_device_lease(self):
        lease = self.store.reserve("device", agent_id="owner")
        handler = session.Handler.__new__(session.Handler)
        handler.apply_input = Mock(return_value={"action": "click"})
        with session.Session("0"*64, Mock(), "linux", isolation_store=self.store, isolation_lease=lease) as server:
            handler.server = server
            self.assertEqual(handler.guarded_input({}), {"action": "click"})
            self.store.human_takeover_start("device")
            with self.assertRaises(CommandError) as error:
                handler.guarded_input({})
            self.assertEqual(error.exception.status, 423)
            server.automation.isolation_lease = None
            with self.assertRaises(CommandError) as error:
                handler.guarded_input({})
            self.assertEqual(error.exception.status, 409)
            handler.apply_input.assert_called_once()
