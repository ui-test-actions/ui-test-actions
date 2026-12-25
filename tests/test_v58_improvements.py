"""Comprehensive regression tests for the v5.8.0 architecture & performance wave (Commits 1-5)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

import adb_wire
import agent
import automation
import desktop_driver
import desktop_linux_atspi
import device_isolation
import ios_axe
import ios_native_driver
import ios_physical_driver
import ios_x86sim
import ios_xctest
import live
import mcp_server
import mobile
import mobile_driver
import remote_device
import session as session_mod
import session_group
import settling
import snapshot_engine
import ui_sdk
import x11_native

try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None


def _tiny_png(w: int = 100, h: int = 200) -> bytes:
    if Image is not None:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (30, 60, 90)).save(buf, "PNG")
        return buf.getvalue()
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", w, h) + b"\x00" * 32


class Commit1CoreEngineTests(unittest.TestCase):
    def test_observe_live_tree_preserves_client_snapshot_and_history(self):
        class _Drv:
            def __init__(self):
                self.calls = 0

            def capabilities(self):
                return {"tree.snapshot"}

            def execute(self, cmd, params):
                self.calls += 1
                return {
                    "nodes": [{
                        "id": f"n{self.calls}",
                        "role": "button",
                        "name": f"Btn{self.calls}",
                        "visible": True,
                        "enabled": True,
                        "bounds": {"x": 10, "y": 10, "width": 80, "height": 30},
                        "properties": {"clickable": True},
                    }]
                }

        sess = Mock(size=(400, 800), deadline=time.monotonic() + 120, target="linux")
        auto = automation.Automation(sess, _Drv())
        st, rep = auto.execute({"request_id": "s1", "command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(st, 200, rep)
        snap_before = auto.snapshot
        hist_len_before = len(auto.history._entries)
        self.assertEqual(hist_len_before, 1)
        self.assertTrue(auto.history.latest().get("ref_to_node_id"))

        # Internal live probe must NOT append to self.history or reset expired_ref_frame!
        auto.history.expired_ref_frame = True
        live_tree = auto.observe_live_tree()
        self.assertEqual(live_tree["nodes"][0]["name"], "Btn2")
        self.assertEqual(len(auto.history._entries), hist_len_before)
        self.assertTrue(auto.history.expired_ref_frame)
        self.assertIs(auto.history.latest()["raw"], snap_before)

    def test_diff_snapshots_refs_only_and_non_negative_unchanged(self):
        nodes1 = [
            {"id": "1", "role": "button", "name": "Dup", "visible": True, "enabled": True,
             "bounds": {"x": 0, "y": 0, "width": 50, "height": 20}, "properties": {}},
            {"id": "2", "role": "button", "name": "Dup", "visible": True, "enabled": True,
             "bounds": {"x": 0, "y": 0, "width": 50, "height": 20}, "properties": {}},
            {"id": "3", "role": "button", "name": "Stay", "visible": True, "enabled": True,
             "bounds": {"x": 0, "y": 40, "width": 50, "height": 20}, "properties": {}},
        ]
        nodes2 = [
            {"id": "1", "role": "button", "name": "Dup", "visible": True, "enabled": False,
             "bounds": {"x": 0, "y": 0, "width": 50, "height": 20}, "properties": {}},
            {"id": "2", "role": "button", "name": "Dup", "visible": False, "enabled": False,
             "bounds": {"x": 0, "y": 0, "width": 50, "height": 20}, "properties": {}},
            {"id": "3", "role": "button", "name": "Stay", "visible": True, "enabled": True,
             "bounds": {"x": 0, "y": 40, "width": 50, "height": 20}, "properties": {}},
            {"id": "4", "role": "button", "name": "Added", "visible": True, "enabled": True,
             "bounds": {"x": 0, "y": 80, "width": 50, "height": 20}, "properties": {}},
        ]
        raw1 = {"snapshot_id": "s1", "nodes": nodes1}
        raw2 = {"snapshot_id": "s2", "nodes": nodes2}

        full_c1 = snapshot_engine.build_compact_snapshot(raw1, generation=1, viewport=(400, 800))
        refs_c1 = snapshot_engine.build_compact_snapshot(raw1, generation=1, viewport=(400, 800), refs_only=True)
        self.assertEqual(full_c1["_identity_to_ref"], refs_c1["_identity_to_ref"])
        self.assertEqual(full_c1["_next_ref_counter"], refs_c1["_next_ref_counter"])

        prev = {
            "generation": 1, "snapshot_id": "s1", "raw": raw1, "compact": full_c1,
            "viewport": (400, 800),
            "identity_to_ref": full_c1["_identity_to_ref"],
            "next_ref_counter": full_c1["_next_ref_counter"],
        }
        diff_full = snapshot_engine.diff_snapshots(prev, raw2, curr_generation=2, curr_viewport=(400, 800), include_compact=True)
        diff_fast = snapshot_engine.diff_snapshots(prev, raw2, curr_generation=2, curr_viewport=(400, 800), include_compact=False)
        self.assertGreaterEqual(diff_full["counts"]["unchanged"], 0)
        self.assertGreaterEqual(diff_fast["counts"]["unchanged"], 0)
        self.assertEqual(diff_full["counts"], diff_fast["counts"])
        self.assertEqual(diff_full["added"], diff_fast["added"])
        self.assertEqual(diff_full["modified"], diff_fast["modified"])
        self.assertNotIn("text", diff_fast.get("_compact_internal") or {})

    def test_settling_mode_target_has_child_after_action_at_and_sibling_quarantine(self):
        self.assertIn("has_child", settling._RELATIONAL_SELECTOR_KEYS)

        # Sibling-ordinal identity key ignores global index shifts caused by inserted toast/banner
        btn_a = {"id": "10", "parent_id": "root", "role": "button", "name": "Submit", "bounds": {"x": 10, "y": 50, "width": 80, "height": 30}}
        btn_b = {"id": "11", "parent_id": "root", "role": "button", "name": "Submit", "bounds": {"x": 10, "y": 50, "width": 80, "height": 30}}
        self.assertEqual(settling._node_identity_key(btn_a, 1), settling._node_identity_key(btn_b, 9))

        # mode="target" skips native_idle and waits for target stability rather than falling back to quiet
        native_idle_calls = []
        polls = [0]
        target_y = [100, 120, 140, 140, 140, 140]

        def read_tree():
            y = target_y[min(polls[0], len(target_y) - 1)]
            polls[0] += 1
            return {
                "nodes": [{
                    "id": "t1", "role": "button", "name": "Save", "visible": True, "enabled": True,
                    "bounds": {"x": 20, "y": y, "width": 80, "height": 30}, "properties": {"clickable": True},
                }]
            }

        now = [1000.0]

        def mono():
            return now[0]

        def slp(dt):
            now[0] += max(0.0, float(dt))

        with patch("settling.time.monotonic", side_effect=mono), patch("settling.time.sleep", side_effect=slp):
            res = settling.settle_ui(
                read_tree,
                quiet_ms=150,
                timeout_ms=2000,
                mode="target",
                target_selector={"name": "Save"},
                native_status_fn=lambda: native_idle_calls.append(1) or {"idle": True, "quiet_ms": 999},
                after_action_at=1000.0,
            )
        self.assertEqual(native_idle_calls, [], "mode='target' must never short-circuit via native_idle")
        self.assertTrue(res["settled"])
        self.assertEqual(res["reason"], "target_stable")

    def test_batch_stop_on_error_marks_remaining_steps_skipped_and_deep_copies_status(self):
        class _FailDrv:
            def capabilities(self):
                return {"tree.snapshot", "pointer.click"}

            def execute(self, cmd, params):
                if cmd == "pointer.click":
                    raise LookupError("missing target")
                return {"nodes": []}

        sess = Mock(size=(200, 200), deadline=time.monotonic() + 120, target="linux")
        auto = automation.Automation(sess, _FailDrv())
        st, rep = auto.execute(
            {
                "request_id": "b1",
                "policy": "stop_on_error",
                "steps": [
                    {"command": "tree.snapshot", "params": {}},
                    {"command": "pointer.click", "params": {"x": 10, "y": 10}},
                    {"command": "tree.snapshot", "params": {}},
                ],
            },
            batch=True,
        )
        self.assertNotEqual(st, 200, rep)
        status_doc = auto.action_status("b1")
        self.assertEqual(status_doc["steps"][2]["state"], "skipped")
        # Deep copy protection on action_status()
        status_doc["steps"][0]["state"] = "mutated"
        self.assertNotEqual(auto.action_status("b1")["steps"][0]["state"], "mutated")


class Commit2TransportAndMcpTests(unittest.TestCase):
    def test_live_decode_frame_header_and_lazy_delta(self):
        if Image is None:
            self.skipTest("Pillow required")
        enc = live.FrameEncoder()
        f1 = enc.encode(_tiny_png(120, 120), 120, 70, lazy_delta=True)
        buf = io.BytesIO()
        im2 = Image.new("RGB", (120, 120), (30, 60, 90))
        for x in range(10, 30):
            for y in range(10, 30):
                im2.putpixel((x, y), (250, 20, 20))
        im2.save(buf, "PNG")
        f2 = enc.encode(buf.getvalue(), 120, 70, lazy_delta=True)
        self.assertIsNone(f2.get("delta"), "lazy_delta=True must defer delta encoding until requested")
        self.assertIsNotNone(f2.get("delta_box"))
        frame2 = live.Frame(
            2,
            1,
            size=f2["size"],
            image=f2.get("image"),
            key_bytes=f2.get("key_bytes"),
            mime=f2.get("mime", "image/jpeg"),
            delta=f2.get("delta"),
            delta_box=f2.get("delta_box"),
            tile_boxes=f2.get("tile_boxes"),
            captured=time.monotonic(),
            capture_ms=1.0,
            quality=70,
        )
        delta = frame2.delta_for("jpeg")
        self.assertIsNotNone(delta)
        self.assertEqual(delta[5], "image/jpeg")
        self.assertTrue(delta[4].startswith(b"\xff\xd8"))

        wire = live.encode_frame({"seq": 2, "kind": "key"}, b"PAYLOAD_BYTES")
        header, payload_offset = live.decode_frame_header(wire)
        self.assertEqual(header["seq"], 2)
        self.assertEqual(header["kind"], "key")
        self.assertEqual(wire[payload_offset:], b"PAYLOAD_BYTES")

    def test_live_ws_validates_auth_and_deadline_before_consuming_ticket(self):
        import hashlib

        token = "a" * 64
        digest = hashlib.sha256(token.encode()).hexdigest()

        class _DummyDrv:
            def capabilities(self):
                return {"tree.snapshot"}

            def capture(self):
                return _tiny_png(64, 64)

            def execute(self, cmd, params):
                return {"nodes": []}

        srv = session_mod.Session(digest, _DummyDrv(), "linux", _DummyDrv())
        srv.size = (64, 64)
        srv.deadline = time.monotonic() + 60.0
        minted_ticket = srv.live.issue_ws_ticket()["ticket"]
        worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            # 0. Unauthenticated probe must get 401 BEFORE disclosing 409 session mismatch or 410 expiry!
            conn0 = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn0.request(
                    "GET",
                    "/v2/live/ws?ticket=bad&viewer=v1",
                    headers={"X-UI-Session-ID": "wrong-session", "Upgrade": "websocket", "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
                )
                r0 = conn0.getresponse()
                r0.read()
                self.assertEqual(r0.status, 401)
            finally:
                conn0.close()

            # 1. Missing Upgrade header with valid minted ticket -> 426 without consuming ticket
            conn = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn.request(
                    "GET",
                    f"/v2/live/ws?ticket={minted_ticket}&viewer=v1",
                    headers={"Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="},
                )
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 426)
            finally:
                conn.close()
            self.assertTrue(srv.live.has_ws_ticket(minted_ticket), "426 must not consume one-shot WS ticket")

            # 2. Mismatched X-UI-Session-ID with valid minted ticket -> 409 without consuming ticket
            conn_sid = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn_sid.request(
                    "GET",
                    f"/v2/live/ws?ticket={minted_ticket}&viewer=v1",
                    headers={
                        "X-UI-Session-ID": "wrong-session",
                        "Upgrade": "websocket",
                        "Connection": "Upgrade",
                        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                    },
                )
                resp_sid = conn_sid.getresponse()
                resp_sid.read()
                self.assertEqual(resp_sid.status, 409)
            finally:
                conn_sid.close()
            self.assertTrue(srv.live.has_ws_ticket(minted_ticket), "409 must not consume one-shot WS ticket")

            # 3. Expired session deadline with valid Bearer token -> 410 without consuming ticket
            srv.deadline = time.monotonic() - 5.0
            conn2 = HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn2.request(
                    "GET",
                    f"/v2/live/ws?ticket={minted_ticket}&viewer=v1",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Upgrade": "websocket",
                        "Connection": "Upgrade",
                        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
                        "Sec-WebSocket-Version": "13",
                    },
                )
                resp2 = conn2.getresponse()
                resp2.read()
                self.assertEqual(resp2.status, 410)
            finally:
                conn2.close()
            self.assertTrue(srv.live.has_ws_ticket(minted_ticket), "410 must not consume one-shot WS ticket")
        finally:
            srv.shutdown()
            srv.server_close()
            worker.join(timeout=2)

    def test_agent_keep_alive_pool_ttl_and_command_timeout(self):
        pool = agent._KeepAlivePool("http", "127.0.0.1", 8080)
        fake_conn = Mock()
        fake_conn.sock = Mock()
        pool.release(fake_conn)
        with pool._lock:
            pool._idle[0] = (fake_conn, time.monotonic() - (pool.IDLE_TTL_S + 5.0))
        with patch.object(pool, "_new_connection", return_value="FRESH_CONN"):
            got = pool.acquire(timeout=5.0)
        self.assertEqual(got, ("FRESH_CONN", False))
        fake_conn.close.assert_called_once()

        with tempfile.TemporaryDirectory() as td:
            tok = Path(td) / "tok"
            tok.write_text("a" * 64, encoding="utf-8")
            cli = agent.Client({"transport": "local", "url": "http://127.0.0.1:9"}, tok, timeout=30)
            self.addCleanup(cli.close)
            t_wait = cli.command_timeout("element.click", {"wait_settled_ms": 40000})
            self.assertGreaterEqual(t_wait, 50)

    def test_mcp_safe_client_error_and_concurrent_per_device_fifo(self):
        err = agent.ClientError(
            "secret leak http://internal",
            503,
            {
                "request_id": "req-99",
                "error": {
                    "code": "busy",
                    "message": "RAW SECRET MESSAGE",
                    "retryable": True,
                    "retry_after_ms": 250,
                    "details": {"reason": "locked", "secret_token": "DO_NOT_LEAK"},
                },
            },
        )
        safe = mcp_server._safe_mcp_client_error(err)
        self.assertEqual(safe["code"], "busy")
        self.assertEqual(safe["request_id"], "req-99")
        self.assertTrue(safe["retryable"])
        self.assertEqual(safe["retry_after_ms"], 250)
        self.assertEqual(safe["details"], {"reason": "locked"})
        self.assertNotIn("RAW SECRET MESSAGE", json.dumps(safe))
        self.assertNotIn("DO_NOT_LEAK", json.dumps(safe))

        events: list[str] = []
        dev1_started = threading.Event()
        dev2_started = threading.Event()

        class _FakeMCP(mcp_server.MCP):
            def __init__(self):
                self.phase = "ready"
                self.sessions = Mock()

            def invoke(self, name, arguments):
                dev = arguments.get("device", "")
                step = arguments.get("step", "")
                events.append(f"start:{dev}:{step}")
                if dev == "d1" and step == "1":
                    dev1_started.set()
                    dev2_started.wait(timeout=2.0)
                elif dev == "d2" and step == "1":
                    dev2_started.set()
                    dev1_started.wait(timeout=2.0)
                events.append(f"end:{dev}:{step}")
                return {"content": [{"type": "text", "text": json.dumps({"ok": True, "dev": dev, "step": step})}], "isError": False}

        req_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ui_snapshot", "arguments": {"device": "d1", "step": "1"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ui_snapshot", "arguments": {"device": "d1", "step": "2"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ui_snapshot", "arguments": {"device": "d2", "step": "1"}}}),
        ]
        src = io.BytesIO(("\n".join(req_lines) + "\n").encode("utf-8"))
        sink = io.BytesIO()
        _FakeMCP().serve(src, sink)
        self.assertTrue(dev1_started.is_set() and dev2_started.is_set(), "different devices must run concurrently")
        self.assertLess(events.index("end:d1:1"), events.index("start:d1:2"), "same device must remain strictly FIFO")
        replies = [json.loads(line) for line in sink.getvalue().decode("utf-8").strip().splitlines()]
        self.assertEqual({r["id"] for r in replies}, {1, 2, 3})

    def test_ui_sdk_wait_assert_ref_parity_and_session_group_atomic_file(self):
        fake_client = Mock()
        ui = ui_sdk.LiveUI(fake_client)
        ui.action = Mock(return_value={"ok": True})
        ui.wait(ref="e3", index=1, snapshot_id="s9", state="visible", timeout_ms=2000)
        args = ui.action.call_args_list[-1].args
        self.assertEqual(args[0], "element.wait")
        self.assertEqual(args[1]["ref"], "e3")
        self.assertEqual(args[1]["index"], 1)
        self.assertEqual(args[1]["snapshot_id"], "s9")

        ui.assert_element(id="btn_ok", state="enabled")
        args2 = ui.action.call_args_list[-1].args
        self.assertEqual(args2[0], "element.assert")
        self.assertEqual(args2[1]["id"], "btn_ok")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "secret.txt"
            session_group._write_private_file(p, "top-secret")
            self.assertEqual(p.read_text(encoding="utf-8"), "top-secret")
            if os.name != "nt":
                self.assertEqual(p.stat().st_mode & 0o777, 0o600)


class Commit3DesktopAndLinuxTests(unittest.TestCase):
    def test_x11_load_cdll_rejects_empty_and_error_handler_catches_errors(self):
        self.assertIsNone(x11_native._load_cdll(""))
        self.assertIsNone(x11_native._load_cdll("   "))
        x11_native._clear_x11_error(12345)
        fake_ev = x11_native._XErrorEvent()
        fake_ev.display = 12345
        fake_ev.error_code = 10  # BadAccess
        fake_ev.request_code = 130
        fake_ev.minor_code = 1
        x11_native._x11_error_callback(12345, x11_native.ctypes.pointer(fake_ev))
        self.assertEqual(x11_native._pop_x11_error(12345), 10)
        self.assertIsNone(x11_native._pop_x11_error(12345))

    def test_desktop_linux_atspi_per_app_resilience_and_same_app_popups(self):
        class _StateSet:
            def __init__(self, states):
                self._s = set(states)

            def contains(self, st):
                return st in self._s

        class _Rect:
            def __init__(self, x, y, w, h):
                self.x, self.y, self.width, self.height = x, y, w, h

        class _Acc:
            def __init__(self, name, role, states, children=(), rect=(0, 0, 100, 40), fail_children=False):
                self.name = name
                self._role = role
                self._states = states
                self._children = list(children)
                self._rect = _Rect(*rect)
                self._fail = fail_children

            def get_name(self):
                return self.name

            def getRole(self):
                return self._role

            def getRoleName(self):
                return self._role

            def getState(self):
                return _StateSet(self._states)

            def getChildAtIndex(self, i):
                return self._children[i]

            @property
            def childCount(self):
                if self._fail:
                    raise RuntimeError("dead D-Bus peer")
                return len(self._children)

            def queryComponent(self):
                rect = self._rect

                class _Comp:
                    def getExtents(self, _coord):
                        return rect

                return _Comp()

            def queryText(self):
                raise NotImplementedError

            def queryValue(self):
                raise NotImplementedError

            def get_process_id(self):
                return 1234

            def getApplication(self):
                return self

        class _FakeAtspi:
            class StateType:
                ACTIVE = 1
                SHOWING = 2
                VISIBLE = 3
                SENSITIVE = 4
                ENABLED = 5
                FOCUSED = 6
                FOCUSABLE = 7
                CHECKED = 8
                SELECTED = 9
                EDITABLE = 10
                MODAL = 11

            class CoordType:
                SCREEN = 0

            class Cache:
                DEFAULT = 1
                ALL = 2

            @staticmethod
            def role_get_name(r):
                return str(r)

        S = _FakeAtspi.StateType
        popup_btn = _Acc("PopupItem", "menu item", {S.SHOWING, S.VISIBLE, S.ENABLED}, rect=(50, 60, 80, 24))
        popup_win = _Acc("Dropdown", "window", {S.SHOWING, S.VISIBLE}, children=[popup_btn], rect=(40, 50, 120, 80))
        main_btn = _Acc("MainBtn", "push button", {S.SHOWING, S.VISIBLE, S.ENABLED}, rect=(10, 10, 80, 24))
        main_win = _Acc("MainWin", "frame", {S.ACTIVE, S.SHOWING, S.VISIBLE}, children=[main_btn], rect=(0, 0, 400, 300))
        good_app = _Acc("GoodApp", "application", set(), children=[main_win, popup_win])
        broken_app = _Acc("DeadApp", "application", set(), fail_children=True)
        desk = _Acc("desktop", "desktop", set(), children=[broken_app, good_app])

        fake_pyatspi = types.ModuleType("pyatspi")
        fake_pyatspi.Atspi = _FakeAtspi
        fake_pyatspi.Registry = Mock(getDesktop=lambda _i: desk)
        fake_pyatspi.ROLE_PASSWORD_TEXT = "password text"
        fake_pyatspi.STATE_ACTIVE = S.ACTIVE
        fake_pyatspi.STATE_SHOWING = S.SHOWING
        fake_pyatspi.STATE_VISIBLE = S.VISIBLE
        fake_pyatspi.STATE_SENSITIVE = S.SENSITIVE
        fake_pyatspi.STATE_ENABLED = S.ENABLED
        fake_pyatspi.STATE_FOCUSED = S.FOCUSED
        fake_pyatspi.STATE_FOCUSABLE = S.FOCUSABLE
        fake_pyatspi.STATE_CHECKED = S.CHECKED
        fake_pyatspi.STATE_SELECTED = S.SELECTED
        fake_pyatspi.STATE_EDITABLE = S.EDITABLE
        fake_pyatspi.STATE_MODAL = S.MODAL
        fake_pyatspi.DESKTOP_COORDS = 0
        fake_gi = types.ModuleType("gi")
        fake_gi.require_version = lambda *_a: None
        fake_repo = types.ModuleType("gi.repository")
        fake_repo.Atspi = _FakeAtspi
        fake_gi.repository = fake_repo

        with patch.dict(sys.modules, {"pyatspi": fake_pyatspi, "gi": fake_gi, "gi.repository": fake_repo}):
            result = desktop_linux_atspi.linux_tree(limit=100, persistent=True)
        names = [n["name"] for n in result["nodes"]]
        self.assertIn("MainBtn", names)
        self.assertIn("PopupItem", names, "same-app SHOWING popup must be preserved after active window")

    def test_linux_empty_clipboard_returns_empty_string(self):
        drv = object.__new__(desktop_driver.DesktopDriver)
        drv.target = "linux"
        drv.win = None
        drv.mac = None
        drv.x11 = None
        with patch.object(desktop_driver, "os_command", side_effect=RuntimeError("target UTF8_STRING not available")):
            self.assertEqual(drv.clipboard_read(), "")


class Commit4AndroidAndRemoteTests(unittest.TestCase):
    def test_adb_wire_eof_without_exit_packet_raises_and_wall_deadline(self):
        class _FakeSock:
            def __init__(self, payload: bytes):
                self._buf = bytearray(payload)
                self.timeouts = []

            def settimeout(self, t):
                self.timeouts.append(t)

            def sendall(self, _data):
                pass

            def recv(self, n):
                if not self._buf:
                    return b""
                out = bytes(self._buf[:n])
                del self._buf[:n]
                return out

            def close(self):
                pass

        # Frame pkt_id=1 (stdout "hello") then immediate EOF with NO pkt_id=3 exit frame!
        truncated_v2 = struct.pack("<BI", 1, 5) + b"hello"
        fake_sock = _FakeSock(truncated_v2)
        with patch.object(adb_wire, "_open_transport", return_value=fake_sock), \
             patch.object(adb_wire, "_send_cmd", return_value=None):
            with self.assertRaises(adb_wire.AdbWireUnavailable):
                adb_wire.shell_v2("emu-5554", "echo hi", timeout=5.0)

        # Valid pkt_id=1 + pkt_id=3 (exit code 0) succeeds cleanly
        valid_v2 = struct.pack("<BI", 1, 5) + b"hello" + struct.pack("<BI", 3, 1) + bytes([0])
        fake_sock2 = _FakeSock(valid_v2)
        with patch.object(adb_wire, "_open_transport", return_value=fake_sock2), \
             patch.object(adb_wire, "_send_cmd", return_value=None):
            rc, out, err = adb_wire.shell_v2("emu-5554", "echo hi", timeout=5.0)
            self.assertEqual((rc, out, err), (0, b"hello", b""))

    def test_mobile_pointer_never_double_replays_after_wire_execution(self):
        android = object.__new__(mobile.Android)
        android.adb = ("adb", "-s", "emu-5554")
        # Non-zero exit from adb_wire raises RuntimeError instead of replaying CLI
        with patch("adb_wire.shell_v2", return_value=(1, b"", b"failed")):
            with self.assertRaises(RuntimeError):
                android.pointer("click", [(50, 60)], 0.0)
        # TimeoutError after wire dispatch also raises instead of replaying CLI
        with patch("adb_wire.shell_v2", side_effect=TimeoutError("timed out")):
            with self.assertRaises(RuntimeError):
                android.pointer("click", [(50, 60)], 0.0)
        # AdbWireUnavailable (e.g. UI_TEST_ADB_WIRE=0) cleanly falls back to CLI adb!
        cli_calls = []
        with patch.dict(os.environ, {"UI_TEST_ADB_WIRE": "0"}), \
             patch.object(mobile, "output", side_effect=lambda *a, **kw: cli_calls.append(a) or b""):
            android.pointer("click", [(50, 60)], 0.0)
        self.assertEqual(cli_calls, [("adb", "-s", "emu-5554", "shell", "input tap 50 60")])

    def test_android_a11y_daemon_clean_error_keeps_socket_and_avoids_action_outcome_unknown(self):
        daemon = object.__new__(mobile_driver.AndroidAccessibilityDaemon)
        daemon.token = "tok"
        daemon.enabled = True
        daemon.device = "emu-5554"
        daemon._proc = Mock(poll=lambda: None)
        disconnected = [False]
        daemon._disconnect = lambda: disconnected.__setitem__(0, True)
        daemon._sock = Mock()
        daemon._wfile = Mock()
        daemon._rfile = Mock(readline=lambda _cap: b'{"ok":false,"error":"unknown_key"}\n')
        # Clean {"ok":false} from healthy daemon must raise RuntimeError (NOT CommandError action_outcome_unknown)
        # and must NOT tear down the healthy socket!
        with self.assertRaises(RuntimeError) as ctx:
            daemon._send("key name=KEYCODE_BAD", timeout=2.0)
        self.assertIn("unknown_key", str(ctx.exception))
        self.assertFalse(disconnected[0], "healthy daemon JSON error must not disconnect socket")

    def test_android_a11y_daemon_io_lock_serializes_concurrent_requests(self):
        daemon = object.__new__(mobile_driver.AndroidAccessibilityDaemon)
        daemon.token = "tok"
        daemon.enabled = True
        daemon.device = "emu-5554"
        daemon._proc = Mock(poll=lambda: None)
        in_flight = [0]
        overlap_detected = [False]

        class _FakeRfile:
            def __init__(self):
                self.replies = []

            def readline(self, _cap):
                return self.replies.pop(0)

        class _FakeWfile:
            def __init__(self, rf):
                self.rf = rf

            def write(self, data: bytes):
                in_flight[0] += 1
                if in_flight[0] > 1:
                    overlap_detected[0] = True
                time.sleep(0.01)
                cmd = data.decode().split()[1]
                self.rf.replies.append((json.dumps({"ok": True, "cmd": cmd}) + "\n").encode())
                in_flight[0] -= 1

            def flush(self):
                pass

        class _FakeSock:
            def settimeout(self, _t):
                pass

        rf = _FakeRfile()
        daemon._rfile = rf
        daemon._wfile = _FakeWfile(rf)
        daemon._sock = _FakeSock()

        results = []

        def worker(cmd):
            results.append((cmd, daemon._send(cmd, timeout=2.0)))

        t1 = threading.Thread(target=worker, args=("windows",))
        t2 = threading.Thread(target=worker, args=("snapshot",))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertFalse(overlap_detected[0], "_io_lock must prevent concurrent socket interleaving")
        self.assertEqual({(c, r["cmd"]) for c, r in results}, {("windows", "windows"), ("snapshot", "snapshot")})

    def test_mobile_driver_scroll_caches_screen_dimensions_and_invalidates_on_rotate(self):
        drv = object.__new__(mobile_driver.MobileDriver)
        drv.target = "android"
        drv.legacy = Mock()
        drv.legacy.capture.return_value = _tiny_png(1080, 2400)
        drv.a11y_daemon = None
        drv._cached_screen_size = None

        self.assertEqual(drv._screen_dimensions(), (1080, 2400))
        self.assertEqual(drv._screen_dimensions(), (1080, 2400))
        self.assertEqual(drv.legacy.capture.call_count, 1, "second call must hit _cached_screen_size")

        drv._cached_screen_size = None
        self.assertEqual(drv._screen_dimensions(), (1080, 2400))
        self.assertEqual(drv.legacy.capture.call_count, 2)

    def test_remote_device_xor_mask_fragmented_ping_and_json_redaction(self):
        mask = b"\x37\xfa\x21\x3d"
        for length in (0, 1, 3, 4, 7, 15, 16, 17, 1023, 4097):
            data = bytes((i * 31) & 0xFF for i in range(length))
            expected = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            self.assertEqual(remote_device._xor_mask(data, mask), expected)

        # Fragmented binary message interleaved with a Ping control frame (RFC 6455 §5.4)
        async def _check_frag():
            reader = asyncio.StreamReader()
            f1 = bytes([0x02, 0x03]) + b"abc"
            ping = bytes([0x89, 0x02]) + b"hi"
            f2 = bytes([0x80, 0x03]) + b"def"
            reader.feed_data(f1 + ping + f2)
            reader.feed_eof()
            pings = []

            async def _on_ping(data: bytes) -> None:
                pings.append(data)

            op, payload = await remote_device._ws_read_frame(reader, expect_masked=False, on_ping=_on_ping)
            self.assertEqual(op, 2)
            self.assertEqual(payload, b"abcdef")
            self.assertEqual(pings, [b"hi"])

        asyncio.run(_check_frag())

        scrubbed = remote_device.redact_remote_secrets('{"token": "abc123SECRET", "relay_token":"xyz999"}')
        self.assertNotIn("abc123SECRET", scrubbed)
        self.assertNotIn("xyz999", scrubbed)

    def test_device_isolation_own_pid_and_readonly_inspect(self):
        with patch("device_isolation.subprocess.run", side_effect=AssertionError("own PID must not fork ps")):
            self.assertTrue(device_isolation._is_process_alive(os.getpid()))

        with tempfile.TemporaryDirectory() as td:
            store = device_isolation.DeviceLockStore(state_dir=Path(td))
            with patch.object(store, "_save_state", side_effect=AssertionError("inspect must not write when unchanged")):
                self.assertIsNone(store.inspect("android:emu-1")["lease"])
                self.assertEqual(store.list_reservations(), [])


class Commit5IosImprovementsTests(unittest.TestCase):
    def test_x86sim_post_rotation_click_and_swipe_never_503(self):
        calls = []
        state = {"orient": "portrait"}

        def run(*args, timeout=30, retryable=False, stdin=None):
            calls.append(args)
            if args[0] == "orientation":
                return state["orient"] + "\n"
            if args[0] == "rotate":
                state["orient"] = "landscapeLeft"
                return ""
            if args[0] == "screenshot":
                Path(args[1]).write_bytes(_tiny_png(1704, 786))
                return ""
            return ""

        drv = object.__new__(ios_x86sim.X86Sim)
        drv.device = "ci-dev"
        drv.app_ids = frozenset({"dev.example.app"})
        drv.install_paths = {}
        drv.secure_field_ids = frozenset()
        drv.direct_tap = False
        drv.viewport = (393, 852)
        drv.capture_size = (786, 1704)
        drv._run = run

        def fake_snap(*, native_details=False, timeout=30, retry=True):
            drv.viewport = (852, 393) if "landscape" in state["orient"].lower() else (393, 852)
            return {"schema": 1, "phone": "ci-dev", "screen": list(drv.viewport), "front": ["dev.example.app"], "elements": []}

        drv._snapshot = fake_snap
        with patch("ios_x86sim.sleep", lambda _s: None):
            rot = drv.execute("device.rotate", {"direction": "left", "wait_settled_ms": 500})
        self.assertTrue(rot["verified"])
        self.assertIsNone(drv.capture_size, "preserves #140 contract: capture_size cleared on rotate")

        click_res = drv.execute("pointer.click", {"x": 500, "y": 200})
        self.assertTrue(click_res["ok"])
        self.assertIsNone(drv.capture_size)

        swipe_res = drv.execute("pointer.swipe", {"x": 500, "y": 200, "end_x": 100, "end_y": 200})
        self.assertTrue(swipe_res["ok"])
        self.assertEqual(drv.capture_size, (1704, 786))
        self.assertEqual(calls[-1], ("swipe", "1000", "400", "200", "400", "400"))

    def test_x86sim_orientation_requires_both_axis_and_viewport(self):
        drv = object.__new__(ios_x86sim.X86Sim)
        drv.device = "ci-dev"
        drv.viewport = (393, 852)
        snaps = [0]

        def fake_snap(*, native_details=False, timeout=30, retry=True):
            snaps[0] += 1
            drv.viewport = (393, 852) if snaps[0] == 1 else (852, 393)
            return {"schema": 1, "screen": list(drv.viewport), "elements": []}

        drv._snapshot = fake_snap
        drv._current_orientation = lambda: "landscape_left"
        with patch("ios_x86sim.sleep", lambda _s: None):
            orient, verified = drv._wait_orientation_settled("landscape", wait_ms=2000)
        self.assertTrue(verified)
        self.assertEqual(orient, "landscape_left")
        self.assertEqual(snaps[0], 2, "must not return early on stale portrait viewport")
        self.assertEqual(drv.viewport, (852, 393))

    def test_x86sim_ref_shift_fallback_by_oid_in_replace_text(self):
        calls = []
        snaps = [0]

        def run(*args, timeout=30, retryable=False, stdin=None):
            calls.append(args)
            return ""

        drv = object.__new__(ios_x86sim.X86Sim)
        drv.device = "ci-dev"
        drv.app_ids = frozenset({"dev.example.app"})
        drv.secure_field_ids = frozenset()
        drv.viewport = (393, 852)
        drv.capture_size = (786, 1704)
        drv._run = run

        def fake_snap(*, native_details=False, timeout=30, retry=True):
            snaps[0] += 1
            if snaps[0] == 1:
                return {
                    "schema": 1, "phone": "ci-dev", "front": ["dev.example.app"], "locked": False,
                    "elements": [{"ref": "e5", "app": "dev.example.app", "pid": 42, "oid": "0xabc", "role": "textfield", "focused": False, "value": "old", "frame": [10, 100, 200, 40]}],
                }
            val = "hello" if snaps[0] >= 3 else "old"
            return {
                "schema": 1, "phone": "ci-dev", "front": ["dev.example.app"], "locked": False,
                "elements": [{"ref": "e35", "app": "dev.example.app", "pid": 42, "oid": "0xabc", "role": "textfield", "focused": True, "value": val, "frame": [10, 100, 200, 40]}],
            }

        drv._snapshot = fake_snap
        drv._native_focus = lambda snap, field, **kw: {"focused": True, "text_input": True, "kind": "textfield", "oid": field["oid"], "value": field["value"]}
        with patch("ios_x86sim.sleep", lambda _s: None):
            res = drv.replace_text({"text": "hello"}, target={"id": "e5", "owner_app": "dev.example.app"})
        self.assertEqual(res, {"ok": True, "verified": True, "method": "native"})
        self.assertIn(("type", "--into", "@e35", "--clear", "--after", "none", "hello"), calls)

    def test_rsd_loopback_forwarder_fast_close_zero_resource_warnings(self):
        async def _run():
            closed_event = asyncio.Event()

            class _SlowCloseRemote:
                def __init__(self, r, w):
                    self.reader = r
                    self.writer = w

                async def close(self):
                    closed_event.set()
                    await asyncio.sleep(5.0)

            async def _noop(r, w):
                with suppress(Exception):
                    await r.read(16)
                w.close()
                await w.wait_closed()

            backend = await asyncio.start_server(_noop, "127.0.0.1", 0)
            bport = backend.sockets[0].getsockname()[1]

            class _MockRsd:
                async def create_service_connection(self, _p):
                    r, w = await asyncio.open_connection("127.0.0.1", bport)
                    return _SlowCloseRemote(r, w)

            try:
                fwd = ios_native_driver.RsdLoopbackForwarder(_MockRsd(), 58199)
                await fwd.start()
                r, w = await asyncio.open_connection("127.0.0.1", fwd.local_port)
                w.write(b"ping")
                await w.drain()
                w.write_eof()
                await asyncio.wait_for(closed_event.wait(), timeout=2.0)
                t0 = time.monotonic()
                await fwd.close()
                elapsed = time.monotonic() - t0
                w.close()
                with suppress(OSError):
                    await w.wait_closed()
                self.assertLess(elapsed, 1.0, f"close() took {elapsed:.2f}s (expected <1.0s)")
            finally:
                backend.close()
                await backend.wait_closed()

        asyncio.run(_run())

    def test_ios_xctest_driver_close_closes_client(self):
        drv = object.__new__(ios_xctest.IosXCTestDriver)
        drv.client = Mock()
        drv.mobile = Mock()
        drv.close()
        drv.client.close.assert_called_once()
        drv.mobile.close.assert_called_once()

    def test_ios_physical_driver_cancels_timed_out_future_and_self_heals_hid(self):
        lt = ios_physical_driver._AsyncLoopThread(name="test-ios-loop")
        cancelled = threading.Event()

        async def _hang():
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        try:
            with self.assertRaises(TimeoutError):
                lt.run(_hang(), timeout=0.05)
            self.assertTrue(cancelled.wait(timeout=1.0), "timed-out coroutine must be cancelled on loop")
        finally:
            lt.stop()

        drv = object.__new__(ios_physical_driver.RemotePhysicalIosDriver)
        closed_hid = [False]

        class _BrokenHid:
            async def tap_point(self, *_a, **_kw):
                raise ConnectionResetError("HID dropped")

        async def _ensure():
            return _BrokenHid()

        async def _close():
            closed_hid[0] = True

        drv._async_ensure_hid = _ensure
        drv._async_close_hid = _close
        with self.assertRaises(ConnectionResetError):
            asyncio.run(drv._async_native_tap(10, 20, viewport=(400, 800), count=1, hold_s=0.05))
        self.assertTrue(closed_hid[0], "failed HID call must close & reset warm HID session")

    def test_ios_axe_dismiss_keyboard_scoped_case_insensitive_and_single_observe_device_info(self):
        sim = object.__new__(ios_axe.AxeSimulator)
        sim.viewport = (393, 852)
        sim.capture_size = (1179, 2556)
        sim._device_meta_cache = {"model": "iPhone 16", "os_version": "26.0", "arch": "arm64"}
        sim.mobile = Mock(device="SIM-1")
        sim.capabilities = lambda: {"tree.snapshot"}
        sim._pid_map = lambda **kw: {}

        obs_count = [0]

        def fake_obs(*args, **kwargs):
            obs_count[0] += 1
            return [{"role": "AXApplication", "frame": {"x": 0, "y": 0, "width": 393, "height": 852}}]

        sim.observe = fake_obs
        info = sim.device_info()
        self.assertEqual(info["orientation"], "portrait")
        self.assertEqual(obs_count[0], 1)

        kb_tree_roots = [{
            "role": "AXApplication",
            "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
            "children": [
                # Sheet Dismiss button well ABOVE the keyboard -> MUST NOT be tapped!
                {"role": "AXButton", "AXLabel": "Dismiss", "frame": {"x": 20, "y": 100, "width": 80, "height": 40}},
                # Top-bar Search button -> MUST NOT be tapped!
                {"role": "AXButton", "AXLabel": "Search", "frame": {"x": 280, "y": 60, "width": 80, "height": 40}},
                # Software keyboard keys + lowercase "return" (iOS 26 #158)
                {"role": "AXButton", "AXLabel": "q", "frame": {"x": 5, "y": 560, "width": 35, "height": 44}},
                {"role": "AXButton", "AXLabel": "w", "frame": {"x": 45, "y": 560, "width": 35, "height": 44}},
                {"role": "AXButton", "AXLabel": "e", "frame": {"x": 85, "y": 560, "width": 35, "height": 44}},
                {"role": "AXButton", "AXLabel": "r", "frame": {"x": 125, "y": 560, "width": 35, "height": 44}},
                {"role": "AXButton", "AXLabel": "return", "frame": {"x": 300, "y": 720, "width": 88, "height": 44}},
            ],
        }]
        no_kb_roots = [{"role": "AXApplication", "frame": {"x": 0, "y": 0, "width": 393, "height": 852}, "children": []}]
        taps = []
        sim.axe = lambda *a, **kw: taps.append(a) or b"{}"
        sim.observe = Mock(side_effect=[kb_tree_roots, no_kb_roots])
        with patch("ios_axe.time.sleep", lambda _s: None):
            res = sim.dismiss_keyboard()
        self.assertEqual(res, {"dismissed": True, "was_visible": True, "method": "key:Return"})
        self.assertEqual(taps, [("tap", "-x", "344", "-y", "742")])


if __name__ == "__main__":
    unittest.main()
