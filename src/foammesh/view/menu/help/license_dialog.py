#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Help > Licenses and notices.

DP-6611 (dialog review 2026-12-04): the Third Party file is Markdown, so its
tab renders it (headings, bold and the component table) instead of showing
the raw marks.  DP-6610: the credits that used to fill the About box head
that tab.
"""

from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QTextBrowser

from foammesh.core.documentation import document_text
from .license_dialog_ui import Ui_LicenseDialog

#: DP-6610. The credits moved here from the About box.
CREDITS_MARKDOWN = (
    '# Credits\n\n'
    'FoamMesh is derived from NEXTfoam BaramMesh 26.2.1. Upstream copyright '
    'and licence notices are retained.\n\n'
    'The automatic mesh size field is derived from Gmsh 4.15.2 (C. Geuzaine, '
    'J.-F. Remacle; automatic size field by Arthur Bawin) and HXT '
    '(Université catholique de Louvain), GPL-2.0-or-later, and uses p4est and '
    'libsc. Gmsh is not endorsed by, and does not endorse, FoamMesh.\n\n'
    'FoamMesh is not approved or endorsed by OpenCFD Limited, the OpenFOAM '
    'Foundation, CFD Direct, or NEXTfoam Co., Ltd.\n\n'
)


class LicenseDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self._ui = Ui_LicenseDialog()
        self._ui.setupUi(self)
        self._ui.licenseText.setPlainText(document_text('LICENSE'))
        self._ui.noticeText.setPlainText(document_text('NOTICE'))
        #: What Copy puts on the clipboard for the Third Party tab: the file.
        self._thirdPartySource = document_text('THIRD_PARTY.md')
        self._ui.thirdPartyText = self._markdownView(self._ui.thirdPartyText)
        self._ui.thirdPartyText.setMarkdown(
            CREDITS_MARKDOWN + self._thirdPartySource)
        self._ui.close.clicked.connect(self.close)
        self._ui.copy.clicked.connect(self._copyCurrentTab)

    @staticmethod
    def _markdownView(plain):
        """DP-6611. A read-only browser in the place of the plain text box,
        with its name, so the Markdown is drawn."""
        if isinstance(plain, QTextBrowser):
            return plain
        holder = plain.parentWidget()
        view = QTextBrowser(holder)
        view.setObjectName(plain.objectName() or 'thirdPartyText')
        view.setOpenExternalLinks(True)
        view.setReadOnly(True)
        layout = holder.layout() if holder is not None else None
        if layout is not None:
            layout.replaceWidget(plain, view)
        plain.hide()
        plain.setParent(None)
        plain.deleteLater()
        return view

    def thirdPartyMarkdown(self) -> str:
        return self._thirdPartySource

    def _copyCurrentTab(self):
        page = self._ui.tabs.currentWidget()
        browser = page.findChild(QTextBrowser) if page is not None else None
        if browser is not None and browser is self._ui.thirdPartyText:
            QApplication.clipboard().setText(
                CREDITS_MARKDOWN + self._thirdPartySource)
            self._ui.copy.setText(self.tr('Copied'))
            return
        editor = page.findChild(QPlainTextEdit) if page is not None else None
        if editor is not None:
            QApplication.clipboard().setText(editor.toPlainText())
            self._ui.copy.setText(self.tr('Copied'))
