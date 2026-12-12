#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Moving geometry rows from an edit dialog, with the one question it asks.

``geometry.transform`` moves the rows it is given and refuses a body that is
joined to another (DP-6998), because pulling one of them away would tear the
surface they share. What can be moved is the whole model, so that is offered
there and then: the window has no other door to it.
"""
from __future__ import annotations

from widgets.async_message_box import AsyncMessageBox

from foammesh.app import app
from foammesh.core.facade.errors import ValidationFailedError


async def move_rows(dialog, rows, operations) -> bool:
    """Move *rows*, or the whole model when they are joined to the rest.

    ``False`` when the user does not want the whole model moved; nothing has
    been written then. Any other refusal is raised as it is.
    """
    try:
        await app.facadeClient.run('geometry.transform', {
            'rows': list(rows), 'operations': operations})
    except ValidationFailedError as error:
        details = getattr(error, 'details', None) or {}
        if details.get('error') != 'body_is_joined':
            raise
        if not await AsyncMessageBox().confirm(
                dialog, dialog.tr('Move the whole model?'),
                dialog.tr('{0}\n\nMove the whole model by these steps?')
                .format(details.get('reason') or error)):
            return False
        await app.facadeClient.run('geometry.transform', {
            'whole_model': True, 'operations': operations})
    return True
