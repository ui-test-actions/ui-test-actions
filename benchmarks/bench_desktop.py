#!/usr/bin/env python3
"""Reproducible Desktop competitive benchmark (Linux AT-SPI, Windows UIA, macOS AX).

Measures ui-test-actions (runner-local transport=local) across all 3 desktop OSes
and compares against agent-device on platforms where agent-device supports desktop
(macOS and Linux), explicitly marking unsupported platforms for agent-device (Windows),
Appium (Linux), and Maestro (all desktop OSes).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from stats_util import count_tokens, host_metadata, percentiles, sample_process_usage, timed_loop


def _cmd_out(cmd: list[str], timeout: int = 15) -> str | None:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT, timeout=timeout).strip()
    except Exception:
        return None


def bench_uita_desktop(target: str, launch_cmd: str, ready_cmd: str, n_snap: int, n_act: int) -> dict[str, Any]:
    from ui_sdk import LiveUI

    tmp = Path(tempfile.mkdtemp(prefix=f"bench-uita-{target}-"))
    res: dict[str, Any] = {
        "tool": "ui-test-actions",
        "target": target,
        "mode": "runner-local (transport=local, loopback HTTP)",
        "version": _cmd_out(["git", "-C", str(ROOT), "describe", "--tags", "--always"]) or "unknown",
        "commit": _cmd_out(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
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
            "UI_TEST_TARGET": target,
            "UI_TEST_TRANSPORT": "local",
            "UI_TEST_TOKEN_SHA256": digest,
            "UI_TEST_DURATION_MINUTES": "15",
            "UI_TEST_STARTUP_TIMEOUT_SECONDS": "180",
            "UI_TEST_CONNECTION_FILE": str(conn_file),
            "UI_TEST_LAUNCH": launch_cmd,
            "UI_TEST_READY": ready_cmd,
            "PYTHONUNBUFFERED": "1",
        })
        t_cold = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "session.py")],
            env=env, stdout=open(tmp / "session.log", "w"), stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not conn_file.exists():
            if proc.poll() is not None:
                raise RuntimeError(f"session.py exited early: {(tmp / 'session.log').read_text()[-600:]}")
            time.sleep(0.15)
        if not conn_file.exists():
            raise TimeoutError("session.py did not write connection.json")

        ui = LiveUI.open(str(conn_file), str(tok_file), timeout=45, retries=1)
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

        # Focus fixture window if present
        wins = ui.action("windows.list", {})["result"].get("windows") or []
        if wins:
            target_w = next((w for w in wins if "fixture" in (w.get("title") or "").lower()), wins[0])
            try:
                ui.action("windows.focus", {"id": target_w["id"]})
            except Exception:
                pass

        ui.inspect(format="compact", force_refresh=True)
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)

        t_warm = time.perf_counter()
        ui2 = LiveUI.open(str(conn_file), str(tok_file), timeout=30, retries=1)
        ui2.inspect(format="compact")
        res["warm_startup_ms"] = round((time.perf_counter() - t_warm) * 1000.0, 2)

        extract_ms: list[float] = []
        full_payloads: list[str] = []
        compact_payloads: list[str] = []
        diff_payloads: list[str] = []

        def do_full(_i: int):
            r = ui.inspect(format="full", force_refresh=True)["result"]
            perf = r.get("performance") or {}
            if isinstance(perf.get("extract_ms"), (int, float)):
                extract_ms.append(float(perf["extract_ms"]))
            if not full_payloads:
                full_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        res["full_snapshot_ms"] = timed_loop(do_full, n_snap)["stats"]
        res["native_extract_ms"] = percentiles(extract_ms)

        def do_compact_fresh(_i: int):
            r = ui.inspect(format="compact", force_refresh=True)["result"]
            if not compact_payloads:
                compact_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        res["compact_snapshot_fresh_ms"] = timed_loop(do_compact_fresh, n_snap)["stats"]
        res["compact_snapshot_warm_ms"] = timed_loop(lambda _i: ui.inspect(format="compact")["result"], n_snap)["stats"]

        base_gen = ui.inspect(format="compact", force_refresh=True)["result"].get("generation")

        def do_diff(_i: int):
            r = ui.action("tree.diff", {"from_generation": base_gen, "format": "compact"})["result"]
            if not diff_payloads:
                diff_payloads.append(json.dumps(r, ensure_ascii=False))
            return r

        res["diff_ms"] = timed_loop(do_diff, n_snap)["stats"]
        res["lookup_ms"] = timed_loop(
            lambda _i: ui.action("element.find", {"selector": {"role": "button"}})["result"],
            n_snap,
        )["stats"]
        res["click_ms"] = timed_loop(
            lambda _i: ui.action("pointer.click", {"x": 120, "y": 120})["result"],
            n_act,
        )["stats"]
        res["screenshot_ms"] = timed_loop(
            lambda _i: ui.action("screenshot.capture", {})["result"],
            max(4, n_act // 2),
        )["stats"]
        res["settle_ms"] = timed_loop(
            lambda _i: ui.settle(mode="fast")["result"],
            max(5, n_act // 2),
        )["stats"]
        res["action_to_stable_obs_ms"] = timed_loop(
            lambda _i: ui.action("pointer.click", {"x": 120, "y": 120, "settle": "fast", "return_diff": True})["result"],
            max(5, n_act // 2),
        )["stats"]

        res["tokens"] = {
            "full_snapshot": count_tokens(full_payloads[0]) if full_payloads else None,
            "compact_snapshot": count_tokens(compact_payloads[0]) if compact_payloads else None,
            "diff_snapshot": count_tokens(diff_payloads[0]) if diff_payloads else None,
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


def bench_agent_device_desktop(target: str, n_snap: int) -> dict[str, Any]:
    if target == "windows":
        return {"tool": "agent-device", "target": "windows", "status": "unsupported",
                "note": "agent-device does not support Windows desktop automation."}
    if not shutil.which("agent-device"):
        return {"tool": "agent-device", "target": target, "status": "not_installed"}

    res: dict[str, Any] = {
        "tool": "agent-device",
        "target": target,
        "version": _cmd_out(["agent-device", "--version"]),
    }
    sess = f"bench-ad-{target}"
    base = ["agent-device", "--session", sess, "--platform", target]
    try:
        subprocess.run(["agent-device", "close", "--session", sess], capture_output=True, timeout=15)
        t_cold = time.perf_counter()
        p = subprocess.run(base + ["snapshot", "-i"], capture_output=True, text=True, timeout=45)
        if p.returncode != 0:
            res["status"] = "failed"
            res["error"] = (p.stderr or p.stdout).strip()[:300]
            return res
        res["cold_startup_ms"] = round((time.perf_counter() - t_cold) * 1000.0, 2)
        payloads = [p.stdout]

        def ad_snap(_i: int):
            r = subprocess.run(base + ["snapshot", "-i"], capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                raise RuntimeError((r.stderr or r.stdout).strip()[:200])
            return r.stdout

        res["compact_snapshot_fresh_ms"] = timed_loop(ad_snap, n_snap)["stats"]
        res["tokens"] = {"compact_snapshot": count_tokens(payloads[0])}
    except Exception as exc:
        res["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        subprocess.run(["agent-device", "close", "--session", sess], capture_output=True, timeout=15)
    return res


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", choices=("linux", "windows", "macos"), required=True)
    parser.add_argument("--launch", required=True)
    parser.add_argument("--ready", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--n-snap", type=int, default=15)
    parser.add_argument("--n-act", type=int, default=10)
    args = parser.parse_args()

    report: dict[str, Any] = {
        "benchmark": f"desktop_{args.target}_competitive_benchmark",
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": host_metadata(),
        "target": args.target,
        "results": {
            "ui-test-actions": bench_uita_desktop(args.target, args.launch, args.ready, args.n_snap, args.n_act),
            "agent-device": bench_agent_device_desktop(args.target, args.n_snap),
            "maestro": {"tool": "Maestro", "target": args.target, "status": "unsupported",
                        "note": "Maestro targets Android, iOS, and Web; desktop OS automation is unsupported."},
        },
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote desktop benchmark report to {out_path}", flush=True)


if __name__ == "__main__":
    main()
