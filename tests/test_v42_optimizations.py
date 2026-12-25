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
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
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


def _patch_virtual_clock(module_name: str):
    """Advance module.time.monotonic() on each module.time.sleep() instead of real-time busy-spinning."""
    from contextlib import ExitStack

    now = [1000.0]

    def _mono():
        return now[0]

    def _sleep(dt):
        now[0] += max(0.0, float(dt)) if dt and dt > 0 else 0.05

    stack = ExitStack()
    stack.enter_context(patch(f"{module_name}.time.monotonic", side_effect=_mono))
    stack.enter_context(patch(f"{module_name}.time.sleep", side_effect=_sleep))
    return stack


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
        with _patch_virtual_clock("session"):
            res = session_mod._initial_capture(fake_session, 120, lambda: False)
        self.assertEqual(res, b"\x89PNG\r\n\x1a\nok")
        self.assertEqual(fake_session.capture.call_count, 3)

    def test_initial_capture_raises_terminal_diagnostic_on_persistent_failure(self):
        import subprocess
        import session as session_mod

        fake_session = MagicMock()
        fake_session.capture.side_effect = subprocess.TimeoutExpired(["xcrun", "simctl"], 45)
        with _patch_virtual_clock("session"):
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
        with _patch_virtual_clock("ios_axe"), patch(
            "process_metrics.simulator_metrics",
            return_value={"id": "com.example.app", "running": True, "pid": 4242},
        ):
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
        with _patch_virtual_clock("ios_axe"), patch(
            "process_metrics.simulator_metrics",
            return_value={"id": "com.example.app", "running": True, "pid": 4242},
        ):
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
        with _patch_virtual_clock("ios_axe"), patch(
            "process_metrics.simulator_metrics",
            return_value={"id": "com.example.app", "running": True, "pid": 4242},
        ):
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


class TestIssue20RetryableInitialCapture(unittest.TestCase):
    def test_initial_capture_retries_retryable_command_error_and_succeeds(self):
        from contract import CommandError
        import session as session_mod

        fake_session = MagicMock()
        fake_session.capture.side_effect = [
            CommandError(
                "driver_not_ready",
                "AXe describe-ui unavailable: Command 'axe' timed out after 20 seconds",
                503,
                retryable=True,
                retry_after_ms=500,
            ),
            b"\x89PNG\r\n\x1a\nok-second-frame",
        ]
        with _patch_virtual_clock("session"):
            res = session_mod._initial_capture(fake_session, 45, lambda: False)
        self.assertEqual(res, b"\x89PNG\r\n\x1a\nok-second-frame")
        self.assertEqual(fake_session.capture.call_count, 2)

    def test_initial_capture_does_not_retry_non_retryable_command_error(self):
        from contract import CommandError
        import session as session_mod

        for flag in (False, None):
            with self.subTest(retryable=flag):
                fake_session = MagicMock()
                fake_session.capture.side_effect = CommandError(
                    "invalid_arguments", "Permanent viewport misconfiguration", 400, retryable=flag,
                )
                with _patch_virtual_clock("session"):
                    with self.assertRaises(CommandError) as ctx:
                        session_mod._initial_capture(fake_session, 45, lambda: False)
                self.assertEqual(ctx.exception.code, "invalid_arguments")
                self.assertEqual(fake_session.capture.call_count, 1)

    def test_initial_capture_stops_after_four_attempts_on_continuous_retryable_command_error(self):
        from contract import CommandError
        import session as session_mod

        fake_session = MagicMock()
        fake_session.capture.side_effect = CommandError(
            "driver_not_ready", "AXe describe-ui unavailable", 503, retryable=True, retry_after_ms=500,
        )
        with _patch_virtual_clock("session"):
            with self.assertRaises(RuntimeError) as ctx:
                session_mod._initial_capture(fake_session, 45, lambda: False)
        self.assertIn("Initial screenshot capture failed after 4 attempt(s)", str(ctx.exception))
        self.assertIsInstance(ctx.exception.__cause__, CommandError)
        self.assertEqual(fake_session.capture.call_count, 4)


class TestIssue21DesktopWheelScrollIntoView(unittest.TestCase):
    def test_macos_webkit_scroll_into_view_uses_wheel_and_aligns_to_target_column(self):
        from automation import Automation

        class _MacWebKitDriver:
            def __init__(self):
                self.scroll_offset = 0
                self.scroll_calls = []
                self.drag_calls = []

            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "pointer.drag", "pointer.scroll"}

            def execute(self, command, params):
                if command == "pointer.drag":
                    # Dragging inside macOS WKWebView selects text and does NOT scroll!
                    self.drag_calls.append(dict(params))
                    return {"dragged": True}
                if command == "pointer.scroll":
                    self.scroll_calls.append(dict(params))
                    # Only wheel events inside the right-hand main pane (x >= 350) scroll the content!
                    if 350 <= params["x"] <= 1150 and 100 <= params["y"] <= 750:
                        self.scroll_offset = max(0, min(600, self.scroll_offset + params.get("dy", 0) * 18))
                    return {"scrolled": True}
                if command == "tree.snapshot":
                    # Window is (100, 100, 1050, 650) on a 1440x900 desktop; full-document AXWebArea is 1600px tall.
                    # Disclosure starts below screen at y=980 in the right-hand main pane (x=720..1040).
                    disc_y = 980 - self.scroll_offset
                    return {
                        "nodes": [
                            {
                                "id": "mac:1:0", "parent_id": None, "role": "window", "name": "Mobile Release Kit",
                                "visible": True, "enabled": True,
                                "bounds": {"x": 100, "y": 100, "width": 1050, "height": 650},
                            },
                            {
                                "id": "mac:1:0.0", "parent_id": "mac:1:0", "role": "webarea", "name": "Overview",
                                "visible": True, "enabled": True,
                                "bounds": {"x": 100, "y": 128, "width": 1050, "height": 1600},
                            },
                            {
                                "id": "mac:1:0.0.1", "parent_id": "mac:1:0.0", "role": "heading",
                                "name": "Project Overview", "visible": True, "enabled": True,
                                "bounds": {"x": 420, "y": 160 - self.scroll_offset, "width": 300, "height": 32},
                            },
                            {
                                "id": "mac:1:0.0.2", "parent_id": "mac:1:0.0", "role": "disclosuretriangle",
                                "name": "Edit version & build number", "label": "Edit version & build number",
                                "visible": True, "enabled": True,
                                "bounds": {"x": 720, "y": disc_y, "width": 320, "height": 34},
                            },
                        ],
                        "truncated": False,
                    }
                raise AssertionError(f"unexpected command {command}")

        drv = _MacWebKitDriver()
        session = MagicMock()
        session.target = "macos"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1440, 900)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "scroll-mac-1",
                "command": "element.scroll_into_view",
                "params": {
                    "selector": {
                        "label_contains": "Edit version & build number",
                        "role": "disclosuretriangle",
                        "enabled": True,
                    },
                    "max_scrolls": 5,
                },
            })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["result"]["found"])
        self.assertEqual(drv.drag_calls, [])
        self.assertGreaterEqual(len(drv.scroll_calls), 1)
        for call in drv.scroll_calls:
            # Must scroll downward with positive dy, aligned in target's column & clipped inside window!
            self.assertGreater(call["dy"], 0)
            self.assertGreaterEqual(call["x"], 720)
            self.assertLessEqual(call["x"], 1040)
            self.assertGreaterEqual(call["y"], 128)
            self.assertLessEqual(call["y"], 749)

    def test_mobile_scroll_into_view_continues_using_pointer_drag(self):
        from automation import Automation

        class _MobileDriver:
            def __init__(self):
                self.offset = 0
                self.drag_calls = []
                self.scroll_calls = []

            def capabilities(self):
                return {"tree.snapshot", "pointer.drag", "pointer.scroll"}

            def execute(self, command, params):
                if command == "pointer.drag":
                    self.drag_calls.append(dict(params))
                    self.offset += 400
                    return {"dragged": True}
                if command == "pointer.scroll":
                    self.scroll_calls.append(dict(params))
                    return {"scrolled": True}
                if command == "tree.snapshot":
                    y = 1100 - self.offset
                    return {
                        "nodes": [
                            {"id": "1", "parent_id": None, "role": "scrollarea", "visible": True, "enabled": True,
                             "bounds": {"x": 0, "y": 0, "width": 400, "height": 800}},
                            {"id": "2", "parent_id": "1", "role": "button", "label": "Deep Button",
                             "visible": y < 800, "enabled": True,
                             "bounds": {"x": 40, "y": y, "width": 200, "height": 44} if y < 800 else None,
                             "raw_bounds": {"x": 40, "y": y, "width": 200, "height": 44}},
                        ],
                        "truncated": False,
                    }
                raise AssertionError(command)

        drv = _MobileDriver()
        session = MagicMock()
        session.target = "ios"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (400, 800)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "scroll-ios-1",
                "command": "element.scroll_into_view",
                "params": {"selector": {"label": "Deep Button"}, "max_scrolls": 5},
            })
        self.assertEqual(st, 200)
        self.assertTrue(rep["result"]["found"])
        self.assertGreaterEqual(len(drv.drag_calls), 1)
        self.assertEqual(drv.scroll_calls, [])


class TestIssue22StandaloneXCTestViewport(unittest.TestCase):
    def _alert_roots(self, w=420, h=912):
        def node(role, label, x, y, nw, nh, children=()):
            return {
                "role": role,
                "AXLabel": label,
                "frame": {"x": x, "y": y, "width": nw, "height": nh},
                "children": list(children),
            }

        return [
            node("Application", "Sample", 0, 0, w, h, [
                node("Alert", "Alert Dialog", 50, 385, 320, 165, [
                    node("StaticText", "Message", 80, 430, 260, 30),
                    node("Button", "Ok", 70, 494, 135, 40),
                    node("Button", "Cancel", 210, 494, 135, 40),
                ]),
            ]),
        ]

    def test_snapshot_derives_viewport_from_target_app_root_and_preserves_alert_buttons(self):
        from types import SimpleNamespace
        from ios_xctest import IosXCTestDriver

        roots = self._alert_roots(420, 912)
        driver = IosXCTestDriver(
            "http://127.0.0.1:12345",
            SimpleNamespace(app_ids={"example.native.alert"}, device="fixture"),
        )
        # Even when runner metadata / stale cached viewport reports 320x480,
        # the target Application root frame (420x912) must govern visibility clipping!
        driver.viewport = (320, 480)
        raw = {"viewport": {"width": 320, "height": 480}, "roots": roots}
        with patch.object(driver.client, "snapshot_raw", return_value=raw):
            snap = driver.execute("tree.snapshot", {"include_hidden": False})
        names = {row.get("name") or row.get("label") for row in snap["nodes"]}
        self.assertIn("Message", names)
        self.assertIn("Ok", names)
        self.assertIn("Cancel", names)
        self.assertEqual(driver.viewport, (420, 912))

    def test_capture_validates_viewport_against_framebuffer_and_handles_rotation(self):
        import sys
        from types import SimpleNamespace
        from ios_xctest import IosXCTestDriver

        try:
            from PIL import Image
            has_pil = True
        except ImportError:
            has_pil = False

        driver = IosXCTestDriver(
            "http://127.0.0.1:12345",
            SimpleNamespace(app_ids={"example.native.alert"}, device="fixture", is_physical_ios=False),
        )
        portrait_raw = {"viewport": {"width": 320, "height": 480}, "roots": self._alert_roots(420, 912)}
        landscape_raw = {"viewport": {"width": 320, "height": 480}, "roots": self._alert_roots(912, 420)}

        if has_pil:
            def make_png(w, h):
                buf = io.BytesIO()
                Image.new("RGB", (w, h), (20, 40, 60)).save(buf, "PNG")
                return buf.getvalue()

            # Portrait 3x iPhone Air framebuffer (1260x2736) with bogus 320x480 UIScreen viewport
            with patch.object(driver.client, "screenshot", return_value=make_png(1260, 2736)), \
                 patch.object(driver.client, "snapshot_raw", return_value=portrait_raw):
                out = driver.capture()
            with Image.open(io.BytesIO(out)) as img:
                self.assertEqual(img.size, (420, 912))
            self.assertEqual(driver.viewport, (420, 912))

            # Rotation to landscape (2736x1260) refreshes viewport to (912, 420)
            with patch.object(driver.client, "screenshot", return_value=make_png(2736, 1260)), \
                 patch.object(driver.client, "snapshot_raw", return_value=landscape_raw):
                out_rot = driver.capture()
            with Image.open(io.BytesIO(out_rot)) as img:
                self.assertEqual(img.size, (912, 420))
            self.assertEqual(driver.viewport, (912, 420))
            return

        class _FakeImg:
            def __init__(self, size):
                self.size = size
                self.resized_to = None

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def resize(self, new_size, *_a):
                child = _FakeImg(new_size)
                child.resized_to = new_size
                return child

            def save(self, buf, _fmt):
                buf.write(f"PNG:{self.size[0]}x{self.size[1]}".encode())

        class _FakeImageMod:
            Resampling = SimpleNamespace(LANCZOS=1)

            @staticmethod
            def open(bio):
                w, h = map(int, bio.getvalue().decode().split("x"))
                return _FakeImg((w, h))

        fake_pil = SimpleNamespace(Image=_FakeImageMod)
        with patch.dict(sys.modules, {"PIL": fake_pil, "PIL.Image": _FakeImageMod}):
            with patch.object(driver.client, "screenshot", return_value=b"1260x2736"), \
                 patch.object(driver.client, "snapshot_raw", return_value=portrait_raw):
                out = driver.capture()
            self.assertEqual(out, b"PNG:420x912")
            self.assertEqual(driver.viewport, (420, 912))

            with patch.object(driver.client, "screenshot", return_value=b"2736x1260"), \
                 patch.object(driver.client, "snapshot_raw", return_value=landscape_raw):
                out_rot = driver.capture()
            self.assertEqual(out_rot, b"PNG:912x420")
            self.assertEqual(driver.viewport, (912, 420))

    def test_resolve_viewport_rejects_aspect_mismatched_320x480_when_roots_empty(self):
        from ios_xctest import _resolve_xctest_viewport

        vp = _resolve_xctest_viewport(
            {"viewport": {"width": 320, "height": 480}, "roots": []},
            image_size=(1260, 2736),
        )
        self.assertEqual(vp, (1260, 2736))

    def test_xctest_host_plist_and_swift_runner_use_native_screen_and_root_viewport(self):
        root = Path(__file__).resolve().parent.parent
        plist = (root / "ios_xctest" / "HostApp" / "Info.plist").read_text(encoding="utf-8")
        self.assertIn("<key>UILaunchScreen</key>", plist)
        self.assertNotIn("<string></string>", plist)

        swift = (root / "ios_xctest" / "RunnerTests" / "UitaXCTestRunner.swift").read_text(encoding="utf-8")
        self.assertIn("resolveViewport(from: roots)", swift)
        self.assertIn('XCUIApplication(bundleIdentifier: "com.apple.springboard").frame', swift)


class TestIssue24IosDoubleTap(unittest.TestCase):
    def _make_sim(self, *, xctest=None, use_serve=True):
        import os

        mobile = MagicMock()
        mobile.device = "SIM-DBL-UDID"
        mobile.app_ids = {"io.github.apdelrahman1911.nativecmpkit.sample"}
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, mobile, xctest=xctest)
        sim.viewport = (402, 874)
        sim._use_serve = use_serve
        return sim

    def test_double_tap_and_click_count2_use_native_xctest_when_available(self):
        xctest = MagicMock()
        xctest.tap.return_value = {"ok": True, "x": 201, "y": 494, "count": 2}
        sim = self._make_sim(xctest=xctest)
        sim.axe = MagicMock(side_effect=AssertionError("broken axe gesture double-tap must not be called"))

        r1 = sim.execute("pointer.double_tap", {"x": 201, "y": 494})
        self.assertEqual(r1["taps"], 2)
        self.assertEqual(r1["method"], "xctest_double_tap")

        r2 = sim.execute("pointer.click", {"x": 201, "y": 494, "count": 2, "interval_ms": 90})
        self.assertEqual(r2["taps"], 2)
        self.assertEqual(r2["method"], "xctest_double_tap")
        self.assertEqual(r2["interval_ms"], 90)
        self.assertEqual(xctest.tap.call_count, 2)
        xctest.tap.assert_called_with(201, 494, duration=0.0, count=2)

    def test_double_tap_uses_two_timed_axe_serve_taps_within_compose_window(self):
        sim = self._make_sim(xctest=None, use_serve=True)
        sim._axe_serve = MagicMock(return_value=b"{}")
        slept = []
        with patch("ios_axe.time.sleep", side_effect=lambda s: slept.append(s)):
            res = sim.execute("pointer.click", {"x": 201, "y": 494, "count": 2, "interval_ms": 90})
        self.assertEqual(res["taps"], 2)
        self.assertEqual(res["method"], "axe_serve_double_tap")
        self.assertEqual(res["interval_ms"], 90)
        self.assertEqual([c.args for c in sim._axe_serve.call_args_list], [
            ("tap", "-x", "201", "-y", "494"),
            ("tap", "-x", "201", "-y", "494"),
        ])
        self.assertEqual(slept, [0.09])

    def test_double_tap_falls_back_to_single_process_axe_batch_without_gesture_double_tap(self):
        sim = self._make_sim(xctest=None, use_serve=False)
        sim._axe_oneshot = MagicMock(return_value=b"{}")
        res = sim.execute("pointer.double_tap", {"x": 201, "y": 494})
        self.assertEqual(res["taps"], 2)
        self.assertEqual(res["method"], "axe_batch_double_tap")
        sim._axe_oneshot.assert_called_once()
        args = sim._axe_oneshot.call_args.args
        self.assertEqual(args[0], "batch")
        self.assertNotIn("double-tap", args)
        self.assertEqual(args.count("--step"), 2)


class TestIssue25IosRemoteXpcWindowsAndTrees(unittest.TestCase):
    def _make_sim(self, xctest):
        import os

        mobile = MagicMock()
        mobile.device = "SIM-XPC-UDID"
        mobile.app_ids = {"io.github.apdelrahman1911.nativecmpkit.sample"}
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, mobile, xctest=xctest)
        sim.viewport = (402, 874)
        sim.sim_bridge = MagicMock(enabled=False)
        return sim

    def test_source_tree_preserves_remote_owner_modal_flags_and_occludes_background_app(self):
        from ios_axe import source_tree

        roots = [
            {
                "role": "Application", "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                "is_remote_host": False, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                "children": [
                    {"role": "Button", "AXLabel": "Pick Image", "frame": {"x": 40, "y": 200, "width": 200, "height": 44}},
                ],
            },
            {
                "role": "Application", "owner_app": "com.apple.mobileslideshow",
                "is_remote_host": True, "frame": {"x": 0, "y": 100, "width": 402, "height": 774},
                "children": [
                    {"role": "Button", "AXLabel": "Cancel", "frame": {"x": 16, "y": 120, "width": 80, "height": 36}},
                    {"role": "Image", "AXLabel": "Kira fixture", "frame": {"x": 10, "y": 220, "width": 120, "height": 120}},
                ],
            },
        ]
        tree = source_tree(roots, (402, 874))
        self.assertEqual(len(tree["windows"]), 2)
        picker_win = tree["windows"][1]
        self.assertEqual(picker_win["owner_app"], "com.apple.mobileslideshow")
        self.assertEqual(picker_win["type"], "sheet")
        self.assertTrue(picker_win["modal"])
        self.assertTrue(picker_win["dismissible"])
        self.assertTrue(picker_win["is_remote"])
        by_label = {n.get("label"): n for n in tree["nodes"] if n.get("label")}
        self.assertTrue(by_label["Pick Image"].get("occluded"))
        self.assertFalse(by_label["Kira fixture"].get("occluded", False))
        self.assertFalse(by_label["Cancel"].get("occluded", False))

    def test_ui_windows_and_snapshot_expose_phpicker_and_share_sheet_via_xctest(self):
        from ios_axe import source_tree

        share_roots = [
            {
                "role": "Application", "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                "is_remote_host": False, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                "children": [
                    {"role": "Button", "AXLabel": "Share Text", "frame": {"x": 40, "y": 200, "width": 200, "height": 44}},
                ],
            },
            {
                "role": "Application", "owner_app": "com.apple.SharingViewService",
                "is_remote_host": True, "frame": {"x": 0, "y": 320, "width": 402, "height": 554},
                "children": [
                    {"role": "StaticText", "AXLabel": "Hello from Kira!", "frame": {"x": 24, "y": 350, "width": 300, "height": 28}},
                    {"role": "Button", "AXLabel": "Copy", "frame": {"x": 24, "y": 420, "width": 160, "height": 44}},
                    {"role": "Button", "AXLabel": "Save to Files", "frame": {"x": 24, "y": 480, "width": 200, "height": 44}},
                    {"role": "Button", "AXLabel": "Close", "frame": {"x": 340, "y": 340, "width": 44, "height": 44}},
                ],
            },
        ]

        def fake_xctest_snapshot(viewport, **kwargs):
            t = source_tree(share_roots, viewport, window_filter=kwargs.get("window_filter"))
            t["performance"] = {
                "engine": "ios_xctest",
                "probed_bundles": ["io.github.apdelrahman1911.nativecmpkit.sample", "com.apple.SharingViewService"],
            }
            return t

        xctest = MagicMock()
        xctest.snapshot.side_effect = fake_xctest_snapshot
        sim = self._make_sim(xctest)
        # Underlying AXe observe() only sees the app's screen labels, NOT the share sheet!
        sim.observe = MagicMock(return_value=[share_roots[0]])
        sim._pid_map = MagicMock(return_value={
            100: "io.github.apdelrahman1911.nativecmpkit.sample",
            200: "com.apple.SharingViewService",
            201: "com.apple.sharingd",
            202: "com.apple.photolibraryd",
        })

        # _remote_candidate_bundles picks up SharingViewService while excluding *d daemons
        cands = sim._remote_candidate_bundles()
        self.assertIn("com.apple.SharingViewService", cands)
        self.assertNotIn("com.apple.sharingd", cands)
        self.assertNotIn("com.apple.photolibraryd", cands)

        # ui.windows exposes the remote share sheet window!
        wins = sim.execute("ui.windows", {})["windows"]
        owners = [w["owner_app"] for w in wins]
        self.assertIn("com.apple.SharingViewService", owners)
        share_win = next(w for w in wins if w["owner_app"] == "com.apple.SharingViewService")
        self.assertTrue(share_win["modal"])
        self.assertTrue(share_win["dismissible"])

        # tree.snapshot escalates to XCTest and exposes Share Sheet buttons!
        snap = sim.execute("tree.snapshot", {})
        labels = {n.get("label") for n in snap["nodes"]}
        self.assertIn("Hello from Kira!", labels)
        self.assertIn("Copy", labels)
        self.assertIn("Save to Files", labels)

        # ui.target scopes tree.snapshot by remote owner_app!
        sim.execute("ui.target", {"owner_app": "com.apple.SharingViewService"})
        scoped = sim.execute("tree.snapshot", {})
        scoped_owners = {n.get("owner_app") for n in scoped["nodes"]}
        self.assertEqual(scoped_owners, {"com.apple.SharingViewService"})


class TestIssue26IosCameraRecovery(unittest.TestCase):
    def _make_sim(self, xctest):
        import os

        mobile = MagicMock()
        mobile.device = "SIM-CAM-UDID"
        mobile.app_ids = {"io.github.apdelrahman1911.nativecmpkit.sample"}
        mobile._app_id.return_value = "io.github.apdelrahman1911.nativecmpkit.sample"
        mobile.environment.ios_locales = {}
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, mobile, xctest=xctest)
        sim.viewport = (402, 874)
        sim.sim_bridge = MagicMock(enabled=False)
        return sim

    def test_snapshot_and_ui_windows_recover_via_xctest_when_axe_returns_503_app_not_ready(self):
        from contract import CommandError
        from ios_axe import source_tree

        sb_roots = [
            {
                "role": "Application", "owner_app": "com.apple.springboard",
                "is_remote_host": True, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                "children": [
                    {
                        "role": "Alert", "AXLabel": "Camera Access",
                        "frame": {"x": 50, "y": 340, "width": 302, "height": 180},
                        "children": [
                            {"role": "StaticText", "AXLabel": "Sample Would Like to Access the Camera",
                             "frame": {"x": 70, "y": 360, "width": 262, "height": 44}},
                            {"role": "Button", "AXLabel": "Don't Allow",
                             "frame": {"x": 65, "y": 460, "width": 130, "height": 44}},
                            {"role": "Button", "AXLabel": "Allow",
                             "frame": {"x": 205, "y": 460, "width": 130, "height": 44}},
                        ],
                    },
                ],
            },
        ]
        xctest = MagicMock()
        xctest.snapshot.side_effect = lambda vp, **kw: {
            **source_tree(sb_roots, vp),
            "performance": {"engine": "ios_xctest", "probed_bundles": ["com.apple.springboard"]},
        }
        sim = self._make_sim(xctest)
        sim.observe = MagicMock(side_effect=CommandError("app_not_ready", "AXe did not return an active application hierarchy.", 503, retryable=True))
        sim._pid_map = MagicMock(return_value={300: "com.apple.camera"})

        wins = sim.execute("ui.windows", {})["windows"]
        self.assertEqual(wins[0]["owner_app"], "com.apple.springboard")
        self.assertTrue(wins[0]["modal"])

        snap = sim.execute("tree.snapshot", {})
        labels = {n.get("label") for n in snap["nodes"]}
        self.assertIn("Allow", labels)
        self.assertIn("Don't Allow", labels)
        self.assertEqual(snap["performance"]["recovered_from_error"], "app_not_ready")

    def test_app_restart_clears_wedged_camera_and_springboard_alert_and_recovers(self):
        from ios_axe import source_tree

        sb_roots = [
            {
                "role": "Application", "owner_app": "com.apple.springboard",
                "is_remote_host": True, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
                "children": [
                    {"role": "Button", "AXLabel": "Don't Allow", "frame": {"x": 65, "y": 460, "width": 130, "height": 44}},
                ],
            },
        ]
        xctest = MagicMock()
        xctest.snapshot.side_effect = lambda vp, **kw: {
            **source_tree(sb_roots, vp),
            "performance": {"engine": "ios_xctest", "probed_bundles": ["com.apple.springboard"]},
        }
        sim = self._make_sim(xctest)
        stale_proc = MagicMock()
        stale_proc.poll.return_value = None
        sim._serve_proc = stale_proc
        sim._pid_map = MagicMock(return_value={300: "com.apple.camera"})
        sim.mobile.execute.return_value = {"id": "io.github.apdelrahman1911.nativecmpkit.sample"}
        sim.observe = MagicMock(return_value=[{
            "role": "AXApplication", "pid": 5555, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
            "children": [{"role": "AXButton", "AXLabel": "Home", "frame": {"x": 20, "y": 60, "width": 100, "height": 44}}],
        }])

        with patch("process_metrics.simulator_metrics", return_value={"id": "io.github.apdelrahman1911.nativecmpkit.sample", "running": True, "pid": 5555}), \
             patch("ios_axe.time.sleep", return_value=None):
            res = sim.execute("app.restart", {"id": "io.github.apdelrahman1911.nativecmpkit.sample", "wait_ready": True})

        self.assertTrue(res["ready"])
        self.assertEqual(res["pid"], 5555)
        # Stale serve handle was reset, stray camera host terminated, SpringBoard alert dismissed, Home pressed!
        self.assertIsNone(sim._serve_proc)
        sim.mobile.simctl.assert_any_call("terminate", "com.apple.camera", timeout=5)
        xctest.tap.assert_called_once_with(130, 482)
        xctest.button.assert_called_once_with("home")

    def test_xctest_swift_runner_recursively_detects_springboard_modals_and_remote_hosts(self):
        swift = (Path(__file__).resolve().parent.parent / "ios_xctest" / "RunnerTests" / "UitaXCTestRunner.swift").read_text(encoding="utf-8")
        self.assertIn("containsModalElement(snap)", swift)
        self.assertIn("hasVisibleRemoteContent(snap)", swift)
        self.assertIn("com.apple.SharingViewService", swift)
        self.assertIn("com.apple.mobileslideshow.photospicker", swift)
        self.assertIn("com.apple.camera", swift)
        self.assertIn("let rawCandidates = extraBundles + priorityHosts + Self.remoteSystemBundles", swift)


class TestIssue28IosHybridLatencyAndDeadlines(unittest.TestCase):
    def _make_sim(self, xctest=None):
        import os

        mobile = MagicMock()
        mobile.device = "SIM-HYBRID-UDID"
        mobile.app_ids = {"me.parlor.ios.debug"}
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, mobile, xctest=xctest)
        sim.viewport = (393, 852)
        sim.sim_bridge = MagicMock(enabled=False)
        return sim

    def test_ordinary_snapshot_and_settle_poll_do_not_escalate_to_xctest_for_idle_baseline_services(self):
        xctest = MagicMock()
        sim = self._make_sim(xctest=xctest)
        sim.observe = MagicMock(return_value=[{
            "role": "AXApplication", "pid": 100, "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
            "children": [{"role": "AXButton", "AXLabel": "Party Room", "frame": {"x": 20, "y": 100, "width": 200, "height": 44}}],
        }])
        # Idle iOS system services already sitting in launchctl before any sheet opens!
        sim._pid_map = MagicMock(return_value={
            100: "me.parlor.ios.debug",
            200: "com.apple.SharingViewService",
            201: "com.apple.QuickLookUIService",
        })

        snap1 = sim.execute("tree.snapshot", {"limit": 260, "include_hidden": False})
        self.assertEqual(xctest.snapshot.call_count, 0)
        self.assertIn("stages_ms", snap1["performance"])
        self.assertIn("axe_ms", snap1["performance"]["stages_ms"])
        self.assertIn("normalize_ms", snap1["performance"]["stages_ms"])

        # Repeated ordinary snapshots & settle polls must also NOT pay XCTest overhead!
        snap2 = sim.execute("tree.snapshot", {"_settle_poll": True})
        self.assertEqual(xctest.snapshot.call_count, 0)
        self.assertIn("stages_ms", snap2["performance"])

        # When a NEW remote UIViewService PID spawns (e.g. Share Sheet opens), XCTest escalates!
        from ios_axe import source_tree
        share_roots = [
            {
                "role": "Application", "owner_app": "me.parlor.ios.debug", "is_remote_host": False,
                "frame": {"x": 0, "y": 0, "width": 393, "height": 852}, "children": [],
            },
            {
                "role": "Application", "owner_app": "com.apple.UIKit.ShareUI", "is_remote_host": True,
                "frame": {"x": 0, "y": 300, "width": 393, "height": 552},
                "children": [{"role": "Button", "AXLabel": "Copy", "frame": {"x": 20, "y": 360, "width": 120, "height": 44}}],
            },
        ]
        xctest.snapshot.side_effect = lambda vp, **kw: {
            **source_tree(share_roots, vp),
            "performance": {"engine": "ios_xctest", "probed_bundles": ["me.parlor.ios.debug", "com.apple.UIKit.ShareUI"]},
        }
        sim._pid_map.return_value = {
            100: "me.parlor.ios.debug",
            200: "com.apple.SharingViewService",
            201: "com.apple.QuickLookUIService",
            350: "com.apple.UIKit.ShareUI",
        }
        snap3 = sim.execute("tree.snapshot", {})
        self.assertEqual(xctest.snapshot.call_count, 1)
        self.assertIn("xctest_ms", snap3["performance"]["stages_ms"])
        self.assertTrue(any(n.get("label") == "Copy" for n in snap3["nodes"]))

    def test_axe_serve_readline_times_out_and_resets_hung_process(self):
        sim = self._make_sim(xctest=None)
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = MagicMock()
        fake_proc.stdout.fileno.return_value = 99
        sim._serve_proc = fake_proc

        with patch("ios_axe.select.select", return_value=([], [], [])):
            res = sim._axe_serve("describe-ui", timeout=0.05)
        # Since v4.5.4 (#67) a command sent without a reply is marked as such, not as never sent.
        import ios_axe
        self.assertIs(res, ios_axe._SENT_NO_REPLY)
        self.assertIsNone(sim._serve_proc)

    def test_axe_serve_partial_line_without_newline_respects_deadline(self):
        import os
        if os.name != "posix":
            self.skipTest("AXe serve pipe select() runs on POSIX (macOS)")

        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, b'{"schema":"axe.output.command-result","partial":true')
            with os.fdopen(r_fd, "rb", buffering=0) as r_stream:
                buf = bytearray()
                t0 = time.monotonic()
                line = AxeSimulator._readline_bounded(r_stream, 0.08, buf)
                elapsed = time.monotonic() - t0
            self.assertIsNone(line)
            self.assertLess(elapsed, 0.5)
            # Partial bytes were read into buf without hanging past deadline
            self.assertTrue(buf.startswith(b'{"schema"'))
        finally:
            os.close(w_fd)

    def test_axe_serve_multi_chunk_line_and_leftover_buffer(self):
        import os
        if os.name != "posix":
            self.skipTest("AXe serve pipe select() runs on POSIX (macOS)")

        r_fd, w_fd = os.pipe()
        try:
            buf = bytearray()
            with os.fdopen(r_fd, "rb", buffering=0) as r_stream:
                os.write(w_fd, b'{"ok":true,"n":1}\n{"ok":true,')
                line1 = AxeSimulator._readline_bounded(r_stream, 0.5, buf)
                self.assertEqual(line1, '{"ok":true,"n":1}\n')
                os.write(w_fd, b'"n":2}\n')
                line2 = AxeSimulator._readline_bounded(r_stream, 0.5, buf)
                self.assertEqual(line2, '{"ok":true,"n":2}\n')
                self.assertEqual(bytes(buf), b"")
        finally:
            os.close(w_fd)

    def test_sim_bridge_does_not_block_first_snapshot_while_compiling_and_disables_after_timeouts(self):
        with patch.object(IosSimulatorSnapshotBridge, "_cached_binary_path", return_value=None), \
             patch.object(IosSimulatorSnapshotBridge, "warm_async") as mock_warm:
            bridge = IosSimulatorSnapshotBridge("SIM-UDID", enabled=True)
            mock_warm.assert_called_once()
            t0 = time.monotonic()
            resp = bridge.snapshot(max_depth=32, max_nodes=260, deadline=time.monotonic() + 2.0)
            elapsed = time.monotonic() - t0
            self.assertIsNone(resp)
            self.assertLess(elapsed, 0.2)

        # Two consecutive request timeouts must stop the process and disable the bridge.
        bridge2 = IosSimulatorSnapshotBridge("SIM-UDID", enabled=False)
        bridge2.enabled = True
        bridge2._ensure_started = MagicMock(return_value=True)
        bridge2._connect = MagicMock(side_effect=TimeoutError("timed out"))
        bridge2.stop_process = MagicMock()
        self.assertIsNone(bridge2.snapshot(deadline=time.monotonic() + 2.0))
        self.assertIsNone(bridge2._disabled_reason)
        self.assertIsNone(bridge2.snapshot(deadline=time.monotonic() + 2.0))
        self.assertEqual(bridge2._disabled_reason, "request_timeout")
        self.assertEqual(bridge2.stop_process.call_count, 2)

    def test_ios_snapshot_budget_raises_typed_driver_timeout_with_stages_ms(self):
        import subprocess
        from contract import CommandError

        xctest = MagicMock()
        xctest.snapshot_raw = MagicMock()
        xctest.snapshot.side_effect = RuntimeError("XCTest runner request failed: timed out")
        sim = self._make_sim(xctest=xctest)
        sim.axe = MagicMock(side_effect=subprocess.TimeoutExpired(["axe", "describe-ui"], 10))
        sim._remote_candidate_bundles = MagicMock(return_value=[])

        with self.assertRaises(CommandError) as ctx:
            sim.execute("tree.snapshot", {"limit": 260})
        err = ctx.exception
        self.assertEqual(err.code, "driver_timeout")
        self.assertEqual(err.status, 504)
        self.assertTrue(err.retryable)
        self.assertIn("stages_ms", err.details)
        self.assertIn("axe_ms", err.details["stages_ms"])
        self.assertIn("budget_ms", err.details)
        self.assertIn("failed_stage", err.details)

    def test_sim_bridge_objc_narrows_has_remote_markers(self):
        src = (Path(__file__).resolve().parent.parent / "ios_sim_bridge" / "uita_sim_bridge.m").read_text(encoding="utf-8")
        self.assertIn('@"AXRemoteElement"', src)
        self.assertNotIn('@"HostView"', src)
        self.assertNotIn('@"_UISceneHosting"', src)


class TestIssue33StandaloneIosXctestModalActivation(unittest.TestCase):
    def test_click_element_forwards_modal_target_metadata_to_ios_xctest_driver(self):
        from automation import Automation
        from ios_xctest import IosXCTestDriver

        mobile = MagicMock()
        mobile.capabilities.return_value = set()
        mobile.app_ids = {"io.github.apdelrahman1911.nativecmpkit.sample"}
        drv = IosXCTestDriver("http://127.0.0.1:8199", mobile)
        drv.viewport = (420, 912)
        tap_calls = []

        def fake_tap(x, y, *, duration=0.0, count=1, bundle_id="", target=None):
            tap_calls.append((x, y, duration, count, bundle_id, target))
            return {
                "ok": True,
                "x": x,
                "y": y,
                "count": count,
                "injected_touch_sequences": 1,
                "dispatch_method": "xcui_modal_element_tap" if (target and target.get("in_modal")) else "xcui_springboard_coordinate_tap",
            }

        drv.client.tap = fake_tap
        drv.client.snapshot = MagicMock(return_value={
            "nodes": [
                {
                    "id": "0", "parent_id": None, "role": "application", "label": "NativeCmpKit",
                    "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                    "visible": True, "enabled": True,
                    "bounds": {"x": 0, "y": 0, "width": 420, "height": 912},
                },
                {
                    "id": "0.1", "parent_id": "0", "role": "alert", "label": "Alert Dialog",
                    "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                    "visible": True, "enabled": True, "properties": {"modal": True},
                    "bounds": {"x": 50, "y": 380, "width": 320, "height": 180},
                },
                {
                    "id": "0.1.0", "parent_id": "0.1", "role": "button", "label": "Cancel", "name": "Cancel",
                    "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                    "visible": True, "enabled": True, "properties": {"clickable": True},
                    "bounds": {"x": 214, "y": 495, "width": 140, "height": 48},
                },
                {
                    "id": "0.2", "parent_id": "0", "role": "button", "label": "Show Alert Dialog", "name": "Show Alert Dialog",
                    "owner_app": "io.github.apdelrahman1911.nativecmpkit.sample",
                    "visible": True, "enabled": True, "properties": {"clickable": True},
                    "bounds": {"x": 110, "y": 240, "width": 200, "height": 48},
                },
            ],
            "truncated": False,
        })

        session = MagicMock()
        session.target = "ios"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (420, 912)
        session.startup = {}
        auto = Automation(session, drv)

        st, rep = auto.execute({
            "request_id": "click-cancel-modal-1",
            "command": "element.click",
            "params": {"selector": {"label": "Cancel", "visible": True}},
        })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["injected_touch_sequences"], 1)
        self.assertEqual(rep["result"]["dispatch_method"], "xcui_modal_element_tap")
        self.assertEqual(len(tap_calls), 1)
        x, y, dur, cnt, bid, target = tap_calls[0]
        self.assertEqual((x, y, dur, cnt), (284, 519, 0.0, 1))
        self.assertEqual(bid, "io.github.apdelrahman1911.nativecmpkit.sample")
        self.assertTrue(target["in_modal"])
        self.assertEqual(target["label"], "Cancel")

        # Non-modal button click sends in_modal=False and uses SpringBoard coordinate dispatch (#41)
        st2, rep2 = auto.execute({
            "request_id": "click-normal-btn-2",
            "command": "element.click",
            "params": {"selector": {"label": "Show Alert Dialog", "visible": True}},
        })
        self.assertEqual(st2, 200)
        self.assertFalse(tap_calls[1][5]["in_modal"])
        self.assertEqual(rep2["result"]["dispatch_method"], "xcui_springboard_coordinate_tap")

    def test_xctest_runner_swift_implements_modal_element_activation_and_springboard_non_modal_taps(self):
        src = (
            Path(__file__).resolve().parent.parent
            / "ios_xctest" / "RunnerTests" / "UitaXCTestRunner.swift"
        ).read_text(encoding="utf-8")
        self.assertIn("findModalButton(", src)
        self.assertIn('"xcui_modal_element_tap"', src)
        self.assertIn('"xcui_springboard_coordinate_tap"', src)
        self.assertIn("explicitNonModal", src)
        self.assertIn('"injected_touch_sequences"', src)
        self.assertIn('"dispatch_method"', src)
        self.assertIn("modalMatch.button.tap()", src)


class TestIssue38IosAppStatusTimeoutAndFallback(unittest.TestCase):
    def test_simulator_metrics_retries_timeout_and_raises_typed_driver_timeout_with_stage(self):
        import subprocess
        from contract import CommandError
        from process_metrics import simulator_metrics

        # Attempt 1 times out, attempt 2 succeeds
        calls = []

        def flaky_simctl(*args, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise subprocess.TimeoutExpired(["xcrun", "simctl"], timeout)
            return b"4249\t0\tUIKitApplication:com.ukkera.pos.local[abcd]\n"

        with patch("process_metrics.mac_process", return_value={"pid": 4249, "state": "S", "cpu_ms": 12.0, "rss_bytes": 1024}):
            res = simulator_metrics(flaky_simctl, "com.ukkera.pos.local")
        self.assertTrue(res["running"])
        self.assertEqual(res["pid"], 4249)
        self.assertEqual(calls, [14, 12])

        # Persistent timeout must raise typed 504 CommandError with failed_stage
        def always_timeout(*args, timeout=None):
            raise subprocess.TimeoutExpired(["xcrun", "simctl"], timeout)

        with self.assertRaises(CommandError) as ctx:
            simulator_metrics(always_timeout, "com.ukkera.pos.local")
        self.assertEqual(ctx.exception.code, "driver_timeout")
        self.assertEqual(ctx.exception.status, 504)
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.details["failed_stage"], "simulator_launchctl_list")

    def test_app_status_probe_uses_pid_cache_fallback_when_launchctl_times_out(self):
        import subprocess

        mobile = MagicMock()
        mobile.device = "SIM-UDID"
        mobile.app_ids = {"com.ukkera.pos.local"}
        mobile.simctl.side_effect = subprocess.TimeoutExpired(["xcrun", "simctl"], 14)
        with tempfile.NamedTemporaryFile() as fake_axe:
            sim = AxeSimulator(fake_axe.name, mobile)
            sim.sim_bridge.enabled = False
            sim._pid_cache = (time.monotonic(), {4249: "com.ukkera.pos.local"})
            sim.observe = MagicMock(return_value=[{"pid": 4249, "role": "Application", "frame": {"x": 0, "y": 0, "width": 393, "height": 852}}])
            with patch("process_metrics.mac_process", return_value={"pid": 4249, "state": "S", "cpu_ms": 5.0, "rss_bytes": 2048}):
                status = sim._app_status("com.ukkera.pos.local")
        self.assertTrue(status["running"])
        self.assertTrue(status["foreground"])
        self.assertEqual(status["pid"], 4249)
        self.assertEqual(status["state"], "foreground")


class TestIssue39WorkflowReplaySelectorIndex(unittest.TestCase):
    def test_ui_act_honors_selector_index_and_checks_bounds(self):
        from explore import ExplorationError, UI

        calls = []

        class _FakeClient:
            def command(self, name, params):
                calls.append((name, params))
                if name == "element.find":
                    return {
                        "ok": True,
                        "result": {
                            "matched": 3,
                            "snapshot_id": "snap-idx-1",
                            "nodes": [
                                {"id": "n0", "role": "button", "label": "Set up provider"},
                                {"id": "n1", "role": "button", "label": "Set up provider"},
                                {"id": "n2", "role": "button", "label": "Set up provider"},
                            ],
                        },
                    }
                if name == "element.click":
                    return {"ok": True, "result": {"ok": True, "clicked": params["id"]}}
                raise AssertionError(name)

        ui = UI(_FakeClient())
        res = ui.act({"selector": {"label": "Set up provider", "index": 1}})
        self.assertEqual(res["clicked"], "n1")
        self.assertEqual(calls[0][1]["selector"], {"label": "Set up provider", "visible": True, "enabled": True})
        self.assertEqual(calls[1], ("element.click", {"id": "n1", "snapshot_id": "snap-idx-1"}))

        with self.assertRaises(ExplorationError):
            ui.act({"selector": {"label": "Set up provider", "index": 5}})

        with self.assertRaises(ExplorationError) as ctx:
            ui.act({"selector": {"label": "Set up provider"}})
        self.assertIn("resolved to 3 actionable elements", str(ctx.exception))


class TestIssue40IosMenuKeyboardWaitRetry(unittest.TestCase):
    def test_element_wait_retries_transient_retryable_driver_timeout_before_deadline(self):
        from automation import Automation
        from contract import CommandError

        class _TransientTimeoutDriver:
            def __init__(self):
                self.calls = 0

            def capabilities(self):
                return {"tree.snapshot", "element.wait"}

            def execute(self, command, params):
                self.calls += 1
                if self.calls == 1:
                    raise CommandError(
                        "driver_timeout",
                        "AXe describe-ui timed out during UIMenu animation.",
                        504,
                        details={"failed_stage": "axe_describe_ui"},
                        retryable=True,
                        retry_after_ms=50,
                    )
                return {
                    "nodes": [
                        {"id": "m1", "parent_id": None, "role": "button", "label": "Load sample workspace",
                         "text": "Load sample workspace", "visible": True, "enabled": True,
                         "bounds": {"x": 150, "y": 240, "width": 200, "height": 44}},
                    ],
                    "truncated": False,
                }

        drv = _TransientTimeoutDriver()
        session = MagicMock()
        session.target = "ios"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (402, 874)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "wait-uimenu-1",
                "command": "element.wait",
                "params": {
                    "selector": {"label": "Load sample workspace"},
                    "state": "present",
                    "timeout_ms": 5000,
                },
            })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["matched"], 1)
        self.assertEqual(drv.calls, 2)


class TestIssue42LinuxAtspiActionClick(unittest.TestCase):
    def test_linux_atspi_action_click_used_for_java_atk_wrapper_and_preserves_gtk_coordinates(self):
        from app_processes import DesktopApps
        from automation import Automation
        from desktop_driver import _linux_atspi_perform_action

        # Unit test _linux_atspi_perform_action directly with a mock pyatspi Accessible
        did = []

        class _FakeActionIface:
            nActions = 2

            def getName(self, idx):
                return ["focus", "click"][idx]

            def doAction(self, idx):
                did.append(idx)
                return True

        class _FakeAccessible:
            def queryAction(self):
                return _FakeActionIface()

        act_res = _linux_atspi_perform_action(_FakeAccessible(), "click")
        self.assertEqual(act_res, {"ok": True, "action": "click"})
        self.assertEqual(did, [1])

        # End-to-end Automation.click_element through DesktopApps(DesktopDriver)
        drv = object.__new__(DesktopDriver)
        drv.win = None
        drv.ax = None
        drv.jab = None
        drv.target = "linux"
        drv._win_worker = None
        drv._linux_worker = None
        drv.click = MagicMock(return_value=None)
        drv.execute = MagicMock(side_effect=lambda cmd, p: (
            drv._tree_payload if cmd == "tree.snapshot" else (drv.click(p) or {"ok": True})
        ))
        drv.capabilities = lambda: {"tree.snapshot", "pointer.click"}
        drv._linux_atspi_do_action = MagicMock(return_value={
            "ok": True, "method": "linux_atspi_action", "action": "click", "node_id": "atspi:0.1.0",
        })
        wrapper = DesktopApps(drv, "{}")

        session = MagicMock()
        session.target = "linux"
        session.driver = wrapper
        session.deadline = time.monotonic() + 300.0
        session.size = (1280, 800)
        session.startup = {}
        auto = Automation(session, wrapper)

        # Case 1: Java ATK Wrapper node (even with shifted/offscreen bounds!) uses AT-SPI Action.doAction("click")
        drv._tree_payload = {
            "nodes": [
                {"id": "atspi:0", "parent_id": None, "role": "frame", "name": "Kira", "visible": True, "enabled": True,
                 "bounds": {"x": 152, "y": 100, "width": 970, "height": 650},
                 "native": {"toolkit": "JAW"}},
                {"id": "atspi:0.1.0", "parent_id": "atspi:0", "role": "push button",
                 "name": "Model: Auto · no model. Change model",
                 "label": "Model: Auto · no model. Change model",
                 "visible": True, "enabled": True,
                 "bounds": {"x": 1400, "y": 219, "width": 165, "height": 24},
                 "actions": ["click"],
                 "native": {"toolkit": "JAW", "atspi_actions": ["click"]},
                 "properties": {"clickable": True}},
            ],
            "truncated": False,
        }
        st, rep = auto.execute({
            "request_id": "jaw-click-1",
            "command": "element.click",
            "params": {"selector": {"label_contains": "Change model"}},
        })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["method"], "linux_atspi_action")
        drv._linux_atspi_do_action.assert_called_once_with("atspi:0.1.0", "click")
        drv.click.assert_not_called()

        # Case 2: Standard GTK button inside window bounds continues using normal coordinate pointer.click
        drv._linux_atspi_do_action.reset_mock()
        drv._tree_payload = {
            "nodes": [
                {"id": "atspi:0", "parent_id": None, "role": "frame", "name": "GTK App", "visible": True, "enabled": True,
                 "bounds": {"x": 0, "y": 0, "width": 800, "height": 600},
                 "native": {"toolkit": "gtk"}},
                {"id": "atspi:0.0", "parent_id": "atspi:0", "role": "push button", "name": "Save", "label": "Save",
                 "visible": True, "enabled": True,
                 "bounds": {"x": 100, "y": 100, "width": 80, "height": 32},
                 "actions": ["click"],
                 "native": {"toolkit": "gtk", "atspi_actions": ["click"]},
                 "properties": {"clickable": True}},
            ],
            "truncated": False,
        }
        st2, rep2 = auto.execute({
            "request_id": "gtk-click-2",
            "command": "element.click",
            "params": {"selector": {"label": "Save"}},
        })
        self.assertEqual(st2, 200)
        drv._linux_atspi_do_action.assert_not_called()
        drv.click.assert_called_once()

        # Case 3: Explicit element.perform_action {action: "click", args: {method: "action"}} forces AT-SPI Action on GTK too
        drv._linux_atspi_do_action.return_value = {
            "ok": True, "method": "linux_atspi_action", "action": "click", "node_id": "atspi:0.0",
        }
        st3, rep3 = auto.execute({
            "request_id": "gtk-action-3",
            "command": "element.perform_action",
            "params": {"action": "click", "args": {"method": "action"}, "selector": {"label": "Save"}},
        })
        self.assertEqual(st3, 200)
        self.assertEqual(rep3["result"]["method"], "linux_atspi_action")
        drv._linux_atspi_do_action.assert_called_once_with("atspi:0.0", "click")


class TestIssue44IosSharePopoverOutsideTap(unittest.TestCase):
    def test_share_popover_outside_tap_avoids_activity_rows_and_uses_upper_backdrop(self):
        from automation import Automation

        clicks = []
        dismissed = {"flag": False}

        class _SharePopoverDriver:
            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "alert.present", "alert.dismiss"}

            def execute(self, command, params):
                if command == "pointer.click":
                    clicks.append((params["x"], params["y"]))
                    # Must NEVER land on Save to Files (y=220..280) or inside lower popover (y>=498)
                    assert params["y"] < 170, f"Outside tap landed too low at y={params['y']}"
                    assert params["y"] >= 68, f"Outside tap landed inside iOS Dynamic Island at y={params['y']}"
                    dismissed["flag"] = True
                    return {"ok": True}
                if command == "tree.snapshot":
                    if dismissed["flag"]:
                        return {
                            "nodes": [
                                {"id": "0", "parent_id": None, "role": "application", "label": "NativeCmpKit",
                                 "visible": True, "enabled": True, "window_id": "ios:win:0",
                                 "bounds": {"x": 0, "y": 0, "width": 402, "height": 874}},
                            ],
                            "windows": [{"id": "ios:win:0", "type": "application", "modal": False, "active": True}],
                            "truncated": False,
                        }
                    # Reproduce #44: inner popover reports y=498..865 while remote share activity "Save to Files" sits at y=225..275!
                    return {
                        "nodes": [
                            {"id": "0", "parent_id": None, "role": "application", "label": "NativeCmpKit",
                             "visible": True, "enabled": True, "occluded": True, "window_id": "ios:win:0",
                             "bounds": {"x": 0, "y": 0, "width": 402, "height": 874}},
                            {"id": "0.0.0.1", "parent_id": "0", "role": "popover", "label": "Reminders",
                             "visible": True, "enabled": True, "window_id": "ios:win:0",
                             "properties": {"modal": True},
                             "bounds": {"x": 9, "y": 498, "width": 384, "height": 367}},
                            {"id": "1", "parent_id": None, "role": "application", "label": "ShareUI",
                             "owner_app": "com.apple.UIKit.ShareUI", "visible": True, "enabled": True,
                             "window_id": "ios:win:1",
                             "bounds": {"x": 0, "y": 0, "width": 402, "height": 874}},
                            {"id": "1.0", "parent_id": "1", "role": "button", "label": "Save to Files",
                             "owner_app": "com.apple.UIKit.ShareUI", "visible": True, "enabled": True,
                             "window_id": "ios:win:1", "properties": {"clickable": True},
                             "bounds": {"x": 20, "y": 225, "width": 362, "height": 50}},
                        ],
                        "windows": [
                            {"id": "ios:win:0", "type": "application", "modal": False, "active": False},
                            {"id": "ios:win:1", "type": "sheet", "modal": True, "is_remote": True,
                             "owner_app": "com.apple.UIKit.ShareUI", "active": True,
                             "bounds": {"x": 0, "y": 0, "width": 402, "height": 874}},
                        ],
                        "truncated": False,
                    }
                return {}

        drv = _SharePopoverDriver()
        session = MagicMock()
        session.target = "ios"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (402, 874)
        session.startup = {}
        auto = Automation(session, drv)

        st, rep = auto.execute({"request_id": "alert-present-44", "command": "alert.present", "params": {}})
        self.assertEqual(st, 200)
        info = rep["result"]
        self.assertTrue(info["present"])
        self.assertTrue(info["dismissible_by_outside_tap"])
        # Union bounds must include Save to Files at y=225, so outside_tap_point must be safely in the upper backdrop!
        self.assertLessEqual(info["bounds"]["y"], 225)
        self.assertLess(info["outside_tap_point"]["y"], 170)
        self.assertGreaterEqual(info["outside_tap_point"]["y"], 68)

        with patch("automation.time.sleep", return_value=None):
            st2, rep2 = auto.execute({"request_id": "alert-dismiss-44", "command": "alert.dismiss", "params": {}})
        self.assertEqual(st2, 200)
        self.assertTrue(rep2["result"]["dismissed"])
        self.assertEqual(rep2["result"]["method"], "outside_tap")
        self.assertEqual(len(clicks), 1)
        self.assertLess(clicks[0][1], 170)

    def test_share_popover_prefers_close_button_from_remote_share_header_when_present(self):
        from automation import Automation

        clicks = []
        dismissed = {"flag": False}

        class _ShareWithCloseDriver:
            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "alert.present", "alert.dismiss"}

            def execute(self, command, params):
                if command == "pointer.click":
                    clicks.append((params["x"], params["y"]))
                    dismissed["flag"] = True
                    return {"ok": True}
                if command == "tree.snapshot":
                    if dismissed["flag"]:
                        return {"nodes": [], "windows": [], "truncated": False}
                    return {
                        "nodes": [
                            {"id": "0.1", "parent_id": None, "role": "popover", "label": "Share",
                             "visible": True, "enabled": True, "window_id": "ios:win:0",
                             "properties": {"modal": True},
                             "bounds": {"x": 9, "y": 498, "width": 384, "height": 367}},
                            {"id": "1.0", "parent_id": None, "role": "button", "label": "Close",
                             "owner_app": "com.apple.UIKit.ShareUI", "visible": True, "enabled": True,
                             "window_id": "ios:win:1", "properties": {"clickable": True},
                             "bounds": {"x": 344, "y": 180, "width": 40, "height": 40}},
                        ],
                        "windows": [
                            {"id": "ios:win:1", "type": "sheet", "modal": True, "is_remote": True,
                             "owner_app": "com.apple.UIKit.ShareUI", "active": True},
                        ],
                        "truncated": False,
                    }
                return {}

        drv = _ShareWithCloseDriver()
        session = MagicMock()
        session.target = "ios"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (402, 874)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({"request_id": "alert-dismiss-close-44", "command": "alert.dismiss", "params": {}})
        self.assertEqual(st, 200)
        self.assertTrue(rep["result"]["dismissed"])
        self.assertEqual(rep["result"]["button"], "Close")
        self.assertEqual(clicks, [(364, 200)])


class TestIssue29AndroidComposeDialogDismissWait(unittest.TestCase):
    def test_element_wait_forces_refresh_on_retry_iterations_after_dialog_dismisses(self):
        from automation import Automation

        class _StaleCacheUntilRefreshDriver:
            def __init__(self):
                self.force_flags = []

            def capabilities(self):
                return {"tree.snapshot", "element.wait"}

            def execute(self, command, params):
                if command == "tree.snapshot":
                    forced = bool(params.get("force_refresh", False))
                    self.force_flags.append(forced)
                    if not forced:
                        # Stale cached dialog snapshot before Compose dismissed the AlertDialog
                        return {
                            "nodes": [
                                {"id": "1", "parent_id": None, "role": "button", "label": "Delete",
                                 "text": "Delete", "visible": True, "enabled": True,
                                 "bounds": {"x": 200, "y": 400, "width": 120, "height": 48}},
                            ],
                            "truncated": False,
                        }
                    # Fresh post-dismiss main-window tree showing updated confirmation text!
                    return {
                        "nodes": [
                            {"id": "2", "parent_id": None, "role": "text", "label": "Dialog: confirmed",
                             "text": "Dialog: confirmed", "resource_id": "gallery.dialog.state",
                             "visible": True, "enabled": True,
                             "bounds": {"x": 40, "y": 300, "width": 300, "height": 40}},
                        ],
                        "truncated": False,
                    }
                raise AssertionError(command)

        drv = _StaleCacheUntilRefreshDriver()
        session = MagicMock()
        session.target = "android"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1080, 2400)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "wait-after-dialog-1",
                "command": "element.wait",
                "params": {
                    "selector": {"resource_id": "gallery.dialog.state", "text": "Dialog: confirmed"},
                    "state": "present",
                    "timeout_ms": 5000,
                },
            })
        self.assertEqual(st, 200)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["matched"], 1)
        self.assertEqual(drv.force_flags, [False, True])

    def test_daemon_java_only_caches_when_event_seq_unchanged_and_enforces_ttl(self):
        src = (Path(__file__).resolve().parent.parent / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        self.assertIn("CACHE_MAX_AGE_MS", src)
        self.assertIn("seqAfter == seqBefore", src)
        self.assertIn("cachedSeq = seqBefore;", src)


class TestIssue30MacOSHostNetworkPromptAndAlertText(unittest.TestCase):
    def test_alert_present_extracts_title_message_and_owner_from_macos_statictext_nodes(self):
        from automation import Automation

        class _MacPromptDriver:
            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "alert.present", "alert.deny"}

            def execute(self, command, params):
                if command == "tree.snapshot":
                    return {
                        "nodes": [
                            {
                                "id": "mac:412:0", "parent_id": None, "role": "window", "name": "alert",
                                "label": "alert", "text": "", "visible": True, "enabled": True,
                                "owner_app": "UserNotificationCenter", "window_id": "mac:412:0",
                                "bounds": {"x": 380, "y": 240, "width": 260, "height": 220},
                            },
                            {
                                "id": "mac:412:0.0", "parent_id": "mac:412:0", "role": "statictext",
                                "name": "Allow “Python” to find devices on local networks?",
                                "label": "Allow “Python” to find devices on local networks?",
                                "text": "", "visible": True, "enabled": True,
                                "owner_app": "UserNotificationCenter", "window_id": "mac:412:0",
                                "bounds": {"x": 400, "y": 270, "width": 220, "height": 40},
                            },
                            {
                                "id": "mac:412:0.1", "parent_id": "mac:412:0", "role": "statictext",
                                "name": "This will allow the app to discover, connect to, and collect data from devices on your networks.",
                                "label": "This will allow the app to discover, connect to, and collect data from devices on your networks.",
                                "text": "", "visible": True, "enabled": True,
                                "owner_app": "UserNotificationCenter", "window_id": "mac:412:0",
                                "bounds": {"x": 400, "y": 320, "width": 220, "height": 50},
                            },
                            {
                                "id": "mac:412:0.2", "parent_id": "mac:412:0", "role": "button",
                                "name": "Don’t Allow", "label": "Don’t Allow",
                                "text": "", "visible": True, "enabled": True,
                                "owner_app": "UserNotificationCenter", "window_id": "mac:412:0",
                                "bounds": {"x": 400, "y": 400, "width": 100, "height": 32},
                            },
                            {
                                "id": "mac:412:0.3", "parent_id": "mac:412:0", "role": "button",
                                "name": "Allow", "label": "Allow",
                                "text": "", "visible": True, "enabled": True,
                                "owner_app": "UserNotificationCenter", "window_id": "mac:412:0",
                                "bounds": {"x": 510, "y": 400, "width": 100, "height": 32},
                            },
                        ],
                        "truncated": False,
                    }
                return {}

        drv = _MacPromptDriver()
        session = MagicMock()
        session.target = "macos"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1024, 768)
        session.startup = {}
        auto = Automation(session, drv)

        st, rep = auto.execute({"request_id": "alert-1", "command": "alert.present", "params": {}})
        self.assertEqual(st, 200)
        res = rep["result"]
        self.assertTrue(res["present"])
        self.assertEqual(res["title"], "Allow “Python” to find devices on local networks?")
        self.assertIn("discover, connect to, and collect data", res["message"])
        self.assertEqual(res["owner_app"], "UserNotificationCenter")
        self.assertEqual(res["window_id"], "mac:412:0")

    def test_dismiss_macos_host_network_prompt_only_clicks_python_local_network_prompt(self):
        from desktop_driver import dismiss_macos_host_network_prompt

        clicked = []
        fake_ax = MagicMock()
        fake_ax.tree.return_value = {
            "nodes": [
                {"id": "0", "role": "window", "name": "alert", "visible": True, "enabled": True,
                 "bounds": {"x": 380, "y": 240, "width": 260, "height": 220}},
                {"id": "1", "role": "statictext", "name": "Allow “Python” to find devices on local networks?",
                 "visible": True, "enabled": True, "bounds": {"x": 400, "y": 270, "width": 220, "height": 40}},
                {"id": "2", "role": "button", "name": "Don’t Allow", "visible": True, "enabled": True,
                 "bounds": {"x": 400, "y": 400, "width": 100, "height": 32}},
            ],
        }
        self.assertTrue(dismiss_macos_host_network_prompt(ax=fake_ax, click_fn=lambda x, y: clicked.append((x, y))))
        self.assertEqual(clicked, [(450, 416)])

        # Must NOT dismiss an unrelated user app dialog!
        clicked.clear()
        fake_ax.tree.return_value = {
            "nodes": [
                {"id": "1", "role": "statictext", "name": "Delete project permanently?", "visible": True, "enabled": True},
                {"id": "2", "role": "button", "name": "Don’t Allow", "visible": True, "enabled": True,
                 "bounds": {"x": 400, "y": 400, "width": 100, "height": 32}},
            ],
        }
        self.assertFalse(dismiss_macos_host_network_prompt(ax=fake_ax, click_fn=lambda x, y: clicked.append((x, y))))
        self.assertEqual(clicked, [])

    def test_delayed_macos_prompt_dismissed_via_desktop_apps_wrapper_tree_and_screenshot(self):
        from app_processes import DesktopApps
        from desktop_driver import dismiss_macos_host_network_prompt

        prompt_nodes = [
            {"id": "mac:4539:0", "role": "window", "name": "alert", "visible": True, "enabled": True,
             "owner_app": "UserNotificationCenter", "bounds": {"x": 380, "y": 240, "width": 260, "height": 220}},
            {"id": "mac:4539:0.1", "role": "statictext", "name": "Allow “Python” to find devices on local networks?",
             "visible": True, "enabled": True, "owner_app": "UserNotificationCenter",
             "bounds": {"x": 400, "y": 270, "width": 220, "height": 40}},
            {"id": "mac:4539:0.3", "role": "button", "name": "Don’t Allow", "visible": True, "enabled": True,
             "owner_app": "UserNotificationCenter", "bounds": {"x": 400, "y": 400, "width": 100, "height": 32}},
        ]
        app_nodes = [
            {"id": "mac:5000:0", "role": "window", "name": "Kira", "visible": True, "enabled": True,
             "owner_app": "Kira", "bounds": {"x": 0, "y": 0, "width": 1024, "height": 768}},
            {"id": "mac:5000:0.1", "role": "button", "name": "New chat", "visible": True, "enabled": True,
             "owner_app": "Kira", "bounds": {"x": 20, "y": 100, "width": 160, "height": 40}},
        ]

        # DesktopDriver.tree() must auto-dismiss a delayed prompt and re-snapshot the underlying app!
        drv = object.__new__(DesktopDriver)
        drv.win = None
        drv.jab = None
        drv._win_worker = None
        drv._linux_worker = None
        drv.ax = MagicMock()
        drv.ax.tree.side_effect = [
            {"nodes": prompt_nodes, "truncated": False},
            {"nodes": app_nodes, "truncated": False},
            {"nodes": app_nodes, "truncated": False},
        ]
        clicks = []
        drv.click = lambda p: clicks.append((p["x"], p["y"]))

        with patch("desktop_driver.time.sleep", return_value=None):
            res = drv.tree({"limit": 200})
        self.assertEqual(clicks, [(450, 416)])
        self.assertEqual(res["nodes"][0]["owner_app"], "Kira")

        # Unwrapping DesktopApps(DesktopDriver) must reach drv.ax and drv.click (including fast_check=True)!
        wrapper = DesktopApps(drv, "{}")
        clicks.clear()
        drv.ax._frontmost_readings.return_value = {"pid": 4539, "name": "UserNotificationCenter"}
        drv.ax.tree.side_effect = [
            {"nodes": prompt_nodes, "truncated": False},
            {"nodes": app_nodes, "truncated": False},
        ]
        with patch("desktop_driver.time.sleep", return_value=None):
            self.assertTrue(dismiss_macos_host_network_prompt(driver=wrapper, fast_check=True))
        self.assertEqual(clicks, [(450, 416)])

        # Session.capture() on macos invokes fast_check dismissal before grabbing the PNG!
        sess = object.__new__(Session)
        sess.target = "macos"
        sess.backend = _DummyBackend()
        sess.automation = MagicMock(driver=wrapper)
        sess.size = (0, 0)
        clicks.clear()
        drv.ax.tree.side_effect = [
            {"nodes": prompt_nodes, "truncated": False},
            {"nodes": app_nodes, "truncated": False},
        ]
        with patch("desktop_driver.time.sleep", return_value=None):
            png = sess.capture()
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(clicks, [(450, 416)])


class TestIssue36AndroidDaemonDisconnectTeardown(unittest.TestCase):
    def test_daemon_java_guards_instrumentation_finish_against_dead_uiautomation_binder(self):
        src = (
            Path(__file__).resolve().parent.parent
            / "mobile_a11y" / "DaemonInstrumentation.java"
        ).read_text(encoding="utf-8")
        self.assertIn("automation.setOnAccessibilityEventListener(null);", src)
        self.assertIn("finish(0, new Bundle());", src)
        # Ensure finish(0, new Bundle()) is inside a try/catch block so DeadObjectException is never fatal
        idx = src.index("finish(0, new Bundle());")
        surrounding = src[max(0, idx - 120) : idx + 120]
        self.assertIn("try {", surrounding)
        self.assertIn("catch (Throwable", surrounding)


class TestIssue31WindowsJavaAccessBridge(unittest.TestCase):
    def test_walk_jab_tree_maps_compose_swing_roles_states_password_and_releases_objects(self):
        import ctypes
        from windows_jab import (
            AccessibleActions,
            AccessibleContextInfo,
            AccessibleTextInfo,
            is_jvm_window_class,
            perform_jab_action,
            walk_jab_tree,
        )

        self.assertTrue(is_jvm_window_class("SunAwtFrame"))
        self.assertTrue(is_jvm_window_class("SunAwtDialog"))
        self.assertFalse(is_jvm_window_class("Chrome_WidgetWin_1"))

        tree_defs = {
            100: dict(name="Kira", role="frame", states="enabled,visible,showing", bounds=(0, 0, 1200, 800), children=[101, 102, 103]),
            101: dict(name="Send Message", role="push button", states="enabled,visible,showing,focusable", bounds=(40, 100, 160, 44), actions=["click"]),
            102: dict(name="API Key", role="password text", states="enabled,visible,showing,editable", bounds=(40, 170, 300, 36), text="super-secret"),
            103: dict(name="Message Input", role="text", states="enabled,visible,showing,editable,focused", bounds=(40, 230, 300, 36), text="Hello Kira"),
        }
        released = []
        performed = []

        class _FakeJabDll:
            def isJavaWindow(self, hwnd):
                return 1 if hwnd == 0xCAFE else 0

            def getAccessibleContextFromHWND(self, hwnd, vm_ptr, ac_ptr):
                vm_ptr._obj.value = 7
                ac_ptr._obj.value = 100
                return 1

            def getAccessibleContextInfo(self, vm_id, ac, info_ptr):
                spec = tree_defs[ac]
                info = info_ptr._obj
                info.name = spec["name"]
                info.role = spec["role"]
                info.role_en_US = spec["role"]
                info.states = spec["states"]
                info.states_en_US = spec["states"]
                info.childrenCount = len(spec.get("children", ()))
                x, y, w, h = spec["bounds"]
                info.x, info.y, info.width, info.height = x, y, w, h
                info.accessibleAction = 1 if spec.get("actions") else 0
                info.accessibleText = 1 if spec.get("text") else 0
                return 1

            def getAccessibleChildFromContext(self, vm_id, ac, idx):
                return tree_defs[ac]["children"][idx]

            def getAccessibleTextInfo(self, vm_id, ac, tinfo_ptr, x, y):
                txt = tree_defs[ac].get("text", "")
                tinfo_ptr._obj.charCount = len(txt)
                return 1

            def getAccessibleTextRange(self, vm_id, ac, start, end, buf, buf_len):
                txt = tree_defs[ac].get("text", "")[start : end + 1]
                buf.value = txt
                return 1

            def getAccessibleActions(self, vm_id, ac, acts_ptr):
                acts = tree_defs[ac].get("actions", [])
                acts_ptr._obj.actionsCount = len(acts)
                for i, a in enumerate(acts):
                    acts_ptr._obj.actionInfo[i].name = a
                return 1

            def doAccessibleActions(self, vm_id, ac, todo_ptr, fail_ptr):
                performed.append((vm_id, ac, todo_ptr._obj.actions[0].name))
                fail_ptr._obj.value = -1
                return 1

            def releaseJavaObject(self, vm_id, ac):
                released.append((vm_id, ac))

        dll = _FakeJabDll()
        res = walk_jab_tree(dll, 0xCAFE, pid=4321, limit=50)
        self.assertIsNotNone(res)
        self.assertEqual(len(res["nodes"]), 4)
        self.assertFalse(res["truncated"])
        by_id = {n["id"]: n for n in res["nodes"]}
        btn = by_id["jab:4321:0.0"]
        pwd = by_id["jab:4321:0.1"]
        inp = by_id["jab:4321:0.2"]

        self.assertEqual(btn["role"], "button")
        self.assertEqual(btn["label"], "Send Message")
        self.assertEqual(btn["actions"], ["click"])
        self.assertTrue(btn["visible"])

        # Password fields MUST be redacted!
        self.assertTrue(pwd["properties"]["password"])
        self.assertEqual(pwd["name"], "")
        self.assertEqual(pwd["text"], "")
        self.assertEqual(pwd["label"], "")

        # Editable text field preserves text & focused state
        self.assertEqual(inp["role"], "textbox")
        self.assertEqual(inp["text"], "Hello Kira")
        self.assertTrue(inp["properties"]["focused"])
        self.assertTrue(inp["properties"]["editable"])

        # Every fetched Java AccessibleContext must be released!
        self.assertEqual(sorted(released), [(7, 100), (7, 101), (7, 102), (7, 103)])

        # doAccessibleActions invokes named action cleanly
        self.assertTrue(perform_jab_action(dll, 0xCAFE, [0], "click"))
        self.assertEqual(performed, [(7, 101, "click")])

    def test_desktop_driver_routes_sunawtframe_to_windows_jab_provider(self):
        drv = object.__new__(DesktopDriver)
        drv.win = MagicMock()
        drv.win.foreground_window_info.return_value = (0xBEEF, 9001, "SunAwtFrame")
        drv.ax = None
        drv._win_worker = None
        drv._linux_worker = None
        drv.jab = MagicMock()
        drv.jab.available = True
        drv.jab.snapshot_hwnd.return_value = {
            "nodes": [
                {"id": "jab:9001:0", "parent_id": None, "role": "window", "name": "Kira", "visible": True, "enabled": True},
                {"id": "jab:9001:0.0", "parent_id": "jab:9001:0", "role": "button", "name": "Settings", "visible": True, "enabled": True},
            ],
            "truncated": False,
        }
        out = drv.tree({"limit": 300})
        self.assertEqual(out["performance"]["engine"], "windows_jab")
        self.assertEqual(len(out["nodes"]), 2)
        drv.jab.snapshot_hwnd.assert_called_once_with(0xBEEF, pid=9001, limit=300)


class TestIssue47MacAccessibilityMemorySafety(unittest.TestCase):
    def test_element_seen_retains_objects_preventing_use_after_free_in_cfequal(self):
        import gc
        from contextlib import nullcontext
        from types import SimpleNamespace
        from desktop_driver import MacAccessibility

        freed_ptrs = set()
        live_ptrs = set()
        next_ptr = [0x1000]

        class _FakeAXEl:
            def __init__(self, token, attrs):
                self.token = token
                self.attrs = attrs
                self.ptr = next_ptr[0]
                next_ptr[0] += 0x10
                live_ptrs.add(self.ptr)

            def __del__(self):
                live_ptrs.discard(self.ptr)
                freed_ptrs.add(self.ptr)

        token_by_ptr = {}

        def _make(token, attrs):
            el = _FakeAXEl(token, attrs)
            token_by_ptr[el.ptr] = token
            return el

        class _FakeCF:
            def CFHash(self, ptr):
                assert ptr not in freed_ptrs and ptr in live_ptrs, f"Use-after-free in CFHash: {hex(ptr)}"
                # Force hash collisions across all elements so CFEqual is exercised on every node!
                return 42

            def CFEqual(self, a, b):
                assert a not in freed_ptrs and a in live_ptrs, f"Use-after-free in CFEqual arg0: {hex(a)}"
                assert b not in freed_ptrs and b in live_ptrs, f"Use-after-free in CFEqual arg1: {hex(b)}"
                return token_by_ptr.get(a) == token_by_ptr.get(b)

        ax = object.__new__(MacAccessibility)
        ax.cf = _FakeCF()
        ax.objc = SimpleNamespace(
            pyobjc_id=lambda item: item.ptr,
            autorelease_pool=lambda: nullcontext(),
        )
        ax.appkit = SimpleNamespace()
        ax.ax = SimpleNamespace()
        ax._frontmost_readings = lambda: {"pid": 777, "name": "Kira"}

        # Freshly allocate AXUIElement wrappers on every attribute read, simulating PyObjC AXChildren
        # and AXVisibleChildren returning distinct wrappers for identical underlying AX elements.
        def _fake_value(element, attr):
            if attr == "AXFocusedWindow":
                return _make("win", {"AXRole": "AXWindow", "AXTitle": "Kira"})
            if attr == "AXChildren":
                if element.token == "win":
                    gc.collect()
                    return [_make(f"btn-{i}", {"AXRole": "AXButton", "AXTitle": f"Btn {i}"}) for i in range(6)]
                return []
            if attr == "AXVisibleChildren":
                if element.token == "win":
                    gc.collect()
                    return [_make(f"btn-{i}", {"AXRole": "AXButton", "AXTitle": f"Btn {i}"}) for i in range(6)]
                return []
            if attr in ("AXContents", "AXSheets", "AXWindows"):
                return []
            return element.attrs.get(attr)

        ax.app = lambda pid: _make("app", {"AXRole": "AXApplication", "AXTitle": "Kira"})
        ax.value = _fake_value
        ax.bounds = lambda el: {"x": 0, "y": 0, "width": 800, "height": 600}

        res = ax.tree(limit=50)
        # 1 window + 6 deduplicated buttons (AXVisibleChildren duplicates must be skipped without UAF!)
        self.assertEqual(len(res["nodes"]), 7)
        self.assertEqual([n["name"] for n in res["nodes"][1:]], [f"Btn {i}" for i in range(6)])
        # After tree() exits, seen.clear() must release all retained wrappers!
        gc.collect()
        self.assertEqual(len(live_ptrs), 0)

    def test_bounds_rejects_wrong_cftype_before_axvaluegetvalue(self):
        from types import SimpleNamespace
        from desktop_driver import MacAccessibility

        ax_get_called = []
        ax = object.__new__(MacAccessibility)
        ax._ax_value_type_id = 99
        ax.objc = SimpleNamespace(pyobjc_id=lambda obj: 0x2000 if obj == "bad_cf" else 0)
        ax.cf = SimpleNamespace(CFGetTypeID=lambda ptr: 7)  # Not 99 (not AXValueRef!)
        ax.native = SimpleNamespace(AXValueGetValue=lambda *a: ax_get_called.append(a) or True)
        ax.value = lambda el, attr: "bad_cf"

        self.assertIsNone(ax.bounds(object()))
        self.assertEqual(ax_get_called, [])

    def test_dismiss_macos_host_network_prompt_skips_ax_crawl_when_quartz_finds_no_prompt_window(self):
        from desktop_driver import dismiss_macos_host_network_prompt

        with patch("desktop_driver._probe_macos_usernotificationcenter_pid", return_value=(None, True)), \
             patch("desktop_driver.MacAccessibility") as mock_mac_ax:
            self.assertFalse(dismiss_macos_host_network_prompt())
            mock_mac_ax.assert_not_called()


class TestIssue46MacOSWebKitScrollAndClickSafety(unittest.TestCase):
    def test_macos_tree_clips_webkit_descendants_to_enclosing_window_and_scrollarea(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from desktop_driver import MacAccessibility

        class _El:
            def __init__(self, role, name="", bounds=None, children=()):
                self.attrs = {"AXRole": role, "AXTitle": name, "AXEnabled": True, "AXHidden": False}
                self._bounds = bounds
                self._children = list(children)

        # Exact Mobile Release Kit 1024x768 layout: Dock sits at y=706..768 below window bottom y=705.
        btn_visible = _El("AXButton", "GitHub", bounds={"x": 9, "y": 650, "width": 159, "height": 42})
        btn_dock = _El("AXButton", "Build files", bounds={"x": 9, "y": 742, "width": 159, "height": 42})
        btn_peek = _El("AXButton", "Peeking Action", bounds={"x": 243, "y": 695, "width": 172, "height": 40})
        btn_far = _El("AXButton", "Check local Git access", bounds={"x": 243, "y": 2759, "width": 172, "height": 40})
        web = _El("AXWebArea", "GitHub · Mobile Release Kit",
                  bounds={"x": 0, "y": 63, "width": 1007, "height": 5597},
                  children=[btn_visible, btn_dock, btn_peek, btn_far])
        scroll = _El("AXScrollArea", "", bounds={"x": 0, "y": 63, "width": 1024, "height": 642}, children=[web])
        win = _El("AXWindow", "Mobile Release Kit", bounds={"x": 0, "y": 31, "width": 1024, "height": 674}, children=[scroll])
        app = _El("AXApplication", "Mobile Release Kit")

        ax = object.__new__(MacAccessibility)
        ax.objc = SimpleNamespace(autorelease_pool=lambda: nullcontext())
        ax.cf = None
        ax.appkit = SimpleNamespace()
        ax.ax = SimpleNamespace()
        ax._frontmost_readings = lambda: {"pid": 9945, "name": "Mobile Release Kit"}
        ax.app = lambda pid: app
        ax.value = lambda el, attr: (
            win if (el is app and attr == "AXFocusedWindow")
            else (el._children if attr == "AXChildren" else ([] if attr in ("AXVisibleChildren", "AXContents", "AXSheets", "AXWindows") else el.attrs.get(attr)))
        )
        ax.bounds = lambda el: dict(el._bounds) if el._bounds else None

        res = ax.tree(limit=100)
        by_name = {n["name"]: n for n in res["nodes"] if n["name"]}

        # Fully inside scrollarea y=63..705 -> visible, exact bounds
        self.assertTrue(by_name["GitHub"]["visible"])
        self.assertEqual(by_name["GitHub"]["bounds"], {"x": 9, "y": 650, "width": 159, "height": 42})

        # Below window bottom y=705 over Dock -> offscreen, visible=False, bounds=None, raw_bounds kept
        self.assertFalse(by_name["Build files"]["visible"])
        self.assertTrue(by_name["Build files"].get("offscreen"))
        self.assertIsNone(by_name["Build files"]["bounds"])
        self.assertEqual(by_name["Build files"]["raw_bounds"], {"x": 9, "y": 742, "width": 159, "height": 42})

        # Far below scrollarea (y=2759) -> offscreen, visible=False, raw_bounds kept for scroll direction
        self.assertFalse(by_name["Check local Git access"]["visible"])
        self.assertTrue(by_name["Check local Git access"].get("offscreen"))
        self.assertIsNone(by_name["Check local Git access"]["bounds"])
        self.assertEqual(by_name["Check local Git access"]["raw_bounds"], {"x": 243, "y": 2759, "width": 172, "height": 40})

        # Partially peeking at window bottom (y=695..735) -> clipped strictly to y=695..705, NEVER into Dock!
        self.assertTrue(by_name["Peeking Action"]["visible"])
        self.assertEqual(by_name["Peeking Action"]["bounds"], {"x": 243, "y": 695, "width": 172, "height": 10})
        self.assertEqual(by_name["Peeking Action"]["raw_bounds"], {"x": 243, "y": 695, "width": 172, "height": 40})

    def test_click_offscreen_element_by_id_snapshot_id_returns_422_not_409_stale_snapshot(self):
        from automation import Automation

        class _DesktopLikeDriver:
            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "pointer.scroll"}

            def try_semantic_click(self, node, snapshot=None, *, force=False):
                # Mirrors DesktopDriver on macOS: method exists on class but returns None for non-Linux.
                return None

            def execute(self, command, params):
                if command == "tree.snapshot":
                    return {
                        "nodes": [
                            {"id": "mac:9945:0", "parent_id": None, "role": "window", "name": "Mobile Release Kit",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9945:0",
                             "visible": True, "enabled": True, "bounds": {"x": 0, "y": 31, "width": 1024, "height": 674}},
                            {"id": "mac:9945:0.0", "parent_id": "mac:9945:0", "role": "scrollarea", "name": "",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9945:0",
                             "visible": True, "enabled": True, "bounds": {"x": 0, "y": 63, "width": 1024, "height": 642}},
                            {"id": "mac:9945:0.0.0", "parent_id": "mac:9945:0.0", "role": "button",
                             "name": "Check local Git access", "label": "Check local Git access",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9945:0",
                             "visible": True, "enabled": True, "bounds": {"x": 243, "y": 2759, "width": 172, "height": 40}},
                        ],
                        "truncated": False,
                    }
                raise AssertionError(f"unexpected command {command}")

        drv = _DesktopLikeDriver()
        session = MagicMock()
        session.target = "macos"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1024, 768)
        session.startup = {}
        auto = Automation(session, drv)

        st, find_rep = auto.execute({
            "request_id": "find-1",
            "command": "element.find",
            "params": {"selector": {"label": "Check local Git access", "role": "button", "enabled": True}},
        })
        self.assertEqual(st, 200)
        snap_id = find_rep["result"]["snapshot_id"]
        node_id = find_rep["result"]["nodes"][0]["id"]

        st2, click_rep = auto.execute({
            "request_id": "click-1",
            "command": "element.click",
            "params": {"id": node_id, "snapshot_id": snap_id},
        })
        # Must report 422 element_not_actionable (offscreen), NEVER 409 stale_snapshot!
        self.assertEqual(st2, 422)
        self.assertEqual(click_rep["error"]["code"], "element_not_actionable")
        self.assertEqual(click_rep["error"]["details"]["reason"], "offscreen")

    def test_scroll_into_view_does_not_stop_below_window_bottom_and_click_never_hits_dock(self):
        from automation import Automation

        class _DockHazardWebKitDriver:
            def __init__(self):
                self.scrolls = 0
                self.clicks = []
                # Scroll 0..4: far offscreen; Scroll 5: y=710 (inside 1024x768 screen, BELOW window bottom 705 over FaceTime Dock!);
                # Scroll 6: y=320 (cleanly inside scrollarea y=63..705).
                self.y_by_scroll = [2759, 2349, 1939, 1529, 1119, 710, 320]
                self.tree_reads_after_scroll6 = 0

            def capabilities(self):
                return {"tree.snapshot", "pointer.click", "pointer.scroll"}

            def try_semantic_click(self, node, snapshot=None, *, force=False):
                return None

            def execute(self, command, params):
                if command == "pointer.scroll":
                    self.scrolls = min(len(self.y_by_scroll) - 1, self.scrolls + 1)
                    return {"scrolled": True}
                if command == "pointer.click":
                    self.clicks.append((params["x"], params["y"]))
                    return {"clicked": True}
                if command == "tree.snapshot":
                    y = self.y_by_scroll[self.scrolls]
                    return {
                        "nodes": [
                            {"id": "mac:9478:0", "parent_id": None, "role": "window", "name": "Mobile Release Kit",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9478:0",
                             "visible": True, "enabled": True, "bounds": {"x": 0, "y": 31, "width": 1024, "height": 674}},
                            {"id": "mac:9478:0.0", "parent_id": "mac:9478:0", "role": "scrollarea", "name": "",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9478:0",
                             "visible": True, "enabled": True, "bounds": {"x": 0, "y": 63, "width": 1024, "height": 642}},
                            {"id": "mac:9478:0.0.0", "parent_id": "mac:9478:0.0", "role": "webarea",
                             "name": "GitHub · Mobile Release Kit", "owner_app": "Mobile Release Kit",
                             "window_id": "mac:9478:0", "visible": True, "enabled": True,
                             "bounds": {"x": 0, "y": 63, "width": 1007, "height": 5597}},
                            {"id": "mac:9478:0.0.0.2", "parent_id": "mac:9478:0.0.0", "role": "button",
                             "name": "Check local Git access", "label": "Check local Git access",
                             "owner_app": "Mobile Release Kit", "window_id": "mac:9478:0",
                             "visible": True, "enabled": True,
                             "bounds": {"x": 243, "y": y, "width": 172, "height": 40}},
                        ],
                        "truncated": False,
                    }
                raise AssertionError(f"unexpected command {command}")

        drv = _DockHazardWebKitDriver()
        session = MagicMock()
        session.target = "macos"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1024, 768)
        session.startup = {}
        auto = Automation(session, drv)

        with patch("automation.time.sleep", return_value=None):
            st, scroll_rep = auto.execute({
                "request_id": "scroll-1",
                "command": "element.scroll_into_view",
                "params": {
                    "selector": {"label": "Check local Git access", "role": "button", "enabled": True},
                    "max_scrolls": 10,
                },
            })
        self.assertEqual(st, 200)
        # Must NOT stop at scroll 5 (y=710 over FaceTime Dock); must continue to scroll 6 (y=320 inside window)!
        self.assertEqual(scroll_rep["result"]["scrolls"], 6)
        snap_id = scroll_rep["result"]["snapshot_id"]
        node_id = scroll_rep["result"]["node"]["id"]

        st2, click_rep = auto.execute({
            "request_id": "click-after-scroll",
            "command": "element.click",
            "params": {"id": node_id, "snapshot_id": snap_id},
        })
        self.assertEqual(st2, 200)
        self.assertTrue(click_rep["ok"])
        self.assertEqual(len(drv.clicks), 1)
        cx, cy = drv.clicks[0]
        self.assertEqual(cx, 329)
        self.assertGreaterEqual(cy, 63)
        self.assertLessEqual(cy, 705)

    def test_click_by_id_reports_foreground_changed_when_another_app_steals_focus(self):
        from automation import Automation

        class _FocusLostDriver:
            def __init__(self):
                self.reads = 0

            def capabilities(self):
                return {"tree.snapshot", "pointer.click"}

            def execute(self, command, params):
                if command == "tree.snapshot":
                    self.reads += 1
                    if self.reads == 1:
                        return {
                            "nodes": [
                                {"id": "mac:9945:0", "parent_id": None, "role": "window", "name": "Mobile Release Kit",
                                 "owner_app": "Mobile Release Kit", "window_id": "mac:9945:0",
                                 "visible": True, "enabled": True, "bounds": {"x": 0, "y": 31, "width": 1024, "height": 674}},
                                {"id": "mac:9945:0.1", "parent_id": "mac:9945:0", "role": "button",
                                 "name": "Check local Git access", "label": "Check local Git access",
                                 "owner_app": "Mobile Release Kit", "window_id": "mac:9945:0",
                                 "visible": True, "enabled": True, "bounds": {"x": 243, "y": 320, "width": 172, "height": 40}},
                            ],
                            "truncated": False,
                        }
                    # Another app stole foreground before click!
                    return {
                        "nodes": [
                            {"id": "mac:12339:0", "parent_id": None, "role": "window", "name": "",
                             "owner_app": "FaceTime", "window_id": "mac:12339:0",
                             "visible": True, "enabled": True, "bounds": {"x": 192, "y": 59, "width": 640, "height": 647}},
                        ],
                        "truncated": False,
                    }
                raise AssertionError(f"unexpected command {command}")

        drv = _FocusLostDriver()
        session = MagicMock()
        session.target = "macos"
        session.driver = drv
        session.deadline = time.monotonic() + 300.0
        session.size = (1024, 768)
        session.startup = {}
        auto = Automation(session, drv)

        st, find_rep = auto.execute({
            "request_id": "find-fg",
            "command": "element.find",
            "params": {"selector": {"label": "Check local Git access", "role": "button", "enabled": True}},
        })
        self.assertEqual(st, 200)
        st2, click_rep = auto.execute({
            "request_id": "click-fg",
            "command": "element.click",
            "params": {"id": find_rep["result"]["nodes"][0]["id"], "snapshot_id": find_rep["result"]["snapshot_id"]},
        })
        self.assertEqual(st2, 409)
        self.assertEqual(click_rep["error"]["code"], "stale_snapshot")
        self.assertEqual(click_rep["error"]["details"]["reason"], "foreground_changed")
        self.assertEqual(click_rep["error"]["details"]["expected_owner_app"], "Mobile Release Kit")
        self.assertEqual(click_rep["error"]["details"]["observed_owner_app"], "FaceTime")


if __name__ == "__main__":
    unittest.main()
