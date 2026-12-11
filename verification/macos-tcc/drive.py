"""Drive a native app on a hosted macOS runner while the runner agent's Accessibility Access alert appears (#126).

The journey types into a field and presses a button twice. Between the two rounds, the client raises the
real alert the way it appeared in #126: it briefly marks the agent's Accessibility grant as denied, makes one
prompting trust check as a child of the job (so the alert names "hosted-compute-agent"), and restores the
grant as soon as the alert is on screen. The second round then runs with the alert over the app.

--expect closed: the session must close the alert unanswered and the second round must reach the app.
--expect left:   control run with dismiss-accessibility-prompt '0'. The alert must still be on screen
                 afterwards, which shows that nothing else on the runner closes it.
Either way the agent's grant must be unchanged afterwards. Evidence goes to EVIDENCE/evidence.json.
Only for disposable GitHub-hosted runners: it edits the system TCC database.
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
import macos_tcc  # noqa: E402

DB = "/Library/Application Support/com.apple.TCC/TCC.db"
AGENT = "/opt/hca/hosted-compute-agent"
WHERE = f"where service='kTCCServiceAccessibility' and client='{AGENT}'"
PROMPTING_CHECK = ("from ApplicationServices import AXIsProcessTrustedWithOptions as check, "
                   "kAXTrustedCheckOptionPrompt as prompt; print(check({prompt: True}))")
FIELD = {"accessibility_id": "name-field"}
BUTTON = {"accessibility_id": "apply-button"}


def sqlite(statement):
    return subprocess.run(["sudo", "sqlite3", DB, statement], capture_output=True, text=True, timeout=30,
                          check=True).stdout.strip()


def grant():
    return sqlite(f"select auth_value from access {WHERE}")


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
    started = time.monotonic()
    try:
        reply = client.command(name, params, f"{step}-{int(time.time() * 1000)}")
        result = reply.get("result") or {}
        evidence["steps"].append({"step": step, "command": name, "ok": True,
                                  "ms": round((time.monotonic() - started) * 1000),
                                  **{k: result[k] for k in ("text_verification", "value") if k in result}})
        return result
    except ClientError as error:
        evidence["steps"].append({"step": step, "command": name, "ok": False, "status": error.status,
                                  "code": error.code, "ms": round((time.monotonic() - started) * 1000)})
        return None


def applied(fixture):
    try:
        return json.loads((fixture / "state.json").read_text(encoding="utf-8"))["applied"]
    except (OSError, ValueError, KeyError):
        return []


def round_trip(client, evidence, fixture, label, text):
    call(client, evidence, f"{label}-type", "text.replace", {"selector": FIELD, "text": text})
    call(client, evidence, f"{label}-press", "element.click", {"selector": BUTTON})
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and text not in applied(fixture):
        time.sleep(0.2)
    return text in applied(fixture)


def raise_alert(evidence):
    """Show the real alert for hosted-compute-agent, then put the agent's grant back."""
    if not Path(AGENT).exists():
        raise SystemExit(f"{AGENT} is missing: this check needs a GitHub-hosted macOS runner")
    evidence["grant_before"] = grant()
    sqlite(f"update access set auth_value=0 {WHERE}")
    try:
        check = subprocess.run([sys.executable, "-c", PROMPTING_CHECK], capture_output=True, text=True, timeout=30)
        evidence["prompting_check"] = check.stdout.strip() or check.stderr.strip()[-300:]
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not macos_tcc.find_alerts():
            time.sleep(0.25)
    finally:
        sqlite(f"update access set auth_value=2 {WHERE}")
    alerts = macos_tcc.find_alerts()
    evidence["alert_raised"] = alerts
    evidence["alert_requester"] = None
    deadline = time.monotonic() + 5  # the alert's text can lag its window by a moment
    while alerts and evidence["alert_requester"] is None and time.monotonic() < deadline:
        evidence["alert_requester"] = macos_tcc.alert_requester(alerts[0]["pid"])
        if evidence["alert_requester"] is None:
            time.sleep(0.25)
    evidence["alert_texts"] = macos_tcc.alert_texts(alerts[0]["pid"])[:20] if alerts else []
    evidence["grant_restored"] = grant()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--expect", choices=("closed", "left"), required=True)
    args = parser.parse_args()
    args.evidence.mkdir(parents=True, exist_ok=True)
    client = Client(wait_for_connection(), args.token_file)
    client.identify()
    evidence = {"expect": args.expect, "steps": []}
    failures = []
    try:
        _journey(client, evidence, failures, args)
    except Exception as error:
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        leftover = macos_tcc.dismiss_alerts()  # never leave the alert for later steps
        evidence["cleanup"] = leftover
        evidence["failures"] = failures
        (args.evidence / "evidence.json").write_text(json.dumps(evidence, indent=2, default=str), encoding="utf-8")
        print(json.dumps(evidence, indent=2, default=str), flush=True)
        try:
            client.close_session()
        except Exception as error:
            print(f"close_session: {error}", flush=True)
    sys.exit(1 if failures else 0)


def _journey(client, evidence, failures, args):
    call(client, evidence, "ready", "element.wait", {"selector": BUTTON, "state": "present", "timeout_ms": 30000})
    evidence["first_round"] = round_trip(client, evidence, args.fixture, "first", "first round")
    if not evidence["first_round"]:
        failures.append("the first round did not reach the app")

    raise_alert(evidence)
    subprocess.run(["screencapture", "-x", str(args.evidence / "alert-raised.png")], check=False)
    if not evidence["alert_raised"]:
        failures.append("the Accessibility Access alert did not appear, so this run proves nothing")
    elif evidence["alert_requester"] != "hosted-compute-agent":
        failures.append(f"the alert names {evidence['alert_requester']!r}, not hosted-compute-agent")

    evidence["second_round"] = round_trip(client, evidence, args.fixture, "second", "second round")
    (args.evidence / "after.png").write_bytes(client.fetch("/v1/screenshot"))
    observations = call(client, evidence, "observations", "performance.observations", {}) or {}
    evidence["system_alerts"] = observations.get("system_alerts")
    evidence["macos_privacy"] = (observations.get("startup") or {}).get("macos_privacy")
    evidence["alert_after"] = macos_tcc.find_alerts()
    evidence["grant_after"] = grant()
    evidence["trusted_after"] = macos_tcc.preflight()["accessibility"]
    evidence["applied"] = applied(args.fixture)

    if evidence["grant_after"] != "2":
        failures.append(f"the agent's Accessibility grant changed to {evidence['grant_after']!r}")
    if not evidence["trusted_after"]:
        failures.append("the job lost Accessibility trust")
    privacy = evidence["macos_privacy"] or {}
    if not privacy.get("accessibility") or (privacy.get("responsible_process") or {}).get("path") != AGENT:
        failures.append(f"startup preflight did not report a trusted session attributed to the agent: {privacy}")
    if args.expect == "closed":
        closed = [a for a in evidence["system_alerts"] or [] if a.get("closed")]
        if not evidence["second_round"]:
            failures.append("the second round did not reach the app with the alert raised")
        if evidence["alert_after"]:
            failures.append("the alert is still on screen")
        if not closed or closed[0].get("requester") != "hosted-compute-agent":
            failures.append(f"the session did not report closing the alert: {evidence['system_alerts']}")
    else:
        if not evidence["alert_after"]:
            failures.append("control: the alert went away without the session closing it")
        if evidence["system_alerts"]:
            failures.append(f"control: the session closed an alert while disabled: {evidence['system_alerts']}")


if __name__ == "__main__":
    main()
