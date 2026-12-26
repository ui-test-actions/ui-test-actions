# System Architecture

`ui-test-actions` separates **where applications run** (GitHub-hosted or self-hosted runners with real OS desktops, emulators, simulators, or physical devices) from **where orchestration and AI reasoning run** (a developer workstation, CI controller, or MCP agent host).

---

## 1. End-to-End Topology

```mermaid
flowchart TB
    subgraph ClientHost["Controller / AI Agent Host"]
        SDK["Python SDK (ui_sdk.py) · TypeScript SDK · CLI (ui.py)"]
        MCP["Local MCP stdio Server (mcp_server.py)"]
        COORD["Multi-Device Coordinator (coordinate.py)"]
        POOL["HTTP/1.1 Keep-Alive Pool (_DirectOpener + _KeepAlivePool, agent.py)"]
        SDK --> POOL
        MCP --> POOL
        COORD --> POOL
    end

    subgraph Network["Authenticated Transport (transports.py)"]
        CF["Cloudflare Quick / Named Tunnel + Access"]
        PRIV["Private Overlay TLS (RFC 1918 / CGNAT)"]
        LOCAL["Loopback HTTP (127.0.0.1)"]
    end

    subgraph Runner["Runner Session Process (session.py + session_http.py + session_desktop.py)"]
        HTTP["HTTP/1.1 & RFC 6455 WS Server (session_http.py, live.py)"]
        AUTH["SHA-256 Token Gate + Session ID Pinning"]
        AUTO["Automation Engine (automation.py + targeting/scroll/alerts/visual)"]
        LEDGER["Action Ledger (request_id idempotency + /v2/batch)"]
        SNAP["Snapshot & Diff Engine (snapshot_engine.py)"]
        SETTLE["Auto-Settling & Volatile Quarantine (settling.py)"]
        ISOL["Device Isolation (device_isolation.py) + Human Takeover"]
        HTTP --> AUTH --> AUTO
        AUTO --- LEDGER
        AUTO --- SNAP
        AUTO --- SETTLE
        AUTO --- ISOL
    end

    subgraph Drivers["Persistent Native Platform Drivers"]
        AND["Android: AndroidAccessibilityDaemon (android_daemon.py) + adb_wire.py + android_tree.py"]
        IOS["iOS: AXe / XCTest / ios_sim_bridge / Linux x86Sim / Remote Physical (ios_physical_driver.py)"]
        WIN["Windows: UIA Worker (desktop_windows.py) + Java Access Bridge (windows_jab.py) + win32_capture.py"]
        LNX["Linux: Persistent AT-SPI2 Worker (desktop_linux_atspi.py) + x11_native.py"]
        MAC["macOS: Native Cocoa Accessibility (desktop_macos.py + macos_tcc.py)"]
    end

    POOL --> Network --> HTTP
    AUTO --> Drivers
```

---

## 2. Composite Action Lifecycle & `HoldLease`

GitHub Actions composite steps run sequentially (`start` → `publish` → `hold`). `ui-test-actions` uses a file-backed `HoldLease` ([`lease.py`](../lease.py), [`lifecycle.py`](../lifecycle.py), [`action.yml`](../action.yml)) so a live session survives slow artifact publication while still terminating immediately on cancellation or abandoned holds:

```mermaid
sequenceDiagram
    participant GH as GitHub Runner (action.yml)
    participant S as session.py (background)
    participant D as Platform Driver
    participant C as Remote Client / AI Agent

    GH->>S: lifecycle.py start
    S->>D: Launch app & wait for ready check
    S->>D: _initial_capture() (up to 4 retries within startup budget)
    S->>S: Start HTTP/1.1 server + transport tunnel
    S-->>GH: Write connection.json (session_id, url, transport)
    GH->>GH: actions/upload-artifact (bootstrap grace: 360s)
    GH->>S: lifecycle.py hold (if: always() && start succeeded)
    Note over GH,S: Immediately touches hold-heartbeat (or stop on cancel/publish failure)
    loop Every few seconds until expiry or /v1/session/close
        GH->>S: Renew hold-heartbeat (stale deadline: 14s)
        C->>S: HTTPS Keep-Alive /v2/action, /v2/batch, /v1/screenshot
        S->>D: Native driver call
        D-->>S: Normalized tree / action result / PNG
        S-->>C: gzip-compressed HTTP/1.1 JSON response
    end
    GH->>S: Session expires / closes / cancelled -> touch stop
    S->>D: Teardown workers, tunnels, device leases, network profiles
```

Key lifecycle invariants:
- **Bootstrap grace (`360s`, configurable via `UI_TEST_HOLD_STARTUP_GRACE` `15..900`):** Covers GitHub `actions/upload-artifact` latency spikes before `hold` starts (Issue #12).
- **Active stale timeout (`14s`):** Once `hold-heartbeat` exists, if the hold step disappears or stops renewing, the server exits cleanly within 14 seconds.
- **Initial capture recovery:** `_initial_capture()` retries transient framebuffer stalls (`TimeoutExpired`, `RuntimeError`, `OSError`) up to 4 times with exponential backoff inside `startup-timeout-seconds` (Issue #13).

---

## 3. Transport Layer & HTTP/1.1 Keep-Alive

Earlier HTTP profiling (`benchmarks/results/v4.1.1-baseline/`) showed that per-request `urllib` connections spent **~390 ms (65% of total E2E latency)** performing a fresh TLS handshake through Cloudflare Quick Tunnel on every request.

In `v5.x` (`v5.9.1`):
- **Client side ([`agent.py`](../agent.py)):** Thread-safe `_KeepAlivePool` + `_DirectOpener` inside `open_origin()` bypasses `urllib` handler overhead, reuses TLS sockets with `TCP_NODELAY`, safely reconnects stale keep-alive sockets only before request bytes are sent (never replaying `TimeoutError` or mid-write mutations), and enforces `MAX_DOWNLOAD` when decompressing `gzip` responses.
- **Server side ([`session.py`](../session.py), [`session_http.py`](../session_http.py), [`live.py`](../live.py)):** `HTTP/1.1` persistent connections plus RFC 6455 WebSocket live streaming (`/v2/live/ws`, single-use `/v2/live/ws-ticket`, dirty-tile & WebP encoding), `TCP_NODELAY`, `SO_KEEPALIVE`, `BoundedSemaphore(48)` concurrency bound, strict `Content-Length` caps and connection-close framing on unread POST errors, and `gzip` compression for `200 <= status < 300` JSON/text responses `>= 512 B` (never compressing `4xx/5xx` error payloads).
- **Modularized core (`#173`):** Public entrypoints (`mobile_driver.py`, `desktop_driver.py`, `automation.py`, `session.py`) act as thin backwards-compatible facades delegating to focused implementation modules (`android_tree.py`, `android_daemon.py`, `desktop_windows.py`, `desktop_macos.py`, `automation_targeting.py`, `automation_scroll.py`, `automation_alerts.py`, `automation_visual.py`, `session_desktop.py`, `session_http.py`).
- **Four selectable transports ([`transports.py`](../transports.py)):**
  1. `cloudflare-quick` (`auto` default) — zero-config temporary HTTPS URL verified end-to-end before publishing.
  2. `cloudflare-named` — fixed hostname with optional Cloudflare Access service-token verification.
  3. `private` — per-session self-signed TLS certificate over an existing RFC 1918 / CGNAT overlay (WireGuard, Tailscale).
  4. `local` — loopback `127.0.0.1` HTTP for same-runner automation and local benchmarking.

---

## 4. Persistent Native Platform Drivers

| Platform | Driver Modules | Persistent Mechanism | Fallback / Escalation |
|---|---|---|---|
| **Android** | [`mobile_driver.py`](../mobile_driver.py), [`android_daemon.py`](../android_daemon.py), [`android_tree.py`](../android_tree.py), [`adb_wire.py`](../adb_wire.py), [`mobile_a11y/DaemonInstrumentation.java`](../mobile_a11y/DaemonInstrumentation.java), [`mobile_touch/TouchInjector.java`](../mobile_touch/TouchInjector.java) | Unrooted `am instrument` daemon communicating over a persistent `adb_wire.py` TCP socket for sub-20 ms tree extraction, hardware JPEG live frames, and native `UiAutomation.injectInputEvent` (`tap`, `swipe`, `pointer.path`, `key`, `set_text`) | Automatic fallback to `uiautomator dump` / `adb shell input`, E2EE WSS `uita-phone-relay` (`remote_device.py`), or optional Appium (`webdriver-url`) |
| **iOS Simulator (macOS)** | [`ios_axe.py`](../ios_axe.py), [`ios_xctest.py`](../ios_xctest.py), [`ios_sim_bridge.py`](../ios_sim_bridge.py) | Persistent `axe serve` process with PID-to-bundle cache, stdout-streamed `simctl` screenshots, and clean-room `ios_sim_bridge` (Unix socket) | `ios_sim_bridge` falls back automatically to `axe_serve` on Xcode 26.6; out-of-process sheets (`UIDocumentPickerViewController`, `scope="all"`) escalate to `UitaXCTestRunner` (`ios_xctest`) |
| **iOS Simulator (Linux)** | [`ios_x86sim.py`](../ios_x86sim.py) | Linux `DarwinKit` (`ios-linux/darwinkit`) `x86sim` driver on `local`/`private` transports with pre-delivery `type`/`tap` recovery, secure-field focus verification, and `device.biometric` | Native first-responder polling & keyboard-clear scrolling before falling back to structured `409`/`422` diagnostics |
| **iOS Physical (Remote / Local)** | [`ios_physical_driver.py`](../ios_physical_driver.py), [`ios_native_ax.py`](../ios_native_ax.py), [`ios_native_driver.py`](../ios_native_driver.py), [`physical_devices.py`](../physical_devices.py), [`ios_xctest.py`](../ios_xctest.py) | Tailscale `UserspaceRsdTunnel`: iOS 27+ runner-free `remoteAXService` + `UniversalHID` + `ScreenCaptureService`, or hybrid `RsdLoopbackForwarder` + cached `UitaXCTestRunner`; local `xcrun devicectl` on macOS | Hybrid escalation for Unicode/sheets, serialized `live_capture()`, or optional Appium/WDA (`webdriver-url`) |
| **Windows** | [`desktop_driver.py`](../desktop_driver.py), [`desktop_windows.py`](../desktop_windows.py), [`windows_jab.py`](../windows_jab.py), [`win32_capture.py`](../win32_capture.py) | Persistent PowerShell `WINDOWS_TREE_SERVER` (`windows_uia_worker`) + native MSAA + Windows Java Access Bridge (`windows_jab.py`) + Win32 GDI capture (`win32_capture.py`) | Auto-restarts on pipe error; falls back to one-shot PowerShell UIA / Pillow `ImageGrab` |
| **Linux** | [`desktop_driver.py`](../desktop_driver.py), [`desktop_linux_atspi.py`](../desktop_linux_atspi.py), [`x11_native.py`](../x11_native.py), [`session_desktop.py`](../session_desktop.py) | Persistent `--atspi-serve` subprocess (`linux_atspi_worker`) importing `pyatspi` once per session + native X11 capture/input (`x11_native.py`) | Auto-restarts on pipe error; falls back to one-shot AT-SPI2 / `xdotool` / Pillow `ImageGrab` |
| **macOS** | [`desktop_driver.py`](../desktop_driver.py), [`desktop_macos.py`](../desktop_macos.py), [`macos_tcc.py`](../macos_tcc.py), [`session_desktop.py`](../session_desktop.py) | In-process native Cocoa Accessibility (`desktop_macos.py`) + Quartz `CGDisplayCreateImage` downscale | Fallback `screencapture` / screenshot pixel assertions |

---

## 5. Snapshot, Diff, and Automatic UI Settling

Designed specifically for LLM context budgets and deterministic assertions:

- **Normalized Semantic Tree ([`semantics.py`](../semantics.py), [`snapshot_engine.py`](../snapshot_engine.py)):** Unifies native roles into canonical roles, clips visible `bounds` against viewport and modal overlays (`occluded` / `behind_modal`), assigns compact `@eN` refs, and strips sensitive password values/children.
- **Multiple Output Formats:**
  - `format="full"` — full normalized JSON tree (all attributes & native properties).
  - `format="compact"` — lean machine-readable JSON (~94% smaller than full JSON on Android).
  - `format="summary"` / `text` — terse outlines matching ~200–266 `cl100k_base` tokens on Android.
- **Structural `tree.diff`:** Compares consecutive snapshot generations using stable identity keys, aligns capture `limit` to the baseline snapshot's `_requested_limit`, strips null/default fields in `added` items, and falls back to full recovery only when >65% of the screen changes (`full_recovery_ratio`).
- **Automatic UI Settling ([`settling.py`](../settling.py)):** Supports `off`, `fast`, `normal`, `strict`, and `target` modes. Quarantines continuously mutating nodes (clocks, progress spinners, blinking carets) after repeated oscillations so `ui.settle` does not time out waiting on live animations.

---

## 6. Action Ledger, Device Isolation & Multi-Device Orchestration

```mermaid
stateDiagram-v2
    [*] --> Running: POST /v2/action (request_id)
    Running --> Succeeded: Driver completes
    Running --> Failed: Structured error (4xx/5xx)
    Succeeded --> Succeeded: Same request_id + same payload (idempotent replay)
    Failed --> Failed: Same request_id + same payload (idempotent replay)
    Succeeded --> Conflict409: Same request_id + different payload
    Running --> Conflict409: Same request_id + different payload
```

- **Action Ledger ([`automation.py`](../automation.py)):** Every `/v2/action` and `/v2/batch` call with a `request_id` is recorded with its payload fingerprint, execution status, per-step `step_id` progress, and result. Dropped client connections recover safely via `GET /v2/action/{request_id}`.
- **Zero-Daemon Device Isolation ([`device_isolation.py`](../device_isolation.py)):** Uses OS-native kernel file locks (`flock` on POSIX, `msvcrt` on Windows) paired with atomic `state.json` writes under `$UITA_STATE_DIR` (default `~/.ui-test-actions/devices`). Leases carry strictly monotonic fencing tokens (`fence_token`), recover automatically after PID death or PID reuse, and integrate with **Human Takeover** (`takeover.start` / `takeover.release`), which drains in-flight mutations and blocks new agent mutations with `HTTP 423 human_takeover_active`.
- **Multi-Device Orchestration ([`coordinate.py`](../coordinate.py)):** Manages 2–8 independent live sessions in ordered stages, executing devices in parallel per stage, capturing cross-device bindings (`clipboard_text`, `element_label`, `element_text`, `file_sha256`), and verifying `equal` assertions across platforms.
