"""State machine for physical RAM and system commit. No process mutations."""
from dataclasses import dataclass

MEMORY_PRESSURE_PERCENT = 85.0
MEMORY_PRESSURE_EXIT_PERCENT = 80.0
COMMIT_PRESSURE_PERCENT = 90.0
COMMIT_EXIT_PERCENT = 85.0
PRESSURE_CONSECUTIVE_THRESHOLD = 3
DIAGNOSTIC_COOLDOWN_SECONDS = 60.0
MAX_DIAGNOSTIC_COOLDOWN_SECONDS = 300.0
CLEANUP_COOLDOWN_SECONDS = 120.0


@dataclass(frozen=True)
class Pressure:
    active: bool
    critical: bool
    reason: str
    streak: int
    diagnose: bool = False
    cleanup: bool = False


class PressurePolicy:
    def __init__(self):
        self.state = Pressure(False, False, "none", 0)
        self.next_diagnostic = self.next_cleanup = 0.0
        self.last_sample = None
        self.last_diagnostic = -float('inf')
        self._interval = DIAGNOSTIC_COOLDOWN_SECONDS

    def evaluate(self, now, ram, commit=None, *, available_mib=None, headroom_mib=None,
                 diagnostics=True, cleanup=True):
        old = self.state
        physical = ram >= MEMORY_PRESSURE_PERCENT or (available_mib is not None and available_mib <= 768)
        committed = (commit is not None and commit >= COMMIT_PRESSURE_PERCENT) or (
            headroom_mib is not None and headroom_mib <= 1024
        )
        critical = (ram >= 95 or (commit is not None and commit >= 97)
                    or (available_mib is not None and available_mib <= 384)
                    or (headroom_mib is not None and headroom_mib <= 512))
        reason = "both" if physical and committed else "ram" if physical else "commit" if committed else "none"
        # Discard stale evidence after a suspend or a delayed sample.
        fresh = self.last_sample is not None and 0 <= now - self.last_sample <= 40
        self.last_sample = now
        streak = (old.streak if fresh else 0) + 1 if physical or committed else 0
        recovered = (
            not physical and not committed and ram < MEMORY_PRESSURE_EXIT_PERCENT
            and (commit is None or commit < COMMIT_EXIT_PERCENT)
        )
        sustained = critical or streak >= PRESSURE_CONSECUTIVE_THRESHOLD
        active = sustained or (old.active and not recovered)
        if active and reason == "none":
            reason = old.reason
        if not active:
            self._interval = DIAGNOSTIC_COOLDOWN_SECONDS
            self.next_diagnostic = min(self.next_diagnostic, self.last_diagnostic + self._interval)
        if critical and not old.critical:
            self.next_diagnostic = min(self.next_diagnostic, self.last_diagnostic + DIAGNOSTIC_COOLDOWN_SECONDS)
        diagnose = diagnostics and sustained and now >= self.next_diagnostic
        clean = cleanup and sustained and not old.active and now >= self.next_cleanup
        if diagnose:
            self.last_diagnostic = now
            self.next_diagnostic = now + self._interval
            self._interval = min(self._interval * 2, MAX_DIAGNOSTIC_COOLDOWN_SECONDS)
        if clean:
            self.next_cleanup = now + CLEANUP_COOLDOWN_SECONDS
        self.state = Pressure(active, critical, reason, streak, diagnose, clean)
        return self.state
