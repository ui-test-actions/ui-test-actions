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
import base64
import hashlib
import io
import json
import math
import os
import re
import secrets
import select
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


def decode_frame_header(data):
    """Parse only the live frame JSON header without copying the trailing image payload."""
    if len(data) < 8 or data[:4] != FRAME_MAGIC:
        raise ValueError("The response is not a live frame.")
    (size,) = struct.unpack(">I", data[4:8])
    if not 2 <= size <= 65536 or len(data) < 8 + size:
        raise ValueError("The live frame header is malformed.")
    meta = json.loads(data[8:8 + size].decode("ascii"))
    if not isinstance(meta, dict):
        raise ValueError("The live frame header is malformed.")
    return meta, 8 + size


def decode_frame(data):
    """Split a live frame container into its metadata and image bytes."""
    meta, payload_offset = decode_frame_header(data)
    return meta, bytes(data[payload_offset:])


# RFC 6455 WebSocket handshake GUID and ACK-windowed push cap
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_TICKET_TTL_S = 15.0
WS_MAX_TICKETS = 32
WS_MAX_IN_FLIGHT = 2
_WEBP_SUPPORTED = None


def webp_available():
    """Return True when Pillow's WebP encoder is compiled in (and not disabled via env)."""
    global _WEBP_SUPPORTED
    if os.environ.get("UI_TEST_LIVE_CODEC", "").strip().lower() == "jpeg":
        return False
    if _WEBP_SUPPORTED is None:
        try:
            from PIL import features
            _WEBP_SUPPORTED = bool(features.check("webp"))
        except Exception:
            _WEBP_SUPPORTED = False
    return _WEBP_SUPPORTED


def image_kind(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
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


def webp(image, quality):
    output = io.BytesIO()
    image.save(output, "WEBP", quality=quality, method=0)
    return output.getvalue()


def encode_image(image, quality, codec="jpeg"):
    """Encode a PIL RGB Image into WebP (when requested & available) or JPEG, returning (bytes, mime)."""
    if codec == "webp" and webp_available():
        try:
            return webp(image, quality), "image/webp"
        except Exception:
            pass
    return jpeg(image, quality), "image/jpeg"


def compute_dirty_tiles(diff, size, *, grid=8):
    """Find disjoint dirty rectangles on a coarse grid when a single union bbox exceeds DELTA_MAX_AREA.

    Coalesces horizontally adjacent dirty cells per row into compact TILE-aligned strips,
    returning a list of `(left, top, right, bottom)` boxes only when 2..12 disjoint regions
    stay within DELTA_MAX_AREA of the full frame.
    """
    w, h = size
    if w < TILE * 2 or h < TILE * 2:
        return []
    cols = min(grid, max(2, w // (TILE * 2)))
    rows = min(grid, max(2, h // (TILE * 2)))
    cell_w = w / cols
    cell_h = h / rows
    rects = []
    for row in range(rows):
        y0 = int(round(row * cell_h))
        y1 = int(round((row + 1) * cell_h))
        if y1 <= y0:
            continue
        run_start = None
        for col in range(cols):
            x0 = int(round(col * cell_w))
            x1 = int(round((col + 1) * cell_w))
            if x1 <= x0:
                continue
            cell_box = diff.crop((x0, y0, x1, y1)).getbbox()
            if cell_box is not None:
                if run_start is None:
                    run_start = x0 + cell_box[0]
                run_end = x0 + cell_box[2]
            elif run_start is not None:
                rects.append(aligned((run_start, y0, run_end, y1), size))
                run_start = None
        if run_start is not None:
            rects.append(aligned((run_start, y0, run_end, y1), size))
    if not 2 <= len(rects) <= 12:
        return []
    total_area = sum((r[2] - r[0]) * (r[3] - r[1]) for r in rects)
    if total_area > DELTA_MAX_AREA * w * h:
        return []
    return rects


def ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def ws_send_frame(conn, payload: bytes, *, opcode: int = 0x02) -> None:
    """Write a single unmasked server-to-client RFC 6455 WebSocket frame."""
    length = len(payload)
    first = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack("!BB", first, length)
    elif length < 65536:
        header = struct.pack("!BBH", first, 126, length)
    else:
        header = struct.pack("!BBQ", first, 127, length)
    conn.sendall(header + payload)


def _recv_ws_exact(conn, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = conn.recv(count - len(buf))
        if not chunk:
            raise EOFError("WebSocket peer closed")
        buf.extend(chunk)
    return bytes(buf)


def ws_recv_frame(conn, *, max_bytes: int = 65536) -> tuple[int, bytes]:
    """Read one RFC 6455 client-to-server WebSocket frame (unmasking client payloads)."""
    b0, b1 = _recv_ws_exact(conn, 2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_ws_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_ws_exact(conn, 8))[0]
    if length > max_bytes:
        raise ValueError("WebSocket frame exceeds limit")
    mask = _recv_ws_exact(conn, 4) if masked else None
    raw = bytearray(_recv_ws_exact(conn, length)) if length else bytearray()
    if mask is not None and raw:
        for i in range(len(raw)):
            raw[i] ^= mask[i & 3]
    return opcode, bytes(raw)


class Frame:
    """One published frame. Full images, WebP variants, and tiles are encoded lazily."""

    __slots__ = ("seq", "base", "image", "key_bytes", "webp_key_bytes", "mime", "size",
                 "delta", "delta_box", "webp_delta", "tile_boxes", "tiles_cache",
                 "captured", "capture_ms", "quality", "lock")

    def __init__(self, seq, base, *, image=None, key_bytes=None, mime="image/jpeg", size=None, delta=None,
                 delta_box=None, tile_boxes=None, captured=0.0, capture_ms=0.0, quality=70):
        self.seq = seq
        self.base = base
        self.image = image
        self.key_bytes = key_bytes
        self.webp_key_bytes = None
        self.mime = mime
        self.size = size
        self.delta = delta
        self.delta_box = delta_box
        self.webp_delta = None
        self.tile_boxes = tile_boxes
        self.tiles_cache = {}
        self.captured = captured
        self.capture_ms = capture_ms
        self.quality = quality
        self.lock = threading.Lock()

    def key(self, codec="jpeg"):
        with self.lock:
            if codec == "webp" and self.image is not None and webp_available():
                if self.webp_key_bytes is None:
                    self.webp_key_bytes, _ = encode_image(self.image, self.quality, "webp")
                return self.webp_key_bytes, "image/webp"
            if self.key_bytes is None:
                self.key_bytes = jpeg(self.image, self.quality)
            return self.key_bytes, self.mime

    def delta_for(self, codec="jpeg"):
        with self.lock:
            if codec == "webp" and self.delta_box is not None and self.image is not None and webp_available():
                if self.webp_delta is None:
                    l, t, r, b = self.delta_box
                    data, mime = encode_image(self.image.crop((l, t, r, b)), self.quality, "webp")
                    self.webp_delta = (l, t, r - l, b - t, data, mime)
                return self.webp_delta
            if self.delta is None and self.delta_box is not None and self.image is not None:
                l, t, r, b = self.delta_box
                self.delta = (l, t, r - l, b - t, jpeg(self.image.crop((l, t, r, b)), self.quality))
            if self.delta is not None:
                x, y, w, h, data = self.delta
                return (x, y, w, h, data, self.mime)
            return None

    def tiles_for(self, codec="jpeg"):
        with self.lock:
            if not self.tile_boxes or self.image is None:
                return None
            eff_codec = "webp" if (codec == "webp" and webp_available()) else "jpeg"
            cached = self.tiles_cache.get(eff_codec)
            if cached is not None:
                return cached
            out = []
            mime = "image/jpeg"
            for l, t, r, b in self.tile_boxes:
                data, mime = encode_image(self.image.crop((l, t, r, b)), self.quality, eff_codec)
                out.append((l, t, r - l, b - t, data))
            result = (out, mime)
            self.tiles_cache[eff_codec] = result
            return result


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

    def encode(self, raw, max_edge, quality, *, lazy_delta=False):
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
        diff_img = None
        if previous is not None and previous.size == small.size:
            # Compute difference directly in C instead of `previous == small`, which allocates two full
            # Python RGB `tobytes()` copies per frame inside PIL.Image.__eq__.
            from PIL import ImageChops
            diff_img = ImageChops.difference(previous, small)
            bbox = diff_img.getbbox()
            if bbox is None:
                self.digest = digest
                return None
        self.previous, self.digest, self.edge = small, digest, max_edge
        frame = {"image": small, "mime": "image/jpeg", "size": small.size}
        if bbox is not None:
            left, top, right, bottom = aligned(bbox, small.size)
            if (right - left) * (bottom - top) <= DELTA_MAX_AREA * small.size[0] * small.size[1]:
                frame["delta_box"] = (left, top, right, bottom)
                if not lazy_delta:
                    frame["delta"] = (left, top, right - left, bottom - top,
                                      jpeg(small.crop((left, top, right, bottom)), quality))
            elif diff_img is not None:
                tiles = compute_dirty_tiles(diff_img, small.size)
                if tiles:
                    frame["tile_boxes"] = tiles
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
        self.counters = {"captures": 0, "unchanged": 0, "frames": 0, "deltas": 0, "tiles": 0, "errors": 0,
                         "threads_started": 0, "bytes_sent": 0, "capture_cpu_ms": 0.0}
        self.last_capture_ms = None
        self._ws_tickets = {}

    def issue_ws_ticket(self):
        """Mint a single-use short-lived ticket for browser WebSocket upgrades (never exposes session bearer)."""
        self.require_available()
        now = time.monotonic()
        ticket = secrets.token_hex(32)
        with self.cond:
            expired = [k for k, exp in self._ws_tickets.items() if exp <= now]
            for k in expired:
                del self._ws_tickets[k]
            while len(self._ws_tickets) >= WS_MAX_TICKETS:
                oldest = next(iter(self._ws_tickets))
                del self._ws_tickets[oldest]
            self._ws_tickets[ticket] = now + WS_TICKET_TTL_S
        return {"ticket": ticket, "ttl_s": int(WS_TICKET_TTL_S)}

    def has_ws_ticket(self, ticket):
        if not isinstance(ticket, str) or len(ticket) != 64:
            return False
        now = time.monotonic()
        with self.cond:
            exp = self._ws_tickets.get(ticket)
        return exp is not None and exp > now

    def consume_ws_ticket(self, ticket):
        if not isinstance(ticket, str) or len(ticket) != 64:
            return False
        now = time.monotonic()
        with self.cond:
            exp = self._ws_tickets.pop(ticket, None)
        return exp is not None and exp > now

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

    def next_frame(self, viewer, *, after=0, edge=960, fps=8, wait_ms=8000, delta=True, tiles=False,
                   codec="jpeg", connected=None):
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
        return self._response(
            frame, after if delta else 0, round((time.monotonic() - started) * 1000),
            tiles=tiles and delta, codec=codec,
        )

    def serve_websocket(self, conn, viewer, *, edge=960, fps=8, delta=True, tiles=True, codec="webp"):
        """Stream ACK-windowed binary ULF1 frames over an upgraded RFC 6455 WebSocket connection."""
        self.validate(viewer, 0, edge, fps, 0)
        last_sent_seq = 0
        acked_seq = 0
        unacked_seqs = deque()
        cur_edge = edge
        cur_fps = fps
        write_timeout_s = 5.0
        read_timeout_s = 1.0

        def _has_buffered_tls():
            pending_fn = getattr(conn, "pending", None)
            if callable(pending_fn):
                try:
                    return pending_fn() > 0
                except OSError:
                    return False
            return False

        try:
            conn.settimeout(write_timeout_s)
            while not self.closed and not self._session_ended():
                # Drain any client ACK / profile / ping / close frames without blocking push.
                # Always inspect SSLSocket.pending() before select() so already-decrypted TLS
                # frames never stall waiting for new wire bytes.
                while True:
                    if not _has_buffered_tls():
                        try:
                            readable = select.select([conn], [], [], 0)[0]
                        except (OSError, ValueError):
                            return
                        if not readable:
                            break
                    try:
                        conn.settimeout(read_timeout_s)
                        opcode, payload = ws_recv_frame(conn)
                    except (EOFError, OSError, ValueError):
                        return
                    finally:
                        try:
                            conn.settimeout(write_timeout_s)
                        except OSError:
                            pass
                    if opcode == 0x08:  # Close
                        try:
                            ws_send_frame(conn, b"", opcode=0x08)
                        except OSError:
                            pass
                        return
                    if opcode == 0x09:  # Ping -> Pong
                        try:
                            ws_send_frame(conn, payload[:125], opcode=0x0A)
                        except OSError:
                            return
                        continue
                    if opcode == 0x01 and payload:  # JSON ACK / profile update
                        try:
                            msg = json.loads(payload.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            continue
                        if isinstance(msg, dict):
                            if isinstance(msg.get("ack"), int) and msg["ack"] >= acked_seq:
                                acked_seq = msg["ack"]
                                while unacked_seqs and unacked_seqs[0] <= acked_seq:
                                    unacked_seqs.popleft()
                            if isinstance(msg.get("edge"), int) and EDGE_LIMITS[0] <= msg["edge"] <= EDGE_LIMITS[1]:
                                if msg["edge"] != cur_edge:
                                    cur_edge = msg["edge"]
                                    last_sent_seq = 0
                                    unacked_seqs.clear()
                            if isinstance(msg.get("fps"), int) and FPS_LIMITS[0] <= msg["fps"] <= FPS_LIMITS[1]:
                                cur_fps = msg["fps"]
                if len(unacked_seqs) >= WS_MAX_IN_FLIGHT:
                    if not _has_buffered_tls():
                        try:
                            select.select([conn], [], [], 0.1)
                        except (OSError, ValueError):
                            return
                    continue
                try:
                    data = self.next_frame(
                        viewer, after=last_sent_seq, edge=cur_edge, fps=cur_fps,
                        wait_ms=1000, delta=delta, tiles=tiles, codec=codec,
                    )
                except CommandError:
                    try:
                        ws_send_frame(conn, b"", opcode=0x08)
                    except OSError:
                        pass
                    return
                if data is None:
                    return
                meta, _ = decode_frame_header(data)
                try:
                    conn.settimeout(write_timeout_s)
                    ws_send_frame(conn, data, opcode=0x02)
                except OSError:
                    return
                if meta.get("kind") in ("key", "delta", "tiles"):
                    last_sent_seq = int(meta.get("seq", last_sent_seq))
                    unacked_seqs.append(last_sent_seq)
        finally:
            try:
                self.leave(viewer)
            except Exception:
                pass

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

    def _response(self, frame, after, waited_ms, *, tiles=False, codec="jpeg"):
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
            d = frame.delta_for(codec) if (frame.base == after and after) else None
            t = frame.tiles_for(codec) if (tiles and d is None and frame.base == after and after) else None
            if d is not None:
                x, y, w, h, payload, mime = d
                meta.update(kind="delta", base=frame.base, x=x, y=y, w=w, h=h, mime=mime)
            elif t is not None:
                tile_items, mime = t
                meta.update(
                    kind="tiles",
                    base=frame.base,
                    mime=mime,
                    tiles=[{"x": x, "y": y, "w": w, "h": h, "len": len(raw)} for x, y, w, h, raw in tile_items],
                )
                payload = b"".join(raw for _, _, _, _, raw in tile_items)
            else:
                payload, mime = frame.key(codec)
                meta.update(kind="key", mime=mime)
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
            encoded = self.encoder.encode(raw, edge, 60 if edge <= 400 else 72, lazy_delta=True)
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
            delta_box = encoded.get("delta_box")
            tile_boxes = encoded.get("tile_boxes")
            has_incremental = delta is not None or delta_box is not None or bool(tile_boxes)
            self.frame = Frame(
                self.seq, previous.seq if previous is not None and has_incremental else 0,
                image=encoded.get("image"), key_bytes=encoded.get("key_bytes"), mime=encoded["mime"],
                size=encoded.get("size"), delta=delta, delta_box=delta_box,
                tile_boxes=tile_boxes, captured=started, capture_ms=round(capture_s * 1000, 1),
                quality=60 if edge <= 400 else 72,
            )
            self.counters["frames"] += 1
            if delta is not None or delta_box is not None:
                self.counters["deltas"] += 1
            if tile_boxes:
                self.counters["tiles"] += 1
            self.published.append(time.monotonic())
            self.cond.notify_all()
        return interval, True
