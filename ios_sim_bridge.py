"""Host controller for the clean-room iOS Simulator native AX snapshot bridge.

Lazily compiles `ios_sim_bridge/uita_sim_bridge.m` using `xcrun --sdk iphonesimulator clang`
(cached by SHA-256 of source), spawns it inside the target iOS Simulator via
`xcrun simctl spawn <udid>`, and serves length-prefixed JSON snapshots over a persistent
Unix domain socket (~15-60 ms per snapshot). Automatically falls back to AXe / XCTest if
unavailable or when remote XPC system UI (e.g. UIDocumentPickerViewController) is active.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import select
import socket
import struct
import subprocess
import tempfile
import time


_MAX_FRAME_BYTES = 16 * 1024 * 1024
_SOURCE_PATH = Path(__file__).resolve().parent / "ios_sim_bridge" / "uita_sim_bridge.m"


class IosSimulatorSnapshotBridge:
    def __init__(self, udid: str, *, enabled: bool | None = None):
        self.udid = udid
        self.enabled = (
            enabled
            if enabled is not None
            else (platform.system() == "Darwin" and os.environ.get("UI_TEST_IOS_SIM_BRIDGE", "1") != "0")
        )
        self._binary: Path | None = None
        self._socket_path: Path | None = None
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._disabled_reason: str | None = None

    @staticmethod
    def _build_binary() -> Path:
        if not _SOURCE_PATH.is_file():
            raise RuntimeError("ios_sim_bridge/uita_sim_bridge.m not found")
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
        digest = hashlib.sha256(_SOURCE_PATH.read_bytes()).hexdigest()[:12]
        cache_dir = Path(tempfile.gettempdir()) / "uita-sim-bridge-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_bin = cache_dir / f"uita-sim-bridge-{digest}-{arch}"
        if out_bin.is_file() and os.access(out_bin, os.X_OK):
            return out_bin
        tmp_bin = cache_dir / f"uita-sim-bridge-{digest}-{arch}.{os.getpid()}.tmp"
        cmd = [
            "xcrun", "--sdk", "iphonesimulator", "clang",
            "-arch", arch,
            "-mios-simulator-version-min=15.0",
            "-fobjc-arc",
            "-framework", "Foundation",
            "-framework", "CoreGraphics",
            str(_SOURCE_PATH),
            "-o", str(tmp_bin),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        if res.returncode != 0 or not tmp_bin.is_file():
            try:
                tmp_bin.unlink(missing_ok=True)
            except OSError:
                pass
            raise RuntimeError(f"clang build failed: {(res.stderr or res.stdout)[:240]}")
        tmp_bin.chmod(0o755)
        tmp_bin.replace(out_bin)
        return out_bin

    def _disconnect(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _ensure_started(self, timeout_s: float = 8.0) -> bool:
        if not self.enabled or self._disabled_reason is not None:
            return False
        if self._proc is not None and self._proc.poll() is None and self._socket_path and self._socket_path.exists():
            return True
        self.stop_process()
        try:
            if self._binary is None:
                self._binary = self._build_binary()
            sock_dir = Path(tempfile.gettempdir()) / "uita-sb"
            sock_dir.mkdir(parents=True, exist_ok=True)
            short_id = hashlib.sha256(f"{self.udid}:{os.getpid()}:{time.monotonic_ns()}".encode()).hexdigest()[:12]
            self._socket_path = sock_dir / f"sb-{short_id}.sock"
            try:
                self._socket_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._proc = subprocess.Popen(
                ["xcrun", "simctl", "spawn", self.udid, str(self._binary), str(self._socket_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    err = (self._proc.stderr.read() if self._proc.stderr else "")[:240]
                    self._disabled_reason = f"exited:{self._proc.returncode}:{err.strip()}"
                    return False
                if self._proc.stdout and select.select([self._proc.stdout], [], [], 0.1)[0]:
                    line = self._proc.stdout.readline().strip()
                    if line.startswith("UITA_SIM_BRIDGE_READY"):
                        return True
                if self._socket_path.exists():
                    return True
            self.stop_process()
            return False
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self._disabled_reason = str(exc)[:200]
            self.stop_process()
            return False

    def _connect(self, timeout_s: float = 3.0) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout_s)
        sock.connect(str(self._socket_path))
        self._sock = sock
        return sock

    @staticmethod
    def _read_exact(sock: socket.socket, n: int) -> bytes:
        chunks = []
        remaining = n
        while remaining > 0:
            chunk = sock.recv(remaining)
            if not chunk:
                raise ConnectionResetError("iOS simulator snapshot bridge closed connection")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _request(self, payload: dict, timeout_s: float = 6.0) -> dict | None:
        if not self._ensure_started():
            return None
        wire = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        frame = struct.pack(">I", len(wire)) + wire
        for attempt in range(2):
            try:
                sock = self._connect(timeout_s=min(timeout_s, 3.0))
                sock.settimeout(timeout_s)
                sock.sendall(frame)
                hdr = self._read_exact(sock, 4)
                length = struct.unpack(">I", hdr)[0]
                if length == 0 or length > _MAX_FRAME_BYTES:
                    raise ValueError(f"Invalid bridge response length: {length}")
                body = self._read_exact(sock, length)
                return json.loads(body.decode("utf-8"))
            except (OSError, ValueError):
                self._disconnect()
                if attempt == 0 and self._ensure_started():
                    continue
                return None
        return None

    def snapshot(self, *, max_depth: int = 48, max_nodes: int = 2500) -> dict | None:
        """Return {'roots': [...], 'pid': int, 'hasRemote': bool, 'truncated': bool} or None to fall back."""
        resp = self._request({"cmd": "snapshot", "maxDepth": int(max_depth), "maxNodes": int(max_nodes)}, timeout_s=6.0)
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        roots = resp.get("roots")
        if not isinstance(roots, list) or not roots:
            return None
        return resp

    def stop_process(self) -> None:
        self._disconnect()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2)
            except (OSError, subprocess.SubprocessError):
                try:
                    self._proc.kill()
                except OSError:
                    pass
        self._proc = None
        if self._socket_path is not None:
            try:
                self._socket_path.unlink(missing_ok=True)
            except OSError:
                pass

    def close(self) -> None:
        try:
            if self._sock is not None:
                self._request({"cmd": "quit"}, timeout_s=1.0)
        except Exception:
            pass
        self.stop_process()
