"""What is typed and not stored yet, kept for a crash (DP-7949).

The autosave journal holds the changes made to the case. A value typed on a
page is none until Proceed, Update or Save stores it, so a crash took it
without a word. The window writes down what its pages hold every few seconds:

* ``autosave/typed.bin``: what this session's pages hold now, always written
  whole. It goes when nothing is typed any more and at an orderly close.
* ``autosave/typed-offered.bin``: what a stopped session left. It stays until
  its values are back on their pages, or the person turned them down.

Both are one journal record: ``{format, case, time, pages}``. A page is
``{title, <section>: {key: {says, ...}}}``; ``says`` is what the entry is
called to a person. A file that is cut or of an unknown format is set aside
and said; one of another case is set aside.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from foammesh.support.utils import replace_retrying

from .journal import (AUTOSAVE_DIR, FileOps, encode_record, fault_point,
                      scan_journal)

logger = logging.getLogger(__name__)

TYPED_FILE = 'typed.bin'
OFFERED_FILE = 'typed-offered.bin'
FORMAT = 1
RETRY_SECONDS = 5.0


class Unreadable(ValueError):
    """A file that holds no typed values this build can read."""


def entries(pages: dict) -> list:
    """Every entry of *pages*: ``(page id, page, section, key, entry)``."""
    return [(page_id, page, section, key, entry)
            for page_id, page in pages.items()
            for section, held in page.items() if isinstance(held, dict)
            for key, entry in held.items()]


def lines(pages: dict) -> list[str]:
    """What *pages* hold, one line each, in the words of the window."""
    return [f"{page.get('title') or page_id}: {entry.get('says') or key}"
            for page_id, page, _section, key, entry in entries(pages)]


def merged(older: dict, newer: dict) -> dict:
    """*newer* put over *older*, entry by entry."""
    out = {page_id: dict(page) for page_id, page in older.items()}
    for page_id, page in newer.items():
        there = out.setdefault(page_id, {})
        for section, held in page.items():
            there[section] = ({**(there.get(section) or {}), **held}
                              if isinstance(held, dict) else held)
    return out


def _checked(pages) -> dict:
    if not isinstance(pages, dict) or not all(
            isinstance(page, dict) for page in pages.values()) or not all(
            isinstance(entry, dict) for *_where, entry in entries(pages)):
        raise Unreadable('no typed values')
    return pages


def read(path: Path) -> dict | None:
    """The payload of *path*, None when there is none."""
    if not path.is_file():
        return None
    scan = scan_journal(path, after=0)
    if scan.torn or len(scan.records) != 1:
        raise Unreadable(f'{path.name} is damaged')
    payload = scan.records[0].payload
    if payload.get('format') != FORMAT:
        raise Unreadable(f'{path.name} is of an unknown format')
    _checked(payload.get('pages'))
    return payload


def write(path: Path, pages: dict, case_id: str, ops: FileOps,
          wanted=lambda: True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    try:
        ops.write_new(temporary, encode_record(1, {
            'format': FORMAT, 'case': case_id, 'time': time.time(),
            'pages': pages}))
        fault_point('typed-temp-written')
        if wanted():
            ops.replace(temporary, path)
            ops.fsync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _storage(working) -> Path:
    inside = Path(working) / 'foammesh'
    return (inside if inside.is_dir() else Path(working)) / AUTOSAVE_DIR


def offered_in(storage) -> bool:
    """Whether typed values wait for their answer in the folder *storage*."""
    return (Path(storage) / AUTOSAVE_DIR / OFFERED_FILE).is_file()


def left_in(working) -> dict:
    """The typed values a stopped session left in the case at *working*."""
    pages: dict = {}
    for name in (OFFERED_FILE, TYPED_FILE):
        try:
            pages = merged(pages, (read(_storage(working) / name)
                                   or {}).get('pages') or {})
        except (OSError, Unreadable):
            logger.warning('%s could not be read', name, exc_info=True)
    return pages


def carry(pages: dict, working) -> None:
    """Offer *pages* in the case at *working*, which their case became."""
    if pages:
        write(_storage(working) / OFFERED_FILE, pages, '', FileOps())


class TypedFile:
    """The typed values of one open case. ``keep`` never waits for the disk."""

    def __init__(self, directory: Path, case_id: str = '', *,
                 file_ops: FileOps | None = None, durable=None):
        self.directory = Path(directory)
        self.case_id = case_id
        self._ops = file_ops or FileOps()
        #: ``durable(seq, timeout)``: a value the case has just stored leaves
        #: this file only once the journal holds it.
        self._durable = durable or (lambda _seq, _timeout: True)
        #: What a stopped session left, until it is back or turned down.
        self.offered: dict = {}
        #: Whether what a stopped session left could not be read.
        self.unreadable = False
        #: ``source()`` answers what the pages hold now (GUI thread only).
        self.source = None
        self._cond = threading.Condition()
        self._wanted: dict = {}
        self._written: dict = {}
        self._seq = 0
        self._settling = self._closed = self._dead = False
        self._worker = None
        self._take()

    # -- what a stopped session left ----------------------------------------- #

    def _take(self) -> None:
        for name in (OFFERED_FILE, TYPED_FILE):
            path = self.directory / name
            try:
                payload = read(path)
            except (OSError, Unreadable):
                logger.warning('typed values in %s cannot be read', path,
                               exc_info=True)
                self.unreadable = True
                self._aside(path)
                continue
            if payload is None:
                continue
            of = payload.get('case')
            if of and self.case_id and of != self.case_id:
                logger.warning('%s is of another case', path)
                self._aside(path)
                continue
            self.offered = merged(self.offered, payload['pages'])
        self._owed = self.directory.joinpath(TYPED_FILE).is_file()
        self._move()

    @staticmethod
    def _aside(path: Path) -> None:
        try:
            replace_retrying(path, path.with_suffix('.damaged'))
        except OSError:
            logger.debug('%s stays where it is', path, exc_info=True)

    def _move(self) -> bool:
        """Put what was left into the file of its own; whether it is there."""
        if self._owed:
            try:
                if self.offered:
                    write(self.directory / OFFERED_FILE, self.offered,
                          self.case_id, self._ops)
                (self.directory / TYPED_FILE).unlink(missing_ok=True)
                self._owed = False
            except OSError:
                logger.warning('the typed values stay in %s', TYPED_FILE,
                               exc_info=True)
        return not self._owed

    def settle(self) -> None:
        """What was left is back on its pages, or turned down: its file goes
        once what the pages hold now is written."""
        with self._cond:
            self.offered = {}
            self._settling = True
            self._start()

    # -- what is typed now --------------------------------------------------- #

    def keep(self, pages: dict, seq: int = 0) -> None:
        """*pages* are typed and not stored; *seq*, the last change the case
        holds."""
        with self._cond:
            if self._closed or pages == self._wanted:
                return
            self._wanted, self._seq = pages, seq
            self._start()

    def _start(self) -> None:
        if self._worker is None and not self._closed:
            self._worker = threading.Thread(
                target=self._run, name='foammesh-typed-values', daemon=True)
            self._worker.start()

    def _run(self) -> None:
        while True:
            with self._cond:
                if self._dead or (self._wanted == self._written
                                  and not self._settling):
                    self._worker = None
                    self._cond.notify_all()
                    return
                pages, seq = self._wanted, self._seq
                settling = self._settling
            try:
                if not self._durable(seq, RETRY_SECONDS):
                    raise OSError('the changes before it are not written yet')
                self._put(pages, settling)
            except OSError:
                logger.debug('typed values not written', exc_info=True)
                with self._cond:
                    if self._closed:
                        self._worker = None
                        self._cond.notify_all()
                        return
                    self._cond.wait(RETRY_SECONDS)
                continue
            with self._cond:
                self._written = pages
                if settling:
                    self._settling = False

    def _put(self, pages: dict, settling: bool) -> None:
        if settling:
            self._owed = False
        if not self._move():
            raise OSError('what was left could not be put in its own file')
        path = self.directory / TYPED_FILE
        if pages:
            write(path, pages, self.case_id, self._ops,
                  lambda: not self._dead)
        else:
            path.unlink(missing_ok=True)
        if settling:
            fault_point('typed-settling')
            (self.directory / OFFERED_FILE).unlink(missing_ok=True)

    def flush(self, timeout: float | None = 10.0) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._worker is None, timeout)

    def close(self, *, discard: bool, timeout: float | None = 10.0) -> None:
        """*discard* drops what this session's pages held; what an earlier
        one left and nobody answered stays."""
        with self._cond:
            if self._closed:
                return
            self._closed = True
            if discard:
                self._wanted, self._seq = {}, 0
                self._start_closing()
            self._cond.notify_all()
        if not self.flush(timeout):
            self._dead = True

    def _start_closing(self) -> None:
        if self._worker is None and self._written and not self._owed:
            self._closed = False
            self._start()
            self._closed = True


__all__ = ['OFFERED_FILE', 'TYPED_FILE', 'TypedFile', 'Unreadable', 'carry',
           'entries', 'left_in', 'lines', 'merged', 'offered_in', 'read']
