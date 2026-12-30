"""Mesh stage runs, geometry operations and accepted steps in the one undo
history (Plan 40 UXD7, F7d).

Undo used to cover the configuration only, so undoing past a Castellation run
changed the settings and left the Castellation mesh and its "done" task behind.
A stage run is now a step in the same history as a settings edit. The step
holds two things the settings snapshot cannot:

* the mesh actions for each direction -- undo returns the snapshot the run
  replaced (kept by Plan 37 UF5), redo the one the run made;
* the task-state and publication documents as they stood with each of those
  meshes, so the step list and the mesh agree after the move.

One Undo applies the mesh, the documents and the settings together; if the
mesh cannot be restored (the kept copy is damaged or gone) nothing moves and
the refusal says why.

Two more kinds of step share the history (DP-1381):

* ``geometry`` -- a geometry operation (transform, repair, split, combine, a
  boundary edit, ...). The geometry store writes each result as a new file
  and records it in one manifest, so the step holds the manifest as it stood
  before and after; Undo puts the manifest back and the files it names are
  still there.
* ``task`` -- accepting a step, finishing it with Proceed, skipping it or
  reopening it. The step holds the task states and the finish locks before
  and after. Undoing an acceptance restores them from before it and marks
  every later result that held a state stale; it never deletes a result,
  a mesh or a publication record, and never un-runs a mesher.
"""
from __future__ import annotations

import asyncio
import json
import os
import logging
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from foammesh.core.jobs import stage_inputs
from foammesh.core.jobs import stage_snapshots as snapshots
from foammesh.core.mesh import stage_strip
from foammesh.core.mesh.mesh_stage import step_name
from foammesh.core.project import Event
from foammesh.core.quality import kept_check
from foammesh.core.quality.layer_report import layer_record_text, put_layer_record
from foammesh.support.utils import replace_retrying

from .errors import PreconditionFailedError, UndoNotAllowedError

logger = logging.getLogger(__name__)

#: The stages whose mesh can hold layers.
LAYER_STAGES = ('layers', 'snappyHexMesh')

STAGE_NAMES = {'blockMesh': 'Base grid', 'castellation': 'Castellation',
               'snappyHexMesh': 'Snappy', 'snap': 'Snap',
               'layers': 'Layers'}   # DP-1311: the step's name


#: The geometry operations that are steps of the history, and the label each
#: gets. Import and delete are not here: they follow the project tree, which
#: the settings snapshot already holds.
GEOMETRY_STEPS = {
    'geometry.split': 'Split geometry',
    'geometry.combine': 'Combine geometry',
    'geometry.transform': 'Transform geometry',
    'geometry.repair': 'Repair geometry',
    'geometry.repair.apply': 'Repair geometry',
    'geometry.repair.rollback': 'Restore geometry revision',
    'geometry.wrap.apply': 'Wrap geometry',
    'geometry.rename': 'Rename geometry',
    'geometry.rename_many': 'Rename boundaries',
    'geometry.patches.rename': 'Rename boundary',
    'geometry.patches.merge': 'Merge boundaries',
    'geometry.patches.split': 'Split boundary',
    'geometry.patches.split_by_angle': 'Split boundaries by angle',
    'geometry.split_interfaces': 'Split interfaces',
    'geometry.surface_intent.auto_pair': 'Pair touching walls',
    'geometry.surface_intent.take_back': 'Take back interface',  # DP-8492
    'geometry.cad.convert_to_surface': 'Convert CAD to surface',
    'geometry.cad.retessellate': 'Re-tessellate CAD',  # Plan 54 T3
    # Plan 54 T4.
    'geometry.cad.tessellation_override': 'Set body deflection',
}


class StepRefused(Exception):
    """A geometry or task step cannot be taken; nothing was moved."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


def stage_title(stage: str) -> str:
    return step_name(stage)


def label_for(stage: str, cells: int | None) -> str:
    """``Castellation run · 4,374 cells`` -- what the History panel shows."""
    if cells is None:
        return f'{stage_title(stage)} run'
    return f'{stage_title(stage)} run · {cells:,} cells'


def task_store(session, engine_id: str | None):
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    return EngineTaskStateStore(
        session.case_path, ENGINE_REGISTRY.get(engine_id or 'snappy').workflow_descriptor())


def _documents_path(case_path, revision: str, stage: str) -> Path:
    return snapshots.stages_root(case_path) / revision / f'{stage}.documents.json'


def made_with(session) -> dict:
    """The settings and the geometry a mesh is made with, as they stand
    (DP-7958): a restore compares them with those of the case by then."""
    from .mesher_results import _geometry
    try:
        return {'settings': session.state.db.toYaml(fast=True),
                'geometry': _geometry(session)}
    except Exception:  # noqa: BLE001 - nothing to compare with, then
        logger.debug('the settings of the mesh were not kept', exc_info=True)
        return {}


def write_documents(case_path, revision: str, stage: str, store,
                    made: dict | None = None) -> None:
    """Keep the task-state documents beside the snapshot they describe, and
    with a stage that grows layers the record of them (DP-7832).

    *made* is :func:`made_with` as the stage was kept; a later call, once the
    checks of the run are through, leaves it as it is.
    """
    tasks, publications = store.document_texts()
    if made is None:
        held = read_documents(case_path, revision, stage) or {}
        made = {key: held[key] for key in ('settings', 'geometry', 'records')
                if key in held}
    if not made.get('records'):                                # DP-8935
        made = {**made, 'records': stage_inputs.mesh_records(
            case_path, snapshots.stages_root(case_path), revision, stage)}
    layers = (layer_record_text(case_path)
              if stage in LAYER_STAGES else None)
    path = _documents_path(case_path, revision, stage)
    try:
        path.write_text(json.dumps({'tasks': tasks, 'publications': publications,
                                    'layers': layers, **made}),
                        encoding='utf-8')
    except OSError:
        logger.warning('could not keep the task state beside %s/%s',
                       revision, stage, exc_info=True)


def write_run_documents(case_path, store, before: tuple, stages) -> None:
    """The step states with each stage a Run to end kept (DP-7833).

    The run marks its steps once, at its end, so what stood on disk while it
    meshed said that nothing was done, and one Undo reopened every step. The
    states are worked out here, stage by stage from *before* (the documents as
    the run found them), as runs of the single stages record them, on a copy
    that nobody else reads. *stages* are ``(revision, stage)``, in order.
    """
    tasks = [(revision, stage, snapshots.STAGE_TASKS.get(stage))
             for revision, stage in stages]
    tasks = [item for item in tasks if item[2]]
    if not tasks:
        return
    with tempfile.TemporaryDirectory(prefix='foammesh-steps-') as folder:
        copy = type(store)(folder, store.descriptor)
        copy.restore_documents(*before)
        copy.stale_stages_from(tasks[0][2])
        for revision, stage, task_id in tasks:
            copy.stale_checks_below((task_id,))
            copy.record_stage_chain_success(task_id)
            copy.settle_run_confirmations((task_id,))
            write_documents(case_path, revision, stage, copy)


def refresh_run_documents(session, store, revision: str, stage: str) -> bool:
    """The step states with the finished mesh of a run, once its checks ran.

    DP-7833. Only while the run is still the newest step of the history: an
    edit or an Undo since then has changed the states on disk.
    """
    companion = session.state.history.undo_companion() or {}
    if (companion.get('kind', 'stage') != 'stage'
            or companion.get('redo') != {'revision': revision, 'stage': stage}):
        return False
    write_documents(session.case_path, revision, stage, store)
    _keep_check(session.case_path, revision, stage)
    return True


def keep_reached_states(session, store) -> None:
    """The step states of the mesh in the case, before another takes its place.

    DP-7968. They were kept as its stage ended; the check and the confirmations
    that came after it were not among them, so the way back to the mesh opened
    its step again. States that say less by now -- a step unlocked, or out of
    date -- are of the next mesh, not of this one, and so are the states with
    a stage done that this mesh has not been through.
    """
    kept = snapshots.live_kept_stage(session.case_path)
    held = read_documents(session.case_path, *kept) if kept else None
    if held is None:
        return
    with tempfile.TemporaryDirectory(prefix='foammesh-steps-') as folder:
        copy = type(store)(folder, store.descriptor)
        copy.restore_documents(held.get('tasks'), held.get('publications'))
        before = copy.settled_tasks()
    order = [task.task_id for task in store.descriptor.ordered_tasks()]
    own = snapshots.STAGE_TASKS[kept[1]]
    later = set(order[order.index(own) + 1:]).intersection(
        snapshots.STAGE_TASKS.values())
    if (before <= store.settled_tasks()
            and not store.settled_tasks(skipped=False) & later - before):
        write_documents(session.case_path, *kept, store)
    _keep_strips(session.case_path, *kept)
    _keep_check(session.case_path, *kept)


def _check_folder(case_path, revision: str, stage: str) -> Path:
    return snapshots.stages_root(case_path) / revision / f'{stage}.check'


def _keep_check(case_path, revision: str, stage: str) -> None:
    """DP-7975. What was found about the mesh, with the mesh."""
    if snapshots.live_kept_stage(case_path) != (revision, stage):
        return
    try:
        kept_check.keep(case_path, _check_folder(case_path, revision, stage))
    except OSError:
        logger.warning('could not keep the check beside %s/%s',
                       revision, stage, exc_info=True)


def restore_check(case_path, revision: str, stage: str) -> None:
    """DP-7975. The check of the kept stage now in the case: only one of
    exactly that mesh (:mod:`kept_check`)."""
    try:
        kept_check.put_back(case_path,
                            _check_folder(case_path, revision, stage))
    except OSError:
        logger.warning('the check of %s/%s was not put back',
                       revision, stage, exc_info=True)


def reopen_unchecked(session, store) -> None:
    """DP-7975. Quality is not done for a mesh whose check is not known any
    more: the verdict says "Not checked", and Export was open."""
    from foammesh.core.engine.base import qa_task_id
    from foammesh.core.engine.registry import ENGINE_REGISTRY

    engine_id = store.descriptor.engine_id
    if engine_id not in ENGINE_REGISTRY.ids():
        return
    check = qa_task_id(engine_id)
    if (check in store.settled_tasks(skipped=False)
            and not kept_check.checked(session.case_path)):
        store.stale_checks_below(
            store.descriptor.task(check).depends_on[:1], not_run=(check,))


def _strips_path(case_path, revision: str, stage: str) -> Path:
    return snapshots.stages_root(case_path) / revision / f'{stage}.strips.json'


def _keep_strips(case_path, revision: str, stage: str) -> None:
    """DP-7974. The cells each step left, with the mesh they are about."""
    try:
        _strips_path(case_path, revision, stage).write_text(json.dumps(
            stage_strip.load(case_path, 'snappy')), encoding='utf-8')
    except OSError:
        logger.warning('could not keep the cell counts beside %s/%s',
                       revision, stage, exc_info=True)


def restore_strips(case_path, revision: str, stage: str) -> None:
    """DP-7974. The cells shown on the steps are those of the kept stage now
    in the case: after Undo of Layers its step went on giving the cells of
    the mesh with layers."""
    task_id = snapshots.STAGE_TASKS.get(stage)
    if not task_id:
        return
    try:
        kept = json.loads(_strips_path(
            case_path, revision, stage).read_text(encoding='utf-8'))
        kept = kept if isinstance(kept, dict) else None
    except (OSError, ValueError):
        kept = None
    if stage == 'snappyHexMesh':                # three steps, and one mesh
        if kept is not None:
            stage_strip.replace(case_path, 'snappy', kept)
        return
    strips = stage_strip.load(case_path, 'snappy') if kept is None else kept
    order = list(snapshots.STAGE_TASKS.values())
    done = order[:order.index(task_id) + 1]
    strips = {task: strips[task] for task in done if task in strips}
    counts = stage_strip.mesh_counts(
        Path(case_path) / 'constant' / 'polyMesh')
    if counts and any(strips.get(task_id, {}).get(name) != value
                      for name, value in counts.items()):
        strips[task_id] = counts
    stage_strip.replace(case_path, 'snappy', strips)


def read_documents(case_path, revision: str, stage: str) -> dict | None:
    try:
        document = json.loads(
            _documents_path(case_path, revision, stage).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def record_stage_run(session, store, stage: str, captured: dict,
                     previous: dict | None, cells: int | None,
                     before: tuple | None = None) -> bool:
    """Add the run that just published *stage* to the undo history.

    ``previous`` is ``active.json`` as it stood before the capture: the
    snapshot the live mesh was a copy of. Without one there is nothing to go
    back to, and no step is recorded. DP-7918: it says ``no_mesh`` when the
    run found the case without the mesh it once had (an unlock deleted it);
    the step then goes back to no mesh, with the step states *before* the run.
    """
    revision = captured.get('revision')
    if not revision:
        return False
    # DP-7833. Also of the first mesh, which nothing goes back from: undoing
    # the stage after it comes back to it.
    write_documents(session.case_path, str(revision), stage, store,
                    made_with(session))
    if not previous:
        return False
    if previous.get('no_mesh'):
        tasks, publications = before or (None, None)
        undo = {'no_mesh': True, 'known': before is not None,
                'tasks': tasks, 'publications': publications}
        _record(session, store, stage, str(revision), undo, cells)
        return True
    source = (str(previous.get('revision') or ''), str(previous.get('stage') or ''))
    if not all(source) or source == (str(revision), stage):
        return False
    if snapshots.read_manifest(session.case_path, source[1], source[0]) is None:
        return False
    _record(session, store, stage, str(revision),
            {'revision': source[0], 'stage': source[1]}, cells)
    return True


def kept_in_case(session) -> tuple[str, str] | None:
    """``(revision, stage)`` of the kept mesh now in the case."""
    return snapshots.live_kept_stage(session.case_path)


def record_restore(session, store, kept: tuple | None,
                   replaced: tuple | None) -> None:
    """DP-8203. *Restore previous mesh* as a step of its own.

    It brought back the mesh from before Layers, and Edit went on offering
    "Undo Layers run", which put the same mesh there once more. *kept* and
    *replaced* are the ``(revision, stage)`` of the mesh that came back and of
    the one before it; there is a step only between two kept meshes.
    """
    if not (kept and replaced) or kept == replaced:
        return
    try:
        _record(session, store, kept[1], kept[0],
                {'revision': replaced[0], 'stage': replaced[1]}, None,
                label='Restore previous mesh')
    except Exception:  # noqa: BLE001 - the mesh is back all the same
        logger.warning('the restored mesh was not added to the history',
                       exc_info=True)


def _states_now(store) -> dict:
    tasks, publications = store.document_texts()
    return {'known': True, 'tasks': tasks, 'publications': publications,
            'completion': store.completion_text()}


def before_mesh_goes(session, store) -> dict | None:
    """DP-8596. The mesh of the case as an action of the history, before an
    unlock deletes it or *Restore previous mesh and settings* replaces it:
    the kept stage it is a copy of and the steps as they stand, no mesh for a
    case without one, ``None`` for a mesh that is in no kept stage."""
    kept = kept_in_case(session)
    if kept is None:
        from .earlier_mesh import has_mesh
        return (None if has_mesh(session.case_path)
                else dict(_states_now(store), no_mesh=True))
    keep_reached_states(session, store)
    return dict(_states_now(store), revision=kept[0], stage=kept[1])


def record_unlock(session, store, before: dict | None, title: str) -> None:
    """DP-8596. An unlock that took the mesh away is a step of the history.

    It was none: the list went on naming the run of the deleted mesh as where
    the case stood, and the way back to that run led over whatever a stopped
    step had left in the case.
    """
    if not (before or {}).get('stage'):
        return
    try:
        session.state.record_stage(f'Unlock {title}', {
            'kind': 'stage', 'unlock': True, 'stage': before['stage'],
            'revision': before['revision'],
            'engine_id': store.descriptor.engine_id, 'undo': before,
            'redo': dict(_states_now(store), no_mesh=True)})
        sync_pins(session)
    except Exception:  # noqa: BLE001 - the step is unlocked all the same
        logger.warning('the unlock was not added to the history',
                       exc_info=True)


def before_undone_unlock(session, store) -> dict:
    """DP-8847. The steps and the geometry before *Restore previous mesh and
    settings*. The files of that geometry are held beside it: the restore
    replaces the folder they are in."""
    from foammesh.support.utils import link_or_copy
    text = manifest_text(session.case_path)
    root = manifest_path(session.case_path).parent
    aside = root.with_name(root.name + '.before-undo')
    shutil.rmtree(aside, ignore_errors=True)
    try:
        for path in map(Path, manifest_artifacts(text)):
            if root in path.parents and path.is_file():
                held = aside / path.relative_to(root)
                held.parent.mkdir(parents=True, exist_ok=True)
                link_or_copy(path, held)
    except OSError:                     # the restore is what was asked for
        logger.warning('the geometry before the restore was not kept',
                       exc_info=True)
    return {'steps': dict(task_documents(store),
                          prepared=_prepared_text(session)),
            'manifest': text, 'aside': aside}


def _prepared_text(session) -> str | None:
    """Which prepared geometry the case has, as it is on disk."""
    from foammesh.core.geometry import PreparedGeometryStore
    try:
        return PreparedGeometryStore(session.case_path).current_path.read_text(
            encoding='utf-8')
    except OSError:
        return None


def _apply_prepared(session, text: str | None) -> None:
    """DP-8847. The prepared geometry of the case is again the one *text*
    names; the folders of all of them stay."""
    from foammesh.core.geometry import PreparedGeometryStore
    path = PreparedGeometryStore(session.case_path).current_path
    if text is None:
        path.unlink(missing_ok=True)
    elif text != _prepared_text(session):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + '.tmp')
        temporary.write_text(text, encoding='utf-8')
        replace_retrying(temporary, path)


def _mesh_stamp(session) -> tuple:
    """Which mesh the case has, by the sizes and times of its files; an SU2
    case has its mesh in the folder of the run."""
    from .domain_operations import _mesh_revision
    from .mesh_presence import native_mesh_artifact
    native = native_mesh_artifact(session.case_path)
    try:
        stat = Path(native).stat() if native else None
    except OSError:
        stat = None
    return (_mesh_revision(session.case_path),
            stat and (str(native), stat.st_size, stat.st_mtime_ns))


def keep_undone_geometry(session, found: dict, *, restored: bool) -> dict:
    """The geometry before and after the restore, for its step of the
    history, with the files of the one before it; empty for the same one."""
    from foammesh.support.utils import link_or_copy
    now = manifest_text(session.case_path)
    root = manifest_path(session.case_path).parent
    aside = found['aside']
    try:
        if not restored or now == found['manifest']:
            return {}
        for held in aside.rglob('*'):
            path = root / held.relative_to(aside)
            if held.is_file() and not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                link_or_copy(held, path)
    except OSError:                     # its Undo says that a file is gone
        logger.warning('the geometry before the restore was not kept',
                       exc_info=True)
    finally:
        shutil.rmtree(aside, ignore_errors=True)
    return {'undo': {'manifest': found['manifest']},
            'redo': {'manifest': now}}


def record_undone_unlock(session, store, before: dict | None, mark: int, *,
                         steps: dict, geometry: dict,
                         restored_mesh: bool) -> None:
    """DP-8596. *Restore previous mesh and settings* moves the mesh as well
    as the settings: one step of the history does both. DP-8847: and the
    steps and the geometry, also of a case without a mesh."""
    kept = kept_in_case(session) if restored_mesh else None
    undo, redo = geometry.get('undo') or {}, geometry.get('redo') or {}
    try:
        if before is None or kept is None:
            # A mesh that is in no kept stage stays through an Undo, and its
            # steps are out of date then.
            session.state.record_step('restore previous mesh and settings', {
                'kind': 'task', 'engine_id': store.descriptor.engine_id,
                'mesh_stays': restored_mesh, 'mesh': _mesh_stamp(session),
                'undo': {**steps, **undo},
                'redo': {**_states_now(store), **redo,
                         'prepared': _prepared_text(session)}}, mark)
            return
        session.state.record_step('restore previous mesh and settings', {
            'kind': 'stage', 'unlock': True, 'stage': kept[1],
            'revision': kept[0], 'engine_id': store.descriptor.engine_id,
            'undo': {**before, **undo, 'prepared': steps['prepared']},
            'redo': dict(
                _states_now(store), revision=kept[0], stage=kept[1],
                prepared=_prepared_text(session), **redo)}, mark)
        sync_pins(session)
    except Exception:  # noqa: BLE001 - the mesh is back all the same
        logger.warning('the restored mesh was not added to the history',
                       exc_info=True)


def _record(session, store, stage: str, revision: str, undo: dict,
            cells: int | None, label: str = '') -> None:
    session.state.record_stage(label or label_for(stage, cells), {
        'kind': 'stage', 'stage': stage, 'revision': revision,
        'engine_id': store.descriptor.engine_id,
        'undo': undo, 'redo': {'revision': revision, 'stage': stage},
    })
    sync_pins(session)


def sync_pins(session) -> None:
    """Keep every snapshot the history can still reach."""
    pairs = set()
    for companion in session.state.history.companions():
        if companion.get('kind', 'stage') != 'stage':
            continue
        for key in ('undo', 'redo'):
            action = companion.get(key)
            if action and not action.get('no_mesh'):
                pairs.add((action['revision'], action['stage']))
    snapshots.set_pins(session.case_path, pairs)


def settle_old_layers_skip(session) -> None:
    """DP-7974. Up to 1.1.18 a check could mark Layers as skipped, and its
    step states do not say that nobody chose it. Layers that are set are
    grown by the next run."""
    try:
        if not session.state.db.getKeys('addLayers/layers'):
            return
        task_store(session, 'snappy').read_old_skip('snappy.layers')
    except (AttributeError, LookupError, OSError, ValueError):
        logger.warning('the old skip of Layers was not read', exc_info=True)


def _restore_documents(session, store, action: dict) -> None:
    documents = read_documents(session.case_path, action['revision'], action['stage'])
    if documents is not None:
        store.restore_documents(documents.get('tasks'), documents.get('publications'))
        settle_old_layers_skip(session)
        if action['stage'] == 'blockMesh':
            store.open_after_mesh_of(snapshots.STAGE_TASKS['blockMesh'])
    restore_layers(session.case_path, action['revision'], action['stage'])
    restore_strips(session.case_path, action['revision'], action['stage'])
    restore_check(session.case_path, action['revision'], action['stage'])
    reopen_unchecked(session, store)


def restore_layers(case_path, revision: str, stage: str) -> None:
    """DP-7832. The layer record of the kept stage now in the case; none for
    a stage before the layers, or one kept without it."""
    try:
        put_layer_record(case_path, (read_documents(
            case_path, revision, stage) or {}).get('layers'))
    except OSError:
        logger.warning('the layer record of %s/%s was not put back',
                       revision, stage, exc_info=True)


def steps_of_restored_mesh(session, store, documents: dict,
                           stage: str = '', before: tuple = ()) -> None:
    """DP-7958. The steps after *Restore previous mesh* put a mesh back.

    *documents* are the step states kept with that mesh, ``{}`` for none, and
    *stage* the snappy stage it ends at. A copy taken while a Run to end went
    on holds the states from before that run, so the stage is recorded as the
    run would have, and what the stages after it left is out of date. The
    settings are the person's and stay: a step set otherwise since is out of
    date too. *before* are the states as they were, for a mesh kept without
    its own (DP-9524: they were opened while it was put back).
    """
    from .mesher_results import _stale_steps

    known = documents.get('tasks') is not None
    if known:
        store.restore_documents(documents['tasks'],
                                documents.get('publications'))
        settle_old_layers_skip(session)
    elif before:
        store.restore_documents(*before)
    task_id = snapshots.STAGE_TASKS.get(stage)
    if task_id and any(task.task_id == task_id
                       for task in store.descriptor.ordered_tasks()):
        if known and task_id not in store.settled_tasks():
            store.record_stage_chain_success(task_id)
            store.settle_run_confirmations((task_id,))
        if stage != 'snappyHexMesh':
            store.stale_after(task_id)
    _stale_steps(session, {'settings': documents.get('settings'),
                           'geometry': documents.get('geometry') or ''})
    reopen_unchecked(session, store)


def _apply_stage(session, store, action: dict, direction: str) -> bool:
    """Put the mesh of *action* into the case. DP-7830: True when it took the
    place of a loaded mesh, which is then the copy Restore previous mesh puts
    back."""
    from foammesh.core.case.model import leave_external_mesh
    from foammesh.core.mesh.recovery import MeshRecoveryService

    case = Path(session.case_path)
    service = MeshRecoveryService()
    try:
        loaded = service.set_loaded_mesh_aside(case, operation=direction)
    except PermissionError as error:
        raise _in_use(case, error) from error
    except OSError as error:
        raise StepRefused(
            f'the loaded mesh, which this would replace, could not be kept: '
            f'{error}', 'loaded_mesh_not_kept') from error
    try:
        put_stage_in_place(
            session, store, action,
            leave=(lambda: leave_external_mesh(case)) if loaded else None)
    except BaseException:
        service.discard(loaded)
        raise
    if loaded is None:
        return False
    service.mark_available(loaded)
    return True


@contextmanager
def steps_open(session, store, task_id: str | None = None):
    """DP-9524. The steps from *task_id* on are to run again while the mesh of
    the case is exchanged; the caller writes the states of the new one after.

    They were written last only: a program that ended in between, or a file in
    use, left the other mesh with every step done. A failure that left the
    mesh as it was puts the states back.
    """
    if store is None:                       # a case with no mesher chosen
        yield
        return
    before = store.document_texts()
    mesh = _mesh_stamp(session)
    try:
        store.open_from(task_id)
        yield
    except BaseException:
        if _mesh_stamp(session) == mesh:
            store.restore_documents(*before)
        raise


def put_stage_in_place(session, store, action: dict, *, leave=None) -> None:
    keep_reached_states(session, store)
    states = store.document_texts()
    with steps_open(session, store, None if action.get('no_mesh') else
                    snapshots.STAGE_TASKS.get(action['stage'])):
        _put_in_place(session, store, action, states, leave)


def _put_in_place(session, store, action, states, leave) -> None:
    from foammesh.core.case import record_generated_mesh
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.core.jobs.run_records import discard_decomposition
    from foammesh.core.mesh import mesh_stage

    case = Path(session.case_path)
    if action.get('no_mesh'):
        _take_mesh_away(case, store, action)
        if leave is not None:
            leave()
        return
    with mesh_replacement(case):
        snapshots.restore(case, action['stage'], action['revision'])
        # DP-7918. What speaks of the mesh this one replaced goes with it.
        # The processor cases of a parallel run held that mesh: the view drew
        # them, and the next parallel stage would have meshed them.
        mesh_stage.put_back(case, action['stage'], snapshots.made_at(
            case, action['stage'], action['revision']))
        discard_decomposition(case)
        (case / MESH_BEHIND).unlink(missing_ok=True)
        if leave is not None:
            leave()
        record_generated_mesh(case, provenance={
            'generated_by': f"snappy:{action['stage']}"})
    if read_documents(case, action['revision'], action['stage']) is None:
        store.restore_documents(*states)        # none were kept with it
    _restore_documents(session, store, action)


#: ``DomainOperations.MESH_BEHIND``: the case root is older than its run.
MESH_BEHIND = 'foammesh/mesh-behind.json'


def _in_use(case: Path, held) -> StepRefused:
    """DP-8269. A step not taken for a file in use: *held* is the place in
    the case, or the error of Windows, which was said as it came."""
    code = 'mesh_in_use'
    if isinstance(held, OSError):
        name = str(held.filename or '')
        if 'polyMesh' in name:      # or a name it has while it is replaced
            held = 'constant/polyMesh'
        else:
            code = 'file_in_use'
            try:
                held = Path(name).relative_to(case).as_posix()
            except ValueError:
                held = 'a file of the case'
    return StepRefused(f'a program is using {held}; close it and try again',
                       code)


def _take_mesh_away(case: Path, store, action: dict) -> None:
    """DP-7918. The case as the run found it: without a mesh."""
    take_mesh_away(case)
    if action.get('known'):
        store.restore_documents(action['tasks'], action['publications'])
    else:
        store.stale_stages_from('snappy.base_grid')


def take_mesh_away(case: Path) -> None:
    """The mesh of the case and what speaks of it; no step state."""
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.core.jobs import unlock_transaction
    from foammesh.core.jobs.run_records import discard_decomposition

    with mesh_replacement(case):
        unlock_transaction.remove_results(case)
        left = unlock_transaction.results_left(case)
        if left:
            raise _in_use(case, left[0])
        for name in snapshots.LEVEL_FIELDS:
            for field in (case / '0' / name, case / '0' / f'{name}.gz'):
                field.unlink(missing_ok=True)
        discard_decomposition(case)
        (case / MESH_BEHIND).unlink(missing_ok=True)
        snapshots.mark_no_mesh(case)
    put_layer_record(case, None)


def _apply(session, companion: dict, direction: str) -> bool:
    """Move what the settings snapshot cannot hold, for one step. True when
    it replaced a loaded mesh (:func:`_apply_stage`)."""
    kind = companion.get('kind', 'stage')
    try:
        if kind != 'geometry' and 'manifest' in companion[direction]:
            _apply_geometry(session, companion[direction])      # DP-8847
        if 'prepared' in companion[direction]:
            _apply_prepared(session, companion[direction]['prepared'])
        if kind == 'geometry':
            _apply_geometry(session, companion[direction])
        elif kind == 'task':
            _apply_task(session, companion, direction)
        else:
            store = task_store(session, companion.get('engine_id'))
            action = companion[direction]
            replaced = _apply_stage(session, store, action, direction)
            if 'completion' in action:                          # DP-8596
                if action.get('stage') and action.get('known'):
                    store.restore_documents(
                        action['tasks'], action['publications'])
                    reopen_unchecked(session, store)
                store.restore_completion(action['completion'])
            return replaced
    except PermissionError as error:
        raise _in_use(Path(session.case_path), error) from error
    return False


def follow_loaded_mesh(session, operation: str) -> None:
    """DP-8144. After a command: whether the steps of the case are away,
    because a mesh was loaded in place of theirs, or are back."""
    from foammesh.core.case import WorkflowMode, load_case_metadata

    history = getattr(session.state, 'history', None)
    loading = operation.startswith('mesh.import.')
    if history is None or not (loading or history.steps_away):
        return
    try:
        away = load_case_metadata(
            session.case_path).workflow is WorkflowMode.MESH_EXTERNAL
    except (OSError, ValueError, KeyError, TypeError):
        return
    if not away:
        history.bring_steps_back()
    elif loading:
        history.put_steps_away()


def refuse_away(history, direction: str, steps: int = 1) -> None:
    reason = history.away_reason(direction, steps)
    if reason:
        raise UndoNotAllowedError(reason, details={
            'reason': 'steps_away', 'label': (
                history.undo_label() if direction == 'undo'
                else history.redo_label())})


def _step_states(session) -> tuple | None:
    """The mesher and the step states of the case, as they are on disk."""
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)
    try:
        engine_id = str(configured_engine_id(session.state.db)).strip().lower()
        if engine_id not in ENGINE_REGISTRY.ids():
            return None
        return engine_id, *task_store(session, engine_id).document_texts()
    except (AttributeError, LookupError, OSError, ValueError):
        logger.debug('the step states were not read', exc_info=True)
        return None


def _bring_states_back(session, direction: str, found: tuple | None) -> bool:
    """DP-8317. The step states follow a move that no mesh run is part of.

    Undo of what a finished mesh was made from makes its steps out of date.
    Redo brought the settings back and left the steps so, though the mesh was
    again the mesh of the settings. *found* are the states before this move;
    when they are the ones the last move over the same step left, nothing has
    happened since, and those from before that move are put back.
    """
    if found is None:
        return False
    moved = session.state.history.last_moved(direction)
    now = _step_states(session)
    if moved is None or now is None:
        return False
    back = moved.states[0] if (
        moved.states and moved.states[1] == found
        and moved.states[0][0] == now[0]) else now
    if back != now:
        try:
            task_store(session, back[0]).restore_documents(*back[1:])
        except OSError:
            logger.warning('the step states were not put back', exc_info=True)
            back = now
    moved.states = (found, back)
    return back != now


def _mesh_named(session) -> dict | None:
    """DP-8596. The kept stage the history says the case has, when the case
    has another one, or none. ``None`` too for a mesh that is no kept stage:
    it was changed or loaded, and is nobody's to replace."""
    from .earlier_mesh import has_mesh

    companion = session.state.history.undo_companion() or {}
    if not companion or companion.get('kind', 'stage') != 'stage':
        return None
    action = companion.get('redo') or {}
    if not action.get('stage') or session.state.history.steps_away:
        return None
    live = kept_in_case(session)
    named = str(action['revision']), str(action['stage'])
    if live == named or (live is None and has_mesh(session.case_path)):
        return None
    return dict(companion, undo=action)


def _task_of(companion: dict, action: dict) -> str | None:
    """DP-9025. The step of the workflow a step of the history is about."""
    if companion.get('kind', 'stage') == 'stage':
        return None if action.get('no_mesh') else snapshots.STAGE_TASKS.get(
            action.get('stage'))
    return companion.get('task_id')


async def step(session, direction: str, count: int,
               moved: set | None = None, reached: dict | None = None) -> int:
    """Take *count* steps back (``'undo'``) or forward (``'redo'``).

    Returns how many were taken. A step that moves more than the settings
    restores it first, off the owner loop; the history only moves once that
    has worked. ``moved``, when given, receives the kinds of step taken, and
    ``'loaded_mesh'`` when a loaded mesh was replaced and kept (DP-7830).
    ``reached`` receives the ``task`` the last of them is about (DP-9025).
    """
    from .domain_operations import _follow_new_names, _names_to_follow
    from .facade import (_follow_history, _referenced_geometry_ids,
                         settings_of_locked_steps, stale_steps_moved_past)

    history = session.state.history
    taken = 0
    kinds: set = moved if moved is not None else set()
    mesh_gone = False
    refuse_away(history, direction, count)      # DP-8182: all or none
    for _ in range(count):
        companion = (history.undo_companion() if direction == 'undo'
                     else history.redo_companion())
        label = history.undo_label() if direction == 'undo' else history.redo_label()
        if direction == 'undo' and not history.can_undo():
            break
        if direction == 'redo' and not history.can_redo():
            break
        before = _step_states(session)
        moves = 'manifest' in ((companion or {}).get(direction) or {})
        written = _names_to_follow(session) if moves else {}
        if companion:
            try:
                action = companion.get(direction) or {}
                if (companion.get('kind', 'stage') == 'stage'
                        and action.get('stage')):
                    # Plan 50 IP17. A stage a parallel run kept as processor
                    # cases is gathered before it is put back.
                    await snapshots.gather_if_needed(
                        session.case_path, action['stage'],
                        action.get('revision'))
                if await asyncio.to_thread(
                        _apply, session, companion, direction):
                    kinds.add('loaded_mesh')
                    history.bring_steps_back()
            except (snapshots.SnapshotError, StepRefused,
                    PreconditionFailedError) as error:
                reason = (getattr(error, 'details', None) or {}).get('error')                     if isinstance(error, PreconditionFailedError)                     else error.code
                raise UndoNotAllowedError(
                    f'{label!r} cannot be '
                    f'{"undone" if direction == "undo" else "redone"}: {error}',
                    details={'reason': reason, 'label': label}) from error
            kinds.add(companion.get('kind', 'stage'))
            if reached is not None and _task_of(companion, action):
                reached['task'] = _task_of(companion, action)
            if moves:
                kinds.add('geometry')
            if companion.get('kind', 'stage') == 'stage':
                mesh_gone = bool(action.get('no_mesh'))
        kind = companion.get('kind', 'stage') if companion else None
        states = (None if kind == 'stage' or direction == 'redo'
                  and (companion or {}).get('mesh_stays') else before)
        settings = settings_of_locked_steps(session)
        named = _referenced_geometry_ids(session)
        if direction == 'undo':
            session.state.undo(stage_applied=bool(companion))
        else:
            session.state.redo(stage_applied=bool(companion))
        # DP-7690. Step by step: the geometry steps among them hold the
        # manifest as it stood between the deletions.
        _follow_history(session, named)
        if written:                                     # DP-8377
            _follow_new_names(session, written, layers=False)
        # DP-7353. A mesh or an accepted step brings its own step states.
        if (kind in (None, 'geometry')
                and stale_steps_moved_past(session, settings,
                                           geometry=kind == 'geometry')):
            kinds.add('task')
        if _bring_states_back(session, direction, states):
            kinds.add('task')
        taken += 1
    named = None
    if taken and not mesh_gone and 'loaded_mesh' not in kinds:
        # DP-8596. An entry brings back the mesh it names, whatever the case
        # held when it was picked.
        named = _mesh_named(session)
    if named is not None:
        action = named['undo']
        try:
            await snapshots.gather_if_needed(
                session.case_path, action['stage'], action.get('revision'))
            await asyncio.to_thread(_apply, session, named, 'undo')
            kinds.add('stage')
        except (snapshots.SnapshotError, StepRefused, OSError,
                PreconditionFailedError):
            logger.warning('the mesh the history names was not put back',
                           exc_info=True)
    operation = f'history.{direction}'
    if 'stage' in kinds:
        sync_pins(session)
        session.state.bus.publish(
            Event.ARTIFACT_MESH_CHANGED, operation=operation,
            **({'removed': True} if mesh_gone else {}))
    if 'geometry' in kinds:
        session.state.bus.publish(Event.ARTIFACT_GEOMETRY_CHANGED,
                                  operation=operation, geometry_id=None)
    if kinds & {'stage', 'task'}:
        steps_changed(session, operation)
    return taken


def steps_changed(session, operation: str) -> None:
    """Tell the window to read the step states again."""
    session.state.bus.publish(Event.ARTIFACT_QUALITY_CHANGED,
                              operation=operation,
                              job_id=None, artifacts=[], quality=None)


#: The commands that make the mesh, whole or a step of it.
MESH_RUNS = frozenset({'workflow.run_pipeline', 'workflow.run_stage',
                       'mesh.gmsh.run', 'gmsh.mesh.run'})


def _mesh_files(session) -> tuple:
    """The mesh of the case and the verdict on its elements, as stamps."""
    from foammesh.core.gmsh.quality import REPORT_PATH

    from .domain_operations import _mesh_revision
    try:
        stat = (Path(session.case_path) / REPORT_PATH).stat()
        gate = (stat.st_size, stat.st_mtime_ns)
    except OSError:
        gate = None
    return _mesh_revision(session.case_path), gate


def run_begins(session, operation: str) -> None:
    """Keep which mesh there was, for :func:`settings_moved_on`."""
    session.mesh_before_run = (
        _mesh_files(session) if operation in MESH_RUNS else None)


def _layers_set_since(session, entry: dict, graph) -> bool:
    """DP-8974. Whether layers were asked for after a mesh was made without
    them: no step that made the mesh is stale then. After a run that was
    asked for none, Layers may still wait for a check, so its state says
    nothing, unless a person leaves the step out. Not while no surface is
    given layers: such a setting changes no mesh. A mesh that was never
    finished is only noted, as before (DP-7807)."""
    from foammesh.core.engine.contracts import TaskState
    from foammesh.core.mesh import mesh_stage

    if 'snap' not in (entry.get('steps') or ()):
        return False
    if entry.get('layers_asked') is False:
        if 'snappy.layers' in graph.skipped_by_person():
            return False
    elif (entry.get('layers_asked')
            and graph.state('snappy.layers') is TaskState.CONFIGURED):
        return True             # DP-8990: set anew under the mesh it is in
    elif (graph.state('snappy.layers') is not TaskState.CONFIGURED
            or not (entry.get('finished')
                    or graph.state('snappy.qa') is TaskState.STALE)):
        return False
    try:
        try:
            return mesh_stage._layers_set(session.state.db, session.case_path)
        except FileNotFoundError:       # the case holds no written settings
            from foammesh.core.engine.snappy import CaseBuilder, _unit_bbox
            return any(int(count or 0) > 0 for count in CaseBuilder(
                session.state.db, _unit_bbox()).requested_layer_counts(
                ).values())
    except Exception:  # noqa: BLE001 - never stops an export by itself
        logger.warning('the layers that are set were not read', exc_info=True)
        return False


def settings_moved_on(session) -> bool:
    """DP-8317. Whether the mesh of the case was made with other settings, or
    of another geometry, than the case has now: the step that made it is out
    of date. An Undo went on under a finished mesh until the project was
    empty, and the window called the mesh accepted and fine to use.

    DP-8468. An imported mesh was made of no settings of the case, whatever
    the steps of an earlier run say.

    DP-8520. A run checks its new mesh before its step is finished: the mesh
    it has made by then is of the settings the case has."""
    from foammesh.core.engine.contracts import TaskState
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)
    from foammesh.core.mesh import mesh_stage

    from foammesh.core.run_result import imported_result

    before = getattr(session, 'mesh_before_run', None)
    if before is not None and _mesh_files(session) != before:
        return False
    made = {'gmsh': ('gmsh.compute', 'gmsh.publish')}
    #: What else puts the mesh of a mesher out of date than a step marked so.
    also = {'snappy': _layers_set_since}
    try:
        entry = mesh_stage.read(session.case_path) or {}
        made['snappy'] = tuple(
            task for task in (snapshots.STAGE_TASKS.get(stage)
                              for stage in entry.get('steps') or ()) if task)
        engines = [str(configured_engine_id(session.state.db)).strip().lower()]
        if engines[0] not in ENGINE_REGISTRY.ids():
            engines = list(made)        # the choice of a mesher is undone too
        for engine_id in engines:
            store = task_store(session, engine_id)
            if store.document_texts()[0] is None:
                continue
            graph = store.load()
            if any(graph.state(task) is TaskState.STALE
                   for task in made.get(engine_id, ())) or (
                    engine_id in also
                    and also[engine_id](session, entry, graph)):
                return imported_result(session.case_path) is None
    except (AttributeError, LookupError, OSError, ValueError):
        logger.debug('the steps of the mesh were not read', exc_info=True)
    return False


#: DP-8974. The refusal code of every export while the mesh is out of date.
MESH_OUT_OF_DATE = 'mesh_out_of_date'


def refuse_an_old_mesh(session) -> None:
    """DP-8974. No export hands on a mesh that is out of date: the window
    holds its Export page shut then, and an operation does the same. A case
    with no mesh is left to the export, which says that."""
    from foammesh.core.facade.mesh_presence import holds_a_mesh
    if settings_moved_on(session) and holds_a_mesh(session.case_path):
        raise PreconditionFailedError(
            'This mesh is out of date: the settings or the geometry changed '
            'after it was made. Mesh again, or press Redo if you undid them, '
            'then export. Nothing has been exported.',
            details={'error': MESH_OUT_OF_DATE})


# ---- geometry steps ------------------------------------------------------- #

def manifest_path(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'geometry' / 'manifest.json'


def manifest_text(case_path) -> str | None:
    """The geometry manifest as it is on disk, or ``None`` when there is none."""
    try:
        return manifest_path(case_path).read_text(encoding='utf-8')
    except OSError:
        return None


def restore_manifest(case_path, text: str | None) -> None:
    """Put the geometry manifest back as :func:`manifest_text` read it."""
    if text is None or text == manifest_text(case_path):
        return
    path = manifest_path(case_path)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(text, encoding='utf-8')
    replace_retrying(temporary, path)


def manifest_artifacts(text: str | None) -> set[str]:
    """Every file a manifest names: current artifacts and kept revisions."""
    if not text:
        return set()
    try:
        document = json.loads(text)
    except ValueError:
        return set()
    paths: set[str] = set()
    for key in ('geometries', 'removed'):
        for entry in document.get(key) or ():
            if not isinstance(entry, dict):
                continue
            for record in (entry, *(entry.get('revisions') or ())):
                if not isinstance(record, dict):
                    continue
                for name in ('artifact', 'cad_artifact'):
                    if record.get(name):
                        paths.add(str(record[name]))
    for item in document.get('parts_removed') or ():
        # DP-7690. The files of a deletion that a step can still reach.
        paths.update(map(str, (*(item.get('files') or ()),
                               item.get('entries') or '')))
    return paths - {''}


def record_geometry_step(session, operation: str, before: str | None,
                         after: str | None, mark: int, *,
                         build=None) -> bool:
    """Add the geometry operation that just ran to the undo history.

    Nothing is recorded when the manifest did not change: such an operation
    moved no geometry (a refused edit, a preview) and its settings commits, if
    any, remain steps of their own. *build*: the matrix by which what Build
    solid made went along (DP-9505).
    """
    if before == after or operation not in GEOMETRY_STEPS:
        return False
    session.state.record_step(
        GEOMETRY_STEPS[operation],
        {'kind': 'geometry', 'operation': operation,
         'undo': {'manifest': before, **({} if build is None else {
             'build_back': build})},
         'redo': {'manifest': after, **({} if build is None else {
             'build': build})}},
        mark)
    return True


def put_back(session, before: str | None, mark: int) -> None:
    """The case as it was before a geometry operation that failed (DP-7692).

    The operation may have written some of its results and stopped at the
    next: the manifest, the settings and the history go back together, and
    the files only its own results name go.
    """
    now = manifest_text(session.case_path)
    if now != before:
        _write_manifest(session.case_path, before)
        made = manifest_artifacts(now) - manifest_artifacts(before)
        root = manifest_path(session.case_path).parent
        for path in made - protected_geometry_paths(session):
            if root in Path(path).parents:
                Path(path).unlink(missing_ok=True)
    session.state.take_back(mark)


def protected_geometry_paths(session) -> set[str]:
    """Files a geometry revision clean-up must keep: the history can reach them."""
    paths: set[str] = set()
    for companion in session.state.history.companions():
        for key in ('undo', 'redo'):
            paths |= manifest_artifacts((companion.get(key) or {}).get('manifest'))
    return paths


def _with_the_rest(text: str | None, now: str | None) -> str | None:
    """*text* with what the manifest on disk holds and the step never knew.

    DP-7691. A file imported after the step, and undone before it, is only in
    the manifest on disk, and the redo of its import asks for it there. It
    goes on the removed list, from which it comes back. DP-7690: the same for
    a deletion that Redo is about to reach.
    """
    if not now:
        return text
    document = json.loads(text) if text else {
        'schema_version': 1, 'geometries': []}
    held = json.loads(now)
    known = {str(entry.get('geometry_id')) for key in ('geometries', 'removed')
             for entry in document.get(key) or ()}
    files = [entry for key in ('removed', 'geometries')
             for entry in held.get(key) or ()
             if str(entry.get('geometry_id')) not in known]
    seen = {item.get('id') for item in document.get('parts_removed') or ()}
    parts = [item for item in held.get('parts_removed') or ()
             if item.get('id') not in seen]
    if not files and not parts:
        return text
    if held.get('unit'):
        document.setdefault('unit', held['unit'])                # DP-8327
    for key, more in (('removed', files), ('parts_removed', parts)):
        if more:
            document[key] = [*(document.get(key) or ()), *more]
    return json.dumps(document, indent=2, sort_keys=True) + '\n'


def _apply_geometry(session, action: dict) -> None:
    text = _with_the_rest(action.get('manifest'),
                          manifest_text(session.case_path))
    missing = sorted(path for path in manifest_artifacts(text)
                     if not Path(path).is_file())
    if missing:
        raise StepRefused(
            f'a geometry file this step needs is gone ({Path(missing[0]).name})',
            'geometry_file_missing')
    _write_manifest(session.case_path, text)
    back, on = action.get('build_back'), action.get('build')
    if back is not None or on is not None:                         # DP-9505
        import numpy
        from foammesh.core.gmsh import build_move

        if build_move.carry(session.case_path, on if back is None
                            else numpy.linalg.inv(numpy.array(back)),
                            back=back is not None)[0]:
            build_move.tell(session)


def _write_manifest(case_path, text: str | None) -> None:
    path = manifest_path(case_path)
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(text, encoding='utf-8')
    replace_retrying(temporary, path)


# ---- task steps ----------------------------------------------------------- #

def task_documents(store) -> dict:
    """The two documents a step's state lives in, as they are on disk.

    The publication records are not among them: accepting or finishing a step
    does not write them, and they describe meshes that undo must leave alone.
    """
    tasks, _publications = store.document_texts()
    return {'tasks': tasks, 'completion': store.completion_text()}


def record_task_step(session, store, task_id: str, label: str,
                     before: dict, after: dict, mark: int) -> bool:
    """Add an acceptance, finish, skip or reopen to the undo history."""
    if before == after:
        return False
    session.state.record_step(
        label,
        {'kind': 'task', 'engine_id': store.descriptor.engine_id,
         'task_id': task_id, 'undo': before, 'redo': after},
        mark)
    return True


def _apply_task(session, companion: dict, direction: str) -> None:
    store = task_store(session, companion.get('engine_id'))
    action = companion[direction]
    other = companion.get('redo' if direction == 'undo' else 'undo') or {}
    if direction == 'redo' and companion.get('mesh_stays'):
        # DP-8847. The Undo left the mesh and called it out of date. It is
        # the mesh of its steps again, whatever was said of them since,
        # unless another one was made meanwhile.
        if companion.get('mesh') == _mesh_stamp(session):
            store.restore_documents(action['tasks'], action['publications'])
            store.restore_completion(action['completion'])
            return
        store.stale_stages_from(next(
            task.task_id for task in store.descriptor.ordered_tasks()
            if task.engine_stage))
        store.restore_step(action['tasks'], action['completion'])
        return
    # Undoing an acceptance marks what was reached through it stale. DP-8317:
    # either way, a mesh made or out of date since the step stays so.
    store.restore_step(action.get('tasks'), action.get('completion'),
                       reopened=companion.get('task_id')
                       if direction == 'undo' else None,
                       left_with=None if direction == 'undo'
                       and companion.get('mesh_stays')
                       else other.get('tasks'))
