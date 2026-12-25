"""DP-7758. The surface of an imported file that a geometry row stands for.

A row of the geometry list whose shape is an imported surface keeps the key of
its triangles in ``path``. ``geometry.items.create`` stored such a row with no
triangles, and the window could then not open the case. The triangles are taken
from the imported file the row names; a row that names none is refused.

A case saved before that may still hold a row without them. The window draws
it from the imported file, and leaves out one whose file is gone.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from .errors import ValidationFailedError

logger = logging.getLogger(__name__)

IMPORTED = 'triSurfaceMesh'
#: The stored fields that say which surface a row is.
NAMING = frozenset({'gType', 'shape', 'path', 'geometryId', 'patchUuid'})

_LOCK = threading.Lock()
#: The pieces of the file read last: the rows of one file are made one by one.
_LAST: dict = {}


def _text(value) -> str:
    return '' if value is None else str(getattr(value, 'value', value))


def is_imported_surface(row) -> bool:
    return (_text(row.get('gType')) == 'surface'
            and _text(row.get('shape')) == IMPORTED)


def _records(case_path) -> tuple[list, dict]:
    """The boundaries of the imported files, and where each file lies."""
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.patches.manifest import rows
    try:
        entries = GeometryArtifactStore(case_path).entries()
        return rows(entries), {
            _text(entry.get('geometry_id')): entry.get('artifact')
            for entry in entries}
    except (OSError, ValueError):
        return [], {}


def _pieces(artifact: Path, records: list) -> dict:
    """Boundary id -> triangles of one imported file."""
    from foammesh.core.geometry.patches.pieces import patch_pieces
    stat = artifact.stat()
    key = (str(artifact), stat.st_size, stat.st_mtime_ns,
           tuple(_text(row.get('patch_uuid')) for row in records))
    with _LOCK:
        if _LAST.get('key') != key:
            _LAST.clear()
            _LAST.update(key=key, pieces=patch_pieces(artifact, records))
        return _LAST['pieces']


def surface_of(case_path, row):
    """The triangles the imported file holds for *row*, or None."""
    geometry_id = _text(row.get('geometryId'))
    if case_path is None or not geometry_id:
        return None
    records, files = _records(case_path)
    records = [record for record in records
               if _text(record.get('geometry_id')) == geometry_id]
    patch = _text(row.get('patchUuid'))
    name = next((_text(record.get('name')) for record in records
                 if _text(record.get('patch_uuid')) == patch), '')
    if not name or not files.get(geometry_id):
        return None
    try:
        return _pieces(Path(files[geometry_id]), records).get(patch)
    except (OSError, ValueError, KeyError, RuntimeError):
        logger.warning('the surface %s could not be read', name, exc_info=True)
        return None


def _refuse(message: str, error: str, **details):
    raise ValidationFailedError(message, details={
        'collection': 'geometry.items', 'error': error, **details})


def give_surface(session, data, key: str) -> None:
    """Give the row *key* of the working copy *data* its triangles.

    Refused with a reason when the row names no surface of an imported file,
    or one that has a row already. Nothing is done for a row that is not an
    imported surface, or that has its triangles.
    """
    table = data.data()['geometry']
    row = table[str(key)]
    if not is_imported_surface(row):
        return
    name = _text(row.get('name'))
    path = _text(row.get('path'))
    if path:
        try:
            held = data.geometryPolyData(path)
        except KeyError:
            held = None
        if held is None:
            _refuse(f'The surface "{name}" was not saved: the case holds no '
                    f'triangles "{path}".', 'surface_not_found', path=path)
        return
    records, _files = _records(session.case_path)
    geometry_id = _text(row.get('geometryId'))
    patch = _text(row.get('patchUuid'))
    found = [record for record in records
             if (not geometry_id
                 or _text(record.get('geometry_id')) == geometry_id)
             and (_text(record.get('patch_uuid')) == patch if patch
                  else _text(record.get('name')) == name)]
    if len(found) != 1:
        _refuse(
            f'The surface "{name}" was not saved: it is not a surface of an '
            f'imported file. Name one with geometry_id and patch_uuid, as '
            f'geometry.patches.list gives them.', 'surface_not_found',
            geometry_id=geometry_id or None, patch_uuid=patch or None)
    record = found[0]
    geometry_id = _text(record.get('geometry_id'))
    patch = _text(record.get('patch_uuid'))
    held = next((other for other, value in table.items()
                 if str(other) != str(key) and is_imported_surface(value)
                 and patch and _text(value.get('patchUuid')) == patch), None)
    if held is not None:
        _refuse(
            f'The surface "{_text(record.get("name"))}" is in the geometry '
            f'list already, as "{_text(table[held].get("name"))}". Change '
            f'that row instead.', 'surface_has_row', entity_id=str(held),
            patch_uuid=patch)
    base = f'geometry/{key}'
    data.setValue(f'{base}/geometryId', geometry_id)
    data.setValue(f'{base}/patchUuid', patch)
    piece = surface_of(session.case_path, table[str(key)])
    if piece is None:
        _refuse(
            f'The surface "{name}" was not saved: the imported file holds no '
            f'triangles for it.', 'surface_not_found',
            geometry_id=geometry_id, patch_uuid=patch)
    data.setValue(f'{base}/path', data.addGeometryPolyData(piece))


__all__ = ['NAMING', 'give_surface', 'is_imported_surface', 'surface_of']
