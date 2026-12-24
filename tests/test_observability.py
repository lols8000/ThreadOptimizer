import os
from pathlib import Path
from queue import Queue
import logging
import tempfile
import unittest
from unittest.mock import patch

from core import observability


class ObservabilityTests(unittest.TestCase):
    def tearDown(self):
        observability.shutdown_logging()

    def test_rotating_logger_writes_structured_runtime_sample(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(observability, "application_root", return_value=root):
                observability.log_runtime_sample("test", event="sample", memory_mib=128.5)
                observability.shutdown_logging()
            content = (root / "logs" / observability.LOG_FILE_NAME).read_text(encoding="utf-8")
            self.assertIn("logging_initialized", content)
            self.assertIn('runtime_sample={"event":"sample","memory_mib":128.5}', content)

    def test_logger_rotates_and_keeps_bounded_history(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            observability.shutdown_logging()
            with patch.object(observability, "application_root", return_value=root), \
                    patch.object(observability, "LOG_MAX_BYTES", 250), \
                    patch.object(observability, "LOG_BACKUP_COUNT", 2):
                for index in range(20):
                    observability.log_runtime_sample("test", event="rotation", index=index, payload="x" * 80)
                observability.shutdown_logging()
            files = list((root / "logs").glob("thread_optimizer.log*"))
            self.assertGreater(len(files), 1)
            self.assertLessEqual(len(files), 3)
            self.assertTrue(all(path.stat().st_size > 0 for path in files))

    def test_log_path_falls_back_to_user_data_when_executable_directory_is_read_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executable_root = root / "locked"
            user_data = root / "user-data"
            original_open = Path.open

            def guarded_open(path, *args, **kwargs):
                if path.parent == executable_root / "logs":
                    raise PermissionError("simulated read-only install directory")
                return original_open(path, *args, **kwargs)

            with patch.object(observability, "application_root", return_value=executable_root), \
                    patch.object(Path, "open", guarded_open), \
                    patch.dict(os.environ, {"LOCALAPPDATA": str(user_data)}):
                expected = user_data / "ThreadOptimizer" / "logs" / observability.LOG_FILE_NAME
                self.assertEqual(observability.log_path(), expected)

    def test_dropping_queue_handler_counts_dropped_records_under_overload(self):
        small_queue = Queue(maxsize=2)
        handler = observability.DroppingQueueHandler(small_queue)
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "msg", (), None)
        handler.enqueue(record)
        handler.enqueue(record)
        handler.enqueue(record)
        self.assertEqual(handler.dropped_count, 1)


if __name__ == "__main__":
    unittest.main()
