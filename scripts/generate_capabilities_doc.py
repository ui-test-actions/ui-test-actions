#!/usr/bin/env python3
"""Generate docs/capabilities-matrix.md directly from the driver and contract implementations."""

from pathlib import Path
import sys
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app_processes import DesktopApps
from automation import Automation
from contract import COMMANDS
from desktop_driver import DesktopDriver
from ios_axe import AxeSimulator
from ios_physical_driver import RemotePhysicalIosDriver
from ios_x86sim import X86Sim
from ios_xctest import IosXCTestDriver
from mobile_driver import MobileDriver
from webdriver_driver import WebDriverMobile


def _driver_caps():
    # Android ADB (Emulator/Physical with Daemon + IME + TouchInjector + app-ids + environment + deeplinks)
    android_adb = object.__new__(MobileDriver)
    android_adb.target = "android"
    android_adb.legacy = Mock()
    android_adb.ime = Mock()
    android_adb.touch = Mock()
    android_adb.a11y_daemon = Mock()
    android_adb.is_physical_ios = False
    android_adb.app_ids = frozenset({"dev.example.app"})
    android_adb.install_paths = {"dev.example.app": "/tmp/app.apk"}
    android_adb.url_schemes = frozenset({"example"})
    android_adb.environment = Mock(capabilities=lambda: ("app.environment.capabilities", "app.locale.set", "app.permission.set"))

    # Android Appium
    android_wd = object.__new__(WebDriverMobile)
    android_wd.mobile = android_adb
    android_wd.target = "android"

    # iOS Simulator (AXe)
    ios_mobile = object.__new__(MobileDriver)
    ios_mobile.target = "ios"
    ios_mobile.legacy = None
    ios_mobile.ime = None
    ios_mobile.touch = None
    ios_mobile.a11y_daemon = None
    ios_mobile.is_physical_ios = False
    ios_mobile.app_ids = frozenset({"dev.example.app"})
    ios_mobile.install_paths = {"dev.example.app": "/tmp/App.app"}
    ios_mobile.url_schemes = frozenset({"example"})
    ios_mobile.environment = Mock(capabilities=lambda: ("app.environment.capabilities", "app.locale.set", "app.permission.set"))

    ios_axe = object.__new__(AxeSimulator)
    ios_axe.mobile = ios_mobile

    # iOS Physical (XCTest + devicectl)
    ios_phys_mobile = object.__new__(MobileDriver)
    ios_phys_mobile.target = "ios"
    ios_phys_mobile.legacy = None
    ios_phys_mobile.ime = None
    ios_phys_mobile.touch = None
    ios_phys_mobile.a11y_daemon = None
    ios_phys_mobile.is_physical_ios = True
    ios_phys_mobile.app_ids = frozenset({"dev.example.app"})
    ios_phys_mobile.install_paths = {"dev.example.app": "/tmp/App.app"}
    ios_phys_mobile.url_schemes = frozenset({"example"})
    ios_phys_mobile.environment = Mock(capabilities=lambda: ())

    ios_xctest = object.__new__(IosXCTestDriver)
    ios_xctest.mobile = ios_phys_mobile

    # iOS Physical Remote Native (iOS 27+ CoreDevice + remoteAXService, zero signing / Linux-compatible)
    ios_remote_native = object.__new__(RemotePhysicalIosDriver)
    ios_remote_native.mode = "native"
    ios_remote_native.rsd_capabilities = {
        "native_runner_free_screenshot_supported": True,
        "native_bulk_ax_tree_supported": True,
        "native_runner_free_touch_supported": True,
        "coredevice_pasteboard": True,
    }
    ios_remote_native.app_ids = {"dev.example.app"}
    ios_remote_native.app_installs = {"dev.example.app": "/tmp/App.ipa"}

    # Linux x86Sim iOS Simulator
    ios_x86sim = object.__new__(X86Sim)
    ios_x86sim.install_paths = {"dev.example.app": "/tmp/App.app"}

    # iOS Appium
    ios_wd = object.__new__(WebDriverMobile)
    ios_wd.mobile = ios_mobile
    ios_wd.target = "ios"

    # Desktop (Linux / macOS / Windows) with desktop-apps
    def desktop_caps(target):
        d = object.__new__(DesktopDriver)
        d.target = target
        d.win = Mock() if target == "windows" else None
        d.ax = Mock() if target == "macos" else None
        d.x11_clipboard = target == "linux"
        d.x11_windows = target == "linux"
        d.x11_tree = target == "linux"
        apps = object.__new__(DesktopApps)
        apps.driver = d
        apps.apps = {"app": (["/bin/true"], Path("/"))}
        return apps

    drivers = {
        "Android (ADB/Daemon)": android_adb,
        "Android (Appium)": android_wd,
        "iOS Sim (AXe)": ios_axe,
        "iOS Sim (Linux x86Sim)": ios_x86sim,
        "iOS Phys (Remote Native)": ios_remote_native,
        "iOS Phys (XCTest)": ios_xctest,
        "iOS (Appium)": ios_wd,
        "Linux": desktop_caps("linux"),
        "macOS": desktop_caps("macos"),
        "Windows": desktop_caps("windows"),
    }
    matrix = {}
    for label, drv in drivers.items():
        session = Mock(target=label.lower())
        auto = Automation(session, drv, exchange=Mock() if label in ("Linux", "macOS", "Windows") else None,
                          network=Mock(), diagnostics=Mock())
        matrix[label] = set(auto.capabilities().keys())
    return matrix


def render():
    matrix = _driver_caps()
    columns = list(matrix.keys())
    lines = [
        "# Per-driver capability matrix",
        "",
        "Generated directly from `contract.COMMANDS`, `automation.Automation.capabilities()`, and each driver's `capabilities()` implementation via `python3 scripts/generate_capabilities_doc.py`.",
        "",
        "| Command | " + " | ".join(columns) + " |",
        "| --- | " + " | ".join("---" for _ in columns) + " |",
    ]
    for cmd in sorted(COMMANDS.keys()):
        row = ["Yes" if cmd in matrix[col] else "—" for col in columns]
        lines.append(f"| `{cmd}` | " + " | ".join(row) + " |")
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    out = ROOT / "docs" / "capabilities-matrix.md"
    out.write_text(render(), encoding="utf-8")
    print(f"Wrote {out} ({len(COMMANDS)} commands)")
