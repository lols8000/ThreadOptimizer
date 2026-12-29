import ctypes
from ctypes import wintypes
import hashlib
import threading
import time
import psutil
import win32pdh

from core.disk_policy import DiskPolicy, POLL_SECONDS, STALE_SECONDS, latency_ms
from core.memory_cleaner import MemoryCleaner, RamStats, io_blocked
from core.memory_policy import PressurePolicy
from core.windows_memory import MIB, PagingCounters, ScanStats, process_memory

from core.observability import get_logger, log_runtime_sample

TELEMETRY_INTERVAL_SECONDS = 15.0
DIAGNOSTIC_BUDGET_MS = 350.0
MAX_DIAGNOSTIC_PROCESSES = 512
MIN_VALID_CPU_WINDOW_SECONDS = 1.0

logger = get_logger("auto_purge")


class PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("CommitTotal", ctypes.c_size_t),
        ("CommitLimit", ctypes.c_size_t),
        ("CommitPeak", ctypes.c_size_t),
        ("PhysicalTotal", ctypes.c_size_t),
        ("PhysicalAvailable", ctypes.c_size_t),
        ("SystemCache", ctypes.c_size_t),
        ("KernelTotal", ctypes.c_size_t),
        ("KernelPaged", ctypes.c_size_t),
        ("KernelNonpaged", ctypes.c_size_t),
        ("PageSize", ctypes.c_size_t),
        ("HandleCount", wintypes.DWORD),
        ("ProcessCount", wintypes.DWORD),
        ("ThreadCount", wintypes.DWORD),
    ]


def get_windows_performance_info() -> dict:
    """Query native Win32 K32GetPerformanceInfo for commit and system cache metrics.
    Unsupported or failed counters return None, never synthetic zeros."""
    try:
        info = PERFORMANCE_INFORMATION()
        info.cb = ctypes.sizeof(PERFORMANCE_INFORMATION)
        kernel32 = ctypes.windll.kernel32
        fn = getattr(kernel32, "K32GetPerformanceInfo", None)
        if fn is None:
            psapi = ctypes.windll.psapi
            fn = getattr(psapi, "GetPerformanceInfo", None)
        if fn is None or not fn(ctypes.byref(info), info.cb) or not info.PageSize:
            raise OSError("GetPerformanceInfo unavailable")
        page_size = info.PageSize
        mib = 1048576.0
        commit_total_mib = round((info.CommitTotal * page_size) / mib, 1)
        commit_limit_mib = round((info.CommitLimit * page_size) / mib, 1) if info.CommitLimit else None
        commit_peak_mib = round((info.CommitPeak * page_size) / mib, 1) if info.CommitPeak else None
        commit_percent = (
            round((info.CommitTotal / info.CommitLimit) * 100.0, 2)
            if info.CommitLimit
            else None
        )
        return {
            "commit_total_mib": commit_total_mib,
            "commit_limit_mib": commit_limit_mib,
            "commit_peak_mib": commit_peak_mib,
            "commit_percent": commit_percent,
            "system_cache_mib": round((info.SystemCache * page_size) / mib, 1),
            "kernel_paged_mib": round((info.KernelPaged * page_size) / mib, 1),
            "kernel_nonpaged_mib": round((info.KernelNonpaged * page_size) / mib, 1),
        }
    except Exception:
        return {
            "commit_total_mib": None,
            "commit_limit_mib": None,
            "commit_peak_mib": None,
            "commit_percent": None,
            "system_cache_mib": None,
            "kernel_paged_mib": None,
            "kernel_nonpaged_mib": None,
        }


def _anonymize_instance(pid: int, create_time: float | None) -> str:
    raw = f"{pid}:{create_time if create_time is not None else 'na'}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


class AutoPurgeWorker:
    """Keep the 15-second sampler independent of slow process and paging counters."""

    def __init__(
        self, optimizer=None, get_current_cluster_callback=None, notify_callback=None, *,
        detailed_diagnostic_enabled=True, clock=time.perf_counter,
        maintenance_callback=None, pressure_callback=None, disk_callback=None,
    ):
        self.optimizer = optimizer
        self.notify_callback = notify_callback
        self.maintenance_callback = maintenance_callback
        self.pressure_callback = pressure_callback
        self.detailed_diagnostic_enabled = detailed_diagnostic_enabled
        self.auto_cleanup_enabled = True
        self._clock = clock
        self._policy = PressurePolicy()
        self._scan_lock = threading.Lock()
        self.cleaner = MemoryCleaner(self._scan_lock, self._cleanup_blocked)
        self.ram_stats = RamStats()
        self.on_memory_sample = None
        self._diagnostic_thread = None
        self._stop_event = threading.Event()
        self.disk_callback = disk_callback
        self.disk_busy = self.interrupt_busy = False
        self._paging_lock = threading.Lock()
        self._peak_ms = None
        self._interrupt_until = 0
        self._interrupt_peaks = {}
        self._io_block_until = 0
        self._paging_thread = None
        self._paging_generation = None
        self._paging = None
        self.running = False
        self.worker_thread = None

    @property
    def _in_pressure_episode(self):
        return self._policy.state.active

    def start(self):
        if self.running:
            return True
        if self.worker_thread and self.worker_thread.is_alive():
            logger.warning("telemetry_restart_deferred reason=worker_stopping")
            return False
        with self._paging_lock:
            self._stop_event = threading.Event()
            self._paging = self._peak_ms = None
            self._interrupt_until = 0
            self._interrupt_peaks.clear()
            self._io_block_until = 0
            self.disk_busy = self.interrupt_busy = False
        self._policy = PressurePolicy()
        self.ram_stats = RamStats()
        self.cleaner.begin(self._stop_event)
        self.running = True
        self.worker_thread = threading.Thread(target=self._run, name="runtime-telemetry", daemon=True)
        self.worker_thread.start()
        logger.info("telemetry_worker_started interval_seconds=%s auto_cleanup=%s",
                    TELEMETRY_INTERVAL_SECONDS, self.auto_cleanup_enabled)
        return True

    def stop(self, *, wait=True):
        self.running = False
        self._stop_event.set()
        if wait and self.worker_thread:
            self.worker_thread.join(timeout=0.25)
        logger.info("telemetry_stop_requested")

    def _publish_disk(self, active, latency, reason, *, interrupts=False):
        # Keep the two causes distinct in telemetry. Wake the controller only on a state change.
        previous = self.disk_busy or self.interrupt_busy
        if self.disk_busy != active:
            self.disk_busy = active
            logger.info("disk_pressure_transition active=%s latency_ms=%s reason=%s", active, latency, reason)
        if self.interrupt_busy != interrupts:
            self.interrupt_busy = interrupts
            logger.info("interrupt_guard_transition active=%s", interrupts)
        if self.disk_callback and previous != (active or interrupts):
            self.disk_callback(active or interrupts)

    def _track_interrupts(self, now, values):
        # Aggregate PDH percentages are a load guard, never a per-driver diagnosis.
        for name in ("dpc", "interrupt"):
            value = values.get(name + "_percent")
            if value is None or not 0 <= value <= 100:
                continue
            key = name + "_peak_percent"
            self._interrupt_peaks[key] = max(value, self._interrupt_peaks.get(key, 0))
            if value >= 5:
                self._interrupt_until = now + 30
        return now < self._interrupt_until

    def _read_paging(self, stop):
        counters = PagingCounters()
        policy = DiskPolicy()
        retry = 5
        try:
            while not stop.is_set():
                try:
                    values = counters.collect()
                except (win32pdh.error, win32pdh.counter_status_error, OSError):
                    if retry == 5:
                        logger.warning("paging_counters_unavailable")
                    counters.close()
                    if stop.wait(retry):
                        return
                    retry = min(60, retry * 2)
                    continue
                retry = 5
                now = time.monotonic()
                latency = latency_ms(values)
                active = policy.observe(now, latency)
                with self._paging_lock:
                    if stop.is_set() or stop is not self._stop_event:
                        return
                    self._paging = (now, values)
                    if latency is not None and latency >= 50:
                        self._io_block_until = now + 15
                    if latency is not None and (self._peak_ms is None or latency > self._peak_ms):
                        self._peak_ms = latency
                    interrupts = self._track_interrupts(now, values)
                    reason = "latency" if latency is not None else "unavailable"
                    self._publish_disk(active, latency, reason, interrupts=interrupts)
                if stop.wait(POLL_SECONDS):
                    break
        finally:
            counters.close()

    def _cleanup_blocked(self):
        # Read the newest counters without consuming the interval peak or starting PDH.
        with self._paging_lock:
            if not self.running or not self._paging:
                return "no_counters"
            timestamp, values = self._paging
            now = time.monotonic()
            if now < self._interrupt_until:
                return "interrupts"
            if now < self._io_block_until:
                return "disk"
            return io_blocked(now - timestamp, values, self.disk_busy)

    def _latest_paging(self):
        # Never wait on PDH. A previous session may still be finishing a read.
        if (self.running and self._paging_generation is not self._stop_event
                and (not self._paging_thread or not self._paging_thread.is_alive())):
            self._paging_generation = self._stop_event
            self._paging_thread = threading.Thread(
                target=self._read_paging, args=(self._stop_event,),
                name="paging-counters", daemon=True,
            )
            self._paging_thread.start()
        with self._paging_lock:
            now = time.monotonic()
            peak, self._peak_ms = self._peak_ms, None
            peaks, self._interrupt_peaks = self._interrupt_peaks, {}
            if self._paging:
                timestamp, values = self._paging
                age = now - timestamp
                if 0 <= age <= STALE_SECONDS:
                    return dict(values, paging_age_seconds=round(age, 2), disk_peak_ms=peak,
                                disk_pressure=self.disk_busy, interrupt_guard=now < self._interrupt_until,
                                **peaks)
            self._publish_disk(False, None, "expired", interrupts=now < self._interrupt_until)
        return dict.fromkeys((*PagingCounters.PATHS, "paging_age_seconds", "disk_peak_ms",
                              "system_read_latency_ms", "system_write_latency_ms")) | {
            "disk_pressure": self.disk_busy, "interrupt_guard": now < self._interrupt_until, **peaks,
        }

    def collect_memory_pressure_diagnostic(self, own_process=None, *, stop=None, state=None):
        """Serialize manual and automatic scans. Never queue a second expensive enumeration."""
        if not self._scan_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            return self._diagnose(own_process, stop, state)
        finally:
            self._scan_lock.release()

    def _diagnose(self, own_process, stop, state):
        started = time.monotonic()
        deadline = started + DIAGNOSTIC_BUDGET_MS / 1000
        stats = ScanStats()
        totals = {}
        top = []

        def cancelled():
            return ((stop is not None and stop.is_set()) or
                    (state is not None and (self.disk_busy or self.interrupt_busy)))

        try:
            for pid, name, birth, private, rss, faults in process_memory(
                stats, limit=MAX_DIAGNOSTIC_PROCESSES, deadline=deadline,
                cancelled=cancelled,
            ):
                count, priv_sum, rss_sum = totals.get(name, (0, 0, 0))
                totals[name] = count + 1, priv_sum + private, rss_sum + rss
                if len(top) < 5 or private > top[-1][0]:
                    top.append((private, name, pid, birth, rss, faults))
                    top.sort(key=lambda item: item[0], reverse=True)
                    del top[5:]
        except OSError as exc:
            stats.truncated = True
            stats.reason = "snapshot_failed"
            logger.warning("memory_snapshot_failed winerror=%s", getattr(exc, "winerror", None))
        if cancelled() or stats.reason == "cancelled":
            return {"cancelled": True}
        apps = [
            {"name": name, "process_count": count, "total_private_mib": round(priv / MIB, 1),
             "total_rss_mib": round(rss / MIB, 1)}
            for name, (count, priv, rss) in sorted(totals.items(), key=lambda pair: pair[1][1], reverse=True)[:5]
        ]
        consumers = [
            {"name": name, "instance": _anonymize_instance(pid, birth) if birth is not None else None,
             "private_mib": round(priv / MIB, 1), "rss_mib": round(rss / MIB, 1), "page_faults": faults}
            for priv, name, pid, birth, rss, faults in top
        ]
        try:
            own = own_process.memory_info() if own_process else None
        except (psutil.Error, OSError):
            own = None
        elapsed = round((time.monotonic() - started) * 1000, 2)
        payload = {
            "event": "memory_pressure_diagnostic", "reason": state.reason if state else "manual",
            "consecutive_pressure_samples": state.streak if state else 0,
            "top_consumers": consumers, "top_apps_total": apps,
            "processes_scanned": stats.scanned, "access_denied_count": stats.denied,
            "unavailable_count": stats.unavailable, "scan_truncated": stats.truncated,
            "scan_reason": stats.reason, "scan_duration_ms": elapsed,
            "monitor_private_mib": round(own.private / MIB, 1) if getattr(own, "private", None) is not None else None,
            "monitor_page_faults": getattr(own, "num_page_faults", None),
            **get_windows_performance_info(),
        }
        if not stop or not stop.is_set():
            log_runtime_sample("telemetry", **payload)
            if state and apps and self.notify_callback and self._policy.state.active:
                incomplete = stats.truncated or stats.denied or stats.unavailable
                self.notify_callback(
                    f"Maior entre os medidos{' (parcial)' if incomplete else ''} • "
                    f"{apps[0]['name'][:26]} • {apps[0]['total_private_mib']:.0f} MiB privados"
                )
        return payload

    def _request_diagnostic(self, proc, state):
        if self._diagnostic_thread and self._diagnostic_thread.is_alive():
            return
        stop = self._stop_event

        def collect():
            try:
                self.collect_memory_pressure_diagnostic(proc, stop=stop, state=state)
            except Exception:
                logger.exception("memory_diagnostic_failed")

        self._diagnostic_thread = threading.Thread(target=collect, name="memory-scan", daemon=True)
        self._diagnostic_thread.start()

    def _update_pressure_state(self, ram_percent, now, own_process=None, *, commit=None,
                               available_mib=None, headroom_mib=None):
        old = self._policy.state
        state = self._policy.evaluate(
            now, ram_percent, commit, available_mib=available_mib, headroom_mib=headroom_mib,
            diagnostics=self.detailed_diagnostic_enabled and not (self.disk_busy or self.interrupt_busy),
            cleanup=self.auto_cleanup_enabled,
        )
        if state.active != old.active or state.critical != old.critical:
            logger.log(30 if state.active else 20,
                       "memory_pressure_transition active=%s critical=%s reason=%s ram=%.1f commit=%s",
                       state.active, state.critical, state.reason, ram_percent, commit)
        if self.pressure_callback:
            self.pressure_callback(state, ram_percent, commit, headroom_mib)
        if self.maintenance_callback:
            self.maintenance_callback(state)
        if state.diagnose and not (self.disk_busy or self.interrupt_busy):
            self._request_diagnostic(own_process, state)
        return state.active

    def _run(self):
        logical_cores = (
            getattr(self.optimizer, "logical_cores", None)
            or (psutil.cpu_count(logical=True) if hasattr(psutil, "cpu_count") else None)
            or 1
        )

        warmup_started = self._clock()
        process = psutil.Process()
        process.cpu_percent(interval=None)
        psutil.cpu_percent(interval=None)
        last_sample_clock = self._clock()
        warmup_duration_ms = round((last_sample_clock - warmup_started) * 1000.0, 2)
        sample_index = 0

        while self.running and not self._stop_event.is_set():
            try:
                started = self._clock()
                actual_interval = started - last_sample_clock
                last_sample_clock = started
                is_warmup_sample = (sample_index == 0) and (actual_interval < MIN_VALID_CPU_WINDOW_SECONDS)

                memory = psutil.virtual_memory()
                paging = self._latest_paging()
                raw_global_cpu = psutil.cpu_percent(interval=None)
                raw_proc_cpu = process.cpu_percent(interval=None)
                own_memory = process.memory_info()
                io = process.io_counters() if hasattr(process, "io_counters") else None
                perf_info = get_windows_performance_info()

                private_bytes = getattr(own_memory, "private", None)
                process_private_mib = (
                    round(private_bytes / 1048576.0, 1)
                    if private_bytes is not None
                    else None
                )

                # Separate warmup counter priming from steady-state CPU percentages
                if is_warmup_sample:
                    cpu_val = None
                    proc_cpu_val = None
                    proc_cpu_norm = None
                else:
                    cpu_val = round(raw_global_cpu, 2) if raw_global_cpu is not None else None
                    proc_cpu_val = round(raw_proc_cpu, 2) if raw_proc_cpu is not None else None
                    proc_cpu_norm = (
                        round(raw_proc_cpu / max(1, logical_cores), 3)
                        if raw_proc_cpu is not None
                        else None
                    )

                try:
                    handles = process.num_handles() if hasattr(process, "num_handles") else None
                except (psutil.Error, OSError):
                    handles = None

                limit = perf_info["commit_limit_mib"]
                total = perf_info["commit_total_mib"]
                headroom = round(limit - total, 1) if limit and total is not None else None
                pressure = self._update_pressure_state(
                    memory.percent, started, own_process=process,
                    commit=perf_info["commit_percent"], available_mib=memory.available / MIB,
                    headroom_mib=headroom,
                )

                sample_payload = {
                    "event": "runtime_sample",
                    "interval_seconds": TELEMETRY_INTERVAL_SECONDS,
                    "actual_interval_seconds": round(actual_interval, 3),
                    "warmup": is_warmup_sample,
                    "cpu_count_logical": logical_cores,
                    "cpu_percent": cpu_val,
                    "process_cpu_percent": proc_cpu_val,
                    "process_cpu_percent_normalized": proc_cpu_norm,
                    "ram_percent": round(memory.percent, 2),
                    **self.ram_stats.add(memory.percent),
                    "ram_available_mib": round(memory.available / 1048576.0, 1),
                    "ram_used_mib": round(memory.used / MIB, 1),
                    "ram_total_mib": round(memory.total / MIB, 1) if hasattr(memory, "total") else None,
                    **paging,
                    "commit_available_mib": headroom,
                    "pressure_reason": self._policy.state.reason,
                    "critical": self._policy.state.critical,
                    "commit_percent": perf_info["commit_percent"],
                    "commit_total_mib": perf_info["commit_total_mib"],
                    "commit_limit_mib": perf_info["commit_limit_mib"],
                    "system_cache_mib": perf_info["system_cache_mib"],
                    "kernel_paged_mib": perf_info.get("kernel_paged_mib"),
                    "kernel_nonpaged_mib": perf_info.get("kernel_nonpaged_mib"),
                    "process_rss_mib": round(own_memory.rss / 1048576.0, 1),
                    "process_private_mib": process_private_mib,
                    "process_threads": process.num_threads(),
                    "process_handles": handles,
                    "process_read_bytes": getattr(io, "read_bytes", None),
                    "process_write_bytes": getattr(io, "write_bytes", None),
                    "sample_duration_ms": round((self._clock() - started) * 1000.0, 2),
                    "memory_pressure": pressure,
                }
                if is_warmup_sample:
                    sample_payload["warmup_duration_ms"] = warmup_duration_ms

                log_runtime_sample("telemetry", **sample_payload)
                sample_index += 1
                if self.on_memory_sample:
                    self.on_memory_sample(sample_payload)
                # A stalled sample is not a valid trigger. The next normal tick can retry.
                if sample_payload["sample_duration_ms"] < 1000 and not is_warmup_sample:
                    self.cleaner.observe(memory.percent)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                logger.exception("telemetry_process_sample_failed")
            except Exception:
                logger.exception("telemetry_sample_failed")
            self._stop_event.wait(TELEMETRY_INTERVAL_SECONDS)
        logger.info("telemetry_worker_stopped")
