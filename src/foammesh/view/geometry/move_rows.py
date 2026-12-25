#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Moving geometry rows from an edit dialog, with the one question it asks.

``geometry.transform`` moves the rows it is given and refuses a body that is
joined to another (DP-6998), because pulling one of them away would tear the
surface they share. What can be moved is the whole model, so that is offered
there and then: the window has no other door to it.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from widgets.async_message_box import AsyncMessageBox

from foammesh.app import app
from foammesh.core import display_unit
from foammesh.core.facade.errors import FacadeError, ValidationFailedError
from foammesh.support.tasks import spawn


class CancelStopsTheWork:
    """An edit dialog whose Cancel, Escape and close button stop its OK.

    DP-8264. Moving a million triangles takes a minute, and the dialog is
    modal: the Cancel of the status bar lies behind it. Its own Cancel closed
    it and the geometry was moved all the same.
    """

    #: The OK is at work, and it is to be stopped.
    _atWork = False
    stopAsked = False
    _stopping = None

    def reject(self):
        if not self._atWork:
            super().reject()
        elif not self.stopAsked:
            self.stopAsked = True
            self._ui.cancel.setEnabled(False)
            self._stopping = spawn(self._stopTheWork())

    async def _stopTheWork(self):
        # Again and again: a press can come before there is work to stop.
        while self._atWork:
            await app.facadeClient.cancel_active_jobs()
            await asyncio.sleep(0.2)

    @asynccontextmanager
    async def workOfOk(self):
        """Around all that OK writes; gives where the history stood before.

        When the person stopped it, what was written already is undone and
        the dialog closes: :attr:`stopAsked` says so to what comes after.
        """
        mark = app.facadeClient.history_mark()
        self._atWork, self.stopAsked = True, False
        try:
            try:
                yield mark
            except FacadeError:
                if not self.stopAsked:
                    raise
        finally:
            self._atWork = False
            self._ui.cancel.setEnabled(True)
        if self.stopAsked:
            await self._stopping            # or it would stop the undo
            while (now := app.facadeClient.history_mark()) > mark:
                await app.facadeClient.run('history.undo')
                if app.facadeClient.history_mark() >= now:
                    break
            super().reject()


async def move_rows(dialog, rows, operations) -> bool:
    """Move *rows*, or the whole model when they are joined to the rest.

    ``False`` when the user does not want the whole model moved; nothing has
    been written then. Any other refusal is raised as it is. What did not
    follow the move, or only in part, is said afterwards (DP-7545).
    """
    try:
        result = await app.facadeClient.run('geometry.transform', {
            'rows': list(rows), 'operations': operations})
    except ValidationFailedError as error:
        details = getattr(error, 'details', None) or {}
        if details.get('error') != 'body_is_joined':
            raise
        if getattr(dialog, 'stopAsked', False):
            return False
        if not await AsyncMessageBox().confirm(
                dialog, dialog.tr('Move the whole model?'),
                dialog.tr('{0}\n\nMove the whole model by these steps?')
                .format(details.get('reason') or error)):
            return False
        result = await app.facadeClient.run('geometry.transform', {
            'whole_model': True, 'operations': operations})
    notes = getattr(result, 'warnings', None) or ()
    if notes:
        await _sayMoved(dialog, notes)
    return True


async def _sayMoved(dialog, notes) -> None:
    """Say what did not follow the move, where it can be read (DP-7955).

    The box belonged to the edit dialog, whose OK was still at work: it closed
    with the dialog some seconds later, read or not, and was said nowhere
    else. It opens over the window when the dialog closes, and the Console and
    Notifications keep it.
    """
    title, text = dialog.tr('The geometry was moved'), '\n\n'.join(notes)
    window = getattr(app, 'window', None)
    console = getattr(window, 'consoleView', None)
    if console is not None:
        console.append(display_unit.in_text(f'{title}: ' + ' '.join(notes)))
    bar = getattr(window, 'statusBar', None)
    if callable(bar):
        bar().showMessage(f'{title}: ' + ' '.join(notes), 10000)

    async def say(parent) -> None:
        await AsyncMessageBox().information(parent, title, text)
    closed = getattr(dialog, 'finished', None)
    if closed is None:
        await say(dialog)
        return
    owner = dialog.parentWidget()
    closed.connect(lambda *_: spawn(
        say(owner.window() if owner is not None else window)))
