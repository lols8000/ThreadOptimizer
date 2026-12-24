"""Exercise the actual PowerShell decision code against an in-memory stand-in.
There is no module import, system change, or elevation in this test.
"""
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from core import compression as c


class CompressionFlowTests(unittest.TestCase):
    def simulate(self, operation, *, enabled=False, failure="none"):
        stub = r"""
$ErrorActionPreference = 'Stop'
$script:state = $initial
$script:attempts = 0
function Read-CompressionState { return $script:state }
function Invoke-SimulatedChange([bool] $target) {
    $script:attempts++
    if ($fail -eq 'denied') { throw 'denied' }
    if ($fail -eq 'rollback' -and $script:attempts -gt 1) { throw 'blocked' }
    $script:state = $target
    if ($script:attempts -eq 1 -and $fail -in @('late', 'rollback')) { throw 'late failure' }
}
$before = Read-CompressionState
"""
        script = c._COMMANDS[operation].replace(c._READ, stub)
        script = script.replace("Enable-MMAgent -MemoryCompression -ErrorAction Stop", "Invoke-SimulatedChange $true")
        script = script.replace("Disable-MMAgent -MemoryCompression -ErrorAction Stop", "Invoke-SimulatedChange $false")
        self.assertNotIn("MMAgent", script)
        self.assertNotIn("Import-Module", script)
        exe = Path(c.win32api.GetSystemDirectory()) / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        code = f"$initial = ${str(enabled).lower()}\n$fail = '{failure}'\n" + script
        result = subprocess.run([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", code],
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, capture_output=True)
        return c.Result(result.returncode)

    def test_windows_launch_and_result_without_elevation_or_system_access(self):
        original = c.shell.ShellExecuteEx

        def run_locally(**options):
            self.assertEqual(options["lpVerb"], "runas")
            self.assertNotIn("MMAgent", options["lpParameters"])
            options["lpVerb"] = "open"
            return original(**options)

        inert = 'if ("Test" -eq "Test") { exit 10 } else { exit 11 }'
        with patch.dict(c._COMMANDS, query=inert), patch.object(c.shell, "ShellExecuteEx", run_locally):
            self.assertEqual(c._execute("query"), c.Result.ENABLED)

    def test_enable_and_restore(self):
        self.assertEqual(self.simulate("enable"), c.Result.CHANGED)
        self.assertEqual(self.simulate("restore", enabled=True), c.Result.CHANGED)

    def test_preexisting_or_concurrent_state_change(self):
        self.assertEqual(self.simulate("query", enabled=True), c.Result.ENABLED)
        self.assertEqual(self.simulate("enable", enabled=True), c.Result.STALE)

    def test_denial_partial_failure_and_failed_rollback(self):
        self.assertEqual(self.simulate("enable", failure="denied"), c.Result.ROLLED_BACK)
        self.assertEqual(self.simulate("enable", failure="late"), c.Result.ROLLED_BACK)
        self.assertEqual(self.simulate("enable", failure="rollback"), c.Result.UNCERTAIN)
