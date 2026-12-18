import { LivePlayer, bindInput, drawOverlay } from "/live.js"

const $ = (id) => document.getElementById(id)
const linkParams = new URLSearchParams(location.hash.slice(1))
const fragment = linkParams.get("access")
// A link may name a device to open live at once (MCP `ui_live` watch links do).
let preferred = linkParams.get("device")
if (fragment) {
  sessionStorage.setItem("ui-inspector-access", fragment)
  history.replaceState(null, "", location.pathname)
}
const access = sessionStorage.getItem("ui-inspector-access")
let active
let capabilities = {}
let liveInfo
let observed
let evidenceUrl
const captures = new Set()
let live = false
let selectedRun
let pointer
// The focused device streams at full size. Other devices appear as thumbnails on the wall.
let focus
let hold = null
let bounds = false
let overlay = null
let overlayGeneration
let wall = false
let available = []
const tiles = new Map()
const FOCUS = { edge: 960, fps: 10, wait: 8000 }
const THUMB = { edge: 360, fps: 1, wait: 1500 }

// Browsers open at most six connections to one origin. Thumbnails share three request slots so the focused
// device and ordinary API calls always have a free connection.
const wallSlots = {
  free: 3,
  queue: [],
  acquire() {
    if (this.free > 0) {
      this.free -= 1
      return Promise.resolve()
    }
    return new Promise((resolve) => this.queue.push(resolve))
  },
  release() {
    const next = this.queue.shift()
    if (next) next()
    else this.free += 1
  },
}

async function request(path, body, kind = "json", { signal, keepalive } = {}) {
  const headers = { Authorization: "Bearer " + access }
  if (body !== undefined) headers["Content-Type"] = "application/json"
  const response = await fetch("/api/" + path, {
    method: body === undefined ? "GET" : "POST",
    headers,
    redirect: "error",
    mode: "same-origin",
    signal,
    keepalive,
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) {
    const details = await response.json().catch(() => ({}))
    const error = new Error(details.error?.message ?? "Request failed (" + response.status + ")")
    error.status = response.status
    throw error
  }
  if (kind === "blob") return response.blob()
  if (kind === "buffer") return response.arrayBuffer()
  return response.json()
}

function notice(text) { $("notice").textContent = text }
function show(value, title = "Results") {
  $("result-title").textContent = title
  $("result").textContent = JSON.stringify(value, null, 2)
}
function handle(error) { notice(error.message) }
function devicePath(name, operation) { return "device/" + encodeURIComponent(name) + "/" + operation }
function button(label, detail, execute) {
  const element = document.createElement("button")
  element.type = "button"
  element.textContent = label
  if (detail !== undefined) {
    const status = document.createElement("small")
    status.textContent = detail
    element.append(status)
  }
  element.addEventListener("click", () => Promise.resolve().then(execute).catch(handle))
  return element
}

function player(name, canvas, profile, onFrame, shared) {
  return new LivePlayer({
    canvas,
    ...profile,
    fetchFrame: async ({ after, edge, fps, wait, viewer, signal }) => {
      if (shared) {
        await wallSlots.acquire()
        if (signal.aborted) {
          wallSlots.release()
          throw new DOMException("The request was aborted.", "AbortError")
        }
      }
      try {
        const path = devicePath(name, ["live", after, edge, fps, wait, viewer].join("/"))
        return await request(path, undefined, "buffer", { signal })
      } finally {
        if (shared) wallSlots.release()
      }
    },
    leave: (viewer) => request(devicePath(name, "live/leave"), { viewer }, "json", { keepalive: true }),
    onFrame,
    onStatus: (error) => { if (name === active) notice(name + " · " + error.message) },
  })
}

async function listDevices() {
  const { sessions } = await request("devices")
  available = sessions.filter((session) => session.available).map((session) => session.device)
  const items = sessions.map((session) => {
    const remaining = session.available ? Math.max(0, session.seconds_remaining) : 0
    const time = remaining > 60 ? Math.ceil(remaining / 60) + " min" : remaining + " sec"
    const label = session.target === session.device || !session.target ? session.device :
      session.device + " · " + session.target
    const item = button(label, session.available ? time : "Unavailable", () => choose(session.device))
    item.disabled = !session.available
    item.setAttribute("aria-pressed", String(active === session.device))
    if (session.available) item.querySelector("small").classList.add("available")
    return item
  })
  $("devices").replaceChildren(...items)
  renderWall()
  if (preferred && !active && available.includes(preferred)) {
    const name = preferred
    preferred = null
    live = true
    $("live").setAttribute("aria-pressed", "true")
    choose(name).catch(handle)
    return
  }
  if (available.length === 0) notice("There are no reachable sessions")
  else if (!active) notice("Select a device · " + available.length + " available")
}

async function releaseHold() {
  if (!hold) return
  const { device, id } = hold
  hold = null
  renderTakeover()
  await request(devicePath(device, "takeover"), { action: "release", hold_id: id })
}

async function choose(name) {
  if (hold && hold.device !== name) await releaseHold().catch(handle)
  stopFocus()
  active = name
  pointer = undefined
  observed = undefined
  overlay = null
  overlayGeneration = undefined
  $("tree").replaceChildren()
  $("stage").hidden = true
  $("screen-empty").hidden = false
  $("screen-empty").textContent = "Capturing " + name
  $("screen-title").textContent = name + " live screen"
  $("badge").textContent = ""
  const data = await request(devicePath(name, "capabilities"))
  if (active !== name) return
  capabilities = data.commands
  liveInfo = data.live
  $("command").replaceChildren(...Object.keys(capabilities).sort().map((command) => new Option(command, command)))
  changeCommand()
  for (const control of ["refresh-screen", "command", "execute", "diagnostics", "run"]) $(control).disabled = false
  $("live").disabled = !liveInfo?.enabled
  $("takeover").disabled = !liveInfo?.enabled
  $("bounds").disabled = !capabilities["tree.snapshot"] || !liveInfo?.enabled
  $("touch").disabled = !capabilities["pointer.click"]
  $("inspect").disabled = !capabilities["tree.snapshot"]
  $("search").disabled = $("inspect").disabled
  renderTakeover()
  notice(liveInfo?.supported === false ? name + " · " + (liveInfo.reason || "Live view is not available on this device.")
    : "Connected · " + name)
  if (live && liveInfo?.enabled) startFocus()
  else await capture()
  await listDevices()
}

function changeCommand() {
  const selected = capabilities[$("command").value]
  const required = selected?.required ?? []
  $("shape").textContent = required.length ? "Required · " + required.join(", ") : "No required arguments"
  $("params").value = "{}"
}

function showStage() {
  $("stage").hidden = false
  $("screen-empty").hidden = true
}

async function capture() {
  const name = active
  if (!name || captures.has(name)) return
  captures.add(name)
  try {
    const blob = await request(devicePath(name, "screenshot"), undefined, "blob")
    if (active !== name || focus) return
    const bitmap = await createImageBitmap(blob)
    $("frame").width = bitmap.width
    $("frame").height = bitmap.height
    $("frame").getContext("2d").drawImage(bitmap, 0, 0)
    bitmap.close()
    $("dimensions").textContent = $("frame").width + " × " + $("frame").height
    showStage()
    paintOverlay()
  } finally {
    captures.delete(name)
  }
}

function startFocus() {
  stopFocus()
  const name = active
  if (!name) return
  focus = player(name, $("frame"), FOCUS, (meta, source) => focusFrame(name, meta, source), false)
  focus.start()
  showStage()
  renderWall()
}

function stopFocus() {
  if (!focus) return
  focus.stop()
  focus = undefined
  renderWall()
}

function focusFrame(name, meta, source) {
  if (name !== active || source !== focus) return
  $("badge").textContent = source.badge()
  if (meta.sw && meta.sh) $("dimensions").textContent = meta.sw + " × " + meta.sh
  // A frame requested before the hold started still reports the old state.
  if (hold && hold.device === name && !meta.takeover && source.requested > hold.since) {
    hold = null
    renderTakeover()
    notice("Human Takeover ended · automation resumed")
  }
  if (bounds && meta.gen !== overlayGeneration) refreshOverlay(meta.gen).catch(handle)
  else if ($("surface").width !== $("frame").width || $("surface").height !== $("frame").height) paintOverlay()
  const tile = tiles.get(name)
  if (tile && (meta.kind === "key" || meta.kind === "delta" || meta.kind === "tiles")) {
    const scale = Math.min(1, THUMB.edge / Math.max($("frame").width, $("frame").height))
    tile.canvas.width = Math.round($("frame").width * scale)
    tile.canvas.height = Math.round($("frame").height * scale)
    tile.canvas.getContext("2d").drawImage($("frame"), 0, 0, tile.canvas.width, tile.canvas.height)
    tile.small.textContent = "Focused · " + source.badge()
  }
}

function paintOverlay() {
  drawOverlay($("surface"), $("frame"), bounds ? overlay : null)
}

async function refreshOverlay(generation) {
  const name = active
  overlayGeneration = generation
  const value = await request(devicePath(name, "overlay")).catch((error) => {
    if (error.status === 404) return null
    throw error
  })
  if (active !== name) return
  overlay = value
  paintOverlay()
}

function renderTakeover() {
  const mine = !!hold && hold.device === active
  $("takeover").setAttribute("aria-pressed", String(mine))
  $("takeover").textContent = mine ? "Release" : "Take over"
  $("surface").classList.toggle("takeover", mine)
  $("surface").classList.toggle("controllable", !mine && $("touch").checked && !$("touch").disabled)
}

async function toggleTakeover() {
  const name = active
  if (hold && hold.device === name) {
    await releaseHold()
    notice("Released · automation resumed on " + name)
    return
  }
  const result = await request(devicePath(name, "takeover"), { action: "start" })
  if (active !== name) {
    await request(devicePath(name, "takeover"), { action: "release", hold_id: result.hold_id })
    return
  }
  hold = { device: name, id: result.hold_id, since: performance.now() }
  if (!live) toggleLive()
  renderTakeover()
  notice("Human Takeover active on " + name + " · automation is paused · click, drag or type on the screen")
}

function toggleLive() {
  live = !live
  $("live").setAttribute("aria-pressed", String(live))
  if (live) startFocus()
  else {
    stopFocus()
    $("badge").textContent = ""
    capture().catch(handle)
  }
}

function renderWall() {
  const names = wall ? available : []
  for (const [name, tile] of tiles) {
    if (!names.includes(name)) {
      tile.player?.stop()
      tiles.delete(name)
    }
  }
  for (const name of names) {
    let tile = tiles.get(name)
    if (!tile) {
      const element = document.createElement("button")
      element.type = "button"
      element.className = "tile"
      const canvas = document.createElement("canvas")
      canvas.width = 16
      canvas.height = 9
      canvas.setAttribute("aria-label", name + " screen")
      const title = document.createElement("span")
      title.textContent = name
      const small = document.createElement("small")
      small.textContent = "Connecting"
      element.append(canvas, title, small)
      element.addEventListener("click", () => choose(name).catch(handle))
      tile = { element, canvas, small, player: undefined }
      tiles.set(name, tile)
    }
    tile.element.setAttribute("aria-pressed", String(name === active))
    // The focused device's tile mirrors the full-size stream instead of polling a second time.
    if (name === active && focus) {
      tile.player?.stop()
      tile.player = undefined
    } else if (!tile.player) {
      tile.player = player(name, tile.canvas, THUMB, (meta, source) => { tile.small.textContent = source.badge() }, true)
      tile.player.start()
    }
  }
  $("wall-grid").replaceChildren(...names.map((name) => tiles.get(name).element))
  $("wall-grid").hidden = !wall
}

async function action(command, params) {
  const name = active
  if (!name) return
  const request_id = typeof crypto.randomUUID === "function" ? crypto.randomUUID() :
    Array.from(crypto.getRandomValues(new Uint8Array(16)), (value) => value.toString(16).padStart(2, "0")).join("")
  const reply = await request(devicePath(name, "action"), { command, params, request_id })
  show(reply, command)
  if (command === "recording.stop" && reply.ok) {
    const image = await request(devicePath(name, "recording"), undefined, "blob")
    if (evidenceUrl) URL.revokeObjectURL(evidenceUrl)
    evidenceUrl = URL.createObjectURL(image)
    $("evidence").src = evidenceUrl
    $("evidence").alt = "Latest session recording"
    $("evidence").hidden = false
  }
  if (command.startsWith("pointer.") || command === "element.click" || command.startsWith("keyboard.") ||
      command.startsWith("text.") || command.startsWith("app.") || command.startsWith("device.")) {
    observed = undefined
    renderTree()
    if (!focus) await capture()
  }
}

function renderTree() {
  const query = $("search").value.trim().toLowerCase()
  const snapshot = observed?.snapshot_id
  const rows = (observed?.nodes ?? []).filter((node) => node.visible !== false).flatMap((node) => {
    const title = node.text || node.name || node.resource_id || node.role
    if (!title || (query && !String(title).toLowerCase().includes(query))) return []
    const row = button(String(title), node.role, () => action("element.click", {
      id: node.id, snapshot_id: snapshot,
    }))
    row.disabled = !capabilities["element.click"] || node.enabled === false || !node.id
    return [row]
  })
  $("tree").replaceChildren(...rows)
}

async function inspect() {
  const name = active
  const reply = await request(devicePath(name, "tree"))
  if (active !== name) return
  observed = reply.result
  renderTree()
  notice(observed.nodes.length + " elements · " + name + (observed.truncated ? " · partial tree" : ""))
  if (bounds) await refreshOverlay(undefined)
}

// Still screenshots use screen pixels. Live frames are scaled, so the player maps them to screen coordinates.
function point(event) {
  if (focus?.meta) return focus.toScreen(event, $("surface"))
  const surface = $("surface").getBoundingClientRect()
  const coordinate = (value, start, rendered, length) =>
    Math.max(0, Math.min(length - 1, Math.floor((value - start) * length / rendered)))
  return { x: coordinate(event.clientX, surface.left, surface.width, $("frame").width),
    y: coordinate(event.clientY, surface.top, surface.height, $("frame").height) }
}

async function listHistory() {
  const { runs } = await request("history")
  $("history").replaceChildren(...runs.map((run) => {
    const clock = new Date(run.started_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    const item = button((run.device ?? "Devices") + " · " + clock, run.status, () => openRun(run.id))
    item.setAttribute("aria-pressed", String(run.id === selectedRun))
    return item
  }))
}

async function openRun(id) {
  selectedRun = id
  const value = await request("history/" + id)
  if (selectedRun !== id) return
  show(value.report ?? value.summary, "Run · " + value.summary.status)
  $("artifacts").replaceChildren(...value.artifacts.map((name) => button(name, undefined, async () => {
    const image = await request("history/" + id + "/" + name, undefined, "blob")
    if (selectedRun !== id) return
    if (evidenceUrl) URL.revokeObjectURL(evidenceUrl)
    evidenceUrl = URL.createObjectURL(image)
    $("evidence").src = evidenceUrl
    $("evidence").alt = "Selected run screenshot"
    $("evidence").hidden = false
  })))
  if (value.summary.status === "running") setTimeout(() => {
    if (selectedRun === id) openRun(id).catch(handle)
  }, 1600)
  else await listHistory()
}

// "Interact" sends automation clicks and drags. During Human Takeover, input goes through the live input path.
$("surface").addEventListener("pointerdown", (event) => {
  if (!hold && $("touch").checked && !$("touch").disabled && $("frame").width > 16) {
    pointer = { ...point(event), origin: active, time: performance.now() }
    $("surface").setPointerCapture(event.pointerId)
  }
})
$("surface").addEventListener("pointerup", (event) => {
  if (!pointer || active !== pointer.origin || hold) return
  const start = pointer
  pointer = undefined
  const end = point(event)
  if (capabilities["pointer.drag"] && Math.hypot(start.x - end.x, start.y - end.y) > 12) {
    action("pointer.drag", { x: start.x, y: start.y, end_x: end.x, end_y: end.y,
      duration_ms: Math.max(100, Math.min(3000, Math.round(performance.now() - start.time))) }).catch(handle)
  } else action("pointer.click", end).catch(handle)
})
$("surface").addEventListener("pointercancel", () => { pointer = undefined })
bindInput($("surface"), { toScreen: (event) => point(event) }, {
  enabled: () => !!hold && hold.device === active && !!focus,
  send: (body) => request(devicePath(hold.device, "live/input"), { ...body, hold_id: hold.id }),
  onError: handle,
})
$("touch").addEventListener("change", renderTakeover)
$("command").addEventListener("change", changeCommand)
$("search").addEventListener("input", renderTree)
$("refresh-devices").onclick = () => listDevices().catch(handle)
$("refresh-history").onclick = () => listHistory().catch(handle)
$("refresh-screen").onclick = () => (focus ? Promise.resolve() : capture()).catch(handle)
$("inspect").onclick = () => inspect().catch(handle)
$("diagnostics").onclick = () => request(devicePath(active, "diagnostics")).then((data) => show(data, "Diagnostics")).catch(handle)
$("execute").onclick = () => Promise.resolve().then(() => action($("command").value, JSON.parse($("params").value))).catch(handle)
$("live").onclick = toggleLive
$("takeover").onclick = () => toggleTakeover().catch(handle)
$("bounds").onclick = () => {
  bounds = !bounds
  $("bounds").setAttribute("aria-pressed", String(bounds))
  if (bounds) refreshOverlay(focus?.meta?.gen).catch(handle)
  else paintOverlay()
}
$("wall").onclick = () => {
  wall = !wall
  $("wall").setAttribute("aria-pressed", String(wall))
  renderWall()
}
$("run").onclick = () => Promise.resolve().then(async () => {
  const mode = $("mode").value
  const body = { mode, definition: JSON.parse($("definition").value), inputs: JSON.parse($("inputs").value) }
  if (mode === "workflow") body.device = active
  const run = await request("run", body)
  $("evidence").hidden = true
  await listHistory()
  await openRun(run.id)
}).catch(handle)
addEventListener("pagehide", () => {
  if (hold) request(devicePath(hold.device, "takeover"), { action: "release", hold_id: hold.id }, "json", { keepalive: true }).catch(() => {})
})

if (!access) notice("Open the private link printed by the dashboard command")
else {
  Promise.all([listDevices(), listHistory()]).catch(handle)
  setInterval(() => {
    if (!document.hidden) listDevices().catch(handle)
  }, 15000)
}
