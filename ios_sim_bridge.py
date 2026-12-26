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
import threading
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
        self._consecutive_failures: int = 0
        self._build_lock = threading.Lock()
        self._build_started = False
        self._build_done = False
        if self.enabled:
            self.warm_async()

    @staticmethod
    def _cached_binary_path() -> Path | None:
        if not _SOURCE_PATH.is_file():
            return None
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
        digest = hashlib.sha256(_SOURCE_PATH.read_bytes()).hexdigest()[:12]
        cache_dir = Path(tempfile.gettempdir()) / "uita-sim-bridge-cache"
        out_bin = cache_dir / f"uita-sim-bridge-{digest}-{arch}"
        if out_bin.is_file() and os.access(out_bin, os.X_OK):
            return out_bin
        return None

    def warm_async(self) -> None:
        """Pre-compile the Simulator bridge binary off the request path so first tree.snapshot never blocks on clang."""
        if not self.enabled or self._disabled_reason is not None:
            return
        cached = self._cached_binary_path()
        if cached is not None:
            self._binary = cached
            self._build_done = True
            return
        with self._build_lock:
            if self._build_started:
                return
            self._build_started = True

        def _worker():
            try:
                built = self._build_binary()
                self._binary = built
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                self._disabled_reason = f"build_failed:{str(exc)[:180]}"
            finally:
                self._build_done = True

        threading.Thread(target=_worker, name="uita-sim-bridge-build", daemon=True).start()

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

    @staticmethod
    def _read_ready_line(stream, deadline: float) -> str | None:
        """Byte-level bounded line read so a partial stdout line without newline can never hang past deadline."""
        if stream is None or not hasattr(stream, "fileno"):
            return None
        try:
            fd = stream.fileno()
        except (OSError, ValueError, TypeError):
            return None
        buf = bytearray()
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], min(0.1, rem))
            if not ready:
                return ""
            chunk = os.read(fd, 4096)
            if not chunk:
                return None
            buf.extend(chunk)
            nl = buf.find(b"\n")
            if nl != -1:
                return bytes(buf[:nl]).decode("utf-8", errors="replace").strip()

    def _ensure_started(self, timeout_s: float = 3.0) -> bool:
        if not self.enabled or self._disabled_reason is not None:
            return False
        if self._proc is not None and self._proc.poll() is None and self._socket_path and self._socket_path.exists():
            return True
        if self._binary is None:
            cached = self._cached_binary_path()
            if cached is not None:
                self._binary = cached
            else:
                # Never compile Objective-C synchronously on a live tree.snapshot request;
                # warm_async() builds in the background while AXe serves the initial snapshots.
                self.warm_async()
                return False
        self.stop_process()
        try:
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
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            deadline = time.monotonic() + max(0.2, float(timeout_s))
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    self._disabled_reason = f"exited:{self._proc.returncode}"
                    self.stop_process()
                    return False
                line = self._read_ready_line(self._proc.stdout, min(deadline, time.monotonic() + 0.15))
                if line and line.startswith("UITA_SIM_BRIDGE_READY"):
                    return True
                if self._socket_path.exists():
                    return True
            self._consecutive_failures += 1
            if self._consecutive_failures >= 2:
                self._disabled_reason = "start_timeout"
            self.stop_process()
            return False
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self._disabled_reason = str(exc)[:200]
            self.stop_process()
            return False

    def _connect(self, timeout_s: float = 2.0) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout_s)
            sock.connect(str(self._socket_path))
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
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

    def _request(self, payload: dict, timeout_s: float = 3.5, *, deadline: float | None = None) -> dict | None:
        now = time.monotonic()
        eff_timeout = float(timeout_s)
        if deadline is not None:
            rem = deadline - now
            if rem <= 0.15:
                return None
            eff_timeout = min(eff_timeout, rem)
        if not self._ensure_started(timeout_s=min(3.0, eff_timeout)):
            return None
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.15:
                return None
            eff_timeout = min(eff_timeout, rem)
        wire = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        frame = struct.pack(">I", len(wire)) + wire
        try:
            sock = self._connect(timeout_s=min(eff_timeout, 2.0))
            sock.settimeout(eff_timeout)
            sock.sendall(frame)
            hdr = self._read_exact(sock, 4)
            length = struct.unpack(">I", hdr)[0]
            if length == 0 or length > _MAX_FRAME_BYTES:
                raise ValueError(f"Invalid bridge response length: {length}")
            body = self._read_exact(sock, length)
            self._consecutive_failures = 0
            return json.loads(body.decode("utf-8"))
        except (OSError, ValueError):
            self._consecutive_failures += 1
            if self._consecutive_failures >= 2:
                self._disabled_reason = "request_timeout"
            # Kill a potentially stuck bridge process immediately so it cannot wedge AXRuntime.
            self.stop_process()
            return None

    def snapshot(self, *, max_depth: int = 48, max_nodes: int = 2500, deadline: float | None = None) -> dict | None:
        """Return {'roots': [...], 'pid': int, 'hasRemote': bool, 'truncated': bool} or None to fall back."""
        resp = self._request(
            {"cmd": "snapshot", "maxDepth": int(max_depth), "maxNodes": int(max_nodes)},
            timeout_s=3.5,
            deadline=deadline,
        )
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        roots = resp.get("roots")
        if not isinstance(roots, list) or not roots:
            return None
        return resp

    def stop_process(self) -> None:
        self._disconnect()
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.4)
                    except (OSError, subprocess.SubprocessError):
                        try:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        except (OSError, subprocess.SubprocessError):
                            pass
                else:
                    try:
                        proc.wait(timeout=0.5)
                    except (OSError, subprocess.SubprocessError):
                        pass
            finally:
                for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except (OSError, ValueError):
                            pass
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
