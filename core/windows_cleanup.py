"""One-shot Windows operations. Call only on a dedicated worker after an explicit opt-in."""
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
from itertools import islice
import os
from pathlib import PureWindowsPath
import time

import pywintypes
import win32api
import win32con
import win32gui
import win32process
import win32security
import win32ts

from core.optimizer import SYSTEM_EXCLUDE
from core.windows_memory import MIB, QUERY_LIMITED, _api, _Counters, _memory, _times, process_images

SET_QUOTA = 0x0100
MIN_RSS = 128 * MIB
MAX_WINDOWS_PIDS = 64
MAX_BATCH = 8
BATCH_IDLE_TICKS = 100_000  # 10 ms of CPU during the quiet window.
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


def _desktop():
    """Return the window sets once. A locked desktop or a focus change fails closed."""
    minimized, visible = set(), set()

    def visit(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            (minimized if win32gui.IsIconic(hwnd) else visible).add(pid)
        return True

    win32gui.EnumWindows(visit, None)
    focus = win32gui.GetForegroundWindow()
    foreground = win32process.GetWindowThreadProcessId(focus)[1] if focus else None
    return minimized, visible, foreground


def _minimized():
    minimized, visible, foreground = _desktop()
    if not foreground:
        return set()
    return minimized - visible - {0, 4, foreground, os.getpid()}


def _background_exclusions(excluded):
    _, visible, foreground = _desktop()
    if not foreground:
        return None
    # Protect browser/render workers sharing the name of a visible program.
    blocked = visible | {foreground, os.getpid(), 0, 4}
    names = PROTECTED.union(excluded)
    images = process_images()
    if foreground not in images or "memclean.exe" in images.values():
        return None
    names.update(images[pid] for pid in blocked if pid in images)
    return blocked, names, images


def background_candidates(excluded, cancelled):
    """Read-only, bounded snapshot. Select only quiet processes from this logon session."""
    state = _background_exclusions(excluded)
    if not state:
        return ()
    blocked, protected, images = state
    owner = _owner(win32api.GetCurrentProcess())
    session = win32ts.ProcessIdToSessionId(os.getpid())
    deadline = time.monotonic() + 0.2
    options = []
    for pid, name in islice(images.items(), 512):
        if cancelled() or time.monotonic() >= deadline:
            break
        if pid in blocked or name in protected:
            continue
        try:
            if win32ts.ProcessIdToSessionId(pid) != session:
                continue
            handle = win32api.OpenProcess(QUERY_LIMITED, False, pid)
            try:
                counters = _Counters(size=ct.sizeof(_Counters))
                if _memory(int(handle), ct.byref(counters), counters.size) and counters.rss >= MIN_RSS:
                    item = _inspect(pid, handle, protected, owner)
                    if item and item.name == name:
                        options.append(item)
            finally:
                handle.Close()
        except (pywintypes.error, OSError):
            continue
    options.sort(key=lambda item: item.rss, reverse=True)
    return tuple(options[:MAX_BATCH])


def _still_background(target, excluded):
    state = _background_exclusions(excluded)
    if not state:
        return False
    blocked, names, images = state
    return (target.pid not in blocked and target.name not in names
            and images.get(target.pid) == target.name
            and win32ts.ProcessIdToSessionId(target.pid) == win32ts.ProcessIdToSessionId(os.getpid()))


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


def trim_one(target, excluded, guard, *, background=False):
    """Check creation time and act on the very same handle, even if Windows recycles a PID."""
    handle = win32api.OpenProcess(QUERY_LIMITED | SET_QUOTA, False, target.pid)
    try:
        budget = BATCH_IDLE_TICKS if background else MAX_IDLE_CPU_TICKS
        current = _inspect(target.pid, handle, PROTECTED.union(excluded()), _owner(win32api.GetCurrentProcess()))
        if (not current or current.identity != target.identity or current.name != target.name
                or not 0 <= current.cpu_ticks - target.cpu_ticks <= budget):
            return "changed", None
        if background and not _still_background(current, excluded()):
            return "changed", None
        reason = guard()
        if reason:
            return reason, None
        if not background and (current.pid not in _minimized() or current.name in excluded()):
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
