"""Regression tests for post-closure audit issues #186 and #187."""

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import agent
import dashboard
import live
import mcp_server
import session
import session_group
import transports
import ui
from ui_sdk import LiveUI, SessionGroup


ROOT = Path(__file__).resolve().parents[1]


class _DummyBackend:
    live_unsupported = None
    size = (100, 100)

    def capture(self):
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

    def screenshot_size(self):
        return self.size

    def capabilities(self):
        return ["tree.snapshot", "takeover.start", "takeover.release", "takeover.status"]


def _start_session_server():
    token = secrets.token_hex(32)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    backend = _DummyBackend()
    srv = session.Session(
        digest,
        backend,
        "linux",
        backend,
        live={"max_viewers": 2, "cpu_percent": 50},
    )
    srv.size = backend.size
    srv.deadline = time.monotonic() + 120
    srv.expected_host = f"127.0.0.1:{srv.server_port}"
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return srv, thread, token


def _stop_server(srv, thread):
    srv.live.close()
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


class TestIssue186TakeoverContentLengthCap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env_patch = mock.patch.dict(os.environ, {"UITA_STATE_DIR": self.tmp.name})
        self.env_patch.start()
        self.srv, self.thread, self.token = _start_session_server()
        self.port = self.srv.server_port
        self.headers = {
            "Host": f"127.0.0.1:{self.port}",
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    def tearDown(self):
        _stop_server(self.srv, self.thread)
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_takeover_start_and_release_reject_oversized_content_length_without_reading(self):
        for path in ("/v1/takeover/start", "/v1/takeover/release"):
            with self.subTest(path=path):
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                    req = (
                        f"POST {path} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{self.port}\r\n"
                        f"Authorization: Bearer {self.token}\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Content-Length: 99999999999\r\n"
                        f"\r\n"
                    ).encode("ascii")
                    sock.sendall(req)
                    raw = b""
                    while b"\r\n\r\n" not in raw:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        raw += chunk
                    head, _, body = raw.partition(b"\r\n\r\n")
                    head_text = head.decode("iso-8859-1")
                    self.assertIn("413", head_text)
                    self.assertIn("Connection: close", head_text)
                    # Drain rest until EOF to confirm server closed connection
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        body += chunk
                    payload = json.loads(body.decode("utf-8"))
                    self.assertEqual(payload["error"]["code"], "request_too_large")

    def test_takeover_small_body_and_empty_body_succeed_with_keep_alive(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/v1/takeover/start", body=b'{"reason":"audit"}', headers=self.headers)
            r1 = conn.getresponse()
            b1 = json.loads(r1.read().decode("utf-8"))
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader("Connection"), "keep-alive")
            self.assertIn("hold_id", b1)

            conn.request("POST", "/v1/takeover/release", body=b"", headers=self.headers)
            r2 = conn.getresponse()
            b2 = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 200)
            self.assertTrue(b2.get("released"))
        finally:
            conn.close()

    def test_unauthorized_post_with_small_body_closes_cleanly(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            bad_headers = {
                "Host": f"127.0.0.1:{self.port}",
                "Authorization": "Bearer " + ("0" * 64),
                "Content-Type": "application/json",
            }
            conn.request("POST", "/v2/live/input", body=b'{"hold_id":"x","action":"click","x":1,"y":1}', headers=bad_headers)
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 401)
            self.assertEqual(resp.getheader("Connection"), "close")
            self.assertIn("error", body)
        finally:
            conn.close()

    def test_get_with_nonzero_content_length_closes_connection(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            req = (
                f"GET /v1/health HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Length: 20\r\n"
                f"\r\n"
                f"01234567890123456789"
            ).encode("ascii")
            sock.sendall(req)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            head, _, _ = b"".join(chunks).decode("iso-8859-1").partition("\r\n\r\n")
            self.assertIn("HTTP/1.1 200", head)
            self.assertIn("Connection: close", head)


class _FakeGroupForDashboard:
    def sessions(self):
        return []

    def device(self, _name):
        raise LookupError("missing")


class TestIssue186DashboardKeepAliveFraming(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.srv = dashboard.create_server(_FakeGroupForDashboard(), Path(self.tmp.name), port=0)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.srv.server_port
        self.token = self.srv.dashboard.token
        self.host = f"127.0.0.1:{self.port}"
        self.origin = f"http://{self.host}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.dashboard.executor.shutdown(wait=False, cancel_futures=True)
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def _raw_post(self, request_bytes):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(request_bytes)
            chunks = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks).decode("iso-8859-1")

    def test_pre_body_post_rejections_send_connection_close(self):
        cases = [
            # Wrong Host -> 403 origin_rejected
            (
                "POST /api/run HTTP/1.1\r\n"
                "Host: evil.example\r\n"
                "Content-Length: 10\r\n\r\n{\"a\":1234}",
                "403",
            ),
            # Query string -> 400 invalid_route
            (
                f"POST /api/run?x=1 HTTP/1.1\r\n"
                f"Host: {self.host}\r\nOrigin: {self.origin}\r\n"
                f"Authorization: Bearer {self.token}\r\nContent-Length: 2\r\n\r\n{{}}",
                "400",
            ),
            # Missing / invalid auth -> 401 unauthorized
            (
                f"POST /api/run HTTP/1.1\r\n"
                f"Host: {self.host}\r\nOrigin: {self.origin}\r\n"
                f"Authorization: Bearer {'0' * 64}\r\nContent-Length: 2\r\n\r\n{{}}",
                "401",
            ),
            # Missing Origin on mutation -> 403 origin_required
            (
                f"POST /api/run HTTP/1.1\r\n"
                f"Host: {self.host}\r\n"
                f"Authorization: Bearer {self.token}\r\nContent-Length: 2\r\n\r\n{{}}",
                "403",
            ),
            # Oversized Content-Length (unread body) -> 400 invalid_request
            (
                f"POST /api/run HTTP/1.1\r\n"
                f"Host: {self.host}\r\nOrigin: {self.origin}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Type: application/json\r\n"
                f"Content-Length: {dashboard.MAX_INPUT + 100}\r\n\r\n",
                "400",
            ),
            # Wrong Content-Type (unread body) -> 400 invalid_request
            (
                f"POST /api/run HTTP/1.1\r\n"
                f"Host: {self.host}\r\nOrigin: {self.origin}\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Type: text/plain\r\nContent-Length: 5\r\n\r\nhello",
                "400",
            ),
        ]
        for raw_req, expected_status in cases:
            with self.subTest(expected_status=expected_status):
                resp = self._raw_post(raw_req.encode("ascii"))
                head, _, _ = resp.partition("\r\n\r\n")
                self.assertIn(f"HTTP/1.1 {expected_status}", head)
                self.assertIn("Connection: close", head)

    def test_fully_read_post_error_keeps_connection_alive(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            headers = {
                "Host": self.host,
                "Origin": self.origin,
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            }
            conn.request("POST", "/api/unknown", body=b"{}", headers=headers)
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 404)
            self.assertEqual(r1.getheader("Connection"), "keep-alive")

            conn.request("GET", "/api/devices", headers={"Host": self.host, "Authorization": f"Bearer {self.token}"})
            r2 = conn.getresponse()
            data = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 200)
            self.assertEqual(data, {"sessions": []})
        finally:
            conn.close()

    def test_get_with_body_and_rejected_get_send_connection_close(self):
        # GET with non-zero Content-Length closes so unread body cannot smuggle next request
        req_get_body = (
            f"GET /api/devices HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            f"Authorization: Bearer {self.token}\r\n"
            f"Content-Length: 10\r\n\r\n0123456789"
        ).encode("ascii")
        resp = self._raw_post(req_get_body)
        head, _, _ = resp.partition("\r\n\r\n")
        self.assertIn("HTTP/1.1 200", head)
        self.assertIn("Connection: close", head)

        # Rejected GET (401/403/400) also closes the connection
        for raw_req, expected_status in (
            (f"GET /api/devices HTTP/1.1\r\nHost: evil.example\r\n\r\n", "403"),
            (f"GET /api/devices?x=1 HTTP/1.1\r\nHost: {self.host}\r\nAuthorization: Bearer {self.token}\r\n\r\n", "400"),
            (f"GET /api/devices HTTP/1.1\r\nHost: {self.host}\r\nAuthorization: Bearer {'0' * 64}\r\n\r\n", "401"),
        ):
            with self.subTest(expected_status=expected_status):
                out = self._raw_post(raw_req.encode("ascii"))
                h, _, _ = out.partition("\r\n\r\n")
                self.assertIn(f"HTTP/1.1 {expected_status}", h)
                self.assertIn("Connection: close", h)


class TestIssue186DirectOpenerAndTimeouts(unittest.TestCase):
    def test_direct_opener_does_not_replay_timeout_error_on_reused_socket(self):
        for body in (None, b'{"command":"pointer.click"}'):
            with self.subTest(method="POST" if body is not None else "GET"):
                pool = mock.MagicMock()
                stale_conn = mock.MagicMock()
                stale_conn.getresponse.side_effect = TimeoutError("timed out")
                pool.acquire.return_value = (stale_conn, True)
                opener = agent._DirectOpener(pool)
                with self.assertRaises(TimeoutError):
                    opener.request_direct("/v2/action", body=body, timeout=5)
                pool._new_connection.assert_not_called()
                pool._close_quietly.assert_called_once_with(stale_conn)

    def test_direct_opener_still_recovers_stale_socket_broken_pipe_before_send(self):
        pool = mock.MagicMock()
        stale_conn = mock.MagicMock()
        stale_conn.request.side_effect = BrokenPipeError("broken pipe")
        fresh_conn = mock.MagicMock()
        fresh_resp = mock.MagicMock(status=200, reason="OK", headers={})
        fresh_conn.getresponse.return_value = fresh_resp
        pool.acquire.return_value = (stale_conn, True)
        pool._new_connection.return_value = fresh_conn
        opener = agent._DirectOpener(pool)
        resp = opener.request_direct("/v1/health", body=None, timeout=5)
        self.assertIs(resp._resp, fresh_resp)
        pool._new_connection.assert_called_once_with(5)

    def test_command_timeout_scales_wait_ms_wait_idle_ms_and_drain_timeout_ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp, "token")
            tok.write_text("a" * 64, encoding="ascii")
            client = agent.Client({"transport": "local", "url": "http://127.0.0.1:8787"}, tok, timeout=10)
            try:
                self.assertEqual(client.command_timeout("device.reserve", {"wait_ms": 60000}), 60.0 + agent.DECLARED_WAIT_MARGIN_S)
                self.assertEqual(client.command_timeout("tree.snapshot", {"wait_idle_ms": 20000}), 20.0 + agent.DECLARED_WAIT_MARGIN_S)
                self.assertEqual(client.command_timeout("takeover.start", {"drain_timeout_ms": 45000}), 45.0 + agent.DECLARED_WAIT_MARGIN_S)
                # Booleans and non-finite floats must not corrupt timeout
                self.assertEqual(client.command_timeout("tree.snapshot", {"wait_idle_ms": True}), 10)
                self.assertEqual(client.command_timeout("tree.snapshot", {"timeout_s": float("inf")}), 10)
                self.assertEqual(client.command_timeout("tree.snapshot", {"timeout_s": float("nan")}), 10)
            finally:
                client.close()

    def test_takeover_start_scales_http_timeout_for_drain_timeout_ms(self):
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp, "token")
            tok.write_text("a" * 64, encoding="ascii")
            client = agent.Client({"transport": "local", "url": "http://127.0.0.1:8787"}, tok, timeout=10)
            try:
                with mock.patch.object(client, "fetch", return_value=b'{"ok":true}') as fetch:
                    client.takeover_start(reason="ops", ttl_ms=60000, drain_timeout_ms=45000)
                _, kwargs = fetch.call_args
                self.assertEqual(kwargs["timeout"], 45.0 + agent.DECLARED_WAIT_MARGIN_S)
                with self.assertRaises(TypeError):
                    client.takeover_start(drain_timeout_ms=True)
                with self.assertRaises(TypeError):
                    client.takeover_start(ttl_ms=False)
            finally:
                client.close()


class TestIssue186SessionAndGroupHygiene(unittest.TestCase):
    def test_prepare_transport_handles_empty_origin_port_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {
                "UI_TEST_TRANSPORT": "private",
                "UI_TEST_PRIVATE_ADDRESS": "10.0.0.2",
                "UI_TEST_ORIGIN_PORT": "",
            }, clear=False):
                t = transports.prepare_transport(Path(tmp))
                self.assertEqual(t.bind, ("10.0.0.2", 8787))

    def test_session_guards_missing_github_step_summary_and_empty_max_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            control = Path(tmp, "ctrl")
            control.mkdir()
            token_digest = "b" * 64

            class _StopImmediatelyLease:
                DEFAULT_STARTUP_GRACE = 360

                def __init__(self, ctrl_dir, **_kw):
                    self._ctrl = ctrl_dir

                def active(self):
                    (self._ctrl / "stop").touch()
                    return True

            fake_backend = _DummyBackend()
            host_target = {"Linux": "linux", "Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")
            env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
            env.update({
                "RUNNER_TEMP": tmp,
                "UI_TEST_TARGET": host_target,
                "UI_TEST_TOKEN_SHA256": token_digest,
                "UI_TEST_DURATION": "5",
                "UI_TEST_STARTUP_TIMEOUT": "30",
                "UI_TEST_MAX_DURATION": "",
                "UI_TEST_TRANSPORT": "local",
                "UI_TEST_LIVE_VIEW": "0",
                "UI_TEST_LAUNCH": "",
                "UI_TEST_READY": "",
            })
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(session, "prepare_transport", return_value=transports.ListenerTransport()), \
                    mock.patch.object(session, "setup_desktop", return_value=None), \
                    mock.patch.object(session, "launch_app", return_value={}), \
                    mock.patch.object(session, "Desktop", return_value=fake_backend), \
                    mock.patch.object(session, "load_driver", return_value=fake_backend), \
                    mock.patch.object(session, "_initial_capture", return_value=None), \
                    mock.patch.object(session, "HoldLease", _StopImmediatelyLease), \
                    mock.patch("sys.stdout", new_callable=io.StringIO):
                session.main(control)
            conn_data = json.loads((control / "connection.json").read_text(encoding="utf-8"))
            self.assertEqual(conn_data["target"], host_target)
            self.assertEqual(conn_data["transport"], "local")

    def test_session_group_isolates_step_summary_and_forces_ephemeral_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captured_envs = []

            class _FakeProc:
                pid = 424242

                def __init__(self, seat_dir):
                    self._seat_dir = seat_dir

                def poll(self):
                    return 0 if (self._seat_dir / "stop").exists() else None

                def wait(self, timeout=None):
                    return 0

                def terminate(self):
                    pass

                def kill(self):
                    pass

            def _fake_popen(argv, *, env, **_kwargs):
                seat_dir = Path(argv[-1])
                captured_envs.append((seat_dir, dict(env)))
                (seat_dir / "connection.json").write_text(json.dumps({
                    "url": "http://127.0.0.1:54321",
                    "target": env["UI_TEST_TARGET"],
                    "transport": env["UI_TEST_TRANSPORT"],
                    "session_id": "sess-" + seat_dir.name,
                    "expires_unix": 9999999999,
                }), encoding="utf-8")
                return _FakeProc(seat_dir)

            roster = session_group.validate_group_roster([
                {"name": "seat_a", "target": "linux", "device": "d1"},
                {"name": "seat_b", "target": "linux", "device": "d2", "env": {"UI_TEST_ORIGIN_PORT": "9191"}},
            ], default_transport="local", default_duration_minutes=5)
            mgr = session_group.SessionGroupManager(roster, work_root=root)
            try:
                with mock.patch.dict(os.environ, {
                    "GITHUB_STEP_SUMMARY": "/tmp/shared-gha-summary.md",
                    "UI_TEST_ORIGIN_PORT": "8787",
                }, clear=False), mock.patch.object(session_group.subprocess, "Popen", side_effect=_fake_popen):
                    mgr.start_all()
                self.assertEqual(len(captured_envs), 2)
                seat_a_dir, env_a = captured_envs[0]
                seat_b_dir, env_b = captured_envs[1]
                self.assertEqual(env_a["GITHUB_STEP_SUMMARY"], str(seat_a_dir / "summary.md"))
                self.assertEqual(env_b["GITHUB_STEP_SUMMARY"], str(seat_b_dir / "summary.md"))
                self.assertEqual(env_a["UI_TEST_ORIGIN_PORT"], "0")
                self.assertEqual(env_b["UI_TEST_ORIGIN_PORT"], "9191")
            finally:
                mgr.stop_all()


class TestIssue186SdkMcpCliAndLiveWs(unittest.TestCase):
    def test_session_group_close_and_context_manager(self):
        c1 = mock.MagicMock()
        c2 = mock.MagicMock()
        with SessionGroup({"a": c1, "b": c2}) as group:
            _ = group.device("a")
            self.assertIn("a", group._devices)
        c1.close.assert_called_once()
        c2.close.assert_called_once()
        self.assertEqual(group._devices, {})

        # Exception in one client's close() must NOT skip closing remaining clients
        bad = mock.MagicMock()
        bad.close.side_effect = OSError("close failed")
        good = mock.MagicMock()
        grp_err = SessionGroup({"bad": bad, "good": good})
        with self.assertRaises(OSError):
            grp_err.close()
        bad.close.assert_called_once()
        good.close.assert_called_once()

    def test_mcp_close_closes_session_group_even_when_dashboard_shutdown_raises(self):
        group = mock.MagicMock()
        server = mcp_server.MCP(group)
        fake_dash_srv = mock.MagicMock()
        fake_dash_srv.shutdown.side_effect = RuntimeError("shutdown boom")
        server.dashboard = fake_dash_srv
        with self.assertRaises(RuntimeError):
            server.close()
        fake_dash_srv.server_close.assert_called_once()
        fake_dash_srv.dashboard.executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
        group.close.assert_called_once()

    def test_ui_main_closes_group_on_success_and_error(self):
        fake_group = mock.MagicMock()
        fake_group.sessions.return_value = [{"device": "a", "available": True}]
        fake_group.close.side_effect = OSError("cleanup error should not mask exit 0")
        with mock.patch.object(ui, "SessionGroup") as sg_cls, \
                mock.patch.object(sys, "argv", ["ui.py", "--sessions", "s.json", "sessions"]), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            sg_cls.open.return_value = fake_group
            rc = ui.main()
        self.assertEqual(rc, 0)
        fake_group.close.assert_called_once()

        fake_group_err = mock.MagicMock()
        fake_group_err.sessions.side_effect = agent.ClientError("boom", status=503, payload={"error": {"code": "driver_not_ready"}})
        with mock.patch.object(ui, "SessionGroup") as sg_cls, \
                mock.patch.object(sys, "argv", ["ui.py", "--sessions", "s.json", "sessions"]), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            sg_cls.open.return_value = fake_group_err
            rc = ui.main()
        self.assertEqual(rc, 1)
        fake_group_err.close.assert_called_once()

    def test_live_ui_alert_helpers_forward_timeout_ms(self):
        fake_client = mock.MagicMock()
        fake_client.identify.return_value = {"id": "s1", "target": "linux", "seconds_remaining": 60}
        fake_client.command.return_value = {"ok": True}
        lui = LiveUI(fake_client)
        lui.alert_accept("Allow", timeout_ms=5000)
        lui.alert_deny("Don't Allow", timeout_ms=3000)
        lui.alert_dismiss(timeout_ms=2500)
        lui.alert_dismiss()
        calls = [(c.args[0], c.args[1]) for c in fake_client.command.call_args_list]
        self.assertEqual(calls, [
            ("alert.accept", {"label": "Allow", "timeout_ms": 5000}),
            ("alert.deny", {"label": "Don't Allow", "timeout_ms": 3000}),
            ("alert.dismiss", {"timeout_ms": 2500}),
            ("alert.dismiss", {}),
        ])

    def test_live_ws_rejects_boolean_ack_edge_and_fps(self):
        # Build masked client->server WebSocket frames: JSON booleans followed by Close frame
        def _client_frame(opcode, payload):
            mask = b"\x11\x22\x33\x44"
            hdr = bytes([0x80 | opcode, 0x80 | len(payload)]) + mask
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            return hdr + masked

        bool_msg = json.dumps({"ack": True, "edge": True, "fps": True}).encode("utf-8")
        close_frame = _client_frame(0x08, b"")
        client_s, server_s = socket.socketpair()
        try:
            srv = mock.MagicMock()
            srv.backend = _DummyBackend()
            srv.deadline = time.monotonic() + 60
            srv.acquire_command_lock.return_value = True
            stream = live.LiveStream(srv, enabled=True, max_viewers=2, cpu_percent=10)
            seen_args = []

            def _fake_next_frame(viewer, *, after, edge, fps, **_kw):
                seen_args.append((after, edge, fps))
                client_s.sendall(close_frame)
                hdr = json.dumps({"seq": 1, "kind": "key"}).encode("utf-8")
                return b"ULF1" + struct.pack(">I", len(hdr)) + hdr + b"\xff\xd8\xff"

            # Send boolean control frame FIRST; fps=True (1) is within FPS_LIMITS (1..15) so
            # isinstance(..., int) would have corrupted cur_fps to True instead of keeping 8!
            client_s.sendall(_client_frame(0x01, bool_msg))
            with mock.patch.object(stream, "next_frame", side_effect=_fake_next_frame):
                stream.serve_websocket(server_s, "viewer-01", edge=960, fps=8)
            self.assertEqual(len(seen_args), 1)
            self.assertEqual(seen_args[0], (0, 960, 8))
            self.assertIs(type(seen_args[0][2]), int)
        finally:
            client_s.close()
            server_s.close()

        # Also verify {"ack": true} does NOT advance acked_seq / drain unacked_seqs window:
        # fill WS_MAX_IN_FLIGHT frames (seq=1..N), send {"ack": true}, wait briefly, then Close.
        client_s2, server_s2 = socket.socketpair()
        try:
            srv2 = mock.MagicMock()
            srv2.backend = _DummyBackend()
            srv2.deadline = time.monotonic() + 60
            srv2.acquire_command_lock.return_value = True
            stream2 = live.LiveStream(srv2, enabled=True, max_viewers=2, cpu_percent=10)
            frame_seq = [0]

            def _fill_window(viewer, *, after, edge, fps, **_kw):
                frame_seq[0] += 1
                hdr = json.dumps({"seq": frame_seq[0], "kind": "key"}).encode("utf-8")
                return b"ULF1" + struct.pack(">I", len(hdr)) + hdr + b"\xff\xd8\xff"

            def _driver_client():
                # Read WS_MAX_IN_FLIGHT frames from server, send bool ack=True, wait 150ms, then Close
                client_s2.settimeout(2.0)
                for _ in range(live.WS_MAX_IN_FLIGHT):
                    hdr_b = client_s2.recv(2)
                    plen = hdr_b[1] & 0x7F
                    if plen == 126:
                        plen = struct.unpack(">H", client_s2.recv(2))[0]
                    rem = plen
                    while rem:
                        chunk = client_s2.recv(rem)
                        if not chunk:
                            break
                        rem -= len(chunk)
                client_s2.sendall(_client_frame(0x01, json.dumps({"ack": True}).encode("utf-8")))
                time.sleep(0.15)
                client_s2.sendall(close_frame)

            t = threading.Thread(target=_driver_client, daemon=True)
            t.start()
            with mock.patch.object(stream2, "next_frame", side_effect=_fill_window):
                stream2.serve_websocket(server_s2, "viewer-02", edge=960, fps=8)
            t.join(timeout=5)
            # If ack=True had been accepted as int(1), seq=1 would have drained and another frame been sent!
            self.assertEqual(frame_seq[0], live.WS_MAX_IN_FLIGHT)
        finally:
            client_s2.close()
            server_s2.close()


class TestIssue187WorkflowPinsAndDocsTruth(unittest.TestCase):
    def test_linux_android_regressions_runs_on_main_push(self):
        text = (ROOT / ".github/workflows/linux-android-regressions.yml").read_text(encoding="utf-8")
        self.assertIn("push:\n    branches: [main]", text)
        self.assertIn("pull_request:", text)

    def test_build_phone_relay_apk_pins_actions_and_scopes_permissions(self):
        text = (ROOT / ".github/workflows/build-phone-relay-apk.yml").read_text(encoding="utf-8")
        self.assertNotIn("actions/setup-java@v4", text)
        self.assertNotIn("gradle/actions/setup-gradle@v4", text)
        self.assertIn("actions/setup-java@b6effb05e454b25005698d916606bdc6ffcbf961", text)
        self.assertIn("gradle/actions/setup-gradle@3f5f9adaf7d9fecd50b5935e54106014257a94e6", text)
        self.assertIn("actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093", text)
        # Top-level permissions must be read-only; contents: write lives only inside publish-release job
        head, _, jobs = text.partition("\njobs:\n")
        self.assertIn("permissions:\n  contents: read", head)
        self.assertNotIn("contents: write", head)
        self.assertIn("publish-release:", jobs)
        self.assertIn("contents: write", jobs)
        # remote_device.py appears in both push and pull_request path filters
        self.assertGreaterEqual(head.count("'remote_device.py'"), 2)

    def test_qualify_ios_connectivity_and_tests_yml_synced(self):
        qualify = (ROOT / ".github/workflows/qualify-ios-connectivity.yml").read_text(encoding="utf-8")
        self.assertIn("pymobiledevice3==11.69.1", qualify)
        self.assertNotIn("pymobiledevice3==11.69.0", qualify)
        tests_wf = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        self.assertIn("branches: [main]", tests_wf)
        for p in ("'mobile_touch/**'", "'group/action.yml'", "'client.html'"):
            self.assertIn(p, tests_wf)

    def test_darwinkit_v125_pin_and_doc_truth(self):
        tpl = (ROOT / "skills/ui-test-actions-ci-sessions/templates/ios-x86sim-linux.yml").read_text(encoding="utf-8")
        self.assertIn("ios-linux/darwinkit/actions/setup-toolchain@d2a54a0b2b9c3f6f09b22bc6617dc8d45e6e9a79", tpl)
        self.assertNotIn("ios-linux/ios-on-linux", tpl)

        auto_doc = (ROOT / "docs/automation.md").read_text(encoding="utf-8")
        self.assertNotIn('"properties": {"enabled": true}', auto_doc)

        for rel in (
            "README.md",
            "docs/live-view.md",
            "docs/clients.md",
            "sdk/typescript/index.ts",
            "skills/ui-test-actions-ci-sessions/SKILL.md",
        ):
            content = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("Remote physical iOS sessions do not offer live view", content, rel)
            self.assertNotIn("Remote physical iOS is excluded", content, rel)
            self.assertNotIn("Remote physical iOS has no Live View", content, rel)
            self.assertNotIn("Remote physical iOS sessions have no live view", content, rel)
            self.assertNotIn("no Live View", content, rel)

    def test_all_github_yaml_files_parse_cleanly(self):
        bug_tpl = (ROOT / ".github/ISSUE_TEMPLATE/bug_report.yml").read_text(encoding="utf-8")
        self.assertIn('description: "Example: v5.9.1, v5, or exact commit SHA"', bug_tpl)
        try:
            import yaml
        except ImportError:
            return
        for path in sorted((ROOT / ".github").rglob("*.yml")):
            with path.open(encoding="utf-8") as fh:
                parsed = yaml.safe_load(fh)
            self.assertIsInstance(parsed, dict, str(path))


if __name__ == "__main__":
    unittest.main()
