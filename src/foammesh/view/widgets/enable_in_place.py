"""A button that waits for its work, on a page that stays where it is.

DP-8481. Qt gives the keyboard focus of a control that is switched off to the
next one, and a scrolled page brings that one into view: "Show in viewport"
threw its page to the top.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget

_HELD = 'foammeshHeldFocus'


def enable_in_place(widget: QWidget, on: bool) -> None:
    """``widget.setEnabled(on)``; the page is not scrolled, and a widget that
    had the focus has it again unless a person has gone elsewhere."""
    window = widget.window()
    if not on:
        focus = window.focusWidget()
        if focus is not None and widget.isEnabled() and (
                focus is widget or widget.isAncestorOf(focus)):
            focus.clearFocus()
            focus.setProperty(_HELD, True)
        widget.setEnabled(False)
        return
    widget.setEnabled(True)
    if widget.property(_HELD):
        widget.setProperty(_HELD, None)
        if window.focusWidget() is None and widget.isVisible():
            widget.setFocus(Qt.FocusReason.OtherFocusReason)
