"""The results a case holds follow its mesher (DP-7874).

Change mesher…, Undo, Redo and an opened case all end with a mesher in the
settings; the mesh, the quality results, the runs and the steps shown are then
the ones that mesher made: :mod:`foammesh.core.engine.mesh_of_mesher`.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from foammesh.core.project import Event

logger = logging.getLogger(__name__)

#: The commands that can end with another mesher than they began with.
CHANGES_MESHER = frozenset({
    'mesh.engine.select', 'mesh.target_solver.set', 'history.undo',
    'history.redo', 'history.revert_change_set'})


@dataclass(frozen=True)
class Moment:
    """What the case was set to before a command."""
    engine_id: str
    settings: dict | None = None
    geometry: str = ''


def before(session, command=None) -> Moment | None:
    """The mesher and the settings before *command*; None when it cannot
    change the mesher."""
    if (command is not None and command.operation not in CHANGES_MESHER
            ) or session.read_only:
        return None
    return Moment(_engine(session),
                  session.state.db.snapshot(), _geometry(session))


async def follow(session, moment: Moment | None, operation: str) -> bool:
    """After the command: whether the results in the case changed."""
    if not _changed(session, moment):
        return False
    found = await asyncio.to_thread(_follow, session, moment)
    return _tell(session, found, operation)


def follow_now(session, moment: Moment | None, operation: str) -> bool:
    """:func:`follow`, for a caller that cannot wait."""
    return _changed(session, moment) and _tell(
        session, _follow(session, moment), operation)


def opened(session) -> None:
    """The mesher of an opened case may not be the one whose results it
    holds: the change was not saved, or the program ended during it."""
    if session.read_only:
        return
    steps_of_the_mesh(session)
    from foammesh.core.engine.mesh_of_mesher import ROOT
    if not (Path(session.case_path) / ROOT).is_dir():
        return
    try:
        _tell(session, _follow(session, Moment('')), 'case.open')
    except Exception:  # noqa: BLE001 - never keep a case from opening
        logger.warning('the results of the mesher were not brought back',
                       exc_info=True)


def steps_of_the_mesh(session) -> None:
    """DP-9525. A case closed without saving has the settings of its last
    save again and still the mesh made since: the steps set otherwise than for
    that mesh are out of date. Asked as the case opens, and once more when the
    work of a stopped session is refused; until then it may come back."""
    records = getattr(session.state.db, 'savedRecords', None)
    autosave = getattr(session, 'autosave', None)
    if records is None or not records.other_mesh or (
            autosave is not None and autosave.pending_recovery() is not None):
        return
    records.other_mesh = False
    try:
        documents = _made_with(session)
        if documents:
            _stale_steps(session, {
                'settings': documents.get('settings'),
                'geometry': documents.get('geometry') or ''})
    except Exception:  # noqa: BLE001 - never keep a case from opening
        logger.warning('the steps were not compared with the mesh',
                       exc_info=True)


def _made_with(session) -> dict | None:
    """The settings and the geometry kept with the mesh of the case."""
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.gmsh.manifest import run_of_case_mesh
    from foammesh.core.jobs import stage_snapshots

    from .domain_operations import DomainOperations
    from .stage_history import read_documents
    case = session.case_path
    engine_id = _engine(session)
    if _is_engine(engine_id) and getattr(
            ENGINE_REGISTRY.get(engine_id), 'keeps_whole_runs', False):
        run = run_of_case_mesh(case)
        return run and DomainOperations._steps_of_gmsh_run(run[0])
    kept = stage_snapshots.live_kept_stage(case)
    return kept and read_documents(case, *kept)


def _engine(session) -> str:
    # Read here: the engines import this package while they load.
    from foammesh.core.engine.registry import configured_engine_id
    return configured_engine_id(session.state.db)


def _is_engine(engine_id: str) -> bool:
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    return engine_id in ENGINE_REGISTRY.ids()


def _changed(session, moment) -> bool:
    if moment is None:
        return False
    now = _engine(session)
    return now != moment.engine_id and _is_engine(now)


def _follow(session, moment: Moment) -> dict | None:
    from foammesh.core.engine import mesh_of_mesher
    engine_id = _engine(session)
    if not _is_engine(engine_id):
        return None
    return mesh_of_mesher.follow(
        session.case_path, engine_id,
        before=moment.engine_id if _is_engine(moment.engine_id) else '',
        settings=moment.settings, geometry=moment.geometry)


def _tell(session, found: dict | None, operation: str) -> bool:
    if not found or not found['moved']:
        return False
    _stale_steps(session, found)
    session.state.bus.publish(
        Event.ARTIFACT_MESH_CHANGED, operation=operation,
        removed=not _has_mesh(session.case_path))
    session.state.bus.publish(
        Event.ARTIFACT_QUALITY_CHANGED, operation=operation, job_id=None,
        artifacts=[], quality=None)
    return True


def _has_mesh(case_path) -> bool:
    from foammesh.core.run_result import ACCEPTED, case_results
    return ((Path(case_path) / 'constant' / 'polyMesh').is_dir()
            or any(handle.verdict == ACCEPTED
                   for handle in case_results(case_path)))


def _stale_steps(session, found: dict) -> None:
    """Mark out of date the steps set otherwise than for the mesh that came
    back: its settings could be edited while the other mesher was chosen."""
    if not found['settings']:
        return
    import yaml

    from .domain_operations import DomainOperations
    from .facade import stale_steps_moved_past
    db = session.state.db
    try:
        then = db.validateData(yaml.load(
            found['settings'], Loader=getattr(yaml, 'CFullLoader',
                                              yaml.FullLoader)),
            fillWithDefault=True)
    except Exception:  # noqa: BLE001 - nothing to compare with
        logger.info('the settings of the mesh are not known', exc_info=True)
        return
    # The mesher and the target are what was changed, not what it was set to.
    now = db.data()
    for key in ('engine', 'targetSolver'):
        if key in then.get('mesh', {}):
            then['mesh'][key] = now['mesh'][key]
    # Nor the region a snappyHexMesh run added itself: nobody set it, and it
    # made every step of the Gmsh mesh out of date.
    if not then.get('region') and DomainOperations()._own_default_region(
            session, db.getElements('region')) is not None:
        then['region'] = now['region']
    stale_steps_moved_past(session, then,
                           geometry=bool(found['geometry'])
                           and found['geometry'] != _geometry(session))


def _geometry(session) -> str:
    from foammesh.core.geometry.store import GeometryArtifactStore
    try:
        return GeometryArtifactStore(session.case_path).geometry_fingerprint()
    except Exception:  # noqa: BLE001 - no geometry, or none that reads
        return ''


__all__ = ['CHANGES_MESHER', 'Moment', 'before', 'follow', 'follow_now',
           'opened']
