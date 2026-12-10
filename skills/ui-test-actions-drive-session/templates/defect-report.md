# Structured Defect & Friction Report: <app> on <platform> via ui-test-actions <version>

- Session: `<session id>`, runner `<os image>`, display `<WxH>`, backend `<driver>`
- Workflow run: <link>
- Evidence: `<directory>` (screenshots, tree dumps, `calls.jsonl` with every timed call)
- Totals: <n> actions, <n> non-2xx. Latency p50 <ms>, p90 <ms>, max <ms>.

## 1. Step table

| # | Step | Result | Observed | Latency |
| --- | --- | --- | --- | --- |
| 1 | `capabilities` | PASS | <n> commands advertised | <ms> |
| 2 | ... | PASS / FAIL / PARTIAL | ... | ... |

## 2. Defects and friction

### D1: <one-line title>
- Platform/app/state: <OS, app, screen or dialog, what was focused>
- Command: `<command>` `<exact JSON params>`
- Expected: <behaviour>
- Actual: <HTTP status, error code, payload excerpt, or UI result>
- Evidence: <tree.snapshot excerpt (a few lines)>, `<screenshot path>`, <latency ms>
- Repro: <minimal sequence>
- Classification: ui-test-actions bug | missing/misleading doc | target app quirk | infrastructure (runner/tunnel)
- Already known as: #<issue> | new

## 3. Smaller friction notes

## 4. Not covered
