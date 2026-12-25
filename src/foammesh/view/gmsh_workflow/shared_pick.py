"""The one Pick tool, as a page asks for it (Plan 42 SG13).

Structure and Size at points each kept a hidden entity panel so they could
pick corners and points. They hold this instead: a small object that turns a
page's ``pickFor('Points')`` into a :class:`PickRequest` on the one
:class:`SelectionService`. The picker that serves it is the visible panel on
the Geometry row.
"""
from __future__ import annotations

import logging
import weakref

import shiboken6
from PySide6.QtCore import QObject, Signal

from foammesh.core.selection import SelectionService
from foammesh.core.selection.mesh_on_screen import mesh_on_screen
from foammesh.core.selection.pick import PickRequest

logger = logging.getLogger(__name__)

_FALLBACK: SelectionService | None = None


def selection_service() -> SelectionService:
    """The application's selection service (a private one without an app)."""
    global _FALLBACK
    try:
        from foammesh.app import app

        return app.selectionService
    except Exception:                                # noqa: BLE001
        logger.warning('no selection service of the application; the pages '
                       'share one of their own', exc_info=True)
    if _FALLBACK is None:
        _FALLBACK = SelectionService()
    return _FALLBACK


def mark_picked(row: dict, tool=None) -> None:
    """The entities of *row* were picked, or typed, just now.

    DP-7976. The numbers are of the model shown to pick in, so the row says
    which geometry that is; with none shown they are of the case as it is
    now (DP-8026), or, with no Pick tool to ask, when the row is stored.
    """
    of = getattr(selection_service().pick_source if tool is None else tool,
                 'pickedOn', None)
    mark = of(row) if callable(of) else None
    if mark is None:
        row.pop('picked_on', None)
    else:
        row['picked_on'] = mark


def follow_model() -> None:
    """DP-8589. The model was changed: the view shows it as it is now."""
    follow = getattr(selection_service().pick_source, 'followModel', None)
    if callable(follow):
        follow()


#: The SharedPick whose request was started last (a weak reference).
_last = None


def end_pick_off_its_page() -> None:
    """DP-8461. Another page is shown: the pick a page left open ends.

    It stayed live, so the next thing picked for another panel was stored on
    the page left as well, without a word.
    """
    pick = _last() if _last is not None else None
    if pick is not None and shiboken6.isValid(pick):
        pick.pageLeft()
    left = getattr(selection_service().pick_source, 'endPickOffItsPage', None)
    if callable(left):
        left()


class SharedPick(QObject):
    """A page's handle on the Pick tool; same calls the hidden panel had."""

    pickAccepted = Signal(object)
    #: DP-7976. The pick ended without an answer, for the reason given.
    pickRefused = Signal(str)

    def __init__(self, requester: str = '', ordered: bool = False,
                 parent=None, service_provider=None):
        super().__init__(parent)
        self._requester = requester
        self._ordered = ordered
        self._provider = service_provider or selection_service
        self._status = ''
        self._request = None
        self._seen = False

    def service(self) -> SelectionService:
        return self._provider()

    def pickFor(self, filter_name: str | None = None) -> bool:
        service = self.service()
        request = PickRequest(
            (filter_name or 'Surfaces',), requester=self._requester,
            ordered=self._ordered, on_accept=self.pickAccepted.emit,
            on_cancel=self._ended)
        source = self._source()
        asks = getattr(source, 'meshOnScreen', None)
        started = service.begin_pick(
            request, engine='gmsh',
            mesh_on_screen=asks() if callable(asks) else mesh_on_screen())
        self._status = '' if started else service.pick_reason
        global _last
        self._request = request if started else None
        self._seen = self._onScreen()
        _last = weakref.ref(self)
        return started

    def _onScreen(self) -> bool:
        shown = getattr(self.parent(), 'isVisible', None)
        return bool(callable(shown) and shown())

    def pageLeft(self) -> None:
        """End the pick of this page when the page is no longer shown."""
        service = self.service()
        if (self._request is None or service.active_pick is not self._request
                or not self._seen or self._onScreen()):
            return
        reason = self.tr('The pick ended: its page was left.')
        end = getattr(self._source(), 'endPick', None)
        if callable(end):
            end(reason)
        if service.active_pick is self._request:
            service.refuse(reason)
            service.cancel_pick()

    def _ended(self) -> None:
        self._status = self.service().pick_reason
        if self._status:
            self.pickRefused.emit(self._status)

    def pickedOn(self, row: dict) -> dict | None:
        """The mark of *row*, picked in the model shown (DP-7976)."""
        of = getattr(self._source(), 'pickedOn', None)
        return of(row) if callable(of) else None

    def cancel(self) -> None:
        self.service().cancel_pick()

    def status(self) -> str:
        return self._status

    def _source(self):
        return self.service().pick_source

    def hasModel(self) -> bool:
        source = self._source()
        return bool(source is not None and source.hasModel())

    def picker(self):
        source = self._source()
        return source.picker() if source is not None else None
