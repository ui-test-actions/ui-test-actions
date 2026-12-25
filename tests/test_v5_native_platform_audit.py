"""Native-platform contract regressions that run without a device attached."""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import shlex
import subprocess
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ios_axe import AxeSimulator, source_tree
from ios_xctest import IosXCTestDriver, XCTestClient
from mobile import Android
from contract import CommandError
from mobile_environment import MobileEnvironment
from mobile_driver import AndroidAccessibilityDaemon, AndroidIme, MobileDriver, parse_android_tree
from semantics import normalize_desktop_role, normalize_ios_role
from webdriver_driver import WebDriverMobile, parse_source
from windows_jab import AccessibleContextInfo, build_jab_node, perform_jab_action, walk_jab_tree


class NativePlatformTests(unittest.TestCase):
    def test_xctest_private_literals_require_opt_in(self):
        mobile = SimpleNamespace(app_ids=())
        for host in ("100.64.0.1", "100.127.255.254", "192.168.2.1", "172.31.0.1",
                     "10.1.2.3", "[fd12::1]"):
            url = f"http://{host}:8199"
            with self.subTest(host=host), self.assertRaises(ValueError):
                XCTestClient(url)
            driver = IosXCTestDriver(url, mobile, allow_private_network=True)
            self.assertEqual(driver.client.host, host.strip("[]"))
        for host in ("localhost", "127.0.0.1", "[::1]"):
            self.assertEqual(XCTestClient(f"http://{host}:8199").port, 8199)

    def test_xctest_opt_in_excludes_other_destinations(self):
        for authority in ("example.org", "8.8.8.8", "100.128.0.1", "172.32.0.1", "169.254.1.1",
                          "[fe80::1]", "[::ffff:10.0.0.1]", "user@10.1.2.3", "0.0.0.0"):
            with self.subTest(authority=authority), self.assertRaises(ValueError):
                XCTestClient(f"http://{authority}:8199", allow_private_network=True)
        for suffix in ("/health", "?token=redacted", "#fragment"):
            with self.assertRaises(ValueError):
                XCTestClient(f"http://localhost:8199{suffix}")

    def test_xctest_oversize_reports_limit_and_closes_connection(self):
        with patch("ios_xctest.MAX_XCTEST_RESPONSE", 2), patch("ios_xctest.http.client.HTTPConnection") as factory:
            conn = factory.return_value
            conn.getresponse.return_value.read.return_value = b"123"
            with self.assertRaisesRegex(RuntimeError, "size limit"):
                XCTestClient("http://localhost:8199").health()
            conn.close.assert_called_once()

    def test_remote_adb_device_selection_and_shell_arguments(self):
        for serial, transport in (("100.67.1.2:5555", "wireless"), ("127.0.0.1:25349", "loopback")):
            with patch("mobile.output", return_value=f"List of devices attached\n{serial} device\n".encode()):
                android = Android(serial)
            self.assertEqual(android.transport, transport)
            driver = MobileDriver.__new__(MobileDriver)
            driver.legacy = android
            with patch("mobile_driver._run") as run:
                driver.shell("tool", "", "a'b c")
            self.assertEqual(run.call_args.args[:-1], ("adb", "-s", serial, "shell"))
            self.assertEqual(shlex.split(run.call_args.args[-1]), ["tool", "", "a'b c"])

    def test_ime_payload_preserves_empty_and_unicode_without_clipboard(self):
        driver = Mock()
        ime = AndroidIme(driver)
        ime.active = True
        driver.shell.return_value = b"Broadcast completed: result=42"
        for value in ("", "quote ' and 🙂"):
            ime.execute("text.replace", value)
            args = driver.shell.call_args.args
            self.assertIn("text.replace", args)
            self.assertEqual(base64.b64decode(args[-1]).decode(), value)
        self.assertEqual(driver.shell.call_count, 2)

    def test_android_dump_retries_one_timeout(self):
        driver = MobileDriver.__new__(MobileDriver)
        driver.target = "android"
        driver.target_scope = {}
        driver.a11y_daemon = None
        driver._android_windows = Mock(return_value=[])
        driver.adb = Mock(side_effect=[subprocess.TimeoutExpired("adb", 16), b"<hierarchy><node/></hierarchy>"])
        with patch("mobile_driver.time.sleep"):
            self.assertEqual(len(driver._snapshot()["nodes"]), 1)
        self.assertEqual(driver.adb.call_count, 2)

    def test_secure_descendants_are_omitted_by_both_xml_adapters(self):
        xml = '<hierarchy><node password="true" text="secret"><node text="secret-child"/></node></hierarchy>'
        self.assertNotIn("secret", json.dumps(parse_android_tree(xml.encode())))
        self.assertNotIn("secret", json.dumps(parse_source(xml.replace("true", "1"), (1, 1))))

    def test_webdriver_static_android_text_is_read_only(self):
        node = parse_source('<android.widget.TextView text="Title"/>', (1, 1))["nodes"][0]
        self.assertEqual(node["role"], "text")
        self.assertFalse(node["properties"].get("editable"))

    def test_physical_ios_screenshot_timeout_avoids_simctl(self):
        driver = WebDriverMobile.__new__(WebDriverMobile)
        driver.target = "ios"
        driver.native_capture = False
        driver.mobile = SimpleNamespace(is_physical_ios=True)
        driver.call = Mock(side_effect=TimeoutError)
        driver.simulator_image = Mock()
        with self.assertRaises(TimeoutError):
            driver.capture_image()
        driver.simulator_image.assert_not_called()
        self.assertFalse(driver.native_capture)

    def test_secure_ios_window_metadata(self):
        tree = source_tree([{"role": "AXSecureTextField", "AXLabel": "secret"}], (400, 800))
        self.assertNotIn("secret", json.dumps(tree))

    def test_ax_roles_are_consistent(self):
        for role, normalized in (("AXTextView", "textbox"), ("AXTextField", "textbox"),
                                 ("AXScrollView", "scrollarea"), ("AXTabBar", "tablist")):
            self.assertEqual(normalize_ios_role(role), normalized)
            self.assertEqual(normalize_desktop_role(role), normalized)

    def test_jab_protected_state_suppresses_values(self):
        info = AccessibleContextInfo()
        info.role_en_US, info.states_en_US = "text", "enabled, protected"
        info.name = info.description = "secret"
        node = build_jab_node(node_id="1", parent_id=None, info=info, text_value="secret")
        self.assertTrue(node["properties"]["password"])
        self.assertNotIn("secret", json.dumps(node))

    def test_jab_rejects_action_exceeding_utf16_capacity(self):
        dll = Mock()
        def acquire(hwnd, vm, root):
            root._obj.value = 2
            return True
        dll.getAccessibleContextFromHWND.side_effect = acquire
        self.assertFalse(perform_jab_action(dll, 1, [], "🙂" * 150))
        dll.doAccessibleActions.assert_not_called()
        dll.releaseJavaObject.assert_called_once()

    def test_jab_partial_snapshot_reports_truncation(self):
        dll = Mock()
        def acquire(hwnd, vm, root):
            root._obj.value = 1
            return True
        def context(vm, handle, info):
            info._obj.childrenCount = 1
            return True
        dll.getAccessibleContextFromHWND.side_effect = acquire
        dll.getAccessibleContextInfo.side_effect = context
        dll.getAccessibleChildFromContext.return_value = 2
        for depth, clock, releases in ((0, [0, 0], 1), (3, [0, 0, 7], 2)):
            dll.releaseJavaObject.reset_mock()
            with patch("windows_jab.time.monotonic", side_effect=clock):
                tree = walk_jab_tree(dll, 1, max_depth=depth)
            self.assertTrue(tree["truncated"])
            self.assertEqual(dll.releaseJavaObject.call_count, releases)

    def test_tcp_emulator_environment_requires_device_evidence(self):
        driver = SimpleNamespace(target="android", app_ids={"com.fixture"}, shell=Mock(return_value=b"1"),
                                 legacy=SimpleNamespace(adb=("adb", "-s", "127.0.0.1:5555")))
        self.assertIn("app.locale.set", MobileEnvironment(driver, '{"com.fixture":[]}').capabilities())
        driver.shell.return_value = b""
        with self.assertRaises(ValueError):
            MobileEnvironment(driver, '{"com.fixture":[]}')

    def test_missing_input_acknowledgment_never_replays_tap(self):
        daemon = AndroidAccessibilityDaemon.__new__(AndroidAccessibilityDaemon)
        daemon._sock = Mock()
        daemon._rfile = Mock()
        daemon._rfile.readline.return_value = b""
        writer = daemon._wfile = Mock()
        daemon.proc = Mock()
        daemon.token = "fixture"
        driver = MobileDriver.__new__(MobileDriver)
        driver.a11y_daemon = daemon
        driver.shell = Mock()
        with self.assertRaises(CommandError) as raised:
            driver._click({"x": 10, "y": 10})
        self.assertEqual(raised.exception.code, "action_outcome_unknown")
        self.assertFalse(raised.exception.retryable)
        writer.write.assert_called_once()
        driver.shell.assert_not_called()

    def test_native_password_input_skips_readback(self):
        android = MobileDriver.__new__(MobileDriver)
        android.target = "android"
        android.ime = Mock()
        android._android_field_values = Mock()
        android._text({"text": "secret", "_target_resource_id": "field", "_sensitive": True})
        android.ime.execute.assert_called_once_with("text.insert", "secret")
        android._android_field_values.assert_not_called()
        ios = AxeSimulator.__new__(AxeSimulator)
        ios.axe = Mock()
        ios._editable_values = Mock()
        ios.execute("text.insert", {"text": "secret", "_sensitive": True, "method": "native"})
        ios.axe.assert_called_once()
        ios._editable_values.assert_not_called()

    def test_android_replacement_verification_requires_exact_value(self):
        driver = MobileDriver.__new__(MobileDriver)
        driver._android_field_values = Mock(return_value={"field": "oldnew"})
        with patch("mobile_driver.ANDROID_TYPED_READBACK_S", 0), self.assertRaises(CommandError):
            driver._verify_android_text("field", {"field": "old"}, "new", True)

    def test_session_private_network_switch_requires_explicit_one(self):
        url = "http://100.64.0.3:8199"
        with patch.dict(os.environ, {"UI_TEST_IOS_XCTEST_ALLOW_PRIVATE_NETWORK": "1"}):
            self.assertEqual(IosXCTestDriver(url, SimpleNamespace(app_ids=())).client.host, "100.64.0.3")
            with self.assertRaises(ValueError):
                XCTestClient(url, allow_private_network=False)
        with patch.dict(os.environ, {"UI_TEST_IOS_XCTEST_ALLOW_PRIVATE_NETWORK": "0"}), self.assertRaises(ValueError):
            XCTestClient(url)

    def test_coredevice_uuid_honors_explicit_physical_selection(self):
        udid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        with patch.dict(os.environ, {"UI_TEST_DEVICE": udid, "UI_TEST_IOS_PHYSICAL": "1"}, clear=True):
            driver = MobileDriver(None, "ios")
        self.assertTrue(driver.is_physical_ios)
        self.assertEqual(driver.device, udid)

    def test_filtered_android_xml_keeps_stable_ids_and_valid_parents(self):
        xml = (b'<hierarchy><node bounds="[0,0][10,10]"><node focused="true">'
               b'<node bounds="[0,0][1,1]"/></node></node></hierarchy>')
        rows = parse_android_tree(xml, include_hidden=False)
        self.assertEqual([(n["id"], n["parent_id"]) for n in rows["nodes"]], [("1", None), ("3", "1")])
        self.assertNotIn("focused_element_id", rows)

    def test_android_rotation_reports_display_and_marks_setting_fallback(self):
        driver = MobileDriver.__new__(MobileDriver)
        driver.shell = Mock(return_value=b"Viewport INTERNAL: displayId=0, orientation=3, deviceSize=[1, 2]")
        self.assertEqual(driver._orientation({"orientation": "current"}),
                         {"orientation": "reverse_landscape", "verified": True})
        driver.shell.side_effect = [b"No input viewport", b"1"]
        self.assertEqual(driver._orientation({"orientation": "current"}),
                         {"orientation": "landscape", "verified": False})

    def test_loopback_runner_receives_token_and_unicode_text(self):
        received = []

        class Runner(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, self.headers.get("X-UITA-Token"), json.loads(body)))
                self.send_response(200)
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format, *args):
                pass

        with HTTPServer(("127.0.0.1", 0), Runner) as server:
            server.timeout = 2
            thread = threading.Thread(target=server.handle_request)
            thread.start()
            try:
                client = XCTestClient(f"http://127.0.0.1:{server.server_port}", token="fixture")
                try:
                    self.assertEqual(client.type_text("文🙂", bundle_id="dev.fixture"), {"ok": True})
                finally:
                    client.close()
            finally:
                thread.join(3)
        self.assertEqual(received, [("/type", "fixture", {"text": "文🙂", "bundle_id": "dev.fixture"})])
