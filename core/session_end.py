"""Handle logoff on our own Tk window without a polling thread or a global hook."""
import ctypes as ct
from ctypes import wintypes as wt
import logging

logger = logging.getLogger("thread_optimizer.session")

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_NCDESTROY = 0x0082
GA_ROOT = 2

_Subclass = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM,
                           ct.c_size_t, ct.c_size_t)


class SessionEnd:
    """Install and remove on the Tk thread. Keep the callable alive for the HWND's lifetime."""

    def __init__(self, on_end):
        self.on_end = on_end
        self.hwnd = None
        self.ending = False
        self._callback = _Subclass(self._dispatch)

    def attach(self, widget_id):
        try:
            user = ct.WinDLL("user32", use_last_error=True)
            user.GetAncestor.argtypes = [wt.HWND, wt.UINT]
            user.GetAncestor.restype = wt.HWND
            hwnd = user.GetAncestor(widget_id, GA_ROOT)
            api = ct.WinDLL("comctl32", use_last_error=True)
            api.SetWindowSubclass.argtypes = [wt.HWND, _Subclass, ct.c_size_t, ct.c_size_t]
            api.SetWindowSubclass.restype = wt.BOOL
            api.RemoveWindowSubclass.argtypes = [wt.HWND, _Subclass, ct.c_size_t]
            api.RemoveWindowSubclass.restype = wt.BOOL
            api.DefSubclassProc.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            api.DefSubclassProc.restype = ct.c_ssize_t
            self._api = api
            if hwnd and api.SetWindowSubclass(hwnd, self._callback, 1, 0):
                self.hwnd = hwnd
                return True
        except (AttributeError, OSError):
            pass
        logger.warning("session_messages_unavailable")
        return False

    def _dispatch(self, hwnd, msg, wparam, lparam, subclass_id, _data):
        if msg == WM_QUERYENDSESSION:
            return 1
        if msg == WM_ENDSESSION:
            if wparam and not self.ending:
                self.ending = True
                try:
                    self.on_end()
                except Exception:
                    logger.exception("session_end_failed")
            return 0
        if msg == WM_NCDESTROY:
            self._api.RemoveWindowSubclass(hwnd, self._callback, subclass_id)
            self.hwnd = None
        return self._api.DefSubclassProc(hwnd, msg, wparam, lparam)
