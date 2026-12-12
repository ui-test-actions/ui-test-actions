"""#130: the x86sim backend offers the guest pasteboard and secure-field entry aimed at a password element.

#131: its app.status reports pid like app.restart and the other backends.
"""

from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from automation import Automation  # noqa: E402
from contract import CommandError  # noqa: E402
from ios_x86sim import MAX_PASTEBOARD_BYTES, X86Sim  # noqa: E402

APP = "me.parlor.ios.debug"
SECRET = "Uita-Secret-130!"
SECURE = {"kind": "securefield", "privacy": "secure", "focused": True, "text_input": True}
PLAIN = {"kind": "textfield", "privacy": "plain", "focused": True, "text_input": True}


class FakePhone:
    """x86sim CLI stand-in: one plain field (e1) and one secure field (e3) in the allowlisted front app."""

    def __init__(self, *, focused="e3", native=SECURE, native_after=None, pasteboard=""):
        self.focused = focused
        self.native = native
        self.native_after = native_after
        self.typed = False
        self.pasteboard = pasteboard
        self.calls = []
        self.stdin = []

    def snapshot(self, *, native_details=False, timeout=30):
        def field(ref, role, oid):
            return {"ref": ref, "app": APP, "pid": 4100, "oid": oid, "role": role, "label": "",
                    "focused": self.focused == ref, "frame": [20, 100 + int(ref[1:]) * 60, 300, 44]}
        return {"schema": 1, "phone": "ci-dev", "front": [APP], "locked": False,
                "elements": [field("e1", "textfield", "o1"), field("e3", "securefield", "o3")]}

    def native_focus(self, snapshot, field, *, allow_unfocused=False):
        if self.typed and self.native_after is not None:
            return self.native_after
        return self.native

    def run(self, *args, timeout=30, retryable=False, stdin=None):
        self.calls.append(args)
        self.stdin.append(stdin)
        if args[0] == "tap" and args[1].startswith("@"):
            self.focused = args[1][1:]
        elif args[0] == "type":
            self.typed = True
        elif args[0] == "pbcopy":
            self.pasteboard = stdin
        elif args[0] == "pbpaste":
            return self.pasteboard
        return ""


def driver(phone):
    drv = object.__new__(X86Sim)
    drv.app_ids = frozenset({APP})
    drv.install_paths = {}
    drv.device = "ci-dev"
    drv.secure_field_ids = frozenset()
    drv.native_secure_focus = False
    drv.target_text = True
    drv._snapshot = phone.snapshot
    drv._native_focus = phone.native_focus
    drv._run = phone.run
    return drv


def secure_target(ref="e3"):
    return {"id": ref, "owner_app": APP, "role": "textfield", "password": True, "properties": {"password": True}}


def typed(phone):
    return [call for call in phone.calls if call[0] == "type"]


@patch("ios_x86sim.sleep", lambda _seconds: None)
class CapabilitiesTest(unittest.TestCase):
    def test_pasteboard_and_clear_are_advertised(self):
        capabilities = driver(FakePhone()).capabilities()
        for command in ("clipboard.get", "clipboard.set", "text.clear", "text.insert", "text.replace"):
            self.assertIn(command, capabilities)

    def test_driver_declares_it_types_secrets_without_the_pasteboard(self):
        self.assertIs(X86Sim.secure_text_bypasses_clipboard, True)


@patch("ios_x86sim.sleep", lambda _seconds: None)
class PasteboardTest(unittest.TestCase):
    def test_set_sends_the_text_on_stdin_only(self):
        phone = FakePhone()
        self.assertEqual(driver(phone).execute("clipboard.set", {"text": "copié ✓ 42"}), {"ok": True})
        self.assertEqual(phone.calls, [("pbcopy",)])
        self.assertEqual(phone.stdin, ["copié ✓ 42"])

    def test_get_returns_the_guest_pasteboard(self):
        phone = FakePhone(pasteboard="from the app")
        self.assertEqual(driver(phone).execute("clipboard.get", {}), {"text": "from the app"})
        self.assertEqual(phone.calls, [("pbpaste",)])

    def test_set_rejects_nul_and_oversized_text(self):
        phone = FakePhone()
        for text in ("a\x00b", "x" * (MAX_PASTEBOARD_BYTES + 1)):
            with self.assertRaises(CommandError) as raised:
                driver(phone).execute("clipboard.set", {"text": text})
            self.assertEqual(raised.exception.code, "invalid_arguments")
        self.assertEqual(phone.calls, [])

    def test_get_rejects_an_oversized_pasteboard(self):
        with self.assertRaises(CommandError):
            driver(FakePhone(pasteboard="é" * MAX_PASTEBOARD_BYTES)).execute("clipboard.get", {})


@patch("ios_x86sim.sleep", lambda _seconds: None)
class SecureEntryTest(unittest.TestCase):
    def test_replace_on_a_password_target_types_into_the_secure_field(self):
        phone = FakePhone(focused="e1")
        result = driver(phone).replace_text({"text": SECRET}, target=secure_target())
        self.assertEqual(phone.calls[0], ("tap", "@e3", "--after", "none"))
        self.assertEqual(typed(phone), [("type", "--into", "@e3", "--clear", "--after", "none", SECRET)])
        self.assertEqual(result, {"ok": True, "method": "native", "secure": True, "verified": False,
                                  "text_verification": "unverified"})
        self.assertNotIn(SECRET, repr(result))

    def test_sensitive_insert_appends_to_the_focused_secure_field(self):
        phone = FakePhone()
        driver(phone).execute("text.insert", {"text": SECRET, "_sensitive": True})
        self.assertEqual(typed(phone), [("type", "--into", "@e3", "--after", "none", SECRET)])

    def test_sensitive_insert_with_replace_clears_first(self):
        phone = FakePhone()
        driver(phone).execute("text.insert", {"text": SECRET, "_sensitive": True, "replace": True})
        self.assertEqual(typed(phone), [("type", "--into", "@e3", "--clear", "--after", "none", SECRET)])

    def test_sensitive_clear_empties_the_secure_field(self):
        phone = FakePhone()
        driver(phone).execute("text.clear", {"_sensitive": True})
        self.assertEqual(typed(phone), [("type", "--into", "@e3", "--clear", "--after", "none", "")])

    def test_a_plain_first_responder_is_refused_before_typing(self):
        # The snapshot says secure, but the native first responder is plain: the secret would show on screen.
        phone = FakePhone(native=PLAIN)
        with self.assertRaises(CommandError) as raised:
            driver(phone).replace_text({"text": SECRET}, target=secure_target())
        self.assertEqual((raised.exception.status, raised.exception.code), (422, "element_not_actionable"))
        self.assertEqual(typed(phone), [])

    def test_losing_secure_focus_during_entry_fails(self):
        phone = FakePhone(native_after=PLAIN)
        with self.assertRaises(CommandError) as raised:
            driver(phone).replace_text({"text": SECRET}, target=secure_target())
        self.assertEqual(raised.exception.code, "element_not_actionable")
        self.assertNotIn(SECRET, str(raised.exception))

    def test_a_target_that_is_not_a_secure_field_is_refused(self):
        phone = FakePhone()
        with self.assertRaises(CommandError):
            driver(phone).replace_text({"text": SECRET}, target=secure_target("e1"))
        self.assertEqual(typed(phone), [])

    def test_sensitive_insert_without_a_focused_secure_field_is_refused(self):
        phone = FakePhone(focused="e1")
        with self.assertRaises(CommandError):
            driver(phone).execute("text.insert", {"text": SECRET, "_sensitive": True})
        self.assertEqual(phone.calls, [])

    def test_untargeted_replace_still_refuses_a_focused_secure_field(self):
        # #85: a plain text.replace never types into a secure field; only a password target does.
        phone = FakePhone()
        with self.assertRaises(CommandError) as raised:
            driver(phone).execute("text.replace", {"text": "plain text"})
        self.assertEqual(raised.exception.code, "element_not_actionable")
        self.assertEqual(typed(phone), [])

    def test_text_that_cannot_be_typed_safely_is_rejected(self):
        for text in ("-starts-like-an-option", "x" * 257, "tab\tinside", ""):
            phone = FakePhone()
            with self.assertRaises(CommandError) as raised:
                driver(phone).execute("text.insert", {"text": text, "_sensitive": True})
            self.assertEqual(raised.exception.code, "invalid_arguments")
            self.assertEqual(phone.calls, [])

    def test_clipboard_method_is_refused_for_secure_entry(self):
        with self.assertRaises(CommandError):
            driver(FakePhone()).replace_text({"text": SECRET, "method": "clipboard"}, target=secure_target())


@patch("ios_x86sim.sleep", lambda _seconds: None)
class PlainClearTest(unittest.TestCase):
    def test_untargeted_clear_is_a_verified_empty_replacement(self):
        drv = driver(FakePhone(focused="e1"))
        with patch.object(X86Sim, "replace_text", return_value={"ok": True, "verified": True}) as replace:
            self.assertEqual(drv.execute("text.clear", {}), {"ok": True, "verified": True})
        replace.assert_called_once_with({"text": ""})


class AppStatusPidTest(unittest.TestCase):
    """#131: app.status reports pid, so before/after app.restart comparisons work on x86sim."""

    def status(self, processes, running):
        drv = object.__new__(X86Sim)
        drv.device = "ci-dev"
        state = {"schema": 1, "phone": "ci-dev", "apps": [{
            "bundle_id": APP, "installed": True, "running": running,
            "processes": [{"pid": pid} for pid in processes]}]}
        drv._run = lambda *args, **kwargs: __import__("json").dumps(state)
        return drv._app_status(APP)

    def test_running_app_reports_its_main_pid(self):
        self.assertEqual(self.status([5300, 5120], True),
                         {"id": APP, "installed": True, "running": True, "pid": 5120, "process_ids": [5120, 5300]})

    def test_stopped_app_reports_no_pid(self):
        result = self.status([], False)
        self.assertIn("pid", result)
        self.assertIsNone(result["pid"])
        self.assertEqual(result["process_ids"], [])


class ReadsEmptyTest(unittest.TestCase):
    """Live x86sim: an emptied SwiftUI TextField("Plain") reads value "Plain", its placeholder."""

    def test_placeholder_echo_counts_as_empty(self):
        from ios_x86sim import _reads_empty
        self.assertTrue(_reads_empty({"label": "Plain", "value": "Plain"}, {"kind": "textfield"}))
        self.assertTrue(_reads_empty({"label": "Plain", "value": ""}, {"kind": "textfield", "value": ""}))
        self.assertTrue(_reads_empty({"label": "Plain", "value": "Plain"}, {"value": "Plain"}))

    def test_remaining_text_is_not_empty(self):
        from ios_x86sim import _reads_empty
        self.assertFalse(_reads_empty({"label": "Plain", "value": "plain-130"}, {}))
        self.assertFalse(_reads_empty({"label": "Plain", "value": "Plain"}, {"value": "plain-130"}))


class RunRedactionTest(unittest.TestCase):
    def test_cli_failure_never_carries_the_typed_text(self):
        drv = object.__new__(X86Sim)
        drv.command = ("/usr/bin/x86sim", "--phone", "ci-dev")
        drv.disable_ocr = True
        drv.long_install = False
        failure = subprocess.CalledProcessError(1, ["x86sim"], output=SECRET, stderr=f"could not type {SECRET}")
        with patch("ios_x86sim.subprocess.run", side_effect=failure):
            with self.assertRaises(CommandError) as raised:
                drv._run("type", "--into", "@e3", "--after", "none", SECRET)
        self.assertNotIn(SECRET, f"{raised.exception} {raised.exception.details}")

    def test_pbcopy_passes_the_text_as_stdin(self):
        drv = object.__new__(X86Sim)
        drv.command = ("/usr/bin/x86sim", "--phone", "ci-dev")
        drv.disable_ocr = False
        with patch("ios_x86sim.subprocess.run") as run:
            run.return_value.stdout = ""
            drv._run("pbcopy", stdin=SECRET)
        argv = run.call_args.args[0]
        self.assertNotIn(SECRET, argv)
        self.assertEqual(run.call_args.kwargs["input"], SECRET)


class PasswordClipboardWipeTest(unittest.TestCase):
    """automation wipes the clipboard after a password paste (#69); x86Sim never pastes a secret (#130)."""

    class Driver:
        def __init__(self, bypass):
            if bypass is not None:
                self.secure_text_bypasses_clipboard = bypass
            self.commands = []

        def execute(self, name, params):
            self.commands.append((name, params))
            return {}

    def automation(self, bypass):
        auto = object.__new__(Automation)
        auto.driver = self.Driver(bypass)
        auto.capabilities = lambda: {"clipboard.set", "text.insert"}
        return auto

    def test_x86sim_keeps_the_guest_pasteboard(self):
        auto = self.automation(True)
        auto._clear_password_clipboard_after_paste({"id": "e3"}, SECRET, paste_consumed=True)
        self.assertEqual(auto.driver.commands, [])

    def test_other_drivers_still_wipe_the_clipboard(self):
        for bypass in (None, False):
            auto = self.automation(bypass)
            auto._clear_password_clipboard_after_paste({"id": "e3"}, SECRET, paste_consumed=True)
            self.assertEqual(auto.driver.commands, [("clipboard.set", {"text": ""})])


if __name__ == "__main__":
    unittest.main()
