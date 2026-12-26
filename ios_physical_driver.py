"""Public remote physical iOS driver (`RemotePhysicalIosDriver`) for `ui-test-actions`.

Integrates physical iOS 17.4–27+ remote automation directly into `session.py`, `action.yml`,
the HTTP `/v2` API, Python/TypeScript SDKs, CLI (`ui.py`), and MCP (`mcp_server.py`)—working
PC-free over Tailscale (officially supported) or pre-routed private networks on macOS, Linux,
and Windows.

Supported modes (`ios-backend`):
- `native`: 100% runner-free, zero-signing iOS 27+ CoreDevice backend (`ScreenCaptureService`,
  `UniversalHIDServiceService` persistent `touch_session`, fast bulk `RemoteAXServiceClient`
  accessibility trees, `PasteboardService`, DVT `ProcessControl`, `InstallationProxy`, and
  `DiagnosticsService` battery telemetry).
- `hybrid`: Hash-verified cached `UitaXCTestRunner` forwarded inside Apple's encrypted
  `UserspaceRsdTunnel` (`RsdLoopbackForwarder`), combined with native CoreDevice clipboard,
  RSD app lifecycle, and battery telemetry.
- `auto`: Selects `hybrid` when a runner IPA is configured, otherwise `native`.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from io import BytesIO
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Any
import uuid

from contract import CommandError
from ios_native_driver import (
    NativeHidController,
    NativeIos27Session,
    RsdLoopbackForwarder,
    apply_wan_pytcp_tuning,
    png_dimensions,
)
from ios_remote import (
    DEFAULT_REMOTE_PAIRING_PORT,
    DEFAULT_XCTEST_PORT,
    IosPairingRecordStore,
    decide_runner_reuse,
    isolated_pmd3_home_folder,
    validate_ipa_archive,
    validate_udid,
)
from ios_xctest import XCTestClient, live_scale, xctest_window_command
from remote_device import is_private_or_vpn_host, redact_remote_secrets


SUPPORTED_IOS_BACKENDS = ("auto", "native", "hybrid", "xctest")

# Generic bundle-ID suffix tokens that identify build flavors/platforms rather than the
# executable name (e.g. `me.parlor.ios.debug` -> executable is `Parlor`, NOT `debug`, #146).
_GENERIC_BUNDLE_SUFFIXES = frozenset({
    "debug", "release", "dev", "develop", "development", "staging", "stage",
    "beta", "alpha", "qa", "test", "testing", "prod", "production", "preview",
    "ios", "iphone", "ipad", "app", "mobile", "client", "sample", "demo",
    "free", "pro", "enterprise", "internal", "adhoc", "nightly", "canary",
})


def _is_transient_install_stream_error(exc: BaseException) -> bool:
    """Return True for dropped RSD/AFC/installation_proxy stream errors safe to retry (#151)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        names = {cls.__name__ for cls in type(cur).__mro__}
        if "AppInstallError" in names:
            return False
        if isinstance(cur, (asyncio.IncompleteReadError, ConnectionError, EOFError)):
            return True
        if names & {"ConnectionTerminatedError", "IncompleteReadError", "MuxException"}:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _match_proclist_pids(
    procs: Any,
    bundle_id: str,
    *,
    executable_name: str | None = None,
    app_path: str | None = None,
) -> list[int]:
    """Resolve running iOS PIDs for `bundle_id` from a DVT `proclist()` response (#146).

    Matches in strict confidence order so bundle suffixes like `.debug` never miss the real
    executable (`Parlor`) or kill unrelated system processes:
      1. Exact `bundleIdentifier` / `bundle_id` field match when present.
      2. Exact `realAppName` path prefix match against installed `app_path` (`.../App.app/`).
      3. Exact case-insensitive match against `executable_name` (`CFBundleExecutable`) on
         `name` or `realAppName` basename (preferring `isApplication` entries).
      4. Rightmost non-generic dot-segment of `bundle_id` (skipping `.debug`, `.ios`, etc.),
         matched strictly against `isApplication` entries (or exact basename when `isApplication`
         is omitted).
    """
    entries = [p for p in (procs or []) if isinstance(p, dict) and p.get("pid")]
    if not entries:
        return []

    def _pid_of(entry: dict[str, Any]) -> int | None:
        try:
            pid = int(entry["pid"])
            return pid if pid > 0 else None
        except (TypeError, ValueError):
            return None

    def _basename(path_str: str) -> str:
        clean = path_str.rstrip("/")
        return clean.rsplit("/", 1)[-1] if "/" in clean else clean

    def _dedup(pids: list[int]) -> list[int]:
        seen: set[int] = set()
        out: list[int] = []
        for pid in pids:
            if pid not in seen:
                seen.add(pid)
                out.append(pid)
        return out

    bid_low = (bundle_id or "").strip().lower()

    # 1. Exact bundle identifier field match
    if bid_low:
        exact_bid = [
            pid
            for p in entries
            if (pid := _pid_of(p)) is not None
            and (
                str(p.get("bundleIdentifier") or "").strip().lower() == bid_low
                or str(p.get("CFBundleIdentifier") or "").strip().lower() == bid_low
                or str(p.get("bundle_id") or "").strip().lower() == bid_low
            )
        ]
        if exact_bid:
            return _dedup(exact_bid)

    # 2. Exact installed container Path match (`realAppName` starts with `<app_path>/`)
    clean_path = (app_path or "").strip().rstrip("/")
    if clean_path:
        path_prefix = clean_path.lower() + "/"
        by_path = [
            pid
            for p in entries
            if (pid := _pid_of(p)) is not None
            and str(p.get("realAppName") or "").strip().lower().startswith(path_prefix)
        ]
        if by_path:
            return _dedup(by_path)

    # 3. Exact executable name match (`CFBundleExecutable`)
    exec_low = (executable_name or "").strip().lower()
    if exec_low:
        app_matches: list[int] = []
        any_matches: list[int] = []
        for p in entries:
            pid = _pid_of(p)
            if pid is None:
                continue
            pname = str(p.get("name") or "").strip().lower()
            rbase = _basename(str(p.get("realAppName") or "").strip()).lower()
            if pname == exec_low or rbase == exec_low:
                any_matches.append(pid)
                if p.get("isApplication"):
                    app_matches.append(pid)
        if app_matches:
            return _dedup(app_matches)
        if any_matches:
            return _dedup(any_matches)

    # 4. Meaningful bundle-ID segment fallback (skip generic `.debug`, `.ios`, `.beta`, ...)
    segments = [seg.strip().lower() for seg in bid_low.split(".") if seg.strip()]
    # Drop leading TLD/org prefix if >= 3 segments exist so `me.parlor.ios.debug` prioritizes `parlor`.
    candidates = [seg for seg in reversed(segments) if seg not in _GENERIC_BUNDLE_SUFFIXES and len(seg) >= 2]
    if len(segments) >= 2 and len(candidates) > 1 and candidates[-1] == segments[0]:
        candidates = candidates[:-1]

    for tok in candidates:
        exact_app: list[int] = []
        exact_any: list[int] = []
        sub_app: list[int] = []
        for p in entries:
            pid = _pid_of(p)
            if pid is None:
                continue
            pname = str(p.get("name") or "").strip().lower()
            rname = str(p.get("realAppName") or "").strip().lower()
            rbase = _basename(rname)
            is_app = bool(p.get("isApplication")) or ".app/" in rname
            if pname == tok or rbase == tok:
                exact_any.append(pid)
                if is_app:
                    exact_app.append(pid)
            elif is_app and (tok in pname or tok in rbase):
                sub_app.append(pid)
        if exact_app:
            return _dedup(exact_app)
        if exact_any:
            return _dedup(exact_any)
        if sub_app:
            return _dedup(sub_app)
    return []


def _format_http_host(host: str) -> str:
    h = (host or "").strip().strip("[]")
    return f"[{h}]" if ":" in h else h


class _AsyncLoopThread:
    """Dedicated background `asyncio` event loop for bridging sync HTTP workers to async RSD/DTX."""

    def __init__(self, name: str = "uita-ios-rsd-loop"):
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._loop is None:
            raise RuntimeError("Failed to start background asyncio event loop for physical iOS driver.")

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for t in pending:
                t.cancel()
            if pending:
                with suppress(Exception):
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    def run(self, coro: Any, *, timeout: float = 60.0) -> Any:
        if self._loop is None or self._loop.is_closed():
            raise RuntimeError("Physical iOS background event loop is closed.")
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout=timeout)
        except BaseException:
            fut.cancel()
            raise

    def stop(self) -> None:
        loop, self._loop = self._loop, None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
            self._thread.join(timeout=5.0)


class RemotePhysicalIosDriver:
    """First-class public `ui-test-actions` driver for remote physical iOS devices."""

    supports_semantic_click_target = True
    # Frames share the encrypted RSD tunnel with automation, so live capture runs strictly serialized
    # under the session lock (`exclusive: True`) and at a gentle DERP-friendly cadence.
    live_policy = {"exclusive": True, "min_interval": 0.5, "duty": 0.25}

    def __init__(
        self,
        *,
        remote_host: str,
        pairing_bundle: str,
        backend_mode: str = "auto",
        expected_udid: str = "",
        target_bundle_id: str = "",
        app_ids: set[str] | None = None,
        app_installs: dict[str, str] | None = None,
        runner_ipa: str = "",
        runner_host_ipa: str = "",
        remote_pairing_port: int = DEFAULT_REMOTE_PAIRING_PORT,
        xctest_port: int = DEFAULT_XCTEST_PORT,
        xctest_in_tunnel: str = "always",
        transport_label: str = "auto",
        reuse_runner: bool = True,
        wan_tuning: bool = True,
        auto_launch: bool | None = None,
        session_duration_minutes: int = 15,
        allow_non_private_host: bool = False,
    ):
        self.remote_host = (remote_host or "").strip().strip("[]")
        if not self.remote_host:
            raise ValueError("remote-ios-host is required for RemotePhysicalIosDriver.")
        if not allow_non_private_host and not is_private_or_vpn_host(self.remote_host):
            raise ValueError(
                f"Refusing remote physical iOS connection to public IP {self.remote_host!r}; "
                "use a Tailscale IP (officially supported) or a private/routed LAN IP."
            )
        if not (pairing_bundle or "").strip():
            raise ValueError("A non-empty iOS pairing bundle (UITA_IOS_PAIRING_BUNDLE) is required.")

        mode = (backend_mode or "auto").strip().lower()
        if mode not in ("auto", "native", "hybrid"):
            raise ValueError(f"Unsupported remote physical iOS backend mode: {backend_mode!r}")
        if mode == "auto":
            mode = "hybrid" if (runner_ipa or "").strip() else "native"
        if mode == "hybrid" and not (runner_ipa or "").strip():
            raise ValueError("ios-backend=hybrid requires ios-runner-ipa (signed UitaRunnerUITests-Runner.ipa).")

        self.mode = mode
        self.expected_udid = validate_udid(expected_udid) if (expected_udid or "").strip() else ""
        self.target_bundle_id: str = (target_bundle_id or "").strip()
        self.app_ids: set[str] = set(app_ids or set())
        self.app_installs: dict[str, str] = dict(app_installs or {})
        if self.target_bundle_id:
            self.app_ids.add(self.target_bundle_id)
        for bid in self.app_installs:
            self.app_ids.add(bid)

        self.active_bundle_id: str = self.target_bundle_id or (next(iter(sorted(self.app_ids)), ""))
        # Default (`auto_launch=None`): only auto-launch in `start()` when `target_bundle_id` was
        # explicitly requested AND is not pending replacement in `app_installs`. Otherwise `start()`
        # would launch the old build into the foreground before `app.install`, stalling iOS
        # `installd` until the user manually closes the app (#146).
        self.auto_launch: bool = (
            bool(self.target_bundle_id) and (self.target_bundle_id not in self.app_installs)
            if auto_launch is None
            else bool(auto_launch)
        )
        self.active_pid: int | None = None
        self._install_target_hint: tuple[str, str | None] | None = None
        self._last_install_reterminated: bool = False
        self.runner_ipa = (runner_ipa or "").strip()
        self.runner_host_ipa = (runner_host_ipa or "").strip()
        self.remote_pairing_port = int(remote_pairing_port or DEFAULT_REMOTE_PAIRING_PORT)
        self.xctest_port = int(xctest_port or DEFAULT_XCTEST_PORT)
        self.xctest_in_tunnel = (xctest_in_tunnel or "always").strip().lower()
        if self.xctest_in_tunnel not in ("always", "auto", "never"):
            raise ValueError(f"Invalid ios-xctest-in-tunnel mode: {xctest_in_tunnel!r}")
        self.transport_label = (transport_label or "auto").strip().lower()
        self.reuse_runner = bool(reuse_runner)
        self.wan_tuning = bool(wan_tuning)
        self.session_duration_minutes = max(1, min(360, int(session_duration_minutes or 15)))
        self.xcui_session_timeout_s = max(900.0, float(self.session_duration_minutes * 60 + 600))

        self.is_physical_ios = True
        self.viewport: tuple[int, int] | None = None
        self.capture_size: tuple[int, int] | None = None
        self.generation: int = 0
        self.recovery_events: list[dict[str, Any]] = []
        self.runner_install_outcome: str | None = None
        self.runner_verified_hash: str | None = None
        self.xctest_transport_used: str | None = None
        self.rsd_capabilities: dict[str, Any] = {}
        self.device_metadata: dict[str, Any] = {}

        # State owned across lifecycle
        self._lock = threading.RLock()
        self._recover_lock = threading.Lock()
        self._closed = False
        self._store = IosPairingRecordStore()
        self._wan_ctx: Any = None
        self._pmd3_home_ctx: Any = None
        self._loop_thread: _AsyncLoopThread | None = None
        self._rsd_tunnel: Any = None
        self._rsd: Any = None
        self._native: NativeIos27Session | None = None
        self._hid_cm: Any = None
        self._hid: NativeHidController | None = None
        self._forwarder: RsdLoopbackForwarder | None = None
        self._xcui_task: Any = None
        self._xcui_errs: list[str] = []
        self._xctest_client: XCTestClient | None = None
        self._xctest_token: str = ""
        self._xctest_url: str = ""
        self._runner_meta: dict[str, Any] | None = None
        self._runner_bid: str = ""

        # Restore pairing bundle immediately so `self.device` (UDID) is known before device-isolation lease!
        try:
            self._store.__enter__()
            info = self._store.restore_bundle(pairing_bundle)
            if not info.get("has_remote_pairing_record"):
                raise RuntimeError(
                    "RemotePhysicalIosDriver requires a RemotePairing record (`remote_<UDID>.plist`) "
                    "in the pairing bundle."
                )
            bundle_udid = str(info["udid"])
            if self.expected_udid and bundle_udid != self.expected_udid:
                raise RuntimeError(
                    f"Configured UDID does not match pairing bundle UDID ({self.expected_udid[:4]}... vs {bundle_udid[:4]}...)."
                )
            self.device = bundle_udid
            self.udid = bundle_udid
            self.has_lockdown_record = bool(info.get("has_lockdown_record"))
            self.has_remote_pairing_record = bool(info.get("has_remote_pairing_record"))
        except Exception:
            self._store.__exit__(None, None, None)
            raise

    # ------------------------------------------------------------------
    # Lifecycle: startup, tunnel, XCTest boot, and recovery
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Establish the encrypted RSD tunnel, verify device identity, and initialize the backend."""
        with self._lock:
            if self._rsd is not None:
                return
            if self.mode == "hybrid":
                self._runner_meta = validate_ipa_archive(self.runner_ipa)
                self._runner_bid = str(self._runner_meta.get("bundle_id") or "")
                if not self._runner_bid:
                    raise ValueError("Signed ios-runner-ipa is missing CFBundleIdentifier.")

            # Stage isolated pymobiledevice3 home folder & WAN PyTCP tuning around tunnel lifetime
            try:
                self._pmd3_home_ctx = isolated_pmd3_home_folder(self._store.dir)
                self._pmd3_home_ctx.__enter__()
                self._stage_remote_pairing_file()

                self._wan_ctx = apply_wan_pytcp_tuning(enabled=self.wan_tuning)
                self._wan_ctx.__enter__()
                self._loop_thread = _AsyncLoopThread()

                self._loop_thread.run(self._async_open_tunnel_and_probe(), timeout=115.0)
                if self.auto_launch and self.active_bundle_id:
                    with suppress(Exception):
                        self._loop_thread.run(self._async_launch_app(self.active_bundle_id), timeout=25.0)
                if self.mode == "hybrid":
                    self._boot_hybrid_xctest(allow_install=True)
                self.generation = 1
            except Exception:
                self.close()
                raise

    def _stage_remote_pairing_file(self) -> Path:
        src = self._store.remote_pairing_plist_path
        if not src or not src.is_file():
            raise RuntimeError("Missing remote_<UDID>.plist in pairing store.")
        try:
            from pymobiledevice3.pair_records import PAIRING_RECORD_EXT, get_remote_pairing_record_filename

            fname = f"{get_remote_pairing_record_filename(self.udid)}.{PAIRING_RECORD_EXT}"
        except Exception:
            fname = f"remote_{self.udid}.plist"
        dest = self._store.dir / fname
        if dest.resolve() != src.resolve():
            dest.write_bytes(src.read_bytes())
        return dest

    async def _async_open_tunnel_and_probe(self) -> None:
        from pymobiledevice3.remote import userspace_tunnel

        last_exc: Exception | None = None
        tunnel: Any = None
        rsd: Any = None
        for attempt in range(3):
            candidate = userspace_tunnel.UserspaceRsdTunnel(
                serial=self.udid,
                autopair=False,
                remotepairing=True,
                remotepairing_address=(self.remote_host, self.remote_pairing_port),
            )
            try:
                rsd = await asyncio.wait_for(candidate.aopen(), timeout=35.0)
                tunnel = candidate
                break
            except BaseException as exc:
                with suppress(Exception):
                    await candidate.aclose()
                if not isinstance(exc, Exception):
                    raise
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(2.0 * (attempt + 1))
        if rsd is None or tunnel is None:
            raise last_exc or RuntimeError("Failed to establish RemotePairing RSD tunnel.")
        if self._closed:
            with suppress(Exception):
                await tunnel.aclose()
            raise RuntimeError("RemotePhysicalIosDriver closed while opening tunnel.")
        connected_udid = str(getattr(rsd, "udid", "") or "")
        if connected_udid and connected_udid != self.udid:
            with suppress(Exception):
                await tunnel.aclose()
            raise RuntimeError("Connected iPhone UDID does not match the pairing bundle UDID.")

        self._rsd_tunnel = tunnel
        self._rsd = rsd
        self._native = NativeIos27Session(rsd)
        self.rsd_capabilities = dict(self._native.capabilities)

        all_vals = getattr(rsd, "all_values", {}) or {}
        peer_info = getattr(rsd, "peer_info", {}) or {}
        self.device_metadata = {
            "product_type": all_vals.get("ProductType") or peer_info.get("ProductType") or "iPhone",
            "os_version": str(all_vals.get("ProductVersion") or getattr(rsd, "product_version", "") or ""),
            "build_version": str(all_vals.get("BuildVersion") or peer_info.get("BuildVersion") or ""),
        }

        # Populate logical viewport from CoreDevice DeviceInfoService if available
        if self.rsd_capabilities.get("coredevice_device_info"):
            with suppress(Exception):
                disp = await self._native.display_info(timeout_s=12.0)
                d = disp.get("display") if isinstance(disp, dict) else None
                if isinstance(d, dict):
                    bounds = d.get("bounds")
                    scale = float(d.get("pointScale") or d.get("scale") or 3.0)
                    if (
                        isinstance(bounds, list)
                        and len(bounds) == 2
                        and isinstance(bounds[1], list)
                        and len(bounds[1]) == 2
                        and scale > 0
                    ):
                        self.viewport = (round(float(bounds[1][0]) / scale), round(float(bounds[1][1]) / scale))

    async def _async_ensure_hid(self) -> NativeHidController:
        if self._native is None:
            raise RuntimeError("Native iOS session is not connected.")
        if self._hid is not None:
            return self._hid
        cm = self._native.hid_session()
        hid = await asyncio.wait_for(cm.__aenter__(), timeout=30.0)
        self._hid_cm = cm
        self._hid = hid
        return hid

    async def _async_close_hid(self) -> None:
        cm, self._hid_cm = self._hid_cm, None
        self._hid = None
        if cm is not None:
            with suppress(Exception):
                await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=5.0)

    def _install_timeout_s(
        self,
        size_bytes: int = 0,
        *,
        requested_timeout_s: float | int | None = None,
    ) -> float:
        """Compute a safe IPA install timeout scaling with WAN links and IPA size (#145)."""
        if requested_timeout_s is not None:
            return max(30.0, min(1800.0, float(requested_timeout_s)))
        size_mb = max(0.0, float(size_bytes) / (1024.0 * 1024.0))
        if self.wan_tuning:
            return min(1200.0, max(600.0, 240.0 + size_mb * 8.0))
        return min(600.0, max(180.0, 120.0 + size_mb * 2.0))

    def _runner_install_timeout_s(self) -> float:
        total_bytes = int((self._runner_meta or {}).get("size_bytes") or 0)
        if self.runner_host_ipa:
            with suppress(OSError):
                total_bytes += Path(self.runner_host_ipa).stat().st_size
        return self._install_timeout_s(total_bytes)

    def _boot_hybrid_xctest(self, *, allow_install: bool = True) -> None:
        assert self._loop_thread is not None
        assert self._runner_meta is not None

        # 1. Check runner reuse via filtered InstallationProxy lookup
        installed_info = self._loop_thread.run(
            self._async_lookup_app(self._runner_bid), timeout=20.0
        )
        decision = decide_runner_reuse(
            installed_info,
            self._runner_meta,
            force_reinstall=(not self.reuse_runner),
        )
        if decision["can_reuse"]:
            self.runner_install_outcome = "reused"
        elif allow_install:
            self._loop_thread.run(self._async_install_runner(), timeout=self._runner_install_timeout_s())
            self.runner_install_outcome = "installed"
        else:
            self.runner_install_outcome = "reused"

        # 2. Boot XCUITestService + RsdLoopbackForwarder and verify /health identity off-loop
        try:
            self._start_and_verify_xctest_once()
        except Exception:
            if allow_install and self.runner_install_outcome == "reused":
                # Single bounded recovery: reinstall fresh runner and re-verify!
                self._teardown_xctest_only()
                self._loop_thread.run(self._async_install_runner(), timeout=self._runner_install_timeout_s())
                self.runner_install_outcome = "reinstalled_after_validation_failure"
                self._start_and_verify_xctest_once()
            else:
                raise

    def _start_and_verify_xctest_once(self) -> None:
        assert self._loop_thread is not None
        assert self._runner_meta is not None
        token = secrets.token_hex(32)
        target_bid = self.active_bundle_id or self._runner_bid
        start_info = self._loop_thread.run(
            self._async_start_xctest_and_forwarder(token=token, target_bid=target_bid),
            timeout=45.0,
        )
        tunnel_url: str | None = start_info.get("tunnel_url")
        direct_url = f"http://{_format_http_host(self.remote_host)}:{self.xctest_port}"
        encrypted_vpn = self.transport_label in ("tailscale", "wireguard", "ikev2")
        allow_direct = self.xctest_in_tunnel == "never" or (self.xctest_in_tunnel == "auto" and encrypted_vpn)

        tunnel_client = XCTestClient(tunnel_url, token=token, allow_private_network=False) if tunnel_url else None
        direct_client: XCTestClient | None = None
        if allow_direct:
            with suppress(ValueError):
                direct_client = XCTestClient(direct_url, token=token, allow_private_network=True)

        chosen: XCTestClient | None = None
        chosen_url = ""
        chosen_transport = ""
        health: dict[str, Any] = {}
        deadline = time.monotonic() + 30.0
        poll_i = 0
        try:
            while time.monotonic() < deadline:
                if self._xcui_task is not None and self._xcui_task.done():
                    break
                if tunnel_client is not None:
                    try:
                        res = tunnel_client.health(timeout=2.5)
                        if isinstance(res, dict) and res.get("ok"):
                            chosen = tunnel_client
                            chosen_url = tunnel_url or ""
                            chosen_transport = "rsd_encrypted_in_tunnel_loopback"
                            health = res
                            break
                    except Exception:
                        pass
                if direct_client is not None and (self.xctest_in_tunnel == "never" or poll_i >= 3):
                    try:
                        res = direct_client.health(timeout=2.5)
                        if isinstance(res, dict) and res.get("ok"):
                            chosen = direct_client
                            chosen_url = direct_url
                            chosen_transport = "direct_encrypted_vpn_http"
                            health = res
                            break
                    except Exception:
                        pass
                poll_i += 1
                time.sleep(0.5)

            if chosen is None:
                raise RuntimeError(
                    f"UitaXCTestRunner failed to become healthy on port {self.xctest_port}: {self._xcui_errs}"
                )

            want_hash = str(self._runner_meta.get("runner_hash") or "").strip()
            got_hash = str(health.get("runner_hash") or "").strip()
            if want_hash and got_hash != want_hash:
                raise RuntimeError(f"Installed runner hash mismatch on /health (expected {want_hash!r}, got {got_hash!r})")

            if chosen is tunnel_client and direct_client is not None:
                direct_client.close()
            elif chosen is direct_client:
                if tunnel_client is not None:
                    tunnel_client.close()
                if self._forwarder is not None:
                    self._loop_thread.run(self._forwarder.close(), timeout=5.0)
                    self._forwarder = None

            self._xctest_client = chosen
            self._xctest_token = token
            self._xctest_url = chosen_url
            self.xctest_transport_used = chosen_transport
            self.runner_verified_hash = got_hash or None
        except Exception:
            if tunnel_client is not None and tunnel_client is not chosen:
                with suppress(Exception):
                    tunnel_client.close()
            if direct_client is not None and direct_client is not chosen:
                with suppress(Exception):
                    direct_client.close()
            if chosen is not None:
                with suppress(Exception):
                    chosen.close()
            self._teardown_xctest_only()
            raise

    async def _async_start_xctest_and_forwarder(self, *, token: str, target_bid: str) -> dict[str, Any]:
        from pymobiledevice3.services.dvt.testmanaged.xcuitest import TestConfig, XCUITestService

        cfg = await asyncio.wait_for(
            TestConfig.create_for(
                self._rsd,
                runner_bundle_id=self._runner_bid,
                target_bundle_id=target_bid,
            ),
            timeout=30.0,
        )
        cfg.runner_app_env = {
            "UITA_XCTEST_TOKEN": token,
            "UITA_XCTEST_PORT": str(self.xctest_port),
            "UITA_TARGET_BUNDLE_ID": target_bid,
        }
        cfg.tests_to_run = ["UitaXCTestRunner/testServeForever"]
        self._xcui_errs = []

        async def _runner_loop() -> None:
            try:
                svc = XCUITestService(self._rsd)
                await svc.run(cfg, timeout=self.xcui_session_timeout_s)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._xcui_errs.append(redact_remote_secrets(f"{type(exc).__name__}: {exc}"))

        self._xcui_task = asyncio.create_task(_runner_loop())
        tunnel_url: str | None = None
        if self.xctest_in_tunnel in ("always", "auto"):
            fwd = RsdLoopbackForwarder(self._rsd, self.xctest_port)
            await fwd.start()
            self._forwarder = fwd
            tunnel_url = fwd.local_url
        return {"tunnel_url": tunnel_url}

    async def _async_lookup_app(self, bundle_id: str) -> dict[str, Any] | None:
        from pymobiledevice3.services import installation_proxy

        try:
            async with installation_proxy.InstallationProxyService(lockdown=self._rsd) as installer:
                looked = await installer.lookup(
                    {
                        "BundleIDs": [bundle_id],
                        "ApplicationType": "User",
                        "ReturnAttributes": [
                            "CFBundleIdentifier",
                            "CFBundleExecutable",
                            "CFBundleVersion",
                            "CFBundleShortVersionString",
                            "Path",
                            "UitaRunnerHash",
                        ],
                    }
                )
                if isinstance(looked, dict) and bundle_id in looked:
                    return looked[bundle_id]
        except Exception:
            return None
        return None

    async def _async_install_ipa(self, ipa_path: Path) -> None:
        """Stage the IPA over AFC first, then open a fresh InstallationProxyService (#151).

        `InstallationProxyService.install_from_local()` opens `installation_proxy` before the
        AFC upload starts; over slower WAN/Tailscale links (>2 min upload), iOS drops the idle
        `installation_proxy` RSD stream before `send_package()` receives progress, and its
        `finally: afc.rm_single()` can also raise on an expired AFC stream. Staging over AFC
        first, closing AFC, and only then opening a fresh `InstallationProxyService` avoids idle
        stream drops and allows a bounded 1x retry against the already-staged package without
        repeating a multi-minute WAN upload.
        """
        from pymobiledevice3.services import installation_proxy

        self._last_install_reterminated = False
        try:
            from pymobiledevice3.services import afc as afc_mod
        except Exception:
            afc_mod = None

        installer_cls = installation_proxy.InstallationProxyService
        can_stage_first = afc_mod is not None and hasattr(afc_mod, "AfcService") and (
            hasattr(installer_cls, "send_package") or hasattr(installer_cls, "_watch_completion")
        )
        if not can_stage_first:
            async with installer_cls(lockdown=self._rsd) as installer:
                await installer.install_from_local(ipa_path)
            return

        if ipa_path.is_dir():
            create_ipa = getattr(installation_proxy, "create_ipa_contents_from_directory", None)
            if not callable(create_ipa):
                async with installer_cls(lockdown=self._rsd) as installer:
                    await installer.install_from_local(ipa_path)
                return
            ipa_bytes = create_ipa(str(ipa_path))
        else:
            ipa_bytes = ipa_path.read_bytes()

        remote_dir = str(getattr(installation_proxy, "TEMP_REMOTE_BASEDIR", "/PublicStaging/pymobiledevice3"))
        remote_path = f"{remote_dir}/uita-{uuid.uuid4().hex}.ipa"
        uploaded = False

        try:
            # Phase 1: Upload to /PublicStaging via AFC only (no idle installation_proxy stream).
            for attempt in range(2):
                try:
                    async with afc_mod.AfcService(self._rsd) as afc:
                        await afc.makedirs(remote_dir)
                        await afc.set_file_contents(remote_path, ipa_bytes)
                    uploaded = True
                    break
                except Exception as exc:
                    if attempt == 0 and _is_transient_install_stream_error(exc):
                        await asyncio.sleep(1.0)
                        continue
                    raise

            # Phase 2: If installing a target app, re-verify it is not open right before `installd`
            # starts (guards against the app still being open or reopened during a slow WAN upload).
            if self._install_target_hint is not None:
                hint_bid, hint_exec = self._install_target_hint
                with suppress(Exception):
                    if await self._async_terminate_app(hint_bid, executable_name=hint_exec):
                        self._last_install_reterminated = True
                        await asyncio.sleep(0.5)

            # Phase 3: Open a fresh InstallationProxyService after upload completes, retrying once
            # on transient stream drop against the already-staged package (no re-upload).
            for attempt in range(2):
                try:
                    async with installer_cls(lockdown=self._rsd) as installer:
                        if hasattr(installer, "send_package"):
                            await installer.send_package("Install", {}, None, remote_path)
                        else:
                            await installer.service.send_plist(
                                {
                                    "Command": "Install",
                                    "ClientOptions": {},
                                    "PackagePath": remote_path,
                                }
                            )
                            await installer._watch_completion(None)
                    break
                except Exception as exc:
                    if attempt == 0 and _is_transient_install_stream_error(exc):
                        await asyncio.sleep(1.0)
                        continue
                    raise
        finally:
            # Phase 4: Best-effort cleanup of the staged file on a fresh AFC connection so a
            # dropped cleanup stream can never fail a completed install or mask a real error.
            if uploaded:
                with suppress(Exception):
                    async with afc_mod.AfcService(self._rsd) as afc:
                        await asyncio.wait_for(afc.rm_single(remote_path, force=True), timeout=15.0)

    async def _async_install_runner(self) -> None:
        if self.runner_host_ipa:
            await self._async_install_ipa(Path(self.runner_host_ipa))
        await self._async_install_ipa(Path(self.runner_ipa))

    async def _async_launch_app(self, bundle_id: str) -> int:
        from pymobiledevice3.services.dvt.instruments import dvt_provider, process_control

        async with dvt_provider.DvtProvider(self._rsd) as dvt:
            async with process_control.ProcessControl(dvt) as pc:
                pid = await asyncio.wait_for(pc.launch(bundle_id), timeout=20.0)
        self.active_bundle_id = bundle_id
        self.active_pid = int(pid)
        return int(pid)

    async def _async_terminate_app(
        self,
        bundle_id: str,
        *,
        executable_name: str | None = None,
        verify_exit: bool = True,
    ) -> bool:
        from pymobiledevice3.services.dvt.instruments import device_info as dvt_di, dvt_provider, process_control

        app_path: str | None = None
        resolved_exec: str | None = executable_name
        installed = await self._async_lookup_app(bundle_id)
        if isinstance(installed, dict):
            raw_path = installed.get("Path")
            if isinstance(raw_path, str) and raw_path.strip():
                app_path = raw_path.strip()
            raw_exec = installed.get("CFBundleExecutable")
            if not resolved_exec and isinstance(raw_exec, str) and raw_exec.strip():
                resolved_exec = raw_exec.strip()

        async def _discover_live_pids(pc: Any, di: Any) -> list[int]:
            found: list[int] = []
            # 1. Authoritative DVT ProcessControl lookup by exact bundle identifier.
            pid_lookup = getattr(pc, "process_identifier_for_bundle_identifier", None)
            if callable(pid_lookup):
                with suppress(Exception):
                    direct_pid = await asyncio.wait_for(pid_lookup(bundle_id), timeout=10.0)
                    if isinstance(direct_pid, int) and direct_pid > 0:
                        found.append(direct_pid)
            # 2. DVT DeviceInfo proclist scan (catches sibling processes or older DVT stacks).
            if di is not None:
                with suppress(Exception):
                    procs = await asyncio.wait_for(di.proclist(), timeout=10.0)
                    for pid in _match_proclist_pids(
                        procs,
                        bundle_id,
                        executable_name=resolved_exec,
                        app_path=app_path,
                    ):
                        if pid not in found:
                            found.append(pid)
            return found

        async def _kill_pid(pc: Any, pid: int) -> bool:
            try:
                await asyncio.wait_for(pc.kill(int(pid)), timeout=10.0)
                return True
            except Exception:
                sig_fn = getattr(pc, "signal", None)
                if callable(sig_fn):
                    with suppress(Exception):
                        await asyncio.wait_for(sig_fn(int(pid), 9), timeout=10.0)
                        return True
                return False

        killed_any = False
        async with dvt_provider.DvtProvider(self._rsd) as dvt:
            async with process_control.ProcessControl(dvt) as pc:
                di_cm = dvt_di.DeviceInfo(dvt)
                di: Any = None
                with suppress(Exception):
                    di = await di_cm.__aenter__()
                try:
                    live_pids = await _discover_live_pids(pc, di)
                    target_pids = list(live_pids)
                    if (
                        bundle_id == self.active_bundle_id
                        and self.active_pid
                        and int(self.active_pid) not in target_pids
                    ):
                        target_pids.append(int(self.active_pid))

                    for pid in target_pids:
                        if await _kill_pid(pc, pid):
                            killed_any = True

                    if killed_any and live_pids and verify_exit:
                        for check_idx in range(6):
                            await asyncio.sleep(0.35)
                            remaining = await _discover_live_pids(pc, di)
                            if not remaining:
                                break
                            if check_idx in (1, 3):
                                for pid in remaining:
                                    await _kill_pid(pc, pid)
                finally:
                    if di is not None:
                        with suppress(Exception):
                            await di_cm.__aexit__(None, None, None)

        if bundle_id == self.active_bundle_id:
            self.active_pid = None
        return killed_any

    def _teardown_xctest_only(self) -> None:
        cli, self._xctest_client = self._xctest_client, None
        if cli is not None:
            with suppress(Exception):
                cli.shutdown()
            with suppress(Exception):
                cli.close()
        if self._loop_thread is not None:
            with suppress(Exception):
                self._loop_thread.run(self._async_teardown_xctest_only(), timeout=10.0)

    async def _async_teardown_xctest_only(self) -> None:
        fwd, self._forwarder = self._forwarder, None
        if fwd is not None:
            with suppress(Exception):
                await fwd.close()
        task, self._xcui_task = self._xcui_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=4.0)

    async def _async_teardown_tunnel(self) -> None:
        await self._async_teardown_xctest_only()
        await self._async_close_hid()
        nat, self._native = self._native, None
        if nat is not None:
            with suppress(Exception):
                await nat.close()
        tunnel, self._rsd_tunnel = self._rsd_tunnel, None
        self._rsd = None
        if tunnel is not None:
            with suppress(Exception):
                await asyncio.wait_for(tunnel.aclose(), timeout=8.0)

    def recover(self, *, full_tunnel: bool = True, reason: str = "transport_error") -> dict[str, Any]:
        """Single-flight recovery state machine: cleanly tears down and rebuilds XCTest or full RSD tunnel."""
        with self._recover_lock:
            t0 = time.monotonic()
            with self._lock:
                if self._closed or self._loop_thread is None:
                    raise RuntimeError("Cannot recover a closed RemotePhysicalIosDriver.")
                lt = self._loop_thread
            if full_tunnel:
                had_running_app = self.active_pid is not None
                self._teardown_xctest_only()
                lt.run(self._async_teardown_tunnel(), timeout=20.0)
                self.active_pid = None
                lt.run(self._async_open_tunnel_and_probe(), timeout=115.0)
                if self._closed:
                    raise RuntimeError("RemotePhysicalIosDriver closed during recovery.")
                if self.active_bundle_id and (self.auto_launch or had_running_app):
                    with suppress(Exception):
                        lt.run(self._async_launch_app(self.active_bundle_id), timeout=25.0)
                if self._closed:
                    raise RuntimeError("RemotePhysicalIosDriver closed during recovery.")
                if self.mode == "hybrid":
                    self._boot_hybrid_xctest(allow_install=False)
            elif self.mode == "hybrid":
                self._teardown_xctest_only()
                if self._closed:
                    raise RuntimeError("RemotePhysicalIosDriver closed during recovery.")
                self._boot_hybrid_xctest(allow_install=False)
            else:
                lt.run(self._async_reset_native_warm_clients(), timeout=15.0)
            with self._lock:
                if self._closed:
                    self._teardown_xctest_only()
                    with suppress(Exception):
                        lt.run(self._async_teardown_tunnel(), timeout=15.0)
                    raise RuntimeError("RemotePhysicalIosDriver closed during recovery.")
            self.generation += 1
            ev = {
                "ok": True,
                "generation": self.generation,
                "full_tunnel": full_tunnel,
                "reason": reason,
                "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            self.recovery_events.append(ev)
            return ev

    async def _async_reset_native_warm_clients(self) -> None:
        await self._async_close_hid()
        if self._native is not None:
            with suppress(Exception):
                await self._native.close()

    def inject_tunnel_drop_for_recovery_test(self) -> None:
        """Tear down the active RSD tunnel intentionally to test full tunnel recovery."""
        with self._recover_lock:
            if self._loop_thread is not None:
                self._teardown_xctest_only()
                self._loop_thread.run(self._async_teardown_tunnel(), timeout=15.0)

    def inject_secondary_session_drop_for_recovery_test(self) -> None:
        """Tear down XCTest (hybrid) or warm HID/AX clients (native) to test soft recovery."""
        with self._recover_lock:
            if self.mode == "hybrid":
                self._teardown_xctest_only()
            elif self._loop_thread is not None:
                self._loop_thread.run(self._async_reset_native_warm_clients(), timeout=15.0)

    # ------------------------------------------------------------------
    # Public Driver Interface (Session.backend + Automation.driver)
    # ------------------------------------------------------------------
    def capabilities(self) -> set[str]:
        caps: set[str] = {"device.info"}
        if self.rsd_capabilities.get("native_runner_free_screenshot_supported") or self.mode == "hybrid":
            caps.add("screenshot.capture")
        if self.mode == "hybrid":
            caps.update({
                "tree.snapshot",
                "pointer.click",
                "pointer.double_tap",
                "pointer.long_press",
                "pointer.drag",
                "pointer.swipe",
                "text.insert",
                "device.orientation",
                "ui.windows",
                "ui.active_window",
                "ui.active_application",
                "alert.present",
                "alert.accept",
                "alert.deny",
                "alert.dismiss",
            })
        else:
            if self.rsd_capabilities.get("native_bulk_ax_tree_supported"):
                caps.add("tree.snapshot")
            if self.rsd_capabilities.get("native_runner_free_touch_supported"):
                caps.update({
                    "pointer.click",
                    "pointer.double_tap",
                    "pointer.long_press",
                    "pointer.drag",
                    "pointer.swipe",
                    "text.insert",
                })
        if self.rsd_capabilities.get("coredevice_pasteboard"):
            caps.update({"clipboard.get", "clipboard.set"})
        if self.app_ids:
            caps.update({"app.launch", "app.terminate", "app.restart", "app.foreground"})
        if self.app_installs:
            caps.add("app.install")
        return caps

    def capture(self) -> bytes:
        """Capture a logical-viewport PNG screenshot for `/v1/screenshot` and `screenshot.capture`."""
        if self._loop_thread is None or self._native is None:
            raise CommandError("device_unavailable", "Remote physical iOS session is not connected.", 503, retryable=True)

        raw: bytes | None = None
        if self.mode == "hybrid" and self._xctest_client is not None:
            try:
                raw = self._xctest_client.screenshot()
            except Exception:
                raw = None
        if not raw:
            shot = self._loop_thread.run(
                self._native.screenshot(prefer="coredevice", allow_fallback=True, timeout_s=20.0),
                timeout=25.0,
            )
            raw = shot.get("image_bytes") if isinstance(shot, dict) else None
        dims = png_dimensions(raw) if raw else None
        if not raw or not dims:
            raise CommandError("capture_failed", "Failed to capture PNG screenshot from physical iPhone.", 503, retryable=True)

        self.capture_size = dims
        if self.viewport is None:
            # Default logical points: divide 3x Retina width > 900 by 3
            if dims[0] > 900:
                self.viewport = (round(dims[0] / 3.0), round(dims[1] / 3.0))
            else:
                self.viewport = dims
        if dims == self.viewport:
            return raw

        from PIL import Image

        with Image.open(BytesIO(raw)) as img:
            resampling = getattr(Image.Resampling, "BILINEAR", Image.Resampling.LANCZOS)
            img = img.resize(self.viewport, resampling)
            out = BytesIO()
            try:
                img.save(out, "PNG", compress_level=1)
            except TypeError:
                img.save(out, "PNG")
            return out.getvalue()

    def live_capture(self, max_edge: int) -> bytes:
        """Capture a compact frame for live view without disrupting automation over UserspaceRsdTunnel.

        In `hybrid` mode, fetches a runner-scaled JPEG over Keep-Alive (`~30-70 KB`).
        In `native` mode (or hybrid fallback), reuses the warm `ScreenCaptureService` handle and
        negotiates JPEG when CoreDevice supports it (falling back cleanly to PNG).
        """
        if self._loop_thread is None or self._native is None:
            raise CommandError("device_unavailable", "Remote physical iOS session is not connected.", 503, retryable=True)

        if self.mode == "hybrid" and self._xctest_client is not None:
            try:
                scale = live_scale(self.capture_size or self.viewport, max_edge)
                raw = self._xctest_client.screenshot(fmt="jpeg", quality=70, scale=scale)
                if raw:
                    return raw
            except Exception:
                pass

        shot = self._loop_thread.run(
            self._native.screenshot(
                prefer="coredevice",
                allow_fallback=True,
                timeout_s=15.0,
                requested_format="jpeg",
                keep_warm=True,
            ),
            timeout=20.0,
        )
        raw = shot.get("image_bytes") if isinstance(shot, dict) else None
        if not raw:
            raise CommandError("capture_failed", "Failed to capture live frame from physical iPhone.", 503, retryable=True)
        return raw

    def pointer(self, kind: str, points: list[tuple[float, float]], duration: float) -> dict[str, Any]:
        x, y = points[0]
        if kind == "click":
            return self.execute("pointer.click", {"x": x, "y": y})
        ex, ey = points[1]
        return self.execute(
            "pointer.drag",
            {"x": x, "y": y, "end_x": ex, "end_y": ey, "duration_ms": round(duration * 1000)},
        )

    def type_text(self, text: str) -> dict[str, Any]:
        return self.execute("text.insert", {"text": text})

    def _require_allowed_app(self, bundle_id: str) -> str:
        bid = str(bundle_id or "").strip()
        if not bid or bid not in self.app_ids:
            raise CommandError("app_not_allowed", f"Application {bid!r} is not in workflow app-ids allowlist.", 403)
        return bid

    def execute(self, command: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._loop_thread is None or self._native is None:
            raise CommandError("device_unavailable", "Remote physical iOS driver is not started.", 503, retryable=True)

        if command == "device.info":
            batt = self._loop_thread.run(self._native.battery_info(timeout_s=10.0), timeout=12.0)
            vp = self.viewport or (0, 0)
            return {
                "platform": "ios",
                "model": self.device_metadata.get("product_type", "iPhone"),
                "device_id": f"{self.udid[:4]}...{self.udid[-6:]}",
                "os_version": self.device_metadata.get("os_version", ""),
                "build_version": self.device_metadata.get("build_version", ""),
                "form_factor_hardware": "physical",
                "transport": self.transport_label,
                "backend_mode": self.mode,
                "xctest_transport": self.xctest_transport_used,
                "runner_install_outcome": self.runner_install_outcome,
                "runner_hash": self.runner_verified_hash,
                "generation": self.generation,
                "viewport": {"width": vp[0], "height": vp[1]},
                "battery": batt,
                "rsd_capabilities": self.rsd_capabilities,
                "capabilities": sorted(self.capabilities()),
            }

        if command == "tree.snapshot":
            if self.mode == "hybrid" and self._xctest_client is not None:
                tree = self._xctest_client.snapshot(
                    self.viewport,
                    bundle_id=self.active_bundle_id,
                    limit=params.get("limit", 2500),
                    include_hidden=params.get("include_hidden", True),
                    include_remote=True,
                    max_depth=params.get("max_depth", 48),
                )
                if self._xctest_client.last_viewport:
                    self.viewport = self._xctest_client.last_viewport
                return tree
            if self.rsd_capabilities.get("native_bulk_ax_tree_supported"):
                vp = self.viewport or (402, 874)
                hit_pt = (vp[0] * 0.5, vp[1] * 0.5) if not self.active_pid else None
                res = self._loop_thread.run(
                    self._native.snapshot_tree(
                        pid=self.active_pid,
                        hit_test_point=hit_pt,
                        bundle_id=self.active_bundle_id or None,
                        max_depth=int(params.get("max_depth", 32)),
                        max_nodes=int(params.get("limit", 512)),
                        timeout_s=15.0,
                    ),
                    timeout=20.0,
                )
                if res.get("pid"):
                    self.active_pid = int(res["pid"])
                return {
                    "viewport": {"width": vp[0], "height": vp[1]},
                    "nodes": res.get("nodes") or [],
                    "foreground_app": res.get("bundle_id") or self.active_bundle_id or "",
                    "engine": res.get("engine", "ios_native_remote_ax"),
                    "performance": res.get("performance") or {},
                }
            raise CommandError("unsupported", "Native tree.snapshot requires remoteAXService (iOS 27+) or hybrid mode.")

        if command in ("pointer.click", "pointer.double_tap", "pointer.long_press"):
            x, y = float(params["x"]), float(params["y"])
            count = 2 if command == "pointer.double_tap" else int(params.get("count", 1))
            hold_s = (
                max(0.2, float(params.get("duration_ms", 800)) / 1000.0)
                if command == "pointer.long_press"
                else float(params.get("hold_ms", 0)) / 1000.0
            )
            if self.mode == "hybrid" and self._xctest_client is not None:
                target = params.get("_target") if isinstance(params.get("_target"), dict) else None
                target_bundle = (target.get("owner_app") if target else None) or self.active_bundle_id
                return self._xctest_client.tap(
                    x, y, duration=hold_s, count=count, bundle_id=target_bundle, target=target
                )
            vp = self.viewport or (402, 874)
            return self._loop_thread.run(
                self._async_native_tap(x, y, viewport=vp, count=count, hold_s=hold_s),
                timeout=35.0,
            )

        if command in ("pointer.drag", "pointer.swipe"):
            x, y = float(params["x"]), float(params["y"])
            ex, ey = float(params["end_x"]), float(params["end_y"])
            dur_s = max(0.05, float(params.get("duration_ms", 350)) / 1000.0)
            if self.mode == "hybrid" and self._xctest_client is not None:
                hold_s = max(0.05, float(params.get("hold_ms", 50)) / 1000.0)
                return self._xctest_client.drag(x, y, ex, ey, hold=hold_s)
            vp = self.viewport or (402, 874)
            return self._loop_thread.run(
                self._async_native_drag(x, y, ex, ey, viewport=vp, duration_s=dur_s),
                timeout=35.0,
            )

        if command == "text.insert":
            text = str(params.get("text", ""))
            if self.mode == "hybrid" and self._xctest_client is not None:
                return self._xctest_client.type_text(text, bundle_id=self.active_bundle_id)
            # Preflight ASCII validation BEFORE dispatching any HID keystroke!
            if not NativeHidController.is_supported_ascii(text):
                raise CommandError(
                    "unsupported_characters",
                    "Native UniversalHID text.insert supports printable ASCII/Enter/Tab/Backspace only; "
                    "use ios-backend=hybrid for arbitrary Unicode text.",
                )
            return self._loop_thread.run(self._async_native_type(text), timeout=35.0)

        if command == "clipboard.get":
            res = self._loop_thread.run(self._native.get_pasteboard(timeout_s=10.0), timeout=12.0)
            return {"ok": True, "text": res.get("text", "")}

        if command == "clipboard.set":
            text = str(params.get("text", ""))
            self._loop_thread.run(self._native.set_pasteboard(text, timeout_s=10.0), timeout=12.0)
            return {"ok": True}

        if command == "app.install":
            bid = self._require_allowed_app(params.get("id", ""))
            artifact = self.app_installs.get(bid)
            if not artifact:
                raise CommandError("app_install_not_allowed", f"No allowlisted IPA artifact configured for {bid!r}.", 403)
            ipa = Path(artifact)
            meta = validate_ipa_archive(ipa)
            if meta.get("bundle_id") != bid:
                raise CommandError(
                    "bundle_id_mismatch",
                    f"IPA bundle ID {meta.get('bundle_id')!r} does not match requested app {bid!r}.",
                )
            # Terminate any running instance of the target bundle before replacing it so iOS
            # `installd` does not stall at 0% while the old app holds the foreground/container (#146).
            terminated_existing = False
            with suppress(Exception):
                terminated_existing = bool(
                    self._loop_thread.run(
                        self._async_terminate_app(bid, executable_name=meta.get("executable_name")),
                        timeout=15.0,
                    )
                )
            if terminated_existing:
                time.sleep(0.5)
            req_timeout = params.get("timeout_s")
            if req_timeout is None and isinstance(params.get("timeout_ms"), (int, float)):
                req_timeout = float(params["timeout_ms"]) / 1000.0
            install_timeout = self._install_timeout_s(
                int(meta.get("size_bytes") or 0),
                requested_timeout_s=req_timeout,
            )
            self._install_target_hint = (bid, meta.get("executable_name"))
            self._last_install_reterminated = False
            try:
                self._loop_thread.run(self._async_install_ipa(ipa), timeout=install_timeout)
            finally:
                self._install_target_hint = None
            terminated_existing = terminated_existing or self._last_install_reterminated
            return {
                "ok": True,
                "id": bid,
                "size_bytes": meta["size_bytes"],
                "sha256": meta["sha256"],
                "terminated_existing": terminated_existing,
                "timeout_s": install_timeout,
            }

        if command in ("app.launch", "app.foreground", "app.restart"):
            bid = self._require_allowed_app(params.get("id") or self.active_bundle_id)
            if command == "app.restart":
                with suppress(Exception):
                    self._loop_thread.run(self._async_terminate_app(bid), timeout=15.0)
            pid = self._loop_thread.run(self._async_launch_app(bid), timeout=25.0)
            return {"ok": True, "id": bid, "pid": pid}

        if command == "app.terminate":
            bid = self._require_allowed_app(params.get("id") or self.active_bundle_id)
            terminated = self._loop_thread.run(self._async_terminate_app(bid), timeout=15.0)
            return {"ok": True, "id": bid, "terminated": terminated}

        if command == "device.biometric":
            raise CommandError(
                "unsupported_command",
                "Simulated biometric control is simulator-only and unavailable on physical Secure Enclave devices.",
                422,
            )

        if command in ("ui.windows", "ui.active_window", "ui.active_application") and self.mode == "hybrid":
            if self._xctest_client is None:
                raise CommandError("device_unavailable", "Hybrid XCTest runner is not connected.", 503, retryable=True)
            result, last_vp = xctest_window_command(
                self._xctest_client,
                command,
                self.viewport,
                bundle_id=self.active_bundle_id,
                default_pid=self.active_pid,
            )
            if last_vp:
                self.viewport = last_vp
            return result

        if command == "device.orientation" and self.mode == "hybrid" and self._xctest_client is not None:
            res = self._xctest_client.orientation(params["orientation"])
            self.capture_size = None
            return res

        raise CommandError("unsupported", f"Command {command!r} is not supported by ios-backend={self.mode!r}.")

    async def _async_native_tap(
        self, x: float, y: float, *, viewport: tuple[int, int], count: int, hold_s: float
    ) -> dict[str, Any]:
        hid = await self._async_ensure_hid()
        try:
            res: dict[str, Any] = {}
            for _ in range(max(1, count)):
                res = await hid.tap_point(
                    x, y, viewport=(float(viewport[0]), float(viewport[1])), hold_s=max(0.03, hold_s)
                )
            return res
        except BaseException:
            await self._async_close_hid()
            raise

    async def _async_native_drag(
        self, x: float, y: float, ex: float, ey: float, *, viewport: tuple[int, int], duration_s: float
    ) -> dict[str, Any]:
        hid = await self._async_ensure_hid()
        try:
            return await hid.drag_points(
                x, y, ex, ey, viewport=(float(viewport[0]), float(viewport[1])), steps=16, duration_s=duration_s
            )
        except BaseException:
            await self._async_close_hid()
            raise

    async def _async_native_type(self, text: str) -> dict[str, Any]:
        hid = await self._async_ensure_hid()
        try:
            return await hid.type_ascii(text)
        except BaseException:
            await self._async_close_hid()
            raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._teardown_xctest_only()
            lt, self._loop_thread = self._loop_thread, None
            if lt is not None:
                with suppress(Exception):
                    lt.run(self._async_teardown_tunnel(), timeout=15.0)
                with suppress(Exception):
                    lt.stop()
            wan, self._wan_ctx = self._wan_ctx, None
            if wan is not None:
                with suppress(Exception):
                    wan.__exit__(None, None, None)
            home, self._pmd3_home_ctx = self._pmd3_home_ctx, None
            if home is not None:
                with suppress(Exception):
                    home.__exit__(None, None, None)
            with suppress(Exception):
                self._store.__exit__(None, None, None)
