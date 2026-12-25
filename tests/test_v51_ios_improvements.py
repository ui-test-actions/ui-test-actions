"""Regression & contract tests for v5.1 physical iOS performance, native iOS 27, pairing, and connectivity."""

from __future__ import annotations

import asyncio
import http.server
import io
import json
from pathlib import Path
import plistlib
import socket
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock
import zipfile

import ios_native_driver
import ios_remote
import ios_xctest
from scripts import ios_setup_wizard, qualify_physical_ios


class _KeepAliveStubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests_seen = 0
    post_calls = 0

    def log_message(self, *_args):
        return

    def do_GET(self):
        type(self).requests_seen += 1
        if self.headers.get("X-UITA-Token") != "secret-token":
            body = json.dumps({"ok": False, "error": "unauthorized"}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/health"):
            body = json.dumps({
                "ok": True,
                "engine": "ios_xctest",
                "protocol_version": 2,
                "keep_alive": True,
                "runner_hash": "abc123def456",
                "uptime_ms": 42,
            }).encode("utf-8")
            ct = "application/json"
        elif self.path.startswith("/screenshot"):
            if "format=jpeg" in self.path:
                body = b"\xff\xd8\xff\xe0" + b"J" * 32 + b"\xff\xd9"
                ct = "image/jpeg"
            else:
                body = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
                ct = "image/png"
        else:
            body = b"{}"
            ct = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        type(self).requests_seen += 1
        type(self).post_calls += 1
        length = int(self.headers.get("Content-Length") or "0")
        _ = self.rfile.read(length) if length else b""
        if self.path == "/drop-mid-post":
            self.close_connection = True
            self.connection.close()
            return
        body = json.dumps({"ok": True, "elapsed_ms": 12.5, "modal_check_ms": 0.0}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.wfile.write(body)


class TestV51IosImprovements(unittest.TestCase):
    def test_xctest_client_keep_alive_reuses_socket_and_never_retries_post(self):
        _KeepAliveStubHandler.requests_seen = 0
        _KeepAliveStubHandler.post_calls = 0
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveStubHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        try:
            with ios_xctest.XCTestClient(f"http://127.0.0.1:{port}", token="secret-token") as client:
                h1 = client.health()
                h2 = client.health()
                tap_res = client.tap(50, 80, target={"in_modal": False})
                png = client.screenshot()
                jpg = client.screenshot(fmt="jpeg", quality=75, scale=0.5)

                self.assertTrue(h1["ok"] and h2["ok"])
                self.assertEqual(h1["runner_hash"], "abc123def456")
                self.assertTrue(tap_res["ok"])
                self.assertTrue(png.startswith(b"\x89PNG"))
                self.assertTrue(jpg.startswith(b"\xff\xd8"))
                self.assertEqual(client.opened_connections, 1)
                self.assertEqual(client.reused_connections, 4)

                # Mutating POST that disconnects mid-flight MUST NOT retry blindly (#70 safety invariant)
                calls_before = _KeepAliveStubHandler.post_calls
                with self.assertRaises(RuntimeError):
                    client._request("POST", "/drop-mid-post", {"x": 1})
                self.assertEqual(_KeepAliveStubHandler.post_calls, calls_before + 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_runner_ipa_metadata_and_reuse_decision(self):
        with tempfile.TemporaryDirectory() as td:
            ipa = Path(td) / "UitaRunnerUITests-Runner.ipa"
            info_plist = plistlib.dumps({
                "CFBundleIdentifier": "dev.uitest.UitaRunnerUITests.xctrunner",
                "CFBundleVersion": "2.100.200",
                "CFBundleShortVersionString": "1.0",
                "UitaRunnerHash": "deadbeef1234567890abcdef",
                "UitaProtocolVersion": 2,
            })
            prof_plist = plistlib.dumps({
                "UUID": "11111111-2222-3333-4444-555555555555",
            })
            with zipfile.ZipFile(ipa, "w") as zf:
                zf.writestr("Payload/UitaRunnerUITests-Runner.app/Info.plist", info_plist)
                zf.writestr(
                    "Payload/UitaRunnerUITests-Runner.app/embedded.mobileprovision",
                    b"CMSHEADER" + prof_plist + b"CMSTRAILER",
                )
            meta = ios_remote.validate_ipa_archive(ipa)
            self.assertEqual(meta["bundle_id"], "dev.uitest.UitaRunnerUITests.xctrunner")
            self.assertEqual(meta["bundle_version"], "2.100.200")
            self.assertEqual(meta["runner_hash"], "deadbeef1234567890abcdef")
            self.assertEqual(meta["protocol_version"], 2)
            self.assertEqual(meta["profile_uuid"], "11111111-2222-3333-4444-555555555555")

            # Hash match -> reuse
            d_hash = ios_remote.decide_runner_reuse({"UitaRunnerHash": "deadbeef1234567890abcdef"}, meta)
            self.assertTrue(d_hash["can_reuse"])
            self.assertEqual(d_hash["reason"], "hash_matched_lookup")

            # Hash mismatch -> reinstall
            d_mismatch = ios_remote.decide_runner_reuse({"UitaRunnerHash": "000000000000000000000000"}, meta)
            self.assertFalse(d_mismatch["can_reuse"])
            self.assertEqual(d_mismatch["reason"], "hash_mismatch")

            # Custom key omitted by LaunchServices -> version candidate filter (still requires /health hash!)
            d_ver = ios_remote.decide_runner_reuse({"CFBundleVersion": "2.100.200"}, meta)
            self.assertTrue(d_ver["can_reuse"])
            self.assertEqual(d_ver["reason"], "bundle_version_candidate_requires_health_hash")

            # Unstamped local IPA MUST NOT be reused even if CFBundleVersion matches
            unstamped_meta = {**meta, "runner_hash": None}
            d_unstamped = ios_remote.decide_runner_reuse({"CFBundleVersion": "2.100.200"}, unstamped_meta)
            self.assertFalse(d_unstamped["can_reuse"])
            self.assertEqual(d_unstamped["reason"], "local_ipa_unstamped_no_runner_hash")

            # Force reinstall overrides match
            d_force = ios_remote.decide_runner_reuse(
                {"UitaRunnerHash": "deadbeef1234567890abcdef"}, meta, force_reinstall=True
            )
            self.assertFalse(d_force["can_reuse"])

            # /health identity verification helper enforces runner_hash match
            qualify_physical_ios._verify_runner_health_identity(
                {"ok": True, "runner_hash": "deadbeef1234567890abcdef"}, meta
            )
            with self.assertRaises(RuntimeError):
                qualify_physical_ios._verify_runner_health_identity(
                    {"ok": True, "runner_hash": "wrong-hash"}, meta
                )

    def test_idevice_pair_remote_pairing_plist_normalization(self):
        idevice_plist = plistlib.dumps({
            "public_key": b"A" * 32,
            "private_key": b"B" * 32,
            "identifier": "12345678-1234-1234-1234-1234567890AB",
            "alt_irk": b"C" * 16,
        })
        normalized = ios_remote.IosPairingRecordStore.normalize_remote_pairing_plist(idevice_plist)
        parsed = plistlib.loads(normalized)
        self.assertEqual(parsed["host_identifier"], "12345678-1234-1234-1234-1234567890AB")
        self.assertEqual(parsed["peer_alt_irk"], b"C" * 16)

    def test_consolidated_signing_bundle_export_restore_dedup_and_wipe(self):
        p12 = b"FAKE-PKCS12-BYTES" * 10
        prof = b"FAKE-WILDCARD-PROFILE" * 10
        exported = ios_remote.IosSigningBundleStore.export_bundle(
            cert_p12_bytes=p12,
            cert_password="ephemeral-pass-value",
            fixture_profile_bytes=prof,
            runner_profile_bytes=prof,
        )
        self.assertTrue(exported["fits_github_secret_limit"])
        self.assertTrue(exported["deduplicated_wildcard_profile"])

        with ios_remote.IosSigningBundleStore() as store:
            info = store.restore_bundle(exported["bundle_b64"])
            self.assertEqual(store.cert_password, "ephemeral-pass-value")
            self.assertEqual(Path(info["cert_p12_path"]).read_bytes(), p12)
            self.assertEqual(Path(info["fixture_profile_path"]).read_bytes(), prof)
            self.assertEqual(Path(info["runner_profile_path"]).read_bytes(), prof)
            staged_dir = Path(info["dir"])
        self.assertFalse(staged_dir.exists())

    def test_generate_app_free_ikev2_mobileconfig(self):
        with self.assertRaises(ValueError):
            ios_remote.generate_ios_ikev2_mobileconfig(
                remote_address="vpn.example.internal",
                remote_identifier="vpn.example.internal",
                local_identifier="iphone-ci@example.internal",
                auth_method="Certificate",
            )
        xml_bytes = ios_remote.generate_ios_ikev2_mobileconfig(
            remote_address="vpn.example.internal",
            remote_identifier="vpn.example.internal",
            local_identifier="iphone-ci@example.internal",
            auth_method="Certificate",
            client_cert_p12_bytes=b"FAKE-P12",
            client_cert_password="do-not-embed-by-default",
            enable_on_demand=True,
        )
        doc = plistlib.loads(xml_bytes)
        self.assertEqual(doc["PayloadType"], "Configuration")
        self.assertFalse(doc["PayloadRemovalDisallowed"])
        cert_payload = doc["PayloadContent"][0]
        self.assertNotIn("Password", cert_payload)
        vpn_payload = doc["PayloadContent"][1]
        self.assertEqual(vpn_payload["VPNType"], "IKEv2")
        self.assertEqual(vpn_payload["IKEv2"]["OnDemandEnabled"], 1)
        self.assertNotIn("OnDemandEnabled", vpn_payload)
        self.assertEqual(vpn_payload["IKEv2"]["RemoteAddress"], "vpn.example.internal")
        self.assertEqual(vpn_payload["IKEv2"]["EnablePFS"], 1)
        self.assertEqual(vpn_payload["IKEv2"]["PayloadCertificateUUID"], cert_payload["PayloadUUID"])

    def test_ios_remote_client_pluggable_transports_and_valid_cli_flags(self):
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "remote_00008150-0011223344556677.plist"
            rp.write_bytes(plistlib.dumps({
                "public_key": b"A" * 32,
                "private_key": b"B" * 32,
                "remote_unlock_host_key": "",
                "host_identifier": "HOST-UUID",
            }))
            bundle = ios_remote.IosPairingRecordStore.export_bundle(
                udid="00008150-0011223344556677",
                remote_pairing_plist_path=rp,
            )
            with ios_remote.IosPairingRecordStore() as store:
                store.restore_bundle(bundle)
                with ios_remote.IosRemoteClient(
                    udid=store.udid,
                    vpn_host="192.168.1.50",
                    pairing_store=store,
                    transport="direct",
                ) as client:
                    client.tunnel_info = ios_remote.IosTunnelInfo(
                        mode="remotepairing_userspace_rsd",
                        host="192.168.1.50",
                        remote_pairing_port=49152,
                        transport="direct",
                    )
                    argv = client._backend_target_args("pymobiledevice3")
                    self.assertIn("--remotepairing-host", argv)
                    self.assertIn("192.168.1.50:49152", argv)
                    self.assertNotIn("--host", argv)
                    self.assertNotIn("--pair-record", argv)

    def test_native_ios27_coordinate_conversion_and_capability_probe(self):
        self.assertEqual(ios_native_driver.point_to_hid_u16(0, 0, 402, 874), (0, 0))
        self.assertEqual(ios_native_driver.point_to_hid_u16(402, 874, 402, 874), (65535, 65535))
        self.assertEqual(ios_native_driver.point_to_hid_u16(201, 437, 402, 874), (32768, 32768))

        class _FakeRsd:
            product_version = "27.0.1"
            peer_info = {
                "Services": {
                    ios_native_driver.RSD_SVC_SCREEN_CAPTURE: {},
                    ios_native_driver.RSD_SVC_DISPLAY: {},
                    ios_native_driver.RSD_SVC_UNIVERSAL_HID: {},
                    ios_native_driver.RSD_SVC_PASTEBOARD: {},
                    ios_native_driver.RSD_SVC_DVT: {},
                    ios_native_driver.RSD_SVC_AX_AUDIT: {},
                    ios_native_driver.RSD_SVC_TESTMANAGERD: {},
                }
            }

        caps = ios_native_driver.probe_rsd_capabilities(_FakeRsd())
        self.assertTrue(caps["native_runner_free_touch_supported"])
        self.assertTrue(caps["native_runner_free_screenshot_supported"])
        self.assertTrue(caps["xctest_hybrid_supported"])
        self.assertFalse(caps["atomic_semantic_tree_supported"])

    def test_rsd_loopback_forwarder_relays_bytes_cleanly(self):
        async def _run():
            async def _echo_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter):
                data = await r.read(1024)
                w.write(b"ECHO:" + data)
                await w.drain()
                w.close()
                await w.wait_closed()

            backend_srv = await asyncio.start_server(_echo_handler, "127.0.0.1", 0)
            backend_port = backend_srv.sockets[0].getsockname()[1]

            class _MockRemoteConn:
                def __init__(self, reader, writer):
                    self.reader = reader
                    self.writer = writer

                async def close(self):
                    self.writer.close()
                    await self.writer.wait_closed()

            class _MockRsd:
                async def create_service_connection(self, remote_port: int):
                    assert remote_port == 58199
                    r, w = await asyncio.open_connection("127.0.0.1", backend_port)
                    return _MockRemoteConn(r, w)

            try:
                async with ios_native_driver.RsdLoopbackForwarder(_MockRsd(), 58199) as fwd:
                    r, w = await asyncio.open_connection("127.0.0.1", fwd.local_port)
                    w.write(b"hello-tunnel")
                    await w.drain()
                    w.write_eof()
                    reply = await r.read(1024)
                    w.close()
                    await w.wait_closed()
                    self.assertEqual(reply, b"ECHO:hello-tunnel")
                    self.assertEqual(fwd.connections_accepted, 1)
                    self.assertEqual(fwd.connections_failed, 0)
            finally:
                backend_srv.close()
                await backend_srv.wait_closed()

        asyncio.run(_run())

    def test_setup_wizard_environment_and_snippets(self):
        env_info = ios_setup_wizard.detect_host_environment()
        self.assertIn("os", env_info)
        direct_snippet = ios_setup_wizard.render_workflow_snippet(
            connectivity="direct",
            repo="owner/repo",
            env_name="physical-devices",
            use_signing_bundle=True,
            native_runner_free=False,
        )
        self.assertIn("--transport direct", direct_snippet)
        self.assertNotIn("tailscale/github-action", direct_snippet)
        self.assertIn("UITA_IOS_SIGNING_BUNDLE", direct_snippet)

        native_snippet = ios_setup_wizard.render_workflow_snippet(
            connectivity="ikev2",
            repo="owner/repo",
            env_name="physical-devices",
            use_signing_bundle=False,
            native_runner_free=True,
        )
        self.assertIn("--stage native", native_snippet)
        self.assertIn("ubuntu-24.04", native_snippet)
        self.assertNotIn("UITA_IOS_SIGNING_BUNDLE", native_snippet)

    def test_qualify_percentile_helper(self):
        self.assertEqual(qualify_physical_ios._percentile([10.0, 20.0, 30.0, 40.0, 50.0], 50), 30.0)
        self.assertEqual(qualify_physical_ios._percentile([10.0, 20.0, 30.0, 40.0, 50.0], 95), 48.0)
        self.assertIsNone(qualify_physical_ios._percentile([], 50))
        self.assertEqual(qualify_physical_ios._format_http_host("fd7a:115c::1"), "[fd7a:115c::1]")
        self.assertEqual(qualify_physical_ios._format_http_host("100.64.0.9"), "100.64.0.9")

    def test_xctest_client_rejects_truncated_and_oversized_responses_and_recovers_cleanly(self):
        class _TruncatedHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            post_hits = 0

            def log_message(self, *_args):
                return

            def do_GET(self):
                if self.path == "/truncated":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"12345")
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if self.path == "/oversized":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(ios_xctest.MAX_XCTEST_RESPONSE + 50))
                    self.end_headers()
                    self.close_connection = True
                    return
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                type(self).post_hits += 1
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _TruncatedHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            with ios_xctest.XCTestClient(f"http://127.0.0.1:{port}", token="t") as client:
                with self.assertRaises(RuntimeError):
                    client._request("GET", "/truncated")
                with self.assertRaises(RuntimeError):
                    client._request("GET", "/oversized")
                # Next POST must open a fresh clean connection and execute exactly once!
                res = client.tap(10, 20, target={"in_modal": False})
                self.assertTrue(res["ok"])
                self.assertEqual(_TruncatedHandler.post_hits, 1)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rsd_forwarder_close_never_hangs_during_stuck_dial(self):
        async def _run():
            dial_started = asyncio.Event()

            class _StuckDialRsd:
                async def create_service_connection(self, _port: int):
                    dial_started.set()
                    await asyncio.sleep(60.0)

            fwd = ios_native_driver.RsdLoopbackForwarder(_StuckDialRsd(), 58199, connect_timeout_s=30.0)
            await fwd.start()
            r, w = await asyncio.open_connection("127.0.0.1", fwd.local_port)
            await asyncio.wait_for(dial_started.wait(), timeout=2.0)
            # Closing forwarder while client is blocked inside dial MUST finish promptly (<2s)!
            await asyncio.wait_for(fwd.close(), timeout=2.0)
            self.assertEqual(len(fwd._client_tasks), 0)
            w.close()
            try:
                await w.wait_closed()
            except OSError:
                pass
            await asyncio.sleep(0)

        asyncio.run(_run())

    def test_hid_rejects_non_finite_coordinates_and_native_requires_fixture(self):
        for bad_args in (
            (float("nan"), 10, 400, 800),
            (10, float("inf"), 400, 800),
            (10, 10, 0, 800),
            (10, 10, 400, float("nan")),
        ):
            with self.assertRaises(ValueError):
                ios_native_driver.point_to_hid_u16(*bad_args)

        class _NoTouchRsd:
            product_version = "27.0.1"
            peer_info = {"Services": {ios_native_driver.RSD_SVC_SCREEN_CAPTURE: {}}}

        with tempfile.TemporaryDirectory() as td:
            rep = asyncio.run(
                qualify_physical_ios._run_native_ios27_benchmark(
                    _NoTouchRsd(), Path(td), target_bid="", allow_arbitrary_foreground=False
                )
            )
            self.assertFalse(rep["ok"])
            self.assertIn("fixture_foreground", rep["checks"])
            self.assertFalse(rep["checks"]["fixture_foreground"]["ok"])
            self.assertNotIn("coredevice_screenshot", rep["checks"])
            self.assertNotIn("universal_hid_session", rep["checks"])

    def test_signing_store_resets_runner_profile_on_fixture_only_restore(self):
        p12 = b"P12-BYTES" * 4
        fix = b"FIX-PROF" * 4
        run = b"RUN-PROF" * 4
        both = ios_remote.IosSigningBundleStore.export_bundle(
            cert_p12_bytes=p12, cert_password="pw", fixture_profile_bytes=fix, runner_profile_bytes=run
        )
        fix_only = ios_remote.IosSigningBundleStore.export_bundle(
            cert_p12_bytes=p12, cert_password="pw", fixture_profile_bytes=fix, runner_profile_bytes=None
        )
        with ios_remote.IosSigningBundleStore() as store:
            i1 = store.restore_bundle(both["bundle_b64"])
            self.assertIsNotNone(i1["runner_profile_path"])
            i2 = store.restore_bundle(fix_only["bundle_b64"])
            self.assertIsNone(i2["runner_profile_path"])
            self.assertIsNone(store.runner_profile_path)

    def test_ios_remote_client_stages_in_isolated_home_without_touching_operator_home(self):
        udid = "00008140-0011223344556677"
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            operator_home = td_path / "operator_pmd3_home"
            operator_home.mkdir()
            existing_personal = operator_home / f"remote_{udid}.plist"
            existing_personal.write_bytes(b"PERSONAL-OPERATOR-RECORD")

            rp_src = td_path / f"remote_{udid}.plist"
            rp_src.write_bytes(
                plistlib.dumps({
                    "public_key": b"A" * 32,
                    "private_key": b"B" * 32,
                    "host_identifier": "12345678-1234-1234-1234-1234567890AB",
                })
            )
            fake_common = types.ModuleType("pymobiledevice3.common")
            fake_common.get_home_folder = lambda: operator_home
            fake_pair = types.ModuleType("pymobiledevice3.pair_records")
            fake_pair.PAIRING_RECORD_EXT = "plist"
            fake_pair.get_remote_pairing_record_filename = lambda u: f"remote_{u}"
            fake_pmd3 = types.ModuleType("pymobiledevice3")

            with mock.patch.dict(
                sys.modules,
                {
                    "pymobiledevice3": fake_pmd3,
                    "pymobiledevice3.common": fake_common,
                    "pymobiledevice3.pair_records": fake_pair,
                },
            ):
                with ios_remote.IosPairingRecordStore() as pstore:
                    bundle = ios_remote.IosPairingRecordStore.export_bundle(
                        udid=udid, remote_pairing_plist_path=rp_src
                    )
                    pstore.restore_bundle(bundle)
                    with ios_remote.IosRemoteClient(
                        udid=udid, vpn_host="10.0.0.5", pairing_store=pstore, transport="direct"
                    ) as client:
                        staged = client.stage_remote_pairing_for_pmd3()
                        self.assertIsNotNone(staged)
                        self.assertNotEqual(staged.parent.resolve(), operator_home.resolve())
                        self.assertEqual(fake_common.get_home_folder().resolve(), staged.parent.resolve())
                        # Operator's personal file must remain untouched!
                        self.assertEqual(existing_personal.read_bytes(), b"PERSONAL-OPERATOR-RECORD")
                    # After close, isolated staging dir is cleaned up and operator home is restored & intact!
                    self.assertFalse(staged.exists())
                    self.assertEqual(fake_common.get_home_folder().resolve(), operator_home.resolve())
                    self.assertEqual(existing_personal.read_bytes(), b"PERSONAL-OPERATOR-RECORD")

    def test_isolated_pmd3_home_folder_non_blocking_conflict_check(self):
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            with ios_remote.isolated_pmd3_home_folder(Path(td1)) as p1:
                # Re-entering with same dir succeeds
                with ios_remote.isolated_pmd3_home_folder(Path(td1)) as p1_again:
                    self.assertEqual(p1, p1_again)
                # Overlapping different dir raises immediately instead of deadlocking
                with self.assertRaises(RuntimeError):
                    with ios_remote.isolated_pmd3_home_folder(Path(td2)):
                        pass

    def test_wizard_accepts_transport_alias_and_emits_runner_ipa_in_hybrid_snippet(self):
        snippet_hybrid = ios_setup_wizard.render_workflow_snippet(
            connectivity="ikev2",
            repo="owner/private-repo",
            env_name="ios-physical-device",
            use_signing_bundle=True,
            native_runner_free=False,
        )
        self.assertIn("--runner-ipa", snippet_hybrid)
        self.assertIn("--transport ikev2", snippet_hybrid)

        snippet_native = ios_setup_wizard.render_workflow_snippet(
            connectivity="direct",
            repo="owner/private-repo",
            env_name="ios-physical-device",
            use_signing_bundle=False,
            native_runner_free=True,
        )
        self.assertIn("--stage native", snippet_native)
        self.assertNotIn("--runner-ipa", snippet_native)

        # Verify CLI parser accepts --transport alias
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = ios_setup_wizard.main(["--mode", "preflight", "--transport", "ikev2"])
        self.assertEqual(rc, 0)

    def test_ax_audit_omits_raw_captions_by_default_and_matches_markers(self):
        class _FakeItem:
            def __init__(self, caption: str):
                self.caption = caption
                self.spoken_description = caption
                self.estimated_uid = "uid-1"

        class _FakeAudit:
            def __init__(self, _rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def iter_elements(self):
                yield _FakeItem("BEFORE · Ready for input")
                yield _FakeItem("Private SMS notification")

        fake_mod = types.ModuleType("pymobiledevice3.services.accessibilityaudit")
        fake_mod.AccessibilityAudit = _FakeAudit
        fake_svcs = types.ModuleType("pymobiledevice3.services")
        fake_pmd3 = types.ModuleType("pymobiledevice3")
        with mock.patch.dict(
            sys.modules,
            {
                "pymobiledevice3": fake_pmd3,
                "pymobiledevice3.services": fake_svcs,
                "pymobiledevice3.services.accessibilityaudit": fake_mod,
            },
        ):
            sess = ios_native_driver.NativeIos27Session(object())
            res = asyncio.run(
                sess.inspect_accessibility_audit(
                    max_elements=5,
                    timeout_s=2.0,
                    expected_markers=("BEFORE · Ready for input", "Swipe row 1", "Swipe row 2"),
                    min_marker_matches=2,
                )
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["raw_captions_omitted"])
            # Only 1 marker present ("BEFORE · Ready for input"), so min_marker_matches=2 MUST reject!
            self.assertFalse(res["fixture_marker_verified"])
            self.assertNotIn("elements", res)
            self.assertNotIn("Private SMS", json.dumps(res))

    def test_native_benchmark_fails_closed_on_empty_proclist_or_missing_ax_audit(self):
        class _FakeDvtProvider:
            def __init__(self, _rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

        class _FakeProcessControl:
            killed: list[int] = []

            def __init__(self, _dvt):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def launch(self, _bid):
                return 4242

            async def kill(self, pid):
                type(self).killed.append(pid)

        class _EmptyProcListDeviceInfo:
            def __init__(self, _dvt):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def proclist(self):
                return []

        class _AliveProcListDeviceInfo(_EmptyProcListDeviceInfo):
            async def proclist(self):
                return [{"pid": 4242, "name": "LiveUIFixture"}]

        class _FakeRsdNoAx:
            product_version = "27.0.1"
            peer_info = {"Services": {ios_native_driver.RSD_SVC_SCREEN_CAPTURE: {}}}

        class _FakeRsdWithAx:
            product_version = "27.0.1"
            peer_info = {
                "Services": {
                    ios_native_driver.RSD_SVC_SCREEN_CAPTURE: {},
                    ios_native_driver.RSD_SVC_AX_AUDIT: {},
                    ios_native_driver.RSD_SVC_DISPLAY: {},
                    ios_native_driver.RSD_SVC_UNIVERSAL_HID: {},
                }
            }

        class _SingleMarkerItem:
            def __init__(self, caption: str):
                self.caption = caption
                self.spoken_description = caption
                self.estimated_uid = "uid-single"

        class _SingleMarkerAudit:
            def __init__(self, _rsd):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_a):
                return None

            async def iter_elements(self):
                yield _SingleMarkerItem("BEFORE · Ready for input")
                yield _SingleMarkerItem("Unrelated system alert")

        fake_ax_mod = types.ModuleType("pymobiledevice3.services.accessibilityaudit")
        fake_ax_mod.AccessibilityAudit = _SingleMarkerAudit
        fake_dvt_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.dvt_provider")
        fake_dvt_mod.DvtProvider = _FakeDvtProvider
        fake_pc_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.process_control")
        fake_pc_mod.ProcessControl = _FakeProcessControl
        fake_di_mod = types.ModuleType("pymobiledevice3.services.dvt.instruments.device_info")
        fake_di_mod.DeviceInfo = _EmptyProcListDeviceInfo
        fake_inst = types.ModuleType("pymobiledevice3.services.dvt.instruments")
        fake_inst.dvt_provider = fake_dvt_mod
        fake_inst.process_control = fake_pc_mod
        fake_inst.device_info = fake_di_mod

        mods = {
            "pymobiledevice3": types.ModuleType("pymobiledevice3"),
            "pymobiledevice3.services": types.ModuleType("pymobiledevice3.services"),
            "pymobiledevice3.services.accessibilityaudit": fake_ax_mod,
            "pymobiledevice3.services.dvt": types.ModuleType("pymobiledevice3.services.dvt"),
            "pymobiledevice3.services.dvt.instruments": fake_inst,
            "pymobiledevice3.services.dvt.instruments.dvt_provider": fake_dvt_mod,
            "pymobiledevice3.services.dvt.instruments.process_control": fake_pc_mod,
            "pymobiledevice3.services.dvt.instruments.device_info": fake_di_mod,
        }
        with mock.patch.dict(sys.modules, mods), tempfile.TemporaryDirectory() as td:
            with (
                mock.patch.object(ios_native_driver.NativeIos27Session, "screenshot", side_effect=AssertionError("screenshot called")) as shot_mock,
                mock.patch.object(ios_native_driver.NativeIos27Session, "hid_session", side_effect=AssertionError("hid_session called")) as hid_mock,
            ):
                # 1. Empty proclist (even with ax_audit available) MUST fail closed on proclist before screenshot/HID
                rep1 = asyncio.run(
                    qualify_physical_ios._run_native_ios27_benchmark(
                        _FakeRsdWithAx(), Path(td), target_bid="dev.uitest.fixture", allow_arbitrary_foreground=False
                    )
                )
                self.assertFalse(rep1["ok"])
                self.assertFalse(rep1["checks"]["fixture_foreground"]["ok"])
                self.assertIn("proclist", rep1["checks"]["fixture_foreground"]["error"])
                self.assertNotIn("coredevice_screenshot", rep1["checks"])
                self.assertNotIn("universal_hid_session", rep1["checks"])

                # 2. Alive PID but missing ax_audit on dev.uitest.fixture MUST also fail closed
                fake_di_mod.DeviceInfo = _AliveProcListDeviceInfo
                rep2 = asyncio.run(
                    qualify_physical_ios._run_native_ios27_benchmark(
                        _FakeRsdNoAx(), Path(td), target_bid="dev.uitest.fixture", allow_arbitrary_foreground=False
                    )
                )
                self.assertFalse(rep2["ok"])
                self.assertFalse(rep2["checks"]["fixture_foreground"]["ok"])
                self.assertIn("ax_audit", rep2["checks"]["fixture_foreground"]["error"])
                self.assertNotIn("coredevice_screenshot", rep2["checks"])
                self.assertNotIn("universal_hid_session", rep2["checks"])

                # 3. Alive PID + ax_audit available, but ONLY 1 matching marker MUST fail closed before screenshot/HID
                rep3 = asyncio.run(
                    qualify_physical_ios._run_native_ios27_benchmark(
                        _FakeRsdWithAx(), Path(td), target_bid="dev.uitest.fixture", allow_arbitrary_foreground=False
                    )
                )
                self.assertFalse(rep3["ok"])
                self.assertFalse(rep3["checks"]["fixture_foreground"]["ok"])
                self.assertIn("LiveUIFixture-specific markers", rep3["checks"]["fixture_foreground"]["error"])
                self.assertNotIn("coredevice_screenshot", rep3["checks"])
                self.assertNotIn("universal_hid_session", rep3["checks"])
                self.assertEqual(shot_mock.call_count, 0)
                self.assertEqual(hid_mock.call_count, 0)


if __name__ == "__main__":
    unittest.main()
