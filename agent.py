#!/usr/bin/env python3
"""Small standard-library client for an existing agent's host."""

import gzip
from http.client import HTTPConnection, HTTPException, HTTPResponse, HTTPSConnection, IncompleteRead, RemoteDisconnected
import io
from ipaddress import IPv4Address
import json
import math
import os
from pathlib import Path
import re
import select
import socket
import ssl
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
import uuid


HTTP_USER_AGENT = "ui-test-actions/2"
MAX_DOWNLOAD = 24 * 1024 * 1024
# How long a request keeps retrying `session_busy` while another action holds the session (#50).
BUSY_WAIT_S = 150.0
# Commands that observe without changing the UI. When their response is lost, the client reads the outcome from
# the session's action ledger instead of reporting it unknown; it never sends them again (#50).
# App lifecycle commands do launch work around their own wait: terminating stray hosts, dismissing alerts and
# starting the process, then waiting up to timeout_ms (15 s by default) for the app to be ready. None of that is
# bounded by the client's default timeout, so these get LIFECYCLE_OVERHEAD_S on top of their wait (#54).
LIFECYCLE_COMMANDS = frozenset({"app.launch", "app.restart", "app.reset", "app.install", "app.foreground", "app.resume"})
LIFECYCLE_DEFAULT_WAIT_S = 15
LIFECYCLE_OVERHEAD_S = 60
DECLARED_WAIT_MARGIN_S = 10
# Commands whose own work can outlast the default response wait. Seconds to wait for their response.
# #59: an iOS text.clear reads the field back, deletes and probes it, about 40 s on a loaded simulator.
# #65: an iOS text.insert waits for the keyboard, reads the field before and after typing (each read up to 5 s, a
# one-shot retry up to 10 s) and re-checks a mismatch fresh; Kira's live run 46904814540 lost a correct insert's answer
# after 38 s. An Android insert waits up to 2 s for input to start and reads the field back for up to 3 s.
SLOW_COMMAND_WAIT_S = {"text.clear": 120, "text.insert": 120, "text.replace": 120}

RECOVERABLE_READS = frozenset({
    "tree.snapshot", "tree.diff", "ui.settle", "ui.windows", "ui.active_window", "ui.active_application",
    "windows.list", "element.find", "element.assert", "element.wait", "alert.present", "screenshot.capture",
    "keyboard.visible", "app.status", "app.metrics", "app.wait_ready", "device.info",
})

# Strictly read-only observation commands safe for bounded retry/backoff on transient 503/504 (#87).
# Mutating commands (element.click, pointer.*, text.*, keyboard.press, app.launch/install/terminate)
# are NEVER in this set and are NEVER replayed automatically.
TRANSIENT_RETRYABLE_READS = frozenset({
    "tree.snapshot", "tree.diff", "element.find", "element.assert", "device.info",
    "app.status", "app.metrics", "ui.windows", "ui.active_window", "ui.active_application",
    "windows.list", "alert.present", "keyboard.visible", "screenshot.capture",
})
TRANSIENT_READ_ERROR_CODES = frozenset({
    "backend_failed", "backend_timeout", "device_unavailable", "driver_not_ready", "transport_timeout",
})


class _KeepAlivePool:
    """Thread-safe single-origin persistent HTTP/1.1 connection pool with TCP_NODELAY and stale-socket check."""

    # Server closes idle keep-alive sockets at 25s (session.py Keep-Alive: timeout=25); evict earlier
    # so POST /v2/action after an agent pause never races a server FIN into action_outcome_unknown.
    IDLE_TTL_S = 20.0

    def __init__(self, scheme, host, port, ssl_context=None):
        self.scheme = scheme
        self.host = host
        self.port = port
        self.ssl_context = ssl_context
        self._lock = threading.Lock()
        self._idle = []

    @staticmethod
    def _is_stale(conn):
        sock = getattr(conn, "sock", None)
        if sock is None:
            return True
        try:
            r, _, _ = select.select([sock], [], [], 0)
            if not r:
                return False
            # Readable while idle means either EOF (peer closed) or unexpected bytes; discard cleanly.
            return True
        except (OSError, ValueError):
            return True

    def acquire(self, timeout):
        now = time.monotonic()
        with self._lock:
            while self._idle:
                item = self._idle.pop()
                if isinstance(item, tuple):
                    conn, released_at = item
                else:
                    conn, released_at = item, now
                if (now - released_at) >= self.IDLE_TTL_S or self._is_stale(conn):
                    self._close_quietly(conn)
                    continue
                conn.timeout = timeout
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        self._close_quietly(conn)
                        continue
                return conn, True
        return self._new_connection(timeout), False

    def _new_connection(self, timeout):
        if self.scheme == "https":
            conn = HTTPSConnection(self.host, self.port, timeout=timeout, context=self.ssl_context)
        else:
            conn = HTTPConnection(self.host, self.port, timeout=timeout)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                pass
        return conn

    def release(self, conn):
        if conn is None or getattr(conn, "sock", None) is None:
            return
        with self._lock:
            if len(self._idle) < 4:
                self._idle.append((conn, time.monotonic()))
                return
        self._close_quietly(conn)

    def close(self):
        with self._lock:
            items = list(self._idle)
            self._idle.clear()
        for item in items:
            conn = item[0] if isinstance(item, tuple) else item
            self._close_quietly(conn)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    @staticmethod
    def _close_quietly(conn):
        try:
            conn.close()
        except OSError:
            pass


class _PooledResponse:
    """Context-manager wrapper around HTTPResponse that returns clean keep-alive connections to the pool."""

    def __init__(self, pool, conn, resp, url=""):
        self._pool = pool
        self._conn = conn
        self._resp = resp
        self.headers = resp.headers
        self.status = resp.status
        self.code = resp.status
        self.reason = resp.reason
        self.msg = resp.reason
        self.url = url
        self._reusable = False

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def getcode(self):
        return self.code

    @property
    def length(self):
        return self._resp.length

    def read(self, amt=None):
        data = self._resp.read(amt)
        conn_hdr = (self._resp.getheader("Connection") or "").lower()
        if not self._resp.will_close and "close" not in conn_hdr and self._resp.isclosed():
            self._reusable = True
        return data

    def close(self):
        if self._conn is None:
            return
        conn = self._conn
        self._conn = None
        if self._reusable:
            self._pool.release(conn)
        else:
            self._pool._close_quietly(conn)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class _DirectOpener:
    """Direct persistent http.client opener eliminating urllib.request.OpenerDirector overhead."""

    def __init__(self, pool):
        self._pool = pool
        self._uita_pool = pool

    def request_direct(self, path, *, body=None, headers=None, timeout=38, url=""):
        method = "POST" if body is not None else "GET"
        req_headers = {}
        if headers:
            for k, v in headers.items():
                low = k.lower()
                if low in ("content-length", "host", "connection"):
                    continue
                req_headers[k] = v
        req_headers["Connection"] = "keep-alive"
        if body is not None:
            req_headers["Content-Length"] = str(len(body))

        try:
            conn, reused = self._pool.acquire(timeout)
            sent_body = False
            try:
                try:
                    conn.request(method, path, body=body, headers=req_headers)
                    sent_body = True
                    resp = conn.getresponse()
                except TimeoutError:
                    raise
                except (BrokenPipeError, ConnectionResetError, RemoteDisconnected, OSError):
                    if reused and (body is None or not sent_body):
                        self._pool._close_quietly(conn)
                        conn = None
                        conn = self._pool._new_connection(timeout)
                        conn.request(method, path, body=body, headers=req_headers)
                        resp = conn.getresponse()
                    else:
                        raise
            except Exception:
                if conn is not None:
                    self._pool._close_quietly(conn)
                raise
        except (TimeoutError, HTTPException, ConnectionError):
            raise
        except OSError as err:
            raise URLError(err) from None

        if resp.status >= 300:
            raw = resp.read(512 * 1024)
            conn_hdr = (resp.getheader("Connection") or "").lower()
            if not resp.will_close and "close" not in conn_hdr and resp.isclosed():
                self._pool.release(conn)
            else:
                self._pool._close_quietly(conn)
            raise HTTPError(url or path, resp.status, resp.reason, resp.headers, io.BytesIO(raw))

        return _PooledResponse(self._pool, conn, resp, url=url or path)

    def open(self, req, timeout=None):
        parsed = urlsplit(req.full_url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        headers = dict(req.header_items())
        eff_timeout = timeout if timeout is not None else (getattr(req, "timeout", None) or 38)
        return self.request_direct(
            path,
            body=req.data,
            headers=headers,
            timeout=eff_timeout,
            url=req.full_url,
        )


def _build_proxy_opener():
    from urllib.request import build_opener

    return build_opener(_get_no_redirect()())


def _get_no_redirect():
    cls = globals().get("NoRedirect")
    if cls is None:
        from urllib.request import HTTPRedirectHandler

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, message, headers, newurl):
                return None

        globals()["NoRedirect"] = NoRedirect
        cls = NoRedirect
    return cls


def __getattr__(name):
    if name == "NoRedirect":
        return _get_no_redirect()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _decompress_bounded(data, limit):
    """Decompress gzip response while enforcing MAX_DOWNLOAD against gzip bombs."""
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as gz:
        # A buffered read may allocate its entire requested size up front.
        block_size = 64 * 1024
        first = gz.read(min(block_size, limit + 1))
        if len(first) > limit:
            raise ClientError("The response exceeds the client download limit.")
        if len(first) < block_size:
            return first
        out = io.BytesIO()
        out.write(first)
        while True:
            block = gz.read(min(block_size, limit - out.tell() + 1))
            if not block:
                return out.getvalue()
            if out.tell() + len(block) > limit:
                raise ClientError("The response exceeds the client download limit.")
            out.write(block)


class ClientError(Exception):
    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload
        err = payload.get("error", {}) if isinstance(payload, dict) else {}
        if isinstance(err, dict):
            self.code = err.get("code")
            self.message = err.get("message")
            self.details = err.get("details")
            self.retryable = err.get("retryable")
            self.retry_after_ms = err.get("retry_after_ms")
        else:
            self.code = None
            self.message = None
            self.details = None
            self.retryable = None
            self.retry_after_ms = None


_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_.\[\]-]{1,80}")


def _error_summary(status, code, payload):
    """`HTTP 400 (invalid_arguments: params.id incomplete_reference)`. Only the schema field and reason are shown:
    they are identifiers, and the message stays on `ClientError.message` (macOS report D7)."""
    err = payload.get("error") if isinstance(payload, dict) else None
    details = err.get("details") if isinstance(err, dict) else None
    hints = []
    if isinstance(details, dict):
        for key in ("field", "reason"):
            value = details.get(key)
            if isinstance(value, str) and _IDENTIFIER_RE.fullmatch(value):
                hints.append(value)
    return f"HTTP {status} ({code}: {' '.join(hints)})" if hints else f"HTTP {status} ({code})"


class Client:
    def __init__(self, connection, token_file, access_file=None, *, timeout=38, retries=2, busy_wait=BUSY_WAIT_S):
        self.origin, self.opener = open_origin(connection)
        self.session_id = connection.get("session_id")
        self._identified = None
        self.timeout = timeout
        self.default_retries = retries
        self.busy_wait = busy_wait
        token = Path(token_file).read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise ClientError("The private token file must contain one 64-digit hexadecimal token.")
        self.headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "keep-alive",
        }
        if connection.get("transport") == "cloudflare-named" or access_file:
            self.headers["User-Agent"] = HTTP_USER_AGENT
        if self.session_id:
            self.headers["X-UI-Session-ID"] = self.session_id
        if connection.get("cloudflare_access") and not access_file:
            raise ClientError("This session requires a private Cloudflare Access credentials file.")
        if access_file:
            if connection.get("transport") not in (None, "cloudflare-named"):
                raise ClientError("Only a named tunnel can use Cloudflare Access credentials.")
            access = json.loads(Path(access_file).read_text(encoding="utf-8"))
            if not isinstance(access, dict) or not all(
                isinstance(access.get(key), str) and re.fullmatch(r"[!-~]{1,4096}", access[key])
                for key in ("client_id", "client_secret")
            ):
                raise ClientError("The private Access file must contain a valid credential pair.")
            self.headers.update({
                "CF-Access-Client-Id": access["client_id"], "CF-Access-Client-Secret": access["client_secret"],
            })

    def fetch(self, path, body=None, retries=None, timeout=None, busy_wait=None):
        if not path.startswith("/") or path.startswith("//") or "\\" in path or not path.isprintable():
            raise ClientError("Expected an absolute path on the existing session origin.")
        retries = self.default_retries if retries is None else retries
        timeout = self.timeout if timeout is None else timeout
        busy_wait = self.busy_wait if busy_wait is None else busy_wait
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if body is not None else None
        attempt = 0
        busy_since = None
        while True:
            try:
                if type(self.opener) is _DirectOpener and "open" not in self.opener.__dict__:
                    response_cm = self.opener.request_direct(
                        path,
                        body=payload,
                        headers=self.headers,
                        timeout=timeout,
                        url=self.origin + path,
                    )
                else:
                    from urllib.request import Request

                    request = Request(self.origin + path, data=payload, headers=self.headers)
                    response_cm = self.opener.open(request, timeout=timeout)
                with response_cm as response:
                    data = response.read(MAX_DOWNLOAD + 1)
                    if len(data) <= MAX_DOWNLOAD and isinstance(response, (HTTPResponse, _PooledResponse)) and response.length:
                        raise IncompleteRead(b"", response.length)
                    content_encoding = ""
                    hdrs = getattr(response, "headers", None)
                    if hdrs is not None and hasattr(hdrs, "get"):
                        content_encoding = (hdrs.get("Content-Encoding") or "").lower()
                if len(data) > MAX_DOWNLOAD:
                    raise ClientError("The response exceeds the client download limit.")
                if content_encoding == "gzip":
                    try:
                        data = _decompress_bounded(data, MAX_DOWNLOAD)
                    except (OSError, EOFError):
                        raise ClientError("The server returned a malformed gzip response.") from None
                return data
            except HTTPError as error:
                try:
                    with error:
                        raw = error.read(512 * 1024)
                        err_hdrs = getattr(error, "headers", None)
                        if err_hdrs is not None and (err_hdrs.get("Content-Encoding") or "").lower() == "gzip":
                            raw = _decompress_bounded(raw, 512 * 1024)
                except (OSError, EOFError, HTTPException, ClientError):
                    raw = b""
                try:
                    error_payload = json.loads(raw)
                    if not isinstance(error_payload, dict):
                        error_payload = {}
                except ValueError:
                    error_payload = {}
                status = error_payload.get("error", {})
                busy = error.code == 429 and (
                    isinstance(status, dict) and status.get("code") == "session_busy"
                    or body is None and status == "The session is busy"
                )
                upstream_unavailable = error.code in (502, 503, 504) and not (
                    isinstance(status, dict) and status.get("code")
                )
                if busy:
                    # A 429 means the server ran nothing, so the same bytes can be sent again. Another action
                    # (perhaps one whose response this client lost) holds the session: wait for it to end (#50).
                    now = time.monotonic()
                    busy_since = now if busy_since is None else busy_since
                    if attempt < retries:
                        attempt += 1
                        time.sleep(0.5 * attempt)
                        continue
                    if now - busy_since < busy_wait:
                        time.sleep(_busy_delay(status, error_payload))
                        continue
                    if isinstance(status, dict):
                        details = dict(status.get("details") or {})
                        details["waited_ms"] = round((now - busy_since) * 1000)
                        error_payload = {**error_payload, "error": {**status, "details": details}}
                elif attempt < retries and body is None and upstream_unavailable:
                    attempt += 1
                    time.sleep(0.5 * attempt)
                    continue
                if isinstance(status, dict):
                    code = status.get("code", "http_error")
                else:
                    code = "session_ended" if error.code == 410 else ("session_disconnected" if error.code == 530 else "http_error")
                if body is not None and upstream_unavailable:
                    raise uncertain_action(error.code, body) from None
                if error.code == 530 and not error_payload:
                    error_payload = {"ok": False, "error": {
                        "code": "session_disconnected",
                        "message": "The tunnel origin is unreachable (HTTP 530).",
                    }}
                raise ClientError(_error_summary(error.code, code, error_payload), error.code, error_payload) from None
            except (URLError, TimeoutError, HTTPException, ConnectionError) as error:
                if body is not None:
                    raise uncertain_action(body=body) from None
                if attempt >= retries:
                    code = "transport_timeout" if isinstance(error, TimeoutError) else "session_disconnected"
                    raise ClientError(
                        "The session could not be reached. Confirm the job is still running.",
                        payload={"ok": False, "error": {"code": code,
                                                        "message": "The session could not be reached."}},
                    ) from None
                attempt += 1
                time.sleep(0.5 * attempt)

    def close(self):
        pool = getattr(self.opener, "_uita_pool", None)
        if pool is not None:
            pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def identify(self, *, force=False):
        if not force and self._identified is not None:
            return self._identified
        data = json.loads(self.fetch("/v1/session"))
        if self.session_id and data["id"] != self.session_id:
            raise ClientError("The endpoint returned a different session.")
        self._identified = data
        return data

    def health(self):
        return json.loads(self.fetch("/v1/health"))

    def heartbeat(self):
        return json.loads(self.fetch("/v1/session/heartbeat", {}))

    def extend(self, minutes):
        return json.loads(self.fetch("/v1/session/extend", {"minutes": int(minutes)}))

    def close_session(self):
        return json.loads(self.fetch("/v1/session/close", {}))

    def takeover_start(self, reason="Human operator takeover", ttl_ms=60000, drain_timeout_ms=5000):
        if isinstance(ttl_ms, bool) or isinstance(drain_timeout_ms, bool):
            raise TypeError("ttl_ms and drain_timeout_ms must be integers.")
        ttl = int(ttl_ms)
        drain_ms = int(drain_timeout_ms)
        timeout = max(self.timeout, max(0, drain_ms) / 1000.0 + DECLARED_WAIT_MARGIN_S)
        return json.loads(self.fetch("/v1/takeover/start", {
            "reason": reason, "ttl_ms": ttl, "drain_timeout_ms": drain_ms,
        }, timeout=timeout))

    def takeover_release(self, hold_id=None):
        body = {"hold_id": hold_id} if hold_id else {}
        return json.loads(self.fetch("/v1/takeover/release", body))

    def takeover_status(self):
        return json.loads(self.fetch("/v1/takeover/status"))

    def live_frame(self, viewer, after=0, *, edge=960, fps=8, wait_ms=8000, delta=True):
        """One live frame container newer than `after` (see live.decode_frame). Never retried: the next poll is."""
        query = urlencode({"viewer": viewer, "after": int(after), "edge": int(edge), "fps": int(fps),
                           "wait": int(wait_ms), "delta": 1 if delta else 0})
        return self.fetch("/v2/live/frame?" + query, retries=0, timeout=int(wait_ms) / 1000 + 20, busy_wait=0)

    def live_leave(self, viewer):
        return json.loads(self.fetch("/v2/live/leave", {"viewer": viewer}, busy_wait=0))

    def live_input(self, body):
        return json.loads(self.fetch("/v2/live/input", body))

    def live_overlay(self):
        return json.loads(self.fetch("/v2/live/overlay"))

    def live_status(self):
        return json.loads(self.fetch("/v2/live/status"))

    def action_status(self, request_id):
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", request_id):
            raise ClientError("Invalid request_id format.")
        return json.loads(self.fetch(f"/v2/action/{request_id}"))

    def recover_action(self, request_id, *, attempts=5, delay_s=0.5):
        """Query action ledger after an uncertain outcome; never blindly re-dispatches."""
        last_error = None
        for attempt in range(attempts):
            try:
                return self.action_status(request_id)
            except ClientError as error:
                last_error = error
                if error.status in (404, 410):
                    raise
                if attempt + 1 < attempts:
                    time.sleep(delay_s * (attempt + 1))
        raise last_error

    def command(self, name, params, request_id=None, *, timeout=None):
        return self.action_result("/v2/action", {
            "request_id": request_id or uuid.uuid4().hex, "command": name, "params": params,
        }, timeout=self.command_timeout(name, params) if timeout is None else timeout)

    def command_timeout(self, name, params):
        """Seconds to wait for a command's response (#54).

        At least the client default, and long enough to cover the wait the command itself declares in timeout_ms
        (plus settle_timeout_ms / wait_settled_ms / wait_stable_ms / wait_ms / wait_idle_ms / drain_timeout_ms),
        plus launch work around app lifecycle commands.
        """
        wait_s = 0.0
        extra_s = 0.0
        if isinstance(params, dict):
            for key in ("timeout_ms", "wait_settled_ms", "wait_stable_ms",
                        "wait_ms", "wait_idle_ms", "drain_timeout_ms"):
                val = params.get(key)
                if type(val) is int and val > 0:
                    wait_s = max(wait_s, val / 1000.0)
            settle_ms = params.get("settle_timeout_ms")
            if type(settle_ms) is int and settle_ms > 0:
                extra_s += settle_ms / 1000.0
            declared_s = params.get("timeout_s")
            if type(declared_s) in (int, float) and math.isfinite(declared_s) and declared_s > 0:
                wait_s = max(wait_s, float(declared_s))
        total_wait = wait_s + extra_s
        if name in LIFECYCLE_COMMANDS:
            return max(self.timeout, max(wait_s, LIFECYCLE_DEFAULT_WAIT_S) + extra_s + LIFECYCLE_OVERHEAD_S)
        floor = max(self.timeout, SLOW_COMMAND_WAIT_S.get(name, 0))
        return max(floor, total_wait + DECLARED_WAIT_MARGIN_S) if total_wait else floor

    def batch(self, steps, request_id=None, *, policy=None, timeout_ms=None, timeout=None):
        body = {"request_id": request_id or uuid.uuid4().hex, "steps": steps}
        if policy is not None:
            body["policy"] = policy
        if timeout_ms is not None:
            body["timeout_ms"] = timeout_ms
        if timeout is None:
            declared_ms = timeout_ms if type(timeout_ms) is int and timeout_ms > 0 else 30000
            timeout = max(self.timeout, declared_ms / 1000.0 + DECLARED_WAIT_MARGIN_S)
        return self.action_result("/v2/batch", body, timeout=timeout)

    def action_result(self, path, body, *, timeout=None):
        command = body.get("command") if path == "/v2/action" and isinstance(body, dict) else None
        can_retry_transient = command in TRANSIENT_RETRYABLE_READS
        max_attempts = (max(0, int(self.default_retries)) + 1) if can_retry_transient else 1
        current_body = dict(body) if isinstance(body, dict) else body
        for attempt in range(max_attempts):
            try:
                data = self.fetch(path, current_body, timeout=timeout)
                try:
                    result = json.loads(data)
                except (ValueError, RecursionError):
                    raise uncertain_action(body=current_body) from None
                if (not isinstance(result, dict) or type(result.get("ok")) is not bool
                        or result.get("request_id") != current_body["request_id"]):
                    raise uncertain_action(body=current_body)
                return result
            except ClientError as error:
                if error.code == "action_outcome_unknown" and path == "/v2/action" and command in RECOVERABLE_READS:
                    recovered = self.recover_read(current_body)
                    if recovered is not None and recovered["ok"] is False:
                        # A failed read raises like any other failure. It used to come back as {"ok": false} with no
                        # result, and callers that read ["result"] failed with KeyError (iOS report D9).
                        status = recovered.pop("http_status", None) or 500
                        code = recovered["error"].get("code") if isinstance(recovered.get("error"), dict) else None
                        raise ClientError(_error_summary(status, code, recovered), status, recovered) from None
                    if recovered is not None:
                        recovered.pop("http_status", None)
                        return recovered
                if can_retry_transient and attempt + 1 < max_attempts:
                    err_obj = (error.payload or {}).get("error") if isinstance(error.payload, dict) else None
                    err_retryable = bool(isinstance(err_obj, dict) and err_obj.get("retryable") is True)
                    if error.status in (503, 504) and (
                        error.code in TRANSIENT_READ_ERROR_CODES
                        or err_retryable
                        or error.code == "action_outcome_unknown"
                    ):
                        time.sleep(0.25 * (2 ** attempt))
                        # Allocate a fresh request_id so the server ledger never conflates retries.
                        current_body = {**current_body, "request_id": uuid.uuid4().hex}
                        continue
                raise

    def recover_read(self, body, *, budget=None):
        """The outcome of a read whose response was lost, from the session's action ledger (#50).

        The server keeps running a command after the client stops waiting, and holds the session meanwhile. For a
        read, the ledger entry holds the same result the response would have carried, so this waits for the entry to
        settle and returns it. Nothing is sent again. None when the session has no entry for it or it does not settle
        within [budget] seconds.
        """
        request_id = body["request_id"]
        deadline = time.monotonic() + (self.busy_wait if budget is None else budget)
        while True:
            try:
                entry = self.action_status(request_id)
            except ClientError:
                return None
            state = entry.get("state")
            if state in ("succeeded", "failed") and type(entry.get("ok")) is bool:
                outcome = {"request_id": request_id, "command": body["command"], "ok": entry["ok"], "recovered": True}
                if entry["ok"]:
                    outcome["result"] = entry.get("result", {})
                else:
                    outcome["error"] = entry.get("error") or {"code": "driver_error", "message": "The command failed."}
                    if isinstance(entry.get("http_status"), int):
                        outcome["http_status"] = entry["http_status"]
                return outcome
            if state != "running" or time.monotonic() >= deadline:
                return None
            time.sleep(0.5)


def _has_https_proxy():
    return any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"))


def open_origin(connection):
    kind = connection.get("transport")
    try:
        url = connection["url"]
        parsed = urlsplit(url)
        port = parsed.port
        if (not re.fullmatch(r"[!-~]+", url) or not parsed.hostname or "@" in parsed.netloc
                or "\\" in url or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError()
        if kind == "local" and parsed.scheme == "http" and port and parsed.netloc == f"127.0.0.1:{port}":
            pool = _KeepAlivePool("http", "127.0.0.1", port)
            return parsed.geturl().rstrip("/"), _DirectOpener(pool)
        if parsed.scheme == "https" and kind == "private" and port:
            if parsed.netloc != f"{IPv4Address(parsed.hostname)}:{port}":
                raise ValueError()
            certificate = connection["ca_pem"]
            if not re.fullmatch(r"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----\s*", certificate):
                raise ValueError()
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_verify_locations(cadata=certificate)
            pool = _KeepAlivePool("https", parsed.hostname, port, ssl_context=context)
            return parsed.geturl().rstrip("/"), _DirectOpener(pool)
        if parsed.scheme == "https" and kind in (None, "cloudflare-quick", "cloudflare-named"):
            if _has_https_proxy():
                return parsed.geturl().rstrip("/"), _build_proxy_opener()
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            pool = _KeepAlivePool("https", parsed.hostname, port or 443, ssl_context=context)
            return parsed.geturl().rstrip("/"), _DirectOpener(pool)
    except (ValueError, KeyError, TypeError, ssl.SSLError):
        pass
    raise ClientError("Invalid transport or origin. Use the connection artifact from your trusted run.")


def _busy_delay(status, payload):
    """Seconds before the next try while the session is busy: the server's hint, between 0.25 and 2 seconds."""
    hint = status.get("retry_after_ms") if isinstance(status, dict) else payload.get("retry_after_ms")
    if type(hint) is not int:
        hint = 1000
    return min(2.0, max(0.25, hint / 1000.0))


def uncertain_action(status=None, body=None):
    message = "The action response was lost. Inspect the live UI or query GET /v2/action/{request_id} before deciding whether to retry."
    payload = {"ok": False, "error": {"code": "action_outcome_unknown", "message": message}}
    if isinstance(body, dict) and isinstance(body.get("request_id"), str):
        payload["request_id"] = body["request_id"]
    return ClientError(message, status, payload)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("connection", type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--access-file", type=Path, help="Optional private Cloudflare Access credential JSON")
    commands = parser.add_subparsers(dest="operation", required=True)
    commands.add_parser("capabilities")
    commands.add_parser("health")
    status_cmd = commands.add_parser("action-status")
    status_cmd.add_argument("request_id")
    extend_cmd = commands.add_parser("extend")
    extend_cmd.add_argument("minutes", type=int)
    for name in ("screenshot", "recording"):
        reader = commands.add_parser(name)
        reader.add_argument("output", type=Path)
    action = commands.add_parser("action")
    action.add_argument("command")
    action.add_argument("--params-file", type=Path)
    action.add_argument("--request-id")
    batch = commands.add_parser("batch")
    batch.add_argument("steps_file", type=Path)
    batch.add_argument("--request-id")
    snap_cmd = commands.add_parser("snapshot")
    snap_cmd.add_argument("--format", choices=("full", "compact", "summary"), default="compact")
    snap_cmd.add_argument("--interactive-only", action="store_true")
    snap_cmd.add_argument("--visible-only", action="store_true")
    snap_cmd.add_argument("--max-depth", type=int)
    snap_cmd.add_argument("--limit", type=int, default=200)
    snap_cmd.add_argument("--force-refresh", action="store_true")
    diff_cmd = commands.add_parser("diff")
    diff_cmd.add_argument("--from-generation", type=int)
    diff_cmd.add_argument("--from-snapshot-id")
    diff_cmd.add_argument("--format", choices=("full", "compact", "summary"), default="compact")
    settle_cmd = commands.add_parser("settle")
    settle_cmd.add_argument("--mode", choices=("off", "fast", "normal", "strict", "target"), default="normal")
    settle_cmd.add_argument("--quiet-ms", type=int)
    settle_cmd.add_argument("--timeout-ms", type=int)
    settle_cmd.add_argument("--return-format", choices=("none", "compact", "summary", "diff", "full"), default="none")
    devs_cmd = commands.add_parser("devices")
    devs_cmd.add_argument("--platform", choices=("all", "android", "ios"), default="all")
    tk_cmd = commands.add_parser("takeover")
    tk_cmd.add_argument("state", choices=("start", "release", "status"))
    tk_cmd.add_argument("--reason", default="CLI Human Takeover")
    tk_cmd.add_argument("--hold-id")
    args = parser.parse_args()
    try:
        connection = json.loads(args.connection.read_text(encoding="utf-8"))
        client = Client(connection, args.token_file, args.access_file)
        client.identify()
        if args.operation == "capabilities":
            data = json.loads(client.fetch("/v2/capabilities"))
        elif args.operation == "health":
            data = client.health()
        elif args.operation == "action-status":
            data = client.action_status(args.request_id)
        elif args.operation == "extend":
            data = client.extend(args.minutes)
        elif args.operation == "snapshot":
            p = {"format": args.format, "limit": args.limit}
            if args.interactive_only:
                p["interactive_only"] = True
            if args.visible_only:
                p["visible_only"] = True
            if args.max_depth is not None:
                p["max_depth"] = args.max_depth
            if args.force_refresh:
                p["force_refresh"] = True
            data = client.command("tree.snapshot", p)
        elif args.operation == "diff":
            p = {"format": args.format}
            if args.from_generation is not None:
                p["from_generation"] = args.from_generation
            if args.from_snapshot_id is not None:
                p["from_snapshot_id"] = args.from_snapshot_id
            data = client.command("tree.diff", p)
        elif args.operation == "settle":
            p = {"mode": args.mode, "return_format": args.return_format}
            if args.quiet_ms is not None:
                p["quiet_ms"] = args.quiet_ms
            if args.timeout_ms is not None:
                p["timeout_ms"] = args.timeout_ms
            data = client.command("ui.settle", p)
        elif args.operation == "devices":
            data = client.command("device.list", {"platform": args.platform})
        elif args.operation == "takeover":
            if args.state == "start":
                data = client.takeover_start(reason=args.reason)
            elif args.state == "release":
                data = client.takeover_release(hold_id=args.hold_id)
            else:
                data = client.takeover_status()
        elif args.operation in ("screenshot", "recording"):
            path = "/v1/screenshot" if args.operation == "screenshot" else "/v2/recording"
            image = client.fetch(path)
            expected = b"\x89PNG\r\n\x1a\n" if args.operation == "screenshot" else b"GIF8"
            if not image.startswith(expected):
                raise ClientError("The server returned an unexpected image format.")
            with args.output.open("xb") as stream:
                stream.write(image)
            data = {"saved": str(args.output)}
        elif args.operation == "action":
            params = json.loads(args.params_file.read_text(encoding="utf-8")) if args.params_file else {}
            data = client.command(args.command, params, args.request_id)
        else:
            data = client.batch(json.loads(args.steps_file.read_text(encoding="utf-8")), args.request_id)
        print(json.dumps(data, ensure_ascii=False, indent=2))
    except ClientError as error:
        raw_err = error.payload.get("error") if isinstance(error.payload, dict) else None
        code = "client_error"
        safe_err = {}
        if isinstance(raw_err, dict):
            raw_code = raw_err.get("code")
            if isinstance(raw_code, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", raw_code):
                code = raw_code
            safe_err["code"] = code
            if isinstance(raw_err.get("retryable"), bool):
                safe_err["retryable"] = raw_err["retryable"]
            if isinstance(raw_err.get("retry_after_ms"), int):
                safe_err["retry_after_ms"] = raw_err["retry_after_ms"]
            raw_details = raw_err.get("details")
            if isinstance(raw_details, dict):
                allow_details = {
                    k: raw_details[k]
                    for k in ("request_id", "dispatched", "seconds_remaining", "waited_ms", "step_index")
                    if k in raw_details and isinstance(raw_details[k], (str, int, float, bool))
                }
                if allow_details:
                    safe_err["details"] = allow_details
        else:
            safe_err["code"] = code
        out_err = {"ok": False, "http_status": error.status, "error": safe_err}
        if isinstance(error.payload, dict) and isinstance(error.payload.get("request_id"), str):
            out_err["request_id"] = error.payload["request_id"]
        print(json.dumps(out_err, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except (ValueError, OSError, KeyError, TypeError):
        parser.exit(1, "Could not read the input or decode the server response.\n")


if __name__ == "__main__":
    main()
