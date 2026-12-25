"""Regression tests for Issue #161: Android daemon cold-boot first-mutating-input HTTP 503 action_outcome_unknown."""

from __future__ import annotations

import json
import socket
import threading
import time
import unittest
from unittest.mock import Mock, patch

from contract import CommandError
import mobile_driver


class _FakeDaemonServer:
    """Minimal loopback TCP server speaking the DaemonInstrumentation line protocol."""

    def __init__(self, token: str, handler):
        self.token = token
        self.handler = handler
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.stop_event = threading.Event()
        self.connections = 0
        self.commands: list[str] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.srv.settimeout(0.05)
        while not self.stop_event.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self.connections += 1
            conn_idx = self.connections
            threading.Thread(target=self._handle, args=(conn, conn_idx), daemon=True).start()

    def _handle(self, conn: socket.socket, conn_idx: int):
        try:
            with conn:
                rfile = conn.makefile("rb")
                wfile = conn.makefile("wb")
                while not self.stop_event.is_set():
                    line = rfile.readline(65536)
                    if not line:
                        break
                    text = line.decode("utf-8").strip()
                    self.commands.append(text)
                    reply = self.handler(conn_idx, text, conn)
                    if reply is None:
                        # Intentionally drop the socket (simulate peer EOF / forward reset)
                        break
                    wfile.write((json.dumps(reply) + "\n").encode("utf-8"))
                    wfile.flush()
        except OSError:
            pass

    def close(self):
        self.stop_event.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class Issue161AndroidDaemonInputHardeningTests(unittest.TestCase):
    def _make_daemon(self, port: int, token: str = "tok161"):
        drv = Mock()
        drv.adb = Mock(return_value=b"")
        daemon = mobile_driver.AndroidAccessibilityDaemon(drv)
        daemon.token = token
        daemon.local_port = port
        daemon.proc = Mock()
        daemon.proc.poll.return_value = None
        return daemon

    def test_stale_peer_closed_socket_recovers_before_tap_without_503(self):
        # Connection 1 answers ping then closes peer side (simulating idle peer FIN).
        # Connection 2 stays open and serves tap cleanly!
        closed_first = threading.Event()

        def handler(conn_idx, text, conn):
            if conn_idx == 1 and " ping" in text:
                conn.sendall(b'{"ok":true,"event_seq":1}\n')
                closed_first.set()
                return None  # closes connection 1 right after ping reply!
            if " tap " in text:
                return {"ok": True, "method": "daemon_inject", "elapsed_ms": 12}
            return {"ok": True}

        srv = _FakeDaemonServer("tok161", handler)
        self.addCleanup(srv.close)
        daemon = self._make_daemon(srv.port)
        self.addCleanup(daemon._disconnect)

        self.assertTrue(daemon._send("ping")["ok"])
        self.assertTrue(closed_first.wait(timeout=2.0))
        # Give loopback kernel FIN delivery a few ms so the cached socket is visibly EOF-readable
        deadline = time.monotonic() + 1.0
        while not daemon._is_socket_stale() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(daemon._is_socket_stale())

        # First mutating tap MUST detect the stale socket BEFORE writing, reconnect, and succeed!
        res = daemon.tap(100, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(srv.connections, 2)
        tap_cmds = [c for c in srv.commands if " tap " in c]
        self.assertEqual(len(tap_cmds), 1, "tap must be delivered exactly once")

    def test_idle_socket_preflight_ping_catches_dropped_forward_before_tap(self):
        # Connection 1 answers initial ping, then drops silently on the next read (simulating
        # adb forward silently breaking while idle). Pre-flight ping on connection 1 catches
        # the drop BEFORE tap is sent, re-forwards/reconnects on connection 2, and tap succeeds!
        first_seen_ping = [0]

        def handler(conn_idx, text, _conn):
            if conn_idx == 1 and " ping" in text:
                first_seen_ping[0] += 1
                if first_seen_ping[0] == 1:
                    return {"ok": True}
                return None  # drop idle connection on second ping!
            if " ping" in text:
                return {"ok": True}
            if " tap " in text:
                return {"ok": True, "method": "daemon_inject", "elapsed_ms": 9}
            return {"ok": True}

        srv = _FakeDaemonServer("tok161", handler)
        self.addCleanup(srv.close)
        daemon = self._make_daemon(srv.port)
        self.addCleanup(daemon._disconnect)

        self.assertTrue(daemon._send("ping")["ok"])
        # Simulate an idle gap longer than IDLE_PING_S (e.g. artifact upload + app launch)
        daemon._last_ok_at = time.monotonic() - (daemon.IDLE_PING_S + 2.0)

        res = daemon.tap(300, 400)
        self.assertTrue(res["ok"])
        self.assertEqual(srv.connections, 2)
        # adb forward was re-ensured during recovery
        daemon.driver.adb.assert_called()
        tap_cmds = [c for c in srv.commands if " tap " in c]
        self.assertEqual(len(tap_cmds), 1, "tap must never be sent on the broken idle connection")

    def test_dead_daemon_before_tap_falls_back_cleanly_without_action_outcome_unknown(self):
        daemon = mobile_driver.AndroidAccessibilityDaemon.__new__(mobile_driver.AndroidAccessibilityDaemon)
        daemon.token = "tok161"
        daemon.proc = Mock()
        daemon.proc.poll.return_value = 137  # daemon already died before tap!
        daemon._sock = None
        daemon._rfile = None
        daemon._wfile = None
        daemon._restart_dead_daemon_locked = Mock(return_value=False)

        driver = mobile_driver.MobileDriver.__new__(mobile_driver.MobileDriver)
        driver.a11y_daemon = daemon
        driver.touch = None
        driver.shell = Mock()

        # Since daemon died BEFORE bytes were sent, _click must fall back cleanly to adb shell!
        driver._click({"x": 42, "y": 84})
        driver.shell.assert_called_once_with("input", "tap", "42", "84")

    def test_midflight_timeout_or_eof_raises_action_outcome_unknown_with_rich_details(self):
        daemon = mobile_driver.AndroidAccessibilityDaemon.__new__(mobile_driver.AndroidAccessibilityDaemon)
        daemon.token = "tok161"
        daemon._sock = Mock()
        daemon._wfile = Mock()
        daemon._rfile = Mock()
        daemon._rfile.readline.side_effect = TimeoutError("timed out")
        daemon.proc = Mock()
        daemon.proc.poll.return_value = None

        with self.assertRaises(CommandError) as ctx:
            daemon.tap(10, 20)
        err = ctx.exception
        self.assertEqual(err.code, "action_outcome_unknown")
        self.assertEqual(err.status, 503)
        self.assertFalse(err.retryable)
        self.assertIn("TimeoutError", str(err))
        self.assertIn("timeout", str(err))
        self.assertEqual(err.details["operation"], "tap")
        self.assertEqual(err.details["error_type"], "TimeoutError")
        self.assertEqual(err.details["reason"], "timeout")
        self.assertGreaterEqual(err.details["timeout_s"], 12.0)
        self.assertTrue(err.details["daemon_alive"])
        self.assertIsNone(err.details["daemon_rc"])

    def test_cold_boot_input_timeouts_exceed_android_injection_timeout(self):
        daemon = mobile_driver.AndroidAccessibilityDaemon.__new__(mobile_driver.AndroidAccessibilityDaemon)
        seen_timeouts = {}

        def fake_send(cmd, timeout=10.0):
            seen_timeouts[cmd.split()[0]] = timeout
            return {"ok": True}

        daemon._send = fake_send
        daemon.tap(10, 20)
        daemon.swipe(10, 20, 30, 40, duration_ms=300)
        daemon.key("KEYCODE_ENTER")
        self.assertGreaterEqual(seen_timeouts["tap"], 12.0)
        self.assertGreaterEqual(seen_timeouts["swipe"], 12.0)
        self.assertGreaterEqual(seen_timeouts["key"], 10.0)

    def test_start_warms_up_uiautomation_with_windows_probe_after_ping(self):
        drv = Mock()
        drv.legacy = Mock(adb=("adb", "-s", "emulator-5554"))
        drv.adb = Mock(return_value=b"")
        drv.shell = Mock(return_value=b"")
        daemon = mobile_driver.AndroidAccessibilityDaemon(drv)
        sent_cmds = []

        def fake_send(cmd, timeout=10.0):
            sent_cmds.append(cmd)
            return {"ok": True, "windows": []}

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        with patch.object(daemon, "build_apk", side_effect=lambda p: p.write_bytes(b"apk")), \
             patch.object(mobile_driver, "_file_sha256", return_value="a" * 64), \
             patch.object(mobile_driver, "_device_installed_apk_sha256", return_value="a" * 64), \
             patch.object(daemon, "_allocate_port", return_value=45555), \
             patch("mobile_driver.subprocess.Popen", return_value=fake_proc), \
             patch.object(daemon, "_send", side_effect=fake_send):
            daemon.start()
        self.assertEqual(sent_cmds, ["ping", "windows"])

    def test_daemon_collect_windows_handles_window_id_zero_without_duplication(self):
        from pathlib import Path
        java_src = (Path(__file__).resolve().parents[1] / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        self.assertIn('activeWinId >= 0 ? ("android:win:" + activeWinId)', java_src)
        self.assertIn("activeRoot.equals(entry.root)", java_src)


if __name__ == "__main__":
    unittest.main()
