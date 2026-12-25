#!/usr/bin/env python
# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from foammesh.support import long_paths

if TYPE_CHECKING:
    from PySide6.QtCore import QRect

logger = logging.getLogger(__name__)

_backgroundTasks = set()

#: Plan 39 VI14b. How long a rename of a directory is retried when Windows
#: says it is in use. A virus scanner or the search indexer keeps a handle on
#: a freshly written file for a moment after the writer closed it; the rename
#: of the folder holding it is refused until the handle is gone.
RENAME_RETRY_SECONDS = 4.0
RENAME_RETRY_FIRST_DELAY = 0.05
#: DP-8011. The same for a file that is replaced on the thread the window
#: answers on: a virus scanner lets go of it well before that.
WINDOW_RETRY_SECONDS = 1.0


def rename_retrying(source, target, *, seconds=None, sleep=time.sleep,
                    clock=time.monotonic):
    """``Path(source).rename(target)``, retried briefly on a sharing refusal.

    Only ``PermissionError`` is retried (``[WinError 5]`` access denied and
    ``[WinError 32]`` sharing violation both are one): every other error, and
    a refusal that outlasts ``seconds``, is raised as it came, so a real
    holder is never hidden behind a pause. The wait grows from 50 ms.
    """
    limit = RENAME_RETRY_SECONDS if seconds is None else seconds
    began = clock()
    delay = RENAME_RETRY_FIRST_DELAY
    while True:
        try:
            return Path(source).rename(target)
        except PermissionError:
            if clock() - began + delay > limit:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def own_file(path) -> None:
    """DP-8156. Before *path* is written where it stands: a file that is kept
    under a second name as well (the last save's) gets a content of its own."""
    path = Path(path)
    try:
        shared = path.stat().st_nlink > 1
    except OSError:
        return
    if shared:
        own = path.with_name(f'{path.name}.own.tmp')
        shutil.copy2(path, own)
        replace_retrying(own, path)


def link_or_copy(source, target) -> None:
    """DP-8845. *source* under a second name, so that a big file is on the
    disk once; a copy where the drive has no links. Only for a file that is
    never written where it stands without :func:`own_file` first."""
    try:
        os.link(source, target)
    except FileNotFoundError:
        raise
    except OSError:
        shutil.copy2(source, target)


def drive_has_links(path) -> bool:
    """DP-8845. Whether the drive of *path* says it can keep one file under
    two names. Nothing is written to find out."""
    if os.name != 'nt':
        return True
    import ctypes
    kernel32 = ctypes.windll.kernel32
    root, flags = ctypes.create_unicode_buffer(1024), ctypes.c_ulong()
    return bool(
        kernel32.GetVolumePathNameW(
            ctypes.c_wchar_p(os.path.abspath(path)), root, 1024)
        and kernel32.GetVolumeInformationW(
            root, None, 0, None, None, ctypes.byref(flags), None, 0)
        and flags.value & 0x00400000)       # FILE_SUPPORTS_HARD_LINKS


def replace_retrying(source, target, *, seconds=None, sleep=time.sleep,
                     clock=time.monotonic):
    """``os.replace(source, target)``, retried briefly on a sharing refusal.

    DP-6721. On Windows a reader that has *target* open (the window reading
    a Gmsh run's manifest while the run rewrites it) makes the replace fail
    with ``[WinError 5]``; the reader lets go within milliseconds. Same rule
    as :func:`rename_retrying`: only ``PermissionError`` is retried, and one
    that outlasts ``seconds`` is raised as it came. DP-8011: a file is waited
    for WINDOW_RETRY_SECONDS at most where the window would stand still; a
    folder (a mesh) keeps its longer wait, for it is held longer.
    """
    limit = RENAME_RETRY_SECONDS if seconds is None else seconds
    if seconds is None and on_loop_thread() and not os.path.isdir(source):
        limit = min(limit, WINDOW_RETRY_SECONDS)
    began = clock()
    delay = RENAME_RETRY_FIRST_DELAY
    while True:
        try:
            return os.replace(source, target)
        except PermissionError:
            if clock() - began + delay > limit:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def open_retrying(path, mode: str, *, opener=open, seconds=None,
                  sleep=time.sleep, clock=time.monotonic):
    """``open(path, mode)``, waiting while the file is in use as
    :func:`replace_retrying` does.

    DP-8011. A project file is saved in place, so what refuses there is the
    open. A folder, and a file marked read-only that is to be written, are
    refused for good: neither is waited for.
    """
    limit = RENAME_RETRY_SECONDS if seconds is None else seconds
    if seconds is None and on_loop_thread():
        limit = min(limit, WINDOW_RETRY_SECONDS)
    needs = os.R_OK if mode == 'rb' else os.W_OK
    began = clock()
    delay = RENAME_RETRY_FIRST_DELAY
    while True:
        try:
            return opener(path, mode)
        except PermissionError:
            if (os.path.isdir(path)
                    or os.path.exists(path) and not os.access(path, needs)
                    or clock() - began + delay > limit):
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def unlink_retrying(path, *, seconds=None, sleep=time.sleep,
                    clock=time.monotonic) -> None:
    """Delete the file *path*, waiting while it is in use as
    :func:`replace_retrying` does; one that is not there is no error.

    DP-8041. Of the files an undo puts back, those that have to go were
    deleted in one try, and a program that read one stopped the undo.
    """
    limit = RENAME_RETRY_SECONDS if seconds is None else seconds
    if seconds is None and on_loop_thread():
        limit = min(limit, WINDOW_RETRY_SECONDS)
    began = clock()
    delay = RENAME_RETRY_FIRST_DELAY
    while True:
        try:
            return Path(path).unlink(missing_ok=True)
        except PermissionError:
            if clock() - began + delay > limit:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def delete_whole(path) -> bool:
    """Delete the file or folder *path*, read-only files too (DP-8890);
    whether it is gone. Windows deletes no read-only file."""
    import stat
    path = Path(path)

    def delete():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        return not os.path.lexists(path)

    if delete():
        return True
    held = [path]
    for folder, folders, files in os.walk(path):
        held += [Path(folder, name) for name in (*folders, *files)]
    for item in held:
        if not item.is_symlink():
            try:
                item.chmod(item.stat().st_mode | stat.S_IWRITE)
            except OSError:
                pass
    return delete()


def put_back_retrying(kept, place, *, seconds=None, sleep=time.sleep,
                      clock=time.monotonic):
    """DP-8011. *kept* stands at *place* again, and what is there now goes.

    For the way back of a replacement that did not succeed. A file in the
    new folder that is still open stops its removal, and then the older
    folder cannot return either: both are tried again, together.
    """
    kept, place = Path(kept), Path(place)
    limit = RENAME_RETRY_SECONDS if seconds is None else seconds
    began = clock()
    delay = RENAME_RETRY_FIRST_DELAY
    while True:
        try:
            if place.is_dir() and not place.is_symlink():
                shutil.rmtree(place)
            elif kept.is_dir():
                place.unlink(missing_ok=True)
            return os.replace(kept, place)
        except OSError:
            if not kept.exists() or clock() - began + delay > limit:
                raise
            sleep(delay)
            delay = min(delay * 2, 0.5)


def move_retrying(source, target):
    """``shutil.move``, which renames, or copies and deletes when it cannot.

    DP-8011. The delete at the end fails on a file that is open for a
    moment, so the rename is waited for first.
    """
    place = Path(target)
    if place.is_dir():
        place = place / Path(source).name
    try:
        return rename_retrying(source, place)
    except OSError:
        return shutil.move(source, target)


#: The prefix of a folder renamed out of the way and deleted afterwards.
DEFERRED_DELETE_PREFIX = 'delete_me_'
#: Plan 50 CX1 (DP-6202). How often the delete of a renamed folder is tried,
#: and the pause between tries. A killed parallel run has one process per
#: core still letting go of its files on the Windows drive.
DELETE_ATTEMPTS = 3
DELETE_RETRY_SECONDS = 0.5

#: Renamed folders a delete is working on now (resolved path strings): the
#: sweep leaves them to it rather than deleting the same tree twice.
_IN_FLIGHT: set = set()
_IN_FLIGHT_LOCK = threading.Lock()


def on_loop_thread() -> bool:
    """Is an asyncio loop running in this thread (the owner loop, which in
    the window is the GUI thread)? Plan 50 CX1: no long delete or wait there."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _claim(target) -> str | None:
    key = os.path.normcase(str(Path(target).absolute()))
    with _IN_FLIGHT_LOCK:
        if key in _IN_FLIGHT:
            return None
        _IN_FLIGHT.add(key)
    return key


def _release(key) -> None:
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT.discard(key)


def _delete_renamed(target, onerror=None, *, attempts=None, sleep=time.sleep) -> bool:
    """Delete a folder already renamed out of the way; ``True`` once gone.

    Plan 50 CX1 (DP-6202). The background delete used to run once, with
    errors not ignored and nobody waiting on the task: a folder it could not
    delete stayed in the case for good, and the error was never seen. It is
    retried now, and what is still left is logged and swept by
    :func:`sweep_deferred_deletes` at the next clean-up of the same folder.
    """
    target = Path(target)
    key = _claim(target)
    try:
        return _delete_claimed(target, onerror, attempts=attempts, sleep=sleep)
    finally:
        if key is not None:
            _release(key)


def _delete_held(target, onerror, key) -> bool:
    """The background delete of a tree :func:`rmtree` claimed for it."""
    try:
        return _delete_claimed(Path(target), onerror, attempts=None,
                               sleep=time.sleep)
    finally:
        if key is not None:
            _release(key)


def _delete_claimed(target: Path, onerror, *, attempts, sleep) -> bool:
    tries = DELETE_ATTEMPTS if attempts is None else max(1, int(attempts))
    error = None
    for attempt in range(tries):
        try:
            if onerror is not None and attempt == tries - 1:
                shutil.rmtree(target, False, onerror)
            else:
                shutil.rmtree(target)
        except OSError as caught:
            if isinstance(caught, FileNotFoundError) and not target.exists():
                return True
            error = caught
            # DP-8183. A path in it may be longer than Windows allows.
            target = long_paths.unlimited(target)
            if attempt + 1 < tries:
                sleep(DELETE_RETRY_SECONDS)
            continue
        if not target.exists():
            return True
    if not target.exists():
        return True
    logger.warning('could not delete %s (%s); it is left for the next clean-up',
                   target, error)
    return False


def sweep_deferred_deletes(directory) -> list[str]:
    """Delete the ``delete_me_*`` folders left in *directory*; never raises.

    Plan 50 CX1 (DP-6202). Returns the names still there afterwards. A
    folder a background delete is working on now is left to it, and on a
    thread running an asyncio loop (the GUI thread) nothing is deleted: the
    sweep is for a worker thread.
    """
    folder = Path(directory)
    try:
        leftovers = [item for item in folder.iterdir()
                     if item.name.startswith(DEFERRED_DELETE_PREFIX)]
    except OSError:
        return []
    if on_loop_thread():
        return [item.name for item in leftovers]
    left = []
    for item in leftovers:
        key = _claim(item)
        if key is None:
            left.append(item.name)      # being deleted right now
            continue
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            _release(key)
        if item.exists():
            left.append(item.name)
    return left


def set_aside_and_delete(path, folder) -> bool:
    """DP-8116. Take the folder *path* away by one rename into *folder* (on
    the same drive) and delete it on a thread of its own, so nobody waits for
    a delete of thousands of files; whether it is out of the way.

    What the program does not live to delete keeps its ``delete_me_`` name for
    :func:`sweep_deferred_deletes` of *folder*. False, with everything as it
    was, when Windows refuses the rename.
    """
    path = Path(path)
    target = Path(folder) / (DEFERRED_DELETE_PREFIX + uuid.uuid4().hex)
    try:
        rename_retrying(path, target, seconds=0)
    except FileNotFoundError:
        return True
    except OSError as error:
        logger.warning('could not move %s out of the way (%s)', path, error)
        return False
    # At its last try it goes on past a file it cannot delete.
    threading.Thread(
        target=_delete_held, name='foammesh-delete', daemon=True,
        args=(target, lambda *_error: None, _claim(target))).start()
    return True


def discard_tree(path, *, rename_seconds=None) -> bool:
    """Remove *path* as :func:`rmtree` does, never raising; ``True`` if gone.

    Plan 50 CX1 (DP-6200). When Windows refuses the rename, what can be
    deleted in place is deleted and the rest is left for the caller to name
    and for the next clean-up to remove. On a thread running an asyncio loop
    (the GUI thread) the rename is not waited on and nothing is deleted in
    place: the renamed tree goes to a background delete, as before.
    """
    p = Path(path)
    on_loop = on_loop_thread()
    try:
        rmtree(p, rename_seconds=0 if on_loop else rename_seconds)
    except OSError as error:
        if on_loop:
            logger.warning('could not move %s out of the way (%s); left for '
                           'the next clean-up', p, error)
            return not p.exists()
        logger.warning('could not move %s out of the way (%s); deleting in place',
                       p, error)
        try:
            shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
    return not p.exists()


class MeshInUseError(OSError):
    """DP-7261. A mesh stayed because a file in it is in use; the message is
    for a person."""


def holds_something(folder) -> bool:
    """Whether *folder* is there with something in it."""
    try:
        return any(Path(folder).iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def remove_whole_tree(path, *, seconds=None) -> bool:
    """DP-7261. Delete the folder *path* whole or leave it whole; whether it
    is gone.

    It is renamed out of the way first, so a file in use never leaves half a
    mesh behind. Windows refuses to rename a folder while a file in it is
    open, though the file itself may be movable (DP-7070): then the entries
    are moved, and put back when one of them cannot be. An empty folder that
    something still holds counts as gone. On a thread that runs an event loop
    a refusal is not waited on.
    """
    folder = Path(path)
    sweep_deferred_deletes(folder.parent)
    if not folder.exists():
        return True
    doomed = folder.with_name(DEFERRED_DELETE_PREFIX + uuid.uuid4().hex)
    try:
        rename_retrying(folder, doomed,
                        seconds=0 if on_loop_thread() else seconds)
    except OSError as error:
        logger.warning('could not move %s out of the way (%s); moving what '
                       'it holds', folder, error)
        moved = []
        try:
            doomed.mkdir()
            for entry in sorted(folder.iterdir()):
                rename_retrying(entry, doomed / entry.name, seconds=0)
                moved.append(entry.name)
        except OSError:
            logger.warning('%s is in use, so it was left', folder,
                           exc_info=True)
            for name in moved:
                rename_retrying(doomed / name, folder / name)
            shutil.rmtree(doomed, ignore_errors=True)
            return False
        try:
            folder.rmdir()
        except OSError:
            pass
    shutil.rmtree(doomed, ignore_errors=True)
    return not holds_something(folder)


def rmtree(path, ignore_errors=False, onerror=None, *, rename_seconds=None):
    """Delete file tree immediately and safely in the background

    This function renames the path into temporary one and delete the path in the background

    Args:
        path:
        ignore_errors: a refused rename is not raised either
        onerror: passed to the last delete attempt
        rename_seconds: how long a refused rename is retried
            (``RENAME_RETRY_SECONDS`` by default)

    Returns:

    """
    p = Path(path)
    if not p.exists():
        return

    target = p.parent / (DEFERRED_DELETE_PREFIX + str(uuid.uuid4()))
    try:
        rename_retrying(p, target, seconds=rename_seconds)
    except OSError:
        if ignore_errors:
            return
        raise

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # This function might be called in a thread
        loop = None

    if loop is not None:
        # Claimed now, not when the worker starts: a sweep on another
        # thread in between must not delete the same tree as well.
        coro = asyncio.to_thread(_delete_held, target, onerror, _claim(target))
        task = asyncio.create_task(coro)

        _backgroundTasks.add(task)

        task.add_done_callback(_backgroundTasks.discard)
    else:  # loop is None
        _delete_renamed(target, onerror)


def getFit(window: QRect, display: QRect) -> QRect:
    x, y, width, height = window.getRect()

    if x < display.topLeft().x():
        x = display.topLeft().x()
    if y < display.topLeft().y():
        y = display.topLeft().y()

    # Note that "width" and "height" are scaled by "QT_SCALE_FACTOR"
    if width > display.width():
        width = display.width()
    if height > display.height() - 40:  # "40" for window title bar
        height = display.height() - 40

    if x + width > display.right() + 1:
        x = display.right() + 1 - width
    if y + height > display.bottom() + 1:
        y = display.bottom() + 1 - height

    # Not at the top: the mesh readers import this module with no Qt.
    from PySide6.QtCore import QRect
    return QRect(x, y, width, height)


def copyOrLink(source: Path, target: Path):
    if platform.system() == 'Windows':
        shutil.copy(source, target)
    else:
        target.symlink_to(os.path.relpath(source, target.parent))  # "walk_up" option for pathlib.Path.relative_to() is not available in python 3.9
