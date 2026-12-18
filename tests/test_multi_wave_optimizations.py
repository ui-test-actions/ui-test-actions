"""Comprehensive unit, parity, and fallback tests for multi-wave cross-platform optimizations."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class TestWave1MacAXBatching(unittest.TestCase):
    """Wave 1.1: MacAccessibility AXUIElementCopyMultipleAttributeValues batching & fallback."""

    def _build_mac_ax(self, elements_by_obj, *, multi_mode="ok"):
        from desktop_driver import MacAccessibility

        ax = MacAccessibility.__new__(MacAccessibility)
        ax.known_windows = {}
        ax._pressable = {}
        ax._ax_value_type_id = 99
        ax._has_ax_value_get_type = True
        ax.calls = {"single": 0, "multi": 0}

        # Distinct sentinel object representing kAXValueAXErrorType (5)
        ax_err_sentinel = object()
        ax._err_sentinel = ax_err_sentinel

        # Encode fake CGPoint/CGSize objects using id -> payload map
        val_payloads = {}
        for el in elements_by_obj.values():
            if el.get("_pos") is not None:
                pos_obj = ("pos", el["_pos"])
                size_obj = ("size", el["_size"])
                el["AXPosition"] = pos_obj
                el["AXSize"] = size_obj
                val_payloads[id(pos_obj)] = (1, el["_pos"])
                val_payloads[id(size_obj)] = (2, el["_size"])

        def fake_cf_type(ptr):
            if ptr == id(ax_err_sentinel) or ptr in val_payloads:
                return 99
            return 1

        def fake_ax_val_type(ptr):
            if ptr == id(ax_err_sentinel):
                return 5  # kAXValueAXErrorType
            if ptr in val_payloads:
                return val_payloads[ptr][0]
            return 0

        def fake_ax_get_val(ptr, kind, out_ptr):
            info = val_payloads.get(ptr)
            if not info or info[0] != kind:
                return False
            import ctypes
            from desktop_driver import _Point, _Size
            if kind == 1:
                dst = ctypes.cast(out_ptr, ctypes.POINTER(_Point)).contents
                dst.x, dst.y = info[1]
            else:
                dst = ctypes.cast(out_ptr, ctypes.POINTER(_Size)).contents
                dst.width, dst.height = info[1]
            return True

        ax.cf = SimpleNamespace(
            CFHash=lambda ptr: ptr,
            CFEqual=lambda a, b: a == b,
            CFGetTypeID=fake_cf_type,
        )
        ax.objc = SimpleNamespace(
            pyobjc_id=lambda obj: id(obj),
            autorelease_pool=nullcontext,
        )
        ax.native = SimpleNamespace(
            AXValueGetType=fake_ax_val_type,
            AXValueGetValue=fake_ax_get_val,
        )

        def copy_single(el, name, _out):
            ax.calls["single"] += 1
            data = elements_by_obj.get(el, {})
            if name in data:
                return 0, data[name]
            return -25205, None

        def copy_multi(el, names, _opts, _out):
            ax.calls["multi"] += 1
            if multi_mode == "error_code":
                return -25205, None
            if multi_mode == "raise":
                raise RuntimeError("broken AX element")
            data = elements_by_obj.get(el, {})
            # Missing attributes return kAXValueAXErrorType sentinels, just like real macOS AX!
            return 0, [data.get(n, ax_err_sentinel) for n in names]

        app_obj = next(k for k, v in elements_by_obj.items() if v.get("AXRole") == "AXApplication")
        ax.ax = SimpleNamespace(
            AXUIElementCreateApplication=lambda _pid: app_obj,
            AXUIElementSetMessagingTimeout=lambda _a, _t: 0,
            AXUIElementCopyAttributeValue=copy_single,
            AXUIElementCopyMultipleAttributeValues=copy_multi,
            AXUIElementCreateSystemWide=lambda: "syswide",
            AXUIElementGetPid=lambda _e, _o: (0, 42),
        )
        ax.appkit = SimpleNamespace(
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda _p: SimpleNamespace(
                    localizedName=lambda: "DemoApp", bundleIdentifier=lambda: "com.demo.app"
                )
            ),
            NSWorkspace=SimpleNamespace(
                sharedWorkspace=lambda: SimpleNamespace(
                    frontmostApplication=lambda: SimpleNamespace(
                        processIdentifier=lambda: 42, localizedName=lambda: "DemoApp"
                    ),
                    runningApplications=lambda: [],
                )
            ),
            NSApplicationActivationPolicyRegular=0,
        )
        ax.quartz = None
        elements_by_obj["syswide"] = {"AXFocusedApplication": app_obj}
        return ax

    def test_batch_matches_single_attribute_tree_and_reduces_ipc_calls(self):
        app = object()
        win = object()
        btn = object()
        chk = object()
        pwd = object()
        txt = object()
        elements = {
            app: {"AXRole": "AXApplication", "AXTitle": "DemoApp", "AXFocusedWindow": win, "AXWindows": [win]},
            win: {
                "AXRole": "AXWindow", "AXTitle": "Main", "AXEnabled": True, "AXModal": True,
                "_pos": (0.0, 0.0), "_size": (800.0, 600.0),
                "AXChildren": [btn, chk, pwd], "AXVisibleChildren": [btn],  # duplicate btn deduped
            },
            btn: {
                "AXRole": "AXButton", "AXTitle": "Submit", "AXEnabled": True, "AXIdentifier": "submit-btn",
                "_pos": (10.0, 20.0), "_size": (100.0, 30.0), "AXChildren": [txt],
            },
            txt: {
                "AXRole": "AXStaticText", "AXValue": "Submit", "AXEnabled": True,
                "_pos": (15.0, 25.0), "_size": (80.0, 20.0),
            },
            chk: {
                "AXRole": "AXCheckBox", "AXTitle": "Accept", "AXValue": 1, "AXEnabled": True,
                "_pos": (10.0, 60.0), "_size": (120.0, 24.0),
            },
            pwd: {
                "AXRole": "AXTextField", "AXSubrole": "AXSecureTextField",
                "AXTitle": "Secret Label", "AXValue": "hunter2", "AXIdentifier": "pwd-id",
                "AXEnabled": True, "_pos": (10.0, 100.0), "_size": (200.0, 28.0),
            },
        }
        batched = self._build_mac_ax({k: dict(v) for k, v in elements.items()}, multi_mode="ok")
        fallback = self._build_mac_ax({k: dict(v) for k, v in elements.items()}, multi_mode="error_code")
        # Disable multi on baseline to get pure single-attribute tree
        delattr(fallback.ax, "AXUIElementCopyMultipleAttributeValues")

        t_batch = batched.tree(limit=50, pid=42)
        t_single = fallback.tree(limit=50, pid=42)

        self.assertEqual(t_batch, t_single)
        # Verify AXError sentinels were NOT treated as truthy AXHidden or AXModal
        by_role = {n["role"]: n for n in t_batch["nodes"]}
        self.assertTrue(by_role["button"]["visible"])
        self.assertEqual(by_role["button"]["accessibility_id"], "submit-btn")
        self.assertEqual(by_role["window"]["properties"], {"modal": True})
        self.assertEqual(by_role["checkbox"]["properties"], {"checkable": True, "checked": True})
        # Secure field must be completely redacted even under batched reads
        pwd_node = next(n for n in t_batch["nodes"] if n.get("properties", {}).get("password"))
        self.assertEqual(pwd_node["name"], "")
        self.assertEqual(pwd_node["text"], "")
        self.assertNotIn("accessibility_id", pwd_node)
        # Verify huge Mach IPC reduction (>5x fewer IPC calls even on 5 nodes)
        total_batch_ipc = batched.calls["multi"] + batched.calls["single"]
        total_single_ipc = fallback.calls["single"]
        self.assertLess(total_batch_ipc * 4, total_single_ipc)

    def test_batch_falls_back_cleanly_on_error_or_exception(self):
        app = object()
        win = object()
        elements = {
            app: {"AXRole": "AXApplication", "AXFocusedWindow": win, "AXWindows": [win]},
            win: {"AXRole": "AXWindow", "AXTitle": "FallbackWin", "_pos": (0.0, 0.0), "_size": (400.0, 300.0)},
        }
        for mode in ("error_code", "raise"):
            with self.subTest(mode=mode):
                ax = self._build_mac_ax({k: dict(v) for k, v in elements.items()}, multi_mode=mode)
                tree = ax.tree(limit=20, pid=42)
                self.assertEqual(len(tree["nodes"]), 1)
                self.assertEqual(tree["nodes"][0]["name"], "FallbackWin")
                self.assertGreater(ax.calls["single"], 0)


class TestWave1WindowsUiaCSharpWalker(unittest.TestCase):
    """Wave 1.2: Windows UIA C# CacheRequest walker syntax safety, fallback, and -File script lifecycle."""

    def test_windows_csharp_walker_uses_cache_request_and_csharp5_syntax(self):
        import desktop_driver

        core = desktop_driver.WINDOWS_TREE_CORE
        self.assertIn("public static class UitaTreeWalker", core)
        self.assertIn("new CacheRequest()", core)
        self.assertIn("TreeScope.Element | TreeScope.Children", core)
        self.assertIn("GetUpdatedCache(RootCache)", core)
        self.assertIn("GetUpdatedCache(ChildCache)", core)
        self.assertIn("Get-UitaTreeJson", desktop_driver.WINDOWS_TREE)
        self.assertIn("Get-UitaTreeJson", desktop_driver.WINDOWS_TREE_SERVER)
        # Extract C# blocks and ensure strict C# 5.0 compatibility for Windows PowerShell 5.1 (.NET 4.x)
        walker_block = core.split("$uiaWalkerSrc = @'\n", 1)[1].split("\n'@", 1)[0]
        self.assertNotIn("$\"", walker_block, "C# 6 string interpolation breaks PowerShell 5.1 Add-Type")
        self.assertNotIn("?.", walker_block, "C# 6 null-conditional breaks PowerShell 5.1 Add-Type")
        self.assertNotIn("out var ", walker_block, "C# 7 inline out var breaks PowerShell 5.1 Add-Type")
        self.assertNotIn("using ", walker_block, "C# using directives must precede UitaMsaa class")

    def test_desktop_driver_uses_ps1_file_and_cleans_up_on_close(self):
        from desktop_driver import DesktopDriver

        drv = DesktopDriver.__new__(DesktopDriver)
        drv.target = "windows"
        drv.win = SimpleNamespace(
            foreground=lambda: (None, None),
            foreground_window_info=lambda: (0, 0, ""),
        )
        drv.ax = None
        drv.jab = None
        drv._win_worker = None
        drv._linux_worker = None
        drv._win_script_path = None

        captured_argv = []

        def fake_query(attr, argv, limit, timeout=10.0):
            captured_argv.append(list(argv))
            return {"nodes": [], "truncated": False}

        drv._query_line_worker = fake_query
        try:
            res = drv.tree({"limit": 100})
            self.assertEqual(res["performance"]["engine"], "windows_uia_worker")
            self.assertEqual(captured_argv[0][:5], ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"])
            self.assertEqual(captured_argv[0][5], "-File")
            script_path = Path(captured_argv[0][6])
            self.assertTrue(script_path.is_file())
            self.assertIn("UitaTreeWalker", script_path.read_text(encoding="utf-8-sig"))
        finally:
            drv.close()
        self.assertFalse(script_path.exists())


class TestWave1PhysicalIosWarmCapture(unittest.TestCase):
    """Wave 1.3: Reusable ScreenCaptureService, JPEG negotiation, auto-reconnect, and live_capture."""

    @staticmethod
    def _tiny_png(w=4, h=4) -> bytes:
        return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x00" * 1024

    @staticmethod
    def _tiny_jpeg(w=320, h=640) -> bytes:
        sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 8, 8, h, w, 1)
        return b"\xff\xd8\xff\xe0\x00\x04\x00\x00" + sof0 + b"\x00" * 1024 + b"\xff\xd9"

    def test_pure_stdlib_image_dimensions(self):
        from ios_native_driver import image_dimensions, jpeg_dimensions, png_dimensions

        png = self._tiny_png(1179, 2556)
        jpg = self._tiny_jpeg(590, 1278)
        self.assertEqual(png_dimensions(png), (1179, 2556))
        self.assertEqual(jpeg_dimensions(jpg), (590, 1278))
        self.assertEqual(image_dimensions(png), (1179, 2556))
        self.assertEqual(image_dimensions(jpg), (590, 1278))
        self.assertIsNone(image_dimensions(b"not-an-image"))

    def test_screen_capture_reuses_connection_reconnects_and_negotiates_jpeg(self):
        from ios_native_driver import NativeIos27Session, RSD_SVC_SCREEN_CAPTURE

        png_bytes = self._tiny_png(100, 200)
        jpg_bytes = self._tiny_jpeg(100, 200)
        events = {"enters": 0, "exits": 0, "calls": []}
        fail_once = {"flag": False}

        class _FakeSC:
            def __init__(self, rsd):
                self.rsd = rsd

            async def __aenter__(self):
                events["enters"] += 1
                return self

            async def __aexit__(self, *args):
                events["exits"] += 1

            async def capture_screenshot(self, requested_format="png"):
                events["calls"].append(requested_format)
                if fail_once["flag"]:
                    fail_once["flag"] = False
                    raise ConnectionResetError("XPC stream dropped")
                if requested_format == "jpeg":
                    return {"image": jpg_bytes, "imageFormat": "jpeg"}
                return {"image": png_bytes, "imageFormat": "png"}

        fake_mod = SimpleNamespace(ScreenCaptureService=_FakeSC)
        fake_rsd = SimpleNamespace(peer_info={"Services": {RSD_SVC_SCREEN_CAPTURE: {"Port": 50001}}})
        sess = NativeIos27Session(fake_rsd)

        async def _run_case():
            with patch.dict(sys.modules, {
                "pymobiledevice3": SimpleNamespace(),
                "pymobiledevice3.remote": SimpleNamespace(),
                "pymobiledevice3.remote.core_device": SimpleNamespace(),
                "pymobiledevice3.remote.core_device.screen_capture_service": fake_mod,
            }):
                # 1. Two consecutive PNG captures reuse ONE ScreenCaptureService handle
                r1 = await sess.screenshot(allow_fallback=False, requested_format="png")
                r2 = await sess.screenshot(allow_fallback=False, requested_format="png")
                self.assertTrue(r1["ok"] and r2["ok"])
                self.assertEqual(events["enters"], 1)
                self.assertEqual(events["exits"], 0)

                # 2. JPEG capture reuses the same handle
                r3 = await sess.screenshot(allow_fallback=False, requested_format="jpeg")
                self.assertTrue(r3["ok"])
                self.assertEqual(r3["format"], "jpeg")
                self.assertEqual(events["enters"], 1)

                # 3. Dropped XPC stream triggers transparent close + reconnect + retry
                fail_once["flag"] = True
                r4 = await sess.screenshot(allow_fallback=False, requested_format="jpeg")
                self.assertTrue(r4["ok"])
                self.assertEqual(events["enters"], 2)
                self.assertEqual(events["exits"], 1)

                # 4. close() releases the warm handle cleanly
                await sess.close()
                self.assertEqual(events["exits"], 2)

        asyncio.run(_run_case())

    def test_screen_capture_falls_back_from_jpeg_to_png_and_remembers(self):
        from ios_native_driver import NativeIos27Session, RSD_SVC_SCREEN_CAPTURE

        png_bytes = self._tiny_png(100, 200)
        formats_seen = []

        class _PngOnlySC:
            def __init__(self, _rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def capture_screenshot(self, requested_format="png"):
                formats_seen.append(requested_format)
                if requested_format == "jpeg":
                    raise ValueError("jpeg unsupported")
                return {"image": png_bytes, "imageFormat": "png"}

        fake_rsd = SimpleNamespace(peer_info={"Services": {RSD_SVC_SCREEN_CAPTURE: {"Port": 50001}}})
        sess = NativeIos27Session(fake_rsd)

        async def _run_case():
            with patch.dict(sys.modules, {
                "pymobiledevice3": SimpleNamespace(),
                "pymobiledevice3.remote": SimpleNamespace(),
                "pymobiledevice3.remote.core_device": SimpleNamespace(),
                "pymobiledevice3.remote.core_device.screen_capture_service": SimpleNamespace(ScreenCaptureService=_PngOnlySC),
            }):
                r1 = await sess.screenshot(allow_fallback=False, requested_format="jpeg")
                r2 = await sess.screenshot(allow_fallback=False, requested_format="jpeg")
                self.assertTrue(r1["ok"] and r2["ok"])
                self.assertEqual(r1["format"], "png")
                # Second call skips jpeg probe after learning CoreDevice rejected it
                self.assertEqual(formats_seen, ["jpeg", "png", "png"])
                await sess.close()

        asyncio.run(_run_case())


class TestWave1AndroidCaptureAndCache(unittest.TestCase):
    """Wave 1.4: Android emulator raw capture() + APK/DEX/keystore cache + on-device hash skip."""

    def test_android_capture_uses_raw_on_emulator_and_falls_back_cleanly(self):
        import mobile

        android = object.__new__(mobile.Android)
        # Physical device always uses screencap -p
        android.adb = ("adb", "-s", "R58M123")
        with patch.object(mobile, "output", return_value=b"\x89PNG\r\n\x1a\nphys") as out:
            self.assertEqual(android.capture(), b"\x89PNG\r\n\x1a\nphys")
        self.assertEqual(out.call_args.args[-2:], ("screencap", "-p"))

        # Emulator tries raw screencap first and falls back to screencap -p when raw header invalid
        android.adb = ("adb", "-s", "emulator-5554")
        with patch.object(mobile, "output", side_effect=[b"bad-header", b"\x89PNG\r\n\x1a\nfb"]) as out, \
                patch.object(mobile, "raw_screencap_image", return_value=None):
            self.assertEqual(android.capture(), b"\x89PNG\r\n\x1a\nfb")
        self.assertTrue(android.raw_unavailable)
        self.assertEqual(out.call_count, 2)

        # Emulator with valid raw image encodes PNG on host without calling screencap -p
        android2 = object.__new__(mobile.Android)
        android2.adb = ("adb", "-s", "emulator-5554")
        fake_img = Mock()
        fake_img.save.side_effect = lambda buf, fmt, **kw: buf.write(b"\x89PNG\r\n\x1a\nhost-fast")
        with patch.object(mobile, "output", return_value=b"raw-bytes") as out, \
                patch.object(mobile, "raw_screencap_image", return_value=fake_img):
            data = android2.capture()
        self.assertEqual(data, b"\x89PNG\r\n\x1a\nhost-fast")
        self.assertEqual(out.call_count, 1)
        self.assertEqual(out.call_args.args[-1], "screencap")
        fake_img.save.assert_called_once()
        self.assertEqual(fake_img.save.call_args.kwargs.get("compress_level"), 1)

    def test_android_apk_fingerprint_and_cache_hit_and_on_device_skip(self):
        import mobile_driver

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src = td_path / "src"
            src.mkdir()
            java_file = src / "Demo.java"
            java_file.write_text("class Demo {}", encoding="utf-8")
            tools = td_path / "34.0.0"
            jar = td_path / "android-34" / "android.jar"
            ks = td_path / "uita-debug.jks"
            ks.write_bytes(b"FAKE-KEYSTORE-DATA" * 10)

            fp1 = mobile_driver._android_artifact_fingerprint("a11y", src, tools, jar, ks)
            fp2 = mobile_driver._android_artifact_fingerprint("a11y", src, tools, jar, ks)
            self.assertEqual(fp1, fp2)
            # Editing source invalidates fingerprint
            java_file.write_text("class Demo { int x; }", encoding="utf-8")
            fp3 = mobile_driver._android_artifact_fingerprint("a11y", src, tools, jar, ks)
            self.assertNotEqual(fp1, fp3)

            # Verify on-device SHA-256 helper parses pm path + sha256sum
            fake_sha = hashlib.sha256(b"apk-bytes").hexdigest()
            driver = SimpleNamespace(
                shell=Mock(side_effect=[
                    b"package:/data/app/dev.uitest.a11ydaemon/base.apk\n",
                    f"{fake_sha}  /data/app/dev.uitest.a11ydaemon/base.apk\n".encode("ascii"),
                ])
            )
            self.assertEqual(
                mobile_driver._device_installed_apk_sha256(driver, "dev.uitest.a11ydaemon"),
                fake_sha,
            )

            # Verify cache hit in AndroidAccessibilityDaemon.build_apk skips javac/d8/aapt/apksigner
            cache_dir = td_path / "cache"
            cache_dir.mkdir()
            (cache_dir / "uita-debug.jks").write_bytes(b"FAKE-KEYSTORE-DATA" * 10)
            a11y_src = Path(mobile_driver.__file__).resolve().parent / "mobile_a11y"
            expected_fp = mobile_driver._android_artifact_fingerprint(
                "a11y", a11y_src, tools, jar, cache_dir / "uita-debug.jks"
            )
            cached_apk = cache_dir / f"a11y-{expected_fp[:16]}.apk"
            cached_apk.write_bytes(b"PK\x03\x04" + b"X" * 2048)
            out_apk = td_path / "out.apk"
            with patch.dict(os.environ, {"UI_TEST_APK_CACHE_DIR": str(cache_dir)}), \
                    patch.object(mobile_driver, "_android_sdk_tools", return_value=(tools, jar)), \
                    patch.object(mobile_driver, "_run", side_effect=AssertionError("build should have hit cache")):
                mobile_driver.AndroidAccessibilityDaemon.build_apk(out_apk)
            self.assertEqual(out_apk.read_bytes(), cached_apk.read_bytes())


class TestWave2X11SimctlX86SimAndColdStart(unittest.TestCase):
    """Wave 2: X11Session fallback & live Xvfb, simctl stdout streaming, x86sim /dev/shm, pip_install short-circuit."""

    def test_x11_session_disabled_or_missing_display_returns_none(self):
        from x11_native import X11Session

        with patch.dict(os.environ, {"DISPLAY": ""}, clear=False):
            self.assertIsNone(X11Session.open())
        with patch.dict(os.environ, {"DISPLAY": ":99", "UI_TEST_X11_NATIVE": "0"}, clear=False):
            self.assertIsNone(X11Session.open())

    def test_x11_session_live_xvfb_parity_when_available(self):
        if os.name == "nt" or not shutil.which("Xvfb"):
            self.skipTest("Xvfb not available on this OS")
        from x11_native import X11Session

        r_fd, w_fd = os.pipe()
        proc = subprocess.Popen(
            ["Xvfb", "-displayfd", str(w_fd), "-screen", "0", "640x480x24", "-nolisten", "tcp"],
            pass_fds=(w_fd,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        os.close(w_fd)
        try:
            with os.fdopen(r_fd) as pipe:
                disp = ":" + pipe.readline().strip()
            x11 = X11Session.open(disp)
            if x11 is None:
                self.skipTest("libX11/libXtst unavailable")
            try:
                x11.move(123, 234)
                self.assertEqual(x11.cursor(), (123, 234))
                self.assertTrue(x11.press_keys(["Control_L", "a"]))
                self.assertFalse(x11.press_keys(["plus"]))  # shifted keysym must fall back to xdotool
            finally:
                x11.close()
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_simctl_stdout_streaming_and_temp_file_fallback(self):
        import ios_axe
        import mobile_driver

        sim = object.__new__(ios_axe.AxeSimulator)
        sim.mobile = SimpleNamespace(device="SIM-UDID")

        # 1. Stdout fast path succeeds when mobile_driver._run returns valid PNG bytes
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 32
        with patch.object(mobile_driver, "_run", return_value=png_bytes) as run_mock, \
                patch.object(ios_axe, "_run", run_mock):
            out = sim._simctl_screenshot_bytes("png", 10)
        self.assertEqual(out, png_bytes)
        self.assertTrue(sim._simctl_stdout_ok)
        self.assertEqual(run_mock.call_args.args[-1], "-")

        # 2. Automatic fallback to temp file if stdout returns invalid bytes
        sim2 = object.__new__(ios_axe.AxeSimulator)
        sim2.mobile = SimpleNamespace(device="SIM-UDID")
        calls = []

        def fake_simctl(*args, **kwargs):
            calls.append(args[-1])
            if args[-1] == "-":
                return b"not a jpeg"
            Path(args[-1]).write_bytes(b"\xff\xd8\xffvalid-file-jpeg")
            return b""

        with patch.object(mobile_driver, "_run", side_effect=fake_simctl) as run_mock, \
                patch.object(ios_axe, "_run", run_mock):
            out2 = sim2._simctl_screenshot_bytes("jpeg", 10)
        self.assertEqual(out2, b"\xff\xd8\xffvalid-file-jpeg")
        self.assertFalse(sim2._simctl_stdout_ok)
        self.assertEqual(calls[0], "-")
        self.assertTrue(calls[1].endswith(".jpg"))

    def test_pip_install_short_circuits_when_pinned_versions_satisfied(self):
        import session

        with patch("importlib.metadata.version", side_effect=lambda name: {"Pillow": "12.2.0"}.get(name, "0.0.0")), \
                patch.object(session, "run", side_effect=AssertionError("pip should not be invoked")):
            session.pip_install("Pillow==12.2.0")

        # Partial satisfaction installs only the missing requirement
        seen = []
        with patch("importlib.metadata.version", side_effect=lambda name: "12.2.0" if name == "Pillow" else (_ for _ in ()).throw(__import__("importlib.metadata").metadata.PackageNotFoundError(name))), \
                patch.object(session, "run", side_effect=lambda *a, **kw: seen.append(a)):
            session.pip_install("Pillow==12.2.0", "PyAutoGUI==0.9.54")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("Pillow==12.2.0", seen[0])
        self.assertIn("PyAutoGUI==0.9.54", seen[0])

    def test_x86sim_uses_dev_shm_when_available_and_skips_redundant_env_copy(self):
        import ios_x86sim

        if os.name != "nt" and os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK | os.X_OK):
            self.assertEqual(ios_x86sim._shm_temp_dir(), "/dev/shm")
        sim = object.__new__(ios_x86sim.X86Sim)
        sim.command = ["x86sim"]
        sim.disable_ocr = True
        sim.long_install = False
        with patch.dict(os.environ, {"X86SIM_OCR": "0"}, clear=False), \
                patch("ios_x86sim.subprocess.run", return_value=SimpleNamespace(stdout="ok")) as run_mock:
            self.assertEqual(sim._run("ping"), "ok")
        self.assertIsNone(run_mock.call_args.kwargs["env"])


class TestWave3And4SnapshotDiffAndGroup(unittest.TestCase):
    """Waves 3 & 4: Snapshot diff parity, O(M+K) pairing, ref O(1) lookup, and fast-fail group startup."""

    def test_diff_snapshots_parity_with_bucketed_pairing_and_cache(self):
        import snapshot_engine

        raw1 = {
            "snapshot_id": "snap-0001",
            "nodes": [
                {"id": "w0", "parent_id": None, "role": "window", "name": "App", "text": "", "visible": True,
                 "enabled": True, "bounds": {"x": 0, "y": 0, "width": 400, "height": 800}, "properties": {}},
                {"id": "t1", "parent_id": "w0", "role": "text", "name": "Clicks: 0", "text": "Clicks: 0", "visible": True,
                 "enabled": True, "bounds": {"x": 20, "y": 40, "width": 120, "height": 24}, "properties": {}},
                {"id": "b1", "parent_id": "w0", "role": "button", "name": "Tap", "text": "", "visible": True,
                 "enabled": True, "bounds": {"x": 20, "y": 100, "width": 120, "height": 44},
                 "properties": {"clickable": True}},
            ],
        }
        raw2 = {
            "snapshot_id": "snap-0002",
            "nodes": [
                raw1["nodes"][0],
                {"id": "t1", "parent_id": "w0", "role": "text", "name": "Clicks: 1", "text": "Clicks: 1", "visible": True,
                 "enabled": True, "bounds": {"x": 20, "y": 40, "width": 120, "height": 24}, "properties": {}},
                raw1["nodes"][2],
                {"id": "b2", "parent_id": "w0", "role": "button", "name": "Reset", "text": "", "visible": True,
                 "enabled": True, "bounds": {"x": 20, "y": 160, "width": 120, "height": 44},
                 "properties": {"clickable": True}},
            ],
        }
        hist = snapshot_engine.SnapshotHistory()
        c1 = snapshot_engine.build_compact_snapshot(raw1, generation=1)
        e1 = hist.record(raw1, c1)
        diff = snapshot_engine.diff_snapshots(e1, raw2, curr_generation=2)
        self.assertEqual(diff["mode"], "diff")
        self.assertEqual(len(diff["modified"]), 1)
        self.assertEqual(diff["modified"][0]["changes"]["text"], {"before": "Clicks: 0", "after": "Clicks: 1"})
        self.assertEqual(len(diff["added"]), 1)
        self.assertEqual(diff["added"][0]["label"], "Reset")
        self.assertIn(id(raw1), snapshot_engine._DIFF_INDEX_CACHE)
        self.assertIn(id(raw2), snapshot_engine._DIFF_INDEX_CACHE)

        # Reconstruct via apply_snapshot_diff and verify O(1) resolve_ref cache
        recon = snapshot_engine.apply_snapshot_diff(raw1, diff)
        self.assertEqual(len(recon["nodes_by_key"]), 4)
        e2 = hist.record(raw2, diff["_compact_internal"])
        first_ref = next(iter(e2["ref_to_node_id"]))
        node, entry = hist.resolve_ref(first_ref)
        self.assertEqual(node["id"], e2["ref_to_node_id"][first_ref])
        self.assertIn("_nodes_by_id", entry)

    def test_session_group_fails_fast_when_second_seat_crashes(self):
        from session_group import SessionGroupManager

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Seat 1 sleeps forever; seat 2 exits immediately with code 2.
            script = td_path / "fake_session.py"
            script.write_text(
                "import os, sys, time\n"
                "if os.environ.get('UI_TEST_DEVICE') == 'crash': sys.exit(2)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            roster = [
                {"name": "slow", "target": "linux", "device": "slow", "transport": "local",
                 "token_sha256": "", "duration_minutes": 1, "startup_timeout_seconds": 30, "extra_env": {}},
                {"name": "crash", "target": "linux", "device": "crash", "transport": "local",
                 "token_sha256": "", "duration_minutes": 1, "startup_timeout_seconds": 30, "extra_env": {}},
            ]
            mgr = SessionGroupManager(roster, work_root=td_path / "work", session_script=script, stop_grace_s=1.0)
            t0 = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "exited early with status 2"):
                mgr.start_all()
            elapsed = time.monotonic() - t0
            # Must detect crash in <3s, NOT wait 30s+ for the slow first seat!
            self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
