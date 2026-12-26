"""Clean-room loopback client and launcher for the persistent iOS XCTest runner.

Enables:
- Cross-process accessibility traversal of iOS remote XPC sheets (`UIDocumentPickerViewController`,
  `PHPickerViewController`, `com.apple.DocumentsApp`, `com.apple.DocumentManagerUICore`) on both
  iPhone and iPad Simulators AND physical iOS devices.
- Direct XCTest interaction & screenshots on physical iOS devices (iOS 17+) without Appium.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

from contract import CommandError
from ios_axe import frame, source_tree


MAX_XCTEST_RESPONSE = 12 * 1024 * 1024


def _aspect_close(vp, image_size, tol=0.06) -> bool:
    if not vp or not image_size:
        return False
    vw, vh = vp
    iw, ih = image_size
    if vw <= 0 or vh <= 0 or iw <= 0 or ih <= 0:
        return False
    r1 = vw / vh
    r2 = iw / ih
    return abs(r1 - r2) / max(r1, r2) <= tol


def _extract_root_viewport(roots) -> tuple[int, int] | None:
    """Derive viewport dimensions from target Application/Window frames in the XCTest coordinate system."""
    if not isinstance(roots, list) or not roots:
        return None

    def _valid_origin_zero(node):
        box = frame(node)
        if box is None:
            return None
        x, y, w, h = box
        if abs(x) <= 1 and abs(y) <= 1 and w > 0 and h > 0:
            return (w, h)
        return None

    # 1. Non-remote target application root (or its direct full-screen Window child) anchored at (0, 0).
    best_non_remote = None
    for root in roots:
        if not isinstance(root, dict) or root.get("is_remote_host") or root.get("is_remote"):
            continue
        sz = _valid_origin_zero(root)
        if sz is None and isinstance(root.get("children"), list):
            for child in root["children"]:
                if isinstance(child, dict) and str(child.get("role") or child.get("type") or "") == "Window":
                    sz = _valid_origin_zero(child)
                    if sz is not None:
                        break
        if sz is not None and (best_non_remote is None or sz[0] * sz[1] > best_non_remote[0] * best_non_remote[1]):
            best_non_remote = sz
    if best_non_remote is not None:
        return best_non_remote

    # 2. Any full-screen root anchored at (0, 0) (largest area wins).
    best_any = None
    for root in roots:
        if not isinstance(root, dict):
            continue
        sz = _valid_origin_zero(root)
        if sz is not None and (best_any is None or sz[0] * sz[1] > best_any[0] * best_any[1]):
            best_any = sz
    if best_any is not None:
        return best_any

    # 3. Fallback: non-remote root extent when anchored away from (0, 0) (e.g. Slide Over / Split View).
    best_ext = None
    for root in roots:
        if not isinstance(root, dict) or root.get("is_remote_host") or root.get("is_remote"):
            continue
        box = frame(root)
        if box is not None and box[0] >= 0 and box[1] >= 0:
            ext = (box[0] + box[2], box[1] + box[3])
            if best_ext is None or ext[0] * ext[1] > best_ext[0] * best_ext[1]:
                best_ext = ext
    return best_ext


def _resolve_xctest_viewport(raw: dict | None, *, fallback_viewport=None, image_size=None) -> tuple[int, int] | None:
    """Resolve the true point viewport from XCTest roots/metadata, validated against framebuffer aspect ratio."""
    raw = raw if isinstance(raw, dict) else {}
    root_vp = _extract_root_viewport(raw.get("roots"))
    rv = raw.get("viewport")
    reported_vp = None
    if isinstance(rv, dict):
        rw, rh = rv.get("width"), rv.get("height")
        if type(rw) in (int, float) and type(rh) in (int, float) and rw > 0 and rh > 0:
            reported_vp = (round(rw), round(rh))

    if image_size:
        for candidate in (root_vp, reported_vp, fallback_viewport):
            if candidate and _aspect_close(candidate, image_size):
                return candidate
        if root_vp:
            return root_vp
        return image_size

    if root_vp:
        return root_vp
    if fallback_viewport:
        return fallback_viewport
    return reported_vp


def _allocate_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_PRIVATE_RUNNER_NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
)))


def _allowed_runner_host(host, allow_private_network):
    if host in ("127.0.0.1", "::1", "localhost"):
        return True
    if allow_private_network is not True or not host or "%" in host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in _PRIVATE_RUNNER_NETWORKS)


class XCTestClient:
    """Persistent HTTP/1.1 keep-alive client for a local runner or explicitly enabled private IP endpoint."""

    def __init__(
        self,
        endpoint: str,
        *,
        token: str = "",
        allow_private_network: bool | None = None,
        keep_alive: bool = True,
    ):
        if allow_private_network is None:
            allow_private_network = os.environ.get("UI_TEST_IOS_XCTEST_ALLOW_PRIVATE_NETWORK") == "1"
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "http"
            or not _allowed_runner_host(parsed.hostname, allow_private_network)
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or parsed.port is None
            or not 1024 <= parsed.port <= 65535
        ):
            raise ValueError("ios-xctest-url must be an allowed HTTP host with an explicit port (loopback by default).")
        self.host = parsed.hostname
        self.port = parsed.port
        self.token = token
        self.keep_alive = bool(keep_alive)
        self.last_viewport = None
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._conn_timeout: float | None = None
        self._conn_last_used: float = 0.0
        self.keep_alive_idle_s: float = 45.0
        self.reused_connections = 0
        self.opened_connections = 0

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        conn = self._conn
        self._conn = None
        self._conn_timeout = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def __enter__(self) -> "XCTestClient":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def _ensure_conn_locked(self, timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        if (
            self.keep_alive
            and self._conn is not None
            and self._conn.sock is not None
            and (time.monotonic() - self._conn_last_used) < self.keep_alive_idle_s
        ):
            if self._conn_timeout != timeout:
                try:
                    self._conn.sock.settimeout(timeout)
                    self._conn.timeout = timeout
                    self._conn_timeout = timeout
                except OSError:
                    self._close_locked()
            if self._conn is not None:
                self.reused_connections += 1
                return self._conn, True
        self._close_locked()
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        conn.connect()
        try:
            if conn.sock is not None:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.opened_connections += 1
        if self.keep_alive:
            self._conn = conn
            self._conn_timeout = timeout
            self._conn_last_used = time.monotonic()
        return conn, False

    def _request(self, method: str, path: str, payload: dict | None = None, *, timeout: float = 15.0):
        headers = {"Connection": "keep-alive" if self.keep_alive else "close"}
        if self.token:
            headers["X-UITA-Token"] = self.token
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        # Only idempotent GET requests may transparently reconnect & retry on a stale keep-alive EOF.
        # Mutating POST requests (/tap, /drag, /type, /button, /orientation) NEVER blindly retry after send.
        is_idempotent = method.upper() == "GET"
        max_attempts = 2 if (self.keep_alive and is_idempotent) else 1

        with self._lock:
            for attempt in range(max_attempts):
                conn: http.client.HTTPConnection | None = None
                was_reused = False
                try:
                    conn, was_reused = self._ensure_conn_locked(timeout)
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    declared_len_hdr = resp.getheader("Content-Length")
                    declared_len: int | None = None
                    if declared_len_hdr is not None:
                        try:
                            declared_len = int(declared_len_hdr.strip())
                        except ValueError:
                            if conn is self._conn:
                                self._close_locked()
                            else:
                                conn.close()
                            raise RuntimeError("XCTest runner returned invalid Content-Length header.")
                        if declared_len < 0 or declared_len > MAX_XCTEST_RESPONSE:
                            if conn is self._conn:
                                self._close_locked()
                            else:
                                conn.close()
                            raise RuntimeError("XCTest runner response exceeded the size limit.")
                    raw = resp.read(MAX_XCTEST_RESPONSE + 1)
                    if len(raw) > MAX_XCTEST_RESPONSE:
                        if conn is self._conn:
                            self._close_locked()
                        else:
                            conn.close()
                        raise RuntimeError("XCTest runner response exceeded the size limit.")
                    if declared_len is not None and len(raw) != declared_len:
                        if conn is self._conn:
                            self._close_locked()
                        else:
                            conn.close()
                        raise RuntimeError(
                            f"XCTest runner returned truncated response ({len(raw)} of {declared_len} bytes)."
                        )
                    resp_conn_hdr = (resp.getheader("Connection") or "").lower()
                    if not self.keep_alive or "close" in resp_conn_hdr or resp.will_close or resp.status >= 300:
                        if conn is self._conn:
                            self._close_locked()
                        else:
                            conn.close()
                    elif conn is self._conn:
                        self._conn_last_used = time.monotonic()
                    if resp.status >= 300:
                        raise RuntimeError(f"XCTest runner returned HTTP {resp.status}")
                    return resp.getheader("Content-Type", ""), raw
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    BrokenPipeError,
                    ConnectionResetError,
                ) as exc:
                    if conn is self._conn:
                        self._close_locked()
                    elif conn is not None:
                        try:
                            conn.close()
                        except OSError:
                            pass
                    if was_reused and attempt + 1 < max_attempts:
                        continue
                    raise RuntimeError(f"XCTest runner request failed: {exc}") from None
                except (OSError, http.client.HTTPException) as exc:
                    if conn is self._conn:
                        self._close_locked()
                    elif conn is not None:
                        try:
                            conn.close()
                        except OSError:
                            pass
                    raise RuntimeError(f"XCTest runner request failed: {exc}") from None
        raise RuntimeError("XCTest runner request failed unexpectedly.")

    def health(self, timeout: float = 3.0) -> dict:
        _, raw = self._request("GET", "/health", timeout=timeout)
        return json.loads(raw.decode("utf-8"))

    def snapshot_raw(self, *, bundle_id: str = "", include_remote: bool = True, max_depth: int = 48,
                     extra_bundles: list[str] | None = None, budget_ms: int | None = None,
                     timeout: float = 10.0) -> dict:
        from urllib.parse import quote
        q = f"/snapshot?include_remote={'1' if include_remote else '0'}&max_depth={int(max_depth)}"
        if bundle_id:
            q += f"&bundle_id={quote(bundle_id)}"
        if extra_bundles:
            cleaned = [b.strip() for b in extra_bundles if b and b.strip()][:24]
            if cleaned:
                q += f"&extra_bundles={quote(','.join(cleaned))}"
        if budget_ms is not None:
            q += f"&budget_ms={max(500, min(6000, int(budget_ms)))}"
        t0 = time.monotonic()
        _, raw = self._request("GET", q, timeout=timeout)
        rt_ms = round((time.monotonic() - t0) * 1000, 2)
        data = json.loads(raw.decode("utf-8"))
        data["_host_roundtrip_ms"] = rt_ms
        return data

    def snapshot(self, viewport, *, bundle_id: str = "", limit: int = 2500, include_hidden: bool = True,
                 include_remote: bool = True, max_depth: int = 48,
                 extra_bundles: list[str] | None = None, window_filter: str | None = None,
                 budget_ms: int | None = None, timeout: float = 10.0) -> dict:
        t0 = time.monotonic()
        raw = self.snapshot_raw(
            bundle_id=bundle_id, include_remote=include_remote, max_depth=max_depth,
            extra_bundles=extra_bundles, budget_ms=budget_ms, timeout=timeout,
        )
        roots = raw.get("roots") or []
        vp = _resolve_xctest_viewport(raw, fallback_viewport=viewport)
        self.last_viewport = vp
        t_norm0 = time.monotonic()
        tree = source_tree(roots, vp, limit=limit, include_hidden=include_hidden, window_filter=window_filter)
        t_done = time.monotonic()
        tree["performance"] = {
            "engine": "ios_xctest",
            "extract_ms": float(raw.get("extract_ms", 0)),
            "normalize_ms": round((t_done - t_norm0) * 1000, 2),
            "total_ms": round((t_done - t0) * 1000, 2),
            "cache_hit": False,
            "probed_bundles": raw.get("probed_bundles") or [],
            "probed_diagnostics": raw.get("probed_diagnostics") or {},
        }
        return tree

    def tap(self, x: float, y: float, *, duration: float = 0.0, count: int = 1,
            bundle_id: str = "", target: dict | None = None) -> dict:
        payload: dict = {"x": x, "y": y, "duration": duration, "count": count}
        if bundle_id:
            payload["bundle_id"] = bundle_id
        if isinstance(target, dict) and target:
            payload["target"] = target
        _, raw = self._request("POST", "/tap", payload)
        return json.loads(raw.decode("utf-8"))

    def drag(self, x: float, y: float, end_x: float, end_y: float, *, hold: float = 0.05) -> dict:
        _, raw = self._request("POST", "/drag", {"x": x, "y": y, "end_x": end_x, "end_y": end_y, "hold": hold})
        return json.loads(raw.decode("utf-8"))

    def type_text(self, text: str, *, bundle_id: str = "") -> dict:
        _, raw = self._request("POST", "/type", {"text": text, "bundle_id": bundle_id})
        return json.loads(raw.decode("utf-8"))

    def button(self, name: str) -> dict:
        _, raw = self._request("POST", "/button", {"name": name})
        return json.loads(raw.decode("utf-8"))

    def orientation(self, orientation: str) -> dict:
        _, raw = self._request("POST", "/orientation", {"orientation": orientation})
        return json.loads(raw.decode("utf-8"))

    def screenshot(self, *, fmt: str = "png", quality: int = 80, scale: float = 1.0) -> bytes:
        fmt_clean = (fmt or "png").strip().lower()
        if fmt_clean not in ("png", "jpeg", "jpg"):
            raise ValueError(f"Unsupported screenshot format: {fmt!r}")
        scale_val = max(0.25, min(1.0, float(scale)))
        q_val = max(20, min(98, int(quality)))
        path = "/screenshot"
        if fmt_clean != "png" or scale_val < 0.99:
            path = f"/screenshot?format={fmt_clean}&quality={q_val}&scale={scale_val:.2f}"
        _, raw = self._request("GET", path, timeout=15.0)
        return raw

    def shutdown(self):
        try:
            self._request("POST", "/shutdown", {}, timeout=2.0)
        except (OSError, RuntimeError):
            pass
        finally:
            self.close()


class XCTestRunnerProcess:
    """Builds and runs `UitaXCTestRunner.xcodeproj` for an iOS Simulator or physical device."""

    def __init__(self, udid: str, *, is_physical: bool = False, bundle_id: str = "", derived_data: Path | None = None):
        self.udid = udid
        self.is_physical = is_physical
        self.bundle_id = bundle_id
        self.port = _allocate_port()
        self.token = secrets.token_hex(16)
        self._tmp_dd = None
        if derived_data is None:
            self._tmp_dd = tempfile.TemporaryDirectory(prefix="uita-xctest-dd-")
            self.derived_data = Path(self._tmp_dd.name)
        else:
            self.derived_data = Path(derived_data)
        self.proc = None
        self._log_file = None
        self.client = XCTestClient(f"http://127.0.0.1:{self.port}", token=self.token)

    def start(self, *, build_timeout: int = 180, ready_timeout: int = 120, xctestrun_path: str | None = None) -> XCTestClient:
        destination = f"id={self.udid}"
        if xctestrun_path and Path(xctestrun_path).is_file():
            xctestrun_file = Path(xctestrun_path)
        else:
            proj = Path(__file__).resolve().parent / "ios_xctest" / "UitaXCTestRunner.xcodeproj"
            if not proj.is_dir():
                raise RuntimeError("ios_xctest/UitaXCTestRunner.xcodeproj is missing")
            build_cmd = [
                "xcodebuild", "build-for-testing",
                "-project", str(proj),
                "-scheme", "UitaRunnerUITests",
                "-configuration", "Release",
                "-destination", destination,
                "-derivedDataPath", str(self.derived_data),
                "ONLY_ACTIVE_ARCH=YES",
            ]
            if not self.is_physical:
                build_cmd.extend(["CODE_SIGNING_ALLOWED=NO", "CODE_SIGNING_REQUIRED=NO"])
            else:
                team = os.environ.get("UI_TEST_IOS_DEVELOPMENT_TEAM") or os.environ.get("DEVELOPMENT_TEAM") or ""
                if team:
                    build_cmd.append(f"DEVELOPMENT_TEAM={team}")
                build_cmd.append("-allowProvisioningUpdates")

            build_res = subprocess.run(build_cmd, capture_output=True, text=True, timeout=build_timeout)
            if build_res.returncode != 0:
                tail = (build_res.stderr or build_res.stdout or "")[-600:]
                raise RuntimeError(f"xcodebuild build-for-testing failed (rc={build_res.returncode}): {tail}")

            xctestruns = sorted(self.derived_data.glob("Build/Products/*.xctestrun"))
            if not xctestruns:
                raise RuntimeError("xcodebuild did not produce an .xctestrun file")
            xctestrun_file = xctestruns[-1]

        env = {
            **os.environ,
            "TEST_RUNNER_UITA_XCTEST_PORT": str(self.port),
            "TEST_RUNNER_UITA_XCTEST_TOKEN": self.token,
            "TEST_RUNNER_UITA_TARGET_BUNDLE_ID": self.bundle_id,
        }
        run_cmd = [
            "xcodebuild", "test-without-building",
            "-xctestrun", str(xctestrun_file),
            "-destination", destination,
            "-only-testing:UitaRunnerUITests/UitaXCTestRunner/testServeForever",
        ]
        self._log_file = tempfile.TemporaryFile(mode="w+b")
        try:
            self.proc = subprocess.Popen(run_cmd, env=env, stdout=self._log_file, stderr=subprocess.STDOUT)
        except Exception:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None
            raise

        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                out = ""
                try:
                    self._log_file.flush()
                    self._log_file.seek(0)
                    out = (self._log_file.read() or b"").decode("utf-8", errors="replace")[-600:]
                except OSError:
                    pass
                self.close()
                raise RuntimeError(f"XCTest runner exited prematurely (rc={self.proc.returncode}): {out}")
            try:
                if self.client.health(timeout=1.5).get("ok"):
                    return self.client
            except (OSError, RuntimeError, ValueError):
                time.sleep(0.35)
        self.close()
        raise RuntimeError(f"XCTest runner did not become ready on port {self.port} within {ready_timeout}s")

    def close(self):
        try:
            self.client.shutdown()
        except (OSError, RuntimeError):
            pass
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=4)
            except (OSError, subprocess.SubprocessError):
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=1)
                except (OSError, subprocess.SubprocessError):
                    pass
        if self._log_file is not None:
            try:
                self._log_file.close()
            except OSError:
                pass
            self._log_file = None
        if self._tmp_dd is not None:
            try:
                self._tmp_dd.cleanup()
            except OSError:
                pass
            self._tmp_dd = None


def looks_like_remote_ios_sheet(tree: dict) -> bool:
    """Detect whether an AXe tree contains a cross-process iOS sheet/picker/share/camera surface."""
    nodes = tree.get("nodes") or []
    if not nodes:
        return True
    has_browse_tab = False
    has_recents_tab = False
    has_dismiss_popup = False
    has_cancel = False
    has_remote_marker = False
    has_file_cells = False
    has_photo_tabs = False
    has_share_chrome = False
    has_camera_chrome = False
    remote_owner_tokens = (
        "documentsapp", "documentmanager", "fileproviderui", "mobileslideshow",
        "photos", "sharingviewservice", "shareui", "sharesheet",
        "camera", "viewservice", "uiservice", "springboard",
    )
    for n in nodes:
        lbl = (n.get("label") or n.get("name") or "").strip().lower()
        role = n.get("role") or ""
        native = n.get("native") or {}
        if native.get("is_remote") or "remote" in str(n.get("native_role") or "").lower():
            has_remote_marker = True
        if role in ("tab", "button") and lbl == "browse":
            has_browse_tab = True
        if role in ("tab", "button") and lbl == "recents":
            has_recents_tab = True
        if role in ("tab", "button") and lbl in ("photos", "albums", "collections"):
            has_photo_tabs = True
        if lbl in ("airdrop", "save to files", "add to reading list"):
            has_share_chrome = True
        if "would like to access the camera" in lbl or lbl in ("take photo", "use photo", "retake", "shutter"):
            has_camera_chrome = True
        if lbl == "dismiss popup":
            has_dismiss_popup = True
        if lbl == "cancel":
            has_cancel = True
        owner_low = str(n.get("owner_app") or "").lower()
        if any(tok in owner_low for tok in remote_owner_tokens):
            has_remote_marker = True
        if role in ("listitem", "button", "text") and ("." in lbl and any(lbl.endswith(ext) for ext in (".txt", ".pdf", ".png", ".jpg", ".json", ".csv"))):
            has_file_cells = True
    # Classic UIDocumentPickerViewController signature on iPhone (Browse/Recents tabs) or iPad (dismiss popup + Cancel)
    if (has_browse_tab and has_recents_tab and not has_file_cells) or (has_remote_marker and not has_file_cells):
        return True
    if has_dismiss_popup and has_cancel and not has_file_cells:
        return True
    if (has_photo_tabs and has_cancel) or has_share_chrome or has_camera_chrome:
        return True
    return False


def live_scale(capture_size, max_edge):
    """Runner screenshot scale that yields about `max_edge` pixels on the long side (the runner allows 0.25-1)."""
    if not capture_size or max(capture_size) <= 0:
        return 0.5
    return max(0.25, min(1.0, max_edge / max(capture_size)))


def xctest_window_command(client, command: str, viewport, *, bundle_id: str = "", default_pid: int | None = None):
    """Handle `ui.windows`, `ui.active_window`, and `ui.active_application` via `XCTestClient.snapshot`."""
    tree = client.snapshot(
        viewport,
        bundle_id=bundle_id,
        include_remote=True,
        max_depth=16,
    )
    wins = list(tree.get("windows") or [])
    last_vp = getattr(client, "last_viewport", None)
    if command == "ui.windows":
        return {"windows": wins}, last_vp
    if command == "ui.active_window":
        active = next((w for w in reversed(wins) if w.get("active")), wins[-1] if wins else None)
        return {"window": active}, last_vp
    active = (
        next((w for w in reversed(wins) if w.get("active") and w.get("owner_app")), None)
        or next((w for w in reversed(wins) if w.get("owner_app")), None)
    )
    owner_app = active["owner_app"] if active else (bundle_id or "")
    pid = active.get("pid") if active else None
    if pid is None and default_pid is not None and owner_app and owner_app == bundle_id:
        pid = default_pid
    return {
        "owner_app": owner_app,
        "pid": pid,
        "window_id": active.get("id") if active else None,
    }, last_vp


class IosXCTestDriver:
    """Standalone iOS driver backed by `UitaXCTestRunner` (supports physical iOS devices & Simulators)."""

    supports_semantic_click_target = True

    def __init__(self, endpoint: str, mobile, *, token: str = "", allow_private_network: bool | None = None):
        self.client = XCTestClient(endpoint, token=token, allow_private_network=allow_private_network)
        self.mobile = mobile
        self.viewport = None
        self.capture_size = None
        self.active_bundle_id = next(iter(sorted(mobile.app_ids)), "") if getattr(mobile, "app_ids", None) else ""

    def capabilities(self):
        return set(self.mobile.capabilities()) | {
            "tree.snapshot", "pointer.click", "pointer.double_tap", "pointer.long_press",
            "pointer.drag", "pointer.swipe", "text.insert", "device.info", "device.orientation",
            "ui.windows", "ui.active_window", "ui.active_application",
            "alert.present", "alert.accept", "alert.deny", "alert.dismiss",
        }

    def capture(self):
        from io import BytesIO
        from PIL import Image

        if getattr(self.mobile, "is_physical_ios", False):
            try:
                from physical_devices import ios_physical_screenshot
                raw = ios_physical_screenshot(self.mobile.device)
            except (OSError, RuntimeError):
                raw = self.client.screenshot()
        else:
            raw = self.client.screenshot()
        if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
            png_dims = struct.unpack(">II", raw[16:24])
            if self.viewport is not None and png_dims == self.viewport and png_dims == self.capture_size:
                return raw
        with Image.open(BytesIO(raw)) as img:
            if self.viewport is None or img.size != self.capture_size:
                snap = self.client.snapshot_raw(
                    bundle_id=self.active_bundle_id,
                    include_remote=not bool(self.active_bundle_id),
                    max_depth=4,
                )
                self.viewport = _resolve_xctest_viewport(
                    snap, fallback_viewport=self.viewport, image_size=img.size,
                )
                self.capture_size = img.size
            if img.size == self.viewport and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                return raw
            if img.size != self.viewport:
                resampling = getattr(Image.Resampling, "BILINEAR", Image.Resampling.LANCZOS)
                img = img.resize(self.viewport, resampling)
            out = BytesIO()
            try:
                img.save(out, "PNG", compress_level=1)
            except TypeError:
                img.save(out, "PNG")
            return out.getvalue()

    # The runner serves one request at a time, so frames share the session lock with automation.
    live_policy = {"exclusive": True, "min_interval": 0.25, "duty": 0.3}

    def live_capture(self, max_edge):
        """A JPEG scaled by the runner, for live view."""
        if getattr(self.mobile, "is_physical_ios", False):
            raise NotImplementedError("Physical devices use the standard capture path.")
        return self.client.screenshot(fmt="jpeg", quality=70, scale=live_scale(self.capture_size, max_edge))

    def pointer(self, kind, points, duration):
        x, y = points[0]
        if kind == "click":
            return self.execute("pointer.click", {"x": x, "y": y})
        ex, ey = points[1]
        return self.execute("pointer.drag", {"x": x, "y": y, "end_x": ex, "end_y": ey,
                                             "duration_ms": round(duration * 1000)})

    def type_text(self, text):
        return self.execute("text.insert", {"text": text})

    def execute(self, command, params):
        if command == "tree.snapshot":
            tree = self.client.snapshot(
                self.viewport,
                bundle_id=self.active_bundle_id,
                limit=params.get("limit", 2500),
                include_hidden=params.get("include_hidden", True),
                include_remote=True,
                max_depth=params.get("max_depth", 48),
            )
            if self.client.last_viewport:
                self.viewport = self.client.last_viewport
            return tree
        if command == "pointer.click":
            hold_s = params.get("hold_ms", 0) / 1000.0
            target = params.get("_target") if isinstance(params.get("_target"), dict) else None
            target_bundle = (target.get("owner_app") if target else None) or self.active_bundle_id
            return self.client.tap(
                params["x"],
                params["y"],
                duration=hold_s,
                count=params.get("count", 1),
                bundle_id=target_bundle,
                target=target,
            )
        if command == "pointer.double_tap":
            return self.client.tap(params["x"], params["y"], count=2, bundle_id=self.active_bundle_id)
        if command == "pointer.long_press":
            return self.client.tap(
                params["x"],
                params["y"],
                duration=max(0.2, params.get("duration_ms", 800) / 1000.0),
                bundle_id=self.active_bundle_id,
            )
        if command in ("pointer.drag", "pointer.swipe"):
            hold_s = max(0.05, params.get("hold_ms", 50) / 1000.0)
            return self.client.drag(params["x"], params["y"], params["end_x"], params["end_y"], hold=hold_s)
        if command == "text.insert":
            return self.client.type_text(params["text"], bundle_id=self.active_bundle_id)
        if command == "device.orientation":
            res = self.client.orientation(params["orientation"])
            self.capture_size = None
            return res
        if command == "device.info":
            from physical_devices import check_usbmuxd_available, ios_signing_readiness, probe_ios_physical_device
            is_phys = getattr(self.mobile, "is_physical_ios", False)
            details = probe_ios_physical_device(self.mobile.device) if is_phys else {}
            vp = self.viewport or (0, 0)
            return {
                "platform": "ios",
                "model": details.get("model") or ("iOS Physical Device" if is_phys else "iOS Simulator"),
                "device_id": self.mobile.device,
                "os_version": details.get("os_version", ""),
                "api_level": None,
                "form_factor_hardware": "physical" if is_phys else "simulator",
                "transport": "usb" if (is_phys and check_usbmuxd_available()) else ("wireless" if is_phys else "simulator"),
                "viewport": {"width": vp[0], "height": vp[1]},
                "driver": {"name": "ios_xctest", "version": "4.1"},
                "readiness": details if is_phys else {"ready_for_build": True},
                "signing": ios_signing_readiness() if is_phys else None,
                "capabilities": sorted(self.capabilities()),
            }
        if command in ("ui.windows", "ui.active_window", "ui.active_application"):
            result, last_vp = xctest_window_command(
                self.client, command, self.viewport, bundle_id=self.active_bundle_id,
            )
            if last_vp:
                self.viewport = last_vp
            return result
        if command in ("app.launch", "app.restart", "app.foreground", "app.resume"):
            if params.get("id"):
                self.active_bundle_id = params["id"]
        return self.mobile.execute(command, params)

    def close(self):
        try:
            self.client.close()
        finally:
            self.mobile.close()

