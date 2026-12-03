#!/usr/bin/env python3
"""Prepare, cryptographically validate, and upload Apple Development signing credentials
for direct PC-free physical iPhone CI qualification (Stages A, B, and C).

Supports BOTH:
  - Free Apple Accounts (Personal Team — $0/yr, 7-day profiles, 2 apps installed = fits 3-app limit)
  - Paid Apple Developer Accounts ($99/yr, 1-year profiles, explicit or wildcard App IDs)

Security properties:
  1. Read-only `--preflight` mode makes zero changes and prints no secrets.
  2. Strict validation BEFORE any upload:
       - Non-expired development `.mobileprovision` profiles with `get-task-allow == true`
       - Selected iPhone UDID explicitly present in `ProvisionedDevices` of BOTH profiles
       - Exported `Apple Development` certificate SHA-1 present in `DeveloperCertificates` of BOTH profiles
       - Refuses PUBLIC GitHub repos unless `--allow-public-repo` is explicitly passed
  3. Exports ONLY the chosen signing identity into an ephemeral 0700/0600 `.p12` protected by a
     fresh 256-bit random password, streams the 4 secrets straight to `gh secret set` via stdin,
     and securely zero-wipes temporary files immediately after.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ios_remote import validate_udid
from remote_device import _secure_wipe_file

DEFAULT_PRIVATE_REPO = "ui-test-actions/ui-test-actions-physical-qualification"
DEFAULT_ENV = "physical-devices"

PROFILE_DIRS = (
    Path.home() / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles",  # Xcode 16+
    Path.home() / "Library" / "MobileDevice" / "Provisioning Profiles",  # Xcode <=15
)


def _mask_udid(udid: str) -> str:
    if len(udid) <= 8:
        return "***"
    return f"{udid[:4]}...{udid[-6:]}"


def _extract_bundle_id(app_id: str, team_id: str) -> tuple[str, bool]:
    prefix = f"{team_id}." if team_id else ""
    stripped = app_id[len(prefix):] if prefix and app_id.startswith(prefix) else app_id.split(".", 1)[-1]
    return stripped, ("*" in stripped)


def parse_mobileprovision_bytes(raw: bytes, *, source_path: Path | None = None) -> dict[str, Any]:
    """Parse raw `.mobileprovision` CMS bytes (or already-decoded XML plist bytes) into metadata."""
    plist_bytes: bytes | None = None
    stripped = raw.lstrip()
    if stripped.startswith(b"<?xml") or stripped.startswith(b"bplist"):
        plist_bytes = raw
    else:
        # Apple `.mobileprovision` files embed cleartext XML plist bytes directly inside the CMS
        # SignedData envelope; extract cleanly without spawning a blocking macOS `security` process.
        start = raw.find(b"<?xml")
        end = raw.find(b"</plist>")
        if start >= 0 and end > start:
            plist_bytes = raw[start : end + len(b"</plist>")]
        elif shutil.which("security"):
            tmp_cms: Path | None = None
            try:
                with tempfile.NamedTemporaryFile("wb", suffix=".mobileprovision", delete=False) as tf:
                    tf.write(raw)
                    tmp_cms = Path(tf.name)
                proc = subprocess.run(
                    ["security", "cms", "-D", "-i", str(tmp_cms)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    plist_bytes = proc.stdout
            except subprocess.TimeoutExpired:
                plist_bytes = None
            finally:
                if tmp_cms is not None and tmp_cms.exists():
                    with suppress(OSError):
                        tmp_cms.unlink()
    if not plist_bytes:
        raise ValueError(f"Could not decode provisioning profile CMS payload{f' ({source_path})' if source_path else ''}.")

    doc = plistlib.loads(plist_bytes)
    if not isinstance(doc, dict):
        raise ValueError("Provisioning profile plist root must be a dictionary.")

    ent = doc.get("Entitlements") or {}
    team_ids = doc.get("TeamIdentifier") or []
    team_id = str(team_ids[0]) if team_ids else str(ent.get("com.apple.developer.team-identifier") or "")
    app_id = str(ent.get("application-identifier") or "")
    bundle_id, is_wildcard = _extract_bundle_id(app_id, team_id)

    created = doc.get("CreationDate")
    expires = doc.get("ExpirationDate")
    now = datetime.now(timezone.utc)

    def _to_utc(dt: Any) -> datetime | None:
        if not isinstance(dt, datetime):
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    created_utc = _to_utc(created)
    expires_utc = _to_utc(expires)
    days_total = (expires_utc - created_utc).days if (created_utc and expires_utc) else None
    days_remaining = round((expires_utc - now).total_seconds() / 86400.0, 2) if expires_utc else None
    is_expired = (expires_utc is not None) and (expires_utc <= now)

    # Free Personal Team profiles expire in 7 days; Paid Developer Program profiles last ~365 days.
    if days_total is not None and days_total <= 14:
        account_tier = "free_personal_team"
    elif days_total is not None:
        account_tier = "paid_developer_account"
    else:
        account_tier = "unknown"

    dev_cert_sha1s: list[str] = []
    for cert_der in doc.get("DeveloperCertificates") or []:
        if isinstance(cert_der, (bytes, bytearray)) and cert_der:
            dev_cert_sha1s.append(hashlib.sha1(bytes(cert_der)).hexdigest().upper())

    devices = [str(d).strip() for d in (doc.get("ProvisionedDevices") or []) if str(d).strip()]
    return {
        "path": str(source_path) if source_path else None,
        "uuid": str(doc.get("UUID") or ""),
        "name": str(doc.get("Name") or ""),
        "team_id": team_id,
        "team_name": str(doc.get("TeamName") or ""),
        "application_identifier": app_id,
        "bundle_id": bundle_id,
        "is_wildcard": is_wildcard,
        "get_task_allow": bool(ent.get("get-task-allow")),
        "account_tier": account_tier,
        "creation_date": created_utc.isoformat() if created_utc else None,
        "expiration_date": expires_utc.isoformat() if expires_utc else None,
        "days_total": days_total,
        "days_remaining": days_remaining,
        "is_expired": is_expired,
        "provisioned_device_count": len(devices),
        "provisioned_devices": devices,
        "developer_cert_sha1s": dev_cert_sha1s,
    }


def validate_signing_pair(
    fixture_meta: dict[str, Any],
    runner_meta: dict[str, Any],
    *,
    udid: str,
    cert_sha1: str | None = None,
) -> dict[str, Any]:
    """Validate that fixture + runner profiles are non-expired, debuggable, include UDID, and match the cert."""
    clean_udid = validate_udid(udid)
    errors: list[str] = []

    for label, meta in (("fixture", fixture_meta), ("runner", runner_meta)):
        if meta.get("is_expired"):
            errors.append(f"{label} profile ({meta.get('bundle_id')}) is expired ({meta.get('expiration_date')}).")
        if not meta.get("get_task_allow"):
            errors.append(
                f"{label} profile ({meta.get('bundle_id')}) does not have get-task-allow=true "
                "(must be an Apple Development profile, not App Store/Ad Hoc)."
            )
        devices = set(meta.get("provisioned_devices") or [])
        if clean_udid not in devices:
            errors.append(
                f"{label} profile ({meta.get('bundle_id')}) does not include target iPhone UDID {_mask_udid(clean_udid)} "
                f"in ProvisionedDevices ({len(devices)} devices listed)."
            )
        if cert_sha1:
            want = cert_sha1.strip().upper()
            if want not in set(meta.get("developer_cert_sha1s") or []):
                errors.append(
                    f"{label} profile ({meta.get('bundle_id')}) does not contain selected signing certificate {want[:8]}..."
                )

    if fixture_meta.get("team_id") != runner_meta.get("team_id"):
        errors.append(
            f"Fixture TeamID ({fixture_meta.get('team_id')}) does not match Runner TeamID ({runner_meta.get('team_id')})."
        )

    if (
        not fixture_meta.get("is_wildcard")
        and not runner_meta.get("is_wildcard")
        and fixture_meta.get("bundle_id") == runner_meta.get("bundle_id")
    ):
        errors.append(
            f"Fixture and Runner profiles share identical explicit bundle ID {fixture_meta.get('bundle_id')!r}; "
            "they must be distinct apps (e.g. <prefix>.fixture and <prefix>.runner.xctrunner)."
        )

    if not runner_meta.get("is_wildcard") and not str(runner_meta.get("bundle_id") or "").endswith(".xctrunner"):
        errors.append(
            f"Runner profile bundle ID {runner_meta.get('bundle_id')!r} should end with '.xctrunner' "
            "for XCTestRunner on physical iOS devices (or be a Paid wildcard profile)."
        )

    if errors:
        raise ValueError("Signing validation failed:\n  - " + "\n  - ".join(errors))

    return {
        "ok": True,
        "team_id": fixture_meta["team_id"],
        "account_tier": fixture_meta["account_tier"],
        "fixture_bundle_id": fixture_meta["bundle_id"],
        "runner_bundle_id": runner_meta["bundle_id"],
        "min_days_remaining": min(
            d for d in (fixture_meta.get("days_remaining"), runner_meta.get("days_remaining")) if d is not None
        ),
        "udid_in_both_profiles": True,
        "cert_in_both_profiles": bool(cert_sha1),
    }


def materialize_entitlements_for_bundle(profile_plist_bytes: bytes, bundle_id: str) -> bytes:
    """Extract `<Entitlements>` from a decoded provisioning profile plist and expand wildcard
    `application-identifier` / `keychain-access-groups` (`<TeamID>.*`) into concrete `<TeamID>.<bundle_id>`.

    iOS AMFI rejects a literal `*` inside a signed binary's `application-identifier` entitlement,
    so Paid Developer wildcard profiles MUST be materialized to concrete bundle IDs before `codesign`.
    """
    doc = plistlib.loads(profile_plist_bytes)
    ent = dict(doc.get("Entitlements") or {})
    team_ids = doc.get("TeamIdentifier") or []
    team_id = str(team_ids[0]) if team_ids else str(ent.get("com.apple.developer.team-identifier") or "")
    if not team_id:
        raise ValueError("Provisioning profile is missing TeamIdentifier.")
    clean_bid = bundle_id.strip()
    if not clean_bid or "*" in clean_bid:
        raise ValueError(f"Concrete bundle_id required for signing entitlements, got {bundle_id!r}.")

    app_id = str(ent.get("application-identifier") or "")
    if "*" in app_id:
        prefix = app_id.split("*", 1)[0]
        concrete_app_id = f"{team_id}.{clean_bid}"
        if not concrete_app_id.startswith(prefix):
            raise ValueError(
                f"Bundle ID {clean_bid!r} ({concrete_app_id!r}) does not match provisioning profile pattern {app_id!r}."
            )
        ent["application-identifier"] = concrete_app_id
    elif app_id and app_id != f"{team_id}.{clean_bid}":
        raise ValueError(
            f"Bundle ID {clean_bid!r} does not match explicit provisioning profile application-identifier {app_id!r}."
        )

    kag = ent.get("keychain-access-groups")
    if isinstance(kag, list):
        ent["keychain-access-groups"] = [
            f"{team_id}.{clean_bid}" if isinstance(g, str) and "*" in g else g
            for g in kag
        ]

    return plistlib.dumps(ent, fmt=plistlib.FMT_XML)


def _extract_cert_ou_from_pem(cert_pem: bytes) -> str:
    """Extract the true 10-char Apple Team ID from an X.509 certificate's Subject OU field.

    Never relies on the parenthesized Member/Person ID at the end of the Subject CN.
    """
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID

        cert = x509.load_pem_x509_certificate(cert_pem)
        ous = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
        if ous:
            return str(ous[0].value).strip()
    except Exception:
        pass

    if shutil.which("openssl"):
        proc = subprocess.run(
            ["openssl", "x509", "-noout", "-subject", "-nameopt", "RFC2253"],
            input=cert_pem,
            capture_output=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            subj = proc.stdout.decode("utf-8", errors="replace")
            m = re.search(r"(?:^|[,/\s])OU=([A-Za-z0-9]+)(?:[,/\s]|$)", subj)
            if m:
                return m.group(1).strip()
    return ""


def _keychain_cert_ous_by_sha1() -> dict[str, str]:
    """Map uppercase 40-char SHA-1 fingerprints of macOS Keychain certs to their X.509 Subject OU."""
    if not shutil.which("security"):
        return {}
    proc = subprocess.run(
        ["security", "find-certificate", "-a", "-Z", "-p"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        return {}
    mapping: dict[str, str] = {}
    for blk in proc.stdout.split("SHA-1 hash: ")[1:]:
        lines = blk.splitlines()
        if not lines:
            continue
        sha1 = lines[0].strip().upper()
        if not re.fullmatch(r"[0-9A-F]{40}", sha1) or sha1 in mapping:
            continue
        pem_start = blk.find("-----BEGIN CERTIFICATE-----")
        pem_end = blk.find("-----END CERTIFICATE-----")
        if pem_start >= 0 and pem_end > pem_start:
            pem = (blk[pem_start : pem_end + len("-----END CERTIFICATE-----")] + "\n").encode("ascii", errors="ignore")
            ou = _extract_cert_ou_from_pem(pem)
            if ou:
                mapping[sha1] = ou
    return mapping


def list_local_codesigning_identities() -> list[dict[str, str]]:
    """List valid local macOS Keychain Apple Development identities (SHA-1, CN, and true X.509 Subject OU Team ID)."""
    if not shutil.which("security"):
        return []
    proc = subprocess.run(
        ["security", "find-identity", "-v", "-p", "codesigning"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    ou_by_sha1 = _keychain_cert_ous_by_sha1()
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in (proc.stdout or "").splitlines():
        m = re.match(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"', line)
        if not m:
            continue
        sha1, name = m.group(1).upper(), m.group(2)
        if sha1 in seen:
            continue
        if any(tok in name for tok in ("Apple Development", "iPhone Developer")):
            seen.add(sha1)
            cn_m = re.search(r"\(([A-Z0-9]{10})\)\s*$", name)
            out.append({
                "sha1": sha1,
                "sha1_prefix": sha1[:8],
                "name": name,
                "team_id": ou_by_sha1.get(sha1, ""),
                "cn_member_id": cn_m.group(1) if cn_m else "",
            })
    return out


def resolve_signing_identity(
    identities: list[dict[str, str]],
    *,
    cert_sha1: str = "",
    team_id: str = "",
) -> dict[str, str]:
    """Resolve a single signing identity by full SHA-1 or unambiguous SHA-1 prefix and/or X.509 OU Team ID."""
    want_sha1 = cert_sha1.strip().upper()
    want_team = team_id.strip().upper()

    matches = list(identities)
    if want_sha1:
        matches = [i for i in matches if i["sha1"].upper().startswith(want_sha1)]
        if not matches:
            raise RuntimeError(f"No valid local Apple Development certificate matches SHA-1/prefix {want_sha1!r}.")
        if len(matches) > 1:
            raise RuntimeError(f"Ambiguous certificate prefix {want_sha1!r} matched {len(matches)} identities; pass full SHA-1.")
        if want_team and matches[0].get("team_id") and matches[0]["team_id"].upper() != want_team:
            raise RuntimeError(
                f"Certificate {matches[0]['sha1'][:8]} has X.509 OU Team ID {matches[0]['team_id']!r}, "
                f"which does not match requested --team-id {want_team!r}."
            )
        return matches[0]

    if want_team:
        matches = [i for i in matches if (i.get("team_id") or "").upper() == want_team]
        if not matches:
            raise RuntimeError(
                f"No valid local Apple Development certificate found with X.509 Subject OU Team ID {want_team!r}."
            )
    if not matches:
        raise RuntimeError("No valid local Apple Development signing identity found in macOS Keychain.")
    return matches[0]


def scan_local_profiles(udid: str = "") -> list[dict[str, Any]]:
    """Scan both Xcode 16+ and legacy Provisioning Profiles directories."""
    results: list[dict[str, Any]] = []
    seen_uuids: set[str] = set()
    clean_udid = validate_udid(udid) if udid else ""
    for pdir in PROFILE_DIRS:
        if not pdir.is_dir():
            continue
        for pfile in sorted(pdir.glob("*.mobileprovision"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                meta = parse_mobileprovision_bytes(pfile.read_bytes(), source_path=pfile)
            except Exception:
                continue
            if meta["uuid"] and meta["uuid"] in seen_uuids:
                continue
            if meta["uuid"]:
                seen_uuids.add(meta["uuid"])
            if clean_udid and clean_udid not in set(meta.get("provisioned_devices") or []):
                continue
            results.append(meta)
    return results


def _public_profile_summary(meta: dict[str, Any], identity_sha1s: set[str]) -> dict[str, Any]:
    cert_matches = sorted(identity_sha1s & set(meta.get("developer_cert_sha1s") or []))
    return {
        "path": meta["path"],
        "uuid": meta["uuid"],
        "name": meta["name"],
        "team_id": meta["team_id"],
        "bundle_id": meta["bundle_id"],
        "is_wildcard": meta["is_wildcard"],
        "get_task_allow": meta["get_task_allow"],
        "account_tier": meta["account_tier"],
        "days_remaining": meta["days_remaining"],
        "is_expired": meta["is_expired"],
        "provisioned_device_count": meta["provisioned_device_count"],
        "matches_local_keychain_cert": bool(cert_matches),
        "matching_cert_sha1_prefixes": [s[:8] for s in cert_matches],
    }


def inspect_github_target(repo: str, env_name: str) -> dict[str, Any]:
    repo_raw = subprocess.check_output(["gh", "api", f"repos/{repo}"], text=True)
    repo_doc = json.loads(repo_raw)
    env_exists = False
    if env_name:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/environments/{env_name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        env_exists = proc.returncode == 0
    return {
        "repo": repo,
        "private": bool(repo_doc.get("private")),
        "environment": {"name": env_name, "exists": env_exists},
    }


def bootstrap_profiles_with_xcode(udid: str, team_id: str, bundle_prefix: str) -> dict[str, Any]:
    """Use Xcode Automatic Signing on a temporary copy of ios_xctest to generate BOTH
    `.mobileprovision` profiles (<prefix>.fixture and <prefix>.runner.xctrunner) for Free OR Paid teams."""
    if sys.platform != "darwin" or not shutil.which("xcodebuild"):
        raise RuntimeError("--bootstrap-profiles requires macOS with Xcode installed.")
    clean_udid = validate_udid(udid)
    clean_prefix = bundle_prefix.strip().rstrip(".")
    fixture_bid = f"{clean_prefix}.fixture"
    runner_base_bid = f"{clean_prefix}.runner"

    work_dir = Path(tempfile.mkdtemp(prefix="uita-bootstrap-profiles-"))
    try:
        work_proj = work_dir / "ios_xctest"
        shutil.copytree(ROOT / "ios_xctest", work_proj)
        pbx_path = work_proj / "UitaXCTestRunner.xcodeproj" / "project.pbxproj"
        pbx = pbx_path.read_text(encoding="utf-8")
        pbx = pbx.replace("dev.uitest.UitaRunnerHost", fixture_bid)
        pbx = pbx.replace("dev.uitest.UitaRunnerUITests", runner_base_bid)
        pbx_path.write_text(pbx, encoding="utf-8")

        cmd = [
            "xcodebuild",
            "build-for-testing",
            "-project",
            str(work_proj / "UitaXCTestRunner.xcodeproj"),
            "-scheme",
            "UitaRunnerUITests",
            "-configuration",
            "Release",
            "-destination",
            f"id={clean_udid}",
            "-derivedDataPath",
            str(work_dir / "derived"),
            f"DEVELOPMENT_TEAM={team_id}",
            "CODE_SIGN_STYLE=Automatic",
            "-allowProvisioningUpdates",
        ]
        print(f"Running Xcode Automatic Signing to provision {fixture_bid} and {runner_base_bid}.xctrunner ...", flush=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-1200:]
            raise RuntimeError(f"xcodebuild provisioning bootstrap failed (rc={proc.returncode}):\n{tail}")

        # Locate the freshly generated profiles directly inside the built .app bundles!
        products = work_dir / "derived" / "Build" / "Products" / "Release-iphoneos"
        host_mp = products / "UitaRunnerHost.app" / "embedded.mobileprovision"
        runner_mp = products / "UitaRunnerUITests-Runner.app" / "embedded.mobileprovision"
        if not host_mp.is_file() or not runner_mp.is_file():
            raise RuntimeError("Xcode succeeded but embedded.mobileprovision was not found in built products.")

        # Copy both into Xcode's Provisioning Profiles folder under their UUIDs so `--upload` picks them up cleanly
        dest_dir = PROFILE_DIRS[0]
        dest_dir.mkdir(parents=True, exist_ok=True)
        saved: dict[str, Any] = {}
        for key, mp in (("fixture", host_mp), ("runner", runner_mp)):
            meta = parse_mobileprovision_bytes(mp.read_bytes(), source_path=mp)
            target_path = dest_dir / f"{meta['uuid']}.mobileprovision"
            shutil.copy2(mp, target_path)
            saved[key] = {
                "path": str(target_path),
                "bundle_id": meta["bundle_id"],
                "account_tier": meta["account_tier"],
                "days_remaining": meta["days_remaining"],
                "team_id": meta["team_id"],
            }
        return {"ok": True, "bootstrapped_profiles": saved}
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def export_identity_to_p12(cert_sha1: str, out_p12: Path, password: str) -> None:
    """Export ONLY the single selected Apple Development certificate + matching private key
    from macOS login Keychain into `out_p12` (never leaks unrelated keychain identities)."""
    if sys.platform != "darwin" or not shutil.which("security"):
        raise RuntimeError("Keychain `.p12` export requires macOS `security`.")
    want_sha1 = cert_sha1.strip().upper()
    tmp_all = out_p12.with_suffix(".all.p12")
    tmp_pem = out_p12.with_suffix(".all.pem")
    try:
        subprocess.run(
            [
                "security",
                "export",
                "-t",
                "identities",
                "-f",
                "pkcs12",
                "-P",
                password,
                "-o",
                str(tmp_all),
            ],
            check=True,
        )
        os.chmod(tmp_all, 0o600)

        dump_proc = subprocess.run(
            [
                "openssl",
                "pkcs12",
                "-in",
                str(tmp_all),
                "-nodes",
                "-passin",
                f"pass:{password}",
                "-out",
                str(tmp_pem),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if dump_proc.returncode != 0:
            # Retry with -legacy for macOS Security.framework PBES1/RC2 PKCS#12 bags
            subprocess.run(
                [
                    "openssl",
                    "pkcs12",
                    "-legacy",
                    "-in",
                    str(tmp_all),
                    "-nodes",
                    "-passin",
                    f"pass:{password}",
                    "-out",
                    str(tmp_pem),
                ],
                check=True,
            )
        os.chmod(tmp_pem, 0o600)
        pem_text = tmp_pem.read_text(encoding="utf-8", errors="replace")

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.serialization import pkcs12

        cert_pems = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem_text, re.DOTALL)
        key_pems = re.findall(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            pem_text,
            re.DOTALL,
        )

        matched_cert = None
        for cp in cert_pems:
            c = x509.load_pem_x509_certificate(cp.encode("ascii"))
            if c.fingerprint(hashes.SHA1()).hex().upper() == want_sha1:
                matched_cert = c
                break
        if matched_cert is None:
            raise RuntimeError(f"Exported PKCS#12 did not contain target certificate {want_sha1[:8]}...")

        pub_bytes = matched_cert.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        matched_key = None
        for kp in key_pems:
            k = serialization.load_pem_private_key(kp.encode("ascii"), password=None)
            k_pub = k.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            if k_pub == pub_bytes:
                matched_key = k
                break
        if matched_key is None:
            raise RuntimeError(f"Could not find private key matching certificate {want_sha1[:8]}...")

        single_p12 = pkcs12.serialize_key_and_certificates(
            name=b"uita-apple-development",
            key=matched_key,
            cert=matched_cert,
            cas=None,
            encryption_algorithm=serialization.BestAvailableEncryption(password.encode("utf-8")),
        )
        out_p12.write_bytes(single_p12)
        os.chmod(out_p12, 0o600)
    finally:
        for tf in (tmp_all, tmp_pem):
            if tf.exists():
                _secure_wipe_file(tf)


def _upload_secret(repo: str, env_name: str, secret_name: str, value: str) -> None:
    cmd = ["gh", "secret", "set", secret_name, "--repo", repo]
    if env_name:
        cmd.extend(["--env", env_name])
    subprocess.run(cmd, input=value, text=True, check=True, stdout=subprocess.DEVNULL)


def main(argv: list[str] | None = None, *, uploaded_out: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare, validate, and upload Apple Development signing secrets (Free Personal Team OR Paid Developer)."
    )
    parser.add_argument("--preflight", action="store_true", help="Read-only scan of Keychain identities & matching profiles")
    parser.add_argument("--bootstrap-profiles", action="store_true", help="Generate Free/Paid profiles via Xcode Automatic Signing")
    parser.add_argument("--upload", action="store_true", help="Validate & upload the 4 Apple signing secrets to private repo env")
    parser.add_argument("--udid", default="", help="Target physical iPhone UDID")
    parser.add_argument("--team-id", default="", help="Apple Team ID (10-char ID from Xcode / Keychain)")
    parser.add_argument("--bundle-prefix", default="dev.uitest.personal", help="Unique reverse-DNS bundle prefix for --bootstrap-profiles")
    parser.add_argument("--fixture-profile", default="", help="Path to LiveUIFixture .mobileprovision (auto-detected if omitted)")
    parser.add_argument("--runner-profile", default="", help="Path to UitaRunnerUITests.xctrunner .mobileprovision (auto-detected if omitted)")
    parser.add_argument("--wildcard-only", action="store_true", help="Select only a wildcard (*) provisioning profile for both fixture and XCTestRunner")
    parser.add_argument("--cert-sha1", default="", help="Optional 40-char SHA-1 or unambiguous prefix (e.g. BA9492A0) of Apple Development cert")
    parser.add_argument("--p12", default="", help="Optional existing .p12 path (skips Keychain export)")
    parser.add_argument("--p12-password-env", default="", help="Env var holding password for --p12 (never pass passwords on CLI)")
    parser.add_argument("--repo", default=DEFAULT_PRIVATE_REPO, help=f"Target GitHub repo (default: {DEFAULT_PRIVATE_REPO})")
    parser.add_argument("--env", default=DEFAULT_ENV, help=f"Target GitHub Environment (default: {DEFAULT_ENV})")
    parser.add_argument("--allow-public-repo", action="store_true", help="Explicitly allow uploading to a public repo (NOT recommended)")
    parser.add_argument("--single-secret", action="store_true", help="Upload ONE consolidated UITA_IOS_SIGNING_BUNDLE secret (auto-checks GitHub 48 KB limit)")
    args = parser.parse_args(argv)

    if not (args.preflight or args.bootstrap_profiles or args.upload):
        args.preflight = True

    try:
        if args.bootstrap_profiles:
            if not args.udid or not args.team_id:
                raise ValueError("--bootstrap-profiles requires --udid and --team-id.")
            res = bootstrap_profiles_with_xcode(args.udid, args.team_id, args.bundle_prefix)
            print(json.dumps(res, indent=2))
            if not args.upload:
                return 0

        if args.preflight and not args.upload:
            identities = list_local_codesigning_identities()
            id_sha1s = {i["sha1"] for i in identities}
            profiles = scan_local_profiles(args.udid)
            valid_profiles = [
                _public_profile_summary(p, id_sha1s)
                for p in profiles
                if not p["is_expired"] and p["get_task_allow"]
            ]
            gh_info = inspect_github_target(args.repo, args.env) if shutil.which("gh") else None
            print(
                json.dumps(
                    {
                        "mode": "preflight",
                        "ok": True,
                        "udid_masked": _mask_udid(args.udid) if args.udid else None,
                        "codesigning_identities": identities,
                        "valid_development_profiles": valid_profiles,
                        "github_target": gh_info,
                    },
                    indent=2,
                )
            )
            return 0

        # --upload mode
        if not args.udid:
            raise ValueError("--upload requires --udid <YOUR_IPHONE_UDID>.")
        gh_info = inspect_github_target(args.repo, args.env)
        if args.env and not gh_info["environment"]["exists"]:
            raise RuntimeError(f"GitHub Environment {args.env!r} does not exist in {args.repo!r}.")
        if not gh_info["private"] and not args.allow_public_repo:
            raise RuntimeError(
                f"REFUSED: Target repo {args.repo!r} is PUBLIC! Use private repo {DEFAULT_PRIVATE_REPO!r}."
            )

        identities = list_local_codesigning_identities()
        chosen_identity: dict[str, str] | None = None
        if args.cert_sha1 or args.team_id:
            chosen_identity = resolve_signing_identity(
                identities,
                cert_sha1=args.cert_sha1,
                team_id=args.team_id,
            )
            chosen_sha1 = chosen_identity["sha1"]
            effective_team_id = args.team_id.strip().upper() or (chosen_identity.get("team_id") or "").upper()
        else:
            chosen_sha1 = ""
            effective_team_id = ""

        profiles = scan_local_profiles(args.udid)

        def _profile_matches_filters(p: dict[str, Any], *, team_filter: str) -> bool:
            if p["is_expired"] or not p["get_task_allow"]:
                return False
            if team_filter and (p.get("team_id") or "").upper() != team_filter:
                return False
            if chosen_sha1 and chosen_sha1 not in set(p.get("developer_cert_sha1s") or []):
                return False
            if args.wildcard_only and not p.get("is_wildcard"):
                return False
            return True

        if args.fixture_profile:
            fix_path = Path(args.fixture_profile).expanduser().resolve()
            fix_meta = parse_mobileprovision_bytes(fix_path.read_bytes(), source_path=fix_path)
        else:
            candidates = [
                p for p in profiles
                if _profile_matches_filters(p, team_filter=effective_team_id)
                and not str(p["bundle_id"]).endswith(".xctrunner")
            ]
            # Prefer wildcard Paid profile with longest remaining validity when available
            candidates.sort(
                key=lambda p: (not bool(p.get("is_wildcard")), -(p.get("days_remaining") or 0.0))
            )
            if not candidates:
                raise RuntimeError(
                    "No matching non-expired fixture .mobileprovision found for the selected team/certificate. "
                    "Pass --fixture-profile explicitly or run --bootstrap-profiles."
                )
            fix_meta = candidates[0]
            fix_path = Path(fix_meta["path"])

        if args.runner_profile:
            run_path = Path(args.runner_profile).expanduser().resolve()
            run_meta = parse_mobileprovision_bytes(run_path.read_bytes(), source_path=run_path)
        elif fix_meta.get("is_wildcard"):
            # A Paid wildcard profile cleanly signs BOTH LiveUIFixture and UitaRunnerUITests-Runner
            run_meta = fix_meta
            run_path = fix_path
        else:
            candidates = [
                p for p in profiles
                if _profile_matches_filters(p, team_filter=(fix_meta.get("team_id") or "").upper())
                and (str(p["bundle_id"]).endswith(".xctrunner") or p["is_wildcard"])
            ]
            candidates.sort(
                key=lambda p: (not str(p["bundle_id"]).endswith(".xctrunner"), -(p.get("days_remaining") or 0.0))
            )
            if not candidates:
                raise RuntimeError(
                    "No matching non-expired .xctrunner or wildcard .mobileprovision found. "
                    "Pass --runner-profile explicitly or run --bootstrap-profiles."
                )
            run_meta = candidates[0]
            run_path = Path(run_meta["path"])

        # If no cert was explicitly requested up front, resolve the local Keychain cert matching BOTH profiles
        if not chosen_sha1:
            common_certs = set(fix_meta["developer_cert_sha1s"]) & set(run_meta["developer_cert_sha1s"])
            matching_ids = [i for i in identities if i["sha1"] in common_certs]
            if not matching_ids:
                raise RuntimeError(
                    "No local macOS Keychain Apple Development certificate matches BOTH provisioning profiles."
                )
            chosen_identity = matching_ids[0]
            chosen_sha1 = chosen_identity["sha1"]

        validation = validate_signing_pair(fix_meta, run_meta, udid=args.udid, cert_sha1=chosen_sha1)
        validation["wildcard_profile_shared"] = (fix_path == run_path and bool(fix_meta.get("is_wildcard")))

        work_dir = Path(tempfile.mkdtemp(prefix="uita-p12-export-"))
        os.chmod(work_dir, 0o700)
        try:
            if args.p12:
                p12_path = Path(args.p12).expanduser().resolve()
                p12_bytes = p12_path.read_bytes()
                p12_pass = os.environ.get(args.p12_password_env, "") if args.p12_password_env else ""
                if not p12_pass:
                    raise RuntimeError("When using --p12, supply password via --p12-password-env <ENV_VAR>.")
            else:
                p12_path = work_dir / "apple-dev.p12"
                p12_pass = secrets.token_urlsafe(24)
                export_identity_to_p12(chosen_sha1, p12_path, p12_pass)
                p12_bytes = p12_path.read_bytes()

            uploaded: list[str] = []
            bundle_meta: dict[str, Any] | None = None
            if args.single_secret:
                from ios_remote import IosSigningBundleStore

                exported = IosSigningBundleStore.export_bundle(
                    cert_p12_bytes=p12_bytes,
                    cert_password=p12_pass,
                    fixture_profile_bytes=fix_path.read_bytes(),
                    runner_profile_bytes=run_path.read_bytes(),
                    enforce_github_limit=False,
                )
                if exported["fits_github_secret_limit"]:
                    _upload_secret(args.repo, args.env, "UITA_IOS_SIGNING_BUNDLE", exported["bundle_b64"])
                    uploaded = ["UITA_IOS_SIGNING_BUNDLE"]
                    bundle_meta = {
                        "encoded_bytes": exported["encoded_bytes"],
                        "deduplicated_wildcard_profile": exported["deduplicated_wildcard_profile"],
                    }
                else:
                    print(
                        f"WARNING: Consolidated signing bundle ({exported['encoded_bytes']} bytes) exceeds GitHub's 48 KB secret limit; "
                        "falling back to 4 separate signing secrets.",
                        file=sys.stderr,
                    )

            if not uploaded:
                _upload_secret(args.repo, args.env, "APPLE_CERT_P12_B64", base64.b64encode(p12_bytes).decode("ascii"))
                _upload_secret(args.repo, args.env, "APPLE_CERT_PASSWORD", p12_pass)
                _upload_secret(
                    args.repo,
                    args.env,
                    "APPLE_FIXTURE_PROFILE_B64",
                    base64.b64encode(fix_path.read_bytes()).decode("ascii"),
                )
                _upload_secret(
                    args.repo,
                    args.env,
                    "APPLE_RUNNER_PROFILE_B64",
                    base64.b64encode(run_path.read_bytes()).decode("ascii"),
                )
                uploaded = [
                    "APPLE_CERT_P12_B64",
                    "APPLE_CERT_PASSWORD",
                    "APPLE_FIXTURE_PROFILE_B64",
                    "APPLE_RUNNER_PROFILE_B64",
                ]
            if uploaded_out is not None:
                uploaded_out.extend(uploaded)
            print(
                json.dumps(
                    {
                        "mode": "upload",
                        "ok": True,
                        "repo": args.repo,
                        "environment": args.env,
                        "validation": validation,
                        "cert_sha1_prefix": chosen_sha1[:8],
                        "uploaded_secrets": uploaded,
                        **({"signing_bundle": bundle_meta} if bundle_meta else {}),
                    },
                    indent=2,
                )
            )
            return 0
        finally:
            for p in work_dir.glob("*"):
                if p.is_file():
                    _secure_wipe_file(p)
            shutil.rmtree(work_dir, ignore_errors=True)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
