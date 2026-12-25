"""The finished mesh of the case while a snappyHexMesh run is at work (DP-8630).

snappyHexMesh meshes the case in place, so a run over a finished mesh had
replaced it with the base grid within seconds. One stopped, or one that
failed, after that left the last stage it had kept as the mesh of the case:
MEASURED, 326,478 checked cells became a base grid of 17,576, and nothing
said so.

The mesh is noted before the run changes it. It is a copy of a kept stage as
a rule, and that stage is all there is to note; an imported or a changed mesh
is in no copy, and a recovery point is made of it, which the run's first
program then uses as its own. A run that ends without a mesh puts the noted
one back with its records, its check and its step states. The stages the run
finished stay in ``foammesh/stages``, for *Resume from ...*.

``foammesh/earlier-mesh.json`` is there from the note to the end of the run.
After a program that ended in between, the next reader of the mesh finds it
and puts the mesh back (``DomainOperations._bring_up_kept_stage``).

DP-8596. A run of one step first puts the mesh in the case that it reads. It
goes back to whatever the case had, a mesh that is not finished too, and none
at all: Unlock takes the mesh away, and Cancel in the step after it left the
mesh of an earlier step in the case. With no mesh noted (``none``) that mesh
is taken away again, and *Restore previous mesh and settings* still has the
one from before the unlock.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
from pathlib import Path

from foammesh.core.jobs import stage_snapshots as snapshots
from foammesh.core.mesh import mesh_stage
from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

NOTE = 'foammesh/earlier-mesh.json'
#: Marks for the payload of a run: the mesh is the case's again, or it could
#: not be put back yet and the next reader of the mesh tries again.
KEPT, WAITING = 'kept', 'waiting'
#: DP-8596. The case had no mesh before the run, and has none again.
NONE = 'none'


def read(case_path) -> dict | None:
    try:
        note = json.loads((Path(case_path) / NOTE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return note if isinstance(note, dict) else None


def _write(case_path, note: dict) -> None:
    path = Path(case_path) / NOTE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(note, indent=2, sort_keys=True),
                         encoding='utf-8')
    replace_retrying(temporary, path)


def _text(path) -> str | None:
    try:
        return Path(path).read_text(encoding='utf-8')
    except OSError:
        return None


def park(case_path) -> None:
    """The run has ended and changes the mesh of the case no more; what the
    case says of that mesh is about to be written."""
    found = read(case_path)
    if found and found.pop('running', None):
        found['root'] = _sizes(case_path)
        _write(case_path, found)


def drop(case_path) -> None:
    (Path(case_path) / NOTE).unlink(missing_ok=True)


def _identity(case_path) -> str:
    from foammesh.core.workflow.task_state_store import mesh_identity
    return str(mesh_identity(case_path) or '')


def _sizes(case_path) -> dict:
    """Not the times: a project packed and opened again keeps the sizes."""
    root = Path(case_path) / 'constant' / 'polyMesh'
    try:
        return {path.name: path.stat().st_size
                for path in root.iterdir() if path.is_file()}
    except OSError:
        return {}


def _record_of_mesh(case_path) -> str:
    """What the case's own record says its mesh is. A run writes it at its
    end; an import, a restore and a Gmsh run write it with their mesh."""
    from foammesh.core.case import load_case_metadata
    try:
        stored = load_case_metadata(case_path).to_dict()
    except (OSError, ValueError, KeyError, TypeError):
        return ''
    made = stored.get('provenance') or {}
    return json.dumps([stored.get(name) for name in (
        'workflow', 'mesh_origin', 'mesh_fingerprint')] + [
            made.get('generated_by'), made.get('mesh_transform')],
        sort_keys=True, default=str)


def _finished(case_path, missing) -> bool:
    """Whether the case's mesh is one somebody may count on: made to the end,
    imported, or ended at Castellation on purpose and checked."""
    from foammesh.core.quality import kept_check

    entry = mesh_stage.read(case_path)
    if entry is None or entry.get('finished'):
        return True
    last = (entry.get('steps') or [''])[-1]
    if missing or last in ('', 'blockMesh'):
        return False
    return last != 'castellation' or kept_check.checked(case_path)


def follow(case_path) -> None:
    """DP-8596. The run made one of the steps it needs again, and the case's
    record names that one now: the note is still about this run."""
    found = read(case_path)
    if found and found.get('running'):
        found['record'] = _record_of_mesh(case_path)
        _write(case_path, found)


def has_mesh(case_path) -> bool:
    sizes = _sizes(case_path)
    return bool(sizes.get('points') or sizes.get('points.gz'))


def note(case_path, documents, missing=(), *, step=False) -> dict | None:
    """Note the finished mesh the case has, before a run changes it.

    *documents* are the step states, *missing* the steps the mesh still needs
    (:func:`mesh_stage.missing_steps`). ``None`` without a finished mesh. One
    noted by a run that never ended is still the one to go back to. *step*:
    a run of one step, which goes back to an unfinished mesh and to none.
    """
    from foammesh.core.jobs.run_records import RecoveryGate
    from foammesh.core.mesh.recovery import MeshRecoveryService

    case = Path(case_path)
    if RecoveryGate(case).check().blocked:
        return None                     # the run is refused, with the reason
    found = settle(case)
    if found is not None:
        found['running'] = True
        found['record'] = _record_of_mesh(case)
        _write(case, found)
        return found
    if (case / 'foammesh' / 'pending-gather.json').is_file():
        return None
    if not has_mesh(case):
        if not step:
            return None
        found = {'running': True, 'none': True,
                 'active': snapshots.active(case),
                 'record': _record_of_mesh(case)}
        _write(case, found)
        return found
    if not step and not _finished(case, missing):
        return None
    tasks, publications = documents or (None, None)
    found = {'running': True, 'known': documents is not None,
             'tasks': tasks, 'publications': publications,
             'identity': _identity(case), 'record': _record_of_mesh(case)}
    kept = snapshots.live_kept_stage(case)
    if kept is not None:
        found.update(revision=kept[0], stage=kept[1])
    else:
        found['recovery_id'] = MeshRecoveryService().snapshot(
            case, operation='workflow.run_pipeline').recovery_id
        if mesh_stage.read(case) is None:
            # Nothing is known of what made it; nor is it afterwards.
            found['unmade'] = _text(case / mesh_stage.NOTE)
    _write(case, found)
    return found


def _still_there(case: Path, found: dict) -> bool:
    from foammesh.core.mesh.recovery import MeshRecoveryService
    if found.get('none'):
        return True
    if found.get('stage'):
        return snapshots.stage_mesh_path(
            case, str(found['stage']), str(found.get('revision'))) is not None
    return MeshRecoveryService.point_for(
        case, str(found.get('recovery_id') or '')) is not None


def _stands(case: Path, found: dict) -> bool:
    same = (found.get('record') == _record_of_mesh(case)
            if found.get('running') else found.get('root') == _sizes(case))
    return same and _still_there(case, found)


def waits(case_path) -> bool:
    """Whether a mesh is there to put back; from files, changing none."""
    found = read(case_path)
    return found is not None and _stands(Path(case_path), found)


def settle(case_path) -> dict | None:
    """The mesh to put back after a run that did not say how it ended.

    Call it with no run going on and nothing to clean up. The note stands
    only while the case has the mesh that run left: another one, imported or
    restored since, ends it.
    """
    case = Path(case_path)
    found = read(case)
    if found is None:
        return None
    if not _stands(case, found):
        drop(case)
        return None
    if found.pop('running', None):
        found['root'] = _sizes(case)
        _write(case, found)
    return found


def point_of(case_path, found: dict | None):
    """The recovery point *found* made of the mesh, for the first program."""
    from foammesh.core.mesh.recovery import MeshRecoveryService
    name = str((found or {}).get('recovery_id') or '')
    return MeshRecoveryService.point_for(case_path, name) if name else None


async def put_back(operations, session, command, found: dict) -> None:
    """Make *found* the case's mesh again. Raises, and leaves the note, when
    that cannot be done; the note goes last."""
    from . import stage_history

    case = Path(session.case_path)
    store = stage_history.task_store(session, 'snappy')
    if found.get('none'):
        # The step states stay: what this run did is said of its step, and
        # the earlier steps it made again are kept for the next run.
        async with operations._readers_quiet(session):
            await asyncio.to_thread(stage_history.take_mesh_away, case)
            await asyncio.to_thread(
                snapshots.put_back_active, case, found.get('active'),
                inputs_stay=True)
            await asyncio.to_thread(mesh_stage.abandon, case)
        drop(case)
        return
    async with operations._readers_quiet(session):
        if found.get('stage'):
            if _identity(case) != found.get('identity'):
                with snapshots.inputs_unchanged(case):
                    await asyncio.to_thread(
                        stage_history.put_stage_in_place, session, store,
                        {'stage': str(found['stage']),
                         'revision': str(found['revision'])})
        elif (_identity(case) != found.get('identity')
                or _record_of_mesh(case) != found.get('record')):
            await _put_copy_back(operations, session, command, found)
        (case / operations.MESH_BEHIND).unlink(missing_ok=True)
        await operations._discard_off_loop(case)
        (case / operations.PENDING_GATHER).unlink(missing_ok=True)
    if found.get('known'):
        await asyncio.to_thread(store.restore_documents, found.get('tasks'),
                                found.get('publications'))
    await asyncio.to_thread(stage_history.reopen_unchecked, session, store)
    _count_what_was_kept(operations, session, command, store)
    drop(case)
    if found.get('recovery_id'):
        # The mesh is in the case: its copy is no "previous mesh".
        from foammesh.core.mesh.recovery import MeshRecoveryService
        await asyncio.to_thread(
            MeshRecoveryService().discard, point_of(case, found))


async def _put_copy_back(operations, session, command, found: dict) -> None:
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.core.mesh.recovery import MeshRecoveryService

    case = Path(session.case_path)
    service = MeshRecoveryService()
    point = service.point_for(case, str(found.get('recovery_id') or ''))
    if point is None:
        raise OSError('the copy of the mesh is gone')
    async with mesh_replacement(case):
        await asyncio.to_thread(service.mark_available, point)
        with snapshots.inputs_unchanged(case):
            outcome = await asyncio.to_thread(
                service.restore_previous, case, point.recovery_id)
    try:
        await operations._follow_restored_mesh(
            session, command, outcome.point, None)
    except (LookupError, RuntimeError, OSError, ValueError):
        logger.warning('the records of the mesh were not put back',
                       exc_info=True)
    if 'unmade' in found:
        path = case / mesh_stage.NOTE
        if found['unmade'] is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(found['unmade'], encoding='utf-8')


def _count_what_was_kept(operations, session, command, store) -> None:
    """The stages the stopped run kept are done: a resume starts after them.

    With unchanged settings the step states of the finished mesh say so. With
    others the mesh is of older settings, and stays marked so: its last step
    is not recorded, though the run kept that one too.
    """
    case = Path(session.case_path)
    valid, _later = operations._stage_validity(session, command, 'layers')
    if valid is None:
        return
    last = ((mesh_stage.read(case) or {}).get('steps') or [''])[-1]
    old = last in snapshots.STAGE_TASKS and last not in valid
    kept = (operations._read_pipeline_resume(case) or {}).get('kept') or ()
    for stage in (str(item.get('stage')) for item in kept
                  if isinstance(item, dict)):
        if stage in valid:
            continue
        if stage == last or stage not in snapshots.STAGE_TASKS:
            break
        operations._record_stage_run_success(
            session, command, snapshots.STAGE_TASKS[stage],
            from_snapshot=True)
    if old:
        store.mark_out_of_date(snapshots.STAGE_TASKS[last])


class RunOver:
    """A run that may end without a mesh, and the finished mesh it is over."""

    def __init__(self, operations, session, command):
        from foammesh.core.jobs import unlock_transaction

        self._run = operations, session, command
        self._found = None
        self._seen = None
        self._step = False
        self._accepted = False
        self._mark = 0
        unlock_transaction.hold_undo(session.case_path)         # DP-8596

    def _facts(self):
        operations, session, command = self._run
        history = getattr(session.state, 'history', None)
        self._mark = history.mark() if history is not None else 0
        return (operations._step_documents(session, command),
                mesh_stage.missing_steps(session.case_path, session.state.db))

    async def looks(self) -> None:
        """For a run of one step, which may leave the mesh where it is."""
        case = Path(self._run[1].case_path)
        self._step = True
        if not has_mesh(case):                                  # DP-8596
            await self.begins()
            return
        documents, missing = self._facts()
        if documents and _identity(case) and await asyncio.to_thread(
                _finished, case, missing):
            self._seen = _identity(case), documents

    async def begins(self) -> None:
        """The run is about to change the mesh of the case."""
        from .errors import PreconditionFailedError

        if self._found:
            return
        case = self._run[1].case_path
        documents, missing = self._facts()
        if self._seen:
            documents = self._seen[1]
        try:
            self._found = await asyncio.to_thread(
                functools.partial(note, step=self._step), case, documents,
                missing)
        except ValueError:
            logger.warning('the mesh of the case cannot be read, so it is '
                           'not kept for the end of the run', exc_info=True)
        except OSError as error:
            raise PreconditionFailedError(
                'the run was not started: the finished mesh of the case '
                f'could not be kept aside for it: {error}',
                details={'error': 'mesh_not_kept'}) from error

    def point(self):
        return point_of(self._run[1].case_path, self._found)

    async def ended(self, result=None):
        """*result* of the run, ``None`` for one that raised. Answers with it,
        changed to what the case has now. Never raises."""
        if result is not None and result.status == 'accepted':
            self._accepted = True
            if self._found:
                await _run_finished(self._run[1].case_path)
            return result
        if self._found:
            return await self._go_back(result)
        if self._seen:
            await self._steps_back(result)
        return result

    async def close(self) -> None:
        """The run is over, whichever way. Never raises."""
        from foammesh.core.jobs import unlock_transaction

        session = self._run[1]
        if not self._accepted:
            session.mesh_at_run_start = None
        try:
            await asyncio.to_thread(functools.partial(
                unlock_transaction.release_undo, session.case_path,
                accepted=self._accepted))
        except (OSError, ValueError):
            logger.warning('the copy an unlock kept was not deleted',
                           exc_info=True)

    async def _steps_back(self, result) -> None:
        """The mesh never left its place: its steps are as they were."""
        from . import stage_history

        operations, session, command = self._run
        identity, documents = self._seen
        if (identity != _identity(session.case_path)
                or documents == operations._step_documents(session, command)):
            return
        try:
            store = stage_history.task_store(session, 'snappy')
            await asyncio.to_thread(store.restore_documents, *documents)
        except (LookupError, OSError, ValueError):
            logger.warning('the step states were not put back', exc_info=True)
            return
        if result is not None:
            result.payload['task_state'] = None
        stage_history.steps_changed(session, command.operation)

    async def _go_back(self, result):
        from dataclasses import replace
        from . import stage_history

        operations, session, command = self._run
        payload = result.payload if result is not None else {}
        try:
            await put_back(operations, session, command, self._found)
        except Exception as error:  # noqa: BLE001 - the run's end is reported
            logger.warning('the finished mesh was not put back', exc_info=True)
            try:
                await asyncio.to_thread(settle, session.case_path)
            except OSError:
                logger.debug('the note was not settled', exc_info=True)
            payload['earlier_mesh'] = WAITING
            payload['earlier_mesh_error'] = str(error)
            return result
        history = getattr(session.state, 'history', None)
        if history is not None:
            history.take_back_stages(self._mark, session.state._snapshot())
            stage_history.sync_pins(session)
        payload.pop('kept_mesh_pending', None)
        if self._found.get('none'):
            payload['earlier_mesh'] = NONE
            announce(session, command, removed=True)
            return (replace(result, invalidated_outputs=())
                    if result is not None else None)
        payload['earlier_mesh'] = KEPT
        if 'resume' in payload:
            payload['resume'] = operations._pipeline_resume_point(
                session, command)
        if 'task_state' in payload:
            payload['task_state'] = None
        announce(session, command)
        return (replace(result, invalidated_outputs=())
                if result is not None else None)


def announce(session, command, *, removed: bool = False) -> None:
    from foammesh.core.project import Event
    from . import stage_history

    operation = getattr(command, 'operation', '') or 'mesh.reconstruct'
    session.state.bus.publish(Event.ARTIFACT_MESH_CHANGED, operation=operation,
                              **({'removed': True} if removed else {}))
    stage_history.steps_changed(session, operation)


async def _run_finished(case_path) -> None:
    """The run made its mesh: the one before it is where it always was, a kept
    stage or the copy *Restore previous mesh* reads."""
    from foammesh.core.mesh.recovery import MeshRecoveryService
    found = read(case_path)
    drop(case_path)
    if found and found.get('recovery_id'):
        try:
            await asyncio.to_thread(MeshRecoveryService().prune, case_path)
        except OSError:
            logger.warning('old recovery points could not be pruned',
                           exc_info=True)
