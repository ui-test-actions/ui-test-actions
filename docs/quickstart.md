# Quick Start & Developer Recipes

This guide walks through starting a live `ui-test-actions` session (`v4.2.1`) and exercising every core capability across **GitHub Actions**, **Python SDK**, **TypeScript SDK**, **CLI**, **HTTP API**, and **MCP**.

---

## 1. Version Pinning

Choose the pinning strategy that fits your repository policy:

| Pin | Example | When to use |
|---|---|---|
| **Exact release tag (recommended)** | `ui-test-actions/ui-test-actions@v4.2.1` | Predictable, reproducible CI runs pinned to a tested patch release |
| **Floating major tag** | `ui-test-actions/ui-test-actions@v4` | Automatically receive compatible `v4.x` fixes and performance improvements |
| **Full commit SHA** | `ui-test-actions/ui-test-actions@<release-commit-sha>` | Strict supply-chain immutability in regulated environments (see [Releases](https://github.com/ui-test-actions/ui-test-actions/releases)) |

Always run client scripts (`agent.py`, `ui.py`, `ui_sdk.py`, `mcp_server.py`, `sdk/typescript/index.ts`) from the same revision as the action.

---

## 2. Start a Live Session in GitHub Actions

Add a workflow (see full platform templates in [`examples/desktop.yml`](../examples/desktop.yml), [`examples/android.yml`](../examples/android.yml), and [`examples/ios.yml`](../examples/ios.yml)):

```yaml
name: Interactive UI Test
on:
  workflow_dispatch:
    inputs:
      token_sha256:
        description: SHA-256 hex digest of a locally generated 256-bit session token
        type: string
        required: true
permissions:
  contents: read
jobs:
  session:
    runs-on: ubuntu-24.04
    timeout-minutes: 75
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: Build app
        run: bash ci/build-desktop-app.sh
      - uses: ui-test-actions/ui-test-actions@v4.2.1
        with:
          target: linux
          token-sha256: ${{ inputs.token_sha256 }}
          duration-minutes: '60'
          file-exchange: '1'
          device-isolation: '1'
          launch: bash ci/launch-desktop-app.sh
          ready: bash ci/check-desktop-ready.sh
```

Generate a fresh 256-bit token locally (never commit or print the raw token), dispatch the workflow, and download `connection.json`:

```bash
TOKEN_FILE=$(mktemp)
chmod 600 "$TOKEN_FILE"
TOKEN=$(openssl rand -hex 32)
printf '%s\n' "$TOKEN" > "$TOKEN_FILE"
TOKEN_SHA256=$(printf '%s' "$TOKEN" | openssl dgst -sha256 | awk '{print $NF}')
unset TOKEN

gh workflow run interactive.yml --repo "$REPO" -f token_sha256="$TOKEN_SHA256"

# Once the runner publishes the ui-session-* artifact:
ARTIFACT=$(gh api "repos/$REPO/actions/runs/$RUN_ID/artifacts" --jq '.artifacts[0].name')
gh run download "$RUN_ID" --repo "$REPO" --name "$ARTIFACT" --dir live-ui
```

---

## 3. Python SDK (`ui_sdk.py`)

`LiveUI` uses only the Python standard library (plus `Pillow` only if you run client-side pixel assertions) and pools persistent HTTP/1.1 keep-alive connections with `gzip` compression automatically.

### Compact Observations, Diffs, Semantic Interaction, Settling & Screenshots

```python
from pathlib import Path
from ui_sdk import LiveUI

with LiveUI.open("live-ui/connection.json", token_file) as ui:
    # 1. Inspect available commands and device metadata
    caps = ui.capabilities()
    info = ui.device_info()["result"]

    # 2. Compact snapshot (interactive elements + stable @eN refs)
    snap = ui.inspect(format="compact", interactive_only=True)["result"]
    baseline_id = snap["snapshot_id"]

    # 3. Semantic click by selector OR by @eN ref, with single-RTT settle + diff
    click_res = ui.click({"label": "Continue"}, settle="fast", return_diff=True)["result"]
    # Or by ref from the compact snapshot:
    # ui.click(ref="@e4", settle="fast", return_diff=True)

    # 4. Explicit structural diff against baseline snapshot
    diff = ui.diff(from_snapshot_id=baseline_id, format="compact")["result"]

    # 5. Explicit automatic UI settling (with volatile-widget quarantine)
    settled = ui.settle(mode="normal", return_format="compact")["result"]

    # 6. Stability-verified screenshot bound to snapshot_id
    shot = ui.screenshot(wait_stable_ms=150, bind_snapshot=True)
    Path("verified.png").write_bytes(shot["png"])

    # 7. Graceful early session termination
    ui.close_session()
```

### Server-Side Batch Execution & Dropped-Response Recovery

```python
from agent import ClientError
from ui_sdk import LiveUI

with LiveUI.open("live-ui/connection.json", token_file) as ui:
    req_id = "checkout-flow-1"
    steps = [
        {"step_id": "open", "command": "element.click", "params": {"selector": {"label": "Settings"}}},
        {"step_id": "settle", "command": "ui.settle", "params": {"mode": "fast"}},
        {"step_id": "toggle", "command": "element.toggle", "params": {"selector": {"role": "switch"}, "target_state": True}},
        {"step_id": "assert", "command": "element.assert", "params": {"selector": {"role": "switch"}, "state": "checked"}},
    ]
    try:
        res = ui.batch(steps, request_id=req_id, policy="stop_on_error")
    except ClientError as err:
        if err.code == "action_outcome_unknown":
            # Query the session-scoped action ledger instead of blindly re-sending
            res = ui.recover_action(req_id)
        else:
            raise
```

### Device Isolation & Human Takeover

```python
from ui_sdk import LiveUI

with LiveUI.open("live-ui/connection.json", token_file) as ui:
    # Reserve exclusive lock on shared/self-hosted runners (returns lease_id + fence_token)
    lease = ui.reserve_device(agent_id="ci-worker-1", ttl_ms=120_000)["result"]
    ui.heartbeat_device(lease_id=lease["lease_id"], fence_token=lease["fence_token"])

    # Pause agent mutations while a human operator inspects or logs in manually
    hold = ui.takeover_start(reason="Manual 2FA verification", ttl_ms=120_000)["result"]
    # While active, mutating commands return HTTP 423 (human_takeover_active)
    ui.takeover_release(hold_id=hold["hold_id"])

    # Release exclusive device reservation
    ui.release_device(lease_id=lease["lease_id"], fence_token=lease["fence_token"])
```

---

## 4. TypeScript SDK (`sdk/typescript/index.ts`, Node 24+)

Create a private session registry (`sessions.json`):

```json
{
  "android": { "connection": "android/connection.json", "token_file": "android.token" },
  "ios": { "connection": "ios/connection.json", "token_file": "ios.token" }
}
```

Use `UiTestClient` directly with Node 24's built-in TypeScript support:

```ts
import { writeFile } from "node:fs/promises"
import { UiTestClient } from "./sdk/typescript/index.ts"

const client = await UiTestClient.open({
  sessions: "sessions.json",
  server: "mcp_server.py",
  timeoutMs: 120_000,
})

try {
  const active = await client.sessions()
  const compact = await client.inspect("android", { format: "compact", interactive_only: true })
  await client.action("android", "element.click", { selector: { label: "Continue" } }, "continue-1")
  const delta = await client.diff("android", { format: "compact" })
  await client.settle("android", { mode: "fast", return_format: "diff" })
  await client.batch("android", [
    { command: "element.wait", params: { selector: { label: "Dashboard" }, state: "present", timeout_ms: 5000 } },
  ], "wait-dash-1")
  await writeFile("dashboard.png", await client.screenshot("android"))
  console.log({ active, compact, delta })
} finally {
  client.close()
}
```

Run the included runnable example:

```bash
node examples/sdk.ts sessions.json android screen.png
```

---

## 5. CLI Tools (`agent.py` & `ui.py`)

### Single-Session CLI (`agent.py`)

```bash
# Inspect capabilities & session health
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" capabilities
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" health

# Token-optimized observations, diffs, and settling
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" snapshot --format compact --interactive-only
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" diff --format compact
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" settle --mode fast --return-format diff

# Semantic actions & screenshots
printf '%s\n' '{"selector":{"label":"Continue"}}' > click.json
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" action element.click --params-file click.json --request-id click-1
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" screenshot after.png

# Query ledger, extend session, list devices, or toggle Human Takeover
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" action-status click-1
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" extend 15
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" devices --platform all
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" takeover start --reason "Debugging"
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" takeover release
```

### Multi-Session Registry CLI (`ui.py`)

```bash
python3 ui.py --sessions sessions.json sessions
python3 ui.py --sessions sessions.json capabilities android
python3 ui.py --sessions sessions.json inspect android --limit 100
python3 ui.py --sessions sessions.json screenshot android screen.png
python3 ui.py --sessions sessions.json action android element.click --params click.json --request-id tap-1
python3 ui.py --sessions sessions.json batch android steps.json --request-id batch-1
python3 ui.py --sessions sessions.json assert android expected.json
python3 ui.py --sessions sessions.json workflow android journey.yaml --output results
python3 ui.py --sessions sessions.json coordinate pair-scenario.json --output pair-results
```

---

## 6. Direct HTTP/1.1 API

Every SDK and CLI calls the same JSON-over-HTTP/1.1 API (`Connection: keep-alive`, `Accept-Encoding: gzip`):

```bash
URL=$(jq -r .url live-ui/connection.json)
AUTH="Authorization: Bearer $(cat "$TOKEN_FILE")"

# Session identity & capabilities
curl --compressed -fsS -H "$AUTH" "$URL/v1/session"
curl --compressed -fsS -H "$AUTH" "$URL/v2/capabilities"

# Compact snapshot
curl --compressed -fsS -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"request_id":"obs-1","command":"tree.snapshot","params":{"format":"compact","interactive_only":true}}' \
  "$URL/v2/action"

# Check action ledger by request_id (dropped-response recovery)
curl --compressed -fsS -H "$AUTH" "$URL/v2/action/obs-1"

# Fetch raw PNG screenshot
curl -fsS -H "$AUTH" "$URL/v1/screenshot" -o screen.png
```

Full endpoint and schema reference: [`docs/automation.md`](automation.md)

---

## 7. MCP Server (`mcp_server.py`)

Point any MCP-compatible host (`2025-11-25`, `2025-06-18`, or `2025-03-26`) at `mcp_server.py` over stdio:

```json
{
  "mcpServers": {
    "ui-test-actions": {
      "command": "python3",
      "args": [
        "/abs/path/to/ui-test-actions/mcp_server.py",
        "--sessions", "/private/sessions.json",
        "--output-root", "/private/ui-evidence"
      ]
    }
  }
}
```

Recommended AI agent loop via MCP:
1. Call `ui_sessions` and `ui_capabilities` to discover live targets and supported schemas.
2. Call `ui_inspect` with `format: "compact"` and `interactive_only: true` (or `ui_screenshot` when visual inspection is needed).
3. Execute semantic interactions via `ui_action` (or multi-step sequences via `ui_batch`), then call `ui_settle` (`return_format: "diff"`) or `ui_diff` to observe only what changed.

---

## 8. Advanced Workflows

### Record & Replay ([full guide](record-replay.md))

```bash
python3 agent.py record-connection.json --token-file "$RECORD_TOKEN" action trace.start
# Perform interactions via browser controller or API
python3 agent.py record-connection.json --token-file "$RECORD_TOKEN" action trace.stop > trace.json
python3 workflow.py export trace.json test.yaml
python3 workflow.py run test.yaml replay-connection.json --token-file "$REPLAY_TOKEN" --inputs inputs.json --output replay-evidence
```

### Autonomous Agent-Led Exploration ([full guide](exploration.md))

```bash
mkdir -m 700 exploration-inbox
printf '%s\n' '["python3","examples/explore_decisions.py","exploration-inbox"]' > planner.json
python3 explore.py live-ui/connection.json --token-file "$TOKEN_FILE" \
  --planner-command planner.json --planner-timeout 155 --steps 8 \
  --objective 'Complete the checkout flow and verify the confirmation screen.' \
  --output exploration-evidence
```

### Multi-Device Orchestration ([full guide](multi-device.md))

```bash
python3 coordinate.py scenario.json --devices sessions.json \
  --inputs fixtures.json --output coordinated-evidence
```

### Isolated Network Fault & Environment Testing ([full guide](environment.md))

```bash
printf '%s\n' '{"delay_ms":500,"jitter_ms":25,"loss_percent":10,"rate_kbit":512,"seconds":40}' > fault.json
python3 agent.py android/connection.json --token-file "$TOKEN_FILE" action network.profile.set --params-file fault.json
python3 agent.py android/connection.json --token-file "$TOKEN_FILE" action network.profile.get
python3 agent.py android/connection.json --token-file "$TOKEN_FILE" action network.profile.reset
```
