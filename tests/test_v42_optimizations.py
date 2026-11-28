"""Regression & unit tests for v4.2.0 performance and reliability optimizations."""

import gzip
import hashlib
import io
import json
from pathlib import Path
import secrets
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from agent import Client, ClientError, _decompress_bounded
from desktop_driver import DesktopDriver, WINDOWS_TREE_SERVER
from ios_axe import AxeSimulator
from ios_sim_bridge import IosSimulatorSnapshotBridge
from mobile_driver import MobileDriver
from session import Session
from snapshot_engine import SnapshotHistory, diff_snapshots


class _CountingSession(Session):
    """Session subclass counting TCP connections accepted on the server."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.accepted_connections = 0

    def process_request(self, request, address):
        self.accepted_connections += 1
        return super().process_request(request, address)


class _DummyBackend:
    def capture(self):
        return (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x00\x00\x00\x01\x00"
            b"\x08\x02\x00\x00\x00\xd3\x10?\x31\x00\x00\x00\x00IEND\xaeB`\x82"
        )


class _DummyDriver:
    def capabilities(self):
        return ["tree.snapshot", "pointer.click"]

    def execute(self, command, params):
        if command == "tree.snapshot":
            # Emit enough nodes (> 512 bytes JSON) to trigger gzip compression!
            return {
                "nodes": [
                    {
                        "id": str(i),
                        "parent_id": None if i == 0 else "0",
                        "role": "button" if i > 0 else "window",
                        "name": f"Action Button {i}",
                        "label": f"Action Button {i}",
                        "text": f"Action Button {i}",
                        "enabled": True,
                        "visible": True,
                        "bounds": {"x": 10, "y": 20 + i * 40, "width": 200, "height": 36},
                    }
                    for i in range(25)
                ],
                "truncated": False,
            }
        return {"ok": True}


class TestHTTP11KeepAliveAndGzip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="uita-v42-http-"))
        self.token = secrets.token_hex(32)
        self.token_file = self.tmp / "tok"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")
        digest = hashlib.sha256(self.token.encode()).hexdigest()
        self.server = _CountingSession(digest, _DummyBackend(), "linux", _DummyDriver())
        self.server.deadline = time.monotonic() + 120
        self.server.size = (256, 256)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.conn = {
            "url": f"http://127.0.0.1:{self.server.server_port}",
            "transport": "local",
            "session_id": self.server.id,
        }

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_persistent_keep_alive_reuses_single_tcp_connection_and_decompresses_gzip(self):
        client = Client(self.conn, self.token_file, timeout=15, retries=0)
        try:
            ident = client.identify()
            self.assertEqual(ident["id"], self.server.id)
            for _ in range(10):
                snap = client.command("tree.snapshot", {"format": "full"})
                self.assertTrue(snap["ok"])
                self.assertEqual(len(snap["result"]["nodes"]), 25)
            # Also verify POST with empty-ish body (/v1/session/heartbeat) drains cleanly on keep-alive!
            hb = client.heartbeat()
            self.assertTrue(hb["ok"])
            health = client.health()
            self.assertTrue(health["ok"])
            # All 13 sequential HTTP requests must reuse a single TCP connection!
            self.assertEqual(self.server.accepted_connections, 1)
        finally:
            client.close()

    def test_server_sends_gzip_for_large_json_when_client_accepts_it(self):
        import http.client

        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        try:
            body = json.dumps({"request_id": "req_gz_1", "command": "tree.snapshot", "params": {"format": "full"}}).encode()
            c.request(
                "POST",
                "/v2/action",
                body=body,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "gzip",
                    "X-UI-Session-ID": self.server.id,
                },
            )
            resp = c.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Encoding"), "gzip")
            decoded = json.loads(gzip.decompress(raw))
            self.assertEqual(len(decoded["result"]["nodes"]), 25)
            self.assertLess(len(raw), len(gzip.decompress(raw)))
        finally:
            c.close()

    def test_decompress_bounded_rejects_gzip_bomb(self):
        big = b"A" * (64 * 1024)
        compressed = gzip.compress(big)
        with self.assertRaises(ClientError):
            _decompress_bounded(compressed, 1024)

    def test_error_responses_are_not_gzipped_and_preserve_structured_code(self):
        client = Client(self.conn, self.token_file, timeout=15, retries=0)
        try:
            with self.assertRaises(ClientError) as ctx:
                client.command("element.click", {"selector": {"label": "DoesNotExistAtAll999"}})
            self.assertEqual(ctx.exception.status, 404)
            self.assertEqual(ctx.exception.code, "element_not_found")
        finally:
            client.close()


class TestDesktopPersistentWorkers(unittest.TestCase):
    def test_windows_tree_server_script_emits_ready_and_parent_id(self):
        self.assertIn("WriteLine('READY')", WINDOWS_TREE_SERVER)
        self.assertIn("parent_id = $parentId", WINDOWS_TREE_SERVER)
        self.assertIn("SNAPSHOT", WINDOWS_TREE_SERVER)

    def test_desktop_driver_query_line_worker_reuses_process_and_closes(self):
        drv = object.__new__(DesktopDriver)
        drv._linux_worker = None
        drv._win_worker = None
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO('{"nodes":[{"id":"1"}],"truncated":false}\n{"nodes":[{"id":"2"}],"truncated":false}\n')
        drv._start_line_worker = MagicMock(return_value=fake_proc)

        with patch("desktop_driver.platform.system", return_value="Windows"):
            r1 = drv._query_line_worker("_win_worker", ["cmd"], 300)
            r2 = drv._query_line_worker("_win_worker", ["cmd"], 450)
        self.assertEqual(r1["nodes"][0]["id"], "1")
        self.assertEqual(r2["nodes"][0]["id"], "2")
        drv._start_line_worker.assert_called_once()
        self.assertIn("SNAPSHOT 300\nSNAPSHOT 450\n", fake_proc.stdin.getvalue())


class TestAndroidDaemonNativeInput(unittest.TestCase):
    def test_java_daemon_implements_native_tap_swipe_key_injection(self):
        src = (Path(__file__).resolve().parent.parent / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        self.assertIn('if ("tap".equals(cmd))', src)
        self.assertIn('if ("swipe".equals(cmd))', src)
        self.assertIn('if ("key".equals(cmd))', src)
        self.assertIn("injectInputEvent", src)
        self.assertIn("KeyEvent.keyCodeFromString", src)

    def test_mobile_driver_routes_click_swipe_key_to_a11y_daemon_first(self):
        drv = object.__new__(MobileDriver)
        drv.a11y_daemon = MagicMock()
        drv.a11y_daemon.tap.return_value = {"ok": True, "method": "daemon_inject"}
        drv.a11y_daemon.swipe.return_value = {"ok": True, "method": "daemon_inject"}
        drv.a11y_daemon.key.return_value = {"ok": True, "method": "daemon_inject"}
        drv.touch = None
        drv.shell = MagicMock()

        r_click = drv._click({"x": 100, "y": 200})
        self.assertEqual(r_click["method"], "daemon_inject")
        drv.a11y_daemon.tap.assert_called_once()

        r_swipe = drv._swipe({"x": 100, "y": 800, "end_x": 100, "end_y": 200, "duration_ms": 200})
        self.assertEqual(r_swipe["method"], "daemon_inject")
        drv.a11y_daemon.swipe.assert_called_once()

        r_key = drv._keys({"keys": ["back"]})
        self.assertEqual(r_key["method"], "daemon_inject")
        drv.a11y_daemon.key.assert_called_once_with("KEYCODE_BACK")
        drv.shell.assert_not_called()


class TestIosSimulatorSnapshotBridge(unittest.TestCase):
    def test_length_prefixed_unix_socket_roundtrip(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX unavailable")
        tmp = Path(tempfile.mkdtemp(prefix="uita-sb-test-"))
        sock_path = tmp / "bridge.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        srv.listen(2)

        def serve_one():
            conn, _ = srv.accept()
            with conn:
                hdr = conn.recv(4)
                n = struct.unpack(">I", hdr)[0]
                req = json.loads(conn.recv(n).decode("utf-8"))
                reply = {
                    "ok": True,
                    "pid": 4242,
                    "hasRemote": False,
                    "truncated": False,
                    "roots": [{"role": "AXApplication", "pid": 4242, "frame": {"x": 0, "y": 0, "width": 390, "height": 844},
                               "children": [{"role": "AXButton", "AXLabel": "Show", "frame": {"x": 10, "y": 20, "width": 100, "height": 44}}]}],
                }
                wire = json.dumps(reply).encode("utf-8")
                conn.sendall(struct.pack(">I", len(wire)) + wire)

        t = threading.Thread(target=serve_one, daemon=True)
        t.start()
        try:
            bridge = IosSimulatorSnapshotBridge("SIM-UDID", enabled=True)
            bridge._socket_path = sock_path
            bridge._ensure_started = lambda timeout_s=8.0: True
            resp = bridge.snapshot(max_depth=32, max_nodes=500)
            self.assertIsNotNone(resp)
            self.assertEqual(resp["pid"], 4242)
            self.assertEqual(resp["roots"][0]["children"][0]["AXLabel"], "Show")
            bridge._disconnect()
        finally:
            srv.close()
            sock_path.unlink(missing_ok=True)

    def test_axe_simulator_escalates_to_xctest_when_sim_bridge_reports_remote(self):
        mobile = MagicMock()
        mobile.device = "SIM-UDID"
        mobile.app_ids = {"com.example.app"}
        xctest = MagicMock()
        xctest.snapshot.return_value = {
            "nodes": [{"id": "xc1", "role": "button", "label": "kira-fixture.txt", "visible": True}],
            "windows": [],
            "performance": {"engine": "xctest"},
        }
        with tempfile.NamedTemporaryFile() as fake_axe:
            sim = AxeSimulator(fake_axe.name, mobile, xctest=xctest)
            sim.viewport = (390, 844)
            sim.sim_bridge = MagicMock()
            sim.sim_bridge.enabled = True
            sim.sim_bridge.snapshot.return_value = {
                "ok": True,
                "pid": 1234,
                "hasRemote": True,
                "roots": [{"role": "AXApplication", "pid": 1234, "frame": {"x": 0, "y": 0, "width": 390, "height": 844}, "children": []}],
            }
            sim._pid_map = MagicMock(return_value={1234: "com.example.app"})
            sim._remote_candidate_bundles = MagicMock(return_value=["com.apple.DocumentsApp"])
            tree = sim.execute("tree.snapshot", {})
            self.assertEqual(tree["performance"]["engine"], "xctest")
            self.assertEqual(tree["performance"]["escalated_from"], "ios_sim_bridge")
            xctest.snapshot.assert_called_once()


class TestDiffNullTrimming(unittest.TestCase):
    def test_diff_added_nodes_omit_null_default_fields(self):
        hist = SnapshotHistory()
        s1 = {"snapshot_id": "s1", "nodes": [{"id": "1", "parent_id": None, "role": "window", "label": "Home", "visible": True, "enabled": True}]}
        s2 = {
            "snapshot_id": "s2",
            "nodes": [
                {"id": "1", "parent_id": None, "role": "window", "label": "Home", "visible": True, "enabled": True},
                {"id": "2", "parent_id": "1", "role": "button", "label": "Save", "text": "Save", "visible": True, "enabled": True},
            ],
        }
        hist.record(s1, {"node_id_to_ref": {"1": "@e1"}, "identity_to_ref": {}, "next_ref_counter": 2})
        d = diff_snapshots(hist.latest(), s2, curr_generation=2)
        self.assertEqual(d["mode"], "diff")
        self.assertEqual(len(d["added"]), 1)
        added = d["added"][0]
        self.assertEqual(added["label"], "Save")
        self.assertNotIn("value", added)
        self.assertNotIn("numeric_value", added)
        self.assertNotIn("checked", added)
        self.assertNotIn("accessibility_id", added)
        self.assertNotIn("occluded", added)


class TestIssue13InitialCaptureRecovery(unittest.TestCase):
    def test_initial_capture_retries_transient_timeout_and_succeeds(self):
        import subprocess
        import session as session_mod

        fake_session = MagicMock()
        fake_session.capture.side_effect = [
            subprocess.TimeoutExpired(["xcrun", "simctl"], 45),
            RuntimeError("CoreSimulator framebuffer temporarily busy"),
            b"\x89PNG\r\n\x1a\nok",
        ]
        with patch("session.time.sleep", return_value=None):
            res = session_mod._initial_capture(fake_session, 120, lambda: False)
        self.assertEqual(res, b"\x89PNG\r\n\x1a\nok")
        self.assertEqual(fake_session.capture.call_count, 3)

    def test_initial_capture_raises_terminal_diagnostic_on_persistent_failure(self):
        import subprocess
        import session as session_mod

        fake_session = MagicMock()
        fake_session.capture.side_effect = subprocess.TimeoutExpired(["xcrun", "simctl"], 45)
        with patch("session.time.sleep", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                session_mod._initial_capture(fake_session, 120, lambda: False)
        self.assertIn("Initial screenshot capture failed after 4 attempt(s)", str(ctx.exception))
        self.assertEqual(fake_session.capture.call_count, 4)

    def test_initial_capture_stops_immediately_when_cancelled(self):
        import session as session_mod

        fake_session = MagicMock()
        with self.assertRaises(RuntimeError) as ctx:
            session_mod._initial_capture(fake_session, 120, lambda: True)
        self.assertIn("cancelled", str(ctx.exception).lower())
        fake_session.capture.assert_not_called()


class TestIssue14IosBackgroundTransition(unittest.TestCase):
    def _make_sim(self):
        import os
        from ios_axe import AxeSimulator

        mobile = MagicMock()
        mobile.device = "SIM-TEST-UDID"
        mobile.app_ids = {"com.example.app"}
        mobile._app_id.return_value = "com.example.app"
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, mobile)
        sim.viewport = (402, 874)
        return sim

    def test_background_detects_stale_axe_serve_via_oneshot_and_resets_serve(self):
        sim = self._make_sim()
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        sim._serve_proc = fake_proc
        sim._last_engine = "axe_serve"

        def fake_axe(*args, **kwargs):
            if args == ("button", "home"):
                return b"{}"
            sim._last_engine = "axe_serve"
            # Stale axe_serve keeps returning the old foreground app PID!
            return json.dumps([{"pid": 4242, "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}]).encode()

        def fake_oneshot(*args, **kwargs):
            sim._last_engine = "axe_oneshot"
            # One-shot immediately sees SpringBoard (PID 999), not app PID 4242!
            return json.dumps([{"pid": 999, "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}]).encode()

        sim.axe = MagicMock(side_effect=fake_axe)
        sim._axe_oneshot = MagicMock(side_effect=fake_oneshot)
        with patch("process_metrics.simulator_metrics", return_value={"id": "com.example.app", "running": True, "pid": 4242}):
            res = sim.execute("app.background", {"id": "com.example.app", "timeout_ms": 1500})
        self.assertTrue(res["backgrounded"])
        self.assertEqual(res["state"], "background")
        self.assertFalse(res["transition_pending"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["verification_source"], "axe_oneshot")
        # Stale serve process was reset so subsequent calls start fresh on SpringBoard
        self.assertIsNone(sim._serve_proc)
        fake_proc.stdin.close.assert_called_once()

    def test_background_reports_transition_pending_when_hierarchy_unavailable(self):
        from automation import CommandError

        sim = self._make_sim()
        sim.axe = MagicMock(return_value=b"{}")
        sim.observe = MagicMock(side_effect=CommandError("driver_not_ready", "AXe busy", 503))
        with patch("process_metrics.simulator_metrics", return_value={"id": "com.example.app", "running": True, "pid": 4242}):
            res = sim.execute("app.background", {"id": "com.example.app", "timeout_ms": 1000})
        self.assertFalse(res["backgrounded"])
        self.assertEqual(res["state"], "transition_pending")
        self.assertTrue(res["transition_pending"])
        self.assertFalse(res["verified"])

    def test_background_reports_transition_pending_when_app_remains_foreground(self):
        sim = self._make_sim()
        sim.axe = MagicMock(return_value=b"{}")
        sim.observe = MagicMock(return_value=[{"pid": 4242, "frame": {"x": 0, "y": 0, "width": 402, "height": 874}}])
        sim._last_engine = "axe_oneshot"
        with patch("process_metrics.simulator_metrics", return_value={"id": "com.example.app", "running": True, "pid": 4242}):
            res = sim.execute("app.background", {"id": "com.example.app", "timeout_ms": 1000})
        self.assertFalse(res["backgrounded"])
        self.assertEqual(res["state"], "foreground")
        self.assertTrue(res["transition_pending"])
        self.assertFalse(res["verified"])


class TestIssue16ReturnDiffAndPostActionIsolation(unittest.TestCase):
    def test_diff_snapshots_handles_unlabeled_added_and_removed_nodes(self):
        # Exact minimal reproducer from Issue #16
        root = {"id": "1", "role": "window", "label": "Home"}
        history = SnapshotHistory()
        history.record({"snapshot_id": "before", "nodes": [root]}, {"generation": 1})
        after = {
            "snapshot_id": "after",
            "nodes": [
                root,
                {"id": "2", "parent_id": "1", "role": "view", "label": ""},
            ],
        }
        diff = diff_snapshots(history.latest(), after, curr_generation=2)
        self.assertEqual(diff["mode"], "diff")
        self.assertEqual(diff["counts"]["added"], 1)
        self.assertNotIn("label", diff["added"][0])
        self.assertIn('+ view ""', diff["text"])

        # Removing the unlabeled node in the next generation also succeeds cleanly
        history.record(after, {"generation": 2})
        after_rm = {"snapshot_id": "after-rm", "nodes": [root]}
        diff_rm = diff_snapshots(history.latest(), after_rm, curr_generation=3)
        self.assertEqual(diff_rm["mode"], "diff")
        self.assertEqual(diff_rm["counts"]["removed"], 1)
        self.assertIn('- view ""', diff_rm["text"])

    def test_click_with_return_diff_on_unlabeled_added_view_returns_200_and_succeeded_ledger(self):
        from automation import Automation

        class _MockDriver:
            def __init__(self):
                self.clicks = 0

            def capabilities(self):
                return {"tree.snapshot", "pointer.click"}

            def execute(self, command, params):
                if command == "pointer.click":
                    self.clicks += 1
                    return {"clicked": True}
                if command == "tree.snapshot":
                    nodes = [
                        {"id": "1", "parent_id": None, "role": "window", "label": "Party Room", "visible": True, "enabled": True},
                        {
                            "id": "2", "parent_id": "1", "role": "button", "label": "Invite players",
                            "visible": True, "enabled": True,
                            "bounds": {"x": 10, "y": 20, "width": 120, "height": 44},
                        },
                    ]
                    if self.clicks > 0:
                        nodes.append({"id": "3", "parent_id": "1", "role": "view", "label": "", "visible": True, "enabled": True})
                    return {"nodes": nodes, "truncated": False}
                raise AssertionError(f"unexpected command {command}")

        drv = _MockDriver()
        session = MagicMock()
        session.target = "android"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1080, 2400)
        session.startup = {}
        auto = Automation(session, drv)

        st1, r1 = auto.execute({"request_id": "obs-1", "command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(st1, 200)
        btn_ref = next(n["ref"] for n in r1["result"]["nodes"] if n.get("label") == "Invite players")

        st2, r2 = auto.execute({
            "request_id": "click-1",
            "command": "element.click",
            "params": {"ref": btn_ref, "settle": "fast", "return_diff": True},
        })
        self.assertEqual(st2, 200)
        self.assertTrue(r2["ok"])
        self.assertEqual(drv.clicks, 1)
        self.assertEqual(r2["result"]["diff"]["mode"], "diff")
        self.assertEqual(auto.action_status("click-1")["state"], "succeeded")

    def test_post_action_diff_failure_preserves_succeeded_mutation_in_response_and_ledger(self):
        from automation import Automation

        class _MockDriver:
            def __init__(self):
                self.clicks = 0

            def capabilities(self):
                return {"tree.snapshot", "pointer.click"}

            def execute(self, command, params):
                if command == "pointer.click":
                    self.clicks += 1
                    return {"clicked": True}
                if command == "tree.snapshot":
                    return {
                        "nodes": [
                            {"id": "1", "parent_id": None, "role": "window", "label": "Home", "visible": True, "enabled": True},
                            {
                                "id": "2", "parent_id": "1", "role": "button", "label": "Continue",
                                "visible": True, "enabled": True,
                                "bounds": {"x": 10, "y": 20, "width": 100, "height": 40},
                            },
                        ],
                        "truncated": False,
                    }
                raise AssertionError(f"unexpected command {command}")

        drv = _MockDriver()
        session = MagicMock()
        session.target = "android"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1080, 2400)
        session.startup = {}
        auto = Automation(session, drv)
        auto.execute({"request_id": "obs-1", "command": "tree.snapshot", "params": {"format": "compact"}})

        with patch.object(auto, "_compute_diff", side_effect=RuntimeError("synthetic diff failure")):
            st, rep = auto.execute({
                "request_id": "click-preserve-1",
                "command": "element.click",
                "params": {"selector": {"label": "Continue"}, "return_diff": True},
            })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertEqual(drv.clicks, 1)
        self.assertTrue(rep["result"]["mutation_applied"])
        self.assertIn("diff", rep["result"]["post_action_errors"])
        self.assertEqual(auto.action_status("click-preserve-1")["state"], "succeeded")

    def test_internal_keyerror_is_not_misclassified_as_404_target_not_found(self):
        from automation import Automation

        class _BrokenDriver:
            def capabilities(self):
                return {"tree.snapshot"}

            def execute(self, command, params):
                raise KeyError("missing_internal_key")

        drv = _BrokenDriver()
        session = MagicMock()
        session.target = "android"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1080, 2400)
        session.startup = {}
        auto = Automation(session, drv)
        st, rep = auto.execute({"request_id": "bad-1", "command": "tree.snapshot", "params": {}})
        self.assertEqual(st, 500)
        self.assertEqual(rep["error"]["code"], "internal_error")


class TestIssue17MacOSLiveForegroundProbes(unittest.TestCase):
    def test_tree_and_focus_use_live_ax_and_cg_probes_when_nsworkspace_is_stale(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from desktop_driver import MacAccessibility

        class _El:
            def __init__(self, attrs, *, bounds=None):
                self.attrs = dict(attrs)
                self._bounds = bounds

        target_win = _El({"AXRole": "AXWindow", "AXTitle": "Mobile Release Kit"}, bounds={"x": 0, "y": 0, "width": 800, "height": 600})
        target_app_el = _El({"AXRole": "AXApplication", "AXTitle": "Mobile Release Kit", "AXFocusedWindow": target_win})
        stale_app_el = _El({"AXRole": "AXApplication", "AXTitle": "StaleProcess"})
        sys_wide = _El({"AXFocusedApplication": target_app_el})

        ax = MacAccessibility.__new__(MacAccessibility)
        ax.known_windows = {"mac:555:1": (555, target_win)}
        ax.cf = None
        ax.objc = SimpleNamespace(autorelease_pool=nullcontext)

        # NSWorkspace is frozen on stale PID 999 (simulating non-RunLoop server thread!)
        stale_front = SimpleNamespace(processIdentifier=lambda: 999, localizedName=lambda: "Finder")
        ws = SimpleNamespace(frontmostApplication=lambda: stale_front, runningApplications=lambda: [])
        running_target = SimpleNamespace(activateWithOptions_=lambda opts: True, unhide=lambda: None, bundleURL=lambda: None)
        ax.appkit = SimpleNamespace(
            NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: ws),
            NSRunningApplication=SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: running_target if pid == 555 else None),
            NSApplicationActivateIgnoringOtherApps=1 << 1,
            NSApplicationActivateAllWindows=1 << 0,
        )
        # Live AXFocusedApplication & CGWindowList both see signed app PID 555 in front!
        ax.ax = SimpleNamespace(
            AXUIElementCreateSystemWide=lambda: sys_wide,
            AXUIElementGetPid=lambda el, _: (0, 555) if el is target_app_el else (0, 999),
            AXUIElementPerformAction=lambda el, act: 0,
            AXUIElementSetAttributeValue=lambda el, attr, val: 0,
        )
        ax.quartz = SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=lambda opts, wid: [
                {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowOwnerPID": 555,
                 "kCGWindowOwnerName": "Mobile Release Kit", "kCGWindowBounds": {"Width": 800, "Height": 600}},
            ],
        )
        ax.app = lambda pid: target_app_el if pid == 555 else stale_app_el
        ax.value = lambda el, name: el.attrs.get(name) if isinstance(el, _El) else None
        ax.bounds = lambda el: el._bounds if isinstance(el, _El) else None

        # 1. tree() must walk PID 555 (Mobile Release Kit), NOT frozen NSWorkspace PID 999!
        snap = ax.tree(limit=20)
        self.assertTrue(snap["nodes"])
        self.assertTrue(snap["nodes"][0]["id"].startswith("mac:555:"))
        self.assertEqual(snap["nodes"][0]["name"], "Mobile Release Kit")

        # 2. windows.focus must verify PID 555 using live probes despite stale NSWorkspace PID 999!
        res = ax.window_action("windows.focus", {"id": "mac:555:1"})
        self.assertTrue(res["focused"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["frontmost_pid"], 555)
        self.assertEqual(res["frontmost_source"], "ax_focused_app")
        self.assertEqual(res["ax_focused_pid"], 555)
        self.assertEqual(res["cg_top_window_pid"], 555)
        self.assertEqual(res["nsworkspace_pid"], 999)

    def test_focus_failure_includes_multi_probe_diagnostics(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from contract import CommandError
        from desktop_driver import MacAccessibility

        class _El:
            def __init__(self, attrs):
                self.attrs = dict(attrs)

        target_win = _El({"AXRole": "AXWindow", "AXTitle": "Mobile Release Kit"})
        other_app_el = _El({"AXRole": "AXApplication", "AXTitle": "OtherApp"})
        target_app_el = _El({"AXRole": "AXApplication", "AXTitle": "Mobile Release Kit", "AXFrontmost": False})
        sys_wide = _El({"AXFocusedApplication": other_app_el})

        ax = MacAccessibility.__new__(MacAccessibility)
        ax.known_windows = {"mac:555:1": (555, target_win)}
        ax.cf = None
        ax.objc = SimpleNamespace(autorelease_pool=nullcontext)
        ws = SimpleNamespace(
            frontmostApplication=lambda: SimpleNamespace(processIdentifier=lambda: 888, localizedName=lambda: "StaleWS"),
        )
        running_target = SimpleNamespace(activateWithOptions_=lambda opts: False, unhide=lambda: None, bundleURL=lambda: None, activationPolicy=lambda: 0)
        running_other = SimpleNamespace(activationPolicy=lambda: 0)
        ax.appkit = SimpleNamespace(
            NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: ws),
            NSRunningApplication=SimpleNamespace(runningApplicationWithProcessIdentifier_=lambda pid: {555: running_target, 777: running_other}.get(pid)),
            NSApplicationActivationPolicyRegular=0,
            NSApplicationActivateIgnoringOtherApps=1 << 1,
            NSApplicationActivateAllWindows=1 << 0,
        )
        ax.ax = SimpleNamespace(
            AXUIElementCreateSystemWide=lambda: sys_wide,
            AXUIElementGetPid=lambda el, _: (0, 777),
            AXUIElementPerformAction=lambda el, act: 0,
            AXUIElementSetAttributeValue=lambda el, attr, val: 0,
        )
        ax.quartz = SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=lambda opts, wid: [
                {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowOwnerPID": 777,
                 "kCGWindowOwnerName": "OtherApp", "kCGWindowBounds": {"Width": 800, "Height": 600}},
            ],
        )
        ax.app = lambda pid: target_app_el if pid == 555 else other_app_el
        ax.value = lambda el, name: el.attrs.get(name) if isinstance(el, _El) else None

        with patch("desktop_driver.subprocess.run", side_effect=OSError("no osascript")):
            with self.assertRaises(CommandError) as ctx:
                ax.window_action("windows.focus", {"id": "mac:555:1"})
        d = ctx.exception.details
        self.assertEqual(ctx.exception.code, "window_focus_failed")
        self.assertEqual(d["frontmost_source"], "ax_focused_app")
        self.assertEqual(d["ax_focused_pid"], 777)
        self.assertEqual(d["cg_top_window_pid"], 777)
        self.assertEqual(d["nsworkspace_pid"], 888)
        self.assertTrue(d["conflicting_probes"])

    def test_cg_window_filter_skips_non_regular_system_processes(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from desktop_driver import MacAccessibility

        ax = MacAccessibility.__new__(MacAccessibility)
        ax.cf = None
        ax.objc = SimpleNamespace(autorelease_pool=nullcontext)
        reg_app = SimpleNamespace(activationPolicy=lambda: 0)
        daemon_app = SimpleNamespace(activationPolicy=lambda: 2)
        ax.appkit = SimpleNamespace(
            NSApplicationActivationPolicyRegular=0,
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda pid: {100: daemon_app, 555: reg_app}.get(pid),
            ),
        )
        ax.ax = SimpleNamespace()
        ax.quartz = SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=lambda opts, wid: [
                {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowOwnerPID": 99,
                 "kCGWindowOwnerName": "WindowManager", "kCGWindowBounds": {"Width": 1440, "Height": 900}},
                {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowOwnerPID": 100,
                 "kCGWindowOwnerName": "ControlCenter", "kCGWindowBounds": {"Width": 300, "Height": 400}},
                {"kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowOwnerPID": 555,
                 "kCGWindowOwnerName": "Mobile Release Kit", "kCGWindowBounds": {"Width": 800, "Height": 600}},
            ],
        )
        pids = ax._cg_normal_window_pids()
        self.assertEqual(pids, [(555, "Mobile Release Kit")])


if __name__ == "__main__":
    unittest.main()
