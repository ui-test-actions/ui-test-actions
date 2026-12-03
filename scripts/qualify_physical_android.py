#!/usr/bin/env python3
"""Automated 12-point Physical Android PC-Free Qualification Runner.

Supports BOTH direct modes with zero intermediary MacBook running:
  1. `vpn-direct`   — GitHub Actions runner connects directly over Tailscale/WireGuard to `<ip>:<port>`.
  2. `phone-relay`  — Runner starts `RemoteAdbRelayBroker` + Cloudflare Quick Tunnel (`wss://`),
                      prints a `uita://connect?...` deep link (with short-lived token + 6-digit code),
                      waits for the user to approve in `uita-phone-relay` on their phone, and connects
                      `adb` to `127.0.0.1:<broker_adb_port>` with ZERO VPN on the phone!

Explicitly rejects Android emulators (`form_factor_hardware != "physical"`).
Verifies all 12 qualification criteria and writes a sanitized JSON report + PNG screenshots.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from automation import Automation
from mobile_driver import MobileDriver
from physical_devices import discover_android_devices
from remote_device import (
    AdbCredentialStore,
    DirectVpnAndroidConnector,
    RelaySessionPolicy,
    RemoteAdbRelayBroker,
    redact_remote_secrets,
)


APP_PKG = "dev.uitest.fixture"
APP_ACTIVITY = "dev.uitest.fixture/.MainActivity"


class _QualificationSession:
    """Minimal live session wrapper for running `Automation` directly against a physical Android target."""

    def __init__(self, driver: MobileDriver, size: tuple[int, int]):
        self.target = "android"
        self.size = size
        self.deadline = time.monotonic() + 1200.0
        self.stopped = False
        self.isolated_device_key = None
        self.metadata: dict[str, Any] = {}
        self._driver = driver

    def is_live(self) -> bool:
        return not self.stopped

    def capture(self) -> bytes:
        res = self._driver.screenshot()
        return res


def _run_adb(adb_bin: str, env: dict[str, str], *args: str, timeout: float = 30.0) -> tuple[int, bytes, bytes]:
    proc = subprocess.run(
        [adb_bin, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _parse_version_code(dumpsys_text: str) -> int | None:
    m = re.search(r"versionCode=(\d+)", dumpsys_text)
    return int(m.group(1)) if m else None


def _start_cloudflared_quick_tunnel(local_port: int, timeout_s: float = 45.0) -> tuple[subprocess.Popen, str]:
    cf = shutil.which("cloudflared")
    if not cf:
        raise RuntimeError("`cloudflared` is required for `phone-relay` mode on GitHub-hosted runners.")
    proc = subprocess.Popen(
        [cf, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{local_port}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    url_re = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
    deadline = time.monotonic() + timeout_s
    lines: list[str] = []
    assert proc.stdout is not None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        line = proc.stdout.readline()
        if not line:
            time.sleep(0.05)
            continue
        lines.append(line.strip())
        m = url_re.search(line)
        if m:
            return proc, m.group(0)
    proc.terminate()
    raise RuntimeError("Cloudflare Quick Tunnel did not publish a URL in time: " + " | ".join(lines[-5:]))


class _RelayBackgroundRunner:
    """Runs `RemoteAdbRelayBroker` on a dedicated asyncio thread alongside synchronous ADB qualification."""

    def __init__(self, *, ttl_s: float = 900.0, require_code: bool = True):
        self.policy = RelaySessionPolicy(ttl_seconds=ttl_s, require_approval_code=require_code)
        self.broker = RemoteAdbRelayBroker(self.policy)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._started: dict[str, Any] = {}
        self._cf_proc: subprocess.Popen | None = None
        self.public_https_url: str = ""
        self.deep_link: str = ""

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def start(self) -> dict[str, Any]:
        self._thread.start()
        fut = asyncio.run_coroutine_threadsafe(self.broker.start(), self._loop)
        self._started = fut.result(timeout=10.0)
        self._cf_proc, self.public_https_url = _start_cloudflared_quick_tunnel(self.broker.ws_port)
        wss_url = self.public_https_url.replace("https://", "wss://") + "/uita-relay"
        self.deep_link = self.policy.deep_link(wss_url)
        return {
            **self._started,
            "public_wss_url": wss_url,
            "approval_code": self.policy.approval_code,
            "deep_link": self.deep_link,
        }

    def wait_for_peer(self, timeout_s: float = 300.0) -> dict[str, Any]:
        fut = asyncio.run_coroutine_threadsafe(self.broker.wait_for_peer(timeout=timeout_s), self._loop)
        return fut.result(timeout=timeout_s + 5.0)

    def revoke_and_stop(self, reason: str = "qualification_complete") -> dict[str, Any]:
        stats_before = self.broker.stats
        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(self.broker.revoke(reason), self._loop).result(timeout=5.0)
        with suppress(Exception):
            asyncio.run_coroutine_threadsafe(self.broker.stop(), self._loop).result(timeout=5.0)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=3.0)
        if self._cf_proc is not None and self._cf_proc.poll() is None:
            self._cf_proc.terminate()
            with suppress(Exception):
                self._cf_proc.wait(timeout=3.0)
        return {**stats_before, "revoked_final": self.broker.is_revoked}


def run_qualification(args: argparse.Namespace) -> dict[str, Any]:
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    adb_bin = shutil.which("adb")
    if not adb_bin:
        raise RuntimeError("`adb` not found in PATH.")

    report: dict[str, Any] = {
        "mode": args.mode,
        "started_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "checks": {},
        "ok": False,
    }

    bundle = os.environ.get(args.bundle_env, "").strip()
    if not bundle:
        raise RuntimeError(f"Missing required GitHub Environment Secret `{args.bundle_env}`.")

    relay: _RelayBackgroundRunner | None = None
    driver: MobileDriver | None = None
    connector: DirectVpnAndroidConnector | None = None

    with AdbCredentialStore() as cred_store:
        cred_meta = cred_store.restore_bundle(bundle)
        env = cred_store.adb_env()
        # Propagate ADB_VENDOR_KEYS / ANDROID_USER_HOME into current process so MobileDriver & physical_devices use it.
        os.environ["ADB_VENDOR_KEYS"] = env["ADB_VENDOR_KEYS"]
        os.environ["ANDROID_USER_HOME"] = env["ANDROID_USER_HOME"]
        report["credential_fingerprint_sha256"] = cred_meta["fingerprint_sha256"]

        try:
            # --- 0. Establish transport ---
            if args.mode == "phone-relay":
                relay = _RelayBackgroundRunner(ttl_s=args.relay_ttl, require_code=True)
                info = relay.start()
                print("\n=====================================================================", flush=True)
                print("ACTION REQUIRED ON ANDROID PHONE (uita-phone-relay):", flush=True)
                print(f"  Runner WSS URL : {info['public_wss_url']}", flush=True)
                print(f"  Approval Code  : {info['approval_code']}", flush=True)
                print("  (Session token is masked in GitHub Actions logs; open the workflow", flush=True)
                print("   summary or use the one-time deep link printed if not masked.)", flush=True)
                # Note: print deep link using non-secret session token? Token IS ephemeral 15-min single-use
                # and requires the 6-digit approval code + dedicated CI ADB RSA keypair!
                print(f"  Invite Link    : {info['deep_link']}", flush=True)
                print("Waiting up to", int(args.relay_wait_seconds), "seconds for you to tap 'Approve & Connect'...", flush=True)
                print("=====================================================================\n", flush=True)
                peer = relay.wait_for_peer(timeout_s=args.relay_wait_seconds)
                report["relay_peer"] = peer
                endpoint = info["adb_serial"]
            else:
                endpoint = args.endpoint.strip()
                if not endpoint:
                    raise ValueError("--endpoint <tailscale-ip>:<port> is required for vpn-direct mode.")

            # --- 1. Direct runner-side ADB authentication without a new pairing prompt ---
            connector = DirectVpnAndroidConnector(
                endpoint,
                adb_bin=adb_bin,
                credential_store=cred_store,
                connect_timeout_s=20.0,
                max_retries=4,
                retry_backoff_s=2.0,
            )
            conn_res = connector.connect(restart_server=True)
            report["checks"]["1_direct_adb_auth"] = conn_res
            if not conn_res.get("ok"):
                raise RuntimeError(f"Direct ADB auth failed: {conn_res}")
            serial = connector.serial

            # --- 2. Device discovery & strict physical hardware assertion (NO EMULATORS) ---
            devices = discover_android_devices(adb_bin=adb_bin, probe=True)
            target_dev = next((d for d in devices if d["id"] == serial), None)
            if not target_dev or not target_dev.get("ready"):
                raise RuntimeError(f"Connected serial {serial} not found ready in discovery: {devices}")
            if target_dev.get("form_factor_hardware") != "physical":
                raise RuntimeError(
                    f"REFUSED: Target {serial} reported form_factor_hardware={target_dev.get('form_factor_hardware')!r}. "
                    "Physical hardware is required; emulators are rejected."
                )
            report["checks"]["2_device_discovery"] = {"ok": True, "device": target_dev}

            # --- 3. APK v1 install & v2 in-place update ---
            with suppress(Exception):
                _run_adb(adb_bin, env, "-s", serial, "uninstall", APP_PKG, timeout=20.0)
            rc_i1, out_i1, err_i1 = _run_adb(adb_bin, env, "-s", serial, "install", "-r", args.apk_v1, timeout=90.0)
            if rc_i1 != 0:
                raise RuntimeError(f"APK v1 install failed: {(out_i1 + err_i1).decode(errors='replace')}")
            _, dump1, _ = _run_adb(adb_bin, env, "-s", serial, "shell", "dumpsys", "package", APP_PKG, timeout=15.0)
            vc1 = _parse_version_code(dump1.decode(errors="replace"))

            rc_i2, out_i2, err_i2 = _run_adb(adb_bin, env, "-s", serial, "install", "-r", args.apk_v2, timeout=90.0)
            if rc_i2 != 0:
                raise RuntimeError(f"APK v2 update failed: {(out_i2 + err_i2).decode(errors='replace')}")
            _, dump2, _ = _run_adb(adb_bin, env, "-s", serial, "shell", "dumpsys", "package", APP_PKG, timeout=15.0)
            vc2 = _parse_version_code(dump2.decode(errors="replace"))
            if vc1 != 1 or vc2 != 2:
                raise RuntimeError(f"APK versionCode update mismatch: v1={vc1}, v2={vc2}")
            report["checks"]["3_apk_install_and_update"] = {"ok": True, "v1_version_code": vc1, "v2_version_code": vc2}

            # --- 4. Application launch ---
            # Wake & unlock guard: turn screen on if dimmed (does not bypass secure PIN; phone should be unlocked)
            _run_adb(adb_bin, env, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP", timeout=8.0)
            rc_l, out_l, err_l = _run_adb(adb_bin, env, "-s", serial, "shell", "am", "start", "-W", "-n", APP_ACTIVITY, timeout=20.0)
            if rc_l != 0:
                raise RuntimeError(f"App launch failed: {(out_l + err_l).decode(errors='replace')}")
            time.sleep(1.5)
            report["checks"]["4_app_launch"] = {"ok": True, "package": APP_PKG}

            # --- 5. Logcat capture ---
            rc_log, out_log, _ = _run_adb(adb_bin, env, "-s", serial, "logcat", "-d", "-t", "50", timeout=15.0)
            log_lines = out_log.decode("utf-8", errors="replace").splitlines()
            if rc_log != 0 or not log_lines:
                raise RuntimeError("Logcat capture returned empty output.")
            (out_dir / "logcat-tail.txt").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            report["checks"]["5_logcat"] = {"ok": True, "lines": len(log_lines)}

            # --- 6. Screenshot capture + MobileDriver initialization ---
            driver = MobileDriver(
                "android",
                device=serial,
                approved_apps=(APP_PKG,),
                enable_android_ime=False,  # Keep physical user IME untouched unless needed
                enable_android_a11y_daemon=False,  # Use stock uiautomator first for zero-invasive setup
            )
            before_png = driver.screenshot()
            if not before_png.startswith(b"\x89PNG\r\n\x1a\n") or len(before_png) < 1000:
                raise RuntimeError(f"Invalid PNG screenshot ({len(before_png)} bytes).")
            (out_dir / "before.png").write_bytes(before_png)
            # Determine viewport size from PNG IHDR
            width = int.from_bytes(before_png[16:20], "big")
            height = int.from_bytes(before_png[20:24], "big")
            report["checks"]["6_screenshot"] = {"ok": True, "bytes": len(before_png), "width": width, "height": height}

            # --- 7, 8, 10. Full ui-test-actions Automation (Tree + Text + Tap + Swipe + Diff) ---
            sess = _QualificationSession(driver, (width, height))
            auto = Automation(sess, driver)

            st_snap, rep_snap = auto.execute({
                "request_id": "qual-snap-before",
                "command": "tree.snapshot",
                "params": {"format": "full", "limit": 400},
            })
            if st_snap != 200:
                raise RuntimeError(f"tree.snapshot failed: {rep_snap}")
            nodes_before = rep_snap["result"]["nodes"]
            texts_before = [n.get("text") or n.get("name") or "" for n in nodes_before]
            has_ready = any("BEFORE" in t or "Apply change" in t for t in texts_before)
            report["checks"]["7_accessibility_tree"] = {
                "ok": has_ready,
                "node_count": len(nodes_before),
                "has_fixture_controls": has_ready,
            }
            if not has_ready:
                raise RuntimeError(f"Fixture UI controls not found in tree ({len(nodes_before)} nodes). Is screen unlocked?")

            # Text input into EditText + Tap "Apply change" + verify "AFTER · physical-v5"
            st_ins, rep_ins = auto.execute({
                "request_id": "qual-text-insert",
                "command": "text.insert",
                "params": {"selector": {"role": "text_field"}, "text": "physical-v5"},
            })
            st_clk, rep_clk = auto.execute({
                "request_id": "qual-click-apply",
                "command": "element.click",
                "params": {"selector": {"label": "Apply change"}, "settle": "fast", "return_diff": True},
            })
            st_after, rep_after = auto.execute({
                "request_id": "qual-snap-after",
                "command": "tree.snapshot",
                "params": {"format": "full", "limit": 400},
            })
            texts_after = [n.get("text") or n.get("name") or "" for n in rep_after["result"]["nodes"]]
            after_verified = any("AFTER" in t and "physical-v5" in t for t in texts_after)

            # Native swipe on ScrollView (rows 1..30)
            st_sw, rep_sw = auto.execute({
                "request_id": "qual-swipe-rows",
                "command": "pointer.swipe",
                "params": {
                    "x": width // 2,
                    "y": int(height * 0.78),
                    "end_x": width // 2,
                    "end_y": int(height * 0.30),
                    "duration_ms": 350,
                },
            })
            time.sleep(0.5)
            after_png = driver.screenshot()
            (out_dir / "after.png").write_bytes(after_png)

            report["checks"]["8_native_tap_swipe_text"] = {
                "ok": st_ins == 200 and st_clk == 200 and st_sw == 200 and after_verified,
                "text_insert_status": st_ins,
                "click_status": st_clk,
                "swipe_status": st_sw,
                "after_label_verified": after_verified,
            }
            report["checks"]["10_full_uita_automation"] = {
                "ok": st_clk == 200 and after_verified and isinstance(rep_clk.get("result", {}).get("diff"), dict),
                "diff_present": isinstance(rep_clk.get("result", {}).get("diff"), dict),
            }
            if not after_verified:
                raise RuntimeError("Text input + tap did not produce expected 'AFTER · physical-v5' state.")

            # --- 9. Runner-side ADB port forwarding ---
            fwd = connector.forward_port(0, "tcp:39876")
            if not fwd.get("ok") or fwd.get("local_port", 0) <= 0:
                raise RuntimeError(f"Runner-side adb forward failed: {fwd}")
            rc_fl, out_fl, _ = _run_adb(adb_bin, env, "-s", serial, "forward", "--list", timeout=8.0)
            fwd_listed = f"tcp:{fwd['local_port']}" in out_fl.decode(errors="replace")
            rm_fwd = connector.remove_forward(fwd["local_port"])
            report["checks"]["9_runner_adb_forward"] = {
                "ok": fwd_listed and rm_fwd.get("ok"),
                "local_port": fwd["local_port"],
                "listed": fwd_listed,
                "removed": rm_fwd.get("ok"),
            }

            # --- 11. Reconnection after simulated network drop ---
            connector.disconnect()
            time.sleep(1.0)
            reconn = connector.connect(restart_server=False)
            post_snap_png = driver.screenshot() if reconn.get("ok") else b""
            report["checks"]["11_reconnection"] = {
                "ok": bool(reconn.get("ok") and post_snap_png.startswith(b"\x89PNG\r\n\x1a\n")),
                "reconnect": reconn,
                "post_reconnect_screenshot_bytes": len(post_snap_png),
            }
            if not report["checks"]["11_reconnection"]["ok"]:
                raise RuntimeError(f"Reconnection check failed: {report['checks']['11_reconnection']}")

            # --- 12. Session revocation & cleanup ---
            if not args.keep_fixture_installed:
                _run_adb(adb_bin, env, "-s", serial, "uninstall", APP_PKG, timeout=20.0)
            disc = connector.disconnect()
            relay_final = relay.revoke_and_stop("qualification_complete") if relay else None
            report["checks"]["12_revocation_and_cleanup"] = {
                "ok": bool(disc.get("ok")) and (relay_final is None or bool(relay_final.get("revoked_final"))),
                "adb_disconnected": disc.get("ok"),
                "relay_final": relay_final,
            }
            report["ok"] = all(bool(v.get("ok")) for v in report["checks"].values())
        except Exception as exc:
            report["error"] = redact_remote_secrets(str(exc))
            report["ok"] = False
            raise
        finally:
            if driver is not None:
                with suppress(Exception):
                    driver.close()
            if connector is not None:
                with suppress(Exception):
                    connector.disconnect()
            if relay is not None and not relay.broker.is_revoked:
                with suppress(Exception):
                    relay.revoke_and_stop("finally_cleanup")
            with suppress(Exception):
                _run_adb(adb_bin, env, "kill-server", timeout=5.0)
            report["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            (out_dir / "android-qualification-report.json").write_text(
                json.dumps(report, indent=2) + "\n", encoding="utf-8"
            )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Physical Android PC-Free Qualification Runner (v5)")
    parser.add_argument("--mode", choices=("vpn-direct", "phone-relay"), required=True)
    parser.add_argument("--endpoint", default="", help="<tailscale-ip>:<port> for vpn-direct mode")
    parser.add_argument("--bundle-env", default="UITA_ANDROID_ADB_BUNDLE")
    parser.add_argument("--apk-v1", required=True)
    parser.add_argument("--apk-v2", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--relay-ttl", type=float, default=900.0)
    parser.add_argument("--relay-wait-seconds", type=float, default=300.0)
    parser.add_argument("--keep-fixture-installed", action="store_true")
    args = parser.parse_args()
    report = run_qualification(args)
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
