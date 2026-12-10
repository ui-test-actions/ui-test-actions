"""Regression tests for the defects found by driving CotEditor on macOS and Notepad++ on Windows."""

from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from automation import Automation  # noqa: E402

FRAME = {"x": 0, "y": 0, "width": 1024, "height": 768}


def _n(node_id, parent, role, name="", bounds=None, **extra):
    bounds = bounds or {"x": 100, "y": 100, "width": 120, "height": 24}
    node = {"id": node_id, "parent_id": parent, "role": role, "name": name, "label": name, "text": "",
            "visible": True, "enabled": True, "bounds": bounds, "raw_bounds": bounds, "owner_app": "CotEditor",
            "properties": {}}
    node.update(extra)
    return node


class TreeDriver:
    """A desktop driver whose tree comes from `screen()`, recording every command."""

    def __init__(self, screen, on_command=None):
        self.screen, self.on_command, self.calls = screen, on_command, []

    def capabilities(self):
        return ["tree.snapshot", "pointer.click", "pointer.drag", "keyboard.press", "text.insert"]

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            return {"nodes": self.screen()}
        if self.on_command:
            return self.on_command(command, params) or {}
        return {}


def _desktop(driver, target="macos"):
    session = Mock(target=target, id="sess-desktop", size=(1024, 768),
                   deadline=time.monotonic() + 300, startup={})
    return Automation(session, driver)


def _run(auto, command, params):
    with patch("automation.time.sleep"):
        return auto.execute({"command": command, "params": params})


class AssertEveryMatchTest(unittest.TestCase):
    """macOS D6: two "Ligatures" checkboxes, one on and one off, passed both checked:true and checked:false."""

    def screen(self):
        return [
            _n("w", None, "window", "Appearance", FRAME),
            _n("c1", "w", "checkbox", "Ligatures", properties={"checkable": True, "checked": True}),
            _n("c2", "w", "checkbox", "Ligatures", {"x": 100, "y": 200, "width": 120, "height": 24},
               properties={"checkable": True, "checked": False}),
        ]

    def test_an_assertion_must_hold_for_every_matching_control(self):
        auto = _desktop(TreeDriver(self.screen))
        for wanted in (True, False):
            status, reply = _run(auto, "element.assert",
                                 {"selector": {"label": "Ligatures"}, "expected": {"checked": wanted}})
            self.assertEqual(status, 422, reply)
            self.assertEqual(reply["error"]["details"]["mismatches"]["reason"], "not_all_matches")

    def test_index_narrows_the_assertion_to_one_control(self):
        auto = _desktop(TreeDriver(self.screen))
        status, reply = _run(auto, "element.assert",
                             {"selector": {"label": "Ligatures", "index": 1}, "expected": {"checked": False}})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["matched"], 1)
        self.assertEqual(reply["result"]["nodes"][0]["id"], "c2")
        status, reply = _run(auto, "element.assert",
                             {"selector": {"label": "Ligatures"}, "index": 0, "state": "checked"})
        self.assertEqual(status, 200, reply)

    def test_a_control_and_its_own_label_still_count_as_one(self):
        def screen():
            return [
                _n("w", None, "window", "Appearance", FRAME),
                _n("b", "w", "checkbox", "Wrap", properties={"checkable": True, "checked": True}),
                _n("b.t", "b", "text", "Wrap"),
            ]
        auto = _desktop(TreeDriver(screen))
        status, reply = _run(auto, "element.assert", {"selector": {"label": "Wrap"}, "state": "checked"})
        self.assertEqual(status, 200, reply)

    def test_presence_keeps_any_match_semantics(self):
        auto = _desktop(TreeDriver(self.screen))
        status, reply = _run(auto, "element.assert", {"selector": {"label": "Ligatures"}, "state": "visible"})
        self.assertEqual(status, 200, reply)


class StepperAdjustTest(unittest.TestCase):
    """macOS D4: element.adjust dragged an NSStepper; increment moved the font size from 13 to 9."""

    BOUNDS = {"x": 700, "y": 150, "width": 20, "height": 28}

    def driver(self, value=13.0, *, inert=False):
        state = {"value": value}

        def screen():
            return [_n("w", None, "window", "Appearance", FRAME),
                    _n("s", "w", "incrementor", "", self.BOUNDS, text=str(state["value"]))]

        def on_command(command, params):
            if command == "pointer.click" and not inert:
                state["value"] += 1 if params["y"] < self.BOUNDS["y"] + self.BOUNDS["height"] // 2 else -1
        driver = TreeDriver(screen, on_command)
        driver.state = state
        return driver

    def test_increment_clicks_the_upper_arrow(self):
        driver = self.driver()
        status, reply = _run(_desktop(driver), "element.adjust",
                             {"selector": {"role": "incrementor"}, "direction": "increment", "steps": 2})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.state["value"], 15.0)
        self.assertEqual(reply["result"]["method"], "click_arrows")
        self.assertEqual(reply["result"]["value_verification"], "verified")
        self.assertFalse([c for c, _ in driver.calls if c == "pointer.drag"])

    def test_a_value_is_reached_by_steps(self):
        driver = self.driver()
        status, reply = _run(_desktop(driver), "element.adjust", {"selector": {"role": "incrementor"}, "value": 9})
        self.assertEqual(status, 200, reply)
        self.assertEqual(driver.state["value"], 9.0)
        self.assertEqual(reply["result"]["clicks"], 4)

    def test_a_stepper_that_does_not_move_is_409(self):
        status, reply = _run(_desktop(self.driver(inert=True)), "element.adjust",
                             {"selector": {"role": "incrementor"}, "direction": "increment"})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "value_mismatch")

    def test_a_percent_is_rejected(self):
        status, reply = _run(_desktop(self.driver()), "element.adjust",
                             {"selector": {"role": "incrementor"}, "percent": 50})
        self.assertEqual(status, 400, reply)


class SliderEndsTest(unittest.TestCase):
    """macOS D5: percent 100 released on the inset point and left the slider at 0.9947."""

    def test_percent_100_and_0_release_past_the_track(self):
        bounds = {"x": 200, "y": 300, "width": 200, "height": 20}
        screen = lambda: [_n("w", None, "window", "Appearance", FRAME),  # noqa: E731
                          _n("s", "w", "slider", "Opacity", bounds, value="0.5", numeric_value=0.5)]
        for percent, end_x in ((100, 399), (0, 200)):
            driver = TreeDriver(screen)
            status, reply = _run(_desktop(driver), "element.adjust", {"selector": {"role": "slider"}, "percent": percent})
            self.assertEqual(status, 200, reply)
            drag = next(p for c, p in driver.calls if c == "pointer.drag")
            self.assertEqual(drag["end_x"], end_x)


class ToggleTargetStateTest(unittest.TestCase):
    """Windows D4: with an unreadable state, target_state true unchecked the box and reported success."""

    def test_an_unreadable_state_refuses_target_state_without_clicking(self):
        screen = lambda: [_n("w", None, "window", "Replace", FRAME), _n("c", "w", "pane", "Wrap around")]  # noqa: E731
        driver = TreeDriver(screen)
        status, reply = _run(_desktop(driver, "windows"), "element.toggle",
                             {"selector": {"name": "Wrap around"}, "target_state": True})
        self.assertEqual(status, 422, reply)
        self.assertEqual(reply["error"]["details"]["reason"], "state_unreadable")
        self.assertFalse([c for c, _ in driver.calls if c == "pointer.click"])

    def test_a_control_that_ends_in_the_wrong_state_is_409(self):
        screen = lambda: [_n("w", None, "window", "Replace", FRAME),  # noqa: E731
                          _n("c", "w", "checkbox", "Wrap around", properties={"checkable": True, "checked": False})]
        status, reply = _run(_desktop(TreeDriver(screen), "windows"), "element.toggle",
                             {"selector": {"name": "Wrap around"}, "target_state": True})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "state_mismatch")


class SetValueVerificationTest(unittest.TestCase):
    """Windows D6: element.set_value answered applied: true while the combo kept showing 10."""

    def driver(self, *, takes_value):
        state = {"value": "10"}

        def screen():
            return [_n("w", None, "window", "Style Configurator", FRAME),
                    _n("f", "w", "combobox", "Font size", value=state["value"],
                       properties={"editable": True})]

        def on_command(command, params):
            if command == "text.insert" and takes_value:
                state["value"] = params["text"]
        return TreeDriver(screen, on_command)

    def test_a_value_that_did_not_change_is_not_applied(self):
        status, reply = _run(_desktop(self.driver(takes_value=False), "windows"), "element.set_value",
                             {"selector": {"name": "Font size"}, "value": "11"})
        self.assertEqual(status, 200, reply)
        self.assertFalse(reply["result"]["applied"])
        self.assertEqual(reply["result"]["value_verification"], "unchanged")

    def test_a_value_that_shows_is_verified(self):
        status, reply = _run(_desktop(self.driver(takes_value=True), "windows"), "element.set_value",
                             {"selector": {"name": "Font size"}, "value": "11"})
        self.assertEqual(status, 200, reply)
        self.assertTrue(reply["result"]["applied"])
        self.assertEqual(reply["result"]["value_verification"], "verified")


class DesktopAlertDetectionTest(unittest.TestCase):
    """macOS D10 and Windows D7: a Settings window was a dialog; a modal message box was missed."""

    def test_a_floating_desktop_window_is_not_a_dialog(self):
        screen = lambda: [_n("w", None, "window", "General", {"x": 200, "y": 100, "width": 600, "height": 450}),  # noqa: E731
                          _n("t", "w", "statictext", "On startup:"), _n("b", "w", "button", "Help")]
        status, reply = _run(_desktop(TreeDriver(screen)), "alert.present", {})
        self.assertEqual(status, 200, reply)
        self.assertFalse(reply["result"]["present"])

    def test_a_modal_window_is_an_alert_with_its_buttons(self):
        box = {"x": 392, "y": 343, "width": 300, "height": 140}

        def screen():
            return [
                _n("w", None, "window", "Save", box, properties={"modal": True}),
                _n("t", "w", "text", "Save file?", {"x": 411, "y": 397, "width": 243, "height": 15}),
                *[_n(f"b{i}", "w", "button", name, {"x": 427 + 85 * i, "y": 442, "width": 75, "height": 23})
                  for i, name in enumerate(("Yes", "No", "Cancel"))],
            ]
        status, reply = _run(_desktop(TreeDriver(screen), "windows"), "alert.present", {})
        self.assertEqual(status, 200, reply)
        info = reply["result"]
        self.assertTrue(info["present"])
        self.assertEqual([b["label"] for b in info["buttons"]], ["Yes", "No", "Cancel"])
        self.assertIn("Save file?", (info.get("title") or "") + (info.get("message") or ""))


class CompactPreorderTest(unittest.TestCase):
    """macOS D8: a breadth-first tree printed children under the wrong parent in the compact text."""

    def test_children_follow_their_parent(self):
        from snapshot_engine import build_compact_snapshot

        nodes = [
            _n("0", None, "window", "document.txt", FRAME),
            _n("0.0", "0", "toolbar", "Tools"),
            _n("0.1", "0", "group", "Editor"),
            _n("0.0.0", "0.0", "button", "Inspector"),
            _n("0.1.0", "0.1", "textbox", "Text", properties={"editable": True}),
        ]
        text = build_compact_snapshot({"snapshot_id": "s", "nodes": nodes}, viewport=(1024, 768))["text"]
        lines = [line for line in text.splitlines() if not line.startswith("#")]
        order = [line.strip().split('"')[1] for line in lines]
        self.assertEqual(order, ["document.txt", "Tools", "Inspector", "Editor", "Text"])
        self.assertTrue(lines[2].startswith("  "), lines)


class DesktopControlRefsTest(unittest.TestCase):
    """Consumer check: macOS menu bar items and popup buttons were listed in the compact tree without @eN refs."""

    def test_native_desktop_control_roles_get_refs(self):
        from snapshot_engine import _is_interactive

        for role in ("menubaritem", "popupbutton", "radiobutton", "tabitem", "splitbutton", "menubutton"):
            self.assertTrue(_is_interactive({"role": role}), role)
        self.assertFalse(_is_interactive({"role": "menubar"}))


class ClientErrorSummaryTest(unittest.TestCase):
    """macOS D7: the SDK raised `HTTP 400 (invalid_arguments)` and hid why."""

    def test_the_field_and_reason_are_named_and_the_message_is_kept(self):
        import agent

        payload = {"ok": False, "error": {"code": "invalid_arguments",
                                          "message": "Provide both id and snapshot_id when targeting by reference.",
                                          "details": {"field": "params.id", "reason": "incomplete_reference"}}}
        self.assertEqual(agent._error_summary(400, "invalid_arguments", payload),
                         "HTTP 400 (invalid_arguments: params.id incomplete_reference)")
        err = agent.ClientError("x", 400, payload)
        self.assertEqual(err.message, payload["error"]["message"])

    def test_free_text_details_stay_out_of_the_summary(self):
        import agent

        payload = {"error": {"code": "text_mismatch", "details": {"field": "my secret value", "reason": "different"}}}
        self.assertEqual(agent._error_summary(409, "text_mismatch", payload), "HTTP 409 (text_mismatch: different)")


class FakeDesktopWindows:
    def __init__(self, windows, foreground=(None, None), names=None):
        self.listing, self.fg, self.names = windows, foreground, names or {}

    def windows(self):
        return [dict(w) for w in self.listing]

    def foreground(self):
        return self.fg

    def process_name(self, pid):
        return self.names.get(pid, "")

    def window_action(self, command, params):
        if command == "windows.close" and getattr(self, "closes", False):
            self.listing = [w for w in self.listing if w["id"] != params["id"]]
        return {}


def _windows_driver(fake):
    from desktop_driver import DesktopDriver

    drv = object.__new__(DesktopDriver)
    drv.win, drv.ax = fake, None
    drv.target, drv.x11_clipboard, drv.x11_windows, drv.x11_tree, drv.jab = "windows", False, False, False, None
    return drv


class UiWindowsTest(unittest.TestCase):
    """macOS D2 / Windows D8: owner_app was the pid and the last window listed was the active one."""

    LISTING = [
        {"id": "0x140074", "title": "document.txt - Notepad++", "process_id": 2172},
        {"id": "0x200a0", "title": "Save", "process_id": 2172, "modal": True, "owner_id": "0x140074"},
        {"id": "0x100b4", "title": "Program Manager", "process_id": 3240},
    ]

    def test_only_the_foreground_window_is_active_and_apps_are_named(self):
        drv = _windows_driver(FakeDesktopWindows(self.LISTING, ("0x200a0", 2172),
                                                 {2172: "notepad++", 3240: "explorer"}))
        wins = drv.execute("ui.windows", {})["windows"]
        self.assertEqual([w["active"] for w in wins], [False, True, False])
        self.assertEqual([w["owner_app"] for w in wins], ["notepad++", "notepad++", "explorer"])
        self.assertEqual(wins[1]["modal"], True)
        self.assertEqual(drv.execute("ui.active_window", {})["window"]["title"], "Save")
        app = drv.execute("ui.active_application", {})
        self.assertEqual((app["owner_app"], app["pid"], app["window_id"]), ("notepad++", 2172, "0x200a0"))

    def test_an_unknown_foreground_marks_no_window(self):
        drv = _windows_driver(FakeDesktopWindows(self.LISTING))
        self.assertIsNone(drv.execute("ui.active_window", {})["window"])

    def test_x11_ids_compare_without_padding(self):
        from desktop_driver import _same_window_id

        self.assertTrue(_same_window_id("0x01a00004", "0x1a00004"))
        self.assertFalse(_same_window_id("mac:1:a", "mac:1:b"))


class LinuxWindowsTest(unittest.TestCase):
    """Consumer check: the Linux session has no xprop, so no window was ever active, and Tk windows had no app."""

    LISTING = (
        "0x00400025  0 0      62   100  560  350  desktop.Desktop  runner Live UI test fixture\n"
        "0x00a00003  0 4242   0    0    800  600  notepadnext.NotepadNext  runner Untitled - NotepadNext\n"
    )

    def _linux_driver(self, outputs):
        from desktop_driver import DesktopDriver

        drv = object.__new__(DesktopDriver)
        drv.win = drv.ax = None
        drv.target, drv.x11_clipboard, drv.x11_windows, drv.x11_tree, drv.jab = "linux", False, True, False, None
        calls = []

        def fake(*args, **_kwargs):
            calls.append(args)
            return outputs[args[0]]

        return drv, calls, fake

    def test_active_window_comes_from_xdotool_and_tk_apps_are_named_by_wm_class(self):
        drv, calls, fake = self._linux_driver({"wmctrl": self.LISTING.encode(), "xdotool": b"4194341\n"})
        with patch("desktop_driver.os_command", side_effect=fake), \
                patch.object(type(drv), "_process_name", lambda _self, pid: "NotepadNext" if pid == 4242 else ""):
            wins = drv.execute("ui.windows", {})["windows"]
            active = drv.execute("ui.active_window", {})["window"]
        self.assertIn(("wmctrl", "-lpGx"), calls)
        self.assertIn(("xdotool", "getactivewindow"), calls)
        self.assertNotIn("xprop", [call[0] for call in calls])
        self.assertEqual([w["active"] for w in wins], [True, False])
        self.assertEqual([w["owner_app"] for w in wins], ["Desktop", "NotepadNext"])
        self.assertEqual(wins[0]["pid"], 0)
        self.assertEqual(active["title"], "Live UI test fixture")


class WindowsCloseTest(unittest.TestCase):
    """macOS D11: windows.close answered {} while a sheet kept the window open."""

    def test_a_window_that_stays_open_is_reported(self):
        fake = FakeDesktopWindows([{"id": "0x1", "title": "Untitled", "process_id": 9, "blocked": True}])
        drv = _windows_driver(fake)
        drv.WINDOW_CLOSE_WAIT_S = 0
        with patch("desktop_driver.time.sleep"):
            result = drv.execute("windows.close", {"id": "0x1"})
        self.assertEqual((result["closed"], result["reason"], result["blocked"]), (False, "still_open", True))

    def test_a_closed_window_is_confirmed(self):
        fake = FakeDesktopWindows([{"id": "0x1", "title": "Untitled", "process_id": 9}])
        fake.closes = True
        with patch("desktop_driver.time.sleep"):
            result = _windows_driver(fake).execute("windows.close", {"id": "0x1"})
        self.assertEqual(result, {"closed": True, "window_id": "0x1"})


class FakeAXElement:
    def __init__(self, role, title="", children=(), selected=False, bounds=None):
        self.attrs = {"AXRole": role, "AXTitle": title, "AXChildren": list(children), "AXSelected": selected}
        self.bounds = bounds or {"x": 0, "y": 0, "width": 40, "height": 22}


class MacMenuBarTest(unittest.TestCase):
    """macOS D1: the menu bar was never in the tree, so no menu item could be found."""

    def tree(self, file_open):
        from contextlib import nullcontext
        from desktop_driver import MacAccessibility

        items = [FakeAXElement("AXMenuItem", t) for t in ("New", "Open…", "Save")]
        file_menu = FakeAXElement("AXMenu", "", items)
        format_menu = FakeAXElement("AXMenu", "", [FakeAXElement("AXMenuItem", "Line Endings")])
        menubar = FakeAXElement("AXMenuBar", "", [
            FakeAXElement("AXMenuBarItem", "File", [file_menu], selected=file_open),
            FakeAXElement("AXMenuBarItem", "Format", [format_menu]),
        ])
        window = FakeAXElement("AXWindow", "document.txt", [FakeAXElement("AXButton", "Inspector")],
                               bounds={"x": 0, "y": 30, "width": 800, "height": 600})
        app = FakeAXElement("AXApplication", "CotEditor")
        app.attrs.update({"AXFocusedWindow": window, "AXMenuBar": menubar})

        ax = object.__new__(MacAccessibility)
        ax.objc = Mock(autorelease_pool=nullcontext)
        ax.appkit = Mock()
        ax.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_.return_value = None
        ax.known_windows = {}
        ax._frontmost_readings = lambda: {"pid": 42, "name": "CotEditor"}
        ax.app = lambda pid: app
        ax.value = lambda el, name: el.attrs.get(name) if isinstance(el, FakeAXElement) else None
        ax.string = lambda el, name, limit: str(el.attrs.get(name) or "")[:limit]
        ax.bounds = lambda el: el.bounds
        ax._iter_children = lambda el, role: el.attrs.get("AXChildren") or []
        ax._element_seen = lambda el, seen: seen.setdefault(id(el), el) is not el
        return ax.tree(limit=100)

    def test_the_menu_bar_follows_the_window_with_closed_menus_collapsed(self):
        nodes = self.tree(file_open=False)["nodes"]
        roles = [(n["role"], n["name"]) for n in nodes]
        self.assertEqual(roles[:2], [("window", "document.txt"), ("button", "Inspector")])
        self.assertIn(("menubaritem", "File"), roles)
        self.assertNotIn(("menuitem", "New"), roles)

    def test_an_open_menu_lists_its_items(self):
        nodes = self.tree(file_open=True)["nodes"]
        names = [n["name"] for n in nodes if n["role"] == "menuitem"]
        self.assertEqual(names, ["New", "Open…", "Save"])


class WindowsTreeScriptTest(unittest.TestCase):
    """Windows D3/D5/D7/D9/D10: Win32 controls were bare panes with no state, menus and rows were missing."""

    def test_both_tree_scripts_share_the_msaa_core(self):
        import desktop_driver

        for script in (desktop_driver.WINDOWS_TREE, desktop_driver.WINDOWS_TREE_SERVER):
            self.assertIn("UitaMsaa", script)
            self.assertIn("TogglePattern", script)
            self.assertIn("IsModal", script)
            self.assertIn("'#32768'", script)
            self.assertIn("Get-UitaTree", script)

    def test_any_pane_with_a_window_handle_is_described_by_msaa(self):
        import desktop_driver

        # Save As "File name:" and "Save as type:" were panes whose framework is not Win32.
        self.assertIn("if ($msaa -and $hwnd -ne 0 -and $role -eq 'pane') {", desktop_driver.WINDOWS_TREE_CORE)
        self.assertNotIn("FrameworkId -eq 'Win32' -and $role -eq 'pane'", desktop_driver.WINDOWS_TREE_CORE)

    def test_task_dialog_buttons_are_buttons(self):
        import desktop_driver

        # Notepad's save prompt buttons are named, focusable leaf panes with no pattern.
        core = desktop_driver.WINDOWS_TREE_CORE
        self.assertIn("InvokePattern", core)
        self.assertIn("$current.IsKeyboardFocusable -and $bounds -and $bounds.height -le 48 -and -not $walker.GetFirstChild($element)", core)
        self.assertIn("$node.role = 'button'", core)


if __name__ == "__main__":
    unittest.main()
