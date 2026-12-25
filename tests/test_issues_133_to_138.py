"""Regression tests for issues #133, #134, #135, #136, #137, and #138 (v5.4.4)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from automation import Automation  # noqa: E402
from contract import CommandError  # noqa: E402
from ios_physical_driver import RemotePhysicalIosDriver  # noqa: E402
from ios_x86sim import X86Sim  # noqa: E402
from ios_xctest import IosXCTestDriver  # noqa: E402
from session import Session  # noqa: E402
from transports import ListenerTransport, prepare_transport  # noqa: E402


class _FakeSession:
    def __init__(self, target="ios", size=(390, 844)):
        self.target = target
        self.size = size
        self.deadline = time.monotonic() + 30.0
        self.cancelled = False

    def is_expired(self):
        return False


class _ScriptedDriver:
    """Minimal Automation driver for testing slider, scroll, and wait semantics."""

    def __init__(self, trees, *, caps=None):
        self.trees = list(trees)
        self.tree_index = 0
        self.calls = []
        self._caps = set(caps or {
            "tree.snapshot", "pointer.click", "pointer.drag", "pointer.swipe",
            "text.insert", "text.replace", "element.set_value", "element.adjust",
            "element.wait", "element.scroll_to_start", "element.scroll_to_end",
        })

    def capabilities(self):
        return set(self._caps)

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            idx = min(self.tree_index, len(self.trees) - 1)
            self.tree_index += 1
            return self.trees[idx]
        if command in ("pointer.click", "pointer.drag", "pointer.swipe", "text.insert", "text.replace"):
            return {"ok": True}
        raise AssertionError(f"Unexpected driver command: {command!r}")


def _slider_tree(value="0.2", *, enabled=True):
    return {
        "nodes": [
            {
                "id": "root",
                "role": "window",
                "name": "Main",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 0, "y": 0, "width": 390, "height": 844},
                "properties": {},
            },
            {
                "id": "slider-1",
                "parent_id": "root",
                "role": "slider",
                "name": "Volume",
                "label": "Volume",
                "value": value,
                "numeric_value": float(value),
                "visible": True,
                "enabled": enabled,
                "bounds": {"x": 40, "y": 200, "width": 300, "height": 40},
                "properties": {"adjustable": True, "enabled": enabled},
            },
        ]
    }


def _scroll_containers_tree():
    return {
        "nodes": [
            {
                "id": "root",
                "role": "window",
                "name": "Main",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 0, "y": 0, "width": 400, "height": 800},
                "properties": {},
            },
            {
                "id": "big-list",
                "parent_id": "root",
                "role": "scrollarea",
                "name": "Primary List",
                "label": "Primary List",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 0, "y": 0, "width": 400, "height": 500},
                "properties": {"scrollable": True},
            },
            {
                "id": "small-list",
                "parent_id": "root",
                "role": "scrollarea",
                "name": "Secondary List",
                "label": "Secondary List",
                "visible": True,
                "enabled": True,
                "bounds": {"x": 20, "y": 540, "width": 360, "height": 220},
                "properties": {"scrollable": True},
            },
        ]
    }


class Issue134SliderAndScrollBoundaryTests(unittest.TestCase):
    def test_set_value_on_slider_with_ref_succeeds(self):
        drv = _ScriptedDriver([_slider_tree("0.2"), _slider_tree("0.2"), _slider_tree("0.5")])
        auto = Automation(_FakeSession(), drv)
        st_snap, rep_snap = auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(st_snap, 200)
        slider_ref = next(n["ref"] for n in rep_snap["result"]["nodes"] if n["id"] == "slider-1")

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "set-slider-ref",
                "command": "element.set_value",
                "params": {"ref": slider_ref, "value": "0.5"},
            })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["target_percent"], 50.0)
        self.assertEqual(rep["result"]["after_value"], 0.5)
        self.assertTrue(any(cmd == "pointer.drag" for cmd, _ in drv.calls))

    def test_set_value_on_slider_with_id_and_snapshot_id_succeeds(self):
        drv = _ScriptedDriver([_slider_tree("0.2"), _slider_tree("0.2"), _slider_tree("0.75")])
        auto = Automation(_FakeSession(), drv)
        st_snap, rep_snap = auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "full"}})
        self.assertEqual(st_snap, 200)
        snap_id = rep_snap["result"]["snapshot_id"]

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "set-slider-id",
                "command": "element.set_value",
                "params": {"id": "slider-1", "snapshot_id": snap_id, "value": "0.75"},
            })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["result"]["target_percent"], 75.0)
        self.assertEqual(rep["result"]["after_value"], 0.75)

    def test_set_value_on_disabled_slider_still_rejects(self):
        drv = _ScriptedDriver([_slider_tree("0.2", enabled=False), _slider_tree("0.2", enabled=False)])
        auto = Automation(_FakeSession(), drv)
        st_snap, rep_snap = auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(st_snap, 200)
        slider_ref = next(n["ref"] for n in rep_snap["result"]["nodes"] if n["id"] == "slider-1")

        st, rep = auto.execute({
            "request_id": "set-disabled-slider",
            "command": "element.set_value",
            "params": {"ref": slider_ref, "value": "0.5"},
        })
        self.assertEqual(st, 422)
        self.assertEqual(rep["error"]["code"], "element_not_actionable")

    def test_scroll_to_start_and_end_honor_ref_bounds(self):
        for cmd in ("element.scroll_to_start", "element.scroll_to_end"):
            with self.subTest(command=cmd):
                tree = _scroll_containers_tree()
                drv = _ScriptedDriver([tree, tree, tree, tree, tree])
                auto = Automation(_FakeSession(size=(400, 800)), drv)
                st_snap, rep_snap = auto.execute({
                    "request_id": "s1",
                    "command": "tree.snapshot",
                    "params": {"format": "compact"},
                })
                self.assertEqual(st_snap, 200)
                small_ref = next(n["ref"] for n in rep_snap["result"]["nodes"] if n["id"] == "small-list")

                with patch("automation.time.sleep", return_value=None):
                    st, rep = auto.execute({
                        "request_id": f"scroll-{cmd}",
                        "command": cmd,
                        "params": {"ref": small_ref, "max_scrolls": 2},
                    })
                self.assertEqual(st, 200, rep)
                drags = [p for c, p in drv.calls if c in ("pointer.drag", "pointer.swipe")]
                self.assertTrue(drags, "Expected a scroll gesture")
                # Must scroll inside small-list (y: 540..760), not big-list (y: 0..500).
                for drag in drags:
                    self.assertGreaterEqual(drag["y"], 540)
                    self.assertLessEqual(drag["y"], 760)
                    self.assertGreaterEqual(drag["end_y"], 540)
                    self.assertLessEqual(drag["end_y"], 760)


class Issue135ElementWaitTests(unittest.TestCase):
    @staticmethod
    def _status_tree(text):
        return {
            "nodes": [
                {
                    "id": "root",
                    "role": "window",
                    "name": "App",
                    "visible": True,
                    "enabled": True,
                    "bounds": {"x": 0, "y": 0, "width": 390, "height": 844},
                    "properties": {},
                },
                {
                    "id": "status",
                    "parent_id": "root",
                    "role": "text",
                    "name": "Status",
                    "label": text,
                    "text": text,
                    "visible": True,
                    "enabled": True,
                    "bounds": {"x": 20, "y": 100, "width": 200, "height": 30},
                    "properties": {},
                },
            ]
        }

    def test_wait_with_id_and_snapshot_id_survives_multiple_polls(self):
        trees = [
            self._status_tree("Loading"),  # initial tree.snapshot
            self._status_tree("Loading"),  # poll 1
            self._status_tree("Loading"),  # poll 2
            self._status_tree("Ready"),    # poll 3 -> satisfied
        ]
        drv = _ScriptedDriver(trees)
        auto = Automation(_FakeSession(), drv)
        st_snap, rep_snap = auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "full"}})
        self.assertEqual(st_snap, 200)
        snap_id = rep_snap["result"]["snapshot_id"]

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "wait-pair",
                "command": "element.wait",
                "params": {
                    "id": "status",
                    "snapshot_id": snap_id,
                    "expected": {"text": "Ready"},
                    "timeout_ms": 2000,
                    "interval_ms": 50,
                },
            })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["result"]["satisfied"])
        self.assertEqual(rep["result"]["nodes"][0]["text"], "Ready")
        # 1 initial snapshot + 3 polls = 4 snapshot calls.
        self.assertEqual(sum(1 for c, _ in drv.calls if c == "tree.snapshot"), 4)

    def test_wait_with_stale_snapshot_id_still_fails_immediately(self):
        drv = _ScriptedDriver([self._status_tree("Loading")])
        auto = Automation(_FakeSession(), drv)
        auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "full"}})
        st, rep = auto.execute({
            "request_id": "wait-stale",
            "command": "element.wait",
            "params": {
                "id": "status",
                "snapshot_id": "wrong-snapshot-id",
                "expected": {"text": "Ready"},
                "timeout_ms": 2000,
            },
        })
        self.assertEqual(st, 409)
        self.assertEqual(rep["error"]["code"], "stale_snapshot")

    def test_wait_with_pinned_ref_survives_more_than_8_polls_without_churning_history(self):
        # 1 initial snapshot + 11 "Loading" polls + 1 "Ready" poll (12 polls > SnapshotHistory max_entries=8).
        trees = [self._status_tree("Loading")] * 12 + [self._status_tree("Ready")]
        drv = _ScriptedDriver(trees)
        auto = Automation(_FakeSession(), drv)
        st_snap, rep_snap = auto.execute({
            "request_id": "s1",
            "command": "tree.snapshot",
            "params": {"format": "compact", "ref_all": True},
        })
        self.assertEqual(st_snap, 200)
        gen = rep_snap["result"]["generation"]
        status_ref = next(n["ref"] for n in rep_snap["result"]["nodes"] if n["id"] == "status")
        pinned_ref = f"{status_ref}-s{gen}"

        with patch("automation.time.sleep", return_value=None):
            st, rep = auto.execute({
                "request_id": "wait-pinned-ref",
                "command": "element.wait",
                "params": {
                    "ref": pinned_ref,
                    "expected": {"text": "Ready"},
                    "timeout_ms": 5000,
                    "interval_ms": 50,
                },
            })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["satisfied"])
        self.assertEqual(rep["result"]["nodes"][0]["text"], "Ready")
        self.assertEqual(sum(1 for c, _ in drv.calls if c == "tree.snapshot"), 13)
        # Pinned ref from before wait must still resolve in SnapshotHistory.
        resolved, _ = auto.history.resolve_ref(pinned_ref)
        self.assertEqual(resolved["id"], "status")


class Issue136X86SimTextEntryTests(unittest.TestCase):
    APP = "dev.example.x86"
    PLAIN_FOCUS = {"kind": "textfield", "privacy": "plain", "focused": True, "text_input": True}
    SECURE_FOCUS = {"kind": "securefield", "privacy": "secure", "focused": True, "text_input": True}

    def _make_x86sim(self, *, elements, native_focus_fn, run_fn, native_secure_focus=False):
        drv = object.__new__(X86Sim)
        drv.app_ids = frozenset({self.APP})
        drv.install_paths = {}
        drv.device = "sim-1"
        drv.secure_field_ids = frozenset()
        drv.native_secure_focus = native_secure_focus
        drv.native_details = False
        drv.disable_ocr = False
        drv.target_text = True
        drv.text_command = "type"
        drv.viewport = (390, 844)
        drv._snapshot = lambda *, native_details=False, timeout=30: {
            "schema": 1,
            "phone": "sim-1",
            "front": [self.APP],
            "locked": False,
            "viewport": [390, 844],
            "elements": elements(),
        }
        drv._native_focus = native_focus_fn
        drv._run = run_fn
        return drv

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_element_set_value_plain_field_routes_to_verified_replace(self):
        state = {"focused": "e1", "value": "old", "calls": []}

        def elements():
            return [{
                "ref": "e1", "app": self.APP, "pid": 500, "oid": "o1",
                "role": "textfield", "label": "Name", "value": state["value"],
                "focused": state["focused"] == "e1", "enabled": True,
                "frame": [20, 120, 300, 44],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return {**self.PLAIN_FOCUS, "value": state["value"]}

        def run(*args, timeout=30, retryable=False, stdin=None):
            state["calls"].append(args)
            if args[0] == "type" and "--clear" in args:
                state["value"] = args[-1]
            return ""

        drv = self._make_x86sim(elements=elements, native_focus_fn=native_focus, run_fn=run)
        auto = Automation(_FakeSession(target="ios", size=(390, 844)), drv)
        st, rep = auto.execute({
            "request_id": "set-plain-1",
            "command": "element.set_value",
            "params": {"selector": {"label": "Name"}, "value": "Alice"},
        })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["applied"])
        self.assertEqual(rep["result"]["value_verification"], "verified")
        self.assertEqual(state["value"], "Alice")
        self.assertTrue(any(c[0] == "type" and "--clear" in c and c[-1] == "Alice" for c in state["calls"]))

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_element_set_value_empty_with_placeholder_echo_verifies(self):
        state = {"value": "Alice", "calls": []}

        def elements():
            return [{
                "ref": "e1", "app": self.APP, "pid": 500, "oid": "o1",
                "role": "textfield", "label": "Name", "value": state["value"],
                "focused": True, "enabled": True, "frame": [20, 120, 300, 44],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return {**self.PLAIN_FOCUS, "value": "" if state["value"] == "Name" else state["value"]}

        def run(*args, timeout=30, retryable=False, stdin=None):
            state["calls"].append(args)
            if args[0] == "type" and "--clear" in args and args[-1] == "":
                state["value"] = "Name"  # iOS placeholder echoed as value when cleared
            return ""

        drv = self._make_x86sim(elements=elements, native_focus_fn=native_focus, run_fn=run)
        auto = Automation(_FakeSession(target="ios", size=(390, 844)), drv)
        st, rep = auto.execute({
            "request_id": "set-empty-1",
            "command": "element.set_value",
            "params": {"selector": {"label": "Name"}, "value": ""},
        })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["applied"])
        self.assertEqual(rep["result"]["value_verification"], "verified")

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_element_set_value_password_field_uses_secure_entry(self):
        calls = []

        def elements():
            return [{
                "ref": "e3", "app": self.APP, "pid": 500, "oid": "o3",
                "role": "securefield", "label": "Password",
                "focused": True, "enabled": True, "frame": [20, 200, 300, 44],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return dict(self.SECURE_FOCUS)

        def run(*args, timeout=30, retryable=False, stdin=None):
            calls.append(args)
            return ""

        drv = self._make_x86sim(elements=elements, native_focus_fn=native_focus, run_fn=run)
        auto = Automation(_FakeSession(target="ios", size=(390, 844)), drv)
        st, rep = auto.execute({
            "request_id": "set-pw-1",
            "command": "element.set_value",
            "params": {"selector": {"properties": {"password": True}}, "value": "SecretPass136!"},
        })
        self.assertEqual(st, 200, rep)
        self.assertTrue(rep["result"]["applied"])
        self.assertEqual(rep["result"]["value_verification"], "unverified")
        self.assertIn(("type", "--into", "@e3", "--clear", "--after", "none", "SecretPass136!"), calls)
        self.assertFalse(any(c[0] in ("pbcopy", "pbpaste") for c in calls))

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_with_replace_true_delegates_to_replace_text(self):
        state = {"value": "before", "calls": []}

        def elements():
            return [{
                "ref": "e1", "app": self.APP, "pid": 500, "oid": "o1",
                "role": "textfield", "label": "Name", "value": state["value"],
                "focused": True, "enabled": True, "frame": [20, 120, 300, 44],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return {**self.PLAIN_FOCUS, "value": state["value"]}

        def run(*args, timeout=30, retryable=False, stdin=None):
            state["calls"].append(args)
            if args[0] == "type" and "--clear" in args:
                state["value"] = args[-1]
            return ""

        drv = self._make_x86sim(elements=elements, native_focus_fn=native_focus, run_fn=run)
        res = drv.execute("text.insert", {"text": "after", "replace": True})
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertEqual(state["value"], "after")

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_targeted_text_replace_on_native_secure_focus_password_field_succeeds(self):
        calls = []

        def elements():
            # Snapshot reports role="textfield" (not "securefield"), detected only via native_secure_focus.
            return [{
                "ref": "e5", "app": self.APP, "pid": 500, "oid": "o5",
                "role": "textfield", "label": "Password",
                "focused": True, "enabled": True, "frame": [20, 200, 300, 44],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return dict(self.SECURE_FOCUS)

        def run(*args, timeout=30, retryable=False, stdin=None):
            calls.append(args)
            return ""

        drv = self._make_x86sim(
            elements=elements,
            native_focus_fn=native_focus,
            run_fn=run,
            native_secure_focus=True,
        )
        target = {"id": "e5", "owner_app": self.APP, "role": "textfield", "password": True, "properties": {"password": True}}
        res = drv.replace_text({"text": "TopSecret136!"}, target=target)
        self.assertTrue(res["ok"])
        self.assertTrue(res["secure"])
        self.assertEqual(res["text_verification"], "unverified")
        self.assertIn(("type", "--into", "@e5", "--clear", "--after", "none", "TopSecret136!"), calls)

        # Must still fail closed (422) if target is a different ref than the focused native secure field.
        wrong_target = {"id": "e9", "owner_app": self.APP, "role": "textfield", "password": True, "properties": {"password": True}}
        with self.assertRaises(CommandError) as err:
            drv.replace_text({"text": "TopSecret136!"}, target=wrong_target)
        self.assertEqual(err.exception.status, 422)

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_focused_searchfield_supports_text_insert_and_return_key(self):
        calls = []

        def elements():
            return [{
                "ref": "e7", "app": self.APP, "pid": 500, "oid": "o7",
                "role": "searchfield", "label": "Search",
                "focused": True, "enabled": True, "frame": [20, 80, 350, 36],
            }]

        def native_focus(_snap, _field, *, allow_unfocused=False):
            return dict(self.PLAIN_FOCUS)

        def run(*args, timeout=30, retryable=False, stdin=None):
            calls.append(args)
            return ""

        drv = self._make_x86sim(elements=elements, native_focus_fn=native_focus, run_fn=run)
        self.assertEqual(drv.execute("text.insert", {"text": "coffee"}), {"ok": True})
        self.assertEqual(drv.execute("keyboard.press", {"keys": ["return"]}), {"ok": True})
        self.assertIn(("type", "--into", "@e7", "--after", "none", "coffee"), calls)
        self.assertIn(("key", "40"), calls)


class Issue137PrivateTransportEphemeralPortTests(unittest.TestCase):
    def test_prepare_transport_private_allows_ephemeral_port_zero(self):
        env = {
            "UI_TEST_TRANSPORT": "private",
            "UI_TEST_PRIVATE_ADDRESS": "10.0.0.5",
            "UI_TEST_ORIGIN_PORT": "0",
        }
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, env, clear=True), \
                patch("transports.private_tls", return_value=(None, "CERT")) as mock_tls:
            transport = prepare_transport(Path(td))
        self.assertIsInstance(transport, ListenerTransport)
        self.assertEqual(transport.kind, "private")
        self.assertEqual(transport.bind, ("10.0.0.5", 0))
        mock_tls.assert_called_once_with(Path(td), "10.0.0.5")

    def test_prepare_transport_private_still_rejects_invalid_ports(self):
        for bad_port in ("-1", "80", "1023", "65536"):
            env = {
                "UI_TEST_TRANSPORT": "private",
                "UI_TEST_PRIVATE_ADDRESS": "10.0.0.5",
                "UI_TEST_ORIGIN_PORT": bad_port,
            }
            with self.subTest(port=bad_port), tempfile.TemporaryDirectory() as td, \
                    patch.dict(os.environ, env, clear=True), \
                    patch("transports.private_tls", return_value=(None, "CERT")), \
                    self.assertRaises(ValueError):
                prepare_transport(Path(td))

    def test_prepare_transport_cloudflare_named_still_rejects_port_zero(self):
        env = {
            "UI_TEST_TRANSPORT": "cloudflare-named",
            "UI_TEST_TUNNEL_HOSTNAME": "ci.example.com",
            "UI_TEST_TUNNEL_TOKEN": "token",
            "UI_TEST_ORIGIN_PORT": "0",
        }
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, env, clear=True), \
                self.assertRaises(ValueError):
            prepare_transport(Path(td))

    def test_private_listener_transport_with_port_zero_binds_ephemeral_port(self):
        transport = ListenerTransport("127.0.0.1", 0)
        transport.kind = "private"
        token = "b" * 64
        session = Session(hashlib.sha256(token.encode()).hexdigest(), None, "linux", transport=transport)
        self.addCleanup(session.server_close)
        self.assertGreater(session.server_port, 0)
        self.assertEqual(session.expected_host, f"127.0.0.1:{session.server_port}")
        self.assertEqual(transport.start(session, lambda: False), f"http://127.0.0.1:{session.server_port}")


class Issue138XCTestWindowCommandsTests(unittest.TestCase):
    SAMPLE_WINDOWS = [
        {"id": "win-bg", "owner_app": "com.apple.springboard", "pid": 10, "active": False},
        {"id": "win-app", "owner_app": "dev.example.app", "pid": 4242, "active": True},
    ]

    def _fake_xctest_client(self, windows=None):
        client = MagicMock()
        client.last_viewport = (390, 844)
        client.snapshot.return_value = {"nodes": [], "windows": list(self.SAMPLE_WINDOWS if windows is None else windows)}
        return client

    def test_ios_xctest_driver_implements_advertised_window_commands(self):
        mobile = Mock()
        mobile.capabilities.return_value = {"app.launch"}
        mobile.app_ids = {"dev.example.app"}
        drv = object.__new__(IosXCTestDriver)
        drv.client = self._fake_xctest_client()
        drv.mobile = mobile
        drv.viewport = None
        drv.capture_size = None
        drv.active_bundle_id = "dev.example.app"

        caps = drv.capabilities()
        for cmd in ("ui.windows", "ui.active_window", "ui.active_application"):
            self.assertIn(cmd, caps)

        self.assertEqual(drv.execute("ui.windows", {}), {"windows": self.SAMPLE_WINDOWS})
        self.assertEqual(drv.viewport, (390, 844))
        self.assertEqual(drv.execute("ui.active_window", {}), {"window": self.SAMPLE_WINDOWS[1]})
        self.assertEqual(
            drv.execute("ui.active_application", {}),
            {"owner_app": "dev.example.app", "pid": 4242, "window_id": "win-app"},
        )
        mobile.execute.assert_not_called()

    def test_remote_physical_ios_hybrid_implements_advertised_window_commands(self):
        drv = object.__new__(RemotePhysicalIosDriver)
        drv.mode = "hybrid"
        drv.rsd_capabilities = {}
        drv.app_ids = {"dev.example.app"}
        drv.app_installs = {}
        drv.active_bundle_id = "dev.example.app"
        drv.active_pid = 9999
        drv.viewport = None
        drv._loop_thread = object()
        drv._native = object()
        # Omit pid from active window to verify fallback to self.active_pid.
        wins = [{"id": "win-app", "owner_app": "dev.example.app", "active": True}]
        drv._xctest_client = self._fake_xctest_client(windows=wins)

        caps = drv.capabilities()
        for cmd in ("ui.windows", "ui.active_window", "ui.active_application"):
            self.assertIn(cmd, caps)

        self.assertEqual(drv.execute("ui.windows", {}), {"windows": wins})
        self.assertEqual(drv.viewport, (390, 844))
        self.assertEqual(drv.execute("ui.active_window", {}), {"window": wins[0]})
        self.assertEqual(
            drv.execute("ui.active_application", {}),
            {"owner_app": "dev.example.app", "pid": 9999, "window_id": "win-app"},
        )

        # Disconnected hybrid client raises retryable device_unavailable.
        drv._xctest_client = None
        with self.assertRaises(CommandError) as err:
            drv.execute("ui.windows", {})
        self.assertEqual(err.exception.code, "device_unavailable")
        self.assertTrue(err.exception.retryable)

    def test_remote_physical_ios_native_still_does_not_advertise_or_run_window_commands(self):
        drv = object.__new__(RemotePhysicalIosDriver)
        drv.mode = "native"
        drv.rsd_capabilities = {"native_bulk_ax_tree_supported": True}
        drv.app_ids = {"dev.example.app"}
        drv.app_installs = {}
        drv._loop_thread = object()
        drv._native = object()
        drv._xctest_client = None

        caps = drv.capabilities()
        for cmd in ("ui.windows", "ui.active_window", "ui.active_application"):
            self.assertNotIn(cmd, caps)
            with self.assertRaises(CommandError) as err:
                drv.execute(cmd, {})
            self.assertEqual(err.exception.code, "unsupported")


class Issue133VersionPinDocsTests(unittest.TestCase):
    def test_examples_and_core_docs_pin_v5_not_v4(self):
        checked_files = (
            ROOT / "examples" / "android.yml",
            ROOT / "examples" / "desktop.yml",
            ROOT / "examples" / "ios.yml",
            ROOT / "docs" / "quickstart.md",
            ROOT / "docs" / "transports.md",
            ROOT / "docs" / "physical-devices.md",
        )
        for path in checked_files:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=str(path.relative_to(ROOT))):
                self.assertNotRegex(
                    text,
                    r"ui-test-actions/ui-test-actions@v4\b|ui-test-actions/ui-test-actions@v4\.[0-9]+",
                    f"{path} still pins @v4",
                )
                self.assertNotIn("@v4.2.1", text)


if __name__ == "__main__":
    unittest.main()
