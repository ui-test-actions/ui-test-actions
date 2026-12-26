"""Start an optional loopback browser inspector for the configured UI sessions."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
from tempfile import mkdtemp
from threading import Lock
import time
from urllib.parse import urlsplit

from agent import ClientError
from contract import OPERATION_REQUEST, choice, obj, string, validate
from live import FRAME_TYPE, LiveStream
from ui_sdk import SessionGroup
from workflow import read_mapping


ASSETS = {"/": ("index.html", "text/html; charset=utf-8"), "/dashboard.css": ("dashboard.css", "text/css"),
          "/dashboard.js": ("dashboard.js", "text/javascript"), "/live.js": ("live.js", "text/javascript")}
MAX_INPUT = 256 * 1024
RUN_REQUEST = obj(("mode", "definition"), mode=choice("workflow", "coordinate"), device=string(64),
                  definition={"type": "object"}, inputs={"type": "object"})
HISTORY_ID = re.compile(r"[a-f0-9]{32}")
ARTIFACTS = {"before.png", "after.png", "failure.png"}


# Local wording for runner errors a person can act on. Runner-supplied text is never shown.
RUNNER_MESSAGES = {
    "takeover_required": "Press Take over before sending input to this device.",
    "takeover_expired": "Human Takeover ended on this device. Press Take over again.",
    "human_takeover_active": "Another Human Takeover is active on this device. Wait for it to be released.",
    "session_busy": "The device is running another command. Try again.",
    "session_ended": "This session has ended.",
    "live_disabled": "Live view is turned off for this session (live-view: false).",
    "live_viewers_full": "The live viewer limit for this device is reached. Close another viewer and try again.",
    "unsupported_command": "This device does not support that action.",
    "unauthorized": "The runner rejected the session token.",
}


class Dashboard:
    def __init__(self, sessions, history):
        self.sessions = sessions
        self.history = history.resolve()
        self.history.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.token = secrets.token_hex(32)
        self.writer = Lock()
        self.active = None
        self.executor = ThreadPoolExecutor(max_workers=1)

    @staticmethod
    def save(path, value):
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)

    def start(self, request):
        validate(request, RUN_REQUEST, "workflow")
        mode = request["mode"]
        if mode == "workflow" and "device" not in request:
            raise ValueError("Select a device for the workflow.")
        device = self.sessions.device(request["device"]) if mode == "workflow" else None
        if not self.writer.acquire(blocking=False):
            return None
        run_id = secrets.token_hex(16)
        folder = self.history / run_id
        summary = {"id": run_id, "mode": mode, "device": request.get("device"), "status": "running",
                   "started_at": datetime.now(UTC).isoformat(timespec="seconds")}
        try:
            folder.mkdir(mode=0o700)
            self.active = run_id
            self.save(folder / "summary.json", summary)
            self.executor.submit(self.run, folder, request, summary.copy(), device)
        except (OSError, RuntimeError):
            self.active = None
            self.writer.release()
            raise
        return summary

    def run(self, folder, request, summary, device):
        try:
            runner = device.run if device else self.sessions.coordinate
            report = runner(request["definition"], folder / "result", inputs=request.get("inputs"))
            summary["status"] = report["status"]
        except (ClientError, ValueError, TypeError, KeyError, OSError, RecursionError):
            summary.update(status="failed", message="The workflow could not run with the supplied definition or session.")
        finally:
            summary["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                self.save(folder / "summary.json", summary)
            finally:
                self.active = None
                self.writer.release()

    def folder(self, name):
        if not HISTORY_ID.fullmatch(name):
            raise LookupError
        folder = self.history / name
        if not folder.is_dir() or folder.is_symlink():
            raise LookupError
        return folder

    def recent(self):
        folders = (path for path in self.history.iterdir() if HISTORY_ID.fullmatch(path.name)
                   and path.is_dir() and not path.is_symlink())
        recent = sorted(folders, key=lambda path: path.stat().st_mtime_ns, reverse=True)[:30]
        summaries = []
        for path in recent:
            if (summary_path := path / "summary.json").is_file() and not summary_path.is_symlink():
                value = read_mapping(summary_path)
                if value.get("status") == "running" and self.active != value.get("id"):
                    value["status"] = "interrupted"
                summaries.append(value)
        return summaries


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        self.request.settimeout(20)
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        super().setup()

    def log_message(self, *_args):
        pass

    def reply(self, status, value, kind="application/json", *, close=False):
        payload = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode() if kind == "application/json" else value
        if close:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        if close or self.close_connection:
            self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "keep-alive")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(payload)
        if (close or self.close_connection) and getattr(self, "command", None) == "POST":
            self.wfile.flush()
            conn = getattr(self, "connection", None)
            if conn is not None:
                try:
                    conn.shutdown(socket.SHUT_WR)
                except (OSError, AttributeError):
                    pass
                try:
                    prev_timeout = conn.gettimeout()
                    drained = 0
                    end = time.monotonic() + 0.02
                    try:
                        conn.settimeout(0.02)
                        while drained < 4096:
                            rem = end - time.monotonic()
                            if rem <= 0:
                                break
                            if not select.select([conn], [], [], rem)[0]:
                                break
                            chunk = conn.recv(min(1024, 4096 - drained))
                            if not chunk:
                                break
                            drained += len(chunk)
                    finally:
                        conn.settimeout(prev_timeout)
                except (OSError, ValueError, TypeError, AttributeError):
                    pass

    def error(self, status, code, message, *, close=False):
        self.reply(status, {"error": {"code": code, "message": message}}, close=close)

    def route(self, mutate=False):
        if not mutate:
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding") or (lengths and lengths != ["0"]):
                self.close_connection = True
        state = self.server.dashboard
        host = f"127.0.0.1:{self.server.server_port}"
        origins = self.headers.get_all("Origin", [])
        if self.headers.get_all("Host") != [host] or (origins and origins != [f"http://{host}"]):
            return self.error(403, "origin_rejected", "Use the dashboard's exact loopback address.", close=True)
        parsed = urlsplit(self.path)
        path = parsed.path
        if parsed.netloc or parsed.query:
            return self.error(400, "invalid_route", "Use a dashboard path without query parameters.", close=True)
        if not mutate and path in ASSETS:
            filename, kind = ASSETS[path]
            return self.reply(200, (Path(__file__).with_name("dashboard_assets") / filename).read_bytes(), kind)
        bearer = self.headers.get("Authorization", "")
        if (len(self.headers.get_all("Authorization", [])) != 1 or len(bearer) != 71
                or not bearer.isascii() or not compare_digest(bearer, "Bearer " + state.token)):
            return self.error(401, "unauthorized", "Open the private dashboard link from its local process.", close=True)
        if mutate and not origins:
            return self.error(403, "origin_required", "Send browser mutations from the dashboard origin.", close=True)
        segments = path.split("/")[1:]
        self._body_read = not mutate
        try:
            if mutate:
                self.write_api(state, segments)
            else:
                self.read_api(state, segments)
        except ClientError as error:
            data = (error.payload or {}).get("error", {})
            code = data.get("code", "") if isinstance(data, dict) else ""
            if not isinstance(code, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                code = "runner_unavailable"
            self.error(error.status or 502, code,
                       RUNNER_MESSAGES.get(code, "The active runner rejected or could not complete the request."),
                       close=not self._body_read)
        except LookupError:
            self.error(404, "not_found", "This device, report, or dashboard action was unavailable.",
                       close=not self._body_read)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The browser stopped waiting, for example when a live view is paused. Nothing is left to answer.
            self.close_connection = True
        except (ValueError, TypeError, OSError, RecursionError):
            self.error(400, "invalid_request", "The dashboard could not use the supplied input.",
                       close=not self._body_read)

    def read_api(self, state, segments):
        if segments == ["api", "devices"]:
            return self.reply(200, {"sessions": state.sessions.sessions()})
        if segments == ["api", "history"]:
            return self.reply(200, {"runs": state.recent()})
        if len(segments) >= 3 and segments[:2] == ["api", "history"]:
            folder = state.folder(segments[2])
            if len(segments) == 3:
                summary_path = folder / "summary.json"
                if summary_path.is_symlink():
                    raise LookupError
                summary = read_mapping(summary_path)
                if summary.get("status") == "running" and state.active != summary.get("id"):
                    summary["status"] = "interrupted"
                report = folder / "result" / "report.json"
                present = sorted(name for name in ARTIFACTS if (folder / "result" / name).is_file())
                return self.reply(200, {"summary": summary, "artifacts": present,
                                        "report": read_mapping(report) if report.is_file() and report.resolve().is_relative_to(folder) else None})
            if len(segments) == 4 and segments[3] in ARTIFACTS:
                image = folder / "result" / segments[3]
                if image.is_file() and image.resolve().is_relative_to(folder):
                    return self.reply(200, image.read_bytes(), "image/png")
        if len(segments) == 9 and segments[:2] == ["api", "device"] and segments[3] == "live":
            # /api/device/<name>/live/<after>/<edge>/<fps>/<wait>/<viewer>: relay one live frame.
            if not all(re.fullmatch(r"[0-9]{1,16}", value) for value in segments[4:8]):
                raise ValueError("Live frame parameters must be integers.")
            after, edge, fps, wait = map(int, segments[4:8])
            LiveStream.validate(segments[8], after, edge, fps, wait)
            device = state.sessions.device(segments[2])
            return self.reply(200, device.client.live_frame(segments[8], after, edge=edge, fps=fps, wait_ms=wait),
                              FRAME_TYPE)
        if len(segments) == 4 and segments[:2] == ["api", "device"]:
            device = state.sessions.device(segments[2])
            operation = segments[3]
            if operation == "overlay":
                return self.reply(200, device.live_overlay())
            if operation == "screenshot":
                return self.reply(200, device.screenshot(), "image/png")
            if operation == "recording":
                return self.reply(200, device.recording(), "image/gif")
            if operation == "tree":
                return self.reply(200, device.inspect(350))
            if operation == "capabilities":
                value = device.capabilities()
                value.pop("id", None)
                return self.reply(200, value)
            if operation == "diagnostics":
                provided = device.capabilities()["commands"]
                value = {}
                if "performance.observations" in provided:
                    value["timing"] = device.action("performance.observations")["result"]
                if "diagnostics.sources" in provided:
                    names = device.action("diagnostics.sources")["result"]["sources"]
                    value["events"] = [device.action("diagnostics.events", {"source": name})["result"] for name in names]
                return self.reply(200, value)
        raise LookupError

    def write_api(self, state, segments):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_all("Transfer-Encoding") or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,20}", lengths[0])):
            raise ValueError("Invalid request framing.")
        size = int(lengths[0])
        if self.headers.get_content_type() != "application/json" or not 1 <= size <= MAX_INPUT:
            raise ValueError("Invalid request body.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError("Incomplete request body.")
        self._body_read = True
        body = json.loads(data.decode("utf-8"))
        if segments == ["api", "run"]:
            started = state.start(body)
            if started:
                return self.reply(202, started)
        elif len(segments) == 5 and segments[:2] == ["api", "device"] and segments[3] == "live":
            device = state.sessions.device(segments[2])
            if segments[4] == "leave":
                return self.reply(200, device.client.live_leave(body.get("viewer")))
            if segments[4] == "input":
                # Input is accepted by the session only from the holder of an active Human Takeover.
                return self.reply(200, device.client.live_input(body))
            raise LookupError
        elif len(segments) == 4 and segments[:2] == ["api", "device"] and segments[3] == "takeover":
            device = state.sessions.device(segments[2])
            if body.get("action") == "start":
                return self.reply(200, device.client.takeover_start("Dashboard live takeover", ttl_ms=600000))
            if body.get("action") == "release" and isinstance(body.get("hold_id"), str):
                return self.reply(200, device.client.takeover_release(body["hold_id"]))
            raise ValueError("Use start, or release with the hold_id.")
        elif len(segments) == 4 and segments[:2] == ["api", "device"] and segments[3] == "action":
            validate(body, OPERATION_REQUEST, "action")
            if state.writer.acquire(blocking=False):
                try:
                    device = state.sessions.device(segments[2])
                    return self.reply(200, device.action(body["command"], body.get("params"), request_id=body.get("request_id")))
                finally:
                    state.writer.release()
        else:
            raise LookupError
        return self.error(409, "dashboard_busy", "Wait for the current dashboard operation to finish.")

    def do_GET(self):
        self.route()

    def do_POST(self):
        self.route(mutate=True)


def create_server(group, history, port=0):
    dashboard = Dashboard(group, history)
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.dashboard = dashboard
    return server


def serve(group, history=None, port=0, *, open_browser=False):
    """Serve the dashboard for a SessionGroup until interrupted. Session tokens stay in this process."""
    with create_server(group, history or Path(mkdtemp(prefix="ui-dashboard-")), port) as server:
        url = f"http://127.0.0.1:{server.server_port}/#access={server.dashboard.token}"
        if os.environ.get("GITHUB_ACTIONS") == "true":
            # Keep the dashboard access token out of CI logs.
            print(f"::add-mask::{server.dashboard.token}", flush=True)
        print(url, flush=True)
        if open_browser:
            import webbrowser
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.dashboard.executor.shutdown(wait=False, cancel_futures=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", required=True, type=Path)
    parser.add_argument("--history", type=Path)
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    with SessionGroup.open(args.sessions) as group:
        serve(group, args.history, args.port)


if __name__ == "__main__":
    main()
