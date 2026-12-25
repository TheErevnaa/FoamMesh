"""DP-8937. The name of a file or folder that is about to be written.

``Path.resolve`` drops a dot or a space at the end of a name without a word,
so what was asked for is judged here first.
"""
from __future__ import annotations

from foammesh.core.facade.errors import ValidationFailedError
from foammesh.support.long_paths import ending_refused


def ending_sentence(path) -> str:
    """Why nothing is written to *path*, or '' when its names are fine."""
    refused = ending_refused(path)
    return (f'The name "{refused}" cannot end with a space or a dot. '
            'Nothing was written.') if refused else ''


def named_to_write(raw, field: str = 'path'):
    """*raw* as it came; refused when Windows cannot keep a name in it.

    None and an empty text pass: the route says itself what it needs.
    """
    said = ending_sentence(str(raw)) if raw else ''
    if said:
        raise ValidationFailedError(said, details={
            'error': 'name_ending', 'field': field, 'destination': str(raw)})
    return raw
