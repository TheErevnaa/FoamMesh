#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DP-6972. A Windows logoff, shutdown or restart is an orderly end, not a crash.

MEASURED (DP-2640 investigation): a logoff with FoamMesh open left
``session-<pid>.json`` behind, because Windows ends the process once its
windows have answered ``WM_ENDSESSION`` and ``atexit`` never runs. The next
start found the record of a dead process and showed "FoamMesh closed
unexpectedly during <last operation>".

How Qt 6 delivers the two messages to a PySide6 application on Windows
(``qwindowscontext.cpp``): every message reaching a Qt window runs the
application's native event filters first, then

* ``WM_QUERYENDSESSION`` -- Qt blocks interaction on its session manager,
  emits ``QGuiApplication.commitDataRequest(manager)`` and answers "yes"
  unless a slot called ``manager.cancel()``;
* ``WM_ENDSESSION`` with ``wParam`` TRUE -- Qt emits ``aboutToQuit`` once and
  calls ``quit()``; Windows ends the process soon after, whatever the loop is
  doing. ``wParam`` FALSE means another program cancelled the logoff.

So the two are handled here:

* the query (``commitDataRequest``, and the native filter for the reason in
  ``lParam``) marks the session record "Windows session ending", writes it in
  ``lifecycle.log`` and flushes every open autosave journal (each waited for
  at most :data:`FLUSH_SECONDS`). It never cancels and never asks.
* ``WM_ENDSESSION`` TRUE (the native filter) closes the record as an orderly
  end -- "Windows session ended" in ``lifecycle.log``, the record removed,
  the crash helper told it is a clean exit -- exactly what ``atexit`` would
  have done. ``WM_ENDSESSION`` FALSE clears the mark.

Unsaved changes. Closing the window asks Save / Discard / Cancel; at a
session end there is no one to ask and asking would block the logoff. So
nothing is saved to the case and nothing is discarded: every change is
already in the case's autosave journal (Plan 35 CR9), flushed here, and the
next open offers to restore it, as after a crash.
"""
from __future__ import annotations

import logging
import sys

from foammesh.support import lifecycle

logger = logging.getLogger(__name__)

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
ENDSESSION_CLOSEAPP = 0x00000001
ENDSESSION_CRITICAL = 0x40000000
ENDSESSION_LOGOFF = 0x80000000

#: How long one autosave journal may take to reach the disk at a session end.
FLUSH_SECONDS = 1.0

_installed: dict = {}


def describe(l_param: int) -> str:
    """The reason Windows gives in ``lParam``, in words."""
    l_param = int(l_param) & 0xFFFFFFFF
    if l_param & ENDSESSION_CLOSEAPP:
        reason = 'an installer or update asked programs to close'
    elif l_param & ENDSESSION_LOGOFF:
        reason = 'logoff'
    else:
        reason = 'shutdown or restart'
    if l_param & ENDSESSION_CRITICAL:
        reason += ', forced'
    return reason


def _flush_autosaves() -> None:
    try:
        from foammesh.core.project import journal
    except Exception:                                      # noqa: BLE001
        return
    for autosave in list(getattr(journal, '_LIVE', ())):
        typed = getattr(autosave, 'typed', None)
        try:
            if typed is not None and typed.source is not None:
                typed.source()              # DP-7949: what the pages hold
        except Exception:                                  # noqa: BLE001
            logger.debug('typed values were not kept at the session end',
                         exc_info=True)
        try:
            autosave.flush(timeout=FLUSH_SECONDS)
        except Exception:                                  # noqa: BLE001
            logger.debug('an autosave did not flush at the session end',
                         exc_info=True)


def on_query(reason: str = 'logoff, shutdown or restart') -> None:
    """Windows asked whether the session may end. It may; nothing is asked."""
    if lifecycle.session_ending(reason):
        _flush_autosaves()


def on_end(ending: bool, reason: str = 'logoff, shutdown or restart') -> None:
    """``WM_ENDSESSION``: the session ends now (``ending``) or was cancelled."""
    if not ending:
        lifecycle.session_end_cancelled()
        return
    lifecycle.session_ended(reason)
    try:
        from foammesh.support import crash_helper
        crash_helper.stop()
    except Exception:                                      # noqa: BLE001
        pass


def commit_data_requested(manager=None) -> None:
    """``QGuiApplication.commitDataRequest``: never cancels, never asks."""
    on_query(_installed.get('reason') or 'logoff, shutdown or restart')


def handle_message(message: int, w_param: int, l_param: int) -> None:
    """The native filter's work for one Windows message."""
    if message == WM_QUERYENDSESSION:
        _installed['reason'] = describe(l_param)
        on_query(_installed['reason'])
    elif message == WM_ENDSESSION:
        on_end(bool(w_param), describe(l_param))


def _filter_class():
    from PySide6.QtCore import QAbstractNativeEventFilter

    class SessionEndFilter(QAbstractNativeEventFilter):
        """Reads ``WM_QUERYENDSESSION`` and ``WM_ENDSESSION``; consumes none."""

        def nativeEventFilter(self, event_type, message):
            try:
                if bytes(event_type) == b'windows_generic_MSG':
                    from ctypes import wintypes
                    msg = wintypes.MSG.from_address(int(message))
                    if msg.message in (WM_QUERYENDSESSION, WM_ENDSESSION):
                        handle_message(msg.message, msg.wParam or 0,
                                       msg.lParam or 0)
            except Exception:                              # noqa: BLE001
                logger.debug('session-end filter failed', exc_info=True)
            return False, 0

    return SessionEndFilter


def install(application) -> None:
    """Handle the end of the Windows session for ``application`` (idempotent)."""
    if _installed.get('application') is application:
        return
    _installed['application'] = application
    signal = getattr(application, 'commitDataRequest', None)
    if signal is not None:          # a QCoreApplication has no session manager
        signal.connect(commit_data_requested)
    if sys.platform == 'win32' and hasattr(application, 'installNativeEventFilter'):
        event_filter = _filter_class()()
        application.installNativeEventFilter(event_filter)
        _installed['filter'] = event_filter        # kept alive with the app


def uninstall() -> None:
    """Undo :func:`install` (tests)."""
    application = _installed.pop('application', None)
    event_filter = _installed.pop('filter', None)
    _installed.pop('reason', None)
    if application is None:
        return
    try:
        application.commitDataRequest.disconnect(commit_data_requested)
    except (RuntimeError, TypeError):
        pass
    if event_filter is not None:
        application.removeNativeEventFilter(event_filter)


__all__ = ['install', 'uninstall', 'handle_message', 'describe',
           'commit_data_requested', 'on_query', 'on_end',
           'WM_QUERYENDSESSION', 'WM_ENDSESSION', 'ENDSESSION_LOGOFF']
