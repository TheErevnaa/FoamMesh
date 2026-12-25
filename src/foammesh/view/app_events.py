"""One event filter on the application, for whoever wants a few event types.

DP-7384. Qt hands every event of every object to each application-wide filter,
and a filter written in Python costs 3 to 4 microseconds an event before its
first line has run. Opening Preferences or building the window sends tens of
thousands. The wheel guard and the screen fit each had a filter of their own
though they want three event types between them; here they share one.
"""
from __future__ import annotations

from PySide6.QtCore import QObject

_filter: '_Filter | None' = None


class _Filter(QObject):
    def __init__(self, application):
        super().__init__(application)
        self.application = application
        self.wanted: dict = {}

    def eventFilter(self, watched, event) -> bool:
        handlers = self.wanted.get(event.type())
        if handlers is None:
            # DP-8546. The first events of a widget come from inside its
            # constructor, and PySide makes a stand-in for the half-made
            # widget to call this with. Whoever keeps this frame (a reader
            # of stacks) must not keep the stand-in: outliving the
            # constructor, it takes the finished widget's Python side away.
            del watched, event
            return False
        for handler in handlers:
            if handler(watched, event):
                return True
        return False


def watch(application, handler, *types) -> None:
    """Call ``handler(watched, event)`` for every event of *types* sent to
    any object; a true answer stops the event there."""
    global _filter
    if _filter is None:
        _filter = _Filter(application)
        application.installEventFilter(_filter)
    for kind in types:
        _filter.wanted[kind] = (*_filter.wanted.get(kind, ()), handler)


def unwatch(handler) -> None:
    """Take *handler* off again; the filter goes with the last one."""
    global _filter
    if _filter is None:
        return
    left = {kind: tuple(other for other in handlers if other != handler)
            for kind, handlers in _filter.wanted.items()}
    _filter.wanted = {kind: rest for kind, rest in left.items() if rest}
    if not _filter.wanted:
        _filter.application.removeEventFilter(_filter)
        _filter = None
