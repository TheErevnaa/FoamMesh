#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DP-8765. How many of the labels in the view are drawn, said in the status
line of the window and on the panel that shows them."""
from __future__ import annotations

import weakref

from PySide6.QtCore import QObject, QTimer
from shiboken6 import isValid

from foammesh.support.weak_slot import weak_slot

#: Said this long after the last frame: not while the view turns.
QUIET = 250


class LabelNote(QObject):
    """Follows the labels *view* draws; *told(text)* gets what there is to
    say, '' when every label in the view is drawn."""

    def __init__(self, panel, told):
        super().__init__(panel)
        self._told, self._view, self.text = told, None, ''
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(QUIET)
        self._timer.timeout.connect(weak_slot(self._say))

    def follow(self, view) -> None:
        """*view* draws labels (``labels_told``, ``labels_left_out``)."""
        self._view = weakref.ref(view)
        view.labels_told = weak_slot(self._drawn)

    def _drawn(self) -> None:
        if isValid(self) and isValid(self._timer):
            self._timer.start()

    def _say(self) -> None:
        view = self._view() if self._view is not None else None
        counts = view.labels_left_out() if view is not None else None
        text = '' if counts is None else self.tr(
            '{0:,} of the {1:,} labels in this view are drawn. '
            'Zoom in to see the rest.').format(*counts)
        if text == self.text:
            return
        before, self.text = self.text, text
        self._told(text)
        bar = getattr(self.parent().window(), 'statusBar', None)
        bar = bar() if callable(bar) else None
        if bar is None:
            return
        if text:
            bar.showMessage(text)
        elif bar.currentMessage() == before:
            bar.clearMessage()
