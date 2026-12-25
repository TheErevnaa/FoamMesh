"""What the panels of the window drop when the open case closes (DP-7933).

The pages live on in the window: "1 picked." of the case before stood on the
Structure page of a new one, and a surface picked there was still what a
button acted on. A panel that holds a pick, or a line about what was done,
has a ``forgetCase``; no case is open when it is called, so it reads none.
"""
from __future__ import annotations

import logging

from PySide6.QtWidgets import (QAbstractButton, QAbstractSpinBox, QComboBox,
                               QLineEdit, QSlider, QTabWidget, QWidget)

from foammesh.view.widgets.folder_header import FolderHeader

logger = logging.getLogger(__name__)


class AsBuilt:
    """DP-8168. The inputs under a panel as the program built them.

    A panel lives on when its case closes, and a choice made in it was the
    first one of the next project. It keeps one of these from the end of its
    ``__init__`` and puts the inputs back in its ``forgetCase``. What the
    application settings keep is not a case's and is no matter of this; nor
    is a fold, which is how the reader likes the page.
    """

    def __init__(self, root, but=()):
        spared = [id(widget) for widget in but]
        self._inputs = []
        for widget in root.findChildren(QWidget):
            if id(widget) in spared or isinstance(widget, FolderHeader):
                continue
            put = _input_of(widget)
            if put is not None:
                self._inputs.append(put)

    def putBack(self) -> None:
        for put, value in self._inputs:
            try:
                put(value)
            except RuntimeError:        # rebuilt since: it went with its form
                continue


def _input_of(widget):
    """``(setter, value)`` of an input, or None for any other widget."""
    if isinstance(widget, QAbstractSpinBox):
        # A length is held in metres: the unit may be another one by then.
        if hasattr(widget, 'setModelValue'):    # and may be None, unset
            return widget.setModelValue, widget.modelValue()
        if hasattr(widget, 'setMetres'):
            return widget.setMetres, widget.metres()
        if hasattr(widget, 'setValue'):
            return widget.setValue, widget.value()
        return None
    if isinstance(widget, (QComboBox, QTabWidget)):
        return widget.setCurrentIndex, widget.currentIndex()
    if isinstance(widget, QSlider):
        return widget.setValue, widget.value()
    if isinstance(widget, QLineEdit):
        if isinstance(widget.parentWidget(), (QAbstractSpinBox, QComboBox)):
            return None
        return widget.setText, widget.text()
    if isinstance(widget, QAbstractButton) and widget.isCheckable():
        group = widget.group()
        alone = not (widget.autoExclusive()
                     or (group is not None and group.exclusive()))
        # Of buttons that exclude each other, the one that was on turns the
        # others off.
        if alone or widget.isChecked():
            return widget.setChecked, widget.isChecked()
    return None


def forget_case(root) -> None:
    """Tell every panel under *root* that its case has closed."""
    try:
        widgets = root.findChildren(QWidget)
    except RuntimeError:            # a window that was never built holds none
        return
    for widget in widgets:
        forget = getattr(widget, 'forgetCase', None)
        if not callable(forget):
            continue
        try:
            forget()
        except Exception:                                    # noqa: BLE001
            logger.exception('%s kept what it said of the closed case',
                             widget.objectName() or type(widget).__name__)
