"""End-to-end browser check for the live viewer and dashboard UX, without a device or third-party browser driver.

    python verification/live_view_browser_e2e.py --output live-view-browser-e2e.json

Two real `Session` HTTP servers on 127.0.0.1:0 use a synthetic backend that produces a changing PNG for every
capture (Pillow is used here only). A two-seat `SessionGroup` is served by the real local dashboard relay. A Node
script (verification/live_view_browser_e2e.mjs, no npm dependencies) drives headless Chrome through the DevTools
protocol and reports what the browser actually did; this process checks the synthetic backend and the request
paths the servers received. Tokens stay in this process and in Chrome's Authorization headers.
"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import dashboard  # noqa: E402
from agent import Client  # noqa: E402
import session as session_module  # noqa: E402
from ui_sdk import SessionGroup  # noqa: E402


class SyntheticDevice:
    """A backend and driver whose screen changes on every capture, so the browser player sees key frames."""

    live_policy = {"exclusive": True, "min_interval": 0.05, "duty": 1.0, "quiet": 0.0}

    def __init__(self, name, size=(320, 240)):
        self.name = name
        self.size = size
        self.step = 0
        self.calls = []
        self.lock = threading.Lock()

    def capabilities(self):
        return ["pointer.click", "pointer.drag", "pointer.swipe", "text.insert", "keyboard.press",
                "tree.snapshot", "device.info"]

    def execute(self, command, params):
        with self.lock:
            self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            return {"nodes": [], "truncated": False}
        if command == "device.info":
            return {"name": self.name, "viewport": {"width": self.size[0], "height": self.size[1]}}
        return {"applied": True}

    def capture(self):
        from PIL import Image, ImageDraw
        with self.lock:
            self.step += 1
            step = self.step
        width, height = self.size
        image = Image.new("RGB", self.size, (12, 24, 40 + (step * 7) % 180))
        draw = ImageDraw.Draw(image)
        left = 8 + (step * 11) % max(1, width - 72)
        draw.rectangle((left, 32, left + 64, 112), fill=(250, (step * 23) % 256, 40))
        draw.rectangle((0, height - 24, min(width, 8 + (step * 17) % width), height - 8),
                       fill=(40, 200, 90))
        output = io.BytesIO()
        image.save(output, "PNG", compress_level=1)
        return output.getvalue()


class RecordingSessionHandler(session_module.Handler):
    def _record(self):
        paths = getattr(self.server, "recorded_paths", None)
        if paths is not None:
            paths.append(self.path)

    def do_GET(self):
        self._record()
        return super().do_GET()

    def do_POST(self):
        self._record()
        return super().do_POST()


class RecordingDashboardHandler(dashboard.Handler):
    def _record(self):
        paths = getattr(self.server, "recorded_paths", None)
        if paths is not None:
            paths.append(self.path)

    def do_GET(self):
        self._record()
        return super().do_GET()

    def do_POST(self):
        self._record()
        return super().do_POST()


def start_session(name, device, token, work):
    token_file = Path(work, f"{name}.token")
    token_file.write_text(token, encoding="ascii")
    try:
        os.chmod(token_file, 0o600)
    except OSError:
        pass
    server = session_module.Session(
        hashlib.sha256(token.encode()).hexdigest(), device, name, device,
        live={"max_viewers": 4, "cpu_percent": 50})
    server.size = device.size
    server.recorded_paths = []
    server.RequestHandlerClass = RecordingSessionHandler
    server.deadline = time.monotonic() + 900
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
    thread.start()
    return server, thread, token_file


def find_chrome():
    candidates = [os.environ.get("CHROME_BIN"), "google-chrome", "google-chrome-stable", "chromium", "chromium-browser"]
    if sys.platform == "win32":
        for root in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
                     os.environ.get("LOCALAPPDATA")):
            if root:
                candidates.append(str(Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    elif sys.platform == "darwin":
        candidates.append("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    for candidate in candidates:
        if candidate and (found := shutil.which(candidate)):
            return found
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("Google Chrome was not found. Set CHROME_BIN to its executable.")


def status_of(client):
    return json.loads(client.fetch("/v2/live/status"))


def sanitize(text, secrets):
    value = str(text)
    for secret in secrets:
        if secret:
            value = value.replace(secret, "<redacted>")
    return value


def backend_checks(device, accepted):
    with device.lock:
        calls = list(device.calls)
    commands = [command for command, _ in calls]
    expected = ["pointer.click", "text.insert", "keyboard.press", "keyboard.press", "keyboard.press"]
    detail = {"commands": commands, "calls": calls}
    ok = commands == expected and accepted >= 5
    if ok:
        text_params = calls[1][1]
        keys = [calls[index][1].get("keys") for index in (2, 3, 4)]
        ok = text_params.get("text") == "hi" and keys == [["enter"], ["backspace"], ["left"]]
    return {"ok": ok, "detail": detail}


def summary_table(checks, measurements, backend_calls, server_paths):
    lines = ["### Live view · browser viewer and dashboard", "",
             "| Check | Result | Detail |", "| --- | --- | --- |"]
    for name, value in checks.items():
        detail = value.get("detail", "") if isinstance(value, dict) else ""
        if not isinstance(detail, str):
            detail = json.dumps(detail)
        lines.append(f"| {name} | {'pass' if value.get('ok') else 'FAIL'} | {detail.replace('|', '/')} |")
    lines += ["", "| Measurement | Value |", "| --- | --- |"]
    for name, value in measurements.items():
        lines.append(f"| {name} | {json.dumps(value)} |")
    lines.append(f"| relay frame connections at the high-water mark | {measurements.get('wall_frame_high_water')} |")
    lines.append("")
    lines.append(f"Backend calls observed: `{json.dumps(backend_calls)}`")
    lines.append(f"Server request paths recorded: `{json.dumps(server_paths)}`")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--node", default=os.environ.get("NODE_BIN") or "node")
    args = parser.parse_args()
    node = shutil.which(args.node)
    if node is None:
        raise SystemExit(f"Node.js was not found ({args.node}).")
    work = Path(tempfile.mkdtemp(prefix="live-browser-", dir=os.environ.get("RUNNER_TEMP") or None))
    tokens, servers, clients = [], [], []
    relay = relay_thread = None
    result = {"track": "browser-e2e", "platform": sys.platform, "checks": {}, "measurements": {}}
    log_lines = []
    try:
        chrome = find_chrome()
        alpha_token, beta_token = secrets.token_hex(32), secrets.token_hex(32)
        tokens.extend([alpha_token, beta_token])
        if os.environ.get("GITHUB_ACTIONS") == "true":
            for token in tokens:
                print(f"::add-mask::{token}", flush=True)
        alpha_device, beta_device = SyntheticDevice("alpha"), SyntheticDevice("beta")
        alpha, alpha_thread, alpha_file = start_session("alpha", alpha_device, alpha_token, work)
        beta, beta_thread, beta_file = start_session("beta", beta_device, beta_token, work)
        servers.extend([(alpha, alpha_thread), (beta, beta_thread)])
        clients.extend([
            Client({"transport": "local", "url": f"http://127.0.0.1:{alpha.server_port}"}, alpha_file),
            Client({"transport": "local", "url": f"http://127.0.0.1:{beta.server_port}"}, beta_file),
        ])
        group = SessionGroup({"alpha": clients[0], "beta": clients[1]})
        relay = dashboard.create_server(group, work / "history")
        relay.recorded_paths = []
        relay.RequestHandlerClass = RecordingDashboardHandler
        relay_thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        relay_thread.start()
        relay_token = relay.dashboard.token
        tokens.append(relay_token)

        output = Path(args.output).resolve()
        chrome_log = Path.cwd() / "browser-e2e-chrome.log"
        session_log = Path.cwd() / "browser-e2e-sessions.log"
        config = {
            "chrome": chrome,
            "userDataDir": str(work / "chrome-profile"),
            "session": {
                "url": f"http://127.0.0.1:{alpha.server_port}/",
                "token": alpha_token,
                "statusUrl": f"http://127.0.0.1:{alpha.server_port}/v2/live/status",
            },
            "dashboard": {
                "url": f"http://127.0.0.1:{relay.server_port}/#access={relay_token}",
                "token": relay_token,
                "alpha": "alpha",
                "beta": "beta",
                "alphaToken": alpha_token,
                "alphaStatusUrl": f"http://127.0.0.1:{alpha.server_port}/v2/live/status",
            },
            "output": str(output),
            "logs": {"chrome": str(chrome_log)},
            "sanitize": [alpha_token, beta_token, relay_token],
        }
        config_path = work / "config.json"
        config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass

        completed = subprocess.run(
            [node, "--experimental-websocket", str(ROOT / "verification/live_view_browser_e2e.mjs"), str(config_path)],
            capture_output=True, text=True, timeout=300)
        log_lines.append(f"node exit: {completed.returncode}")
        if completed.stdout.strip():
            log_lines.append("node stdout: " + completed.stdout.strip().splitlines()[-1])
        if completed.stderr.strip():
            log_lines.append("node stderr: " + sanitize(completed.stderr.strip(), tokens))
        if output.is_file():
            result = json.loads(output.read_text(encoding="utf-8"))
        else:
            result["checks"]["harness_completed"] = {
                "ok": False, "detail": f"Node exited {completed.returncode} without writing {output.name}."}
            result["measurements"] = {}
        checks = result.setdefault("checks", {})
        measurements = result.setdefault("measurements", {})

        accepted_inputs = len([1 for command, _ in alpha_device.calls if command in (
            "pointer.click", "text.insert", "keyboard.press")])
        checks["backend_input_delivery"] = backend_checks(alpha_device, accepted_inputs)
        alpha_paths = list(alpha.recorded_paths)
        relay_paths = list(relay.recorded_paths)
        checks["session_page_token_absent_from_server_paths"] = {
            "ok": not any(alpha_token in path for path in alpha_paths),
            "detail": f"{len(alpha_paths)} session requests inspected",
        }
        checks["dashboard_fragment_absent_from_server_paths"] = {
            "ok": not any(token in path for path in relay_paths for token in (relay_token, alpha_token, beta_token)),
            "detail": f"{len(relay_paths)} relay requests inspected",
        }
        frames = [path for path in alpha_paths if path.startswith("/v2/live/frame")]
        relay_frames = [path for path in relay_paths if "/live/" in path and path.startswith("/api/device/")]
        checks["server_received_live_traffic"] = {
            "ok": bool(frames) and bool(relay_frames),
            "detail": f"{len(frames)} session frame requests, {len(relay_frames)} relay frame requests",
        }
        result["passed"] = all(value.get("ok") for value in checks.values())
        result["backend_calls"] = alpha_device.calls
        result["server_paths"] = {
            "alpha_requests": len(alpha_paths), "relay_requests": len(relay_paths),
            "alpha_frame_requests": len(frames), "relay_frame_requests": len(relay_frames),
        }
        result["live_status"] = {"alpha": status_of(clients[0]), "beta": status_of(clients[1])}
        output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

        log_lines.append("alpha live status: " + json.dumps(status_of(clients[0])))
        log_lines.append("beta live status: " + json.dumps(status_of(clients[1])))
        log_lines.append("backend calls: " + json.dumps(alpha_device.calls))
        session_log.write_text(sanitize("\n".join(log_lines) + "\n", tokens), encoding="utf-8")
        print(json.dumps({"passed": result["passed"], "checks": checks}, indent=2))
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                summary.write(summary_table(checks, measurements, alpha_device.calls, result["server_paths"]))
        return 0 if result["passed"] else 1
    finally:
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        if relay is not None:
            try:
                relay.dashboard.executor.shutdown(wait=False)
            except Exception:
                pass
            try:
                relay.shutdown()
                relay.server_close()
            except Exception:
                pass
        if relay_thread is not None:
            relay_thread.join(timeout=5)
        for server, thread in servers:
            try:
                server.live.close()
            except Exception:
                pass
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
            thread.join(timeout=5)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
