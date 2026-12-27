#!/usr/bin/env python
# -*- coding: utf-8 -*-

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout, QDialogButtonBox

from .new_project_widget import NewProjectWidget


class NewProjectDialog(QDialog):
    pathSelected = Signal(Path)

    #: Plan 53. What the sheet is for: ``create`` (File → New, Save as new
    #: project) or ``save`` (Save case, Save as outside a project). Both ask
    #: for the project folder; Plan 54 R1: *create* also asks for the target
    #: and the mesher, above the location box, and *save* shows neither (the
    #: case was made with them).
    MODES = ('create', 'save')

    def __init__(self, parent, title, path=None, suffix=None, note=None,
                 name='', projectVersion=None, mode='save', route=None,
                 routeOptions=None):
        super().__init__(parent)

        if mode not in self.MODES:
            raise ValueError(f'mode is one of {self.MODES}')
        self._mode = mode

        self.resize(500, self.size().height())

        self._widget = NewProjectWidget(self, path, suffix, name)
        if projectVersion is not None:
            # Plan 53 (DP-6725): the location is the project folder and the
            # case lands in its next version folder; there is no name box.
            self._widget.setProjectVersion(projectVersion)
            if mode == 'save':
                # DP-9174. Save case makes the folder that is typed; it said
                # so, and under it that the folder is not a folder.
                self._widget.setFoldersAreMade()
        if mode == 'create' and route is not False:
            # Plan 54 R1. *route* is the pair shown first (the last one
            # used, from the app settings); *routeOptions* are those of
            # ``ProjectRouteRows`` (a probe for tests, ``fixed`` for a sheet
            # that copies a case with its pair). ``route=False`` leaves the
            # rows out: a copy of an older case that has no pair to show.
            self._widget.addRouteRows(route, **dict(routeOptions or {}))
        self._meshSettings = None
        if mode == 'create':
            # Plan 54 W1. The start sheet is Mesh settings' content: mesh
            # size, physics preset, mode and cores, under the route rows.
            from foammesh.view.meshing_method.mesh_settings_sheet import (
                StartMeshSettingsRows)
            form = self._widget._ui.formLayout
            row = 2 if self._widget.routeRows() is not None else 0
            self._meshSettings = StartMeshSettingsRows(form, row, self._widget)

        layout = self._contentLayout()
        if note:
            # D7. Saving a case took four dialogs in a row, the first of them
            # a message box whose whole content was the reason for the other
            # three. A sheet can carry its own reason.
            explanation = QLabel(note, self)
            explanation.setWordWrap(True)
            layout.addWidget(explanation)
        layout.addWidget(self._widget)

        self._buttonBox = QDialogButtonBox(self)
        self._buttonBox.setStandardButtons(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(self._buttonBox)

        self.setWindowTitle(title)
        self._buttonBox.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)

        # DP-6622. `resize(500, self.size().height())` above ran before
        # there was a layout, so the height was Qt's default for a new
        # window and the spare height stood as an empty band above the
        # buttons. The dialog is as tall as its rows, and wide enough for
        # a real case path.
        self.resize(560, self.sizeHint().height())

        self._connectSignalsSlots()

    def showEvent(self, event):
        super().showEvent(event)
        # DP-9366. The focus stood on Browse, so Enter opened the folder
        # window and typing went nowhere. A sheet that asks for the project
        # folder only has no name box: the focus is on the folder.
        ui = self._widget._ui
        self._buttonBox.button(
            QDialogButtonBox.StandardButton.Ok).setDefault(True)
        if ui.projectName.isVisibleTo(self):
            ui.projectName.setFocus()
            ui.projectName.selectAll()
        else:
            ui.projectLocation.setFocus()

    def _contentLayout(self):
        """Where the sheet's rows go; ``GetStartedDialog`` puts its list of
        cases beside them."""
        return QVBoxLayout(self)

    def projectPath(self):
        path = self._widget.projectPath()
        return None if path is None else Path(path)

    def mode(self) -> str:
        return self._mode

    def routeRows(self):
        """Plan 54 R1. The Target and Mesher rows; None in save mode."""
        return self._widget.routeRows()

    def route(self):
        """Plan 54 R1. The target and mesher chosen
        (``core.case.route.Route``), or None in save mode."""
        rows = self._widget.routeRows()
        return None if rows is None else rows.route()

    def meshSettingsRows(self):
        """Plan 54 W1. The start sheet's Mesh settings rows (create mode)."""
        return self._meshSettings

    def meshSettings(self) -> dict | None:
        """Plan 54 W1. Mesh size, physics preset, mode and cores chosen;
        None in save mode."""
        rows = self._meshSettings
        return None if rows is None else rows.values()

    def projectFolder(self):
        """Plan 53. The project folder chosen, in project mode; else None."""
        path = self.projectPath()
        if path is None or not self._widget.isProjectVersion():
            return None
        return path.parent.parent

    def accept(self):
        """DP-6722. OK is disabled while the rows name no usable folder, but
        ``accept()`` itself was not: a caller that reached it some other way
        got an accepted sheet with no path, and ``Path(None)`` raised in
        Save case. With no path the sheet stays open and says why."""
        if self.projectPath() is None:
            self._widget.revalidate()
            return
        super().accept()

    def _connectSignalsSlots(self):
        self._widget.pathChanged.connect(self._pathChanged)
        self._buttonBox.button(QDialogButtonBox.StandardButton.Ok).clicked.connect(self._accept)
        self._buttonBox.button(QDialogButtonBox.StandardButton.Cancel).clicked.connect(self.reject)
        # DP-6722. The widget validated a suggested name in its own
        # constructor, before this connection, so its pathChanged was missed
        # and OK stood disabled on a free folder until something was typed.
        self._pathChanged(self._widget.projectPath())

    def _pathChanged(self, path):
        self._buttonBox.button(QDialogButtonBox.StandardButton.Ok).setEnabled(path is not None)

    def _accept(self):
        path = self.projectPath()
        if path is None:
            self._widget.revalidate()
            return
        self.pathSelected.emit(path)
        self.accept()
