"""The commands sent with an idempotency key: the ones that ended, and the ones
still running (DP-7282)."""
from __future__ import annotations

import asyncio

from .errors import IdempotencyConflictError


class CommandKeys:
    """What one owner (a case session, or the application) was sent by key.

    A key names one command. The same key with other parameters is refused,
    whether the first command has ended or is still running.
    """

    def __init__(self):
        self._ended: dict[str, tuple[str, object]] = {}
        self._running: dict[str, tuple[str, asyncio.Task]] = {}

    @staticmethod
    def _require_same(key, stored: str, fingerprint: str | None) -> None:
        if fingerprint is not None and stored != fingerprint:
            raise IdempotencyConflictError(
                'idempotency key was used for a different command',
                details={'idempotency_key': key})

    def result(self, key: str | None, fingerprint: str | None = None):
        """What the command with *key* ended with, or None."""
        entry = self._ended.get(key) if key else None
        if entry is None:
            return None
        self._require_same(key, entry[0], fingerprint)
        return entry[1]

    def remember(self, key: str | None, fingerprint: str, result) -> None:
        if key:
            self._ended[key] = (fingerprint, result)

    def is_running(self, key: str) -> bool:
        entry = self._running.get(key)
        return entry is not None and not entry[1].done()

    def running(self, key: str, fingerprint: str) -> asyncio.Task:
        """The command with *key* that is still running."""
        stored, task = self._running[key]
        self._require_same(key, stored, fingerprint)
        return task

    def start(self, key: str, fingerprint: str, task: asyncio.Task) -> None:
        self._running[key] = entry = (fingerprint, task)

        def ended(_task):
            if self._running.get(key) is entry:
                del self._running[key]
        task.add_done_callback(ended)
