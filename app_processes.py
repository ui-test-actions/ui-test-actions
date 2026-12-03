"""Workflow-allowlisted desktop processes, owned by the live session."""

import json
from pathlib import Path
import re
import shutil
import subprocess

from contract import CommandError
from process_metrics import host_process


class DesktopApps:
    def __init__(self, driver, configuration):
        self.driver = driver
        self.apps = {}
        self.running = {}
        definitions = json.loads(configuration)
        if not isinstance(definitions, dict) or len(definitions) > 16:
            raise ValueError("desktop-apps must be an object with at most 16 application definitions.")
        for identifier, spec in definitions.items():
            if (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,255}", identifier)
                    or not isinstance(spec, dict) or set(spec) - {"argv", "cwd"}):
                raise ValueError("Each desktop application needs an ID and an argv array.")
            argv = spec.get("argv")
            if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
                    or any(not isinstance(item, str) or "\x00" in item for item in argv)
                    or not argv[0]):
                raise ValueError("Each desktop application needs a valid argv array.")
            binary = shutil.which(argv[0])
            if not binary:
                raise ValueError("A configured desktop application executable is unavailable.")
            cwd = Path(spec.get("cwd", Path.cwd())).resolve()
            if not cwd.is_dir():
                raise ValueError("A configured desktop application working directory is unavailable.")
            self.apps[identifier] = ([binary, *argv[1:]], cwd)

    @property
    def supports_semantic_click_target(self):
        return bool(getattr(self.driver, "supports_semantic_click_target", False))

    def try_semantic_click(self, node, snapshot=None, *, force=False):
        fn = getattr(self.driver, "try_semantic_click", None)
        if callable(fn):
            return fn(node, snapshot, force=force)
        return None

    def try_semantic_focus(self, node, snapshot=None, *, force=False):
        fn = getattr(self.driver, "try_semantic_focus", None)
        if callable(fn):
            return fn(node, snapshot, force=force)
        return None

    def capabilities(self):
        commands = set(self.driver.capabilities())
        if self.apps:
            commands.update((
                "app.status", "app.metrics", "app.launch", "app.close", "app.restart",
                "app.terminate", "app.kill", "app.wait_ready",
            ))
        return commands

    def execute(self, command, params):
        if not command.startswith("app."):
            return self.driver.execute(command, params)
        identifier = params["id"]
        if identifier not in self.apps:
            raise CommandError("unapproved_app", "This desktop application is outside the workflow allowlist.", 403)
        current = self.running.get(identifier)
        if command == "app.metrics":
            exit_code = current.poll() if current else None
            sample = host_process(current.pid) if current and exit_code is None else None
            if current:
                exit_code = current.poll()
            return {"id": identifier, "running": bool(current and exit_code is None), "exit_code": exit_code,
                    **(sample or {})}
        if command == "app.wait_ready":
            running = bool(current and current.poll() is None)
            if not running:
                raise CommandError("app_not_ready", f"Desktop app '{identifier}' is not running.", 503,
                                   retryable=True, retry_after_ms=300)
            return {"id": identifier, "ready": True, "pid": current.pid}
        if command in ("app.close", "app.restart", "app.terminate", "app.kill"):
            prev_pid = current.pid if current else None
            if command == "app.kill" and current is not None and current.poll() is None:
                current.kill()
                current.wait(timeout=3)
            else:
                self.terminate(current)
            if command in ("app.terminate", "app.kill"):
                return {"id": identifier, "previous_pid": prev_pid, "running": False,
                        "terminated": True, "mode": "kill" if command == "app.kill" else "terminate"}
        if command == "app.restart" or command == "app.launch" and (not current or current.poll() is not None):
            argv, cwd = self.apps[identifier]
            current = subprocess.Popen(
                argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.running[identifier] = current
        status = current.poll() if current is not None else None
        return {"id": identifier, "running": current is not None and status is None,
                "pid": current.pid if current is not None and status is None else None,
                "state": "running" if (current is not None and status is None) else "not_running",
                "exit_code": status}

    @staticmethod
    def terminate(process):
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)

    def close(self):
        first_error = None
        try:
            for process in list(self.running.values()):
                try:
                    self.terminate(process)
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        finally:
            close_driver = getattr(self.driver, "close", None)
            if callable(close_driver):
                try:
                    close_driver()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
        if first_error is not None:
            raise first_error
