"""Regression tests for the defects found by driving real applications (issues #91–#96)."""

from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from automation import Automation  # noqa: E402


def _node(node_id, parent, role, name, y, **extra):
    node = {
        "id": node_id, "parent_id": parent, "role": role, "native_role": "android.widget.Button",
        "name": name, "label": name, "text": name, "visible": True, "enabled": True,
        "bounds": {"x": 20, "y": y, "width": 200, "height": 60},
        "raw_bounds": {"x": 20, "y": y, "width": 200, "height": 60},
        "owner_app": "net.example.app", "window_id": "android:win:1",
        "properties": {"clickable": role == "button", "enabled": True}, "actions": ["click"] if role == "button" else [],
        "native": {},
    }
    node.update(extra)
    return node


def _screen(snapshot_id, *buttons):
    root = _node("root", None, "view", "", 0, bounds={"x": 0, "y": 0, "width": 320, "height": 640},
                 raw_bounds={"x": 0, "y": 0, "width": 320, "height": 640})
    nodes = [root] + [_node(f"b{i}", "root", "button", name, 80 + 80 * i) for i, name in enumerate(buttons)]
    return {"snapshot_id": snapshot_id, "nodes": nodes}


class FakeDriver:
    device = "emulator-5554"

    def __init__(self, screens):
        self.screens = screens  # callable(params) -> snapshot
        self.calls = []

    def capabilities(self):
        return ["tree.snapshot", "pointer.click", "element.click"]

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            return self.screens(params)
        return {"clicked": True}


def _automation(driver):
    session = Mock(target="android", id="sess-findings", size=(320, 640),
                   deadline=time.monotonic() + 300, startup={})
    return Automation(session, driver)


class SelectorMissRecheckTest(unittest.TestCase):
    """Issue #93: a cached or mid-transition tree must not turn a visible element into a 404."""

    def test_a_selector_missing_from_a_cached_tree_is_found_on_a_forced_refresh(self):
        def screens(params):
            if params.get("force_refresh"):
                return _screen("fresh", "Save")
            return _screen("cached")  # the dialog's Save button is not in the cached tree yet

        driver = FakeDriver(screens)
        auto = _automation(driver)
        with patch("automation.time.sleep"):
            status, reply = auto.execute({"command": "element.click", "params": {"selector": {"name": "Save"}}})
        self.assertEqual(status, 200, reply)
        snapshots = [p for c, p in driver.calls if c == "tree.snapshot"]
        self.assertTrue(any(p.get("force_refresh") for p in snapshots))

    def test_a_selector_that_matches_nothing_after_the_recheck_is_still_404(self):
        driver = FakeDriver(lambda params: _screen("same", "Cancel"))
        auto = _automation(driver)
        with patch("automation.time.sleep"):
            status, reply = auto.execute({"command": "element.click", "params": {"selector": {"name": "Save"}}})
        self.assertEqual(status, 404)
        self.assertEqual(reply["error"]["code"], "element_not_found")


class StaleRefStatusTest(unittest.TestCase):
    """Issue #94: a ref minted by an older snapshot is stale (409), not missing (404)."""

    def test_an_unpinned_ref_from_an_older_snapshot_is_409_stale_snapshot(self):
        state = {"screen": _screen("s1", "Flat bars", "Theme")}
        driver = FakeDriver(lambda params: state["screen"])
        auto = _automation(driver)
        status, reply = auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(status, 200)
        ref = next(n["ref"] for n in reply["result"]["nodes"] if n.get("label") == "Flat bars")

        state["screen"] = _screen("s2", "About")  # the screen changed and the next snapshot mints new refs
        status, _ = auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(status, 200)

        status, reply = auto.execute({"command": "element.click", "params": {"ref": ref}})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "stale_snapshot")
        self.assertTrue(reply["error"]["details"]["reason"].startswith("ref_from_older_snapshot:"))

    def test_a_ref_that_no_snapshot_minted_is_still_404(self):
        driver = FakeDriver(lambda params: _screen("s1", "Save"))
        auto = _automation(driver)
        auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        status, reply = auto.execute({"command": "element.click", "params": {"ref": "@e999"}})
        self.assertEqual(status, 404)
        self.assertEqual(reply["error"]["code"], "element_not_found")


class FakeEditorDriver:
    """A desktop text field driven by keys. [select_all] is False for a control that binds the select-all chord
    to "line start", as the X11 Tk Entry does; [readable] is False for a toolkit without an accessibility value."""

    def __init__(self, value, *, select_all=True, readable=True, password=False, inert=False):
        self.value, self.caret, self.anchor = value, len(value), None
        self.select_all, self.readable, self.password, self.inert = select_all, readable, password, inert
        self.calls = []

    def capabilities(self):
        return ["tree.snapshot", "keyboard.press", "text.insert", "text.replace", "text.clear", "pointer.click"]

    def _chord(self, keys):
        if self.inert:
            return
        keys = [k.lower() for k in keys]
        if keys in (["ctrl", "a"], ["meta", "a"]):
            if self.select_all:
                self.anchor, self.caret = 0, len(self.value)
            else:
                self.anchor, self.caret = None, 0
        elif keys in (["home"], ["ctrl", "home"], ["meta", "up"]):
            self.anchor, self.caret = None, 0
        elif keys in (["shift", "end"], ["ctrl", "shift", "end"], ["meta", "shift", "down"]):
            self.anchor, self.caret = self.caret, len(self.value)
        elif keys == ["backspace"]:
            if self.anchor is not None:
                lo, hi = sorted((self.anchor, self.caret))
                self.value, self.caret, self.anchor = self.value[:lo] + self.value[hi:], lo, None
            elif self.caret:
                self.value, self.caret = self.value[:self.caret - 1] + self.value[self.caret:], self.caret - 1

    def _type(self, text):
        if self.inert:
            return
        lo = hi = self.caret
        if self.anchor is not None:
            lo, hi = sorted((self.anchor, self.caret))
        self.value, self.caret, self.anchor = self.value[:lo] + text + self.value[hi:], lo + len(text), None

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            field = _node("field", "root", "textbox", "Find", 80, native_role="text",
                          properties={"editable": True, "focused": True, "password": self.password})
            field.pop("text")
            if self.readable and not self.password:
                field["value"] = self.value
            elif not self.readable:
                field["role"], field["properties"] = "view", {}
            root = _node("root", None, "window", "Editor", 0, native_role="frame",
                         bounds={"x": 0, "y": 0, "width": 1280, "height": 800},
                         raw_bounds={"x": 0, "y": 0, "width": 1280, "height": 800})
            return {"nodes": [root, field]}
        if command == "keyboard.press":
            self._chord(params["keys"])
        elif command in ("text.insert", "text.replace", "text.clear"):
            if command != "text.insert" or params.get("replace"):
                self._chord(["ctrl", "a"])
            text = "" if command == "text.clear" else params["text"]
            if text:
                self._type(text)
            elif command == "text.clear" or params.get("replace"):
                self._chord(["backspace"])
        return {}


def _desktop(driver, target="linux"):
    session = Mock(target=target, id="sess-desktop", size=(1280, 800),
                   deadline=time.monotonic() + 300, startup={})
    return Automation(session, driver)


class DesktopTextReadbackTest(unittest.TestCase):
    """Issue #92: a desktop clear or replace that left the old text must not report plain success."""

    def run_text(self, driver, command, params, target="linux"):
        auto = _desktop(driver, target)
        with patch("automation.time.sleep"):
            return auto.execute({"command": command, "params": params})

    def test_a_clear_whose_select_all_chord_moved_the_caret_falls_back_to_line_selection(self):
        driver = FakeEditorDriver("Café ✓ 123Hello", select_all=False)
        status, reply = self.run_text(driver, "text.clear", {})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.value, "")
        self.assertEqual(reply["result"]["text_verification"], "verified")
        self.assertEqual(reply["result"]["text_fallback"], "line_selection")

    def test_a_replace_that_inserted_beside_the_old_text_is_retried_and_verified(self):
        driver = FakeEditorDriver("AAAA", select_all=False)
        status, reply = self.run_text(driver, "text.insert", {"text": "BBBB", "replace": True})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.value, "BBBB")
        self.assertEqual(reply["result"]["text_verification"], "verified")

    def test_a_working_select_all_verifies_without_extra_keys(self):
        driver = FakeEditorDriver("AAAA")
        status, reply = self.run_text(driver, "text.replace", {"text": "BBBB"}, target="windows")
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["text_verification"], "verified")
        self.assertNotIn("text_fallback", reply["result"])
        self.assertFalse([c for c, _ in driver.calls if c == "keyboard.press"])

    def test_a_field_that_keeps_its_text_fails_with_not_cleared(self):
        driver = FakeEditorDriver("keep me", inert=True)
        status, reply = self.run_text(driver, "text.clear", {}, target="macos")
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "text_mismatch")
        self.assertEqual(reply["error"]["details"]["reason"], "not_cleared")

    def test_a_replace_that_reached_no_field_fails_with_unchanged(self):
        driver = FakeEditorDriver("AAAA", inert=True)
        status, reply = self.run_text(driver, "text.replace", {"text": "BBBB"})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["details"]["reason"], "unchanged")

    def test_an_unreadable_field_answers_unverified(self):
        driver = FakeEditorDriver("AAAA", select_all=False, readable=False)
        status, reply = self.run_text(driver, "text.clear", {})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["text_verification"], "unverified")
        self.assertFalse([c for c, _ in driver.calls if c == "keyboard.press"])

    def test_a_password_field_is_never_compared_or_echoed(self):
        driver = FakeEditorDriver("hunter2", password=True)
        status, reply = self.run_text(driver, "text.replace", {"text": "s3cret"})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["text_verification"], "unverified")
        self.assertNotIn("s3cret", str(reply))

    def test_verify_text_false_skips_the_read_back(self):
        driver = FakeEditorDriver("AAAA", select_all=False)
        status, reply = self.run_text(driver, "text.clear", {"verify_text": False})
        self.assertEqual(status, 200, reply)
        self.assertNotIn("text_verification", reply.get("result") or {})
        self.assertFalse([c for c, _ in driver.calls if c == "tree.snapshot"])

    def test_a_scoped_clear_reads_the_targeted_field(self):
        driver = FakeEditorDriver("Hello", select_all=False)
        status, reply = self.run_text(driver, "text.clear", {"selector": {"role": "textbox"}})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.value, "")
        self.assertEqual(reply["result"]["text_verification"], "verified")

    def test_android_text_commands_are_not_read_back_here(self):
        driver = FakeEditorDriver("AAAA")
        status, reply = self.run_text(driver, "text.clear", {}, target="android")
        self.assertEqual(status, 200, reply)
        self.assertNotIn("text_verification", reply.get("result") or {})


def _markor_screen(with_dialog=True, *, button_ids=("android:id/button2", "android:id/button1"),
                   marker="android:id/message"):
    full = {"x": 0, "y": 0, "width": 1080, "height": 2400}
    activity = [
        _node("a0", None, "view", "", 0, bounds=full, raw_bounds=full, window_id="android:win:1",
              owner_app="net.gsantner.markor"),
        _node("a1", "a0", "button", "New file", 2200, window_id="android:win:1", owner_app="net.gsantner.markor",
              resource_id="net.gsantner.markor:id/fab_add_new_item"),
    ]
    if not with_dialog:
        return {"snapshot_id": "plain", "nodes": activity}
    box = {"x": 60, "y": 900, "width": 960, "height": 600}
    win = {"window_id": "android:win:2", "owner_app": "net.gsantner.markor"}
    dialog = [
        _node("d0", None, "view", "", 900, bounds=box, raw_bounds=box, **win),
        _node("d1", "d0", "view", "", 900, resource_id="net.gsantner.markor:id/parentPanel", **win),
        _node("d2", "d1", "text", "Storage permission required", 920, resource_id="net.gsantner.markor:id/alertTitle", **win),
        _node("d3", "d1", "text", "Markor needs storage access to read and write your notes.", 1000,
              resource_id=marker, **win),
        _node("d4", "d1", "button", "EXIT", 1400, resource_id=button_ids[0], **win),
        _node("d5", "d1", "button", "OK", 1400, resource_id=button_ids[1], **win,
              bounds={"x": 700, "y": 1400, "width": 200, "height": 80},
              raw_bounds={"x": 700, "y": 1400, "width": 200, "height": 80}),
    ]
    windows = [
        {"id": "android:win:1", "type": "application", "owner_app": "net.gsantner.markor", "z_order": 1,
         "bounds": full, "modal": False},
        {"id": "android:win:2", "type": "application", "owner_app": "net.gsantner.markor", "z_order": 2,
         "bounds": box, "modal": False},
    ]
    return {"snapshot_id": "dialog", "nodes": activity + dialog, "windows": windows}


def _android(driver):
    session = Mock(target="android", id="sess-alert", size=(1080, 2400),
                   deadline=time.monotonic() + 300, startup={})
    return Automation(session, driver)


class AndroidAppDialogTest(unittest.TestCase):
    """Issue #95: an app-drawn AlertDialog lives in an ordinary application window and must still be an alert."""

    def test_an_app_alert_dialog_is_present_with_title_message_and_typed_buttons(self):
        auto = _android(FakeDriver(lambda params: _markor_screen()))
        status, reply = auto.execute({"command": "alert.present", "params": {}})
        self.assertEqual(status, 200, reply)
        info = reply["result"]
        self.assertTrue(info["present"])
        self.assertEqual(info["type"], "dialog")
        self.assertEqual(info["title"], "Storage permission required")
        self.assertIn("storage access", info["message"])
        self.assertEqual({b["label"]: b.get("kind") for b in info["buttons"]}, {"EXIT": "negative", "OK": "positive"})
        self.assertEqual(info["window_id"], "android:win:2")

    def test_accept_and_dismiss_press_the_positive_and_negative_buttons(self):
        for command, expected in (("alert.accept", (800, 1440)), ("alert.dismiss", (120, 1430)),
                                  ("alert.deny", (120, 1430))):
            driver = FakeDriver(lambda params: _markor_screen())
            auto = _android(driver)
            with patch("automation.time.sleep"):
                status, reply = auto.execute({"command": command, "params": {}})
            self.assertEqual(status, 200, (command, reply))
            clicks = [p for c, p in driver.calls if c == "pointer.click"]
            self.assertEqual((clicks[0]["x"], clicks[0]["y"]), expected, command)

    def test_a_screen_without_framework_dialog_ids_has_no_alert(self):
        unmarked = _markor_screen(marker="app:id/body")
        unmarked["nodes"] = [{**n, "parent_id": "d0"} if n.get("parent_id") == "d1" else n
                             for n in unmarked["nodes"] if n["id"] not in ("d1", "d2")]
        unmarked["snapshot_id"] = "unmarked"
        app_ids = _markor_screen(button_ids=("app:id/cancel", "app:id/ok"))
        app_ids["snapshot_id"] = "app_ids"
        for screen in (_markor_screen(with_dialog=False), app_ids, unmarked):
            auto = _android(FakeDriver(lambda params, screen=screen: screen))
            status, reply = auto.execute({"command": "alert.present", "params": {}})
            self.assertEqual(status, 200, reply)
            self.assertFalse(reply["result"]["present"], screen["snapshot_id"])


class DesktopWindowFilterTest(unittest.TestCase):
    """Linux report D1: a window id from ui.windows matched no AT-SPI node, so the snapshot was silently empty."""

    WINDOWS = [{"id": "0x00400007", "title": "document.txt - Notepad Next", "process_id": 3187,
                "bounds": {"x": 213, "y": 104, "width": 855, "height": 646}},
               {"id": "0x0040005f", "title": "Find - Notepad Next", "process_id": 3187,
                "bounds": {"x": 400, "y": 300, "width": 420, "height": 260}},
               {"id": "0x00600003", "title": "Terminal", "process_id": 99,
                "bounds": {"x": 0, "y": 0, "width": 300, "height": 200}}]

    def screens(self, params):
        main = {"x": 214, "y": 124, "width": 855, "height": 626}
        find = {"x": 401, "y": 320, "width": 420, "height": 240}
        return {"nodes": [
            _node("atspi:0", None, "frame", "document.txt", 0, bounds=main, raw_bounds=main, owner_app="NotepadNext"),
            _node("atspi:0.0", "atspi:0", "button", "Open", 140, owner_app="NotepadNext"),
            _node("atspi:1", None, "dialog", "Find", 0, bounds=find, raw_bounds=find, owner_app="NotepadNext"),
            _node("atspi:1.0", "atspi:1", "button", "Find Next", 330, owner_app="NotepadNext",
                  bounds={"x": 700, "y": 330, "width": 100, "height": 30},
                  raw_bounds={"x": 700, "y": 330, "width": 100, "height": 30}),
        ]}

    def auto(self):
        driver = FakeDriver(self.screens)
        original = driver.execute

        def execute(command, params):
            if command == "windows.list":
                driver.calls.append((command, dict(params)))
                return {"windows": self.WINDOWS}
            return original(command, params)

        driver.execute = execute
        return _desktop(driver)

    def labels(self, reply):
        return {n.get("label") for n in reply["result"]["nodes"]}

    def test_a_ui_windows_id_scopes_the_snapshot_to_that_window(self):
        status, reply = self.auto().execute(
            {"command": "tree.snapshot", "params": {"format": "compact", "window_id": "0x0040005f"}})
        self.assertEqual(status, 200, reply)
        self.assertIn("Find Next", self.labels(reply))
        self.assertNotIn("Open", self.labels(reply))

    def test_an_unknown_window_id_is_404_not_an_empty_tree(self):
        status, reply = self.auto().execute(
            {"command": "tree.snapshot", "params": {"format": "compact", "window_id": "0x0badf00d"}})
        self.assertEqual(status, 404, reply)
        self.assertEqual(reply["error"]["details"]["reason"], "window_not_found")

    def test_a_window_outside_the_tree_says_to_focus_it(self):
        status, reply = self.auto().execute(
            {"command": "tree.snapshot", "params": {"format": "compact", "window_id": "0x00600003"}})
        self.assertEqual(status, 404, reply)
        self.assertEqual(reply["error"]["details"]["reason"], "window_not_in_tree")


class FakeSpinDriver:
    def __init__(self, value="1", *, inert=False):
        self.value, self.inert, self.calls = value, inert, []

    def capabilities(self):
        return ["tree.snapshot", "keyboard.press", "text.insert", "pointer.click", "pointer.drag"]

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            frame = {"x": 0, "y": 0, "width": 1280, "height": 800}
            return {"nodes": [
                _node("atspi:0", None, "dialog", "Go to line", 0, bounds=frame, raw_bounds=frame),
                _node("atspi:0.1", "atspi:0", "spin button", "Line Number (1 - 4)", 200, native_role="spin button",
                      text=self.value, value=self.value,
                      properties={"editable": True, "focused": True, "enabled": True}, actions=["click"]),
            ]}
        if self.inert:
            return {}
        if command == "keyboard.press":
            self.value = str(int(self.value) + (1 if params["keys"] == ["up"] else -1))
        elif command == "text.insert":
            self.value = params["text"]
        return {}


class SpinBoxAdjustTest(unittest.TestCase):
    """Linux report D2: element.adjust read value 3 as 3 % and dragged a Qt spin box, then reported success."""

    def run_adjust(self, driver, params):
        auto = _desktop(driver)
        with patch("automation.time.sleep"):
            return auto.execute({"command": "element.adjust",
                                 "params": {"selector": {"role": "spin button"}, **params}})

    def test_a_value_is_typed_as_the_number_to_show(self):
        driver = FakeSpinDriver("1")
        status, reply = self.run_adjust(driver, {"value": 3})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.value, "3")
        self.assertEqual(reply["result"]["after_value"], 3)
        self.assertEqual(reply["result"]["value_verification"], "verified")
        self.assertFalse([c for c, _ in driver.calls if c == "pointer.drag"])

    def test_a_direction_steps_with_the_arrow_keys(self):
        driver = FakeSpinDriver("1")
        status, reply = self.run_adjust(driver, {"direction": "increment", "steps": 2})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.value, "3")

    def test_a_spin_box_that_does_not_change_is_409(self):
        driver = FakeSpinDriver("1", inert=True)
        status, reply = self.run_adjust(driver, {"value": 3})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "value_mismatch")
        self.assertEqual(reply["error"]["details"]["after_value"], 1)


class LinuxEmptyTreeRetryTest(unittest.TestCase):
    """Linux report D6: the first snapshot of a session answered an empty tree with ok: true."""

    def driver(self, replies):
        from desktop_driver import DesktopDriver

        drv = object.__new__(DesktopDriver)
        drv.win = drv.ax = None
        drv._query_line_worker = Mock(side_effect=list(replies))
        return drv

    def test_an_empty_tree_is_read_again(self):
        drv = self.driver([{"nodes": []}, {"nodes": [{"id": "atspi:0"}]}])
        with patch("desktop_driver.time.sleep"):
            data = drv.tree({"limit": 50})
        self.assertEqual([n["id"] for n in data["nodes"]], ["atspi:0"])
        self.assertEqual(drv._query_line_worker.call_count, 2)

    def test_a_desktop_that_stays_empty_answers_after_a_bounded_number_of_reads(self):
        drv = self.driver([{"nodes": []}] * 10)
        with patch("desktop_driver.time.sleep"):
            data = drv.tree({"limit": 50})
        self.assertEqual(data["nodes"], [])
        self.assertEqual(drv._query_line_worker.call_count, 4)


class DesktopMessageBoxTest(unittest.TestCase):
    """Linux report D10: a Qt message box answered alert.present with an empty title and message."""

    def screens(self, params):
        frame = {"x": 0, "y": 0, "width": 1280, "height": 800}
        box = {"x": 500, "y": 300, "width": 300, "height": 140}
        return {"nodes": [
            _node("atspi:0", None, "alert", "Save File", 0, bounds=box, raw_bounds=box, text=""),
            _node("atspi:0.0", "atspi:0", "label", "Save changes to New 1?", 320, text="",
                  bounds={"x": 520, "y": 320, "width": 200, "height": 20},
                  raw_bounds={"x": 520, "y": 320, "width": 200, "height": 20}),
            *[_node(f"atspi:0.{i}", "atspi:0", "push button", name, 400, text="", actions=["press"],
                    bounds={"x": 510 + 90 * i, "y": 400, "width": 80, "height": 28},
                    raw_bounds={"x": 510 + 90 * i, "y": 400, "width": 80, "height": 28})
              for i, name in ((1, "Save"), (2, "Discard"), (3, "Cancel"))],
        ]}

    def test_the_title_and_label_message_are_reported(self):
        auto = _desktop(FakeDriver(self.screens))
        status, reply = auto.execute({"command": "alert.present", "params": {}})
        self.assertEqual(status, 200, reply)
        info = reply["result"]
        self.assertEqual((info["present"], info["type"]), (True, "alert"))
        self.assertEqual(info["title"], "Save File")
        self.assertEqual(info["message"], "Save changes to New 1?")
        self.assertEqual([b["label"] for b in info["buttons"]], ["Save", "Discard", "Cancel"])


class LinuxMoveResizeTest(unittest.TestCase):
    """Linux report D11: windows.move_resize answered {} while the window manager offset the window."""

    def test_the_geometry_the_window_ended_at_is_returned(self):
        from desktop_driver import DesktopDriver

        drv = object.__new__(DesktopDriver)
        drv.win = drv.ax = None
        listing = [[{"id": "0x00400007", "bounds": {"x": 213, "y": 104, "width": 855, "height": 646}}],
                   [{"id": "0x00400007", "bounds": {"x": 1, "y": 20, "width": 1280, "height": 800}}]]
        drv.windows = Mock(side_effect=listing)
        with patch("desktop_driver.os_command") as command, patch("desktop_driver.time.sleep"):
            result = drv.window_action("windows.move_resize",
                                       {"id": "0x00400007", "x": 0, "y": 0, "width": 1280, "height": 800})
        command.assert_called_once()
        self.assertEqual(result["bounds"], {"x": 1, "y": 20, "width": 1280, "height": 800})


if __name__ == "__main__":
    unittest.main()
