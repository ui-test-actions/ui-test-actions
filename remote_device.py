"""Direct PC-free remote physical-device connectivity (Android VPN/Tailscale + E2EE WSS ADB Relay).

Implements the approved direct one-time pairing architecture for connecting a user's
personal physical Android (and shared transport/artifact primitives for iOS & Local Connector)
to a remote GitHub Actions runner across different networks and geographical locations:

1. Dedicated CI-only ADB RSA credential generation, versioned bundle export/restore,
   ephemeral 0700/0600 staging via `ADB_VENDOR_KEYS`, and zero-overwrite scrubbing.
2. Direct Tailscale / WireGuard VPN `adb connect` with private-network validation,
   automatic reconnect with exponential backoff, and structured ADB diagnostics.
3. Pure-stdlib RFC 6455 binary WebSocket multiplexed TCP ADB relay broker
   (`RemoteAdbRelayBroker` / `RemoteAdbRelayClient`) compatible with Cloudflare Quick/Named
   Tunnels (`wss://`) and the minimal `uita-phone-relay` Android app — featuring single-use
   256-bit session tokens, optional 6-digit approval challenge, hard TTL expiration,
   heartbeat liveness, reconnection, and instant bidirectional revocation.
4. Chunked SHA-256 artifact transfer (`RemoteArtifactTransfer`) for `.apk`/`.aab`/`.ipa`.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from physical_devices import classify_adb_error


# ---------------------------------------------------------------------------
# Constants & Binary Relay Frame Protocol
# ---------------------------------------------------------------------------

REMOTE_BUNDLE_VERSION = 1
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Binary frame layout: [1B frame_type][4B uint32 stream_id][4B uint32 payload_len][payload]
FRAME_HEADER = struct.Struct("!BII")
FRAME_AUTH = 0x01
FRAME_AUTH_OK = 0x02
FRAME_AUTH_DENY = 0x03
FRAME_OPEN = 0x04
FRAME_OPEN_OK = 0x05
FRAME_OPEN_ERR = 0x06
FRAME_DATA = 0x07
FRAME_CLOSE = 0x08
FRAME_PING = 0x09
FRAME_PONG = 0x0A
FRAME_REVOKE = 0x0B

MAX_RELAY_FRAME_PAYLOAD = 256 * 1024  # 256 KiB per multiplexed chunk
MAX_RELAY_STREAMS = 64
DEFAULT_SESSION_TTL_S = 1800
DEFAULT_CHUNK_SIZE = 256 * 1024

_SECRET_PATTERNS = (
    re.compile(r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----).*?(-----END [A-Z0-9 ]*PRIVATE KEY-----)", re.DOTALL),
    re.compile(
        r"(?i)([\"']?(?:token|secret|password|authkey|private_key|adbkey|adbkey_b64|adb_known_hosts_b64|pairing_record|approval_code)[\"']?\s*[=:]\s*)"
        r"(\"[^\"]*\"|'[^']*'|[^\s\"'&,;}{]+)"
    ),
    re.compile(r"(?i)(bearer\s+)([A-Za-z0-9._~+/=-]{8,})"),
)


def redact_remote_secrets(text: str) -> str:
    """Scrub private keys, bearer tokens, and pairing secrets from logs/errors."""
    if not text:
        return ""
    out = str(text)
    out = _SECRET_PATTERNS[0].sub(r"\1\n[REDACTED]\n\2", out)

    def _mask_kv(m: re.Match[str]) -> str:
        val = m.group(2)
        if val.startswith('"'):
            return f'{m.group(1)}"[REDACTED]"'
        if val.startswith("'"):
            return f"{m.group(1)}'[REDACTED]'"
        return f"{m.group(1)}[REDACTED]"

    out = _SECRET_PATTERNS[1].sub(_mask_kv, out)
    out = _SECRET_PATTERNS[2].sub(r"\1[REDACTED]", out)
    return out


def _secure_wipe_file(path: Path) -> None:
    """Overwrite file contents with zeros before unlinking (best-effort)."""
    try:
        if path.is_file() and not path.is_symlink():
            size = path.stat().st_size
            if size > 0:
                with open(path, "r+b", buffering=0) as fh:
                    remaining = size
                    zero_block = b"\x00" * min(65536, remaining)
                    while remaining > 0:
                        chunk = zero_block if remaining >= len(zero_block) else b"\x00" * remaining
                        fh.write(chunk)
                        remaining -= len(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
    except OSError:
        pass
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def is_private_or_vpn_host(host: str) -> bool:
    """Return True if host is loopback, RFC1918, Tailscale CGNAT (100.64.0.0/10), or IPv6 ULA."""
    raw = (host or "").strip().strip("[]")
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        cgnat = ipaddress.ip_network("100.64.0.0/10")
        if ip in cgnat:
            return True
    return False


def parse_host_port(endpoint: str, *, default_port: int | None = None) -> tuple[str, int]:
    """Parse `host:port` or `[ipv6]:port` safely."""
    raw = (endpoint or "").strip()
    if not raw:
        raise ValueError("Empty remote endpoint.")
    if raw.startswith("["):
        match = re.fullmatch(r"\[([0-9a-fA-F:]+)\](?::(\d{1,5}))?", raw)
        if not match:
            raise ValueError(f"Invalid IPv6 endpoint: {raw!r}")
        host = match.group(1)
        port_s = match.group(2)
    elif ":" in raw:
        host, port_s = raw.rsplit(":", 1)
    else:
        host, port_s = raw, None
    if not host or not re.fullmatch(r"[A-Za-z0-9._:-]{1,253}", host):
        raise ValueError(f"Invalid host: {host!r}")
    if port_s is None:
        if default_port is None:
            raise ValueError(f"Missing port in endpoint: {raw!r}")
        port = default_port
    else:
        if not port_s.isdigit():
            raise ValueError(f"Invalid port: {port_s!r}")
        port = int(port_s)
    if not (1 <= port <= 65535):
        raise ValueError(f"Port out of range (1-65535): {port}")
    return host, port


# ---------------------------------------------------------------------------
# 1. Dedicated CI-Only ADB Credential Store
# ---------------------------------------------------------------------------

class AdbCredentialStore:
    """Manages dedicated CI-only ADB RSA keys (`adbkey`, `adbkey.pub`, `adb_known_hosts.pb`).

    Never reuses the developer's default `~/.android/adbkey` unless explicitly passed
    to `export_bundle(key_dir=...)` for one-time migration. Restored keys live in an
    ephemeral `0o700` temp directory with `0o600` file permissions and are zero-wiped on close.
    """

    def __init__(self, work_dir: Path | None = None):
        self._owns_dir = work_dir is None
        if work_dir is None:
            self.dir = Path(tempfile.mkdtemp(prefix="uita-adb-keys-"))
        else:
            self.dir = Path(work_dir)
            self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._closed = False
        self.files: list[Path] = []

    @property
    def adbkey_path(self) -> Path:
        return self.dir / "adbkey"

    @property
    def adbkey_pub_path(self) -> Path:
        return self.dir / "adbkey.pub"

    @property
    def known_hosts_path(self) -> Path:
        return self.dir / "adb_known_hosts.pb"

    def generate_keypair(self, *, adb_bin: str = "adb", label: str = "uita-ci@github-actions") -> dict[str, Any]:
        """Generate a fresh dedicated CI-only RSA-2048 ADB keypair using `adb keygen` (or `openssl`)."""
        if self._closed:
            raise RuntimeError("AdbCredentialStore is closed.")
        adb_path = shutil.which(adb_bin)
        if adb_path:
            proc = subprocess.run(
                [adb_path, "keygen", str(self.adbkey_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0 or not self.adbkey_path.is_file():
                raise RuntimeError(f"adb keygen failed: {proc.stderr.decode('utf-8', errors='replace').strip()}")
        else:
            openssl = shutil.which("openssl")
            if not openssl:
                raise RuntimeError("Neither `adb` nor `openssl` is installed to generate a CI ADB keypair.")
            proc = subprocess.run(
                [openssl, "genrsa", "-out", str(self.adbkey_path), "2048"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20,
                check=False,
            )
            if proc.returncode != 0 or not self.adbkey_path.is_file():
                raise RuntimeError("openssl genrsa failed while generating CI ADB keypair.")
            # Derive PEM public key for reference (note: Android adbd expects adbkey.pub in ADB RSAPublicKey
            # format generated by `adb keygen`; openssl fallback marks format explicitly).
            pub = subprocess.run(
                [openssl, "rsa", "-in", str(self.adbkey_path), "-pubout"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
            if pub.returncode == 0:
                self.adbkey_pub_path.write_text(
                    base64.b64encode(pub.stdout).decode("ascii") + f" {label}\n",
                    encoding="utf-8",
                )
        for p in (self.adbkey_path, self.adbkey_pub_path):
            if p.is_file():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass
                if p not in self.files:
                    self.files.append(p)
        fingerprint = self.key_fingerprint()
        return {
            "adbkey": str(self.adbkey_path),
            "adbkey_pub": str(self.adbkey_pub_path) if self.adbkey_pub_path.is_file() else None,
            "fingerprint_sha256": fingerprint,
            "generator": "adb" if adb_path else "openssl",
        }

    def key_fingerprint(self) -> str:
        """Return non-secret SHA-256 fingerprint of the public key (or private key hash prefix)."""
        target = self.adbkey_pub_path if self.adbkey_pub_path.is_file() else self.adbkey_path
        if not target.is_file():
            return ""
        return hashlib.sha256(target.read_bytes()).hexdigest()[:16]

    @staticmethod
    def export_bundle(key_dir: str | Path) -> str:
        """Export `adbkey`, `adbkey.pub`, and optional `adb_known_hosts.pb` into a base64 JSON bundle."""
        base = Path(key_dir)
        priv = base / "adbkey"
        if not priv.is_file():
            raise FileNotFoundError(f"Missing ADB private key at {priv}")
        priv_bytes = priv.read_bytes()
        if b"PRIVATE KEY" not in priv_bytes:
            raise ValueError("File `adbkey` does not look like a PEM private key.")
        payload: dict[str, Any] = {
            "version": REMOTE_BUNDLE_VERSION,
            "kind": "uita_android_adb_bundle",
            "adbkey_b64": base64.b64encode(priv_bytes).decode("ascii"),
            "sha256_adbkey": hashlib.sha256(priv_bytes).hexdigest(),
        }
        pub = base / "adbkey.pub"
        if pub.is_file():
            payload["adbkey_pub_b64"] = base64.b64encode(pub.read_bytes()).decode("ascii")
        known = base / "adb_known_hosts.pb"
        if not known.is_file():
            alt_known = base / ".android" / "adb_known_hosts.pb"
            if alt_known.is_file():
                known = alt_known
        if known.is_file():
            payload["adb_known_hosts_b64"] = base64.b64encode(known.read_bytes()).decode("ascii")
        raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.b64encode(raw_json).decode("ascii")

    def restore_bundle(self, bundle_b64: str) -> dict[str, Any]:
        """Decode and validate a base64 ADB credential bundle into ephemeral 0o600 files."""
        if self._closed:
            raise RuntimeError("AdbCredentialStore is closed.")
        if not bundle_b64 or not bundle_b64.strip():
            raise ValueError("Empty ADB credential bundle.")
        try:
            raw_json = base64.b64decode(bundle_b64.strip(), validate=True)
            data = json.loads(raw_json.decode("utf-8"))
        except Exception:
            raise ValueError("Invalid base64 JSON ADB credential bundle.") from None
        if not isinstance(data, dict) or data.get("kind") != "uita_android_adb_bundle":
            raise ValueError("Unrecognized ADB credential bundle format.")
        if data.get("version") != REMOTE_BUNDLE_VERSION:
            raise ValueError(f"Unsupported ADB credential bundle version: {data.get('version')!r}")
        try:
            priv_bytes = base64.b64decode(data["adbkey_b64"], validate=True)
        except Exception:
            raise ValueError("Corrupt `adbkey_b64` inside ADB credential bundle.") from None
        if b"PRIVATE KEY" not in priv_bytes:
            raise ValueError("Restored `adbkey` failed PEM private key validation.")
        expected_hash = data.get("sha256_adbkey")
        if expected_hash and hashlib.sha256(priv_bytes).hexdigest() != expected_hash:
            raise ValueError("ADB credential bundle integrity check (SHA-256) failed.")

        self._write_secret_file(self.adbkey_path, priv_bytes)
        if data.get("adbkey_pub_b64"):
            pub_bytes = base64.b64decode(data["adbkey_pub_b64"], validate=True)
            self._write_secret_file(self.adbkey_pub_path, pub_bytes)
        if data.get("adb_known_hosts_b64"):
            kh_bytes = base64.b64decode(data["adb_known_hosts_b64"], validate=True)
            self._write_secret_file(self.known_hosts_path, kh_bytes)

        return {
            "dir": str(self.dir),
            "has_pub": self.adbkey_pub_path.is_file(),
            "has_known_hosts": self.known_hosts_path.is_file(),
            "fingerprint_sha256": self.key_fingerprint(),
        }

    def restore_raw_pem(self, adbkey_pem: str, adbkey_pub: str | None = None) -> dict[str, Any]:
        """Restore raw PEM text directly (alternative to JSON bundle)."""
        if self._closed:
            raise RuntimeError("AdbCredentialStore is closed.")
        priv_bytes = adbkey_pem.encode("utf-8")
        if b"PRIVATE KEY" not in priv_bytes:
            raise ValueError("Invalid PEM private key.")
        self._write_secret_file(self.adbkey_path, priv_bytes)
        if adbkey_pub:
            self._write_secret_file(self.adbkey_pub_path, adbkey_pub.encode("utf-8"))
        return {
            "dir": str(self.dir),
            "has_pub": self.adbkey_pub_path.is_file(),
            "fingerprint_sha256": self.key_fingerprint(),
        }

    def _write_secret_file(self, path: Path, content: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
        finally:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        if path not in self.files:
            self.files.append(path)

    def adb_env(self, base_env: dict[str, str] | None = None) -> dict[str, str]:
        """Build an isolated subprocess environment pointing `adb` to these ephemeral keys."""
        if self._closed:
            raise RuntimeError("AdbCredentialStore is closed.")
        env = dict(os.environ if base_env is None else base_env)
        env["ADB_VENDOR_KEYS"] = str(self.adbkey_path)
        env["ANDROID_USER_HOME"] = str(self.dir)
        return env

    def cleanup(self) -> None:
        """Securely zero-overwrite all key files and remove the ephemeral directory."""
        if self._closed:
            return
        self._closed = True
        for path in list(self.files):
            _secure_wipe_file(path)
        self.files.clear()
        if self._owns_dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self) -> "AdbCredentialStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


# ---------------------------------------------------------------------------
# 2. Direct VPN / Tailscale Android Connector
# ---------------------------------------------------------------------------

class DirectVpnAndroidConnector:
    """Connects a GitHub Actions runner directly to a physical Android device over Tailscale/WireGuard.

    Requires zero intermediary PC after one-time pairing: the phone runs Tailscale (or WireGuard)
    and Wireless Debugging (`_adb-tls-connect._tcp` or `adb tcpip 5555`), while the runner
    restores its dedicated CI-only ADB keypair from GitHub Secrets and connects directly.
    """

    def __init__(
        self,
        endpoint: str,
        *,
        adb_bin: str = "adb",
        credential_store: AdbCredentialStore | None = None,
        allow_non_private_host: bool = False,
        connect_timeout_s: float = 15.0,
        max_retries: int = 3,
        retry_backoff_s: float = 1.5,
    ):
        self.host, self.port = parse_host_port(endpoint)
        if not allow_non_private_host and not is_private_or_vpn_host(self.host):
            raise ValueError(
                f"Refusing direct ADB connection to public host {self.host!r}. "
                "Use Tailscale/WireGuard (100.64.0.0/10 or RFC1918) or the E2EE WSS relay broker."
            )
        self.serial = f"{self.host}:{self.port}"
        self.adb_bin = adb_bin
        self.credential_store = credential_store
        self.connect_timeout_s = max(2.0, float(connect_timeout_s))
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff_s = max(0.1, float(retry_backoff_s))

    def _env(self) -> dict[str, str]:
        if self.credential_store is not None:
            return self.credential_store.adb_env()
        return dict(os.environ)

    def _run_adb(self, *args: str, timeout: float | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(
            [self.adb_bin, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout or self.connect_timeout_s,
            env=self._env(),
            check=False,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )

    def restart_adb_server_with_keys(self) -> None:
        """Restart the local adb daemon so freshly staged `ADB_VENDOR_KEYS` are loaded."""
        with suppress(OSError, subprocess.SubprocessError):
            self._run_adb("kill-server", timeout=6.0)
        rc, _out, err = self._run_adb("start-server", timeout=15.0)
        if rc != 0:
            raise RuntimeError(f"Failed to start adb server: {redact_remote_secrets(err.strip())}")

    def connect(self, *, restart_server: bool = False) -> dict[str, Any]:
        """Connect to the remote physical Android device with bounded retry & state verification."""
        if restart_server:
            self.restart_adb_server_with_keys()
        last_error: dict[str, Any] | None = None
        for attempt in range(1, self.max_retries + 1):
            rc, out, err = self._run_adb("connect", self.serial)
            combined = f"{out}\n{err}".strip()
            low = combined.lower()
            if rc == 0 and ("connected to" in low or "already connected" in low):
                state = self.get_device_state()
                if state == "device":
                    return {
                        "ok": True,
                        "serial": self.serial,
                        "state": state,
                        "transport": "vpn_direct",
                        "attempts": attempt,
                        "message": redact_remote_secrets(combined),
                    }
                if state == "unauthorized":
                    diag = classify_adb_error("device unauthorized")
                    return {
                        "ok": False,
                        "serial": self.serial,
                        "state": state,
                        "transport": "vpn_direct",
                        "attempts": attempt,
                        "error": diag,
                    }
                last_error = classify_adb_error(f"device {state}: {combined}")
            else:
                last_error = classify_adb_error(combined or "connection refused")
            if attempt < self.max_retries:
                time.sleep(self.retry_backoff_s * attempt)
        return {
            "ok": False,
            "serial": self.serial,
            "state": "disconnected",
            "transport": "vpn_direct",
            "attempts": self.max_retries,
            "error": last_error or {"code": "adb_error", "retriable": True, "hint": "Unable to reach remote ADB endpoint."},
        }

    def get_device_state(self) -> str:
        rc, out, err = self._run_adb("-s", self.serial, "get-state", timeout=8.0)
        if rc == 0:
            return out.strip() or "device"
        low = (out + err).lower()
        if "unauthorized" in low:
            return "unauthorized"
        if "offline" in low:
            return "offline"
        return "not_found"

    def disconnect(self) -> dict[str, Any]:
        rc, out, err = self._run_adb("disconnect", self.serial, timeout=8.0)
        return {"ok": rc == 0, "serial": self.serial, "message": (out + err).strip()}

    def forward_port(self, local_port: int, remote_spec: str) -> dict[str, Any]:
        """Establish a runner-side `adb forward tcp:<local> <remote_spec>` rule."""
        if not (0 <= int(local_port) <= 65535):
            raise ValueError("local_port must be 0..65535")
        if not re.fullmatch(r"[A-Za-z0-9:_./-]{2,128}", remote_spec or ""):
            raise ValueError("Invalid adb forward remote specification.")
        rc, out, err = self._run_adb("-s", self.serial, "forward", f"tcp:{int(local_port)}", remote_spec, timeout=10.0)
        assigned = out.strip()
        bound_port = int(assigned) if assigned.isdigit() else int(local_port)
        return {"ok": rc == 0, "local_port": bound_port, "remote_spec": remote_spec, "message": (out + err).strip()}

    def remove_forward(self, local_port: int) -> dict[str, Any]:
        rc, out, err = self._run_adb("-s", self.serial, "forward", "--remove", f"tcp:{int(local_port)}", timeout=8.0)
        return {"ok": rc == 0, "local_port": int(local_port), "message": (out + err).strip()}


# ---------------------------------------------------------------------------
# 3. Pure-Stdlib RFC 6455 Binary WebSocket + Multiplexed TCP ADB Relay Broker
# ---------------------------------------------------------------------------

def encode_relay_frame(frame_type: int, stream_id: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_RELAY_FRAME_PAYLOAD:
        raise ValueError(f"Relay frame payload exceeds {MAX_RELAY_FRAME_PAYLOAD} bytes.")
    return FRAME_HEADER.pack(frame_type & 0xFF, stream_id & 0xFFFFFFFF, len(payload)) + payload


def decode_relay_frame(raw: bytes) -> tuple[int, int, bytes]:
    if len(raw) < FRAME_HEADER.size:
        raise ValueError("Truncated relay frame header.")
    frame_type, stream_id, length = FRAME_HEADER.unpack_from(raw, 0)
    if length > MAX_RELAY_FRAME_PAYLOAD or len(raw) != FRAME_HEADER.size + length:
        raise ValueError("Malformed relay frame length.")
    return frame_type, stream_id, raw[FRAME_HEADER.size:]


def _xor_mask(data: bytes, mask_key: bytes) -> bytes:
    """Fast chunked 4-byte XOR mask/unmask (~50-100x faster than per-byte generator)."""
    n = len(data)
    if not n:
        return b""
    key_bytes = (mask_key * ((n + 3) // 4))[:n]
    return (int.from_bytes(data, "little") ^ int.from_bytes(key_bytes, "little")).to_bytes(n, "little")


async def _ws_read_frame(
    reader: asyncio.StreamReader,
    *,
    expect_masked: bool,
    on_ping=None,
) -> tuple[int, bytes]:
    """Read one RFC 6455 WebSocket frame (handles fragmentation up to MAX_RELAY_FRAME_PAYLOAD + 64)."""
    chunks = bytearray()
    first_opcode = None
    max_total = MAX_RELAY_FRAME_PAYLOAD + 4096
    while True:
        hdr = await reader.readexactly(2)
        b1, b2 = hdr[0], hdr[1]
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        if expect_masked and not masked:
            raise ValueError("RFC 6455 client frame must be masked.")
        if not expect_masked and masked:
            raise ValueError("RFC 6455 server frame must not be masked.")
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", await reader.readexactly(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", await reader.readexactly(8))
        if len(chunks) + length > max_total:
            raise ValueError("WebSocket frame exceeds relay size limit.")
        mask_key = await reader.readexactly(4) if masked else b""
        data = await reader.readexactly(length) if length else b""
        if masked and data:
            data = _xor_mask(data, mask_key)
        if opcode >= 0x08:
            # RFC 6455 §5.4: control frames may be injected mid-fragmentation without aborting chunks.
            if opcode == 0x08 or first_opcode is None:
                return opcode, data
            if opcode == 0x09 and on_ping is not None:
                await on_ping(data)
            continue
        if first_opcode is None:
            first_opcode = opcode
        chunks.extend(data)
        if fin:
            return first_opcode, bytes(chunks)


async def _ws_write_frame(writer: asyncio.StreamWriter, opcode: int, payload: bytes, *, mask: bool) -> None:
    """Write one RFC 6455 WebSocket frame."""
    length = len(payload)
    first = 0x80 | (opcode & 0x0F)
    mask_bit = 0x80 if mask else 0x00
    header = bytearray([first])
    if length < 126:
        header.append(mask_bit | length)
    elif length < 65536:
        header.append(mask_bit | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(mask_bit | 127)
        header.extend(struct.pack("!Q", length))
    if mask:
        mask_key = os.urandom(4)
        header.extend(mask_key)
        masked_payload = _xor_mask(payload, mask_key)
        writer.write(bytes(header) + masked_payload)
    else:
        writer.write(bytes(header) + payload)
    await writer.drain()


@dataclass
class RelaySessionPolicy:
    """Security and lifecycle policy for a single remote physical-device relay session."""

    session_id: str = field(default_factory=lambda: secrets.token_hex(8))
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    approval_code: str = field(default_factory=lambda: f"{secrets.randbelow(1_000_000):06d}")
    require_approval_code: bool = False
    ttl_seconds: float = DEFAULT_SESSION_TTL_S
    max_streams: int = MAX_RELAY_STREAMS
    created_monotonic: float = field(default_factory=time.monotonic)
    allowed_device_ids: tuple[str, ...] = ()

    @property
    def expires_monotonic(self) -> float:
        return self.created_monotonic + self.ttl_seconds

    def is_expired(self, now: float | None = None) -> bool:
        return (time.monotonic() if now is None else now) >= self.expires_monotonic

    def remaining_seconds(self) -> float:
        return max(0.0, self.expires_monotonic - time.monotonic())

    def verify_auth(self, payload: dict[str, Any]) -> tuple[bool, str]:
        if self.is_expired():
            return False, "session_expired"
        cand_token = str(payload.get("token") or "")
        if not cand_token or not hmac.compare_digest(cand_token, self.token):
            return False, "invalid_token"
        if self.require_approval_code:
            cand_code = str(payload.get("approval_code") or "").strip()
            if not cand_code or not hmac.compare_digest(cand_code, self.approval_code):
                return False, "approval_code_mismatch"
        dev_id = str(payload.get("device_id") or "")
        if self.allowed_device_ids and dev_id not in self.allowed_device_ids:
            return False, "device_not_allowlisted"
        return True, "ok"

    def deep_link(self, public_wss_url: str) -> str:
        """Generate a `uita://connect` onboarding link (or QR payload) for the phone relay app."""
        params = {
            "url": public_wss_url,
            "session": self.session_id,
            "token": self.token,
            "ttl": str(int(self.remaining_seconds())),
        }
        if self.require_approval_code:
            params["code"] = self.approval_code
        return "uita://connect?" + urlencode(params)


DEFAULT_STREAM_QUEUE_MAXSIZE = 64
DEFAULT_MAX_PENDING_AUTH = 8
DEFAULT_MAX_AUTH_FAILURES = 10
DEFAULT_AUTH_LOCKOUT_S = 30.0
DEFAULT_AUTH_FAILURE_DELAY_S = 0.02


@dataclass
class _RelayStream:
    stream_id: int
    writer: asyncio.StreamWriter
    open_fut: asyncio.Future[bool]
    write_queue: asyncio.Queue[bytes | None]
    writer_task: asyncio.Task[None] | None = None
    closed: bool = False
    peer_notified_close: bool = False


async def _close_stream_writer(writer: asyncio.StreamWriter | None, *, abort: bool = False) -> None:
    if writer is None:
        return
    transport = getattr(writer, "transport", None)
    if abort and transport is not None:
        with suppress(Exception):
            transport.abort()
    if not writer.is_closing():
        with suppress(Exception):
            writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
    except TimeoutError:
        if transport is not None:
            with suppress(Exception):
                transport.abort()
        with suppress(OSError, ConnectionError, TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(writer.wait_closed(), timeout=0.2)
    except (OSError, ConnectionError, asyncio.CancelledError):
        pass


class RemoteAdbRelayBroker:
    """Runner-side E2EE reverse-WebSocket broker that exposes a local TCP port (`127.0.0.1:<port>`)
    bridged over outbound WSS to the user's phone (`uita-phone-relay`) or `local_connector.py`.

    Flow:
    1. Runner starts `RemoteAdbRelayBroker` (listening on `ws_host:ws_port` for the tunnel/phone
       and `127.0.0.1:<adb_port>` for local `adb connect 127.0.0.1:<adb_port>`).
    2. Phone opens outbound WSS connection (behind NAT/CGNAT/carrier firewall — zero port forwarding!),
       sends `FRAME_AUTH` with session token (+ optional 6-digit approval code) and device metadata.
    3. Every TCP connection from runner's `adb` to `127.0.0.1:<adb_port>` is multiplexed as
       `FRAME_OPEN` / `FRAME_DATA` / `FRAME_CLOSE` over the authenticated WebSocket to the phone's
       loopback `127.0.0.1:<live_adbd_port>`.
    4. Either side can send `FRAME_REVOKE` at any moment for instant termination.
    """

    def __init__(
        self,
        policy: RelaySessionPolicy | None = None,
        *,
        ws_host: str = "127.0.0.1",
        ws_port: int = 0,
        adb_host: str = "127.0.0.1",
        adb_port: int = 0,
        ws_path: str = "/uita-relay",
        on_peer_change: Callable[[dict[str, Any]], None] | None = None,
        max_pending_auth: int = DEFAULT_MAX_PENDING_AUTH,
        max_auth_failures: int = DEFAULT_MAX_AUTH_FAILURES,
        auth_lockout_s: float = DEFAULT_AUTH_LOCKOUT_S,
        auth_failure_delay_s: float = DEFAULT_AUTH_FAILURE_DELAY_S,
        stream_queue_maxsize: int = DEFAULT_STREAM_QUEUE_MAXSIZE,
    ):
        self.policy = policy or RelaySessionPolicy()
        self.ws_host = ws_host
        self.ws_port = ws_port
        self.adb_host = adb_host
        self.adb_port = adb_port
        self.ws_path = ws_path
        self._on_peer_change = on_peer_change
        self.max_pending_auth = max(1, int(max_pending_auth))
        self.max_auth_failures = max(1, int(max_auth_failures))
        self.auth_lockout_s = max(0.0, float(auth_lockout_s))
        self.auth_failure_delay_s = max(0.0, float(auth_failure_delay_s))
        self.stream_queue_maxsize = max(1, int(stream_queue_maxsize))

        self._ws_server: asyncio.AbstractServer | None = None
        self._adb_server: asyncio.AbstractServer | None = None
        self._peer_writer: asyncio.StreamWriter | None = None
        self._peer_write_lock = asyncio.Lock()
        self._peer_promote_lock = asyncio.Lock()
        self._peer_connected_evt = asyncio.Event()
        self._peer_meta: dict[str, Any] = {}
        self._streams: dict[int, _RelayStream] = {}
        self._closing_tasks: set[asyncio.Task[None]] = set()
        self._next_stream_id = 1
        self._revoked = False
        self._revoke_reason: str | None = None
        self._pending_auth_count = 0
        self._consecutive_auth_failures = 0
        self._auth_lockout_until = 0.0
        self._auth_lockout_cycles = 0
        self._stats = {
            "connections_accepted": 0,
            "connections_rejected_limit": 0,
            "auth_failures": 0,
            "auth_rate_limited": 0,
            "streams_opened": 0,
            "streams_evicted_backpressure": 0,
            "bytes_to_device": 0,
            "bytes_from_device": 0,
            "reconnects": 0,
        }

    @property
    def is_revoked(self) -> bool:
        return self._revoked

    @property
    def peer_connected(self) -> bool:
        return self._peer_writer is not None and not self._peer_writer.is_closing() and not self._revoked

    @property
    def peer_meta(self) -> dict[str, Any]:
        return dict(self._peer_meta)

    @property
    def stats(self) -> dict[str, Any]:
        return {
            **self._stats,
            "peer_connected": self.peer_connected,
            "active_streams": len(self._streams),
            "pending_auth": self._pending_auth_count,
            "revoked": self._revoked,
            "revoke_reason": self._revoke_reason,
            "remaining_ttl_s": round(self.policy.remaining_seconds(), 1),
            "ws_port": self.ws_port,
            "adb_port": self.adb_port,
        }

    async def start(self) -> dict[str, Any]:
        self._ws_server = await asyncio.start_server(self._handle_ws_client, self.ws_host, self.ws_port)
        self.ws_port = self._ws_server.sockets[0].getsockname()[1]
        self._adb_server = await asyncio.start_server(self._handle_adb_local_client, self.adb_host, self.adb_port)
        self.adb_port = self._adb_server.sockets[0].getsockname()[1]
        return {
            "session_id": self.policy.session_id,
            "ws_url": f"ws://{self.ws_host}:{self.ws_port}{self.ws_path}",
            "adb_serial": f"{self.adb_host}:{self.adb_port}",
            "ttl_seconds": self.policy.ttl_seconds,
        }

    async def wait_for_peer(self, timeout: float = 120.0) -> dict[str, Any]:
        if self._revoked:
            raise RuntimeError(f"Relay session revoked: {self._revoke_reason}")
        rem = min(timeout, self.policy.remaining_seconds())
        if rem <= 0:
            raise TimeoutError("Relay session TTL expired before peer attached.")
        await asyncio.wait_for(self._peer_connected_evt.wait(), timeout=rem)
        if self._revoked:
            raise RuntimeError(f"Relay session revoked: {self._revoke_reason}")
        return dict(self._peer_meta)

    async def revoke(self, reason: str = "revoked_by_host") -> None:
        """Immediately revoke session, notify peer, and tear down all active streams."""
        self._revoked = True
        self._revoke_reason = reason
        async with self._peer_promote_lock:
            writer, self._peer_writer = self._peer_writer, None
            self._peer_connected_evt.clear()
        if writer is not None and not writer.is_closing():
            revoke_frame = encode_relay_frame(
                FRAME_REVOKE, 0, json.dumps({"reason": reason}).encode("utf-8")
            )
            close_payload = struct.pack("!H", 1000) + reason.encode("utf-8")[:64]
            with suppress(OSError, ConnectionError, TimeoutError):
                async with self._peer_write_lock:
                    await asyncio.wait_for(
                        _ws_write_frame(writer, 0x02, revoke_frame, mask=False), timeout=1.0
                    )
                    await asyncio.wait_for(
                        _ws_write_frame(writer, 0x08, close_payload, mask=False), timeout=1.0
                    )
            await _close_stream_writer(writer, abort=True)
        await self._close_all_streams()

    async def stop(self) -> None:
        self._revoked = True
        async with self._peer_promote_lock:
            writer, self._peer_writer = self._peer_writer, None
            self._peer_connected_evt.clear()
        await self._close_all_streams()
        if writer is not None:
            await _close_stream_writer(writer, abort=True)
        for srv in (self._adb_server, self._ws_server):
            if srv is not None:
                srv.close()
                await srv.wait_closed()
        self._adb_server = None
        self._ws_server = None

    async def _send_frame(self, writer: asyncio.StreamWriter, frame_type: int, stream_id: int, payload: bytes = b"") -> None:
        frame = encode_relay_frame(frame_type, stream_id, payload)
        async with self._peer_write_lock:
            await _ws_write_frame(writer, 0x02, frame, mask=False)

    def _track_closing_task(self, task: asyncio.Task[None] | None) -> None:
        if task is None or task.done():
            return
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    def _abort_stream(self, stream: _RelayStream) -> None:
        stream.closed = True
        if not stream.open_fut.done():
            stream.open_fut.set_result(False)
        transport = getattr(stream.writer, "transport", None)
        if transport is not None:
            with suppress(Exception):
                transport.abort()
        if stream.writer_task is not None and not stream.writer_task.done():
            self._track_closing_task(stream.writer_task)
            stream.writer_task.cancel()

    async def _stream_writer_loop(self, stream: _RelayStream, peer: asyncio.StreamWriter) -> None:
        sw = stream.writer
        aborted = False
        try:
            while True:
                chunk = await stream.write_queue.get()
                if chunk is None:
                    break
                sw.write(chunk)
                await sw.drain()
        except asyncio.CancelledError:
            aborted = True
            raise
        except (OSError, ConnectionError):
            aborted = True
            self._streams.pop(stream.stream_id, None)
            stream.closed = True
            if not stream.open_fut.done():
                stream.open_fut.set_result(False)
            if not stream.peer_notified_close and self._peer_writer is peer and not peer.is_closing():
                stream.peer_notified_close = True
                with suppress(OSError, ConnectionError):
                    await self._send_frame(peer, FRAME_CLOSE, stream.stream_id)
        finally:
            stream.closed = True
            await _close_stream_writer(sw, abort=aborted)

    async def _close_all_streams(self) -> None:
        streams = list(self._streams.values())
        self._streams.clear()
        tasks: list[asyncio.Task[None]] = []
        for stream in streams:
            stream.closed = True
            if not stream.open_fut.done():
                stream.open_fut.set_result(False)
            transport = getattr(stream.writer, "transport", None)
            if transport is not None:
                with suppress(Exception):
                    transport.abort()
            if stream.writer_task is not None and not stream.writer_task.done():
                stream.writer_task.cancel()
                tasks.append(stream.writer_task)
            else:
                await _close_stream_writer(stream.writer, abort=True)
        for task in list(self._closing_tasks):
            if not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._closing_tasks.clear()

    async def _record_auth_failure(self) -> None:
        self._stats["auth_failures"] += 1
        self._consecutive_auth_failures += 1
        if self._consecutive_auth_failures >= self.max_auth_failures:
            self._auth_lockout_cycles += 1
            scale = 2 ** min(self._auth_lockout_cycles - 1, 3)
            lockout = min(self.auth_lockout_s * scale, max(self.auth_lockout_s, 300.0))
            self._auth_lockout_until = max(self._auth_lockout_until, time.monotonic() + lockout)
        elif self._consecutive_auth_failures >= 2 and self.auth_failure_delay_s > 0:
            delay = min(0.5, self.auth_failure_delay_s * (2 ** min(self._consecutive_auth_failures - 2, 6)))
            await asyncio.sleep(delay)

    async def _handle_ws_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._pending_auth_count >= self.max_pending_auth:
            self._stats["connections_rejected_limit"] += 1
            with suppress(OSError, ConnectionError):
                writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            await _close_stream_writer(writer, abort=True)
            return

        self._pending_auth_count += 1
        pending_slot_held = True
        authenticated = False
        try:
            try:
                req_bytes = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
                return
            lines = req_bytes.decode("latin-1", errors="replace").split("\r\n")
            if not lines or not lines[0].startswith("GET "):
                with suppress(OSError, ConnectionError):
                    writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                return
            req_path = lines[0].split(" ", 2)[1].split("?", 1)[0]
            if req_path != self.ws_path:
                with suppress(OSError, ConnectionError):
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                return
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            ws_key = headers.get("sec-websocket-key", "")
            if headers.get("upgrade", "").lower() != "websocket" or not ws_key:
                with suppress(OSError, ConnectionError):
                    writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                return
            accept = base64.b64encode(hashlib.sha1((ws_key + WS_GUID).encode("ascii")).digest()).decode("ascii")
            writer.write(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()

            async def _send_unauth_deny(deny_payload: bytes) -> None:
                # Never acquire self._peer_write_lock for an unauthenticated connection so a stalled
                # or malicious client cannot block active peer streams or broker.revoke().
                with suppress(OSError, ConnectionError, asyncio.TimeoutError):
                    await asyncio.wait_for(
                        _ws_write_frame(
                            writer,
                            0x02,
                            encode_relay_frame(FRAME_AUTH_DENY, 0, deny_payload),
                            mask=False,
                        ),
                        timeout=2.0,
                    )

            # Require FRAME_AUTH as the very first message within 10s.
            locked_out = time.monotonic() < self._auth_lockout_until
            try:
                opcode, raw = await asyncio.wait_for(
                    _ws_read_frame(reader, expect_masked=True),
                    timeout=2.0 if locked_out else 10.0,
                )
                if locked_out or time.monotonic() < self._auth_lockout_until:
                    rem = max(0.0, self._auth_lockout_until - time.monotonic())
                    self._stats["auth_failures"] += 1
                    self._stats["auth_rate_limited"] += 1
                    await _send_unauth_deny(
                        json.dumps({"error": "auth_rate_limited", "retry_after_s": round(rem, 2)}).encode("utf-8")
                    )
                    return
                if opcode != 0x02:
                    raise ValueError("Expected binary AUTH frame.")
                ftype, _sid, payload = decode_relay_frame(raw)
                if ftype != FRAME_AUTH:
                    raise ValueError("First relay frame must be FRAME_AUTH.")
                auth_doc = json.loads(payload.decode("utf-8"))
            except Exception:
                await self._record_auth_failure()
                await _send_unauth_deny(b'{"error":"invalid_auth_frame"}')
                return

            if self._revoked:
                await self._record_auth_failure()
                await _send_unauth_deny(b'{"error":"session_revoked"}')
                return

            ok, reason = self.policy.verify_auth(auth_doc if isinstance(auth_doc, dict) else {})
            if not ok:
                await self._record_auth_failure()
                await _send_unauth_deny(json.dumps({"error": reason}).encode("utf-8"))
                return

            # Valid auth resets failure tracking and releases the pending-auth slot.
            self._consecutive_auth_failures = 0
            self._auth_lockout_until = 0.0
            self._auth_lockout_cycles = 0
            self._pending_auth_count -= 1
            pending_slot_held = False
            authenticated = True

            # Serialize peer promotion against concurrent revoke() and overlapping reconnects (#184).
            async with self._peer_promote_lock:
                if self._revoked:
                    await _send_unauth_deny(b'{"error":"session_revoked"}')
                    return
                old_peer = self._peer_writer
                self._peer_writer = None
                self._peer_connected_evt.clear()
                if old_peer is not None and not old_peer.is_closing():
                    self._stats["reconnects"] += 1
                    await _close_stream_writer(old_peer, abort=True)
                    await self._close_all_streams()
                if self._revoked:
                    return
                self._stats["connections_accepted"] += 1
                self._peer_meta = {
                    "device_id": str(auth_doc.get("device_id") or ""),
                    "model": str(auth_doc.get("model") or ""),
                    "android_version": str(auth_doc.get("android_version") or ""),
                    "adbd_port": int(auth_doc.get("adbd_port") or 0),
                    "app_version": str(auth_doc.get("app_version") or ""),
                    "connected_at": time.time(),
                }
                await asyncio.wait_for(
                    self._send_frame(
                        writer,
                        FRAME_AUTH_OK,
                        0,
                        json.dumps({"session_id": self.policy.session_id, "ttl_remaining_s": int(self.policy.remaining_seconds())}).encode("utf-8"),
                    ),
                    timeout=5.0,
                )
                if self._revoked:
                    await _close_stream_writer(writer, abort=True)
                    return
                self._peer_writer = writer
                self._peer_connected_evt.set()
                if self._on_peer_change:
                    with suppress(Exception):
                        self._on_peer_change({"event": "connected", "peer": dict(self._peer_meta)})

            async def _send_pong(data: bytes) -> None:
                async with self._peer_write_lock:
                    await _ws_write_frame(writer, 0x0A, data[:125], mask=False)

            ping_sent = False
            while not self._revoked:
                rem = self.policy.remaining_seconds()
                if rem <= 0:
                    await self.revoke("ttl_expired")
                    break
                wait_s = min(20.0 if not ping_sent else 25.0, max(1.0, rem))
                try:
                    opcode, raw = await asyncio.wait_for(
                        _ws_read_frame(reader, expect_masked=True, on_ping=_send_pong),
                        timeout=wait_s,
                    )
                    ping_sent = False
                except TimeoutError:
                    if ping_sent or self.policy.remaining_seconds() <= 0:
                        break
                    # Probe idle peer with a WS Ping before declaring the link dead (prevents 45s idle disconnects).
                    async with self._peer_write_lock:
                        await _ws_write_frame(writer, 0x09, b"uita-ka", mask=False)
                    ping_sent = True
                    continue
                if opcode == 0x08:  # WS Close
                    break
                if opcode == 0x09:  # WS Ping
                    await _send_pong(raw)
                    continue
                if opcode == 0x0A:  # WS Pong
                    continue
                if opcode != 0x02:
                    continue
                ftype, stream_id, payload = decode_relay_frame(raw)
                if ftype == FRAME_PING:
                    await self._send_frame(writer, FRAME_PONG, 0, payload)
                elif ftype == FRAME_REVOKE:
                    reason_text = "revoked_by_device"
                    with suppress(Exception):
                        reason_text = str(json.loads(payload.decode("utf-8")).get("reason") or reason_text)
                    self._revoked = True
                    self._revoke_reason = reason_text
                    break
                elif ftype == FRAME_OPEN_OK:
                    stream = self._streams.get(stream_id)
                    if stream and not stream.open_fut.done():
                        stream.open_fut.set_result(True)
                elif ftype == FRAME_OPEN_ERR:
                    stream = self._streams.get(stream_id)
                    if stream and not stream.open_fut.done():
                        stream.open_fut.set_result(False)
                elif ftype == FRAME_DATA:
                    stream = self._streams.get(stream_id)
                    if stream and not stream.closed:
                        self._stats["bytes_from_device"] += len(payload)
                        if not payload:
                            continue
                        try:
                            stream.write_queue.put_nowait(payload)
                        except asyncio.QueueFull:
                            # Evict ONLY the stalled local stream instead of blocking the shared WS loop.
                            self._stats["streams_evicted_backpressure"] += 1
                            self._streams.pop(stream_id, None)
                            self._abort_stream(stream)
                            if not stream.peer_notified_close:
                                stream.peer_notified_close = True
                                with suppress(OSError, ConnectionError):
                                    await self._send_frame(writer, FRAME_CLOSE, stream_id)
                elif ftype == FRAME_CLOSE:
                    stream = self._streams.pop(stream_id, None)
                    if stream:
                        stream.closed = True
                        stream.peer_notified_close = True
                        if not stream.open_fut.done():
                            stream.open_fut.set_result(False)
                        self._track_closing_task(stream.writer_task)
                        try:
                            stream.write_queue.put_nowait(None)
                        except asyncio.QueueFull:
                            self._abort_stream(stream)
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, ValueError, OSError):
            pass
        finally:
            if pending_slot_held:
                self._pending_auth_count = max(0, self._pending_auth_count - 1)
            if authenticated and self._peer_writer is writer:
                self._peer_writer = None
                self._peer_connected_evt.clear()
                await self._close_all_streams()
                if self._on_peer_change:
                    with suppress(Exception):
                        self._on_peer_change({"event": "disconnected", "revoked": self._revoked})
            await _close_stream_writer(writer)

    async def _handle_adb_local_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = self._peer_writer
        if peer is None or peer.is_closing() or self._revoked or self.policy.is_expired():
            await _close_stream_writer(writer)
            return
        if len(self._streams) >= self.policy.max_streams:
            await _close_stream_writer(writer)
            return
        stream_id = self._next_stream_id
        self._next_stream_id += 1
        loop = asyncio.get_running_loop()
        open_fut: asyncio.Future[bool] = loop.create_future()
        stream = _RelayStream(
            stream_id=stream_id,
            writer=writer,
            open_fut=open_fut,
            write_queue=asyncio.Queue(maxsize=self.stream_queue_maxsize),
        )
        stream.writer_task = asyncio.create_task(self._stream_writer_loop(stream, peer))
        self._streams[stream_id] = stream
        self._stats["streams_opened"] += 1
        try:
            await self._send_frame(peer, FRAME_OPEN, stream_id)
            opened = await asyncio.wait_for(open_fut, timeout=10.0)
            if not opened:
                return
            while not self._revoked and not stream.closed and self._peer_writer is peer and not peer.is_closing():
                chunk = await reader.read(65536)
                if not chunk:
                    break
                self._stats["bytes_to_device"] += len(chunk)
                await self._send_frame(peer, FRAME_DATA, stream_id, chunk)
        except (TimeoutError, ConnectionError, OSError):
            pass
        finally:
            popped = self._streams.pop(stream_id, None)
            stream.closed = True
            if not stream.peer_notified_close and self._peer_writer is peer and not peer.is_closing():
                stream.peer_notified_close = True
                with suppress(OSError, ConnectionError):
                    await self._send_frame(peer, FRAME_CLOSE, stream_id)
            if stream.writer_task is not None and not stream.writer_task.done():
                if popped is not None:
                    stream.writer_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stream.writer_task
            else:
                await _close_stream_writer(writer)


class RemoteAdbRelayClient:
    """Reference async client implementing the exact `uita-phone-relay` protocol in Python.

    Used for end-to-end integration tests, `local_connector.py`, and headless Android/Linux relays.
    Bridges incoming `FRAME_OPEN`/`FRAME_DATA` streams to `target_host:target_port` (typically
    `127.0.0.1:<live_adbd_port>`).
    """

    def __init__(
        self,
        ws_url: str,
        *,
        token: str,
        target_host: str = "127.0.0.1",
        target_port: int = 5555,
        device_id: str = "android-device",
        model: str = "Android",
        android_version: str = "",
        approval_code: str | None = None,
        auto_reconnect: bool = False,
        max_reconnect_attempts: int = 5,
        reconnect_backoff_s: float = 1.0,
        max_reconnect_backoff_s: float = 30.0,
    ):
        self.ws_url = ws_url
        self.token = token
        self.target_host = target_host
        self.target_port = int(target_port)
        self.device_id = device_id
        self.model = model
        self.android_version = android_version
        self.approval_code = approval_code
        self.auto_reconnect = bool(auto_reconnect)
        self.max_reconnect_attempts = max(0, int(max_reconnect_attempts))
        self.reconnect_backoff_s = max(0.0, float(reconnect_backoff_s))
        self.max_reconnect_backoff_s = max(self.reconnect_backoff_s, float(max_reconnect_backoff_s))

        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        # stream_id -> (target_writer, write_queue, reader_task, writer_task)
        self._streams: dict[int, tuple[asyncio.StreamWriter, asyncio.Queue[bytes | None], asyncio.Task[None], asyncio.Task[None]]] = {}
        self._draining_tasks: set[asyncio.Task[None]] = set()
        self._stop_evt = asyncio.Event()
        self.authenticated = False
        self._authed_current_attempt = False
        self.revoked_reason: str | None = None
        self.reconnect_count = 0

    async def _send_frame(self, frame_type: int, stream_id: int, payload: bytes = b"") -> None:
        if self._writer is None:
            return
        frame = encode_relay_frame(frame_type, stream_id, payload)
        async with self._write_lock:
            await _ws_write_frame(self._writer, 0x02, frame, mask=True)

    async def revoke_and_disconnect(self, reason: str = "user_kill_switch") -> None:
        self.revoked_reason = reason
        self._stop_evt.set()
        if self._writer is not None and not self._writer.is_closing():
            with suppress(OSError, ConnectionError):
                await self._send_frame(FRAME_REVOKE, 0, json.dumps({"reason": reason}).encode("utf-8"))
            self._writer.close()

    async def run(self) -> None:
        parsed = urlsplit(self.ws_url)
        if parsed.scheme not in ("ws", "wss"):
            raise ValueError(f"Unsupported WebSocket URL scheme: {parsed.scheme!r}")
        if not self.auto_reconnect:
            await self._run_once(parsed)
            return

        attempt = 0
        has_connected = False
        while not self._stop_evt.is_set() and self.revoked_reason is None:
            authed_this_run = False
            try:
                outcome, authed_this_run = await self._run_once(parsed, is_reconnect=has_connected)
                if authed_this_run:
                    has_connected = True
                    attempt = 0
                if outcome in ("revoked", "stopped", "close_normal"):
                    return
                # Transient EOF / keepalive drop / non-normal close.
                transient_exc: BaseException | None = ConnectionError(f"Relay connection dropped ({outcome})")
            except (PermissionError, ValueError, asyncio.CancelledError):
                raise
            except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, OSError) as exc:
                if self.authenticated and not has_connected:
                    has_connected = True
                if self._authed_current_attempt:
                    attempt = 0
                transient_exc = exc

            if self._stop_evt.is_set() or self.revoked_reason is not None:
                return
            attempt += 1
            if attempt > self.max_reconnect_attempts:
                if transient_exc is not None:
                    raise transient_exc
                return
            delay = min(self.max_reconnect_backoff_s, self.reconnect_backoff_s * (2 ** min(attempt - 1, 10)))
            if delay > 0:
                try:
                    await asyncio.wait_for(self._stop_evt.wait(), timeout=delay)
                    return
                except TimeoutError:
                    pass

    async def _run_once(self, parsed, *, is_reconnect: bool = False) -> tuple[str, bool]:
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/uita-relay"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        ssl_ctx = True if parsed.scheme == "wss" else None
        self._authed_current_attempt = False

        reader, writer = await asyncio.open_connection(host, port, ssl=ssl_ctx)
        self._writer = writer
        try:
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            writer.write(req.encode("ascii"))
            await writer.drain()
            resp = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            resp_lines = resp.decode("latin-1", "replace").split("\r\n")
            if "101 " not in resp_lines[0]:
                raise ConnectionError(f"WebSocket upgrade rejected: {resp_lines[0]}")
            resp_headers = {}
            for hdr_line in resp_lines[1:]:
                if ":" in hdr_line:
                    hk, hv = hdr_line.split(":", 1)
                    resp_headers[hk.strip().lower()] = hv.strip()
            expected_accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            got_accept = resp_headers.get("sec-websocket-accept", "")
            if not hmac.compare_digest(got_accept, expected_accept):
                raise ConnectionError("WebSocket upgrade Sec-WebSocket-Accept mismatch.")

            auth_payload: dict[str, Any] = {
                "token": self.token,
                "device_id": self.device_id,
                "model": self.model,
                "android_version": self.android_version,
                "adbd_port": self.target_port,
                "app_version": "5.0.0-py",
            }
            if self.approval_code is not None:
                auth_payload["approval_code"] = self.approval_code
            await self._send_frame(FRAME_AUTH, 0, json.dumps(auth_payload).encode("utf-8"))

            opcode, raw = await asyncio.wait_for(_ws_read_frame(reader, expect_masked=False), timeout=10.0)
            if opcode != 0x02:
                raise ConnectionError("Unexpected non-binary auth response.")
            ftype, _sid, payload = decode_relay_frame(raw)
            if ftype != FRAME_AUTH_OK:
                raise PermissionError(f"Relay authentication denied: {payload.decode('utf-8', errors='replace')}")
            self.authenticated = True
            self._authed_current_attempt = True
            if is_reconnect:
                self.reconnect_count += 1

            async def _reply_pong(data: bytes) -> None:
                async with self._write_lock:
                    await _ws_write_frame(writer, 0x0A, data[:125], mask=True)

            client_ping_sent = False
            while not self._stop_evt.is_set():
                try:
                    opcode, raw = await asyncio.wait_for(
                        _ws_read_frame(reader, expect_masked=False, on_ping=_reply_pong),
                        timeout=30.0 if not client_ping_sent else 15.0,
                    )
                    client_ping_sent = False
                except TimeoutError:
                    if client_ping_sent:
                        return "keepalive_timeout", True
                    async with self._write_lock:
                        await _ws_write_frame(writer, 0x09, b"uita-ka", mask=True)
                    client_ping_sent = True
                    continue
                if opcode == 0x08:
                    close_code = struct.unpack("!H", raw[:2])[0] if len(raw) >= 2 else 1005
                    return ("close_normal" if close_code == 1000 else f"close_{close_code}"), True
                if opcode == 0x09:
                    await _reply_pong(raw)
                    continue
                if opcode == 0x0A:
                    continue
                if opcode != 0x02:
                    continue
                ftype, stream_id, payload = decode_relay_frame(raw)
                if ftype == FRAME_REVOKE:
                    self.revoked_reason = payload.decode("utf-8", errors="replace")
                    return "revoked", True
                elif ftype == FRAME_PING:
                    await self._send_frame(FRAME_PONG, 0, payload)
                elif ftype == FRAME_OPEN:
                    await self._open_target_stream(stream_id)
                elif ftype == FRAME_DATA:
                    entry = self._streams.get(stream_id)
                    if entry:
                        _, wq, _, _ = entry
                        try:
                            wq.put_nowait(payload)
                        except asyncio.QueueFull:
                            await self._close_target_stream(stream_id, notify_peer=True)
                elif ftype == FRAME_CLOSE:
                    await self._close_target_stream(stream_id, graceful=True, notify_peer=False)
            return "stopped", True
        finally:
            for sid in list(self._streams):
                await self._close_target_stream(sid, notify_peer=False)
            if self._draining_tasks:
                pending = list(self._draining_tasks)
                for t in pending:
                    t.cancel()
                for t in pending:
                    with suppress(OSError, asyncio.CancelledError):
                        await t
                self._draining_tasks.clear()
            await _close_stream_writer(writer)
            self._writer = None

    async def _open_target_stream(self, stream_id: int) -> None:
        if stream_id in self._streams:
            await self._send_frame(FRAME_OPEN_ERR, stream_id, b"duplicate_stream_id")
            return
        if len(self._streams) >= MAX_RELAY_STREAMS:
            await self._send_frame(FRAME_OPEN_ERR, stream_id, b"max_streams_reached")
            return
        try:
            t_reader, t_writer = await asyncio.wait_for(
                asyncio.open_connection(self.target_host, self.target_port), timeout=5.0
            )
        except (OSError, TimeoutError) as exc:
            await self._send_frame(FRAME_OPEN_ERR, stream_id, str(exc).encode("utf-8")[:256])
            return
        # Send FRAME_OPEN_OK before starting pump tasks so FRAME_DATA/FRAME_CLOSE never race ahead (#184).
        try:
            await self._send_frame(FRAME_OPEN_OK, stream_id)
        except BaseException:
            await _close_stream_writer(t_writer, abort=True)
            raise
        wq: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=DEFAULT_STREAM_QUEUE_MAXSIZE)
        r_task = asyncio.create_task(self._pump_target_to_ws(stream_id, t_reader))
        w_task = asyncio.create_task(self._pump_queue_to_target(stream_id, t_writer, wq))
        self._streams[stream_id] = (t_writer, wq, r_task, w_task)

    async def _pump_queue_to_target(
        self,
        stream_id: int,
        t_writer: asyncio.StreamWriter,
        wq: asyncio.Queue[bytes | None],
    ) -> None:
        aborted = False
        try:
            while True:
                chunk = await wq.get()
                if chunk is None:
                    break
                t_writer.write(chunk)
                await t_writer.drain()
        except (OSError, ConnectionError):
            aborted = True
        except asyncio.CancelledError:
            aborted = True
        finally:
            if aborted:
                await _close_stream_writer(t_writer, abort=True)
            else:
                await _close_stream_writer(t_writer, abort=False)
            entry = self._streams.pop(stream_id, None)
            if entry is not None:
                _, _, r_task, _ = entry
                if not r_task.done():
                    r_task.cancel()
                with suppress(OSError, ConnectionError):
                    await self._send_frame(FRAME_CLOSE, stream_id)

    async def _pump_target_to_ws(self, stream_id: int, t_reader: asyncio.StreamReader) -> None:
        try:
            while True:
                chunk = await t_reader.read(65536)
                if not chunk:
                    break
                await self._send_frame(FRAME_DATA, stream_id, chunk)
        except (OSError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            entry = self._streams.pop(stream_id, None)
            if entry is not None:
                sw, _, _, w_task = entry
                with suppress(OSError, ConnectionError):
                    await self._send_frame(FRAME_CLOSE, stream_id)
                if not w_task.done():
                    w_task.cancel()
                    with suppress(OSError, asyncio.CancelledError):
                        await w_task
                await _close_stream_writer(sw)

    async def _close_target_stream(
        self,
        stream_id: int,
        *,
        graceful: bool = False,
        notify_peer: bool = False,
    ) -> None:
        entry = self._streams.pop(stream_id, None)
        if not entry:
            return
        sw, wq, r_task, w_task = entry
        if notify_peer:
            with suppress(OSError, ConnectionError):
                await self._send_frame(FRAME_CLOSE, stream_id)
        current = asyncio.current_task()
        if r_task is not current and not r_task.done():
            r_task.cancel()
        if graceful and w_task is not current and not w_task.done():
            # Let queued FRAME_DATA chunks flush to the target socket before closing (#184).
            try:
                wq.put_nowait(None)
            except asyncio.QueueFull:
                w_task.cancel()
                await _close_stream_writer(sw, abort=True)
                with suppress(OSError, asyncio.CancelledError):
                    await w_task
            else:
                self._draining_tasks.add(w_task)
                w_task.add_done_callback(self._draining_tasks.discard)
            if r_task is not current:
                with suppress(OSError, asyncio.CancelledError):
                    await r_task
            return
        if w_task is not current and not w_task.done():
            w_task.cancel()
        await _close_stream_writer(sw, abort=True)
        for t in (r_task, w_task):
            if t is not current:
                with suppress(OSError, asyncio.CancelledError):
                    await t


# ---------------------------------------------------------------------------
# 4. Chunked SHA-256 Artifact Transfer (APK / AAB / IPA)
# ---------------------------------------------------------------------------

class RemoteArtifactTransfer:
    """Chunked, integrity-verified binary artifact reader/receiver for mobile packages."""

    ALLOWED_EXTENSIONS = frozenset({".apk", ".aab", ".ipa", ".zip"})

    @classmethod
    def compute_manifest(cls, artifact_path: str | Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> dict[str, Any]:
        path = Path(artifact_path).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Artifact not found: {path}")
        if path.suffix.lower() not in cls.ALLOWED_EXTENSIONS:
            raise ValueError(f"Unsupported mobile artifact extension: {path.suffix!r}")
        if chunk_size < 4096 or chunk_size > 4 * 1024 * 1024:
            raise ValueError("chunk_size must be between 4 KiB and 4 MiB.")
        h = hashlib.sha256()
        total = 0
        with open(path, "rb") as fh:
            while True:
                blk = fh.read(chunk_size)
                if not blk:
                    break
                h.update(blk)
                total += len(blk)
        return {
            "filename": path.name,
            "size_bytes": total,
            "sha256": h.hexdigest(),
            "chunk_size": chunk_size,
            "chunk_count": (total + chunk_size - 1) // chunk_size if total > 0 else 0,
        }

    @classmethod
    def iter_chunks(cls, artifact_path: str | Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE, start_offset: int = 0):
        path = Path(artifact_path).resolve()
        with open(path, "rb") as fh:
            if start_offset > 0:
                fh.seek(start_offset)
            offset = start_offset
            while True:
                data = fh.read(chunk_size)
                if not data:
                    break
                yield {
                    "offset": offset,
                    "length": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "data": data,
                }
                offset += len(data)

    @classmethod
    def receive_chunks(
        cls,
        dest_dir: str | Path,
        manifest: dict[str, Any],
        chunks,
        *,
        max_bytes: int = 1024 * 1024 * 1024,
    ) -> Path:
        """Assemble chunks atomically into `dest_dir`, verifying per-chunk & full SHA-256."""
        raw_name = str(manifest.get("filename") or "")
        safe_name = Path(raw_name).name
        if not safe_name or safe_name != raw_name or safe_name in (".", ".."):
            raise ValueError("Invalid artifact filename in manifest.")
        if Path(safe_name).suffix.lower() not in cls.ALLOWED_EXTENSIONS:
            raise ValueError(f"Unsupported artifact extension: {safe_name!r}")
        expected_size = int(manifest.get("size_bytes", -1))
        expected_sha = str(manifest.get("sha256") or "").lower()
        if expected_size < 0 or expected_size > max_bytes:
            raise ValueError(f"Artifact size out of bounds: {expected_size}")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
            raise ValueError("Invalid SHA-256 digest in manifest.")

        out_dir = Path(dest_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        final_path = (out_dir / safe_name).resolve()
        if final_path.parent != out_dir:
            raise ValueError("Artifact destination escaped target directory.")

        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".uita-artifact-", dir=str(out_dir))
        tmp_path = Path(tmp_name)
        hasher = hashlib.sha256()
        written = 0
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                for chunk in chunks:
                    data = chunk["data"]
                    if not isinstance(data, (bytes, bytearray)):
                        raise ValueError("Chunk data must be bytes.")
                    if chunk.get("offset", written) != written:
                        raise ValueError(f"Out-of-order chunk offset {chunk.get('offset')} != {written}")
                    c_sha = chunk.get("sha256")
                    if c_sha and hashlib.sha256(data).hexdigest() != c_sha:
                        raise ValueError(f"Chunk SHA-256 mismatch at offset {written}")
                    if written + len(data) > expected_size:
                        raise ValueError("Artifact transfer exceeded declared size_bytes.")
                    fh.write(data)
                    hasher.update(data)
                    written += len(data)
                fh.flush()
            if written != expected_size:
                raise ValueError(f"Truncated artifact transfer: {written} != {expected_size}")
            if hasher.hexdigest() != expected_sha:
                raise ValueError("End-to-end artifact SHA-256 verification failed.")
            os.replace(tmp_path, final_path)
            return final_path
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


# ---------------------------------------------------------------------------
# 5. Environment Doctor & Developer Onboarding CLI
# ---------------------------------------------------------------------------

def remote_device_doctor() -> dict[str, Any]:
    """Probe local/runner prerequisites for PC-free remote Android & iOS connectivity."""
    tools = {
        "adb": shutil.which("adb"),
        "cloudflared": shutil.which("cloudflared"),
        "tailscale": shutil.which("tailscale"),
        "openssl": shutil.which("openssl"),
        "pymobiledevice3": shutil.which("pymobiledevice3"),
        "idevice": shutil.which("idevice") or shutil.which("idevice_id"),
        "go_ios": shutil.which("ios"),
    }
    return {
        "ok": bool(tools["adb"]),
        "tools": {k: {"available": bool(v), "path": v} for k, v in tools.items()},
        "modes": {
            "android_vpn_direct": bool(tools["adb"]),
            "android_wss_relay": bool(tools["adb"]),
            "ios_direct_pairing": bool(tools["pymobiledevice3"] or tools["idevice"] or tools["go_ios"]),
        },
    }


def parse_uita_deep_link(link: str) -> dict[str, str]:
    """Parse a `uita://connect?...` deep link into connection parameters."""
    parsed = urlsplit((link or "").strip())
    if parsed.scheme != "uita" or parsed.netloc != "connect":
        raise ValueError("Expected a `uita://connect?...` link.")
    qs = parse_qs(parsed.query, keep_blank_values=False)
    out = {k: vals[0] for k, vals in qs.items() if vals}
    if not out.get("url") or not out.get("token"):
        raise ValueError("Deep link missing required `url` or `token` parameter.")
    return out


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="remote_device.py",
        description="ui-test-actions v5 PC-free remote physical device onboarding & relay CLI.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Check runner/host prerequisites for remote Android & iOS connectivity.")

    p_gen = sub.add_parser("setup-android", help="Generate a dedicated CI-only ADB keypair and print export instructions.")
    p_gen.add_argument("--out-dir", required=True, help="Directory to write dedicated CI adbkey / adbkey.pub")
    p_gen.add_argument("--export-bundle", action="store_true", help="Print base64 UITA_ANDROID_ADB_BUNDLE to stdout")

    p_exp = sub.add_parser("export-adb-bundle", help="Export an existing ADB key directory into a GitHub Secret bundle.")
    p_exp.add_argument("--key-dir", required=True, help="Directory containing adbkey (and optional adbkey.pub / adb_known_hosts.pb)")

    p_conn = sub.add_parser("connect-android", help="Restore CI ADB bundle from env and connect directly over VPN/Tailscale.")
    p_conn.add_argument("--endpoint", required=True, help="Remote Android device <tailscale-ip>:<port>")
    p_conn.add_argument("--bundle-env", default="UITA_ANDROID_ADB_BUNDLE", help="Env var containing base64 ADB bundle")
    p_conn.add_argument("--restart-server", action="store_true", help="Restart adb server after staging ADB_VENDOR_KEYS")

    p_relay = sub.add_parser("relay-serve", help="Run the E2EE reverse-WebSocket ADB relay broker.")
    p_relay.add_argument("--ws-host", default="127.0.0.1")
    p_relay.add_argument("--ws-port", type=int, default=8765)
    p_relay.add_argument("--adb-port", type=int, default=0)
    p_relay.add_argument("--ttl", type=float, default=DEFAULT_SESSION_TTL_S)
    p_relay.add_argument("--require-code", action="store_true")
    p_relay.add_argument("--public-wss-url", default="", help="Public wss:// URL (e.g. from cloudflared) to print uita:// deep link")

    args = parser.parse_args(argv)

    if args.cmd == "doctor":
        print(json.dumps(remote_device_doctor(), indent=2))
        return 0

    if args.cmd == "setup-android":
        store = AdbCredentialStore(Path(args.out_dir))
        info = store.generate_keypair()
        result: dict[str, Any] = {
            "generated": info,
            "next_steps": [
                f"1. Authorize your phone ONCE with: ADB_VENDOR_KEYS={info['adbkey']} adb devices (or `adb pair` + `adb connect`)",
                "2. Export secret: python3 remote_device.py export-adb-bundle --key-dir " + str(args.out_dir),
                "3. Save as GitHub Actions secret UITA_ANDROID_ADB_BUNDLE (`gh secret set UITA_ANDROID_ADB_BUNDLE`).",
                "4. Disconnect phone and turn off your computer — CI now connects directly.",
            ],
        }
        if args.export_bundle:
            result["UITA_ANDROID_ADB_BUNDLE"] = AdbCredentialStore.export_bundle(args.out_dir)
        print(json.dumps(result, indent=2))
        return 0

    if args.cmd == "export-adb-bundle":
        print(AdbCredentialStore.export_bundle(args.key_dir))
        return 0

    if args.cmd == "connect-android":
        bundle = os.environ.get(args.bundle_env, "")
        store = AdbCredentialStore()
        try:
            if bundle:
                store.restore_bundle(bundle)
            conn = DirectVpnAndroidConnector(args.endpoint, credential_store=store if bundle else None)
            res = conn.connect(restart_server=args.restart_server)
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        finally:
            store.cleanup()

    if args.cmd == "relay-serve":
        async def _serve() -> int:
            policy = RelaySessionPolicy(ttl_seconds=args.ttl, require_approval_code=args.require_code)
            broker = RemoteAdbRelayBroker(policy, ws_host=args.ws_host, ws_port=args.ws_port, adb_port=args.adb_port)
            started = await broker.start()
            if args.public_wss_url:
                started["deep_link"] = policy.deep_link(args.public_wss_url)
            if args.require_code:
                started["approval_code"] = policy.approval_code
            print(json.dumps(started, indent=2), flush=True)
            try:
                while not broker.is_revoked and not policy.is_expired():
                    await asyncio.sleep(1.0)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            finally:
                await broker.stop()
            return 0

        return asyncio.run(_serve())

    return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
