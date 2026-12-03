"""Compare isolated revisions on deterministic snapshot, trace and loopback workloads."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import gc
import hashlib
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from types import SimpleNamespace
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def fixture(count):
    # Each screen section includes a nested hierarchy and localized labels.
    return {"snapshot_id": "before", "nodes": [
        {"id": str(i), "parent_id": str(i - 1) if i % 64 else None,
         "role": "button" if i % 4 == 0 else "text", "label": f"Item {i} شاشة",
         "bounds": {"x": 0, "y": 0, "width": 20, "height": 20}}
        for i in range(count)]}


def distribution(times, elapsed):
    times.sort()
    def percentile(p):
        return round(times[math.ceil(len(times) * p) - 1] * 1000, 5)
    return {"n": len(times), "p50_ms": percentile(.50), "p95_ms": percentile(.95),
            "p99_ms": percentile(.99), "ops_s": round(len(times) / elapsed, 2)}


def timed(fn, count):
    times = []
    for _ in range(count):
        start = time.perf_counter()
        fn()
        times.append(time.perf_counter() - start)
    return times


def measure(fn, count):
    fn()
    times = timed(fn, count)
    row = distribution(times, sum(times))
    gc.collect()
    tracemalloc.start()
    for _ in range(5):
        fn()
    gc.collect()
    steady, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return dict(row, retained_kib=round(steady / 1024, 2), peak_kib=round(peak / 1024, 2))


def run(root, repeats, count):
    sys.path.insert(0, str(root))
    from agent import Client
    from interaction_trace import InteractionTrace
    from measure import measurements
    from session import Session
    from snapshot_engine import build_compact_snapshot, SnapshotHistory, diff_snapshots
    from transports import ListenerTransport
    from tunnel import Tunnel

    raw = fixture(count)
    changed = dict(raw, snapshot_id="after", nodes=list(raw["nodes"]))
    changed["nodes"][-1] = dict(changed["nodes"][-1], enabled=False)
    def build():
        return build_compact_snapshot(raw, generation=1)
    compact = build()
    history = SnapshotHistory()
    entry = history.record(raw, compact)
    ref = next(reversed(entry["ref_to_node_id"]))
    public = {k: v for k, v in compact.items() if not k.startswith("_")}
    def encode():
        return json.dumps(public, separators=(",", ":"), ensure_ascii=False).encode()
    def diff():
        return diff_snapshots(entry, changed, curr_generation=2)
    trace = InteractionTrace(SimpleNamespace(target="linux", id="bench"))
    trace.start()
    def record():
        if len(trace.events) == 200:
            trace.stop()
            trace.start()
        trace.command("text.insert", {"text": "private"})

    observations = {"actions": [{"ok": True, "command": "element.click", "milliseconds": i}
                                for i in range(500)]}
    cases = {"build": build, "diff": diff, "resolve": lambda: history.resolve_ref(ref),
             "serialize": encode, "trace": record, "measure": lambda: measurements(observations, [])}
    payload = encode()
    semantic_digest = hashlib.sha256(json.dumps([compact, diff()], sort_keys=True).encode()).hexdigest()
    rows = {name: measure(fn, repeats) for name, fn in cases.items()}
    with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
        work = Path(directory)
        connector = Tunnel(work / "unused", 12345, work)
        connector.log.write_bytes(b"x" * 262144)
        rows["tunnel_tail"] = measure(connector.read_tail, repeats)
        token = "1" * 64
        path = work / "token"
        path.write_text(token)
        clients = []
        for _ in range(4):
            transport = ListenerTransport()
            server = Session(hashlib.sha256(token.encode()).hexdigest(), None, "linux", transport=transport)
            server.automation.latest_screenshot = b"x" * (1024 * 1024)
            server.deadline = time.monotonic() + 600
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
            thread.start()
            cleanup.callback(server.server_close)
            cleanup.callback(thread.join)
            cleanup.callback(server.shutdown)
            address = transport.start(server, lambda: False)
            client = Client({"url": address, "transport": "local", "session_id": server.id}, path)
            clients.append(client)
            cleanup.callback(client.close)
        def request(client):
            return json.loads(client.fetch("/v2/capabilities"))
        rows["http"] = measure(lambda: request(clients[0]), repeats)
        rows["http_1mib"] = measure(lambda: clients[0].fetch("/v2/screenshot/latest"), repeats)
        for client in clients:
            request(client)
        def fds():
            return len(os.listdir("/proc/self/fd")) if Path("/proc/self/fd").exists() else None
        before = fds()
        with ThreadPoolExecutor(4) as pool:
            start = time.perf_counter()
            batches = list(pool.map(lambda c: timed(lambda: request(c), repeats), clients))
            elapsed = time.perf_counter() - start
        rows["http_4_sessions"] = distribution(sum(batches, []), elapsed)
        after = fds()
    return {"nodes": count, "bytes": len(payload), "tokens_est_bytes_div_4": math.ceil(len(payload)/4),
            "semantic_sha256": semantic_digest, "active_fd_delta": after-before if before is not None else None,
            "results": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-baseline")
    parser.add_argument("--output-json", type=Path)
    parser.add_argument("--nodes", type=int, default=3000)
    parser.add_argument("--repeats", type=int, default=100)
    parser.add_argument("--worker-root", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if min(args.nodes, args.repeats) < 1:
        parser.error("nodes and repeats must be positive")
    if args.worker_root:
        print(json.dumps(run(args.worker_root, args.repeats, args.nodes)))
        return
    def worker(root):
        cmd = [sys.executable, "-B", __file__, "--worker-root", str(root), "--repeats",
               str(args.repeats), "--nodes", str(args.nodes)]
        return json.loads(subprocess.check_output(cmd, env=dict(os.environ, PYTHONHASHSEED="0")))
    result = {}
    if args.compare_baseline:
        with tempfile.TemporaryDirectory() as tmp:
            archive = subprocess.check_output(["git", "archive", "--format=zip", args.compare_baseline], cwd=ROOT)
            with ZipFile(io.BytesIO(archive)) as files:
                files.extractall(tmp)
            result[args.compare_baseline] = worker(tmp)
    result["current"] = worker(ROOT)
    report = json.dumps(result, indent=2)
    print(report)
    if args.output_json:
        args.output_json.write_text(report + "\n")


if __name__ == "__main__":
    main()
