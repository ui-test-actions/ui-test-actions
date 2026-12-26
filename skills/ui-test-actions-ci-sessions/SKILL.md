---
name: ui-test-actions-ci-sessions
description: Start a live ui-test-actions session on GitHub Actions and connect an agent to it. Covers desktop apps on Linux (ubuntu-24.04), Windows (windows-2025) and macOS (macos-15), the Android emulator, the iOS Simulator on macOS, iOS on Linux with DarwinKit x86sim (ios-backend x86sim), remote physical iPhones over Tailscale, and 2–6 seat groups (group@v5). Includes token handling, transports, Live View, artifact pickup, and private handling of Apple inputs.
---

# `ui-test-actions-ci-sessions`: start a live UI session on GitHub Actions

Use this skill when a workflow must start an app on a hosted runner and hold it open for an agent or a person. To drive the session once it is up, use [`ui-test-actions-drive-session`](../ui-test-actions-drive-session/SKILL.md).

## 1. Strict rules
- **Token digest only.**
  - Generate the token locally with [`../ui-test-actions-drive-session/scripts/new-session-token.sh`](../ui-test-actions-drive-session/scripts/new-session-token.sh).
  - Pass only its SHA-256 as the `token_sha256` dispatch input (→ `token-sha256:`).
  - Never commit, echo or store the raw token in a secret, log or artifact.
- **Pin the action, and run the clients from the same revision.** Use `@v5` (floating major), an exact `@v5.x.y`, or a commit SHA. Check out the same ref when you run `ui.py`, `ui_sdk.py` or `mcp_server.py`.
- **Allowlist what the agent may touch.**
  - `app-ids` lists the apps the agent may launch, kill or reset.
  - `app-installs` maps each app to its build output.
  - `deeplink-schemes` lists the URL schemes it may open.
  - `launch` and `ready` are trusted scripts written by the workflow author, never by the agent.
- **Keep Apple inputs private.** `XcodeSystemResources.pkg`, Xcode SDKs and runtimes may only travel through **private** repositories as `retention-days: 1` artifacts. Delete them in `if: always()` steps. Never upload them to a public repository, release or cache.
- **Use least privilege.** Set `permissions: contents: read` and `persist-credentials: false`. Put physical-device secrets behind a protected `environment`.

## 2. Choose a template

```text
What runs the app?
├── Desktop app ───────────── Linux / Windows / macOS → templates/desktop.yml (choice input: target)
├── Android app ───────────── emulator on ubuntu-24.04 (KVM) → templates/android-emulator.yml
│                             physical phone on a private network → remote-android-endpoint (docs/remote-physical-devices.md)
├── iOS app
│   ├── Simulator on macOS (CoreSimulator, Xcode) ─→ templates/ios-simulator-macos.yml
│   ├── Simulator on Linux (no Mac minutes) ───────→ templates/ios-x86sim-linux.yml
│   │       DarwinKit x86sim (ios-linux/darwinkit) + ios-backend: x86sim; private repo; the .pkg comes from a macOS job;
│   │       transport: local (agent in the job) or private: public tunnels are refused
│   └── Physical iPhone (no Mac attached) ─────────→ templates/ios-physical-tailscale.yml
│           Tailscale + one-time pairing bundle; serialized Live View, no device.biometric
└── Several devices talking to each other (chat, handoff) → templates/group-two-seats.yml (group@v5, 2–6 seats)
```

| Target | Runner | Template | Live View | Notes |
| --- | --- | --- | --- | --- |
| `linux` | `ubuntu-24.04` | [`desktop.yml`](templates/desktop.yml) | yes | Xvfb + Openbox + AT-SPI. `display-size` (default `1280x800`) |
| `windows` | `windows-2025` | [`desktop.yml`](templates/desktop.yml) | yes | UI Automation. Java apps use the Java Access Bridge |
| `macos` | `macos-15` | [`desktop.yml`](templates/desktop.yml) | yes | AX. The runner's local-network prompt is denied automatically (`dismiss-host-network-prompt`). On `macos-26`, the agent's Accessibility Access alert is closed unanswered (`dismiss-accessibility-prompt`) |
| `android` | `ubuntu-24.04` | [`android-emulator.yml`](templates/android-emulator.yml) | yes | `device: emulator-5554`. `android-ime: '1'` for Unicode text |
| `ios` (CoreSimulator) | `macos-15` | [`ios-simulator-macos.yml`](templates/ios-simulator-macos.yml) | yes | `device:` the simulator UDID |
| `ios` + `ios-backend: x86sim` | `ubuntu-24.04` | [`ios-x86sim-linux.yml`](templates/ios-x86sim-linux.yml) | yes | `device:` the x86sim device name. `transport: local` or `private` only. Allow a 600 s startup |
| `ios` remote physical | `ubuntu-24.04` | [`ios-physical-tailscale.yml`](templates/ios-physical-tailscale.yml) | yes (serialized) | `ios-device-transport: tailscale`, `remote-ios-host` |
| group | any | [`group-two-seats.yml`](templates/group-two-seats.yml) | per seat | `transport: local`, and the manifest goes to `run-command` |

## 3. Start and connect

1. **Token:**
   ```bash
   digest=$(skills/ui-test-actions-drive-session/scripts/new-session-token.sh ~/.ui-token)
   ```
2. **Dispatch** the workflow and find its run:
   ```bash
   gh workflow run live-session.yml -R OWNER/REPO -f token_sha256="$digest"
   ```
   Then get the run id from `gh run list -R OWNER/REPO -w live-session.yml -L 1`.
3. **Pick up the connection.** The session publishes a `ui-session-*` artifact holding `connection.json` once `ready` passes. Job logs are not readable until the job ends, so wait for the artifact instead:
   ```bash
   skills/ui-test-actions-ci-sessions/scripts/fetch-connection.sh OWNER/REPO RUN_ID live-ui
   ```
4. **Connect:**
   - Python: `LiveUI.open("live-ui/connection.json", "~/.ui-token")`
   - Several devices or MCP: list them in `sessions.json` (see [the drive-session templates](../ui-test-actions-drive-session/templates/sessions.json)).
5. **Hold:**
   - The session lives for `duration-minutes` (1–180). The agent extends it with `extend(minutes)`.
   - Set the job's `timeout-minutes` above the longest hold you expect.
   - Do not cancel a run someone is watching; let it end.

## 4. Transports
- `auto` / `cloudflare-quick` (default): a Cloudflare Quick Tunnel with no account. Rarely the connector registers no edge (`tunnel.ConnectorUnavailable`). Re-run the job.
- `cloudflare-named`: a fixed hostname with `tunnel-hostname`, `tunnel-token` (secret), and optionally `access-client-id` / `access-client-secret`.
- `private`: a private or CGNAT address (Tailscale) with `private-address` and `origin-port`.
- `local`: loopback only. Use it for a group's `run-command`, or for clients that run in the same job. Start such a client in the background before the action step, which holds the job.
- `ios-backend: x86sim` accepts only `local` and `private`. With `auto`, `cloudflare-quick` or `cloudflare-named`, the session fails at startup.
- `transport-fallback: local` is opt-in only.

## 5. Live View
- `live-view: 'true'` (the default) lets authenticated viewers watch. Capture runs only while someone watches. `live-max-viewers` (1–8) and `live-cpu-percent` (1–50) bound the cost.
- Open it from the agent side with `python3 ui.py --sessions sessions.json watch` or MCP `ui_live {"action": "watch"}`. Remote physical iOS serializes live frames with automation commands (`min_interval: 0.5 s`) so frames never contend with commands over the RSD tunnel.
- A viewer who presses **Take over** pauses automation (HTTP 423) until they release it.

## 6. iOS on Linux (`x86sim`): ownership of failures
- **x86sim itself:** boot, runtime fetch, `x86sim ctl xip`, Vulkan/Lavapipe, `wait home` timeouts, app install or launch inside the guest. These belong to DarwinKit (`ios-linux/darwinkit`); report them at `ios-linux/darwinkit`.
- **ui-test-actions:** the session, tunnel, tree mapping, command results, Live View frames, `device.biometric` dispatch. These are in the `ios_x86sim.py` driver; report them at `ui-test-actions/ui-test-actions`.
- Check `x86sim --phone "$SIM" screenshot` and the boot log first. When x86sim answers correctly and the session answers wrongly, the bug is in ui-test-actions.

## 7. Included resources
- Desktop (Linux, Windows, macOS): [`templates/desktop.yml`](templates/desktop.yml)
- Android emulator: [`templates/android-emulator.yml`](templates/android-emulator.yml)
- iOS Simulator on macOS: [`templates/ios-simulator-macos.yml`](templates/ios-simulator-macos.yml)
- iOS on Linux with x86sim (private two-job pipeline): [`templates/ios-x86sim-linux.yml`](templates/ios-x86sim-linux.yml)
- Remote physical iOS over Tailscale: [`templates/ios-physical-tailscale.yml`](templates/ios-physical-tailscale.yml)
- Multi-device group: [`templates/group-two-seats.yml`](templates/group-two-seats.yml)
- Artifact pickup: [`scripts/fetch-connection.sh`](scripts/fetch-connection.sh)
- Platform and transport reference: [`references/platform-reference.md`](references/platform-reference.md)
