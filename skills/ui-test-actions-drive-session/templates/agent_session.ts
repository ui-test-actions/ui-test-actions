// Agent session template for ui-test-actions (TypeScript SDK over the local MCP server).
// Run from a checkout of ui-test-actions at the same revision as the action:
//   node --experimental-strip-types agent_session.ts sessions.json android
// sessions.json maps device names to {"connection": ..., "token_file": ...}; the token never reaches this process.
import { UiError, UiTestClient, type Params } from "../../../sdk/typescript/index.ts"

const [sessions, device] = process.argv.slice(2)
const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

const client = await UiTestClient.open({ sessions, server: "mcp_server.py", timeoutMs: 120_000 })
try {
  const live = (await client.sessions()).find((s) => s.device === device)
  if (!live?.available) throw new Error(`Device ${device} is not live`)
  if (live.seconds_remaining < 600) await client.extend(device, 30)

  const caps = await client.capabilities(device)
  const has = (command: string) => command in caps.commands

  // Compact snapshot: refs (@eN) stay valid until the next mutation.
  const tree = await client.inspect(device, { format: "compact", interactive_only: true })
  console.log(JSON.stringify(tree).slice(0, 400))

  const act = async (command: string, params: Params) => {
    for (let attempt = 0; attempt < 18; attempt++) {
      try {
        const reply = await client.action(device, command, { settle: "fast", ...params })
        await pause(1500)
        return reply
      } catch (error) {
        // 423 human_takeover_active: a person holds the screen; wait and retry.
        if (error instanceof UiError && JSON.stringify(error.details).includes("human_takeover_active")) {
          await pause(5000)
          continue
        }
        throw error
      }
    }
    throw new Error("Human Takeover did not end within 90 s")
  }

  await act("element.click", { selector: { role: "button", label: "New", visible: true } })
  if (has("text.replace")) {
    const reply = await act("text.replace", { selector: { role: "textbox", index: 0 }, text: "Hello" })
    console.log("text_verification:", reply.result?.text_verification)
  }
  const found = await client.action(device, "element.find", { selector: { role: "button", visible: true } })
  console.log("matched:", found.result?.matched) // {matched, nodes}

  const status = await client.liveStatus(device)
  console.log("live viewers:", status.viewers)
} finally {
  client.close()
}
