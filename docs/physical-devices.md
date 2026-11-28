# Physical Android & iOS Device Support

`ui-test-actions` v4.1+ supports physical Android and iOS devices alongside Android emulators and iOS simulators, while clearly distinguishing `physical`, `emulator`, and `simulator` hardware in `device.info`, `device.list`, and `device.readiness`.

> [!NOTE]
> GitHub-hosted runners do not expose physical USB hardware. Physical device implementation, discovery parsers, readiness checks, CoreDevice/ADB lifecycle routing, and decentralized isolation are verified by automated unit and contract tests; hardware-in-the-loop verification requires a local workstation or self-hosted runner with attached physical devices (see the reproducible acceptance procedure below).

## 1. Android Physical Devices (USB & Wireless)

### Requirements
1. Enable **Developer Options** and **USB Debugging** on the device.
2. Accept the host RSA fingerprint dialog (**Allow USB debugging**). If unaccepted, `device.list` reports `state: "unauthorized"` with an actionable hint instead of silently dropping the device.
3. On OEM skins (Xiaomi MIUI/HyperOS, Oppo/Realme ColorOS, Vivo FuntouchOS), also enable **Install via USB** / **USB Debugging (Security Settings)** if installing test APKs or the on-device accessibility daemon.

### USB & Wireless Connection
- **USB**: Attach the device and inspect via `device.list` (`platform: "android"`). `ui-test-actions` probes `ro.kernel.qemu`, `ro.boot.qemu`, and `ro.hardware` in a single batched `getprop` call to report `form_factor_hardware: "physical"` and `transport: "usb"` (distinguishing real hardware from TCP-forwarded emulators).
- **Wireless ADB (Android 11+)**:
  - Pair once: `device.pair` with `{ "address": "<ip>:<pair_port>", "code": "<6-digit-code>" }`.
  - Connect: `device.connect` with `{ "address": "<ip>:<port>" }`.
  - Recover dropped sessions: `device.reconnect` with `{ "device_id": "<serial>" }`.
- **Accessibility Engine**: `AndroidAccessibilityDaemon` (`android-a11y-daemon: '1'`) runs unrooted via `am instrument` over an authenticated abstract Unix socket (`adbd` uid + per-session bearer token) and automatically whitelists itself against Doze (`dumpsys deviceidle whitelist +dev.uitest.a11ydaemon`). If an OEM blocks installation, `ui-test-actions` falls back automatically to `uiautomator dump`.
- **Test IME**: By default, `AndroidIme` is only installed on emulators so physical user keyboards are never altered. Set `UI_TEST_ANDROID_IME_PHYSICAL=1` only on dedicated lab devices.

## 2. iOS Physical Devices (USB & Wireless, iOS 17+)

### Requirements
1. macOS host with Xcode 15+ (`xcrun devicectl`) and `usbmuxd` (`/var/run/usbmuxd`).
2. Device unlocked, trusted (**Trust This Computer**), and paired in Xcode.
3. **Developer Mode enabled**: **Settings -> Privacy & Security -> Developer Mode** (reboot required).
4. **Code Signing** for `UitaXCTestRunner` (or WebDriverAgent/Appium):
   - `UI_TEST_IOS_DEVELOPMENT_TEAM` (or `DEVELOPMENT_TEAM`)
   - Optional `UI_TEST_IOS_SIGNING_IDENTITY` (default `Apple Development`)
   - Optional `UI_TEST_IOS_PROVISIONING_PROFILE`

### Discovery, Readiness & Lifecycle
- `device.list` (`platform: "ios"`) merges `xcrun devicectl list devices --json-output`, `xcrun xctrace list devices` (fallback for iOS < 17), and `xcrun simctl list devices booted -j`.
- `device.readiness` runs `xcrun devicectl device info details --device <udid> --timeout 10 --json-output <tmp>`:
  - Fails pre-build **only** when `developerModeStatus == "disabled"` or pairing is incomplete.
  - Does **not** fail pre-build on `ddiServicesAvailable == false` (iOS 17+ mounts personalized DDIs on demand).
- App lifecycle (`app.install`, `app.uninstall`, `app.launch`, `app.restart`, `app.terminate`, `app.deeplink`) routes automatically to `xcrun devicectl` when targeting a physical iOS UDID (with strict `--payload-url <url> <bundle_id>` ordering and main-binary PID resolution for termination).
- UI inspection & interaction on physical iOS devices use either the clean-room `UitaXCTestRunner` (`ios-xctest-url`) or loopback Appium/WDA (`webdriver-url`).

## 3. Multiple Connected Devices & Self-Hosted GitHub Actions Runners

When running on a shared macOS/Linux host or self-hosted GitHub Actions runner with multiple devices attached:

1. **Fail-Closed Selection**: Always pass an explicit `device` input (ADB serial or iOS UDID) when more than one device is online. Omitting `device` with multiple ready devices fails closed with the candidate list.
2. **Decentralized Device Isolation (`device-isolation: '1'`)**:
   - Uses zero-daemon per-device kernel file locks (`flock` / `msvcrt`) + atomic `state.json` under `$UITA_STATE_DIR` (default `~/.ui-test-actions/devices`) with strictly monotonic fencing tokens.
   - Prevents two agents or parallel CI jobs from mutating the same physical device simultaneously.
   - Automatically recovers leases after process crashes or PID reuse.
   - Supports first-class **Human Takeover** (`POST /v1/takeover/start`, `POST /v1/takeover/release`, or `takeover.start` / `takeover.release`), draining in-flight mutations and pausing the agent while preserving its lease.

### Example Self-Hosted Runner Workflow
```yaml
jobs:
  physical-android:
    runs-on: [self-hosted, linux, android-lab]
    steps:
      - uses: ui-test-actions/ui-test-actions@v4
        with:
          target: android
          device: ${{ vars.LAB_PIXEL_SERIAL }}
          device-isolation: '1'
          agent-id: gh-run-${{ github.run_id }}
          android-a11y-daemon: '1'
          token-sha256: ${{ inputs.token_sha256 }}
          app-ids: com.example.app
          transport: private
          private-address: 100.64.0.10
```

## 4. Reproducible Physical-Device Acceptance Procedure

Run this checklist on a host with physical hardware attached to certify a lab device:

1. **Discovery**: Execute `device.list` and verify the device appears with `form_factor_hardware: "physical"`, accurate `transport` (`usb` or `wireless`), and `ready: true`.
2. **Authorization & Readiness**:
   - Android: Confirm `adb devices -l` shows `device` (not `unauthorized`/`offline`) and `device.info` reports `a11y_engine: "a11y_daemon"`.
   - iOS: Confirm `device.readiness` reports `ready_for_build: true`, `developer_mode_status: "enabled"`, and `signing.configured: true`.
3. **App Lifecycle**: Run `app.install` -> `app.launch` -> `app.wait_ready` -> `app.background` -> `app.foreground` -> `app.terminate`.
4. **Inspection & Performance**: Run 10 warm `tree.snapshot(format="compact")` queries and verify sub-second p50 latency, accurate visible nodes, and valid PNG from `screenshot.capture`.
5. **Disconnection & Reconnection**: Unplug/reconnect USB (or toggle wireless ADB), call `device.reconnect`, and verify clean recovery with structured error reporting during the disconnect window.
6. **Multi-Device & Isolation**: Connect 2 devices, verify omitting `device` fails closed, then run two concurrent sessions targeting the same serial with `device-isolation: '1'` and confirm the second receives `device_in_use` (HTTP 409) until the first releases its lease.
