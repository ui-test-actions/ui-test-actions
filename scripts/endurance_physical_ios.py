#!/usr/bin/env python3
"""Long-running (30-min / 60-min) physical iPhone reliability & endurance harness.

Exercises the public `RemotePhysicalIosDriver` (and optional `Session`/HTTP consumer API)
under sustained workloads, recording:
  - 5-minute rolling latency buckets (p50 / p95 / p99 / max / errors) for tree snapshots,
    screenshots, pointer interactions, and device info queries
  - Real iPhone battery telemetry sampled every 30s (`DiagnosticsService` / Lockdown battery)
  - Runner host process telemetry sampled every 10s (RSS MB, open FDs, CPU user/sys seconds)
  - Real mid-session fault injection & recovery:
      * ~1/3 mark: intentional full RSD tunnel drop -> `driver.recover(full_tunnel=True)`
      * ~2/3 mark: intentional XCTest runner kill (hybrid) or native AX/HID drop (native)
        -> automatic recovery verified by subsequent `tree.snapshot` + `capture` + `pointer`
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ios_physical_driver import RemotePhysicalIosDriver
from remote_device import redact_remote_secrets


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = int(idx)
    hi = min(len(s) - 1, lo + 1)
    frac = idx - lo
    return round(s[lo] + (s[hi] - s[lo]) * frac, 1)


def _summarize_latencies(values: list[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
        "p99": _percentile(values, 99),
        "min": round(min(values), 1) if values else None,
        "max": round(max(values), 1) if values else None,
    }


def _sample_runner_resources() -> dict[str, Any]:
    out: dict[str, Any] = {"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with suppress(Exception):
        import resource

        ru = resource.getrusage(resource.RUSAGE_SELF)
        divisor = (1024.0 * 1024.0) if sys.platform == "darwin" else 1024.0
        out["max_rss_mb"] = round(ru.ru_maxrss / divisor, 2)
        out["cpu_user_s"] = round(float(ru.ru_utime), 2)
        out["cpu_sys_s"] = round(float(ru.ru_stime), 2)
    with suppress(Exception):
        status_file = Path("/proc/self/status")
        if status_file.is_file():
            for line in status_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        out["current_rss_mb"] = round(int(parts[1]) / 1024.0, 2)
                    break
    with suppress(Exception):
        fd_dir = Path("/dev/fd") if Path("/dev/fd").is_dir() else Path("/proc/self/fd")
        if fd_dir.is_dir():
            out["open_fds"] = sum(1 for _ in fd_dir.iterdir())
    return out


def _bucket_index(elapsed_s: float, bucket_seconds: int) -> int:
    return max(0, int(elapsed_s // max(1, bucket_seconds)))


def _ensure_bucket(buckets: dict[int, dict[str, Any]], idx: int, bucket_seconds: int) -> dict[str, Any]:
    if idx not in buckets:
        buckets[idx] = {
            "bucket_index": idx,
            "window_label": f"{idx * bucket_seconds // 60}m-{(idx + 1) * bucket_seconds // 60}m",
            "snapshot_ms": [],
            "capture_ms": [],
            "tap_ms": [],
            "errors": 0,
            "cycles": 0,
        }
    return buckets[idx]


def run_endurance(
    driver: RemotePhysicalIosDriver,
    *,
    duration_seconds: float,
    target_bundle_id: str,
    cycle_pause_s: float = 1.5,
    bucket_seconds: int = 300,
    battery_interval_s: float = 30.0,
    resource_interval_s: float = 10.0,
    inject_faults: bool = True,
    max_error_rate: float = 0.05,
) -> dict[str, Any]:
    """Execute the sustained physical iOS endurance loop against `driver`."""
    started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    t_start = time.monotonic()
    t_deadline = t_start + max(1.0, float(duration_seconds))

    buckets: dict[int, dict[str, Any]] = {}
    all_snap_ms: list[float] = []
    all_cap_ms: list[float] = []
    all_tap_ms: list[float] = []
    battery_samples: list[dict[str, Any]] = []
    resource_samples: list[dict[str, Any]] = []
    fault_events: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    last_battery_t = -1e9
    last_resource_t = -1e9
    tunnel_fault_done = False
    secondary_fault_done = False
    cycles = 0

    def _record_battery(now_mono: float) -> None:
        nonlocal last_battery_t
        if now_mono - last_battery_t < battery_interval_s:
            return
        last_battery_t = now_mono
        try:
            info = driver.execute("device.info", {"include_battery": True})
            batt = info.get("battery") if isinstance(info, dict) else None
            sample: dict[str, Any] = {
                "elapsed_s": round(now_mono - t_start, 1),
                "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            if isinstance(batt, dict):
                sample.update(
                    {
                        "ok": bool(batt.get("ok")),
                        "source": batt.get("source"),
                        "level_pct": batt.get("level_pct"),
                        "is_charging": batt.get("is_charging"),
                        "external_connected": batt.get("external_connected"),
                        "fully_charged": batt.get("fully_charged"),
                        "temperature_c": batt.get("temperature_c"),
                    }
                )
            else:
                sample["ok"] = False
            battery_samples.append(sample)
        except Exception as exc:
            battery_samples.append(
                {
                    "elapsed_s": round(now_mono - t_start, 1),
                    "ok": False,
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }
            )

    def _record_resources(now_mono: float) -> None:
        nonlocal last_resource_t
        if now_mono - last_resource_t < resource_interval_s:
            return
        last_resource_t = now_mono
        snap = _sample_runner_resources()
        snap["elapsed_s"] = round(now_mono - t_start, 1)
        resource_samples.append(snap)

    # Launch fixture app upfront via public API
    launch_res = driver.execute("app.launch", {"id": target_bundle_id})
    _record_resources(time.monotonic())
    _record_battery(time.monotonic())

    fault_1_at = float(duration_seconds) / 3.0
    fault_2_at = (float(duration_seconds) * 2.0) / 3.0

    while time.monotonic() < t_deadline:
        now = time.monotonic()
        elapsed = now - t_start
        bidx = _bucket_index(elapsed, bucket_seconds)
        bucket = _ensure_bucket(buckets, bidx, bucket_seconds)
        _record_resources(now)
        _record_battery(now)

        # Mid-session Fault Injection #1 (1/3 elapsed): intentional RSD tunnel drop + full recovery
        if inject_faults and not tunnel_fault_done and elapsed >= fault_1_at and duration_seconds >= 15.0:
            tunnel_fault_done = True
            t_fault = time.monotonic()
            event: dict[str, Any] = {"kind": "tunnel_drop_full_recovery", "elapsed_s": round(elapsed, 1), "ok": False}
            try:
                driver.inject_tunnel_drop_for_recovery_test()
                rec = driver.recover(full_tunnel=True, reason="endurance_tunnel_fault_injection")
                # Re-ensure fixture is foreground & responsive after tunnel drop
                driver.execute("app.launch", {"id": target_bundle_id})
                verify_tree = driver.execute("tree.snapshot", {})
                event["ok"] = bool(rec.get("ok") and len(verify_tree.get("nodes") or []) > 0)
                event["recovery_ms"] = round((time.monotonic() - t_fault) * 1000.0, 1)
                event["recovery_details"] = rec
            except Exception as exc:
                event["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                event["recovery_ms"] = round((time.monotonic() - t_fault) * 1000.0, 1)
            fault_events.append(event)

        # Mid-session Fault Injection #2 (2/3 elapsed): XCTest restart (hybrid) or warm AX/HID reset (native)
        if inject_faults and not secondary_fault_done and elapsed >= fault_2_at and duration_seconds >= 20.0:
            secondary_fault_done = True
            t_fault = time.monotonic()
            kind = "xctest_restart_recovery" if driver.mode == "hybrid" else "native_warm_session_reset"
            event = {"kind": kind, "elapsed_s": round(elapsed, 1), "ok": False}
            try:
                driver.inject_secondary_session_drop_for_recovery_test()
                rec = driver.recover(full_tunnel=False, reason="endurance_secondary_fault_injection")
                verify_tree = driver.execute("tree.snapshot", {})
                event["ok"] = bool(rec.get("ok") and len(verify_tree.get("nodes") or []) > 0)
                event["recovery_ms"] = round((time.monotonic() - t_fault) * 1000.0, 1)
                event["recovery_details"] = rec
            except Exception as exc:
                event["error"] = redact_remote_secrets(f"{type(exc).__name__}: {exc}")
                event["recovery_ms"] = round((time.monotonic() - t_fault) * 1000.0, 1)
            fault_events.append(event)

        cycles += 1
        bucket["cycles"] += 1
        try:
            # 1. Tree snapshot
            t0 = time.monotonic()
            tree = driver.execute("tree.snapshot", {})
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            if not isinstance(tree, dict) or len(tree.get("nodes") or []) <= 0:
                raise RuntimeError("Empty tree.snapshot during endurance cycle")
            all_snap_ms.append(dt)
            bucket["snapshot_ms"].append(dt)

            # 2. Pointer interaction (safe tap in center of fixture)
            t0 = time.monotonic()
            driver.pointer("click", [(200.0, 420.0)], 0.0)
            dt = round((time.monotonic() - t0) * 1000.0, 1)
            all_tap_ms.append(dt)
            bucket["tap_ms"].append(dt)

            # 3. Screenshot capture every 3rd cycle
            if cycles % 3 == 1:
                t0 = time.monotonic()
                cap = driver.capture()
                dt = round((time.monotonic() - t0) * 1000.0, 1)
                if not cap or len(cap) < 500:
                    raise RuntimeError("Invalid screenshot capture during endurance cycle")
                all_cap_ms.append(dt)
                bucket["capture_ms"].append(dt)
        except Exception as exc:
            bucket["errors"] += 1
            errors.append(
                {
                    "cycle": cycles,
                    "elapsed_s": round(time.monotonic() - t_start, 1),
                    "error": redact_remote_secrets(f"{type(exc).__name__}: {exc}"),
                }
            )
            # Attempt automatic single-flight recovery if an unexpected transient error occurs
            with suppress(Exception):
                driver.recover(full_tunnel=False, reason="unexpected_cycle_error")

        if cycle_pause_s > 0:
            remaining = t_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(cycle_pause_s, remaining))

    # Final battery + resource sample
    last_battery_t = -1e9
    last_resource_t = -1e9
    _record_resources(time.monotonic())
    _record_battery(time.monotonic())

    total_elapsed_s = round(time.monotonic() - t_start, 1)
    valid_batt = [s["level_pct"] for s in battery_samples if isinstance(s.get("level_pct"), (int, float))]
    batt_summary: dict[str, Any] = {
        "samples": len(battery_samples),
        "start_pct": valid_batt[0] if valid_batt else None,
        "end_pct": valid_batt[-1] if valid_batt else None,
        "delta_pct": round(valid_batt[-1] - valid_batt[0], 2) if len(valid_batt) >= 2 else None,
        "min_pct": min(valid_batt) if valid_batt else None,
        "max_pct": max(valid_batt) if valid_batt else None,
        "charging_states": sorted(
            {str(s.get("is_charging")) for s in battery_samples if s.get("is_charging") is not None}
        ),
    }

    bucket_summaries = []
    for idx in sorted(buckets.keys()):
        b = buckets[idx]
        bucket_summaries.append(
            {
                "bucket_index": idx,
                "window_label": b["window_label"],
                "cycles": b["cycles"],
                "errors": b["errors"],
                "snapshot_ms": _summarize_latencies(b["snapshot_ms"]),
                "capture_ms": _summarize_latencies(b["capture_ms"]),
                "tap_ms": _summarize_latencies(b["tap_ms"]),
            }
        )

    error_rate = round(len(errors) / max(1, cycles), 4)
    faults_ok = all(bool(ev.get("ok")) for ev in fault_events) if fault_events else True
    overall_ok = (cycles > 0) and (error_rate <= max_error_rate) and faults_ok

    return {
        "ok": overall_ok,
        "backend": driver.mode,
        "started_utc": started_utc,
        "finished_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_duration_s": round(float(duration_seconds), 1),
        "actual_duration_s": total_elapsed_s,
        "cycles": cycles,
        "error_count": len(errors),
        "error_rate": error_rate,
        "error_samples": errors[:20],
        "initial_launch": launch_res,
        "latency_overall_ms": {
            "snapshot": _summarize_latencies(all_snap_ms),
            "capture": _summarize_latencies(all_cap_ms),
            "tap": _summarize_latencies(all_tap_ms),
        },
        "buckets_5min": bucket_summaries,
        "fault_injection_events": fault_events,
        "battery_summary": batt_summary,
        "battery_samples": battery_samples,
        "runner_resources_start": resource_samples[0] if resource_samples else {},
        "runner_resources_end": resource_samples[-1] if resource_samples else {},
        "runner_resource_samples_count": len(resource_samples),
    }


def render_markdown_summary(report: dict[str, Any]) -> str:
    batt = report.get("battery_summary") or {}
    lat = report.get("latency_overall_ms") or {}
    lines = [
        f"## Physical iPhone Endurance Report (`{report.get('backend')}`)",
        f"- **Verdict:** {'PASS' if report.get('ok') else 'FAIL'} | **Duration:** {report.get('actual_duration_s')}s | **Cycles:** {report.get('cycles')} | **Errors:** {report.get('error_count')} ({round(float(report.get('error_rate') or 0)*100, 2)}%)",
        f"- **iPhone Battery:** start={batt.get('start_pct')}% -> end={batt.get('end_pct')}% (delta={batt.get('delta_pct')}%, charging={batt.get('charging_states')})",
        f"- **Runner Resources:** start={report.get('runner_resources_start')} -> end={report.get('runner_resources_end')}",
        "",
        "### Overall Latencies (ms)",
        "| Operation | Count | p50 | p95 | p99 | Max |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for op in ("snapshot", "capture", "tap"):
        m = lat.get(op) or {}
        lines.append(
            f"| `{op}` | {m.get('count')} | {m.get('p50')} | {m.get('p95')} | {m.get('p99')} | {m.get('max')} |"
        )
    if report.get("fault_injection_events"):
        lines.extend(["", "### Mid-Session Fault Injection & Recovery", "| Event | At (s) | OK | Recovery (ms) |", "|---|---:|---|---:|"])
        for ev in report["fault_injection_events"]:
            lines.append(f"| `{ev.get('kind')}` | {ev.get('elapsed_s')} | {ev.get('ok')} | {ev.get('recovery_ms')} |")
    if report.get("buckets_5min"):
        lines.extend(["", "### 5-Minute Rolling Buckets", "| Window | Cycles | Errors | Snapshot p50/p95 | Capture p50/p95 | Tap p50/p95 |", "|---|---:|---:|---|---|---|"])
        for b in report["buckets_5min"]:
            sm = b.get("snapshot_ms") or {}
            cm = b.get("capture_ms") or {}
            tm = b.get("tap_ms") or {}
            lines.append(
                f"| `{b.get('window_label')}` | {b.get('cycles')} | {b.get('errors')} | {sm.get('p50')}/{sm.get('p95')} | {cm.get('p50')}/{cm.get('p95')} | {tm.get('p50')}/{tm.get('p95')} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="30-min / 60-min Physical iPhone Endurance Harness")
    parser.add_argument("--backend", choices=("native", "hybrid"), default="native")
    parser.add_argument("--transport", default="tailscale")
    parser.add_argument("--vpn-host", required=True)
    parser.add_argument("--udid", default="")
    parser.add_argument("--bundle-env", default="UITA_IOS_PAIRING_BUNDLE")
    parser.add_argument("--remote-pairing-port", type=int, default=49152)
    parser.add_argument("--xctest-port", type=int, default=58199)
    parser.add_argument("--xctest-in-tunnel", choices=("auto", "always", "never"), default="always")
    parser.add_argument("--target-bundle-id", required=True)
    parser.add_argument("--runner-ipa", default="")
    parser.add_argument("--runner-bundle-id", default="")
    parser.add_argument("--reuse-runner", action="store_true")
    parser.add_argument("--wan-pytcp-tuning", action="store_true")
    parser.add_argument("--duration-minutes", type=float, default=30.0)
    parser.add_argument("--duration-seconds", type=float, default=0.0, help="Override duration in seconds (for short smoke tests)")
    parser.add_argument("--cycle-pause-s", type=float, default=2.0)
    parser.add_argument("--no-fault-injection", action="store_true")
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    duration_s = float(args.duration_seconds) if args.duration_seconds > 0 else float(args.duration_minutes) * 60.0

    bundle_b64 = os.environ.get(args.bundle_env, "").strip()
    if not bundle_b64:
        raise SystemExit(f"ERROR: Environment variable {args.bundle_env!r} is missing or empty.")

    driver = RemotePhysicalIosDriver(
        remote_host=args.vpn_host,
        pairing_bundle=bundle_b64,
        backend_mode=args.backend,
        expected_udid=args.udid,
        target_bundle_id=args.target_bundle_id,
        app_ids={args.target_bundle_id},
        runner_ipa=args.runner_ipa,
        remote_pairing_port=args.remote_pairing_port,
        xctest_port=args.xctest_port,
        xctest_in_tunnel=args.xctest_in_tunnel,
        transport_label=args.transport,
        reuse_runner=args.reuse_runner,
        wan_tuning=args.wan_pytcp_tuning,
        session_duration_minutes=max(15, int(duration_s // 60) + 15),
    )
    driver.start()
    try:
        report = run_endurance(
            driver,
            duration_seconds=duration_s,
            target_bundle_id=args.target_bundle_id,
            cycle_pause_s=args.cycle_pause_s,
            inject_faults=not args.no_fault_injection,
        )
    finally:
        driver.close()

    (out_dir / "ios-endurance-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    summary_md = render_markdown_summary(report)
    (out_dir / "ios-endurance-summary.md").write_text(summary_md, encoding="utf-8")
    print(summary_md)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
