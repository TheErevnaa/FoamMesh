"""The preview of the size field of a large geometry (DP-8215).

What the Automatic sizing card and the Boundary layer page show of the field
is worked out from every triangle of the prepared surfaces. MEASURED with a
surface of a million triangles: each of the two held the window for 10 to
37 s, at every refresh. Of a large geometry it is worked out once, in a
thread, and kept with the session until something it was made of changes.
"""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from .errors import PreconditionFailedError, ValidationFailedError
from .results import OperationResult

OPERATION = 'sizing.field.preview'
#: Prepared surfaces smaller than this, together, are shown at once.
LARGE_BYTES = 2 << 20

WAITS = {'available': False, 'waits': True,
         'reason': 'The size field is being read.'}


def large(session) -> bool:
    """Whether what there is to show of the field takes seconds to read."""
    from foammesh.core.sizing import field_runner, service

    case_path = session.case_path
    if field_runner.saved_run(case_path) is None:
        return False
    try:
        _signature, size = service.prepared_surfaces(case_path)
    except service.StagingError:
        return False
    # One that Compute has not read yet is not read for the preview either.
    return size >= LARGE_BYTES and not service.unread(case_path)


def _key(session) -> tuple:
    """What the preview is made of, as it is now."""
    from foammesh.core.sizing import field_runner, service

    case = Path(session.case_path)
    field = field_runner.field_dir(case)
    staged = field_runner.staged_dir(case)
    paths = [field / 'field.json', field / field_runner.RUN_RECORD,
             staged / service.STAGED_MARKER, service.proposals_path(case),
             case / 'foammesh' / 'geometry' / 'prepared' / 'current.json',
             case / 'foammesh' / 'dictionaries' / 'stage-runs.json',
             *sorted((case / 'foammesh' / 'workflow').glob('*.json'))]
    stamps = []
    for path in paths:
        try:
            stat = path.stat()
            stamps.append((path.name, stat.st_size, stat.st_mtime_ns))
        except OSError:
            stamps.append((path.name, None, None))
    return session.authored_revision, tuple(stamps)


def kept(session) -> dict | None:
    """The preview if it is known already."""
    key, found = getattr(session, '_size_field_preview', None) or (None, None)
    if key is None or key != _key(session) or (
            found['available'] and not Path(found['overlay']).is_file()):
        return None
    return copy.deepcopy(found)


def _result(session, command, found) -> OperationResult:
    return OperationResult('accepted', command.operation, session.revisions,
                           payload=found)


async def answer(domain, session, command) -> OperationResult | None:
    """The preview of a large geometry, waited for with the window free;
    None when the handler is to give it. What was worked out of a case that
    changed meanwhile is dropped, and it is worked out as it is now."""
    from foammesh.core.engine.registry import configured_engine_id
    from foammesh.core.geometry.surface_work import (
        SurfaceWorkStopped, at_work)

    if command.operation != OPERATION:
        return None
    lock = getattr(session, '_size_field_preview_lock', None)
    if lock is None:
        lock = session._size_field_preview_lock = asyncio.Lock()
    async with lock:
        while not session.is_closed and large(session):
            found = kept(session)
            if found is not None:
                return _result(session, command, found)
            key, revision = _key(session), session.authored_revision
            data = session.state.checkout()
            engine = configured_engine_id(session.state.db)
            names = domain._sizing_patch_names(session)
            left = []

            def stopped() -> bool:
                return bool(left) or session.authored_revision != revision

            def work():
                with at_work(session.case_path, stopped):
                    return payload(data, session.case_path, engine, names)

            try:
                found = await asyncio.to_thread(work)
            except SurfaceWorkStopped as error:
                if session.is_closed or not stopped():
                    raise PreconditionFailedError(
                        'the case was closed before it was done') from error
                continue
            except BaseException:
                left.append(True)               # nobody waits for it now
                raise
            if not session.is_closed and _key(session) == key:
                session._size_field_preview = key, found
                return _result(session, command, copy.deepcopy(found))
        if session.is_closed:
            raise PreconditionFailedError(
                'the case was closed before it was done')
    return None


# -- what it is made of; in the window's thread or in another --------------- #

def loaded(db, case_path, aliases) -> tuple:
    """``(field, staged, bounds, settings)`` or a refusal."""
    from foammesh.core.sizing import field_runner, service
    from foammesh.core.sizing.field_model import SizeField, SizeFieldError

    try:
        field = SizeField.load(field_runner.field_dir(case_path))
    except SizeFieldError as error:
        flat = service.field_status(db, case_path).get('reason')
        raise PreconditionFailedError(flat or (                  # DP-8939
            'Compute the size field first: ' + str(error))) from error
    try:
        staged, _fingerprint, bounds = service.stage_case(case_path)
    except (service.StagingError, ValueError) as error:
        raise ValidationFailedError(str(error)) from error
    if service.staged_flat(case_path, staged, bounds):
        raise PreconditionFailedError(service.FLAT)
    settings = service.stored_inputs(db)
    settings.update(field.settings)
    service.count_held(db, case_path, field, staged, aliases)
    return field, staged, bounds, settings


def payload(db, case_path, engine: str, names) -> dict:
    """What the card shows, and the arrays the viewport overlay draws.

    *names* are the ``(aliases, categories)`` of the patches. The arrays are
    saved beside the field as ``preview.npz`` so the viewport reads them
    without the field in memory.
    """
    import numpy as np
    from foammesh.core.sizing import (
        field_runner, preview, service, staging)
    from foammesh.support.utils import replace_retrying

    aliases, categories = names
    with staging.kept_while_read():
        try:
            field, staged, bounds, settings = loaded(db, case_path, aliases)
        except PreconditionFailedError as error:
            return {'available': False, 'reason': str(error)}
        store = service.store_for(case_path)
        angle = float(settings.get('feature_angle') or 30.0)
        # DP-7715. The octree is a cube round the bodies; an outer domain is
        # not in its count.
        if engine in service.FIELD_ENGINES:
            meshed = service.of_the_typed_target(db, store, field)
            if meshed is not None:                              # DP-8792
                service.count_held(db, case_path, meshed, staged, aliases)
            cells = service.gmsh_cells(
                db, meshed or field, staged, bounds, store) or (
                    meshed and meshed.held)
        else:
            cells = service.snappy_cells(
                db, case_path, staged, bounds, angle, store, aliases,
                categories)
        found = preview.summary(
            field, staged, bounds, engine, cells=cells,
            base_cell=service.grid_cell(service.grid_extras(
                'snappy', db, case_path, bounds, field.hbulk, store)))
        thin = tuple(item['patch'] for item in found['thin'])
        arrays = preview.overlay_arrays(field, staged, angle, thin)
    folder = field_runner.sizing_dir(case_path)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'preview.npz'
    written = folder / 'preview.tmp.npz'
    np.savez(written, **arrays)
    replace_retrying(written, path)
    found.update({'available': True, 'overlay': str(path),
                  'features': int(len(arrays['features'])),
                  'thin_faces': int(arrays['thin'].sum())})
    return found
