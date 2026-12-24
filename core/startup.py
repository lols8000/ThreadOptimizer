"""Verified, reversible logon registration for the current Windows user."""
from dataclasses import dataclass
import logging
from pathlib import Path
import subprocess
import sys
import winreg

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "ThreadOptimizer"
logger = logging.getLogger("thread_optimizer.startup")


def launch_command() -> str:
    if getattr(sys, "frozen", False):
        arguments = [str(Path(sys.executable).resolve()), "--startup"]
    else:
        executable = Path(sys.executable).resolve()
        windowed_python = executable.with_name("pythonw.exe")
        if windowed_python.is_file():
            executable = windowed_python
        arguments = [str(executable), str(Path(__file__).resolve().parents[1] / "main.py"), "--startup"]
    return subprocess.list2cmdline(arguments)


@dataclass(frozen=True)
class StartupState:
    enabled: bool
    registered: bool
    command: str | None = None
    error: str = ""


@dataclass(frozen=True)
class StartupChange:
    success: bool
    state: StartupState
    error: str = ""


class StartupRegistration:
    """Only explicit checkbox changes write this application's own HKCU value."""

    def __init__(self, command: str | None = None, *, key_path: str = RUN_KEY, value_name: str = VALUE_NAME):
        self.command = command if command is not None else launch_command()
        self.key_path = key_path
        self.value_name = value_name

    def _query(self, key):
        try:
            return winreg.QueryValueEx(key, self.value_name)
        except FileNotFoundError:
            return None

    def _state(self, value) -> StartupState:
        command = value[0] if value is not None else None
        matches = value is not None and value == (self.command, winreg.REG_SZ)
        return StartupState(enabled=matches, registered=value is not None, command=command)

    def status(self) -> StartupState:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.key_path, 0, winreg.KEY_QUERY_VALUE) as key:
                return self._state(self._query(key))
        except FileNotFoundError:
            return StartupState(False, False)
        except OSError as error:
            logger.warning("startup_registration_read_failed winerror=%s detail=%s", getattr(error, "winerror", None), error)
            return StartupState(False, False, error=str(error))

    def set_enabled(self, enabled: bool) -> StartupChange:
        if enabled and (not self.command.strip() or len(self.command) > 260):
            return StartupChange(False, self.status(), "O comando de inicialização precisa ter entre 1 e 260 caracteres.")

        previous = None
        changed = False
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.key_path, 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
                previous = self._query(key)
                try:
                    if enabled:
                        winreg.SetValueEx(key, self.value_name, 0, winreg.REG_SZ, self.command)
                        changed = True
                    elif previous is not None:
                        winreg.DeleteValue(key, self.value_name)
                        changed = True
                    actual = self._query(key)
                    expected = (self.command, winreg.REG_SZ) if enabled else None
                    if actual != expected:
                        raise OSError("O Windows não confirmou a alteração da inicialização.")
                except OSError as error:
                    rollback_error = ""
                    if changed:
                        try:
                            if previous is None:
                                if self._query(key) is not None:
                                    winreg.DeleteValue(key, self.value_name)
                            else:
                                winreg.SetValueEx(key, self.value_name, 0, previous[1], previous[0])
                        except OSError as restore_error:
                            rollback_error = f" Não foi possível restaurar o cadastro anterior: {restore_error}"
                    logger.error("startup_registration_failed enabled=%s winerror=%s rollback_failed=%s detail=%s", enabled, getattr(error, "winerror", None), bool(rollback_error), error)
                    return StartupChange(False, self.status(), f"{error}{rollback_error}")
        except OSError as error:
            logger.error("startup_registration_failed enabled=%s winerror=%s detail=%s", enabled, getattr(error, "winerror", None), error)
            return StartupChange(False, self.status(), str(error))

        state = self._state(actual)
        logger.info("startup_registration_changed enabled=%s verified=true backend=hkcu_run", enabled)
        return StartupChange(True, state)
