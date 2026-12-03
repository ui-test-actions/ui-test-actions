"""Regression tests for v4.5.2: iOS text.clear reads the field back instead of trusting Cmd+A (#59).

Compose text fields on iOS ignore Cmd+A, so `text.clear` (Cmd+A, Backspace) deleted one character and still
answered `cleared: true`. In Kira's ui run 46813955260 "Plan the organize test" became "Plan the organize tes",
and the rename typed next was appended to it.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

import ios_axe
from agent import SLOW_COMMAND_WAIT_S, Client
from contract import CommandError
from test_v450_regressions import screen, simulator


def placeholder_screen(value, placeholder):
    tree = screen(value)
    tree[0]["children"][0]["placeholder"] = placeholder
    return tree


class VerifiedClearTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def clear(self, driver, **extra):
        return driver.execute("text.clear", extra)

    def key_sequences(self, driver):
        return [c for c in driver.axe.call_args_list if c.args and c.args[0] == "key-sequence"]

    def test_a_field_that_ignored_select_all_is_emptied_with_one_delete_per_character(self):
        driver = simulator(screen("Plan the organize tes"), screen(""))
        result = self.clear(driver, _target_resource_id="model.endpoint")
        self.assertEqual(result, {"cleared": True, "text_verification": "verified"})
        sequences = self.key_sequences(driver)
        self.assertEqual(len(sequences), 1)
        codes = sequences[0].args[2].split(",")
        self.assertEqual(codes.count("42"), 21, "a backspace per character left of a caret at the end")
        self.assertEqual(codes.count("76"), 21, "a forward delete per character right of a caret at the start")

    def test_select_all_that_worked_sends_no_extra_deletes(self):
        driver = simulator(screen(""))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        self.assertEqual(self.key_sequences(driver), [])
        self.assertEqual(driver.axe.call_args_list[:2], [
            call("key-combo", "--modifiers", "227", "--key", "4"), call("key", "42")])

    def test_a_field_showing_its_placeholder_counts_as_empty(self):
        driver = simulator(placeholder_screen("Chat name", "Chat name"))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")

    def test_a_field_that_keeps_its_text_fails_as_not_cleared(self):
        # Deletes change nothing, and the probe lands after the old text: the field was not empty.
        driver = simulator(screen("stuck text"), screen("stuck text"), screen("stuck text"),
                           *([screen("stuck textx")] * 10))
        with self.assertRaises(CommandError) as failure:
            self.clear(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.status, 409)
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["reason"], "not_cleared")
        self.assertEqual(failure.exception.details["field_value"], "stuck text")
        self.assertIn(call("type", "--stdin", stdin=b"x"), driver.axe.call_args_list)
        self.assertEqual(driver.axe.call_args_list[-1], call("key", "42"), "the probe is deleted again")

    def test_a_placeholder_reported_as_the_value_is_proved_empty_by_the_probe(self):
        # A real simulator reports an empty UITextField's placeholder as its AXValue, with no placeholder key.
        driver = simulator(screen("Enter test text"), screen("Enter test text"), screen("Enter test text"),
                           screen("x"))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint"),
                         {"cleared": True, "text_verification": "verified"})
        self.assertEqual(driver.axe.call_args_list[-1], call("key", "42"), "the probe is deleted again")

    def test_a_placeholder_shown_after_a_full_delete_is_probed_without_another_round(self):
        # Kira's verify run 46874683837: the URL's deletes left the placeholder reported as the value. A second round
        # of reads and deletes pushed the command past the client's 38 s wait, and its answer was lost.
        url = "http://127.0.0.1:8766/v1"
        driver = simulator(screen(url), screen("Enter test text"), screen("x"))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint"),
                         {"cleared": True, "text_verification": "verified"})
        self.assertEqual(len(self.key_sequences(driver)), 1, "one round of deletes, then the probe")
        self.assertEqual(driver.observe.call_count, 3, "read, read after the deletes, one probe read")

    def test_text_left_after_a_full_delete_gets_another_round(self):
        # Some deletes were lost: the probe shows real text, so the next round deletes it.
        driver = simulator(screen("abcdef"), screen("abc"), screen("abcx"), screen(""))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        self.assertEqual(len(self.key_sequences(driver)), 2)

    def test_long_text_takes_bounded_rounds(self):
        patcher = patch.object(ios_axe, "CLEAR_MAX_KEYS", 3)
        patcher.start()
        self.addCleanup(patcher.stop)
        driver = simulator(screen("abcdefg"), screen("abcd"), screen("a"), screen(""))
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        self.assertEqual(len(self.key_sequences(driver)), 3)
        driver = simulator(*([screen("abcdefghijk"[:11 - 3 * i]) for i in range(4)]))
        with self.assertRaises(CommandError) as failure:
            self.clear(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.details["reason"], "not_cleared")
        self.assertEqual(len(self.key_sequences(driver)), ios_axe.CLEAR_ROUNDS, "bounded, never endless")

    def test_an_unreadable_field_is_not_reported_cleared(self):
        # v4.5.5 (a downstream iOS replay): an unreadable field used to answer `cleared: true` with no deletes sent.
        busy = CommandError("driver_timeout", "busy", 504)
        driver = simulator(busy, busy)
        with self.assertRaises(CommandError) as failure:
            self.clear(driver, _target_resource_id="model.endpoint")
        self.assertEqual(failure.exception.details["reason"], "unreadable")

    def test_without_a_target_the_old_answer_is_kept(self):
        driver = simulator()
        self.assertEqual(self.clear(driver), {"cleared": True})
        driver.observe.assert_not_called()

    def test_an_axe_without_key_sequence_falls_back_to_single_keys(self):
        driver = simulator(screen("ab"), screen(""))

        def axe(*args, **kwargs):
            if args and args[0] == "key-sequence":
                raise RuntimeError("axe returned exit code 64")
        driver.axe.side_effect = axe
        self.assertEqual(self.clear(driver, _target_resource_id="model.endpoint")["text_verification"], "verified")
        singles = [c.args[1] for c in driver.axe.call_args_list if c.args[0] == "key"]
        self.assertEqual(singles, ["42", "42", "42", "76", "76"], "Cmd+A's backspace, then 2 + 2 deletes")


class FreshReadBeforeMismatchTests(unittest.TestCase):
    """v4.5.2 verify run 46878971038: the screen showed the typed URL while every `axe serve` read for over 6 s
    still gave the placeholder. A mismatch is reported only when a one-shot read agrees."""

    URL = "http://127.0.0.1:8766/v1"

    def setUp(self):
        for name, value in (("FOCUS_KEYBOARD_WAIT_S", 0), ("TYPED_TEXT_READBACK_S", 0.3)):
            patcher = patch.object(ios_axe, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def driver(self, served, oneshot):
        driver = simulator()
        driver.observe = lambda *, force_oneshot=False, timeout=10.0: oneshot if force_oneshot else served
        return driver

    def insert(self, driver):
        return driver.execute("text.insert", {"text": self.URL, "method": "native",
                                              "_target_resource_id": "model.endpoint"})

    def test_a_stale_served_tree_gives_way_to_a_fresh_read(self):
        driver = self.driver(screen("Enter test text"), screen(self.URL))
        self.assertEqual(self.insert(driver)["text_verification"], "verified")

    def test_a_mismatch_that_holds_on_a_fresh_read_fails_with_both_values(self):
        driver = self.driver(screen("Enter test text"), screen("Enter test text"))
        with self.assertRaises(CommandError) as failure:
            self.insert(driver)
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["fresh_field_value"], "Enter test text")


class ClearResponseWaitTests(unittest.TestCase):
    def test_text_clear_waits_longer_than_the_default(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        token_file = Path(work.name, "token")
        token_file.write_text("d" * 64, encoding="utf-8")
        client = Client({"transport": "local", "url": "http://127.0.0.1:9"}, token_file, timeout=38)
        self.addCleanup(client.close)
        self.assertEqual(client.command_timeout("text.clear", {}), SLOW_COMMAND_WAIT_S["text.clear"])
        self.assertGreaterEqual(SLOW_COMMAND_WAIT_S["text.clear"], 90)
        # Since v4.5.4 typing waits as long as clearing (#65); other commands keep the default.
        self.assertEqual(client.command_timeout("pointer.click", {"x": 1, "y": 1}), 38)


if __name__ == "__main__":
    unittest.main()
