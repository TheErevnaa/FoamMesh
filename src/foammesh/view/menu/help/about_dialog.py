#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Help > About.

DP-6610 (dialog review 2026-12-04): the about text is a few plain wrapped
lines with no scroll box of its own (the long credits are on the Licences
page, :data:`license_dialog.CREDITS_MARKDOWN`), and the diagnostics wrap to
the dialog's width, so nothing is cut at the right edge.
"""

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QPlainTextEdit, QSizePolicy, QTextBrowser,
)

from app_properties import meshAppProperties
from foammesh.app import app
from foammesh.core.branding import RuntimeDiagnostics

from .about_dialog_ui import Ui_AboutDialog
from .license_dialog import LicenseDialog


class _FitToText(QObject):
    """Keeps a scroll-less text browser exactly as tall as its text at its
    current width (DP-6610)."""

    def __init__(self, browser):
        super().__init__(browser)
        self._browser = browser
        browser.installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self._browser and event.type() in (
                QEvent.Type.Resize, QEvent.Type.Show):
            self.fit()
        return False

    def fit(self) -> int:
        browser = self._browser
        document = browser.document()
        width = max(browser.viewport().width(), 200)
        document.setTextWidth(width)
        margins = browser.contentsMargins()
        height = int(document.size().height() + 0.5) + margins.top() \
            + margins.bottom() + 2 * browser.frameWidth()
        if browser.minimumHeight() != height:
            browser.setFixedHeight(height)
        return height


class AboutDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self._ui = Ui_AboutDialog()
        self._ui.setupUi(self)

        self._ui.logo.setPixmap(meshAppProperties.logo())
        # DP-6610. Four short lines; the credits (BaramMesh, Gmsh, HXT, p4est,
        # libsc and who does not endorse FoamMesh) are on the Licences page.
        self._ui.description.setText(self.tr(
            '<h2>{name} {version}</h2>'
            '<p>Standalone OpenFOAM meshing workbench. Product identity: '
            '<b>Erevnaa / FOAM</b>.</p>'
            '<p>Free and open-source software licensed under '
            'GPL-3.0-or-later.</p>'
            '<p>Credits for the code it is built on, and who does not endorse '
            'it, are under Licenses and notices.</p>').format(
                name=meshAppProperties.fullName,
                version=meshAppProperties.version))
        self._diagnostics = RuntimeDiagnostics.collect(
            meshAppProperties.fullName, meshAppProperties.version, app.capabilities)
        self._ui.diagnostics.setPlainText(self._diagnostics.as_text())
        self._fitter = None
        self._layOut()

        self._dialog = None

        self._connectSignalsSlots()

    def _layOut(self) -> None:
        """DP-6610. No scroll box round the about text; the diagnostics wrap."""
        description = self._ui.description
        if isinstance(description, QTextBrowser):
            description.setFrameShape(QFrame.Shape.NoFrame)
            description.setVerticalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            description.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            description.setSizePolicy(QSizePolicy.Policy.Expanding,
                                      QSizePolicy.Policy.Fixed)
            description.viewport().setAutoFillBackground(False)
            description.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._fitter = _FitToText(description)
            self._fitter.fit()
        diagnostics = self._ui.diagnostics
        if isinstance(diagnostics, QPlainTextEdit):
            diagnostics.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            diagnostics.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _connectSignalsSlots(self):
        self._ui.close.clicked.connect(self.close)
        self._ui.copyDiagnostics.clicked.connect(self._copyDiagnostics)
        self._ui.thirdPartySoftwares.clicked.connect(self._showLicenses)

    def _copyDiagnostics(self):
        QApplication.clipboard().setText(self._diagnostics.as_text())
        self._ui.copyDiagnostics.setText(self.tr('Copied'))

    def _showLicenses(self):
        self._dialog = LicenseDialog(self)
        self._dialog.show()
