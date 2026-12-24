import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import observability, startup


class FakeKey:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeRegistry:
    HKEY_CURRENT_USER = 1
    KEY_QUERY_VALUE = 1
    KEY_SET_VALUE = 2
    REG_SZ = 1

    def __init__(self):
        self.values = {"UnrelatedApp": ("keep-me", self.REG_SZ)}
        self.denied = False

    def OpenKey(self, *_args):
        if self.denied:
            raise PermissionError("Acesso negado")
        return FakeKey()

    CreateKeyEx = OpenKey

    def QueryValueEx(self, _key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def SetValueEx(self, _key, name, _reserved, kind, value):
        self.values[name] = (value, kind)

    def DeleteValue(self, _key, name):
        del self.values[name]


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.registry = FakeRegistry()
        self.registry_patch = patch.object(startup, "winreg", self.registry)
        self.registry_patch.start()
        self.addCleanup(self.registry_patch.stop)
        self.command = '"C:\\Program Files\\Thread Optimizer\\ThreadOptimizer.exe" --startup'
        self.registration = startup.StartupRegistration(self.command)

    def test_enable_and_disable_preserve_other_apps_and_verify_exact_command(self):
        result = self.registration.set_enabled(True)
        self.assertTrue(result.success)
        self.assertTrue(result.state.enabled)
        self.assertEqual(self.registry.values[startup.VALUE_NAME], (self.command, self.registry.REG_SZ))
        self.assertTrue(self.registration.status().enabled)
        result = self.registration.set_enabled(False)
        self.assertTrue(result.success)
        self.assertFalse(result.state.enabled)
        self.assertEqual(self.registry.values, {"UnrelatedApp": ("keep-me", self.registry.REG_SZ)})

    def test_access_denied_is_reported_as_failure(self):
        self.registry.denied = True
        with self.assertLogs("thread_optimizer.startup", level="WARNING"):
            result = self.registration.set_enabled(True)
        self.assertFalse(result.success)
        self.assertFalse(result.state.enabled)
        self.assertIn("Acesso negado", result.error)

    def test_failed_readback_restores_previous_command(self):
        old = ('"C:\\old.exe" --startup', self.registry.REG_SZ)
        self.registry.values[startup.VALUE_NAME] = old
        with patch.object(self.registration, "_query", side_effect=[old, ("incorrect", self.registry.REG_SZ), old]), self.assertLogs("thread_optimizer.startup", level="ERROR"):
            result = self.registration.set_enabled(True)
        self.assertFalse(result.success)
        self.assertEqual(self.registry.values[startup.VALUE_NAME], old)

    def test_stale_registration_is_not_shown_as_current_version(self):
        self.registry.values[startup.VALUE_NAME] = ('"C:\\old.exe" --startup', self.registry.REG_SZ)
        state = self.registration.status()
        self.assertTrue(state.registered)
        self.assertFalse(state.enabled)

    def test_disabling_missing_registration_is_idempotent(self):
        result = self.registration.set_enabled(False)
        self.assertTrue(result.success)
        self.assertEqual(len(self.registry.values), 1)

    def test_oversize_command_is_rejected_before_registry_write(self):
        result = startup.StartupRegistration("x" * 261).set_enabled(True)
        self.assertFalse(result.success)
        self.assertNotIn(startup.VALUE_NAME, self.registry.values)

    def test_packaged_launch_command_quotes_paths_and_preserves_startup_argument(self):
        with patch.object(startup.sys, "frozen", True, create=True), patch.object(startup.sys, "executable", r"C:\Program Files\Thread Optimizer\ThreadOptimizer.exe"):
            self.assertEqual(startup.launch_command(), self.command)


class StartupCheckboxTests(unittest.TestCase):
    def test_checkbox_returns_to_actual_state_when_registration_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            observability.shutdown_logging()
            with patch.object(observability, "application_root", return_value=Path(temporary)):
                from gui import App
                fake_app = SimpleNamespace(
                    startup_var=Mock(), startup_status_label=Mock(), startup_registration=Mock(),
                    startup_status_text=App.startup_status_text,
                )
                fake_app.startup_var.get.return_value = True
                fake_app.startup_registration.set_enabled.return_value = startup.StartupChange(False, startup.StartupState(False, False), "Acesso negado")
                with patch("gui.messagebox.showerror") as show_error:
                    App.toggle_startup(fake_app)
                fake_app.startup_var.set.assert_called_once_with(False)
                show_error.assert_called_once()
                observability.shutdown_logging()


if __name__ == "__main__":
    unittest.main()
