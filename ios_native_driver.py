"""Native iOS 27+ runner-free automation, WAN tunnel tuning, and in-tunnel XCTest forwarding.

Provides three complementary building blocks on top of `pymobiledevice3` (`>= 11.69.0`) over
`UserspaceRsdTunnel` (no root, no TUN, works on Linux/macOS/Windows):

1. `apply_wan_pytcp_tuning(...)` — Coordinated, thread-safe WAN/DERP sysctl tuning for
   `UserspaceRsdTunnel`'s `pmd_pytcp` stack (raising `MIN_RTO_MS` and `NUDGE_DELAY` so bulk IPA
   uploads over 150–450 ms WAN/DERP links do not suffer spurious 200 ms RTO storms).
2. `RsdLoopbackForwarder` — Exposes a bounded local `127.0.0.1:<ephemeral_port>` TCP server that
   relays connections to `await rsd.create_service_connection(remote_port)` *inside* Apple's
   encrypted RemotePairing `UserspaceRsdTunnel`, with strict shutdown ordering, concurrency caps,
   idle timeouts, clean EOF half-close, and immediate abort on transport errors.
3. `NativeIos27Session` — Runner-free, zero-signing iOS 27+ automation backend using Apple's
   native CoreDevice & DVT RSD services (`ScreenCaptureService`, `DeviceInfoService`,
   `UniversalHIDServiceService` inside `touch_session()`, `PasteboardService`, and diagnostic
   `AccessibilityAudit`), while honestly reporting `atomic_semantic_tree_supported=False` so
   full semantic automation retains `UitaXCTestRunner` in hybrid mode.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
import math
import socket
import struct
import threading
import time
from typing import Any, AsyncIterator

from remote_device import redact_remote_secrets


# Well-known RSD service names for capability probing
RSD_SVC_SCREEN_CAPTURE = "com.apple.coredevice.screencaptureservice"
RSD_SVC_DISPLAY = "com.apple.coredevice.displayservice"
RSD_SVC_UNIVERSAL_HID = "com.apple.coredevice.hid.universalhidservice"
RSD_SVC_INDIGO_HID = "com.apple.coredevice.hid.indigo"
RSD_SVC_PASTEBOARD = "com.apple.coredevice.pasteboardservice"
RSD_SVC_APP_SERVICE = "com.apple.coredevice.appservice"
RSD_SVC_DEVICE_INFO = "com.apple.coredevice.deviceinfo"
RSD_SVC_DEVICE_CONTROL = "com.apple.coredevice.devicecontrol"
RSD_SVC_DVT = "com.apple.instruments.dtservicehub"
RSD_SVC_AX_AUDIT = "com.apple.accessibility.axAuditDaemon.remoteserver.shim.remote"
RSD_SVC_REMOTE_AX = "com.apple.accessibility.axAuditDaemon.remoteAXService"
RSD_SVC_DIAGNOSTICS = "com.apple.mobile.diagnostics_relay.shim.remote"
RSD_SVC_STREAMING_ZIP = "com.apple.streaming_zip_conduit.shim.remote"
RSD_SVC_TESTMANAGERD = "com.apple.dt.testmanagerd.remote"

_WAN_TUNING_LOCK = threading.Lock()
_WAN_TUNING_REFCOUNT = 0
_WAN_TUNING_ACTIVE_CFG: dict[str, Any] | None = None
_WAN_TUNING_ORIGINALS: dict[str, Any] | None = None


def png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a PNG IHDR header without external dependencies."""
    if not raw or len(raw) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    if raw[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    return (int(w), int(h)) if w > 0 and h > 0 else None


def jpeg_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a JPEG SOF marker without external dependencies."""
    if not raw or len(raw) < 4 or not raw.startswith(b"\xff\xd8"):
        return None
    idx = 2
    n = len(raw)
    while idx + 3 < n:
        if raw[idx] != 0xFF:
            idx += 1
            continue
        while idx < n and raw[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = raw[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if idx + 1 >= n:
            break
        seg_len = struct.unpack(">H", raw[idx:idx + 2])[0]
        if seg_len < 2 or idx + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            if seg_len >= 7:
                h, w = struct.unpack(">HH", raw[idx + 3:idx + 7])
                return (int(w), int(h)) if w > 0 and h > 0 else None
            break
        idx += seg_len
    return None


def image_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from PNG or JPEG bytes without external dependencies."""
    return png_dimensions(raw) or jpeg_dimensions(raw)


def point_to_hid_u16(
    x: float,
    y: float,
    viewport_width: float,
    viewport_height: float,
) -> tuple[int, int]:
    """Convert finite viewport point coordinates to UniversalHID 0..65535 normalized uint16 coordinates."""
    fx, fy = float(x), float(y)
    vw, vh = float(viewport_width), float(viewport_height)
    if not (math.isfinite(fx) and math.isfinite(fy)):
        raise ValueError(f"HID coordinates must be finite numbers, got ({x!r}, {y!r})")
    if not (math.isfinite(vw) and math.isfinite(vh)) or vw <= 0.0 or vh <= 0.0:
        raise ValueError(f"Invalid viewport dimensions: {viewport_width!r}x{viewport_height!r}")
    nx = max(0.0, min(1.0, fx / vw))
    ny = max(0.0, min(1.0, fy / vh))
    return (round(nx * 65535.0), round(ny * 65535.0))


def probe_rsd_capabilities(rsd: Any) -> dict[str, Any]:
    """Inspect discovered RSD services and summarize native iOS 27+ & XCTest capabilities."""
    peer_info = getattr(rsd, "peer_info", None) or {}
    raw_services = peer_info.get("Services") if isinstance(peer_info, dict) else None
    if not isinstance(raw_services, dict):
        raw_services = getattr(rsd, "services", None) or {}
    services = set(str(k) for k in raw_services.keys())

    has_screen_capture = RSD_SVC_SCREEN_CAPTURE in services
    has_display = RSD_SVC_DISPLAY in services
    has_universal_hid = RSD_SVC_UNIVERSAL_HID in services
    has_indigo_hid = RSD_SVC_INDIGO_HID in services
    has_pasteboard = RSD_SVC_PASTEBOARD in services
    has_app_service = RSD_SVC_APP_SERVICE in services
    has_device_info = RSD_SVC_DEVICE_INFO in services
    has_device_control = RSD_SVC_DEVICE_CONTROL in services
    has_dvt = RSD_SVC_DVT in services or any("instruments" in s.lower() for s in services)
    has_ax_audit = RSD_SVC_AX_AUDIT in services or any("axauditdaemon.remoteserver" in s.lower() for s in services)
    has_remote_ax = RSD_SVC_REMOTE_AX in services
    has_diagnostics = RSD_SVC_DIAGNOSTICS in services or any("diagnostics_relay" in s.lower() for s in services)
    has_streaming_zip = RSD_SVC_STREAMING_ZIP in services
    has_testmanagerd = RSD_SVC_TESTMANAGERD in services or any("testmanagerd" in s.lower() for s in services)

    return {
        "service_count": len(services),
        "product_version": getattr(rsd, "product_version", None),
        "coredevice_screen_capture": has_screen_capture,
        "coredevice_display_stream": has_display,
        "coredevice_universal_hid": has_universal_hid,
        "coredevice_indigo_hid": has_indigo_hid,
        "coredevice_pasteboard": has_pasteboard,
        "coredevice_app_service": has_app_service,
        "coredevice_device_info": has_device_info,
        "coredevice_orientation": has_device_control,
        "dvt_instruments": has_dvt,
        "ax_audit": has_ax_audit,
        "remote_ax_service": has_remote_ax,
        "diagnostics_relay": has_diagnostics,
        "streaming_zip_conduit": has_streaming_zip,
        "testmanagerd": has_testmanagerd,
        "native_runner_free_touch_supported": bool(has_display and has_universal_hid),
        "native_runner_free_screenshot_supported": bool(has_screen_capture or has_dvt),
        "native_bulk_ax_tree_supported": bool(has_remote_ax),
        "atomic_semantic_tree_supported": bool(has_remote_ax),
        "xctest_hybrid_supported": bool(has_testmanagerd),
    }


@contextmanager
def apply_wan_pytcp_tuning(
    *,
    enabled: bool = True,
    min_rto_ms: int = 600,
    nudge_delay_s: float = 0.05,
    probe_timer_ms: int = 4000,
    base_mss_seed: int = 1200,
    mtu_probing: int = 0,
    remotexpc_handshake_timeout_s: float = 15.0,
    remotepairing_connect_timeout_s: float = 20.0,
):
    """Reference-counted, thread-safe WAN/DERP sysctl & RemoteXPC tuning for `UserspaceRsdTunnel`.

    Coordinated across overlapping contexts: identical active parameters share the single patched
    configuration safely, incompatible simultaneous parameters raise `RuntimeError`, and the
    original module attributes are restored cleanly only when the last active context exits.
    """
    global _WAN_TUNING_REFCOUNT, _WAN_TUNING_ACTIVE_CFG, _WAN_TUNING_ORIGINALS
    if not enabled:
        yield {"applied": False}
        return
    try:
        from pymobiledevice3.remote import userspace_tunnel as ut
    except ImportError:
        yield {"applied": False, "reason": "pymobiledevice3_not_installed"}
        return
    try:
        from pymobiledevice3.remote import remotexpc as rxpc
    except ImportError:
        rxpc = None

    cfg = {
        "min_rto_ms": max(200, min(5000, int(min_rto_ms))),
        "nudge_delay_s": max(0.02, min(2.0, float(nudge_delay_s))),
        "probe_timer_ms": max(1500, min(30000, int(probe_timer_ms))),
        "base_mss_seed": max(1100, min(1400, int(base_mss_seed))),
        "mtu_probing": 0 if int(mtu_probing) <= 0 else min(2, int(mtu_probing)),
        "remotexpc_handshake_timeout_s": max(3.0, min(60.0, float(remotexpc_handshake_timeout_s))),
        "remotepairing_connect_timeout_s": max(5.0, min(60.0, float(remotepairing_connect_timeout_s))),
    }

    with _WAN_TUNING_LOCK:
        if _WAN_TUNING_REFCOUNT > 0:
            if _WAN_TUNING_ACTIVE_CFG != cfg:
                raise RuntimeError(
                    "Conflicting simultaneous WAN PyTCP tuning configurations requested "
                    f"(active={_WAN_TUNING_ACTIVE_CFG}, requested={cfg})."
                )
            _WAN_TUNING_REFCOUNT += 1
        else:
            orig_sysctls_fn = getattr(ut, "throughput_sysctls", None)
            _WAN_TUNING_ORIGINALS = {
                "MIN_RTO_MS": getattr(ut, "MIN_RTO_MS", 200),
                "NUDGE_DELAY": getattr(ut, "NUDGE_DELAY", 0.02),
                "PROBE_TIMER_MS": getattr(ut, "PROBE_TIMER_MS", 1500),
                "BASE_MSS_SEED": getattr(ut, "BASE_MSS_SEED", 1400),
                "REMOTEPAIRING_CONNECT_TIMEOUT": getattr(ut, "REMOTEPAIRING_CONNECT_TIMEOUT", 5.0),
                "throughput_sysctls": orig_sysctls_fn,
                "rxpc_mod": rxpc,
                "FIRST_REPLY_TIMEOUT": getattr(rxpc, "FIRST_REPLY_TIMEOUT", 3) if rxpc is not None else None,
            }
            ut.MIN_RTO_MS = cfg["min_rto_ms"]
            ut.NUDGE_DELAY = cfg["nudge_delay_s"]
            ut.PROBE_TIMER_MS = cfg["probe_timer_ms"]
            ut.BASE_MSS_SEED = cfg["base_mss_seed"]
            if hasattr(ut, "REMOTEPAIRING_CONNECT_TIMEOUT"):
                ut.REMOTEPAIRING_CONNECT_TIMEOUT = cfg["remotepairing_connect_timeout_s"]
            if rxpc is not None and hasattr(rxpc, "FIRST_REPLY_TIMEOUT"):
                rxpc.FIRST_REPLY_TIMEOUT = cfg["remotexpc_handshake_timeout_s"]

            def _wan_throughput_sysctls() -> dict[str, Any]:
                base = orig_sysctls_fn() if callable(orig_sysctls_fn) else {}
                base["tcp.rto.min_ms"] = cfg["min_rto_ms"]
                base["tcp.default.base_mss"] = cfg["base_mss_seed"]
                base["tcp.default.mtu_probing"] = cfg["mtu_probing"]
                base["tcp.plpmtud.default.probe_timer_ms"] = cfg["probe_timer_ms"]
                return base

            if callable(orig_sysctls_fn):
                ut.throughput_sysctls = _wan_throughput_sysctls
            _WAN_TUNING_ACTIVE_CFG = dict(cfg)
            _WAN_TUNING_REFCOUNT = 1

    try:
        yield {"applied": True, **cfg}
    finally:
        with _WAN_TUNING_LOCK:
            _WAN_TUNING_REFCOUNT = max(0, _WAN_TUNING_REFCOUNT - 1)
            if _WAN_TUNING_REFCOUNT == 0 and _WAN_TUNING_ORIGINALS is not None:
                orig = _WAN_TUNING_ORIGINALS
                ut.MIN_RTO_MS = orig["MIN_RTO_MS"]
                ut.NUDGE_DELAY = orig["NUDGE_DELAY"]
                ut.PROBE_TIMER_MS = orig["PROBE_TIMER_MS"]
                ut.BASE_MSS_SEED = orig["BASE_MSS_SEED"]
                if hasattr(ut, "REMOTEPAIRING_CONNECT_TIMEOUT"):
                    ut.REMOTEPAIRING_CONNECT_TIMEOUT = orig["REMOTEPAIRING_CONNECT_TIMEOUT"]
                if callable(orig["throughput_sysctls"]):
                    ut.throughput_sysctls = orig["throughput_sysctls"]
                if orig["rxpc_mod"] is not None and orig["FIRST_REPLY_TIMEOUT"] is not None:
                    orig["rxpc_mod"].FIRST_REPLY_TIMEOUT = orig["FIRST_REPLY_TIMEOUT"]
                _WAN_TUNING_ORIGINALS = None
                _WAN_TUNING_ACTIVE_CFG = None


class RsdLoopbackForwarder:
    """Forwards a bounded local `127.0.0.1:<ephemeral_port>` listener into an encrypted RSD tunnel port.

    Tracks the complete client lifecycle (including the RSD dial), enforces concurrency and idle
    deadlines, preserves clean EOF half-close while aborting both pumps on transport errors, and
    cancels all client tasks *before* awaiting server closure so `close()` never hangs.
    """

    def __init__(
        self,
        rsd: Any,
        remote_port: int,
        *,
        connect_timeout_s: float = 10.0,
        idle_timeout_s: float = 120.0,
        max_concurrent_connections: int = 16,
    ):
        self.rsd = rsd
        self.remote_port = int(remote_port)
        self.connect_timeout_s = max(1.0, float(connect_timeout_s))
        self.idle_timeout_s = max(5.0, float(idle_timeout_s))
        self.max_concurrent_connections = max(1, int(max_concurrent_connections))
        self._server: asyncio.AbstractServer | None = None
        self._client_tasks: set[asyncio.Task[Any]] = set()
        self._closing = False
        self.local_port: int = 0
        self.connections_accepted: int = 0
        self.connections_rejected: int = 0
        self.connections_failed: int = 0
        self.bytes_tx: int = 0
        self.bytes_rx: int = 0

    @property
    def local_url(self) -> str:
        if not self.local_port:
            raise RuntimeError("RsdLoopbackForwarder is not started.")
        return f"http://127.0.0.1:{self.local_port}"

    async def start(self) -> int:
        if self._server is not None:
            return self.local_port
        self._closing = False
        self._server = await asyncio.start_server(
            self._on_accept,
            host="127.0.0.1",
            port=0,
        )
        sock = self._server.sockets[0]
        self.local_port = int(sock.getsockname()[1])
        return self.local_port

    def _on_accept(self, local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter) -> None:
        if self._closing or len(self._client_tasks) >= self.max_concurrent_connections:
            self.connections_rejected += 1
            with suppress(Exception):
                local_writer.close()
            return
        sock = local_writer.get_extra_info("socket")
        if sock is not None:
            with suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        task = asyncio.create_task(self._handle_client(local_reader, local_writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def _handle_client(self, local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter) -> None:
        self.connections_accepted += 1
        remote_conn: Any = None
        remote_writer: Any = None
        pumps: list[asyncio.Task[Any]] = []
        try:
            remote_conn = await asyncio.wait_for(
                self.rsd.create_service_connection(self.remote_port),
                timeout=self.connect_timeout_s,
            )
            remote_reader = getattr(remote_conn, "reader", None)
            remote_writer = getattr(remote_conn, "writer", None)
            if remote_reader is None or remote_writer is None:
                raise RuntimeError("RSD service connection did not expose async reader/writer streams.")

            async def _pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter, is_tx: bool) -> None:
                while True:
                    chunk = await asyncio.wait_for(src.read(262144), timeout=self.idle_timeout_s)
                    if not chunk:
                        # Legitimate EOF: half-close destination so peer can still finish its reply.
                        with suppress(Exception):
                            if dst.can_write_eof():
                                dst.write_eof()
                        return
                    if is_tx:
                        self.bytes_tx += len(chunk)
                    else:
                        self.bytes_rx += len(chunk)
                    dst.write(chunk)
                    await asyncio.wait_for(dst.drain(), timeout=self.idle_timeout_s)

            t_tx = asyncio.create_task(_pump(local_reader, remote_writer, True))
            t_rx = asyncio.create_task(_pump(remote_reader, local_writer, False))
            pumps = [t_tx, t_rx]
            pending: set[asyncio.Task[Any]] = {t_tx, t_rx}
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    if finished.cancelled():
                        continue
                    exc = finished.exception()
                    if exc is not None:
                        # Transport error or idle timeout in one direction -> abort peer pump immediately!
                        self.connections_failed += 1
                        for other in pending:
                            other.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        pending.clear()
                        break
        except asyncio.CancelledError:
            for p in pumps:
                p.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
            raise
        except Exception:
            self.connections_failed += 1
            for p in pumps:
                p.cancel()
            if pumps:
                await asyncio.gather(*pumps, return_exceptions=True)
        finally:
            with suppress(BaseException):
                local_writer.close()
            try:
                if remote_conn is not None:
                    with suppress(BaseException):
                        await asyncio.wait_for(remote_conn.close(), timeout=0.5)
                if remote_writer is not None:
                    with suppress(BaseException):
                        remote_writer.close()
            finally:
                with suppress(BaseException):
                    await asyncio.wait_for(local_writer.wait_closed(), timeout=0.5)

    async def close(self) -> None:
        self._closing = True
        srv, self._server = self._server, None
        if srv is not None:
            srv.close()
        # Cancel & await ALL active client tasks BEFORE srv.wait_closed() so shutdown never deadlocks!
        tasks = list(self._client_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._client_tasks.clear()
        if srv is not None:
            with suppress(Exception):
                await asyncio.wait_for(srv.wait_closed(), timeout=2.0)
        await asyncio.sleep(0)
        self.local_port = 0

    async def __aenter__(self) -> "RsdLoopbackForwarder":
        await self.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()


class NativeIos27Session:
    """Runner-free, zero-signing iOS 27+ automation session over an established RSD tunnel."""

    def __init__(self, rsd: Any):
        self.rsd = rsd
        self.capabilities = probe_rsd_capabilities(rsd)
        self._remote_ax: Any = None
        self._screen_capture: Any = None
        self._screen_capture_lock: asyncio.Lock | None = None
        self._screen_capture_jpeg_supported: bool | None = None

    async def _close_remote_ax(self) -> None:
        ax, self._remote_ax = self._remote_ax, None
        if ax is not None:
            with suppress(Exception):
                await ax.close()

    async def _close_screen_capture(self) -> None:
        sc, self._screen_capture = self._screen_capture, None
        if sc is not None:
            with suppress(Exception):
                aexit = getattr(sc, "__aexit__", None)
                if callable(aexit):
                    await aexit(None, None, None)
                else:
                    close_fn = getattr(sc, "close", None)
                    if callable(close_fn):
                        res = close_fn()
                        if asyncio.iscoroutine(res):
                            await res

    async def close(self) -> None:
        """Close any warm persistent native service handles (`RemoteAXServiceClient`, `ScreenCaptureService`)."""
        await self._close_remote_ax()
        await self._close_screen_capture()

    async def snapshot_tree(
        self,
        *,
        pid: int | None = None,
        hit_test_point: tuple[float, float] | None = None,
        bundle_id: str | None = None,
        max_depth: int = 32,
        max_nodes: int = 512,
        timeout_s: float = 15.0,
        keep_warm: bool = True,
    ) -> dict[str, Any]:
        """Extract a full, fast native iOS 27+ accessibility tree via `remoteAXService` (zero XCTest)."""
        from ios_native_ax import RemoteAXServiceClient

        if keep_warm:
            if self._remote_ax is None:
                self._remote_ax = RemoteAXServiceClient(
                    self.rsd,
                    connect_timeout_s=timeout_s,
                    rpc_timeout_s=timeout_s,
                )
            try:
                return await self._remote_ax.snapshot_app(
                    pid=pid,
                    hit_test_point=hit_test_point,
                    bundle_id=bundle_id,
                    max_depth=max_depth,
                    max_nodes=max_nodes,
                    timeout_s=timeout_s,
                )
            except BaseException:
                await self._close_remote_ax()
                raise
        async with RemoteAXServiceClient(self.rsd, connect_timeout_s=timeout_s, rpc_timeout_s=timeout_s) as client:
            return await client.snapshot_app(
                pid=pid,
                hit_test_point=hit_test_point,
                bundle_id=bundle_id,
                max_depth=max_depth,
                max_nodes=max_nodes,
                timeout_s=timeout_s,
            )

    async def battery_info(self, *, timeout_s: float = 10.0) -> dict[str, Any]:
        """Query physical iPhone battery level, charging state, temperature, voltage, and cycle count."""
        t0 = time.monotonic()
        errors: list[str] = []
        # 1. Preferred: DiagnosticsService over RSD (`com.apple.mobile.diagnostics_relay.shim.remote`)
        try:
            from pymobiledevice3.services.diagnostics import DiagnosticsService

            async with asyncio.timeout(timeout_s):
                async with DiagnosticsService(self.rsd) as diag:
                    info = await diag.get_battery_info()
            if info is not None:
                level = getattr(info, "level", None)
                if level is None and isinstance(info, dict):
                    level = info.get("level") or info.get("CurrentCapacity")
                return {
                    "ok": True,
                    "source": "diagnostics_relay",
                    "level": level,
                    "level_pct": level,
                    "is_charging": getattr(info, "is_charging", None) if not isinstance(info, dict) else info.get("is_charging"),
                    "external_connected": getattr(info, "external_connected", None) if not isinstance(info, dict) else info.get("external_connected"),
                    "temperature_c": getattr(info, "temperature", None) if not isinstance(info, dict) else info.get("temperature"),
                    "voltage_mv": getattr(info, "voltage", None) if not isinstance(info, dict) else info.get("voltage"),
                    "cycle_count": getattr(info, "cycle_count", None) if not isinstance(info, dict) else info.get("cycle_count"),
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                }
        except Exception as exc:
            errors.append(f"diagnostics_relay: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}")

        # 2. Fallback: Remote Lockdown `com.apple.mobile.battery` domain
        try:
            get_value = getattr(self.rsd, "get_value", None)
            if callable(get_value):
                raw = await asyncio.wait_for(get_value(domain="com.apple.mobile.battery"), timeout=timeout_s)
                if isinstance(raw, dict):
                    cap = raw.get("BatteryCurrentCapacity")
                    return {
                        "ok": cap is not None,
                        "source": "lockdown_battery_domain",
                        "level": cap,
                        "level_pct": cap,
                        "is_charging": raw.get("BatteryIsCharging"),
                        "external_connected": raw.get("ExternalConnected"),
                        "fully_charged": raw.get("FullyCharged"),
                        "temperature_c": None,
                        "voltage_mv": None,
                        "cycle_count": None,
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                    }
        except Exception as exc:
            errors.append(f"lockdown_battery: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}")

        return {
            "ok": False,
            "source": None,
            "errors": errors,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    async def display_info(self, *, timeout_s: float = 10.0) -> dict[str, Any]:
        """Query native display dimensions and lock state via CoreDevice DeviceInfoService."""
        from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display

        t0 = time.monotonic()
        async with DeviceInfoService(self.rsd) as info:
            raw_disp = await asyncio.wait_for(info.get_display_info(), timeout=timeout_s)
            lock_state: dict[str, Any] | None = None
            with suppress(Exception):
                lock_state = await asyncio.wait_for(info.get_lockstate(), timeout=timeout_s)
        selected = select_display(raw_disp) if raw_disp else {}
        return {
            "ok": bool(selected),
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "display": selected,
            "lock_state": lock_state,
        }

    async def _coredevice_capture(self, requested_format: str, *, timeout_s: float, keep_warm: bool) -> Any:
        from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService

        if self._screen_capture_lock is None:
            self._screen_capture_lock = asyncio.Lock()
        async with self._screen_capture_lock:
            if not keep_warm:
                async with ScreenCaptureService(self.rsd) as sc:
                    return await asyncio.wait_for(
                        sc.capture_screenshot(requested_format=requested_format),
                        timeout=timeout_s,
                    )
            for attempt in range(2):
                was_warm = self._screen_capture is not None
                try:
                    if self._screen_capture is None:
                        sc = ScreenCaptureService(self.rsd)
                        aenter = getattr(sc, "__aenter__", None)
                        entered = await asyncio.wait_for(aenter(), timeout=timeout_s) if callable(aenter) else sc
                        self._screen_capture = entered if entered is not None else sc
                    return await asyncio.wait_for(
                        self._screen_capture.capture_screenshot(requested_format=requested_format),
                        timeout=timeout_s,
                    )
                except BaseException as exc:
                    await self._close_screen_capture()
                    if not isinstance(exc, Exception) or not was_warm or attempt == 1:
                        raise

    async def screenshot(
        self,
        *,
        prefer: str = "coredevice",
        allow_fallback: bool = True,
        timeout_s: float = 20.0,
        requested_format: str = "png",
        keep_warm: bool = True,
    ) -> dict[str, Any]:
        """Capture a runner-free screenshot via CoreDevice ScreenCaptureService (optional DVT fallback)."""
        errors: list[str] = []
        if allow_fallback:
            order: tuple[str, ...] = ("coredevice", "dvt") if prefer == "coredevice" else ("dvt", "coredevice")
        else:
            order = (prefer,)
        want_fmt = (requested_format or "png").strip().lower()
        if want_fmt == "jpg":
            want_fmt = "jpeg"
        if want_fmt not in ("png", "jpeg"):
            want_fmt = "png"

        for backend in order:
            if backend == "coredevice" and self.capabilities.get("coredevice_screen_capture"):
                t0 = time.monotonic()
                formats = (
                    ("jpeg", "png")
                    if want_fmt == "jpeg" and self._screen_capture_jpeg_supported is not False
                    else ("png",)
                )
                for fmt in formats:
                    try:
                        resp = await self._coredevice_capture(fmt, timeout_s=timeout_s, keep_warm=keep_warm)
                        img = resp.get("image") if isinstance(resp, dict) else None
                        if isinstance(img, (bytes, bytearray)) and len(img) > 1000:
                            raw = bytes(img)
                            dims = image_dimensions(raw)
                            if dims is not None:
                                if fmt == "jpeg":
                                    self._screen_capture_jpeg_supported = raw.startswith(b"\xff\xd8")
                                actual_fmt = "jpeg" if raw.startswith(b"\xff\xd8") else str(resp.get("imageFormat") or fmt)
                                return {
                                    "ok": True,
                                    "backend": "coredevice_screen_capture",
                                    "fallback_used": prefer != "coredevice",
                                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                                    "bytes": len(raw),
                                    "width": dims[0],
                                    "height": dims[1],
                                    "format": actual_fmt,
                                    "image_bytes": raw,
                                }
                        if fmt == "jpeg":
                            self._screen_capture_jpeg_supported = False
                            continue
                        errors.append("coredevice_screen_capture returned empty image payload")
                    except Exception as exc:
                        if fmt == "jpeg":
                            self._screen_capture_jpeg_supported = False
                            continue
                        errors.append(
                            f"coredevice_screen_capture: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}"
                        )

            elif backend == "dvt" and self.capabilities.get("dvt_instruments"):
                t0 = time.monotonic()
                try:
                    from pymobiledevice3.services.dvt.instruments import dvt_provider, screenshot as dvt_screenshot

                    async with dvt_provider.DvtProvider(self.rsd) as dvt:
                        async with dvt_screenshot.Screenshot(dvt) as sc:
                            raw = await asyncio.wait_for(sc.get_screenshot(), timeout=timeout_s)
                    dims = png_dimensions(raw)
                    return {
                        "ok": dims is not None and len(raw) > 1000,
                        "backend": "dvt_screenshot",
                        "fallback_used": prefer != "dvt",
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "bytes": len(raw),
                        "width": dims[0] if dims else None,
                        "height": dims[1] if dims else None,
                        "format": "png",
                        "image_bytes": raw,
                    }
                except Exception as exc:
                    errors.append(f"dvt_screenshot: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}")

        return {"ok": False, "backend": None, "fallback_used": False, "errors": errors}

    @asynccontextmanager
    async def hid_session(self, *, display_id: int = 1) -> AsyncIterator["NativeHidController"]:
        """Open an authenticated iOS 27+ UniversalHID session (touch + drag + virtual keyboard)."""
        if not self.capabilities.get("native_runner_free_touch_supported"):
            raise RuntimeError(
                "Native iOS 27+ HID touch requires com.apple.coredevice.displayservice and "
                "com.apple.coredevice.hid.universalhidservice on the mounted Developer Disk Image."
            )
        from pymobiledevice3.remote.core_device.hid_service import touch_session

        async with touch_session(self.rsd, display_id=display_id) as uhid:
            touch_sid = await uhid.active_touchscreen_service_id()
            ctrl = NativeHidController(self.rsd, uhid, touch_service_id=touch_sid)
            yield ctrl

    async def set_pasteboard(self, text: str, *, timeout_s: float = 10.0) -> dict[str, Any]:
        from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService

        t0 = time.monotonic()
        async with PasteboardService(self.rsd) as pb:
            await asyncio.wait_for(pb.set_text(text), timeout=timeout_s)
        return {"ok": True, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)}

    async def get_pasteboard(self, *, timeout_s: float = 10.0) -> dict[str, Any]:
        from pymobiledevice3.remote.core_device.pasteboard_service import PasteboardService

        t0 = time.monotonic()
        async with PasteboardService(self.rsd) as pb:
            val = await asyncio.wait_for(pb.get_text(), timeout=timeout_s)
        return {"ok": True, "text": val, "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1)}

    async def inspect_accessibility_audit(
        self,
        *,
        max_elements: int = 25,
        timeout_s: float = 8.0,
        include_raw_captions: bool = False,
        expected_markers: tuple[str, ...] = (),
        min_marker_matches: int = 1,
    ) -> dict[str, Any]:
        """Diagnostic runner-free focus-walk via `AccessibilityAudit` (NOT a full atomic snapshot).

        Omits raw screen caption strings from the returned payload by default (`include_raw_captions=False`)
        so routine CI reports never export unintended foreground notifications or banners.
        """
        from pymobiledevice3.services.accessibilityaudit import AccessibilityAudit

        t0 = time.monotonic()
        raw_elements: list[dict[str, Any]] = []
        try:
            async with AccessibilityAudit(self.rsd) as audit:
                async def _walk() -> None:
                    async for item in audit.iter_elements():
                        raw_elements.append({
                            "caption": getattr(item, "caption", None),
                            "spoken_description": getattr(item, "spoken_description", None),
                            "estimated_uid": getattr(item, "estimated_uid", None),
                        })
                        if len(raw_elements) >= max_elements:
                            break

                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(_walk(), timeout=timeout_s)

            combined_texts = [
                f"{e.get('caption') or ''} {e.get('spoken_description') or ''}".lower()
                for e in raw_elements
            ]
            matched_markers = [
                m for m in expected_markers if any(m.lower() in txt for txt in combined_texts)
            ]
            out: dict[str, Any] = {
                "ok": len(raw_elements) > 0,
                "backend": "ax_audit_focus_walk",
                "atomic_semantic_tree": False,
                "element_count": len(raw_elements),
                "raw_captions_omitted": not include_raw_captions,
                "caption_lengths": [len(str(e.get("caption") or "")) for e in raw_elements[:10]],
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }
            if expected_markers:
                req = max(1, int(min_marker_matches))
                out["expected_markers_matched"] = matched_markers
                out["fixture_marker_verified"] = len(matched_markers) >= req
            if include_raw_captions:
                out["elements"] = raw_elements
            return out
        except Exception as exc:
            return {
                "ok": False,
                "backend": "ax_audit_focus_walk",
                "atomic_semantic_tree": False,
                "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }


class NativeHidController:
    """High-level touch, swipe, button, and virtual-keyboard controller over UniversalHID."""

    _SUPPORTED_ASCII_CHARS = frozenset(
        [chr(c) for c in range(0x20, 0x7F)] + ["\n", "\r", "\t", "\b"]
    )

    @classmethod
    def is_supported_ascii(cls, text: str) -> bool:
        """Return True iff every character in `text` can be dispatched by UniversalHID keyboard."""
        return all(ch in cls._SUPPORTED_ASCII_CHARS for ch in text)

    def __init__(self, rsd: Any, uhid: Any, *, touch_service_id: int = 257):
        self.rsd = rsd
        self.uhid = uhid
        self.touch_service_id = int(touch_service_id)
        self._keyboard_service_id: int | None = None

    async def tap_point(
        self,
        x: float,
        y: float,
        *,
        viewport: tuple[float, float],
        hold_s: float = 0.05,
    ) -> dict[str, Any]:
        hx, hy = point_to_hid_u16(x, y, viewport[0], viewport[1])
        t0 = time.monotonic()
        await self.uhid.multi_tap([(hx, hy)], service_id=self.touch_service_id, hold=max(0.02, float(hold_s)))
        return {
            "ok": True,
            "backend": "coredevice_universal_hid",
            "x": x,
            "y": y,
            "hid_x": hx,
            "hid_y": hy,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    async def drag_points(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        *,
        viewport: tuple[float, float],
        steps: int = 20,
        duration_s: float = 0.35,
    ) -> dict[str, Any]:
        hx1, hy1 = point_to_hid_u16(x1, y1, viewport[0], viewport[1])
        hx2, hy2 = point_to_hid_u16(x2, y2, viewport[0], viewport[1])
        t0 = time.monotonic()
        await self.uhid.multi_drag(
            [(hx1, hy1, hx2, hy2)],
            steps=max(4, min(60, int(steps))),
            duration=max(0.08, min(5.0, float(duration_s))),
            service_id=self.touch_service_id,
        )
        return {
            "ok": True,
            "backend": "coredevice_universal_hid",
            "hid_path": [hx1, hy1, hx2, hy2],
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }

    async def ensure_keyboard(self) -> int:
        if self._keyboard_service_id is None:
            self._keyboard_service_id = await self.uhid.create_keyboard_service()
        return self._keyboard_service_id

    async def type_ascii(self, text: str, *, key_delay_s: float = 0.015) -> dict[str, Any]:
        """Type printable ASCII text using the virtual HID keyboard (always releases keys on cancel/error)."""
        from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID, KEY_LEFT_SHIFT

        t0 = time.monotonic()
        kb_sid = await self.ensure_keyboard()
        unsupported: list[str] = []
        typed = 0
        key_down = False
        try:
            for ch in text:
                mapping = ASCII_TO_HID.get(ch)
                if mapping is None:
                    unsupported.append(ch)
                    continue
                usage, need_shift = mapping
                codes = (KEY_LEFT_SHIFT, usage) if need_shift else (usage,)
                await self.uhid.send_keyboard(kb_sid, codes)
                key_down = True
                if key_delay_s > 0:
                    await asyncio.sleep(key_delay_s)
                await self.uhid.send_keyboard(kb_sid, ())
                key_down = False
                if key_delay_s > 0:
                    await asyncio.sleep(key_delay_s)
                typed += 1
        finally:
            if key_down:
                with suppress(Exception):
                    await self.uhid.send_keyboard(kb_sid, ())
        return {
            "ok": len(unsupported) == 0,
            "backend": "coredevice_universal_hid_keyboard",
            "typed_chars": typed,
            "unsupported_chars": len(unsupported),
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }
