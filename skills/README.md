# Agent skills for ui-test-actions

Each folder is a self-contained skill: a `SKILL.md` with YAML frontmatter (`name`, `description`), plus `references/`, `templates/` and `scripts/` that the skill links to. Load a skill when its description matches the task.

| Skill | Use it to |
| --- | --- |
| [`ui-test-actions-drive-session`](ui-test-actions-drive-session/SKILL.md) | Drive a live session from an agent: MCP, `ui.py`, the Python and TypeScript SDKs, snapshots and refs, selectors, settle, gestures, text entry, alerts, Live View and Human Takeover, plus the defect report format |
| [`ui-test-actions-ci-sessions`](ui-test-actions-ci-sessions/SKILL.md) | Start a session on GitHub Actions: desktop on Linux, Windows and macOS, Android emulator, iOS Simulator on macOS, iOS on Linux (`x86sim`), remote physical iOS over Tailscale, and multi-device groups |

The full command contract is in [`docs/automation.md`](../docs/automation.md). Client setup is in [`docs/clients.md`](../docs/clients.md).
