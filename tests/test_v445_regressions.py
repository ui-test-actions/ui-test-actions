"""Regression tests for v4.4.5: app lifecycle responses are no longer lost to the client's own timeout (#54)."""

import hashlib
import io
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent import LIFECYCLE_OVERHEAD_S, Client, ClientError
from session import Session
from workflow import settled_ledger


class SlowLaunchDriver:
    """A driver whose app.restart and text.insert take [delay_s], as a loaded simulator's restart can."""

    def __init__(self, delay_s):
        self.delay_s = delay_s
        self.calls = []

    def capabilities(self):
        return ["app.restart", "text.insert", "tree.snapshot"]

    def execute(self, command, params):
        self.calls.append(command)
        if command in ("app.restart", "text.insert"):
            time.sleep(self.delay_s)
            return {"id": params.get("id", ""), "ready": True} if command == "app.restart" else {"applied": True}
        return {"nodes": []}

    def capture(self):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (64, 48)).save(buffer, "PNG")
        return buffer.getvalue()

    def pointer(self, kind, points, seconds):
        self.calls.append(kind)


class LifecycleTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.token = "d" * 64
        self.driver = SlowLaunchDriver(1.5)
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
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def client(self, **options):
        client = Client({"transport": "local", "url": f"http://127.0.0.1:{self.server.server_port}"},
                        self.token_file, **options)
        self.addCleanup(client.close)
        return client

    def test_a_restart_slower_than_the_default_timeout_still_gets_its_response(self):
        # The default timeout here is shorter than the restart, as 38 s was shorter than a loaded simulator's.
        result = self.client(timeout=0.5).command("app.restart", {"id": "dev.example.app"}, "slow-restart")
        self.assertTrue(result["ok"])
        self.assertTrue(result["result"]["ready"])
        self.assertEqual(self.driver.calls.count("app.restart"), 1)

    def test_lifecycle_commands_wait_for_their_declared_wait_plus_launch_work(self):
        client = self.client(timeout=38)
        self.assertEqual(client.command_timeout("app.restart", {"id": "a"}), 15 + LIFECYCLE_OVERHEAD_S)
        self.assertEqual(client.command_timeout("app.restart", {"id": "a", "timeout_ms": 60000}), 60 + LIFECYCLE_OVERHEAD_S)
        self.assertEqual(client.command_timeout("app.launch", {"id": "a", "wait_ready": False}), 15 + LIFECYCLE_OVERHEAD_S)

    def test_other_commands_keep_the_default_unless_they_declare_a_longer_wait(self):
        client = self.client(timeout=38)
        # Typing waits longer since v4.5.4 (#65, test_v454_regressions); a click keeps the default.
        self.assertEqual(client.command_timeout("pointer.click", {"x": 1, "y": 1}), 38)
        self.assertEqual(client.command_timeout("element.wait", {"timeout_ms": 10000}), 38)
        self.assertEqual(client.command_timeout("element.wait", {"timeout_ms": 30000}), 40)
        self.assertEqual(client.command_timeout("ui.settle", None), 38)
        self.assertEqual(client.command_timeout("element.wait", {"timeout_ms": True}), 38)

    def test_an_explicit_timeout_still_wins(self):
        with self.assertRaises(ClientError) as lost:
            self.client(timeout=38).command("app.restart", {"id": "dev.example.app"}, "explicit", timeout=0.3)
        self.assertEqual(lost.exception.code, "action_outcome_unknown")

    def test_a_lost_mutation_reports_what_the_server_recorded_without_resending(self):
        with self.assertRaises(ClientError) as lost:
            self.client(timeout=0.5).command("text.insert", {"text": "once"}, "lost-insert", timeout=0.5)
        self.assertEqual(lost.exception.code, "action_outcome_unknown")

        ledger = settled_ledger(self.client(), "lost-insert", budget_s=10)
        self.assertEqual(ledger["state"], "succeeded")
        self.assertTrue(ledger["ok"])
        self.assertGreaterEqual(ledger["duration_ms"], 1000)
        self.assertEqual(self.driver.calls.count("text.insert"), 1, "the evidence query sends nothing again")

    def test_an_unknown_request_has_no_ledger(self):
        self.assertIsNone(settled_ledger(self.client(), "never-sent", budget_s=1))


if __name__ == "__main__":
    unittest.main()
