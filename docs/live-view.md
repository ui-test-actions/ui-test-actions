# Watch a session live

Every session can show its screen live in a browser while it runs. This works for desktop runners (Linux, Windows, macOS), Android emulators and devices, iOS Simulators (CoreSimulator on macOS and `x86Sim` on Linux), remote physical iOS sessions (serialized with automation commands), and Appium/WebDriver sessions. The session page, the local dashboard, the Python SDK and the HTTP/WebSocket API all use the same stream. Capture runs only while someone watches.

## Open a live view

| Where | How |
| --- | --- |
| Session page | Open the session URL in a browser and paste the session token. The token stays in the page's memory and is sent only in the `Authorization` header. |
| Dashboard (one or many devices) | `python3 ui.py --sessions sessions.json watch` serves the [dashboard](dashboard.md) on loopback and opens it. Select a device and press **Live view**. **Watch all** shows every seat of a [session group](multi-device.md) side by side. |
| Python | `LiveUI.watch()` yields frames; `LiveUI.live_frame()` waits for one. |
| HTTP | `GET /v2/live/frame` (below). |

```python
from pathlib import Path
from ui_sdk import SessionGroup

ui = SessionGroup.open(Path("sessions.json")).device("android")
for meta, image in ui.watch(edge=960, fps=4, seconds=10):
    Path(f"frame-{meta['seq']}.jpg").write_bytes(image)
```

```bash
python3 ui.py --sessions sessions.json watch            # opens the browser
python3 ui.py --sessions sessions.json watch --no-browser --port 8765 --history ./ui-history
```

## Settings

| Input | Default | Meaning |
| --- | --- | --- |
| `live-view` | `true` | Allow authenticated viewers. Set `false` to reject every live request with `404 live_disabled`. |
| `live-max-viewers` | `4` | Concurrent viewers per session (1–8). Another viewer receives `429 live_viewers_full`. |
| `live-cpu-percent` | `10` | Share of one CPU core that encoding may use (1–50). The capture rate drops to stay inside it. |

Session groups accept the same settings per seat as `live_view`, `live_max_viewers`, and `live_cpu_percent`.

## How it works

- **No viewer, no work.** A session starts no thread, process, or buffer for live view until an authenticated viewer waits for a frame. Capture stops about 1.5 s after the last viewer stops asking. The frame and encoder memory are then released. A browser tab that is hidden stops asking at once.
- **Latest frame wins.** A viewer has one request in flight. Each request names the last frame it drew, and the session answers with the next newer frame or an empty `idle` reply after `wait` milliseconds. A slow link receives fewer, newer frames and never a backlog.
- **Only changes travel.** Unchanged screens are not encoded or sent. A small change is sent as a JPEG of the changed rectangle (aligned to 16 px), and a change over 40% of the screen as a full frame. Frames are scaled to the largest size any current viewer asked for (`edge`, 160–1920 px).
- **Paced by cost.** The interval between captures is the largest of the requested frame rate, the backend's minimum, the capture time divided by the backend's duty share, and the encoding CPU time divided by `live-cpu-percent`. It also slows down on static screens and backs off after capture errors.
- **Automation first.** Backends whose captures must not overlap commands (XCTest runners, WebDriver, x86Sim) take the session's command lock for each frame. A command that arrives during a frame waits for that frame instead of receiving `429 session_busy`. While it waits, no new frame starts. Backends that capture beside commands (desktop, Android, AXe Simulator) lower their frame rate while a command runs.
- **Bounded.** A session serves at most `live-max-viewers` viewers and twice that many live requests, including responses still being written to slow readers. Each response write times out after 25 s. A viewer that has not polled for 6 s stops counting toward the limit.

| Backend | Live capture | Shares the command lock |
| --- | --- | --- |
| Linux desktop | Native X11 (`x11_native`, `XGetImage`/`XShm`) with Pillow `ImageGrab` fallback, no PNG encoding | No |
| Windows desktop | Native Win32 GDI (`win32_capture`) with Pillow `ImageGrab` fallback, no PNG encoding | No |
| macOS desktop | Quartz `CGDisplayCreateImage` with CoreGraphics downscale (fallback `screencapture`) | No |
| Android emulator / device | Hardware daemon JPEG (`DaemonInstrumentation`) when attached; otherwise raw `screencap` framebuffer on emulators or `screencap -p` | No |
| iOS Simulator (AXe) | `simctl io screenshot --type=jpeg -` streamed from stdout (temp-file fallback) | No |
| iOS Simulator (XCTest runner) | Runner JPEG at the viewer's scale | Yes |
| Linux `x86Sim` | `x86sim screenshot` without the accessibility pass | Yes |
| Remote physical iOS | `ScreenCaptureService` / hybrid runner JPEG (`min_interval: 0.5 s`, `duty: 0.25`) | Yes |
| Appium / WebDriver | WebDriver screenshot | Yes |

Remote physical iOS serializes each live capture behind the session's command lock (`exclusive: true`, `min_interval: 0.5 s`, `duty: 0.25`) so live frames never contend with automation over `UserspaceRsdTunnel`. Any backend that opts out (`live_unsupported`) returns `422 unsupported_command` and starts no capture.

## Element bounds

**Element bounds** draws the boxes and `@e` references from the latest `tree.snapshot` over the frame. It reads the cached snapshot and never takes a new one. Password field names are blank. The view refreshes the boxes when a new snapshot generation appears.

## Human Takeover input

Viewers watch by default. Pointer and keyboard input from the browser is accepted only while the viewer holds [Human Takeover](automation.md): press **Take over** (which calls `takeover.start`), then click, drag or type on the screen. Automation commands receive `423 human_takeover_active` meanwhile. **Release** (or closing the page) ends the hold.

`POST /v2/live/input` requires the hold's `hold_id` and an active hold in the device's takeover state. Input without them returns `423 takeover_required` or `423 takeover_expired`. Gestures are applied as `pointer.click`, `pointer.drag` (or `pointer.swipe`), `text.insert` and `keyboard.press` where the backend offers them, and are recorded in an active interaction trace.

## HTTP API

All live endpoints require the session's bearer token in the `Authorization` header. Tokens in the query string are not accepted.

| Endpoint | Purpose |
| --- | --- |
| `GET /v2/live/frame?viewer=&after=&edge=&fps=&wait=&delta=&tiles=&codec=` | Wait up to `wait` ms (0–10000) for a frame newer than `after`. `viewer` is 8–64 characters from `[A-Za-z0-9_-]`, `fps` 1–15, `delta=0` asks for full frames only, `tiles=1` enables dirty-tile encoding, and `codec=webp` requests WebP when supported (`GET /v2/capabilities` advertises `live.codecs`). Returns `application/vnd.uita.live-frame`. |
| `POST /v2/live/ws-ticket` `{}` | Mint a short-lived, single-use WebSocket upgrade ticket for browsers that cannot send `Authorization` on WebSocket handshakes (optional JSON body up to 4,096 bytes). |
| `GET /v2/live/ws?viewer=&ticket=&edge=&fps=&delta=&tiles=&codec=` | Upgrade an authenticated viewer (Bearer header or single-use `ticket`) to an ACK-windowed RFC 6455 binary live stream delivering `ULF1` frame containers. Viewers send JSON `{"ack", "edge", "fps"}` control frames. |
| `POST /v2/live/leave` `{"viewer": "..."}` | Stop counting a viewer. Its waiting request returns at once. |
| `GET /v2/live/status` | Viewers, capture state, frame rate, and counters (captures, unchanged, frames, deltas, errors, bytes sent, capture CPU). |
| `GET /v2/live/overlay` | Element bounds from the cached snapshot. `404 overlay_missing` before the first snapshot. |
| `POST /v2/live/input` | Takeover input: `{"hold_id", "action": "click", "x", "y"}`, `"drag"` with `end_x`, `end_y`, `duration_ms`, `"text"` with `text`, or `"key"` with `keys`. |

A frame container is `ULF1`, a 4-byte big-endian header length, a JSON header, and the image bytes. The header has `seq`, `kind` (`key`, `delta` or `idle`), `status`, `sw`/`sh` (the screen size in input coordinates), `fw`/`fh` (the encoded frame size), `mime`, `cap_ms` (capture time), `age_ms`, `wait_ms`, `fps`, `takeover`, and `gen` (snapshot generation). A `delta` also has `base` (the frame it applies to) and `x`, `y`, `w`, `h`. `live.decode_frame()` and the browser module `/live.js` (`parseFrame`) read it.

## Security

- The session page and `/live.js` contain no secrets. Every frame, status, overlay, leave and input request is checked against the session's SHA-256 token digest in constant time.
- Browsers send the token only in the `Authorization` header, so it never appears in URLs, browser history, or access logs. The session does not write access logs.
- The dashboard keeps each seat's token in its local Python process. The browser receives a separate loopback dashboard key in the URL fragment, which is not sent to any server. Under GitHub Actions the dashboard masks that key in the log. Each seat keeps its own port and token.
- Treat a live screen like a screenshot: it shows whatever the app displays.

## Measured cost

Measured by [`verification/live_view_benchmark.py`](../verification/live_view_benchmark.py) in the [live view workflow](../.github/workflows/live-view.yml) on GitHub-hosted runners against the real desktop capture backend with an animated window. CPU is a share of one core for the whole session process.

| Runner | Phase | CPU | Memory | Frame rate | Latency p50 / p95 | Bandwidth | `/v2` command p50 / p95 / max |
| --- | --- | --- | --- | --- | --- | --- | --- |
| ubuntu-24.04 (Xvfb 1280×800) | No viewer | 0.17% | 42.2 MiB | – | – | – | 0.9 / 1.0 / 1.0 ms |
| | 1 viewer, 960 px, 10 fps | 3.99% | 62.4 MiB | 10.1 fps | 4.5 / 4.6 ms | 139 kb/s | – |
| | 4 viewers + commands every 100 ms | 5.80% | 62.7 MiB | 10.1 fps | 4.8 / 5.8 ms | 145 kb/s each | 0.8 / 0.9 / 1.5 ms |
| | 1 thumbnail, 360 px, 1 fps | 0.58% | 62.7 MiB | 1.2 fps | 3.6 / 3.6 ms | 16 kb/s | – |
| | After the last viewer | 0.08% | 62.7 MiB | – | – | – | 0.9 / 0.9 / 2.1 ms |
| windows-2025 (1024×768) | No viewer | 0.0% | 45.8 MiB | – | – | – | 0 / 15 / 16 ms |
| | 1 viewer, 960 px, 10 fps | 6.09% | 43.3 MiB | 7.4 fps | 31 / 63 ms | 150 kb/s | – |
| | 4 viewers + commands every 100 ms | 6.40% | 44.1 MiB | 7.9 fps | 32 / 63 ms | 134 kb/s each | 0 / 31 / 47 ms |
| | 1 thumbnail, 360 px, 1 fps | 1.05% | 44.6 MiB | 1.1 fps | 31 / 78 ms | 45 kb/s | – |
| | After the last viewer | 0.12% | 43.1 MiB | – | – | – | 0 / 0 / 16 ms |
| macos-15 (1024×768) | No viewer | 0.16% | 74.9 MiB | – | – | – | 1.4 / 3.6 / 52.9 ms |
| | 1 viewer, 960 px, 10 fps | 5.85% | 107.0 MiB | 6.5 fps | 25 / 58 ms | 110 kb/s | – |
| | 4 viewers + commands every 100 ms | 5.60% | 108.1 MiB | 6.8 fps | 15 / 26 ms | 100 kb/s each | 1.3 / 3.3 / 20.5 ms |
| | 1 thumbnail, 360 px, 1 fps | 0.78% | 108.1 MiB | 1.1 fps | 14 / 30 ms | 22 kb/s | – |
| | After the last viewer | 0.24% | 107.7 MiB | – | – | – | 1.2 / 2.4 / 4.6 ms |

Every run started no capture thread and made no capture before the first viewer, stopped capturing after the last viewer left, and had no failed or busy `/v2` command. About 99% of the frames were deltas. Four viewers share one capture, so the cost rises little over one viewer. Latency is the age of the frame when it reached the viewer, including capture and encoding. The resident memory that remains after watching is the Pillow code and allocator memory kept by the process; it does not grow with more viewers or longer watching. Windows timings have a 15.6 ms clock resolution. A full-size live frame matched a same-moment screenshot with a mean per-channel difference of 0.0 (Linux), 0.65 (macOS) and 4.17 (Windows, JPEG on a photo wallpaper) out of 255.

Run: [live view workflow run 48455183322](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48455183322).

### Other backends

Each backend has its own workflow. Every one of them fails on a correctness check, never on a slow number:

- No capture before a viewer.
- Capture stops after the last viewer.
- No `/v2` command fails as `session_busy`, 503 or 504 because of live view.
- Frames arrive.

CPU is a share of one core for the session's Python process only; emulators, simulators, Appium, AXe and the XCTest runner are separate processes. Frame age is the frame's age when it reached the viewer. A screen that does not change sends no new frames, so a still screen reads as a low frame rate.

**Android emulator** (ubuntu-24.04, API 35, 320×640, raw framebuffer to JPEG; [run 48467212260](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48467212260)). Commands are tree reads, taps, text and swipes. Their p95 of about 2.1 s is text insertion through the test IME, with or without a viewer.

| Phase | CPU | Memory | Frame rate | Frame age p50 / p95 | Bandwidth | Command p50 / p95 |
| --- | --- | --- | --- | --- | --- | --- |
| No viewer | 0.10% | 39.0 MiB | – | – | – | – |
| Commands, no viewer | 0.71% | 39.2 MiB | – | – | – | 284 / 2162 ms |
| 1 viewer, still screen | 0.84% | 46.9 MiB | 0.3 fps | 149 / 149 ms | 13 kb/s | – |
| 1 viewer + commands | 1.12% | 47.8 MiB | 1.2 fps | 133 / 215 ms | 121 kb/s | 124 / 2098 ms |
| 4 viewers + commands | 1.32% | 48.5 MiB | 1.0 fps each | 137 / 164 ms | 99 kb/s | 104 / 2116 ms |
| After the last viewer | 0.10% | 45.6 MiB | – | – | – | – |

The same run checked that:

- A fifth viewer received `429 live_viewers_full`.
- The raw framebuffer decoded to JPEG frames.
- A session without Pillow sent PNG frames.
- In a two-seat [session group](multi-device.md) (this emulator and an Xvfb desktop):
  - Each seat rejected the other seat's token with 401.
  - The dashboard relay delivered 5.7 fps to each seat over three connections.
  - The relay process used 1.8% CPU and 42 MiB.
  - Relay round trips were 392 / 738 ms p50 / p95 for the emulator and 9 / 15 ms for the desktop.

**Appium / WebDriver** (UiAutomator2 on the same emulator; [run 48467212393](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48467212393)). WebDriver capture takes the command lock for each frame, and commands never received `session_busy`.

| Phase | CPU | Memory | Frame rate | Frame age p50 / p95 | Bandwidth | Command p50 / p95 |
| --- | --- | --- | --- | --- | --- | --- |
| No viewer | 0.0% | 37.2 MiB | – | – | – | – |
| Commands, no viewer | 0.81% | 37.3 MiB | – | – | – | 449 / 1012 ms |
| 1 viewer | 1.25% | 42.5 MiB | 2.2 fps | 24 / 27 ms | 31 kb/s | – |
| 1 viewer + commands | 1.48% | 43.9 MiB | 1.9 fps | 35 / 70 ms | 181 kb/s | 111 / 967 ms |
| 4 viewers + commands | 2.23% | 45.2 MiB | 8.4 fps in total | 31 / 43 ms | 241 kb/s in total | 91 / 474 ms |
| After the last viewer | 0.0% | 43.7 MiB | – | – | – | – |

The same workflow drives the session page and the dashboard in headless Chrome on ubuntu-24.04, windows-2025 and macos-15, and checked that:

- No token reached a request URL.
- The `#access=` fragment never reached the server.
- A hidden tab stopped capture within 3.5 s, and frames resumed when it became visible.
- Input without Human Takeover showed "Press Take over before sending input to this device."
- With takeover, a click, typed text, Enter, Backspace and ArrowLeft reached the device; after release, input was rejected again.
- Twenty rapid focus switches in **Watch all** caused no console errors and held at most three frame requests.

**Linux x86Sim, synthetic** ([run 48467502540](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48467502540)). Hosted runners have no x86Sim, so [`verification/fake_x86sim.py`](../verification/fake_x86sim.py) answers the exact CLI calls of the real `X86Sim` backend with a 393×852 animated framebuffer. These numbers measure the session's side of the path, not x86Sim itself.

| Phase | CPU | Memory | Frame rate | Command p50 / p95 |
| --- | --- | --- | --- | --- |
| No viewer | 0.0% | 37.8 MiB | – | – |
| Commands, no viewer | 0.50% | 38.1 MiB | – | 24 / 116 ms |
| 1 viewer | 1.92% | 40.2 MiB | 3.9 fps | – |
| 1 viewer + commands | 2.15% | 40.5 MiB | 3.6 fps | 25 / 118 ms |
| 4 viewers + commands | 3.13% | 43.4 MiB | 15.9 fps in total | 1.7 / 60 ms |
| 150 ms screenshots | 0.62% | 43.5 MiB | 1.4 fps | – |
| Injected capture failures | 0.50% | 41.3 MiB | 0.2 fps | – |
| Recovered | 1.94% | 43.8 MiB | 3.9 fps | – |
| After the last viewer | 0.33% | 43.8 MiB | – | – |

Live frames ran only `x86sim screenshot`, never the accessibility pass. Capture failures backed off without calling the backend's recovery, and frames resumed with status `ok` once screenshots worked again.

**iOS Simulator, AXe and XCTest** ([run 48471720494](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48471720494), macos-15, iPhone simulator at 402×874 points). Both drivers ran the same phases against the same app. Frame rate counts new frames only: the capture thread skips unchanged screens, and the simulator screen was static for most of each phase, so frame rates are low by design. Frame age is shown only for phases where a viewer received a changed frame during a command.

| Phase | AXe CPU | AXe memory | AXe frames | AXe command p50 / p95 | XCTest CPU | XCTest memory | XCTest frames | XCTest command p50 / p95 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Idle, no viewer | 0.27% | 25.5 MiB | – | – | 0.28% | 26.5 MiB | – | – |
| Commands, no viewer | 1.09% | 55.1 MiB | – | 725 / 10666 ms | 0.63% | 20.4 MiB | – | – |
| 1 viewer | 0.61% | 29.1 MiB | 0.07 fps, 9 kb/s | – | 1.05% | 26.4 MiB | 0.07 fps, 10 kb/s | – |
| 1 viewer + commands | 1.35% | 61.0 MiB | 0.13 fps, frame age 2.3 s | 1943 / 9126 ms | 1.22% | 24.5 MiB | 0.07 fps | 8907 / 10616 ms |
| 4 viewers + commands | 1.55% | 58.3 MiB | 0.24 fps in total | 1502 / 6438 ms | 2.09% | 61.5 MiB | 0.52 fps in total, frame age 2.9 s | 2512 / 9463 ms |
| System sheet + 1 viewer | 0.55% | 25.4 MiB | 0.44 fps | 1945 / 19429 ms | 1.08% | 25.6 MiB | – | – |
| After the last viewer | 0.26% | 23.6 MiB | – | – | 0.76% | 28.8 MiB | – | – |

The commands are simulator round trips (launch, tap, typed text, read-back), so their latency is dominated by the simulator and the driver, not by live view; command latency with viewers stayed within the no-viewer range. Typed text read back exactly in every phase on both drivers. The AXe run also presented and dismissed a system sheet with and without a viewer. The last viewer retired capture in 4.3 s (AXe) and 3.6 s (XCTest).

On the same runner, the macOS desktop baseline used 0.28% CPU idle, 5.05% with 1 viewer at 6.5 fps (frame age 18 ms), and 0.28% after the last viewer, which retired capture in 1.7 s.

**Torture and leaks** ([`verification/live_view_torture.py`](../verification/live_view_torture.py), ubuntu-24.04, windows-2025 and macos-15). The soak ran:

- 500 connect, abrupt-disconnect and leave cycles.
- 8 viewers for 120 s, alongside two status readers and one automation client.
- 20 rounds of starting takeover, sending input with a wrong hold, sending valid input, and releasing.
- A 150-request burst against a backend without live view.

It then required:

- No 5xx and no `session_busy`.
- Every request slot returned.
- No capture thread left.
- Stable file descriptors (Linux).
- A flat traced-memory plateau.
- A token scan of every log and report that found no raw, encoded or archived token.

The independent consumer repository also ran the action at this feature's commit with default inputs on all three runners ([run 48456691064](https://github.com/ui-test-actions/ui-test-actions-consumer-acceptance/actions/runs/48456691064)). Its verifier checked each of these:

- No capture before a viewer.
- 401 for a missing token and for a token in the query string.
- 423 `takeover_required` for live input without a hold.
- Changed-screen frames arrived while screenshots ran alongside without failures.
- Capture stopped after the viewer left.
- A screenshot still worked afterwards.

The hosted logs contained no raw session token.

## Limits

- Live frames are JPEG or WebP (or the backend's PNG when Pillow is not installed on the runner). They are for watching, not pixel assertions. Use `screenshot.capture` and `visual.*` for evidence.
- Remote physical iOS live view is strictly serialized with automation (`min_interval: 0.5 s`, `duty: 0.25`) to avoid saturating the RSD tunnel.
- Android devices without the hardware accessibility daemon fall back to `screencap -p` PNG, which costs more on the device than daemon JPEG or the emulator's raw framebuffer.
- Viewers that close without leaving count toward `live-max-viewers` for up to 6 s.
