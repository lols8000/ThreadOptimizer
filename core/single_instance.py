"""Per-user single-instance coordination with existing-window activation."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0x00000000

DEFAULT_MUTEX_NAME = r"Local\ThreadOptimizer_SingleInstance_Mutex"
DEFAULT_EVENT_NAME = r"Local\ThreadOptimizer_ShowWindow_Event"


class SingleInstanceGuard:
    """Ensures only one monitor instance runs per user session and signals window activation."""

    def __init__(
        self,
        mutex_name: str = DEFAULT_MUTEX_NAME,
        event_name: str = DEFAULT_EVENT_NAME,
    ) -> None:
        self.mutex_name = mutex_name
        self.event_name = event_name
        self._mutex_handle: wintypes.HANDLE | None = None
        self._event_handle: wintypes.HANDLE | None = None
        self.is_primary = False

    def acquire(self) -> bool:
        """Acquire the per-user mutex. If already held, signal the primary instance to show its window."""
        if self._mutex_handle is not None:
            return self.is_primary

        kernel32 = ctypes.windll.kernel32
        ctypes.set_last_error(0)
        mutex = kernel32.CreateMutexW(None, False, self.mutex_name)
        last_error = kernel32.GetLastError()
        if not mutex:
            # Fail open if OS denies mutex creation so the app remains usable
            self.is_primary = True
            return True

        self._mutex_handle = mutex
        event = kernel32.CreateEventW(None, False, False, self.event_name)
        if event:
            self._event_handle = event

        if last_error == ERROR_ALREADY_EXISTS:
            self.is_primary = False
            if self._event_handle:
                try:
                    kernel32.SetEvent(self._event_handle)
                except Exception:
                    pass
            return False

        self.is_primary = True
        return True

    def consume_activation_signal(self) -> bool:
        """Non-blocking check whether a secondary launch requested the primary window to appear."""
        if not self.is_primary or not self._event_handle:
            return False
        try:
            res = ctypes.windll.kernel32.WaitForSingleObject(self._event_handle, 0)
            return res == WAIT_OBJECT_0
        except Exception:
            return False

    def release(self) -> None:
        kernel32 = ctypes.windll.kernel32
        if self._event_handle:
            try:
                kernel32.CloseHandle(self._event_handle)
            except Exception:
                pass
            self._event_handle = None
        if self._mutex_handle:
            try:
                kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
        self.is_primary = False
