"""Local backpressure for optional work, independent of physical memory pressure."""

from dataclasses import dataclass
from math import isfinite

POLL_SECONDS = 5.0
STALE_SECONDS = 20.0
SLOW_MS = 50.0
SEVERE_MS = 250.0
RECOVER_MS = 25.0


def latency_ms(values):
    """Ignore unavailable or invalid counters. A missing direction is not a zero."""
    return max((value for key in ("disk_read_latency_ms", "disk_write_latency_ms")
                if isinstance((value := values.get(key)), (int, float))
                and isfinite(value) and value >= 0), default=None)


@dataclass
class DiskPolicy:
    active: bool = False
    high: int = 0
    low: int = 0
    last_valid: float | None = None

    def observe(self, now, latency):
        if self.last_valid is None or not 0 <= now - self.last_valid <= STALE_SECONDS:
            self.active = False
            self.high = self.low = 0
        if latency is None:
            self.high = self.low = 0
            return self.active
        self.last_valid = now
        self.high = min(2, self.high + 1) if latency >= SLOW_MS else 0
        self.low = min(2, self.low + 1) if latency < RECOVER_MS else 0
        if latency >= SEVERE_MS or self.high >= 2:
            self.active = True
        elif self.low >= 2:
            self.active = False
        return self.active
