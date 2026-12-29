"""Manual UAC helper or a session-authorized request with an existing quota right."""
import ctypes as ct
from pathlib import Path
import subprocess
import uuid

import pythoncom
import pywintypes
import win32con
import win32security
import win32api
import win32event
import win32process
from win32com.shell import shell, shellcon

# Compile a fixed declaration in system PowerShell. No project path, user text or
# preferences enter the script. The only substitution is a random event suffix.
_HELPER = r"""
$ErrorActionPreference = 'Stop'
$env:PSModulePath = "$PSHOME\Modules"
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class FileCacheRequest {
    [StructLayout(LayoutKind.Sequential)]
    struct TokenPrivileges {
        public uint Count, Low, High, Attributes;
    }
    [DllImport("kernel32.dll")] static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    [DllImport("advapi32.dll")] static extern bool OpenProcessToken(IntPtr h, uint access, out IntPtr token);
    [DllImport("advapi32.dll", CharSet=CharSet.Unicode)]
    static extern bool LookupPrivilegeValue(string host, string name, out long id);
    [DllImport("advapi32.dll", SetLastError=true)]
    static extern bool AdjustTokenPrivileges(IntPtr token, bool disableAll,
        ref TokenPrivileges state, uint bytes, IntPtr old, IntPtr length);
    [DllImport("kernel32.dll")]
    static extern bool SetSystemFileCacheSize(UIntPtr min, UIntPtr max, uint flags);

    public static int Flush() {
        long id;
        IntPtr token;
        if (!LookupPrivilegeValue(null, "SeIncreaseQuotaPrivilege", out id) ||
            !OpenProcessToken(GetCurrentProcess(), 32, out token)) return 11;
        try {
            var request = new TokenPrivileges { Count=1, Low=(uint)id, High=(uint)(id >> 32), Attributes=2 };
            if (!AdjustTokenPrivileges(token, false, ref request, 0, IntPtr.Zero, IntPtr.Zero)
                || Marshal.GetLastWin32Error() != 0) return 11;
            var all = UIntPtr.Size == 8 ? new UIntPtr(ulong.MaxValue) : new UIntPtr(uint.MaxValue);
            return SetSystemFileCacheSize(all, all, 0) ? 10 : 12;
        } finally { CloseHandle(token); }
    }
}
'@
"""
_HANDSHAKE = r"""
$ready = [Threading.EventWaitHandle]::OpenExisting('Local\ThreadOptimizer_Ready_ID')
$go = [Threading.EventWaitHandle]::OpenExisting('Local\ThreadOptimizer_Go_ID')
$null = $ready.Set()
if (!$go.WaitOne(3000)) { exit 13 }
exit [FileCacheRequest]::Flush()
"""


def has_quota_privilege():
    """Test availability, without changing the token or triggering an elevation dialog."""
    try:
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            quota = win32security.LookupPrivilegeValue(None, "SeIncreaseQuotaPrivilege")
            return quota in dict(win32security.GetTokenInformation(token, win32security.TokenPrivileges))
        finally:
            token.Close()
    except (OSError, pywintypes.error):
        return False


def flush_authorized_cache(guard):
    """Use only an existing right on a disposable impersonation token of this worker."""
    if not has_quota_privilege():
        return "permission", None
    quota = win32security.LookupPrivilegeValue(None, "SeIncreaseQuotaPrivilege")
    win32security.ImpersonateSelf(win32security.SecurityImpersonation)
    try:
        token = win32security.OpenThreadToken(
            win32api.GetCurrentThread(), win32con.TOKEN_ADJUST_PRIVILEGES | win32con.TOKEN_QUERY, True
        )
        try:
            flag = win32con.SE_PRIVILEGE_ENABLED
            win32security.AdjustTokenPrivileges(token, False, [(quota, flag)])
            privileges = dict(win32security.GetTokenInformation(token, win32security.TokenPrivileges))
            if not privileges.get(quota, 0) & flag:
                return "permission", None
            reason = guard()
            if reason:
                return reason, None
            flush = ct.WinDLL("kernel32", use_last_error=True).SetSystemFileCacheSize
            flush.argtypes = (ct.c_size_t, ct.c_size_t, ct.c_uint32)
            flush.restype = ct.c_int
            if not flush(-1, -1, 0):
                raise ct.WinError(ct.get_last_error())
            return "applied", None
        finally:
            token.Close()
    finally:
        win32security.RevertToSelf()


def _run_helper(ready, go, handle, guard):
    result = win32event.WaitForMultipleObjects((ready, handle), False, 20000)
    if result != win32event.WAIT_OBJECT_0:
        return "failed"
    # UAC or compilation can take seconds. A missing signal always aborts the operation.
    reason = guard()
    if reason:
        return reason
    win32event.SetEvent(go)
    if win32event.WaitForSingleObject(handle, 10000) != win32event.WAIT_OBJECT_0:
        return "unknown"
    status = win32process.GetExitCodeProcess(handle)
    return {10: "applied", 11: "permission", 12: "failed", 13: "expired"}.get(status, "unknown")


def flush_file_cache(guard):
    """Never invoked by automatic work. Only the child may use its quota privilege."""
    suffix = uuid.uuid4().hex
    command = _HELPER + _HANDSHAKE.replace("_ID", "_" + suffix)
    system = Path(win32api.GetSystemDirectory())
    exe = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    params = subprocess.list2cmdline(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command])
    pythoncom.CoInitialize()
    handles = []
    try:
        for kind in ("Ready", "Go"):
            event = win32event.CreateEvent(None, True, False, f"Local\\ThreadOptimizer_{kind}_{suffix}")
            existed = win32api.GetLastError() == 183
            handles.append(event)
            if existed:
                return "failed", None
        reason = guard()
        if reason:
            return reason, None
        try:
            child = shell.ShellExecuteEx(
                fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | shellcon.SEE_MASK_FLAG_DDEWAIT,
                lpVerb="runas", lpFile=str(exe), lpParameters=params,
                lpDirectory=str(system), nShow=0,
            )
        except Exception as exc:
            if getattr(exc, "winerror", None) == 1223:
                return "cancelled", None
            raise
        handles.append(child["hProcess"])
        return _run_helper(*handles, guard), None
    finally:
        for handle in handles:
            handle.Close()
        pythoncom.CoUninitialize()
