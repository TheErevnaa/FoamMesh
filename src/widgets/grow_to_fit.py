"""Make a dialog larger when a text on it grew after it was sized.

A dialog takes its size when it is first shown. A line written later (the
answer of a check that ran meanwhile) wraps in the width there is and was cut
above and below. :func:`grow_to_fit` gives the dialog the height its texts
need; it never makes it smaller, so a size the person gave it stays.
"""
from __future__ import annotations

from PySide6.QtWidgets import QWidget


def grow_to_fit(dialog: QWidget) -> None:
    layout = dialog.layout()
    if layout is None:
        return
    # A row on screen keeps its old size until its own layout is asked again,
    # the innermost first.
    for row in reversed(dialog.findChildren(QWidget)):
        if row.layout() is not None and not row.isWindow():
            row.layout().invalidate()
            row.layout().activate()
            row.updateGeometry()
    layout.invalidate()
    layout.activate()
    screen = dialog.screen()
    room = None if screen is None else screen.availableSize()
    wanted = dialog.size().expandedTo(dialog.sizeHint())
    if room is not None:
        wanted = wanted.boundedTo(room)
    if layout.hasHeightForWidth():
        # For the width it will have, which the screen may have cut.
        wanted.setHeight(max(wanted.height(),
                             layout.totalHeightForWidth(wanted.width())))
    if room is not None:
        wanted = wanted.boundedTo(room)
    dialog.resize(wanted.expandedTo(dialog.size()))
