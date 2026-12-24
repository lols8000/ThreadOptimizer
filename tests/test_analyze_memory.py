import json
from pathlib import Path
import tempfile
import unittest

from tools.analyze_memory import analyze


class OfflineReportTests(unittest.TestCase):
    def test_recovery_rotation_window_and_critical_margin(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def record(at, **overrides):
                metrics = dict(event="runtime_sample", ram_percent=71, ram_available_mib=3050,
                               commit_limit_mib=20000, commit_total_mib=19900,
                               commit_percent=99.5, sample_duration_ms=6)
                metrics.update(overrides)
                return f"2026-12-18 {at},000 INFO 1 telemetry - runtime_sample={json.dumps(metrics)}\n"

            (base / "thread_optimizer.log.1").write_text(
                record("10:30:00") + "\x00\x00" + record("10:30:15"), encoding="utf-8")
            (base / "thread_optimizer.log").write_text(
                record("10:30:30", critical=True, disk_read_latency_ms=3.0)
                + record("10:30:45"), encoding="utf-8")
            report = analyze(base, until="2026-12-18 10:30:30,000", since="2026-12-18 10:30:15,000")
            self.assertEqual(report["samples"], 2)
            self.assertEqual(report["recovered_nul_prefix"], 1)
            self.assertEqual(report["policy_replay"]["critical_below_85_ram"], 2)
            self.assertEqual(report["observed_critical_samples"], 1)
            self.assertEqual(report["steady"]["disk_read_latency_ms"]["n"], 1)
            self.assertIsNone(report["steady"]["page_reads_per_sec"])

    def test_empty_window_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "No runtime samples"):
                analyze(Path(tmp))
