"""What a row of the geometry list is, and what a shape may be called.

DP-8855, DP-8856. The window has no control that makes an imported surface
into something else, and its shape dialog judges the name; an edit of a row
over the local API was taken as it came. An imported face made a "volume" was
written as a wall whatever type it had.
"""
from __future__ import annotations

from foammesh.core.geometry.patches.ops import RESERVED_NAMES

from .errors import ValidationFailedError
from .imported_surfaces import IMPORTED, _text, is_imported_surface

#: What says which surface a row is, and what each is called for a reader.
_IDENTITY = {
    'gType': 'kind', 'shape': 'shape', 'volume': 'body',
    'geometryId': 'file', 'patchUuid': 'surface of the file'}


def refuse_other_surface(data, key: str, normalized: dict) -> None:
    """Refuse to make the row *key* of an imported surface another thing.

    A file or a surface that an old row does not name yet may be named.
    """
    row = data.data()['geometry'][str(key)]
    if not is_imported_surface(row):
        return
    changed = [field for field in _IDENTITY if field in normalized
               and _text(normalized[field]) != _text(row.get(field))
               and (_text(row.get(field))
                    or field not in ('geometryId', 'patchUuid'))]
    if changed:
        raise ValidationFailedError(
            f"{_text(row.get('name'))!r} is a surface of an imported file: "
            f"its {', '.join(_IDENTITY[field] for field in changed)} cannot "
            'be changed.', details={
                'error': 'imported_surface', 'collection': 'geometry.items',
                'entity_id': str(key), 'fields': changed})


def _of_a_file(normalized: dict) -> bool:
    """Whether the new row is a body of an imported file, not a drawn shape."""
    return bool(_text(normalized.get('shape')) == IMPORTED
                and _text(normalized.get('geometryId')))


def judge_shape_name(data, key: str | None, normalized: dict) -> None:
    """Refuse the names the shape dialog refuses, for a volume.

    As there (DP-7985), the name a volume has is not judged again. DP-8941:
    nor is the space in the name a file gave to the body it holds. The import
    of the window keeps "Part 1 solid 1", so a new row of such a body may too.
    """
    if 'name' not in normalized:
        return
    rows = data.data()['geometry']
    row = rows.get(str(key)) if key is not None else None
    if _text(normalized.get('gType') or (row or {}).get('gType')) != 'volume':
        return
    name = _text(normalized['name'])
    if not name or row is not None and name == _text(row.get('name')):
        return                      # an empty name is refused where it is read
    if name in RESERVED_NAMES:
        reason = f'OpenFOAM keeps "{name}" for itself.'
    elif ' ' in name and not (row is None and _of_a_file(normalized)):
        reason = 'Geometry name cannot contain spaces.'
    elif any(_text(other.get('name')) == name for number, other
             in rows.items() if str(number) != str(key)):
        reason = f'Geometry "{name}" already exists.'
    else:
        return
    raise ValidationFailedError(reason, details={
        'error': 'geometry_name', 'collection': 'geometry.items',
        'field': 'name', 'name': name})


__all__ = ['judge_shape_name', 'refuse_other_surface']
