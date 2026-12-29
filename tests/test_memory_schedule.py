"""Exercise scheduling, guards and native boundaries without touching other programs."""
from dataclasses import replace
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from core import file_cache, recovery, windows_cleanup as native
from core.auto_purge import AutoPurgeWorker
from core.memory_cleaner import MemoryCleaner, Schedule
from core.windows_memory import MIB
from gui import App


A = native.Candidate(99, 123, "a.exe", 200 * MIB, 1000)
B = replace(A, pid=101, name="b.exe")


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.stop = threading.Event()
        self.stop.wait = Mock(return_value=False)
        self.disk = Mock(return_value=None)
        self.c = MemoryCleaner(threading.Lock(), self.disk, clock=lambda: self.now)
        self.c.begin(self.stop)
        self.results = []
        self.c.on_result = self.results.append
        self.names = self.enterContext(patch("core.memory_cleaner.executable_names", return_value=set()))
        self.scan = self.enterContext(patch.object(native, "background_candidates", return_value=(A, B)))
        self.legacy = self.enterContext(patch.object(native, "candidates", return_value=[A]))
        self.trim = self.enterContext(patch.object(native, "trim_one", return_value=("applied", 90.5)))
        self.flush = self.enterContext(patch.object(file_cache, "flush_authorized_cache", return_value=("applied", None)))
        self.manual = self.enterContext(patch.object(file_cache, "flush_file_cache"))
        self.ram = self.enterContext(patch("core.memory_cleaner.psutil.virtual_memory",
                                           return_value=SimpleNamespace(available=MIB, percent=82)))
        self.enterContext(patch("core.memory_cleaner.log_runtime_sample"))
        self.enterContext(patch("core.memory_cleaner.threading.Thread",
                                side_effect=lambda **kw: SimpleNamespace(start=kw["target"])))

    def tick(self, now, ram):
        self.now = now
        self.ram.return_value.percent = ram
        self.c.observe(ram)

    def test_four_switches_coalesce_simultaneous_triggers_and_skip_missed_intervals(self):
        self.c.set_automatic(True)
        self.c.set_schedule(Schedule(True, True, True, True))
        self.tick(0, 80)
        self.tick(280, 75)
        self.names.assert_not_called()
        self.tick(300, 83)
        self.tick(315, 90)
        self.assertEqual([(r["trigger"], r["action"]) for r in self.results],
                         [("timer", "batch"), ("timer", "file_cache")])
        self.assertEqual(self.results[0]["trimmed"], 2)
        self.assertEqual(self.results[0]["rss_decrease_mib"], 181)
        self.tick(2500, 55)
        self.tick(2515, 81)
        self.assertEqual(self.trim.call_count, 4)
        self.assertEqual(self.flush.call_count, 2)
        self.manual.assert_not_called()
        self.legacy.assert_not_called()

    def test_pressure_rechecks_actual_value_and_does_not_enable_other_action(self):
        self.c.set_schedule(Schedule(batch_high=True))
        self.tick(0, 80)
        self.scan.assert_not_called()
        self.tick(15, 80.1)
        self.tick(60, 90)
        self.assertEqual(self.trim.call_count, 2)
        self.ram.return_value.percent = 78
        self.now = 315
        self.c.observe(90)
        self.assertEqual(self.results[-1]["result"], "recovered")
        self.flush.assert_not_called()

    def test_timer_runs_at_low_ram_and_high_cache_does_not_turn_into_timer(self):
        self.c.set_schedule(Schedule(batch_timer=True, cache_high=True))
        self.tick(20, 88)
        self.scan.assert_not_called()
        self.flush.assert_called_once()
        self.tick(320, 40)
        self.assertEqual([row["trigger"] for row in self.results], ["high", "timer"])
        self.flush.assert_called_once()
        self.manual.assert_not_called()

    def test_cache_timer_alone_and_no_uac_when_privilege_missing(self):
        self.c.set_schedule(Schedule(cache_timer=True))
        self.flush.return_value = ("permission", None)
        self.tick(250, 99)
        self.flush.assert_not_called()
        self.tick(300, 47)
        self.tick(390, 47)
        self.flush.assert_called_once()
        self.manual.assert_not_called()
        self.scan.assert_not_called()
        self.assertEqual(self.results[-1]["result"], "permission")

    def test_shutdown_and_revocation_in_worker(self):
        self.c.set_schedule(Schedule(batch_high=True, cache_high=True))
        self.scan.side_effect = lambda *args: (self.c.set_schedule(Schedule()) or (A,))
        self.trim.side_effect = lambda target, excluded, check, **kw: (check(), None)
        self.tick(10, 90)
        self.assertEqual(self.results[-1]["result"], "stopped")
        self.flush.assert_not_called()
        self.stop.set()
        self.c.set_schedule(Schedule(cache_timer=True))
        self.tick(705, 50)
        self.flush.assert_not_called()

    def test_invalid_config_busy_retry_and_disallow_memclean(self):
        with self.assertRaises(ValueError):
            Schedule(batch_high="true")
        self.c.set_schedule(Schedule(batch_timer=True, cache_timer=True))
        with self.c.scan_lock:
            self.tick(300, 75)
        self.names.assert_not_called()
        self.names.return_value = {"memclean.exe"}
        self.tick(315, 89)
        self.assertEqual([row["result"] for row in self.results], ["memclean"] * 2)
        self.trim.assert_not_called()
        self.flush.assert_not_called()

    def test_only_confirmed_batch_is_used_and_previews_cannot_be_replayed(self):
        confirmed = []
        self.c.preview("batch", confirmed.append)
        self.trim.assert_not_called()
        self.scan.return_value = (replace(A, pid=421),)
        self.c.confirm(confirmed[0], True)
        self.assertEqual([c.args[0] for c in self.trim.call_args_list], [A, B])
        self.assertTrue(all(c.kwargs["background"] for c in self.trim.call_args_list))
        self.assertFalse(self.c.confirm(confirmed[0], True))
        self.c.set_schedule(Schedule(cache_high=True))
        self.tick(200, 90)
        self.flush.assert_not_called()

    def test_denial_does_not_discard_the_next_target(self):
        denied = OSError()
        denied.winerror = 5
        self.c.set_schedule(Schedule(batch_high=True))
        self.trim.side_effect = [denied, ("applied", 0.5)]
        self.tick(10, 82)
        self.assertEqual((self.results[0]["trimmed"], self.results[0]["denied"]), (1, 1))

    def test_mid_batch_guard_stops_more_actions_and_keeps_partial_measurement(self):
        self.c.set_schedule(Schedule(batch_high=True))
        self.scan.return_value = (A, B, replace(B, pid=104))
        self.trim.side_effect = [("applied", 4.5), ("disk", None)]
        self.tick(0, 82)
        row = self.results[0]
        self.assertEqual((row["trimmed"], row["interrupted"], row["selected"]), (1, "disk", 3))
        self.assertEqual(self.trim.call_count, 2)

    def test_error_in_second_request_is_attributed_to_cache_and_not_retried(self):
        self.c.set_schedule(Schedule(True, True, True, True))
        denied = OSError()
        denied.winerror = 1314
        self.flush.side_effect = denied
        self.tick(300, 85)
        self.tick(315, 85)
        self.assertEqual([(v["action"], v["result"]) for v in self.results],
                         [("batch", "applied"), ("file_cache", "permission")])
        self.flush.assert_called_once()

    def test_pending_preview_blocks_schedule_until_rejected(self):
        self.c.set_schedule(Schedule(batch_timer=True))
        self.now = 295
        items = []
        self.c.preview("batch", items.append)
        self.tick(300, 88)
        self.trim.assert_not_called()
        self.c.confirm(items[0], False)
        self.tick(315, 88)
        self.assertEqual(self.trim.call_count, 2)

    def test_no_worker_burst_after_long_intervals_without_targets(self):
        self.c.set_automatic(True)
        self.legacy.return_value = []
        for t in range(0, 300, 15):
            self.tick(t, 83)
        self.assertLessEqual(self.legacy.call_count, 6)
        self.legacy.return_value = [A]
        for t in range(300, 615, 15):
            self.tick(t, 83)
        self.trim.assert_called_once()


class NativeSafetyTests(unittest.TestCase):
    def test_recent_watchdog_closes_windows_handles_and_fails_safe_on_denial(self):
        query, event = Mock(), Mock()
        with patch.object(recovery.events, "EvtQuery", return_value=query) as run, \
                patch.object(recovery.events, "EvtNext", side_effect=[[event], [], PermissionError()]):
            self.assertTrue(recovery.recent_watchdog())
            self.assertFalse(recovery.recent_watchdog())
            self.assertIsNone(recovery.recent_watchdog())
            self.assertIn("BugcheckCode", run.call_args.args[2])
            self.assertIn("307", run.call_args.args[2])
            self.assertEqual(query.Close.call_count, 3)
            event.Close.assert_called_once()

    def test_interrupt_peak_and_guard_persist_independently(self):
        w = AutoPurgeWorker()
        w.running = True
        w._paging_generation = w._stop_event
        w._paging = (102, {"disk_read_latency_ms": 1, "disk_write_latency_ms": 1, "page_reads_per_sec": 0})
        self.assertFalse(w._track_interrupts(97, {"interrupt_percent": None, "dpc_percent": float("nan")}))
        self.assertTrue(w._track_interrupts(100, {"interrupt_percent": 5.0, "dpc_percent": 0.5}))
        self.assertTrue(w._track_interrupts(105, {"interrupt_percent": 1.0}))
        with patch("core.auto_purge.time.monotonic", return_value=105):
            self.assertEqual(w._latest_paging()["interrupt_peak_percent"], 5.0)
            self.assertNotIn("interrupt_peak_percent", w._latest_paging())
            self.assertEqual(w._cleanup_blocked(), "interrupts")
        self.assertFalse(w._track_interrupts(130, {}))

    def test_foreground_visible_sibling_and_external_cleaner_block_native_action(self):
        images = {99: "a.exe", 101: "b.exe", 87: "b.exe"}
        with patch.object(native, "_desktop", return_value=(set(), {87}, 87)) as desktop, \
                patch.object(native, "process_images", return_value=images), \
                patch.object(native.win32ts, "ProcessIdToSessionId", return_value=1):
            self.assertTrue(native._still_background(A, set()))
            self.assertFalse(native._still_background(B, set()))
            self.assertFalse(native._still_background(A, {"a.exe"}))
            images[555] = "memclean.exe"
            self.assertFalse(native._still_background(A, set()))
            del images[555]
            desktop.return_value = (set(), set(), 99)
            self.assertFalse(native._still_background(A, set()))
            desktop.return_value = (set(), set(), None)
            self.assertFalse(native._still_background(A, set()))

    def test_real_native_gate_only_allows_quiet_identity_in_background(self):
        handle = MagicMock()
        with patch.object(native.win32api, "OpenProcess", return_value=handle), \
                patch.object(native, "_owner"), patch.object(native, "_inspect") as inspect, \
                patch.object(native, "_still_background", return_value=False) as valid, \
                patch.object(native, "_trim", return_value=True) as trim, patch.object(native, "_memory", return_value=False):
            inspect.return_value = A
            self.assertEqual(native.trim_one(A, set, lambda: None, background=True)[0], "changed")
            valid.return_value = True
            inspect.return_value = replace(A, cpu_ticks=A.cpu_ticks + native.BATCH_IDLE_TICKS + 1)
            self.assertEqual(native.trim_one(A, set, lambda: None, background=True)[0], "changed")
            trim.assert_not_called()
            inspect.return_value = A
            self.assertEqual(native.trim_one(A, set, lambda: None, background=True)[0], "applied")
            trim.assert_called_once()
            self.assertEqual(handle.Close.call_count, 3)

    def test_no_privilege_no_attempt_and_no_popup(self):
        with patch.object(file_cache, "has_quota_privilege", return_value=False), \
                patch.object(file_cache.win32security, "ImpersonateSelf") as impersonate, \
                patch.object(file_cache.shell, "ShellExecuteEx") as execute:
            self.assertEqual(file_cache.flush_authorized_cache(lambda: None), ("permission", None))
            impersonate.assert_not_called()
            execute.assert_not_called()

    def test_temporary_thread_token_reverted_on_guard_failure_and_on_success(self):
        with patch.object(file_cache, "has_quota_privilege", return_value=True), \
                patch.object(file_cache, "win32security") as sec, patch.object(file_cache.ct, "WinDLL") as library:
            sec.LookupPrivilegeValue.return_value = 8
            sec.GetTokenInformation.return_value = [(8, 2)]
            flush = library.return_value.SetSystemFileCacheSize
            self.assertEqual(file_cache.flush_authorized_cache(lambda: "stopped"), ("stopped", None))
            flush.assert_not_called()
            self.assertEqual(file_cache.flush_authorized_cache(lambda: None), ("applied", None))
            flush.assert_called_once_with(-1, -1, 0)
            sec.GetTokenInformation.return_value = []
            self.assertEqual(file_cache.flush_authorized_cache(lambda: None), ("permission", None))
            self.assertEqual(sec.RevertToSelf.call_count, 3)
            self.assertEqual(sec.OpenThreadToken.return_value.Close.call_count, 3)

    def test_pressure_causes_signal_once_but_stay_distinct_in_logs(self):
        states = []
        worker = AutoPurgeWorker(disk_callback=states.append)
        worker._publish_disk(False, 1, "latency", interrupts=True)
        self.assertFalse(worker.disk_busy)
        self.assertTrue(worker.interrupt_busy)
        worker._publish_disk(True, 260, "latency", interrupts=True)
        worker._publish_disk(True, 72, "latency", interrupts=False)
        worker._publish_disk(False, 1, "latency")
        self.assertEqual(states, [True, False])

    def test_bounded_discovery_sorts_large_processes_in_session_and_closes_handles(self):
        images = {p: f"{p}.exe" for p in range(10, 25)}
        handles = []
        def opened(_, __, pid):
            handle = MagicMock()
            handle.__int__.return_value = pid
            handles.append(handle)
            return handle

        def info(handle, counters, size):
            counters._obj.rss = 256 * MIB
            return True

        def inspect(pid, *_):
            return replace(A, pid=pid, name=images[pid], rss=pid * 32 * MIB)

        with patch.object(native, "_background_exclusions", return_value=({24}, {"23.exe"}, images)), \
                patch.object(native, "_owner"), patch.object(native, "_memory", side_effect=info), \
                patch.object(native.win32ts, "ProcessIdToSessionId", side_effect=lambda pid: int(pid == 22)), \
                patch.object(native.win32api, "OpenProcess", side_effect=opened) as op, \
                patch.object(native, "_inspect", side_effect=inspect), patch.object(native, "_trim") as trim, \
                patch.object(native.time, "monotonic", return_value=0):
            rows = native.background_candidates(set(), lambda: False)
            self.assertEqual([p.pid for p in rows], list(range(21, 13, -1)))
            self.assertEqual(len(handles), 12)
            self.assertTrue(all(call.args[0] == native.QUERY_LIMITED for call in op.call_args_list))
            self.assertTrue(all(handle.Close.call_count == 1 for handle in handles))
            self.assertEqual(native.background_candidates(set(), lambda: True), ())
            trim.assert_not_called()

    def test_delayed_change_cannot_cross_restart_or_confuse_rss_with_available(self):
        from tools.analyze_memory import relief_summary
        def sample(sec, amount, session=1):
            return dict(at=f"2026-12-28 12:00:{sec:02d},000", session=session, ram_available_mib=amount)
        event = dict(sample(4, 950), result="applied", action="batch", rss_decrease_mib=200, trimmed=3)
        rows = [sample(2, 1000), sample(50, 900, session=2)]
        self.assertIsNone(relief_summary([event], rows)["last_20"][0]["available_change_1min_mib"])
        rows.append(sample(58, 995))
        row = relief_summary([event], rows)["last_20"][0]
        self.assertEqual(row["available_change_1min_mib"], -5)
        self.assertEqual(row["trimmed"], 3)

    def test_all_actions_count_towards_summary_even_when_the_last_twenty_were_skipped(self):
        from tools.analyze_memory import relief_summary
        def sample(sec, amount):
            return dict(at=f"2026-12-28 12:00:{sec:02d},000", session=1, ram_available_mib=amount)
        applied = dict(sample(1, 900), result="applied")
        events = [applied] + [dict(sample(4, 900), result="disk")] * 20
        report = relief_summary(events, [sample(0, 1000), sample(55, 800)])
        self.assertEqual(report["available_change_1min_mib"]["median"], -200)
        self.assertEqual(report["lower_available_after_1min"], 1)
        self.assertEqual(len(report["last_20"]), 20)

    def test_close_to_tray_is_default_and_opt_out_quits(self):
        app = Mock(_verifying=False)
        app.quit_on_close_var.get.return_value = False
        App.on_closing(app)
        app.withdraw_window.assert_called_once()
        app.quit_on_close_var.get.return_value = True
        App.on_closing(app)
        app.quit_app.assert_called_once()

    def test_sampler_aborts_optional_scan_when_interrupt_guard_appears(self):
        worker = AutoPurgeWorker()
        def rows(stats, **kw):
            worker.interrupt_busy = True
            if kw["cancelled"]():
                stats.reason = "cancelled"
            return []
        with patch("core.auto_purge.process_memory", side_effect=rows):
            self.assertEqual(worker.collect_memory_pressure_diagnostic(state=Mock()), {"cancelled": True})

    def test_protection_and_confirmation_must_precede_opt_in(self):
        var = Mock()
        var.get.return_value = True
        app = Mock(_verifying=False, _recovery=True, cache_allowed=True, _config={},
                   schedule_vars={"batch_timer": var, "cache_high": var})
        with patch("gui.messagebox.askyesno", return_value=False) as prompt:
            App._toggle_schedule(app, "batch_timer")
            prompt.assert_not_called()
            app._recovery = False
            App._toggle_schedule(app, "batch_timer")
            app._apply_schedule.assert_not_called()
            prompt.return_value = True
            App._toggle_schedule(app, "cache_high")
            app._apply_schedule.assert_called_once()
            app.save_config.assert_not_called()
            self.assertEqual(app._config, {})


if __name__ == "__main__":
    unittest.main()
