"""Regression tests for v4.5.5: iOS text.clear never answers `cleared: true` for a field it could not read.

A downstream iOS replay: on a loaded simulator the first read of the rename field timed out, so `text.clear`
answered `cleared: true, text_verification: unverified` without sending a single delete. Only Cmd+A's backspace
had run, which Compose fields treat as one backspace: "Plan the organize test" became "Plan the organize tes",
and the next typing was appended to it.
"""

import unittest
import unittest.mock
from unittest.mock import call, patch

import ios_axe
from contract import CommandError
from test_v450_regressions import screen, simulator


class UnreadableClearTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def clear(driver):
        return driver.execute("text.clear", {"_target_resource_id": "model.endpoint"})

    @staticmethod
    def key_sequences(driver):
        return [c for c in driver.axe.call_args_list if c.args and c.args[0] == "key-sequence"]

    def test_a_timed_out_first_read_is_retried_one_shot_and_the_field_is_emptied(self):
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(busy, screen("Plan the organize tes"), screen(""))
        self.assertEqual(self.clear(driver), {"cleared": True, "text_verification": "verified"})
        self.assertEqual(driver.observe.call_args_list[1].kwargs.get("force_oneshot"), True,
                         "the second read is a one-shot describe-ui, not the busy axe serve session")
        codes = self.key_sequences(driver)[0].args[2].split(",")
        self.assertEqual(codes.count("42"), 21)
        self.assertEqual(codes.count("76"), 21)

    def test_a_field_that_stays_unreadable_fails_and_is_never_reported_cleared(self):
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(busy, busy)
        with self.assertRaises(CommandError) as failure:
            self.clear(driver)
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["reason"], "unreadable")
        self.assertEqual(self.key_sequences(driver), [], "nothing is deleted blind")
        self.assertNotIn(call("type", "--stdin", stdin=b"x"), driver.axe.call_args_list, "no probe is typed")

    def test_a_field_missing_from_the_tree_is_treated_as_unreadable(self):
        driver = simulator(screen("Plan", unique_id="other.field"), screen("Plan", unique_id="other.field"))
        with self.assertRaises(CommandError) as failure:
            self.clear(driver)
        self.assertEqual(failure.exception.details["reason"], "unreadable")

    def test_a_read_lost_after_the_deletes_is_retried_before_answering(self):
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(screen("abc"), busy, screen(""))
        self.assertEqual(self.clear(driver), {"cleared": True, "text_verification": "verified"})
        self.assertEqual(driver.observe.call_args_list[2].kwargs.get("force_oneshot"), True)


class UnreadableTypingTests(unittest.TestCase):
    """The live iOS typed-text check on this branch: typing into an unfocused field answered `unverified` while the
    field still showed its placeholder, because every `axe serve` read after typing failed and the one-shot read
    that did see the field was used only to confirm success."""

    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def serve_fails_after_typing(placeholder):
        """The first read (before typing) works; later serve reads time out; one-shot reads show [placeholder]."""
        reads = {"n": 0}

        def observe(*, force_oneshot=False, timeout=10.0):
            reads["n"] += 1
            if force_oneshot:
                return screen(placeholder)
            if reads["n"] == 1:
                return screen(placeholder)
            raise CommandError("driver_timeout", "busy", 504)
        return observe

    def test_a_fresh_read_without_the_text_is_a_mismatch_even_when_serve_reads_failed(self):
        driver = simulator()
        driver.observe = unittest.mock.Mock(side_effect=self.serve_fails_after_typing("Enter test text"))
        with self.assertRaises(CommandError) as failure:
            driver.execute("text.insert", {"text": "http://127.0.0.1:8766/v1", "method": "native",
                                           "_target_resource_id": "model.endpoint"})
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["reason"], "unchanged")
        self.assertEqual(failure.exception.details["field_value"], "Enter test text")

    def test_a_fresh_read_of_bullets_stays_unverified(self):
        # v4.5.6: a Compose secure field is not marked as a password, so its value is bullets. When only the fresh
        # read saw it, v4.5.5 reported the correctly typed passphrase as a mismatch (Kira workspace step 51).
        driver = simulator()
        reads = {"n": 0}

        def observe(*, force_oneshot=False, timeout=10.0):
            reads["n"] += 1
            if force_oneshot:
                return screen("\u2022" * 18)
            if reads["n"] == 1:
                return screen("")
            raise CommandError("driver_timeout", "busy", 504)
        driver.observe = unittest.mock.Mock(side_effect=observe)
        result = driver.execute("text.insert", {"text": "not-the-passphrase", "method": "native",
                                                "_target_resource_id": "model.endpoint"})
        self.assertEqual(result, {"method": "native", "text_verification": "unverified"})


if __name__ == "__main__":
    unittest.main()
