"""Regression tests for v4.4.3 fixes."""

import re
import unittest
from pathlib import Path

DAEMON = Path(__file__).resolve().parent.parent / "mobile_a11y" / "DaemonInstrumentation.java"
INJECTOR = Path(__file__).resolve().parent.parent / "mobile_touch" / "TouchInjector.java"


class TestAndroidDaemonTouchesReportAFinger(unittest.TestCase):
    """Daemon taps and swipes must carry TOOL_TYPE_FINGER.

    The short MotionEvent.obtain(downTime, eventTime, action, x, y, metaState) overload leaves the pointer tool type
    as TOOL_TYPE_UNKNOWN. Views that route input by tool type, such as the Android system document picker
    (DocumentsUI) and other apps built on the RecyclerView selection library, drop those taps while the daemon still
    reports success, so a selector click on a picker item did nothing.
    """

    def setUp(self):
        self.src = DAEMON.read_text(encoding="utf-8")

    def test_no_touch_event_uses_the_short_obtain_overload(self):
        short = re.findall(r"MotionEvent\.obtain\([^;]*ACTION_(?:DOWN|MOVE|UP)[^;]*\)", self.src)
        unsafe = [call for call in short if "props" not in call]
        self.assertEqual(unsafe, [], "touch events must be built with explicit pointer properties")

    def test_finger_event_sets_tool_type_and_source(self):
        helper = self.src[self.src.index("static MotionEvent fingerEvent("):]
        helper = helper[: helper.index("\n    }\n") + 6]
        self.assertIn("toolType = MotionEvent.TOOL_TYPE_FINGER", helper)
        self.assertIn("InputDevice.SOURCE_TOUCHSCREEN", helper)
        self.assertIn("pressure = 1.0f", helper)

    def test_tap_and_swipe_use_finger_events(self):
        for action in ("ACTION_DOWN", "ACTION_MOVE", "ACTION_UP"):
            self.assertRegex(self.src, rf"fingerEvent\([^;]*MotionEvent\.{action}")
        self.assertGreaterEqual(
            self.src.count("fingerEvent(downTime"), 5, "tap down/up, swipe down/move/up, and path gestures"
        )
        self.assertIn("toolType = MotionEvent.TOOL_TYPE_FINGER", self.src)

    def test_daemon_matches_the_touch_injector(self):
        self.assertIn("toolType = MotionEvent.TOOL_TYPE_FINGER", INJECTOR.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
