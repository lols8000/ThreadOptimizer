import logging
import threading
import unittest
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import compression, observability
from core.auto_purge import AutoPurgeWorker
from core.memory_policy import PressurePolicy
from core.monitor import ProcessMonitor
from core.optimizer import ThreadOptimizer
from core.process_graph import ProcessTreeGraph
from core.windows_memory import MIB, PagingCounters, ScanStats, process_memory
from gui import App, memory_advice


class PolicyTests(unittest.TestCase):
    def test_real_commit_peak_triggers_immediate_relief_below_ram_threshold(self):
        state = PressurePolicy().evaluate(0, 81.0, 99.6, available_mib=3103.8, headroom_mib=92)
        self.assertTrue(state.active and state.critical and state.cleanup and state.diagnose)
        self.assertEqual(state.reason, "commit")

    def test_real_ram_peak_triggers_without_waiting_for_commit(self):
        state = PressurePolicy().evaluate(0, 99.3, 87.01, available_mib=111.3)
        self.assertTrue(state.critical and state.active)
        self.assertEqual(state.reason, "ram")

    def test_pressure_requires_consecutive_samples_and_two_signals_for_recovery(self):
        policy = PressurePolicy()
        self.assertFalse(policy.evaluate(0, 55, 90).active)
        self.assertFalse(policy.evaluate(15, 55, 91).active)
        self.assertTrue(policy.evaluate(30, 55, 93).active)
        self.assertTrue(policy.evaluate(45, 55, 86).active)
        self.assertTrue(policy.evaluate(60, 81, 81).active)
        self.assertFalse(policy.evaluate(75, 73, 84).active)

    def test_delayed_sample_and_config_gates(self):
        policy = PressurePolicy()
        policy.evaluate(0, 87)
        policy.evaluate(15, 87)
        self.assertEqual(policy.evaluate(80, 89).streak, 1)
        result = policy.evaluate(95, 98, diagnostics=False, cleanup=False)
        self.assertTrue(result.active)
        self.assertFalse(result.cleanup or result.diagnose)

    def test_repeated_pressure_spreads_scans_and_cleans_only_on_entry(self):
        policy = PressurePolicy()
        states = [(t, policy.evaluate(t, 96, 92)) for t in range(0, 751, 15)]
        self.assertEqual([t for t, s in states if s.cleanup], [0])
        self.assertEqual([t for t, s in states if s.diagnose], [0, 60, 180, 420, 720])

    def test_rapid_relapse_keeps_cooldown(self):
        policy = PressurePolicy()
        policy.evaluate(0, 98)
        policy.evaluate(15, 60)
        result = policy.evaluate(30, 56, 98)
        self.assertTrue(result.critical)
        self.assertFalse(result.cleanup or result.diagnose)


class DiagnosticsTests(unittest.TestCase):
    def test_blocked_scan_never_blocks_sampling_or_starts_a_second_scan(self):
        entered, release, completed = threading.Event(), threading.Event(), threading.Event()
        worker = AutoPurgeWorker()

        def stalled(**kw):
            entered.set()
            release.wait(3)
            return []

        def sample():
            worker._update_pressure_state(99, 0)
            completed.set()

        with patch("core.auto_purge.process_memory", side_effect=lambda *a, **kw: stalled(**kw)) as scan, \
                patch("core.auto_purge.log_runtime_sample"):
            try:
                threading.Thread(target=sample, daemon=True).start()
                self.assertTrue(entered.wait(1))
                self.assertTrue(completed.wait(1))
                worker._update_pressure_state(98, 60)
                self.assertEqual(worker.collect_memory_pressure_diagnostic(), {"busy": True})
                self.assertEqual(scan.call_count, 1)
            finally:
                worker.stop()
                release.set()
                if worker._diagnostic_thread:
                    worker._diagnostic_thread.join(timeout=1)

    def test_partial_coverage_and_private_bytes_aggregation(self):
        def sample(stats, **kwargs):
            stats.scanned, stats.denied, stats.truncated, stats.reason = 4, 1, True, "budget"
            yield 20, "browser.exe", 500, MIB * 3, MIB, 5
            yield 21, "browser.exe", 501, MIB * 4, MIB, 7
            yield 22, "other.exe", 502, MIB * 6, MIB, 8

        with patch("core.auto_purge.process_memory", side_effect=sample), \
                patch("core.auto_purge.log_runtime_sample"):
            report = AutoPurgeWorker().collect_memory_pressure_diagnostic()
        self.assertEqual(report["top_consumers"][0]["name"], "other.exe")
        self.assertEqual(report["top_apps_total"][0]["total_private_mib"], 7)
        self.assertTrue(report["scan_truncated"])
        self.assertEqual(report["access_denied_count"], 1)
        self.assertNotIn("pid", report["top_consumers"][0])

    def test_cancelled_scan_closes_snapshot_before_opening_any_process(self):
        stats = ScanStats()
        with patch("core.windows_memory._snapshot", return_value=51), \
                patch("core.windows_memory._first", return_value=True), \
                patch("core.windows_memory._open") as op, patch("core.windows_memory._close") as close:
            self.assertEqual(list(process_memory(stats, deadline=5, limit=10, cancelled=lambda: True)), [])
        op.assert_not_called()
        close.assert_called_once_with(51)
        self.assertEqual(stats.reason, "cancelled")

    def test_first_paging_rates_are_unavailable_and_stale_samples_expire(self):
        pdh = PagingCounters()
        with patch("core.windows_memory.win32pdh") as api:
            api.GetFormattedCounterValue.return_value = (0, 0.025)
            self.assertIsNone(pdh.collect()["disk_read_latency_ms"])
            self.assertEqual(pdh.collect()["disk_read_latency_ms"], 25.0)
            pdh.close()
            api.CloseQuery.assert_called_once()
        worker = AutoPurgeWorker()
        worker._paging = (1, {"swap_percent": 91.0})
        with patch("core.auto_purge.time.monotonic", return_value=90):
            self.assertIsNone(worker._latest_paging()["swap_percent"])

    def test_restart_defers_paging_until_old_worker_exits(self):
        worker = AutoPurgeWorker()
        worker.running = True
        previous = Mock()
        previous.is_alive.side_effect = [True, False]
        worker._paging_thread = previous
        with patch("core.auto_purge.threading.Thread") as factory:
            worker._latest_paging()
            factory.assert_not_called()
            worker._latest_paging()
            worker._latest_paging()
            factory.assert_called_once()
            factory.return_value.start.assert_called_once()
            self.assertIs(factory.call_args.kwargs["args"][0], worker._stop_event)

    def test_pause_from_the_window_does_not_join_background_workers(self):
        monitor = ProcessMonitor(Mock())
        monitor.running = True
        monitor.monitor_thread = Mock()
        worker = monitor.auto_purge_worker
        worker.running = True
        worker.worker_thread = Mock()
        monitor.stop(wait=False)
        self.assertTrue(monitor._stop.is_set())
        self.assertTrue(worker._stop_event.is_set())
        worker.worker_thread.join.assert_not_called()
        monitor.monitor_thread.join.assert_not_called()

    def test_expired_graph_entries_reclaimed_without_touching_live_state(self):
        graph = ProcessTreeGraph()
        graph.cache = {1: (1, {1}, 0), 2: (1, {2}, 29)}
        with patch("core.process_graph.time.monotonic", return_value=30):
            self.assertEqual(graph.prune(), 1)
            self.assertEqual(list(graph.cache), [2])
            self.assertEqual(graph.prune(pressure=True), 1)
        self.assertEqual(graph.cache, {})

    def test_pressure_releases_focus_and_clears_only_rebuildable_state(self):
        optimizer = ThreadOptimizer()
        monitor = ProcessMonitor(optimizer, priority_enabled_callback=lambda: True)
        monitor.running = True
        process = Mock(pid=123)
        process.create_time.return_value = 100.0
        process.name.return_value = "app.exe"
        current = [32]

        def nice(value=None):
            if value is not None:
                current[0] = value
            return current[0]

        process.nice.side_effect = nice
        with patch("core.monitor.psutil.Process", return_value=process), \
                patch.object(monitor, "_foreground_pid", return_value=123), \
                patch.object(optimizer.graph, "resolve_cluster", return_value={123}) as resolve:
            monitor._on_foreground_changed(123)
            self.assertEqual(current[0], optimizer.BOOST_PRIORITY_CLASS)
            optimizer.graph.cache[123] = (100, {123}, 1)
            state = PressurePolicy().evaluate(0, 99.3, 87.01)
            monitor._schedule_maintenance(state)
            monitor._prune(state.cleanup)
            monitor._on_foreground_changed(123, force=True)
            self.assertEqual(current[0], 32)
            self.assertEqual(monitor.pid_cache, {})
            self.assertEqual(optimizer.graph.cache, {})
            self.assertEqual(resolve.call_count, 1)
            monitor._schedule_maintenance(PressurePolicy().evaluate(15, 72, 77))
            monitor._on_foreground_changed(123, force=True)
            self.assertEqual(current[0], optimizer.BOOST_PRIORITY_CLASS)
            monitor.stop()
            self.assertEqual(current[0], 32)


class UiAndCompressionTests(unittest.TestCase):
    def test_advice_uses_the_largest_measured_application(self):
        self.assertFalse(memory_advice([]))
        self.assertFalse(memory_advice([{"name": "unknown.exe"}, {"name": "chrome.exe"}]))
        self.assertIn("Economia", memory_advice([{"name": "CHROME.EXE"}]))
        self.assertIn("WSL", memory_advice([{"name": "VmmemWSL"}]))

    def test_ui_coalesces_without_tk_calls_from_workers(self):
        dummy = SimpleNamespace(_ui_lock=threading.Lock(), _closing=False, _ui_pending={})
        for i in range(500):
            App._post_ui(dummy, "focus", str, i)
        self.assertEqual(dummy._ui_pending, {"focus": (str, (499,))})

    def test_no_implicit_system_change_or_rollback_without_known_activation(self):
        with patch("core.compression._execute") as execute:
            with self.assertRaises(ValueError):
                compression.request("restore")
            with self.assertRaises(ValueError):
                compression.request("other")
            execute.assert_not_called()

    def test_query_cancellation_and_no_preexisting_compression_rollback(self):
        dummy = SimpleNamespace(_compression_busy=False, _request_compression=Mock(),
                                compression_btn=Mock(), _config={})
        with patch("gui.messagebox.askyesno", return_value=False), patch("gui.messagebox.showinfo"):
            App._compression_options(dummy)
            App._compression_result(dummy, "query", compression.Result.ENABLED)
            App._compression_result(dummy, "query", compression.Result.DISABLED)
        dummy._request_compression.assert_not_called()

    def test_fixed_commands_and_cancelled_elevation(self):
        with patch("core.compression.shell.ShellExecuteEx") as launch, \
                patch("core.compression.win32event.WaitForSingleObject", return_value=0), \
                patch("core.compression.win32process.GetExitCodeProcess", return_value=10):
            self.assertEqual(compression.request("query"), compression.Result.ENABLED)
            self.assertNotIn("Enable-MMAgent", launch.call_args.kwargs["lpParameters"])
            self.assertEqual(launch.call_args.kwargs["lpVerb"], "runas")
            launch.return_value["hProcess"].Close.assert_called_once()
        error = OSError("cancelled")
        error.winerror = 1223
        with patch("core.compression._execute", side_effect=error):
            self.assertEqual(compression.request("enable"), compression.Result.CANCELLED)

    def test_log_backlog_compresses_only_pending_payload_and_replays_it_losslessly(self):
        q = Queue(maxsize=20)
        handler = observability.DroppingQueueHandler(q)
        listener = observability.LocalLogListener(q)
        for _ in range(16):
            q.put(None)
        original = "telemetria — " * 200
        record = logging.LogRecord("demo", logging.INFO, __file__, 1, original, (), None)
        prepared = handler.prepare(record)
        handler.enqueue(prepared)
        self.assertGreater(handler.compressed_bytes_saved, 0)
        self.assertIsInstance(prepared.msg, bytes)
        self.assertNotIn("message", prepared.__dict__)
        self.assertEqual(listener.prepare(prepared).getMessage(), original)
        self.assertEqual(record.getMessage(), original)


if __name__ == "__main__":
    unittest.main()
