"""Decentralized cross-process device isolation with monotonic fencing tokens and Human Takeover."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import threading
import time
import uuid
import weakref

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt
else:
    import fcntl


DEFAULT_LEASE_TTL_MS = 60_000
DEFAULT_TAKEOVER_TTL_MS = 60_000
DEFAULT_INFLIGHT_TIMEOUT_MS = 45_000


class IsolationError(Exception):
    def __init__(self, code: str, message: str, status: int = 409, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details or {}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _host_boot_id() -> str:
    boot_id = Path("/proc/sys/kernel/random/boot_id")
    if boot_id.is_file():
        try:
            return boot_id.read_text(encoding="utf-8").strip()
        except OSError:
            pass
    return f"{platform.node()}:{os.name}"


def _windows_process_identity(pid: int) -> tuple[bool, str]:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5, ""  # Access denied is consistent with a live owner.
    try:
        code = wintypes.DWORD()
        if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
            return False, ""
        timestamps = [wintypes.FILETIME() for _ in range(4)]
        if kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in timestamps)):
            created = timestamps[0]
            return True, f"win:{(created.dwHighDateTime << 32) | created.dwLowDateTime}"
        return True, ""
    finally:
        kernel.CloseHandle(handle)


def _process_start_time(pid: int) -> str:
    if pid <= 0:
        return ""
    if os.name == "nt":
        return _windows_process_identity(pid)[1]
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
            after_comm = raw.rsplit(")", 1)[-1].split()
            if len(after_comm) > 19:
                return f"proc:{after_comm[19]}"
        except OSError:
            pass
    if os.name != "nt":
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "lstart="],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.decode("utf-8", errors="replace").strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


_OWN_START_TIME_CACHED: tuple[int, str] | None = None


def _own_process_start_time() -> str:
    global _OWN_START_TIME_CACHED
    cur_pid = os.getpid()
    if _OWN_START_TIME_CACHED is None or _OWN_START_TIME_CACHED[0] != cur_pid:
        _OWN_START_TIME_CACHED = (cur_pid, _process_start_time(cur_pid))
    return _OWN_START_TIME_CACHED[1]


def _is_process_alive(pid: int, expected_start_time: str = "", expected_boot_id: str = "") -> bool:
    if pid <= 0:
        return False
    if expected_boot_id and expected_boot_id != _host_boot_id():
        return False
    if pid == os.getpid():
        # Own process is trivially alive; avoid spawning `ps` on every guarded mutation while still
        # guarding against PID recycling when expected_start_time differs (#184).
        if expected_start_time:
            own_start = _own_process_start_time()
            if own_start and own_start != expected_start_time:
                return False
        return True
    if os.name == "nt":
        alive, actual = _windows_process_identity(pid)
        return alive and not (expected_start_time and actual and actual != expected_start_time)
    # Check zombie on Linux /proc
    status_path = Path(f"/proc/{pid}/status")
    if status_path.is_file():
        try:
            txt = status_path.read_text(encoding="utf-8", errors="replace")
            if "State:\tZ" in txt:
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    if expected_start_time:
        actual = _process_start_time(pid)
        if actual and actual != expected_start_time:
            return False  # PID reused!
    return True


def _default_state_dir() -> Path:
    custom = os.environ.get("UITA_STATE_DIR")
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".ui-test-actions" / "devices").resolve()


def canonical_device_key(target: str, device_id: str) -> str:
    return f"{target.strip().lower()}:{device_id.strip()}"


class DeviceLockStore:
    """Zero-daemon decentralized device reservation store using short-lived kernel file locks."""

    _THREAD_LOCKS_GUARD = threading.Lock()
    _THREAD_LOCKS = weakref.WeakValueDictionary()

    def __init__(self, state_dir: Path | str | None = None):
        self.root = Path(state_dir).resolve() if state_dir is not None else _default_state_dir()
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass

    def _device_dir(self, device_key: str) -> Path:
        digest = hashlib.sha256(device_key.encode("utf-8")).hexdigest()[:32]
        d = self.root / digest
        d.mkdir(parents=True, exist_ok=True)
        return d

    @classmethod
    def _thread_lock_for(cls, lock_key: str) -> threading.Lock:
        with cls._THREAD_LOCKS_GUARD:
            lk = cls._THREAD_LOCKS.get(lock_key)
            if lk is None:
                lk = threading.Lock()
                cls._THREAD_LOCKS[lock_key] = lk
            return lk

    @contextmanager
    def _mutex(self, device_key: str):
        d = self._device_dir(device_key)
        lock_file = d / "mutex.lock"
        tlock = self._thread_lock_for(str(lock_file))
        with tlock:
            fh = open(lock_file, "a+b")
            try:
                if os.name == "nt":
                    fh.seek(0)
                    deadline = time.monotonic() + 15.0
                    while True:
                        try:
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise
                            time.sleep(0.01)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                yield d / "state.json"
            finally:
                # Closing the descriptor releases any acquired kernel lock, including
                # when acquisition was interrupted before the context was entered.
                fh.close()

    @staticmethod
    def _load_state(state_path: Path, device_key: str) -> dict:
        try:
            raw = state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass
        else:
            data = json.loads(raw)
            if (not isinstance(data, dict) or data.get("device_key") != device_key
                    or type(data.get("fence_token")) is not int):
                raise ValueError("Invalid device reservation state")
            return data
        return {
            "schema_version": 1,
            "device_key": device_key,
            "fence_token": 0,
            "lease": None,
            "human_takeover": {
                "active": False,
                "state": "inactive",
                "hold_id": None,
                "mode": "exclusive",
                "reason": None,
                "activated_at_ms": None,
                "heartbeat_at_ms": None,
                "expires_at_ms": None,
                "fence_token": None,
            },
        }

    @staticmethod
    def _save_state(state_path: Path, state: dict):
        tmp = state_path.parent / f".state.{secrets.token_hex(6)}.tmp"
        payload = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, state_path)
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _reconcile_expired(state: dict, now: int) -> bool:
        changed = False
        ht = state.get("human_takeover") or {}
        if ht.get("active") and ht.get("expires_at_ms") and now > ht["expires_at_ms"]:
            ht["active"] = False
            ht["state"] = "expired"
            state["fence_token"] += 1
            changed = True
            # Refresh incumbent lease TTL on takeover release so agent resumes cleanly
            lease = state.get("lease")
            if lease:
                lease["expires_at_ms"] = max(lease.get("expires_at_ms", 0), now + lease.get("ttl_ms", DEFAULT_LEASE_TTL_MS))

        lease = state.get("lease")
        if lease is None:
            return changed
        # Never expire lease while Human Takeover is active!
        if ht.get("active"):
            return changed
        owner = lease.get("owner") or {}
        pid = owner.get("pid", 0)
        if pid and not _is_process_alive(pid, owner.get("process_start_time", ""), owner.get("host_boot_id", "")):
            state["last_expired_owner"] = {"reason": "owner_process_dead", "owner": owner, "at_ms": now}
            state["lease"] = None
            state["fence_token"] += 1
            return True
        inflight = lease.get("in_flight") or {}
        inflight_active = inflight.get("count", 0) > 0 and now <= inflight.get("deadline_at_ms", 0)
        if not inflight_active and now > lease.get("expires_at_ms", 0):
            state["last_expired_owner"] = {"reason": "lease_ttl_expired", "owner": owner, "at_ms": now}
            state["lease"] = None
            state["fence_token"] += 1
            return True
        return changed

    def reserve(
        self,
        device_key: str,
        *,
        agent_id: str,
        session_id: str = "",
        workspace: str = "",
        ttl_ms: int = DEFAULT_LEASE_TTL_MS,
        wait_ms: int = 0,
        pid: int | None = None,
    ) -> dict:
        """Acquire exclusive device ownership and return a monotonic fencing token."""
        owner_pid = os.getpid() if pid is None else int(pid)
        owner_info = {
            "agent_id": agent_id,
            "session_id": session_id or uuid.uuid4().hex[:16],
            "workspace": workspace or os.getcwd(),
            "pid": owner_pid,
            "process_start_time": _process_start_time(owner_pid),
            "host_boot_id": _host_boot_id(),
        }
        deadline = time.monotonic() + max(0, wait_ms) / 1000.0
        while True:
            with self._mutex(device_key) as state_path:
                now = _now_ms()
                state = self._load_state(state_path, device_key)
                self._reconcile_expired(state, now)
                ht = state["human_takeover"]
                if ht.get("active"):
                    if time.monotonic() < deadline:
                        pass
                    else:
                        self._save_state(state_path, state)
                        raise IsolationError(
                            "human_takeover_active",
                            f"Device '{device_key}' is currently held by Human Takeover.",
                            423,
                            details={"device_key": device_key, "hold_id": ht.get("hold_id"),
                                     "reason": ht.get("reason"), "expires_at_ms": ht.get("expires_at_ms")},
                        )
                elif state["lease"] is not None:
                    existing = state["lease"]
                    if existing["owner"].get("agent_id") == agent_id and existing["owner"].get("session_id") == owner_info["session_id"]:
                        # Re-entrant renewal by same owner
                        existing["heartbeat_at_ms"] = now
                        existing["expires_at_ms"] = now + ttl_ms
                        self._save_state(state_path, state)
                        return {
                            "device_key": device_key,
                            "lease_id": existing["lease_id"],
                            "fence_token": existing["fence_token"],
                            "expires_at_ms": existing["expires_at_ms"],
                            "renewed": True,
                        }
                    if time.monotonic() >= deadline:
                        self._save_state(state_path, state)
                        raise IsolationError(
                            "device_in_use",
                            f"Device '{device_key}' is exclusively owned by agent '{existing['owner'].get('agent_id')}'.",
                            409,
                            details={
                                "device_key": device_key,
                                "owner_agent_id": existing["owner"].get("agent_id"),
                                "owner_session_id": existing["owner"].get("session_id"),
                                "expires_at_ms": existing.get("expires_at_ms"),
                                "fence_token": state["fence_token"],
                            },
                        )
                else:
                    state["fence_token"] += 1
                    token = state["fence_token"]
                    lease_id = uuid.uuid4().hex
                    state["lease"] = {
                        "lease_id": lease_id,
                        "fence_token": token,
                        "owner": owner_info,
                        "acquired_at_ms": now,
                        "heartbeat_at_ms": now,
                        "ttl_ms": int(ttl_ms),
                        "expires_at_ms": now + int(ttl_ms),
                        "in_flight": {"count": 0, "op_id": None, "started_at_ms": None, "deadline_at_ms": 0},
                    }
                    self._save_state(state_path, state)
                    return {
                        "device_key": device_key,
                        "lease_id": lease_id,
                        "fence_token": token,
                        "expires_at_ms": state["lease"]["expires_at_ms"],
                        "renewed": False,
                    }
            time.sleep(min(0.15, max(0.02, deadline - time.monotonic())))

    def heartbeat(self, device_key: str, *, lease_id: str, fence_token: int) -> dict:
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, now)
            lease = state.get("lease")
            if not lease or lease["lease_id"] != lease_id or lease["fence_token"] != fence_token:
                self._save_state(state_path, state)
                raise IsolationError("fence_token_stale", "Device ownership was lost or expired.", 409,
                                     details={"device_key": device_key, "current_fence_token": state["fence_token"]})
            lease["heartbeat_at_ms"] = now
            lease["expires_at_ms"] = now + lease["ttl_ms"]
            self._save_state(state_path, state)
            return {
                "device_key": device_key, "lease_id": lease_id, "fence_token": fence_token,
                "expires_at_ms": lease["expires_at_ms"],
                "human_takeover_active": bool(state["human_takeover"].get("active")),
            }

    def release(self, device_key: str, *, lease_id: str, fence_token: int | None = None) -> dict:
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, now)
            lease = state.get("lease")
            if not lease:
                self._save_state(state_path, state)
                return {"device_key": device_key, "released": False, "reason": "not_owned"}
            if lease["lease_id"] != lease_id or (fence_token is not None and lease["fence_token"] != fence_token):
                raise IsolationError("fence_token_stale", "Cannot release a lease owned by another agent.", 409)
            self._require_drained(lease, now)
            state["lease"] = None
            state["fence_token"] += 1
            self._save_state(state_path, state)
            return {"device_key": device_key, "released": True, "fence_token": state["fence_token"]}

    @staticmethod
    def _require_drained(lease, now):
        active = lease["in_flight"]
        if active["count"] and now <= active["deadline_at_ms"]:
            raise IsolationError("device_in_use", "A device mutation is still running.", 409)

    def transfer(
        self,
        device_key: str,
        *,
        from_lease_id: str,
        to_agent_id: str,
        to_session_id: str = "",
        to_pid: int | None = None,
        ttl_ms: int = DEFAULT_LEASE_TTL_MS,
    ) -> dict:
        """Atomically transfer exclusive ownership from one agent to another, invalidating the old fence token."""
        new_pid = os.getpid() if to_pid is None else int(to_pid)
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, now)
            lease = state.get("lease")
            if not lease or lease["lease_id"] != from_lease_id:
                raise IsolationError("fence_token_stale", "Source lease is not the active device owner.", 409)
            if state["human_takeover"].get("active"):
                raise IsolationError("human_takeover_active", "Cannot transfer ownership during Human Takeover.", 423)
            state["fence_token"] += 1
            self._require_drained(lease, now)
            new_token = state["fence_token"]
            new_lease_id = uuid.uuid4().hex
            state["lease"] = {
                "lease_id": new_lease_id,
                "fence_token": new_token,
                "owner": {
                    "agent_id": to_agent_id,
                    "session_id": to_session_id or uuid.uuid4().hex[:16],
                    "workspace": os.getcwd(),
                    "pid": new_pid,
                    "process_start_time": _process_start_time(new_pid),
                    "host_boot_id": _host_boot_id(),
                },
                "acquired_at_ms": now,
                "heartbeat_at_ms": now,
                "ttl_ms": int(ttl_ms),
                "expires_at_ms": now + int(ttl_ms),
                "in_flight": {"count": 0, "op_id": None, "started_at_ms": None, "deadline_at_ms": 0},
            }
            self._save_state(state_path, state)
            return {
                "device_key": device_key,
                "previous_lease_id": from_lease_id,
                "lease_id": new_lease_id,
                "fence_token": new_token,
                "expires_at_ms": state["lease"]["expires_at_ms"],
            }

    @contextmanager
    def guard_mutation(
        self,
        device_key: str,
        *,
        lease_id: str,
        fence_token: int,
        op_id: str = "",
        op_timeout_ms: int = DEFAULT_INFLIGHT_TIMEOUT_MS,
    ):
        """Pre-dispatch and post-dispatch monotonic fencing gate + in-flight lease protection."""
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, now)
            ht = state["human_takeover"]
            if ht.get("active"):
                self._save_state(state_path, state)
                raise IsolationError(
                    "human_takeover_active",
                    "Mutations are paused while Human Takeover is active.",
                    423,
                    details={"device_key": device_key, "hold_id": ht.get("hold_id"),
                             "reason": ht.get("reason"), "dispatched": "no"},
                )
            lease = state.get("lease")
            if not lease or lease["lease_id"] != lease_id or lease["fence_token"] != fence_token:
                self._save_state(state_path, state)
                raise IsolationError(
                    "fence_token_stale",
                    "Refused mutation: agent no longer holds the active device fence token.",
                    409,
                    details={"device_key": device_key, "provided_fence_token": fence_token,
                             "current_fence_token": state["fence_token"], "dispatched": "no"},
                )
            inf = lease["in_flight"]
            inf["count"] = inf.get("count", 0) + 1
            inf["op_id"] = op_id or uuid.uuid4().hex[:12]
            inf["started_at_ms"] = now
            inf["deadline_at_ms"] = max(inf.get("deadline_at_ms", 0), now + int(op_timeout_ms))
            self._save_state(state_path, state)
        try:
            yield fence_token
        finally:
            with self._mutex(device_key) as state_path:
                end_now = _now_ms()
                state = self._load_state(state_path, device_key)
                lease = state.get("lease")
                if lease and lease["lease_id"] == lease_id and lease["fence_token"] == fence_token:
                    inf = lease["in_flight"]
                    inf["count"] = max(0, inf.get("count", 1) - 1)
                    if inf["count"] == 0:
                        inf["op_id"] = None
                        inf["deadline_at_ms"] = 0
                    # Command-end lease renewal prevents slow operations from expiring their own lease
                    lease["heartbeat_at_ms"] = end_now
                    lease["expires_at_ms"] = max(lease["expires_at_ms"], end_now + lease["ttl_ms"])
                    self._save_state(state_path, state)

    def human_takeover_start(
        self,
        device_key: str,
        *,
        reason: str = "Human operator takeover",
        mode: str = "exclusive",
        ttl_ms: int = DEFAULT_TAKEOVER_TTL_MS,
        drain_timeout_ms: int = 5000,
    ) -> dict:
        """Activate Human Takeover: block new agent mutations, drain in-flight ops, preserve agent lease."""
        now = _now_ms()
        hold_id = uuid.uuid4().hex[:16]
        with self._mutex(device_key) as state_path:
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, now)
            state["fence_token"] += 1
            state["human_takeover"] = {
                "active": True,
                "state": "activating",
                "hold_id": hold_id,
                "mode": mode,
                "reason": reason,
                "activated_at_ms": now,
                "heartbeat_at_ms": now,
                "expires_at_ms": now + int(ttl_ms),
                "fence_token": state["fence_token"],
            }
            self._save_state(state_path, state)

        # Drain any active in-flight agent mutation outside mutex
        drain_deadline = time.monotonic() + max(0.05, drain_timeout_ms / 1000.0)
        drained = True
        while True:
            cur = self.inspect(device_key)
            lease = cur.get("lease")
            if not lease or (lease.get("in_flight") or {}).get("count", 0) == 0:
                break
            if time.monotonic() >= drain_deadline:
                drained = False
                break
            time.sleep(0.05)

        with self._mutex(device_key) as state_path:
            state = self._load_state(state_path, device_key)
            self._reconcile_expired(state, _now_ms())
            hold = state["human_takeover"]
            if not hold.get("active") or hold.get("hold_id") != hold_id:
                self._save_state(state_path, state)
                raise IsolationError("hold_mismatch", "Human Takeover ended during activation.", 409)
            hold["state"] = "active"
            self._save_state(state_path, state)
            return {
                "device_key": device_key,
                "hold_id": hold_id,
                "state": "active",
                "drained": drained,
                "fence_token": state["human_takeover"]["fence_token"],
                "expires_at_ms": state["human_takeover"]["expires_at_ms"],
                "preserved_lease_id": (state.get("lease") or {}).get("lease_id"),
            }

    def human_takeover_release(self, device_key: str, *, hold_id: str | None = None) -> dict:
        """Release Human Takeover and refresh the paused agent's lease TTL for seamless resumption."""
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            ht = state["human_takeover"]
            if hold_id and ht.get("hold_id") and ht["hold_id"] != hold_id:
                raise IsolationError("hold_mismatch", "Human Takeover hold ID does not match active hold.", 409)
            was_active = bool(ht.get("active"))
            ht["active"] = False
            ht["state"] = "released"
            state["fence_token"] += 1
            lease = state.get("lease")
            resumed_lease = None
            if lease:
                lease["heartbeat_at_ms"] = now
                lease["expires_at_ms"] = now + lease.get("ttl_ms", DEFAULT_LEASE_TTL_MS)
                resumed_lease = {
                    "lease_id": lease["lease_id"],
                    "fence_token": lease["fence_token"],
                    "expires_at_ms": lease["expires_at_ms"],
                }
            self._save_state(state_path, state)
            return {
                "device_key": device_key,
                "was_active": was_active,
                "released": True,
                "resumed_lease": resumed_lease,
            }

    def inspect(self, device_key: str) -> dict:
        with self._mutex(device_key) as state_path:
            now = _now_ms()
            state = self._load_state(state_path, device_key)
            if self._reconcile_expired(state, now):
                self._save_state(state_path, state)
            return state

    def list_reservations(self) -> list[dict]:
        results = []
        for child in sorted(self.root.iterdir()):
            sp = child / "state.json"
            if not sp.is_file():
                continue
            try:
                raw = json.loads(sp.read_text(encoding="utf-8"))
                dk = raw.get("device_key")
                if dk:
                    results.append(self.inspect(dk))
            except (OSError, ValueError):
                continue
        return results
