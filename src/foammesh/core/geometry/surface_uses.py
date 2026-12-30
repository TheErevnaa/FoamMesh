#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Which settings of a project use a surface, and what a merge, a split or a
delete does to each.

The table of the settings is that of ``facade.geometry_settle`` (what names a
surface by its identity) and of ``_follow_new_names`` (what names it by the
name it has in the mesh); this module only reads them.
"""
from __future__ import annotations

from typing import Mapping

from foammesh.core.layer_patterns import (
    PatternError, alternatives, matching_patches)
from foammesh.db import surface_intent as model

#: How a setting holds a surface. A ``group`` is on the row of the surface
#: itself, a ``named`` setting has a line of its own that names it, a ``pair``
#: names two of them, and a ``pattern`` finds it by a wildcard.
GROUP, NAMED, PAIR, PATTERN = 'group', 'named', 'pair', 'pattern'

MERGE, SPLIT, DELETE = 'merge', 'split', 'delete'

#: The settings of the mesh that name one surface, and what each is called.
_NAMED = (('gmsh/surfaceSizes', 'surfaceRef'),
          ('gmsh/sizeFields', 'scopeToken'),
          ('gmsh/curveControls', 'scopeToken'))
_GROUPS = (('castellationGroup', 'castellation/refinementSurfaces',
            'Refinement group'),
           ('layerGroup', 'addLayers/layers', 'Layer group'),
           ('slaveLayerGroup', 'addLayers/layers', 'Layer group'))
#: The boxes name this many surfaces and count the rest.
SHOWN = 6


def _text(value) -> str:
    return model._text(value)


def _rows(document, path: str) -> list:
    table = document
    for part in path.split('/'):
        table = (table or {}).get(part) or {}
    return [row for row in table.values() if isinstance(row, Mapping)] \
        if isinstance(table, Mapping) else []


def _value(document, path: str) -> str:
    held = document
    for part in path.split('/'):
        held = held.get(part) if isinstance(held, Mapping) else None
    return _text(held)


def _named(row: Mapping, path: str) -> str:
    name = _text(row.get('name'))
    if path == 'gmsh/surfaceSizes':
        return f'Surface size {float(row.get("targetSize") or 0):g} m'
    return f'{"Size field" if path == "gmsh/sizeFields" else "Edge control"}' \
           f' {name}'.rstrip()


def surface_uses(document: Mapping, written: Mapping) -> dict:
    """``{row key: [{'kind', 'text'}]}`` of the surfaces that a setting uses.

    *written* is the name each boundary has in the mesh, by its patch uuid; a
    drawn wall is there as ``drawn <row key>``.
    """
    from foammesh.core.gmsh.layers import LayerError, stacks_from_text

    by_token: dict = {}
    for path, field in _NAMED:
        for row in _rows(document, path):
            by_token.setdefault(_text(row.get(field)), []).append(
                (NAMED, _named(row, path)))
    for path in ('interfacePairs', 'gmsh/periodicPairs'):
        for row in _rows(document, path):
            for field in ('masterScopeToken', 'slaveScopeToken'):
                by_token.setdefault(_text(row.get(field)), []).append(
                    (PAIR, f'Pair {_text(row.get("name"))}'.rstrip()))
    by_row: dict = {}
    for row in _rows(document, 'surfaceRelations'):
        if row.get('legacySource'):
            continue                    # the pair above, a second time
        kind = 'Periodic pair' if _text(row.get('kind')) == 'periodic' \
            else 'Interface'
        sides = [_text(row.get(f'{side}Label'))
                 for side in ('owner', 'neighbour')]
        said = f'{kind} ' + ' and '.join(dict.fromkeys(filter(None, sides)))
        for side in ('owner', 'neighbour'):
            token = _text(row.get(f'{side}PatchUuid'))
            table = by_token if token else by_row
            table.setdefault(token or _text(row.get(f'{side}Surface')),
                             []).append((PAIR, said.rstrip()))
    by_token.pop('', None)
    by_row.pop('', None)

    ticked = {name.strip() for name in _value(
        document, 'gmsh/boundaryLayers/patches').replace('\n', ',').split(',')}
    whole = set(_value(document, 'mesh/execution/preservePatches')
                .replace(',', ' ').split())
    try:
        stacks = {_text(row.get('patch')) for row in stacks_from_text(
            _value(document, 'gmsh/boundaryLayers/stacks'))}
    except LayerError:
        stacks = set()
    groups = {path: ((document or {}).get(path.split('/')[0]) or {})
              .get(path.split('/')[1]) or {} for _field, path, _said in _GROUPS}
    patterns = [(_text(row.get('groupName')), _text(row.get('patchPattern')))
                for row in _rows(document, 'addLayers/layers')
                if _text(row.get('patchPattern'))]

    found = {}
    for key, row in ((document or {}).get('geometry') or {}).items():
        if not isinstance(row, Mapping):
            continue
        token, uses = _text(row.get('patchUuid')), []
        for field, path, said in _GROUPS:
            group = groups[path].get(_text(row.get(field)))
            if group is not None:
                uses.append((GROUP, f'{said} {_text(group.get("groupName"))}'))
        # A layer may be set on the name shown or the one in the mesh.
        names = {_text(row.get('name')), written.get(token),
                 written.get(f'drawn {key}')} - {None, ''}
        if row.get('gType') == 'volume' and f'drawn {key}' not in written:
            names = set()
        if names & (ticked | stacks):
            uses.append((NAMED, 'Boundary layers'))
        if names & whole:
            uses.append((NAMED, 'Patches to keep whole'))
        for group, pattern in patterns:
            try:
                if names and matching_patches(pattern, sorted(names)):
                    said = f'Layer group {group}'
                    if said not in [text for _kind, text in uses]:
                        # Named as it is, it goes along; a wildcard does not.
                        uses.append((GROUP if names & set(alternatives(pattern))
                                     else PATTERN, said))
            except PatternError:
                continue
        uses += by_token.get(token, []) if token else []
        uses += by_row.get(str(key), [])
        if uses:
            found[str(key)] = [{'kind': kind, 'text': text}
                               for kind, text in dict.fromkeys(uses)]
    return found


def _listed(uses, kinds) -> str:
    return ', '.join(dict.fromkeys(
        use['text'] for use in uses if use['kind'] in kinds))


#: What happens to a setting of each kind: the words before its name.
_AFTER = {
    MERGE: (((GROUP,), 'The merged boundary takes that of the first one that '
                       'was set'),
            ((NAMED, PAIR), 'The merged boundary takes over'),
            ((PATTERN,), 'Kept only if the new name fits the pattern')),
    SPLIT: (((GROUP, NAMED), 'Every piece keeps'),
            ((PAIR,), 'One piece only keeps'),
            ((PATTERN,), 'Kept by the pieces whose names fit the pattern')),
    DELETE: (((GROUP, PATTERN), 'Stays, for the other boundaries'),
             ((NAMED, PAIR), 'Left without a boundary, to be changed or '
                             'removed')),
}


def what_happens(names: Mapping, uses: Mapping, action: str) -> str:
    """The lines a box of *action* gives for the surfaces *names* (row key:
    name), or ``''`` where no setting uses any of them."""
    used = [key for key in names if uses.get(key)]
    if not used:
        return ''
    lines = [f'{names[key]} is used in: '
             + ', '.join(use['text'] for use in uses[key]) + '.'
             for key in used[:SHOWN]]
    if len(used) > SHOWN:
        lines.append(f'{len(used) - SHOWN} more are used in settings.')
    every = [use for key in used for use in uses[key]]
    for kinds, said in _AFTER[action]:
        listed = _listed(every, kinds)
        if listed:
            lines.append(f'{said}: {listed}.')
    return '\n'.join(lines)
