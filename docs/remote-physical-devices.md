# Remote Physical Device Connectivity (`v5.0.0`)

`ui-test-actions v5.0.0` introduces **direct, PC-free physical Android and iOS device connectivity** from remote GitHub Actions runners (plus an optional local-workstation connector fallback), allowing a workflow running in the cloud to install, launch, and automate apps on your personal physical phone across different networks and geographical locations.

---

## Architecture Overview

| Mode | Intermediary PC Needed After Setup? | Android | iOS | Best For |
|---|---|---|---|---|
| **Direct VPN (Tailscale / WireGuard)** | **No** (one-time pairing only) | `remote_device.py` + dedicated CI `UITA_ANDROID_ADB_BUNDLE` | `ios_remote.py` + portable `<UDID>.plist` & `remote_<UDID>.plist` | Lowest latency, simplest PC-free CI testing |
| **PC-Free Phone Relay (E2EE WSS)** | **No** (phone dials out to runner) | `remote_device.py relay-serve` + `android_phone_relay/` (`uita-phone-relay`) | N/A (iOS background socket limits) | Zero VPN on phone, automatic Android 11+ `_adb-tls-connect._tcp` port discovery |
| **Architecture E Local Connector (`uita-connect`)** | Yes (local Mac/Windows/Linux host) | `local_connector.py` (USB / Wi-Fi) | `local_connector.py` (USB / Xcode `devicectl`) | Corporate networks blocking phone VPNs, or local Xcode physical iOS builds |

---

## 1. Direct PC-Free Android Setup (One-Time Pairing)

### Step 1: Generate a Dedicated CI-Only ADB Keypair (Never Reuse Personal `~/.android/adbkey`)

```bash
python3 remote_device.py setup-android --out-dir ./ci-adb-keys
```

### Step 2: Authorize Your Physical Android Phone Once

Connect your phone once (USB or Wireless Debugging):

```bash
ADB_VENDOR_KEYS=./ci-adb-keys/adbkey adb devices
# Tap "Always allow from this computer" on the phone screen
```

### Step 3: Export & Store in GitHub Actions Secrets, Then Turn Off Your Computer

```bash
python3 remote_device.py export-adb-bundle --key-dir ./ci-adb-keys | gh secret set UITA_ANDROID_ADB_BUNDLE
rm -rf ./ci-adb-keys
```

You can now disconnect your phone and shut down your computer completely.

### Step 4: Connect Directly from GitHub Actions

#### Option A — Direct Tailscale / WireGuard VPN

```yaml
- uses: tailscale/github-action@v3
  with:
    oauth-client-id: ${{ secrets.TS_OAUTH_CLIENT_ID }}
    oauth-secret: ${{ secrets.TS_OAUTH_SECRET }}
    tags: tag:uita-ci

- name: Connect remote physical Android device
  env:
    UITA_ANDROID_ADB_BUNDLE: ${{ secrets.UITA_ANDROID_ADB_BUNDLE }}
  run: |
    python3 remote_device.py connect-android \
      --endpoint "${{ vars.ANDROID_TAILSCALE_IP }}:${{ vars.ANDROID_ADB_PORT }}" \
      --restart-server
```

#### Option B — PC-Free E2EE Reverse-WebSocket Relay (`uita-phone-relay`)

When you prefer not to install a VPN on the phone (or want automatic Android 11+ wireless debugging port discovery):

1. Install the minimal companion APK from [`android_phone_relay/`](../android_phone_relay/README.md) (requests only `INTERNET`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `POST_NOTIFICATIONS`).
2. Start the runner broker behind a Cloudflare Quick/Named Tunnel:
   ```bash
   python3 remote_device.py relay-serve --ws-port 8765 --require-code --public-wss-url "wss://<tunnel>/uita-relay"
   ```
3. Open the generated `uita://connect?...` deep link on your phone and tap **Approve & Connect**.
4. Tap **Disconnect & Revoke** in the persistent notification at any time to terminate the session immediately.

---

## 2. Direct PC-Free iOS Setup (One-Time Pairing)

> **Qualification Honesty Note:** Portable pairing record validation, `.ipa` integrity checks, private-VPN enforcement, `XCTestClient` private-VPN opt-in, and pluggable backend dispatch (`pymobiledevice3` / `idevice` / `go-ios`) are unit-tested in CI. **End-to-end physical iPhone execution over a real Tailscale/WireGuard link (especially iOS 17–26+ `RemotePairing` + Personalized DDI/Cryptex) requires physical iPhone hardware and has not yet been hardware-verified in CI.** See [Physical-Hardware Validation Playbook](#5-physical-hardware-validation-playbook) below.

### Step 1: One-Time Pairing & Export on Mac/Linux

1. Enable **Developer Mode** on the iPhone (`Settings -> Privacy & Security -> Developer Mode`).
2. Connect via USB once, tap **Trust This Computer**, and pair with `pymobiledevice3` (or `idevice`):
   ```bash
   pymobiledevice3 lockdown pair
   pymobiledevice3 remote pair
   ```
3. Export both `<UDID>.plist` and `remote_<UDID>.plist` into a single GitHub Actions secret:
   ```bash
   python3 -c '
   import ios_remote, sys
   print(ios_remote.IosPairingRecordStore.export_bundle(
       udid=sys.argv[1],
       lockdown_plist_path=sys.argv[2],
       remote_pairing_plist_path=sys.argv[3],
   ))
   ' "<UDID>" "/path/to/<UDID>.plist" "/path/to/remote_<UDID>.plist" | gh secret set UITA_IOS_PAIRING_BUNDLE
   ```

### Step 2: Connect & Install from GitHub Actions

```python
import os
from ios_remote import IosPairingRecordStore, IosRemoteClient

with IosPairingRecordStore() as store:
    store.restore_bundle(os.environ["UITA_IOS_PAIRING_BUNDLE"])
    with IosRemoteClient(
        udid=store.udid,
        vpn_host=os.environ["IOS_TAILSCALE_IP"],
        pairing_store=store,
    ) as ios:
        ios.establish_tunnel()
        ios.mount_ddi()
        ios.install_ipa("build/MyApp.ipa")
        ios.launch_app("com.example.myapp")
```

For full UI inspection and touch automation on a physical iPhone over private VPN, enable `ios-xctest-allow-private-network: '1'` in `action.yml` (loopback-only remains the strict default; public IPs are always rejected).

---

## 3. Architecture E Local Machine Connector (`local_connector.py`)

When direct PC-free connectivity is blocked by corporate policy or you want to drive a USB-attached iPhone via your local Mac's Xcode toolchain:

```bash
UITA_CONNECTOR_TOKEN="<session-token>" python3 local_connector.py \
  --ws-url "wss://<runner-tunnel>/uita-connector" \
  --device-key "<device-serial-or-udid>"
```

The connector acquires an exclusive `DeviceLockStore` lease locally, streams `.apk`/`.ipa` artifacts with per-chunk + full SHA-256 verification, enforces Human Takeover (`HTTP 423`), and tears down immediately on revocation.

---

## 4. Security & Trust Boundaries

- **No public ADB / iOS exposure:** `DirectVpnAndroidConnector` and `IosRemoteClient` refuse public internet IPs by default (only RFC1918, Tailscale CGNAT `100.64.0.0/10`, IPv6 ULA, and loopback are accepted).
- **Ephemeral 0600 credential staging + zero-overwrite scrubbing:** Restored ADB keys and iOS pairing plists live in a `0o700` temp directory (`0o600` files) and are overwritten with zeros before deletion.
- **Short-lived relay sessions:** `RemoteAdbRelayBroker` and `LocalConnectorBroker` enforce 256-bit constant-time session tokens, optional 6-digit approval codes, device allowlists, hard TTLs, and instant bidirectional `FRAME_REVOKE` kill switches.
- **Revocation:** To permanently revoke CI access on your phone, tap **Revoke USB debugging authorizations** (Android) or **Reset Location & Privacy / Clear Trusted Computers** (iOS) and delete the GitHub Secret.

---

## 5. Physical-Hardware Validation Playbook

Because GitHub-hosted CI runners have no physical Android or iPhone hardware attached, run these two minimal real-device experiments when you have your phones on hand:

### Experiment 1 — Physical Android (PC-Free Direct VPN + Relay)
1. Run `python3 remote_device.py setup-android --out-dir /tmp/uita-ci-adb`, authorize once on your Android phone, export `UITA_ANDROID_ADB_BUNDLE`, and disconnect USB / close your laptop.
2. Enable Tailscale + Wireless Debugging on the phone and run `python3 remote_device.py connect-android --endpoint "<phone-ts-ip>:<port>" --restart-server` from a GitHub Actions runner on the same tailnet.
3. Verify `adb install -r`, `app.launch`, `tree.snapshot`, and `element.click` succeed end-to-end.

### Experiment 2 — Physical iPhone (PC-Free Direct VPN + Test 3B Static `CoreDeviceProxy`)
1. Connect your iPhone once via USB, export `UITA_IOS_PAIRING_BUNDLE` (`<UDID>.plist` + `remote_<UDID>.plist`), and disconnect USB.
2. On the GitHub Actions runner joined to your Tailscale tailnet, run:
   ```bash
   python3 -c '
   import os, json
   from ios_remote import IosPairingRecordStore, IosRemoteClient
   with IosPairingRecordStore() as store:
       store.restore_bundle(os.environ["UITA_IOS_PAIRING_BUNDLE"])
       with IosRemoteClient(udid=store.udid, vpn_host=os.environ["IOS_TAILSCALE_IP"], pairing_store=store, static_coredevice_port=int(os.environ.get("IOS_COREDEVICE_PORT", "0") or 0) or None) as ios:
           print(json.dumps(ios.probe_lockdown_and_coredevice(), indent=2))
   '
   ```
3. Verify `lockdown_reachable` (port `62078`) and `establish_tunnel()` (`static_coredevice_proxy` or `userspace_rsd_tcp`), then validate `mount_ddi()`, `install_ipa()`, `launch_app()`, and `screenshot()`.
