"""A check counts for the mesh it was made on, and for no other (DP-8021).

MEASURED: a snappy mesh was checked (Good), scaled by 20 along X, and
exported: Quality stayed done, Export stayed open, no check ran again, and the
mesh written was Poor (non-orthogonality 86 deg, 2 failed checks). Only the
line below the picture said that the check was of a different mesh.

The report on disk names the mesh it was made on, and the program compares it
with the mesh in the case each time it shows the verdict
(:meth:`MeshCheckService.load_report`). The step states follow the same
answer: after a command that left another mesh in the case, or that put older
step states back, a check of another mesh is taken back with what was judged
through it, as after a new run (:meth:`EngineTaskStateStore.stale_checks_below`).
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import NamedTuple

logger = logging.getLogger(__name__)

#: The commands that put step states back, with or without a mesh.
_PUTS_STATES_BACK = frozenset({
    'history.undo', 'history.redo', 'history.revert_change_set',
    'mesh.restore', 'mesh.workflow.undo_unlock'})

#: What an export says of a mesh changed since its check.
CHANGED_SINCE_CHECK = (
    'The mesh was changed after it was last checked, so that check does not '
    'count for it. Check the mesh again on the Quality step')


class Moment(NamedTuple):
    """The case before a command."""
    mesh: str | None


def before(session) -> Moment | None:
    """Which mesh the case holds; None when nothing can change here."""
    if session.case_path is None or session.read_only:
        return None
    from foammesh.core.workflow.task_state_store import mesh_identity
    return Moment(mesh_identity(session.case_path))


async def follow(session, domain, moment: Moment | None,
                 operation: str) -> list:
    """After the command: the steps whose check was of another mesh."""
    if not _changed(session, moment, operation):
        return []
    found = await asyncio.to_thread(_read, session, domain)
    return _take_back(session, domain, found, operation)


def follow_now(session, domain, moment: Moment | None, operation: str) -> list:
    """:func:`follow`, for a caller that cannot wait."""
    if not _changed(session, moment, operation):
        return []
    return _take_back(session, domain, _read(session, domain), operation)


def changed_while_closed(session, domain) -> bool:
    """Whether the mesh of an opened case is not, by its files' sizes and
    times, the one its check was recorded on. Reads no mesh."""
    if session.read_only:
        return False
    try:
        found = _steps(session)
        if found is None:
            return False
        store, check, _made_by = found
        if check not in store.settled_tasks(skipped=False):
            return False
        from foammesh.core.workflow.task_state_store import mesh_identity
        record = store.publications()['publications'].get(check) or {}
        kept = record.get('mesh_revision')
        return bool(kept) and kept != mesh_identity(session.case_path)
    except Exception:  # noqa: BLE001 - never keep a case from opening
        logger.warning('the check of the opened mesh was not looked at',
                       exc_info=True)
        return False


def export_note(session, domain) -> str:
    """What an export says when the last check is of another mesh or did not
    end well, or ''."""
    from foammesh.core.quality.level import level_of_result
    from foammesh.core.workflow.task_state_store import mesh_identity
    try:
        if mesh_identity(session.case_path) is None:
            return ''               # DP-7997: a mesh in its own file only
        report = domain._current_quality_report(session)
    except Exception:  # noqa: BLE001 - a note never costs the export
        logger.debug('the check of the exported mesh was not read',
                     exc_info=True)
        return ''
    if _names_another_mesh(report):
        return CHANGED_SINCE_CHECK
    if report is not None and getattr(report.result, 'stopped', ''):
        # DP-8911. Exported all the same, but never without a word.
        return level_of_result(report.result.to_dict())['levelLine']
    return ''


def _changed(session, moment, operation) -> bool:
    if moment is None:
        return False
    if operation in _PUTS_STATES_BACK:
        return True
    from foammesh.core.workflow.task_state_store import mesh_identity
    return mesh_identity(session.case_path) != moment.mesh


def _steps(session):
    """``(store, the check, the step that made the mesh)`` of the mesher in
    the settings, or None when it has no steps yet."""
    from foammesh.core.engine.base import qa_task_id
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore

    engine_id = configured_engine_id(session.state.db)
    if engine_id not in ENGINE_REGISTRY.ids():
        return None
    store = EngineTaskStateStore(
        session.case_path, ENGINE_REGISTRY.get(engine_id).workflow_descriptor())
    if not store.path.is_file():
        return None
    check = qa_task_id(engine_id)
    return store, check, store.descriptor.task(check).depends_on[0]


def _read(session, domain) -> tuple | None:
    """What to take back, and the mesh in the case now. Hashes the mesh."""
    try:
        if domain._gather_pending(Path(session.case_path)):
            return None             # the case's mesh is still in pieces
        domain._read_mesh_digest(session.case_path)
        found = _steps(session)
        if found is None:
            return None
        store, check, made_by = found
        return store, check, made_by, _of_another_mesh(
            session, domain, store, check)
    except Exception:  # noqa: BLE001 - the command itself has worked
        logger.warning('whether the check is of the mesh in the case could '
                       'not be read', exc_info=True)
        return None


def _names_another_mesh(report) -> bool:
    """A report that names no mesh cannot say that it is of another one."""
    return (report is not None and report.stale
            and report.mesh_fingerprint not in ('', 'unavailable'))


def _of_another_mesh(session, domain, store, check: str) -> bool:
    settled = store.settled_tasks(skipped=False)
    if check in settled:
        return _names_another_mesh(domain._current_quality_report(session))
    live = _digest(session.case_path)
    for task_id in ('common.fidelity', 'common.resolution'):
        if task_id not in settled or not live:
            continue
        named = (domain._current_report(session, task_id) or {}).get(
            'subject_mesh_fingerprint')
        if named and named != live:
            return True
    return False


def _take_back(session, domain, found, operation: str) -> list:
    if found is None:
        return []
    store, check, made_by, other = found
    try:
        _name_the_mesh(session, domain)
        if not other:
            return []
        staled = domain._stale_checks_for_rerun(
            session, store, (made_by,), not_run=(check,))
    except (OSError, ValueError, LookupError):
        logger.warning('the check of another mesh was not taken back',
                       exc_info=True)
        return []
    if staled:
        from . import stage_history
        stage_history.steps_changed(session, operation)
    return staled


def _digest(case_path) -> str:
    from foammesh.core.case.model import fingerprint_poly_mesh
    try:
        return str(fingerprint_poly_mesh(
            Path(case_path) / 'constant' / 'polyMesh').digest)
    except (OSError, ValueError):
        return ''


def _name_the_mesh(session, domain) -> None:
    """The record of what the case holds names the mesh it holds now: the
    next checks are bound to it, and a summary of older ones reads stale."""
    marker = Path(session.case_path) / 'foammesh' / 'quality' / 'evidence.json'
    try:
        document = json.loads(marker.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return
    live = _digest(session.case_path)
    if (live and isinstance(document, dict)
            and document.get('subject_mesh_fingerprint') != live):
        document['subject_mesh_fingerprint'] = live
        domain._write_json_whole(marker, document)
