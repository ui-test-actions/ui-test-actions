"""Command-line entry point for named live runner sessions."""

import json
from pathlib import Path
import sys


def __getattr__(name):
    """Lazily expose re-exported symbols so `import ui` stays fast while mocks/imports keep working."""
    if name == "SessionGroup":
        from ui_sdk import SessionGroup
        globals()["SessionGroup"] = SessionGroup
        return SessionGroup
    if name == "ClientError":
        from agent import ClientError
        globals()["ClientError"] = ClientError
        return ClientError
    if name == "read_mapping":
        from workflow import read_mapping
        globals()["read_mapping"] = read_mapping
        return read_mapping
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sessions")
    for name in ("capabilities", "inspect", "screenshot", "action", "batch", "assert", "workflow"):
        sub.add_parser(name).add_argument("device")
    commands = sub.choices
    commands["inspect"].add_argument("--limit", type=int, default=200)
    commands["screenshot"].add_argument("output", type=Path)
    commands["action"].add_argument("operation")
    commands["action"].add_argument("--params", type=Path)
    commands["batch"].add_argument("operations", type=Path)
    for name in ("action", "batch"):
        commands[name].add_argument("--request-id")
    commands["assert"].add_argument("expectation", type=Path)
    sub.add_parser("coordinate").add_argument("scenario", type=Path)
    watch = sub.add_parser("watch", help="open the live dashboard for every session in the group")
    watch.add_argument("--port", type=int, default=0)
    watch.add_argument("--history", type=Path)
    watch.add_argument("--no-browser", action="store_true")
    commands["workflow"].add_argument("workflow", type=Path)
    for name in ("workflow", "coordinate"):
        commands[name].add_argument("--inputs", type=Path)
        commands[name].add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    from contract import BATCH_REQUEST, public_error_code, validate
    client_error = globals().get("ClientError") or __getattr__("ClientError")
    session_group_cls = globals().get("SessionGroup") or __getattr__("SessionGroup")
    read_mapping_fn = globals().get("read_mapping") or __getattr__("read_mapping")
    group = None
    try:
        group = session_group_cls.open(args.sessions)
        outcome = "passed"
        if args.command == "watch":
            # The private link is printed once; the session tokens never leave this process.
            from dashboard import serve
            serve(group, args.history, args.port, open_browser=not args.no_browser)
            return 0
        if args.command == "sessions":
            value = {"sessions": group.sessions()}
        elif args.command == "coordinate":
            value = group.coordinate(read_mapping_fn(args.scenario), args.output,
                                     inputs=read_mapping_fn(args.inputs) if args.inputs else {})
            outcome = value["status"]
        else:
            device = group.device(args.device)
            if args.command == "capabilities":
                value = device.capabilities()
            elif args.command == "inspect":
                value = device.inspect(args.limit)
            elif args.command == "screenshot":
                data = device.screenshot()
                with args.output.open("xb") as image:
                    image.write(data)
                value = {"saved": str(args.output)}
            elif args.command == "action":
                value = device.action(args.operation, read_mapping_fn(args.params) if args.params else {},
                                      request_id=args.request_id)
            elif args.command == "batch":
                data = read_mapping_fn(args.operations)
                validate(data, BATCH_REQUEST, "batch")
                value = device.batch(data["steps"], request_id=args.request_id or data.get("request_id"),
                                     policy=data.get("policy"), timeout_ms=data.get("timeout_ms"))
            elif args.command == "assert":
                value = device.expect(read_mapping_fn(args.expectation))
            else:
                value = device.run(read_mapping_fn(args.workflow), args.output,
                                   inputs=read_mapping_fn(args.inputs) if args.inputs else {})
                outcome = value["status"]
        print(json.dumps(value, ensure_ascii=False))
        return 1 if outcome != "passed" or value.get("ok") is False or value.get("satisfied") is False else 0
    except client_error as error:
        print(json.dumps({"ok": False, "http_status": error.status, "error": {"code": public_error_code(error.code),
                          "message": "The session could not complete the request."}}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        print(json.dumps({"ok": False, "error": {"message": str(error)}}, ensure_ascii=False), file=sys.stderr)
        return 2
    finally:
        close_fn = getattr(group, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
