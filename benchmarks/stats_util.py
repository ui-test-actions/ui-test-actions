#!/usr/bin/env python3
"""Shared statistics, process sampling, and real tiktoken measurement for competitive benchmarks."""

from __future__ import annotations

import json
import math
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable


def start_local_session(root: Path, control_dir: Path, env: dict[str, str], timeout_s: float = 180.0):
    """Launch session.py with transport=local, renewing HoldLease heartbeat until stopped."""
    control_dir.mkdir(parents=True, exist_ok=True)
    stop_event = threading.Event()
    marker = control_dir / "hold-heartbeat"
    marker.write_text("0\n", encoding="utf-8")

    def renew_loop():
        tick = 1
        while not stop_event.is_set():
            try:
                marker.write_text(f"{tick}\n", encoding="utf-8")
                tick += 1
            except OSError:
                pass
            stop_event.wait(2.0)

    renewer = threading.Thread(target=renew_loop, daemon=True)
    renewer.start()

    run_env = dict(env)
    run_env.setdefault("GITHUB_STEP_SUMMARY", str(control_dir / "summary.md"))
    log_path = control_dir / "session.log"
    proc = subprocess.Popen(
        [sys.executable, str(root / "session.py"), str(control_dir)],
        env=run_env,
        stdout=open(log_path, "w", encoding="utf-8"),
        stderr=subprocess.STDOUT,
    )
    conn_file = control_dir / "connection.json"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and not conn_file.exists():
        if proc.poll() is not None:
            stop_event.set()
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
            raise RuntimeError(f"session.py exited early (rc={proc.returncode}): {tail}")
        time.sleep(0.15)
    if not conn_file.exists():
        stop_event.set()
        proc.terminate()
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
        raise TimeoutError(f"session.py did not write connection.json: {tail}")
    return proc, conn_file, stop_event


def percentiles(values: list[float]) -> dict[str, Any]:
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    n = len(clean)
    if n == 0:
        return {"n": 0, "min": None, "p50": None, "p95": None, "p99": None, "max": None, "mean": None, "stddev": None}

    def pct(p: float) -> float:
        if n == 1:
            return clean[0]
        k = (n - 1) * (p / 100.0)
        lo = math.floor(k)
        hi = math.ceil(k)
        if lo == hi:
            return clean[lo]
        return clean[lo] + (clean[hi] - clean[lo]) * (k - lo)

    return {
        "n": n,
        "min": round(clean[0], 2),
        "p50": round(pct(50), 2),
        "p95": round(pct(95), 2),
        "p99": round(pct(99), 2),
        "max": round(clean[-1], 2),
        "mean": round(statistics.fmean(clean), 2),
        "stddev": round(statistics.stdev(clean), 2) if n > 1 else 0.0,
    }


def timed_loop(fn: Callable[[int], Any], n: int, *, allow_retry: bool = False) -> dict[str, Any]:
    samples: list[float] = []
    failures = 0
    retries = 0
    last_val = None
    last_err = None
    for i in range(n):
        t0 = time.perf_counter()
        try:
            last_val = fn(i)
            samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if allow_retry:
                retries += 1
                t1 = time.perf_counter()
                try:
                    last_val = fn(i)
                    samples.append((time.perf_counter() - t1) * 1000.0)
                    continue
                except Exception as exc2:
                    last_err = f"{type(exc2).__name__}: {exc2}"
            failures += 1
    out = percentiles(samples)
    out["attempts"] = n
    out["failures"] = failures
    out["retries"] = retries
    out["failure_rate"] = round(failures / n, 4) if n else 0.0
    out["retry_rate"] = round(retries / n, 4) if n else 0.0
    if last_err:
        out["last_error"] = last_err[:300]
    return {"stats": out, "samples_ms": [round(x, 2) for x in samples], "last_value": last_val}


def count_tokens(text: str) -> dict[str, int]:
    """Count exact tokens using real tiktoken encodings (cl100k_base and o200k_base)."""
    import tiktoken

    raw = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    enc_cl = tiktoken.get_encoding("cl100k_base")
    enc_o2 = tiktoken.get_encoding("o200k_base")
    return {
        "bytes": len(raw.encode("utf-8")),
        "chars": len(raw),
        "cl100k_base": len(enc_cl.encode(raw, disallowed_special=())),
        "o200k_base": len(enc_o2.encode(raw, disallowed_special=())),
    }


def sample_process_usage(pids: list[int]) -> dict[str, Any]:
    """Sample RSS (MB) and CPU (%) for a list of PIDs on POSIX or Windows."""
    alive = [int(p) for p in pids if p and int(p) > 0]
    if not alive:
        return {"pids": [], "rss_mb": None, "cpu_pct": None}
    if platform.system() == "Windows":
        try:
            pid_list = ",".join(str(p) for p in alive)
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    f"Get-Process -Id {pid_list} -ErrorAction SilentlyContinue | "
                    "Measure-Object -Property WorkingSet64 -Sum | Select-Object -ExpandProperty Sum",
                ],
                text=True, timeout=5,
            ).strip()
            rss_mb = round(int(out) / (1024 * 1024), 2) if out.isdigit() else None
            return {"pids": alive, "rss_mb": rss_mb, "cpu_pct": None}
        except Exception:
            return {"pids": alive, "rss_mb": None, "cpu_pct": None}
    try:
        out = subprocess.check_output(
            ["ps", "-o", "pid=,rss=,%cpu=", "-p", ",".join(str(p) for p in alive)],
            text=True, timeout=5, stderr=subprocess.DEVNULL,
        )
        total_rss_kb = 0.0
        total_cpu = 0.0
        found = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3:
                found.append(int(parts[0]))
                total_rss_kb += float(parts[1])
                total_cpu += float(parts[2])
        return {
            "pids": found,
            "rss_mb": round(total_rss_kb / 1024.0, 2) if found else None,
            "cpu_pct": round(total_cpu, 2) if found else None,
        }
    except Exception:
        return {"pids": alive, "rss_mb": None, "cpu_pct": None}


def host_metadata() -> dict[str, Any]:
    info: dict[str, Any] = {
        "os": platform.system(),
        "os_release": platform.release(),
        "os_version": platform.version(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }
    try:
        info["node"] = subprocess.check_output(["node", "--version"], text=True, timeout=5).strip()
    except Exception:
        info["node"] = None
    try:
        if platform.system() == "Linux":
            with open("/proc/meminfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        info["ram_gb"] = round(int(line.split()[1]) / (1024 * 1024), 2)
                        break
        elif platform.system() == "Darwin":
            mem = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=5).strip())
            info["ram_gb"] = round(mem / (1024 ** 3), 2)
    except Exception:
        pass
    return info
