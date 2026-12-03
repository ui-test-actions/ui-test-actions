<div align="center">

# ui-test-actions

**AI-native, high-performance, cross-platform UI automation and remote testing infrastructure.**

Run real Android, iOS, Windows, macOS, and Linux applications on GitHub-hosted or self-hosted runners and drive their live native UI over authenticated HTTPS, local loopback, CLI, Python/TypeScript SDKs, or MCP.

[![Release v5.1.0](https://img.shields.io/github/v/release/ui-test-actions/ui-test-actions?label=release&color=0969da)](https://github.com/ui-test-actions/ui-test-actions/releases/tag/v5.1.0)
[![CI Status](https://img.shields.io/github/actions/workflow/status/ui-test-actions/ui-test-actions/tests.yml?branch=main&label=tests)](https://github.com/ui-test-actions/ui-test-actions/actions/workflows/tests.yml)
[![Platforms](https://img.shields.io/badge/platforms-Android%20%7C%20iOS%20%7C%20Windows%20%7C%20macOS%20%7C%20Linux-1f2328)](#platform-and-capability-support)
[![MCP 2025-11-25](https://img.shields.io/badge/MCP-2025--11--25-8250df)](docs/clients.md#mcp-for-an-existing-agent)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)](#quick-start)
[![Node 24+](https://img.shields.io/badge/node-24%2B-339933)](docs/clients.md#typescript-sdk)

[Quick Start](#quick-start) · [Benchmarks](#performance-benchmarks) · [Competitive Comparison](#competitive-comparison) · [Architecture](#architecture-and-core-capabilities) · [Platform Matrix](#platform-and-capability-support) · [Documentation Hub](docs/README.md)

</div>

---

## What is `ui-test-actions`?

`ui-test-actions` is a GitHub Action, persistent native driver runtime, HTTP/1.1 automation API, and multi-interface client toolkit built for both **deterministic CI automation** and **AI-driven UI testing**.

Instead of writing fragile coordinate scripts or maintaining custom device farms just to let a developer or AI agent inspect a running app, a workflow launches your real application inside a GitHub-hosted or self-hosted runner and exposes a short-lived, token-authenticated control plane:

- **AI-native observation loop:** Normalized accessibility snapshots (`full`, `compact`, `summary`, and text modes), structural `tree.diff` deltas (**148–149 `cl100k_base` tokens**), stable `@eN` element refs, and automatic `ui.settle` with volatile-widget quarantine.
- **Persistent native drivers across 5 OSes:** In-process/persistent accessibility workers on Android (`AndroidAccessibilityDaemon`), Windows (`windows_uia_worker`), Linux (`linux_atspi_worker`), macOS (`macos_ax`), and iOS (`axe_serve` + `UitaXCTestRunner` for cross-process sheets).
- **Sub-200 ms remote control over HTTPS:** Persistent HTTP/1.1 keep-alive connection pooling, `TCP_NODELAY`, and `gzip` compression cut Cloudflare Quick Tunnel round-trips from **601 ms → 162 ms** while supporting Cloudflare Named Tunnels + Access, private overlays (WireGuard/Tailscale), and same-runner loopback (`transport: local`).
- **Hardware-verified PC-free remote physical iOS & Android devices (`v5.1.0`):** Connect your physical iPhone or Android device directly to remote GitHub Actions runners with **3.45× faster cold IPA installs** (`93.2 s → 27.0 s` over WAN/DERP), **zero-reinstall runner reuse** (`UitaRunnerHash`, `0.0 ms`), **encrypted in-tunnel XCTest forwarding (`RsdLoopbackForwarder`)**, **HTTP/1.1 Keep-Alive**, **runner-free iOS 27+ CoreDevice capture & `50.9 ms` UniversalHID touch**, **one-command wireless 6-digit / cross-platform USB onboarding (`scripts/ios_setup_wizard.py`)**, and **pluggable Tailscale-free transports** (`direct`, app-free iOS `ikev2` `.mobileconfig`, `wireguard`, `ssh-tunnel`, or optional `tailscale` OIDC). See [`docs/remote-physical-devices.md`](docs/remote-physical-devices.md).
- **Production reliability guarantees:** 256-bit SHA-256 bearer authentication, fail-closed device selection, decentralized per-device file-lock isolation (`device-isolation: '1'`) with full v1 & v2 monotonic fencing, Human Takeover (`HTTP 423`), a session-scoped action ledger with `request_id` idempotency, dropped-response recovery (`/v2/action/{request_id}`), and resumable server-side `/v2/batch` execution.

---

## Table of Contents

- [Performance Benchmarks](#performance-benchmarks)
- [Competitive Comparison](#competitive-comparison)
- [Architecture and Core Capabilities](#architecture-and-core-capabilities)
- [Platform and Capability Support](#platform-and-capability-support)
- [Quick Start](#quick-start)
- [Developer Interfaces (SDKs, CLI, HTTP API, MCP)](#developer-interfaces)
- [Security, Reliability, and Production Readiness](#security-reliability-and-production-readiness)
- [Documentation Index](#documentation-index)
- [Contributing & Security](#contributing-and-security)

---

## Performance Benchmarks

All benchmarks were executed on **GitHub-hosted runners** against real applications (NativeCmpKit Showcase APK/iOS `.app`, GTK3 `mousepad` on Linux, native Windows/macOS UI fixtures) and archived as raw JSON in [`benchmarks/results/v4.1.1-baseline/`](benchmarks/results/v4.1.1-baseline/) and [`benchmarks/results/v4.2.0/`](benchmarks/results/v4.2.0/). Every number below separates **native extraction**, **runner-local execution (`transport: local`)**, **remote Cloudflare Quick Tunnel E2E**, **warm vs. fresh snapshots**, and **exact `tiktoken` token counts**.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-latency-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-latency-light.svg">
  <img alt="ui-test-actions v4.1.1 vs v4.2.0 p50 latency improvements across Windows, Linux, Android, iOS, and remote Cloudflare Tunnel" src="docs/assets/benchmark-latency-light.svg" width="100%">
</picture>

### Hardware-Verified Physical iPhone PC-Free Improvements (`v5.0.0` → `v5.1.0`)

Measured on GitHub-hosted `macos-15` runners driving a real physical **iPhone 17 (`iOS 27.0.1`)** over Tailscale DERP (`202–423 ms` RTT) with zero local computer attached (see [`docs/remote-physical-devices.md`](docs/remote-physical-devices.md) for full run breakdowns):

| Workload (Physical iPhone 17, `iOS 27.0.1`, DERP) | `v5.0.0` Baseline | `v5.1.0` Cold / Warm | Improvement |
|---|---:|---:|---:|
| **`UitaRunnerUITests-Runner.ipa` install (5.62 MB)** | 93.16 s | **26.98 s cold / 0.0 s warm reuse** | **3.45× cold / −100% warm** |
| **XCTest screenshot (Full PNG → `0.5×` JPEG)** | 4,587 ms | **1,640 ms PNG / 866 ms JPEG** | **2.80× PNG / 5.29× JPEG** |
| **Remote `type_text` / `reconnect` (Keep-Alive)** | 3,506 ms / 893 ms | **899 ms / 413 ms** | **3.90× / 2.16× faster** |
| **Native iOS 27 CoreDevice touch tap / drag (Runner-Free)** | Unsupported | **50.9 ms tap / 360.2 ms drag** | Zero-signing runner-free |
| **15-iteration sustained stress test (in-tunnel encrypted)** | Unverified | **15/15 passed (`0` failures, `+0.01 MB` RSS, `0` FD leaks)** | Production stability verified |

### Core Engine & Memory Improvements (`v4.5.4` → `v5.0.0`)

Measured with [`benchmarks/bench_v5_core.py`](benchmarks/bench_v5_core.py) (`N=100` serial, `4×100` concurrent loopback sessions, archived in [`benchmarks/results/v5.0.0/bench_v5_core.json`](benchmarks/results/v5.0.0/bench_v5_core.json)) with bit-identical semantic snapshot SHA-256 (`7836a091...`) and zero net file-descriptor growth (`active_fd_delta: 0`):

| Workload | `v4.5.4` (`9a01365`) | `v5.0.0` | Improvement |
|---|---:|---:|---:|
| **Snapshot build (3,000 nodes, `p50` / `p95`)** | 53.37 ms / 57.62 ms (`18.64 ops/s`) | **33.70 ms / 38.67 ms (`29.23 ops/s`)** | **−36.9% `p50` (+56.8% ops/s)** |
| **Snapshot diff (3,000 nodes, `p50` / `p95`)** | 112.44 ms / 154.83 ms (`8.48 ops/s`) | **90.87 ms / 96.74 ms (`10.84 ops/s`)** | **−19.2% `p50` / −37.5% `p95`** |
| **HTTP `/v2/capabilities` peak gzip memory** | 41,035.4 KiB | **329.4 KiB** | **−99.2% peak memory** |
| **HTTP 1 MiB response (`p50` / `p95`)** | 0.560 ms / 0.692 ms (`1,733 ops/s`) | **0.411 ms / 0.511 ms (`2,335 ops/s`)** | **−26.5% `p50` (+34.7% ops/s)** |
| **4 concurrent sessions (400 reqs, `p50` / `p95`)** | 3.54 ms / 5.51 ms (`1,095 ops/s`) | **3.27 ms / 5.24 ms (`1,159 ops/s`)** | **−7.7% `p50` / −4.9% `p95`** |

### Release-over-Release Improvements (`v4.1.1` → `v4.2.0`)

| Execution Scope | Metric (`p50`, lower is better) | `v4.1.1` Baseline | `v4.2.0` Release | Improvement |
|---|---|---:|---:|---:|
| **Native Extraction** | Windows UIA extraction (`windows-2025`) | 344.0 ms | **15.0 ms** | **−95.6% (22.9×)** |
| **Native Extraction** | Linux AT-SPI extraction (`ubuntu-24.04`) | 174.9 ms | **68.2 ms** | **−61.0% (2.57×)** |
| **Native Extraction** | iOS Simulator extraction (`macos-26`) | 441.2 ms | **164.7 ms** | **−62.7% (2.68×)** |
| **Runner-Local** | Windows full snapshot (`N=15`) | 349.1 ms | **9.27 ms** | **−97.3% (37.7×)** |
| **Runner-Local** | Windows fresh compact snapshot (`N=15`) | 348.9 ms | **8.64 ms** | **−97.5% (40.4×)** |
| **Runner-Local** | Windows element lookup (`N=15`) | 348.5 ms | **6.12 ms** | **−98.2% (56.9×)** |
| **Runner-Local** | Android warm compact snapshot (`N=15`) | 46.3 ms | **7.71 ms** | **−83.3% (6.00×)** |
| **Runner-Local** | Android swipe / scroll (`daemon_inject`, `N=5`) | 2,142.6 ms | **747.3 ms** | **−65.1% (2.87×)** |
| **Runner-Local** | iOS fresh compact snapshot (`N=15`) | 818.1 ms | **165.8 ms** | **−79.7% (4.94×)** |
| **Runner-Local** | iOS full snapshot (`N=15`) | 444.2 ms | **171.6 ms** | **−61.4% (2.59×)** |
| **Runner-Local** | iOS screenshot capture (`N=5`) | 1,475.8 ms | **482.0 ms** | **−67.3% (3.06×)** |
| **Runner-Local** | iOS action → stable observation (`N=5`) | 2,296.9 ms | **988.1 ms** | **−57.0% (2.32×)** |
| **Remote E2E (Tunnel)** | Android compact warm (`N=10`, Cloudflare Quick) | 601.4 ms | **162.4 ms** | **−73.0% (3.70×)** |
| **Remote E2E (Tunnel)** | Android compact fresh (`N=10`, Cloudflare Quick) | 656.8 ms | **233.6 ms** | **−64.4% (2.81×)** |
| **Remote E2E (Tunnel)** | Android full fresh (`N=10`, keep-alive + gzip) | 887.9 ms | **203.9 ms** | **−77.0% (4.35×)** |
| **Remote E2E (Tunnel)** | Windows compact fresh (`N=10`) | 1,032.6 ms *(v4.1.0)* | **171.3 ms** | **−83.4% (6.03×)** |
| **Remote E2E (Tunnel)** | Linux compact fresh (`N=10`) | 630.3 ms *(v4.1.0)* | **154.5 ms** | **−75.5% (4.08×)** |
| **Remote E2E (Tunnel)** | macOS compact warm (`N=10`) | 551.2 ms | **182.1 ms** | **−67.0% (3.03×)** |
| **Token Cost (`cl100k`)** | Linux `tree.diff` (diff limit alignment fix) | 15,955 tok | **149 tok** | **−99.07% (107×)** |
| **Token Cost (`cl100k`)** | Android multi-step workflow observations | 7,909 tok | **1,230 tok** | **−84.4% (6.4×)** |

> **Full Reports & Raw Data:** [`docs/benchmarks-v4.2.0.md`](docs/benchmarks-v4.2.0.md) · [`docs/benchmarks-v4.1.1-baseline.md`](docs/benchmarks-v4.1.1-baseline.md) · [`benchmarks/`](benchmarks/)

---

## Competitive Comparison

All competitive measurements run **`ui-test-actions v4.2.0` in runner-local mode (`transport: local`)** on the **exact same runner hardware, booted emulator/simulator, and application binary** as **`Appium 4.0.2`** (`uiautomator2 10.4.1` / `xcuitest 13.8.4`), **`agent-device v0.21.44`**, and **`Maestro 2.13.0`**. Remote tunnel latency is never conflated with local driver benchmarks.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/benchmark-competitive-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/benchmark-competitive-light.svg">
  <img alt="Competitive benchmarks: ui-test-actions v4.2.0 vs Appium 4.0.2 vs agent-device v0.21.44 vs Maestro 2.13.0" src="docs/assets/benchmark-competitive-light.svg" width="100%">
</picture>

### Five-Step Android Workflow Benchmark (`ubuntu-24.04`, Pixel 6 API 35 KVM, `N=3`)

| Library | Execution time (`p50`) | Notes |
|---|---:|---|
| **`ui-test-actions v4.2.0`** (`/v2/batch`, local) | **6.903 seconds** | 0% failures, 3.3 HTTP requests/run, 1,230 `cl100k_base` observation tokens |
| **`Appium 4.0.2`** (`uiautomator2 10.4.1`) | 9.261 seconds | 12.0 HTTP requests/run, 26,354 `cl100k_base` XML observation tokens |
| **`agent-device v0.21.44`** | 10.408 seconds | Local CLI + daemon, 839 `cl100k_base` text observation tokens |
| **`Maestro 2.13.0`** | 24.905 seconds | Per-call CLI flow (`N=2`), 72,040 `cl100k_base` equivalent hierarchy tokens |

### Comparable Runner-Local Operations & Token Footprint

| Metric (lower is better) | `ui-test-actions v4.2.0` | `Appium 4.0.2` | `agent-device v0.21.44` | `Maestro 2.13.0` |
|---|---:|---:|---:|---:|
| **Android warm compact snapshot (`p50`)** | **7.71 ms** | Unsupported (30.0 ms XML) | 402.1 ms *(fresh compact)* | Unsupported (5,580 ms) |
| **Android fresh compact / full (`p50`)** | 110.7 ms / 151.7 ms | **30.0 ms** *(raw XML)* | 402.1 ms / 497.6 ms | 5,580.3 ms |
| **Android click / tap (`p50`)** | **43.0 ms** | 79.7 ms | 441.6 ms | N/A |
| **Android swipe / scroll (`p50`)** | 747.3 ms (`daemon_inject`) | **410.0 ms** | 786.0 ms | N/A |
| **Android daemon RSS memory** | **39.4 MB** | 138.9 MB | 261.0 MB | Per-call JVM |
| **iOS full / compact fresh snapshot (`p50`)** | **171.6 ms / 165.8 ms** | 465.1 ms / Unsupported | Timed out (`>90s` cold start) | 30,437.6 ms |
| **iOS daemon RSS memory** | **21.9 MB** | 117.4 MB | N/A *(cold timeout)* | Per-call JVM |
| **Android observation tokens (`cl100k_base`)** | **148** (diff) · **266** (text) · 1,234 (JSON) | 8,131 (XML `/source`) | **266** (compact) · 357 (diff) | 14,408 (`hierarchy`) |

### Capability Comparison

| Capability | `ui-test-actions v4.2.0` | `agent-device` | `Appium` | `Maestro` |
|---|:---:|:---:|:---:|:---:|
| **Android & iOS mobile** | Yes | Yes | Yes | Yes |
| **Windows, macOS & Linux desktop** | **Yes (all 3 live-qualified)** | macOS/Linux (partial; no Windows) | Separate drivers | Unsupported |
| **Built-in GitHub Actions remote HTTPS sessions** | **Yes (4 transports)** | No | External setup | Cloud / local |
| **Native MCP server** | **Yes (`2025-11-25`, 18 tools)** | CLI / agent tooling | External plugins | External |
| **Compact snapshots & structural `tree.diff`** | **Yes (JSON, text, summary, diff)** | Yes (text + diff) | No (full XML) | No |
| **Automatic UI settling w/ volatile quarantine** | **Yes (`ui.settle`)** | No | No | Implicit waits |
| **Server-side resumable `/v2/batch` + action ledger** | **Yes (idempotent `request_id`)** | No | No | YAML flows |
| **Multi-device synchronized orchestration** | **Yes (`coordinate.py`, 2–8 devices)** | Multi-session CLI | External runner | External |
| **Zero-daemon device isolation + Human Takeover** | **Yes (`flock`/`msvcrt` + `HTTP 423`)** | No | Grid / external | No |
| **SDKs & interfaces** | Python, TypeScript, CLI, HTTP, MCP, Web | CLI / JS | Multi-language WebDriver | CLI / YAML |

> **Methodology & Honest Limitations:** Appium's in-device `uiautomator2` server remains faster on single raw XML `/source` dumps (`30.0 ms`), raw Android screenshots (`276.3 ms`), single raw Android swipes (`410.0 ms`), and cold Android startup (`5.5 s` vs. `18.4 s` when building the daemon APK). `agent-device` matches our compact text footprint (`266` tokens) and uses slightly fewer total tokens in text-only multi-step Android runs (`839` vs. `1,230` structured JSON tokens). Full methodology, p50/p95/p99 distributions, and raw data live in [`docs/benchmarks-v4.2.0.md`](docs/benchmarks-v4.2.0.md) and [`benchmarks/results/`](benchmarks/results/).

---

## Architecture and Core Capabilities

```mermaid
flowchart LR
    subgraph Clients["Client & AI Agent Surfaces"]
        PY["Python SDK (ui_sdk.py)"]
        TS["TypeScript SDK (sdk/typescript)"]
        CLI["CLIs (agent.py · ui.py)"]
        MCP["MCP stdio Server (mcp_server.py)"]
        WEB["Browser Controller (client.html)"]
    end

    subgraph Transport["Secure Transport Layer (HTTP/1.1 Keep-Alive + TCP_NODELAY + gzip)"]
        CFQ["Cloudflare Quick / Named + Access"]
        PRV["Private Overlay TLS (WireGuard / Tailscale)"]
        LOC["Same-Runner Loopback (127.0.0.1)"]
    end

    subgraph Control["Runner Session & Control Plane (session.py · automation.py)"]
        AUTH["SHA-256 Bearer Auth + Redaction"]
        LEDGER["Action Ledger + Idempotency + /v2/batch"]
        ENGINE["Snapshot / Diff Engine + Auto-Settling"]
        ISO["Device Isolation (flock/msvcrt) + Human Takeover"]
        LEASE["Lifecycle & HoldLease Heartbeat"]
    end

    subgraph Drivers["Persistent Native Platform Drivers"]
        AND["Android: AndroidAccessibilityDaemon (TCP) + ADB"]
        IOS["iOS: AXe Serve + UitaXCTestRunner (XPC Sheets)"]
        WIN["Windows: Persistent UIA Worker (windows_uia_worker)"]
        LNX["Linux: Persistent AT-SPI Worker (linux_atspi_worker)"]
        MAC["macOS: Native Cocoa Accessibility (macos_ax)"]
    end

    Clients --> Transport --> Control --> Drivers
```

### How the Layers Work Together

1. **GitHub Actions Runner Lifecycle ([`action.yml`](action.yml), [`lifecycle.py`](lifecycle.py), [`lease.py`](lease.py)):** Launches your app, checks readiness, captures an initial verified frame within `startup-timeout-seconds` (retrying transient framebuffer stalls), publishes `connection.json` as a private workflow artifact, and holds the session open via `HoldLease` (`360s` bootstrap grace for slow artifact uploads, `14s` active heartbeat stale detection, immediate shutdown on cancel).
2. **Keep-Alive Transport & Security ([`transports.py`](transports.py), [`agent.py`](agent.py), [`session.py`](session.py)):** Pools persistent HTTP/1.1 connections with `TCP_NODELAY` and `gzip` response compression (for `2xx` text/JSON `>= 512 B`, never compressing `4xx/5xx` errors). Every request is authenticated against the SHA-256 hash of a client-held 256-bit bearer token; the raw token never enters GitHub inputs, environment variables, or logs.
3. **Snapshot, Diff & Auto-Settling Engine ([`snapshot_engine.py`](snapshot_engine.py), [`settling.py`](settling.py), [`semantics.py`](semantics.py)):** Normalizes native hierarchies across all 5 OSes into canonical roles, `@eN` refs, modal-occlusion annotations, and redacted password fields. `tree.diff` aligns capture limits to the baseline snapshot and strips default fields, while `ui.settle` detects and quarantines volatile widgets (clocks, spinners, carets) so actions settle deterministically.
4. **Persistent Native Drivers:** Eliminates per-call process spawn overhead via long-lived workers:
   - **Android:** On-device `AndroidAccessibilityDaemon` (`mobile_a11y/DaemonInstrumentation.java`) serving accessibility snapshots and native `UiAutomation.injectInputEvent` (`tap`/`swipe`/`key`) over a persistent socket, with automatic fallback to `uiautomator dump` / `adb shell input`.
   - **iOS:** Persistent `axe serve` with automatic `UitaXCTestRunner` escalation for out-of-process XPC sheets (`UIDocumentPickerViewController`, `SafariViewService`, `scope="all"`), plus clean-room `ios_sim_bridge` with automatic fallback.
   - **Windows / Linux / macOS:** Persistent PowerShell UIA worker (`windows_uia_worker`), persistent Python AT-SPI worker (`linux_atspi_worker`), and native Cocoa Accessibility (`macos_ax`).
5. **Multi-Device & Shared-Lab Orchestration ([`coordinate.py`](coordinate.py), [`device_isolation.py`](device_isolation.py)):** Drives 2–8 concurrent live sessions with staged cross-device assertions (`clipboard_text`, `element_label`, `file_sha256`), zero-daemon `flock`/`msvcrt` per-device leases with monotonic fencing tokens, and Human Takeover (`HTTP 423`).

> **Deep Dive:** Read [`docs/architecture.md`](docs/architecture.md) for sequence diagrams, ledger state machines, and driver internals.

---

## Platform and Capability Support

| Target | Runner / Host | Primary Engine(s) | Optional / Fallback Backends | Qualification Status (`v4.2.0`) |
|---|---|---|---|---|
| **Android Phone** | `ubuntu-24.04` (KVM Pixel 6 API 35) | `a11y_daemon` + `daemon_inject` + `AndroidIme` | `uiautomator dump`, `adb input`, Appium (`webdriver-url`) | **Live-Qualified** (Run `46184025389`) |
| **Android Tablet** | `ubuntu-24.04` (Native 2560×1600 AVD) | `a11y_daemon` + `daemon_inject` + `AndroidIme` | `uiautomator dump`, `adb input`, Appium (`webdriver-url`) | **Live-Qualified** (Run `46184025794`) |
| **iPhone Simulator** | `macos-26` (iPhone 17 Pro, iOS 26.5) | `axe_serve` + `UitaXCTestRunner` (`ios_xctest`) | `ios_sim_bridge` *(auto-fallback)*, `axe` one-shot, Appium | **Live-Qualified** (Run `46189716209`) |
| **iPad Simulator** | `macos-26` (iPad Air 13-inch M3) | `axe_serve` + `UitaXCTestRunner` (`ios_xctest`) | `ios_sim_bridge` *(auto-fallback)*, `axe` one-shot, Appium | **Live-Qualified** (Run `46189716183`) |
| **Windows Desktop** | `windows-2025` | Persistent `windows_uia_worker` | One-shot PowerShell UIA | **Live-Qualified** (Run `46184025586`) |
| **macOS Desktop** | `macos-15` | Native `macos_ax` (Cocoa AX) | Screenshot/pixel fallback | **Live-Qualified** (Run `46184025259`) |
| **Linux Desktop** | `ubuntu-24.04` (Xvfb + Openbox) | Persistent `linux_atspi_worker` | One-shot AT-SPI2 | **Live-Qualified** (Run `46184025764`) |
| **Physical Android** | Self-hosted runner / workstation (USB & Wireless ADB) | `a11y_daemon` + ADB discovery (`ro.kernel.qemu` probe) | `uiautomator dump`, Appium (`webdriver-url`) | **Implemented & Unit-Tested** *(not live hardware-qualified in CI)* |
| **Physical iOS** | Self-hosted macOS host (Xcode 15+, `devicectl`) | `UitaXCTestRunner` (`ios-xctest-url`) + `devicectl` | Appium / WDA (`webdriver-url`) | **Implemented & Unit-Tested** *(not live hardware-qualified in CI)* |

> **Important Disclosure:**
> - **Physical devices:** GitHub-hosted runners do not expose physical USB hardware. Discovery, wireless pairing/reconnect, Android authorization, iOS Developer Mode / signing checks, multi-device fail-closed selection, and `IosXCTestDriver` are fully implemented and covered by unit/contract tests (`tests/test_v41_features.py`), but **live execution against physical hardware is not verified in hosted CI**. Follow the reproducible hardware acceptance checklist in [`docs/physical-devices.md`](docs/physical-devices.md).
> - **`ios_sim_bridge` fallback:** The clean-room `ios_sim_bridge` helper falls back automatically to `axe_serve` when private `XCTAccessibilityFramework` selectors differ on newer Xcode runtimes (such as Xcode 26.6 on `macos-26`). Cross-process system sheets (`UIDocumentPickerViewController`) escalate automatically to `UitaXCTestRunner`.
> - **Full command matrix (98 commands across 8 drivers):** Generated directly from source in [`docs/capabilities-matrix.md`](docs/capabilities-matrix.md).

---

## Quick Start

### 1. Add the Action to a GitHub Workflow

Pin **`@v4.2.1`** for reproducible patch releases, use the floating **`@v4`** tag to follow compatible `v4.x` updates automatically, or pin the exact commit SHA listed on the [release page](https://github.com/ui-test-actions/ui-test-actions/releases/tag/v4.2.1) for strict supply-chain pinning.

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
    timeout-minutes: 75
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: Build application
        run: bash ci/build-desktop-app.sh
      - uses: ui-test-actions/ui-test-actions@v4.2.1
        with:
          target: linux
          token-sha256: ${{ inputs.token_sha256 }}
          duration-minutes: '60'
          launch: bash ci/launch-desktop-app.sh
          ready: bash ci/check-desktop-ready.sh
```

Ready-to-copy starter workflows: [`examples/desktop.yml`](examples/desktop.yml) · [`examples/android.yml`](examples/android.yml) · [`examples/ios.yml`](examples/ios.yml)

### 2. Generate a Private Token & Dispatch the Session

Generate a fresh 256-bit token locally. Only its SHA-256 digest is sent to GitHub:

```bash
TOKEN_FILE=$(mktemp)
chmod 600 "$TOKEN_FILE"
TOKEN=$(openssl rand -hex 32)
printf '%s\n' "$TOKEN" > "$TOKEN_FILE"
TOKEN_SHA256=$(printf '%s' "$TOKEN" | openssl dgst -sha256 | awk '{print $NF}')
unset TOKEN

gh workflow run live-ui.yml -f token_sha256="$TOKEN_SHA256"
```

### 3. Download `connection.json` & Connect

Once the runner publishes the `ui-session-*` artifact, download it and connect with any client:

```bash
ARTIFACT=$(gh api "repos/$REPO/actions/runs/$RUN_ID/artifacts" --jq '.artifacts[0].name')
gh run download "$RUN_ID" --repo "$REPO" --name "$ARTIFACT" --dir live-ui

python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" capabilities
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" snapshot --format compact --interactive-only
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" screenshot before.png
```

---

## Developer Interfaces

Every interface shares the same authenticated session protocol, capability schemas, and fail-closed error semantics. See [`docs/quickstart.md`](docs/quickstart.md) for complete runnable recipes covering all workflows (including record & replay, autonomous exploration, multi-device coordination, network fault profiles, device isolation, and Human Takeover).

### Python SDK (`ui_sdk.py`)

```python
from pathlib import Path
from ui_sdk import LiveUI

with LiveUI.open("live-ui/connection.json", token_file) as ui:
    # Token-efficient compact snapshot with @eN refs
    snap = ui.inspect(format="compact", interactive_only=True)["result"]
    snap_id = snap["snapshot_id"]

    # Semantic click + automatic settling + structural diff in one round-trip
    res = ui.click({"label": "Continue"}, settle="fast", return_diff=True)["result"]

    # Explicit structural diff against baseline snapshot
    delta = ui.diff(from_snapshot_id=snap_id, format="compact")["result"]

    # Stability-verified screenshot bound to the current snapshot
    shot = ui.screenshot(wait_stable_ms=150, bind_snapshot=True)
    Path("after.png").write_bytes(shot["png"])

    # Server-side resumable batch (up to 64 steps; completed steps remain applied on later step failure)
    ui.batch([
        {"step_id": "s1", "command": "element.click", "params": {"selector": {"label": "Settings"}}},
        {"step_id": "s2", "command": "ui.settle", "params": {"mode": "fast"}},
        {"step_id": "s3", "command": "element.assert", "params": {"selector": {"label": "Appearance"}, "state": "present"}},
    ], request_id="open-settings-1", policy="stop_on_error")
```

### TypeScript SDK (`sdk/typescript/index.ts`, Node 24+)

```ts
import { writeFile } from "node:fs/promises"
import { UiTestClient } from "./sdk/typescript/index.ts"

const client = await UiTestClient.open({
  sessions: "sessions.json",
  server: "mcp_server.py",
})
try {
  const tree = await client.inspect("android", { format: "compact", interactive_only: true })
  await client.action("android", "element.click", { selector: { label: "Continue" } }, "tap-continue-1")
  await client.settle("android", { mode: "fast", return_format: "diff" })
  await writeFile("after.png", await client.screenshot("android"))
} finally {
  client.close()
}
```

### MCP Server for AI Agents (`mcp_server.py`, MCP `2025-11-25`)

Configure your MCP host (Claude Desktop, Cursor, T3 Code, Codex, custom agent harness) over stdio — zero open local ports, and registry bearer credentials stay out of MCP tool metadata (note: screenshots, clipboard contents, and visible UI results can still expose on-screen secrets):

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

Exposes 18 typed tools: `ui_sessions`, `ui_capabilities`, `ui_inspect`, `ui_diff`, `ui_settle`, `ui_screenshot`, `ui_action`, `ui_batch`, `ui_action_status`, `ui_assert`, `ui_health`, `ui_extend`, `ui_devices`, `ui_reserve_device`, `ui_release_device`, `ui_takeover`, `ui_workflow`, and `ui_coordinate`.

### CLI & Direct HTTP API

```bash
# Single-session CLI (agent.py)
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" settle --mode fast --return-format diff
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" takeover start --reason "Inspecting login"

# Multi-session named registry CLI (ui.py)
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

## Security, Reliability, and Production Readiness

### Architectural Guarantees

| Guarantee | Implementation | Boundary / Notes |
|---|---|---|
| **Session Authentication** | 256-bit client-generated bearer token; runner stores only its `SHA-256` hex digest (`token-sha256`) and verifies constant-time matches on every endpoint. | Token is session-scoped and expires with the job; never pass raw tokens via workflow inputs or logs. |
| **Transport Security** | HTTPS via Cloudflare Quick/Named Tunnels (optional Cloudflare Access service tokens), per-session TLS over private overlays (`private`), or explicit same-runner `127.0.0.1` loopback (`local`). Clients pin `session_id` and reject redirects. | Cloudflare Quick Tunnels have no upstream SLA; use `cloudflare-named` or `private` for persistent lab/CI pipelines. |
| **Action Ledger & Idempotency** | Session-scoped ledger tracks every `request_id` (`running`, `succeeded`, `failed`, `outcome_unknown`). Re-sending the same `request_id` with identical payload replays the stored outcome without re-executing side effects; mismatched payloads fail with **`HTTP 409 request_conflict`**. | Ledger is in-memory per session (cleared on session close). |
| **Dropped-Response Recovery** | On network drop or timeout, callers query `GET /v2/action/{request_id}` (or `ui.recover_action(request_id)`) instead of blindly retrying mutations. | Eliminates duplicate taps, double-submits, and ambiguous client timeouts. |
| **Resumable Batch Execution** | `POST /v2/batch` validates up to 64 steps up front, tracks per-step `step_id` progress, supports `stop_on_error` / `continue_on_error`, and skips already-completed steps on resume. | Earlier completed steps remain applied if a later step fails. |
| **Device Isolation & Takeover** | `device-isolation: '1'` enforces zero-daemon kernel locks (`flock` / `msvcrt`) + atomic `state.json` with strictly monotonic fencing tokens and stale-PID crash recovery. Second callers receive **`HTTP 409 device_in_use`**. Human Takeover drains in-flight mutations and blocks agent mutations with **`HTTP 423 human_takeover_active`** while preserving the lease. | Scope is per host filesystem (`$UITA_STATE_DIR`); cross-host labs coordinate via workflow concurrency or external scheduling. |
| **Sensitive-Data Redaction** | Password inputs are strictly redacted in `tree.snapshot` (children omitted); `trace.start` replaces typed text with named input parameters by default. | Screenshots capture visible screen pixels — always run dedicated test jobs with synthetic test data. |
| **Lifecycle & Fail-Closed Cleanup** | `HoldLease` grants a `360s` bootstrap window for artifact upload, then enforces a `14s` active heartbeat timeout; `action.yml` stops the session immediately on cancel or publish failure and tears down drivers, tunnels, locks, and network profiles cleanly. | Multi-device hosts fail closed when `device` is omitted and >1 eligible device is online. |

### `v5.0.0` Qualification & Upgrade Notes

- **Why `v5.0.0` (Major Release):** Consolidates the new direct PC-free remote physical-device connectivity stack (`remote_device.py`, `ios_remote.py`, `local_connector.py`, `android_phone_relay/`), strict v1+v2 post-release/post-transfer device fencing, stricter header-cardinality & error-redaction boundaries, and full cross-platform audit hardening.
- **Backward Compatibility:** All `v4` workflow inputs and `/v1`/`/v2` API endpoints remain supported (new `action.yml` inputs are strictly optional). Floating tag **`v4` remains untouched** so existing `@v4` consumers are never disrupted; pin **`@v5`** or **`@v5.0.0`** to adopt v5.
- **Automated Verification:** **414/414** Python unit/regression/security/reliability/performance/remote-device tests + mobile-LAN checks + Java/Swift/Obj-C/TypeScript checks. Physical Android & iOS over-the-WAN hardware validation remains documented in [`docs/remote-physical-devices.md`](docs/remote-physical-devices.md#5-physical-hardware-validation-playbook) for real user hardware.

### Historical `v4.2.0` Live Qualification Results

- **Unit & Regression CI:** **176/176** Python unit/regression tests + TypeScript syntax checks + mobile-LAN C/Python checks passing across `ubuntu-24.04`, `windows-2025`, and `macos-15`.
- **7/7 Live Hosted Targets Qualified:** Linux (`46184025764`), Windows (`46184025586`), macOS (`46184025259`), Android Phone (`46184025389`), Android Tablet (`46184025794`), iOS Phone (`46189716209`), and iOS Tablet (`46189716183`).
- **Independent Consumer Verification:** Passed live against both `@v4.2.0` (Run `46191629604`) and floating `@v4` (Run `46191629544`).

---

## Documentation Index

| Guide | What it covers |
|---|---|
| **[Documentation Hub](docs/README.md)** | Complete reading map across all guides and verification artifacts |
| **[Quick Start & Recipes](docs/quickstart.md)** | End-to-end examples for GitHub Actions, SDKs, CLI, HTTP API, MCP, batching, record/replay, exploration, multi-device, isolation, and Human Takeover |
| **[Architecture Guide](docs/architecture.md)** | System diagrams, session lifecycle (`HoldLease`), action ledger, drivers, snapshot/diff/settling engine |
| **[Automation API Reference](docs/automation.md)** | HTTP v1/v2 endpoints, selectors, assertions, structured error codes, and recovery rules |
| **[Capability Matrix (98 Commands)](docs/capabilities-matrix.md)** | Code-generated per-driver support matrix across Android, iOS, Linux, macOS, and Windows |
| **[SDKs, CLI & MCP Guide](docs/clients.md)** | Session registries, `ui.py`, `ui_sdk.py`, `sdk/typescript/index.ts`, and `mcp_server.py` |
| **[Transports Guide](docs/transports.md)** | Cloudflare Quick Tunnel, Cloudflare Named Tunnel + Access, Private TLS overlay, and Local loopback |
| **[Physical Devices Guide](docs/physical-devices.md)** | Physical Android (USB/Wireless ADB) & iOS (`devicectl`/signing/Developer Mode), self-hosted runners, and acceptance checklist |
| **[Benchmarks (`v4.2.0`)](docs/benchmarks-v4.2.0.md)** | Full `v4.2.0` vs `v4.1.1` vs `agent-device` / `Appium` / `Maestro` report + [`v4.1.1` baseline](docs/benchmarks-v4.1.1-baseline.md) |
| **[Multi-Device](docs/multi-device.md) · [Record & Replay](docs/record-replay.md) · [Exploration](docs/exploration.md)** | Synchronized cross-device scenarios, trace export/replay, and agent-led exploration |
| **[Network & Environment](docs/environment.md) · [Mobile LAN](docs/mobile-lan.md) · [Performance](docs/performance.md)** | Isolated link faults, locale/permission testing, P2P LAN testing, and telemetry |
| **[Dashboard](docs/dashboard.md) · [Failure Investigation](docs/failure-investigation.md) · [Troubleshooting](docs/troubleshooting.md)** | Browser inspector, divergence reproduction, and error diagnostics |

---

## Contributing and Security

- **Contributing:** See [`CONTRIBUTING.md`](CONTRIBUTING.md) for local test setup, benchmark reproduction, and PR guidelines.
- **Bug Reports & Feature Requests:** Open an issue using our structured [GitHub Issue Templates](.github/ISSUE_TEMPLATE/).
- **Security Policy:** See [`SECURITY.md`](SECURITY.md) for threat model details and responsible vulnerability disclosure.
