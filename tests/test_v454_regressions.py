"""Regression tests for v4.5.4: Android text committed to no field was reported as typed (#63).

Kira's live run 46904712004 typed a URL into a field that had just appeared. The test input method answered
success, the field stayed empty, and the step passed. Without a started editor,
InputMethodService.getCurrentInputConnection() falls back to the window's bound connection, whose commitText()
returns true and reaches no field.
"""

import re
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import mobile_driver
from contract import CommandError
from mobile_driver import AndroidIme, MobileDriver
from agent import SLOW_COMMAND_WAIT_S, Client

URL = "http://127.0.0.1:8767/openai/v1"


def tree(value, *, field="model.endpoint", password=False):
    return {"nodes": [
        {"resource_id": "model.save", "text": "Save", "properties": {"enabled": False}},
        {"resource_id": field, "text": value, "properties": {"editable": True, "password": password}},
    ]}


def android(*trees):
    driver = object.__new__(MobileDriver)
    driver.target = "android"
    driver.ime = MagicMock()
    driver.ime.execute.return_value = ""
    driver.invalidate_a11y_cache = MagicMock()
    reads = list(trees)

    def snapshot(params=None):
        item = reads.pop(0) if len(reads) > 1 else reads[0]
        if isinstance(item, Exception):
            raise item
        return item
    driver._snapshot = MagicMock(side_effect=snapshot)
    return driver


class AndroidReadBackTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(mobile_driver, "ANDROID_TYPED_READBACK_S", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def insert(self, driver, **extra):
        return driver._text(
            {"text": URL, "replace": True, "_target_resource_id": "model.endpoint", **extra})

    def test_the_driver_takes_the_target_field(self):
        self.assertTrue(android(tree("")).accepts_text_target)
        driver = android(tree(""))
        driver.ime = None
        self.assertFalse(driver.accepts_text_target)

    def test_a_commit_that_reached_no_field_fails_as_unchanged(self):
        driver = android(tree(""))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver)
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["reason"], "unchanged")
        self.assertEqual(failure.exception.details["field_value"], "")
        driver.ime.execute.assert_called_once_with("text.replace", URL)

    def test_text_that_landed_verifies(self):
        driver = android(tree(""), tree(""), tree(URL))
        self.assertEqual(self.insert(driver), {"text_verification": "verified"})
        driver.ime.execute.assert_called_once()

    def test_the_next_command_reads_a_fresh_tree(self):
        # Kira live run 46907512110: after the read-back, the send button that replaced the voice button was not
        # found ("0 actionable elements") although the screen showed it. The cache is cleared after the last read.
        for trees, fails in (((tree(""), tree(URL)), False), ((tree(""),), True)):
            driver = android(*trees)
            order = MagicMock()
            order.attach_mock(driver._snapshot, "read")
            order.attach_mock(driver.invalidate_a11y_cache, "invalidate")
            if fails:
                with self.assertRaises(CommandError):
                    self.insert(driver)
            else:
                self.insert(driver)
            self.assertEqual([c[0] for c in order.mock_calls][-1], "invalidate")

    def test_a_replace_with_the_same_text_verifies(self):
        self.assertEqual(self.insert(android(tree(URL))), {"text_verification": "verified"})

    def test_text_that_landed_beside_old_text_fails_as_different(self):
        driver = android(tree("http://old"), tree("http://old" + URL[:-3]))
        with self.assertRaises(CommandError) as failure:
            driver._text({"text": URL, "_target_resource_id": "model.endpoint"})
        self.assertEqual(failure.exception.details["reason"], "different")

    def test_an_unreadable_or_secret_field_stays_unverified(self):
        busy = RuntimeError("daemon busy")
        self.assertEqual(self.insert(android(busy)), {"text_verification": "unverified"})
        self.assertEqual(self.insert(android(tree("", password=True))), {"text_verification": "unverified"})

    def test_without_a_target_or_with_verify_off_nothing_is_read(self):
        driver = android(tree(""))
        self.assertEqual(driver._text({"text": URL, "replace": True}), {})
        self.assertEqual(self.insert(driver, verify_text=False), {})
        driver._snapshot.assert_not_called()


class ImeFocusWaitTests(unittest.TestCase):
    def test_no_focus_is_retried_until_the_field_starts_input(self):
        ime = object.__new__(AndroidIme)
        ime._broadcast = MagicMock(side_effect=[(43, None)] * 5 + [(42, "")])
        with patch.object(mobile_driver.time, "sleep"):
            self.assertEqual(ime.execute("text.insert", URL), "")
        self.assertEqual(ime._broadcast.call_count, 6, "longer than the old four tries")

    def test_no_focus_still_fails_after_the_wait(self):
        ime = object.__new__(AndroidIme)
        ime._broadcast = MagicMock(return_value=(43, None))
        with patch.object(mobile_driver, "IME_FOCUS_WAIT_S", 0.05):
            with self.assertRaises(CommandError) as failure:
                ime.execute("text.insert", URL)
        self.assertEqual(failure.exception.code, "element_not_actionable")


class TypingResponseWaitTests(unittest.TestCase):
    """Kira live run 46904814540: a correct iOS insert into a picker search lost its answer after the client's 38 s
    wait, on a simulator where each click took 5-11 s; the field held the text."""

    def test_typing_waits_as_long_as_clearing(self):
        import tempfile
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        token_file = Path(work.name, "token")
        token_file.write_text("d" * 64, encoding="utf-8")
        client = Client({"transport": "local", "url": "http://127.0.0.1:9"}, token_file, timeout=38)
        self.addCleanup(client.close)
        for name in ("text.insert", "text.replace"):
            self.assertEqual(client.command_timeout(name, {"text": "gpt-4o-mini"}), SLOW_COMMAND_WAIT_S["text.clear"])
        self.assertEqual(client.command_timeout("pointer.click", {"x": 1, "y": 1}), 38)


class SlowFirstReadTests(unittest.TestCase):
    """#66, Kira live run 46920912371: the typed URL was in the field, but the step's 5 s expect failed with
    driver_timeout because its only read (a loaded simulator's describe-ui) outlasted the wait."""

    NODE = {"id": "f1", "parent_id": None, "role": "textbox", "resource_id": "model.endpoint",
            "text": URL, "value": URL, "visible": True, "enabled": True,
            "bounds": {"x": 10, "y": 10, "width": 300, "height": 44}}

    def run_wait(self, outcomes):
        from automation import Automation
        clock = [1000.0]
        calls = []

        class Driver:
            def capabilities(self):
                return {"tree.snapshot", "element.wait"}

            def execute(self, command, params):
                outcome = outcomes[min(len(calls), len(outcomes) - 1)]
                calls.append(command)
                clock[0] += 6.0  # every read outlasts the 5 s wait
                if outcome == "slow":
                    raise CommandError("driver_timeout", "AXe describe-ui timed out", 504, retryable=True,
                                       retry_after_ms=500)
                return {"nodes": [dict(SlowFirstReadTests.NODE)], "truncated": False}

        driver = Driver()
        session = MagicMock()
        session.target, session.driver, session.size, session.startup = "ios", driver, (402, 874), {}
        session.deadline = 10 ** 9
        auto = Automation(session, driver)
        with patch("automation.time.monotonic", side_effect=lambda: clock[0]), \
                patch("automation.time.sleep", return_value=None):
            status, reply = auto.execute({"request_id": "late-read", "command": "element.wait", "params": {
                "selector": {"resource_id": "model.endpoint", "text_contains": URL},
                "state": "present", "timeout_ms": 5000}})
        return status, reply, calls

    def test_a_wait_whose_only_read_timed_out_reads_once_more(self):
        status, reply, calls = self.run_wait(["slow", "ok"])
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["matched"], 1)
        self.assertEqual(len(calls), 2)

    def test_the_late_read_is_made_once(self):
        status, reply, calls = self.run_wait(["slow", "slow", "slow"])
        self.assertEqual(status, 504)
        self.assertEqual(reply["error"]["code"], "driver_timeout")
        self.assertEqual(len(calls), 2, "one late read, never an endless loop")


class NoResendAfterServeTimeoutTests(unittest.TestCase):
    """#67, Kira live run 46933835913: a tap's axe serve reply timed out on a loaded simulator, and the driver then
    sent the same tap one-shot. The first tap had landed (the next screen was showing)."""

    def sim(self, served):
        import os
        import subprocess as sp
        import tempfile
        import ios_axe
        from ios_axe import AxeSimulator
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        self.addCleanup(lambda: os.path.exists(tmp.name) and os.unlink(tmp.name))
        sim = AxeSimulator(tmp.name, MagicMock(device="SIM-UDID", app_ids=set()), xctest=None)
        sim._use_serve = True
        sim._axe_serve = MagicMock(return_value=served)
        sim._axe_oneshot = MagicMock(return_value=b"{}")
        return sim, sp, ios_axe

    def test_a_tap_without_a_reply_is_not_sent_again(self):
        import ios_axe
        sim, sp, _ = self.sim(ios_axe._SENT_NO_REPLY)
        with self.assertRaises(sp.TimeoutExpired):
            sim.axe("tap", "-x", "10", "-y", "20")
        sim._axe_oneshot.assert_not_called()

    def test_a_read_without_a_reply_still_falls_back(self):
        import ios_axe
        sim, _, _ = self.sim(ios_axe._SENT_NO_REPLY)
        self.assertEqual(sim.axe("describe-ui"), b"{}")
        sim._axe_oneshot.assert_called_once()

    def test_a_double_tap_without_a_reply_is_not_repeated(self):
        import ios_axe
        sim, sp, _ = self.sim(ios_axe._SENT_NO_REPLY)
        with self.assertRaises(sp.TimeoutExpired):
            sim._double_tap(10, 20)
        self.assertEqual(sim._axe_serve.call_count, 1)
        sim._axe_oneshot.assert_not_called()

    def test_a_serve_that_never_took_the_command_falls_back(self):
        sim, _, _ = self.sim(None)
        sim.axe("tap", "-x", "10", "-y", "20")
        sim._axe_oneshot.assert_called_once()


class SessionImeSourceTests(unittest.TestCase):
    def test_text_operations_need_a_started_editor(self):
        source = (Path(__file__).resolve().parent.parent / "mobile_ime" / "SessionIme.java").read_text(encoding="utf-8")
        self.assertIn("getCurrentInputStarted()", source)
        self.assertIn("InputType.TYPE_NULL", source)
        self.assertEqual(len(re.findall(r"= getCurrentInputConnection\(\)", source)), 0,
                         "text operations use editorConnection(), never the fallback connection")
        self.assertEqual(len(re.findall(r"= editorConnection\(\)", source)), 2)


if __name__ == "__main__":
    unittest.main()
