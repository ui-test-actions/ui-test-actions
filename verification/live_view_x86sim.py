#!/usr/bin/env python3
"""Measure live view on the Linux x86Sim path with a synthetic x86sim CLI.

    python verification/live_view_x86sim.py --output live-view-x86sim.json

There is no public x86Sim runtime in this repository and none is downloadable on a GitHub-hosted runner, so this
harness runs the real ``ios_x86sim.X86Sim`` driver and the real ``session.Session`` HTTP server against
``verification/fake_x86sim.py``, a SYNTHETIC x86sim CLI with a rendered 393x852 device. Every number below is
therefore labelled "synthetic x86sim CLI": it measures the live-view engine, driver plumbing and protocol against a
synthetic framebuffer, not real simulator throughput.

The session runs in a child process. The parent plays the viewers and the automation client and reads the child's
CPU time and resident memory with ``process_metrics.host_process(pid)``. Phases: idle without a viewer, commands
without a viewer, one viewer, one viewer + commands, four viewers + commands, slow capture (150 ms), injected
transient capture failures, then idle again.
"""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
VERIFICATION = Path(__file__).resolve().parent
for entry in (str(ROOT), str(VERIFICATION)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from agent import Client, ClientError  # noqa: E402
from fake_x86sim import (  # noqa: E402
    BACK_BUTTON, DEVICE_PID, PICKER_BUTTONS, SCREEN, SECURE_BUTTON, SECURE_FIELD_ID,
    TEXT_FIELD_ID, SimaxServer,
)
from live import decode_frame  # noqa: E402
from live_view_benchmark import commands as benchmark_commands, percentile, window  # noqa: E402

FAKE_CLI = VERIFICATION / "fake_x86sim.py"
DEVICE = "phone1"
APP_ID = "dev.uitest.fixture"
DEVICE_UDID = "11111111-2222-3333-4444-555555555555"
EDGE = 960
VIEWER_FPS = 10
CPU_BUDGET = 10
MAX_VIEWERS = 4


# ---------------------------------------------------------------------------------------------------------------
# Child process: a real Session served from this checkout


def serve(port_file):
    """Child process: the production Session with the x86sim driver pointed at the synthetic CLI."""
    import platform

    from ios_x86sim import X86Sim
    from session import Session, selected_x86sim

    selector = selected_x86sim("ios", platform.system(), os.environ)
    if selector is None:
        raise SystemExit("The x86Sim backend was not selected.")

    class InstrumentedX86Sim(X86Sim):
        """Guard instrumentation: live view must never ask a driver to recover."""

        def recover(self, *_args, **_kwargs):
            marker = os.environ.get("LIVE_X86_RECOVER_MARKER")
            if marker:
                Path(marker).write_text("recover invoked\n", encoding="utf-8")
            raise RuntimeError("live view must not invoke recover()")

    backend = InstrumentedX86Sim(selector, os.environ["UI_TEST_DEVICE"], os.environ["UI_TEST_APP_IDS"])
    backend.capture()  # Sets viewport and capture size exactly like the session's initial capture.
    session = Session(
        os.environ["LIVE_BENCH_DIGEST"], backend, "ios", backend,
        live={"max_viewers": int(os.environ.get("LIVE_X86_MAX_VIEWERS", MAX_VIEWERS)),
              "cpu_percent": int(os.environ.get("LIVE_X86_CPU_PERCENT", CPU_BUDGET))},
    )
    session.size = backend.viewport or tuple(SCREEN)
    session.deadline = time.monotonic() + 7200
    Path(port_file).write_text(str(session.server_port), encoding="ascii")
    try:
        session.serve_forever(poll_interval=0.05)
    finally:
        session.live.close()


# ---------------------------------------------------------------------------------------------------------------
# Viewers and commands


def watcher(client, viewer, stop, sink, *, edge=EDGE, fps=VIEWER_FPS):
    """Poll frames like the browser player and record latency, bandwidth and frame kinds."""
    after, frames, data, latencies = 0, 0, 0, []
    kinds = Counter()
    statuses = set()
    started = time.monotonic()
    try:
        while not stop.is_set():
            sent = time.monotonic()
            body = client.live_frame(viewer, after, edge=edge, fps=fps, wait_ms=2000)
            elapsed_ms = (time.monotonic() - sent) * 1000
            meta, _ = decode_frame(body)
            data += len(body)
            statuses.add(meta.get("status"))
            if meta["kind"] in ("key", "delta", "idle"):
                kinds[meta["kind"]] += 1
            if meta["kind"] in ("key", "delta"):
                frames += 1
                # The first frame is the newest already captured, which can be old on a static screen.
                if after:
                    latencies.append(meta.get("age_ms", 0) + max(0.0, elapsed_ms - meta.get("wait_ms", 0)) / 2)
                after = meta["seq"]
    finally:
        try:
            client.live_leave(viewer)
        except (ClientError, OSError):
            pass
    spent = max(0.001, time.monotonic() - started)
    sink.update({
        "frames": frames, "fps": round(frames / spent, 2), "kbps": round(data * 8 / 1000 / spent, 1),
        "frame_age_ms_p50": percentile(latencies, 0.5), "frame_age_ms_p95": percentile(latencies, 0.95),
        "key_frames": kinds["key"], "delta_frames": kinds["delta"], "idle_frames": kinds["idle"],
        "statuses": sorted(str(status) for status in statuses),
    })


def viewers(clients_and_names):
    def work(stop):
        sinks = [{} for _ in clients_and_names]
        threads = [
            threading.Thread(target=watcher, args=(client, name, stop, sink), daemon=True)
            for (client, name), sink in zip(clients_and_names, sinks)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        merged = {}
        all_kinds = Counter()
        for sink in sinks:
            for kind in ("key_frames", "delta_frames", "idle_frames"):
                all_kinds[kind] += sink.get(kind, 0)
        for index, sink in enumerate(sinks, 1):
            for key, value in sink.items():
                if key in ("statuses",):
                    continue
                merged[f"viewer{index}_{key}"] = value
        total_key = all_kinds["key_frames"]
        total_delta = all_kinds["delta_frames"]
        merged.update({
            "key_frames": total_key, "delta_frames": total_delta, "idle_frames": all_kinds["idle_frames"],
            "delta_ratio": round(total_delta / (total_key + total_delta), 3) if total_key + total_delta else None,
            "fps": round(sum(sink.get("fps") or 0 for sink in sinks), 2),
            "statuses": sorted({status for sink in sinks for status in sink.get("statuses") or []}),
            "frame_age_ms_p50": percentile(
                [sink["frame_age_ms_p50"] for sink in sinks if sink.get("frame_age_ms_p50") is not None], 0.5),
            "frame_age_ms_p95": percentile(
                [sink["frame_age_ms_p95"] for sink in sinks if sink.get("frame_age_ms_p95") is not None], 0.95),
        })
        return merged
    return work


def count_calls(log_path, command):
    if not log_path or not Path(log_path).exists():
        return 0
    total = 0
    for line in Path(log_path).read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        argv = entry.get("argv") or []
        if argv and argv[0] == command:
            total += 1
    return total


def read_calls(log_path):
    calls = []
    if not log_path or not Path(log_path).exists():
        return calls
    for line in Path(log_path).read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("argv"), list) and entry["argv"]:
            calls.append(str(entry["argv"][0]))
    return calls


def read_secure_value(state_path):
    """The synthetic secure field's value, read from the fake device state (never from the session)."""
    try:
        return str(json.loads(Path(state_path).read_text(encoding="utf-8")).get("secure_value") or "")
    except (OSError, ValueError):
        return None


def battery(client, *, log_path, app_id, state_path):
    """Open/dismiss pickers, verify text.replace and text.clear, reject an untargeted secure entry, type into
    the secure field through a password selector, round-trip the pasteboard, exercise biometrics."""
    report = {"latencies": [], "failures": [], "steps": [], "checks": {}}

    def call(label, name, params):
        started = time.monotonic()
        try:
            reply = client.command(name, params, f"x86sim-{label}-{secrets.token_hex(3)}")
        except ClientError as error:
            report["latencies"].append(round((time.monotonic() - started) * 1000, 2))
            report["failures"].append({"label": label, "status": error.status, "code": error.code})
            raise
        report["latencies"].append(round((time.monotonic() - started) * 1000, 2))
        report["steps"].append(label)
        result = reply.get("result") if isinstance(reply, dict) else None
        return result if isinstance(result, dict) else {}

    def snapshot():
        return call("tree", "tree.snapshot", {"limit": 500})

    def tap(label, x, y):
        return call(label, "pointer.click", {"x": int(x), "y": int(y)})

    checks = report["checks"]
    status = call("app-status", "app.status", {"id": app_id})
    checks["app_installed"] = bool(status.get("installed"))

    tap("focus-field", SCREEN[0] // 2, 300)
    tree = snapshot()
    checks["focused_text_field"] = any(
        node.get("accessibility_id") == TEXT_FIELD_ID and (node.get("properties") or {}).get("focused")
        for node in tree.get("nodes", [])
    )
    replacement = call("replace", "text.replace", {"text": "Synthetic 42"})
    checks["text_replace_verified"] = bool(replacement.get("ok")) and bool(replacement.get("verified"))
    tree = snapshot()
    checks["text_replace_readback"] = any(
        node.get("accessibility_id") == TEXT_FIELD_ID and node.get("value") == "Synthetic 42"
        for node in tree.get("nodes", [])
    )
    inserted = call("insert", "text.insert", {"text": "!"})
    tree = snapshot()
    checks["text_insert_appended"] = bool(inserted.get("ok")) and any(
        node.get("accessibility_id") == TEXT_FIELD_ID and node.get("value") == "Synthetic 42!"
        for node in tree.get("nodes", [])
    )
    cleared = call("clear", "text.clear", {})
    tree = snapshot()
    checks["text_clear_plain"] = bool(cleared.get("verified")) and any(
        node.get("accessibility_id") == TEXT_FIELD_ID and node.get("value") == ""
        for node in tree.get("nodes", [])
    )

    kb_before = call("kb-visible-before", "keyboard.visible", {})
    kb_dismiss = call("kb-dismiss", "keyboard.dismiss", {})
    kb_after = call("kb-visible-after", "keyboard.visible", {})
    checks["keyboard_dismissed"] = (
        kb_before.get("visible") is True
        and kb_dismiss.get("dismissed") is True
        and kb_dismiss.get("was_visible") is True
        and kb_after.get("visible") is False
    )

    scrolled = call("scroll", "pointer.scroll", {"x": SCREEN[0] // 2, "y": 400, "dy": -3})
    checks["pointer_scroll"] = bool(scrolled.get("ok"))

    rotated = call("rotate-left", "device.rotate", {"direction": "left"})
    try:
        checks["rotate_to_landscape"] = (
            rotated.get("verified") is True
            and "landscape" in str(rotated.get("orientation") or "").lower()
            and rotated.get("viewport") == [SCREEN[1], SCREEN[0]]
        )
        landscape_click = tap("landscape-click", 600, 200)
        checks["landscape_pointer_click"] = bool(landscape_click.get("ok"))
    finally:
        restored = call("rotate-right", "device.rotate", {"direction": "right"})
    checks["rotate_back_portrait"] = (
        restored.get("verified") is True
        and restored.get("orientation") == "portrait"
        and restored.get("viewport") == list(SCREEN)
    )

    tap("secure-entry", SECURE_BUTTON[0] + 40, SECURE_BUTTON[1] + 20)
    tree = snapshot()
    secure_nodes = [node for node in tree.get("nodes", []) if (node.get("properties") or {}).get("password")]
    checks["secure_field_redacted"] = bool(secure_nodes) and "Synthetic-Secret" not in json.dumps(tree)
    typed_before = count_calls(log_path, "type")
    try:
        client.command("text.replace", {"text": "should not dispatch"},
                       f"x86sim-secure-{secrets.token_hex(3)}")
        checks["secure_replace_rejected"] = False
    except ClientError as error:
        checks["secure_replace_rejected"] = (error.status == 422 and error.code == "element_not_actionable")
    checks["secure_replace_not_dispatched"] = count_calls(log_path, "type") == typed_before

    # #130: the guest pasteboard, and secure entry aimed at the password element.
    try:
        token = f"pasteboard-{secrets.token_hex(4)}"
        call("clipboard-set", "clipboard.set", {"text": token})
        checks["clipboard_round_trip"] = call("clipboard-get", "clipboard.get", {}).get("text") == token
        secret = f"Syn-{secrets.token_hex(5)}!"
        password = {"properties": {"password": True}}
        replies = [call("secure-replace", "text.replace", {"selector": password, "text": secret})]
        checks["secure_replace_typed"] = read_secure_value(state_path) == secret
        replies.append(call("secure-append", "text.insert", {"selector": password, "text": "9"}))
        checks["secure_insert_appended"] = read_secure_value(state_path) == secret + "9"
        checks["secure_entry_unverified"] = all(
            reply.get("secure") is True and reply.get("text_verification") == "unverified" for reply in replies)
        tree = snapshot()
        checks["secure_value_never_returned"] = secret not in json.dumps(replies) and secret not in json.dumps(tree)
        checks["secure_entry_kept_pasteboard"] = call("clipboard-get-after", "clipboard.get", {}).get("text") == token
        call("secure-clear", "text.clear", {"selector": password})
        checks["secure_clear"] = read_secure_value(state_path) == ""
    finally:
        tap("secure-back", BACK_BUTTON[0] + 10, BACK_BUTTON[1] + 10)

    for kind, (left, top) in PICKER_BUTTONS.items():
        tap(f"{kind}-open", left + 55, top + 25)
        tree = snapshot()
        remote = [node for node in tree.get("nodes", []) if node.get("remote")]
        checks[f"picker_{kind}_surfaced"] = bool(remote) and all(
            node.get("picker_kind") == kind for node in remote)
        tap(f"{kind}-dismiss", 330, 470)
        tree = snapshot()
        checks[f"picker_{kind}_dismissed"] = not [node for node in tree.get("nodes", []) if node.get("remote")]

    background = call("background", "app.background", {"id": app_id})
    checks["app_background"] = bool(background.get("backgrounded"))
    foreground = call("foreground", "app.foreground", {"id": app_id})
    checks["app_foreground"] = bool(foreground.get("foreground"))
    ready = call("wait-ready", "app.wait_ready", {"id": app_id, "timeout_ms": 5000, "stable_ms": 100})
    checks["app_wait_ready"] = (
        ready.get("ok") is True
        and ready.get("ready") is True
        and ready.get("foreground") is True
        and (ready.get("nodes") or 0) >= 1
    )

    enroll = call("biometric-enroll", "device.biometric", {"action": "enroll", "biometry": "face"})
    match = call("biometric-match", "device.biometric", {"action": "match", "biometry": "face"})
    checks["biometric"] = (enroll.get("ok") is True and enroll.get("action") == "enroll"
                           and match.get("ok") is True and match.get("action") == "match")
    report["command_ms_p50"] = percentile(report["latencies"], 0.5)
    report["command_ms_p95"] = percentile(report["latencies"], 0.95)
    report["command_ms_max"] = percentile(report["latencies"], 1.0)
    report["commands"] = len(report["latencies"])
    return report


def battery_work(client, log_path, app_id, state_path):
    def work(_stop):
        try:
            return battery(client, log_path=log_path, app_id=app_id, state_path=state_path)
        except BaseException as error:  # noqa: BLE001 - a broken command battery must fail the job
            return {
                "error": f"{type(error).__name__}: {error}",
                "traceback": traceback.format_exc(),
                "checks": {"battery_no_error": False},
                "failures": [{"label": "battery", "status": None, "code": type(error).__name__}],
                "latencies": [], "commands": 0,
            }
    return work


def live_status(client):
    return json.loads(client.fetch("/v2/live/status"))


def health(client):
    return json.loads(client.fetch("/v1/health"))


def wait_until(condition, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def write_config(path, value):
    Path(path).write_text(json.dumps(value), encoding="utf-8")


# ---------------------------------------------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("live-view-x86sim.json"))
    parser.add_argument("--calls-log", type=Path, default=Path("live-view-x86sim-calls.jsonl"))
    parser.add_argument("--seconds", type=float, default=5.0)
    parser.add_argument("--cpu-percent", type=int, default=CPU_BUDGET)
    parser.add_argument("--serve", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.serve:
        return serve(args.serve)

    work = Path(tempfile.mkdtemp(prefix="live-x86sim-", dir=os.environ.get("RUNNER_TEMP")))
    token = secrets.token_hex(32)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Actions hides this line and masks the value; anywhere else it would only print the token.
        print(f"::add-mask::{token}", flush=True)
    token_file = work / "token"
    with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
        handle.write(token)

    data_dir = work / "x86data"
    sim_env = data_dir / "var" / f"device-a64-{DEVICE}" / "sim.env"
    sim_env.parent.mkdir(parents=True)
    sim_env.write_text(f"SIMULATOR_UDID={DEVICE_UDID}\n", encoding="utf-8")
    simax_name = f"x86sim-ax-{DEVICE_UDID}-{DEVICE_PID}.sock"
    # AF_UNIX paths are short. Keep device state where the policy asks, but bind the socket in a short directory.
    runtime_base = None
    for base in (work, Path("/tmp"), Path(tempfile.gettempdir())):
        candidate = base if base == work else base / f"uita-x86sim-{secrets.token_hex(4)}"
        if len(str(candidate / "runtime" / simax_name)) <= 100:
            runtime_base = candidate
            break
    if runtime_base is None:
        raise RuntimeError("No short directory is available for the SIMAX socket.")
    runtime_dir = runtime_base / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    state_path = work / "state.json"
    config_path = work / "config.json"
    call_log = work / "calls.jsonl"
    recover_marker = work / "recover-invoked"
    write_config(state_path, {
        "phone": DEVICE, "app": APP_ID, "apps": [APP_ID], "installed": True, "running": True,
        "pid": DEVICE_PID, "front": [APP_ID], "app_state": "main", "text_value": "",
        "secure_value": "Synthetic-Secret-1!", "biometric": {"enrolled": False, "last": None},
    })
    write_config(config_path, {})

    simax_path = runtime_dir / simax_name
    port_file = work / "port"
    child_log = work / "session.log"
    env = {
        **os.environ,
        "UI_TEST_IOS_BACKEND": "x86sim",
        "UI_TEST_IOS_X86SIM": str(FAKE_CLI),
        "UI_TEST_TRANSPORT": "local",  # the harness serves on loopback; x86sim refuses public tunnels (#117)
        "UI_TEST_DEVICE": DEVICE,
        "UI_TEST_APP_IDS": APP_ID,
        "UI_TEST_APP_INSTALLS": "{}",
        "UI_TEST_IOS_SECURE_FIELD_IDS": SECURE_FIELD_ID,
        "X86SIM_DATA": str(data_dir),
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "X86SIM_FAKE_STATE": str(state_path),
        "X86SIM_FAKE_CONFIG": str(config_path),
        "X86SIM_FAKE_LOG": str(call_log),
        "X86SIM_FAKE_APP": APP_ID,
        "LIVE_BENCH_DIGEST": hashlib.sha256(token.encode()).hexdigest(),
        "LIVE_X86_CPU_PERCENT": str(args.cpu_percent),
        "LIVE_X86_MAX_VIEWERS": str(MAX_VIEWERS),
        "LIVE_X86_RECOVER_MARKER": str(recover_marker),
    }
    if os.environ.get("RUNNER_TEMP"):
        env["RUNNER_TEMP"] = os.environ["RUNNER_TEMP"]

    report = {
        "harness": "synthetic x86sim CLI",
        "synthetic": True,
        "note": ("No real x86Sim runtime exists in this repository. The real ios_x86sim.X86Sim driver, live engine "
                 "and session server run against verification/fake_x86sim.py and a rendered 393x852 framebuffer."),
        "target": "ios",
        "backend": "x86sim",
        "platform": sys.platform,
        "cpu_scope": "session process only (process_metrics.host_process); synthetic CLI subprocesses excluded",
        "device": {"screen": list(SCREEN), "device": DEVICE, "app": APP_ID, "motion_hz": 30,
                   "cli": str(FAKE_CLI.relative_to(ROOT))},
        "cpu_budget_percent": args.cpu_percent,
        "max_viewers": MAX_VIEWERS,
        "metrics": "process_metrics.host_process via verification/live_view_benchmark.window",
        "phases": {},
        "checks": {},
    }
    child = None
    simax = None
    exit_code = 0
    try:
        simax = SimaxServer(simax_path, state_path, APP_ID, pid=DEVICE_PID).start()
        log_handle = child_log.open("w", encoding="utf-8")
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--serve", str(port_file), "--output",
             str(args.output), "--cpu-percent", str(args.cpu_percent)],
            env=env, stdout=log_handle, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 120
        while not port_file.exists() or not port_file.read_text(encoding="ascii").strip():
            if child.poll() is not None:
                raise RuntimeError("The synthetic x86sim session exited during startup:\n"
                                   + child_log.read_text(encoding="utf-8", errors="replace")[-4000:])
            if time.monotonic() > deadline:
                raise RuntimeError("The synthetic x86sim session did not publish its port.")
            time.sleep(0.1)
        url = f"http://127.0.0.1:{port_file.read_text(encoding='ascii').strip()}"

        def new_client():
            client = Client({"transport": "local", "url": url}, token_file)
            add_closers.append(client)
            return client

        add_closers = []
        client = new_client()
        pid = child.pid
        status = lambda: live_status(client)  # noqa: E731
        time.sleep(1.0)

        report["phases"]["idle_before"] = window(pid, 3.0)
        report["phases"]["idle_before"]["live"] = status()
        report["phases"]["idle_before"]["health_live_viewers"] = health(client).get("live_viewers")

        commands_phase = window(pid, max(args.seconds, 8.0), battery_work(client, call_log, APP_ID, state_path))
        report["phases"]["commands_without_viewer"] = commands_phase
        report["phases"]["commands_without_viewer"]["live"] = status()

        report["phases"]["one_viewer"] = window(pid, args.seconds, viewers([(new_client(), "x86-viewer-one")]))
        report["phases"]["one_viewer"]["live"] = status()

        report["phases"]["one_viewer_with_commands"] = window(
            pid, max(args.seconds + 8.0, 12.0),
            _combined(viewers([(new_client(), "x86-viewer-one")]), battery_work(client, call_log, APP_ID, state_path)),
        )
        report["phases"]["one_viewer_with_commands"]["live"] = status()

        crowd = [(new_client(), f"x86-viewer-{index}") for index in range(1, MAX_VIEWERS + 1)]
        report["phases"]["four_viewers_with_commands"] = window(
            pid, args.seconds,
            _combined(viewers(crowd), benchmark_commands(client, "crowd", interval=0.15)),
        )
        report["phases"]["four_viewers_with_commands"]["live"] = status()

        slow_before = status()
        write_config(config_path, {"screenshot_latency_ms": 150})
        slow = window(pid, max(args.seconds, 6.0), viewers([(new_client(), "x86-viewer-slow")]))
        slow_status = status()
        slow["live"] = slow_status
        report["phases"]["slow_capture"] = slow
        write_config(config_path, {})

        fail_before = status()
        write_config(config_path, {"fail_screenshot_modes": ["exit", "exit", "corrupt", "corrupt"]})
        failing = window(pid, max(args.seconds, 6.0), viewers([(new_client(), "x86-viewer-fail")]))
        failing["live"] = status()
        report["phases"]["capture_failures"] = failing
        write_config(config_path, {})
        # Let the failing capture thread retire so the resume phase starts with a fresh failure counter.
        wait_until(lambda: not status()["capturing"], timeout=8)

        resumed = window(pid, max(args.seconds, 4.0), viewers([(new_client(), "x86-viewer-resume")]))
        resumed["live"] = status()
        report["phases"]["recovered"] = resumed

        for extra in add_closers:
            try:
                extra.close()
            except OSError:
                pass
        add_closers = []
        client = new_client()
        wait_until(lambda: not status()["capturing"], timeout=10)
        time.sleep(0.5)
        report["phases"]["idle_after"] = window(pid, 3.0)
        report["phases"]["idle_after"]["live"] = status()
        report["phases"]["idle_after"]["health_live_viewers"] = health(client).get("live_viewers")
        captured_after = report["phases"]["idle_after"]["live"]["captures"]
        time.sleep(1.0)
        report["phases"]["idle_after"]["captures_stable"] = status()["captures"] == captured_after

        second = status()
        calls = read_calls(call_log)
        documented = {"screenshot", "snapshot", "ax-inspect", "app-state", "install", "launch", "home", "app",
                      "terminate", "tap", "type", "text", "key", "swipe", "drag", "long-press", "pinch",
                      "biometric", "pbcopy", "pbpaste", "rotate", "orientation"}
        unknown_calls = sorted(set(calls) - documented)

        before = report["phases"]["idle_before"]
        after = report["phases"]["idle_after"]
        one = report["phases"]["one_viewer"]
        one_cmd = report["phases"]["one_viewer_with_commands"]
        four = report["phases"]["four_viewers_with_commands"]
        command_checks = commands_phase.get("checks", {})
        slow_interval = None
        slow_captures = slow_status["captures"] - slow_before["captures"]
        if slow_captures > 0 and slow.get("seconds"):
            slow_interval = round(slow["seconds"] * 1000 / slow_captures, 1)
        errors_before = fail_before["errors"]
        errors_after = report["phases"]["capture_failures"]["live"]["errors"]
        seq_before_resume = report["phases"]["capture_failures"]["live"]["seq"]
        resumed_status = report["phases"]["recovered"]["live"]
        statuses = set(report["phases"]["capture_failures"].get("statuses") or [])
        statuses.update(report["phases"]["recovered"].get("statuses") or [])

        checks = {
            "no_capture_thread_before_viewers": (before["live"]["threads_started"] == 0
                                                 and before["live"]["captures"] == 0
                                                 and before["live"]["capturing"] is False
                                                 and before["health_live_viewers"] == 0),
            "commands_without_viewer_start_no_capture": (commands_phase["live"]["captures"] == 0
                                                         and commands_phase["live"]["threads_started"] == 0
                                                         and commands_phase["live"]["capturing"] is False),
            "one_viewer_receives_frames": (one.get("viewer1_frames") or 0) > 0 and (one.get("fps") or 0) > 0,
            "four_viewers_receive_frames": all((four.get(f"viewer{index}_frames") or 0) > 0
                                               for index in range(1, MAX_VIEWERS + 1)),
            "delta_and_key_frames_observed": ((one_cmd.get("delta_frames") or 0) > 0
                                              and (one_cmd.get("key_frames") or 0) > 0),
            "command_failures_none": (not commands_phase.get("failures") and not one_cmd.get("failures")
                                      and not four.get("command_failures")
                                      and not commands_phase.get("error") and not one_cmd.get("error")),
            "slow_capture_interval_stretched": (slow_interval is not None and slow_interval >= 450
                                                and (slow_status.get("last_capture_ms") or 0) >= 120),
            "slow_capture_cpu_within_budget": (slow.get("cpu_percent") or 0) <= args.cpu_percent * 3 + 6,
            "transient_capture_errors_observed": errors_after > errors_before,
            "frames_resumed_after_failures": (resumed_status["seq"] > seq_before_resume
                                              and resumed_status["status"] == "ok"
                                              and any(value == "ok" for value in statuses)),
            "capture_stopped_after_viewers": (after["live"]["capturing"] is False
                                              and after["live"]["captures"] == captured_after
                                              and after.get("captures_stable") is True),
            "no_unknown_synthetic_cli_calls": not unknown_calls,
            "recover_never_invoked": not recover_marker.exists(),
        }
        checks.update({name: bool(value) for name, value in command_checks.items()})
        checks.update({name: bool(value) for name, value in (one_cmd.get("checks") or {}).items()})
        report["checks"] = checks
        report["concurrency"] = {
            "slow_capture_interval_ms": slow_interval,
            "slow_capture_last_capture_ms": slow_status.get("last_capture_ms"),
            "slow_capture_cpu_percent": slow.get("cpu_percent"),
            "cpu_tolerance_percent": args.cpu_percent * 3 + 6,
            "errors_before": errors_before,
            "errors_after": errors_after,
            "statuses_seen": sorted(statuses),
            "cli_calls": len(calls),
            "cli_commands": dict(Counter(calls)),
            "unknown_cli_commands": unknown_calls,
            "recover_invoked": recover_marker.exists(),
        }
        report["final_live_status"] = second
        report["synthetic_note"] = "All numbers are for the synthetic x86sim CLI, not a real simulator."
        exit_code = 0 if all(checks.values()) else 1
    except BaseException as error:  # noqa: BLE001 - report a failed run with evidence
        report["error"] = f"{type(error).__name__}: {error}"
        report["traceback"] = traceback.format_exc()
        report["checks"] = {**report.get("checks", {}), "no_harness_error": False}
        exit_code = 1
    finally:
        for extra in locals().get("add_closers", []):
            try:
                extra.close()
            except OSError:
                pass
        if child is not None:
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
        if simax is not None:
            simax.stop()

    args.output.write_text(json.dumps(report, indent=2), encoding="utf-8")
    try:
        Path(args.calls_log).write_text(
            call_log.read_text(encoding="utf-8") if call_log.exists() else "", encoding="utf-8")
    except OSError:
        pass
    print(json.dumps(report, indent=2))

    if os.environ.get("GITHUB_STEP_SUMMARY"):
        rows = [
            ("Idle, no viewer", report.get("phases", {}).get("idle_before", {})),
            ("Commands, no viewer", report.get("phases", {}).get("commands_without_viewer", {})),
            ("One viewer 960px", report.get("phases", {}).get("one_viewer", {})),
            ("One viewer + commands", report.get("phases", {}).get("one_viewer_with_commands", {})),
            ("Four viewers + commands", report.get("phases", {}).get("four_viewers_with_commands", {})),
            ("Slow capture 150 ms", report.get("phases", {}).get("slow_capture", {})),
            ("Transient failures", report.get("phases", {}).get("capture_failures", {})),
            ("Recovered", report.get("phases", {}).get("recovered", {})),
            ("Idle after viewers", report.get("phases", {}).get("idle_after", {})),
        ]
        lines = [
            "### Live view · synthetic x86sim CLI", "",
            "> Synthetic harness: no real x86Sim runtime. The real x86sim driver and live engine run against "
            "`verification/fake_x86sim.py` and a rendered 393x852 framebuffer.", "",
            "| Phase | CPU % of a core | RSS MiB | FPS | Frame age p50/p95 ms | Command p50/p95 ms | Key/delta frames |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
        for name, value in rows:
            lines.append(
                f"| {name} | {value.get('cpu_percent', '')} | {value.get('memory_mib', '')} | "
                f"{value.get('fps', '')} | {value.get('frame_age_ms_p50', '')}/{value.get('frame_age_ms_p95', '')} | "
                f"{value.get('command_ms_p50', '')}/{value.get('command_ms_p95', '')} | "
                f"{value.get('key_frames', '')}/{value.get('delta_frames', '')} |")
        concurrency = report.get("concurrency", {})
        lines += [
            "", f"Slow-capture interval: `{concurrency.get('slow_capture_interval_ms')}` ms · "
            f"last capture `{concurrency.get('slow_capture_last_capture_ms')}` ms · "
            f"CPU `{concurrency.get('slow_capture_cpu_percent')}`% (tolerance "
            f"`{concurrency.get('cpu_tolerance_percent')}`%)",
            f"Transient errors: `{concurrency.get('errors_before')}` → `{concurrency.get('errors_after')}` · "
            f"statuses `{concurrency.get('statuses_seen')}`",
            "", f"Checks: `{json.dumps(report.get('checks', {}))}`",
        ]
        if report.get("error"):
            lines.insert(2, f"**Run failed:** `{report['error']}`")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    return exit_code


def _combined(*works):
    """Run several work functions in parallel and merge their result dictionaries."""
    def work(stop):
        results = [{} for _ in works]
        threads = [
            threading.Thread(target=lambda slot=slot, item=item: slot.update(item(stop) or {}), daemon=True)
            for slot, item in zip(results, works)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=90)
        merged = {}
        for value in results:
            for key, item in value.items():
                name, suffix = key, 1
                while name in merged:
                    name, suffix = f"{key}_{suffix}", suffix + 1
                merged[name] = item
        return merged
    return work


if __name__ == "__main__":
    sys.exit(main())
