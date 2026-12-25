"""DP-7264. ``project_files.mesh_replacement`` around a whole function.

A module of its own, so the import and mesh services can use it without
importing the project file (which imports the export package) at start-up.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import os
import threading
from collections import Counter

from foammesh.support.stoppable_read import ReadStopped, stop_when

#: DP-7381. The meshes a thread of this program is reading ahead of need,
#: each with the event that asks it to stop, and the cases whose mesh is being
#: replaced: Windows refuses to rename or delete a folder with an open file
#: in it.
_changed = threading.Condition()
_readers: dict = {}
_replacing: Counter = Counter()


def _case_key(case) -> str:
    return os.path.normcase(os.path.abspath(str(case)))


@contextlib.contextmanager
def reading_mesh(case):
    """Around a read of the mesh of *case* that nothing waits for yet.

    Yields a function that says whether the read must stop (a replacement
    of the mesh, or the close of its case, waits for it), or None when the
    mesh is being replaced now and is not to be read.
    """
    key, asked = _case_key(case), threading.Event()
    with _changed:
        free = not _replacing[key]
        if free:
            _readers.setdefault(key, []).append(asked)
    try:
        yield asked.is_set if free else None
    finally:
        if free:
            with _changed:
                _readers[key].remove(asked)
                if not _readers[key]:
                    del _readers[key]
                _changed.notify_all()


def _ask_to_stop(key: str) -> bool:
    for asked in _readers.get(key, ()):
        asked.set()
    return key in _readers


def begin_replacing(case) -> bool:
    """Stop every :func:`reading_mesh` of *case* and let none start until
    :func:`end_replacing`; whether one has yet to end."""
    key = _case_key(case)
    with _changed:
        _replacing[key] += 1
        return _ask_to_stop(key)


def end_replacing(case) -> None:
    key = _case_key(case)
    with _changed:
        _replacing[key] -= 1
        if not _replacing[key]:
            del _replacing[key]


def stop_reading(case, timeout: float | None = None) -> bool:
    """Stop every :func:`reading_mesh` of *case*; whether all have ended."""
    key = _case_key(case)
    with _changed:
        _ask_to_stop(key)
        return _changed.wait_for(lambda: key not in _readers, timeout)


class MeshReplaced(Exception):
    """The mesh is being deleted or replaced, so it was not read."""


def read_aside(case, read):
    """``read()``, on this thread, of the mesh of *case* for something on
    screen. Never in the way of who deletes or replaces that mesh.

    DP-8162. The window read thousands of sets for a verdict nobody waited
    for, and an unlock meanwhile found its own program holding the mesh. Such
    a read is ended by :func:`begin_replacing` (and by the close of the case)
    in :class:`MeshReplaced`; :func:`replaced` says when to read again.
    """
    with reading_mesh(case) as asked:
        if asked is None:
            raise MeshReplaced('the mesh is being replaced')
        try:
            with stop_when(asked):
                return read()
        except ReadStopped:
            raise MeshReplaced('the mesh is being replaced') from None


async def replaced(case) -> None:
    """Return once nobody is deleting or replacing the mesh of *case*."""
    key = _case_key(case)
    await asyncio.sleep(0.2)        # who took it away may not be done with it
    while _replacing.get(key):
        await asyncio.sleep(0.5)


def replaces_case_mesh(case_of):
    """Run the function inside ``mesh_replacement`` of its case.

    ``case_of(*args, **kwargs)`` is given the function's own arguments and
    answers the case folder. A coroutine function waits off the event loop.
    """
    def wrap(function):
        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def guarded(*args, **kwargs):
                from .project_files import mesh_replacement
                async with mesh_replacement(case_of(*args, **kwargs)):
                    return await function(*args, **kwargs)
        else:
            @functools.wraps(function)
            def guarded(*args, **kwargs):
                from .project_files import mesh_replacement
                with mesh_replacement(case_of(*args, **kwargs)):
                    return function(*args, **kwargs)
        return guarded
    return wrap


def first_case(_self, case, *_args, **_kwargs):
    """The case of a method whose first argument is a case folder or a
    session."""
    return getattr(case, 'case_path', case)


__all__ = ['MeshReplaced', 'begin_replacing', 'end_replacing', 'first_case',
           'read_aside', 'reading_mesh', 'replaced',
           'replaces_case_mesh', 'stop_reading']
