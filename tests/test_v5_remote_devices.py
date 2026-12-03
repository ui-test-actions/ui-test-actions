"""Comprehensive tests for v5.0.0 Remote Physical-Device Connectivity
(`remote_device.py`, `ios_remote.py`, `local_connector.py`, `android_phone_relay/`).
"""

import asyncio
import base64
import json
import os
from pathlib import Path
import plistlib
import stat
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
import zipfile

from device_isolation import DeviceLockStore
import ios_remote
import local_connector
import remote_device


def _sample_lockdown_plist() -> bytes:
    return plistlib.dumps(
        {
            "HostID": "11111111-2222-3333-4444-555555555555",
            "SystemBUID": "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE",
            "HostCertificate": b"-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n",
            "HostPrivateKey": b"-----BEGIN PRIVATE KEY-----\nFAKE-KEY\n-----END PRIVATE KEY-----\n",
            "DeviceCertificate": b"-----BEGIN CERTIFICATE-----\nDEV\n-----END CERTIFICATE-----\n",
        }
    )


def _sample_remote_pairing_plist() -> bytes:
    return plistlib.dumps(
        {
            "public_key": b"\x03" * 32,
            "private_key": b"\x04" * 32,
            "remote_unlock_host_key": b"\x02" * 32,
            "peer_alt_irk": b"\x01" * 16,
        }
    )


class TestAdbCredentialStoreAndVpnConnector(unittest.TestCase):
    def test_adb_credential_bundle_roundtrip_permissions_and_secure_wipe(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            (src / "adbkey").write_text("-----BEGIN PRIVATE KEY-----\nTEST-KEY-MATERIAL\n-----END PRIVATE KEY-----\n", encoding="utf-8")
            (src / "adbkey.pub").write_text("AAAA-PUB ci@uita\n", encoding="utf-8")
            (src / "adb_known_hosts.pb").write_bytes(b"\x08\x01\x12\x04host")

            bundle = remote_device.AdbCredentialStore.export_bundle(src)
            self.assertNotIn("TEST-KEY-MATERIAL", bundle)

            with remote_device.AdbCredentialStore() as store:
                meta = store.restore_bundle(bundle)
                self.assertTrue(meta["has_pub"])
                self.assertTrue(meta["has_known_hosts"])
                self.assertTrue(len(meta["fingerprint_sha256"]) == 16)
                key_path = store.adbkey_path
                self.assertTrue(key_path.is_file())
                if os.name != "nt":
                    mode = stat.S_IMODE(key_path.stat().st_mode)
                    self.assertEqual(mode, 0o600)
                env = store.adb_env({})
                self.assertEqual(env["ADB_VENDOR_KEYS"], str(key_path))
                self.assertEqual(env["ANDROID_USER_HOME"], str(store.dir))
                staged_dir = store.dir

            self.assertFalse(staged_dir.exists(), "ephemeral ADB key dir must be wiped on exit")

    def test_adb_bundle_rejects_tampered_sha256(self):
        raw = {
            "version": 1,
            "kind": "uita_android_adb_bundle",
            "adbkey_b64": base64.b64encode(b"-----BEGIN PRIVATE KEY-----\nX\n-----END PRIVATE KEY-----\n").decode(),
            "sha256_adbkey": "0" * 64,
        }
        tampered = base64.b64encode(json.dumps(raw).encode()).decode()
        with remote_device.AdbCredentialStore() as store:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                store.restore_bundle(tampered)

    def test_direct_vpn_connector_rejects_public_ip_and_allows_tailscale_cgnat(self):
        with self.assertRaisesRegex(ValueError, "Refusing direct ADB connection to public host"):
            remote_device.DirectVpnAndroidConnector("8.8.8.8:5555")

        conn = remote_device.DirectVpnAndroidConnector("100.88.12.34:41235", retry_backoff_s=0.01)
        self.assertEqual(conn.serial, "100.88.12.34:41235")

        with mock.patch.object(
            conn,
            "_run_adb",
            side_effect=[
                (0, "connected to 100.88.12.34:41235\n", ""),
                (0, "device\n", ""),
            ],
        ):
            res = conn.connect()
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "device")
        self.assertEqual(res["transport"], "vpn_direct")

    def test_direct_vpn_connector_classifies_unauthorized_immediately(self):
        conn = remote_device.DirectVpnAndroidConnector("192.168.1.50:5555", max_retries=3, retry_backoff_s=0.01)
        with mock.patch.object(
            conn,
            "_run_adb",
            side_effect=[
                (0, "connected to 192.168.1.50:5555\n", ""),
                (1, "", "error: device unauthorized."),
            ],
        ):
            res = conn.connect()
        self.assertFalse(res["ok"])
        self.assertEqual(res["state"], "unauthorized")
        self.assertEqual(res["attempts"], 1, "should not blindly retry unauthorized")
        self.assertEqual(res["error"]["code"], "device_unauthorized")

    def test_redact_remote_secrets_scrubs_keys_and_tokens(self):
        sample = (
            "Authorization: Bearer super_secret_token_12345 "
            "token=abc999 -----BEGIN PRIVATE KEY-----\nSENSITIVE\n-----END PRIVATE KEY-----"
        )
        redacted = remote_device.redact_remote_secrets(sample)
        self.assertNotIn("super_secret_token_12345", redacted)
        self.assertNotIn("abc999", redacted)
        self.assertNotIn("SENSITIVE", redacted)
        self.assertIn("[REDACTED]", redacted)


class TestRemoteAdbRelayEndToEnd(unittest.TestCase):
    def test_multiplexed_tcp_over_wss_relay_auth_reconnect_and_revoke(self):
        async def _scenario():
            # 1. Start a mock loopback "adbd" TCP echo server.
            async def echo_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
                try:
                    while data := await reader.read(4096):
                        writer.write(b"ECHO:" + data)
                        await writer.drain()
                finally:
                    writer.close()

            mock_adbd = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
            adbd_port = mock_adbd.sockets[0].getsockname()[1]

            policy = remote_device.RelaySessionPolicy(
                require_approval_code=True,
                ttl_seconds=60.0,
                allowed_device_ids=("pixel-9-pro",),
            )
            broker = remote_device.RemoteAdbRelayBroker(policy)
            started = await broker.start()
            deep = policy.deep_link(started["ws_url"].replace("ws://", "wss://"))
            parsed_link = remote_device.parse_uita_deep_link(deep)
            self.assertEqual(parsed_link["token"], policy.token)
            self.assertEqual(parsed_link["code"], policy.approval_code)

            try:
                # 2. Bad approval code must be rejected cleanly.
                bad_client = remote_device.RemoteAdbRelayClient(
                    started["ws_url"],
                    token=policy.token,
                    approval_code="000000" if policy.approval_code != "000000" else "999999",
                    target_port=adbd_port,
                    device_id="pixel-9-pro",
                )
                with self.assertRaises(PermissionError):
                    await bad_client.run()
                self.assertEqual(broker.stats["auth_failures"], 1)

                # 3. Valid phone relay client connects and bridges 2 concurrent TCP streams.
                client1 = remote_device.RemoteAdbRelayClient(
                    started["ws_url"],
                    token=policy.token,
                    approval_code=policy.approval_code,
                    target_port=adbd_port,
                    device_id="pixel-9-pro",
                    model="Pixel 9 Pro",
                    android_version="15",
                )
                t1 = asyncio.create_task(client1.run())
                peer = await broker.wait_for_peer(timeout=5.0)
                self.assertEqual(peer["model"], "Pixel 9 Pro")

                async def roundtrip(msg: bytes) -> bytes:
                    r, w = await asyncio.open_connection("127.0.0.1", broker.adb_port)
                    w.write(msg)
                    await w.drain()
                    reply = await asyncio.wait_for(r.readexactly(len(msg) + 5), timeout=5.0)
                    w.close()
                    await w.wait_closed()
                    return reply

                r1, r2 = await asyncio.gather(roundtrip(b"CNXN-stream-1"), roundtrip(b"CNXN-stream-2"))
                self.assertEqual(r1, b"ECHO:CNXN-stream-1")
                self.assertEqual(r2, b"ECHO:CNXN-stream-2")
                self.assertGreaterEqual(broker.stats["streams_opened"], 2)

                # 4. Seamless reconnect (client2 replaces client1).
                client2 = remote_device.RemoteAdbRelayClient(
                    started["ws_url"],
                    token=policy.token,
                    approval_code=policy.approval_code,
                    target_port=adbd_port,
                    device_id="pixel-9-pro",
                    model="Pixel 9 Pro",
                )
                t2 = asyncio.create_task(client2.run())
                await asyncio.sleep(0.15)
                self.assertEqual(broker.stats["reconnects"], 1)
                r3 = await roundtrip(b"after-reconnect")
                self.assertEqual(r3, b"ECHO:after-reconnect")

                # 5. Instant revocation from phone immediately revokes broker session.
                await client2.revoke_and_disconnect("user_tapped_kill_switch")
                await asyncio.wait_for(asyncio.gather(t1, t2, return_exceptions=True), timeout=5.0)
                await asyncio.sleep(0.05)
                self.assertTrue(broker.is_revoked)
                self.assertEqual(broker.stats["revoke_reason"], "user_tapped_kill_switch")
            finally:
                await broker.stop()
                mock_adbd.close()
                await mock_adbd.wait_closed()

        asyncio.run(_scenario())


class TestArtifactTransfer(unittest.TestCase):
    def test_chunked_transfer_success_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            src_apk = Path(td) / "demo-release.apk"
            src_apk.write_bytes(os.urandom(300_000))
            manifest = remote_device.RemoteArtifactTransfer.compute_manifest(src_apk, chunk_size=65536)
            self.assertEqual(manifest["size_bytes"], 300_000)

            dest = Path(td) / "out"
            chunks = list(remote_device.RemoteArtifactTransfer.iter_chunks(src_apk, chunk_size=65536))
            saved = remote_device.RemoteArtifactTransfer.receive_chunks(dest, manifest, chunks)
            self.assertEqual(saved.read_bytes(), src_apk.read_bytes())

            # Path traversal rejected.
            bad_manifest = dict(manifest, filename="../escape.apk")
            with self.assertRaisesRegex(ValueError, "Invalid artifact filename"):
                remote_device.RemoteArtifactTransfer.receive_chunks(dest, bad_manifest, chunks)

            # Corrupted chunk rejected.
            tampered = [dict(c) for c in chunks]
            tampered[1]["data"] = b"\x00" * len(tampered[1]["data"])
            with self.assertRaisesRegex(ValueError, "Chunk SHA-256 mismatch"):
                remote_device.RemoteArtifactTransfer.receive_chunks(dest, manifest, tampered)


class TestIosRemoteDirectPairing(unittest.TestCase):
    def test_pairing_bundle_export_restore_and_wipe(self):
        udid = "00008120-001234567890001E"
        with tempfile.TemporaryDirectory() as td:
            ld = Path(td) / f"{udid}.plist"
            rp = Path(td) / f"remote_{udid}.plist"
            ld.write_bytes(_sample_lockdown_plist())
            rp.write_bytes(_sample_remote_pairing_plist())

            bundle = ios_remote.IosPairingRecordStore.export_bundle(
                udid=udid,
                lockdown_plist_path=ld,
                remote_pairing_plist_path=rp,
            )
            with ios_remote.IosPairingRecordStore() as store:
                info = store.restore_bundle(bundle)
                self.assertEqual(info["udid"], udid)
                self.assertTrue(info["has_lockdown_record"])
                self.assertTrue(info["has_remote_pairing_record"])
                staged_dir = store.dir
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(store.lockdown_plist_path.stat().st_mode), 0o600)
            self.assertFalse(staged_dir.exists())

    def test_pairing_schemas_reject_lockdown_and_remotepairing_cross_contamination(self):
        # Lockdown plist must NEVER pass RemotePairing schema validation.
        with self.assertRaisesRegex(ValueError, "refusing Lockdown plist as RemotePairing"):
            ios_remote.IosPairingRecordStore.validate_remote_pairing_plist(_sample_lockdown_plist())
        # RemotePairing plist must NEVER pass Lockdown schema validation.
        with self.assertRaisesRegex(ValueError, "contains RemotePairing keys"):
            ios_remote.IosPairingRecordStore.validate_lockdown_plist(_sample_remote_pairing_plist())
        # Bare UDID/HostID plist must NOT pass RemotePairing schema.
        with self.assertRaisesRegex(ValueError, "failed strict schema validation"):
            ios_remote.IosPairingRecordStore.validate_remote_pairing_plist(plistlib.dumps({"HostID": "abc", "UDID": "123"}))

    def test_setup_ios_creds_rejects_ambiguous_usb_devices_and_public_repo_upload(self):
        import types
        import scripts.setup_ios_physical_creds as setup_ios

        fake_devs = [
            types.SimpleNamespace(serial="00008120-001111111111001E", devid=1, is_usb=True, matches_udid=lambda u: u == "00008120-001111111111001E"),
            types.SimpleNamespace(serial="00008120-002222222222001E", devid=2, is_usb=True, matches_udid=lambda u: u == "00008120-002222222222001E"),
        ]
        fake_usbmux = types.SimpleNamespace(list_devices=mock.AsyncMock(return_value=fake_devs))
        fake_pmd3 = types.SimpleNamespace(usbmux=fake_usbmux)
        with mock.patch.dict("sys.modules", {"pymobiledevice3": fake_pmd3, "pymobiledevice3.usbmux": fake_usbmux}):
            with self.assertRaisesRegex(RuntimeError, "Multiple USB iOS devices detected"):
                asyncio.run(setup_ios.select_usb_device(None))
            selected = asyncio.run(setup_ios.select_usb_device("00008120-002222222222001E"))
            self.assertEqual(selected, "00008120-002222222222001E")

        # Uploading to a public repo must be refused unless --allow-public-repo is explicitly passed.
        with mock.patch.object(
            setup_ios,
            "inspect_github_target",
            return_value={"repo": "org/pub", "private": False, "environment": {"exists": True, "name": "physical-devices"}},
        ):
            rc = setup_ios.main(["--upload", "--repo", "org/pub", "--env", "physical-devices"])
            self.assertEqual(rc, 1)

    def test_ios_remote_client_vpn_guard_probe_ipa_validation_and_install(self):
        udid = "00008120-001234567890001E"
        with self.assertRaisesRegex(ValueError, "Refusing direct iOS control connection to public host"):
            ios_remote.IosRemoteClient(udid=udid, vpn_host="1.1.1.1")

        client = ios_remote.IosRemoteClient(
            udid=udid,
            vpn_host="100.90.10.20",
            static_coredevice_port=51234,
            backend="pymobiledevice3",
        )
        self.assertEqual(client.xctest_endpoint_url(), "http://100.90.10.20:8199")

        with tempfile.TemporaryDirectory() as td:
            ipa = Path(td) / "SampleApp.ipa"
            with zipfile.ZipFile(ipa, "w") as zf:
                zf.writestr("Payload/SampleApp.app/Info.plist", plistlib.dumps({"CFBundleIdentifier": "dev.uita.sample"}))
                zf.writestr("Payload/SampleApp.app/embedded.mobileprovision", b"profile")
            meta = ios_remote.validate_ipa_archive(ipa)
            self.assertEqual(meta["bundle_id"], "dev.uita.sample")
            self.assertTrue(meta["has_embedded_mobileprovision"])

            with (
                mock.patch.object(client, "resolve_backend", return_value=("pymobiledevice3", "/usr/bin/pymobiledevice3")),
                mock.patch.object(client, "_run_cli", return_value=(0, "Installed successfully", "")),
            ):
                res = client.install_ipa(ipa)
            self.assertTrue(res["ok"])
            self.assertEqual(res["bundle_id"], "dev.uita.sample")

        # Verify error classification.
        self.assertEqual(ios_remote.classify_ios_remote_error("PasswordProtected")["code"], "device_locked")
        self.assertEqual(ios_remote.classify_ios_remote_error("ApplicationVerificationFailed 0xe8008015")["code"], "signing_or_provisioning_failed")
        self.assertEqual(ios_remote.classify_ios_remote_error("Personalized Developer Disk Image missing")["code"], "ddi_unmounted")

    def test_remote_pairing_plist_accepts_str_unlock_key_and_portable_host_identifier(self):
        # pymobiledevice3 11.x writes remote_unlock_host_key as base64 str or "" (when unsupported),
        # and setup_ios_physical_creds.py adds host_identifier for cross-host CI portability.
        for unlock_val in ("YmFzZTY0aG9zdGtleQ==", "", b"\x01" * 32):
            rp = plistlib.dumps(
                {
                    "public_key": b"\xaa" * 32,
                    "private_key": b"\xbb" * 32,
                    "remote_unlock_host_key": unlock_val,
                    "host_identifier": "12345678-1234-5678-1234-567812345678",
                }
            )
            parsed = ios_remote.IosPairingRecordStore.validate_remote_pairing_plist(rp)
            self.assertEqual(parsed["host_identifier"], "12345678-1234-5678-1234-567812345678")

        # Still rejects wrong key sizes and Lockdown plists.
        with self.assertRaises(ValueError):
            ios_remote.IosPairingRecordStore.validate_remote_pairing_plist(
                plistlib.dumps({"public_key": b"short", "private_key": b"\xbb" * 32, "remote_unlock_host_key": ""})
            )

    def test_qualify_physical_ios_sanitizers_never_leak_secrets(self):
        import importlib.util

        script_path = Path(__file__).resolve().parents[1] / "scripts" / "qualify_physical_ios.py"
        spec = importlib.util.spec_from_file_location("qualify_physical_ios", script_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        meta = mod._summarize_pair_record_metadata(
            {
                "HostID": "12345678-1234-5678-1234-567812345678",
                "SystemBUID": "87654321-4321-8765-4321-876543218765",
                "HostPrivateKey": b"-----BEGIN PRIVATE KEY-----\nTOPSECRET\n-----END PRIVATE KEY-----\n",
                "EscrowBag": b"secret-escrow-bytes",
                "WiFiMACAddress": "aa:bb:cc:dd:ee:ff",
            }
        )
        serialized = json.dumps(meta)
        self.assertNotIn("TOPSECRET", serialized)
        self.assertNotIn("secret-escrow-bytes", serialized)
        self.assertNotIn("12345678-1234-5678", serialized)
        self.assertTrue(meta["host_id_valid_uuid"])
        self.assertTrue(meta["has_escrow_bag"])

        sanitized = mod._sanitize_plist_response(
            {
                "Request": "StartSession",
                "SessionID": "SUPER-SECRET-SESSION-ID",
                "EnableSessionSSL": True,
                "DeviceName": "Personal iPhone",
            }
        )
        self.assertNotIn("SUPER-SECRET-SESSION-ID", json.dumps(sanitized))
        self.assertNotIn("Personal iPhone", json.dumps(sanitized))
        self.assertTrue(sanitized["has_session_id"])
        self.assertTrue(sanitized["EnableSessionSSL"])
        self.assertEqual(mod.DEFAULT_REMOTE_PAIRING_PORT, 49152)
        self.assertEqual(mod.DEFAULT_REMOTE_XCTEST_PORT, 58199)

        # PNG IHDR dimension parsing
        import struct
        fake_png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 1179, 2556) + b"\x08\x06\x00\x00\x00"
        self.assertEqual(mod._png_dimensions(fake_png), (1179, 2556))
        self.assertIsNone(mod._png_dimensions(b"not-a-png"))

    def test_ios_signing_creds_supports_free_and_paid_profiles_and_enforces_security(self):
        import importlib.util
        from datetime import datetime, timedelta, timezone
        import hashlib

        script_path = Path(__file__).resolve().parents[1] / "scripts" / "setup_ios_signing_creds.py"
        spec = importlib.util.spec_from_file_location("setup_ios_signing_creds", script_path)
        assert spec and spec.loader
        signing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(signing)

        udid = "00008140-001234567890001C"
        fake_cert_der = b"fake-apple-dev-cert-der-bytes"
        cert_sha1 = hashlib.sha1(fake_cert_der).hexdigest().upper()
        now = datetime.now(timezone.utc)

        def _make_profile(*, app_id: str, team_id: str = "TEAM123456", days: int = 7,
                          devices: list[str] | None = None, get_task_allow: bool = True,
                          expired: bool = False) -> bytes:
            created = now - timedelta(days=10 if expired else 0, minutes=5)
            expires = created + timedelta(days=days)
            doc = {
                "UUID": "11111111-2222-3333-4444-555555555555",
                "Name": f"Profile {app_id}",
                "TeamIdentifier": [team_id],
                "TeamName": "Personal Team",
                "CreationDate": created,
                "ExpirationDate": expires,
                "ProvisionedDevices": [udid] if devices is None else devices,
                "DeveloperCertificates": [fake_cert_der],
                "Entitlements": {
                    "application-identifier": f"{team_id}.{app_id}",
                    "com.apple.developer.team-identifier": team_id,
                    "get-task-allow": get_task_allow,
                },
            }
            # Simulate CMS wrapper bytes around XML plist
            return b"\x30\x82\x01\x00CMSHEADER" + plistlib.dumps(doc, fmt=plistlib.FMT_XML) + b"CMSTRAILER"

        # 1. Free Personal Team (7-day explicit profiles, 2 apps)
        fix_free = signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.fixture", days=7))
        run_free = signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.runner.xctrunner", days=7))
        self.assertEqual(fix_free["account_tier"], "free_personal_team")
        res_free = signing.validate_signing_pair(fix_free, run_free, udid=udid, cert_sha1=cert_sha1)
        self.assertTrue(res_free["ok"])
        self.assertEqual(res_free["account_tier"], "free_personal_team")
        self.assertEqual(res_free["fixture_bundle_id"], "dev.uita.fixture")
        self.assertEqual(res_free["runner_bundle_id"], "dev.uita.runner.xctrunner")

        # 2. Paid Apple Developer Account (365-day wildcard profile)
        paid_wild = signing.parse_mobileprovision_bytes(_make_profile(app_id="*", days=365))
        self.assertEqual(paid_wild["account_tier"], "paid_developer_account")
        self.assertTrue(paid_wild["is_wildcard"])
        res_paid = signing.validate_signing_pair(paid_wild, paid_wild, udid=udid, cert_sha1=cert_sha1)
        self.assertTrue(res_paid["ok"])
        self.assertEqual(res_paid["account_tier"], "paid_developer_account")

        # 3. Rejects expired, missing get-task-allow, missing UDID, wrong cert, non-.xctrunner
        with self.assertRaisesRegex(ValueError, "expired"):
            signing.validate_signing_pair(
                signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.fixture", days=7, expired=True)),
                run_free, udid=udid, cert_sha1=cert_sha1,
            )
        with self.assertRaisesRegex(ValueError, "get-task-allow"):
            signing.validate_signing_pair(
                signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.fixture", get_task_allow=False)),
                run_free, udid=udid, cert_sha1=cert_sha1,
            )
        with self.assertRaisesRegex(ValueError, "ProvisionedDevices"):
            signing.validate_signing_pair(
                signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.fixture", devices=[])),
                run_free, udid=udid, cert_sha1=cert_sha1,
            )
        with self.assertRaisesRegex(ValueError, "selected signing certificate"):
            signing.validate_signing_pair(fix_free, run_free, udid=udid, cert_sha1="0" * 40)
        with self.assertRaisesRegex(ValueError, ".xctrunner"):
            signing.validate_signing_pair(
                fix_free,
                signing.parse_mobileprovision_bytes(_make_profile(app_id="dev.uita.runner")),
                udid=udid, cert_sha1=cert_sha1,
            )

        # 4. Refuses uploading signing secrets to public repos by default
        with mock.patch.object(
            signing,
            "inspect_github_target",
            return_value={"repo": "org/pub", "private": False, "environment": {"exists": True, "name": "physical-devices"}},
        ):
            rc = signing.main(["--upload", "--udid", udid, "--repo", "org/pub", "--env", "physical-devices"])
            self.assertEqual(rc, 1)

        # 5. True X.509 Subject OU Team ID extraction (never uses CN parenthesized member ID)
        import shutil
        import subprocess
        if shutil.which("openssl"):
            with tempfile.TemporaryDirectory() as td:
                crt_path = Path(td) / "dev.crt"
                key_path = Path(td) / "dev.key"
                subprocess.run(
                    [
                        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key_path), "-out", str(crt_path), "-days", "1",
                        "-subj", "/CN=Apple Development: Dev User (FAKECN9999)/OU=7CGZ2343AA/O=Paid Dev Org/C=US",
                    ],
                    check=True,
                    capture_output=True,
                )
                extracted_ou = signing._extract_cert_ou_from_pem(crt_path.read_bytes())
                self.assertEqual(extracted_ou, "7CGZ2343AA")

        # 6. Prefix SHA-1 + OU Team ID resolution (e.g. BA9492A0 + 7CGZ2343AA)
        ids = [
            {"sha1": "BA9492A0" + "1" * 32, "name": "Apple Development: Dev (MEMBER1234)", "team_id": "7CGZ2343AA"},
            {"sha1": "DEADBEEF" + "2" * 32, "name": "Apple Development: Other (OTHER12345)", "team_id": "OTHERTEAM1"},
        ]
        resolved = signing.resolve_signing_identity(ids, cert_sha1="ba9492a0", team_id="7CGZ2343AA")
        self.assertEqual(resolved["sha1"], "BA9492A0" + "1" * 32)
        with self.assertRaisesRegex(RuntimeError, "does not match requested --team-id"):
            signing.resolve_signing_identity(ids, cert_sha1="BA9492A0", team_id="OTHERTEAM1")

        # 7. Wildcard profile materializes concrete application-identifier & keychain-access-groups
        #    for BOTH LiveUIFixture and UitaRunnerUITests-Runner (never leaving literal '*').
        wild_plist = plistlib.dumps(
            {
                "TeamIdentifier": ["7CGZ2343AA"],
                "Entitlements": {
                    "application-identifier": "7CGZ2343AA.*",
                    "com.apple.developer.team-identifier": "7CGZ2343AA",
                    "get-task-allow": True,
                    "keychain-access-groups": ["7CGZ2343AA.*"],
                },
            },
            fmt=plistlib.FMT_XML,
        )
        fix_ent = plistlib.loads(signing.materialize_entitlements_for_bundle(wild_plist, "dev.uitest.fixture"))
        self.assertEqual(fix_ent["application-identifier"], "7CGZ2343AA.dev.uitest.fixture")
        self.assertEqual(fix_ent["keychain-access-groups"], ["7CGZ2343AA.dev.uitest.fixture"])
        self.assertTrue(fix_ent["get-task-allow"])

        run_ent = plistlib.loads(
            signing.materialize_entitlements_for_bundle(wild_plist, "dev.uitest.UitaRunnerUITests.xctrunner")
        )
        self.assertEqual(run_ent["application-identifier"], "7CGZ2343AA.dev.uitest.UitaRunnerUITests.xctrunner")
        self.assertEqual(run_ent["keychain-access-groups"], ["7CGZ2343AA.dev.uitest.UitaRunnerUITests.xctrunner"])
        self.assertTrue(run_ent["get-task-allow"])

        # Scoped wildcard mismatch is rejected
        scoped_plist = plistlib.dumps(
            {
                "TeamIdentifier": ["7CGZ2343AA"],
                "Entitlements": {"application-identifier": "7CGZ2343AA.com.acme.*"},
            },
            fmt=plistlib.FMT_XML,
        )
        with self.assertRaisesRegex(ValueError, "does not match provisioning profile pattern"):
            signing.materialize_entitlements_for_bundle(scoped_plist, "dev.uitest.fixture")


class TestArchitectureELocalConnector(unittest.TestCase):
    def test_local_connector_rpc_artifact_stream_takeover_and_revoke(self):
        async def _scenario():
            with tempfile.TemporaryDirectory() as td:
                store = DeviceLockStore(Path(td) / "locks")
                policy = remote_device.RelaySessionPolicy(ttl_seconds=60.0)
                broker = local_connector.LocalConnectorBroker(policy)
                started = await broker.start()

                connector = local_connector.LocalDeviceConnector(
                    started["ws_url"],
                    token=policy.token,
                    device_key="usb-pixel-9",
                    lock_store=store,
                    artifact_dir=Path(td) / "recv",
                )
                task = asyncio.create_task(connector.run())
                try:
                    info = await broker.wait_for_connector(timeout=5.0)
                    self.assertEqual(info["devices"], ["usb-pixel-9"])

                    ping = await broker.call_rpc("ping")
                    self.assertTrue(ping["ok"])
                    self.assertEqual(ping["device_key"], "usb-pixel-9")

                    # Stream APK artifact end-to-end with SHA-256 verification.
                    apk = Path(td) / "app-debug.apk"
                    apk.write_bytes(b"PK\x03\x04" + os.urandom(150_000))
                    transfer = await broker.stream_artifact(apk, chunk_size=32768)
                    self.assertTrue(transfer["ok"])
                    self.assertEqual(transfer["filename"], "app-debug.apk")
                    self.assertEqual(Path(transfer["path"]).read_bytes(), apk.read_bytes())

                    # Activate Human Takeover -> next RPC must be blocked!
                    store.human_takeover_start("usb-pixel-9", reason="owner_testing")
                    blocked = await broker.call_rpc("ping")
                    self.assertFalse(blocked["ok"])
                    self.assertEqual(blocked["error"], "human_takeover_active")

                    # Revoke cleanly releases lock and terminates connector.
                    await broker.revoke("ci_done")
                    await asyncio.wait_for(task, timeout=5.0)
                    self.assertIsNone(store.inspect("usb-pixel-9")["lease"])
                finally:
                    await broker.stop()

        asyncio.run(_scenario())


class TestAndroidPhoneRelayIntegrity(unittest.TestCase):
    def test_manifest_requests_only_minimal_permissions_and_disables_cleartext(self):
        manifest_path = Path(__file__).resolve().parents[1] / "android_phone_relay" / "app" / "src" / "main" / "AndroidManifest.xml"
        tree = ET.parse(manifest_path)
        root = tree.getroot()
        ns = "{http://schemas.android.com/apk/res/android}"
        perms = {elem.attrib[f"{ns}name"] for elem in root.findall("uses-permission")}
        self.assertEqual(
            perms,
            {
                "android.permission.INTERNET",
                "android.permission.FOREGROUND_SERVICE",
                "android.permission.FOREGROUND_SERVICE_DATA_SYNC",
                "android.permission.POST_NOTIFICATIONS",
            },
        )
        app = root.find("application")
        self.assertIsNotNone(app)
        self.assertEqual(app.attrib.get(f"{ns}usesCleartextTraffic"), "false")
        self.assertEqual(app.attrib.get(f"{ns}allowBackup"), "false")


if __name__ == "__main__":
    unittest.main()
