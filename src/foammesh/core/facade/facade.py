"""The small AF1 facade: registry, concurrency checks, and AF1V field patch."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from foammesh.core.geometry import nested_zones
from foammesh.core.meshing import walls_default
from foammesh.core.project import Event, Source
from foammesh.db import volume_bands

from . import (
    check_of_mesh, imported_surfaces, mesher_results, named_parameters,
    layer_wall_levels, region_answers, region_places, row_identity,
    size_field_preview, stage_history)
from .application_session import ApplicationSession
from .command_keys import CommandKeys
from .commands import Actor, ActorKind, Command, CommandSource, rows_of
from .domain_operations import DomainOperations, TaskLockedError
from foammesh.support.simple_db.simple_db import ConcurrentEditError

from .errors import (CaseNotCreatedError, CaseNotFoundError, OperationNotFoundError,
                     RevisionConflictError, UndoNotAllowedError,
                     PreconditionFailedError, ValidationFailedError)
from .field_adapters import build_entity_adapters, coerce_for_apply, read_value, values_equal
from .geometry_settle import GROUPS
from .field_metadata import (MESH_FINGERPRINT, MESH_STAGE_ENGINE_STAGES, earliest_stage,
                             expand_fingerprints, stales)
from .fields import READ_ONLY_COLLECTIONS, REGISTRY as FIELD_REGISTRY
from .operations import (
    OperationKind, build_operation_registry, refuse_other_than_objects)
from .presentation import PresentationOperations, PresentationState
from .read_only import refuse_write
from .results import OperationResult
from .session import CaseSession, case_path_errors
from .typed_values import refuse_while_putting_back
from .vertical_slice import VerticalSliceOperations
from .surface_intent_api import (pop_intent_fields, read_only_operation,
                                 screen_cfd_type, screen_pair_coupling,
                                 screen_pair_form)

logger = logging.getLogger(__name__)


#: Collections whose rows carry a stable prepared-geometry scope token. Every
#: engine registers its scoped collections here so the scope check stays in one
#: place rather than being restated per engine.
_SCOPED_COLLECTIONS = frozenset({
    'geometry.interface_pairs',
    'gmsh.size_fields.controls',
    'gmsh.curve_controls.controls',
    'gmsh.volume_controls.controls',
    'gmsh.periodic_pairs.controls',
})

#: The subset of those scoped to volume regions rather than surface groups.
_REGION_SCOPED_COLLECTIONS = frozenset({'gmsh.volume_controls.controls'})


#: DP-6678, DP-7864. What the undo history calls a row of these tables, as
#: the Edit menu reads it ("Undo edit periodic pair", beside "Undo edit
#: surface"). A new collection gets its word here.
_ROW_WORDS = {
    'geometry.items': 'geometry',
    'geometry.interface_pairs': 'pair',
    'geometry.surface_relations': 'surface relation',
    'regions.items': 'region',
    'base_grid.vertices': 'vertex',
    'base_grid.blocks': 'block',
    'base_grid.edges': 'curved edge',
    'base_grid.patches': 'base grid patch',
    'base_grid.merge_pairs': 'merge pair',
    'meshing.castellation.surface_refinements': 'surface refinement',
    'meshing.castellation.volume_refinements': 'volume refinement',
    'meshing.castellation.feature_bands': 'feature-edge band',
    'meshing.castellation.volume_bands': 'volume band',
    'meshing.castellation.exclude_points': 'excluded point',
    'meshing.layers.groups': 'layer group',
    'gmsh.size_fields.controls': 'size field',
    'gmsh.surface_sizes.controls': 'surface size',
    'gmsh.curve_controls.controls': 'curve control',
    'gmsh.volume_controls.controls': 'volume control',
    'gmsh.periodic_pairs.controls': 'periodic pair',
}


def row_action(verb: str, collection_id: str) -> str:
    """The history label of a row created, edited or removed."""
    return f'{verb} {_ROW_WORDS.get(collection_id, collection_id)}'


def patch_action(field_ids) -> str:
    """The history label of a settings change: the setting, or how many.

    DP-7864. The project feature angle writes the places that follow it, and
    is called by its own name.
    """
    names = tuple(field_ids)
    if 'mesh.feature_angle' in names:
        names = ('mesh.feature_angle',)
    if len(names) != 1:
        return f'edit {len(names)} settings'
    title = str(FIELD_REGISTRY.get(names[0]).title or 'setting')
    if not title[:2].isupper():
        title = title[:1].lower() + title[1:]
    return f'edit {title}'


#: Plan 49 SR3. The two forms a periodic pair is edited through; each
#: edit is carried into its ``surfaceRelations`` record before it commits.
_PERIODIC_FORM_COLLECTIONS = frozenset({'geometry.interface_pairs',
                                        'gmsh.periodic_pairs.controls'})


def _preview_asked(command: Command) -> bool:
    """DP-9559. Preview of the shape dialog: draw it and store nothing."""
    asked = command.parameters.get('preview')
    if asked is not None and not isinstance(asked, bool):
        raise ValidationFailedError('preview must be true or false', details={
            'parameter': 'preview', 'preview': asked})
    return bool(asked)


def _draw_shape(session, row) -> bool:
    draw = getattr(session, 'draw_shape', None)
    return bool(draw(row)) if callable(draw) else False


def _shape_previewed(session, command: Command, data, key) -> OperationResult:
    row = data.getElement('geometry', key)
    if str(row.value('gType')) != 'volume':
        raise ValidationFailedError(
            'preview draws a shape: a box, a cylinder, a sphere, a plane, a '
            'disk or a plate')
    return _previewed(session, command, _draw_shape(session, row))


def _previewed(session, command: Command, drawn: bool) -> OperationResult:
    """``drawn`` is false without a window, and when the drawing went."""
    return OperationResult(
        'accepted', command.operation, session.revisions,
        payload={'preview': True, 'drawn': drawn, 'stored': False})


def _relate_periodic_edit(session, collection_id: str, data,
                          source: str) -> None:
    """Carry a periodic pair edit into its relation; refuse or measure it.

    Plan 49 SR3 (DP-5830, DP-5833, DP-5834). See
    ``core/geometry/periodic_relations.py``. A side that is already a region
    interface, a baffle or a side of another pair is refused with the
    surface, the reason and the remedy; the pair is measured on the prepared
    geometry and the verdict stored on the relation.
    """
    if collection_id not in _PERIODIC_FORM_COLLECTIONS:
        return
    from foammesh.core.geometry import PreparedGeometryStore
    from foammesh.core.geometry.periodic_relations import (
        PeriodicSideConflict, relate_periodic_edit)
    prepared = None
    try:
        current = PreparedGeometryStore(session.case_path).current()
        prepared = current.to_dict() if current is not None else None
    except (OSError, ValueError, TypeError):
        prepared = None
    try:
        relate_periodic_edit(data.data(), source, prepared)
    except PeriodicSideConflict as conflict:
        details = conflict.conflict
        raise ValidationFailedError(str(conflict), details={
            'collection': collection_id,
            'error': 'periodic_side_conflict',
            'surface': details['surface'], 'pair': details['pair'],
            'reason': details['reason'], 'remedy': details['remedy'],
        }) from conflict


def write_surface_edit(data, keys, edit) -> list:
    """Plan 49 SR8. Write a role edit as the surface tab does; return the
    surfaces it touched (their issues are read after the commit)."""
    from .surface_intent_api import write
    return list(write(data, keys, edit).affected)


def _with_surface_issues(session, result, affected):
    """Plan 49 SR8. Add ``surface_issues`` -- what the surface tab shows
    under its controls after OK -- to a role edit's result."""
    if affected is None:
        return result
    from foammesh.db import surface_authoring
    from .surface_intent_api import issue_dicts
    document = session.state.checkout().data()
    payload = dict(result.payload)
    payload['surface_issues'] = issue_dicts(
        surface_authoring.all_issues(document, affected))
    return replace(result, payload=payload)


def _scope_is_unused(collection_id: str, normalized: dict) -> bool:
    """True for a row whose kind takes no geometric scope (DP-665).

    Only an analytic size field -- Box, Ball, Cylinder, Frustum, MathEval --
    is placed by its own numbers rather than by a surface group, the same
    rule `SizeFieldControl.needs_scope` applies at plan time.
    """
    if collection_id != 'gmsh.size_fields.controls':
        return False
    from foammesh.core.gmsh.size_fields import ANALYTIC_KINDS
    return str(normalized.get('fieldType') or '') in ANALYTIC_KINDS


# The full AF2 semantic-ID -> storage-path map, generated from the schema.
FIELD_STORAGE = FIELD_REGISTRY.storage_map()


#: Plan 37 UF5. Collections a task's page edits but whose descriptor task
#: binds no field for them (a table page binds the rows, not the fields).
_SUPPLEMENTARY_COLLECTION_TASKS = {
    'gmsh': {
        'gmsh.size_fields.controls': 'gmsh.size_fields',
        'gmsh.surface_sizes.controls': 'gmsh.size_fields',
        'gmsh.curve_controls.controls': 'gmsh.curve_controls',
        'gmsh.volume_controls.controls': 'gmsh.volume_controls',
        'gmsh.periodic_pairs.controls': 'gmsh.periodic',
    },
    'snappy': {},
}

#: Plan 37 DP-1102. Storage paths no task's fields bind, yet a stage's
#: result was built from them. The farfield is one record both engines read
#: (edited from the Geometry page), so after publish an edit to it went
#: straight past the lock.
#:
#: DP-6484. The standoff and the three "Fine cells at" sides change the grid
#: blockMesh builds, but the Base grid page carries them as extra fields, not
#: as the task's declared ones (declaring them changes the workflow digest),
#: so a locked Base grid accepted a new standoff while it refused the cell size.
_SUPPLEMENTARY_PATH_TASKS = {
    'gmsh': {'gmsh/farfield': 'gmsh.describe_geometry',
             'mesh/sizePreset': 'gmsh.global_sizing'},
    'snappy': {'gmsh/farfield': 'snappy.domain_regions',
               'baseGrid/standoff': 'snappy.base_grid',
               'baseGrid/gradingFine': 'snappy.base_grid',
               'baseGrid/fineZone': 'snappy.base_grid',
               # DP-7352. The page of each step shows these too, and is
               # read-only once the step is locked.
               'mesh/sizePreset': 'snappy.base_grid',
               'snappyGeometry/triSurfaceDeclaration': 'snappy.domain_regions',
               'snappyGeometry/scale': 'snappy.domain_regions',
               'surfaceFeatures': 'snappy.surface_features',
               'snappyGeometry/gapDetection': 'snappy.castellation',
               'snappyGeometry/gapWidth': 'snappy.castellation',
               'snappyGeometry/tolerance': 'snappy.castellation',
               'snappyGeometry/maxTreeDepth': 'snappy.castellation',
               'snappyGeometry/minQuality': 'snappy.castellation',
               'addLayers/firstLayerMode': 'snappy.layers',
               'addLayers/firstLayerHeight': 'snappy.layers',
               'addLayers/firstLayerExpansionRatio': 'snappy.layers',
               'addLayers/firstLayerCount': 'snappy.layers'},
}

#: Plan 37 UF5 DP-1063. The geometry and region lists are no one page's
#: fields -- no task binds them -- yet every stage's result was made from
#: them, so an edit to either went straight past the lock. Each list maps to
#: the tasks that consume it, first choice first: the first of them that is
#: locked names the refusal (a Gmsh volume page left at its defaults is not
#: published, and its regions were still meshed under the geometry step). A
#: few leaves map to the one stage that reads them.
#:
#: DP-7925. A name is the patch or zone name the mesh was written with, and
#: nothing writes a later one into it: it locks with the mesh (`_RUN_LOCKED`).
#:
#: DP-6539. The top-level ``surfaceRelations`` (Plan 49 SR1) and the legacy
#: ``interfacePairs`` lists are no page's fields either, and both meshers read
#: them: snappy cuts the faceZones, baffles and cellZones of a relation at
#: Castellation (the stage fingerprint carries ``surfaceRelations``), and the
#: Gmsh job carries the interface pairs and lowers the periodic relations into
#: its periodic section. Each locks under that consumer; on Gmsh the Periodic
#: step first, as the Periodic page's own pairs do, else the geometry step
#: (as the regions fall back to it when the volume page was left alone).
_ITEM_LOCKS = {
    'snappy': {
        'roots': {'geometry': ('snappy.domain_regions',),
                  'region': ('snappy.domain_regions',),
                  'surfaceRelations': ('snappy.castellation',),
                  'interfacePairs': ('snappy.castellation',)},
        'leaves': {'geometry': {'castellationGroup': ('snappy.castellation',),
                                'layerGroup': ('snappy.layers',),
                                'slaveLayerGroup': ('snappy.layers',)}},
    },
    'gmsh': {
        'roots': {'geometry': ('gmsh.describe_geometry',),
                  'region': ('gmsh.volume_controls', 'gmsh.describe_geometry'),
                  'surfaceRelations': ('gmsh.periodic',
                                       'gmsh.describe_geometry'),
                  'interfacePairs': ('gmsh.periodic',
                                     'gmsh.describe_geometry')},
        'leaves': {},
    },
}

#: DP-7925. Leaves only a run locks. Finishing the step with Proceed, before
#: any mesh, does not: the Gmsh pages name boundaries after it (`entity_panel`).
#: DP-8655. Nor, on Gmsh, the snappyHexMesh group of a surface: Gmsh reads none,
#: and Apply on Sizing makes them for a later change of mesher.
_GROUP_LEAVES = ('castellationGroup', 'layerGroup', 'slaveLayerGroup')
_RUN_LOCKED = {'snappy': {'geometry': ('name',)},
               'gmsh': {'geometry': ('name', *_GROUP_LEAVES)}}
#: DP-8759. Of these, the leaves of the geometry the mesher does not read:
#: no step of its mesh is out of date when Undo takes one back.
_NOT_READ = {'gmsh': _GROUP_LEAVES}


def _item_lock_task(engine_id: str, changed: str, locked):
    """The locked task an item-list path is refused under; ``None`` when it
    is exempt or nothing it feeds is locked, ``_UNMATCHED`` when the path is
    not in the geometry or region lists."""
    rules = _ITEM_LOCKS.get(engine_id)
    parts = str(changed).strip('/').split('/')
    if not rules or parts[0] not in rules['roots']:
        return _UNMATCHED
    leaves = rules['leaves'].get(parts[0], {})
    candidates = (leaves[parts[2]] if len(parts) > 2 and parts[2] in leaves
                  else rules['roots'][parts[0]])
    if len(parts) > 2 and parts[2] in _RUN_LOCKED.get(
            engine_id, {}).get(parts[0], ()):
        locked = getattr(locked, 'published', locked)
    return next((task for task in candidates if task in locked), None)


_UNMATCHED = object()

#: DP-6678. A relation kept in step with a pair of the Gmsh Periodic page
#: (its ``legacySource`` is under this root) is that page's input, as the
#: pair is. MEASURED live 2026-12-08, fixture ``sector`` walked to Periodic:
#: OK on the pair's row answered "Describe geometry is locked because it has
#: run", because Proceed had locked Geometry seven steps earlier (Plan 43
#: LY9) and the relation fell back to it (DP-6539). The page could change no
#: pair in any walk. Such a relation locks with the Periodic step, or with
#: the mesh that was made from it.
_PERIODIC_PAGE_SOURCE = 'gmsh/periodicPairs/'
_PERIODIC_PAGE_TASKS = ('gmsh.periodic', 'gmsh.compute')


#: DP-9054. A periodic pair of the Geometry page: the row and the relation
#: that mirrors it. It joins two prepared surfaces, so on Gmsh it can only be
#: made after Geometry is finished, and Proceed had locked the step by then.
#: Only a mesh made from the pairs locks one.
_GEOMETRY_PAIR_ROOT = 'interfacePairs'
#: The steps whose published result holds such a pair.
_GEOMETRY_PAIR_MESHED = ('gmsh.periodic', 'gmsh.describe_geometry',
                         'gmsh.compute')


def periodic_pairs_open(session) -> bool:
    """DP-9054. Whether the periodic pairs of a locked Geometry page can
    still be changed: the workflow is one that locks them with the mesh only,
    and no run has made one. The page asks this before it shuts them."""
    found = _locked_tasks_of(session)
    if found is None:
        return False
    _engine_id, descriptor, locked = found
    steps = {getattr(task, 'task_id', None) for task in descriptor.tasks}
    if not steps.intersection(_PERIODIC_PAGE_TASKS):
        return False
    meshed = getattr(locked, 'published', locked)
    return not any(task in meshed for task in _GEOMETRY_PAIR_MESHED)


def _periodic_pair_lock(descriptor, changed: str, data, locked):
    """The locked task that holds *changed*, where it is in a periodic pair;
    ``None`` when none does, ``_UNMATCHED`` when it is in no periodic pair.

    The pair is one on both sides of the edit, where it is on both. Asked of
    the workflow, not of the engine's name: only a workflow that has the
    Periodic page's step locks a pair with it."""
    parts = str(changed).strip('/').split('/')
    steps = {getattr(task, 'task_id', None)
             for task in (getattr(descriptor, 'tasks', None) or ())}
    if (not steps.intersection(_PERIODIC_PAGE_TASKS) or len(parts) < 2
            or parts[0] not in ('surfaceRelations', _GEOMETRY_PAIR_ROOT)
            or str(getattr(data, '_base', '') or '').strip('/')):
        return _UNMATCHED
    pairs = []
    for held in (getattr(data, '_baseline', None),
                 getattr(data, '_content', None)):
        rows = held.get(parts[0]) if isinstance(held, dict) else None
        if not isinstance(rows, dict):
            continue
        for key, row in rows.items():
            if str(key) == parts[1] and isinstance(row, dict):
                pairs.append(row)

    def text(row, key):
        value = row.get(key)
        return str(getattr(value, 'value', value) or '')

    if not pairs:
        return _UNMATCHED
    if parts[0] == 'surfaceRelations':
        sources = [text(row, 'legacySource') for row in pairs]
        if all(item.startswith(_PERIODIC_PAGE_SOURCE) for item in sources):
            return next((task for task in _PERIODIC_PAGE_TASKS
                         if task in locked), None)
        mine = all(item.startswith(_GEOMETRY_PAIR_ROOT + '/')
                   for item in sources) and all(
            text(row, 'kind') == 'periodic' for row in pairs)
    else:
        mine = all(text(row, 'coupling') == 'cyclic' for row in pairs)
    if not mine:
        return _UNMATCHED
    meshed = getattr(locked, 'published', locked)
    return next((task for task in _GEOMETRY_PAIR_MESHED if task in meshed),
                None)


def _changed_geometry_files(session, data) -> list:
    """Geometry surfaces (``_files``) a working copy added or replaced.

    A checkout shares the VTK objects, so a surface the copy did not touch is
    the same object in both; anything else is a new or re-cut surface.
    """
    # DP-7234. Asked of the copy itself: one repaired in the case since the
    # copy was taken differs too, and that is not this copy's change.
    changed = getattr(data, 'changedFiles', None)
    if callable(changed):
        return sorted(f'_files/geometry/{key}'
                      for key in changed().get('geometry') or {})
    mine = (getattr(data, '_files', None) or {}).get('geometry') or {}
    theirs = (getattr(session.state.db, '_files', None) or {}).get('geometry') or {}
    return sorted(f'_files/geometry/{key}' for key, value in mine.items()
                  if theirs.get(key) is not value)


def _referenced_geometry_ids(session) -> set[str]:
    """Artifact ids the project tree's geometry rows stand for (DP-1211)."""
    try:
        rows = session.state.db.getElements(
            'geometry', lambda _key, row: bool(row.get('geometryId')))
    except Exception:  # noqa: BLE001 - no tree, nothing to follow
        return set()
    return {str(row.value('geometryId')) for row in rows.values()}


def _geometry_table(content) -> dict:
    """``{key: row}`` of the ``geometry`` table of a case document."""
    return {str(key): row for key, row in
            ((content or {}).get('geometry') or {}).items()
            if isinstance(row, dict)}


def _geometry_parts(session) -> dict[str, list]:
    """Which boundaries of which file the surface list names (DP-7690)."""
    from foammesh.core.geometry.removal import references
    try:
        return references(_geometry_table(session.state.db.data()))
    except Exception:  # noqa: BLE001 - no tree, nothing to follow
        return {}


def _parts_to_remove(session, data) -> dict | None:
    """What the working copy *data* deletes from files that stay (DP-7690).

    ``{geometry id: (rows before, rows after)}``, or ``None`` when every file
    goes whole or not at all.
    """
    if getattr(data, '_base', '') or not isinstance(
            getattr(data, '_baseline', None), dict):
        return None
    was, now = _geometry_table(data._baseline), _geometry_table(data.data())
    gone = {key for key, row in was.items()
            if row.get('geometryId') and key not in now}
    if not gone:
        return None
    held = _geometry_table(session.state.db.data())
    left = {**{key: row for key, row in held.items() if key not in gone},
            **{key: row for key, row in now.items() if key not in was}}

    def named(rows, geometry_id):
        return {str(row.get('patchUuid') or key) for key, row in rows.items()
                if str(row.get('geometryId')) == geometry_id
                and (row.get('patchUuid')
                     or str(row.get('gType')) == 'volume')}

    files = {str(held[key].get('geometryId')) for key in gone if key in held}
    staying = {str(row.get('geometryId')) for row in left.values()}
    changed = {geometry_id: (held, left) for geometry_id in files & staying
               if named(held, geometry_id) - named(left, geometry_id)}
    return changed or None


def _take_parts_out(session, data, parts: dict) -> list[dict]:
    """Write each file of *parts* without what was deleted from it.

    Nothing is current yet, so a CAD solid that cannot be taken apart leaves
    the case as it was. The rows of a boundary that also closes a body that
    stays are put back into *data*, over the part that stays.
    """
    from foammesh.core.geometry import GeometryArtifactStore, removal
    from foammesh.core.geometry.cad.worker_client import CadWorkerError

    def volumes(rows, geometry_id):
        return {key: str(row.get('regionUuid') or '')
                for key, row in rows.items()
                if str(row.get('geometryId')) == geometry_id
                and str(row.get('gType')) == 'volume'}

    store, changes = GeometryArtifactStore(session.case_path), []
    for geometry_id, (held, left) in sorted(parts.items()):
        stay, had = volumes(left, geometry_id), volumes(held, geometry_id)
        try:
            change = store.part_removed(
                geometry_id, removal.references(held).get(geometry_id) or [],
                removal.references(left).get(geometry_id) or [], stay,
                {key: uuid for key, uuid in had.items() if key not in stay},
                removal.rows_removed(held, left, geometry_id))
        except (OSError, ValueError, CadWorkerError) as error:
            raise PreconditionFailedError(
                f'Nothing was deleted: {error}', details={
                    'geometry_id': geometry_id,
                    'error': 'part_not_removed'}) from error
        if change is None:
            continue
        removal.keep_rows(data, held, change['after'], change['stays'])
        changes.append(change)
    return changes


def _record_parts(session, changes: list[dict], before: dict) -> None:
    """Make what :func:`_take_parts_out` wrote current, after the commit."""
    from foammesh.core.geometry import GeometryArtifactStore

    after = _geometry_parts(session)
    for change in changes:
        geometry_id = str(change['after']['geometry_id'])
        change['had'] = before.get(geometry_id) or []
        change['has'] = after.get(geometry_id) or []
    if changes:
        GeometryArtifactStore(session.case_path).record_parts(changes)


def _follow_history(session, before: set[str]) -> None:
    """The geometry store after one step back or forward."""
    _sync_geometry_store(session, before)
    if getattr(session, 'read_only', False):
        return
    from foammesh.core.geometry import GeometryArtifactStore
    try:
        GeometryArtifactStore(session.case_path).follow_parts(
            _geometry_parts(session))
    except (OSError, ValueError):
        logger.warning('the geometry store could not follow the tree in %s',
                       session.case_path, exc_info=True)


def _sync_geometry_store(session, before: set[str]) -> None:
    """Bring the artifact store into line with the tree after a change.

    DP-1211. Removing a geometry, on the page or through `geometry.delete`,
    edited the tree and left the artifact store holding the entry, so the
    readiness report, the geometry fingerprint and the next prepared
    revision went on carrying a geometry the user had removed. An id the
    change stopped referencing is removed from the store; one it started
    referencing again -- an undo of the removal, or a redo of the import --
    is restored. An id only some rows dropped is still referenced and stays,
    and an entry no row has ever named (a headless import) is untouched,
    because only a change in reference moves anything.
    """
    after = _referenced_geometry_ids(session)
    gone, back = before - after, after - before
    if not (gone or back) or getattr(session, 'read_only', False):
        return
    from foammesh.core.geometry import GeometryArtifactStore
    try:
        store = GeometryArtifactStore(session.case_path)
        if gone:
            store.remove(gone)
        if back:
            store.restore(back)
    except (OSError, ValueError):
        logger.warning('the geometry store could not follow the tree in %s',
                       session.case_path, exc_info=True)


def _settle_removed_geometry(session) -> None:
    """At open, drop what no undo can bring back (DP-1268).

    Undo history starts empty with the session, so a removed geometry the
    opened tree does not name can never return; its folder goes. One the
    tree still names (closed without saving) is put back. While unsaved
    changes are waiting to be restored or discarded the tree on disk is not
    the one the user will work on, so nothing is touched until a later open.
    """
    autosave = getattr(session, 'autosave', None)
    try:
        if autosave is not None and autosave.pending_recovery() is not None:
            return
    except Exception:  # noqa: BLE001 - an unreadable journal: leave the store
        return
    from foammesh.core.geometry import GeometryArtifactStore
    try:
        store = GeometryArtifactStore(session.case_path)
        result = store.settle_removed(_referenced_geometry_ids(session))
        store.settle_parts(_geometry_parts(session))
    except (OSError, ValueError):
        logger.warning('removed geometry could not be settled in %s',
                       session.case_path, exc_info=True)
        return
    if result['purged'] or result['restored']:
        logger.info('removed geometry settled in %s: %d purged, %d restored',
                    session.case_path, len(result['purged']),
                    len(result['restored']))


def _mend_orphan_surfaces(session) -> None:
    """At open, put right surfaces whose volume is gone (DP-7278).

    Deleting a volume over the API used to leave its surfaces behind, and the
    Geometry page could not show the case again. Not a step of the user's, so
    it is no undo step; it is saved, and the Console says what was done. While
    unsaved changes are waiting to be restored nothing is touched, as above.
    """
    if getattr(session, 'read_only', False):
        return
    autosave = getattr(session, 'autosave', None)
    try:
        if autosave is not None and autosave.pending_recovery() is not None:
            return
        db = session.state.db
        rows = db.data().get('geometry') or {}
        parents = {str(row.get('volume')) for row in rows.values()
                   if row.get('volume') not in (None, '')}
        if parents <= {str(key) for key in rows}:
            return
        from foammesh.core.geometry.rows import settle_orphan_surfaces
        data = session.state.checkout()
        kept, removed = settle_orphan_surfaces(data)
        db.commit(data)
        session._configuration_cache = None

        def listed(names):
            more = f' and {len(names) - 10} more' if len(names) > 10 else ''
            return ', '.join(names[:10]) + more
        note = 'Geometry: some surfaces belonged to a volume that was deleted.'
        if kept:
            note += f' Kept as surfaces of their own: {listed(kept)}.'
        if removed:
            note += f' Removed: {listed(removed)}.'
        db.loadNotes.append(note)
        logger.info('%s (%s)', note, session.case_path)
        db.save()
    except Exception:  # noqa: BLE001 - never block opening a case
        logger.warning('surfaces without a volume could not be settled in %s',
                       session.case_path, exc_info=True)


#: Plan 40 UXD9 (#54), found by the round-2 guided walk. The Gmsh quality
#: gate's limits are edited on Quality, which is after the mesh exists, so
#: the page that shows them cannot also be a page whose lock refuses them:
#: the walk's press on Quality was refused with "Generate is locked" and the
#: reader was left on a row that said their edits were not saved. On Gmsh
#: these limits stale the quality report only (``invalidates_for('gmsh')``),
#: they are not inputs the mesh on disk was made from, so they hold no lock.
_UNLOCKED_FIELDS = {
    'gmsh': frozenset((
        'gmsh.compute.quality_type', 'gmsh.compute.min_quality',
        'gmsh.compute.allowed_fraction', 'gmsh.compute.allowed_count',
        'gmsh.compute.hard_floor', 'gmsh.compute.extra_limits')),
}

_LOCK_PATHS: dict = {}


def _lock_paths(descriptor) -> tuple:
    """``(storage path, task id)`` for every input a task's result consumed."""
    key = (descriptor.engine_id, descriptor.digest)
    cached = _LOCK_PATHS.get(key)
    if cached is not None:
        return cached
    collections = FIELD_REGISTRY.collections
    pairs = []
    unlocked = _UNLOCKED_FIELDS.get(descriptor.engine_id, frozenset())
    for task in descriptor.ordered_tasks():
        for binding in task.fields:
            if binding.field_id in unlocked:
                continue
            if binding.field_id in FIELD_STORAGE:
                pairs.append((FIELD_STORAGE[binding.field_id], task.task_id))
            elif binding.field_id in collections:
                pairs.append((collections[binding.field_id].storage_path, task.task_id))
    for collection_id, task_id in _SUPPLEMENTARY_COLLECTION_TASKS.get(
            descriptor.engine_id, {}).items():
        if collection_id in collections:
            pairs.append((collections[collection_id].storage_path, task_id))
    pairs.extend(_SUPPLEMENTARY_PATH_TASKS.get(descriptor.engine_id, {}).items())
    # Plan 37 UF15. A field this engine reads at an earlier stage than the
    # task that shows it -- snappy's mesh-quality limits, set on Quality but
    # read by Snap and Layers -- is also an input of that stage's result.
    stage_tasks = {task.engine_stage: task.task_id
                   for task in descriptor.ordered_tasks() if task.engine_stage}
    for field_id, storage in FIELD_STORAGE.items():
        if field_id not in FIELD_REGISTRY:
            continue
        field = FIELD_REGISTRY.get(field_id)
        if not any(name == descriptor.engine_id
                   for name, _ in field.invalidates_by_engine):
            continue
        stage = earliest_stage(field.invalidates_for(descriptor.engine_id))
        task_id = stage_tasks.get(MESH_STAGE_ENGINE_STAGES.get(stage))
        if task_id is not None:
            pairs.append((storage, task_id))
    cached = tuple((path.strip('/'), task_id) for path, task_id in pairs)
    _LOCK_PATHS[key] = cached
    return cached


def _changed_paths(data) -> list:
    """The full storage paths a working copy changed, relative to the db root."""
    from foammesh.support.simple_db.simple_db import _diffLeaves
    base = str(getattr(data, '_base', '') or '').strip('/')
    leaves = _diffLeaves(data._schema, data._baseline, data._content)
    paths = []
    for leaf in leaves:
        leaf = str(leaf).strip('/')
        paths.append(f'{base}/{leaf}' if base and leaf else (base or leaf))
    return paths


#: DP-8652. The two pages before the mesher's own. Proceed locks them, and no
#: task holds what they set until a later step is finished, so a page that took
#: no edit left the store open. What is changed on Geometry, by storage path;
#: what is only for a later page (a group, a name) is not held here.
_GEOMETRY_PAGE_PATHS = ('geometry', 'gmsh/farfield')
_LATER_PAGE_LEAVES = frozenset(('name', *_GROUP_LEAVES))
#: The operations the Preparation page makes on the geometry: Geometry being
#: finished does not refuse them, Preparation being finished does.
_PREPARATION_OPERATIONS = frozenset({
    'geometry.repair', 'geometry.repair.apply', 'geometry.repair.rollback',
    'geometry.wrap.apply', 'geometry.split_interfaces',
    'geometry.patches.merge', 'geometry.patches.split',
    'geometry.patches.split_by_angle',
    'geometry.prepared.create', 'geometry.prepared.select'})


def _finished_page(session, step_id: str, paths) -> dict:
    """DP-8652. ``{step_id: paths}`` when Proceed locked that setup page and
    *paths*, which it sets, are changed; else nothing."""
    if not paths:
        return {}
    try:
        document = json.loads(
            (Path(session.case_path) / 'foammesh' / 'workflow'
             / 'completion-locks.json').read_text(encoding='utf-8'))
        held = step_id in document['locked']
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not held:
        return {}
    # DP-8759. As the step bar says it: not while the page is out of date.
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    try:
        store = EngineTaskStateStore(session.case_path, ENGINE_REGISTRY.get(
            _session_engine(session)).workflow_descriptor())
        held = step_id in store.completion_locked_steps()
    except (OSError, ValueError, LookupError, AttributeError):
        logger.debug('the state of the page was not read', exc_info=True)
    return {step_id: list(paths)} if held else {}


def _refuse_hits(session, found, hits: dict, pages: dict) -> None:
    """Refuse a change that the steps of *hits* hold and the finished setup
    pages of *pages*, both ``{step: paths}``.

    DP-8680. One refusal for both, that names what has to be opened. A task
    was named alone while Geometry was finished as well: its unlock opened
    Preparation only, and the same change was refused again.
    """
    if pages:
        # Unlock of a setup page opens every step after it: the first one of
        # them is all there is to unlock.
        from foammesh.core.workflow.task_state_store import (
            SETUP_STEPS, SETUP_TITLES)
        first = next(step for step in SETUP_STEPS if step in pages)
        locked = found[2] if found is not None else ()
        raise _locked_error(
            _session_engine(session) if found is None else found[0],
            [first], [SETUP_TITLES[first]],
            locked_reason(hits, getattr(locked, 'published', locked),
                          session.case_path),
            [*hits.values(), *pages.values()])
    if found is not None:
        engine_id, descriptor, locked = found
        _raise_locked(engine_id, descriptor, hits,
                      getattr(locked, 'published', None), session.case_path,
                      store=getattr(locked, 'store', None))


def _geometry_page_paths(data) -> list:
    """What the working copy *data* changed that the Geometry page sets."""
    found = []
    for path in _changed_paths(data):
        parts = path.split('/')
        if len(parts) > 2 and parts[0] == 'geometry' \
                and parts[2] in _LATER_PAGE_LEAVES:
            continue
        if any(path == root or path.startswith(root + '/')
               for root in _GEOMETRY_PAGE_PATHS):
            found.append(path)
    return found


def _rows_of_an_import(session, data) -> tuple:
    """DP-8654. What *data* adds to list a geometry the case already holds.

    ``geometry.import`` stores the geometry and the window writes its rows a
    moment later. That lists what the finished page has; it changes nothing.
    Returns the storage paths of those rows and of their surfaces."""
    was = (getattr(data, '_baseline', None) or {}).get('geometry') or {}
    now = (getattr(data, '_content', None) or {}).get('geometry') or {}
    if str(getattr(data, '_base', '') or '').strip('/') or not all(
            isinstance(rows, dict) for rows in (was, now)):
        return ()
    listed = {str(row.get('geometryId') or '') for row in was.values()}
    added = {str(key): row for key, row in now.items() if key not in was
             and str(row.get('geometryId') or '') not in listed}
    if not added:
        return ()
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.store import STAND_IN
    try:
        stored = {str(entry.get('geometry_id')) for entry in
                  GeometryArtifactStore(session.case_path).entries()
                  if not entry.get(STAND_IN)}
    except (OSError, ValueError):
        return ()
    found = []
    for key, row in added.items():
        if str(row.get('geometryId')) in stored:
            found.append(f'geometry/{key}')
            if row.get('path'):
                found.append(f'_files/geometry/{row["path"]}')
    return tuple(found)


def refuse_locked_edit(session, data) -> None:
    """Plan 37 UF5 DP-1040. Refuse an edit to a locked task's mesh inputs.

    The lock is the facade's, not the widgets': the GUI's page commits, the
    CLI's patches and a connected program's collection edits all arrive here, and a task
    whose published result the edit would silently contradict refuses it with
    a typed error that names the task and the way out (unlock).
    """
    def changes(paths) -> list:
        """*paths* without the rows of a geometry that is only listed now."""
        listed = _rows_of_an_import(session, data) if paths else ()
        return [path for path in paths if not any(
            path == row or path.startswith(row + '/') for row in listed)]

    found, hits, pages = _locked_tasks_of(session), {}, {}
    if found is not None:
        hits = {task: left for task, paths in _locked_hits(
            session, data, *found).items() if (left := changes(paths))}
    if (Path(session.case_path) / 'foammesh' / 'workflow'        # DP-8652
            / 'completion-locks.json').is_file():
        pages = {**_finished_page(session, 'setup.geometry',
                                  changes(_geometry_page_paths(data))),
                 **_finished_page(session, 'setup.preparation', changes(
                     _changed_geometry_files(session, data)))}
    _refuse_hits(session, found, hits, pages)


def _ask_again(session, data) -> None:
    """DP-8012. A step left out and set again is wanted: the next run does it.

    Called with the working copy of an edit, before it is committed. Only a
    skip that went stale is ended so; a step that reads skipped is asked for
    on its page.
    """
    engine_id = _session_engine(session)
    tasks = (Path(session.case_path) / 'foammesh' / 'workflow'
             / f'{engine_id}-tasks.json')
    try:
        if not tasks.is_file() or '"left_out"' not in tasks.read_text(
                encoding='utf-8'):
            return
        from foammesh.core.engine.registry import ENGINE_REGISTRY
        from foammesh.core.workflow.task_state_store import EngineTaskStateStore
        descriptor = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
        store = EngineTaskStateStore(session.case_path, descriptor)
        left_out = store.left_out()
        changed = _changed_paths(data)
        asked = {task_id for path, task_id in _lock_paths(descriptor)
                 if task_id in left_out and any(
                     item == path or item.startswith(path + '/')
                     for item in changed)}
        if asked:
            store.ask_again(asked)
    except (OSError, ValueError, LookupError):
        logger.warning('the step left out could not be asked for again',
                       exc_info=True)


def _skipped_steps_set(session, command, data) -> tuple:
    """DP-8974. The steps the mesh was made without that *data* sets now.

    A step that was skipped holds no lock, so its settings can be changed
    under a finished mesh. The window's page then marks the step to run, which
    puts the mesh out of date; for every other caller nobody did.
    """
    if command.source in (CommandSource.GUI, CommandSource.SYSTEM):
        return ()
    from foammesh.core.engine.contracts import TaskState
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.workflow.task_state_store import _PUBLISHED_STATES
    engine_id = _session_engine(session)
    if engine_id not in ENGINE_REGISTRY.ids():
        return ()                       # no mesher chosen yet (DP-9553)
    try:
        descriptor = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
        store = stage_history.task_store(session, descriptor.engine_id)
        if store.document_texts()[0] is None:
            return ()
        graph, changed = store.load(), _changed_paths(data)
        waiting = store.waiting_tasks()
        if not any(graph.state(task.task_id) in _PUBLISHED_STATES
                   for task in descriptor.ordered_tasks()
                   if task.engine_stage):
            return ()
        # A surface is put in its layer group on the row of the surface.
        leaves = _ITEM_LOCKS.get(descriptor.engine_id, {}).get(
            'leaves', {}).get('geometry', {})
        rows = [task_id for parts in (item.split('/') for item in changed)
                if len(parts) > 2 and parts[0] == 'geometry'
                for task_id in leaves.get(parts[2], ())]
        return tuple(task_id for task_id in dict.fromkeys(
            [task_id for path, task_id in _lock_paths(descriptor) if any(
                item == path or item.startswith(path + '/')
                for item in changed)] + rows)
            if graph.state(task_id) is TaskState.SKIPPED
            # DP-8990. The check before it is judged, the run not recorded.
            or graph.state(task_id) is TaskState.READY and task_id in waiting)
    except (OSError, ValueError, LookupError):
        logger.warning('the skipped steps could not be read', exc_info=True)
        return ()


def _mark_skipped_steps_set(session, command, tasks) -> list:
    """Mark *tasks* to run, as their pages do. Called when the settings are
    committed: Undo of that step brings the states back with them."""
    if not tasks:
        return []
    before = stage_history._step_states(session)
    store = stage_history.task_store(session, _session_engine(session))
    graph, marked = store.load(), []
    for task_id in tasks:
        # One after another that was marked goes stale with it: it runs too.
        marked += (graph.configure(task_id).invalidated
                   if graph.is_runnable(task_id)
                   else graph.invalidate(task_id))
    store.save(graph)
    session.state.history.newest_moves_states(
        before, stage_history._step_states(session))
    stage_history.steps_changed(session, command.operation)
    return list(dict.fromkeys(marked))


def _locked_hits(session, data, engine_id, descriptor, locked) -> dict:
    """``{locked task: [changed paths]}`` of the settings *data* changed."""
    hits: dict = {}
    for changed in _changed_paths(data):
        item_task = _item_lock_task(engine_id, changed, locked)
        if item_task not in (None, _UNMATCHED):
            pair_task = _periodic_pair_lock(descriptor, changed, data, locked)
            if pair_task is not _UNMATCHED:
                item_task = pair_task
        if item_task is not _UNMATCHED:
            if item_task is not None:
                hits.setdefault(item_task, []).append(changed)
            continue
        for path, task_id in _lock_paths(descriptor):
            if task_id not in locked:
                continue
            if (changed == path or changed.startswith(path + '/')
                    or path.startswith(changed + '/')):
                hits.setdefault(task_id, []).append(changed)
    surfaces = _changed_geometry_files(session, data)
    geometry_task = _item_lock_task(engine_id, 'geometry', locked)
    if surfaces and geometry_task not in (None, _UNMATCHED):
        hits.setdefault(geometry_task, []).extend(surfaces)
    return hits


def settings_of_locked_steps(session):
    """The settings to compare a move with; ``None`` when no step is locked."""
    if _locked_tasks_of(session) is None:
        return None
    return session.state.db.snapshot()


def _not_read(engine_id: str, path: str) -> bool:
    parts = str(path).strip('/').split('/')
    return (len(parts) == 3 and parts[0] == 'geometry'
            and parts[2] in _NOT_READ.get(engine_id, ()))


def stale_steps_moved_past(session, before, *, geometry: bool = False) -> list:
    """DP-7353. Mark stale the locked steps whose settings Undo or Redo moved.

    An edit of a locked step is refused, so a move can only reach one by
    going past the run that locked it: the first mesh of a case is no step of
    the history. *before* is :func:`settings_of_locked_steps` from before one
    step was taken; ``geometry`` says the step moved the geometry files too.
    Returns the steps marked.
    """
    found = _locked_tasks_of(session) if before is not None else None
    if found is None:
        return []
    engine_id, descriptor, locked = found
    db = session.state.db
    moved = SimpleNamespace(_base='', _schema=db._schema, _baseline=before,
                            _content=db._content)
    hits = {task: paths for task, paths in _locked_hits(
        session, moved, engine_id, descriptor, locked).items()
        if any(not _not_read(engine_id, path) for path in paths)}
    if geometry:
        task_id = _item_lock_task(engine_id, 'geometry', locked)
        if task_id not in (None, _UNMATCHED):
            hits.setdefault(task_id, []).append('geometry')
    if not hits:
        return []
    from foammesh.core.engine.contracts import TaskState
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    store = EngineTaskStateStore(session.case_path, descriptor)
    graph = store.load()
    held = store.held_tasks(graph)
    marked = [stale for task_id in hits
              for stale in graph.invalidate(task_id, include_self=True)]
    for task_id in held:
        if task_id in hits and task_id not in marked:           # DP-8990
            graph._state[task_id] = TaskState.STALE
            marked.append(task_id)
    if marked:
        store.save(graph)
    return marked


def refuse_locked_items(session, root: str, *, operation: str = '') -> None:
    """Plan 37 UF5 DP-1063. Refuse an operation that rewrites the geometry
    (``root='geometry'``) or the regions (``'region'``) of a locked case.

    For the operations that change the geometry artifacts on disk -- import,
    repair, wrap, split, patch cuts -- before they write anything, since
    there is no working copy to diff once the artifact store has changed.
    """
    found = _locked_tasks_of(session)
    paths = [f'{root} ({operation})' if operation else root]
    hits, pages = {}, {}
    if found is not None:
        task_id = _item_lock_task(found[0], root, found[2])
        if task_id not in (None, _UNMATCHED):
            hits = {task_id: paths}
    if root == 'geometry':                                      # DP-8652
        pages = _finished_page(
            session, 'setup.preparation' if operation
            in _PREPARATION_OPERATIONS else 'setup.geometry', paths)
    _refuse_hits(session, found, hits, pages)


def prepares_again(session, parameters) -> bool:
    """DP-8653. Whether ``geometry.prepared.create`` only makes the prepared
    geometry anew that a finished Preparation stands for.

    A boundary named on a later page, or a mesher changed with its FoamCAD
    model, leaves it out of date with the page still locked. A run makes it
    again by itself; so may a pick or Build solid. Not while a mesh made from
    it is there, and not with another decision than as it is."""
    from foammesh.core.geometry import PreparedGeometryStore
    decision = ((parameters or {}).get('preparation') or {}).get(
        'decision', 'as_is')
    found = _locked_tasks_of(session)
    if decision != 'as_is' or (
            found is not None and getattr(found[2], 'published', None)):
        return False
    try:
        store = PreparedGeometryStore(session.case_path)
        return store.current() is None
    except (OSError, ValueError):
        return False


def locked_paths(session):
    """DP-7925. ``locked_by(storage path)``, for an operation that writes the
    settings of several steps and leaves the locked ones as they are: the
    tab of the locked step the path belongs to, or ``''``.

    DP-7972. The geometry and region lists are judged as
    :func:`refuse_locked_edit` judges them; left out here, the one such path
    refused all the others with it.
    """
    found = _locked_tasks_of(session)
    if found is None:
        return lambda _path: ''
    engine_id, descriptor, locked = found
    roots = [(path, task_id) for path, task_id in _lock_paths(descriptor)
             if task_id in locked]

    from foammesh.core.workflow.step_tabs import tab_title

    def locked_by(path) -> str:
        if not path:
            return ''
        task_id = _item_lock_task(engine_id, path, locked)
        if task_id is _UNMATCHED:
            task_id = next((task for root, task in roots if path == root
                            or path.startswith(root + '/')), None)
        return ('' if task_id is None
                else tab_title(descriptor, task_id, [path]))
    return locked_by


def locked_fields(session, field_ids) -> dict:
    """DP-8959. ``{field id: step}`` of the settings an edit would be refused
    for, by the tab of the locked step, as :func:`refuse_locked_edit` finds
    it: a finished Geometry page first, then the steps of the mesher."""
    from foammesh.core.workflow.task_state_store import SETUP_TITLES
    paths = {field_id: FIELD_STORAGE[field_id] for field_id in field_ids}
    on_page = [path for path in paths.values() if any(
        path == root or path.startswith(root + '/')
        for root in _GEOMETRY_PAGE_PATHS)]
    finished = _finished_page(session, 'setup.geometry', on_page)
    locked_by = locked_paths(session)
    found = {field_id: SETUP_TITLES['setup.geometry']
             if finished and path in on_page else locked_by(path)
             for field_id, path in paths.items()}
    return {field_id: step for field_id, step in found.items() if step}


def item_lock_task(session, root: str) -> str | None:
    """DP-6730. The locked task that refuses edits under ``root`` (``geometry``
    or ``region``), or ``None``.

    The Geometry page locks itself for its own step; a later step that holds
    the geometry (Domain & regions on snappyHexMesh, Describe geometry on
    Gmsh) refused the edit only once it was made. The page reads this to show
    the lock, and the unlock, before the edit.
    """
    found = _locked_tasks_of(session)
    if found is None:
        return None
    engine_id, _descriptor, locked = found
    task_id = _item_lock_task(engine_id, root, locked)
    return None if task_id in (None, _UNMATCHED) else str(task_id)


def _locked_tasks_of(session):
    """``(engine id, descriptor, locked task ids)``, or ``None`` when
    nothing is locked (or the case has no engine yet).

    This runs on the owner loop for every configuration edit, so the common
    case -- nothing ever published -- is answered from one directory listing
    before the engine registry and its workflow descriptor are touched (the
    AF1 owner-loop budget measured a 65-98 ms first edit when it was not).
    """
    workflow = Path(session.case_path) / 'foammesh' / 'workflow'
    if not (any(workflow.glob('*-publications.json'))
            or (workflow / 'completion-locks.json').is_file()):
        return None
    from foammesh.core.engine.registry import ENGINE_REGISTRY, configured_engine_id
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    try:
        engine_id = str(configured_engine_id(session.state.db)).strip().lower()
        descriptor = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
    except Exception:
        return None
    store = EngineTaskStateStore(session.case_path, descriptor)
    if not (store.publications_path.is_file()
            or store.completion_path.is_file()):
        return None
    held = store.held_tasks()                                   # DP-8990
    locked = _LockedTasks([*store.locked_tasks(), *held])
    if not locked:
        return None
    try:
        locked.published = frozenset([*store.published_locked_tasks(), *held])
    except Exception:                                   # noqa: BLE001
        locked.published = frozenset(locked)
    locked.store = store
    return engine_id, descriptor, locked


#: The fields that make a shape a cell zone, or move it.
_ZONE_FIELDS = ('cfdType', 'shape', 'point1', 'point2', 'radius')


def _refuse_zone_in_zone(session, data, key, changed) -> None:
    """DP-9411: snappy gives a zone inside a zone no cells."""
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    engine_id = _session_engine(session)
    # A project that has not chosen its mesher yet has 'unselected' here.
    empties = engine_id not in (None, '', 'unselected') and getattr(
        ENGINE_REGISTRY.get(engine_id), 'empties_nested_zones', False)
    if not empties or not any(
            str(path).split('/')[0] in _ZONE_FIELDS for path in changed):
        return
    why = nested_zones.refusal(data.getElements('geometry'), str(key))
    if why:
        raise ValidationFailedError(why, details={'error': 'zone_in_zone'})


class _LockedTasks(set):
    """The locked task ids, (DP-7085) which of them a run published, and the
    store that said so.

    A set, so every caller that only asks "is it locked" is unchanged."""

    published: frozenset = frozenset()
    store = None


def locked_reason(tasks, published, case_path=None) -> str:
    """DP-7085. ``mesh`` when a run published one of *tasks* (the mesh on
    disk was made from them), ``finished`` when Proceed alone locked them.

    DP-8033. ``no_mesh`` when a run did and *case_path* holds no mesh any
    more: an unlock of a later step deleted it."""
    if not any(task in published for task in tasks):
        return 'finished'
    from .mesh_presence import mesh_is_gone
    return 'no_mesh' if case_path and mesh_is_gone(case_path) else 'mesh'


def locked_message(titles, reason: str) -> str:
    """The refusal for an edit to locked steps, saying why they are locked.

    DP-7085. Proceed locks a step it finishes (Plan 43 LY9) before any mesh
    exists; the refusal said "the mesh on disk was made from these
    settings" on a case that had never been meshed."""
    what = f'{", ".join(titles)} {"is" if len(titles) == 1 else "are"} locked'
    if reason == 'finished':
        return (f'{what}: {"it was" if len(titles) == 1 else "they were"} '
                'finished with Proceed. Unlock the step (discarding the '
                'results after it) to change these settings.')
    if reason == 'no_mesh':
        return (f'{what}: a run used these settings. There is no mesh any '
                'more. Unlock the step (press the padlock on its tab) to '
                'change them.')
    return (f'{what}: the mesh on disk was made from these settings. Unlock '
            'the step (discarding the results after it) to change them.')


def _to_unlock(store, tasks) -> list:
    """DP-8680. The least of *tasks* whose unlock, one after the other, opens
    them all: one that an earlier unlock opens is not asked for again."""
    if store is None or len(tasks) < 2:
        return list(tasks)
    wanted, opened = [], set()
    for task_id in tasks:
        if not {task_id, store.page_step(task_id)} & opened:
            wanted.append(task_id)
            opened.update(store.unlock_scope(task_id))
    return wanted


def _raise_locked(engine_id, descriptor, hits: dict, published=None,
                  case_path=None, *, store=None) -> None:
    if not hits:
        return
    held = [task.task_id for task in descriptor.ordered_tasks() if task.task_id in hits]
    tasks = _to_unlock(store, held)
    # DP-8092. Each by the name of its tab, once.
    from foammesh.core.workflow.step_tabs import tab_title
    titles = list(dict.fromkeys(tab_title(descriptor, task_id, hits[task_id])
                                for task_id in tasks))
    raise _locked_error(
        engine_id, tasks, titles,
        locked_reason(held, held if published is None else published,
                      case_path), hits.values())


def _locked_error(engine_id, tasks, titles, reason: str, paths):
    """The refusal of a change to locked steps. *tasks* is what to unlock, in
    that order, and with it done the same change goes through (DP-8680)."""
    return TaskLockedError(
        locked_message(titles, reason),
        details={'tasks': tasks, 'titles': titles, 'engine_id': engine_id,
                 'reason': reason,
                 'paths': sorted({item for values in paths for item in values}),
                 'unlock_operation': 'mesh.workflow.unlock'})


# The ten AF1V fields remain a named, frozen subset of the full registry.
AF1V_FIELDS = {
    field_id: FIELD_STORAGE[field_id] for field_id in (
        'meshing.base_grid.cells.x', 'meshing.base_grid.cells.y',
        'meshing.base_grid.cells.z', 'meshing.castellation.max_global_cells',
        'meshing.castellation.max_local_cells', 'meshing.castellation.cells_between_levels',
        'meshing.snap.tolerance', 'meshing.snap.smooth_patch_iterations',
        'meshing.layers.growth_cells', 'meshing.layers.feature_angle',
    )
}


#: DP-7651. The Gmsh settings stored as JSON text, each with the reader the
#: run uses: ``field id: (module of core.gmsh, reader)``.
_JSON_TEXT_FIELDS = {
    'gmsh.boundary_layers.stacks': ('layers', 'stacks_from_text'),
    'gmsh.entity_controls.rows': ('entity_controls', 'rows_from_text'),
    'gmsh.native_fields.rows': ('field_catalogue', 'rows_from_text'),
    'gmsh.point_sizes.rows': ('point_sizes', 'rows_from_text'),
    'gmsh.structure.rows': ('structure', 'rows_from_text'),
    'gmsh.compute.extra_limits': ('quality', 'extra_limit_rows'),
    'gmsh.options.overrides': ('option_catalogue', 'overrides_from_text'),
}


def _entity_numbers(session, command, data=None) -> dict:
    """DP-7950. For a program that sent rows naming entities by number: the
    geometry the numbers of each are taken for, in the case or in *data*."""
    from foammesh.core.gmsh import picked_bodies

    patch = command.parameters.get('patch')
    named = [key for key in picked_bodies.ROW_FIELDS
             if isinstance(patch, dict) and patch.get(key)]
    if command.source is CommandSource.GUI or not named:
        return {}
    source = session.configuration() if data is None else data.data()
    return {'entity_numbers': picked_bodies.taken_for(
        {key: read_value(source, FIELD_STORAGE[key]) for key in named},
        picked_bodies.bodies_of_case(session.case_path, session.state.db),
        healed=bool(read_value(source, 'gmsh/healing/healShapes')))}


def _refuse_unreadable_rows(changed: dict) -> None:
    """DP-7651. Text the mesher cannot read is refused when it is stored.

    It was accepted, and the refusal came when the mesh was started. Whether
    each row can be meshed is still judged there, by the run.
    """
    from importlib import import_module

    for field_id in set(changed) & set(_JSON_TEXT_FIELDS):
        module, reader = _JSON_TEXT_FIELDS[field_id]
        read = getattr(import_module(f'foammesh.core.gmsh.{module}'), reader)
        try:
            read(changed[field_id].get('after'))
        except ValueError as error:         # every reader's own refusal
            raise ValidationFailedError(
                str(error), details={'field_id': field_id,
                                     'error': str(error)}) from error


#: What a commit that names no fields has to be assumed to have changed.
#: Staling from the first stage onwards is the whole mesh plus the reports,
#: which is what this call site said before the stages existed.
_WHOLE_WORKING_COPY_STALES = stales('mesh.base_grid', 'quality')


def _invalidation_for(field_ids, engine_id=None) -> tuple[str, ...]:
    """Union of the artifact fingerprints the changed fields stale (§6.7).

    Plan 37 UF15. Resolved on ``engine_id``'s route: a field may stale more
    on one engine than another (``FieldDescriptor.invalidates_for``) -- the
    mesh-quality limits stale the snapped mesh onward on snappy, which meshes
    against them, and only the quality report on Gmsh, which does not.

    Plan 32 W4 (DP-242). The union is resolved through
    ``expand_fingerprints``, so a field naming a snappyHexMesh stage stales
    that stage, every stage after it, and the delivered mesh -- and nothing
    before it. The resolution is idempotent and the registry rows already
    carry their closure, so this is a guarantee rather than a second
    derivation: a caller that hands in a bare stage name gets the same answer
    the registry would have given.
    """
    invalidated: set[str] = set()
    for field_id in field_ids:
        if field_id in FIELD_REGISTRY:
            invalidated.update(
                FIELD_REGISTRY.get(field_id).invalidates_for(engine_id))
    return expand_fingerprints(invalidated)


def _session_engine(session) -> str | None:
    """The engine the case is configured for, or ``None`` before one is."""
    from foammesh.core.engine.registry import configured_engine_id
    try:
        engine_id = str(configured_engine_id(session.state.db) or '').strip().lower()
    except Exception:                                        # noqa: BLE001
        return None
    return engine_id or None


def _engine_stage_tasks(engine_id, field_ids) -> tuple[str, ...]:
    """The engine tasks an engine-specific invalidation reaches back to.

    Plan 37 UF15. The task graph learns of an edit from the page it was made
    on, which configures that page's own task and stales what follows it.
    A field that stales an *earlier* stage on this engine than the task that
    owns it -- a mesh-quality limit, edited on Quality after Layers, that
    snappy reads at Snap -- has to stale that stage's task too, or the
    outline shows Snap and Layers done over a mesh made with the old limits.
    Only fields with an ``invalidates_by_engine`` row for this engine are
    asked: every other field's stage is the stage of the task it is bound to.
    """
    if not engine_id:
        return ()
    stages: set[str] = set()
    for field_id in field_ids:
        if field_id not in FIELD_REGISTRY:
            continue
        descriptor = FIELD_REGISTRY.get(field_id)
        if not any(name == engine_id for name, _ in descriptor.invalidates_by_engine):
            continue
        stage = earliest_stage(descriptor.invalidates_for(engine_id))
        if stage is not None:
            stages.add(MESH_STAGE_ENGINE_STAGES[stage])
    if not stages:
        return ()
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    try:
        workflow = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
    except Exception:                                        # noqa: BLE001
        return ()
    return tuple(task.task_id for task in workflow.ordered_tasks()
                 if task.engine_stage in stages)


def _stale_engine_stages(session, engine_id, field_ids) -> tuple[str, ...]:
    """Stale the stage tasks ``_engine_stage_tasks`` names; returns what moved.

    A stage that never ran has no result to stale, and the graph's own
    ``invalidate`` leaves it alone, so a case not yet meshed is untouched.
    """
    task_ids = _engine_stage_tasks(engine_id, field_ids)
    if not task_ids:
        return ()
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    store = EngineTaskStateStore(
        session.case_path, ENGINE_REGISTRY.get(engine_id).workflow_descriptor())
    if not store.path.is_file():
        return ()
    graph = store.load()
    changed: list[str] = []
    for task_id in task_ids:
        for stale in graph.invalidate(task_id, include_self=True):
            if stale not in changed:
                changed.append(stale)
    if changed:
        store.save(graph)
    return tuple(changed)


def _publish_verdict_staleness(session, invalidated, changed) -> None:
    """Say that the configuration moved on from the mesh currently on screen.

    Plan 26 WP3.1. ``Event.ARTIFACT_STALE`` means the opposite thing -- "the
    mesh fingerprint changed", invalidating quality and exports, published by
    ``Project.markArtifactChanged``. What the verdict strip needs is "the
    settings changed after the mesh was made", so it emits its own event rather
    than borrowing one whose meaning it would have to contradict.

    Only fired when the change actually invalidates the mesh: an edit to a
    field that cannot alter the mesh must not grey out a verdict that is still
    perfectly current.

    Plan 32 W4 (DP-242). The test is still membership of the delivered mesh,
    because the verdict on screen is a verdict about the delivered mesh: a
    stale stage means a stale verdict whichever stage it is. Resolving the
    closure first is what keeps that true -- every stage closure contains
    ``mesh``, so a caller handing in a bare stage name is answered the same
    way the registry would have answered it.
    """
    resolved = set(expand_fingerprints(invalidated))
    if MESH_FINGERPRINT not in resolved:
        return
    try:
        session.state.bus.publish(
            Event.MESH_VERDICT_STALE, fields=tuple(changed or ()),
            invalidated=expand_fingerprints(invalidated))
    except Exception:                                        # noqa: BLE001
        # A staleness notice that can break the edit it reports on would be a
        # worse defect than the stale verdict it exists to prevent.
        pass


def _source(source: CommandSource) -> Source:
    return {
        CommandSource.GUI: Source.GUI,
        CommandSource.REST: Source.API,
        CommandSource.CLI: Source.CLI,
        CommandSource.AUTOMATION: Source.AUTOMATION,
        CommandSource.SYSTEM: Source.SYSTEM,
    }[source]


def _stamp_change_set(session, before: int, value) -> None:
    """DP-6052. Hand back the change set a command made, so it can be undone.

    ``history.revert_change_set`` reverts by change-set id, but only
    ``configuration.patch``, the working-copy commit and the Plan 49 surface
    routes put that id in their answer; every other operation that commits
    (``mesh.target_solver.set`` among them) answered with its transaction
    alone, and a client had no id to revert it by. Every change set this
    command added shares the command's correlation id, so the last one is
    the command's. Only an edit is named: a revert's own undo records are
    not something to revert (DP-6053).
    """
    added = [record for record in
             list(getattr(session, 'change_sets', ()))[before:]
             if record.get('kind') == 'edit']
    payload = getattr(value, 'payload', None)
    if added and isinstance(payload, dict) and not payload.get('change_set_id'):
        payload['change_set_id'] = added[-1]['change_set_id']


def _steps_to_revert(history, wanted: set) -> int:
    """How many of the newest undo steps hold exactly the *wanted* changes.

    DP-7280. The change sets do not say what stands on top of the undo
    history: a mesh stage run, a geometry operation or an accepted step may.
    Such a step also moves files, which a revert does not restore. Everything
    is checked before anything is undone, so a refusal moves nothing.
    """
    left, count = set(wanted), 0
    for label, companion, transactions in history.newest_steps():
        if not left:
            break
        if companion:
            raise UndoNotAllowedError(
                f'{label!r} is the newest step and also moves the mesh, the '
                'geometry or the task state; only Undo in the window takes '
                'it back', details={
                    'reason': 'step_moves_more_than_settings',
                    'latest_step': label,
                    'kind': companion.get('kind', 'stage')})
        if not left.issuperset(transactions):
            raise UndoNotAllowedError(
                f'{label!r} is a newer step than the change set',
                details={'reason': 'not_the_newest_step',
                         'latest_step': label})
        left.difference_update(transactions)
        count += 1
    if left:
        raise UndoNotAllowedError(
            'the change set goes back further than the undo history',
            details={'reason': 'history_too_short'})
    return count


#: Packages that may extend the facade when they are installed beside the app
#: (DP-6579). A FoamMesh build ships none of them: each is looked for by name
#: and used only when it can be imported, and it must offer
#: ``install(facade)``. What an extension may add is limited to the seams the
#: facade publishes: ``command_guards``, ``change_listeners``,
#: ``route_mounts``, its own operations and an entry in ``extensions``.
OPTIONAL_EXTENSIONS = ('foammesh.core.automation.facade_extension',)


def optional_installers() -> tuple[Callable, ...]:
    """The ``install`` of every optional extension that is present."""
    import importlib
    found = []
    for name in OPTIONAL_EXTENSIONS:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as error:
            # Absent is fine; a present extension that fails to import is not.
            if error.name and (name == error.name or name.startswith(error.name + '.')):
                continue
            raise
        found.append(module.install)
    return tuple(found)


class FoamMeshFacade:
    #: Operations that must not wait behind the serialized write queue when
    #: the registry has nothing to say about them.
    #:
    #: Plan 30 WP-08 (F-09) retired this as the *rule*: which operations skip
    #: the queue is now operation metadata (``OperationDescriptor.kind``), so
    #: a read added to the registry is a read to the scheduler without anyone
    #: remembering to name it here. The set survives as the answer for a
    #: handler registered with no descriptor at all -- test doubles, mostly --
    #: and every member of it is still asserted read-only against the registry.
    UNSERIALIZED_OPERATIONS = frozenset({
        'job.cancel',
        'job.cancel_active',
        'geometry.prepare.cancel',
        'mesh.engine.probe',
        'openfoam.runtime.diagnostics',
        # Plan 31 CP-07 item 4. Reads a library listing out of the runtime and
        # writes nothing; serializing it would put the Execution page behind
        # whatever mesh is running.
        'mesh.execution.decomposition_methods',
    })

    def operation_kind(self, operation: str) -> OperationKind:
        """How the scheduler must treat one operation.

        The registry is the authority. An operation with no descriptor is a
        mutation unless it is one of the named safety paths above, because
        "unknown" must not mean "may run beside a mesh being written".
        """
        descriptor = self.operations.get(operation)
        if descriptor is not None:
            return descriptor.kind
        return (OperationKind.QUERY if operation in self.UNSERIALIZED_OPERATIONS
                else OperationKind.MUTATION)

    #: DP-8681. In the queue for what they are asked after, and nothing of
    #: the case changes while they run: a save runs beside them. MEASURED on
    #: two million triangles: the save waited 55 s for this check.
    ONLY_CHECKS = frozenset({'geometry.readiness'})

    #: DP-9027. Buttons that send commands of their own and wait for them:
    #: in the queue they waited for what stood behind them. "Show model"
    #: prepares an imported part first (DP-8343), and never answered.
    #: DP-9501. The WSL health bar is for a runtime that stops answering in
    #: the middle of a run: its Retry waited for that run to end.
    SENDS_ITS_OWN = frozenset({'gmsh.entities.show_model', 'window.runtime'})

    #: DP-9501. Read-outs of the window whose *action* of these names changes
    #: the case: those are in the queue, and refused while it is held.
    CHANGES_BY_ACTION = MappingProxyType({
        'window.recovery': ('restore', 'discard')})

    def bypasses_queue(self, operation: str, parameters=None) -> bool:
        actions = self.CHANGES_BY_ACTION.get(operation)
        if actions is not None:
            return (parameters or {}).get('action') not in actions
        return (operation in self.SENDS_ITS_OWN
                or self.operation_kind(operation) is OperationKind.QUERY)

    #: DP-6579. Empty unless an optional extension is installed (``__init__``
    #: gives each facade its own lists).
    extensions: Mapping[str, object] = MappingProxyType({})
    command_guards: Sequence[Callable] = ()
    change_listeners: Sequence[Callable] = ()
    route_mounts: Sequence[Callable] = ()
    step_presenters: Sequence[object] = ()
    _show_joined: Mapping[int, Callable] = MappingProxyType({})
    #: DP-8566. Set by a window: what answers the refusal (a ``ValueError``
    #: with a ``code``) while a case is on its way into it, else None.
    case_on_its_way: Callable | None = None

    def __init__(self, *, application_session: ApplicationSession | None = None,
                 capabilities=None, extensions=None):
        self.application = application_session or ApplicationSession()
        self._cases: dict[str, CaseSession] = {}
        #: The application commands sent with an idempotency key (DP-7282).
        self._application_keys = CommandKeys()
        self._operations: dict[str, Callable] = {}
        # DP-6579. The seams an optional extension plugs into (see
        # ``OPTIONAL_EXTENSIONS``). A guard is ``guard(session, command)`` and
        # may refuse a case command by raising; a listener is
        # ``listener(session, command, result)`` after a case command
        # succeeds; a route mount is ``mount(app, routes)``, called by the
        # local API while it builds its routes.
        self.extensions: dict[str, object] = {}
        self.command_guards: list[Callable] = []
        self.change_listeners: list[Callable] = []
        self.route_mounts: list[Callable] = []
        # Plan 60. The window's View > Show steps made by a connected
        # program: awaited around each command a connected program sends
        # (source REST), ``await presenter.before(command)`` and ``await
        # presenter.after(command, result, error)``. It shows the step and
        # holds the answer while the window keeps running; a person's own
        # commands never pass through it.
        self.step_presenters: list[object] = []
        #: DP-7761. Shown changes join their case's queue in the order they
        #: came: the last one's place per case, and what frees it.
        self._show_places: dict[str, asyncio.Future] = {}
        self._show_joined: dict[int, Callable[[], None]] = {}
        # DP-7449. Called with the names of the app settings a patch stored;
        # the window applies them as Preferences does.
        self.settings_followers: list[Callable] = []
        self.slice_operations = VerticalSliceOperations()
        self.domain = DomainOperations(capabilities=capabilities)
        self.application.solver_environment_host = (
            self._solver_environment_changed)
        self.presentation_ops = PresentationOperations()
        self.fields = FIELD_REGISTRY
        self.entities = build_entity_adapters(FIELD_REGISTRY.collections)
        # Plan 49 SR8. A read-only collection publishes no create, patch or
        # remove; asking for one is refused by name in `_execute_case`.
        writable = tuple(collection_id for collection_id in self.entities
                         if collection_id not in READ_ONLY_COLLECTIONS)
        self.operations = build_operation_registry(
            FIELD_REGISTRY.json_schema(), writable,
            self.presentation_ops.operations())
        self.register('configuration.patch', self._patch)
        self.register('configuration.dry_run', self._dry_run)
        self.register('configuration.commit_working_copy', self._commit_working_copy)
        self.register('history.undo', self._undo)
        self.register('history.redo', self._redo)
        self.register('history.revert_change_set', self._revert_change_set)
        self.register('artifact.report.generate', self.slice_operations.generate_report)
        self.register('job.test.start', self.slice_operations.start_job)
        self.register('job.cancel', self.slice_operations.cancel_job)
        self.register('job.cancel_active', self._cancel_active_jobs)
        for collection_id in writable:
            self.register(f'{collection_id}.create', self._make_collection_create(collection_id))
            self.register(f'{collection_id}.patch', self._make_collection_patch(collection_id))
            self.register(f'{collection_id}.remove', self._make_collection_remove(collection_id))
        self.register('geometry.primitive.create', self._geometry_primitive_create)
        self.register('geometry.edit', self._make_collection_patch('geometry.items'))
        self.register('geometry.delete', self._make_collection_remove('geometry.items'))
        self.domain.register_all(self.register)
        # ``extensions=None``: whatever optional extension is present;
        # ``extensions=()``: none, as in a build that ships without them.
        for install in (optional_installers() if extensions is None else extensions):
            install(self)

    def hold_while_opening(self):
        """Hold the transport's case routes while a case is being opened.

        DP-6480. The desktop opens a case partly on a worker now (its event
        journal), so the event loop -- and the local API on it -- runs while
        the case is still opening. A call that arrives then waits for the open
        to settle, as it waited before behind the loop the open held, rather
        than finding no case. Returns ``release()``; calling it twice is safe.
        """
        import asyncio
        openings = self.__dict__.setdefault('_openings', set())
        future = asyncio.get_event_loop().create_future()
        openings.add(future)

        def release():
            openings.discard(future)
            if not future.done():
                future.set_result(None)
        return release

    #: The longest a call waits for a case open (DP-6480). An open that hangs
    #: then lets the call through, which answers as it would with no case.
    OPENING_WAIT_SECONDS = 300.0

    async def opening_settled(self) -> None:
        """Return once no case open is in progress (see ``hold_while_opening``),
        or after ``OPENING_WAIT_SECONDS``."""
        import asyncio
        import logging
        openings = self.__dict__.get('_openings')
        if not openings:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.OPENING_WAIT_SECONDS
        while openings:
            left = deadline - loop.time()
            if left <= 0:
                logging.getLogger(__name__).warning(
                    'A local-API call waited %.0f s for the case to open and goes on '
                    'without it.', self.OPENING_WAIT_SECONDS)
                return
            await asyncio.wait(set(openings), timeout=left)

    def attach(self, session: CaseSession) -> CaseSession:
        self._cases[session.case_id] = session
        # The lock check behind every configuration edit reads the engine
        # registry; importing it here, at attach, keeps that one-time cost
        # off the owner loop's first edit after a publish.
        import foammesh.core.engine.registry  # noqa: F401
        _mend_orphan_surfaces(session)
        self._publish_prepared_catalogue(session)
        self._recover_interrupted_unlock(session)
        self._recover_interrupted_redistribute(session)
        self._recover_interrupted_split(session)
        self._resume_pipeline_gates(session)
        self._follow_mesh_changed_while_closed(session)
        # Plan 50 IP17. A stage a parallel run kept as processor cases is
        # gathered on demand, also for readers outside the facade.
        self.domain._register_kept_gatherer(session)
        return session

    def _follow_mesh_changed_while_closed(self, session: CaseSession) -> None:
        """DP-8021. The mesh of a case can be replaced while it is closed.

        Asked by the files' sizes and times; only when those differ is the
        mesh read, off the loop and in the command queue."""
        if not check_of_mesh.changed_while_closed(session, self.domain):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def run():
            try:
                await session.scheduler.submit(lambda: check_of_mesh.follow(
                    session, self.domain, check_of_mesh.Moment(''),
                    'case.open'))
            except Exception:  # noqa: BLE001 - a background task has nobody to raise to
                logger.warning('the check of the opened mesh was not looked '
                               'at', exc_info=True)
        self._opening_check = loop.create_task(
            run(), name='foammesh-check-of-opened-mesh')

    def _resume_pipeline_gates(self, session: CaseSession) -> None:
        """DP-2815. Run the check gates a closed or killed Run to end left.

        Only the snappy pipeline writes a run manifest, so a case without a
        runs folder has nothing to resume and costs one ``is_dir``. The rest
        is the domain's, on the owner loop; with no loop running (a plain
        script attaching a case) nothing is started.
        """
        if getattr(session, 'read_only', False):
            return
        try:
            if not (Path(session.case_path) / 'foammesh' / 'runs').is_dir():
                return
        except (OSError, TypeError):
            return
        # DP-2811: the same proof adopts a mesh Run to end published before
        # DP-2748 and left at `workflow=none`, for every way a case opens.
        try:
            from foammesh.core.case import adopt_unrecorded_workflow_mesh
            adopt_unrecorded_workflow_mesh(session.case_path)
        except Exception:  # noqa: BLE001 - an unadopted mesh still opens
            logger.warning('could not adopt the mesh of %s', session.case_path,
                           exc_info=True)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        resume = getattr(self.domain, 'resume_pipeline_gates', None)
        if resume is None:
            return

        async def run():
            try:
                await resume(session)
            except Exception:  # noqa: BLE001 - a background task has nobody to raise to
                logger.exception('could not resume the pipeline gates of %s',
                                 session.case_path)
        loop.create_task(run(), name='foammesh-pipeline-gates')

    def _recover_interrupted_redistribute(self, session: CaseSession) -> dict | None:
        """Plan 37 UF17. Settle a core-count change a crash interrupted.

        Before publication the live processor cases were never touched and
        the stage is discarded; mid-publication the swap is finished or
        undone by rename; after it the retired ranks are removed. A change
        whose files landed but whose core-count setting did not gets the
        setting now, so the next parallel stage reuses these ranks.
        """
        from foammesh.core.jobs import redistribute_transaction as transaction
        if session.read_only or not transaction.transactions_root(
                session.case_path).is_dir():
            return None
        try:
            report = transaction.recover_at_open(session.case_path)
        except OSError:
            logger.warning('core-count change recovery failed', exc_info=True)
            return None
        for item in report['settings']:
            try:
                transaction.apply_setting(session, item['target_ranks'],
                                          reason='redistribute recovery')
            except Exception:  # noqa: BLE001 - the executor's gate retries
                logger.warning('core-count setting of %s could not be published',
                               item['id'], exc_info=True)
                continue
            transaction.finish(session.case_path, item['id'])
        return report

    @staticmethod
    def _recover_interrupted_split(session: CaseSession) -> None:
        """DP-7806. The mesh gets its own cell zones back when the program
        ended while an export was splitting it into its regions."""
        from foammesh.core.import_export.region_zones import (
            recover_cell_zones)
        if getattr(session, 'read_only', False):
            return
        try:
            for mesh in recover_cell_zones(session.case_path):
                logger.info('put the cell zones of %s back after an export '
                            'that never ended', mesh)
        except OSError:
            logger.warning('the cell zones an export kept aside could not be '
                           'put back', exc_info=True)

    def _recover_interrupted_unlock(self, session: CaseSession) -> dict | None:
        """Plan 37 UF5 DP-1062. Settle an unlock or undo a crash interrupted.

        Every way a case is opened -- the desktop's in-place session, the
        facade's own ``open_case``, the CLI and the API -- attaches it here,
        so this is the one place a half-done unlock is rolled back (it is
        two small files) and a half-done undo finished, before anything can
        ask for a run. The executor's gate still refuses a run while an
        undo is waiting, so a case another flow holds right now is safe to
        leave to it.
        """
        from foammesh.core.jobs import stage_snapshots, unlock_transaction
        from foammesh.core.jobs.run_records import put_back_parked_mesh
        if session.read_only:
            return None
        try:
            # Plan 37 UF5: a stage snapshot copy or a replay restore that a
            # crash interrupted is removed or rolled back before any run.
            stage_snapshots.recover(session.case_path)
            put_back_parked_mesh(session.case_path)
        except OSError:
            logger.warning('stage snapshot recovery failed', exc_info=True)
        if not unlock_transaction.pending_root(session.case_path).is_dir():
            return None
        report = unlock_transaction.recover_at_open(session.case_path)
        if not report['waiting'] or report['busy']:
            return report
        # An undo was interrupted: its settings go back through the project
        # state, so it is finished as the ordinary undo command -- queued on
        # the owner loop when there is one (the desktop), inline when not.
        command = Command('mesh.workflow.undo_unlock', session.case_id, {},
                          Actor('foammesh-recovery', ActorKind.SYSTEM),
                          CommandSource.SYSTEM)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            try:
                result = asyncio.run(self.execute(command))
                report['resumed'].extend([result.payload.get('operation_id')])
                report['waiting'] = unlock_transaction.blocking_recovery(
                    session.case_path)
            except Exception:  # noqa: BLE001 - the executor's gate still refuses runs
                logger.exception('could not finish the interrupted undo in %s',
                                 session.case_path)
            return report

        async def finish():
            try:
                await self.execute(command)
            except Exception:  # noqa: BLE001
                logger.exception('could not finish the interrupted undo in %s',
                                 session.case_path)
        loop.create_task(finish(), name='foammesh-unlock-recovery')
        return report

    @staticmethod
    def _publish_prepared_catalogue(session: CaseSession) -> None:
        """Tell the scope catalogue which case is in front now.

        Plan 33 CURVE-01/FIELD-02. The catalogue is application-lived and the
        case is not, so attaching a case is the moment the prepared scopes of
        the last one stop being true. Advisory: a case that cannot be read for
        scopes is still a case that opened.
        """
        from foammesh.core.selection.service import notify_prepared_case
        try:
            notify_prepared_case(session.case_path, session.state.db)
        except (AttributeError, FileNotFoundError, OSError, ValueError):
            pass

    def detach(self, case_id: str, *, save: bool = True,
               close_file: bool = True, keep_unsaved: bool = False) -> None:
        session = self._cases.pop(case_id, None)
        if session is not None:
            from foammesh.core.jobs import stage_snapshots
            stage_snapshots.register_gatherer(session.case_path, None)
            self.domain.leave_checks(session)                   # DP-8984
            session.close(save=save, keep_unsaved=keep_unsaved)
            # Plan 54 Addendum A (AA4). A case opened from a .foammesh file
            # has its changed parts packed into it and its working folder
            # removed (after save=False the file keeps what was saved).
            # DP-6981: the desktop closes the file itself (close_file=False),
            # once its autosave journal and case log have let their files
            # go; removed here, Windows kept both and the folder survived.
            if close_file:
                from foammesh.core.case import project_files
                try:
                    project_files.close_file(session.case_path, save=save,
                                             remove=True)
                except project_files.pf.ProjectFileError as error:
                    raise PreconditionFailedError(
                        f'{error.message} The case is closed; its work is '
                        f'kept in its working folder and is offered for '
                        f'recovery the next time the file is opened.',
                        details={'code': error.code}) from error

    def case(self, case_id: str) -> CaseSession:
        try:
            return self._cases[case_id]
        except KeyError as error:
            text, details = 'case session was not found', {'case_id': case_id}
            coming = self.case_on_its_way and self.case_on_its_way()
            if coming:                                      # DP-8566
                text = f'the case this was asked for was closed. {coming}'
                details['code'] = coming.code
            raise CaseNotFoundError(text, details=details) from error

    def snapshot(self, case_id: str) -> dict:
        return self.case(case_id).snapshot()

    # -- case lifecycle (session ownership, not case-scoped commands) ------- #

    def create_case(self, path, *, attach_presentation: bool = False,
                    engine_id=None, target_solver=None) -> CaseSession:
        """Create a new case and attach a persistent session (new_case).

        Plan 54 R1. *engine_id* and *target_solver* are the mesher and the
        target the case is written with (``core.case.route.resolve`` fills
        the one left out and refuses a pair that cannot work, as a
        ``ValueError``). With neither, the case is written as before; the
        doors people and clients use (``POST /cases:create``, the window)
        always resolve a pair first.
        """
        route = None
        if engine_id is not None or target_solver is not None:
            from foammesh.core.case import route as case_route
            route = case_route.resolve(engine_id, target_solver)
        live = self._live_session(path, attach_presentation)
        if live is not None:
            return live
        from foammesh.core.case.project_files import is_project_file_path
        if is_project_file_path(path):
            # DP-7766. A folder of that name could never be opened again.
            raise CaseNotCreatedError(
                f'{Path(str(path)).name} ends like a FoamMesh project file, '
                'and a new case is a folder. Leave the ending out; nothing '
                'was written.', details={'path': str(path)})
        from .file_names import ending_sentence
        said = ending_sentence(path)
        if said:                                             # DP-8937
            raise CaseNotCreatedError(said, details={
                'error': 'name_ending', 'field': 'path', 'path': str(path)})
        with case_path_errors(path, create=True):
            session = CaseSession.open(path, create=True, route=route,
                                       taken_ids=self._ids_of_others(path))
        reader = self._reader_kept(path, session)
        if reader is not None:
            return reader
        if attach_presentation:
            session.attach_presentation(PresentationState())
        return self.attach(session)

    def _ids_of_others(self, path) -> set[str]:
        """The case ids of the open cases that are not the one at *path*."""
        held = self._open_session(path)
        return {case_id for case_id, session in self._cases.items()
                if session is not held}

    def _open_session(self, path) -> CaseSession | None:
        """DP-7279. The session already open on *path*: its case folder, its
        storage folder or its ``.foammesh`` file, however it is spelled."""
        from foammesh.core.case import project_files

        def key(folder):
            return os.path.normcase(str(Path(folder).expanduser().resolve()))
        held = project_files.session_for(path)
        wanted = key(path if held is None else held.working)
        for session in self._cases.values():
            if wanted in (key(session.case_path), key(session.storage_path)):
                return session
        return None

    def _live_session(self, path, attach_presentation: bool) -> CaseSession | None:
        """The writable session already open on *path*. It is answered as it
        is: a second one would be read-only and take its place, and the edits
        accepted so far with it (DP-7279)."""
        session = self._open_session(path)
        if session is None or session.read_only:
            return None
        if attach_presentation and session.presentation is None:
            session.attach_presentation(PresentationState())
        return session

    def _reader_kept(self, path, session) -> CaseSession | None:
        """The read-only session already open on *path*, when *session*, just
        opened there in case the lock is free now, is read-only as well. A
        writable one takes its place."""
        reader = self._open_session(path)
        if reader is None:
            return None
        if session.read_only:
            session.close(save=False)
            return reader
        self._cases.pop(reader.case_id, None)
        reader.close(save=False)
        return None

    def open_case(self, path, *, read_only_on_lock: bool = True,
                  attach_presentation: bool = False,
                  leftover: str | None = None, read_only: bool = False,
                  take_over: bool = False) -> CaseSession:
        """Open an existing case and attach a persistent session (open_project).

        Plan 54 Addendum A (AA4). *path* may be a ``.foammesh`` version
        file: it is opened into its working folder, which is the case the
        session works on (``case_path``); a refusal (open in another
        FoamMesh, a leftover working folder, a hand-off, a damaged file) is
        a ``PreconditionFailedError`` with the reason.

        DP-7759. *leftover* answers for unsaved work a stopped session left:
        ``recover`` or ``discard``. ``session.left_work`` says what became
        of it, or that it still waits.

        DP-9139. A file that somebody else has open is refused
        (``open_elsewhere``); *read_only* opens it so that nothing is saved
        into it, and *take_over* opens a file another PC left open.
        """
        from foammesh.core.case import project_files

        from . import left_work
        left_work.checked(leftover)
        live = self._live_session(path, attach_presentation)
        if live is not None:
            live.left_work = left_work.answer(live, leftover)
            return live
        if project_files.is_project_file_path(path):
            target = project_files.classify_open_target(path)
            if target.kind == 'handoff':
                from foammesh.core.import_export import foammesh_import
                try:
                    folder = foammesh_import.case_from_handoff(path)
                except (foammesh_import.FoamMeshExportError, OSError,
                        ValueError) as error:
                    raise PreconditionFailedError(
                        getattr(error, 'message', None) or str(error),
                        details={'path': str(path),
                                 'code': getattr(error, 'code', None)}
                    ) from error
                return self.open_case(
                    folder, attach_presentation=attach_presentation,
                    leftover=leftover)
            if target.kind == 'other':
                raise PreconditionFailedError(target.refusal, details={
                    'path': str(path), 'code': 'not_a_project_file'})
            held, note = left_work.open_file(
                path, leftover, read_only=read_only, take_over=take_over)
            try:
                session = self.open_case(
                    held.working, read_only_on_lock=read_only_on_lock,
                    attach_presentation=attach_presentation,
                    leftover=leftover)
            except BaseException:
                # What was recovered and is not in the file stays.
                held.close(save=False,
                           remove=not (note or {}).get('not_saved'))
                raise
            if note is not None:
                session.left_work = {**note, **(session.left_work or {})}
            return session
        with case_path_errors(path):
            session = CaseSession.open(path, read_only_on_lock=read_only_on_lock,
                                       taken_ids=self._ids_of_others(path))
        reader = self._reader_kept(path, session)
        if reader is not None:
            return reader
        if not session.read_only:
            # Plan 31 CP-05 item 7. A run that was publishing when the
            # application stopped is settled here, once, while the case is
            # being opened -- before anything reads the Runs list and reports
            # a publication in progress that no process is doing.
            from foammesh.core.gmsh.manifest import (
                reconcile_interrupted_publications,
            )
            try:
                reconcile_interrupted_publications(session.case_path)
            except OSError:                                  # noqa: BLE001
                pass
            session.left_work = left_work.answer(session, leftover)
            _settle_removed_geometry(session)
            from .stage_history import settle_old_layers_skip
            settle_old_layers_skip(session)                     # DP-7974
        if attach_presentation:
            session.attach_presentation(PresentationState())
        self.attach(session)
        self.settle_ended_run(session)
        return session

    def settle_ended_run(self, session: CaseSession) -> None:
        """DP-8947. Clean up after a run in which the program ended, and keep
        what a Run to end had finished, as the window does when it opens a
        case (its own sweep, beside the window's thread).

        Only for the session that owns the case. A run whose program is still
        alive is left alone, and the case opens whatever comes of this: the
        executor asks again before any run.
        """
        from foammesh.core.jobs import pipeline_cancel
        from foammesh.core.jobs.run_records import run_directory, sweep_case
        case = session.case_path
        if (session.read_only or pipeline_cancel.current(case) is not None
                or not run_directory(case).is_dir()):
            return
        try:
            verdict = sweep_case(
                case, active_run_ids=tuple(session.jobs.active_job_ids))
            if verdict.closed or verdict.blocked:
                session.state.bus.publish(
                    Event.OPERATION_RECOVERED, operation='run.sweep',
                    recovery_id=None, job_id=None, runs=list(verdict.closed),
                    gate=verdict.to_dict())
            self.domain.settle_ended_pipeline(session)
        except Exception:  # noqa: BLE001 - the case opens all the same
            logger.warning('the run that was going when the program ended '
                           'could not be cleaned up in %s', case,
                           exc_info=True)

    def close_case(self, case_id: str, *, save: bool = True) -> None:
        """Close and detach a case (close_project)."""
        self.detach(case_id, save=save)

    def describe_fields(self) -> dict:
        return {'fields': [descriptor.to_dict()
                           for descriptor in self.fields.descriptors()],
                'collections': {collection_id: [
                    element.descriptor.to_dict() for element in adapter.fields.values()]
                    for collection_id, adapter in self.entities.items()}}

    def describe_operations(self) -> dict:
        return {'operations': self.operations.to_list()}

    def describe_capabilities(self, names) -> dict:
        """Return explainable external-utility availability through the facade."""
        registry = self.domain._capabilities_registry()
        capabilities = (registry.utility(name) for name in names)
        return {'capabilities': [
            {'name': item.name, 'available': item.available,
             'executable': item.executable, 'reason': item.reason}
            for item in capabilities
        ]}

    # Case lifecycle runs through facade methods rather than the command
    # registry, since open/create precede a case_id.
    LIFECYCLE_OPERATIONS = ('case.create', 'case.open', 'case.close')
    APPLICATION_OPERATIONS = ('application.settings.patch',)

    def executable_operations(self) -> set[str]:
        """Every operation with an execution path: command handlers, lifecycle
        methods, presentation ops, and application-settings dispatch."""
        return (set(self._operations)
                | set(self.LIFECYCLE_OPERATIONS)
                | set(self.APPLICATION_OPERATIONS)
                | set(self.presentation_ops.operations()))

    def openapi(self) -> dict:
        """Generated OpenAPI/JSON-Schema components for the whole facade surface."""
        return {
            'openapi': '3.1.0',
            'info': {'title': 'FoamMesh facade', 'version': 'v1'},
            'paths': self.operations.openapi_paths(),
            'components': {'schemas': {
                'ConfigurationFields': self.fields.json_schema(),
                'OperationResult': {
                    'type': 'object',
                    'properties': {
                        'status': {'type': 'string'}, 'operation': {'type': 'string'},
                        'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
                        'invalidated_outputs': {'type': 'array', 'items': {'type': 'string'}},
                    }},
            }},
        }

    def field(self, case_id: str, field_id: str) -> dict:
        """A field descriptor plus the case's current value (GET .../fields/{id})."""
        from .field_adapters import read_value, typed_value
        descriptor = self.fields.get(field_id)
        value = read_value(self.case(case_id).configuration(), descriptor.storage_path)
        return {**descriptor.to_dict(), 'value': typed_value(descriptor, value)}

    async def history(self, case_id: str, *, limit: int = 200) -> dict:
        command = Command('history.query', case_id, {'limit': limit},
                          Actor('reader', ActorKind.API_CLIENT), CommandSource.REST)
        return (await self.execute(command)).payload

    def artifacts(self, case_id: str, *, limit: int = 200) -> dict:
        """The newest artifact-producing/mutating events kept for the case."""
        session = self.case(case_id)
        # DP-7286. Not from event 0: old events are pruned.
        return {'artifacts': session.newest_events(
                    ('artifact.', 'state.restored'), limit=limit),
                'artifact_sequence': session.artifact_sequence}

    def register(self, operation: str, handler: Callable) -> None:
        if not operation or operation.startswith('/'):
            raise ValueError('operation must be a stable dotted identifier')
        self._operations[operation] = handler
        # DP-6081. An operation with no written schema tells a client what its
        # handler reads, so the parameters can be discovered.
        descriptor = self.operations.get(operation)
        if descriptor is not None and not descriptor.parameters_schema:
            from dataclasses import replace
            from .parameter_inference import schema_for
            inferred = schema_for(operation, handler)
            if inferred:
                self.operations._by_id[operation] = replace(
                    descriptor, parameters_schema=inferred)

    async def execute(self, command: Command) -> OperationResult:
        """Run *command*. One sent with an idempotency key runs once.

        DP-7282. The same command sent again while the first still runs waits
        for the first one's answer; it used to run beside it, because the key
        was written down only at the end. The run is a task of its own, so a
        caller that gives up waiting does not stop it.
        """
        key = command.idempotency_key
        if not key:
            return await self._execute_shown(command)
        keys, fingerprint = self._command_keys(command), command.fingerprint()
        if keys.is_running(key):
            if not self._is_beside_the_case(command):
                # Whoever joins a command is judged as if they had sent it.
                for check in self.command_guards:
                    check(self.case(command.case_id), command)
            running = keys.running(key, fingerprint)
            return self._replayed(await asyncio.shield(running))
        task = asyncio.ensure_future(self._execute_shown(command))
        keys.start(key, fingerprint, task)
        return await asyncio.shield(task)

    @staticmethod
    def _is_application(command: Command) -> bool:
        return (command.scope == 'application'
                or command.operation.startswith('application.'))

    def _is_beside_the_case(self, command: Command) -> bool:
        """An application or presentation command: no case edit."""
        return (self._is_application(command) or command.scope == 'presentation'
                or command.operation.startswith('presentation.'))

    def _command_keys(self, command: Command) -> CommandKeys:
        return (self._application_keys if self._is_application(command)
                else self.case(command.case_id).command_keys)

    @staticmethod
    def _replayed(result: OperationResult) -> OperationResult:
        return replace(result, idempotent_replay=True)

    async def _execute_shown(self, command: Command) -> OperationResult:
        presenters = self._step_presenters_for(command)
        if not presenters:
            return await self._execute_any(command)
        try:
            async with self._show_place(command):
                for presenter in presenters:
                    await self._present('before', presenter, command)
                result = await self._execute_any(command)
        except Exception as error:
            for presenter in presenters:
                await self._present('after', presenter, command, None, error)
            raise
        for presenter in presenters:
            await self._present('after', presenter, command, result, None)
        return result

    @contextlib.asynccontextmanager
    async def _show_place(self, command: Command):
        """DP-7761. A change is shown before it joins its case's queue, so a
        later one with less to show overtook it, and the one sent first was
        saved last. Each waits here until the one before it has joined.
        Nothing that skips the queue waits, a cancel least of all."""
        if self._is_beside_the_case(command) or self.bypasses_queue(
                command.operation, command.parameters):
            yield
            return
        loop, case_id = asyncio.get_running_loop(), command.case_id
        before = self._show_places.get(case_id)
        if before is not None and before.get_loop() is not loop:
            before = None
        mine = self._show_places[case_id] = loop.create_future()

        def free(_future=None):
            if not mine.done():
                mine.set_result(None)
            if self._show_places.get(case_id) is mine:
                del self._show_places[case_id]
            self._show_joined.pop(id(command), None)
        self._show_joined[id(command)] = free
        try:
            if before is not None and not before.done():
                await asyncio.wait([before])
            yield
        finally:
            if before is not None and not before.done():
                before.add_done_callback(free)      # given up while waiting
            else:
                free()

    def _step_presenters_for(self, command: Command) -> Sequence[object]:
        """Plan 60. The presenters a command passes: a connected program's
        command only, never a case read."""
        if (not self.step_presenters or command.unshown
                or command.source is not CommandSource.REST):
            return ()
        scope = command.scope
        if (scope not in ('application', 'presentation')
                and not command.operation.startswith(('application.', 'presentation.'))
                and self.bypasses_queue(command.operation)
                # DP-7763. A control of the window is declared a read; the
                # presenter judges it by what it is given.
                and not command.operation.startswith('window.')
                and command.operation != 'quality.selections.show'):
            return ()
        return tuple(self.step_presenters)

    @staticmethod
    async def _present(phase: str, presenter, command, *arguments) -> None:
        """Showing a step never changes or stops it: a fault is logged."""
        try:
            waiting = getattr(presenter, phase)(command, *arguments)
            if inspect.isawaitable(waiting):
                await waiting
        except Exception:                                   # noqa: BLE001
            logger.exception('showing step %s (%s) failed', command.operation, phase)

    async def _execute_any(self, command: Command) -> OperationResult:
        if not command.idempotency_key or not self._is_beside_the_case(command):
            return await self._execute_scoped(command)
        # DP-7282. A case command keeps its own answer, in `_execute_case`.
        keys, fingerprint = self._command_keys(command), command.fingerprint()
        replay = keys.result(command.idempotency_key, fingerprint)
        if replay is not None:
            return self._replayed(replay)
        result = await self._execute_scoped(command)
        keys.remember(command.idempotency_key, fingerprint, result)
        return result

    async def _execute_scoped(self, command: Command) -> OperationResult:
        descriptor = self.operations.get(command.operation)
        named_parameters.refuse_unknown(descriptor, command)    # DP-9554
        refuse_other_than_objects(descriptor, command.parameters)
        if command.scope == 'application' or command.operation.startswith('application.'):
            value = self._application_answer(command)
            return await value if inspect.isawaitable(value) else value
        if command.scope == 'presentation' or command.operation.startswith('presentation.'):
            # DP-2850. A fault in the window's own code while it applies the
            # op (an SVG snapshot met a 2-D overlay) left the facade as an
            # AttributeError, which the local API answered as HTTP 500. It
            # is answered as `presentation_failed`, with what went wrong.
            try:
                return await self._execute_presentation_guarded(command)
            except Exception as error:                     # noqa: BLE001
                from foammesh.support.error_words import error_words
                from .errors import FacadeError, PresentationFailedError
                if isinstance(error, FacadeError):
                    raise
                logger.exception('presentation op %s failed', command.operation)
                raise PresentationFailedError(
                    f'the window could not apply {command.operation}: '
                    f'{error_words(error)}',
                    details={'operation': command.operation,
                             'exception': type(error).__name__}) from error
        return await self._execute_case(command)

    async def _execute_presentation_guarded(self, command: Command) -> OperationResult:
        renderer = getattr(self.case(command.case_id),
                           'presentation_renderer', None)
        # DP-2851/2852. A mesh the window is still reading (a run that
        # just ended, a case just opened) is waited for, as a person
        # waits for "Loading mesh" before choosing Volume mesh.
        prepare = getattr(renderer, 'prepare', None)
        if callable(prepare):
            waiting = prepare(command.operation)
            if inspect.isawaitable(waiting):
                await waiting
        result = self._execute_presentation(command)
        # DP-2741. The window may still be writing what the op made (a
        # snapshot's PNG, off the GUI thread); answer once it is down.
        settle = getattr(renderer, 'settle', None)
        if callable(settle):
            waiting = settle()
            late = await waiting if inspect.isawaitable(waiting) else None
            if isinstance(late, dict):
                # DP-7640. What the op started ended after its answer.
                session = self.case(command.case_id)
                refresh = getattr(renderer, 'refresh', None)
                if callable(refresh) and session.presentation is not None:
                    refresh(session.presentation)
                    result.payload['state'] = session.presentation.to_dict()
                result.payload['presentation'].update(late)
        return result

    async def _execute_case(self, command: Command) -> OperationResult:
        session = self.case(command.case_id)
        # DP-6579. An optional extension may refuse a command before it runs.
        for check in self.command_guards:
            check(session, command)
        fingerprint = command.fingerprint()
        replay = session.get_idempotent(command.idempotency_key, fingerprint)
        if replay is not None:
            return self._replayed(replay)
        try:
            handler = self._operations[command.operation]
        except KeyError as error:
            # Plan 49 SR8. A write to a read-only collection is refused by
            # name, with the operations that do write it.
            named = read_only_operation(command.operation)
            if named is not None:
                raise named from error
            raise OperationNotFoundError('operation is not registered', details={
                'operation': command.operation,
            }) from error
        descriptor = self.operations.get(command.operation)
        # DP-7284. The one place a write to a read-only case is refused.
        refuse_write(session, command, self.operation_kind)
        refuse_while_putting_back(session, command)             # DP-9000
        # DP-7515. What is typed in the window is stored before a run, a
        # check, an export or a preview reads the settings.
        await session.typed_values_stored(command)
        joined = self._show_joined.get(id(command))
        command = await session.run_resources_recorded(command)
        await layer_wall_levels.ready(self.domain, session, command)

        # Queries run beside the write queue rather than inside it (F-09).
        # Cancellation must not wait behind the command it stops; a runtime
        # probe boots a foreign runtime and used to make the next human edit
        # wait half a minute for it; and an ordinary read changes nothing, so
        # queueing it only ever bought the user a frozen dialog. The
        # configuration cache is deliberately not refreshed here -- a query
        # writes no configuration, so there is nothing to rebuild.
        if self.bypasses_queue(command.operation, command.parameters):
            outer = session.set_event_context(command)
            try:
                session.assert_revision(command.expected_revision)
                # DP-8091. Of a large geometry, off the window's thread.
                value = await region_answers.answer(session, command)
                if value is None:                               # DP-8215
                    value = await size_field_preview.answer(
                        self.domain, session, command)
                # Measured like a queued command. Skipping the queue is not a
                # licence to sit on the event loop: a query that blocks for
                # 40 ms freezes every dialog just as thoroughly from here, and
                # the owner-loop budget is the only thing that says so.
                if value is None:
                    with session.monitor.measure(
                            'owner_loop_slice', context=command.operation):
                        value = named_parameters.handled(
                            handler, descriptor, session, command)
                if inspect.isawaitable(value):
                    value = await value
                await session.flush_events()
                return value
            finally:
                session.clear_event_context(outer)

        if (command.operation in self.CHANGES_BY_ACTION
                and session.scheduler.busy):
            from .errors import InteractionBusyError
            raise InteractionBusyError(
                'something is running in this case; wait for it to end or '
                'cancel it first', details={
                    'operation': command.operation,
                    'running': session.running_operation})

        async def invoke(beside=False):
            session.assert_revision(command.expected_revision)
            outer = session.set_event_context(command)
            change_sets = len(getattr(session, 'change_sets', ()))
            # DP-6454. Whoever sent it, a window hears the command start and
            # end -- returned or raised -- and shows a run the same way.
            session.notify_command_started(command)
            if not beside:
                session.running_operation = command.operation
                stage_history.run_begins(session, command.operation)
            ended = None
            # DP-7252: the project file learns whose the next mesh is.
            from foammesh.core.case import project_files
            held = project_files.session_for(session.case_path)
            if held is not None:
                held.command_began()
            files = getattr(session, 'case_files', None)
            alone = files is not None and files.commandBegan()
            try:
                if alone:
                    # DP-7517. Before this command writes: what differs now
                    # another program changed. Hashed off the GUI thread.
                    await asyncio.to_thread(files.noteOutsideChanges)
                mesher = mesher_results.before(session, command)
                checked = check_of_mesh.before(session)
                places = await region_places.begin(
                    session, command, self.operation_kind)
                with session.monitor.measure(
                        'owner_loop_slice', context=command.operation):
                    value = named_parameters.handled(
                        handler, descriptor, session, command)
                if inspect.isawaitable(value):
                    value = await value
                # DP-7874. The mesh shown is the one this mesher made.
                await mesher_results.follow(session, mesher,
                                            command.operation)
                await check_of_mesh.follow(                 # DP-8021
                    session, self.domain, checked, command.operation)
                await region_places.end(                    # DP-7993
                    session, places, value)
                stage_history.follow_loaded_mesh(           # DP-8144
                    session, command.operation)
                _stamp_change_set(session, change_sets, value)
                with session.monitor.measure(
                        'owner_loop_slice',
                        context=f'{command.operation} (bookkeeping)'):
                    for listener in self.change_listeners:
                        listener(session, command, value)
                    session.remember_idempotent(command.idempotency_key, fingerprint, value)
                await session.flush_events()
                pack = self._pack_of_new_mesh(
                    session, held, command.operation)
                if pack is not None:
                    await asyncio.to_thread(pack)
                # Rebuild the immutable snapshot DTO off-loop while the
                # scheduler still serializes access, so the next command
                # slice never parses the configuration on the owner loop.
                await session.refresh_configuration_cache()
                # DP-2851. A window showing this case hears that a command
                # it did not send has ended, and shows what it made.
                session.notify_command(command, value)
                ended = (value, None)
                return value
            except BaseException as error:
                ended = (None, error)
                if held is not None and held.mesh_is_new:
                    # DP-8116. It lists every file of the case.
                    await asyncio.to_thread(held.mesh_given_up)
                raise
            finally:
                if held is not None:
                    held.command_ended()
                if files is not None:
                    try:
                        if alone or beside:
                            # DP-2712. A hash of the whole mesh: in a worker.
                            await asyncio.to_thread(files.acceptOwnWrites)
                    finally:
                        files.commandEnded()
                if not beside:
                    session.running_operation = session.mesh_before_run = None
                session.notify_command_ended(command, *(ended or (None, None)))
                session.clear_event_context(outer)

        if (command.operation == 'case.save' and session.running_operation
                in self.ONLY_CHECKS and session.scheduler.one_alone):
            if joined is not None:
                joined()
            return await session.scheduler.beside(
                lambda: invoke(beside=True))
        return await session.scheduler.submit(
            invoke, human_priority=command.is_human_gui_command,
            joined=joined)

    def execute_sync(self, command: Command) -> OperationResult:
        """Synchronous command path for the in-process desktop GUI's Qt slots.

        Some GUI actions run in synchronous Qt slots (dialog ``accept``, undo/
        redo, workflow-step change) that cannot ``await``. On the owner thread a
        synchronous handler runs atomically — it never yields to the loop — so
        it cannot interleave with async scheduled commands, and the ``local
        human`` GUI actor holds override priority. Only sync handlers are
        allowed here; anything awaitable must use :meth:`execute`.
        """
        if command.scope == 'application' or command.operation.startswith('application.'):
            return self._execute_application(command)
        if command.scope == 'presentation' or command.operation.startswith('presentation.'):
            return self._execute_presentation(command)
        session = self.case(command.case_id)
        session.assert_revision(command.expected_revision)
        refuse_write(session, command, self.operation_kind)     # DP-7284
        # DP-6666. Put back the identity found here: a synchronous command
        # made inside another command's work must not leave it with none.
        outer = session.set_event_context(command)
        change_sets = len(getattr(session, 'change_sets', ()))
        files = getattr(session, 'case_files', None)
        reads = self.bypasses_queue(command.operation, command.parameters)
        if reads:
            files = None                                    # writes nothing
        alone = files is not None and files.commandBegan()
        try:
            if alone:
                files.noteOutsideChanges()                  # DP-7517
            mesher = mesher_results.before(session, command)
            checked = check_of_mesh.before(session)
            # DP-8091. Nor does a read need the bodies round the points: a
            # page asking for something held the window for 5 s with them.
            places = None if reads else region_places.begin_now(
                session, command, self.operation_kind)
            value = region_answers.kept(session, command)   # DP-8091
            if value is None:
                value = self._operations[command.operation](session, command)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise RuntimeError(f'{command.operation} requires the async execute() path')
            mesher_results.follow_now(session, mesher,      # DP-7874
                                      command.operation)
            if checked is not None:
                check_of_mesh.follow_now(               # DP-8021
                    session, self.domain, checked, command.operation)
            region_places.end_now(session, places, value)   # DP-7993
            stage_history.follow_loaded_mesh(session, command.operation)
            _stamp_change_set(session, change_sets, value)
            for listener in self.change_listeners:
                listener(session, command, value)
            from foammesh.core.case import project_files
            # DP-8255. What the window reads while an Undo puts a mesh back
            # took that mesh for a new one of its own.
            pack = None if session.running_operation else \
                self._pack_of_new_mesh(
                    session, project_files.session_for(session.case_path),
                    command.operation)
            if pack is not None:
                threading.Thread(target=pack, name='foammesh-mesh-finished',
                                 daemon=True).start()
            return value
        finally:
            if files is not None:
                try:
                    if alone:
                        files.acceptOwnWrites()
                finally:
                    files.commandEnded()
            session.clear_event_context(outer)

    #: DP-8255. The commands that put an earlier mesh of the case back, or
    #: take the mesh away, and make none.
    PUTS_MESH_BACK = frozenset({
        'history.undo', 'history.redo', 'history.revert_change_set',
        'mesh.restore', 'mesh.workflow.unlock', 'mesh.workflow.undo_unlock',
        'mesh.engine.select', 'mesh.target_solver.set',
        'workflow.reset_stage', 'artifact.stage.clear'})

    @classmethod
    def _pack_of_new_mesh(cls, session: CaseSession, held, operation=''):
        """DP-7252. What packs the mesh the command just made into the
        case's project file *held*, to be called off the event loop; None
        when it made none, or the case has no project file.

        Asked at the end of the command and before the next one runs: the
        settings and step states that made the mesh are written by now, and
        no later edit is among them."""
        if held is None or not (held.mesh_is_new
                                or operation == 'mesh.restore'):
            return None
        files = getattr(session, 'case_files', None)
        if files is not None and files.outsideChanges():
            # DP-7517. The mesh stays in the case; it is packed with the
            # settings the person keeps, once they have said which.
            return None
        if not session.read_only and session.state.db.isModified():
            session.save_state()

        def pack():
            try:
                if operation in cls.PUTS_MESH_BACK:
                    held.mesh_put_back()
                else:
                    held.mesh_finished()
            except Exception as error:  # noqa: BLE001 - the mesh is made
                # The case keeps it; the next save packs it.
                logger.warning('the mesh was not packed into %s: %s',
                               held.path.name, error)
        return pack

    def _normalize_patch(self, session: CaseSession, patch, *, read_only_check: bool):
        """Validate a scalar patch against the registry; return the changed diff."""
        if not isinstance(patch, dict) or not patch:
            raise ValidationFailedError('patch must be a non-empty field/value object')
        unknown = sorted(set(patch) - set(FIELD_STORAGE))
        if unknown:
            raise ValidationFailedError('unknown facade field', details={'field_ids': unknown})
        configuration = session.configuration()
        changed = {}
        for field_id, value in patch.items():
            descriptor = self.fields.get(field_id)
            if read_only_check and descriptor.read_only:
                raise ValidationFailedError('field is read-only', details={'field_id': field_id})
            coerce_for_apply(descriptor, value)
            current = read_value(configuration, descriptor.storage_path)
            if not values_equal(current, value):
                changed[field_id] = {'before': current, 'after': value}
        return changed

    @staticmethod
    def _with_project_angle(session: CaseSession, patch):
        """DP-7141. A patch of the project feature angle carries what follows it.

        Plan 59 r3 (lane L1b): ``mesh.feature_angle`` set through the API was
        stored alone, so the resolve angle, the layer angles and every
        refinement group's included angle kept 150 and the Refinement page
        still showed 150 until the box was edited in the window, which writes
        them all (``walls_default.apply_project_angle``). The derived fields
        the patch does not name are added here, from the same
        ``feature_angle.project_patch`` the window uses; a value the patch
        names itself is kept.
        """
        if not isinstance(patch, dict) or 'mesh.feature_angle' not in patch:
            return patch
        from foammesh.core.facade import feature_angle as angles
        try:
            derived = angles.project_patch(session.configuration(),
                                           patch['mesh.feature_angle'])
        except (TypeError, ValueError):
            return patch
        return {**{key: value for key, value in derived.items()
                   if key in FIELD_STORAGE}, **patch}

    @staticmethod
    def _with_picked_bodies(session: CaseSession, patch, program=False):
        """DP-7581. Rows that name entities by tag keep a mark of the bodies
        the tags were picked among, whoever writes them. *program*: they were
        not picked in the window (DP-7950)."""
        from foammesh.core.gmsh import picked_bodies

        named = ([key for key in picked_bodies.ROW_FIELDS if patch.get(key)]
                 if isinstance(patch, dict) else [])
        if not named:
            return patch
        configuration = session.configuration()
        head = 'gmsh/healing/'                                    # DP-8221
        bodies = picked_bodies.bodies_of_case(
            session.case_path, session.state.db, healing={
                FIELD_STORAGE[key][len(head):]: value
                for key, value in patch.items()
                if FIELD_STORAGE.get(key, '').startswith(head)})
        try:
            return {**patch, **{key: picked_bodies.marked(
                patch[key], read_value(configuration, FIELD_STORAGE[key]),
                bodies, healed=bool(read_value(
                    configuration, 'gmsh/healing/healShapes')),
                program=program) for key in named}}
        except picked_bodies.MarkRefusal as error:
            raise ValidationFailedError(str(error)) from error

    @staticmethod
    def _with_size_field_row(session: CaseSession, patch):
        """DP-8275. The settings row of the automatic size field and the
        fields it stands for are stored together, whoever writes either."""
        from foammesh.core.gmsh import field_catalogue as catalogue
        if not isinstance(patch, dict):
            return patch
        return catalogue.in_step_with_row(patch, read_value(
            session.configuration(), FIELD_STORAGE[catalogue.FIELD_ID]))

    @staticmethod
    def _target_typed_over_field(session: CaseSession, command: Command) -> bool:
        """DP-8792. Whether this patch types a target size over the automatic
        size field, which then is no longer the background."""
        from foammesh.core.sizing import background
        return command.source is not CommandSource.SYSTEM \
            and background.typed_instead(
                session.state.db, session.case_path,
                command.parameters.get('patch'))

    @staticmethod
    def _follow_project_angle(data, changed: dict) -> None:
        """DP-7141. Every surface refinement group takes the included angle
        of the new project angle, as the window's Included angle box writes."""
        from foammesh.core.facade import feature_angle as angles
        included = angles.included_angle(
            changed['mesh.feature_angle']['after'])
        path = 'castellation/refinementSurfaces'
        try:
            keys = list(dict(data.getElements(path)))
        except Exception:                                   # noqa: BLE001
            return
        for key in keys:
            data.setValue(f'{path}/{key}/includedAngle', included,
                          'includedAngle')

    def _prepared_patch(self, session: CaseSession, command: Command, patch):
        """Everything a patch is judged by, short of the commit.

        Returns ``(changed, working copy)``, the copy ``None`` when nothing
        changes. DP-7288: the dry run had its own shorter reading, so it
        approved patches the patch refuses and left out the fields that
        follow. Both come through here, each reading its own ``patch``, which
        is where the published parameters are found.
        """
        session.field_claims.assert_available(
            patch if isinstance(patch, dict) else (), actor_id=command.actor.id)
        patch = self._with_project_angle(session, patch)
        patch = self._with_picked_bodies(
            session, patch, command.source is not CommandSource.GUI)
        if self._target_typed_over_field(session, command):
            from foammesh.core.sizing import background
            patch = {**background.set_aside(
                session.state.db, session.case_path), **patch}
        patch = self._with_size_field_row(session, patch)
        changed = self._normalize_patch(session, patch, read_only_check=True)
        if not changed:
            return changed, None
        data = session.state.checkout()
        try:
            for field_id, diff in changed.items():
                data.setValue(FIELD_STORAGE[field_id], diff['after'], field_id)
            if 'mesh.feature_angle' in changed:
                self._follow_project_angle(data, changed)
        except Exception as error:
            raise ValidationFailedError('patch did not satisfy field validation', details={
                'error': str(error),
            }) from error
        self._validate_configuration_patch(changed, data)
        refuse_locked_edit(session, data)
        return changed, data

    #: DP-8657. What a run writes into the case of itself, when it starts.
    WRITTEN_BY_A_RUN = frozenset({
        'mesh.execution.mode', 'mesh.execution.max_cpu_cores'})

    def _patch(self, session: CaseSession, command: Command) -> OperationResult:
        session.require_writable()
        from foammesh.core.sizing import background, foamcad_fill
        set_aside = self._target_typed_over_field(session, command)
        changed, data = self._prepared_patch(
            session, command, command.parameters.get('patch'))
        if not changed:
            return OperationResult('accepted', command.operation, session.revisions,
                                   payload={'transaction_id': None, 'no_op': True,
                                            **_entity_numbers(session, command)})
        _ask_again(session, data)
        skipped = _skipped_steps_set(session, command, data)
        # DP-9499. What a page fills in by itself is nobody's edit either: as
        # a step it came back after every Undo, and Redo was gone.
        filled_in = (command.source is CommandSource.GUI
                     and bool(command.parameters.get('filled_in')))
        with (foamcad_fill.field_set_aside(session) if set_aside
              else contextlib.nullcontext()):
            transaction = session.state.commit(
                data, action=patch_action(
                    sorted(set(changed)
                           & set(command.parameters.get('patch') or ()))
                    or sorted(changed)),
                source=_source(command.source),
                target=','.join(sorted(changed)),
                reason=f'actor={command.actor.id}',
                # DP-8657. What a run writes down of itself is nobody's edit.
                step=not (filled_in
                          or command.source is CommandSource.SYSTEM
                          and self.WRITTEN_BY_A_RUN.issuperset(changed)))
        latest = None if filled_in else session.latest_change_set()
        engine_id = _session_engine(session)
        invalidated = _invalidation_for(changed, engine_id)
        staled_tasks = [*_mark_skipped_steps_set(session, command, skipped),
                        *_stale_engine_stages(session, engine_id, changed)]
        _publish_verdict_staleness(session, invalidated, tuple(sorted(changed)))
        payload = {'transaction_id': transaction.tx_id,
                   'change_set_id': latest['change_set_id'] if latest else None}
        if staled_tasks:
            payload['staled_tasks'] = list(staled_tasks)
        if set_aside:
            payload['notes'] = [background.TYPED_INSTEAD]       # DP-8792
        payload.update(_entity_numbers(session, command))
        return OperationResult('accepted', command.operation, session.revisions,
                               tuple(sorted(changed)), invalidated,
                               payload=payload)

    def _commit_working_copy(self, session: CaseSession, command: Command) -> OperationResult:
        """Commit a pre-built editable working copy through the facade (§4.6).

        The in-process desktop GUI is the highest authority and holds the real
        state object, so it may hand the facade an already-checked-out working
        copy (from ``client.checkout``) to commit atomically — the edit still
        goes through the command dispatcher, revision domains, change-set, and
        event journal, so views hold no direct ``ProjectState`` write path.

        This command is intentionally NOT reachable over the local API:
        a serialized JSON body cannot supply a live editable db, and the type
        guard below rejects anything that is not one.
        """
        session.require_writable()
        data = command.parameters.get('working_copy')
        if not (hasattr(data, '_content') and hasattr(data, '_base') and getattr(data, '_editable', False)):
            raise ValidationFailedError('commit_working_copy requires an editable working copy')
        action = command.parameters.get('action') or 'gui edit'
        reason = command.parameters.get('reason') or f'actor={command.actor.id}'
        # Read here, where the published parameters are found.
        target = command.parameters.get('target')
        # DP-7864. The steps of the same action, taken since this mark.
        since = command.parameters.get('since')
        try:
            refuse_locked_edit(session, data)
        except ConcurrentEditError as error:
            raise RevisionConflictError(
                'another change landed while this working copy was open',
                details={'paths': list(error.paths)}) from error
        parts = _parts_to_remove(session, data)
        if parts is None:
            return self._commit_copy(
                session, command, data, action, reason, target, since=since)

        async def without_parts():
            changes = await asyncio.to_thread(
                _take_parts_out, session, data, parts)
            return self._commit_copy(session, command, data, action, reason,
                                     target, changes)
        return without_parts()

    def _commit_copy(self, session: CaseSession, command: Command, data,
                     action: str, reason: str, target,
                     parts=(), since=None) -> OperationResult:
        if not parts and not data.isChanged():
            # DP-7864. OK on a form nobody changed is no step of the history:
            # the Undo after it undid nothing.
            if since is not None:
                session.state.fold_since(since, action)
            return OperationResult(
                'accepted', command.operation, session.revisions,
                payload={'transaction_id': None, 'no_op': True,
                         'remapped_keys': {}})
        before, held = _referenced_geometry_ids(session), _geometry_parts(session)
        known = session.latest_change_set()
        try:
            _ask_again(session, data)
            transaction = session.state.commit(
                data, action=action, source=_source(command.source),
                target=target, reason=reason)
        except ConcurrentEditError as error:
            # The copy this dialog held is stale on the leaves it changed.
            # Same shape as any other revision conflict, plus the leaves, so
            # the dialog can name what to reopen instead of guessing.
            raise RevisionConflictError(
                'another change landed while this working copy was open',
                details={'paths': list(error.paths)}) from error
        if since is not None:
            session.state.fold_since(since, action)
        _record_parts(session, parts, held)
        _sync_geometry_store(session, before)
        latest = session.latest_change_set()
        if latest is known:
            latest = None           # DP-8999: it only moved the place
        # Plan 32 W4 (DP-242). A working copy handed in whole says nothing
        # about which fields moved, so there is no stage to scope to and the
        # honest answer is the widest one: from the first stage onwards, which
        # is every stage. A dialog that wants the narrow answer patches fields
        # through `configuration.patch`, where the registry supplies it.
        _publish_verdict_staleness(session, _WHOLE_WORKING_COPY_STALES, ())
        # DP-16. The merge renumbers an element when another copy had already
        # taken the key this one allocated. The caller is still holding the key
        # it was handed, so the move has to come back with the result rather
        # than only living on the working copy.
        return OperationResult('accepted', command.operation, session.revisions,
                               invalidated_outputs=_WHOLE_WORKING_COPY_STALES,
                               payload={'transaction_id': transaction.tx_id,
                                        'remapped_keys': getattr(
                                            data, 'remappedKeys', dict)(),
                                        'change_set_id': latest['change_set_id'] if latest else None})

    def _dry_run(self, session: CaseSession, command: Command) -> OperationResult:
        """Validate a patch and report the diff/invalidation without mutating.

        The patch is made on a working copy, which is thrown away (DP-7288).
        """
        changed, data = self._prepared_patch(
            session, command, command.parameters.get('patch'))
        diff = [{'field_id': field_id, **values} for field_id, values in sorted(changed.items())]
        return OperationResult('accepted', command.operation, session.revisions,
                               tuple(sorted(changed)),
                               _invalidation_for(changed, _session_engine(session)),
                               payload={'dry_run': True, 'diff': diff,
                                        'would_change': bool(changed),
                                        **_entity_numbers(
                                            session, command, data)})

    # -- entity collection commands ---------------------------------------- #

    def _geometry_primitive_create(self, session: CaseSession,
                                   command: Command) -> OperationResult:
        # DP-7677. Every shape the window draws, the open ones too.
        from foammesh.core.geometry.shape_rules import (
            JUDGED_SHAPES as primitive_shapes)

        fields = dict(command.parameters.get('fields') or {})
        if not fields and _preview_asked(command):
            _draw_shape(session, None)          # the drawing is taken away
            return _previewed(session, command, False)
        if fields.get('shape') not in primitive_shapes:
            raise ValidationFailedError('unsupported geometry primitive', details={
                'shape': fields.get('shape'), 'supported': sorted(primitive_shapes)})
        fields.setdefault('geometry_type', 'volume')
        fields.setdefault('cfd_type', 'none')
        translated = replace(command, parameters={**command.parameters, 'fields': fields})
        return self._make_collection_create(
            'geometry.items', primitive=True)(session, translated)

    def _make_collection_create(self, collection_id: str, *,
                                primitive: bool = False) -> Callable:
        def handler(session: CaseSession, command: Command) -> OperationResult:
            session.require_writable()
            preview = (collection_id == 'geometry.items'
                       and _preview_asked(command))
            adapter = self.entities[collection_id]
            fields = command.parameters.get('fields') or {}
            self._precheck_band_fields(collection_id, fields)
            normalized = adapter.normalize_patch(fields) if fields else {}
            # Plan 49 SR8. The role fields go through the surface tab's
            # planner; read-only and retired fields are refused by name.
            intent_edit = (pop_intent_fields(normalized)
                           if collection_id == 'geometry.items' else None)
            # DP-6008. The Interface pairs table makes cyclic pairs only.
            screen_pair_coupling(collection_id, None, adapter.storage_path,
                                 None, normalized, created=True)
            self._validate_collection_scope(
                session, collection_id, normalized)
            self._refuse_unknown_surface_reference(
                session, collection_id, normalized)
            self._stamp_surface_reference(session, collection_id, normalized)
            data = session.state.checkout()
            if collection_id == 'geometry.items':
                row_identity.judge_shape_name(data, None, normalized)
            # DP-6678. A form the method or the target cannot make.
            screen_pair_form(collection_id, data.data(), normalized)
            key, _element = data.addNewElement(adapter.storage_path)
            for relative_path, value in normalized.items():
                data.setValue(f'{adapter.storage_path}/{key}/{relative_path}', value, relative_path)
            surface_issues = None
            if collection_id == 'geometry.items':
                intent_edit = screen_cfd_type(data, key, normalized,
                                              intent_edit, created=True)
                if intent_edit is not None:
                    surface_issues = write_surface_edit(data, [key],
                                                        intent_edit)
            self._layers_start_as_the_others(  # DP-595
                collection_id, data, adapter.storage_path, key, normalized)
            if collection_id == 'meshing.castellation.surface_refinements':
                # DP-8429. The case has had its say with the group. The mark
                # came as a step of its own, between the group and its faces.
                walls_default.mark_with_group(data, key)
            note = self._keep_thickness_kinds(  # DP-8186
                session, collection_id, data, adapter.storage_path, key,
                normalized, created=True)
            self._validate_collection_row(
                collection_id, data, f'{adapter.storage_path}/{key}',
                normalized)
            _relate_periodic_edit(session, collection_id, data,
                                  f'{adapter.storage_path}/{key}')
            refuse_locked_edit(session, data)
            self._refuse_unreadable_row(
                collection_id, data, f'{adapter.storage_path}/{key}')
            if collection_id == 'geometry.items':
                imported_surfaces.give_surface(session, data, key)  # DP-7758
            surfaces = []
            if primitive and normalized.get('gType') == 'volume':
                # DP-7285. The surfaces the shape dialog makes, in one step
                # with the volume they bound.
                from foammesh.core.geometry.rows import add_primitive_surfaces
                surfaces = add_primitive_surfaces(
                    data, key, normalized['name'], normalized['shape'])
            if collection_id == 'geometry.items':
                _refuse_zone_in_zone(session, data, key, normalized)
                if preview:
                    return _shape_previewed(session, command, data, key)
                _draw_shape(session, None)
            _ask_again(session, data)
            skipped = _skipped_steps_set(session, command, data)
            transaction = session.state.commit(
                data, action=row_action('create', collection_id), source=_source(command.source),
                target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
            staled = _mark_skipped_steps_set(session, command, skipped)
            # DP-16. The entity id handed back has to be the one the element
            # ended up under: a merge that found the allocated key already
            # taken moves the new element rather than refusing it.
            key = data.remappedKey(adapter.storage_path, key)
            result = self._collection_result(session, command, collection_id, key, transaction)
            if staled:
                result.payload['staled_tasks'] = staled
            if surfaces:
                result.payload['surface_ids'] = [
                    data.remappedKey(adapter.storage_path, surface)
                    for surface in surfaces]
            if note:
                result = replace(result, warnings=(*result.warnings, note))
            return _with_surface_issues(session, result, surface_issues)
        return handler

    def _refuse_unreadable_row(self, collection_id: str, data,
                               row_path: str) -> None:
        """Refuse a new row the case could not be opened with again.

        DP-6988. A row starts from the schema's defaults, and the default of a
        required text (a name, the scope of a pair) is empty, which opening a
        case refuses. A create that left one out stored it all the same, and
        the case could not be opened once it was saved. The row is read here
        as the open reads it.
        """
        from foammesh.support.simple_db.simple_schema import ValidationError
        try:
            data.checkReadable(row_path)
        except ValidationError as error:
            path = (error.path or error.name or '').strip('/')
            field, title = next((
                (relative_id, element.descriptor.title)
                for relative_id, element in
                self.entities[collection_id].fields.items()
                if element.relative_path == path), (path, path))
            raise ValidationFailedError(
                f'{title} {error.message}.', details={
                    'collection': collection_id, 'field': field,
                    'error': error.message}) from error

    def _make_collection_patch(self, collection_id: str) -> Callable:
        def handler(session: CaseSession, command: Command) -> OperationResult:
            session.require_writable()
            preview = (collection_id == 'geometry.items'
                       and _preview_asked(command))
            if collection_id == 'geometry.items' and rows_of(command):
                if preview:
                    raise ValidationFailedError(
                        'preview draws one shape: name it with entity_id')
                return self._bind_rows(session, command, rows_of(command))
            adapter = self.entities[collection_id]
            key = str(command.parameters.get('entity_id', ''))
            data = session.state.checkout()
            if not data.hasElement(adapter.storage_path, key):
                raise ValidationFailedError('entity does not exist', details={
                    'collection': collection_id, 'entity_id': key})
            self._precheck_band_fields(
                collection_id, command.parameters.get('fields') or {})
            normalized = adapter.normalize_patch(command.parameters.get('fields') or {})
            if collection_id == 'geometry.items':
                row_identity.refuse_other_surface(data, key, normalized)
                row_identity.judge_shape_name(data, key, normalized)
            # Plan 49 SR8. As at create: the role fields go through the
            # surface tab's planner, read-only and retired ones are refused.
            intent_edit = (pop_intent_fields(normalized, key)
                           if collection_id == 'geometry.items' else None)
            screen_pair_coupling(collection_id, data, adapter.storage_path,
                                 key, normalized, created=False)  # DP-6008
            if 'form' in normalized:                             # DP-6678
                screen_pair_form(
                    collection_id, data.data(), normalized, key,
                    stored=data.getValue(
                        f'{adapter.storage_path}/{key}/form'))
            self._validate_collection_scope(
                session, collection_id, normalized)
            self._refuse_unknown_surface_reference(
                session, collection_id, normalized,
                stored=data.getValue(
                    f'{adapter.storage_path}/{key}/surfaceRef')
                if collection_id == 'gmsh.surface_sizes.controls' else '')
            self._stamp_surface_reference(session, collection_id, normalized)
            surface_issues = None
            if collection_id == 'geometry.items':
                intent_edit = screen_cfd_type(data, key, normalized,
                                              intent_edit, created=False)
            if collection_id == 'meshing.castellation.surface_refinements':
                self._forget_unread_zone_point(
                    data, f'{adapter.storage_path}/{key}', normalized)
            kinds = self._thickness_kinds(
                collection_id, data, f'{adapter.storage_path}/{key}')
            group = (data.getValue(f'{adapter.storage_path}/{key}/groupName')
                     if collection_id in self._GROUP_NAMED
                     and 'groupName' in normalized else None)
            for relative_path, value in normalized.items():
                data.setValue(f'{adapter.storage_path}/{key}/{relative_path}', value, relative_path)
            kept_note = self._keep_thickness_kinds(  # DP-8186
                session, collection_id, data, adapter.storage_path, key,
                normalized, kinds)
            if (collection_id == 'geometry.items'
                    and imported_surfaces.NAMING & set(normalized)):
                imported_surfaces.give_surface(session, data, key)  # DP-7758
            if intent_edit is not None:
                surface_issues = write_surface_edit(data, [key], intent_edit)
            if collection_id == 'geometry.items':
                _refuse_zone_in_zone(session, data, key, normalized)
            self._validate_collection_row(
                collection_id, data, f'{adapter.storage_path}/{key}',
                normalized)
            _relate_periodic_edit(session, collection_id, data,
                                  f'{adapter.storage_path}/{key}')
            if preview:
                return _shape_previewed(session, command, data, key)
            if collection_id == 'geometry.items':
                _draw_shape(session, None)
            if not data.isChanged():
                # DP-7864. The row as it is stored: no step of the history.
                return OperationResult(
                    'accepted', command.operation, session.revisions,
                    payload={'transaction_id': None, 'no_op': True,
                             'entity_id': key})
            if group is not None:
                volume_bands.follow_group(data, adapter.storage_path, group,
                                          normalized['groupName'])
            refuse_locked_edit(session, data)
            # DP-7619. A boundary has one name: the mesh's moves with the row's.
            renamed = (self.domain.rename_with_row(session, data, key)
                       if collection_id == 'geometry.items'
                       and 'name' in normalized else None)
            note = kept_note
            _ask_again(session, data)
            skipped = _skipped_steps_set(session, command, data)
            try:
                transaction = session.state.commit(
                    data, action=row_action('edit', collection_id), source=_source(command.source),
                    target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
            except Exception:
                if renamed is not None:
                    renamed(command.operation, failed=True)
                raise
            staled = _mark_skipped_steps_set(session, command, skipped)
            if group is not None:
                from foammesh.core.sizing.service import follow_group
                follow_group(session.case_path, collection_id, group,
                             normalized['groupName'])
            if renamed is not None:
                note = renamed(command.operation, failed=False) or note
            result = self._collection_result(session, command, collection_id, key, transaction)
            if staled:
                result.payload['staled_tasks'] = staled
            if note:
                result = replace(result, warnings=(*result.warnings, note))
            return _with_surface_issues(session, result, surface_issues)
        return handler

    def _bind_rows(self, session: CaseSession, command: Command,
                   rows) -> OperationResult:
        """Bind many geometry rows to their groups: all of them or none.

        DP-8265. The same rules as for one row, one transaction, one step of
        the history and one redraw of the window for the whole set.
        """
        collection_id = 'geometry.items'
        adapter = self.entities[collection_id]
        data = session.state.checkout()
        for key, fields in rows.items():
            if not data.hasElement(adapter.storage_path, key):
                raise ValidationFailedError('entity does not exist', details={
                    'collection': collection_id, 'entity_id': key})
            normalized = adapter.normalize_patch(fields)
            other = sorted(set(normalized) - set(GROUPS))
            if other:
                raise ValidationFailedError(
                    'only the groups of many rows are changed together',
                    details={'collection': collection_id, 'fields': other})
            path = f'{adapter.storage_path}/{key}'
            for name, value in normalized.items():
                data.setValue(f'{path}/{name}', value, name)
            self._validate_collection_row(
                collection_id, data, path, normalized)
        payload = {'entity_ids': list(rows)}
        if not data.isChanged():                                # DP-7864
            return OperationResult(
                'accepted', command.operation, session.revisions,
                payload={'transaction_id': None, 'no_op': True, **payload})
        refuse_locked_edit(session, data)
        _ask_again(session, data)
        skipped = _skipped_steps_set(session, command, data)
        transaction = session.state.commit(
            data, action=row_action('edit', collection_id),
            source=_source(command.source), target=collection_id,
            reason=f'actor={command.actor.id}')
        staled = _mark_skipped_steps_set(session, command, skipped)
        if staled:
            payload['staled_tasks'] = staled
        latest = session.latest_change_set()
        return OperationResult(
            'accepted', command.operation, session.revisions,
            tuple(f'{collection_id}/{key}' for key in rows),
            ('mesh', 'quality'),
            payload={**payload, 'transaction_id': transaction.tx_id,
                     'change_set_id': (latest['change_set_id'] if latest
                                       else None)})

    @staticmethod
    def _validate_configuration_patch(changed: dict, data) -> None:
        """Rules a scalar field is judged by against the rest of the case.

        DP-577 (field audit 0924 snappy-front D4). The bounding Hex6 was a
        raw integer: an id naming no geometry row was saved and changed
        nothing, and the id of a plain ``hex`` refinement box was saved and
        dropped that box's refinement. Only a ``hex6`` volume can be the
        background block, so any other id is refused here, by name.
        """
        _refuse_unreadable_rows(changed)
        field_id = 'meshing.base_grid.bounding_hex6'
        if field_id not in changed:
            return
        selected = changed[field_id].get('after')
        if selected is None:
            return

        def shape_of(row):
            try:
                value = row.value('shape')
            except Exception:  # noqa: BLE001 - a row without a shape
                return None
            return getattr(value, 'value', value)

        try:
            rows = {str(key): row
                    for key, row in dict(data.getElements('geometry')).items()}
        except Exception:  # noqa: BLE001 - no geometry: nothing can match
            rows = {}
        row = rows.get(str(selected))
        shape = shape_of(row) if row is not None else None
        if shape == 'hex6':
            return
        hex6 = sorted(key for key, candidate in rows.items()
                      if shape_of(candidate) == 'hex6')
        found = ('names no geometry row' if row is None
                 else f'names a {shape} volume, not a hex6')
        offered = (', '.join(hex6) if hex6 else
                   'none; model a Hex6 volume first, or leave it empty for '
                   'the block derived from the geometry')
        raise ValidationFailedError(
            f'Bounding hex6 {selected} {found}. It must be the id of a Hex6 '
            f'volume in this case ({offered}).',
            details={'field': field_id, 'error': 'not_a_hex6',
                     'value': selected, 'hex6_ids': hex6})

    @staticmethod
    def _layers_start_as_the_others(collection_id: str, data,
                                    storage_path: str, key: str,
                                    normalized) -> None:
        """A new layer group takes the ``relativeSizes`` the others have.

        DP-595. DP-8134: a change of it on one group is that group's alone.
        It was copied to every group, since OpenFOAM 13 reads it once for all
        of them, and the shares of the others were read as metres from then
        on: 0.3 of the wall cell became 300 mm, and no layer grew there. The
        writer puts groups that differ into one unit
        (``CaseBuilder._layers_in_one_unit``).
        """
        if (collection_id != 'meshing.layers.groups'
                or 'relativeSizes' in (normalized or {})):
            return
        others = [other for other in data.getKeys(storage_path)
                  if str(other) != str(key)]
        if others:
            data.setValue(
                f'{storage_path}/{key}/relativeSizes',
                data.getValue(f'{storage_path}/{others[0]}/relativeSizes'),
                'relativeSizes')

    @staticmethod
    def _thickness_kinds(collection_id: str, data, row_path: str):
        """``(thickness model, Relative sizes)`` of a layer group."""
        if collection_id != 'meshing.layers.groups':
            return None
        model, relative = (data.getValue(f'{row_path}/{name}')
                           for name in ('thicknessModel', 'relativeSizes'))
        return str(getattr(model, 'value', model)), bool(relative)

    def _keep_thickness_kinds(self, session, collection_id: str, data,
                              storage_path: str, key: str, normalized,
                              before=('finalAndExpansion', True),
                              created: bool = False) -> str:
        """The thicknesses of a layer group stay what they stand for.

        DP-8186. Relative sizes switched off left 0.5 of the wall cell as
        0.5 m. A thickness that comes with the switch is taken as given; the
        others are put into the kind they are now, from the smallest cell at
        the group's walls, as the writer does for groups that differ
        (DP-8134). Returns what was changed; a cell that is not known yet
        refuses the switch. *before* is what a new group starts from.
        """
        row_path = f'{storage_path}/{key}'
        after = self._thickness_kinds(collection_id, data, row_path)
        if after is None or after == before:
            return ''
        from foammesh.core.meshing.layers import (
            THICKNESS_NAMES, in_the_other_kind, thickness_is_read,
            thickness_is_share)
        turned = [name for name in THICKNESS_NAMES
                  if name not in normalized
                  and thickness_is_share(name, *before)
                  != thickness_is_share(name, *after)]
        if not turned:
            return ''
        read = [name for name in turned if thickness_is_read(name, after[0])]
        group = str(data.getValue(f'{row_path}/groupName') or '')
        cell = self._layer_wall_cell(session, data, row_path, key)
        if cell is None:
            if not read:
                return ''
            if created and 'relativeSizes' not in normalized:
                # Only taken over from the other groups: the new one keeps
                # its shares, and the writer puts the groups into one unit.
                data.setValue(f'{row_path}/relativeSizes', True,
                              'relativeSizes')
                return self._keep_thickness_kinds(
                    session, collection_id, data, storage_path, key,
                    normalized)
            names = ', '.join(THICKNESS_NAMES[name] for name in read)
            raise ValidationFailedError(
                f'{names} of layer group {group}: with this change a share '
                f'of the cell at the wall would be read as a length, or the '
                f'reverse, and the size of that cell is not known yet. '
                f'Import the geometry and set the base grid first, or send '
                f'these thicknesses in the same edit.',
                details={'collection': collection_id, 'entity_id': str(key),
                         'error': 'wall_cell_unknown', 'fields': read})
        said = []
        for name in turned:
            path = f'{row_path}/{name}'
            share = thickness_is_share(name, *after)
            old = float(data.getValue(path))
            new = in_the_other_kind(old, share, cell)
            data.setValue(path, new, name)
            if name in read:
                said.append(
                    f'{THICKNESS_NAMES[name]} from '
                    + (f'{old:g} m to {new:g} of the cell' if share else
                       f'{old:g} of the cell to {new:g} m'))
        return (f'Layer group {group}: {", ".join(said)}, so that it stays '
                f'as thick; the cell at its walls is {cell:.4g} m.'
                if said else '')

    def _layer_wall_cell(self, session, data, row_path: str, key):
        """The smallest cell at the walls of one layer group, or None."""
        from foammesh.core.geometry import BBox
        from foammesh.openfoam.case_builder import CaseBuilder

        from .default_layers import surface_groups
        try:
            bounds = self.domain._generation_bounds(session)
            pattern = data.getValue(f'{row_path}/patchPattern')
            by_pattern = str(getattr(
                value := data.getValue(f'{row_path}/patchSelector'),
                'value', value)) == 'pattern'
            walls = [other for other in data.getKeys('geometry') if str(key) in
                     (str(data.getValue(f'geometry/{other}/{side}'))
                      for side in ('layerGroup', 'slaveLayerGroup'))]
            builder = CaseBuilder(
                data, None if bounds is None else BBox(*bounds))
            if by_pattern:
                builder.take_groups(surface_groups(session.case_path, data))
            return builder.layer_wall_cell(
                walls, str(pattern or '') if by_pattern else '')
        except Exception:  # noqa: BLE001 - said by the caller, by name
            logger.debug('no wall cell for layer group %s', key, exc_info=True)
            return None

    @staticmethod
    def _validate_collection_row(collection_id: str, data, row_path: str,
                                 normalized=None) -> None:
        """Rules that join two fields of one row, checked on the merged row.

        DP-575 (field audit 0924 snappy-front D2). Each surface level was
        validated alone, so a minimum above the maximum was saved and written
        as ``level (4 2)``, and OF13 then died at launch on it
        (``refinementSurfaces.C``: "Illegal level specification").
        """
        if collection_id == 'geometry.items':
            # DP-578: judged only when the binding is what this edit sets, so
            # a row bound before the rule can still be renamed or unbound.
            if 'castellationGroup' in (normalized or {}):
                FoamMeshFacade._validate_surface_group_binding(data, row_path)
            # DP-7146. A span group may only be bound to an imported body.
            if {'castellationGroup', 'shape'} & set(normalized or {}):
                FoamMeshFacade._validate_span_volume(
                    data, volume_path=row_path)
            # Plan 49 SR3 (DP-5833). A periodic side may not become a region
            # interface, a baffle or an internal face while its pair names it.
            if {'surfaceRole', 'cfdType'} & set(normalized or {}):
                from foammesh.db.surface_intent import surface_role_conflict
                conflict = surface_role_conflict(
                    data.data(), row_path.rsplit('/', 1)[-1])
                if conflict is not None:
                    raise ValidationFailedError(conflict['message'], details={
                        'collection': collection_id,
                        'error': 'periodic_side_conflict',
                        'surface': conflict['surface'],
                        'pair': conflict['pair'],
                        'reason': conflict['reason'],
                        'remedy': conflict['remedy']})
            FoamMeshFacade._validate_shape_numbers(data, row_path, normalized)
            return
        if collection_id.startswith('base_grid.'):
            FoamMeshFacade._validate_base_grid_row(
                collection_id, data, row_path, normalized or {})
            return
        # LY13-D1 (DP-2370..): what the legacy dialogs refused at entry.
        FoamMeshFacade._validate_group_name(collection_id, data, row_path,
                                            normalized)
        if collection_id == 'meshing.castellation.volume_bands':
            FoamMeshFacade._validate_volume_band(data, row_path, normalized)
            return
        if (collection_id == 'meshing.castellation.volume_refinements'
                and 'mode' in (normalized or {})):
            FoamMeshFacade._validate_span_volume(data, group_path=row_path)
            return
        if collection_id != 'meshing.castellation.surface_refinements':
            return
        FoamMeshFacade._validate_surface_group_entry(data, row_path,
                                                     normalized)
        try:
            minimum = data.getValue(f'{row_path}/surfaceRefinement/minimumLevel')
            maximum = data.getValue(f'{row_path}/surfaceRefinement/maximumLevel')
        except Exception:  # noqa: BLE001 - a row without levels has no rule
            return
        if minimum is None or maximum is None:
            return
        if int(minimum) > int(maximum):
            raise ValidationFailedError(
                f'Minimum level ({int(minimum)}) cannot be above Maximum level '
                f'({int(maximum)}): snappyHexMesh refines a surface between the '
                'two, so the minimum must be 0 to the maximum. Raise the '
                'Maximum level first, then the Minimum level.',
                details={'collection': collection_id,
                         'field': 'surface_refinement.minimum_level',
                         'error': 'minimum_above_maximum',
                         'minimum_level': int(minimum),
                         'maximum_level': int(maximum)})

    @staticmethod
    def _validate_base_grid_row(collection_id: str, data, row_path: str,
                                normalized) -> None:
        """What a hand-written block, patch or merge pair may not say.

        DP-9086, DP-9071, DP-9073. Each was stored and only the run refused
        it, one with OpenFOAM's own words and none naming the row. Judged
        only when this edit sets the value, so an older row can be edited.
        """
        def text(key):
            try:
                value = data.getValue(f'{row_path}/{key}')
            except Exception:  # noqa: BLE001 - absent: nothing to judge
                return ''
            return '' if value is None else str(value).strip()

        def refuse(message, field):
            raise ValidationFailedError(message, details={
                'collection': collection_id, 'field': field,
                'error': 'base_grid_row'})

        count = 0
        if {'vertices', 'faces'} & set(normalized):
            count = len(data.getKeys('baseGrid/vertices'))

        def corners(words, size, who, field):
            said = words.replace(',', ' ').split()
            if not all(word.isdigit() for word in said):
                refuse(f'{who}: vertex numbers are whole numbers from 0, '
                       f'such as {"0 1 2 3 4 5 6 7" if size == 8 else "0 4 7 3"}.',
                       field)
            if len(said) != size:
                refuse(f'{who}: "{words.strip()}" has {len(said)} vertex '
                       f'numbers; {size} are needed.', field)
            for word in said:
                if count and int(word) >= count:
                    refuse(f'{who}: there is no vertex {int(word)}; the '
                           f'vertices are numbered 0 to {count - 1}.', field)
            if len(set(said)) != size:
                refuse(f'{who}: "{words.strip()}" uses a vertex twice.',
                       field)

        name = text('name') if collection_id != 'base_grid.merge_pairs' else ''
        if collection_id == 'base_grid.blocks' and 'vertices' in normalized:
            who = f'Block "{name}"' if name else 'This block'
            corners(text('vertices').replace('(', ' ').replace(')', ' '), 8,
                    who, 'vertices')
        elif collection_id == 'base_grid.patches' and 'faces' in normalized:
            who = f'Patch "{name}"' if name else 'This patch'
            faces = text('faces')
            chunks = ([part for part in
                       faces.replace('(', ' ').split(')') if part.strip()]
                      if '(' in faces else [faces] if faces else [])
            for chunk in chunks:
                corners(chunk, 4, who, 'faces')
        elif (collection_id == 'base_grid.merge_pairs'
              and {'master', 'slave'} & set(normalized)):
            first, second = text('master'), text('slave')
            if first and first == second:
                refuse(f'"{first}" cannot be merged with itself. Choose two '
                       'different patches.', 'slave')

    #: The stored keys whose edit asks for the shape's numbers to be judged.
    _SHAPE_KEYS = ('shape', 'radius', 'innerRadius')

    @staticmethod
    def _validate_shape_numbers(data, row_path: str, normalized=None) -> None:
        """Dialog review API parity: refuse what the volume dialog refuses.

        The Add/Edit Volume dialog and its plane / disk / plate page grey OK
        and say the rule under the fields (``core/geometry/shape_rules.py``);
        the same row sent here is refused with the same sentence. Judged
        only when this edit sets the shape or one of its numbers, so a row
        saved before the rule can still be renamed or retyped.
        """
        from foammesh.core.geometry import shape_rules

        touched = set(normalized or {})
        if not (touched & set(FoamMeshFacade._SHAPE_KEYS)
                or any(k.startswith(('point1/', 'point2/')) for k in touched)):
            return

        def value(key, default=None):
            try:
                found = data.getValue(f'{row_path}/{key}')
            except Exception:  # noqa: BLE001 - absent: the schema default
                return default
            return default if found is None else found

        shape = str(getattr(value('shape', ''), 'value', value('shape', '')))
        gtype = str(getattr(value('gType', ''), 'value', value('gType', '')))
        if shape not in shape_rules.JUDGED_SHAPES:
            return
        # A volume's own surfaces copy its shape and carry no numbers.
        if shape in shape_rules.CLOSED_SHAPES and gtype == 'surface':
            return

        def vector(key, default):
            return tuple(float(value(f'{key}/{axis}', d))
                         for axis, d in zip('xyz', default))

        try:
            problem = shape_rules.shape_problem(
                shape, vector('point1', (0, 0, 0)), vector('point2', (1, 1, 1)),
                radius=value('radius', 1.0),
                inner_radius=value('innerRadius', 0.0))
        except (TypeError, ValueError):
            return          # a non-number is the schema's to refuse
        if problem:
            raise ValidationFailedError(problem, details={
                'collection': 'geometry.items', 'error': 'shape_rule',
                'shape': shape, 'reason': problem})

    #: Collections whose rows are looked up by ``groupName``: the feature and
    #: volume bands attach to a group by that name, so two rows sharing one
    #: make the attachment ambiguous.
    _GROUP_NAMED = ('meshing.castellation.surface_refinements',
                    'meshing.castellation.volume_refinements',
                    'meshing.layers.groups')

    @staticmethod
    def _validate_group_name(collection_id: str, data, row_path: str,
                             normalized) -> None:
        """Refuse a group name another group already holds.

        LY13-D1 (DP-2370). The legacy surface, volume and layer dialogs said
        ``Group name "x" already exists.`` before they saved; the guided
        editor created the duplicate, and ``feature_bands`` / ``volume_bands``
        (which attach by group name) then read both groups' rows for each.
        Checked on create and rename only, so a row already saved under a
        duplicate name can still be edited in its other fields.
        """
        if collection_id == 'regions.items':
            # Legacy region page: 'Region "x" already exists.'
            storage_path, _, key = row_path.rpartition('/')
            if 'name' not in (normalized or {}):
                return
            name = str(data.getValue(row_path + '/name') or '').strip()
            for other in data.getKeys(storage_path) if name else ():
                if str(other) != key and str(data.getValue(
                        f'{storage_path}/{other}/name') or '').strip() == name:
                    raise ValidationFailedError(
                        f'Region "{name}" already exists. Choose another '
                        'name.',
                        details={'collection': collection_id,
                                 'field': 'name',
                                 'error': 'duplicate_region_name',
                                 'value': name})
            return
        if collection_id not in FoamMeshFacade._GROUP_NAMED:
            return
        if 'groupName' not in (normalized or {}):
            return
        storage_path, _, key = row_path.rpartition('/')
        name = str(data.getValue(row_path + '/groupName') or '').strip()
        if not name:
            return
        for other in data.getKeys(storage_path):
            if str(other) == key:
                continue
            if str(data.getValue(f'{storage_path}/{other}/groupName')
                   or '').strip() == name:
                raise ValidationFailedError(
                    f'Group name "{name}" already exists. Two groups with '
                    'one name cannot be told apart by the distance bands '
                    'that attach to a group by its name; choose another '
                    'name.',
                    details={'collection': collection_id,
                             'field': 'group_name',
                             'error': 'duplicate_group_name',
                             'value': name})

    @staticmethod
    def _zone_point_given(data, row_path: str) -> bool:
        return any(
            float(data.getValue(f'{row_path}/zoneInsidePoint/{axis}') or 0)
            for axis in ('x', 'y', 'z'))

    @staticmethod
    def _by_zone_point(mode) -> bool:
        return str(getattr(mode, 'value', mode)) == 'insidePoint'

    @staticmethod
    def _forget_unread_zone_point(data, row_path: str, normalized) -> None:
        """DP-8088. A row that starts to choose its zone by a point has none
        from before, unless a coordinate stands in it.

        The form of a group sent its three zeros with every OK, and each such
        group was marked as having its point; those marks are in saved cases.
        """
        if (FoamMeshFacade._by_zone_point(normalized.get('zoneMode'))
                and not FoamMeshFacade._by_zone_point(
                    data.getValue(f'{row_path}/zoneMode'))
                and bool(data.getValue(f'{row_path}/zoneInsidePointSet'))
                and not FoamMeshFacade._zone_point_given(data, row_path)):
            data.setValue(f'{row_path}/zoneInsidePointSet', False)

    @staticmethod
    def _validate_surface_group_entry(data, row_path: str,
                                      normalized) -> None:
        """A patch group is a word; a point zone needs its point.

        LY13-D1 (DP-2371, DP-2372). Both used to be refused only by the
        legacy dialog. The point is the worse case: ``insidePoint`` with no
        point used to be written as ``(0 0 0)``, a seed nobody placed, and
        the zone came out wrong without a word.
        """
        normalized = normalized or {}
        if 'patchGroups' in normalized:
            raw = data.getValue(f'{row_path}/patchGroups')
            for name in str(raw or '').replace(',', ' ').split():
                if not name.replace('_', '').replace('.', '').isalnum():
                    raise ValidationFailedError(
                        f'"{name}" is not a patch group name. A group name '
                        'is an OpenFOAM word: letters, digits, _ and . only.',
                        details={'field': 'patch_groups',
                                 'error': 'invalid_patch_group',
                                 'value': name})
        point_keys = [key for key in normalized
                      if key.startswith('zoneInsidePoint/')]
        mark = 'zoneInsidePointSet'
        if not point_keys and not {'zoneMode', mark} & set(normalized):
            return
        by_point = FoamMeshFacade._by_zone_point(
            data.getValue(f'{row_path}/zoneMode'))
        given = FoamMeshFacade._zone_point_given(data, row_path)
        # The mark tells a seed typed at the origin from the (0 0 0) every
        # row starts with; the case builder reads it too. DP-8088: three
        # zeros are a point only where the zone is chosen by one, and not
        # where the sender says that nobody typed them.
        if point_keys and (given or (by_point and mark not in normalized)):
            data.setValue(f'{row_path}/{mark}', True)
        if not by_point or given or bool(data.getValue(f'{row_path}/{mark}')):
            return
        raise ValidationFailedError(
            'A cell zone selected by a point needs the point. Give a '
            'coordinate inside the region you want; for the origin, type 0.',
            details={'field': 'zone_inside_point',
                     'error': 'zone_point_missing'})

    @staticmethod
    def _precheck_band_fields(collection_id: str, fields) -> None:
        """Say a band's range in words before the schema says it in code.

        LY13-D1 (DP-2373). The schema refuses a zero distance or a negative
        level with "entity value failed validation"; the legacy dialog said
        which band and what to do.
        """
        if collection_id != 'meshing.castellation.volume_bands':
            return
        try:
            if 'distance' in fields and float(fields['distance']) <= 0:
                raise ValidationFailedError(
                    f'This band has a distance of {float(fields["distance"]):g}. '
                    'Every band has to reach a positive distance.',
                    details={'field': 'volume_band.distance',
                             'error': 'band_distance'})
            if 'level' in fields and int(fields['level']) < 0:
                raise ValidationFailedError(
                    'This band has a negative level.',
                    details={'field': 'volume_band.level',
                             'error': 'band_level'})
        except (TypeError, ValueError):
            return  # not a number: the schema names that

    @staticmethod
    def _validate_volume_band(data, row_path: str, normalized) -> None:
        """The ramp rules OpenFOAM stops the mesher on, judged as they are set.

        LY13-D1 (DP-2373). Legacy ``volume_refinement_dialog._bandError``: a
        band reaches a positive distance at a non-negative level, and the
        group's bands, nearest first, never refine more as they go further.
        The case builder judges the same rules at run time.
        """
        if not ({'groupName', 'distance', 'level'} & set(normalized or {})):
            return
        storage_path, _, key = row_path.rpartition('/')
        group = str(data.getValue(f'{row_path}/groupName') or '')
        rows = []
        for other in data.getKeys(storage_path):
            base = f'{storage_path}/{other}'
            if str(data.getValue(f'{base}/groupName') or '') != group:
                continue
            rows.append((float(data.getValue(f'{base}/distance')),
                         int(data.getValue(f'{base}/level'))))
        rows.sort()
        for index, (distance, level) in enumerate(rows):
            if distance <= 0:
                raise ValidationFailedError(
                    f'Band {index + 1} has a distance of {distance:g}. Every '
                    'band has to reach a positive distance.',
                    details={'field': 'volume_band.distance',
                             'error': 'band_distance'})
            if level < 0:
                raise ValidationFailedError(
                    f'Band {index + 1} has a negative level.',
                    details={'field': 'volume_band.level',
                             'error': 'band_level'})
            if index:
                before = rows[index - 1]
                if distance <= before[0] or level > before[1]:
                    raise ValidationFailedError(
                        f'Band {index + 1} reaches {distance:g} at level '
                        f'{level}, which does not follow band {index} at '
                        f'{before[0]:g}/level {before[1]}. OpenFOAM requires '
                        'increasing distance and non-increasing level.',
                        details={'field': 'volume_band.level',
                                 'error': 'band_order'})

    #: DP-578. The surface shapes the snappy writer can refine as a surface:
    #: a tessellated import and, since DP-668, the closed surface of a box,
    #: sphere or cylinder. The surface of a plane, disk or plate, or a Hex6
    #: face, has no such writer.
    _SURFACE_GROUP_SHAPES = ('triSurfaceMesh', '', None,
                             'hex', 'sphere', 'cylinder')

    #: The volume refinement modes Foundation 13 measures across a
    #: triangulated surface (``refinementRegions.C``).
    _SPAN_MODES = ('insideSpan', 'outsideSpan')
    #: The drawn shapes a span group cannot use: searchable primitives. The
    #: open ones (plane, disk, plate) are written as surface refinements
    #: whatever the mode, so they are not refused here.
    _SPAN_REFUSED_SHAPES = ('hex', 'hex6', 'sphere', 'cylinder')

    @staticmethod
    def _validate_span_volume(data, *, volume_path: str = '',
                              group_path: str = '') -> None:
        """Refuse a span mode on a group bound to a drawn box, sphere or cylinder.

        DP-7146 (Plan 59 r3 lane L2b, F-L2b-2). Every such edit was accepted,
        and the dictionary writer then refused it at the next run -- Base
        grid's Generate grid & Proceed, a step that has nothing to do with
        refinement -- every time. Checked on the row edit that makes the
        pair: the group's mode (``group_path``) or the volume's binding or
        shape (``volume_path``).
        """
        def read(path):
            try:
                value = data.getValue(path)
            except Exception:  # noqa: BLE001 - the row has no such field
                return None
            return getattr(value, 'value', value)

        def check(volume_row: str, group_row: str) -> None:
            if read(f'{volume_row}/gType') != 'volume':
                return
            shape = str(read(f'{volume_row}/shape') or '')
            if shape not in FoamMeshFacade._SPAN_REFUSED_SHAPES:
                return
            mode = str(read(f'{group_row}/mode') or '')
            if mode not in FoamMeshFacade._SPAN_MODES:
                return
            volume = str(read(f'{volume_row}/name') or volume_row)
            group = str(read(f'{group_row}/groupName') or group_row)
            kind = {'hex': 'box', 'hex6': 'box'}.get(shape, shape)
            raise ValidationFailedError(
                f'Volume refinement group {group} is in {mode} mode, which '
                f'measures the span across a triangulated surface, and '
                f'volume {volume} is a drawn {kind}: snappyHexMesh stops on '
                f'that pair ("is not a triSurface as required by refinement '
                f'modes insideSpan and outsideSpan"). Use mode inside, '
                f'outside or distance for a drawn {kind}, or bind the group '
                f'to an imported body.',
                details={'collection': 'meshing.castellation.volume_refinements',
                         'field': 'mode', 'error': 'span_on_primitive_volume',
                         'mode': mode, 'shape': shape, 'volume': volume,
                         'group': group})

        if volume_path:
            group_id = read(f'{volume_path}/castellationGroup')
            if group_id in (None, ''):
                return
            check(volume_path,
                  f'castellation/refinementVolumes/{group_id}')
            return
        group_id = group_path.rsplit('/', 1)[-1]
        try:
            volumes = list(data.getKeys('geometry'))
        except Exception:  # noqa: BLE001 - a case with no geometry yet
            return
        for key in volumes:
            row = f'geometry/{key}'
            if str(read(f'{row}/castellationGroup')) == str(group_id):
                check(row, group_path)

    @staticmethod
    def _validate_surface_group_binding(data, row_path: str) -> None:
        """Refuse binding a primitive's surface to a surface refinement group.

        DP-578 (field audit 0924 snappy-front D5). The picker offered every
        surface row, including the ``<name>_surface`` row the volume dialog
        makes for a box, sphere or cylinder; the writer only refines imported
        surfaces, so a group bound to one wrote nothing and said nothing.
        """
        def read(name):
            try:
                value = data.getValue(f'{row_path}/{name}')
            except Exception:  # noqa: BLE001 - the row has no such field
                return None
            return getattr(value, 'value', value)

        if read('gType') != 'surface' or read('castellationGroup') in (None, ''):
            return
        shape = read('shape')
        if shape in FoamMeshFacade._SURFACE_GROUP_SHAPES:
            return
        raise ValidationFailedError(
            f'Surface {read("name")} is the {shape} surface of a modelled '
            'shape, and a surface refinement group refines imported surfaces '
            'and the surface of a box, sphere or cylinder only; this binding '
            'would write nothing. Refine the shape through '
            'a volume refinement group instead.',
            details={'field': 'castellation_group', 'error': 'primitive_surface',
                     'shape': shape})

    @staticmethod
    def _stamp_surface_reference(session: CaseSession, collection_id: str,
                                 normalized: dict) -> None:
        """Record which prepared boundary a per-surface size row refines.

        Plan 33 W-G1 (FIELD-03). The row asks for a Gmsh surface tag, and a
        tag is a position in import order: renaming, merging or re-importing
        a boundary renumbers them, so every saved row moved onto a different
        face without saying anything. The boundary the tag stands for *now*
        is stamped beside it here, at the one place every authored row goes
        through, and the run resolves the tag from that instead.

        A tag no prepared boundary claims -- or one two of them claim, which
        is not an identity -- leaves the reference empty; such a row is read
        by its number, as it was before, and refused by name if that number
        reaches nothing when the run starts.
        """
        if collection_id != 'gmsh.surface_sizes.controls':
            return
        if 'surfaceId' not in normalized or normalized.get('surfaceRef'):
            return
        from foammesh.core.geometry import PreparedGeometryStore
        from foammesh.core.gmsh.size_fields import surface_reference_for_tag

        try:
            prepared = PreparedGeometryStore(session.case_path).current()
        except (OSError, ValueError):
            return
        if prepared is None:
            return
        reference = surface_reference_for_tag(
            prepared, normalized.get('surfaceId'))
        if reference:
            normalized['surfaceRef'] = reference

    @staticmethod
    def _refuse_unknown_surface_reference(
            session: CaseSession, collection_id: str, normalized: dict,
            stored: str = '') -> None:
        """DP-9136. A *Surface ref* typed by hand names a boundary of the
        prepared geometry. Any text was taken and the run refused it later.
        A reference the row already holds is left to the run to judge."""
        if collection_id != 'gmsh.surface_sizes.controls':
            return
        reference = str(normalized.get('surfaceRef') or '').strip()
        if not reference or reference == str(stored or '').strip():
            return
        from foammesh.core.geometry import PreparedGeometryStore
        from foammesh.core.gmsh.size_fields import surface_tags_for_reference

        try:
            prepared = PreparedGeometryStore(session.case_path).current()
        except (OSError, ValueError):
            return
        if prepared is None or surface_tags_for_reference(prepared,
                                                          reference):
            return
        raise ValidationFailedError(
            f'Surface ref {reference!r} is no boundary of this geometry. '
            'Leave the box empty and pick the surface.', details={
                'collection': collection_id, 'field': 'surface_ref',
                'error': 'unknown_surface_reference'})

    @staticmethod
    def _validate_collection_scope(
            session: CaseSession, collection_id: str,
            normalized: dict) -> None:
        if collection_id not in _SCOPED_COLLECTIONS:
            return
        scope_fields = tuple(
            key for key in ('scopeToken', 'masterScopeToken', 'slaveScopeToken')
            if key in normalized)
        if not scope_fields:
            return
        from foammesh.core.geometry import PreparedGeometryStore
        try:
            prepared = PreparedGeometryStore(session.case_path).current()
        except (OSError, ValueError) as error:
            raise ValidationFailedError(
                f'prepared geometry scope catalogue is invalid: {error}'
            ) from error
        if prepared is None:
            raise ValidationFailedError(
                'prepare the current geometry before adding scoped '
                'controls', details={
                    'collection': collection_id,
                    'field': 'scope_token',
                    'error': 'prepared_geometry_required',
                })
        face_scopes = {
            str(group.get('patch_uuid') or '')
            for group in prepared.group_manifest.get('groups', ())}
        region_scopes = {
            str(region.get('region_uuid') or '')
            for region in prepared.group_manifest.get('regions', ())}
        allowed = (
            region_scopes if collection_id in _REGION_SCOPED_COLLECTIONS
            else face_scopes)
        for field in scope_fields:
            scope_id = str(normalized.get(field) or '').strip()
            if not scope_id and _scope_is_unused(collection_id, normalized):
                # DP-665. A Box, Ball, Cylinder, Frustum or MathEval size
                # field has no geometric scope; its dialog sends a blank one.
                continue
            if not scope_id:
                raise ValidationFailedError(
                    'a stable prepared geometry scope is required', details={
                        'collection': collection_id,
                        'field': field,
                        'error': 'missing_scope',
                    })
            if scope_id not in allowed:
                raise ValidationFailedError(
                    'scope is not a current stable prepared geometry ID',
                    details={
                        'collection': collection_id,
                        'field': field,
                        'scope_id': scope_id,
                        'error': 'orphan_scope',
                        'allowed_scope_ids': sorted(allowed),
                    })

    def _make_collection_remove(self, collection_id: str) -> Callable:
        def handler(session: CaseSession, command: Command) -> OperationResult:
            session.require_writable()
            adapter = self.entities[collection_id]
            key = str(command.parameters.get('entity_id', ''))
            data = session.state.checkout()
            if not data.hasElement(adapter.storage_path, key):
                raise ValidationFailedError('entity does not exist', details={
                    'collection': collection_id, 'entity_id': key})
            if collection_id == 'geometry.items':
                # DP-7278. The Geometry page's own rule: a volume goes with
                # its surfaces, and one of them does not go alone.
                from foammesh.core.geometry.rows import (
                    VolumeSurfaceError, freed_note, remove_geometry)
                freed = []
                try:
                    remove_geometry(data, [key], freed)
                except VolumeSurfaceError as error:
                    raise ValidationFailedError(str(error), details={
                        'collection': collection_id, 'entity_id': key,
                        'volume': error.volume}) from error
            else:
                group = (data.getValue(
                    f'{adapter.storage_path}/{key}/groupName')
                    if collection_id in self._GROUP_NAMED else None)
                data.removeElement(adapter.storage_path, key)
                volume_bands.follow_group(data, adapter.storage_path, group)
            refuse_locked_edit(session, data)

            def removed(parts=()):
                before = _referenced_geometry_ids(session)
                held = _geometry_parts(session) if parts else {}
                skipped = _skipped_steps_set(session, command, data)
                transaction = session.state.commit(
                    data, action=row_action('remove', collection_id), source=_source(command.source),
                    target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
                staled = _mark_skipped_steps_set(session, command, skipped)
                # DP-1211. `geometry.delete` is this handler, and the tree is not
                # the only place a geometry lives.
                _record_parts(session, parts, held)
                _sync_geometry_store(session, before)
                result = self._collection_result(session, command, collection_id, key, transaction)
                if staled:
                    result.payload['staled_tasks'] = staled
                if collection_id == 'geometry.items' and freed:     # DP-8858
                    result = replace(result, warnings=(
                        *result.warnings, freed_note(freed)))
                return result

            parts = (_parts_to_remove(session, data)
                     if collection_id == 'geometry.items' else None)
            if parts is None:
                return removed()

            async def without_parts():
                return removed(await asyncio.to_thread(
                    _take_parts_out, session, data, parts))
            return without_parts()
        return handler

    @staticmethod
    def _collection_result(session, command, collection_id, key, transaction) -> OperationResult:
        latest = session.latest_change_set()
        return OperationResult('accepted', command.operation, session.revisions,
                               (f'{collection_id}/{key}',), ('mesh', 'quality'),
                               payload={'entity_id': key, 'transaction_id': transaction.tx_id,
                                        'change_set_id': latest['change_set_id'] if latest else None})

    def _solver_environment_changed(self, search: bool):
        """Plan 56. A process with no window follows a new solver
        environment: what was probed is forgotten, so the next question asks
        the new one. The window replaces this with its own (``App``).

        Forgotten before this returns; a search is returned as the work left.
        """
        def forget():
            self.domain._capabilities_registry().refresh()
            self.domain.forget_runtime_probes()

        async def find():
            from foammesh.core.solver_environment_check import find_and_store
            from foammesh.settings.app_settings import appSettings
            await find_and_store(appSettings)
            forget()

        forget()
        return find() if search else None

    def _execute_application(self, command: Command) -> OperationResult:
        """The synchronous path: an operation that must wait is refused."""
        value = self._application_answer(command)
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise RuntimeError(f'{command.operation} requires the async execute() path')
        return value

    def _application_answer(self, command: Command):
        """Application settings live outside any case revision domain (§6.7)."""
        from .results import RevisionSnapshot
        if command.operation != 'application.settings.patch':
            # Dialog review 2026-12-04. A window control that stands with no
            # case open (the project-open error question) is an application
            # operation a Plan 48 route declares with scope 'application'.
            # Its handler is given the application session, where the window
            # registers what it lets the API do; one that asks WSL (Plan 56)
            # is awaited by ``execute``.
            descriptor = self.operations.get(command.operation)
            handler = self._operations.get(command.operation)
            if (descriptor is None or descriptor.scope != 'application'
                    or handler is None):
                raise OperationNotFoundError('application operation is not registered', details={
                    'operation': command.operation})
            return named_parameters.handled(
                handler, descriptor, self.application, command)
        values = command.parameters.get('values')
        if not isinstance(values, dict) or not values:
            raise ValidationFailedError('values must be a non-empty settings object')
        outcome = self.application.patch(
            values, expected_revision=command.parameters.get('expected_settings_revision'))
        self._follow_settings(outcome['changed_settings'])
        return OperationResult('accepted', command.operation, RevisionSnapshot(0, 0, 0, 0),
                               tuple(outcome['changed_settings']), payload=outcome)

    def _follow_settings(self, changed) -> None:
        """DP-7449. A stored setting is used now, not at the next start."""
        from foammesh.settings.app_settings import AppSettings, appSettings
        from .plan48.solver_environment_routes import tell_the_host
        solver = {key.value for key in
                  AppSettings.SOLVER_ENVIRONMENT_KEYS.values()}
        if solver & set(changed):
            mode = AppSettings.SOLVER_ENVIRONMENT_KEYS['wsl_mode'].value
            tell_the_host(self.application, search=(
                mode in changed
                and appSettings.getSolverEnvironment().get('wsl_mode') == 'auto'))
        for follower in tuple(self.settings_followers):
            try:
                follower(changed)
            except Exception:                              # noqa: BLE001
                logger.warning('a stored setting was not followed',
                               exc_info=True)

    def _execute_presentation(self, command: Command) -> OperationResult:
        """Presentation ops mutate the attached desktop surface only (§6.7).

        They advance ``presentation_sequence`` and emit memory-only events, so
        they never stale an engineering plan. With no rendering surface
        attached, they return ``presentation_unavailable``.

        DP-2745. The parameters are checked first, so bad input is
        ``validation_failed`` whether or not a window is attached. The op is
        applied to a copy of the state and handed to the window's renderer;
        the state takes it only once the window has, so it never says the
        view shows what the window refused.
        """
        import copy
        from .errors import PresentationUnavailableError
        session = self.case(command.case_id)
        if session.presentation is None:
            self.presentation_ops.apply(
                PresentationState(), command.operation, command.parameters)
            raise PresentationUnavailableError('no desktop rendering session is attached')
        outer = session.set_event_context(command)
        try:
            state = copy.deepcopy(session.presentation)
            renderer = session.presentation_renderer
            # A toggle sent without a value flips what the window shows, which
            # a click on the toolbar may have changed since the last op.
            refresh = getattr(renderer, 'refresh', None)
            if callable(refresh):
                refresh(state)
            changed = self.presentation_ops.apply(
                state, command.operation, command.parameters)
            if renderer is not None:
                # DP-2750. The window may answer with what it did -- the
                # file a snapshot wrote, the mode it entered, the line it
                # put on the status bar -- and the state then reads back
                # what the window shows, so the result never claims an
                # overlay the window has not painted.
                answer = renderer(command.operation, changed,
                                  command.parameters or {})
                if isinstance(answer, dict):
                    changed.update(answer)
                if callable(refresh):
                    refresh(state)
            session.presentation = state
            session.bump_presentation(command.operation, **changed)
        finally:
            session.clear_event_context(outer)
        return OperationResult('accepted', command.operation, session.revisions,
                               payload={'presentation': changed,
                                        'state': session.presentation.to_dict()})

    async def _undo(self, session: CaseSession, command: Command) -> OperationResult:
        return await self._step_history(session, command, 'undo')

    async def _redo(self, session: CaseSession, command: Command) -> OperationResult:
        return await self._step_history(session, command, 'redo')

    async def _step_history(self, session: CaseSession, command: Command,
                            direction: str) -> OperationResult:
        """Undo or redo ``steps`` entries (default one): the History panel
        jumps to an entry by asking for as many steps as lie between."""
        # DP-9557. Edit > Undo, for the person at the window and for a
        # connected program: a remote control has what the menu has.
        # Anything running inside this process takes back its own changes
        # with history.revert_change_set.
        person = (command.actor.kind is ActorKind.HUMAN
                  and command.source is CommandSource.GUI)
        if not person and command.source not in (CommandSource.REST,
                                                 CommandSource.CLI):
            raise UndoNotAllowedError(
                f'{direction} is for the person at the window or a '
                'connected program')
        session.require_writable()
        try:
            steps = max(1, int(command.parameters.get('steps') or 1))
        except (TypeError, ValueError):
            raise ValidationFailedError('steps must be a whole number') from None
        moved: set = set()
        history = session.state.history
        stage_history.refuse_away(history, direction, steps)
        if (history.can_undo() if direction == 'undo'
                else history.can_redo()):
            await self.domain.checks_make_way(session)          # DP-8984
        reached: dict = {}
        taken = await stage_history.step(
            session, direction, steps, moved, reached)
        key, tx_key = (('undone', 'transaction_id') if direction == 'undo'
                       else ('redone', 'transaction_id'))
        last = session.state.log.to_list()[-1] if taken else None
        return OperationResult('accepted', command.operation, session.revisions,
                               payload={key: taken > 0, 'steps': taken,
                                        tx_key: last.get('tx_id') if last else None,
                                        **({'task_id': reached['task']}
                                           if reached else {}),
                                        # DP-7830. Restore previous mesh has it.
                                        **({'loaded_mesh_kept': True}
                                           if 'loaded_mesh' in moved else {})})

    def _revert_latest(self, session: CaseSession, command: Command,
                       change_set_id: str | None) -> list:
        """Undo every trailing transaction of the latest change set (§6.8).

        Reversion is headless-safe: any actor may revert only the latest
        reversible authored change set, never over a stale revision. Older
        work needs a compensating plan instead of a privileged rollback.
        """
        session.require_writable()
        if command.expected_revision is None:
            raise ValidationFailedError('revert requires expected_revision')
        # DP-6053. The latest change set still applied: a revert's own undo
        # records are not edits, so the edit before it is next, as on the
        # window's undo stack.
        from .session import applied_edits
        applied = applied_edits(getattr(session, 'change_sets', ()))
        latest = applied[-1] if applied else None
        if latest is None or not change_set_id or latest['change_set_id'] != change_set_id:
            newest = session.latest_change_set()
            if (newest is not None and newest['change_set_id'] == change_set_id
                    and newest['kind'] != 'edit'):
                raise UndoNotAllowedError('change set is not a reversible edit', details={
                    'kind': newest['kind']})
            raise UndoNotAllowedError('only the latest authored change set may be reverted', details={
                'requested_change_set': change_set_id,
                'latest_change_set': latest['change_set_id'] if latest else None,
            })
        # A confirmed plan may have applied several transactions; they form one
        # atomic undo group, so revert every trailing entry of the change set.
        wanted = set()
        for record in reversed(applied):
            if record['change_set_id'] != change_set_id:
                break
            wanted.add(record.get('transaction_id'))
        count = _steps_to_revert(session.state.history, wanted)
        stage_history.refuse_away(  # DP-8144
            session.state.history, 'undo', count)
        self.domain._stop_checks_after_run(session)             # DP-8984
        transactions = []
        marked = []
        for _ in range(count):
            before = _referenced_geometry_ids(session)
            settings = settings_of_locked_steps(session)
            states = stage_history._step_states(session)
            transaction = session.state.undo()
            if transaction is None:
                break
            transactions.append(transaction)
            _follow_history(session, before)
            marked += stale_steps_moved_past(session, settings)
            # DP-8974. As Undo does: the states the change moved come back.
            if stage_history._bring_states_back(session, 'undo', states):
                marked.append('states')
        if marked:
            stage_history.steps_changed(session, command.operation)
        return transactions

    async def _cancel_active_jobs(self, session: CaseSession,
                                  command: Command) -> OperationResult:
        """Everything the case is running, and a stage snapshot being copied.

        Plan 37 UF5. A stage snapshot is copied in a worker thread after the
        stage's process has ended, so no job owns it; its copy loop checks a
        cancel event every chunk, which is what bounds the wait here.
        """
        from foammesh.core.jobs import stage_snapshots

        copies = stage_snapshots.cancel_all(session.case_path)
        result = await self.slice_operations.cancel_active_jobs(session, command)
        if not copies:
            return result
        payload = dict(result.payload)
        payload['snapshot_copies_cancelled'] = copies
        payload['cancelled'] = int(payload.get('cancelled') or 0) + copies
        return replace(result, payload=payload)

    def _revert_change_set(self, session: CaseSession, command: Command) -> OperationResult:
        change_set_id = command.parameters.get('change_set_id')
        transactions = self._revert_latest(session, command, change_set_id)
        return OperationResult('accepted', command.operation, session.revisions,
                               payload={'reverted_change_set': change_set_id,
                                        'transaction_ids': [t.tx_id for t in transactions]})
