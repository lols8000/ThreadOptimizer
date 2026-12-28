"""No test performs a system-wide flush or trims another program."""
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from core import file_cache, windows_cleanup as native
from core.auto_purge import AutoPurgeWorker
from core.memory_cleaner import MemoryCleaner, RamStats, io_blocked
from core.windows_memory import MIB
from gui import App
from tools.analyze_memory import analyze


TARGET = native.Candidate(99, 123, "editor.exe", 200 * MIB, 1000)
CALM = dict(disk_read_latency_ms=1, disk_write_latency_ms=2, page_reads_per_sec=0)


class PolicyTests(unittest.TestCase):
    def test_mean_is_not_the_midpoint_and_memory_is_constant(self):
        stats = RamStats()
        for value in (10, 10, 40):
            data = stats.add(value)
        self.assertEqual(data, dict(ram_mean_percent=20, ram_min_percent=10, ram_max_percent=40, ram_samples=3))
        self.assertEqual(len(vars(stats)), 4)

    def test_io_fails_closed_on_stale_missing_invalid_and_high_values(self):
        self.assertIsNone(io_blocked(10, CALM, False))
        self.assertEqual(io_blocked(0, CALM, True), "disk")
        for age in (-0.1, 10.01, None):
            self.assertEqual(io_blocked(age, CALM, False), "no_counters")
        for key in CALM:
            for value in (-1, None, float("inf"), float("nan")):
                self.assertEqual(io_blocked(0, CALM | {key: value}, False), "no_counters")
            self.assertTrue(io_blocked(0, CALM | {key: 50}, False))
        self.assertEqual(io_blocked(0, CALM | {"disk_read_latency_ms": 25}, False), "disk")

    def test_peek_preserves_peak_and_recent_stall_survives_sampling(self):
        w = AutoPurgeWorker()
        w.running = True
        w._paging = (98, CALM)
        w._peak_ms = 500
        w._io_block_until = 101
        w._paging_generation = w._stop_event
        with patch("core.auto_purge.time.monotonic", return_value=100):
            self.assertEqual(w._cleanup_blocked(), "disk")
            self.assertEqual(w._latest_paging()["disk_peak_ms"], 500)
            self.assertEqual(w._cleanup_blocked(), "disk")
        with patch("core.auto_purge.time.monotonic", return_value=102):
            self.assertIsNone(w._cleanup_blocked())
            w.stop(wait=False)
            self.assertEqual(w._cleanup_blocked(), "no_counters")

    def test_verification_mode_and_rejected_checkbox_cannot_opt_in(self):
        app = Mock(_verifying=True, _closing=False, _config={})
        app.trim_var.get.return_value = True
        App._preview_relief(app, "trim")
        App._toggle_trim(app)
        app.cleaner.preview.assert_not_called()
        app._verifying = False
        with patch("gui.messagebox.askyesno", return_value=False):
            App._toggle_trim(app)
        app.trim_var.set.assert_called_with(False)
        app.save_config.assert_not_called()
        app.cleaner.set_automatic.assert_not_called()


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.stop = threading.Event()
        self.disk = Mock(return_value=None)
        self.lock = threading.Lock()
        self.c = MemoryCleaner(self.lock, self.disk, clock=lambda: self.now)
        self.c.begin(self.stop)
        self.results = []
        self.c.on_result = self.results.append
        self.enumerate = self.enterContext(patch("core.memory_cleaner.executable_names", return_value=set()))
        self.scan = self.enterContext(patch.object(native, "candidates", return_value=[TARGET]))
        self.trim = self.enterContext(patch.object(native, "trim_one", return_value=("applied", 155.1)))
        self.flush = self.enterContext(patch.object(file_cache, "flush_file_cache", return_value=("applied", None)))
        self.ram = self.enterContext(patch("core.memory_cleaner.psutil.virtual_memory",
                                           return_value=SimpleNamespace(available=MIB, percent=81)))
        self.log = self.enterContext(patch("core.memory_cleaner.log_runtime_sample"))
        self.enterContext(patch("core.memory_cleaner.threading.Thread",
                                side_effect=lambda **kw: SimpleNamespace(start=kw["target"])))

    def tick(self, *values):
        for value in values:
            self.c.observe(value)
            self.now += 15

    def preview(self, kind="trim"):
        items = []
        self.c.preview(kind, items.append)
        return items[0] if items else None

    def test_never_automatic_by_default_even_with_high_ram(self):
        self.tick(99, 99, 99, 99)
        self.c.set_automatic("true")
        self.tick(99, 99, 99)
        self.enumerate.assert_not_called()
        self.scan.assert_not_called()
        self.trim.assert_not_called()
        self.flush.assert_not_called()

    def test_one_largest_idle_app_per_episode_and_cooldown(self):
        self.c.set_automatic(True)
        self.scan.return_value = [replace(TARGET, pid=98, rss=150*MIB), TARGET]
        self.tick(80, 80)
        self.trim.assert_not_called()
        self.tick(80)
        self.assertEqual(self.trim.call_args.args[0], TARGET)
        self.assertTrue(self.results[-1]["automatic"])
        self.tick(*([95] * 25))
        self.trim.assert_called_once()
        self.tick(75, 80, 80, 80)
        self.assertEqual(self.trim.call_count, 2)
        self.tick(79, 80, 80, 80)
        self.assertEqual(self.trim.call_count, 2)
        self.flush.assert_not_called()

    def test_interrupted_sequence_and_recovery(self):
        self.c.set_automatic(True)
        self.tick(80, 80)
        self.now += 60
        self.tick(81, 82, 75, 82, 82)
        self.ram.return_value.percent = 67
        self.tick(82)
        self.trim.assert_not_called()
        self.assertEqual(self.results[-1]["result"], "recovered")

    def test_changed_or_busy_app_cannot_be_automatic_target(self):
        self.c.set_automatic(True)
        self.tick(87, 87)
        self.scan.return_value = [replace(TARGET, birth=444), replace(TARGET, cpu_ticks=2_000_000)]
        self.tick(87)
        self.assertEqual(self.results[-1]["result"], "no_target")
        self.trim.assert_not_called()

    def test_manual_trim_confirmation_once_and_negative_delta(self):
        item = self.preview()
        self.trim.assert_not_called()
        self.ram.side_effect = [SimpleNamespace(available=3*MIB), SimpleNamespace(available=2*MIB)]
        self.assertTrue(self.c.confirm(item, True))
        self.assertFalse(self.c.confirm(item, True))
        self.assertIsNone(self.preview("file_cache"))
        self.trim.assert_called_once()
        self.assertEqual(self.results[0]["available_delta_mib"], -1)
        self.assertEqual(self.results[0]["rss_decrease_mib"], 155.1)
        self.assertEqual(self.results[1]["result"], "cooldown")
        self.assertNotIn(TARGET.name, str(self.log.call_args_list))

    def test_cache_requires_its_own_fresh_explicit_confirmation(self):
        item = self.preview("file_cache")
        self.assertFalse(self.c.confirm(item, False))
        self.assertFalse(self.c.confirm(item, True))
        item = self.preview("file_cache")
        self.now += 31
        self.c.confirm(item, True)
        self.assertEqual(self.results[-1]["result"], "expired")
        self.flush.assert_not_called()
        self.c.confirm(self.preview("file_cache"), True)
        self.flush.assert_called_once()
        self.trim.assert_not_called()

    def test_disabled_between_discovery_and_native_call(self):
        self.c.set_automatic(True)
        self.tick(85, 85)
        def disable(*_):
            self.c.set_automatic(False)
            return [TARGET]
        self.scan.side_effect = disable
        self.tick(85)
        self.trim.assert_not_called()

    def test_memclean_blocks_manual_and_automatic_requests(self):
        item = self.preview()
        self.enumerate.return_value = {"memclean.exe"}
        self.c.confirm(item, True)
        self.assertIsNone(self.preview("file_cache"))
        self.c.set_automatic(True)
        self.tick(88, 89, 90)
        self.assertEqual([r["result"] for r in self.results], ["memclean"]*3)
        self.trim.assert_not_called()
        self.flush.assert_not_called()

    def test_competing_previews_and_diagnostics_do_not_change_the_confirmed_target(self):
        item = self.preview()
        self.assertIsNone(self.preview("file_cache"))
        self.assertTrue(self.c.confirm(item, True))
        self.trim.assert_called_once()
        self.flush.assert_not_called()

    def test_no_automatic_action_on_failed_background_snapshot(self):
        self.c.set_automatic(True)
        self.enumerate.side_effect = OSError("cannot enumerate")
        self.tick(90, 91, 92)
        self.trim.assert_not_called()
        self.assertEqual(self.results[-1]["result"], "failed")

    def test_disk_change_and_stop_invalidate_pending_requests(self):
        item = self.preview()
        self.disk.return_value = "disk"
        self.c.confirm(item, True)
        self.assertEqual(self.results[-1]["result"], "disk")
        self.disk.return_value = None
        item = self.preview()
        self.stop.set()
        self.c.confirm(item, True)
        self.assertEqual(self.results[-1]["result"], "stopped")
        self.c.begin(threading.Event())
        self.assertFalse(self.c.confirm(item, True))
        self.trim.assert_not_called()

    def test_scan_lock_skips_without_queueing_and_recovers_after_denial(self):
        with self.lock:
            self.assertIsNone(self.preview())
        self.assertEqual(self.results[-1]["result"], "busy")
        self.scan.side_effect = PermissionError(5, "denied")
        self.assertIsNone(self.preview())
        self.assertFalse(self.lock.locked())
        self.trim.assert_not_called()


class WindowsTests(unittest.TestCase):
    def test_visible_sibling_window_foreground_and_own_pid_excluded(self):
        with patch.object(native, "win32gui") as gui, patch.object(native, "win32process") as procs, \
                patch.object(native.os, "getpid", return_value=44):
            gui.EnumWindows.side_effect = lambda visit, _: [visit(i, None) for i in range(1, 6)]
            gui.IsIconic.side_effect = lambda hwnd: hwnd != 2
            gui.GetForegroundWindow.return_value = 3
            procs.GetWindowThreadProcessId.side_effect = lambda hwnd: (1, [0, 10, 10, 30, 44, 50][hwnd])
            self.assertEqual(native._minimized(), {50})
            gui.GetForegroundWindow.return_value = 0
            self.assertEqual(native._minimized(), set())

    def test_same_handle_revalidation_and_pid_reuse(self):
        handle = MagicMock()
        handle.__int__.return_value = 1234
        with patch.object(native.win32api, "OpenProcess", return_value=handle) as opened, \
                patch.object(native, "_inspect") as inspect, patch.object(native, "_owner"), \
                patch.object(native, "_minimized", return_value={99}) as minimized, \
                patch.object(native, "_trim", return_value=True) as trim, \
                patch.object(native, "_memory", return_value=False):
            for other in (None, replace(TARGET, birth=789), replace(TARGET, name="other.exe"),
                          replace(TARGET, cpu_ticks=1_100_000)):
                inspect.return_value = other
                self.assertEqual(native.trim_one(TARGET, set, lambda: None)[0], "changed")
            inspect.return_value = TARGET
            self.assertEqual(native.trim_one(TARGET, set, lambda: "disk")[0], "disk")
            self.assertEqual(native.trim_one(TARGET, lambda: {TARGET.name}, lambda: None)[0], "changed")
            minimized.return_value = set()
            self.assertEqual(native.trim_one(TARGET, set, lambda: None)[0], "changed")
            trim.assert_not_called()
            minimized.return_value = {99}
            self.assertEqual(native.trim_one(TARGET, set, lambda: None), ("applied", None))
            trim.assert_called_once_with(1234)
            self.assertEqual(handle.Close.call_count, opened.call_count)

    def test_cache_waits_for_final_gate(self):
        with patch.object(file_cache.win32event, "WaitForMultipleObjects", return_value=0), \
                patch.object(file_cache.win32event, "SetEvent") as signal, \
                patch.object(file_cache.win32event, "WaitForSingleObject", return_value=0), \
                patch.object(file_cache.win32process, "GetExitCodeProcess", return_value=10):
            for reason in ("memclean", "stopped", "disk", "expired"):
                self.assertEqual(file_cache._run_helper(1, 2, 3, lambda: reason), reason)
            signal.assert_not_called()
            self.assertEqual(file_cache._run_helper(1, 2, 3, lambda: None), "applied")
            signal.assert_called_once_with(2)

    def test_cancelled_elevation_and_closed_handles(self):
        error = OSError("cancelled")
        error.winerror = 1223
        with patch.object(file_cache.shell, "ShellExecuteEx", side_effect=error) as execute, \
                patch.object(file_cache.win32event, "CreateEvent") as event, \
                patch.object(file_cache.win32api, "GetLastError", return_value=0):
            self.assertEqual(file_cache.flush_file_cache(lambda: None), ("cancelled", None))
            self.assertEqual(execute.call_args.kwargs["lpVerb"], "runas")
            self.assertEqual(event.return_value.Close.call_count, 2)

    def test_exclusions_and_wrong_account_never_get_a_mutating_handle(self):
        with patch.object(native, "_critical", return_value=True), \
                patch.object(native, "_owner", return_value=5), \
                patch.object(native, "_image") as image, patch.object(native, "_memory") as memory:
            self.assertIsNone(native._inspect(42, 123, set(), 6))
            image.assert_not_called()
            def read_image(_handle, _flags, buf, _size):
                buf.value = r"C:\Apps\example.exe"
                return True
            image.side_effect = read_image
            self.assertIsNone(native._inspect(42, 123, {"example.exe"}, 5))
            memory.assert_not_called()

    def test_unavailable_operating_system_and_manual_protection(self):
        with patch.object(native, "_critical", return_value=False), \
                patch.object(native, "_image") as image:
            self.assertIsNone(native._inspect(42, 123, set(), 1))
            image.assert_not_called()

    def test_ambiguous_or_timed_out_helpers_never_retry(self):
        with patch.object(file_cache.win32event, "WaitForMultipleObjects", return_value=258) as wait, \
                patch.object(file_cache.win32event, "SetEvent") as signal, \
                patch.object(file_cache.win32event, "WaitForSingleObject", return_value=258):
            self.assertEqual(file_cache._run_helper(1, 2, 3, lambda: None), "failed")
            signal.assert_not_called()
            wait.return_value = 0
            self.assertEqual(file_cache._run_helper(1, 2, 3, lambda: None), "unknown")
            signal.assert_called_once_with(2)

    def test_analyzer_separates_actual_outcomes_from_policy_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            lines = [dict(event="runtime_sample", ram_percent=60, ram_available_mib=1024, warmup=True),
                     dict(event="memory_relief", action="trim", result="memclean"),
                     dict(event="memory_relief", action="trim", result="applied", available_delta_mib=-1),
                     dict(event="runtime_sample", ram_percent=59, ram_available_mib=1100, disk_peak_ms=35)]
            path = Path(directory) / "thread_optimizer.log"
            path.write_text("".join(f"2026-01-01 00:00:0{i},000 INFO 42 test - runtime_sample={json.dumps(row)}\n"
                                    for i, row in enumerate(lines)), encoding="utf-8")
            report = analyze(path.parent)["memory_relief"]
            self.assertEqual(report["outcomes"], {"memclean": 1, "applied": 1})
            self.assertEqual(report["last_20"][-1]["available_delta_mib"], -1)
            self.assertEqual(report["last_20"][-1]["following_minute"]["disk_peak_ms"], 35)
