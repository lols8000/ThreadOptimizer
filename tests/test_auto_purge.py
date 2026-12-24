import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import psutil
from core import observability


class FakeProcess:
    def cpu_percent(self, interval=None):
        return 6.0

    def memory_info(self):
        return SimpleNamespace(rss=32 * 1024 * 1024, private=24 * 1024 * 1024, num_page_faults=120)

    def io_counters(self):
        return SimpleNamespace(read_bytes=10, write_bytes=20)

    def num_threads(self):
        return 2


class TelemetryWorkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.log_directory = tempfile.TemporaryDirectory()
        cls.log_root_patch = patch.object(observability, "application_root", return_value=Path(cls.log_directory.name))
        cls.log_root_patch.start()
        from core.auto_purge import AutoPurgeWorker
        cls.worker_type = AutoPurgeWorker

    @classmethod
    def tearDownClass(cls):
        observability.shutdown_logging()
        cls.log_root_patch.stop()
        cls.log_directory.cleanup()

    def test_high_memory_pressure_is_logged_without_system_actions(self):
        optimizer = SimpleNamespace(
            clean_standby_cache=lambda: self.fail("standby purge must never run"),
            trim_background_processes=lambda **_kwargs: self.fail("process trim must never run"),
        )
        worker = self.worker_type(optimizer)
        worker.running = True

        def end_after_one_sample(_timeout):
            worker.running = False
            worker._stop_event.set()
            return True

        with patch("core.auto_purge.psutil.Process", return_value=FakeProcess()), \
                patch("core.auto_purge.psutil.virtual_memory", return_value=SimpleNamespace(percent=90.0, available=1, used=9)), \
                patch("core.auto_purge.psutil.swap_memory", return_value=SimpleNamespace(percent=0.0)), \
                patch("core.auto_purge.psutil.cpu_percent", return_value=5.0), \
                patch.object(worker._stop_event, "wait", side_effect=end_after_one_sample):
            worker._run()

        self.assertTrue(worker._stop_event.is_set())

    def test_warmup_sample_omits_unprimed_cpu_and_steady_sample_normalizes_cpu(self):
        clock_values = iter([
            100.0,   # warmup_started
            100.2,   # last_sample_clock (warmup took 200ms)
            100.25,  # sample 0 started (dt=0.05s < 1.0s -> warmup=True)
            100.26,  # sample 0 finished
            115.25,  # sample 1 started (dt=15.0s -> warmup=False)
            115.26,  # sample 1 finished
        ])
        optimizer = SimpleNamespace(logical_cores=12)
        worker = self.worker_type(optimizer, clock=lambda: next(clock_values))
        worker.running = True
        samples = []

        def wait_side_effect(_timeout):
            if len(samples) >= 2:
                worker.running = False
                worker._stop_event.set()
            return True

        with patch("core.auto_purge.psutil.Process", return_value=FakeProcess()), \
                patch("core.auto_purge.psutil.virtual_memory", return_value=SimpleNamespace(percent=40.0, available=8 * 1048576, used=8 * 1048576)), \
                patch("core.auto_purge.psutil.swap_memory", return_value=SimpleNamespace(percent=10.0)), \
                patch("core.auto_purge.psutil.cpu_percent", return_value=12.0), \
                patch("core.auto_purge.log_runtime_sample", side_effect=lambda _c, **kw: samples.append(kw)), \
                patch.object(worker._stop_event, "wait", side_effect=wait_side_effect):
            worker._run()

        self.assertEqual(len(samples), 2)
        first, second = samples[0], samples[1]
        self.assertTrue(first["warmup"])
        self.assertIsNone(first["cpu_percent"])
        self.assertIsNone(first["process_cpu_percent"])
        self.assertIsNone(first["process_cpu_percent_normalized"])
        self.assertEqual(first["warmup_duration_ms"], 200.0)

        self.assertFalse(second["warmup"])
        self.assertEqual(second["actual_interval_seconds"], 15.0)
        self.assertEqual(second["cpu_percent"], 12.0)
        self.assertEqual(second["process_cpu_percent"], 6.0)
        self.assertEqual(second["process_cpu_percent_normalized"], 0.5)
        self.assertEqual(second["process_private_mib"], 24.0)

    def test_three_consecutive_high_ram_samples_trigger_top5_diagnostic_with_cooldown_and_hysteresis(self):
        now = [1000.0]
        notifications = []
        worker = self.worker_type(
            SimpleNamespace(logical_cores=12),
            notify_callback=notifications.append,
            clock=lambda: now[0],
        )

        rows = [(100 + i, f"heavy_{i}.exe", 500 + i, (400 + i * 100) * 1048576,
                 (500 + i * 100) * 1048576, 1000 * i) for i in range(7)]

        recorded = []
        def scan_inline(proc, state):
            worker.collect_memory_pressure_diagnostic(proc, state=state)

        with patch("core.auto_purge.process_memory", return_value=rows), \
                patch.object(worker, "_request_diagnostic", side_effect=scan_inline), \
                patch("core.auto_purge.log_runtime_sample", side_effect=lambda _c, **kw: recorded.append(kw)):
            # Sample 1 & 2 >= 85%: no diagnostic yet
            worker._update_pressure_state(86.0, now[0])
            now[0] += 15.0
            worker._update_pressure_state(88.0, now[0])
            self.assertEqual(len(recorded), 0)

            # Sample 3 >= 85%: triggers read-only diagnostic
            now[0] += 15.0
            worker._update_pressure_state(91.0, now[0])
            self.assertEqual(len(recorded), 1)
            diag = recorded[0]
            self.assertEqual(diag["event"], "memory_pressure_diagnostic")
            self.assertEqual(len(diag["top_consumers"]), 5)
            # Sorted descending by private memory, basename only (no paths!)
            self.assertEqual(diag["top_consumers"][0]["name"], "heavy_6.exe")
            self.assertEqual(diag["top_consumers"][0]["private_mib"], 1000.0)
            self.assertEqual(len(notifications), 1)

            # Sample 4 within 60s cooldown: suppressed
            now[0] += 15.0
            worker._update_pressure_state(92.0, now[0])
            self.assertEqual(len(recorded), 1)

            # Hysteresis: dropping to 82% (<85% but >=80%) keeps episode active until <80%
            now[0] += 15.0
            worker._update_pressure_state(82.0, now[0])
            self.assertTrue(worker._in_pressure_episode)
            now[0] += 15.0
            worker._update_pressure_state(78.5, now[0])
            self.assertFalse(worker._in_pressure_episode)


if __name__ == "__main__":
    unittest.main()
