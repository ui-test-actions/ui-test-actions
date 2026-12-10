"""Measure live view on a real Android emulator and a multi-seat SessionGroup relay.

    xvfb-run -a python verification/live_view_android.py --serial emulator-5554 --output live-view-android.json

This is a synthetic harness: it is not a product workflow. It starts the repository's own `session.py` in child
processes (so the real `mobile.Android` framebuffer backend, `live.LiveStream`, and `session_group` seats are used),
plays the viewers and automation client from this process, and reads the child process CPU and resident memory from
the operating system. The lead runs it on a GitHub-hosted ubuntu-24.04 runner with KVM.

Phases per live session: idle with no viewer, commands without a viewer, one viewer, one viewer with commands, four
viewers with commands, and idle again after every viewer left. A second short session simulates Pillow being absent
in the child (an import blocker on that child's `PYTHONPATH`), which is the deployment path that sends PNG frames.
A two-seat `SessionGroup` (the Android emulator plus a Linux desktop on the job's Xvfb display) is then polled
through the local dashboard relay by three shared keep-alive connections.

Only the standard library is imported at module level. Pillow is needed for the Android raw-framebuffer probe, so a
missing Pillow is recorded instead of crashing the whole report.
"""

import argparse
from collections import Counter
from contextlib import suppress
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
for _extra in (ROOT, ROOT / "verification", ROOT / "benchmarks"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from agent import Client, ClientError  # noqa: E402
from live import FRAME_TYPE, decode_frame  # noqa: E402
import live_view_benchmark as baseline  # noqa: E402

APP_ID = "dev.uitest.fixture"
SERIAL = "emulator-5554"
TEXT = "Live \u2713 \u0623\u0647\u0644\u0627\u064b 123"
# These follow live.py on this commit (fps 1-15, wait up to 10 s), not the wider numbers in the task brief.
EDGE = 960
FPS = 10
WAIT_MS = 2000


def percentile(values, share):
    return baseline.percentile(values, share)


def wait_until(condition, timeout=5.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()


def write_private(path, text):
    """Write a runner-private file (0600) without ever printing its contents."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    with suppress(OSError):
        os.chmod(path, 0o600)


def session_environment(serial, *, app_id=APP_ID, max_viewers=4, cpu_percent=10, duration_minutes=30,
                        startup_timeout=300):
    """The `UI_TEST_*` environment the action supplies for an Android session on the local runner transport."""
    return {
        "UI_TEST_TARGET": "android",
        "UI_TEST_DEVICE": serial,
        "UI_TEST_TRANSPORT": "local",
        "UI_TEST_DURATION": str(duration_minutes),
        "UI_TEST_STARTUP_TIMEOUT": str(startup_timeout),
        "UI_TEST_APP_IDS": app_id,
        "UI_TEST_LIVE_VIEW": "true",
        "UI_TEST_LIVE_MAX_VIEWERS": str(max_viewers),
        "UI_TEST_LIVE_CPU_PERCENT": str(cpu_percent),
        "UI_TEST_ANDROID_IME": "1",
        "UI_TEST_ANDROID_A11Y_DAEMON": "1",
        "UI_TEST_ANDROID_TOUCH": "1",
        "PYTHONUNBUFFERED": "1",
    }


def install_pillow_blocker(root):
    """Create a `PIL` package that raises ImportError, so one child sees the no-Pillow deployment path.

    `session.py` may run `pip install Pillow` when its own import check fails, but this stub shadows any installed
    package for the whole child, so `mobile.raw_screencap_image` and `live.FrameEncoder` keep failing exactly as
    they do on a machine without Pillow.
    """
    blocker = Path(root) / "no-pillow"
    package = blocker / "PIL"
    package.mkdir(parents=True, exist_ok=True)
    (package / "__init__.py").write_text(
        "raise ImportError('Pillow is intentionally unavailable in this benchmark child')\n", encoding="utf-8")
    return blocker


def with_pillow_blocker(environment, blocker):
    environment = dict(environment)
    existing = environment.get("PYTHONPATH") or ""
    environment["PYTHONPATH"] = str(blocker) + (os.pathsep + existing if existing else "")
    return environment


def adb(serial, *args, timeout=30):
    result = subprocess.run(["adb", "-s", serial, *args], capture_output=True, text=True, timeout=timeout,
                            check=False)
    if result.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed with {result.returncode}: "
                           f"{(result.stderr or result.stdout).strip()[:300]}")
    return result.stdout


def start_fixture_app(serial, app_id=APP_ID):
    """Bring the fixture activity to the foreground (the action's launch step)."""
    with suppress(RuntimeError, subprocess.SubprocessError):
        adb(serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    with suppress(RuntimeError, subprocess.SubprocessError):
        adb(serial, "shell", "wm", "dismiss-keyguard")
    adb(serial, "shell", "am", "force-stop", app_id)
    adb(serial, "shell", "am", "start", "-W", "-n", f"{app_id}/.MainActivity", timeout=60)
    time.sleep(1.0)


def device_facts(serial):
    def field(*args):
        try:
            return adb(serial, "shell", *args).strip()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None

    return {"serial": serial, "model": field("getprop", "ro.product.model"),
            "api_level": field("getprop", "ro.build.version.sdk"), "wm_size": field("wm", "size")}


def raw_framebuffer_probe(serial):
    """Prove the emulator's raw `screencap` stream decodes through mobile.raw_screencap_image."""
    probe = {"ok": False, "reason": None}
    try:
        result = subprocess.run(["adb", "-s", serial, "exec-out", "screencap"], capture_output=True, timeout=20,
                                check=False)
        if result.returncode != 0:
            probe["reason"] = f"adb exit {result.returncode}"
            return probe
        from mobile import raw_screencap_image
        image = raw_screencap_image(result.stdout)
        if image is None:
            probe["reason"] = "raw_screencap_image rejected the header"
            return probe
        probe.update(ok=True, size=[int(image.size[0]), int(image.size[1])], bytes=len(result.stdout))
    except ImportError:
        probe["reason"] = "Pillow is not installed in the parent harness"
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as error:
        probe["reason"] = f"{type(error).__name__}: {error}"[:200]
    return probe


def process_threads(pid):
    """Number of OS threads in `pid` (Linux /proc), or None where /proc is unavailable."""
    if not os.path.isdir("/proc"):
        return None
    try:
        return len(list((Path("/proc") / str(pid) / "task").iterdir()))
    except OSError:
        return None


def capture_threads(pid):
    """Names of `uita-live-*` OS threads in `pid`, or None where /proc is unavailable.

    CPython names OS threads only from 3.14, so on the 3.12 runner this list stays empty and the session's own
    `capturing` and `threads_started` counters carry the capture-stopped check.
    """
    if not os.path.isdir("/proc"):
        return None
    try:
        tasks = list((Path("/proc") / str(pid) / "task").iterdir())
    except OSError:
        return None
    names = []
    for task in tasks:
        try:
            name = (task / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if name.startswith("uita-live-"):
            names.append(name)
    return names


def phase_counters(before, after):
    keys = ("captures", "unchanged", "frames", "deltas", "errors", "threads_started", "bytes_sent",
            "capture_cpu_ms")
    return {key: max(0, int(after.get(key) or 0) - int(before.get(key) or 0)) for key in keys}


def measure_phase(pid, seconds, work, worker):
    """Run `work` for `seconds` while sampling the child, then attach live counters for those seconds."""
    before = worker.status()
    result = baseline.window(pid, seconds, work)
    after = worker.status()
    counters = phase_counters(before, after)
    result.update(live=after, counters=counters,
                  delta_ratio=round(counters["deltas"] / counters["frames"], 3) if counters["frames"] else None,
                  bytes_per_s=round(counters["bytes_sent"] / max(0.001, result["seconds"]), 1),
                  threads=process_threads(pid), capture_threads=capture_threads(pid))
    return result


def watcher(client, viewer, edge=EDGE, fps=FPS, wait_ms=WAIT_MS):
    """Poll frames like the browser player: frame rate, frame age, bandwidth and mime."""
    def work(stop):
        after, frames, latencies, data, started = 0, 0, [], 0, time.monotonic()
        kinds, failures, first = Counter(), [], None
        while not stop.is_set():
            sent = time.monotonic()
            try:
                body = client.live_frame(viewer, after, edge=edge, fps=fps, wait_ms=wait_ms)
            except ClientError as error:
                failures.append({"status": error.status, "code": error.code})
                time.sleep(0.05)
                continue
            elapsed_ms = (time.monotonic() - sent) * 1000
            try:
                meta, _ = decode_frame(body)
            except ValueError as error:
                failures.append({"status": None, "code": f"decode:{error}"[:80]})
                break
            data += len(body)
            kinds[meta["kind"]] += 1
            if first is None and meta["kind"] in ("key", "delta"):
                first = {key: meta.get(key) for key in ("kind", "mime", "seq", "fw", "fh", "sw", "sh", "cap_ms")}
            if meta["kind"] in ("key", "delta"):
                frames += 1
                # The first frame is the latest one already captured, which can be old on a static screen.
                if after:
                    latencies.append(meta.get("age_ms", 0) + max(0.0, elapsed_ms - meta.get("wait_ms", 0)) / 2)
                after = meta["seq"]
        with suppress(ClientError):
            client.live_leave(viewer)
        spent = time.monotonic() - started
        return {"frames": frames, "fps": round(frames / max(0.001, spent), 2),
                "kbps": round(data * 8 / 1000 / max(0.001, spent), 1),
                "latency_ms_p50": percentile(latencies, 0.5), "latency_ms_p95": percentile(latencies, 0.95),
                "kinds": dict(kinds), "mime": (first or {}).get("mime"), "first": first,
                "request_failures": failures[:5]}
    return work


def command_plan(center, size, app_id=APP_ID):
    """The Android command mix: snapshot, tap, swipe, Unicode text, lifecycle, and a rejected biometric."""
    x, y = center
    _, height = size
    return [
        ("tree.snapshot", {"format": "compact"}),
        ("pointer.click", {"x": int(x), "y": int(y)}),
        ("pointer.swipe", {"x": int(x), "y": int(height * 0.72), "end_x": int(x),
                           "end_y": int(height * 0.35), "duration_ms": 200}),
        ("text.insert", {"text": TEXT}),
        ("app.background", {"id": app_id}),
        ("app.foreground", {"id": app_id, "wait_ready": False}),
        ("device.biometric", {"action": "match"}),
    ]


def textbox_center(snapshot):
    """Center of the first editable/textbox node in a tree snapshot, or None."""
    if not isinstance(snapshot, dict):
        return None
    result = snapshot.get("result") if isinstance(snapshot.get("result"), dict) else snapshot
    for node in result.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        properties = node.get("properties") or {}
        if node.get("role") != "textbox" and properties.get("editable") is not True:
            continue
        bounds = node.get("bounds") or node.get("raw_bounds")
        if not isinstance(bounds, dict):
            continue
        width, height = int(bounds.get("width") or 0), int(bounds.get("height") or 0)
        if width <= 0 or height <= 0:
            continue
        return int(bounds.get("x", 0)) + width // 2, int(bounds.get("y", 0)) + height // 2
    return None


def command_runner(client, plan, label, interval=0.15):
    """Issue the command mix at a steady pace and record latency and failures (including expected 422s)."""
    def work(stop):
        latencies, failures, counts, index = [], [], Counter(), 0
        while not stop.is_set():
            name, params = plan[index % len(plan)]
            request_id = f"{label}-{index}-{secrets.token_hex(4)}"
            started = time.monotonic()
            try:
                reply = client.command(name, params, request_id)
                if not reply.get("ok"):
                    failures.append({"command": name, "status": None, "code": "not_ok"})
            except ClientError as error:
                failures.append({"command": name, "status": error.status, "code": error.code})
            except (OSError, ValueError) as error:
                failures.append({"command": name, "status": None, "code": type(error).__name__})
            latencies.append((time.monotonic() - started) * 1000)
            counts[name] += 1
            index += 1
            time.sleep(max(0.0, interval - (time.monotonic() - started)))
        return {"commands": index, "command_ms_p50": percentile(latencies, 0.5),
                "command_ms_p95": percentile(latencies, 0.95), "command_ms_max": percentile(latencies, 1.0),
                "failures": failures, "by_command": dict(counts)}
    return work


def hold_viewers(clients, count, seq):
    """Keep `count` distinct viewers registered until the returned stop event is set."""
    stop = threading.Event()
    threads = []

    def hold(client, viewer):
        after = seq
        while not stop.is_set():
            try:
                body = client.live_frame(viewer, after, edge=EDGE, fps=FPS, wait_ms=1000)
            except ClientError:
                return
            meta, _ = decode_frame(body)
            after = meta["seq"]
        with suppress(ClientError):
            client.live_leave(viewer)

    for index in range(count):
        thread = threading.Thread(target=hold, args=(clients[index], f"cap-holder-{index:02d}"), daemon=True)
        thread.start()
        threads.append(thread)
    return stop, threads


def fifth_viewer_check(worker, count):
    """Fill every viewer slot, then prove the next distinct viewer is rejected with 429."""
    seq = worker.status()["seq"]
    clients = [worker.new_client() for _ in range(count)]
    stop, threads = hold_viewers(clients, count, seq)
    try:
        filled = wait_until(lambda: worker.status()["viewers"] >= count, timeout=8)
        try:
            worker.client.live_frame("cap-fifth-01", seq, wait_ms=0)
            outcome = {"status": 200, "code": None}
        except ClientError as error:
            outcome = {"status": error.status, "code": error.code}
        return {"viewers_held": filled, **outcome}
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=5)
        for client in clients:
            client.close()


class SessionWorker:
    """A `session.py` child plus a client to it. Tokens stay in memory and in a 0600 file."""

    def __init__(self, proc, control_dir, stop_event, connection, token_file, token, label):
        self.proc = proc
        self.control_dir = Path(control_dir)
        self.stop_event = stop_event
        self.connection = connection
        self.token_file = Path(token_file)
        self.token = token
        self.label = label
        self.client = Client(connection, self.token_file)

    @property
    def pid(self):
        return self.proc.pid

    def status(self):
        return self.client.live_status()

    def new_client(self):
        return Client(self.connection, self.token_file)

    def close(self, timeout=25):
        self.client.close()
        if self.proc.poll() is not None:
            return self.proc.returncode
        self.stop_event.set()
        with suppress(OSError):
            (self.control_dir / "stop").touch()
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                return self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                return self.proc.wait(timeout=5)


def start_worker(work, label, *, serial=SERIAL, app_id=APP_ID, max_viewers=4, cpu_percent=10,
                 duration_minutes=30, no_pillow=False, startup_timeout=300):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    token_file = work / "token"
    write_private(token_file, token + "\n")
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    environment = {**os.environ, **session_environment(
        serial, app_id=app_id, max_viewers=max_viewers, cpu_percent=cpu_percent,
        duration_minutes=duration_minutes, startup_timeout=startup_timeout)}
    environment["UI_TEST_TOKEN_SHA256"] = digest
    # Keep the child's own step summary lines out of the real job summary.
    environment["GITHUB_STEP_SUMMARY"] = str(work / "summary.md")
    if no_pillow:
        environment = with_pillow_blocker(environment, install_pillow_blocker(work))
    from stats_util import start_local_session
    proc, connection_file, stop_event = start_local_session(ROOT, work / "control", environment,
                                                            timeout_s=startup_timeout + 60)
    connection = json.loads(Path(connection_file).read_text(encoding="utf-8"))
    return SessionWorker(proc, work / "control", stop_event, connection, token_file, token, label)


def group_roster(serial, app_id=APP_ID):
    """Two seats: the real emulator and a Linux desktop on the job's Xvfb display."""
    return [
        {"name": "android", "target": "android", "device": serial, "transport": "local",
         "app_ids": app_id, "live_view": True, "live_max_viewers": "4", "live_cpu_percent": "10",
         "duration_minutes": 15, "startup_timeout_seconds": 300},
        {"name": "desktop", "target": "linux", "device": "xvfb-desktop", "transport": "local",
         "live_view": True, "live_max_viewers": "4", "live_cpu_percent": "10",
         "duration_minutes": 15, "startup_timeout_seconds": 300},
    ]


def private_mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def permission_problems(manifest, seat_dirs, token_files):
    """POSIX permission evidence for the group manifest, seat directories and token files."""
    problems = []
    expected = {Path(manifest): 0o600, **{Path(path): 0o700 for path in seat_dirs},
                **{Path(path): 0o600 for path in token_files}}
    for path, wanted in expected.items():
        try:
            actual = private_mode(path)
        except OSError as error:
            problems.append({"path": path.name, "error": type(error).__name__})
            continue
        if actual != wanted:
            problems.append({"path": path.name, "expected": oct(wanted), "actual": oct(actual)})
    return problems


def relay_path(seat, after, edge, fps, wait_ms, viewer):
    return f"/api/device/{seat}/live/{int(after)}/{int(edge)}/{int(fps)}/{int(wait_ms)}/{viewer}"


def http_status(port, token, path, timeout=10):
    """One authenticated GET with an explicit status code (used for cross-seat token checks)."""
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


def relay_work(port, dashboard_token, seats, *, connections=3, edge=EDGE, fps=6, wait_ms=WAIT_MS):
    """Three keep-alive connections poll both seats through the dashboard, like the browser wall."""
    def work(stop):
        stats = {seat: {"requests": 0, "frames": 0, "latencies": [], "ages": [], "failures": []}
                 for seat in seats}
        started = time.monotonic()
        headers = {"Authorization": "Bearer " + dashboard_token, "Accept": FRAME_TYPE}

        def poll(index):
            connection = HTTPConnection("127.0.0.1", port, timeout=wait_ms / 1000 + 15)
            after = {seat: 0 for seat in seats}
            viewer = {seat: f"relay-{index}-{seat}" for seat in seats}
            try:
                while not stop.is_set():
                    for seat in seats:
                        sent = time.monotonic()
                        try:
                            connection.request("GET", relay_path(seat, after[seat], edge, fps, wait_ms,
                                                                 viewer[seat]), headers=headers)
                            response = connection.getresponse()
                            body = response.read()
                        except (OSError, ValueError) as error:
                            stats[seat]["failures"].append(type(error).__name__)
                            time.sleep(0.1)
                            continue
                        elapsed_ms = (time.monotonic() - sent) * 1000
                        stats[seat]["requests"] += 1
                        stats[seat]["latencies"].append(elapsed_ms)
                        if response.status != 200:
                            stats[seat]["failures"].append(f"http:{response.status}")
                            continue
                        try:
                            meta, _ = decode_frame(body)
                        except ValueError:
                            stats[seat]["failures"].append("decode")
                            continue
                        if meta["kind"] in ("key", "delta"):
                            stats[seat]["frames"] += 1
                            if after[seat]:
                                stats[seat]["ages"].append(
                                    meta.get("age_ms", 0) + max(0.0, elapsed_ms - meta.get("wait_ms", 0)) / 2)
                            after[seat] = meta["seq"]
            finally:
                connection.close()

        threads = [threading.Thread(target=poll, args=(index,), daemon=True) for index in range(connections)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        spent = time.monotonic() - started
        merged = {"connections": connections, "seconds": round(spent, 2), "seats": {}}
        latencies = []
        for seat, values in stats.items():
            latencies.extend(values["latencies"])
            merged["seats"][seat] = {
                "requests": values["requests"], "frames": values["frames"],
                "fps": round(values["frames"] / max(0.001, spent), 2),
                "rt_ms_p50": percentile(values["latencies"], 0.5),
                "rt_ms_p95": percentile(values["latencies"], 0.95),
                "age_ms_p50": percentile(values["ages"], 0.5), "age_ms_p95": percentile(values["ages"], 0.95),
                "failures": values["failures"][:5],
            }
        merged["rt_ms_p50"] = percentile(latencies, 0.5)
        merged["rt_ms_p95"] = percentile(latencies, 0.95)
        merged["requests"] = sum(values["requests"] for values in stats.values())
        return merged
    return work


def command_failure_summary(report):
    """Every command failure seen in the measured command phases, keyed by command, status and code."""
    counts = Counter()
    for name, phase in (report.get("phases") or {}).items():
        if "commands" not in name:
            continue
        for failure in phase.get("failures") or []:
            counts[f"{failure.get('command')}|{failure.get('status')}|{failure.get('code')}"] += 1
    return dict(counts)


def evaluate_checks(report):
    """Correctness checks that must fail the job. Slow performance never fails it."""
    phases = report.get("phases") or {}
    idle = (phases.get("idle_before") or {}).get("live") or {}
    after = (phases.get("idle_after") or {}).get("live") or {}
    stopped = report.get("capture_stopped") or {}
    command_phases = [value for name, value in phases.items() if "commands" in name]
    live_caused = [failure for phase in command_phases for failure in phase.get("failures") or []
                   if failure.get("status") in (503, 504) or failure.get("code") == "session_busy"]
    conversion = report.get("conversion") or {}
    group = report.get("group") or {}
    relay_seats = (group.get("relay") or {}).get("seats") or {}
    fifth = report.get("fifth_viewer") or {}
    stopped_status = stopped.get("status") or {}
    return {
        "no_capture_before_viewer": bool(idle) and idle.get("threads_started") == 0
                                   and idle.get("captures") == 0 and idle.get("capturing") is False,
        "capture_stopped_after": bool(after) and after.get("capturing") is False
                                 and after.get("captures") == stopped_status.get("captures")
                                 and after.get("threads_started") == stopped_status.get("threads_started")
                                 and phases.get("idle_after", {}).get("capture_threads") in (None, [])
                                 and (stopped.get("within_s") if stopped.get("within_s") is not None else 99) <= 3,
        "no_live_caused_command_failures": bool(command_phases) and not live_caused,
        "frames_delivered": ((phases.get("one_viewer") or {}).get("fps") or 0) > 0,
        "fifth_viewer_rate_limited": fifth.get("status") == 429 and fifth.get("code") == "live_viewers_full",
        "raw_framebuffer_jpeg": (conversion.get("raw_framebuffer") or {}).get("ok") is True
                                and (conversion.get("session") or {}).get("mime") == "image/jpeg",
        "png_fallback_frames": (conversion.get("png_fallback") or {}).get("mime") == "image/png"
                               and ((conversion.get("png_fallback") or {}).get("frames") or 0) > 0,
        "group_seats_isolated": bool(group.get("isolated")),
        "group_relay_frames": bool(relay_seats) and all((value.get("frames") or 0) > 0
                                                        for value in relay_seats.values()),
    }


def run_group(work, args, report, stop_group):
    """Start two seats, verify isolation, and benchmark the dashboard relay path."""
    import dashboard
    from session_group import SessionGroupManager, validate_group_roster
    from ui_sdk import SessionGroup

    roster = validate_group_roster(group_roster(args.serial, args.app_id), default_transport="local",
                                   default_duration_minutes=15, default_startup_timeout_s=300)
    for seat in roster:
        # Keep each seat's own step-summary line out of the job summary; the harness writes the real table.
        seat["extra_env"]["GITHUB_STEP_SUMMARY"] = str(Path(work) / f"seat-{seat['name']}-summary.md")
    manager = SessionGroupManager(roster, work_root=work, manifest_path=Path(work) / "sessions.json",
                                  default_isolation=False)
    stop_group.append(manager.stop_all)
    started = time.monotonic()
    manager.start_all()
    report["group"] = {"startup_s": round(time.monotonic() - started, 2),
                       "readiness": manager.control_readiness_summary(),
                       "manifest_private": private_mode(manager.manifest_path) == 0o600}
    manifest = json.loads(Path(manager.manifest_path).read_text(encoding="utf-8"))
    token_files = {name: Path(entry["token_file"]) for name, entry in manifest.items()}
    tokens = {name: path.read_text(encoding="utf-8").strip() for name, path in token_files.items()}
    connections = {name: json.loads(Path(entry["connection"]).read_text(encoding="utf-8"))
                   for name, entry in manifest.items()}
    ports = {name: urlsplit(connection["url"]).port for name, connection in connections.items()}
    seat_dirs = [Path(work) / f"seat-{name}" for name in manifest]
    problems = permission_problems(manager.manifest_path, seat_dirs, list(token_files.values()))
    report["group"].update(ports=ports, permissions_ok=not problems, permission_problems=problems,
                           seats=sorted(manifest))
    # Strict isolation: a seat's own bearer is rejected by every other seat.
    names = sorted(manifest)
    isolation = {}
    for source in names:
        for target in names:
            if source == target:
                continue
            isolation[f"{source}->{target}"] = http_status(
                ports[target], tokens[source], "/v2/live/frame?viewer=isolation-check&wait=0")
    report["group"]["cross_seat_status"] = isolation
    report["group"]["isolated"] = (len(set(ports.values())) == len(ports) and not problems
                                   and all(status == 401 for status in isolation.values()))

    group = SessionGroup.open(manager.manifest_path)
    animation = sweeper = server = worker_thread = None
    animation_ready = Path(work) / "animation-ready"
    sweep_stop = threading.Event()
    sweep_failures = []
    try:
        screen = report.get("capabilities", {}).get("screen") or {"width": 1080, "height": 1920}
        sweeper_client = Client(connections["android"], token_files["android"])

        def sweep():
            down, index = True, 0
            height = int(screen["height"])
            mid = int(int(screen["width"]) * 0.5)
            while not sweep_stop.is_set():
                start_y, end_y = ((int(height * 0.72), int(height * 0.35)) if down else
                                  (int(height * 0.35), int(height * 0.72)))
                try:
                    sweeper_client.command("pointer.swipe", {"x": mid, "y": start_y, "end_x": mid,
                                                             "end_y": end_y, "duration_ms": 250},
                                           f"relay-sweep-{index}-{secrets.token_hex(3)}")
                except (ClientError, OSError) as error:
                    sweep_failures.append(getattr(error, "code", type(error).__name__))
                index += 1
                down = not down
                sweep_stop.wait(0.6)
            sweeper_client.close()

        # Keep the Android screen changing while the relay is measured.
        sweeper = threading.Thread(target=sweep, name="uita-bench-sweep", daemon=True)
        sweeper.start()
        if args.animate_python:
            try:
                animation = subprocess.Popen(
                    [args.animate_python, "-c", baseline.ANIMATION, str(animation_ready), str(args.seconds + 30)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                wait_until(animation_ready.exists, timeout=10)
            except OSError as error:
                report["group"]["animation_error"] = type(error).__name__
        report["group"]["animated"] = animation_ready.exists()

        server = dashboard.create_server(group, Path(work) / "dashboard")
        worker_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                                         daemon=True)
        worker_thread.start()
        report["group"]["relay_port"] = server.server_port
        report["group"]["relay"] = baseline.window(
            os.getpid(), args.seconds, relay_work(server.server_port, server.dashboard.token, tuple(names)))
        report["group"]["relay"]["failures"] = sweep_failures[:5]
    finally:
        sweep_stop.set()
        if sweeper is not None:
            sweeper.join(timeout=10)
        for client in group.clients.values():
            with suppress(Exception):
                client.close()
        if server is not None:
            with suppress(Exception):
                server.shutdown()
            if worker_thread is not None:
                worker_thread.join(timeout=10)
            with suppress(Exception):
                server.dashboard.executor.shutdown()
        if animation is not None:
            animation.terminate()
            with suppress(subprocess.TimeoutExpired):
                animation.wait(timeout=10)
    return report


def summary_markdown(report):
    lines = ["### Live view · Android emulator + SessionGroup", "",
             "| Phase | CPU % of a core | RSS MiB | Threads | FPS | Frame age p50/p95 ms | Deltas | kb/s "
             "| Command p50/p95/max ms |", "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, phase in (report.get("phases") or {}).items():
        lines.append(
            f"| {name.replace('_', ' ')} | {phase.get('cpu_percent')} | {phase.get('memory_mib')} "
            f"| {phase.get('threads')} | {phase.get('fps', '')} "
            f"| {phase.get('latency_ms_p50', '')}/{phase.get('latency_ms_p95', '')} "
            f"| {phase.get('delta_ratio', '')} | {phase.get('bytes_per_s', '')} "
            f"| {phase.get('command_ms_p50', '')}/{phase.get('command_ms_p95', '')}/"
            f"{phase.get('command_ms_max', '')} |")
    conversion = report.get("conversion") or {}
    lines += ["", "| Conversion path | Frame mime | Frames | CPU % | RSS MiB | Source |",
              "| --- | --- | --- | --- | --- | --- |"]
    for name, value in conversion.items():
        lines.append(f"| {name} | {value.get('mime')} | {value.get('frames', '')} | "
                     f"{value.get('cpu_percent', '')} | {value.get('memory_mib', '')} "
                     f"| {value.get('source', '')} |")
    group = report.get("group") or {}
    relay = group.get("relay") or {}
    lines += ["", "| Seat | Port | Relay FPS | Relay RTT p50/p95 ms | Frame age p50/p95 ms | Frames |",
              "| --- | --- | --- | --- | --- | --- |"]
    for seat, value in (relay.get("seats") or {}).items():
        lines.append(f"| {seat} | {(group.get('ports') or {}).get(seat)} | {value.get('fps')} "
                     f"| {value.get('rt_ms_p50')}/{value.get('rt_ms_p95')} "
                     f"| {value.get('age_ms_p50')}/{value.get('age_ms_p95')} | {value.get('frames')} |")
    lines += ["", f"Relay CPU: {relay.get('cpu_percent')} % of one core (benchmark process: relay, three "
                  f"pollers and the change driver), RSS {relay.get('memory_mib')} MiB, "
                  f"{relay.get('connections')} connections, {relay.get('requests')} requests.",
              f"Isolation: `{json.dumps(group.get('cross_seat_status'))}` · permissions ok: "
              f"`{group.get('permissions_ok')}`",
              f"Command failures: `{json.dumps(report.get('command_failures') or {})}`",
              "", f"Checks: `{json.dumps(report.get('checks'))}`", ""]
    return "\n".join(lines)


def write_report(report, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", default=SERIAL)
    parser.add_argument("--app-id", default=APP_ID)
    parser.add_argument("--output", type=Path, default=Path("live-view-android.json"))
    parser.add_argument("--work-dir", default="", help="Runner-private work directory (default: RUNNER_TEMP)")
    parser.add_argument("--seconds", type=float, default=10.0, help="Seconds per measured phase")
    parser.add_argument("--animate-python", default=sys.executable,
                        help="Interpreter with tkinter for the Linux desktop seat's animation")
    parser.add_argument("--skip-png", action="store_true", help="Skip the simulated no-Pillow session")
    parser.add_argument("--skip-group", action="store_true", help="Skip the multi-seat group and relay")
    args = parser.parse_args(argv)

    base = os.environ.get("RUNNER_TEMP") or os.environ.get("TMPDIR") or os.getcwd()
    work = Path(args.work_dir) if args.work_dir else Path(base) / f"live-view-android-{secrets.token_hex(4)}"
    work.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(work, 0o700)
    report = {"benchmark": "live_view_android_session_group", "synthetic": True, "platform": sys.platform,
              "seconds_per_phase": args.seconds, "http_limits": {"edge": EDGE, "fps": FPS, "wait_ms": WAIT_MS},
              "phases": {}, "conversion": {}, "group": {}}
    stop_group = []
    primary = None
    try:
        report["device"] = device_facts(args.serial)
        start_fixture_app(args.serial, args.app_id)
        primary = start_worker(work / "session", "android-live", serial=args.serial, app_id=args.app_id,
                               max_viewers=4, cpu_percent=10, duration_minutes=30)
        client = primary.client
        report["session"] = {"target": "android", "device": args.serial, "app_id": args.app_id,
                             "transport": "local", "live_max_viewers": 4, "live_cpu_percent": 10,
                             "url_scheme": "http-loopback"}
        capabilities = json.loads(client.fetch("/v2/capabilities"))
        report["capabilities"] = {"live": capabilities.get("live"), "screen": capabilities.get("screen"),
                                  "text_insert": "text.insert" in (capabilities.get("commands") or [])}
        screen = capabilities.get("screen") or {"width": 1080, "height": 1920}
        size = (int(screen["width"]), int(screen["height"]))
        time.sleep(2)

        report["phases"]["idle_before"] = measure_phase(primary.pid, args.seconds, None, primary)
        report["capture_threads_before"] = report["phases"]["idle_before"].get("capture_threads")

        center = None
        try:
            reply = client.command("tree.snapshot", {"format": "compact"},
                                   f"bench-locate-{secrets.token_hex(3)}")
            center = textbox_center(reply.get("result") or {})
        except (ClientError, ValueError):
            center = None
        center = center or (size[0] // 2, int(size[1] * 0.18))
        plan = command_plan(center, size, args.app_id)
        report["command_plan"] = [name for name, _ in plan]

        report["phases"]["commands_without_viewer"] = measure_phase(
            primary.pid, args.seconds, command_runner(client, plan, "baseline"), primary)

        viewer_client = primary.new_client()
        try:
            report["phases"]["one_viewer"] = measure_phase(
                primary.pid, args.seconds, watcher(viewer_client, "live-viewer-001"), primary)
        finally:
            viewer_client.close()

        # Fill every viewer slot and prove the next distinct viewer is rejected. Done before the crowded phase so
        # the capture-stop measurement starts from the moment the last phase's viewers leave.
        report["fifth_viewer"] = fifth_viewer_check(primary, 4)

        viewer_client = primary.new_client()
        try:
            report["phases"]["one_viewer_with_commands"] = measure_phase(
                primary.pid, args.seconds,
                baseline.combined(watcher(viewer_client, "live-viewer-002"),
                                  command_runner(client, plan, "watched")), primary)
        finally:
            viewer_client.close()

        crowd = [primary.new_client() for _ in range(4)]
        try:
            report["phases"]["four_viewers_with_commands"] = measure_phase(
                primary.pid, args.seconds,
                baseline.combined(*(watcher(crowd[index], f"live-viewer-{index + 1:03d}") for index in range(4)),
                                  command_runner(client, plan, "crowded")), primary)
        finally:
            for item in crowd:
                item.close()

        report["live_after_watching"] = primary.status()
        stop_started = time.monotonic()
        stopped = wait_until(lambda: not primary.status()["capturing"], timeout=3.5)
        report["capture_stopped"] = {"within_s": round(time.monotonic() - stop_started, 2), "graceful": stopped,
                                     "status": primary.status()}
        report["phases"]["idle_after"] = measure_phase(primary.pid, args.seconds, None, primary)

        conversion = report["conversion"]
        conversion["session"] = {"mime": report["phases"]["one_viewer"].get("mime"),
                                 "frames": report["phases"]["one_viewer"].get("frames"),
                                 "kbps": report["phases"]["one_viewer"].get("kbps"),
                                 "first": report["phases"]["one_viewer"].get("first"),
                                 "source": "mobile.Android.live_capture raw framebuffer (RGBX -> RGB -> JPEG)"}
        conversion["raw_framebuffer"] = raw_framebuffer_probe(args.serial)
        conversion["raw_framebuffer"]["source"] = "adb exec-out screencap -> mobile.raw_screencap_image"
        primary.close()
        primary = None

        if not args.skip_png:
            png_worker = start_worker(work / "png", "android-png", serial=args.serial, app_id=args.app_id,
                                      max_viewers=2, cpu_percent=10, duration_minutes=5, no_pillow=True)
            try:
                png_client = png_worker.new_client()
                try:
                    png_phase = measure_phase(png_worker.pid, max(6.0, min(args.seconds, 10.0)),
                                              watcher(png_client, "live-png-viewer"), png_worker)
                finally:
                    png_client.close()
            finally:
                png_worker.close()
            conversion["png_fallback"] = {
                "mime": png_phase.get("mime"), "frames": png_phase.get("frames"),
                "kbps": png_phase.get("kbps"), "first": png_phase.get("first"),
                "cpu_percent": png_phase.get("cpu_percent"), "memory_mib": png_phase.get("memory_mib"),
                "capture_threads": png_phase.get("capture_threads"),
                "source": "simulated Pillow absence (PYTHONPATH import blocker in the session child)"}

        if not args.skip_group:
            start_fixture_app(args.serial, args.app_id)
            run_group(work / "group", args, report, stop_group)

        report["command_failures"] = command_failure_summary(report)
        report["checks"] = evaluate_checks(report)
        report["work_dir"] = str(work)
        write_report(report, args.output)
        lines = summary_markdown(report)
        print(json.dumps({key: report[key] for key in ("session", "capabilities", "fifth_viewer",
                                                       "capture_stopped", "checks")}, indent=2))
        print(lines)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(lines + "\n")
        return 0 if all(report["checks"].values()) else 1
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"[:1000]
        report["checks"] = evaluate_checks(report)
        report["work_dir"] = str(work)
        with suppress(Exception):
            write_report(report, args.output)
        raise
    finally:
        if primary is not None:
            with suppress(Exception):
                primary.close()
        for action in reversed(stop_group):
            with suppress(Exception):
                action()


if __name__ == "__main__":
    sys.exit(main())
