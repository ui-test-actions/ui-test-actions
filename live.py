"""Demand-driven live screen streaming for watching a running session.

Nothing runs until an authenticated viewer waits for a frame. One capture thread then serves every viewer of the
session. It captures only while at least one request is waiting and exits shortly after the last viewer stops
asking. Each viewer has at most one request in flight. Its next request acknowledges the previous frame, so a slow
link receives the latest frame instead of a growing backlog.

The capture thread skips unchanged frames, sends dirty-rect deltas to viewers that are current, and paces itself by
the measured cost of each frame. Automation keeps priority. Backends that must not capture concurrently with a
command share the session lock with automation, and a command that finds the lock held by a frame capture waits for
that frame instead of returning `session_busy`.
"""

from contextlib import contextmanager
from collections import deque
import hashlib
import io
import json
import math
import re
import struct
import threading
import time

from contract import CommandError


FRAME_MAGIC = b"ULF1"
FRAME_TYPE = "application/vnd.uita.live-frame"
DEFAULT_MAX_VIEWERS = 4
MAX_VIEWERS_LIMIT = 8
# A viewer that has not polled for this long no longer counts toward the viewer cap.
VIEWER_TTL_S = 6.0
# The capture thread exits after this long without any waiting request.
IDLE_LINGER_S = 1.5
MAX_WAIT_MS = 10000
EDGE_LIMITS = (160, 1920)
FPS_LIMITS = (1, 15)
# A command that finds a frame capture holding the session lock waits this long for it before reporting busy.
YIELD_WAIT_S = 30.0
# A changed region larger than this share of the frame is sent as a full frame.
DELTA_MAX_AREA = 0.4
# Deltas are aligned to JPEG macroblocks so their edges match the surrounding frame.
TILE = 16
VIEWER_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
DEFAULT_POLICY = {
    # Serialize captures with automation commands through the session lock.
    "exclusive": True,
    # Shortest time between two captures in seconds.
    "min_interval": 0.2,
    # Largest share of wall time spent inside the capture call.
    "duty": 0.25,
    # Seconds without command activity required before an exclusive capture starts.
    "quiet": 0.0,
    # Shortest interval while a command runs, for backends that capture alongside commands.
    "busy_interval": 1.0,
    # Longest interval reached while the screen stays unchanged.
    "static_max": 0.6,
}


def encode_frame(meta, payload=b""):
    header = json.dumps(meta, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    return FRAME_MAGIC + struct.pack(">I", len(header)) + header + payload


def decode_frame(data):
    """Split a live frame container into its metadata and image bytes."""
    if len(data) < 8 or data[:4] != FRAME_MAGIC:
        raise ValueError("The response is not a live frame.")
    (size,) = struct.unpack(">I", data[4:8])
    if not 2 <= size <= 65536 or len(data) < 8 + size:
        raise ValueError("The live frame header is malformed.")
    meta = json.loads(data[8:8 + size].decode("ascii"))
    if not isinstance(meta, dict):
        raise ValueError("The live frame header is malformed.")
    return meta, bytes(data[8 + size:])


def image_kind(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise ValueError("The backend returned an unsupported frame format.")


def png_size(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    return None


def policy_for(backend):
    policy = dict(DEFAULT_POLICY)
    custom = getattr(backend, "live_policy", None)
    if isinstance(custom, dict):
        policy.update({key: value for key, value in custom.items() if key in DEFAULT_POLICY})
    policy["duty"] = min(1.0, max(0.05, float(policy["duty"])))
    return policy


def scale_factor(size, max_edge):
    return max(1, math.ceil(max(size) / max_edge))


def aligned(bbox, size):
    left, top, right, bottom = bbox
    left, top = left // TILE * TILE, top // TILE * TILE
    right = min(size[0], -(-right // TILE) * TILE)
    bottom = min(size[1], -(-bottom // TILE) * TILE)
    return left, top, right, bottom


def jpeg(image, quality):
    output = io.BytesIO()
    image.save(output, "JPEG", quality=quality)
    return output.getvalue()


class Frame:
    """One published frame. The full image is encoded lazily for viewers that cannot use the delta."""

    __slots__ = ("seq", "base", "image", "key_bytes", "mime", "size", "delta", "captured", "capture_ms", "quality",
                 "lock")

    def __init__(self, seq, base, *, image=None, key_bytes=None, mime="image/jpeg", size=None, delta=None,
                 captured=0.0, capture_ms=0.0, quality=70):
        self.seq = seq
        self.base = base
        self.image = image
        self.key_bytes = key_bytes
        self.mime = mime
        self.size = size
        self.delta = delta
        self.captured = captured
        self.capture_ms = capture_ms
        self.quality = quality
        self.lock = threading.Lock()

    def key(self):
        with self.lock:
            if self.key_bytes is None:
                self.key_bytes = jpeg(self.image, self.quality)
                self.image = None
            return self.key_bytes


class FrameEncoder:
    """Turn backend captures into scaled JPEG frames and dirty-rect deltas.

    Pillow is optional. Without it, encoded PNG or JPEG captures pass through unchanged and duplicate frames are still
    skipped by digest.
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.previous = None
        self.digest = None
        self.edge = None

    def encode(self, raw, max_edge, quality):
        """Return None for an unchanged screen, otherwise a dict describing the new frame."""
        digest = None
        if isinstance(raw, (bytes, bytearray, memoryview)):
            raw = bytes(raw)
            mime = image_kind(raw)
            digest = hashlib.blake2b(raw, digest_size=16).digest()
            if digest == self.digest and max_edge == self.edge:
                return None
            try:
                from PIL import Image
            except ImportError:
                self.previous, self.digest, self.edge = None, digest, max_edge
                return {"key_bytes": raw, "mime": mime, "size": png_size(raw)}
            image = Image.open(io.BytesIO(raw))
            if mime == "image/jpeg":
                # Decode JPEG at a reduced DCT scale instead of decoding full resolution and resizing.
                factor = scale_factor(image.size, max_edge)
                if factor > 1:
                    image.draft("RGB", (image.size[0] // factor, image.size[1] // factor))
        else:
            image = raw
        factor = scale_factor(image.size, max_edge)
        if factor > 1 and image.mode in ("RGB", "RGBA", "RGBX", "L"):
            # Downscale before RGB conversion so RGBA/RGBX frames convert 4x-9x fewer pixels.
            small = image.reduce(factor)
            if small.mode != "RGB":
                small = small.convert("RGB")
        else:
            if image.mode != "RGB":
                image = image.convert("RGB")
            small = image.reduce(factor) if factor > 1 else image
        previous = self.previous if self.edge == max_edge else None
        bbox = None
        if previous is not None and previous.size == small.size:
            from PIL import ImageChops
            bbox = ImageChops.difference(previous, small).getbbox()
            if bbox is None:
                self.digest = digest
                return None
        self.previous, self.digest, self.edge = small, digest, max_edge
        frame = {"image": small, "mime": "image/jpeg", "size": small.size}
        if bbox is not None:
            left, top, right, bottom = aligned(bbox, small.size)
            if (right - left) * (bottom - top) <= DELTA_MAX_AREA * small.size[0] * small.size[1]:
                frame["delta"] = (left, top, right - left, bottom - top,
                                  jpeg(small.crop((left, top, right, bottom)), quality))
        return frame


class _Viewer:
    __slots__ = ("token", "seen", "edge", "fps", "pending")

    def __init__(self, now):
        self.token = None
        self.seen = now
        self.edge = 0
        self.fps = 0
        self.pending = 0


class LiveStream:
    def __init__(self, session, *, enabled=True, max_viewers=DEFAULT_MAX_VIEWERS, cpu_percent=10):
        if type(max_viewers) is not int or not 1 <= max_viewers <= MAX_VIEWERS_LIMIT:
            raise ValueError(f"live-max-viewers must be between 1 and {MAX_VIEWERS_LIMIT}.")
        if type(cpu_percent) is not int or not 1 <= cpu_percent <= 50:
            raise ValueError("live-cpu-percent must be between 1 and 50.")
        self.session = session
        self.enabled = enabled
        self.max_viewers = max_viewers
        self.cpu_budget = cpu_percent / 100
        self.cond = threading.Condition()
        self.viewers = {}
        self.thread = None
        self.frame = None
        self.seq = 0
        self.status = "ok"
        self.closed = False
        self.encoder = FrameEncoder()
        self.slots = threading.BoundedSemaphore(max_viewers * 2)
        self.yield_lock = threading.Lock()
        self.yield_requests = 0
        self.holding = False
        self.hook_disabled = False
        self.policy = dict(DEFAULT_POLICY)
        self.published = deque(maxlen=32)
        self.counters = {"captures": 0, "unchanged": 0, "frames": 0, "deltas": 0, "errors": 0,
                         "threads_started": 0, "bytes_sent": 0, "capture_cpu_ms": 0.0}
        self.last_capture_ms = None

    # Viewer requests -------------------------------------------------------------------------------------------

    @property
    def unsupported(self):
        """Why the session's backend offers no live view, or None. Checked before any capture can start."""
        reason = getattr(getattr(self.session, "backend", None), "live_unsupported", None)
        return reason if isinstance(reason, str) and reason else None

    def require_available(self):
        if self.unsupported:
            raise CommandError("unsupported_command", self.unsupported, 422)
        if not self.enabled:
            raise CommandError("live_disabled", "Live view is disabled for this session.", 404)

    @contextmanager
    def slot(self):
        """Bound concurrent live requests, including responses still being written to slow readers."""
        self.require_available()
        if not self.slots.acquire(blocking=False):
            raise CommandError("live_viewers_full", "The live viewer limit for this session is reached.", 429,
                               retryable=True, retry_after_ms=1000)
        try:
            yield
        finally:
            self.slots.release()

    @staticmethod
    def validate(viewer, after, edge, fps, wait_ms):
        if not isinstance(viewer, str) or not VIEWER_ID.fullmatch(viewer):
            raise CommandError("invalid_arguments", "viewer must be 8-64 letters, digits, '_' or '-'.")
        if type(after) is not int or not 0 <= after < 2 ** 53:
            raise CommandError("invalid_arguments", "after must be a frame sequence number.")
        if type(edge) is not int or not EDGE_LIMITS[0] <= edge <= EDGE_LIMITS[1]:
            raise CommandError("invalid_arguments", f"edge must be between {EDGE_LIMITS[0]} and {EDGE_LIMITS[1]}.")
        if type(fps) is not int or not FPS_LIMITS[0] <= fps <= FPS_LIMITS[1]:
            raise CommandError("invalid_arguments", f"fps must be between {FPS_LIMITS[0]} and {FPS_LIMITS[1]}.")
        if type(wait_ms) is not int or not 0 <= wait_ms <= MAX_WAIT_MS:
            raise CommandError("invalid_arguments", f"wait must be between 0 and {MAX_WAIT_MS} milliseconds.")

    def next_frame(self, viewer, *, after=0, edge=960, fps=8, wait_ms=8000, delta=True, connected=None):
        """Wait for a frame newer than `after` and return the encoded response, or None if the viewer left."""
        self.require_available()
        self.validate(viewer, after, edge, fps, wait_ms)
        started = time.monotonic()
        deadline = started + wait_ms / 1000
        token = object()
        with self.cond:
            self._expire_viewers(started)
            state = self.viewers.get(viewer)
            if state is None:
                if len(self.viewers) >= self.max_viewers:
                    raise CommandError("live_viewers_full", "The live viewer limit for this session is reached.", 429,
                                       retryable=True, retry_after_ms=1000)
                state = self.viewers[viewer] = _Viewer(started)
            state.token, state.seen, state.edge, state.fps = token, started, edge, fps
            state.pending += 1
            # A newer request from the same viewer replaces its older one.
            self.cond.notify_all()
            try:
                while True:
                    frame = self.frame
                    if frame is not None and frame.seq != after:
                        break
                    if state.token is not token:
                        frame = None
                        break
                    if self.closed or self._session_ended():
                        frame = None
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        frame = None
                        break
                    if connected is not None and not connected():
                        return None
                    self._ensure_thread()
                    self.cond.wait(min(remaining, 0.25))
            finally:
                state.pending -= 1
                state.seen = time.monotonic()
                if self.viewers.get(viewer) is not state:
                    state.pending = 0
        return self._response(frame, after if delta else 0, round((time.monotonic() - started) * 1000))

    def leave(self, viewer):
        if not isinstance(viewer, str) or not VIEWER_ID.fullmatch(viewer):
            raise CommandError("invalid_arguments", "viewer must be 8-64 letters, digits, '_' or '-'.")
        with self.cond:
            removed = self.viewers.pop(viewer, None)
            if removed is not None:
                removed.token = None
            self.cond.notify_all()
        return {"ok": True, "left": removed is not None}

    def viewer_count(self):
        """Viewers still watching, after dropping those that left without saying so."""
        with self.cond:
            self._expire_viewers(time.monotonic())
            return len(self.viewers)

    def _expire_viewers(self, now):
        for name, state in list(self.viewers.items()):
            if state.pending == 0 and now - state.seen > VIEWER_TTL_S:
                del self.viewers[name]

    def _demand(self):
        waiting = [state for state in self.viewers.values() if state.pending > 0]
        if not waiting:
            return None
        return max(state.edge for state in waiting), max(state.fps for state in waiting)

    def _response(self, frame, after, waited_ms):
        session = self.session
        width, height = getattr(session, "size", (0, 0))
        automation = getattr(session, "automation", None)
        takeover = bool(getattr(automation, "local_takeover", {}).get("active")) if automation else False
        history = getattr(automation, "history", None)
        meta = {"v": 1, "seq": self.seq, "kind": "idle", "status": self.status, "sw": width, "sh": height,
                "takeover": takeover, "gen": getattr(history, "active_generation", None), "wait_ms": waited_ms,
                "fps": self.fps()}
        payload = b""
        if frame is not None:
            meta.update(seq=frame.seq, mime=frame.mime, cap_ms=frame.capture_ms,
                        age_ms=round((time.monotonic() - frame.captured) * 1000))
            if frame.size:
                meta.update(fw=frame.size[0], fh=frame.size[1])
            if frame.delta is not None and frame.base == after and after:
                x, y, w, h, payload = frame.delta
                meta.update(kind="delta", base=frame.base, x=x, y=y, w=w, h=h)
            else:
                meta["kind"] = "key"
                payload = frame.key()
        data = encode_frame(meta, payload)
        with self.cond:
            self.counters["bytes_sent"] += len(data)
        return data

    def fps(self):
        stamps = list(self.published)
        now = time.monotonic()
        recent = [stamp for stamp in stamps if now - stamp <= 2.0]
        if len(recent) < 2:
            return 0.0
        return round((len(recent) - 1) / max(0.001, recent[-1] - recent[0]), 1)

    def status_report(self):
        with self.cond:
            self._expire_viewers(time.monotonic())
            return {
                "enabled": self.enabled and not self.unsupported,
                "supported": not self.unsupported,
                "max_viewers": self.max_viewers,
                "viewers": len(self.viewers),
                "waiting": sum(state.pending for state in self.viewers.values()),
                "capturing": self.thread is not None,
                "seq": self.seq,
                "status": self.status,
                "fps": self.fps(),
                "last_capture_ms": self.last_capture_ms,
                "cpu_budget_percent": round(self.cpu_budget * 100),
                **{key: (round(value, 1) if isinstance(value, float) else value)
                   for key, value in self.counters.items()},
            }

    def overlay(self, limit=400):
        """Element bounds from the latest cached snapshot. Never captures a new tree."""
        automation = getattr(self.session, "automation", None)
        entry = automation.history.latest() if automation is not None else None
        if not entry:
            raise CommandError("overlay_missing", "Take a tree.snapshot before showing element bounds.", 404)
        refs = entry.get("node_id_to_ref") or {}
        elements = []
        for node in (entry.get("raw") or {}).get("nodes") or []:
            if not isinstance(node, dict) or node.get("visible") is False:
                continue
            ref = refs.get(node.get("id"))
            bounds = node.get("bounds")
            if not ref or not isinstance(bounds, dict):
                continue
            try:
                x, y, w, h = (int(bounds[key]) for key in ("x", "y", "width", "height"))
            except (KeyError, TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue
            secure = bool((node.get("properties") or {}).get("password")) or node.get("role") == "password"
            name = "" if secure else str(node.get("name") or node.get("label") or "")[:48]
            elements.append({"ref": ref, "role": str(node.get("role") or "")[:32], "name": name,
                             "x": x, "y": y, "w": w, "h": h})
            if len(elements) >= limit:
                break
        width, height = getattr(self.session, "size", (0, 0))
        return {"generation": entry.get("generation"), "snapshot_id": entry.get("snapshot_id"),
                "screen": [width, height], "elements": elements}

    # Automation priority ---------------------------------------------------------------------------------------

    @contextmanager
    def yielding(self):
        """Mark a command as waiting so the capture thread does not take the session lock again."""
        with self.yield_lock:
            self.yield_requests += 1
        try:
            yield
        finally:
            with self.yield_lock:
                self.yield_requests -= 1

    def acquire_for_command(self, lock, timeout=YIELD_WAIT_S):
        """Called after a command failed to take the session lock. Waits only while a frame capture holds it."""
        if not self.holding:
            # The capture may have released the lock after the caller's attempt. Another command may hold it.
            return lock.acquire(blocking=False)
        with self.yielding():
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if lock.acquire(timeout=0.05):
                    return True
                if not self.holding:
                    return lock.acquire(blocking=False)
        return False

    # Capture thread --------------------------------------------------------------------------------------------

    def _ensure_thread(self):
        if self.thread is None and not self.closed and not self.unsupported:
            self.thread = threading.Thread(target=self._run, name="uita-live-capture", daemon=True)
            self.counters["threads_started"] += 1
            self.thread.start()

    def _retire(self):
        """Release all frame memory when no viewer remains. Called with the condition held."""
        self.thread = None
        self.frame = None
        self.encoder.reset()
        self.cond.notify_all()

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
            thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            # Let a capture in flight finish before the caller tears down the device link it uses.
            thread.join(timeout=YIELD_WAIT_S)

    def _session_ended(self):
        return time.monotonic() >= getattr(self.session, "deadline", float("inf"))

    def _run(self):
        me = threading.current_thread()
        next_due = 0.0
        unchanged = 0
        failures = 0
        try:
            while True:
                with self.cond:
                    idle_since = time.monotonic()
                    while True:
                        if self.closed or self.thread is not me:
                            if self.thread is me:
                                self._retire()
                            return
                        demand = self._demand()
                        now = time.monotonic()
                        if demand is None:
                            if now - idle_since >= IDLE_LINGER_S:
                                self._retire()
                                return
                            self.cond.wait(IDLE_LINGER_S - (now - idle_since))
                            continue
                        idle_since = now
                        if now < next_due:
                            self.cond.wait(next_due - now)
                            continue
                        break
                    if self._session_ended():
                        self.status = "session_ended"
                        self._retire()
                        return
                edge, fps = demand
                started = time.monotonic()
                outcome = self._capture_once(edge, fps)
                if outcome is None:
                    # The session lock was busy or the quiet period has not passed. Try again shortly.
                    next_due = time.monotonic() + 0.05
                    continue
                if isinstance(outcome, Exception):
                    failures += 1
                    code = getattr(outcome, "code", None)
                    with self.cond:
                        self.status = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,48}", code) \
                            else "capture_failed"
                        self.counters["errors"] += 1
                    next_due = time.monotonic() + min(5.0, 0.5 * 2 ** min(failures, 4))
                    continue
                failures = 0
                interval, changed = outcome
                unchanged = 0 if changed else unchanged + 1
                if unchanged:
                    interval = max(interval, min(self.policy["static_max"], interval * 1.5 ** unchanged))
                next_due = started + interval
        except BaseException:
            with self.cond:
                if self.thread is me:
                    self.status = "capture_failed"
                    self._retire()
            raise

    def _capture_once(self, edge, fps):
        """Capture and publish one frame. Returns (interval, changed), None to retry soon, or an exception."""
        session = self.session
        backend = getattr(session, "backend", None)
        self.policy = policy = policy_for(backend)
        lock = getattr(session, "lock", None)
        exclusive = bool(policy["exclusive"]) and lock is not None
        busy = False
        if exclusive:
            if self.yield_requests:
                return None
            if time.monotonic() - getattr(session, "command_activity", 0.0) < policy["quiet"]:
                return None
            self.holding = True
            if not lock.acquire(blocking=False):
                self.holding = False
                return None
            if self.yield_requests:
                lock.release()
                self.holding = False
                return None
        elif lock is not None:
            busy = lock.locked()
        clock = time.thread_time()
        started = time.monotonic()
        try:
            if backend is None:
                raise CommandError("live_unavailable", "This session has no screen capture backend.", 501)
            hook = None if self.hook_disabled else getattr(backend, "live_capture", None)
            try:
                raw = hook(edge) if hook is not None else backend.capture()
            except (ImportError, NotImplementedError, AttributeError):
                if hook is None:
                    raise
                self.hook_disabled = True
                raw = backend.capture()
        except Exception as error:
            return error
        finally:
            if exclusive:
                lock.release()
                self.holding = False
        capture_s = time.monotonic() - started
        try:
            encoded = self.encoder.encode(raw, edge, 60 if edge <= 400 else 72)
        except Exception as error:
            self.encoder.reset()
            return error
        cpu_s = time.thread_time() - clock
        interval = max(1 / fps, float(policy["min_interval"]), capture_s / policy["duty"], cpu_s / self.cpu_budget)
        if busy:
            interval = max(interval, float(policy["busy_interval"]))
        with self.cond:
            self.counters["captures"] += 1
            self.counters["capture_cpu_ms"] += cpu_s * 1000
            self.last_capture_ms = round(capture_s * 1000, 1)
            self.status = "ok"
            if encoded is None:
                self.counters["unchanged"] += 1
                return interval, False
            previous = self.frame
            self.seq += 1
            delta = encoded.get("delta")
            self.frame = Frame(
                self.seq, previous.seq if previous is not None and delta is not None else 0,
                image=encoded.get("image"), key_bytes=encoded.get("key_bytes"), mime=encoded["mime"],
                size=encoded.get("size"), delta=delta, captured=started, capture_ms=round(capture_s * 1000, 1),
                quality=60 if edge <= 400 else 72,
            )
            self.counters["frames"] += 1
            if delta is not None:
                self.counters["deltas"] += 1
            self.published.append(time.monotonic())
            self.cond.notify_all()
        return interval, True
