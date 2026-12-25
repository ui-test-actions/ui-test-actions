"""Structural facade & backwards-compatibility regression tests for Issue #173."""

from __future__ import annotations

import importlib
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class Issue173ModuleDecompositionTests(unittest.TestCase):
    """Verify all 4 decomposed facades preserve re-exports, standalone imports, and monkeypatch forwarding."""

    def test_all_extracted_modules_import_cleanly_and_facades_reexport_symbols(self):
        extracted = (
            "android_tree",
            "android_daemon",
            "desktop_windows",
            "desktop_macos",
            "desktop_linux_atspi",
            "automation_targeting",
            "automation_scroll",
            "automation_alerts",
            "automation_visual",
            "session_desktop",
            "session_http",
        )
        for mod_name in extracted:
            with self.subTest(module=mod_name):
                mod = importlib.import_module(mod_name)
                self.assertIsNotNone(mod)

        import automation
        import desktop_driver
        import mobile_driver
        import session

        # Mobile facade re-exports (including ios_axe.py coupling symbols)
        for sym in (
            "MobileDriver",
            "AndroidAccessibilityDaemon",
            "AndroidTouch",
            "AndroidIme",
            "parse_android_windows",
            "parse_android_tree",
            "parse_daemon_tree",
            "_normalize_target_bounds",
            "_bounds_match_target",
            "_is_masked_text",
            "_android_sdk_tools",
            "_cached_debug_keystore",
            "_android_artifact_fingerprint",
            "_device_installed_apk_sha256",
            "_run",
            "_DEFAULT_RUN",
            "_simctl_argv",
            "_SIMCTL_CACHE",
            "IME_FOCUS_WAIT_S",
        ):
            self.assertTrue(hasattr(mobile_driver, sym), f"mobile_driver missing {sym}")

        # Desktop facade re-exports
        for sym in (
            "DesktopDriver",
            "WindowsDesktop",
            "MacAccessibility",
            "WINDOWS_TREE",
            "WINDOWS_TREE_SERVER",
            "MAC_CHECKABLE_ROLES",
            "_probe_macos_usernotificationcenter_pid",
            "dismiss_macos_host_network_prompt",
            "linux_tree",
            "linux_tree_serve",
            "os_command",
            "ctypes",
        ):
            self.assertTrue(hasattr(desktop_driver, sym), f"desktop_driver missing {sym}")

        # Automation facade inheritance & re-exports
        import automation_alerts
        import automation_scroll
        import automation_targeting
        import automation_visual

        for mixin in (
            automation_targeting.AutomationTargetingMixin,
            automation_scroll.AutomationScrollMixin,
            automation_alerts.AutomationAlertsMixin,
            automation_visual.AutomationVisualMixin,
        ):
            self.assertTrue(issubclass(automation.Automation, mixin))
        for sym in (
            "Automation",
            "REQUEST_ID_LIMIT",
            "_ACCEPT_LABELS",
            "_DENY_LABELS",
        ):
            self.assertTrue(hasattr(automation, sym), f"automation missing {sym}")
        self.assertTrue(hasattr(automation.Automation, "SELECTOR_MISS_RECHECK_S"))
        self.assertTrue(hasattr(automation.Automation, "ALERT_MESSAGE_LIMIT"))

        # Session facade re-exports
        for sym in (
            "Session",
            "Handler",
            "Desktop",
            "SimulatorDriver",
            "setup_desktop",
            "pip_install",
            "load_driver",
            "launch_app",
            "selected_x86sim",
            "BUSY_RETRY_AFTER_MS",
            "main",
        ):
            self.assertTrue(hasattr(session, sym), f"session missing {sym}")

    def test_monkeypatch_forwarding_through_facades(self):
        import desktop_driver
        import desktop_macos
        import desktop_windows
        import mobile_driver
        import android_daemon
        import automation
        import automation_visual
        import session
        import session_http

        # desktop_driver -> desktop_macos end-to-end via _find_macos_usernotificationcenter_pid
        with patch.object(desktop_driver, "_probe_macos_usernotificationcenter_pid", lambda ax=None: (4242, True)):
            self.assertEqual(desktop_driver._find_macos_usernotificationcenter_pid(), 4242)

        # desktop_driver.ctypes -> desktop_windows._resolve("ctypes", ...)
        fake_ctypes = object()
        with patch.object(desktop_driver, "ctypes", fake_ctypes):
            self.assertIs(desktop_windows._resolve("ctypes", desktop_windows.ctypes, desktop_windows._ORIG_CTYPES), fake_ctypes)

        # mobile_driver -> android_daemon
        sentinel_tools = {"javac": "/fake/javac"}
        with patch.object(mobile_driver, "_android_sdk_tools", lambda: sentinel_tools):
            self.assertIs(android_daemon._md()._android_sdk_tools(), sentinel_tools)

        # automation -> automation_visual
        with patch.object(automation.time, "monotonic", lambda: 12345.0):
            self.assertEqual(automation_visual._auto().time.monotonic(), 12345.0)

        # session -> session_http
        with patch.object(session, "BUSY_RETRY_AFTER_MS", 777):
            self.assertEqual(session_http._sess().BUSY_RETRY_AFTER_MS, 777)

    def test_cold_standalone_imports_have_no_circular_dependencies(self):
        modules = (
            "android_tree",
            "android_daemon",
            "desktop_windows",
            "desktop_macos",
            "desktop_linux_atspi",
            "automation_targeting",
            "automation_scroll",
            "automation_alerts",
            "automation_visual",
            "session_desktop",
            "session_http",
        )
        script = "; ".join(f"import {m}" for m in modules)
        res = subprocess.run(
            [sys.executable, "-B", "-W", "error", "-c", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(res.returncode, 0, f"Standalone import failed: {res.stderr}")

    def test_monolith_line_counts_stay_bounded_after_decomposition(self):
        limits = {
            "mobile_driver.py": 2100,
            "desktop_driver.py": 1300,
            "automation.py": 1650,
            "session.py": 700,
        }
        for filename, ceiling in limits.items():
            line_count = len((ROOT / filename).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, ceiling, f"{filename} grew to {line_count} lines (limit {ceiling})")


if __name__ == "__main__":
    unittest.main()
