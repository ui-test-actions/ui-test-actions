import unittest
from unittest.mock import Mock

from contract import CommandError
from ios_axe import AxeSimulator, source_tree


class IosAxeTests(unittest.TestCase):
    def test_clips_bounds_and_omits_secure_values_and_children(self):
        result = source_tree([{
            "role": "AXApplication",
            "children": [
                {"role": "AXButton", "AXUniqueId": "save", "AXLabel": "حفظ",
                 "frame": {"x": 90, "y": 20, "width": 20, "height": 20}},
                {"role": "AXTextField", "subrole": "AXSecureTextField", "AXValue": "sensitive value",
                 "children": [{"AXLabel": "secret child"}]},
                {"role": "AXButton", "frame": {"x": 90, "y": 120, "width": 20, "height": 20}},
            ],
        }], (100, 100))
        app, button, secret, offscreen = result["nodes"]
        self.assertEqual(button["parent_id"], app["id"])
        self.assertEqual(button["resource_id"], "save")
        self.assertEqual(button["name"], "حفظ")
        self.assertEqual(button["bounds"], {"x": 90, "y": 20, "width": 10, "height": 20})
        self.assertTrue(secret["properties"]["password"])
        self.assertEqual(secret["text"], "")
        self.assertFalse(offscreen["visible"])

    def test_unicode_uses_the_simulator_pasteboard_and_native_chords(self):
        driver = object.__new__(AxeSimulator)
        driver.mobile = Mock()
        driver.axe = Mock()
        text = "مَرْحَبًا ١٢٣ 🌍\nMixed English"
        driver.execute("text.insert", {"text": text, "replace": True})
        driver.mobile.execute.assert_called_once_with("clipboard.set", {"text": text})
        self.assertEqual([call.args for call in driver.axe.call_args_list], [
            ("key-combo", "--modifiers", "227", "--key", "4"),
            ("key-combo", "--modifiers", "227", "--key", "25"),
        ])
        with self.assertRaises(CommandError):
            driver.key(["shift", "shift", "a"])

    def test_a_native_replacement_clears_the_field_before_typing(self):
        # `axe type` appends, so replace must select all and delete first (live-view benchmark run 48467212128).
        driver = object.__new__(AxeSimulator)
        driver.mobile = Mock()
        driver.axe = Mock()
        driver.execute("text.insert", {"text": "new", "replace": True, "method": "native", "verify_text": False})
        self.assertEqual([call.args[0] for call in driver.axe.call_args_list], ["key-combo", "key", "type"])
        driver.axe.reset_mock()
        driver.execute("text.insert", {"text": "more", "method": "native", "verify_text": False})
        self.assertEqual([call.args[0] for call in driver.axe.call_args_list], ["type"])

    def test_positive_scroll_offsets_move_the_finger_up_and_left(self):
        driver = object.__new__(AxeSimulator)
        driver.viewport = (402, 874)
        driver.axe = Mock()
        driver.execute("pointer.scroll", {"x": 300, "y": 600, "dx": 1, "dy": 12})
        driver.axe.assert_called_once_with("draw", "300,600", "236,0", "--duration", "0.4")

    def test_double_tap_exposes_sanitized_xctest_fallback_and_honest_batch_timing_issue_77(self):
        # Force XCTest failure (with sensitive token text) and disable AXe serve -> falls back to axe_batch.
        driver = object.__new__(AxeSimulator)
        driver.viewport = (402, 874)
        driver._use_serve = False
        driver.xctest = Mock()
        driver.xctest.tap.side_effect = RuntimeError("XCTest HTTP 500 token=supersecret123\nfailed")
        driver._axe_oneshot = Mock(return_value=b"{}")

        res = driver._double_tap(201, 226, interval_ms=80)
        self.assertEqual(res["method"], "axe_batch_double_tap")
        self.assertIsNone(res["interval_ms"])
        self.assertEqual(res["requested_interval_ms"], 80)
        self.assertFalse(res["interval_applied"])
        self.assertFalse(res["timing_controlled"])
        self.assertIn("xctest_failed:RuntimeError:", res["fallback_reason"])
        self.assertNotIn("supersecret123", res["fallback_reason"])
        self.assertNotIn("\n", res["fallback_reason"])
        self.assertEqual(len(res["attempts"]), 2)
        self.assertEqual(res["attempts"][0]["backend"], "xctest")
        self.assertFalse(res["attempts"][0]["accepted"])
        self.assertEqual(res["attempts"][1], {"backend": "axe_batch", "accepted": True})

        # When AXe serve is available after XCTest failure, interval_ms IS applied and fallback_reason is preserved.
        driver2 = object.__new__(AxeSimulator)
        driver2.viewport = (402, 874)
        driver2._use_serve = True
        driver2.xctest = Mock()
        driver2.xctest.tap.side_effect = OSError("connection refused")
        driver2._axe_serve = Mock(return_value=b"{}")
        res2 = driver2._double_tap(201, 226, interval_ms=95)
        self.assertEqual(res2["method"], "axe_serve_double_tap")
        self.assertEqual(res2["interval_ms"], 95)
        self.assertTrue(res2["interval_applied"])
        self.assertIn("xctest_failed:OSError:", res2["fallback_reason"])
        self.assertEqual(res2["attempts"][0]["accepted"], False)
        self.assertEqual(res2["attempts"][1], {"backend": "axe_serve", "accepted": True})
