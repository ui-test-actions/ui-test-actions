"""Regression tests for v4.5.0: iOS native typing is read back (#56); macOS checkables are pressed through AX (#49)."""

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



# --- #49: macOS WebKit element.click left a matched checkbox unchecked -----------------------------------

import time as _time
from unittest.mock import MagicMock as _MagicMock

from desktop_driver import DesktopDriver, MacAccessibility
from test_v411_regressions import _FakeMacAX, _FakeMacElement


class _WebKitAX(_FakeMacAX):
    """A WebKit page whose checkbox frame spans its label: only AXPress (or the leading glyph) toggles it."""

    def __init__(self, *, press_code=0, press_toggles=True, value=0):
        self.checkbox = _FakeMacElement(
            {"AXRole": "AXCheckBox", "AXTitle": "I reviewed every destination, replacement and final order.",
             "AXValue": value, "AXEnabled": True},
            bounds={"x": 40, "y": 150, "width": 600, "height": 40},
        )
        self.copy = _FakeMacElement({"AXRole": "AXButton", "AXTitle": "Confirm local image copy", "AXEnabled": False},
                                    bounds={"x": 40, "y": 220, "width": 220, "height": 36})
        window = _FakeMacElement({"AXRole": "AXWindow", "AXTitle": "Store listing", "AXEnabled": True,
                                  "AXChildren": [self.checkbox, self.copy]},
                                 bounds={"x": 0, "y": 0, "width": 1024, "height": 700})
        super().__init__(_FakeMacElement({"AXRole": "AXApplication", "AXFocusedWindow": window}), frontmost_pid=77)
        self.press_code = press_code
        self.press_toggles = press_toggles

    def _perform_action(self, element, action):
        self.ax_raise_calls.append((element, action))
        if action == "AXPress" and element is self.checkbox and self.press_code == 0 and self.press_toggles:
            element.attrs["AXValue"] = 0 if element.attrs["AXValue"] else 1
            self.copy.attrs["AXEnabled"] = bool(element.attrs["AXValue"])
        return self.press_code


class _MacDriver(DesktopDriver):
    """DesktopDriver's real try_semantic_click over the fake AX tree; pointer clicks at the frame centre miss."""

    def __init__(self, ax):
        self.ax = ax
        self.win = None
        self.pointer_clicks = []

    def capabilities(self):
        return {"tree.snapshot", "pointer.click"}

    def execute(self, command, params):
        if command == "tree.snapshot":
            return self.ax.tree()
        if command == "pointer.click":
            self.pointer_clicks.append((params["x"], params["y"]))
            return {}
        raise AssertionError(f"unexpected command {command}")


def _automation(driver):
    from automation import Automation
    session = _MagicMock()
    session.target = "macos"
    session.driver = driver
    session.deadline = _time.monotonic() + 300.0
    session.size = (1024, 768)
    session.startup = {}
    return Automation(session, driver)


class MacCheckablePressTests(unittest.TestCase):
    SELECTOR = {"label_contains": "I reviewed every destination", "role": "checkbox", "enabled": True}

    def test_the_tree_reports_whether_a_checkbox_is_checked(self):
        ax = _WebKitAX(value=1)
        box = next(n for n in ax.tree()["nodes"] if n["role"] == "checkbox")
        self.assertEqual(box["properties"], {"checkable": True, "checked": True})
        button = next(n for n in ax.tree()["nodes"] if n["role"] == "button")
        self.assertNotIn("properties", button)

    def test_element_click_presses_the_checkbox_instead_of_clicking_its_label(self):
        ax = _WebKitAX()
        driver = _MacDriver(ax)
        auto = _automation(driver)
        status, found = auto.execute({"request_id": "find", "command": "element.find",
                                      "params": {"selector": self.SELECTOR}})
        self.assertEqual(status, 200)
        node = found["result"]["nodes"][0]
        status, clicked = auto.execute({"request_id": "click", "command": "element.click",
                                        "params": {"id": node["id"], "snapshot_id": found["result"]["snapshot_id"]}})
        self.assertEqual(status, 200, clicked)
        self.assertEqual(clicked["result"]["method"], "ax_press")
        self.assertTrue(clicked["result"]["state_changed"])
        self.assertIs(clicked["result"]["checked"], True)
        self.assertEqual(driver.pointer_clicks, [], "no coordinate click after the press")
        self.assertEqual([a for _, a in ax.ax_raise_calls], ["AXPress"], "pressed exactly once")
        status, copy = auto.execute({"request_id": "copy", "command": "element.find",
                                     "params": {"selector": {"name": "Confirm local image copy", "enabled": True}}})
        self.assertEqual(status, 200)
        self.assertEqual(len(copy["result"]["nodes"]), 1)

    def test_element_toggle_presses_and_reports_the_new_state(self):
        ax = _WebKitAX()
        driver = _MacDriver(ax)
        status, toggled = _automation(driver).execute({"request_id": "t", "command": "element.toggle",
                                                       "params": {"selector": self.SELECTOR, "target_state": True}})
        self.assertEqual(status, 200, toggled)
        self.assertEqual((toggled["result"]["before"], toggled["result"]["after"], toggled["result"]["changed"]),
                         (False, True, True))
        self.assertEqual(driver.pointer_clicks, [])

    def test_a_checkbox_that_moved_since_the_snapshot_falls_back_to_a_coordinate_click(self):
        ax = _WebKitAX()
        node = next(n for n in ax.tree()["nodes"] if n["role"] == "checkbox")
        ax.checkbox._bounds = {"x": 40, "y": 300, "width": 600, "height": 40}
        self.assertIsNone(_MacDriver(ax).try_semantic_click(node))
        self.assertEqual(ax.ax_raise_calls, [])

    def test_an_unsupported_press_falls_back_to_a_coordinate_click(self):
        ax = _WebKitAX(press_code=-25206)
        node = next(n for n in ax.tree()["nodes"] if n["role"] == "checkbox")
        self.assertIsNone(_MacDriver(ax).try_semantic_click(node))

    def test_a_delivered_press_that_changes_nothing_is_reported_and_never_clicked_again(self):
        ax = _WebKitAX(press_toggles=False)
        node = next(n for n in ax.tree()["nodes"] if n["role"] == "checkbox")
        result = ax.press_checkable(node, settle_s=0.1)
        self.assertEqual(result, {"ok": True, "method": "ax_press", "state_changed": False,
                                  "checked_before": False, "checked": False})

    def test_an_nsnumber_value_from_pyobjc_reads_as_checked(self):
        # WebKit's AXValue arrives as PyObjC's NSNumber, an int subclass; seen on macos-26 as an empty text.
        class NSNumberLike(int):
            pass

        ax = _WebKitAX()
        ax.checkbox.attrs["AXValue"] = NSNumberLike(1)
        box = next(n for n in MacAccessibility.tree(ax)["nodes"] if n["role"] == "checkbox")
        self.assertEqual(box["text"], "1")
        self.assertEqual(box["properties"], {"checkable": True, "checked": True})
        ax.checkbox.attrs["AXValue"] = True
        self.assertEqual(MacAccessibility.string(ax, ax.checkbox, "AXValue", 16), "1")

    def test_other_roles_and_unknown_nodes_keep_the_coordinate_click(self):
        ax = _WebKitAX()
        nodes = ax.tree()["nodes"]
        driver = _MacDriver(ax)
        self.assertIsNone(driver.try_semantic_click(next(n for n in nodes if n["role"] == "button")))
        self.assertIsNone(driver.try_semantic_click({"id": "mac:77:9", "role": "checkbox", "bounds": None}))


if __name__ == "__main__":
    unittest.main()
