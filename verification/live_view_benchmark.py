"""Measure live view cost on a real desktop: idle vs. watched CPU and memory, frame rate, latency, priority.

    python verification/live_view_benchmark.py --target linux --output live-view.json

The session runs in a child process with the real desktop capture backend. This process plays the viewers and the
automation client, and reads the child's CPU time and resident memory from the operating system. An optional animated
window keeps the screen changing while viewers watch.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import Client, ClientError  # noqa: E402
from live import decode_frame  # noqa: E402
from process_metrics import host_process  # noqa: E402

ANIMATION = r"""
import sys, time, tkinter
root = tkinter.Tk()
root.title("Live view benchmark")
root.geometry("640x400+40+40")
root.attributes("-topmost", True)
canvas = tkinter.Canvas(root, width=640, height=400, background="#203050", highlightthickness=0)
canvas.pack()
box = canvas.create_rectangle(0, 150, 80, 230, fill="#f0f0f0", outline="")
clock = canvas.create_text(320, 40, fill="#ffe060", font=("Helvetica", 20), text="")
open(sys.argv[1], "w").close()
def step():
    now = time.monotonic()
    x = int(now * 160) % 560
    canvas.coords(box, x, 150, x + 80, 230)
    canvas.itemconfigure(clock, text="%.2f" % now)
    root.after(33, step)
step()
root.after(int(float(sys.argv[2]) * 1000), root.destroy)
root.mainloop()
"""


def serve(target, port_file, cpu_percent):
    """Child process: a session with the real desktop backend and no accessibility driver."""
    from PIL import Image
    from session import Desktop, Session

    backend = Desktop(target)
    session = Session(os.environ["LIVE_BENCH_DIGEST"], backend, target, None,
                      live={"max_viewers": 4, "cpu_percent": cpu_percent})
    with Image.open(io.BytesIO(backend.capture())) as image:
        session.size = image.size
    session.deadline = time.monotonic() + 1800
    Path(port_file).write_text(str(session.server_port), encoding="ascii")
    try:
        session.serve_forever(poll_interval=0.05)
    finally:
        session.live.close()


def metrics(pid):
    value = host_process(pid) or {}
    return {"cpu_ms": float(value.get("cpu_ms") or 0.0),
            "memory_bytes": int(value.get("rss_bytes") or value.get("working_set_bytes") or 0)}


def window(pid, seconds, work=None):
    """CPU share of one core and peak memory of `pid` over `seconds`, while `work` runs in this process."""
    before = metrics(pid)
    started = time.monotonic()
    peak = before["memory_bytes"]
    stop = threading.Event()
    result = {}
    runner = None
    if work is not None:
        runner = threading.Thread(target=lambda: result.update(work(stop) or {}))
        runner.start()
    while time.monotonic() - started < seconds:
        time.sleep(0.5)
        peak = max(peak, metrics(pid)["memory_bytes"])
    stop.set()
    if runner is not None:
        runner.join(timeout=30)
    after = metrics(pid)
    elapsed = time.monotonic() - started
    return {"seconds": round(elapsed, 2), "cpu_percent": round((after["cpu_ms"] - before["cpu_ms"]) / 10 / elapsed, 2),
            "memory_mib": round(after["memory_bytes"] / 2 ** 20, 1), "peak_memory_mib": round(peak / 2 ** 20, 1),
            **result}


def percentile(values, share):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 1)


def watcher(client, viewer, edge, fps):
    """Poll frames like the browser player and report frame rate, latency and bandwidth."""
    def work(stop):
        after, frames, latencies, data, started = 0, 0, [], 0, time.monotonic()
        while not stop.is_set():
            sent = time.monotonic()
            body = client.live_frame(viewer, after, edge=edge, fps=fps, wait_ms=2000)
            elapsed_ms = (time.monotonic() - sent) * 1000
            meta, _ = decode_frame(body)
            data += len(body)
            if meta["kind"] in ("key", "delta"):
                frames += 1
                # The first frame is the latest one already captured, which can be old on a static screen.
                if after:
                    latencies.append(meta.get("age_ms", 0) + max(0.0, elapsed_ms - meta.get("wait_ms", 0)) / 2)
                after = meta["seq"]
        client.live_leave(viewer)
        spent = time.monotonic() - started
        return {"fps": round(frames / spent, 2), "kbps": round(data * 8 / 1000 / spent, 1),
                "latency_ms_p50": percentile(latencies, 0.5), "latency_ms_p95": percentile(latencies, 0.95)}
    return work


def commands(client, label, interval=0.1):
    """Issue cheap /v2 commands at a steady pace and record their latency and any failure status."""
    def work(stop):
        latencies, failures, index = [], [], 0
        while not stop.is_set():
            started = time.monotonic()
            try:
                reply = client.command("performance.observations", {}, f"{label}-{index}-{secrets.token_hex(4)}")
                if not reply.get("ok"):
                    failures.append("not_ok")
            except ClientError as error:
                failures.append(f"{error.status}:{error.code}")
            latencies.append((time.monotonic() - started) * 1000)
            index += 1
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
        return {"commands": index, "command_ms_p50": percentile(latencies, 0.5),
                "command_ms_p95": percentile(latencies, 0.95), "command_ms_max": percentile(latencies, 1.0),
                "command_failures": failures}
    return work


def combined(*works):
    def work(stop):
        results = [{} for _ in works]
        threads = [threading.Thread(target=lambda slot=slot, item=item: slot.update(item(stop) or {}))
                   for slot, item in zip(results, works)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        merged = {}
        for value in results:
            for key, item in value.items():
                name, suffix = key, 1
                while name in merged:
                    name, suffix = f"{key}_{suffix}", suffix + 1
                merged[name] = item
        return merged
    return work


def compare(client, connection):
    """Mean per-channel difference between a full-size live frame and a screenshot scaled to the same size."""
    from PIL import Image, ImageChops, ImageStat
    meta, image = decode_frame(client.live_frame("compare-viewer", 0, edge=1920, fps=1, wait_ms=5000, delta=False))
    client.live_leave("compare-viewer")
    shot = Image.open(io.BytesIO(connection.fetch("/v1/screenshot"))).convert("RGB")
    frame = Image.open(io.BytesIO(image)).convert("RGB")
    difference = ImageStat.Stat(ImageChops.difference(frame, shot.resize(frame.size))).mean
    return {"screenshot": list(shot.size), "frame": list(frame.size), "frame_mime": meta.get("mime"),
            "frame_bytes": len(image), "mean_abs_difference": round(sum(difference) / 3, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, choices=("linux", "windows", "macos"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=12.0)
    parser.add_argument("--cpu-percent", type=int, default=10)
    parser.add_argument("--animate-python", default=sys.executable)
    parser.add_argument("--serve", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        return serve(args.target, args.serve, args.cpu_percent)

    work = Path(tempfile.mkdtemp(prefix="live-bench-", dir=os.environ.get("RUNNER_TEMP")))
    token = secrets.token_hex(32)
    (work / "token").write_text(token, encoding="ascii")
    port_file = work / "port"
    child = subprocess.Popen([sys.executable, __file__, "--target", args.target, "--output", str(args.output),
                              "--cpu-percent", str(args.cpu_percent), "--serve", str(port_file)],
                             env={**os.environ, "LIVE_BENCH_DIGEST": hashlib.sha256(token.encode()).hexdigest()})
    animation = None
    report = {"target": args.target, "platform": sys.platform, "cpu_budget_percent": args.cpu_percent}
    try:
        deadline = time.monotonic() + 120
        while not port_file.exists() or not port_file.read_text(encoding="ascii"):
            if child.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("The benchmark session did not start.")
            time.sleep(0.2)
        url = f"http://127.0.0.1:{port_file.read_text(encoding='ascii')}"
        client = Client({"transport": "local", "url": url}, work / "token")
        status = lambda: json.loads(client.fetch("/v2/live/status"))  # noqa: E731
        time.sleep(2)

        report["idle_before"] = window(child.pid, args.seconds)
        report["idle_before"]["live"] = status()
        report["commands_without_viewer"] = window(child.pid, args.seconds / 2, commands(client, "baseline"))
        report["frame_vs_screenshot"] = compare(client, client)

        ready = work / "animation-ready"
        try:
            animation = subprocess.Popen([args.animate_python, "-c", ANIMATION, str(ready),
                                          str(args.seconds * 6 + 30)])
            for _ in range(100):
                if ready.exists():
                    break
                time.sleep(0.1)
            report["animated"] = ready.exists()
        except OSError:
            report["animated"] = False
        time.sleep(1)

        report["one_viewer"] = window(child.pid, args.seconds, watcher(client, "bench-viewer-1", 960, 10))
        report["one_viewer_with_commands"] = window(child.pid, args.seconds, combined(
            watcher(client, "bench-viewer-1", 960, 10), commands(client, "watched")))
        report["four_viewers_with_commands"] = window(child.pid, args.seconds, combined(
            *(watcher(Client({"transport": "local", "url": url}, work / "token"), f"bench-viewer-{n}", 960, 10)
              for n in range(1, 5)),
            commands(client, "crowded")))
        report["thumbnail_viewer"] = window(child.pid, args.seconds, watcher(client, "bench-thumb-1", 360, 1))
        report["live_after_watching"] = status()
        if animation is not None:
            animation.terminate()
            animation.wait(timeout=10)
            animation = None
        time.sleep(3)
        report["idle_after"] = window(child.pid, args.seconds)
        report["idle_after"]["live"] = status()
        report["commands_after_viewers"] = window(child.pid, args.seconds / 2, commands(client, "after"))
        client.close()
    finally:
        if animation is not None:
            animation.kill()
        child.terminate()
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
    checks = {
        "no_capture_thread_before_viewers": report["idle_before"]["live"]["threads_started"] == 0
                                            and report["idle_before"]["live"]["captures"] == 0,
        "capture_stopped_after_viewers": not report["idle_after"]["live"]["capturing"]
                                         and report["idle_after"]["live"]["captures"]
                                         == report["live_after_watching"]["captures"],
        "no_command_failures": not any(report[name].get("command_failures") for name in (
            "commands_without_viewer", "one_viewer_with_commands", "four_viewers_with_commands",
            "commands_after_viewers")),
        "frames_delivered": report["one_viewer"]["fps"] > 0,
    }
    report["checks"] = checks
    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        rows = [("Idle, no viewer", report["idle_before"]), ("One viewer 960px", report["one_viewer"]),
                ("One viewer + commands", report["one_viewer_with_commands"]),
                ("Four viewers + commands", report["four_viewers_with_commands"]),
                ("Thumbnail viewer 360px/1fps", report["thumbnail_viewer"]), ("Idle after viewers", report["idle_after"])]
        lines = [f"### Live view · {args.target}", "",
                 "| Phase | CPU % of a core | Memory MiB | FPS | Latency p50/p95 ms | kb/s | Command p50/p95 ms |",
                 "| --- | --- | --- | --- | --- | --- | --- |"]
        for name, value in rows:
            lines.append(f"| {name} | {value['cpu_percent']} | {value['memory_mib']} | {value.get('fps', '')} | "
                         f"{value.get('latency_ms_p50', '')}/{value.get('latency_ms_p95', '')} | "
                         f"{value.get('kbps', '')} | {value.get('command_ms_p50', '')}/{value.get('command_ms_p95', '')} |")
        lines += ["", f"Frame vs. screenshot: `{json.dumps(report['frame_vs_screenshot'])}`",
                  f"Checks: `{json.dumps(checks)}`", ""]
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
