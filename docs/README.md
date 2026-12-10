# Documentation Hub

Welcome to the `ui-test-actions` documentation (`v5.4.0`).

---

## Getting Started

| Guide | Summary |
|---|---|
| **[README](../README.md)** | Project overview, supported platforms, physical iOS over Tailscale, multi-device groups, and quick start |
| **[Quick Start & Recipes](quickstart.md)** | End-to-end recipes for GitHub Actions, SDKs, CLI, HTTP API, MCP, batching, record & replay, exploration, device isolation, and Human Takeover |
| **[Starter Workflows](../examples/)** | Copy-paste templates for [Desktop](../examples/desktop.yml), [Android](../examples/android.yml), [iOS](../examples/ios.yml), [TypeScript SDK](../examples/sdk.ts), and [Exploration adapter](../examples/explore_decisions.py) |
| **[Changelog](../CHANGELOG.md)** | Release history from `v4.2.0` through `v5.2.0` |

## Core Reference & Interfaces

| Guide | Summary |
|---|---|
| **[Architecture Guide](architecture.md)** | Control plane, session lifecycle & `HoldLease`, action ledger, persistent drivers, snapshot/diff/settling engine, and device isolation |
| **[Automation API Reference](automation.md)** | HTTP `/v1` and `/v2` endpoints, semantic selectors, assertions, structured error codes, and client recovery |
| **[Clients: CLI, SDKs & MCP](clients.md)** | Named session registries, `ui.py`, Python `LiveUI` / `SessionGroup`, TypeScript `UiTestClient`, and stdio MCP server (`2025-11-25`) |
| **[Agent Skills](../skills/README.md)** | `SKILL.md` packages for AI agents: [driving a session](../skills/ui-test-actions-drive-session/SKILL.md) (MCP, `ui.py`, SDKs, refs, settle, gestures, Live View, Human Takeover) and [starting CI sessions](../skills/ui-test-actions-ci-sessions/SKILL.md) (desktop, Android, iOS Simulator, iOS on Linux, physical iOS, groups) |
| **[Capability Matrix (99 Commands)](capabilities-matrix.md)** | Code-generated support matrix across all 10 drivers (Android, iOS Simulator AXe & Linux `x86Sim`, Physical iOS Native & XCTest, Appium, Linux, macOS, Windows) |
| **[Transports Guide](transports.md)** | `local`, `private` TLS overlay, Cloudflare Quick Tunnel, and Cloudflare Named Tunnel + Access |

## Platforms & Advanced Workflows

| Guide | Summary |
|---|---|
| **[Remote Physical Devices](remote-physical-devices.md)** | Official Tailscale physical iOS setup (runner-free native iOS 27 `remoteAXService` + hybrid `UitaXCTestRunner`), wireless 6-digit pairing, physical Android ADB & E2EE WSS relay |
| **[Physical Devices (Local / Self-Hosted)](physical-devices.md)** | USB & wireless ADB, iOS `devicectl` / signing / Developer Mode, self-hosted runners, and hardware acceptance checklist |
| **[Multi-Device Orchestration](multi-device.md)** | Single-job 2–6 device session groups (`group/action.yml`), synchronized scenarios (`coordinate.py`), and cross-device assertions |
| **[Record & Replay](record-replay.md)** | Recording live interactions (`trace.start`/`trace.stop`), parameterized export, and deterministic replay |
| **[Agent-Led Exploration](exploration.md)** | Objective-driven autonomous exploration (`explore.py`) with structured proposals and postcondition verification |
| **[Network & App Environment](environment.md)** | Isolated link faults (latency, jitter, packet loss, rate limits, outages), app locales, and runtime permissions |
| **[Hosted Mobile LAN](mobile-lan.md)** | Peer-to-peer Android ↔ iOS discovery and transfer testing on GitHub-hosted runners |
| **[Performance Telemetry](performance.md)** | Startup, action timing, snapshot breakdown, and native app CPU/memory metrics |
| **[Live View](live-view.md)** | Watch any session's screen live in a browser or SDK, multi-device walls, and Human Takeover input |
| **[Browser Inspector Dashboard](dashboard.md)** | Optional loopback browser console for live screens, sessions, and replay history |

## Diagnostics & Operations

| Guide | Summary |
|---|---|
| **[Troubleshooting & Diagnostics](troubleshooting.md)** | Diagnosing startup/capture timeouts, `HoldLease`, `409`/`422`/`423` errors, tunnel issues, and physical device setup |
| **[Failure Investigation](failure-investigation.md)** | Retaining private evidence on replay divergence and reproducing failing prefixes |
| **[External Acceptance](external-acceptance.md)** | Independent consumer adoption procedures and verification standards |
| **[Archived `v4.2.0` Benchmark Report](benchmarks-v4.2.0.md)** | Historical `v4.2.0` benchmark methodology and raw dataset index ([`benchmarks/`](../benchmarks/)) |

## Project Policies

- **[Security Policy](../SECURITY.md)** · **[Contributing Guide](../CONTRIBUTING.md)** · **[Releases](https://github.com/ui-test-actions/ui-test-actions/releases)**
