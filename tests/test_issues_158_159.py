"""Regression tests for x86sim issues #158 and #159."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract import CommandError  # noqa: E402
import ios_x86sim  # noqa: E402
from ios_x86sim import X86Sim  # noqa: E402

APP = "dev.kirabot.app"


def _make_x86sim(elements_fn, run_fn=None, native_focus_fn=None):
    drv = object.__new__(X86Sim)
    drv.app_ids = frozenset({APP})
    drv.install_paths = {}
    drv.device = "ci-x86sim"
    drv.secure_field_ids = frozenset()
    drv.native_secure_focus = False
    drv.native_details = False
    drv.disable_ocr = True
    drv.target_text = True
    drv.text_command = "type"
    drv.direct_tap = False
    drv.viewport = (393, 852)
    drv.capture_size = (1179, 2556)
    drv._snapshot = lambda *, native_details=False, timeout=30: {
        "schema": 1,
        "phone": "ci-x86sim",
        "front": [APP],
        "locked": False,
        "screen": [393, 852],
        "elements": elements_fn(),
    }
    drv._native_focus = native_focus_fn or (lambda _s, _f, *, allow_unfocused=False: None)
    drv._run = run_fn or (lambda *args, timeout=30, retryable=False, stdin=None: "")
    return drv


@patch("ios_x86sim.sleep", lambda _s: None)
class Issue158X86SimKeyboardDismissTests(unittest.TestCase):
    """#158: keyboard.dismiss must never tap app sheet 'Dismiss'/'Search' buttons and must match lowercase 'return'."""

    def test_dismiss_ignores_modal_sheet_dismiss_and_topbar_search_and_taps_lowercase_return(self):
        state = {"kb_shown": True, "tapped": []}

        def elements():
            items = [
                # Modal sheet close button labeled "Dismiss" at top-right (NOT keyboard!)
                {
                    "ref": "e10", "app": APP, "role": "button", "label": "Dismiss",
                    "layer": "sheet", "enabled": True, "frame": [330, 56, 44, 44],
                },
                # App top-bar button labeled "Search" (NOT keyboard!)
                {
                    "ref": "e11", "app": APP, "role": "button", "label": "Search",
                    "layer": "app", "enabled": True, "frame": [270, 56, 44, 44],
                },
                {
                    "ref": "e12", "app": APP, "role": "textfield", "label": "Title",
                    "layer": "sheet", "focused": state["kb_shown"], "enabled": True,
                    "frame": [20, 200, 353, 44],
                },
            ]
            if state["kb_shown"]:
                items.extend([
                    {
                        "ref": "e28", "app": "com.apple.InputUI", "role": "key", "label": "q",
                        "layer": "keyboard", "enabled": True, "frame": [4, 570, 36, 42],
                    },
                    # iOS 26 lowercase "return" key!
                    {
                        "ref": "e58", "app": "com.apple.InputUI", "role": "key", "label": "return",
                        "layer": "keyboard", "enabled": True, "frame": [295, 720, 94, 44],
                    },
                ])
            return items

        def run(*args, **_kw):
            state["tapped"].append(args)
            if args[:2] == ("tap", "@e58"):
                state["kb_shown"] = False
            return ""

        drv = _make_x86sim(elements, run_fn=run)
        res = drv.execute("keyboard.dismiss", {})
        self.assertEqual(res, {"dismissed": True, "was_visible": True, "method": "key:Return"})
        self.assertEqual(state["tapped"], [("tap", "@e58", "--after", "none")])

    def test_dismiss_never_taps_app_dismiss_or_search_even_when_keyboard_has_no_return_key(self):
        state = {"kb_shown": True, "calls": []}

        def elements():
            items = [
                {
                    "ref": "e10", "app": APP, "role": "button", "label": "Dismiss",
                    "layer": "sheet", "enabled": True, "frame": [330, 56, 44, 44],
                },
                {
                    "ref": "e11", "app": APP, "role": "button", "label": "Done",
                    "layer": "app", "enabled": True, "frame": [320, 60, 60, 40],
                },
                {
                    "ref": "e12", "app": APP, "role": "button", "label": "Search",
                    "layer": "app", "enabled": True, "frame": [240, 60, 60, 40],
                },
            ]
            if state["kb_shown"]:
                items.append({
                    "ref": "e28", "app": "com.apple.InputUI", "role": "key", "label": "a",
                    "layer": "keyboard", "enabled": True, "frame": [4, 570, 36, 42],
                })
            return items

        def run(*args, **_kw):
            state["calls"].append(args)
            if args == ("key", "41"):
                state["kb_shown"] = False
            return ""

        drv = _make_x86sim(elements, run_fn=run)
        res = drv.execute("keyboard.dismiss", {})
        self.assertEqual(res, {"dismissed": True, "was_visible": True, "method": "escape"})
        # Must NOT tap e10, e11, or e12; goes straight to Escape (HID 41).
        self.assertEqual(state["calls"], [("key", "41")])

    def test_dismiss_matches_input_accessory_done_toolbar_directly_above_keyboard(self):
        state = {"kb_shown": True, "calls": []}

        def elements():
            items = [
                # Top navbar Done button (far above keyboard) must be ignored
                {
                    "ref": "e5", "app": APP, "role": "button", "label": "Done",
                    "layer": "app", "enabled": True, "frame": [320, 56, 60, 40],
                },
            ]
            if state["kb_shown"]:
                items.extend([
                    # SwiftUI keyboard input-accessory toolbar Done button sitting directly above keyboard y=570
                    {
                        "ref": "e30", "app": APP, "role": "button", "label": "done",
                        "layer": "app", "enabled": True, "frame": [320, 526, 64, 40],
                    },
                    {
                        "ref": "e31", "app": "com.apple.InputUI", "role": "key", "label": "q",
                        "layer": "keyboard", "enabled": True, "frame": [4, 570, 36, 42],
                    },
                ])
            return items

        def run(*args, **_kw):
            state["calls"].append(args)
            if args[:2] == ("tap", "@e30"):
                state["kb_shown"] = False
            return ""

        drv = _make_x86sim(elements, run_fn=run)
        res = drv.execute("keyboard.dismiss", {})
        self.assertEqual(res, {"dismissed": True, "was_visible": True, "method": "key:Done"})
        self.assertEqual(state["calls"], [("tap", "@e30", "--after", "none")])


class Issue159X86SimFocusedPlainTextPollTests(unittest.TestCase):
    """#159: _focused_plain_text polls briefly when UIKit first-responder focus lags >180ms after tap."""

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_succeeds_when_field_gains_focus_on_third_poll(self):
        reads = {"n": 0}
        calls = []

        def elements():
            reads["n"] += 1
            focused = reads["n"] >= 3
            return [{
                "ref": "e18", "app": APP, "pid": 500, "oid": "oid-18",
                "role": "textfield", "label": "Message Kira", "id": "chat.composer.input",
                "focused": focused, "enabled": True, "frame": [16, 760, 360, 44],
            }]

        drv = _make_x86sim(elements, run_fn=lambda *a, **_kw: calls.append(a) or "")
        res = drv.execute("text.insert", {"text": "Hello Kira"})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(reads["n"], 3)
        self.assertEqual(calls, [("type", "--into", "@e18", "--after", "none", "Hello Kira")])

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_fails_immediately_when_focused_field_is_secure(self):
        reads = {"n": 0}

        def elements():
            reads["n"] += 1
            return [{
                "ref": "e18", "app": APP, "pid": 500, "oid": "oid-18",
                "role": "securefield", "label": "Password", "focused": True,
                "enabled": True, "frame": [16, 400, 360, 44],
            }]

        drv = _make_x86sim(elements)
        with self.assertRaises(CommandError) as ctx:
            drv.execute("text.insert", {"text": "secret"})
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(reads["n"], 1)

    def test_text_insert_times_out_cleanly_with_422_when_field_never_focuses(self):
        reads = {"n": 0}
        sleeps = []

        def elements():
            reads["n"] += 1
            return [{
                "ref": "e18", "app": APP, "pid": 500, "oid": "oid-18",
                "role": "textfield", "label": "Message Kira", "focused": False,
                "enabled": True, "frame": [16, 760, 360, 44],
            }]

        drv = _make_x86sim(elements)
        with patch.object(ios_x86sim, "TEXT_FOCUS_WAIT_S", 0.3), \
                patch.object(ios_x86sim, "TEXT_FOCUS_POLL_S", 0.1), \
                patch("ios_x86sim.sleep", side_effect=sleeps.append):
            with self.assertRaises(CommandError) as ctx:
                drv.execute("text.insert", {"text": "Hello"})
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        self.assertGreaterEqual(reads["n"], 2)
        self.assertGreaterEqual(len(sleeps), 1)


if __name__ == "__main__":
    unittest.main()
