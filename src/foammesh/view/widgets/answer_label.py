"""The line that says what a press did, brought to where it can be read.

DP-8006. A panel longer than its column answered a press on a line below the
edge of the page: the person pressed Run script and saw nothing change.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QTimer
from PySide6.QtWidgets import (
    QAbstractButton, QDialog, QLabel, QScrollArea, QWidget)


def _lay_out(widget: QWidget) -> None:
    """Give the new words of *widget* their height now, up to its window.

    DP-8027. Each layout between the line and the window hears of it in a
    turn of its own; the view moved and the window grew before the last of
    them had, by the height of the old words.
    """
    around = widget.parentWidget()
    while around is not None:
        if around.layout() is not None:
            around.layout().activate()
        if isinstance(around, QScrollArea):
            QCoreApplication.sendEvent(
                around, QEvent(QEvent.Type.LayoutRequest))
        around = None if around.isWindow() else around.parentWidget()


def bring_into_view(widget: QWidget) -> None:
    """Scroll every area round *widget* as little as it takes to show it.

    One taller than the area starts at its first line.
    """
    def scroll() -> None:
        try:
            if not widget.isVisible():
                return
            _lay_out(widget)
            area = widget.parentWidget()
            while area is not None:
                if (isinstance(area, QScrollArea)
                        and widget.height() > area.viewport().height()):
                    bar = area.verticalScrollBar()
                    bar.setValue(bar.value() + widget.mapTo(
                        area.viewport(), QPoint(0, 0)).y())
                elif isinstance(area, QScrollArea):
                    area.ensureWidgetVisible(widget, 0, 4)
                area = area.parentWidget()
        except RuntimeError:
            pass                                      # the panel has gone

    # After the layout has given the new words their height.
    QTimer.singleShot(0, scroll)


def make_room(widget: QWidget) -> None:
    """Let the dialog *widget* stands in grow with its words (DP-8027)."""
    def grow() -> None:
        from foammesh.view.theming import fit_screen
        try:
            window = widget.window()
            if widget.isVisible() and isinstance(window, QDialog):
                _lay_out(widget)
                fit_screen.grow(window)
        except RuntimeError:
            pass                                      # the panel has gone

    QTimer.singleShot(0, grow)


class AnswerLabel(QLabel):
    """A word-wrapped answer line, scrolled into view when it answers.

    Only as the answer to a button of its own panel, which then has the
    keyboard focus of its window (DP-8027: of the window, not of the screen;
    the answer may come while another program is in front). A line filled by a refresh, by a row that was chosen or
    by a connected program moves nothing.
    """

    def __init__(self, parent=None) -> None:
        super().__init__('', parent)
        self.setWordWrap(True)

    def setText(self, text: str) -> None:
        super().setText(text)
        if text and isinstance(self.window(), QDialog):
            make_room(self)
        panel, focus = self.parentWidget(), self.window().focusWidget()
        if (text and panel is not None
                and isinstance(focus, QAbstractButton)
                and panel.isAncestorOf(focus)):
            bring_into_view(self)


__all__ = ['AnswerLabel', 'bring_into_view', 'make_room']
