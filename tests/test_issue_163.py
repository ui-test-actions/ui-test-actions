"""Regression tests for issue #163: stale byte-identical prior screenshot on iOS x86Sim."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from automation import Automation  # noqa: E402
from contract import CommandError  # noqa: E402
from ios_x86sim import X86Sim  # noqa: E402

try:
    from PIL import Image
except ImportError:  # pragma: no cover - stdlib-only CI job
    Image = None


def _solid_png(width: int, height: int, color: tuple[int, int, int]) -> bytes:
    assert Image is not None
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


def _subtle_variant_png(width: int, height: int, base_color: tuple[int, int, int], patch_color: tuple[int, int, int]) -> bytes:
    """Create a PNG differing from base only in a small corner patch (downscaled mean diff < 2)."""
    assert Image is not None
    img = Image.new("RGB", (width, height), base_color)
    for x in range(4):
        for y in range(4):
            img.putpixel((x, y), patch_color)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


class _FakeSession:
    def __init__(self, target="ios", size=(64, 64), capture_fn=None):
        self.target = target
        self.size = size
        self.deadline = 1e12
        self._capture_fn = capture_fn

    def capture(self):
        return self._capture_fn()


class _FakeX86SimDriver:
    framebuffer_flush_lag_ms = X86Sim.framebuffer_flush_lag_ms
    stale_frame_flush_ms = X86Sim.stale_frame_flush_ms

    def __init__(self, nodes_fn, *, semantic_click_ok=True, semantic_toggle_ok=False):
        self._nodes_fn = nodes_fn
        self._semantic_click_ok = semantic_click_ok
        self._semantic_toggle_ok = semantic_toggle_ok
        self.semantic_clicks = []
        self.semantic_toggles = []

    def capabilities(self):
        return {"tree.snapshot", "pointer.click", "screenshot.capture"}

    def try_semantic_click(self, node, snapshot, *, force=False):
        if not self._semantic_click_ok:
            return None
        self.semantic_clicks.append(node["id"])
        return {"ok": True, "source": "x86sim-native-element"}

    def try_semantic_toggle(self, node, snapshot):
        if not self._semantic_toggle_ok:
            return None
        self.semantic_toggles.append(node["id"])
        return {"ok": True, "source": "x86sim-switch-drag"}

    def execute(self, command, params):
        if command == "tree.snapshot":
            return {"nodes": self._nodes_fn(), "foreground_app": "com.example.vault"}
        if command == "pointer.click":
            return {"ok": True}
        raise AssertionError(f"Unexpected driver command: {command}")


class _ZeroLagDriver:
    def __init__(self, nodes_fn):
        self._nodes_fn = nodes_fn

    def capabilities(self):
        return {"tree.snapshot", "pointer.click", "screenshot.capture"}

    def execute(self, command, params):
        if command == "tree.snapshot":
            return {"nodes": self._nodes_fn(), "foreground_app": "com.example.app"}
        if command == "pointer.click":
            return {"ok": True}
        raise AssertionError(f"Unexpected driver command: {command}")


def _login_nodes():
    return [
        {"id": "e1", "role": "button", "label": "Login", "accessibility_id": "secret.type",
         "owner_app": "com.example.vault", "visible": True, "enabled": True,
         "bounds": {"x": 4, "y": 4, "width": 56, "height": 12}, "properties": {"clickable": True}},
        {"id": "e2", "role": "textbox", "label": "Username", "accessibility_id": "secret.username",
         "owner_app": "com.example.vault", "visible": True, "enabled": True,
         "bounds": {"x": 4, "y": 24, "width": 56, "height": 12}, "properties": {"editable": True}},
        {"id": "e3", "role": "textbox", "label": "Password", "accessibility_id": "secret.password",
         "owner_app": "com.example.vault", "visible": True, "enabled": True, "password": True,
         "value": "TOP_SECRET_SHOULD_NOT_AFFECT_FP",
         "bounds": {"x": 4, "y": 42, "width": 56, "height": 12},
         "properties": {"editable": True, "password": True}},
    ]


def _note_nodes():
    return [
        {"id": "e1", "role": "button", "label": "Note", "accessibility_id": "secret.type",
         "owner_app": "com.example.vault", "visible": True, "enabled": True,
         "bounds": {"x": 4, "y": 4, "width": 56, "height": 12}, "properties": {"clickable": True}},
        {"id": "e2", "role": "textbox", "label": "Title", "accessibility_id": "secret.title",
         "owner_app": "com.example.vault", "visible": True, "enabled": True,
         "bounds": {"x": 4, "y": 24, "width": 56, "height": 12}, "properties": {"editable": True}},
    ]


class Issue163X86SimStaleScreenshotTests(unittest.TestCase):
    def test_x86sim_declares_stale_frame_flush_budget(self):
        self.assertGreaterEqual(X86Sim.framebuffer_flush_lag_ms, 650)
        self.assertGreaterEqual(X86Sim.stale_frame_flush_ms, 1500)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_uimenu_dismissal_stale_prior_frame_flushes_after_long_client_wait(self):
        """Repro of #163: client polls tree.snapshot + sleeps (>2s) after UIMenu dismissal;
        simfb initially returns byte-identical Screen 06 before flushing Screen 07 at ~0.84s."""
        screen_06 = _solid_png(64, 64, (245, 245, 240))
        screen_07 = _solid_png(64, 64, (220, 238, 232))

        state = {"nodes": _login_nodes(), "frames": [screen_06] * 5, "idx": 0}

        def capture_fn():
            raw = state["frames"][min(state["idx"], len(state["frames"]) - 1)]
            state["idx"] += 1
            return raw

        clock = {"t": 100.0}

        def fake_mono():
            return clock["t"]

        def fake_sleep(dt):
            clock["t"] += dt

        driver = _FakeX86SimDriver(lambda: state["nodes"])
        auto = Automation(_FakeSession(capture_fn=capture_fn), driver)

        with patch("automation.time.monotonic", side_effect=fake_mono), \
                patch("automation.time.sleep", side_effect=fake_sleep):
            # Capture Screen 06 (Login form)
            st6, rep6 = auto.execute({
                "request_id": "shot-06",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500},
            })
            self.assertEqual(st6, 200, rep6)
            self.assertEqual(rep6["result"]["sha256"], hashlib.sha256(screen_06).hexdigest())
            self.assertEqual(auto.latest_screenshot, screen_06)

            # Semantic element.click on secret.type (UIMenu open + select Note)
            st_c, rep_c = auto.execute({
                "request_id": "click-type",
                "command": "element.click",
                "params": {"selector": {"accessibility_id": "secret.type"}},
            })
            self.assertEqual(st_c, 200, rep_c)
            self.assertEqual(driver.semantic_clicks, ["e1"])

            # Simulate client-side tree.snapshot polling + sleep burning 2.5s (> framebuffer_flush_lag_ms=650ms)
            state["nodes"] = _note_nodes()
            clock["t"] += 1.0
            st_t, _ = auto.execute({"request_id": "snap-note", "command": "tree.snapshot", "params": {}})
            self.assertEqual(st_t, 200)
            clock["t"] += 1.5  # total 2.5s since click, 1.5s since tree.snapshot

            # Now simfb returns 7 stale copies of Screen 06 (~0.84s) before flushing Screen 07!
            state["frames"] = [screen_06] * 7 + [screen_07] * 6
            state["idx"] = 0

            st7, rep7 = auto.execute({
                "request_id": "shot-07",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500},
            })

        self.assertEqual(st7, 200, rep7)
        self.assertTrue(rep7["result"]["stable"])
        self.assertFalse(rep7["result"]["timed_out"])
        self.assertEqual(rep7["result"]["sha256"], hashlib.sha256(screen_07).hexdigest())
        self.assertEqual(auto.latest_screenshot, screen_07)
        self.assertNotEqual(rep7["result"]["sha256"], rep6["result"]["sha256"])

    @unittest.skipIf(Image is None, "Pillow required")
    def test_subtle_visual_change_below_mean_threshold_still_breaks_out_of_stale_prior(self):
        """Even when the fresh frame differs only in a small control (64x64 mean diff < threshold),
        transitioning off byte-identical prior_png must re-settle past an intermediate subtle frame
        and return the final settled frame."""
        screen_06 = _solid_png(64, 64, (240, 240, 240))
        screen_07_mid = _subtle_variant_png(64, 64, (240, 240, 240), (140, 140, 140))
        screen_07_final = _subtle_variant_png(64, 64, (240, 240, 240), (20, 90, 80))
        self.assertNotEqual(screen_06, screen_07_mid)
        self.assertNotEqual(screen_07_mid, screen_07_final)

        state = {"frames": [screen_06] * 4, "idx": 0}
        clock = {"t": 200.0}

        def capture_fn():
            raw = state["frames"][min(state["idx"], len(state["frames"]) - 1)]
            state["idx"] += 1
            return raw

        driver = _FakeX86SimDriver(_login_nodes)
        auto = Automation(_FakeSession(capture_fn=capture_fn), driver)

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            st6, _ = auto.execute({
                "request_id": "s6",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500, "bind_snapshot": False},
            })
            self.assertEqual(st6, 200)
            auto.execute({"request_id": "clk", "command": "pointer.click", "params": {"x": 10, "y": 10}})
            clock["t"] += 2.0

            # 5 stale copies of screen_06, then 1 subtle transition frame (mid), then settled final
            state["frames"] = [screen_06] * 5 + [screen_07_mid] + [screen_07_final] * 6
            state["idx"] = 0
            st7, rep7 = auto.execute({
                "request_id": "s7",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500, "threshold": 2, "bind_snapshot": False},
            })

        self.assertEqual(st7, 200, rep7)
        self.assertTrue(rep7["result"]["stable"])
        self.assertGreaterEqual(rep7["result"]["frames_sampled"], 9)
        self.assertEqual(rep7["result"]["sha256"], hashlib.sha256(screen_07_final).hexdigest())
        self.assertEqual(auto.latest_screenshot, screen_07_final)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_wait_stable_zero_waits_past_stale_prior_frame_and_fast_paths_fresh_frame(self):
        screen_a = _solid_png(64, 64, (10, 20, 30))
        screen_b = _solid_png(64, 64, (180, 200, 220))
        screen_c = _solid_png(64, 64, (80, 120, 160))

        state = {"frames": [screen_a], "idx": 0}
        clock = {"t": 300.0}

        def capture_fn():
            raw = state["frames"][min(state["idx"], len(state["frames"]) - 1)]
            state["idx"] += 1
            return raw

        auto = Automation(_FakeSession(capture_fn=capture_fn), _FakeX86SimDriver(_login_nodes))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            st1, rep1 = auto.execute({
                "request_id": "w0-1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": False},
            })
            self.assertEqual(st1, 200)
            self.assertEqual(rep1["result"]["frames_sampled"], 1)

            # Mutate UI, then simulate 3 stale reads before screen_b arrives
            auto.execute({"request_id": "w0-clk1", "command": "pointer.click", "params": {"x": 5, "y": 5}})
            state["frames"] = [screen_a, screen_a, screen_a, screen_b]
            state["idx"] = 0
            st2, rep2 = auto.execute({
                "request_id": "w0-2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "timeout_ms": 3500, "bind_snapshot": False},
            })
            self.assertEqual(st2, 200)
            self.assertEqual(rep2["result"]["sha256"], hashlib.sha256(screen_b).hexdigest())
            self.assertEqual(rep2["result"]["frames_sampled"], 4)

            # When next capture is ALREADY fresh on frame 1 -> zero extra polling!
            auto.execute({"request_id": "w0-clk2", "command": "pointer.click", "params": {"x": 5, "y": 5}})
            state["frames"] = [screen_c]
            state["idx"] = 0
            st3, rep3 = auto.execute({
                "request_id": "w0-3",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "timeout_ms": 3500, "bind_snapshot": False},
            })
            self.assertEqual(st3, 200)
            self.assertEqual(rep3["result"]["sha256"], hashlib.sha256(screen_c).hexdigest())
            self.assertEqual(rep3["result"]["frames_sampled"], 1)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_tree_snapshot_change_without_mutation_triggers_stale_flush_and_ignores_password_value(self):
        screen_a = _solid_png(64, 64, (40, 40, 40))
        screen_b = _solid_png(64, 64, (200, 200, 200))
        state = {"nodes": _login_nodes(), "frames": [screen_a], "idx": 0}
        clock = {"t": 400.0}

        def capture_fn():
            raw = state["frames"][min(state["idx"], len(state["frames"]) - 1)]
            state["idx"] += 1
            return raw

        auto = Automation(_FakeSession(capture_fn=capture_fn), _FakeX86SimDriver(lambda: state["nodes"]))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            auto.execute({
                "request_id": "t-shot-1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            epoch_after_shot1 = auto._ui_state_epoch

            # Changing only a password field's value must NOT bump epoch or hash secret bytes
            pw_mutated = _login_nodes()
            pw_mutated[2]["value"] = "DIFFERENT_SECRET_VALUE"
            state["nodes"] = pw_mutated
            auto.execute({"request_id": "t-snap-pw", "command": "tree.snapshot", "params": {}})
            self.assertEqual(auto._ui_state_epoch, epoch_after_shot1)

            # Switching query scope (e.g. scope="all") for the first time must NOT falsely bump epoch
            auto.execute({"request_id": "t-snap-all", "command": "tree.snapshot", "params": {"scope": "all"}})
            self.assertEqual(auto._ui_state_epoch, epoch_after_shot1)

            # Consecutive screenshot with no UI change -> 0 extra wait!
            state["frames"] = [screen_a]
            state["idx"] = 0
            st_same, rep_same = auto.execute({
                "request_id": "t-shot-same",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            self.assertEqual(st_same, 200)
            self.assertEqual(rep_same["result"]["frames_sampled"], 1)

            # Async screen transition observed only via tree.snapshot (no click!) -> bumps epoch
            state["nodes"] = _note_nodes()
            auto.execute({"request_id": "t-snap-note", "command": "tree.snapshot", "params": {}})
            self.assertGreater(auto._ui_state_epoch, auto._last_screenshot_epoch)

            state["frames"] = [screen_a, screen_a, screen_b]
            state["idx"] = 0
            st_fresh, rep_fresh = auto.execute({
                "request_id": "t-shot-2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "timeout_ms": 3500, "bind_snapshot": False},
            })
            self.assertEqual(st_fresh, 200)
            self.assertEqual(rep_fresh["result"]["sha256"], hashlib.sha256(screen_b).hexdigest())
            self.assertEqual(rep_fresh["result"]["frames_sampled"], 3)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_noop_click_bounded_stale_wait_still_reports_stable_not_timed_out(self):
        """If a tap truly results in the exact same screen, stale wait is bounded and exits stable=True."""
        screen_a = _solid_png(64, 64, (90, 100, 110))
        clock = {"t": 500.0}
        auto = Automation(_FakeSession(capture_fn=lambda: screen_a), _FakeX86SimDriver(_login_nodes))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            auto.execute({
                "request_id": "noop-1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": False},
            })
            auto.execute({"request_id": "noop-clk", "command": "pointer.click", "params": {"x": 2, "y": 2}})
            clock["t"] += 3.0
            st, rep = auto.execute({
                "request_id": "noop-2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500, "bind_snapshot": False},
            })

        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["stable"])
        self.assertFalse(rep["result"]["timed_out"])
        # Bounded at stale_frame_flush_ms (2000ms), well below timeout_ms (3500ms)
        self.assertGreaterEqual(rep["result"]["elapsed_ms"], 2000.0)
        self.assertLess(rep["result"]["elapsed_ms"], 2500.0)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_zero_lag_driver_has_zero_stale_flush_overhead(self):
        """Non-x86sim drivers (Android, Desktop, physical iOS) never incur stale-frame polling."""
        screen_a = _solid_png(64, 64, (12, 34, 56))
        calls = {"n": 0}

        def capture_fn():
            calls["n"] += 1
            return screen_a

        clock = {"t": 600.0}
        auto = Automation(_FakeSession(target="android", capture_fn=capture_fn), _ZeroLagDriver(_login_nodes))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            auto.execute({
                "request_id": "zl-1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": False},
            })
            auto.execute({"request_id": "zl-clk", "command": "pointer.click", "params": {"x": 10, "y": 10}})
            calls["n"] = 0
            st, rep = auto.execute({
                "request_id": "zl-2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": False},
            })

        self.assertEqual(st, 200)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(rep["result"]["frames_sampled"], 1)
        self.assertEqual(auto._last_tree_fingerprints, {})

    @unittest.skipIf(Image is None, "Pillow required")
    def test_semantic_click_and_toggle_update_transition_timestamp_via_direct_dispatch(self):
        """Semantic try_semantic_click / try_semantic_toggle fast-paths must update _last_ui_transition_at
        and _ui_state_epoch even when invoked via direct dispatch()."""
        old_frame = _solid_png(64, 64, (30, 30, 30))
        new_frame = _solid_png(64, 64, (230, 230, 230))
        frames = [old_frame] * 5 + [new_frame] * 5
        idx = {"n": 0}
        clock = {"t": 700.0}
        toggle_state = {"checked": False}

        def nodes_fn():
            return [
                *_login_nodes(),
                {"id": "sw1", "role": "switch", "label": "Lock", "accessibility_id": "vault.lock",
                 "owner_app": "com.example.vault", "visible": True, "enabled": True,
                 "value": "1" if toggle_state["checked"] else "0",
                 "bounds": {"x": 4, "y": 54, "width": 56, "height": 10},
                 "properties": {"checked": toggle_state["checked"], "clickable": True}},
            ]

        class _ToggleDriver(_FakeX86SimDriver):
            def try_semantic_toggle(self, node, snapshot):
                toggle_state["checked"] = not toggle_state["checked"]
                return super().try_semantic_toggle(node, snapshot)

        def capture_fn():
            raw = frames[min(idx["n"], len(frames) - 1)]
            idx["n"] += 1
            return raw

        driver = _ToggleDriver(nodes_fn, semantic_click_ok=True, semantic_toggle_ok=True)
        auto = Automation(_FakeSession(capture_fn=capture_fn), driver)

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            ep0 = auto._ui_state_epoch
            res_c = auto.dispatch("element.click", {"selector": {"accessibility_id": "secret.type"}})
            self.assertTrue(res_c["ok"])
            self.assertEqual(driver.semantic_clicks, ["e1"])
            self.assertEqual(auto._last_ui_transition_at, 700.0)
            self.assertGreater(auto._ui_state_epoch, ep0)

            clock["t"] = 705.0
            ep1 = auto._ui_state_epoch
            res_t = auto.dispatch("element.toggle", {"selector": {"accessibility_id": "vault.lock"}})
            self.assertTrue(res_t["toggled"])
            self.assertEqual(driver.semantic_toggles, ["sw1"])
            self.assertEqual(auto._last_ui_transition_at, 705.0)
            self.assertGreater(auto._ui_state_epoch, ep1)

            # First screenshot (prior_png is None) waits past framebuffer_flush_lag_ms=650ms
            res_s = auto.dispatch("screenshot.capture", {"wait_stable_ms": 200, "timeout_ms": 3000, "bind_snapshot": False})

        self.assertEqual(res_s["sha256"], hashlib.sha256(new_frame).hexdigest())

    def test_mock_and_magicmock_drivers_return_zero_flush_budgets_without_error(self):
        """Unspecced Mock() / MagicMock() drivers must never raise TypeError or enable stale waits."""
        for drv_cls in (Mock, MagicMock):
            drv = drv_cls()
            drv.capabilities.return_value = {"tree.snapshot"}
            drv.execute.return_value = {"nodes": _login_nodes()}
            auto = Automation(_FakeSession(), drv)
            self.assertEqual(auto._driver_flush_budgets(), (0.0, 0.0))
            snap = auto.capture_tree()
            self.assertEqual(len(snap["nodes"]), 3)
            self.assertEqual(auto._last_tree_fingerprints, {})

        # Non-finite or bool attributes also safely clamp to 0.0
        bad = Mock(framebuffer_flush_lag_ms=True, stale_frame_flush_ms=float("nan"))
        self.assertEqual(Automation(_FakeSession(), bad)._driver_flush_budgets(), (0.0, 0.0))

    @unittest.skipIf(Image is None, "Pillow required")
    def test_region_capture_and_oscillating_subthreshold_caret_do_not_timeout(self):
        """Changes outside a region on a zero-lag driver and oscillating sub-threshold frames
        on x86sim must still settle cleanly without resetting stable_since forever."""
        base = _solid_png(64, 64, (240, 240, 240))
        variant = _subtle_variant_png(64, 64, (240, 240, 240), (10, 10, 10))
        # Oscillates base <-> variant faster than wait_stable_ms (200ms)
        seq = [base, variant, base, variant, base, variant, base, variant, base, variant]

        for drv in (_ZeroLagDriver(_login_nodes), _FakeX86SimDriver(_login_nodes)):
            idx = {"n": 0}
            clock = {"t": 900.0}

            def capture_fn():
                raw = seq[idx["n"] % len(seq)]
                idx["n"] += 1
                return raw

            auto = Automation(_FakeSession(capture_fn=capture_fn), drv)
            with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                    patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
                auto.execute({
                    "request_id": "osc-1",
                    "command": "screenshot.capture",
                    "params": {"wait_stable_ms": 0, "bind_snapshot": False},
                })
                auto.execute({"request_id": "osc-clk", "command": "pointer.click", "params": {"x": 5, "y": 5}})
                clock["t"] += 2.0
                idx["n"] = 0
                st, rep = auto.execute({
                    "request_id": "osc-2",
                    "command": "screenshot.capture",
                    "params": {
                        "wait_stable_ms": 200, "timeout_ms": 1500, "threshold": 2,
                        "region": {"x": 16, "y": 16, "width": 32, "height": 32},
                        "bind_snapshot": False,
                    },
                })
            self.assertEqual(st, 200, rep)
            self.assertTrue(rep["result"]["stable"], f"Oscillating sub-threshold frame timed out on {type(drv).__name__}")
            self.assertFalse(rep["result"]["timed_out"])

    @unittest.skipIf(Image is None, "Pillow required")
    def test_bind_snapshot_preserves_async_tree_change_when_png_was_still_stale_prior(self):
        """If bind_snapshot=True observes an async tree transition while png == prior_png,
        _last_screenshot_epoch must not swallow it for the next capture."""
        screen_a = _solid_png(64, 64, (40, 40, 40))
        screen_b = _solid_png(64, 64, (210, 210, 210))
        state = {"nodes": _login_nodes(), "frames": [screen_a], "idx": 0}
        clock = {"t": 1000.0}

        def capture_fn():
            raw = state["frames"][min(state["idx"], len(state["frames"]) - 1)]
            state["idx"] += 1
            return raw

        auto = Automation(_FakeSession(capture_fn=capture_fn), _FakeX86SimDriver(lambda: state["nodes"]))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            auto.execute({
                "request_id": "bs-1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            # Async transition changes the tree without a prior tree.snapshot or click
            state["nodes"] = _note_nodes()
            state["frames"] = [screen_a]
            state["idx"] = 0
            auto.execute({
                "request_id": "bs-2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            # bind_snapshot saw Note while png was still screen_a -> epoch must stay ahead of _last_screenshot_epoch
            self.assertGreater(auto._ui_state_epoch, auto._last_screenshot_epoch)

            state["frames"] = [screen_a, screen_a, screen_b]
            state["idx"] = 0
            st3, rep3 = auto.execute({
                "request_id": "bs-3",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "timeout_ms": 3500, "bind_snapshot": True},
            })
            self.assertEqual(st3, 200)
            self.assertEqual(rep3["result"]["sha256"], hashlib.sha256(screen_b).hexdigest())
            self.assertEqual(auto._last_screenshot_epoch, auto._ui_state_epoch)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_varying_snapshot_limit_does_not_trigger_false_stale_wait(self):
        """Alternating tree.snapshot(limit=1) and bind_snapshot (limit=2500) must not collide."""
        screen_a = _solid_png(64, 64, (70, 80, 90))
        clock = {"t": 1100.0}
        auto = Automation(_FakeSession(capture_fn=lambda: screen_a), _FakeX86SimDriver(_login_nodes))

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            auto.execute({
                "request_id": "lim-s1",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            ep = auto._ui_state_epoch
            auto.execute({"request_id": "lim-t1", "command": "tree.snapshot", "params": {"limit": 1}})
            self.assertEqual(auto._ui_state_epoch, ep)
            st2, rep2 = auto.execute({
                "request_id": "lim-s2",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 0, "bind_snapshot": True},
            })
            self.assertEqual(st2, 200)
            self.assertEqual(rep2["result"]["frames_sampled"], 1)

    def test_verified_replace_marks_transition_even_when_raising(self):
        """X86Sim replace_text fast-path must bump _ui_state_epoch even on direct dispatch or error."""
        class _ReplaceDriver(_FakeX86SimDriver):
            def replace_text(self, params, *, target=None):
                raise CommandError("text_mismatch", "field did not match", 422)

        auto = Automation(_FakeSession(), _ReplaceDriver(_login_nodes))
        ep0 = auto._ui_state_epoch
        with self.assertRaises(CommandError):
            auto.dispatch("text.replace", {"selector": {"accessibility_id": "secret.username"}, "text": "abc"})
        self.assertGreater(auto._ui_state_epoch, ep0)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_synthetic_x86sim_capture_end_to_end_recovers_from_simfb_lazy_hold(self):
        """Exercises real X86Sim.capture() with a mocked x86sim CLI returning stale simfb frames first."""
        raw_06 = _solid_png(128, 128, (250, 248, 240))
        raw_07 = _solid_png(128, 128, (210, 235, 225))
        cli_frames = [raw_06] * 4
        shot_idx = {"n": 0}

        def fake_run(*args, timeout=30, retryable=False, stdin=None):
            if args[0] == "screenshot":
                data = cli_frames[min(shot_idx["n"], len(cli_frames) - 1)]
                shot_idx["n"] += 1
                Path(args[1]).write_bytes(data)
                return args[1] + "\n"
            return ""

        drv = object.__new__(X86Sim)
        drv.app_ids = frozenset({"com.passvault.ios.debug"})
        drv.install_paths = {}
        drv.device = "passvault-ui"
        drv.secure_field_ids = frozenset()
        drv.native_secure_focus = False
        drv.native_details = False
        drv.disable_ocr = True
        drv.target_text = True
        drv.text_command = "type"
        drv.direct_tap = False
        drv.switch_drag = False
        drv.viewport = (64, 64)
        drv.capture_size = (128, 128)
        drv._run = fake_run
        drv._native_focus = lambda _s, _f, *, allow_unfocused=False: None
        drv._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1, "phone": "passvault-ui", "front": ["com.passvault.ios.debug"],
            "locked": False, "screen": [64, 64], "elements": [],
        }

        clock = {"t": 800.0}
        auto = Automation(_FakeSession(size=(64, 64), capture_fn=drv.capture), drv)

        with patch("automation.time.monotonic", side_effect=lambda: clock["t"]), \
                patch("automation.time.sleep", side_effect=lambda dt: clock.__setitem__("t", clock["t"] + dt)):
            st6, rep6 = auto.execute({
                "request_id": "x86-s6",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500, "bind_snapshot": False},
            })
            self.assertEqual(st6, 200)
            hash_06 = rep6["result"]["sha256"]

            # Tap menu item and burn 2.2s in client wait
            auto.execute({"request_id": "x86-tap", "command": "pointer.click", "params": {"x": 20, "y": 20}})
            clock["t"] += 2.2

            # simfb lazy_hold returns 6 stale copies of raw_06 before flushing raw_07
            cli_frames[:] = [raw_06] * 6 + [raw_07] * 5
            shot_idx["n"] = 0
            st7, rep7 = auto.execute({
                "request_id": "x86-s7",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 200, "timeout_ms": 3500, "bind_snapshot": False},
            })

        self.assertEqual(st7, 200, rep7)
        self.assertTrue(rep7["result"]["stable"])
        self.assertNotEqual(rep7["result"]["sha256"], hash_06)
        self.assertEqual(hashlib.sha256(auto.latest_screenshot).hexdigest(), rep7["result"]["sha256"])


if __name__ == "__main__":
    unittest.main()
