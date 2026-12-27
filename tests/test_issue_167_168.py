"""Regression tests for GitHub issues #167 (Android daemon gestures, lazy touch, wait_ready, shell routing,
duplicate resource_id bounds check) and #168 (x86sim text.insert --after none)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract import CommandError  # noqa: E402
import ios_x86sim  # noqa: E402
import mobile_driver  # noqa: E402


class _LoopbackDaemonServer:
    """Minimal loopback TCP server implementing the DaemonInstrumentation line protocol."""

    def __init__(self, handler):
        self.handler = handler
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.stop_event = threading.Event()
        self.lines: list[str] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        self.srv.settimeout(0.05)
        while not self.stop_event.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            with conn:
                rfile = conn.makefile("rb")
                wfile = conn.makefile("wb")
                try:
                    while not self.stop_event.is_set():
                        raw = rfile.readline(65536)
                        if not raw:
                            break
                        text = raw.decode("utf-8").strip()
                        self.lines.append(text)
                        reply = self.handler(text)
                        if reply is None:
                            break
                        wfile.write((json.dumps(reply) + "\n").encode("utf-8"))
                        wfile.flush()
                finally:
                    rfile.close()
                    wfile.close()
        except OSError:
            pass

    def close(self):
        self.stop_event.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)


class Issue167DaemonJavaSourceTests(unittest.TestCase):
    """Verify DaemonInstrumentation.java implements path, multi, TOOL_TYPE_FINGER, invalid_tracks,
    and duplicate-resource_id bounds disambiguation with Java 8 syntax."""

    @classmethod
    def setUpClass(cls):
        cls.java = (ROOT / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")

    def test_java_implements_path_and_multi_with_finger_tool_type_and_validation(self):
        src = self.java
        self.assertIn('if ("path".equals(cmd))', src)
        self.assertIn("return handlePath(parts);", src)
        self.assertIn('if ("multi".equals(cmd))', src)
        self.assertIn("return handleMulti(parts);", src)
        self.assertIn("MotionEvent.TOOL_TYPE_FINGER", src)
        self.assertIn("MotionEvent.PointerProperties", src)
        self.assertIn("MotionEvent.PointerCoords", src)
        self.assertIn("MotionEvent.ACTION_POINTER_DOWN", src)
        self.assertIn("MotionEvent.ACTION_POINTER_UP", src)
        self.assertIn("MotionEvent.ACTION_POINTER_INDEX_SHIFT", src)
        self.assertIn("MotionEvent.ACTION_CANCEL", src)
        self.assertIn("invalid_tracks", src)
        self.assertIn("invalid_points", src)
        self.assertIn("event.recycle()", src)

        # Verify sync=true on DOWN/UP/POINTER_DOWN/POINTER_UP and checkpointed async MOVE (#190)
        path_idx = src.index("private String handlePath(")
        multi_idx = src.index("private String handleMulti(")
        multi_end = src.index("static MotionEvent multiFingerEvent(")
        path_body = src[path_idx:multi_idx]
        multi_body = src[multi_idx:multi_end]

        self.assertIn("MotionEvent.ACTION_DOWN", path_body)
        self.assertIn("MotionEvent.ACTION_MOVE", path_body)
        self.assertIn("MotionEvent.ACTION_UP", path_body)
        self.assertIn("syncStride", path_body)
        self.assertIn(", syncMove)", path_body)
        self.assertIn(", true)", path_body)
        self.assertIn("markMutated();", path_body)

        self.assertIn("MotionEvent.ACTION_DOWN", multi_body)
        self.assertIn("MotionEvent.ACTION_POINTER_DOWN", multi_body)
        self.assertIn("MotionEvent.ACTION_MOVE", multi_body)
        self.assertIn("MotionEvent.ACTION_POINTER_UP", multi_body)
        self.assertIn("MotionEvent.ACTION_UP", multi_body)
        self.assertIn("MotionEvent.TOOL_TYPE_FINGER", multi_body)
        self.assertIn("syncStride", multi_body)
        self.assertIn(", syncMove)", multi_body)
        self.assertIn(", true)", multi_body)
        self.assertIn("markMutated();", multi_body)

    def test_java_preserves_issue153_tokens_and_hardens_duplicate_resource_id_targeting(self):
        src = self.java
        for token in (
            "matchesSetTextTarget",
            "focus_target_mismatch",
            "set_text_not_reflected",
            "clearAccessibilityCache(ua)",
            "parseBoundsRect",
            "isMaskedBullets",
        ):
            self.assertIn(token, src)
        self.assertNotIn("Log.d(", src)

        fn_start = src.index("private static boolean matchesSetTextTarget(")
        fn_end = src.index("private String handleSetText(")
        fn_body = src[fn_start:fn_end]
        self.assertIn("candRid.equals(targetRid)", fn_body)
        self.assertIn("candBounds.right <= targetBounds.left || candBounds.left >= targetBounds.right", fn_body)
        self.assertIn("Math.max(64, targetBounds.width() / 2)", fn_body)
        self.assertIn("candBounds.top > targetBounds.top + 80", fn_body)
        self.assertIn("maxPanBand", fn_body)

    def test_java_release_8_hygiene_and_balanced_delimiters(self):
        src = self.java
        out = []
        i = 0
        n = len(src)
        while i < n:
            ch = src[i]
            nxt = src[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                i += 2
                while i < n and src[i] != "\n":
                    i += 1
            elif ch == "/" and nxt == "*":
                i += 2
                while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                    i += 1
                i += 2
            elif ch in ('"', "'"):
                quote = ch
                i += 1
                while i < n:
                    if src[i] == "\\":
                        i += 2
                        continue
                    if src[i] == quote:
                        i += 1
                        break
                    i += 1
            else:
                out.append(ch)
                i += 1
        stripped = "".join(out)
        self.assertEqual(stripped.count("{"), stripped.count("}"))
        self.assertEqual(stripped.count("("), stripped.count(")"))
        self.assertEqual(stripped.count("["), stripped.count("]"))
        self.assertNotIn(".isBlank()", stripped)
        self.assertNotRegex(stripped, r"\bvar\s+[a-zA-Z_]")

    def test_duplicate_rid_bounds_policy_disambiguates_columns_and_rows_while_allowing_adjust_pan(self):
        """Mirror matchesSetTextTarget duplicate-rid geometry logic across key Compose/RecyclerView cases."""
        src = (ROOT / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")

        def matches_same_rid(cand, target, *, ime_visible=True, other_at_target=False):
            cx1, cy1, cx2, cy2 = cand
            tx1, ty1, tx2, ty2 = target
            cw, ch = cx2 - cx1, cy2 - cy1
            tw, th = tx2 - tx1, ty2 - ty1
            if cw <= 0 or ch <= 0:
                return True
            ccx, ccy = (cx1 + cx2) // 2, (cy1 + cy2) // 2
            tcx, tcy = (tx1 + tx2) // 2, (ty1 + ty2) // 2
            if (cx1 <= tcx < cx2 and cy1 <= tcy < cy2) or (tx1 <= ccx < tx2 and ty1 <= ccy < ty2):
                return True
            if cx2 <= tx1 or cx1 >= tx2:
                return False
            if abs(ccx - tcx) > max(64, tw // 2):
                return False
            if cy1 > ty1 + 80:
                return False
            if (tcy - ccy) > max(1200, th * 6):
                return False
            return bool(ime_visible and not other_at_target)

        self.assertIn("isImeVisible(ua)", src)
        self.assertIn("hasOtherRidNodeAtTarget(ua, node, targetRid, targetBounds)", src)
        self.assertIn("AccessibilityWindowInfo.TYPE_INPUT_METHOD", src)

        target = (40, 1600, 840, 1720)
        # Same exact field
        self.assertTrue(matches_same_rid((40, 1600, 840, 1720), target, ime_visible=False, other_at_target=False))
        # Compose adjustPan upward shift by 850px when soft keyboard opens and target moved -> MUST accept
        self.assertTrue(matches_same_rid((40, 750, 840, 870), target, ime_visible=True, other_at_target=False))
        # Upper duplicate-rid row still focused while IME closed -> MUST reject (prevents silent upper-row overwrite!)
        self.assertFalse(matches_same_rid((40, 1300, 840, 1420), target, ime_visible=False, other_at_target=False))
        # Upper duplicate-rid row still focused while lower row still at targetBounds -> MUST reject!
        self.assertFalse(matches_same_rid((40, 1300, 840, 1420), target, ime_visible=True, other_at_target=True))
        # Multiline EditText growing downward with same top -> MUST accept
        self.assertTrue(matches_same_rid((40, 1600, 840, 1960), target, ime_visible=False, other_at_target=False))
        # Side-by-side column sharing resource_id -> MUST reject
        self.assertFalse(matches_same_rid((520, 400, 960, 520), (40, 400, 480, 520), ime_visible=True, other_at_target=False))
        # Partially overlapping shifted column -> MUST reject
        self.assertFalse(matches_same_rid((420, 400, 900, 520), (40, 400, 480, 520), ime_visible=True, other_at_target=False))
        # Lower RecyclerView row sharing resource_id -> MUST reject
        self.assertFalse(matches_same_rid((40, 1740, 840, 1860), target, ime_visible=True, other_at_target=False))
        # Far-above unrelated field (beyond pan band) -> MUST reject
        self.assertFalse(matches_same_rid((40, 120, 840, 240), target, ime_visible=True, other_at_target=False))


class Issue167DaemonPathAndMultiTests(unittest.TestCase):
    """Verify AndroidAccessibilityDaemon.path() & multi() wire format, timeout headroom, preflight, and fail-closed."""

    def _make_daemon(self, port: int, token: str = "tok167"):
        drv = Mock()
        drv.adb = Mock(return_value=b"")
        daemon = mobile_driver.AndroidAccessibilityDaemon(drv)
        daemon.token = token
        daemon.local_port = port
        daemon.proc = Mock()
        daemon.proc.poll.return_value = None
        return daemon

    def test_daemon_path_and_multi_wire_protocol_roundtrip(self):
        srv = _LoopbackDaemonServer(lambda _line: {"ok": True, "method": "daemon_inject", "elapsed_ms": 5})
        self.addCleanup(srv.close)
        daemon = self._make_daemon(srv.port)
        self.addCleanup(daemon._disconnect)

        r1 = daemon.path(
            [(10, 20), (100, 200), (250, 300)],
            duration_ms=500, steps=30, hold_ms=100, end_hold_ms=50,
        )
        self.assertTrue(r1["ok"])
        r2 = daemon.path([{"x": 15, "y": 25}, {"x": 35, "y": 45}])
        self.assertTrue(r2["ok"])
        r3 = daemon.multi(
            [
                [{"x": 100, "y": 400}, {"x": 200, "y": 400}],
                [{"x": 500, "y": 400}, {"x": 400, "y": 400}],
            ],
            duration_ms=400, steps=25,
        )
        self.assertTrue(r3["ok"])
        r4 = daemon.key("back")
        self.assertTrue(r4["ok"])
        r5 = daemon.key("home")
        self.assertTrue(r5["ok"])

        self.assertEqual(
            srv.lines[0],
            "tok167 path points=10,20;100,200;250,300 duration_ms=500 steps=30 hold_ms=100 end_hold_ms=50",
        )
        self.assertEqual(
            srv.lines[1],
            "tok167 path points=15,25;35,45 duration_ms=450 steps=24",
        )
        self.assertEqual(
            srv.lines[2],
            "tok167 multi tracks=100,400;200,400|500,400;400,400 duration_ms=400 steps=25",
        )
        self.assertEqual(srv.lines[3], "tok167 key name=KEYCODE_BACK")
        self.assertEqual(srv.lines[4], "tok167 key name=KEYCODE_HOME")

    def test_daemon_path_and_multi_validate_inputs_and_timeout_headroom(self):
        daemon = mobile_driver.AndroidAccessibilityDaemon.__new__(mobile_driver.AndroidAccessibilityDaemon)
        seen = []

        def fake_send(cmd, timeout=10.0):
            seen.append((cmd, timeout))
            return {"ok": True}

        daemon._send = fake_send

        with self.assertRaises(ValueError):
            daemon.path([(10, 20)])
        with self.assertRaises(ValueError):
            daemon.multi([])
        with self.assertRaises(ValueError):
            daemon.multi([[{"x": 10, "y": 20}]])
        self.assertEqual(seen, [])

        daemon.path([(1, 2), (3, 4)], duration_ms=4000, hold_ms=1000, end_hold_ms=500)
        daemon.multi([[(1, 2), (3, 4)], [(5, 6), (7, 8)]], duration_ms=3500)
        daemon.path([(1, 2), (3, 4)], duration_ms=200)
        daemon.multi([[(1, 2), (3, 4)]], duration_ms=200)

        self.assertAlmostEqual(seen[0][1], 15.5, places=3)
        self.assertAlmostEqual(seen[1][1], 13.5, places=3)
        self.assertGreaterEqual(seen[2][1], 12.0)
        self.assertGreaterEqual(seen[3][1], 12.0)

    def test_daemon_path_and_multi_use_preflight_and_fail_closed_on_midflight_eof(self):
        for op_name, invoke in (
            ("path", lambda d: d.path([(10, 20), (30, 40)])),
            ("multi", lambda d: d.multi([[(10, 20), (30, 40)], [(50, 60), (70, 80)]])),
        ):
            with self.subTest(op=op_name):
                daemon = mobile_driver.AndroidAccessibilityDaemon.__new__(mobile_driver.AndroidAccessibilityDaemon)
                daemon.token = "tok167"
                daemon._sock = Mock()
                writer = daemon._wfile = Mock()
                daemon._rfile = Mock()
                daemon._rfile.readline.return_value = b""
                daemon.proc = Mock()
                daemon.proc.poll.return_value = None
                preflight = Mock()
                daemon._preflight_mutating_socket_locked = preflight

                with self.assertRaises(CommandError) as ctx:
                    invoke(daemon)
                preflight.assert_called_once()
                self.assertEqual(ctx.exception.code, "action_outcome_unknown")
                self.assertEqual(ctx.exception.status, 503)
                self.assertFalse(ctx.exception.retryable)
                self.assertEqual(ctx.exception.details["operation"], op_name)
                writer.write.assert_called_once()


class Issue167LazyTouchAndRoutingTests(unittest.TestCase):
    """Verify lazy AndroidTouch install, daemon-first multi-point gestures, _android_wait_ready,
    and adb_wire/daemon routing."""

    def test_init_never_eagerly_installs_android_touch_and_preserves_capabilities(self):
        legacy = Mock()
        legacy.adb = ("adb", "-s", "emulator-5554")
        env = {
            "UI_TEST_ANDROID_IME": "0",
            "UI_TEST_ANDROID_TOUCH": "1",
            "UI_TEST_ANDROID_A11Y_DAEMON": "1",
            "ANDROID_HOME": "/fake/sdk",
        }
        with patch.dict(os.environ, env, clear=True), \
                patch.object(mobile_driver.AndroidTouch, "install") as touch_install, \
                patch.object(mobile_driver.AndroidAccessibilityDaemon, "start") as daemon_start:
            drv = mobile_driver.MobileDriver(legacy, "android")

        daemon_start.assert_called_once()
        touch_install.assert_not_called()
        self.assertIsNone(drv.touch)
        self.assertIsNotNone(drv.a11y_daemon)
        caps = drv.capabilities()
        self.assertIn("pointer.pinch", caps)
        self.assertIn("pointer.gesture", caps)

        # Even without a11y_daemon, AndroidTouch is still lazy (0 eager installs) while advertising capabilities.
        env_no_daemon = {
            "UI_TEST_ANDROID_IME": "0",
            "UI_TEST_ANDROID_TOUCH": "1",
            "UI_TEST_ANDROID_A11Y_DAEMON": "0",
            "ANDROID_HOME": "/fake/sdk",
        }
        with patch.dict(os.environ, env_no_daemon, clear=True), \
                patch.object(mobile_driver.AndroidTouch, "install") as touch_install2:
            drv2 = mobile_driver.MobileDriver(legacy, "android")
        touch_install2.assert_not_called()
        self.assertIsNone(drv2.touch)
        caps2 = drv2.capabilities()
        self.assertIn("pointer.pinch", caps2)
        self.assertIn("pointer.gesture", caps2)

        # Lazy install fires once on first fallback pinch, then reuses cached self.touch.
        with patch.object(mobile_driver.AndroidTouch, "install") as lazy_install, \
                patch.object(mobile_driver.AndroidTouch, "multi") as touch_multi:
            res = drv2.execute("pointer.pinch", {"x": 100, "y": 500, "end_x": 400, "end_y": 500})
            self.assertEqual(res, {"fingers": 2})
            drv2.execute("pointer.pinch", {"x": 100, "y": 500, "end_x": 400, "end_y": 500})
        lazy_install.assert_called_once()
        self.assertEqual(touch_multi.call_count, 2)
        self.assertIsNotNone(drv2.touch)

        # Disabled touch + no daemon omits pointer.pinch and pointer.gesture.
        env_off = {
            "UI_TEST_ANDROID_IME": "0",
            "UI_TEST_ANDROID_TOUCH": "0",
            "UI_TEST_ANDROID_A11Y_DAEMON": "0",
            "ANDROID_HOME": "/fake/sdk",
        }
        with patch.dict(os.environ, env_off, clear=True):
            drv3 = mobile_driver.MobileDriver(legacy, "android")
        caps3 = drv3.capabilities()
        self.assertNotIn("pointer.pinch", caps3)
        self.assertNotIn("pointer.gesture", caps3)

    def test_mobile_driver_routes_points_drag_pinch_and_gesture_to_daemon_and_self_invalidates(self):
        legacy = Mock()
        legacy.adb = ("adb", "-s", "emulator-5554")
        with patch.dict(os.environ, {"UI_TEST_ANDROID_IME": "0", "UI_TEST_ANDROID_A11Y_DAEMON": "0"}, clear=True):
            drv = mobile_driver.MobileDriver(legacy, "android")

        daemon = MagicMock()
        daemon.path.return_value = {"ok": True, "method": "daemon_inject"}
        daemon.multi.return_value = {"ok": True, "method": "daemon_inject"}
        drv.a11y_daemon = daemon
        drv.invalidate_a11y_cache = Mock()
        drv.shell = Mock()
        drv._windows_cache = (999.0, [{"id": "cached"}])

        # 1. pointer.drag with points -> daemon.path, no invalidate_a11y_cache, _windows_cache cleared
        r_drag = drv.execute("pointer.drag", {
            "x": 10, "y": 20, "end_x": 200, "end_y": 300,
            "points": [{"x": 10, "y": 20}, {"x": 100, "y": 150}, {"x": 200, "y": 300}],
            "duration_ms": 400, "steps": 20,
        })
        self.assertEqual(r_drag["method"], "daemon_inject")
        daemon.path.assert_called_once_with(
            [(10, 20), (100, 150), (200, 300)],
            duration_ms=400, steps=20, hold_ms=0, end_hold_ms=0,
        )
        self.assertEqual(drv._windows_cache, (0.0, None))
        drv.invalidate_a11y_cache.assert_not_called()

        # 2. pointer.pinch -> daemon.multi
        drv._windows_cache = (999.0, [{"id": "cached"}])
        r_pinch = drv.execute("pointer.pinch", {"x": 100, "y": 400, "end_x": 500, "end_y": 400, "duration_ms": 350})
        self.assertEqual(r_pinch, {"fingers": 2, "method": "daemon_inject"})
        self.assertEqual(drv._windows_cache, (0.0, None))
        drv.invalidate_a11y_cache.assert_not_called()

        # 3. pointer.gesture -> daemon.multi
        tracks = [
            [{"x": 100, "y": 200, "duration_ms": 200}, {"x": 200, "y": 200, "duration_ms": 200}],
            [{"x": 100, "y": 400, "duration_ms": 200}, {"x": 200, "y": 400, "duration_ms": 200}],
        ]
        r_gest = drv.execute("pointer.gesture", {"tracks": tracks})
        self.assertEqual(r_gest, {"fingers": 2, "method": "daemon_inject"})
        self.assertEqual(daemon.multi.call_count, 2)
        drv.invalidate_a11y_cache.assert_not_called()
        drv.shell.assert_not_called()

        # 4. action_outcome_unknown must never fall back to TouchInjector or shell!
        daemon.path.side_effect = CommandError("action_outcome_unknown", "unknown", 503, retryable=False)
        daemon.multi.side_effect = CommandError("action_outcome_unknown", "unknown", 503, retryable=False)
        drv.touch = Mock()
        with self.assertRaises(CommandError) as e1:
            drv.execute("pointer.drag", {
                "x": 10, "y": 20, "end_x": 200, "end_y": 300,
                "points": [{"x": 10, "y": 20}, {"x": 200, "y": 300}],
            })
        self.assertEqual(e1.exception.code, "action_outcome_unknown")
        with self.assertRaises(CommandError) as e2:
            drv.execute("pointer.pinch", {"x": 100, "y": 400, "end_x": 500, "end_y": 400})
        self.assertEqual(e2.exception.code, "action_outcome_unknown")
        with self.assertRaises(CommandError) as e3:
            drv.execute("pointer.gesture", {"tracks": tracks})
        self.assertEqual(e3.exception.code, "action_outcome_unknown")
        drv.touch.path.assert_not_called()
        drv.touch.multi.assert_not_called()
        drv.shell.assert_not_called()

    def test_android_wait_ready_forces_refresh_and_rejects_wrong_app_trees(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.target_scope = {"scope": "active"}
        drv._android_app_status = Mock(return_value={"id": "com.example.app", "running": True, "pid": 42, "foreground": True, "state": "foreground"})

        # 1. Real _snapshot forwards force_refresh=True to a11y_daemon.snapshot; launcher/SystemUI trees rejected until app tree appears.
        daemon_snaps = [
            {
                "ok": True,
                "windows": [{"id": "w1", "owner_app": "com.google.android.apps.nexuslauncher", "active": True}],
                "nodes": [{"id": "1", "package": "com.google.android.apps.nexuslauncher", "class": "android.view.View",
                           "visible": True, "bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400}}],
            },
            {
                "ok": True,
                "windows": [{"id": "w2", "owner_app": "com.android.systemui", "active": True}],
                "nodes": [{"id": "2", "package": "com.android.systemui", "class": "android.view.View",
                           "visible": True, "bounds": {"x": 0, "y": 0, "width": 1080, "height": 100}}],
            },
            {
                "ok": True,
                "windows": [{"id": "w3", "owner_app": "com.example.app", "active": True}],
                "nodes": [
                    {"id": "3", "package": "com.android.systemui", "class": "android.view.View",
                     "visible": True, "bounds": {"x": 0, "y": 0, "width": 1080, "height": 80}},
                    {"id": "4", "package": "com.example.app", "class": "android.widget.Button",
                     "text": "Start", "visible": True, "bounds": {"x": 40, "y": 300, "width": 200, "height": 80}},
                ],
            },
        ]
        drv.a11y_daemon = MagicMock()
        drv.a11y_daemon.snapshot.side_effect = daemon_snaps

        with patch("mobile_driver.time.sleep", lambda _s: None):
            res = drv._android_wait_ready("com.example.app", timeout_ms=5000, stable_ms=0)
        self.assertTrue(res["ready"])
        self.assertEqual(res["nodes"], 2)
        self.assertEqual(drv.a11y_daemon.snapshot.call_count, 3)
        for c in drv.a11y_daemon.snapshot.call_args_list:
            self.assertTrue(c.kwargs["force_refresh"])

        # 2. Persistent wrong-app tree times out with last_reason == "wrong_app_tree".
        drv.a11y_daemon = None
        drv._snapshot = Mock(return_value={
            "nodes": [{"id": "1", "owner_app": "com.google.android.apps.nexuslauncher", "role": "view"}],
        })
        with patch("mobile_driver.time.sleep", lambda _s: None):
            with self.assertRaises(CommandError) as ctx:
                drv._android_wait_ready("com.example.app", timeout_ms=50, stable_ms=0)
        self.assertEqual(ctx.exception.code, "app_not_ready")
        self.assertEqual(ctx.exception.details["state"], "wrong_app_tree")
        drv._snapshot.assert_called_with(force_refresh=True)

        # 3. Legacy/mock tree without owner_app metadata & 0-arg lambda _snapshot succeeds cleanly!
        drv._snapshot = lambda: {"nodes": [{"id": "1", "role": "button", "text": "Ready"}]}
        with patch("mobile_driver.time.sleep", lambda _s: None):
            res_legacy = drv._android_wait_ready("com.example.app", timeout_ms=1000, stable_ms=0)
        self.assertTrue(res_legacy["ready"])
        self.assertEqual(res_legacy["nodes"], 1)

        # 4. 1-arg lambda _snapshot(params=None) receives {"force_refresh": True} cleanly!
        seen_params = []
        drv._snapshot = lambda params=None: seen_params.append(params) or {"nodes": [{"id": "1"}]}
        with patch("mobile_driver.time.sleep", lambda _s: None):
            res_onearg = drv._android_wait_ready("com.example.app", timeout_ms=1000, stable_ms=0)
        self.assertTrue(res_onearg["ready"])
        self.assertEqual(seen_params, [{"force_refresh": True}])

    def test_multitap_and_device_info_route_through_self_shell_not_self_adb(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.legacy = Mock(adb=("adb", "-s", "emulator-5554"), transport="emulator")
        drv.a11y_daemon = None
        drv.touch = None
        drv._touch_fallback_allowed = False
        drv.ime = None
        drv.app_ids = frozenset()
        drv.install_paths = {}
        drv.url_schemes = frozenset()
        drv.environment = Mock(capabilities=lambda: [])
        drv.adb = Mock(side_effect=AssertionError("must route through self.shell(), not self.adb('shell', ...)"))
        drv.shell = Mock(return_value=b"")

        # Multi-tap fallback uses self.shell("sh", "-c", ...)
        drv._click({"x": 100, "y": 200, "count": 2})
        drv.shell.assert_called_once_with("sh", "-c", "input tap 100 200 && input tap 100 200")
        drv.adb.assert_not_called()

        # _android_device_info uses self.shell("sh", "-c", ...)
        def fake_shell(*args, timeout=20):
            if args[:2] == ("sh", "-c"):
                return (
                    b"ro.product.model=Pixel 8\n"
                    b"ro.build.version.release=15\n"
                    b"ro.build.version.sdk=35\n"
                    b"ro.product.cpu.abi=x86_64\n"
                    b"ro.hardware=ranchu\n"
                    b"ro.kernel.qemu=1\n"
                )
            if args[:2] == ("wm", "size"):
                return b"Physical size: 1080x2400\n"
            if args[:2] == ("wm", "density"):
                return b"Physical density: 420\n"
            if args[:2] == ("dumpsys", "input"):
                return b"Viewport INTERNAL: displayId=0, orientation=0\n"
            return b""

        drv.shell = Mock(side_effect=fake_shell)
        info = drv._android_device_info()
        self.assertEqual(info["model"], "Pixel 8")
        self.assertEqual(info["api_level"], 35)
        self.assertEqual(info["form_factor_hardware"], "emulator")
        drv.adb.assert_not_called()

    def test_keyboard_dismiss_app_background_and_app_kill_use_daemon_key_and_never_replay_unknown(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.ime = None
        drv.a11y_daemon = MagicMock()
        drv.a11y_daemon.key.return_value = {"ok": True, "method": "daemon_inject"}
        drv.shell = Mock(return_value=b"")

        # 1. keyboard.dismiss -> daemon key KEYCODE_BACK
        drv._android_keyboard_visible = Mock(side_effect=[{"visible": True, "bounds": {"y": 1500}}, {"visible": False, "bounds": None}])
        with patch("mobile_driver.time.sleep", lambda _s: None):
            res_kb = drv._android_keyboard_dismiss()
        self.assertEqual(res_kb, {"dismissed": True, "was_visible": True, "method": "back_key"})
        drv.a11y_daemon.key.assert_called_once_with("KEYCODE_BACK")
        drv.shell.assert_not_called()

        # 2. app.background -> daemon key KEYCODE_HOME
        drv.a11y_daemon.key.reset_mock()
        drv._android_app_status = Mock(side_effect=[
            {"id": "com.example.app", "running": True, "pid": 100, "foreground": True, "state": "foreground"},
            {"id": "com.example.app", "running": True, "pid": 100, "foreground": False, "state": "background"},
        ])
        with patch("mobile_driver.time.sleep", lambda _s: None):
            res_bg = drv._android_app("app.background", "com.example.app", {"timeout_ms": 1000})
        self.assertTrue(res_bg["backgrounded"])
        drv.a11y_daemon.key.assert_called_once_with("KEYCODE_HOME")
        drv.shell.assert_not_called()

        # 3. app.kill(preserve_state=True) -> daemon key KEYCODE_HOME + shell am kill
        drv.a11y_daemon.key.reset_mock()
        drv._android_app_status = Mock(side_effect=[
            {"id": "com.example.app", "running": True, "pid": 100, "foreground": True, "state": "foreground"},
            {"id": "com.example.app", "running": False, "pid": None, "foreground": False, "state": "not_running"},
        ])
        with patch("mobile_driver.time.sleep", lambda _s: None):
            res_kill = drv._android_app("app.kill", "com.example.app", {"preserve_state": True})
        self.assertTrue(res_kill["terminated"])
        drv.a11y_daemon.key.assert_called_once_with("KEYCODE_HOME")
        drv.shell.assert_called_once_with("am", "kill", "com.example.app")

        # 4. Clean RuntimeError falls back to self.shell("input", "keyevent", ...)
        drv.shell.reset_mock()
        drv.a11y_daemon.key.side_effect = RuntimeError("Daemon error: inject_key_failed")
        drv._android_keyboard_visible = Mock(side_effect=[{"visible": True, "bounds": {"y": 1500}}, {"visible": False, "bounds": None}])
        with patch("mobile_driver.time.sleep", lambda _s: None):
            drv._android_keyboard_dismiss()
        drv.shell.assert_called_once_with("input", "keyevent", "KEYCODE_BACK")

        # 5. action_outcome_unknown MUST propagate and NEVER replay via self.shell!
        drv.shell.reset_mock()
        drv.a11y_daemon.key.side_effect = CommandError("action_outcome_unknown", "sent", 503, retryable=False)
        drv._android_keyboard_visible = Mock(return_value={"visible": True, "bounds": {"y": 1500}})
        with self.assertRaises(CommandError) as ctx_kb:
            drv._android_keyboard_dismiss()
        self.assertEqual(ctx_kb.exception.code, "action_outcome_unknown")
        drv.shell.assert_not_called()

        drv._android_app_status = Mock(return_value={"id": "com.example.app", "running": True, "pid": 100, "foreground": True, "state": "foreground"})
        with self.assertRaises(CommandError) as ctx_bg:
            drv._android_app("app.background", "com.example.app", {})
        self.assertEqual(ctx_bg.exception.code, "action_outcome_unknown")
        drv.shell.assert_not_called()

        with self.assertRaises(CommandError) as ctx_kill:
            drv._android_app("app.kill", "com.example.app", {"preserve_state": True})
        self.assertEqual(ctx_kill.exception.code, "action_outcome_unknown")
        drv.shell.assert_not_called()


class Issue168X86SimTextInsertAfterNoneTests(unittest.TestCase):
    """#168: x86sim text.insert passes --after none in software & software-targeted modes,
    omits it in hardware mode, recovers from pre-delivery foreground_snapshot_unavailable,
    and preserves fail-closed behavior for post-delivery & non---after-none calls."""

    def _make_driver(self, *, target_text=True, text_command="type"):
        drv = object.__new__(ios_x86sim.X86Sim)
        drv.command = ("/usr/bin/x86sim", "--phone", "ci-phone")
        drv.device = "ci-phone"
        drv.app_ids = frozenset({"dev.example.app"})
        drv.install_paths = {}
        drv.secure_field_ids = frozenset()
        drv.long_install = False
        drv.native_secure_focus = False
        drv.native_details = False
        drv.switch_drag = False
        drv.disable_ocr = True
        drv.direct_tap = False
        drv.target_text = target_text
        drv.text_command = text_command
        drv.viewport = (393, 852)
        drv.capture_size = (1179, 2556)
        drv._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1,
            "phone": "ci-phone",
            "front": ["dev.example.app"],
            "locked": False,
            "screen": [393, 852],
            "elements": [{
                "ref": "e5", "app": "dev.example.app", "pid": 4200, "oid": "0xfield",
                "role": "textfield", "label": "Input", "value": "", "focused": True,
                "enabled": True, "frame": [20, 200, 350, 44],
            }],
        }
        return drv

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_passes_after_none_in_software_modes_and_omits_in_hardware_mode(self):
        cases = (
            ("software-targeted", True, "type", ("type", "--into", "@e5", "--after", "none", "hello")),
            ("software", False, "type", ("type", "--after", "none", "hello")),
            ("hardware", False, "text", ("text", "hello")),
        )
        for mode_name, target_text, text_cmd, expected_argv in cases:
            with self.subTest(mode=mode_name):
                drv = self._make_driver(target_text=target_text, text_command=text_cmd)
                seen = []

                def fake_run(cmd, **_kw):
                    seen.append(tuple(cmd[3:]))
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with patch("ios_x86sim.subprocess.run", side_effect=fake_run):
                    res = drv.execute("text.insert", {"text": "hello"})
                self.assertEqual(res, {"ok": True})
                self.assertEqual(seen, [expected_argv])

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_recovers_from_pre_delivery_foreground_snapshot_unavailable(self):
        for mode_name, target_text, expected_argv in (
            ("software-targeted", True, ("type", "--into", "@e5", "--after", "none", "hello")),
            ("software", False, ("type", "--after", "none", "hello")),
        ):
            with self.subTest(mode=mode_name):
                drv = self._make_driver(target_text=target_text, text_command="type")
                calls = []

                def fake_run(cmd, **_kw):
                    calls.append(tuple(cmd[3:]))
                    if len(calls) == 1:
                        raise subprocess.CalledProcessError(
                            1, cmd, stderr="Error: foreground snapshot unavailable\n"
                        )
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with patch("ios_x86sim.subprocess.run", side_effect=fake_run):
                    res = drv.execute("text.insert", {"text": "hello"})
                self.assertEqual(res, {"ok": True})
                self.assertEqual(calls, [expected_argv, expected_argv])

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_and_direct_run_stay_fail_closed_when_post_delivery_or_without_after_none(self):
        drv = self._make_driver(target_text=True, text_command="type")
        calls = []
        with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, **_kw: (
            calls.append(tuple(cmd[3:])),
            (_ for _ in ()).throw(subprocess.CalledProcessError(
                1, cmd, stderr="Error: input delivery outcome unknown\n"
            )),
        )):
            with self.assertRaises(CommandError) as ctx:
                drv.execute("text.insert", {"text": "hello"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(ctx.exception.details["backend_reason"], "delivery_outcome_unknown")
        self.assertFalse(ctx.exception.retryable)

        # Direct _run("type", ...) without --after none MUST stay fail-closed on foreground_snapshot_unavailable
        err = subprocess.CalledProcessError(1, ["x86sim"], stderr="Error: foreground snapshot unavailable\n")
        with patch("ios_x86sim.subprocess.run", side_effect=err):
            with self.assertRaises(CommandError) as ctx_direct:
                drv._run("type", "--into", "@e5", "hello")
        self.assertEqual(ctx_direct.exception.details["backend_reason"], "foreground_snapshot_unavailable")
        self.assertFalse(ctx_direct.exception.details["pre_delivery"])
        self.assertFalse(ctx_direct.exception.retryable)

        # _is_retryable_type_error still blocks foreground_snapshot_unavailable when has_after_snapshot=True
        fake_pre = CommandError(
            "backend_failed", "err", 503,
            details={"operation": "type", "backend_reason": "foreground_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        self.assertTrue(drv._is_retryable_type_error(fake_pre, has_after_snapshot=False))
        self.assertFalse(drv._is_retryable_type_error(fake_pre, has_after_snapshot=True))


class Issue174DuplicateRidImeReadbackTests(unittest.TestCase):
    """Issue #174: duplicate resource_id editable nodes must disambiguate via _target_bounds."""

    def test_duplicate_resource_id_ime_readback_disambiguates_row_via_bounds(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.a11y_daemon = None
        state = {"row1": "old1", "row2": "other2"}

        class FakeIme:
            def execute(self, cmd, text=""):
                if cmd == "text.replace":
                    state["row1"] = text
                elif cmd == "text.insert":
                    state["row1"] += text

        drv.ime = FakeIme()
        drv._snapshot = lambda params=None, *, force_refresh=False: {
            "nodes": [
                {
                    "id": "n1",
                    "resource_id": "app:id/item_input",
                    "text": state["row1"],
                    "bounds": {"x": 40, "y": 200, "width": 800, "height": 100},
                    "properties": {"editable": True, "password": False},
                },
                {
                    "id": "n2",
                    "resource_id": "app:id/item_input",
                    "text": state["row2"],
                    "bounds": {"x": 40, "y": 500, "width": 800, "height": 100},
                    "properties": {"editable": True, "password": False},
                },
            ]
        }
        drv.invalidate_a11y_cache = lambda: None

        # Row 1 receives text while row 2 keeps "other2": must read row 1 and verify cleanly!
        res = drv._text({
            "text": "new1",
            "replace": True,
            "_target_resource_id": "app:id/item_input",
            "_target_bounds": {"x": 40, "y": 200, "width": 800, "height": 100},
        })
        self.assertEqual(res, {"text_verification": "verified"})

        # Conversely, if IME updates row 2 instead of row 1, row 1 readback must NOT falsely verify.
        state["row1"] = "stuck1"
        state["row2"] = "wrong_row"

        class WrongRowIme:
            def execute(self, cmd, text=""):
                state["row2"] = text

        drv.ime = WrongRowIme()
        with patch("mobile_driver.ANDROID_TYPED_READBACK_S", 0.05), patch("mobile_driver.time.sleep", lambda _s: None):
            with self.assertRaises(CommandError) as ctx:
                drv._text({
                    "text": "expected1",
                    "replace": True,
                    "_target_resource_id": "app:id/item_input",
                    "_target_bounds": {"x": 40, "y": 200, "width": 800, "height": 100},
                })
        self.assertEqual(ctx.exception.code, "text_mismatch")
        self.assertEqual(ctx.exception.details["reason"], "unchanged")
        self.assertEqual(ctx.exception.details["field_value"], "stuck1")


if __name__ == "__main__":
    unittest.main()
