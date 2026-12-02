"""The entry point for FoamMesh's own title bar (user decision 2026-12-02).

FoamMesh draws one 32 px row (icon, menu bar, window title, minimise /
maximise / close) in place of the native title bar and the separate menu row.
How the system is told about that row differs per platform:

* Windows: ``window_chrome_win.WindowsChrome`` keeps the native frame and
  answers ``WM_NCHITTEST`` and friends, so snap, the system menu and the
  resize borders stay the system's own.
* everything else (Linux on X11 and on Wayland, and macOS for now):
  ``window_chrome_generic.GenericChrome`` makes the window frameless and asks
  the system to move and resize it (``QWindow.startSystemMove`` and
  ``startSystemResize``).

``wanted()`` says whether to do any of it; ``install()`` picks the class and
never raises, because a window with the native title bar is a cosmetic loss
and a window that fails to open is not.
"""
from __future__ import annotations

import logging
import os
import sys

logger = logging.getLogger(__name__)

#: Set to 1, true or yes to keep the native title bar and the old two-row
#: layout (the escape hatch).
NATIVE_TITLE_BAR_ENV = 'FOAMMESH_NATIVE_TITLE_BAR'

#: Set to 1, true or yes to build the custom title bar even on Qt's offscreen
#: and minimal platforms, which have no window system to ask for anything.
#: The unit-test suite runs on ``offscreen`` (on 2026-12-02, 466 lines in
#: tests/unit do ``os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')``
#: for the whole process), so without this the
#: suite builds the main window with the native title bar and the old layout;
#: a test of the new row sets this variable itself.
FORCE_TITLE_BAR_ENV = 'FOAMMESH_FORCE_TITLE_BAR'

#: QPA platforms that have no window manager to talk to.
HEADLESS_PLATFORMS = frozenset({'offscreen', 'minimal'})

_TRUE = frozenset({'1', 'true', 'yes', 'on'})


def _flag(name: str) -> bool:
    return os.environ.get(name, '').strip().lower() in _TRUE


def _qpa_platform() -> str:
    """The Qt platform in use: the running application's if there is one,
    otherwise what ``QT_QPA_PLATFORM`` asks for (lower case, without the
    ``:option`` tail)."""
    name = ''
    try:
        from PySide6.QtGui import QGuiApplication
        if QGuiApplication.instance() is not None:
            name = QGuiApplication.platformName() or ''
    except Exception:                                   # noqa: BLE001
        name = ''
    if not name:
        name = os.environ.get('QT_QPA_PLATFORM', '')
    return name.split(':', 1)[0].strip().lower()


def wanted() -> bool:
    """True when FoamMesh should draw its own title bar.

    False when ``FOAMMESH_NATIVE_TITLE_BAR`` is 1/true/yes, and on the
    offscreen and minimal platforms unless ``FOAMMESH_FORCE_TITLE_BAR`` is
    1/true/yes.
    """
    if _flag(NATIVE_TITLE_BAR_ENV):
        return False
    if _qpa_platform() in HEADLESS_PLATFORMS and not _flag(FORCE_TITLE_BAR_ENV):
        return False
    return True


def chrome_class(platform: str | None = None, qpa: str | None = None):
    """The chrome class for ``platform`` (``sys.platform``) and ``qpa``.

    Windows gets ``WindowsChrome`` only on the ``windows`` QPA platform: the
    offscreen platform on Windows has no ``HWND`` to answer messages for, so a
    forced title bar there gets the generic chrome instead. The imports are
    lazy so that nothing off Windows ever imports ``ctypes.windll``.
    """
    platform = sys.platform if platform is None else platform
    qpa = _qpa_platform() if qpa is None else qpa
    if platform == 'win32' and qpa not in HEADLESS_PLATFORMS:
        from foammesh.view.theming.window_chrome_win import WindowsChrome
        return WindowsChrome
    from foammesh.view.theming.window_chrome_generic import GenericChrome
    return GenericChrome


def install(window, title_bar):
    """Fit ``window`` with the chrome for this platform and return it.

    Returns ``WindowsChrome`` on Windows, ``GenericChrome`` elsewhere, or
    ``None`` when anything fails (logged); the window then keeps the native
    title bar. Call it before the window is first shown: changing the window
    flags of a shown window recreates its native window.
    """
    try:
        return chrome_class()(window, title_bar)
    except Exception:                                   # noqa: BLE001
        logger.exception('Own title bar not installed; the native one stays')
        return None
