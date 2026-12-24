"""Low-overhead, local-only observability for ThreadOptimizer."""

from __future__ import annotations

import json
import logging
import os
from logging.handlers import RotatingFileHandler
from logging.handlers import QueueHandler, QueueListener
from queue import Queue, Full
from pathlib import Path
import sys
from threading import Lock, Thread
from typing import Any
import uuid
import zlib

from core.version import APP_VERSION, SCHEMA_VERSION


LOG_FILE_NAME = "thread_optimizer.log"
LOG_MAX_BYTES = 1_048_576
LOG_BACKUP_COUNT = 7
SESSION_ID = uuid.uuid4().hex[:8]

_configure_lock = Lock()
_configured = False
_listener: QueueListener | None = None
_file_handler: RotatingFileHandler | None = None
_queue_handler: DroppingQueueHandler | None = None


class DroppingQueueHandler(QueueHandler):
    """Never block application/UI threads on disk I/O; count drops under overload."""

    def __init__(self, queue: Queue[Any]) -> None:
        super().__init__(queue)
        self.dropped_count = 0
        self.compressed_bytes_saved = 0
        self._drop_lock = Lock()

    def enqueue(self, record: logging.LogRecord) -> None:
        # Keep steady-state logging cheap. Only compress large, already-formatted
        # text when the writer has fallen behind. Never queue title/process objects.
        if self.queue.qsize() >= 16 and isinstance(record.msg, str) and len(record.msg) >= 512:
            raw = record.msg.encode("utf-8", errors="replace")
            packed = zlib.compress(raw, level=1)
            if len(packed) < len(raw):
                record.msg = packed
                record.__dict__.pop('message', None)
                record._packed_log = True
                self.compressed_bytes_saved += len(raw) - len(packed)
        try:
            self.queue.put_nowait(record)
        except Full:
            with self._drop_lock:
                self.dropped_count += 1


class LocalLogListener(QueueListener):
    def prepare(self, record):
        if getattr(record, "_packed_log", False):
            record.msg = zlib.decompress(record.msg).decode("utf-8")
            del record._packed_log
        return record

    def enqueue_sentinel(self):
        # Executed on a shutdown helper only. Preserve all records ahead of the sentinel.
        self.queue.put(self._sentinel)


def session_id() -> str:
    return SESSION_ID


def get_dropped_log_count() -> int:
    if _queue_handler is None:
        return 0
    return _queue_handler.dropped_count


def application_root() -> Path:
    """Return the directory that owns executable-local operational data."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def log_path() -> Path:
    preferred = application_root() / "logs" / LOG_FILE_NAME
    try:
        preferred.parent.mkdir(parents=True, exist_ok=True)
        with preferred.open("a", encoding="utf-8"):
            pass
        return preferred
    except OSError:
        user_data = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ThreadOptimizer" / "logs"
        user_data.mkdir(parents=True, exist_ok=True)
        fallback = user_data / LOG_FILE_NAME
        with fallback.open("a", encoding="utf-8"):
            pass
        return fallback


def configure_logging() -> logging.Logger:
    """Configure one bounded UTF-8 log file without changing root logging."""
    global _configured, _listener, _file_handler, _queue_handler
    root = logging.getLogger("thread_optimizer")

    with _configure_lock:
        if _configured:
            return root

        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)

        handler = RotatingFileHandler(
            path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(process)d %(threadName)s %(name)s - %(message)s"
        ))
        root.setLevel(logging.INFO)
        root.propagate = False
        log_queue: Queue[Any] = Queue(maxsize=256)
        queue_handler = DroppingQueueHandler(log_queue)
        _listener = LocalLogListener(log_queue, handler, respect_handler_level=True)
        _listener.start()
        _file_handler = handler
        _queue_handler = queue_handler
        root.addHandler(queue_handler)
        _configured = True

    root.info(
        "logging_initialized path=%s max_bytes=%d backups=%d version=%s schema=%d session_id=%s",
        path,
        LOG_MAX_BYTES,
        LOG_BACKUP_COUNT,
        APP_VERSION,
        SCHEMA_VERSION,
        SESSION_ID,
    )
    return root


def shutdown_logging(*, timeout=1.0) -> None:
    """Allow bounded draining even if the queue is full or the log volume is slow."""
    global _configured, _listener, _file_handler, _queue_handler
    with _configure_lock:
        if not _configured:
            return
        root = logging.getLogger("thread_optimizer")
        handler = _queue_handler
        listener = _listener
        target = _file_handler
        if handler:
            if handler.dropped_count or handler.compressed_bytes_saved:
                root.warning("logging_backlog dropped=%d compressed_bytes_saved=%d",
                             handler.dropped_count, handler.compressed_bytes_saved)
            root.removeHandler(handler)
            handler.close()
        _queue_handler = _listener = _file_handler = None
        _configured = False

        def drain():
            try:
                if listener:
                    listener.stop()
            finally:
                if target:
                    target.close()

        closing = Thread(target=drain, name="log-drain", daemon=True)
        closing.start()
        closing.join(timeout=timeout)


def get_logger(component: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(f"thread_optimizer.{component}")


def log_runtime_sample(component: str, **metrics: Any) -> None:
    """Write a compact structured sample suitable for later offline analysis."""
    get_logger(component).info(
        "runtime_sample=%s",
        json.dumps(metrics, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )
