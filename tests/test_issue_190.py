"""Regression tests for issue #190 (Android scroll_into_view bottom overscroll reversal & daemon swipe checkpoints)."""

from pathlib import Path
import time
import unittest
from unittest.mock import MagicMock, patch

from automation import Automation
from contract import CommandError


ROOT = Path(__file__).resolve().parents[1]


def _make_automation(driver, *, target="android", size=(864, 1920)):
    session = MagicMock()
    session.target = target
    session.driver = driver
    session.deadline = time.monotonic() + 300.0
    session.size = size
    session.startup = {}
    return Automation(session, driver)


class _LazyColumnDriver:
    """Simulates an Android Compose LazyColumn scrolled to the bottom where offscreen items are unmounted."""

    def __init__(self, *, offset=1200, max_offset=1200, absorb_first_reverse_up=False,
                 stale_reads_after_move=0, has_top_target=True):
        self.offset = offset
        self.max_offset = max_offset
        self.absorb_first_reverse_up = absorb_first_reverse_up
        self.stale_reads_after_move = stale_reads_after_move
        self.has_top_target = has_top_target
        self.drag_calls = []
        self.snapshot_params = []
        self._pending_offset = offset
        self._stale_left = 0
        self._saw_bottom_down = False
        self._absorbed_once = False

    def capabilities(self):
        return {"tree.snapshot", "pointer.drag", "pointer.swipe", "pointer.scroll"}

    def execute(self, command, params):
        if command == "pointer.drag":
            self.drag_calls.append(dict(params))
            # finger moving up (end_y < y) scrolls DOWN (increases offset);
            # finger moving down (end_y > y) scrolls UP (decreases offset).
            dy = params["end_y"] - params["y"]
            if dy < 0:
                if self.offset >= self.max_offset:
                    self._saw_bottom_down = True
                new_off = min(self.max_offset, self.offset + 500)
            else:
                if self.absorb_first_reverse_up and self._saw_bottom_down and not self._absorbed_once:
                    self._absorbed_once = True
                    new_off = self.offset
                else:
                    new_off = max(0, self.offset - 500)
            if new_off != self.offset and self.stale_reads_after_move > 0:
                self._pending_offset = new_off
                self._stale_left = self.stale_reads_after_move
            else:
                self.offset = new_off
                self._pending_offset = new_off
                self._stale_left = 0
            return {"method": "daemon_inject"}
        if command == "tree.snapshot":
            self.snapshot_params.append(dict(params))
            if self._stale_left > 0:
                self._stale_left -= 1
                render_offset = self.offset
                if self._stale_left == 0:
                    self.offset = self._pending_offset
            else:
                render_offset = self.offset
            nodes = [
                {
                    "id": "scroll-1", "parent_id": None, "role": "scrollarea",
                    "visible": True, "enabled": True,
                    "properties": {"scrollable": True},
                    "bounds": {"x": 0, "y": 240, "width": 864, "height": 1440},
                },
            ]
            # Item at top (unmounted when render_offset > 400, matching Compose LazyColumn!)
            if self.has_top_target and render_offset <= 400:
                top_y = 320 - render_offset
                if top_y + 88 > 240:
                    nodes.append({
                        "id": "btn-top", "parent_id": "scroll-1", "role": "button",
                        "resource_id": "machines.remove.mac-studio-1",
                        "label": "Remove machine MacBook Pro M3",
                        "visible": True, "enabled": True,
                        "bounds": {"x": 300, "y": max(240, top_y), "width": 88, "height": 88},
                        "raw_bounds": {"x": 300, "y": top_y, "width": 88, "height": 88},
                    })
            # Visible dynamic rows shift with render_offset so _tree_signature reflects scroll movement
            for idx in range(10):
                row_y = 440 + idx * 240 - render_offset
                if 240 <= row_y <= 1600:
                    nodes.append({
                        "id": f"row-{idx}", "parent_id": "scroll-1", "role": "text",
                        "label": f"Row {idx}",
                        "visible": True, "enabled": True,
                        "bounds": {"x": 32, "y": row_y, "width": 800, "height": 80},
                        "raw_bounds": {"x": 32, "y": row_y, "width": 800, "height": 80},
                    })
            return {"nodes": nodes, "truncated": False}
        raise AssertionError(f"Unexpected command: {command}")


class TestIssue190AndroidScrollReversal(unittest.TestCase):
    def test_android_scroll_uses_end_hold_ms_and_reverses_from_bottom_overscroll(self):
        drv = _LazyColumnDriver(offset=1200, max_offset=1200)
        auto = _make_automation(drv, target="android")
        sleeps = []

        with patch("automation.time.sleep", side_effect=sleeps.append):
            status, reply = auto.execute({
                "request_id": "scroll-190-auto",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "machines.remove.mac-studio-1"}},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"]["found"])
        self.assertEqual(reply["result"]["node"]["resource_id"], "machines.remove.mac-studio-1")
        # First drag went down (end_y < y), subsequent drags went up (end_y > y), all with end_hold_ms=80
        self.assertGreaterEqual(len(drv.drag_calls), 3)
        self.assertLess(drv.drag_calls[0]["end_y"], drv.drag_calls[0]["y"])
        self.assertGreater(drv.drag_calls[1]["end_y"], drv.drag_calls[1]["y"])
        for call in drv.drag_calls:
            self.assertEqual(call.get("end_hold_ms"), 80)
        # All post-scroll snapshots requested force_refresh=True
        self.assertGreaterEqual(len(drv.snapshot_params), 4)
        self.assertTrue(all(p.get("force_refresh") is True for p in drv.snapshot_params[1:]))
        # Overscroll settle sleep (0.35s) occurred before reversing direction
        self.assertIn(0.35, sleeps)

    def test_android_scroll_recovers_when_first_reversed_drag_is_absorbed_by_overscroll(self):
        drv = _LazyColumnDriver(offset=1000, max_offset=1000, absorb_first_reverse_up=True)
        auto = _make_automation(drv, target="android")
        sleeps = []

        with patch("automation.time.sleep", side_effect=sleeps.append):
            status, reply = auto.execute({
                "request_id": "scroll-190-absorbed",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "machines.remove.mac-studio-1"}},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"]["found"])
        # Scroll 1 down (bottom), Scroll 2 up (absorbed), Scroll 3+ up (succeeds!)
        self.assertGreaterEqual(len(drv.drag_calls), 4)
        self.assertLess(drv.drag_calls[0]["end_y"], drv.drag_calls[0]["y"])
        self.assertGreater(drv.drag_calls[1]["end_y"], drv.drag_calls[1]["y"])
        self.assertGreater(drv.drag_calls[2]["end_y"], drv.drag_calls[2]["y"])
        # Both initial reversal pause and single recovery retry pause slept 0.35s
        self.assertEqual(sleeps.count(0.35), 2)

    def test_android_scroll_waits_for_delayed_tree_update_before_declaring_boundary(self):
        # First post-scroll read still sees old tree; second settle-recheck read sees updated tree
        drv = _LazyColumnDriver(offset=500, max_offset=500, stale_reads_after_move=1)
        auto = _make_automation(drv, target="android")
        sleeps = []

        with patch("automation.time.sleep", side_effect=sleeps.append):
            status, reply = auto.execute({
                "request_id": "scroll-190-delayed-tree",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "machines.remove.mac-studio-1"}, "direction": "up"},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["ok"])
        self.assertTrue(reply["result"]["found"])
        self.assertEqual(reply["result"]["scrolls"], 1)
        self.assertIn(0.20, sleeps)

    def test_missing_target_still_fails_cleanly_at_opposite_boundary(self):
        drv = _LazyColumnDriver(offset=500, max_offset=500, has_top_target=False)
        auto = _make_automation(drv, target="android")

        with patch("automation.time.sleep", return_value=None):
            status, reply = auto.execute({
                "request_id": "scroll-190-missing",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "nonexistent.item"}, "max_scrolls": 10},
            })

        self.assertEqual(status, 404)
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "element_not_found")
        self.assertTrue(reply["error"]["details"].get("reached_boundary"))
        # Scroll 1 down (bottom -> reverse), Scroll 2 up (500->0, moved_since_reverse=True),
        # Scroll 3 up (at top -> stops immediately without extra retry because moved_since_reverse=True)
        self.assertEqual(len(drv.drag_calls), 3)

    def test_non_android_scroll_does_not_inject_end_hold_ms(self):
        drv = _LazyColumnDriver(offset=500, max_offset=500)
        auto = _make_automation(drv, target="ios")

        with patch("automation.time.sleep", return_value=None):
            status, reply = auto.execute({
                "request_id": "scroll-190-ios",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "machines.remove.mac-studio-1"}, "direction": "up"},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["result"]["found"])
        for call in drv.drag_calls:
            self.assertNotIn("end_hold_ms", call)

    def test_scroll_to_boundary_forces_refresh_on_android(self):
        drv = _LazyColumnDriver(offset=0, max_offset=500)
        auto = _make_automation(drv, target="android")

        with patch("automation.time.sleep", return_value=None):
            status, reply = auto.execute({
                "request_id": "scroll-190-end",
                "command": "element.scroll_to_end",
                "params": {"direction": "vertical", "max_scrolls": 5},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["result"]["reached_boundary"])
        self.assertTrue(all(p.get("force_refresh") is True for p in drv.snapshot_params[1:]))

    def test_target_appearing_during_reversed_retry_reobserve_returns_without_extra_drag(self):
        # Scroll 1 down at bottom (no move -> reverse). Scroll 2 up moves offset 500->0,
        # but the first 2 post-scroll reads (0.15s + 0.20s) are still stale; the 3rd read
        # (inside reversed_retry_used after 0.35s sleep) sees offset=0 & target -> returns
        # immediately without issuing a 3rd drag!
        drv = _LazyColumnDriver(offset=500, max_offset=500, stale_reads_after_move=2)
        auto = _make_automation(drv, target="android")

        with patch("automation.time.sleep", return_value=None):
            status, reply = auto.execute({
                "request_id": "scroll-190-retry-reobserve",
                "command": "element.scroll_into_view",
                "params": {"selector": {"resource_id": "machines.remove.mac-studio-1"}, "max_scrolls": 10},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["result"]["found"])
        self.assertEqual(len(drv.drag_calls), 2)
        self.assertEqual(reply["result"]["scrolls"], 2)

    def test_max_scrolls_1_and_2_suppress_unneeded_overscroll_sleep_and_respect_budget(self):
        for budget in (1, 2):
            with self.subTest(max_scrolls=budget):
                drv = _LazyColumnDriver(offset=1000, max_offset=1000, absorb_first_reverse_up=True, has_top_target=False)
                auto = _make_automation(drv, target="android")
                sleeps = []

                with patch("automation.time.sleep", side_effect=sleeps.append):
                    status, reply = auto.execute({
                        "request_id": f"scroll-190-budget-{budget}",
                        "command": "element.scroll_into_view",
                        "params": {"selector": {"resource_id": "nonexistent.item"}, "max_scrolls": budget},
                    })

                self.assertEqual(status, 404)
                self.assertEqual(len(drv.drag_calls), budget)
                if budget == 1:
                    # scrolls == max_scrolls after scroll 1 -> must NOT sleep 0.35s before failing budget
                    self.assertNotIn(0.35, sleeps)
                else:
                    # budget == 2: scroll 1 reverses (one 0.35s sleep), scroll 2 exhausts budget -> no second 0.35s sleep
                    self.assertEqual(sleeps.count(0.35), 1)

    def test_scroll_to_boundary_continues_when_delayed_tree_lands_on_touch_settle_recheck(self):
        # Delayed tree update (stale_reads_after_move=1) must be picked up by the 0.18s touch recheck
        # rather than prematurely declaring reached_boundary=True on scroll 1!
        drv = _LazyColumnDriver(offset=0, max_offset=1000, stale_reads_after_move=1)
        auto = _make_automation(drv, target="android")
        sleeps = []

        with patch("automation.time.sleep", side_effect=sleeps.append):
            status, reply = auto.execute({
                "request_id": "scroll-190-boundary-delayed",
                "command": "element.scroll_to_end",
                "params": {"direction": "vertical", "max_scrolls": 5},
            })

        self.assertEqual(status, 200)
        self.assertTrue(reply["result"]["reached_boundary"])
        self.assertEqual(drv.offset, 1000)
        self.assertEqual(reply["result"]["scrolls"], 3)
        self.assertIn(0.18, sleeps)

    def test_daemon_instrumentation_and_touch_injector_have_sync_checkpoints_and_velocity_zeroing(self):
        java = (ROOT / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        # handleSwipe null-checks automation and uses injectMotion for ACTION_DOWN too
        swipe_idx = java.index("private String handleSwipe(")
        path_idx = java.index("private String handlePath(")
        swipe_body = java[swipe_idx:path_idx]
        self.assertIn("UiAutomation ua = this.automation;", swipe_body)
        self.assertIn('return "{\\"ok\\":false,\\"error\\":\\"no_automation\\"}";', swipe_body)
        self.assertIn("injectMotion(ua, fingerEvent(downTime, downTime, MotionEvent.ACTION_DOWN, x1, y1), true)", swipe_body)
        # Periodic synchronous checkpoints in handleSwipe, handlePath, and handleMulti
        self.assertGreaterEqual(java.count("syncStride"), 3)
        self.assertIn("boolean syncMove = (step == 1 || step == steps || (step % syncStride) == 0);", java)
        self.assertIn("boolean syncMove = (step == 1 || step == totalSteps || (step % syncStride) == 0);", java)
        # Async-drop synchronous fallback
        self.assertGreaterEqual(java.count("if (!moveOk && !syncMove)"), 3)
        # Stationary synchronous ACTION_MOVE after endHoldMs in both handleSwipe and handlePath
        self.assertGreaterEqual(java.count("SystemClock.sleep(endHoldMs);\n"), 2)
        self.assertIn("VelocityTracker so controlled scroll drags do not fling into overscroll (#190)", java)
        # Fallback TouchInjector also emits stationary ACTION_MOVE after endHoldMs
        touch_java = (ROOT / "mobile_touch" / "TouchInjector.java").read_text(encoding="utf-8")
        self.assertIn(
            "sleepMs(endHoldMs);\n            inject(singleEvent(down, SystemClock.uptimeMillis(), MotionEvent.ACTION_MOVE, xs[nPts - 1], ys[nPts - 1]));",
            touch_java,
        )


if __name__ == "__main__":
    unittest.main()
