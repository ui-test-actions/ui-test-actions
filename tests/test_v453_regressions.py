"""Regression tests for v4.5.3: a secure field Compose does not mark as one is read back as bullets.

Kira's ui run 46884532646 typed a 19-character backup passphrase into a Compose secure field. The screen showed
19 bullets, AXe reported the bullets as the field's value without marking the field as a password, and
`text.insert` failed with `text_mismatch` although every key arrived.
"""

import unittest
from unittest.mock import patch

import ios_axe
from contract import CommandError
from test_v450_regressions import screen, simulator

PASSPHRASE = "kira-ui-backup-2026"


class MaskedFieldTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def insert(self, driver, text=PASSPHRASE):
        return driver.execute("text.insert", {"text": text, "method": "native",
                                              "_target_resource_id": "model.endpoint"})

    def test_bullets_in_an_unmarked_secure_field_are_unverified_not_a_mismatch(self):
        driver = simulator(screen(""), screen("•" * len(PASSPHRASE)))
        self.assertEqual(self.insert(driver)["text_verification"], "unverified")

    def test_the_last_character_shown_for_a_moment_still_counts_as_masked(self):
        driver = simulator(screen(""), screen("•" * (len(PASSPHRASE) - 1) + "6"))
        self.assertEqual(self.insert(driver)["text_verification"], "unverified")

    def test_a_plain_field_that_lost_the_text_still_fails(self):
        driver = simulator(*([screen("Passphrase")] * 20))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver)
        self.assertEqual(failure.exception.code, "text_mismatch")

    def test_typing_mask_characters_themselves_is_still_checked(self):
        driver = simulator(screen(""), *([screen("**")] * 20))
        with self.assertRaises(CommandError):
            self.insert(driver, text="***")

    def test_masked_detection(self):
        self.assertTrue(ios_axe._masked("•••"))
        self.assertTrue(ios_axe._masked("••a"))
        self.assertFalse(ios_axe._masked(""))
        self.assertFalse(ios_axe._masked("a"))
        self.assertFalse(ios_axe._masked("a••"))


class UnreadableBeforeTests(unittest.TestCase):
    """Verify run 46891339358: the read before typing timed out, so lost keys were reported as `different`."""

    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_failed_read_before_typing_is_retried_one_shot(self):
        busy = CommandError("driver_timeout", "busy", 504)
        served = iter([busy] + [screen("Enter test text")] * 20)

        def observe(*, force_oneshot=False, timeout=10.0):
            if force_oneshot:
                return screen("Enter test text")
            value = next(served)
            if isinstance(value, Exception):
                raise value
            return value

        driver = simulator()
        driver.observe = observe
        with self.assertRaises(CommandError) as failure:
            driver.execute("text.insert", {"text": PASSPHRASE, "method": "native",
                                           "_target_resource_id": "model.endpoint"})
        self.assertEqual(failure.exception.details["reason"], "unchanged")


if __name__ == "__main__":
    unittest.main()
