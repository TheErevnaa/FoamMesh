#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Bring the geometry rows of one file in line with its patch records.

DP-7410. A boundary lives in two stores: the patch records of the geometry
file and a row of the project. Every edit of the records used to delete all
the rows of the file and make new ones from the first row, so merging two
walls made the inlet beside them a wall.

The rule here is that a row follows its surface:

* a row whose patch is still in the records stays the row it is. Only its
  name changes, and only when the name in the records changed (its triangles
  too, when the operation wrote the file again);
* a row whose patch is gone hands what a person set on it to the patches made
  from it: one patch made of several takes what they agree on, and where they
  do not agree what the first of them that a person set says -- which is
  reported, never silent; each piece of a split takes all of it;
* what names a patch by its identity (relations, interface and periodic
  pairs, the Gmsh size rows, size fields and curve controls) goes with it;
* a patch that comes back (an earlier revision restored) has what it had when
  it left, unless a person has set something else on it meanwhile (DP-7894).
  Where nobody ever said what it is, it takes the type and the groups of the
  surface it is a piece of (DP-7963).

Works on an editable working copy; the caller commits.
"""
from __future__ import annotations

import copy
from typing import Mapping

from foammesh.core.geometry.patches.pieces import piece_key
from foammesh.db import surface_intent as model

GEOMETRY = 'geometry'

#: What the surface is for. The fields only make sense together, so they are
#: taken from one row, never mixed from two.
MEANING = ('surfaceRole', 'boundaryCategory', 'meshPatchType', 'intentOrigin',
           'cfdType', 'nonConformal', 'interRegion', 'jumpKind',
           'couplingForm')
GROUPS = ('castellationGroup', 'layerGroup', 'slaveLayerGroup')
#: What belongs to the row itself and is written anew on a new row.
_OWN = ('name', 'geometryId', 'patchUuid', 'path', 'intentState',
        'intentIssue')
#: The Gmsh rows of one surface: where they are and the field that names it.
_SURFACE_CONTROLS = (('gmsh/surfaceSizes', 'surfaceRef'),
                     ('gmsh/sizeFields', 'scopeToken'),
                     ('gmsh/curveControls', 'scopeToken'))
_PAIRS = ('interfacePairs', 'gmsh/periodicPairs')
#: Where the group each field names is.
_GROUP_ROWS = {'castellationGroup': 'castellation/refinementSurfaces',
               'layerGroup': 'addLayers/layers',
               'slaveLayerGroup': 'addLayers/layers'}

_SETTING = {'meaning': 'type', 'castellationGroup': 'refinement group',
            'layerGroup': 'layer group',
            'slaveLayerGroup': 'layer group of the second side'}


class NameTaken(ValueError):
    """The name typed for a boundary is another surface's."""

    def __init__(self, name: str, keys: list):
        super().__init__(f'another surface is already called {name!r}')
        self.name = name
        self.keys = keys


class PieceMissing(ValueError):
    """The file does not hold a boundary its records name."""

    def __init__(self, names: list):
        super().__init__('the geometry file does not hold every boundary its '
                         'records name')
        self.names = names


def _text(value) -> str:
    return model._text(value)


def _uuid(row: Mapping) -> str:
    return _text(row.get('patch_uuid'))


def _references(row: Mapping, field: str) -> list[str]:
    return [str(value) for ref in row.get('source_refs') or ()
            for value in (ref or {}).get(field) or ()]


def _covers(row: Mapping) -> set[str]:
    return {str(value) for value in row.get('members') or () if value} \
        | {_uuid(row)}


def _stands_for(table: Mapping, owned: list, was: list) -> dict:
    """``{row key: patch uuid}`` for the rows of one file.

    The uuid a row is stamped with first. A row without one is matched by its
    name, and by its place only where the two lists are equally long.
    """
    found, free = {}, []
    for key in owned:
        token = _text(table[key].get('patchUuid'))
        if token:
            found[key] = token
        else:
            free.append(key)
    left = [row for row in was
            if _uuid(row) and _uuid(row) not in set(found.values())]
    for key in list(free):
        name = _text(table[key].get('name'))
        row = next((item for item in left if _text(item.get('name')) == name),
                   None)
        if row is not None:
            found[key] = _uuid(row)
            left.remove(row)
            free.remove(key)
    if len(free) == len(left):
        for key, row in zip(free, left):
            found[key] = _uuid(row)
    return found


def _parents(row: Mapping, gone: Mapping, kept: Mapping,
             alone: bool = False) -> list[str]:
    """The rows (their keys, in the order of the records) *row* was made of.

    *gone* and *kept* are ``{key: patch record}`` of the rows that leave and
    of those that stay; *alone* says that *row* is all the file holds now.
    """
    covers = _covers(row)
    origin = set(_references(row, 'split_from'))
    found = [key for key, old in gone.items()
             if covers & _covers(old) or origin & _covers(old)
             or covers & set(_references(old, 'split_from'))]
    if found:
        return found
    if _references(row, 'beside'):
        return []
    # One surface was cut, or all became one, and the file never said which
    # piece is whose.
    return list(gone) if (len(gone) == 1 or alone) and not kept else []


def _set_by_person(row: Mapping) -> int:
    origin = _text(row.get('intentOrigin'))
    return {model.AUTHORED: 0, model.IMPORTED: 1}.get(origin, 2)


def _stated(row: Mapping) -> bool:
    """Whether a person, or the file, said what the surface is."""
    return _text(row.get('intentOrigin')) in model.STATED_ORIGINS


def _meaning(row: Mapping) -> tuple:
    return tuple(_text(row.get(field)) for field in MEANING
                 if field != 'intentOrigin')


def _inherit(rows: list) -> tuple[dict, list]:
    """What a surface made of *rows* is, and what they did not agree on.

    ``(fields, [(setting, name of the row it was taken from)])``.
    """
    fields = {field: copy.deepcopy(value) for field, value in rows[0].items()
              if field not in _OWN}
    told = []
    chosen = min(rows, key=_set_by_person)      # the first of the best
    for field in MEANING:
        if field in chosen:
            fields[field] = copy.deepcopy(chosen[field])
    if len({_meaning(row) for row in rows}) > 1:
        told.append(('meaning', _text(chosen.get('name'))))
    for field in GROUPS:
        holding = [row for row in rows if _text(row.get(field))]
        source = holding[0] if holding else rows[0]
        fields[field] = source.get(field)
        if len({_text(row.get(field)) for row in rows}) > 1:
            told.append((field, _text(source.get('name'))))
    return fields, told


def _plain(value):
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    value = getattr(value, 'value', value)
    return value if isinstance(
        value, (str, int, float, bool, type(None))) else str(value)


def _signature(row: Mapping) -> list[str]:
    """What a person sets on a surface, to tell whether it was set again."""
    return [*_meaning(row), *(_text(row.get(field)) for field in GROUPS)]


def _untouched(left: Mapping, token: str, heir: str, now: list,
               seen: frozenset = frozenset()) -> bool:
    """Whether *heir* still has what the surface *token* gave it, straight or
    through surfaces between them that have left too."""
    gave = (left.get(token) or {}).get('gave') or {}
    if heir in gave:
        return gave[heir] == now
    return any(
        middle not in seen and middle in left
        and _signature(left[middle]['fields']) == signature
        and _untouched(left, middle, heir, now, seen | {token})
        for middle, signature in gave.items())


def _back_again(data, left: Mapping, token: str, parents: Mapping) -> dict:
    """DP-7894. What the patch *token* had when it left, or ``{}``.

    A filled hole that an earlier revision does not have came back as a plain
    wall: its row had gone, and nothing it could take its settings from was
    there. *parents* is ``{patch uuid: row}`` of what it is made from now: one
    that was set since says what the patch is instead.
    """
    if token not in left or not all(
            _untouched(left, token, parent, _signature(row))
            for parent, row in parents.items()):
        return {}
    fields = copy.deepcopy(dict(left[token]['fields']))
    document = data.data()
    for field, path in _GROUP_ROWS.items():     # deleted meanwhile
        table = document
        for part in path.split('/'):
            table = (table or {}).get(part) or {}
        if _text(fields.get(field)) and _text(fields[field]) not in {
                str(key) for key in table}:
            fields[field] = None
    if _text(fields.get('volume')) not in {
            str(key) for key in document[GEOMETRY]}:
        fields.pop('volume', None)
    if parents and not _stated(fields):
        # DP-7963. An inlet that was split had one piece that was a wall: the
        # default it had before the merge, which nobody had chosen.
        given, _told = _inherit(list(parents.values()))
        if _stated(given):
            for field in MEANING:
                fields[field] = given.get(field)
        for field in GROUPS:
            if not _text(fields.get(field)):
                fields[field] = given.get(field)
    return fields


def _beside(row: Mapping, table: Mapping, found: Mapping) -> dict:
    """What a surface an operation made (a filled hole) starts with.

    A wall of the same volume, in the refinement and layer group of the
    surfaces around it where those agree.
    """
    wanted = set(_references(row, 'beside'))
    rows = [table[key] for key, token in found.items() if token in wanted] \
        or [table[key] for key in found]
    fields = {}
    if rows:
        fields['volume'] = rows[0].get('volume')
        for field in ('castellationGroup', 'layerGroup'):
            values = {_text(item.get(field)) for item in rows
                      if _text(item.get('boundaryCategory')) in ('', 'wall')}
            if len(values) == 1 and values != {''}:
                fields[field] = values.pop()
    return fields


def _new_row(data, fields: Mapping, *, name: str, geometry_id: str,
             patch_uuid: str, polydata) -> str:
    from foammesh.db.configurations_schema import (
        CFDType, GeometryType, Shape)

    element = data.newElement(GEOMETRY)

    def write(values, prefix=''):
        for field, value in values.items():
            if isinstance(value, Mapping):
                write(value, f'{prefix}{field}/')
            elif value is not None:
                element.setValue(f'{prefix}{field}', value)

    write({'shape': Shape.TRI_SURFACE_MESH.value,
           'cfdType': CFDType.BOUNDARY.value,
           **{key: value for key, value in fields.items() if key != 'gType'}})
    element.setValue('gType', GeometryType.SURFACE.value)
    element.setValue('geometryId', geometry_id)
    if patch_uuid:
        element.setValue('patchUuid', patch_uuid)
    element.setValue('name', name)
    element.setValue('path', data.addGeometryPolyData(polydata))
    return str(data.addElement(GEOMETRY, element))


def settle(data, geometry_id: str, was: list, now: list, owned: list,
           pieces: Mapping, *, refresh: bool = False, typed=(),
           left: dict | None = None) -> dict:
    """Bring the rows *owned* of one file from the records *was* to *now*.

    *pieces* is ``{patch uuid: triangles}`` of the file as it is now. *refresh*
    gives the rows that stay their triangles again (the operation wrote the
    file). *typed* are the names a person typed in this operation: one of
    them that another surface has is refused (:class:`NameTaken`); a name
    that only comes back takes a number. *left* is what the surfaces that
    left this file had (``{patch uuid: {name, fields, gave}}``); it is
    brought up to date here.
    """
    left = {} if left is None else left
    table = data.data()[GEOMETRY]
    owned = [str(key) for key in owned]
    old = {_uuid(row): row for row in was}
    new = {_uuid(row): row for row in now}
    found = _stands_for(table, owned, was)
    kept = {key: new[token] for key, token in found.items() if token in new}
    order = {_uuid(row): index for index, row in enumerate(was)}
    leaving = sorted((key for key in owned if key not in kept),
                     key=lambda key: (order.get(found.get(key), len(order)),
                                      owned.index(key)))
    held = {key: copy.deepcopy(table[key]) for key in owned}
    gone = {key: old.get(found.get(key)) or {
        'patch_uuid': found.get(key), 'name': held[key].get('name')}
        for key in leaving}
    standing = set(found.values())
    fresh = [row for row in now if _uuid(row) not in standing
             and _uuid(row) not in old]
    missing = [_text(row.get('name')) for row in fresh
               if piece_key(row) not in pieces]
    if missing:
        raise PieceMissing(missing)

    # The names first: every refusal comes before anything is written.
    renamed = {}
    for key, row in kept.items():
        name = _text(row.get('name'))
        before = old.get(found[key])
        if name != _text(held[key].get('name')) and (
                before is None or _text(before.get('name')) != name):
            renamed[key] = name
    settled = {_text(row.get('name')): str(key) for key, row in table.items()
               if str(key) not in leaving and str(key) not in renamed}

    def name_for(name: str, key=None) -> str:
        if name in settled:
            if name in typed:
                raise NameTaken(name, [settled[name]])
            stem, number = name, 1
            while name in settled:
                name = f'{stem}{number}'
                number += 1
        settled[name] = str(key or '')
        return name

    renamed = {key: name_for(name, key) for key, name in renamed.items()}
    names = [name_for(_text(row.get('name'))) for row in fresh]

    for key in leaving:
        if held[key].get('path'):
            data.removeGeometryPolyData(held[key]['path'])
        data.removeElement(GEOMETRY, key)
    for key, row in kept.items():
        base = f'{GEOMETRY}/{key}'
        if not _text(held[key].get('patchUuid')) and _uuid(row):
            data.setValue(f'{base}/patchUuid', _uuid(row))
        if not _text(held[key].get('geometryId')):
            data.setValue(f'{base}/geometryId', geometry_id)
        if key in renamed:
            data.setValue(f'{base}/name', renamed[key], 'name')
        piece = pieces.get(piece_key(row))
        if refresh and piece is not None:
            if held[key].get('path'):
                data.removeGeometryPolyData(held[key]['path'])
            data.setValue(f'{base}/path', data.addGeometryPolyData(piece))

    added, differed, again = [], [], []
    heirs: dict[str, list] = {}
    own = set()             # the pieces that are again what they were
    for row, name in zip(fresh, names):
        parents = _parents(row, gone, kept, len(now) == 1)
        returned = _back_again(
            data, left, _uuid(row),
            {_text(found.get(key)): held[key] for key in parents})
        if returned:
            around = _beside(row, held, found)
            fields = {**{key: around[key] for key in ('volume',)
                         if key in around}, **returned}
            if parents and _stated(returned) and all(
                    _meaning(held[key]) != _meaning(returned)
                    for key in parents):
                own.add(_uuid(row))
                again.append({'surface': name, 'from': _text(
                    held[parents[0]].get('name'))})
        elif parents:
            fields, told = _inherit([held[key] for key in parents])
            differed += [{'surface': name, 'setting': setting, 'from': source,
                          'surfaces': [_text(held[key].get('name'))
                                       for key in parents]}
                         for setting, source in told]
        else:
            fields = _beside(row, held, found)
        key = _new_row(data, fields, name=name, geometry_id=geometry_id,
                       patch_uuid=_uuid(row),
                       polydata=pieces[piece_key(row)])
        added.append(key)
        for parent in parents:
            heirs.setdefault(_text(found.get(parent)), []).append(
                (_uuid(row), key, name))
    named = _named(data.data(), {_text(found.get(key)) for key in leaving})
    _follow(data, {token: made for token, made in heirs.items() if token},
            left, own)
    # What named a surface that is back names its new row.
    _follow(data, {token: [(token, key, name)] for token, key, name in zip(
        map(_uuid, fresh), added, names) if token in left
        and token not in heirs})
    rows = data.data()[GEOMETRY]
    for key in leaving:
        token = _text(found.get(key))
        if token:
            left[token] = {
                'name': _text(gone[key].get('name')),
                'fields': {field: _plain(value)
                           for field, value in held[key].items()
                           if field not in _OWN},
                'named': named.get(token) or [],
                'gave': {heir: _signature(rows[made])
                         for heir, made, _name in heirs.get(token) or ()}}
    lost = [_text(held[key].get('name')) for key in leaving
            if _text(found.get(key)) not in heirs]
    return {'reconciled': True, 'removed': leaving, 'added': added,
            'names': [_text(row.get('name')) for row in now],
            'renamed': sorted(renamed), 'differed': differed, 'again': again,
            'lost': lost}


def carry(data, entries: list, sources: Mapping, pieces: Mapping, *,
          replace: bool) -> dict:
    """The rows of the files made by combining or taking apart *sources*.

    DP-7415, DP-7418. *entries* are the new files' store entries, *sources*
    is ``{geometry id: (records, row keys)}`` of the old ones and *pieces*
    ``{geometry id: {patch uuid: triangles}}`` of the new. Every new
    boundary has what was set on the one it was. With *replace* the first of
    them is that row; whatever row has no heir leaves with its file.
    """
    from foammesh.core.geometry.patches.carried import CARRIED
    from foammesh.core.geometry.patches.manifest import rows

    table = data.data()[GEOMETRY]
    held, by_patch = {}, {}
    for was, owned in sources.values():
        for key, token in _stands_for(table, owned, was).items():
            held[key] = copy.deepcopy(table[key])
            by_patch[token] = key
    if not held:
        return {'reconciled': False, 'reason': 'no matching geometry row'}
    volumes = {str(key): copy.deepcopy(row) for key, row in table.items()
               if _text(row.get('gType')) == 'volume'
               and _text(row.get('geometryId')) in sources}
    used, added, names = set(), [], []
    placed: dict[tuple, str] = {}
    for entry in entries:
        gid = str(entry['geometry_id'])
        bodies = {str(region[CARRIED]): region['region_uuid']
                  for region in entry.get('regions') or ()
                  if region.get(CARRIED)}
        for row in rows([entry]):
            name = _text(row.get('name'))
            names.append(name)
            old = next((str(ref[CARRIED]) for ref in row['source_refs']
                        if ref.get(CARRIED)), '')
            key = by_patch.get(old)
            fields = copy.deepcopy(held.get(key) or {})
            volume = _text(fields.get('volume'))
            if volume in volumes and (gid, volume) not in placed:
                placed[gid, volume] = _carry_volume(
                    data, volume, volumes[volume], gid, bodies,
                    move=replace and volume not in used)
                used.add(volume)
            if replace and key is not None and key not in used:
                used.add(key)
                base = f'{GEOMETRY}/{key}'
                data.setValue(f'{base}/geometryId', gid)
                data.setValue(f'{base}/patchUuid', _uuid(row))
                if held[key].get('path'):
                    data.removeGeometryPolyData(held[key]['path'])
                data.setValue(f'{base}/path',
                              data.addGeometryPolyData(
                                  pieces[gid][piece_key(row)]))
                continue
            fields = {field: value for field, value in fields.items()
                      if field not in _OWN}
            if (gid, volume) in placed:
                fields['volume'] = int(placed[gid, volume])
            added.append(_new_row(
                data, fields, name=name + numbered_suffix(data, name),
                geometry_id=gid, patch_uuid=_uuid(row),
                polydata=pieces[gid][piece_key(row)]))
    leaving = [key for key in (*held, *volumes)
               if replace and key not in used]
    for key in leaving:
        if (held.get(key) or {}).get('path'):
            data.removeGeometryPolyData(held[key]['path'])
        data.removeElement(GEOMETRY, key)
    return {'reconciled': True, 'added': added, 'removed': leaving,
            'names': names}


def numbered_suffix(data, name: str, start='') -> str:
    """What is put behind *name* so that no other row has it.

    DP-9413. A name ending in a figure gets ``_2``, ``_3``: a bare number
    behind it made ``solid 1`` read ``solid 11``.
    """
    if not name[-1:].isdigit():
        return data.getUniqueSeq(GEOMETRY, 'name', name, start)
    number = int(str(start).lstrip('_')) if start else 0
    while data.getElements(GEOMETRY, lambda _i, row: row['name'] == (
            f'{name}_{number}' if number else name)):
        number = number + 1 if number else 2
    return f'_{number}' if number else ''


def _carry_volume(data, key: str, held: Mapping, gid: str, bodies: Mapping,
                  *, move: bool) -> str:
    """The volume row *key* for the new file *gid*: itself, or a copy."""
    body = bodies.get(_text(held.get('regionUuid')))
    if move:
        base = f'{GEOMETRY}/{key}'
        data.setValue(f'{base}/geometryId', gid)
        if body:
            data.setValue(f'{base}/regionUuid', body)
        return key
    element = data.newElement(GEOMETRY)

    def write(values, prefix=''):
        for field, value in values.items():
            if isinstance(value, Mapping):
                write(value, f'{prefix}{field}/')
            elif value is not None:
                element.setValue(f'{prefix}{field}', value)

    write({field: value for field, value in held.items()
           if field not in _OWN and field != 'regionUuid'})
    name = _text(held.get('name'))
    element.setValue('name', name + numbered_suffix(data, name))
    element.setValue('geometryId', gid)
    if body:
        element.setValue('regionUuid', body)
    return str(data.addElement(GEOMETRY, element))


def sentences(summary: Mapping) -> tuple[str, ...]:
    """What a person has to be told about surfaces that did not agree."""
    out = []
    for report in summary.values():
        for item in report.get('differed') or ():
            out.append(
                '{0}: {1} did not have the same {2}. It now has the {2} of '
                '{3}.'.format(item['surface'], ' and '.join(item['surfaces']),
                              _SETTING[item['setting']], item['from']))
        for item in report.get('again') or ():
            out.append('{0}: it has its own type again, not the type of '
                       '{1}.'.format(item['surface'], item['from']))
        for name in report.get('lost') or ():
            out.append(f'{name}: no triangles of it are left in the geometry, '
                       f'so it was taken off the surface list.')
    return tuple(out)


def _rows(document, path: str) -> list:
    table = document
    for part in path.split('/'):
        table = (table or {}).get(part) or {}
    return list(table.items())


def _sides(document) -> list:
    """``[(what it is, the patch it names)]`` of every side of a pair or a
    relation. What it is stays the same while the side moves."""
    out = []
    for path in _PAIRS:
        for key, row in _rows(document, path):
            for field in ('masterScopeToken', 'slaveScopeToken'):
                out.append((_pair_side(path, key, row, field),
                            _text((row or {}).get(field))))
    for _key, row in _rows(document, 'surfaceRelations'):
        for prefix in ('owner', 'neighbour'):
            out.append((_relation_side(row, prefix),
                        _text(row.get(f'{prefix}PatchUuid'))))
        for index, part in enumerate(
                _text(row.get(model.COINCIDENT_SIDES)).split('|')):
            out.append((_relation_side(row, index), part))
    return out


def wanted(document) -> set:
    """The ids of the surfaces the project says something of (DP-8060).

    Another type than a plain boundary of the default purpose, a side of a
    pair or a relation, or a size of its own. A CAD repair may not take such
    a surface away because it is small.
    """
    plain = {'', model.default_category(document), 'wall', 'unclassified'}
    found = {_text(row.get('patchUuid'))
             for _key, row in _rows(document, GEOMETRY)
             if _text(row.get('surfaceRole')) not in ('', model.EXTERNAL)
             or _text(row.get('boundaryCategory')) not in plain
             or _text(row.get('meshPatchType')) not in ('', 'wall', 'patch')}
    found.update(token for _side, token in _sides(document))
    for path, field in _SURFACE_CONTROLS:
        found.update(_text((row or {}).get(field))
                     for _key, row in _rows(document, path))
    return found - {''}


def _pair_side(path: str, key, row: Mapping, field: str) -> str:
    return f'{path}/{key}/{_text((row or {}).get("name"))}/{field}'


def _relation_side(row: Mapping, side) -> str:
    return f'{_text(row.get("relationId"))}/{side}'


def _named(document, tokens: set) -> dict:
    """``{patch uuid: [side of a pair or relation that names it]}``."""
    out: dict[str, list] = {}
    for side, token in _sides(document):
        if token and token in tokens:
            out.setdefault(token, []).append(side)
    return out


def _follow(data, heirs: Mapping, left: Mapping | None = None,
            own=frozenset()) -> None:
    """Point what named a surface that is gone at the ones made from it.

    DP-7934. A side of a pair or a relation goes to the piece it was set on
    before the merge, as *left* knows; one that was set on the merged surface
    to a piece that is still what that surface was, not to one of *own*.
    """
    if not heirs:
        return
    document = data.data()

    def rows(path):
        return _rows(document, path)

    def of(side: str, made: list) -> list:
        had = [heir for heir in made if side in (
            ((left or {}).get(heir[0]) or {}).get('named') or ())]
        return had + [heir for heir in made if heir not in had
                      and heir[0] not in own] or made

    for path, field in _SURFACE_CONTROLS:
        for key, row in rows(path):
            made = heirs.get(_text((row or {}).get(field)))
            if not made:
                continue
            data.setValue(f'{path}/{key}/{field}', made[0][0])
            for token, _key, name in made[1:]:
                _copy_row(data, path, row, {
                    field: token,
                    'name': data.getUniqueValue(
                        path, 'name', f'{_text(row.get("name"))}_{name}')})
    for path in _PAIRS:
        for key, row in rows(path):
            for field in ('masterScopeToken', 'slaveScopeToken'):
                made = heirs.get(_text((row or {}).get(field)))
                if made:
                    made = of(_pair_side(path, key, row, field), made)
                    data.setValue(f'{path}/{key}/{field}', made[0][0])

    path = 'surfaceRelations'
    seen = set()
    for key, row in rows(path):
        shared = model._flag(row.get('sharedSurface'))
        touched = False
        for prefix in ('owner', 'neighbour'):
            made = heirs.get(_text(row.get(f'{prefix}PatchUuid')))
            if not made:
                continue
            touched = True
            made = of(_relation_side(row, prefix), made)
            if shared and prefix == 'owner':
                for heir in made[1:]:
                    _copy_row(data, path, row, {
                        'relationId': model.new_relation_id(),
                        **_side('owner', heir), **_side('neighbour', heir)})
            for field, value in _side(prefix, made[0]).items():
                data.setValue(f'{path}/{key}/{field}', value)
        marker = _text(row.get(model.COINCIDENT_SIDES))
        if marker and any(part in heirs for part in marker.split('|')):
            data.setValue(
                f'{path}/{key}/{model.COINCIDENT_SIDES}',
                '|'.join(
                    of(_relation_side(row, index), heirs[part])[0][0]
                    if part in heirs else part
                    for index, part in enumerate(marker.split('|'))))
        # Two halves of one interface that became one surface again say the
        # same thing twice.
        now = document[path][key]
        same = (_text(now.get('kind')), _text(now.get('ownerPatchUuid')),
                _text(now.get('neighbourPatchUuid')),
                _text(now.get('ownerRegion')),
                _text(now.get('neighbourRegion')))
        if touched and same in seen:
            data.removeElement(path, key)
        seen.add(same)


def _side(prefix: str, heir) -> dict:
    token, key, name = heir
    return {f'{prefix}PatchUuid': token, f'{prefix}Surface': key,
            f'{prefix}Label': name}


def _copy_row(data, path: str, row: Mapping, changes: Mapping) -> str:
    element = data.newElement(path)

    def write(values, prefix=''):
        for field, value in values.items():
            if isinstance(value, Mapping):
                write(value, f'{prefix}{field}/')
            elif value is not None:
                element.setValue(f'{prefix}{field}', value)

    write({**copy.deepcopy(dict(row)), **changes})
    return str(data.addElement(path, element))
