"""Comprehensive regression test suite for GitHub Issues #85, #86, #87, #88, and #89."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import plistlib
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import Client, ClientError, TRANSIENT_RETRYABLE_READS
from contract import COMMANDS, CommandError, validate
from ios_physical_driver import RemotePhysicalIosDriver
from ios_remote import IosPairingRecordStore
from ios_x86sim import X86Sim, classify_remote_picker
from mobile_driver import MobileDriver
import session as session_mod
import session_group as sg


def _make_executable_script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


class TestIssue85LinuxX86SimBackend(unittest.TestCase):
    def test_selected_x86sim_platform_and_flag_validation(self) -> None:
        # Default iOS on Linux returns None (preserving macOS CoreSimulator negative control!)
        self.assertIsNone(session_mod.selected_x86sim("ios", "Linux", {}))
        # Explicit x86sim on Linux works (including action.yml default ios-backend=auto + ios-x86sim-path)
        self.assertEqual(
            session_mod.selected_x86sim("ios", "Linux", {"UI_TEST_IOS_BACKEND": "x86sim", "UI_TEST_TRANSPORT": "local"}),
            "x86sim",
        )
        self.assertEqual(
            session_mod.selected_x86sim(
                "ios", "Linux", {"UI_TEST_IOS_X86SIM": "/opt/bin/x86sim", "UI_TEST_TRANSPORT": "private"}
            ),
            "/opt/bin/x86sim",
        )
        self.assertEqual(
            session_mod.selected_x86sim(
                "ios", "Linux", {"UI_TEST_IOS_BACKEND": "auto", "UI_TEST_IOS_X86SIM": "/opt/bin/x86sim", "UI_TEST_TRANSPORT": "local"}
            ),
            "/opt/bin/x86sim",
        )
        # x86sim on macOS or Windows is rejected
        with self.assertRaises(ValueError):
            session_mod.selected_x86sim("ios", "Darwin", {"UI_TEST_IOS_BACKEND": "x86sim"})
        with self.assertRaises(ValueError):
            session_mod.selected_x86sim("android", "Linux", {"UI_TEST_IOS_BACKEND": "x86sim"})
        with self.assertRaises(ValueError):
            session_mod.selected_x86sim(
                "ios", "Linux", {"UI_TEST_IOS_BACKEND": "native", "UI_TEST_IOS_X86SIM": "/opt/x86sim"}
            )

    def test_x86sim_install_lifecycle_background_foreground_and_verified_text_replace(self) -> None:
        if os.name == "nt":
            self.skipTest("Unix socket & POSIX executable stub test runs on POSIX hosts")

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="u85-") as td:
            root = Path(td)
            # Create valid .app bundle + mismatched .app bundle
            app_dir = root / "Fixture.app"
            app_dir.mkdir()
            (app_dir / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.uitest.fixture"}))

            bad_app_dir = root / "Wrong.app"
            bad_app_dir.mkdir()
            (bad_app_dir / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "dev.other.wrong"}))

            state_file = root / "state.json"
            state_file.write_text(
                json.dumps(
                    {
                        "installed": False,
                        "running": False,
                        "pids": [],
                        "front": ["com.apple.springboard"],
                        "text_value": "old value",
                        "secure": False,
                    }
                ),
                encoding="utf-8",
            )

            # Create fake SIMAX Unix domain socket + sim.env
            udid = "11111111-2222-3333-4444-555555555555"
            sim_env = root / "x86data" / "var" / "device-a64-phone1" / "sim.env"
            sim_env.parent.mkdir(parents=True)
            sim_env.write_text(f"SIMULATOR_UDID={udid}\n", encoding="utf-8")

            sock_path = root / f"x86sim-ax-{udid}-777.sock"
            stop_sock = threading.Event()

            def _simax_server() -> None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
                    srv.bind(str(sock_path))
                    srv.listen(8)
                    srv.settimeout(0.2)
                    while not stop_sock.is_set():
                        try:
                            conn, _ = srv.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            rfile = conn.makefile("rb")
                            for _ in range(4):
                                line = rfile.readline()
                                if not line:
                                    break
                                req = json.loads(line.decode("utf-8"))
                                st = json.loads(state_file.read_text(encoding="utf-8"))
                                if req.get("op") == "info":
                                    resp = {"pid": 777, "bundle": "dev.uitest.fixture"}
                                else:
                                    resp = {
                                        "focused": True,
                                        "text_input": True,
                                        "oid": "oid-field-1",
                                        "kind": "securefield" if st["secure"] else "textfield",
                                        "privacy": "secure" if st["secure"] else "plain",
                                        "value": st["text_value"],
                                    }
                                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t_srv = threading.Thread(target=_simax_server, daemon=True)
            t_srv.start()

            fake_cli = _make_executable_script(
                root,
                "fake-x86sim",
                f"""#!{sys.executable}
import json, sys
from pathlib import Path
st_path = Path({str(state_file)!r})
st = json.loads(st_path.read_text(encoding="utf-8"))
args = sys.argv[1:]
# Strip --phone <name>
if len(args) >= 2 and args[0] == "--phone":
    phone = args[1]
    args = args[2:]
else:
    phone = "phone1"
cmd = args[0]
if cmd == "install":
    st["installed"] = True
    st_path.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if cmd == "launch":
    st["installed"] = True
    st["running"] = True
    st["pids"] = [777]
    st["front"] = [args[1]]
    st_path.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if cmd == "home":
    st["front"] = ["com.apple.springboard"]
    st_path.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if cmd == "app":
    st["front"] = [args[1]]
    st_path.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if cmd == "type":
    # type --into @e1 --clear --after none <text>
    st["text_value"] = args[-1]
    st_path.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)
if cmd == "app-state":
    bid = args[1]
    print(json.dumps({{
        "schema": 1, "phone": phone,
        "apps": [{{"bundle_id": bid, "installed": st["installed"], "running": st["running"], "processes": [{{"pid": p}} for p in st["pids"]]}}]
    }}))
    sys.exit(0)
if cmd in ("snapshot", "ax-inspect"):
    print(json.dumps({{
        "schema": 1, "platform": "ios", "phone": phone, "screen": [393, 852],
        "front": st["front"], "locked": False,
        "elements": [
            {{
                "ref": "e1", "app": "dev.uitest.fixture", "pid": 777, "oid": "oid-field-1",
                "role": "securefield" if st["secure"] else "textfield",
                "label": "Field", "value": st["text_value"], "id": "input-field",
                "frame": [20, 120, 350, 44], "focused": True, "enabled": True
            }}
        ]
    }}))
    sys.exit(0)
sys.exit(0)
""",
            )
            try:
                env_patch = {
                    "UI_TEST_APP_INSTALLS": json.dumps({"dev.uitest.fixture": str(app_dir)}),
                    "X86SIM_DATA": str(root / "x86data"),
                    "XDG_RUNTIME_DIR": str(root),
                    "UI_TEST_IOS_X86SIM_SECURE_FOCUS": "1",
                }
                with patch.dict(os.environ, env_patch, clear=False):
                    drv = X86Sim(str(fake_cli), "phone1", "dev.uitest.fixture")
                    # 1. Install + status
                    ins = drv.execute("app.install", {"id": "dev.uitest.fixture"})
                    self.assertTrue(ins["installed"])
                    st = drv.execute("app.status", {"id": "dev.uitest.fixture"})
                    self.assertTrue(st["installed"])
                    self.assertFalse(st["running"])
                    # Reject unknown app ID
                    with self.assertRaises(CommandError) as e_unk:
                        drv.execute("app.install", {"id": "dev.unknown.app"})
                    self.assertEqual(e_unk.exception.status, 403)
                    # Reject backgrounding a stopped app
                    with self.assertRaises(CommandError) as e_stop:
                        drv.execute("app.background", {"id": "dev.uitest.fixture"})
                    self.assertEqual(e_stop.exception.code, "app_not_running")

                    # 2. Launch -> background (Home) -> foreground (same PID)
                    drv.execute("app.launch", {"id": "dev.uitest.fixture"})
                    bg = drv.execute("app.background", {"id": "dev.uitest.fixture"})
                    self.assertTrue(bg["backgrounded"])
                    self.assertEqual(bg["process_ids"], [777])
                    fg = drv.execute("app.foreground", {"id": "dev.uitest.fixture", "wait_ready": True})
                    self.assertTrue(fg["foreground"])
                    self.assertEqual(fg["process_ids"], [777])

                    # 3. Verified text.replace with Unicode & empty string
                    r1 = drv.execute("text.replace", {"text": "Café Ω 中文", "verify_text": True})
                    self.assertTrue(r1["verified"])
                    r2 = drv.execute("text.replace", {"text": "", "verify_text": True})
                    self.assertTrue(r2["verified"])

                    # 4. Secure field rejected BEFORE dispatch & redacted in snapshot
                    cur_st = json.loads(state_file.read_text(encoding="utf-8"))
                    cur_st["secure"] = True
                    cur_st["text_value"] = "TopSecret99!"
                    state_file.write_text(json.dumps(cur_st), encoding="utf-8")
                    tree = drv.execute("tree.snapshot", {})
                    self.assertNotIn("TopSecret99!", json.dumps(tree))
                    self.assertTrue(tree["nodes"][0]["password"])
                    with self.assertRaises(CommandError) as e_sec:
                        drv.execute("text.replace", {"text": "hack"})
                    self.assertEqual(e_sec.exception.code, "element_not_actionable")

                # Verify mismatched bundle ID is rejected with 422
                with patch.dict(
                    os.environ,
                    {"UI_TEST_APP_INSTALLS": json.dumps({"dev.uitest.fixture": str(bad_app_dir)})},
                    clear=False,
                ):
                    drv_bad = X86Sim(str(fake_cli), "phone1", "dev.uitest.fixture")
                    with self.assertRaises(CommandError) as e_mis:
                        drv_bad.execute("app.install", {"id": "dev.uitest.fixture"})
                    self.assertEqual(e_mis.exception.code, "invalid_install_artifact")
            finally:
                stop_sock.set()
                t_srv.join(timeout=2.0)


class TestIssue86MultiDeviceSessionGroup(unittest.TestCase):
    def test_roster_validation_rejects_duplicates_and_bad_counts(self) -> None:
        with self.assertRaises(ValueError):
            sg.validate_group_roster([{"name": "a", "target": "ios", "device": "sim-1"}])
        with self.assertRaises(ValueError):
            sg.validate_group_roster(
                [{"name": f"s{i}", "target": "ios", "device": f"sim-{i}"} for i in range(7)]
            )
        # Invalid seat name rejected (must match workflow.NAME for SessionGroup.open / ui.py --sessions)
        with self.assertRaises(ValueError):
            sg.validate_group_roster(
                [
                    {"name": "phone-1", "target": "ios", "device": "sim-1"},
                    {"name": "phone_2", "target": "ios", "device": "sim-2"},
                ]
            )
        # Duplicate device claim rejected
        with self.assertRaises(ValueError):
            sg.validate_group_roster(
                [
                    {"name": "seat1", "target": "ios", "device": "sim-1"},
                    {"name": "seat2", "target": "ios", "device": "sim-1"},
                ]
            )
        # Duplicate token_sha256 rejected
        dup_sha = "a" * 64
        with self.assertRaises(ValueError):
            sg.validate_group_roster(
                [
                    {"name": "seat1", "target": "ios", "device": "sim-1", "token_sha256": dup_sha},
                    {"name": "seat2", "target": "ios", "device": "sim-2", "token_sha256": dup_sha},
                ]
            )

    def test_session_group_six_seats_independent_close_and_partial_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="uita-group-test-") as td:
            root = Path(td)
            # Lightweight fake session.py script that writes connection.json and exits when `stop` or `close_me` appears
            fake_session = root / "fake_session.py"
            fake_session.write_text(
                """import json, os, sys, time
from pathlib import Path
work = Path(sys.argv[1])
if os.environ.get("FAIL_SEAT") == os.environ.get("UI_TEST_DEVICE"):
    sys.exit(42)
meta = {
    "session_id": f"sess-{os.environ['UI_TEST_DEVICE']}",
    "transport": os.environ.get("UI_TEST_TRANSPORT", "local"),
    "url": "http://127.0.0.1:18080",
}
(work / "connection.tmp").write_text(json.dumps(meta), encoding="utf-8")
(work / "connection.tmp").replace(work / "connection.json")  # publish atomically, like session.py
while not (work / "stop").exists() and not (work / "close_me").exists():
    time.sleep(0.05)
(work / "outcome").write_text("success", encoding="utf-8")
""",
                encoding="utf-8",
            )

            # 1. Start 6 concurrent seats, verify private 0600 manifest, close 1 seat while 5 stay live!
            roster6 = [{"name": f"seat{i}", "target": "ios", "device": f"sim-{i}"} for i in range(1, 7)]
            validated = sg.validate_group_roster(roster6, default_duration_minutes=5)
            mgr = sg.SessionGroupManager(validated, work_root=root / "run6", session_script=fake_session)
            try:
                started = mgr.start_all()
                self.assertTrue(started["ok"])
                self.assertEqual(started["control_readiness"]["seat_count"], 6)
                self.assertTrue(started["control_readiness"]["all_ready"])
                manifest_path = Path(started["manifest_path"])
                self.assertTrue(manifest_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(manifest_path.stat().st_mode), 0o600)
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(len(manifest), 6)
                tokens = set()
                for entry in manifest.values():
                    tok = Path(entry["token_file"]).read_text(encoding="utf-8").strip()
                    self.assertEqual(len(tok), 64)
                    tokens.add(tok)
                self.assertEqual(len(tokens), 6)

                # Manifest MUST load cleanly via public ui_sdk.SessionGroup.open()!
                from ui_sdk import SessionGroup

                opened_group = SessionGroup.open(manifest_path)
                try:
                    self.assertEqual(set(opened_group.clients.keys()), {f"seat{i}" for i in range(1, 7)})
                finally:
                    for client in opened_group.clients.values():
                        client.close()

                # Close seat1 independently; verify seats 2..6 remain alive!
                (mgr.seats[0].control_dir / "close_me").touch()
                mgr.seats[0].process.wait(timeout=5.0)
                for other in mgr.seats[1:]:
                    self.assertIsNone(other.process.poll())
            finally:
                mgr.stop_all()
                for seat in mgr.seats:
                    self.assertIsNotNone(seat.process.poll())

            # 2. Partial startup failure on seat 3 unwinds seats 1 and 2 cleanly!
            roster3 = [{"name": f"s{i}", "target": "ios", "device": f"dev-{i}"} for i in range(1, 4)]
            val3 = sg.validate_group_roster(roster3, default_duration_minutes=5)
            mgr_fail = sg.SessionGroupManager(val3, work_root=root / "run_fail", session_script=fake_session)
            with patch.dict(os.environ, {"FAIL_SEAT": "dev-3"}, clear=False):
                with self.assertRaises(RuntimeError):
                    mgr_fail.start_all()
            for seat in mgr_fail.seats:
                self.assertIsNotNone(seat.process.poll(), f"Seat {seat.name} was not cleaned up on partial failure!")


class TestIssue87TransientReadOnlyRetry(unittest.TestCase):
    def _make_client(self, td: str) -> Client:
        tok_path = Path(td) / "token"
        tok_path.write_text("a" * 64 + "\n", encoding="utf-8")
        return Client(
            {"url": "http://127.0.0.1:18787", "transport": "local", "session_id": "s1"},
            tok_path,
            retries=2,
        )

    def test_read_only_commands_retry_on_503_and_never_replay_mutations(self) -> None:
        self.assertIn("tree.snapshot", TRANSIENT_RETRYABLE_READS)
        self.assertIn("device.info", TRANSIENT_RETRYABLE_READS)
        self.assertIn("app.status", TRANSIENT_RETRYABLE_READS)
        for mut in ("element.click", "pointer.click", "text.insert", "text.replace", "app.launch", "app.install"):
            self.assertNotIn(mut, TRANSIENT_RETRYABLE_READS)

        with tempfile.TemporaryDirectory() as td:
            cli = self._make_client(td)
            try:
                seen_ids: list[str] = []

                def _fake_fetch_read(path, body=None, timeout=None):
                    seen_ids.append(body["request_id"])
                    if len(seen_ids) < 3:
                        raise ClientError(
                            "HTTP 503 (backend_failed)",
                            503,
                            {"ok": False, "error": {"code": "backend_failed", "message": "busy", "retryable": True}},
                        )
                    return json.dumps({"ok": True, "request_id": body["request_id"], "result": {"nodes": []}}).encode()

                with patch.object(cli, "fetch", side_effect=_fake_fetch_read), patch("agent.time.sleep"):
                    res = cli.command("tree.snapshot", {})
                self.assertTrue(res["ok"])
                self.assertEqual(len(seen_ids), 3)
                # Each retry must allocate a distinct request_id
                self.assertEqual(len(set(seen_ids)), 3)

                # Mutating command MUST NOT retry on 503!
                mut_calls = []

                def _fake_fetch_mut(path, body=None, timeout=None):
                    mut_calls.append(body["request_id"])
                    raise ClientError(
                        "HTTP 503 (backend_failed)",
                        503,
                        {"ok": False, "error": {"code": "backend_failed", "message": "err"}},
                    )

                with patch.object(cli, "fetch", side_effect=_fake_fetch_mut), patch("agent.time.sleep"):
                    with self.assertRaises(ClientError):
                        cli.command("element.click", {"selector": {"label": "Save"}})
                self.assertEqual(len(mut_calls), 1)
            finally:
                cli.close()


class TestIssue88RemoteXpcSystemPickers(unittest.TestCase):
    def test_remote_picker_classification_tree_surfacing_and_click(self) -> None:
        self.assertEqual(classify_remote_picker("com.apple.DocumentManagerUICore.Service"), "files")
        self.assertEqual(classify_remote_picker("com.apple.mobileslideshow.photospicker"), "photos")
        self.assertEqual(classify_remote_picker("com.apple.ContactsUI.ContactsViewService"), "contacts")
        self.assertIsNone(classify_remote_picker("dev.uitest.fixture"))

        with patch("ios_x86sim.shutil.which", return_value="/usr/local/bin/x86sim"):
            drv = X86Sim("x86sim", "phone1", "dev.uitest.fixture")
            fake_snap = {
                "schema": 1,
                "platform": "ios",
                "phone": "phone1",
                "screen": [393, 852],
                "front": ["dev.uitest.fixture"],
                "locked": False,
                "elements": [
                    {
                        "ref": "e1",
                        "app": "dev.uitest.fixture",
                        "role": "button",
                        "label": "Export",
                        "id": "export-btn",
                        "frame": [20, 100, 120, 44],
                        "enabled": True,
                    },
                    {
                        "ref": "e2",
                        "app": "com.apple.DocumentManagerUICore.Service",
                        "role": "button",
                        "label": "Save",
                        "id": "DOC.save",
                        "frame": [300, 56, 70, 36],
                        "enabled": True,
                    },
                    {
                        "ref": "e3",
                        "app": "com.apple.mobileslideshow.photospicker",
                        "role": "button",
                        "label": "Cancel",
                        "id": "photos-cancel",
                        "frame": [16, 56, 70, 36],
                        "enabled": True,
                    },
                    {
                        "ref": "e4",
                        "app": "com.apple.ContactsUI.ContactsViewService",
                        "role": "button",
                        "label": "Cancel",
                        "id": "contacts-cancel",
                        "frame": [16, 56, 70, 36],
                        "enabled": True,
                    },
                ],
            }
            with patch.object(drv, "_snapshot", return_value=fake_snap):
                tree = drv.execute("tree.snapshot", {"scope": "active"})
            self.assertEqual(len(tree["nodes"]), 4)
            self.assertEqual(tree["performance"]["remote_picker_nodes"], 3)
            files_btn = next(n for n in tree["nodes"] if n["id"] == "e2")
            self.assertTrue(files_btn["remote"])
            self.assertEqual(files_btn["picker_kind"], "files")
            self.assertTrue(files_btn["properties"]["modal"])

            # Semantic click on remote picker button must succeed without failing foreground-app check
            with patch.object(drv, "_run", return_value="") as mock_run:
                res = drv.try_semantic_click(files_btn, tree)
            self.assertTrue(res["ok"])
            self.assertEqual(res["picker_kind"], "files")
            mock_run.assert_called_once_with("tap", "@e2", "--after", "none")


class TestIssue89SimulatorBiometricControl(unittest.TestCase):
    def test_contract_schema_x86sim_macos_sim_and_physical_separation(self) -> None:
        self.assertIn("device.biometric", COMMANDS)
        validate({"action": "enroll", "biometry": "face"}, COMMANDS["device.biometric"], "params")
        validate({"action": "reject", "biometry": "touch"}, COMMANDS["device.biometric"], "params")
        validate({"action": "non_match"}, COMMANDS["device.biometric"], "params")
        with self.assertRaises(CommandError):
            validate({"action": "bypass"}, COMMANDS["device.biometric"], "params")

        # 1. Linux x86Sim biometric control
        with patch("ios_x86sim.shutil.which", return_value="/usr/local/bin/x86sim"):
            drv = X86Sim("x86sim", "phone1", "dev.uitest.fixture")
            self.assertIn("device.biometric", drv.capabilities())
            with patch.object(drv, "_run", return_value="") as mock_run:
                res_e = drv.execute("device.biometric", {"action": "enroll", "biometry": "face"})
                res_m = drv.execute("device.biometric", {"action": "match", "biometry": "face"})
                res_r = drv.execute("device.biometric", {"action": "reject", "biometry": "face"})
            self.assertTrue(res_e["simulator_only"])
            self.assertEqual(res_m["action"], "match")
            self.assertEqual(res_r["action"], "reject")
            self.assertEqual(mock_run.call_args_list[0].args, ("biometric", "enroll", "face"))
            self.assertEqual(mock_run.call_args_list[1].args, ("biometric", "match", "face"))
            self.assertEqual(mock_run.call_args_list[2].args, ("biometric", "non-match", "face"))

        # 2. macOS Simulator MobileDriver biometric control + physical device refusal
        md = object.__new__(MobileDriver)
        md.target = "ios"
        md.device = "SIM-UDID-1"
        md.is_physical_ios = False
        with patch.object(md, "simctl", return_value="") as mock_simctl:
            r1 = md._ios_simulator_biometric({"action": "enroll", "biometry": "face"})
            r2 = md._ios_simulator_biometric({"action": "match", "biometry": "face"})
            r3 = md._ios_simulator_biometric({"action": "reject", "biometry": "touch"})
        self.assertTrue(r1["simulator_only"])
        self.assertEqual(r2["action"], "match")
        self.assertEqual(r3["action"], "reject")
        self.assertIn("com.apple.BiometricKit.enrollmentChanged", mock_simctl.call_args_list[0].args)
        self.assertIn("com.apple.BiometricKit_Sim.pearl.match", mock_simctl.call_args_list[1].args)
        self.assertIn("com.apple.BiometricKit_Sim.fingerTouch.nomatch", mock_simctl.call_args_list[2].args)

        md.is_physical_ios = True
        with self.assertRaises(CommandError) as e_phys:
            md._ios_simulator_biometric({"action": "match"})
        self.assertEqual(e_phys.exception.status, 422)

        # 3. Physical iOS driver explicitly omits & rejects device.biometric (Secure Enclave separation)
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "remote_00008140-0011223344556677.plist"
            rp.write_bytes(
                plistlib.dumps(
                    {"public_key": b"\x01" * 32, "private_key": b"\x02" * 32, "remote_unlock_host_key": b"\x03" * 32}
                )
            )
            bundle = IosPairingRecordStore(work_dir=Path(td) / "s").export_bundle(
                udid="00008140-0011223344556677", lockdown_plist_path=None, remote_pairing_plist_path=rp
            )
            pdrv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                target_bundle_id="dev.uitest.fixture",
                app_ids={"dev.uitest.fixture"},
            )
            self.assertNotIn("device.biometric", pdrv.capabilities())
            pdrv._loop_thread = MagicMock()
            pdrv._native = MagicMock()
            with self.assertRaises(CommandError) as e_pdrv:
                pdrv.execute("device.biometric", {"action": "match"})
            self.assertEqual(e_pdrv.exception.status, 422)


if __name__ == "__main__":
    unittest.main()
