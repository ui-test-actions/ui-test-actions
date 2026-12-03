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
from contextlib import suppress
from dataclasses import dataclass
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
import time
from typing import Any
import zipfile

from remote_device import (
    REMOTE_BUNDLE_VERSION,
    _secure_wipe_file,
    is_private_or_vpn_host,
    redact_remote_secrets,
)


IOS_LOCKDOWN_PORT = 62078
DEFAULT_XCTEST_PORT = 8199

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
            if info_plists:
                with suppress(Exception):
                    parsed = plistlib.loads(zf.read(info_plists[0]))
                    if isinstance(parsed, dict):
                        bundle_id = parsed.get("CFBundleIdentifier")
            has_embedded_profile = any(
                re.fullmatch(r"Payload/[^/]+\.app/embedded\.mobileprovision", n) for n in names
            )
    except zipfile.BadZipFile:
        raise ValueError("IPA file is not a valid zip archive.") from None
    return {
        "path": str(path),
        "size_bytes": size,
        "sha256": sha256.hexdigest(),
        "bundle_id": bundle_id,
        "has_embedded_mobileprovision": has_embedded_profile,
    }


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
            raw_rp = Path(remote_pairing_plist_path).read_bytes()
            cls.validate_remote_pairing_plist(raw_rp)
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
            self.validate_remote_pairing_plist(raw_rp)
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
# 2. Pluggable Cross-Platform Direct Remote iOS Client
# ---------------------------------------------------------------------------

@dataclass
class IosTunnelInfo:
    mode: str  # "static_coredevice_proxy" | "userspace_rsd_tcp" | "lockdown_tcp"
    host: str
    rsd_host: str | None = None
    rsd_port: int | None = None
    lockdown_port: int = IOS_LOCKDOWN_PORT
    backend: str = "pymobiledevice3"
    hardware_verified: bool = False


class IosRemoteClient:
    """Controls a remote physical iOS device directly over VPN using portable pairing records.

    Backend priority (auto-selected or explicitly requested):
    1. `pymobiledevice3` (Python CLI — full lockdown, RemotePairing userspace TCP tunnel, DVT, DDI)
    2. `idevice` (`jkcoxson/idevice` Rust CLI — zero-root TCP RSD tunnel + CoreDeviceProxy)
    3. `go-ios` (`ios` Go CLI — Wi-Fi lockdownd / install / launch fallback)
    """

    SUPPORTED_BACKENDS = ("auto", "pymobiledevice3", "idevice", "go-ios")

    def __init__(
        self,
        *,
        udid: str,
        vpn_host: str,
        pairing_store: IosPairingRecordStore | None = None,
        backend: str = "auto",
        allow_non_private_host: bool = False,
        static_coredevice_port: int | None = None,
        xctest_port: int = DEFAULT_XCTEST_PORT,
        command_timeout_s: float = 45.0,
    ):
        self.udid = validate_udid(udid)
        self.vpn_host = (vpn_host or "").strip().strip("[]")
        if not self.vpn_host:
            raise ValueError("vpn_host is required for remote iOS connectivity.")
        if not allow_non_private_host and not is_private_or_vpn_host(self.vpn_host):
            raise ValueError(
                f"Refusing direct iOS control connection to public host {self.vpn_host!r}. "
                "Use Tailscale/WireGuard (100.64.0.0/10 or RFC1918) or the Architecture E local Mac connector."
            )
        if backend not in self.SUPPORTED_BACKENDS:
            raise ValueError(f"Unsupported iOS remote backend: {backend!r}")
        self.pairing_store = pairing_store
        self.requested_backend = backend
        self.static_coredevice_port = static_coredevice_port
        self.xctest_port = int(xctest_port)
        self.command_timeout_s = max(5.0, float(command_timeout_s))
        self.tunnel_info: IosTunnelInfo | None = None
        self._tunnel_proc: subprocess.Popen | None = None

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

    def _run_cli(self, argv: list[str], *, timeout_s: float | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s or self.command_timeout_s,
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

        if probe["lockdown_reachable"]:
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
        bin_path = shutil.which("pymobiledevice3")
        if not bin_path:
            return None
        argv = [
            bin_path,
            "remote",
            "start-tunnel",
            "--protocol",
            "tcp",
            "--udid",
            self.udid,
            "--host",
            self.vpn_host,
            "--pair-record",
            str(self.pairing_store.remote_pairing_plist_path),
        ]
        try:
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            return None
        self._tunnel_proc = proc
        deadline = time.monotonic() + timeout_s
        rsd_host: str | None = None
        rsd_port: int | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                time.sleep(0.05)
                continue
            m = re.search(r"--rsd\s+([^\s]+)\s+(\d+)", line)
            if m:
                rsd_host = m.group(1)
                rsd_port = int(m.group(2))
                return IosTunnelInfo(
                    mode="userspace_rsd_tcp",
                    host=self.vpn_host,
                    rsd_host=rsd_host,
                    rsd_port=rsd_port,
                    backend="pymobiledevice3",
                    hardware_verified=True,
                )
        self.close()
        return None

    def _backend_target_args(self, backend_name: str) -> list[str]:
        if backend_name == "pymobiledevice3":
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

    def __enter__(self) -> "IosRemoteClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
