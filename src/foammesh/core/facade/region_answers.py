"""Where the region points are, of a large geometry (DP-8091).

To say in which space a region point is, or whether a point is inside the
surfaces, the whole geometry is read and measured. MEASURED with a surface of
a million triangles: the Regions page held the window for 49 s in one piece,
reading the same file again for every question. Such answers are worked out
in a process of their own (VTK keeps every thread of its process waiting, see
``core.geometry.large_import``), once for each revision of the case, and kept
with the session.

A geometry that is not large, and one whose process could not be started or
died, is answered in this process, as before.

DP-8152. The questions a run asks before it starts (:func:`launch`) are gone
through in such a process as well, as one piece, and the run waits for them.
What they change, the case's own process changes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path

from .errors import PreconditionFailedError, ValidationFailedError
from .results import OperationResult

logger = logging.getLogger(__name__)

OPERATION = 'geometry.region_answers'
#: About 15,000 triangles of a stored surface: below it the page is told in
#: under a tenth of a second a question.
LARGE_BYTES = 4 << 20

SEEDS, SUGGEST, CHECK, WALLS = 'seeds', 'suggest', 'check', 'walls'
BODIES = 'bodies'
LAUNCH = 'launch'
#: These are asked by their name; a check is asked by its point.
WHOLE = (SEEDS, SUGGEST, LAUNCH)
ANSWERED = {'geometry.fluid_regions.seeds': SEEDS,
            'geometry.fluid_seed.suggest': SUGGEST,
            'geometry.fluid_seed.check': CHECK}


# -- in the window ----------------------------------------------------------- #

def _stamp(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _large(store):
    """The stored surfaces and what they are now; None when not large, or
    when they cannot be told, which the questions themselves say."""
    try:
        staged = [(str(entry.get('geometry_id')), str(entry.get('artifact')),
                   _stamp(Path(str(entry.get('artifact')))))
                  for entry in store.entries()]
    except (AttributeError, OSError, ValueError):
        return None
    if (any(stamp is None for *_names, stamp in staged)
            or sum(stamp[0] for *_names, stamp in staged) < LARGE_BYTES):
        return None
    return staged


def _basis(session):
    """What every answer depends on; None when the geometry is not large."""
    from foammesh.core.geometry import GeometryArtifactStore

    staged = _large(GeometryArtifactStore(session.case_path))
    if staged is None:
        return None
    return (session.authored_revision, staged,
            _stamp(Path(session.case_path) / 'system' / 'blockMeshDict'))


def _labelled(session) -> tuple:
    """Which labelled domains there are to read, beside the case and, of a
    case open read-only, in this process."""
    from foammesh.core.mesh import fluid_regions, fluid_spaces

    beside = sorted((path.name, _stamp(path)) for path in
                    fluid_regions.cache_dir(session.case_path).glob(
                        'fluid_spaces-*.npz'))
    here = (sorted(fluid_spaces._memory) if session.read_only else [])
    return beside, here


def _key(session, name, basis):
    if name != SEEDS:
        return basis
    from . import region_places

    # The notes of where the points were put and by whom (DP-8141), without
    # what was read of them.
    notes = {point: [note.get(part) for part in region_places.SAID]
             for point, note in region_places._heard(session).items()}
    return basis, _labelled(session), json.dumps(notes, sort_keys=True)


def _kept(session) -> dict:
    kept = getattr(session, '_region_answers', None)
    if kept is None:
        kept = session._region_answers = {}
    return kept


def _regions(session) -> dict:
    try:
        return dict(session.state.db.getElements('region') or {})
    except Exception:  # noqa: BLE001 - a case without the section
        return {}


def _name(command):
    """What *command* asks; None when it asks for nothing that is kept."""
    name = ANSWERED.get(command.operation)
    if name != CHECK:
        return name
    try:
        point = tuple(float(value) for value in command.parameters['point'])
    except (KeyError, TypeError, ValueError):
        return None                                 # the handler refuses it
    return point if len(point) == 3 else None


def _found(session, name, basis):
    kept = _kept(session)
    if kept.get('here') == basis:
        return None, True
    key, payload = kept.get(name) or (None, None)
    if key is None or key != _key(session, name, basis):
        return None, False
    return payload, True


def ready(session, name=SEEDS) -> bool:
    """Whether *name* is answered now without a wait worth the name."""
    basis = _basis(session)
    if basis is None or (name == SEEDS and not _regions(session)):
        return True
    return _found(session, name, basis)[1]


def _result(session, command, payload) -> OperationResult:
    payload = json.loads(json.dumps(payload))       # nobody changes the kept
    if 'refused' in payload:
        raise ValidationFailedError(payload['refused'])
    return OperationResult('accepted', command.operation, session.revisions,
                           payload=payload)


def kept(session, command) -> OperationResult | None:
    """The answer to *command* if it is known already."""
    name = _name(command)
    basis = _basis(session) if name is not None else None
    if basis is None:
        return None
    payload, _known = _found(session, name, basis)
    return None if payload is None else _result(session, command, payload)


async def answer(session, command) -> OperationResult | None:
    """The true answer to *command*, waited for with the window free; None
    when the handler is to give it, in this process."""
    name = _name(command)
    if name is None or (name == SEEDS and not _regions(session)):
        return None
    lock = getattr(session, '_region_answers_lock', None)
    if lock is None:
        lock = session._region_answers_lock = asyncio.Lock()
    async with lock:
        while (basis := _basis(session)) is not None:
            payload, known = _found(session, name, basis)
            if known:
                return (None if payload is None
                        else _result(session, command, payload))
            await _work_out(session, name, basis)
    return None


async def _asked(session, name, group, ended=lambda: False, **more):
    """What a process of its own says to *name*; None when the rows it was
    asked about have changed meanwhile. *ended*: whether nobody waits."""
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker
    from foammesh.support import temp_folders

    revision = session.authored_revision
    args = _args(session, name)
    args['parameters'].update(more)
    left = []
    fields = _unsaved_fields(session)

    def stopped() -> bool:
        return bool(left) or session.authored_revision != revision or ended()

    def work():
        folder = temp_folders.make('regions') if fields else None
        try:
            for index, field in enumerate(fields):
                field.save(folder / f'{index}.npz')
            args['parameters']['fields'] = str(folder) if folder else None
            with surface_work.at_work(session.case_path, stopped):
                return local_worker.run_worker_sync(
                    OPERATION, args, group=f'{group}:{session.case_path}',
                    cancelled=surface_work.asked())
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)

    try:
        outcome = await asyncio.to_thread(work)
    except surface_work.SurfaceWorkStopped:
        outcome = None
    except BaseException:
        left.append(True)
        raise
    if (session.authored_revision != revision and not session.is_closed
            or ended()):
        return None
    if outcome is None or outcome.status == local_worker.CANCELLED:
        raise PreconditionFailedError(
            'the case was closed before it was done')
    return outcome


async def _work_out(session, name, basis) -> None:
    """Keep the answer to *name*. One of rows that have changed meanwhile is
    ended and dropped, and the caller asks again."""
    key = _key(session, name, basis)
    outcome = await _asked(session, name, 'regions')
    if outcome is None:
        return
    kept = _kept(session)
    if not outcome.ok:
        logger.warning('the region points are judged in the window: %s',
                       outcome.message)
        kept['here'] = basis
        return
    for old in [old for old, value in kept.items() if old != 'here'
                and (value[0][0] if old == SEEDS else value[0]) != basis]:
        del kept[old]
    if name in (SEEDS, SUGGEST):
        kept[name] = (key, outcome.payload[name])
    for point, payload in outcome.payload['checks']:
        kept[tuple(point)] = (basis, payload)


async def launch(session, operations, *, allow_region_clash=False):
    """The warnings of ``_snappy_seed_gate`` for a run of a large geometry,
    waited for with the window free, or its refusal raised; None when it is
    to go through its questions in this process (DP-8152).

    A Cancel of the run ends the wait. A run that somebody changes a setting
    under is asked about again, as it is then.
    """
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.jobs import pipeline_cancel
    from foammesh.core.mesh import spaces_left_out
    from foammesh.core.quality import retained_regions

    from . import errors, region_places

    store = GeometryArtifactStore(session.case_path)
    run = pipeline_cancel.current(session.case_path)
    outcome = None
    while outcome is None:
        if _large(store) is None:
            return None
        outcome = await _asked(
            session, LAUNCH, 'launch',
            ended=lambda: run is not None and run.cancelled,
            allow_region_clash=bool(allow_region_clash))
        if run is not None:
            run.check()
    if not outcome.ok:
        logger.warning('the questions of the run are gone through in the '
                       'window: %s', outcome.message)
        return None
    told = outcome.payload[LAUNCH]
    for key, point in told['placed']:
        operations._place_default_region(session, key, point)
    if told['notes'] is not None:
        region_places._notes(session).update(told['notes'])
        region_places._keep(session)
    if 'estimate' in told:
        retained_regions.write_estimate(session.case_path, told['estimate'])
    if 'left_out' in told:
        spaces_left_out.keep(session.case_path, told['left_out'])
    if 'refused' in told:
        kind, message, details = told['refused']
        raise getattr(errors, kind, PreconditionFailedError)(
            message, details=details)
    return told['warnings']


def extent(store) -> list | None:
    """The extent of a large geometry, as noted when its files were stored:
    reading them again for it held the window for 4.3 s (DP-8152)."""
    if _large(store) is None:
        return None
    boxes = [entry.get('bbox') for entry in store.entries()]
    if not all(boxes):
        return None
    return [(max if end % 2 else min)(float(box[end]) for box in boxes)
            for end in range(6)]


def shared_walls(store, bodies) -> list[str]:
    """The names of the walls the bodies of *store* share, for a thread of
    the window to wait for (DP-2636)."""
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker

    if _large(store) is not None:
        with surface_work.at_work(store.case_path):
            outcome = local_worker.run_worker_sync(
                OPERATION, {'case_path': str(store.case_path), 'parameters': {
                    'ask': WALLS, 'bodies': bodies}},
                group=f'walls:{store.case_path}',
                cancelled=surface_work.asked())
            surface_work.check()
        if outcome.ok:
            return outcome.payload[WALLS]
        logger.warning('the shared walls are looked for in the window: %s',
                       outcome.message)
    return _walls(store, bodies)


def shared_surfaces(store) -> dict:
    """``{patch uuid: name}`` of the surfaces that lie on a wall another
    surface lies on too: the faces of the list that a shared wall is made of
    (DP-9282). Empty for a large geometry, which is not read in the window."""
    import numpy as np

    from foammesh.core.geometry.patches.manifest import rows
    from foammesh.core.quality.left_out import _Shells

    if _large(store) is not None:
        return {}
    entries = [entry for entry in store.entries()
               if not entry.get('interface_of')]
    shells = _Shells(entries, store._polydata)
    if not shells.size:
        return {}
    corners = np.round(shells.corners / (1e-6 * shells.size)).astype(np.int64)
    ids = np.unique(corners.reshape(-1, 3), axis=0, return_inverse=True)[1]
    triangles = np.sort(ids.reshape(-1, 3), axis=1)
    _, where, count = np.unique(
        triangles, axis=0, return_inverse=True, return_counts=True)
    shared = count[where.reshape(-1)] > 1
    names = {str(row.get('patch_uuid')): str(row.get('name'))
             for row in rows(entries) if row.get('patch_uuid')}
    found = {uuid: names[uuid] for uuid, held in shells.of_patch.items()
             if uuid in names and shared[held].any()}
    start = 0
    for entry in entries:           # a file with no named surfaces is one
        polydata = store._polydata(entry)
        cells = 0 if polydata is None else polydata.GetNumberOfCells()
        held = slice(start, start + cells)
        start += cells
        if (not any(str(one) in names for one, at in shells.of_patch.items()
                    if len(at) and held.start <= at[0] < held.stop)
                and shared[held].any()):
            found[str(entry.get('geometry_id'))] = str(entry.get('name'))
    return found


def uncoupled_surfaces(geometry, surfaces: dict) -> dict:
    """*surfaces* of :func:`shared_surfaces` without those given a role that
    already says what the flow does there (DP-9093)."""
    roled = {str(row.get('patchUuid')) for row in (geometry or {}).values()
             if hasattr(row, 'get') and str(getattr(
                 row.get('surfaceRole'), 'value', row.get('surfaceRole'))
                 or '') not in ('', 'externalBoundary')}
    return {uuid: name for uuid, name in surfaces.items() if uuid not in roled}


def bodies_round(case_path, staged, points) -> dict | None:
    """`region_places.tell` of the files *staged*, for a thread of the window
    to wait for; None when that thread is to find it."""
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker

    from . import region_places

    stamps = [_stamp(Path(file)) for file in region_places.files_of(staged)]
    if None in stamps or sum(stamp[0] for stamp in stamps) < LARGE_BYTES:
        return None
    with surface_work.at_work(case_path):
        outcome = local_worker.run_worker_sync(
            OPERATION, {'case_path': str(case_path), 'parameters': {
                'ask': BODIES, 'staged': staged,
                'points': [list(point) for point in points]}},
            group=f'bodies:{case_path}', cancelled=surface_work.asked())
        surface_work.check()
    if outcome.ok:
        return outcome.payload[BODIES]
    logger.warning('the bodies round the points are looked for in the '
                   'window: %s', outcome.message)
    return None


def _walls(store, bodies) -> list[str]:
    found = store.split_interfaces(None, preview=True, bodies=bodies)
    return [str(item.get('name')) for item in found.get('interfaces') or ()]


def _args(session, name) -> dict:
    from . import region_places
    from .domain_operations import DomainOperations

    placed = set()
    for region in _regions(session).values():
        try:
            placed.add(DomainOperations._default_region_reason(
                [float(value) for value in region.vector('point')]))
        except Exception:  # noqa: BLE001 - an unreadable point is not placed
            continue
    return {
        'case_path': str(session.case_path), 'case_id': str(session.case_id),
        'db_yaml': session.state.db.toYaml(fast=True),
        'parameters': {
            'ask': name if name in WHOLE else CHECK,
            'points': [] if name in WHOLE else [list(name)],
            'read_only': bool(session.read_only),
            'reasons': sorted(placed & {
                tx.reason for tx in session.state.log.all()}),
            'notes': json.loads(json.dumps(
                region_places._heard(session)))}}


def _unsaved_fields(session) -> list:
    """The labelled domains of a case open read-only: not beside it."""
    from foammesh.core.mesh import fluid_spaces

    return list(fluid_spaces._memory.values()) if session.read_only else []


# -- in the worker process --------------------------------------------------- #

def run(args: dict) -> dict:
    """The handlers themselves, in the worker process, on one reading."""
    from types import SimpleNamespace

    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.mesh import fluid_spaces
    from foammesh.workers.mesh_worker import _session

    from .commands import Command
    from .domain_operations import DomainOperations
    from .errors import FacadeError

    global LARGE_BYTES
    LARGE_BYTES = float('inf')          # nothing is asked of a third process
    asked = args['parameters']
    if asked['ask'] == WALLS:
        return {WALLS: _walls(GeometryArtifactStore(args['case_path']),
                              asked['bodies'])}
    if asked['ask'] == BODIES:
        from . import region_places

        return {BODIES: region_places.tell(asked['staged'], asked['points'])}
    session = _session(args)
    session.read_only = asked['read_only']
    session._region_places = asked['notes']
    reasons = list(asked['reasons'])
    session.state.log = SimpleNamespace(all=lambda: [
        SimpleNamespace(reason=reason) for reason in reasons])
    for path in sorted(Path(asked['fields']).glob('*.npz')) \
            if asked.get('fields') else ():
        field = fluid_spaces.FluidSpaces.load(path)
        if field is not None:
            fluid_spaces._remember(field)

    read, surfaces = GeometryArtifactStore._polydata, {}

    def once(entry):
        path = str(entry['artifact'])
        if path not in surfaces:
            surfaces[path] = read(entry)
        return surfaces[path]

    GeometryArtifactStore._polydata = staticmethod(once)
    operations = DomainOperations()
    together = []

    def assembled(_session):
        if not together:
            together.append(DomainOperations._assembled_surface(session))
        return together[0]

    operations._assembled_surface = assembled

    if asked['ask'] == LAUNCH:
        def commit(data, *, reason, **_more):
            session.state.db.commit(data)
            reasons.append(reason)

        session.state.checkout = session.state.db.checkout
        session.state.commit = commit
        return {LAUNCH: _gone_through(
            operations, session, asked['allow_region_clash'])}

    def told(operation, handler, **parameters):
        try:
            return handler(session, Command(
                operation=operation, case_id=session.case_id,
                parameters=parameters)).payload
        except FacadeError as error:
            return {'refused': str(error)}

    answers, points = {}, [tuple(point) for point in asked['points']]
    if asked['ask'] == SUGGEST:
        answers[SUGGEST] = told('geometry.fluid_seed.suggest',
                                operations._geometry_fluid_seed_suggest)
    if asked['ask'] == SEEDS:
        answers[SEEDS] = told('geometry.fluid_regions.seeds',
                              operations._geometry_fluid_regions_seeds)
        # The page asks this next of a point in no space it can name.
        rows = answers[SEEDS].get('regions') or {}
        for key, region in _regions(session).items():
            if (rows.get(str(key)) or {}).get('space') is None:
                try:
                    points.append(tuple(
                        float(value) for value in region.vector('point')))
                except Exception:  # noqa: BLE001 - no point to check
                    continue
    answers['checks'] = [
        [list(point), told('geometry.fluid_seed.check',
                           operations._geometry_fluid_seed_check,
                           point=list(point))]
        for point in dict.fromkeys(points)]
    return answers


def _gone_through(operations, session, allow_region_clash) -> dict:
    """The questions of a run, and what the case's own process is to change
    in the case for them."""
    from foammesh.core.mesh import spaces_left_out
    from foammesh.core.quality import retained_regions

    from . import region_places
    from .errors import FacadeError

    told = {'placed': []}
    place = operations._place_default_region

    def placed(session, key, point):
        place(session, key, point)
        told['placed'].append([key, [float(value) for value in point]])

    operations._place_default_region = placed
    retained_regions.write_estimate = (
        lambda _path, estimate: told.update(estimate=estimate))
    spaces_left_out.keep = lambda _path, rows: told.update(left_out=rows)
    session._region_places_new = False
    try:
        told['warnings'] = asyncio.run(operations._snappy_seed_gate(
            session, allow_region_clash=allow_region_clash))
    except FacadeError as error:
        told['refused'] = [type(error).__name__, str(error), error.details]
    told['notes'] = (region_places._notes(session)
                     if session._region_places_new else None)
    return told
