"""Python interface to the existing live UI, replay, and device engines."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

from agent import Client, ClientError
from coordinate import load_devices, run_scenario
from contract import validate
from explore import ASSERTION, PNG, UI, validate_assertion
from workflow import read_mapping, replay


class LiveUI:
    def __init__(self, client):
        self.client = client

    @classmethod
    def open(cls, connection: Path | str, token_file: Path | str, access_file: Path | str | None = None,
             *, timeout: int = 38, retries: int = 2):
        return cls(Client(read_mapping(Path(connection)), Path(token_file),
                          Path(access_file) if access_file is not None else None,
                          timeout=timeout, retries=retries))

    def identify(self, *, force: bool = False):
        return self.client.identify(force=force)

    def health(self):
        return self.client.health()

    def heartbeat(self):
        return self.client.heartbeat()

    def extend(self, minutes: int):
        return self.client.extend(minutes)

    def close_session(self):
        return self.client.close_session()

    def action_status(self, request_id: str):
        return self.client.action_status(request_id)

    def recover_action(self, request_id: str, *, attempts: int = 5, delay_s: float = 0.5):
        return self.client.recover_action(request_id, attempts=attempts, delay_s=delay_s)

    def capabilities(self):
        self.identify()
        return json.loads(self.client.fetch("/v2/capabilities"))

    def device_info(self):
        return self.action("device.info", {})

    def screenshot(self, *, wait_stable_ms: int = 0, bind_snapshot: bool = False,
                   region: dict | None = None, timeout_ms: int = 4000):
        self.identify()
        if wait_stable_ms > 0 or bind_snapshot or region is not None:
            params = {"wait_stable_ms": wait_stable_ms, "bind_snapshot": bind_snapshot, "timeout_ms": timeout_ms}
            if region is not None:
                params["region"] = region
            meta = self.action("screenshot.capture", params)
            image = self.client.fetch("/v2/screenshot/latest")
            if not image.startswith(PNG) or len(image) > 24 * 1024 * 1024:
                raise ClientError("The session returned an invalid PNG.")
            return {"png": image, **meta["result"]}
        image = self.client.fetch("/v1/screenshot")
        if not image.startswith(PNG) or len(image) > 24 * 1024 * 1024:
            raise ClientError("The session returned an invalid PNG.")
        return image

    def recording(self):
        self.identify()
        image = self.client.fetch("/v2/recording")
        if not image.startswith(b"GIF8") or len(image) > 24 * 1024 * 1024:
            raise ClientError("The session returned an invalid GIF.")
        return image

    def action(self, command, params=None, *, request_id=None, timeout=None):
        self.identify()
        return self.client.command(command, params if params is not None else {}, request_id=request_id, timeout=timeout)

    def inspect(self, limit=200, *, window_id=None, scope=None, include_hidden=True):
        params = {"limit": limit}
        if window_id is not None:
            params["window_id"] = window_id
        if scope is not None:
            params["scope"] = scope
        if not include_hidden:
            params["include_hidden"] = False
        return self.action("tree.snapshot", params)

    def windows(self):
        return self.action("ui.windows", {})

    def target(self, *, window_id=None, owner_app=None, scope=None):
        params = {k: v for k, v in (("window_id", window_id), ("owner_app", owner_app), ("scope", scope)) if v is not None}
        return self.action("ui.target", params)

    def alert_present(self):
        return self.action("alert.present", {})

    def alert_accept(self, label=None):
        return self.action("alert.accept", {"label": label} if label else {})

    def alert_deny(self, label=None):
        return self.action("alert.deny", {"label": label} if label else {})

    def alert_dismiss(self):
        return self.action("alert.dismiss", {})

    def find(self, selector, *, window_id=None, scope=None, include_hidden=True):
        params = {"selector": selector}
        if window_id is not None:
            params["window_id"] = window_id
        if scope is not None:
            params["scope"] = scope
        if not include_hidden:
            params["include_hidden"] = False
        return self.action("element.find", params)

    def wait(self, selector, *, state="present", expected=None, timeout_ms=4000, interval_ms=200):
        params = {"selector": selector, "state": state, "timeout_ms": timeout_ms, "interval_ms": interval_ms}
        if expected is not None:
            params["expected"] = expected
        return self.action("element.wait", params)

    def assert_element(self, selector=None, *, id=None, snapshot_id=None, state=None, expected=None):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if state is not None:
            params["state"] = state
        if expected is not None:
            params["expected"] = expected
        return self.action("element.assert", params)

    def click(self, selector=None, *, id=None, snapshot_id=None, index=None, count=1, hold_ms=0):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if index is not None:
            params["index"] = index
        if count != 1:
            params["count"] = count
        if hold_ms:
            params["hold_ms"] = hold_ms
        return self.action("element.click", params)

    def toggle(self, selector=None, *, id=None, snapshot_id=None, target_state=None):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if target_state is not None:
            params["target_state"] = target_state
        return self.action("element.toggle", params)

    def adjust(self, selector=None, *, id=None, snapshot_id=None, value=None, percent=None, direction=None):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if value is not None:
            params["value"] = value
        if percent is not None:
            params["percent"] = percent
        if direction is not None:
            params["direction"] = direction
        return self.action("element.adjust", params)

    def scroll_into_view(self, selector, *, container_selector=None, direction="auto", max_scrolls=12):
        params = {"selector": selector, "direction": direction, "max_scrolls": max_scrolls}
        if container_selector is not None:
            params["container_selector"] = container_selector
        return self.action("element.scroll_into_view", params)

    def rotate(self, direction: str, *, wait_settled_ms: int = 4000):
        return self.action("device.rotate", {"direction": direction, "wait_settled_ms": wait_settled_ms})

    def set_orientation(self, orientation: str, *, wait_settled_ms: int = 4000):
        return self.action("device.orientation", {"orientation": orientation, "wait_settled_ms": wait_settled_ms})

    def wait_ready(self, app_id: str, *, timeout_ms: int = 15000, require_tree: bool = True):
        return self.action("app.wait_ready", {"id": app_id, "timeout_ms": timeout_ms, "require_tree": require_tree})

    def expect(self, expectation):
        validate(expectation, ASSERTION, "expectation")
        validate_assertion(expectation, self.capabilities()["commands"])
        return {"satisfied": UI(self.client).check(expectation, wait=True)}

    def batch(self, steps, *, request_id=None, policy=None, timeout_ms=None, timeout=None):
        self.identify()
        return self.client.batch(steps, request_id=request_id, policy=policy, timeout_ms=timeout_ms, timeout=timeout)

    def run(self, workflow, output, *, inputs=None, screenshots=False):
        return replay(self.client, workflow, inputs if inputs is not None else {}, Path(output), screenshots)


class SessionGroup:
    def __init__(self, clients):
        self.clients = clients

    @classmethod
    def open(cls, path: Path):
        return cls(load_devices(path, minimum=1))

    def device(self, name):
        if name not in self.clients:
            raise ValueError("That device is outside the configured session group.")
        return LiveUI(self.clients[name])

    def sessions(self):
        def observe(name):
            try:
                identity = self.device(name).identify()
                return {"device": name, "target": identity["target"],
                        "seconds_remaining": identity["seconds_remaining"], "available": True}
            except ClientError as error:
                return {"device": name, "available": False, "http_status": error.status}

        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(observe, sorted(self.clients)))

    def coordinate(self, scenario, output, *, inputs=None):
        if len(self.clients) < 2:
            raise ValueError("A coordinated workflow needs at least two configured live devices.")
        return run_scenario(scenario, self.clients, inputs if inputs is not None else {}, Path(output))
