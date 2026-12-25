"""Regression tests for issues #176, #177, #178, #179, and #180."""

from __future__ import annotations

import hashlib
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from android_daemon import AndroidAccessibilityDaemon  # noqa: E402
from automation import Automation  # noqa: E402
from contract import CommandError  # noqa: E402
from desktop_driver import DesktopDriver, MacAccessibility  # noqa: E402
from ios_x86sim import X86Sim, _classify_tap_error  # noqa: E402
import session as session_mod  # noqa: E402


def _make_x86sim_driver(*, direct_tap=False, viewport=(402, 874), capture_size=(1206, 2622)):
    drv = object.__new__(X86Sim)
    drv.command = ("/usr/bin/x86sim", "--phone", "ci-phone")
    drv.device = "ci-phone"
    drv.app_ids = frozenset({"com.passvault.ios"})
    drv.install_paths = {}
    drv.secure_field_ids = frozenset()
    drv.long_install = False
    drv.native_secure_focus = False
    drv.native_details = False
    drv.switch_drag = False
    drv.disable_ocr = True
    drv.direct_tap = direct_tap
    drv.target_text = True
    drv.text_command = "type"
    drv.viewport = viewport
    drv.capture_size = capture_size
    return drv


def _tiny_png_bytes():
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (64, 64), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue()


class Issue176X86SimTapRecoveryTests(unittest.TestCase):
    """#176: x86sim tap pre-delivery classification and bounded recovery."""

    def test_classify_tap_error_darwinkit_v121_pre_delivery_phrases(self):
        cases = (
            ("Error: no element @e14 on screen now", "tap_ref_missing", True),
            ("Error: @e14 is not on screen now", "tap_ref_missing", True),
            ("Error: @e14 scrolled into view, then not found", "tap_ref_missing", True),
            ('Error: @e14 "Done" is under the keyboard', "tap_covered_by_keyboard", True),
            ("Error: @e14 is under another app's window", "tap_covered", True),
            ("Error: @e14 is behind com.apple.SpringBoard's window: bring it to front", "tap_covered", True),
            ("Error: @e14 is out of view", "tap_out_of_view", True),
            ("Error: cannot scroll to @e14", "tap_out_of_view", True),
            ("Error: @e14 not found: the content stopped scrolling", "tap_out_of_view", True),
            ("Error: @e14 not found after 8 scrolls", "tap_out_of_view", True),
            ("Error: incomplete foreground tree", "tap_snapshot_unavailable", True),
            ("Error: foreground snapshot unavailable", "tap_snapshot_unavailable", True),
            ("Error: no snapshot available", "tap_snapshot_unavailable", True),
            ("Error: com.passvault.ios is gone", "tap_app_gone", True),
            ("Error: no element at 120 400", "tap_not_found", True),
            ('Error: "Save" not found', "tap_not_found", True),
            ("Error: element not found", "tap_not_found", True),
        )
        for stderr, expected_reason, expected_pre in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(_classify_tap_error(stderr), (expected_reason, expected_pre))

    def test_classify_tap_error_fail_closed_for_hid_post_delivery_and_spoofing(self):
        cases = (
            # HID transport failures are fail-closed (never retryable to prevent double-tap)
            ("Error: host/indigohid does not answer", "tap_hid_unavailable", False),
            ("Error: simhid transport disconnected", "tap_hid_unavailable", False),
            ("Error: touch delivery outcome unknown", "delivery_outcome_unknown", False),
            ("Error: touch delivery failed", "tap_delivery_failed", False),
            # Post-delivery overrides pre-delivery if both appear
            ("Error: no element @e14; simhid disconnected", "tap_hid_unavailable", False),
            # Quoted guest labels & broad strings must never match pre-delivery patterns
            ('Error: "no element @e14" unknown crash', None, False),
            ('Error: "is under the keyboard" unexpected failure', None, False),
            ("Error: element still on screen now", None, False),
            ("Error: target not found after tap", None, False),
            ('command "x86sim" not found', None, False),
            ("sh: 1: x86sim: command not found", None, False),
            ("no snapshot diff recorded", None, False),
            ("does not answer after touch", None, False),
            ("", None, False),
        )
        for stderr, expected_reason, expected_pre in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(_classify_tap_error(stderr), (expected_reason, expected_pre))

    def test_run_tap_requires_after_none_for_pre_delivery_and_redacts_stderr(self):
        drv = _make_x86sim_driver()
        secret_label = "TopSecret-MasterPassword-Label"
        for stderr_msg, expected_reason in (
            (f'Error: "{secret_label}" incomplete foreground tree', "tap_snapshot_unavailable"),
            (f'Error: "{secret_label}" com.passvault.ios is gone', "tap_app_gone"),
        ):
            err = subprocess.CalledProcessError(1, ["x86sim", "tap", "@e14"], output="", stderr=stderr_msg)
            with patch("ios_x86sim.subprocess.run", side_effect=err):
                # Without --after none: pre_delivery MUST be False and retryable MUST be False.
                with self.assertRaises(CommandError) as ctx_no_after:
                    drv._run("tap", "@e14")
                self.assertEqual(ctx_no_after.exception.status, 503)
                self.assertEqual(ctx_no_after.exception.details.get("backend_reason"), expected_reason)
                self.assertIs(ctx_no_after.exception.details.get("pre_delivery"), False)
                self.assertFalse(ctx_no_after.exception.retryable)
                self.assertNotIn(secret_label, str(ctx_no_after.exception))
                self.assertNotIn(secret_label, str(ctx_no_after.exception.details))

                # With --after none: pre_delivery=True and retryable=True.
                with self.assertRaises(CommandError) as ctx_after_none:
                    drv._run("tap", "@e14", "--after", "none")
                self.assertEqual(ctx_after_none.exception.status, 503)
                self.assertEqual(ctx_after_none.exception.details.get("backend_reason"), expected_reason)
                self.assertIs(ctx_after_none.exception.details.get("pre_delivery"), True)
                self.assertTrue(ctx_after_none.exception.retryable)
                self.assertNotIn(secret_label, str(ctx_after_none.exception))

    def test_try_semantic_click_recovers_ref_shift_after_text_replace(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e14",
            "owner_app": "com.passvault.ios",
            "accessibility_id": "nav.dismissKeyboard",
            "visible": True,
            "enabled": True,
            "bounds": {"x": 340, "y": 480, "width": 44, "height": 32},
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}

        tapped_refs = []

        def fake_run(*args, **kwargs):
            if args[0] == "tap":
                tapped_refs.append(args[1])
                if len(tapped_refs) == 1:
                    raise CommandError(
                        "backend_failed",
                        "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_ref_missing).",
                        503,
                        details={"operation": "tap", "returncode": 1, "backend_reason": "tap_ref_missing", "pre_delivery": True},
                        retryable=True,
                    )
                return ""
            raise AssertionError(f"Unexpected _run args: {args}")

        fresh_snap = {
            "schema": 1,
            "phone": "ci-phone",
            "locked": False,
            "front": ["com.passvault.ios"],
            "screen": [402, 874],
            "elements": [
                # OCR duplicate with same id must be ignored.
                {"ref": "e99", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "ocr": True, "enabled": True},
                {"ref": "e16", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "enabled": True, "covered": False, "offscreen": False},
            ],
        }
        with patch.object(drv, "_run", side_effect=fake_run), \
             patch.object(drv, "_snapshot", return_value=fresh_snap) as mock_snap, \
             patch("ios_x86sim.sleep"):
            res = drv.try_semantic_click(node, snapshot)

        self.assertEqual(res["ok"], True)
        self.assertEqual(res["source"], "x86sim-native-element")
        self.assertEqual(tapped_refs, ["@e14", "@e16"])
        mock_snap.assert_called_once_with(timeout=15, retry=False)

    def test_try_semantic_click_never_retries_stale_ref_when_snapshot_fails_or_is_empty(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e14",
            "owner_app": "com.passvault.ios",
            "accessibility_id": "nav.dismissKeyboard",
            "visible": True,
            "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}

        # Case A: transient snapshot 503 during recovery -> retries _snapshot(), NEVER taps stale @e14 again.
        tap_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_ref_missing).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_ref_missing", "pre_delivery": True},
            retryable=True,
        )
        snap_503 = CommandError("backend_failed", "snapshot failed", 503, retryable=True)
        with patch.object(drv, "_run", side_effect=tap_err) as mock_run, \
             patch.object(drv, "_snapshot", side_effect=[snap_503, snap_503]) as mock_snap, \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertIs(ctx.exception, tap_err)
        self.assertEqual(mock_run.call_count, 1, "Must NEVER tap stale ref when snapshot recovery failed")
        self.assertEqual(mock_snap.call_count, 2)

        # Case B: tap_snapshot_unavailable followed by valid snapshots missing the element ->
        # re-snapshots (never taps stale @e14) and raises 409 stale_snapshot.
        snap_unavail_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_snapshot_unavailable).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        empty_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"],
            "screen": [402, 874], "elements": [{"ref": "e14", "app": "com.passvault.ios", "id": "other.button", "enabled": True}],
        }
        with patch.object(drv, "_run", side_effect=snap_unavail_err) as mock_run, \
             patch.object(drv, "_snapshot", return_value=empty_snap) as mock_snap, \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "stale_snapshot")
        self.assertEqual(mock_run.call_count, 1, "Must NEVER tap stale @e14 when another element occupies it")
        self.assertEqual(mock_snap.call_count, 2)

    def test_try_semantic_click_translates_vanished_ambiguous_locked_and_exhausted_errors(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e14",
            "owner_app": "com.passvault.ios",
            "accessibility_id": "nav.dismissKeyboard",
            "visible": True,
            "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}
        pre_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_ref_missing).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_ref_missing", "pre_delivery": True},
            retryable=True,
        )

        # Vanished -> 409 stale_snapshot
        empty_snap = {"schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"], "screen": [402, 874], "elements": []}
        with patch.object(drv, "_run", side_effect=pre_err), \
             patch.object(drv, "_snapshot", return_value=empty_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.retryable), (409, "stale_snapshot", True))

        # Ambiguous (>1 actionable match) -> 409 stale_snapshot
        dup_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"], "screen": [402, 874],
            "elements": [
                {"ref": "e16", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "enabled": True},
                {"ref": "e17", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "enabled": True},
            ],
        }
        with patch.object(drv, "_run", side_effect=pre_err), \
             patch.object(drv, "_snapshot", return_value=dup_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "stale_snapshot"))

        # Locked simulator -> 422 element_not_actionable
        locked_snap = {"schema": 1, "phone": "ci-phone", "locked": True, "front": ["com.passvault.ios"], "screen": [402, 874], "elements": []}
        with patch.object(drv, "_run", side_effect=pre_err), \
             patch.object(drv, "_snapshot", return_value=locked_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual((ctx.exception.status, ctx.exception.code, ctx.exception.retryable), (422, "element_not_actionable", False))

        # Retry exhaustion -> 409 stale_snapshot after TAP_PRE_DELIVERY_RETRIES recoveries
        valid_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"], "screen": [402, 874],
            "elements": [{"ref": "e16", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "enabled": True}],
        }
        with patch.object(drv, "_run", side_effect=pre_err) as mock_run, \
             patch.object(drv, "_snapshot", return_value=valid_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual((ctx.exception.status, ctx.exception.code), (409, "stale_snapshot"))
        self.assertEqual(mock_run.call_count, 3)

    def test_try_semantic_click_translates_covered_element_to_422_not_actionable(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e14",
            "owner_app": "com.passvault.ios",
            "accessibility_id": "nav.dismissKeyboard",
            "visible": True,
            "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}

        pre_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_covered_by_keyboard).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_covered_by_keyboard", "pre_delivery": True},
            retryable=True,
        )
        fresh_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.passvault.ios"],
            "screen": [402, 874],
            "elements": [
                {"ref": "e14", "app": "com.passvault.ios", "id": "nav.dismissKeyboard", "enabled": True, "covered": True},
            ],
        }
        with patch.object(drv, "_run", side_effect=pre_err), \
             patch.object(drv, "_snapshot", return_value=fresh_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        self.assertFalse(ctx.exception.retryable)

    def test_try_semantic_click_never_retries_non_pre_delivery_tap_error(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e14",
            "owner_app": "com.passvault.ios",
            "accessibility_id": "nav.dismissKeyboard",
            "visible": True,
            "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}

        hid_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_hid_unavailable).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_hid_unavailable", "pre_delivery": False},
            retryable=False,
        )
        with patch.object(drv, "_run", side_effect=hid_err) as mock_run, \
             patch.object(drv, "_snapshot") as mock_snap:
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertIs(ctx.exception, hid_err)
        self.assertEqual(mock_run.call_count, 1)
        mock_snap.assert_not_called()

    def test_remote_picker_recovery_checks_foreground_and_element_identity(self):
        drv = _make_x86sim_driver()
        node = {
            "id": "e20",
            "owner_app": "com.apple.DocumentsApp",
            "accessibility_id": "",
            "remote": True,
            "picker_kind": "files",
            "visible": True,
            "enabled": True,
        }
        snapshot = {"truncated": False, "foreground_app": "com.passvault.ios", "nodes": [node]}
        snap_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_snapshot_unavailable).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        bad_fg_snap = {
            "schema": 1, "phone": "ci-phone", "locked": False, "front": ["com.evil.other"],
            "screen": [402, 874],
            "elements": [{"ref": "e20", "app": "com.apple.DocumentsApp", "enabled": True}],
        }
        with patch.object(drv, "_run", side_effect=snap_err) as mock_run, \
             patch.object(drv, "_snapshot", return_value=bad_fg_snap), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.try_semantic_click(node, snapshot)
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        self.assertEqual(mock_run.call_count, 1)

    def test_double_tap_second_tap_failure_is_never_retryable(self):
        drv = _make_x86sim_driver(direct_tap=False)
        retryable_err = CommandError(
            "backend_failed",
            "x86Sim tap failed (CalledProcessError, rc=1, reason=tap_snapshot_unavailable).",
            503,
            details={"operation": "tap", "returncode": 1, "backend_reason": "tap_snapshot_unavailable", "pre_delivery": True},
            retryable=True,
        )
        with patch.object(drv, "_run", side_effect=["", retryable_err]), \
             patch("ios_x86sim.sleep"):
            with self.assertRaises(CommandError) as ctx:
                drv.execute("pointer.double_tap", {"x": 100, "y": 200})
        self.assertEqual(ctx.exception.status, 503)
        self.assertFalse(ctx.exception.retryable)


class Issue177AndroidDaemonRestartCleanupTests(unittest.TestCase):
    """#177: _restart_dead_daemon_locked cleanup & _connect port guard."""

    def test_failed_restart_timeout_reaps_proc_and_removes_forward(self):
        driver = Mock()
        driver.legacy = Mock(adb=["adb", "-s", "emu-5554"])
        driver.adb = Mock(return_value="43210")

        daemon = AndroidAccessibilityDaemon(driver)
        daemon.enabled = True
        daemon.token = "tok"
        daemon.local_port = None
        daemon.proc = None

        fake_proc = Mock()
        fake_proc.poll.return_value = None
        fake_proc.wait.side_effect = [subprocess.TimeoutExpired("adb", 2.0), 0]

        clock = [0.0]

        def fake_monotonic():
            clock[0] += 3.5
            return clock[0]

        with patch.object(daemon, "_allocate_port", return_value=43210), \
             patch("mobile_driver.subprocess.Popen", return_value=fake_proc), \
             patch("mobile_driver.time.monotonic", side_effect=fake_monotonic), \
             patch("mobile_driver.time.sleep"), \
             patch.object(daemon, "_connect", side_effect=OSError("refused")):
            ok = daemon._restart_dead_daemon_locked()

        self.assertFalse(ok)
        self.assertIsNone(daemon.proc)
        self.assertIsNone(daemon.local_port)
        self.assertFalse(daemon._restarting)
        fake_proc.terminate.assert_called_once()
        fake_proc.kill.assert_called_once()
        driver.adb.assert_any_call("forward", "--remove", "tcp:43210", timeout=5)

    def test_failed_restart_premature_exit_reaps_proc_and_removes_forward(self):
        driver = Mock()
        driver.legacy = Mock(adb=["adb", "-s", "emu-5554"])
        driver.adb = Mock(return_value="43211")

        daemon = AndroidAccessibilityDaemon(driver)
        daemon.enabled = True
        daemon.token = "tok"

        fake_proc = Mock()
        fake_proc.poll.return_value = 1
        fake_proc.wait.return_value = 1

        with patch.object(daemon, "_allocate_port", return_value=43211), \
             patch("mobile_driver.subprocess.Popen", return_value=fake_proc), \
             patch("mobile_driver.time.sleep"):
            ok = daemon._restart_dead_daemon_locked()

        self.assertFalse(ok)
        self.assertIsNone(daemon.proc)
        self.assertIsNone(daemon.local_port)
        fake_proc.terminate.assert_not_called()
        fake_proc.wait.assert_called_once_with(timeout=0.5)
        driver.adb.assert_any_call("forward", "--remove", "tcp:43211", timeout=5)

    def test_pre_popen_exception_does_not_touch_stale_proc_and_connect_guards_none_port(self):
        driver = Mock()
        driver.legacy = Mock(adb=["adb", "-s", "emu-5554"])
        driver.adb = Mock(side_effect=[OSError("adb forward failed"), ""])

        daemon = AndroidAccessibilityDaemon(driver)
        daemon.enabled = True
        daemon.token = "tok"
        stale_proc = Mock()
        daemon.proc = stale_proc
        daemon.local_port = None

        with patch.object(daemon, "_allocate_port", return_value=43212):
            ok = daemon._restart_dead_daemon_locked()

        self.assertFalse(ok)
        self.assertIsNone(daemon.proc)
        self.assertIsNone(daemon.local_port)
        stale_proc.poll.assert_not_called()
        stale_proc.terminate.assert_not_called()
        # Subsequent _connect() must fail fast instead of dialing 127.0.0.1:0.
        with self.assertRaises(RuntimeError):
            daemon._connect(timeout=1.0)


class Issue178AutomationAlertsAndToggleTests(unittest.TestCase):
    """#178: handle_alert timeout_ms + disabled explicit label + toggle_element safe node.get."""

    def _make_automation(self):
        auto = object.__new__(Automation)
        auto.driver = Mock()
        auto.session = Mock()
        auto.session.size = (400, 800)
        auto.snapshot = None
        auto.history = Mock()
        auto.trace = Mock()
        auto.check_live = Mock()
        auto._mark_ui_transition = Mock()
        auto._last_verified_desktop_tree = None
        return auto

    def test_handle_alert_polls_until_timeout_ms_and_accepts(self):
        auto = self._make_automation()
        auto.driver.supports_semantic_click_target = False
        absent = {"present": False, "snapshot_id": "s1", "buttons": [], "has_cancel": False}
        present = {
            "present": True,
            "snapshot_id": "s2",
            "has_cancel": False,
            "buttons": [{"label": "Allow", "enabled": True, "id": "b1", "bounds": {"x": 10, "y": 10, "width": 50, "height": 30}}],
        }
        dismissed = {"present": False, "snapshot_id": "s3", "buttons": [], "has_cancel": False}
        auto._inspect_alert = Mock(side_effect=[absent, absent, present, dismissed])
        auto.dispatch = Mock(return_value={"ok": True})

        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt

        with patch("automation.time.monotonic", side_effect=lambda: now[0]), \
             patch("automation.time.sleep", side_effect=fake_sleep):
            res = auto.handle_alert("alert.accept", {"timeout_ms": 500})

        self.assertTrue(res["handled"])
        self.assertTrue(res["dismissed"])
        self.assertEqual(res["button"], "Allow")
        self.assertEqual(auto._inspect_alert.call_count, 4)
        auto.dispatch.assert_called_once_with("pointer.click", {"x": 35, "y": 25})

    def test_handle_alert_timeout_ms_expires_with_404(self):
        auto = self._make_automation()
        absent = {"present": False, "snapshot_id": "s1", "buttons": [], "has_cancel": False}
        auto._inspect_alert = Mock(return_value=absent)
        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt

        with patch("automation.time.monotonic", side_effect=lambda: now[0]), \
             patch("automation.time.sleep", side_effect=fake_sleep):
            with self.assertRaises(CommandError) as ctx:
                auto.handle_alert("alert.accept", {"timeout_ms": 300})
        self.assertEqual(ctx.exception.status, 404)
        self.assertGreaterEqual(auto._inspect_alert.call_count, 3)

    def test_handle_alert_explicit_label_rejects_disabled_button_with_422(self):
        auto = self._make_automation()
        auto._inspect_alert = Mock(return_value={
            "present": True,
            "snapshot_id": "s1",
            "has_cancel": False,
            "buttons": [{"label": "Delete", "enabled": False, "id": "b1", "bounds": {"x": 10, "y": 10, "width": 50, "height": 30}}],
        })
        auto.dispatch = Mock()

        with self.assertRaises(CommandError) as ctx:
            auto.handle_alert("alert.accept", {"label": "Delete"})
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        self.assertEqual(ctx.exception.details.get("reason"), "disabled")
        auto.dispatch.assert_not_called()

    def test_handle_alert_explicit_label_prefers_exact_and_enabled_match(self):
        auto = self._make_automation()
        auto.driver.supports_semantic_click_target = False
        auto._inspect_alert = Mock(side_effect=[
            {
                "present": True,
                "snapshot_id": "s1",
                "has_cancel": False,
                "buttons": [
                    {"label": "Don't Allow", "enabled": True, "id": "b0", "bounds": {"x": 0, "y": 0, "width": 20, "height": 20}},
                    {"label": "Allow", "enabled": False, "id": "b1", "bounds": {"x": 50, "y": 0, "width": 20, "height": 20}},
                    {"label": "Allow", "enabled": True, "id": "b2", "bounds": {"x": 100, "y": 200, "width": 40, "height": 20}},
                ],
            },
            {"present": False, "snapshot_id": "s2", "has_cancel": False, "buttons": []},
        ])
        auto.dispatch = Mock(return_value={"ok": True})

        with patch("automation.time.sleep"):
            res = auto.handle_alert("alert.accept", {"label": "Allow"})
        self.assertTrue(res["handled"])
        self.assertEqual(res["button"], "Allow")
        auto.dispatch.assert_called_once_with("pointer.click", {"x": 120, "y": 210})

    def test_toggle_element_native_source_with_missing_keys_and_sibling_switches(self):
        auto = self._make_automation()
        auto.driver.try_semantic_toggle = Mock(return_value={"ok": True, "source": "native-toggle"})
        auto.driver.try_semantic_click = None

        # Node omits accessibility_id & owner_app; real after_tree has foreground_app AND a sibling switch!
        node_before = {
            "id": "sw1",
            "role": "switch",
            "label": "Wi-Fi",
            "visible": True,
            "enabled": True,
            "bounds": {"x": 10, "y": 20, "width": 50, "height": 30},
            "properties": {"checked": False},
        }
        sibling_switch = {
            "id": "sw2",
            "role": "switch",
            "label": "Bluetooth",
            "visible": True,
            "enabled": True,
            "bounds": {"x": 10, "y": 70, "width": 50, "height": 30},
            "properties": {"checked": False},
        }
        node_after = {
            "id": "sw1",
            "role": "switch",
            "label": "Wi-Fi",
            "visible": True,
            "enabled": True,
            "bounds": {"x": 10, "y": 20, "width": 50, "height": 30},
            "properties": {"checked": True},
        }
        snap_before = {"snapshot_id": "s1", "foreground_app": "com.example.app", "nodes": [node_before, sibling_switch], "truncated": False}
        snap_after = {"snapshot_id": "s2", "foreground_app": "com.example.app", "nodes": [node_after, sibling_switch], "truncated": False}
        auto._resolve_target_node = Mock(return_value=(node_before, snap_before))
        auto._clipped_center = Mock(return_value=(35, 35, (10, 20, 60, 50)))
        auto.observe_live_tree = Mock(return_value=snap_after)

        with patch("automation.time.sleep"):
            res = auto.toggle_element({"selector": {"label": "Wi-Fi"}})

        self.assertTrue(res["toggled"])
        self.assertIs(res["before"], False)
        self.assertIs(res["after"], True)
        self.assertEqual(auto.observe_live_tree.call_count, 1)


class Issue179SessionHttpHardeningTests(unittest.TestCase):
    """#179: Keep-alive close on undrained POST bodies + auth-before-query on /v2/live/ws."""

    def setUp(self):
        self.token = "b" * 64
        self.digest = hashlib.sha256(self.token.encode()).hexdigest()
        png = _tiny_png_bytes()

        class _DummyDrv:
            def capabilities(self):
                return {"tree.snapshot"}

            def capture(self):
                return png

            def execute(self, cmd, params):
                return {"nodes": []}

        self.srv = session_mod.Session(self.digest, _DummyDrv(), "linux", _DummyDrv())
        self.srv.size = (64, 64)
        self.srv.deadline = time.monotonic() + 60.0
        self.worker = threading.Thread(
            target=self.srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.worker.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.worker.join(timeout=2.0)

    def test_live_ws_returns_401_before_400_and_preserves_valid_ticket_on_400(self):
        # 1. Unauthenticated with malformed query -> 401 (not 400)
        conn = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            conn.request(
                "GET",
                "/v2/live/ws?fps=not-an-int&bad_param=1",
                headers={"Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
            self.assertEqual(resp.getheader("Connection"), "close")
        finally:
            conn.close()

        # 2. Duplicate ticket params -> 401
        minted = self.srv.live.issue_ws_ticket()["ticket"]
        conn_dup = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            conn_dup.request(
                "GET",
                f"/v2/live/ws?ticket={minted}&ticket={minted}",
                headers={"Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
            )
            resp = conn_dup.getresponse()
            resp.read()
            self.assertEqual(resp.status, 401)
        finally:
            conn_dup.close()
        self.assertTrue(self.srv.live.has_ws_ticket(minted))

        # 3. Valid single ticket with malformed query -> 400 without consuming ticket
        conn_badq = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            conn_badq.request(
                "GET",
                f"/v2/live/ws?ticket={minted}&fps=not-an-int",
                headers={"Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
            )
            resp = conn_badq.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
        finally:
            conn_badq.close()
        self.assertTrue(self.srv.live.has_ws_ticket(minted))

    def test_v1_input_unread_body_errors_close_connection(self):
        # Oversized Content-Length
        conn = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            payload = b"{" + b" " * 5000 + b"}"
            conn.request(
                "POST",
                "/v1/input",
                body=payload,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
            self.assertEqual(resp.getheader("Connection"), "close")
        finally:
            conn.close()

        # Invalid Content-Length header
        with socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=5) as sock:
            raw_req = (
                f"POST /v1/input HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Content-Length: not-a-number\r\n\r\n"
            ).encode()
            sock.sendall(raw_req)
            resp_bytes = sock.recv(4096)
        self.assertIn(b"400 ", resp_bytes)
        self.assertIn(b"Connection: close", resp_bytes)

    def test_v2_live_ws_ticket_oversized_and_chunked_bodies_close_connection(self):
        # Oversized Content-Length
        conn = HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            conn.request(
                "POST",
                "/v2/live/ws-ticket",
                body=b"x" * 8192,
                headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/octet-stream"},
            )
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Connection"), "close")
        finally:
            conn.close()

        # Chunked Transfer-Encoding without Content-Length MUST also close connection (#179)
        with socket.create_connection(("127.0.0.1", self.srv.server_port), timeout=5) as sock:
            raw_req = (
                f"POST /v2/live/ws-ticket HTTP/1.1\r\n"
                f"Host: 127.0.0.1\r\n"
                f"Authorization: Bearer {self.token}\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n"
                f"4\r\ntest\r\n0\r\n\r\n"
            ).encode()
            sock.sendall(raw_req)
            resp_bytes = sock.recv(4096)
        self.assertIn(b"200 ", resp_bytes)
        self.assertIn(b"Connection: close", resp_bytes)


class Issue180DesktopCleanupAndMacHashTests(unittest.TestCase):
    """#180: DesktopDriver.close ValueError/poll error, X11 paste stdin close, MacAccessibility CFHash==0 bucket."""

    def test_desktop_driver_close_reaps_worker_on_stdin_value_error_and_poll_oserror(self):
        drv = object.__new__(DesktopDriver)
        win_proc = Mock()
        win_proc.poll.side_effect = OSError("poll failed")
        win_proc.stdin = Mock()
        win_proc.stdout = Mock()
        win_proc.wait.return_value = 0

        linux_proc = Mock()
        linux_proc.poll.return_value = None
        linux_proc.stdin = Mock()
        linux_proc.stdin.write.side_effect = ValueError("I/O operation on closed file")
        linux_proc.stdout = Mock()
        linux_proc.wait.return_value = 0

        drv._win_worker = win_proc
        drv._linux_worker = linux_proc
        drv._win_script_path = None
        drv.jab = None
        drv.x11 = None

        drv.close()

        self.assertIsNone(drv._win_worker)
        self.assertIsNone(drv._linux_worker)
        win_proc.terminate.assert_called_once()
        win_proc.stdout.close.assert_called_once()
        linux_proc.terminate.assert_called_once()
        linux_proc.stdin.close.assert_called_once()
        linux_proc.stdout.close.assert_called_once()

    def test_linux_x11_paste_once_closes_stdin_on_broken_pipe(self):
        drv = object.__new__(DesktopDriver)
        drv.x11 = None
        drv.display = ":99"

        fake_stdin = MagicMock()
        fake_stdin.write.side_effect = BrokenPipeError("broken pipe")
        fake_proc = Mock()
        fake_proc.stdin = fake_stdin
        fake_proc.poll.return_value = None
        fake_proc.wait.return_value = 0

        with patch("desktop_driver.subprocess.Popen", return_value=fake_proc):
            with self.assertRaises(BrokenPipeError):
                drv._linux_x11_paste_once("hello")

        fake_stdin.close.assert_called_once()
        fake_proc.terminate.assert_called_once()

    def test_mac_accessibility_element_seen_separates_cfhash_zero_from_id_fallback(self):
        ax = MacAccessibility.__new__(MacAccessibility)
        seen_buckets = {}

        obj_hash_zero_a = object()
        obj_hash_zero_b = object()
        obj_no_cfhash_a = object()
        obj_no_cfhash_b = object()

        ptr_map = {
            id(obj_hash_zero_a): 1001,
            id(obj_hash_zero_b): 1002,
            id(obj_no_cfhash_a): 2001,
            id(obj_no_cfhash_b): 2002,
        }

        def fake_cfhash(ptr):
            if ptr in (1001, 1002):
                return 0
            raise RuntimeError("no CFHash")

        ax.objc = Mock()
        ax.objc.pyobjc_id.side_effect = lambda obj: ptr_map[id(obj)]
        ax.cf = Mock()
        ax.cf.CFHash.side_effect = fake_cfhash
        ax.cf.CFEqual.side_effect = lambda a, b: a == b

        # First insert CFHash==0 objects -> stored in integer bucket 0 (a list).
        self.assertFalse(ax._element_seen(obj_hash_zero_a, seen_buckets))
        self.assertTrue(ax._element_seen(obj_hash_zero_a, seen_buckets))
        self.assertFalse(ax._element_seen(obj_hash_zero_b, seen_buckets))
        self.assertIsInstance(seen_buckets[0], list)

        # Now insert fallback objects whose CFHash raises -> stored in sentinel None bucket (dict),
        # leaving integer bucket 0 completely intact!
        self.assertFalse(ax._element_seen(obj_no_cfhash_a, seen_buckets))
        self.assertTrue(ax._element_seen(obj_no_cfhash_a, seen_buckets))
        self.assertFalse(ax._element_seen(obj_no_cfhash_b, seen_buckets))
        self.assertIsInstance(seen_buckets[None], dict)
        self.assertIsInstance(seen_buckets[0], list)

        # CFHash==0 deduplication still works cleanly after fallback inserts.
        self.assertTrue(ax._element_seen(obj_hash_zero_a, seen_buckets))
        self.assertTrue(ax._element_seen(obj_hash_zero_b, seen_buckets))


if __name__ == "__main__":
    unittest.main()
