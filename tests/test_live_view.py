"""Live screen view: demand-driven capture, viewer bounds, automation priority, takeover input and relays.

These tests use only the standard library. Paths that need Pillow are skipped when it is not installed.
"""

import hashlib
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock
import zlib

import live
from live import FRAME_TYPE, FrameEncoder, LiveStream, decode_frame, encode_frame
from agent import Client, ClientError
from contract import CommandError
import session
from session import Session, live_settings

try:
    import PIL  # noqa: F401
    HAS_PILLOW = True
except ImportError:
    HAS_PILLOW = False


def png(width, height, rgb=(0, 0, 0), noise=False):
    """A valid RGB PNG built with zlib, so tests do not need Pillow."""
    if noise:
        raw = b"".join(b"\x00" + os.urandom(width * 3) for _ in range(height))
    else:
        raw = (b"\x00" + bytes(rgb) * width) * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 1))
            + chunk(b"IEND", b""))


class FakeDevice:
    """A backend and driver whose screen capture can be slow and must not overlap commands."""

    live_policy = {"exclusive": True, "min_interval": 0.01, "duty": 1.0, "quiet": 0.0}

    def __init__(self, capture_s=0.0, size=(64, 48)):
        self.capture_s = capture_s
        self.size = size
        self.color = [10, 20, 30]
        self.image = None
        self.captures = 0
        self.calls = []
        self.overlap = 0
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
            return self.image if self.image is not None else png(*self.size, self.color)

    def pointer(self, kind, points, seconds):
        self.calls.append((kind, points))

    def type_text(self, text):
        self.calls.append(("type", text))


class FakeSession:
    """The attributes LiveStream reads from a session."""

    def __init__(self, backend, *, exclusive_lock=True):
        self.backend = backend
        self.lock = threading.Lock() if exclusive_lock else None
        self.size = backend.size
        self.command_activity = 0.0
        self.automation = None


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class EngineTests(unittest.TestCase):
    def stream(self, device=None, **options):
        device = device or FakeDevice()
        options.setdefault("cpu_percent", 50)
        stream = LiveStream(FakeSession(device), **options)
        self.addCleanup(stream.close)
        return device, stream

    def test_nothing_runs_before_the_first_viewer(self):
        device, stream = self.stream()
        time.sleep(0.3)
        report = stream.status_report()
        self.assertIsNone(stream.thread)
        self.assertEqual(device.captures, 0)
        self.assertEqual((report["capturing"], report["viewers"], report["threads_started"]), (False, 0, 0))
        self.assertFalse([t for t in threading.enumerate() if t.name == "uita-live-capture" and getattr(
            t, "_target", None) == stream._run])

    def test_capture_stops_and_memory_is_released_after_the_last_viewer(self):
        device, stream = self.stream()
        with mock.patch.object(live, "IDLE_LINGER_S", 0.2):
            meta, image = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
            self.assertEqual(meta["kind"], "key")
            self.assertTrue(image.startswith(b"\x89PNG") or image.startswith(b"\xff\xd8\xff"))
            thread = stream.thread
            self.assertIsNotNone(thread)
            stream.leave("viewer-one")
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        self.assertIsNone(stream.thread)
        self.assertIsNone(stream.frame)
        self.assertIsNone(stream.encoder.previous)
        captured = device.captures
        time.sleep(0.3)
        self.assertEqual(device.captures, captured)
        self.assertEqual(stream.status_report()["viewers"], 0)

    def test_a_viewer_that_stops_polling_ends_capture_without_leave(self):
        device, stream = self.stream()
        with mock.patch.object(live, "IDLE_LINGER_S", 0.2):
            stream.next_frame("viewer-one", wait_ms=3000)
            thread = stream.thread
            thread.join(timeout=3)
            self.assertFalse(thread.is_alive())
        captured = device.captures
        time.sleep(0.3)
        self.assertEqual(device.captures, captured)

    def test_a_vanished_viewer_stops_counting_without_a_frame_request(self):
        # /v1/health reads viewer_count(); it must expire viewers itself, not wait for the next frame request.
        _, stream = self.stream()
        stream.next_frame("viewer-one", wait_ms=0)
        self.assertEqual(stream.viewer_count(), 1)
        # A negative TTL expires every idle viewer at once, so the test never depends on Windows' 15.6 ms clock.
        with mock.patch.object(live, "VIEWER_TTL_S", -1.0):
            self.assertEqual(stream.viewer_count(), 0)

    def test_unchanged_screens_are_not_resent(self):
        device, stream = self.stream()
        meta, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
        idle, payload = decode_frame(stream.next_frame("viewer-one", after=meta["seq"], wait_ms=400))
        self.assertEqual((idle["kind"], idle["seq"], payload), ("idle", meta["seq"], b""))
        self.assertGreater(stream.status_report()["unchanged"], 0)
        device.color = [200, 10, 10]
        changed, _ = decode_frame(stream.next_frame("viewer-one", after=meta["seq"], wait_ms=3000))
        self.assertEqual(changed["seq"], meta["seq"] + 1)

    def test_viewer_cap_and_leave(self):
        _, stream = self.stream(max_viewers=1)
        stream.next_frame("viewer-one", wait_ms=0)
        with self.assertRaises(CommandError) as full:
            stream.next_frame("viewer-two", wait_ms=0)
        self.assertEqual((full.exception.status, full.exception.code), (429, "live_viewers_full"))
        self.assertEqual(stream.leave("viewer-one"), {"ok": True, "left": True})
        stream.next_frame("viewer-two", wait_ms=0)

    def test_request_slots_bound_waiting_and_slow_responses(self):
        _, stream = self.stream(max_viewers=2)
        held = [stream.slot() for _ in range(4)]
        for context in held:
            context.__enter__()
        with self.assertRaises(CommandError) as full:
            with stream.slot():
                pass
        self.assertEqual(full.exception.status, 429)
        for context in held:
            context.__exit__(None, None, None)
        with stream.slot():
            pass

    def test_a_newer_request_replaces_the_older_one_from_the_same_viewer(self):
        _, stream = self.stream()
        first, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
        results = []
        waiter = threading.Thread(target=lambda: results.append(
            stream.next_frame("viewer-one", after=first["seq"], wait_ms=5000)))
        started = time.monotonic()
        waiter.start()
        self.assertTrue(wait_until(lambda: stream.status_report()["waiting"] == 1))
        stream.next_frame("viewer-one", after=first["seq"], wait_ms=0)
        waiter.join(timeout=3)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(decode_frame(results[0])[0]["kind"], "idle")

    def test_a_disconnected_viewer_stops_waiting(self):
        _, stream = self.stream()
        first, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
        connected = [True]
        results = []
        waiter = threading.Thread(target=lambda: results.append(
            stream.next_frame("viewer-one", after=first["seq"], wait_ms=8000, connected=lambda: connected[0])))
        waiter.start()
        self.assertTrue(wait_until(lambda: stream.status_report()["waiting"] == 1))
        connected[0] = False
        waiter.join(timeout=2)
        self.assertEqual(results, [None])
        self.assertEqual(stream.status_report()["waiting"], 0)

    def test_memory_stays_bounded_while_frames_change_quickly(self):
        device, stream = self.stream()
        seq = 0
        for step in range(40):
            device.color = [step * 5 % 256, 0, 0]
            meta, _ = decode_frame(stream.next_frame("viewer-one", after=seq, wait_ms=3000, delta=False))
            seq = meta["seq"]
        self.assertGreaterEqual(seq, 30)
        self.assertLessEqual(len(stream.published), stream.published.maxlen)
        self.assertIsInstance(stream.frame, live.Frame)

    def test_invalid_requests_are_rejected(self):
        _, stream = self.stream()
        for viewer, after, edge, fps, wait in (("short", 0, 960, 8, 0), ("viewer-one", -1, 960, 8, 0),
                                               ("viewer-one", 0, 10, 8, 0), ("viewer-one", 0, 960, 99, 0),
                                               ("viewer-one", 0, 960, 8, 60000), ("bad viewer!", 0, 960, 8, 0)):
            with self.assertRaises(CommandError):
                stream.next_frame(viewer, after=after, edge=edge, fps=fps, wait_ms=wait)
        with self.assertRaises(CommandError):
            stream.leave("../../etc")
        with self.assertRaises(ValueError):
            LiveStream(FakeSession(FakeDevice()), max_viewers=9)
        with self.assertRaises(ValueError):
            LiveStream(FakeSession(FakeDevice()), cpu_percent=0)

    def test_disabled_stream_rejects_viewers(self):
        _, stream = self.stream(enabled=False)
        with self.assertRaises(CommandError) as disabled:
            with stream.slot():
                pass
        self.assertEqual(disabled.exception.status, 404)

    def test_capture_errors_back_off_without_recovery(self):
        device, stream = self.stream()
        device.recover = mock.Mock()
        device.capture = mock.Mock(side_effect=OSError("link lost"))
        meta, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=700))
        self.assertEqual((meta["kind"], meta["status"]), ("idle", "capture_failed"))
        self.assertLessEqual(device.capture.call_count, 3)
        device.recover.assert_not_called()

    def test_a_failing_live_hook_falls_back_to_the_screenshot(self):
        device, stream = self.stream()
        device.live_capture = mock.Mock(side_effect=NotImplementedError)
        meta, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
        self.assertEqual(meta["kind"], "key")
        self.assertTrue(stream.hook_disabled)
        self.assertEqual(device.captures, 1)

    def test_a_command_waits_for_a_frame_capture_instead_of_reporting_busy(self):
        device, stream = self.stream(FakeDevice(capture_s=0.3))
        lock = stream.session.lock
        waiter = threading.Thread(target=lambda: stream.next_frame("viewer-one", wait_ms=3000))
        waiter.start()
        self.assertTrue(wait_until(lambda: stream.holding))
        self.assertFalse(lock.acquire(blocking=False))
        started = time.monotonic()
        self.assertTrue(stream.acquire_for_command(lock))
        try:
            self.assertLess(time.monotonic() - started, 1.5)
            # While the command holds the lock, the capture thread does not take it again.
            time.sleep(0.2)
            self.assertFalse(stream.holding)
        finally:
            lock.release()
        waiter.join(timeout=3)

    def test_a_command_still_gets_busy_when_another_command_holds_the_lock(self):
        _, stream = self.stream()
        lock = stream.session.lock
        lock.acquire()
        try:
            self.assertFalse(stream.acquire_for_command(lock, timeout=0.2))
        finally:
            lock.release()
        # The capture released the lock just after the command's attempt.
        self.assertTrue(stream.acquire_for_command(lock, timeout=0.2))
        lock.release()

    def test_frame_container_round_trip(self):
        data = encode_frame({"v": 1, "seq": 3, "kind": "key"}, b"\xff\xd8\xffimage")
        self.assertEqual(decode_frame(data), ({"v": 1, "seq": 3, "kind": "key"}, b"\xff\xd8\xffimage"))
        for broken in (b"", b"XXXX\x00\x00\x00\x02{}", b"ULF1\x00\x00\x10\x00{}", b"ULF1\x00\x00\x00\x02[]"):
            with self.assertRaises(ValueError):
                decode_frame(broken)

    def test_live_settings(self):
        self.assertEqual(live_settings({}), {"enabled": True, "max_viewers": 4, "cpu_percent": 10})
        self.assertEqual(live_settings({"UI_TEST_LIVE_VIEW": "false", "UI_TEST_LIVE_MAX_VIEWERS": "2",
                                        "UI_TEST_LIVE_CPU_PERCENT": "25"}),
                         {"enabled": False, "max_viewers": 2, "cpu_percent": 25})
        self.assertFalse(live_settings({"UI_TEST_LIVE_VIEW": "0"})["enabled"])
        for env in ({"UI_TEST_LIVE_VIEW": "maybe"}, {"UI_TEST_LIVE_MAX_VIEWERS": "-1"},
                    {"UI_TEST_LIVE_CPU_PERCENT": "ten"}):
            with self.assertRaises(ValueError):
                live_settings(env)


@unittest.skipUnless(HAS_PILLOW, "Pillow is not installed")
class EncoderTests(unittest.TestCase):
    def test_small_changes_become_deltas_and_large_changes_keyframes(self):
        from PIL import Image
        encoder = FrameEncoder()
        base = Image.new("RGB", (640, 480), (40, 40, 40))
        first = encoder.encode(base, 960, 72)
        self.assertNotIn("delta", first)
        self.assertEqual(first["size"], (640, 480))
        self.assertIsNone(encoder.encode(base.copy(), 960, 72))
        changed = base.copy()
        changed.paste((250, 250, 250), (100, 100, 140, 130))
        second = encoder.encode(changed, 960, 72)
        x, y, w, h, data = second["delta"]
        self.assertEqual((x % live.TILE, y % live.TILE), (0, 0))
        self.assertTrue(x <= 100 and y <= 100 and x + w >= 140 and y + h >= 130)
        self.assertEqual(Image.open(io.BytesIO(data)).size, (w, h))
        everything = Image.new("RGB", (640, 480), (0, 90, 0))
        self.assertNotIn("delta", encoder.encode(everything, 960, 72))

    def test_frames_are_scaled_to_the_requested_edge(self):
        from PIL import Image
        frame = FrameEncoder().encode(Image.new("RGB", (1920, 1080)), 640, 60)
        self.assertLessEqual(max(frame["size"]), 640)

    def test_viewers_that_miss_a_frame_receive_a_full_frame(self):
        from PIL import Image
        device = FakeDevice(size=(320, 240))
        device.image = Image.new("RGB", (320, 240), (40, 40, 40))
        stream = LiveStream(FakeSession(device), cpu_percent=50)
        self.addCleanup(stream.close)
        first, _ = decode_frame(stream.next_frame("viewer-one", wait_ms=3000))
        small = device.image.copy()
        small.paste((255, 0, 0), (10, 10, 30, 30))
        device.image = small
        delta, payload = decode_frame(stream.next_frame("viewer-one", after=first["seq"], wait_ms=3000))
        self.assertEqual((delta["kind"], delta["base"]), ("delta", first["seq"]))
        self.assertEqual(Image.open(io.BytesIO(payload)).size, (delta["w"], delta["h"]))
        late, _ = decode_frame(stream.next_frame("viewer-two", after=0, wait_ms=3000))
        self.assertEqual((late["kind"], late["fw"], late["fh"]), ("key", 320, 240))

    def test_android_raw_screencap_is_decoded_without_png(self):
        from mobile import raw_screencap_image
        width, height = 4, 2
        pixels = bytes([255, 0, 0, 255]) * (width * height)
        image = raw_screencap_image(struct.pack("<IIII", width, height, 1, 0) + pixels)
        self.assertEqual((image.size, image.getpixel((0, 0))), ((4, 2), (255, 0, 0)))
        legacy = raw_screencap_image(struct.pack("<III", width, height, 1) + pixels)
        self.assertEqual(legacy.size, (4, 2))
        self.assertIsNone(raw_screencap_image(struct.pack("<IIII", width, height, 1, 0) + pixels[:8]))


class DriverHookTests(unittest.TestCase):
    """Each backend's live capture hook and policy, without devices."""

    def test_runner_scale_follows_the_viewer_edge(self):
        from ios_xctest import live_scale
        self.assertEqual(live_scale(None, 960), 0.5)
        self.assertEqual(live_scale((1179, 2556), 960), 960 / 2556)
        self.assertEqual(live_scale((1179, 2556), 160), 0.25)
        self.assertEqual(live_scale((400, 300), 1920), 1.0)

    def test_xctest_simulator_frames_are_scaled_jpeg_and_physical_devices_fall_back(self):
        from ios_xctest import IosXCTestDriver
        driver = object.__new__(IosXCTestDriver)
        driver.mobile = mock.Mock(is_physical_ios=False)
        driver.client = mock.Mock()
        driver.client.screenshot.return_value = b"\xff\xd8\xffjpeg"
        driver.capture_size = (1170, 2532)
        self.assertEqual(driver.live_capture(960), b"\xff\xd8\xffjpeg")
        driver.client.screenshot.assert_called_once_with(fmt="jpeg", quality=70, scale=960 / 2532)
        self.assertTrue(live.policy_for(driver)["exclusive"])
        driver.mobile.is_physical_ios = True
        with self.assertRaises(NotImplementedError):
            driver.live_capture(960)

    def test_live_unsupported_backend_offers_no_live_view_and_never_captures(self):
        from types import SimpleNamespace
        driver = SimpleNamespace(
            size=(393, 852),
            live_unsupported="Live view is not available for this backend.",
            capture=mock.Mock(side_effect=AssertionError("live view must not capture")),
            recover=mock.Mock(),
        )
        stream = LiveStream(FakeSession(driver))
        self.assertIn("not available", stream.unsupported)
        for attempt in (lambda: stream.slot().__enter__(), lambda: stream.next_frame("viewer-ios", wait_ms=0)):
            with self.assertRaises(CommandError) as rejected:
                attempt()
            self.assertEqual((rejected.exception.status, rejected.exception.code), (422, "unsupported_command"))
        stream._ensure_thread()
        self.assertIsNone(stream.thread)
        self.assertEqual(stream.counters["threads_started"], 0)
        self.assertEqual(stream.status_report()["supported"], False)
        self.assertEqual(stream.viewers, {})
        driver.capture.assert_not_called()
        driver.recover.assert_not_called()

    def test_physical_ios_offers_exclusive_serialized_live_capture(self):
        from types import SimpleNamespace
        from ios_physical_driver import RemotePhysicalIosDriver
        driver = object.__new__(RemotePhysicalIosDriver)
        driver.mode = "hybrid"
        driver.capture_size = (1179, 2556)
        driver.viewport = (393, 852)
        driver._loop_thread = SimpleNamespace(run=mock.Mock())
        driver._native = SimpleNamespace(screenshot=mock.Mock())
        driver._xctest_client = SimpleNamespace(screenshot=mock.Mock(return_value=b"\xff\xd8\xff\xe0hybrid-jpeg"))
        self.assertTrue(RemotePhysicalIosDriver.live_policy["exclusive"])
        self.assertGreaterEqual(RemotePhysicalIosDriver.live_policy["min_interval"], 0.4)
        self.assertEqual(driver.live_capture(960), b"\xff\xd8\xff\xe0hybrid-jpeg")
        driver._xctest_client.screenshot.assert_called_once()
        _, kwargs = driver._xctest_client.screenshot.call_args
        self.assertEqual(kwargs["fmt"], "jpeg")
        self.assertEqual(kwargs["quality"], 70)
        self.assertLessEqual(kwargs["scale"], 0.5)

    def test_simulator_and_x86sim_frames_skip_the_accessibility_pass(self):
        import ios_axe
        from ios_x86sim import X86Sim

        def write_frame(*args, **_kwargs):
            Path(args[-1]).write_bytes(b"\xff\xd8\xffframe")

        simulator = object.__new__(ios_axe.AxeSimulator)
        simulator.mobile = mock.Mock(device="SIM-1")
        with mock.patch.object(ios_axe, "_run", side_effect=write_frame) as run:
            self.assertEqual(simulator.live_capture(960), b"\xff\xd8\xffframe")
        self.assertEqual(run.call_args.args[:6], ("xcrun", "simctl", "io", "SIM-1", "screenshot", "--type=jpeg"))
        self.assertFalse(live.policy_for(simulator)["exclusive"])
        x86 = object.__new__(X86Sim)
        x86._run = mock.Mock(side_effect=lambda *args, **kwargs: Path(args[1]).write_bytes(b"\x89PNG\r\n\x1a\nx"))
        self.assertTrue(x86.live_capture(960).startswith(b"\x89PNG"))
        self.assertEqual(x86._run.call_args.args[0], "screenshot")
        self.assertTrue(live.policy_for(x86)["exclusive"])

    def test_android_emulators_use_the_raw_framebuffer_and_devices_png(self):
        import mobile
        android = object.__new__(mobile.Android)
        android.adb = ["adb", "-s", "R58M123"]
        with mock.patch.object(mobile, "output", return_value=b"\x89PNG") as output:
            self.assertEqual(android.live_capture(960), b"\x89PNG")
        self.assertEqual(output.call_args.args[-2:], ("screencap", "-p"))
        android.adb = ["adb", "-s", "emulator-5554"]
        with mock.patch.object(mobile, "output", return_value=b"short") as output, \
                mock.patch.object(mobile, "raw_screencap_image", return_value=None):
            self.assertEqual(android.live_capture(960), b"short")
        self.assertTrue(android.raw_unavailable)
        self.assertFalse(live.policy_for(android)["exclusive"])


class SessionLiveTests(unittest.TestCase):
    def setUp(self):
        self.token = "e" * 64
        self.device = FakeDevice()
        self.server = Session(hashlib.sha256(self.token.encode()).hexdigest(), self.device, "fake", self.device,
                              live={"max_viewers": 2, "cpu_percent": 50})
        self.server.size = self.device.size
        self.server.deadline = time.monotonic() + 120
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.token_file = Path(self.work.name, "token")
        self.token_file.write_text(self.token, encoding="utf-8")

    def close(self):
        self.server.live.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def client(self):
        client = Client({"transport": "local", "url": f"http://127.0.0.1:{self.server.server_port}"}, self.token_file)
        self.addCleanup(client.close)
        return client

    def request(self, method, path, token=None, body=None, raw=False):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=15)
        try:
            connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
            response = connection.getresponse()
            data = response.read()
            return response.status, response.getheader("Content-Type"), data if raw else json.loads(data)
        finally:
            connection.close()

    def test_a_backend_without_live_view_rejects_every_live_request_with_422(self):
        self.device.live_unsupported = "Live view is not available for this backend. Use screenshot.capture."
        client = self.client()
        capabilities = json.loads(client.fetch("/v2/capabilities"))
        self.assertEqual((capabilities["live"]["enabled"], capabilities["live"]["supported"]), (False, False))
        self.assertIn("not available", capabilities["live"]["reason"])
        for method, path, body in (("GET", "/v2/live/frame?viewer=ios-viewer&wait=2000", None),
                                   ("GET", "/v2/live/overlay", None),
                                   ("POST", "/v2/live/input", {"hold_id": "x", "action": "pointer.click", "x": 1, "y": 1})):
            status, _, data = self.request(method, path, self.token, body)
            self.assertEqual((status, data["error"]["code"]), (422, "unsupported_command"), path)
        status, _, report = self.request("GET", "/v2/live/status", self.token)
        self.assertEqual((status, report["supported"], report["capturing"], report["viewers"]), (200, False, False, 0))
        # Automation is unaffected and nothing was captured for live view.
        self.assertTrue(client.command("pointer.click", {"x": 2, "y": 2}, "ios-click")["ok"])
        self.assertEqual(self.device.captures, 0)
        self.assertIsNone(self.server.live.thread)
        self.assertEqual(self.server.live.counters["threads_started"], 0)

    def test_the_session_does_no_live_work_without_a_viewer(self):
        client = self.client()
        self.assertEqual(client.command("pointer.click", {"x": 1, "y": 1}, "idle-click")["ok"], True)
        capabilities = json.loads(client.fetch("/v2/capabilities"))
        self.assertEqual(capabilities["live"]["input"], "human_takeover")
        time.sleep(0.3)
        self.assertEqual(self.device.captures, 0)
        self.assertIsNone(self.server.live.thread)
        self.assertEqual(self.server.live.counters["threads_started"], 0)

    def test_live_endpoints_require_the_session_token(self):
        frame = "/v2/live/frame?viewer=viewer-one&wait=0"
        for token in (None, "0" * 64):
            self.assertEqual(self.request("GET", frame, token)[0], 401)
            self.assertEqual(self.request("GET", "/v2/live/status", token)[0], 401)
            self.assertEqual(self.request("GET", "/v2/live/overlay", token)[0], 401)
            self.assertEqual(self.request("POST", "/v2/live/leave", token, {"viewer": "viewer-one"})[0], 401)
            self.assertEqual(self.request("POST", "/v2/live/input", token, {"action": "click", "x": 1, "y": 1})[0], 401)
        # A token in the query string is never accepted.
        for name in ("token", "access_token", "access"):
            self.assertEqual(self.request("GET", f"{frame}&{name}={self.token}")[0], 401)
        self.assertEqual(self.device.captures, 0)
        status, kind, data = self.request("GET", frame, self.token, raw=True)
        self.assertEqual((status, kind), (200, FRAME_TYPE))
        # The browser module is public and contains no secrets.
        status, kind, script = self.request("GET", "/live.js", raw=True)
        self.assertEqual(status, 200)
        self.assertNotIn(self.token.encode(), script)

    def test_client_streams_without_putting_the_token_in_the_url(self):
        client = self.client()
        paths = []
        original = client.fetch

        def fetch(path, *args, **kwargs):
            paths.append(path)
            return original(path, *args, **kwargs)

        with mock.patch.object(client, "fetch", side_effect=fetch):
            meta, image = decode_frame(client.live_frame("sdk-viewer01", 0, edge=640, fps=4, wait_ms=3000))
            self.assertEqual(meta["kind"], "key")
            client.live_leave("sdk-viewer01")
        self.assertTrue(paths)
        self.assertFalse([path for path in paths if self.token in path])

    def test_query_parameters_are_validated(self):
        for query in ("", "viewer=viewer-one&edge=abc", "viewer=viewer-one&fps=0", "viewer=viewer-one&extra=1",
                      "viewer=viewer-one&viewer=viewer-two", "viewer=viewer-one&delta=2"):
            status, _, data = self.request("GET", "/v2/live/frame?" + query, self.token)
            self.assertEqual(status, 400, query)
        self.assertEqual(self.request("GET", "/v2/live/status?x=1", self.token)[0], 400)
        self.assertEqual(self.request("GET", "/v2/live/nothing", self.token)[0], 404)

    def test_disconnected_long_polls_release_their_wait(self):
        first = decode_frame(self.request("GET", "/v2/live/frame?viewer=viewer-one&wait=3000", self.token,
                                          raw=True)[2])[0]
        raw = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5)
        raw.sendall((f"GET /v2/live/frame?viewer=viewer-two&after={first['seq']}&wait=10000 HTTP/1.1\r\n"
                     f"Host: 127.0.0.1\r\nAuthorization: Bearer {self.token}\r\n\r\n").encode())
        self.assertTrue(wait_until(lambda: self.server.live.status_report()["waiting"] == 1))
        raw.close()
        self.assertTrue(wait_until(lambda: self.server.live.status_report()["waiting"] == 0, timeout=3))

    def test_slow_readers_hold_bounded_slots_and_commands_continue(self):
        # A viewer that stops reading blocks its handler in the response write. Kernel send buffers differ by OS
        # (Windows loopback absorbs megabytes), so the stalled write is simulated: it holds until the socket is closed.
        released = threading.Event()
        write_frame = session.Handler.reply

        def stalled_reply(handler, code, payload, content_type="application/json", **options):
            if content_type == FRAME_TYPE and "viewer=slow-" in handler.path and not released.is_set():
                released.wait(30)
                handler.close_connection = True
                return None
            return write_frame(handler, code, payload, content_type, **options)

        patcher = mock.patch.object(session.Handler, "reply", stalled_reply)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(released.set)
        slow = []
        for viewer in ("slow-one", "slow-one", "slow-two", "slow-two"):
            raw = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5)
            raw.sendall((f"GET /v2/live/frame?viewer={viewer}&wait=3000 HTTP/1.1\r\n"
                         f"Host: 127.0.0.1\r\nAuthorization: Bearer {self.token}\r\n\r\n").encode())
            slow.append(raw)
            self.assertTrue(wait_until(lambda: self.server.live.slots._value == 4 - len(slow), timeout=8))
        try:
            self.assertTrue(wait_until(lambda: self.server.live.slots._value == 0, timeout=8))
            status, _, data = self.request("GET", "/v2/live/frame?viewer=other-viewer&wait=0", self.token)
            self.assertEqual((status, data["error"]["code"]), (429, "live_viewers_full"))
            client = self.client()
            started = time.monotonic()
            for index in range(5):
                self.assertTrue(client.command("pointer.click", {"x": index, "y": 1}, f"slow-{index}")["ok"])
            self.assertLess(time.monotonic() - started, 5)
            # Only the latest frame is retained, however many responses are stuck in slow sockets.
            self.assertIsInstance(self.server.live.frame, live.Frame)
        finally:
            for raw in slow:
                raw.close()
            released.set()
        self.assertTrue(wait_until(lambda: self.server.live.slots._value == 4, timeout=30))
        # Viewers that vanished without leaving still count until their TTL; a returning viewer gets in at once.
        status, kind, _ = self.request("GET", "/v2/live/frame?viewer=slow-one&wait=0", self.token, raw=True)
        self.assertEqual(status, 200)

    def test_automation_is_never_starved_by_streaming_viewers(self):
        self.device.capture_s = 0.08
        stop = threading.Event()
        frames = []

        def watch(name):
            client = self.client()
            seq = 0
            while not stop.is_set():
                meta, _ = decode_frame(client.live_frame(name, seq, edge=640, fps=15, wait_ms=1000))
                seq = meta["seq"]
                frames.append(seq)
                self.device.color = [len(frames) % 256, 0, 0]

        viewers = [threading.Thread(target=watch, args=(name,)) for name in ("viewer-one", "viewer-two")]
        for viewer in viewers:
            viewer.start()
        try:
            self.assertTrue(wait_until(lambda: len(frames) >= 2))
            client = self.client()
            latencies = []
            for index in range(25):
                started = time.monotonic()
                reply = client.command("pointer.click", {"x": index, "y": 2}, f"priority-{index}")
                latencies.append(time.monotonic() - started)
                self.assertTrue(reply["ok"])
            frames_before = len(frames)
            self.assertTrue(wait_until(lambda: len(frames) > frames_before))
        finally:
            stop.set()
            for viewer in viewers:
                viewer.join(timeout=5)
        # A command waits for at most the one capture in progress, never for a busy error and retry.
        self.assertLess(max(latencies), 1.5)
        self.assertEqual(self.device.overlap, 0)
        self.assertEqual(len([call for call in self.device.calls if call[0] == "pointer.click"]), 25)

    def test_live_input_requires_an_active_human_takeover(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"UITA_STATE_DIR": state}):
            click = {"action": "click", "x": 5, "y": 6}
            status, _, data = self.request("POST", "/v2/live/input", self.token, click)
            self.assertEqual((status, data["error"]["code"]), (423, "takeover_required"))
            client = self.client()
            hold = client.takeover_start("Watch and steer", ttl_ms=60000)
            status, _, data = self.request("POST", "/v2/live/input", self.token, {**click, "hold_id": "wrong"})
            self.assertEqual(status, 423)
            self.assertEqual(self.device.calls, [])
            body = {**click, "hold_id": hold["hold_id"]}
            status, _, data = self.request("POST", "/v2/live/input", self.token, body)
            self.assertEqual((status, data["command"]), (200, "pointer.click"))
            self.assertEqual(self.device.calls, [("pointer.click", {"x": 5, "y": 6})])
            # Automation stays paused while the human holds the device.
            with self.assertRaises(ClientError) as paused:
                client.command("pointer.click", {"x": 1, "y": 1}, "during-takeover")
            self.assertEqual(paused.exception.status, 423)
            status, _, data = self.request("POST", "/v2/live/input", self.token,
                                           {"action": "drag", "x": 1, "y": 1, "end_x": 9, "end_y": 9,
                                            "duration_ms": 200, "hold_id": hold["hold_id"], "extra": 1})
            self.assertEqual(status, 400)
            self.assertEqual(self.request("POST", "/v2/live/input", self.token,
                                          {"action": "text", "text": "hi", "hold_id": hold["hold_id"]})[0], 200)
            client.takeover_release(hold["hold_id"])
            status, _, data = self.request("POST", "/v2/live/input", self.token, body)
            self.assertEqual(status, 423)
            self.assertEqual(len(self.device.calls), 2)
            meta, _ = decode_frame(self.request("GET", "/v2/live/frame?viewer=viewer-one&wait=0", self.token,
                                                raw=True)[2])
            self.assertFalse(meta["takeover"])


class SessionGroupLiveTests(unittest.TestCase):
    """Each seat keeps its own port and token. A viewer for one seat cannot read another."""

    def start(self, token):
        device = FakeDevice()
        server = Session(hashlib.sha256(token.encode()).hexdigest(), device, "fake", device)
        server.size = device.size
        server.deadline = time.monotonic() + 120
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()

        def close():
            server.live.close()
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close)
        return server, device

    def test_seats_stream_independently_with_their_own_tokens(self):
        from ui_sdk import SessionGroup
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            spec = {}
            seats = {}
            for name, token in (("alpha", "a" * 64), ("beta", "b" * 64)):
                server, device = self.start(token)
                seats[name] = (server, device, token)
                (root / f"{name}.json").write_text(json.dumps(
                    {"transport": "local", "url": f"http://127.0.0.1:{server.server_port}"}), encoding="utf-8")
                (root / f"{name}.token").write_text(token, encoding="utf-8")
                spec[name] = {"connection": f"{name}.json", "token_file": f"{name}.token"}
            (root / "sessions.json").write_text(json.dumps(spec), encoding="utf-8")
            group = SessionGroup.open(root / "sessions.json")
            try:
                self.assertNotEqual(seats["alpha"][0].server_port, seats["beta"][0].server_port)
                meta, image = group.device("alpha").live_frame(edge=320, wait_ms=3000)
                self.assertEqual(meta["kind"], "key")
                self.assertEqual(seats["alpha"][1].captures, 1)
                self.assertEqual(seats["beta"][1].captures, 0)
                self.assertIsNone(seats["beta"][0].live.thread)
                # Alpha's token is rejected by beta.
                connection = HTTPConnection("127.0.0.1", seats["beta"][0].server_port, timeout=5)
                connection.request("GET", "/v2/live/frame?viewer=viewer-one&wait=0",
                                   headers={"Authorization": "Bearer " + "a" * 64})
                self.assertEqual(connection.getresponse().status, 401)
                connection.close()
                frames = list(group.device("beta").watch(frames=1, wait_ms=3000))
                self.assertEqual(len(frames), 1)
                self.assertEqual(seats["beta"][1].captures, 1)
            finally:
                for client in group.clients.values():
                    client.close()

    def test_group_specs_forward_live_settings(self):
        import session_group
        self.assertEqual(session_group._ENV_FORWARD_KEYS["live_view"], "UI_TEST_LIVE_VIEW")
        self.assertEqual(session_group._ENV_FORWARD_KEYS["live_max_viewers"], "UI_TEST_LIVE_MAX_VIEWERS")
        self.assertEqual(session_group._ENV_FORWARD_KEYS["live_cpu_percent"], "UI_TEST_LIVE_CPU_PERCENT")


class DashboardRelayTests(unittest.TestCase):
    def test_frames_input_and_takeover_relay_to_the_named_seat_only(self):
        from dashboard import create_server
        frame = encode_frame({"v": 1, "seq": 1, "kind": "idle"})
        group = mock.Mock()
        clients = {name: mock.Mock() for name in ("alpha", "beta")}
        for client in clients.values():
            client.client.live_frame.return_value = frame
            client.client.live_leave.return_value = {"ok": True, "left": True}
            client.client.live_input.side_effect = ClientError("locked", 423, {"error": {"code": "takeover_required"}})
            client.client.takeover_start.return_value = {"hold_id": "h" * 32}
        group.device.side_effect = lambda name: clients[name]
        with tempfile.TemporaryDirectory() as directory, create_server(group, Path(directory)) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            worker.start()
            try:
                port = server.server_port
                origin = f"http://127.0.0.1:{port}"
                headers = {"Authorization": "Bearer " + server.dashboard.token}

                def call(path, body=None, auth=True):
                    connection = HTTPConnection("127.0.0.1", port, timeout=5)
                    extra = dict(headers) if auth else {}
                    if body is not None:
                        extra.update({"Content-Type": "application/json", "Origin": origin})
                    try:
                        connection.request("GET" if body is None else "POST", path,
                                           json.dumps(body) if body is not None else None, headers=extra)
                        response = connection.getresponse()
                        return response.status, response.getheader("Content-Type"), response.read()
                    finally:
                        connection.close()

                path = "/api/device/alpha/live/0/640/4/1000/viewer-abc123"
                self.assertEqual(call(path, auth=False)[0], 401)
                status, kind, data = call(path)
                self.assertEqual((status, kind, data), (200, FRAME_TYPE, frame))
                clients["alpha"].client.live_frame.assert_called_once_with("viewer-abc123", 0, edge=640, fps=4,
                                                                           wait_ms=1000)
                clients["beta"].client.live_frame.assert_not_called()
                for bad in ("/api/device/alpha/live/0/99999/4/1000/viewer-abc123",
                            "/api/device/alpha/live/x/640/4/1000/viewer-abc123",
                            "/api/device/alpha/live/0/640/4/1000/bad!viewer"):
                    self.assertEqual(call(bad)[0], 400, bad)
                self.assertEqual(call("/api/device/beta/live/leave", {"viewer": "viewer-abc123"})[0], 200)
                clients["beta"].client.live_leave.assert_called_once_with("viewer-abc123")
                status, _, data = call("/api/device/alpha/live/input", {"action": "click", "x": 1, "y": 1})
                error = json.loads(data)["error"]
                self.assertEqual((status, error["code"]), (423, "takeover_required"))
                # A clear local message replaces the runner's text, which the dashboard never forwards.
                self.assertEqual(error["message"], "Press Take over before sending input to this device.")
                status, _, data = call("/api/device/alpha/takeover", {"action": "start"})
                self.assertEqual((status, json.loads(data)["hold_id"]), (200, "h" * 32))
                clients["beta"].client.takeover_start.assert_not_called()
                self.assertEqual(call("/api/device/alpha/takeover", {"action": "release"})[0], 400)
            finally:
                server.shutdown()
                worker.join()
                server.dashboard.executor.shutdown()


if __name__ == "__main__":
    unittest.main()
