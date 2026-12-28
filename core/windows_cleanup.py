"""One-shot Windows operations. Call only on a dedicated worker after an explicit opt-in."""
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import os
from pathlib import PureWindowsPath
import time

import pywintypes
import win32api
import win32con
import win32gui
import win32process
import win32security

from core.optimizer import SYSTEM_EXCLUDE
from core.windows_memory import MIB, QUERY_LIMITED, _api, _Counters, _memory, _times

SET_QUOTA = 0x0100
MIN_RSS = 128 * MIB
MAX_WINDOWS_PIDS = 64
MAX_IDLE_CPU_TICKS = 1_000_000  # 100 ms of CPU between observations.
PROTECTED = SYSTEM_EXCLUDE | {
    "memclean.exe", "registry", "winlogon.exe", "securityhealthsystray.exe",
    "msmpeng.exe", "vmwp.exe", "vmmem", "vmmemwsl", "wslhost.exe",
}
_image = _api("QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
_critical = _api("IsProcessCritical", wt.BOOL, wt.HANDLE, ct.POINTER(wt.BOOL))
_trim = _api("K32EmptyWorkingSet", wt.BOOL, wt.HANDLE)


@dataclass(frozen=True)
class Candidate:
    pid: int
    birth: int
    name: str
    rss: int
    cpu_ticks: int

    @property
    def identity(self):
        return self.pid, self.birth


def _owner(handle):
    token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def _minimized():
    """Only desktop apps with at least one visible window and all visible windows minimized."""
    minimized, visible = set(), set()

    def visit(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            (minimized if win32gui.IsIconic(hwnd) else visible).add(pid)
        return True

    win32gui.EnumWindows(visit, None)
    focus = win32gui.GetForegroundWindow()
    if not focus:
        return set()
    foreground = win32process.GetWindowThreadProcessId(focus)[1]
    return minimized - visible - {0, 4, foreground, os.getpid()}


def _ticks(value):
    return (value.dwHighDateTime << 32) | value.dwLowDateTime


def _inspect(pid, handle, protected, owner):
    native = int(handle)
    critical = wt.BOOL()
    if not _critical(native, ct.byref(critical)) or critical.value or _owner(handle) != owner:
        return None
    path = ct.create_unicode_buffer(1024)
    length = wt.DWORD(len(path))
    if not _image(native, 0, path, ct.byref(length)):
        return None
    image = PureWindowsPath(path.value)
    name = image.name.casefold()
    if (not name.endswith(".exe") or name.startswith("threadoptimizer") or name in protected
            or image.is_relative_to(PureWindowsPath(win32api.GetWindowsDirectory()))):
        return None
    counters = _Counters(size=ct.sizeof(_Counters))
    times = [wt.FILETIME() for _ in range(4)]
    if not _memory(native, ct.byref(counters), counters.size) or counters.rss < MIN_RSS:
        return None
    if not _times(native, *(ct.byref(t) for t in times)):
        return None
    return Candidate(pid, _ticks(times[0]), name, counters.rss, _ticks(times[2]) + _ticks(times[3]))


def candidates(excluded):
    """Bound the number of read-only handles. Never request SET_QUOTA during preview."""
    owner = _owner(win32api.GetCurrentProcess())
    protected = PROTECTED.union(excluded)
    result = []
    deadline = time.monotonic() + 0.2
    for pid in sorted(_minimized())[:MAX_WINDOWS_PIDS]:
        if time.monotonic() >= deadline:
            break
        try:
            handle = win32api.OpenProcess(QUERY_LIMITED, False, pid)
            try:
                item = _inspect(pid, handle, protected, owner)
                if item:
                    result.append(item)
            finally:
                handle.Close()
        except (pywintypes.error, OSError):
            continue
    return result


def trim_one(target, excluded, guard):
    """Check creation time and act on the very same handle, even if Windows recycles a PID."""
    handle = win32api.OpenProcess(QUERY_LIMITED | SET_QUOTA, False, target.pid)
    try:
        current = _inspect(target.pid, handle, PROTECTED.union(excluded()), _owner(win32api.GetCurrentProcess()))
        if (not current or current.identity != target.identity or current.name != target.name
                or not 0 <= current.cpu_ticks - target.cpu_ticks <= MAX_IDLE_CPU_TICKS):
            return "changed", None
        reason = guard()
        if reason:
            return reason, None
        if current.pid not in _minimized() or current.name in excluded():
            return "changed", None
        if not _trim(int(handle)):
            raise ct.WinError(ct.get_last_error())
        after = _Counters(size=ct.sizeof(_Counters))
        delta = None
        if _memory(int(handle), ct.byref(after), after.size):
            delta = round((current.rss - after.rss) / MIB, 1)
        return "applied", delta
    finally:
        handle.Close()
