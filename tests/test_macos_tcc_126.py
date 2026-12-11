"""Regression tests for #126: the runner agent's Accessibility Access alert over the app under test on macos-26.

Live runs 48810455356 and 48812390851 showed:
- every TCC check in a job is attributed to /opt/hca/hosted-compute-agent, and the image grants it
  Accessibility;
- when tccd fails to match that grant, a request raises "“hosted-compute-agent” would like to control this
  computer using accessibility features" from universalAccessAuthWarn;
- ending that process closes the alert, leaves the stored decision unchanged, and a later request is
  trusted silently.
"""

import ctypes
import os
import re
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import macos_tcc

ROOT = Path(__file__).resolve().parents[1]
ALERT_PATH = "/System/Library/CoreServices/UniversalAccessAuthWarn.app/Contents/MacOS/universalAccessAuthWarn"


def window(owner="universalAccessAuthWarn", pid=1437, width=461, height=181):
    return {"kCGWindowOwnerName": owner, "kCGWindowOwnerPID": pid, "kCGWindowLayer": 0,
            "kCGWindowBounds": {"X": 281, "Y": 155, "Width": width, "Height": height}}


class NeverPromptsTest(unittest.TestCase):
    PROMPTING = re.compile(r"\b(AXIsProcessTrustedWithOptions|CGRequestPostEventAccess|CGRequestScreenCaptureAccess|"
                           r"CGRequestListenEventAccess)\s*\(|kAXTrustedCheckOptionPrompt")

    def test_no_shipped_module_calls_a_prompting_tcc_request(self):
        offenders = []
        for path in ROOT.rglob("*.py"):
            relative = path.relative_to(ROOT)
            if relative.parts[0] in ("tests", "verification", ".git", ".github") or "site-packages" in relative.parts:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if self.PROMPTING.search(line):
                    offenders.append(f"{relative}:{number}: {line.strip()}")
        self.assertEqual(offenders, [], "a TCC request can raise the Accessibility Access alert mid-session")


class EnablementTest(unittest.TestCase):
    def test_auto_closes_the_alert_only_in_github_actions(self):
        self.assertTrue(macos_tcc.dismissal_enabled({"GITHUB_ACTIONS": "true"}))
        self.assertFalse(macos_tcc.dismissal_enabled({}))
        self.assertFalse(macos_tcc.dismissal_enabled({macos_tcc.ENV: "auto"}))

    def test_explicit_values_win(self):
        self.assertTrue(macos_tcc.dismissal_enabled({macos_tcc.ENV: "1"}))
        self.assertFalse(macos_tcc.dismissal_enabled({macos_tcc.ENV: "0", "GITHUB_ACTIONS": "true"}))


class FindAlertsTest(unittest.TestCase):
    def test_only_a_real_size_alert_window_of_universal_access_auth_warn(self):
        found = macos_tcc.find_alerts([
            window(), window(owner="Calculator", pid=9), window(pid=12, width=40, height=20), window(pid=0),
        ])
        self.assertEqual(found, [{"pid": 1437, "bounds": {"x": 281.0, "y": 155.0, "width": 461.0, "height": 181.0}}])

    def test_no_windows_no_alerts(self):
        self.assertEqual(macos_tcc.find_alerts([]), [])


class DismissTest(unittest.TestCase):
    def run_dismiss(self, *, path=ALERT_PATH, visible_after=0, kill_error=None):
        calls = {"find": 0, "kill": []}
        alert = {"pid": 1437, "bounds": {"x": 281.0, "y": 155.0, "width": 461.0, "height": 181.0}}

        def find():
            calls["find"] += 1
            return [alert] if calls["find"] == 1 or calls["find"] <= 1 + visible_after else []

        def kill(pid, sig):
            calls["kill"].append((pid, sig))
            if kill_error:
                raise kill_error

        event = macos_tcc.dismiss_alerts(find=find, kill=kill, sleep=lambda _s: None,
                                         process_path=lambda _pid: path,
                                         requester=lambda _pid: "hosted-compute-agent")
        return event, calls

    def test_ends_the_alert_process_without_answering_it(self):
        event, calls = self.run_dismiss()
        self.assertEqual(calls["kill"], [(1437, signal.SIGTERM)])
        self.assertTrue(event["closed"])
        self.assertEqual(event["requester"], "hosted-compute-agent")
        self.assertEqual(event["kind"], "accessibility_access_alert")
        self.assertIn("without answering it", macos_tcc.log_line(event))

    def test_never_ends_a_process_that_is_not_apples_alert(self):
        for path in (None, "/Applications/universalAccessAuthWarn", "/System/Applications/Calculator.app/x/Calculator"):
            with self.subTest(path=path):
                event, calls = self.run_dismiss(path=path)
                self.assertEqual(calls["kill"], [])
                self.assertFalse(event["closed"])
                self.assertIn("not Apple's", event["error"])

    def test_an_alert_that_stays_is_reported(self):
        event, _ = self.run_dismiss(visible_after=100)
        self.assertFalse(event["closed"])
        self.assertIn("could not be closed", macos_tcc.log_line(event))

    def test_permission_error_is_reported(self):
        event, _ = self.run_dismiss(kill_error=PermissionError(1, "Operation not permitted"), visible_after=100)
        self.assertFalse(event["closed"])
        self.assertIn("could not end pid 1437", event["error"])

    def test_nothing_on_screen_does_nothing(self):
        kill = MagicMock()
        self.assertIsNone(macos_tcc.dismiss_alerts(find=lambda: [], kill=kill))
        kill.assert_not_called()

    def test_alert_executable_check(self):
        self.assertTrue(macos_tcc.is_alert_executable(ALERT_PATH))
        self.assertFalse(macos_tcc.is_alert_executable("/tmp/universalAccessAuthWarn"))


class RequesterTest(unittest.TestCase):
    TEXT = "“hosted-compute-agent” would like to control this computer using accessibility features."

    @staticmethod
    def fake_ax(tree, texts):
        """tree: element -> {AXWindows/AXChildren: [...]}; texts: element -> {attribute: text}."""
        ax = MagicMock()
        ax.AXUIElementCreateApplication.return_value = "app"

        def copy(element, attribute, _none):
            if attribute in tree.get(element, {}):
                return 0, tree[element][attribute]
            if attribute in texts.get(element, {}):
                return 0, texts[element][attribute]
            return -25212, None

        ax.AXUIElementCopyAttributeValue.side_effect = copy
        return ax

    def test_reads_the_quoted_name_from_the_alert_text(self):
        ax = self.fake_ax({"app": {"AXWindows": ["window"]}, "window": {"AXChildren": ["image", "text", "deny"]}},
                          {"text": {"AXValue": self.TEXT}, "deny": {"AXTitle": "Deny"}})
        self.assertEqual(macos_tcc.alert_requester(1437, ax_module=ax), "hosted-compute-agent")

    def test_menu_bar_does_not_exhaust_the_walk(self):
        # macos-26: the alert process's menu bar holds dozens of items ahead of the window.
        menus = [f"menu-{i}" for i in range(200)]
        tree = {"app": {"AXChildren": ["menubar", "window"], "AXWindows": ["window"]},
                "menubar": {"AXChildren": menus}, "window": {"AXChildren": ["text"]}}
        texts = {name: {"AXTitle": name} for name in menus}
        texts["text"] = {"AXValue": self.TEXT}
        ax = self.fake_ax(tree, texts)
        self.assertEqual(macos_tcc.alert_requester(1437, ax_module=ax), "hosted-compute-agent")
        self.assertFalse(any(text.startswith("menu-") for text in macos_tcc.alert_texts(1437, ax_module=ax)))

    def test_reads_a_description_reached_through_ax_windows(self):
        ax = self.fake_ax({"app": {"AXWindows": ["window"]}, "window": {"AXChildren": ["text"]}},
                          {"window": {"AXTitle": "Accessibility Access"}, "text": {"AXDescription": self.TEXT}})
        self.assertEqual(macos_tcc.alert_requester(1437, ax_module=ax), "hosted-compute-agent")
        self.assertIn("Accessibility Access", macos_tcc.alert_texts(1437, ax_module=ax))

    def test_unreadable_alert_has_no_requester(self):
        ax = MagicMock()
        ax.AXUIElementCreateApplication.side_effect = RuntimeError("not trusted")
        self.assertIsNone(macos_tcc.alert_requester(1437, ax_module=ax))


class PreflightTest(unittest.TestCase):
    def test_reports_silent_checks_and_the_responsible_process(self):
        quartz = MagicMock()
        quartz.CGPreflightPostEventAccess.return_value = True
        quartz.CGPreflightScreenCaptureAccess.return_value = False
        with patch("macos_tcc.responsible_process", return_value={"pid": 1002, "path": "/opt/hca/hosted-compute-agent"}):
            report = macos_tcc.preflight(ax=lambda: True, quartz=quartz)
        self.assertEqual(report, {"accessibility": True, "post_event": True, "screen_capture": False,
                                  "responsible_process": {"pid": 1002, "path": "/opt/hca/hosted-compute-agent"}})
        line = macos_tcc.describe(report)
        self.assertIn("screen capture NOT granted", line)
        self.assertIn("/opt/hca/hosted-compute-agent", line)
        self.assertFalse([name for name, *_ in quartz.method_calls if "Request" in name])

    def test_missing_frameworks_are_unknown_not_errors(self):
        def untrusted():
            raise OSError("no ApplicationServices")

        with patch("macos_tcc.responsible_process", return_value=None):
            report = macos_tcc.preflight(ax=untrusted, quartz=object())
        self.assertEqual(report, {"accessibility": None, "post_event": None, "screen_capture": None,
                                  "responsible_process": None})
        self.assertIn("accessibility unknown", macos_tcc.describe(report))

    def test_responsible_process_without_the_symbol(self):
        self.assertIsNone(macos_tcc.responsible_process(libc=object()))

    @unittest.skipUnless(sys.platform == "darwin", "macOS responsibility API")
    def test_real_responsible_process_on_macos(self):
        owner = macos_tcc.responsible_process()
        self.assertIsNotNone(owner)
        self.assertGreater(owner["pid"], 0)
        self.assertTrue(owner["path"])
        self.assertIsInstance(macos_tcc.find_alerts(), list)


class SessionGuardTest(unittest.TestCase):
    def make_session(self, enabled):
        from session import Session
        session = object.__new__(Session)
        session.accessibility_alert_guard = enabled
        session.system_alerts = []
        return session

    def test_closed_alerts_are_recorded_with_their_phase(self):
        session = self.make_session(True)
        event = {"kind": "accessibility_access_alert", "requester": "hosted-compute-agent", "closed": True,
                 "pids": [1437], "bounds": {}}
        with patch("macos_tcc.dismiss_alerts", return_value=dict(event)):
            recorded = session.guard_accessibility_alert("command")
        self.assertEqual(recorded["phase"], "command")
        self.assertEqual(session.system_alerts[0]["requester"], "hosted-compute-agent")

    def test_disabled_guard_never_looks(self):
        session = self.make_session(False)
        with patch("macos_tcc.dismiss_alerts") as dismiss:
            self.assertIsNone(session.guard_accessibility_alert("command"))
        dismiss.assert_not_called()

    def test_every_command_step_is_guarded_before_the_driver_runs(self):
        from automation import Automation
        order = []

        class Driver:
            def capabilities(self):
                return {"tree.snapshot"}

            def execute(self, command, params):
                order.append(("driver", command))
                return {"nodes": [], "truncated": False}

        session = MagicMock()
        session.target, session.size, session.startup, session.deadline = "macos", (800, 600), {}, 10 ** 9
        session.system_alerts = [{"kind": "accessibility_access_alert", "phase": "command"}]
        session.guard_accessibility_alert.side_effect = lambda phase: order.append(("guard", phase))
        auto = Automation(session, Driver())
        status, reply = auto.execute({"steps": [{"command": "tree.snapshot", "params": {}},
                                                {"command": "tree.snapshot", "params": {}}]}, batch=True)
        self.assertEqual(status, 200, reply)
        guards = [i for i, item in enumerate(order) if item[0] == "guard"]
        drivers = [i for i, item in enumerate(order) if item[0] == "driver"]
        self.assertEqual(len(guards), 2)
        self.assertLess(guards[0], drivers[0])
        self.assertEqual(auto._performance_summary()["system_alerts"],
                         [{"kind": "accessibility_access_alert", "phase": "command"}])


if __name__ == "__main__":
    unittest.main()
