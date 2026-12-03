"""Regression tests for GitHub Issues #68 and #69 (v5.0.0)."""

import io
import sys
import time
import types
import unittest
from unittest import mock

import app_processes
import automation
import desktop_driver


class _FakeSession:
    def __init__(self, target="linux", size=(1280, 720)):
        self.target = target
        self.size = size
        self.live = True
        self.stopped = False
        self.deadline = time.monotonic() + 300.0
        self.timeout_seconds = 300.0
        self.metadata = {}

    def is_live(self):
        return self.live

    def capture(self):
        return b""


class _FakeAtspiState:
    def __init__(self, flags):
        self._flags = set(flags)

    def contains(self, flag):
        return flag in self._flags


class _FakeRect:
    def __init__(self, x, y, width, height):
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _FakeAtspiAction:
    def __init__(self, actions, do_result=True):
        self._actions = list(actions)
        self.nActions = len(self._actions)
        self.called = []
        self._do_result = do_result

    def getName(self, idx):
        return self._actions[idx]

    def doAction(self, idx):
        self.called.append((idx, self._actions[idx]))
        return self._do_result


class _FakeAtspiComponent:
    def __init__(self, rect=None, grab_result=True, raise_grab=False):
        self._rect = rect
        self._grab_result = grab_result
        self._raise_grab = raise_grab
        self.grab_calls = 0

    def getExtents(self, _coord_type):
        if self._rect is None:
            raise RuntimeError("no extents")
        return self._rect

    def grabFocus(self):
        self.grab_calls += 1
        if self._raise_grab:
            raise RuntimeError("grabFocus unsupported")
        return self._grab_result


class _FakeAtspiText:
    def __init__(self, text):
        self._text = text
        self.characterCount = len(text)

    def getText(self, start, end):
        return self._text[start:end]


class _FakeAtspiNode:
    def __init__(
        self,
        *,
        name="",
        role=1,
        role_name="push button",
        states=(),
        actions=(),
        rect=None,
        text="",
        children=(),
        grab_result=True,
        raise_grab=False,
        do_action_result=True,
        toolkit_name="",
    ):
        self.name = name
        self._role = role
        self._role_name = role_name
        self._state = _FakeAtspiState(states)
        self._action = _FakeAtspiAction(actions, do_result=do_action_result) if actions is not None else None
        self._comp = _FakeAtspiComponent(rect=rect, grab_result=grab_result, raise_grab=raise_grab)
        self._text = _FakeAtspiText(text)
        self._children = list(children)
        self.childCount = len(self._children)
        self.toolkitName = toolkit_name

    def __getitem__(self, idx):
        return self._children[idx]

    def __iter__(self):
        return iter(self._children)

    def getState(self):
        return self._state

    def getRole(self):
        return self._role

    def getRoleName(self):
        return self._role_name

    def queryAction(self):
        if self._action is None:
            raise NotImplementedError("no action")
        return self._action

    def queryComponent(self):
        return self._comp

    def queryText(self):
        return self._text


class _FakeAutomationDriver:
    def __init__(
        self,
        nodes,
        *,
        semantic_focus_ok=False,
        semantic_click_ok=False,
        paste_consumed=False,
        bullet_after_polls=None,
        fail_insert=False,
    ):
        self._nodes = nodes
        self._semantic_focus_ok = semantic_focus_ok
        self._semantic_click_ok = semantic_click_ok
        self._paste_consumed = paste_consumed
        self._bullet_after_polls = bullet_after_polls
        self._fail_insert = fail_insert
        self._snapshot_calls = 0
        self.events = []
        self.clipboard = ""
        self.clipboard_writes = []
        self.last_insert_params = None

    def capabilities(self):
        return [
            "pointer.click",
            "pointer.move",
            "keyboard.press",
            "text.insert",
            "text.replace",
            "text.clear",
            "clipboard.get",
            "clipboard.set",
            "tree.snapshot",
        ]

    def try_semantic_focus(self, node, snapshot=None, *, force=False):
        self.events.append(("try_semantic_focus", node["id"], force))
        if self._semantic_focus_ok:
            return {"ok": True, "method": "linux_atspi_action", "action": "focus", "node_id": node["id"]}
        return None

    def try_semantic_click(self, node, snapshot=None, *, force=False):
        self.events.append(("try_semantic_click", node["id"], force))
        if self._semantic_click_ok:
            return {"ok": True, "method": "linux_atspi_action", "action": "click", "node_id": node["id"]}
        return None

    def execute(self, command, params):
        self.events.append((command, dict(params)))
        if command == "tree.snapshot":
            self._snapshot_calls += 1
            nodes = []
            for n in self._nodes:
                copy_n = dict(n)
                copy_n["properties"] = dict(n.get("properties") or {})
                if (
                    self._bullet_after_polls is not None
                    and copy_n["properties"].get("password")
                    and self._snapshot_calls >= self._bullet_after_polls
                ):
                    copy_n["text"] = "••••••"
                nodes.append(copy_n)
            return {"nodes": nodes, "truncated": False}
        if command == "pointer.click":
            return {}
        if command in ("text.insert", "text.replace", "text.clear"):
            self.last_insert_params = dict(params)
            if self._fail_insert:
                raise RuntimeError("synthetic paste error")
            if params.get("text"):
                self.clipboard = params["text"]
                self.clipboard_writes.append((time.monotonic(), params["text"]))
            return {"_paste_consumed": self._paste_consumed} if params.get("_sensitive") else {}
        if command == "clipboard.set":
            self.clipboard = params["text"]
            self.clipboard_writes.append((time.monotonic(), params["text"]))
            return {}
        if command == "clipboard.get":
            return {"text": self.clipboard}
        return {}


class TestIssue68LinuxJ2SEAccessBridge(unittest.TestCase):
    def test_j2se_access_bridge_toolkit_triggers_semantic_click_and_focus(self):
        node = {
            "id": "atspi:0.0.1",
            "role": "push button",
            "name": "Submit",
            "bounds": {"x": 200, "y": 200, "width": 100, "height": 32},
            "actions": ["click"],
            "native": {"toolkit": "J2SE-access-bridge", "atspi_actions": ["click"]},
        }
        self.assertTrue(desktop_driver.DesktopDriver._should_use_linux_atspi_action_click(node))
        self.assertTrue(desktop_driver.DesktopDriver._should_use_linux_atspi_focus(node))

    def test_root_frame_none_bounds_uses_viewport_for_shifted_child(self):
        snapshot = {
            "viewport": [1280, 720],
            "nodes": [
                {"id": "atspi:0", "parent_id": None, "role": "frame", "bounds": None},
                {
                    "id": "atspi:0.1",
                    "parent_id": "atspi:0",
                    "role": "push button",
                    "bounds": {"x": 1450, "y": 900, "width": 80, "height": 30},
                    "actions": ["click"],
                    "native": {"toolkit": "unknown-toolkit", "atspi_actions": ["click"]},
                },
            ],
        }
        child = snapshot["nodes"][1]
        self.assertTrue(desktop_driver.DesktopDriver._should_use_linux_atspi_action_click(child, snapshot))
        self.assertTrue(desktop_driver.DesktopDriver._should_use_linux_atspi_focus(child, snapshot))

        # Also works when snapshot has no viewport but driver viewport is supplied directly.
        snap_no_vp = {"nodes": snapshot["nodes"]}
        self.assertTrue(
            desktop_driver.DesktopDriver._should_use_linux_atspi_action_click(child, snap_no_vp, viewport=(1280, 720))
        )

    def test_normal_onscreen_gtk_node_does_not_force_semantic_focus_or_click(self):
        snapshot = {
            "viewport": [1280, 720],
            "nodes": [
                {"id": "atspi:0", "parent_id": None, "role": "frame", "bounds": {"x": 0, "y": 0, "width": 800, "height": 600}},
                {
                    "id": "atspi:0.1",
                    "parent_id": "atspi:0",
                    "role": "text",
                    "bounds": {"x": 100, "y": 100, "width": 200, "height": 30},
                    "actions": ["click"],
                    "native": {"toolkit": "gtk", "atspi_actions": ["click"]},
                },
            ],
        }
        child = snapshot["nodes"][1]
        self.assertFalse(desktop_driver.DesktopDriver._should_use_linux_atspi_action_click(child, snapshot))
        self.assertFalse(desktop_driver.DesktopDriver._should_use_linux_atspi_focus(child, snapshot))

    def test_linux_tree_collects_actions_for_password_text_while_redacting_secret(self):
        fake_pyatspi = types.SimpleNamespace(
            STATE_SHOWING="showing",
            STATE_ACTIVE="active",
            STATE_ENABLED="enabled",
            STATE_FOCUSED="focused",
            STATE_SELECTED="selected",
            STATE_CHECKED="checked",
            STATE_EDITABLE="editable",
            ROLE_PASSWORD_TEXT=42,
            DESKTOP_COORDS=0,
        )
        secret_child = _FakeAtspiNode(name="should-not-descend", role=99, role_name="label", states=("showing",))
        pw_node = _FakeAtspiNode(
            name="SuperSecretLabel",
            role=42,
            role_name="password text",
            states=("showing", "enabled", "editable"),
            actions=["click", "activate"],
            rect=_FakeRect(1400, 800, 120, 28),
            text="s3cr3t!",
            children=[secret_child],
        )
        root_win = _FakeAtspiNode(
            name="Swing Demo",
            role=10,
            role_name="frame",
            states=("showing", "active", "enabled"),
            actions=[],
            rect=None,
            children=[pw_node],
        )
        app = _FakeAtspiNode(name="java", children=[root_win], toolkit_name="J2SE-access-bridge")
        fake_pyatspi.Registry = types.SimpleNamespace(getDesktop=lambda _idx: [app])

        with mock.patch.dict(sys.modules, {"pyatspi": fake_pyatspi}):
            tree = desktop_driver.linux_tree(limit=50)

        self.assertEqual(len(tree["nodes"]), 2, "must not descend into password children")
        pw = tree["nodes"][1]
        self.assertEqual(pw["role"], "password text")
        self.assertEqual(pw["name"], "")
        self.assertEqual(pw["text"], "")
        self.assertTrue(pw["properties"]["password"])
        self.assertEqual(pw["actions"], ["click", "activate"])
        self.assertEqual(pw["native"]["atspi_actions"], ["click", "activate"])
        self.assertEqual(pw["native"]["toolkit"], "J2SE-access-bridge")

    def test_linux_atspi_perform_action_focus_prefers_grab_focus_then_falls_back(self):
        node_with_grab = _FakeAtspiNode(actions=["click"], grab_result=True)
        res = desktop_driver._linux_atspi_perform_action(node_with_grab, "focus")
        self.assertEqual(res, {"ok": True, "action": "focus"})
        self.assertEqual(node_with_grab._comp.grab_calls, 1)
        self.assertEqual(node_with_grab._action.called, [])

        node_fallback = _FakeAtspiNode(actions=["click"], grab_result=False)
        res2 = desktop_driver._linux_atspi_perform_action(node_fallback, "focus")
        self.assertEqual(res2, {"ok": True, "action": "click"})
        self.assertEqual(node_fallback._comp.grab_calls, 1)
        self.assertEqual(node_fallback._action.called, [(0, "click")])

    def test_desktop_apps_forwards_try_semantic_focus(self):
        inner = mock.Mock()
        inner.try_semantic_focus.return_value = {"ok": True, "method": "linux_atspi_action", "action": "focus"}
        wrapper = app_processes.DesktopApps(inner, "{}")
        res = wrapper.try_semantic_focus({"id": "atspi:0.1"}, {"nodes": []}, force=True)
        self.assertEqual(res["action"], "focus")
        inner.try_semantic_focus.assert_called_once_with({"id": "atspi:0.1"}, {"nodes": []}, force=True)

    def test_automation_focus_set_value_and_scoped_text_use_semantic_focus_for_offscreen_jaw(self):
        nodes = [
            {"id": "atspi:0", "parent_id": None, "role": "frame", "name": "Demo", "visible": True, "enabled": True, "bounds": None},
            {
                "id": "atspi:0.1",
                "parent_id": "atspi:0",
                "role": "text",
                "name": "Username",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 1500, "y": 900, "width": 200, "height": 30},
                "actions": ["click"],
                "properties": {"editable": True, "focused": True, "password": False},
                "native": {"toolkit": "J2SE-access-bridge", "atspi_actions": ["click"]},
            },
        ]
        driver = _FakeAutomationDriver(nodes, semantic_focus_ok=True)
        auto = automation.Automation(_FakeSession(), driver)

        res_focus = auto.focus_element({"selector": {"name": "Username"}})
        self.assertEqual(res_focus["method"], "linux_atspi_action")
        self.assertNotIn("pointer.click", [ev[0] for ev in driver.events])

        driver.events.clear()
        res_set = auto.set_element_value({"selector": {"name": "Username"}, "value": "alice"})
        self.assertTrue(res_set["applied"])
        self.assertNotIn("pointer.click", [ev[0] for ev in driver.events])
        self.assertEqual(driver.last_insert_params["text"], "alice")

        driver.events.clear()
        auto._scoped_text("text.insert", {"selector": {"name": "Username"}, "text": "bob"})
        self.assertNotIn("pointer.click", [ev[0] for ev in driver.events])
        self.assertEqual(driver.last_insert_params["text"], "bob")


class TestIssue69PasswordClipboardClearRace(unittest.TestCase):
    def test_linux_x11_paste_once_uses_xclip_loops_1_and_confirms_consumption(self):
        driver = desktop_driver.DesktopDriver.__new__(desktop_driver.DesktopDriver)
        driver.target = "linux"
        driver.win = None
        driver.ax = None
        driver.x11_clipboard = True
        driver.press = mock.Mock()

        fake_proc = mock.Mock()
        fake_proc.stdin = io.BytesIO()
        fake_proc.wait.return_value = 0
        fake_proc.poll.return_value = 0

        with mock.patch("desktop_driver.subprocess.Popen", return_value=fake_proc) as popen_mock:
            res = driver.insert("top-secret", False, sensitive=True)

        self.assertEqual(res, {"_paste_consumed": True})
        popen_args = popen_mock.call_args[0][0]
        self.assertEqual(
            popen_args,
            ["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING", "-loops", "1"],
        )
        driver.press.assert_called_once_with(["ctrl", "v"])

    def test_linux_x11_paste_once_terminates_xclip_on_timeout(self):
        driver = desktop_driver.DesktopDriver.__new__(desktop_driver.DesktopDriver)
        driver.target = "linux"
        driver.win = None
        driver.ax = None
        driver.x11_clipboard = True
        driver.press = mock.Mock()

        fake_proc = mock.Mock()
        fake_proc.stdin = io.BytesIO()
        fake_proc.wait.side_effect = [desktop_driver.subprocess.TimeoutExpired("xclip", 0.6), 0]
        fake_proc.poll.return_value = None

        with mock.patch("desktop_driver.subprocess.Popen", return_value=fake_proc):
            res = driver.insert("top-secret", False, sensitive=True)

        self.assertEqual(res, {"_paste_consumed": False})
        fake_proc.terminate.assert_called_once()

    def test_scoped_text_password_paste_consumed_clears_immediately_and_strips_internal_key(self):
        nodes = [
            {
                "id": "atspi:0.2",
                "parent_id": None,
                "role": "password text",
                "name": "",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 50, "y": 50, "width": 200, "height": 30},
                "properties": {"editable": True, "password": True, "focused": True},
            }
        ]
        driver = _FakeAutomationDriver(nodes, paste_consumed=True)
        auto = automation.Automation(_FakeSession(), driver)

        t0 = time.monotonic()
        res = auto._scoped_text("text.insert", {"selector": {"role": "password text"}, "text": "hunter2"})
        elapsed = time.monotonic() - t0

        self.assertNotIn("_paste_consumed", res)
        self.assertTrue(driver.last_insert_params.get("_sensitive"))
        self.assertEqual(driver.clipboard, "")
        # Should not sleep the 250ms fallback floor because paste_consumed=True (only the 180ms focus settle).
        self.assertLess(elapsed, 0.32)

    def test_scoped_text_password_redacted_tree_waits_delivery_floor_before_wipe(self):
        nodes = [
            {
                "id": "atspi:0.2",
                "parent_id": None,
                "role": "password text",
                "name": "",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 50, "y": 50, "width": 200, "height": 30},
                "properties": {"editable": True, "password": True, "focused": True},
            }
        ]
        driver = _FakeAutomationDriver(nodes, paste_consumed=False)
        auto = automation.Automation(_FakeSession(), driver)

        auto._scoped_text("text.insert", {"selector": {"role": "password text"}, "text": "hunter2"})

        self.assertEqual(driver.clipboard, "")
        self.assertGreaterEqual(len(driver.clipboard_writes), 2)
        t_write, written = driver.clipboard_writes[0]
        t_clear, cleared = driver.clipboard_writes[-1]
        self.assertEqual(written, "hunter2")
        self.assertEqual(cleared, "")
        # Must NOT wipe immediately at 0ms when paste was not acknowledged.
        self.assertGreaterEqual(t_clear - t_write, 0.22)

    def test_scoped_text_password_exits_early_when_masked_bullets_appear(self):
        nodes = [
            {
                "id": "uia:pw",
                "parent_id": None,
                "role": "password text",
                "name": "Password",
                "text": "",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 50, "y": 50, "width": 200, "height": 30},
                "properties": {"editable": True, "password": True, "focused": True},
            }
        ]
        # Snapshot 1 resolves target; snapshot 2 (first poll at ~40ms) already shows bullets.
        driver = _FakeAutomationDriver(nodes, paste_consumed=False, bullet_after_polls=2)
        auto = automation.Automation(_FakeSession(target="windows"), driver)

        auto._scoped_text("text.insert", {"selector": {"role": "password text"}, "text": "hunter2"})

        self.assertEqual(driver.clipboard, "")
        t_write, _ = driver.clipboard_writes[0]
        t_clear, _ = driver.clipboard_writes[-1]
        self.assertLess(t_clear - t_write, 0.20, "should stop polling immediately once bullets appear")

    def test_password_clipboard_wipe_is_fail_closed_on_exception(self):
        nodes = [
            {
                "id": "atspi:0.2",
                "parent_id": None,
                "role": "password text",
                "name": "",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 50, "y": 50, "width": 200, "height": 30},
                "properties": {"editable": True, "password": True, "focused": True},
            }
        ]
        driver = _FakeAutomationDriver(nodes, fail_insert=True)
        driver.clipboard = "stale-secret"
        auto = automation.Automation(_FakeSession(), driver)

        with self.assertRaises(RuntimeError):
            auto._scoped_text("text.insert", {"selector": {"role": "password text"}, "text": "hunter2"})

        self.assertEqual(driver.clipboard, "", "clipboard must be wiped even if text.insert fails")


if __name__ == "__main__":
    unittest.main()
