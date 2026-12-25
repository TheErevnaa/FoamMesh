"""What ties a window to the rest of the app, let go in one place (DP-7967).

The app's buses, the job manager and the open session outlive a window, and a
call it queued for the next turn of the event loop outlived it too:
``QTimer.singleShot(0, self.refresh)`` runs on a window whose widgets are gone.
Everything the window hears is held here, by the window or by its open case,
and everything it asks to be called for goes through :func:`later`. A window
that closes, and one that is deleted without closing, leaves both at once.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QTimer

logger = logging.getLogger(__name__)


class WindowTies:
    """The undos and the running refreshes of one window.

    Never holds the window itself: the window's ``destroyed`` signal keeps
    this object, and what it lists is dropped when it is let go.
    """

    def __init__(self):
        #: The window has closed or is gone; it is told and asked nothing.
        self.gone = False
        self._window: list = []
        self._case: list = []
        self._tasks: set = set()
        self._calls: dict = {}

    def hold(self, *undos) -> None:
        """Undone when the window goes."""
        self._window.extend(undos)

    def hold_case(self, *undos) -> None:
        """Undone when the open case closes, or the window goes with it."""
        self._case.extend(undos)

    def own(self, task):
        """A refresh that is not finished on a window that is gone."""
        if callable(getattr(task, 'add_done_callback', None)):
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return task

    def case_closed(self) -> None:
        _undo(self._case)

    def leave(self) -> None:
        self.gone = True
        self._calls.clear()
        self.case_closed()
        _undo(self._window)
        for task in tuple(self._tasks):
            if not task.done() and not task.get_loop().is_closed():
                task.cancel()
        self._tasks.clear()


def _undo(undos: list) -> None:
    while undos:
        try:
            undos.pop()()
        except Exception:                                   # noqa: BLE001
            # The others are still to be let go of.
            logger.exception('a window could not leave what it followed')


def ties_of(window) -> WindowTies:
    """The window's ties; new ones for a stand-in that has none."""
    ties = getattr(window, '__dict__', {}).get('_ties')
    return ties if isinstance(ties, WindowTies) else WindowTies()


def later(window, wait: int, call) -> None:
    """``QTimer.singleShot(wait, call)`` that goes with *window*.

    The window is the timer's context, so Qt drops the call when the window
    is deleted; one that has closed and still stands is not called either.
    The ties hold the call and the timer does not: PySide never drops the
    call of a timer whose context went first, and with it the window.
    """
    ties = getattr(window, '__dict__', {}).get('_ties')
    if ties is None:                    # a stand-in of a test, never built
        QTimer.singleShot(wait, call)
        return

    key = object()
    ties._calls[key] = call

    def due():
        asked = ties._calls.pop(key, None)
        if asked is not None:
            asked()
    QTimer.singleShot(wait, window, due)
