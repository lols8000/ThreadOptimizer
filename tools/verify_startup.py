"""Opt-in, reproducible verification of the per-user startup registration."""
import argparse
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import uuid
import winreg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.startup import StartupRegistration
from core.observability import configure_logging, shutdown_logging


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--roundtrip", action="store_true", help="Exercise enable/disable in an isolated temporary HKCU key")
    parser.add_argument("--enable", type=Path, help="Explicitly register this executable for the current user's login")
    parser.add_argument("--check", type=Path, help="Verify registration matches this executable, without writes")
    args = parser.parse_args()
    configure_logging()
    try:
        if args.roundtrip:
            key_path = "Software\\ThreadOptimizer\\Verification\\" + uuid.uuid4().hex
            registration = StartupRegistration('"C:\\Startup Verification\\application.exe" --startup', key_path=key_path)
            try:
                with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path) as key:
                    winreg.SetValueEx(key, "Sentinel", 0, winreg.REG_SZ, "preserve")
                enabled = registration.set_enabled(True)
                assert enabled.success and registration.status().enabled, enabled.error
                disabled = registration.set_enabled(False)
                assert disabled.success and not registration.status().registered, disabled.error
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                    assert winreg.QueryValueEx(key, "Sentinel")[0] == "preserve"
                print(json.dumps({"roundtrip_passed": True, "administrator": bool(ctypes.windll.shell32.IsUserAnAdmin())}))
            finally:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
        elif args.enable or args.check:
            executable = (args.enable or args.check).resolve(strict=True)
            registration = StartupRegistration(subprocess.list2cmdline([str(executable), "--startup"]))
            if args.enable:
                result = registration.set_enabled(True)
                if not result.success:
                    raise RuntimeError(result.error)
            state = registration.status()
            print(json.dumps({"enabled": state.enabled, "registered": state.registered, "command": state.command, "error": state.error, "administrator": bool(ctypes.windll.shell32.IsUserAnAdmin())}))
            if not state.enabled:
                raise SystemExit(1)
        else:
            parser.error("choose --roundtrip, --enable or --check")
    finally:
        shutdown_logging()


if __name__ == "__main__":
    main()
