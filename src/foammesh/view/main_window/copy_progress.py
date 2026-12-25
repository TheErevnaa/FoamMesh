"""DP-7970. The window while a copy of its case is written.

Save case as, Save case of an untitled case, Save copy, an import into a copy
and a mesher changed in a new version all copy the whole case and pack it into
a project file. That took place on the window's own thread: 5 s without an
answer for a case of 133 MB.

The work is in a worker now. A progress window says how far it is and holds
the main window, so nothing is typed into a case that is being copied; its
Cancel leaves no file. It is a run of the case (``core.jobs.pipeline_cancel``),
so closing the window and a connected program's cancel find it too.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QWidget

from foammesh.core.jobs import pipeline_cancel
from widgets.progress_dialog import ProgressDialog


def _tr(text: str) -> str:
    return QCoreApplication.translate('CopyProgress', text)


class CopyCancelled(ValueError):
    """The person cancelled: nothing was written, the case is as it was."""


class Copying:
    """One copy of the open case, from its first file to its last."""

    def __init__(self, run, dialog):
        self.run, self._dialog = run, dialog
        self._stage, self._bytes = '', None

    # -- asked and told by the worker ------------------------------------- #

    def check(self) -> None:
        self.run.check()

    def commit(self) -> None:
        """The new file takes its name: no Cancel from here."""
        self.run.commit()

    def went(self, done: int, total: int) -> None:
        self._bytes = (done, total)

    # -- the window -------------------------------------------------------- #

    def say(self, stage: str) -> None:
        self._stage, self._bytes = stage, None
        self.show()

    def text(self) -> str:
        if self.run.cancelled:
            return _tr('Cancelling…')
        if self._bytes and self._bytes[1]:
            return _tr('{0} {1} %').format(
                self._stage, 100 * self._bytes[0] // self._bytes[1])
        return self._stage

    def show(self) -> None:
        if self._dialog is not None and self._dialog.labelText() != self.text():
            self._dialog.setLabelText(self.text())

    def set(self) -> bool:
        """Cancel; False when the new file is there already."""
        stopped = pipeline_cancel.cancel_all(self.run.case_path)['stopped']
        self.show()
        return bool(stopped)

    async def _showing(self) -> None:
        while True:
            self.show()
            await asyncio.sleep(0.1)


@asynccontextmanager
async def copying(window, case_path, title: str):
    """Hold *window* while a copy of the case at *case_path* is written."""
    run = pipeline_cancel.start(case_path)
    dialog = ProgressDialog(
        window, title, cancelable=True, autoCloseOnCancel=False,
        modal=True) if isinstance(window, QWidget) else None
    copy = Copying(run, dialog)
    before = getattr(window, '_saveAsCancel', None)
    window._saveAsCancel = copy
    showing = asyncio.ensure_future(copy._showing())
    if dialog is not None:
        dialog.cancelClicked.connect(copy.set)
        dialog.open()
    try:
        yield copy
    finally:
        showing.cancel()
        window._saveAsCancel = before
        pipeline_cancel.finish(run)
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()
