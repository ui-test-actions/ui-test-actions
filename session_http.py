"""HTTP and WebSocket server classes for the live UI session API."""

import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import sys
from urllib.parse import parse_qsl, urlsplit

from automation import error_result
from contract import COMMANDS, CommandError, REQUEST_ID, validate


# How soon a client may retry after `session_busy`; clients keep retrying while the running action lasts (#50).
BUSY_RETRY_AFTER_MS = 500


def _sess():
    mod = sys.modules.get("session")
    if mod is None:
        import session as mod
    return mod


class Session(ThreadingHTTPServer):
    def __init__(self, digest, backend, target, driver=None, exchange=None, network=None, diagnostics=None,
                 *, transport=None, isolation_store=None, isolation_lease=None, live=None):
        sess = _sess()
        super().__init__(transport.bind if transport else ("127.0.0.1", 0), sess.Handler)
        self.context = transport.context if transport else None
        self.expected_host = None
        if transport and transport.restrict_host:
            self.expected_host = f"{self.server_address[0]}:{self.server_port}"
        self.probe_path = "/_ui_origin/" + sess.secrets.token_hex(16)
        self.digest = digest
        self.backend = backend
        self.target = target
        self.lock = sess.threading.Lock()
        self.deadline_lock = sess.threading.Lock()
        self.id = sess.os.urandom(12).hex()
        self.started_monotonic = sess.time.monotonic()
        self.deadline = 0
        self.max_deadline = None
        self.control_dir = None
        self.isolated_device_key = isolation_lease["device_key"] if isolation_lease else None
        self.last_heartbeat = sess.time.monotonic()
        self.size = (0, 0)
        self.startup = {}
        # Accessibility Access alerts closed during the session (#126), newest last.
        self.system_alerts = []
        self.accessibility_alert_guard = False
        if sess.platform.system() == "Darwin" and target in ("macos", "ios"):
            from macos_tcc import dismissal_enabled
            self.accessibility_alert_guard = dismissal_enabled()
        self.automation = sess.Automation(
            self, driver, exchange, network, diagnostics,
            isolation_store=isolation_store, isolation_lease=isolation_lease,
        )
        self.workers = sess.threading.BoundedSemaphore(48)
        # Last time a command started or finished, for capture paths that wait for a quiet link.
        self.command_activity = 0.0
        self.live = sess.LiveStream(self, **(live or {}))

    def guard_accessibility_alert(self, phase):
        """Close a runner agent's Accessibility Access alert over the app, without answering it (#126)."""
        if not getattr(self, "accessibility_alert_guard", False):
            return None
        try:
            from macos_tcc import dismiss_alerts, log_line
            event = dismiss_alerts()
        except Exception:
            return None
        if event:
            event.update(phase=phase, at_unix_ms=int(_sess().time.time() * 1000))
            if len(self.system_alerts) < 32:
                self.system_alerts.append(event)
            print(log_line(event), flush=True)
        return event

    def acquire_command_lock(self):
        """Take the session lock for a command. A live frame capture yields to it instead of causing `session_busy`."""
        # Command activity delays exclusive live captures that wait for a quiet link.
        self.command_activity = _sess().time.monotonic()
        if self.lock.acquire(blocking=False):
            return True
        return self.live.acquire_for_command(self.lock)

    def release_command_lock(self):
        self.command_activity = _sess().time.monotonic()
        self.lock.release()

    def seconds_remaining(self):
        return max(0, round(self.deadline - _sess().time.monotonic()))

    def extend_deadline(self, minutes):
        with self.deadline_lock:
            return self._extend_deadline(minutes)

    def _extend_deadline(self, minutes):
        sess = _sess()
        if type(minutes) is not int or not 1 <= minutes <= 60:
            raise CommandError("invalid_arguments", "minutes must be an integer between 1 and 60.",
                               details={"field": "minutes", "min": 1, "max": 60})
        now = sess.time.monotonic()
        if now >= self.deadline:
            raise CommandError("session_ended", "The session has ended.", 410, details={"seconds_remaining": 0})
        cap = self.max_deadline if self.max_deadline is not None else (self.started_monotonic + 180 * 60)
        proposed = min(self.deadline + minutes * 60, cap)
        added = max(0, round(proposed - self.deadline))
        if added <= 0:
            raise CommandError("extension_limit_reached", "The session has reached its maximum authorized duration.", 409,
                               details={"seconds_remaining": self.seconds_remaining()})
        if self.control_dir is not None:
            try:
                expires_unix = int(sess.time.time() + max(0, proposed - sess.time.monotonic()))
                tmp = self.control_dir / "deadline.tmp"
                tmp.write_text(json.dumps({"expires_unix": expires_unix}), encoding="utf-8")
                tmp.replace(self.control_dir / "deadline")
            except OSError as error:
                raise CommandError("extension_failed", "Could not publish the extended deadline.", 503) from error
        self.deadline = proposed
        self.automation.trace.transport("session_extended", {"added_seconds": added})
        return {
            "ok": True,
            "id": self.id,
            "added_seconds": added,
            "seconds_remaining": self.seconds_remaining(),
            "expires_unix": int(sess.time.time() + max(0, self.deadline - sess.time.monotonic())),
        }

    def close_gracefully(self):
        with self.deadline_lock:
            self.deadline = 0
        self.automation.trace.transport("session_closed")
        if self.control_dir is not None:
            try:
                (self.control_dir / "stop").touch()
            except OSError:
                pass
        return {"ok": True, "id": self.id, "closed": True}

    def process_request(self, request, address):
        if not self.workers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.workers.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.workers.release()

    def finish_request(self, request, address):
        if self.context is None:
            super().finish_request(request, address)
            return
        # Negotiate TLS only after reserving a bounded request worker.
        request.settimeout(5)
        try:
            with self.context.wrap_socket(request, server_side=True) as connection:
                super().finish_request(connection, address)
        except _sess().ssl.SSLError:
            pass

    def handle_error(self, request, address):
        # Request bodies, authorization headers and platform arguments are never logged here.
        if not isinstance(sys.exception(), (ConnectionError, TimeoutError)):
            print("An HTTP request ended unexpectedly", flush=True)

    def capture(self):
        from struct import unpack
        sess = _sess()
        self.guard_accessibility_alert("capture")
        if self.target == "macos" and sess.os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
            try:
                from desktop_driver import dismiss_macos_host_network_prompt
                dismiss_macos_host_network_prompt(driver=self.automation.driver, fast_check=True)
            except Exception:
                pass
        png = self.backend.capture()
        if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise RuntimeError("Backend returned an invalid PNG")
        size = unpack(">II", png[16:24])
        if 0 in size:
            raise RuntimeError("Backend returned an empty screenshot")
        self.size = size
        return png


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        sock = _sess().socket
        try:
            self.request.setsockopt(sock.IPPROTO_TCP, sock.TCP_NODELAY, 1)
            self.request.setsockopt(sock.SOL_SOCKET, sock.SO_KEEPALIVE, 1)
        except OSError:
            pass
        self.request.settimeout(25)
        super().setup()

    def log_message(self, *_args):
        pass

    def _wants_gzip(self):
        accept = self.headers.get("Accept-Encoding", "") if self.headers else ""
        return "gzip" in accept.lower()

    def reply(self, code, payload, content_type="application/json", *, close=False):
        if isinstance(payload, dict):
            payload = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        encoded_gzip = False
        if (
            200 <= code < 300
            and len(payload) >= 512
            and content_type.startswith(("application/json", "text/"))
            and self._wants_gzip()
        ):
            compressed = gzip.compress(payload, compresslevel=1)
            if len(compressed) < len(payload):
                payload = compressed
                encoded_gzip = True
        if close:
            self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if encoded_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(payload)))
        if close or self.close_connection:
            self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "keep-alive")
            self.send_header("Keep-Alive", "timeout=25, max=200")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src blob:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(payload)
        if (close or self.close_connection) and getattr(self, "command", None) == "POST":
            self.wfile.flush()
            conn = getattr(self, "connection", None)
            sess = _sess()
            if conn is not None and not isinstance(conn, sess.ssl.SSLSocket):
                try:
                    conn.shutdown(sess.socket.SHUT_WR)
                except (OSError, AttributeError):
                    pass
                try:
                    prev_timeout = conn.gettimeout()
                    drained = 0
                    end = sess.time.monotonic() + 0.02
                    try:
                        conn.settimeout(0.02)
                        while drained < 4096:
                            rem = end - sess.time.monotonic()
                            if rem <= 0:
                                break
                            if not sess.select.select([conn], [], [], rem)[0]:
                                break
                            chunk = conn.recv(min(1024, 4096 - drained))
                            if not chunk:
                                break
                            drained += len(chunk)
                    finally:
                        conn.settimeout(prev_timeout)
                except (OSError, ValueError, TypeError, AttributeError):
                    pass

    def origin_allowed(self):
        expected = self.server.expected_host
        if expected is None or self.headers.get_all("Host") == [expected]:
            return True
        self.reply(421, {"error": "Incorrect origin"}, close=True)
        return False

    def body_size(self):
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            raise CommandError("invalid_request", "Provide a single valid Content-Length header.")
        return int(lengths[0])

    def read_json(self, size):
        data = self.rfile.read(size)
        if len(data) != size:
            raise CommandError("invalid_json", "The JSON request body was incomplete.")
        try:
            return json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            raise CommandError("invalid_json", "Provide well-formed UTF-8 JSON.") from None

    def authorized(self):
        sess = _sess()
        auth_headers = self.headers.get_all("Authorization", [])
        if len(auth_headers) != 1:
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return False
        scheme, _, token = auth_headers[0].partition(" ")
        if scheme.lower() != "bearer" or not re.fullmatch(r"[0-9a-f]{64}", token):
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return False
        if not sess.hmac.compare_digest(sess.hashlib.sha256(token.encode()).hexdigest(), self.server.digest):
            self.reply(401, {"error": "Invalid session token"}, close=True)
            return False
        session_ids = self.headers.get_all("X-UI-Session-ID", [])
        if len(session_ids) > 1:
            self.reply(400, {"error": {"code": "invalid_request", "message": "Provide at most one X-UI-Session-ID header."}}, close=True)
            return False
        session_id = session_ids[0] if session_ids else None
        if session_id is not None and session_id != self.server.id:
            self.reply(409, {"error": {"code": "session_mismatch", "message": "The endpoint serves a different session."}}, close=True)
            return False
        if sess.time.monotonic() >= self.server.deadline:
            self.reply(410, {"ok": False, "error": {
                "code": "session_ended", "message": "Session ended", "details": {"seconds_remaining": 0},
            }}, close=True)
            return False
        return True

    def do_GET(self):
        sess = _sess()
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or (lengths and lengths != ["0"]):
            self.close_connection = True
        if not self.origin_allowed():
            return
        if self.path == self.server.probe_path:
            self.reply(200, self.server.id.encode("ascii"), "text/plain")
        elif self.path == "/":
            self.reply(200, (sess.ROOT / "client.html").read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/live.js":
            self.reply(200, (sess.ROOT / "dashboard_assets" / "live.js").read_bytes(), "text/javascript; charset=utf-8")
        elif urlsplit(self.path).path == "/v2/live/ws":
            self.live_ws()
        elif self.authorized():
            if self.path.startswith("/v2/live/"):
                self.live_get()
            elif self.path == "/v2/capabilities":
                self.reply(200, {
                    "api_version": 2, "id": self.server.id, "target": self.server.target,
                    "harness_revision": sess.HARNESS_REVISION,
                    "screen": {"width": self.server.size[0], "height": self.server.size[1]},
                    "commands": self.server.automation.capabilities(),
                    "live": {"enabled": self.server.live.enabled and not self.server.live.unsupported,
                             "supported": not self.server.live.unsupported,
                             **({"reason": self.server.live.unsupported} if self.server.live.unsupported else {}),
                             "max_viewers": self.server.live.max_viewers,
                             "input": "human_takeover", "frame_type": sess.FRAME_TYPE,
                             "ws": True, "tiles": True,
                             "codecs": ["jpeg", "webp"] if sess.webp_available() else ["jpeg"]},
                    "limits": {"max_batch_steps": 64, "replay_window": sess.CACHE_SIZE,
                               "ledger_window": sess.LEDGER_SIZE, "max_request_bytes": 131072,
                               "max_request_ids": sess.REQUEST_ID_LIMIT},
                })
            elif self.path.startswith("/v2/action/"):
                request_id = self.path[len("/v2/action/"):]
                try:
                    validate(request_id, REQUEST_ID, "request_id")
                except CommandError as error:
                    self.reply(error.status, {"ok": False, "error": error_result(error)})
                    return
                entry = self.server.automation.action_status(request_id)
                if entry is None:
                    self.reply(404, {"ok": False, "error": {
                        "code": "action_not_found",
                        "message": "No action with that request ID was received in this session.",
                        "details": {"request_id": request_id},
                    }})
                else:
                    entry.pop("_fingerprint", None)
                    self.reply(200, entry)
            elif self.path == "/v2/screenshot/latest":
                data = self.server.automation.latest_screenshot
                if data:
                    self.reply(200, data, "image/png")
                else:
                    self.reply(404, {"ok": False, "error": {
                        "code": "screenshot_missing", "message": "Capture a screenshot with screenshot.capture first.",
                    }})
            elif self.path == "/v2/recording":
                data = self.server.automation.recording.latest
                if data:
                    self.reply(200, data, "image/gif")
                else:
                    self.reply(404, {"ok": False, "error": {
                        "code": "recording_missing", "message": "Stop a recording before downloading it.",
                    }})
            elif self.path == "/v1/takeover/status":
                self.reply(200, self.server.automation.dispatch("takeover.status", {}))
            elif self.path == "/v1/health":
                rem = self.server.seconds_remaining()
                status_label = "ending" if rem <= 15 else ("expiring" if rem <= 120 else "healthy")
                self.reply(200, {
                    "ok": True,
                    "status": status_label,
                    "session_id": self.server.id,
                    "target": self.server.target,
                    "seconds_remaining": rem,
                    "expires_unix": int(sess.time.time() + rem),
                    "warning": rem <= 120,
                    "active_action_id": self.server.automation.active_action_id,
                    **{key: value for key, value in self.server.automation.busy_details().items()
                       if key != "active_action_id"},
                    "live_viewers": self.server.live.viewer_count(),
                    "driver_ready": True,
                })
            elif self.path == "/v1/session":
                rem = self.server.seconds_remaining()
                self.reply(200, {
                    "id": self.server.id,
                    "target": self.server.target,
                    "seconds_remaining": rem,
                    "expires_unix": int(sess.time.time() + rem),
                    "warning": rem <= 120,
                    "harness_revision": sess.HARNESS_REVISION,
                })
            elif self.path == "/v1/screenshot":
                if not self.server.acquire_command_lock():
                    # The legacy string stays for older clients; the fields say what holds the session (#50).
                    self.reply(429, {"error": "The session is busy", "retry_after_ms": sess.BUSY_RETRY_AFTER_MS,
                                     **self.server.automation.busy_details()})
                    return
                try:
                    if sess.time.monotonic() >= self.server.deadline:
                        self.reply(410, {"ok": False, "error": {"code": "session_ended", "message": "Session ended"}})
                        return
                    try:
                        screenshot = self.server.capture()
                    except (OSError, ValueError, RuntimeError, sess.subprocess.SubprocessError) as error:
                        print(f"Screenshot backend error: {type(error).__name__}", flush=True)
                        self.reply(502, {"error": "Screenshot failed"})
                        return
                finally:
                    self.server.release_command_lock()
                self.reply(200, screenshot, "image/png")
            else:
                self.reply(404, {"error": "Unknown endpoint"})

    def _drain_small_body(self, limit=4096):
        if self.headers.get_all("Transfer-Encoding"):
            return False
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            return True
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            return False
        size = int(lengths[0])
        if size > limit:
            return False
        if size > 0:
            data = self.rfile.read(size)
            if len(data) != size:
                return False
        return True

    def do_POST(self):
        sess = _sess()
        if not self.origin_allowed() or not self.authorized():
            return
        if self.path == "/v1/session/heartbeat":
            drained = self._drain_small_body()
            self.server.last_heartbeat = sess.time.monotonic()
            rem = self.server.seconds_remaining()
            self.reply(200, {
                "ok": True, "session_id": self.server.id,
                "seconds_remaining": rem, "expires_unix": int(sess.time.time() + rem), "warning": rem <= 120,
            }, close=not drained)
            return
        if self.path == "/v1/session/extend":
            body_read = False
            try:
                size = self.body_size()
                if not 1 <= size <= 1024:
                    raise CommandError("invalid_arguments", "Expected a small JSON object with minutes.")
                body = self.read_json(size)
                body_read = True
                if not isinstance(body, dict) or "minutes" not in body:
                    raise CommandError("invalid_arguments", "Provide minutes to extend the session.",
                                       details={"field": "minutes", "reason": "missing_required"})
                self.reply(200, self.server.extend_deadline(body["minutes"]))
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/takeover/start":
            body_read = False
            try:
                size = self.body_size()
                if size > 4096:
                    raise CommandError("request_too_large", "Takeover request body exceeds 4096 bytes.", 413)
                body = self.read_json(size) if size else {}
                body_read = True
                if not isinstance(body, dict):
                    raise CommandError("invalid_arguments", "Expected JSON object.")
                res = self.server.automation.dispatch("takeover.start", {
                    k: body[k] for k in ("reason", "ttl_ms", "drain_timeout_ms") if k in body
                })
                self.reply(200, res)
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/takeover/release":
            body_read = False
            try:
                size = self.body_size()
                if size > 4096:
                    raise CommandError("request_too_large", "Takeover request body exceeds 4096 bytes.", 413)
                body = self.read_json(size) if size else {}
                body_read = True
                if not isinstance(body, dict):
                    raise CommandError("invalid_arguments", "Expected JSON object.")
                res = self.server.automation.dispatch("takeover.release", {
                    k: body[k] for k in ("hold_id",) if k in body
                })
                self.reply(200, res)
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)
            return
        if self.path == "/v1/session/close":
            self._drain_small_body()
            self.reply(200, self.server.close_gracefully(), close=True)
            return
        if self.path in ("/v2/action", "/v2/batch"):
            self.execute_v2()
            return
        if self.path in ("/v2/live/leave", "/v2/live/input", "/v2/live/ws-ticket"):
            self.live_post()
            return
        if self.path != "/v1/input":
            self.reply(404, {"error": "Unknown endpoint"}, close=True)
            return
        body_read = False
        try:
            size = self.body_size()
            if not 1 <= size <= 4096:
                raise ValueError("Expected a JSON request of 1–4096 bytes")
            data = self.read_json(size)
            body_read = True
            if not isinstance(data, dict):
                raise ValueError("Expected a JSON object")
            if not self.server.acquire_command_lock():
                raise self.busy_error("Another command is running.")
            try:
                if sess.time.monotonic() >= self.server.deadline:
                    self.reply(410, {"error": "Session ended"})
                    return
                self.server.automation.snapshot = None
                self.server.automation.trace.legacy(self.guarded_input(data))
            finally:
                self.server.release_command_lock()
        except CommandError as error:
            self.reply(error.status, {"error": error_result(error)}, close=not body_read)
            return
        except (ValueError, KeyError, TypeError) as error:
            message = str(error) if type(error) is ValueError else "Malformed input"
            self.reply(400, {"error": message}, close=not body_read)
            return
        except (OSError, RuntimeError, sess.subprocess.SubprocessError) as error:
            print(f"Input backend error: {type(error).__name__}", flush=True)
            self.reply(502, {"error": "Input failed"}, close=not body_read)
            return
        self.reply(200, {"ok": True})

    def live_query(self, query, *, allow_ticket=False):
        try:
            pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=bool(query), max_num_fields=12)
        except ValueError:
            raise CommandError("invalid_arguments", "Use viewer, after, edge, fps, wait, delta, tiles and codec query parameters.") from None
        values = dict(pairs)
        allowed = {"viewer", "after", "edge", "fps", "wait", "delta", "tiles", "codec"}
        if allow_ticket:
            allowed.add("ticket")
        if (len(values) != len(pairs) or set(values) - allowed
                or "viewer" not in values or values.get("delta", "1") not in ("0", "1")
                or values.get("tiles", "0") not in ("0", "1")
                or values.get("codec", "jpeg") not in ("jpeg", "webp")):
            raise CommandError("invalid_arguments", "Use viewer, after, edge, fps, wait, delta, tiles and codec query parameters.")
        numbers = {}
        for name, default in (("after", 0), ("edge", 960), ("fps", 8), ("wait", 8000)):
            raw = values.get(name)
            if raw is None:
                numbers[name] = default
            elif re.fullmatch(r"[0-9]{1,16}", raw):
                numbers[name] = int(raw)
            else:
                raise CommandError("invalid_arguments", f"{name} must be a non-negative integer.")
        numbers["delta"] = values.get("delta", "1") == "1"
        numbers["tiles"] = values.get("tiles", "0") == "1"
        numbers["codec"] = values.get("codec", "jpeg")
        if allow_ticket:
            numbers["ticket"] = values.get("ticket", "")
        return values["viewer"], numbers

    def peer_connected(self):
        """Whether the viewer still waits. A waiting browser sends nothing, so a readable socket means it closed."""
        sess = _sess()
        connection = self.connection
        try:
            readable = sess.select.select([connection], [], [], 0)[0]
        except (OSError, ValueError):
            return False
        if not readable:
            return True
        if isinstance(connection, sess.ssl.SSLSocket):
            return False
        try:
            return bool(connection.recv(1, sess.socket.MSG_PEEK))
        except BlockingIOError:
            return True
        except OSError:
            return False

    def live_get(self):
        sess = _sess()
        live = self.server.live
        parsed = urlsplit(self.path)
        try:
            if parsed.path == "/v2/live/frame":
                viewer, numbers = self.live_query(parsed.query)
                with live.slot():
                    data = live.next_frame(viewer, after=numbers["after"], edge=numbers["edge"], fps=numbers["fps"],
                                           wait_ms=numbers["wait"], delta=numbers["delta"],
                                           tiles=numbers["tiles"], codec=numbers["codec"],
                                           connected=self.peer_connected)
                    if data is None:
                        self.close_connection = True
                        return
                    self.reply(200, data, sess.FRAME_TYPE)
                return
            if parsed.query:
                raise CommandError("invalid_arguments", "This live endpoint takes no query parameters.")
            if parsed.path == "/v2/live/status":
                self.reply(200, live.status_report())
                return
            if parsed.path == "/v2/live/overlay":
                live.require_available()
                try:
                    overlay = live.overlay()
                except RuntimeError:
                    # A command replaced the snapshot while it was read. The viewer asks again.
                    raise CommandError("overlay_busy", "The snapshot changed while it was read.", 409,
                                       retryable=True) from None
                self.reply(200, overlay)
                return
            raise CommandError("unknown_endpoint", "Unknown live endpoint.", 404)
        except CommandError as error:
            self.reply(error.status, {"ok": False, "error": error_result(error)})

    def live_ws(self):
        """Upgrade an authenticated viewer to an ACK-windowed RFC 6455 binary live stream."""
        sess = _sess()
        live = self.server.live
        parsed = urlsplit(self.path)
        auth_headers = self.headers.get_all("Authorization", [])
        if len(auth_headers) > 1:
            self.reply(401, {"error": "Bearer token required"}, close=True)
            return
        authed = False
        if len(auth_headers) == 1:
            scheme, _, token = auth_headers[0].partition(" ")
            if scheme.lower() == "bearer" and re.fullmatch(r"[0-9a-f]{64}", token):
                candidate = sess.hashlib.sha256(token.encode("utf-8")).hexdigest()
                authed = sess.hmac.compare_digest(candidate, self.server.digest)
        upgraded = False
        try:
            # Verify caller auth (Bearer or valid ticket existence without consuming) BEFORE
            # validating query parameters (400), session_id match (409), or session liveness (410) (#179).
            if not authed:
                raw_ticket = ""
                try:
                    raw_pairs = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=16)
                    ticket_vals = [v for k, v in raw_pairs if k == "ticket"]
                    if len(ticket_vals) == 1:
                        raw_ticket = ticket_vals[0]
                except ValueError:
                    raw_ticket = ""
                if not live.has_ws_ticket(raw_ticket):
                    self.reply(401, {"error": "Unauthorized"}, close=True)
                    return
            viewer, numbers = self.live_query(parsed.query, allow_ticket=True)
            ticket = numbers.get("ticket", "")
            if not authed and not live.has_ws_ticket(ticket):
                self.reply(401, {"error": "Unauthorized"}, close=True)
                return
            session_ids = self.headers.get_all("X-UI-Session-ID", [])
            if len(session_ids) > 1:
                self.reply(400, {"error": {"code": "invalid_request", "message": "Provide at most one X-UI-Session-ID header."}}, close=True)
                return
            if session_ids and session_ids[0] != self.server.id:
                self.reply(409, {"error": {"code": "session_mismatch", "message": "The endpoint serves a different session."}}, close=True)
                return
            if sess.time.monotonic() >= self.server.deadline:
                self.reply(410, {"ok": False, "error": {
                    "code": "session_ended", "message": "Session ended", "details": {"seconds_remaining": 0},
                }}, close=True)
                return
            if self.headers.get("Upgrade", "").lower() != "websocket":
                raise CommandError("invalid_arguments", "Expected WebSocket Upgrade header.", 426)
            ws_key = self.headers.get("Sec-WebSocket-Key", "").strip()
            if not ws_key or len(ws_key) > 64:
                raise CommandError("invalid_arguments", "Missing Sec-WebSocket-Key header.", 400)
            live.validate(viewer, 0, numbers["edge"], numbers["fps"], 0)
            with live.slot():
                if not authed and not live.consume_ws_ticket(ticket):
                    self.reply(401, {"error": "Unauthorized"}, close=True)
                    return
                accept = sess.ws_accept_key(ws_key)
                response = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n"
                    "\r\n"
                ).encode("ascii")
                self.connection.sendall(response)
                upgraded = True
                self.close_connection = True
                live.serve_websocket(
                    self.connection,
                    viewer,
                    edge=numbers["edge"],
                    fps=numbers["fps"],
                    delta=numbers["delta"],
                    tiles=numbers["tiles"],
                    codec=numbers["codec"],
                )
        except CommandError as error:
            if not upgraded:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=True)

    def live_post(self):
        if self.path == "/v2/live/ws-ticket":
            drained = self._drain_small_body()
            try:
                self.reply(200, self.server.live.issue_ws_ticket(), close=not drained)
            except CommandError as error:
                self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not drained)
            return
        body_read = False
        try:
            size = self.body_size()
            if self.headers.get_content_type() != "application/json":
                raise CommandError("invalid_media_type", "Expected application/json.", 415)
            if not 1 <= size <= 16384:
                raise CommandError("request_too_large", "The request must contain 1–16384 bytes.", 413)
            body = self.read_json(size)
            body_read = True
            if not isinstance(body, dict):
                raise CommandError("invalid_arguments", "Expected a JSON object.")
            if self.path == "/v2/live/leave":
                self.reply(200, self.server.live.leave(body.get("viewer")))
            else:
                self.reply(200, self.live_input(body))
        except CommandError as error:
            self.reply(error.status, {"ok": False, "error": error_result(error)}, close=not body_read)

    def live_input(self, body):
        """Forward a viewer's pointer or keyboard input. Accepted only from the holder of an active Human Takeover."""
        sess = _sess()
        server = self.server
        automation = server.automation
        server.live.require_available()
        hold = automation.local_takeover
        hold_id = body.get("hold_id")
        if not (hold.get("active") and isinstance(hold_id, str) and isinstance(hold.get("hold_id"), str)
                and sess.hmac.compare_digest(hold_id.encode(), hold["hold_id"].encode())):
            raise CommandError("takeover_required", "Start Human Takeover and send its hold_id before live input.", 423)
        current = automation.dispatch("takeover.status", {}).get("human_takeover") or {}
        if not current.get("active") or current.get("hold_id") != hold["hold_id"]:
            raise CommandError("takeover_expired", "The Human Takeover hold has ended. Start it again.", 423)
        command, params, legacy = self.live_command(body)
        if not server.acquire_command_lock():
            raise self.busy_error("Another command is running.")
        started = sess.time.monotonic()
        try:
            automation.check_live()
            if command:
                result = automation.dispatch(command, params)
                automation.trace.command(command, params, result,
                                         duration_ms=round((sess.time.monotonic() - started) * 1000))
            else:
                result = self.apply_input(legacy)
                automation.trace.legacy(result)
        except ValueError as error:
            raise CommandError("invalid_arguments", str(error)) from None
        except (OSError, RuntimeError, sess.subprocess.SubprocessError, KeyError, TypeError) as error:
            print(f"Live input backend error: {type(error).__name__}", flush=True)
            raise CommandError("input_failed", "The input could not be applied.", 502) from None
        finally:
            server.release_command_lock()
        return {"ok": True, "action": body.get("action"), "command": command or "legacy",
                "result": result if isinstance(result, dict) else {}}

    def live_command(self, body):
        """Map a viewer gesture to the session's semantic command, or to the legacy input path."""
        action = body.get("action")
        fields = {"click": ("x", "y"), "drag": ("x", "y", "end_x", "end_y", "duration_ms"),
                  "text": ("text",), "key": ("keys",)}
        if action not in fields or set(body) - {"hold_id", "action", *fields[action]}:
            raise CommandError("invalid_arguments", "Send click, drag, text or key input with its fields only.")
        params = {name: body[name] for name in fields[action] if name in body}
        driver = self.server.automation.driver
        provided = set(driver.capabilities()) if driver is not None else set()
        if action == "click":
            candidates, legacy = ("pointer.click",), {"action": "click", **params}
        elif action == "drag":
            candidates = ("pointer.drag", "pointer.swipe")
            legacy = {"action": "swipe", **params}
        elif action == "text":
            candidates, legacy = ("text.insert",), {"action": "type", **params}
        else:
            candidates, legacy = ("keyboard.press",), None
        for command in candidates:
            if command in provided:
                validate(params, COMMANDS[command], "params")
                return command, params, None
        if legacy is None or self.server.backend is None:
            raise CommandError("unsupported_input", "This session cannot forward that input.", 422)
        return None, None, legacy

    def busy_error(self, message):
        """A 429 that names the running action, so a client can wait for it instead of giving up (#50)."""
        return CommandError("session_busy", message, 429, details=self.server.automation.busy_details() or None,
                            retryable=True, retry_after_ms=_sess().BUSY_RETRY_AFTER_MS)

    def execute_v2(self):
        body_read = False
        try:
            size = self.body_size()
            if self.headers.get_content_type() != "application/json":
                raise CommandError("invalid_media_type", "Expected application/json.", 415)
            max_bytes = 131072 if self.path == "/v2/batch" else 65536
            if not 1 <= size <= max_bytes:
                raise CommandError("request_too_large", f"The request must contain 1–{max_bytes} bytes.", 413)
            request = self.read_json(size)
            body_read = True
            if not self.server.acquire_command_lock():
                raise self.busy_error("Another command is running. Retry the same request ID.")
            try:
                self.server.automation.check_live()
                status, payload = self.server.automation.execute(request, batch=self.path == "/v2/batch")
                cached = getattr(self.server.automation, "_last_encoded_reply", None)
                if cached is not None and cached[0] is payload:
                    payload = cached[1]
            finally:
                self.server.release_command_lock()
        except CommandError as error:
            status, payload = error.status, {"ok": False, "error": error_result(error)}
        self.reply(status, payload, close=not body_read)

    def guarded_input(self, data):
        automation = self.server.automation
        lease = automation.isolation_lease
        expected_key = self.server.isolated_device_key
        if expected_key and (not lease or lease["device_key"] != expected_key):
            raise CommandError("fence_token_stale", "The session no longer owns this device.", 409)
        if lease:
            from device_isolation import IsolationError
            try:
                with automation.isolation_store.guard_mutation(
                    lease["device_key"], lease_id=lease["lease_id"], fence_token=lease["fence_token"],
                ):
                    return self.apply_input(data)
            except IsolationError as error:
                raise CommandError(error.code, str(error), error.status, details=error.details) from error
        if automation.local_takeover.get("active"):
            raise CommandError("human_takeover_active", "Human Takeover is active.", 423)
        return self.apply_input(data)

    def apply_input(self, data):
        kind = data.get("action")
        if kind == "type":
            entry = data.get("text")
            if not isinstance(entry, str) or not re.fullmatch(r"[ -~]{1,256}", entry):
                raise ValueError("Text must be 1–256 printable ASCII characters")
            self.server.backend.type_text(entry)
            return {"action": "type", "text": entry}
        if kind not in ("click", "swipe"):
            raise ValueError("Expected click, swipe, or type")
        coordinates = [("x", "y")] if kind == "click" else [("x", "y"), ("end_x", "end_y")]
        width, height = self.server.size
        points = []
        for x_key, y_key in coordinates:
            x, y = data.get(x_key), data.get(y_key)
            if type(x) is not int or type(y) is not int or not (0 <= x < width and 0 <= y < height):
                raise ValueError("Use integer coordinates within the latest screenshot")
            points.append((x, y))
        milliseconds = data.get("duration_ms", 400)
        if type(milliseconds) is not int or not 100 <= milliseconds <= 3000:
            raise ValueError("duration_ms must be between 100 and 3000")
        self.server.backend.pointer(kind, points, milliseconds / 1000)
        return {"action": kind, "duration_ms": milliseconds,
                **{key: data[key] for pair in coordinates for key in pair}}
