#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Rows of the geometry tree that are made and removed together.

DP-7278, DP-7285. The window made a shape with its surfaces and removed a
volume with them; a command handled the one row it was given, so the two left
different cases behind. The rules are kept here, on an editable working copy,
and both call them.
"""
from __future__ import annotations

from foammesh.db.configurations_schema import CFDType, GeometryType, Shape

GEOMETRY = 'geometry'

VOLUME_SURFACE_REFUSAL = 'Surfaces contained in a volume cannot be deleted.'


class VolumeSurfaceError(ValueError):
    """One surface of a volume was to be removed on its own."""

    def __init__(self, surface: str, volume: str):
        super().__init__(VOLUME_SURFACE_REFUSAL)
        self.surface = surface
        self.volume = volume


def _parent(row) -> str:
    return str(row.value('volume') or '')


def _is_volume(row) -> bool:
    kind = row.value('gType')
    return getattr(kind, 'value', kind) == GeometryType.VOLUME.value


def _remove_surface(data, key: str, row) -> None:
    data.removeGeometryPolyData(row.value('path'))
    data.removeElement(GEOMETRY, key)


def _shared_faces(data, rows: dict, volumes: list) -> dict:
    """``{surface: the volume that stays}`` of the faces that a volume of
    *volumes* shares with one that is not removed."""
    from foammesh.db import surface_intent as model

    gone, found = set(volumes), {}
    for relation in (data.data().get('surfaceRelations') or {}).values():
        if (str(relation.get('kind')) not in (model.CONFORMAL,
                                              model.NON_CONFORMAL)
                or str(relation.get('sharedSurface')).lower() != 'true'):
            continue
        sides = [model.region_key(relation.get(side))
                 for side in ('ownerRegion', 'neighbourRegion')]
        stays = [key for key in sides if key in rows and key not in gone]
        face = str(relation.get('ownerSurface'))
        if len(stays) == 1 and gone & set(sides) and face in rows:
            found[face] = stays[0]
    return found


def _let_go(data, shared: dict) -> list[str]:
    """DP-8858. The faces *shared* bound the one volume that is left: they
    are listed under it, as external boundaries. Their names."""
    from foammesh.db import surface_authoring as authoring
    from foammesh.db.surface_intent import EXTERNAL

    for face, volume in shared.items():
        if _parent(data.getElement(GEOMETRY, face)) != volume:
            data.setValue(f'{GEOMETRY}/{face}/volume', int(volume))
    if shared:
        authoring.write_plan(data, authoring.plan_edit(
            data.data(), list(shared), authoring.SurfaceEdit(role=EXTERNAL)))
    return [str(data.getElement(GEOMETRY, face).value('name'))
            for face in shared]


def freed_note(names) -> str:
    """What is said of the faces :func:`remove_geometry` freed."""
    return ('{0}: an external boundary now, because the body on its other '
            'side was deleted.').format(', '.join(names))


def refuse_volume_surface(data, ids) -> None:
    """Raise :class:`VolumeSurfaceError` where one of *ids* is a surface of a
    volume that is not among them."""
    rows = {str(key): row for key, row in data.getElements(GEOMETRY).items()}
    wanted = [str(key) for key in ids]
    for key in wanted:
        parent = _parent(rows[key])
        if parent in rows and parent not in wanted:
            raise VolumeSurfaceError(key, parent)


def remove_geometry(data, ids, freed: list | None = None) -> list[str]:
    """Remove rows *ids* from *data*; a volume takes its surfaces with it.

    Returns every id removed, surfaces before volumes. A surface of a volume
    that stays raises :class:`VolumeSurfaceError` and nothing is removed.

    With a list for *freed*, a face that a removed volume shared with one that
    stays is kept, for that one, and its name is put in the list (DP-8858).
    """
    rows = {str(key): row for key, row in data.getElements(GEOMETRY).items()}
    wanted = [str(key) for key in ids]
    volumes = [key for key in wanted if _is_volume(rows[key])]
    refuse_volume_surface(data, wanted)
    if freed is not None:
        shared = _shared_faces(data, rows, volumes)
        freed += _let_go(data, {face: volume for face, volume
                                in shared.items() if face not in wanted})
        rows = {str(key): row
                for key, row in data.getElements(GEOMETRY).items()}
    surfaces = [key for key, row in rows.items() if key not in volumes
                and (key in wanted or _parent(row) in volumes)]
    for key in surfaces:
        _remove_surface(data, key, rows[key])
    for key in volumes:
        data.removeElement(GEOMETRY, key)
    return surfaces + volumes


def add_primitive_surfaces(data, volume_id, name: str, shape) -> list[str]:
    """Give the shape *volume_id* the surfaces that bound it.

    Six named sides for a ``hex6``, one surface for every other shape.
    Returns their ids.
    """
    shape = getattr(shape, 'value', shape)
    if shape == Shape.HEX6.value:
        wanted = [(side, f'{name}_{side}') for side in Shape.PLATES.value]
    else:
        wanted = [(shape, f'{name}_surface')]
    keys = []
    for side, surface_name in wanted:
        row = data.newElement(GEOMETRY)
        row.setValue('gType', GeometryType.SURFACE.value)
        row.setValue('volume', volume_id)
        row.setValue('name', data.getUniqueValue(GEOMETRY, 'name',
                                                 surface_name))
        row.setValue('shape', side)
        row.setValue('cfdType', CFDType.BOUNDARY.value)
        keys.append(str(data.addElement(GEOMETRY, row)))
    return keys


def settle_orphan_surfaces(data) -> tuple[list[str], list[str]]:
    """Put right the surfaces whose volume is no longer in the case.

    An imported surface holds its own shape, so it stays, on its own. A side
    of a box, a cylinder or a sphere is drawn and meshed from its volume; with
    the volume gone nothing is left of it, and it goes. Returns the names
    kept and the names removed.
    """
    rows = {str(key): row for key, row in data.getElements(GEOMETRY).items()}
    kept, removed = [], []
    for key, row in rows.items():
        parent = _parent(row)
        if not parent or parent in rows:
            continue
        name = str(row.value('name'))
        shape = row.value('shape')
        if getattr(shape, 'value', shape) == Shape.TRI_SURFACE_MESH.value:
            data.setValue(f'{GEOMETRY}/{key}/volume', None)
            kept.append(name)
        else:
            _remove_surface(data, key, row)
            removed.append(name)
    return kept, removed
