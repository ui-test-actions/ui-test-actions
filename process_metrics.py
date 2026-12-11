"""Read actual resource counters for a runner-owned or allowlisted app process."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys


def linux_process(pid):
    path = Path("/proc") / str(pid) / "stat"
    try:
        fields = path.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    ticks = int(fields[11]) + int(fields[12])
    return {
        "pid": pid, "state": fields[0],
        "cpu_ms": round(ticks * 1000 / os.sysconf("SC_CLK_TCK"), 3),
        "rss_bytes": int(fields[21]) * os.sysconf("SC_PAGE_SIZE"),
        "source": "linux:/proc/pid/stat",
    }


def ps_cpu_ms(text):
    days, separator, clock = text.partition("-")
    elapsed = int(days) * 86400 if separator else 0
    fields = (clock if separator else text).split(":")
    elapsed += sum(float(field) * 60 ** index for index, field in enumerate(reversed(fields)))
    return round(elapsed * 1000, 3)


def mac_process(pid):
    probe = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat=", "-o", "time=", "-o", "rss="],
                           capture_output=True, text=True, timeout=4, check=False,
                           env={**os.environ, "LC_ALL": "C"})
    if probe.returncode == 1 and not probe.stdout.strip():
        return None
    probe.check_returncode()
    state, cpu, size = probe.stdout.split()
    return {"pid": pid, "state": state, "cpu_ms": ps_cpu_ms(cpu), "rss_bytes": int(size) * 1024,
            "source": "macos:ps"}


def windows_process(pid):
    """Counters of a Windows process from the Win32 API, with no child process (#127).

    A powershell.exe Get-Process probe took longer than its 8 s limit to start on the windows-2025 image 20261207.
    Returns None when the process is gone. window_responding is None when the process has no visible top-level
    window, else False when Windows reports one of them as hung.
    """
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]

    class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

    # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ (the working set needs the second right).
    handle = kernel.OpenProcess(0x1000 | 0x0010, False, int(pid))
    if not handle:
        handle = kernel.OpenProcess(0x1000, False, int(pid))
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: no such process.
            return None
        raise OSError(ctypes.get_last_error(), "OpenProcess failed")
    try:
        code = wintypes.DWORD()
        if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:  # STILL_ACTIVE
            return None
        created, exited, system, user_time = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                      ctypes.byref(system), ctypes.byref(user_time)):
            raise OSError(ctypes.get_last_error(), "GetProcessTimes failed")
        ticks = sum((t.dwHighDateTime << 32) | t.dwLowDateTime for t in (system, user_time))  # 100 ns units
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        working_set = (counters.WorkingSetSize
                       if kernel.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb) else None)
    finally:
        kernel.CloseHandle(handle)

    windows = []
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
    user.GetWindow.restype = wintypes.HWND
    user.IsHungAppWindow.argtypes = [wintypes.HWND]

    def visit(hwnd, _param):
        owner = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == int(pid) and user.IsWindowVisible(hwnd) and not user.GetWindow(hwnd, 4):  # GW_OWNER
            windows.append(hwnd)
        return True

    user.EnumWindows(callback_type(visit), 0)
    responding = not any(user.IsHungAppWindow(hwnd) for hwnd in windows) if windows else None
    return {"pid": int(pid), "cpu_ms": round(ticks / 10_000, 3), "working_set_bytes": working_set,
            "window_responding": responding, "source": "windows:GetProcessTimes"}


def host_process(pid):
    if sys.platform == "win32":
        return windows_process(pid)
    if sys.platform == "darwin":
        return mac_process(pid)
    return linux_process(pid)


def android_metrics(shell, identifier):
    processes = shell("ps", "-A", "-o", "PID,NAME", timeout=5).decode("utf-8", errors="replace")
    pid = None
    for line in processes.splitlines()[1:]:
        fields = line.split()
        if len(fields) == 2 and fields[1] == identifier and fields[0].isdigit():
            pid = int(fields[0])
            break
    result = {"id": identifier, "running": pid is not None, "source": "android:dumpsys"}
    if pid is None:
        try:
            exits = shell("dumpsys", "activity", "exit-info", identifier, timeout=7).decode("utf-8", errors="replace")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return result
        reason = re.search(r"\breason=(\d+)\s*\(([A-Z0-9_ -]+(?:\([A-Z0-9_ -]+\))?)\)", exits)
        if reason:
            result["last_os_exit"] = {"reason_code": int(reason[1]), "reason": reason[2]}
        return result
    result["pid"] = pid
    sources = (("meminfo", str(pid)), ("cpuinfo",))
    for command in sources:
        try:
            output = shell("dumpsys", "-t", "4", *command, timeout=6).decode("utf-8", errors="replace")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            continue
        if command[0] == "meminfo":
            for name in ("PSS", "RSS"):
                total = re.search(rf"\bTOTAL {name}:\s*([0-9]+)", output)
                if total:
                    result[f"{name.lower()}_bytes"] = int(total[1]) * 1024
        else:
            cpu = re.search(rf"^\s*\+?([0-9.]+)%\s+{pid}/{re.escape(identifier)}:", output, re.MULTILINE)
            if cpu:
                result["cpu_recent_percent"] = float(cpu[1])
    try:
        clock = shell("ps", "-p", str(pid), "-o", "PID,TIME", timeout=5).decode("ascii", errors="replace")
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return result
    match = re.search(rf"^\s*{pid}\s+([0-9:.\-]+)\s*$", clock, re.MULTILINE)
    if match:
        result.update(cpu_ms=ps_cpu_ms(match[1]), cpu_source="android:ps TIME")
    return result


def simulator_metrics(simctl, identifier):
    from contract import CommandError

    listings = None
    last_timeout = None
    for attempt, timeout_s in enumerate((14, 12)):
        try:
            listings = simctl("spawn", "launchctl", "list", timeout=timeout_s).decode("utf-8", errors="replace")
            break
        except subprocess.TimeoutExpired as exc:
            last_timeout = exc
            if attempt == 0:
                continue
    if listings is None:
        raise CommandError(
            "driver_timeout",
            f"Simulator launchctl list timed out while checking '{identifier}'.",
            504,
            details={
                "failed_stage": "simulator_launchctl_list",
                "id": identifier,
                "timeout_s": getattr(last_timeout, "timeout", 12),
            },
            retryable=True,
            retry_after_ms=500,
        ) from None
    process = re.search(rf"^(\d+)\s+-?\d+\s+UIKitApplication:{re.escape(identifier)}\[",
                        listings, re.MULTILINE)
    result = {"id": identifier, "running": process is not None, "source": "simulator:launchctl"}
    if process:
        pid = int(process[1])
        try:
            sample = mac_process(pid)
        except (OSError, subprocess.SubprocessError):
            result["pid"] = pid
            return result
        if sample is None:
            result["running"] = False
        else:
            result.update(sample, source="simulator:launchctl+macos:ps")
    return result
