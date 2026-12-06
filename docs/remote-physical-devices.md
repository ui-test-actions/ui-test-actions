# Remote Physical Device Connectivity

`ui-test-actions` supports **PC-free physical iOS (iOS 17.4–27+) and physical Android testing** directly from GitHub Actions runners (`ubuntu-24.04`, `macos-15`, and `windows-2025`).

**Official Remote Connectivity Method for Physical iOS:** **Tailscale** (`tailscale/github-action@v4`, OIDC or OAuth). Alternative VPN / Tailscale-free gateway provisioning investigations are currently **on hold**. For same-LAN or self-hosted runners on the same private network as the device, `ios-device-transport: direct` also works without a VPN overlay.

---

## Connectivity Overview

| Mode | Intermediary PC Needed After Setup? | Supported Devices | Status | Best For |
|---|---|---|---|---|
| **Tailscale (`ios-device-transport: tailscale`)** | **No** (one-time pairing only) | Physical iOS & Android | **Officially Supported & Live-Verified** | GitHub-hosted Linux/macOS/Windows runners reaching a physical iPhone or Android device across NAT |
| **Direct Private LAN (`ios-device-transport: direct`)** | **No** (one-time pairing only) | Physical iOS & Android | **Supported** | Self-hosted runner or workstation on the same private network as the test device |
| **PC-Free Phone Relay (`uita-phone-relay`, E2EE WSS)** | **No** (phone dials out to runner) | Physical Android | **Implemented & Unit-Tested** | Android devices without VPN, automatic Android 11+ wireless ADB port discovery |
| **Local Machine Connector (`local_connector.py`)** | Yes (local Mac/Windows/Linux host) | Physical iOS & Android | **Implemented & Unit-Tested** | Networks restricting phone VPNs, or local USB-attached device labs |

---

## 1. Physical iOS Backends (`native` vs. `hybrid`)

`RemotePhysicalIosDriver` (`ios_physical_driver.py`) integrates physical iOS devices into the standard `ui-test-actions` Action, HTTP `/v2` API, Python/TypeScript SDKs, `ui.py`, and MCP server.

| Capability | `ios-backend: native` (iOS 27+, Runner-Free) | `ios-backend: hybrid` (`UitaXCTestRunner`, iOS 17.4–27+) |
|---|---|---|
| **Requires Xcode / Apple Signing / Runner IPA** | **No** (works directly from `ubuntu-24.04`, `macos-15`, `windows-2025`) | Yes (one-time signed IPA; hash-verified warm reuse via `UitaRunnerHash` skips reinstalls) |
| **Accessibility Tree (`tree.snapshot`)** | **Live-Verified (`remoteAXService`)** — bulk DTX snapshot with logical-point bounds, roles, IDs, and strict `AXTraitSecureTextField` redaction (`~996 ms` warm over DERP) | **Live-Verified (`UitaXCTestRunner`)** — `~662 ms` over DERP (`p50 = 685 ms`), includes cross-process system alerts/sheets |
| **Touch (`pointer.click`, `drag`, `swipe`, `long_press`)** | **Live-Verified (`UniversalHID`)** — `50.9 ms` tap / `360.2 ms` drag after session open | **Live-Verified** — target-aware XCTest touch |
| **Screenshots (`screenshot.capture`)** | **Live-Verified (`ScreenCaptureService` / DVT)** | **Live-Verified** — `866 ms` (`0.5×` JPEG) / `1,640 ms` (Full PNG) |
| **Text Input (`text.insert`)** | Printable ASCII / Enter / Tab / Backspace (preflight validated before HID dispatch) | Full Unicode + focus verification |
| **Clipboard (`clipboard.get` / `set`)** | **Live-Verified** (`CoreDevice PasteboardService`) | **Live-Verified** (`CoreDevice PasteboardService`) |
| **App Lifecycle (`app.launch` / `terminate` / `restart` / `install`)** | **Live-Verified** (DVT `ProcessControl` + `InstallationProxy`, strictly allowlisted via `app-ids`) | **Live-Verified** (DVT + `InstallationProxy`) |
| **Battery Telemetry (`device.info`)** | **Live-Verified** (`DiagnosticsService` / Lockdown fallback: %, mV, °C, cycle count) | **Live-Verified** |
| **Biometric Simulation (`device.biometric`)** | **Intentionally Rejected (`HTTP 422`)** — physical Secure Enclave isolation | **Intentionally Rejected (`HTTP 422`)** — physical Secure Enclave isolation |

### Hardware-Verified Physical iPhone 17 Performance (`iOS 27.0.1`, Tailscale DERP)

Measured from GitHub-hosted runners driving a physical **iPhone 17 (`iPhone18,3`, `iOS 27.0.1`)** over Tailscale DERP (`202–423 ms` RTT) with zero local computer attached:

- **Runner-free native public API from `ubuntu-24.04`:**
  - `tree.snapshot` (`remoteAXService`, cached PID root): **`996.2 ms`** (`50/50` nodes with bounding boxes, `0.4 ms` decode, `20.8 KB` wire payload).
  - `device.info` with live battery telemetry (`diagnostics_relay`): **`1,657 ms`**.
  - `screenshot.capture` (`ScreenCaptureService`): **`3,248 ms`** (`81.6 KB` PNG).
  - `UniversalHID` tap / drag (after media-stream session boot): **`50.9 ms`** tap / **`360.2 ms`** drag.
- **Hybrid `UitaXCTestRunner` (encrypted in-tunnel `RsdLoopbackForwarder` + HTTP/1.1 Keep-Alive):**
  - Cold `5.62 MB` runner IPA install with WAN PyTCP tuning: **`26.98 s`** (`239.8 KiB/s` AFC); warm `UitaRunnerHash` reuse: **`0.0 ms`** (`1.08 s` lookup).
  - `tree.snapshot`: **`662 ms`** (`p50 = 685.3 ms` over 15 sustained iterations, `0` failures, `+0.01 MB` RSS, `0` FD leaks).
  - `screenshot`: **`866 ms`** (`0.5×` JPEG) / **`1,640 ms`** (Full PNG).

> **WAN/DERP Tunnel Tuning:** `apply_wan_pytcp_tuning()` (`ios_native_driver.py`, enabled by default via `ios-wan-tuning: '1'`) configures `MIN_RTO_MS = 600 ms`, `NUDGE_DELAY = 0.05 s`, `BASE_MSS_SEED = 1200`, `mtu_probing = 0`, `FIRST_REPLY_TIMEOUT = 15.0 s`, and `REMOTEPAIRING_CONNECT_TIMEOUT = 20.0 s` so `UserspaceRsdTunnel` runs reliably over high-RTT Tailscale DERP links without USB-tuned RTO stalls.

---

## 2. One-Time Physical iOS Onboarding (`scripts/ios_setup_wizard.py`)

Initial pairing must happen once on any host on the same Wi-Fi LAN (or via USB for iOS 17.4–26) because stock iOS discovers wireless pairable hosts exclusively via link-local mDNS (`UDP 5353`, `_remotepairing-pairable-host._tcp.local.`). Every subsequent GitHub Actions run is **100% PC-free**.

| iOS Version | Pairing Method | Supported Setup OSes | Cable Required? | PC Required After Pairing? |
|---|---|---|---|---|
| **iOS 27+** | **Wireless 6-Digit PIN** | macOS, Windows, Linux | **No** (same Wi-Fi once) | **No** |
| **iOS 17.4–26** | **USB Pairing** (`usbmuxd` / AMDS) | macOS, Windows, Linux | Yes (one-time USB only) | **No** |

```bash
# iOS 27+ wireless 6-digit PIN pairing (no USB cable)
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --repo owner/private-ci-repo \
  --env physical-devices

# If Docker, VPN, or virtual NICs are active, pin mDNS to your Wi-Fi LAN IPv4:
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --bind-ip 192.168.1.42 \
  --repo owner/private-ci-repo \
  --env physical-devices

# iOS 17.4–26 cross-platform USB pairing
python3 scripts/ios_setup_wizard.py \
  --mode usb \
  --repo owner/private-ci-repo \
  --env physical-devices

# Optional (hybrid mode only): also bundle Apple signing assets into UITA_IOS_SIGNING_BUNDLE
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --with-signing \
  --repo owner/private-ci-repo \
  --env physical-devices
```

**macOS 15+ Local Network Privacy:** Grant Terminal/Python permission under **System Settings → Privacy & Security → Local Network** before wireless pairing.

**Secrets Stored (Private Environment Only):**
- `UITA_IOS_PAIRING_BUNDLE`: Portable `remote_<UDID>.plist` (and optional `<UDID>.plist`).
- `UITA_IOS_SIGNING_BUNDLE` *(hybrid mode only)*: Optional single-secret `.p12` + `.mobileprovision` bundle. Not needed for `ios-backend: native`.

---

## 3. GitHub Actions Workflow Example (Tailscale + Native iOS 27+)

```yaml
jobs:
  ios-native:
    runs-on: ubuntu-24.04
    environment: physical-devices
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false

      - name: Join Tailscale
        uses: tailscale/github-action@v4
        with:
          oauth-client-id: ${{ secrets.TS_OAUTH_CLIENT_ID }}
          oauth-secret: ${{ secrets.TS_OAUTH_SECRET }}
          tags: tag:ci

      - name: Open native physical iOS session
        uses: ui-test-actions/ui-test-actions@v5
        env:
          UITA_IOS_PAIRING_BUNDLE: ${{ secrets.UITA_IOS_PAIRING_BUNDLE }}
        with:
          target: ios
          ios-backend: native
          ios-device-transport: tailscale
          remote-ios-host: ${{ vars.IOS_DEVICE_IP }}
          ios-target-app: ${{ vars.IOS_TARGET_BUNDLE_ID }}
          app-ids: ${{ vars.IOS_TARGET_BUNDLE_ID }}
          ios-wan-tuning: '1'
          transport: local
          token-sha256: ${{ inputs.token_sha256 }}
```

For long-running endurance and fault-recovery qualification (with intentional tunnel-drop and warm-session-reset injection), see [`scripts/endurance_physical_ios.py`](../scripts/endurance_physical_ios.py) and [`.github/workflows/qualify-physical-ios.yml`](../.github/workflows/qualify-physical-ios.yml).

---

## 4. Direct PC-Free Physical Android Setup

```bash
# 1. Generate a dedicated CI-only ADB keypair (never reuse personal ~/.android/adbkey)
python3 remote_device.py setup-android --out-dir ./ci-adb-keys

# 2. Authorize your Android phone once (tap "Always allow from this computer")
ADB_VENDOR_KEYS=./ci-adb-keys/adbkey adb devices

# 3. Export to GitHub Environment Secret and remove local copy
python3 remote_device.py export-adb-bundle --key-dir ./ci-adb-keys | gh secret set UITA_ANDROID_ADB_BUNDLE --env physical-devices
rm -rf ./ci-adb-keys
```

Connect from GitHub Actions over Tailscale or LAN:

```bash
python3 remote_device.py connect-android \
  --endpoint "${{ vars.ANDROID_VPN_IP }}:${{ vars.ANDROID_ADB_PORT }}" \
  --restart-server
```

Or use the PC-free E2EE reverse-WebSocket relay ([`android_phone_relay/README.md`](../android_phone_relay/README.md)):

```bash
python3 remote_device.py relay-serve \
  --ws-port 8765 \
  --require-code \
  --public-wss-url "wss://<tunnel>/uita-relay"
```

---

## 5. Security, Trust Boundaries & Revocation

- **Private/VPN IPs only:** `RemotePhysicalIosDriver`, `IosRemoteClient`, `DirectVpnAndroidConnector`, and `qualify_physical_ios.py` refuse public internet IPs (RFC 1918, CGNAT `100.64.0.0/10`, IPv6 ULA `fc00::/7`, and loopback only).
- **In-tunnel encrypted XCTest (`RsdLoopbackForwarder`):** Defaults to `ios-xctest-in-tunnel: always`, forwarding `127.0.0.1:<ephemeral>` inside Apple's encrypted `UserspaceRsdTunnel`.
- **Isolated ephemeral credential staging + zero-overwrite cleanup:** `isolated_pmd3_home_folder()` keeps CI pairing state inside a `0o700` temp directory (`0o600` files created via `O_CREAT|O_EXCL`), never modifying personal operator home directories, and overwrites key material with zero bytes before removal.
- **Public-repo upload guard:** `scripts/ios_setup_wizard.py` and `scripts/setup_ios_signing_creds.py` refuse uploading device secrets to public repositories by default.
- **Revocation:**
  - **iOS:** Open **Settings → Developer → Clear Trusted Computers** (or **Settings → General → Transfer or Reset iPhone → Reset → Reset Location & Privacy**) and delete `UITA_IOS_PAIRING_BUNDLE` / `UITA_IOS_SIGNING_BUNDLE` from GitHub Environment Secrets.
  - **Android:** Tap **Revoke USB debugging authorizations** in Developer Options and delete `UITA_ANDROID_ADB_BUNDLE`.
