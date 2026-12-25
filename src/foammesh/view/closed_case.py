"""DP-8104. Whether what is being said is about a case that was closed.

A background operation outlives the case it was started on: a check still
worked on the old project when it was discarded and a new one was made, and
its refusal opened a box and wrote a status line over the new project.

The facade client is the one place that knows which case an operation was
started on, so it says here, when the answer comes, whether that case is still
the open one. The word is kept with the coroutine that asked, and with the
callbacks it hands the answer to (a context variable), so the message boxes
and the status bar stay silent for that work alone, and what it would still
write is refused. Callers that would do more with the answer (draw a mesh,
lock a step, open the next one) ask :func:`left`.

Save case as, and the first save of an untitled case, open the case again at
its new place, with a session of its own. It is the same case: :func:`moving`
says so while that is done, and an answer that comes meanwhile waits for the
end of it (:func:`was_closed`).
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

_left: ContextVar[bool] = ContextVar('foammesh_answer_of_closed_case',
                                     default=False)


class _Move:
    """Where the case of a session goes on."""

    def __init__(self):
        self.over = asyncio.Event()
        self.session = None


@contextmanager
def moving(open_session):
    """The case open now is opened again at another place in this block."""
    asked = open_session()
    if asked is None:
        yield
        return
    move = asked.moved = _Move()
    try:
        yield
    finally:
        now = open_session()
        if now is asked:
            asked.moved = None                      # it never left its place
        move.session = now
        move.over.set()


async def was_closed(asked, open_session) -> bool:
    """Whether another case than that of the session *asked*, or none, is
    open now. A case read again from its folder has another session, and so
    has one saved under another name; each is still the case it was."""
    while True:
        now = open_session()
        if now is asked:
            return False
        move = getattr(asked, 'moved', None)
        if not isinstance(move, _Move):
            return now is None or (getattr(now, 'case_path', None)
                                   != getattr(asked, 'case_path', None))
        await move.over.wait()
        if move.session is None:
            return True
        asked = move.session


def note() -> None:
    """The answer just received is of a case that is closed by now."""
    _left.set(True)


def left() -> bool:
    """Whether what runs here was begun in a case no longer open."""
    return _left.get()


def silenced(*said) -> bool:
    """True, and logged, when *said* must not be shown to the person."""
    if not left():
        return False
    logger.info('not shown, its case was closed: %s',
                ' / '.join(str(part) for part in said if part))
    return True
