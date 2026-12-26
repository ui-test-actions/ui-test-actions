<div align="center">

# ui-test-actions

**Cross-platform native UI automation and remote testing infrastructure for CI and AI agents.**

Drive live Android, iOS, Windows, macOS, and Linux applications on GitHub-hosted or self-hosted runners—or connect directly to remote physical iPhones and Android devices—over authenticated HTTPS, local loopback, CLI, Python/TypeScript SDKs, or MCP.

[![Release v5.9.1](https://img.shields.io/github/v/release/ui-test-actions/ui-test-actions?label=release&color=0969da)](https://github.com/ui-test-actions/ui-test-actions/releases/tag/v5.9.1)
[![CI Status](https://img.shields.io/github/actions/workflow/status/ui-test-actions/ui-test-actions/tests.yml?branch=main&label=tests)](https://github.com/ui-test-actions/ui-test-actions/actions/workflows/tests.yml)
[![Platforms](https://img.shields.io/badge/platforms-Android%20%7C%20iOS%20%7C%20Windows%20%7C%20macOS%20%7C%20Linux-1f2328)](#supported-platforms--backends)
[![MCP 2025-11-25](https://img.shields.io/badge/MCP-2025--11--25-8250df)](docs/clients.md#mcp-for-an-existing-agent)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)](#quick-start)
[![Node 24+](https://img.shields.io/badge/node-24%2B-339933)](docs/clients.md#typescript-sdk)

[Quick Start](#quick-start) · [Supported Platforms](#supported-platforms--backends) · [Remote Physical iOS](#remote-physical-ios-tailscale) · [Multi-Device Groups](#multi-device-session-groups) · [Live View](#live-view) · [Interfaces](#developer-interfaces) · [Security](#security--reliability) · [Changelog](CHANGELOG.md)

</div>

---

## Overview

`ui-test-actions` launches your real application inside a GitHub Actions job (or connects to a remote physical device) and exposes a short-lived, token-authenticated control plane for deterministic CI workflows and AI testing agents:

- **Normalized accessibility & observation loop:** `tree.snapshot` (`full`, `compact`, `summary`, `text`), structural `tree.diff` deltas, stable `@eN` element refs, automatic `ui.settle` with volatile-widget quarantine, and strict password-field redaction.
- **Persistent native drivers across 5 operating systems:** Android (`AndroidAccessibilityDaemon` + ADB), iOS Simulator (macOS `axe serve` + `UitaXCTestRunner`, and Linux `x86Sim`), Remote Physical iOS (iOS 27+ runner-free CoreDevice + `remoteAXService`, or hybrid `UitaXCTestRunner`), Windows (`windows_uia_worker`), Linux (`linux_atspi_worker`), and macOS (`macos_ax`).
- **Runner-free physical iOS 27+ over Tailscale:** Control a physical iPhone directly from Linux, macOS, or Windows GitHub Actions runners with **zero Xcode, zero Apple signing certificates, and zero local host PC** after one-time pairing—with native bulk accessibility trees (`remoteAXService`), persistent `UniversalHID` touch/keyboard, `ScreenCaptureService`, and live battery telemetry.
- **Single-job multi-device session groups:** Start, lease, and hold 2–6 independent device sessions concurrently inside one job via `uses: ui-test-actions/ui-test-actions/group@v5` and drive them through `SessionGroup.open()` or `ui.py --sessions`.
- **Live view:** Watch any session's screen in real time from a browser or the SDK, including a multi-device wall for session groups. Capture runs only while someone watches, automation keeps priority, and browser input requires Human Takeover.
- **Production reliability & security:** 256-bit SHA-256 bearer auth, persistent HTTP/1.1 Keep-Alive + `gzip`, centralized bounded retry/backoff for read-only observation commands (never replaying mutations), idempotent `request_id` action ledger, resumable `/v2/batch`, per-device `flock`/`msvcrt` isolation with monotonic fencing, and Human Takeover (`HTTP 423`).

---

## Supported Platforms & Backends

| Platform | Target / Backend | Host OS | Verification Status | Key Capabilities & Notes |
|---|---|---|---|---|
| **Android Emulator** | `target: android` (`a11y_daemon` + `AndroidIme` + ADB) | `ubuntu-24.04`, macOS, Windows | **Live-Verified (CI)** | Phone & tablet AVDs, native accessibility daemon, touch injection, Unicode IME, app lifecycle, permissions/locale |
| **iOS Simulator (macOS)** | `target: ios` (`axe serve` + `UitaXCTestRunner`) | `macos-15` / `macos-26` | **Live-Verified (CI)** | iPhone & iPad simulators, cross-process XPC sheets, `device.biometric` (Face ID / Touch ID), app lifecycle |
| **iOS Simulator (Linux)** | `target: ios`, `ios-backend: x86sim` | `ubuntu-24.04` (prebooted `x86Sim` guest) | **Implemented & Unit-Tested** | Explicit opt-in Linux `x86Sim` driver (`ios_x86sim.py`) on `transport: local` or `private` only, verified `text.replace`, `app.wait_ready` and `app.restart`, remote-XPC pickers (Files/Photos/Contacts), `device.biometric` *(requires host-installed `x86sim`)* |
| **Physical iOS (Remote Native)** | `target: ios`, `ios-backend: native`, `remote-ios-host` (iOS 27+) | **Linux**, macOS, Windows | **Live-Verified (iPhone 17, iOS 27.0.1)** | Runner-free & zero-signing over **Tailscale**: bulk `remoteAXService` AX tree (`~996 ms` warm), `UniversalHID` touch/ASCII keyboard, `ScreenCaptureService`, clipboard, live battery telemetry |
| **Physical iOS (Remote Hybrid)** | `target: ios`, `ios-backend: hybrid`, `remote-ios-host` (iOS 17.4–27+) | macOS (signing) / Linux (cached IPA) | **Live-Verified (iPhone 17, iOS 27.0.1)** | Hash-verified cached `UitaXCTestRunner` (`0 ms` warm reuse) tunneled inside Apple's encrypted RSD tunnel (`RsdLoopbackForwarder`), full Unicode text, orientation, cross-process sheets |
| **Physical Android** | `target: android` (Direct Tailscale/LAN ADB or E2EE WSS `uita-phone-relay`) | Linux, macOS, Windows | **Implemented & Unit-Tested** | Dedicated CI ADB keypairs (`UITA_ANDROID_ADB_BUNDLE`), wireless ADB, reverse-WebSocket relay (`android_phone_relay/`), local connector fallback |
| **Linux Desktop** | `target: linux` (`linux_atspi_worker`, Xvfb + Openbox) | `ubuntu-24.04` | **Live-Verified (CI)** | Persistent AT-SPI2 accessibility tree, pointer/keyboard, clipboard, multi-window, desktop app lifecycle |
| **macOS Desktop** | `target: macos` (`macos_ax`, Cocoa AX) | `macos-15` | **Live-Verified (CI)** | Native Cocoa AX, WebKit checkables, pointer/keyboard, clipboard, automatic local-network prompt dismissal |
| **Windows Desktop** | `target: windows` (`windows_uia_worker`) | `windows-2025` | **Live-Verified (CI)** | Persistent UI Automation worker, pointer/keyboard, clipboard, multi-window |

> **Full Command Matrix (99 commands across 10 drivers):** Auto-generated from source in [`docs/capabilities-matrix.md`](docs/capabilities-matrix.md).

---

## Quick Start

Pin **`@v5.9.1`** for an immutable release, use **`@v5`** to track compatible `v5.x` updates automatically, or pin a specific commit SHA from the [releases page](https://github.com/ui-test-actions/ui-test-actions/releases).

### 1. Add the Action to a Workflow

```yaml
name: Live UI Session
on:
  workflow_dispatch:
    inputs:
      token_sha256:
        description: SHA-256 hex digest of a locally generated 256-bit session token
        type: string
        required: true

permissions:
  contents: read

jobs:
  ui-session:
    runs-on: ubuntu-24.04
    timeout-minutes: 45
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - uses: ui-test-actions/ui-test-actions@v5
        with:
          target: linux
          token-sha256: ${{ inputs.token_sha256 }}
          duration-minutes: '30'
          launch: bash ci/launch-desktop-app.sh
          ready: bash ci/check-desktop-ready.sh
```

Starter templates: [`examples/desktop.yml`](examples/desktop.yml) · [`examples/android.yml`](examples/android.yml) · [`examples/ios.yml`](examples/ios.yml)

### 2. Generate a Private Token & Dispatch

Only the SHA-256 digest of your token is sent to GitHub; the raw token stays local:

```bash
TOKEN_FILE=$(mktemp)
chmod 600 "$TOKEN_FILE"
TOKEN=$(openssl rand -hex 32)
printf '%s\n' "$TOKEN" > "$TOKEN_FILE"
TOKEN_SHA256=$(printf '%s' "$TOKEN" | openssl dgst -sha256 | awk '{print $NF}')
unset TOKEN

gh workflow run live-ui.yml -f token_sha256="$TOKEN_SHA256"
```

### 3. Connect & Automate

Download the published `ui-session-*` artifact containing `connection.json`, then connect with the CLI, Python/TypeScript SDK, HTTP API, or MCP:

```bash
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" capabilities
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" snapshot --format compact --interactive-only
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" screenshot screen.png
```

---

## Remote Physical iOS (Tailscale)

**Tailscale is the officially supported connectivity method** for remote physical iOS testing from GitHub Actions. After a single one-time pairing step, CI runs are **100% PC-free** and work from standard **`ubuntu-24.04`**, **`macos-15`**, or **`windows-2025`** runners.

### One-Time Pairing (`scripts/ios_setup_wizard.py`)

```bash
# iOS 27+: Wireless 6-digit PIN pairing over Wi-Fi (macOS, Windows, or Linux — no USB cable)
python3 scripts/ios_setup_wizard.py \
  --mode wireless \
  --repo your-org/your-private-repo \
  --env physical-devices

# iOS 17.4–26: One-time USB pairing (macOS, Windows, or Linux)
python3 scripts/ios_setup_wizard.py \
  --mode usb \
  --repo your-org/your-private-repo \
  --env physical-devices
```

> **Multi-NIC hosts:** If Docker, VPN, or virtual adapters are active during wireless pairing, pass `--bind-ip <wifi-lan-ipv4>`. On macOS 15+, allow Local Network access for Terminal/Python under **System Settings → Privacy & Security → Local Network**.

### Runner-Free Native iOS 27+ Workflow (Zero Xcode, Zero Signing, Runs on Linux)

```yaml
jobs:
  physical-ios:
    runs-on: ubuntu-24.04
    environment: physical-devices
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

      - name: Start native physical iOS session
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
          transport: local
          token-sha256: ${{ inputs.token_sha256 }}
```

### Verified Physical iPhone 17 Performance (`iOS 27.0.1`, Tailscale DERP)

Measured on GitHub-hosted runners (`ubuntu-24.04` for runner-free native; `macos-15` for hybrid) driving a physical **iPhone 17 (`iPhone18,3`, `iOS 27.0.1`)** over Tailscale DERP (`202–423 ms` RTT):

| Operation | Backend | Observed Latency / Result |
|---|---|---|
| **Warm bulk accessibility tree (`remoteAXService`)** | `native` (Linux, zero signing) | **`996 ms`** (`50/50` nodes with bounds, `0.4 ms` decode) |
| **Native touch tap / drag (`UniversalHID`)** | `native` (zero signing) | **`50.9 ms`** tap / **`360.2 ms`** drag *(after session open)* |
| **Live battery telemetry (`diagnostics_relay`)** | `native` / `hybrid` | **`1.66 s`** (level %, voltage, temperature, cycle count) |
| **XCTest accessibility snapshot (in-tunnel encrypted)** | `hybrid` (`UitaXCTestRunner`) | **`662 ms`** (`p50 = 685 ms` across 15 sustained iterations) |
| **XCTest screenshot (`0.5×` JPEG / Full PNG)** | `hybrid` | **`866 ms`** JPEG / **`1,640 ms`** PNG |
| **Runner IPA install (`5.62 MB`, WAN PyTCP tuning)** | `hybrid` | **`27.0 s`** cold / **`0.0 ms`** warm (`UitaRunnerHash` reuse) |

### Physical iOS Limitations & Disclosures

- **Device lock screen:** iOS blocks `ProcessControl.launch` and HID injection while locked; keep the test iPhone awake/unlocked (or plugged in with Auto-Lock disabled during CI windows).
- **Initial pairing requires local LAN once:** Stock iOS discovers wireless pairable hosts strictly via link-local mDNS (`UDP 5353`), so one-time pairing happens on a LAN host before switching to 100% PC-free CI.
- **Native vs. Hybrid trade-offs:** `ios-backend: native` supports printable ASCII/Enter/Tab/Backspace via `UniversalHID` and requires iOS 27+ for `remoteAXService`; use `ios-backend: hybrid` when you need full Unicode input, iOS 17.4–26 support, or cross-process system alert inspection.
- **Biometric simulation (`device.biometric`) is simulator-only:** Physical iPhones enforce Secure Enclave hardware isolation and intentionally reject `device.biometric` (`HTTP 422 unsupported_command`).
- **Alternative VPNs / Tailscale-free gateways:** On hold. Tailscale is the officially supported remote connectivity path; see [`docs/remote-physical-devices.md`](docs/remote-physical-devices.md) for architecture details and local-LAN (`direct`) usage.

---

## Multi-Device Session Groups

Run **2–6 independent device sessions concurrently inside a single GitHub Actions job** with [`group/action.yml`](group/action.yml) (`session_group.py`). Each seat receives its own isolated control directory, distinct bearer token, and independent hold lease, and publishes a `0o600` manifest consumable directly by `SessionGroup.open()` and `ui.py --sessions`:

```yaml
- name: Run 2-device test group
  uses: ui-test-actions/ui-test-actions/group@v5
  with:
    transport: local
    duration-minutes: '15'
    devices: |
      [
        {"name": "phone_a", "target": "ios", "device": "sim-1", "ios_backend": "x86sim", "app_ids": "dev.example.app"},
        {"name": "phone_b", "target": "ios", "device": "sim-2", "ios_backend": "x86sim", "app_ids": "dev.example.app"}
      ]
    run-command: |
      python3 ui.py --sessions "$UI_TEST_SESSIONS_MANIFEST" sessions
      python3 tests/run_multi_device.py "$UI_TEST_SESSIONS_MANIFEST"
```

- Rejects duplicate seat names, duplicate `(target, device)` claims, and duplicate bearer digests before starting any child.
- Closing one seat leaves all remaining seats running; any partial startup failure or job cancellation tears down every started seat cleanly.

---

## Live View

Watch a running session in a browser: desktop runners, Android emulators and devices, iOS Simulators (including Linux `x86Sim`), remote physical iOS (serialized with automation commands over the RSD tunnel), and Appium/WebDriver sessions. Supports both HTTP long-polling (`/v2/live/frame`) and ACK-windowed RFC 6455 WebSocket streaming (`/v2/live/ws`) with dirty-tile and WebP encoding. Open the session URL and paste its token, or watch every seat of a group at once:

```bash
python3 ui.py --sessions sessions.json watch
```

- Capture starts when the first authenticated viewer waits for a frame and stops shortly after the last one leaves. A session without viewers runs no capture thread.
- Each viewer receives only the newest changed frame, as a JPEG of the changed region when possible. A slow link gets fewer frames, never a backlog.
- Automation commands keep priority. A command never receives `session_busy` because of a frame.
- Browser input is accepted only while the viewer holds Human Takeover (`423` otherwise).
- Action inputs: `live-view` (default `true`), `live-max-viewers` (`4`), `live-cpu-percent` (`10`).
- Agents: MCP `ui_live` (TypeScript `liveStatus` / `liveWatch`) reports live state or returns a loopback dashboard link for a person to watch. It never streams frames into the model's context.
- Measured on hosted runners:
  - Desktop with one viewer: 4–6% of a core.
  - Android emulator: about 1.3%.
  - Appium/WebDriver: about 2.2%.
  - Any backend with no viewer: about 0%.

See **[Live View](docs/live-view.md)** for the API, backends, security model, and per-backend benchmarks.

---

## Developer Interfaces

### Python SDK (`ui_sdk.py`)

```python
from pathlib import Path
from ui_sdk import LiveUI, SessionGroup

with LiveUI.open("live-ui/connection.json", token_file) as ui:
    snap = ui.inspect(format="compact", interactive_only=True)["result"]
    ui.click({"label": "Continue"}, settle="fast", return_diff=True)
    delta = ui.diff(from_snapshot_id=snap["snapshot_id"], format="compact")["result"]
    shot = ui.screenshot(wait_stable_ms=150, bind_snapshot=True)
    Path("after.png").write_bytes(shot["png"])

    # Simulator-only Face ID / Touch ID control (macOS Simulator & Linux x86Sim)
    ui.biometric("enroll", biometry="face")
    ui.biometric("match", biometry="face")

    # Resumable server-side batch (up to 64 steps)
    ui.batch([
        {"step_id": "s1", "command": "element.click", "params": {"selector": {"label": "Settings"}}},
        {"step_id": "s2", "command": "ui.settle", "params": {"mode": "fast"}},
        {"step_id": "s3", "command": "element.assert", "params": {"selector": {"label": "Appearance"}, "state": "present"}},
    ], request_id="open-settings-1", policy="stop_on_error")
```

Read-only observation commands (`tree.snapshot`, `tree.diff`, `element.find`, `element.assert`, `device.info`, `app.status`, etc.) automatically perform bounded exponential-backoff retries with fresh `request_id`s on transient HTTP `503`/`504` responses; mutating commands are never replayed automatically.

### TypeScript SDK (`sdk/typescript/index.ts`, Node 24+)

```ts
import { writeFile } from "node:fs/promises"
import { UiTestClient } from "./sdk/typescript/index.ts"

const client = await UiTestClient.open({
  sessions: "sessions.json",
  server: "mcp_server.py",
})
try {
  await client.inspect("ios", { format: "compact", interactive_only: true })
  await client.action("ios", "element.click", { selector: { label: "Continue" } }, "tap-continue-1")
  await client.settle("ios", { mode: "fast", return_format: "diff" })
  await writeFile("after.png", await client.screenshot("ios"))
} finally {
  client.close()
}
```

### MCP Server for AI Agents (`mcp_server.py`, MCP `2025-11-25`)

Runs over stdio and keeps bearer tokens out of tool metadata. It opens no local port unless `ui_live` is asked for a watch link, which starts the dashboard on `127.0.0.1`:

```json
{
  "mcpServers": {
    "ui-test-actions": {
      "command": "python3",
      "args": [
        "/abs/path/to/ui-test-actions/mcp_server.py",
        "--sessions", "/private/sessions.json",
        "--output-root", "/private/ui-evidence"
      ]
    }
  }
}
```

Exposes 19 typed tools: `ui_sessions`, `ui_capabilities`, `ui_inspect`, `ui_diff`, `ui_settle`, `ui_screenshot`, `ui_action`, `ui_batch`, `ui_action_status`, `ui_assert`, `ui_health`, `ui_extend`, `ui_devices`, `ui_reserve_device`, `ui_release_device`, `ui_takeover`, `ui_live`, `ui_workflow`, and `ui_coordinate`. `ui_live` reports live-view status or returns a loopback dashboard link for a person to watch; it never streams frames into the model's context.

### CLI & Direct HTTP/1.1 API

```bash
# Single-session CLI
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" settle --mode fast --return-format diff
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" takeover start --reason "Manual inspection"

# Multi-session registry CLI
python3 ui.py --sessions sessions.json sessions
python3 ui.py --sessions sessions.json coordinate pair-scenario.json --output pair-evidence

# Direct HTTP/1.1 API (keep-alive + gzip)
URL=$(jq -r .url live-ui/connection.json)
curl --compressed -fsS -H "Authorization: Bearer $(cat "$TOKEN_FILE")" \
  -H "Content-Type: application/json" \
  -d '{"request_id":"snap-1","command":"tree.snapshot","params":{"format":"compact","interactive_only":true}}' \
  "$URL/v2/action"
```

---

## Security & Reliability

| Area | Guarantee |
|---|---|
| **Authentication** | Client generates a 256-bit token locally; the runner only receives its `SHA-256` digest (`token-sha256`) and verifies every request in constant time. Clients pin `session_id` and refuse redirects. |
| **Transport Isolation** | `local` (`127.0.0.1` loopback), `private` (per-session TLS over Tailscale/LAN), `cloudflare-quick`, and `cloudflare-named` (+ Cloudflare Access). Remote physical iOS enforces private/VPN IPs only and tunnels XCTest inside Apple's encrypted RSD tunnel. |
| **Idempotency & Recovery** | In-session action ledger tracks every `request_id`; re-sending an identical payload returns the stored result, payload mismatches fail with `HTTP 409 request_conflict`, and lost responses recover via `GET /v2/action/{request_id}`. |
| **Device Isolation & Takeover** | `device-isolation: '1'` enforces kernel locks (`flock`/`msvcrt`) with monotonic fencing tokens (`HTTP 409 device_in_use`). Human Takeover pauses agent mutations with `HTTP 423 human_takeover_active`. |
| **Privacy & Credential Hygiene** | Password/secure fields are redacted with children omitted across all native drivers (`ios_native_ax`, `ios_x86sim`, `ios_axe`, Android, Linux, macOS, Windows). Pairing bundles stage inside isolated `0o700` temp directories (`0o600` files) and zero-overwrite before deletion. |

---

## Documentation

| Guide | Covers |
|---|---|
| **[Documentation Hub](docs/README.md)** | Full index across all guides and reference docs |
| **[Agent Skills](skills/README.md)** | `SKILL.md` packages that teach an AI agent to start CI sessions and drive them: decision trees, command cheat sheet, workflow templates, and pitfalls |
| **[Quick Start & Recipes](docs/quickstart.md)** | Runnable workflows, SDKs, CLI, MCP, batching, record/replay, exploration, isolation, Human Takeover |
| **[Remote Physical Devices](docs/remote-physical-devices.md)** | Tailscale physical iOS setup, wireless 6-digit pairing, native vs. hybrid modes, physical Android setup |
| **[Architecture Guide](docs/architecture.md)** | Control plane, `HoldLease`, action ledger, persistent drivers, snapshot/diff/settling engine |
| **[Automation API Reference](docs/automation.md)** | HTTP `/v1` and `/v2` endpoints, selectors, assertions, structured error codes |
| **[Capability Matrix (99 Commands)](docs/capabilities-matrix.md)** | Auto-generated support table across all 10 platform drivers |
| **[Clients (CLI, SDKs & MCP)](docs/clients.md)** · **[Transports](docs/transports.md)** | Multi-session registries, Python/TS SDKs, MCP, and tunnel/private transport setup |
| **[Live View](docs/live-view.md)** · **[Dashboard](docs/dashboard.md)** | Real-time screens in the browser, multi-device walls, and Human Takeover input |
| **[Multi-Device](docs/multi-device.md)** · **[Record & Replay](docs/record-replay.md)** · **[Exploration](docs/exploration.md)** | Cross-device coordination, deterministic trace replay, and autonomous exploration |
| **[Troubleshooting](docs/troubleshooting.md)** · **[Failure Investigation](docs/failure-investigation.md)** | Diagnostics for timeouts, `HoldLease`, `409`/`422`/`423` errors, and replay divergence |
| **[Changelog](CHANGELOG.md)** · **[Security Policy](SECURITY.md)** · **[Contributing](CONTRIBUTING.md)** | Release history, vulnerability reporting, and contribution workflow |
