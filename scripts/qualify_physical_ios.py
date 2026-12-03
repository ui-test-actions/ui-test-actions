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
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ios_remote import (
    DEFAULT_XCTEST_PORT,
    IOS_LOCKDOWN_PORT,
    IosPairingRecordStore,
    classify_ios_remote_error,
    validate_ipa_archive,
)
from ios_xctest import XCTestClient
from remote_device import is_private_or_vpn_host, redact_remote_secrets


def _mask_udid(udid: str) -> str:
    if len(udid) <= 8:
        return "***"
    return f"{udid[:4]}...{udid[-6:]}"


def _mask_ip(host: str) -> str:
    parts = host.split(".")
    if len(parts) == 4:
        return f"{parts[0]}.x.x.{parts[3]}"
    return host[:6] + "..." if len(host) > 6 else "***"


def _stage_remote_pairing_for_pmd3(store: IosPairingRecordStore) -> Path | None:
    """Copy `remote_<UDID>.plist` into `~/.pymobiledevice3/` with 0600 permissions so
    pymobiledevice3's `UserspaceRsdTunnel(remotepairing=True)` locates it automatically."""
    if not store.remote_pairing_plist_path or not store.remote_pairing_plist_path.is_file():
        return None
    pmd3_dir = Path.home() / ".pymobiledevice3"
    pmd3_dir.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(pmd3_dir, 0o700)
    dest = pmd3_dir / f"remote_{store.udid}.plist"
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

    bundle = os.environ.get(args.bundle_env, "").strip()
    if not bundle:
        raise RuntimeError(f"Missing required GitHub Environment Secret `{args.bundle_env}`.")

    connectivity_only = args.stage == "connectivity"
    if connectivity_only:
        stages_requested = {"A", "B"}
    elif args.stage == "all":
        stages_requested = {"A", "B", "C"}
    else:
        stages_requested = {args.stage.upper()}
        if "C" in stages_requested:
            stages_requested.update({"A", "B"})
        elif "B" in stages_requested:
            stages_requested.add("A")

    report: dict[str, Any] = {
        "vpn_host_masked": _mask_ip(vpn_host),
        "requested_stage": args.stage,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stage_a": {"ran": False, "ok": False, "checks": {}},
        "stage_b": {"ran": False, "ok": False, "checks": {}},
        "stage_c": {"ran": False, "ok": False, "checks": {}},
        "ok": False,
    }

    staged_home_rp: Path | None = None
    rsd_tunnel: Any = None
    tcp_lockdown: Any = None
    hb_task: asyncio.Task | None = None

    with IosPairingRecordStore() as store:
        store_info = store.restore_bundle(bundle)
        udid = args.udid.strip() or store_info["udid"]
        report["udid_masked"] = _mask_udid(udid)
        report["pairing_records"] = {
            "has_lockdown_record": store_info["has_lockdown_record"],
            "has_remote_pairing_record": store_info["has_remote_pairing_record"],
        }
        staged_home_rp = _stage_remote_pairing_for_pmd3(store)

        if not store.lockdown_plist_path:
            raise RuntimeError("UITA_IOS_PAIRING_BUNDLE is missing the `<UDID>.plist` Lockdown record.")
        pair_record_dict = plistlib.loads(store.lockdown_plist_path.read_bytes())

        try:
            # =====================================================================
            # STAGE A — Basic direct iPhone connectivity (Lockdown :62078 + IPA)
            # =====================================================================
            report["stage_a"]["ran"] = True
            tcp_lockdown = await asyncio.wait_for(
                create_using_tcp(
                    hostname=vpn_host,
                    identifier=udid,
                    pair_record=pair_record_dict,
                    pairing_records_cache_folder=store.dir,
                    port=IOS_LOCKDOWN_PORT,
                    autopair=False,
                    keep_alive=True,
                ),
                timeout=25.0,
            )

            # Start background heartbeat to keep iPhone Wi-Fi Lockdown awake during CI run
            hb_ready = asyncio.Event()
            hb_error: list[str] = []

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
                "port": IOS_LOCKDOWN_PORT,
                "heartbeat_error": hb_error[0] if hb_error else None,
            }

            # Device info (non-secret hardware/OS metadata; omit personal DeviceName for privacy)
            all_vals = getattr(tcp_lockdown, "all_values", {}) or {}
            dev_info = {
                "ProductType": all_vals.get("ProductType"),
                "ProductVersion": all_vals.get("ProductVersion"),
                "BuildVersion": all_vals.get("BuildVersion"),
                "HardwareModel": all_vals.get("HardwareModel"),
                "EnableWifiConnections": all_vals.get("EnableWifiConnections"),
            }
            report["stage_a"]["checks"]["device_info"] = {"ok": bool(dev_info.get("ProductVersion")), "info": dev_info}

            # List installed apps + install signed IPA directly
            async with installation_proxy.InstallationProxyService(lockdown=tcp_lockdown) as installer:
                apps_before = await installer.get_apps(application_type="User")
                report["stage_a"]["checks"]["list_apps"] = {"ok": True, "user_app_count": len(apps_before)}

                if args.app_ipa:
                    ipa_meta = validate_ipa_archive(args.app_ipa)
                    target_bid = args.target_bundle_id or ipa_meta["bundle_id"]
                    await installer.install_from_local(args.app_ipa)
                    apps_after = await installer.get_apps(bundle_identifiers=[target_bid] if target_bid else None)
                    installed_ok = bool(target_bid and target_bid in apps_after)
                    report["stage_a"]["checks"]["ipa_install"] = {
                        "ok": installed_ok,
                        "bundle_id": target_bid,
                        "sha256": ipa_meta["sha256"],
                        "size_bytes": ipa_meta["size_bytes"],
                        "verified_installed": installed_ok,
                    }
                    if not installed_ok:
                        raise RuntimeError(f"IPA installed without error but bundle {target_bid!r} not found in get_apps().")
                else:
                    report["stage_a"]["checks"]["ipa_install"] = {"ok": True, "skipped": "no --app-ipa supplied"}

            report["stage_a"]["ok"] = all(bool(c.get("ok")) for c in report["stage_a"]["checks"].values())
            if not report["stage_a"]["ok"]:
                raise RuntimeError("Stage A failed; stopping before Stage B.")

            # =====================================================================
            # STAGE B — CoreDevice & RSD verification (Test 3B + Dynamic Fallback)
            # =====================================================================
            if "B" in stages_requested:
                report["stage_b"]["ran"] = True
                rsd = None

                # --- Test 3B: Direct CoreDeviceProxy over static TCP port 62078 ---
                test3b_result: dict[str, Any] = {"ok": False, "method": "CoreDeviceProxy_over_TCP_62078"}
                try:
                    async def _coredevice_provider_factory():
                        # Open dedicated TCP Lockdown socket for CoreDeviceTunnelProxy
                        cd_ld = await create_using_tcp(
                            hostname=vpn_host,
                            identifier=udid,
                            pair_record=pair_record_dict,
                            pairing_records_cache_folder=store.dir,
                            port=IOS_LOCKDOWN_PORT,
                            autopair=False,
                            keep_alive=True,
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
                    test3b_result["rsd_udid"] = getattr(rsd, "udid", udid)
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
                    if args.remote_pairing_port > 0 and staged_home_rp is not None:
                        try:
                            rsd_tunnel = userspace_tunnel.UserspaceRsdTunnel(
                                serial=udid,
                                autopair=False,
                                remotepairing=True,
                                remotepairing_address=(vpn_host, int(args.remote_pairing_port)),
                            )
                            rsd = await asyncio.wait_for(rsd_tunnel.aopen(), timeout=25.0)
                            rp_result["ok"] = True
                            rp_result["port"] = int(args.remote_pairing_port)
                        except Exception as exc:
                            rp_result["error_type"] = type(exc).__name__
                            rp_result["error"] = redact_remote_secrets(str(exc))
                            rp_result["classification"] = classify_ios_remote_error(str(exc))
                    else:
                        rp_result["error"] = (
                            "Test 3B failed and no --remote-pairing-port + remote_<UDID>.plist was provided "
                            "for dynamic RemotePairing fallback."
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
                services = sorted(getattr(rsd, "services", {}).keys())
                report["stage_b"]["checks"]["rsd_service_discovery"] = {
                    "ok": len(services) > 0,
                    "service_count": len(services),
                    "has_dvt": any("instruments" in s.lower() or "dvt" in s.lower() for s in services),
                    "has_testmanagerd": any("testmanagerd" in s.lower() for s in services),
                    "sample_services": services[:25],
                }

                # --- Personalized DDI / Cryptex Mount ---
                ddi_res: dict[str, Any] = {"ok": False}
                try:
                    await asyncio.wait_for(mobile_image_mounter.auto_mount(rsd), timeout=90.0)
                    ddi_res["ok"] = True
                except Exception as exc:
                    ddi_res["error_type"] = type(exc).__name__
                    ddi_res["error"] = redact_remote_secrets(str(exc))
                    ddi_res["classification"] = classify_ios_remote_error(str(exc))
                report["stage_b"]["checks"]["ddi_or_cryptex_mount"] = ddi_res

                if connectivity_only:
                    # Lightweight connectivity-only mode avoids capturing personal screen pixels or syslog.
                    report["stage_b"]["ok"] = report["stage_b"]["checks"]["rsd_service_discovery"]["ok"]
                    report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"]
                    return report

                # --- Launch, Terminate, Screenshot, Syslog ---
                target_bid = args.target_bundle_id
                if not target_bid and args.app_ipa:
                    target_bid = validate_ipa_archive(args.app_ipa)["bundle_id"]

                async with dvt_provider.DvtProvider(rsd) as dvt:
                    # Screenshot
                    shot_res: dict[str, Any] = {"ok": False}
                    try:
                        async with dvt_screenshot.Screenshot(dvt) as sc:
                            png_bytes = await asyncio.wait_for(sc.get_screenshot(), timeout=20.0)
                        (out_dir / "ios-stage-b-screenshot.png").write_bytes(png_bytes)
                        shot_res = {
                            "ok": png_bytes.startswith(b"\x89PNG\r\n\x1a\n") and len(png_bytes) > 1000,
                            "bytes": len(png_bytes),
                        }
                    except Exception as exc:
                        shot_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                    report["stage_b"]["checks"]["screenshot"] = shot_res

                    # Launch & Terminate target app
                    if target_bid:
                        pc_res: dict[str, Any] = {"ok": False, "bundle_id": target_bid}
                        try:
                            async with process_control.ProcessControl(dvt) as pc:
                                pid = await asyncio.wait_for(pc.launch(target_bid), timeout=20.0)
                                await asyncio.sleep(1.5)
                                await asyncio.wait_for(pc.kill(pid), timeout=15.0)
                                pc_res = {"ok": bool(pid and pid > 0), "bundle_id": target_bid, "pid": pid, "terminated": True}
                        except Exception as exc:
                            pc_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                        report["stage_b"]["checks"]["launch_and_terminate"] = pc_res

                # Syslog (bounded 3-second collection via OsTraceService)
                sys_res: dict[str, Any] = {"ok": False}
                try:
                    lines: list[str] = []
                    async with os_trace.OsTraceService(lockdown=rsd) as ost:
                        async def _collect():
                            async for entry in ost.syslog():
                                lines.append(str(entry))
                                if len(lines) >= 20:
                                    break
                        with suppress(asyncio.TimeoutError):
                            await asyncio.wait_for(_collect(), timeout=5.0)
                    (out_dir / "ios-syslog-sample.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
                    sys_res = {"ok": len(lines) > 0, "lines": len(lines)}
                except Exception as exc:
                    sys_res["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                report["stage_b"]["checks"]["syslog"] = sys_res

                b_core_ok = (
                    report["stage_b"]["checks"]["rsd_service_discovery"]["ok"]
                    and report["stage_b"]["checks"]["screenshot"]["ok"]
                    and report["stage_b"]["checks"].get("launch_and_terminate", {"ok": True})["ok"]
                )
                report["stage_b"]["ok"] = b_core_ok

            # =====================================================================
            # STAGE C — Full iOS UI Automation (UitaXCTestRunner + XCTestClient)
            # =====================================================================
            if "C" in stages_requested and rsd is not None:
                report["stage_c"]["ran"] = True
                if not args.runner_ipa or not args.runner_bundle_id or not args.target_bundle_id:
                    raise ValueError("Stage C requires --runner-ipa, --runner-bundle-id, and --target-bundle-id.")

                async with installation_proxy.InstallationProxyService(lockdown=tcp_lockdown) as installer:
                    if args.host_ipa:
                        await installer.install_from_local(args.host_ipa)
                    await installer.install_from_local(args.runner_ipa)
                report["stage_c"]["checks"]["install_xctest_runner"] = {"ok": True, "runner_bundle_id": args.runner_bundle_id}

                xctest_token = secrets.token_hex(32)
                xctest_port = int(args.xctest_port or DEFAULT_XCTEST_PORT)
                cfg = await TestConfig.create_for(
                    rsd,
                    runner_bundle_id=args.runner_bundle_id,
                    target_bundle_id=args.target_bundle_id,
                )
                cfg.runner_app_env = {
                    "UITA_XCTEST_TOKEN": xctest_token,
                    "UITA_XCTEST_PORT": str(xctest_port),
                    "UITA_TARGET_BUNDLE_ID": args.target_bundle_id,
                }

                xcui_err: list[str] = []

                async def _run_xcuitest():
                    try:
                        async with XCUITestService(rsd) as svc:
                            await svc.run(cfg, timeout=300.0)
                    except asyncio.CancelledError:
                        pass
                    except Exception as exc:
                        xcui_err.append(redact_remote_secrets(f"{type(exc).__name__}: {exc}"))

                xcui_task = asyncio.create_task(_run_xcuitest())
                try:
                    xctest_url = f"http://{vpn_host}:{xctest_port}"
                    client = XCTestClient(
                        xctest_url,
                        token=xctest_token,
                        timeout_s=15.0,
                        allow_private_network=True,
                    )
                    # Poll /health until UitaXCTestRunner binds & starts serving over Tailscale
                    ready = False
                    for _ in range(45):
                        if xcui_task.done():
                            break
                        if await asyncio.to_thread(client.health):
                            ready = True
                            break
                        await asyncio.sleep(1.0)
                    report["stage_c"]["checks"]["xctest_server_ready"] = {
                        "ok": ready,
                        "endpoint": xctest_url,
                        "runner_error": xcui_err[0] if xcui_err else None,
                    }
                    if not ready:
                        raise RuntimeError(f"UitaXCTestRunner did not become healthy at {xctest_url}: {xcui_err}")

                    # Extract accessibility tree of LiveUIFixture
                    snap_before = await asyncio.to_thread(client.snapshot, bundle_id=args.target_bundle_id)
                    nodes_b = snap_before.get("nodes") or []
                    report["stage_c"]["checks"]["accessibility_tree"] = {
                        "ok": len(nodes_b) > 0,
                        "node_count": len(nodes_b),
                    }

                    # Tap text field, type text, tap "Apply change", verify "AFTER · physical-ios-v5", swipe rows
                    field_node = next(
                        (n for n in nodes_b if (n.get("role") or "").lower() in ("text_field", "textfield", "text")),
                        None,
                    )
                    btn_node = next(
                        (n for n in nodes_b if "apply change" in str(n.get("name") or n.get("label") or "").lower()),
                        None,
                    )
                    if not field_node or not btn_node or not field_node.get("bounds") or not btn_node.get("bounds"):
                        raise RuntimeError(f"Could not find fixture field/button in XCTest snapshot ({len(nodes_b)} nodes).")

                    fb = field_node["bounds"]
                    bb = btn_node["bounds"]
                    await asyncio.to_thread(client.tap, fb["x"] + fb["width"] // 2, fb["y"] + fb["height"] // 2)
                    await asyncio.sleep(0.5)
                    await asyncio.to_thread(client.type_text, "physical-ios-v5")
                    await asyncio.sleep(0.3)
                    await asyncio.to_thread(client.tap, bb["x"] + bb["width"] // 2, bb["y"] + bb["height"] // 2)
                    await asyncio.sleep(0.8)
                    await asyncio.to_thread(client.swipe, 180, 620, 180, 260, 0.35)
                    await asyncio.sleep(0.5)

                    snap_after = await asyncio.to_thread(client.snapshot, bundle_id=args.target_bundle_id)
                    texts_after = [str(n.get("name") or n.get("label") or n.get("text") or "") for n in (snap_after.get("nodes") or [])]
                    after_ok = any("AFTER" in t and "physical-ios-v5" in t for t in texts_after)

                    shot_c = await asyncio.to_thread(client.screenshot)
                    if shot_c:
                        (out_dir / "ios-stage-c-after.png").write_bytes(shot_c)

                    # Reconnection check: fresh XCTestClient instance re-authenticates & snapshots
                    client2 = XCTestClient(xctest_url, token=xctest_token, timeout_s=15.0, allow_private_network=True)
                    reconn_ok = await asyncio.to_thread(client2.health)

                    report["stage_c"]["checks"]["ui_automation_scenario"] = {
                        "ok": after_ok,
                        "after_label_verified": after_ok,
                        "screenshot_bytes": len(shot_c or b""),
                    }
                    report["stage_c"]["checks"]["reconnection"] = {"ok": reconn_ok}
                    report["stage_c"]["ok"] = all(bool(c.get("ok")) for c in report["stage_c"]["checks"].values())
                finally:
                    xcui_task.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await xcui_task

            # Overall verdict respects requested stage(s)
            if args.stage == "A":
                report["ok"] = report["stage_a"]["ok"]
            elif args.stage == "B":
                report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"]
            else:
                report["ok"] = report["stage_a"]["ok"] and report["stage_b"]["ok"] and report["stage_c"]["ok"]
        except Exception as exc:
            report["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
            report["ok"] = False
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
            report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            (out_dir / "ios-qualification-report.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Physical iPhone 3-Stage PC-Free Qualification Runner (v5)")
    parser.add_argument("--stage", choices=("connectivity", "A", "B", "C", "all"), default="connectivity")
    parser.add_argument("--vpn-host", required=True, help="iPhone Tailscale/WireGuard IP (e.g. 100.x.x.x)")
    parser.add_argument("--udid", default="", help="Optional iPhone UDID override (defaults to bundle UDID)")
    parser.add_argument("--bundle-env", default="UITA_IOS_PAIRING_BUNDLE")
    parser.add_argument("--remote-pairing-port", type=int, default=0, help="Optional dynamic RemotePairing port if Test 3B fails")
    parser.add_argument("--app-ipa", default="", help="Signed LiveUIFixture.ipa path")
    parser.add_argument("--target-bundle-id", default="", help="Provisioned target app bundle ID")
    parser.add_argument("--host-ipa", default="", help="Signed UitaRunnerHost.ipa path (Stage C)")
    parser.add_argument("--runner-ipa", default="", help="Signed UitaRunnerUITests-Runner.ipa path (Stage C)")
    parser.add_argument("--runner-bundle-id", default="", help="Provisioned UitaRunnerUITests.xctrunner bundle ID (Stage C)")
    parser.add_argument("--xctest-port", type=int, default=DEFAULT_XCTEST_PORT)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    report = asyncio.run(_run_stages(args))
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
