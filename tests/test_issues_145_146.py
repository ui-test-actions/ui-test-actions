"""Regression tests for #145 (WAN app.install timeout scaling) and #146 (auto_launch + terminate matching)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent
from contract import COMMANDS, validate_operation
from ios_physical_driver import RemotePhysicalIosDriver, _match_proclist_pids
from ios_remote import IosPairingRecordStore, validate_ipa_archive


def _valid_remote_pairing_plist_bytes() -> bytes:
    return plistlib.dumps(
        {
            "public_key": b"p" * 32,
            "private_key": b"s" * 32,
            "remote_unlock_host_key": b"x" * 32,
            "host_identifier": "uita-test-host",
            "udid": "00008140-0011223344556677",
        },
        fmt=plistlib.FMT_BINARY,
    )


def _make_signed_ipa(
    directory: Path,
    *,
    bundle_id: str = "me.parlor.ios.debug",
    executable_name: str | None = "Parlor",
    app_dir_name: str = "Parlor.app",
    filename: str = "Parlor-Debug-signed.ipa",
) -> Path:
    ipa = directory / filename
    plist_data: dict[str, str] = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleVersion": "10",
        "CFBundleShortVersionString": "1.0.0",
    }
    if executable_name is not None:
        plist_data["CFBundleExecutable"] = executable_name
    with zipfile.ZipFile(ipa, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(f"Payload/{app_dir_name}/Info.plist", plistlib.dumps(plist_data))
        zf.writestr(f"Payload/{app_dir_name}/{executable_name or 'Parlor'}", b"\x00" * 1024)
    return ipa


def _make_pairing_bundle() -> str:
    with tempfile.TemporaryDirectory() as td:
        rp = Path(td) / "remote_00008140-0011223344556677.plist"
        rp.write_bytes(_valid_remote_pairing_plist_bytes())
        store = IosPairingRecordStore(work_dir=Path(td) / "s")
        return store.export_bundle(
            udid="00008140-0011223344556677",
            lockdown_plist_path=None,
            remote_pairing_plist_path=rp,
        )


class TestIssue145InstallTimeoutScaling(unittest.TestCase):
    def test_install_timeout_scales_for_wan_and_large_ipas(self) -> None:
        bundle = _make_pairing_bundle()
        wan_drv = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            wan_tuning=True,
        )
        lan_drv = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            wan_tuning=False,
        )
        try:
            # 39.2 MiB Parlor IPA over Tailscale WAN must get at least 600s (#145).
            self.assertEqual(wan_drv._install_timeout_s(int(39.2 * 1024 * 1024)), 600.0)
            # 100 MiB IPA over WAN scales linearly up to 1200s cap.
            self.assertEqual(wan_drv._install_timeout_s(100 * 1024 * 1024), 1040.0)
            self.assertEqual(wan_drv._install_timeout_s(500 * 1024 * 1024), 1200.0)
            # LAN default stays at 180s floor and scales gently for very large IPAs.
            self.assertEqual(lan_drv._install_timeout_s(10 * 1024 * 1024), 180.0)
            self.assertEqual(lan_drv._install_timeout_s(100 * 1024 * 1024), 320.0)
            # Explicit caller override is respected and bounded.
            self.assertEqual(wan_drv._install_timeout_s(1024, requested_timeout_s=900), 900.0)
            self.assertEqual(wan_drv._install_timeout_s(1024, requested_timeout_s=5), 30.0)
            self.assertEqual(wan_drv._install_timeout_s(1024, requested_timeout_s=9999), 1800.0)
        finally:
            wan_drv.close()
            lan_drv.close()

    def test_app_install_passes_scaled_timeout_and_honors_explicit_timeout_s(self) -> None:
        bundle = _make_pairing_bundle()
        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td), bundle_id="me.parlor.ios.debug", executable_name="Parlor")
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                app_ids={"me.parlor.ios.debug"},
                app_installs={"me.parlor.ios.debug": str(ipa)},
                wan_tuning=True,
            )
            try:
                recorded_runs: list[tuple[str, float]] = []

                def fake_run(coro, *, timeout=60.0):
                    name = getattr(getattr(coro, "cr_code", None), "co_name", str(coro))
                    recorded_runs.append((name, float(timeout)))
                    return asyncio.run(coro)

                drv._loop_thread = MagicMock()
                drv._loop_thread.run.side_effect = fake_run
                drv._native = MagicMock()
                drv._async_terminate_app = AsyncMock(return_value=False)
                drv._async_install_ipa = AsyncMock(return_value=None)

                res = drv.execute("app.install", {"id": "me.parlor.ios.debug"})
                self.assertTrue(res["ok"])
                self.assertEqual(res["timeout_s"], 600.0)
                self.assertEqual(recorded_runs[-1][1], 600.0)

                recorded_runs.clear()
                res2 = drv.execute("app.install", {"id": "me.parlor.ios.debug", "timeout_s": 900})
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["timeout_s"], 900.0)
                self.assertEqual(recorded_runs[-1][1], 900.0)
            finally:
                drv.close()

    def test_contract_and_agent_client_accept_app_install_timeout_s(self) -> None:
        cmd, params = validate_operation(
            {"command": "app.install", "params": {"id": "me.parlor.ios.debug", "timeout_s": 600}},
            {"app.install": COMMANDS["app.install"]},
        )
        self.assertEqual(cmd, "app.install")
        self.assertEqual(params["timeout_s"], 600)

        client = object.__new__(agent.Client)
        client.timeout = 38
        self.assertEqual(
            client.command_timeout("app.install", {"id": "me.parlor.ios.debug", "timeout_s": 600}),
            660.0,
        )


class TestIssue146AutoLaunchAndTerminateMatching(unittest.TestCase):
    def test_validate_ipa_archive_extracts_executable_name_and_app_stem_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ipa1 = _make_signed_ipa(Path(td), executable_name="Parlor", filename="a.ipa")
            meta1 = validate_ipa_archive(ipa1)
            self.assertEqual(meta1["executable_name"], "Parlor")

            ipa2 = _make_signed_ipa(Path(td), executable_name=None, app_dir_name="ParlorApp.app", filename="b.ipa")
            meta2 = validate_ipa_archive(ipa2)
            self.assertEqual(meta2["executable_name"], "ParlorApp")

    def test_auto_launch_defaults_and_explicit_override_in_start(self) -> None:
        bundle = _make_pairing_bundle()

        # Case 1: Only app_ids/app_installs (no target_bundle_id) -> auto_launch defaults to False!
        d_install_only = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            app_ids={"me.parlor.ios.debug"},
        )
        self.assertFalse(d_install_only.auto_launch)

        # Case 2: target_bundle_id provided with auto_launch=False -> skip launch in start()!
        d_opt_out = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            target_bundle_id="me.parlor.ios.debug",
            auto_launch=False,
        )
        self.assertFalse(d_opt_out.auto_launch)

        # Case 3: target_bundle_id provided with default auto_launch=None -> auto_launch is True!
        d_explicit_target = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            target_bundle_id="me.parlor.ios.debug",
        )
        self.assertTrue(d_explicit_target.auto_launch)

        for drv, expect_launch in ((d_install_only, False), (d_opt_out, False), (d_explicit_target, True)):
            try:
                fake_loop = MagicMock()
                fake_loop.run.side_effect = lambda coro, timeout=60.0: asyncio.run(coro)
                drv._async_open_tunnel_and_probe = AsyncMock(return_value=None)
                drv._async_launch_app = AsyncMock(return_value=999)
                drv._async_teardown_tunnel = AsyncMock(return_value=None)
                with (
                    patch("ios_physical_driver.isolated_pmd3_home_folder", return_value=MagicMock()),
                    patch("ios_physical_driver.apply_wan_pytcp_tuning", return_value=MagicMock()),
                    patch("ios_physical_driver._AsyncLoopThread", return_value=fake_loop),
                    patch.object(drv, "_stage_remote_pairing_file"),
                ):
                    drv.start()
                if expect_launch:
                    drv._async_launch_app.assert_awaited_once_with("me.parlor.ios.debug")
                else:
                    drv._async_launch_app.assert_not_called()
            finally:
                drv.close()

    def test_app_install_terminates_running_instance_before_install(self) -> None:
        bundle = _make_pairing_bundle()
        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td), bundle_id="me.parlor.ios.debug", executable_name="Parlor")
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                app_ids={"me.parlor.ios.debug"},
                app_installs={"me.parlor.ios.debug": str(ipa)},
                auto_launch=False,
            )
            try:
                order: list[str] = []

                async def fake_terminate(bid, *, executable_name=None):
                    order.append(f"terminate:{bid}:{executable_name}")
                    return True

                async def fake_install(path):
                    order.append(f"install:{path.name}")

                drv._loop_thread = MagicMock()
                drv._loop_thread.run.side_effect = lambda coro, timeout=60.0: asyncio.run(coro)
                drv._native = MagicMock()
                drv._async_terminate_app = fake_terminate
                drv._async_install_ipa = fake_install

                with patch("ios_physical_driver.time.sleep") as msleep:
                    res = drv.execute("app.install", {"id": "me.parlor.ios.debug"})
                self.assertTrue(res["ok"])
                self.assertTrue(res["terminated_existing"])
                self.assertEqual(order, ["terminate:me.parlor.ios.debug:Parlor", "install:Parlor-Debug-signed.ipa"])
                msleep.assert_called_once_with(0.5)
            finally:
                drv.close()

    def test_match_proclist_pids_handles_debug_suffix_without_false_positives(self) -> None:
        procs = [
            {"pid": 101, "name": "debugserver", "realAppName": "/Developer/usr/bin/debugserver", "isApplication": False},
            {"pid": 202, "name": "SpringBoard", "realAppName": "/System/Library/CoreServices/SpringBoard.app/SpringBoard", "isApplication": False},
            {
                "pid": 412,
                "name": "Parlor",
                "realAppName": "/private/var/containers/Bundle/Application/AAA-111/Parlor.app/Parlor",
                "isApplication": True,
            },
        ]

        # 1. Container Path match (highest precision from InstallationProxy lookup)
        self.assertEqual(
            _match_proclist_pids(
                procs,
                "me.parlor.ios.debug",
                app_path="/private/var/containers/Bundle/Application/AAA-111/Parlor.app",
            ),
            [412],
        )

        # 2. CFBundleExecutable match
        self.assertEqual(
            _match_proclist_pids(procs, "me.parlor.ios.debug", executable_name="Parlor"),
            [412],
        )

        # 3. Heuristic fallback with no lookup/executable info: skips `.debug` and `.ios`, matches `Parlor`, NEVER `debugserver`!
        self.assertEqual(_match_proclist_pids(procs, "me.parlor.ios.debug"), [412])

        # 4. If Parlor is NOT running, MUST NOT falsely match `debugserver`!
        procs_without_parlor = [p for p in procs if p["pid"] != 412]
        self.assertEqual(_match_proclist_pids(procs_without_parlor, "me.parlor.ios.debug"), [])

        # 5. Exact bundleIdentifier match when DVT returns it
        procs_with_bid = [
            {"pid": 777, "name": "CustomBinary", "bundleIdentifier": "me.parlor.ios.debug", "isApplication": True},
        ]
        self.assertEqual(_match_proclist_pids(procs_with_bid, "me.parlor.ios.debug"), [777])

    def test_recover_respects_auto_launch_false_when_no_app_was_running(self) -> None:
        bundle = _make_pairing_bundle()
        drv = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            app_ids={"me.parlor.ios.debug"},
            auto_launch=False,
        )
        try:
            drv._loop_thread = MagicMock()
            drv._loop_thread.run.side_effect = lambda coro, timeout=60.0: asyncio.run(coro)
            drv._async_teardown_tunnel = AsyncMock(return_value=None)
            drv._async_open_tunnel_and_probe = AsyncMock(return_value=None)
            drv._async_launch_app = AsyncMock(return_value=555)

            # No active_pid and auto_launch=False -> full_tunnel recover does NOT auto-launch!
            drv.active_pid = None
            drv.recover(full_tunnel=True, reason="test_no_relaunch")
            drv._async_launch_app.assert_not_called()

            # Once app was explicitly launched (active_pid set), full_tunnel recover DOES relaunch it.
            drv.active_pid = 412
            drv.recover(full_tunnel=True, reason="test_relaunch_active")
            drv._async_launch_app.assert_awaited_once_with("me.parlor.ios.debug")
        finally:
            drv.close()


if __name__ == "__main__":
    unittest.main()
