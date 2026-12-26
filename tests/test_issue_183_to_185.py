"""Regression tests for post-closure audit issues #183 (iOS), #184 (Android/Relay), and #185 (Desktop/Core)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import adb_wire  # noqa: E402
from android_daemon import AndroidAccessibilityDaemon  # noqa: E402
from android_tree import parse_daemon_tree  # noqa: E402
from automation import Automation  # noqa: E402
from contract import CommandError, validate_operation  # noqa: E402
from desktop_driver import DesktopDriver, MacAccessibility  # noqa: E402
import device_isolation  # noqa: E402
import ios_axe  # noqa: E402
from ios_native_ax import RemoteAXServiceClient  # noqa: E402
from ios_native_driver import NativeIos27Session  # noqa: E402
from ios_physical_driver import RemotePhysicalIosDriver  # noqa: E402
from ios_sim_bridge import IosSimulatorSnapshotBridge  # noqa: E402
from ios_x86sim import X86Sim, _classify_tap_error  # noqa: E402
from ios_xctest import XCTestClient  # noqa: E402
import local_connector  # noqa: E402
import mobile as mobile_mod  # noqa: E402
from mobile_driver import MobileDriver  # noqa: E402
import remote_device  # noqa: E402
from settling import settle_ui  # noqa: E402
from snapshot_engine import SnapshotHistory, build_compact_snapshot  # noqa: E402


def _make_x86sim():
    drv = object.__new__(X86Sim)
    drv.command = ("/usr/bin/x86sim", "--phone", "ci-phone")
    drv.device = "ci-phone"
    drv.app_ids = frozenset({"com.passvault.ios"})
    drv.install_paths = {}
    drv.secure_field_ids = frozenset()
    drv.long_install = False
    drv.native_secure_focus = False
    drv.native_details = False
    drv.switch_drag = True
    drv.disable_ocr = True
    drv.direct_tap = False
    drv.target_text = True
    drv.text_command = "type"
    drv.viewport = (402, 874)
    drv.capture_size = (1206, 2622)
    return drv


class Issue183IosAuditTests(unittest.TestCase):
    """#183: x86Sim polling retries, CommandError preservation, CancelledError cleanup, AXe safety."""

    def test_x86sim_snapshot_and_app_status_preserve_504_command_error(self):
        drv = _make_x86sim()
        timeout_err = subprocess.TimeoutExpired(["x86sim", "snapshot"], 30)
        with patch("ios_x86sim.subprocess.run", side_effect=timeout_err), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx_snap:
                drv._snapshot(retry=False)
            self.assertEqual(ctx_snap.exception.status, 504)
            self.assertEqual((ctx_snap.exception.details or {}).get("operation"), "snapshot")

            with self.assertRaises(CommandError) as ctx_app:
                drv._app_status("com.passvault.ios", retry=False)
            self.assertEqual(ctx_app.exception.status, 504)
            self.assertEqual((ctx_app.exception.details or {}).get("operation"), "app-state")

    def test_x86sim_no_read_retry_polling_loops_survive_transient_503(self):
        drv = _make_x86sim()
        transient = CommandError("backend_failed", "transient 503", 503, retryable=True)
        focused_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False,
            "front": ["com.passvault.ios"], "screen": [402, 874],
            "elements": [
                {"ref": "e5", "app": "com.passvault.ios", "pid": 42, "oid": "o1",
                 "role": "textfield", "label": "Email", "value": "hi", "focused": True, "enabled": True,
                 "frame": [10, 100, 300, 44]},
            ],
        }
        # 1. _focused_plain_text with wait_s > 0 survives transient 503 on both _snapshot AND _native_secure_field
        with patch.object(drv, "_snapshot", side_effect=[transient, focused_snap, focused_snap]), \
             patch.object(drv, "_native_secure_field", side_effect=[transient, None]), \
             patch("ios_x86sim.sleep"):
            el = drv._focused_plain_text(wait_s=1.0)
        self.assertEqual(el["ref"], "e5")

        # 2. _move_app survives transient 503 while polling
        app_running = {"id": "com.passvault.ios", "installed": True, "running": True, "pid": 42, "process_ids": [42]}
        bg_snap = {"schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.apple.springboard"], "screen": [402, 874], "elements": []}
        with patch.object(drv, "_app_status", side_effect=[app_running, transient, app_running]), \
             patch.object(drv, "_snapshot", side_effect=[bg_snap, focused_snap, focused_snap]), \
             patch.object(drv, "_run", return_value=""), \
             patch("ios_x86sim.sleep"):
            res = drv._move_app("com.passvault.ios", foreground=True, timeout=5)
        self.assertTrue(res["foreground"])

        # 3. replace_text untargeted focus polling recovers after initial unfocused snapshot + transient 503
        unfocused_snap = {
            **focused_snap,
            "elements": [{**focused_snap["elements"][0], "focused": False}],
        }
        after_snap = {
            **focused_snap,
            "elements": [{**focused_snap["elements"][0], "value": "hello"}],
        }
        with patch.object(drv, "_snapshot", side_effect=[unfocused_snap, transient, focused_snap, transient, after_snap]), \
             patch.object(drv, "_native_focus", return_value={"focused": True, "text_input": True, "kind": "textfield", "value": "hello", "privacy": "plain", "oid": "o1"}), \
             patch.object(drv, "_run", return_value=""), \
             patch("ios_x86sim.sleep"):
            rep = drv.replace_text({"text": "hello"})
        self.assertTrue(rep["verified"])

    def test_x86sim_tap_classify_and_identifierless_remote_picker_verification(self):
        # Tightened " is gone" and multi-line quoted "not found"
        self.assertEqual(_classify_tap_error("Error: com.passvault.ios is gone"), ("tap_app_gone", True))
        self.assertEqual(_classify_tap_error("Error: @e14 is gone\n"), ("tap_app_gone", True))
        self.assertEqual(_classify_tap_error("random socket pipe is gone unexpectedly"), (None, False))
        self.assertEqual(_classify_tap_error('Error: "Save" not found\nhint: check tree'), ("tap_not_found", True))

        # Identifier-less remote picker must reject re-indexed ref with different role/label/bounds
        drv = _make_x86sim()
        node = {
            "id": "e20", "owner_app": "com.apple.DocumentsApp", "accessibility_id": "",
            "role": "button", "label": "Cancel",
            "bounds": {"x": 20, "y": 50, "width": 70, "height": 34},
            "remote": True, "picker_kind": "files", "visible": True, "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}
        snap_err = CommandError(
            "backend_failed", "tap failed", 503,
            details={"operation": "tap", "backend_reason": "tap_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        reindexed_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"],
            "screen": [402, 874],
            "elements": [
                {"ref": "e20", "app": "com.apple.DocumentsApp", "role": "button", "label": "Delete",
                 "frame": [250, 600, 100, 44], "enabled": True},
            ],
        }
        with patch.object(drv, "_run", side_effect=snap_err) as mock_run, \
             patch.object(drv, "_snapshot", return_value=reindexed_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(mock_run.call_count, 1)

    def test_x86sim_double_tap_second_tap_clears_pre_delivery_flag(self):
        drv = _make_x86sim()
        err = CommandError(
            "backend_failed", "tap failed", 503,
            details={"operation": "tap", "backend_reason": "tap_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        with patch.object(drv, "_run", side_effect=["", err]), patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.execute("pointer.double_tap", {"x": 100, "y": 200})
        self.assertFalse(ctx.exception.retryable)
        self.assertIs((ctx.exception.details or {}).get("pre_delivery"), False)

    def test_physical_ios_cancelled_error_cleans_warm_handles_and_http_statuses(self):
        # 1. RemotePhysicalIosDriver._async_native_tap closes _hid on CancelledError
        drv = object.__new__(RemotePhysicalIosDriver)
        drv._loop_thread = None
        drv._native = None
        drv.app_ids = frozenset({"com.example.app"})
        drv.app_installs = {}
        drv.mode = "native"
        drv._xctest_client = None

        with self.assertRaises(CommandError) as ctx_unavail:
            drv.capture()
        self.assertEqual(ctx_unavail.exception.status, 503)

        with self.assertRaises(CommandError) as ctx_allow:
            drv._require_allowed_app("com.evil.app")
        self.assertEqual(ctx_allow.exception.status, 403)

        hid = Mock()
        hid.tap_point = AsyncMock(side_effect=asyncio.CancelledError())
        drv._async_ensure_hid = AsyncMock(return_value=hid)
        drv._async_close_hid = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(drv._async_native_tap(10, 20, viewport=(400, 800), count=1, hold_s=0.05))
        drv._async_close_hid.assert_awaited_once()

        # 2. NativeIos27Session.snapshot_tree closes _remote_ax on CancelledError
        nat = object.__new__(NativeIos27Session)
        nat.rsd = Mock()
        nat._remote_ax = Mock(snapshot_app=AsyncMock(side_effect=asyncio.CancelledError()))
        nat._close_remote_ax = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(nat.snapshot_tree(pid=1, keep_warm=True))
        nat._close_remote_ax.assert_awaited_once()

        # 3. RemoteAXServiceClient._send_ax_request closes client on CancelledError
        axc = object.__new__(RemoteAXServiceClient)
        axc._dtx = Mock(_ctrl_channel=Mock(invoke=AsyncMock(side_effect=asyncio.CancelledError())))
        axc._fatal = []
        axc._queue = asyncio.Queue()
        axc.rpc_timeout_s = 5.0
        axc.close = AsyncMock()
        with patch("ios_native_ax.encode_ax_translator_request", return_value=b"req"):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(axc._send_ax_request(1, {}))
        axc.close.assert_awaited_once()

    def test_ios_axe_double_tap_no_triple_tap_and_dismiss_skips_behind_keyboard_app_button(self):
        drv = object.__new__(ios_axe.AxeSimulator)
        drv.binary = "axe"
        drv._use_serve = True
        drv._serve_proc = None
        drv._serve_failed = False
        drv._last_engine = None
        drv.xctest = None
        drv.viewport = (402, 874)
        drv.mobile = Mock(device="UDID")

        # Tap #1 succeeds via axe serve, Tap #2 returns None -> must NOT fall back to 2-tap axe batch!
        with patch.object(drv, "_axe_serve", side_effect=[{"ok": True}, None]), \
             patch.object(drv, "_axe_oneshot") as mock_oneshot, \
             patch("ios_axe.time.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv._double_tap(100, 200)
        self.assertEqual(ctx.exception.code, "action_outcome_unknown")
        self.assertFalse(ctx.exception.retryable)
        mock_oneshot.assert_not_called()

        # dismiss_keyboard must NOT tap an app button hidden behind the keyboard band
        kb_bounds = {"x": 0, "y": 560, "width": 402, "height": 314}
        app_btn_behind_kb = {
            "id": "app1", "role": "button", "label": "Done", "owner_app": "com.app.main",
            "visible": True, "enabled": True, "bounds": {"x": 150, "y": 780, "width": 80, "height": 44},
        }
        kb_return_key = {
            "id": "kb1", "role": "key", "label": "return", "owner_app": "com.apple.InputUI",
            "visible": True, "enabled": True, "bounds": {"x": 300, "y": 720, "width": 90, "height": 44},
        }
        self.assertFalse(drv._is_keyboard_dismiss_candidate(app_btn_behind_kb, kb_bounds, "done"))
        self.assertTrue(drv._is_keyboard_dismiss_candidate(kb_return_key, kb_bounds, "return"))

        # pointer.scroll lazily refreshes viewport instead of crashing with TypeError
        drv.viewport = None
        with patch.object(drv, "_refresh_viewport", side_effect=lambda: setattr(drv, "viewport", (402, 874)) or (402, 874)), \
             patch.object(drv, "axe") as mock_axe:
            drv.execute("pointer.scroll", {"x": 200, "y": 400, "dx": 0, "dy": -2})
        mock_axe.assert_called_once()

    def test_ios_sim_bridge_and_xctest_close_fds_on_error(self):
        bridge = object.__new__(IosSimulatorSnapshotBridge)
        bridge._sock = None
        fake_stdout = MagicMock()
        fake_proc = Mock(stdout=fake_stdout, stderr=None)
        fake_proc.poll.return_value = None
        fake_proc.terminate.side_effect = OSError("term failed")
        fake_proc.wait.return_value = 0
        bridge._proc = fake_proc
        bridge._socket_path = None
        bridge.stop_process()
        fake_proc.kill.assert_called_once()
        fake_proc.wait.assert_called_once_with(timeout=1.0)
        fake_stdout.close.assert_called_once()

        # XCTestClient non-keep-alive connection closed on invalid Content-Length
        xc = XCTestClient("http://127.0.0.1:8100", token="tok", keep_alive=False)
        fake_conn = Mock()
        fake_resp = Mock()
        fake_resp.getheader.return_value = "not-an-int"
        fake_conn.getresponse.return_value = fake_resp
        with patch.object(xc, "_ensure_conn_locked", return_value=(fake_conn, False)):
            with self.assertRaises(RuntimeError):
                xc._request("GET", "/health")
        fake_conn.close.assert_called_once()


class Issue184AndroidAndRelayAuditTests(unittest.TestCase):
    """#184: Daemon close race, set_text replay, stale preflight, relay revoke/promote/redact, adb_wire, Compose role."""

    def test_daemon_close_blocks_concurrent_restart_and_set_text_append_no_replay(self):
        driver = Mock()
        driver.legacy = Mock(adb=["adb", "-s", "emu-5554"])
        driver.adb = Mock(return_value="")
        daemon = AndroidAccessibilityDaemon(driver)
        daemon.local_port = 45001
        daemon.proc = Mock(poll=Mock(return_value=0), wait=Mock(return_value=0))
        daemon.close()
        self.assertTrue(daemon._closed)
        self.assertFalse(daemon._restart_dead_daemon_locked())
        with self.assertRaises(RuntimeError):
            daemon._send("tree limit=10")

        # Post-send set_text(replace=0) timeout raises CommandError("action_outcome_unknown") and MobileDriver re-raises
        daemon2 = AndroidAccessibilityDaemon(driver)
        daemon2.local_port = 45002
        daemon2._sock = Mock()
        daemon2._wfile = Mock()
        daemon2._rfile = Mock(readline=Mock(side_effect=TimeoutError("read timed out")))
        daemon2._preflight_mutating_socket_locked = Mock()
        daemon2._is_socket_stale = Mock(return_value=False)
        with self.assertRaises(CommandError) as ctx:
            daemon2.set_text("abc", replace=False)
        self.assertEqual(ctx.exception.code, "action_outcome_unknown")
        self.assertEqual(ctx.exception.status, 503)
        self.assertFalse(ctx.exception.retryable)

        md = object.__new__(MobileDriver)
        md.target = "android"
        md.a11y_daemon = Mock(set_text=Mock(side_effect=ctx.exception))
        md.ime = Mock()
        with self.assertRaises(CommandError) as ctx2:
            md._text({"text": "abc", "replace": False})
        self.assertEqual(ctx2.exception.code, "action_outcome_unknown")
        md.ime.execute.assert_not_called()

    def test_preflight_mutating_socket_recovers_after_stale_socket(self):
        driver = Mock()
        daemon = AndroidAccessibilityDaemon(driver)
        daemon.local_port = 45003
        daemon.proc = Mock(poll=Mock(return_value=None))
        daemon._sock = Mock()
        daemon._last_ok_at = time.monotonic()

        def fake_connect(timeout=4.0):
            daemon._sock = Mock()
            daemon._wfile = Mock()
            daemon._rfile = Mock(readline=Mock(return_value=b'{"ok":true}\n'))

        with patch.object(daemon, "_is_socket_stale", return_value=True), \
             patch.object(daemon, "_ensure_adb_forward_locked") as mock_fwd, \
             patch.object(daemon, "_connect", side_effect=fake_connect):
            daemon._preflight_mutating_socket_locked()
        mock_fwd.assert_called_once()

    def test_parse_daemon_tree_compose_checkbox_radio_and_windows_z_order(self):
        payload = {
            "nodes": [
                {"id": "n1", "class": "android.view.View", "package": "com.app", "text": "Accept terms",
                 "checkable": True, "clickable": True, "visible": True,
                 "bounds": {"x": 0, "y": 0, "width": 100, "height": 40}},
                {"id": "n2", "class": "android.view.View", "package": "com.app", "content_desc": "Radio option A",
                 "checkable": True, "clickable": True, "visible": True,
                 "bounds": {"x": 0, "y": 50, "width": 100, "height": 40}},
            ],
        }
        parsed = parse_daemon_tree(payload)
        self.assertEqual([n["role"] for n in parsed["nodes"]], ["checkbox", "radio"])
        self.assertTrue(all(n["visible"] and n["bounds"] is not None for n in parsed["nodes"]))

        md = object.__new__(MobileDriver)
        md._windows_cache = (0.0, None)
        md.a11y_daemon = Mock(windows=Mock(return_value={
            "windows": [
                {"id": "w2", "z_order": 5},
                {"id": "w1", "z_order": 1},
                {"id": "w3", "z_order": 10},
            ],
        }))
        wins = md._android_windows()
        self.assertEqual([w["id"] for w in wins], ["w1", "w2", "w3"])

    def test_adb_wire_interrupted_prevents_cli_replay_and_validates_payload_len(self):
        with self.assertRaises(adb_wire.AdbWireUnavailable):
            adb_wire._send_cmd(Mock(), "x" * 70000)

        # Android.pointer must NOT fall back to CLI when shell_v2 raises AdbWireInterrupted
        and_drv = object.__new__(mobile_mod.Android)
        and_drv.adb = ["adb", "-s", "emu-5554"]
        with patch("adb_wire.shell_v2", side_effect=adb_wire.AdbWireInterrupted("dropped after OKAY")), \
             patch("mobile.subprocess.run") as mock_subproc:
            with self.assertRaises(RuntimeError):
                and_drv.pointer("click", [(50, 60)], 0.1)
        mock_subproc.assert_not_called()

        # MobileDriver.shell() must NOT fall back to CLI for mutating `am broadcast` / TouchInjector `sh -c`
        md = object.__new__(MobileDriver)
        md.legacy = Mock(adb=["adb", "-s", "emu-5554"])
        with patch("adb_wire.shell_v2", side_effect=adb_wire.AdbWireInterrupted("dropped after OKAY")), \
             patch("mobile_driver.subprocess.run") as mock_subproc2:
            with self.assertRaises(RuntimeError):
                md.shell("am", "broadcast", "-a", "uita.text.insert")
            with self.assertRaises(RuntimeError):
                md.shell("sh", "-c", "CLASSPATH=/data/local/tmp/touch.dex app_process / TouchInjector")
        mock_subproc2.assert_not_called()

    def test_relay_client_flushes_data_on_graceful_close_and_closes_socket_on_open_ok_error(self):
        async def _scenario():
            # 1. _open_target_stream closes t_writer when FRAME_OPEN_OK send fails
            client = remote_device.RemoteAdbRelayClient("ws://127.0.0.1:9/ws", token="t", target_port=5555)
            fake_reader = Mock()
            fake_writer = Mock()
            fake_writer.is_closing.return_value = False
            fake_writer.transport = Mock()
            fake_writer.wait_closed = AsyncMock()
            with patch("remote_device.asyncio.open_connection", AsyncMock(return_value=(fake_reader, fake_writer))), \
                 patch.object(client, "_send_frame", AsyncMock(side_effect=ConnectionResetError("ws closed"))):
                with self.assertRaises(ConnectionResetError):
                    await client._open_target_stream(7)
            fake_writer.transport.abort.assert_called_once()
            self.assertNotIn(7, client._streams)

            # 2. Graceful FRAME_CLOSE flushes queued FRAME_DATA before closing target socket
            received = bytearray()

            async def _echo_server(r, w):
                try:
                    data = await r.read()
                    received.extend(data)
                finally:
                    w.close()
                    await w.wait_closed()

            srv = await asyncio.start_server(_echo_server, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            try:
                c2 = remote_device.RemoteAdbRelayClient("ws://127.0.0.1:9/ws", token="t", target_port=port)
                sent_frames = []
                c2._send_frame = AsyncMock(side_effect=lambda ft, sid, p=b"": sent_frames.append((ft, sid)))
                await c2._open_target_stream(1)
                self.assertEqual(sent_frames, [(remote_device.FRAME_OPEN_OK, 1)])
                _, wq, _, w_task = c2._streams[1]
                wq.put_nowait(b"HELLO_ADB_PACKET")
                await c2._close_target_stream(1, graceful=True, notify_peer=False)
                await asyncio.wait_for(w_task, timeout=2.0)
                for _ in range(40):
                    if bytes(received) == b"HELLO_ADB_PACKET":
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(bytes(received), b"HELLO_ADB_PACKET")
            finally:
                srv.close()
                await srv.wait_closed()

        asyncio.run(_scenario())

    def test_relay_broker_revoke_prevents_stale_connected_event_during_promotion(self):
        async def _scenario():
            events = []
            broker = remote_device.RemoteAdbRelayBroker(on_peer_change=events.append)
            w_old = Mock()
            w_old.is_closing.return_value = False
            w_old.transport = Mock()
            w_old.drain = AsyncMock()
            w_old.wait_closed = AsyncMock()
            broker._peer_writer = w_old
            broker._peer_connected_evt.set()
            await broker.revoke("kill_switch")
            self.assertTrue(broker.is_revoked)
            self.assertIsNone(broker._peer_writer)
            self.assertFalse(broker._peer_connected_evt.is_set())

        asyncio.run(_scenario())

    def test_redact_remote_secrets_handles_single_quotes_and_adbkey_b64(self):
        raw_repr = repr({"token": "SECRET_TOK_1", "private_key": "MY_PRIV_KEY", "approval_code": "123456"})
        redacted = remote_device.redact_remote_secrets(raw_repr)
        self.assertNotIn("SECRET_TOK_1", redacted)
        self.assertNotIn("MY_PRIV_KEY", redacted)
        self.assertNotIn("123456", redacted)

        json_bundle = json.dumps({"adbkey_b64": "LS0tLS1CRUdJTi1LRVk=", "adb_known_hosts_b64": "S05PV05IT1NU"})
        redacted_bundle = remote_device.redact_remote_secrets(json_bundle)
        self.assertNotIn("LS0tLS1CRUdJTi1LRVk=", redacted_bundle)
        self.assertNotIn("S05PV05IT1NU", redacted_bundle)

    def test_local_connector_releases_lease_on_open_connection_failure(self):
        store = Mock()
        store.reserve.return_value = {"lease_id": "L1", "fence_token": 7}
        conn = local_connector.LocalDeviceConnector(
            "ws://127.0.0.1:9/uita-connector",
            token="tok",
            device_key="dev-1",
            lock_store=store,
        )
        with patch("local_connector.asyncio.open_connection", side_effect=OSError("refused")):
            with self.assertRaises(OSError):
                asyncio.run(conn.run())
        store.release.assert_called_once_with("dev-1", lease_id="L1", fence_token=7)
        self.assertFalse(conn.artifact_dir.exists())

    def test_device_isolation_own_pid_checks_expected_start_time(self):
        with patch.object(device_isolation, "_own_process_start_time", return_value="START_A"):
            self.assertTrue(device_isolation._is_process_alive(device_isolation.os.getpid(), expected_start_time="START_A"))
            self.assertFalse(device_isolation._is_process_alive(device_isolation.os.getpid(), expected_start_time="START_OLD"))


class Issue185DesktopAndCoreAuditTests(unittest.TestCase):
    """#185: Desktop @eN ref safety, incomplete id/snapshot_id 400s, macOS window_id, Windows close ID, settling, jab_hint."""

    def test_desktop_ref_reconciliation_never_clicks_unrelated_button(self):
        auto = object.__new__(Automation)
        auto.history = SnapshotHistory()
        auto.snapshot = None
        auto.session = Mock(size=(800, 600), target="linux")
        prev_snap = {
            "snapshot_id": "s1",
            "nodes": [
                {"id": "b1", "role": "push button", "name": "Cancel", "text": "Cancel",
                 "visible": True, "enabled": True, "owner_app": "app",
                 "bounds": {"x": 10, "y": 10, "width": 80, "height": 30}},
            ],
            "truncated": False,
        }
        compact = build_compact_snapshot(prev_snap, generation=1, viewport=(800, 600), target="linux", ref_all=True)
        auto.history.record(prev_snap, compact, viewport=(800, 600))
        ref_str = compact["nodes"][0]["ref"]

        # Screen changed to confirmation dialog whose sole push button is "DELETE ALL DATA"
        danger_snap = {
            "snapshot_id": "s2",
            "nodes": [
                {"id": "b99", "role": "push button", "name": "DELETE ALL DATA", "text": "DELETE ALL DATA",
                 "visible": True, "enabled": True, "owner_app": "app",
                 "bounds": {"x": 400, "y": 300, "width": 160, "height": 40}},
            ],
            "truncated": False,
        }
        auto.observe_live_tree = Mock(return_value=danger_snap)
        with self.assertRaises(CommandError) as ctx:
            auto._resolve_target_node({"ref": ref_str}, require_actionable=False)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "stale_snapshot")

        # Fast-path same-ID reuse on ios_x86sim-shaped nodes (label changed, no name/text) must ALSO raise 409!
        auto_ios = object.__new__(Automation)
        auto_ios.history = SnapshotHistory()
        auto_ios.snapshot = None
        auto_ios.session = Mock(size=(402, 874), target="ios")
        prev_ios = {
            "snapshot_id": "is1",
            "nodes": [
                {"id": "e5", "role": "button", "label": "Cancel", "accessibility_id": "", "resource_id": "",
                 "owner_app": "com.passvault.ios", "visible": True, "enabled": True,
                 "bounds": {"x": 10, "y": 10, "width": 80, "height": 30}},
            ],
            "truncated": False,
        }
        compact_ios = build_compact_snapshot(prev_ios, generation=1, viewport=(402, 874), target="ios", ref_all=True)
        auto_ios.history.record(prev_ios, compact_ios, viewport=(402, 874))
        ios_ref = compact_ios["nodes"][0]["ref"]
        reindexed_ios = {
            "snapshot_id": "is2",
            "nodes": [
                {"id": "e5", "role": "button", "label": "DELETE ALL DATA", "accessibility_id": "", "resource_id": "",
                 "owner_app": "com.passvault.ios", "visible": True, "enabled": True,
                 "bounds": {"x": 10, "y": 10, "width": 80, "height": 30}},
            ],
            "truncated": False,
        }
        auto_ios.observe_live_tree = Mock(return_value=reindexed_ios)
        with self.assertRaises(CommandError) as ctx_ios:
            auto_ios._resolve_target_node({"ref": ios_ref}, require_actionable=False)
        self.assertEqual(ctx_ios.exception.status, 409)
        self.assertEqual(ctx_ios.exception.code, "stale_snapshot")

    def test_verify_desktop_text_multiline_crlf_triggers_line_selection_fallback(self):
        auto = object.__new__(Automation)
        auto.session = Mock(target="windows")
        auto.driver = Mock()
        auto._await_field = Mock(side_effect=[("n1", "old\r\nline1\r\nline2"), ("n1", "line1\r\nline2")])
        auto._clear_by_line_selection = Mock()
        res = auto._verify_desktop_text("replace", {"text": "line1\r\nline2"}, {}, ("n1", "old"))
        self.assertEqual(res["text_verification"], "verified")
        auto._clear_by_line_selection.assert_called_once()
        auto.driver.execute.assert_called_once_with("text.insert", {"text": "line1\nline2"})

    def test_incomplete_id_without_snapshot_id_returns_400_for_text_and_scroll_commands(self):
        cmds = {
            "text.insert", "text.replace", "text.clear",
            "element.scroll", "element.scroll_to_start", "element.scroll_to_end",
        }
        cases = (
            ("text.insert", {"text": "hi", "id": "n1"}),
            ("text.replace", {"text": "hi", "id": "n1"}),
            ("text.clear", {"id": "n1"}),
            ("element.scroll", {"direction": "down", "id": "n1"}),
            ("element.scroll_to_start", {"id": "n1"}),
            ("element.scroll_to_end", {"id": "n1"}),
            ("text.insert", {"text": "hi", "snapshot_id": "s1"}),
        )
        for cmd, params in cases:
            with self.subTest(cmd=cmd, params=params):
                with self.assertRaises(CommandError) as ctx:
                    validate_operation({"command": cmd, "params": params}, cmds)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.code, "invalid_arguments")

    def test_desktop_close_window_uses_numeric_hwnd_equality_and_mac_stamps_requested_window_id(self):
        drv = object.__new__(DesktopDriver)
        drv.window_action = Mock()
        drv._ui_windows = Mock(return_value=[{"id": "0x1a04", "blocked": True}])
        drv.WINDOW_CLOSE_WAIT_S = 0.05
        with patch("desktop_driver.time.sleep"):
            res = drv._close_window({"id": "0x00001A04"})
        self.assertFalse(res["closed"])
        self.assertTrue(res["blocked"])

        # MacAccessibility.tree(window_id=...) stamps requested window_id when matched
        ax = MacAccessibility.__new__(MacAccessibility)
        win_obj = object()
        ax.known_windows = {"mac:1234:abcd1234": (1234, win_obj)}
        ax.appkit = None
        ax.cf = None
        ax.objc = Mock(autorelease_pool=MagicMock())
        ax.app = Mock(return_value=object())
        ax.value = Mock(side_effect=lambda el, attr: None)
        ax.string = Mock(side_effect=lambda el, attr, lim: "MyApp" if attr == "AXTitle" else "AXWindow")
        ax.bounds = Mock(return_value={"x": 0, "y": 0, "width": 400, "height": 300})
        ax._can_batch_values = Mock(return_value=False)
        ax._frontmost_readings = Mock(return_value={"pid": 1234, "name": "MyApp"})
        ax._iter_children = Mock(return_value=[])
        tree = ax.tree(window_id="mac:1234:abcd1234", limit=50)
        self.assertTrue(tree["nodes"])
        self.assertEqual(tree["nodes"][0]["window_id"], "mac:1234:abcd1234")

    def test_settling_target_mode_enforces_actionability_when_viewport_is_none(self):
        hidden_snap = {
            "snapshot_id": "s1",
            "nodes": [
                {"id": "n1", "role": "button", "label": "Save", "visible": False, "enabled": True,
                 "bounds": {"x": 10, "y": 10, "width": 80, "height": 30}},
            ],
        }
        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt

        with patch("settling.time.monotonic", side_effect=lambda: now[0]), \
             patch("settling.time.sleep", side_effect=fake_sleep):
            res = settle_ui(
                lambda: hidden_snap,
                mode="target",
                target_selector={"label": "Save"},
                timeout_ms=200,
                viewport=None,
            )
        self.assertFalse(res["settled"])

    def test_capture_tree_preserves_jab_hint_and_toggle_does_not_double_toggle(self):
        auto = object.__new__(Automation)
        auto.driver = Mock()
        auto.driver.execute.return_value = {
            "nodes": [{"id": "n1", "role": "window", "name": "JavaApp", "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}}],
            "jab_hint": "Enable Java Access Bridge with jabswitch -enable",
            "jab": {"enabled": False},
        }
        auto.session = Mock(target="windows", size=(800, 600))
        auto.history = SnapshotHistory()
        auto.snapshot = None
        auto.snapshot_timings = []
        auto._state_lock = threading.RLock()
        auto._batch_tree_cache = None
        auto._batch_tree_cache_key = None
        auto._last_tree_fp = {}
        auto._mark_ui_transition = Mock()
        auto.check_live = Mock()
        snap = auto.capture_tree(format="compact")
        self.assertEqual(snap.get("jab_hint"), "Enable Java Access Bridge with jabswitch -enable")
        self.assertEqual(snap.get("jab"), {"enabled": False})

        # toggle_element must NOT fall through to try_semantic_click when try_semantic_toggle returns {"ok": True} without "source"
        auto2 = object.__new__(Automation)
        auto2.driver = Mock()
        auto2.driver.try_semantic_toggle = Mock(return_value={"ok": True})
        auto2.driver.try_semantic_click = Mock()
        auto2.session = Mock(size=(400, 800))
        auto2.snapshot = None
        auto2.history = Mock()
        auto2.trace = Mock()
        auto2.check_live = Mock()
        auto2._mark_ui_transition = Mock()
        auto2._last_verified_desktop_tree = None
        node_before = {"id": "sw1", "role": "switch", "visible": True, "enabled": True,
                       "bounds": {"x": 10, "y": 10, "width": 40, "height": 20}, "properties": {"checked": False}}
        node_after = {**node_before, "properties": {"checked": True}}
        auto2._resolve_target_node = Mock(return_value=(node_before, {"snapshot_id": "s1", "nodes": [node_before], "truncated": False}))
        auto2._clipped_center = Mock(return_value=(30, 20, (10, 10, 50, 30)))
        auto2.observe_live_tree = Mock(return_value={"snapshot_id": "s2", "nodes": [node_after], "truncated": False})
        with patch("automation.time.sleep"):
            auto2.toggle_element({"selector": {"role": "switch"}})
        auto2.driver.try_semantic_click.assert_not_called()


if __name__ == "__main__":
    unittest.main()
