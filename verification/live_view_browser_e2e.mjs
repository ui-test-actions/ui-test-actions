// Headless Chrome driver for the live view browser checks. No npm dependencies: Node's global fetch and WebSocket
// talk to the DevTools protocol. The Python orchestrator starts the synthetic sessions and the dashboard relay,
// writes the configuration below, and interprets the result JSON. Secrets only travel in this file and in the
// Authorization headers the browser builds; nothing here prints them.
//
//   node verification/live_view_browser_e2e.mjs /path/to/config.json

import { spawn } from 'node:child_process'
import { mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'

const FRAME_PATH = /^\/api\/device\/[^/]+\/live\/\d+\/\d+\/\d+\/\d+\/[A-Za-z0-9_-]+$/
const TAKEOVER_REQUIRED = 'Press Take over before sending input to this device.'

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)) }

function pathOf(value) {
  try { return new URL(value).pathname } catch { return value }
}

function sanitize(value, secrets) {
  let text = String(value ?? '')
  for (const secret of secrets) {
    if (secret) text = text.split(secret).join('<redacted>')
  }
  return text
}

class CDP {
  constructor(socket) {
    this.socket = socket
    this.nextId = 1
    this.pending = new Map()
    this.listeners = []
    this.closed = false
    this.socket.addEventListener('message', (event) => this.receive(event.data))
    this.socket.addEventListener('close', () => {
      this.closed = true
      for (const { reject, timer } of this.pending.values()) {
        clearTimeout(timer)
        reject(new Error('The DevTools connection closed.'))
      }
      this.pending.clear()
    })
  }

  static async connect(url, timeout = 15000) {
    const deadline = Date.now() + timeout
    let error
    while (Date.now() < deadline) {
      try {
        const socket = new WebSocket(url)
        await new Promise((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error('The DevTools socket did not open.')), 5000)
          socket.addEventListener('open', () => { clearTimeout(timer); resolve() }, { once: true })
          socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('The DevTools socket failed.')) }, { once: true })
        })
        return new CDP(socket)
      } catch (failure) {
        error = failure
        await sleep(150)
      }
    }
    throw error ?? new Error('The DevTools socket was not reachable.')
  }

  send(method, params = {}, sessionId) {
    const id = this.nextId++
    const message = { id, method, params }
    if (sessionId) message.sessionId = sessionId
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`The DevTools command ${method} timed out.`))
      }, 40000)
      this.pending.set(id, { resolve, reject, timer })
      try { this.socket.send(JSON.stringify(message)) } catch (error) {
        clearTimeout(timer)
        this.pending.delete(id)
        reject(error)
      }
    })
  }

  receive(raw) {
    let message
    try { message = JSON.parse(raw) } catch { return }
    if (message.id) {
      const entry = this.pending.get(message.id)
      if (!entry) return
      clearTimeout(entry.timer)
      this.pending.delete(message.id)
      if (message.error) entry.reject(new Error(message.error.message ?? 'DevTools command failed.'))
      else entry.resolve(message.result ?? {})
      return
    }
    for (const listener of this.listeners) {
      try { listener(message) } catch { /* a listener must not break the stream */ }
    }
  }

  close() {
    try { this.socket.close() } catch { /* already closed */ }
  }
}

class Tracker {
  constructor() {
    this.urls = []
    this.inflight = new Map()
    this.maxInflight = 0
    this.consoleErrors = []
    this.inputs = new Map()
    this.responses = new Map()
  }

  resetInflightHighWater() {
    this.maxInflight = this.inflight.size
  }

  handle(message) {
    const params = message.params ?? {}
    if (message.method === 'Network.requestWillBeSent') {
      const url = params.request?.url ?? ''
      const path = pathOf(url)
      this.urls.push(url)
      if (FRAME_PATH.test(path)) {
        this.inflight.set(params.requestId, path)
        if (this.inflight.size > this.maxInflight) this.maxInflight = this.inflight.size
      }
      if (path.endsWith('/live/input')) {
        this.inputs.set(params.requestId, { path, method: params.request?.method ?? '' })
      }
    } else if (message.method === 'Network.responseReceived') {
      const path = pathOf(params.response?.url ?? '')
      if (path.endsWith('/live/input')) {
        this.responses.set(params.requestId, params.response.status)
      }
    } else if (message.method === 'Network.loadingFinished' || message.method === 'Network.loadingFailed') {
      this.inflight.delete(params.requestId)
    } else if (message.method === 'Runtime.consoleAPICalled' && params.type === 'error') {
      this.consoleErrors.push(params.args.map((arg) => String(arg.value ?? arg.description ?? arg.type)).join(' '))
    } else if (message.method === 'Runtime.exceptionThrown') {
      this.consoleErrors.push(params.exceptionDetails?.exception?.description ??
        params.exceptionDetails?.text ?? 'Uncaught exception')
    }
  }

  inputStatuses() {
    return [...this.inputs.entries()].map(([id, value]) => ({ ...value, status: this.responses.get(id) ?? null }))
  }
}

async function until(check, timeout, label) {
  const deadline = Date.now() + timeout
  let last
  while (Date.now() < deadline) {
    try {
      const value = await check()
      if (value) return value
    } catch (error) { last = error }
    await sleep(60)
  }
  throw new Error(`Timed out waiting for ${label}${last ? ` (${last.message})` : ''}.`)
}

class Page {
  constructor(cdp, targetId, sessionId) {
    this.cdp = cdp
    this.targetId = targetId
    this.sessionId = sessionId
    this.tracker = new Tracker()
    cdp.listeners.push((message) => {
      if (!message.sessionId || message.sessionId === sessionId) this.tracker.handle(message)
    })
  }

  send(method, params = {}) { return this.cdp.send(method, params, this.sessionId) }

  async evaluate(expression, { awaitPromise = false } = {}) {
    const result = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise, userGesture: true,
    })
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description ?? result.exceptionDetails.text ?? 'Evaluation failed.')
    }
    return result.result?.value
  }

  async navigate(url) {
    await this.send('Page.navigate', { url })
    await until(() => this.evaluate('document.readyState === "complete"'), 20000, `navigation to ${pathOf(url)}`)
  }

  async canvas(selector = '#frame') {
    return this.evaluate(`(() => {
      const canvas = document.querySelector(${JSON.stringify(selector)});
      if (!canvas) return { width: 0, height: 0, nonzero: 0 };
      if (canvas.width <= 16) return { width: canvas.width, height: canvas.height, nonzero: 0 };
      const data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
      let nonzero = 0;
      for (let index = 0; index < data.length; index += 4) {
        if (data[index] || data[index + 1] || data[index + 2]) nonzero += 1;
      }
      return { width: canvas.width, height: canvas.height, nonzero };
    })()`)
  }
}

async function openPage(cdp, url = 'about:blank') {
  const created = await cdp.send('Target.createTarget', { url: 'about:blank' })
  const attached = await until(async () => {
    try { return await cdp.send('Target.attachToTarget', { targetId: created.targetId, flatten: true }) } catch { return null }
  }, 10000, 'a page target')
  const page = new Page(cdp, created.targetId, attached.sessionId)
  await Promise.all([
    page.send('Page.enable'),
    page.send('Runtime.enable'),
    page.send('Network.enable'),
  ])
  if (url !== 'about:blank') await page.navigate(url)
  return page
}

async function liveStatus(url, token) {
  const response = await fetch(url, {
    headers: { Authorization: 'Bearer ' + token },
    cache: 'no-store',
  })
  if (!response.ok) throw new Error(`The live status endpoint answered ${response.status}.`)
  return response.json()
}

async function dispatchKey(page, { key, code, keyCode, text }) {
  const base = { key, code, windowsVirtualKeyCode: keyCode, nativeVirtualKeyCode: keyCode }
  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', ...base, ...(text === undefined ? {} : { text }) })
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', ...base })
}

async function run(config) {
  const secrets = config.sanitize ?? [config.session.token, config.dashboard.token, config.dashboard.alphaToken]
  const checks = {}
  const measurements = {}
  const consoleErrors = []
  const log = []
  const chromePath = config.chrome
  const userDataDir = config.userDataDir
  mkdirSync(userDataDir, { recursive: true })
  const args = [
    '--headless=new', '--remote-debugging-port=0', `--user-data-dir=${userDataDir}`,
    '--no-first-run', '--no-default-browser-check', '--disable-gpu', '--disable-dev-shm-usage',
    '--disable-background-networking', '--disable-default-apps', '--disable-extensions', '--disable-sync',
    '--metrics-recording-only', '--mute-audio', '--hide-scrollbars', 'about:blank',
  ]
  if (process.platform === 'linux' && typeof process.getuid === 'function' && process.getuid() === 0) {
    args.unshift('--no-sandbox')
  }
  const chrome = spawn(chromePath, args, { stdio: ['ignore', 'pipe', 'pipe'] })
  let chromeLog = ''
  const collect = (chunk) => {
    chromeLog += sanitize(chunk.toString(), secrets)
    if (chromeLog.length > 4_000_000) chromeLog = chromeLog.slice(-4_000_000)
  }
  chrome.stdout.on('data', collect)
  chrome.stderr.on('data', collect)
  let cdp
  let sessionPage
  let dashboardPage
  try {
    const portFile = join(userDataDir, 'DevToolsActivePort')
    const port = await until(() => {
      try {
        const value = readFileSync(portFile, 'utf8').split('\n')[0].trim()
        return value || null
      } catch { return null }
    }, 25000, 'the Chrome DevTools port')
    const version = await until(async () => {
      const response = await fetch(`http://127.0.0.1:${port}/json/version`)
      return response.ok ? response.json() : null
    }, 15000, 'the DevTools browser endpoint')
    cdp = await CDP.connect(version.webSocketDebuggerUrl)
    const parking = await cdp.send('Target.createTarget', { url: 'about:blank' })

    // 1. Session page: the token only reaches the server in the Authorization header and frames reach the canvas.
    sessionPage = await openPage(cdp)
    await sessionPage.navigate(config.session.url)
    await until(() => sessionPage.evaluate('Boolean(document.getElementById("token"))'), 10000, 'the session form')
    await sessionPage.evaluate(
      `document.getElementById('token').value = ${JSON.stringify(config.session.token)};` +
      `document.getElementById('connect').requestSubmit(); true`)
    const sessionCanvas = await until(async () => {
      const value = await sessionPage.canvas()
      return value.width > 16 && value.nonzero > 100 ? value : null
    }, 20000, 'a rendered session frame')
    const sessionUrls = sessionPage.tracker.urls
    const sessionFrameRequests = sessionUrls.filter((url) => {
      const p = pathOf(url)
      return p === '/v2/live/frame' || p === '/v2/live/ws-ticket' || p === '/v2/live/ws'
    }).length
    checks.session_page_token_only_in_header = {
      ok: !sessionUrls.some((url) => url.includes(config.session.token)) && sessionFrameRequests > 0,
      detail: `frame/ws requests ${sessionFrameRequests}; token in ${sessionUrls.filter((url) => url.includes(config.session.token)).length} request URLs`,
    }
    checks.session_page_frames_render = {
      ok: sessionCanvas.width > 16 && sessionCanvas.nonzero > 100,
      detail: `canvas ${sessionCanvas.width}x${sessionCanvas.height}, ${sessionCanvas.nonzero} non-black pixels`,
    }

    // 3. A hidden tab stops capture after the linger period, and becoming visible resumes frames.
    const before = await liveStatus(config.session.statusUrl, config.session.token)
    await cdp.send('Target.activateTarget', { targetId: parking.targetId })
    const hidden = await until(() => sessionPage.evaluate('document.hidden === true'), 6000, 'a hidden tab')
    const hiddenState = await sessionPage.evaluate('document.visibilityState')
    const hiddenAt = Date.now()
    const stopped = await until(async () => {
      const value = await liveStatus(config.session.statusUrl, config.session.token)
      return value.capturing === false ? value : null
    }, 5000, 'capture to stop while hidden')
    const hiddenSeconds = (Date.now() - hiddenAt) / 1000
    checks.tab_hidden_stops_capture = {
      ok: hidden && hiddenState === 'hidden' && stopped.capturing === false && hiddenSeconds <= 3.5,
      detail: `document.hidden=${hidden}, state=${hiddenState}, capture stopped in ${hiddenSeconds.toFixed(2)} s`,
    }
    await cdp.send('Target.activateTarget', { targetId: sessionPage.targetId })
    const visible = await until(() => sessionPage.evaluate('document.hidden === false'), 6000, 'a visible tab')
    const visibleAt = Date.now()
    const resumed = await until(async () => {
      const value = await liveStatus(config.session.statusUrl, config.session.token)
      return value.seq > stopped.seq ? value : null
    }, 15000, 'frames to resume')
    measurements.hidden_to_stop_seconds = Number(hiddenSeconds.toFixed(2))
    measurements.visible_to_frame_seconds = Number(((Date.now() - visibleAt) / 1000).toFixed(2))
    checks.tab_visible_resumes_frames = {
      ok: visible && resumed.seq > stopped.seq && resumed.capturing,
      detail: `frames resumed at seq ${resumed.seq} after ${measurements.visible_to_frame_seconds} s`,
    }
    const sessionLog = {
      frame_requests: sessionFrameRequests,
      status_before: before, status_hidden: stopped, status_visible: resumed,
    }
    log.push('session page: ' + JSON.stringify(sessionLog))
    await cdp.send('Target.closeTarget', { targetId: sessionPage.targetId })
    sessionPage = undefined

    // 2. The dashboard reads its access fragment locally and only asks the relay for frames.
    dashboardPage = await openPage(cdp)
    await dashboardPage.navigate(config.dashboard.url)
    const alpha = config.dashboard.alpha
    await until(() => dashboardPage.evaluate(
      `[...document.querySelectorAll('#devices button')].some((button) => button.textContent.includes(${JSON.stringify(alpha)}))`),
    20000, 'the dashboard device list')
    const dashboardUrls = dashboardPage.tracker.urls
    const fragmentGone = await dashboardPage.evaluate('location.hash === ""')
    const relayLeak = dashboardUrls.filter((url) => url.includes(config.dashboard.token)).length
    const seatLeak = dashboardUrls.filter((url) => url.includes(config.dashboard.alphaToken)).length
    checks.dashboard_fragment_not_sent = {
      ok: fragmentGone && relayLeak === 0 && seatLeak === 0,
      detail: `hash cleared=${fragmentGone}; access token in ${relayLeak} and seat token in ${seatLeak} request URLs`,
    }
    await dashboardPage.evaluate(`(() => {
      const button = [...document.querySelectorAll('#devices button')]
        .find((item) => item.textContent.includes(${JSON.stringify(alpha)}));
      if (!button) return false;
      button.click();
      return true;
    })()`)
    await until(() => dashboardPage.evaluate(
      `document.getElementById('screen-title').textContent.startsWith(${JSON.stringify(alpha)}) &&
       !document.getElementById('live').disabled`), 15000, 'the selected seat')
    await dashboardPage.evaluate('document.getElementById("live").click(); true')
    const relayed = await until(async () => {
      const count = dashboardUrls.filter(
        (url) => pathOf(url).startsWith(`/api/device/${alpha}/live/`) && FRAME_PATH.test(pathOf(url))).length
      const value = await dashboardPage.canvas()
      return count > 0 && value.width > 16 && value.nonzero > 100 ? { count, canvas: value } : null
    }, 20000, 'a relayed dashboard frame')
    const dashboardCanvas = relayed.canvas
    const relayFrames = relayed.count
    checks.dashboard_relay_frames = {
      ok: relayFrames > 0 && dashboardCanvas.width > 16,
      detail: `relay frame requests ${relayFrames}; canvas ${dashboardCanvas.width}x${dashboardCanvas.height}`,
    }

    // 4. Takeover errors, then real input through the relay and the synthetic session backend.
    const without = await dashboardPage.evaluate(`(async () => {
      const access = sessionStorage.getItem('ui-inspector-access');
      const response = await fetch('/api/device/${encodeURIComponent(alpha)}/live/input', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + access, 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'click', x: 4, y: 5 }),
      });
      const body = await response.json().catch(() => ({}));
      const notice = document.getElementById('notice');
      notice.textContent = body.error ? body.error.message : 'unexpected success';
      return { status: response.status, notice: notice.textContent };
    })()`, { awaitPromise: true })
    checks.takeover_required_local_message = {
      ok: without.status === 423 && without.notice === TAKEOVER_REQUIRED,
      detail: `status ${without.status}, notice ${JSON.stringify(without.notice)}`,
    }

    await dashboardPage.evaluate('document.getElementById("takeover").click(); true')
    await until(() => dashboardPage.evaluate('document.getElementById("takeover").getAttribute("aria-pressed") === "true"'),
      15000, 'Human Takeover')
    const rect = await dashboardPage.evaluate(`(() => {
      const box = document.getElementById('surface').getBoundingClientRect();
      return { x: box.left + box.width / 2, y: box.top + box.height / 2, width: box.width, height: box.height };
    })()`)
    const acceptedBefore = dashboardPage.tracker.inputStatuses().filter((item) => item.status === 200).length
    await dashboardPage.send('Input.dispatchMouseEvent', {
      type: 'mousePressed', x: rect.x, y: rect.y, button: 'left', buttons: 1, clickCount: 1,
    })
    await dashboardPage.send('Input.dispatchMouseEvent', {
      type: 'mouseReleased', x: rect.x, y: rect.y, button: 'left', buttons: 0, clickCount: 1,
    })
    await until(() => dashboardPage.tracker.inputStatuses().filter((item) => item.status === 200).length >= acceptedBefore + 1,
      8000, 'the live click to be accepted')
    await dispatchKey(dashboardPage, { key: 'h', code: 'KeyH', keyCode: 72, text: 'h' })
    await dispatchKey(dashboardPage, { key: 'i', code: 'KeyI', keyCode: 73, text: 'i' })
    await until(() => dashboardPage.tracker.inputStatuses().filter((item) => item.status === 200).length >= acceptedBefore + 2,
      8000, 'the typed text to be accepted')
    for (const key of [
      { key: 'Enter', code: 'Enter', keyCode: 13 },
      { key: 'Backspace', code: 'Backspace', keyCode: 8 },
      { key: 'ArrowLeft', code: 'ArrowLeft', keyCode: 37 },
    ]) {
      await dispatchKey(dashboardPage, key)
    }
    await until(() => dashboardPage.tracker.inputStatuses().filter((item) => item.status === 200).length >= acceptedBefore + 5,
      10000, 'the special keys to be accepted')
    await sleep(1200)
    const accepted = dashboardPage.tracker.inputStatuses().filter((item) => item.status === 200).length - acceptedBefore
    checks.takeover_input_click_text_keys = {
      ok: accepted >= 5,
      detail: `${accepted} accepted live input requests (click, text, Enter, Backspace, ArrowLeft)`,
    }
    await dashboardPage.evaluate('document.getElementById("takeover").click(); true')
    await until(() => dashboardPage.evaluate('document.getElementById("takeover").getAttribute("aria-pressed") === "false"'),
      10000, 'takeover release')
    const afterRelease = await dashboardPage.evaluate(`(async () => {
      const access = sessionStorage.getItem('ui-inspector-access');
      const response = await fetch('/api/device/${encodeURIComponent(alpha)}/live/input', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + access, 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'click', x: 6, y: 7 }),
      });
      const body = await response.json().catch(() => ({}));
      const notice = document.getElementById('notice');
      notice.textContent = body.error ? body.error.message : 'unexpected success';
      return { status: response.status, notice: notice.textContent };
    })()`, { awaitPromise: true })
    checks.takeover_released_rejects_input = {
      ok: afterRelease.status === 423,
      detail: `status ${afterRelease.status}, notice ${JSON.stringify(afterRelease.notice)}`,
    }

    // 5. Rapid focus switching in the wall view.
    await dashboardPage.evaluate('document.getElementById("wall").click(); true')
    await until(() => dashboardPage.evaluate(
      '!document.getElementById("wall-grid").hidden && document.querySelectorAll("#wall-grid .tile").length >= 2'),
    15000, 'the wall tiles')
    dashboardPage.tracker.resetInflightHighWater()
    const consoleBefore = dashboardPage.tracker.consoleErrors.length
    for (let step = 1; step <= 20; step += 1) {
      const name = step % 2 === 1 ? config.dashboard.beta : alpha
      await dashboardPage.evaluate(`(() => {
        const tile = [...document.querySelectorAll('#wall-grid .tile')]
          .find((item) => item.querySelector('span')?.textContent === ${JSON.stringify(name)});
        if (!tile) return false;
        tile.click();
        return true;
      })()`)
      await sleep(70)
    }
    await sleep(400)
    const wallHighWater = dashboardPage.tracker.maxInflight
    await until(() => dashboardPage.evaluate(
      `document.getElementById('screen-title').textContent === ${JSON.stringify(alpha + ' live screen')}`),
    15000, 'the focused seat after switching')
    const focused = await dashboardPage.evaluate(`(() => {
      const tile = [...document.querySelectorAll('#wall-grid .tile')]
        .find((item) => item.querySelector('span')?.textContent === ${JSON.stringify(alpha)});
      return {
        pressed: tile?.getAttribute('aria-pressed') === 'true',
        title: document.getElementById('screen-title').textContent,
        stage: !document.getElementById('stage').hidden,
      };
    })()`)
    const newErrors = dashboardPage.tracker.consoleErrors.slice(consoleBefore)
    consoleErrors.push(...newErrors)
    measurements.wall_frame_high_water = wallHighWater
    measurements.console_errors_during_switching = newErrors.length
    checks.wall_rapid_focus_no_console_errors = {
      ok: newErrors.length === 0,
      detail: `${newErrors.length} console errors while switching focus 20 times`,
    }
    checks.wall_max_three_frame_connections = {
      ok: wallHighWater <= 3,
      detail: `${wallHighWater} concurrent relay frame requests at the high-water mark`,
    }
    checks.wall_focused_seat_correct = {
      ok: focused.pressed && focused.title === alpha + ' live screen' && focused.stage,
      detail: `title ${JSON.stringify(focused.title)}, tile pressed ${focused.pressed}, stage visible ${focused.stage}`,
    }
    log.push('dashboard: ' + JSON.stringify({
      relay_frames: relayFrames, wall_high_water: wallHighWater,
      console_errors: newErrors.length, accepted_live_inputs: accepted,
    }))
    await cdp.send('Target.closeTarget', { targetId: dashboardPage.targetId })
    dashboardPage = undefined
  } catch (error) {
    checks.harness_completed = { ok: false, detail: sanitize(error?.stack ?? error, secrets) }
  } finally {
    if (sessionPage) { try { await cdp?.send('Target.closeTarget', { targetId: sessionPage.targetId }) } catch { /* gone */ } }
    if (dashboardPage) { try { await cdp?.send('Target.closeTarget', { targetId: dashboardPage.targetId }) } catch { /* gone */ } }
    try { cdp?.close() } catch { /* gone */ }
    chrome.kill('SIGKILL')
    try {
      mkdirSync(dirname(config.logs.chrome), { recursive: true })
      writeFileSync(config.logs.chrome, sanitize(chromeLog, secrets), 'utf8')
    } catch { /* logs are best effort */ }
    try { rmSync(userDataDir, { recursive: true, force: true }) } catch { /* best effort */ }
  }
  const passed = Object.values(checks).every((check) => check.ok)
  const result = {
    track: 'browser-e2e', platform: process.platform, passed,
    checks, measurements, console_errors: consoleErrors.map((item) => sanitize(item, secrets)),
    chrome_log: pathOf(config.logs.chrome), session_log: log,
  }
  mkdirSync(dirname(config.output), { recursive: true })
  writeFileSync(config.output, JSON.stringify(result, null, 2) + '\n', 'utf8')
  return { result, checks, passed }
}

async function main() {
  const configPath = process.argv[2]
  if (!configPath) {
    console.error('Use: node live_view_browser_e2e.mjs CONFIG.json')
    return 2
  }
  const config = JSON.parse(readFileSync(configPath, 'utf8'))
  const { result, checks, passed } = await run(config)
  console.log(JSON.stringify({ passed, checks: Object.fromEntries(
    Object.entries(checks).map(([name, value]) => [name, value.ok])) }))
  return passed ? 0 : 1
}

main().then((code) => process.exit(code)).catch((error) => {
  console.error(String(error?.stack ?? error))
  process.exit(3)
})
