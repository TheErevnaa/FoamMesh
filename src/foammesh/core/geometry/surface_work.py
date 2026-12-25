"""Long work on the surfaces of a case, off the window's thread (DP-7973).

A surface of millions of triangles takes many seconds to read, check and
write. That work is done in another thread inside :func:`at_work`; it asks
:func:`check` between its steps, so that Cancel ends it, and so that closing
the case ends it before the case's folder goes.
"""
from __future__ import annotations

import contextlib
import sys
import threading
from pathlib import Path

from foammesh.core.case import mesh_guard

_here = threading.local()

#: While surfaces are worked on, the window waits this long, and not Python's
#: 5 ms, each time it asks for its turn. One repaint asks hundreds of times:
#: the console opening held the window for 1.5 s beside the reading of two
#: million triangles.
_TURN = 0.0005
_turns = threading.Lock()
_working = 0
_usual = None


@contextlib.contextmanager
def _short_turns():
    global _working, _usual
    with _turns:
        _working += 1
        if _working == 1:
            _usual = sys.getswitchinterval()
            sys.setswitchinterval(min(_TURN, _usual))
    try:
        yield
    finally:
        with _turns:
            _working -= 1
            if not _working:
                sys.setswitchinterval(_usual)


class SurfaceWorkStopped(RuntimeError):
    """The person cancelled the work, or its case is being closed."""


def _key(case_path) -> Path:
    return Path(case_path) / '<surfaces>'


@contextlib.contextmanager
def at_work(case_path, cancelled=lambda: False):
    """Around the work, in the thread that does it."""
    with _short_turns(), \
            mesh_guard.reading_mesh(_key(case_path)) as closing:
        outer = getattr(_here, 'asked', None)
        _here.asked = lambda: closing() or cancelled()
        try:
            check()
            yield
        finally:
            _here.asked = outer


def check() -> None:
    """Raise :class:`SurfaceWorkStopped` when this thread's work is to end."""
    asked = getattr(_here, 'asked', None)
    if asked is not None and asked():
        raise SurfaceWorkStopped('the work was cancelled before it was done')


def asked():
    """What :func:`check` asks in this thread, for another to ask."""
    return getattr(_here, 'asked', None) or (lambda: False)


def stop(case_path, timeout: float | None = None) -> bool:
    """End all such work of a case; whether it has ended."""
    return mesh_guard.stop_reading(_key(case_path), timeout)
