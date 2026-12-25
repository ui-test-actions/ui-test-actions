import assert from "node:assert/strict"
import { mkdtempSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import { computeRequestTimeoutMs, UiError, UiTestClient } from "./index.ts"

test("computeRequestTimeoutMs scales ui_batch, ui_settle, ui_inspect, and ui_reserve_device", () => {
  assert.equal(computeRequestTimeoutMs(120_000, "ui_batch", { timeout_ms: 180_000 }), 210_000)
  assert.equal(computeRequestTimeoutMs(120_000, "ui_batch", { timeout_ms: 30_000 }), 120_000)
  assert.equal(computeRequestTimeoutMs(10_000, "ui_settle", { timeout_ms: 30_000 }), 60_000)
  assert.equal(computeRequestTimeoutMs(10_000, "ui_inspect", { wait_idle_ms: 5_000 }), 35_000)
  assert.equal(computeRequestTimeoutMs(10_000, "ui_reserve_device", { wait_ms: 60_000 }), 90_000)
  assert.equal(computeRequestTimeoutMs(10_000, "ui_assert", { expect: { timeout_ms: 45_000 } }), 75_000)
})

test("computeRequestTimeoutMs scales ui_action commands and clamps to [100, 1_860_000]", () => {
  assert.equal(
    computeRequestTimeoutMs(120_000, "ui_action", { command: "app.install", params: { id: "dev.app", timeout_s: 1200 } }),
    1_260_000,
  )
  assert.equal(
    computeRequestTimeoutMs(120_000, "ui_action", { command: "app.install", params: { id: "dev.app", timeout_s: 2000 } }),
    1_860_000,
  )
  assert.equal(
    computeRequestTimeoutMs(120_000, "ui_action", { command: "app.install", params: { id: "dev.app" } }),
    120_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", { command: "app.install", params: { id: "dev.app" } }),
    75_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", { command: "app.restart", params: { id: "dev.app", timeout_ms: 60_000 } }),
    120_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", { command: "app.wait_ready", params: { id: "dev.app", timeout_ms: 60_000 } }),
    90_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", { command: "element.wait", params: { timeout_ms: 30_000 } }),
    60_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", { command: "ui.settle", params: { timeout_ms: 30_000 } }),
    60_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", {
      command: "screenshot.capture",
      params: { wait_stable_ms: 5_000, timeout_ms: 15_000 },
    }),
    45_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", {
      command: "device.rotate",
      params: { direction: "left", wait_settled_ms: 10_000 },
    }),
    40_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", {
      command: "device.orientation",
      params: { orientation: "landscape", wait_settled_ms: 8_000 },
    }),
    38_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", {
      command: "pointer.click",
      params: { x: 10, y: 20, settle_timeout_ms: 25_000 },
    }),
    55_000,
  )
  assert.equal(
    computeRequestTimeoutMs(10_000, "ui_action", {
      command: "app.wait_ready",
      params: { id: "dev.app", timeout_ms: 30_000, settle_timeout_ms: 15_000 },
    }),
    75_000,
  )
})

test("computeRequestTimeoutMs preserves baseTimeoutMs for normal actions and ignores invalid numbers", () => {
  assert.equal(
    computeRequestTimeoutMs(120_000, "ui_action", { command: "pointer.click", params: { x: 10, y: 20 } }),
    120_000,
  )
  assert.equal(computeRequestTimeoutMs(120, "ui_capabilities", { device: "phone1" }), 120)
  assert.equal(computeRequestTimeoutMs(120, "ui_batch", { timeout_ms: -500 }), 120)
  assert.equal(computeRequestTimeoutMs(120, "ui_batch", { timeout_ms: Number.NaN }), 120)
  assert.equal(computeRequestTimeoutMs(120, "ui_batch", { timeout_ms: Number.POSITIVE_INFINITY }), 120)
  assert.equal(computeRequestTimeoutMs(50, "ui_capabilities", {}), 100)
})

test("UiTestClient scales per-call timeout for batch while enforcing baseTimeoutMs on normal calls", async () => {
  const dir = mkdtempSync(join(tmpdir(), "uita-ts-sdk-test-"))
  const mockServer = join(dir, "mock_mcp.mjs")
  writeFileSync(
    mockServer,
    `
import { createInterface } from "node:readline"

const rl = createInterface({ input: process.stdin })
rl.on("line", (line) => {
  const msg = JSON.parse(line)
  if (msg.id === undefined) return
  if (msg.method === "initialize") {
    process.stdout.write(JSON.stringify({
      jsonrpc: "2.0",
      id: msg.id,
      result: { protocolVersion: "2025-11-25", capabilities: { tools: {} }, serverInfo: { name: "mock", version: "1.0.0" } },
    }) + "\\n")
    return
  }
  if (msg.method === "tools/call") {
    const name = msg.params?.name
    const delayMs = name === "ui_batch" ? 550 : 750
    setTimeout(() => {
      process.stdout.write(JSON.stringify({
        jsonrpc: "2.0",
        id: msg.id,
        result: {
          content: [{ type: "text", text: JSON.stringify({ ok: true, tool: name }) }],
          structuredContent: { ok: true, tool: name },
          isError: false,
        },
      }) + "\\n")
    }, delayMs)
  }
})
`,
    "utf8",
  )

  const client = await UiTestClient.open({
    python: process.execPath,
    server: mockServer,
    sessions: join(dir, "sessions.json"),
    timeoutMs: 400,
  })
  try {
    // batch with timeoutMs=600 scales timer past 550 ms server delay -> succeeds
    const batchResult = await client.batch("phone1", [{ command: "device.info" }], undefined, undefined, 600)
    assert.deepEqual(batchResult, { ok: true, tool: "ui_batch" })

    // normal action without declared wait keeps baseTimeoutMs=400 -> times out before 750 ms reply
    await assert.rejects(
      () => client.action("phone1", "pointer.click", { x: 1, y: 2 }),
      (err: unknown) => err instanceof UiError && err.details.code === "timeout",
    )
  } finally {
    client.close()
    rmSync(dir, { recursive: true, force: true })
  }
})
