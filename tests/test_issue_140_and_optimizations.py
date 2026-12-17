"""Regression tests for issue #140 and cross-platform v5.5.0 optimizations."""

from __future__ import annotations

import io
from pathlib import Path
import struct
import sys
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from automation import Automation  # noqa: E402
from contract import CommandError  # noqa: E402
from ios_x86sim import X86Sim  # noqa: E402
from ios_xctest import IosXCTestDriver  # noqa: E402
from live import FrameEncoder  # noqa: E402
from mobile_driver import parse_daemon_tree  # noqa: E402
from semantics import evaluate_node_expectation, match_node  # noqa: E402
from session import Desktop  # noqa: E402
from snapshot_engine import _compute_depths, build_compact_snapshot, clean_text  # noqa: E402
from workflow import compile_workflow  # noqa: E402

try:
    from PIL import Image
except ImportError:  # pragma: no cover - stdlib-only CI job
    Image = None


def _solid_png(width: int, height: int, color: tuple[int, int, int], *, mode: str = "RGB") -> bytes:
    assert Image is not None
    img = Image.new(mode, (width, height), color)
    buf = io.BytesIO()
    img.save(buf, "PNG", compress_level=1)
    return buf.getvalue()


class _FakeSession:
    def __init__(self, target="ios", size=(393, 852), capture_fn=None):
        self.target = target
        self.size = size
        self.deadline = time.monotonic() + 30.0
        self.cancelled = False
        self._capture_fn = capture_fn

    def is_expired(self):
        return False

    def capture(self):
        return self._capture_fn()


def _make_x86sim(
    *,
    elements_fn=None,
    run_fn=None,
    native_focus_fn=None,
    viewport=(393, 852),
    capture_size=(1179, 2556),
    direct_tap=False,
):
    drv = object.__new__(X86Sim)
    drv.app_ids = frozenset({"dev.example.app"})
    drv.install_paths = {}
    drv.device = "ci-device"
    drv.secure_field_ids = frozenset()
    drv.native_secure_focus = False
    drv.native_details = False
    drv.disable_ocr = False
    drv.target_text = True
    drv.text_command = "type"
    drv.direct_tap = direct_tap
    drv.viewport = viewport
    drv.capture_size = capture_size
    if elements_fn is not None:
        drv._snapshot = lambda *, native_details=False, timeout=30: {
            "schema": 1,
            "phone": "ci-device",
            "front": ["dev.example.app"],
            "locked": False,
            "screen": list(drv.viewport or (393, 852)),
            "elements": elements_fn(),
        }
    drv._native_focus = native_focus_fn or (lambda _s, _f, *, allow_unfocused=False: None)
    drv._run = run_fn or (lambda *args, timeout=30, retryable=False, stdin=None: "")
    return drv


class Issue140X86SimParityTests(unittest.TestCase):
    def test_capabilities_include_scroll_rotate_and_orientation(self):
        caps = _make_x86sim().capabilities()
        for cmd in ("pointer.scroll", "device.rotate", "device.orientation"):
            self.assertIn(cmd, caps)

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_pointer_click_supports_hold_ms(self):
        calls = []
        drv = _make_x86sim(run_fn=lambda *a, **kw: calls.append(a) or "")

        # hold_ms >= 100 dispatches to x86sim long-press
        res = drv.execute("pointer.click", {"x": 200, "y": 400, "hold_ms": 120})
        self.assertTrue(res["ok"])
        self.assertEqual(calls[-1], ("long-press", "200 400", "--ms", "120", "--after", "none"))

        # Short hold_ms (0 < hold_ms < 100) dispatches to regular tap (never 400)
        res2 = drv.execute("pointer.click", {"x": 150, "y": 300, "hold_ms": 50})
        self.assertTrue(res2["ok"])
        self.assertEqual(calls[-1], ("tap", "150 300", "--after", "none"))

        # Non-left button still rejected
        with self.assertRaises(CommandError) as err:
            drv.execute("pointer.click", {"x": 150, "y": 300, "button": "right"})
        self.assertEqual(err.exception.code, "invalid_arguments")

    def test_keyboard_press_escape_and_navigation_keys_without_text_focus(self):
        calls = []
        # No focused text fields in snapshot
        drv = _make_x86sim(elements_fn=lambda: [], run_fn=lambda *a, **kw: calls.append(a) or "")

        for keys, expected_usage in (
            (["ESCAPE"], "41"),
            (["escape"], "41"),
            (["esc"], "41"),
            (["Tab"], "43"),
            (["Space"], "44"),
            (["ArrowDown"], "81"),
            (["up"], "82"),
            (["Left"], "80"),
            (["right"], "79"),
            (["Home"], "74"),
            (["PageDown"], "78"),
        ):
            with self.subTest(keys=keys):
                self.assertEqual(drv.execute("keyboard.press", {"keys": keys}), {"ok": True})
                self.assertEqual(calls[-1], ("key", expected_usage))

        # Editing/submit keys still require a focused plain text field
        with self.assertRaises(CommandError) as err:
            drv.execute("keyboard.press", {"keys": ["Return"]})
        self.assertEqual(err.exception.status, 422)

    def test_keyboard_press_backspace_and_return_on_focused_plain_field(self):
        calls = []
        focused_field = [{
            "ref": "e1", "app": "dev.example.app", "pid": 100, "oid": "o1",
            "role": "textfield", "label": "Query", "focused": True, "enabled": True,
            "frame": [20, 100, 300, 44],
        }]
        drv = _make_x86sim(elements_fn=lambda: focused_field, run_fn=lambda *a, **kw: calls.append(a) or "")
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["RETURN"]}), {"ok": True})
        self.assertEqual(calls[-1], ("key", "40"))
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["Backspace"]}), {"ok": True})
        self.assertEqual(calls[-1], ("key", "42"))
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["Delete"]}), {"ok": True})
        self.assertEqual(calls[-1], ("key", "76"))

    def test_pointer_scroll_dispatches_clamped_swipe(self):
        calls = []
        drv = _make_x86sim(
            viewport=(393, 852),
            capture_size=(786, 1704),
            run_fn=lambda *a, **kw: calls.append(a) or "",
        )
        res = drv.execute("pointer.scroll", {"x": 200, "y": 500, "dx": 0, "dy": 3})
        self.assertEqual(res, {"ok": True})
        # end_y = 500 - 3*64 = 308; 2x pixel scale -> (400, 1000) -> (400, 616)
        self.assertEqual(calls[-1], ("swipe", "400", "1000", "400", "616", "400"))

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_device_rotate_and_orientation(self):
        state = {"orient": "portrait", "calls": []}

        def run(*args, timeout=30, retryable=False, stdin=None):
            state["calls"].append(args)
            if args[0] == "orientation":
                if len(args) > 1:
                    state["orient"] = args[1]
                return state["orient"] + "\n"
            if args[0] == "rotate":
                state["orient"] = "landscapeLeft" if args[1] == "left" else "landscapeRight"
                return ""
            return ""

        drv = _make_x86sim(viewport=(393, 852), capture_size=(1179, 2556), run_fn=run)

        def snap(*, native_details=False, timeout=30):
            drv.viewport = (852, 393) if "landscape" in state["orient"].lower() else (393, 852)
            return {"schema": 1, "phone": "ci-device", "front": ["dev.example.app"], "elements": []}

        drv._snapshot = snap

        rot = drv.execute("device.rotate", {"direction": "left", "wait_settled_ms": 1200})
        self.assertEqual(rot["direction"], "left")
        self.assertEqual(rot["previous_orientation"], "portrait")
        self.assertEqual(rot["orientation"], "landscape_left")
        self.assertEqual(rot["viewport"], [852, 393])
        self.assertTrue(rot["verified"])
        self.assertFalse(rot["orientation_locked"])
        self.assertIsNone(drv.capture_size)
        self.assertIn(("rotate", "left"), state["calls"])

        ori = drv.execute("device.orientation", {"orientation": "portrait", "wait_settled_ms": 1200})
        self.assertEqual(ori["requested"], "portrait")
        self.assertEqual(ori["orientation"], "portrait")
        self.assertEqual(ori["viewport"], [393, 852])
        self.assertTrue(ori["verified"])
        self.assertIn(("orientation", "portrait"), state["calls"])

        cur = drv.execute("device.orientation", {"orientation": "current"})
        self.assertEqual(cur["orientation"], "portrait")
        self.assertTrue(cur["verified"])

    @unittest.skipIf(Image is None, "Pillow required for screenshot stability test")
    def test_capture_stable_screenshot_waits_past_software_flush_lag_after_wait(self):
        old_frame = _solid_png(64, 64, (20, 20, 20))
        new_frame = _solid_png(64, 64, (220, 230, 240))
        # Frames 0-4 (through t=+0.48s, > wait_stable_ms=250ms) are still the pre-navigation framebuffer;
        # frame 5+ (at t=+0.60s, within framebuffer_flush_lag_ms=650ms) is the newly rendered screen.
        frames = [old_frame] * 5 + [new_frame] * 6
        idx = {"n": 0}

        def capture_fn():
            raw = frames[min(idx["n"], len(frames) - 1)]
            idx["n"] += 1
            return raw

        class _LagDriver:
            framebuffer_flush_lag_ms = 650

            def capabilities(self):
                return {"tree.snapshot", "screenshot.capture"}

            def execute(self, command, params):
                return {"nodes": [{"id": "root", "role": "window", "name": "Next", "visible": True, "enabled": True,
                                   "bounds": {"x": 0, "y": 0, "width": 64, "height": 64}, "properties": {}}]}

        session = _FakeSession(size=(64, 64), capture_fn=capture_fn)
        session.deadline = 1e12
        auto = Automation(session, _LagDriver())

        clock = {"t": 100.0}

        def fake_mono():
            return clock["t"]

        def fake_sleep(dt):
            clock["t"] += dt

        with patch("automation.time.monotonic", side_effect=fake_mono), \
                patch("automation.time.sleep", side_effect=fake_sleep):
            # Simulate element.wait(..., state="absent") finishing right before screenshot.capture
            st_w, _ = auto.execute({
                "request_id": "wait-absent",
                "command": "element.wait",
                "params": {"selector": {"label": "OldScreen"}, "state": "absent", "timeout_ms": 1000},
            })
            self.assertEqual(st_w, 200)
            st_s, rep_s = auto.execute({
                "request_id": "shot-after-wait",
                "command": "screenshot.capture",
                "params": {"wait_stable_ms": 250, "timeout_ms": 3000, "bind_snapshot": False},
            })
        self.assertEqual(st_s, 200, rep_s)
        self.assertTrue(rep_s["result"]["stable"])
        # Must capture the flushed NEW screen, not the stale pre-navigation screen!
        import hashlib
        self.assertEqual(rep_s["result"]["sha256"], hashlib.sha256(new_frame).hexdigest())


class CrossPlatformOptimizationTests(unittest.TestCase):
    @unittest.skipIf(Image is None, "Pillow required")
    def test_x86sim_capture_skips_redundant_snapshot_and_reencode_when_size_matches(self):
        raw_png = _solid_png(393, 852, (40, 80, 120))
        snap_calls = {"n": 0}

        def run(*args, timeout=30, retryable=False, stdin=None):
            if args[0] == "screenshot":
                Path(args[1]).write_bytes(raw_png)
            return ""

        drv = _make_x86sim(viewport=None, capture_size=None, run_fn=run)

        def fake_snapshot(*, native_details=False, timeout=30):
            snap_calls["n"] += 1
            drv.viewport = (393, 852)
            return {"schema": 1, "screen": [393, 852], "elements": []}

        drv._snapshot = fake_snapshot

        first = drv.capture()
        second = drv.capture()
        self.assertEqual(first, raw_png)
        self.assertEqual(second, raw_png)
        # Snapshot only ran once on cold capture, skipped on warm capture!
        self.assertEqual(snap_calls["n"], 1)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_ios_xctest_capture_zero_copy_fast_path_when_png_matches_viewport(self):
        raw_png = _solid_png(390, 844, (10, 20, 30))
        client = MagicMock()
        client.screenshot.return_value = raw_png
        mobile = Mock(is_physical_ios=False, device="sim-1")
        drv = object.__new__(IosXCTestDriver)
        drv.client = client
        drv.mobile = mobile
        drv.viewport = (390, 844)
        drv.capture_size = (390, 844)
        drv.active_bundle_id = "dev.example.app"

        with patch("PIL.Image.open", side_effect=AssertionError("Should not decode PNG on exact viewport match")):
            out = drv.capture()
        self.assertEqual(out, raw_png)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_desktop_capture_macos_prefers_quartz_frame_and_fast_png(self):
        drv = object.__new__(Desktop)
        drv.target = "macos"
        quartz = MagicMock()
        bounds = Mock()
        bounds.size = Mock(width=400, height=300)
        quartz.CGDisplayBounds.return_value = bounds
        drv.quartz = quartz
        drv.quartz_frame = Mock(return_value=Image.new("RGB", (800, 600), (15, 25, 35)))

        with patch("PIL.ImageGrab.grab", side_effect=AssertionError("Should use quartz_frame before ImageGrab")):
            raw = drv.capture()
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(struct.unpack(">II", raw[16:24]), (400, 300))

    def test_clean_text_ascii_fast_path_matches_unicode_and_bidi(self):
        self.assertEqual(clean_text("Settings"), "Settings")
        self.assertEqual(clean_text("Save Changes"), "Save Changes")
        self.assertEqual(clean_text("  multi   space\t\nline  "), "multi space line")
        self.assertEqual(clean_text("a\x00b\x1fc"), "a b c")
        self.assertEqual(clean_text("\u200bمرحبا\u202e بالعالم\ufeff"), "مرحبا بالعالم")
        self.assertEqual(clean_text("Cafe\u0301"), "Caf\u00e9")
        self.assertEqual(clean_text(""), "")
        self.assertEqual(clean_text(None), "")

    def test_compact_snapshot_memoized_depths_and_preorder_on_large_tree(self):
        nodes = [{
            "id": "n0", "role": "window", "name": "Root", "visible": True, "enabled": True,
            "bounds": {"x": 0, "y": 0, "width": 400, "height": 800}, "properties": {},
        }]
        # Build a 600-node tree with nested structural containers and interactive leaves
        for i in range(1, 600):
            parent = f"n{(i - 1) // 3}"
            is_leaf = i >= 200
            nodes.append({
                "id": f"n{i}",
                "parent_id": parent,
                "role": "button" if is_leaf else "view",
                "label": f"Item {i}" if is_leaf else "",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 10, "y": 10 + (i % 50) * 12, "width": 120, "height": 20},
                "properties": {"clickable": is_leaf},
            })
        depths = _compute_depths(nodes)
        self.assertEqual(depths["n0"], 0)
        self.assertEqual(depths["n1"], 1)
        self.assertEqual(depths["n4"], 2)

        t0 = time.monotonic()
        res = build_compact_snapshot({"snapshot_id": "perf-1", "nodes": nodes}, viewport=(400, 800), generation=1)
        elapsed_ms = (time.monotonic() - t0) * 1000
        self.assertEqual(len(res["nodes"]), 401)
        self.assertLess(elapsed_ms, 500.0)

    @unittest.skipIf(Image is None, "Pillow required")
    def test_live_frame_encoder_rgba_downscale_before_convert(self):
        enc = FrameEncoder()
        rgba = Image.new("RGBA", (1920, 1080), (100, 150, 200, 255))
        frame = enc.encode(rgba, max_edge=640, quality=70)
        self.assertIsNotNone(frame)
        self.assertEqual(frame["image"].mode, "RGB")
        self.assertLessEqual(max(frame["size"]), 640)
        # Unchanged frame skips cleanly
        self.assertIsNone(enc.encode(rgba, max_edge=640, quality=70))

    def test_parse_daemon_tree_android_role_fast_path(self):
        payload = {
            "windows": [{"id": "w1", "title": "Main", "owner_app": "com.example", "active": True, "z_order": 1}],
            "nodes": [
                {"id": "1", "class": "android.widget.Button", "text": "Go", "clickable": True, "visible": True,
                 "bounds": {"x": 0, "y": 0, "width": 100, "height": 40}},
                {"id": "2", "class": "com.custom.FancyToggleWidget", "checkable": True, "visible": True,
                 "bounds": {"x": 0, "y": 50, "width": 100, "height": 40}},
            ],
        }
        tree = parse_daemon_tree(payload)
        roles = {n["id"]: n["role"] for n in tree["nodes"]}
        self.assertEqual(roles["1"], "button")
        self.assertEqual(roles["2"], "checkbox")


class Issue142X86SimResourceIdAndKeyboardParityTests(unittest.TestCase):
    def test_tree_populates_resource_id_and_redacts_secure_fields(self):
        elements = [
            {
                "ref": "e1", "app": "dev.example.app", "pid": 100, "oid": "o1",
                "role": "textfield", "label": "Message Kira", "id": "chat.composer.input",
                "focused": False, "enabled": True, "frame": [16, 700, 360, 44],
            },
            {
                "ref": "e2", "app": "dev.example.app", "pid": 100, "oid": "o2",
                "role": "securefield", "label": "Password", "id": "auth.password",
                "focused": False, "enabled": True, "frame": [16, 620, 360, 44],
            },
        ]
        drv = _make_x86sim(elements_fn=lambda: elements)
        tree = drv.execute("tree.snapshot", {})
        by_id = {n["id"]: n for n in tree["nodes"]}
        self.assertEqual(by_id["e1"]["accessibility_id"], "chat.composer.input")
        self.assertEqual(by_id["e1"]["resource_id"], "chat.composer.input")
        # Secure field must still redact both identifiers
        self.assertEqual(by_id["e2"]["accessibility_id"], "")
        self.assertEqual(by_id["e2"]["resource_id"], "")

        # Automation selector & assertion with resource_id must find e1
        auto = Automation(_FakeSession(target="ios", size=(393, 852)), drv)
        st, rep = auto.execute({
            "request_id": "assert-res-id",
            "command": "element.assert",
            "params": {
                "selector": {"resource_id": "chat.composer.input"},
                "state": "present",
                "expected": {"resource_id": "chat.composer.input"},
            },
        })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["satisfied"])
        self.assertEqual(rep["result"]["nodes"][0]["id"], "e1")

    def test_semantics_matches_resource_id_symmetrically_with_accessibility_id(self):
        node = {"id": "n1", "role": "textbox", "accessibility_id": "only.aid"}
        self.assertTrue(match_node(node, {"resource_id": "only.aid"}))
        ok, mismatches = evaluate_node_expectation(node, {"resource_id": "only.aid"})
        self.assertTrue(ok)
        self.assertEqual(mismatches, {})

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_keyboard_visible_and_dismiss_and_workflow_compilation(self):
        state = {"kb_shown": False, "has_done": True, "calls": []}

        def elements():
            base = [{
                "ref": "e1", "app": "dev.example.app", "pid": 100, "oid": "o1",
                "role": "textfield", "label": "Message Kira", "id": "chat.composer.input",
                "focused": state["kb_shown"], "enabled": True, "frame": [16, 400, 360, 44],
            }]
            if state["kb_shown"]:
                base.append({
                    "ref": "e20", "app": "dev.example.app", "pid": 100, "oid": "o20",
                    "role": "key", "label": "a", "layer": "keyboard",
                    "enabled": True, "frame": [10, 600, 32, 42],
                })
                if state["has_done"]:
                    base.append({
                        "ref": "e21", "app": "dev.example.app", "pid": 100, "oid": "o21",
                        "role": "button", "label": "Done", "layer": "keyboard",
                        "enabled": True, "frame": [310, 550, 70, 36],
                    })
            return base

        def run(*args, timeout=30, retryable=False, stdin=None):
            state["calls"].append(args)
            if args[0] == "tap" and args[1] == "@e21":
                state["kb_shown"] = False
            elif args[0] == "key" and args[1] == "41":
                state["kb_shown"] = False
            return ""

        drv = _make_x86sim(elements_fn=elements, run_fn=run)
        caps = drv.capabilities()
        self.assertIn("keyboard.visible", caps)
        self.assertIn("keyboard.dismiss", caps)

        # Workflow compiler accepts recorded iOS workflows containing keyboard.dismiss
        from contract import COMMANDS
        plan = {
            "version": 1,
            "steps": [{"action": {"command": "keyboard.dismiss", "params": {}}}],
        }
        cap_doc = {"commands": {c: COMMANDS[c] for c in caps if c in COMMANDS}}
        stages = compile_workflow(plan, {}, cap_doc)
        self.assertEqual(len(stages), 1)

        # 1. Hidden keyboard -> clean no-op
        self.assertEqual(drv.execute("keyboard.visible", {}), {"visible": False, "bounds": None})
        self.assertEqual(drv.execute("keyboard.dismiss", {}), {"dismissed": True, "was_visible": False})

        # 2. Visible keyboard with Done button -> taps @e21
        state["kb_shown"] = True
        vis = drv.execute("keyboard.visible", {})
        self.assertTrue(vis["visible"])
        self.assertEqual(vis["bounds"], {"x": 10, "y": 550, "width": 370, "height": 92})
        dis1 = drv.execute("keyboard.dismiss", {})
        self.assertEqual(dis1, {"dismissed": True, "was_visible": True, "method": "key:Done"})
        self.assertIn(("tap", "@e21", "--after", "none"), state["calls"])

        # 3. Visible keyboard without Done button -> falls back to Escape (HID 41)
        state["kb_shown"] = True
        state["has_done"] = False
        dis2 = drv.execute("keyboard.dismiss", {})
        self.assertEqual(dis2, {"dismissed": True, "was_visible": True, "method": "escape"})
        self.assertIn(("key", "41"), state["calls"])


if __name__ == "__main__":
    unittest.main()
