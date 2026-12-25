"""#124: the x86sim backend answers app.wait_ready and app.restart instead of 422 unsupported_command."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract import CommandError  # noqa: E402
from ios_x86sim import SPRINGBOARD, X86Sim  # noqa: E402

APP = "me.parlor.ios.debug"


class FakePhone:
    """Simulated x86sim CLI state: one app, its processes, the front app and the visible elements."""

    def __init__(self, *, running=True, front=APP, nodes=1, installed=True):
        self.installed = installed
        self.pids = [4100] if running else []
        self.front = front
        self.nodes = nodes
        self.flags = {}
        self.calls = []
        self.script = []  # callables applied once per app-state read, to change state over time
        self.next_pid = 5200

    def app_status(self, app_id, *, timeout=15):
        if self.script:
            self.script.pop(0)(self)
        return {"id": app_id, "installed": self.installed, "running": bool(self.pids),
                "process_ids": list(self.pids)}

    def snapshot(self, *, native_details=False, timeout=30):
        elements = [{"ref": f"e{index}", "app": APP, "pid": self.pids[0] if self.pids else 0, "role": "button",
                     "label": "Play", "frame": [10, 10 + index * 50, 100, 44], **self.flags}
                    for index in range(self.nodes)]
        return {"schema": 1, "phone": "ci-dev", "screen": [402, 874], "front": [self.front] if self.front else [],
                "locked": False, "elements": elements}

    def run(self, *args, timeout=30, retryable=False):
        self.calls.append(args)
        if args[0] == "terminate":
            self.pids = []
            self.front = SPRINGBOARD
        elif args[0] == "launch":
            self.pids = [self.next_pid]
            self.front = args[1]
        return ""


def driver(phone):
    drv = object.__new__(X86Sim)
    drv.app_ids = frozenset({APP})
    drv.install_paths = {}
    drv.device = "ci-dev"
    drv.long_install = False
    drv._app_status = phone.app_status
    drv._snapshot = phone.snapshot
    drv._run = phone.run
    return drv


class X86SimWaitReadyTest(unittest.TestCase):
    def setUp(self):
        self._now = 1000.0

        def _fake_monotonic():
            return self._now

        def _fake_sleep(seconds):
            self._now += max(0.0, float(seconds)) if seconds and seconds > 0 else 0.05

        p_mono = patch("ios_x86sim.monotonic", side_effect=_fake_monotonic)
        p_sleep = patch("ios_x86sim.sleep", side_effect=_fake_sleep)
        p_mono.start()
        p_sleep.start()
        self.addCleanup(p_mono.stop)
        self.addCleanup(p_sleep.stop)

    def test_capabilities_advertise_wait_ready_and_restart(self):
        capabilities = driver(FakePhone()).capabilities()
        self.assertIn("app.wait_ready", capabilities)
        self.assertIn("app.restart", capabilities)

    def test_ready_app_reports_pid_and_nodes(self):
        phone = FakePhone(nodes=3)
        result = driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 6000, "require_tree": True})
        self.assertEqual((result["ready"], result["pid"], result["process_ids"], result["nodes"]),
                         (True, 4100, [4100], 3))
        self.assertEqual(phone.calls, [], "wait_ready only observes")

    def test_waits_until_running_in_front_with_a_tree(self):
        phone = FakePhone(running=False, front=SPRINGBOARD, nodes=0)

        def start(p):
            p.pids = [4100]

        def front(p):
            p.front = APP

        def tree(p):
            p.nodes = 2

        phone.script = [lambda _p: None, start, front, tree]
        result = driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 5000})
        self.assertTrue(result["ready"])
        self.assertEqual(result["nodes"], 2)

    def test_hidden_or_ocr_nodes_do_not_count(self):
        for flag in ("covered", "offscreen", "ocr"):
            phone = FakePhone()
            phone.flags = {flag: True}
            with self.assertRaises(CommandError) as raised:
                driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 200})
            self.assertEqual(raised.exception.details["state"], "empty_tree", flag)
            # Without require_tree the app in front is enough.
            self.assertTrue(driver(phone).execute("app.wait_ready", {"id": APP, "require_tree": False})["ready"])

    def test_timeout_is_a_retryable_app_not_ready_and_never_moves_the_app(self):
        phone = FakePhone(front=SPRINGBOARD)
        with self.assertRaises(CommandError) as raised:
            driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 200})
        error = raised.exception
        self.assertEqual((error.code, error.status, error.retryable), ("app_not_ready", 503, True))
        self.assertEqual(error.details["state"], "not_foreground")
        self.assertEqual(phone.calls, [])

    def test_backend_failures_until_the_deadline_are_driver_not_ready(self):
        phone = FakePhone()

        def failing(*_args, **_kwargs):
            raise CommandError("backend_failed", "x86Sim snapshot failed.", 503, retryable=True)

        drv = driver(phone)
        drv._snapshot = failing
        with self.assertRaises(CommandError) as raised:
            drv.execute("app.wait_ready", {"id": APP, "timeout_ms": 200})
        self.assertEqual((raised.exception.code, raised.exception.retryable), ("driver_not_ready", True))

    def test_a_process_that_changes_while_settling_is_not_ready(self):
        phone = FakePhone()

        def respawn(p):
            p.pids = [p.pids[0] + 1]

        # First read sees 4100; the stability read sees 4101; then the app stays on 4101.
        phone.script = [lambda _p: None, respawn]
        result = driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 5000})
        self.assertEqual(result["pid"], 4101)

    def test_short_wait_reports_the_observed_state_not_a_self_inflicted_timeout(self):
        """Live Parlor run: a 2-3 s wait on a backgrounded or stopped app answered driver_not_ready
        (backend_failed). Reads were cut to the time left (0.5 s), but x86sim app-state takes 0.6-2 s."""

        class SlowPhone(FakePhone):
            """x86sim reads that time out when given less than their real latency."""

            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                self.timeouts = []

            def _slow(self, timeout, latency):
                self.timeouts.append(timeout)
                if timeout < latency:
                    raise CommandError("backend_failed", "x86Sim app-state failed (TimeoutExpired).", 504,
                                       retryable=True)

            def app_status(self, app_id, *, timeout=15):
                self._slow(timeout, 2.0)
                return super().app_status(app_id, timeout=timeout)

            def snapshot(self, *, native_details=False, timeout=30):
                self._slow(timeout, 3.0)
                return super().snapshot(native_details=native_details, timeout=timeout)

        for phone, state in ((SlowPhone(front=SPRINGBOARD), "not_foreground"),
                             (SlowPhone(running=False, front=SPRINGBOARD), "not_running")):
            with self.assertRaises(CommandError) as raised:
                driver(phone).execute("app.wait_ready", {"id": APP, "timeout_ms": 500})
            error = raised.exception
            self.assertEqual((error.code, error.details["state"], error.retryable), ("app_not_ready", state, True))
            self.assertGreaterEqual(min(phone.timeouts), 2.0, "reads keep their floor near the deadline")

    def test_a_failed_read_after_an_observation_keeps_the_observed_state(self):
        phone = FakePhone(front=SPRINGBOARD)
        drv = driver(phone)
        reads = []

        def snapshot(**kwargs):
            reads.append(1)
            if len(reads) > 1:
                raise CommandError("backend_failed", "x86Sim snapshot failed.", 503, retryable=True)
            return phone.snapshot(**kwargs)

        drv._snapshot = snapshot
        with self.assertRaises(CommandError) as raised:
            drv.execute("app.wait_ready", {"id": APP, "timeout_ms": 200})
        self.assertEqual((raised.exception.code, raised.exception.details["state"]),
                         ("app_not_ready", "not_foreground"))

    def test_missing_app_fails_at_once(self):
        with self.assertRaises(CommandError) as raised:
            driver(FakePhone(installed=False, running=False)).execute("app.wait_ready", {"id": APP})
        self.assertEqual((raised.exception.code, raised.exception.status), ("app_not_installed", 409))

    def test_app_outside_the_allow_list_is_refused(self):
        with self.assertRaises(CommandError) as raised:
            driver(FakePhone()).execute("app.wait_ready", {"id": "com.example.other"})
        self.assertEqual(raised.exception.status, 403)

    def test_restart_replaces_the_process_and_waits_ready(self):
        phone = FakePhone()
        result = driver(phone).execute("app.restart", {"id": APP, "timeout_ms": 20000})
        self.assertEqual([call[0] for call in phone.calls], ["terminate", "launch"])
        self.assertEqual((result["previous_pid"], result["pid"], result["ready"]), (4100, 5200, True))
        self.assertTrue(result["restarted"])

    def test_restart_waits_for_the_old_process_to_exit(self):
        class SlowExit(FakePhone):
            """terminate returns while the process still exists; it is gone two status reads later."""

            reads_left = None

            def run(self, *args, **kwargs):
                if args[0] != "terminate":
                    return super().run(*args, **kwargs)
                self.calls.append(args)
                self.reads_left = 2
                return ""

            def app_status(self, app_id, **kwargs):
                if self.reads_left is not None:
                    self.reads_left -= 1
                    if self.reads_left < 0:
                        self.pids, self.reads_left = [], None
                return super().app_status(app_id, **kwargs)

        phone = SlowExit()
        result = driver(phone).execute("app.restart", {"id": APP, "wait_ready": False})
        self.assertEqual([call[0] for call in phone.calls], ["terminate", "launch"])
        self.assertEqual((result["previous_pid"], result["pid"]), (4100, 5200))
        self.assertNotIn("ready", result)

    def test_restart_of_a_stopped_app_only_launches(self):
        phone = FakePhone(running=False, front=SPRINGBOARD)
        result = driver(phone).execute("app.restart", {"id": APP})
        self.assertEqual([call[0] for call in phone.calls], ["launch"])
        self.assertIsNone(result["previous_pid"])

    def test_restart_that_never_stops_times_out(self):
        phone = FakePhone()
        phone.run = lambda *args, **kwargs: phone.calls.append(args) or ""
        drv = driver(phone)
        drv._run = phone.run
        with self.assertRaises(CommandError) as raised:
            drv.execute("app.restart", {"id": APP, "timeout_ms": 200})
        self.assertEqual(raised.exception.code, "app_transition_timeout")
        self.assertEqual([call[0] for call in phone.calls], ["terminate"])

    def test_launch_accepts_wait_ready(self):
        phone = FakePhone(running=False, front=SPRINGBOARD)
        result = driver(phone).execute("app.launch", {"id": APP, "wait_ready": True, "timeout_ms": 10000})
        self.assertEqual((result["ready"], result["pid"]), (True, 5200))
        plain = driver(FakePhone(running=False)).execute("app.launch", {"id": APP})
        self.assertEqual(plain, {"ok": True, "id": APP})


if __name__ == "__main__":
    unittest.main()
