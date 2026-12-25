"""Bounded SQLite WAL event journal; serialization can be flushed off-loop.

One ordered writer owns the connection (guarded by ``_flush_lock``).  Events
are enqueued on the owner loop without any synchronous fsync; flushes run in a
worker thread in bounded batches.  The default reconnect retention follows the
plan: 50,000 summary events or 90 days, whichever is reached first.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import sqlite3
import threading
import time
from pathlib import Path

from foammesh.support import utils

from .events import FacadeEvent
from .instrumentation import OwnerLoopMonitor

JOURNAL_FILE_NAME = 'event_journal.sqlite3'
DEFAULT_RETAIN_EVENTS = 50_000
DEFAULT_RETAIN_DAYS = 90


class EventJournal:
    def __init__(self, path: str | Path, *, retain: int = DEFAULT_RETAIN_EVENTS,
                 retain_days: float = DEFAULT_RETAIN_DAYS,
                 monitor: OwnerLoopMonitor | None = None):
        self.path = Path(path)
        self.retain = retain
        self.retain_days = retain_days
        self.monitor = monitor
        self._pending: list[FacadeEvent] = []
        self._pending_lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._refused = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._when_free(self._set_up)

    def _set_up(self) -> None:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute('PRAGMA journal_mode=WAL')
                connection.execute('PRAGMA synchronous=NORMAL')
                connection.execute(
                    'CREATE TABLE IF NOT EXISTS facade_events ('
                    'sequence INTEGER PRIMARY KEY, recorded_at REAL NOT NULL, '
                    'event_json TEXT NOT NULL)')

    def _when_free(self, write) -> None:
        """Do *write*, waiting while another program has the file open.

        DP-8043. A file that is being copied (the project file is packed, a
        backup runs) may not be written, and SQLite then opens it for reading
        only: "attempt to write a readonly database". It is waited for as
        :func:`utils.replace_retrying` waits; one that stayed refused is not
        waited for again until a write succeeds.
        """
        limit = 0.0 if self._refused else utils.RENAME_RETRY_SECONDS
        if utils.on_loop_thread():
            limit = min(limit, utils.WINDOW_RETRY_SECONDS)
        began, delay = time.monotonic(), utils.RENAME_RETRY_FIRST_DELAY
        while True:
            try:
                write()
                self._refused = False
                return
            except sqlite3.OperationalError as error:
                code = (getattr(error, 'sqlite_errorcode', None) or 0) & 0xff
                if code not in (sqlite3.SQLITE_READONLY,
                                sqlite3.SQLITE_CANTOPEN):
                    raise
                if time.monotonic() - began + delay > limit:
                    self._refused = True
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 0.5)

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        try:
            connection.execute('PRAGMA synchronous=NORMAL')
            # DP-8071. The file was taken away or another was put in its
            # place since the last event: the history goes on in this one.
            if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'facade_events'").fetchone() is None:
                self._make_table(connection)
        except BaseException:
            connection.close()
            raise
        return connection

    @staticmethod
    def _make_table(connection) -> None:
        with connection:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.execute(
                'CREATE TABLE IF NOT EXISTS facade_events ('
                'sequence INTEGER PRIMARY KEY, recorded_at REAL NOT NULL, '
                'event_json TEXT NOT NULL)')

    def append(self, event: FacadeEvent) -> None:
        """Accept an event on the owner loop without synchronously fsyncing it."""
        with self._pending_lock:
            self._pending.append(event)
            depth = len(self._pending)
        if self.monitor is not None:
            self.monitor.record_journal_queue_depth(depth)

    @property
    def queue_depth(self) -> int:
        with self._pending_lock:
            return len(self._pending)

    def flush(self) -> int:
        started = time.perf_counter()
        with self._flush_lock:
            with self._pending_lock:
                pending, self._pending = self._pending, []
            if not pending:
                return 0
            try:
                self._when_free(lambda: self._write(pending))
            except Exception:
                with self._pending_lock:
                    self._pending = (pending + self._pending)[-self.retain:]
                raise
        if self.monitor is not None:
            self.monitor.record('journal_flush', (time.perf_counter() - started) * 1000.0)
            self.monitor.record_journal_queue_depth(self.queue_depth)
        return len(pending)

    def _write(self, pending: list[FacadeEvent]) -> None:
        now = time.time()
        with closing(self._connect()) as connection:
            with connection:
                connection.executemany(
                    'INSERT OR REPLACE INTO facade_events'
                    '(sequence, recorded_at, event_json) '
                    'VALUES (?, ?, ?)',
                    [(event.sequence, now, json.dumps(
                        event.to_dict(), sort_keys=True))
                     for event in pending])
                connection.execute(
                    'DELETE FROM facade_events WHERE sequence <= '
                    '(SELECT COALESCE(MAX(sequence), 0) - ? '
                    'FROM facade_events)', (self.retain,))
                connection.execute(
                    'DELETE FROM facade_events WHERE recorded_at < ?',
                    (now - self.retain_days * 86_400.0,))

    async def flush_off_loop(self) -> int:
        return await asyncio.to_thread(self.flush)

    def after(self, sequence: int, *, limit: int = 1_000) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                'SELECT event_json FROM facade_events WHERE sequence > ? '
                'ORDER BY sequence LIMIT ?', (sequence, limit)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def newest(self, prefixes: tuple[str, ...], *, limit: int = 200) -> list[dict]:
        """The newest *limit* events with such a name, oldest of them first.

        DP-7286. Read backwards from the end, so it does not matter how many
        events there are or which old ones have been pruned.
        """
        found: list[dict] = []
        marks = [f'"event": "{prefix}' for prefix in prefixes]
        with closing(self._connect()) as connection:
            for (text,) in connection.execute(
                    'SELECT event_json FROM facade_events ORDER BY sequence DESC'):
                if len(found) >= limit:
                    break
                if not any(mark in text for mark in marks):
                    continue        # without parsing it: most are not
                event = json.loads(text)
                if event['event'].startswith(prefixes):
                    found.append(event)
        return found[::-1]

    def latest_sequence(self) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute('SELECT COALESCE(MAX(sequence), 0) FROM facade_events').fetchone()
        return int(row[0])

    def earliest_sequence(self) -> int | None:
        with closing(self._connect()) as connection:
            row = connection.execute('SELECT MIN(sequence) FROM facade_events').fetchone()
        return None if row[0] is None else int(row[0])

    def checkpoint(self) -> bool:
        """Fold the write-ahead log back into the database file.

        Copying a WAL-mode database means copying three files that only agree
        with each other between transactions. Pending events are flushed and
        the log truncated first, so the ``.sqlite3`` file alone is the whole
        history and a copy of it cannot land mid-transaction.

        Returns whether the checkpoint completed; a busy database is reported
        rather than raised, because failing to compact a journal must never
        fail the operation that asked -- the copy is still made, it just also
        carries the log files beside it.
        """
        self.flush()
        try:
            with closing(self._connect()) as connection:
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except sqlite3.Error:
            return False
        return True

    def close(self) -> None:
        self.flush()
