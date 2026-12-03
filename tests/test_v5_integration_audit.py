"""Integration regression tests verifying all cross-agent read-only audit findings (v5.0.0)."""

import io
import json
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

import agent
import app_processes
import automation
import contract
import desktop_driver
from device_isolation import DeviceLockStore
import physical_devices
import session


class _DummySession:
    def __init__(self, isolated_device_key=None):
        self.target = "linux"
        self.size = (1280, 720)
        self.deadline = time.monotonic() + 300.0
        self.stopped = False
        self.isolated_device_key = isolated_device_key
        self.metadata = {}

    def is_live(self):
        return True

    def capture(self):
        return b""


class _DummyDriver:
    def __init__(self):
        self.calls = []
        self.closed = False

    def capabilities(self):
        return ["pointer.click", "text.insert", "tree.snapshot"]

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            return {"nodes": [], "truncated": False}
        return {}

    def close(self):
        self.closed = True


class TestSubagentReadOnlyFixes(unittest.TestCase):
    def test_a1_v2_mutation_rejected_after_lease_release_or_transfer(self):
        with tempfile.TemporaryDirectory() as td:
            store = DeviceLockStore(td)
            lease = store.reserve("android:pixel-1", agent_id="agent-a", ttl_ms=60_000)
            drv = _DummyDriver()
            sess = _DummySession(isolated_device_key="android:pixel-1")
            auto = automation.Automation(sess, drv)
            auto.isolation_store = store
            auto.isolation_lease = lease

            # Before release, a mutation dispatches cleanly.
            st1, _ = auto.execute({"command": "pointer.click", "params": {"x": 10, "y": 10}})
            self.assertEqual(st1, 200)
            self.assertEqual(len(drv.calls), 1)

            # Simulate release clearing isolation_lease (exact scenario flagged by Subagent 1 A1).
            store.release("android:pixel-1", lease_id=lease["lease_id"], fence_token=lease["fence_token"])
            auto.isolation_lease = None

            st2, rep2 = auto.execute({"command": "pointer.click", "params": {"x": 20, "y": 20}})
            self.assertEqual(st2, 409)
            self.assertEqual(rep2["error"]["code"], "fence_token_stale")
            self.assertEqual(len(drv.calls), 1, "must NOT dispatch mutation after lease release")

    def test_a2_read_line_with_deadline_times_out_on_partial_line(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; sys.stdout.write('PARTIAL'); sys.stdout.flush(); time.sleep(5)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                desktop_driver.DesktopDriver._read_line_with_deadline(proc, 0.25)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5)
        finally:
            desktop_driver.DesktopDriver._reap_worker(proc)
            self.assertIsNotNone(proc.poll(), "worker must be reaped")

    def test_a3_desktop_apps_close_terminates_all_children_and_closes_driver(self):
        drv = _DummyDriver()
        apps = app_processes.DesktopApps(drv, "{}")
        p1 = mock.Mock()
        p2 = mock.Mock()
        apps.running = {"a": p1, "b": p2}
        terminated = []

        def fake_term(proc):
            terminated.append(proc)
            if proc is p1:
                raise OSError("first child failed")

        with mock.patch.object(app_processes.DesktopApps, "terminate", side_effect=fake_term):
            with self.assertRaises(OSError):
                apps.close()

        self.assertEqual(terminated, [p1, p2], "must attempt every child even if one fails")
        self.assertTrue(drv.closed, "must still close wrapped driver in finally")

    def test_a4_ios_physical_terminate_checks_returncode(self):
        def fake_run(*args, **_kwargs):
            if "apps" in args:
                out_path = args[args.index("--json-output") + 1]
                with open(out_path, "w", encoding="utf-8") as fh:
                    json.dump({"result": {"apps": [{"bundleIdentifier": "dev.uita.app", "url": "/App.app"}]}}, fh)
                return 0, b"", b""
            if "processes" in args:
                out_path = args[args.index("--json-output") + 1]
                with open(out_path, "w", encoding="utf-8") as fh:
                    json.dump({"result": {"runningProcesses": [{"processIdentifier": 4242, "executable": "/App.app/App"}]}}, fh)
                return 0, b"", b""
            return 1, b"", b"permission denied"

        with mock.patch.object(physical_devices, "_run_cmd", side_effect=fake_run):
            res = physical_devices.ios_physical_terminate("00008120-001234567890001E", "dev.uita.app")
        self.assertFalse(res["terminated"])
        self.assertEqual(res["previous_pid"], 4242)

    def test_n1_windows_uia_scripts_preserve_password_property(self):
        self.assertIn("if ($current.IsPassword) { $node.properties = @{ password = $true } }", desktop_driver.WINDOWS_TREE)
        self.assertIn("if ($current.IsPassword) { $node.properties = @{ password = $true } }", desktop_driver.WINDOWS_TREE_SERVER)

    def test_n2_verify_focus_aborts_if_target_disappears(self):
        class _VanishingDriver(_DummyDriver):
            def __init__(self):
                super().__init__()
                self.snaps = 0

            def execute(self, command, params):
                self.calls.append((command, dict(params)))
                if command == "tree.snapshot":
                    self.snaps += 1
                    if self.snaps == 1:
                        return {
                            "nodes": [{
                                "id": "n1", "parent_id": None, "role": "text", "name": "Email",
                                "visible": True, "enabled": True,
                                "bounds": {"x": 20, "y": 20, "width": 100, "height": 30},
                                "properties": {"editable": True, "focused": False},
                            }],
                            "truncated": False,
                        }
                    return {"nodes": [], "truncated": False}
                return {}

        drv = _VanishingDriver()
        auto = automation.Automation(_DummySession(), drv)
        with self.assertRaises(contract.CommandError) as ctx:
            auto._scoped_text("text.insert", {"selector": {"name": "Email"}, "text": "a@b.com", "verify_focus": True})
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        self.assertEqual(ctx.exception.details["reason"], "target_missing")
        self.assertNotIn("text.insert", [c[0] for c in drv.calls])

    def test_n3_linux_tree_survives_disappearing_window_during_active_scan(self):
        class _State:
            def __init__(self, flags):
                self.flags = set(flags)

            def contains(self, f):
                return f in self.flags

        class _FlakyWin:
            def __init__(self):
                self.calls = 0

            def getState(self):
                self.calls += 1
                if self.calls == 1:
                    return _State({"showing"})
                raise RuntimeError("window vanished")

        class _GoodWin:
            name = "Main"
            childCount = 0

            def getState(self):
                return _State({"showing", "active", "enabled"})

            def getRole(self):
                return 1

            def getRoleName(self):
                return "frame"

            def queryAction(self):
                raise NotImplementedError

            def queryComponent(self):
                raise NotImplementedError

            def queryText(self):
                raise NotImplementedError

        class _FakeApp:
            name = "demo"
            toolkitName = "gtk"

            def __iter__(self):
                return iter([_FlakyWin(), _GoodWin()])

        fake_app = _FakeApp()
        fake_pyatspi = types.SimpleNamespace(
            STATE_SHOWING="showing",
            STATE_ACTIVE="active",
            STATE_ENABLED="enabled",
            STATE_FOCUSED="focused",
            STATE_SELECTED="selected",
            STATE_CHECKED="checked",
            STATE_EDITABLE="editable",
            ROLE_PASSWORD_TEXT=42,
            DESKTOP_COORDS=0,
            Registry=types.SimpleNamespace(getDesktop=lambda _i: [fake_app]),
        )
        with mock.patch.dict(sys.modules, {"pyatspi": fake_pyatspi}):
            tree = desktop_driver.linux_tree(limit=20)
        self.assertEqual(len(tree["nodes"]), 1)
        self.assertEqual(tree["nodes"][0]["name"], "Main")

    def test_n4_physical_devices_parses_hostname_and_bracketed_ipv6_serials(self):
        listing = (
            "List of devices attached\n"
            "pixel-9.tailnet.ts.net:41235 device model:Pixel_9\n"
            "[::1]:5555 device model:Relay_Pixel\n"
            "R5CW123456 device model:Galaxy\n"
        )
        parsed = physical_devices.parse_adb_devices_long(listing)
        by_id = {d["id"]: d for d in parsed}
        self.assertEqual(by_id["pixel-9.tailnet.ts.net:41235"]["transport"], "wireless")
        self.assertEqual(by_id["[::1]:5555"]["transport"], "loopback")
        self.assertEqual(by_id["R5CW123456"]["transport"], "usb")

        with mock.patch.object(physical_devices, "_run_cmd", return_value=(0, b"connected to [::1]:5555", b"")):
            res = physical_devices.android_wireless_connect("[::1]:5555")
        self.assertTrue(res["ok"])

    def test_s1_s2_agent_validates_request_id_and_sanitizes_cli_errors(self):
        with tempfile.TemporaryDirectory() as td:
            tok_path = f"{td}/tok"
            conn_path = f"{td}/conn.json"
            with open(tok_path, "w", encoding="utf-8") as fh:
                fh.write("a" * 64)
            with open(conn_path, "w", encoding="utf-8") as fh:
                json.dump({"url": "http://127.0.0.1:8787", "transport": "local"}, fh)
            client = agent.Client({"url": "http://127.0.0.1:8787", "transport": "local"}, tok_path)
            with self.assertRaises(agent.ClientError):
                client.action_status("../etc/passwd")
            client.close()

            err = agent.ClientError(
                "HTTP 400 (bad_request)",
                400,
                {
                    "ok": False,
                    "request_id": "req-1",
                    "error": {
                        "code": "invalid_arguments",
                        "message": "SECRET_PASSWORD_LEAK_XYZ",
                        "retryable": False,
                        "details": {"secret_field": "TOP_SECRET", "dispatched": "no"},
                    },
                },
            )
            buf = io.StringIO()
            with (
                mock.patch.object(agent, "Client", return_value=mock.Mock(identify=mock.Mock(side_effect=err))),
                mock.patch.object(sys, "argv", ["agent.py", conn_path, "--token-file", tok_path, "health"]),
                mock.patch.object(sys, "stderr", buf),
                self.assertRaises(SystemExit),
            ):
                agent.main()
            rendered = buf.getvalue()
            self.assertNotIn("SECRET_PASSWORD_LEAK_XYZ", rendered)
            self.assertNotIn("TOP_SECRET", rendered)
            parsed = json.loads(rendered)
            self.assertEqual(parsed["error"]["code"], "invalid_arguments")
            self.assertEqual(parsed["error"]["details"], {"dispatched": "no"})

    def test_s3_session_rejects_duplicate_auth_or_session_id_headers(self):
        class _FakeHeaders:
            def __init__(self, mapping):
                self._m = mapping

            def get_all(self, key, default=None):
                return self._m.get(key, default if default is not None else [])

        token = "a" * 64
        digest = session.hashlib.sha256(token.encode()).hexdigest()

        handler = session.Handler.__new__(session.Handler)
        handler.server = types.SimpleNamespace(id="sess-1", digest=digest, deadline=time.monotonic() + 60)
        handler.reply = mock.Mock()

        # Duplicate Authorization rejected with 401.
        handler.headers = _FakeHeaders({"Authorization": [f"Bearer {token}", f"Bearer {token}"]})
        self.assertFalse(handler.authorized())
        handler.reply.assert_called_with(401, {"error": "Bearer token required"}, close=True)

        # Duplicate X-UI-Session-ID rejected with 400.
        handler.reply.reset_mock()
        handler.headers = _FakeHeaders({
            "Authorization": [f"Bearer {token}"],
            "X-UI-Session-ID": ["sess-1", "sess-2"],
        })
        self.assertFalse(handler.authorized())
        self.assertEqual(handler.reply.call_args[0][0], 400)


if __name__ == "__main__":
    unittest.main()
