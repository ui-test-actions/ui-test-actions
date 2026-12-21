"""Regression tests for Issue #151 (AFC-first IPA staging) and physical iPhone pre-install close behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path
import plistlib
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ios_physical_driver import RemotePhysicalIosDriver, _is_transient_install_stream_error
from ios_remote import IosPairingRecordStore
from mobile_driver import MobileDriver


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


def _make_signed_ipa(
    directory: Path,
    *,
    bundle_id: str = "me.parlor.ios.debug",
    executable_name: str = "Parlor",
    filename: str = "Parlor-Debug-signed.ipa",
) -> Path:
    ipa = directory / filename
    plist_data = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleExecutable": executable_name,
        "CFBundleVersion": "42",
        "CFBundleShortVersionString": "1.2.3",
    }
    with zipfile.ZipFile(ipa, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("Payload/Parlor.app/Info.plist", plistlib.dumps(plist_data))
        zf.writestr(f"Payload/Parlor.app/{executable_name}", b"\x00" * 2048)
    return ipa


class ConnectionTerminatedError(Exception):
    pass


class AppInstallError(Exception):
    pass


def _fake_pmd3_modules(
    *,
    afc_cls: type,
    installer_cls: type,
    dvt_provider_cls: type | None = None,
    device_info_cls: type | None = None,
    process_control_cls: type | None = None,
) -> dict[str, types.ModuleType]:
    root_mod = types.ModuleType("pymobiledevice3")
    services_mod = types.ModuleType("pymobiledevice3.services")
    afc_mod = types.ModuleType("pymobiledevice3.services.afc")
    afc_mod.AfcService = afc_cls  # type: ignore[attr-defined]
    inst_mod = types.ModuleType("pymobiledevice3.services.installation_proxy")
    inst_mod.TEMP_REMOTE_BASEDIR = "/PublicStaging/pymobiledevice3"  # type: ignore[attr-defined]
    inst_mod.InstallationProxyService = installer_cls  # type: ignore[attr-defined]
    services_mod.afc = afc_mod  # type: ignore[attr-defined]
    services_mod.installation_proxy = inst_mod  # type: ignore[attr-defined]
    root_mod.services = services_mod  # type: ignore[attr-defined]

    mods: dict[str, types.ModuleType] = {
        "pymobiledevice3": root_mod,
        "pymobiledevice3.services": services_mod,
        "pymobiledevice3.services.afc": afc_mod,
        "pymobiledevice3.services.installation_proxy": inst_mod,
    }
    if dvt_provider_cls or device_info_cls or process_control_cls:
        dvt_mod = types.ModuleType("pymobiledevice3.services.dvt")
        instr_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments")
        dp_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.dvt_provider")
        di_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.device_info")
        pc_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.process_control")
        dp_mod.DvtProvider = dvt_provider_cls  # type: ignore[attr-defined]
        di_mod.DeviceInfo = device_info_cls  # type: ignore[attr-defined]
        pc_mod.ProcessControl = process_control_cls  # type: ignore[attr-defined]
        instr_mod.dvt_provider = dp_mod  # type: ignore[attr-defined]
        instr_mod.device_info = di_mod  # type: ignore[attr-defined]
        instr_mod.process_control = pc_mod  # type: ignore[attr-defined]
        dvt_mod.instruments = instr_mod  # type: ignore[attr-defined]
        services_mod.dvt = dvt_mod  # type: ignore[attr-defined]
        mods.update({
            "pymobiledevice3.services.dvt": dvt_mod,
            "pymobiledevice3.services.dvt.instruments": instr_mod,
            "pymobiledevice3.services.dvt.instruments.dvt_provider": dp_mod,
            "pymobiledevice3.services.dvt.instruments.device_info": di_mod,
            "pymobiledevice3.services.dvt.instruments.process_control": pc_mod,
        })
    return mods


class TestIssue151AfcFirstStaging(unittest.TestCase):
    def test_transient_error_classifier(self) -> None:
        self.assertTrue(_is_transient_install_stream_error(ConnectionTerminatedError("dropped")))
        self.assertTrue(_is_transient_install_stream_error(asyncio.IncompleteReadError(b"", 4)))
        self.assertTrue(_is_transient_install_stream_error(ConnectionResetError("reset")))
        self.assertFalse(_is_transient_install_stream_error(AppInstallError("ApplicationVerificationFailed")))
        self.assertFalse(_is_transient_install_stream_error(ValueError("bad arg")))

    def test_afc_upload_completes_and_closes_before_installation_proxy_opens(self) -> None:
        bundle = _make_pairing_bundle()
        events: list[str] = []
        uploaded_paths: list[str] = []
        installed_paths: list[str] = []

        class FakeAfc:
            def __init__(self, rsd):
                self.rsd = rsd

            async def __aenter__(self):
                events.append("afc:open")
                return self

            async def __aexit__(self, *exc):
                events.append("afc:close")

            async def makedirs(self, path: str):
                events.append(f"afc:makedirs:{path}")

            async def set_file_contents(self, path: str, data: bytes):
                events.append("afc:upload")
                uploaded_paths.append(path)
                assert len(data) > 0

            async def rm_single(self, path: str, force: bool = False):
                events.append("afc:rm_single")

        class FakeInstaller:
            def __init__(self, *, lockdown):
                self.lockdown = lockdown

            async def __aenter__(self):
                events.append("install_proxy:open")
                return self

            async def __aexit__(self, *exc):
                events.append("install_proxy:close")

            async def send_package(self, cmd, options, handler, package_path):
                events.append(f"install_proxy:send_package:{cmd}")
                installed_paths.append(package_path)

            async def install_from_local(self, ipa_path):
                raise AssertionError("install_from_local should not be used when AFC-first staging is available")

        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td))
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                app_ids={"me.parlor.ios.debug"},
                app_installs={"me.parlor.ios.debug": str(ipa)},
            )
            drv._rsd = object()
            try:
                mods = _fake_pmd3_modules(afc_cls=FakeAfc, installer_cls=FakeInstaller)
                with patch.dict(sys.modules, mods):
                    asyncio.run(drv._async_install_ipa(ipa))

                # Crucial Issue #151 invariant: AFC must open, upload, and CLOSE strictly before
                # InstallationProxyService opens so installation_proxy never sits idle during upload.
                self.assertEqual(
                    events,
                    [
                        "afc:open",
                        "afc:makedirs:/PublicStaging/pymobiledevice3",
                        "afc:upload",
                        "afc:close",
                        "install_proxy:open",
                        "install_proxy:send_package:Install",
                        "install_proxy:close",
                        "afc:open",
                        "afc:rm_single",
                        "afc:close",
                    ],
                )
                self.assertEqual(len(uploaded_paths), 1)
                self.assertEqual(uploaded_paths, installed_paths)
                self.assertTrue(uploaded_paths[0].startswith("/PublicStaging/pymobiledevice3/uita-"))
                self.assertTrue(uploaded_paths[0].endswith(".ipa"))
            finally:
                drv.close()

    def test_installation_proxy_stream_drop_retries_without_repeating_afc_upload(self) -> None:
        bundle = _make_pairing_bundle()
        afc_uploads = 0
        install_attempts = 0
        staged_paths_seen: list[str] = []

        class FakeAfc:
            def __init__(self, rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def makedirs(self, path: str):
                pass

            async def set_file_contents(self, path: str, data: bytes):
                nonlocal afc_uploads
                afc_uploads += 1

            async def rm_single(self, path: str, force: bool = False):
                # Also verify a dropped cleanup stream never fails a succeeded install!
                raise ConnectionTerminatedError("cleanup stream closed")

        class FlakyInstaller:
            def __init__(self, *, lockdown):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def send_package(self, cmd, options, handler, package_path):
                nonlocal install_attempts
                install_attempts += 1
                staged_paths_seen.append(package_path)
                if install_attempts == 1:
                    raise ConnectionTerminatedError("Connection was terminated abruptly.") from asyncio.IncompleteReadError(b"", 4)

        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td))
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
            )
            drv._rsd = object()
            try:
                mods = _fake_pmd3_modules(afc_cls=FakeAfc, installer_cls=FlakyInstaller)
                with patch.dict(sys.modules, mods), patch("ios_physical_driver.asyncio.sleep", return_value=None):
                    asyncio.run(drv._async_install_ipa(ipa))
                self.assertEqual(afc_uploads, 1)
                self.assertEqual(install_attempts, 2)
                self.assertEqual(staged_paths_seen[0], staged_paths_seen[1])
            finally:
                drv.close()

    def test_app_install_error_does_not_retry_and_cleans_up_staged_file(self) -> None:
        bundle = _make_pairing_bundle()
        install_attempts = 0
        cleanup_paths: list[str] = []

        class FakeAfc:
            def __init__(self, rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def makedirs(self, path: str):
                pass

            async def set_file_contents(self, path: str, data: bytes):
                pass

            async def rm_single(self, path: str, force: bool = False):
                cleanup_paths.append(path)

        class RejectingInstaller:
            def __init__(self, *, lockdown):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def send_package(self, cmd, options, handler, package_path):
                nonlocal install_attempts
                install_attempts += 1
                raise AppInstallError("ApplicationVerificationFailed: invalid signature")

        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td))
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
            )
            drv._rsd = object()
            try:
                mods = _fake_pmd3_modules(afc_cls=FakeAfc, installer_cls=RejectingInstaller)
                with patch.dict(sys.modules, mods):
                    with self.assertRaises(AppInstallError):
                        asyncio.run(drv._async_install_ipa(ipa))
                self.assertEqual(install_attempts, 1)
                self.assertEqual(len(cleanup_paths), 1)
            finally:
                drv.close()


class TestPhysicalIphonePreInstallCloseAndAutoLaunch(unittest.TestCase):
    def test_auto_launch_is_false_by_default_when_target_is_in_app_installs(self) -> None:
        bundle = _make_pairing_bundle()
        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td))
            # Both target_bundle_id AND app_installs set with default auto_launch=None:
            # must NOT auto-launch the old app before app.install runs!
            drv_default = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                target_bundle_id="me.parlor.ios.debug",
                app_installs={"me.parlor.ios.debug": str(ipa)},
            )
            # Explicit auto_launch=True still overrides.
            drv_forced = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                target_bundle_id="me.parlor.ios.debug",
                app_installs={"me.parlor.ios.debug": str(ipa)},
                auto_launch=True,
            )
            # Target app NOT in app_installs keeps auto_launch=True by default.
            drv_no_install = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                target_bundle_id="me.parlor.ios.debug",
            )
            try:
                self.assertFalse(drv_default.auto_launch)
                self.assertTrue(drv_forced.auto_launch)
                self.assertTrue(drv_no_install.auto_launch)
            finally:
                drv_default.close()
                drv_forced.close()
                drv_no_install.close()

    def test_terminate_app_discovers_live_pid_even_when_stale_active_pid_is_set(self) -> None:
        bundle = _make_pairing_bundle()
        killed_pids: list[int] = []
        lookup_calls = 0

        class FakeDvtProvider:
            def __init__(self, rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

        class FakeDeviceInfo:
            def __init__(self, dvt):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def proclist(self):
                # After PID 888 is killed, report no remaining Parlor process.
                if 888 in killed_pids:
                    return []
                return [
                    {
                        "pid": 888,
                        "name": "Parlor",
                        "realAppName": "/private/var/containers/Bundle/Application/UUID/Parlor.app/Parlor",
                        "isApplication": True,
                    }
                ]

        class FakeProcessControl:
            def __init__(self, dvt):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def process_identifier_for_bundle_identifier(self, bid: str) -> int:
                nonlocal lookup_calls
                lookup_calls += 1
                if bid == "me.parlor.ios.debug" and 777 not in killed_pids:
                    return 777
                return 0

            async def kill(self, pid: int) -> None:
                killed_pids.append(pid)

        class FakeInstaller:
            def __init__(self, *, lockdown):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def lookup(self, options):
                return {
                    "me.parlor.ios.debug": {
                        "Path": "/private/var/containers/Bundle/Application/UUID/Parlor.app",
                        "CFBundleExecutable": "Parlor",
                    }
                }

        class FakeAfc:
            def __init__(self, rsd):
                pass

        drv = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            app_ids={"me.parlor.ios.debug"},
        )
        drv._rsd = object()
        # Simulate a stale active_pid from an earlier launch — live discovery MUST still run!
        drv.active_bundle_id = "me.parlor.ios.debug"
        drv.active_pid = 111
        try:
            mods = _fake_pmd3_modules(
                afc_cls=FakeAfc,
                installer_cls=FakeInstaller,
                dvt_provider_cls=FakeDvtProvider,
                device_info_cls=FakeDeviceInfo,
                process_control_cls=FakeProcessControl,
            )
            with patch.dict(sys.modules, mods), patch("ios_physical_driver.asyncio.sleep", return_value=None):
                terminated = asyncio.run(drv._async_terminate_app("me.parlor.ios.debug", executable_name="Parlor"))
            self.assertTrue(terminated)
            # Direct bundle lookup PID (777), proclist PID (888), and stale active_pid (111) all killed.
            self.assertEqual(killed_pids, [777, 888, 111])
            self.assertGreaterEqual(lookup_calls, 2)  # Initial discovery + post-kill exit verification
            self.assertIsNone(drv.active_pid)
        finally:
            drv.close()

    def test_app_install_reterminates_after_slow_afc_upload_right_before_installation_proxy(self) -> None:
        bundle = _make_pairing_bundle()
        events: list[str] = []
        term_calls = 0

        class FakeAfc:
            def __init__(self, rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def makedirs(self, path: str):
                pass

            async def set_file_contents(self, path: str, data: bytes):
                events.append("afc:upload")

            async def rm_single(self, path: str, force: bool = False):
                events.append("afc:rm")

        class FakeInstaller:
            def __init__(self, *, lockdown):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def send_package(self, cmd, options, handler, package_path):
                events.append("install_proxy:send_package")

        with tempfile.TemporaryDirectory() as td:
            ipa = _make_signed_ipa(Path(td))
            drv = RemotePhysicalIosDriver(
                remote_host="100.64.0.9",
                pairing_bundle=bundle,
                backend_mode="native",
                app_ids={"me.parlor.ios.debug"},
                app_installs={"me.parlor.ios.debug": str(ipa)},
            )
            drv._rsd = object()
            drv._native = MagicMock()
            drv._loop_thread = MagicMock()
            drv._loop_thread.run.side_effect = lambda coro, timeout=60.0: asyncio.run(coro)

            async def fake_terminate(bid, *, executable_name=None):
                nonlocal term_calls
                term_calls += 1
                events.append(f"terminate#{term_calls}:{bid}")
                # Simulate user opening the app during the slow AFC upload (2nd check catches it).
                return term_calls == 2

            drv._async_terminate_app = fake_terminate  # type: ignore[method-assign]
            try:
                mods = _fake_pmd3_modules(afc_cls=FakeAfc, installer_cls=FakeInstaller)
                with patch.dict(sys.modules, mods), patch("ios_physical_driver.asyncio.sleep", return_value=None):
                    res = drv.execute("app.install", {"id": "me.parlor.ios.debug"})
                self.assertTrue(res["ok"])
                self.assertTrue(res["terminated_existing"])
                self.assertEqual(
                    events,
                    [
                        "terminate#1:me.parlor.ios.debug",
                        "afc:upload",
                        "terminate#2:me.parlor.ios.debug",
                        "install_proxy:send_package",
                        "afc:rm",
                    ],
                )
            finally:
                drv.close()

    def test_usb_physical_ios_mobile_driver_install_terminates_before_install(self) -> None:
        drv = object.__new__(MobileDriver)
        drv.target = "ios"
        drv.is_physical_ios = True
        drv.device = "00008140-0011223344556677"

        order: list[str] = []

        def fake_term(udid: str, bid: str):
            order.append(f"terminate:{udid}:{bid}")
            return {"id": bid, "terminated": True, "previous_pid": 4321}

        def fake_install(udid: str, artifact: str):
            order.append(f"install:{udid}:{artifact}")
            return {"udid": udid, "installed": True}

        with (
            patch("mobile_driver.ios_physical_terminate", side_effect=fake_term),
            patch("mobile_driver.ios_physical_install", side_effect=fake_install),
            patch("mobile_driver.time.sleep") as msleep,
        ):
            res = drv._install("me.parlor.ios.debug", "/tmp/Parlor.ipa")

        self.assertEqual(res, {"id": "me.parlor.ios.debug"})
        self.assertEqual(
            order,
            [
                "terminate:00008140-0011223344556677:me.parlor.ios.debug",
                "install:00008140-0011223344556677:/tmp/Parlor.ipa",
            ],
        )
        msleep.assert_called_once_with(0.5)


if __name__ == "__main__":
    unittest.main()
