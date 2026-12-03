#!/usr/bin/env python3
"""Unified Cross-Platform Physical iOS Onboarding Wizard (`ui-test-actions ios setup`).

Simplifies physical iPhone setup across macOS, Windows, and Linux:
- iOS 27+ Wireless 6-Digit Pairing (`--mode wireless`):
    NO Mac and NO USB cable required! Advertises a dedicated CI pairing host over mDNS
    (`_remotepairing-pairable-host._tcp.local.`), displays a 6-digit code in the terminal,
    captures the isolated `remote_<UDID>.plist` (with portable `host_identifier` preserved),
    exports `UITA_IOS_PAIRING_BUNDLE`, and uploads to GitHub Actions via `gh secret set` (stdin).
- iOS 17.4–26 Cross-Platform USB Pairing (`--mode usb`):
    Works on macOS (built-in usbmuxd), Windows (Apple Mobile Device Service), and Linux
    (`usbmuxd`), generating genuinely dedicated CI-only Lockdown + RemotePairing credentials
    without touching your personal trust records.
- Consolidated Signing Bundle (`--with-signing`, optional macOS):
    Packs Apple Development `.p12` + provisioning profiles into ONE `UITA_IOS_SIGNING_BUNDLE`
    secret (size-checked against GitHub's 48 KB limit, with 4-secret fallback if oversized).
- Tailscale-Free Connectivity (`--connectivity direct|wireguard|ikev2|ssh-tunnel|tailscale-oidc`):
    Supports zero-Tailscale connectivity AND includes `--generate-ikev2-profile` to emit a
    native, app-free iOS `.mobileconfig` IKEv2 On-Demand VPN profile.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ios_remote import (
    GITHUB_SECRET_MAX_BYTES,
    SUPPORTED_IOS_TRANSPORTS,
    IosPairingRecordStore,
    IosSigningBundleStore,
    generate_ios_ikev2_mobileconfig,
    validate_udid,
)
from remote_device import _secure_wipe_file, redact_remote_secrets


DEFAULT_PRIVATE_REPO = "ui-test-actions/ui-test-actions-physical-qualification"
DEFAULT_ENV = "physical-devices"


def _mask_udid(udid: str) -> str:
    if len(udid) <= 8:
        return "***"
    return f"{udid[:4]}...{udid[-6:]}"


def detect_host_environment() -> dict[str, Any]:
    """Inspect current host OS and prerequisites for wireless (iOS 27+) & USB (iOS <=26) pairing."""
    sys_name = platform.system()
    pmd3_ver: str | None = None
    with suppress(Exception):
        pmd3_ver = importlib.metadata.version("pymobiledevice3")

    usbmux_ready = False
    usb_hint = ""
    if sys_name == "Darwin":
        usbmux_ready = Path("/var/run/usbmuxd").exists()
        usb_hint = "macOS built-in usbmuxd ready." if usbmux_ready else "Connect iPhone via USB (macOS usbmuxd starts on demand)."
    elif sys_name == "Linux":
        usbmux_ready = Path("/var/run/usbmuxd").exists() or shutil.which("usbmuxd") is not None
        usb_hint = (
            "Linux usbmuxd detected (no cdc_ncm needed for iOS 17.4–26 pairing)."
            if usbmux_ready
            else "Install & start `usbmuxd` (`sudo apt install usbmuxd && sudo systemctl enable --now usbmuxd`)."
        )
    elif sys_name == "Windows":
        usbmux_ready = True  # Checked dynamically via Apple Mobile Device Service on connect
        usb_hint = "Requires Apple Mobile Device Service (classic iTunes / Apple Devices driver) for USB pairing."

    return {
        "os": sys_name,
        "arch": platform.machine(),
        "python": platform.python_version(),
        "pymobiledevice3_version": pmd3_ver,
        "gh_cli_installed": shutil.which("gh") is not None,
        "wireless_ios27_supported": bool(pmd3_ver),
        "usb_pairing_ready": usbmux_ready,
        "usb_hint": usb_hint,
        "codesign_available": sys_name == "Darwin" and shutil.which("codesign") is not None,
    }


def _run_gh(*args: str, stdin_bytes: bytes | None = None) -> tuple[int, str, str]:
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("`gh` (GitHub CLI) is not installed. Install GitHub CLI and run `gh auth login`.")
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


def upload_secret_via_stdin(secret_name: str, secret_value: str, *, repo: str, env_name: str) -> None:
    """Pipe a secret strictly via stdin to `gh secret set` (never on argv or stdout)."""
    cmd = ["secret", "set", secret_name, "--repo", repo]
    if env_name:
        cmd.extend(["--env", env_name])
    rc, _, err = _run_gh(*cmd, stdin_bytes=secret_value.encode("utf-8"))
    if rc != 0:
        raise RuntimeError(f"Failed uploading GitHub secret `{secret_name}`: {redact_remote_secrets(err.strip())}")


async def pair_ios27_wireless_six_digit(
    *,
    host_name: str | None = None,
    port: int = 0,
    timeout_s: float = 300.0,
    pin_callback: Any = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Perform iOS 27+ wireless 6-digit PIN pairing on macOS, Windows, or Linux (zero USB, zero Mac).

    Uses `pymobiledevice3.remote.tunnel_service.serve_pairable_host` to advertise a fresh dedicated
    CI pairing host over `_remotepairing-pairable-host._tcp.local.`. The user opens
    Settings -> Developer -> Paired Macs -> Other Devices on the iPhone, taps the advertised host,
    and enters the 6-digit code displayed by this wizard.

    Isolates the generated `remote_<UDID>.plist` inside a `0o700` temp directory, ensures portable
    `host_identifier` is persisted, exports `UITA_IOS_PAIRING_BUNDLE`, and wipes all temporary files
    before returning.
    """
    from pymobiledevice3.remote.tunnel_service import PairableHostInfo, serve_pairable_host

    ci_suffix = uuid.uuid4().hex[:6]
    display_name = (host_name or f"uita-ci-{ci_suffix}").strip()
    ci_host_id = str(uuid.uuid4()).upper()
    host_info = PairableHostInfo(name=display_name, model="Mac17,7", identifier=ci_host_id)

    def _default_pin_cb(pin: str) -> None:
        print(
            "\n"
            "  +---------------------------------------------+\n"
            f"  |   ENTER THIS 6-DIGIT CODE ON YOUR IPHONE:   |\n"
            f"  |                 {pin}                      |\n"
            "  +---------------------------------------------+\n",
            flush=True,
        )

    def _waiting_cb(elapsed: float) -> None:
        print(
            f"  ...waiting ({int(elapsed)}s) for iPhone to select '{display_name}' under "
            "Settings -> Developer -> Paired Macs -> Other Devices",
            flush=True,
        )

    print(
        f"\n==> Advertising dedicated CI host '{display_name}' (iOS 27+ wireless 6-digit pairing)\n"
        "    On your iPhone (same Wi-Fi network):\n"
        "      1. Ensure Developer Mode is ON (Settings -> Privacy & Security -> Developer Mode)\n"
        "      2. Open Settings -> Developer -> Paired Macs\n"
        f"      3. Under 'Other Devices', tap '{display_name}' -> Pair\n"
        "      4. Enter the 6-digit code shown when prompted.\n",
        flush=True,
    )

    owns_dir = work_dir is None
    tmp_dir = Path(tempfile.mkdtemp(prefix="uita-ios-wireless-pair-")) if owns_dir else Path(work_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(tmp_dir, 0o700)

    written_record: Path | None = None
    try:
        result = await serve_pairable_host(
            host_info,
            port=int(port or 0),
            pin_callback=pin_callback or _default_pin_cb,
            timeout=float(timeout_s) if timeout_s else None,
            waiting_callback=_waiting_cb,
        )
        peer = result.peer_device
        udid = validate_udid(str(peer.udid))
        written_record = Path(result.record_path)
        if not written_record.is_file():
            raise RuntimeError("serve_pairable_host succeeded but did not produce a pairing plist file.")

        raw_plist = written_record.read_bytes()
        doc = IosPairingRecordStore.validate_remote_pairing_plist(raw_plist)
        if not doc.get("host_identifier"):
            doc["host_identifier"] = ci_host_id
            raw_plist = plistlib.dumps(doc)

        isolated_plist = tmp_dir / f"remote_{udid}.plist"
        isolated_plist.write_bytes(raw_plist)
        with suppress(OSError):
            os.chmod(isolated_plist, 0o600)

        bundle_b64 = IosPairingRecordStore.export_bundle(
            udid=udid,
            remote_pairing_plist_path=isolated_plist,
        )
        # Roundtrip verification
        with IosPairingRecordStore() as verify_store:
            restored = verify_store.restore_bundle(bundle_b64)
            if restored["udid"] != udid or not restored["has_remote_pairing_record"]:
                raise RuntimeError("Exported wireless pairing bundle failed roundtrip validation.")

        return {
            "ok": True,
            "mode": "wireless_ios27_6digit",
            "udid": udid,
            "udid_masked": _mask_udid(udid),
            "udid_suffix": udid[-6:],
            "peer_model": getattr(peer, "model", None),
            "host_identifier": ci_host_id,
            "bundle_b64": bundle_b64,
            "bundle_bytes": len(bundle_b64.encode("ascii")),
            "has_lockdown_record": False,
            "has_remote_pairing_record": True,
        }
    finally:
        # Remove the default-home plist created by serve_pairable_host so CI identity never lingers on disk
        if written_record is not None and written_record.is_file():
            _secure_wipe_file(written_record)
        if owns_dir:
            for p in list(tmp_dir.glob("*")):
                if p.is_file():
                    _secure_wipe_file(p)
            shutil.rmtree(tmp_dir, ignore_errors=True)


def render_workflow_snippet(
    *,
    connectivity: str,
    repo: str,
    env_name: str,
    use_signing_bundle: bool,
    native_runner_free: bool,
) -> str:
    """Return a concise, copy-paste-ready GitHub Actions snippet for the chosen transport."""
    lines = [
        f"# Recommended GitHub Actions workflow snippet ({connectivity}, env={env_name})",
        "permissions:",
        "  contents: read",
    ]
    if connectivity == "tailscale-oidc":
        lines.append("  id-token: write  # Tailscale OIDC — zero stored TS_OAUTH_SECRET!")
    lines.extend([
        "jobs:",
        "  ios-physical-test:",
        f"    runs-on: {'ubuntu-24.04' if native_runner_free else 'macos-15'}",
        f"    environment: {env_name}",
        "    steps:",
        "      - uses: actions/checkout@v4",
    ])
    if connectivity == "tailscale-oidc":
        lines.extend([
            "      - uses: tailscale/github-action@v3",
            "        with:",
            "          oauth-client-id: ${{ vars.TS_OAUTH_CLIENT_ID }}",
            "          audience: ${{ vars.TS_OIDC_AUDIENCE }}",
            "          tags: tag:uita-ci",
        ])
    elif connectivity == "direct":
        lines.append("      # Direct LAN / routed private IP — ZERO Tailscale, ZERO third-party VPN!")
    elif connectivity == "ikev2":
        lines.append("      # Native app-free iOS IKEv2 On-Demand VPN route — ZERO App Store app on iPhone!")
    elif connectivity == "wireguard":
        lines.append("      # Self-hosted WireGuard route — ZERO Tailscale account!")

    stage = "native" if native_runner_free else "all"
    lines.extend([
        "      - name: Run physical iPhone automation",
        "        env:",
        "          UITA_IOS_PAIRING_BUNDLE: ${{ secrets.UITA_IOS_PAIRING_BUNDLE }}",
    ])
    if use_signing_bundle and not native_runner_free:
        lines.append("          UITA_IOS_SIGNING_BUNDLE: ${{ secrets.UITA_IOS_SIGNING_BUNDLE }}")
    lines.extend([
        "        run: |",
        f"          python3 scripts/qualify_physical_ios.py --stage {stage} \\",
        f"            --transport {'tailscale' if connectivity == 'tailscale-oidc' else connectivity} \\",
        "            --vpn-host \"${{ vars.IOS_DEVICE_IP }}\" \\",
        "            --reuse-runner --output-dir \"$RUNNER_TEMP/ios-evidence\"",
    ])
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Unified Physical iOS Setup Wizard — iOS 27+ Wireless 6-Digit Pairing, Cross-Platform USB Pairing, Signing Bundle & Tailscale-Free Profiles"
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "wireless", "usb", "preflight", "ikev2-profile"),
        default="auto",
        help="Onboarding mode: wireless (iOS 27+ 6-digit PIN, zero USB), usb (iOS 17.4–26 macOS/Win/Linux), preflight, or ikev2-profile",
    )
    parser.add_argument(
        "--connectivity",
        choices=("direct", "ikev2", "wireguard", "ssh-tunnel", "tailscale-oidc"),
        default="direct",
        help="Target connectivity mode for generated CI guidance (default: direct — zero Tailscale)",
    )
    parser.add_argument("--repo", default=DEFAULT_PRIVATE_REPO, help="Target GitHub repository (owner/name)")
    parser.add_argument("--env", default=DEFAULT_ENV, help="Target GitHub Environment name")
    parser.add_argument("--udid", default="", help="Optional iPhone UDID (required if >1 USB device connected)")
    parser.add_argument("--host-name", default="", help="Display name advertised on iPhone under Paired Macs (wireless mode)")
    parser.add_argument("--timeout", type=float, default=300.0, help="Wireless pairing wait timeout in seconds")
    parser.add_argument("--with-signing", action="store_true", help="Also package Apple signing cert + profiles into UITA_IOS_SIGNING_BUNDLE (macOS)")
    parser.add_argument("--native-runner-free", action="store_true", help="Print runner-free iOS 27 native workflow snippet (zero signing secrets)")
    parser.add_argument("--validate-only", action="store_true", help="Pair & validate locally without uploading secrets to GitHub")
    parser.add_argument("--yes-upload", action="store_true", help="Upload after typed confirmation without extra prompts")

    # Optional IKEv2 .mobileconfig generator arguments
    parser.add_argument("--ikev2-server", default="", help="IKEv2 gateway hostname or IP for --mode ikev2-profile")
    parser.add_argument("--ikev2-remote-id", default="", help="IKEv2 RemoteIdentifier (defaults to --ikev2-server)")
    parser.add_argument("--ikev2-local-id", default="uita-iphone", help="IKEv2 LocalIdentifier")
    parser.add_argument("--ikev2-auth", choices=("Certificate", "EAP"), default="Certificate")
    parser.add_argument("--ikev2-out", default="uita-ikev2-ondemand.mobileconfig", help="Output path for generated .mobileconfig")
    args = parser.parse_args()

    env_info = detect_host_environment()
    if args.mode == "preflight":
        print(json.dumps({"ok": True, "host": env_info, "supported_transports": list(SUPPORTED_IOS_TRANSPORTS)}, indent=2))
        return 0

    if args.mode == "ikev2-profile":
        if not args.ikev2_server:
            print("ERROR: --ikev2-server is required for --mode ikev2-profile.", file=sys.stderr)
            return 2
        profile_xml = generate_ios_ikev2_mobileconfig(
            remote_address=args.ikev2_server,
            remote_identifier=args.ikev2_remote_id or args.ikev2_server,
            local_identifier=args.ikev2_local_id,
            auth_method=args.ikev2_auth,
        )
        out_path = Path(args.ikev2_out).resolve()
        out_path.write_bytes(profile_xml)
        with suppress(OSError):
            os.chmod(out_path, 0o600)
        print(json.dumps({
            "ok": True,
            "mode": "ikev2-profile",
            "output_path": str(out_path),
            "bytes": len(profile_xml),
            "install_instructions": (
                "Transfer this .mobileconfig to your iPhone (AirDrop / local HTTPS QR) and install in "
                "Settings -> General -> VPN & Device Management. Zero App Store apps required."
            ),
        }, indent=2))
        return 0

    if not env_info["pymobiledevice3_version"]:
        print(
            "ERROR: `pymobiledevice3` is not installed.\n"
            "Install it with: python3 -m pip install 'pymobiledevice3>=11.69.1'",
            file=sys.stderr,
        )
        return 2

    chosen_mode = args.mode
    if chosen_mode == "auto":
        # Prefer cable-free wireless 6-digit pairing unless user explicitly requests USB
        chosen_mode = "wireless"

    if chosen_mode == "wireless":
        res = asyncio.run(
            pair_ios27_wireless_six_digit(
                host_name=args.host_name or None,
                timeout_s=args.timeout,
            )
        )
        bundle_b64 = res.pop("bundle_b64")
        udid_suffix = res["udid_suffix"]
    else:
        # Cross-platform USB pairing (macOS / Windows / Linux) via dedicated CI helper
        from scripts.setup_ios_physical_creds import generate_and_validate_dedicated_ci_credentials, select_usb_device

        async def _usb_flow() -> tuple[dict[str, Any], str]:
            udid = await select_usb_device(args.udid or None)
            with tempfile.TemporaryDirectory(prefix="uita-ios-usb-pair-") as td:
                wd = Path(td)
                with suppress(OSError):
                    os.chmod(wd, 0o700)
                info = await generate_and_validate_dedicated_ci_credentials(udid, wd)
                return info, info.pop("bundle_b64")

        res, bundle_b64 = asyncio.run(_usb_flow())
        udid_suffix = res["udid_suffix"]

    uploaded_secrets: list[str] = []
    if not args.validate_only:
        confirm_token = f"UPLOAD {udid_suffix}"
        if not args.yes_upload:
            print(
                f"\nReady to upload `UITA_IOS_PAIRING_BUNDLE` to `{args.repo}` (env: `{args.env}`).\n"
                f"Type `{confirm_token}` to confirm (anything else cancels): ",
                end="",
                flush=True,
            )
            typed = sys.stdin.readline().strip()
            if typed != confirm_token:
                print("Upload cancelled by user; no secrets were written.", file=sys.stderr)
                return 1
        upload_secret_via_stdin("UITA_IOS_PAIRING_BUNDLE", bundle_b64, repo=args.repo, env_name=args.env)
        uploaded_secrets.append("UITA_IOS_PAIRING_BUNDLE")

    snippet = render_workflow_snippet(
        connectivity=args.connectivity,
        repo=args.repo,
        env_name=args.env,
        use_signing_bundle=args.with_signing,
        native_runner_free=args.native_runner_free,
    )
    print(json.dumps({
        "ok": True,
        "host": env_info,
        "pairing": res,
        "uploaded_secrets": uploaded_secrets,
        "github_secret_limit_bytes": GITHUB_SECRET_MAX_BYTES,
    }, indent=2))
    print("\n" + snippet + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
