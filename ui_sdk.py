"""Python interface to the existing live UI, replay, and device engines."""

import json
from pathlib import Path
import secrets
import threading
import time

from agent import Client, ClientError
from contract import REQUEST_ID, validate


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _read_mapping(path: Path) -> dict:
    from workflow import read_mapping
    return read_mapping(path)


class LiveUI:
    def __init__(self, client):
        self.client = client

    @classmethod
    def open(cls, connection: Path | str, token_file: Path | str, access_file: Path | str | None = None,
             *, timeout: int = 38, retries: int = 2):
        return cls(Client(_read_mapping(Path(connection)), Path(token_file),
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
        try:
            return self.client.close_session()
        finally:
            self.client.close()

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False

    def action_status(self, request_id: str):
        validate(request_id, REQUEST_ID, "request_id")
        return self.client.action_status(request_id)

    def recover_action(self, request_id: str, *, attempts: int = 5, delay_s: float = 0.5):
        validate(request_id, REQUEST_ID, "request_id")
        if type(attempts) is not int or attempts < 1:
            raise ValueError("Use at least one recovery attempt.")
        return self.client.recover_action(request_id, attempts=attempts, delay_s=delay_s)

    def capabilities(self):
        self.identify()
        return json.loads(self.client.fetch("/v2/capabilities"))

    def device_info(self):
        return self.action("device.info", {})

    def biometric(self, action, *, biometry="face"):
        """Control simulator-only Face ID / Touch ID enrollment, match, or reject (#89)."""
        return self.action("device.biometric", {"action": action, "biometry": biometry})

    def screenshot(self, *, wait_stable_ms: int = 0, bind_snapshot: bool = False,
                   region: dict | None = None, timeout_ms: int = 4000):
        self.identify()
        if wait_stable_ms > 0 or bind_snapshot or region is not None:
            params = {"wait_stable_ms": wait_stable_ms, "bind_snapshot": bind_snapshot, "timeout_ms": timeout_ms}
            if region is not None:
                params["region"] = region
            meta = self.action("screenshot.capture", params)
            image = self.client.fetch("/v2/screenshot/latest")
            if not image.startswith(_PNG_MAGIC) or len(image) > 24 * 1024 * 1024:
                raise ClientError("The session returned an invalid PNG.")
            return {"png": image, **meta["result"]}
        image = self.client.fetch("/v1/screenshot")
        if not image.startswith(_PNG_MAGIC) or len(image) > 24 * 1024 * 1024:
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

    def inspect(self, limit=200, *, window_id=None, scope=None, include_hidden=True,
                format="full", interactive_only=False, visible_only=False, max_depth=None,
                scope_selector=None, properties=None, max_text_len=None, ref_all=False,
                force_refresh=False, wait_idle_ms=None):
        params = {"limit": limit}
        if window_id is not None:
            params["window_id"] = window_id
        if scope is not None:
            params["scope"] = scope
        if not include_hidden:
            params["include_hidden"] = False
        if format != "full":
            params["format"] = format
        if interactive_only:
            params["interactive_only"] = True
        if visible_only:
            params["visible_only"] = True
        if max_depth is not None:
            params["max_depth"] = max_depth
        if scope_selector is not None:
            params["scope_selector"] = scope_selector
        if properties is not None:
            params["properties"] = list(properties)
        if max_text_len is not None:
            params["max_text_len"] = max_text_len
        if ref_all:
            params["ref_all"] = True
        if force_refresh:
            params["force_refresh"] = True
        if wait_idle_ms is not None:
            params["wait_idle_ms"] = wait_idle_ms
        return self.action("tree.snapshot", params)

    def diff(self, *, from_generation=None, from_snapshot_id=None, format="compact",
             bounds_tolerance=2, full_recovery_ratio=0.65, force_refresh=False,
             window_id=None, scope=None, include_hidden=None):
        params = {"format": format, "bounds_tolerance": bounds_tolerance,
                  "full_recovery_ratio": full_recovery_ratio}
        for name, value in (("window_id", window_id), ("scope", scope), ("include_hidden", include_hidden)):
            if value is not None:
                params[name] = value
        if from_generation is not None:
            params["from_generation"] = from_generation
        if from_snapshot_id is not None:
            params["from_snapshot_id"] = from_snapshot_id
        if force_refresh:
            params["force_refresh"] = True
        return self.action("tree.diff", params)

    def settle(self, *, mode="normal", quiet_ms=None, timeout_ms=None, target_selector=None,
               return_format="none"):
        params = {"mode": mode, "return_format": return_format}
        if quiet_ms is not None:
            params["quiet_ms"] = quiet_ms
        if timeout_ms is not None:
            params["timeout_ms"] = timeout_ms
        if target_selector is not None:
            params["target_selector"] = target_selector
        return self.action("ui.settle", params)

    def devices(self, *, platform="all", probe=True):
        return self.action("device.list", {"platform": platform, "probe": probe})

    def device_readiness(self, device_id=None):
        return self.action("device.readiness", {"device_id": device_id} if device_id else {})

    def reserve_device(self, *, device_key=None, agent_id=None, ttl_ms=60000, wait_ms=0):
        params = {"ttl_ms": ttl_ms, "wait_ms": wait_ms}
        if device_key is not None:
            params["device_key"] = device_key
        if agent_id is not None:
            params["agent_id"] = agent_id
        return self.action("device.reserve", params)

    def heartbeat_device(self, *, device_key=None, lease_id=None, fence_token=None):
        params = {k: v for k, v in (("device_key", device_key), ("lease_id", lease_id),
                                    ("fence_token", fence_token)) if v is not None}
        return self.action("device.heartbeat", params)

    def release_device(self, *, device_key=None, lease_id=None, fence_token=None):
        params = {k: v for k, v in (("device_key", device_key), ("lease_id", lease_id),
                                    ("fence_token", fence_token)) if v is not None}
        return self.action("device.release", params)

    def transfer_device(self, to_agent_id, *, device_key=None, from_lease_id=None, to_session_id=None, ttl_ms=60000):
        params = {"to_agent_id": to_agent_id, "ttl_ms": ttl_ms}
        if device_key is not None:
            params["device_key"] = device_key
        if from_lease_id is not None:
            params["from_lease_id"] = from_lease_id
        if to_session_id is not None:
            params["to_session_id"] = to_session_id
        return self.action("device.transfer", params)

    def reservations(self):
        return self.action("device.reservations", {})

    def takeover_start(self, *, reason="Human operator takeover", ttl_ms=60000, drain_timeout_ms=5000):
        return self.action("takeover.start", {"reason": reason, "ttl_ms": ttl_ms,
                                              "drain_timeout_ms": drain_timeout_ms})

    def takeover_release(self, *, hold_id=None):
        return self.action("takeover.release", {"hold_id": hold_id} if hold_id else {})

    def takeover_status(self):
        return self.action("takeover.status", {})

    def live_frame(self, after=0, *, viewer=None, edge=960, fps=8, wait_ms=8000, delta=False):
        """Wait for the next live frame newer than `after`. Returns `(meta, image_bytes)`.

        `meta["kind"]` is `key` (a complete JPEG or PNG), `delta` (a region at `x`,`y` of the previous frame, only when
        `delta=True`) or `idle` (no change within `wait_ms`; `image_bytes` is empty).
        """
        from live import decode_frame
        return decode_frame(self.client.live_frame(viewer or self.live_viewer, after, edge=edge, fps=fps,
                                                   wait_ms=wait_ms, delta=delta))

    @property
    def live_viewer(self):
        if not getattr(self, "_live_viewer", None):
            self._live_viewer = "sdk-" + secrets.token_hex(8)
        return self._live_viewer

    def watch(self, *, edge=960, fps=4, seconds=None, frames=None, wait_ms=8000):
        """Yield `(meta, image_bytes)` for each changed screen until `seconds` or `frames` is reached.

        Capture runs only while this generator waits. Closing it tells the session the viewer left.
        """
        deadline = time.monotonic() + seconds if seconds is not None else None
        after, count = 0, 0
        try:
            while (frames is None or count < frames) and (deadline is None or time.monotonic() < deadline):
                wait = wait_ms if deadline is None else max(0, min(wait_ms, round((deadline - time.monotonic()) * 1000)))
                meta, image = self.live_frame(after, edge=edge, fps=fps, wait_ms=wait)
                if meta.get("kind") == "key":
                    after, count = meta["seq"], count + 1
                    yield meta, image
        finally:
            try:
                self.client.live_leave(self.live_viewer)
            except (ClientError, OSError):
                pass

    def live_status(self):
        return self.client.live_status()

    def live_overlay(self):
        return self.client.live_overlay()

    def live_input(self, hold_id, action, **fields):
        """Send pointer or keyboard input while holding Human Takeover (`takeover_start()`)."""
        return self.client.live_input({"hold_id": hold_id, "action": action, **fields})

    def windows(self):
        return self.action("ui.windows", {})

    def target(self, *, window_id=None, owner_app=None, scope=None):
        params = {k: v for k, v in (("window_id", window_id), ("owner_app", owner_app), ("scope", scope)) if v is not None}
        return self.action("ui.target", params)

    def alert_present(self):
        return self.action("alert.present", {})

    def alert_accept(self, label=None, *, timeout_ms=None):
        params = {}
        if label:
            params["label"] = label
        if timeout_ms is not None:
            params["timeout_ms"] = timeout_ms
        return self.action("alert.accept", params)

    def alert_deny(self, label=None, *, timeout_ms=None):
        params = {}
        if label:
            params["label"] = label
        if timeout_ms is not None:
            params["timeout_ms"] = timeout_ms
        return self.action("alert.deny", params)

    def alert_dismiss(self, *, timeout_ms=None):
        params = {}
        if timeout_ms is not None:
            params["timeout_ms"] = timeout_ms
        return self.action("alert.dismiss", params)

    def find(self, selector, *, window_id=None, scope=None, include_hidden=True):
        params = {"selector": selector}
        if window_id is not None:
            params["window_id"] = window_id
        if scope is not None:
            params["scope"] = scope
        if not include_hidden:
            params["include_hidden"] = False
        return self.action("element.find", params)

    def wait(self, selector=None, *, id=None, snapshot_id=None, ref=None, index=None,
             state="present", expected=None, timeout_ms=4000, interval_ms=200):
        params = {"state": state, "timeout_ms": timeout_ms, "interval_ms": interval_ms}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if ref is not None:
            params["ref"] = ref
        if index is not None:
            params["index"] = index
        if expected is not None:
            params["expected"] = expected
        return self.action("element.wait", params)

    def assert_element(self, selector=None, *, id=None, snapshot_id=None, ref=None, index=None,
                       state=None, expected=None):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if ref is not None:
            params["ref"] = ref
        if index is not None:
            params["index"] = index
        if state is not None:
            params["state"] = state
        if expected is not None:
            params["expected"] = expected
        return self.action("element.assert", params)

    def click(self, selector=None, *, id=None, snapshot_id=None, ref=None, index=None, count=1, hold_ms=0,
              settle=None, return_diff=False, return_snapshot=None):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if ref is not None:
            params["ref"] = ref
        if index is not None:
            params["index"] = index
        if count != 1:
            params["count"] = count
        if hold_ms:
            params["hold_ms"] = hold_ms
        if settle is not None:
            params["settle"] = settle
        if return_diff:
            params["return_diff"] = True
        if return_snapshot is not None:
            params["return_snapshot"] = return_snapshot
        return self.action("element.click", params)

    def toggle(self, selector=None, *, id=None, snapshot_id=None, ref=None, target_state=None,
               settle=None, return_diff=False):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if ref is not None:
            params["ref"] = ref
        if target_state is not None:
            params["target_state"] = target_state
        if settle is not None:
            params["settle"] = settle
        if return_diff:
            params["return_diff"] = True
        return self.action("element.toggle", params)

    def adjust(self, selector=None, *, id=None, snapshot_id=None, ref=None, value=None, percent=None, direction=None,
               settle=None, return_diff=False):
        params = {}
        if selector is not None:
            params["selector"] = selector
        if id is not None:
            params["id"] = id
        if snapshot_id is not None:
            params["snapshot_id"] = snapshot_id
        if ref is not None:
            params["ref"] = ref
        if value is not None:
            params["value"] = value
        if percent is not None:
            params["percent"] = percent
        if direction is not None:
            params["direction"] = direction
        if settle is not None:
            params["settle"] = settle
        if return_diff:
            params["return_diff"] = True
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
        from explore import ASSERTION, UI, validate_assertion
        validate(expectation, ASSERTION, "expectation")
        validate_assertion(expectation, self.capabilities()["commands"])
        return {"satisfied": UI(self.client).check(expectation, wait=True)}

    def batch(self, steps, *, request_id=None, policy=None, timeout_ms=None, timeout=None):
        self.identify()
        return self.client.batch(steps, request_id=request_id, policy=policy, timeout_ms=timeout_ms, timeout=timeout)

    def run(self, workflow, output, *, inputs=None, screenshots=False):
        from workflow import replay
        return replay(self.client, workflow, inputs if inputs is not None else {}, Path(output), screenshots)


class SessionGroup:
    def __init__(self, clients):
        self.clients = clients
        self._devices = {}
        self._devices_lock = threading.Lock()

    @classmethod
    def open(cls, path: Path):
        from coordinate import load_devices
        return cls(load_devices(path, minimum=1))

    def device(self, name):
        if name not in self.clients:
            raise ValueError("That device is outside the configured session group.")
        with self._devices_lock:
            ui = self._devices.get(name)
            if ui is None or ui.client is not self.clients[name]:
                ui = LiveUI(self.clients[name])
                self._devices[name] = ui
            return ui

    def sessions(self):
        def observe(name):
            try:
                identity = self.device(name).identify()
                return {"device": name, "target": identity["target"],
                        "seconds_remaining": identity["seconds_remaining"], "available": True}
            except ClientError as error:
                return {"device": name, "available": False, "http_status": error.status}

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            return list(pool.map(observe, sorted(self.clients)))

    def coordinate(self, scenario, output, *, inputs=None):
        if len(self.clients) < 2:
            raise ValueError("A coordinated workflow needs at least two configured live devices.")
        from coordinate import run_scenario
        return run_scenario(scenario, self.clients, inputs if inputs is not None else {}, Path(output))

    def close(self):
        with self._devices_lock:
            devices = list(self._devices.values())
            self._devices.clear()
        closed = set()
        clients = []
        for ui in devices:
            client = getattr(ui, "client", None)
            if client is not None and id(client) not in closed:
                closed.add(id(client))
                clients.append(client)
        for client in self.clients.values():
            if id(client) not in closed:
                closed.add(id(client))
                clients.append(client)
        first_error = None
        for client in clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False
