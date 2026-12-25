"""Tells the owner of a size picture that the case it was made from changed.

DP-7244. A page re-reads its case when it is on screen, but the size field, the
conformity points and the samples of one Gmsh field stay in the viewport when
the user goes to another page. Moving a part or making the mesh again there
left a picture of the old one, so whoever draws it listens while it is up.
"""
from __future__ import annotations

import logging

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QStackedWidget

from foammesh.core.project.events import Event

logger = logging.getLogger(__name__)


class CaseWatch(QObject):
    """Listens between :meth:`start` and :meth:`stop`, or until it is deleted."""

    geometryChanged = Signal()
    meshChanged = Signal()
    _heard = Signal(str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self._client = client
        self._leave: list = []
        # An event comes from whatever thread made the change.
        self._heard.connect(self._tell, Qt.ConnectionType.QueuedConnection)
        self.destroyed.connect(
            lambda *_args, leave=self._leave: _release(leave))

    def start(self) -> None:
        subscribe = getattr(self._client, 'subscribe', None)
        if self._leave or subscribe is None:
            return
        try:
            for event in (Event.ARTIFACT_GEOMETRY_CHANGED,
                          Event.ARTIFACT_MESH_CHANGED,
                          Event.ARTIFACT_RESTORED):
                self._leave.append(subscribe(event, self._told))
        except Exception:                                    # noqa: BLE001
            logger.debug('no case to follow', exc_info=True)

    def stop(self) -> None:
        _release(self._leave)

    def _told(self, *, event='', **_payload) -> None:
        try:
            self._heard.emit(str(event))
        except RuntimeError:                             # already deleted
            pass

    def _tell(self, event: str) -> None:
        if not self._leave:
            return                       # taken away before this was delivered
        if event == Event.ARTIFACT_GEOMETRY_CHANGED:
            self.geometryChanged.emit()
        else:
            self.meshChanged.emit()


def page_left(widget) -> bool:
    """DP-8342. Whether *widget* is hidden because another page is shown (and
    not because its section was folded or the window was made small)."""
    while widget is not None:
        outer = widget.parentWidget()
        # The stack hides its page itself, before it names the next one.
        if isinstance(outer, QStackedWidget) and widget.isHidden():
            return True
        widget = outer
    return False


def _release(leave: list) -> None:
    while leave:
        leave.pop()()


__all__ = ['CaseWatch', 'page_left']
