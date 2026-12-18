// Live screen player shared by the session page (client.html) and the local dashboard.
//
// The player keeps exactly one frame request in flight. Each request names the last frame it drew, so the
// server answers with the next newer frame (a dirty-rect delta when possible) and never queues stale frames.
// Polling pauses while the tab is hidden, and the server stops capturing when no viewer is waiting.

const FRAME_MAGIC = 0x554c4631 // "ULF1"
const KEY_NAMES = {
  Enter: "enter", Backspace: "backspace", Tab: "tab", Escape: "esc", Delete: "delete", Home: "home", End: "end",
  ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right", PageUp: "pageup", PageDown: "pagedown",
}

export function parseFrame(buffer) {
  const view = new DataView(buffer)
  if (buffer.byteLength < 8 || view.getUint32(0) !== FRAME_MAGIC) throw new Error("The server did not send a live frame.")
  const size = view.getUint32(4)
  if (size < 2 || 8 + size > buffer.byteLength) throw new Error("The live frame header is malformed.")
  const meta = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 8, size)))
  return { meta, image: new Uint8Array(buffer, 8 + size) }
}

export function viewerId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(12)), (value) => value.toString(16).padStart(2, "0")).join("")
}

const sleep = (ms, signal) => new Promise((resolve) => {
  const timer = setTimeout(resolve, ms)
  signal?.addEventListener("abort", () => { clearTimeout(timer); resolve() }, { once: true })
})

export class LivePlayer {
  // fetchFrame({ after, edge, fps, wait, viewer, signal }) resolves to an ArrayBuffer.
  // leave(viewer) tells the server this viewer stopped watching.
  constructor({ canvas, fetchFrame, openSocket, leave, onFrame, onStatus, edge = 960, fps = 8, wait = 8000 }) {
    this.canvas = canvas
    this.context = canvas.getContext("2d", { alpha: false })
    this.fetchFrame = fetchFrame
    this.openSocket = openSocket ?? null
    this.leave = leave
    this.onFrame = onFrame ?? (() => {})
    this.onStatus = onStatus ?? (() => {})
    this.profile = { edge, fps, wait }
    this.viewer = viewerId()
    this.seq = 0
    this.meta = null
    this.running = false
    this.history = []
    this.rtt = null
    this.socket = null
    this.visibility = () => this.visibilityChanged()
  }

  start() {
    if (this.running) return
    this.running = true
    document.addEventListener("visibilitychange", this.visibility)
    this.loop(this.generation = (this.generation ?? 0) + 1)
  }

  stop() {
    if (!this.running) return
    this.running = false
    document.removeEventListener("visibilitychange", this.visibility)
    this.controller?.abort()
    this.closeSocket()
    this.wake?.()
    this.sendLeave()
  }

  closeSocket() {
    const ws = this.socket
    this.socket = null
    if (ws) {
      try { ws.close() } catch {}
    }
  }

  setProfile(profile) {
    const changed = Object.entries(profile).some(([key, value]) => this.profile[key] !== value)
    Object.assign(this.profile, profile)
    // A new size needs a full frame. Abort the pending request or notify the active WebSocket.
    if (changed && this.running) {
      if (profile.edge !== undefined) this.seq = 0
      if (this.socket && this.socket.readyState === WebSocket.OPEN) {
        try {
          this.socket.send(JSON.stringify({ edge: this.profile.edge, fps: this.profile.fps }))
        } catch {
          this.closeSocket()
        }
      } else {
        this.controller?.abort()
      }
    }
  }

  visibilityChanged() {
    if (document.hidden) {
      this.controller?.abort()
      this.closeSocket()
      this.sendLeave()
    } else this.wake?.()
  }

  sendLeave() {
    Promise.resolve().then(() => this.leave?.(this.viewer)).catch(() => {})
  }

  async runWebSocket(generation, current) {
    const { edge, fps } = this.profile
    const ws = await this.openSocket({ edge, fps, viewer: this.viewer })
    if (!ws || !current()) {
      try { ws?.close() } catch {}
      return false
    }
    this.socket = ws
    ws.binaryType = "arraybuffer"
    let receivedAny = false
    let chain = Promise.resolve()
    await new Promise((resolve) => {
      ws.onmessage = (event) => {
        if (!current() || !(event.data instanceof ArrayBuffer)) return
        receivedAny = true
        const data = event.data
        const arrived = performance.now()
        chain = chain.then(async () => {
          if (!current()) return
          const { meta, image } = parseFrame(data)
          await this.apply(meta, image, data.byteLength, 0, arrived)
          if (ws.readyState === WebSocket.OPEN && meta.kind !== "idle") {
            try { ws.send(JSON.stringify({ ack: meta.seq })) } catch {}
          }
        }).catch(() => { try { ws.close() } catch {} })
      }
      ws.onerror = () => resolve()
      ws.onclose = () => resolve()
    })
    if (this.socket === ws) this.socket = null
    return receivedAny
  }

  async loop(generation) {
    let failures = 0
    let wsDisabled = !this.openSocket
    // A stopped and restarted player starts a new loop. The older loop ends at its next step.
    const current = () => this.running && generation === this.generation
    while (current()) {
      if (document.hidden) {
        await new Promise((resolve) => { this.wake = resolve })
        continue
      }
      if (!wsDisabled && this.openSocket) {
        try {
          const ok = await this.runWebSocket(generation, current)
          if (!current()) break
          if (!ok) wsDisabled = true
          else continue
        } catch {
          wsDisabled = true
        }
      }
      const controller = this.controller = new AbortController()
      const sent = performance.now()
      try {
        const { edge, fps, wait } = this.profile
        const buffer = await this.fetchFrame({ after: this.seq, edge, fps, wait, viewer: this.viewer, signal: controller.signal })
        const received = performance.now()
        if (!current()) break
        const { meta, image } = parseFrame(buffer)
        failures = 0
        await this.apply(meta, image, buffer.byteLength, received - sent, sent)
      } catch (error) {
        if (controller.signal.aborted || !current()) continue
        failures += 1
        this.onStatus(error)
        // Authentication, a disabled view or a backend without live view will not change by retrying.
        if ([401, 403, 404, 422].includes(error.status)) {
          this.running = false
          break
        }
        const delay = error.status === 429 ? 2000 : Math.min(8000, 250 * 2 ** Math.min(failures, 5))
        await sleep(delay, controller.signal)
      }
    }
  }

  async apply(meta, image, bytes, elapsed, sent = performance.now()) {
    this.meta = meta
    // When the request for this frame was sent. State in `meta` (such as `takeover`) is at least this recent.
    this.requested = sent
    if (meta.kind === "key" || meta.kind === "delta" || meta.kind === "tiles") {
      if ((meta.kind === "delta" || meta.kind === "tiles") && meta.base !== this.seq) {
        // The delta belongs to a frame this viewer did not draw. Ask for a full frame.
        this.seq = 0
        return
      }
      if (meta.kind === "tiles" && Array.isArray(meta.tiles)) {
        let offset = 0
        const decoded = await Promise.all(meta.tiles.map(async (tile) => {
          const slice = image.subarray(offset, offset + tile.len)
          offset += tile.len
          const bitmap = await createImageBitmap(new Blob([slice], { type: meta.mime }))
          return { tile, bitmap }
        }))
        try {
          for (const { tile, bitmap } of decoded) {
            this.context.drawImage(bitmap, tile.x, tile.y)
          }
        } finally {
          for (const { bitmap } of decoded) bitmap.close()
        }
      } else {
        const bitmap = await createImageBitmap(new Blob([image], { type: meta.mime }))
        try {
          if (meta.kind === "key") {
            if (this.canvas.width !== bitmap.width || this.canvas.height !== bitmap.height) {
              this.canvas.width = bitmap.width
              this.canvas.height = bitmap.height
            }
            this.context.drawImage(bitmap, 0, 0)
          } else this.context.drawImage(bitmap, meta.x, meta.y)
        } finally {
          bitmap.close()
        }
      }
      this.seq = meta.seq
      const now = performance.now()
      this.history.push({ time: now, bytes })
      while (this.history.length && now - this.history[0].time > 2000) this.history.shift()
      const network = Math.max(0, elapsed - (meta.wait_ms ?? 0))
      this.rtt = this.rtt === null ? network : this.rtt * 0.7 + network * 0.3
      this.latency = Math.round((meta.age_ms ?? 0) + network / 2)
    }
    this.onFrame(meta, this)
  }

  stats() {
    const frames = this.history.length
    const span = frames > 1 ? (this.history[frames - 1].time - this.history[0].time) / 1000 : 0
    const bytes = this.history.reduce((total, item) => total + item.bytes, 0)
    return {
      fps: span > 0 ? (frames - 1) / span : 0,
      kbps: span > 0 ? bytes * 8 / 1000 / span : 0,
      rtt: this.rtt === null ? null : Math.round(this.rtt),
      latency: this.latency ?? null,
    }
  }

  badge() {
    const { fps, kbps, rtt, latency } = this.stats()
    const parts = [fps.toFixed(1) + " fps", kbps >= 1000 ? (kbps / 1000).toFixed(1) + " Mb/s" : Math.round(kbps) + " kb/s"]
    if (rtt !== null) parts.push("rtt " + rtt + " ms")
    if (latency !== null) parts.push("lag " + latency + " ms")
    if (this.meta?.status && this.meta.status !== "ok") parts.push(this.meta.status.replaceAll("_", " "))
    return parts.join(" · ")
  }

  // Map a pointer event on the canvas (or a canvas stacked over it) to the session's screen coordinates.
  toScreen(event, element = this.canvas) {
    const bounds = element.getBoundingClientRect()
    const width = this.meta?.sw || this.canvas.width
    const height = this.meta?.sh || this.canvas.height
    const scale = (value, start, length, size) => Math.max(0, Math.min(size - 1, Math.floor((value - start) * size / length)))
    return { x: scale(event.clientX, bounds.left, bounds.width, width), y: scale(event.clientY, bounds.top, bounds.height, height) }
  }
}

// Draw element bounds from the latest cached tree snapshot over the frame.
export function drawOverlay(canvas, frame, overlay) {
  canvas.width = frame.width
  canvas.height = frame.height
  const context = canvas.getContext("2d")
  context.clearRect(0, 0, canvas.width, canvas.height)
  if (!overlay) return
  const [width, height] = overlay.screen
  if (!width || !height) return
  const sx = canvas.width / width
  const sy = canvas.height / height
  context.lineWidth = Math.max(1, Math.round(canvas.width / 480))
  context.font = Math.max(9, Math.round(canvas.width / 70)) + "px system-ui, sans-serif"
  context.textBaseline = "top"
  for (const element of overlay.elements) {
    const x = element.x * sx, y = element.y * sy, w = element.w * sx, h = element.h * sy
    context.strokeStyle = "rgba(130, 198, 255, .85)"
    context.strokeRect(x, y, w, h)
    const label = element.ref
    const textWidth = context.measureText(label).width + 6
    context.fillStyle = "rgba(12, 18, 30, .78)"
    context.fillRect(x, y, textWidth, parseInt(context.font, 10) + 4)
    context.fillStyle = "#e9f0fa"
    context.fillText(label, x + 3, y + 2)
  }
}

// Forward pointer gestures and keys from `surface` while `enabled()` is true. `send` receives live input bodies.
export function bindInput(surface, player, { enabled, send, onError }) {
  let start
  let typed = ""
  let flush
  // Inputs are sent one at a time so typed text and keys arrive in order.
  let queue = Promise.resolve()
  const report = (body) => { queue = queue.then(() => send(body)).catch((error) => onError?.(error)) }
  surface.tabIndex = 0
  surface.addEventListener("pointerdown", (event) => {
    if (!enabled() || event.button !== 0) return
    surface.focus()
    start = { ...player.toScreen(event, surface), time: performance.now() }
    surface.setPointerCapture(event.pointerId)
    event.preventDefault()
  })
  surface.addEventListener("pointercancel", () => { start = undefined })
  surface.addEventListener("pointerup", (event) => {
    if (!start || !enabled()) return
    const end = player.toScreen(event, surface)
    const from = start
    start = undefined
    const distance = Math.hypot(end.x - from.x, end.y - from.y)
    if (distance > 10) {
      const duration_ms = Math.round(Math.max(100, Math.min(3000, performance.now() - from.time)))
      report({ action: "drag", x: from.x, y: from.y, end_x: end.x, end_y: end.y, duration_ms })
    } else report({ action: "click", x: end.x, y: end.y })
  })
  const sendText = () => {
    clearTimeout(flush)
    if (!typed) return
    const text = typed
    typed = ""
    report({ action: "text", text })
  }
  surface.addEventListener("keydown", (event) => {
    if (!enabled() || event.ctrlKey || event.metaKey || event.altKey) return
    if (event.key.length === 1) {
      typed += event.key
      clearTimeout(flush)
      flush = setTimeout(sendText, 350)
    } else if (KEY_NAMES[event.key]) {
      sendText()
      report({ action: "key", keys: [KEY_NAMES[event.key]] })
    } else return
    event.preventDefault()
  })
  surface.addEventListener("blur", sendText)
}
