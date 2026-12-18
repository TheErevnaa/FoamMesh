"""The small AF1 facade: registry, concurrency checks, and AF1V field patch."""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

from foammesh.core.project import Event, Source

from .application_session import ApplicationSession
from .commands import Actor, ActorKind, Command, CommandSource
from .domain_operations import DomainOperations, TaskLockedError
from foammesh.support.simple_db.simple_db import ConcurrentEditError

from .errors import (CaseNotFoundError, OperationNotFoundError,
                     RevisionConflictError, UndoNotAllowedError,
                     PreconditionFailedError, ValidationFailedError)
from .field_adapters import build_entity_adapters, coerce_for_apply, read_value, values_equal
from .field_metadata import (MESH_FINGERPRINT, MESH_STAGE_ENGINE_STAGES, earliest_stage,
                             expand_fingerprints, stales)
from .fields import READ_ONLY_COLLECTIONS, REGISTRY as FIELD_REGISTRY
from .operations import OperationKind, build_operation_registry
from .presentation import PresentationOperations, PresentationState
from .results import OperationResult
from .session import CaseSession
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


#: DP-6678. What the undo history calls a row of these tables, as the Edit
#: menu reads it ("Undo edit periodic pair", beside "Undo edit surface"). A
#: collection not named here is still called by its id.
_ROW_WORDS = {'gmsh.periodic_pairs.controls': 'periodic pair',
              'geometry.interface_pairs': 'pair'}


def row_action(verb: str, collection_id: str) -> str:
    """The history label of a row created, edited or removed."""
    return f'{verb} {_ROW_WORDS.get(collection_id, collection_id)}'


#: Plan 49 SR3. The two forms a periodic pair is edited through; each
#: edit is carried into its ``surfaceRelations`` record before it commits.
_PERIODIC_FORM_COLLECTIONS = frozenset({'geometry.interface_pairs',
                                        'gmsh.periodic_pairs.controls'})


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
    'gmsh': {'gmsh/farfield': 'gmsh.describe_geometry'},
    'snappy': {'gmsh/farfield': 'snappy.domain_regions',
               'baseGrid/standoff': 'snappy.base_grid',
               'baseGrid/gradingFine': 'snappy.base_grid',
               'baseGrid/fineZone': 'snappy.base_grid'},
}

#: Plan 37 UF5 DP-1063. The geometry and region lists are no one page's
#: fields -- no task binds them -- yet every stage's result was made from
#: them, so an edit to either went straight past the lock. Each list maps to
#: the tasks that consume it, first choice first: the first of them that is
#: locked names the refusal (a Gmsh volume page left at its defaults is not
#: published, and its regions were still meshed under the geometry step). A
#: few leaves map to the one stage that reads them. An empty tuple is a leaf
#: the mesh does not consume: a geometry's name is its patch name, which a
#: rename changes on the mesh too, without a new mesh.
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
        'leaves': {'geometry': {'name': (),
                                'castellationGroup': ('snappy.castellation',),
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
        'leaves': {'geometry': {'name': ()}},
    },
}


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


def _periodic_page_relation(descriptor, changed: str, data) -> bool:
    """Whether *changed* is in a relation that mirrors a Periodic page pair
    (on both sides of the edit, where the relation is on both).

    Asked of the workflow, not of the engine's name: only a workflow that has
    the Periodic page's step locks a pair with it."""
    parts = str(changed).strip('/').split('/')
    steps = {getattr(task, 'task_id', None)
             for task in (getattr(descriptor, 'tasks', None) or ())}
    if (not steps.intersection(_PERIODIC_PAGE_TASKS) or len(parts) < 2
            or parts[0] != 'surfaceRelations'
            or str(getattr(data, '_base', '') or '').strip('/')):
        return False
    sources = []
    for held in (getattr(data, '_baseline', None),
                 getattr(data, '_content', None)):
        rows = held.get('surfaceRelations') if isinstance(held, dict) else None
        if not isinstance(rows, dict):
            continue
        for key, row in rows.items():
            if str(key) == parts[1] and isinstance(row, dict):
                sources.append(str(row.get('legacySource') or ''))
    return bool(sources) and all(
        source.startswith(_PERIODIC_PAGE_SOURCE) for source in sources)


def _changed_geometry_files(session, data) -> list:
    """Geometry surfaces (``_files``) a working copy added or replaced.

    A checkout shares the VTK objects, so a surface the copy did not touch is
    the same object in both; anything else is a new or re-cut surface.
    """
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
        result = GeometryArtifactStore(session.case_path).settle_removed(
            _referenced_geometry_ids(session))
    except (OSError, ValueError):
        logger.warning('removed geometry could not be settled in %s',
                       session.case_path, exc_info=True)
        return
    if result['purged'] or result['restored']:
        logger.info('removed geometry settled in %s: %d purged, %d restored',
                    session.case_path, len(result['purged']),
                    len(result['restored']))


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


def refuse_locked_edit(session, data) -> None:
    """Plan 37 UF5 DP-1040. Refuse an edit to a locked task's mesh inputs.

    The lock is the facade's, not the widgets': the GUI's page commits, the
    CLI's patches and an agent's collection edits all arrive here, and a task
    whose published result the edit would silently contradict refuses it with
    a typed error that names the task and the way out (unlock).
    """
    found = _locked_tasks_of(session)
    if found is None:
        return
    engine_id, descriptor, locked = found
    hits: dict = {}
    for changed in _changed_paths(data):
        item_task = _item_lock_task(engine_id, changed, locked)
        if (item_task not in (None, _UNMATCHED)
                and _periodic_page_relation(descriptor, changed, data)):
            item_task = next((task for task in _PERIODIC_PAGE_TASKS
                              if task in locked), None)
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
    _raise_locked(engine_id, descriptor, hits,
                  getattr(locked, 'published', None))


def refuse_locked_items(session, root: str, *, operation: str = '') -> None:
    """Plan 37 UF5 DP-1063. Refuse an operation that rewrites the geometry
    (``root='geometry'``) or the regions (``'region'``) of a locked case.

    For the operations that change the geometry artifacts on disk -- import,
    repair, wrap, split, patch cuts -- before they write anything, since
    there is no working copy to diff once the artifact store has changed.
    """
    found = _locked_tasks_of(session)
    if found is None:
        return
    engine_id, descriptor, locked = found
    task_id = _item_lock_task(engine_id, root, locked)
    if task_id in (None, _UNMATCHED):
        return
    _raise_locked(engine_id, descriptor,
                  {task_id: [f'{root} ({operation})' if operation else root]},
                  getattr(locked, 'published', None))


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
    locked = _LockedTasks(store.locked_tasks())
    if not locked:
        return None
    try:
        locked.published = frozenset(store.published_locked_tasks())
    except Exception:                                   # noqa: BLE001
        locked.published = frozenset(locked)
    return engine_id, descriptor, locked


class _LockedTasks(set):
    """The locked task ids, and (DP-7085) which of them a run published.

    A set, so every caller that only asks "is it locked" is unchanged."""

    published: frozenset = frozenset()


def locked_reason(tasks, published) -> str:
    """DP-7085. ``mesh`` when a run published one of *tasks* (the mesh on
    disk was made from them), ``finished`` when Proceed alone locked them."""
    return 'mesh' if any(task in published for task in tasks) else 'finished'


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
    return (f'{what}: the mesh on disk was made from these settings. Unlock '
            'the step (discarding the results after it) to change them.')


def _raise_locked(engine_id, descriptor, hits: dict, published=None) -> None:
    if not hits:
        return
    tasks = [task.task_id for task in descriptor.ordered_tasks() if task.task_id in hits]
    titles = [descriptor.task(task_id).title for task_id in tasks]
    reason = locked_reason(tasks, tasks if published is None else published)
    raise TaskLockedError(
        locked_message(titles, reason),
        details={'tasks': tasks, 'titles': titles, 'engine_id': engine_id,
                 'reason': reason,
                 'paths': sorted({item for values in hits.values() for item in values}),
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

    def bypasses_queue(self, operation: str) -> bool:
        return self.operation_kind(operation) is OperationKind.QUERY

    #: DP-6579. Empty unless an optional extension is installed (``__init__``
    #: gives each facade its own lists).
    extensions: Mapping[str, object] = MappingProxyType({})
    command_guards: Sequence[Callable] = ()
    change_listeners: Sequence[Callable] = ()
    route_mounts: Sequence[Callable] = ()

    def __init__(self, *, application_session: ApplicationSession | None = None,
                 capabilities=None, extensions=None):
        self.application = application_session or ApplicationSession()
        self._cases: dict[str, CaseSession] = {}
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
        self._publish_prepared_catalogue(session)
        self._recover_interrupted_unlock(session)
        self._recover_interrupted_redistribute(session)
        self._resume_pipeline_gates(session)
        # Plan 50 IP17. A stage a parallel run kept as processor cases is
        # gathered on demand, also for readers outside the facade.
        self.domain._register_kept_gatherer(session)
        return session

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
        if session.read_only:
            return None
        try:
            # Plan 37 UF5: a stage snapshot copy or a replay restore that a
            # crash interrupted is removed or rolled back before any run.
            stage_snapshots.recover(session.case_path)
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
               close_file: bool = True) -> None:
        session = self._cases.pop(case_id, None)
        if session is not None:
            from foammesh.core.jobs import stage_snapshots
            stage_snapshots.register_gatherer(session.case_path, None)
            session.close(save=save)
            # Plan 54 Addendum A (AA4). A case opened from a .foammesh file
            # has its changed parts packed into it and its working folder
            # removed (after save=False the file keeps what was saved).
            # DP-6981: the desktop closes the file itself (close_file=False),
            # once its autosave journal and case log have let their files
            # go; removed here, Windows kept both and the folder survived.
            if close_file:
                from foammesh.core.case import project_files
                project_files.close_file(session.case_path, save=save,
                                         remove=True)

    def case(self, case_id: str) -> CaseSession:
        try:
            return self._cases[case_id]
        except KeyError as error:
            raise CaseNotFoundError('case session was not found', details={'case_id': case_id}) from error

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
        session = CaseSession.open(path, create=True, route=route)
        if attach_presentation:
            session.attach_presentation(PresentationState())
        return self.attach(session)

    def open_case(self, path, *, read_only_on_lock: bool = True,
                  attach_presentation: bool = False) -> CaseSession:
        """Open an existing case and attach a persistent session (open_project).

        Plan 54 Addendum A (AA4). *path* may be a ``.foammesh`` version
        file: it is opened into its working folder, which is the case the
        session works on (``case_path``); a refusal (open in another
        FoamMesh, a leftover working folder, a hand-off, a damaged file) is
        a ``PreconditionFailedError`` with the reason.
        """
        from foammesh.core.case import project_files
        if project_files.is_project_file_path(path):
            from foammesh.core.case.project_file import ProjectFileError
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
                    folder, attach_presentation=attach_presentation)
            if target.kind == 'other':
                raise PreconditionFailedError(target.refusal, details={
                    'path': str(path), 'code': 'not_a_project_file'})
            try:
                held = project_files.open_file(path)
            except ProjectFileError as error:
                raise PreconditionFailedError(error.message, details={
                    'path': str(path), 'code': error.code}) from error
            try:
                return self.open_case(
                    held.working, read_only_on_lock=read_only_on_lock,
                    attach_presentation=attach_presentation)
            except BaseException:
                held.close(save=False, remove=True)
                raise
        session = CaseSession.open(path, read_only_on_lock=read_only_on_lock)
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
            _settle_removed_geometry(session)
        if attach_presentation:
            session.attach_presentation(PresentationState())
        return self.attach(session)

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
        """Artifact-producing/mutating events recorded for the case."""
        session = self.case(case_id)
        artifact_events = [event for event in session.events_after(0, limit=10_000)
                           if event['event'].startswith('artifact.')
                           or event['event'] in ('state.restored',)]
        return {'artifacts': artifact_events[-limit:],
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
                from .errors import FacadeError, PresentationFailedError
                if isinstance(error, FacadeError):
                    raise
                logger.exception('presentation op %s failed', command.operation)
                raise PresentationFailedError(
                    f'the window could not apply {command.operation}: '
                    f'{type(error).__name__}: {error}',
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
            if inspect.isawaitable(waiting):
                await waiting
        return result

    async def _execute_case(self, command: Command) -> OperationResult:
        session = self.case(command.case_id)
        # DP-6579. An optional extension may refuse a command before it runs.
        for check in self.command_guards:
            check(session, command)
        fingerprint = command.fingerprint()
        replay = session.get_idempotent(command.idempotency_key, fingerprint)
        if replay is not None:
            return OperationResult(
                replay.status, replay.operation, replay.revisions, replay.changed_fields,
                replay.invalidated_outputs, replay.warnings, replay.payload, True)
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

        # Queries run beside the write queue rather than inside it (F-09).
        # Cancellation must not wait behind the command it stops; a runtime
        # probe boots a foreign runtime and used to make the next human edit
        # wait half a minute for it; and an ordinary read changes nothing, so
        # queueing it only ever bought the user a frozen dialog. The
        # configuration cache is deliberately not refreshed here -- a query
        # writes no configuration, so there is nothing to rebuild.
        if self.bypasses_queue(command.operation):
            outer = session.set_event_context(command)
            try:
                session.assert_revision(command.expected_revision)
                # Measured like a queued command. Skipping the queue is not a
                # licence to sit on the event loop: a query that blocks for
                # 40 ms freezes every dialog just as thoroughly from here, and
                # the owner-loop budget is the only thing that says so.
                with session.monitor.measure(
                        'owner_loop_slice', context=command.operation):
                    value = handler(session, command)
                if inspect.isawaitable(value):
                    value = await value
                await session.flush_events()
                return value
            finally:
                session.clear_event_context(outer)

        async def invoke():
            session.assert_revision(command.expected_revision)
            outer = session.set_event_context(command)
            change_sets = len(getattr(session, 'change_sets', ()))
            # DP-6454. Whoever sent it, a window hears the command start and
            # end -- returned or raised -- and shows a run the same way.
            session.notify_command_started(command)
            ended = None
            try:
                with session.monitor.measure(
                        'owner_loop_slice', context=command.operation):
                    value = handler(session, command)
                if inspect.isawaitable(value):
                    value = await value
                _stamp_change_set(session, change_sets, value)
                with session.monitor.measure(
                        'owner_loop_slice',
                        context=f'{command.operation} (bookkeeping)'):
                    for listener in self.change_listeners:
                        listener(session, command, value)
                    session.remember_idempotent(command.idempotency_key, fingerprint, value)
                await session.flush_events()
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
                raise
            finally:
                session.notify_command_ended(command, *(ended or (None, None)))
                session.clear_event_context(outer)

        return await session.scheduler.submit(invoke, human_priority=command.is_human_gui_command)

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
        # DP-6666. Put back the identity found here: a synchronous command
        # made inside another command's work must not leave it with none.
        outer = session.set_event_context(command)
        change_sets = len(getattr(session, 'change_sets', ()))
        try:
            value = self._operations[command.operation](session, command)
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise RuntimeError(f'{command.operation} requires the async execute() path')
            _stamp_change_set(session, change_sets, value)
            for listener in self.change_listeners:
                listener(session, command, value)
            return value
        finally:
            session.clear_event_context(outer)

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

    def _patch(self, session: CaseSession, command: Command) -> OperationResult:
        session.require_writable()
        patch = command.parameters.get('patch')
        session.field_claims.assert_available(
            patch if isinstance(patch, dict) else (), actor_id=command.actor.id)
        patch = self._with_project_angle(session, patch)
        changed = self._normalize_patch(session, patch, read_only_check=True)
        if not changed:
            return OperationResult('accepted', command.operation, session.revisions,
                                   payload={'transaction_id': None, 'no_op': True})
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
        transaction = session.state.commit(
            data, action='facade configuration patch', source=_source(command.source),
            target=','.join(sorted(changed)), reason=f'actor={command.actor.id}')
        latest = session.latest_change_set()
        engine_id = _session_engine(session)
        invalidated = _invalidation_for(changed, engine_id)
        staled_tasks = _stale_engine_stages(session, engine_id, changed)
        _publish_verdict_staleness(session, invalidated, tuple(sorted(changed)))
        payload = {'transaction_id': transaction.tx_id,
                   'change_set_id': latest['change_set_id'] if latest else None}
        if staled_tasks:
            payload['staled_tasks'] = list(staled_tasks)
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

        This command is intentionally NOT reachable from the REST/agent surface:
        a serialized JSON body cannot supply a live editable db, and the type
        guard below rejects anything that is not one.
        """
        session.require_writable()
        data = command.parameters.get('working_copy')
        if not (hasattr(data, '_content') and hasattr(data, '_base') and getattr(data, '_editable', False)):
            raise ValidationFailedError('commit_working_copy requires an editable working copy')
        action = command.parameters.get('action') or 'gui edit'
        reason = command.parameters.get('reason') or f'actor={command.actor.id}'
        before = _referenced_geometry_ids(session)
        try:
            refuse_locked_edit(session, data)
            transaction = session.state.commit(
                data, action=action, source=_source(command.source),
                target=command.parameters.get('target'), reason=reason)
        except ConcurrentEditError as error:
            # The copy this dialog held is stale on the leaves it changed.
            # Same shape as any other revision conflict, plus the leaves, so
            # the dialog can name what to reopen instead of guessing.
            raise RevisionConflictError(
                'another change landed while this working copy was open',
                details={'paths': list(error.paths)}) from error
        _sync_geometry_store(session, before)
        latest = session.latest_change_set()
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
        """Validate a patch and report the diff/invalidation without mutating."""
        changed = self._normalize_patch(session, command.parameters.get('patch'),
                                        read_only_check=True)
        diff = [{'field_id': field_id, **values} for field_id, values in sorted(changed.items())]
        return OperationResult('accepted', command.operation, session.revisions,
                               tuple(sorted(changed)),
                               _invalidation_for(changed, _session_engine(session)),
                               payload={'dry_run': True, 'diff': diff,
                                        'would_change': bool(changed)})

    # -- entity collection commands ---------------------------------------- #

    def _geometry_primitive_create(self, session: CaseSession,
                                   command: Command) -> OperationResult:
        fields = dict(command.parameters.get('fields') or {})
        primitive_shapes = {'hex', 'hex6', 'cylinder', 'sphere'}
        if fields.get('shape') not in primitive_shapes:
            raise ValidationFailedError('unsupported geometry primitive', details={
                'shape': fields.get('shape'), 'supported': sorted(primitive_shapes)})
        fields.setdefault('geometry_type', 'volume')
        fields.setdefault('cfd_type', 'none')
        translated = replace(command, parameters={**command.parameters, 'fields': fields})
        return self._make_collection_create('geometry.items')(session, translated)

    def _make_collection_create(self, collection_id: str) -> Callable:
        def handler(session: CaseSession, command: Command) -> OperationResult:
            session.require_writable()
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
            self._stamp_surface_reference(session, collection_id, normalized)
            data = session.state.checkout()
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
            self._share_layer_relative_sizes(  # DP-595
                collection_id, data, adapter.storage_path, key, normalized,
                created=True)
            self._validate_collection_row(
                collection_id, data, f'{adapter.storage_path}/{key}',
                normalized)
            _relate_periodic_edit(session, collection_id, data,
                                  f'{adapter.storage_path}/{key}')
            refuse_locked_edit(session, data)
            self._refuse_unreadable_row(
                collection_id, data, f'{adapter.storage_path}/{key}')
            transaction = session.state.commit(
                data, action=row_action('create', collection_id), source=_source(command.source),
                target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
            # DP-16. The entity id handed back has to be the one the element
            # ended up under: a merge that found the allocated key already
            # taken moves the new element rather than refusing it.
            key = data.remappedKey(adapter.storage_path, key)
            result = self._collection_result(session, command, collection_id, key, transaction)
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
            adapter = self.entities[collection_id]
            key = str(command.parameters.get('entity_id', ''))
            data = session.state.checkout()
            if not data.hasElement(adapter.storage_path, key):
                raise ValidationFailedError('entity does not exist', details={
                    'collection': collection_id, 'entity_id': key})
            self._precheck_band_fields(
                collection_id, command.parameters.get('fields') or {})
            normalized = adapter.normalize_patch(command.parameters.get('fields') or {})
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
            self._stamp_surface_reference(session, collection_id, normalized)
            surface_issues = None
            if collection_id == 'geometry.items':
                intent_edit = screen_cfd_type(data, key, normalized,
                                              intent_edit, created=False)
            for relative_path, value in normalized.items():
                data.setValue(f'{adapter.storage_path}/{key}/{relative_path}', value, relative_path)
            if intent_edit is not None:
                surface_issues = write_surface_edit(data, [key], intent_edit)
            self._share_layer_relative_sizes(  # DP-595
                collection_id, data, adapter.storage_path, key, normalized)
            self._validate_collection_row(
                collection_id, data, f'{adapter.storage_path}/{key}',
                normalized)
            _relate_periodic_edit(session, collection_id, data,
                                  f'{adapter.storage_path}/{key}')
            refuse_locked_edit(session, data)
            transaction = session.state.commit(
                data, action=row_action('edit', collection_id), source=_source(command.source),
                target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
            result = self._collection_result(session, command, collection_id, key, transaction)
            return _with_surface_issues(session, result, surface_issues)
        return handler

    @staticmethod
    def _validate_configuration_patch(changed: dict, data) -> None:
        """Rules a scalar field is judged by against the rest of the case.

        DP-577 (field audit 0924 snappy-front D4). The bounding Hex6 was a
        raw integer: an id naming no geometry row was saved and changed
        nothing, and the id of a plain ``hex`` refinement box was saved and
        dropped that box's refinement. Only a ``hex6`` volume can be the
        background block, so any other id is refused here, by name.
        """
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
    def _share_layer_relative_sizes(collection_id: str, data, storage_path: str,
                                    key: str, normalized,
                                    created: bool = False) -> None:
        """Keep ``relativeSizes`` one value across every layer group.

        DP-595 (field audit 0924 snappy-back D3). OpenFOAM 13 reads
        ``relativeSizes`` once, for the whole ``addLayersControls`` block, and
        the writer refuses to guess between groups that disagree. The box sat
        on each group, so two groups set differently were saved without a word
        and the dictionary build then failed. It is one setting shown on every
        group: changing it on one changes it on all, and a new group takes the
        value the others already share.
        """
        if collection_id != 'meshing.layers.groups':
            return
        try:
            others = [other for other in data.getKeys(storage_path)
                      if str(other) != str(key)]
        except Exception:  # noqa: BLE001 - no groups: nothing to share
            return
        if 'relativeSizes' in (normalized or {}):
            value = data.getValue(f'{storage_path}/{key}/relativeSizes')
            for other in others:
                data.setValue(f'{storage_path}/{other}/relativeSizes', value,
                              'relativeSizes')
        elif created and others:
            value = data.getValue(f'{storage_path}/{others[0]}/relativeSizes')
            data.setValue(f'{storage_path}/{key}/relativeSizes', value,
                          'relativeSizes')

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
                'Maximum level first, then the Minimum level, or send both '
                'in one edit',
                details={'collection': collection_id,
                         'field': 'surface_refinement.minimum_level',
                         'error': 'minimum_above_maximum',
                         'minimum_level': int(minimum),
                         'maximum_level': int(maximum)})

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
                      if key.startswith('zoneInsidePoint')]
        if point_keys:
            # The flag tells a seed typed at the origin from the (0 0 0) every
            # row starts with; the case builder reads it too.
            data.setValue(f'{row_path}/zoneInsidePointSet', True)
        if not point_keys and 'zoneMode' not in normalized:
            return
        mode = data.getValue(f'{row_path}/zoneMode')
        if str(getattr(mode, 'value', mode)) != 'insidePoint':
            return
        if bool(data.getValue(f'{row_path}/zoneInsidePointSet')):
            return
        if any(float(data.getValue(f'{row_path}/zoneInsidePoint/{axis}') or 0)
               for axis in ('x', 'y', 'z')):
            return
        raise ValidationFailedError(
            'A cell zone selected by a point needs the point. Give a '
            'coordinate inside the region you want.',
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
            data.removeElement(adapter.storage_path, key)
            refuse_locked_edit(session, data)
            before = _referenced_geometry_ids(session)
            transaction = session.state.commit(
                data, action=row_action('remove', collection_id), source=_source(command.source),
                target=f'{collection_id}/{key}', reason=f'actor={command.actor.id}')
            # DP-1211. `geometry.delete` is this handler, and the tree is not
            # the only place a geometry lives.
            _sync_geometry_store(session, before)
            return self._collection_result(session, command, collection_id, key, transaction)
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
            return handler(self.application, command)
        values = command.parameters.get('values')
        if not isinstance(values, dict) or not values:
            raise ValidationFailedError('values must be a non-empty settings object')
        outcome = self.application.patch(
            values, expected_revision=command.parameters.get('expected_settings_revision'))
        return OperationResult('accepted', command.operation, RevisionSnapshot(0, 0, 0, 0),
                               tuple(outcome['changed_settings']), payload=outcome)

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
        if command.actor.kind is not ActorKind.HUMAN or command.source is not CommandSource.GUI:
            raise UndoNotAllowedError(
                f'only the local human GUI owner may use generic {direction}')
        session.require_writable()
        try:
            steps = max(1, int(command.parameters.get('steps') or 1))
        except (TypeError, ValueError):
            raise ValidationFailedError('steps must be a whole number') from None
        from . import stage_history
        before = _referenced_geometry_ids(session)
        taken = await stage_history.step(session, direction, steps)
        _sync_geometry_store(session, before)
        key, tx_key = (('undone', 'transaction_id') if direction == 'undo'
                       else ('redone', 'transaction_id'))
        last = session.state.log.to_list()[-1] if taken else None
        return OperationResult('accepted', command.operation, session.revisions,
                               payload={key: taken > 0, 'steps': taken,
                                        tx_key: last.get('tx_id') if last else None})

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
        count = 0
        for record in reversed(applied):
            if record['change_set_id'] != change_set_id:
                break
            count += 1
        transactions = []
        before = _referenced_geometry_ids(session)
        for _ in range(count):
            transaction = session.state.undo()
            if transaction is None:
                break
            transactions.append(transaction)
        _sync_geometry_store(session, before)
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
