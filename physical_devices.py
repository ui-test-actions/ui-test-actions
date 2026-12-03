"""Physical Android & iOS device discovery, diagnostics, wireless pairing, and lifecycle helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import re
import socket
import struct
import subprocess
import tempfile
import time


_EMULATOR_HARDWARE = frozenset({"ranchu", "goldfish", "cutf_cvm", "vbox86"})
_DEVICECTL_MIN_TIMEOUT = 5


def _run_cmd(*args, timeout=15, stdin=None):
    completed = subprocess.run(
        args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False
    )
    return completed.returncode, completed.stdout, completed.stderr


# ---------------------------------------------------------------------------
# Android Physical & Emulator Discovery, Wireless & Failure Diagnostics
# ---------------------------------------------------------------------------

def classify_adb_error(stderr_text: str) -> dict:
    """Classify ADB stderr into actionable structured reason + host-refusal dispatch safety."""
    low = (stderr_text or "").lower()
    if "device unauthorized" in low or "device still authorizing" in low or "adb_vendor_keys" in low:
        return {
            "code": "device_unauthorized", "retriable": False, "dispatched": "no",
            "hint": "Accept the USB Debugging authorization dialog on the Android device screen.",
        }
    if "device offline" in low:
        return {
            "code": "device_offline", "retriable": True, "dispatched": "no",
            "hint": "Wait a few seconds or run `adb reconnect` / toggle USB debugging.",
        }
    if re.search(r"device (?:'[^']*' )?not found", low):
        return {
            "code": "device_not_found", "retriable": True, "dispatched": "no",
            "hint": "Reconnect the device over USB or Wi-Fi (`adb connect <ip>:<port>`).",
        }
    if "more than one" in low:
        return {
            "code": "ambiguous_device", "retriable": False, "dispatched": "no",
            "hint": "Specify an explicit device serial via `device` input or `--device`.",
        }
    if "transport error" in low or "connection reset" in low or "broken pipe" in low or "protocol fault" in low:
        return {
            "code": "connection_dropped", "retriable": True, "dispatched": "unknown",
            "hint": "USB or wireless ADB transport dropped; verify cable/network and reconnect.",
        }
    if "install_failed_user_restricted" in low or "securityexception" in low:
        return {
            "code": "oem_install_restricted", "retriable": False, "dispatched": "no",
            "hint": "Enable 'Install via USB' / 'USB Debugging (Security Settings)' in OEM Developer Options.",
        }
    return {"code": "adb_error", "retriable": False, "dispatched": "unknown", "hint": stderr_text.strip()[:300]}


def _parse_adb_tcp_endpoint(address: str) -> tuple[str, int] | None:
    """Parse IPv4:port, [IPv6]:port, or hostname:port ADB TCP serial/address."""
    raw = (address or "").strip()
    if not raw or " " in raw:
        return None
    if raw.startswith("["):
        m = re.fullmatch(r"\[([0-9A-Fa-f:]+)\]:(\d{1,5})", raw)
        if not m:
            return None
        host, port_s = m.group(1), m.group(2)
    else:
        if raw.count(":") != 1:
            return None
        host, port_s = raw.split(":", 1)
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?", host):
            return None
    if not port_s.isdigit():
        return None
    port = int(port_s)
    if not (1 <= port <= 65535):
        return None
    return host, port


def parse_adb_devices_long(output: str) -> list[dict]:
    """Parse `adb devices -l` preserving ready, unauthorized, offline, and recovery states."""
    devices = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices") or line.startswith("* "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v.replace("_", " ")
        tcp = _parse_adb_tcp_endpoint(serial)
        is_tcp = tcp is not None or "._adb-tls-" in serial
        is_loopback = tcp is not None and tcp[0].lower() in ("127.0.0.1", "::1", "localhost")
        transport = "loopback" if is_loopback else (
            "wireless" if is_tcp else ("emulator" if serial.startswith("emulator-") else "usb")
        )
        entry = {
            "platform": "android",
            "id": serial,
            "state": state,
            "ready": state == "device",
            "transport": transport,
            "model": meta.get("model", ""),
            "product": meta.get("product", ""),
            "device_codename": meta.get("device", ""),
            "transport_id": meta.get("transport_id", ""),
        }
        if state == "unauthorized":
            entry["hint"] = "Unlock the device and accept the USB Debugging RSA fingerprint prompt."
        elif state == "offline":
            entry["hint"] = "Device is offline; reconnect cable or run `adb reconnect`."
        devices.append(entry)
    return devices


def _probe_android_device(adb_bin: str, entry: dict) -> dict:
    """Batch-read key properties via getprop to accurately distinguish physical vs emulator hardware."""
    serial = entry["id"]
    if not entry["ready"]:
        entry["form_factor_hardware"] = "emulator" if serial.startswith("emulator-") else "unknown"
        return entry
    props_list = (
        "ro.kernel.qemu", "ro.boot.qemu", "ro.hardware", "ro.product.model",
        "ro.build.version.release", "ro.build.version.sdk", "ro.boot.qemu.avd_name",
        "persist.sys.avd_name", "ro.build.characteristics", "sys.boot_completed",
    )
    script = "; ".join(f'echo "{p}=$(getprop {p})"' for p in props_list)
    rc, out, _ = _run_cmd(adb_bin, "-s", serial, "shell", script, timeout=6)
    props = {}
    if rc == 0:
        for line in out.decode("utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                props[k.strip()] = v.strip()
    is_emu = (
        serial.startswith("emulator-")
        or props.get("ro.kernel.qemu") == "1"
        or props.get("ro.boot.qemu") == "1"
        or props.get("ro.hardware", "").lower() in _EMULATOR_HARDWARE
        or bool(props.get("ro.boot.qemu.avd_name") or props.get("persist.sys.avd_name"))
    )
    entry["form_factor_hardware"] = "emulator" if is_emu else "physical"
    if props.get("ro.product.model"):
        entry["model"] = props["ro.product.model"]
    if props.get("ro.build.version.release"):
        entry["os_version"] = props["ro.build.version.release"]
    if props.get("ro.build.version.sdk", "").isdigit():
        entry["api_level"] = int(props["ro.build.version.sdk"])
    avd = props.get("ro.boot.qemu.avd_name") or props.get("persist.sys.avd_name")
    if avd:
        entry["avd_name"] = avd
    entry["boot_completed"] = props.get("sys.boot_completed") == "1"
    chars = props.get("ro.build.characteristics", "").lower()
    entry["is_tablet_build"] = "tablet" in chars
    return entry


def discover_android_devices(adb_bin: str = "adb", *, probe: bool = True) -> list[dict]:
    """List all connected Android physical devices and emulators (USB & wireless)."""
    try:
        rc, out, _ = _run_cmd(adb_bin, "devices", "-l", timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    if rc != 0:
        return []
    entries = parse_adb_devices_long(out.decode("utf-8", errors="replace"))
    if not probe or not entries:
        return entries
    with ThreadPoolExecutor(max_workers=min(4, len(entries))) as pool:
        return list(pool.map(lambda e: _probe_android_device(adb_bin, e), entries))


def android_wireless_connect(address: str, *, adb_bin: str = "adb") -> dict:
    """Connect to an Android physical device over Wi-Fi (`host:port` or `[ipv6]:port`)."""
    if _parse_adb_tcp_endpoint(address) is None:
        raise ValueError("Invalid Android wireless address.")
    rc, out, err = _run_cmd(adb_bin, "connect", address.strip(), timeout=15)
    text = (out + err).decode("utf-8", errors="replace").strip()
    ok = rc == 0 and ("connected to" in text.lower() or "already connected" in text.lower())
    return {"ok": ok, "address": address.strip(), "message": text}


def android_wireless_pair(address: str, pairing_code: str, *, adb_bin: str = "adb") -> dict:
    """Pair an Android 11+ physical device via wireless debugging pairing code."""
    if _parse_adb_tcp_endpoint(address) is None:
        raise ValueError("Invalid Android pairing address.")
    if not re.fullmatch(r"\d{6}", str(pairing_code or "").strip()):
        raise ValueError("Android wireless pairing code must be a 6-digit PIN.")
    rc, out, err = _run_cmd(adb_bin, "pair", address.strip(), str(pairing_code).strip(), timeout=20)
    text = (out + err).decode("utf-8", errors="replace").strip()
    ok = rc == 0 and "successfully paired" in text.lower()
    return {"ok": ok, "address": address.strip(), "message": text}


def android_reconnect(serial: str, *, adb_bin: str = "adb") -> dict:
    """Recover an offline/dropped Android USB or wireless device connection."""
    rc, out, err = _run_cmd(adb_bin, "-s", serial, "reconnect", timeout=12)
    text = (out + err).decode("utf-8", errors="replace").strip()
    return {"ok": rc == 0, "serial": serial, "message": text}


# ---------------------------------------------------------------------------
# iOS Physical (CoreDevice `devicectl` + `xctrace`) & Simulator Discovery
# ---------------------------------------------------------------------------

def parse_devicectl_devices_json(payload: dict) -> list[dict]:
    """Parse `xcrun devicectl list devices --json-output` into normalized physical iOS descriptors."""
    devices = []
    raw_list = (payload.get("result") or {}).get("devices") or []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        hw = item.get("hardwareProperties") or {}
        dp = item.get("deviceProperties") or {}
        cp = item.get("connectionProperties") or {}
        plat = str(hw.get("platform") or "").lower()
        if plat and plat not in ("ios", "ipados"):
            continue
        udid = hw.get("udid") or item.get("identifier") or ""
        if not udid:
            continue
        tunnel_state = str(cp.get("tunnelState") or "unknown").lower()
        transport_type = str(cp.get("transportType") or "").lower()
        if "localnetwork" in transport_type or "wifi" in transport_type:
            transport = "wireless"
        elif "wired" in transport_type or "usb" in transport_type:
            transport = "usb"
        else:
            transport = "wireless" if cp.get("tunnelIPAddress") else "usb"
        devices.append({
            "platform": "ios",
            "id": udid,
            "coredevice_id": item.get("identifier"),
            "name": dp.get("name") or item.get("name") or hw.get("marketingName") or "iOS Device",
            "model": hw.get("marketingName") or hw.get("productType") or dp.get("productType") or "",
            "os_version": dp.get("osVersionNumber") or "",
            "form_factor_hardware": "physical",
            "transport": transport,
            "tunnel_state": tunnel_state,
            "tunnel_ip": cp.get("tunnelIPAddress"),
            "pairing_state": cp.get("pairingState"),
            "developer_mode_status": dp.get("developerModeStatus"),
            "ddi_services_available": dp.get("ddiServicesAvailable"),
            "ready": tunnel_state != "unavailable",
            "backend": "devicectl",
        })
    return devices


def parse_xctrace_devices(output: str) -> list[dict]:
    """Parse `xcrun xctrace list devices` `== Devices ==` section as fallback for iOS < 17."""
    devices = []
    in_devices = False
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if line == "== Devices ==":
            in_devices = True
            continue
        if line.startswith("== "):
            in_devices = False
            continue
        if not in_devices or not line:
            continue
        m = re.match(r"^(?P<name>.+?)\s+\((?P<os>[^)]+)\)\s+\((?P<udid>[0-9A-Fa-f-]{16,})\)$", line)
        if not m:
            continue
        name = m.group("name").strip()
        if "mac" in name.lower() and "iphone" not in name.lower() and "ipad" not in name.lower():
            continue
        devices.append({
            "platform": "ios",
            "id": m.group("udid"),
            "name": name,
            "model": name,
            "os_version": m.group("os").strip(),
            "form_factor_hardware": "physical",
            "transport": "usb",
            "ready": True,
            "backend": "xctrace",
        })
    return devices


def parse_devicectl_device_details(payload: dict) -> dict:
    """Parse `devicectl device info details` handling both result.* and result.device.* schemas."""
    result = payload.get("result") or {}
    nested = result.get("device") if isinstance(result.get("device"), dict) else {}
    dp = {**(nested.get("deviceProperties") or {}), **(result.get("deviceProperties") or {})}
    cp = {**(nested.get("connectionProperties") or {}), **(result.get("connectionProperties") or {})}
    hw = {**(nested.get("hardwareProperties") or {}), **(result.get("hardwareProperties") or {})}
    dev_mode = str(dp.get("developerModeStatus") or "unknown").lower()
    tunnel_state = str(cp.get("tunnelState") or "unknown").lower()
    boot_state = str(dp.get("bootState") or "unknown").lower()
    ddi = dp.get("ddiServicesAvailable")
    # Per CoreDevice readiness invariant: ONLY fail pre-build when developerModeStatus == 'disabled'.
    # Do NOT fail pre-build on ddiServicesAvailable == False (mounted on demand on iOS 17+).
    blocked_reason = None
    hint = None
    if dev_mode == "disabled":
        blocked_reason = "developer_mode_disabled"
        hint = "Enable Settings -> Privacy & Security -> Developer Mode on the iOS device and restart it."
    elif str(cp.get("pairingState") or "").lower() in ("unpaired", "notpaired"):
        blocked_reason = "device_unpaired"
        hint = "Unlock the iOS device, tap 'Trust This Computer', and confirm pairing in Xcode."
    return {
        "outcome": (payload.get("info") or {}).get("outcome", "unknown"),
        "udid": hw.get("udid") or result.get("identifier") or nested.get("identifier"),
        "model": hw.get("marketingName") or hw.get("productType") or "",
        "os_version": dp.get("osVersionNumber") or "",
        "developer_mode_status": dev_mode,
        "ddi_services_available": ddi if (tunnel_state == "connected" and boot_state == "booted") else None,
        "tunnel_state": tunnel_state,
        "tunnel_ip": cp.get("tunnelIPAddress"),
        "boot_state": boot_state,
        "pairing_state": cp.get("pairingState"),
        "ready_for_build": blocked_reason is None,
        "blocked_reason": blocked_reason,
        "hint": hint,
    }


def probe_ios_physical_device(udid: str, *, timeout: int = 10) -> dict:
    """Query CoreDevice readiness details via `xcrun devicectl device info details --json-output`."""
    if platform.system() != "Darwin":
        return {"outcome": "unsupported", "ready_for_build": False, "blocked_reason": "requires_macos"}
    cli_timeout = max(_DEVICECTL_MIN_TIMEOUT, int(timeout))
    with tempfile.NamedTemporaryFile(prefix="uita-devicectl-", suffix=".json", delete=False) as tf:
        out_path = Path(tf.name)
    try:
        rc, _, err = _run_cmd(
            "xcrun", "devicectl", "device", "info", "details",
            "--device", udid, "--timeout", str(cli_timeout), "--json-output", str(out_path),
            timeout=cli_timeout + 6,
        )
        if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            return parse_devicectl_device_details(json.loads(out_path.read_text(encoding="utf-8")))
        return {
            "outcome": "error", "ready_for_build": False, "blocked_reason": "devicectl_failed",
            "hint": err.decode("utf-8", errors="replace").strip()[:300],
        }
    finally:
        out_path.unlink(missing_ok=True)


def discover_ios_devices(*, include_simulators: bool = True) -> list[dict]:
    """Discover physical iOS devices (devicectl + xctrace) and optionally booted Simulators."""
    if platform.system() != "Darwin":
        return []
    merged: dict[str, dict] = {}
    # 1. CoreDevice devicectl (Xcode 15+ primary)
    with tempfile.NamedTemporaryFile(prefix="uita-dc-list-", suffix=".json", delete=False) as tf:
        out_path = Path(tf.name)
    try:
        rc, _, _ = _run_cmd("xcrun", "devicectl", "list", "devices", "--json-output", str(out_path), timeout=10)
        if rc == 0 and out_path.is_file() and out_path.stat().st_size > 0:
            for dev in parse_devicectl_devices_json(json.loads(out_path.read_text(encoding="utf-8"))):
                merged[dev["id"].upper()] = dev
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    finally:
        out_path.unlink(missing_ok=True)

    # 2. xctrace fallback (iOS < 17 / older Xcode)
    try:
        rc, out, _ = _run_cmd("xcrun", "xctrace", "list", "devices", timeout=10)
        if rc == 0:
            for dev in parse_xctrace_devices(out.decode("utf-8", errors="replace")):
                merged.setdefault(dev["id"].upper(), dev)
    except (OSError, subprocess.SubprocessError):
        pass

    # 3. Booted iOS Simulators
    if include_simulators:
        try:
            rc, out, _ = _run_cmd("xcrun", "simctl", "list", "devices", "booted", "-j", timeout=15)
            if rc == 0:
                data = json.loads(out)
                for runtime, devs in (data.get("devices") or {}).items():
                    if ".iOS-" not in runtime:
                        continue
                    ver = runtime.split(".iOS-")[-1].replace("-", ".")
                    for d in devs:
                        if d.get("state") == "Booted":
                            udid = d["udid"]
                            merged[udid.upper()] = {
                                "platform": "ios",
                                "id": udid,
                                "name": d.get("name", "iOS Simulator"),
                                "model": d.get("name", "iOS Simulator"),
                                "os_version": ver,
                                "form_factor_hardware": "simulator",
                                "transport": "simulator",
                                "ready": True,
                                "backend": "simctl",
                            }
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    return list(merged.values())


def discover_all_devices(*, platform_filter: str | None = None, probe: bool = True) -> list[dict]:
    """Unified cross-platform device inventory distinguishing physical, emulator, and simulator."""
    out = []
    if platform_filter in (None, "android"):
        out.extend(discover_android_devices(probe=probe))
    if platform_filter in (None, "ios"):
        out.extend(discover_ios_devices(include_simulators=True))
    return out


def select_device_strict(devices: list[dict], requested_id: str | None = None) -> dict:
    """Fail-closed device selector supporting explicit ID, single ready device, or clear ambiguity error."""
    if requested_id:
        for d in devices:
            if d["id"].lower() == requested_id.lower() or str(d.get("coredevice_id") or "").lower() == requested_id.lower():
                if not d.get("ready"):
                    raise RuntimeError(f"Device '{requested_id}' is not ready (state={d.get('state') or d.get('tunnel_state')}): {d.get('hint', '')}")
                return d
        raise LookupError(f"Requested device '{requested_id}' not found among {len(devices)} discovered devices.")
    ready = [d for d in devices if d.get("ready")]
    if len(ready) == 1:
        return ready[0]
    if not ready:
        raise LookupError("No ready devices found.")
    candidates = ", ".join(f"{d['id']} ({d.get('form_factor_hardware')}/{d.get('model') or d.get('name')})" for d in ready)
    raise ValueError(f"Multiple ready devices found ({candidates}); specify an explicit device ID.")


# ---------------------------------------------------------------------------
# iOS Physical Device App Lifecycle via `xcrun devicectl`
# ---------------------------------------------------------------------------

def ios_physical_install(udid: str, app_path: str) -> dict:
    rc, out, err = _run_cmd("xcrun", "devicectl", "device", "install", "app", "--device", udid, app_path, timeout=120)
    if rc != 0:
        raise RuntimeError(f"devicectl install failed: {err.decode('utf-8', errors='replace').strip()}")
    return {"udid": udid, "installed": True}


def ios_physical_uninstall(udid: str, bundle_id: str) -> dict:
    rc, _, err = _run_cmd("xcrun", "devicectl", "device", "uninstall", "app", "--device", udid, bundle_id, timeout=30)
    err_s = err.decode("utf-8", errors="replace").lower()
    if rc != 0 and not any(tok in err_s for tok in ("not installed", "not found", "no such")):
        raise RuntimeError(f"devicectl uninstall failed: {err_s.strip()}")
    return {"udid": udid, "uninstalled": True}


def ios_physical_launch(udid: str, bundle_id: str, *, payload_url: str | None = None, launch_args: list[str] | None = None) -> dict:
    """Launch an app on a physical iOS device with strict devicectl flag ordering."""
    cmd = ["xcrun", "devicectl", "device", "process", "launch", "--device", udid]
    if payload_url:
        # Critical devicectl invariant: --payload-url MUST precede <bundle_id>
        cmd.extend(("--payload-url", payload_url))
    cmd.append(bundle_id)
    if launch_args:
        cmd.append("--")
        cmd.extend(launch_args)
    rc, out, err = _run_cmd(*cmd, timeout=30)
    if rc != 0:
        raise RuntimeError(f"devicectl launch failed: {err.decode('utf-8', errors='replace').strip()}")
    return {"udid": udid, "id": bundle_id, "launched": True}


def ios_physical_terminate(udid: str, bundle_id: str) -> dict:
    """Resolve running main app PID via devicectl info apps + info processes and terminate it."""
    with tempfile.TemporaryDirectory(prefix="uita-dc-term-") as td:
        apps_json = Path(td) / "apps.json"
        procs_json = Path(td) / "procs.json"
        rc1, _, _ = _run_cmd(
            "xcrun", "devicectl", "device", "info", "apps", "--device", udid,
            "--include-all-apps", "--json-output", str(apps_json), timeout=20,
        )
        rc2, _, _ = _run_cmd(
            "xcrun", "devicectl", "device", "info", "processes", "--device", udid,
            "--json-output", str(procs_json), timeout=20,
        )
        if rc1 != 0 or rc2 != 0:
            return {"id": bundle_id, "terminated": False, "pid": None}
        apps = (json.loads(apps_json.read_text()).get("result") or {}).get("apps") or []
        app_entry = next((a for a in apps if a.get("bundleIdentifier") == bundle_id), None)
        app_url = (app_entry or {}).get("url") or ""
        procs = (json.loads(procs_json.read_text()).get("result") or {}).get("runningProcesses") or []
        matches = [
            p for p in procs
            if app_url and str(p.get("executable") or "").startswith(app_url.rstrip("/") + "/")
        ]
        if not matches:
            return {"id": bundle_id, "terminated": True, "previous_pid": None}
        # Shallowest executable path targets main app binary rather than .appex extensions
        matches.sort(key=lambda p: str(p.get("executable") or "").count("/"))
        pid = matches[0].get("processIdentifier")
        if pid is None:
            return {"id": bundle_id, "terminated": False, "previous_pid": None}
        rc3, _, err3 = _run_cmd(
            "xcrun", "devicectl", "device", "process", "terminate",
            "--device", udid, "--pid", str(pid), "--kill", timeout=15,
        )
        if rc3 != 0:
            return {
                "id": bundle_id,
                "terminated": False,
                "previous_pid": pid,
                "error": err3.decode("utf-8", errors="replace").strip()[:300],
            }
        return {"id": bundle_id, "terminated": True, "previous_pid": pid}


def ios_physical_screenshot(udid: str) -> bytes:
    """Capture a PNG screenshot from a physical iOS device via `xcrun devicectl device capture screenshot`."""
    with tempfile.TemporaryDirectory(prefix="uita-dc-shot-") as td:
        out_png = Path(td) / "screen.png"
        rc, _, err = _run_cmd(
            "xcrun", "devicectl", "device", "capture", "screenshot",
            "--device", udid, "--destination", str(out_png), timeout=25,
        )
        if rc != 0 or not out_png.is_file():
            raise RuntimeError(f"devicectl screenshot failed: {err.decode('utf-8', errors='replace').strip()}")
        return out_png.read_bytes()


def check_usbmuxd_available() -> bool:
    """Check whether macOS/Linux usbmuxd Unix socket is reachable for low-latency USB forwarding."""
    return Path("/var/run/usbmuxd").exists()


def ios_signing_readiness() -> dict:
    """Inspect environment signing variables for physical iOS runner/WDA deployment."""
    team = os.environ.get("UI_TEST_IOS_DEVELOPMENT_TEAM") or os.environ.get("DEVELOPMENT_TEAM") or ""
    identity = os.environ.get("UI_TEST_IOS_SIGNING_IDENTITY") or os.environ.get("CODE_SIGN_IDENTITY") or ""
    profile = os.environ.get("UI_TEST_IOS_PROVISIONING_PROFILE") or os.environ.get("PROVISIONING_PROFILE_SPECIFIER") or ""
    return {
        "configured": bool(team),
        "development_team": bool(team),
        "code_sign_identity": identity or "Apple Development",
        "provisioning_profile_configured": bool(profile),
    }
