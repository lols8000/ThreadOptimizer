import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from core import observability
from core.monitor import ProcessMonitor
from core.optimizer import ThreadOptimizer
from core.single_instance import SingleInstanceGuard
from gui import sanitize_vip_apps


class FakeProc:
    def __init__(self, pid, name, created=100.0, priority=0x00000020, affinity=None):
        self.pid = pid
        self._name = name
        self._created = created
        self.priority = priority
        self._affinity = list(affinity) if affinity is not None else [0, 1]

    def name(self):
        return self._name

    def create_time(self):
        return self._created

    def nice(self, value=None):
        if value is not None:
            self.priority = value
        return self.priority

    def cpu_affinity(self, value=None):
        if value is not None:
            self._affinity = list(value)
        return list(self._affinity)

    def parent(self):
        return None

    def children(self, recursive=False):
        return []


class MonitorAndRobustnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.log_directory = tempfile.TemporaryDirectory()
        cls.log_root_patch = patch.object(observability, "application_root", return_value=Path(cls.log_directory.name))
        cls.log_root_patch.start()

    @classmethod
    def tearDownClass(cls):
        observability.shutdown_logging()
        cls.log_root_patch.stop()
        cls.log_directory.cleanup()

    def setUp(self):
        self.procs = {
            10: FakeProc(10, "chrome.exe", created=100.0),
            20: FakeProc(20, "code.exe", created=200.0),
            30: FakeProc(30, "dwm.exe", created=300.0),       # Ignored system process
            40: FakeProc(40, "explorer.exe", created=400.0),  # Shell process
        }
        self.p_opt = patch("core.optimizer.psutil.Process", side_effect=lambda pid: self.procs[pid])
        self.p_mon = patch("core.monitor.psutil.Process", side_effect=lambda pid: self.procs[pid])
        self.p_grp = patch("core.process_graph.psutil.Process", side_effect=lambda pid: self.procs[pid])
        self.p_exists = patch("core.process_graph.psutil.pid_exists", side_effect=lambda pid: pid in self.procs)
        for p in (self.p_opt, self.p_mon, self.p_grp, self.p_exists):
            p.start()
            self.addCleanup(p.stop)

        self.priority_enabled = True
        self.hardware_boost_enabled = False
        self.optimizer = ThreadOptimizer()
        native = patch.object(self.optimizer, "_native_settings")
        native.start()
        self.addCleanup(native.stop)
        self.optimizer.logical_cores = 12
        self.optimizer.all_core_indices = list(range(12))
        self.monitor = ProcessMonitor(
            self.optimizer,
            get_fixed_list_callback=lambda: ["explorer.exe", "cs2.exe"],
            priority_enabled_callback=lambda: self.priority_enabled,
            hardware_boost_enabled_callback=lambda: self.hardware_boost_enabled,
        )

    def test_focus_transition_A_to_B_to_ignored_restores_before_filtering(self):
        # Focus A (chrome.exe) -> boosted
        self.monitor._on_foreground_changed(10, "Chrome")
        self.assertEqual(self.procs[10].priority, self.optimizer.BOOST_PRIORITY_CLASS)

        # Focus B (code.exe) -> A restored, B boosted
        self.monitor._on_foreground_changed(20, "VS Code")
        self.assertEqual(self.procs[10].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.procs[20].priority, self.optimizer.BOOST_PRIORITY_CLASS)

        # Focus dwm.exe (ignored process) -> B MUST be restored before filtering dwm.exe!
        self.monitor._on_foreground_changed(30, "")
        self.assertEqual(self.procs[20].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.procs[30].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertIsNone(self.monitor._priority_pid)

    def test_toggle_priority_on_and_off_with_fixed_focus_keeps_state_consistent(self):
        self.priority_enabled = False
        self.monitor._on_foreground_changed(10, "Chrome")
        self.assertEqual(self.procs[10].priority, self.optimizer.NORMAL_PRIORITY_CLASS)

        # Enable priority while focus remains on PID 10
        self.priority_enabled = True
        self.monitor.set_priority_enabled(True)
        self.assertEqual(self.procs[10].priority, self.optimizer.BOOST_PRIORITY_CLASS)
        self.assertEqual(self.monitor._priority_pid, 10)

        # Switch to PID 20 -> PID 10 must be restored (previously leaked when toggled from GUI!)
        self.monitor._on_foreground_changed(20, "VS Code")
        self.assertEqual(self.procs[10].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.procs[20].priority, self.optimizer.BOOST_PRIORITY_CLASS)

        # Disable priority -> PID 20 restored immediately
        self.priority_enabled = False
        self.monitor.set_priority_enabled(False)
        self.assertEqual(self.procs[20].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertIsNone(self.monitor._priority_pid)

    def test_explorer_in_vip_list_is_never_boosted_and_always_silent_desktop_profile(self):
        self.monitor._on_foreground_changed(40, "File Explorer")
        self.assertEqual(self.procs[40].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.monitor.current_profile, "🔋 Modo Silencioso (Desktop)")

        cleaned, removed = sanitize_vip_apps(["explorer.exe", "cs2.exe", "dwm.exe"])
        self.assertEqual(cleaned, ["cs2.exe"])
        self.assertEqual(removed, ["explorer.exe", "dwm.exe"])

    def test_pid_reuse_in_monitor_updates_cached_name_and_triggers_transition(self):
        self.monitor._on_foreground_changed(10, "Chrome")
        self.assertEqual(self.monitor.get_process_name(10), "chrome.exe")

        # PID 10 exits and is reused by cs2.exe with new create_time
        self.procs[10] = FakeProc(10, "cs2.exe", created=999.0)
        self.monitor._on_foreground_changed(10, "Counter-Strike 2")
        self.assertEqual(self.monitor.get_process_name(10), "cs2.exe")
        self.assertIn("Modo Jogo", self.monitor.current_profile)

    def test_hardware_boost_works_independently_of_priority_and_rolls_back(self):
        self.priority_enabled = False
        self.hardware_boost_enabled = True
        self.monitor.set_hardware_boost_enabled(True)

        # Focus PID 10 -> priority remains NORMAL, affinity unleashes to all 12 threads
        self.monitor._on_foreground_changed(10, "Chrome")
        self.assertEqual(self.procs[10].priority, self.optimizer.NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.procs[10].cpu_affinity(), list(range(12)))
        self.assertEqual(self.monitor._hardware_boost_pid, 10)

        # Switch focus to PID 20 -> PID 10 affinity rolls back to [0, 1], PID 20 unleashes to 12 threads
        self.monitor._on_foreground_changed(20, "VS Code")
        self.assertEqual(self.procs[10].cpu_affinity(), [0, 1])
        self.assertEqual(self.procs[20].cpu_affinity(), list(range(12)))

        # Disable hardware boost -> PID 20 affinity rolls back immediately
        self.hardware_boost_enabled = False
        self.monitor.set_hardware_boost_enabled(False)
        self.assertEqual(self.procs[20].cpu_affinity(), [0, 1])
        self.assertIsNone(self.monitor._hardware_boost_pid)

    def test_atomic_config_save_and_reload_sanitizes_explorer(self):
        import json
        import gui

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = Path(tmpdir) / "config.json"
            cfg.write_text(json.dumps({"vip_apps": ["explorer.exe", "cs2.exe"], "priority_opt_in": True}), encoding="utf-8")
            with patch.object(gui, "CONFIG_FILE", cfg):
                dummy = gui.App.__new__(gui.App)
                vip_apps, _trim, prio, hw, diag = dummy.load_config()
                self.assertEqual(vip_apps, ["cs2.exe"])
                self.assertTrue(prio)
                self.assertFalse(hw)
                self.assertTrue(diag)
                persisted = json.loads(cfg.read_text(encoding="utf-8"))
                self.assertEqual(persisted["vip_apps"], ["cs2.exe"])

    def test_single_instance_guard_blocks_duplicate_and_signals_primary(self):
        suffix = uuid.uuid4().hex
        mutex_name = f"Local\\ThreadOptimizer_TestMutex_{suffix}"
        event_name = f"Local\\ThreadOptimizer_TestEvent_{suffix}"

        primary = SingleInstanceGuard(mutex_name=mutex_name, event_name=event_name)
        secondary = SingleInstanceGuard(mutex_name=mutex_name, event_name=event_name)
        try:
            self.assertTrue(primary.acquire())
            self.assertFalse(primary.consume_activation_signal())

            self.assertFalse(secondary.acquire())
            self.assertTrue(primary.consume_activation_signal())
        finally:
            secondary.release()
            primary.release()


if __name__ == "__main__":
    unittest.main()
