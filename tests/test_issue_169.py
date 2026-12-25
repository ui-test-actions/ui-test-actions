"""Deterministic unit & mock tests for Issue #169 (macOS AX & Windows JAB/pipe optimizations)."""

from __future__ import annotations

from contextlib import nullcontext
import io
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import automation
import desktop_driver
from desktop_driver import DesktopDriver, MacAccessibility, _probe_macos_usernotificationcenter_pid
import windows_jab
from windows_jab import (
    WindowsJavaAccessBridge,
    parse_jab_node_target,
    walk_jab_tree,
)


class _FakeMacEl:
    def __init__(self, attrs, *, bounds=None):
        self.attrs = dict(attrs)
        self._bounds = bounds


class TestIssue169MacWindowsSheetOptimization(unittest.TestCase):
    """#169.1: MacAccessibility.windows() eliminates N+1 AXSheet Mach IPC storms while preserving D11."""

    def _make_ax(
        self,
        *,
        apps_by_pid,
        front_pid=None,
        cg_pids=(),
        running_pids=None,
        batched=True,
    ):
        ax = MacAccessibility.__new__(MacAccessibility)
        ax.known_windows = {}
        ax._pressable = {}
        ax._ax_value_type_id = 99
        ax._has_ax_value_get_type = True
        ax.cf = None
        ax.objc = SimpleNamespace(autorelease_pool=nullcontext)
        ax.attr_reads = []
        ax.multi_reads = []

        err_sentinel = object()
        sys_wide = _FakeMacEl({"AXFocusedApplication": apps_by_pid.get(front_pid) if front_pid is not None else None})

        def copy_single(el, name, _out):
            ax.attr_reads.append((el, name))
            if isinstance(el, _FakeMacEl) and name in el.attrs:
                return 0, el.attrs[name]
            return -25205, None

        def copy_multi(el, names, _opts, _out):
            ax.multi_reads.append((el, tuple(names)))
            data = el.attrs if isinstance(el, _FakeMacEl) else {}
            return 0, [data.get(n, err_sentinel) for n in names]

        ax._is_ax_error_value = lambda val: val is None or val is err_sentinel

        ax_ns = SimpleNamespace(
            AXUIElementCreateApplication=lambda pid: apps_by_pid.get(pid),
            AXUIElementSetMessagingTimeout=lambda _app, _t: 0,
            AXUIElementCopyAttributeValue=copy_single,
            AXUIElementCreateSystemWide=lambda: sys_wide,
            AXUIElementGetPid=lambda el, _: (
                (0, next((p for p, a in apps_by_pid.items() if a is el), 0))
                if el is not None else (-25201, 0)
            ),
            AXUIElementPerformAction=lambda _el, _act: 0,
        )
        if batched:
            ax_ns.AXUIElementCopyMultipleAttributeValues = copy_multi
        ax.ax = ax_ns

        reg_pids = list(running_pids) if running_pids is not None else list(apps_by_pid.keys())
        running_apps = [
            SimpleNamespace(
                activationPolicy=lambda: 0,
                processIdentifier=lambda p=p: p,
                localizedName=lambda p=p: f"App{p}",
                bundleIdentifier=lambda p=p: f"com.app.{p}",
            )
            for p in reg_pids
        ]
        by_pid_ra = {p: ra for p, ra in zip(reg_pids, running_apps)}
        front_ra = by_pid_ra.get(front_pid) if front_pid is not None else None
        ax.appkit = SimpleNamespace(
            NSApplicationActivationPolicyRegular=0,
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda pid: by_pid_ra.get(pid),
            ),
            NSWorkspace=SimpleNamespace(
                sharedWorkspace=lambda: SimpleNamespace(
                    runningApplications=lambda: running_apps,
                    frontmostApplication=lambda: front_ra,
                )
            ),
        )
        ax.quartz = SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=lambda _opts, _wid: [
                {
                    "kCGWindowLayer": 0,
                    "kCGWindowAlpha": 1.0,
                    "kCGWindowOwnerPID": p,
                    "kCGWindowOwnerName": f"App{p}",
                    "kCGWindowBounds": {"Width": 800, "Height": 600},
                }
                for p in cg_pids
            ],
        )
        ax.bounds = lambda el: el._bounds if isinstance(el, _FakeMacEl) else None
        return ax

    def test_ax_sheets_non_empty_skips_ax_children_entirely(self):
        for batched in (True, False):
            with self.subTest(batched=batched):
                sheet = _FakeMacEl({"AXRole": "AXSheet"})
                children = [_FakeMacEl({"AXRole": "AXButton"}) for _ in range(25)]
                win = _FakeMacEl(
                    {
                        "AXRole": "AXWindow",
                        "AXTitle": "Unsaved.txt",
                        "AXModal": False,
                        "AXSheets": [sheet],
                        "AXChildren": children,
                    },
                    bounds={"x": 0, "y": 0, "width": 800, "height": 600},
                )
                app = _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "CotEditor", "AXWindows": [win]})
                ax = self._make_ax(apps_by_pid={101: app}, front_pid=101, cg_pids=(101,), batched=batched)

                wins = ax.windows()
                self.assertEqual(len(wins), 1)
                self.assertTrue(wins[0]["blocked"])
                # AXChildren must NEVER be requested in win_attrs or single reads when AXSheets is non-empty!
                for _el, names in ax.multi_reads:
                    self.assertNotIn("AXChildren", names)
                self.assertFalse(any(attr == "AXChildren" for _el, attr in ax.attr_reads))
                self.assertFalse(any(el in children for el, _attr in ax.attr_reads))

    def test_background_apps_skip_ax_children_scan_while_foreground_detects_d11_sheet_and_stops_early(self):
        bg_children = [_FakeMacEl({"AXRole": "AXButton"}) for _ in range(30)]
        bg_win_plain = _FakeMacEl(
            {"AXRole": "AXWindow", "AXTitle": "Finder", "AXModal": False, "AXSheets": [], "AXChildren": bg_children},
            bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        )
        bg_win_with_axsheets = _FakeMacEl(
            {
                "AXRole": "AXWindow",
                "AXTitle": "Mail",
                "AXModal": False,
                "AXSheets": [_FakeMacEl({"AXRole": "AXSheet"})],
                "AXChildren": bg_children,
            },
            bounds={"x": 10, "y": 10, "width": 800, "height": 600},
        )
        fg_c0 = _FakeMacEl({"AXRole": "AXButton"})
        fg_sheet = _FakeMacEl({"AXRole": "AXSheet"})
        fg_c2 = _FakeMacEl({"AXRole": "AXStaticText"})
        fg_c3 = _FakeMacEl({"AXRole": "AXGroup"})
        fg_win = _FakeMacEl(
            {
                "AXRole": "AXWindow",
                "AXTitle": "Document",
                "AXModal": False,
                "AXSheets": [],
                "AXChildren": [fg_c0, fg_sheet, fg_c2, fg_c3],
            },
            bounds={"x": 20, "y": 20, "width": 900, "height": 700},
        )
        apps = {
            10: _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "CotEditor", "AXWindows": [fg_win]}),
            20: _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "Finder", "AXWindows": [bg_win_plain]}),
            30: _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "Mail", "AXWindows": [bg_win_with_axsheets]}),
        }
        ax = self._make_ax(apps_by_pid=apps, front_pid=10, cg_pids=(10, 20, 30), batched=True)

        wins = {w["title"]: w for w in ax.windows()}
        self.assertTrue(wins["Document"]["blocked"], "frontmost AXChildren-only AXSheet must be detected (D11)")
        self.assertFalse(wins["Finder"]["blocked"])
        self.assertTrue(wins["Mail"]["blocked"], "background window with AXSheets still reports blocked=True")

        # Background apps must have ZERO AXChildren or child AXRole IPCs.
        children_read_targets = [el for el, attr in ax.attr_reads if attr == "AXChildren"]
        self.assertEqual(children_read_targets, [fg_win])
        role_queried_children = [el for el, attr in ax.attr_reads if attr == "AXRole"]
        # Foreground scan must stop immediately on fg_sheet and never inspect fg_c2 or fg_c3!
        self.assertEqual(role_queried_children, [fg_c0, fg_sheet])
        self.assertNotIn(fg_c2, role_queried_children)
        self.assertNotIn(fg_c3, role_queried_children)

    def test_unknown_front_pid_and_recent_close_preserve_d11_child_sheet_detection(self):
        # 1. Unknown front_pid (minimal mock without AXFocusedApplication / CG / frontmostApplication)
        sheet = _FakeMacEl({"AXRole": "AXSheet"})
        win = _FakeMacEl(
            {"AXRole": "AXWindow", "AXTitle": "Draft", "AXModal": False, "AXSheets": [], "AXChildren": [sheet]},
            bounds={"x": 0, "y": 0, "width": 600, "height": 400},
        )
        app = _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "Editor", "AXWindows": [win]})
        ax = self._make_ax(apps_by_pid={50: app}, front_pid=None, cg_pids=(), running_pids=[50], batched=False)
        wins = ax.windows()
        self.assertEqual(len(wins), 1)
        self.assertTrue(wins[0]["blocked"])

        # 2. windows.close on a background app window ensures subsequent windows() poll detects child AXSheet
        bg_close_btn = _FakeMacEl({"AXRole": "AXButton"})
        bg_win = _FakeMacEl(
            {
                "AXRole": "AXWindow",
                "AXTitle": "UnsavedBG",
                "AXModal": False,
                "AXSheets": [],
                "AXChildren": [sheet],
                "AXCloseButton": bg_close_btn,
            },
            bounds={"x": 0, "y": 0, "width": 600, "height": 400},
        )
        fg_win = _FakeMacEl(
            {"AXRole": "AXWindow", "AXTitle": "ActiveFG", "AXModal": False, "AXSheets": [], "AXChildren": []},
            bounds={"x": 0, "y": 0, "width": 600, "height": 400},
        )
        apps2 = {
            60: _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "FG", "AXWindows": [fg_win]}),
            70: _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "BG", "AXWindows": [bg_win]}),
        }
        ax2 = self._make_ax(apps_by_pid=apps2, front_pid=60, cg_pids=(60, 70), batched=True)
        initial = {w["title"]: w for w in ax2.windows()}
        self.assertFalse(initial["UnsavedBG"]["blocked"])
        ax2.window_action("windows.close", {"id": initial["UnsavedBG"]["id"]})
        after_close = {w["title"]: w for w in ax2.windows()}
        self.assertTrue(after_close["UnsavedBG"]["blocked"])

    def test_modal_window_skips_child_scan_and_large_children_list_is_bounded(self):
        modal_children = [_FakeMacEl({"AXRole": "AXButton"}) for _ in range(10)]
        modal_win = _FakeMacEl(
            {"AXRole": "AXWindow", "AXTitle": "Modal", "AXModal": True, "AXSheets": [], "AXChildren": modal_children},
            bounds={"x": 0, "y": 0, "width": 300, "height": 200},
        )
        # 120 children with AXSheet at the very end -> bounded scan checks head & tail and still finds it!
        huge_children = [_FakeMacEl({"AXRole": "AXButton"}) for _ in range(119)] + [_FakeMacEl({"AXRole": "AXSheet"})]
        doc_win = _FakeMacEl(
            {"AXRole": "AXWindow", "AXTitle": "Huge", "AXModal": False, "AXSheets": [], "AXChildren": huge_children},
            bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        )
        app = _FakeMacEl({"AXRole": "AXApplication", "AXTitle": "App", "AXWindows": [modal_win, doc_win]})
        ax = self._make_ax(apps_by_pid={88: app}, front_pid=88, cg_pids=(88,), batched=True)

        wins = {w["title"]: w for w in ax.windows()}
        self.assertFalse(wins["Modal"]["blocked"])
        self.assertTrue(wins["Huge"]["blocked"])
        # Modal children were never queried; Huge scan checked at most _WINDOW_SHEET_CHILD_SCAN_LIMIT children.
        role_reads = [el for el, attr in ax.attr_reads if attr == "AXRole"]
        self.assertFalse(any(el in modal_children for el in role_reads))
        self.assertLessEqual(len(role_reads), MacAccessibility._WINDOW_SHEET_CHILD_SCAN_LIMIT)


class TestIssue169MacFrontmostFastPath(unittest.TestCase):
    """#169.2: Fast AXFocusedApplication foreground path skips CGWindowList & NSWorkspace when Probe 1 succeeds."""

    def _build_probe_ax(self, *, ax_pid=555, ax_title="Kira", cg_pid=777, ws_pid=888):
        target_win = _FakeMacEl({"AXRole": "AXWindow", "AXTitle": "Main"}, bounds={"x": 0, "y": 0, "width": 800, "height": 600})
        app_el = _FakeMacEl({"AXRole": "AXApplication", "AXTitle": ax_title, "AXFocusedWindow": target_win})
        sys_wide = _FakeMacEl({"AXFocusedApplication": app_el if ax_pid is not None else None})

        ax = MacAccessibility.__new__(MacAccessibility)
        ax.known_windows = {"mac:555:1": (555, target_win)}
        ax._pressable = {}
        ax.cf = None
        ax.objc = SimpleNamespace(autorelease_pool=nullcontext)
        ax.probe_counts = {"ax": 0, "cg": 0, "ws": 0}

        def get_sys_wide():
            ax.probe_counts["ax"] += 1
            return sys_wide

        def cg_list(_opts, _wid):
            ax.probe_counts["cg"] += 1
            if cg_pid is None:
                return []
            return [
                {
                    "kCGWindowLayer": 0,
                    "kCGWindowAlpha": 1.0,
                    "kCGWindowOwnerPID": cg_pid,
                    "kCGWindowOwnerName": f"CGApp{cg_pid}",
                    "kCGWindowBounds": {"Width": 800, "Height": 600},
                }
            ]

        def shared_ws():
            ax.probe_counts["ws"] += 1
            return SimpleNamespace(
                frontmostApplication=lambda: (
                    SimpleNamespace(processIdentifier=lambda: ws_pid, localizedName=lambda: f"WSApp{ws_pid}")
                    if ws_pid is not None else None
                )
            )

        running_target = SimpleNamespace(
            activationPolicy=lambda: 0,
            activateWithOptions_=lambda _opts: True,
            unhide=lambda: None,
            bundleURL=lambda: None,
            localizedName=lambda: ax_title,
        )
        ax.appkit = SimpleNamespace(
            NSApplicationActivationPolicyRegular=0,
            NSApplicationActivateIgnoringOtherApps=1 << 1,
            NSApplicationActivateAllWindows=1 << 0,
            NSWorkspace=SimpleNamespace(sharedWorkspace=shared_ws),
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda _pid: running_target
            ),
        )
        ax.ax = SimpleNamespace(
            AXUIElementCreateSystemWide=get_sys_wide,
            AXUIElementGetPid=lambda _el, _: (0, ax_pid) if ax_pid is not None else (-25201, 0),
            AXUIElementPerformAction=lambda _el, _act: 0,
            AXUIElementSetAttributeValue=lambda _el, _attr, _val: 0,
        )
        ax.quartz = SimpleNamespace(
            kCGWindowListOptionOnScreenOnly=1,
            kCGWindowListExcludeDesktopElements=16,
            kCGNullWindowID=0,
            CGWindowListCopyWindowInfo=cg_list,
        )
        ax.app = lambda _pid: app_el
        ax.value = lambda el, attr: el.attrs.get(attr) if isinstance(el, _FakeMacEl) else None
        ax.bounds = lambda el: el._bounds if isinstance(el, _FakeMacEl) else None
        return ax, target_win

    def test_foreground_tree_and_unc_probe_skip_cg_and_ws_when_ax_probe_succeeds(self):
        ax, _win = self._build_probe_ax(ax_pid=555, ax_title="Kira", cg_pid=777, ws_pid=888)

        wid, pid = ax.foreground()
        self.assertEqual(pid, 555)
        self.assertTrue(wid.startswith("mac:555:"))
        self.assertEqual(ax.probe_counts, {"ax": 1, "cg": 0, "ws": 0})

        snap = ax.tree(limit=20)
        self.assertTrue(snap["nodes"][0]["id"].startswith("mac:555:"))
        self.assertEqual(ax.probe_counts, {"ax": 2, "cg": 0, "ws": 0})

        # _probe_macos_usernotificationcenter_pid on a real MacAccessibility also uses fast path.
        ax_unc, _ = self._build_probe_ax(ax_pid=4539, ax_title="UserNotificationCenter", cg_pid=777, ws_pid=888)
        unc_pid, probed = _probe_macos_usernotificationcenter_pid(ax=ax_unc)
        self.assertEqual((unc_pid, probed), (4539, True))
        self.assertEqual(ax_unc.probe_counts, {"ax": 1, "cg": 0, "ws": 0})

    def test_fast_path_falls_back_to_cg_and_ws_without_re_running_ax_probe(self):
        ax, _win = self._build_probe_ax(ax_pid=None, cg_pid=777, ws_pid=888)
        readings = ax._frontmost_readings_fast()
        self.assertEqual(readings["pid"], 777)
        self.assertEqual(readings["source"], "cg_window_list")
        # Probe 1 ran ONCE (not twice on fallback!), Probe 2 and Probe 3 ran once.
        self.assertEqual(ax.probe_counts, {"ax": 1, "cg": 1, "ws": 1})

        # When both AX and CG are unavailable, falls back to NSWorkspace.
        ax2, _ = self._build_probe_ax(ax_pid=None, cg_pid=None, ws_pid=888)
        self.assertEqual(ax2._frontmost_pid_fast(), 888)
        self.assertEqual(ax2.probe_counts, {"ax": 1, "cg": 1, "ws": 1})

    def test_monkeypatched_and_subclassed_frontmost_readings_are_honored_with_zero_args(self):
        # 1. Instance monkeypatch (matching existing desktop tests)
        ax, _ = self._build_probe_ax(ax_pid=555, cg_pid=777, ws_pid=888)
        calls = []

        def fake_zero_arg():
            calls.append(1)
            return {"pid": 999, "name": "PatchedApp"}

        ax._frontmost_readings = fake_zero_arg
        wid, pid = ax.foreground()
        self.assertEqual(pid, 999)
        self.assertTrue(wid.startswith("mac:999:"))
        snap = ax.tree(limit=10)
        self.assertTrue(snap["nodes"][0]["id"].startswith("mac:999:"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(ax.probe_counts, {"ax": 0, "cg": 0, "ws": 0})

        # 2. Subclass override
        class _SubMacAX(MacAccessibility):
            def _frontmost_readings(self):
                return {"pid": 321, "name": "SubclassApp"}

        sub = _SubMacAX.__new__(_SubMacAX)
        sub.objc = SimpleNamespace(autorelease_pool=nullcontext)
        self.assertEqual(sub._frontmost_pid_fast(), 321)

    def test_windows_focus_still_runs_all_three_probes_for_conflict_diagnostics(self):
        ax, _ = self._build_probe_ax(ax_pid=555, ax_title="Kira", cg_pid=555, ws_pid=888)
        res = ax.window_action("windows.focus", {"id": "mac:555:1"})
        self.assertTrue(res["verified"])
        self.assertEqual(res["ax_focused_pid"], 555)
        self.assertEqual(res["cg_top_window_pid"], 555)
        self.assertEqual(res["nsworkspace_pid"], 888)
        self.assertGreaterEqual(ax.probe_counts["cg"], 1)
        self.assertGreaterEqual(ax.probe_counts["ws"], 1)


class _FakeJabEnv:
    """In-memory mock for user32 + WindowsAccessBridge-64.dll usable on Linux."""

    def __init__(self, *, action_ok=True, queued_messages=2):
        self.pending_messages = queued_messages
        self.translated = 0
        self.dispatched = 0
        self.peek_calls = 0
        self.windows_run_calls = 0
        self.performed = []
        self.action_ok = action_ok
        self.tree_defs = {
            100: dict(name="SwingDemo", role="frame", states="enabled,visible,showing", bounds=(0, 0, 640, 480), children=[101, 102]),
            101: dict(name="Submit", role="push button", states="enabled,visible,showing", bounds=(20, 40, 120, 36), actions=["click"]),
            102: dict(name="Email", role="text", states="enabled,visible,showing,editable", bounds=(20, 90, 200, 30), text="a@b.c"),
        }

        outer = self

        class _User32:
            def PeekMessageW(self, _msg_ptr, _hwnd, _min, _max, remove):
                outer.peek_calls += 1
                if remove == 1 and outer.pending_messages > 0:
                    outer.pending_messages -= 1
                    return 1
                return 0

            def TranslateMessage(self, _msg_ptr):
                outer.translated += 1
                return 1

            def DispatchMessageW(self, _msg_ptr):
                outer.dispatched += 1
                return 0

        def _make_fn(fn):
            def _wrapped(*args, **kwargs):
                return fn(*args, **kwargs)
            return _wrapped

        class _JabDll:
            def __init__(self):
                self.Windows_run = _make_fn(self._windows_run)
                self.isJavaWindow = _make_fn(self._is_java_window)
                self.getAccessibleContextFromHWND = _make_fn(self._get_ac_from_hwnd)
                self.getAccessibleContextInfo = _make_fn(self._get_ac_info)
                self.getAccessibleChildFromContext = _make_fn(self._get_child)
                self.getAccessibleTextInfo = _make_fn(self._get_text_info)
                self.getAccessibleTextRange = _make_fn(self._get_text_range)
                self.getAccessibleActions = _make_fn(self._get_actions)
                self.doAccessibleActions = _make_fn(self._do_actions)
                self.releaseJavaObject = _make_fn(self._release)

            def _windows_run(self):
                outer.windows_run_calls += 1

            def _is_java_window(self, hwnd):
                return 1 if hwnd == 0xCAFE else 0

            def _get_ac_from_hwnd(self, hwnd, vm_ptr, ac_ptr):
                if hwnd != 0xCAFE:
                    return 0
                vm_ptr._obj.value = 7
                ac_ptr._obj.value = 100
                return 1

            def _get_ac_info(self, _vm, ac, info_ptr):
                spec = outer.tree_defs.get(ac)
                if not spec:
                    return 0
                info = info_ptr._obj
                info.name = spec["name"]
                info.role = spec["role"]
                info.role_en_US = spec["role"]
                info.states = spec["states"]
                info.states_en_US = spec["states"]
                info.childrenCount = len(spec.get("children", ()))
                info.x, info.y, info.width, info.height = spec["bounds"]
                info.accessibleAction = 1 if spec.get("actions") else 0
                info.accessibleText = 1 if spec.get("text") else 0
                return 1

            def _get_child(self, _vm, ac, idx):
                children = outer.tree_defs.get(ac, {}).get("children", ())
                return children[idx] if 0 <= idx < len(children) else 0

            def _get_text_info(self, _vm, ac, tinfo_ptr, _x, _y):
                tinfo_ptr._obj.charCount = len(outer.tree_defs.get(ac, {}).get("text", ""))
                return 1

            def _get_text_range(self, _vm, ac, start, end, buf, _buf_len):
                buf.value = outer.tree_defs.get(ac, {}).get("text", "")[start : end + 1]
                return 1

            def _get_actions(self, _vm, ac, acts_ptr):
                acts = outer.tree_defs.get(ac, {}).get("actions", ())
                acts_ptr._obj.actionsCount = len(acts)
                for i, a in enumerate(acts):
                    acts_ptr._obj.actionInfo[i].name = a
                return 1

            def _do_actions(self, vm_id, ac, todo_ptr, fail_ptr):
                outer.performed.append((vm_id, ac, todo_ptr._obj.actions[0].name))
                fail_ptr._obj.value = -1 if outer.action_ok else 0
                return 1 if outer.action_ok else 0

            def _release(self, _vm, _ac):
                pass

        self.user32 = _User32()
        self.dll = _JabDll()

    def windll_factory(self, name, **_kwargs):
        if str(name).lower() == "user32":
            return self.user32
        return self.dll


class TestIssue169WindowsJabOptimizationAndSemanticClick(unittest.TestCase):
    """#169.3: Drain-only JAB message pumping, perform_action() API, and DesktopDriver semantic click."""

    def test_jab_worker_drains_without_per_request_sleeps_and_roundtrips_perform_action(self):
        env = _FakeJabEnv(action_ok=True, queued_messages=3)
        post_startup_sleeps = []
        startup_done = threading.Event()
        real_sleep = time.sleep

        def spy_sleep(secs):
            if startup_done.is_set():
                post_startup_sleeps.append(secs)
            real_sleep(secs)

        with patch("windows_jab.platform.system", return_value="Windows"), \
                patch.object(windows_jab.ctypes, "WinDLL", side_effect=env.windll_factory, create=True), \
                patch.object(WindowsJavaAccessBridge, "_STARTUP_PUMP_S", 0.01), \
                patch("windows_jab.time.sleep", side_effect=spy_sleep):
            jab = WindowsJavaAccessBridge(dll_path=Path("fake-jab.dll"))
            try:
                self.assertIsNone(jab.error)
                self.assertTrue(jab.available)
                self.assertEqual(env.windows_run_calls, 1)
                self.assertEqual(env.dispatched, 3)
                startup_done.set()

                # Queue fresh Win32 messages and verify 10 consecutive snapshot + action calls
                # run with ZERO per-request fixed sleeps (previously 50-100ms * 10 = 500-1000ms!).
                env.pending_messages = 2
                t0 = time.monotonic()
                for _ in range(5):
                    snap = jab.snapshot_hwnd(0xCAFE, pid=4321, limit=50)
                    self.assertIsNotNone(snap)
                    self.assertEqual(len(snap["nodes"]), 3)
                    ok = jab.perform_action(0xCAFE, [0], "click")
                    self.assertTrue(ok)
                elapsed = time.monotonic() - t0

                self.assertEqual(post_startup_sleeps, [], "request path must not sleep per request")
                self.assertLess(elapsed, 0.4, f"10 JAB round-trips took too long: {elapsed:.3f}s")
                self.assertEqual(env.dispatched, 5)
                self.assertEqual(len(env.performed), 5)
                self.assertEqual(env.performed[0], (7, 101, "click"))
                self.assertFalse(jab.perform_action(0xCAFE, [0], ""))
                self.assertGreaterEqual(WindowsJavaAccessBridge._IDLE_POLL_S, 0.2)
            finally:
                jab.close()
                self.assertFalse(jab.available)
                self.assertFalse(jab.perform_action(0xCAFE, [0], "click"))

    def test_parse_jab_node_target_handles_ids_snapshots_explicit_fields_and_invalid_inputs(self):
        self.assertEqual(
            parse_jab_node_target({"id": "jab:4321:0.2.5", "window_id": "0xcafe"}),
            (0xCAFE, [2, 5]),
        )
        self.assertEqual(
            parse_jab_node_target({"id": "jab:4321:0", "window_id": "0x10"}),
            (0x10, []),
        )
        self.assertEqual(
            parse_jab_node_target({"id": "jab:4321:0.1"}, {"jab": {"vm_id": 7, "hwnd": "0xbeef"}}),
            (0xBEEF, [1]),
        )
        self.assertEqual(
            parse_jab_node_target({"id": "jab:4321:custom", "hwnd": 0x1234, "child_path": [0, 3]}),
            (0x1234, [0, 3]),
        )
        for bad in (
            {"id": "win:4321:42.1", "window_id": "0xcafe"},
            {"id": "jab:4321:0.1"},
            {"id": "jab:4321:1.0", "window_id": "0xcafe"},
            {"id": "jab:4321:0.-1", "window_id": "0xcafe"},
            {"id": "jab:4321:0.1", "hwnd": True},
            {"id": "jab:4321:0.1", "hwnd": 0xCAFE, "child_path": [True]},
            {"id": "jab:4321:0.1", "hwnd": 0xCAFE, "child_path": [-1]},
        ):
            self.assertIsNone(parse_jab_node_target(bad), bad)

    def test_desktop_driver_try_semantic_click_wires_jab_perform_action_and_falls_back(self):
        drv = object.__new__(DesktopDriver)
        drv.target = "windows"
        drv.win = MagicMock()
        drv.ax = None
        drv.jab = MagicMock()
        drv.jab.available = True
        drv.jab.perform_action.return_value = True

        btn = {
            "id": "jab:4321:0.0",
            "role": "button",
            "name": "Submit",
            "window_id": "0xcafe",
            "actions": ["click"],
            "visible": True,
            "enabled": True,
            "bounds": {"x": 20, "y": 40, "width": 120, "height": 36},
            "properties": {"clickable": True},
        }
        res = drv.try_semantic_click(btn)
        self.assertEqual(res, {"ok": True, "method": "jab_action", "action": "click", "node_id": "jab:4321:0.0"})
        drv.jab.perform_action.assert_called_once_with(0xCAFE, [0], "click")

        # Returns None on perform_action False or exception so coordinate click fallback runs cleanly.
        drv.jab.perform_action.reset_mock()
        drv.jab.perform_action.return_value = False
        self.assertIsNone(drv.try_semantic_click(btn))

        drv.jab.perform_action.side_effect = RuntimeError("jab rpc error")
        self.assertIsNone(drv.try_semantic_click(btn))
        drv.jab.perform_action.side_effect = None
        drv.jab.perform_action.return_value = True

        # Non-JAB UIA node, editable JAB textbox, password field, and non-click combobox return None.
        self.assertIsNone(drv.try_semantic_click({"id": "win:4321:42.1", "role": "button", "window_id": "0xcafe"}))
        self.assertIsNone(drv.try_semantic_click({
            "id": "jab:4321:0.1", "role": "textbox", "window_id": "0xcafe",
            "actions": ["caret-forward"], "properties": {"editable": True, "clickable": True},
        }))
        self.assertIsNone(drv.try_semantic_click({
            "id": "jab:4321:0.2", "role": "textbox", "window_id": "0xcafe",
            "properties": {"password": True, "clickable": True},
        }))
        self.assertIsNone(drv.try_semantic_click({
            "id": "jab:4321:0.3", "role": "combobox", "window_id": "0xcafe",
            "actions": ["togglePopup"],
        }))

        # End-to-end check with Automation.click_element: JAB semantic click avoids pointer.click;
        # when JAB action returns False, Automation falls back to coordinate pointer.click.
        pointer_clicks = []

        class _WinAutoDrv(DesktopDriver):
            def __init__(self, jab_mock):
                self.target = "windows"
                self.win = MagicMock()
                self.ax = None
                self.jab = jab_mock

            def capabilities(self):
                return {"tree.snapshot", "pointer.click"}

            def execute(self, command, params):
                if command == "tree.snapshot":
                    return {
                        "nodes": [
                            {"id": "jab:4321:0", "parent_id": None, "role": "window", "name": "Demo",
                             "window_id": "0xcafe", "visible": True, "enabled": True,
                             "bounds": {"x": 0, "y": 0, "width": 640, "height": 480}},
                            dict(btn, parent_id="jab:4321:0"),
                        ],
                        "jab": {"vm_id": 7, "hwnd": "0xcafe"},
                        "truncated": False,
                    }
                if command == "pointer.click":
                    pointer_clicks.append((params["x"], params["y"]))
                    return {}
                raise AssertionError(f"unexpected {command}")

        sess = MagicMock(target="windows", size=(640, 480), deadline=time.monotonic() + 300, startup={})
        jab_mock = MagicMock(available=True)
        jab_mock.perform_action.return_value = True
        auto = automation.Automation(sess, _WinAutoDrv(jab_mock))

        st, rep = auto.execute({"command": "element.click", "params": {"selector": {"name": "Submit"}}})
        self.assertEqual(st, 200, rep)
        self.assertEqual(rep["result"]["method"], "jab_action")
        self.assertEqual(pointer_clicks, [])

        jab_mock.perform_action.return_value = False
        st2, rep2 = auto.execute({"command": "element.click", "params": {"selector": {"name": "Submit"}}})
        self.assertEqual(st2, 200, rep2)
        self.assertEqual(pointer_clicks, [(80, 58)])


class TestIssue169WindowsPersistentLineReader(unittest.TestCase):
    """#169.4: Windows _read_line_with_deadline uses one persistent daemon reader thread per worker."""

    def test_spawns_exactly_one_reader_thread_across_reads_timeouts_and_eof(self):
        real_thread = threading.Thread
        created_threads = []

        def counting_thread(*args, **kwargs):
            t = real_thread(*args, **kwargs)
            created_threads.append(t)
            return t

        r_fd, w_fd = os.pipe()
        stdout = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
        writer = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
        proc = SimpleNamespace(stdin=None, stdout=stdout, poll=lambda: 0, wait=lambda timeout=1: 0)
        try:
            with patch("desktop_driver.platform.system", return_value="Windows"), \
                    patch("desktop_driver.threading.Thread", side_effect=counting_thread):
                # 1. Multiple sequential lines reuse the single persistent reader thread.
                for idx in range(5):
                    writer.write(f'{{"n":{idx}}}\n')
                    writer.flush()
                    got = DesktopDriver._read_line_with_deadline(proc, 1.0)
                    self.assertEqual(got, f'{{"n":{idx}}}\n')
                self.assertEqual(len(created_threads), 1)

                # 2. Timeout raises TimeoutError without spawning another thread.
                t0 = time.monotonic()
                with self.assertRaises(TimeoutError):
                    DesktopDriver._read_line_with_deadline(proc, 0.1)
                self.assertLess(time.monotonic() - t0, 1.0)
                self.assertEqual(len(created_threads), 1)

                # Subsequent line still arrives cleanly through the same thread!
                writer.write('{"after_timeout":true}\n')
                writer.flush()
                self.assertEqual(DesktopDriver._read_line_with_deadline(proc, 1.0), '{"after_timeout":true}\n')
                self.assertEqual(len(created_threads), 1)

                # 3. Closing write end triggers EOF -> ConnectionResetError (and repeats immediately).
                writer.close()
                with self.assertRaises(ConnectionResetError):
                    DesktopDriver._read_line_with_deadline(proc, 1.0)
                t_eof = time.monotonic()
                with self.assertRaises(ConnectionResetError):
                    DesktopDriver._read_line_with_deadline(proc, 1.0)
                self.assertLess(time.monotonic() - t_eof, 0.2)
                self.assertEqual(len(created_threads), 1)
        finally:
            if not writer.closed:
                writer.close()
            DesktopDriver._reap_worker(proc)
            if created_threads:
                created_threads[0].join(timeout=1.0)
                self.assertFalse(created_threads[0].is_alive())

    def test_reap_worker_unblocks_and_joins_reader_thread_on_stalled_subprocess(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; sys.stdout.write('PARTIAL'); sys.stdout.flush(); time.sleep(5)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            with patch("desktop_driver.platform.system", return_value="Windows"):
                with self.assertRaises(TimeoutError):
                    DesktopDriver._read_line_with_deadline(proc, 0.12)
                reader = getattr(proc, "_uita_win_reader_thread", None)
                self.assertIsInstance(reader, threading.Thread)
                self.assertTrue(reader.is_alive())
        finally:
            DesktopDriver._reap_worker(proc)

        self.assertIsNotNone(proc.poll())
        reader = getattr(proc, "_uita_win_reader_thread", None)
        self.assertIsNotNone(reader)
        self.assertFalse(reader.is_alive(), "_reap_worker must terminate proc and let reader thread exit cleanly")

    def test_windows_reader_propagates_stream_exception(self):
        class _BrokenStdout:
            def readline(self):
                raise OSError("broken pipe")

            def close(self):
                pass

        proc = SimpleNamespace(stdin=None, stdout=_BrokenStdout(), poll=lambda: 0, wait=lambda timeout=1: 0)
        try:
            with patch("desktop_driver.platform.system", return_value="Windows"):
                with self.assertRaisesRegex(OSError, "broken pipe"):
                    DesktopDriver._read_line_with_deadline(proc, 0.5)
        finally:
            DesktopDriver._reap_worker(proc)


if __name__ == "__main__":
    unittest.main()
