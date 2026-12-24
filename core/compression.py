"""Opt-in Windows memory compression. The GUI and monitor always stay unelevated."""
from enum import IntEnum
import logging
from pathlib import Path
import subprocess

import pythoncom
import win32api
import win32event
import win32process
from win32com.shell import shell, shellcon

logger = logging.getLogger("thread_optimizer.compression")


class Result(IntEnum):
    ENABLED = 10
    DISABLED = 11
    CHANGED = 12
    UNAVAILABLE = 13
    STALE = 14
    ROLLED_BACK = 15
    UNCERTAIN = 16
    CANCELLED = 17


# Only fixed commands go to the Windows administrator prompt. No user data, writable
# scripts, profile, or user-installed module search path is consumed by the helper.
_READ = r"""
$ErrorActionPreference = 'Stop'
try {
    $env:PSModulePath = "$PSHOME\Modules"
    Import-Module "$PSHOME\Modules\MMAgent\MMAgent.psd1" -ErrorAction Stop
    function Read-CompressionState {
        $flag = (Get-MMAgent -ErrorAction Stop).MemoryCompression
        if ($flag -isnot [bool]) { throw 'No compression state' }
        return $flag
    }
    $before = Read-CompressionState
} catch { exit 13 }
"""
_QUERY = _READ + "if ($before) { exit 10 } else { exit 11 }"
_CHANGE = r"""
if ($before -eq $desired) { exit 14 }
function Set-CompressionState([bool] $state) {
    if ($state) { Enable-MMAgent -MemoryCompression -ErrorAction Stop }
    else { Disable-MMAgent -MemoryCompression -ErrorAction Stop }
}
try {
    Set-CompressionState $desired
    if ((Read-CompressionState) -eq $desired) { exit 12 }
} catch {}
try {
    if ((Read-CompressionState) -ne $before) { Set-CompressionState $before }
    if ((Read-CompressionState) -eq $before) { exit 15 }
} catch {}
exit 16
"""
_COMMANDS = {
    "query": _QUERY,
    "enable": _READ + "$desired = $true\n" + _CHANGE,
    "restore": _READ + "$desired = $false\n" + _CHANGE,
}


def _execute(operation):
    """Run only on the worker handling an explicit, confirmed request, never on startup."""
    command = _COMMANDS[operation]
    system = Path(win32api.GetSystemDirectory())
    powershell = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    params = subprocess.list2cmdline(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", command])
    pythoncom.CoInitialize()
    try:
        result = shell.ShellExecuteEx(
            fMask=shellcon.SEE_MASK_NOCLOSEPROCESS | shellcon.SEE_MASK_FLAG_DDEWAIT,
            lpVerb="runas", lpFile=str(powershell), lpParameters=params,
            lpDirectory=str(system), nShow=0,
        )
        handle = result["hProcess"]
        try:
            if win32event.WaitForSingleObject(handle, 45000) != win32event.WAIT_OBJECT_0:
                return Result.UNCERTAIN
            code = win32process.GetExitCodeProcess(handle)
            try:
                return Result(code)
            except ValueError:
                return Result.UNCERTAIN
        finally:
            handle.Close()
    finally:
        pythoncom.CoUninitialize()


def request(operation, *, restore_available=False):
    if operation not in _COMMANDS or (operation == "restore" and not restore_available):
        raise ValueError("A restauração requer uma ativação registrada por este aplicativo.")
    logger.info("windows_compression_requested operation=%s", operation)
    try:
        result = _execute(operation)
    except Exception as error:
        cancelled = getattr(error, "winerror", None) == 1223
        result = Result.CANCELLED if cancelled else (
            Result.UNAVAILABLE if operation == "query" else Result.UNCERTAIN
        )
        logger.warning("windows_compression_failed error=%s", type(error).__name__)
    logger.info("windows_compression_result operation=%s result=%s", operation, result.name)
    return result
