#!/usr/bin/env python3
"""A synthetic x86sim CLI for verifying the Linux x86Sim live-view path.

THIS IS NOT A SIMULATOR. There is no public x86Sim runtime in this repository and none is downloadable on a
GitHub-hosted runner, so this script implements exactly the CLI surface that ``ios_x86sim.X86Sim`` invokes and
renders a small, synthetic 393x852 framebuffer instead. Every measurement taken against it is labelled
"synthetic x86sim CLI" in the report.

State lives in one JSON file (``X86SIM_FAKE_STATE``) so separate CLI processes share one "device":

* a moving 40x40 block (30 Hz tick) that produces small dirty rectangles,
* full-screen app <-> springboard transitions,
* modal Files / Photos / Contacts sheets covering the lower half,
* a plain focused text field and a redacted secure field that accepts ``type --into @e1`` (#130),
* a guest pasteboard for ``pbcopy`` (stdin) / ``pbpaste``,
* configurable screenshot latency and injected transient failures (``X86SIM_FAKE_CONFIG``).

Each invocation appends one JSON line to ``X86SIM_FAKE_LOG``; the benchmark uses that log to prove that live
view only ever calls ``screenshot`` during capture and that no recovery probe is issued.

Pillow is required only for screenshot rendering. This file is Linux-only harness code and is never imported by
``tests/``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

SCREEN = (393, 852)
DEVICE_PID = 777
SECURE_FIELD_ID = "secure-field"
TEXT_FIELD_ID = "input-field"
PICKER_BUNDLES = {
    "files": "com.apple.DocumentManagerUICore.Service",
    "photos": "com.apple.mobileslideshow.photospicker",
    "contacts": "com.apple.ContactsUI.ContactsViewService",
}
SPRINGBOARD = "com.apple.springboard"
DEFAULT_APP = "dev.uitest.fixture"
MOTION_HZ = 30
# Tap targets in the synthetic main screen (logical points).
PICKER_BUTTONS = {"files": (20, 755), "photos": (140, 755), "contacts": (260, 755)}
SECURE_BUTTON = (20, 665)
BACK_BUTTON = (300, 690)
SHEET_TOP = SCREEN[1] // 2


def _state_path() -> Path:
    if path := os.environ.get("X86SIM_FAKE_STATE"):
        return Path(path)
    data = Path(os.environ.get("X86SIM_DATA") or ".")
    return data / "fake-x86sim-state.json"


def _config_path() -> Path:
    if path := os.environ.get("X86SIM_FAKE_CONFIG"):
        return Path(path)
    return _state_path().with_name("fake-x86sim-config.json")


def _log_path() -> Path | None:
    path = os.environ.get("X86SIM_FAKE_LOG")
    return Path(path) if path else None


def default_state(app_id: str, phone: str) -> dict:
    return {
        "phone": phone,
        "app": app_id,
        "apps": [app_id],
        "installed": True,
        "running": True,
        "pid": DEVICE_PID,
        "front": [app_id],
        "app_state": "main",
        "text_value": "",
        "secure_value": "Synthetic-Secret-1!",
        "orientation": "portrait",
        "keyboard_visible": False,
        "biometric": {"enrolled": False, "last": None},
    }


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


def load_state(app_id: str, phone: str) -> dict:
    path = _state_path()
    state = _read_json(path)
    if state is None:
        state = default_state(app_id, phone)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_json(path, state)
    state.setdefault("app", app_id)
    state.setdefault("phone", phone)
    state.setdefault("pid", DEVICE_PID)
    return state


def save_state(state: dict) -> None:
    _write_json(_state_path(), state)


def load_config() -> dict:
    return _read_json(_config_path()) or {}


def save_config(config: dict) -> None:
    _write_json(_config_path(), config)


def append_log(argv: list[str]) -> None:
    path = _log_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"t": round(time.time(), 3), "argv": argv}) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------------------------
# Synthetic framebuffer


def _draw_text(draw, xy, text, fill):
    draw.text(xy, text, fill=fill)


def _element(app, ref, role, label, value, identifier, frame, *, pid=DEVICE_PID, focused=False,
             enabled=True, layer="", remote=False, oid="", **extra):
    element = {
        "ref": ref, "app": app, "pid": pid, "oid": oid or f"oid-{ref}", "role": role,
        "label": label, "value": value, "id": identifier,
        "frame": [int(v) for v in frame], "enabled": enabled, "focused": focused,
        "selected": False, "covered": False, "offscreen": False,
    }
    if layer:
        element["layer"] = layer
    if remote:
        element["remote"] = True
    element.update(extra)
    return element


def snapshot_elements(state: dict, app_id: str) -> list[dict]:
    mode = state.get("app_state") or "main"
    elements: list[dict] = []
    if mode == "home":
        elements.append(_element(SPRINGBOARD, "e1", "button", "Fixture app", "", "springboard-icon",
                                 (40, 120, 80, 80), pid=1, layer="system"))
        return elements
    if mode == "secure":
        elements.append(_element(
            app_id, "e1", "securefield", "Password", state.get("secure_value", ""), SECURE_FIELD_ID,
            (40, 260, 300, 56), focused=True, oid="oid-secure",
        ))
        elements.append(_element(app_id, "e2", "button", "Back", "", "secure-back", (290, 670, 80, 40)))
        return elements
    app = state.get("front", [app_id])[0]
    elements.append(_element(
        app_id, "e1", "textfield", "Name", state.get("text_value", ""), TEXT_FIELD_ID,
        (40, 270, 300, 60), focused=True, oid="oid-text",
    ))
    elements.append(_element(app_id, "e2", "button", "Open Files picker", "", "open-files",
                             (*PICKER_BUTTONS["files"], 110, 50)))
    elements.append(_element(app_id, "e3", "button", "Open Photos picker", "", "open-photos",
                             (*PICKER_BUTTONS["photos"], 110, 50)))
    elements.append(_element(app_id, "e4", "button", "Open Contacts picker", "", "open-contacts",
                             (*PICKER_BUTTONS["contacts"], 110, 50)))
    elements.append(_element(app_id, "e5", "button", "Secure field", "", "secure-entry",
                             (*SECURE_BUTTON, 110, 40)))
    if mode.startswith("picker-"):
        kind = mode.split("-", 1)[1]
        bundle = PICKER_BUNDLES.get(kind, PICKER_BUNDLES["files"])
        elements.append(_element(bundle, "e10", "button", kind.title(), "", "picker-row-1",
                                 (20, 500, 350, 60), pid=900, layer="sheet", remote=True))
        elements.append(_element(bundle, "e11", "button", "Cancel", "", "picker-cancel",
                                 (270, 440, 90, 40), pid=900, layer="sheet", remote=True))
    elif state.get("keyboard_visible"):
        orient = str(state.get("orientation") or "portrait")
        landscape = "landscape" in orient.lower()
        sw, sh = (SCREEN[1], SCREEN[0]) if landscape else SCREEN
        kb_top = sh - 200 if landscape else 560
        elements.append(_element(
            "com.apple.inputui", "e20", "keyboard", "Keyboard", "", "synthetic-keyboard",
            (0, kb_top, sw, sh - kb_top), pid=910, layer="keyboard",
        ))
        elements.append(_element(
            "com.apple.inputui", "e21", "key", "Done", "", "kb-done",
            (sw - 86, kb_top + 4, 78, 36), pid=910, layer="keyboard",
        ))
    return elements


def render(state: dict, now: float) -> "object":
    from PIL import Image, ImageDraw

    orient = str(state.get("orientation") or "portrait")
    size = (SCREEN[1], SCREEN[0]) if "landscape" in orient.lower() else SCREEN
    width, height = size
    mode = state.get("app_state") or "main"
    if mode == "home":
        image = Image.new("RGB", size, (10, 10, 16))
        draw = ImageDraw.Draw(image)
        for row in range(4):
            for column in range(4):
                x, y = 38 + column * 82, 120 + row * 92
                draw.rounded_rectangle((x, y, x + 64, y + 64), radius=12, fill=(40 + row * 20, 60, 110))
        _draw_text(draw, (120, 40), "Springboard", (230, 230, 240))
        return image
    if mode == "secure":
        image = Image.new("RGB", size, (64, 14, 24))
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, width, 92), fill=(110, 24, 38))
        _draw_text(draw, (24, 36), "Secure entry", (255, 220, 220))
        draw.rounded_rectangle((40, 260, 340, 316), radius=10, fill=(240, 240, 245))
        _draw_text(draw, (56, 278), "*" * 12, (30, 30, 40))
        draw.rounded_rectangle((290, 670, 370, 710), radius=8, fill=(200, 60, 70))
        _draw_text(draw, (306, 682), "Back", (255, 255, 255))
        return image
    image = Image.new("RGB", size, (24, 32, 48))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 92), fill=(40, 70, 120))
    _draw_text(draw, (24, 36), "Synthetic x86sim app", (235, 240, 250))
    draw.rounded_rectangle((40, 270, 340, 330), radius=10, fill=(238, 240, 246))
    _draw_text(draw, (56, 288), str(state.get("text_value", ""))[:32] or "Tap to focus", (40, 44, 60))
    draw.rounded_rectangle((*SECURE_BUTTON, SECURE_BUTTON[0] + 110, SECURE_BUTTON[1] + 40),
                           radius=8, fill=(150, 40, 60))
    _draw_text(draw, (SECURE_BUTTON[0] + 8, SECURE_BUTTON[1] + 12), "Secure field", (255, 235, 235))
    for kind, (x, y) in PICKER_BUTTONS.items():
        draw.rounded_rectangle((x, y, x + 110, y + 50), radius=8, fill=(60, 100, 160))
        _draw_text(draw, (x + 8, y + 18), kind.title(), (240, 244, 255))
    tick = int(now * MOTION_HZ)
    block_x = (tick * 4) % (width - 40)
    draw.rectangle((block_x, 150, block_x + 40, 190), fill=(250, 236, 120))
    if mode.startswith("picker-"):
        kind = mode.split("-", 1)[1]
        draw.rectangle((0, SHEET_TOP, width, height), fill=(232, 234, 240))
        draw.rectangle((0, SHEET_TOP, width, SHEET_TOP + 44), fill=(200, 204, 214))
        _draw_text(draw, (16, SHEET_TOP + 14), f"{kind.title()} picker (synthetic sheet)", (30, 32, 40))
        for index in range(5):
            y = SHEET_TOP + 60 + index * 54
            draw.rectangle((20, y, width - 20, y + 40), fill=(246, 247, 250))
            _draw_text(draw, (32, y + 12), f"Item {index + 1}", (40, 44, 60))
        draw.rounded_rectangle((270, SHEET_TOP + 14, 360, SHEET_TOP + 54), radius=6, fill=(90, 100, 120))
        _draw_text(draw, (300, SHEET_TOP + 24), "Cancel", (255, 255, 255))
    return image


# ---------------------------------------------------------------------------------------------------------------
# Touch semantics for the synthetic screen


def _finish_tap(state: dict, point: tuple[float, float]) -> None:
    x, y = point
    mode = state.get("app_state") or "main"
    app_id = state.get("app") or DEFAULT_APP
    if mode == "home":
        state.update(front=[app_id], app_state="main", running=True)
        return
    if mode == "secure":
        if not (40 <= x <= 340 and 260 <= y <= 316):  # A tap on the secure field keeps it focused.
            state.update(app_state="main", front=[app_id])
        return
    if mode.startswith("picker-"):
        if y >= SHEET_TOP:
            state.update(app_state="main", front=[app_id])
        return
    for kind, (left, top) in PICKER_BUTTONS.items():
        if left <= x <= left + 110 and top <= y <= top + 50:
            state.update(app_state=f"picker-{kind}", front=[app_id], keyboard_visible=False)
            return
    if SECURE_BUTTON[0] <= x <= SECURE_BUTTON[0] + 110 and SECURE_BUTTON[1] <= y <= SECURE_BUTTON[1] + 40:
        state.update(app_state="secure", keyboard_visible=False)
        return
    if 40 <= x <= 340 and 270 <= y <= 330:
        state["keyboard_visible"] = True
        return
    if state.get("keyboard_visible"):
        orient = str(state.get("orientation") or "portrait")
        landscape = "landscape" in orient.lower()
        sw, sh = (SCREEN[1], SCREEN[0]) if landscape else SCREEN
        kb_top = sh - 200 if landscape else 560
        if (sw - 86) <= x <= (sw - 8) and (kb_top + 4) <= y <= (kb_top + 40):
            state["keyboard_visible"] = False


def _tap_ref(state: dict, reference: str, app_id: str) -> None:
    for element in snapshot_elements(state, app_id):
        if element["ref"] != reference and f"@{element['ref']}" != reference:
            continue
        identifier = element.get("id")
        if identifier in ("open-files", "open-photos", "open-contacts"):
            state.update(app_state="picker-" + identifier.split("-", 1)[1], front=[app_id], keyboard_visible=False)
        elif identifier == "secure-entry":
            state.update(app_state="secure", keyboard_visible=False)
        elif identifier == "kb-done":
            state["keyboard_visible"] = False
        elif identifier in ("secure-back", "picker-cancel"):
            state.update(app_state="main", front=[app_id])
        elif element.get("remote"):
            state.update(app_state="main", front=[app_id])
        return


def _parse_options(tokens: list[str], value_flags: set[str]) -> tuple[dict, list[str]]:
    options: dict[str, object] = {}
    positional: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in value_flags:
            options[token] = tokens[index + 1] if index + 1 < len(tokens) else ""
            index += 2
            continue
        if token.startswith("--"):
            options[token] = True
            index += 1
            continue
        positional.append(token)
        index += 1
    return options, positional


def _app_state(state: dict, bundle_id: str) -> dict:
    running = bool(state.get("running")) and bundle_id in (state.get("apps") or [])
    return {
        "bundle_id": bundle_id,
        "installed": bool(state.get("installed")) and bundle_id in (state.get("apps") or []),
        "running": running,
        "processes": [{"pid": int(state.get("pid") or DEVICE_PID)}] if running else [],
    }


# ---------------------------------------------------------------------------------------------------------------
# SIMAX accessibility endpoint (not part of the CLI surface)


class SimaxServer:
    """The UDS endpoint ``ios_x86sim`` connects to for native focus/identity checks.

    The real x86sim runtime exposes this socket beside the app process; the CLI never provides it. The benchmark
    hosts it in the parent and answers from the same synthetic state file.
    """

    def __init__(self, path, state_path, app_id, pid=DEVICE_PID):
        self.path = Path(path)
        self.state_path = Path(state_path)
        self.app_id = app_id
        self.pid = pid
        self._stop = None
        self._thread = None
        self._socket = None

    def start(self):
        import socket
        import threading

        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.bind(str(self.path))
        self._socket.listen(8)
        self._socket.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="fake-simax", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None
        try:
            self.path.unlink()
        except OSError:
            pass

    def _serve(self):
        while not self._stop.is_set():
            try:
                connection, _ = self._socket.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with connection:
                connection.settimeout(5)
                try:
                    self._handle(connection)
                except (OSError, ValueError):
                    continue

    def _handle(self, connection):
        reader = connection.makefile("rb")
        with reader:
            for line in reader:
                request = json.loads(line.decode("utf-8"))
                state = _read_json(self.state_path) or {}
                secure = (state.get("app_state") or "main") == "secure"
                if request.get("op") == "info":
                    front = (state.get("front") or [self.app_id])[0]
                    response = {"pid": self.pid,
                                "bundle": front if front != SPRINGBOARD else self.app_id}
                else:
                    response = {
                        "focused": True, "text_input": True,
                        "oid": request.get("expected_oid", "oid-text"),
                        "expected_oid": request.get("expected_oid", "oid-text"),
                        "kind": "securefield" if secure else "textfield",
                        "privacy": "secure" if secure else "plain",
                        "id": SECURE_FIELD_ID if secure else TEXT_FIELD_ID,
                        "value": state.get("secure_value", "") if secure else state.get("text_value", ""),
                        "frame": [40, 260, 300, 56] if secure else [40, 270, 300, 60],
                        "input_binding": "synthetic",
                    }
                connection.sendall((json.dumps(response) + "\n").encode("utf-8"))


# ---------------------------------------------------------------------------------------------------------------
# CLI


def main(argv: list[str]) -> int:
    phone = "phone1"
    tokens = list(argv[1:])
    if len(tokens) >= 2 and tokens[0] == "--phone":
        phone = tokens[1]
        tokens = tokens[2:]
    if not tokens:
        print("fake x86sim: missing subcommand", file=sys.stderr)
        return 2
    command, rest = tokens[0], tokens[1:]
    append_log([command, *rest])
    app_id = os.environ.get("X86SIM_FAKE_APP") or DEFAULT_APP
    state = load_state(app_id, phone)

    if command == "screenshot":
        config = load_config()
        pending = list(config.get("fail_screenshot_modes") or [])
        if pending:
            mode = pending.pop(0)
            config["fail_screenshot_modes"] = pending
            save_config(config)
            if mode == "exit":
                print("transient framebuffer read failed", file=sys.stderr)
                return 3
            if mode == "corrupt":
                Path(rest[0]).write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-corrupt")
                return 0
        latency_ms = float(config.get("screenshot_latency_ms") or 0.0)
        if latency_ms > 0:
            time.sleep(latency_ms / 1000.0)
        image = render(state, time.monotonic())
        image.save(rest[0], "PNG")
        return 0

    if command in ("snapshot", "ax-inspect"):
        elements = snapshot_elements(state, app_id)
        orient = str(state.get("orientation") or "portrait")
        screen = [SCREEN[1], SCREEN[0]] if "landscape" in orient.lower() else list(SCREEN)
        print(json.dumps({
            "schema": 1, "platform": "ios", "phone": state.get("phone") or phone,
            "screen": screen, "front": state.get("front") or [app_id], "locked": False,
            "ms": 8, "ocr": {"ms": 0, "cached": False}, "busy": [],
            "elements": elements,
        }))
        return 0

    if command == "app-state":
        bundle = rest[0] if rest else app_id
        print(json.dumps({
            "schema": 1, "phone": state.get("phone") or phone,
            "apps": [_app_state(state, bundle)],
        }))
        return 0

    if command == "install":
        state["installed"] = True
        save_state(state)
        return 0

    if command == "launch":
        bundle = rest[0] if rest else app_id
        state.update(apps=sorted(set((state.get("apps") or []) + [bundle])), installed=True,
                     running=True, front=[bundle], app_state="main")
        save_state(state)
        return 0

    if command == "home":
        state.update(front=[SPRINGBOARD], app_state="home", running=True)
        save_state(state)
        return 0

    if command == "app":
        bundle = rest[0] if rest else app_id
        state.update(front=[bundle], app_state="main", running=True)
        save_state(state)
        return 0

    if command == "terminate":
        state.update(running=False, front=[SPRINGBOARD], app_state="home")
        save_state(state)
        return 0

    if command == "tap":
        _, positional = _parse_options(rest, {"--after"})
        if positional and positional[0].startswith("@"):
            _tap_ref(state, positional[0], app_id)
        else:
            coordinates = positional[:2]
            if len(coordinates) == 1 and " " in coordinates[0]:
                coordinates = coordinates[0].split()
            if len(coordinates) >= 2:
                try:
                    _finish_tap(state, (float(coordinates[0]), float(coordinates[1])))
                except ValueError:
                    return 2
        save_state(state)
        return 0

    if command in ("type", "text"):
        options, positional = _parse_options(rest, {"--into", "--after"})
        entry = positional[-1] if positional else ""
        if (state.get("app_state") or "main") == "secure":
            if command != "type" or options.get("--into") != "@e1":
                print("the focused secure field refuses untargeted synthetic text", file=sys.stderr)
                return 6
            prior = "" if options.get("--clear") else str(state.get("secure_value") or "")
            state["secure_value"] = prior + entry
            save_state(state)
            return 0
        if options.get("--clear"):
            state["text_value"] = entry
        else:
            state["text_value"] = str(state.get("text_value") or "") + entry
        save_state(state)
        return 0

    if command == "key":
        if state.get("keyboard_visible"):
            state["keyboard_visible"] = False
            save_state(state)
        return 0

    if command == "pbcopy":
        state["pasteboard"] = sys.stdin.read()
        save_state(state)
        return 0

    if command == "pbpaste":
        sys.stdout.write(str(state.get("pasteboard") or ""))
        return 0

    if command == "rotate":
        _, positional = _parse_options(rest, {"--after"})
        direction = positional[0] if positional else "left"
        order = ("portrait", "landscapeLeft", "portraitUpsideDown", "landscapeRight")
        cur = str(state.get("orientation") or "portrait")
        idx = order.index(cur) if cur in order else 0
        nxt = order[(idx + (1 if direction == "left" else -1)) % len(order)]
        state["orientation"] = nxt
        save_state(state)
        return 0

    if command == "orientation":
        _, positional = _parse_options(rest, {"--after"})
        if positional:
            state["orientation"] = positional[0]
            save_state(state)
        print(str(state.get("orientation") or "portrait"))
        return 0

    if command in ("swipe", "drag", "long-press", "pinch"):
        # Gestures keep the synthetic framebuffer; they only prove the command reaches the backend.
        return 0

    if command == "biometric":
        action = rest[0] if rest else ""
        biometry = rest[1] if len(rest) > 1 else "face"
        biometric = state.setdefault("biometric", {"enrolled": False, "last": None})
        if action == "enroll":
            biometric.update(enrolled=True, last="enroll")
        elif action == "unenroll":
            biometric.update(enrolled=False, last="unenroll")
        elif action in ("match", "non-match", "reject"):
            if not biometric.get("enrolled") and action == "match":
                print("biometry is not enrolled", file=sys.stderr)
                return 4
            biometric["last"] = action
        else:
            print(f"fake x86sim: unsupported biometric action {action!r}", file=sys.stderr)
            return 2
        biometric["biometry"] = biometry
        save_state(state)
        return 0

    print(f"fake x86sim: unsupported subcommand {command!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
