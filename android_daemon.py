"""Android SDK/APK artifact caching and on-device helper classes (daemon, touch, IME)."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
from shlex import quote
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from contract import CommandError


_IME_ID = "dev.uitest.sessionime/.SessionIme"
_IME_PACKAGE = "dev.uitest.sessionime"
_IME_ACTION = "dev.uitest.sessionime.OPERATION"
_A11Y_DAEMON_PACKAGE = "dev.uitest.a11ydaemon"
_A11Y_DAEMON_RUNNER = "dev.uitest.a11ydaemon/.DaemonInstrumentation"
# A field tapped a moment ago starts input only when the app restarts it; until then the IME answers NO_FOCUS.
IME_FOCUS_WAIT_S = 2.0


def _md():
    """Return the loaded mobile_driver facade module so monkeypatches on mobile_driver.* apply."""
    mod = sys.modules.get("mobile_driver")
    if mod is None:
        import mobile_driver as mod
    return mod


def _android_sdk_tools():
    home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if not home:
        return None, None
    sdk = Path(home)
    bt_dir = sdk / "build-tools"
    tools = sdk / "build-tools" / "35.0.0"
    if not tools.is_dir() and bt_dir.is_dir():
        candidates = sorted(p for p in bt_dir.iterdir() if p.is_dir())
        if candidates:
            tools = candidates[-1]
    plat_dir = sdk / "platforms"
    jar = sdk / "platforms" / "android-35" / "android.jar"
    if not jar.is_file() and plat_dir.is_dir():
        jars = sorted(plat_dir.glob("android-*/android.jar"))
        if jars:
            jar = jars[-1]
    if tools.is_dir() and jar.is_file():
        return tools, jar
    return None, None


def _android_artifact_cache_dir():
    """Return a private per-user directory for caching compiled Android helper APKs/DEXs and keystore."""
    override = os.environ.get("UI_TEST_APK_CACHE_DIR", "").strip()
    if override:
        base = Path(override)
    else:
        uid = str(os.getuid()) if hasattr(os, "getuid") else "user"
        base = Path(tempfile.gettempdir()) / f"uita-android-cache-{uid}"
    try:
        base.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(base, 0o700)
        return base
    except OSError:
        return None


def _atomic_copy_to_cache(src: Path, dst: Path) -> None:
    try:
        tmp = dst.with_name(f"{dst.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _cached_debug_keystore(build_dir: Path) -> Path:
    """Reuse a cached debug RSA keystore across sessions instead of regenerating a 2048-bit keypair every run."""
    md = _md()
    cache_dir = md._android_artifact_cache_dir()
    if cache_dir is not None:
        ks = cache_dir / "uita-debug.jks"
        if ks.is_file() and ks.stat().st_size > 100:
            return ks
        tmp = cache_dir / f"uita-debug.{os.getpid()}.{secrets.token_hex(4)}.jks"
        try:
            md._run(
                "keytool", "-genkeypair", "-noprompt", "-keystore", str(tmp), "-storepass", "android",
                "-keypass", "android", "-alias", "uitest", "-keyalg", "RSA", "-keysize", "2048",
                "-validity", "365", "-dname", "CN=Temporary UI Test Session Helper", timeout=40,
            )
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, ks)
            return ks
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    key = build_dir / "debug.jks"
    md._run(
        "keytool", "-genkeypair", "-noprompt", "-keystore", str(key), "-storepass", "android",
        "-keypass", "android", "-alias", "uitest", "-keyalg", "RSA", "-keysize", "2048",
        "-validity", "2", "-dname", "CN=Temporary UI Test Session Helper", timeout=40,
    )
    return key


def _android_artifact_fingerprint(kind: str, source_root: Path, tools: Path, jar: Path, keystore: Path | None = None) -> str:
    h = hashlib.sha256()
    h.update(f"{kind}|tools={tools.name}|jar={jar.parent.name}\n".encode("utf-8"))
    if source_root.is_file():
        files = [source_root]
    else:
        files = sorted(p for p in source_root.rglob("*") if p.is_file())
    for p in files:
        rel = p.name if source_root.is_file() else p.relative_to(source_root).as_posix()
        h.update(f"F:{rel}\n".encode("utf-8"))
        h.update(p.read_bytes())
    if keystore is not None and keystore.is_file():
        h.update(b"KS:")
        h.update(keystore.read_bytes())
    return h.hexdigest()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _device_installed_apk_sha256(driver, package: str) -> str | None:
    """Return the SHA-256 hex digest of an installed package's base APK on-device, or None."""
    try:
        pm_out = driver.shell("pm", "path", package, timeout=5).decode("utf-8", errors="replace")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    apk_path = None
    for line in pm_out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            apk_path = line.removeprefix("package:").strip()
            break
    if not apk_path or not apk_path.startswith("/"):
        return None
    try:
        digest_out = driver.shell("sha256sum", apk_path, timeout=5).decode("utf-8", errors="replace").strip()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    token = digest_out.split()[0] if digest_out else ""
    return token.lower() if len(token) == 64 and all(c in "0123456789abcdef" for c in token.lower()) else None


class AndroidAccessibilityDaemon:
    """Persistent unrooted on-device Accessibility daemon over ADB-forwarded abstract Unix socket."""

    # Pre-flight `ping` threshold before a mutating input command on an idle cached TCP socket (#161).
    IDLE_PING_S = 5.0

    def __init__(self, driver):
        self.driver = driver
        self.installed = False
        self.socket_name = f"uitest-a11y-{uuid.uuid4().hex[:10]}"
        self.token = secrets.token_hex(16)
        self.local_port = None
        self.proc = None
        self._sock = None
        self._rfile = None
        self._wfile = None
        self._io_lock = threading.Lock()
        self._restarting = False
        self._closed = False
        self._last_ok_at = None

    def _get_io_lock(self):
        lock = self.__dict__.get("_io_lock")
        if lock is None:
            lock = threading.Lock()
            self._io_lock = lock
        return lock

    @staticmethod
    def _allocate_port():
        with _md().socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    @staticmethod
    def build_apk(output_apk: Path):
        md = _md()
        tools, jar = md._android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME build-tools/platforms unavailable for AndroidAccessibilityDaemon")
        source = Path(__file__).resolve().parent / "mobile_a11y"
        if not (source / "DaemonInstrumentation.java").is_file():
            raise RuntimeError("mobile_a11y/DaemonInstrumentation.java source missing")
        with tempfile.TemporaryDirectory(prefix="uitest-a11y-") as directory:
            build = Path(directory)
            key = md._cached_debug_keystore(build)
            cache_dir = md._android_artifact_cache_dir()
            cache_apk = None
            if cache_dir is not None:
                fp = md._android_artifact_fingerprint("a11y", source, tools, jar, key)
                cache_apk = cache_dir / f"a11y-{fp[:16]}.apk"
                if cache_apk.is_file() and cache_apk.stat().st_size > 1000:
                    shutil.copy2(cache_apk, output_apk)
                    return
            classes = build / "classes"
            dex = build / "dex"
            classes.mkdir()
            dex.mkdir()
            md._run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                    "-d", str(classes), str(source / "DaemonInstrumentation.java"), timeout=45)
            bytecode = sorted(str(f) for f in classes.rglob("*.class"))
            md._run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                    "--output", str(dex), *bytecode, timeout=45)
            md._run(str(tools / "aapt"), "package", "-f", "-M", str(source / "AndroidManifest.xml"),
                    "-I", str(jar), "-F", str(output_apk), timeout=30)
            res = md.subprocess.run(
                [str(tools / "aapt"), "add", str(output_apk), "classes.dex"],
                cwd=dex, capture_output=True, timeout=20, check=False,
            )
            if res.returncode:
                raise RuntimeError("Could not package classes.dex into accessibility daemon APK")
            zipalign = tools / "zipalign"
            if zipalign.is_file():
                aligned = build / "aligned.apk"
                md._run(str(zipalign), "-f", "4", str(output_apk), str(aligned), timeout=20)
                shutil.move(str(aligned), str(output_apk))
            md._run(str(tools / "apksigner"), "sign", "--ks", str(key), "--ks-pass", "pass:android", str(output_apk),
                    timeout=30)
            if cache_apk is not None:
                md._atomic_copy_to_cache(output_apk, cache_apk)

    def start(self):
        md = _md()
        daemon_pkg = md._A11Y_DAEMON_PACKAGE
        with tempfile.TemporaryDirectory(prefix="uitest-a11y-apk-") as td:
            apk = Path(td) / "a11y-daemon.apk"
            self.build_apk(apk)
            local_sha = md._file_sha256(apk)
            remote_sha = md._device_installed_apk_sha256(self.driver, daemon_pkg)
            if remote_sha == local_sha:
                self.installed = False
            else:
                inst = md.subprocess.run(
                    [*self.driver.legacy.adb, "install", "-r", "-t", str(apk)],
                    capture_output=True, text=True, timeout=60, check=False,
                )
                if inst.returncode != 0:
                    detail = ((inst.stderr or "") + " " + (inst.stdout or "")).strip()[:300]
                    raise RuntimeError(f"adb install a11y-daemon failed (rc={inst.returncode}): {detail}")
                self.installed = True
        try:
            self.driver.shell("dumpsys", "deviceidle", "whitelist", f"+{daemon_pkg}", timeout=5)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        self.local_port = self._allocate_port()
        self.driver.adb("forward", f"tcp:{self.local_port}", f"localabstract:{self.socket_name}", timeout=10)
        cmd = [
            *self.driver.legacy.adb, "shell", "am", "instrument", "-w",
            "-e", "socket", self.socket_name,
            "-e", "token", self.token,
            md._A11Y_DAEMON_RUNNER,
        ]
        # Redirect stdout/stderr to DEVNULL (except a small startup stderr buffer file) so an
        # undrained 64 KiB OS pipe buffer can never deadlock am instrument over long sessions.
        stderr_file = tempfile.TemporaryFile(mode="w+b")
        self.proc = md.subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=stderr_file)
        deadline = md.time.monotonic() + 15.0
        last_err = None
        try:
            while md.time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    err_out = ""
                    try:
                        stderr_file.seek(0)
                        err_out = (stderr_file.read(512) or b"").decode("utf-8", errors="replace")[:300]
                    except OSError:
                        pass
                    raise RuntimeError(f"Accessibility daemon exited early (rc={self.proc.returncode}): {err_out}")
                try:
                    reply = self._send("ping", timeout=2.5)
                    if reply.get("ok"):
                        # Warm up the UiAutomation / WindowManager binder over the forwarded
                        # socket before reporting ready so the first mutating action does not
                        # pay cold-boot binder/surface initialization latency (#161).
                        try:
                            self._send("windows", timeout=5.0)
                        except (OSError, RuntimeError, ValueError):
                            pass
                        return reply
                except (OSError, RuntimeError, ValueError) as exc:
                    last_err = exc
                    self._disconnect()
                    md.time.sleep(0.15)
            raise RuntimeError(f"Accessibility daemon did not respond in time: {last_err}")
        finally:
            try:
                stderr_file.close()
            except OSError:
                pass

    def _connect(self, timeout=5.0):
        if self._sock is not None:
            return
        if self.local_port is None:
            raise RuntimeError("Accessibility daemon is not running")
        sock = _md().socket.create_connection(("127.0.0.1", self.local_port), timeout=timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = sock
        self._rfile = sock.makefile("rb")
        self._wfile = sock.makefile("wb")

    def _disconnect(self):
        for obj in (self._rfile, self._wfile, self._sock):
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self._rfile = self._wfile = self._sock = None

    def _is_socket_stale(self) -> bool:
        """Detect a peer-closed or errored cached TCP socket before writing a mutating command (#161)."""
        sock = self._sock
        if not isinstance(sock, socket.socket):
            return False
        try:
            if sock.fileno() < 0:
                return True
            if sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0:
                return True
            readable, _, errored = _md().select.select([sock], [], [sock], 0.0)
            return bool(readable or errored)
        except (OSError, ValueError):
            return True

    def _ensure_adb_forward_locked(self) -> bool:
        driver = self.__dict__.get("driver")
        local_port = self.__dict__.get("local_port")
        socket_name = self.__dict__.get("socket_name")
        if driver is None or local_port is None or not socket_name:
            return False
        try:
            driver.adb("forward", f"tcp:{local_port}", f"localabstract:{socket_name}", timeout=10)
            return True
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False

    def _preflight_mutating_socket_locked(self) -> None:
        """Verify daemon & forwarded socket health BEFORE writing non-idempotent input (#161).

        Any failure here happens strictly BEFORE the input bytes leave Python, so raising a
        normal RuntimeError lets callers fall back cleanly to TouchInjector / adb shell input
        with zero risk of double-tap and without false `action_outcome_unknown` (HTTP 503).
        """
        md = _md()
        proc = self.__dict__.get("proc")
        rc = proc.poll() if proc is not None else None
        if isinstance(rc, int):
            if not self._restart_dead_daemon_locked():
                raise RuntimeError(f"Accessibility daemon exited before input dispatch (rc={rc})")

        was_stale = self._is_socket_stale()
        if was_stale:
            self._disconnect()

        # On a real TCP socket that has been idle beyond IDLE_PING_S, send a sub-millisecond
        # `ping` probe first to catch silent `adb forward` / peer drops before sending input.
        # If the socket was stale or disconnected while a local_port exists (#184/#161), jump
        # directly to tunnel/socket recovery + pre-flight ping instead of skipping it.
        sock = self._sock
        last_ok = self.__dict__.get("_last_ok_at")
        if sock is None:
            if not was_stale and self.local_port is None:
                return
            if not was_stale and last_ok is None:
                return
            need_live_ping = False
        else:
            need_live_ping = (
                isinstance(sock, socket.socket)
                and last_ok is not None
                and (md.time.monotonic() - last_ok) >= self.IDLE_PING_S
            )
            if not need_live_ping:
                return

        if need_live_ping:
            try:
                sock.settimeout(2.0)
                self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
                self._wfile.flush()
                raw = self._rfile.readline(65536)
                if not raw:
                    raise ConnectionResetError("Accessibility daemon closed idle connection")
                pong = json.loads(raw.decode("utf-8"))
                if not isinstance(pong, dict) or not pong.get("ok"):
                    raise RuntimeError("Accessibility daemon pre-flight ping rejected")
                self._last_ok_at = md.time.monotonic()
                return
            except (OSError, ValueError, RuntimeError):
                self._disconnect()

        # Recover stale/idle forward/socket before dispatching input.
        proc = self.__dict__.get("proc")
        rc = proc.poll() if proc is not None else None
        if isinstance(rc, int):
            if not self._restart_dead_daemon_locked():
                raise RuntimeError(f"Accessibility daemon exited before input dispatch (rc={rc})")
            return
        self._ensure_adb_forward_locked()
        try:
            self._connect(timeout=4.0)
            self._sock.settimeout(2.0)
            self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
            self._wfile.flush()
            raw = self._rfile.readline(65536)
            if not raw:
                raise RuntimeError("Accessibility daemon closed connection during pre-flight ping")
            pong = json.loads(raw.decode("utf-8"))
            if not isinstance(pong, dict) or not pong.get("ok"):
                raise RuntimeError("Accessibility daemon rejected pre-flight ping")
            self._last_ok_at = md.time.monotonic()
        except (OSError, ValueError, RuntimeError):
            self._disconnect()
            raise

    @staticmethod
    def _classify_transport_error(exc: BaseException) -> str:
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(exc, BrokenPipeError):
            return "broken_pipe"
        if isinstance(exc, ConnectionResetError):
            if "closed" in str(exc).lower():
                return "eof"
            return "connection_reset"
        if isinstance(exc, ValueError):
            return "invalid_reply"
        return "io_error"

    def _restart_dead_daemon_locked(self) -> bool:
        """Attempt one bounded restart when the instrumentation process died mid-session."""
        if (
            self.__dict__.get("_closed")
            or self.__dict__.get("_restarting")
            or self.driver is None
            or getattr(self.driver, "legacy", None) is None
        ):
            return False
        md = _md()
        self._restarting = True
        restarted_ok = False
        try:
            self._disconnect()
            self.proc = None
            if self.local_port is not None:
                try:
                    self.driver.adb("forward", "--remove", f"tcp:{self.local_port}", timeout=5)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
                self.local_port = None
            self.socket_name = f"uitest-a11y-{uuid.uuid4().hex[:10]}"
            self.token = secrets.token_hex(16)
            self.local_port = self._allocate_port()
            self.driver.adb("forward", f"tcp:{self.local_port}", f"localabstract:{self.socket_name}", timeout=10)
            cmd = [
                *self.driver.legacy.adb, "shell", "am", "instrument", "-w",
                "-e", "socket", self.socket_name,
                "-e", "token", self.token,
                md._A11Y_DAEMON_RUNNER,
            ]
            self.proc = md.subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = md.time.monotonic() + 6.0
            while md.time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    return False
                try:
                    self._connect(timeout=1.5)
                    self._sock.settimeout(1.5)
                    self._wfile.write(f"{self.token} ping\n".encode("utf-8"))
                    self._wfile.flush()
                    raw = self._rfile.readline(65536)
                    if raw:
                        data = json.loads(raw.decode("utf-8"))
                        if isinstance(data, dict) and data.get("ok"):
                            self._last_ok_at = md.time.monotonic()
                            restarted_ok = True
                            return True
                    self._disconnect()
                    md.time.sleep(0.15)
                except (OSError, ValueError, RuntimeError):
                    self._disconnect()
                    md.time.sleep(0.15)
            return False
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return False
        finally:
            if not restarted_ok:
                # Reap failed child process and remove leaked adb forward (#177).
                self._disconnect()
                proc = self.__dict__.get("proc")
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            proc.terminate()
                            try:
                                proc.wait(timeout=2.0)
                            except (OSError, subprocess.SubprocessError):
                                proc.kill()
                                try:
                                    proc.wait(timeout=1.0)
                                except (OSError, subprocess.SubprocessError):
                                    pass
                        else:
                            try:
                                proc.wait(timeout=0.5)
                            except (OSError, subprocess.SubprocessError):
                                pass
                    except (OSError, subprocess.SubprocessError):
                        pass
                    self.proc = None
                if self.local_port is not None:
                    try:
                        self.driver.adb("forward", "--remove", f"tcp:{self.local_port}", timeout=5)
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        pass
                    self.local_port = None
            self._restarting = False

    def _send(self, command_line: str, timeout: float = 10.0) -> dict:
        md = _md()
        op = command_line.partition(" ")[0]
        mutates_input = op in ("tap", "swipe", "path", "multi", "key")
        is_append_set_text = op == "set_text" and " replace=0" in f" {command_line}"
        non_idempotent = mutates_input or op == "set_text"
        outcome_uncertain_on_send = mutates_input or is_append_set_text
        last_err = None
        with self._get_io_lock():
            if self.__dict__.get("_closed"):
                raise RuntimeError("Accessibility daemon is closed")
            if non_idempotent:
                self._preflight_mutating_socket_locked()
            restarted = False
            for attempt in range(2):
                sent = False
                t_send = md.time.monotonic()
                try:
                    if self._is_socket_stale():
                        self._disconnect()
                    self._connect(timeout=min(timeout, 4.0))
                    self._sock.settimeout(timeout)
                    wire = f"{self.token} {command_line}\n".encode("utf-8")
                    t_send = md.time.monotonic()
                    sent = True
                    self._wfile.write(wire)
                    self._wfile.flush()
                    # 32 MiB cap prevents silent truncation on high-DPI QHD/tablet PNG screenshots.
                    raw = self._rfile.readline(32 * 1024 * 1024)
                    if not raw:
                        raise ConnectionResetError("Accessibility daemon closed connection")
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("Accessibility daemon returned non-object JSON")
                except (OSError, ValueError, RuntimeError) as exc:
                    last_err = exc
                    self._disconnect()
                    if outcome_uncertain_on_send and sent:
                        reason = self._classify_transport_error(exc)
                        elapsed_ms = round((md.time.monotonic() - t_send) * 1000.0, 1)
                        proc = self.__dict__.get("proc")
                        raw_rc = proc.poll() if proc is not None else None
                        daemon_rc = raw_rc if isinstance(raw_rc, int) else None
                        daemon_alive = (True if raw_rc is None else (False if isinstance(raw_rc, int) else None)) if proc is not None else None
                        details = {
                            "operation": op,
                            "error_type": type(exc).__name__,
                            "reason": reason,
                            "timeout_s": round(float(timeout), 2),
                            "elapsed_ms": elapsed_ms,
                            "daemon_alive": daemon_alive,
                            "daemon_rc": daemon_rc,
                        }
                        print(
                            f"AndroidAccessibilityDaemon {op} outcome unknown: "
                            f"{type(exc).__name__} ({reason}) after {elapsed_ms}ms "
                            f"(timeout={details['timeout_s']}s, daemon_alive={daemon_alive}, rc={daemon_rc})",
                            file=md.sys.stderr,
                            flush=True,
                        )
                        raise CommandError(
                            "action_outcome_unknown",
                            f"Android input was sent but its outcome could not be confirmed "
                            f"({type(exc).__name__}: {reason} after {elapsed_ms:.0f}ms).",
                            503,
                            details=details,
                            retryable=False,
                        ) from None
                    if attempt == 0 and not (non_idempotent and sent):
                        proc = self.__dict__.get("proc")
                        raw_rc = proc.poll() if proc is not None else None
                        if proc is not None and not isinstance(raw_rc, int):
                            self._ensure_adb_forward_locked()
                            continue
                        if (
                            proc is not None
                            and isinstance(raw_rc, int)
                            and not non_idempotent
                            and op != "quit"
                            and not restarted
                            and self._restart_dead_daemon_locked()
                        ):
                            restarted = True
                            continue
                    raise
                self._last_ok_at = md.time.monotonic()
                # A well-formed {"ok": false, ...} reply came from a healthy daemon socket:
                # do NOT disconnect the socket or misclassify clean rejections as action_outcome_unknown.
                if not data.get("ok"):
                    raise RuntimeError(f"Daemon error: {data.get('error') or 'invalid'}")
                return data
        raise RuntimeError(str(last_err))

    def snapshot(self, *, force_refresh=False, include_hidden=True, wait_idle_ms=0, wait_quiet_ms=80, max_depth=48,
                 scope=None):
        md = _md()
        parts = ["snapshot"]
        if force_refresh:
            parts.append("force=1")
        if not include_hidden:
            parts.append("hidden=0")
        if scope == "active":
            parts.append("scope=active")
        if wait_idle_ms > 0:
            parts.append(f"idle={int(wait_idle_ms)}")
            parts.append(f"quiet={int(wait_quiet_ms)}")
        if max_depth and max_depth < 48:
            parts.append(f"depth={int(max_depth)}")
        t0 = md.time.monotonic()
        payload = self._send(" ".join(parts), timeout=12.0)
        transport_ms = round((md.time.monotonic() - t0) * 1000, 2)
        payload["_host_roundtrip_ms"] = transport_ms
        return payload

    def windows(self):
        return self._send("windows", timeout=3.0)

    def status(self):
        return self._send("status", timeout=2.0)

    def invalidate(self):
        try:
            return self._send("invalidate", timeout=2.0)
        except (OSError, RuntimeError, ValueError):
            return None

    def tap(self, x, y, *, hold_ms=0, count=1, interval_ms=80):
        parts = ["tap", f"x={int(x)}", f"y={int(y)}"]
        if hold_ms:
            parts.append(f"hold={int(hold_ms)}")
        if count != 1:
            parts.append(f"count={int(count)}")
            parts.append(f"interval={int(interval_ms)}")
        # Exceed Android InputManagerService INJECTION_TIMEOUT_MILLIS (5s x 2 sync events = 10s)
        # so cold-boot software-rendered (Lavapipe) UI stalls do not trigger premature 503s (#161).
        return self._send(" ".join(parts), timeout=max(12.0, (hold_ms + count * interval_ms) / 1000.0 + 10.0))

    def swipe(self, x1, y1, x2, y2, *, duration_ms=250, steps=16, hold_ms=0, end_hold_ms=0):
        parts = [
            "swipe",
            f"x1={int(x1)}", f"y1={int(y1)}",
            f"x2={int(x2)}", f"y2={int(y2)}",
            f"duration={int(duration_ms)}", f"steps={int(steps)}",
        ]
        if hold_ms:
            parts.append(f"hold={int(hold_ms)}")
        if end_hold_ms:
            parts.append(f"end_hold={int(end_hold_ms)}")
        return self._send(" ".join(parts), timeout=max(12.0, (duration_ms + hold_ms + end_hold_ms) / 1000.0 + 10.0))

    def path(self, points, *, duration_ms=450, steps=24, hold_ms=0, end_hold_ms=0):
        coords = []
        for pt in points:
            if isinstance(pt, dict):
                coords.append(f"{int(pt['x'])},{int(pt['y'])}")
            else:
                coords.append(f"{int(pt[0])},{int(pt[1])}")
        if len(coords) < 2:
            raise ValueError("path requires at least 2 points")
        parts = [
            "path",
            f"points={';'.join(coords)}",
            f"duration_ms={int(duration_ms)}",
            f"steps={int(steps)}",
        ]
        if hold_ms:
            parts.append(f"hold_ms={int(hold_ms)}")
        if end_hold_ms:
            parts.append(f"end_hold_ms={int(end_hold_ms)}")
        return self._send(
            " ".join(parts),
            timeout=max(12.0, (int(duration_ms) + int(hold_ms) + int(end_hold_ms)) / 1000.0 + 10.0),
        )

    def multi(self, tracks, *, duration_ms=350, steps=20):
        if not tracks:
            raise ValueError("multi requires at least 1 track")
        encoded_tracks = []
        for track in tracks:
            pts = []
            for pt in track:
                if isinstance(pt, dict):
                    pts.append(f"{int(pt['x'])},{int(pt['y'])}")
                else:
                    pts.append(f"{int(pt[0])},{int(pt[1])}")
            if len(pts) < 2:
                raise ValueError("Each multi track requires at least 2 points")
            encoded_tracks.append(";".join(pts))
        parts = [
            "multi",
            f"tracks={'|'.join(encoded_tracks)}",
            f"duration_ms={int(duration_ms)}",
            f"steps={int(steps)}",
        ]
        return self._send(
            " ".join(parts),
            timeout=max(12.0, int(duration_ms) / 1000.0 + 10.0),
        )

    def key(self, key_name, *, meta=0, mods=None):
        normalized = str(key_name)
        if normalized and not normalized.startswith("KEYCODE_"):
            normalized = "KEYCODE_" + normalized.upper()
        parts = ["key", f"name={normalized}"]
        if meta:
            parts.append(f"meta={int(meta)}")
        if mods:
            parts.append("mods=" + ",".join(str(m) for m in mods))
        return self._send(" ".join(parts), timeout=max(10.0, (len(mods) if mods else 0) * 1.0 + 10.0))

    def set_text(
        self,
        text: str,
        *,
        replace: bool = True,
        target_rid: str | None = None,
        target_bounds=None,
        wait_ms: int = 0,
        verify: bool = False,
    ) -> dict:
        md = _md()
        encoded = base64.b64encode(md._utf8(text)).decode("ascii")
        parts = [f"set_text b64={encoded} replace={1 if replace else 0}"]
        if target_rid:
            rid_b64 = base64.b64encode(str(target_rid).encode("utf-8")).decode("ascii")
            parts.append(f"rid={rid_b64}")
        norm_bounds = md._normalize_target_bounds(target_bounds)
        if norm_bounds is not None:
            bx, by, bw, bh = norm_bounds
            parts.append(f"bounds={bx},{by},{bw},{bh}")
        if wait_ms and int(wait_ms) > 0:
            parts.append(f"wait_ms={int(wait_ms)}")
        if verify:
            parts.append("verify=1")
        timeout = 5.0 + (max(0, int(wait_ms)) / 1000.0)
        return self._send(" ".join(parts), timeout=timeout)

    def screenshot(self, *, fmt: str = "png", quality: int = 75, max_edge: int = 0) -> bytes | None:
        resp = self._send(
            f"screenshot fmt={fmt} quality={int(quality)} max_edge={int(max_edge)}",
            timeout=8.0,
        )
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        raw_b64 = resp.get("data")
        if not isinstance(raw_b64, str) or not raw_b64:
            return None
        try:
            return base64.b64decode(raw_b64, validate=True)
        except ValueError:
            return None

    def close(self):
        # Serialize teardown under _io_lock with _closed=True so concurrent live_capture threads
        # cannot restart a dead daemon after close() (#184).
        with self._get_io_lock():
            self._closed = True
            if self._sock is not None and self._wfile is not None:
                try:
                    self._sock.settimeout(1.5)
                    self._wfile.write(f"{self.token} quit\n".encode("utf-8"))
                    self._wfile.flush()
                    if self._rfile is not None:
                        self._rfile.readline(4096)
                except (OSError, ValueError):
                    pass
            self._disconnect()
            proc = self.__dict__.get("proc")
            self.proc = None
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=3)
                    else:
                        proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError):
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except (OSError, subprocess.SubprocessError):
                        pass
            if self.local_port is not None:
                try:
                    self.driver.adb("forward", "--remove", f"tcp:{self.local_port}", timeout=5)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
                self.local_port = None
            if self.installed:
                try:
                    self.driver.adb("uninstall", _md()._A11Y_DAEMON_PACKAGE, timeout=10)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
                self.installed = False


class AndroidTouch:
    """Single-process on-device Android touch injector for precise multi-tap and drags."""

    def __init__(self, driver):
        self.driver = driver
        self.remote_path = f"/data/local/tmp/uitest-touch-{uuid.uuid4().hex[:10]}.dex"
        self.installed = False

    def install(self):
        md = _md()
        tools, jar = md._android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME build-tools/platforms unavailable for AndroidTouch")
        source = Path(__file__).resolve().parent / "mobile_touch" / "TouchInjector.java"
        if not source.is_file():
            raise RuntimeError("TouchInjector.java source missing")
        cache_dir = md._android_artifact_cache_dir()
        cache_dex = None
        if cache_dir is not None:
            fp = md._android_artifact_fingerprint("touch", source, tools, jar)
            cache_dex = cache_dir / f"touch-{fp[:16]}.dex"
            if cache_dex.is_file() and cache_dex.stat().st_size > 200:
                self.driver.adb("push", str(cache_dex), self.remote_path, timeout=20)
                self.installed = True
                return
        with tempfile.TemporaryDirectory(prefix="uitest-touch-") as directory:
            build = Path(directory)
            classes = build / "classes"
            dex = build / "dex"
            classes.mkdir()
            dex.mkdir()
            md._run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                    "-d", str(classes), str(source), timeout=40)
            bytecode = sorted(str(f) for f in classes.rglob("*.class"))
            md._run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                    "--output", str(dex), *bytecode, timeout=40)
            dex_file = dex / "classes.dex"
            if cache_dex is not None:
                md._atomic_copy_to_cache(dex_file, cache_dex)
            self.driver.adb("push", str(dex_file), self.remote_path, timeout=20)
            self.installed = True

    def run(self, *args, timeout=20):
        cmd = f"CLASSPATH={quote(self.remote_path)} app_process / dev.uitest.touch.TouchInjector " + " ".join(
            quote(str(a)) for a in args
        )
        return self.driver.shell("sh", "-c", cmd, timeout=timeout)

    def tap(self, x, y, count=1, interval_ms=80, hold_ms=40):
        self.run("tap", x, y, count, interval_ms, hold_ms)

    def path(self, points, duration_ms=400, steps=40, hold_ms=0, end_hold_ms=0):
        pts = [f"{px},{py}" for px, py in points]
        self.run("path", duration_ms, steps, hold_ms, end_hold_ms, *pts)

    def multi(self, tracks, duration_ms=450, steps=30):
        encoded = [";".join(f"{pt['x']},{pt['y']}" for pt in track) for track in tracks]
        self.run("multi", duration_ms, steps, *encoded)

    def close(self):
        if self.installed:
            try:
                self.driver.shell("rm", "-f", self.remote_path, timeout=3)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            self.installed = False


class AndroidIme:
    def __init__(self, driver):
        self.driver = driver
        self.installed = False
        self.previous = None
        self.active = False

    def install(self):
        md = _md()
        tools, jar = md._android_sdk_tools()
        if not tools or not jar:
            raise RuntimeError("ANDROID_HOME must point to the SDK to build the test input method")
        source = Path(__file__).resolve().parent / "mobile_ime"
        ime_pkg = md._IME_PACKAGE
        already_installed = bool(
            self.driver.shell("pm", "list", "packages", ime_pkg).splitlines().count(
                f"package:{ime_pkg}".encode()
            )
        )
        with tempfile.TemporaryDirectory(prefix="uitest-ime-") as directory:
            build = Path(directory)
            apk = build / "ime.apk"
            key = md._cached_debug_keystore(build)
            cache_dir = md._android_artifact_cache_dir()
            cache_apk = None
            built_from_cache = False
            if cache_dir is not None:
                fp = md._android_artifact_fingerprint("ime", source, tools, jar, key)
                cache_apk = cache_dir / f"ime-{fp[:16]}.apk"
                if cache_apk.is_file() and cache_apk.stat().st_size > 1000:
                    shutil.copy2(cache_apk, apk)
                    built_from_cache = True
            if not built_from_cache:
                classes = build / "classes"
                dex = build / "dex"
                classes.mkdir()
                dex.mkdir()
                md._run("javac", "--release", "8", "-encoding", "UTF-8", "-classpath", str(jar),
                        "-d", str(classes), str(source / "SessionIme.java"), timeout=40)
                bytecode = sorted(str(file) for file in classes.rglob("*.class"))
                md._run(str(tools / "d8"), "--lib", str(jar), "--min-api", "26",
                        "--output", str(dex), *bytecode, timeout=40)
                md._run(str(tools / "aapt"), "package", "-f", "-M", str(source / "AndroidManifest.xml"),
                        "-I", str(jar), "-S", str(source / "res"), "-F", str(apk))
                result = md.subprocess.run(
                    [str(tools / "aapt"), "add", str(apk), "classes.dex"], cwd=dex,
                    capture_output=True, timeout=20, check=False,
                )
                if result.returncode:
                    raise RuntimeError("Android build tools could not add the IME bytecode")
                md._run(str(tools / "apksigner"), "sign", "--ks", str(key), "--ks-pass", "pass:android", str(apk))
                if cache_apk is not None:
                    md._atomic_copy_to_cache(apk, cache_apk)
            if already_installed:
                # Recover cleanly from a stale SessionIme left behind by a crashed session
                # by verifying APK SHA-256 or reinstalling cleanly.
                local_sha = md._file_sha256(apk)
                remote_sha = md._device_installed_apk_sha256(self.driver, ime_pkg)
                if remote_sha == local_sha:
                    self.installed = True
                    return
                try:
                    self.driver.adb("uninstall", ime_pkg, timeout=15)
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    pass
            self.driver.adb("install", "-r", str(apk), timeout=60)
            self.installed = True

    def _broadcast(self, operation, text=None, *, activate=True):
        md = _md()
        if activate:
            self.activate()
        args = ["am", "broadcast", "--receiver-foreground", "-a", md._IME_ACTION,
                "-p", md._IME_PACKAGE, "--es", "operation", operation]
        if text is not None:
            args.extend(("--es", "payload", base64.b64encode(md._utf8(text)).decode("ascii")))
        response = self.driver.shell(*args, timeout=5).decode("utf-8", errors="replace")
        match = re.search(r'result=(\d+)(?:, data="([A-Za-z0-9+/=]*)")?', response)
        return (int(match[1]), match[2]) if match else (0, None)

    def activate(self):
        md = _md()
        if self.active:
            return
        if self.previous is None:
            self.previous = self.driver.shell("settings", "get", "secure", "default_input_method").decode().strip()
        self.driver.shell("ime", "enable", md._IME_ID)
        self.driver.shell("ime", "set", md._IME_ID)
        for _ in range(8):
            if self._broadcast("ping", activate=False)[0] == 42:
                self.active = True
                return
            md.time.sleep(0.125)
        raise RuntimeError("Android test input method did not register with the emulator")

    def execute(self, operation, text=None):
        md = _md()
        deadline = md.time.monotonic() + md.IME_FOCUS_WAIT_S
        while True:
            code, data = self._broadcast(operation, text)
            if code == 42:
                return base64.b64decode(data or "", validate=True).decode("utf-8")
            if code != 43 or md.time.monotonic() >= deadline:
                break
            md.time.sleep(0.125)
        if code == 43:
            raise CommandError("element_not_actionable", "Focus an editable Android field before inserting text.", 422)
        raise RuntimeError("Android input method or focused application rejected the requested operation")

    def close(self):
        md = _md()
        try:
            if self.previous and self.previous not in ("null", md._IME_ID):
                self.driver.shell("ime", "set", self.previous, timeout=3)
        finally:
            if self.installed:
                try:
                    if self.previous is not None:
                        self.driver.shell("ime", "disable", md._IME_ID, timeout=3)
                finally:
                    self.driver.adb("uninstall", md._IME_PACKAGE, timeout=5)
