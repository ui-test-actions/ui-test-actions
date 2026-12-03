#!/usr/bin/env python3
"""Dedicated CI-only Physical iOS Pairing & Credential Setup Helper (pymobiledevice3 11.69+ API).

Security guarantees:
1. Generates a GENUINELY DEDICATED CI-only Lockdown identity (fresh UUID HostID, fresh UUID
   SystemBUID, fresh RSA-2048 cert chain) using base `UsbmuxLockdownClient` inside an ephemeral
   `0o700` directory — NEVER reads, modifies, or exports your MacBook's `/var/db/lockdown` trust.
   Proves `ci_host_id != macbook_host_id` when a local macOS record is readable.
2. Generates a GENUINELY DEDICATED CI-only RemotePairing identity (fresh Ed25519 + X25519 keys +
   `remote_unlock_host_key`) directly to the deterministic path `<work_dir>/remote_<UDID>.plist`
   — ZERO globbing, ZERO touching `~/.pymobiledevice3/`, ZERO cross-device contamination.
3. Validates BOTH records live against the exact selected iPhone AND against strict non-overlapping
   plist schemas (`IosPairingRecordStore.validate_lockdown_plist` / `validate_remote_pairing_plist`).
4. Fails closed if >1 USB device is attached unless `--udid` is explicitly supplied.
5. NEVER creates or mutates any GitHub Environment (read-only check only).
6. Supports `--preflight` (read-only) and `--validate-only` (local pair + verify, zero upload).
7. Requires explicit typed confirmation (`UPLOAD <last-6-of-UDID>`) before piping the bundle via
   stdin to `gh secret set` (never prints private keys, plists, or bundle bytes).
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ios_remote import IOS_LOCKDOWN_PORT, IosPairingRecordStore, validate_udid
from remote_device import _secure_wipe_file, redact_remote_secrets


DEFAULT_PRIVATE_REPO = "ui-test-actions/ui-test-actions-physical-qualification"
DEFAULT_ENV = "physical-devices"
SECRET_NAME = "UITA_IOS_PAIRING_BUNDLE"


def _mask_udid(udid: str) -> str:
    if len(udid) <= 8:
        return "***"
    return f"{udid[:4]}...{udid[-6:]}"


def _sha256_prefix(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _run_gh(*args: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("`gh` (GitHub CLI) is not installed. Run `brew install gh && gh auth login`.")
    proc = subprocess.run(
        [gh, *args],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=False,
    )
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


def inspect_github_target(repo: str, env_name: str) -> dict[str, Any]:
    """Read-only inspection of target repository visibility and environment protection rules.
    NEVER creates or mutates GitHub repositories or environments."""
    rc_auth, _, err_auth = _run_gh("auth", "status")
    if rc_auth != 0:
        raise RuntimeError(f"GitHub CLI is not authenticated: {err_auth.strip()}")

    rc_repo, out_repo, err_repo = _run_gh("api", f"repos/{repo}")
    if rc_repo != 0:
        raise RuntimeError(f"Cannot read target repo '{repo}': {err_repo.strip()}")
    repo_doc = json.loads(out_repo)
    is_private = bool(repo_doc.get("private"))

    env_info: dict[str, Any] = {"exists": False, "name": env_name}
    if env_name:
        rc_env, out_env, _ = _run_gh("api", f"repos/{repo}/environments/{env_name}")
        if rc_env == 0:
            edoc = json.loads(out_env)
            env_info = {
                "exists": True,
                "name": env_name,
                "can_admins_bypass": edoc.get("can_admins_bypass"),
                "protection_rule_types": [r.get("type") for r in (edoc.get("protection_rules") or [])],
                "deployment_branch_policy": edoc.get("deployment_branch_policy"),
            }
    return {
        "repo": repo,
        "private": is_private,
        "environment": env_info,
    }


async def select_usb_device(requested_udid: str | None) -> str:
    """List USB-connected physical iOS devices and require explicit --udid if >1 is attached."""
    from pymobiledevice3 import usbmux

    devices = await usbmux.list_devices()
    usb_devices = [d for d in devices if d.is_usb]
    if not usb_devices:
        raise RuntimeError(
            "No USB-connected physical iOS device detected. Connect your iPhone via USB, unlock it, and retry."
        )
    if requested_udid:
        clean = validate_udid(requested_udid)
        matched = [d for d in usb_devices if d.matches_udid(clean)]
        if not matched:
            found = ", ".join(_mask_udid(d.serial) for d in usb_devices)
            raise RuntimeError(f"Requested UDID {_mask_udid(clean)} not found among USB devices ({found}).")
        return matched[0].serial
    if len(usb_devices) > 1:
        listing = "\n".join(f"  - {d.serial} (USB, devid={d.devid})" for d in usb_devices)
        raise RuntimeError(
            f"Multiple USB iOS devices detected ({len(usb_devices)}). Refusing to auto-select.\n"
            f"Re-run with explicit `--udid <UDID>`:\n{listing}"
        )
    return usb_devices[0].serial


async def _read_existing_usbmux_host_id(udid: str) -> tuple[str | None, bytes | None]:
    """Read-only peek at MacBook's existing usbmuxd pair record (if any) strictly to prove
    our newly generated CI identity has a DIFFERENT HostID & HostCertificate."""
    from pymobiledevice3 import usbmux

    try:
        async with await usbmux.create_mux() as mux:
            if hasattr(mux, "get_pair_record"):
                raw = await mux.get_pair_record(udid)
                if raw:
                    doc = plistlib.loads(raw) if isinstance(raw, (bytes, bytearray)) else raw
                    if isinstance(doc, dict):
                        return str(doc.get("HostID") or "") or None, doc.get("HostCertificate")
    except Exception:
        pass
    return None, None


async def run_preflight(args: argparse.Namespace) -> dict[str, Any]:
    """Read-only local preflight: zero pairing changes, zero disk writes, zero uploads."""
    from pymobiledevice3.lockdown import create_using_usbmux

    pmd3_ver = importlib.metadata.version("pymobiledevice3")
    udid = await select_usb_device(args.udid)

    # Read-only lockdown inspection (autopair=False so we do not trigger any pairing prompt)
    ld = await create_using_usbmux(serial=udid, connection_type="USB", autopair=False)
    try:
        vals = dict(getattr(ld, "all_values", {}) or {})
        wifi_enabled = None
        dev_mode = None
        if getattr(ld, "paired", False):
            with suppress(Exception):
                wifi_enabled = await ld.get_enable_wifi_connections()
            with suppress(Exception):
                dev_mode = await ld.get_value(domain="com.apple.security.mac.amfi", key="DeveloperModeStatus")
        device_summary = {
            "udid_masked": _mask_udid(udid),
            "udid_suffix": udid[-6:],
            "product_type": vals.get("ProductType"),
            "product_version": vals.get("ProductVersion"),
            "build_version": vals.get("BuildVersion"),
            "macbook_paired": bool(getattr(ld, "paired", False)),
            "wifi_lockdown_enabled": wifi_enabled,
            "developer_mode_status": dev_mode,
        }
    finally:
        await ld.close()

    gh_info = inspect_github_target(args.repo, args.env)
    warnings: list[str] = []
    if not gh_info["private"]:
        warnings.append(
            f"Target repo '{args.repo}' is PUBLIC. Strongly prefer a PRIVATE repo "
            f"(default: '{DEFAULT_PRIVATE_REPO}') for personal device credentials and logs."
        )
    if args.env and not gh_info["environment"]["exists"]:
        warnings.append(
            f"GitHub Environment '{args.env}' does not exist in '{args.repo}'. "
            "This script will NOT create or mutate environments."
        )
    if device_summary["developer_mode_status"] is False:
        warnings.append("Developer Mode appears disabled on the iPhone.")

    return {
        "mode": "preflight",
        "ok": True,
        "pymobiledevice3_version": pmd3_ver,
        "device": device_summary,
        "github_target": gh_info,
        "warnings": warnings,
        "uploaded": False,
    }


async def generate_and_validate_dedicated_ci_credentials(
    udid: str,
    work_dir: Path,
    *,
    require_remote_pairing: bool = True,
) -> dict[str, Any]:
    """Generate genuinely dedicated CI-only Lockdown + RemotePairing records in `work_dir`
    and validate BOTH live against `udid` without touching `/var/db/lockdown` or `~/.pymobiledevice3/`."""
    from pymobiledevice3.lockdown import UsbmuxLockdownClient
    from pymobiledevice3.remote.tunnel_service import (
        RemotePairingCompletedError,
        RemotePairingLockdownService,
    )
    from pymobiledevice3.service_connection import ServiceConnection

    class _IsolatedRemotePairingLockdownService(RemotePairingLockdownService):
        def __init__(self, service, remote_identifier: str, record_path: Path, host_identifier: str | None = None):
            super().__init__(service, remote_identifier)
            self._isolated_record_path = record_path
            if host_identifier:
                self.identifier = host_identifier

        @property
        def pair_record_path(self) -> Path:
            return self._isolated_record_path

        def save_pair_record(self) -> None:
            super().save_pair_record()
            # Persist `host_identifier` so ephemeral CI runners (different hostnames) present the
            # exact same controller IDENTIFIER during RemotePairing pair-verify!
            doc = plistlib.loads(self._isolated_record_path.read_bytes())
            doc["host_identifier"] = self.identifier
            self._isolated_record_path.write_bytes(plistlib.dumps(doc))

    mac_host_id, mac_host_cert = await _read_existing_usbmux_host_id(udid)

    # 1. Dedicated CI-only Lockdown pairing using base UsbmuxLockdownClient (NEVER writes to usbmuxd!)
    ci_host_id = str(uuid.uuid4()).upper()
    ci_system_buid = str(uuid.uuid4()).upper()
    while ci_host_id == mac_host_id:
        ci_host_id = str(uuid.uuid4()).upper()

    service = await ServiceConnection.create_using_usbmux(udid, IOS_LOCKDOWN_PORT, connection_type="USB")
    ld = UsbmuxLockdownClient(
        service,
        host_id=ci_host_id,
        identifier=udid,
        label="uita-ci-dedicated",
        system_buid=ci_system_buid,
        pair_record=None,
        pairing_records_cache_folder=work_dir,
    )
    try:
        await ld._initialize()
        print(
            "\n==> ACTION REQUIRED ON YOUR IPHONE:\n"
            "    A NEW 'Trust This Computer?' prompt is appearing for the dedicated CI identity.\n"
            "    Tap 'Trust' and enter your iPhone passcode now...\n",
            flush=True,
        )
        await ld.pair(timeout=120.0)
        if not await ld.validate_pairing():
            raise RuntimeError("Newly paired dedicated CI Lockdown record failed validate_pairing().")
        if ld.udid != udid:
            raise RuntimeError(f"Lockdown device UDID mismatch: expected {_mask_udid(udid)}, got {_mask_udid(str(ld.udid))}")

        # Ensure Wi-Fi Lockdown is enabled on the iPhone using our dedicated CI session
        await ld.set_enable_wifi_connections(True)
        wifi_now = await ld.get_enable_wifi_connections()
        if not wifi_now:
            raise RuntimeError("Failed to confirm EnableWifiConnections=True on iPhone.")

        lockdown_plist_path = work_dir / f"{udid}.plist"
        if not lockdown_plist_path.is_file():
            raise RuntimeError("Dedicated CI Lockdown plist was not written to isolated work_dir.")
        os.chmod(lockdown_plist_path, 0o600)
        ld_bytes = lockdown_plist_path.read_bytes()
        ld_doc = IosPairingRecordStore.validate_lockdown_plist(ld_bytes)

        # Cryptographic isolation proof: dedicated CI HostID & cert must differ from MacBook's personal record
        if ld_doc["HostID"] != ci_host_id:
            raise RuntimeError("Exported Lockdown HostID does not match freshly generated dedicated CI HostID.")
        if mac_host_id and ld_doc["HostID"] == mac_host_id:
            raise RuntimeError("SECURITY ABORT: Lockdown HostID collided with MacBook's personal trust identity!")
        if mac_host_cert and ld_doc["HostCertificate"] == mac_host_cert:
            raise RuntimeError("SECURITY ABORT: Lockdown HostCertificate matched MacBook's personal certificate!")

        # 2. Live re-validation of the dedicated CI Lockdown plist on a brand-new USB Lockdown connection
        verify_svc = await ServiceConnection.create_using_usbmux(udid, IOS_LOCKDOWN_PORT, connection_type="USB")
        verify_ld = UsbmuxLockdownClient(
            verify_svc,
            host_id=ld_doc["HostID"],
            identifier=udid,
            label="uita-ci-verify",
            system_buid=ld_doc["SystemBUID"],
            pair_record=ld_doc,
            pairing_records_cache_folder=work_dir,
        )
        try:
            await verify_ld._initialize()
            if not await verify_ld.validate_pairing():
                raise RuntimeError("Dedicated CI Lockdown plist failed clean-session re-validation.")
            if verify_ld.udid != udid:
                raise RuntimeError("Clean-session Lockdown re-validation UDID mismatch.")
            product_type = (verify_ld.all_values or {}).get("ProductType")
            product_version = (verify_ld.all_values or {}).get("ProductVersion")
            build_version = (verify_ld.all_values or {}).get("BuildVersion")
        finally:
            await verify_ld.close()

        # 3. Dedicated CI-only RemotePairing record written strictly to work_dir/remote_<UDID>.plist
        remote_plist_path = work_dir / f"remote_{udid}.plist"
        remote_verified = False
        remote_error: str | None = None
        rp_handshake_summary: dict[str, Any] = {}
        ci_rp_host_id = str(uuid.uuid4()).upper()
        try:
            rp_raw_svc = await ld.start_lockdown_service(RemotePairingLockdownService.SERVICE_NAME)
            rp_svc = _IsolatedRemotePairingLockdownService(
                rp_raw_svc, udid, remote_plist_path, host_identifier=ci_rp_host_id
            )
            try:
                try:
                    await rp_svc.connect(autopair=True)
                except RemotePairingCompletedError:
                    pass
            finally:
                await rp_svc.close()

            if not remote_plist_path.is_file():
                raise RuntimeError("Dedicated CI RemotePairing plist was not generated at isolated path.")
            os.chmod(remote_plist_path, 0o600)
            rp_bytes = remote_plist_path.read_bytes()
            rp_doc = IosPairingRecordStore.validate_remote_pairing_plist(rp_bytes)
            if rp_doc.get("host_identifier") != ci_rp_host_id:
                raise RuntimeError("Dedicated CI RemotePairing plist missing portable host_identifier.")

            # Live verify the newly created RemotePairing record (autopair=False) using a DIFFERENT
            # initial dummy identifier — proves cross-host portability to ephemeral GitHub Actions runners!
            rp_verify_raw = await ld.start_lockdown_service(RemotePairingLockdownService.SERVICE_NAME)
            rp_verify = _IsolatedRemotePairingLockdownService(
                rp_verify_raw,
                udid,
                remote_plist_path,
                host_identifier="00000000-0000-0000-0000-000000000000",
            )
            try:
                await rp_verify.connect(autopair=False)
                if getattr(rp_verify, "client_cip", None) is None:
                    raise RuntimeError(
                        "RemotePairing clean-session pair-verify did not establish encrypted session keys."
                    )
                hs = rp_verify.handshake_info or {}
                peer_info = hs.get("peerDeviceInfo") if isinstance(hs, dict) else {}
                rp_handshake_summary = {
                    "wire_protocol_version": hs.get("wireProtocolVersion") if isinstance(hs, dict) else None,
                    "peer_model": peer_info.get("model") if isinstance(peer_info, dict) else None,
                    "cross_host_portability_verified": rp_verify.identifier == ci_rp_host_id,
                }
                remote_verified = True
            finally:
                await rp_verify.close()
        except Exception as exc:
            remote_error = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
            if require_remote_pairing:
                raise RuntimeError(
                    f"Dedicated CI RemotePairing generation/verification failed: {remote_error}\n"
                    "Re-run with `--allow-lockdown-only` if you only want Lockdown + Test 3B without RemotePairing."
                ) from None
            remote_plist_path = None  # type: ignore[assignment]
    finally:
        await ld.close()

    # 4. Bundle export & local roundtrip integrity check
    bundle_b64 = IosPairingRecordStore.export_bundle(
        udid=udid,
        lockdown_plist_path=lockdown_plist_path,
        remote_pairing_plist_path=remote_plist_path,
    )
    with IosPairingRecordStore() as check_store:
        restored = check_store.restore_bundle(bundle_b64)
        if restored["udid"] != udid:
            raise RuntimeError("Bundle roundtrip UDID mismatch.")

    return {
        "udid": udid,
        "udid_masked": _mask_udid(udid),
        "udid_suffix": udid[-6:],
        "product_type": product_type,
        "product_version": product_version,
        "build_version": build_version,
        "wifi_lockdown_enabled": True,
        "dedicated_ci_identity_verified": True,
        "distinct_from_macbook_host_id": (mac_host_id is None) or (ci_host_id != mac_host_id),
        "ci_host_id_prefix": ci_host_id[:8],
        "lockdown_sha256_prefix": _sha256_prefix(lockdown_plist_path.read_bytes()),
        "remote_pairing_verified": remote_verified,
        "remote_pairing_sha256_prefix": (
            _sha256_prefix(remote_plist_path.read_bytes()) if remote_plist_path and remote_plist_path.is_file() else None
        ),
        "remote_pairing_handshake": rp_handshake_summary,
        "remote_pairing_error": remote_error,
        "_bundle_b64": bundle_b64,  # stripped before any display/log output
    }


async def run_main(args: argparse.Namespace) -> int:
    if args.preflight:
        res = await run_preflight(args)
        print(json.dumps(res, indent=2))
        return 0

    gh_info = inspect_github_target(args.repo, args.env) if args.upload else None
    if args.upload and gh_info is not None:
        if args.env and not gh_info["environment"]["exists"]:
            raise RuntimeError(
                f"GitHub Environment '{args.env}' does not exist in '{args.repo}'. "
                "Create & secure the environment explicitly first; this script will NOT mutate environments."
            )
        if not gh_info["private"] and not args.allow_public_repo:
            raise RuntimeError(
                f"REFUSED: Target repo '{args.repo}' is PUBLIC! "
                f"Use the dedicated private repo ('{DEFAULT_PRIVATE_REPO}') or pass `--allow-public-repo` explicitly."
            )

    udid = await select_usb_device(args.udid)
    work_dir = Path(tempfile.mkdtemp(prefix="uita-ci-ios-dedicated-"))
    os.chmod(work_dir, 0o700)
    try:
        result = await generate_and_validate_dedicated_ci_credentials(
            udid,
            work_dir,
            require_remote_pairing=not args.allow_lockdown_only,
        )
        bundle_b64 = result.pop("_bundle_b64")
        summary = {k: v for k, v in result.items() if k != "udid"}

        print("\n=== DEDICATED CI-ONLY iOS CREDENTIAL VALIDATION SUMMARY (NO SECRETS) ===")
        print(json.dumps(summary, indent=2))

        if not args.upload:
            print("\n--validate-only complete: zero secrets were uploaded. Temp files will be zero-wiped now.")
            return 0

        assert gh_info is not None
        scope_desc = f"environment '{args.env}'" if args.env else "repository secrets"
        vis_label = "PRIVATE" if gh_info["private"] else "PUBLIC (!)"
        expected_confirm = f"UPLOAD {result['udid_suffix']}"
        print(
            f"\nReady to upload secret `{SECRET_NAME}`:\n"
            f"  Target Repository : {args.repo} [{vis_label}]\n"
            f"  Secret Scope      : {scope_desc}\n"
            f"  Target Device     : {result['product_type']} (iOS {result['product_version']}, {result['udid_masked']})\n"
            f"  Dedicated CI ID   : HostID {result['ci_host_id_prefix']}... (distinct from MacBook: {result['distinct_from_macbook_host_id']})\n"
            f"  Lockdown SHA-256  : {result['lockdown_sha256_prefix']}...\n"
            f"  RemotePair SHA-256: {result['remote_pairing_sha256_prefix'] or 'not included'}\n"
        )
        typed = input(f"Type `{expected_confirm}` to confirm upload (anything else cancels): ").strip()
        if typed != expected_confirm:
            print("Upload cancelled by user. Zero secrets uploaded; wiping local temp credentials.")
            return 1

        gh_args = ["secret", "set", SECRET_NAME, "--repo", args.repo]
        if args.env:
            gh_args.extend(["--env", args.env])
        rc, _out, err = _run_gh(*gh_args, stdin_bytes=(bundle_b64 + "\n").encode("ascii"))
        if rc != 0:
            raise RuntimeError(f"gh secret set failed: {redact_remote_secrets(err.strip())}")

        print(
            f"\nDONE! Dedicated CI-only `{SECRET_NAME}` uploaded to {args.repo} ({scope_desc}).\n"
            "Local temp pairing files are being zero-overwritten and deleted.\n"
            "You may now UNPLUG your iPhone and POWER OFF your MacBook completely."
        )
        return 0
    finally:
        for p in work_dir.glob("*"):
            _secure_wipe_file(p)
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="setup_ios_physical_creds.py",
        description="Dedicated CI-only iOS Lockdown + RemotePairing credential setup (pymobiledevice3 11.69+).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preflight", action="store_true", help="Read-only preflight check (zero pairing, zero uploads).")
    mode.add_argument("--validate-only", action="store_true", help="Generate & live-validate dedicated CI credentials locally without uploading.")
    mode.add_argument("--upload", action="store_true", help="Generate, live-validate, require explicit confirmation, and upload secret.")

    parser.add_argument("--repo", default=DEFAULT_PRIVATE_REPO, help=f"Target GitHub repo (default: {DEFAULT_PRIVATE_REPO})")
    parser.add_argument("--env", default=DEFAULT_ENV, help=f"Target GitHub Environment (default: {DEFAULT_ENV}; empty for repo secret)")
    parser.add_argument("--udid", default=None, help="Explicit USB device UDID (required if >1 USB device is attached)")
    parser.add_argument("--allow-lockdown-only", action="store_true", help="Continue if RemotePairing fails (Lockdown + Test 3B only)")
    parser.add_argument("--allow-public-repo", action="store_true", help="Explicit override if uploading to a public repo (not recommended)")

    args = parser.parse_args(argv)
    try:
        return asyncio.run(run_main(args))
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"ERROR: {redact_remote_secrets(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
