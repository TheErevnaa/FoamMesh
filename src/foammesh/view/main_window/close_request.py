"""DP-7399. A close request reaches a window that a dialog has taken.

Windows asks a window to close with ``WM_CLOSE``: a tab that closes, the
taskbar, a shut down. Qt drops that request, before ``closeEvent``, while a
modal dialog blocks the window. For a dialog that is no question (the Get
started box) the request dismisses it, and the window then closes as usual.
"""
from __future__ import annotations

import logging
import sys

from PySide6.QtCore import QAbstractNativeEventFilter, QCoreApplication

logger = logging.getLogger(__name__)

WM_CLOSE = 0x0010


class CloseRequestFilter(QAbstractNativeEventFilter):
    """Calls *dismiss* when Windows asks *window* to close.

    It sees every message of the application, so it is installed only while
    the dialog shows: made with the dialog, removed when that is finished.
    """

    def __init__(self, window, dismiss):
        super().__init__()
        self._window = window
        self._dismiss = dismiss
        if sys.platform == 'win32':
            QCoreApplication.instance().installNativeEventFilter(self)

    def remove(self, *_args) -> None:
        application = QCoreApplication.instance()
        if application is not None:
            application.removeNativeEventFilter(self)

    def nativeEventFilter(self, _event_type, message):       # noqa: N802
        try:
            from ctypes import wintypes
            asked = wintypes.MSG.from_address(int(message))
            if (asked.message == WM_CLOSE
                    and asked.hWnd == int(self._window.winId())):
                self._dismiss()
        except Exception:                                    # noqa: BLE001
            logger.debug('close request', exc_info=True)
        return False, 0                     # Qt handles it as ever
