#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Keep the default *walls* refinement group on the walls the case has now.

DP-8118. The group is made once, on the walls of that moment
(``core/meshing/walls_default``). A body imported afterwards stayed at level
(0 0) beside walls at level 2, while the default layer group had taken it.

The case remembers the group FoamMesh made and what each surface was when it
was last looked at (``defaultWallsGroup``, a note like the default layer
group's ``defaultLayerPattern``). A wall that is new to the case, and a
surface that has become one, joins the group inside the commit that brought
it, so the window shows what is written and one Undo takes both back.

A person's choice stays: a group whose values, name or list of surfaces a
person changed is theirs from then on and takes nothing more, and a surface
in a group of its own is never taken from it.
"""
from __future__ import annotations

import json
import logging
from typing import Mapping

from foammesh.core.meshing import walls_default as model

logger = logging.getLogger(__name__)

#: What a surface was. IN: in the group from the start (or inherited it);
#: JOINED: taken in here; OTHER: no wall; ELSEWHERE: in another group;
#: ALONE: a wall in no group when the group was made.
IN, JOINED, OTHER, ELSEWHERE, ALONE = 'in', 'joined', 'other', 'elsewhere', \
    'alone'


def _kept(row: Mapping) -> dict:
    """The values of the group a change is told by. The angle follows the
    project's angle, so another one is no change of the group (DP-7141)."""
    row = {key: value for key, value in dict(row).items()
           if key != 'includedAngle'}
    return json.loads(json.dumps(row, default=str))


def _as_kept(row: Mapping, kept: Mapping) -> bool:
    now = _kept(row)
    return all(now.get(key) == value for key, value in kept.items())


class RefinementFollower:
    """The default refinement group of one open case, inside every commit."""

    def __init__(self, case_path):
        from foammesh.core.geometry import GeometryArtifactStore

        self._store = GeometryArtifactStore(case_path)

    def after_commit(self, db) -> None:
        try:
            changes = self._changes(db)
            if changes:
                data = db.checkout()
                for path, value in changes.items():
                    data.setValue(path, value)
                db.commit(data)
        except Exception:                                   # noqa: BLE001
            logger.warning('the default refinement group could not be kept on '
                           'the walls of the case', exc_info=True)

    def _walls(self, db, content) -> tuple[dict, set]:
        """``({surface: its category}, the walls among them)``."""
        surfaces = model.eligible_surface_rows(content, bound=True)
        found = {gId: model.row_category(content, gId) for gId in surfaces}
        if model.UNKNOWN in found.values():
            from .default_layers import group_manifest
            fallback = model.manifest_categories(
                group_manifest(db, self._store.entries()))
            found = {gId: model.row_category(content, gId, fallback)
                     if category == model.UNKNOWN else category
                     for gId, category in found.items()}
        return found, set(model.walls_among(found))

    def _changes(self, db) -> dict:
        content = db.data() or {}
        text = str(content.get(model.NOTE) or '')
        groups = model.existing_groups(content)
        if not text:
            if len(groups) != 1 or model.was_defaulted(content):
                return {}
            # The Refinement page has just made it through the same create a
            # person's group goes through; it adds the surfaces and the mark
            # next.
            (key, row), = groups.items()
            return ({model.NOTE: json.dumps({'group': str(key)})}
                    if model.is_as_made(content, row) else {})
        note = json.loads(text)
        key = str(note.get('group'))
        row = groups.get(key)
        if row is None:
            return {model.NOTE: ''}
        if 'surfaces' not in note:
            if not model.was_defaulted(content):
                return {}
            if not model.is_as_made(content, row):
                return {model.NOTE: ''}
            note['values'] = _kept(row)
        elif not _as_kept(row, note['values']):
            return {model.NOTE: ''}
        changes = self._follow(db, content, key, note)
        if changes is None:
            return {model.NOTE: ''}
        now = json.dumps(note)
        if now != text:
            changes[model.NOTE] = now
        return changes

    def _follow(self, db, content, key, note) -> dict | None:
        """The bindings to write; ``None`` once a person changed the list."""
        first = 'surfaces' not in note
        before = note.get('surfaces') or {}
        found, walls = self._walls(db, content)
        geometry = content.get('geometry') or {}
        now, changes = {}, {}
        for gId, category in found.items():
            row = geometry[gId]
            uuid = str(row.get('patchUuid') or '')
            was_uuid, state = before.get(gId) or ('', None)
            if was_uuid and uuid and was_uuid != uuid:
                state = None                    # another surface by this key
            held = str(row.get('castellationGroup')
                       if row.get('castellationGroup') is not None else '')
            path = f'geometry/{gId}/castellationGroup'
            if held == key:
                if state in (OTHER, ALONE, ELSEWHERE):
                    return None
                state = state or IN
                if (state == JOINED and gId not in walls
                        and category not in (model.UNKNOWN, model.HELPER)):
                    changes[path], state = None, OTHER
            elif held:
                state = ELSEWHERE
            elif state in (IN, JOINED):
                return None
            elif state == ELSEWHERE:
                state = ALONE
            elif state != ALONE:
                if gId not in walls:
                    state = OTHER
                elif first:
                    state = ALONE
                else:
                    changes[path], state = key, JOINED
            now[gId] = [uuid, state]
        note['surfaces'] = now
        return changes
