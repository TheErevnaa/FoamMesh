"""Plan 58: the extents *Fit to geometry* offers, from the prepared geometry.

A size pattern or the base grid's fine zone is placed on something: the body,
one of its solids, or one boundary. The whole model is not always the body --
an imported fluid volume carries its outer walls with it -- so each prepared
solid and boundary is offered beside it, and the boundary selected in the
viewport can be used.
"""
from __future__ import annotations

from typing import Mapping

from .interface_contact import (
    _groups, face_triangles, group_manifest_of, prepared_in_full)

#: The whole geometry. The Outer domain is not a source, so it is never in it.
WHOLE = 'model'


def scopes(prepared) -> list:
    """``[{'token', 'name', 'kind'}]``: the model, the solids, the boundaries.

    Cheap: names only, nothing is measured.
    """
    whole = prepared_in_full(prepared)
    if whole is None:
        return []
    found = [{'token': WHOLE, 'name': 'Whole geometry', 'kind': 'model'}]
    manifest = group_manifest_of(whole)
    regions = [row for row in manifest.get('regions') or ()
               if isinstance(row, Mapping) and row.get('region_uuid')]
    if len(regions) > 1:
        found.extend({'token': str(row['region_uuid']),
                      'name': str(row.get('display_name')
                                  or row.get('solver_name') or 'solid'),
                      'kind': 'solid'} for row in regions)
    found.extend({'token': token,
                  'name': str(group.get('display_name')
                              or group.get('solver_name') or 'boundary'),
                  'kind': 'boundary'}
                 for token, group in _groups(manifest).items())
    return found


def _union(boxes) -> tuple | None:
    boxes = [tuple(float(value) for value in box) for box in boxes
             if box is not None and len(box) == 6]
    if not boxes:
        return None
    return tuple((min if index % 2 == 0 else max)(box[index] for box in boxes)
                 for index in range(6))


def extent(prepared, token: str = WHOLE) -> tuple | None:
    """``(xmin, xmax, ymin, ymax, zmin, zmax)`` of *token*, or ``None``."""
    whole = prepared_in_full(prepared)
    if whole is None:
        return None
    token = str(token or WHOLE)
    if token == WHOLE:
        sources = (whole.get('manifest') or {}).get('sources') or ()
        return _union(row.get('bbox') for row in sources
                      if isinstance(row, Mapping))
    manifest = group_manifest_of(whole)
    for row in manifest.get('regions') or ():
        if isinstance(row, Mapping) and str(row.get('region_uuid')) == token:
            return _union(_boundary(whole, patch) for patch in
                          row.get('boundary_patch_uuids') or ())
    return _boundary(whole, token)


def _boundary(whole, token) -> tuple | None:
    triangles, _reason = face_triangles(whole, str(token))
    if triangles is None or not len(triangles):
        return None
    low = triangles.reshape(-1, 3).min(axis=0)
    high = triangles.reshape(-1, 3).max(axis=0)
    return tuple(float(value) for pair in zip(low, high) for value in pair)
