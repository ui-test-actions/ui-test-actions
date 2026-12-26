"""Run the UI API and publish its session endpoint."""

import gzip
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import re
import secrets
import select
import socket
import ssl
import signal
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlsplit

from automation import Automation, CACHE_SIZE, HARNESS_REVISION, LEDGER_SIZE, REQUEST_ID_LIMIT, error_result
from contract import COMMANDS, CommandError, REQUEST_ID, validate
from exchange import Exchange
from lease import HoldLease
from live import FRAME_TYPE, LiveStream, webp_available, ws_accept_key
from transports import prepare_transport

if __name__ == "__main__":
    # Register __main__ under "session" so helper modules resolve the active module without double-importing it.
    sys.modules.setdefault("session", sys.modules[__name__])

from session_desktop import (
    Desktop,
    SimulatorDriver,
    _missing_requirements,
    load_driver,
    pip_install,
    setup_desktop,
)
from session_http import BUSY_RETRY_AFTER_MS, Handler, Session


TARGET_OS = {"linux": "Linux", "windows": "Windows", "macos": "Darwin", "android": "Linux", "ios": "Darwin"}
ROOT = Path(__file__).resolve().parent


def _run_pip_install(*missing, timeout=180):
    return run(sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *missing, timeout=timeout)


def run(*args, timeout=20, **kwargs):
    return subprocess.run(args, check=True, timeout=timeout, **kwargs)


def duration_setting(name, low, high):
    value = int(os.environ[name])
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return value


def launch_app(timeout):
    started = time.monotonic()
    deadline = started + timeout
    observation = {}
    bash = os.environ.get("UI_TEST_BASH", "bash")
    launch = os.environ.get("UI_TEST_LAUNCH")
    if launch:
        print("Starting the application")
        run(bash, "-e", "-c", launch, timeout=timeout)
        observation["launch_command_ms"] = round((time.monotonic() - started) * 1000, 3)
    ready = os.environ.get("UI_TEST_READY")
    if ready:
        print("Waiting for the application readiness check")
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                result = subprocess.run(
                    [bash, "-c", ready], timeout=remaining, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                break
            if result.returncode == 0:
                observation["workflow_readiness_ms"] = round((time.monotonic() - started) * 1000, 3)
                return observation
            sleep_for = min(1.0, deadline - time.monotonic())
            if sleep_for > 0:
                time.sleep(sleep_for)
        raise RuntimeError(f"Application readiness check timed out after {timeout}s")
    return observation


def stop(*_args):
    raise KeyboardInterrupt


def _initial_capture(session, startup_timeout, cancelled):
    """Capture the initial frame within the startup budget, retrying transient framebuffer/viewport errors."""
    budget = max(15.0, min(float(startup_timeout), 180.0))
    deadline = time.monotonic() + budget
    max_attempts = 4
    backoffs = (1.0, 2.0, 4.0)
    last_error = None
    for attempt in range(1, max_attempts + 1):
        if cancelled():
            raise RuntimeError("Session startup was cancelled.")
        try:
            return session.capture()
        except (subprocess.TimeoutExpired, RuntimeError, OSError, CommandError) as error:
            if isinstance(error, CommandError) and not error.retryable:
                raise
            last_error = error
            remaining = deadline - time.monotonic()
            if attempt >= max_attempts or remaining <= 0.5:
                raise RuntimeError(
                    f"Initial screenshot capture failed after {attempt} attempt(s): {error}"
                ) from error
            base_delay = backoffs[min(attempt - 1, len(backoffs) - 1)]
            if isinstance(error, CommandError) and error.retry_after_ms:
                base_delay = max(base_delay, error.retry_after_ms / 1000.0)
            delay = min(base_delay, remaining)
            print(
                f"Initial screenshot capture attempt {attempt}/{max_attempts} failed ({error}); "
                f"retrying in {delay:.1f}s within startup budget...",
                flush=True,
            )
            sleep_until = time.monotonic() + delay
            while time.monotonic() < sleep_until:
                if cancelled():
                    raise RuntimeError("Session startup was cancelled.")
                time.sleep(min(0.25, max(0.0, sleep_until - time.monotonic())))
    raise RuntimeError(f"Initial screenshot capture failed: {last_error}")


def live_settings(env):
    """Live view configuration from the action inputs. Live view costs nothing until a viewer attaches."""
    enabled = (env.get("UI_TEST_LIVE_VIEW") or "true").strip().lower()
    if enabled not in ("true", "false", "1", "0"):
        raise ValueError("live-view must be true or false.")
    numbers = {}
    for name, key, default in (("max_viewers", "UI_TEST_LIVE_MAX_VIEWERS", "4"),
                               ("cpu_percent", "UI_TEST_LIVE_CPU_PERCENT", "10")):
        raw = (env.get(key) or default).strip()
        if not re.fullmatch(r"[0-9]{1,3}", raw):
            raise ValueError(f"{key} must be an integer.")
        numbers[name] = int(raw)
    return {"enabled": enabled in ("true", "1"), **numbers}


def selected_x86sim(target, system, env):
    """Return explicit x86Sim CLI executable when Linux x86Sim iOS backend is selected (#85)."""
    selector = (env.get("UI_TEST_IOS_BACKEND") or "").strip().lower()
    path = (env.get("UI_TEST_IOS_X86SIM") or "").strip()
    if selector != "x86sim" and not path:
        return None
    if selector and selector not in ("auto", "x86sim"):
        raise ValueError("UI_TEST_IOS_X86SIM cannot be combined with a non-x86sim UI_TEST_IOS_BACKEND.")
    if target != "ios" or system != "Linux":
        raise ValueError("The x86Sim backend requires an iOS target on Linux.")
    # Refuse a public tunnel before anything starts, naming the inputs that work.
    transport = (env.get("UI_TEST_TRANSPORT") or "auto").strip().lower()
    if transport == "auto":
        named = env.get("UI_TEST_TUNNEL_HOSTNAME") or env.get("UI_TEST_TUNNEL_TOKEN")
        transport = "cloudflare-named" if named else "cloudflare-quick"
    if transport not in ("local", "private"):
        raise ValueError(
            f"The x86Sim backend requires transport: local or transport: private (got {transport}). "
            "Run the agent on the runner with local, or reach it over a private overlay network with private."
        )
    return path or "x86sim"


def main(control):
    signal.signal(signal.SIGTERM, stop)
    target = os.environ["UI_TEST_TARGET"]
    remote_ios_host = (os.environ.get("UI_TEST_REMOTE_IOS_HOST") or "").strip()
    ios_backend = (os.environ.get("UI_TEST_IOS_BACKEND") or "auto").strip().lower()
    if ios_backend not in ("auto", "native", "hybrid", "xctest", "x86sim"):
        raise ValueError(f"Unsupported ios-backend value: {ios_backend!r}")
    if remote_ios_host and target != "ios":
        raise ValueError("remote-ios-host requires target: ios.")
    if ios_backend in ("native", "hybrid") and not remote_ios_host:
        raise ValueError(f"ios-backend={ios_backend!r} requires remote-ios-host.")
    x86sim_path = selected_x86sim(target, platform.system(), os.environ)
    linux_ios = x86sim_path is not None
    external_android = target == "android" and (
        os.environ.get("UI_TEST_DEVICE") or os.environ.get("ADB_SERVER_SOCKET")
    )
    remote_physical_ios = target == "ios" and bool(remote_ios_host)
    if linux_ios and remote_physical_ios:
        raise ValueError("Select either ios-backend=x86sim or remote-ios-host, not both.")
    if not external_android and not remote_physical_ios and not linux_ios and TARGET_OS.get(target) != platform.system():
        raise ValueError("Target must match the operating system of the runner")
    digest = os.environ["UI_TEST_TOKEN_SHA256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("token-sha256 must be a 64-character lowercase SHA-256 hex digest")
    duration = duration_setting("UI_TEST_DURATION", 1, 180)
    startup = duration_setting("UI_TEST_STARTUP_TIMEOUT", 1, 1800)
    live = live_settings(os.environ)
    processes = []
    backend = driver = remote_ios_driver = transport = network = isolation_store = isolation_lease = xctest_proc = None
    with tempfile.TemporaryDirectory(prefix="live-ui-") as directory:
        work = Path(directory)
        try:
            transport = prepare_transport(work)
            device = os.environ.get("UI_TEST_DEVICE", "")
            webdriver_url = os.environ.get("UI_TEST_WEBDRIVER_URL")
            axe_path = os.environ.get("UI_TEST_IOS_AXE")
            xctest_url = os.environ.get("UI_TEST_IOS_XCTEST_URL")
            xctest_run = os.environ.get("UI_TEST_IOS_XCTEST_RUN")
            xctest_token = os.environ.get("UI_TEST_IOS_XCTEST_TOKEN", "")
            if linux_ios:
                if transport.kind not in {"local", "private"}:
                    raise ValueError("The x86Sim backend requires local loopback or authenticated private HTTPS.")
                if (webdriver_url or axe_path or xctest_url or xctest_run
                        or os.environ.get("UI_TEST_IOS_PHYSICAL") == "1"):
                    raise ValueError("Select only the x86Sim backend for this Linux session.")
                from ios_x86sim import X86Sim
                driver = X86Sim(x86sim_path, device, os.environ.get("UI_TEST_APP_IDS", ""))
            if remote_physical_ios and (webdriver_url or axe_path or xctest_run):
                raise ValueError(
                    "remote-ios-host cannot be combined with webdriver-url, ios-axe-path, or ios-xctest-run."
                )
            if axe_path and (target != "ios" or webdriver_url):
                raise ValueError("ios-axe-path requires an iOS Simulator without Appium.")
            if (xctest_url or xctest_run) and target != "ios":
                raise ValueError("ios-xctest-url/ios-xctest-run requires an iOS target.")
            if xctest_run and not axe_path:
                # The runner is started only alongside AXe; alone it would leave the session without a screen backend.
                raise ValueError("ios-xctest-run requires ios-axe-path.")
            native_ios = target == "ios" and bool(
                linux_ios or remote_physical_ios or webdriver_url or axe_path or xctest_url or xctest_run
            )
            checked_ios_device = None
            android_backend = None
            remote_ios_driver = None
            if remote_physical_ios:
                from ios_physical_driver import RemotePhysicalIosDriver

                bundle_env = (os.environ.get("UI_TEST_IOS_PAIRING_BUNDLE_ENV") or "UITA_IOS_PAIRING_BUNDLE").strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", bundle_env):
                    raise ValueError(f"Invalid ios-pairing-bundle-env variable name: {bundle_env!r}")
                pairing_bundle = (os.environ.get(bundle_env) or "").strip()
                raw_app_ids = {
                    item.strip() for item in (os.environ.get("UI_TEST_APP_IDS") or "").split(",") if item.strip()
                }
                raw_app_installs = json.loads(os.environ.get("UI_TEST_APP_INSTALLS") or "{}")
                if not isinstance(raw_app_installs, dict):
                    raise ValueError("app-installs must be a JSON object.")
                raw_auto_launch = (os.environ.get("UI_TEST_IOS_AUTO_LAUNCH") or "auto").strip().lower()
                if raw_auto_launch in ("", "auto"):
                    ios_auto_launch = None
                elif raw_auto_launch in ("1", "true", "yes", "on"):
                    ios_auto_launch = True
                elif raw_auto_launch in ("0", "false", "no", "off"):
                    ios_auto_launch = False
                else:
                    raise ValueError(f"Invalid ios-auto-launch value: {raw_auto_launch!r}")
                remote_ios_driver = RemotePhysicalIosDriver(
                    remote_host=remote_ios_host,
                    pairing_bundle=pairing_bundle,
                    backend_mode=ios_backend,
                    expected_udid=device,
                    target_bundle_id=(os.environ.get("UI_TEST_IOS_TARGET_APP") or "").strip(),
                    app_ids=raw_app_ids,
                    app_installs={str(k): str(v) for k, v in raw_app_installs.items()},
                    runner_ipa=(os.environ.get("UI_TEST_IOS_RUNNER_IPA") or "").strip(),
                    runner_host_ipa=(os.environ.get("UI_TEST_IOS_RUNNER_HOST_IPA") or "").strip(),
                    remote_pairing_port=int(os.environ.get("UI_TEST_IOS_REMOTE_PAIRING_PORT") or "49152"),
                    xctest_port=int(os.environ.get("UI_TEST_IOS_XCTEST_PORT") or "58199"),
                    xctest_in_tunnel=(os.environ.get("UI_TEST_IOS_XCTEST_IN_TUNNEL") or "always").strip(),
                    transport_label=(os.environ.get("UI_TEST_IOS_DEVICE_TRANSPORT") or "auto").strip(),
                    reuse_runner=os.environ.get("UI_TEST_IOS_REUSE_RUNNER", "1") != "0",
                    wan_tuning=os.environ.get("UI_TEST_IOS_WAN_TUNING", "1") != "0",
                    auto_launch=ios_auto_launch,
                    session_duration_minutes=duration,
                )
                checked_ios_device = remote_ios_driver.udid
            if os.environ.get("UI_TEST_DEVICE_ISOLATION") == "1":
                from device_isolation import DeviceLockStore, canonical_device_key
                device_id = checked_ios_device or device or target
                if target == "android" and not device:
                    from mobile import Android
                    android_backend = Android("")
                    device_id = android_backend.adb[-1]
                if target == "ios" and not device and not remote_physical_ios and not linux_ios:
                    from mobile import selected_simulator
                    device_id = selected_simulator("")
                    checked_ios_device = device_id
                isolation_store = DeviceLockStore()
                isolation_lease = isolation_store.reserve(
                    canonical_device_key(target, device_id),
                    agent_id=os.environ.get("UI_TEST_AGENT_ID") or f"uita-{os.getpid()}",
                    ttl_ms=(180 * 60 + startup + 600) * 1000,
                )
            if target != "android" and not native_ios:
                setup_desktop(target, processes)
            if (
                target == "ios"
                and not linux_ios
                and not remote_physical_ios
                and not webdriver_url
                and os.environ.get("UI_TEST_IOS_PHYSICAL") != "1"
            ):
                from mobile import open_simulator
                checked_ios_device = open_simulator(checked_ios_device or device)
            exchange = None
            if target in ("linux", "windows", "macos") and os.environ.get("UI_TEST_FILE_EXCHANGE") == "1":
                exchange = Exchange(work / "files")
                os.environ["UI_TEST_EXCHANGE_DIR"] = str(exchange.directory)
            if network_path := os.environ.get("UI_TEST_NETWORK_CONTROL"):
                from network_control import NetworkControl
                network = NetworkControl(Path(network_path), Path(os.environ["RUNNER_TEMP"]))
                network.execute("network.profile.get", {})
            diagnostics = None
            if logs := os.environ.get("UI_TEST_DIAGNOSTIC_LOGS"):
                from diagnostic_sources import DiagnosticSources
                definition = DiagnosticSources(logs, Path(os.environ["RUNNER_TEMP"]))
                if definition.sources:
                    diagnostics = definition
            startup_observation = launch_app(startup)
            if target == "android" or native_ios:
                try:
                    import PIL  # noqa: F401
                except ImportError:
                    pip_install("Pillow==12.2.0")
            if linux_ios:
                backend = driver
            elif remote_ios_driver is not None:
                try:
                    import pymobiledevice3  # noqa: F401
                except ImportError:
                    pip_install("pymobiledevice3==11.69.1")
                remote_ios_driver.start()
                driver = backend = remote_ios_driver
            elif target == "android":
                from mobile import Android
                if webdriver_url:
                    # Android allows one UiAutomation client. UiAutomator2 needs it, so the daemon must not take it.
                    os.environ["UI_TEST_ANDROID_A11Y_DAEMON"] = "0"
                backend = android_backend or Android(device)
                driver = load_driver(backend, target, checked_ios_device=checked_ios_device)
            else:
                backend = None if native_ios else Desktop(target)
                if native_ios:
                    from mobile_driver import MobileDriver
                    driver = MobileDriver(None, target, checked_ios_device=checked_ios_device)
                else:
                    driver = load_driver(backend, target, checked_ios_device=checked_ios_device)
            if linux_ios or remote_ios_driver is not None:
                pass
            elif webdriver_url:
                if target not in ("android", "ios"):
                    raise ValueError("The loopback Appium adapter requires an Android or iOS target.")
                from webdriver_driver import WebDriverMobile
                driver = WebDriverMobile(
                    webdriver_url, json.loads(os.environ["UI_TEST_WEBDRIVER_CAPS"]), driver, target,
                )
                backend = driver
            elif axe_path:
                from ios_axe import AxeSimulator
                xctest_client = None
                if xctest_run:
                    from ios_xctest import XCTestRunnerProcess
                    first_app = next(iter(sorted(driver.app_ids)), "") if getattr(driver, "app_ids", None) else ""
                    xctest_proc = XCTestRunnerProcess(
                        driver.device,
                        is_physical=getattr(driver, "is_physical_ios", False),
                        bundle_id=first_app,
                    )
                    try:
                        xctest_client = xctest_proc.start(xctestrun_path=xctest_run)
                        print(f"UitaXCTestRunner started inside session on 127.0.0.1:{xctest_proc.port}", flush=True)
                        if first_app and not getattr(driver, "is_physical_ios", False):
                            try:
                                driver.simctl("launch", first_app, timeout=15)
                                time.sleep(0.5)
                            except (OSError, RuntimeError, subprocess.SubprocessError):
                                pass
                    except (OSError, RuntimeError, subprocess.SubprocessError) as xc_err:
                        print(f"UitaXCTestRunner unavailable (continuing with AXe only): {xc_err}", flush=True)
                        xctest_proc.close()
                        xctest_proc = None
                elif xctest_url:
                    from ios_xctest import XCTestClient
                    xctest_client = XCTestClient(xctest_url, token=xctest_token)
                driver = backend = AxeSimulator(axe_path, driver, xctest=xctest_client)
            elif xctest_url:
                from ios_xctest import IosXCTestDriver
                driver = backend = IosXCTestDriver(xctest_url, driver, token=xctest_token)
            with Session(digest, backend, target, driver, exchange, network, diagnostics,
                         transport=transport, isolation_store=isolation_store,
                         isolation_lease=isolation_lease, live=live) as session:
                session.startup = startup_observation
                if platform.system() == "Darwin" and target in ("macos", "ios"):
                    try:
                        from macos_tcc import describe, preflight
                        startup_observation["macos_privacy"] = preflight()
                        print(describe(startup_observation["macos_privacy"]), flush=True)
                    except Exception:
                        pass
                    if session.guard_accessibility_alert("startup"):
                        startup_observation["closed_accessibility_alert"] = True
                if platform.system() == "Darwin" and target in ("macos", "ios") and os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
                    try:
                        from desktop_driver import dismiss_macos_host_network_prompt
                        if dismiss_macos_host_network_prompt(driver=driver):
                            startup_observation["dismissed_host_network_prompt"] = True
                            print("Dismissed macOS runner Python local-network prompt.", flush=True)
                    except Exception:
                        pass
                cancelled = (control / "stop").exists
                _initial_capture(session, startup, cancelled)
                serving = threading.Thread(target=session.serve_forever, daemon=True)
                serving.start()
                try:
                    address = transport.start(session, cancelled)
                    if cancelled():
                        raise RuntimeError("Session startup was cancelled.")
                    if platform.system() == "Darwin" and target in ("macos", "ios") and os.environ.get("UI_TEST_DISMISS_HOST_NETWORK_PROMPT", "1") != "0":
                        try:
                            from desktop_driver import dismiss_macos_host_network_prompt
                            if dismiss_macos_host_network_prompt(driver=driver, fast_check=True):
                                startup_observation["dismissed_host_network_prompt"] = True
                                print("Dismissed macOS runner Python local-network prompt after transport start.", flush=True)
                        except Exception:
                            pass
                    session.control_dir = control
                    session.deadline = time.monotonic() + duration * 60
                    raw_max_dur = os.environ.get("UI_TEST_MAX_DURATION") or str(min(180, duration + 60))
                    max_dur = min(180, max(duration, int(raw_max_dur)))
                    session.max_deadline = time.monotonic() + max_dur * 60
                    print(f"UI_SESSION_URL={address}")
                    print(f"{target} session ready for {duration} minute(s) via {transport.kind}")
                    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
                        with open(summary_path, "a", encoding="utf-8") as summary:
                            summary.write(f"### Live UI session\n\n[{target}]({address}) · {transport.kind} · {duration} minute(s)\n")
                    data = {
                        "url": address,
                        "target": target,
                        "transport": transport.kind,
                        **transport.metadata(),
                        "session_id": session.id,
                        "expires_unix": int(time.time() + duration * 60),
                    }
                    unpublished = control / "connection.tmp"
                    unpublished.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                    unpublished.replace(control / "connection.json")
                    raw_grace = os.environ.get("UI_TEST_HOLD_STARTUP_GRACE")
                    startup_grace = HoldLease.DEFAULT_STARTUP_GRACE
                    if raw_grace:
                        try:
                            startup_grace = max(15, min(900, int(raw_grace)))
                        except ValueError:
                            pass
                    lease = HoldLease(control, startup_grace=startup_grace)
                    while (remaining := session.deadline - time.monotonic()) > 0 and not (control / "stop").exists():
                        if not lease.active():
                            raise RuntimeError("The GitHub hold step stopped renewing its lease.")
                        transport.maintain(session.deadline, lambda: cancelled() or not lease.active())
                        time.sleep(min(remaining, 0.25))
                finally:
                    with session.deadline_lock:
                        session.deadline = 0
                    session.automation.recording.stop.set()
                    session.live.close()
                    session.shutdown()
        finally:
            if xctest_proc is not None:
                try:
                    xctest_proc.close()
                except Exception as error:
                    print(f"XCTest cleanup failed ({type(error).__name__})", flush=True)
            try:
                if transport:
                    try:
                        transport.close()
                    except Exception:
                        print("The session transport could not confirm cleanup", flush=True)
                if network:
                    try:
                        network.execute("network.profile.reset", {})
                    except Exception:
                        print("The isolated link controller could not confirm reset. Its profile lease will expire.", flush=True)
                if remote_ios_driver is not None:
                    try:
                        remote_ios_driver.close()
                    except Exception:
                        print("The remote iOS driver could not complete cleanup", flush=True)
                if hasattr(driver, "close") and driver is not remote_ios_driver:
                    try:
                        driver.close()
                    except Exception:
                        print("The platform driver could not complete cleanup", flush=True)
                if backend is not None and backend is not driver and backend is not remote_ios_driver and hasattr(backend, "close"):
                    try:
                        backend.close()
                    except Exception:
                        print("The session backend could not complete cleanup", flush=True)
                for process in reversed(processes):
                    try:
                        if process.poll() is None:
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait(timeout=5)
                    except (OSError, subprocess.SubprocessError) as error:
                        print(f"Process cleanup failed for PID {process.pid} ({type(error).__name__})", flush=True)
            finally:
                if isolation_store is not None and isolation_lease is not None:
                    try:
                        isolation_store.release(
                            isolation_lease["device_key"],
                            lease_id=isolation_lease["lease_id"],
                            fence_token=isolation_lease["fence_token"],
                        )
                    except Exception as error:
                        print(f"Device reservation release failed ({type(error).__name__})", flush=True)


if __name__ == "__main__":
    control = Path(sys.argv[1])
    outcome = "failure"
    try:
        main(control)
        outcome = "success"
    finally:
        temporary = control / "outcome.tmp"
        temporary.write_text(outcome, encoding="utf-8")
        temporary.replace(control / "outcome")
