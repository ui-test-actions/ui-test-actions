"""Comprehensive unit & contract test suite for v5.2.0 Physical iOS completion."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from contract import CommandError
import ios_native_ax as nax
from ios_native_driver import NativeIos27Session, probe_rsd_capabilities
from ios_physical_driver import RemotePhysicalIosDriver
from ios_remote import IosPairingRecordStore, IosRemoteClient, generate_ios_ikev2_mobileconfig
from scripts import endurance_physical_ios as endur
from scripts import ios_ephemeral_ikev2_gateway as gw
from scripts import ios_setup_wizard as wizard

try:
    import cryptography  # noqa: F401
    _HAS_CRYPTOGRAPHY = True
except ImportError:
    _HAS_CRYPTOGRAPHY = False


def _make_tiny_png(width: int = 393, height: int = 852) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(12, 34, 56)).save(buf, format="PNG")
    return buf.getvalue()


def _valid_remote_pairing_plist_bytes() -> bytes:
    return plistlib.dumps(
        {
            "public_key": b"\x01" * 32,
            "private_key": b"\x02" * 32,
            "remote_unlock_host_key": b"\x03" * 32,
        }
    )


class TestNativeRemoteAXKeyedArchiveAndRedaction(unittest.TestCase):
    def test_encode_decode_translator_request_and_apple_typo_key(self) -> None:
        tok = {
            "objectID": 42,
            "pid": 1337,
            "isApplicationElement": True,
            "bridgeDelegateToken": "uita-tok",
            "didPopuldateAppInfo": True,
        }
        blob = nax.encode_ax_translator_request(
            2,
            {"parameter": {"maxDepth": 24, "attributes": [2001, 2002]}},
            translation=tok,
            attribute_type=52,
        )
        raw_plist = plistlib.loads(blob)
        self.assertEqual(raw_plist.get("$archiver"), "NSKeyedArchiver")
        # Verify Apple's exact upstream typo key is preserved on the wire
        found_typo = any(
            isinstance(obj, dict) and "didPopuldateAppInfo" in obj
            for obj in raw_plist.get("$objects", [])
        )
        self.assertTrue(found_typo, "Expected Apple's exact 'didPopuldateAppInfo' key in encoded AXPTranslationObject")

        decoded = nax.decode_ax_keyed_archive(blob)
        self.assertIsInstance(decoded, dict)
        self.assertEqual(decoded.get("requestType"), 2)
        self.assertEqual(decoded.get("attributeType"), 52)
        self.assertEqual(decoded["translation"]["pid"], 1337)
        self.assertEqual(decoded["translation"]["objectID"], 42)
        self.assertEqual(decoded["parameters"]["parameter"]["maxDepth"], 24)

    def test_decode_rejects_malformed_or_oversized_archive(self) -> None:
        with self.assertRaises((ValueError, plistlib.InvalidFileException)):
            nax.decode_ax_keyed_archive(b"not-a-plist")
        bad = plistlib.dumps({"$archiver": "Other", "$objects": []}, fmt=plistlib.FMT_BINARY)
        with self.assertRaises(ValueError):
            nax.decode_ax_keyed_archive(bad)

    def test_normalize_tree_bounds_roles_and_strict_secure_field_redaction(self) -> None:
        root_token = {"pid": 1337, "objectID": 1, "isApplicationElement": True}
        raw_tree = {
            nax.SNAPSHOT_KEY_ELEMENT: root_token,
            nax.SNAPSHOT_KEY_ATTRS: {
                2001: "LiveUIFixture",
                2003: {"x": 0.0, "y": 0.0, "width": 402.0, "height": 874.0},
                3003: "dev.uitest.fixture",
                5003: "UIWindow",
            },
            nax.SNAPSHOT_KEY_CHILDREN: [
                {
                    nax.SNAPSHOT_KEY_ELEMENT: {"pid": 1337, "objectID": 2},
                    nax.SNAPSHOT_KEY_ATTRS: {
                        2001: "Apply change",
                        2003: {"x": 20.0, "y": 100.0, "width": 362.0, "height": 44.0},
                        2004: int(nax.AX_TRAIT_BUTTON),
                        2025: True,
                        5019: "apply-button",
                    },
                    nax.SNAPSHOT_KEY_CHILDREN: [],
                },
                {
                    nax.SNAPSHOT_KEY_ELEMENT: {"pid": 1337, "objectID": 3},
                    nax.SNAPSHOT_KEY_ATTRS: {
                        2001: "Password",
                        2003: {"x": 20.0, "y": 160.0, "width": 362.0, "height": 44.0},
                        2004: int(nax.AX_TRAIT_SECURE_TEXT_FIELD),
                        2006: "SuperSecretPassword123!",
                        2025: True,
                        5019: "password-field",
                    },
                    nax.SNAPSHOT_KEY_CHILDREN: [
                        {
                            nax.SNAPSHOT_KEY_ELEMENT: {"pid": 1337, "objectID": 4},
                            nax.SNAPSHOT_KEY_ATTRS: {
                                2001: "LeakedChildSecret",
                                2006: "SuperSecretPassword123!",
                            },
                            nax.SNAPSHOT_KEY_CHILDREN: [],
                        }
                    ],
                },
            ],
        }
        nodes = nax.normalize_ax_snapshot_tree(raw_tree, root_token)
        self.assertEqual(len(nodes), 3)
        btn = next(n for n in nodes if n.get("accessibility_id") == "apply-button")
        self.assertEqual(btn["role"], "button")
        self.assertEqual(btn["bounds"], {"x": 20.0, "y": 100.0, "width": 362.0, "height": 44.0})

        sec = next(n for n in nodes if n.get("accessibility_id") == "password-field")
        self.assertEqual(sec["role"], "secure_textbox")
        self.assertTrue(sec["secure"])
        self.assertTrue(sec["redacted"])
        self.assertEqual(sec.get("value", ""), "")
        self.assertEqual(sec.get("text", ""), "")
        # Ensure neither secret value nor secret child leaked anywhere in serialized tree!
        dumped = json.dumps(nodes)
        self.assertNotIn("SuperSecretPassword123!", dumped)
        self.assertNotIn("LeakedChildSecret", dumped)


class TestRemoteAXServiceClientFlow(unittest.IsolatedAsyncioTestCase):
    async def test_remote_ax_client_snapshot_and_hit_test_correlation(self) -> None:
        """Exercises RemoteAXServiceClient request/response correlation and unsolicited skipping."""

        def _encode_response(assoc_req_type: int, result_obj: dict) -> bytes:
            objs: list = ["$null"]
            classes: dict[str, plistlib.UID] = {}

            def _add(v):
                objs.append(v)
                return plistlib.UID(len(objs) - 1)

            def _cls(name: str):
                if name not in classes:
                    classes[name] = _add({"$classname": name, "$classes": [name, "NSObject"]})
                return classes[name]

            def _enc(v):
                if v is None:
                    return plistlib.UID(0)
                if isinstance(v, dict):
                    return _add(
                        {
                            "NS.keys": [_enc(k) for k in v.keys()],
                            "NS.objects": [_enc(val) for val in v.values()],
                            "$class": _cls("NSDictionary"),
                        }
                    )
                if isinstance(v, list):
                    return _add({"NS.objects": [_enc(x) for x in v], "$class": _cls("NSArray")})
                return _add(v)

            root_uid = _add(
                {
                    "associatedRequestType": assoc_req_type,
                    "error": 0,
                    "resultData": _enc(result_obj),
                    "$class": _cls("AXPTranslatorResponse"),
                }
            )
            return plistlib.dumps(
                {
                    "$version": 100000,
                    "$archiver": "NSKeyedArchiver",
                    "$top": {"root": root_uid},
                    "$objects": objs,
                },
                fmt=plistlib.FMT_BINARY,
            )

        client = nax.RemoteAXServiceClient(MagicMock())
        client.device_api_version = 26

        class _FakeCtrlChannel:
            def __init__(self, owner: nax.RemoteAXServiceClient) -> None:
                self.owner = owner
                self.invocations: list[tuple[str, object]] = []

            async def invoke(self, selector: str, arg: object = None):
                self.invocations.append((selector, arg))
                if selector == "processDataFromHost:":
                    req = nax.decode_ax_keyed_archive(arg)
                    rtype = req["requestType"]
                    if rtype == 1:
                        # Inject an unsolicited notification first to prove correlation skips it cleanly
                        await self.owner._queue.put(_encode_response(99, {"notice": "ignore"}))
                        await self.owner._queue.put(
                            _encode_response(
                                1,
                                {"pid": req["parameters"]["pid"], "objectID": 77, "isApplicationElement": True},
                            )
                        )
                    elif rtype == 2:
                        await self.owner._queue.put(
                            _encode_response(
                                2,
                                {
                                    nax.SNAPSHOT_KEY_ELEMENT: {"pid": 4321, "objectID": 77},
                                    nax.SNAPSHOT_KEY_ATTRS: {
                                        2001: "BEFORE · Ready for input",
                                        2003: {"x": 16.0, "y": 80.0, "width": 360.0, "height": 32.0},
                                        2004: int(nax.AX_TRAIT_STATIC_TEXT),
                                        3003: "dev.uitest.fixture",
                                        5019: "status-label",
                                    },
                                    nax.SNAPSHOT_KEY_CHILDREN: [],
                                },
                            )
                        )

        fake_dtx = MagicMock()
        fake_dtx._ctrl_channel = _FakeCtrlChannel(client)
        fake_dtx.aclose = AsyncMock()
        client._dtx = fake_dtx

        snap = await client.snapshot_app(pid=4321, bundle_id="dev.uitest.fixture")
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["pid"], 4321)
        self.assertEqual(snap["node_count"], 1)
        self.assertEqual(snap["nodes"][0]["label"], "BEFORE · Ready for input")
        self.assertEqual(snap["nodes"][0]["accessibility_id"], "status-label")
        self.assertEqual(snap["nodes"][0]["bounds"], {"x": 16.0, "y": 80.0, "width": 360.0, "height": 32.0})
        await client.close()


class TestCapabilitiesAndBatteryTelemetry(unittest.IsolatedAsyncioTestCase):
    async def test_probe_rsd_capabilities_detects_remote_ax_and_diagnostics(self) -> None:
        rsd = MagicMock()
        rsd.peer_info = {
            "Services": {
                "com.apple.coredevice.screencaptureservice": {"Port": 50001},
                "com.apple.coredevice.displayservice": {"Port": 50002},
                "com.apple.coredevice.hid.universalhidservice": {"Port": 50003},
                "com.apple.accessibility.axAuditDaemon.remoteAXService": {"Port": 50004},
                "com.apple.mobile.diagnostics_relay.shim.remote": {"Port": 50005},
            }
        }
        caps = probe_rsd_capabilities(rsd)
        self.assertTrue(caps["remote_ax_service"])
        self.assertTrue(caps["native_bulk_ax_tree_supported"])
        self.assertTrue(caps["atomic_semantic_tree_supported"])
        self.assertTrue(caps["diagnostics_relay"])
        self.assertTrue(caps["native_runner_free_touch_supported"])

    async def test_battery_info_fallback_to_lockdown_domain(self) -> None:
        rsd = MagicMock()
        rsd.peer_info = {"Services": {}}
        rsd.get_value = AsyncMock(
            return_value={
                "BatteryCurrentCapacity": 84,
                "BatteryIsCharging": True,
                "ExternalConnected": True,
                "FullyCharged": False,
            }
        )
        sess = NativeIos27Session(rsd)
        batt = await sess.battery_info(timeout_s=5.0)
        self.assertTrue(batt["ok"])
        self.assertEqual(batt["level"], 84)
        self.assertEqual(batt["level_pct"], 84)
        self.assertTrue(batt["is_charging"])
        self.assertTrue(batt["external_connected"])


class TestRemotePhysicalIosDriverAndEndurance(unittest.TestCase):
    def _make_wireless_bundle(self) -> str:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "remote_00008140-0011223344556677.plist"
            rp.write_bytes(_valid_remote_pairing_plist_bytes())
            store = IosPairingRecordStore(work_dir=Path(td) / "s")
            return store.export_bundle(
                udid="00008140-0011223344556677",
                lockdown_plist_path=None,
                remote_pairing_plist_path=rp,
            )

    def test_native_driver_public_api_allowlist_ascii_preflight_and_endurance(self) -> None:
        bundle = self._make_wireless_bundle()
        driver = RemotePhysicalIosDriver(
            remote_host="100.64.0.9",
            pairing_bundle=bundle,
            backend_mode="native",
            target_bundle_id="dev.uitest.fixture",
            app_ids={"dev.uitest.fixture"},
            transport_label="ikev2",
        )
        driver._loop_thread = MagicMock()
        driver._loop_thread.run.side_effect = lambda coro, timeout=60.0: asyncio.run(coro)
        driver.udid = "00008140-0011223344556677"
        driver.viewport = (402, 874)
        driver.device_metadata = {"product_type": "iPhone18,1", "os_version": "27.0.1", "build_version": "24A437"}
        driver.rsd_capabilities = {
            "native_runner_free_screenshot_supported": True,
            "native_runner_free_touch_supported": True,
            "native_bulk_ax_tree_supported": True,
            "coredevice_pasteboard": True,
        }
        fake_native = MagicMock()
        fake_native.battery_info = AsyncMock(
            return_value={"ok": True, "level": 88, "level_pct": 88, "is_charging": False, "source": "mock"}
        )
        fake_native.snapshot_tree = AsyncMock(
            return_value={
                "ok": True,
                "pid": 555,
                "engine": "ios_native_remote_ax",
                "nodes": [{"label": "BEFORE · Ready for input", "bounds": {"x": 10, "y": 20, "width": 100, "height": 30}}],
                "performance": {"snapshot_ms": 42.0},
            }
        )
        fake_native.screenshot = AsyncMock(return_value={"ok": True, "image_bytes": _make_tiny_png(402, 874)})
        fake_native.get_pasteboard = AsyncMock(return_value={"ok": True, "text": "hello-clip"})
        fake_native.set_pasteboard = AsyncMock(return_value={"ok": True})
        fake_native.close = AsyncMock()
        driver._native = fake_native

        fake_hid = MagicMock()
        fake_hid.tap_point = AsyncMock(return_value={"ok": True, "elapsed_ms": 12.0})
        fake_hid.drag_points = AsyncMock(return_value={"ok": True, "elapsed_ms": 35.0})
        fake_hid.type_ascii = AsyncMock(return_value={"ok": True, "elapsed_ms": 18.0})
        driver._async_ensure_hid = AsyncMock(return_value=fake_hid)
        driver._async_launch_app = AsyncMock(return_value=555)
        driver._async_terminate_app = AsyncMock(return_value=True)
        driver._async_open_tunnel_and_probe = AsyncMock()
        driver._async_teardown_tunnel = AsyncMock()
        driver._async_close_hid = AsyncMock()

        caps = driver.capabilities()
        self.assertIn("tree.snapshot", caps)
        self.assertIn("pointer.click", caps)
        self.assertIn("screenshot.capture", caps)
        self.assertIn("clipboard.get", caps)

        # Public API calls
        info = driver.execute("device.info", {})
        self.assertEqual(info["backend_mode"], "native")
        self.assertEqual(info["device_id"], "0000...556677")
        self.assertEqual(info["battery"]["level_pct"], 88)

        tree = driver.execute("tree.snapshot", {})
        self.assertEqual(tree["engine"], "ios_native_remote_ax")
        self.assertEqual(len(tree["nodes"]), 1)

        png = driver.capture()
        self.assertTrue(png.startswith(b"\x89PNG"))

        # Strict ASCII preflight BEFORE dispatching any HID keystroke
        with self.assertRaises(CommandError) as ctx:
            driver.execute("text.insert", {"text": "café ☕"})
        self.assertEqual(ctx.exception.code, "unsupported_characters")
        fake_hid.type_ascii.assert_not_called()

        # App allowlist enforcement
        with self.assertRaises(CommandError) as ctx2:
            driver.execute("app.launch", {"id": "com.apple.mobilesafari"})
        self.assertEqual(ctx2.exception.code, "app_not_allowed")

        # Short endurance run through endurance_physical_ios.run_endurance
        rep = endur.run_endurance(
            driver,
            duration_seconds=0.35,
            target_bundle_id="dev.uitest.fixture",
            cycle_pause_s=0.05,
            battery_interval_s=0.1,
            resource_interval_s=0.1,
            inject_faults=False,
        )
        self.assertTrue(rep["ok"])
        self.assertGreaterEqual(rep["cycles"], 2)
        self.assertEqual(rep["battery_summary"]["start_pct"], 88)
        md = endur.render_markdown_summary(rep)
        self.assertIn("Physical iPhone Endurance Report", md)

        # Verify recover() bumps generation and records event
        rec = driver.recover(full_tunnel=False, reason="test_soft_reset")
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["generation"], 1)
        driver.close()


class TestTailscaleFreeGatewayAndWirelessIsolation(unittest.TestCase):
    def test_ikev2_mobileconfig_places_ondemand_inside_ikev2_dict(self) -> None:
        raw = generate_ios_ikev2_mobileconfig(
            remote_address="gw.example.net",
            remote_identifier="gw.example.net",
            local_identifier="uita-ios",
            auth_method="EAP",
            eap_username="uita-user",
            eap_password="s3cr3t",
            embed_password=True,
            enable_on_demand=True,
        )
        doc = plistlib.loads(raw)
        vpn = doc["PayloadContent"][0]
        self.assertNotIn("OnDemandEnabled", vpn)
        self.assertNotIn("OnDemandRules", vpn)
        self.assertEqual(vpn["IKEv2"]["OnDemandEnabled"], 1)
        self.assertTrue(isinstance(vpn["IKEv2"]["OnDemandRules"], list) and len(vpn["IKEv2"]["OnDemandRules"]) >= 1)

    def test_ephemeral_gateway_cloud_init_and_wireguard_rendering_stdlib(self) -> None:
        ci_yaml = gw.render_cloud_init_user_data(
            server_host="gw.uita-lab.example",
            iphone_vip="10.241.0.10",
            wg_gw_ip="10.240.0.1",
            wg_ci_ip="10.240.0.2",
            wg_port=51820,
            wg_gw_private_key="AAAA_GW_PRIV",
            wg_ci_public_key="BBBB_CI_PUB",
            ikev2_eap_user="uita-user",
            ikev2_eap_password="eap-secret-value",
            ttl_minutes=60,
        )
        self.assertIn("strongswan-swanctl", ci_yaml)
        self.assertIn("wireguard-tools", ci_yaml)
        self.assertIn("uita-ephemeral-ttl --on-active=60m /sbin/poweroff", ci_yaml)
        wg_conf = gw.render_ci_wireguard_conf(
            ci_private_key="CCCC_CI_PRIV",
            ci_ip="10.240.0.2",
            gw_public_key="DDDD_GW_PUB",
            gw_endpoint_host="gw.uita-lab.example",
            gw_port=51820,
            iphone_vip="10.241.0.10",
        )
        self.assertIn("AllowedIPs = 10.241.0.10/32", wg_conf)

    @unittest.skipUnless(_HAS_CRYPTOGRAPHY, "cryptography package not installed")
    def test_ephemeral_ikev2_gateway_bundle_generation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "gw"
            meta = gw.generate_gateway_bundle(
                server_host="gw.uita-lab.example",
                out_dir=out,
                auth_mode="eap",
                ttl_minutes=60,
            )
            self.assertEqual(meta["ikev2_ports_required_udp"], [500, 4500])
            mc_doc = plistlib.loads((out / "uita-ios-ikev2.mobileconfig").read_bytes())
            self.assertEqual(len(mc_doc["PayloadContent"]), 2)
            vpn_payload = next(p for p in mc_doc["PayloadContent"] if p["PayloadType"] == "com.apple.vpn.managed")
            ca_payload = next(p for p in mc_doc["PayloadContent"] if p["PayloadType"] == "com.apple.security.root")
            self.assertEqual(vpn_payload["IKEv2"]["OnDemandEnabled"], 1)
            self.assertTrue(len(ca_payload["PayloadContent"]) > 100)

            ci_yaml = (out / "gateway-cloud-init.yaml").read_text(encoding="utf-8")
            self.assertIn("strongswan-swanctl", ci_yaml)
            self.assertIn("wireguard-tools", ci_yaml)
            self.assertIn("uita-ephemeral-ttl --on-active=60m /sbin/poweroff", ci_yaml)

            wg_conf = (out / "ci-wg0.conf").read_text(encoding="utf-8")
            self.assertIn("AllowedIPs = 10.241.0.10/32", wg_conf)

    def test_wireless_only_bundle_isolated_env_and_no_lockdown_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "remote_00008140-0011223344556677.plist"
            rp.write_bytes(_valid_remote_pairing_plist_bytes())
            s1 = IosPairingRecordStore(work_dir=Path(td) / "s1")
            bundle = s1.export_bundle(
                udid="00008140-0011223344556677",
                lockdown_plist_path=None,
                remote_pairing_plist_path=rp,
            )
            s2 = IosPairingRecordStore(work_dir=Path(td) / "s2")
            meta = s2.restore_bundle(bundle)
            self.assertFalse(meta["has_lockdown_record"])
            self.assertTrue(meta["has_remote_pairing_record"])

            cli = IosRemoteClient(
                vpn_host="10.241.0.10",
                udid="00008140-0011223344556677",
                pairing_store=s2,
                transport="ikev2",
            )
            env = cli._build_subprocess_env()
            self.assertIn("HOME", env)
            self.assertIn("XDG_DATA_HOME", env)
            self.assertNotEqual(env["HOME"], os.environ.get("HOME"))

    def test_setup_wizard_workflow_snippet_uses_v5_action_ref(self) -> None:
        snippet = wizard.render_workflow_snippet(
            connectivity="ikev2",
            repo="my-org/my-private-ios-ci",
            env_name="physical-devices",
            use_signing_bundle=False,
            native_runner_free=True,
        )
        self.assertIn("uses: ui-test-actions/ui-test-actions@v5", snippet)
        self.assertIn("ios-backend: native", snippet)


if __name__ == "__main__":
    unittest.main()
