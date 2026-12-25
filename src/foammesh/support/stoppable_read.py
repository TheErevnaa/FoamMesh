"""A read of files that ends when its thread is asked to (DP-7381, DP-8162).

Windows deletes and renames nothing that is open, so whoever takes a mesh away
first ends the reads this program makes of it
(:mod:`foammesh.core.case.mesh_guard`). A reader calls :func:`go_on` between
two pieces, or two files.
"""
from __future__ import annotations

import contextlib
import threading


class ReadStopped(BaseException):
    """The read was asked to stop. Not an :class:`Exception`: a reader that
    falls back to another way of reading on those must not start again."""


_thread = threading.local()


@contextlib.contextmanager
def stop_when(asked):
    """Reads of this thread end in :class:`ReadStopped`, between two pieces,
    once ``asked()`` is true."""
    before = getattr(_thread, 'asked', None)
    _thread.asked = asked
    try:
        yield
    finally:
        _thread.asked = before


def go_on() -> None:
    asked = getattr(_thread, 'asked', None)
    if asked is not None and asked():
        raise ReadStopped()
