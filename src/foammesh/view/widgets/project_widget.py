#!/usr/bin/env python
# -*- coding: utf-8 -*-

from PySide6.QtWidgets import QSizePolicy, QWidget
from PySide6.QtCore import Qt, Signal

from widgets.new_project_widget import elide_path

from .project_widget_ui import Ui_ProjectWidget


class ProjectWidget(QWidget):
    removeClicked = Signal()

    def __init__(self, path):
        super().__init__()
        self._ui = Ui_ProjectWidget()
        self._ui.setupUi(self)

        self._ui.name.setText(path.name)

        # DP-6595 (dialog review 2026-12-04). The whole path is kept here and
        # handed out by `getProjectPath()`; the label draws it shortened in
        # the middle (drive ... case folder) to the width it is given, and
        # the tooltip carries all of it. The label used to ask for the width
        # of the whole path, which put a horizontal scroll bar on the list.
        self._path = str(path)
        self._ui.path.setText(self._path)
        self._ui.path.setToolTip(self._path)
        self._ui.name.setToolTip(self._path)
        self._name = str(path.name)
        self._ui.path.setSizePolicy(QSizePolicy.Policy.Ignored,
                                    self._ui.path.sizePolicy().verticalPolicy())
        # DP-6595 (live capture 2026-12-04). The name label was Ignored too,
        # beside a date label that was Expanding: the layout gave the date
        # all 532 px and the bold case name 0 px, so no name showed. The name
        # now takes the row's spare width (stretch 1) and the date only what
        # its text needs, at the right; a name too long for the row is
        # shortened at its end, and the tooltip carries the whole path.
        row = self._ui.horizontalLayout
        self._ui.name.setSizePolicy(QSizePolicy.Policy.Ignored,
                                    self._ui.name.sizePolicy().verticalPolicy())
        self._ui.name.setMinimumWidth(1)
        self._ui.status.setSizePolicy(QSizePolicy.Policy.Preferred,
                                      self._ui.status.sizePolicy().verticalPolicy())
        row.setStretchFactor(self._ui.name, 1)
        row.setStretchFactor(self._ui.status, 0)
        # DP-6595. The 40 px accent square beside every case said nothing:
        # it held no thumbnail and no engine, so project_widget.ui no
        # longer has it.

        if not path.is_dir():
            self._ui.path.setDisabled(True)
            self._ui.name.setDisabled(True)

        # DP-210. The button paints a cross and no words. It drops the
        # project from the recent list rather than from disk, which is
        # the distinction the confirmation goes on to draw, so the
        # tooltip draws it here too.
        self._ui.remove.setToolTip(
            self.tr('Remove {0} from the list').format(path.name))
        self._ui.remove.setAccessibleName(self._ui.remove.toolTip())

        self._ui.remove.clicked.connect(self._remove)

    def getProjectPath(self):
        return self._path

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide()

    def showEvent(self, event):
        super().showEvent(event)
        self._elide()

    def _elide(self):
        label = self._ui.path
        width = label.contentsRect().width()
        if width > 0:
            shown = elide_path(self._path, label.fontMetrics(), width)
            if label.text() != shown:
                label.setText(shown)
        name = self._ui.name
        width = name.contentsRect().width()
        if width > 0:
            shown = name.fontMetrics().elidedText(
                self._name, Qt.TextElideMode.ElideRight, width)
            if name.text() != shown:
                name.setText(shown)

    def caseName(self) -> str:
        """The case folder's whole name (the label may draw it shortened)."""
        return self._name

    def _remove(self):
        self.removeClicked.emit()

