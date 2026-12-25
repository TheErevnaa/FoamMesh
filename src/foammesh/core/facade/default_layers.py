#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Keep the default *Walls* layer group on the walls the case has now.

DP-7411. The group is written once, as the wall names of that moment
(``core/meshing/layers_default``). A wall renamed, merged or split afterwards
grew no layers, and a wall made an inlet still did, with nothing said.

The case remembers the names FoamMesh itself wrote (``defaultLayerPattern``).
While the group still holds exactly those it is the default one and follows
the walls, inside the commit that changed them, so the window shows what is
written. A group whose names a person typed or changed is theirs and is never
touched; everything else of the default group (its count, its thickness) stays
as the person set it.
"""
from __future__ import annotations

import logging
from typing import Mapping

from foammesh.core.geometry.boundary_roles import (
    boundaries_from_manifest, default_layer_pattern)
from foammesh.core.meshing import layers_default as model

logger = logging.getLogger(__name__)


def group_manifest(db, entries: list) -> dict:
    """The surface groups the next preparation would make."""
    from foammesh.core.geometry.prepared import PreparedGeometryStore

    from .domain_operations import (
        _prepared_boundary_categories, _prepared_display_names,
        _prepared_surface_intent)

    if not entries:
        return {'groups': []}
    groups = PreparedGeometryStore._groups(             # noqa: SLF001
        entries, _prepared_boundary_categories(db, entries),
        _prepared_surface_intent(db, entries), _prepared_display_names(db))
    return {'groups': [group.to_dict() for group in groups]}


def surface_groups(case_path, db) -> list:
    """The groups of :func:`group_manifest` of the case in *case_path*, or
    none where they cannot be read (DP-8304)."""
    from foammesh.core.geometry import GeometryArtifactStore

    try:
        return group_manifest(
            db, GeometryArtifactStore(case_path).entries())['groups']
    except Exception:                                       # noqa: BLE001
        logger.debug('the names of the patches were not read', exc_info=True)
        return []


def drawn_boundaries(db) -> tuple[tuple[str, str], ...]:
    """``(name, category)`` of the drawn shapes that are a boundary of the
    mesh, which no stored file holds (DP-8393)."""
    from foammesh.core.engine import snappy

    try:
        return snappy.drawn_boundaries(db)
    except Exception:                                       # noqa: BLE001
        logger.debug('the drawn walls were not read', exc_info=True)
        return ()


def wall_names(db, entries: list) -> tuple[str, ...]:
    """The walls of the case as the next preparation would name them."""
    return tuple(model.default_layer_targets(boundaries_from_manifest(
        group_manifest(db, entries)) + drawn_boundaries(db)))


def wall_pattern(db, entries: list) -> str:
    """The names the default group holds now; never empty.

    A case with no wall left keeps the group, on a name no surface has: the
    dictionary then says that it matches nothing, and the group is on the
    walls again as soon as there is one.
    """
    pattern = default_layer_pattern(wall_names(db, entries))
    if pattern:
        return pattern
    taken = {str(patch.get('name')) for entry in entries
             for patch in entry.get('patches') or ()}
    name = model.NO_WALL
    while name in taken:
        name += '_'
    return name


class WallsFollower:
    """The default group of one open case; runs inside every commit."""

    def __init__(self, case_path):
        from foammesh.core.geometry import GeometryArtifactStore

        self._store = GeometryArtifactStore(case_path)
        self._seen = None

    def after_commit(self, db) -> None:
        try:
            changes = self._changes(db)
            if changes:
                data = db.checkout()
                for path, value in changes.items():
                    data.setValue(path, value)
                db.commit(data)
        except Exception:                                   # noqa: BLE001
            logger.warning('the default layer group could not be kept on the '
                           'walls of the case', exc_info=True)

    def _pattern(self, db, content: Mapping) -> str:
        try:
            stat = self._store.manifest_path.stat()
            records = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            records = None
        key = (records, repr(content.get('geometry')),
               repr(content.get('surfaceRelations')),
               str((content.get('geometryPreparation') or {}).get(
                   'defaultBoundaryCategory')))
        if self._seen is None or self._seen[0] != key:
            self._seen = (key, wall_pattern(db, self._store.entries()))
        return self._seen[1]

    def _changes(self, db) -> dict:
        content = db.data() or {}
        layers = (content.get('addLayers') or {}).get('layers') or {}
        marker = str(content.get(model.WRITTEN) or '')
        if not marker:
            if len(layers) != 1 or (content.get('addLayers') or {}).get(
                    'defaulted'):
                return {}
            # The Layers page has just made it through the same create a
            # person's group goes through, and records the default next.
            (_key, row), = layers.items()
            if not model.is_as_made(row):
                return {}
            written = str(row.get('patchPattern') or '')
            return ({model.WRITTEN: written}
                    if set(written.split('|'))
                    == set(self._pattern(db, content).split('|')) else {})
        held = [key for key, row in layers.items()
                if str(row.get('patchSelector')) == 'pattern'
                and str(row.get('patchPattern') or '') == marker]
        if not held:
            return {model.WRITTEN: ''}
        pattern = self._pattern(db, content)
        if pattern == marker:
            return {}
        return {f'{model.LAYERS}/{held[0]}/patchPattern': pattern,
                model.WRITTEN: pattern}


def names_written(configuration: Mapping) -> tuple[str, ...] | None:
    """The walls the default group holds, for a page to name.

    ``None`` where the case does not say; empty where the group is a
    person's, or no wall is left.
    """
    import re

    if not isinstance(configuration, Mapping) \
            or model.WRITTEN not in configuration:
        return None
    pattern = str(configuration.get(model.WRITTEN) or '')
    if not pattern or model.is_no_wall(pattern):
        return ()
    return tuple(re.sub(r'\\(.)', r'\1', part) for part in pattern.split('|'))
