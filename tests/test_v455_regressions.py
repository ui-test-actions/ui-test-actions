"""Regression tests for v4.5.5: iOS text.clear never answers `cleared: true` for a field it could not read.

A downstream iOS replay: on a loaded simulator the first read of the rename field timed out, so `text.clear`
answered `cleared: true, text_verification: unverified` without sending a single delete. Only Cmd+A's backspace
had run, which Compose fields treat as one backspace: "Plan the organize test" became "Plan the organize tes",
and the next typing was appended to it.
"""

import unittest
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


if __name__ == "__main__":
    unittest.main()
