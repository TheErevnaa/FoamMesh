"""D06-S1. "Take it over?" for a case another computer seems to hold.

Asked by :class:`DesktopFacadeClient` when an operation was refused because a
program on another computer holds the case (``core.jobs.case_lease``). Whether
that one still works cannot be told from here: the entry can be of a computer
that crashed or was renamed, or have come with a copy of the case. The box is
window-modal but never blocks the event loop.
"""
from __future__ import annotations

import asyncio

from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QMessageBox

from foammesh.core.jobs.case_lease import other_computer_text
from widgets import async_message_box as messages


def _tr(text: str) -> str:
    return QCoreApplication.translate('TakeoverPrompt', text)


class TakeoverPrompt:
    """``await TakeoverPrompt(parent)(holders)`` -> whether to take it over."""

    def __init__(self, parent=None):
        self._parent = parent
        self.box: QMessageBox | None = None

    async def __call__(self, holders) -> bool:
        if self.box is not None:
            return False                        # it is being asked already
        box = self.box = messages.box(
            QMessageBox.Icon.Question, _tr('Take over the case'),
            _tr('{0}. Take it over?').format(other_computer_text(holders[0])),
            parent=self._parent)
        box.setObjectName('takeoverPrompt')
        box.setInformativeText(_tr(
            'Take it over only if FoamMesh no longer works on it there. Two '
            'computers that change one case spoil its mesh.'))
        box.setWindowModality(Qt.WindowModality.WindowModal)
        take = box.addButton(_tr('Take over'),
                             QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton(
            QMessageBox.StandardButton.Cancel))
        future = asyncio.get_running_loop().create_future()

        def clicked(button):
            if not future.done():
                future.set_result(button is take)

        def finished(_code):
            if not future.done():
                future.set_result(False)
        box.buttonClicked.connect(clicked)
        box.finished.connect(finished)
        box.show()
        try:
            return await future
        finally:
            self.box = None
            box.deleteLater()
