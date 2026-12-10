"""Measure live view on the WebDriver (Appium) Android backend, including cost and command priority.

    python verification/live_view_webdriver.py --appium-url http://127.0.0.1:4723 \
        --device emulator-5554 --caps '{"platformName":"Android",...}' --output live-view-webdriver.json

The session runs in a child process from this checkout with the real Android backend wrapped by the Appium
adapter (`webdriver_driver.WebDriverMobile`). This process plays up to four viewers and the automation client,
and reads the child's CPU time and resident memory from the operating system.

WebDriver live capture is exclusive: the capture path takes the session command lock for each frame. The phases
therefore check that commands never get `session_busy` because of streaming, and that capture costs nothing while
nobody watches.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "verification"))

from agent import Client, ClientError  # noqa: E402
from live_view_benchmark import combined, percentile, watcher, window  # noqa: E402


CAPABILITIES_QUERY = "/v2/capabilities"
STATUS_QUERY = "/v2/live/status"


def serve(state_file, cpu_percent):
    """Child process: a real Session with the Appium WebDriver backend, exactly as the action wires it."""
    from mobile import Android
    from session import Session, load_driver
    from webdriver_driver import WebDriverMobile

    endpoint = os.environ["LIVE_WEBDRIVER_URL"]
    capabilities = json.loads(os.environ["LIVE_WEBDRIVER_CAPS"])
    device = os.environ.get("LIVE_WEBDRIVER_DEVICE", "")
    # As session.py does for webdriver-url: UiAutomator2 owns the device's single UiAutomation client.
    os.environ["UI_TEST_ANDROID_A11Y_DAEMON"] = "0"
    mobile = Android(device)
    driver = load_driver(mobile, "android")
    driver = WebDriverMobile(endpoint, capabilities, driver, "android")
    session = Session(os.environ["LIVE_WEBDRIVER_DIGEST"], driver, "android", driver,
                      live={"max_viewers": 4, "cpu_percent": cpu_percent})
    session.capture()  # sets session.size from the first Appium screenshot
    session.deadline = time.monotonic() + 1800
    Path(state_file).write_text(str(session.server_port), encoding="ascii")
    try:
        session.serve_forever(poll_interval=0.05)
    finally:
        session.live.close()


def linked_checks(report, status_after_stop):
    checks = {
        "no_capture_before_the_first_viewer": (
            report["idle_before"]["live"]["threads_started"] == 0
            and report["idle_before"]["live"]["captures"] == 0
            and not report["idle_before"]["live"]["capturing"]),
        "no_capture_while_only_commands_run": (
            report["commands_without_viewer"]["live"]["captures"] == 0
            and report["commands_without_viewer"]["live"]["threads_started"] == 0),
        # Compared with the count taken once capture retired: a slow Appium screenshot may finish after the viewers left.
        "capture_stopped_after_the_last_viewer": (
            not status_after_stop["capturing"]
            and status_after_stop["captures"] == report["captures_at_stop"]),
        "commands_never_report_session_busy": not any(
            failure for name, failure in report["command_failures"].items()
            if failure.get("session_busy") or failure.get("http_503") or failure.get("http_504")),
        "frames_were_delivered": report["one_viewer"].get("fps", 0) > 0,
    }
    return checks


def text_field_center(client, screen):
    """Ask the fixture for its EditText and return the centre of its screenshot bounds."""
    try:
        reply = client.command("tree.snapshot", {"limit": 400})
    except (ClientError, OSError, ValueError):
        return None
    result = reply.get("result") if isinstance(reply, dict) else None
    for node in (result or {}).get("nodes") or []:
        if not isinstance(node, dict) or node.get("visible") is False:
            continue
        native = node.get("native") or {}
        role = str(node.get("role") or "")
        raw = str(node.get("native_role") or native.get("class") or "")
        if role != "textbox" and "EditText" not in raw:
            continue
        bounds = node.get("bounds")
        if not isinstance(bounds, dict):
            continue
        width, height = bounds.get("width"), bounds.get("height")
        if not (isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
            continue
        return bounds.get("x", 0) + width // 2, bounds.get("y", 0) + height // 2
    return None


def build_actions(client, size):
    """One command cycle that exercises a tree read, a tap, text insertion and a scroll/swipe."""
    width, height = size
    target = text_field_center(client, size)
    actions = [
        ("tree.snapshot", {"limit": 400}),
        ("pointer.click", {"x": target[0] if target else width // 2,
                           "y": target[1] if target else height // 3}),
        ("text.insert", {"text": "live"}),
        ("pointer.swipe", {"x": width // 2, "y": round(height * 0.75),
                           "end_x": width // 2, "end_y": round(height * 0.35), "duration_ms": 400}),
    ]
    return actions, target is not None


def command_work(client, label, actions, interval=0.08):
    """Issue the command cycle until stopped and record per-command latency and failures."""
    def work(stop):
        latencies, failures, index = {}, {}, 0
        while not stop.is_set():
            for command, params in actions:
                if stop.is_set():
                    break
                started = time.monotonic()
                try:
                    reply = client.command(command, params, f"{label}-{index}-{secrets.token_hex(2)}")
                    if not reply.get("ok"):
                        bucket = failures.setdefault(command, {})
                        bucket["not_ok"] = bucket.get("not_ok", 0) + 1
                except ClientError as error:
                    key = str(error.code or error.status)
                    bucket = failures.setdefault(command, {})
                    bucket[key] = bucket.get(key, 0) + 1
                    if error.status in (503, 504):
                        bucket[f"http_{error.status}"] = bucket.get(f"http_{error.status}", 0) + 1
                latencies.setdefault(command, []).append((time.monotonic() - started) * 1000)
                index += 1
                time.sleep(interval)
        all_latencies = [value for values in latencies.values() for value in values]
        return {
            "commands": index,
            "command_ms_p50": percentile(all_latencies, 0.5),
            "command_ms_p95": percentile(all_latencies, 0.95),
            "command_ms_max": percentile(all_latencies, 1.0),
            "by_command": {name: {"count": len(values), "p50": percentile(values, 0.5),
                                  "p95": percentile(values, 0.95), "max": percentile(values, 1.0)}
                           for name, values in latencies.items()},
            "failures": failures,
        }
    return work


def wait_until(condition, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return condition()


def summarize_failures(phases):
    totals = {}
    for phase in phases.values():
        for command, value in (phase.get("failures") or {}).items():
            bucket = totals.setdefault(command, {})
            if isinstance(value, dict):
                for key, count in value.items():
                    bucket[key] = bucket.get(key, 0) + count
            else:
                bucket["failed"] = bucket.get("failed", 0) + value
    return totals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--appium-url", default="http://127.0.0.1:4723")
    parser.add_argument("--device", default="emulator-5554")
    parser.add_argument("--caps", required=True, help="W3C Appium capabilities as a JSON object")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--cpu-percent", type=int, default=10)
    parser.add_argument("--serve", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        return serve(args.serve, args.cpu_percent)

    try:
        capabilities = json.loads(args.caps)
    except ValueError as error:
        parser.error(f"--caps is not valid JSON: {error}")
    if not isinstance(capabilities, dict) or str(capabilities.get("platformName", "")).lower() != "android":
        parser.error("--caps must be a JSON object with platformName Android")

    work = Path(tempfile.mkdtemp(prefix="live-webdriver-", dir=os.environ.get("RUNNER_TEMP") or None))
    token = secrets.token_hex(32)
    token_file = work / "token"
    with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as handle:
        handle.write(token)
    port_file = work / "port"
    log_lines = []
    child = subprocess.Popen(
        [sys.executable, __file__, "--appium-url", args.appium_url, "--device", args.device,
         "--caps", args.caps, "--output", str(args.output), "--seconds", str(args.seconds),
         "--cpu-percent", str(args.cpu_percent), "--serve", str(port_file)],
        env={**os.environ,
             "LIVE_WEBDRIVER_URL": args.appium_url,
             "LIVE_WEBDRIVER_CAPS": args.caps,
             "LIVE_WEBDRIVER_DEVICE": args.device,
             "LIVE_WEBDRIVER_DIGEST": hashlib.sha256(token.encode()).hexdigest()})
    report = {"track": "webdriver-android", "platform": sys.platform,
              "harness": "real fixture emulator + Appium UiAutomator2 session",
              "device": args.device, "cpu_budget_percent": args.cpu_percent,
              "capabilities": {key: value for key, value in capabilities.items()
                               if key in ("platformName", "appium:automationName", "appium:appPackage",
                                          "appium:appActivity")}}
    try:
        deadline = time.monotonic() + 180
        while not port_file.exists() or not port_file.read_text(encoding="ascii"):
            if child.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("The WebDriver session did not start inside the 180 s budget.")
            time.sleep(0.2)
        url = f"http://127.0.0.1:{port_file.read_text(encoding='ascii')}"
        client = Client({"transport": "local", "url": url}, token_file)
        status = lambda: json.loads(client.fetch(STATUS_QUERY))  # noqa: E731
        capabilities_payload = json.loads(client.fetch(CAPABILITIES_QUERY))
        report["commands"] = sorted(capabilities_payload.get("commands") or [])
        size = (capabilities_payload["screen"]["width"], capabilities_payload["screen"]["height"])
        report["screen"] = list(size)
        time.sleep(2)

        report["idle_before"] = window(child.pid, max(3.0, args.seconds / 2))
        report["idle_before"]["live"] = status()

        actions, found_text_field = build_actions(client, size)
        report["fixture_text_field"] = found_text_field
        report["commands_without_viewer"] = window(
            child.pid, max(3.0, args.seconds / 2), command_work(client, "baseline", actions))
        report["commands_without_viewer"]["live"] = status()

        report["one_viewer"] = window(child.pid, args.seconds,
                                      watcher(client, "webdriver-viewer-1", 960, 10))
        report["one_viewer_with_commands"] = window(child.pid, args.seconds, combined(
            watcher(client, "webdriver-viewer-1", 960, 10), command_work(client, "watched", actions)))
        report["four_viewers_with_commands"] = window(child.pid, args.seconds, combined(
            *(watcher(Client({"transport": "local", "url": url}, token_file), f"webdriver-viewer-{n}", 960, 10)
              for n in range(1, 5)),
            command_work(client, "crowded", actions)))
        crowded = report["four_viewers_with_commands"]
        # combined() suffixes repeated keys (fps, fps_1, ...); report the total across the four viewers.
        crowded["per_viewer_fps"] = [crowded[key] for key in sorted(crowded) if key == "fps" or key.startswith("fps_")]
        crowded["fps"] = round(sum(crowded["per_viewer_fps"]), 2)
        report["live_after_watching"] = status()

        stopped = wait_until(lambda: not status()["capturing"], 15)
        captured = status()["captures"]
        time.sleep(0.8)
        stable = status()
        report["idle_after"] = window(child.pid, max(3.0, args.seconds / 2))
        report["idle_after"]["live"] = stable
        report["capture_stopped_within_15s"] = stopped
        report["captures_at_stop"] = captured
        report["captures_stable_after_stop"] = stable["captures"] == captured
        report["command_failures"] = summarize_failures({
            name: report[name] for name in ("commands_without_viewer", "one_viewer_with_commands",
                                            "four_viewers_with_commands")})
        frames = report["live_after_watching"]["frames"]
        report["delta_ratio"] = round(report["live_after_watching"]["deltas"] / frames, 3) if frames else 0.0
        checks = linked_checks(report, stable)
        checks["capture_stopped_within_15s"] = stopped and report["captures_stable_after_stop"]
        report["checks"] = checks
        report["passed"] = all(checks.values())
        client.close()
    except Exception as error:  # noqa: BLE001 - report any harness failure as evidence instead of a bare traceback
        report["checks"] = {"harness_completed": {
            "ok": False, "detail": f"{type(error).__name__}: {error}"}}
        report["command_failures"] = {}
        report["passed"] = False
        log_lines.append(f"harness failed: {type(error).__name__}: {error}")
    finally:
        child.terminate()
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
        token_file.unlink(missing_ok=True)
        log_lines.append("token file removed")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report.get(key) for key in ("track", "screen", "checks", "passed")}, indent=2))
    log_path = args.output.with_suffix(".log")
    log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY") and "idle_before" in report:
        rows = [("Idle, no viewer", report["idle_before"]),
                ("Commands, no viewer", report["commands_without_viewer"]),
                ("One viewer", report["one_viewer"]),
                ("One viewer + commands", report["one_viewer_with_commands"]),
                ("Four viewers + commands", report["four_viewers_with_commands"]),
                ("Idle after viewers", report["idle_after"])]
        lines = ["### Live view · WebDriver Android", "",
                 "| Phase | CPU % of a core | Memory MiB | FPS | Frame age p50/p95 ms | Delta ratio | Command p50/p95 ms |",
                 "| --- | --- | --- | --- | --- | --- | --- |"]
        for name, value in rows:
            lines.append(
                f"| {name} | {value['cpu_percent']} | {value['memory_mib']} | {value.get('fps', '')} | "
                f"{value.get('latency_ms_p50', '')}/{value.get('latency_ms_p95', '')} | "
                f"{report.get('delta_ratio', '') if name.startswith(('One viewer', 'Four')) else ''} | "
                f"{value.get('command_ms_p50', '')}/{value.get('command_ms_p95', '')} |")
        lines += ["", f"Screen: {report.get('screen')}",
                  f"Fixture text field found: {report.get('fixture_text_field')}",
                  f"Checks: `{json.dumps(report['checks'])}`", ""]
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("\n".join(lines) + "\n")
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
