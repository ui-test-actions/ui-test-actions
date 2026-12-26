"""Pure-stdlib direct TCP client for the local Android ADB server (`127.0.0.1:5037`).

Eliminates per-call `adb` CLI subprocess forks (~15-30 ms each) for hot paths
such as `exec-out screencap` and `adb shell <cmd>` (via ADB Shell v2 with exact
exit codes and zero CR/LF translation).

Automatically honors `ADB_SERVER_SOCKET` and `ANDROID_ADB_SERVER_PORT`, can be
disabled with `UI_TEST_ADB_WIRE=0`, and raises `AdbWireUnavailable` whenever
the ADB server is not listening or rejects the protocol so callers fall back
cleanly to the `adb` CLI binary.
"""

from __future__ import annotations

import os
import socket
import struct
import time


class AdbWireUnavailable(RuntimeError):
    """Raised when direct ADB server TCP transport is unavailable; caller should fall back to `adb` CLI."""


class AdbWireInterrupted(AdbWireUnavailable):
    """Raised when an ADB shell command disconnected after OKAY dispatch (outcome unknown; do not replay)."""


def resolve_adb_server_address() -> tuple[str, int] | None:
    """Resolve the ADB server TCP (host, port) from environment variables, or None if disabled/non-TCP."""
    if os.environ.get("UI_TEST_ADB_WIRE", "1") == "0":
        return None
    raw_sock = os.environ.get("ADB_SERVER_SOCKET", "").strip()
    if raw_sock:
        if not raw_sock.startswith("tcp:"):
            return None
        target = raw_sock[4:]
        if ":" in target:
            host, port_s = target.rsplit(":", 1)
            host = host.strip("[]") or "127.0.0.1"
        else:
            host, port_s = "127.0.0.1", target
        try:
            port = int(port_s)
        except ValueError:
            return None
        return (host, port) if 1 <= port <= 65535 else None
    port_env = os.environ.get("ANDROID_ADB_SERVER_PORT", "").strip()
    if port_env:
        try:
            port = int(port_env)
        except ValueError:
            return None
        return ("127.0.0.1", port) if 1 <= port <= 65535 else None
    return ("127.0.0.1", 5037)


def _remaining_timeout(deadline: float, total_timeout: float, label: str) -> float:
    rem = deadline - time.monotonic()
    if rem <= 0:
        raise TimeoutError(f"ADB {label} timed out after {total_timeout}s")
    return rem


def _recv_exact(
    sock: socket.socket,
    count: int,
    *,
    deadline: float | None = None,
    total_timeout: float = 20.0,
    label: str = "wire",
) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        if deadline is not None:
            sock.settimeout(_remaining_timeout(deadline, total_timeout, label))
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise EOFError("ADB server closed connection unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _send_cmd(
    sock: socket.socket,
    cmd: str,
    *,
    deadline: float | None = None,
    total_timeout: float = 20.0,
    label: str = "wire",
) -> None:
    payload = cmd.encode("utf-8")
    if len(payload) > 0xFFFF:
        raise AdbWireUnavailable(f"ADB command payload exceeds 65535 bytes ({len(payload)})")
    if deadline is not None:
        sock.settimeout(_remaining_timeout(deadline, total_timeout, label))
    header = f"{len(payload):04x}".encode("ascii")
    sock.sendall(header + payload)
    status = _recv_exact(sock, 4, deadline=deadline, total_timeout=total_timeout, label=label)
    if status == b"OKAY":
        return
    if status == b"FAIL":
        try:
            err_len = int(
                _recv_exact(sock, 4, deadline=deadline, total_timeout=total_timeout, label=label).decode("ascii"),
                16,
            )
            err_msg = (
                _recv_exact(sock, err_len, deadline=deadline, total_timeout=total_timeout, label=label).decode(
                    "utf-8", errors="replace"
                )
                if err_len > 0 else "unknown"
            )
        except (ValueError, UnicodeDecodeError) as exc:
            raise AdbWireUnavailable(f"Malformed ADB FAIL reply: {exc}") from None
        raise AdbWireUnavailable(f"ADB server rejected {cmd.split(':', 1)[0]}: {err_msg}")
    raise AdbWireUnavailable(f"Unexpected ADB server status: {status!r}")


def _open_transport(serial: str, *, timeout: float, deadline: float | None = None) -> socket.socket:
    addr = resolve_adb_server_address()
    if addr is None:
        raise AdbWireUnavailable("ADB direct wire transport disabled")
    conn_timeout = min(timeout, 3.0)
    if deadline is not None:
        conn_timeout = min(conn_timeout, _remaining_timeout(deadline, timeout, "connect"))
    try:
        sock = socket.create_connection(addr, timeout=conn_timeout)
    except OSError as exc:
        raise AdbWireUnavailable(f"ADB server unreachable at {addr}: {exc}") from None
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(timeout)
        _send_cmd(sock, f"host:transport:{serial}", deadline=deadline, total_timeout=timeout, label="transport")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def exec_out(serial: str, command: str, *, timeout: float = 20.0) -> bytes:
    """Run `adb -s <serial> exec-out <command>` directly over TCP and return raw binary stdout."""
    deadline = time.monotonic() + max(0.1, float(timeout))
    sock = _open_transport(serial, timeout=timeout, deadline=deadline)
    try:
        sock.settimeout(_remaining_timeout(deadline, timeout, "exec-out"))
        _send_cmd(sock, f"exec:{command}", deadline=deadline, total_timeout=timeout, label="exec-out")
        chunks: list[bytes] = []
        while True:
            sock.settimeout(_remaining_timeout(deadline, timeout, "exec-out"))
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except socket.timeout:
        raise TimeoutError(f"ADB exec-out timed out after {timeout}s") from None
    except (OSError, EOFError) as exc:
        raise AdbWireUnavailable(f"ADB exec-out failed: {exc}") from None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def shell_v2(serial: str, command: str, *, timeout: float = 20.0) -> tuple[int, bytes, bytes]:
    """Run `adb -s <serial> shell <command>` using ADB Shell v2 protocol.

    Returns `(exit_code, stdout_bytes, stderr_bytes)` with zero subprocess overhead.
    """
    deadline = time.monotonic() + max(0.1, float(timeout))
    sock = _open_transport(serial, timeout=timeout, deadline=deadline)
    dispatched = False
    try:
        sock.settimeout(_remaining_timeout(deadline, timeout, "shell_v2"))
        _send_cmd(sock, f"shell,v2,TERM=dumb:{command}", deadline=deadline, total_timeout=timeout, label="shell_v2")
        dispatched = True
        stdout_parts: list[bytes] = []
        stderr_parts: list[bytes] = []
        exit_code = None
        while True:
            try:
                hdr = _recv_exact(sock, 5, deadline=deadline, total_timeout=timeout, label="shell_v2")
            except EOFError:
                break
            pkt_id = hdr[0]
            pkt_len = struct.unpack("<I", hdr[1:5])[0]
            data = (
                _recv_exact(sock, pkt_len, deadline=deadline, total_timeout=timeout, label="shell_v2")
                if pkt_len > 0 else b""
            )
            if pkt_id == 1:
                stdout_parts.append(data)
            elif pkt_id == 2:
                stderr_parts.append(data)
            elif pkt_id == 3:
                exit_code = data[0] if data else 0
                break
        if exit_code is None:
            raise AdbWireInterrupted("ADB shell_v2 closed before exit packet")
        return exit_code, b"".join(stdout_parts), b"".join(stderr_parts)
    except socket.timeout:
        raise TimeoutError(f"ADB shell_v2 timed out after {timeout}s") from None
    except AdbWireUnavailable:
        raise
    except (OSError, EOFError) as exc:
        if dispatched:
            raise AdbWireInterrupted(f"ADB shell_v2 interrupted after dispatch: {exc}") from None
        raise AdbWireUnavailable(f"ADB shell_v2 failed: {exc}") from None
    finally:
        try:
            sock.close()
        except OSError:
            pass
