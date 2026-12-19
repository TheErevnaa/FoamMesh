"""FoamMesh hosted by Erevnaa.AI in a tab (Erevnaa tab handover, 2026-12-19).

A desktop shell that hosts FoamMesh inside one of its tabs starts it with two
environment variables:

* ``EREVNAA_HOSTED`` -- set (to any non-empty value) while FoamMesh runs
  inside the tab;
* ``EREVNAA_HOST_RECT`` -- ``x,y,w,h``, the tab on screen in physical pixels
  (empty while the tab is not laid out yet).

While FoamMesh is hosted the shell owns the window's place: its title bar
shows only maximise/restore (the tab has its own close, and minimise means
nothing inside a tab), the window does not minimise, and it starts at normal
size without restoring -- or later saving -- the standalone window's
geometry. Without the variable nothing changes.

Read without Qt, so the splash can ask before the heavy imports.
"""
from __future__ import annotations

import os

HOSTED_ENV = 'EREVNAA_HOSTED'
HOST_RECT_ENV = 'EREVNAA_HOST_RECT'


def hosted_in_tab(environ=None) -> bool:
    """True while FoamMesh is hosted by Erevnaa.AI in a tab."""
    environ = os.environ if environ is None else environ
    try:
        return bool(str(environ.get(HOSTED_ENV) or '').strip())
    except Exception:                                       # noqa: BLE001
        return False


def host_rect(environ=None) -> tuple[int, int, int, int] | None:
    """The tab's ``(x, y, width, height)`` in physical screen pixels, or None
    when not hosted, not given or not readable."""
    environ = os.environ if environ is None else environ
    if not hosted_in_tab(environ):
        return None
    try:
        parts = [int(round(float(part)))
                 for part in str(environ.get(HOST_RECT_ENV) or '').split(',')]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        return None
    return parts[0], parts[1], parts[2], parts[3]


def host_rect_logical(environ=None, screens=None):
    """The tab as a ``QRect`` in Qt's logical pixels, or None.

    Qt keeps each screen's origin in physical pixels and divides the rest by
    the screen's device-pixel ratio, so the tab is converted on the screen that
    holds its centre. *screens* is for tests; by default the application's.
    """
    rect = host_rect(environ)
    if rect is None:
        return None
    from PySide6.QtCore import QRect
    if screens is None:
        from PySide6.QtGui import QGuiApplication
        screens = QGuiApplication.screens()
    x, y, width, height = rect
    cx, cy = x + width / 2.0, y + height / 2.0
    for screen in screens:
        area = screen.geometry()
        ratio = float(screen.devicePixelRatio() or 1.0)
        native_w = area.width() * ratio
        native_h = area.height() * ratio
        if (area.x() <= cx < area.x() + native_w
                and area.y() <= cy < area.y() + native_h):
            return QRect(int(round(area.x() + (x - area.x()) / ratio)),
                         int(round(area.y() + (y - area.y()) / ratio)),
                         max(1, int(round(width / ratio))),
                         max(1, int(round(height / ratio))))
    return None
