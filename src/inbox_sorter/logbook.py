"""Keep the sorter's log in the database, so the web UI can show it."""

from __future__ import annotations

import datetime as dt
import logging
import re
import threading

ACCOUNT = re.compile(r"^\[([^\]]+)\] ")
FLUSH_SECONDS = 3


class DbLogHandler(logging.Handler):
    """Buffers log records and writes them to the store every few seconds."""

    def __init__(self, store, level=logging.INFO):
        super().__init__(level)
        self.store = store
        self._buffer: list[tuple[str, str, str, str]] = []
        self._buffer_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="logbook", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + logging.Formatter().formatException(record.exc_info)
            match = ACCOUNT.match(message)
            account = match.group(1) if match else ""
            if match:
                message = message[match.end():]
            ts = dt.datetime.fromtimestamp(record.created, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            with self._buffer_lock:
                self._buffer.append((account, ts, record.levelname, message[:4000]))
        except Exception:  # noqa: BLE001 - logging must never break the sorter
            self.handleError(record)

    def flush(self) -> None:
        with self._buffer_lock:
            rows, self._buffer = self._buffer, []
        if rows:
            try:
                self.store.add_log_lines(rows)
            except Exception:  # noqa: BLE001 - e.g. the database is locked or closed
                pass

    def _loop(self) -> None:
        while not self._stop.wait(FLUSH_SECONDS):
            self.flush()

    def close(self) -> None:
        self._stop.set()
        self.flush()
        super().close()


def install(store) -> DbLogHandler:
    handler = DbLogHandler(store)
    logging.getLogger("inbox_sorter").addHandler(handler)
    return handler
