"""Adversarial live-view tests: churn, caps, lock races, socket drops, takeover races, tokens and leaks.

Every test runs a real `Session` HTTP server on 127.0.0.1 with a fake backend, so the transport, handler, slots and
capture lifecycle are exercised exactly as in production without a display or a device. Standard library only.
"""

import contextlib
import gc
import hashlib
import base64
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest import mock
import zipfile
import zlib

import device_isolation
import live
from live import FRAME_TYPE, LiveStream, decode_frame
import session
from session import Session

ROOT = Path(__file__).resolve().parents[1]
TOKEN_A = "a" * 64
TOKEN_B = "b" * 64


def png(width, height, rgb=(0, 0, 0)):
    """A valid RGB PNG built with zlib, so these tests do not need Pillow."""
    raw = (b"\x00" + bytes(rgb) * width) * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 1))
            + chunk(b"IEND", b""))


class FakeDevice:
    """A backend and driver with a controllable capture duration, reused across tests."""

    live_policy = {"exclusive": True, "min_interval": 0.01, "duty": 1.0, "quiet": 0.0}

    def __init__(self, capture_s=0.0, size=(64, 48)):
        self.capture_s = capture_s
        self.size = size
        self.color = [10, 20, 30]
        self.captures = 0
        self.calls = []
        self.overlap = 0
        self.live_policy = dict(type(self).live_policy)
        self.busy = threading.Lock()

    def capabilities(self):
        return ["pointer.click", "text.insert", "tree.snapshot"]

    def execute(self, command, params):
        if not self.busy.acquire(blocking=False):
            self.overlap += 1
        else:
            self.busy.release()
        self.calls.append((command, params))
        if command == "tree.snapshot":
            return {"nodes": []}
        return {"applied": True}

    def capture(self):
        with self.busy:
            self.captures += 1
            if self.capture_s:
                time.sleep(self.capture_s)
            return png(*self.size, self.color)

    def pointer(self, kind, points, seconds):
        self.calls.append((kind, points))

    def type_text(self, text):
        self.calls.append(("type", text))


class FakeSession:
    """The attributes LiveStream reads from a session (engine-level tests)."""

    def __init__(self, backend, *, exclusive_lock=True):
        self.backend = backend
        self.lock = threading.Lock() if exclusive_lock else None
        self.size = backend.size
        self.command_activity = 0.0
        self.automation = None
        self.deadline = float("inf")


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def viewer_pending(stream, name):
    """Whether `name` still has a request in flight, read under the stream's condition."""
    with stream.cond:
        state = stream.viewers.get(name)
        return bool(state is not None and state.pending)


def capture_threads():
    return [thread for thread in threading.enumerate()
            if thread.name == "uita-live-capture" and thread.is_alive()]


def open_fds():
    """Linux keeps open descriptors visible as /proc/self/fd; other platforms skip this check."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def leaked_bytes():
    gc.collect()
    return tracemalloc.get_traced_memory()[0]


class ServerCase(unittest.TestCase):
    """Start real Session servers with a fake backend and talk to them over loopback."""

    token = TOKEN_A

    def start(self, *, max_viewers=4, device=None, token=None, live_unsupported=None, cpu_percent=50):
        device = device or FakeDevice()
        if live_unsupported is not None:
            device.live_unsupported = live_unsupported
        token = token or self.token
        server = Session(hashlib.sha256(token.encode()).hexdigest(), device, "fake", device,
                         live={"max_viewers": max_viewers, "cpu_percent": cpu_percent})
        server.size = device.size
        server.deadline = time.monotonic() + 300
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def close():
            server.live.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=15)

        self.addCleanup(close)
        return server, device

    def request(self, server, method, path, token=None, body=None, *, raw=False, timeout=20):
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
        try:
            connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            status = response.status
            data = response.read()
        finally:
            connection.close()
        if raw:
            return status, data
        try:
            return status, json.loads(data)
        except ValueError:
            return status, {"raw": data.decode("utf-8", "replace")}

    def frame(self, server, viewer, *, after=0, wait=0, delta=False):
        query = f"viewer={viewer}&after={after}&edge=640&fps=8&wait={wait}&delta={'1' if delta else '0'}"
        status, data = self.request(server, "GET", "/v2/live/frame?" + query, self.token, raw=True)
        return status, (decode_frame(data) if status == 200 else data)

    def leave(self, server, viewer):
        return self.request(server, "POST", "/v2/live/leave", self.token, {"viewer": viewer})

    def action(self, server, request_id):
        return self.request(server, "POST", "/v2/action", self.token, {
            "request_id": request_id, "command": "pointer.click", "params": {"x": 3, "y": 4},
        })

    def raw_waiting_socket(self, server, viewer, after=0, wait=10000, edge=640, fps=8):
        connection = socket.create_connection(("127.0.0.1", server.server_port), timeout=10)
        self.addCleanup(connection.close)
        connection.sendall((f"GET /v2/live/frame?viewer={viewer}&after={after}&edge={edge}&fps={fps}"
                            f"&wait={wait}&delta=0 HTTP/1.1\r\n"
                            f"Host: 127.0.0.1\r\nAuthorization: Bearer {self.token}\r\n\r\n").encode())
        return connection


class ChurnTests(ServerCase):
    def test_one_hundred_fifty_connect_disconnect_cycles_leave_no_trace(self):
        server, device = self.start(max_viewers=8)
        stream = server.live
        baseline_threads = threading.active_count()
        baseline_fds = open_fds()
        status, (prime, _) = self.frame(server, "prime-0001", wait=2000)
        self.assertEqual((status, prime["kind"]), (200, "key"))

        cycles, measured = 150, {}
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        with mock.patch.object(live, "IDLE_LINGER_S", 0.25), \
                mock.patch.object(live, "VIEWER_TTL_S", 0.4):
            for index in range(1, cycles + 1):
                name = f"cycle-{index:05d}"
                if index % 3 == 0:
                    # Abrupt: the socket closes while the handler waits, then the same viewer reconnects.
                    connection = self.raw_waiting_socket(server, name, after=prime["seq"], wait=10000)
                    self.assertTrue(wait_until(lambda: viewer_pending(stream, name), 5))
                    connection.close()
                    self.assertEqual(self.frame(server, name, wait=0)[0], 200)
                    self.assertEqual(self.leave(server, name)[0], 200)
                elif index % 3 == 1:
                    # Rapid reconnect without a leave in between; the newer request supersedes the older one.
                    self.assertEqual(self.frame(server, name, wait=0)[0], 200)
                    self.assertEqual(self.frame(server, name, wait=0)[0], 200)
                    self.assertEqual(self.leave(server, name)[0], 200)
                else:
                    self.assertEqual(self.frame(server, name, wait=0)[0], 200)
                    self.assertEqual(self.leave(server, name)[0], 200)
                if index in (50, cycles):
                    measured[index] = leaked_bytes()

            self.assertTrue(wait_until(lambda: stream.status_report()["viewers"] == 0, 5))
            self.assertTrue(wait_until(lambda: stream.thread is None, 6))
            self.assertTrue(wait_until(lambda: not capture_threads(), 6))

        report = stream.status_report()
        self.assertFalse(report["capturing"])
        self.assertEqual(report["viewers"], 0)
        self.assertLessEqual(report["threads_started"], cycles + 10)
        self.assertIsNone(stream.frame)
        self.assertIsNone(stream.encoder.previous)
        # Live threads must return to the pre-test baseline (at most one handler still closing).
        self.assertTrue(wait_until(lambda: threading.active_count() <= baseline_threads + 2, 5))
        self.assertLessEqual(measured[cycles] - measured[50], 2 * 1024 * 1024)
        if baseline_fds is not None:
            self.assertTrue(wait_until(lambda: (open_fds() or 0) <= baseline_fds + 12, 5),
                            f"file descriptors grew from {baseline_fds} to {open_fds()}")
        self.assertGreaterEqual(device.captures, 1)


class ViewerCapTests(ServerCase):
    def stalled_writes(self):
        released = threading.Event()
        write_reply = session.Handler.reply

        def stalled_reply(handler, code, payload, content_type="application/json", **options):
            if content_type == FRAME_TYPE and "viewer=slow-" in handler.path and not released.is_set():
                released.wait(30)
                handler.close_connection = True
                return None
            return write_reply(handler, code, payload, content_type, **options)

        patcher = mock.patch.object(session.Handler, "reply", stalled_reply)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(released.set)
        return released

    def test_caps_saturation_and_command_priority(self):
        for count in (4, 8):
            with self.subTest(max_viewers=count):
                server, device = self.start(max_viewers=count, device=FakeDevice(capture_s=0.002))
                stream = server.live
                admitted = [f"viewer-{index:04d}" for index in range(count)]
                for viewer in admitted:
                    status, (meta, _) = self.frame(server, viewer, wait=2000)
                    self.assertEqual((status, meta["kind"]), (200, "key"), viewer)
                status, body = self.frame(server, "viewer-full")
                self.assertEqual(status, 429)
                self.assertEqual(json.loads(body)["error"]["code"], "live_viewers_full")
                for viewer in admitted[::-1]:
                    self.assertEqual(self.leave(server, viewer)[0], 200)
                self.assertTrue(wait_until(lambda: stream.status_report()["viewers"] == 0, 5))

                released = self.stalled_writes()
                slow = []
                try:
                    for index in range(count):
                        for _ in range(2):
                            slow.append(self.raw_waiting_socket(server, f"slow-{index:04d}", wait=3000))
                    self.assertTrue(wait_until(lambda: stream.slots._value == 0, 10))
                    status, body = self.frame(server, "viewer-more")
                    self.assertEqual(status, 429)
                    self.assertEqual(json.loads(body)["error"]["code"], "live_viewers_full")
                    self.assertTrue(wait_until(lambda: len(stream.viewers) == count, 5))

                    outcomes = []
                    failures = []
                    lock = threading.Lock()

                    def record(outcome):
                        with lock:
                            outcomes.append(outcome)

                    def reads():
                        for index in range(12):
                            status, body = self.request(server, "GET", "/v2/live/status", self.token)
                            record(("read", status, body))
                            if status != 200:
                                with lock:
                                    failures.append(("read", status, body))

                    def writes():
                        for index in range(12):
                            status, body = self.action(server, f"burst-{count}-{threading.get_ident()}-{index}")
                            record(("write", status, body))
                            if status != 200:
                                with lock:
                                    failures.append(("write", status, body))

                    threads = [threading.Thread(target=reads) for _ in range(3)]
                    threads += [threading.Thread(target=writes) for _ in range(3)]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(timeout=20)
                    self.assertFalse([thread for thread in threads if thread.is_alive()])
                    self.assertEqual(failures, [])
                    for kind, status, body in outcomes:
                        self.assertEqual(status, 200)
                        error = body.get("error") if isinstance(body, dict) else None
                        if isinstance(error, dict):
                            self.assertNotEqual(error.get("code"), "session_busy")
                    self.assertFalse(server.lock.locked())
                    self.assertFalse(stream.holding)
                    self.assertEqual(len([call for call in device.calls if call[0] == "pointer.click"]), 36)
                finally:
                    released.set()
                    for connection in slow:
                        connection.close()
                self.assertTrue(wait_until(lambda: stream.slots._value == count * 2, 30))
                self.assertEqual(stream.status_report()["waiting"], 0)


class LockRaceTests(ServerCase):
    def test_command_lock_churn_never_deadlocks_or_releases_twice(self):
        server, _device = self.start(device=FakeDevice(capture_s=0.002))
        stream = server.live
        stop = threading.Event()
        errors = []

        def watch():
            after = 0
            while not stop.is_set():
                try:
                    meta, _ = decode_frame(stream.next_frame("race-viewer", after=after, wait_ms=250))
                    after = meta["seq"]
                except Exception as error:  # noqa: BLE001 - the assertion records any surfaced failure
                    errors.append(error)
                    return

        viewer = threading.Thread(target=watch, daemon=True)
        viewer.start()
        self.addCleanup(viewer.join, 10)
        self.addCleanup(stop.set)
        acquired = []

        def churn():
            for _ in range(40):
                try:
                    if server.acquire_command_lock():
                        acquired.append(1)
                        # Hold it briefly so the capture thread has to yield, then release exactly once.
                        time.sleep(0.001)
                        server.release_command_lock()
                except Exception as error:  # noqa: BLE001 - includes RuntimeError: release unlocked lock
                    errors.append(error)
                    return

        workers = [threading.Thread(target=churn, daemon=True) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=20)
        self.assertFalse([worker for worker in workers if worker.is_alive()], "command-lock churn deadlocked")
        self.assertEqual(errors, [])
        self.assertGreater(len(acquired), 0)
        stop.set()
        viewer.join(timeout=10)
        with mock.patch.object(live, "IDLE_LINGER_S", 0.2):
            self.assertTrue(wait_until(lambda: stream.thread is None, 6))
        self.assertFalse(server.lock.locked())
        self.assertFalse(stream.holding)
        self.assertEqual(stream.yield_requests, 0)
        self.assertFalse(capture_threads())


class AbruptDropTests(ServerCase):
    def test_abrupt_socket_close_releases_slot_and_expires_the_viewer(self):
        server, _device = self.start()
        stream = server.live
        status, (prime, _) = self.frame(server, "prime-0001", wait=2000)
        self.assertEqual((status, prime["kind"]), (200, "key"))
        sent_before = stream.counters["bytes_sent"]

        with mock.patch.object(live, "VIEWER_TTL_S", 0.4):
            connection = self.raw_waiting_socket(server, "abrupt-0001", after=prime["seq"], wait=10000)
            self.assertTrue(wait_until(lambda: "abrupt-0001" in stream.viewers, 5))
            self.assertTrue(wait_until(lambda: stream.status_report()["waiting"] == 1, 5))
            connection.close()
            self.assertTrue(wait_until(lambda: stream.status_report()["waiting"] == 0, 5), "the wait was not released")
            self.assertTrue(wait_until(lambda: stream.slots._value == stream.max_viewers * 2, 5),
                            "the request slot leaked")
            # No frame was written for the vanished viewer.
            self.assertEqual(stream.counters["bytes_sent"], sent_before)
            # The viewer slot itself expires after the short TTL, without a leave.
            self.assertTrue(wait_until(lambda: stream.status_report()["viewers"] == 0, 5))
            self.assertNotIn("abrupt-0001", stream.viewers)
        # The engine still serves a fresh viewer afterwards.
        self.assertEqual(self.frame(server, "fresh-0001", wait=2000)[0], 200)


class TakeoverRaceTests(ServerCase):
    def test_stale_and_live_frames_across_takeover_boundaries(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"UITA_STATE_DIR": state}):
            server, device = self.start()
            status, (before, _) = self.frame(server, "stale-0001", wait=2000)
            self.assertEqual((status, before["kind"], before["takeover"]), (200, "key", False))
            hold = self.request(server, "POST", "/v1/takeover/start", self.token,
                                {"reason": "torture", "ttl_ms": 60000})[1]
            self.assertTrue(hold["hold_id"])
            status, (current, _) = self.frame(server, "stale-0001", after=before["seq"], wait=0)
            self.assertEqual((status, current["takeover"]), (200, True))
            click = {"action": "click", "x": 5, "y": 6}
            status, body = self.request(server, "POST", "/v2/live/input", self.token, {**click, "hold_id": "wrong"})
            self.assertEqual((status, body["error"]["code"]), (423, "takeover_required"))
            status, body = self.request(server, "POST", "/v2/live/input", self.token,
                                        {**click, "hold_id": hold["hold_id"]})
            self.assertEqual((status, body["command"]), (200, "pointer.click"))
            self.assertIn(("pointer.click", {"x": 5, "y": 6}), device.calls)
            self.assertEqual(self.request(server, "POST", "/v1/takeover/release", self.token,
                                          {"hold_id": hold["hold_id"]})[0], 200)
            status, body = self.request(server, "POST", "/v2/live/input", self.token,
                                        {**click, "hold_id": hold["hold_id"]})
            self.assertEqual(status, 423)
            self.assertIn(body["error"]["code"], ("takeover_required", "takeover_expired"))
            status, (after, _) = self.frame(server, "stale-0001", wait=0)
            self.assertEqual((status, after["takeover"]), (200, False))

            # A hold that ended in the store while the session still remembered it reports takeover_expired.
            hold = self.request(server, "POST", "/v1/takeover/start", self.token,
                                {"reason": "expiry", "ttl_ms": 60000})[1]
            future = int(time.time() * 1000) + 120000
            with mock.patch.object(device_isolation, "_now_ms", return_value=future):
                status, body = self.request(server, "POST", "/v2/live/input", self.token,
                                            {**click, "hold_id": hold["hold_id"]})
            self.assertEqual((status, body["error"]["code"]), (423, "takeover_expired"))

    def test_frames_stay_served_while_takeover_changes_under_a_watcher(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"UITA_STATE_DIR": state}):
            server, device = self.start()
            stop = threading.Event()
            results = []

            def watch():
                after = 0
                while not stop.is_set():
                    status, (meta, _) = self.frame(server, "watch-0001", after=after, wait=1000)
                    results.append((status, meta.get("kind") if isinstance(meta, dict) else None,
                                    meta.get("takeover") if isinstance(meta, dict) else None))
                    if isinstance(meta, dict):
                        after = meta["seq"]

            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
            self.addCleanup(watcher.join, 10)
            self.addCleanup(stop.set)
            try:
                for _ in range(3):
                    hold = self.request(server, "POST", "/v1/takeover/start", self.token,
                                        {"reason": "race", "ttl_ms": 60000})[1]
                    self.request(server, "POST", "/v2/live/input", self.token,
                                 {"action": "click", "x": 1, "y": 2, "hold_id": hold["hold_id"]})
                    self.request(server, "POST", "/v1/takeover/release", self.token, {"hold_id": hold["hold_id"]})
                    time.sleep(0.02)
            finally:
                stop.set()
                watcher.join(timeout=10)
            self.assertTrue(results)
            self.assertTrue(all(status == 200 for status, _, _ in results), results)
            self.assertEqual(device.overlap, 0)


class ExcludedBackendTests(ServerCase):
    def test_remote_physical_ios_rejects_fifty_concurrent_live_requests(self):
        from ios_physical_driver import RemotePhysicalIosDriver
        server, device = self.start(live_unsupported=RemotePhysicalIosDriver.live_unsupported)
        stream = server.live
        outcomes = []
        lock = threading.Lock()

        def burst(index):
            for step in range(5):
                choice = (index + step) % 3
                if choice == 0:
                    status, data = self.request(server, "GET", "/v2/live/frame?viewer=ios-viewer&wait=2000",
                                                self.token, raw=True)
                    code = json.loads(data)["error"]["code"] if status != 200 else "ok"
                elif choice == 1:
                    status, body = self.request(server, "GET", "/v2/live/overlay", self.token)
                    code = body["error"]["code"] if status != 200 else "ok"
                else:
                    status, body = self.request(server, "POST", "/v2/live/input", self.token,
                                                {"hold_id": "x" * 16, "action": "click", "x": 1, "y": 1})
                    code = body["error"]["code"] if status != 200 else "ok"
                with lock:
                    outcomes.append((status, code))

        workers = [threading.Thread(target=burst, args=(index,)) for index in range(10)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=20)
        self.assertEqual(len(outcomes), 50)
        self.assertEqual(set(status for status, _ in outcomes), {422})
        self.assertEqual(set(code for _, code in outcomes), {"unsupported_command"})
        self.assertEqual(stream.counters["threads_started"], 0)
        self.assertIsNone(stream.thread)
        self.assertEqual(stream.viewers, {})
        self.assertEqual(device.captures, 0)
        status, body = self.request(server, "GET", "/v2/capabilities", self.token)
        self.assertEqual((status, body["live"]["enabled"], body["live"]["supported"]), (200, False, False))
        self.assertIn("remote physical iOS", body["live"]["reason"])
        status, health = self.request(server, "GET", "/v1/health", self.token)
        self.assertEqual((status, health["live_viewers"]), (200, 0))


class LifecycleTests(unittest.TestCase):
    def stream(self, device=None, **options):
        device = device or FakeDevice()
        options.setdefault("cpu_percent", 50)
        fake = FakeSession(device)
        stream = LiveStream(fake, **options)
        self.addCleanup(stream.close)
        return fake, device, stream

    def test_a_session_that_ended_recovers_after_the_deadline_is_extended(self):
        fake, device, stream = self.stream()
        fake.deadline = time.monotonic() + 60
        meta, _ = decode_frame(stream.next_frame("ended-0001", wait_ms=3000))
        self.assertEqual((meta["kind"], meta["status"]), ("key", "ok"))
        after = meta["seq"]
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                stream.next_frame("ended-0001", after=after, wait_ms=1000)

        waiter = threading.Thread(target=watch, daemon=True)
        waiter.start()
        self.addCleanup(waiter.join, 5)
        self.addCleanup(stop.set)
        self.assertTrue(wait_until(lambda: stream.status_report()["waiting"] >= 1, 5))
        fake.deadline = time.monotonic() - 1
        self.assertTrue(wait_until(lambda: stream.status_report()["status"] == "session_ended", 5))
        self.assertTrue(wait_until(lambda: stream.thread is None, 5))
        stop.set()
        waiter.join(timeout=5)
        started = stream.counters["threads_started"]
        # The ended state is reported, but nothing is sticky: no thread runs while the deadline has passed.
        meta, _ = decode_frame(stream.next_frame("ended-0001", wait_ms=500))
        self.assertEqual((meta["kind"], meta["status"]), ("idle", "session_ended"))
        self.assertEqual(stream.counters["threads_started"], started)
        self.assertIsNone(stream.thread)
        # Extending the deadline restarts capture on the next request.
        fake.deadline = time.monotonic() + 60
        meta, image = decode_frame(stream.next_frame("ended-0001", wait_ms=3000))
        self.assertEqual((meta["kind"], meta["status"]), ("key", "ok"))
        self.assertTrue(image.startswith(b"\x89PNG") or image.startswith(b"\xff\xd8\xff"))
        self.assertIsNotNone(stream.thread)
        self.assertEqual(stream.counters["threads_started"], started + 1)
        self.assertGreaterEqual(device.captures, 2)

    def test_close_while_a_slow_capture_is_in_flight_waits_and_leaves_no_thread(self):
        fake, device, stream = self.stream(FakeDevice(capture_s=0.5))
        waiter = []
        requester = threading.Thread(
            target=lambda: waiter.append(stream.next_frame("close-0001", wait_ms=3000)), daemon=True)
        requester.start()
        self.assertTrue(wait_until(lambda: stream.holding, 5), "the capture never took the session lock")
        started = time.monotonic()
        stream.close()
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.2)
        self.assertLess(elapsed, 5)
        requester.join(timeout=10)
        self.assertIsNone(stream.thread)
        self.assertFalse(capture_threads())
        self.assertIsNone(stream.frame)
        self.assertIsNone(stream.encoder.previous)
        self.assertFalse(fake.lock.locked())
        started_threads = stream.counters["threads_started"]
        meta, payload = decode_frame(stream.next_frame("close-0001", wait_ms=500))
        self.assertEqual((meta["kind"], payload), ("idle", b""))
        self.assertEqual(stream.counters["threads_started"], started_threads)
        self.assertGreaterEqual(device.captures, 1)


class TokenIsolationTests(ServerCase):
    def test_cross_seat_and_query_string_tokens_are_rejected_without_logging(self):
        alpha, alpha_device = self.start(token=TOKEN_A)
        beta, beta_device = self.start(token=TOKEN_B)
        self.assertNotEqual(alpha.server_port, beta.server_port)
        output = io.StringIO()
        with contextlib.redirect_stderr(output), contextlib.redirect_stdout(output):
            pairs = ((alpha, TOKEN_B), (beta, TOKEN_A))
            for server, foreign in pairs:
                for method, path, body in (("GET", "/v2/live/frame?viewer=viewer-0001&wait=0", None),
                                           ("GET", "/v2/live/status", None),
                                           ("POST", "/v2/live/input", {"action": "click", "x": 1, "y": 2})):
                    status, data = self.request(server, method, path, foreign, body, raw=True)
                    self.assertEqual(status, 401, (method, path))
                    self.assertNotIn(foreign.encode(), data)
            for server, own in ((alpha, TOKEN_A), (beta, TOKEN_B)):
                for name in ("token", "access_token", "authorization", "access"):
                    status, data = self.request(
                        server, "GET", f"/v2/live/frame?viewer=viewer-0001&wait=0&{name}={own}", raw=True)
                    self.assertEqual(status, 401, name)
                    self.assertNotIn(own.encode(), data)
                status, body = self.request(server, "GET", "/v2/live/frame?viewer=viewer-0001&wait=2000", own, raw=True)
                self.assertEqual(status, 200)
        log = output.getvalue()
        for token in (TOKEN_A, TOKEN_B):
            self.assertNotIn(token, log)
        self.assertNotIn("Authorization", log)
        self.assertEqual((alpha_device.captures > 0, beta_device.captures > 0), (True, True))
        for server in (alpha, beta):
            self.assertNotIn(TOKEN_A, json.dumps(server.live.status_report()))
            self.assertNotIn(TOKEN_B, json.dumps(server.live.status_report()))


class ScannerTests(unittest.TestCase):
    def run_scanner(self, *arguments):
        command = [sys.executable, str(ROOT / "verification" / "scan_logs_for_tokens.py"), *map(str, arguments)]
        return subprocess.run(command, capture_output=True, text=True, timeout=60)

    def test_the_scanner_finds_raw_encoded_archived_and_digest_leaks(self):
        token = secrets.token_hex(32)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            token_file = root / "token"
            token_file.write_text(token, encoding="utf-8")
            clean = root / "clean.log"
            clean.write_text("session started; viewers 0; status ok\n", encoding="utf-8")
            digest = hashlib.sha256(token.encode()).hexdigest()
            digest_log = root / "digest.log"
            digest_log.write_text(f"token-sha256 {digest}\n", encoding="utf-8")

            result = self.run_scanner(root, "--token-file", token_file, "--digest-ok")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn(token, result.stdout + result.stderr)
            self.assertIn("clean", result.stdout)

            result = self.run_scanner(root, "--token-file", token_file)
            self.assertEqual(result.returncode, 1)
            self.assertIn(digest_log.name, result.stdout)
            self.assertNotIn(token, result.stdout + result.stderr)

            digest_log.unlink()
            (root / "raw.log").write_text(f"Authorization: Bearer {token}\n", encoding="utf-8")
            result = self.run_scanner(root, "--token-file", token_file, "--digest-ok")
            self.assertEqual(result.returncode, 1)
            self.assertIn("raw.log", result.stdout)
            self.assertNotIn(token, result.stdout + result.stderr)
            (root / "raw.log").unlink()

            encoded = base64_text(token)
            (root / "encoded.log").write_text(f"header={encoded}\n", encoding="utf-8")
            result = self.run_scanner(root, "--token-file", token_file, "--digest-ok")
            self.assertEqual(result.returncode, 1)
            self.assertIn("encoded.log", result.stdout)
            self.assertNotIn(token, result.stdout + result.stderr)
            (root / "encoded.log").unlink()

            with zipfile.ZipFile(root / "archive.zip", "w") as archive:
                archive.writestr("nested/session.log", f"Bearer {token}")
            result = self.run_scanner(root, "--token-file", token_file, "--digest-ok")
            self.assertEqual(result.returncode, 1)
            self.assertIn("archive.zip", result.stdout)
            self.assertNotIn(token, result.stdout + result.stderr)

            bad = root / "bad-token"
            bad.write_text("not-a-token")
            result = self.run_scanner(clean, "--token-file", bad)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("not-a-token", result.stdout + result.stderr)


def base64_text(token):
    return base64.b64encode(token.encode("ascii")).decode("ascii")


if __name__ == "__main__":
    unittest.main()
