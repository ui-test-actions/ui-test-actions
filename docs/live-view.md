# Watch a session live

Every session can show its screen live in a browser while it runs. This works for desktop runners, Android emulators, iOS Simulators, and remote physical devices. The session page, the local dashboard, the Python SDK and the HTTP API all use the same stream. Capture runs only while someone watches.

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
- **Automation first.** Backends whose captures must not overlap commands (XCTest runners, WebDriver, x86Sim, physical iOS) take the session's command lock for each frame. A command that arrives during a frame waits for that frame instead of receiving `429 session_busy`. While it waits, no new frame starts. Physical iOS also waits for a quiet period after each command before capturing. Backends that capture beside commands (desktop, Android, AXe Simulator) lower their frame rate while a command runs.
- **Bounded.** A session serves at most `live-max-viewers` viewers and twice that many live requests, including responses still being written to slow readers. Each response write times out after 25 s. A viewer that has not polled for 6 s stops counting toward the limit.

| Backend | Live capture | Shares the command lock |
| --- | --- | --- |
| Linux, Windows desktop | Pillow `ImageGrab` (XCB, GDI), no PNG encoding | No |
| macOS desktop | Quartz `CGDisplayCreateImage` when screen recording is allowed, otherwise `screencapture` | No |
| Android emulator | Raw `screencap` framebuffer (no PNG in the guest); `screencap -p` on devices | No |
| iOS Simulator (AXe) | `simctl io screenshot --type=jpeg` | No |
| iOS Simulator (XCTest runner) | Runner JPEG at the viewer's scale | Yes |
| Linux `x86Sim` | `x86sim screenshot` without the accessibility pass | Yes |
| Appium / WebDriver | WebDriver screenshot | Yes |
| Physical iOS, hybrid | Runner JPEG at the viewer's scale through the RSD tunnel | Yes, after 0.75 s quiet |
| Physical iOS, native | CoreDevice `ScreenCaptureService` PNG through the RSD tunnel | Yes, after 1.5 s quiet, at most every 2 s |

Physical iOS frames never run concurrently with each other or with commands on the tunnel, and a failed frame never starts tunnel or runner recovery. Only commands do.

## Element bounds

**Element bounds** draws the boxes and `@e` references from the latest `tree.snapshot` over the frame. It reads the cached snapshot and never takes a new one. Password field names are blank. The view refreshes the boxes when a new snapshot generation appears.

## Human Takeover input

Viewers watch by default. Pointer and keyboard input from the browser is accepted only while the viewer holds [Human Takeover](automation.md): press **Take over** (which calls `takeover.start`), then click, drag or type on the screen. Automation commands receive `423 human_takeover_active` meanwhile. **Release** (or closing the page) ends the hold.

`POST /v2/live/input` requires the hold's `hold_id` and an active hold in the device's takeover state. Input without them returns `423 takeover_required` or `423 takeover_expired`. Gestures are applied as `pointer.click`, `pointer.drag` (or `pointer.swipe`), `text.insert` and `keyboard.press` where the backend offers them, and are recorded in an active interaction trace.

## HTTP API

All live endpoints require the session's bearer token in the `Authorization` header. Tokens in the query string are not accepted.

| Endpoint | Purpose |
| --- | --- |
| `GET /v2/live/frame?viewer=&after=&edge=&fps=&wait=&delta=` | Wait up to `wait` ms (0–10000) for a frame newer than `after`. `viewer` is 8–64 characters from `[A-Za-z0-9_-]`, `fps` 1–15, `delta=0` asks for full frames only. Returns `application/vnd.uita.live-frame`. |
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

These numbers are for the desktop backends. The Android, iOS Simulator, x86Sim, XCTest, WebDriver and physical iOS capture hooks and policies are covered by unit tests without devices; their live frame rates and cost are not measured on hosted runners yet.

Run: [live view workflow run 48455183322](https://github.com/ui-test-actions/ui-test-actions/actions/runs/48455183322).

The independent consumer repository also ran the action at this feature's commit with default inputs on all three runners ([run 48456691064](https://github.com/ui-test-actions/ui-test-actions-consumer-acceptance/actions/runs/48456691064)). Its verifier checked each of these:

- No capture before a viewer.
- 401 for a missing token and for a token in the query string.
- 423 `takeover_required` for live input without a hold.
- Changed-screen frames arrived while screenshots ran alongside without failures.
- Capture stopped after the viewer left.
- A screenshot still worked afterwards.

The hosted logs contained no raw session token.

## Limits

- Live frames are JPEG (or the backend's PNG when Pillow is not installed on the runner). They are for watching, not pixel assertions. Use `screenshot.capture` and `visual.*` for evidence.
- Frame rate on physical iOS is limited by the tunnel: native mode shows a frame about every 2–4 s, and hybrid mode about two per second. A command that arrives during a native frame waits for it (bounded by the 25 s capture timeout).
- Android devices other than emulators send PNG from `screencap -p`, which costs more on the device than the emulator's raw framebuffer.
- Viewers that close without leaving count toward `live-max-viewers` for up to 6 s.
