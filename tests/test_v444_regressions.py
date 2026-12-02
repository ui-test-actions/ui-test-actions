"""Regression tests for v4.4.4: a lost action response no longer leaves later commands failing with 429 (#50)."""

import hashlib
import io
import json
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path

from agent import RECOVERABLE_READS, Client, ClientError
from session import BUSY_RETRY_AFTER_MS, Session


class SlowDriver:
    """A driver whose tree.snapshot and text.insert block until the test releases them."""

    def __init__(self):
        self.calls = []
        self.snapshot_started = threading.Event()
        self.snapshot_release = threading.Event()
        self.snapshot_release.set()
        self.insert_started = threading.Event()
        self.insert_release = threading.Event()
        self.insert_release.set()

    def capabilities(self):
        return ["text.insert", "pointer.click", "tree.snapshot"]

    def execute(self, command, params):
        self.calls.append(command)
        if command == "tree.snapshot":
            self.snapshot_started.set()
            self.snapshot_release.wait(20)
            return {"nodes": [{"id": "edit", "name": "Edit", "role": "text", "text": "", "visible": True,
                               "enabled": True, "bounds": {"x": 1, "y": 2, "width": 20, "height": 15}}]}
        if command == "text.insert":
            self.insert_started.set()
            self.insert_release.wait(20)
        return {"applied": True}

    def capture(self):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (64, 48)).save(buffer, "PNG")
        return buffer.getvalue()

    def pointer(self, kind, points, seconds):
        self.calls.append(kind)


class LostResponseTests(unittest.TestCase):
    def setUp(self):
        self.token = "c" * 64
        self.driver = SlowDriver()
        self.server = Session(hashlib.sha256(self.token.encode()).hexdigest(), self.driver, "fake", self.driver)
        self.server.size = (64, 48)
        self.server.deadline = time.monotonic() + 120
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02})
        self.thread.start()
        self.addCleanup(self.close)
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        self.token_file = Path(self.work.name, "token")
        self.token_file.write_text(self.token, encoding="utf-8")

    def close(self):
        self.driver.snapshot_release.set()
        self.driver.insert_release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def client(self, **options):
        client = Client({"transport": "local", "url": f"http://127.0.0.1:{self.server.server_port}"},
                        self.token_file, **options)
        self.addCleanup(client.close)
        return client

    def raw(self, method, path, payload=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Authorization": "Bearer " + self.token}
        try:
            if payload is None:
                conn.request(method, path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request(method, path, json.dumps(payload), headers)
            response = conn.getresponse()
            body = response.read()
            return response.status, (json.loads(body) if response.getheader("Content-Type", "").startswith("application/json") else body)
        finally:
            conn.close()

    def hold_session_with_a_slow_snapshot(self, request_id="slow-read"):
        """Starts a tree.snapshot that runs until the test releases it, as the lost command in #50 did."""
        self.driver.snapshot_release.clear()
        holder = threading.Thread(target=lambda: self.raw("POST", "/v2/action", {
            "command": "tree.snapshot", "params": {}, "request_id": request_id,
        }))
        holder.start()
        self.addCleanup(holder.join, 5)
        self.assertTrue(self.driver.snapshot_started.wait(5))
        return holder

    def release_snapshot_after(self, seconds):
        timer = threading.Timer(seconds, self.driver.snapshot_release.set)
        timer.start()
        self.addCleanup(timer.cancel)

    def test_busy_replies_and_health_name_the_running_action(self):
        self.hold_session_with_a_slow_snapshot()
        status, busy = self.raw("POST", "/v2/action", {"command": "text.insert", "params": {"text": "x"}})
        self.assertEqual(status, 429)
        error = busy["error"]
        self.assertEqual(error["code"], "session_busy")
        self.assertTrue(error["retryable"])
        self.assertEqual(error["retry_after_ms"], BUSY_RETRY_AFTER_MS)
        self.assertEqual(error["details"]["active_action_id"], "slow-read")
        self.assertEqual(error["details"]["active_command"], "tree.snapshot")
        self.assertGreaterEqual(error["details"]["running_ms"], 0)

        status, legacy = self.raw("GET", "/v1/screenshot")
        self.assertEqual(status, 429)
        self.assertEqual(legacy["error"], "The session is busy", "older clients still recognise the reply")
        self.assertEqual(legacy["active_command"], "tree.snapshot")

        status, health = self.raw("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual((health["active_action_id"], health["active_command"]), ("slow-read", "tree.snapshot"))
        self.driver.snapshot_release.set()

    def test_a_command_waits_for_the_running_action_instead_of_failing(self):
        self.hold_session_with_a_slow_snapshot()
        self.release_snapshot_after(3.0)  # longer than the 0.5 s + 1 s quick retries that gave up before
        started = time.monotonic()
        result = self.client().command("text.insert", {"text": "after the wait"}, "waits")
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(time.monotonic() - started, 2.5)
        self.assertEqual(self.driver.calls.count("text.insert"), 1, "a 429 never ran the command")

    def test_the_wait_is_bounded_and_says_what_held_the_session(self):
        self.hold_session_with_a_slow_snapshot()
        with self.assertRaises(ClientError) as busy:
            self.client(busy_wait=1.0).command("text.insert", {"text": "x"}, "gives-up")
        self.assertEqual((busy.exception.status, busy.exception.code), (429, "session_busy"))
        self.assertEqual(busy.exception.details["active_command"], "tree.snapshot")
        self.assertGreaterEqual(busy.exception.details["waited_ms"], 1000)
        self.assertNotIn("text.insert", self.driver.calls)
        self.driver.snapshot_release.set()

    def test_a_lost_read_is_recovered_from_the_ledger_and_not_sent_again(self):
        self.driver.snapshot_release.clear()
        self.release_snapshot_after(2.0)
        result = self.client(timeout=0.5).command("tree.snapshot", {}, "lost-read")
        self.assertTrue(result["ok"])
        self.assertTrue(result["recovered"])
        self.assertEqual(result["request_id"], "lost-read")
        self.assertIn("snapshot_id", result["result"])
        self.assertEqual(self.driver.calls.count("tree.snapshot"), 1)

    def test_a_lost_mutation_stays_unknown_and_is_not_sent_again(self):
        self.driver.insert_release.clear()
        timer = threading.Timer(2.0, self.driver.insert_release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(ClientError) as lost:
            self.client(timeout=0.5).command("text.insert", {"text": "once"}, "lost-write", timeout=0.5)
        self.assertEqual(lost.exception.code, "action_outcome_unknown")
        self.assertEqual(lost.exception.payload["request_id"], "lost-write")
        self.assertTrue(self.driver.insert_started.wait(5))
        self.driver.insert_release.set()
        deadline = time.monotonic() + 5
        while self.raw("GET", "/v2/action/lost-write")[1].get("state") == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.driver.calls.count("text.insert"), 1)

    def test_reads_that_can_be_recovered_change_nothing(self):
        from automation import _READ_ONLY_COMMANDS
        self.assertLessEqual(RECOVERABLE_READS, _READ_ONLY_COMMANDS)


if __name__ == "__main__":
    unittest.main()
