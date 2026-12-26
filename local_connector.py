"""Architecture E Local Machine Connector (`uita-connect`) for physical Android & iOS devices.

Optional workstation-assisted fallback when direct PC-free connectivity is not desired or
not applicable (for example: USB-attached iPhone using local Xcode `devicectl` /
`xcodebuild test-without-building`, or corporate networks that block VPN overlays on phones).

Features:
- Connects outbound over RFC 6455 WSS (`wss://`) to a remote GitHub Actions runner's
  `LocalConnectorBroker` — zero port forwarding or inbound firewall rules required.
- Streams `.apk`/`.aab`/`.ipa` artifacts in integrity-verified SHA-256 chunks via
  `RemoteArtifactTransfer` to an ephemeral directory, then installs & launches locally.
- Integrates with `DeviceLockStore` (`device_isolation.py`) for exclusive device locking
  and Human Takeover / instant kill-switch revocation.
- Routes `/v1/` and `/v2/` UI automation requests to the locally bound session server
  without exposing the local workstation on any public interface.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import suppress
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from device_isolation import DeviceLockStore, IsolationError
from physical_devices import discover_all_devices
from remote_device import (
    DEFAULT_SESSION_TTL_S,
    MAX_RELAY_FRAME_PAYLOAD,
    RelaySessionPolicy,
    RemoteArtifactTransfer,
    WS_GUID,
    _ws_read_frame,
    _ws_write_frame,
    decode_relay_frame,
    encode_relay_frame,
    redact_remote_secrets,
)

# Control frame types for Architecture E (distinct high-nibble range 0x20-0x2F)
CTRL_AUTH = 0x21
CTRL_AUTH_OK = 0x22
CTRL_AUTH_DENY = 0x23
CTRL_RPC_REQ = 0x24
CTRL_RPC_RESP = 0x25
CTRL_ARTIFACT_META = 0x26
CTRL_ARTIFACT_CHUNK = 0x27
CTRL_ARTIFACT_DONE = 0x28
CTRL_REVOKE = 0x29


class LocalConnectorBroker:
    """Runner-side WSS broker for Architecture E workstation connectors (`uita-connect`)."""

    def __init__(
        self,
        policy: RelaySessionPolicy | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        ws_path: str = "/uita-connector",
    ):
        self.policy = policy or RelaySessionPolicy()
        self.host = host
        self.port = port
        self.ws_path = ws_path
        self._server: asyncio.AbstractServer | None = None
        self._peer_writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._connected_evt = asyncio.Event()
        self._pending_rpcs: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_rpc_id = 1
        self._revoked = False
        self._revoke_reason: str | None = None
        self.peer_info: dict[str, Any] = {}

    async def start(self) -> dict[str, Any]:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return {
            "session_id": self.policy.session_id,
            "ws_url": f"ws://{self.host}:{self.port}{self.ws_path}",
            "ttl_seconds": self.policy.ttl_seconds,
        }

    async def wait_for_connector(self, timeout: float = 120.0) -> dict[str, Any]:
        rem = min(timeout, self.policy.remaining_seconds())
        if rem <= 0:
            raise TimeoutError("Connector session expired before local workstation attached.")
        await asyncio.wait_for(self._connected_evt.wait(), timeout=rem)
        return dict(self.peer_info)

    async def call_rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 60.0) -> dict[str, Any]:
        writer = self._peer_writer
        if writer is None or writer.is_closing() or self._revoked:
            raise ConnectionError("No active local connector attached.")
        if self.policy.is_expired():
            await self.revoke("ttl_expired")
            raise TimeoutError("Connector session TTL expired.")
        rpc_id = self._next_rpc_id
        self._next_rpc_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[rpc_id] = fut
        body = json.dumps({"method": method, "params": params or {}}).encode("utf-8")
        try:
            await self._send_frame(writer, CTRL_RPC_REQ, rpc_id, body)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_rpcs.pop(rpc_id, None)

    async def stream_artifact(self, artifact_path: str | Path, *, chunk_size: int = 128 * 1024) -> dict[str, Any]:
        """Stream an `.apk`/`.aab`/`.ipa` to the local connector with per-chunk + full SHA-256 verification."""
        writer = self._peer_writer
        if writer is None or writer.is_closing() or self._revoked:
            raise ConnectionError("No active local connector attached.")
        manifest = RemoteArtifactTransfer.compute_manifest(artifact_path, chunk_size=min(chunk_size, MAX_RELAY_FRAME_PAYLOAD - 4096))
        transfer_id = self._next_rpc_id
        self._next_rpc_id += 1
        loop = asyncio.get_running_loop()
        done_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[transfer_id] = done_fut
        try:
            await self._send_frame(writer, CTRL_ARTIFACT_META, transfer_id, json.dumps(manifest).encode("utf-8"))
            for chunk in RemoteArtifactTransfer.iter_chunks(artifact_path, chunk_size=manifest["chunk_size"]):
                header = json.dumps({"offset": chunk["offset"], "sha256": chunk["sha256"]}).encode("utf-8")
                packet = len(header).to_bytes(2, "big") + header + chunk["data"]
                await self._send_frame(writer, CTRL_ARTIFACT_CHUNK, transfer_id, packet)
            await self._send_frame(writer, CTRL_ARTIFACT_DONE, transfer_id, b"{}")
            return await asyncio.wait_for(done_fut, timeout=180.0)
        finally:
            self._pending_rpcs.pop(transfer_id, None)

    async def revoke(self, reason: str = "revoked_by_runner") -> None:
        self._revoked = True
        self._revoke_reason = reason
        writer = self._peer_writer
        if writer is not None and not writer.is_closing():
            with suppress(OSError, ConnectionError):
                await self._send_frame(writer, CTRL_REVOKE, 0, json.dumps({"reason": reason}).encode("utf-8"))
            writer.close()
        self._peer_writer = None
        self._connected_evt.clear()
        for fut in list(self._pending_rpcs.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(f"Connector revoked: {reason}"))
        self._pending_rpcs.clear()

    async def stop(self) -> None:
        await self.revoke("broker_stopped")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _send_frame(self, writer: asyncio.StreamWriter, frame_type: int, rpc_id: int, payload: bytes) -> None:
        frame = encode_relay_frame(frame_type, rpc_id, payload)
        async with self._write_lock:
            await _ws_write_frame(writer, 0x02, frame, mask=False)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            req = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except (asyncio.IncompleteReadError, TimeoutError, OSError):
            writer.close()
            return
        lines = req.decode("latin-1", errors="replace").split("\r\n")
        req_path = lines[0].split(" ", 2)[1].split("?", 1)[0] if lines and lines[0].startswith("GET ") else ""
        if req_path != self.ws_path:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        headers = {k.strip().lower(): v.strip() for line in lines[1:] if ":" in line for k, v in [line.split(":", 1)]}
        ws_key = headers.get("sec-websocket-key", "")
        if headers.get("upgrade", "").lower() != "websocket" or not ws_key:
            writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()

        try:
            opcode, raw = await asyncio.wait_for(_ws_read_frame(reader, expect_masked=True), timeout=10.0)
            if opcode != 0x02:
                raise ValueError("Expected binary auth frame.")
            ftype, _rid, payload = decode_relay_frame(raw)
            if ftype != CTRL_AUTH:
                raise ValueError("Expected CTRL_AUTH.")
            auth_doc = json.loads(payload.decode("utf-8"))
        except Exception:
            with suppress(OSError):
                await self._send_frame(writer, CTRL_AUTH_DENY, 0, b'{"error":"invalid_auth"}')
            writer.close()
            return

        ok, reason = self.policy.verify_auth(auth_doc if isinstance(auth_doc, dict) else {})
        if not ok or self._revoked:
            with suppress(OSError):
                await self._send_frame(writer, CTRL_AUTH_DENY, 0, json.dumps({"error": reason}).encode("utf-8"))
            writer.close()
            return

        self._peer_writer = writer
        self.peer_info = {
            "host_name": str(auth_doc.get("host_name") or ""),
            "os": str(auth_doc.get("os") or ""),
            "devices": auth_doc.get("devices") if isinstance(auth_doc.get("devices"), list) else [],
            "connected_at": time.time(),
        }
        await self._send_frame(writer, CTRL_AUTH_OK, 0, json.dumps({"session_id": self.policy.session_id}).encode("utf-8"))
        self._connected_evt.set()

        try:
            while not self._revoked and not self.policy.is_expired():
                opcode, raw = await asyncio.wait_for(_ws_read_frame(reader, expect_masked=True), timeout=60.0)
                if opcode == 0x08:
                    break
                if opcode != 0x02:
                    continue
                ftype, rpc_id, payload = decode_relay_frame(raw)
                if ftype == CTRL_REVOKE:
                    self._revoked = True
                    self._revoke_reason = payload.decode("utf-8", errors="replace")
                    break
                if ftype == CTRL_RPC_RESP:
                    fut = self._pending_rpcs.get(rpc_id)
                    if fut and not fut.done():
                        fut.set_result(json.loads(payload.decode("utf-8")))
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, ValueError, OSError):
            pass
        finally:
            if self._peer_writer is writer:
                self._peer_writer = None
                self._connected_evt.clear()
            for fut in list(self._pending_rpcs.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("Local connector disconnected."))
            self._pending_rpcs.clear()
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()


class LocalDeviceConnector:
    """Workstation-side Architecture E connector bridging locally attached physical devices to CI."""

    def __init__(
        self,
        ws_url: str,
        *,
        token: str,
        device_key: str = "local-device",
        lock_store: DeviceLockStore | None = None,
        rpc_handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
        artifact_dir: Path | None = None,
        approval_code: str | None = None,
    ):
        self.ws_url = ws_url
        self.token = token
        self.device_key = device_key
        self.lock_store = lock_store or DeviceLockStore()
        self._rpc_handler = rpc_handler
        self._owns_artifact_dir = artifact_dir is None
        self.artifact_dir = Path(artifact_dir) if artifact_dir else Path(tempfile.mkdtemp(prefix="uita-connector-artifacts-"))
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.approval_code = approval_code
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._stop_evt = asyncio.Event()
        self._active_transfers: dict[int, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
        self.received_artifacts: list[Path] = []
        self.revoked_reason: str | None = None
        self._lease: dict[str, Any] | None = None

    async def _send_frame(self, frame_type: int, rpc_id: int, payload: bytes) -> None:
        if self._writer is None:
            return
        frame = encode_relay_frame(frame_type, rpc_id, payload)
        async with self._write_lock:
            await _ws_write_frame(self._writer, 0x02, frame, mask=True)

    def _default_rpc_dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        # Enforce Human Takeover & exclusive device lock before any device mutation.
        if self._lease:
            with self.lock_store.guard_mutation(
                self.device_key,
                lease_id=self._lease["lease_id"],
                fence_token=self._lease["fence_token"],
                op_id=method,
            ):
                if method == "devices.list":
                    return {"ok": True, "devices": discover_all_devices(probe=False)}
                if method == "takeover.status":
                    return {"ok": True, "status": self.lock_store.inspect(self.device_key)}
                if method == "ping":
                    return {"ok": True, "ts": time.time(), "device_key": self.device_key}
                return {"ok": False, "error": f"Unsupported local connector RPC method: {method}"}
        return {"ok": False, "error": "device_not_leased"}

    async def revoke_and_stop(self, reason: str = "local_user_revoked") -> None:
        self.revoked_reason = reason
        self._stop_evt.set()
        if self._writer is not None and not self._writer.is_closing():
            with suppress(OSError, ConnectionError):
                await self._send_frame(CTRL_REVOKE, 0, json.dumps({"reason": reason}).encode("utf-8"))
            self._writer.close()

    async def run(self) -> None:
        # Acquire exclusive local device lock (raises if Human Takeover is active or another CI job owns it).
        owner_id = f"uita-connector-{secrets.token_hex(4)}"
        self._lease = self.lock_store.reserve(
            self.device_key,
            agent_id=owner_id,
            ttl_ms=int(DEFAULT_SESSION_TTL_S * 1000),
        )
        writer: asyncio.StreamWriter | None = None
        try:
            parsed = urlsplit(self.ws_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if parsed.scheme == "wss" else 80)
            path = parsed.path or "/uita-connector"
            ssl_ctx = True if parsed.scheme == "wss" else None
            reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
            self._writer = writer
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            writer.write(
                (
                    f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            if b"101 " not in resp.split(b"\r\n", 1)[0]:
                raise ConnectionError("Connector WebSocket upgrade rejected.")

            auth = {
                "token": self.token,
                "device_id": self.device_key,
                "host_name": os.uname().nodename if hasattr(os, "uname") else "workstation",
                "os": os.name,
                "devices": [self.device_key],
            }
            if self.approval_code is not None:
                auth["approval_code"] = self.approval_code
            await self._send_frame(CTRL_AUTH, 0, json.dumps(auth).encode("utf-8"))

            opcode, raw = await asyncio.wait_for(_ws_read_frame(reader, expect_masked=False), timeout=10.0)
            ftype, _rid, payload = decode_relay_frame(raw)
            if opcode != 0x02 or ftype != CTRL_AUTH_OK:
                raise PermissionError(f"Local connector auth failed: {payload.decode('utf-8', 'replace')}")

            while not self._stop_evt.is_set():
                opcode, raw = await _ws_read_frame(reader, expect_masked=False)
                if opcode == 0x08:
                    break
                if opcode != 0x02:
                    continue
                ftype, rpc_id, payload = decode_relay_frame(raw)
                if ftype == CTRL_REVOKE:
                    self.revoked_reason = payload.decode("utf-8", "replace")
                    break
                if ftype == CTRL_RPC_REQ:
                    req = json.loads(payload.decode("utf-8"))
                    method = str(req.get("method") or "")
                    params = req.get("params") if isinstance(req.get("params"), dict) else {}
                    try:
                        handler = self._rpc_handler or self._default_rpc_dispatch
                        result = handler(method, params)
                    except IsolationError as exc:
                        result = {"ok": False, "error": exc.code, "message": str(exc)}
                    except Exception as exc:
                        result = {"ok": False, "error": redact_remote_secrets(str(exc))}
                    await self._send_frame(CTRL_RPC_RESP, rpc_id, json.dumps(result).encode("utf-8"))
                elif ftype == CTRL_ARTIFACT_META:
                    manifest = json.loads(payload.decode("utf-8"))
                    self._active_transfers[rpc_id] = (manifest, [])
                elif ftype == CTRL_ARTIFACT_CHUNK:
                    entry = self._active_transfers.get(rpc_id)
                    if entry is not None and len(payload) >= 2:
                        hdr_len = int.from_bytes(payload[:2], "big")
                        hdr = json.loads(payload[2:2 + hdr_len].decode("utf-8"))
                        data = payload[2 + hdr_len:]
                        entry[1].append({"offset": hdr["offset"], "sha256": hdr["sha256"], "data": data})
                elif ftype == CTRL_ARTIFACT_DONE:
                    entry = self._active_transfers.pop(rpc_id, None)
                    if entry is None:
                        resp_doc = {"ok": False, "error": "unknown_transfer"}
                    else:
                        manifest, chunks = entry
                        try:
                            saved = RemoteArtifactTransfer.receive_chunks(self.artifact_dir, manifest, chunks)
                            self.received_artifacts.append(saved)
                            resp_doc = {
                                "ok": True,
                                "filename": saved.name,
                                "path": str(saved),
                                "sha256": manifest["sha256"],
                                "size_bytes": manifest["size_bytes"],
                            }
                        except Exception as exc:
                            resp_doc = {"ok": False, "error": redact_remote_secrets(str(exc))}
                    await self._send_frame(CTRL_RPC_RESP, rpc_id, json.dumps(resp_doc).encode("utf-8"))
        finally:
            if self._lease:
                with suppress(Exception):
                    self.lock_store.release(
                        self.device_key,
                        lease_id=self._lease["lease_id"],
                        fence_token=self._lease["fence_token"],
                    )
                self._lease = None
            if writer is not None:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
            self._writer = None
            if self._owns_artifact_dir:
                shutil.rmtree(self.artifact_dir, ignore_errors=True)


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="local_connector.py",
        description="ui-test-actions Architecture E local workstation device connector (`uita-connect`).",
    )
    parser.add_argument("--ws-url", required=True, help="Runner WebSocket URL (wss://.../uita-connector)")
    parser.add_argument("--token-env", default="UITA_CONNECTOR_TOKEN", help="Env var holding the session token")
    parser.add_argument("--device-key", default="local-device", help="Device serial/UDID to lock locally")
    parser.add_argument("--approval-code", default=None, help="Optional 6-digit approval code")
    args = parser.parse_args(argv)
    token = os.environ.get(args.token_env, "")
    if not token:
        print(f"Missing connector token in environment variable {args.token_env}", file=os.sys.stderr)
        return 2
    connector = LocalDeviceConnector(
        args.ws_url,
        token=token,
        device_key=args.device_key,
        approval_code=args.approval_code,
    )
    asyncio.run(connector.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
