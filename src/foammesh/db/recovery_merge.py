#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Puts edits recovered after a crash under the ones made since (DP-7231).

The recovery offer can be answered late: the case may have been edited, saved
and even closed in between. The recovered document and the present one then
both descend from the document the crashed session had last saved, and this
merges them leaf by leaf, as two working copies are merged on commit. The
difference is that nothing is refused here: where both changed one thing the
later edit stays, and its path is answered so the user can be told.
"""
from __future__ import annotations

import copy

from foammesh.support.simple_db.simple_db import (
    _applyLeaf, _container, _diffLeaves, _noteRowNumbers, _remapReferences)

GEOMETRY = 'geometry'

#: Recomputed after every change, so a difference in one is not an edit.
_DERIVED = {GEOMETRY: ('intentState', 'intentIssue'),
            'surfaceRelations': ('state', 'stateReason', 'ownerLabel',
                                 'neighbourLabel'),
            'surfaceIntent': ('modelVersion', 'conversionReport')}


def _derived(path: str) -> bool:
    return path.rpartition('/')[2] in _DERIVED.get(path.partition('/')[0], ())


def merge_under(db, baseline: dict, recovered: dict, current: dict):
    """*recovered* merged under *current*; both were made from *baseline*.

    Answers the merged document and the paths where the later edit stayed.
    *db* supplies the schema and what it knows of its own lists; it is not
    changed.
    """
    schema = db._schema
    mine = db._newDB(schema, editable=True)
    mine._content = copy.deepcopy(recovered)
    here = db._newDB(schema)
    here._content = current
    # DP-7307. A row undone or removed since keeps its number, so a recovered
    # row that had the same one is given the next.
    here._lastRows = db._rowNumbers()
    landed = _diffLeaves(schema, baseline, current)

    def changes(rows=False):
        """What the recovered document changed and the later one did not.

        With *rows*, added geometry rows count even when a later one reads the
        same: "surface of volume 1" is another surface when volume 1 is.
        """
        return {path: change for path, change in
                _diffLeaves(schema, baseline, mine._content).items()
                if landed.get(path) != change
                or (rows and change[0] == 'add' and path.startswith(f'{GEOMETRY}/'))}

    left_out = _leave_indexed_lists(db, baseline, mine._content, changes(), landed)
    here._rekeyAdditions(mine, changes(rows=True), landed)
    left_out += _leave_repeated_parts(db, mine._content, changes(), landed, current)

    changed = changes()
    edits = {path: change for path, change in landed.items() if not _derived(path)}
    kept_parts = _parts_changed_later(baseline, current, edits)
    merged = copy.deepcopy(current)
    # Removals last, so a part they empty is judged as it was.
    for path in sorted(changed, key=lambda item: (changed[item][0] == 'remove', item)):
        kind, value = changed[path]
        clash = path in landed or any(
            other.startswith(f'{path}/') for other in edits)
        if kind == 'remove' and path.startswith(f'{GEOMETRY}/'):
            clash = clash or _part_of(baseline, path.split('/')[1]) in kept_parts
        if not clash and not _applyLeaf(merged, path, changed[path]):
            clash = not _set_unset_field(merged, baseline, path, kind, value)
        if clash:
            left_out.append(path)
    left_out += _drop_orphans(merged, changed)

    from .surface_intent import refresh_surface_intent, sync_periodic_relations
    sync_periodic_relations(merged)
    refresh_surface_intent(merged)
    return merged, [path for path in dict.fromkeys(left_out) if not _derived(path)]


def rows_gone(db, current: dict) -> bool:
    """Whether *db* gave out a row number that *current* no longer holds."""
    present = {}
    _noteRowNumbers(db._schema, current, db._base, present)
    return db._rowNumbers() != present


def _set_unset_field(merged, baseline, path, kind, value) -> bool:
    """Write a field the saved document did not hold at all."""
    parent, _, field = path.rpartition('/')
    if kind != 'set' or not parent:
        return False
    before, now = _container(baseline, parent), _container(merged, parent)
    if before is None or now is None or field in before:
        return False
    now[field] = copy.deepcopy(value)
    return True


def _leave_indexed_lists(db, baseline, content, changed, landed) -> list[str]:
    """Take one side whole where a list is read by position.

    Two sets of vertices cannot be interleaved: the blocks, edges and patches
    beside them count through the list.
    """
    left_out = []
    for listed in db.positionAddressedLists():
        def touched(changes):
            return any(path == listed or path.startswith(f'{listed}/')
                       for path in changes)
        if not (touched(changed) and touched(landed)):
            continue
        parent = listed.rpartition('/')[0]
        left_out += [path for path in changed if path.startswith(f'{parent}/')]
        node = content
        *outer, last = parent.split('/')
        for field in outer:
            node = node[field]
        node[last] = copy.deepcopy(_container(baseline, parent) or {})
    return left_out


def _owner(row):
    owner = row.get('volume') if isinstance(row, dict) else None
    return None if owner is None else str(owner)


def _part_of(document, key) -> str:
    """The volume a geometry row belongs to, or the row itself."""
    row = (document.get(GEOMETRY) or {}).get(key)
    return _owner(row) or key


def _parts_changed_later(baseline, current, landed) -> set[str]:
    """The saved parts edited, or added to, since; they are not removed."""
    parts = set()
    for path, (kind, _value) in landed.items():
        fields = path.split('/')
        if fields[0] == GEOMETRY and len(fields) > 1 and kind != 'remove':
            parts.add(_part_of(current if kind == 'add' else baseline, fields[1]))
    return parts


def _leave_repeated_parts(db, content, changed, landed, current) -> list[str]:
    """Do not bring back a part that was imported again since.

    Names are unique in the geometry tree. A recovered part whose name a later
    one took is the same part done again: it is left out with its surfaces,
    and what named it names the later one. A surface whose own part stays is
    given a free name instead.
    """
    rows = content.get(GEOMETRY)
    present = current.get(GEOMETRY)
    if not isinstance(rows, dict) or not isinstance(present, dict):
        return []
    added = [key for key in rows
             if changed.get(f'{GEOMETRY}/{key}', ('',))[0] == 'add']
    later = {row.get('name'): key for key, row in present.items()
             if row.get('name') and (f'{GEOMETRY}/{key}' in landed
                                     or f'{GEOMETRY}/{key}/name' in landed)}
    twins = {key: later[rows[key].get('name')] for key in added
             if rows[key].get('name') in later and _owner(rows[key]) in (
                 None, _owner(present[later[rows[key].get('name')]]))
             and _owner(rows[key]) not in added}
    dropped = [key for key in added
               if key in twins or _owner(rows[key]) in twins]
    for key in dropped:
        name = rows.pop(key).get('name')
        if name in later:
            twins[key] = later[name]
    if twins:
        _remapReferences(content, db.idReferences(), {GEOMETRY: twins})

    taken = {row.get('name') for row in (*present.values(), *rows.values())}
    for key in added:
        row = rows.get(key)
        if row is None or row.get('name') not in later:
            continue
        name, number = row['name'], 1
        while f'{name}_{number}' in taken:
            number += 1
        row['name'] = f'{name}_{number}'
        taken.add(row['name'])
    return [f'{GEOMETRY}/{key}' for key in dropped]


def _drop_orphans(merged, changed) -> list[str]:
    """Take out recovered surfaces whose volume was removed since."""
    rows = merged.get(GEOMETRY)
    if not isinstance(rows, dict):
        return []
    orphans = [key for key, row in rows.items()
               if changed.get(f'{GEOMETRY}/{key}', ('',))[0] == 'add'
               and _owner(row) is not None and _owner(row) not in rows]
    for key in orphans:
        del rows[key]
    return [f'{GEOMETRY}/{key}' for key in orphans]


__all__ = ['merge_under', 'rows_gone']
