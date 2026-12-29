"""Memory relief driven by existing telemetry, with separate revocable user choices."""
from dataclasses import dataclass, replace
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
class Schedule:
    batch_high: bool = False
    batch_timer: bool = False
    cache_high: bool = False
    cache_timer: bool = False

    def __post_init__(self):
        if any(type(value) is not bool for value in vars(self).values()):
            raise ValueError("Expected explicit boolean cleanup options")

    @property
    def enabled(self):
        return any(vars(self).values())

    def due(self, ram, now, last):
        for action, high, timer in (("batch", self.batch_high, self.batch_timer),
                                    ("file_cache", self.cache_high, self.cache_timer)):
            if timer and now >= last[action] + COOLDOWN:
                yield action, "timer"
            elif high and ram > AUTO_THRESHOLD:
                yield action, "high"


@dataclass(frozen=True)
class Trigger:
    schedule: Schedule
    action: str
    source: str


@dataclass(frozen=True)
class Preview:
    action: str
    created: float
    target: native.Candidate | None
    session: threading.Event
    targets: tuple[native.Candidate, ...] = ()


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
        self._schedule = Schedule()
        self._last_run = {"batch": 0, "file_cache": 0}
        self._until = self._last_run.copy()
        self._generation = 0
        self._reset_episode()

    def _reset_episode(self):
        self._generation += 1
        self._last = None
        self._streak = 0
        self._baseline = {}
        self._handled = False
        self._misses = 0

    def begin(self, stop):
        with self._lock:
            self._session = stop
            self._last_run = dict.fromkeys(self._last_run, self.clock())
            self._pending = None
            self._reset_episode()

    def set_automatic(self, enabled):
        with self._lock:
            self._auto = object() if enabled is True else None
            self._reset_episode()
        logger.info("memory_trim_opt_in enabled=%s", enabled is True)

    def set_schedule(self, schedule):
        if not isinstance(schedule, Schedule):
            raise TypeError("Invalid memory schedule")
        with self._lock:
            self._schedule = replace(schedule)  # New identity revokes work even after a rapid off/on.
            self._last_run = dict.fromkeys(self._last_run, self.clock())
            self._pending = None
            self._reset_episode()
        logger.info("memory_schedule %s", schedule)

    def _active(self, session, consent=None):
        if session is None or session is not self._session or session.is_set():
            return False
        if isinstance(consent, Trigger):
            return consent.schedule is self._schedule
        return consent is None or (consent is self._auto and not self._schedule.enabled)

    def _guard(self, session, consent=None, *, check_processes=True):
        if not self._active(session, consent):
            return "stopped"
        scheduled = isinstance(consent, Trigger)
        until = self._until[consent.action] if scheduled else self._next_action
        if self.clock() < until:
            return "cooldown"
        reason = self.disk_guard()
        if reason:
            return reason
        if check_processes and "memclean.exe" in executable_names():
            return "memclean"
        if consent is not None and (not scheduled or consent.source == "high"):
            ram = psutil.virtual_memory().percent
            if not isfinite(ram) or ram < AUTO_THRESHOLD or (scheduled and ram == AUTO_THRESHOLD):
                return "recovered"
        if not self._active(session, consent):
            return "stopped"
        return self.disk_guard()

    def _report(self, action, result, automatic=False, **measurements):
        payload = dict(action=action, result=result, automatic=automatic, **measurements)
        log_runtime_sample("telemetry", event="memory_relief", **payload)
        if self.on_result:
            self.on_result(payload)

    def _error(self, action, error, automatic, **measurements):
        if automatic:
            self._next_probe = self.clock() + 60
        code = getattr(error, "winerror", None)
        self._report(action, "permission" if code in (5, 1300, 1314) else "failed",
                     automatic, winerror=code, **measurements)

    def _submit(self, action, work, automatic=False):
        if not self.scan_lock.acquire(blocking=False):
            if not automatic:
                self._report(action, "busy")
            return False

        def run():
            try:
                work()
            except (OSError, pywintypes.error) as error:
                self._error(action, error, automatic)
            except Exception:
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
        if action not in ("trim", "batch", "file_cache"):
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
            target, targets = None, ()
            if action == "batch":
                targets = native.background_candidates(self.excluded(), session.is_set)
                if not targets:
                    self._report(action, "no_target")
                    return
            elif action == "trim":
                target = max(native.candidates(self.excluded()), key=lambda p: p.rss, default=None)
                if target is None:
                    self._report(action, "no_target")
                    return
            with self._lock:
                if not self._active(session):
                    return
                self._pending = item = Preview(action, self.clock(), target, session, targets)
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
        scheduled = isinstance(consent, Trigger)
        started = self.clock()

        def guard(*, check_processes=True):
            if not 0 <= self.clock() - item.created <= PREVIEW_TTL:
                return "expired"
            return self._guard(item.session, consent, check_processes=check_processes)

        measurements = {"trigger": consent.source} if scheduled else {}
        reason = guard()
        if reason:
            self._report(item.action, reason, automatic, **measurements)
            return
        before = psutil.virtual_memory().available
        if item.action == "trim" and item.target:
            status, delta = native.trim_one(item.target, self.excluded, guard)
        elif item.action == "batch":
            targets = item.targets
            if scheduled:
                targets = native.background_candidates(self.excluded(), item.session.is_set)
                reason = guard(check_processes=False)
                if reason:
                    self._report(item.action, reason, automatic, **measurements)
                    return
            status, delta, counts = self._batch(targets, item.session, guard, started)
            measurements.update(counts)
        elif item.action == "file_cache" and scheduled:
            status, delta = file_cache.flush_authorized_cache(guard)
        elif item.action == "file_cache" and not automatic:
            status, delta = file_cache.flush_file_cache(guard)
        else:
            raise ValueError("Invalid cleanup request")
        if status in ("applied", "unknown"):
            with self._lock:
                self._next_action = self.clock() + COOLDOWN
                self._handled = True
                for key in self._until:
                    if not scheduled or key == item.action:
                        self._until[key] = self._next_action
        if status == "applied":
            measurements["rss_decrease_mib"] = delta
            try:
                measurements["available_delta_mib"] = round((psutil.virtual_memory().available - before) / MIB, 1)
            except OSError:
                measurements["available_delta_mib"] = None
        measurements["elapsed_ms"] = round((self.clock() - started) * 1000, 1)
        self._report(item.action, status, automatic, **measurements)

    def _batch(self, targets, session, guard, started):
        # Sleep only on the worker. Recheck CPU, identity and desktop after the quiet window.
        counts = dict(selected=len(targets), trimmed=0, denied=0)
        if not targets:
            return "no_target", None, counts
        if session.wait(0.25):
            return "stopped", None, counts
        deltas = []
        last = "changed"
        for target in targets:
            if session.is_set():
                last = "stopped"
                break
            if self.clock() - started >= 1.0:
                last = "budget"
                break
            try:
                # The native check reads a fresh process snapshot including MemClean.
                last, delta = native.trim_one(target, self.excluded,
                                              lambda: guard(check_processes=False), background=True)
            except (OSError, pywintypes.error) as error:
                if getattr(error, "winerror", None) in (5, 1300, 1314):
                    counts["denied"] += 1
                else:
                    counts["unavailable"] = counts.get("unavailable", 0) + 1
                last = "changed"
                continue
            if last == "applied":
                counts["trimmed"] += 1
                if delta is not None:
                    deltas.append(delta)
            elif last != "changed":
                break
        if last not in ("changed", "applied"):
            counts["interrupted"] = last
        if counts["trimmed"]:
            total = round(sum(deltas), 1) if len(deltas) == counts["trimmed"] else None
            return "applied", total, counts
        return ("permission" if counts["denied"] == len(targets) else last), None, counts

    def _scheduled(self, session, schedule, ram, now):
        with self._lock:
            if (schedule is not self._schedule or not self._active(session)
                    or not isfinite(ram) or not 0 <= ram <= 100
                    or self._pending and now - self._pending.created <= PREVIEW_TTL):
                return
            due = [Trigger(schedule, action, source)
                   for action, source in schedule.due(ram, now, self._last_run)
                   if now >= self._until[action]]
        if not due:
            return

        def run():
            for request in due:
                with self._lock:
                    if (not self._active(session, request) or
                            self._pending and self.clock() - self._pending.created <= PREVIEW_TTL):
                        return
                    if now < self._until[request.action]:
                        continue
                    self._last_run[request.action] = now
                try:
                    self._perform(Preview(request.action, now, None, session), request)
                except (OSError, pywintypes.error) as error:
                    self._error(request.action, error, True, trigger=request.source)
                    return
                except Exception:
                    logger.exception("memory_schedule_failed action=%s", request.action)
                    self._report(request.action, "failed", True, trigger=request.source)
                    return
                finally:
                    # No catch-up burst after suspension, denial or a non-eligible batch.
                    with self._lock:
                        self._until[request.action] = max(self._until[request.action], now + COOLDOWN)

        self._submit(due[0].action, run, automatic=True)

    def observe(self, ram):
        """Use existing samples. Require sustained physical load and two quiet app snapshots."""
        now = self.clock()
        with self._lock:
            session, schedule = self._session, self._schedule
        if schedule.enabled:
            self._scheduled(session, schedule, ram, now)
            return
        with self._lock:
            session, consent = self._session, self._auto
            if consent is None or not self._active(session, consent):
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
                # An expired CPU baseline requires a second reading, even after a long backoff.
                fresh = any(0 <= now - timestamp <= MAX_SAMPLE_GAP for _, timestamp in previous.values())
                if apps and not fresh:
                    self._next_probe = self.clock() + 10
                    return
                self._misses = min(4, self._misses + 1)
                self._next_probe = self.clock() + 30 * 2 ** (self._misses - 1)
                self._report("trim", "no_target", True)
                return
            target = max(idle, key=lambda p: p.rss)
            self._next_probe = self.clock() + 60
            self._perform(Preview("trim", now, target, session), consent)

        self._submit("trim", probe, automatic=True)
