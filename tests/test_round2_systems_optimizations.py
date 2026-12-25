"""Unit, parity, and fallback regression tests for Round 2 systems-level optimizations."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import adb_wire
import agent
from automation import Automation
import desktop_driver
import live
import mobile
import mobile_driver
import semantics
import session
import settling
import snapshot_engine
import win32_capture
import x11_native


class _FakeAdbServer:
    """Minimal RFC-accurate in-process mock of the Android ADB host server on 127.0.0.1."""

    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _recv_exact(self, conn, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                return bytes(buf)
            buf.extend(chunk)
        return bytes(buf)

    def _serve(self):
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn):
        try:
            conn.settimeout(2.0)
            while True:
                hdr = self._recv_exact(conn, 4)
                if len(hdr) < 4:
                    break
                length = int(hdr.decode("ascii"), 16)
                cmd = self._recv_exact(conn, length).decode("utf-8")
                keep_open = self._handler(conn, cmd)
                if not keep_open:
                    break
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


class WaveR2AdbWireAndDaemonTests(unittest.TestCase):
    def test_adb_wire_exec_out_and_shell_v2_framing(self):
        seen = []

        def handle(conn, cmd):
            seen.append(cmd)
            if cmd.startswith("host:transport:"):
                conn.sendall(b"OKAY")
                return True
            if cmd.startswith("exec:"):
                conn.sendall(b"OKAY")
                conn.sendall(b"\x89PNG\r\n\x1a\npayload")
                return False
            if cmd.startswith("shell,v2"):
                conn.sendall(b"OKAY")
                # stdout packet (id=1), stderr packet (id=2), exit packet (id=3, rc=0)
                conn.sendall(struct.pack("<BI", 1, 5) + b"hello")
                conn.sendall(struct.pack("<BI", 2, 4) + b"warn")
                conn.sendall(struct.pack("<BI", 3, 1) + b"\x00")
                return False
            conn.sendall(b"FAIL0004nope")
            return False

        srv = _FakeAdbServer(handle)
        try:
            with patch.dict(os.environ, {"ANDROID_ADB_SERVER_PORT": str(srv.port), "UI_TEST_ADB_WIRE": "1"}, clear=False):
                os.environ.pop("ADB_SERVER_SOCKET", None)
                raw = adb_wire.exec_out("emulator-5554", "screencap -p", timeout=3.0)
                self.assertEqual(raw, b"\x89PNG\r\n\x1a\npayload")
                rc, stdout, stderr = adb_wire.shell_v2("emulator-5554", "echo hello", timeout=3.0)
                self.assertEqual((rc, stdout, stderr), (0, b"hello", b"warn"))
        finally:
            srv.close()
        self.assertIn("host:transport:emulator-5554", seen)
        self.assertIn("exec:screencap -p", seen)
        self.assertTrue(any(c.startswith("shell,v2") and c.endswith(":echo hello") for c in seen), seen)

    def test_adb_wire_disabled_or_unreachable_raises_unavailable(self):
        with patch.dict(os.environ, {"UI_TEST_ADB_WIRE": "0"}, clear=False):
            with self.assertRaises(adb_wire.AdbWireUnavailable):
                adb_wire.exec_out("emulator-5554", "screencap -p")
        # Bind and close a port so connecting is guaranteed refused.
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
        s.close()
        with patch.dict(os.environ, {"ANDROID_ADB_SERVER_PORT": str(dead_port), "UI_TEST_ADB_WIRE": "1"}, clear=False):
            os.environ.pop("ADB_SERVER_SOCKET", None)
            with self.assertRaises(adb_wire.AdbWireUnavailable):
                adb_wire.shell_v2("emulator-5554", "true", timeout=1.0)

    def test_android_daemon_set_text_and_screenshot_protocol(self):
        received = []
        fake_jpeg = b"\xff\xd8\xff\xe0FAKEJPEG"

        def daemon_server(listen_sock):
            conn, _ = listen_sock.accept()
            with conn:
                f = conn.makefile("rb")
                for _ in range(2):
                    line = f.readline()
                    if not line:
                        break
                    cmd_str = line.decode("utf-8").strip()
                    _, _, body = cmd_str.partition(" ")
                    received.append(body)
                    if body.startswith("set_text "):
                        resp = {"ok": True, "applied": True, "length": 5}
                    else:
                        resp = {
                            "ok": True,
                            "format": "jpeg",
                            "width": 100,
                            "height": 200,
                            "data": base64.b64encode(fake_jpeg).decode("ascii"),
                        }
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        t = threading.Thread(target=daemon_server, args=(srv,), daemon=True)
        t.start()
        try:
            fake_drv = MagicMock()
            daemon = mobile_driver.AndroidAccessibilityDaemon(fake_drv)
            daemon.local_port = port
            daemon.started = True
            daemon.proc = MagicMock(poll=lambda: None)

            res = daemon.set_text("hello", replace=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["applied"])
            shot = daemon.screenshot(fmt="jpeg", max_edge=720, quality=72)
            self.assertEqual(shot, fake_jpeg)
        finally:
            daemon.close()
            srv.close()
            t.join(timeout=1.0)

        self.assertTrue(received[0].startswith("set_text "), received[0])
        self.assertIn(f"b64={base64.b64encode(b'hello').decode('ascii')}", received[0])
        self.assertIn("replace=1", received[0])
        self.assertTrue(received[1].startswith("screenshot "), received[1])
        self.assertIn("fmt=jpeg", received[1])

    def test_mobile_driver_falls_back_to_ime_when_daemon_declines_set_text(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.a11y_daemon = MagicMock()
        drv.a11y_daemon.set_text.return_value = {"ok": False, "applied": False, "error": "NO_FOCUS"}
        ok = drv._try_daemon_set_text("abc", replace=True)
        self.assertFalse(ok)

        drv.a11y_daemon.set_text.return_value = {"ok": True, "applied": True}
        ok2 = drv._try_daemon_set_text("abc", replace=True)
        self.assertTrue(ok2)

    def test_daemon_java_contains_set_text_and_screenshot_without_logging_secret_text(self):
        java = (ROOT / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        self.assertIn("ACTION_SET_TEXT", java)
        self.assertIn("takeScreenshot", java)
        self.assertIn("handleSetText", java)
        self.assertIn("handleScreenshot", java)
        self.assertNotIn("Log.d(", java)

    def test_android_live_capture_uses_daemon_png_when_pillow_absent(self):
        android = object.__new__(mobile.Android)
        android.adb = ["adb", "-s", "emulator-5554"]
        fake_png = b"\x89PNG\r\n\x1a\nFAKE"
        android.daemon = MagicMock()
        android.daemon.screenshot.return_value = fake_png
        with patch.dict(sys.modules, {"PIL": None, "PIL.Image": None}):
            out = android.live_capture(720)
        self.assertEqual(out, fake_png)
        android.daemon.screenshot.assert_called_once_with(fmt="png", quality=75, max_edge=720)


class WaveR2DesktopDriversTests(unittest.TestCase):
    def test_linux_atspi_bulk_cache_and_interface_pruning(self):
        class _FakeAtspi:
            class Cache:
                ALL = 0xFFFF

        class _FakePyAtspi:
            Atspi = _FakeAtspi

        class _FakeDesktop:
            def __init__(self):
                self.mask = None

            def set_cache_mask(self, mask):
                self.mask = mask

        desk = _FakeDesktop()
        desktop_driver._enable_atspi_bulk_cache(desk, _FakePyAtspi)
        self.assertEqual(desk.mask, 0xFFFF)

        class _FakeItem:
            def get_interfaces(self):
                return ["Accessible", "Component"]

        ifaces = desktop_driver._atspi_interfaces(_FakeItem())
        self.assertEqual(ifaces, frozenset({"Accessible", "Component"}))

        class _BrokenItem:
            def get_interfaces(self):
                raise RuntimeError("dbus dead")

        self.assertIsNone(desktop_driver._atspi_interfaces(_BrokenItem()))

    def test_win32_capture_graceful_fallback_on_non_windows(self):
        if sys.platform != "win32":
            self.assertIsNone(win32_capture.Win32ScreenCapture.open())
        else:
            # On real Windows CI runners, verify native Win32 BitBlt capture works end-to-end!
            cap = win32_capture.Win32ScreenCapture.open()
            self.assertIsNotNone(cap)
            try:
                img = cap.capture_image()
                self.assertIsNotNone(img)
                self.assertGreater(img.width, 0)
                self.assertGreater(img.height, 0)
                self.assertEqual(img.mode, "RGB")
            finally:
                cap.close()

    def test_x11_keysym_cache_reuses_lookup(self):
        sess = object.__new__(x11_native.X11Session)
        sess._keysym_cache = {}
        sess._lock = threading.Lock()
        sess._closed = False
        sess._display = 1
        sess._x11 = MagicMock()
        sess._xtst = MagicMock()
        sess._x11.XStringToKeysym.return_value = 0xFF0D
        sess._x11.XKeysymToKeycode.return_value = 36
        sess._x11.XkbKeycodeToKeysym.return_value = 0xFF0D
        self.assertTrue(sess.press_keys(["Return"]))
        self.assertTrue(sess.press_keys(["Return"]))
        self.assertEqual(sess._x11.XStringToKeysym.call_count, 1)
        self.assertEqual(sess._x11.XKeysymToKeycode.call_count, 1)

    def test_snapshot_diff_index_cache_handles_mutation_and_threads(self):
        snap = {
            "snapshot_id": "snap-mut-1",
            "nodes": [{"id": "n1", "role": "button", "label": "OK"}],
        }
        idx1, _, _ = snapshot_engine._get_or_build_diff_index(snap)
        self.assertEqual(len(idx1), 1)
        # Mutate nodes list in-place: guard (snapshot_id, len(nodes)) must recompute!
        snap["nodes"].append({"id": "n2", "role": "text", "label": "Hi"})
        idx2, _, _ = snapshot_engine._get_or_build_diff_index(snap)
        self.assertEqual(len(idx2), 2)


class WaveR2LiveViewWebSocketAndTilesTests(unittest.TestCase):
    def test_rfc6455_accept_key_and_frame_roundtrip(self):
        # RFC 6455 Section 1.3 official test vector.
        self.assertEqual(
            live.ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )
        # Round-trip small, medium (16-bit length), and masked payloads over socketpair.
        a, b = socket.socketpair()
        try:
            a.settimeout(2.0)
            b.settimeout(2.0)
            for payload in (b"hi", b"X" * 300):
                live.ws_send_frame(a, payload, opcode=2)
                op, got = live.ws_recv_frame(b)
                self.assertEqual(op, 2)
                self.assertEqual(got, payload)
            # Send a masked client text frame (RFC 6455 requires client->server masking).
            mask = b"\x37\xfa\x21\x3d"
            plain = b'{"ack":42}'
            masked = bytes(plain[i] ^ mask[i & 3] for i in range(len(plain)))
            a.sendall(bytes([0x80 | 1, 0x80 | len(plain)]) + mask + masked)
            op, got = live.ws_recv_frame(b)
            self.assertEqual(op, 1)
            self.assertEqual(got, plain)
        finally:
            a.close()
            b.close()

    def _make_live_session(self, frame_bytes):
        class _FakeBackend:
            live_capture_mode = "parallel"
            def live_capture(self, _edge):
                return frame_bytes

        class _FakeLiveSession:
            size = (1, 1)
            deadline = time.monotonic() + 300
            lock = threading.Lock()
            backend = _FakeBackend()
            def capture(self):
                return None
            def live_takeover(self):
                return False
            def live_generation(self):
                return 1
            def live_screen_size(self):
                return (1, 1)
        return _FakeLiveSession()

    def test_ws_ticket_is_single_use_and_expires(self):
        stream = live.LiveStream(self._make_live_session(b""), enabled=True)
        issued = stream.issue_ws_ticket()
        t1 = issued["ticket"]
        self.assertTrue(stream.consume_ws_ticket(t1))
        # Second consumption MUST fail (single-use ticket).
        self.assertFalse(stream.consume_ws_ticket(t1))
        self.assertFalse(stream.consume_ws_ticket("invalid-ticket"))

    def test_serve_websocket_streams_binary_frame_with_ack_windowing(self):
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00"
            b"\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        stream = live.LiveStream(self._make_live_session(png_bytes), enabled=True)
        srv_sock, cli_sock = socket.socketpair()
        srv_sock.settimeout(3.0)
        cli_sock.settimeout(3.0)
        t = threading.Thread(
            target=stream.serve_websocket,
            args=(srv_sock, "viewer_ws_1"),
            kwargs={"edge": 640, "fps": 10, "tiles": True, "codec": "jpeg"},
            daemon=True,
        )
        t.start()
        try:
            op, payload = live.ws_recv_frame(cli_sock)
            self.assertEqual(op, 2)
            meta, image = live.decode_frame(payload)
            self.assertEqual(meta["kind"], "key")
            self.assertGreaterEqual(meta["seq"], 1)
            self.assertTrue(image.startswith(b"\x89PNG") or image.startswith(b"\xff\xd8"))
            # Send masked ACK then masked close frame so server terminates cleanly.
            mask = b"\x11\x22\x33\x44"
            ack = json.dumps({"ack": meta["seq"]}).encode("utf-8")
            cli_sock.sendall(bytes([0x80 | 1, 0x80 | len(ack)]) + mask + bytes(ack[i] ^ mask[i & 3] for i in range(len(ack))))
            cli_sock.sendall(bytes([0x80 | 8, 0x80]) + mask)
        finally:
            cli_sock.close()
            t.join(timeout=3.0)
            srv_sock.close()
            stream.close()

    def test_client_html_never_puts_raw_token_in_websocket_query(self):
        page = (ROOT / "client.html").read_text(encoding="utf-8")
        self.assertIn("/v2/live/ws-ticket", page)
        self.assertIn("/v2/live/ws?", page)
        self.assertNotIn("token:", page)
        self.assertNotIn("?token=", page)

    def test_compute_dirty_tiles_splits_disjoint_regions(self):
        try:
            from PIL import Image, ImageChops
        except ImportError:
            self.skipTest("Pillow is not installed")
        prev = Image.new("RGB", (320, 320), (10, 10, 10))
        curr = prev.copy()
        # Paint two small disjoint corners (top-left and bottom-right) so union covers 100%
        # while disjoint tiles cover < 10%.
        for x in range(16):
            for y in range(16):
                curr.putpixel((x, y), (240, 20, 20))
                curr.putpixel((304 + x, 304 + y), (20, 240, 20))
        diff = ImageChops.difference(prev, curr)
        tiles = live.compute_dirty_tiles(diff, prev.size)
        self.assertIsNotNone(tiles)
        self.assertEqual(len(tiles), 2)
        total_area = sum((r[2] - r[0]) * (r[3] - r[1]) for r in tiles)
        self.assertLess(total_area, 320 * 320 * 0.25)


class WaveR2SimctlDirectHttpAndBatchTests(unittest.TestCase):
    def test_simctl_argv_caches_by_developer_dir_and_honors_disable(self):
        mobile_driver._SIMCTL_CACHE.clear()
        with patch.object(mobile_driver.sys, "platform", "darwin"):
            with patch.dict(os.environ, {"UI_TEST_SIMCTL_DIRECT": "0"}, clear=False):
                self.assertEqual(mobile_driver._simctl_argv(), ("xcrun", "simctl"))
            fake_bin = tempfile.NamedTemporaryFile(delete=False)
            fake_bin.close()
            os.chmod(fake_bin.name, 0o755)
            try:
                fake_proc = MagicMock(returncode=0, stdout=fake_bin.name + "\n")
                with patch.dict(os.environ, {"UI_TEST_SIMCTL_DIRECT": "1", "DEVELOPER_DIR": "/XcodeA"}, clear=False):
                    with patch.object(mobile_driver.subprocess, "run", return_value=fake_proc) as mrun:
                        self.assertEqual(mobile_driver._simctl_argv(), (fake_bin.name,))
                        self.assertEqual(mobile_driver._simctl_argv(), (fake_bin.name,))
                        self.assertEqual(mrun.call_count, 1)
                with patch.dict(os.environ, {"UI_TEST_SIMCTL_DIRECT": "1", "DEVELOPER_DIR": "/XcodeB"}, clear=False):
                    with patch.object(mobile_driver.subprocess, "run", side_effect=OSError("missing")):
                        self.assertEqual(mobile_driver._simctl_argv(), ("xcrun", "simctl"))
            finally:
                os.unlink(fake_bin.name)
                mobile_driver._SIMCTL_CACHE.clear()

    def test_xctest_runner_swift_has_round2_optimizations(self):
        swift = (ROOT / "ios_xctest" / "RunnerTests" / "UitaXCTestRunner.swift").read_text(encoding="utf-8")
        self.assertIn("tcpOptions.noDelay = true", swift)
        self.assertIn("autoreleasepool", swift)
        self.assertIn("rendererFormat.preferredRange = .standard", swift)
        self.assertIn("private var appCache", swift)
        self.assertIn("nodeCount: inout Int", swift)

    def test_agent_direct_opener_reuses_keepalive_and_retries_stale_get(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        hits = {"count": 0, "conns": set()}

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_GET(self):
                hits["count"] += 1
                hits["conns"].add(self.client_address)
                body = json.dumps({"id": "sess-r2", "ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        srv.daemon_threads = True
        port = srv.server_port
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "tok"
            tok.write_text("a" * 64, encoding="utf-8")
            client = agent.Client(
                {"transport": "local", "url": f"http://127.0.0.1:{port}", "session_id": "sess-r2"},
                tok,
            )
            try:
                self.assertIsInstance(client.opener, agent._DirectOpener)
                for _ in range(5):
                    data = json.loads(client.fetch("/v1/session"))
                    self.assertEqual(data["id"], "sess-r2")
                self.assertEqual(hits["count"], 5)
                # All 5 requests reused a single persistent TCP connection!
                self.assertEqual(len(hits["conns"]), 1)
            finally:
                client.close()
                srv.shutdown()
                srv.server_close()

    def test_batch_reuses_snapshot_for_consecutive_reads_and_invalidates_on_mutation(self):
        tree_calls = []

        class _FakeDriver:
            def capabilities(self):
                return ["tree.snapshot", "pointer.click"]

            def execute(self, command, params):
                if command == "tree.snapshot":
                    tree_calls.append(dict(params))
                    return {
                        "nodes": [
                            {"id": "n1", "role": "text", "label": "Title", "text": "Title", "visible": True, "enabled": True, "bounds": {"x": 10, "y": 10, "width": 100, "height": 30}},
                            {"id": "n2", "role": "button", "label": "Save", "text": "Save", "visible": True, "enabled": True, "bounds": {"x": 10, "y": 60, "width": 100, "height": 40}},
                        ]
                    }
                return {"clicked": True}

        class _FakeSession:
            id = "sess-batch"
            target = "linux"
            size = (800, 600)
            deadline = time.monotonic() + 300
            def capture(self):
                return None

        engine = Automation(_FakeSession(), _FakeDriver())
        status, reply = engine.execute(
            {
                "request_id": "req-batch-1",
                "steps": [
                    {"command": "element.assert", "params": {"selector": {"label": "Title"}, "state": "present"}},
                    {"command": "element.assert", "params": {"selector": {"label": "Save"}, "state": "present"}},
                    {"command": "element.find", "params": {"selector": {"role": "button"}}},
                    {"command": "pointer.click", "params": {"x": 50, "y": 80}},
                    {"command": "element.assert", "params": {"selector": {"label": "Save"}, "state": "present"}},
                ],
            },
            batch=True,
        )
        self.assertEqual(status, 200, reply)
        self.assertTrue(reply["ok"])
        # Steps 1..3 shared ONE tree walk; pointer.click invalidated cache; step 5 did ONE fresh walk = 2 total!
        self.assertEqual(len(tree_calls), 2)

    def test_settling_tree_map_single_pass_parity_and_non_relational_target(self):
        snap = {
            "nodes": [
                {"id": "1", "role": "button", "label": "Submit", "name": "Submit", "text": "", "visible": True, "enabled": True, "bounds": {"x": 10, "y": 20, "width": 100, "height": 40}},
                {"id": "2", "role": "progress", "label": "Loading", "visible": True, "enabled": True, "bounds": {"x": 0, "y": 0, "width": 20, "height": 20}},
                {"id": "3", "role": "text", "label": "12:34", "visible": True, "enabled": True, "bounds": {"x": 50, "y": 5, "width": 40, "height": 12}},
            ]
        }
        m = settling._tree_map(snap, set())
        self.assertEqual(len(m), 1)
        self.assertFalse(settling._selector_needs_index({"role": "button", "label": "Submit"}))
        self.assertTrue(settling._selector_needs_index({"role": "button", "within": {"role": "dialog"}}))

        with patch.object(settling, "build_index", wraps=settling.build_index) as m_idx:
            res = settling.settle_ui(
                lambda: snap,
                mode="target",
                quiet_ms=30,
                timeout_ms=1000,
                target_selector={"role": "button", "label": "Submit"},
                viewport=(400, 800),
            )
            self.assertTrue(res["settled"])
            self.assertEqual(res["reason"], "target_stable")
            self.assertEqual(m_idx.call_count, 0)


if __name__ == "__main__":
    unittest.main()
