"""Measure live view on a real iOS Simulator (AXe and UitaXCTestRunner) and on macOS itself.

    python verification/live_view_ios_simulator.py --mode ios --backend axe \
        --device <UDID> --axe /path/to/axe --app dev.uitest.fixture \
        --output live-view-ios-simulator.json
    python verification/live_view_ios_simulator.py --mode desktop --output live-view-macos-desktop.json

The session runs in a child process with the real CoreSimulator/desktop capture backend. This process plays the
viewers and the automation client, and reads the child's CPU time, resident memory and thread list from the operating
system. Phases: idle with no viewer, the command mix without a viewer (baseline), one viewer, one viewer plus the same
commands, four viewers plus commands, a system-sheet probe while two viewers watch, and idle after every viewer left.

The measured CPU is the session's Python process only. AXe, `xcrun simctl` and the XCTest runner run as separate
processes and their CPU is not included; the JSON records that scope explicitly. macOS `ps` reports CPU time with
about one second of resolution, so short phases are coarse by construction.

Token handling: this script mints its own token with `secrets.token_hex(32)`, emits the workflow mask command only on
GitHub Actions, writes the token to a 0o600 file under RUNNER_TEMP, and passes only its SHA-256 digest to the child.
Nothing else prints the token.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

from agent import Client, ClientError  # noqa: E402
from live import decode_frame  # noqa: E402
from live_view_benchmark import ANIMATION, combined, percentile, window  # noqa: E402

APP_DEFAULT = "dev.uitest.fixture"
DEEPLINK_SCHEME = "ui-test-fixture"
EDGE = 960
FPS = 10
FRAME_WAIT_MS = 2000
METRICS_INTERVAL_S = 0.4
COMMAND_PHASES = ("commands_without_viewer", "one_viewer_with_commands", "four_viewers_with_commands")
# A command failure the live view itself can cause: the session lock is never supposed to surface as busy.
LIVE_FAULT_CODES = frozenset({"session_busy", "live_viewers_full"})
LIVE_FAULT_STATUSES = frozenset({503, 504})

COMMAND_CYCLE = (
    "performance.observations",
    "screenshot.capture",
    "device.biometric",
    "tree.snapshot",
    "tap",
    "device.biometric.match",
    "swipe",
    "text",
)


# --------------------------------------------------------------------------------------------------------------------
# Child process: serve one real session
# --------------------------------------------------------------------------------------------------------------------

def _device_info(client):
    try:
        reply = client.command("device.info", {}, "live-bench-info-" + secrets.token_hex(3))
        return reply.get("result") or {}
    except ClientError:
        return {}


def _geometry(client):
    """Tap the fixture's Apply button and swipe the row list, using the app's real bounds when they are readable."""
    viewport = {"width": 393, "height": 852}
    info = _device_info(client)
    if isinstance(info.get("viewport"), dict):
        viewport = {**viewport, **info["viewport"]}
    width, height = int(viewport.get("width") or 393), int(viewport.get("height") or 852)
    tap = (width // 2, int(height * 0.35))
    source = "viewport_estimate"
    try:
        reply = client.command("element.find", {"selector": {"text": "Apply change"}},
                               "live-bench-find-" + secrets.token_hex(3))
        nodes = (reply.get("result") or {}).get("nodes") or []
        bounds = (nodes[0] or {}).get("bounds") if nodes else None
        if isinstance(bounds, dict) and bounds.get("width"):
            tap = (int(bounds["x"]) + int(bounds["width"]) // 2, int(bounds["y"]) + int(bounds["height"]) // 2)
            source = "element_bounds"
    except (ClientError, IndexError, KeyError, TypeError, ValueError):
        pass
    return {
        "viewport": [width, height],
        "tap": list(tap),
        "tap_source": source,
        "swipe": [width // 2, int(height * 0.72), width // 2, int(height * 0.40)],
    }


class CommandRunner:
    """Issue commands at the caller's pace and record each latency and failure by command name."""

    def __init__(self):
        self.by_name = {}
        self.latencies = []
        self.failures = []
        self.optional_failures = []
        self.count = 0

    def run(self, client, name, params, *, optional=False):
        started = time.monotonic()
        self.count += 1
        request_id = f"live-{name.replace('.', '-')}-{self.count}-{secrets.token_hex(3)}"
        try:
            reply = client.command(name, params, request_id)
            result = reply.get("result") or {}
        except ClientError as error:
            elapsed = (time.monotonic() - started) * 1000
            failure = {"command": name, "status": error.status, "code": error.code,
                       "optional": optional, "ms": round(elapsed, 1)}
            (self.optional_failures if optional else self.failures).append(failure)
            return None
        except OSError as error:
            elapsed = (time.monotonic() - started) * 1000
            failure = {"command": name, "status": None, "code": type(error).__name__,
                       "optional": optional, "ms": round(elapsed, 1)}
            (self.optional_failures if optional else self.failures).append(failure)
            return None
        elapsed = (time.monotonic() - started) * 1000
        self.latencies.append(elapsed)
        entry = self.by_name.setdefault(name, [])
        entry.append(elapsed)
        return result

    def report(self):
        by_name = {}
        for name, values in self.by_name.items():
            by_name[name] = {"count": len(values), "p50": percentile(values, 0.5),
                             "p95": percentile(values, 0.95), "max": percentile(values, 1.0)}
        return {
            "commands": self.count,
            "command_ms_p50": percentile(self.latencies, 0.5) if self.latencies else None,
            "command_ms_p95": percentile(self.latencies, 0.95) if self.latencies else None,
            "command_ms_max": percentile(self.latencies, 1.0) if self.latencies else None,
            "command_latency_by_name": by_name,
            "command_failures": self.failures,
            "optional_failures": self.optional_failures,
        }


def typed_probe(client, runner, label):
    """Type a random ASCII value into the fixture field and read it back, exactly as ios-typed-text does."""
    field = {"resource_id": "fixture.field"}
    text = f"live {label} {secrets.token_hex(4)}"
    found = runner.run(client, "element.find", {"selector": field})
    if not found or not (found.get("nodes") or []):
        return {"ok": False, "reason": "field_missing", "text": text}
    typed = runner.run(client, "text.insert", {"text": text, "method": "native", "selector": field, "replace": True})
    if typed is None:
        return {"ok": False, "reason": "insert_failed", "text": text}
    after = runner.run(client, "element.find", {"selector": field})
    nodes = (after or {}).get("nodes") or []
    node = nodes[0] if nodes else {}
    held = str(node.get("value") or node.get("text") or "")
    return {"ok": held == text, "text": text, "read_back": held, "reason": None if held == text else "different",
            "text_verification": typed.get("text_verification")}


def _command_params(cycle_name, geometry, label):
    if cycle_name == "screenshot.capture":
        return cycle_name, {"bind_snapshot": False, "wait_stable_ms": 0, "timeout_ms": 4000}
    if cycle_name == "tree.snapshot":
        return cycle_name, {"limit": 800}
    if cycle_name == "tap":
        return "pointer.click", {"x": geometry["tap"][0], "y": geometry["tap"][1]}
    if cycle_name == "swipe":
        x, y, end_x, end_y = geometry["swipe"]
        return "pointer.swipe", {"x": x, "y": y, "end_x": end_x, "end_y": end_y, "duration_ms": 300}
    if cycle_name == "text":
        return "text.insert", {"text": f"live {label} {secrets.token_hex(3)}", "method": "native",
                               "selector": {"resource_id": "fixture.field"}, "replace": True}
    if cycle_name == "device.biometric":
        return "device.biometric", {"action": "enroll", "biometry": "face"}
    if cycle_name == "device.biometric.match":
        return "device.biometric", {"action": "match", "biometry": "face"}
    return cycle_name, {}


def ios_command_work(client, geometry, label):
    """One phase of the real command mix: a typed-text read-back first, then the cycle until the window ends."""

    def work(stop):
        runner = CommandRunner()
        typed = typed_probe(client, runner, label)
        while not stop.is_set():
            for cycle_name in COMMAND_CYCLE:
                if stop.is_set():
                    break
                name, params = _command_params(cycle_name, geometry, label)
                runner.run(client, name, params)
                time.sleep(0.05)
        result = runner.report()
        result["typed_readback"] = typed
        return result
    return work


def system_sheet_work(client, app):
    """Open the fixture's real Photos permission sheet, observe it, and leave the app usable again. Never required."""

    def work(stop):
        runner = CommandRunner()
        # On a Simulator the system dispatches the URL, so no app id is passed (mobile-environment.py does the same).
        started_deeplink = runner.run(client, "app.deeplink",
                                      {"url": f"{DEEPLINK_SCHEME}://request-photos"}, optional=True)
        observed = {"deeplink_ok": started_deeplink is not None, "present": False, "type": None, "title": None,
                    "buttons": [], "dismissed": None, "cleared": None}
        deadline = time.monotonic() + 8
        while not stop.is_set() and time.monotonic() < deadline:
            info = runner.run(client, "alert.present", {}, optional=True)
            if info and info.get("present"):
                observed.update(present=True, type=info.get("type"), title=info.get("title"),
                                buttons=[button.get("label") for button in info.get("buttons") or []])
                break
            time.sleep(0.4)
        if observed["present"]:
            denied = runner.run(client, "alert.deny", {"timeout_ms": 8000}, optional=True)
            after = runner.run(client, "alert.present", {}, optional=True)
            observed["dismissed"] = bool(denied is not None and after is not None and not after.get("present"))
        # A TCC change plus a relaunch clears the sheet even when the accessibility tree could not see it, and leaves
        # the fixture in a known state for the phases that follow (verification/mobile-environment.py uses this path).
        denied_state = runner.run(client, "app.permission.set",
                                  {"id": app, "permission": "photos", "state": "denied"}, optional=True)
        restarted = runner.run(client, "app.restart", {"id": app, "timeout_ms": 30000}, optional=True)
        observed["cleared"] = bool(denied_state is not None and restarted is not None)
        result = runner.report()
        result.update(observed)
        return result
    return work


def crowd(clients, names, *, edge=EDGE, fps=FPS, wait_ms=FRAME_WAIT_MS):
    """Poll live frames from every viewer like the browser player and aggregate rate, latency and bandwidth."""

    def work(stop):
        slots = [{} for _ in clients]

        def view(client, name, slot):
            after, frames, key_frames, delta_frames, data = 0, 0, 0, 0, 0
            latencies, errors, started = [], [], time.monotonic()
            while not stop.is_set():
                sent = time.monotonic()
                try:
                    body = client.live_frame(name, after, edge=edge, fps=fps, wait_ms=wait_ms)
                except (ClientError, ValueError, OSError) as error:
                    errors.append(f"{type(error).__name__}:{getattr(error, 'code', None) or error}")
                    time.sleep(0.1)
                    continue
                elapsed_ms = (time.monotonic() - sent) * 1000
                try:
                    meta, _ = decode_frame(body)
                except ValueError as error:
                    errors.append(f"decode:{error}")
                    continue
                data += len(body)
                if meta.get("kind") in ("key", "delta"):
                    frames += 1
                    key_frames += meta["kind"] == "key"
                    delta_frames += meta["kind"] == "delta"
                    # Frame age as a viewer sees it: the server-side age plus half the round trip after the answer.
                    if after:
                        latencies.append(meta.get("age_ms", 0) + max(0.0, elapsed_ms - meta.get("wait_ms", 0)) / 2)
                    after = meta.get("seq") or after
            left_at = time.monotonic()
            try:
                client.live_leave(name)
            except (ClientError, OSError):
                pass
            # Windows' monotonic clock ticks every 15.6 ms; a floor keeps a burst of frames from reading as 0 fps.
            spent = max(left_at - started, 0.001)
            slot.update({"frames": frames, "key_frames": key_frames, "delta_frames": delta_frames,
                         "fps": round(frames / spent, 2),
                         "kbps": round(data * 8 / 1000 / spent, 1),
                         "started": started, "left_at": left_at,
                         "latency_ms_p50": percentile(latencies, 0.5), "latency_ms_p95": percentile(latencies, 0.95),
                         "errors": errors[:8]})

        threads = [threading.Thread(target=view, args=(client, name, slot), daemon=True)
                   for client, name, slot in zip(clients, names, slots)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        merged = [value for slot in slots for value in
                  ([slot["latency_ms_p50"]] if slot.get("latency_ms_p50") is not None else [])]
        left_at = max((slot.get("left_at") or 0.0) for slot in slots)
        started = min((slot.get("started") or left_at) for slot in slots)
        return {
            "viewers": len(clients),
            "frames": sum(slot.get("frames", 0) for slot in slots),
            "key_frames": sum(slot.get("key_frames", 0) for slot in slots),
            "delta_frames": sum(slot.get("delta_frames", 0) for slot in slots),
            "fps": round(sum(slot.get("fps", 0) for slot in slots), 2),
            "kbps": round(sum(slot.get("kbps", 0) for slot in slots), 1),
            "latency_ms_p50": percentile(merged, 0.5),
            "latency_ms_p95": percentile(merged, 0.95),
            "per_viewer_fps": [slot.get("fps") for slot in slots],
            "viewer_errors": [error for slot in slots for error in slot.get("errors") or []][:16],
            # The instant the last viewer stopped asking, so the caller can measure the capture thread's retirement.
            "left_at": left_at,
            "spent_s": round(left_at - started, 2),
        }
    return work


def desktop_command_work(client):
    """Screenshot plus a cheap command at a steady pace, without and then with a viewer."""

    def work(stop):
        runner = CommandRunner()
        while not stop.is_set():
            runner.run(client, "screenshot.capture",
                       {"bind_snapshot": False, "wait_stable_ms": 0, "timeout_ms": 4000})
            runner.run(client, "performance.observations", {})
            time.sleep(0.05)
        return runner.report()
    return work


def _start_metrics(path, session, stop):
    def publish():
        while not stop.wait(METRICS_INTERVAL_S):
            try:
                values = [thread.name for thread in threading.enumerate()]
                record = {"t": round(time.monotonic(), 3), "threads": len(values),
                          "capture": session.live.thread is not None,
                          "names": sorted(set(values))[:16]}
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record) + "\n")
            except OSError:
                return
    thread = threading.Thread(target=publish, name="live-bench-metrics", daemon=True)
    thread.start()
    return thread


def _serve(options, port_file):
    from session import Session

    digest = os.environ["LIVE_BENCH_DIGEST"]
    if options.mode == "desktop":
        from session import Desktop
        backend = Desktop("macos")
        session = Session(digest, backend, "macos", None,
                          live={"max_viewers": options.max_viewers, "cpu_percent": options.cpu_percent})
        driver = None
        xctest_process = None
    else:
        if not options.device or not options.axe:
            raise ValueError("--device and --axe are required for the iOS simulator modes.")
        os.environ.setdefault("UI_TEST_APP_IDS", options.app)
        os.environ.setdefault("UI_TEST_DEEPLINK_SCHEMES", DEEPLINK_SCHEME)
        os.environ.setdefault("UI_TEST_APP_ENVIRONMENT", json.dumps({options.app: ["photos"]}))
        from mobile_driver import MobileDriver
        from ios_axe import AxeSimulator

        mobile = MobileDriver(None, "ios", checked_ios_device=options.device)
        xctest = None
        xctest_process = None
        if options.backend == "xctest":
            from ios_xctest import XCTestRunnerProcess
            xctest_process = XCTestRunnerProcess(options.device, bundle_id=options.app)
            xctest = xctest_process.start(xctestrun_path=options.xctestrun or None,
                                          build_timeout=240, ready_timeout=180)
            try:
                mobile.simctl("launch", options.app, timeout=20)
                time.sleep(2)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        driver = backend = AxeSimulator(options.axe, mobile, xctest=xctest)
        session = Session(digest, backend, "ios", driver,
                          live={"max_viewers": options.max_viewers, "cpu_percent": options.cpu_percent})

    stop = threading.Event()

    def request_stop(*_args):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    serving = None
    metrics_thread = None
    metrics_stop = threading.Event()
    try:
        # One startup capture, exactly like session._initial_capture: it also records the viewport size.
        last_error = None
        for attempt in range(4):
            try:
                session.capture()
                last_error = None
                break
            except Exception as error:  # noqa: BLE001 - reported below, not swallowed
                last_error = error
                print(f"Startup capture attempt {attempt + 1}/4 failed: {error}", flush=True)
                time.sleep(3)
        if last_error is not None:
            raise last_error
        session.deadline = time.monotonic() + 1800
        serving = threading.Thread(target=session.serve_forever, kwargs={"poll_interval": 0.05},
                                   name="live-bench-serve", daemon=True)
        serving.start()
        Path(port_file).write_text(str(session.server_port), encoding="ascii")
        if options.metrics:
            metrics_thread = _start_metrics(options.metrics, session, metrics_stop)
        print(f"live benchmark session ready on 127.0.0.1:{session.server_port} ({options.mode}/{options.backend})",
              flush=True)
        while not stop.wait(0.5):
            pass
    finally:
        metrics_stop.set()
        try:
            session.live.close()
        except Exception:  # noqa: BLE001 - cleanup must not mask the original failure
            pass
        try:
            session.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if serving is not None:
            serving.join(timeout=10)
        if driver is not None:
            try:
                driver.close()
            except Exception:  # noqa: BLE001
                pass
        if xctest_process is not None:
            try:
                xctest_process.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------------------------------------------------
# Parent process: play viewers, issue commands, sample the child
# --------------------------------------------------------------------------------------------------------------------

class ThreadLog:
    """Read the child's JSONL thread samples, one window at a time."""

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0

    def begin(self):
        try:
            self.offset = self.path.stat().st_size
        except OSError:
            self.offset = 0

    def end(self):
        try:
            with self.path.open("r", encoding="utf-8", errors="replace") as handle:
                handle.seek(self.offset)
                lines = handle.readlines()
                self.offset = handle.tell()
        except OSError:
            lines = []
        records = []
        for line in lines:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
        counts = [record["threads"] for record in records if isinstance(record.get("threads"), int)]
        names = sorted({name for record in records for name in record.get("names") or [] if isinstance(name, str)})
        return {"samples": len(records), "threads": counts[-1] if counts else None,
                "threads_peak": max(counts) if counts else None,
                "capture_thread_seen": any(record.get("capture") for record in records),
                "thread_names": names}


def phase(client, pid, threads, seconds, work=None):
    """Measure one window of the child while `work` runs here, and bracket it with live status reports."""
    before = client.live_status()
    threads.begin()
    measured = window(pid, seconds, work)
    after = client.live_status()
    threaded = threads.end()
    frames = max(0, after.get("frames", 0) - before.get("frames", 0))
    deltas = max(0, after.get("deltas", 0) - before.get("deltas", 0))
    sent = max(0, after.get("bytes_sent", 0) - before.get("bytes_sent", 0))
    measured.update({
        "live_before": before,
        "live": after,
        "frames_delta": frames,
        "deltas_delta": deltas,
        "delta_ratio": round(deltas / frames, 3) if frames else None,
        "delta_ratio_cumulative": round(after["deltas"] / after["frames"], 3) if after.get("frames") else None,
        "bytes_per_second": round(sent / measured["seconds"], 1) if measured.get("seconds") else None,
        **threaded,
    })
    return measured


def _wait_until(condition, timeout=30.0, interval=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()


def _client(url, token_file):
    return Client({"transport": "local", "url": url}, token_file)


def run_ios(options, work, port_file, child, log):
    url = f"http://127.0.0.1:{port_file.read_text(encoding='ascii')}"
    token_file = work / "token"
    client = _client(url, token_file)
    clients = [client]
    threads = ThreadLog(work / "metrics.jsonl")
    report = {"mode": "ios", "backend": options.backend, "platform": sys.platform, "device": options.device,
              "app": options.app, "edge": EDGE, "fps": FPS, "cpu_budget_percent": options.cpu_percent,
              "max_viewers": options.max_viewers, "phase_seconds": options.seconds,
              "cpu_scope": "session Python process only; AXe, xcrun simctl and the XCTest runner are separate processes",
              "session_log": str(log)}
    try:
        if not _wait_until(lambda: client.live_status().get("supported"), timeout=60):
            raise RuntimeError("The live stream never reported a supported backend.")
        report["capabilities"] = json.loads(client.fetch("/v2/capabilities"))
        report["startup_live"] = client.live_status()
        geometry = _geometry(client)
        report["geometry"] = geometry
        report["device_info"] = _device_info(client)
        time.sleep(2)

        report["idle_before"] = phase(client, child.pid, threads, max(4.0, options.seconds / 2))
        report["commands_without_viewer"] = phase(
            client, child.pid, threads, options.seconds, ios_command_work(client, geometry, "baseline"))
        report["system_sheet_baseline"] = phase(
            client, child.pid, threads, max(8.0, options.seconds * 0.6),
            system_sheet_work(client, options.app))
        try:
            # A sheet that could not be dismissed must not silently poison the viewer phases.
            client.command("app.wait_ready", {"id": options.app, "timeout_ms": 20000},
                           "live-bench-ready-" + secrets.token_hex(3))
        except ClientError:
            pass
        report["one_viewer"] = phase(client, child.pid, threads, options.seconds,
                                     crowd([client], ["bench-viewer-1"]))
        report["one_viewer_with_commands"] = phase(
            client, child.pid, threads, options.seconds,
            combined(ios_command_work(client, geometry, "watched"), crowd([client], ["bench-viewer-1"])))
        for index in range(2, 5):
            clients.append(_client(url, token_file))
        report["four_viewers_with_commands"] = phase(
            client, child.pid, threads, options.seconds,
            combined(ios_command_work(client, geometry, "crowded"),
                     crowd(clients, [f"bench-viewer-{index}" for index in range(1, 5)])))
        report["system_sheet_with_viewer"] = phase(
            client, child.pid, threads, max(8.0, options.seconds * 0.6),
            combined(system_sheet_work(client, options.app), crowd(clients[:2], ["bench-sheet-1", "bench-sheet-2"])))

        # Retirement gets its own viewer-only window. Timed after the sheet phase it would include that phase's
        # app.restart (about 10 s), which keeps running after the viewers stop (run 48467212128).
        report["retire_probe"] = phase(client, child.pid, threads, max(4.0, options.seconds / 3),
                                       crowd([client], ["bench-retire-1"]))
        left_at = report["retire_probe"].get("left_at") or time.monotonic()
        retired = _wait_until(lambda: client.live_status().get("capturing") is False, timeout=10, interval=0.05)
        report["retire"] = {"seconds": round(time.monotonic() - left_at, 2) if retired else None,
                            "capturing": client.live_status().get("capturing")}
        report["live_after_watching"] = client.live_status()
        time.sleep(1.0)
        report["idle_after"] = phase(client, child.pid, threads, max(4.0, options.seconds / 2))
        report["live_final"] = client.live_status()
    finally:
        for item in reversed(clients):
            try:
                item.close()
            except Exception:  # noqa: BLE001
                pass
    return report


def run_desktop(options, work, port_file, child, log):
    url = f"http://127.0.0.1:{port_file.read_text(encoding='ascii')}"
    token_file = work / "token"
    client = _client(url, token_file)
    threads = ThreadLog(work / "metrics.jsonl")
    report = {"mode": "desktop", "platform": sys.platform, "target": "macos", "edge": EDGE, "fps": FPS,
              "cpu_budget_percent": options.cpu_percent, "phase_seconds": options.seconds,
              "cpu_scope": "session Python process only; the animated window and system capture are separate processes",
              "session_log": str(log)}
    animation = None
    try:
        if not _wait_until(lambda: client.live_status().get("supported"), timeout=60):
            raise RuntimeError("The live stream never reported a supported backend.")
        report["capabilities"] = json.loads(client.fetch("/v2/capabilities"))
        time.sleep(2)
        # The existing desktop benchmark keeps the screen changing with a small animated window. Reuse its script so
        # viewers see real deltas instead of an idle screen, and record honestly whether it started.
        ready = work / "animation-ready"
        try:
            animation = subprocess.Popen([sys.executable, "-c", ANIMATION, str(ready), str(options.seconds * 8 + 30)],
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            report["animated"] = _wait_until(ready.exists, timeout=15)
        except OSError:
            report["animated"] = False
        report["idle_before"] = phase(client, child.pid, threads, max(4.0, options.seconds / 2))
        report["commands_without_viewer"] = phase(client, child.pid, threads, options.seconds,
                                                  desktop_command_work(client))
        report["one_viewer"] = phase(client, child.pid, threads, options.seconds,
                                     crowd([client], ["bench-viewer-1"]))
        report["one_viewer_with_commands"] = phase(
            client, child.pid, threads, options.seconds,
            combined(desktop_command_work(client), crowd([client], ["bench-viewer-1"])))
        left_at = report["one_viewer_with_commands"].get("left_at") or time.monotonic()
        retired = _wait_until(lambda: client.live_status().get("capturing") is False, timeout=10)
        report["retire"] = {"seconds": round(time.monotonic() - left_at, 2) if retired else None,
                            "capturing": client.live_status().get("capturing")}
        report["live_after_watching"] = client.live_status()
        time.sleep(1.0)
        report["idle_after"] = phase(client, child.pid, threads, max(4.0, options.seconds / 2))
        report["live_final"] = client.live_status()
    finally:
        if animation is not None and animation.poll() is None:
            animation.terminate()
            try:
                animation.wait(timeout=10)
            except subprocess.TimeoutExpired:
                animation.kill()
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    return report


# --------------------------------------------------------------------------------------------------------------------
# Checks and reporting
# --------------------------------------------------------------------------------------------------------------------

def _failures(report, names=COMMAND_PHASES):
    return [failure for name in names for failure in (report.get(name, {}).get("command_failures") or [])]


def live_view_faults(report):
    """Command failures the live view itself can cause: busy session locks and gateway timeouts."""
    return [failure for failure in _failures(report)
            if failure.get("code") in LIVE_FAULT_CODES or failure.get("status") in LIVE_FAULT_STATUSES]


def unexpected_faults(report):
    return [failure for failure in _failures(report) if failure not in live_view_faults(report)]


def ios_checks(report):
    before = report.get("idle_before", {}).get("live") or {}
    after = report.get("idle_after", {}).get("live") or {}
    watching = report.get("live_after_watching") or {}
    one = report.get("one_viewer") or {}
    retire = report.get("retire") or {}
    probes = [report.get(name, {}).get("typed_readback") or {} for name in COMMAND_PHASES]
    checked_probes = [probe for probe in probes if probe.get("text")]
    mismatches = [probe for probe in checked_probes if not probe.get("ok")]
    watched_probe = report.get("one_viewer_with_commands", {}).get("typed_readback") or {}
    return {
        "no_capture_before_viewer": (before.get("threads_started") == 0 and before.get("captures") == 0
                                     and before.get("capturing") is False),
        "capture_retired_after_viewers": after.get("capturing") is False and retire.get("capturing") is False,
        "retired_within_5s": retire.get("seconds") is not None and retire["seconds"] <= 5.0,
        "no_capture_after_retire": after.get("captures") == watching.get("captures"),
        "frames_delivered": (one.get("frames") or 0) > 0 and (watching.get("seq") or 0) > 0,
        "viewers_streamed_deltas_or_keys": (one.get("key_frames") or 0) + (one.get("delta_frames") or 0) > 0,
        "no_live_view_command_failures": not live_view_faults(report),
        "no_unexpected_command_failures": not unexpected_faults(report),
        "typed_text_readback_exact": (bool(watched_probe.get("text")) and watched_probe.get("ok") is True
                                      and all(probe.get("ok") for probe in checked_probes) and not mismatches),
    }


def desktop_checks(report):
    before = report.get("idle_before", {}).get("live") or {}
    after = report.get("idle_after", {}).get("live") or {}
    watching = report.get("live_after_watching") or {}
    one = report.get("one_viewer") or {}
    retire = report.get("retire") or {}
    baseline = (report.get("commands_without_viewer", {}).get("command_latency_by_name") or {}).get(
        "screenshot.capture") or {}
    watched = (report.get("one_viewer_with_commands", {}).get("command_latency_by_name") or {}).get(
        "screenshot.capture") or {}
    return {
        "no_capture_before_viewer": (before.get("threads_started") == 0 and before.get("captures") == 0
                                     and before.get("capturing") is False),
        "capture_retired_after_viewers": after.get("capturing") is False and retire.get("capturing") is False,
        "retired_within_5s": retire.get("seconds") is not None and retire["seconds"] <= 5.0,
        "no_capture_after_retire": after.get("captures") == watching.get("captures"),
        "frames_delivered": (one.get("frames") or 0) > 0,
        "screenshot_measured_both_sides": bool(baseline.get("count")) and bool(watched.get("count")),
        "no_live_view_command_failures": not live_view_faults(report),
        "no_unexpected_command_failures": not unexpected_faults(report),
    }


def _cell(value):
    return "" if value is None else value


def summary_lines(report, checks, title):
    rows = [("Idle, no viewer", report.get("idle_before")),
            ("Commands, no viewer", report.get("commands_without_viewer"))]
    if report.get("mode") == "ios":
        rows.append(("System sheet, no viewer", report.get("system_sheet_baseline")))
    rows += [("One viewer", report.get("one_viewer")),
             ("One viewer + commands", report.get("one_viewer_with_commands"))]
    if report.get("mode") == "ios":
        rows += [("Four viewers + commands", report.get("four_viewers_with_commands")),
                 ("System sheet + 2 viewers", report.get("system_sheet_with_viewer"))]
    rows += [("Idle after viewers", report.get("idle_after"))]
    lines = [f"### Live view · {title}", "",
             "| Phase | CPU % of a core | RSS MiB | Threads | FPS | Frame age p50/p95 ms | Delta share | kb/s | "
             "Cmd p50/p95 ms |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, value in rows:
        value = value or {}
        age = f"{_cell(value.get('latency_ms_p50'))}/{_cell(value.get('latency_ms_p95'))}"
        command = f"{_cell(value.get('command_ms_p50'))}/{_cell(value.get('command_ms_p95'))}"
        threads = _cell(value.get("threads_peak", value.get("threads")))
        lines.append(f"| {name} | {_cell(value.get('cpu_percent'))} | {_cell(value.get('memory_mib'))} | {threads} | "
                     f"{_cell(value.get('fps'))} | {age} | {_cell(value.get('delta_ratio'))} | "
                     f"{_cell(value.get('kbps'))} | {command} |")
    lines += ["", f"Checks: `{json.dumps(checks)}`", ""]
    if report.get("mode") == "desktop":
        names = ("screenshot.capture", "performance.observations")
        for phase_name in ("commands_without_viewer", "one_viewer_with_commands"):
            by_name = (report.get(phase_name) or {}).get("command_latency_by_name") or {}
            cells = [f"{name} {by_name.get(name, {}).get('p50', '')}/{by_name.get(name, {}).get('p95', '')}"
                     for name in names]
            lines.append(f"- {phase_name}: " + ", ".join(cells))
        lines.append(f"- animated screen: `{report.get('animated')}`")
    else:
        probes = {name: (report.get(name) or {}).get("typed_readback") or {} for name in COMMAND_PHASES}
        lines.append("- typed read-back: " + ", ".join(
            f"{name}={'exact' if probe.get('ok') else 'mismatch'} ({probe.get('read_back', '')!r})"
            for name, probe in probes.items()))
        for phase_name in ("system_sheet_baseline", "system_sheet_with_viewer"):
            sheet = report.get(phase_name) or {}
            lines.append(f"- {phase_name}: present=`{sheet.get('present')}` "
                         f"dismissed=`{sheet.get('dismissed')}` cleared=`{sheet.get('cleared')}`")
    lines.append(f"- CPU scope: {report.get('cpu_scope', '')}")
    lines.append("")
    return lines


def emit(report, checks, output, title):
    report["checks"] = checks
    output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    failed = [name for name, value in checks.items() if not value]
    print(json.dumps({"title": title, "checks": checks, "failed": failed}, indent=2), flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("\n".join(summary_lines(report, checks, title)) + "\n")
    return 0 if not failed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("ios", "desktop"), default="ios")
    parser.add_argument("--backend", choices=("axe", "xctest"), default="axe")
    parser.add_argument("--device", help="Booted iOS Simulator UDID")
    parser.add_argument("--axe", help="Absolute path to the pinned AXe executable")
    parser.add_argument("--app", default=APP_DEFAULT)
    parser.add_argument("--xctestrun", help="Prebuilt UitaRunnerUITests .xctestrun for backend=xctest")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--seconds", type=float, default=14.0)
    parser.add_argument("--cpu-percent", type=int, default=10)
    parser.add_argument("--max-viewers", type=int, default=4)
    parser.add_argument("--serve", help=argparse.SUPPRESS)
    parser.add_argument("--metrics", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        return _serve(args, Path(args.serve))
    if args.output is None:
        parser.error("--output is required unless --serve is used")

    work = Path(tempfile.mkdtemp(prefix="live-bench-", dir=os.environ.get("RUNNER_TEMP")))
    token = secrets.token_hex(32)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # The runner hides this command line and masks the value; outside Actions it would only print the token.
        print(f"::add-mask::{token}", flush=True)
    token_file = work / "token"
    descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(token)
    port_file = work / "port"
    metrics_file = work / "metrics.jsonl"
    log = work / "session.log"
    child_args = [sys.executable, str(HERE), "--mode", args.mode, "--backend", args.backend,
                  "--serve", str(port_file), "--metrics", str(metrics_file),
                  "--cpu-percent", str(args.cpu_percent), "--max-viewers", str(args.max_viewers),
                  "--app", args.app]
    if args.mode == "ios":
        child_args += ["--device", args.device or "", "--axe", args.axe or ""]
        if args.xctestrun:
            child_args += ["--xctestrun", args.xctestrun]
    env = {**os.environ, "LIVE_BENCH_DIGEST": hashlib.sha256(token.encode()).hexdigest()}
    log_handle = open(log, "wb")
    child = subprocess.Popen(child_args, env=env, stdout=log_handle, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 240
        while not port_file.exists() or not port_file.read_text(encoding="ascii").strip():
            if child.poll() is not None:
                raise RuntimeError(f"The benchmark session exited during startup; see {log}")
            if time.monotonic() > deadline:
                raise RuntimeError(f"The benchmark session did not start within 240 s; see {log}")
            time.sleep(0.25)
        if args.mode == "ios":
            title = f"iOS Simulator · {args.backend}"
        else:
            title = "macOS desktop baseline"
        try:
            if args.mode == "ios":
                report = run_ios(args, work, port_file, child, log)
                checks = ios_checks(report)
            else:
                report = run_desktop(args, work, port_file, child, log)
                checks = desktop_checks(report)
        except Exception as error:
            # Leave an artifact behind even when the harness itself could not finish, and still fail the step.
            emit({"mode": args.mode, "backend": args.backend, "error": f"{type(error).__name__}: {error}",
                  "session_log": str(log)}, {"harness_completed": False}, args.output, title)
            raise
        return emit(report, checks, args.output, title)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=10)
        log_handle.close()
        try:
            token_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
