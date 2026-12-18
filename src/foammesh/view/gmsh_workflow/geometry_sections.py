"""Plan 54 W2. Where the Gmsh geometry tools are shown.

The Gmsh step "Edit geometry" is merged away. Its tools are still built by
the page of the task ``gmsh.geometry`` (they need that page's session,
viewport and pick providers, and they register the local-API objects of the
panels), but they are *shown* where the person already works:

* ``GEOMETRY`` -- pick entities and physical groups, and the Gmsh geometry
  options: a section of `1. Geometry`;
* ``BUILD`` -- the Gmsh session builder: a section of Build solid…;
* ``IMPORT`` -- Open or merge a file: a section of Import file….

A page *offers* a section and a place *hosts* it; whichever comes second
puts the widget in. A section that nothing hosts stays in the page that
built it (a page built alone, in a test), so nothing is lost. When the page
goes away (an engine switch rebuilds the pages) its sections go with it.
"""
from __future__ import annotations

import shiboken6
from PySide6.QtCore import QEvent, QObject

GEOMETRY = 'geometry'
BUILD = 'build'
IMPORT = 'import'

_offered: dict = {}
_hosts: dict = {}


def _alive(widget) -> bool:
    return widget is not None and shiboken6.isValid(widget)


def section(key: str):
    """The section *key* a Gmsh case offers now, or ``None``."""
    entry = _offered.get(key)
    if entry is None:
        return None
    if not _alive(entry[0]):
        _offered.pop(key, None)
        return None
    return entry[0]


def owner(key: str):
    """The page that built the section *key*, or ``None``."""
    entry = _offered.get(key)
    if entry is None or not _alive(entry[1]):
        return None
    return entry[1]


def offer(key: str, widget, page) -> None:
    """*page* built *widget* for the place *key*."""
    _offered[key] = (widget, page)
    page.destroyed.connect(lambda *_a, w=widget: withdraw(key, w))
    attach = _hosts.get(key)
    if attach is not None:
        try:
            attach(widget)
        except RuntimeError:                       # the host is gone
            _hosts.pop(key, None)


def withdraw(key: str, widget) -> None:
    """The page that built *widget* is gone: the section goes with it."""
    entry = _offered.get(key)
    if entry is not None and entry[0] is widget:
        _offered.pop(key, None)
    if _alive(widget):
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()


def host(key: str, attach, place=None) -> None:
    """Show the section *key* with ``attach(widget)``, now or when offered."""
    _hosts[key] = attach
    if place is not None:
        place.destroyed.connect(lambda *_a, a=attach: unhost(key, a))
        # DP-7174 (manual lane G1). A place that is deleted takes its
        # children with it: a section offered by the next case while the old
        # Build solid window was still waiting to be deleted went with that
        # window, and the second case's Build solid had no builder. The
        # section goes back to its page before the place's children go
        # (``destroyed`` comes after them, so the deferred delete is caught).
        # The place is also deleted with an ancestor (the Build solid
        # window is a child of the Geometry page of its case).
        guard = _DeleteGuard(key, place)
        holder = place
        while holder is not None:
            holder.installEventFilter(guard)
            holder = holder.parent()
    widget = section(key)
    if widget is not None:
        attach(widget)


class _DeleteGuard(QObject):
    """Rescue the section before its place is deleted (DP-7174)."""

    def __init__(self, key: str, place):
        super().__init__(place)
        self._key = key
        self._place = place

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.DeferredDelete \
                and _alive(self._place):
            _rescue(self._key, self._place)
        return False


def _rescue(key: str, place) -> None:
    """Give the section *key* back to its page when *place* is deleted."""
    entry = _offered.get(key)
    if entry is None:
        return
    widget, page = entry
    if not (_alive(widget) and _alive(page)):
        return
    try:
        parent = widget.parentWidget()
        while parent is not None and parent is not page:
            if parent is place:
                widget.hide()
                widget.setParent(page)
                return
            parent = parent.parentWidget()
    except RuntimeError:
        pass


def unhost(key: str, attach=None) -> None:
    if attach is None or _hosts.get(key) is attach:
        _hosts.pop(key, None)


def lend(key: str, layout, index: int = -1):
    """Put the section *key* in *layout* for a window that opens and closes.

    Returns the widget, or ``None`` when no Gmsh case offers one. Give it
    back with :func:`take_back` before the window is deleted.
    """
    widget = section(key)
    if widget is None:
        return None
    if index < 0:
        layout.addWidget(widget)
    else:
        layout.insertWidget(index, widget)
    widget.setVisible(True)
    return widget


def take_back(key: str) -> None:
    """Return a lent section to the page that built it, out of sight."""
    widget, page = section(key), owner(key)
    if widget is None:
        return
    widget.hide()
    widget.setParent(page)


def reset() -> None:
    """Forget every section and host (tests)."""
    _offered.clear()
    _hosts.clear()
