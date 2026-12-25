"""Is everything in the view drawn? (DP-8712)

A large cut, a colour read from the case, the outline of a big surface and
more are worked out beside the window and put on screen when they are ready,
each at its own time. A picture taken in between is half of one view and half
of another. So whatever starts such work names it here, once, and whoever
takes a picture asks here instead of keeping a list of what to ask:

* :func:`drawing` for a task and :func:`ask` for work that is none, while they
  change the picture; a scene being swapped holds the rendering, which counts;
* :func:`busy` and :func:`settled` before a picture, :func:`when_drawn` for a
  button, which answers at once.

A task that fails or is cancelled is over like any other, so nobody waits for
a cut that will not come.
"""
from __future__ import annotations

import asyncio
import weakref
from typing import Callable

from foammesh.support import tasks, vtk_threads

#: Seconds between two looks. A callback behind the end of a task, which may
#: paint what the task found, has run by the next one.
LOOK_AGAIN_SECONDS = 0.01

WAITING = 'The picture is taken as soon as the view is drawn.'
STILL_DRAWING = ('the view is still being drawn, so no picture was taken; '
                 'ask again when it is done')

#: What is at work, each with the event loop it runs on.
_parts: dict = {}
#: Owner -> question; see :func:`ask`.
_questions: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def drawing(task):
    """*task* changes the picture until it is over. Returns *task*.

    Call it after the task got the callback that paints its answer: that
    callback is part of the work.
    """
    if asyncio.isfuture(task):
        _parts[task] = task.get_loop()
        task.add_done_callback(lambda done: _parts.pop(done, None))
    return task


def ask(owner, question: Callable[[object], bool]) -> None:
    """``question(owner)`` says whether *owner* is still drawing."""
    _questions[owner] = question


def _loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def busy() -> bool:
    """Whether something will still change the picture.

    Work of an event loop that is not the one running can never end from
    here, so it does not count; with no loop everything was drawn at once.
    """
    loop = _loop()
    if loop is None:
        return False
    for key, its in list(_parts.items()):
        if its is loop:
            return True
        if its.is_closed():
            _parts.pop(key, None)
    return vtk_threads.isRenderingHold() or any(
        question(owner) for owner, question in list(_questions.items()))


async def settled(cancelled: Callable[[], bool] | None = None) -> bool:
    """Return once everything is drawn: True, or False once *cancelled*
    says that the person does not want it any more."""
    quiet = False
    while True:
        if cancelled is not None and cancelled():
            return False
        if busy():
            quiet = False
        elif quiet:
            return True
        else:
            quiet = True
        await asyncio.sleep(LOOK_AGAIN_SECONDS)


def when_drawn(then, own=None):
    """*then* now, and its answer; or, while the view is being drawn, once it
    is: that is said on the status line and the answer is None.

    *own* gets the waiting task (``ties_of(window).own``).
    """
    if not busy():
        return then()
    tasks.say(WAITING)

    async def later():
        await settled()
        then()

    task = tasks.spawn(later(), what='Taking the picture')
    if own is not None:
        own(task)
    return None
