# System Architecture

`ui-test-actions` separates **where applications run** (GitHub-hosted or self-hosted runners with real OS desktops, emulators, simulators, or physical devices) from **where orchestration and AI reasoning run** (a developer workstation, CI controller, or MCP agent host).

---

## 1. End-to-End Topology

```mermaid
flowchart TB
    subgraph ClientHost["Controller / AI Agent Host"]
        SDK["Python SDK (ui_sdk.py) · TypeScript SDK · CLI"]
        MCP["Local MCP stdio Server (mcp_server.py)"]
        COORD["Multi-Device Coordinator (coordinate.py)"]
        POOL["HTTP/1.1 Keep-Alive Pool + TCP_NODELAY + gzip (agent.py)"]
        SDK --> POOL
        MCP --> POOL
        COORD --> POOL
    end

    subgraph Network["Authenticated Transport (transports.py)"]
        CF["Cloudflare Quick / Named Tunnel + Access"]
        PRIV["Private Overlay TLS (RFC 1918 / CGNAT)"]
        LOCAL["Loopback HTTP (127.0.0.1)"]
    end

    subgraph Runner["Runner Session Process (session.py)"]
        HTTP["HTTP/1.1 Server (BoundedSemaphore(48), gzip >=512B)"]
        AUTH["SHA-256 Token Gate + Session ID Pinning"]
        AUTO["Automation Engine (automation.py)"]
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
        AND["Android: AndroidAccessibilityDaemon (TCP) + ADB + AndroidIme"]
        IOS["iOS: AXe Serve + UitaXCTestRunner + ios_sim_bridge (fallback)"]
        WIN["Windows: Persistent PowerShell UIA Worker"]
        LNX["Linux: Persistent Python AT-SPI2 Worker"]
        MAC["macOS: Native Cocoa Accessibility (macos_ax)"]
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

In `v4.2.0`:
- **Client side ([`agent.py`](../agent.py)):** Thread-safe `_KeepAlivePool` + `KeepAliveHTTPHandler`/`KeepAliveHTTPSHandler` inside `open_origin()` reuses TLS sockets with `TCP_NODELAY`, automatically retries stale keep-alive sockets on idempotent reads, and enforces `MAX_DOWNLOAD` when decompressing `gzip` responses.
- **Server side ([`session.py`](../session.py)):** `HTTP/1.1` persistent connections, `TCP_NODELAY`, `SO_KEEPALIVE`, `BoundedSemaphore(48)` concurrency bound, strict body draining on POST endpoints, and `gzip` compression for `200 <= status < 300` JSON/text responses `>= 512 B` (never compressing `4xx/5xx` error payloads).
- **Four selectable transports ([`transports.py`](../transports.py)):**
  1. `cloudflare-quick` (`auto` default) — zero-config temporary HTTPS URL verified end-to-end before publishing.
  2. `cloudflare-named` — fixed hostname with optional Cloudflare Access service-token verification.
  3. `private` — per-session self-signed TLS certificate over an existing RFC 1918 / CGNAT overlay (WireGuard, Tailscale).
  4. `local` — loopback `127.0.0.1` HTTP for same-runner automation and local benchmarking.

---

## 4. Persistent Native Platform Drivers

| Platform | Driver Module | Persistent Mechanism | Fallback / Escalation |
|---|---|---|---|
| **Android** | [`mobile_driver.py`](../mobile_driver.py), [`mobile_a11y/DaemonInstrumentation.java`](../mobile_a11y/DaemonInstrumentation.java) | Unrooted `am instrument` daemon communicating over an authenticated `TCP_NODELAY` socket for sub-20 ms tree extraction and native `UiAutomation.injectInputEvent` (`tap`, `swipe`, `key`) | Automatic fallback to `uiautomator dump` / `adb shell input`, or optional Appium (`webdriver-url`) |
| **iOS Simulator** | [`ios_axe.py`](../ios_axe.py), [`ios_xctest.py`](../ios_xctest.py), [`ios_sim_bridge.py`](../ios_sim_bridge.py) | Persistent `axe serve` process with 15s PID-to-bundle cache, bilinear PNG capture (`compress_level=1`), and clean-room `ios_sim_bridge` (Unix socket) | `ios_sim_bridge` falls back automatically to `axe_serve` on Xcode 26.6; out-of-process sheets (`UIDocumentPickerViewController`, `scope="all"`) escalate to `UitaXCTestRunner` (`ios_xctest`); `app.background` cross-checks stale `axe_serve` handles via one-shot `axe describe-ui` |
| **iOS Physical** | [`physical_devices.py`](../physical_devices.py), [`ios_xctest.py`](../ios_xctest.py) | `xcrun devicectl` lifecycle + `IosXCTestDriver` HTTP bridge (`ios-xctest-url`) | Optional Appium/WDA (`webdriver-url`) |
| **Windows** | [`desktop_driver.py`](../desktop_driver.py) | Persistent PowerShell `WINDOWS_TREE_SERVER` (`windows_uia_worker`) loading `.NET UIAutomationClient` once per session | Auto-restarts on pipe error; falls back to one-shot PowerShell UIA |
| **Linux** | [`desktop_driver.py`](../desktop_driver.py) | Persistent `--atspi-serve` subprocess (`linux_atspi_worker`) importing `pyatspi` once per session | Auto-restarts on pipe error; falls back to one-shot AT-SPI2 |
| **macOS** | [`desktop_driver.py`](../desktop_driver.py) | In-process/native Cocoa Accessibility (`macos_ax`) with verified window focus | Screenshot/pixel assertions |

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
