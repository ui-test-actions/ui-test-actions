"""Regression tests for v4.5.0: iOS native typing is read back from the field (#56)."""

import unittest
from unittest.mock import Mock, patch

import ios_axe
from contract import CommandError
from ios_axe import AxeSimulator


def screen(value, *, secure=False, unique_id="model.endpoint"):
    field = {"role": "AXTextField", "AXUniqueId": unique_id, "AXValue": value,
             "frame": {"x": 10, "y": 100, "width": 300, "height": 44}}
    if secure:
        field["subrole"] = "AXSecureTextField"
    return [{"role": "AXApplication", "frame": {"x": 0, "y": 0, "width": 402, "height": 874}, "children": [field]}]


def simulator(*observations):
    driver = object.__new__(AxeSimulator)
    driver.axe = Mock()
    driver.mobile = Mock()
    driver.viewport = (402, 874)
    driver._pid_map = lambda: {}
    driver.observe = Mock(side_effect=list(observations))
    return driver


class TypedTextReadbackTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(ios_axe, "TYPED_TEXT_READBACK_S", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_text_the_field_holds_is_verified(self):
        driver = simulator(screen(""), screen("http://127.0.0.1:8766/v1"))
        result = driver.execute("text.insert", {"text": "http://127.0.0.1:8766/v1", "method": "native"})
        self.assertEqual(result, {"method": "native", "text_verification": "verified"})
        driver.axe.assert_called_once_with("type", "--stdin", stdin=b"http://127.0.0.1:8766/v1")

    def test_a_repeated_key_fails_with_what_the_field_holds_and_is_never_retyped(self):
        typed = "http://127.0.0.1:8766/v1"
        repeated = screen("http://127.0...0.1:8766/v1")
        driver = simulator(screen(""), *([repeated] * 20))
        with self.assertRaises(CommandError) as failure:
            driver.execute("text.insert", {"text": typed, "method": "native"})
        self.assertEqual(failure.exception.code, "text_mismatch")
        self.assertEqual(failure.exception.details["requested"], typed)
        self.assertEqual(failure.exception.details["field_value"], "http://127.0...0.1:8766/v1")
        self.assertEqual(failure.exception.details["field"], "model.endpoint")
        self.assertEqual(driver.axe.call_count, 1, "the text is typed once")

    def test_appended_text_counts_when_the_field_held_text_before(self):
        driver = simulator(screen("kira-"), screen("kira-fixture-alpha"))
        result = driver.execute("text.insert", {"text": "fixture-alpha", "method": "native"})
        self.assertEqual(result["text_verification"], "verified")

    def test_a_field_that_updates_late_is_read_until_it_shows_the_text(self):
        driver = simulator(screen(""), screen(""), screen("hello"))
        result = driver.execute("text.insert", {"text": "hello", "method": "native"})
        self.assertEqual(result["text_verification"], "verified")

    def test_a_masked_field_is_reported_unverified_not_failed(self):
        driver = simulator(*([screen("", secure=True)] * 20))
        result = driver.execute("text.insert", {"text": "s3cret", "method": "native"})
        self.assertEqual(result["text_verification"], "unverified")

    def test_an_unreadable_tree_is_reported_unverified(self):
        driver = simulator(CommandError("driver_timeout", "busy", 504))
        result = driver.execute("text.insert", {"text": "hello", "method": "native"})
        self.assertEqual(result["text_verification"], "unverified")

    def test_verify_text_false_types_without_reading_the_field(self):
        driver = simulator()
        result = driver.execute("text.insert", {"text": "(555) 123", "method": "native", "verify_text": False})
        self.assertEqual(result, {"method": "native"})
        driver.observe.assert_not_called()

    def test_the_contract_accepts_verify_text(self):
        from contract import validate_operation
        for command in ("text.insert", "text.replace"):
            validate_operation({"command": command, "params": {"text": "x", "method": "native", "verify_text": False}},
                               {command})


if __name__ == "__main__":
    unittest.main()
