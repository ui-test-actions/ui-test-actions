#!/usr/bin/env python3
"""Automated 3-Stage Physical iPhone PC-Free Qualification Runner (pymobiledevice3 11+ async API).

Executes with ZERO intermediary MacBook running:
  Stage A — Basic direct iPhone connectivity over Tailscale (port 62078 Lockdown):
    - Restore portable `<UDID>.plist` + `remote_<UDID>.plist` from `UITA_IOS_PAIRING_BUNDLE`
    - Direct TCP Lockdown (`create_using_tcp` on `<vpn_ip>:62078`) + `HeartbeatService`
    - Retrieve device info + list installed apps (`InstallationProxyService.get_apps`)
    - Install signed `.ipa` directly from GitHub Actions (`install_from_local`) & verify presence

  Stage B — CoreDevice & RSD verification (Test 3B + Dynamic RemotePairing fallback):
    - Execute exact Test 3B: `CoreDeviceTunnelProxy.create(tcp_lockdown)` over static TCP port 62078
      inside `UserspaceRsdTunnel` (no root, no TUN needed!)
    - If Test 3B fails, diagnose root cause and attempt dynamic `RemotePairing` (`UserspaceRsdTunnel`
      with `remotepairing=True, remotepairing_address=(vpn_ip, remote_pairing_port)`)
    - Verify RSD service discovery (`rsd.services`)
    - Verify Personalized DDI / Cryptex mount (`mobile_image_mounter.auto_mount`)
    - Verify app launch (`ProcessControl.launch`), terminate (`ProcessControl.kill`),
      syslog (`OsTraceService`), and screenshot (`Screenshot.get_screenshot`)

  Stage C — Full iOS UI automation (`UitaXCTestRunner` + `XCTestClient`):
    - Install signed `UitaRunnerHost.ipa` + `UitaRunnerUITests-Runner.ipa` + test app `.ipa`
    - Launch `UitaXCTestRunner` over `XCUITestService(rsd)` with fresh 256-bit `UITA_XCTEST_TOKEN`,
      `UITA_XCTEST_PORT=8199`, and `UITA_TARGET_BUNDLE_ID`
    - Connect `XCTestClient(f"http://{vpn_ip}:8199", token=token, allow_private_network=True)`
    - Verify accessibility tree extraction, text input, button tap ("Apply change"),
      "AFTER · physical-ios-v5" UI state change, swipe gesture, reconnection, and cleanup!

Clearly separates Stage A, Stage B (Test 3B vs Dynamic RemotePairing), and Stage C results.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import socket
import ssl
import struct
import sys
import tempfile
import time
import uuid
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ios_native_driver import (
    NativeIos27Session,
    RsdLoopbackForwarder,
    apply_wan_pytcp_tuning,
    probe_rsd_capabilities,
)
from ios_remote import (
    DEFAULT_XCTEST_PORT,
    IOS_LOCKDOWN_PORT,
    SUPPORTED_IOS_TRANSPORTS,
    IosPairingRecordStore,
    classify_ios_remote_error,
    decide_runner_reuse,
    isolated_pmd3_home_folder,
    validate_ipa_archive,
)
from ios_xctest import XCTestClient
from remote_device import is_private_or_vpn_host, redact_remote_secrets


def _format_http_host(host: str) -> str:
    clean = (host or "").strip().strip("[]")
    return f"[{clean}]" if ":" in clean else clean


def _verify_runner_health_identity(health_payload: dict[str, Any], runner_meta: dict[str, Any]) -> None:
    """Verify authenticated `/health` reports the expected stamped `runner_hash` and protocol."""
    want_hash = str(runner_meta.get("runner_hash") or "").strip()
    if not want_hash:
        return
    got_hash = str(health_payload.get("runner_hash") or "").strip()
    if got_hash != want_hash:
        raise RuntimeError(
            f"Installed runner hash mismatch on /health (expected {want_hash!r}, got {got_hash!r})"
        )


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def _process_resource_snapshot() -> dict[str, Any]:
    """Best-effort open FD count and RSS MB for long-running stability telemetry."""
    out: dict[str, Any] = {}
    with suppress(Exception):
        import resource

        ru = resource.getrusage(resource.RUSAGE_SELF)
        # macOS returns ru_maxrss in bytes; Linux returns KiB.
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        out["max_rss_mb"] = round(ru.ru_maxrss / divisor, 2)
    with suppress(Exception):
        fd_dir = Path("/dev/fd") if Path("/dev/fd").is_dir() else Path("/proc/self/fd")
        if fd_dir.is_dir():
            out["open_fds"] = sum(1 for _ in fd_dir.iterdir())
    return out


async def _install_ipa_profiled(
    service_provider: Any,
    ipa_path: Path,
    *,
    streaming: bool = False,
) -> dict[str, Any]:
    """Install an IPA with phase-split timings (`afc_upload_ms`, `installd_ms`, `afc_cleanup_ms`)."""
    from pymobiledevice3.services import afc as pmd3_afc, installation_proxy

    size_bytes = ipa_path.stat().st_size
    t_total = time.monotonic()

    if streaming:
        from pymobiledevice3.services.streaming_zip_conduit import StreamingZipConduitService

        async with StreamingZipConduitService(service_provider) as szc:
            await szc.install(ipa_path)
        total_ms = _elapsed_ms(t_total)
        return {
            "method": "streaming_zip_conduit",
            "size_bytes": size_bytes,
            "total_ms": total_ms,
            "effective_kib_s": round((size_bytes / 1024.0) / max(0.001, total_ms / 1000.0), 1),
        }

    ipa_bytes = ipa_path.read_bytes()
    remote_path = f"{installation_proxy.TEMP_REMOTE_BASEDIR}/{uuid.uuid4()}.ipa"
    afc_upload_ms = 0.0
    installd_ms = 0.0
    afc_cleanup_ms = 0.0
    afc_cleanup_ok = False

    async with installation_proxy.InstallationProxyService(lockdown=service_provider) as installer:
        async with pmd3_afc.AfcService(service_provider) as afc:
            try:
                t_up = time.monotonic()
                await afc.makedirs(installation_proxy.TEMP_REMOTE_BASEDIR)
                await afc.set_file_contents(remote_path, ipa_bytes)
                afc_upload_ms = _elapsed_ms(t_up)

                t_inst = time.monotonic()
                await installer.send_package("Install", {}, None, remote_path)
                installd_ms = _elapsed_ms(t_inst)
            finally:
                t_clean = time.monotonic()
                try:
                    if await afc.exists(remote_path):
                        rm_res = await afc.rm_single(remote_path, force=True)
                        afc_cleanup_ok = bool(rm_res is not False)
                    else:
                        # installd already consumed/removed the staged IPA file cleanly
                        afc_cleanup_ok = True
                except Exception:
                    afc_cleanup_ok = False
                afc_cleanup_ms = _elapsed_ms(t_clean)

    total_ms = _elapsed_ms(t_total)
    return {
        "method": "afc_installation_proxy",
        "size_bytes": size_bytes,
        "afc_upload_ms": afc_upload_ms,
        "installd_ms": installd_ms,
        "afc_cleanup_ms": afc_cleanup_ms,
        "afc_cleanup_ok": afc_cleanup_ok,
        "total_ms": total_ms,
        "upload_kib_s": round((size_bytes / 1024.0) / max(0.001, afc_upload_ms / 1000.0), 1),
        "effective_kib_s": round((size_bytes / 1024.0) / max(0.001, total_ms / 1000.0), 1),
    }


async def _run_native_ios27_benchmark(
    rsd: Any,
    out_dir: Path,
    *,
    target_bid: str = "",
    allow_arbitrary_foreground: bool = False,
    test_pasteboard: bool = False,
) -> dict[str, Any]:
    """Validate and benchmark runner-free native iOS 27+ CoreDevice services (zero signing!).

    Privacy & safety invariant: refuses to capture screenshots or inject HID input unless a known
    test fixture app (`target_bid`) was launched into the foreground (unless `allow_arbitrary_foreground`
    is explicitly opted in), and skips device-wide pasteboard mutation unless `test_pasteboard=True`.
    """
    native = NativeIos27Session(rsd)
    result: dict[str, Any] = {
        "ran": True,
        "ok": False,
        "capabilities": native.capabilities,
        "checks": {},
    }

    fg_pid: int | None = None
    ax_precheck: dict[str, Any] | None = None
    if target_bid:
        try:
            from pymobiledevice3.services.dvt.instruments import device_info as dvt_device_info, dvt_provider, process_control

            async with dvt_provider.DvtProvider(rsd) as dvt_fg:
                async with process_control.ProcessControl(dvt_fg) as pc_fg:
                    fg_pid = await asyncio.wait_for(pc_fg.launch(target_bid), timeout=20.0)
                if not fg_pid or int(fg_pid) <= 0:
                    raise RuntimeError(f"Fixture launch returned invalid PID {fg_pid!r}")
                await asyncio.sleep(0.8)
                # Fail-closed verification: launched PID MUST be verified alive on-device before capture/HID!
                # Prefer O(1) `is_running_pid()` RPC over downloading the entire 300+ process table over WAN,
                # falling back to `proclist()` when a mock/older provider does not expose `is_running_pid`.
                pid_alive = False
                try:
                    async with dvt_device_info.DeviceInfo(dvt_fg) as dinfo_svc:
                        if hasattr(dinfo_svc, "is_running_pid") and callable(dinfo_svc.is_running_pid):
                            pid_alive = bool(await asyncio.wait_for(dinfo_svc.is_running_pid(int(fg_pid)), timeout=15.0))
                        else:
                            procs = await asyncio.wait_for(dinfo_svc.proclist(), timeout=25.0)
                            if isinstance(procs, list):
                                pid_alive = any(
                                    isinstance(p, dict) and p.get("pid") is not None and int(p.get("pid")) == int(fg_pid)
                                    for p in procs
                                )
                except Exception:
                    pid_alive = False
                if not pid_alive:
                    raise RuntimeError(f"Launched fixture PID {fg_pid} could not be verified alive in device proclist.")

            # Fail-closed foreground content verification before any screenshot capture or HID dispatch:
            # For the built-in LiveUIFixture, require AccessibilityAudit to observe at least 2 distinct
            # fixture-specific markers (never single generic words, and never silently skip when ax_audit is absent).
            fg_marker_verified: bool | None = None
            if target_bid == "dev.uitest.fixture" and not allow_arbitrary_foreground:
                if not native.capabilities.get("ax_audit"):
                    raise RuntimeError(
                        "Cannot verify LiveUIFixture foreground ownership because AccessibilityAudit (ax_audit) "
                        "is unavailable on this device; refusing runner-free screenshot and HID input "
                        "(pass --allow-arbitrary-foreground to override)."
                    )
                ax_precheck = await native.inspect_accessibility_audit(
                    max_elements=15,
                    timeout_s=10.0,
                    include_raw_captions=False,
                    expected_markers=("BEFORE · Ready for input", "Swipe row 1", "Swipe row 2"),
                    min_marker_matches=2,
                )
                fg_marker_verified = bool(ax_precheck.get("fixture_marker_verified"))
                if not fg_marker_verified:
                    raise RuntimeError(
                        "Foreground screen did not match >=2 LiveUIFixture-specific markers in AccessibilityAudit; "
                        "refusing runner-free screenshot and HID input to avoid touching an unintended app or system sheet."
                    )

            result["checks"]["fixture_foreground"] = {
                "ok": True,
                "bundle_id": target_bid,
                "pid": int(fg_pid),
                "pid_verified_alive": True,
                "foreground_marker_verified": fg_marker_verified,
            }
        except Exception as exc:
            if fg_pid:
                with suppress(Exception):
                    from pymobiledevice3.services.dvt.instruments import dvt_provider, process_control

                    async with dvt_provider.DvtProvider(rsd) as dvt_abort:
                        async with process_control.ProcessControl(dvt_abort) as pc_abort:
                            await asyncio.wait_for(pc_abort.kill(fg_pid), timeout=10.0)
            result["checks"]["fixture_foreground"] = {
                "ok": False,
                "bundle_id": target_bid,
                "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
            }
            return result
    elif not allow_arbitrary_foreground:
        result["checks"]["fixture_foreground"] = {
            "ok": False,
            "error": (
                "Refusing runner-free screenshot/HID without a verified foreground test fixture "
                "(--target-bundle-id or --app-ipa required; pass --allow-arbitrary-foreground to override)."
            ),
        }
        return result

    try:
        # 1. Display geometry & lock state
        if native.capabilities.get("coredevice_device_info"):
            try:
                disp = await native.display_info(timeout_s=12.0)
                result["checks"]["device_display_info"] = disp
            except Exception as exc:
                result["checks"]["device_display_info"] = {
                    "ok": False,
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }

        # 2. CoreDevice ScreenCaptureService screenshot (strict: allow_fallback=False so DVT never masks CoreDevice!)
        cd_shot = await native.screenshot(prefer="coredevice", allow_fallback=False, timeout_s=20.0)
        if cd_shot.get("image_bytes"):
            (out_dir / "ios-native-coredevice-screenshot.png").write_bytes(cd_shot.pop("image_bytes"))
        result["checks"]["coredevice_screenshot"] = cd_shot

        # 3. Optional CoreDevice Pasteboard round-trip (only when explicitly enabled so personal clipboard is untouched)
        if test_pasteboard and native.capabilities.get("coredevice_pasteboard"):
            try:
                marker = f"uita-native-pb-{secrets.token_hex(4)}"
                set_res = await native.set_pasteboard(marker, timeout_s=10.0)
                get_res = await native.get_pasteboard(timeout_s=10.0)
                result["checks"]["pasteboard_roundtrip"] = {
                    "ok": bool(set_res.get("ok") and get_res.get("text") == marker),
                    "set_ms": set_res.get("elapsed_ms"),
                    "get_ms": get_res.get("elapsed_ms"),
                    "matched": get_res.get("text") == marker,
                }
            except Exception as exc:
                result["checks"]["pasteboard_roundtrip"] = {
                    "ok": False,
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }

        # 4. Native iOS 27+ UniversalHID touch + drag + virtual keyboard (inside authenticated touch_session!)
        if not native.capabilities.get("native_runner_free_touch_supported"):
            result["checks"]["universal_hid_session"] = {
                "ok": False,
                "unsupported": True,
                "error": "Device/DDI does not expose displayservice + universalhidservice.",
            }
        else:
            t_hid_boot = time.monotonic()
            try:
                async with native.hid_session() as hid:
                    hid_boot_ms = _elapsed_ms(t_hid_boot)
                    vp = (402.0, 874.0)
                    disp_chk = result["checks"].get("device_display_info") or {}
                    dinfo = disp_chk.get("display") if isinstance(disp_chk, dict) else None
                    if isinstance(dinfo, dict):
                        pw = dinfo.get("pointWidth") or dinfo.get("width")
                        ph = dinfo.get("pointHeight") or dinfo.get("height")
                        if isinstance(pw, (int, float)) and isinstance(ph, (int, float)) and pw > 0 and ph > 0:
                            if pw > 900:
                                scale = dinfo.get("scale") or 3.0
                                vp = (float(pw) / float(scale), float(ph) / float(scale))
                            else:
                                vp = (float(pw), float(ph))
                    # Capture pre-HID screenshot, perform swipe on fixture scroll view, capture post-HID screenshot
                    # to verify observable UI pixel change on device (not just successful HID packet send!).
                    before_shot = await native.screenshot(prefer="coredevice", allow_fallback=False, timeout_s=15.0)
                    before_bytes = before_shot.get("image_bytes") if isinstance(before_shot, dict) else None
                    tap_res = await hid.tap_point(vp[0] * 0.5, vp[1] * 0.5, viewport=vp)
                    drag_res = await hid.drag_points(
                        vp[0] * 0.5, vp[1] * 0.78, vp[0] * 0.5, vp[1] * 0.30, viewport=vp, steps=16, duration_s=0.35
                    )
                    await asyncio.sleep(0.35)
                    after_shot = await native.screenshot(prefer="coredevice", allow_fallback=False, timeout_s=15.0)
                    after_bytes = after_shot.get("image_bytes") if isinstance(after_shot, dict) else None
                    ui_pixels_changed = bool(before_bytes and after_bytes and before_bytes != after_bytes)
                    kb_res = await hid.type_ascii("uita-hid")
                    result["checks"]["universal_hid_session"] = {
                        "ok": bool(tap_res.get("ok") and drag_res.get("ok") and kb_res.get("ok") and ui_pixels_changed),
                        "session_boot_ms": hid_boot_ms,
                        "viewport_used": [round(vp[0], 1), round(vp[1], 1)],
                        "tap_ms": tap_res.get("elapsed_ms"),
                        "drag_ms": drag_res.get("elapsed_ms"),
                        "keyboard_type_ms": kb_res.get("elapsed_ms"),
                        "ui_pixels_changed": ui_pixels_changed,
                    }
            except Exception as exc:
                result["checks"]["universal_hid_session"] = {
                    "ok": False,
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }

        # 5. Fast Native iOS 27+ RemoteAXService bulk snapshot (cold + warm) — no XCTestRunner!
        if native.capabilities.get("native_bulk_ax_tree_supported") and fg_pid:
            try:
                t_ax_cold = time.monotonic()
                ax_cold = await native.snapshot_tree(
                    pid=int(fg_pid),
                    bundle_id=target_bid or None,
                    max_depth=32,
                    max_nodes=512,
                    timeout_s=15.0,
                )
                cold_ms = _elapsed_ms(t_ax_cold)
                t_ax_warm = time.monotonic()
                ax_warm = await native.snapshot_tree(
                    pid=int(fg_pid),
                    bundle_id=target_bid or None,
                    max_depth=32,
                    max_nodes=512,
                    timeout_s=15.0,
                )
                warm_ms = _elapsed_ms(t_ax_warm)
                nodes_w = ax_warm.get("nodes") or []
                with_bounds = sum(
                    1
                    for n in nodes_w
                    if isinstance(n.get("bounds"), dict)
                    and float(n["bounds"].get("width") or 0) > 0
                    and float(n["bounds"].get("height") or 0) > 0
                )
                interactive_roles = {"button", "textbox", "secure_textbox", "searchbox", "switch", "slider", "link", "cell"}
                interactive = sum(1 for n in nodes_w if n.get("role") in interactive_roles)
                secure_redacted = sum(1 for n in nodes_w if n.get("redacted") or n.get("secure"))
                result["checks"]["remote_ax_snapshot"] = {
                    "ok": bool(ax_cold.get("ok") and ax_warm.get("ok") and len(nodes_w) > 0),
                    "engine": ax_warm.get("engine"),
                    "cold_ms": cold_ms,
                    "warm_ms": warm_ms,
                    "node_count": len(nodes_w),
                    "nodes_with_bounds": with_bounds,
                    "interactive_count": interactive,
                    "secure_fields_redacted": secure_redacted,
                    "cold_performance": ax_cold.get("performance"),
                    "warm_performance": ax_warm.get("performance"),
                }
            except Exception as exc:
                result["checks"]["remote_ax_snapshot"] = {
                    "ok": False,
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }

        # 6. Live iPhone battery telemetry (DiagnosticsService / Lockdown com.apple.mobile.battery)
        try:
            batt = await native.battery_info(timeout_s=10.0)
            result["checks"]["battery_info"] = batt
        except Exception as exc:
            result["checks"]["battery_info"] = {
                "ok": False,
                "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
            }

        # 7. Native AccessibilityAudit focus-walk (diagnostic — explicitly non-atomic; raw captions omitted)
        if ax_precheck is not None:
            result["checks"]["accessibility_audit_focus_walk"] = ax_precheck
        elif native.capabilities.get("ax_audit"):
            ax_res = await native.inspect_accessibility_audit(
                max_elements=15, timeout_s=8.0, include_raw_captions=False
            )
            result["checks"]["accessibility_audit_focus_walk"] = ax_res
    finally:
        with suppress(Exception):
            await native.close()
        if fg_pid:
            with suppress(Exception):
                async with dvt_provider.DvtProvider(rsd) as dvt_end:
                    async with process_control.ProcessControl(dvt_end) as pc_end:
                        await asyncio.wait_for(pc_end.kill(fg_pid), timeout=10.0)

    core_shot_ok = bool(
        result["checks"].get("coredevice_screenshot", {}).get("ok")
        and result["checks"].get("coredevice_screenshot", {}).get("backend") == "coredevice_screen_capture"
    )
    hid_ok = bool(result["checks"].get("universal_hid_session", {}).get("ok"))
    pb_chk = result["checks"].get("pasteboard_roundtrip")
    pb_ok = True if pb_chk is None else bool(pb_chk.get("ok"))
    result["ok"] = core_shot_ok and hid_ok and pb_ok
    return result


def _mask_udid(udid: str) -> str:
    if len(udid) <= 8:
        return "***"
    return f"{udid[:4]}...{udid[-6:]}"


def _mask_ip(host: str) -> str:
    parts = host.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.x.x.{parts[3]}"
    return host[:6] + "..." if len(host) > 6 else "***"


def _ip_family_label(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host.strip().strip("[]"))
        return f"ipv{ip.version}"
    except ValueError:
        return "hostname"


def _summarize_pair_record_metadata(pair_record: dict[str, Any]) -> dict[str, Any]:
    """Return strictly non-secret structural metadata about a Lockdown pair record."""
    host_id = str(pair_record.get("HostID") or "")
    sys_buid = str(pair_record.get("SystemBUID") or "")

    def _is_uuid(val: str) -> bool:
        try:
            uuid.UUID(val)
            return True
        except (ValueError, TypeError):
            return False

    summary: dict[str, Any] = {
        "keys": sorted(str(k) for k in pair_record.keys()),
        "host_id_valid_uuid": _is_uuid(host_id),
        "system_buid_valid_uuid": _is_uuid(sys_buid),
        "has_escrow_bag": isinstance(pair_record.get("EscrowBag"), (bytes, bytearray)) and len(pair_record["EscrowBag"]) > 0,
        "has_wifi_mac": bool(pair_record.get("WiFiMACAddress")),
        "cert_validity": {},
    }
    try:
        from cryptography import x509

        for key in ("HostCertificate", "RootCertificate", "DeviceCertificate"):
            raw = pair_record.get(key)
            if isinstance(raw, (bytes, bytearray)) and raw:
                cert = x509.load_pem_x509_certificate(bytes(raw))
                not_before = getattr(cert, "not_valid_before_utc", None) or cert.not_valid_before
                not_after = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
                summary["cert_validity"][key] = {
                    "not_before": not_before.isoformat(),
                    "not_after": not_after.isoformat(),
                    "pem_bytes": len(raw),
                }
    except Exception as exc:
        summary["cert_parse_error"] = f"{type(exc).__name__}: {exc}"
    return summary


def _sanitize_plist_response(resp: Any) -> dict[str, Any]:
    """Summarize a Lockdown plist response without leaking SessionID, DeviceName, or certs."""
    if not isinstance(resp, dict):
        return {"type": type(resp).__name__}
    out: dict[str, Any] = {"keys": sorted(str(k) for k in resp.keys())}
    for safe_key in ("Request", "Error", "Result", "Type", "EnableSessionSSL"):
        if safe_key in resp:
            out[safe_key] = resp[safe_key]
    if "SessionID" in resp:
        out["has_session_id"] = bool(resp["SessionID"])
    if "Value" in resp and not isinstance(resp["Value"], (bytes, bytearray, dict)):
        out["Value"] = str(resp["Value"])[:64]
    return out


async def _raw_lockdown_roundtrip(host: str, port: int, payload: dict[str, Any], timeout_s: float = 8.0) -> dict[str, Any]:
    """Open a fresh raw TCP socket, send one length-prefixed XML plist, and classify the exact wire response."""
    t0 = time.monotonic()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout_s)
        connect_ms = round((time.monotonic() - t0) * 1000.0, 1)
        body = plistlib.dumps(payload, fmt=plistlib.FMT_XML)
        writer.write(struct.pack(">I", len(body)) + body)
        await asyncio.wait_for(writer.drain(), timeout=timeout_s)
        header = await asyncio.wait_for(reader.readexactly(4), timeout=timeout_s)
        resp_len = struct.unpack(">I", header)[0]
        if resp_len > 1024 * 1024:
            return {
                "ok": False,
                "connect_ms": connect_ms,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "error": f"implausible_length:{resp_len}",
            }
        resp_bytes = await asyncio.wait_for(reader.readexactly(resp_len), timeout=timeout_s)
        parsed = plistlib.loads(resp_bytes)
        return {
            "ok": True,
            "connect_ms": connect_ms,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "response": _sanitize_plist_response(parsed),
        }
    except asyncio.IncompleteReadError as exc:
        return {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "error_type": "IncompleteReadError",
            "partial_bytes": len(exc.partial),
            "expected_bytes": exc.expected,
        }
    except OSError as exc:
        return {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "error_type": type(exc).__name__,
            "errno": exc.errno,
            "error": redact_remote_secrets(str(exc)),
        }
    except Exception as exc:
        return {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "error_type": type(exc).__name__,
            "error": redact_remote_secrets(str(exc)),
        }
    finally:
        if writer is not None:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()


async def _probe_raw_tcp_lockdown(host: str, port: int, pair_record: dict[str, Any]) -> dict[str, Any]:
    """Run non-destructive wire probes against TCP port 62078 to isolate why Lockdown closed/reset."""
    result: dict[str, Any] = {
        "family": _ip_family_label(host),
        "port": port,
    }

    # Probe 1: Connect and wait 600ms WITHOUT sending any bytes.
    # Distinguishes "daemon closes/resets immediately on accept (interface/policy check)"
    # from "daemon stays open and rejects a specific Lockdown request".
    t0 = time.monotonic()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10.0)
        connect_ms = round((time.monotonic() - t0) * 1000.0, 1)
        t_idle = time.monotonic()
        try:
            data = await asyncio.wait_for(reader.read(64), timeout=0.6)
            idle_ms = round((time.monotonic() - t_idle) * 1000.0, 1)
            if data == b"":
                result["tcp_connect_and_idle"] = {
                    "connect_ok": True,
                    "connect_ms": connect_ms,
                    "idle_state": "eof_before_any_write",
                    "idle_ms": idle_ms,
                }
            else:
                result["tcp_connect_and_idle"] = {
                    "connect_ok": True,
                    "connect_ms": connect_ms,
                    "idle_state": "unexpected_server_banner",
                    "idle_ms": idle_ms,
                    "bytes_len": len(data),
                }
        except asyncio.TimeoutError:
            result["tcp_connect_and_idle"] = {
                "connect_ok": True,
                "connect_ms": connect_ms,
                "idle_state": "open_after_600ms",
            }
        except OSError as exc:
            result["tcp_connect_and_idle"] = {
                "connect_ok": True,
                "connect_ms": connect_ms,
                "idle_state": "os_error_before_write",
                "idle_ms": round((time.monotonic() - t_idle) * 1000.0, 1),
                "error_type": type(exc).__name__,
                "errno": exc.errno,
                "error": redact_remote_secrets(str(exc)),
            }
    except Exception as exc:
        result["tcp_connect_and_idle"] = {
            "connect_ok": False,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "error_type": type(exc).__name__,
            "errno": getattr(exc, "errno", None),
            "error": redact_remote_secrets(str(exc)),
        }
        return result
    finally:
        if writer is not None:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    host_id = str(pair_record.get("HostID") or "")
    sys_buid = str(pair_record.get("SystemBUID") or "")

    # Probe 2: Direct StartSession with ProtocolVersion=2
    result["raw_start_session_v2"] = await _raw_lockdown_roundtrip(
        host,
        port,
        {
            "Label": "uita-ci-dedicated",
            "ProtocolVersion": "2",
            "Request": "StartSession",
            "HostID": host_id,
            "SystemBUID": sys_buid,
        },
    )

    # Probe 3: Direct StartSession without ProtocolVersion
    result["raw_start_session_minimal"] = await _raw_lockdown_roundtrip(
        host,
        port,
        {
            "Label": "pyMobileDevice",
            "Request": "StartSession",
            "HostID": host_id,
            "SystemBUID": sys_buid,
        },
    )

    # Probe 4: QueryType with ProtocolVersion=2
    result["raw_query_type_v2"] = await _raw_lockdown_roundtrip(
        host,
        port,
        {"Label": "uita-ci-dedicated", "ProtocolVersion": "2", "Request": "QueryType"},
    )

    # Probe 5: Unauthenticated GetValue(ProductVersion)
    result["raw_get_value_product_version"] = await _raw_lockdown_roundtrip(
        host,
        port,
        {"Label": "uita-ci-dedicated", "ProtocolVersion": "2", "Request": "GetValue", "Key": "ProductVersion"},
    )

    # Probe 6: Immediate TLS ClientHello (tests if port 62078 expects TLS-first without plaintext StartSession)
    t_tls = time.monotonic()
    tls_writer: asyncio.StreamWriter | None = None
    pem_path: str | None = None
    try:
        cert_pem = pair_record.get("HostCertificate")
        key_pem = pair_record.get("HostPrivateKey")
        if isinstance(cert_pem, (bytes, bytearray)) and isinstance(key_pem, (bytes, bytearray)):
            with tempfile.NamedTemporaryFile("w+b", delete=False) as tf:
                tf.write(bytes(cert_pem) + b"\n" + bytes(key_pem))
                pem_path = tf.name
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(certfile=pem_path)
            _, tls_writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx), timeout=6.0)
            result["raw_tls_first"] = {
                "ok": True,
                "elapsed_ms": round((time.monotonic() - t_tls) * 1000.0, 1),
            }
    except Exception as exc:
        result["raw_tls_first"] = {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - t_tls) * 1000.0, 1),
            "error_type": type(exc).__name__,
            "errno": getattr(exc, "errno", None),
            "error": redact_remote_secrets(str(exc)),
        }
    finally:
        if tls_writer is not None:
            tls_writer.close()
            with suppress(Exception):
                await tls_writer.wait_closed()
        if pem_path:
            with suppress(OSError):
                os.unlink(pem_path)

    return result


async def _connect_tcp_lockdown_start_session_first(
    *,
    hostname: str,
    identifier: str,
    pair_record: dict[str, Any],
    cache_dir: Path,
    port: int,
    label: str = "uita-ci-dedicated",
) -> Any:
    """Connect TcpLockdownClient by sending StartSession directly BEFORE QueryType/ValidatePair.

    Works around pymobiledevice3 11.69.0's _initialize() -> QueryType -> areestablish_connection() ->
    validate_pairing() bug where empty product_version ('0.0' < '7.0') sends legacy iOS 6 ValidatePair.
    """
    from pymobiledevice3.lockdown import TcpLockdownClient
    from pymobiledevice3.service_connection import ServiceConnection, create_ssl_context

    host_id = str(pair_record["HostID"])
    system_buid = str(pair_record["SystemBUID"])
    service = await ServiceConnection.create_using_tcp(hostname, port, keep_alive=True)
    client = TcpLockdownClient(
        service,
        host_id=host_id,
        hostname=hostname,
        identifier=identifier,
        label=label,
        system_buid=system_buid,
        pair_record=pair_record,
        pairing_records_cache_folder=cache_dir,
        port=port,
        keep_alive=True,
    )
    try:
        start_req = {
            "Label": label,
            "ProtocolVersion": "2",
            "Request": "StartSession",
            "HostID": host_id,
            "SystemBUID": system_buid,
        }
        start_session = await service.send_recv_plist(start_req)
        if not isinstance(start_session, dict) or start_session.get("Error"):
            raise RuntimeError(
                f"Direct StartSession rejected by lockdownd: {_sanitize_plist_response(start_session)}"
            )
        client.session_id = start_session.get("SessionID")
        if start_session.get("EnableSessionSSL"):
            with client.ssl_file() as pem_file:
                await client.service.start_tls(
                    create_ssl_context(
                        pem_file,
                        minimum_version=ssl.TLSVersion.TLSv1_2,
                        maximum_version=ssl.TLSVersion.TLSv1_3,
                    )
                )
        client.paired = True
        client.all_values = await client.get_value()
        client.udid = client.all_values.get("UniqueDeviceID") or identifier
        client.unique_chip_id = client.all_values.get("UniqueChipID")
        client.device_public_key = client.all_values.get("DevicePublicKey")
        client.product_type = client.all_values.get("ProductType")
        return client
    except Exception:
        with suppress(Exception):
            await client.close()
        raise


async def _connect_tcp_lockdown_resilient(
    *,
    hostname: str,
    identifier: str,
    pair_record: dict[str, Any],
    cache_dir: Path,
    port: int,
    diag_out: dict[str, Any] | None = None,
) -> Any:
    """Try pymobiledevice3 create_using_tcp(), falling back to direct StartSession-first handshake."""
    from pymobiledevice3.lockdown import create_using_tcp

    primary_err: Exception | None = None
    try:
        client = await asyncio.wait_for(
            create_using_tcp(
                hostname=hostname,
                identifier=identifier,
                pair_record=pair_record,
                pairing_records_cache_folder=cache_dir,
                port=port,
                autopair=False,
                keep_alive=True,
            ),
            timeout=25.0,
        )
        if getattr(client, "paired", False):
            if diag_out is not None:
                diag_out["connect_method"] = "create_using_tcp"
            return client
        # Unpaired despite pair_record — close and try StartSession-first
        with suppress(Exception):
            await client.close()
        primary_err = RuntimeError("create_using_tcp returned paired=False")
    except Exception as exc:
        primary_err = exc
        if diag_out is not None:
            diag_out["create_using_tcp_error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")

    # Fallback: StartSession-first directly over TCP (skips QueryType & legacy ValidatePair)
    try:
        client = await asyncio.wait_for(
            _connect_tcp_lockdown_start_session_first(
                hostname=hostname,
                identifier=identifier,
                pair_record=pair_record,
                cache_dir=cache_dir,
                port=port,
            ),
            timeout=25.0,
        )
        if diag_out is not None:
            diag_out["connect_method"] = "direct_start_session_first"
        return client
    except Exception as fallback_exc:
        if diag_out is not None:
            diag_out["direct_start_session_error"] = redact_remote_secrets(
                f"{type(fallback_exc).__name__}: {fallback_exc}"
            )
        raise primary_err from fallback_exc


DEFAULT_REMOTE_PAIRING_PORT = 49152
DEFAULT_REMOTE_XCTEST_PORT = 58199  # Inside 49152-65535 so existing RemotePairing Tailscale ACL covers Stage C!


def _png_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Parse (width, height) from a PNG IHDR header without external dependencies."""
    if not raw or len(raw) < 24 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    if raw[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    return (int(w), int(h)) if w > 0 and h > 0 else None


def _elapsed_ms(t0: float) -> float:
    return round((time.monotonic() - t0) * 1000.0, 1)


async def _probe_remotepairing_endpoint(
    host: str,
    udid: str,
    ports: tuple[int, ...] = (49152, 49153, 49154, 49155),
) -> dict[str, Any]:
    """Non-destructive probe of iOS RemotePairing TCP ports (default 49152) over Tailscale.

    Uses autopair=False (zero prompts on iPhone) to confirm whether RemotePairing answers and
    inspect sanitized wire handshake metadata (wireProtocolVersion, allowsIncomingTunnelConnections, model).
    """
    from pymobiledevice3.remote.tunnel_service import RemotePairingTunnelService

    result: dict[str, Any] = {
        "family": _ip_family_label(host),
        "ports_tested": list(ports),
        "open_port": None,
        "port_probes": {},
    }

    open_port: int | None = None
    for port in ports:
        t0 = time.monotonic()
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=5.0)
            connect_ms = round((time.monotonic() - t0) * 1000.0, 1)
            t_idle = time.monotonic()
            try:
                data = await asyncio.wait_for(reader.read(64), timeout=0.6)
                idle_ms = round((time.monotonic() - t_idle) * 1000.0, 1)
                idle_state = "eof_before_any_write" if data == b"" else f"server_bytes:{len(data)}"
            except asyncio.TimeoutError:
                idle_ms = 600.0
                idle_state = "open_after_600ms"
            except OSError as exc:
                idle_ms = round((time.monotonic() - t_idle) * 1000.0, 1)
                idle_state = f"os_error:{type(exc).__name__}:{exc.errno}"
            result["port_probes"][str(port)] = {
                "connect_ok": True,
                "connect_ms": connect_ms,
                "idle_state": idle_state,
                "idle_ms": idle_ms,
            }
            if idle_state == "open_after_600ms" and open_port is None:
                open_port = port
                break
        except Exception as exc:
            result["port_probes"][str(port)] = {
                "connect_ok": False,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "error_type": type(exc).__name__,
                "errno": getattr(exc, "errno", None),
                "error": redact_remote_secrets(str(exc)),
            }
        finally:
            if writer is not None:
                writer.close()
                with suppress(Exception):
                    await writer.wait_closed()

    result["open_port"] = open_port
    if open_port is None:
        return result

    # Read-only RemotePairing handshake probe (autopair=False -> never prompts on device)
    t_hs = time.monotonic()
    svc = RemotePairingTunnelService(udid, host, open_port, connect_timeout=8.0)
    try:
        await asyncio.wait_for(svc.connect(autopair=False), timeout=12.0)
        hs = svc.handshake_info if isinstance(svc.handshake_info, dict) else {}
        peer = hs.get("peerDeviceInfo") if isinstance(hs.get("peerDeviceInfo"), dict) else {}
        result["handshake_probe"] = {
            "ok": bool(hs),
            "port": open_port,
            "elapsed_ms": round((time.monotonic() - t_hs) * 1000.0, 1),
            "wire_protocol_version": hs.get("wireProtocolVersion"),
            "allows_incoming_tunnel_connections": hs.get("allowsIncomingTunnelConnections"),
            "peer_model": peer.get("model"),
            "peer_has_device_kvs": bool(peer.get("deviceKVSData")),
            "handshake_keys": sorted(str(k) for k in hs.keys()),
            "authenticated": getattr(svc, "client_cip", None) is not None,
        }
    except Exception as exc:
        hs = svc.handshake_info if isinstance(svc.handshake_info, dict) else {}
        result["handshake_probe"] = {
            "ok": bool(hs),
            "port": open_port,
            "elapsed_ms": round((time.monotonic() - t_hs) * 1000.0, 1),
            "handshake_keys": sorted(str(k) for k in hs.keys()) if hs else [],
            "allows_incoming_tunnel_connections": hs.get("allowsIncomingTunnelConnections") if hs else None,
            "wire_protocol_version": hs.get("wireProtocolVersion") if hs else None,
            "error_type": type(exc).__name__,
            "error": redact_remote_secrets(str(exc)),
        }
    finally:
        with suppress(Exception):
            await svc.close()
    return result


def _stage_remote_pairing_for_pmd3(store: IosPairingRecordStore) -> Path | None:
    """Copy `remote_<UDID>.plist` into pymobiledevice3's actual home folder (`get_home_folder()`,
    e.g. `~/.local/share/pymobiledevice3` on Linux) with 0600 permissions so
    `UserspaceRsdTunnel(remotepairing=True)` locates it automatically."""
    if not store.remote_pairing_plist_path or not store.remote_pairing_plist_path.is_file():
        return None
    try:
        from pymobiledevice3.common import get_home_folder
        from pymobiledevice3.pair_records import PAIRING_RECORD_EXT, get_remote_pairing_record_filename

        pmd3_dir = Path(get_home_folder())
        filename = f"{get_remote_pairing_record_filename(store.udid)}.{PAIRING_RECORD_EXT}"
    except Exception:
        pmd3_dir = Path.home() / ".pymobiledevice3"
        filename = f"remote_{store.udid}.plist"
    pmd3_dir.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(pmd3_dir, 0o700)
    dest = pmd3_dir / filename
    dest.write_bytes(store.remote_pairing_plist_path.read_bytes())
    with suppress(OSError):
        os.chmod(dest, 0o600)
    return dest


async def _run_stages(args: argparse.Namespace) -> dict[str, Any]:
    # Import pymobiledevice3 dynamically so unit tests without pymobiledevice3 still import this module.
    from pymobiledevice3.lockdown import create_using_tcp
    from pymobiledevice3.remote import tunnel_service, userspace_tunnel
    from pymobiledevice3.services import heartbeat, installation_proxy, mobile_image_mounter, os_trace
    from pymobiledevice3.services.dvt.instruments import dvt_provider, process_control, screenshot as dvt_screenshot
    from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    vpn_host = (args.vpn_host or "").strip().strip("[]")
    if not is_private_or_vpn_host(vpn_host):
        raise ValueError(f"Refusing direct iOS qualification to non-private host {vpn_host!r}. Use Tailscale/WireGuard IP.")

    vpn_host_v6 = (getattr(args, "vpn_host_v6", "") or "").strip().strip("[]")
    if vpn_host_v6 and not is_private_or_vpn_host(vpn_host_v6):
        raise ValueError(f"Refusing direct iOS qualification to non-private IPv6 host {vpn_host_v6!r}.")

    bundle = os.environ.get(args.bundle_env, "").strip()
    if not bundle:
        raise RuntimeError(f"Missing required GitHub Environment Secret `{args.bundle_env}`.")

    connectivity_only = args.stage == "connectivity"
    native_only = args.stage == "native"
    if connectivity_only:
        stages_requested = {"A", "B"}
    elif native_only:
        stages_requested = {"A", "B", "NATIVE"}
    elif args.stage == "all":
        stages_requested = {"A", "B", "C"}
        if getattr(args, "benchmark_native", False):
            stages_requested.add("NATIVE")
    else:
        stages_requested = {args.stage.upper()}
        if "C" in stages_requested:
            stages_requested.update({"A", "B"})
        elif "B" in stages_requested:
            stages_requested.add("A")
        if getattr(args, "benchmark_native", False):
            stages_requested.add("NATIVE")

    run_t0 = time.monotonic()
    perf: dict[str, Any] = {}
    report: dict[str, Any] = {
        "vpn_host_masked": _mask_ip(vpn_host),
        "transport": getattr(args, "transport", "auto"),
        "requested_stage": args.stage,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stage_a": {"ran": False, "ok": False, "checks": {}},
        "stage_b": {"ran": False, "ok": False, "checks": {}},
        "stage_native": {"ran": False, "ok": False, "checks": {}},
        "stage_c": {"ran": False, "ok": False, "checks": {}},
        "performance_ms": perf,
        "ok": False,
    }

    staged_home_rp: Path | None = None
    rsd_tunnel: Any = None
    tcp_lockdown: Any = None
    hb_task: asyncio.Task | None = None

    with (
        apply_wan_pytcp_tuning(enabled=bool(getattr(args, "wan_pytcp_tuning", False))) as wan_tuning_info,
        IosPairingRecordStore() as store,
        isolated_pmd3_home_folder(store.dir),
    ):
        report["wan_pytcp_tuning"] = wan_tuning_info
        store_info = store.restore_bundle(bundle)
        udid = args.udid.strip() or store_info["udid"]
        report["udid_masked"] = _mask_udid(udid)
        report["pairing_records"] = {
            "has_lockdown_record": store_info["has_lockdown_record"],
            "has_remote_pairing_record": store_info["has_remote_pairing_record"],
        }
        staged_home_rp = _stage_remote_pairing_for_pmd3(store)

        pair_record_dict: dict[str, Any] | None = None
        if store.lockdown_plist_path and store.lockdown_plist_path.is_file():
            pair_record_dict = plistlib.loads(store.lockdown_plist_path.read_bytes())
        if pair_record_dict is None and staged_home_rp is None:
            raise RuntimeError(
                "UITA_IOS_PAIRING_BUNDLE contains neither `<UDID>.plist` nor `remote_<UDID>.plist`."
            )

        rp_port = int(args.remote_pairing_port) if int(args.remote_pairing_port or 0) > 0 else DEFAULT_REMOTE_PAIRING_PORT

        try:
            # =====================================================================
            # STAGE A — Direct PC-Free iPhone Connectivity (RemotePairing :49152
            #           preferred over VPN/Tailscale; Lockdown :62078 fallback)
            # =====================================================================
            report["stage_a"]["ran"] = True
            active_host = vpn_host
            rsd: Any = None
            service_provider: Any = None
            tcp_diag: dict[str, Any] = {}
            if pair_record_dict is not None:
                tcp_diag["pair_record_meta"] = _summarize_pair_record_metadata(pair_record_dict)
            report["stage_a"]["tcp_diagnostics"] = tcp_diag

            # Path 1: RemotePairing over Tailscale (default port 49152) -> encrypted UserspaceRsdTunnel
            # On iOS 27.0.1+, lockdownd (:62078) accepts and immediately closes connections over Tailscale utun,
            # whereas RemotePairing (:49152) answers over Tailscale and exposes all RSD + Lockdown-over-RSD services.
            if staged_home_rp is not None:
                rp_attempt: dict[str, Any] = {"ok": False, "port": rp_port, "host_family": _ip_family_label(vpn_host)}
                t_conn = time.monotonic()
                try:
                    rsd_tunnel = userspace_tunnel.UserspaceRsdTunnel(
                        serial=udid,
                        autopair=False,
                        remotepairing=True,
                        remotepairing_address=(vpn_host, rp_port),
                    )
                    rsd = await asyncio.wait_for(rsd_tunnel.aopen(), timeout=30.0)
                    perf["rsd_connect_ms"] = _elapsed_ms(t_conn)
                    rp_attempt["ok"] = True
                    rp_attempt["connect_ms"] = perf["rsd_connect_ms"]
                    rp_attempt["rsd_udid"] = _mask_udid(str(getattr(rsd, "udid", udid)))
                    rp_attempt["rsd_product_version"] = getattr(rsd, "product_version", None)
                    service_provider = rsd
                    tcp_diag["connect_method"] = "remotepairing_userspace_rsd"
                except Exception as rp_exc:
                    rp_attempt["error_type"] = type(rp_exc).__name__
                    rp_attempt["error"] = redact_remote_secrets(str(rp_exc))
                    rp_attempt["classification"] = classify_ios_remote_error(str(rp_exc))
                    if rsd_tunnel is not None:
                        with suppress(Exception):
                            await rsd_tunnel.aclose()
                        rsd_tunnel = None
                tcp_diag["remotepairing_connect"] = rp_attempt

            # Path 2: Legacy direct TCP Lockdown (:62078) fallback (works on LAN / older iOS)
            if service_provider is None:
                if pair_record_dict is None:
                    tcp_diag["remotepairing_probe"] = await _probe_remotepairing_endpoint(
                        vpn_host, udid, ports=(rp_port, 49152, 49153, 49154, 49155)
                    )
                    raise RuntimeError(
                        f"RemotePairing over Tailscale failed on port {rp_port} and no Lockdown plist fallback exists."
                    )
                try:
                    tcp_lockdown = await _connect_tcp_lockdown_resilient(
                        hostname=vpn_host,
                        identifier=udid,
                        pair_record=pair_record_dict,
                        cache_dir=store.dir,
                        port=IOS_LOCKDOWN_PORT,
                        diag_out=tcp_diag,
                    )
                    service_provider = tcp_lockdown
                except Exception as primary_exc:
                    # Run wire-level diagnostics on primary host (:62078) AND probe RemotePairing (:49152)!
                    tcp_diag["ipv4_wire_probes"] = await _probe_raw_tcp_lockdown(
                        vpn_host, IOS_LOCKDOWN_PORT, pair_record_dict
                    )
                    probe_ports = tuple(dict.fromkeys((rp_port, 49152, 49153, 49154, 49155)))
                    tcp_diag["remotepairing_probe"] = await _probe_remotepairing_endpoint(
                        vpn_host, udid, ports=probe_ports
                    )
                    # If an IPv6 Tailscale address was also discovered, try it as well
                    if vpn_host_v6:
                        v6_diag: dict[str, Any] = {}
                        tcp_diag["ipv6_attempt"] = v6_diag
                        try:
                            tcp_lockdown = await _connect_tcp_lockdown_resilient(
                                hostname=vpn_host_v6,
                                identifier=udid,
                                pair_record=pair_record_dict,
                                cache_dir=store.dir,
                                port=IOS_LOCKDOWN_PORT,
                                diag_out=v6_diag,
                            )
                            active_host = vpn_host_v6
                            service_provider = tcp_lockdown
                            tcp_diag["active_family"] = "ipv6"
                        except Exception:
                            v6_diag["wire_probes"] = await _probe_raw_tcp_lockdown(
                                vpn_host_v6, IOS_LOCKDOWN_PORT, pair_record_dict
                            )
                            raise primary_exc
                    else:
                        raise

            if rsd is not None:
                report["stage_a"]["checks"]["lockdown_and_heartbeat"] = {
                    "ok": True,
                    "transport": "RemotePairing_over_Tailscale",
                    "port": rp_port,
                    "connect_method": "remotepairing_userspace_rsd",
                    "active_family": _ip_family_label(active_host),
                    "heartbeat_error": None,
                }
            else:
                # Use TcpLockdownClient's built-in single heartbeat manager when available
                # (starting a second concurrent HeartbeatService on the same host can cause iOS to drop services).
                hb_error: list[str] = []
                if hasattr(tcp_lockdown, "_ensure_heartbeat"):
                    try:
                        await asyncio.wait_for(tcp_lockdown._ensure_heartbeat(), timeout=10.0)
                        await asyncio.sleep(0.5)
                        hb_internal = getattr(tcp_lockdown, "_heartbeat", None)
                        hb_ok = hb_internal is not None and not hb_internal.done()
                        if not hb_ok:
                            hb_error.append("TcpLockdownClient built-in heartbeat did not stay active")
                    except Exception as exc:
                        hb_error.append(redact_remote_secrets(f"{type(exc).__name__}: {exc}"))
                else:
                    hb_ready = asyncio.Event()

                    async def _heartbeat_loop():
                        try:
                            hb = heartbeat.HeartbeatService(lockdown=tcp_lockdown)
                            hb_ready.set()
                            await hb.start()
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            hb_error.append(redact_remote_secrets(f"{type(exc).__name__}: {exc}"))
                            hb_ready.set()

                    hb_task = asyncio.create_task(_heartbeat_loop())
                    await asyncio.wait_for(hb_ready.wait(), timeout=10.0)
                    await asyncio.sleep(0.5)

                report["stage_a"]["checks"]["lockdown_and_heartbeat"] = {
                    "ok": len(hb_error) == 0,
                    "transport": "Lockdown_TCP_62078",
                    "port": IOS_LOCKDOWN_PORT,
                    "connect_method": tcp_diag.get("connect_method"),
                    "active_family": _ip_family_label(active_host),
                    "heartbeat_error": hb_error[0] if hb_error else None,
                }

            # Device info (non-secret hardware/OS metadata; omit personal DeviceName for privacy)
            all_vals = getattr(service_provider, "all_values", {}) or {}
            peer_info = getattr(service_provider, "peer_info", {}) or {}
            dev_info = {
                "ProductType": all_vals.get("ProductType") or peer_info.get("ProductType"),
                "ProductVersion": all_vals.get("ProductVersion") or getattr(service_provider, "product_version", None),
                "BuildVersion": all_vals.get("BuildVersion") or peer_info.get("BuildVersion"),
                "HardwareModel": all_vals.get("HardwareModel") or peer_info.get("HardwareModel"),
                "EnableWifiConnections": all_vals.get("EnableWifiConnections"),
                "PasswordProtected": all_vals.get("PasswordProtected")
                if "PasswordProtected" in all_vals
                else peer_info.get("PasswordProtected"),
            }
            report["stage_a"]["checks"]["device_info"] = {"ok": bool(dev_info.get("ProductVersion")), "info": dev_info}

            # List installed apps + install signed IPA directly (+ optional v1 -> v2 update check)
            installed_target_bid = (args.target_bundle_id or "").strip()
            installed_runner_bid = (args.runner_bundle_id or "").strip()
            async with installation_proxy.InstallationProxyService(lockdown=service_provider) as installer:
                t_list = time.monotonic()
                apps_before = await installer.get_apps(application_type="User")
                perf["list_apps_ms"] = _elapsed_ms(t_list)
                report["stage_a"]["checks"]["list_apps"] = {
                    "ok": True,
                    "user_app_count": len(apps_before),
                    "elapsed_ms": perf["list_apps_ms"],
                }

                if args.app_ipa:
                    ipa_meta = validate_ipa_archive(args.app_ipa)
                    target_bid = installed_target_bid or ipa_meta["bundle_id"]
                    installed_target_bid = target_bid
                    t_inst = time.monotonic()
                    await installer.install_from_local(Path(args.app_ipa))
                    perf["ipa_v1_install_ms"] = _elapsed_ms(t_inst)
                    apps_after = await installer.get_apps(bundle_identifiers=[target_bid] if target_bid else None)
                    installed_ok = bool(target_bid and target_bid in apps_after)
                    v1_info = apps_after.get(target_bid, {}) if installed_ok else {}
                    v1_short = str(v1_info.get("CFBundleShortVersionString") or "")
                    v1_build = str(v1_info.get("CFBundleVersion") or "")
                    report["stage_a"]["checks"]["ipa_install"] = {
                        "ok": installed_ok,
                        "bundle_id": target_bid,
                        "sha256": ipa_meta["sha256"],
                        "size_bytes": ipa_meta["size_bytes"],
                        "short_version": v1_short,
                        "build_version": v1_build,
                        "elapsed_ms": perf["ipa_v1_install_ms"],
                        "verified_installed": installed_ok,
                    }
                    if not installed_ok:
                        raise RuntimeError(f"IPA installed without error but bundle {target_bid!r} not found in get_apps().")

                    if args.app_update_ipa:
                        upd_meta = validate_ipa_archive(args.app_update_ipa)
                        if upd_meta["bundle_id"] != target_bid:
                            raise RuntimeError(
                                f"Update IPA bundle_id {upd_meta['bundle_id']!r} does not match v1 {target_bid!r}."
                            )
                        t_upd = time.monotonic()
                        await installer.install_from_local(Path(args.app_update_ipa))
                        perf["ipa_v2_update_ms"] = _elapsed_ms(t_upd)
                        apps_v2 = await installer.get_apps(bundle_identifiers=[target_bid])
                        v2_info = apps_v2.get(target_bid, {})
                        v2_short = str(v2_info.get("CFBundleShortVersionString") or "")
                        v2_build = str(v2_info.get("CFBundleVersion") or "")
                        version_changed = bool(v2_info) and ((v2_short, v2_build) != (v1_short, v1_build))
                        report["stage_a"]["checks"]["ipa_update"] = {
                            "ok": version_changed,
                            "bundle_id": target_bid,
                            "from_version": f"{v1_short} ({v1_build})",
                            "to_version": f"{v2_short} ({v2_build})",
                            "sha256": upd_meta["sha256"],
                            "size_bytes": upd_meta["size_bytes"],
                            "elapsed_ms": perf["ipa_v2_update_ms"],
                            "version_changed": version_changed,
                        }
                        if not version_changed:
                            raise RuntimeError(
                                f"IPA update installed but version stayed {v1_short} ({v1_build})."
                            )
                else:
                    report["stage_a"]["checks"]["ipa_install"] = {"ok": True, "skipped": "no --app-ipa supplied"}

            report["stage_a"]["ok"] = all(bool(c.get("ok")) for c in report["stage_a"]["checks"].values())
            if not report["stage_a"]["ok"]:
                raise RuntimeError("Stage A failed; stopping before Stage B.")

            # =====================================================================
            # STAGE B — CoreDevice & RSD verification (RemotePairing :49152 or Test 3B :62078)
            # =====================================================================
            if "B" in stages_requested:
                report["stage_b"]["ran"] = True

                if rsd is not None:
                    report["stage_b"]["checks"]["remotepairing_rsd_tunnel"] = {
                        "ok": True,
                        "method": "RemotePairing_over_Tailscale",
                        "port": rp_port,
                        "rsd_udid_masked": _mask_udid(str(getattr(rsd, "udid", udid))),
                        "rsd_product_version": getattr(rsd, "product_version", None),
                    }
                else:
                    # --- Test 3B: Direct CoreDeviceProxy over static TCP port 62078 ---
                    test3b_result: dict[str, Any] = {"ok": False, "method": "CoreDeviceProxy_over_TCP_62078"}
                    try:
                        async def _coredevice_provider_factory():
                            # Open dedicated TCP Lockdown socket for CoreDeviceTunnelProxy
                            cd_ld = await _connect_tcp_lockdown_resilient(
                                hostname=active_host,
                                identifier=udid,
                                pair_record=pair_record_dict,
                                cache_dir=store.dir,
                                port=IOS_LOCKDOWN_PORT,
                            )
                            proxy = await tunnel_service.CoreDeviceTunnelProxy.create(cd_ld)
                            return userspace_tunnel.TunnelProvider(service=proxy, lockdown=cd_ld)

                        rsd_tunnel = userspace_tunnel.UserspaceRsdTunnel(
                            serial=udid,
                            autopair=False,
                            provider_factory=_coredevice_provider_factory,
                        )
                        rsd = await asyncio.wait_for(rsd_tunnel.aopen(), timeout=25.0)
                        test3b_result["ok"] = True
                        test3b_result["rsd_udid_masked"] = _mask_udid(str(getattr(rsd, "udid", udid)))
                        test3b_result["rsd_product_version"] = getattr(rsd, "product_version", None)
                    except Exception as exc:
                        test3b_result["error_type"] = type(exc).__name__
                        test3b_result["error"] = redact_remote_secrets(str(exc))
                        test3b_result["classification"] = classify_ios_remote_error(str(exc))
                        if rsd_tunnel is not None:
                            with suppress(Exception):
                                await rsd_tunnel.aclose()
                            rsd_tunnel = None
                    report["stage_b"]["checks"]["test_3b_coredevice_proxy_62078"] = test3b_result

                    # --- Fallback: Dynamic RemotePairing over Tailscale ---
                    if rsd is None:
                        rp_result: dict[str, Any] = {"ok": False, "method": "RemotePairing_over_Tailscale"}
                        if staged_home_rp is not None:
                            try:
                                rsd_tunnel = userspace_tunnel.UserspaceRsdTunnel(
                                    serial=udid,
                                    autopair=False,
                                    remotepairing=True,
                                    remotepairing_address=(vpn_host, rp_port),
                                )
                                rsd = await asyncio.wait_for(rsd_tunnel.aopen(), timeout=25.0)
                                rp_result["ok"] = True
                                rp_result["port"] = rp_port
                            except Exception as exc:
                                rp_result["error_type"] = type(exc).__name__
                                rp_result["error"] = redact_remote_secrets(str(exc))
                                rp_result["classification"] = classify_ios_remote_error(str(exc))
                        else:
                            rp_result["error"] = (
                                "Test 3B failed and no `remote_<UDID>.plist` was present in UITA_IOS_PAIRING_BUNDLE "
                                f"for RemotePairing on port {rp_port}."
                            )
                        report["stage_b"]["checks"]["dynamic_remotepairing_fallback"] = rp_result

                if rsd is None:
                    if connectivity_only:
                        # Connectivity-only mode records Stage A success + exact Test 3B failure cleanly.
                        report["stage_b"]["ok"] = False
                        report["ok"] = report["stage_a"]["ok"]
                        return report
                    raise RuntimeError(
                        "Stage B could not establish an RSD tunnel via Test 3B (CoreDeviceProxy:62078) "
                        "or dynamic RemotePairing. Inspect stage_b.checks for exact root cause."
                    )

                # --- RSD Service Discovery ---
                peer_info_dict = getattr(rsd, "peer_info", None) or {}
                raw_services = peer_info_dict.get("Services") if isinstance(peer_info_dict, dict) else None
                if not isinstance(raw_services, dict):
                    raw_services = getattr(rsd, "services", None) or {}
                services = sorted(str(k) for k in raw_services.keys())
                report["stage_b"]["checks"]["rsd_service_discovery"] = {
                    "ok": len(services) > 0,
                    "service_count": len(services),
                    "has_dvt": any("instruments" in s.lower() or "dvt" in s.lower() for s in services),
                    "has_testmanagerd": any("testmanagerd" in s.lower() for s in services),
                    "has_installation_proxy": any("installation_proxy" in s.lower() for s in services),
                    "has_mobile_image_mounter": any("mobile_image_mounter" in s.lower() for s in services),
                    "sample_services": services[:25],
                }

                # --- Personalized DDI / Cryptex Mount ---
                ddi_res: dict[str, Any] = {"ok": False}
                t_ddi = time.monotonic()
                try:
                    await asyncio.wait_for(mobile_image_mounter.auto_mount(rsd), timeout=90.0)
                    ddi_res["ok"] = True
                    ddi_res["already_mounted"] = False
                except Exception as exc:
                    if type(exc).__name__ == "AlreadyMountedError" or "already mounted" in str(exc).lower():
                        ddi_res["ok"] = True
                        ddi_res["already_mounted"] = True
                    else:
                        ddi_res["error_type"] = type(exc).__name__
                        ddi_res["error"] = redact_remote_secrets(str(exc))
                        ddi_res["classification"] = classify_ios_remote_error(str(exc))
                perf["ddi_mount_ms"] = _elapsed_ms(t_ddi)
                ddi_res["elapsed_ms"] = perf["ddi_mount_ms"]
                report["stage_b"]["checks"]["ddi_or_cryptex_mount"] = ddi_res

                if connectivity_only:
                    # Lightweight connectivity-only mode avoids capturing personal screen pixels or syslog.
                    report["stage_b"]["ok"] = (
                        report["stage_b"]["checks"]["rsd_service_discovery"]["ok"]
                        and report["stage_b"]["checks"]["ddi_or_cryptex_mount"]["ok"]
                    )
                    report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"]
                    return report

                # --- Launch -> Foreground Screenshot -> Terminate -> Syslog ---
                # Launch LiveUIFixture BEFORE capturing screenshot so the screenshot shows our test fixture,
                # never the user's personal Home Screen.
                target_bid = installed_target_bid
                if not target_bid and args.app_ipa:
                    target_bid = validate_ipa_archive(args.app_ipa)["bundle_id"]
                    installed_target_bid = target_bid

                async with dvt_provider.DvtProvider(rsd) as dvt:
                    launched_pid: int | None = None
                    pc_res: dict[str, Any] = {"ok": False, "bundle_id": target_bid}
                    shot_res: dict[str, Any] = {"ok": False}

                    if target_bid:
                        try:
                            async with process_control.ProcessControl(dvt) as pc:
                                t_launch = time.monotonic()
                                launched_pid = await asyncio.wait_for(pc.launch(target_bid), timeout=20.0)
                                perf["app_launch_ms"] = _elapsed_ms(t_launch)
                                await asyncio.sleep(1.5)

                                # Capture DVT screenshot while LiveUIFixture is foreground
                                try:
                                    t_shot = time.monotonic()
                                    async with dvt_screenshot.Screenshot(dvt) as sc:
                                        png_bytes = await asyncio.wait_for(sc.get_screenshot(), timeout=20.0)
                                    perf["dvt_screenshot_ms"] = _elapsed_ms(t_shot)
                                    dims = _png_dimensions(png_bytes)
                                    (out_dir / "ios-stage-b-screenshot.png").write_bytes(png_bytes)
                                    shot_res = {
                                        "ok": dims is not None and len(png_bytes) > 1000,
                                        "bytes": len(png_bytes),
                                        "width": dims[0] if dims else None,
                                        "height": dims[1] if dims else None,
                                        "elapsed_ms": perf["dvt_screenshot_ms"],
                                    }
                                except Exception as exc:
                                    shot_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")

                                # Terminate launched fixture app cleanly
                                t_kill = time.monotonic()
                                await asyncio.wait_for(pc.kill(launched_pid), timeout=15.0)
                                perf["app_terminate_ms"] = _elapsed_ms(t_kill)
                                pc_res = {
                                    "ok": bool(launched_pid and launched_pid > 0),
                                    "bundle_id": target_bid,
                                    "pid": launched_pid,
                                    "terminated": True,
                                    "launch_ms": perf["app_launch_ms"],
                                    "terminate_ms": perf["app_terminate_ms"],
                                }
                        except Exception as exc:
                            pc_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                        report["stage_b"]["checks"]["launch_and_terminate"] = pc_res
                    else:
                        if getattr(args, "allow_arbitrary_foreground", False):
                            try:
                                t_shot = time.monotonic()
                                async with dvt_screenshot.Screenshot(dvt) as sc:
                                    png_bytes = await asyncio.wait_for(sc.get_screenshot(), timeout=20.0)
                                perf["dvt_screenshot_ms"] = _elapsed_ms(t_shot)
                                dims = _png_dimensions(png_bytes)
                                (out_dir / "ios-stage-b-screenshot.png").write_bytes(png_bytes)
                                shot_res = {
                                    "ok": dims is not None and len(png_bytes) > 1000,
                                    "bytes": len(png_bytes),
                                    "width": dims[0] if dims else None,
                                    "height": dims[1] if dims else None,
                                    "elapsed_ms": perf["dvt_screenshot_ms"],
                                }
                            except Exception as exc:
                                shot_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                        else:
                            shot_res = {
                                "ok": True,
                                "skipped": "no_fixture_target_refusing_personal_home_screen_capture",
                            }
                    report["stage_b"]["checks"]["screenshot"] = shot_res

                # Syslog (bounded 5-second collection via OsTraceService; secrets redacted)
                sys_res: dict[str, Any] = {"ok": False}
                t_sys = time.monotonic()
                try:
                    lines: list[str] = []
                    async with os_trace.OsTraceService(lockdown=rsd) as ost:
                        async def _collect():
                            async for entry in ost.syslog():
                                lines.append(redact_remote_secrets(str(entry)))
                                if len(lines) >= 25:
                                    break
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(_collect(), timeout=6.0)
                    perf["syslog_collect_ms"] = _elapsed_ms(t_sys)
                    (out_dir / "ios-syslog-sample.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                    sys_res = {"ok": len(lines) > 0, "lines": len(lines), "elapsed_ms": perf["syslog_collect_ms"]}
                except Exception as exc:
                    sys_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                report["stage_b"]["checks"]["syslog"] = sys_res

                b_core_ok = (
                    report["stage_b"]["checks"]["rsd_service_discovery"]["ok"]
                    and report["stage_b"]["checks"]["ddi_or_cryptex_mount"]["ok"]
                    and report["stage_b"]["checks"]["screenshot"]["ok"]
                    and report["stage_b"]["checks"]["syslog"]["ok"]
                    and report["stage_b"]["checks"].get("launch_and_terminate", {"ok": True})["ok"]
                )
                report["stage_b"]["ok"] = b_core_ok

            # =====================================================================
            # STAGE NATIVE — Runner-Free, Zero-Signing iOS 27+ CoreDevice Benchmark
            # =====================================================================
            if "NATIVE" in stages_requested and rsd is not None:
                t_nat = time.monotonic()
                native_rep = await _run_native_ios27_benchmark(
                    rsd,
                    out_dir,
                    target_bid=installed_target_bid,
                    allow_arbitrary_foreground=bool(getattr(args, "allow_arbitrary_foreground", False)),
                    test_pasteboard=bool(getattr(args, "test_pasteboard", False)),
                )
                perf["native_ios27_total_ms"] = _elapsed_ms(t_nat)
                report["stage_native"] = native_rep
                if native_rep["checks"].get("coredevice_screenshot", {}).get("elapsed_ms") is not None:
                    perf["coredevice_screenshot_ms"] = native_rep["checks"]["coredevice_screenshot"]["elapsed_ms"]
                hid_c = native_rep["checks"].get("universal_hid_session") or {}
                if hid_c.get("session_boot_ms") is not None:
                    perf["native_hid_boot_ms"] = hid_c["session_boot_ms"]
                    perf["native_hid_tap_ms"] = hid_c.get("tap_ms")
                    perf["native_hid_drag_ms"] = hid_c.get("drag_ms")
                    perf["native_hid_type_ms"] = hid_c.get("keyboard_type_ms")

            # =====================================================================
            # STAGE C — Full iOS UI Automation (UitaXCTestRunner + XCTestClient)
            # =====================================================================
            if "C" in stages_requested and rsd is not None:
                report["stage_c"]["ran"] = True
                if not args.runner_ipa:
                    raise ValueError("Stage C requires --runner-ipa.")
                runner_meta = validate_ipa_archive(args.runner_ipa)
                runner_bid = installed_runner_bid or runner_meta["bundle_id"]
                installed_runner_bid = runner_bid
                target_bid = installed_target_bid
                if not runner_bid or not target_bid:
                    raise ValueError("Stage C requires resolved runner and target bundle IDs.")

                # Filtered InstallationProxy lookup to decide whether the installed runner can be safely reused!
                want_reuse = bool(getattr(args, "reuse_runner", False))
                force_reinstall = bool(getattr(args, "force_reinstall_runner", False))
                use_streaming = bool(getattr(args, "streaming_install", False))
                t_lookup = time.monotonic()
                installed_runner_info: dict[str, Any] | None = None
                try:
                    async with installation_proxy.InstallationProxyService(lockdown=service_provider) as installer:
                        looked = await installer.lookup(
                            {
                                "BundleIDs": [runner_bid],
                                "ApplicationType": "User",
                                "ReturnAttributes": [
                                    "CFBundleIdentifier",
                                    "CFBundleVersion",
                                    "CFBundleShortVersionString",
                                    "UitaRunnerHash",
                                ],
                            }
                        )
                        if isinstance(looked, dict) and runner_bid in looked:
                            installed_runner_info = looked[runner_bid]
                except Exception:
                    installed_runner_info = None
                perf["runner_lookup_ms"] = _elapsed_ms(t_lookup)

                reuse_decision = decide_runner_reuse(
                    installed_runner_info,
                    runner_meta,
                    force_reinstall=(force_reinstall or not want_reuse),
                )
                runner_install_outcome = "reused"
                runner_install_profile: dict[str, Any] = {}

                async def _install_runner_now() -> dict[str, Any]:
                    if args.host_ipa:
                        await _install_ipa_profiled(service_provider, Path(args.host_ipa), streaming=use_streaming)
                    return await _install_ipa_profiled(service_provider, Path(args.runner_ipa), streaming=use_streaming)

                if not reuse_decision["can_reuse"]:
                    runner_install_outcome = "installed"
                    runner_install_profile = await _install_runner_now()
                    perf["runner_ipa_install_ms"] = runner_install_profile["total_ms"]
                    if "afc_upload_ms" in runner_install_profile:
                        perf["runner_afc_upload_ms"] = runner_install_profile["afc_upload_ms"]
                        perf["runner_installd_ms"] = runner_install_profile["installd_ms"]
                else:
                    perf["runner_ipa_install_ms"] = 0.0

                # Launch LiveUIFixture into the foreground so XCTest automates a live, visible app
                stage_c_app_pid: int | None = None
                try:
                    async with dvt_provider.DvtProvider(rsd) as dvt_c:
                        async with process_control.ProcessControl(dvt_c) as pc_c:
                            stage_c_app_pid = await asyncio.wait_for(pc_c.launch(target_bid), timeout=20.0)
                    await asyncio.sleep(0.6)
                except Exception as exc:
                    report["stage_c"]["target_prelaunch_warning"] = redact_remote_secrets(
                        f"{type(exc).__name__}: {exc}"
                    )

                xctest_port = int(args.xctest_port or DEFAULT_REMOTE_XCTEST_PORT)
                in_tunnel_mode = getattr(args, "xctest_in_tunnel", "always")
                transport_mode = str(getattr(args, "transport", "auto") or "auto")
                encrypted_vpn_transport = transport_mode in ("tailscale", "wireguard", "ikev2")
                allow_direct_fallback = (
                    in_tunnel_mode == "never"
                    or (in_tunnel_mode == "auto" and encrypted_vpn_transport)
                )
                stress_n = int(getattr(args, "stress_iterations", 0) or 0)
                xcui_session_timeout_s = max(600.0, 300.0 + stress_n * 25.0)

                async def _boot_and_verify_xctest() -> tuple[Any, Any, XCTestClient, str, dict[str, Any], RsdLoopbackForwarder | None, str, list[str]]:
                    token = secrets.token_hex(32)
                    cfg = await asyncio.wait_for(
                        TestConfig.create_for(
                            rsd,
                            runner_bundle_id=runner_bid,
                            target_bundle_id=target_bid,
                        ),
                        timeout=30.0,
                    )
                    cfg.runner_app_env = {
                        "UITA_XCTEST_TOKEN": token,
                        "UITA_XCTEST_PORT": str(xctest_port),
                        "UITA_TARGET_BUNDLE_ID": target_bid,
                    }
                    cfg.tests_to_run = ["UitaXCTestRunner/testServeForever"]
                    errs: list[str] = []
                    init_failed = asyncio.Event()

                    def _format_ns_error(err: Any) -> str:
                        domain = getattr(err, "domain", None)
                        code = getattr(err, "code", None)
                        info = getattr(err, "user_info", None)
                        desc = ""
                        if isinstance(info, dict):
                            parts = [
                                str(info.get(k))
                                for k in ("NSLocalizedDescription", "NSLocalizedFailureReason", "NSDebugDescription")
                                if info.get(k)
                            ]
                            desc = " — ".join(parts)
                        base = f"NSError(domain={domain!r}, code={code!r})"
                        return redact_remote_secrets(f"{base}: {desc}" if desc else f"{base}: {err}")

                    listener: Any = None
                    try:
                        from pymobiledevice3.services.dvt.testmanaged.xcuitest import XCUITestListener

                        class _UitaBootListener(XCUITestListener):
                            async def initialization_for_ui_testing_did_fail(self, error: Any) -> None:
                                msg = f"initializationForUITestingDidFailWithError: {_format_ns_error(error)}"
                                if "lock" in msg.lower():
                                    msg += " (Unlock the iPhone screen and disable Auto-Lock during active UI test runs.)"
                                errs.append(msg)
                                init_failed.set()

                            async def did_fail_to_bootstrap(self, error: Any) -> None:
                                errs.append(f"didFailToBootstrapWithError: {_format_ns_error(error)}")
                                init_failed.set()

                        listener = _UitaBootListener()
                    except Exception:
                        listener = None

                    async def _run_xcuitest():
                        try:
                            svc = XCUITestService(rsd)
                            if listener is not None:
                                await svc.run(cfg, timeout=xcui_session_timeout_s, listener=listener)
                            else:
                                await svc.run(cfg, timeout=xcui_session_timeout_s)
                        except asyncio.CancelledError:
                            pass
                        except Exception as exc:
                            errs.append(redact_remote_secrets(f"{type(exc).__name__}: {exc}"))
                            init_failed.set()

                    task = asyncio.create_task(_run_xcuitest())
                    fwd: RsdLoopbackForwarder | None = None
                    tunnel_client: XCTestClient | None = None
                    direct_client: XCTestClient | None = None
                    try:
                        if in_tunnel_mode in ("auto", "always"):
                            fwd = RsdLoopbackForwarder(rsd, xctest_port)
                            await fwd.start()
                            tunnel_client = XCTestClient(fwd.local_url, token=token, allow_private_network=False)

                        direct_url = f"http://{_format_http_host(active_host)}:{xctest_port}"
                        if allow_direct_fallback:
                            with suppress(ValueError):
                                direct_client = XCTestClient(direct_url, token=token, allow_private_network=True)

                        chosen_client: XCTestClient | None = None
                        chosen_url = ""
                        chosen_transport = ""
                        health_payload: dict[str, Any] = {}
                        for poll_i in range(45):
                            if task.done() or init_failed.is_set():
                                break
                            # Prefer encrypted in-tunnel loopback forwarder first!
                            if tunnel_client is not None:
                                try:
                                    res = await asyncio.to_thread(tunnel_client.health, timeout=2.5)
                                    if isinstance(res, dict) and res.get("ok"):
                                        chosen_client = tunnel_client
                                        chosen_url = fwd.local_url  # type: ignore[union-attr]
                                        chosen_transport = "rsd_encrypted_in_tunnel_loopback"
                                        health_payload = res
                                        break
                                except Exception:
                                    pass
                            # Fallback to direct encrypted-VPN HTTP leg ONLY when permitted
                            if direct_client is not None and (in_tunnel_mode == "never" or poll_i >= 3):
                                try:
                                    res = await asyncio.to_thread(direct_client.health, timeout=2.5)
                                    if isinstance(res, dict) and res.get("ok"):
                                        chosen_client = direct_client
                                        chosen_url = direct_url
                                        chosen_transport = "direct_encrypted_vpn_http"
                                        health_payload = res
                                        break
                                except Exception:
                                    pass
                            await asyncio.sleep(0.5)

                        if chosen_client is None:
                            raise RuntimeError(
                                f"UitaXCTestRunner did not become healthy on port {xctest_port} "
                                f"(mode={in_tunnel_mode}, direct_fallback={allow_direct_fallback}): {errs}"
                            )

                        # Validate stamped runner_hash on EVERY boot!
                        _verify_runner_health_identity(health_payload, runner_meta)

                        # Close unused candidate client/forwarder
                        if chosen_client is tunnel_client and direct_client is not None:
                            direct_client.close()
                            direct_client = None
                        elif chosen_client is direct_client:
                            if tunnel_client is not None:
                                tunnel_client.close()
                                tunnel_client = None
                            if fwd is not None:
                                await fwd.close()
                                fwd = None
                        return task, token, chosen_client, chosen_url, health_payload, fwd, chosen_transport, errs
                    except BaseException:
                        if tunnel_client is not None:
                            with suppress(Exception):
                                tunnel_client.close()
                        if direct_client is not None:
                            with suppress(Exception):
                                direct_client.close()
                        if fwd is not None:
                            with suppress(Exception):
                                await fwd.close()
                        task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await task
                        raise

                t_boot = time.monotonic()
                xcui_task: Any = None
                xctest_token = ""
                client: XCTestClient | None = None
                xctest_url = ""
                health_payload: dict[str, Any] = {}
                forwarder: RsdLoopbackForwarder | None = None
                xctest_transport_used = ""
                xcui_errs: list[str] = []

                try:
                    try:
                        (
                            xcui_task,
                            xctest_token,
                            client,
                            xctest_url,
                            health_payload,
                            forwarder,
                            xctest_transport_used,
                            xcui_errs,
                        ) = await _boot_and_verify_xctest()
                    except Exception as boot_exc:
                        if runner_install_outcome == "reused":
                            # Bounded single recovery: install fresh signed runner and re-verify (including hash check!)
                            runner_install_outcome = "reinstalled_after_validation_failure"
                            reuse_decision["reinstall_trigger"] = redact_remote_secrets(str(boot_exc))
                            runner_install_profile = await _install_runner_now()
                            perf["runner_ipa_install_ms"] = runner_install_profile["total_ms"]
                            if "afc_upload_ms" in runner_install_profile:
                                perf["runner_afc_upload_ms"] = runner_install_profile["afc_upload_ms"]
                                perf["runner_installd_ms"] = runner_install_profile["installd_ms"]
                            t_boot = time.monotonic()
                            (
                                xcui_task,
                                xctest_token,
                                client,
                                xctest_url,
                                health_payload,
                                forwarder,
                                xctest_transport_used,
                                xcui_errs,
                            ) = await _boot_and_verify_xctest()
                        else:
                            raise

                    perf["xctest_boot_ms"] = _elapsed_ms(t_boot)
                    report["stage_c"]["checks"]["install_xctest_runner"] = {
                        "ok": True,
                        "outcome": runner_install_outcome,
                        "reuse_decision": reuse_decision,
                        "runner_bundle_id": runner_bid,
                        "expected_runner_hash": runner_meta.get("runner_hash"),
                        "verified_runner_hash": health_payload.get("runner_hash"),
                        "size_bytes": runner_meta["size_bytes"],
                        "sha256": runner_meta["sha256"],
                        "elapsed_ms": perf["runner_ipa_install_ms"],
                        "install_profile": runner_install_profile,
                    }
                    report["stage_c"]["checks"]["xctest_server_ready"] = {
                        "ok": True,
                        "port": xctest_port,
                        "transport": xctest_transport_used,
                        "keep_alive_supported": bool(health_payload.get("keep_alive")),
                        "protocol_version": health_payload.get("protocol_version"),
                        "boot_ms": perf["xctest_boot_ms"],
                        "uptime_ms": health_payload.get("uptime_ms"),
                    }

                    # 1. Extract accessibility tree of LiveUIFixture
                    t_snap1 = time.monotonic()
                    snap_before = await asyncio.to_thread(
                        client.snapshot,
                        None,
                        bundle_id=target_bid,
                        include_remote=False,
                        timeout=15.0,
                    )
                    perf["snapshot_before_ms"] = _elapsed_ms(t_snap1)
                    nodes_b = snap_before.get("nodes") or []
                    texts_b = [
                        str(n.get("name") or n.get("label") or n.get("text") or "")
                        for n in nodes_b
                    ]
                    before_label_ok = any("BEFORE" in t for t in texts_b)
                    report["stage_c"]["checks"]["accessibility_tree"] = {
                        "ok": len(nodes_b) > 0 and before_label_ok,
                        "node_count": len(nodes_b),
                        "before_label_found": before_label_ok,
                        "viewport": list(client.last_viewport) if client.last_viewport else None,
                        "extract_ms": (snap_before.get("performance") or {}).get("extract_ms"),
                        "host_total_ms": perf["snapshot_before_ms"],
                    }

                    # 2. Locate fixture text field & Apply button from normalized accessibility tree
                    field_node = next(
                        (
                            n for n in nodes_b
                            if n.get("accessibility_id") == "fixture.field"
                            or n.get("resource_id") == "fixture.field"
                            or (n.get("role") or "").lower() in ("textbox", "text_field", "textfield")
                            or (n.get("native_role") or "").lower() == "textfield"
                        ),
                        None,
                    )
                    btn_node = next(
                        (
                            n for n in nodes_b
                            if (n.get("role") or "").lower() == "button"
                            and "apply change" in str(n.get("name") or n.get("label") or "").lower()
                        ),
                        None,
                    )
                    if not field_node or not btn_node or not field_node.get("bounds") or not btn_node.get("bounds"):
                        raise RuntimeError(
                            f"Could not locate fixture field/button in XCTest snapshot ({len(nodes_b)} nodes)."
                        )

                    row1_before = next(
                        (n for n in nodes_b if "swipe row 1" == str(n.get("name") or n.get("label") or "").strip().lower()),
                        None,
                    )
                    row1_y_before = (row1_before.get("bounds") or {}).get("y") if row1_before else None

                    fb = field_node["bounds"]
                    bb = btn_node["bounds"]
                    fx, fy = fb["x"] + fb["width"] / 2.0, fb["y"] + fb["height"] / 2.0
                    bx, by = bb["x"] + bb["width"] / 2.0, bb["y"] + bb["height"] / 2.0
                    non_modal_target = {"in_modal": False, "owner_app": target_bid}

                    # 3. Tap text field (verified non-modal target skips 8x modal IPC lookup!)
                    t_tap1 = time.monotonic()
                    tap1_resp = await asyncio.to_thread(
                        client.tap, fx, fy, bundle_id=target_bid, target=non_modal_target
                    )
                    perf["tap_field_ms"] = _elapsed_ms(t_tap1)
                    await asyncio.sleep(0.15)

                    # 4. Type text into field
                    t_type = time.monotonic()
                    type_resp = await asyncio.to_thread(client.type_text, "physical-ios-v5", bundle_id=target_bid)
                    perf["type_text_ms"] = _elapsed_ms(t_type)
                    await asyncio.sleep(0.1)

                    # 5. Tap "Apply change" button
                    t_tap2 = time.monotonic()
                    tap2_resp = await asyncio.to_thread(
                        client.tap, bx, by, bundle_id=target_bid, target=non_modal_target
                    )
                    perf["tap_apply_ms"] = _elapsed_ms(t_tap2)
                    await asyncio.sleep(0.25)

                    # 6. Swipe scroll view up using viewport coordinates
                    vp_w, vp_h = client.last_viewport or (393, 852)
                    sx = round(vp_w * 0.5)
                    sy1 = round(vp_h * 0.78)
                    sy2 = round(vp_h * 0.36)
                    t_swipe = time.monotonic()
                    drag_resp = await asyncio.to_thread(client.drag, sx, sy1, sx, sy2, hold=0.05)
                    perf["swipe_ms"] = _elapsed_ms(t_swipe)
                    await asyncio.sleep(0.2)

                    # 7. Verify post-interaction accessibility tree ("AFTER · physical-ios-v5" + scroll delta)
                    t_snap2 = time.monotonic()
                    snap_after = await asyncio.to_thread(
                        client.snapshot,
                        None,
                        bundle_id=target_bid,
                        include_remote=False,
                        timeout=15.0,
                    )
                    perf["snapshot_after_ms"] = _elapsed_ms(t_snap2)
                    nodes_a = snap_after.get("nodes") or []
                    texts_a = [
                        str(n.get("name") or n.get("label") or n.get("text") or "")
                        for n in nodes_a
                    ]
                    after_ok = any("AFTER" in t and "physical-ios-v5" in t for t in texts_a)

                    # 7b. Side-by-side Native RemoteAXService vs XCTestRunner parity on the EXACT same screen!
                    if probe_rsd_capabilities(rsd).get("native_bulk_ax_tree_supported") and stage_c_app_pid:
                        parity_native = NativeIos27Session(rsd)
                        try:
                            t_rc = time.monotonic()
                            rax_cold = await parity_native.snapshot_tree(
                                pid=int(stage_c_app_pid), bundle_id=target_bid, timeout_s=15.0
                            )
                            perf["remote_ax_cold_ms"] = _elapsed_ms(t_rc)
                            t_rw = time.monotonic()
                            rax_warm = await parity_native.snapshot_tree(
                                pid=int(stage_c_app_pid), bundle_id=target_bid, timeout_s=15.0
                            )
                            perf["remote_ax_warm_ms"] = _elapsed_ms(t_rw)
                            rax_nodes = rax_warm.get("nodes") or []
                            rax_texts = [
                                str(n.get("name") or n.get("label") or n.get("value") or "")
                                for n in rax_nodes
                            ]
                            rax_after_ok = any("AFTER" in t and "physical-ios-v5" in t for t in rax_texts)
                            rax_bounds_n = sum(
                                1
                                for n in rax_nodes
                                if isinstance(n.get("bounds"), dict)
                                and float(n["bounds"].get("width") or 0) > 0
                                and float(n["bounds"].get("height") or 0) > 0
                            )
                            report["stage_c"]["checks"]["remote_ax_vs_xctest_parity"] = {
                                "ok": bool(rax_warm.get("ok") and rax_after_ok and rax_bounds_n > 0),
                                "xctest_snapshot_ms": perf["snapshot_after_ms"],
                                "remote_ax_cold_ms": perf["remote_ax_cold_ms"],
                                "remote_ax_warm_ms": perf["remote_ax_warm_ms"],
                                "xctest_node_count": len(nodes_a),
                                "remote_ax_node_count": len(rax_nodes),
                                "remote_ax_nodes_with_bounds": rax_bounds_n,
                                "remote_ax_after_label_verified": rax_after_ok,
                                "remote_ax_secure_fields_redacted": sum(
                                    1 for n in rax_nodes if n.get("redacted") or n.get("secure")
                                ),
                            }
                        except Exception as rax_exc:
                            report["stage_c"]["checks"]["remote_ax_vs_xctest_parity"] = {
                                "ok": False,
                                "error": redact_remote_secrets(f"{type(rax_exc).__name__}: {rax_exc}"),
                            }
                        finally:
                            with suppress(Exception):
                                await parity_native.close()
                    row1_after = next(
                        (n for n in nodes_a if "swipe row 1" == str(n.get("name") or n.get("label") or "").strip().lower()),
                        None,
                    )
                    row1_y_after = (row1_after.get("bounds") or {}).get("y") if row1_after else None
                    swipe_moved = (
                        row1_y_before is not None
                        and (row1_y_after is None or row1_y_after < row1_y_before - 20)
                    )

                    # 8. Capture lossless PNG + fast observation JPEG screenshots
                    t_xshot = time.monotonic()
                    shot_c = await asyncio.to_thread(client.screenshot)
                    perf["xctest_screenshot_ms"] = _elapsed_ms(t_xshot)
                    shot_c_dims = _png_dimensions(shot_c) if shot_c else None
                    if shot_c:
                        (out_dir / "ios-stage-c-after.png").write_bytes(shot_c)

                    t_jshot = time.monotonic()
                    shot_jpeg = await asyncio.to_thread(client.screenshot, fmt="jpeg", quality=80, scale=0.5)
                    perf["xctest_screenshot_jpeg_half_ms"] = _elapsed_ms(t_jshot)
                    if shot_jpeg and shot_jpeg.startswith(b"\xff\xd8"):
                        (out_dir / "ios-stage-c-after-half.jpg").write_bytes(shot_jpeg)

                    # 9. Reconnection check: fresh XCTestClient instance authenticates & checks health
                    t_reconn = time.monotonic()
                    with XCTestClient(
                        xctest_url,
                        token=xctest_token,
                        allow_private_network=(xctest_transport_used != "rsd_encrypted_in_tunnel_loopback"),
                    ) as client2:
                        reconn_resp = await asyncio.to_thread(client2.health, timeout=5.0)
                    perf["reconnect_ms"] = _elapsed_ms(t_reconn)
                    reconn_ok = bool(isinstance(reconn_resp, dict) and reconn_resp.get("ok"))

                    report["stage_c"]["checks"]["ui_automation_scenario"] = {
                        "ok": after_ok and bool(shot_c_dims),
                        "after_label_verified": after_ok,
                        "swipe_moved": swipe_moved,
                        "row1_y_before": row1_y_before,
                        "row1_y_after": row1_y_after,
                        "screenshot_bytes": len(shot_c or b""),
                        "screenshot_dims": list(shot_c_dims) if shot_c_dims else None,
                        "screenshot_jpeg_half_bytes": len(shot_jpeg or b""),
                        "keep_alive_reused_connections": client.reused_connections,
                        "keep_alive_opened_connections": client.opened_connections,
                        "device_timings_ms": {
                            "tap_field_device_ms": tap1_resp.get("elapsed_ms"),
                            "tap_field_modal_ms": tap1_resp.get("modal_check_ms"),
                            "tap_apply_device_ms": tap2_resp.get("elapsed_ms"),
                            "type_device_ms": type_resp.get("elapsed_ms"),
                            "drag_device_ms": drag_resp.get("elapsed_ms"),
                        },
                    }
                    report["stage_c"]["checks"]["reconnection"] = {
                        "ok": reconn_ok,
                        "elapsed_ms": perf["reconnect_ms"],
                    }

                    # 10. Optional Long-Running Physical iPhone Stress & Reliability Suite
                    if stress_n > 0:
                        res_before = _process_resource_snapshot()
                        snap_lat: list[float] = []
                        tap_lat: list[float] = []
                        shot_lat: list[float] = []
                        reconn_lat: list[float] = []
                        failures: list[dict[str, Any]] = []
                        aborted_reason: str | None = None
                        t_stress = time.monotonic()
                        for i in range(stress_n):
                            if xcui_task is not None and xcui_task.done():
                                aborted_reason = f"xctest_session_exited_early:{xcui_errs[-1] if xcui_errs else 'unknown'}"
                                failures.append({"iteration": i + 1, "error": aborted_reason})
                                break
                            try:
                                ts = time.monotonic()
                                s = await asyncio.to_thread(
                                    client.snapshot, None, bundle_id=target_bid, include_remote=False, timeout=15.0
                                )
                                snap_lat.append(_elapsed_ms(ts))
                                if not (s.get("nodes") or []):
                                    raise RuntimeError("Empty snapshot during stress loop")

                                tt = time.monotonic()
                                await asyncio.to_thread(
                                    client.tap, bx, by, bundle_id=target_bid, target=non_modal_target
                                )
                                tap_lat.append(_elapsed_ms(tt))

                                if i % 4 == 0:
                                    tj = time.monotonic()
                                    jb = await asyncio.to_thread(client.screenshot, fmt="jpeg", quality=80, scale=0.5)
                                    shot_lat.append(_elapsed_ms(tj))
                                    if not jb or len(jb) < 500:
                                        raise RuntimeError("Invalid JPEG screenshot during stress loop")

                                if i % 5 == 4:
                                    tr = time.monotonic()
                                    with XCTestClient(
                                        xctest_url,
                                        token=xctest_token,
                                        allow_private_network=(xctest_transport_used != "rsd_encrypted_in_tunnel_loopback"),
                                    ) as fresh_cli:
                                        hr = await asyncio.to_thread(fresh_cli.health, timeout=5.0)
                                    reconn_lat.append(_elapsed_ms(tr))
                                    if not hr.get("ok"):
                                        raise RuntimeError("Fresh client reconnect health failed")
                            except Exception as st_exc:
                                failures.append({
                                    "iteration": i + 1,
                                    "error": redact_remote_secrets(f"{type(st_exc).__name__}: {st_exc}"),
                                })
                        res_after = _process_resource_snapshot()
                        perf["stress_total_ms"] = _elapsed_ms(t_stress)
                        report["stage_c"]["checks"]["stress_reliability"] = {
                            "ok": len(failures) == 0,
                            "iterations": stress_n,
                            "failures": len(failures),
                            "failure_samples": failures[:5],
                            "total_ms": perf["stress_total_ms"],
                            "snapshot_ms": {
                                "p50": _percentile(snap_lat, 50),
                                "p95": _percentile(snap_lat, 95),
                                "min": min(snap_lat) if snap_lat else None,
                                "max": max(snap_lat) if snap_lat else None,
                            },
                            "tap_ms": {
                                "p50": _percentile(tap_lat, 50),
                                "p95": _percentile(tap_lat, 95),
                                "min": min(tap_lat) if tap_lat else None,
                                "max": max(tap_lat) if tap_lat else None,
                            },
                            "jpeg_screenshot_ms": {
                                "p50": _percentile(shot_lat, 50),
                                "p95": _percentile(shot_lat, 95),
                            },
                            "reconnect_ms": {
                                "p50": _percentile(reconn_lat, 50),
                                "p95": _percentile(reconn_lat, 95),
                            },
                            "keep_alive_reused_connections": client.reused_connections,
                            "keep_alive_opened_connections": client.opened_connections,
                            "resources_before": res_before,
                            "resources_after": res_after,
                        }

                    report["stage_c"]["ok"] = all(bool(c.get("ok")) for c in report["stage_c"]["checks"].values())
                finally:
                    if client is not None:
                        with suppress(Exception):
                            await asyncio.to_thread(client.shutdown)
                    if forwarder is not None:
                        with suppress(Exception):
                            await forwarder.close()
                    if xcui_task is not None:
                        xcui_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await xcui_task
                    if stage_c_app_pid:
                        with suppress(Exception):
                            async with dvt_provider.DvtProvider(rsd) as dvt_clean:
                                async with process_control.ProcessControl(dvt_clean) as pc_clean:
                                    await asyncio.wait_for(pc_clean.kill(stage_c_app_pid), timeout=10.0)

            # Optional app cleanup (frees Free Apple account 3-app slots after CI run)
            if args.cleanup_apps and service_provider is not None:
                removed: list[str] = []
                with suppress(Exception):
                    async with installation_proxy.InstallationProxyService(lockdown=service_provider) as installer:
                        for bid in (installed_runner_bid, installed_target_bid):
                            if bid:
                                with suppress(Exception):
                                    await installer.uninstall(bid)
                                    removed.append(bid)
                report["cleanup_uninstalled"] = removed

            # Overall verdict respects requested stage(s)
            if args.stage == "A":
                report["ok"] = report["stage_a"]["ok"]
            elif args.stage == "B":
                report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"]
            elif args.stage == "native":
                report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"] and report["stage_native"]["ok"]
            else:
                native_gate = report["stage_native"]["ok"] if report["stage_native"]["ran"] else True
                report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"] and report["stage_c"]["ok"] and native_gate
        except Exception as exc:
            report["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
            report["ok"] = False
            print(json.dumps(report, indent=2), file=sys.stderr, flush=True)
            raise
        finally:
            if hb_task is not None:
                hb_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await hb_task
            if rsd_tunnel is not None:
                with suppress(Exception):
                    await rsd_tunnel.aclose()
            if tcp_lockdown is not None:
                with suppress(Exception):
                    await tcp_lockdown.close()
            if staged_home_rp is not None and staged_home_rp.is_file():
                with suppress(OSError):
                    staged_home_rp.write_bytes(b"\x00" * staged_home_rp.stat().st_size)
                    staged_home_rp.unlink(missing_ok=True)
            perf["total_qualification_ms"] = _elapsed_ms(run_t0)
            report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            (out_dir / "ios-qualification-report.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Physical iPhone PC-Free Qualification & Benchmark Runner")
    parser.add_argument("--stage", choices=("connectivity", "A", "B", "C", "native", "all"), default="connectivity")
    parser.add_argument("--transport", choices=SUPPORTED_IOS_TRANSPORTS, default="auto", help="Connectivity transport mode (direct, wireguard, ikev2, ssh-tunnel, tailscale, auto)")
    parser.add_argument("--vpn-host", required=True, help="iPhone private/routed IP (direct LAN, IKEv2, WireGuard, or Tailscale)")
    parser.add_argument("--vpn-host-v6", default="", help="Optional iPhone IPv6 private/ULA address")
    parser.add_argument("--udid", default="", help="Optional iPhone UDID override (defaults to bundle UDID)")
    parser.add_argument("--bundle-env", default="UITA_IOS_PAIRING_BUNDLE")
    parser.add_argument("--remote-pairing-port", type=int, default=DEFAULT_REMOTE_PAIRING_PORT, help="RemotePairing TCP port (default 49152)")
    parser.add_argument("--app-ipa", default="", help="Signed LiveUIFixture.ipa (v1) path")
    parser.add_argument("--app-update-ipa", default="", help="Optional signed LiveUIFixture-v2.ipa path to verify in-place app updates")
    parser.add_argument("--target-bundle-id", default="", help="Optional target app bundle ID (defaults to bundle ID inside --app-ipa)")
    parser.add_argument("--host-ipa", default="", help="Optional signed UitaRunnerHost.ipa path (not required at runtime)")
    parser.add_argument("--runner-ipa", default="", help="Signed UitaRunnerUITests-Runner.ipa path (Stage C)")
    parser.add_argument("--runner-bundle-id", default="", help="Optional runner bundle ID (defaults to bundle ID inside --runner-ipa)")
    parser.add_argument("--xctest-port", type=int, default=DEFAULT_REMOTE_XCTEST_PORT, help="UitaXCTestRunner HTTP port (default 58199)")
    parser.add_argument("--reuse-runner", action="store_true", help="Reuse compatible already-installed UitaXCTestRunner verified by UitaRunnerHash + /health")
    parser.add_argument("--force-reinstall-runner", action="store_true", help="Force cold reinstall of UitaXCTestRunner even when --reuse-runner is set")
    parser.add_argument("--wan-pytcp-tuning", action="store_true", help="Apply WAN/DERP-tuned PyTCP sysctls (higher RTO floor & nudge delay) on UserspaceRsdTunnel")
    parser.add_argument("--streaming-install", action="store_true", help="Use StreamingZipConduitService instead of AFC+InstallationProxy for runner install")
    parser.add_argument("--xctest-in-tunnel", choices=("auto", "always", "never"), default="always", help="Route XCTestClient HTTP inside encrypted UserspaceRsdTunnel loopback forwarder (default: always)")
    parser.add_argument("--benchmark-native", action="store_true", help="Run iOS 27+ runner-free CoreDevice ScreenCapture + UniversalHID + AXAudit benchmark")
    parser.add_argument("--test-pasteboard", action="store_true", help="Include CoreDevice pasteboard write/read test during native benchmark (off by default to protect clipboard)")
    parser.add_argument("--allow-arbitrary-foreground", action="store_true", help="Allow native screenshot/HID without launching a known test fixture app (NOT recommended on personal phones)")
    parser.add_argument("--stress-iterations", type=int, default=0, help="Run N sustained UI automation + keep-alive + reconnect stress cycles")
    parser.add_argument("--cleanup-apps", action="store_true", help="Uninstall fixture & runner apps after verification (frees Free account 3-app slots)")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    report = asyncio.run(_run_stages(args))
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
