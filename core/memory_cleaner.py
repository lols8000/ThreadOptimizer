"""Memory Cleaner adaptation. No timer, process queue, or implicit consent."""
from dataclasses import dataclass
from math import isfinite
import threading
import time

import psutil
import pywintypes

from core import file_cache, windows_cleanup as native
from core.observability import get_logger, log_runtime_sample
from core.windows_memory import MIB, executable_names

logger = get_logger("memory_cleaner")
COOLDOWN = 300
PREVIEW_TTL = 30
AUTO_THRESHOLD = 80
MAX_SAMPLE_GAP = 40


@dataclass
class RamStats:
    count: int = 0
    minimum: float = 100.0
    maximum: float = 0.0
    average: float = 0.0

    def add(self, percent):
        self.count += 1
        self.minimum = min(self.minimum, percent)
        self.maximum = max(self.maximum, percent)
        self.average += (percent - self.average) / self.count
        return {"ram_min_percent": self.minimum, "ram_max_percent": self.maximum,
                "ram_mean_percent": round(self.average, 2), "ram_samples": self.count}


def io_blocked(age, values, busy):
    if busy:
        return "disk"
    if age is None or not 0 <= age <= 10:
        return "no_counters"
    for key, limit in (("disk_read_latency_ms", 25), ("disk_write_latency_ms", 25),
                       ("page_reads_per_sec", 50)):
        value = values.get(key)
        if value is None or not isfinite(value) or value < 0:
            return "no_counters"
        if value >= limit:
            return "paging" if key == "page_reads_per_sec" else "disk"
    return None


@dataclass(frozen=True)
class Preview:
    action: str
    created: float
    target: native.Candidate | None
    session: threading.Event


class MemoryCleaner:
    """Serialize work with the diagnostic scan. Only the caller's fresh preview can be accepted."""

    def __init__(self, scan_lock, disk_guard, *, clock=time.monotonic):
        self.scan_lock = scan_lock
        self.disk_guard = disk_guard
        self.clock = clock
        self.excluded = lambda: set()
        self.on_result = None
        self._lock = threading.Lock()
        self._next_action = self._next_probe = 0
        self._session = None
        self._pending = None
        self._auto = None
        self._generation = 0
        self._reset_episode()

    def _reset_episode(self):
        self._generation += 1
        self._last = None
        self._streak = 0
        self._baseline = {}
        self._handled = False

    def begin(self, stop):
        with self._lock:
            self._session = stop
            self._pending = None
            self._reset_episode()

    def set_automatic(self, enabled):
        with self._lock:
            self._auto = object() if enabled is True else None
            self._reset_episode()
        logger.info("memory_trim_opt_in enabled=%s", enabled is True)

    def _active(self, session, consent=None):
        return (session is not None and session is self._session and not session.is_set()
                and (consent is None or consent is self._auto))

    def _guard(self, session, consent=None):
        if not self._active(session, consent):
            return "stopped"
        if self.clock() < self._next_action:
            return "cooldown"
        reason = self.disk_guard()
        if reason:
            return reason
        if "memclean.exe" in executable_names():
            return "memclean"
        if consent is not None:
            ram = psutil.virtual_memory().percent
            if not isfinite(ram) or ram < AUTO_THRESHOLD:
                return "recovered"
        if not self._active(session, consent):
            return "stopped"
        return self.disk_guard()

    def _report(self, action, result, automatic=False, **measurements):
        payload = dict(action=action, result=result, automatic=automatic, **measurements)
        log_runtime_sample("telemetry", event="memory_relief", **payload)
        if self.on_result:
            self.on_result(payload)

    def _submit(self, action, work, automatic=False):
        if not self.scan_lock.acquire(blocking=False):
            if not automatic:
                self._report(action, "busy")
            return False

        def run():
            try:
                work()
            except (OSError, pywintypes.error) as error:
                if automatic:
                    self._next_probe = self.clock() + 60
                code = getattr(error, "winerror", None)
                self._report(action, "permission" if code in (5, 1300, 1314) else "failed",
                             automatic, winerror=code)
            except Exception:
                if automatic:
                    self._next_probe = self.clock() + 60
                logger.exception("memory_relief_failed")
                self._report(action, "failed", automatic)
            finally:
                self.scan_lock.release()

        try:
            threading.Thread(target=run, name="memory-relief", daemon=True).start()
        except RuntimeError:
            self.scan_lock.release()
            self._report(action, "failed", automatic)
            return False
        return True

    def preview(self, action, show):
        if action not in ("trim", "file_cache"):
            raise ValueError("Unsupported memory operation")
        with self._lock:
            session = self._session

        def prepare():
            with self._lock:
                waiting = self._pending and self.clock() - self._pending.created <= PREVIEW_TTL
            if waiting:
                self._report(action, "busy")
                return
            reason = self._guard(session)
            if reason:
                self._report(action, reason)
                return
            target = None
            if action == "trim":
                target = max(native.candidates(self.excluded()), key=lambda p: p.rss, default=None)
                if target is None:
                    self._report(action, "no_target")
                    return
            with self._lock:
                if not self._active(session):
                    return
                self._pending = item = Preview(action, self.clock(), target, session)
            show(item)

        return self._submit(action, prepare)

    def confirm(self, item, accepted):
        with self._lock:
            if item is None or item is not self._pending:
                return False
            self._pending = None
        if accepted is not True:
            self._report(item.action, "cancelled")
            return False
        return self._submit(item.action, lambda: self._perform(item))

    def _perform(self, item, consent=None):
        automatic = consent is not None

        def guard():
            if not 0 <= self.clock() - item.created <= PREVIEW_TTL:
                return "expired"
            return self._guard(item.session, consent)

        reason = guard()
        if reason:
            self._report(item.action, reason, automatic)
            return
        before = psutil.virtual_memory().available
        if item.action == "trim" and item.target:
            status, delta = native.trim_one(item.target, self.excluded, guard)
        elif item.action == "file_cache" and not automatic:
            status, delta = file_cache.flush_file_cache(guard)
        else:
            raise ValueError("Invalid cleanup request")
        measurements = {}
        if status in ("applied", "unknown"):
            with self._lock:
                self._next_action = self.clock() + COOLDOWN
                self._handled = True
        if status == "applied":
            measurements["rss_decrease_mib"] = delta
            try:
                measurements["available_delta_mib"] = round((psutil.virtual_memory().available - before) / MIB, 1)
            except OSError:
                measurements["available_delta_mib"] = None
        self._report(item.action, status, automatic, **measurements)

    def observe(self, ram):
        """Use existing samples. Require sustained physical load and two quiet app snapshots."""
        now = self.clock()
        with self._lock:
            session, consent = self._session, self._auto
            if consent is None or not self._active(session):
                return
            if not isfinite(ram) or ram < AUTO_THRESHOLD:
                self._reset_episode()
                return
            if self._last is None or not 0 < now - self._last <= MAX_SAMPLE_GAP:
                self._streak = 0
                self._baseline = {}
            self._last = now
            self._streak += 1
            if (self._streak < 2 or self._handled or now < max(self._next_action, self._next_probe)
                    or self._pending and now - self._pending.created <= PREVIEW_TTL):
                return
            streak, generation = self._streak, self._generation

        def probe():
            reason = self._guard(session, consent)
            if reason:
                if reason != "stopped":
                    self._next_probe = self.clock() + (COOLDOWN if reason == "memclean" else 60)
                    self._report("trim", reason, True)
                return
            apps = native.candidates(self.excluded())
            with self._lock:
                if not self._active(session, consent) or self._last != now or self._generation != generation:
                    return
                previous = self._baseline
                self._baseline = {p.identity: (p.cpu_ticks, now) for p in apps}
            if streak < 3:
                return
            idle = []
            for app in apps:
                old = previous.get(app.identity)
                if (old and 10 <= now - old[1] <= MAX_SAMPLE_GAP
                        and 0 <= app.cpu_ticks - old[0] <= native.MAX_IDLE_CPU_TICKS):
                    idle.append(app)
            if not idle:
                self._next_probe = self.clock() + 30
                self._report("trim", "no_target", True)
                return
            target = max(idle, key=lambda p: p.rss)
            self._next_probe = self.clock() + 60
            self._perform(Preview("trim", now, target, session), consent)

        self._submit("trim", probe, automatic=True)
