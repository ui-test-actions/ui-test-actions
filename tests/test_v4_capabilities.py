"""Comprehensive unit, contract, semantics, lifecycle, and fault-injection tests for L1-L18."""

import hashlib
from http.client import HTTPConnection
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from agent import Client, ClientError
from contract import COMMANDS, CommandError, validate_operation
from ios_axe import AxeSimulator, source_tree
from mobile_driver import MobileDriver, parse_android_tree, parse_android_windows
from semantics import (
    evaluate_node_expectation,
    match_node,
    normalize_android_role,
    normalize_ios_role,
    parse_numeric_value,
)
from session import Session
from ui_sdk import LiveUI
from webdriver_driver import parse_source


class RichFakeDriver:
    """Stateful fake driver exercising semantics, toggles, sliders, scrolling, modals, and lifecycle."""

    def __init__(self):
        self.wifi_on = False
        self.bluetooth_on = True
        self.slider_value = 0.5
        self.scroll_y = 0
        self.clicks = 0
        self.doubles = 0
        self.modal_open = False
        self.modal_type = "popover"
        self.modal_has_cancel = False
        self.orientation = "portrait"
        self.size = (402, 874)
        self.text = ""
        self.app_running = True
        self.app_foreground = True
        self.app_pid = 4242
        self.calls = []
        self.fail_next_with = None
        self.block_event = None
        self.started_event = None

    def capabilities(self):
        return [
            "tree.snapshot", "pointer.click", "pointer.double_tap", "pointer.long_press",
            "pointer.drag", "pointer.swipe", "pointer.scroll",
            "text.insert", "text.replace", "text.clear", "clipboard.set", "clipboard.get",
            "keyboard.press", "keyboard.visible", "keyboard.dismiss",
            "device.rotate", "device.orientation", "device.info", "device.configure",
            "ui.windows", "ui.target", "ui.active_window", "ui.active_application",
            "app.launch", "app.restart", "app.status", "app.background", "app.foreground",
            "app.terminate", "app.kill", "app.wait_ready",
        ]

    def _nodes(self):
        nodes = [
            {
                "id": "root", "parent_id": None, "role": "application", "native_role": "AXApplication",
                "name": "Showcase", "label": "Showcase", "text": "", "visible": True, "enabled": True,
                "bounds": {"x": 0, "y": 0, "width": self.size[0], "height": self.size[1]},
                "window_id": "win:0", "owner_app": "io.test.showcase", "properties": {}, "actions": [],
            },
            {
                "id": "scroller", "parent_id": "root", "role": "scrollarea", "native_role": "AXScrollArea",
                "name": "MainList", "label": "MainList", "text": "", "visible": True, "enabled": True,
                "bounds": {"x": 0, "y": 50, "width": self.size[0], "height": self.size[1] - 50},
                "window_id": "win:0", "owner_app": "io.test.showcase",
                "properties": {"scrollable": True}, "actions": ["scroll_forward", "scroll_backward"],
            },
            {
                "id": "wifi_row", "parent_id": "scroller", "role": "group", "native_role": "AXGroup",
                "name": "Wi-Fi Row", "label": "Wi-Fi", "text": "Wi-Fi", "visible": True, "enabled": True,
                "bounds": {"x": 16, "y": 100 - self.scroll_y, "width": 370, "height": 48},
                "window_id": "win:0", "properties": {}, "actions": [],
            },
            {
                "id": "wifi_switch", "parent_id": "wifi_row", "role": "switch", "native_role": "AXCheckBox",
                "name": "Wi-Fi", "label": "Wi-Fi", "text": "On" if self.wifi_on else "Off",
                "value": "1" if self.wifi_on else "0",
                "visible": True, "enabled": True,
                "bounds": {"x": 300, "y": 104 - self.scroll_y, "width": 60, "height": 40},
                "window_id": "win:0", "accessibility_id": "wifi_toggle", "resource_id": "wifi_toggle",
                "properties": {"checkable": True, "checked": self.wifi_on, "clickable": True},
                "actions": ["click", "toggle"],
            },
            {
                "id": "bt_switch", "parent_id": "scroller", "role": "switch", "native_role": "AXCheckBox",
                "name": "Bluetooth", "label": "Bluetooth", "text": "On" if self.bluetooth_on else "Off",
                "value": "1" if self.bluetooth_on else "0",
                "visible": True, "enabled": True,
                "bounds": {"x": 300, "y": 164 - self.scroll_y, "width": 60, "height": 40},
                "window_id": "win:0", "accessibility_id": "bt_toggle", "resource_id": "bt_toggle",
                "properties": {"checkable": True, "checked": self.bluetooth_on, "clickable": True},
                "actions": ["click", "toggle"],
            },
            {
                "id": "disabled_btn", "parent_id": "scroller", "role": "button", "native_role": "AXButton",
                "name": "Locked Action", "label": "Locked Action", "text": "Locked Action",
                "visible": True, "enabled": False,
                "bounds": {"x": 16, "y": 220 - self.scroll_y, "width": 160, "height": 44},
                "window_id": "win:0", "properties": {"clickable": True}, "actions": ["click"],
            },
            {
                "id": "slider", "parent_id": "scroller", "role": "slider", "native_role": "AXSlider",
                "name": "Brightness", "label": "Brightness", "text": f"{int(round(self.slider_value * 100))}%",
                "value": f"{int(round(self.slider_value * 100))}%", "numeric_value": self.slider_value,
                "visible": True, "enabled": True,
                "bounds": {"x": 20, "y": 290 - self.scroll_y, "width": 360, "height": 40},
                "window_id": "win:0", "accessibility_id": "brightness_slider",
                "properties": {"adjustable": True}, "actions": ["adjust", "increment", "decrement"],
            },
            {
                "id": "counter_btn", "parent_id": "scroller", "role": "button", "native_role": "AXButton",
                "name": "Increment", "label": "Increment", "text": f"Clicks: {self.clicks}, Double: {self.doubles}",
                "visible": True, "enabled": True,
                "bounds": {"x": 20, "y": 360 - self.scroll_y, "width": 200, "height": 44},
                "window_id": "win:0", "properties": {"clickable": True}, "actions": ["click"],
            },
            {
                "id": "deep_control", "parent_id": "scroller", "role": "switch", "native_role": "AXCheckBox",
                "name": "Allow swipe to hide", "label": "Allow swipe to hide", "text": "Allow swipe to hide",
                "visible": 0 <= (1400 - self.scroll_y) < self.size[1],
                "enabled": True,
                "bounds": ({"x": 20, "y": 1400 - self.scroll_y, "width": 260, "height": 44}
                           if 0 <= (1400 - self.scroll_y) < self.size[1] else None),
                "raw_bounds": {"x": 20, "y": 1400 - self.scroll_y, "width": 260, "height": 44},
                "window_id": "win:0", "properties": {"checkable": True, "checked": True, "clickable": True},
                "actions": ["click", "toggle"],
            },
        ]
        if self.modal_open:
            for n in nodes:
                if n["role"] != "application":
                    n["occluded"] = True
            nodes.append({
                "id": "popover", "parent_id": "root", "role": self.modal_type, "native_role": "AXPopover",
                "name": "Alert Dialog", "label": "Alert Dialog", "text": "", "visible": True, "enabled": True,
                "bounds": {"x": 60, "y": 300, "width": 280, "height": 220},
                "window_id": "win:modal", "properties": {"modal": True}, "actions": [], "occluded": False,
            })
            nodes.append({
                "id": "pop_ok", "parent_id": "popover", "role": "button", "native_role": "AXButton",
                "name": "Ok", "label": "Ok", "text": "Ok", "visible": True, "enabled": True,
                "bounds": {"x": 80, "y": 400, "width": 240, "height": 44},
                "window_id": "win:modal", "properties": {"clickable": True}, "actions": ["click"], "occluded": False,
            })
            if self.modal_has_cancel:
                nodes.append({
                    "id": "pop_cancel", "parent_id": "popover", "role": "button", "native_role": "AXButton",
                    "name": "Cancel", "label": "Cancel", "text": "Cancel", "visible": True, "enabled": True,
                    "bounds": {"x": 80, "y": 460, "width": 240, "height": 44},
                    "window_id": "win:modal", "properties": {"clickable": True}, "actions": ["click"], "occluded": False,
                })
        return nodes

    def execute(self, command, params):
        self.calls.append((command, params))
        if self.started_event:
            self.started_event.set()
        if self.block_event:
            self.block_event.wait(3)
        if self.fail_next_with is not None:
            err = self.fail_next_with
            self.fail_next_with = None
            raise err
        if command == "tree.snapshot":
            return {"nodes": self._nodes(), "truncated": False}
        if command == "pointer.click":
            x, y = params["x"], params["y"]
            if self.modal_open:
                # Outside popover tap dismisses it
                if not (60 <= x <= 340 and 300 <= y <= 520):
                    self.modal_open = False
                    return {}
                if 80 <= x <= 320 and 400 <= y <= 504:
                    self.modal_open = False
                    return {}
            if 300 <= x <= 360 and 100 <= y + self.scroll_y <= 150:
                self.wifi_on = not self.wifi_on
            elif 20 <= x <= 220 and 360 <= y + self.scroll_y <= 404:
                if params.get("count", 1) == 2:
                    self.doubles += 1
                else:
                    self.clicks += 1
            return {}
        if command == "pointer.double_tap":
            self.doubles += 1
            return {}
        if command == "pointer.drag":
            sy, ey = params["y"], params["end_y"]
            sx, ex = params["x"], params["end_x"]
            if 285 <= sy + self.scroll_y <= 335:
                # Slider horizontal drag
                ratio = max(0.0, min(1.0, (ex - 20) / 360.0))
                self.slider_value = round(ratio, 2)
            elif abs(ey - sy) > abs(ex - sx):
                self.scroll_y = max(0, min(1000, self.scroll_y + (sy - ey)))
            return {}
        if command in ("text.insert", "text.replace"):
            self.text = params["text"] if command == "text.replace" or params.get("replace") else (self.text + params["text"])
            return {}
        if command == "text.clear":
            self.text = ""
            return {"cleared": True}
        if command == "device.orientation":
            o = params["orientation"]
            self.orientation = o
            self.size = (874, 402) if "landscape" in o else (402, 874)
            return {"orientation": o, "viewport": list(self.size), "verified": True}
        if command == "device.rotate":
            self.orientation = "landscape" if self.orientation == "portrait" else "portrait"
            self.size = (874, 402) if self.orientation == "landscape" else (402, 874)
            return {"orientation": self.orientation, "viewport": list(self.size), "verified": True}
        if command == "device.info":
            return {"platform": "ios", "model": "iPhone 17 Pro", "form_factor_hardware": "simulator",
                    "viewport": {"width": self.size[0], "height": self.size[1]}, "orientation": self.orientation}
        if command == "app.status":
            return {"id": params["id"], "running": self.app_running, "pid": self.app_pid if self.app_running else None,
                    "foreground": self.app_foreground, "state": "foreground" if self.app_foreground else "background"}
        if command == "app.background":
            self.app_foreground = False
            return {"id": params["id"], "pid": self.app_pid, "state": "background", "backgrounded": True}
        if command == "app.foreground":
            self.app_foreground = True
            return {"id": params["id"], "ready": True, "pid": self.app_pid}
        if command == "app.kill":
            prev = self.app_pid
            self.app_running = False
            self.app_foreground = False
            return {"id": params["id"], "previous_pid": prev, "running": False, "terminated": True,
                    "mode": "background_kill" if params.get("preserve_state") else "force_stop"}
        if command in ("app.launch", "app.restart"):
            self.app_running = True
            self.app_foreground = True
            self.app_pid += 1
            return {"id": params["id"], "ready": True, "pid": self.app_pid}
        if command == "app.wait_ready":
            return {"id": params["id"], "ready": True, "pid": self.app_pid}
        return {}

    def capture(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", self.size, (10, 20, 30)).save(buf, "PNG")
        return buf.getvalue()


class SemanticsTests(unittest.TestCase):
    def test_ios_axe_semantics_roles_checked_slider_and_security(self):
        roots = [{
            "role": "AXApplication", "pid": 100, "frame": {"x": 0, "y": 0, "width": 402, "height": 874},
            "children": [
                {"role": "AXCheckBox", "subrole": "AXSwitch", "AXLabel": "Wi-Fi", "AXValue": "0",
                 "AXUniqueId": "wifi", "traits": ["Button", "Toggle"], "enabled": True,
                 "frame": {"x": 10, "y": 100, "width": 50, "height": 30}},
                {"role": "AXCheckBox", "AXLabel": "Accept Terms", "AXValue": "1",
                 "enabled": True, "frame": {"x": 10, "y": 150, "width": 30, "height": 30}},
                {"role": "AXSlider", "AXLabel": "Brightness", "AXValue": "50%", "traits": ["Adjustable"],
                 "enabled": True, "frame": {"x": 10, "y": 200, "width": 300, "height": 30}},
                {"role": "AXTextField", "subrole": "AXSecureTextField", "AXLabel": "Secret", "AXValue": "hunter2",
                 "frame": {"x": 10, "y": 260, "width": 200, "height": 40},
                 "children": [{"AXLabel": "leaked"}]},
            ],
        }]
        tree = source_tree(roots, (402, 874), pid_map={100: "io.test.app"})
        app, wifi, chk, slider, pw = tree["nodes"]
        self.assertEqual(wifi["role"], "switch")
        self.assertEqual(wifi["native_role"], "AXCheckBox")
        self.assertTrue(wifi["properties"]["checkable"])
        self.assertFalse(wifi["properties"]["checked"])
        self.assertEqual(wifi["owner_app"], "io.test.app")
        # Non-switch AXCheckBox stays checkbox (not indiscriminately mapped to switch)
        self.assertEqual(chk["role"], "checkbox")
        self.assertTrue(chk["properties"]["checked"])
        # Slider exposes numeric_value and adjustable
        self.assertEqual(slider["role"], "slider")
        self.assertTrue(slider["properties"]["adjustable"])
        self.assertAlmostEqual(slider["numeric_value"], 0.5)
        # Password strictly redacted
        self.assertTrue(pw["properties"]["password"])
        self.assertEqual((pw["name"], pw["label"], pw["text"]), ("", "", ""))
        self.assertNotIn("value", pw)
        self.assertNotIn("native", pw)
        self.assertEqual(len(tree["nodes"]), 5)  # child omitted

    def test_webdriver_xml_parses_full_android_and_ios_properties(self):
        android_xml = (
            '<hierarchy><android.widget.Switch package="io.test" text="Wi-Fi" content-desc="Wi-Fi" '
            'checkable="true" checked="false" clickable="true" enabled="true" displayed="true" '
            'bounds="[0,0][100,50]" resource-id="io.test:id/wifi"/></hierarchy>'
        )
        nodes = parse_source(android_xml, (1, 1))["nodes"]
        sw = nodes[1]
        self.assertEqual(sw["role"], "switch")
        self.assertTrue(sw["properties"]["checkable"])
        self.assertFalse(sw["properties"]["checked"])
        self.assertEqual(sw["label"], "Wi-Fi")
        self.assertEqual(sw["owner_app"], "io.test")

    def test_android_windows_parser_detects_system_pickers_and_dialogs(self):
        dumpsys = """
  mCurrentFocus=Window{abc1234 u0 com.google.android.documentsui/com.android.documentsui.files.FilesActivity}
  Window #0 Window{def5678 u0 StatusBar}:
    mViewVisibility=0x0 mHasSurface=true package=com.android.systemui ty=STATUS_BAR mFrame=[0,0][1080,100]
  Window #1 Window{abc1234 u0 com.google.android.documentsui/com.android.documentsui.files.FilesActivity}:
    mViewVisibility=0x0 mHasSurface=true package=com.google.android.documentsui ty=APPLICATION mFrame=[0,100][1080,2400]
  Window #2 Window{1112223 u0 io.test.app/MainActivity}:
    mViewVisibility=0x0 mHasSurface=true package=io.test.app ty=APPLICATION mFrame=[0,100][1080,2400]
"""
        wins = parse_android_windows(dumpsys)
        self.assertEqual(len(wins), 3)
        active = next(w for w in wins if w["active"])
        self.assertEqual(active["owner_app"], "com.google.android.documentsui")
        self.assertEqual(active["type"], "system_ui")


class LiveSessionV4Tests(unittest.TestCase):
    def setUp(self):
        self.token = "c" * 64
        digest = hashlib.sha256(self.token.encode()).hexdigest()
        self.driver = RichFakeDriver()
        self.server = Session(digest, self.driver, "ios", self.driver)
        self.server.size = (402, 874)
        self.server.deadline = time.monotonic() + 120
        self.server.max_deadline = time.monotonic() + 3600
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.close)
        self.token_file = os.path.join(self.tmp.name, "token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token)
        self.conn_file = os.path.join(self.tmp.name, "conn.json")
        with open(self.conn_file, "w", encoding="utf-8") as fh:
            json.dump({
                "url": f"http://127.0.0.1:{self.server.server_port}",
                "transport": "local",
                "session_id": self.server.id,
            }, fh)
        self.ui = LiveUI.open(self.conn_file, self.token_file)

    def close(self):
        try:
            if getattr(self, "ui", None) is not None:
                self.ui.close()
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.tmp.cleanup()

    def test_l3_l6_l7_switch_toggle_slider_adjust_disabled_and_scoped_assertions(self):
        # Select Wi-Fi by semantic checked:false, toggle, assert checked:true without Bluetooth interfering
        res = self.ui.toggle({"label": "Wi-Fi", "properties": {"checked": False}})
        self.assertTrue(res["result"]["before"] is False)
        self.assertTrue(res["result"]["after"] is True)
        self.assertTrue(res["result"]["changed"])
        # Element-scoped assertion on Bluetooth vs Wi-Fi
        self.assertTrue(self.ui.assert_element(
            {"label": "Wi-Fi", "role": "switch"}, expected={"checked": True, "enabled": True}
        )["ok"])
        # Disabled button cannot be clicked
        with self.assertRaises(ClientError) as ctx:
            self.ui.click({"label": "Locked Action"})
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.code, "element_not_actionable")
        # Slider adjust from 0.5 -> 0.8 and numeric_value assertion
        adj = self.ui.adjust({"role": "slider", "label": "Brightness"}, value=0.8)
        self.assertGreaterEqual(adj["result"]["after_value"], 0.75)
        self.assertTrue(self.ui.assert_element(
            {"role": "slider", "label": "Brightness"}, expected={"min_value": 0.75, "max_value": 0.9}
        )["ok"])
        # Ambiguous selector refuses arbitrary pick
        with self.assertRaises(ClientError) as amb:
            self.ui.click({"role": "switch"})
        self.assertEqual(amb.exception.status, 409)
        self.assertEqual(amb.exception.code, "ambiguous_selector")

    def test_l4_scroll_into_view_reaches_offscreen_control(self):
        res = self.ui.scroll_into_view({"label": "Allow swipe to hide"}, max_scrolls=10)
        self.assertTrue(res["result"]["found"])
        self.assertGreater(res["result"]["scrolls"], 0)
        self.assertEqual(res["result"]["node"]["id"], "deep_control")

    def test_l11_ipad_popover_without_cancel_and_modal_occlusion(self):
        self.driver.modal_open = True
        self.driver.modal_type = "popover"
        self.driver.modal_has_cancel = False
        # Background switch must be occluded and rejected as non-actionable
        with self.assertRaises(ClientError) as occ:
            self.ui.click({"label": "Wi-Fi"})
        self.assertEqual(occ.exception.code, "element_not_actionable")
        self.assertEqual(occ.exception.details["reason"], "behind_modal")
        # alert.present reports popover without Cancel and dismisses via outside tap
        info = self.ui.alert_present()["result"]
        self.assertTrue(info["present"])
        self.assertEqual(info["modal_cancel"], "absent")
        self.assertTrue(info["dismissible_by_outside_tap"])
        dismissed = self.ui.alert_dismiss()["result"]
        self.assertTrue(dismissed["dismissed"])
        self.assertEqual(dismissed["method"], "outside_tap")

    def test_l2_rotation_updates_session_viewport_and_coordinates(self):
        rot = self.ui.set_orientation("landscape")
        self.assertTrue(rot["result"]["verified"])
        self.assertEqual(self.server.size, (874, 402))
        back = self.ui.set_orientation("portrait")
        self.assertTrue(back["result"]["verified"])
        self.assertEqual(self.server.size, (402, 874))

    def test_l8_json_decode_error_is_503_not_400_and_100_restarts_zero_400s(self):
        # Verify raw server contract (HTTP 503 driver_not_ready, retryable=True) with retries disabled
        orig_retries = self.ui.client.default_retries
        try:
            self.ui.client.default_retries = 0
            self.driver.fail_next_with = json.JSONDecodeError("truncated", "", 0)
            with self.assertRaises(ClientError) as err:
                self.ui.inspect()
            self.assertEqual(err.exception.status, 503)
            self.assertEqual(err.exception.code, "driver_not_ready")
            self.assertTrue(err.exception.retryable)
        finally:
            self.ui.client.default_retries = orig_retries
        # With default retries enabled (#87), a single transient 503 driver_not_ready transparently recovers
        self.driver.fail_next_with = json.JSONDecodeError("truncated", "", 0)
        recovered = self.ui.inspect()
        self.assertTrue(recovered["ok"])
        # 100 consecutive restart + query cycles -> 0 invalid_arguments
        for _ in range(100):
            self.ui.action("app.restart", {"id": "io.test.showcase"})
            found = self.ui.find({"label": "Wi-Fi", "role": "switch"})
            self.assertEqual(found["result"]["matched"], 1)

    def test_l6_scoped_within_and_has_child_selectors(self):
        # Find Wi-Fi switch scoped within its row, and find the row that has a checked=False switch
        within_res = self.ui.find({"role": "switch", "within": {"name": "Wi-Fi Row"}})
        self.assertEqual(within_res["result"]["matched"], 1)
        self.assertEqual(within_res["result"]["nodes"][0]["id"], "wifi_switch")
        parent_res = self.ui.find({"role": "group", "has_child": {"accessibility_id": "wifi_toggle"}})
        self.assertEqual(parent_res["result"]["matched"], 1)
        self.assertEqual(parent_res["result"]["nodes"][0]["id"], "wifi_row")

    def test_l13_stable_screenshot_bound_to_snapshot_and_action_id(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow is installed on session runners")
        self.ui.click({"label": "Increment"})
        shot = self.ui.screenshot(wait_stable_ms=100, bind_snapshot=True)
        self.assertTrue(shot["png"].startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertTrue(shot["stable"])
        self.assertIsNotNone(shot["snapshot_id"])
        self.assertIsNotNone(shot["action_id"])
        self.assertEqual(shot["correlation"], "post_capture_bounded")

    def test_l15_element_wait_missing_returns_404_element_not_found(self):
        with self.assertRaises(ClientError) as err:
            self.ui.wait({"label": "Does Not Exist"}, timeout_ms=250, interval_ms=50)
        self.assertEqual(err.exception.status, 404)
        self.assertEqual(err.exception.code, "element_not_found")
        self.assertEqual(err.exception.details["selector"], {"label": "Does Not Exist"})

    def test_p0_6_fault_injection_action_ledger_and_idempotent_dedupe(self):
        req_id = "pos-checkout-001"
        body = {"request_id": req_id, "command": "element.click", "params": {"selector": {"label": "Increment"}}}
        # Execute but drop client socket before response delivery!
        self.driver.started_event = threading.Event()
        self.driver.block_event = threading.Event()
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        conn.request("POST", "/v2/action", json.dumps(body), {
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json",
        })
        self.assertTrue(self.driver.started_event.wait(2))
        conn.sock.shutdown(socket.SHUT_RDWR)
        conn.close()
        self.driver.block_event.set()
        self.driver.started_event = None
        self.driver.block_event = None
        # Wait for server to finish execution and query GET /v2/action/{request_id}
        deadline = time.monotonic() + 3
        while True:
            status = self.ui.action_status(req_id)
            if status["state"] != "running" or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.assertEqual(status["state"], "succeeded")
        self.assertTrue(status["ok"])
        self.assertEqual(self.driver.clicks, 1)
        # Resubmitting identical request_id replays WITHOUT executing a second click!
        replay = self.ui.action("element.click", {"selector": {"label": "Increment"}}, request_id=req_id)
        self.assertTrue(replay["ok"])
        self.assertEqual(self.driver.clicks, 1)
        # Conflicting payload with same request_id -> 409 request_conflict
        with self.assertRaises(ClientError) as conflict:
            self.ui.action("element.click", {"selector": {"label": "Wi-Fi"}}, request_id=req_id)
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(conflict.exception.code, "request_conflict")
        # Unknown request_id (failed before reaching server) -> 404 action_not_found
        with self.assertRaises(ClientError) as missing:
            self.ui.action_status("never-arrived-999")
        self.assertEqual(missing.exception.status, 404)
        self.assertEqual(missing.exception.code, "action_not_found")

    def test_l18_50_step_batch_resume_without_duplicate_side_effects(self):
        steps = [
            {"step_id": f"step-{i}", "command": "element.click", "params": {"selector": {"label": "Increment"}}}
            for i in range(50)
        ]
        # Execute first 25 steps
        part1 = self.ui.batch(steps[:25], request_id="batch-part-1")
        self.assertTrue(part1["ok"])
        self.assertEqual(part1["completed"], 25)
        self.assertEqual(self.driver.clicks, 25)
        # Query batch ledger
        ledger = self.ui.action_status("batch-part-1")
        self.assertEqual(ledger["state"], "succeeded")
        self.assertEqual(len(ledger["steps"]), 25)
        # Resubmit ALL 50 steps in a resumed batch with same step_ids -> first 25 replay, only 26..50 execute!
        resumed = self.ui.batch(steps, request_id="batch-resumed")
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["completed"], 50)
        self.assertEqual(self.driver.clicks, 50)  # EXACTLY 50, NOT 75!
        self.assertTrue(all(s.get("replayed") for s in resumed["steps"][:25]))
        self.assertTrue(all(not s.get("replayed") for s in resumed["steps"][25:]))

    def test_l12_health_heartbeat_extend_and_graceful_close(self):
        health = self.ui.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["status"], "expiring")  # 120s <= 120s warning threshold
        hb = self.ui.heartbeat()
        self.assertTrue(hb["ok"])
        ext = self.ui.extend(30)
        self.assertEqual(ext["added_seconds"], 1800)
        self.assertEqual(self.ui.health()["status"], "healthy")
        closed = self.ui.close_session()
        self.assertTrue(closed["closed"])
        with self.assertRaises(ClientError) as ended:
            self.ui.health()
        self.assertEqual(ended.exception.status, 410)
        self.assertEqual(ended.exception.code, "session_ended")

    def test_l17_app_lifecycle_background_foreground_and_process_death(self):
        st0 = self.ui.action("app.status", {"id": "io.test.showcase"})["result"]
        self.assertEqual(st0["state"], "foreground")
        bg = self.ui.action("app.background", {"id": "io.test.showcase"})["result"]
        self.assertTrue(bg["backgrounded"])
        fg = self.ui.action("app.foreground", {"id": "io.test.showcase"})["result"]
        self.assertTrue(fg["ready"])
        killed = self.ui.action("app.kill", {"id": "io.test.showcase", "preserve_state": True})["result"]
        self.assertTrue(killed["terminated"])
        self.assertEqual(killed["mode"], "background_kill")
        restarted = self.ui.action("app.launch", {"id": "io.test.showcase"})["result"]
        self.assertNotEqual(restarted["pid"], killed["previous_pid"])

    def test_parent_child_same_label_disambiguates_while_siblings_remain_ambiguous(self):
        # Add a button with a child text node sharing the exact same label ("Tap me")
        orig_nodes = self.driver._nodes

        def extended_nodes():
            nodes = orig_nodes()
            nodes.append({
                "id": "tap_btn", "parent_id": "scroller", "role": "button", "native_role": "AXButton",
                "name": "Tap me", "label": "Tap me", "text": "", "visible": True, "enabled": True,
                "bounds": {"x": 20, "y": 360, "width": 200, "height": 44},
                "window_id": "win:0", "properties": {"clickable": True}, "actions": ["click"],
            })
            nodes.append({
                "id": "tap_btn.0", "parent_id": "tap_btn", "role": "text", "native_role": "AXStaticText",
                "name": "Tap me", "label": "Tap me", "text": "Tap me", "visible": True, "enabled": True,
                "bounds": {"x": 40, "y": 366, "width": 160, "height": 32},
                "window_id": "win:0", "properties": {}, "actions": [],
            })
            return nodes

        self.driver._nodes = extended_nodes
        # Parent-child same-label resolves cleanly to tap_btn without 409
        res = self.ui.click({"label": "Tap me"})
        self.assertTrue(res["ok"])
        self.assertEqual(self.driver.clicks, 1)
        # Distinct sibling switches still raise 409 ambiguous_selector
        with self.assertRaises(ClientError) as err:
            self.ui.click({"role": "switch"})
        self.assertEqual(err.exception.status, 409)
        self.assertEqual(err.exception.code, "ambiguous_selector")

    def test_android_headless_session_ime_keyboard_dismiss_does_not_press_back(self):
        legacy = Mock()
        legacy.adb = ("adb", "-s", "emulator-5554")
        with patch.dict(os.environ, {"UI_TEST_ANDROID_IME": "0", "UI_TEST_ANDROID_TOUCH": "0"}, clear=True):
            drv = MobileDriver(legacy, "android")
        drv.ime = Mock()
        drv.ime.active = True
        drv.ime.execute.return_value = ""
        drv.shell = Mock(side_effect=[
            b"mInputShown=true mIsInputViewShown=false",
            b"Window #0 Window{111 u0 io.test/Main}: mViewVisibility=0x0 mHasSurface=true package=io.test ty=APPLICATION frame=[0,0][1080,2400]",
        ])
        vis = drv._android_keyboard_visible()
        self.assertFalse(vis["visible"])
        drv.shell = Mock(side_effect=[
            b"mInputShown=true mIsInputViewShown=false",
            b"Window #0 Window{111 u0 io.test/Main}: mViewVisibility=0x0 mHasSurface=true package=io.test ty=APPLICATION frame=[0,0][1080,2400]",
        ])
        res = drv._android_keyboard_dismiss()
        self.assertTrue(res["dismissed"])
        self.assertFalse(res["was_visible"])
        for c in drv.shell.call_args_list:
            self.assertNotIn("KEYCODE_BACK", c.args)

    def test_ios_keyboard_detection_handles_onscreen_and_docked_offscreen_keys(self):
        onscreen_tree = {
            "nodes": [
                {"id": "0.2.0", "role": "group", "label": "Typing Predictions", "visible": True,
                 "bounds": {"x": 0, "y": 540, "width": 402, "height": 44}},
                {"id": "0.2.1", "role": "button", "label": "q", "visible": True,
                 "bounds": {"x": 5, "y": 590, "width": 39, "height": 54}},
                {"id": "0.2.2", "role": "button", "label": "w", "visible": True,
                 "bounds": {"x": 44, "y": 590, "width": 40, "height": 54}},
                {"id": "0.2.3", "role": "button", "label": "e", "visible": True,
                 "bounds": {"x": 84, "y": 590, "width": 39, "height": 54}},
                {"id": "0.2.4", "role": "button", "label": "r", "visible": True,
                 "bounds": {"x": 123, "y": 590, "width": 40, "height": 54}},
            ]
        }
        on = AxeSimulator._detect_keyboard(onscreen_tree, (402, 874))
        self.assertTrue(on["visible"])
        self.assertEqual(on["bounds"]["y"], 540)
        offscreen_tree = {
            "nodes": [
                {"id": "0.2.0", "role": "group", "label": "Typing Predictions", "visible": False,
                 "raw_bounds": {"x": 0, "y": 874, "width": 402, "height": 44}},
                {"id": "0.2.1", "role": "button", "label": "q", "visible": False,
                 "raw_bounds": {"x": 5, "y": 959, "width": 39, "height": 54}},
                {"id": "0.2.2", "role": "button", "label": "w", "visible": False,
                 "raw_bounds": {"x": 44, "y": 959, "width": 40, "height": 54}},
                {"id": "0.2.3", "role": "button", "label": "e", "visible": False,
                 "raw_bounds": {"x": 84, "y": 959, "width": 39, "height": 54}},
                {"id": "0.2.4", "role": "button", "label": "r", "visible": False,
                 "raw_bounds": {"x": 123, "y": 959, "width": 40, "height": 54}},
            ]
        }
        off = AxeSimulator._detect_keyboard(offscreen_tree, (402, 874))
        self.assertFalse(off["visible"])
        self.assertTrue(off["docked_offscreen"])

    def test_client_identify_is_cached_across_actions(self):
        # Reset identify cache and count /v1/session requests
        self.ui.client._identified = None
        orig_fetch = self.ui.client.fetch
        session_calls = []

        def counting_fetch(path, *args, **kwargs):
            if path == "/v1/session":
                session_calls.append(path)
            return orig_fetch(path, *args, **kwargs)

        self.ui.client.fetch = counting_fetch
        self.ui.action("device.info", {})
        self.ui.action("device.info", {})
        self.ui.action("device.info", {})
        self.assertEqual(len(session_calls), 1)
        self.ui.identify(force=True)
        self.assertEqual(len(session_calls), 2)

    def test_android_material3_compose_centered_dialog_alert_detection(self):
        # Material3 Compose AlertDialog exposes centered inset FrameLayout + unlabeled Button wrapping TextView
        self.driver._nodes = lambda: [
            {"id": "1", "parent_id": None, "role": "framelayout", "native_role": "android.widget.FrameLayout",
             "name": "", "label": "", "text": "", "visible": True, "enabled": True,
             "bounds": {"x": 50, "y": 300, "width": 300, "height": 220}, "window_id": "win:dlg", "properties": {}, "actions": []},
            {"id": "2", "parent_id": "1", "role": "text", "native_role": "android.widget.TextView",
             "name": "", "label": "Alert Dialog", "text": "Alert Dialog", "visible": True, "enabled": True,
             "bounds": {"x": 70, "y": 320, "width": 200, "height": 30}, "window_id": "win:dlg", "properties": {}, "actions": []},
            {"id": "3", "parent_id": "1", "role": "button", "native_role": "android.widget.Button",
             "name": "", "label": "", "text": "", "visible": True, "enabled": True,
             "bounds": {"x": 100, "y": 440, "width": 80, "height": 44}, "window_id": "win:dlg",
             "properties": {"clickable": True}, "actions": ["click"]},
            {"id": "4", "parent_id": "3", "role": "text", "native_role": "android.widget.TextView",
             "name": "", "label": "Cancel", "text": "Cancel", "visible": True, "enabled": True,
             "bounds": {"x": 110, "y": 450, "width": 60, "height": 24}, "window_id": "win:dlg", "properties": {}, "actions": []},
            {"id": "5", "parent_id": "1", "role": "button", "native_role": "android.widget.Button",
             "name": "", "label": "", "text": "", "visible": True, "enabled": True,
             "bounds": {"x": 200, "y": 440, "width": 80, "height": 44}, "window_id": "win:dlg",
             "properties": {"clickable": True}, "actions": ["click"]},
            {"id": "6", "parent_id": "5", "role": "text", "native_role": "android.widget.TextView",
             "name": "", "label": "Ok", "text": "Ok", "visible": True, "enabled": True,
             "bounds": {"x": 220, "y": 450, "width": 40, "height": 24}, "window_id": "win:dlg", "properties": {}, "actions": []},
        ]
        info = self.ui.alert_present()["result"]
        self.assertTrue(info["present"])
        self.assertEqual(info["type"], "dialog")
        self.assertEqual(info["title"], "Alert Dialog")
        self.assertTrue(info["has_cancel"])
        self.assertEqual([b["label"] for b in info["buttons"]], ["Cancel", "Ok"])


if __name__ == "__main__":
    unittest.main()
