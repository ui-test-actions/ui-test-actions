# Remote Physical Device Connectivity (`v5.1.0`)

`ui-test-actions v5.1.0` delivers **hardware-verified, PC-free physical iOS (and Android) device connectivity** from remote GitHub Actions runners — with **3.45× faster cold IPA uploads over WAN/DERP**, **zero-reinstall runner reuse (`UitaRunnerHash`)**, **encrypted in-tunnel XCTest forwarding (`RsdLoopbackForwarder`)**, **HTTP/1.1 Keep-Alive UI automation**, **runner-free iOS 27+ CoreDevice automation (`ScreenCaptureService` + `UniversalHIDServiceService`)**, **one-command wireless 6-digit & cross-platform USB onboarding (`scripts/ios_setup_wizard.py`)**, and **pluggable Tailscale-free connectivity** (`direct`, app-free iOS `ikev2` `.mobileconfig`, `wireguard`, `ssh-tunnel`, or optional `tailscale` with OIDC).

---

## Architecture Overview

| Mode | Intermediary PC Needed After Setup? | Android | iOS | Best For |
|---|---|---|---|---|
| **Direct Private Route (`direct` / LAN / Self-Hosted)** | **No** (one-time pairing only) | `remote_device.py` + `UITA_ANDROID_ADB_BUNDLE` | `ios_remote.py` + `UITA_IOS_PAIRING_BUNDLE` | Zero VPN app, lowest latency (LAN / corporate VPN / self-hosted runner) |
| **App-Free Native iOS IKEv2 On-Demand (`ikev2`)** | **No** (built-in iOS VPN, zero App Store app) | Native Android IKEv2 | `ios_setup_wizard.py --mode ikev2-profile` (`.mobileconfig`) | Tailscale-free remote CI with zero third-party app on the iPhone |
| **WireGuard / SSH Tunnel / Optional Tailscale OIDC** | **No** (one-time pairing only) | `remote_device.py` | `ios_remote.py` (`transport: wireguard \| ssh-tunnel \| tailscale`) | Cross-NAT remote CI over personal WireGuard, SSH bastion, or Tailscale |
| **PC-Free Phone Relay (E2EE WSS)** | **No** (phone dials out to runner) | `remote_device.py relay-serve` + `android_phone_relay/` | N/A (iOS background socket limits) | Zero VPN on Android phone, automatic Android 11+ wireless port discovery |
| **Architecture E Local Connector (`uita-connect`)** | Yes (local Mac/Windows/Linux host) | `local_connector.py` (USB / Wi-Fi) | `local_connector.py` (USB / Xcode `devicectl`) | Corporate networks blocking phone VPNs, or local Xcode physical iOS builds |

---

## 1. Hardware-Verified Physical iOS Benchmarks (`v5.0.0` → `v5.1.0`)

All physical iOS measurements below were executed on **GitHub-hosted `macos-15` runners** driving a real physical **iPhone 17 (`iPhone18,3`, `iOS 27.0.1`, Build `24A446`)** over a cross-network Tailscale DERP-relayed connection (`DERP(par)` `202–339 ms` / `DERP(lhr)` `310–423 ms`) with **no personal computer connected**:

### Before-and-After Performance Comparison (Equivalent Stage A + B + C Workload)

| Metric | `v5.0.0` Baseline (Run `47187338563`, DERP) | `v5.1.0` Cold (Run `47205234084`, `DERP(par)` 202–339 ms) | `v5.1.0` Warm Reuse + In-Tunnel (Run `47206896499`, `DERP(lhr)` 310–423 ms) | Improvement vs `v5.0.0` |
|---|---:|---:|---:|---:|
| **`UitaRunnerUITests-Runner.ipa` install (5.62 MB)** | `93,163 ms` (`~60 KiB/s`) | **`26,978 ms`** (AFC `22.89 s` @ `239.8 KiB/s`, `installd` `2.47 s`) | **`0.0 ms`** (`outcome: reused`, lookup `1.08 s`) | **3.45× faster cold / −100% warm** |
| **XCTest transport security** | Direct VPN HTTP (`:58199`) | Direct encrypted VPN HTTP | **`rsd_encrypted_in_tunnel_loopback`** (inside `UserspaceRsdTunnel`) | **100% in-tunnel encrypted** |
| **`xctest_boot_ms`** | `12,253 ms` | `14,718 ms` | **`8,126 ms`** | **−33.7%** |
| **`dvt_screenshot_ms` (Stage B)** | `3,925 ms` | `18,334 ms` *(with `0.15s` nudge)* | **`2,638 ms`** *(with `0.05s` nudge)* | **−32.8%** |
| **`type_text_ms` (Keep-Alive)** | `3,506 ms` | **`899 ms`** | `1,948 ms` *(higher 423ms DERP)* | **Up to 3.90× faster (−74.4%)** |
| **`tap_apply_ms` (Keep-Alive)** | `2,017 ms` | **`1,249 ms`** | `3,384 ms` *(in-tunnel + 423ms DERP)* | **Up to 1.62× faster (−38.1%)** |
| **`snapshot_after_ms`** | `965 ms` | `751 ms` | **`662 ms`** | **−31.4%** |
| **`xctest_screenshot_ms` (Full PNG, ~188 KB)** | `4,587 ms` | `3,822 ms` | **`1,640 ms`** | **2.80× faster (−64.2%)** |
| **`xctest_screenshot_jpeg_half_ms` (0.5× JPEG, ~70 KB)** | N/A (`4,587 ms` PNG) | `1,189 ms` | **`866 ms`** | **5.29× faster (−81.1%)** |
| **`reconnect_ms` (fresh `XCTestClient`)** | `893 ms` | `774 ms` | **`413 ms`** | **2.16× faster (−53.7%)** |
| **HTTP/1.1 Keep-Alive connection reuse** | `0` (new TCP/req) | **`8`** reused (`1` opened) | **`8`** (scenario) / **`42`** (15-iter stress) | Persistent pool verified |
| **Equivalent Stage A + B + C total runtime** | `164,875 ms` (`164.9 s`) | `136,064 ms` *(excl. native)* | **`63,007 ms` (`63.0 s`)** *(excl. native + stress)* | **2.62× faster end-to-end** |

### Workflow Run Outcomes & Transparency

- **Run `47187338563` (`v5.0.0` baseline):** All stages passed end-to-end (`164.9 s`, `93.16 s` cold runner install).
- **Run `47205234084` (`v5.1.0` cold):** Stage A, Stage B, and Stage C all passed (`26.98 s` cold runner install, `899 ms` `type_text`, `8` Keep-Alive reuses); `stage_native` failed due to upstream `pymobiledevice3` `FIRST_REPLY_TIMEOUT=3s` (fixed in `1e5109a`) and artifact upload failed before macOS DHCP DNS restoration (fixed in `062b786`).
- **Run `47206896499` (`v5.1.0` warm + native + 15-iter stress):** The entire qualification step passed (`ok: true`) across Stage A, Stage B, Native iOS 27 CoreDevice, Stage C warm runner reuse (`0.0 ms` reinstall, `rsd_encrypted_in_tunnel_loopback`), and 15-iteration stress (`0/15` failures); artifact upload failed before the macOS DHCP DNS restoration fix (`062b786`), which was subsequently verified on Run `47208447483` (`Artifact ID 15774773282` uploaded cleanly).

### Long-Running Physical iPhone Stability Stress Test (Run `47206896499`)

15 consecutive iterations of `snapshot` + interactive `tap` + periodic `0.5× JPEG screenshot` + periodic fresh-client `reconnect` over `rsd_encrypted_in_tunnel_loopback` (`DERP(lhr)` `310–423 ms`):

- **Result:** **`15 / 15` passed (`0` failures)** over `62.46 s` sustained execution.
- **Snapshot latency:** `p50 = 685.3 ms`, `p95 = 1,018.4 ms`, `min = 587.4 ms`, `max = 1,023.2 ms`.
- **0.5× JPEG screenshot latency:** `p50 = 768.5 ms`, `p95 = 1,113.4 ms`.
- **Fresh-client reconnect latency:** `p50 = 618.2 ms`, `p95 = 1,120.2 ms`.
- **Connection reuse & resource stability:** `42` Keep-Alive reuses; RSS `107.88 MB → 107.89 MB` (`+0.01 MB`); open file descriptors `33 → 33` (`+0` FD leaks).

### Direct vs DERP-Relayed Connectivity Notes

- On GitHub-hosted runners behind symmetric/cloud NAT, Tailscale frequently relays over DERP (`202–423 ms` RTT observed on `DERP(par)` and `DERP(lhr)`).
- Upstream `pymobiledevice3` `UserspaceRsdTunnel` (`pmd_pytcp`) defaults (`MIN_RTO_MS = 200 ms`, `BASE_MSS_SEED = 1400`, `mtu_probing = 2`, `remotexpc.FIRST_REPLY_TIMEOUT = 3 s`) are tuned for `< 5 ms` USB links — causing spurious RTO storms on bulk uploads (`93.16 s` for 5.61 MB) and 3-second CoreDevice RemoteXPC handshake timeouts over WAN/DERP.
- `apply_wan_pytcp_tuning()` (`ios_native_driver.py`) tunes `MIN_RTO_MS = 600 ms`, `NUDGE_DELAY = 0.05 s`, `BASE_MSS_SEED = 1200`, `mtu_probing = 0`, and `FIRST_REPLY_TIMEOUT = 15.0 s`, immediately raising DERP AFC upload throughput **4×** (`~60 → 239.8 KiB/s`) while unlocking CoreDevice RemoteXPC services over WAN/DERP.
- For sub-10 ms direct paths with zero DERP relay overhead, use `transport: direct` (LAN / self-hosted runner) or a self-hosted `wireguard` / `ikev2` gateway with a public UDP port.

---

## 2. Native iOS 27+ Automation vs Hybrid `UitaXCTestRunner`

`v5.1.0` adds `NativeIos27Session` (`ios_native_driver.py`) built on Apple's native iOS 27+ CoreDevice RSD services (`pymobiledevice3==11.69.1`) — requiring **zero Xcode builds, zero Apple signing certificates, and zero `UitaXCTestRunner` installation** for screen capture and direct HID input.

### Hardware-Verified Native iOS 27.0.1 Capabilities (Run `47206896499`)

| Capability | Native iOS 27 CoreDevice (`NativeIos27Session`, Runner-Free) | Hybrid `UitaXCTestRunner` (`ios_xctest.py`) |
|---|---|---|
| **Requires Apple signing / Xcode / `.xctrunner` IPA** | **No** (DDI + RemotePairing only; works from Linux/Windows/macOS) | Yes (one-time signed IPA, safely cached & reused via `UitaRunnerHash`) |
| **Display metadata (`DeviceInfoService`)** | Verified (`1206×2622`, `pointScale: 3`, `120 Hz`, `displayP3`) | Viewport points via `/health` & `/snapshot` |
| **Screenshot (`ScreenCaptureService` / DVT)** | Verified (`224 KB` PNG via `ScreenCaptureService`, `2.64 s` via DVT) | Verified (`1.64 s` PNG, **`866 ms`** `0.5×` JPEG) |
| **Touch tap (`UniversalHIDServiceService` `touch_session`)** | Verified (**`50.9 ms`** tap, **`ui_pixels_changed: true`**; `19.36 s` media-stream auth boot) | Verified (`1.25–3.38 s`, target-aware) |
| **Drag / swipe** | Verified (**`360.2 ms`**) | Verified (`1.88–3.71 s`) |
| **ASCII keyboard input** | Verified (`1,010.7 ms` virtual HID keyboard) | Verified (`899–1,948 ms`, full Unicode + focus check) |
| **Atomic full semantic accessibility tree** | **Not supported** (`axAuditDaemon` is a slow `8.71 s` non-atomic focus walk returning 15 captions without bounds/roles/secure-field redaction) | **Verified** (`113–130 ms` on-device, 50 structured nodes with bounds, roles, IDs, remote sheets, secure-field redaction) |

**Recommended Architecture (Hybrid):**
- Use **Native iOS 27 (`--stage native` / `NativeIos27Session`)** when you want **zero-signing, Linux-compatible** screen capture, app lifecycle (`InstallationProxy` / `ProcessControl`), and ultra-fast HID taps/swipes (`50.9 ms` / `360.2 ms`) without a Mac or Apple signing profile.
- Use **Hybrid `UitaXCTestRunner` (`--reuse-runner`)** when you need deterministic semantic accessibility trees (`tree.snapshot`, `tree.diff`, `@eN` refs, cross-process permission sheets, secure-field redaction). With `v5.1.0` hash-verified reuse + encrypted in-tunnel forwarding + HTTP/1.1 Keep-Alive, warm runs skip runner reinstallation completely (`0.0 ms`).

---

## 3. Simplified Onboarding, Wireless 6-Digit Pairing & Cross-Platform USB

`scripts/ios_setup_wizard.py` replaces manual plist copying, 7 separate GitHub secrets, and ad-hoc commands with a single guided flow that keeps personal `~/.local/share/pymobiledevice3` isolated and refuses public-repo secret uploads by default.

### Pairing Support Matrix

| iOS Version | Pairing Method | Supported Setup OSes | Cable Required? | PC Required After Pairing? |
|---|---|---|---|---|
| **iOS 27+** | **Wireless 6-Digit PIN** (`_remotepairing-pairable-host._tcp.local.`) | **macOS, Windows, Linux** | **No** (same Wi-Fi/LAN once) | **No** |
| **iOS 17.4 – 26** | **Cross-Platform USB** (`usbmuxd` / AMDS / macOS) | **macOS, Windows, Linux** | Yes (one-time USB only) | **No** |
| **Zero-PC Direct GitHub Actions Initial Pairing** | *Not possible on stock iOS* | — | — | See note below |

> **Why stock iOS cannot do initial wireless pairing directly with a GitHub-hosted runner (Zero-PC):** Apple's `Settings → Developer → Paired Macs → Other Devices` discovers pairable hosts exclusively via link-local mDNS (`UDP 5353`, `_remotepairing-pairable-host._tcp.local.`) and provides no manual IP/hostname entry. Link-local multicast does not traverse Tailscale/WireGuard/WAN tunnels, so initial pairing must happen once on any LAN host (macOS, Windows, or Linux — or a self-hosted runner on the same Wi-Fi). Every subsequent GitHub Actions run is **100% PC-free**.

### One-Command Guided Setup (`scripts/ios_setup_wizard.py`)

```bash
# 1. iOS 27+ wireless 6-digit pairing (macOS, Windows, or Linux — no USB cable!)
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --repo owner/private-qualification-repo \
  --env ios-physical-device \
  --connectivity ikev2

# 2. iOS <=26 cross-platform USB pairing (macOS, Windows, or Linux)
python3 scripts/ios_setup_wizard.py \
  --mode usb \
  --repo owner/private-qualification-repo \
  --env ios-physical-device

# 3. Include single-secret Apple signing bundle (collapses 4 signing secrets -> UITA_IOS_SIGNING_BUNDLE)
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --with-signing \
  --repo owner/private-qualification-repo \
  --env ios-physical-device

# 4. Generate an app-free native iOS IKEv2 On-Demand .mobileconfig profile (zero VPN app on iPhone)
python3 scripts/ios_setup_wizard.py \
  --mode ikev2-profile \
  --vpn-server vpn.example.com \
  --vpn-remote-id vpn.example.com \
  --vpn-local-id iphone-ci \
  --out ./uita-ci-ikev2.mobileconfig
```

**Secret Consolidation (`7 secrets → 2 secrets`):**
- `UITA_IOS_PAIRING_BUNDLE`: Portable `<UDID>.plist` + `remote_<UDID>.plist` (normalized across `pymobiledevice3` and Rust `idevice_pair`).
- `UITA_IOS_SIGNING_BUNDLE`: Optional single-secret bundle (`.p12` + password + fixture/runner `.mobileprovision`, enforced under GitHub's 48 KB secret limit; legacy 4-secret fallback remains supported). Not needed at all for `--stage native` on iOS 27+.

---

## 4. Tailscale-Free Connectivity Options (`transport` Input)

Tailscale is now **strictly optional** (and upgraded to `tailscale/github-action@v4.4.0` with OIDC `audience` support when chosen). Choose the transport that best matches your environment in `.github/workflows/qualify-physical-ios.yml`:

1. **`transport: direct`** — Zero VPN, zero extra apps. Works directly on a LAN / corporate private network / self-hosted runner on the same network as the iPhone.
2. **`transport: ikev2`** — App-free native iOS IKEv2 On-Demand VPN generated via `scripts/ios_setup_wizard.py --mode ikev2-profile` (install `.mobileconfig` once on iPhone; iOS connects automatically on demand with zero third-party app).
3. **`transport: wireguard`** — Connect via your own WireGuard gateway (`wg-quick` on the runner + standard WireGuard profile on iPhone) with direct UDP path and zero DERP relay.
4. **`transport: ssh-tunnel`** — Forward over an authenticated SSH jump host inside your private network.
5. **`transport: tailscale`** — Optional Tailscale tailnet using `tailscale/github-action@v4.4.0` (supports secret-free OIDC `audience` or OAuth client credentials).

> **Security Note:** Bare public-internet port-forwarding of iOS RemotePairing (`:49152`) or Lockdown (`:62078`) is intentionally refused (`is_private_or_vpn_host()` enforces RFC 1918, CGNAT `100.64.0.0/10`, IPv6 ULA `fc00::/7`, or loopback). RemotePairing uses dynamically negotiated ports and must always ride inside a private network or encrypted VPN.

---

## 5. Direct PC-Free Android Setup (One-Time Pairing)

### Step 1: Generate a Dedicated CI-Only ADB Keypair (Never Reuse Personal `~/.android/adbkey`)

```bash
python3 remote_device.py setup-android --out-dir ./ci-adb-keys
```

### Step 2: Authorize Your Physical Android Phone Once

```bash
ADB_VENDOR_KEYS=./ci-adb-keys/adbkey adb devices
# Tap "Always allow from this computer" on the phone screen
```

### Step 3: Export & Store in GitHub Actions Secrets, Then Turn Off Your Computer

```bash
python3 remote_device.py export-adb-bundle --key-dir ./ci-adb-keys | gh secret set UITA_ANDROID_ADB_BUNDLE
rm -rf ./ci-adb-keys
```

### Step 4: Connect Directly from GitHub Actions

- **Direct Private / WireGuard / Tailscale:**
  ```bash
  python3 remote_device.py connect-android \
    --endpoint "${{ vars.ANDROID_VPN_IP }}:${{ vars.ANDROID_ADB_PORT }}" \
    --restart-server
  ```
- **PC-Free E2EE Reverse-WebSocket Relay (`uita-phone-relay`):**
  Install [`android_phone_relay/`](../android_phone_relay/README.md), start `python3 remote_device.py relay-serve --ws-port 8765 --require-code --public-wss-url "wss://<tunnel>/uita-relay"`, tap **Approve & Connect** on the phone, and use **Disconnect & Revoke** in the notification at any time.

---

## 6. Architecture E Local Machine Connector (`local_connector.py`)

When direct PC-free connectivity is blocked by corporate policy or you want to drive a USB-attached phone via your local workstation:

```bash
UITA_CONNECTOR_TOKEN="<session-token>" python3 local_connector.py \
  --ws-url "wss://<runner-tunnel>/uita-connector" \
  --device-key "<device-serial-or-udid>"
```

---

## 7. Security, Trust Boundaries & Revocation

- **No public ADB / iOS exposure:** `DirectVpnAndroidConnector`, `IosRemoteClient`, and `qualify_physical_ios.py` reject public internet IPs by default (RFC 1918, CGNAT `100.64.0.0/10`, IPv6 ULA `fc00::/7`, and loopback only).
- **In-tunnel encrypted XCTest (`RsdLoopbackForwarder`):** Defaults to `--xctest-in-tunnel always` in `qualify_physical_ios.py`, relaying `127.0.0.1:<ephemeral>` → `rsd.create_service_connection(58199)` inside Apple's encrypted `UserspaceRsdTunnel`. Cleartext HTTP fallback (`--xctest-in-tunnel auto`) is restricted exclusively to encrypted VPN transports (`tailscale`, `wireguard`, `ikev2`).
- **Isolated ephemeral credential staging + zero-overwrite scrubbing:** `isolated_pmd3_home_folder()` isolates `pymobiledevice3` pairing caches into a `0o700` temp directory (never mutating or wiping `~/.local/share/pymobiledevice3`), restores `0o600` files via `O_CREAT|O_EXCL`, restricts macOS keychain ACLs (`security import -T /usr/bin/codesign -T /usr/bin/security`), and overwrites all key material with zero bytes before deletion.
- **Revocation:**
  - **iOS:** Open `Settings → Developer → Clear Trusted Computers` (or `Settings → General → Transfer or Reset iPhone → Reset → Reset Location & Privacy`), remove any `.mobileconfig` profile under `Settings → General → VPN & Device Management`, and delete `UITA_IOS_PAIRING_BUNDLE` / `UITA_IOS_SIGNING_BUNDLE` from GitHub Environment Secrets.
  - **Android:** Tap **Revoke USB debugging authorizations** in Developer Options and delete `UITA_ANDROID_ADB_BUNDLE`.
