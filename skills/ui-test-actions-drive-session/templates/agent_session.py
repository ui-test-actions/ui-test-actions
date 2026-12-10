"""Agent session template for ui-test-actions (Python SDK).

Run from a checkout of ui-test-actions at the same revision as the action:

    python3 agent_session.py live-ui/connection.json ~/.ui-token evidence/

The token file holds the raw session token (mode 0600). This script never prints it.
"""

from pathlib import Path
import json
import sys
import time

from agent import ClientError
from ui_sdk import LiveUI

PACE_S = 1.5  # leave time between UI actions when a person watches Live View


def result(reply):
    """`LiveUI.action` answers the full envelope {"ok": ..., "result": {...}}."""
    return reply.get("result") or {}


def act(ui, command, params, log):
    """Send one mutating command, settle inline, and log latency. Waits out Human Takeover."""
    params = {"settle": "fast", **params}
    for _ in range(18):  # up to 90 s of Human Takeover
        started = time.monotonic()
        try:
            reply = ui.action(command, params)
        except ClientError as error:
            if error.status == 423 and error.code == "human_takeover_active":
                time.sleep(5)
                continue
            log.append({"command": command, "params": params, "status": error.status, "code": error.code,
                        "ms": round((time.monotonic() - started) * 1000)})
            raise
        log.append({"command": command, "params": params, "ok": reply.get("ok"),
                    "ms": round((time.monotonic() - started) * 1000)})
        time.sleep(PACE_S)
        return result(reply)
    raise RuntimeError("Human Takeover did not end within 90 s")


def snapshot(ui):
    """A compact, interactive-only snapshot. Its @eN refs are valid until the next mutation."""
    return result(ui.inspect(format="compact", interactive_only=True))


def main(connection, token_file, evidence):
    evidence = Path(evidence)
    evidence.mkdir(parents=True, exist_ok=True)
    log = []
    with LiveUI.open(connection, token_file) as ui:
        caps = ui.capabilities()
        commands = set(caps.get("commands", {}))
        if ui.identify().get("seconds_remaining", 0) < 600:
            ui.extend(30)

        tree = snapshot(ui)
        (evidence / "tree-0.txt").write_text(tree.get("text", json.dumps(tree)), encoding="utf-8")

        # Act on a selector (stable across snapshots) or on a fresh ref from `tree`.
        act(ui, "element.click", {"selector": {"role": "button", "label": "New", "visible": True}}, log)

        if "text.replace" in commands:
            out = act(ui, "text.replace", {"selector": {"role": "textbox", "index": 0}, "text": "Hello"}, log)
            if out.get("text_verification") != "verified":
                # unverified: confirm another way (assert, screenshot) before you rely on it
                ui.assert_element({"role": "textbox", "index": 0}, expected={"value": "Hello"})

        found = result(ui.action("element.find", {"selector": {"role": "button", "visible": True}}))
        print("buttons:", found.get("matched"))  # {"matched": n, "nodes": [...]}

        alert = result(ui.action("alert.present", {}))
        if alert.get("present"):
            act(ui, "alert.accept", {}, log)

        (evidence / "final.png").write_bytes(ui.screenshot())
    (evidence / "calls.jsonl").write_text("".join(json.dumps(e) + "\n" for e in log), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:4])
