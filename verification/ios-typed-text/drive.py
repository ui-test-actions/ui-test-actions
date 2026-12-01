"""Check iOS native typing's read-back on a real simulator, from inside the job (#56).

1. Types a URL into the fixture's field with `method: native`. The field must hold it and the result must say
   `text_verification: verified`.
2. Relaunches the fixture with `-UITestRepeatSlash YES`, so every typed slash lands twice, and types the same URL.
   The command must fail with `409 text_mismatch` naming what the field holds, never report success.

Every result and the field's node before and after each step go to evidence.json. With --expect-fixed it exits
non-zero unless both checks hold.
"""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from agent import Client, ClientError  # noqa: E402

URL = "http://127.0.0.1:8766/v1"
FIELD = {"resource_id": "fixture.field"}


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
    """The command's result, or the ClientError it raised; both are recorded."""
    try:
        reply = client.command(name, params, f"{step}-{int(time.time() * 1000)}")
        evidence["steps"].append({"step": step, "command": name, "params": params, "ok": True,
                                  "result": reply.get("result")})
        return reply.get("result") or {}
    except ClientError as error:
        evidence["steps"].append({"step": step, "command": name, "params": params, "ok": False,
                                  "status": error.status, "code": error.code, "details": error.details})
        return error


def field_node(client, evidence, step):
    found = call(client, evidence, step, "element.find", {"selector": FIELD})
    nodes = found.get("nodes") if isinstance(found, dict) else None
    return nodes[0] if nodes else None


def relaunch(repeat_slash):
    device, bundle = os.environ["AXE_DEVICE"], os.environ["AXE_APP"]
    subprocess.run(["xcrun", "simctl", "terminate", device, bundle], check=False, timeout=30)
    args = ["-UITestRepeatSlash", "YES"] if repeat_slash else []
    subprocess.run(["xcrun", "simctl", "launch", device, bundle, *args], check=True, timeout=60)


def type_url(client, evidence, step):
    present = call(client, evidence, f"{step}-wait", "element.wait",
                   {"selector": FIELD, "state": "present", "timeout_ms": 20000})
    if isinstance(present, ClientError):
        return present, None, None
    before = field_node(client, evidence, f"{step}-before")
    typed = call(client, evidence, step, "text.insert",
                 {"text": URL, "method": "native", "replace": False, "selector": FIELD})
    time.sleep(1.0)
    after = field_node(client, evidence, f"{step}-after")
    return typed, before, after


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

        typed, before, after = type_url(client, evidence, "plain")
        evidence["plain"] = {"before": before, "after": after}
        (args.evidence / "plain.png").write_bytes(client.fetch("/v1/screenshot"))
        held = str((after or {}).get("value") or (after or {}).get("text") or "")
        if isinstance(typed, ClientError):
            failures.append(f"plain typing failed: {typed.code} {typed.details}")
        elif typed.get("text_verification") != "verified":
            failures.append(f"plain typing was not verified: {typed} (field holds {held!r})")
        if URL not in held:
            failures.append(f"the field does not hold the typed URL: {held!r}")

        relaunch(repeat_slash=True)
        call(client, evidence, "settle-repeat", "ui.settle", {"mode": "fast"})
        typed, before, after = type_url(client, evidence, "repeat")
        evidence["repeat"] = {"before": before, "after": after}
        (args.evidence / "repeat.png").write_bytes(client.fetch("/v1/screenshot"))
        held = str((after or {}).get("value") or (after or {}).get("text") or "")
        if "///" not in held:
            failures.append(f"the fixture did not repeat the slash, so this check proves nothing: {held!r}")
        if not isinstance(typed, ClientError):
            failures.append(f"typing into a field that repeated a key reported success: {typed} (field holds {held!r})")
        elif typed.code != "text_mismatch" or "///" not in str((typed.details or {}).get("field_value")):
            failures.append(f"expected text_mismatch naming the repeated slash, got {typed.code} {typed.details}")
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        try:
            client.close_session()
        except Exception as error:
            evidence["close_error"] = str(error)
    evidence["failures"] = failures
    (args.evidence / "evidence.json").write_text(json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"failures": failures,
                      "text_inserts": [s for s in evidence["steps"] if s["command"] == "text.insert"]},
                     indent=2, ensure_ascii=False))
    return 1 if failures and args.expect_fixed else 0


if __name__ == "__main__":
    sys.exit(main())
