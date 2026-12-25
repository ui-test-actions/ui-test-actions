"""Regression tests for GitHub issues #148 and #149.

#148: session.launch_app() ready-check loop must catch subprocess.TimeoutExpired on the
      final poll and raise RuntimeError with the overall startup timeout instead of
      leaking TimeoutExpired with a tiny sub-second remaining budget.
#149: ios_x86sim focused text fields covered solely by the active iOS soft keyboard must
      remain writable via text.insert, text.replace, text.clear, keyboard.press, and
      secure_entry while preserving blocking semantics for alerts/sheets/overlays and
      secure-field privacy protections.
"""

import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contract import CommandError  # noqa: E402
from ios_x86sim import X86Sim  # noqa: E402
import session  # noqa: E402

APP = "dev.p2pkit.app"
PLAIN_FOCUS = {"kind": "textfield", "privacy": "plain", "focused": True, "text_input": True, "value": ""}
SECURE_FOCUS = {"kind": "securefield", "privacy": "secure", "focused": True, "text_input": True}


class LaunchAppReadyTimeoutTest(unittest.TestCase):
    """#148: launch_app ready-check loop catches subprocess.TimeoutExpired cleanly."""

    def test_timeout_expired_on_final_poll_raises_clean_runtime_error(self):
        # Simulate two non-zero polls followed by subprocess.TimeoutExpired on a tiny remaining budget.
        calls = []
        clock = iter([100.0, 100.0, 101.0, 102.0, 102.0, 114.75, 114.75])

        def fake_monotonic():
            return next(clock, 116.0)

        def fake_run(cmd, *, timeout, stdout, stderr):
            calls.append((cmd, round(timeout, 3)))
            if len(calls) < 3:
                return subprocess.CompletedProcess(cmd, 1)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)

        sleeps = []
        env = {"UI_TEST_READY": "powershell -Command Get-Process NonExistent", "UI_TEST_BASH": "bash"}
        with patch.dict(os.environ, env, clear=False), \
                patch.object(session.os.environ, "get", side_effect=lambda k, d=None: env.get(k, d)), \
                patch.object(session.time, "monotonic", side_effect=fake_monotonic), \
                patch.object(session.time, "sleep", side_effect=sleeps.append), \
                patch.object(session.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as raised:
                session.launch_app(15)

        self.assertEqual(str(raised.exception), "Application readiness check timed out after 15s")
        self.assertEqual(len(calls), 3)
        self.assertAlmostEqual(calls[-1][1], 0.25, places=2)
        self.assertTrue(all(0 < s <= 1.0 for s in sleeps))

    def test_ready_check_sleeps_clamped_to_remaining_deadline(self):
        # When remaining budget after a failed poll is < 1.0s, sleep does not overshoot deadline.
        clock = iter([10.0, 10.0, 14.7, 15.1])
        sleeps = []

        def fake_run(cmd, *, timeout, stdout, stderr):
            return subprocess.CompletedProcess(cmd, 1)

        env = {"UI_TEST_READY": "false", "UI_TEST_BASH": "bash"}
        with patch.object(session.os.environ, "get", side_effect=lambda k, d=None: env.get(k, d)), \
                patch.object(session.time, "monotonic", side_effect=lambda: next(clock, 20.0)), \
                patch.object(session.time, "sleep", side_effect=sleeps.append), \
                patch.object(session.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as raised:
                session.launch_app(5)

        self.assertEqual(str(raised.exception), "Application readiness check timed out after 5s")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.3, places=2)

    def test_ready_check_succeeds_before_timeout(self):
        attempts = {"n": 0}

        def fake_run(cmd, *, timeout, stdout, stderr):
            attempts["n"] += 1
            return subprocess.CompletedProcess(cmd, 0 if attempts["n"] == 2 else 1)

        env = {"UI_TEST_READY": "true", "UI_TEST_BASH": "bash"}
        with patch.object(session.os.environ, "get", side_effect=lambda k, d=None: env.get(k, d)), \
                patch.object(session.time, "sleep", lambda _s: None), \
                patch.object(session.subprocess, "run", side_effect=fake_run):
            obs = session.launch_app(10)

        self.assertIn("workflow_readiness_ms", obs)
        self.assertEqual(attempts["n"], 2)


class _KeyboardCoveredPhone:
    """Fake x86Sim guest with configurable focused field, keyboard elements, and overlays."""

    def __init__(
        self,
        *,
        role="textfield",
        focused=True,
        covered=True,
        offscreen=False,
        ocr=False,
        frame=None,
        layer="app",
        keyboard_elements=None,
        extra_elements=None,
        native_focus=None,
    ):
        self.role = role
        self.focused = focused
        self.covered = covered
        self.offscreen = offscreen
        self.ocr = ocr
        self.frame = frame if frame is not None else [20, 540, 350, 44]
        self.layer = layer
        self.keyboard_elements = (
            keyboard_elements
            if keyboard_elements is not None
            else [
                {
                    "ref": "e20",
                    "app": "com.apple.springboard",
                    "role": "key",
                    "label": "q",
                    "layer": "keyboard",
                    "frame": [0, 560, 402, 314],
                }
            ]
        )
        self.extra_elements = extra_elements or []
        self.value = "old"
        self.native_focus_payload = native_focus if native_focus is not None else dict(PLAIN_FOCUS)
        self.calls = []

    def snapshot(self, *, native_details=False, timeout=30):
        field = {
            "ref": "e5",
            "app": APP,
            "pid": 4200,
            "oid": "oid-e5",
            "role": self.role,
            "label": "Host",
            "value": "" if self.role == "securefield" else self.value,
            "focused": self.focused,
            "covered": self.covered,
            "offscreen": self.offscreen,
            "ocr": self.ocr,
            "layer": self.layer,
            "frame": list(self.frame),
        }
        return {
            "schema": 1,
            "phone": "ci-dev",
            "screen": [402, 874],
            "front": [APP],
            "locked": False,
            "elements": [field, *self.keyboard_elements, *self.extra_elements],
        }

    def native_focus(self, snapshot, field, *, allow_unfocused=False):
        payload = dict(self.native_focus_payload)
        if payload.get("privacy") == "plain":
            payload["value"] = self.value
        return payload

    def run(self, *args, timeout=30, retryable=False, stdin=None):
        self.calls.append(args)
        if args[0] == "type":
            entry = args[-1]
            if "--clear" in args:
                self.value = entry
            else:
                self.value = self.value + entry
        return ""


def _make_driver(phone):
    drv = object.__new__(X86Sim)
    drv.app_ids = frozenset({APP})
    drv.install_paths = {}
    drv.device = "ci-dev"
    drv.secure_field_ids = frozenset()
    drv.native_secure_focus = False
    drv.target_text = True
    drv.text_command = "type"
    drv._snapshot = phone.snapshot
    drv._native_focus = phone.native_focus
    drv._run = phone.run
    return drv


@patch("ios_x86sim.sleep", lambda _s: None)
class X86SimKeyboardCoveredFieldsTest(unittest.TestCase):
    """#149: focused fields covered solely by the active iOS soft keyboard stay writable."""

    def test_text_insert_succeeds_when_focused_field_is_covered_by_keyboard(self):
        phone = _KeyboardCoveredPhone(frame=[20, 560, 350, 44], covered=True, focused=True)
        drv = _make_driver(phone)
        res = drv.execute("text.insert", {"text": "127.0.0.1"})
        self.assertEqual(res, {"ok": True})
        self.assertEqual(phone.calls, [("type", "--into", "@e5", "--after", "none", "127.0.0.1")])

    def test_text_insert_succeeds_when_covered_by_quicktype_bar_above_keys(self):
        # Field at y=518..562 sits right in the QuickType/accessory bar above keys starting at y=565.
        phone = _KeyboardCoveredPhone(
            frame=[20, 518, 350, 44],
            keyboard_elements=[{
                "ref": "e20", "app": "com.apple.InputUI", "role": "key", "label": "q",
                "window": "UIRemoteKeyboardWindow", "frame": [0, 565, 402, 309],
            }],
        )
        drv = _make_driver(phone)
        self.assertEqual(drv.execute("text.insert", {"text": "10.0.0.1"}), {"ok": True})

    def test_text_replace_and_clear_succeed_when_focused_field_is_covered_by_keyboard(self):
        phone = _KeyboardCoveredPhone(frame=[20, 600, 350, 44], covered=True, focused=True)
        drv = _make_driver(phone)
        res = drv.replace_text({"text": "127.0.0.1"})
        self.assertEqual(res, {"ok": True, "verified": True, "method": "native"})
        self.assertEqual(phone.value, "127.0.0.1")

        cleared = drv.replace_text({"text": ""})
        self.assertEqual(cleared, {"ok": True, "verified": True, "method": "native"})
        self.assertEqual(phone.value, "")

    def test_keyboard_press_return_and_backspace_succeed_when_covered_by_keyboard(self):
        phone = _KeyboardCoveredPhone(frame=[20, 600, 350, 44], covered=True, focused=True)
        drv = _make_driver(phone)
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["Return"]}), {"ok": True})
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["Backspace"]}), {"ok": True})
        self.assertEqual(phone.calls, [("key", "40"), ("key", "42")])

    def test_secure_field_covered_by_keyboard_allows_secure_entry_and_blocks_plain_insert(self):
        # A focused secure field covered by the keyboard must STILL be detected by
        # _native_secure_field (blocking plain text.insert) while allowing secure_entry.
        phone = _KeyboardCoveredPhone(
            role="securefield",
            frame=[20, 610, 350, 44],
            covered=True,
            focused=True,
            native_focus=SECURE_FOCUS,
        )
        drv = _make_driver(phone)
        drv.native_secure_focus = True

        with self.assertRaises(CommandError) as raised:
            drv.execute("text.insert", {"text": "plain-attempt"})
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(raised.exception.code, "element_not_actionable")
        self.assertEqual(phone.calls, [])

        res = drv.secure_entry("TopSecret123!", clear=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["secure"])
        self.assertEqual(phone.calls, [("type", "--into", "@e5", "--clear", "--after", "none", "TopSecret123!")])

    def test_disguised_secure_textfield_covered_by_keyboard_blocks_plain_insert(self):
        # Even if x86sim reports role="textfield", _native_secure_field must still inspect
        # a keyboard-covered focused field and block plain text.insert (#149 security guard).
        phone = _KeyboardCoveredPhone(
            role="textfield",
            frame=[20, 610, 350, 44],
            covered=True,
            focused=True,
            native_focus=SECURE_FOCUS,
        )
        drv = _make_driver(phone)
        drv.native_secure_focus = True

        with self.assertRaises(CommandError) as raised:
            drv.execute("text.insert", {"text": "plain-attempt"})
        self.assertEqual(raised.exception.status, 422)
        self.assertEqual(phone.calls, [])

        res = drv.secure_entry("Secret456!", clear=False)
        self.assertTrue(res["ok"])
        self.assertEqual(phone.calls, [("type", "--into", "@e5", "--after", "none", "Secret456!")])

    def test_focused_field_inside_swiftui_sheet_covered_by_keyboard_succeeds(self):
        # Sibling buttons inside the same sheet (layer="sheet") must not block the sheet's own field.
        phone = _KeyboardCoveredPhone(
            frame=[20, 590, 350, 44],
            layer="sheet",
            extra_elements=[{
                "ref": "e9", "app": APP, "role": "button", "label": "Save",
                "layer": "sheet", "frame": [300, 120, 80, 44],
            }],
        )
        drv = _make_driver(phone)
        self.assertEqual(drv.execute("text.insert", {"text": "peer.local"}), {"ok": True})

    def test_rejects_covered_field_when_no_keyboard_visible(self):
        phone = _KeyboardCoveredPhone(frame=[20, 600, 350, 44], covered=True, focused=True, keyboard_elements=[])
        drv = _make_driver(phone)
        with self.assertRaises(CommandError) as raised:
            drv.execute("text.insert", {"text": "nope"})
        self.assertEqual(raised.exception.status, 422)
        with self.assertRaises(CommandError) as raised2:
            drv.replace_text({"text": "nope"})
        self.assertEqual(raised2.exception.status, 422)

    def test_rejects_covered_field_outside_keyboard_bounds(self):
        # Field at top of screen (y=80) marked covered while keyboard is at bottom (y=560) -> covered by something else.
        phone = _KeyboardCoveredPhone(frame=[20, 80, 350, 44], covered=True, focused=True)
        drv = _make_driver(phone)
        with self.assertRaises(CommandError) as raised:
            drv.execute("text.insert", {"text": "nope"})
        self.assertEqual(raised.exception.status, 422)

    def test_rejects_unfocused_covered_field(self):
        phone = _KeyboardCoveredPhone(frame=[20, 600, 350, 44], covered=True, focused=False)
        drv = _make_driver(phone)
        with self.assertRaises(CommandError) as raised:
            drv.execute("text.insert", {"text": "nope"})
        self.assertEqual(raised.exception.status, 422)

    def test_rejects_when_blocking_alert_or_sheet_or_remote_picker_present(self):
        overlays = [
            {"ref": "e30", "app": "com.apple.springboard", "role": "alert", "label": "Allow?", "layer": "alert", "frame": [40, 300, 320, 180]},
            {"ref": "e31", "app": APP, "role": "dialog", "label": "Confirm", "layer": "overlay", "frame": [40, 300, 320, 180]},
            {"ref": "e32", "app": APP, "role": "sheet", "label": "Sheet", "layer": "sheet", "frame": [0, 200, 402, 674]},
            {"ref": "e33", "app": "com.apple.DocumentManagerUICore.Service", "role": "button", "label": "Browse", "layer": "remote", "remote": True, "frame": [0, 100, 402, 700]},
        ]
        for overlay in overlays:
            with self.subTest(overlay=overlay["role"]):
                phone = _KeyboardCoveredPhone(
                    frame=[20, 600, 350, 44],
                    covered=True,
                    focused=True,
                    extra_elements=[overlay],
                )
                drv = _make_driver(phone)
                with self.assertRaises(CommandError) as raised:
                    drv.execute("text.insert", {"text": "blocked"})
                self.assertEqual(raised.exception.status, 422)

    def test_rejects_offscreen_or_ocr_even_with_keyboard(self):
        for flag in ("offscreen", "ocr"):
            with self.subTest(flag=flag):
                phone = _KeyboardCoveredPhone(
                    frame=[20, 600, 350, 44],
                    covered=True,
                    focused=True,
                    **{flag: True},
                )
                drv = _make_driver(phone)
                with self.assertRaises(CommandError) as raised:
                    drv.execute("text.insert", {"text": "blocked"})
                self.assertEqual(raised.exception.status, 422)

    def test_detect_keyboard_recognizes_inputui_and_remote_keyboard_window(self):
        snap = {
            "elements": [{
                "ref": "e25",
                "app": "com.apple.InputUI",
                "role": "button",
                "label": "return",
                "window": "UIRemoteKeyboardWindow",
                "frame": [300, 780, 90, 44],
            }]
        }
        kb = X86Sim._detect_keyboard(snap)
        self.assertTrue(kb["visible"])
        self.assertEqual(kb["bounds"], {"x": 300, "y": 780, "width": 90, "height": 44})


if __name__ == "__main__":
    unittest.main()
