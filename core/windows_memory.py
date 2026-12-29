"""Read-only Windows process measurements with one handle per process."""
import ctypes as ct
from ctypes import wintypes as wt
from dataclasses import dataclass
import os
import time

import psutil
import win32pdh

TH32CS_SNAPPROCESS = 2
QUERY_LIMITED = 0x1000
INVALID_HANDLE = ct.c_void_p(-1).value
MIB = 1048576


class _Entry(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD), ("usage", wt.DWORD), ("pid", wt.DWORD),
        ("heap", ct.c_size_t), ("module", wt.DWORD), ("threads", wt.DWORD),
        ("parent", wt.DWORD), ("base_priority", wt.LONG), ("flags", wt.DWORD),
        ("image", wt.WCHAR * 260),
    ]


class _Counters(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD), ("faults", wt.DWORD), ("peak_rss", ct.c_size_t),
        ("rss", ct.c_size_t), ("peak_paged", ct.c_size_t), ("paged", ct.c_size_t),
        ("peak_nonpaged", ct.c_size_t), ("nonpaged", ct.c_size_t),
        ("pagefile", ct.c_size_t), ("peak_pagefile", ct.c_size_t), ("private", ct.c_size_t),
    ]


_kernel = ct.WinDLL("kernel32", use_last_error=True)


def _api(name, result, *arguments):
    fn = getattr(_kernel, name)
    fn.argtypes = arguments
    fn.restype = result
    return fn


_snapshot = _api("CreateToolhelp32Snapshot", wt.HANDLE, wt.DWORD, wt.DWORD)
_first = _api("Process32FirstW", wt.BOOL, wt.HANDLE, ct.POINTER(_Entry))
_next = _api("Process32NextW", wt.BOOL, wt.HANDLE, ct.POINTER(_Entry))
_open = _api("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_close = _api("CloseHandle", wt.BOOL, wt.HANDLE)
_memory = _api("K32GetProcessMemoryInfo", wt.BOOL, wt.HANDLE, ct.POINTER(_Counters), wt.DWORD)
_times = _api("GetProcessTimes", wt.BOOL, wt.HANDLE, *([ct.POINTER(wt.FILETIME)] * 4))


@dataclass
class ScanStats:
    scanned: int = 0
    denied: int = 0
    unavailable: int = 0
    vm_fallbacks: int = 0
    truncated: bool = False
    reason: str = ""


def executable_names():
    return set(process_images().values())


def process_images():
    """Read a single snapshot for the selector, without opening or caching processes."""
    snapshot = _snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, INVALID_HANDLE):
        raise ct.WinError(ct.get_last_error())
    try:
        names = {}
        entry = _Entry(size=ct.sizeof(_Entry))
        advance = _first
        while advance(snapshot, ct.byref(entry)):
            advance = _next
            name = entry.image.lower()
            if name.endswith(".exe"):
                names[entry.pid] = name
        if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ct.WinError(ct.get_last_error())
        return names
    finally:
        _close(snapshot)


def process_memory(stats, *, deadline, limit, cancelled, clock=time.monotonic):
    """Skip protected processes instead of querying the entire OS for each denied PID."""
    snapshot = _snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot in (None, INVALID_HANDLE):
        raise ct.WinError(ct.get_last_error())
    try:
        entry = _Entry(size=ct.sizeof(_Entry))
        counters = _Counters(size=ct.sizeof(_Counters))
        created, ended, kernel, user = (wt.FILETIME() for _ in range(4))
        advance = _first
        while advance(snapshot, ct.byref(entry)):
            advance = _next
            if cancelled() or stats.scanned >= limit or clock() >= deadline:
                stats.truncated = True
                stats.reason = "cancelled" if cancelled() else "limit" if stats.scanned >= limit else "budget"
                break
            if entry.pid == 0:
                continue
            stats.scanned += 1
            handle = _open(QUERY_LIMITED, False, entry.pid)
            if not handle:
                # On Windows the virtual machine has no normal queryable handle.
                # psutil can read its accounting data through the system snapshot.
                if entry.image.lower() in ("vmmem", "vmmemwsl") and stats.vm_fallbacks < 2:
                    stats.vm_fallbacks += 1
                    try:
                        vm = psutil.Process(entry.pid)
                        if vm.name().lower() == entry.image.lower():
                            info = vm.memory_info()
                            yield (entry.pid, entry.image.lower(), vm.create_time(),
                                   info.private, info.rss, info.num_page_faults)
                            continue
                    except (psutil.Error, OSError, AttributeError):
                        pass
                    stats.unavailable += 1
                elif ct.get_last_error() == 5:
                    stats.denied += 1
                else:
                    stats.unavailable += 1
                continue
            try:
                if not _memory(handle, ct.byref(counters), counters.size):
                    if ct.get_last_error() == 5:
                        stats.denied += 1
                    else:
                        stats.unavailable += 1
                    continue
                birth = None
                if _times(handle, ct.byref(created), ct.byref(ended), ct.byref(kernel), ct.byref(user)):
                    birth = (created.dwHighDateTime << 32) | created.dwLowDateTime
                row = (entry.pid, entry.image.lower(), birth, counters.private, counters.rss, counters.faults)
            finally:
                _close(handle)
            yield row
        else:
            if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise ct.WinError(ct.get_last_error())
    finally:
        _close(snapshot)


class PagingCounters:
    """Reuse one localized PDH query on a background thread. First rate needs two reads."""
    PATHS = {
        "dpc_percent": r"\Processor(_Total)\% DPC Time",
        "interrupt_percent": r"\Processor(_Total)\% Interrupt Time",
        "swap_percent": r"\Paging File(_Total)\% Usage",
        "pages_input_per_sec": r"\Memory\Pages Input/sec",
        "pages_output_per_sec": r"\Memory\Pages Output/sec",
        "page_reads_per_sec": r"\Memory\Page Reads/sec",
        "disk_read_latency_ms": r"\PhysicalDisk(_Total)\Avg. Disk sec/Read",
        "disk_write_latency_ms": r"\PhysicalDisk(_Total)\Avg. Disk sec/Write",
        "disk_queue_avg": r"\PhysicalDisk(_Total)\Avg. Disk Queue Length",
        "disk_transfers_per_sec": r"\PhysicalDisk(_Total)\Disk Transfers/sec",
    }

    def __init__(self):
        drive = os.environ.get("SystemDrive", "")
        self.paths = dict(self.PATHS)
        if len(drive) == 2 and drive[0].isalpha() and drive[1] == ":":
            self.paths.update({
                "system_read_latency_ms": rf"\LogicalDisk({drive})\Avg. Disk sec/Read",
                "system_write_latency_ms": rf"\LogicalDisk({drive})\Avg. Disk sec/Write",
            })
        self.query = None
        self.handles = {}
        self.primed = False

    def collect(self):
        if self.query is None:
            self.query = win32pdh.OpenQuery()
            for key, path in self.paths.items():
                try:
                    self.handles[key] = win32pdh.AddEnglishCounter(self.query, path)
                except (win32pdh.error, win32pdh.counter_status_error):
                    continue
        values = dict.fromkeys(self.paths)
        if not self.handles:
            return values
        win32pdh.CollectQueryData(self.query)
        for key, handle in self.handles.items():
            if not self.primed and key != "swap_percent":
                continue
            try:
                _, value = win32pdh.GetFormattedCounterValue(handle, win32pdh.PDH_FMT_DOUBLE)
                values[key] = round(value * (1000 if key.endswith("_ms") else 1), 2)
            except (win32pdh.error, win32pdh.counter_status_error):
                continue
        self.primed = True
        return values

    def close(self):
        if self.query is not None:
            win32pdh.CloseQuery(self.query)
            self.query = None
            self.handles.clear()
            self.primed = False
