# Competitive Benchmark Report — `v4.1.1` Baseline

This report documents genuine, reproducible competitive benchmarks executed on GitHub-hosted runners comparing **`ui-test-actions v4.1.1`** (`3711191`) against **`agent-device` v0.21.44**, **`Appium` 4.0.2** (`uiautomator2` 10.4.1 / `xcuitest` 13.8.4), and **`Maestro` 2.13.0**.

Raw JSON measurements are archived in [`benchmarks/results/v4.1.1-baseline/`](../benchmarks/results/v4.1.1-baseline/), and all benchmark scripts are in [`benchmarks/`](../benchmarks/).

---

## 1. Environment & Methodology

- **Strict apples-to-apples separation:**
  - All competitor comparisons run **`ui-test-actions` in runner-local mode (`transport: local`)** on the **exact same runner OS, hardware, booted emulator/simulator, and application binary** as `agent-device`, `Appium`, and `Maestro`.
  - **Remote Cloudflare Quick Tunnel** latency is profiled separately with full per-phase timing (`dns_ms`, `tcp_ms`, `tls_ms`, `ttfb_ms`, `read_ms`, `parse_ms`, `server_extract_ms`) so tunnel RTT is never conflated with local driver performance.
- **Test applications:**
  - **Android (`ubuntu-24.04`, 4 vCPU, 15.6 GB RAM, KVM Pixel 6 API 35, `1080x2400 @ 420dpi`):** NativeCmpKit Showcase APK (`io.github.apdelrahman1911.nativecmpkit.sample`, animations disabled).
  - **iOS (`macos-26`, arm64, 3 vCPU, 7.0 GB RAM, Xcode 26.6, iPhone 17 Pro Simulator):** NativeCmpKit Showcase `.app` (`io.github.apdelrahman1911.nativecmpkit.sample`).
  - **Linux Desktop (`ubuntu-24.04`, Xvfb + openbox + AT-SPI2):** Real GTK3 `mousepad` text editor.
  - **Windows Desktop (`windows-2025`, 4 vCPU, AMD64):** Native Windows UI fixture.
  - **macOS Desktop (`macos-15`, arm64, 3 vCPU, 7.0 GB RAM):** Native macOS UI fixture.
- **Token measurement:** Exact token counts computed with real `tiktoken` (`cl100k_base` and `o200k_base`) on actual captured payloads (zero character-count approximations).
- **Workflow runs:** `46180790798` (`ui-test-actions v4.1.1` runner-local across all 5 targets), `46178827739` (competitors across Android, iOS, Desktop), `46177953878` (remote Android Cloudflare Quick Tunnel profile), `46177953761` (remote macOS Cloudflare Quick Tunnel profile).

---

## 2. Android Competitive Results (`ubuntu-24.04`, Pixel 6 API 35 KVM, Showcase APK)

### 2.1 Latency & Resource Footprint (all runner-local, `ms`, lower is better)

| Metric | `ui-test-actions v4.1.1` (local) | `agent-device` v0.21.44 | `Appium 4.0.2` (`uiautomator2` 10.4.1) | `Maestro` 2.13.0 |
|---|---:|---:|---:|---:|
| Cold startup | 20,311 ms *(builds + installs daemon APK)* | 9,111 ms | **5,466 ms** | 5,967 ms |
| Warm attach / startup | **83.1 ms** | 417.5 ms | 505.8 ms | N/A (CLI per call) |
| Native driver extract p50 / p95 | 56.0 / 128.3 ms | N/A | N/A | N/A |
| Full snapshot p50 / p95 (`N=15`) | 124.0 / 240.9 ms | 497.6 / 638.7 ms | **30.0 / 46.1 ms** | 5,580.3 / 5,764.2 ms *(N=8)* |
| Compact snapshot fresh p50 / p95 | **109.9 / 187.9 ms** | 402.1 / 500.0 ms | Unsupported | Unsupported |
| Compact snapshot warm p50 | **46.3 ms** | N/A | Unsupported | Unsupported |
| Diff p50 (`N=15`) | **47.9 ms** | 394.7 ms | Unsupported | Unsupported |
| Element lookup p50 (`N=15`) | 48.9 ms | 996.7 ms | **44.4 ms** | N/A |
| Click / tap p50 (`N=10`) | **44.6 ms** | 441.6 ms | 79.7 ms | N/A |
| Scroll / swipe p50 (`N=5`) | 2,142.6 ms | 786.0 ms | **410.0 ms** | N/A |
| Screenshot capture p50 (`N=5`) | 350.6 ms | 655.9 ms | **276.3 ms** | N/A |
| Settling p50 (`N=5`) | **80.8 ms** | N/A | Unsupported | Built-in implicit |
| Action → stable observation p50 | 173.1 ms | 1,216.7 ms | **102.1 ms** *(no settle)* | N/A |
| 6-step workflow p50 (`N=3`) | *(harness selector arg fix pending)* | 10,408 ms | **9,261 ms** | 24,905 ms |
| Server/daemon RSS memory | **38.4 MB** | 261.0 MB | 138.9 MB | Per-call JVM |

### 2.2 Android Token Consumption (real `tiktoken`: `cl100k_base` / `o200k_base`)

| Observation Payload | `ui-test-actions v4.1.1` | `agent-device` v0.21.44 | `Appium 4.0.2` (XML `/source`) | `Maestro` 2.13.0 (`hierarchy`) |
|---|---:|---:|---:|---:|
| Full snapshot | 21,362 / 21,492 (70.6 KB) | **418 / 419** (1.6 KB text) | 8,131 / 8,182 (32.0 KB) | 14,408 / 14,371 (82.1 KB) |
| Compact snapshot | 1,231 / 1,233 (4.1 KB JSON) | **266 / 267** (1.1 KB text) | Unsupported (8,131) | Unsupported (14,408) |
| Diff snapshot (unchanged/small delta) | **147 / 147** (436 B) | 357 / 358 (1.1 KB) | Unsupported | Unsupported |
| 5× repeated observations (compact + 4 diffs) | **1,819 / 1,821** | ~1,694 | 40,655 | 72,040 |
| 6-step workflow total observations | 7,909 *(vs 49,534 full = −84.0%)* | **839 / 841** | 26,354 / 26,506 | 72,040 / 71,855 *(5× equiv)* |

---

## 3. iOS Simulator Competitive Results (`macos-26`, iPhone 17 Pro, Xcode 26.6, Showcase `.app`)

| Metric | `ui-test-actions v4.1.1` (local `axe_serve`) | `agent-device` v0.21.44 | `Appium 4.0.2` (`xcuitest` 13.8.4 / WDA) | `Maestro` 2.13.0 |
|---|---:|---:|---:|---:|
| Cold startup | **60,867 ms** | >90,000 ms *(timed out building runner)* | 140,942 ms *(builds WDA)* | 47,855 ms |
| Warm attach / startup | **344.3 ms** | N/A *(cold timeout)* | 641.6 ms | N/A |
| Native driver extract p50 / p95 | 441.2 / 1,180.6 ms | N/A | N/A | N/A |
| Full snapshot p50 / p95 (`N=15`) | **444.2 / 1,185.0 ms** | N/A | 465.1 / 813.8 ms | 30,437.6 / 55,516.2 ms |
| Compact snapshot fresh p50 / p95 | 818.1 / 1,692.9 ms | N/A | Unsupported | Unsupported |
| Compact snapshot warm p50 | **241.7 ms** | N/A | Unsupported | Unsupported |
| Diff p50 (`N=15`) | **157.2 ms** | N/A | Unsupported | Unsupported |
| Element lookup p50 (`N=15`) | 227.1 ms | N/A | **59.0 ms** | N/A |
| Click / tap p50 (`N=10`) | 639.0 ms | N/A | **397.7 ms** | N/A |
| Screenshot capture p50 (`N=5`) | 1,475.8 ms | N/A | **173.4 ms** | N/A |
| Action → stable observation p50 | 2,296.9 ms | N/A | **847.4 ms** *(no settle)* | N/A |
| Server/daemon RSS memory | **21.9 MB** | N/A | 117.4 MB | Per-call JVM |
| Full snapshot tokens (`cl100k_base`) | 12,644 (34.0 KB) | N/A | **3,572** (14.6 KB) | 8,786 (48.6 KB) |
| Compact snapshot tokens (`cl100k_base`) | **2,248** (6.0 KB) | N/A | Unsupported | Unsupported |
| Diff snapshot tokens (`cl100k_base`) | **148** (436 B) | N/A | Unsupported | Unsupported |

---

## 4. Desktop Results (`ui-test-actions v4.1.1` runner-local vs Competitors)

| Metric | Linux (`ubuntu-24.04`, GTK3 `mousepad`) | Windows (`windows-2025`, UIA) | macOS (`macos-15`, AX) |
|---|---:|---:|---:|
| `ui-test-actions` native extract p50 / p95 | 174.9 / 190.8 ms | **344.0 / 359.3 ms** *(bottleneck!)* | **6.39 / 16.39 ms** |
| `ui-test-actions` full snapshot p50 | 179.1 ms | 349.1 ms | **7.49 ms** |
| `ui-test-actions` compact fresh p50 | 170.6 ms | 348.9 ms | **6.78 ms** |
| `ui-test-actions` click p50 | 11.1 ms | 7.1 ms | **1.32 ms** |
| `ui-test-actions` screenshot p50 | 213.5 ms | 390.6 ms | **77.7 ms** |
| `ui-test-actions` RSS memory | 43.9 MB | 47.3 MB | 83.3 MB |
| `ui-test-actions` full → compact tokens (`cl100k`) | 20,145 → **592** *(−97.1%)* | 478 → **250** | 555 → **314** |
| `agent-device` v0.21.44 | Missing system `gi` in default venv / env | **Unsupported** | Timed out (>45s) on cold `snapshot -i` |
| `Maestro` 2.13.0 | **Unsupported** | **Unsupported** | **Unsupported** |

---

## 5. Remote Cloudflare Quick Tunnel Lifecycle Profile (`v4.1.1`)

Measured from the remote controller against live `v4.1.1` hosted sessions (`N=12` per mode):

| Phase (`p50`) | Android Remote (`v4.1.1` `urllib` new conn) | Android Remote (Persistent Keep-Alive) | macOS Remote (`v4.1.1` `urllib` new conn) | macOS Remote (Persistent Keep-Alive) |
|---|---:|---:|---:|---:|
| DNS lookup | 1.8 ms | **0.0 ms** | 2.3 ms | **0.0 ms** |
| TCP connect | 0.2 ms | **0.0 ms** | 0.4 ms | **0.0 ms** |
| **TLS handshake** | **390.9 ms (65%)** | **0.0 ms** | **389.8 ms (65%)** | **0.0 ms** |
| HTTP TTFB (tunnel + origin + driver) | 211.3 ms | 218.2 ms | 178.6 ms | 176.9 ms |
| Response read + JSON parse | 0.5 ms | 0.4 ms | 0.4 ms | 0.2 ms |
| Server native `extract_ms` | 15.0 ms | 15.0 ms | 6.4 ms | 10.6 ms |
| **Total E2E compact warm p50** | **601.4 ms** | **218.6 ms (−63.6%, 2.75×)** | **551.2 ms** | **177.9 ms (−67.7%, 3.10×)** |
| **Total E2E compact fresh p50** | **656.8 ms** | **~235 ms** | **601.2 ms** | **189.7 ms (−68.4%, 3.17×)** |
| **Total E2E full fresh p50** | **887.9 ms** | *(~260 ms with gzip)* | — | — |

---

## 6. Root-Cause Investigation & Ranked Phase 3 (`v4.2.0`) Optimization Roadmap

Every dimension where a competitor beat `ui-test-actions v4.1.1` was traced directly to source code:

1. **P0 — Remote HTTP Transport (65% of remote latency = 390 ms TLS handshake per call):**
   - `agent.py` uses `urllib.request.urlopen()`, creating a new TCP+TLS connection on every call, while `session.py` defaults to `HTTP/1.0` (`Connection: close`) without `TCP_NODELAY` or `gzip`.
   - **Fix:** Implement thread-safe persistent HTTP/1.1 keep-alive connection pooling + `TCP_NODELAY` + `gzip` response compression in `agent.py`, `session.py`, and `sdk/typescript/src/client.ts` while preserving fail-closed dropped-response recovery (`/v2/action/{request_id}`).
2. **P0 — iOS Simulator Snapshot & Screenshot Latency (`444–818 ms` snapshot, `1,476 ms` screenshot vs Appium `465 ms` / `173 ms`):**
   - `ios_axe.py` relies on `AXe` (`axe serve` / `axe oneshot`) and Pillow `Image.Resampling.LANCZOS` re-encoding on 3× Retina PNGs. Studying `agent-device`'s MIT-licensed `apple/snapshot-bridge/` (adapted from Meta `idb` v1.5.2) shows direct `XCTAccessibilityFramework` (`userTestingSnapshotForElement:options:error:`) inside the Simulator via a tiny `clang`-compiled Objective-C helper over a persistent Unix domain socket takes **~25–60 ms**.
   - **Fix:** Implement clean-room `ios_sim_bridge` (compiled lazily via `xcrun --sdk iphonesimulator clang`) with automatic fallback to `UitaXCTestRunner` / `AXe` for cross-process sheets (`UIDocumentPickerViewController`, `SafariViewService`, `scope="all"`), plus fast PNG resize (`BILINEAR` + `compress_level=1`).
3. **P0 — Windows UIA (`344 ms` extract) & Linux AT-SPI (`175 ms` extract) Process-Spawn Overhead:**
   - `desktop_driver.py` spawns a fresh `powershell.exe` + loads `.NET UIAutomationClient` on every Windows snapshot and spawns `/usr/bin/python3 desktop_driver.py --atspi` on every Linux snapshot.
   - **Fix:** Replace both with persistent background stdin/stdout worker processes (`WINDOWS_TREE_SERVER` and `--atspi-serve`) with auto-restart and clean teardown.
4. **P1 — Android Native Input & Snapshot Overhead (`2,143 ms` swipe, `124 ms` full snapshot vs Appium `410 ms` / `30 ms`):**
   - `mobile_driver.py` spawns `adb shell input swipe` / `keyevent` subprocesses instead of injecting events directly inside the already-running persistent `DaemonInstrumentation` (`UiAutomation.injectInputEvent`), and `a11y_daemon` skips socket reuse or pays unnecessary `clearCache()` on every call.
   - **Fix:** Add native `tap`, `swipe`, and `key` commands directly inside `DaemonInstrumentation.java` via `UiAutomation.injectInputEvent` over the persistent `TCP_NODELAY` socket, and eliminate redundant per-call overhead.
5. **P1 — Token Efficiency (`1,231` tokens JSON compact vs `agent-device` `266` tokens text; Linux `diff` regression):**
   - `snapshot_engine.py` compact JSON emits verbose keys and `diff` on Linux fell back to full recovery (`15,955` tokens) due to unstable AT-SPI IDs.
   - **Fix:** Stabilize Linux AT-SPI identity keys for diffs, add a terse `format="outline"` / compact pruning option (`@e1 [button] "Ok"`) alongside backward-compatible lean JSON `format="compact"`, and trim null/default fields.
