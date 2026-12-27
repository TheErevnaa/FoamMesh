#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""A small (i) mark that holds an instruction until a person asks for it.

Instructions used to sit on the pages as open paragraphs, and on most steps
they filled the sheet the controls are meant to have (user, 2026-12-15: "these
instructions need not be given just like that ... only available when we hover
over"). An :class:`InfoHint` is a drop-in for such a label: ``text()`` and
``setText()`` keep the whole instruction, the page shows only the mark, and the
text appears as a tooltip on hover, on a click, and on Space or Enter when the
mark has keyboard focus. Lines that report the state of the case (a verdict, a
size estimate, a warning) stay ordinary labels: they are not instructions.

The mark is painted, not a glyph: the bundled font has no (i) character, and a
missing glyph makes Qt scan every installed font on the GUI thread.
"""
from __future__ import annotations

import html

from PySide6.QtCore import QPoint, QRectF, QSize, Qt
from PySide6.QtGui import QFont, QPainter, QPalette, QPen
from PySide6.QtWidgets import QLabel, QSizePolicy, QToolTip

_SIDE = 16


def tooltip_html(text: str) -> str:
    """``<qt>`` makes Qt wrap a long tooltip instead of one endless line."""
    return '<qt>' + html.escape(text).replace('\n', '<br>') + '</qt>' if text else ''


class InfoHint(QLabel):
    def __init__(self, text='', parent=None):
        # QLabel(parent) is a call form too: a widget first is the parent.
        if not isinstance(text, str) and text is not None:
            text, parent = '', text
        super().__init__(parent)
        self._full = ''
        self.setFixedSize(QSize(_SIDE + 4, _SIDE + 4))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.WhatsThisCursor)
        self.setAccessibleName(self.tr('More about this'))
        self.setText(text)

    # The whole instruction stays readable to code and to screen readers.
    def text(self) -> str:                                        # noqa: D401
        return self._full

    def setText(self, text: str) -> None:
        self._full = text or ''
        super().setText('')
        self.setToolTip(tooltip_html(self._full))
        self.setAccessibleDescription(self._full)
        self.update()

    def setWordWrap(self, _on: bool) -> None:                     # a mark does not wrap
        return

    def _show(self) -> None:
        if self._full:
            QToolTip.showText(self.mapToGlobal(QPoint(0, self.height())),
                              tooltip_html(self._full), self)

    def mousePressEvent(self, event):
        self._show()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._show()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event):
        if not self._full:
            return
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            colour = self.palette().color(QPalette.ColorRole.Link)   # DP-9102
            if self.hasFocus():
                p.setPen(QPen(colour, 1.0, Qt.PenStyle.DotLine))
                p.drawRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1))
            box = QRectF(2.5, 2.5, _SIDE - 1, _SIDE - 1)
            p.setPen(QPen(colour, 1.3))
            p.drawEllipse(box)
            font = QFont(self.font())
            font.setBold(True)
            font.setPixelSize(10)
            p.setFont(font)
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, 'i')


def with_hint(widget, hint: InfoHint, parent=None, stretch: bool = True):
    """The control and its (i) mark on one row, the mark right after it."""
    from PySide6.QtWidgets import QHBoxLayout, QWidget
    row = QWidget(parent)
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    from foammesh.view.theming.metrics import GAP_TIGHT
    lay.setSpacing(GAP_TIGHT)
    lay.addWidget(widget, 1 if stretch else 0)
    lay.addWidget(hint, 0, Qt.AlignmentFlag.AlignVCenter)
    if not stretch:
        lay.addStretch(1)
    return row


def hint_row(hint: InfoHint, parent=None):
    """A mark on its own, at the right of the row it sits on."""
    from PySide6.QtWidgets import QHBoxLayout, QWidget
    row = QWidget(parent)
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addStretch(1)
    lay.addWidget(hint)
    return row
