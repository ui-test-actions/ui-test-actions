#!/usr/bin/env python3
"""Reproducible Android competitive benchmark:
ui-test-actions (runner-local) vs agent-device vs Appium (uiautomator2) vs Maestro.

All four tools run sequentially against the EXACT same booted Android emulator
and NativeCmpKit Showcase APK (io.github.apdelrahman1911.nativecmpkit.sample),
resetting the app to its initial state between tools.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from stats_util import count_tokens, host_metadata, percentiles, sample_process_usage, timed_loop

APP_ID = "io.github.apdelrahman1911.nativecmpkit.sample"
MAIN_ACTIVITY = f"{APP_ID}/io.github.apdelrahman1911.kira.sample.MainActivity"


def _cmd_out(cmd: list[str], timeout: int = 15) -> str | None:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT, timeout=timeout).strip()
    except Exception:
        return None


def reset_showcase(serial: str) -> None:
    subprocess.run(["adb", "-s", serial, "shell", "am", "force-stop", APP_ID], check=False, timeout=15)
    time.sleep(0.5)
    subprocess.run(["adb", "-s", serial, "shell", "am", "start", "-W", "-n", MAIN_ACTIVITY], check=True, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)


def wait_port(host: str, port: int, timeout_s: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.2)
    return False


# ---------------------------------------------------------------------------
# 1. ui-test-actions (runner-local transport=local)
# ---------------------------------------------------------------------------
def bench_uita(serial: str, apk_path: str, n_snap: int, n_act: int, n_wf: int) -> dict[str, Any]:
    from agent import Client
    from ui_sdk import LiveUI

    reset_showcase(serial)
    tmp = Path(tempfile.mkdtemp(prefix="bench-uita-android-"))
    res: dict[str, Any] = {
        "tool": "ui-test-actions",
        "mode": "runner-local (transport=local, loopback HTTP)",
        "version": _cmd_out(["git", "-C", str(ROOT), "describe", "--tags", "--always"]) or "unknown",
        "commit": _cmd_out(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
        "driver": "a11y_daemon (AndroidAccessibilityDaemon)",
    }
    proc = None
    try:
        tok = secrets.token_hex(32)
        tok_file = tmp / "tok"
        tok_file.write_text(tok + "\n", encoding="utf-8")
        digest = hashlib.sha256(tok.encode()).hexdigest()
        conn_file = tmp / "connection.json"
        env = os.environ.copy()
        env.update({
            "UI_TEST_TARGET": "android",
            "UI_TEST_TRANSPORT": "local",
            "UI_TEST_TOKEN_SHA256": digest,
            "UI_TEST_DURATION_MINUTES": "20",
            "UI_TEST_STARTUP_TIMEOUT_SECONDS": "180",
            "UI_TEST_DEVICE": serial,
            "UI_TEST_APP_IDS": APP_ID,
            "UI_TEST_APP_INSTALLS": json.dumps({APP_ID: apk_path}),
            "UI_TEST_ANDROID_A11Y_DAEMON": "1",
            "UI_TEST_ANDROID_IME": "1",
            "UI_TEST_CONNECTION_FILE": str(conn_file),
            "UI_TEST_READY": f"adb -s {serial} shell dumpsys activity activities | grep -Eq 'ResumedActivity.*{APP_ID}'",
            "PYTHONUNBUFFERED": "1",
        })
        t_cold = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "session.py")],
            env=env, stdout=open(tmp / "session.log", "w"), stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and not conn_file.exists():
            if proc.poll() is not None:
                raise RuntimeError(f"session.py exited early: {(tmp / 'session.log').read_text()[-500:]}")
            time.sleep(0.15)
        if not conn_file.exists():
            raise TimeoutError("session.py did not write connection.json")

        ui = LiveUI.open(str(conn_file), str(tok_file), timeout=45, retries=1)
        # Count HTTP requests & bytes via monkey-wrapped fetch
        net_stats = {"requests": 0, "tx_bytes": 0, "rx_bytes": 0}
        orig_fetch = ui.client.fetch

        def counting_fetch(path, body=None, retries=None, timeout=None):
            net_stats["requests"] += 1
            if body is not None:
                net_stats["tx_bytes"] += len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
            data = orig_fetch(path, body=body, retries=retries, timeout=timeout)
            net_stats["rx_bytes"] += len(data)
            return data

        ui.client.fetch = counting_fetch

        first_snap = ui.inspect(format="compact", force_refresh=True)["result"]
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)

        t_warm = time.perf_counter()
        ui2 = LiveUI.open(str(conn_file), str(tok_file), timeout=30, retries=1)
        ui2.inspect(format="compact")
        res["warm_startup_ms"] = round((time.perf_counter() - t_warm) * 1000.0, 2)

        # Snapshots: full (fresh), compact (fresh), compact (warm), diff, lookup
        extract_ms: list[float] = []
        full_payloads: list[str] = []

        def do_full(_i: int):
            r = ui.inspect(format="full", force_refresh=True)["result"]
            perf = r.get("performance") or {}
            if isinstance(perf.get("extract_ms"), (int, float)):
                extract_ms.append(float(perf["extract_ms"]))
            if not full_payloads:
                full_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        full_res = timed_loop(do_full, n_snap)
        res["full_snapshot_ms"] = full_res["stats"]
        res["native_extract_ms"] = percentiles(extract_ms)
        if full_res["last_value"]:
            res["driver_engine"] = (full_res["last_value"].get("performance") or {}).get("engine")

        compact_payloads: list[str] = []

        def do_compact_fresh(_i: int):
            r = ui.inspect(format="compact", force_refresh=True)["result"]
            if not compact_payloads:
                compact_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        res["compact_snapshot_fresh_ms"] = timed_loop(do_compact_fresh, n_snap)["stats"]
        res["compact_snapshot_warm_ms"] = timed_loop(lambda _i: ui.inspect(format="compact")["result"], n_snap)["stats"]

        base_gen = ui.inspect(format="compact", force_refresh=True)["result"].get("generation")
        diff_payloads: list[str] = []

        def do_diff(_i: int):
            r = ui.action("tree.diff", {"from_generation": base_gen, "format": "compact"})["result"]
            if not diff_payloads:
                diff_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        res["diff_ms"] = timed_loop(do_diff, n_snap)["stats"]

        # Element lookup
        res["lookup_ms"] = timed_loop(
            lambda _i: ui.action("element.find", {"selector": {"label_contains": "Alert Dialog"}})["result"],
            n_snap,
        )["stats"]

        # Click / tap (tap harmless header/label or toggle)
        res["click_ms"] = timed_loop(
            lambda _i: ui.action("pointer.click", {"x": 540, "y": 240})["result"],
            n_act,
        )["stats"]

        # Scroll / swipe
        res["scroll_ms"] = timed_loop(
            lambda i: ui.action("pointer.swipe", {
                "x": 540, "y": 1400 if i % 2 == 0 else 700,
                "end_x": 540, "end_y": 700 if i % 2 == 0 else 1400, "duration_ms": 200,
            })["result"],
            max(4, n_act // 2),
        )["stats"]

        # Screenshot
        res["screenshot_ms"] = timed_loop(
            lambda _i: ui.action("screenshot.capture", {})["result"],
            max(4, n_act // 2),
        )["stats"]

        # Settling
        res["settle_ms"] = timed_loop(
            lambda _i: ui.settle(mode="fast")["result"],
            max(5, n_act // 2),
        )["stats"]

        # Action-to-stable-observation (click + fast settle + diff)
        res["action_to_stable_obs_ms"] = timed_loop(
            lambda _i: ui.action("pointer.click", {"x": 540, "y": 240, "settle": "fast", "return_diff": True})["result"],
            max(5, n_act // 2),
        )["stats"]

        # Text input on Text Field screen (best-effort)
        reset_showcase(serial)
        try:
            ui.scroll_into_view({"label_contains": "Text Field", "visible": True}, max_scrolls=10)
            ui.click({"label_contains": "Text Field", "visible": True, "index": 0}, settle="fast")
            tf = ui.action("element.find", {"selector": {"role": "textbox", "visible": True}})["result"]
            if tf.get("matched", 0) > 0:
                res["text_input_ms"] = timed_loop(
                    lambda i: ui.action("element.set_value", {
                        "selector": {"role": "textbox", "visible": True, "index": 0},
                        "text": f"bench-{i}",
                    })["result"],
                    min(5, n_act),
                )["stats"]
            else:
                res["text_input_ms"] = {"n": 0, "note": "no editable textbox matched on Text Field screen"}
        except Exception as exc:
            res["text_input_ms"] = {"n": 0, "error": str(exc)[:200]}

        # 6-step realistic workflow (interactive step-by-step with compact + diff)
        wf_obs_payloads: list[str] = []
        wf_full_obs_payloads: list[str] = []
        net_before_wf = dict(net_stats)

        def run_6step(idx: int):
            reset_showcase(serial)
            t0 = time.perf_counter()
            s1 = ui.inspect(format="compact", force_refresh=True)["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(s1, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            ui.scroll_into_view({"label_contains": "Alert Dialog", "visible": True}, max_scrolls=10)
            r2 = ui.click({"label_contains": "Alert Dialog", "visible": True, "index": 0}, settle="fast", return_diff=True)["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(r2.get("diff") or r2, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            r3 = ui.click({"label_contains": "Show", "visible": True, "index": 0}, settle="fast", return_diff=True)["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(r3.get("diff") or r3, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            ui.action("element.assert", {"selector": {"label": "Ok", "visible": True}, "expect": {"exists": True}})
            r4 = ui.click({"label": "Ok", "visible": True}, settle="fast", return_diff=True)["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(r4.get("diff") or r4, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            r5 = ui.action("keyboard.press", {"keys": ["back"], "settle": "fast", "return_diff": True})["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(r5.get("diff") or r5, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            s6 = ui.inspect(format="compact")["result"]
            if idx == 0:
                wf_obs_payloads.append(json.dumps(s6, ensure_ascii=False))
                wf_full_obs_payloads.append(json.dumps(ui.inspect(format="full")["result"], ensure_ascii=False))
            return (time.perf_counter() - t0) * 1000.0

        wf_res = timed_loop(run_6step, n_wf)
        res["workflow_6step_ms"] = wf_res["stats"]
        res["workflow_network"] = {
            "requests_total": net_stats["requests"] - net_before_wf["requests"],
            "requests_per_run": round((net_stats["requests"] - net_before_wf["requests"]) / max(1, n_wf), 1),
            "tx_bytes_total": net_stats["tx_bytes"] - net_before_wf["tx_bytes"],
            "rx_bytes_total": net_stats["rx_bytes"] - net_before_wf["rx_bytes"],
        }

        # Server-side batch execution of the same Alert Dialog open+assert+dismiss sequence
        def run_batch(_i: int):
            reset_showcase(serial)
            ui.scroll_into_view({"label_contains": "Alert Dialog", "visible": True}, max_scrolls=10)
            return ui.client.batch([
                {"command": "element.click", "params": {"selector": {"label_contains": "Alert Dialog", "visible": True, "index": 0}, "settle": "fast"}},
                {"command": "element.click", "params": {"selector": {"label_contains": "Show", "visible": True, "index": 0}, "settle": "fast"}},
                {"command": "element.assert", "params": {"selector": {"label": "Ok", "visible": True}, "expect": {"exists": True}}},
                {"command": "element.click", "params": {"selector": {"label": "Ok", "visible": True}, "settle": "fast"}},
                {"command": "keyboard.press", "params": {"keys": ["back"], "settle": "fast"}},
            ], timeout_ms=25000)

        res["workflow_batch_ms"] = timed_loop(run_batch, n_wf)["stats"]

        # Token measurements (real tiktoken)
        res["tokens"] = {
            "full_snapshot": count_tokens(full_payloads[0]) if full_payloads else None,
            "compact_snapshot": count_tokens(compact_payloads[0]) if compact_payloads else None,
            "diff_snapshot": count_tokens(diff_payloads[0]) if diff_payloads else None,
            "repeated_5x_compact_plus_diffs": count_tokens(
                (compact_payloads[0] if compact_payloads else "") + "".join(diff_payloads * 4)
            ) if compact_payloads and diff_payloads else None,
            "workflow_6step_compact_diff": count_tokens("\n".join(wf_obs_payloads)) if wf_obs_payloads else None,
            "workflow_6step_full_equivalent": count_tokens("\n".join(wf_full_obs_payloads)) if wf_full_obs_payloads else None,
        }
        res["resources"] = sample_process_usage([proc.pid])
        res["network_total"] = net_stats
        try:
            ui.close_session()
        except Exception:
            pass
    except Exception as exc:
        res["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    return res


# ---------------------------------------------------------------------------
# 2. agent-device
# ---------------------------------------------------------------------------
def bench_agent_device(serial: str, n_snap: int, n_act: int, n_wf: int) -> dict[str, Any]:
    res: dict[str, Any] = {
        "tool": "agent-device",
        "mode": "local CLI + persistent daemon",
        "version": _cmd_out(["agent-device", "--version"]),
    }
    if not shutil.which("agent-device"):
        res["status"] = "not_installed"
        return res

    reset_showcase(serial)
    sess = "bench-ad-android"
    base = ["agent-device", "--session", sess, "--platform", "android", "--serial", serial]

    def run_ad(args: list[str], timeout: int = 30) -> str:
        p = subprocess.run(base + args, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout or f"exit {p.returncode}").strip()[:300])
        return p.stdout

    try:
        subprocess.run(["agent-device", "close", "--session", sess], capture_output=True, timeout=15)
        t_cold = time.perf_counter()
        run_ad(["open", APP_ID], timeout=60)
        first_snap = run_ad(["snapshot", "-i"], timeout=45)
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)

        t_warm = time.perf_counter()
        run_ad(["snapshot", "-i"], timeout=30)
        res["warm_startup_ms"] = round((time.perf_counter() - t_warm) * 1000.0, 2)

        full_payloads: list[str] = []
        compact_payloads: list[str] = []
        diff_payloads: list[str] = []

        def ad_full(_i: int):
            out = run_ad(["snapshot"], timeout=30)
            if not full_payloads:
                full_payloads.append(out)
            return out

        def ad_compact(_i: int):
            out = run_ad(["snapshot", "-i"], timeout=30)
            if not compact_payloads:
                compact_payloads.append(out)
            return out

        res["full_snapshot_ms"] = timed_loop(ad_full, n_snap)["stats"]
        res["compact_snapshot_fresh_ms"] = timed_loop(ad_compact, n_snap)["stats"]

        def ad_diff(_i: int):
            out = run_ad(["diff", "snapshot", "-i"], timeout=30)
            if not diff_payloads:
                diff_payloads.append(out)
            return out

        res["diff_ms"] = timed_loop(ad_diff, n_snap)["stats"]
        res["lookup_ms"] = timed_loop(lambda _i: run_ad(["find", "text", "Alert Dialog"], timeout=20), n_snap)["stats"]
        res["click_ms"] = timed_loop(lambda _i: run_ad(["press", "540", "240"], timeout=20), n_act)["stats"]
        res["scroll_ms"] = timed_loop(
            lambda i: run_ad(["scroll", "down" if i % 2 == 0 else "up"], timeout=20),
            max(4, n_act // 2),
        )["stats"]

        tmp_png = Path(tempfile.mkdtemp(prefix="bench-ad-png-")) / "screen.png"
        res["screenshot_ms"] = timed_loop(
            lambda _i: run_ad(["screenshot", str(tmp_png)], timeout=30),
            max(4, n_act // 2),
        )["stats"]
        shutil.rmtree(tmp_png.parent, ignore_errors=True)

        # Action-to-stable-observation (press --settle if supported, else press + snapshot)
        def ad_act_obs(_i: int):
            try:
                return run_ad(["press", "540", "240", "--settle"], timeout=20)
            except RuntimeError:
                run_ad(["press", "540", "240"], timeout=20)
                return run_ad(["snapshot", "-i"], timeout=20)

        res["action_to_stable_obs_ms"] = timed_loop(ad_act_obs, max(5, n_act // 2))["stats"]

        # 6-step workflow
        wf_obs: list[str] = []

        def run_6step(idx: int):
            reset_showcase(serial)
            t0 = time.perf_counter()
            s1 = run_ad(["snapshot", "-i"], timeout=30)
            if idx == 0:
                wf_obs.append(s1)
            # Scroll down until Alert Dialog appears or tap directly
            for _ in range(6):
                if "Alert Dialog" in s1:
                    break
                run_ad(["scroll", "down"], timeout=20)
                s1 = run_ad(["snapshot", "-i"], timeout=30)
            run_ad(["find", "text", "Alert Dialog", "click"], timeout=25)
            s2 = run_ad(["snapshot", "-i"], timeout=30)
            if idx == 0:
                wf_obs.append(s2)
            run_ad(["find", "text", "Show", "click"], timeout=25)
            s3 = run_ad(["snapshot", "-i"], timeout=30)
            if idx == 0:
                wf_obs.append(s3)
            run_ad(["find", "text", "Ok", "click"], timeout=25)
            s4 = run_ad(["snapshot", "-i"], timeout=30)
            if idx == 0:
                wf_obs.append(s4)
            run_ad(["back"], timeout=20)
            s5 = run_ad(["snapshot", "-i"], timeout=30)
            if idx == 0:
                wf_obs.append(s5)
            return (time.perf_counter() - t0) * 1000.0

        res["workflow_6step_ms"] = timed_loop(run_6step, n_wf)["stats"]
        res["tokens"] = {
            "full_snapshot": count_tokens(full_payloads[0]) if full_payloads else None,
            "compact_snapshot": count_tokens(compact_payloads[0]) if compact_payloads else None,
            "diff_snapshot": count_tokens(diff_payloads[0]) if diff_payloads else None,
            "workflow_6step_obs": count_tokens("\n".join(wf_obs)) if wf_obs else None,
        }
        # Sample agent-device daemon processes
        pids_raw = _cmd_out(["pgrep", "-f", "agent-device"]) or ""
        pids = [int(x) for x in pids_raw.splitlines() if x.strip().isdigit()]
        res["resources"] = sample_process_usage(pids)
    except Exception as exc:
        res["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        subprocess.run(["agent-device", "close", "--session", sess], capture_output=True, timeout=15)
    return res


# ---------------------------------------------------------------------------
# 3. Appium + uiautomator2
# ---------------------------------------------------------------------------
def bench_appium(serial: str, n_snap: int, n_act: int, n_wf: int) -> dict[str, Any]:
    res: dict[str, Any] = {
        "tool": "Appium + uiautomator2",
        "mode": "local Appium HTTP server (127.0.0.1:4723)",
        "version": _cmd_out(["appium", "--version"]),
        "drivers": _cmd_out(["appium", "driver", "list", "--installed", "--json"]),
    }
    if not shutil.which("appium"):
        res["status"] = "not_installed"
        return res

    reset_showcase(serial)
    port = 4723
    log_path = Path(tempfile.mkdtemp(prefix="bench-appium-")) / "appium.log"
    proc = subprocess.Popen(
        ["appium", "--address", "127.0.0.1", "--port", str(port), "--log-level", "warn"],
        stdout=open(log_path, "w"), stderr=subprocess.STDOUT,
    )
    net_stats = {"requests": 0, "tx_bytes": 0, "rx_bytes": 0}
    sid = None

    def w3c(method: str, path: str, body: dict | None = None, timeout: int = 60) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        net_stats["requests"] += 1
        if data:
            net_stats["tx_bytes"] += len(data)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            net_stats["rx_bytes"] += len(raw)
            return json.loads(raw)

    try:
        if not wait_port("127.0.0.1", port, timeout_s=30):
            raise TimeoutError("Appium server did not listen on 4723")

        caps = {
            "capabilities": {
                "alwaysMatch": {
                    "platformName": "Android",
                    "appium:automationName": "UiAutomator2",
                    "appium:udid": serial,
                    "appium:appPackage": APP_ID,
                    "appium:appActivity": "io.github.apdelrahman1911.kira.sample.MainActivity",
                    "appium:noReset": True,
                    "appium:dontStopAppOnReset": True,
                    "appium:newCommandTimeout": 180,
                }
            }
        }
        t_cold = time.perf_counter()
        sess = w3c("POST", "/session", caps, timeout=120)
        sid = sess["value"]["sessionId"]
        first_src = w3c("GET", f"/session/{sid}/source")["value"]
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)

        t_warm = time.perf_counter()
        w3c("GET", f"/session/{sid}/source")
        res["warm_startup_ms"] = round((time.perf_counter() - t_warm) * 1000.0, 2)

        src_payloads: list[str] = []

        def get_src(_i: int):
            val = w3c("GET", f"/session/{sid}/source")["value"]
            if not src_payloads:
                src_payloads.append(val)
            return val

        res["full_snapshot_ms"] = timed_loop(get_src, n_snap)["stats"]
        res["compact_snapshot_fresh_ms"] = {"n": 0, "note": "Appium has no built-in compact/diff snapshot mode; agents consume full XML /source"}
        res["diff_ms"] = {"n": 0, "note": "Unsupported natively"}

        def lookup(_i: int):
            return w3c("POST", f"/session/{sid}/elements", {
                "using": "xpath", "value": "//*[contains(@text,'Alert Dialog') or contains(@content-desc,'Alert Dialog')]",
            })["value"]

        res["lookup_ms"] = timed_loop(lookup, n_snap)["stats"]

        def tap_w3c(_i: int):
            return w3c("POST", f"/session/{sid}/actions", {
                "actions": [{
                    "type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": 540, "y": 240},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pause", "duration": 30},
                        {"type": "pointerUp", "button": 0},
                    ],
                }]
            })

        res["click_ms"] = timed_loop(tap_w3c, n_act)["stats"]

        def swipe_w3c(i: int):
            y1, y2 = (1400, 700) if i % 2 == 0 else (700, 1400)
            return w3c("POST", f"/session/{sid}/actions", {
                "actions": [{
                    "type": "pointer", "id": "finger1", "parameters": {"pointerType": "touch"},
                    "actions": [
                        {"type": "pointerMove", "duration": 0, "x": 540, "y": y1},
                        {"type": "pointerDown", "button": 0},
                        {"type": "pointerMove", "duration": 200, "x": 540, "y": y2},
                        {"type": "pointerUp", "button": 0},
                    ],
                }]
            })

        res["scroll_ms"] = timed_loop(swipe_w3c, max(4, n_act // 2))["stats"]
        res["screenshot_ms"] = timed_loop(lambda _i: w3c("GET", f"/session/{sid}/screenshot")["value"], max(4, n_act // 2))["stats"]

        def act_obs(_i: int):
            tap_w3c(0)
            return w3c("GET", f"/session/{sid}/source")["value"]

        res["action_to_stable_obs_ms"] = timed_loop(act_obs, max(5, n_act // 2))["stats"]

        # 6-step workflow
        wf_obs: list[str] = []
        net_before = dict(net_stats)

        def find_and_click_text(needle: str):
            els = w3c("POST", f"/session/{sid}/elements", {
                "using": "xpath", "value": f"//*[contains(@text,'{needle}') or contains(@content-desc,'{needle}')]",
            })["value"]
            if not els:
                raise LookupError(f"Element not found: {needle}")
            eid = next(iter(els[0].values()))
            w3c("POST", f"/session/{sid}/element/{eid}/click", {})

        def run_6step(idx: int):
            reset_showcase(serial)
            t0 = time.perf_counter()
            s1 = w3c("GET", f"/session/{sid}/source")["value"]
            if idx == 0:
                wf_obs.append(s1)
            for _ in range(6):
                if "Alert Dialog" in s1:
                    break
                swipe_w3c(0)
                s1 = w3c("GET", f"/session/{sid}/source")["value"]
            find_and_click_text("Alert Dialog")
            s2 = w3c("GET", f"/session/{sid}/source")["value"]
            if idx == 0:
                wf_obs.append(s2)
            find_and_click_text("Show")
            s3 = w3c("GET", f"/session/{sid}/source")["value"]
            if idx == 0:
                wf_obs.append(s3)
            find_and_click_text("Ok")
            s4 = w3c("GET", f"/session/{sid}/source")["value"]
            if idx == 0:
                wf_obs.append(s4)
            w3c("POST", f"/session/{sid}/back", {})
            s5 = w3c("GET", f"/session/{sid}/source")["value"]
            if idx == 0:
                wf_obs.append(s5)
            return (time.perf_counter() - t0) * 1000.0

        res["workflow_6step_ms"] = timed_loop(run_6step, n_wf)["stats"]
        res["workflow_network"] = {
            "requests_total": net_stats["requests"] - net_before["requests"],
            "requests_per_run": round((net_stats["requests"] - net_before["requests"]) / max(1, n_wf), 1),
            "tx_bytes_total": net_stats["tx_bytes"] - net_before["tx_bytes"],
            "rx_bytes_total": net_stats["rx_bytes"] - net_before["rx_bytes"],
        }
        res["tokens"] = {
            "full_snapshot": count_tokens(src_payloads[0]) if src_payloads else None,
            "workflow_6step_obs": count_tokens("\n".join(wf_obs)) if wf_obs else None,
        }
        res["resources"] = sample_process_usage([proc.pid])
        res["network_total"] = net_stats
    except Exception as exc:
        res["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if sid:
            try:
                w3c("DELETE", f"/session/{sid}", timeout=10)
            except Exception:
                pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(log_path.parent, ignore_errors=True)
    return res


# ---------------------------------------------------------------------------
# 4. Maestro
# ---------------------------------------------------------------------------
def bench_maestro(serial: str, n_snap: int, n_wf: int) -> dict[str, Any]:
    maestro_bin = shutil.which("maestro") or str(Path.home() / ".maestro/bin/maestro")
    res: dict[str, Any] = {
        "tool": "Maestro",
        "mode": "local CLI (maestro hierarchy / maestro test)",
        "version": _cmd_out([maestro_bin, "--version"]),
    }
    if not Path(maestro_bin).exists():
        res["status"] = "not_installed"
        return res

    reset_showcase(serial)
    tmp = Path(tempfile.mkdtemp(prefix="bench-maestro-"))
    try:
        t_cold = time.perf_counter()
        first_hier = subprocess.check_output(
            [maestro_bin, "--device", serial, "hierarchy"], text=True, stderr=subprocess.PIPE, timeout=120,
        )
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)

        hier_payloads: list[str] = [first_hier]

        def get_hier(_i: int):
            return subprocess.check_output(
                [maestro_bin, "--device", serial, "hierarchy"], text=True, stderr=subprocess.PIPE, timeout=60,
            )

        res["full_snapshot_ms"] = timed_loop(get_hier, min(n_snap, 8))["stats"]
        res["compact_snapshot_fresh_ms"] = {"n": 0, "note": "Maestro has no compact/diff agent snapshot mode"}

        flow_yaml = tmp / "showcase_6step.yaml"
        flow_yaml.write_text(f"""appId: {APP_ID}
---
- launchApp
- scrollUntilVisible:
    element:
      text: ".*Alert Dialog.*"
    direction: DOWN
- tapOn:
    text: ".*Alert Dialog.*"
- tapOn:
    text: ".*Show.*"
- assertVisible: "Ok"
- tapOn: "Ok"
- back
""", encoding="utf-8")

        def run_flow(_i: int):
            reset_showcase(serial)
            p = subprocess.run(
                [maestro_bin, "--device", serial, "test", str(flow_yaml)],
                capture_output=True, text=True, timeout=180,
            )
            if p.returncode != 0:
                raise RuntimeError((p.stderr or p.stdout or f"exit {p.returncode}")[-400:])
            return p.stdout

        res["workflow_6step_ms"] = timed_loop(run_flow, n_wf)["stats"]
        res["tokens"] = {
            "full_snapshot": count_tokens(hier_payloads[0]) if hier_payloads else None,
            "workflow_6step_obs_equivalent_5x_hierarchy": count_tokens("\n".join(hier_payloads * 5)) if hier_payloads else None,
        }
    except Exception as exc:
        res["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return res


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--serial", default="emulator-5554")
    parser.add_argument("--apk", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--n-snap", type=int, default=15)
    parser.add_argument("--n-act", type=int, default=10)
    parser.add_argument("--n-wf", type=int, default=3)
    parser.add_argument("--tools", default="uita,agent-device,appium,maestro")
    args = parser.parse_args()

    wanted = {t.strip() for t in args.tools.split(",") if t.strip()}
    report: dict[str, Any] = {
        "benchmark": "android_competitive_benchmark",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": host_metadata(),
        "device": {
            "serial": args.serial,
            "model": _cmd_out(["adb", "-s", args.serial, "shell", "getprop", "ro.product.model"]),
            "api_level": _cmd_out(["adb", "-s", args.serial, "shell", "getprop", "ro.build.version.sdk"]),
            "wm_size": _cmd_out(["adb", "-s", args.serial, "shell", "wm", "size"]),
            "wm_density": _cmd_out(["adb", "-s", args.serial, "shell", "wm", "density"]),
            "app_id": APP_ID,
        },
        "repetitions": {"snapshots": args.n_snap, "actions": args.n_act, "workflows": args.n_wf},
        "results": {},
    }

    if "uita" in wanted:
        print("=== Benchmarking ui-test-actions (Android runner-local) ===", flush=True)
        report["results"]["ui-test-actions"] = bench_uita(args.serial, args.apk, args.n_snap, args.n_act, args.n_wf)
    if "agent-device" in wanted:
        print("=== Benchmarking agent-device (Android) ===", flush=True)
        report["results"]["agent-device"] = bench_agent_device(args.serial, args.n_snap, args.n_act, args.n_wf)
    if "appium" in wanted:
        print("=== Benchmarking Appium + uiautomator2 (Android) ===", flush=True)
        report["results"]["appium"] = bench_appium(args.serial, args.n_snap, args.n_act, args.n_wf)
    if "maestro" in wanted:
        print("=== Benchmarking Maestro (Android) ===", flush=True)
        report["results"]["maestro"] = bench_maestro(args.serial, args.n_snap, args.n_wf)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote Android benchmark report to {out_path}", flush=True)


if __name__ == "__main__":
    main()
