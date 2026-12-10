"""x86Sim live view: the exclusive capture hook, no accessibility pass, and command priority.

Standard library only. The production ``ios_x86sim.X86Sim`` hook is exercised with a mocked ``_run`` so no x86sim
runtime is needed; the live engine runs in-process against a fake session, mirroring ``tests/test_live_view.py``.
"""

import json
from pathlib import Path
import struct
import threading
import time
import unittest
from unittest import mock
import zlib

import live
from contract import CommandError
from ios_x86sim import X86Sim
from live import LiveStream, decode_frame


def png(width, height, rgb=(0, 0, 0)):
    """A valid RGB PNG built with zlib, so the tests do not require Pillow."""
    raw = (b"\x00" + bytes(rgb) * width) * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 1))
            + chunk(b"IEND", b""))


class FakeSession:
    """The attributes LiveStream reads from a real Session."""

    def __init__(self, backend):
        self.backend = backend
        self.lock = threading.Lock()
        self.size = (64, 48)
        self.command_activity = 0.0
        self.automation = None


def x86sim_backend(run):
    """A real X86Sim instance whose CLI is mocked. Only the live path is used."""
    backend = object.__new__(X86Sim)
    backend._run = run
    return backend


def screenshot_writer(calls, image=None, delay=0.0):
    frame = image if image is not None else png(64, 48, (30, 60, 90))

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        if delay:
            time.sleep(delay)
        Path(args[1]).write_bytes(frame)

    return run


def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class X86SimLiveHookTests(unittest.TestCase):
    def test_the_x86sim_policy_is_exclusive_with_a_minimum_interval(self):
        backend = x86sim_backend(mock.Mock())
        policy = live.policy_for(backend)
        self.assertTrue(policy["exclusive"])
        self.assertEqual(policy["min_interval"], 0.2)
        self.assertEqual(policy["duty"], 0.25)
        self.assertEqual(X86Sim.live_policy, {"exclusive": True, "min_interval": 0.2, "duty": 0.25})

    def test_live_capture_only_runs_the_screenshot_command(self):
        calls = []
        backend = x86sim_backend(screenshot_writer(calls))
        stream = LiveStream(FakeSession(backend), cpu_percent=50)
        self.addCleanup(stream.close)
        meta, image = decode_frame(stream.next_frame("viewer-x86sim", wait_ms=3000))
        self.assertEqual(meta["kind"], "key")
        self.assertTrue(image.startswith(b"\x89PNG") or image.startswith(b"\xff\xd8\xff"))
        self.assertTrue(calls)
        self.assertEqual({entry[0][0] for entry in calls}, {"screenshot"})
        self.assertEqual(calls[0][0][0], "screenshot")
        self.assertEqual(calls[0][1], {"timeout": 15, "retryable": True})
        # The accessibility pass (`snapshot` / `ax-inspect`) belongs to capture(), never to live frames.
        self.assertFalse(any(entry[0][0] in ("snapshot", "ax-inspect") for entry in calls))
        self.assertFalse(stream.hook_disabled)

    def test_nothing_runs_for_x86sim_before_the_first_viewer(self):
        calls = []
        backend = x86sim_backend(screenshot_writer(calls))
        stream = LiveStream(FakeSession(backend), cpu_percent=50)
        self.addCleanup(stream.close)
        time.sleep(0.2)
        self.assertEqual(calls, [])
        self.assertIsNone(stream.thread)
        report = stream.status_report()
        self.assertEqual((report["capturing"], report["threads_started"], report["captures"]), (False, 0, 0))

    def test_a_command_waits_for_an_x86sim_capture_instead_of_reporting_busy(self):
        calls = []
        backend = x86sim_backend(screenshot_writer(calls, delay=0.3))
        stream = LiveStream(FakeSession(backend), cpu_percent=50)
        self.addCleanup(stream.close)
        lock = stream.session.lock
        waiter = threading.Thread(target=lambda: stream.next_frame("viewer-x86sim", wait_ms=3000))
        waiter.start()
        try:
            self.assertTrue(wait_until(lambda: stream.holding))
            self.assertFalse(lock.acquire(blocking=False))
            started = time.monotonic()
            self.assertTrue(stream.acquire_for_command(lock, timeout=3.0))
            waited = time.monotonic() - started
            try:
                # The command waited only for the capture in flight, and the capture yields while it holds the lock.
                self.assertLess(waited, 1.5)
                time.sleep(0.2)
                self.assertFalse(stream.holding)
            finally:
                lock.release()
        finally:
            waiter.join(timeout=5)
        self.assertFalse(waiter.is_alive())

    def test_capture_failures_back_off_without_invoking_recover(self):
        calls = []

        def failing(*args, **kwargs):
            calls.append(args)
            raise CommandError("backend_failed", "x86Sim screenshot failed.", 503, retryable=True)

        backend = x86sim_backend(failing)
        backend.capture = mock.Mock(side_effect=AssertionError("live view must not call capture()"))
        backend.recover = mock.Mock()
        stream = LiveStream(FakeSession(backend), cpu_percent=50)
        self.addCleanup(stream.close)
        meta, payload = decode_frame(stream.next_frame("viewer-x86sim", wait_ms=700))
        self.assertEqual((meta["kind"], meta["status"], payload), ("idle", "backend_failed", b""))
        self.assertGreaterEqual(stream.counters["errors"], 1)
        # Bounded exponential backoff keeps the probe rate low; the hook is never disabled or recovered.
        self.assertLessEqual(len(calls), 3)
        self.assertFalse(stream.hook_disabled)
        backend.capture.assert_not_called()
        backend.recover.assert_not_called()

    def test_secure_field_replacement_is_rejected_before_the_cli_types(self):
        snapshot = {
            "schema": 1, "platform": "ios", "phone": "phone1", "screen": [393, 852],
            "front": ["dev.uitest.fixture"], "locked": False,
            "elements": [{
                "ref": "e1", "app": "dev.uitest.fixture", "pid": 777, "oid": "oid-secure",
                "role": "securefield", "label": "Password", "value": "Synthetic-Secret",
                "id": "secure-field", "frame": [40, 260, 300, 56], "focused": True, "enabled": True,
            }],
        }
        calls = []

        def run(*args, **kwargs):
            calls.append(args)
            return json.dumps(snapshot)

        backend = x86sim_backend(run)
        backend.device = "phone1"
        backend.app_ids = frozenset({"dev.uitest.fixture"})
        backend.secure_field_ids = frozenset({"secure-field"})
        backend.native_secure_focus = False
        backend.viewport = (393, 852)
        backend.capture_size = (393, 852)
        with self.assertRaises(CommandError) as rejected:
            backend.replace_text({"text": "replacement"})
        self.assertEqual((rejected.exception.status, rejected.exception.code), (422, "element_not_actionable"))
        self.assertFalse([args for args in calls if args and args[0] == "type"])

    def test_a_verified_replacement_is_read_back(self):
        state = {"text": ""}
        snapshot = {
            "schema": 1, "platform": "ios", "phone": "phone1", "screen": [393, 852],
            "front": ["dev.uitest.fixture"], "locked": False,
            "elements": [{
                "ref": "e1", "app": "dev.uitest.fixture", "pid": 777, "oid": "oid-text",
                "role": "textfield", "label": "Name", "value": "",
                "id": "input-field", "frame": [40, 270, 300, 60], "focused": True, "enabled": True,
            }],
        }

        def run(*args, **kwargs):
            if args[0] == "snapshot":
                snapshot["elements"][0]["value"] = state["text"]
                return json.dumps(snapshot)
            if args[0] == "type":
                state["text"] = args[-1]
                return ""
            raise AssertionError(f"unexpected CLI call {args[0]}")

        backend = x86sim_backend(run)
        backend.device = "phone1"
        backend.app_ids = frozenset({"dev.uitest.fixture"})
        backend.secure_field_ids = frozenset({"secure-field"})
        backend.native_secure_focus = False
        backend.viewport = (393, 852)
        backend.capture_size = (393, 852)
        with mock.patch.object(X86Sim, "_native_focus", autospec=True,
                               side_effect=lambda _self, snapshot, field, **kwargs: {
                                   "focused": True, "text_input": True, "kind": "textfield", "privacy": "plain",
                                   "oid": field["oid"], "value": state["text"]}):
            result = backend.replace_text({"text": "Synthetic 42"})
        self.assertTrue(result["verified"])
        self.assertEqual(state["text"], "Synthetic 42")


class FrameContainerTests(unittest.TestCase):
    def test_decode_rejects_a_malformed_container(self):
        data = live.encode_frame({"v": 1, "seq": 1, "kind": "key"}, png(4, 4))
        with self.assertRaises(ValueError):
            decode_frame(data[:6])
        self.assertEqual(decode_frame(data)[0]["kind"], "key")


if __name__ == "__main__":
    unittest.main()
