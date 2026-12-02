"""Check iOS native typing's read-back on a real simulator, from inside the job (#56).

Each case relaunches the fixture with its launch flags, then types a URL into the field with `method: native`:
1. `-UITestRefuseFocus YES`: the field never takes focus, so the keys reach no field. The command must fail with
   `409 text_mismatch`, reason `unchanged`, never report success.
2. No flags: the field must hold the URL and the result must say `text_verification: verified`.
3. `-UITestRepeatSlash YES`: every typed slash lands twice. The command must fail with `text_mismatch`, reason
   `different`, naming what the field holds.
4. `-UITestIgnoreSelectAll YES` (#59): the field refuses Select All, as Compose fields do. After typing the URL,
   `text.clear` must leave the field empty and say `text_verification: verified`; typing a new name must then give
   exactly that name, not the old text with the name appended.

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


def relaunch(*flags):
    device, bundle = os.environ["AXE_DEVICE"], os.environ["AXE_APP"]
    subprocess.run(["xcrun", "simctl", "terminate", device, bundle], check=False, timeout=30)
    args = [part for flag in flags for part in (flag, "YES")]
    subprocess.run(["xcrun", "simctl", "launch", device, bundle, *args], check=True, timeout=60)
    time.sleep(2.0)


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

        def held_by(node):
            return str((node or {}).get("value") or (node or {}).get("text") or "")

        def expect_mismatch(case, reason, typed, held):
            if not isinstance(typed, ClientError):
                failures.append(f"{case}: typing reported success: {typed} (field holds {held!r})")
            elif typed.code != "text_mismatch" or (typed.details or {}).get("reason") != reason:
                failures.append(f"{case}: expected text_mismatch ({reason}), got {typed.code} {typed.details}")

        relaunch("-UITestRefuseFocus")
        call(client, evidence, "settle-unfocused", "ui.settle", {"mode": "fast"})
        typed, before, after = type_url(client, evidence, "unfocused")
        evidence["unfocused"] = {"before": before, "after": after}
        (args.evidence / "unfocused.png").write_bytes(client.fetch("/v1/screenshot"))
        held = held_by(after)
        if URL in held:
            failures.append(f"unfocused: the fixture took the text, so this check proves nothing: {held!r}")
        expect_mismatch("unfocused", "unchanged", typed, held)

        relaunch()
        call(client, evidence, "settle-plain", "ui.settle", {"mode": "fast"})
        typed, before, after = type_url(client, evidence, "plain")
        evidence["plain"] = {"before": before, "after": after}
        (args.evidence / "plain.png").write_bytes(client.fetch("/v1/screenshot"))
        held = held_by(after)
        if isinstance(typed, ClientError):
            failures.append(f"plain: typing failed: {typed.code} {typed.details}")
        elif typed.get("text_verification") != "verified":
            failures.append(f"plain: typing was not verified: {typed} (field holds {held!r})")
        if URL not in held:
            failures.append(f"plain: the field does not hold the typed URL: {held!r}")

        relaunch("-UITestRepeatSlash")
        call(client, evidence, "settle-repeat", "ui.settle", {"mode": "fast"})
        typed, before, after = type_url(client, evidence, "repeat")
        evidence["repeat"] = {"before": before, "after": after}
        (args.evidence / "repeat.png").write_bytes(client.fetch("/v1/screenshot"))
        held = held_by(after)
        if "///" not in held:
            failures.append(f"repeat: the fixture did not repeat the slash, so this check proves nothing: {held!r}")
        expect_mismatch("repeat", "different", typed, held)
        if isinstance(typed, ClientError) and "///" not in str((typed.details or {}).get("field_value")):
            failures.append(f"repeat: the mismatch does not name the repeated slash: {typed.details}")

        relaunch("-UITestIgnoreSelectAll")
        call(client, evidence, "settle-clear", "ui.settle", {"mode": "fast"})
        typed, before, after = type_url(client, evidence, "clear-typed")
        if isinstance(typed, ClientError) or URL not in held_by(after):
            failures.append(f"clear: the URL was not typed first, so this check proves nothing: {held_by(after)!r}")
        cleared = call(client, evidence, "clear", "text.clear", {"selector": FIELD})
        time.sleep(1.0)
        after_clear = field_node(client, evidence, "clear-after")
        renamed = call(client, evidence, "clear-retype", "text.insert",
                       {"text": "Renamed", "method": "native", "replace": False, "selector": FIELD})
        time.sleep(1.0)
        after_rename = field_node(client, evidence, "clear-renamed")
        evidence["clear"] = {"after_clear": after_clear, "after_rename": after_rename}
        (args.evidence / "clear.png").write_bytes(client.fetch("/v1/screenshot"))
        if isinstance(cleared, ClientError):
            failures.append(f"clear: text.clear failed: {cleared.code} {cleared.details}")
        elif cleared.get("text_verification") != "verified":
            failures.append(f"clear: text.clear was not verified: {cleared}")
        if URL[:4] in held_by(after_clear):
            failures.append(f"clear: the field still holds text after text.clear: {held_by(after_clear)!r}")
        if isinstance(renamed, ClientError) or held_by(after_rename) != "Renamed":
            failures.append(f"clear: retyping gave {held_by(after_rename)!r}, not exactly 'Renamed'")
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
