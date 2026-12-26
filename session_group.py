#!/usr/bin/env python3
"""Start, lease, and hold multiple (2-6) independent UI test sessions in one job (#86).

Provides:
- `validate_group_roster(specs)` — validates 2-6 named seats, explicit device IDs,
  distinct `(target, device)` claims (rejecting duplicates before spawning any child),
  and distinct bearer digests / runner-private token files.
- `SessionGroupManager` — spawns each seat as an independent `session.py` controller
  in its own `0o700` runner-private directory with independent hold heartbeats,
  writes a `0o600` runner-private manifest consumable directly by `SessionGroup.open()`
  and `ui.py --sessions`, unwinds earlier seats cleanly on partial startup failure or
  SIGTERM/SIGINT cancellation, and allows closing individual seats while remaining
  seats continue serving.
- CLI entry points (`start`, `hold`, `run`) used by `group/action.yml` and consumer workflows.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from lease import HoldLease


MIN_GROUP_SEATS = 2
MAX_GROUP_SEATS = 6
# Match workflow.NAME so every seat name works seamlessly with SessionGroup.open() and ui.py --sessions.
SEAT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ALLOWED_TARGETS = frozenset(("linux", "windows", "macos", "android", "ios"))
ALLOWED_TRANSPORTS = frozenset(("local", "private"))

_ENV_FORWARD_KEYS = {
    "ios_backend": "UI_TEST_IOS_BACKEND",
    "ios_x86sim_path": "UI_TEST_IOS_X86SIM",
    "ios_axe_path": "UI_TEST_IOS_AXE",
    "ios_xctest_url": "UI_TEST_IOS_XCTEST_URL",
    "ios_xctest_run": "UI_TEST_IOS_XCTEST_RUN",
    "remote_ios_host": "UI_TEST_REMOTE_IOS_HOST",
    "ios_target_app": "UI_TEST_IOS_TARGET_APP",
    "ios_pairing_bundle_env": "UI_TEST_IOS_PAIRING_BUNDLE_ENV",
    "ios_auto_launch": "UI_TEST_IOS_AUTO_LAUNCH",
    "ios_runner_ipa": "UI_TEST_IOS_RUNNER_IPA",
    "ios_runner_host_ipa": "UI_TEST_IOS_RUNNER_HOST_IPA",
    "ios_xctest_in_tunnel": "UI_TEST_IOS_XCTEST_IN_TUNNEL",
    "ios_wan_tuning": "UI_TEST_IOS_WAN_TUNING",
    "ios_reuse_runner": "UI_TEST_IOS_REUSE_RUNNER",
    "android_a11y_daemon": "UI_TEST_ANDROID_A11Y_DAEMON",
    "dismiss_accessibility_prompt": "UI_TEST_DISMISS_ACCESSIBILITY_PROMPT",
    "remote_android_endpoint": "UI_TEST_REMOTE_ANDROID_ENDPOINT",
    "app_ids": "UI_TEST_APP_IDS",
    "app_installs": "UI_TEST_APP_INSTALLS",
    "app_environment": "UI_TEST_APP_ENVIRONMENT",
    "deeplink_schemes": "UI_TEST_DEEPLINK_SCHEMES",
    "launch": "UI_TEST_LAUNCH",
    "ready": "UI_TEST_READY",
    "private_address": "UI_TEST_PRIVATE_ADDRESS",
    "origin_port": "UI_TEST_ORIGIN_PORT",
    "display_size": "UI_TEST_DISPLAY_SIZE",
    "device_isolation": "UI_TEST_DEVICE_ISOLATION",
    "agent_id": "UI_TEST_AGENT_ID",
    "live_view": "UI_TEST_LIVE_VIEW",
    "live_max_viewers": "UI_TEST_LIVE_MAX_VIEWERS",
    "live_cpu_percent": "UI_TEST_LIVE_CPU_PERCENT",
}


def _write_private_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    fh = None
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        fh.write(text)
        fh.flush()
        fh.close()
        fh = None
        with suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if fh is not None:
            with suppress(OSError):
                fh.close()
        elif fd >= 0:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    with suppress(OSError):
        os.chmod(path, 0o600)


def validate_group_roster(
    raw_specs: Any,
    *,
    default_transport: str = "local",
    default_duration_minutes: int = 15,
    default_startup_timeout_s: int = 180,
) -> list[dict[str, Any]]:
    """Validate a 2-6 device roster and reject duplicate seat names or device claims."""
    if not isinstance(raw_specs, list):
        raise ValueError("devices must be a JSON array of 2 to 6 device specifications.")
    if not (MIN_GROUP_SEATS <= len(raw_specs) <= MAX_GROUP_SEATS):
        raise ValueError(
            f"Session groups require between {MIN_GROUP_SEATS} and {MAX_GROUP_SEATS} devices (got {len(raw_specs)})."
        )

    seen_names: set[str] = set()
    seen_claims: set[tuple[str, str]] = set()
    seen_digests: set[str] = set()
    normalized: list[dict[str, Any]] = []

    for idx, item in enumerate(raw_specs):
        if not isinstance(item, dict):
            raise ValueError(f"devices[{idx}] must be a JSON object.")
        name = str(item.get("name") or "").strip()
        if not SEAT_NAME_RE.fullmatch(name):
            raise ValueError(f"devices[{idx}].name {name!r} must match {SEAT_NAME_RE.pattern}.")
        if name in seen_names:
            raise ValueError(f"Duplicate session name in group roster: {name!r}.")
        seen_names.add(name)

        target = str(item.get("target") or "").strip().lower()
        if target not in ALLOWED_TARGETS:
            raise ValueError(f"devices[{idx}].target must be one of {sorted(ALLOWED_TARGETS)} (got {target!r}).")

        device_id = str(item.get("device") or "").strip()
        if not device_id:
            raise ValueError(
                f"devices[{idx}] ({name!r}) must declare an explicit non-empty 'device' identifier."
            )
        claim = (target, device_id)
        if claim in seen_claims:
            raise ValueError(
                f"Duplicate device claim rejected: target={target!r}, device={device_id!r} appears more than once."
            )
        seen_claims.add(claim)

        transport = str(item.get("transport") or default_transport or "local").strip().lower()
        if transport not in ALLOWED_TRANSPORTS:
            raise ValueError(
                f"devices[{idx}].transport must be 'local' or 'private' for same-job groups (got {transport!r})."
            )

        token_sha256 = str(item.get("token_sha256") or item.get("token-sha256") or "").strip().lower()
        token_file = str(item.get("token_file") or item.get("token-file") or "").strip()
        if token_sha256:
            if not SHA256_RE.fullmatch(token_sha256):
                raise ValueError(f"devices[{idx}].token_sha256 must be a 64-char lowercase SHA-256 hex digest.")
            if token_sha256 in seen_digests:
                raise ValueError(f"Duplicate bearer token_sha256 rejected for seat {name!r}; use distinct tokens per seat.")
            seen_digests.add(token_sha256)

        duration = int(item.get("duration_minutes") or item.get("duration-minutes") or default_duration_minutes)
        if not (1 <= duration <= 180):
            raise ValueError(f"devices[{idx}].duration_minutes must be between 1 and 180.")
        startup = int(item.get("startup_timeout_seconds") or item.get("startup-timeout-seconds") or default_startup_timeout_s)
        if not (1 <= startup <= 1800):
            raise ValueError(f"devices[{idx}].startup_timeout_seconds must be between 1 and 1800.")

        extra_env: dict[str, str] = {}
        for k, env_name in _ENV_FORWARD_KEYS.items():
            val = item.get(k)
            if val is None:
                val = item.get(k.replace("_", "-"))
            if val is not None:
                if isinstance(val, (dict, list)):
                    extra_env[env_name] = json.dumps(val)
                elif isinstance(val, bool):
                    extra_env[env_name] = "1" if val else "0"
                else:
                    extra_env[env_name] = str(val)
        raw_env = item.get("env")
        if isinstance(raw_env, dict):
            for ek, ev in raw_env.items():
                if not isinstance(ek, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ek):
                    raise ValueError(f"Invalid env variable name {ek!r} on seat {name!r}.")
                if ek in ("UI_TEST_TOKEN_SHA256", "UI_TEST_TARGET", "UI_TEST_DEVICE"):
                    raise ValueError(f"Seat {name!r} cannot override reserved variable {ek!r} via env.")
                extra_env[ek] = str(ev)

        normalized.append(
            {
                "name": name,
                "target": target,
                "device": device_id,
                "transport": transport,
                "token_sha256": token_sha256,
                "token_file": token_file,
                "duration_minutes": duration,
                "startup_timeout_seconds": startup,
                "extra_env": extra_env,
            }
        )
    return normalized


class _SeatHandle:
    def __init__(
        self,
        *,
        name: str,
        target: str,
        device: str,
        control_dir: Path,
        log_path: Path,
        token_file: Path | None,
        process: subprocess.Popen,
        duration_minutes: int,
    ) -> None:
        self.name = name
        self.target = target
        self.device = device
        self.control_dir = control_dir
        self.log_path = log_path
        self.token_file = token_file
        self.process = process
        self.duration_minutes = duration_minutes
        self.connection_path = control_dir / "connection.json"
        self.metadata: dict[str, Any] = {}
        self.started_at = time.monotonic()
        self.ready_at: float | None = None
        self.closed = False
        self.outcome: str | None = None


class SessionGroupManager:
    """Manages 2-6 concurrent independent `session.py` controllers with bounded teardown."""

    def __init__(
        self,
        roster: list[dict[str, Any]],
        *,
        work_root: Path,
        session_script: Path | None = None,
        manifest_path: Path | None = None,
        default_isolation: bool = True,
        stop_grace_s: float = 10.0,
    ) -> None:
        self.roster = list(roster)
        self.work_root = Path(work_root)
        self.work_root.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            os.chmod(self.work_root, 0o700)
        self.session_script = Path(session_script) if session_script else Path(__file__).with_name("session.py")
        self.manifest_path = Path(manifest_path) if manifest_path else (self.work_root / "sessions-manifest.json")
        self.default_isolation = bool(default_isolation)
        self.stop_grace_s = max(1.0, float(stop_grace_s))
        self.seats: list[_SeatHandle] = []
        self._stop_hb = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._cancelled = threading.Event()

    def _heartbeat_loop(self) -> None:
        while not self._stop_hb.is_set():
            for seat in list(self.seats):
                if seat.closed or seat.process.poll() is not None:
                    continue
                with suppress(OSError):
                    (seat.control_dir / HoldLease.heartbeat).touch()
            self._stop_hb.wait(2.0)

    def _stop_seat(self, seat: _SeatHandle, *, grace_s: float | None = None) -> None:
        wait_s = self.stop_grace_s if grace_s is None else max(0.5, float(grace_s))
        with suppress(OSError):
            (seat.control_dir / "stop").touch()
        if seat.process.poll() is None:
            try:
                seat.process.wait(timeout=wait_s)
            except subprocess.TimeoutExpired:
                self._terminate_process_group(seat.process)
                try:
                    seat.process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self._kill_process_group(seat.process)
                    with suppress(subprocess.TimeoutExpired):
                        seat.process.wait(timeout=3.0)
        seat.closed = True
        outcome_file = seat.control_dir / "outcome"
        if outcome_file.is_file():
            with suppress(OSError):
                seat.outcome = outcome_file.read_text(encoding="utf-8", errors="replace").strip()

    @staticmethod
    def _terminate_process_group(proc: subprocess.Popen) -> None:
        if os.name == "nt":
            with suppress(OSError):
                proc.terminate()
        else:
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGTERM)

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen) -> None:
        if os.name == "nt":
            with suppress(OSError):
                proc.kill()
        else:
            with suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)

    def start_all(self) -> dict[str, Any]:
        """Start all seats before entering group hold; unwinds every started seat on any failure."""
        self._hb_thread = threading.Thread(target=self._heartbeat_loop, name="uita-group-hb", daemon=True)
        self._hb_thread.start()
        try:
            for spec in self.roster:
                if self._cancelled.is_set():
                    raise InterruptedError("Session group startup cancelled.")
                seat_dir = self.work_root / f"seat-{spec['name']}"
                seat_dir.mkdir(mode=0o700, exist_ok=True)
                with suppress(OSError):
                    os.chmod(seat_dir, 0o700)

                token_file: Path | None = None
                digest = spec["token_sha256"]
                if not digest:
                    raw_token = secrets.token_hex(32)
                    digest = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
                    token_file = seat_dir / "token"
                    _write_private_file(token_file, raw_token + "\n")
                elif spec.get("token_file"):
                    token_file = Path(spec["token_file"])

                env = dict(os.environ)
                env.update(spec["extra_env"])
                env["UI_TEST_TARGET"] = spec["target"]
                env["UI_TEST_DEVICE"] = spec["device"]
                env["UI_TEST_TRANSPORT"] = spec["transport"]
                env["UI_TEST_TOKEN_SHA256"] = digest
                env["UI_TEST_DURATION"] = str(spec["duration_minutes"])
                env["UI_TEST_STARTUP_TIMEOUT"] = str(spec["startup_timeout_seconds"])
                env.setdefault("UI_TEST_DEVICE_ISOLATION", "1" if self.default_isolation else "0")
                env.setdefault("UI_TEST_AGENT_ID", f"group-{spec['name']}-{os.getpid()}")
                # Isolate per-seat step summary so child sessions never leak seat URLs into a
                # shared GITHUB_STEP_SUMMARY (or fail when GITHUB_STEP_SUMMARY is unset).
                env["GITHUB_STEP_SUMMARY"] = str(seat_dir / "summary.md")
                # Always force an ephemeral port (0) unless explicitly configured in this seat's
                # extra_env so an inherited parent UI_TEST_ORIGIN_PORT cannot cause seat collisions.
                env["UI_TEST_ORIGIN_PORT"] = str(spec["extra_env"].get("UI_TEST_ORIGIN_PORT") or "0")
                env["PYTHONUNBUFFERED"] = "1"

                # Touch initial hold heartbeat before spawn so HoldLease starts active immediately
                (seat_dir / HoldLease.heartbeat).touch()
                log_path = seat_dir / "session.log"
                popen_opts: dict[str, Any] = (
                    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                    if os.name == "nt"
                    else {"start_new_session": True}
                )
                with log_path.open("wb") as log_fh:
                    proc = subprocess.Popen(
                        [sys.executable, "-u", str(self.session_script), str(seat_dir)],
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        **popen_opts,
                    )
                seat = _SeatHandle(
                    name=spec["name"],
                    target=spec["target"],
                    device=spec["device"],
                    control_dir=seat_dir,
                    log_path=log_path,
                    token_file=token_file,
                    process=proc,
                    duration_minutes=spec["duration_minutes"],
                )
                self.seats.append(seat)

            # Wait concurrently across all seats so any early crash fails fast instead of waiting on earlier seats.
            pending = [
                (seat, seat.started_at + spec["startup_timeout_seconds"] + 60)
                for seat, spec in zip(self.seats, self.roster)
            ]
            while pending:
                if self._cancelled.is_set():
                    raise InterruptedError("Session group startup cancelled.")
                still_pending = []
                progressed = False
                now = time.monotonic()
                for seat, deadline in pending:
                    if seat.connection_path.is_file():
                        seat.metadata = self._read_connection(seat, deadline)
                        seat.ready_at = time.monotonic()
                        print(
                            f"UI_SESSION_READY seat={seat.name} session_id={seat.metadata.get('session_id')} "
                            "UI_SESSION_URL=<redacted>",
                            flush=True,
                        )
                        progressed = True
                        continue
                    rc = seat.process.poll()
                    if rc is not None:
                        raise RuntimeError(
                            f"Seat {seat.name!r} (device={seat.device!r}) exited early with status {rc}."
                        )
                    if now >= deadline:
                        raise RuntimeError(
                            f"Timed out waiting for seat {seat.name!r} (device={seat.device!r}) readiness."
                        )
                    still_pending.append((seat, deadline))
                pending = still_pending
                if pending and not progressed:
                    time.sleep(0.05)

            manifest = self._write_manifest()
            readiness = self.control_readiness_summary()
            print(f"UI_SESSION_GROUP_READY seats={len(self.seats)}", flush=True)
            return {
                "ok": True,
                "manifest_path": str(self.manifest_path),
                "manifest_keys": sorted(manifest.keys()),
                "control_readiness": readiness,
            }
        except BaseException:
            self.stop_all()
            raise

    @staticmethod
    def _read_connection(seat, deadline):
        """connection.json, retried while a writer that does not publish atomically is still writing it."""
        while True:
            try:
                return json.loads(seat.connection_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.15)

    def _write_manifest(self) -> dict[str, dict[str, str]]:
        """Write runner-private `0o600` manifest consumable by `SessionGroup.open()` and `ui.py --sessions`."""
        manifest: dict[str, dict[str, str]] = {}
        for seat in self.seats:
            entry: dict[str, str] = {"connection": str(seat.connection_path.resolve())}
            if seat.token_file is not None:
                entry["token_file"] = str(seat.token_file.resolve())
            manifest[seat.name] = entry
        _write_private_file(self.manifest_path, json.dumps(manifest, indent=2) + "\n")
        return manifest

    def control_readiness_summary(self) -> dict[str, Any]:
        """Sanitized control-plane readiness summary (never includes tokens or raw URLs)."""
        seats_out = []
        for seat in self.seats:
            seats_out.append(
                {
                    "name": seat.name,
                    "target": seat.target,
                    "device": seat.device,
                    "session_id": seat.metadata.get("session_id"),
                    "transport": seat.metadata.get("transport"),
                    "control_ready": seat.ready_at is not None,
                    "startup_ms": round(((seat.ready_at or time.monotonic()) - seat.started_at) * 1000.0, 1),
                    "closed": seat.closed or (seat.process.poll() is not None),
                    "outcome": seat.outcome,
                }
            )
        return {
            "scope": "control_plane",
            "seat_count": len(seats_out),
            "all_ready": all(s["control_ready"] for s in seats_out),
            "seats": seats_out,
        }

    def hold_until_all_closed(self, *, max_wait_s: float | None = None) -> dict[str, Any]:
        """Hold the group open until every seat closes cleanly or expires; single seat close keeps others live."""
        longest_min = max((s.duration_minutes for s in self.seats), default=15)
        deadline = time.monotonic() + (max_wait_s if max_wait_s is not None else longest_min * 60 + 60)
        try:
            while True:
                if self._cancelled.is_set():
                    raise InterruptedError("Session group hold cancelled.")
                live = 0
                for seat in self.seats:
                    if seat.closed:
                        continue
                    outcome_file = seat.control_dir / "outcome"
                    if outcome_file.is_file() or seat.process.poll() is not None:
                        self._stop_seat(seat, grace_s=3.0)
                        print(f"UI session closed seat={seat.name} outcome={seat.outcome or 'exited'}", flush=True)
                    else:
                        live += 1
                if live == 0:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("Session group exceeded maximum hold deadline.")
                time.sleep(0.25)
        finally:
            self.stop_all()

        failed = [s.name for s in self.seats if s.outcome not in (None, "success")]
        return {
            "ok": len(failed) == 0,
            "failed_seats": failed,
            "control_readiness": self.control_readiness_summary(),
        }

    def cancel(self) -> None:
        self._cancelled.set()

    def stop_all(self) -> None:
        """Bounded concurrent cleanup of all seats and heartbeat thread."""
        self._stop_hb.set()
        if self._hb_thread is not None and self._hb_thread.is_alive():
            self._hb_thread.join(timeout=3.0)
        # Touch all stop files first so seats drain concurrently within one shared grace window.
        active = [seat for seat in self.seats if not seat.closed or seat.process.poll() is None]
        for seat in active:
            with suppress(OSError):
                (seat.control_dir / "stop").touch()

        def _wait_group(remaining: list[_SeatHandle], timeout_s: float) -> list[_SeatHandle]:
            deadline = time.monotonic() + max(0.2, timeout_s)
            pending = [s for s in remaining if s.process.poll() is None]
            while pending and time.monotonic() < deadline:
                time.sleep(0.05)
                pending = [s for s in pending if s.process.poll() is None]
            return pending

        still_running = _wait_group(active, self.stop_grace_s)
        if still_running:
            for seat in still_running:
                self._terminate_process_group(seat.process)
            still_running = _wait_group(still_running, 5.0)
        if still_running:
            for seat in still_running:
                self._kill_process_group(seat.process)
            _wait_group(still_running, 3.0)
        for seat in active:
            seat.closed = True
            outcome_file = seat.control_dir / "outcome"
            if outcome_file.is_file():
                with suppress(OSError):
                    seat.outcome = outcome_file.read_text(encoding="utf-8", errors="replace").strip()

    def __enter__(self) -> "SessionGroupManager":
        self.start_all()
        return self

    def __exit__(self, *_exc: Any) -> bool:
        self.stop_all()
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start and hold 2-6 UI test sessions in one Actions job (#86).")
    parser.add_argument("--devices-json", required=True, help="JSON string or @path to JSON array of 2-6 device specs")
    parser.add_argument("--work-dir", default="", help="Runner-private working directory (default: mkdtemp in RUNNER_TEMP)")
    parser.add_argument("--manifest-out", default="", help="Path to write runner-private 0600 sessions manifest JSON")
    parser.add_argument("--transport", default="local", choices=("local", "private"))
    parser.add_argument("--duration-minutes", type=int, default=15)
    parser.add_argument("--startup-timeout-seconds", type=int, default=180)
    parser.add_argument("--run-command", default="", help="Optional shell command to run while all seats are held live")
    args = parser.parse_args(argv)

    raw_src = args.devices_json.strip()
    if raw_src.startswith("@"):
        raw_specs = json.loads(Path(raw_src[1:]).read_text(encoding="utf-8"))
    else:
        raw_specs = json.loads(raw_src)

    roster = validate_group_roster(
        raw_specs,
        default_transport=args.transport,
        default_duration_minutes=args.duration_minutes,
        default_startup_timeout_s=args.startup_timeout_seconds,
    )

    base_tmp = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    work_dir = Path(args.work_dir) if args.work_dir else Path(tempfile.mkdtemp(prefix="ui-session-group-", dir=base_tmp))
    manifest_out = Path(args.manifest_out) if args.manifest_out else (work_dir / "sessions-manifest.json")

    mgr = SessionGroupManager(roster, work_root=work_dir, manifest_path=manifest_out)

    def _on_signal(_signum: int, _frame: Any) -> None:
        mgr.cancel()

    prev_sigterm = signal.signal(signal.SIGTERM, _on_signal)
    prev_sigint = signal.signal(signal.SIGINT, _on_signal)
    try:
        started = mgr.start_all()
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as fh:
                fh.write(f"manifest={started['manifest_path']}\n")
                fh.write(f"seat-count={len(roster)}\n")
        if args.run_command.strip():
            cmd_env = {**os.environ, "UI_TEST_SESSIONS_MANIFEST": started["manifest_path"]}
            proc = subprocess.run(args.run_command, shell=True, env=cmd_env, check=False)
            mgr.stop_all()
            return int(proc.returncode)
        summary = mgr.hold_until_all_closed()
        return 0 if summary["ok"] else 1
    except KeyboardInterrupt:
        mgr.stop_all()
        return 130
    except InterruptedError:
        mgr.stop_all()
        return 130
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)


if __name__ == "__main__":
    raise SystemExit(main())
