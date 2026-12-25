import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process"
import { createInterface } from "node:readline"

export type Json = null | boolean | number | string | Json[] | { [name: string]: Json }
export type Params = { [name: string]: Json }
export type UiAction = { command: string; params?: Params; step_id?: string }
export type Target = "linux" | "windows" | "macos" | "android" | "ios"
export type LiveDevice =
  | { device: string; available: true; target: Target; seconds_remaining: number }
  | { device: string; available: false; http_status: number | null }
export type Capabilities = { api_version: number; target: Target; commands: Record<string, Params> }
export type Result = { ok: boolean; command?: string; result?: Params; error?: Params }
export type LiveStatus = {
  device: string
  supported: boolean
  enabled: boolean
  viewers: number
  max_viewers: number
  capturing: boolean
  fps: number
}
/** A private loopback link for a person. It is a local credential: show it only to the person at this machine. */
export type LiveWatch = LiveStatus & { url: string; opened: boolean; note: string }
export type Options = {
  sessions: string
  server: string
  python?: string
  outputRoot?: string
  timeoutMs?: number
}

const MIN_TIMEOUT_MS = 100
const MAX_TIMEOUT_MS = 1_860_000
const TIMEOUT_HEADROOM_MS = 30_000
const LIFECYCLE_DEFAULT_TIMEOUT_MS = 75_000
const LIFECYCLE_COMMANDS = new Set([
  "app.launch",
  "app.restart",
  "app.reset",
  "app.install",
  "app.foreground",
  "app.resume",
])

function positiveFinite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null
}

function clampTimeoutMs(ms: number): number {
  return Math.min(MAX_TIMEOUT_MS, Math.max(MIN_TIMEOUT_MS, Math.ceil(ms)))
}

/**
 * Compute the per-request MCP timeout in milliseconds, mirroring `agent.py:Client.command_timeout()`
 * and `Client.batch()` so long-running batches, installs, settles, and waits do not prematurely time out.
 */
export function computeRequestTimeoutMs(
  baseTimeoutMs: number,
  toolName: string,
  args: Record<string, unknown> = {},
): number {
  const base = clampTimeoutMs(typeof baseTimeoutMs === "number" && Number.isFinite(baseTimeoutMs) ? baseTimeoutMs : 120_000)
  let target = base

  if (toolName === "ui_batch" || toolName === "ui_settle") {
    const declared = positiveFinite(args.timeout_ms)
    if (declared !== null) target = Math.max(target, declared + TIMEOUT_HEADROOM_MS)
  } else if (toolName === "ui_inspect") {
    const waitIdle = positiveFinite(args.wait_idle_ms)
    if (waitIdle !== null) target = Math.max(target, waitIdle + TIMEOUT_HEADROOM_MS)
  } else if (toolName === "ui_reserve_device") {
    const waitMs = positiveFinite(args.wait_ms)
    if (waitMs !== null) target = Math.max(target, waitMs + TIMEOUT_HEADROOM_MS)
  } else if (toolName === "ui_assert") {
    const rawExpect = args.expect
    if (rawExpect !== null && typeof rawExpect === "object" && !Array.isArray(rawExpect)) {
      const expectTimeout = positiveFinite((rawExpect as Record<string, unknown>).timeout_ms)
      if (expectTimeout !== null) target = Math.max(target, expectTimeout + TIMEOUT_HEADROOM_MS)
    }
  } else if (toolName === "ui_action") {
    const command = typeof args.command === "string" ? args.command : ""
    const rawParams = args.params
    const params =
      rawParams !== null && typeof rawParams === "object" && !Array.isArray(rawParams)
        ? (rawParams as Record<string, unknown>)
        : null

    let waitMs = 0
    if (params) {
      for (const key of ["timeout_ms", "wait_settled_ms", "wait_stable_ms", "wait_idle_ms", "wait_ms", "drain_timeout_ms"]) {
        const val = positiveFinite(params[key])
        if (val !== null) waitMs = Math.max(waitMs, val)
      }
      const timeoutS = positiveFinite(params.timeout_s)
      if (timeoutS !== null) waitMs = Math.max(waitMs, timeoutS * 1000)
    }
    const settleMs = params ? (positiveFinite(params.settle_timeout_ms) ?? 0) : 0
    const totalWaitMs = waitMs + settleMs
    if (LIFECYCLE_COMMANDS.has(command)) {
      target = Math.max(target, LIFECYCLE_DEFAULT_TIMEOUT_MS, totalWaitMs + 60_000)
    } else if (totalWaitMs > 0) {
      target = Math.max(target, totalWaitMs + TIMEOUT_HEADROOM_MS)
    }
  }

  return clampTimeoutMs(target)
}

type ToolResponse = {
  content: { type: string; data?: string; mimeType?: string }[]
  structuredContent: Params
  isError?: boolean
}
type Reply = { id: number; result?: unknown; error?: { code: number; message: string } }
type Pending = { resolve: (value: unknown) => void; reject: (error: Error) => void; timer: NodeJS.Timeout }

export class UiError extends Error {
  readonly details: Params
  constructor(message: string, details: Params) {
    super(message)
    this.name = "UiError"
    this.details = details
  }
}

export class UiTestClient {
  private readonly child: ChildProcessWithoutNullStreams
  private readonly calls = new Map<number, Pending>()
  private readonly timeout: number
  private sequence = 0
  private ended = false

  private constructor(options: Options) {
    this.timeout = options.timeoutMs ?? 120_000
    if (!Number.isInteger(this.timeout) || this.timeout < 100 || this.timeout > 1_800_000) {
      throw new RangeError("timeoutMs must be between 100 and 1800000")
    }
    const args = [options.server, "--sessions", options.sessions]
    if (options.outputRoot) args.push("--output-root", options.outputRoot)
    this.child = spawn(options.python ?? "python3", args, { stdio: "pipe" })
    this.child.stderr.resume()
    this.child.stdin.on("error", () => this.disconnect("MCP input closed"))
    this.child.on("error", () => this.disconnect("Could not start the UI MCP server"))
    this.child.on("close", () => this.disconnect("The UI MCP server closed"))
    createInterface({ input: this.child.stdout }).on("line", (line) => {
      let response: Reply
      try {
        response = JSON.parse(line) as Reply
      } catch {
        this.disconnect("Invalid MCP response")
        return
      }
      const pending = this.calls.get(response?.id)
      if (!pending) return
      clearTimeout(pending.timer)
      this.calls.delete(response.id)
      if (response.error) pending.reject(new UiError(response.error.message, { code: response.error.code }))
      else pending.resolve(response.result)
    })
  }

  static async open(options: Options): Promise<UiTestClient> {
    const client = new UiTestClient(options)
    try {
      const value = await client.request("initialize", {
        protocolVersion: "2025-11-25",
        capabilities: {},
        clientInfo: { name: "ui-test-actions-typescript", version: "1.0.0" },
      }) as { protocolVersion: string }
      if (value.protocolVersion !== "2025-11-25") {
        throw new UiError("Unsupported MCP protocol version", { code: "unsupported_version" })
      }
      client.child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }) + "\n")
      return client
    } catch (error) {
      client.close()
      throw error
    }
  }

  private disconnect(message: string) {
    if (this.ended) return
    this.ended = true
    for (const value of this.calls.values()) {
      clearTimeout(value.timer)
      value.reject(new UiError(message, { code: "connection_closed" }))
    }
    this.calls.clear()
    this.child.stdin.end()
  }

  close() {
    this.disconnect("The UI MCP client was closed")
    if (this.child.exitCode === null && this.child.signalCode === null) this.child.kill()
  }

  private request(method: string, params: object, timeoutMs = this.timeout): Promise<unknown> {
    if (this.ended) return Promise.reject(new UiError("The UI MCP client is closed", { code: "connection_closed" }))
    if (this.calls.size >= 32) {
      return Promise.reject(new UiError("Too many pending UI requests", { code: "queue_full" }))
    }
    const id = ++this.sequence
    const message = JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n"
    if (Buffer.byteLength(message) > 256 * 1024) {
      return Promise.reject(new UiError("The UI request exceeds the transport limit", { code: "request_too_large" }))
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.calls.delete(id)
        reject(new UiError("The UI command timed out", { code: "timeout" }))
      }, timeoutMs)
      this.calls.set(id, { resolve, reject, timer })
      this.child.stdin.write(message)
    })
  }

  private async tool(name: string, args: Record<string, unknown> = {}): Promise<ToolResponse> {
    const timeoutMs = computeRequestTimeoutMs(this.timeout, name, args)
    const response = await this.request("tools/call", { name, arguments: args }, timeoutMs) as ToolResponse
    if (response.isError) {
      const details = response.structuredContent
      throw new UiError(typeof details.message === "string" ? details.message : "UI command failed", details)
    }
    return response
  }

  async sessions(): Promise<LiveDevice[]> {
    const response = (await this.tool("ui_sessions")).structuredContent
    return response.sessions as LiveDevice[]
  }

  async capabilities(device: string): Promise<Capabilities> {
    return (await this.tool("ui_capabilities", { device })).structuredContent as unknown as Capabilities
  }

  async screenshot(device: string): Promise<Buffer> {
    const response = await this.tool("ui_screenshot", { device })
    const image = response.content.find((item) => item.type === "image" && item.mimeType === "image/png")
    if (!image?.data) throw new UiError("MCP returned no screenshot", { code: "capture_unavailable" })
    return Buffer.from(image.data, "base64")
  }

  async inspect(
    device: string,
    limitOrOptions:
      | number
      | {
          window_id?: string
          scope?: "active" | "all" | "app" | "system"
          include_hidden?: boolean
          scope_selector?: Params
          properties?: string[]
          max_text_len?: number
          wait_idle_ms?: number
          limit?: number
          format?: "full" | "compact" | "summary"
          interactive_only?: boolean
          visible_only?: boolean
          max_depth?: number
          force_refresh?: boolean
          ref_all?: boolean
        } = 200,
  ): Promise<Result> {
    const args: Record<string, unknown> =
      typeof limitOrOptions === "number" ? { device, limit: limitOrOptions } : { device, ...limitOrOptions }
    return (await this.tool("ui_inspect", args)).structuredContent as Result
  }

  async diff(
    device: string,
    options: {
      window_id?: string
      scope?: "active" | "all" | "app" | "system"
      include_hidden?: boolean
      bounds_tolerance?: number
      full_recovery_ratio?: number
      from_generation?: number
      from_snapshot_id?: string
      format?: "full" | "compact" | "summary"
      force_refresh?: boolean
    } = {},
  ): Promise<Result> {
    return (await this.tool("ui_diff", { device, ...options })).structuredContent as Result
  }

  async settle(
    device: string,
    options: {
      mode?: "off" | "fast" | "normal" | "strict" | "target"
      target_selector?: Params
      quiet_ms?: number
      timeout_ms?: number
      return_format?: "none" | "compact" | "summary" | "diff" | "full"
    } = {},
  ): Promise<Result> {
    return (await this.tool("ui_settle", { device, ...options })).structuredContent as Result
  }

  async devices(device: string, platform: "all" | "android" | "ios" = "all", probe = true): Promise<Result> {
    return (await this.tool("ui_devices", { device, platform, probe })).structuredContent as Result
  }

  async reserveDevice(
    device: string,
    options: { device_key?: string; agent_id?: string; ttl_ms?: number; wait_ms?: number } = {},
  ): Promise<Result> {
    return (await this.tool("ui_reserve_device", { device, ...options })).structuredContent as Result
  }

  async releaseDevice(
    device: string,
    options: { device_key?: string; lease_id?: string; fence_token?: number } = {},
  ): Promise<Result> {
    return (await this.tool("ui_release_device", { device, ...options })).structuredContent as Result
  }

  async takeover(
    device: string,
    action: "start" | "release" | "status",
    options: { reason?: string; hold_id?: string } = {},
  ): Promise<Result> {
    return (await this.tool("ui_takeover", { device, action, ...options })).structuredContent as Result
  }

  /** Whether the device can be watched live, and how many viewers are watching. Returns no frames. */
  async liveStatus(device: string): Promise<LiveStatus> {
    return (await this.tool("ui_live", { device, action: "status" })).structuredContent as LiveStatus
  }

  /**
   * Start the local dashboard (127.0.0.1, session tokens stay in the server process) and return a private link that
   * opens this device's live screen, for example to hand over during Human Takeover. Throws `UiError` with code
   * `live_unavailable` on devices without live view (remote physical iOS) or when `live-view` is off.
   */
  async liveWatch(device: string, options: { openBrowser?: boolean } = {}): Promise<LiveWatch> {
    const args = { device, action: "watch", open_browser: options.openBrowser ?? false }
    return (await this.tool("ui_live", args)).structuredContent as LiveWatch
  }

  async action(device: string, command: string, params: Params = {}, requestId?: string): Promise<Result> {
    return (await this.tool("ui_action", { device, command, params, request_id: requestId })).structuredContent as Result
  }

  async batch(device: string, steps: UiAction[], requestId?: string, policy?: "stop_on_error" | "continue_on_error", timeoutMs?: number): Promise<Params> {
    const args: Record<string, unknown> = { device, steps, request_id: requestId }
    if (policy !== undefined) args.policy = policy
    if (timeoutMs !== undefined) args.timeout_ms = timeoutMs
    return (await this.tool("ui_batch", args)).structuredContent
  }

  async actionStatus(device: string, requestId: string): Promise<Params> {
    return (await this.tool("ui_action_status", { device, request_id: requestId })).structuredContent
  }

  async health(device: string): Promise<Params> {
    return (await this.tool("ui_health", { device })).structuredContent
  }

  async extend(device: string, minutes: number): Promise<Params> {
    return (await this.tool("ui_extend", { device, minutes })).structuredContent
  }

  async assert(device: string, expect: Params): Promise<void> {
    await this.tool("ui_assert", { device, expect })
  }

  async workflow(device: string, workflow: Params, inputs: Params = {}): Promise<Params> {
    return (await this.tool("ui_workflow", { device, workflow, inputs })).structuredContent
  }

  async coordinate(scenario: Params, inputs: Params = {}): Promise<Params> {
    return (await this.tool("ui_coordinate", { scenario, inputs })).structuredContent
  }
}
