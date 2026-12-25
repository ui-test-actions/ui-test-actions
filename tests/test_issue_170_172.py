"""Unit tests for Issue #170 (relay hardening) and Issue #172 (CI & workflow hygiene)."""

import asyncio
import base64
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import socket
import time
import unittest
from unittest.mock import patch

import remote_device

ROOT = Path(__file__).resolve().parents[1]


async def _raw_ws_connect_and_auth(ws_host: str, ws_port: int, ws_path: str, token: str):
    """Open a raw RFC 6455 WebSocket connection to the relay broker and send FRAME_AUTH."""
    reader, writer = await asyncio.open_connection(ws_host, ws_port)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET {ws_path} HTTP/1.1\r\n"
        f"Host: {ws_host}:{ws_port}\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        "Sec-WebSocket-Version: 13\r\n\r\n"
    )
    writer.write(req.encode("ascii"))
    await writer.drain()
    resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
    assert b"101 " in resp.split(b"\r\n", 1)[0], f"Unexpected WS response: {resp!r}"
    auth_frame = remote_device.encode_relay_frame(
        remote_device.FRAME_AUTH,
        0,
        json.dumps({"token": token, "device_id": "raw-peer", "model": "TestPhone"}).encode("utf-8"),
    )
    await remote_device._ws_write_frame(writer, 0x02, auth_frame, mask=True)
    opcode, raw = await asyncio.wait_for(remote_device._ws_read_frame(reader, expect_masked=False), timeout=5.0)
    assert opcode == 0x02
    ftype, _sid, _payload = remote_device.decode_relay_frame(raw)
    assert ftype == remote_device.FRAME_AUTH_OK
    return reader, writer


class TestIssue170RelayHardening(unittest.TestCase):
    def test_stalled_stream_is_evicted_without_blocking_healthy_stream_or_ping_or_revoke(self):
        async def _scenario():
            policy = remote_device.RelaySessionPolicy(ttl_seconds=60.0)
            broker = remote_device.RemoteAdbRelayBroker(policy, stream_queue_maxsize=4)
            await broker.start()
            peer_writer = None
            local_w1 = None
            local_w2 = None
            try:
                peer_reader, peer_writer = await _raw_ws_connect_and_auth(
                    broker.ws_host, broker.ws_port, broker.ws_path, policy.token
                )

                # Open local stream 1 (will NOT read -> stalls TCP send buffer + fills queue).
                local_r1, local_w1 = await asyncio.open_connection("127.0.0.1", broker.adb_port)
                sock1 = local_r1._transport.get_extra_info("socket") if hasattr(local_r1, "_transport") else None
                if sock1 is not None:
                    with suppress(OSError):
                        sock1.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)

                # Broker sends FRAME_OPEN(1) to peer.
                _, raw = await asyncio.wait_for(
                    remote_device._ws_read_frame(peer_reader, expect_masked=False), timeout=5.0
                )
                ftype, sid1, _ = remote_device.decode_relay_frame(raw)
                self.assertEqual(ftype, remote_device.FRAME_OPEN)
                await remote_device._ws_write_frame(
                    peer_writer,
                    0x02,
                    remote_device.encode_relay_frame(remote_device.FRAME_OPEN_OK, sid1),
                    mask=True,
                )

                # Open healthy local stream 2.
                local_r2, local_w2 = await asyncio.open_connection("127.0.0.1", broker.adb_port)
                _, raw = await asyncio.wait_for(
                    remote_device._ws_read_frame(peer_reader, expect_masked=False), timeout=5.0
                )
                ftype, sid2, _ = remote_device.decode_relay_frame(raw)
                self.assertEqual(ftype, remote_device.FRAME_OPEN)
                await remote_device._ws_write_frame(
                    peer_writer,
                    0x02,
                    remote_device.encode_relay_frame(remote_device.FRAME_OPEN_OK, sid2),
                    mask=True,
                )

                # Flood stream 1 with 64 KiB chunks until broker evicts ONLY stream 1 via backpressure.
                chunk = b"X" * 65536
                evicted_close_received = False
                for i in range(120):
                    await remote_device._ws_write_frame(
                        peer_writer,
                        0x02,
                        remote_device.encode_relay_frame(remote_device.FRAME_DATA, sid1, chunk),
                        mask=True,
                    )
                    if broker.stats["streams_evicted_backpressure"] >= 1:
                        break
                    if i % 4 == 3:
                        await asyncio.sleep(0.005)

                self.assertGreaterEqual(broker.stats["streams_evicted_backpressure"], 1)

                # Send FRAME_PING and data on healthy stream 2 -> both must respond promptly!
                t0 = time.monotonic()
                await remote_device._ws_write_frame(
                    peer_writer,
                    0x02,
                    remote_device.encode_relay_frame(remote_device.FRAME_PING, 0, b"alive"),
                    mask=True,
                )
                await remote_device._ws_write_frame(
                    peer_writer,
                    0x02,
                    remote_device.encode_relay_frame(remote_device.FRAME_DATA, sid2, b"healthy-payload"),
                    mask=True,
                )

                got_pong = False
                for _ in range(10):
                    _, raw = await asyncio.wait_for(
                        remote_device._ws_read_frame(peer_reader, expect_masked=False), timeout=2.0
                    )
                    ft, sid, pl = remote_device.decode_relay_frame(raw)
                    if ft == remote_device.FRAME_CLOSE and sid == sid1:
                        evicted_close_received = True
                    elif ft == remote_device.FRAME_PONG and pl == b"alive":
                        got_pong = True
                        break
                self.assertTrue(got_pong, "Expected FRAME_PONG without HOL blocking")
                self.assertTrue(evicted_close_received, "Expected broker to send FRAME_CLOSE for evicted stream")
                self.assertLess(time.monotonic() - t0, 2.0)

                # Healthy stream 2 receives its payload completely intact!
                data2 = await asyncio.wait_for(local_r2.readexactly(len(b"healthy-payload")), timeout=2.0)
                self.assertEqual(data2, b"healthy-payload")

                # FRAME_REVOKE is processed immediately and cleanly tears down remaining streams.
                t_rev = time.monotonic()
                await remote_device._ws_write_frame(
                    peer_writer,
                    0x02,
                    remote_device.encode_relay_frame(
                        remote_device.FRAME_REVOKE, 0, json.dumps({"reason": "fast_revoke"}).encode("utf-8")
                    ),
                    mask=True,
                )
                for _ in range(50):
                    if broker.is_revoked:
                        break
                    await asyncio.sleep(0.02)
                self.assertTrue(broker.is_revoked)
                self.assertEqual(broker.stats["revoke_reason"], "fast_revoke")
                self.assertLess(time.monotonic() - t_rev, 1.5)
            finally:
                for w in (local_w1, local_w2, peer_writer):
                    if w is not None:
                        await remote_device._close_stream_writer(w, abort=True)
                await broker.stop()
                self.assertEqual(broker.stats["active_streams"], 0)
                self.assertEqual(len(broker._closing_tasks), 0)

        asyncio.run(_scenario())

    def test_max_pending_auth_connection_limit(self):
        async def _scenario():
            policy = remote_device.RelaySessionPolicy(ttl_seconds=60.0)
            broker = remote_device.RemoteAdbRelayBroker(policy, max_pending_auth=2)
            started = await broker.start()
            idle_writers = []
            try:
                # Hold 2 concurrent unauthenticated sockets open.
                for _ in range(2):
                    _r, w = await asyncio.open_connection(broker.ws_host, broker.ws_port)
                    idle_writers.append(w)

                for _ in range(50):
                    if broker.stats["pending_auth"] == 2:
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(broker.stats["pending_auth"], 2)

                # 3rd concurrent unauthenticated connection must be rejected immediately with 503.
                r3, w3 = await asyncio.open_connection(broker.ws_host, broker.ws_port)
                try:
                    resp = await asyncio.wait_for(r3.read(1024), timeout=2.0)
                    self.assertIn(b"503 Service Unavailable", resp)
                finally:
                    await remote_device._close_stream_writer(w3, abort=True)
                self.assertGreaterEqual(broker.stats["connections_rejected_limit"], 1)

                # Releasing one idle slot allows a legitimate client to authenticate cleanly.
                w_old = idle_writers.pop()
                await remote_device._close_stream_writer(w_old, abort=True)
                for _ in range(50):
                    if broker.stats["pending_auth"] < 2:
                        break
                    await asyncio.sleep(0.01)

                client = remote_device.RemoteAdbRelayClient(
                    started["ws_url"], token=policy.token, target_port=5555, device_id="ok-phone"
                )
                task = asyncio.create_task(client.run())
                try:
                    peer = await broker.wait_for_peer(timeout=3.0)
                    self.assertEqual(peer["device_id"], "ok-phone")
                    await broker.revoke("done")
                    await asyncio.wait_for(task, timeout=3.0)
                finally:
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
            finally:
                for w in idle_writers:
                    await remote_device._close_stream_writer(w, abort=True)
                await broker.stop()

        asyncio.run(_scenario())

    def test_auth_failure_rate_limit_lockout_and_reset_on_valid_auth(self):
        async def _scenario():
            policy = remote_device.RelaySessionPolicy(ttl_seconds=60.0)
            broker = remote_device.RemoteAdbRelayBroker(
                policy,
                max_auth_failures=3,
                auth_lockout_s=0.35,
                auth_failure_delay_s=0.01,
            )
            started = await broker.start()
            try:
                # 3 bad auth attempts reach threshold and activate lockout.
                for _ in range(3):
                    bad = remote_device.RemoteAdbRelayClient(
                        started["ws_url"], token="wrong-token", target_port=5555
                    )
                    with self.assertRaisesRegex(PermissionError, "invalid_token"):
                        await bad.run()

                # 4th attempt during lockout is immediately rejected with auth_rate_limited (even with valid token!).
                blocked = remote_device.RemoteAdbRelayClient(
                    started["ws_url"], token=policy.token, target_port=5555
                )
                with self.assertRaisesRegex(PermissionError, "auth_rate_limited"):
                    await blocked.run()
                self.assertGreaterEqual(broker.stats["auth_rate_limited"], 1)

                # Wait for lockout expiry, then valid auth succeeds and resets failure counter.
                await asyncio.sleep(0.4)
                good = remote_device.RemoteAdbRelayClient(
                    started["ws_url"], token=policy.token, target_port=5555, device_id="recovered"
                )
                task = asyncio.create_task(good.run())
                try:
                    peer = await broker.wait_for_peer(timeout=3.0)
                    self.assertEqual(peer["device_id"], "recovered")

                    # Failure counter was reset: 2 bad attempts must NOT trigger lockout (threshold is 3).
                    for _ in range(2):
                        bad2 = remote_device.RemoteAdbRelayClient(
                            started["ws_url"], token="wrong-again", target_port=5555
                        )
                        with self.assertRaisesRegex(PermissionError, "invalid_token"):
                            await bad2.run()
                    self.assertEqual(broker.stats["auth_rate_limited"], 1)

                    await broker.revoke("cleanup")
                    await asyncio.wait_for(task, timeout=3.0)
                finally:
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
            finally:
                await broker.stop()

        asyncio.run(_scenario())

    def test_client_auto_reconnect_transient_recovery_and_immediate_exit_conditions(self):
        async def _scenario():
            async def echo_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
                try:
                    while data := await reader.read(4096):
                        writer.write(b"ECHO:" + data)
                        await writer.drain()
                finally:
                    await remote_device._close_stream_writer(writer)

            mock_adbd = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
            adbd_port = mock_adbd.sockets[0].getsockname()[1]

            policy = remote_device.RelaySessionPolicy(ttl_seconds=60.0)
            broker = remote_device.RemoteAdbRelayBroker(policy)
            started = await broker.start()
            try:
                # 1. PermissionError must exit immediately WITHOUT retrying even when auto_reconnect=True.
                bad = remote_device.RemoteAdbRelayClient(
                    started["ws_url"],
                    token="bad-token",
                    target_port=adbd_port,
                    auto_reconnect=True,
                    max_reconnect_attempts=4,
                    reconnect_backoff_s=0.02,
                )
                with self.assertRaises(PermissionError):
                    await bad.run()
                self.assertEqual(broker.stats["auth_failures"], 1)
                self.assertEqual(bad.reconnect_count, 0)

                # 2. Transient drop recovers automatically with auto_reconnect=True, then FRAME_REVOKE exits immediately.
                client = remote_device.RemoteAdbRelayClient(
                    started["ws_url"],
                    token=policy.token,
                    target_port=adbd_port,
                    device_id="reconnecting-phone",
                    auto_reconnect=True,
                    max_reconnect_attempts=4,
                    reconnect_backoff_s=0.03,
                )
                task = asyncio.create_task(client.run())
                try:
                    await broker.wait_for_peer(timeout=3.0)

                    async def roundtrip(msg: bytes) -> bytes:
                        r, w = await asyncio.open_connection("127.0.0.1", broker.adb_port)
                        try:
                            w.write(msg)
                            await w.drain()
                            return await asyncio.wait_for(r.readexactly(len(msg) + 5), timeout=3.0)
                        finally:
                            await remote_device._close_stream_writer(w)

                    self.assertEqual(await roundtrip(b"before-drop"), b"ECHO:before-drop")

                    # Forcefully drop the broker's peer socket (EOF, no FRAME_REVOKE) to simulate transient network drop.
                    old_peer = broker._peer_writer
                    self.assertIsNotNone(old_peer)
                    await remote_device._close_stream_writer(old_peer, abort=True)

                    # Wait for client to automatically reconnect.
                    for _ in range(100):
                        if client.reconnect_count >= 1 and broker.peer_connected:
                            break
                        await asyncio.sleep(0.02)
                    self.assertGreaterEqual(client.reconnect_count, 1)
                    self.assertTrue(broker.peer_connected)
                    self.assertEqual(await roundtrip(b"after-drop"), b"ECHO:after-drop")

                    # FRAME_REVOKE must stop client immediately without further reconnects.
                    prior_reconnects = client.reconnect_count
                    await broker.revoke("operator_revoked")
                    await asyncio.wait_for(task, timeout=3.0)
                    self.assertIsNotNone(client.revoked_reason)
                    self.assertIn("operator_revoked", client.revoked_reason)
                    self.assertEqual(client.reconnect_count, prior_reconnects)
                finally:
                    if not task.done():
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
            finally:
                await broker.stop()
                mock_adbd.close()
                await mock_adbd.wait_closed()

            # 3. Exhausting max_reconnect_attempts on unreachable server stops cleanly with OSError.
            # Patch open_connection to fail immediately so Windows TCP's 2s loopback SYN-retry timer
            # does not skew the deterministic backoff / stop-event timing assertions.
            dead_port = broker.ws_port
            unreachable = remote_device.RemoteAdbRelayClient(
                f"ws://127.0.0.1:{dead_port}/uita-relay",
                token=policy.token,
                target_port=5555,
                auto_reconnect=True,
                max_reconnect_attempts=2,
                reconnect_backoff_s=0.01,
            )
            attempts = 0

            async def _refused_open_connection(*_args, **_kwargs):
                nonlocal attempts
                attempts += 1
                raise ConnectionRefusedError("unreachable relay")

            with patch.object(remote_device.asyncio, "open_connection", side_effect=_refused_open_connection):
                with self.assertRaises(OSError):
                    await unreachable.run()
                self.assertEqual(attempts, 3)  # 1 initial + 2 reconnect attempts

                # 4. Setting _stop_evt during backoff exits immediately without waiting full 10s backoff.
                stopper = remote_device.RemoteAdbRelayClient(
                    f"ws://127.0.0.1:{dead_port}/uita-relay",
                    token=policy.token,
                    target_port=5555,
                    auto_reconnect=True,
                    max_reconnect_attempts=5,
                    reconnect_backoff_s=10.0,
                )
                t0 = time.monotonic()
                stop_task = asyncio.create_task(stopper.run())
                await asyncio.sleep(0.05)
                stopper._stop_evt.set()
                await asyncio.wait_for(stop_task, timeout=2.0)
                self.assertLess(time.monotonic() - t0, 2.0)

        asyncio.run(_scenario())


class TestIssue172WorkflowHygiene(unittest.TestCase):
    def test_tests_yml_enforces_resource_warning_ts_tests_and_lazy_jab(self):
        text = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn("PYTHONPATH: tests", text)
        self.assertIn("python -W error::ResourceWarning -m unittest discover -s tests -v", text)
        self.assertIn("node --check sdk/typescript/index.ts", text)
        self.assertIn("node --test sdk/typescript/index.test.ts", text)
        # Lazy JAB check: drv.jab must be asserted None right after DesktopDriver(None, 'windows'),
        # NOT asserted non-None before drv.tree() encounters the JVM window.
        init_idx = text.index("drv = DesktopDriver(None, 'windows')")
        tree_idx = text.index("tree = drv.tree({'limit': 200})", init_idx)
        between = text[init_idx:tree_idx]
        self.assertIn("assert drv.jab is None", between)
        self.assertNotIn("assert drv.jab is not None", between)

    def test_linux_android_regressions_workflow_is_macos_free_and_covers_windows_jab_and_sdk(self):
        text = (ROOT / ".github" / "workflows" / "linux-android-regressions.yml").read_text(encoding="utf-8")
        self.assertNotIn("macos-", text, "Paid macos-* runners must never be added to linux-android-regressions.yml")
        self.assertIn("'sdk/**'", text)
        self.assertIn("'.github/workflows/tests.yml'", text)
        self.assertIn("node --test sdk/typescript/index.test.ts", text)
        self.assertIn("ResourceWarning|Exception ignored", text)
        self.assertIn("windows-desktop-jab:", text)
        self.assertIn("runs-on: windows-2025", text)
        self.assertIn("assert drv.jab is None", text)

    def test_live_view_workflows_have_pull_request_triggers_and_android_paths(self):
        x86_text = (ROOT / ".github" / "workflows" / "live-view-x86sim.yml").read_text(encoding="utf-8")
        self.assertIn("push:", x86_text)
        self.assertIn("pull_request:", x86_text)
        self.assertIn("runs-on: ubuntu-24.04", x86_text)
        self.assertNotIn("macos-", x86_text)

        android_text = (ROOT / ".github" / "workflows" / "live-view-android.yml").read_text(encoding="utf-8")
        self.assertIn("push:", android_text)
        self.assertIn("pull_request:", android_text)
        self.assertIn("ubuntu-24.04", android_text)
        self.assertNotIn("macos-", android_text)
        push_block, pr_block = android_text.split("pull_request:", 1)
        for required_path in ("mobile_driver.py", "adb_wire.py", "mobile_a11y/**"):
            self.assertIn(required_path, push_block)
            self.assertIn(required_path, pr_block)


if __name__ == "__main__":
    unittest.main()
