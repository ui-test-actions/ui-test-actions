"""Synthetic live-view soak: churn, eight viewers, mixed command bursts, takeover storms and leak checks.

    python verification/live_view_torture.py --cycles 500 --viewers 8 --seconds 120 --output torture.json

The session runs in this process with a fake PNG backend, so no display, emulator or device is involved and every
number is labelled synthetic. The report records response status counts, command latency, thread and descriptor
counts, tracemalloc peak and plateau, and the live counters. Correctness checks fail the run; slow performance is
only recorded, never treated as a failure.
"""

import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import sys
import tempfile
import threading
import time
import tracemalloc
import zlib
from http.client import HTTPConnection, RemoteDisconnected

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from live import decode_frame  # noqa: E402
from ios_physical_driver import RemotePhysicalIosDriver  # noqa: E402
from session import Session  # noqa: E402

MASK = "::add-mask::"


def png(width, height, rgb=(12, 24, 36)):
    raw = (b"\x00" + bytes(rgb) * width) * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 1))
            + chunk(b"IEND", b""))


class FakeDevice:
    """A frame source that changes only when the soak asks for it, with no overlap with commands."""

    live_policy = {"exclusive": True, "min_interval": 0.01, "duty": 1.0, "quiet": 0.0}

    def __init__(self, capture_s=0.0, size=(96, 64), unsupported=None):
        self.capture_s = capture_s
        self.size = size
        self.color = [12, 24, 36]
        self.captures = 0
        self.calls = 0
        self.busy = threading.Lock()
        if unsupported is not None:
            self.live_unsupported = unsupported

    def capabilities(self):
        return ["pointer.click", "tree.snapshot"]

    def execute(self, command, params):
        self.calls += 1
        return {"nodes": []} if command == "tree.snapshot" else {"applied": True}

    def capture(self):
        with self.busy:
            self.captures += 1
            if self.capture_s:
                time.sleep(self.capture_s)
            return png(*self.size, self.color)

    def pointer(self, kind, points, seconds):
        self.calls += 1

    def type_text(self, text):
        self.calls += 1


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def percentile(values, share):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(share * len(ordered)))], 1)


def open_fds():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def capture_threads():
    return [thread for thread in threading.enumerate()
            if thread.name == "uita-live-capture" and thread.is_alive()]


class Tally:
    def __init__(self):
        self.lock = threading.Lock()
        self.statuses = {}
        self.errors = {}
        self.commands = 0
        self.command_ms = []
        self.takeover = {"required": 0, "expired": 0, "accepted": 0}

    def status(self, code, error_code=None):
        with self.lock:
            self.statuses[code] = self.statuses.get(code, 0) + 1
            if error_code:
                self.errors[error_code] = self.errors.get(error_code, 0) + 1

    def command(self, milliseconds, ok):
        with self.lock:
            self.commands += 1
            self.command_ms.append(milliseconds)
            if not ok:
                self.errors["command_failed"] = self.errors.get("command_failed", 0) + 1

    def takeover_event(self, name):
        with self.lock:
            self.takeover[name] = self.takeover.get(name, 0) + 1


class LiveServer:
    def __init__(self, token_file, *, max_viewers=8, cpu_percent=10, device=None):
        self.token = Path(token_file).read_text(encoding="utf-8").strip()
        self.local = threading.local()
        if not 0 < len(self.token) == 64:
            raise SystemExit("The token file must contain one 64-character token.")
        self.device = device or FakeDevice()
        self.server = Session(hashlib.sha256(self.token.encode()).hexdigest(), self.device, "fake", self.device,
                              live={"max_viewers": max_viewers, "cpu_percent": cpu_percent})
        self.server.size = self.device.size
        self.server.deadline = time.monotonic() + 3600
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02},
                                       daemon=True)
        self.thread.start()

    def call(self, method, path, body=None, *, token=None, timeout=20):
        headers = {"Authorization": "Bearer " + (token or self.token)}
        if body is not None:
            headers["Content-Type"] = "application/json"
        # One keep-alive connection per thread, like agent.Client's pool. A fresh connection per request leaves
        # every closed socket in TIME_WAIT and exhausts Windows' ephemeral ports within a minute of this soak.
        payload = json.dumps(body) if body is not None else None
        for attempt in range(2):
            connection = getattr(self.local, "connection", None)
            reused = connection is not None
            if connection is None:
                connection = self.local.connection = HTTPConnection("127.0.0.1", self.server.server_port)
            connection.timeout = timeout
            if connection.sock is not None:
                connection.sock.settimeout(timeout)
            try:
                connection.request(method, path, body=payload, headers=headers)
                response = connection.getresponse()
                status = response.status
                data = response.read()
            except (ConnectionError, RemoteDisconnected):  # BrokenPipe, Reset, and Aborted on Windows (10053)
                connection.close()
                self.local.connection = None
                # The server closed an idle kept-alive connection before this request; reconnect once, as
                # agent.Client does. A fresh connection that fails is a real error.
                if reused and attempt == 0:
                    continue
                raise
            except BaseException:
                connection.close()
                self.local.connection = None
                raise
            if response.will_close:
                connection.close()
                self.local.connection = None
            return status, data

    def release(self):
        """Close this thread's keep-alive connection."""
        connection = getattr(self.local, "connection", None)
        if connection is not None:
            connection.close()
            self.local.connection = None

    def closing(self, target):
        """Wrap a worker so its connection closes when the thread ends, not whenever it is collected."""
        def run(*args):
            try:
                target(*args)
            finally:
                self.release()
        return run

    def frame(self, viewer, after=0, *, wait=500, edge=640, fps=15):
        query = f"viewer={viewer}&after={after}&edge={edge}&fps={fps}&wait={wait}&delta=1"
        return self.call("GET", "/v2/live/frame?" + query, timeout=wait / 1000 + 20)

    def leave(self, viewer):
        return self.call("POST", "/v2/live/leave", {"viewer": viewer})

    def action(self, request_id):
        return self.call("POST", "/v2/action", {
            "request_id": request_id, "command": "pointer.click", "params": {"x": 2, "y": 3},
        })

    def status(self):
        status, data = self.call("GET", "/v2/live/status")
        return status, json.loads(data) if status == 200 else {}

    def raw_wait(self, viewer, after, wait=10000):
        connection = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=10)
        connection.sendall((f"GET /v2/live/frame?viewer={viewer}&after={after}&edge=640&fps=8"
                            f"&wait={wait}&delta=0 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                            f"Authorization: Bearer {self.token}\r\n\r\n").encode())
        return connection

    def close(self):
        self.release()
        self.server.live.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=20)


def describe(error):
    """Type, errno and a short message, so a failed soak says what went wrong without a rerun."""
    errno = getattr(error, "winerror", None) or getattr(error, "errno", None)
    return f"{type(error).__name__}{f' [{errno}]' if errno else ''}: {str(error)[:120]}"


def run_cycles(server, tally, cycles, memory_marks):
    status, body = server.frame("prime-0001", wait=3000)
    prime = decode_frame(body)[0] if status == 200 else {"seq": 0}
    status, _ = server.leave("prime-0001")
    tally.status(status)
    completed = 0
    for index in range(1, cycles + 1):
        name = f"soak-{index:05d}"
        mode = index % 3
        if mode == 0:
            connection = server.raw_wait(name, prime["seq"])
            if not wait_until(lambda: _pending(server, name), 5):
                tally.status(599, "viewer_never_waiting")
                connection.close()
                continue
            connection.close()
            status, _ = server.frame(name, wait=0)
            tally.status(status)
            status, _ = server.leave(name)
            tally.status(status)
        elif mode == 1:
            for _ in range(2):
                status, _ = server.frame(name, wait=0)
                tally.status(status)
            status, _ = server.leave(name)
            tally.status(status)
        else:
            status, _ = server.frame(name, wait=0)
            tally.status(status)
            status, _ = server.leave(name)
            tally.status(status)
        completed += 1
        if index % 25 == 0:
            gc.collect()
            memory_marks[index] = tracemalloc.get_traced_memory()[0]
    return completed


def _pending(server, name):
    with server.server.live.cond:
        state = server.server.live.viewers.get(name)
        return bool(state is not None and state.pending)


def run_burst(args, server, tally, checks, summary):
    stop = threading.Event()
    viewer_errors = []
    frames = [0]
    frame_lock = threading.Lock()
    watchers = []

    def watch(name):
        after = 0
        while not stop.is_set():
            try:
                status, body = server.frame(name, after)
                tally.status(status)
                if status == 200:
                    meta, _ = decode_frame(body)
                    after = meta["seq"]
                    if meta["kind"] in ("key", "delta"):
                        with frame_lock:
                            frames[0] += 1
                elif status != 429:
                    viewer_errors.append(status)
            except Exception as error:  # noqa: BLE001 - the summary counts, the check fails
                viewer_errors.append(describe(error))
                return
        server.leave(name)

    for index in range(args.viewers):
        watcher = threading.Thread(target=server.closing(watch), args=(f"viewer-{index:04d}",), daemon=True)
        watcher.start()
        watchers.append(watcher)

    errors = []
    lock = threading.Lock()

    def reader():
        while not stop.is_set():
            try:
                status, _ = server.call("GET", "/v2/live/status")
                tally.status(status)
                if status >= 500:
                    raise AssertionError(f"status {status}")
            except Exception as error:  # noqa: BLE001
                with lock:
                    errors.append(describe(error))
                return
            time.sleep(0.01)

    def mutator():
        index = 0
        while not stop.is_set():
            started = time.monotonic()
            request_id = f"soak-{threading.get_ident()}-{index}-{secrets.token_hex(4)}"
            try:
                status, _ = server.action(request_id)
                elapsed = (time.monotonic() - started) * 1000
                tally.status(status)
                tally.command(elapsed, status == 200)
                if status != 200:
                    raise AssertionError(f"status {status}")
            except Exception as error:  # noqa: BLE001
                with lock:
                    errors.append(describe(error))
                return
            index += 1
            time.sleep(0.02)

    workers = [threading.Thread(target=server.closing(reader), daemon=True) for _ in range(2)]
    # One mutator, like one automation client. Two would collide with each other: the session runs one command at a
    # time and answers the second with a retryable session_busy, which would hide whether live capture caused one.
    workers.append(threading.Thread(target=server.closing(mutator), daemon=True))

    def animate():
        # Keep the synthetic screen changing so viewers exercise key frames and deltas, not only idle polls.
        colors = [(12, 24, 36), (40, 80, 120), (120, 80, 40), (200, 60, 60), (60, 200, 120)]
        index = 0
        while not stop.is_set():
            index = (index + 1) % len(colors)
            server.device.color = list(colors[index])
            time.sleep(0.12)

    workers.append(threading.Thread(target=animate, daemon=True))
    for worker in workers:
        worker.start()
    started = time.monotonic()
    peak_threads = threading.active_count()
    try:
        while time.monotonic() - started < args.seconds:
            time.sleep(0.2)
            peak_threads = max(peak_threads, threading.active_count())
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=10)
        for watcher in watchers:
            watcher.join(timeout=15)
    summary["burst"] = {
        "seconds": round(time.monotonic() - started, 1), "viewers": args.viewers,
        "frames_delivered": frames[0], "peak_threads": peak_threads,
        "viewer_errors": viewer_errors[:10], "errors": errors[:10],
    }
    checks["burst_ran"] = frames[0] > 0 and tally.commands > 0
    checks["burst_without_command_errors"] = not errors
    checks["burst_without_viewer_errors"] = not viewer_errors


def run_takeover_storm(server, tally, checks, state_dir):
    os.environ["UITA_STATE_DIR"] = state_dir
    click = {"action": "click", "x": 4, "y": 5}
    for _ in range(20):
        status, data = server.call("POST", "/v1/takeover/start", {"reason": "soak", "ttl_ms": 60000})
        tally.status(status)
        if status != 200:
            checks["takeover_storm"] = False
            return
        hold = json.loads(data)["hold_id"]
        status, data = server.call("POST", "/v2/live/input", {**click, "hold_id": "0" * 16})
        code = json.loads(data).get("error", {}).get("code")
        tally.status(status, code)
        tally.takeover_event("required" if code == "takeover_required" else "unexpected")
        status, data = server.call("POST", "/v2/live/input", {**click, "hold_id": hold})
        tally.status(status)
        tally.takeover_event("accepted")
        status, data = server.call("POST", "/v1/takeover/release", {"hold_id": hold})
        tally.status(status)
        status, data = server.call("POST", "/v2/live/input", {**click, "hold_id": hold})
        code = json.loads(data).get("error", {}).get("code")
        tally.status(status, code)
        if code in ("takeover_required", "takeover_expired"):
            tally.takeover_event(code[len("takeover_"):])
    checks["takeover_storm"] = (tally.takeover.get("accepted") == 20
                                and not tally.takeover.get("unexpected")
                                and tally.takeover.get("required", 0) >= 20)


def run_unsupported(args, token_file, tally, checks, summary):
    device = FakeDevice(unsupported="Live view is not available for this backend.")
    server = LiveServer(token_file, max_viewers=args.viewers, device=device)
    responses = []
    try:
        def burst():
            for index in range(10):
                status, _ = server.frame("ios-viewer", wait=1000)
                responses.append(status)
                status, _ = server.call("GET", "/v2/live/overlay")
                responses.append(status)
                status, _ = server.call("POST", "/v2/live/input",
                                        {"hold_id": "1" * 16, "action": "click", "x": 1, "y": 1})
                responses.append(status)

        workers = [threading.Thread(target=server.closing(burst), daemon=True) for _ in range(5)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=20)
        status, report = server.status()
        summary["unsupported"] = {
            "responses": len(responses), "statuses": sorted(set(responses)),
            "threads_started": report.get("threads_started"), "viewers": report.get("viewers"),
            "capturing": report.get("capturing"), "captures": device.captures,
        }
        for code in responses:
            tally.status(code, "unsupported_command" if code == 422 else None)
        checks["unsupported_backend_rejected"] = (
            len(responses) == 150 and set(responses) == {422} and report.get("threads_started") == 0
            and report.get("viewers") == 0 and not report.get("capturing") and device.captures == 0)
    finally:
        server.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cycles", type=int, default=500)
    parser.add_argument("--viewers", type=int, default=8, choices=range(1, 9))
    parser.add_argument("--seconds", type=float, default=120.0)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, help="Reuse a workflow-provided token file instead of a random one.")
    args = parser.parse_args(argv)

    work = tempfile.mkdtemp(prefix="live-torture-", dir=os.environ.get("RUNNER_TEMP") or None)
    token_file = args.token_file
    if token_file is None:
        token_file = Path(work, "token")
        token = secrets.token_hex(32)
        token_file.write_text(token, encoding="utf-8")
        try:
            os.chmod(token_file, 0o600)
        except OSError:
            pass
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Actions hides this line and masks the value; anywhere else it would only print the token.
            print(MASK + token, flush=True)

    tracemalloc.start()
    server = LiveServer(token_file, max_viewers=args.viewers)
    tally = Tally()
    checks = {}
    summary = {"synthetic": True, "backend": "fake PNG device (no display, no device)", "platform": sys.platform,
               "cycles_requested": args.cycles, "viewers": args.viewers, "seconds": args.seconds}
    try:
        time.sleep(0.5)
        idle_status, idle = server.status()
        tally.status(idle_status)
        summary["idle_before"] = idle
        baseline_threads = threading.active_count()
        baseline_fds = open_fds()
        checks["idle_no_capture"] = (idle.get("threads_started") == 0 and idle.get("captures") == 0
                                     and not idle.get("capturing"))

        live_module = sys.modules["live"]
        previous_linger, previous_ttl = live_module.IDLE_LINGER_S, live_module.VIEWER_TTL_S
        memory_marks = {}
        cycle_started = time.monotonic()
        try:
            live_module.IDLE_LINGER_S, live_module.VIEWER_TTL_S = 0.25, 0.4
            completed = run_cycles(server, tally, args.cycles, memory_marks)
        finally:
            live_module.IDLE_LINGER_S, live_module.VIEWER_TTL_S = previous_linger, previous_ttl
        summary["cycles"] = {"seconds": round(time.monotonic() - cycle_started, 1), "completed": completed,
                             "marks": {str(key): value for key, value in sorted(memory_marks.items())}}
        checks["churn_completed"] = completed == args.cycles
        wait_until(lambda: server.server.live.status_report()["viewers"] == 0, 10)

        run_burst(args, server, tally, checks, summary)
        run_takeover_storm(server, tally, checks, os.path.join(work, "state"))
        run_unsupported(args, token_file, tally, checks, summary)

        checks["no_server_errors"] = not [code for code in tally.statuses if code >= 500]
        checks["no_503_or_504"] = not any(code in tally.statuses for code in (503, 504))
        checks["no_session_busy"] = "session_busy" not in tally.errors
        wait_until(lambda: server.server.live.status_report()["viewers"] == 0, 10)
        wait_until(lambda: not server.server.live.status_report()["capturing"], 10)
        final_status, final = server.status()
        tally.status(final_status)
        summary["live_after"] = final
        checks["viewers_drained"] = final.get("viewers") == 0
        checks["capture_retired"] = not final.get("capturing")
        checks["slots_restored"] = server.server.live.slots._value == args.viewers * 2
        checks["no_capture_threads_left"] = wait_until(lambda: not capture_threads(), 15)
        checks["threads_started_bounded"] = final.get("threads_started", 0) <= args.cycles + args.viewers + 100
        after_threads = threading.active_count()
        after_fds = open_fds()
        summary["threads"] = {"baseline": baseline_threads, "after": after_threads,
                              "peak": summary.get("burst", {}).get("peak_threads")}
        summary["fds"] = {"baseline": baseline_fds, "after": after_fds}
        if baseline_fds is not None and after_fds is not None:
            checks["fds_stable"] = after_fds <= baseline_fds + 32
        plateau_start = memory_marks.get(50) or memory_marks.get(max(memory_marks), 0)
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
        summary["tracemalloc"] = {"plateau_start_bytes": plateau_start, "current_bytes": current, "peak_bytes": peak,
                                  "plateau_growth_bytes": max(0, current - plateau_start)}
        checks["memory_plateau"] = current - plateau_start <= 8 * 1024 * 1024
    finally:
        server.close()
        tracemalloc.stop()

    summary["http_status"] = dict(sorted(tally.statuses.items()))
    summary["error_codes"] = dict(sorted(tally.errors.items()))
    summary["commands"] = {
        "count": tally.commands,
        "p50_ms": percentile(tally.command_ms, 0.5),
        "p95_ms": percentile(tally.command_ms, 0.95),
        "max_ms": percentile(tally.command_ms, 1.0),
    }
    summary["takeover"] = tally.takeover
    summary["checks"] = checks
    args.output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    write_step_summary(summary)
    return 0 if all(checks.values()) else 1


def write_step_summary(summary):
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    statuses = ", ".join(f"{code}:{count}" for code, count in summary["http_status"].items())
    errors = ", ".join(f"{code}:{count}" for code, count in summary["error_codes"].items()) or "none"
    checks = "<br>".join(f"{name}: {value}" for name, value in summary["checks"].items())
    lines = [
        f"### Live view torture · {summary['platform']} (synthetic fake PNG backend)", "",
        "| Measure | Value |", "| --- | --- |",
        f"| Cycles | {summary['cycles']['completed']} in {summary['cycles']['seconds']} s |",
        f"| Viewers in burst | {summary['viewers']} for {summary['seconds']} s |",
        f"| Frames delivered | {summary.get('burst', {}).get('frames_delivered')} |",
        f"| Commands | {summary['commands']['count']} · p50/p95/max "
        f"{summary['commands']['p50_ms']}/{summary['commands']['p95_ms']}/{summary['commands']['max_ms']} ms |",
        f"| HTTP statuses | {statuses} |",
        f"| Error codes | {errors} |",
        f"| Threads | {summary['threads']} |",
        f"| FDs | {summary['fds']} |",
        f"| tracemalloc | {summary['tracemalloc']} |",
        f"| Takeover | {summary['takeover']} |",
        "", f"Checks: {checks}", "",
    ]
    with open(target, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
