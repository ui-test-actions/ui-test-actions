"""Regression tests for open issues #153, #154, #155, and #156 (v5.7.x)."""

from __future__ import annotations

import base64
import ctypes
import io
import json
import os
from pathlib import Path
import socket
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import automation
import desktop_driver
import mobile_driver
import snapshot_engine
import x11_native
from contract import CommandError


class Issue153AndroidDaemonSetTextTests(unittest.TestCase):
    """#153: Android DaemonInstrumentation handleSetText target verification & bounds read-back."""

    def test_daemon_java_validates_target_clears_cache_and_verifies_readback(self):
        java = (ROOT / "mobile_a11y" / "DaemonInstrumentation.java").read_text(encoding="utf-8")
        self.assertIn("matchesSetTextTarget", java)
        self.assertIn("focus_target_mismatch", java)
        self.assertIn("set_text_not_reflected", java)
        self.assertIn("clearAccessibilityCache(ua)", java)
        self.assertIn("parseBoundsRect", java)
        self.assertIn("isMaskedBullets", java)
        self.assertNotIn("Log.d(", java)

    def test_daemon_set_text_encodes_optional_target_metadata(self):
        received = []

        def daemon_server(listen_sock):
            conn, _ = listen_sock.accept()
            with conn:
                f = conn.makefile("rb")
                for _ in range(2):
                    line = f.readline()
                    if not line:
                        break
                    _, _, body = line.decode("utf-8").strip().partition(" ")
                    received.append(body)
                    conn.sendall(b'{"ok":true,"applied":true,"verified":true,"length":5}\n')

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(2)
        port = srv.getsockname()[1]
        t = threading.Thread(target=daemon_server, args=(srv,), daemon=True)
        t.start()
        try:
            daemon = mobile_driver.AndroidAccessibilityDaemon(MagicMock())
            daemon.local_port = port
            daemon.started = True
            daemon.proc = MagicMock(poll=lambda: None)

            # Backwards-compatible wire format with no target args
            res1 = daemon.set_text("hello", replace=True)
            self.assertTrue(res1["verified"])

            # Target-qualified wire format with rid, bounds, wait_ms, verify
            res2 = daemon.set_text(
                "alice",
                replace=True,
                target_rid="ui_username",
                target_bounds={"x": 40, "y": 320, "width": 800, "height": 120},
                wait_ms=600,
                verify=True,
            )
            self.assertTrue(res2["verified"])
        finally:
            daemon.close()
            srv.close()
            t.join(timeout=1.0)

        self.assertEqual(
            received[0],
            f"set_text b64={base64.b64encode(b'hello').decode('ascii')} replace=1",
        )
        self.assertIn(f"rid={base64.b64encode(b'ui_username').decode('ascii')}", received[1])
        self.assertIn("bounds=40,320,800,120", received[1])
        self.assertIn("wait_ms=600", received[1])
        self.assertIn("verify=1", received[1])

    def _make_android_driver(self, trees):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.ime = MagicMock()
        drv.ime.execute.return_value = ""
        drv.a11y_daemon = MagicMock()
        drv.invalidate_a11y_cache = MagicMock()
        reads = list(trees)

        def snap(_params=None):
            return reads.pop(0) if len(reads) > 1 else reads[0]

        drv._snapshot = MagicMock(side_effect=snap)
        return drv

    def test_daemon_verified_set_text_returns_verified_without_ime_fallback(self):
        drv = self._make_android_driver([{"nodes": []}])
        drv.a11y_daemon.set_text.return_value = {"ok": True, "applied": True, "verified": True, "length": 5}

        res = drv._text(
            {
                "text": "alice",
                "replace": True,
                "_target_bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
            }
        )
        self.assertEqual(res, {"text_verification": "verified"})
        drv.ime.execute.assert_not_called()
        drv._snapshot.assert_not_called()
        drv.invalidate_a11y_cache.assert_called_once()
        kwargs = drv.a11y_daemon.set_text.call_args.kwargs
        self.assertEqual(kwargs["target_bounds"], (40, 320, 800, 120))
        self.assertEqual(kwargs["wait_ms"], 600)
        self.assertTrue(kwargs["verify"])

    def test_daemon_focus_mismatch_falls_back_to_ime_and_verifies_by_bounds_without_resource_id(self):
        # Multi-field Compose form: neither field has resource_id; only bounds distinguish them.
        before_tree = {
            "nodes": [
                {
                    "id": "1", "resource_id": "", "text": "Bank Login",
                    "bounds": {"x": 40, "y": 120, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                },
                {
                    "id": "2", "resource_id": "", "text": "",
                    "bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                },
            ]
        }
        after_tree = {
            "nodes": [
                before_tree["nodes"][0],
                {
                    "id": "2", "resource_id": "", "text": "alice@example.com",
                    "bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                },
            ]
        }
        drv = self._make_android_driver([before_tree, after_tree])
        drv.a11y_daemon.set_text.return_value = {"ok": False, "error": "focus_target_mismatch"}

        res = drv._text(
            {
                "text": "alice@example.com",
                "replace": True,
                "_target_bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
            }
        )
        self.assertEqual(res, {"text_verification": "verified"})
        drv.ime.execute.assert_called_once_with("text.replace", "alice@example.com")

    def test_bounds_readback_fails_when_compose_field_without_resource_id_stays_empty(self):
        empty_tree = {
            "nodes": [
                {
                    "id": "1", "resource_id": "", "text": "Title text",
                    "bounds": {"x": 40, "y": 120, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                },
                {
                    "id": "2", "resource_id": "", "text": "",
                    "bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                },
            ]
        }
        drv = self._make_android_driver([empty_tree])
        drv.a11y_daemon.set_text.return_value = {"ok": False, "applied": False, "error": "set_text_not_reflected"}

        with patch.object(mobile_driver, "ANDROID_TYPED_READBACK_S", 0.05):
            with self.assertRaises(CommandError) as ctx:
                drv._text(
                    {
                        "text": "alice@example.com",
                        "replace": True,
                        "_target_bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
                    }
                )
        self.assertEqual(ctx.exception.code, "text_mismatch")
        self.assertEqual(ctx.exception.details["reason"], "unchanged")
        self.assertEqual(ctx.exception.details["field"], "bounds:40,320,800,120")

    def test_bounds_readback_treats_unmarked_bullet_password_field_as_unverified(self):
        before_tree = {
            "nodes": [
                {
                    "id": "3", "resource_id": "", "text": "",
                    "bounds": {"x": 40, "y": 520, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                }
            ]
        }
        bullet_tree = {
            "nodes": [
                {
                    "id": "3", "resource_id": "", "text": "••••••••••",
                    "bounds": {"x": 40, "y": 520, "width": 800, "height": 120},
                    "properties": {"editable": True, "password": False},
                }
            ]
        }
        drv = self._make_android_driver([before_tree, bullet_tree])
        drv.a11y_daemon.set_text.return_value = {"ok": False, "error": "focus_target_mismatch"}

        res = drv._text(
            {
                "text": "SuperSecret",
                "replace": True,
                "_target_bounds": {"x": 40, "y": 520, "width": 800, "height": 120},
            }
        )
        self.assertEqual(res, {"text_verification": "unverified"})

    def test_sensitive_android_field_prefers_ime_when_available_and_uses_daemon_without_ime(self):
        drv = self._make_android_driver([{"nodes": []}])
        drv.a11y_daemon.set_text.return_value = {"ok": True, "applied": True}

        # With IME installed, sensitive password text prefers AndroidIme.
        drv._text(
            {
                "text": "hunter2",
                "replace": True,
                "_sensitive": True,
                "_target_bounds": {"x": 40, "y": 520, "width": 800, "height": 120},
            }
        )
        drv.ime.execute.assert_called_once_with("text.replace", "hunter2")
        drv.a11y_daemon.set_text.assert_not_called()

        # Without IME (e.g. physical device), daemon handles it with strict target bounds.
        drv.ime = None
        drv._text(
            {
                "text": "hunter2",
                "replace": True,
                "_sensitive": True,
                "_target_bounds": {"x": 40, "y": 520, "width": 800, "height": 120},
            }
        )
        drv.a11y_daemon.set_text.assert_called_once()
        self.assertEqual(drv.a11y_daemon.set_text.call_args.kwargs["target_bounds"], (40, 520, 800, 120))

    def test_text_clear_passes_target_bounds_to_daemon(self):
        drv = self._make_android_driver([{"nodes": []}])
        drv.a11y_daemon.set_text.return_value = {"ok": True, "applied": True, "verified": True}

        res = drv._text_clear(
            {
                "_target_resource_id": "ui_username",
                "_target_bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
            }
        )
        self.assertEqual(res, {"cleared": True, "method": "a11y_daemon"})
        kwargs = drv.a11y_daemon.set_text.call_args.kwargs
        self.assertEqual(kwargs["target_rid"], "ui_username")
        self.assertEqual(kwargs["target_bounds"], (40, 320, 800, 120))

    def test_automation_passes_target_bounds_for_scoped_text_and_set_value(self):
        recorded = []

        class _BoundsDriver:
            accepts_text_target = True
            accepts_text_target_bounds = True

            def capabilities(self):
                return ["tree.snapshot", "pointer.click", "text.replace", "text.insert", "text.clear"]

            def execute(self, command, params):
                if command == "tree.snapshot":
                    return {
                        "nodes": [
                            {
                                "id": "u1",
                                "role": "textbox",
                                "name": "ui_username",
                                "label": "ui_username",
                                "text": "",
                                "resource_id": "",
                                "visible": True,
                                "enabled": True,
                                "bounds": {"x": 40, "y": 320, "width": 800, "height": 120},
                                "properties": {"editable": True, "password": False},
                            }
                        ]
                    }
                if command in ("text.replace", "text.insert", "text.clear"):
                    recorded.append((command, dict(params)))
                return {"ok": True}

        class _FakeSess:
            id = "sess-153"
            target = "android"
            size = (1080, 2400)
            deadline = 10**9

        auto = automation.Automation(_FakeSess(), _BoundsDriver())
        with patch("automation.time.sleep"):
            auto._scoped_text("text.replace", {"selector": {"label": "ui_username"}, "text": "alice"})
            auto.set_element_value({"selector": {"label": "ui_username"}, "value": "bob"})

        self.assertEqual(recorded[0][0], "text.replace")
        self.assertEqual(recorded[0][1]["_target_bounds"], {"x": 40, "y": 320, "width": 800, "height": 120})
        self.assertEqual(recorded[1][0], "text.insert")
        self.assertEqual(recorded[1][1]["_target_bounds"], {"x": 40, "y": 320, "width": 800, "height": 120})


class Issue154LinuxX11PressKeysAndPasteTests(unittest.TestCase):
    """#154: X11Session.press_keys XSync/inter-key timing, modifier clearing, and CLIPBOARD ownership wait."""

    def _make_mock_x11_session(self, *, root=None):
        sess = object.__new__(x11_native.X11Session)
        sess._keysym_cache = {}
        sess._atom_cache = {"CLIPBOARD": 99}
        sess._lock = threading.Lock()
        sess._closed = False
        sess._display = 1
        if root is not None:
            sess._root = root
        sess._x11 = MagicMock()
        sess._xtst = MagicMock()
        ks_map = {b"Control_L": 0xFFE3, b"v": 0x0076, b"Shift_L": 0xFFE1, b"Shift_R": 0xFFE2}
        kc_map = {0xFFE3: 37, 0x0076: 55, 0xFFE1: 50, 0xFFE2: 62}
        rev_map = {v: k for k, v in kc_map.items()}
        sess._x11.XStringToKeysym.side_effect = lambda b: ks_map.get(b, 0)
        sess._x11.XKeysymToKeycode.side_effect = lambda _d, ks: kc_map.get(ks, 0)
        sess._x11.XkbKeycodeToKeysym.side_effect = lambda _d, kc, _g, _l: rev_map.get(kc, 0)
        return sess

    def test_press_keys_syncs_and_sleeps_between_events_for_ctrl_v_chord(self):
        sess = self._make_mock_x11_session()
        events = []
        sess._xtst.XTestFakeKeyEvent.side_effect = lambda _d, kc, down, _t: events.append(("key", kc, down))
        sess._x11.XSync.side_effect = lambda _d, _disc: events.append(("sync",))
        sleeps = []

        with patch("x11_native.time.sleep", side_effect=lambda s: sleeps.append(s)):
            ok = sess.press_keys(["Control_L", "v"])

        self.assertTrue(ok)
        # Every key press and release is immediately synchronized to the X server.
        self.assertEqual(
            events,
            [
                ("key", 37, 1), ("sync",),
                ("key", 55, 1), ("sync",),
                ("key", 55, 0), ("sync",),
                ("key", 37, 0), ("sync",),
            ],
        )
        # 3 inter-event gaps (after Control_L down, v down, v up), each 12ms by default.
        self.assertEqual(len(sleeps), 3)
        for s in sleeps:
            self.assertAlmostEqual(s, 0.012, places=6)

    def test_press_keys_honors_native_keys_disable_and_delay_env(self):
        sess = self._make_mock_x11_session()
        with patch.dict(os.environ, {"UI_TEST_X11_NATIVE_KEYS": "0"}, clear=False):
            self.assertFalse(sess.press_keys(["Control_L", "v"]))
        sess._xtst.XTestFakeKeyEvent.assert_not_called()

        sleeps = []
        with patch.dict(os.environ, {"UI_TEST_X11_NATIVE_KEYS": "1", "UI_TEST_X11_KEY_DELAY_MS": "20"}, clear=False), \
                patch("x11_native.time.sleep", side_effect=lambda s: sleeps.append(s)):
            self.assertTrue(sess.press_keys(["Control_L", "v"]))
        self.assertEqual(len(sleeps), 3)
        self.assertAlmostEqual(sleeps[0], 0.020, places=6)

    def test_press_keys_clears_stuck_shift_but_ignores_capslock_and_numlock(self):
        sess = self._make_mock_x11_session(root=1234)

        def fake_query_pointer(_d, _r, _rr, _cr, _rx, _ry, _wx, _wy, mask_ref):
            # ShiftMask (0x01) + LockMask (0x02) + Mod2Mask/NumLock (0x10)
            ctypes.cast(mask_ref, ctypes.POINTER(ctypes.c_uint)).contents.value = 0x13
            return 1

        sess._x11.XQueryPointer.side_effect = fake_query_pointer
        released_before = []
        sess._xtst.XTestFakeKeyEvent.side_effect = lambda _d, kc, down, _t: released_before.append((kc, down))

        with patch("x11_native.time.sleep"):
            self.assertTrue(sess.press_keys(["Control_L", "v"]))

        # Shift_L (50) and Shift_R (62) were released before Control_L (37) was pressed.
        self.assertEqual(released_before[:2], [(50, 0), (62, 0)])
        self.assertEqual(released_before[2:], [(37, 1), (55, 1), (55, 0), (37, 0)])

    def test_paste_once_waits_for_xclip_to_acquire_clipboard_ownership(self):
        driver = desktop_driver.DesktopDriver.__new__(desktop_driver.DesktopDriver)
        driver.target = "linux"
        driver.win = None
        driver.ax = None
        driver.x11_clipboard = True
        driver._x11_init_attempted = True
        fake_x11 = MagicMock()
        # Initial owner is 0x100; after 2 polls xclip takes ownership as 0x200.
        fake_x11.selection_owner.side_effect = [0x100, 0x100, 0x100, 0x200]
        driver._x11_session = fake_x11
        driver.press = MagicMock()

        fake_proc = MagicMock()
        fake_proc.stdin = io.BytesIO()
        fake_proc.poll.return_value = None
        fake_proc.wait.return_value = 0

        with patch("desktop_driver.subprocess.Popen", return_value=fake_proc), \
                patch("desktop_driver.time.sleep") as mock_sleep:
            res = driver._linux_x11_paste_once("top-secret")

        self.assertEqual(res, {"_paste_consumed": True})
        self.assertEqual(fake_x11.selection_owner.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 2)
        driver.press.assert_called_once_with(["ctrl", "v"])


class Issue155And156LinuxAtspiCacheTests(unittest.TestCase):
    """#155 & #156: Persistent --atspi-serve worker must not freeze stale AT-SPI2 trees/states."""

    def test_persistent_mode_disables_and_clears_atspi_cache_by_default(self):
        class _FakeAtspi:
            class Cache:
                NONE = 0
                ALL = 0xFFFF

        class _FakePyAtspi:
            Atspi = _FakeAtspi

        class _FakeDesktop:
            def __init__(self):
                self.masks = []
                self.clears = 0

            def set_cache_mask(self, mask):
                self.masks.append(mask)

            def clear_cache(self):
                self.clears += 1

        # Persistent worker defaults to 'default' (does NOT enable Atspi.Cache.ALL).
        desk_persistent = _FakeDesktop()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UI_TEST_LINUX_ATSPI_CACHE", None)
            mode = desktop_driver._enable_atspi_bulk_cache(desk_persistent, _FakePyAtspi, persistent=True)
        self.assertEqual(mode, "default")
        self.assertEqual(desk_persistent.masks, [])

        # Explicit opt-out sets Atspi.Cache.NONE.
        desk_none = _FakeDesktop()
        with patch.dict(os.environ, {"UI_TEST_LINUX_ATSPI_CACHE": "none"}, clear=False):
            mode_none = desktop_driver._enable_atspi_bulk_cache(desk_none, _FakePyAtspi, persistent=True)
        self.assertEqual(mode_none, "none")
        self.assertEqual(desk_none.masks, [0])

        # One-shot `--atspi` keeps bulk cache ALL by default.
        desk_oneshot = _FakeDesktop()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UI_TEST_LINUX_ATSPI_CACHE", None)
            mode2 = desktop_driver._enable_atspi_bulk_cache(desk_oneshot, _FakePyAtspi, persistent=False)
        self.assertEqual(mode2, "all")
        self.assertEqual(desk_oneshot.masks, [0xFFFF])

        # Explicit opt-in still clears cache in persistent mode.
        desk_optin = _FakeDesktop()
        with patch.dict(os.environ, {"UI_TEST_LINUX_ATSPI_CACHE": "all"}, clear=False):
            mode3 = desktop_driver._enable_atspi_bulk_cache(desk_optin, _FakePyAtspi, persistent=True)
        self.assertEqual(mode3, "all")
        self.assertEqual(desk_optin.clears, 1)
        self.assertEqual(desk_optin.masks, [0xFFFF])

    def test_consecutive_persistent_snapshots_reflect_dynamic_tree_and_state_mutations(self):
        class _FakeAtspi:
            class Cache:
                NONE = 0
                ALL = 0xFFFF

        class _StatefulNode:
            """Simulates libatspi2 caching: if cache_mask == ALL and clear_cache() wasn't called,
            serves stale children and states forever (reproducing #155 & #156)."""

            def __init__(self, name, role, *, enabled=True, children=None, cache_owner=None):
                self.name = name
                self._role = role
                self._enabled = enabled
                self._live_children = list(children or [])
                self._cache_owner = cache_owner
                self._cached_children = None
                self._cached_enabled = None

            def _is_cached(self):
                return self._cache_owner is not None and self._cache_owner.cache_mask == _FakeAtspi.Cache.ALL

            def invalidate_local_cache(self):
                self._cached_children = None
                self._cached_enabled = None
                for ch in self._live_children:
                    ch.invalidate_local_cache()

            @property
            def childCount(self):
                if self._is_cached():
                    if self._cached_children is None:
                        self._cached_children = list(self._live_children)
                    return len(self._cached_children)
                return len(self._live_children)

            def __getitem__(self, idx):
                if self._is_cached():
                    if self._cached_children is None:
                        self._cached_children = list(self._live_children)
                    return self._cached_children[idx]
                return self._live_children[idx]

            def getRoleName(self):
                return self._role

            def getRole(self):
                return self._role

            def get_interfaces(self):
                return ["Accessible", "Component", "Action"]

            def queryAction(self):
                return SimpleNamespace(nActions=1, getName=lambda _i: "click")

            def queryComponent(self):
                return SimpleNamespace(getExtents=lambda _c: SimpleNamespace(x=10, y=20, width=120, height=36))

            def getState(self):
                if self._is_cached():
                    if self._cached_enabled is None:
                        self._cached_enabled = self._enabled
                    en = self._cached_enabled
                else:
                    en = self._enabled
                states = {"showing", "active"}
                if en:
                    states.add("enabled")
                return SimpleNamespace(contains=lambda s: s in states)

        class _FakeApp:
            def __init__(self, window):
                self.name = "ComposeDesktopApp"
                self.toolkitName = "J2SE-access-bridge"
                self.cache_mask = None  # libatspi default when Atspi.Cache.ALL is not forced
                self._window = window
                self._window._cache_owner = self
                self.clears = 0

            def set_cache_mask(self, mask):
                self.cache_mask = mask

            def clear_cache(self):
                self.clears += 1
                self._window.invalidate_local_cache()

            def __iter__(self):
                return iter([self._window])

        class _FakeDesktop:
            def __init__(self, app):
                self.app = app
                self.cache_mask = None
                self.clears = 0

            def set_cache_mask(self, mask):
                self.cache_mask = mask
                self.app.set_cache_mask(mask)

            def clear_cache(self):
                self.clears += 1
                self.app.clear_cache()

            def __iter__(self):
                return iter([self.app])

        continue_btn = _StatefulNode("Continue", "push button", enabled=False)
        window = _StatefulNode("Onboarding", "frame", enabled=True, children=[continue_btn])
        app = _FakeApp(window)
        continue_btn._cache_owner = app
        desktop = _FakeDesktop(app)

        fake_pyatspi = SimpleNamespace(
            Atspi=_FakeAtspi,
            Registry=SimpleNamespace(getDesktop=lambda _i: desktop),
            DESKTOP_COORDS=0,
            STATE_SHOWING="showing",
            STATE_ACTIVE="active",
            STATE_ENABLED="enabled",
            STATE_FOCUSED="focused",
            STATE_SELECTED="selected",
            STATE_CHECKED="checked",
            STATE_EDITABLE="editable",
            ROLE_PASSWORD_TEXT="password text",
        )

        with patch.dict(sys.modules, {"pyatspi": fake_pyatspi}):
            snap1 = desktop_driver.linux_tree(limit=200, persistent=True)
            btn1 = next(n for n in snap1["nodes"] if n["name"] == "Continue")
            self.assertFalse(btn1["enabled"])
            self.assertFalse(any(n["name"] == "Set up provider" for n in snap1["nodes"]))

            # Mutate live UI: enable Continue (#155) and open modal button (#156).
            continue_btn._enabled = True
            modal_btn = _StatefulNode("Set up provider", "push button", enabled=True, cache_owner=app)
            window._live_children.append(modal_btn)

            snap2 = desktop_driver.linux_tree(limit=200, persistent=True)
            btn2 = next(n for n in snap2["nodes"] if n["name"] == "Continue")
            self.assertTrue(btn2["enabled"])
            self.assertTrue(any(n["name"] == "Set up provider" for n in snap2["nodes"]))

            # Verify snapshot_engine diff sees the change (not unchanged: true).
            c1 = snapshot_engine.build_compact_snapshot({"snapshot_id": "s1", **snap1}, generation=1, viewport=(1280, 800))
            prev = {
                "generation": 1,
                "snapshot_id": "s1",
                "raw": {"snapshot_id": "s1", **snap1},
                "compact": c1,
                "viewport": (1280, 800),
                "identity_to_ref": c1.get("_identity_to_ref", {}),
                "next_ref_counter": c1.get("_next_ref_counter", 1),
            }
            diff = snapshot_engine.diff_snapshots(prev, {"snapshot_id": "s2", **snap2}, curr_generation=2, curr_viewport=(1280, 800))
            self.assertFalse(diff["unchanged"])
            self.assertGreaterEqual(diff["counts"]["added"], 1)

    def test_linux_atspi_worker_env_opt_out_uses_oneshot_mode(self):
        drv = desktop_driver.DesktopDriver.__new__(desktop_driver.DesktopDriver)
        drv.target = "linux"
        drv.win = None
        drv.ax = None
        drv._query_line_worker = MagicMock()

        with patch.dict(os.environ, {"UI_TEST_LINUX_ATSPI_WORKER": "0"}, clear=False), \
                patch("desktop_driver.os_command", return_value=b'{"nodes":[{"id":"atspi:0"}],"truncated":false}') as cmd_mock:
            out = drv.tree({"limit": 100})

        drv._query_line_worker.assert_not_called()
        cmd_mock.assert_called_once()
        self.assertEqual(out["performance"]["engine"], "linux_atspi")
        self.assertEqual(len(out["nodes"]), 1)


if __name__ == "__main__":
    unittest.main()
