"""The folders FoamMesh works in under the system's temporary folder.

DP-7664. Each part of the program that needed a file for a moment made a
folder of its own in the temporary folder, and nothing took it away when the
program ended, or was ended: hundreds of them were found on one machine. All
of them are now made here, inside one folder of the running program:

``<temp>/foammesh-sessions/<process id>-<start of the process, in ms>/<name>``

* It is removed when the program ends.
* A program that was killed leaves it behind; the next one to start removes
  it. Whose folder it is stands in its name, so that a folder is removed only
  when *that* process is gone: the process id together with the moment the
  process started, because the system gives an id out again.
* Nothing in ``foammesh-sessions`` by another kind of name is ever removed.
  What versions before this one left outside it is looked after by
  :mod:`.older_temp_folders` (DP-7779).
"""
from __future__ import annotations

import atexit
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

ROOT_NAME = 'foammesh-sessions'

_OWNER = re.compile(r'(\d+)-(\d+)\Z')
#: Two start times this close are the same process.
_SAME_START_MS = 1000

_lock = threading.Lock()
_mine: Path | None = None
_swept = False


def root() -> Path:
    return Path(tempfile.gettempdir()) / ROOT_NAME


def _started_ms(pid: int) -> int | None:
    """When process *pid* started; ``None`` when there is none by that id.
    Raises for a process that is there and does not tell."""
    import psutil

    try:
        return int(psutil.Process(pid).create_time() * 1000)
    except psutil.NoSuchProcess:
        return None


def _in_use(name: str) -> bool:
    """Whether the folder *name* may still belong to a running process."""
    owner = _OWNER.match(name)
    if owner is None:
        return True                              # not one of ours: leave it
    try:
        started = _started_ms(int(owner[1]))
    except Exception:                            # noqa: BLE001 - cannot tell
        return True
    # 0: that program could not tell its own start, so its id has to do.
    return started is not None and (
        int(owner[2]) == 0
        or abs(started - int(owner[2])) <= _SAME_START_MS)


def _is_link(folder) -> bool:
    return os.path.islink(folder) or getattr(
        os.path, 'isjunction', lambda _path: False)(folder)


def session_folder() -> Path:
    """This program's own folder, made on first use."""
    global _mine
    with _lock:
        if _mine is None or not _mine.is_dir():
            first = _mine is None
            try:
                started = _started_ms(os.getpid())
            except Exception:                    # noqa: BLE001
                started = None
            folder = root() / f'{os.getpid()}-{started or 0}'
            folder.mkdir(parents=True, exist_ok=True)
            _mine = folder
            if first:
                atexit.register(remove_own)
        return _mine


def make(kind: str) -> Path:
    """A new, empty folder for *kind*; :func:`remove` it when it is done."""
    sweep_once()
    return Path(tempfile.mkdtemp(prefix=f'{kind}-', dir=session_folder()))


def named(kind: str) -> Path:
    """The one folder of this program for *kind*, the same at every call."""
    sweep_once()
    folder = session_folder() / kind
    folder.mkdir(exist_ok=True)
    return folder


def remove(folder) -> None:
    """Take away a folder :func:`make` made; any other path is left alone."""
    if folder is None or _mine is None:
        return
    if Path(folder).parent == _mine:
        shutil.rmtree(folder, ignore_errors=True)


def remove_own() -> None:
    """Take away this program's folder with everything in it."""
    if _mine is not None:
        shutil.rmtree(_mine, ignore_errors=True)


def sweep() -> list[Path]:
    """Remove the folders of programs that have ended; returns them."""
    removed = []
    try:
        names = os.listdir(root())
    except OSError:
        return removed
    for name in names:
        folder = root() / name
        if _in_use(name) or _is_link(folder) or not folder.is_dir():
            continue
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            removed.append(folder)
    if removed:
        logger.info('removed %d temporary folders of ended sessions',
                    len(removed))
    return removed


def _sweep_all() -> None:
    from . import older_temp_folders

    sweep()
    older_temp_folders.sweep()


def sweep_once() -> None:
    """Both sweeps, on a thread of its own, once in this program."""
    global _swept
    with _lock:
        if _swept:
            return
        _swept = True
    threading.Thread(target=_sweep_all, name='temp-folder-sweep',
                     daemon=True).start()
