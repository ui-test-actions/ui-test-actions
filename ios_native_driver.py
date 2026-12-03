"""Native iOS 27+ runner-free automation, WAN tunnel tuning, and in-tunnel XCTest forwarding.

Provides three complementary building blocks on top of `pymobiledevice3` (`>= 11.69.0`) over
`UserspaceRsdTunnel` (no root, no TUN, works on Linux/macOS/Windows):

1. `apply_wan_pytcp_tuning(...)` — Tunes `UserspaceRsdTunnel`'s `pmd_pytcp` sysctls for WAN /
   relayed links (where RTT is 80–500 ms instead of USB's 1–5 ms) so bulk IPA uploads do not
   suffer spurious 200 ms RTO retransmissions or 20 ms ICMPv6 nudge storms.
2. `RsdLoopbackForwarder` — Exposes a local `127.0.0.1:<ephemeral_port>` TCP server that relays
   connections to `await rsd.create_service_connection(remote_port)` *inside* Apple's encrypted
   RemotePairing `UserspaceRsdTunnel`. When supported by the target iOS build, `UitaXCTestRunner`
   HTTP traffic stays 100% loopback-only on the host and end-to-end encrypted inside Apple's
   TLS-PSK tunnel with zero separate HTTP port exposed on the network.
3. `NativeIos27Session` — Runner-free, zero-signing iOS 27+ automation backend using Apple's
   native CoreDevice & DVT RSD services:
   - `ScreenCaptureService` (`com.apple.coredevice.screencaptureservice`) + DVT `Screenshot`
   - `DeviceInfoService` (`com.apple.coredevice.deviceinfo`)
   - `UniversalHIDServiceService` (`com.apple.coredevice.hid.universalhidservice`) inside an
     authenticated `touch_session()` media stream for multi-touch taps, drags/swipes, and virtual
     HID keyboard typing
   - `IndigoHIDService` (`com.apple.coredevice.hid.indigo`) for hardware buttons
   - `PasteboardService` (`com.apple.coredevice.pasteboardservice`)
   - `AppServiceService` (`com.apple.coredevice.appservice`) + DVT `ProcessControl`
   - `AccessibilityAudit` (`com.apple.accessibility.axAuditDaemon.remoteserver.shim.remote`) for
     diagnostic focus-walk inspection (honestly reporting `atomic_semantic_tree_supported=False`
     so callers demanding full semantic selectors, remote sheets, secure-field redaction, or text
     read-back retain `UitaXCTestRunner` in hybrid mode).
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
import struct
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
RSD_SVC_STREAMING_ZIP = "com.apple.streaming_zip_conduit.shim.remote"
RSD_SVC_TESTMANAGERD = "com.apple.dt.testmanagerd.remote"


def png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a PNG IHDR header without external dependencies."""
    if not raw or len(raw) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    if raw[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    return (int(w), int(h)) if w > 0 and h > 0 else None


def point_to_hid_u16(
    x: float,
    y: float,
    viewport_width: float,
    viewport_height: float,
) -> tuple[int, int]:
    """Convert viewport point coordinates to UniversalHID 0..65535 normalized uint16 coordinates."""
    if viewport_width <= 0 or viewport_height <= 0:
        raise ValueError(f"Invalid viewport dimensions: {viewport_width}x{viewport_height}")
    nx = max(0.0, min(1.0, float(x) / float(viewport_width)))
    ny = max(0.0, min(1.0, float(y) / float(viewport_height)))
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
    has_ax_audit = RSD_SVC_AX_AUDIT in services or any("axauditdaemon" in s.lower() for s in services)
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
        "streaming_zip_conduit": has_streaming_zip,
        "testmanagerd": has_testmanagerd,
        "native_runner_free_touch_supported": bool(has_display and has_universal_hid),
        "native_runner_free_screenshot_supported": bool(has_screen_capture or has_dvt),
        "atomic_semantic_tree_supported": False,  # Requires UitaXCTestRunner for full semantic parity
        "xctest_hybrid_supported": bool(has_testmanagerd),
    }


@contextmanager
def apply_wan_pytcp_tuning(
    *,
    enabled: bool = True,
    min_rto_ms: int = 800,
    nudge_delay_s: float = 0.15,
    probe_timer_ms: int = 4000,
    base_mss_seed: int = 1200,
    mtu_probing: int = 0,
):
    """Temporarily tune `pymobiledevice3.remote.userspace_tunnel` PyTCP sysctls for WAN/DERP links.

    Upstream defaults are calibrated for ~5 ms USB links (`MIN_RTO_MS = 200`, `NUDGE_DELAY = 0.02`,
    `BASE_MSS_SEED = 1400`, `mtu_probing = 2`). Over 150–450 ms WAN/Tailscale DERP links, a 200 ms
    RTO floor triggers spurious retransmissions that collapse cwnd, and 20 ms nudges flood ICMPv6
    echoes before ACKs can return. Restores original values cleanly on exit.
    """
    if not enabled:
        yield {"applied": False}
        return
    try:
        from pymobiledevice3.remote import userspace_tunnel as ut
    except ImportError:
        yield {"applied": False, "reason": "pymobiledevice3_not_installed"}
        return

    orig_min_rto = getattr(ut, "MIN_RTO_MS", 200)
    orig_nudge = getattr(ut, "NUDGE_DELAY", 0.02)
    orig_probe = getattr(ut, "PROBE_TIMER_MS", 1500)
    orig_mss = getattr(ut, "BASE_MSS_SEED", 1400)
    orig_sysctls_fn = getattr(ut, "throughput_sysctls", None)

    clamped_rto = max(200, min(5000, int(min_rto_ms)))
    clamped_nudge = max(0.02, min(2.0, float(nudge_delay_s)))
    clamped_probe = max(1500, min(30000, int(probe_timer_ms)))
    clamped_mss = max(1100, min(1400, int(base_mss_seed)))
    clamped_mtup = 0 if int(mtu_probing) <= 0 else min(2, int(mtu_probing))

    ut.MIN_RTO_MS = clamped_rto
    ut.NUDGE_DELAY = clamped_nudge
    ut.PROBE_TIMER_MS = clamped_probe
    ut.BASE_MSS_SEED = clamped_mss

    def _wan_throughput_sysctls() -> dict[str, Any]:
        base = orig_sysctls_fn() if callable(orig_sysctls_fn) else {}
        base["tcp.rto.min_ms"] = clamped_rto
        base["tcp.default.base_mss"] = clamped_mss
        base["tcp.default.mtu_probing"] = clamped_mtup
        base["tcp.plpmtud.default.probe_timer_ms"] = clamped_probe
        return base

    if callable(orig_sysctls_fn):
        ut.throughput_sysctls = _wan_throughput_sysctls

    applied = {
        "applied": True,
        "min_rto_ms": clamped_rto,
        "nudge_delay_s": clamped_nudge,
        "probe_timer_ms": clamped_probe,
        "base_mss_seed": clamped_mss,
        "mtu_probing": clamped_mtup,
    }
    try:
        yield applied
    finally:
        ut.MIN_RTO_MS = orig_min_rto
        ut.NUDGE_DELAY = orig_nudge
        ut.PROBE_TIMER_MS = orig_probe
        ut.BASE_MSS_SEED = orig_mss
        if callable(orig_sysctls_fn):
            ut.throughput_sysctls = orig_sysctls_fn


class RsdLoopbackForwarder:
    """Forwards a local `127.0.0.1:<ephemeral_port>` listener into an encrypted RSD tunnel port.

    Uses `await rsd.create_service_connection(remote_port)` so client connections (such as
    `XCTestClient` talking to `UitaXCTestRunner`) ride inside Apple's encrypted `UserspaceRsdTunnel`
    rather than requiring a separate plaintext TCP port over Wi-Fi/Tailscale/LAN.
    """

    def __init__(self, rsd: Any, remote_port: int, *, connect_timeout_s: float = 10.0):
        self.rsd = rsd
        self.remote_port = int(remote_port)
        self.connect_timeout_s = max(2.0, float(connect_timeout_s))
        self._server: asyncio.AbstractServer | None = None
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self.local_port: int = 0
        self.connections_accepted: int = 0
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
        self._server = await asyncio.start_server(
            self._handle_client,
            host="127.0.0.1",
            port=0,
        )
        sock = self._server.sockets[0]
        self.local_port = int(sock.getsockname()[1])
        return self.local_port

    async def _handle_client(self, local_reader: asyncio.StreamReader, local_writer: asyncio.StreamWriter) -> None:
        self.connections_accepted += 1
        remote_conn: Any = None
        try:
            remote_conn = await asyncio.wait_for(
                self.rsd.create_service_connection(self.remote_port),
                timeout=self.connect_timeout_s,
            )
            remote_reader = getattr(remote_conn, "reader", None)
            remote_writer = getattr(remote_conn, "writer", None)
            if remote_reader is None or remote_writer is None:
                raise RuntimeError("RSD service connection did not expose async reader/writer streams.")

            async def _pump_tx() -> None:
                try:
                    while True:
                        chunk = await local_reader.read(65536)
                        if not chunk:
                            break
                        self.bytes_tx += len(chunk)
                        remote_writer.write(chunk)
                        await remote_writer.drain()
                except (OSError, asyncio.CancelledError):
                    pass
                finally:
                    with suppress(Exception):
                        if remote_writer.can_write_eof():
                            remote_writer.write_eof()

            async def _pump_rx() -> None:
                try:
                    while True:
                        chunk = await remote_reader.read(65536)
                        if not chunk:
                            break
                        self.bytes_rx += len(chunk)
                        local_writer.write(chunk)
                        await local_writer.drain()
                except (OSError, asyncio.CancelledError):
                    pass
                finally:
                    with suppress(Exception):
                        if local_writer.can_write_eof():
                            local_writer.write_eof()

            t1 = asyncio.create_task(_pump_tx())
            t2 = asyncio.create_task(_pump_rx())
            self._active_tasks.update({t1, t2})
            try:
                await asyncio.gather(t1, t2, return_exceptions=True)
            finally:
                self._active_tasks.difference_update({t1, t2})
        except Exception:
            self.connections_failed += 1
        finally:
            if remote_conn is not None:
                with suppress(Exception):
                    await remote_conn.close()
            with suppress(Exception):
                local_writer.close()
                await local_writer.wait_closed()

    async def close(self) -> None:
        srv, self._server = self._server, None
        if srv is not None:
            srv.close()
            with suppress(Exception):
                await srv.wait_closed()
        tasks = list(self._active_tasks)
        self._active_tasks.clear()
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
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

    async def screenshot(self, *, prefer: str = "coredevice", timeout_s: float = 20.0) -> dict[str, Any]:
        """Capture a runner-free PNG screenshot via CoreDevice ScreenCaptureService (DVT fallback)."""
        errors: list[str] = []
        order = ("coredevice", "dvt") if prefer == "coredevice" else ("dvt", "coredevice")

        for backend in order:
            if backend == "coredevice" and self.capabilities.get("coredevice_screen_capture"):
                t0 = time.monotonic()
                try:
                    from pymobiledevice3.remote.core_device.screen_capture_service import ScreenCaptureService

                    async with ScreenCaptureService(self.rsd) as sc:
                        resp = await asyncio.wait_for(sc.capture_screenshot(requested_format="png"), timeout=timeout_s)
                    img = resp.get("image") if isinstance(resp, dict) else None
                    if isinstance(img, (bytes, bytearray)) and len(img) > 1000:
                        raw = bytes(img)
                        dims = png_dimensions(raw)
                        return {
                            "ok": dims is not None,
                            "backend": "coredevice_screen_capture",
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            "bytes": len(raw),
                            "width": dims[0] if dims else None,
                            "height": dims[1] if dims else None,
                            "format": str(resp.get("imageFormat") or "png"),
                            "image_bytes": raw,
                        }
                    errors.append("coredevice_screen_capture returned empty image payload")
                except Exception as exc:
                    errors.append(f"coredevice_screen_capture: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}")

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
                        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                        "bytes": len(raw),
                        "width": dims[0] if dims else None,
                        "height": dims[1] if dims else None,
                        "format": "png",
                        "image_bytes": raw,
                    }
                except Exception as exc:
                    errors.append(f"dvt_screenshot: {redact_remote_secrets(f'{type(exc).__name__}: {exc}')}")

        return {"ok": False, "backend": None, "errors": errors}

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
    ) -> dict[str, Any]:
        """Diagnostic runner-free focus-walk via `AccessibilityAudit` (NOT a full atomic snapshot)."""
        from pymobiledevice3.services.accessibilityaudit import AccessibilityAudit

        t0 = time.monotonic()
        elements: list[dict[str, Any]] = []
        try:
            async with AccessibilityAudit(self.rsd) as audit:
                async def _walk() -> None:
                    async for item in audit.iter_elements():
                        elements.append({
                            "caption": getattr(item, "caption", None),
                            "spoken_description": getattr(item, "spoken_description", None),
                            "estimated_uid": getattr(item, "estimated_uid", None),
                        })
                        if len(elements) >= max_elements:
                            break

                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(_walk(), timeout=timeout_s)
            return {
                "ok": len(elements) > 0,
                "backend": "ax_audit_focus_walk",
                "atomic_semantic_tree": False,
                "element_count": len(elements),
                "elements": elements,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            }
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
        """Type printable ASCII text using the virtual HID keyboard (no XCTestRunner needed)."""
        from pymobiledevice3.remote.core_device.hid_service import ASCII_TO_HID, KEY_LEFT_SHIFT

        t0 = time.monotonic()
        kb_sid = await self.ensure_keyboard()
        unsupported: list[str] = []
        typed = 0
        for ch in text:
            mapping = ASCII_TO_HID.get(ch)
            if mapping is None:
                unsupported.append(ch)
                continue
            usage, need_shift = mapping
            codes = (KEY_LEFT_SHIFT, usage) if need_shift else (usage,)
            await self.uhid.send_keyboard(kb_sid, codes)
            if key_delay_s > 0:
                await asyncio.sleep(key_delay_s)
            await self.uhid.send_keyboard(kb_sid, ())
            if key_delay_s > 0:
                await asyncio.sleep(key_delay_s)
            typed += 1
        return {
            "ok": len(unsupported) == 0,
            "backend": "coredevice_universal_hid_keyboard",
            "typed_chars": typed,
            "unsupported_chars": len(unsupported),
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        }
