"""Regression tests for long sessions, disk stalls and graceful Windows logoff."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.auto_purge import AutoPurgeWorker
from core.disk_policy import DiskPolicy, latency_ms
from core.memory_policy import PressurePolicy
from core.monitor import ProcessMonitor
from core.session_end import SessionEnd, WM_QUERYENDSESSION, WM_ENDSESSION, WM_NCDESTROY
from gui import App, set_panel_polling
from tools.analyze_memory import analyze, disk_summary, marker_summary, session_trends


class DiskProtectionTests(unittest.TestCase):
    def test_real_stall_and_hysteresis(self):
        policy = DiskPolicy()
        self.assertFalse(policy.observe(0, 4.03))
        for at, latency in enumerate((598.68, 2334.73, 1583.72, 41.87, 71.8, 1.31), 1):
            self.assertTrue(policy.observe(at * 5, latency))
        self.assertFalse(policy.observe(35, 1.23))

    def test_no_action_on_isolated_medium_spike(self):
        policy = DiskPolicy()
        self.assertFalse(policy.observe(0, 120))
        self.assertFalse(policy.observe(5, 1))
        self.assertFalse(policy.observe(10, 50))
        self.assertTrue(policy.observe(15, 50))

    def test_invalid_counter_cannot_trigger_or_claim_recovery(self):
        self.assertIsNone(latency_ms({"disk_read_latency_ms": -1, "disk_write_latency_ms": float("nan")}))
        self.assertEqual(latency_ms({"disk_write_latency_ms": 301.2}), 301.2)
        policy = DiskPolicy()
        self.assertTrue(policy.observe(0, 300))
        self.assertTrue(policy.observe(5, None))
        self.assertTrue(policy.observe(10, None))
        self.assertFalse(policy.observe(25, None))
        self.assertFalse(policy.observe(30, 80))
        self.assertFalse(policy.observe(80, 80))

    def test_stale_measurement_releases_protection_and_clears_peak(self):
        changes = []
        worker = AutoPurgeWorker(disk_callback=changes.append)
        worker._paging = (11, {"disk_write_latency_ms": 2})
        worker._peak_ms = 400
        worker.disk_busy = True
        with patch("core.auto_purge.time.monotonic", side_effect=[12, 13, 40]):
            self.assertEqual(worker._latest_paging()["disk_peak_ms"], 400)
            self.assertIsNone(worker._latest_paging()["disk_peak_ms"])
            self.assertIsNone(worker._latest_paging()["disk_write_latency_ms"])
        self.assertEqual(changes, [False])

    def test_slow_disk_defers_automatic_scan_without_spending_cooldown(self):
        worker = AutoPurgeWorker()
        worker.disk_busy = True
        with patch.object(worker, "_request_diagnostic") as run:
            self.assertTrue(worker._update_pressure_state(99, 0))
            self.assertTrue(worker._policy.state.cleanup)
            run.assert_not_called()
            worker.disk_busy = False
            worker._update_pressure_state(98, 15)
            run.assert_called_once()

    def test_stop_automatic_enumeration_but_keep_manual_scan_available(self):
        worker = AutoPurgeWorker()
        state = PressurePolicy().evaluate(0, 99)

        def rows(stats, *, cancelled, **kwargs):
            if cancelled():
                stats.reason = "cancelled"
            return []

        worker.disk_busy = True
        with patch("core.auto_purge.process_memory", side_effect=rows), patch("core.auto_purge.log_runtime_sample"):
            self.assertEqual(worker.collect_memory_pressure_diagnostic(state=state), {"cancelled": True})
            self.assertEqual(worker.collect_memory_pressure_diagnostic()["reason"], "manual")

    def test_worker_keeps_sampling_after_transient_counter_failure(self):
        worker = AutoPurgeWorker()
        stop = worker._stop_event
        with patch("core.auto_purge.PagingCounters") as counters, patch.object(stop, "wait", side_effect=[False, True]):
            counters.return_value.collect.side_effect = [OSError(), {"disk_write_latency_ms": 260}]
            worker._read_paging(stop)
            self.assertTrue(worker.disk_busy)
            self.assertEqual(worker._peak_ms, 260)
            self.assertEqual(counters.return_value.close.call_count, 2)

    def test_no_graph_in_tray_and_no_duplicate_focus_change_when_opening(self):
        opt = Mock()
        opt.graph.resolve_cluster.return_value = {42, 43}
        monitor = ProcessMonitor(opt)
        monitor.set_panel_visible(False)
        with patch.object(monitor, "_resolve_process_identity", return_value=((42, 12), "app.exe")):
            monitor._on_foreground_changed(42)
            opt.graph.resolve_cluster.assert_not_called()
            monitor.set_panel_visible(True)
            monitor._on_foreground_changed(42, refresh_graph=True)
            opt.graph.resolve_cluster.assert_called_once_with(42)
            opt.restore_cluster.assert_called_once()
            self.assertEqual(monitor.current_cluster, {42, 43})

    def test_one_pressure_source_cannot_release_the_other(self):
        opt = Mock()
        monitor = ProcessMonitor(opt, priority_enabled_callback=lambda: True)
        monitor.running = True
        monitor._on_disk(True)
        monitor._schedule_maintenance(PressurePolicy().evaluate(0, 20))
        with patch.object(monitor, "_resolve_process_identity", return_value=((42, 12), "app.exe")):
            monitor._on_foreground_changed(42, force=True)
        opt.restore_cluster.assert_called_once()
        opt.graph.resolve_cluster.assert_not_called()
        opt.set_priority.assert_not_called()
        monitor._schedule_maintenance(PressurePolicy().evaluate(15, 99))
        monitor._on_disk(False)
        self.assertTrue(monitor.restricted)


class WindowTests(unittest.TestCase):
    def test_logoff_query_and_cancel_are_side_effect_free(self):
        on_end = Mock()
        bridge = SessionEnd(on_end)
        self.assertEqual(bridge._dispatch(1, WM_QUERYENDSESSION, 0, 0, 1, 0), 1)
        self.assertEqual(bridge._dispatch(1, WM_ENDSESSION, 0, 0, 1, 0), 0)
        on_end.assert_not_called()
        for _ in range(2):
            self.assertEqual(bridge._dispatch(1, WM_ENDSESSION, 1, 0, 1, 0), 0)
        on_end.assert_called_once()

    def test_detach_session_callback_on_window_destruction(self):
        bridge = SessionEnd(Mock())
        bridge.hwnd = 42
        bridge._api = Mock()
        bridge._dispatch(42, WM_NCDESTROY, 0, 0, 1, 0)
        bridge._api.RemoveWindowSubclass.assert_called_once()
        self.assertIsNone(bridge.hwnd)
        bridge._api.DefSubclassProc.assert_called_once()

    def test_logoff_limits_wait_to_focus_restore_only(self):
        dummy = SimpleNamespace(monitor=Mock(), quit=Mock(), _closing=False, _compression_busy=True,
                                is_running=True, tray_icon=Mock())
        App._end_session(dummy)
        dummy.monitor.stop.assert_called_once_with(wait=False)
        dummy.monitor.monitor_thread.join.assert_called_once_with(timeout=0.2)
        dummy.tray_icon.stop.assert_not_called()
        dummy.quit.assert_called_once()

    def test_tray_intervals_and_restore(self):
        with patch("gui.ctk.AppearanceModeTracker", SimpleNamespace(update_loop_interval=30)) as theme, \
                patch("gui.ctk.ScalingTracker", SimpleNamespace(update_loop_interval=100)) as scale:
            set_panel_polling(False)
            self.assertEqual((theme.update_loop_interval, scale.update_loop_interval), (2000, 1000))
            set_panel_polling(True)
            self.assertEqual((theme.update_loop_interval, scale.update_loop_interval), (300, 100))

    def test_tray_redraws_are_deferred_and_bounded(self):
        dummy = Mock(_ui_lock=threading.Lock(), _closing=False, is_running=True, _deferred_labels={})
        dummy.state.return_value = "withdrawn"
        redraw = Mock()
        for i in range(100):
            dummy._ui_pending = {"focus": (redraw, (i,))}
            App._drain_ui(dummy)
        redraw.assert_not_called()
        self.assertEqual(dummy._deferred_labels, {"focus": (redraw, (99,))})


class OfflineTests(unittest.TestCase):
    @staticmethod
    def sample(seconds, **kwargs):
        stamp = datetime(2026, 12, 22, 19) + timedelta(seconds=seconds)
        sample = {"pid": "1", "at": stamp.strftime("%Y-%m-%d %H:%M:%S,%f")[:23],
                  "disk_read_latency_ms": 0.5, "memory_pressure": False}
        return sample | kwargs

    def test_marker_uses_only_two_minutes_before_and_one_after_same_process(self):
        marker = self.sample(150)
        rows = [self.sample(10), self.sample(30), self.sample(40, pid="2"),
                self.sample(210, disk_peak_ms=580), self.sample(211)]
        report = marker_summary([(marker["at"], "1", True)], rows)[0]
        self.assertEqual(report["samples"], 2)
        self.assertEqual(report["disk"]["ge_250ms"], 1)
        self.assertEqual(report["disk"]["ge_50ms_without_memory_pressure"], 1)
        self.assertIsNone(report["disk"]["observed_disk_pressure"])

    def test_marker_does_not_pull_in_later_session_with_same_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "thread_optimizer.log"
            path.write_text(
                "2026-12-22 10:00:00,000 INFO 1 gui - slowdown_marker observing=False\n"
                "2026-12-22 10:00:01,000 INFO 1 gui - telemetry_worker_started\n"
                '2026-12-22 10:00:02,000 INFO 1 bg - runtime_sample={"event":"runtime_sample",'
                '"ram_percent":50,"ram_available_mib":8000,"sample_duration_ms":5}\n'
                "2026-12-22 10:00:03,000 INFO 1 gui - slowdown_marker observing=True\n",
                encoding="utf-8")
            markers = analyze(path.parent)["slowdown_markers"]
            self.assertEqual([item["samples"] for item in markers], [0, 1])
            self.assertFalse(markers[0]["observing"])
            self.assertTrue(markers[1]["observing"])

    def test_no_fabricated_pressure_from_missing_metrics(self):
        record = self.sample(15, disk_read_latency_ms=None)
        self.assertNotIn("worst", disk_summary([record]))

    def test_window_excludes_warmup_and_splits_restarts_and_gaps(self):
        rows = [self.sample(i * 15, process_private_mib=i, warmup=(i == 0)) for i in range(241)]
        rows.extend([self.sample(3615, warmup=True), self.sample(3675), self.sample(3690, pid="2")])
        sessions = session_trends(rows)
        self.assertEqual(len(sessions), 4)
        self.assertEqual(sessions[0]["first_30_min_medians"]["process_private_mib"], 60)
        self.assertEqual(sessions[0]["last_30_min_medians"]["process_private_mib"], 180.5)
        self.assertNotIn("last_30_min_medians", sessions[1])
