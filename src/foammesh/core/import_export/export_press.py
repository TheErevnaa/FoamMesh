"""One export, from the press to its last file, and what a Cancel undoes.

DP-7935. An export is several steps: the mesh file, then the hand-off in the
case's project file (DP-7224), with waits before and between them. Each step
could be stopped alone, so a Cancel between two of them, or in the second one,
left the new mesh in place of the older one.

An :class:`ExportPress` is held around all of them. It is a run of the case
(:mod:`foammesh.core.jobs.pipeline_cancel`), so Cancel and closing the window
find it from its first moment to its last. Until it commits, what it replaced
is kept beside it; a Cancel gives that back and takes away what the export
wrote. From the moment the project file is written, or the older mesh is let
go, a Cancel is refused as too late.
"""
from __future__ import annotations

import logging
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import shutil
import time

from foammesh.core.jobs import pipeline_cancel
from foammesh.support import long_paths
from foammesh.support.utils import (
    delete_whole, put_back_retrying, replace_retrying)

logger = logging.getLogger(__name__)

#: DP-8755. How long an empty folder of an export that did not end well is
#: asked for again: a program just stopped keeps the folder it ran in.
FOLDER_RELEASE_SECONDS = 3.0

_current: ContextVar = ContextVar('foammesh_export_press', default=None)


class ExportPress:
    """The export being made, and what brings back the state before it."""

    def __init__(self, case_path):
        self.case_path = Path(case_path)
        self.token = pipeline_cancel.start(case_path)
        self._context = _current.set(self)
        #: What the export says of the files it kept (``overwrite``).
        self.said: list[str] = []
        #: The mesh was written: a Cancel takes it away.
        self.written = False
        self._held: list[ExitStack] = []
        self._new: list[Path] = []
        #: An empty folder that was there and is exported into.
        self._empty: list[Path] = []
        self._folders: list[Path] = []
        self._bytes: dict[Path, tuple | None] = {}
        self._history: set | None = None

    def look(self, destination=None, *, su2: bool = False) -> None:
        """Note what is there before the export writes anything."""
        from foammesh.core.engine.surface_capabilities import EXPORTED_RECORD
        self._remember(self.case_path / EXPORTED_RECORD)
        self._history = _history_ids(self.case_path)
        if not (isinstance(destination, str) and destination):
            return
        target = Path(destination).absolute()
        if not os.path.lexists(target):
            self._new.append(target)
            self._folders.append(target)
        elif _is_empty_folder(target):
            self._empty.append(target)
        folder = target.parent
        while not folder.exists() and folder != folder.parent:
            self._folders.append(folder)
            folder = folder.parent
        if su2:
            from foammesh.core.import_export.handoff import SU2_SIDECAR_SUFFIX
            self._remember(target.with_name(target.stem + SU2_SIDECAR_SUFFIX))

    def _remember(self, path: Path) -> None:
        try:
            self._bytes[path] = path.read_bytes(), path.stat().st_mtime_ns
        except FileNotFoundError:
            self._bytes[path] = None
        except OSError:
            logger.debug('%s could not be read', path, exc_info=True)

    def commit(self) -> None:
        """The export stands from here; raises when a Cancel came first."""
        self.token.commit()

    def settle(self) -> None:
        """Let go of what was kept for a Cancel."""
        while self._held:
            self._held.pop().close()

    def failed(self) -> None:
        """The export ended without a Cancel and wrote nothing."""
        self.settle()
        self.drop_folders()

    def undo(self) -> None:
        """Put back what was there before the export (after a Cancel)."""
        wrote = self.written or bool(self._held)
        stop = pipeline_cancel.PipelineCancelled('the export was cancelled')
        while self._held:
            held = self._held.pop()
            try:
                held.__exit__(type(stop), stop, None)
            except pipeline_cancel.PipelineCancelled:
                pass
            except OSError:
                logger.exception('what the export replaced was not put back')
        if wrote:
            for path in self._new:
                _remove(path)
            for folder in self._empty:
                for path in folder.iterdir():
                    _remove(path)
            for path, before in self._bytes.items():
                _put_back(path, before)
            _mark_cancelled(self.case_path, self._history)
        self.drop_folders()

    def drop_folders(self) -> None:
        """DP-8755. Take the folders made for this export away again, those
        that are empty: a failed or cancelled one left them, and the next
        export of that name was refused. What holds a file stays."""
        deadline = time.monotonic() + FOLDER_RELEASE_SECONDS
        for folder in self._folders:                # the innermost first
            while _is_empty_folder(folder):
                try:
                    folder.rmdir()
                except OSError as error:
                    if time.monotonic() > deadline:
                        logger.warning('the empty folder %s could not be '
                                       'removed: %s', folder, error)
                        return
                    time.sleep(0.1)

    def finish(self) -> None:
        _current.reset(self._context)
        pipeline_cancel.finish(self.token)


def current() -> ExportPress | None:
    """The export this code runs in, its worker threads included."""
    return _current.get()


def commit(token) -> None:
    """The project file changes now: no Cancel of *token*'s run, or of the
    export it is the last step of, comes after this."""
    token.commit()
    press = current()
    if press is not None:
        press.commit()


@contextmanager
def held(manager):
    """``with manager``, but what a good end lets go of is kept until the
    export this is a step of has ended."""
    press = current()
    if press is None:
        with manager as value:
            yield value
        return
    with ExitStack() as stack:
        value = stack.enter_context(manager)
        yield value
        press._held.append(stack.pop_all())


@contextmanager
def set_aside(path, *, give_back: bool = False):
    """Free *path* for a new file; the older one comes back when the body
    raises, and is removed when it does not, unless *give_back*: the new file
    has gone elsewhere (DP-8188)."""
    path = Path(path)
    aside = long_paths.beside(path, 'replaced', suffix=path.suffix)
    had = path.exists()
    if had:
        try:
            replace_retrying(path, aside)
        except PermissionError as error:
            from foammesh.core.import_export.overwrite import in_use
            raise in_use(path) from error                   # DP-8110
    try:
        yield path
    except BaseException:
        _remove(path)
        if had:
            put_back_retrying(aside, path)
        raise
    if had and give_back:
        put_back_retrying(aside, path)
    elif had and not delete_whole(aside):                      # DP-8890
        logger.warning('the file replaced by %s is left as %s', path, aside)


def _is_empty_folder(path: Path) -> bool:
    try:
        return (path.is_dir() and not path.is_symlink()
                and not any(path.iterdir()))
    except OSError:
        return False


def _remove(path: Path) -> None:
    """Windows lets go of a file a moment after the program that wrote it."""
    for wait in (0.1, 0.3, 0.6, 1.0, None):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            return
        except OSError as error:
            if wait is None:
                logger.warning('%s of a cancelled export could not be '
                               'removed: %s', path, error)
                return
            time.sleep(wait)


def _put_back(path: Path, before: tuple | None) -> None:
    """*before* is the bytes of *path* and their time, None for no file."""
    try:
        if before is None:
            path.unlink(missing_ok=True)
        elif not path.is_file() or path.stat().st_mtime_ns != before[1]:
            path.write_bytes(before[0])
            os.utime(path, ns=(before[1], before[1]))
    except OSError as error:
        logger.warning('%s could not be put back: %s', path, error)


def _history_ids(case_path) -> set | None:
    from foammesh.core.case import ArtifactHistoryStore
    try:
        return {item.entry_id
                for item in ArtifactHistoryStore(case_path).entries()}
    except ValueError:
        return None


def _mark_cancelled(case_path, before: set | None) -> None:
    """The history does not name a cancelled export as where the mesh went."""
    from foammesh.core.case import ArtifactHistoryStore
    if before is None:
        return
    try:
        ArtifactHistoryStore(case_path).mark(
            'cancelled', lambda item: (item.entry_id not in before
                                       and item.operation.startswith(
                                           'export:')))
    except (OSError, ValueError):
        logger.warning('the export history was not corrected', exc_info=True)
