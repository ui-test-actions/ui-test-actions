# Documentation Hub

Welcome to the `ui-test-actions` documentation (`v5.0.0`). Use this map to jump directly to the guide that matches your workflow.

---

## Getting Started

| Guide | Summary |
|---|---|
| **[README](../README.md)** | Project overview, verified `v4.2.0` benchmarks, competitive comparison, platform matrix, and minimal quick start |
| **[Quick Start & Recipes](quickstart.md)** | Step-by-step runnable examples for GitHub Actions, remote connections, Python/TypeScript SDKs, CLI, HTTP API, MCP, compact/diff/settle, batching, record & replay, exploration, multi-device, network faults, device isolation, and Human Takeover |
| **[Starter Workflows](../examples/)** | Copy-paste GitHub Actions templates for [Desktop](../examples/desktop.yml), [Android](../examples/android.yml), [iOS](../examples/ios.yml), plus [TypeScript SDK](../examples/sdk.ts) and [Exploration adapter](../examples/explore_decisions.py) |

## Core Reference & Interfaces

| Guide | Summary |
|---|---|
| **[Architecture Guide](architecture.md)** | End-to-end system topology, session lifecycle & `HoldLease`, action ledger & dropped-response recovery, persistent native drivers, snapshot/diff/settling engine, and device isolation |
| **[Automation API Reference](automation.md)** | HTTP `/v1` and `/v2` endpoints, semantic selectors, assertions, structured error codes, and client recovery contracts |
| **[Clients: CLI, SDKs & MCP](clients.md)** | Named session registries, `ui.py`, Python `LiveUI` / `SessionGroup`, TypeScript `UiTestClient`, and stdio MCP server (`2025-11-25`) |
| **[Code-Generated Capability Matrix](capabilities-matrix.md)** | Exact support table for all 98 commands across Android, iOS Simulator, iOS Physical, Appium, Linux, macOS, and Windows |
| **[Transports Guide](transports.md)** | Cloudflare Quick Tunnel, Cloudflare Named Tunnel + Access, Private TLS overlay (WireGuard/Tailscale), and same-runner loopback (`local`) |

## Advanced Workflows & Platforms

| Guide | Summary |
|---|---|
| **[Remote Physical Device Connectivity](remote-physical-devices.md)** | PC-free direct VPN & E2EE WSS Android relay (`uita-phone-relay`), portable iOS pairing records (`pymobiledevice3`/`idevice`/`go-ios`), and Architecture E local connector fallback |
| **[Physical Android & iOS Devices](physical-devices.md)** | USB & wireless ADB, iOS `devicectl` / signing / Developer Mode, self-hosted runners, and hardware acceptance checklist |
| **[Multi-Device Orchestration](multi-device.md)** | Synchronized 2–8 device scenarios (`coordinate.py`), cross-device value captures, and staged assertions |
| **[Record & Replay](record-replay.md)** | Recording live interactions (`trace.start`/`trace.stop`), parameterized YAML/Python export, and deterministic replay |
| **[Agent-Led Exploration](exploration.md)** | Objective-driven autonomous exploration (`explore.py`) with structured proposals and postcondition verification |
| **[Network & App Environment Testing](environment.md)** | Isolated link faults (latency, jitter, packet loss, rate limits, outages), app locales, and runtime permissions |
| **[Hosted Mobile LAN](mobile-lan.md)** | Peer-to-peer Android ↔ iOS discovery and transfer testing on GitHub-hosted runners |
| **[Performance Telemetry](performance.md)** | Startup, action timing, snapshot breakdown, and native app CPU/memory metrics |
| **[Browser Inspector Dashboard](dashboard.md)** | Optional browser console for monitoring sessions, live screens, and replay history |

## Benchmarks, Diagnostics & Operations

| Guide | Summary |
|---|---|
| **[`v4.2.0` Benchmark & Qualification Report](benchmarks-v4.2.0.md)** | Complete `v4.2.0` vs `v4.1.1` vs `agent-device` / `Appium` / `Maestro` metrics, real `tiktoken` counts, and 7-target qualification |
| **[`v4.1.1` Baseline Benchmark Report](benchmarks-v4.1.1-baseline.md)** | Phase 2 baseline measurements, Cloudflare Quick Tunnel phase breakdown, and root-cause analysis |
| **[Troubleshooting & Diagnostics](troubleshooting.md)** | Diagnosing startup/capture timeouts, `HoldLease`, `409`/`422`/`423` errors, tunnel issues, and physical device setup |
| **[Failure Investigation](failure-investigation.md)** | Retaining private evidence on replay divergence and reproducing failing prefixes |
| **[External Acceptance](external-acceptance.md)** | Independent consumer adoption procedures and verification standards |

## Project Policies & Evidence

- **[Contributing Guide](../CONTRIBUTING.md)** · **[Security Policy](../SECURITY.md)** · **[Releases](https://github.com/ui-test-actions/ui-test-actions/releases)**
- **Raw Benchmark Data:** [`benchmarks/results/v4.1.1-baseline/`](../benchmarks/results/v4.1.1-baseline/) · [`benchmarks/results/v4.2.0/`](../benchmarks/results/v4.2.0/) · **Benchmark Harness:** [`benchmarks/`](../benchmarks/)
- **Historical Verification Evidence:** [`verification/`](../verification/)
