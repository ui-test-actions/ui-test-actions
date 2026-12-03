#!/usr/bin/env python3
"""Unified Cross-Platform Physical iOS Onboarding Wizard (`ui-test-actions ios setup`).

Simplifies physical iPhone setup across macOS, Windows, and Linux:
- iOS 27+ Wireless 6-Digit Pairing (`--mode wireless`):
    NO Mac and NO USB cable required! Runs `serve_pairable_host` inside an isolated ephemeral
    `0o700` home folder (NEVER reads, overwrites, or deletes the operator's personal
    `~/.local/share/pymobiledevice3` records!), advertises over `_remotepairing-pairable-host._tcp.local.`,
    displays the 6-digit PIN in the terminal, exports `UITA_IOS_PAIRING_BUNDLE`, and uploads to
    GitHub Actions via `gh secret set` (stdin) after repo/environment safety verification.
- iOS 17.4–26 Cross-Platform USB Pairing (`--mode usb`):
    Works on macOS (built-in usbmuxd), Windows (Apple Mobile Device Service), and Linux
    (`usbmuxd`), generating genuinely dedicated CI-only Lockdown + RemotePairing credentials.
- Consolidated Signing Bundle (`--with-signing`, optional macOS):
    Invokes `setup_ios_signing_creds.py --upload --single-secret` to pack Apple cert + profiles
    into ONE `UITA_IOS_SIGNING_BUNDLE` secret (size-checked against GitHub's 48 KB limit).
- Tailscale-Free Connectivity (`--connectivity direct|wireguard|ikev2|ssh-tunnel|tailscale-oidc`):
    Supports zero-Tailscale connectivity AND includes `--mode ikev2-profile` to emit a native,
    app-free iOS `.mobileconfig` IKEv2 On-Demand VPN profile.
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
    generate_ios_ikev2_mobileconfig,
    isolated_pmd3_home_folder,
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
    """Inspect host OS and actual prerequisites for wireless (iOS 27+) & USB (iOS <=26) pairing."""
    sys_name = platform.system()
    pmd3_ver: str | None = None
    wireless_api_ok = False
    with suppress(Exception):
        pmd3_ver = importlib.metadata.version("pymobiledevice3")
        from pymobiledevice3.remote.tunnel_service import PairableHostInfo, serve_pairable_host  # noqa: F401

        wireless_api_ok = True

    usbmux_ready: bool | str = False
    usb_hint = ""
    if sys_name == "Darwin":
        usbmux_ready = Path("/var/run/usbmuxd").is_socket() if hasattr(Path, "is_socket") else Path("/var/run/usbmuxd").exists()
        usb_hint = "macOS built-in usbmuxd socket ready." if usbmux_ready else "Connect iPhone via USB (macOS usbmuxd starts on demand)."
    elif sys_name == "Linux":
        usbmux_ready = Path("/var/run/usbmuxd").exists()
        usb_hint = (
            "Linux usbmuxd socket active (no cdc_ncm needed for iOS 17.4–26 pairing)."
            if usbmux_ready
            else "Install & start `usbmuxd` (`sudo apt install usbmuxd && sudo systemctl enable --now usbmuxd`)."
        )
    elif sys_name == "Windows":
        usbmux_ready = "unknown"
        usb_hint = "Requires running Apple Mobile Device Service (classic iTunes / Apple Devices) for USB pairing."

    return {
        "os": sys_name,
        "arch": platform.machine(),
        "python": platform.python_version(),
        "pymobiledevice3_version": pmd3_ver,
        "gh_cli_installed": shutil.which("gh") is not None,
        "wireless_ios27_supported": wireless_api_ok,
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


def validate_upload_destination(
    repo: str,
    env_name: str,
    *,
    allow_public_repo: bool = False,
    allow_repo_secret: bool = False,
) -> dict[str, Any]:
    """Reuse setup_ios_physical_creds destination checks before writing any secret."""
    from scripts.setup_ios_physical_creds import inspect_github_target

    gh_info = inspect_github_target(repo, env_name)
    if not gh_info["private"] and not allow_public_repo:
        raise RuntimeError(
            f"REFUSED: Target repo '{repo}' is PUBLIC! Use a private repo "
            f"(default: '{DEFAULT_PRIVATE_REPO}') or pass `--allow-public-repo` explicitly."
        )
    if not env_name:
        if not allow_repo_secret:
            raise RuntimeError(
                "REFUSED: Empty `--env` would write a repository-wide secret. "
                "Specify `--env physical-devices` or pass `--allow-repo-secret` explicitly."
            )
    elif not gh_info["environment"]["exists"]:
        raise RuntimeError(
            f"REFUSED: GitHub Environment '{env_name}' does not exist in '{repo}'. "
            "Create the protected environment first (this wizard never mutates repo/env settings)."
        )
    return gh_info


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
    bind_ip: str = "",
    pin_callback: Any = None,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Perform iOS 27+ wireless 6-digit PIN pairing inside an isolated per-run home directory.

    NEVER touches, overwrites, or deletes the operator's personal `~/.local/share/pymobiledevice3`
    or `~/.pymobiledevice3` pairing records.
    """
    owns_dir = work_dir is None
    tmp_dir = Path(tempfile.mkdtemp(prefix="uita-ios-wireless-pair-")) if owns_dir else Path(work_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(tmp_dir, 0o700)

    ci_suffix = uuid.uuid4().hex[:6]
    display_name = (host_name or f"uita-ci-{ci_suffix}").strip()
    ci_host_id = str(uuid.uuid4()).upper()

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

    isolated_files: list[Path] = []
    try:
        # Isolate pymobiledevice3 home BEFORE calling serve_pairable_host so personal records are untouched!
        orig_mdns_init: Any = None
        bonjour_mod: Any = None
        clean_bind_ip = (bind_ip or "").strip()
        with isolated_pmd3_home_folder(tmp_dir):
            from pymobiledevice3.remote.tunnel_service import PairableHostInfo, serve_pairable_host

            if clean_bind_ip:
                import ipaddress
                ip_obj = ipaddress.ip_address(clean_bind_ip)
                if ip_obj.version != 4 or ip_obj.is_loopback:
                    raise ValueError(f"--bind-ip must be a non-loopback LAN IPv4 address (got {clean_bind_ip!r}).")
                from pymobiledevice3 import bonjour as _bj

                bonjour_mod = _bj
                orig_mdns_init = _bj.MDNSResponder.__init__

                def _pinned_mdns_init(self_m: Any, *a: Any, **kw: Any) -> None:
                    import socket as _sock
                    kw["addresses"] = [(_sock.AF_INET, str(ip_obj))]
                    return orig_mdns_init(self_m, *a, **kw)

                _bj.MDNSResponder.__init__ = _pinned_mdns_init  # type: ignore[method-assign]

            try:
                host_info = PairableHostInfo(name=display_name, model="Mac17,7", identifier=ci_host_id)
                result = await serve_pairable_host(
                    host_info,
                    port=int(port or 0),
                    pin_callback=pin_callback or _default_pin_cb,
                    timeout=float(timeout_s) if timeout_s else None,
                    waiting_callback=_waiting_cb,
                )
            finally:
                if bonjour_mod is not None and orig_mdns_init is not None:
                    bonjour_mod.MDNSResponder.__init__ = orig_mdns_init  # type: ignore[method-assign]

        peer = result.peer_device
        udid = validate_udid(str(peer.udid))
        written_record = Path(result.record_path)
        if not written_record.is_file():
            raise RuntimeError("serve_pairable_host succeeded but did not produce a pairing plist file.")
        isolated_files.append(written_record)

        raw_plist = written_record.read_bytes()
        doc = IosPairingRecordStore.validate_remote_pairing_plist(raw_plist)
        if not doc.get("host_identifier"):
            doc["host_identifier"] = ci_host_id
            raw_plist = plistlib.dumps(doc)

        isolated_plist = tmp_dir / f"ci_remote_{udid}.plist"
        isolated_files.append(isolated_plist)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(isolated_plist), flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw_plist)
            fh.flush()

        bundle_b64 = IosPairingRecordStore.export_bundle(
            udid=udid,
            remote_pairing_plist_path=isolated_plist,
        )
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
            "_bundle_b64": bundle_b64,
            "bundle_bytes": len(bundle_b64.encode("ascii")),
            "has_lockdown_record": False,
            "has_remote_pairing_record": True,
        }
    finally:
        for f in isolated_files:
            if f.is_file():
                _secure_wipe_file(f)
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
    """Return an accurate, shell-injection-safe GitHub Actions snippet for the chosen transport."""
    runner_label = "ubuntu-24.04" if connectivity == "tailscale-oidc" and native_runner_free else (
        "self-hosted" if connectivity == "direct" else ("ubuntu-24.04" if native_runner_free else "macos-15")
    )
    lines = [
        f"# Recommended GitHub Actions workflow snippet (connectivity={connectivity}, env={env_name})",
        "# For full signed IPA + XCTestRunner builds, see `.github/workflows/qualify-physical-ios.yml`.",
        "permissions:",
        "  contents: read",
    ]
    if connectivity == "tailscale-oidc":
        lines.append("  id-token: write  # Tailscale v4 OIDC — zero stored TS_OAUTH_SECRET!")
    lines.extend([
        "jobs:",
        "  ios-physical-test:",
        f"    runs-on: {runner_label}",
        f"    environment: {env_name}",
        "    steps:",
        "      - uses: actions/checkout@v4",
        "      - uses: actions/setup-python@v5",
        "        with:",
        "          python-version: '3.12'",
        "      - run: python3 -m pip install --no-cache-dir 'pymobiledevice3==11.69.1'",
    ])
    if connectivity == "tailscale-oidc":
        lines.extend([
            "      - uses: tailscale/github-action@064b10558093f38325e838ddea35486bdc6b1d5c # v4.4.0",
            "        with:",
            "          oauth-client-id: ${{ vars.TS_OAUTH_CLIENT_ID }}",
            "          audience: ${{ vars.TS_OIDC_AUDIENCE }}",
            "          tags: tag:uita-ci",
        ])
    elif connectivity == "direct":
        lines.append("      # Self-hosted LAN / pre-routed private runner — ZERO Tailscale, ZERO third-party VPN!")
    elif connectivity == "ikev2":
        lines.append("      # Pre-routed IKEv2 VPN runner/gateway — ZERO App Store app on iPhone!")
    elif connectivity == "wireguard":
        lines.append("      # Pre-routed WireGuard runner/gateway — ZERO Tailscale account!")

    backend = "native" if native_runner_free else "hybrid"
    transport = "tailscale" if connectivity == "tailscale-oidc" else connectivity
    lines.extend([
        f"      - name: Open physical iPhone UI session ({backend} backend, {transport} transport)",
        "        uses: ui-test-actions/ui-test-actions@v5",
        "        env:",
        "          UITA_IOS_PAIRING_BUNDLE: ${{ secrets.UITA_IOS_PAIRING_BUNDLE }}",
        "        with:",
        "          target: ios",
        f"          ios-backend: {backend}",
        f"          ios-device-transport: {transport}",
        "          remote-ios-host: ${{ vars.IOS_DEVICE_IP }}",
        "          ios-target-app: ${{ vars.IOS_TARGET_BUNDLE_ID }}",
        "          app-ids: ${{ vars.IOS_TARGET_BUNDLE_ID }}",
        "          ios-wan-tuning: '1'",
        "          transport: local",
        "          token-sha256: ${{ inputs.token_sha256 }}",
    ])
    if not native_runner_free:
        lines.extend([
            "          ios-runner-ipa: ${{ env.RUNNER_IPA }} # signed UitaRunnerUITests-Runner.ipa (--runner-ipa)",
            "          ios-xctest-in-tunnel: always",
            "          ios-reuse-runner: '1'",
        ])
        if use_signing_bundle:
            lines.append("          # Import UITA_IOS_SIGNING_BUNDLE before building RUNNER_IPA")
    lines.extend([
        "      # Standalone qualification CLI equivalent:",
        f"      # python3 scripts/qualify_physical_ios.py --stage {'native' if native_runner_free else 'all'} --transport {transport} --vpn-host \"$IOS_DEVICE_IP\" --target-bundle-id \"$TARGET_BUNDLE_ID\""
        + ("" if native_runner_free else " --runner-ipa \"$RUNNER_IPA\" --reuse-runner"),
    ])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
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
        "--transport",
        dest="connectivity",
        choices=("direct", "ikev2", "wireguard", "ssh-tunnel", "tailscale-oidc"),
        default="direct",
        help="Target connectivity mode for generated CI guidance (default: direct — zero Tailscale)",
    )
    parser.add_argument("--repo", default=DEFAULT_PRIVATE_REPO, help="Target GitHub repository (owner/name)")
    parser.add_argument("--env", default=DEFAULT_ENV, help="Target GitHub Environment name")
    parser.add_argument("--udid", default="", help="Optional iPhone UDID (required if >1 USB device connected)")
    parser.add_argument("--host-name", default="", help="Display name advertised on iPhone under Paired Macs (wireless mode)")
    parser.add_argument("--bind-ip", default="", help="Optional LAN IPv4 address to advertise via mDNS (avoids Docker/VPN NICs)")
    parser.add_argument("--timeout", type=float, default=300.0, help="Wireless pairing wait timeout in seconds")
    parser.add_argument("--with-signing", action="store_true", help="Also run setup_ios_signing_creds.py --upload --single-secret (macOS)")
    parser.add_argument("--native-runner-free", action="store_true", help="Print runner-free iOS 27 native workflow snippet (zero signing secrets)")
    parser.add_argument("--validate-only", action="store_true", help="Pair & validate locally without uploading secrets to GitHub")
    parser.add_argument("--allow-public-repo", action="store_true", help="Explicitly allow uploading to a public repo (NOT recommended)")
    parser.add_argument("--allow-repo-secret", action="store_true", help="Explicitly allow repository-scoped secret upload when --env is empty")

    # Optional IKEv2 .mobileconfig generator arguments
    parser.add_argument("--ikev2-server", default="", help="IKEv2 gateway hostname or IP for --mode ikev2-profile")
    parser.add_argument("--ikev2-remote-id", default="", help="IKEv2 RemoteIdentifier (defaults to --ikev2-server)")
    parser.add_argument("--ikev2-local-id", default="uita-iphone", help="IKEv2 LocalIdentifier")
    parser.add_argument("--ikev2-auth", choices=("Certificate", "EAP"), default="Certificate")
    parser.add_argument("--ikev2-cert-p12", default="", help="Path to client PKCS#12 identity for Certificate auth")
    parser.add_argument("--ikev2-use-installed-identity", action="store_true", help="Reference an already-installed client identity on iPhone")
    parser.add_argument("--ikev2-ca-der", default="", help="Optional DER-encoded Root CA certificate to trust gateway")
    parser.add_argument("--ikev2-out", default="uita-ikev2-ondemand.mobileconfig", help="Output path for generated .mobileconfig")
    args = parser.parse_args(argv)

    env_info = detect_host_environment()
    if args.mode == "preflight":
        print(json.dumps({"ok": True, "host": env_info, "supported_transports": list(SUPPORTED_IOS_TRANSPORTS)}, indent=2))
        return 0

    if args.mode == "ikev2-profile":
        if not args.ikev2_server:
            print("ERROR: --ikev2-server is required for --mode ikev2-profile.", file=sys.stderr)
            return 2
        p12_bytes = Path(args.ikev2_cert_p12).expanduser().read_bytes() if args.ikev2_cert_p12 else None
        ca_bytes = Path(args.ikev2_ca_der).expanduser().read_bytes() if args.ikev2_ca_der else None
        profile_xml = generate_ios_ikev2_mobileconfig(
            remote_address=args.ikev2_server,
            remote_identifier=args.ikev2_remote_id or args.ikev2_server,
            local_identifier=args.ikev2_local_id,
            auth_method=args.ikev2_auth,
            client_cert_p12_bytes=p12_bytes,
            use_installed_identity=args.ikev2_use_installed_identity,
            ca_cert_der_bytes=ca_bytes,
            embed_password=False,
        )
        out_path = Path(args.ikev2_out).resolve()
        with suppress(FileNotFoundError):
            out_path.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(out_path), flags, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(profile_xml)
        print(json.dumps({
            "ok": True,
            "mode": "ikev2-profile",
            "output_path": str(out_path),
            "bytes": len(profile_xml),
            "on_demand_scope": "WiFi + Cellular (all networks; edit OnDemandRules to restrict if desired)",
            "install_instructions": (
                "Transfer this .mobileconfig to your iPhone and install in "
                "Settings -> General -> VPN & Device Management. Zero App Store apps required. "
                "Ensure the gateway certificate matches RemoteIdentifier and is trusted by the device."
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

    if not args.validate_only:
        validate_upload_destination(
            args.repo,
            args.env,
            allow_public_repo=args.allow_public_repo,
            allow_repo_secret=args.allow_repo_secret,
        )

    chosen_mode = args.mode
    if chosen_mode == "auto":
        chosen_mode = "wireless" if env_info["wireless_ios27_supported"] else "usb"

    if chosen_mode == "wireless":
        try:
            res = asyncio.run(
                pair_ios27_wireless_six_digit(
                    host_name=args.host_name or None,
                    timeout_s=args.timeout,
                    bind_ip=args.bind_ip or "",
                )
            )
        except asyncio.TimeoutError:
            print(
                f"\nERROR: Timed out after {int(args.timeout)}s waiting for iPhone wireless pairing.\n"
                "Troubleshooting checklist:\n"
                "  1. Ensure the iPhone and this computer are on the same non-isolated Wi-Fi LAN.\n"
                "  2. On iPhone: Settings -> Developer -> Paired Macs -> Other Devices -> tap this host.\n"
                "  3. If Docker/VPN/Hyper-V adapters are active, re-run with --bind-ip <your-wifi-lan-ipv4>.\n"
                "  4. Verify UDP 5353 (mDNS) and inbound Python TCP are allowed by your host firewall.\n"
                "  5. On macOS 15+, grant Terminal/Python Local Network access under System Settings -> Privacy & Security -> Local Network.",
                file=sys.stderr,
            )
            return 3
        bundle_b64 = res.pop("_bundle_b64")
        udid_suffix = res["udid_suffix"]
    else:
        from scripts.setup_ios_physical_creds import generate_and_validate_dedicated_ci_credentials, select_usb_device

        async def _usb_flow() -> tuple[dict[str, Any], str]:
            udid = await select_usb_device(args.udid or None)
            with tempfile.TemporaryDirectory(prefix="uita-ios-usb-pair-") as td:
                wd = Path(td)
                with suppress(OSError):
                    os.chmod(wd, 0o700)
                info = await generate_and_validate_dedicated_ci_credentials(udid, wd)
                return info, info.pop("_bundle_b64")

        res, bundle_b64 = asyncio.run(_usb_flow())
        udid_suffix = res["udid_suffix"]

    uploaded_secrets: list[str] = []
    if not args.validate_only:
        confirm_token = f"UPLOAD {udid_suffix}"
        print(
            f"\nReady to upload `UITA_IOS_PAIRING_BUNDLE` to `{args.repo}` (env: `{args.env or '<repo-wide>'}`).\n"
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

        if args.with_signing:
            if not env_info["codesign_available"]:
                raise RuntimeError("--with-signing requires macOS with Keychain & codesign.")
            from scripts import setup_ios_signing_creds

            sign_argv = [
                "--upload",
                "--single-secret",
                "--udid",
                res["udid"],
                "--repo",
                args.repo,
                "--env",
                args.env,
            ]
            if args.allow_public_repo:
                sign_argv.append("--allow-public-repo")
            actual_sign_secrets: list[str] = []
            rc_sign = setup_ios_signing_creds.main(sign_argv, uploaded_out=actual_sign_secrets)
            if rc_sign != 0:
                raise RuntimeError(f"Signing credential upload failed (exit code {rc_sign}).")
            uploaded_secrets.extend(actual_sign_secrets or ["UITA_IOS_SIGNING_BUNDLE"])

    snippet = render_workflow_snippet(
        connectivity=args.connectivity,
        repo=args.repo,
        env_name=args.env,
        use_signing_bundle=args.with_signing,
        native_runner_free=args.native_runner_free,
    )
    safe_pairing = {k: v for k, v in res.items() if not k.startswith("_") and k != "udid"}
    print(json.dumps({
        "ok": True,
        "host": env_info,
        "pairing": safe_pairing,
        "uploaded_secrets": uploaded_secrets,
        "github_secret_limit_bytes": GITHUB_SECRET_MAX_BYTES,
    }, indent=2))
    print("\n" + snippet + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
