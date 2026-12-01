"""Drive the WKWebView checkbox fixture from inside the job, as a consumer would (#49).

Waits for the action's connection, finds the checkbox the way the issue did, clicks it once by id and
snapshot, waits for the gated button, then toggles the checkbox back. Writes every result to evidence.json.
With --expect-fixed it fails unless the click checked the box and the button became enabled.
"""

import argparse
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from agent import Client, ClientError  # noqa: E402

CHECKBOX = {"label_contains": "I reviewed every destination, replacement and final order.", "role": "checkbox",
            "enabled": True}
COPY = {"name": "Confirm local image copy", "role": "button"}


def wait_for_connection(timeout_s=900):
    runner_temp = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for candidate in sorted(runner_temp.glob("ui-session-*/connection.json")):
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        time.sleep(2)
    raise SystemExit("no connection.json")


def call(client, evidence, step, name, params):
    try:
        reply = client.command(name, params, f"{step}-{int(time.time() * 1000)}")
        evidence["steps"].append({"step": step, "command": name, "params": params, "ok": True,
                                  "result": reply.get("result")})
        return reply.get("result") or {}
    except ClientError as error:
        evidence["steps"].append({"step": step, "command": name, "params": params, "ok": False,
                                  "status": error.status, "code": error.code, "details": error.details})
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--expect-fixed", action="store_true")
    args = parser.parse_args()
    args.evidence.mkdir(parents=True, exist_ok=True)
    client = Client(wait_for_connection(), args.token_file)
    client.identify()
    evidence = {"steps": []}
    failures = []
    try:
        evidence["capabilities_version"] = json.loads(client.fetch("/v2/capabilities")).get("version")
        call(client, evidence, "settle", "ui.settle", {"mode": "fast"})
        found = call(client, evidence, "find", "element.wait",
                     {"selector": CHECKBOX, "state": "present", "timeout_ms": 20000}) and \
            call(client, evidence, "find", "element.find", {"selector": CHECKBOX})
        nodes = (found or {}).get("nodes") or []
        if len(nodes) != 1:
            failures.append(f"expected one checkbox, found {len(nodes)}")
        else:
            node = nodes[0]
            evidence["checkbox_node"] = node
            (args.evidence / "before.png").write_bytes(client.fetch("/v1/screenshot"))
            clicked = call(client, evidence, "click", "element.click",
                           {"id": node["id"], "snapshot_id": found["snapshot_id"], "settle": "fast",
                            "settle_timeout_ms": 2000, "return_diff": True})
            evidence["click_method"] = (clicked or {}).get("method", "pointer")
            enabled = call(client, evidence, "copy-enabled", "element.wait",
                           {"selector": COPY, "state": "enabled", "timeout_ms": 5000})
            (args.evidence / "after-click.png").write_bytes(client.fetch("/v1/screenshot"))
            if clicked is None:
                failures.append("element.click failed")
            if enabled is None:
                failures.append("the checkbox click did not enable 'Confirm local image copy'")
            toggled = call(client, evidence, "toggle-back", "element.toggle",
                           {"selector": CHECKBOX, "target_state": False})
            if toggled is None or toggled.get("after") is not False:
                failures.append(f"element.toggle did not uncheck the box: {toggled}")
            if call(client, evidence, "copy-disabled", "element.wait",
                    {"selector": COPY, "state": "disabled", "timeout_ms": 5000}) is None:
                failures.append("unchecking did not disable 'Confirm local image copy'")
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        try:
            client.close_session()
        except Exception as error:
            evidence["close_error"] = str(error)
    evidence["failures"] = failures
    (args.evidence / "evidence.json").write_text(json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"click_method": evidence.get("click_method"), "failures": failures,
                      "checkbox_bounds": (evidence.get("checkbox_node") or {}).get("bounds")}, indent=2))
    return 1 if failures and args.expect_fixed else 0


if __name__ == "__main__":
    sys.exit(main())
