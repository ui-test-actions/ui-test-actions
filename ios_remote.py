"""Direct PC-free remote physical iOS connectivity via portable pairing records.

Implements the approved direct one-time pairing architecture for iOS physical devices
(see `direct-one-time-pairing-feasibility.md`):

1. Portable pairing record bundle (`IosPairingRecordStore`) supporting:
   - Lockdownd pairing record (`<UDID>.plist` — TLS client cert/key + HostID + SystemBUID)
   - iOS 17+ RemotePairing record (`remote_<UDID>.plist` — Ed25519/X25519 + peer_alt_irk)
   Staged into an ephemeral `0o700` directory with `0o600` permissions and zero-wiped on cleanup.
2. Pluggable backend execution across `pymobiledevice3`, `jkcoxson/idevice`, and `go-ios`.
3. Direct static-port `CoreDeviceProxy` probe (Test 3B) + dynamic `RemotePairingTunnelService`
   userspace TCP tunnel fallback (no root / no TUN required on GitHub-hosted Ubuntu runners).
4. Signed `.ipa` validation & installation, app launch/terminate, screenshot, syslog tail,
   Personalized DDI / iOS 26.4+ Cryptex mount check, and direct VPN `UitaXCTestRunner` startup.
5. Strict private/VPN host validation (`100.64.0.0/10` Tailscale CGNAT / RFC1918 / ULA / loopback)
   and honest hardware-verification status reporting (never simulates physical iOS proof).
"""

from __future__ import annotations

import base64
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any, Iterator
import uuid
import zipfile

from remote_device import (
    REMOTE_BUNDLE_VERSION,
    _secure_wipe_file,
    is_private_or_vpn_host,
    redact_remote_secrets,
)


IOS_LOCKDOWN_PORT = 62078
DEFAULT_REMOTE_PAIRING_PORT = 49152
DEFAULT_XCTEST_PORT = 8199
GITHUB_SECRET_MAX_BYTES = 48 * 1024
SUPPORTED_IOS_TRANSPORTS = ("auto", "direct", "wireguard", "ikev2", "ssh-tunnel", "tailscale")

_UDID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$|^[0-9A-Fa-f]{40}$|^[0-9A-Za-z_-]{8,64}$")
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,254}$")


def classify_ios_remote_error(stderr_text: str) -> dict[str, Any]:
    """Classify iOS lockdownd / RemotePairing / installd / DDI errors into actionable hints."""
    low = (stderr_text or "").lower()
    if "passwordprotected" in low or "device is locked" in low or "passcode" in low:
        return {
            "code": "device_locked",
            "retriable": True,
            "hint": "Unlock the iPhone screen (first-unlock after reboot or passcode prompt) and retry.",
        }
    if "invalidhostid" in low or "pair" in low and ("invalid" in low or "denied" in low or "untrusted" in low):
        return {
            "code": "pairing_invalid",
            "retriable": False,
            "hint": "Re-export `<UDID>.plist` and `remote_<UDID>.plist` after tapping 'Trust This Computer' on the iPhone.",
        }
    if "developer mode" in low or "developermode" in low:
        return {
            "code": "developer_mode_disabled",
            "retriable": False,
            "hint": "Enable Settings -> Privacy & Security -> Developer Mode on the iPhone and reboot.",
        }
    if "personalized" in low or "developer disk image" in low or "cryptex" in low or "imagemounter" in low:
        return {
            "code": "ddi_unmounted",
            "retriable": True,
            "hint": "Mount the Personalized Developer Disk Image (`pymobiledevice3 mounter auto-mount`); iOS 26.4+ requires updated Cryptex support.",
        }
    if "provisioning" in low or "applicationverificationfailed" in low or "code signature" in low or "0xe8008015" in low:
        return {
            "code": "signing_or_provisioning_failed",
            "retriable": False,
            "hint": "Verify the `.ipa` is signed with a valid Apple Development / Ad Hoc / Enterprise profile covering this device UDID.",
        }
    if "timed out" in low or "connection refused" in low or "no route" in low or "unreachable" in low:
        return {
            "code": "vpn_unreachable",
            "retriable": True,
            "hint": "Verify Tailscale/WireGuard is active on the iPhone, the screen is awake (or heartbeat active), and the VPN IP is correct.",
        }
    return {
        "code": "ios_remote_error",
        "retriable": False,
        "hint": redact_remote_secrets(stderr_text.strip()[:300]),
    }


def validate_udid(udid: str) -> str:
    clean = (udid or "").strip()
    if not clean or not _UDID_RE.fullmatch(clean):
        raise ValueError(f"Invalid iOS UDID format: {udid!r}")
    return clean


def validate_ipa_archive(ipa_path: str | Path) -> dict[str, Any]:
    """Validate an `.ipa` file before streaming/installing (zip integrity + Payload/*.app)."""
    path = Path(ipa_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"IPA file not found: {path}")
    if path.suffix.lower() != ".ipa":
        raise ValueError(f"Expected an `.ipa` archive, got {path.suffix!r}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("IPA file is empty.")
    sha256 = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(262144):
            sha256.update(chunk)
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            app_entries = [n for n in names if n.startswith("Payload/") and ".app/" in n]
            if not app_entries:
                raise ValueError("IPA archive is missing a `Payload/<App>.app/` bundle.")
            info_plists = [n for n in names if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
            bundle_id = None
            bundle_version = None
            short_version = None
            executable_name = None
            runner_hash = None
            protocol_version = None
            if info_plists:
                with suppress(Exception):
                    parsed = plistlib.loads(zf.read(info_plists[0]))
                    if isinstance(parsed, dict):
                        bundle_id = parsed.get("CFBundleIdentifier")
                        bundle_version = parsed.get("CFBundleVersion")
                        short_version = parsed.get("CFBundleShortVersionString")
                        executable_name = parsed.get("CFBundleExecutable")
                        runner_hash = parsed.get("UitaRunnerHash")
                        protocol_version = parsed.get("UitaProtocolVersion")
            if not executable_name and app_entries:
                # Fallback to Payload/<AppName>.app bundle stem when CFBundleExecutable is absent.
                m = re.match(r"Payload/([^/]+)\.app/", app_entries[0])
                if m:
                    executable_name = m.group(1)
            profile_entries = [
                n for n in names if re.fullmatch(r"Payload/[^/]+\.app/embedded\.mobileprovision", n)
            ]
            has_embedded_profile = bool(profile_entries)
            profile_uuid = None
            profile_expiration = None
            if profile_entries:
                with suppress(Exception):
                    raw_prof = zf.read(profile_entries[0])
                    start = raw_prof.find(b"<?xml")
                    end = raw_prof.find(b"</plist>")
                    if start >= 0 and end > start:
                        pdoc = plistlib.loads(raw_prof[start : end + len(b"</plist>")])
                        if isinstance(pdoc, dict):
                            profile_uuid = pdoc.get("UUID")
                            exp = pdoc.get("ExpirationDate")
                            if isinstance(exp, datetime):
                                exp_utc = exp if exp.tzinfo else exp.replace(tzinfo=timezone.utc)
                                profile_expiration = exp_utc.isoformat()
    except zipfile.BadZipFile:
        raise ValueError("IPA file is not a valid zip archive.") from None
    return {
        "path": str(path),
        "size_bytes": size,
        "sha256": sha256.hexdigest(),
        "bundle_id": bundle_id,
        "bundle_version": str(bundle_version) if bundle_version is not None else None,
        "short_version": str(short_version) if short_version is not None else None,
        "executable_name": str(executable_name) if executable_name else None,
        "runner_hash": str(runner_hash) if runner_hash else None,
        "protocol_version": int(protocol_version) if isinstance(protocol_version, int) else None,
        "has_embedded_mobileprovision": has_embedded_profile,
        "profile_uuid": str(profile_uuid) if profile_uuid else None,
        "profile_expiration": profile_expiration,
    }


_PMD3_HOME_LOCK = threading.Lock()
_PMD3_HOME_REFCOUNT = 0
_PMD3_HOME_ACTIVE_DIR: Path | None = None
_PMD3_HOME_PATCHED: list[tuple[Any, str, Any]] = []


@contextmanager
def isolated_pmd3_home_folder(work_dir: Path) -> Iterator[Path]:
    """Isolate `pymobiledevice3.common.get_home_folder()` to an ephemeral per-run directory.

    Prevents pairing and CI consumers from overwriting, reading, or wiping the operator's personal
    `~/.local/share/pymobiledevice3/remote_<UDID>.plist`. Uses a ref-counted short critical section
    (never holding the lock across `yield`) so overlapping async tasks on the same event loop
    fail fast on conflicting directories instead of deadlocking.
    """
    global _PMD3_HOME_REFCOUNT, _PMD3_HOME_ACTIVE_DIR, _PMD3_HOME_PATCHED
    target = Path(work_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(target, 0o700)

    with _PMD3_HOME_LOCK:
        if _PMD3_HOME_REFCOUNT > 0:
            if _PMD3_HOME_ACTIVE_DIR != target:
                raise RuntimeError(
                    "Conflicting simultaneous isolated_pmd3_home_folder() directories "
                    f"(active={_PMD3_HOME_ACTIVE_DIR}, requested={target})."
                )
            _PMD3_HOME_REFCOUNT += 1
        else:
            patched: list[tuple[Any, str, Any]] = []
            for mod_name in (
                "pymobiledevice3.common",
                "pymobiledevice3.remote.userspace_tunnel",
                "pymobiledevice3.remote.tunnel_service",
                "pymobiledevice3.pair_records",
            ):
                mod = __import__("sys").modules.get(mod_name)
                if mod is None:
                    with suppress(Exception):
                        mod = __import__(mod_name, fromlist=["get_home_folder"])
                if mod is not None and hasattr(mod, "get_home_folder"):
                    patched.append((mod, "get_home_folder", getattr(mod, "get_home_folder")))
                    setattr(mod, "get_home_folder", lambda _t=target: _t)
            _PMD3_HOME_PATCHED = patched
            _PMD3_HOME_ACTIVE_DIR = target
            _PMD3_HOME_REFCOUNT = 1

    try:
        yield target
    finally:
        with _PMD3_HOME_LOCK:
            _PMD3_HOME_REFCOUNT = max(0, _PMD3_HOME_REFCOUNT - 1)
            if _PMD3_HOME_REFCOUNT == 0:
                for mod, attr, orig in reversed(_PMD3_HOME_PATCHED):
                    with suppress(Exception):
                        setattr(mod, attr, orig)
                _PMD3_HOME_PATCHED = []
                _PMD3_HOME_ACTIVE_DIR = None


def decide_runner_reuse(
    installed_app: dict[str, Any] | None,
    runner_meta: dict[str, Any],
    *,
    force_reinstall: bool = False,
) -> dict[str, Any]:
    """Decide whether an already-installed `UitaRunnerUITests.xctrunner` is eligible for safe reuse.

    Requires a stamped `UitaRunnerHash` on the local runner IPA so unstamped legacy IPAs never
    bypass identity verification. `InstallationProxy` `Lookup` is a fast pre-filter only; runtime
    proof ALWAYS requires fresh `XCUITestService` launch + authenticated `/health` `runner_hash` match.
    """
    if force_reinstall:
        return {"can_reuse": False, "reason": "force_reinstall_requested"}
    want_hash = str(runner_meta.get("runner_hash") or "").strip()
    if not want_hash:
        return {"can_reuse": False, "reason": "local_ipa_unstamped_no_runner_hash"}
    if not isinstance(installed_app, dict) or not installed_app:
        return {"can_reuse": False, "reason": "not_installed"}

    want_ver = str(runner_meta.get("bundle_version") or "").strip()
    have_hash = str(installed_app.get("UitaRunnerHash") or "").strip()
    have_ver = str(installed_app.get("CFBundleVersion") or "").strip()

    if have_hash:
        if have_hash == want_hash:
            return {"can_reuse": True, "reason": "hash_matched_lookup", "expected_hash": want_hash}
        return {
            "can_reuse": False,
            "reason": "hash_mismatch",
            "expected_hash": want_hash,
            "installed_hash": have_hash,
        }
    if want_ver and have_ver:
        if have_ver == want_ver:
            return {
                "can_reuse": True,
                "reason": "bundle_version_candidate_requires_health_hash",
                "expected_hash": want_hash,
                "expected_version": want_ver,
            }
        return {
            "can_reuse": False,
            "reason": "bundle_version_mismatch",
            "expected_version": want_ver,
            "installed_version": have_ver,
        }
    return {"can_reuse": False, "reason": "missing_installed_version_metadata"}


# ---------------------------------------------------------------------------
# 1. Portable iOS Pairing Record Store
# ---------------------------------------------------------------------------

class IosPairingRecordStore:
    """Exports, validates, restores, and securely wipes portable iOS pairing records.

    Supports both:
    - `<UDID>.plist` (lockdownd USB/Wi-Fi pairing record — port 62078)
    - `remote_<UDID>.plist` (iOS 17+ RemotePairing record — Ed25519/X25519 + `peer_alt_irk`)
    """

    LOCKDOWN_REQUIRED_KEYS = frozenset({"HostID", "SystemBUID", "HostCertificate", "HostPrivateKey", "DeviceCertificate"})
    LOCKDOWN_FORBIDDEN_KEYS = frozenset({"remote_unlock_host_key", "private_key", "public_key", "peer_alt_irk"})
    REMOTE_PAIRING_FORBIDDEN_KEYS = frozenset({"HostPrivateKey", "DeviceCertificate", "HostCertificate", "SystemBUID", "RootPrivateKey"})

    def __init__(self, work_dir: Path | None = None):
        self._owns_dir = work_dir is None
        if work_dir is None:
            self.dir = Path(tempfile.mkdtemp(prefix="uita-ios-pairing-"))
        else:
            self.dir = Path(work_dir)
            self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self._closed = False
        self.files: list[Path] = []
        self.udid: str = ""
        self.lockdown_plist_path: Path | None = None
        self.remote_pairing_plist_path: Path | None = None

    @classmethod
    def validate_lockdown_plist(cls, raw_bytes: bytes) -> dict[str, Any]:
        try:
            doc = plistlib.loads(raw_bytes)
        except Exception:
            raise ValueError("Lockdown pairing record is not a valid plist.") from None
        if not isinstance(doc, dict):
            raise ValueError("Lockdown pairing record must be a plist dictionary.")
        forbidden = sorted(cls.LOCKDOWN_FORBIDDEN_KEYS & set(doc.keys()))
        if forbidden:
            raise ValueError(f"Lockdown pairing record contains RemotePairing keys ({', '.join(forbidden)}); wrong file supplied.")
        missing = sorted(cls.LOCKDOWN_REQUIRED_KEYS - set(doc.keys()))
        if missing:
            raise ValueError(f"Lockdown pairing record missing required keys: {', '.join(missing)}")
        for str_key in ("HostID", "SystemBUID"):
            if not isinstance(doc.get(str_key), str) or not doc[str_key].strip():
                raise ValueError(f"Lockdown pairing record key `{str_key}` must be a non-empty string.")
        for cert_key in ("HostCertificate", "DeviceCertificate"):
            val = doc.get(cert_key)
            if not isinstance(val, (bytes, bytearray)) or b"BEGIN CERTIFICATE" not in val:
                raise ValueError(f"Lockdown pairing record key `{cert_key}` must be PEM certificate bytes.")
        pk = doc.get("HostPrivateKey")
        if not isinstance(pk, (bytes, bytearray)) or b"PRIVATE KEY" not in pk:
            raise ValueError("Lockdown pairing record key `HostPrivateKey` must be PEM private key bytes.")
        return doc

    @classmethod
    def validate_remote_pairing_plist(cls, raw_bytes: bytes) -> dict[str, Any]:
        try:
            doc = plistlib.loads(raw_bytes)
        except Exception:
            raise ValueError("RemotePairing record is not a valid plist.") from None
        if not isinstance(doc, dict) or not doc:
            raise ValueError("RemotePairing record must be a non-empty plist dictionary.")
        forbidden = sorted(cls.REMOTE_PAIRING_FORBIDDEN_KEYS & set(doc.keys()))
        if forbidden:
            raise ValueError(f"RemotePairing record contains Lockdown keys ({', '.join(forbidden)}); refusing Lockdown plist as RemotePairing.")
        # Schema 1: pymobiledevice3 11.x RemotePairing format (Ed25519 public/private + remote_unlock_host_key)
        # Note: pymobiledevice3 stores `remote_unlock_host_key` as either base64 str, empty str "" (if unsupported),
        # or raw bytes depending on transport framing. `host_identifier` (str) may also be stored for cross-host portability.
        ru_key = doc.get("remote_unlock_host_key")
        is_pmd3_schema = (
            isinstance(doc.get("public_key"), (bytes, bytearray)) and len(doc["public_key"]) == 32
            and isinstance(doc.get("private_key"), (bytes, bytearray)) and len(doc["private_key"]) == 32
            and (ru_key is None or isinstance(ru_key, (bytes, bytearray, str)))
        )
        # Schema 2: CoreDevice / idevice format (client_parameters dict or local_private_key bytes)
        is_coredevice_schema = (
            (isinstance(doc.get("client_parameters"), dict) and bool(doc["client_parameters"]))
            or (isinstance(doc.get("local_private_key"), (bytes, bytearray)) and len(doc["local_private_key"]) >= 16)
        )
        if not (is_pmd3_schema or is_coredevice_schema):
            raise ValueError(
                "RemotePairing plist failed strict schema validation "
                "(expected 32-byte Ed25519 public_key/private_key + remote_unlock_host_key, or CoreDevice client_parameters)."
            )
        return doc

    @classmethod
    def normalize_remote_pairing_plist(cls, raw_bytes: bytes) -> bytes:
        """Normalize Rust `idevice`/`idevice_pair` RemotePairing keys (`identifier`/`alt_irk`) to
        `pymobiledevice3` portable keys (`host_identifier`/`peer_alt_irk`) when needed."""
        doc = cls.validate_remote_pairing_plist(raw_bytes)
        changed = False
        if not doc.get("host_identifier") and isinstance(doc.get("identifier"), str) and doc["identifier"].strip():
            doc["host_identifier"] = doc["identifier"].strip()
            changed = True
        if not doc.get("peer_alt_irk") and isinstance(doc.get("alt_irk"), (bytes, bytearray)):
            doc["peer_alt_irk"] = bytes(doc["alt_irk"])
            changed = True
        return plistlib.dumps(doc) if changed else raw_bytes

    @classmethod
    def export_bundle(
        cls,
        *,
        udid: str,
        lockdown_plist_path: str | Path | None = None,
        remote_pairing_plist_path: str | Path | None = None,
    ) -> str:
        """Package `<UDID>.plist` and/or `remote_<UDID>.plist` into a base64 JSON GitHub Secret bundle."""
        clean_udid = validate_udid(udid)
        if not lockdown_plist_path and not remote_pairing_plist_path:
            raise ValueError("At least one of lockdown_plist_path or remote_pairing_plist_path is required.")
        payload: dict[str, Any] = {
            "version": REMOTE_BUNDLE_VERSION,
            "kind": "uita_ios_pairing_bundle",
            "udid": clean_udid,
        }
        if lockdown_plist_path:
            raw = Path(lockdown_plist_path).read_bytes()
            cls.validate_lockdown_plist(raw)
            payload["lockdown_plist_b64"] = base64.b64encode(raw).decode("ascii")
            payload["sha256_lockdown"] = hashlib.sha256(raw).hexdigest()
        if remote_pairing_plist_path:
            raw_rp = cls.normalize_remote_pairing_plist(Path(remote_pairing_plist_path).read_bytes())
            payload["remote_pairing_plist_b64"] = base64.b64encode(raw_rp).decode("ascii")
            payload["sha256_remote_pairing"] = hashlib.sha256(raw_rp).hexdigest()
        raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.b64encode(raw_json).decode("ascii")

    def restore_bundle(self, bundle_b64: str) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("IosPairingRecordStore is closed.")
        if not bundle_b64 or not bundle_b64.strip():
            raise ValueError("Empty iOS pairing bundle.")
        try:
            data = json.loads(base64.b64decode(bundle_b64.strip(), validate=True).decode("utf-8"))
        except Exception:
            raise ValueError("Invalid base64 JSON iOS pairing bundle.") from None
        if not isinstance(data, dict) or data.get("kind") != "uita_ios_pairing_bundle":
            raise ValueError("Unrecognized iOS pairing bundle format.")
        if data.get("version") != REMOTE_BUNDLE_VERSION:
            raise ValueError(f"Unsupported iOS pairing bundle version: {data.get('version')!r}")
        clean_udid = validate_udid(str(data.get("udid") or ""))
        self.udid = clean_udid

        if data.get("lockdown_plist_b64"):
            raw = base64.b64decode(data["lockdown_plist_b64"], validate=True)
            if data.get("sha256_lockdown") and hashlib.sha256(raw).hexdigest() != data["sha256_lockdown"]:
                raise ValueError("Lockdown pairing plist SHA-256 check failed.")
            self.validate_lockdown_plist(raw)
            dest = self.dir / f"{clean_udid}.plist"
            self._write_secret_file(dest, raw)
            self.lockdown_plist_path = dest

        if data.get("remote_pairing_plist_b64"):
            raw_rp = base64.b64decode(data["remote_pairing_plist_b64"], validate=True)
            if data.get("sha256_remote_pairing") and hashlib.sha256(raw_rp).hexdigest() != data["sha256_remote_pairing"]:
                raise ValueError("RemotePairing plist SHA-256 check failed.")
            raw_rp = self.normalize_remote_pairing_plist(raw_rp)
            dest_rp = self.dir / f"remote_{clean_udid}.plist"
            self._write_secret_file(dest_rp, raw_rp)
            self.remote_pairing_plist_path = dest_rp

        if not self.lockdown_plist_path and not self.remote_pairing_plist_path:
            raise ValueError("iOS pairing bundle contained neither lockdown nor RemotePairing records.")

        return {
            "udid": self.udid,
            "dir": str(self.dir),
            "has_lockdown_record": self.lockdown_plist_path is not None,
            "has_remote_pairing_record": self.remote_pairing_plist_path is not None,
        }

    def _write_secret_file(self, path: Path, content: bytes) -> None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
        finally:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        if path not in self.files:
            self.files.append(path)

    def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        for path in list(self.files):
            _secure_wipe_file(path)
        self.files.clear()
        self.lockdown_plist_path = None
        self.remote_pairing_plist_path = None
        if self._owns_dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self) -> "IosPairingRecordStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


# ---------------------------------------------------------------------------
# 1b. Consolidated Signing Bundle Store (`UITA_IOS_SIGNING_BUNDLE`)
# ---------------------------------------------------------------------------

class IosSigningBundleStore:
    """Packs and restores Apple signing cert + provisioning profiles as ONE versioned GitHub Secret.

    Collapses the 4 separate signing secrets (`APPLE_CERT_P12_B64`, `APPLE_CERT_PASSWORD`,
    `APPLE_FIXTURE_PROFILE_B64`, `APPLE_RUNNER_PROFILE_B64`) into a single `UITA_IOS_SIGNING_BUNDLE`
    while validating GitHub Actions' 48 KB secret size ceiling and staging files `0o600` with
    zero-overwrite scrubbing on exit.
    """

    KIND = "uita_ios_signing_bundle"

    def __init__(self, work_dir: Path | None = None):
        self._owns_dir = work_dir is None
        if work_dir is None:
            self.dir = Path(tempfile.mkdtemp(prefix="uita-ios-signing-"))
        else:
            self.dir = Path(work_dir)
            self.dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self.dir, 0o700)
        self._closed = False
        self.files: list[Path] = []
        self.cert_p12_path: Path | None = None
        self.cert_password: str = ""
        self.fixture_profile_path: Path | None = None
        self.runner_profile_path: Path | None = None

    @classmethod
    def export_bundle(
        cls,
        *,
        cert_p12_bytes: bytes,
        cert_password: str,
        fixture_profile_bytes: bytes,
        runner_profile_bytes: bytes | None = None,
        enforce_github_limit: bool = True,
    ) -> dict[str, Any]:
        if not cert_p12_bytes:
            raise ValueError("cert_p12_bytes is empty.")
        if not cert_password:
            raise ValueError("cert_password is required.")
        if not fixture_profile_bytes:
            raise ValueError("fixture_profile_bytes is empty.")
        same_profile = bool(runner_profile_bytes and runner_profile_bytes == fixture_profile_bytes)
        payload: dict[str, Any] = {
            "version": REMOTE_BUNDLE_VERSION,
            "kind": cls.KIND,
            "cert_p12_b64": base64.b64encode(cert_p12_bytes).decode("ascii"),
            "sha256_cert_p12": hashlib.sha256(cert_p12_bytes).hexdigest(),
            "cert_password": cert_password,
            "fixture_profile_b64": base64.b64encode(fixture_profile_bytes).decode("ascii"),
            "sha256_fixture_profile": hashlib.sha256(fixture_profile_bytes).hexdigest(),
        }
        if same_profile:
            payload["runner_uses_fixture_profile"] = True
        elif runner_profile_bytes:
            payload["runner_profile_b64"] = base64.b64encode(runner_profile_bytes).decode("ascii")
            payload["sha256_runner_profile"] = hashlib.sha256(runner_profile_bytes).hexdigest()
        raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        encoded = base64.b64encode(raw_json).decode("ascii")
        fits_github = len(encoded.encode("ascii")) <= GITHUB_SECRET_MAX_BYTES
        if enforce_github_limit and not fits_github:
            raise ValueError(
                f"Consolidated signing bundle is {len(encoded)} bytes, exceeding GitHub's "
                f"{GITHUB_SECRET_MAX_BYTES}-byte secret limit. Use separate signing secrets instead."
            )
        return {
            "bundle_b64": encoded,
            "encoded_bytes": len(encoded.encode("ascii")),
            "fits_github_secret_limit": fits_github,
            "deduplicated_wildcard_profile": same_profile,
        }

    def _write_secret_file(self, path: Path, content: bytes) -> None:
        if path not in self.files:
            self.files.append(path)
        with suppress(FileNotFoundError):
            path.unlink()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
                fh.flush()
        finally:
            with suppress(OSError):
                os.chmod(path, 0o600)

    def restore_bundle(self, bundle_b64: str) -> dict[str, Any]:
        if self._closed:
            raise RuntimeError("IosSigningBundleStore is closed.")
        if not bundle_b64 or not bundle_b64.strip():
            raise ValueError("Empty iOS signing bundle.")
        try:
            data = json.loads(base64.b64decode(bundle_b64.strip(), validate=True).decode("utf-8"))
        except Exception:
            raise ValueError("Invalid base64 JSON iOS signing bundle.") from None
        if not isinstance(data, dict) or data.get("kind") != self.KIND:
            raise ValueError("Unrecognized iOS signing bundle format.")
        if data.get("version") != REMOTE_BUNDLE_VERSION:
            raise ValueError(f"Unsupported iOS signing bundle version: {data.get('version')!r}")

        p12_raw = base64.b64decode(str(data.get("cert_p12_b64") or ""), validate=True)
        if data.get("sha256_cert_p12") and hashlib.sha256(p12_raw).hexdigest() != data["sha256_cert_p12"]:
            raise ValueError("Signing bundle PKCS#12 SHA-256 check failed.")
        fix_raw = base64.b64decode(str(data.get("fixture_profile_b64") or ""), validate=True)
        if data.get("sha256_fixture_profile") and hashlib.sha256(fix_raw).hexdigest() != data["sha256_fixture_profile"]:
            raise ValueError("Signing bundle fixture profile SHA-256 check failed.")

        self.cert_password = str(data.get("cert_password") or "")
        if not self.cert_password:
            raise ValueError("Signing bundle missing cert_password.")

        # Reset any previous runner profile state before restoring
        prev_runner = self.runner_profile_path
        self.runner_profile_path = None
        if prev_runner is not None and prev_runner.is_file():
            _secure_wipe_file(prev_runner)

        self.cert_p12_path = self.dir / "dev.p12"
        self._write_secret_file(self.cert_p12_path, p12_raw)
        self.fixture_profile_path = self.dir / "fixture.mobileprovision"
        self._write_secret_file(self.fixture_profile_path, fix_raw)

        if data.get("runner_uses_fixture_profile"):
            self.runner_profile_path = self.dir / "runner.mobileprovision"
            self._write_secret_file(self.runner_profile_path, fix_raw)
        elif data.get("runner_profile_b64"):
            run_raw = base64.b64decode(str(data["runner_profile_b64"]), validate=True)
            if data.get("sha256_runner_profile") and hashlib.sha256(run_raw).hexdigest() != data["sha256_runner_profile"]:
                raise ValueError("Signing bundle runner profile SHA-256 check failed.")
            self.runner_profile_path = self.dir / "runner.mobileprovision"
            self._write_secret_file(self.runner_profile_path, run_raw)

        return {
            "dir": str(self.dir),
            "cert_p12_path": str(self.cert_p12_path),
            "fixture_profile_path": str(self.fixture_profile_path),
            "runner_profile_path": str(self.runner_profile_path) if self.runner_profile_path else None,
        }

    def cleanup(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.cert_password = ""
        for path in list(self.files):
            _secure_wipe_file(path)
        self.files.clear()
        self.cert_p12_path = None
        self.fixture_profile_path = None
        self.runner_profile_path = None
        if self._owns_dir:
            shutil.rmtree(self.dir, ignore_errors=True)

    def __enter__(self) -> "IosSigningBundleStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.cleanup()


# ---------------------------------------------------------------------------
# 1c. Native App-Free iOS IKEv2 On-Demand VPN Profile Generator (.mobileconfig)
# ---------------------------------------------------------------------------

def generate_ios_ikev2_mobileconfig(
    *,
    remote_address: str,
    remote_identifier: str,
    local_identifier: str,
    display_name: str = "UI Test Actions IKEv2",
    auth_method: str = "Certificate",
    client_cert_p12_bytes: bytes | None = None,
    client_cert_password: str = "",
    use_installed_identity: bool = False,
    ca_cert_der_bytes: bytes | None = None,
    eap_username: str = "",
    eap_password: str = "",
    embed_password: bool = False,
    enable_on_demand: bool = True,
) -> bytes:
    """Generate a native Apple `.mobileconfig` XML plist for app-free iOS IKEv2 On-Demand VPN.

    Requires NO App Store app on the iPhone — the user installs the profile explicitly in
    Settings -> General -> VPN & Device Management and can revoke/remove it in one tap.
    Note: When `enable_on_demand=True`, iOS connects the VPN on both Wi-Fi and Cellular networks.
    Passwords are NOT embedded in profile XML unless `embed_password=True` is explicitly opted in.
    """
    host = (remote_address or "").strip()
    if not host or any(ch in host for ch in (" ", "\n", "\r", "/", "\\")):
        raise ValueError(f"Invalid IKEv2 remote_address: {remote_address!r}")
    rem_id = (remote_identifier or "").strip()
    loc_id = (local_identifier or "").strip()
    if not rem_id or not loc_id:
        raise ValueError("remote_identifier and local_identifier are required.")
    if auth_method not in ("Certificate", "EAP"):
        raise ValueError(f"Unsupported IKEv2 auth_method: {auth_method!r} (expected 'Certificate' or 'EAP').")
    if auth_method == "Certificate" and not client_cert_p12_bytes and not use_installed_identity:
        raise ValueError(
            "IKEv2 Certificate auth requires client_cert_p12_bytes (or use_installed_identity=True when "
            "referencing an already-installed client identity)."
        )

    base_id = f"dev.uitest.ikev2.{uuid.uuid4().hex[:12]}"
    payloads: list[dict[str, Any]] = []
    cert_uuid: str | None = None

    if ca_cert_der_bytes:
        payloads.append({
            "PayloadType": "com.apple.security.root",
            "PayloadVersion": 1,
            "PayloadIdentifier": f"{base_id}.ca",
            "PayloadUUID": str(uuid.uuid4()).upper(),
            "PayloadDisplayName": f"{display_name} Root CA",
            "PayloadContent": bytes(ca_cert_der_bytes),
        })

    if auth_method == "Certificate" and client_cert_p12_bytes:
        cert_uuid = str(uuid.uuid4()).upper()
        cert_payload: dict[str, Any] = {
            "PayloadType": "com.apple.security.pkcs12",
            "PayloadVersion": 1,
            "PayloadIdentifier": f"{base_id}.clientcert",
            "PayloadUUID": cert_uuid,
            "PayloadDisplayName": f"{display_name} Client Identity",
            "PayloadContent": bytes(client_cert_p12_bytes),
        }
        if client_cert_password and embed_password:
            cert_payload["Password"] = client_cert_password
        payloads.append(cert_payload)

    ikev2_cfg: dict[str, Any] = {
        "RemoteAddress": host,
        "RemoteIdentifier": rem_id,
        "LocalIdentifier": loc_id,
        "DeadPeerDetectionRate": "Medium",
        "DisableMOBIKE": 0,
        "EnablePFS": 1,
        "NATKeepAliveOffloadEnable": 1,
        "NATKeepAliveInterval": 20,
        "IKESecurityAssociationParameters": {
            "EncryptionAlgorithm": "AES-256-GCM",
            "IntegrityAlgorithm": "SHA2-256",
            "DiffieHellmanGroup": 19,
            "LifeTimeInMinutes": 1440,
        },
        "ChildSecurityAssociationParameters": {
            "EncryptionAlgorithm": "AES-256-GCM",
            "IntegrityAlgorithm": "SHA2-256",
            "DiffieHellmanGroup": 19,
            "LifeTimeInMinutes": 1440,
        },
    }
    if auth_method == "Certificate":
        ikev2_cfg["AuthenticationMethod"] = "Certificate"
        if cert_uuid:
            ikev2_cfg["PayloadCertificateUUID"] = cert_uuid
    else:
        ikev2_cfg["AuthenticationMethod"] = "None"
        ikev2_cfg["ExtendedAuthEnabled"] = 1
        if eap_username:
            ikev2_cfg["AuthName"] = eap_username
        if eap_password and embed_password:
            ikev2_cfg["AuthPassword"] = eap_password

    if enable_on_demand:
        ikev2_cfg["OnDemandEnabled"] = 1
        ikev2_cfg["OnDemandRules"] = [
            {"InterfaceTypeMatch": "WiFi", "Action": "Connect"},
            {"InterfaceTypeMatch": "Cellular", "Action": "Connect"},
            {"Action": "Connect"},
        ]

    vpn_payload: dict[str, Any] = {
        "PayloadType": "com.apple.vpn.managed",
        "PayloadVersion": 1,
        "PayloadIdentifier": f"{base_id}.vpn",
        "PayloadUUID": str(uuid.uuid4()).upper(),
        "PayloadDisplayName": display_name,
        "UserDefinedName": display_name,
        "VPNType": "IKEv2",
        "IKEv2": ikev2_cfg,
    }
    payloads.append(vpn_payload)

    profile = {
        "PayloadType": "Configuration",
        "PayloadVersion": 1,
        "PayloadIdentifier": base_id,
        "PayloadUUID": str(uuid.uuid4()).upper(),
        "PayloadDisplayName": display_name,
        "PayloadDescription": (
            "App-free IKEv2 On-Demand VPN profile for remote physical iPhone CI connectivity. "
            "Remove this profile in Settings -> General -> VPN & Device Management to revoke access."
        ),
        "PayloadRemovalDisallowed": False,
        "PayloadContent": payloads,
    }
    return plistlib.dumps(profile, fmt=plistlib.FMT_XML)


# ---------------------------------------------------------------------------
# 2. Pluggable Cross-Platform Direct Remote iOS Client
# ---------------------------------------------------------------------------

@dataclass
class IosTunnelInfo:
    mode: str  # "static_coredevice_proxy" | "userspace_rsd_tcp" | "lockdown_tcp"
    host: str
    rsd_host: str | None = None
    rsd_port: int | None = None
    lockdown_port: int = IOS_LOCKDOWN_PORT
    remote_pairing_port: int = DEFAULT_REMOTE_PAIRING_PORT
    transport: str = "auto"
    backend: str = "pymobiledevice3"
    hardware_verified: bool = False


class IosRemoteClient:
    """Controls a remote physical iOS device over pluggable private/authenticated transports.

    Supported connectivity transports (`transport` parameter):
    - `direct`: Caller-routed LAN / private subnet / self-hosted LAN runner (zero Tailscale, zero app)
    - `wireguard`: Self-hosted or router WireGuard network (zero Tailscale account)
    - `ikev2`: Native iOS `.mobileconfig` IKEv2 On-Demand VPN (zero App Store app on iPhone)
    - `ssh-tunnel`: Router/OpenWrt/jump-host forwarded private endpoint
    - `tailscale`: Optional Tailscale tailnet overlay (OIDC or OAuth)
    - `auto`: Auto-accepts any private/routed endpoint supplied by caller

    Backend priority (auto-selected or explicitly requested):
    1. `pymobiledevice3` (Python library/CLI — full lockdown, RemotePairing UserspaceRsdTunnel, CoreDevice, DVT, DDI)
    2. `idevice` (`jkcoxson/idevice` Rust CLI — zero-root TCP RSD tunnel + CoreDeviceProxy)
    3. `go-ios` (`ios` Go CLI — Wi-Fi lockdownd / install / launch fallback)
    """

    SUPPORTED_BACKENDS = ("auto", "pymobiledevice3", "idevice", "go-ios")
    SUPPORTED_TRANSPORTS = SUPPORTED_IOS_TRANSPORTS

    def __init__(
        self,
        *,
        udid: str,
        vpn_host: str,
        pairing_store: IosPairingRecordStore | None = None,
        backend: str = "auto",
        transport: str = "auto",
        allow_non_private_host: bool = False,
        static_coredevice_port: int | None = None,
        remote_pairing_port: int = DEFAULT_REMOTE_PAIRING_PORT,
        xctest_port: int = DEFAULT_XCTEST_PORT,
        command_timeout_s: float = 45.0,
    ):
        self.udid = validate_udid(udid)
        self.vpn_host = (vpn_host or "").strip().strip("[]")
        if not self.vpn_host:
            raise ValueError("vpn_host is required for remote iOS connectivity.")
        if transport not in self.SUPPORTED_TRANSPORTS:
            raise ValueError(
                f"Unsupported iOS connectivity transport: {transport!r}. "
                f"Expected one of {', '.join(self.SUPPORTED_TRANSPORTS)}."
            )
        if not allow_non_private_host and not is_private_or_vpn_host(self.vpn_host):
            raise ValueError(
                f"Refusing direct iOS control connection to public host {self.vpn_host!r}. "
                "Use a private/routed LAN, IKEv2, WireGuard, SSH tunnel, or Tailscale IP (100.64.0.0/10, RFC1918, ULA)."
            )
        if backend not in self.SUPPORTED_BACKENDS:
            raise ValueError(f"Unsupported iOS remote backend: {backend!r}")
        self.pairing_store = pairing_store
        self.requested_backend = backend
        self.transport = transport
        self.static_coredevice_port = static_coredevice_port
        self.remote_pairing_port = int(remote_pairing_port or DEFAULT_REMOTE_PAIRING_PORT)
        self.xctest_port = int(xctest_port)
        self.command_timeout_s = max(5.0, float(command_timeout_s))
        self.tunnel_info: IosTunnelInfo | None = None
        self._tunnel_proc: subprocess.Popen | None = None
        self._staged_pmd3_rp_path: Path | None = None
        self._pmd3_home_ctx: Any = None
        self._owned_pmd3_home_dir: Path | None = None

    def stage_remote_pairing_for_pmd3(self) -> Path | None:
        """Stage `remote_<UDID>.plist` inside an isolated ephemeral `pymobiledevice3` home folder.

        Never writes to, overwrites, or deletes files in the operator's personal
        `~/.local/share/pymobiledevice3` directory.
        """
        if not self.pairing_store or not self.pairing_store.remote_pairing_plist_path:
            return None
        src = self.pairing_store.remote_pairing_plist_path
        if not src.is_file():
            return None
        try:
            from pymobiledevice3.pair_records import PAIRING_RECORD_EXT, get_remote_pairing_record_filename

            filename = f"{get_remote_pairing_record_filename(self.udid)}.{PAIRING_RECORD_EXT}"
        except Exception:
            filename = f"remote_{self.udid}.plist"

        if self._pmd3_home_ctx is None:
            # Prefer a dedicated private temp directory so even repeated calls never touch user home.
            stage_dir = Path(tempfile.mkdtemp(prefix="uita-pmd3-home-"))
            with suppress(OSError):
                os.chmod(stage_dir, 0o700)
            ctx = isolated_pmd3_home_folder(stage_dir)
            try:
                ctx.__enter__()
            except Exception:
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise
            self._pmd3_home_ctx = ctx
            self._owned_pmd3_home_dir = stage_dir
        assert self._owned_pmd3_home_dir is not None
        dest = self._owned_pmd3_home_dir / filename
        if dest.exists():
            _secure_wipe_file(dest)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(dest), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(src.read_bytes())
        except Exception:
            with suppress(OSError):
                dest.unlink(missing_ok=True)
            raise
        with suppress(OSError):
            os.chmod(dest, 0o600)
        self._staged_pmd3_rp_path = dest
        return dest

    def create_async_rsd_tunnel(self) -> Any:
        """Construct an in-process no-root `UserspaceRsdTunnel` using the proven RemotePairing path."""
        from pymobiledevice3.remote import userspace_tunnel

        if self.stage_remote_pairing_for_pmd3() is None:
            raise RuntimeError(
                "A RemotePairing record (`remote_<UDID>.plist`) is required in pairing_store "
                "for in-process UserspaceRsdTunnel connectivity."
            )
        return userspace_tunnel.UserspaceRsdTunnel(
            serial=self.udid,
            autopair=False,
            remotepairing=True,
            remotepairing_address=(self.vpn_host, self.remote_pairing_port),
        )

    @staticmethod
    def detect_backends() -> dict[str, str | None]:
        return {
            "pymobiledevice3": shutil.which("pymobiledevice3"),
            "idevice": shutil.which("idevice") or shutil.which("idevice_installer"),
            "go-ios": shutil.which("ios"),
        }

    def resolve_backend(self) -> tuple[str, str]:
        found = self.detect_backends()
        if self.requested_backend != "auto":
            path = found.get(self.requested_backend)
            if not path:
                raise RuntimeError(
                    f"Requested iOS remote backend {self.requested_backend!r} is not installed on this runner."
                )
            return self.requested_backend, path
        for name in ("pymobiledevice3", "idevice", "go-ios"):
            if found.get(name):
                return name, found[name]  # type: ignore[return-value]
        raise RuntimeError(
            "No direct remote iOS CLI backend found (`pymobiledevice3`, `idevice`, or `go-ios`). "
            "Install `pymobiledevice3` (`pip install pymobiledevice3`) or use `local_connector.py` on a Mac."
        )

    def probe_tcp(self, port: int, *, timeout_s: float = 3.0) -> bool:
        """Probe whether a TCP port on the iPhone's VPN IP accepts connections."""
        try:
            with socket.create_connection((self.vpn_host, int(port)), timeout=timeout_s):
                return True
        except OSError:
            return False

    def probe_lockdown_and_coredevice(self, *, timeout_s: float = 3.0) -> dict[str, Any]:
        """Run the non-destructive direct-VPN probe (lockdownd :62078 + optional Test 3B static CoreDeviceProxy)."""
        lockdown_open = self.probe_tcp(IOS_LOCKDOWN_PORT, timeout_s=timeout_s)
        static_cd_open = None
        if self.static_coredevice_port is not None:
            static_cd_open = self.probe_tcp(self.static_coredevice_port, timeout_s=timeout_s)
        return {
            "udid": self.udid,
            "vpn_host": self.vpn_host,
            "lockdown_port": IOS_LOCKDOWN_PORT,
            "lockdown_reachable": lockdown_open,
            "static_coredevice_port": self.static_coredevice_port,
            "static_coredevice_reachable": static_cd_open,
            "has_lockdown_record": bool(self.pairing_store and self.pairing_store.lockdown_plist_path),
            "has_remote_pairing_record": bool(self.pairing_store and self.pairing_store.remote_pairing_plist_path),
        }

    def _build_subprocess_env(self) -> dict[str, str] | None:
        """Provide an isolated HOME/XDG_DATA_HOME/USERPROFILE with staged pairing plist for child CLIs."""
        if not self.pairing_store or not self.pairing_store.remote_pairing_plist_path:
            return None
        staged = self.stage_remote_pairing_for_pmd3()
        if staged is None or self._owned_pmd3_home_dir is None:
            return None
        fake_home = self._owned_pmd3_home_dir / "_subproc_home"
        for rel in (
            Path(".pymobiledevice3"),
            Path(".local") / "share" / "pymobiledevice3",
            Path("Library") / "Application Support" / "pymobiledevice3",
        ):
            sub_dir = fake_home / rel
            sub_dir.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                os.chmod(sub_dir, 0o700)
            dest = sub_dir / staged.name
            if not dest.exists():
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(str(dest), flags, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(staged.read_bytes())
                with suppress(OSError):
                    os.chmod(dest, 0o600)
        env = os.environ.copy()
        env["HOME"] = str(fake_home)
        env["USERPROFILE"] = str(fake_home)
        env["XDG_DATA_HOME"] = str(fake_home / ".local" / "share")
        env["LOCALAPPDATA"] = str(fake_home)
        return env

    def _run_cli(self, argv: list[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s or self.command_timeout_s,
            env=self._build_subprocess_env(),
            check=False,
        )
        return (
            proc.returncode,
            proc.stdout.decode("utf-8", errors="replace"),
            proc.stderr.decode("utf-8", errors="replace"),
        )

    def establish_tunnel(self, *, timeout_s: float = 15.0) -> IosTunnelInfo:
        """Establish a direct PC-free control path to the physical iPhone over VPN.

        1. If `static_coredevice_port` is configured and reachable (Test 3B), binds directly
           without needing mDNS `_remotepairing._tcp` discovery.
        2. Otherwise, uses `pymobiledevice3` / `idevice` userspace TCP tunnel (`--protocol tcp`,
           no root / no utun required) when a `remote_<UDID>.plist` pairing record is present.
        3. Falls back to direct `lockdownd` TCP (`<vpn_host>:62078`) for iOS < 17 or basic operations.
        """
        backend_name, _bin_path = self.resolve_backend()
        probe = self.probe_lockdown_and_coredevice(timeout_s=min(3.5, timeout_s))

        if self.static_coredevice_port is not None and probe["static_coredevice_reachable"]:
            self.tunnel_info = IosTunnelInfo(
                mode="static_coredevice_proxy",
                host=self.vpn_host,
                rsd_host=self.vpn_host,
                rsd_port=self.static_coredevice_port,
                backend=backend_name,
                hardware_verified=True,
            )
            return self.tunnel_info

        if self.pairing_store and self.pairing_store.remote_pairing_plist_path and backend_name == "pymobiledevice3":
            # Userspace TCP RemotePairing tunnel (no root privileges required on GitHub-hosted Ubuntu!).
            info = self._start_pymobiledevice3_userspace_tunnel(timeout_s=timeout_s)
            if info is not None:
                self.tunnel_info = info
                return info

        has_lockdown_record = bool(self.pairing_store and self.pairing_store.lockdown_plist_path)
        if probe["lockdown_reachable"] and has_lockdown_record:
            self.tunnel_info = IosTunnelInfo(
                mode="lockdown_tcp",
                host=self.vpn_host,
                lockdown_port=IOS_LOCKDOWN_PORT,
                backend=backend_name,
                hardware_verified=True,
            )
            return self.tunnel_info

        raise ConnectionError(
            f"Unable to reach iOS device {self.udid} at {self.vpn_host}:{IOS_LOCKDOWN_PORT}. "
            + classify_ios_remote_error("connection refused")["hint"]
        )

    def _start_pymobiledevice3_userspace_tunnel(self, *, timeout_s: float = 15.0) -> IosTunnelInfo | None:
        assert self.pairing_store is not None and self.pairing_store.remote_pairing_plist_path is not None
        # Probe RemotePairing control port first (TCP reachability only — authenticated RSD happens on connect)
        if self.probe_tcp(self.remote_pairing_port, timeout_s=min(4.0, timeout_s)):
            return IosTunnelInfo(
                mode="remotepairing_userspace_rsd",
                host=self.vpn_host,
                rsd_host=None,
                rsd_port=None,
                remote_pairing_port=self.remote_pairing_port,
                transport=self.transport,
                backend="pymobiledevice3",
                hardware_verified=False,
            )
        return None

    def _backend_target_args(self, backend_name: str) -> list[str]:
        if backend_name == "pymobiledevice3":
            if self.tunnel_info and self.tunnel_info.mode == "remotepairing_userspace_rsd":
                addr = f"[{self.vpn_host}]:{self.remote_pairing_port}" if ":" in self.vpn_host else f"{self.vpn_host}:{self.remote_pairing_port}"
                return ["--userspace", "--remotepairing-host", addr, "--udid", self.udid]
            if self.tunnel_info and self.tunnel_info.rsd_host and self.tunnel_info.rsd_port:
                return ["--rsd", self.tunnel_info.rsd_host, str(self.tunnel_info.rsd_port)]
            args = ["--udid", self.udid]
            if self.pairing_store and self.pairing_store.lockdown_plist_path:
                args.extend(["--pair-record", str(self.pairing_store.lockdown_plist_path)])
            return args
        if backend_name == "idevice":
            args = ["--udid", self.udid, "--host", self.vpn_host]
            if self.pairing_store and self.pairing_store.lockdown_plist_path:
                args.extend(["--pair-record", str(self.pairing_store.lockdown_plist_path)])
            return args
        return ["--udid", self.udid]

    def mount_ddi(self) -> dict[str, Any]:
        """Ensure Personalized Developer Disk Image (or iOS 26.4+ Cryptex) is mounted."""
        backend_name, bin_path = self.resolve_backend()
        if backend_name == "pymobiledevice3":
            argv = [bin_path, "mounter", "auto-mount", *self._backend_target_args(backend_name)]
        elif backend_name == "go-ios":
            argv = [bin_path, "image", "auto", *self._backend_target_args(backend_name)]
        else:
            argv = [bin_path, "mounter", "auto-mount", *self._backend_target_args(backend_name)]
        rc, out, err = self._run_cli(argv, timeout_s=60.0)
        if rc != 0:
            return {"ok": False, "backend": backend_name, "error": classify_ios_remote_error(err or out)}
        return {"ok": True, "backend": backend_name, "message": redact_remote_secrets(out.strip()[:300])}

    def install_ipa(self, ipa_path: str | Path) -> dict[str, Any]:
        """Validate and install a signed `.ipa` directly onto the remote physical iPhone."""
        meta = validate_ipa_archive(ipa_path)
        backend_name, bin_path = self.resolve_backend()
        if backend_name == "pymobiledevice3":
            argv = [bin_path, "apps", "install", *self._backend_target_args(backend_name), meta["path"]]
        elif backend_name == "go-ios":
            argv = [bin_path, "install", f"--path={meta['path']}", *self._backend_target_args(backend_name)]
        else:
            argv = [bin_path, "install", *self._backend_target_args(backend_name), meta["path"]]
        rc, out, err = self._run_cli(argv, timeout_s=180.0)
        if rc != 0:
            return {
                "ok": False,
                "backend": backend_name,
                "ipa": meta,
                "error": classify_ios_remote_error(err or out),
            }
        return {
            "ok": True,
            "backend": backend_name,
            "udid": self.udid,
            "bundle_id": meta["bundle_id"],
            "sha256": meta["sha256"],
            "message": redact_remote_secrets(out.strip()[:300]),
        }

    def launch_app(self, bundle_id: str, *, args: list[str] | None = None) -> dict[str, Any]:
        if not _BUNDLE_ID_RE.fullmatch(bundle_id or ""):
            raise ValueError(f"Invalid iOS bundle_id: {bundle_id!r}")
        backend_name, bin_path = self.resolve_backend()
        extra = [str(a) for a in (args or [])]
        if backend_name == "pymobiledevice3":
            argv = [bin_path, "developer", "dvt", "launch", *self._backend_target_args(backend_name), bundle_id, *extra]
        elif backend_name == "go-ios":
            argv = [bin_path, "launch", bundle_id, *self._backend_target_args(backend_name)]
        else:
            argv = [bin_path, "launch", *self._backend_target_args(backend_name), bundle_id, *extra]
        rc, out, err = self._run_cli(argv, timeout_s=30.0)
        if rc != 0:
            return {"ok": False, "backend": backend_name, "bundle_id": bundle_id, "error": classify_ios_remote_error(err or out)}
        return {"ok": True, "backend": backend_name, "bundle_id": bundle_id, "output": redact_remote_secrets(out.strip()[:300])}

    def terminate_app(self, bundle_id: str) -> dict[str, Any]:
        if not _BUNDLE_ID_RE.fullmatch(bundle_id or ""):
            raise ValueError(f"Invalid iOS bundle_id: {bundle_id!r}")
        backend_name, bin_path = self.resolve_backend()
        if backend_name == "pymobiledevice3":
            argv = [bin_path, "developer", "dvt", "pkill", *self._backend_target_args(backend_name), bundle_id]
        elif backend_name == "go-ios":
            argv = [bin_path, "kill", bundle_id, *self._backend_target_args(backend_name)]
        else:
            argv = [bin_path, "kill", *self._backend_target_args(backend_name), bundle_id]
        rc, out, err = self._run_cli(argv, timeout_s=20.0)
        if rc != 0:
            return {"ok": False, "backend": backend_name, "bundle_id": bundle_id, "error": classify_ios_remote_error(err or out)}
        return {"ok": True, "backend": backend_name, "bundle_id": bundle_id}

    def screenshot(self, output_path: str | Path) -> dict[str, Any]:
        dest = Path(output_path).resolve()
        backend_name, bin_path = self.resolve_backend()
        if backend_name == "pymobiledevice3":
            argv = [bin_path, "developer", "dvt", "screenshot", *self._backend_target_args(backend_name), str(dest)]
        elif backend_name == "go-ios":
            argv = [bin_path, "screenshot", f"--output={dest}", *self._backend_target_args(backend_name)]
        else:
            argv = [bin_path, "screenshot", *self._backend_target_args(backend_name), str(dest)]
        rc, out, err = self._run_cli(argv, timeout_s=25.0)
        if rc != 0 or not dest.is_file():
            return {"ok": False, "backend": backend_name, "error": classify_ios_remote_error(err or out)}
        return {"ok": True, "backend": backend_name, "path": str(dest), "bytes": dest.stat().st_size}

    def xctest_endpoint_url(self) -> str:
        """Return the XCTestClient-compatible URL targeting the physical iPhone over private VPN."""
        host = f"[{self.vpn_host}]" if ":" in self.vpn_host else self.vpn_host
        return f"http://{host}:{self.xctest_port}"

    def close(self) -> None:
        proc = self._tunnel_proc
        self._tunnel_proc = None
        if proc is not None and proc.poll() is None:
            with suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                    proc.wait(timeout=2)
        staged = self._staged_pmd3_rp_path
        self._staged_pmd3_rp_path = None
        if staged is not None and staged.is_file():
            _secure_wipe_file(staged)
        ctx = self._pmd3_home_ctx
        self._pmd3_home_ctx = None
        if ctx is not None:
            with suppress(Exception):
                ctx.__exit__(None, None, None)
        owned_dir = self._owned_pmd3_home_dir
        self._owned_pmd3_home_dir = None
        if owned_dir is not None and owned_dir.is_dir():
            for p in owned_dir.rglob("*"):
                if p.is_file():
                    _secure_wipe_file(p)
            shutil.rmtree(owned_dir, ignore_errors=True)

    def __enter__(self) -> "IosRemoteClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
