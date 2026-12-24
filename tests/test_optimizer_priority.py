import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import psutil
from core import observability


class FakeProcess:
    def __init__(self, pid, created=1234.5, priority=32, name="app.exe", affinity=None):
        self.pid = pid
        self._created = created
        self.priority = priority
        self._name = name
        self._affinity = list(affinity) if affinity is not None else [0, 1]
        self.deny_restore = False

    def name(self):
        return self._name

    def create_time(self):
        return self._created

    def nice(self, value=None):
        if value is not None:
            if self.deny_restore and value != 0x00008000:
                raise psutil.AccessDenied(self.pid)
            self.priority = value
        return self.priority

    def cpu_affinity(self, value=None):
        if value is not None:
            self._affinity = list(value)
        return list(self._affinity)


class OptimizerPriorityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.log_directory = tempfile.TemporaryDirectory()
        cls.log_root_patch = patch.object(observability, "application_root", return_value=Path(cls.log_directory.name))
        cls.log_root_patch.start()
        from core.optimizer import ThreadOptimizer
        cls.optimizer_type = ThreadOptimizer

    @classmethod
    def tearDownClass(cls):
        observability.shutdown_logging()
        cls.log_root_patch.stop()
        cls.log_directory.cleanup()

    def setUp(self):
        self.optimizer = self.optimizer_type()
        native = patch.object(self.optimizer, "_native_settings")
        native.start()
        self.addCleanup(native.stop)
        self.process = FakeProcess(42)
        self.processes = {42: self.process}
        self.process_factory = patch("core.optimizer.psutil.Process", side_effect=lambda pid: self.processes[pid])
        self.process_factory.start()
        self.addCleanup(self.process_factory.stop)

    def test_priority_restore_uses_captured_value(self):
        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(self.process.priority, self.optimizer.BOOST_PRIORITY_CLASS)
        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.NORMAL_PRIORITY_CLASS))
        self.assertEqual(self.process.priority, 32)

    def test_cluster_boost_api_never_changes_priority(self):
        with patch.object(self.optimizer, "set_priority") as set_priority:
            self.optimizer.boost_cluster({42, 43})
        set_priority.assert_not_called()
        self.assertEqual(self.process.priority, 32)

    def test_high_priority_process_is_never_downgraded(self):
        self.process.priority = 0x00000080  # HIGH_PRIORITY_CLASS
        self.assertFalse(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(self.process.priority, 0x00000080)
        self.assertEqual(self.optimizer._original_priorities, {})

    def test_protected_shell_and_system_processes_are_never_boosted(self):
        self.process._name = "explorer.exe"
        self.assertFalse(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(self.process.priority, 32)
        self.assertEqual(self.optimizer._original_priorities, {})

    def test_failed_restore_preserves_snapshot_blocks_new_boost_and_recovers_on_retry(self):
        proc_b = FakeProcess(99, created=5555.0, priority=32, name="code.exe")
        self.processes[99] = proc_b

        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        self.process.deny_restore = True

        # Restoration fails with AccessDenied: snapshot must be preserved
        self.assertFalse(self.optimizer.set_priority(42, self.optimizer.NORMAL_PRIORITY_CLASS))
        self.assertIn((42, 1234.5), self.optimizer._original_priorities)

        # While failed restoration is still pending and unrecoverable, new boosts are refused
        self.assertFalse(self.optimizer.set_priority(99, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(proc_b.priority, 32)

        # Once transient AccessDenied clears, retry restores PID 42 and allows boosting PID 99
        self.process.deny_restore = False
        self.assertTrue(self.optimizer.set_priority(99, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(self.process.priority, 32)
        self.assertNotIn((42, 1234.5), self.optimizer._original_priorities)
        self.assertEqual(proc_b.priority, self.optimizer.BOOST_PRIORITY_CLASS)

    def test_retry_budget_still_allows_final_restore(self):
        self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS)
        self.process.deny_restore = True
        for _ in range(5):
            self.optimizer.restore_cluster()
        self.process.deny_restore = False
        self.optimizer.restore_cluster()
        self.assertTrue(self.optimizer.has_pending_restore())
        self.optimizer.restore_cluster(final=True)
        self.assertEqual(self.process.priority, 32)
        self.assertFalse(self.optimizer.has_tracked_mutations())

    def test_pid_reuse_after_denials_releases_block_without_mutation(self):
        self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS)
        self.process.deny_restore = True
        for _ in range(3):
            self.optimizer.restore_cluster()
        self.processes[42] = FakeProcess(42, created=9000, priority=self.optimizer.BOOST_PRIORITY_CLASS)
        self.optimizer.restore_cluster()
        self.assertFalse(self.optimizer.has_pending_restore())
        self.assertEqual(self.processes[42].priority, self.optimizer.BOOST_PRIORITY_CLASS)

    def test_pid_reuse_evicts_snapshot_without_mutating_new_process(self):
        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        # Simulate PID 42 exiting and being reused by a new process with priority 0x80 (HIGH)
        reused = FakeProcess(42, created=9999.0, priority=0x00000080, name="new_app.exe")
        self.processes[42] = reused

        self.optimizer.restore_cluster()
        self.assertEqual(reused.priority, 0x00000080)
        self.assertEqual(self.optimizer._original_priorities, {})

    def test_hardware_boost_unleashes_all_cores_and_rolls_back_affinity(self):
        self.optimizer.logical_cores = 12
        self.optimizer.all_core_indices = list(range(12))
        self.optimizer.set_hardware_boost_opt_in(True)

        self.assertEqual(self.process.cpu_affinity(), [0, 1])
        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.BOOST_PRIORITY_CLASS))
        self.assertEqual(self.process.cpu_affinity(), list(range(12)))

        self.assertTrue(self.optimizer.set_priority(42, self.optimizer.NORMAL_PRIORITY_CLASS))
        self.assertEqual(self.process.cpu_affinity(), [0, 1])


if __name__ == "__main__":
    unittest.main()
