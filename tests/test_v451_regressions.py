"""Regression tests for v4.5.1: iOS typing into a field that never changed is a failure, not "unverified" (#56).

A real macos-26 simulator showed it: the tap did not focus the fixture's field, `axe type` sent the keys nowhere,
and `text.insert` reported success with `text_verification: unverified` while the field still showed its
placeholder. Kira's run 46597005828 also passed a step whose field ended as `http:///127.0.0.1:8766/v1`.
"""

import hashlib
from http.client import HTTPConnection
import io
import json
import threading
import time
import unittest
from unittest.mock import patch

import ios_axe
from contract import CommandError
from session import Session
from test_v450_regressions import screen, simulator

URL = "http://127.0.0.1:8766/v1"


def two_fields(endpoint, other=""):
    """The endpoint field plus a second editable field, as on Kira's provider form."""
    tree = screen(endpoint)
    tree[0]["children"].append({"role": "AXTextField", "AXUniqueId": "model.id", "AXValue": other,
                                "frame": {"x": 10, "y": 160, "width": 300, "height": 44}})
    return tree


class TargetedReadbackTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("TYPED_TEXT_READBACK_S", 0.3), ("FOCUS_KEYBOARD_WAIT_S", 0)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def insert(self, driver, **extra):
        return driver.execute("text.insert", {"text": URL, "method": "native", **extra})

    def test_a_target_that_never_changed_fails_as_unchanged(self):
        placeholder = screen("Server base URL")
        driver = simulator(*([placeholder] * 20))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["reason"], "unchanged")
        self.assertEqual(failure.exception.details["field_value"], "Server base URL")
        self.assertEqual(failure.exception.details["field"], "model.endpoint")
        self.assertEqual(driver.axe.call_count, 1, "the text is never typed again")

    def test_without_a_target_an_unchanged_screen_stays_unverified(self):
        driver = simulator(*([screen("Server base URL")] * 20))
        self.assertEqual(self.insert(driver)["text_verification"], "unverified")

    def test_a_repeated_key_in_the_target_fails_as_different(self):
        driver = simulator(screen(""), *([screen("http:///127.0.0.1:8766/v1")] * 20))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.details["reason"], "different")
        self.assertEqual(failure.exception.details["field_value"], "http:///127.0.0.1:8766/v1")

    def test_the_text_landing_in_another_field_does_not_verify_the_target(self):
        driver = simulator(two_fields(""), *([two_fields("", URL)] * 20))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.details["reason"], "unchanged")

    def test_a_target_that_shows_the_text_late_is_verified(self):
        # Three polls 0.25 s apart; the budget here is long enough for a slow runner, and a pass returns early.
        patcher = patch.object(ios_axe, "TYPED_TEXT_READBACK_S", 3.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        driver = simulator(screen(""), screen(""), screen(""), screen(URL))
        self.assertEqual(self.insert(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")

    def test_an_unreadable_tree_before_typing_still_checks_the_target_after(self):
        # The real simulator's AXe read timed out before typing, and v4.5.1's first cut then skipped the check.
        # Since v4.5.3 an unreadable read before typing is retried once, one-shot; here both reads fail.
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(busy, busy, screen(URL))
        self.assertEqual(self.insert(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        driver = simulator(busy, busy, *([screen("http:////127.0.0.1:8766//v1")] * 20))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.details["reason"], "different")

    def test_a_target_that_cannot_be_read_at_all_stays_unverified(self):
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(*([busy] * 20))
        self.assertEqual(self.insert(driver, _target_resource_id="model.endpoint")["text_verification"], "unverified")

    def test_scoped_typing_waits_for_the_keyboard_before_sending_keys(self):
        patcher = patch.object(ios_axe, "FOCUS_KEYBOARD_WAIT_S", 2.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        order = []
        driver = simulator(screen(""), screen(URL))
        driver.keyboard_visible = lambda: order.append("keyboard") or {"visible": len(order) >= 2}
        driver.axe.side_effect = lambda *args, **kwargs: order.append("type")
        self.assertEqual(self.insert(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        self.assertEqual(order, ["keyboard", "keyboard", "type"])

    def test_unscoped_typing_does_not_wait_for_the_keyboard(self):
        patcher = patch.object(ios_axe, "FOCUS_KEYBOARD_WAIT_S", 2.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        driver = simulator(screen(""), screen(URL))
        driver.keyboard_visible = lambda: self.fail("no keyboard wait without a target")
        self.assertEqual(self.insert(driver)["text_verification"], "verified")

    def test_a_masked_target_stays_unverified(self):
        driver = simulator(*([screen("", secure=True)] * 20))
        self.assertEqual(self.insert(driver, _target_resource_id="model.endpoint")["text_verification"], "unverified")



class ReadbackBudgetTests(unittest.TestCase):
    def test_a_late_ax_value_gets_five_seconds(self):
        # Compose fields on a loaded simulator update their AX value late; an unchanged field now fails.
        self.assertGreaterEqual(ios_axe.TYPED_TEXT_READBACK_S, 5.0)


class FieldDriver:
    """A driver with one tagged field; it records what text.insert received."""

    def __init__(self, accepts_target):
        self.accepts_text_target = accepts_target
        self.inserts = []

    def capabilities(self):
        return ["text.insert", "pointer.click", "tree.snapshot"]

    def execute(self, command, params):
        if command == "tree.snapshot":
            return {"nodes": [{"id": "edit", "name": "Server base URL", "role": "textbox", "text": "",
                               "resource_id": "model.endpoint", "visible": True, "enabled": True,
                               "properties": {"editable": True},
                               "bounds": {"x": 1, "y": 2, "width": 40, "height": 15}}]}
        if command == "text.insert":
            self.inserts.append(dict(params))
        return {"applied": True}

    def capture(self):
        from PIL import Image
        buffer = io.BytesIO()
        Image.new("RGB", (64, 48)).save(buffer, "PNG")
        return buffer.getvalue()

    def pointer(self, kind, points, seconds):
        pass


class ScopedTypingPassesTheTargetTests(unittest.TestCase):
    def serve(self, driver):
        token = "e" * 64
        server = Session(hashlib.sha256(token.encode()).hexdigest(), driver, "fake", driver)
        server.size = (64, 48)
        server.deadline = time.monotonic() + 60
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join()
        self.addCleanup(close)
        return token, server.server_port

    def insert(self, driver):
        token, port = self.serve(driver)
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("POST", "/v2/action", json.dumps({"command": "text.insert", "params": {
                "text": "x", "selector": {"resource_id": "model.endpoint"}}}),
                {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_a_driver_that_reads_back_gets_the_target_resource_id(self):
        driver = FieldDriver(accepts_target=True)
        status, body = self.insert(driver)
        self.assertEqual(status, 200, body)
        self.assertEqual(driver.inserts, [{"text": "x", "_target_resource_id": "model.endpoint"}])

    def test_other_drivers_get_the_params_they_always_did(self):
        driver = FieldDriver(accepts_target=False)
        status, body = self.insert(driver)
        self.assertEqual(status, 200, body)
        self.assertEqual(driver.inserts, [{"text": "x"}])


if __name__ == "__main__":
    unittest.main()
