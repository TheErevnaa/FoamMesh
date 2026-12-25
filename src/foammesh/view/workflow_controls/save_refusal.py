"""Why a page's edits were not saved, in words that name the field (DP-7251).

A refused value answers "patch did not satisfy field validation", and the
field it is about travels beside that sentence. File > Save and Close are
pressed with the field perhaps out of sight, so what they say names it as its
page does.
"""
from __future__ import annotations

from foammesh.support import field_complaint


def refusal_sentence(client, error) -> str:
    """The reason ``error`` gives, with the refused field's own name in it."""
    message = str(error).strip()
    details = getattr(error, 'details', None) or {}
    cause = getattr(error, '__cause__', None)
    field_id = (details.get('field_id') or details.get('field')
                or getattr(cause, 'name', None))
    if not field_id:
        return message
    title = _title(client, str(field_id))
    clause = str(getattr(cause, 'message', '') or '')
    if clause:
        return field_complaint.sentence(title, clause)
    return message if title in message else f'{title}: {message}'


def _title(client, field_id: str) -> str:
    try:
        title = getattr(client.descriptor(field_id), 'title', '')
    except Exception:                                        # noqa: BLE001
        title = ''
    return str(title or field_id.rsplit('.', 1)[-1])
