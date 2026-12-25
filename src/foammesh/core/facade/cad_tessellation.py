"""Plan 54 T2/T3 on the local API: the CAD tessellation readout and the
one-press re-tessellation to match snappyHexMesh's finest surface cells.

Plain remote control of what the Geometry page shows and does:

``geometry.cad.tessellation_readout`` (read)
    Per CAD source: triangles, the deflection and whether it was typed or
    came from the part's size (T1), the largest facet error OCCT measured,
    the finest snappy cell on each surface, and the warning when the facets
    are coarser than that cell allows, with the deflection that would match.
``geometry.cad.retessellate``
    Re-facet CAD sources at a stated deflection, or -- with none stated --
    at the one the readout says would match. A new revision of the same
    geometry (the repair route's ``cad.retessellate``), so surface names
    and the patch map carry across. ``preview`` says what it would ask for
    and writes nothing.

Whether the readout applies is asked of the engine (``meshes_cad_facets``),
never decided from its name.
"""
from __future__ import annotations

import dataclasses

from .commands import Command
from .errors import (
    PreconditionFailedError, ValidationFailedError, was_cancelled)
from .operations import OperationDescriptor
from .policy import ImpactClass

READOUT_OPERATION = 'geometry.cad.tessellation_readout'
RETESSELLATE_OPERATION = 'geometry.cad.retessellate'
OVERRIDE_OPERATION = 'geometry.cad.tessellation_override'

OPERATIONS = (
    OperationDescriptor(
        READOUT_OPERATION,
        'CAD tessellation readout', 'case', ImpactClass.READ,
        summary='Per CAD source (STEP, IGES, BREP): triangles, the linear '
                'and angular deflection and whether the linear one was typed '
                'or derived from the part size, the largest facet error '
                '(chordal deviation OCCT measured), and per surface the '
                'finest snappyHexMesh cell (base cell / 2^maxLevel). A '
                'surface whose facet error is above a tenth of that cell is '
                'marked coarse, with a warning and the linear deflection '
                'that would match. applies is false on a mesher that reads '
                'the CAD itself.',
        parameters_schema={
            'type': 'object',
            'properties': {'geometry_id': {'type': 'string'}}}),
    OperationDescriptor(
        RETESSELLATE_OPERATION,
        'Re-tessellate CAD to match the finest surface cells', 'case',
        ImpactClass.MESH_MUTATION, recovery='artifact_backup',
        summary='Re-facet CAD sources as a new revision of each, keeping '
                'surface names. geometry_ids (default: every source the '
                'readout marks coarse); linear_deflection in metres '
                '(default: the deflection the readout says would match); '
                'angular_deflection_deg (default: as faceted). preview '
                'answers the deflection each would get and writes nothing. '
                'The answer carries the fresh readout.',
        parameters_schema={
            'type': 'object',
            'properties': {
                'geometry_ids': {'type': 'array',
                                 'items': {'type': 'string'}},
                'linear_deflection': {'type': 'number',
                                      'exclusiveMinimum': 0},
                'angular_deflection_deg': {'type': 'number',
                                           'exclusiveMinimum': 0,
                                           'exclusiveMaximum': 180},
                'preview': {'type': 'boolean'},
            }}),
    OperationDescriptor(
        OVERRIDE_OPERATION,
        'Per-body CAD deflection override', 'case',
        ImpactClass.MESH_MUTATION, recovery='artifact_backup',
        summary='Give one CAD body (geometry_id) its own linear '
                'deflection in metres and angular deflection in degrees '
                '(default: the angle it is faceted at now). It wins over the '
                'size-aware first deflection and the CAD tessellation panel, '
                'is kept on the geometry entry (tessellation_override), '
                'survives save, reopen and a re-import of the same file, and '
                'that body alone is re-faceted as a new revision with its '
                'surface names kept. clear drops it and re-facets the body '
                'at linear_deflection (default: from the part size). '
                'preview answers what it would do and writes nothing. '
                'Refused with tessellation_not_meshed on a mesher that reads '
                'the CAD itself. The answer carries the fresh readout.',
        parameters_schema={
            'type': 'object',
            'required': ['geometry_id'],
            'properties': {
                'geometry_id': {'type': 'string'},
                'linear_deflection': {'type': 'number',
                                      'exclusiveMinimum': 0},
                'angular_deflection_deg': {'type': 'number',
                                           'exclusiveMinimum': 0,
                                           'exclusiveMaximum': 180},
                'clear': {'type': 'boolean'},
                'preview': {'type': 'boolean'},
            }}),
)


def _union_bounds(entries):
    bounds = None
    for entry in entries:
        box = entry.get('bbox')
        if not box or len(box) != 6:
            continue
        try:
            box = [float(value) for value in box]
        except (TypeError, ValueError):
            continue
        if bounds is None:
            bounds = box
            continue
        for axis in range(3):
            bounds[2 * axis] = min(bounds[2 * axis], box[2 * axis])
            bounds[2 * axis + 1] = max(bounds[2 * axis + 1],
                                       box[2 * axis + 1])
    return tuple(bounds) if bounds is not None else None


def compute_readout(ops, session, geometry_id: str | None = None) -> dict:
    """The readout of the case's CAD sources (see the module docstring)."""
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, EngineNotRegisteredError,
    )
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.cad import tessellation_readout
    from foammesh.core.geometry.store import is_cad_entry

    entries = GeometryArtifactStore(session.case_path).entries()
    cad = [entry for entry in entries if is_cad_entry(entry)]
    if geometry_id:
        cad = [entry for entry in cad
               if str(entry.get('geometry_id')) == str(geometry_id)]
        if not cad:
            raise PreconditionFailedError(
                'no CAD source with that id', details={
                    'geometry_id': str(geometry_id)})
    try:
        engine = ENGINE_REGISTRY.get(ops._engine_id(session))
    except (EngineNotRegisteredError, LookupError):
        engine = None
    applies = bool(getattr(engine, 'meshes_cad_facets', False))
    base_cell = levels = None
    reason = base_reason = ''
    if not applies:
        reason = ('the mesher reads the CAD itself, so the facets are '
                  'not what it meshes' if engine is not None
                  else 'no mesher is chosen')
    else:
        db = session.state.db
        try:
            base_cell, base_reason = engine.base_cell_size(
                db, bounds=_union_bounds(entries),
                hex_bounds=ops._bounding_hex_bounds(session))
        except Exception as error:                       # noqa: BLE001
            base_cell, base_reason = None, str(error)
        try:
            levels = engine.surface_refinement_levels(db)
        except Exception:                                # noqa: BLE001
            levels = None
    return tessellation_readout.readout(
        cad, applies=applies, reason=reason, base_cell=base_cell,
        base_cell_reason=base_reason, levels=levels)


def readout(ops, session, command: Command):
    """``geometry.cad.tessellation_readout``."""
    geometry_id = (command.parameters or {}).get('geometry_id') or None
    return ops._read_result(session, command,
                            compute_readout(ops, session, geometry_id))


def _positive(parameters, key, upper=None):
    value = parameters.get(key)
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError) as error:
        raise ValidationFailedError(f'{key} must be a number', details={
            'field': key}) from error
    if not value > 0 or (upper is not None and not value < upper):
        raise ValidationFailedError(
            f'{key} must be above 0' + (f' and below {upper:g}' if upper
                                        else ''),
            details={'field': key, 'value': value})
    return value


#: DP-8266. What the status bar calls the work, before its Cancel.
JOB_NAME = 'Re-tessellate'


def only_facets(plan) -> bool:
    """Whether a repair *plan* gives a CAD body new triangles and no more."""
    actions = [str(item.get('action')) for item in plan.get('actions') or ()
               if isinstance(item, dict) and item.get('enabled', True)]
    return plan.get('route') == 'cad' and actions == ['cad.retessellate']


def body_name(session, plan) -> str:
    """The name of the body *plan* is for."""
    from foammesh.core.geometry import GeometryArtifactStore
    wanted = str(plan.get('geometry_id') or '')
    return next((str(entry.get('name') or '') for entry in
                 GeometryArtifactStore(session.case_path).entries()
                 if str(entry.get('geometry_id')) == wanted), '')


def with_those_done(error, names):
    """DP-8212. *error* of the body the work stopped at, after those of
    *names* had their new triangles, each by a command of its own: a Cancel
    says that they keep them. (One command for all puts them back.)"""
    if not names or not was_cancelled(error):
        return error
    return ValidationFailedError(
        'The re-tessellation was cancelled. New triangles were made for '
        f'{", ".join(names)} before it; the other bodies are as they were.',
        details={**error.details, 'retessellated': list(names)})


async def retessellate(ops, session, command: Command):
    """``geometry.cad.retessellate``."""
    parameters = dict(command.parameters or {})
    preview = bool(parameters.get('preview', False))
    linear = _positive(parameters, 'linear_deflection')
    angular = _positive(parameters, 'angular_deflection_deg', 180.0)
    wanted = [str(item) for item in parameters.get('geometry_ids') or ()]
    before = compute_readout(ops, session)
    if not before['applies']:
        raise PreconditionFailedError(
            'nothing to match: ' + before['reason'],
            details={'error': 'tessellation_not_meshed'})
    by_id = {item['geometry_id']: item for item in before['geometries']}
    unknown = [item for item in wanted if item not in by_id]
    if unknown:
        raise PreconditionFailedError('no CAD source with that id', details={
            'geometry_id': unknown[0]})
    # DP-8888. A stated deflection is for every CAD source, as with ids:
    # only what is left to match goes by which facets are too coarse.
    chosen = ([by_id[item] for item in wanted] if wanted else
              [item for item in before['geometries']
               if item['coarse'] or linear is not None])
    if not chosen:
        raise PreconditionFailedError(
            'every CAD source already matches the finest snappyHexMesh '
            'surface cells; nothing to re-tessellate',
            details={'error': 'already_matches'})
    plans = []
    for item in chosen:
        deflection = linear if linear is not None else item[
            'matching_deflection_m']
        if deflection is None:
            raise PreconditionFailedError(
                f"{item['name']} already matches the finest snappyHexMesh "
                f"surface cells; state linear_deflection to re-facet it",
                details={'error': 'already_matches',
                         'geometry_id': item['geometry_id']})
        params = {'linear_deflection': float(deflection), 'relative': False}
        if angular is not None:
            params['angular_deflection_deg'] = float(angular)
        plans.append((item, params))
    if preview:
        return ops._read_result(session, command, {
            'preview': True,
            'retessellated': [{
                'geometry_id': item['geometry_id'], 'name': item['name'],
                'linear_deflection_m': params['linear_deflection'],
                'angular_deflection_deg': params.get(
                    'angular_deflection_deg', item['angular_deflection_deg']),
                'revision': None} for item, params in plans],
            'readout': before})
    from .facade import refuse_locked_items

    refuse_locked_items(session, 'geometry', operation=command.operation)
    done = []
    async with ops._shown_work(session, JOB_NAME, plans[0][0]['name']) as job:
        for number, (item, params) in enumerate(plans, 1):
            job.say(item['name'] if len(plans) == 1 else
                    f"{item['name']} ({number} of {len(plans)})")
            plan = {'route': 'cad', 'geometry_id': item['geometry_id'],
                    'actions': [{'action': 'cad.retessellate',
                                 'params': params}]}
            result = await ops._geometry_repair_apply(
                session, dataclasses.replace(
                    command, parameters={'plan': plan}), job)
            repaired = result.payload or {}
            done.append({
                'geometry_id': item['geometry_id'], 'name': item['name'],
                'linear_deflection_m': params['linear_deflection'],
                'angular_deflection_deg': (
                    (repaired.get('tessellation') or {}).get(
                        'angular_deflection_deg')),
                'revision': repaired.get('revision'),
                'triangles': repaired.get('cells'),
                'largest_facet_error_m': (
                    (repaired.get('facet_error') or {}).get('max_m'))})
    from .results import OperationResult

    return OperationResult(
        'accepted', command.operation, session.revisions,
        invalidated_outputs=('mesh', 'quality'),
        payload={'preview': False, 'retessellated': done,
                 'readout': compute_readout(ops, session)})


async def set_override(ops, session, command: Command):
    """``geometry.cad.tessellation_override`` (Plan 54 T4)."""
    parameters = dict(command.parameters or {})
    geometry_id = str(parameters.get('geometry_id') or '')
    if not geometry_id:
        raise ValidationFailedError('geometry_id is required', details={
            'field': 'geometry_id'})
    clear = bool(parameters.get('clear', False))
    preview = bool(parameters.get('preview', False))
    linear = _positive(parameters, 'linear_deflection')
    angular = _positive(parameters, 'angular_deflection_deg', 180.0)
    if not clear and linear is None:
        raise ValidationFailedError(
            'linear_deflection is required to set a body\'s own deflection',
            details={'field': 'linear_deflection'})
    before = compute_readout(ops, session)
    if not before['applies']:
        raise PreconditionFailedError(
            'a per-body deflection applies only where the mesher meshes the '
            'facets: ' + before['reason'],
            details={'error': 'tessellation_not_meshed'})
    item = next((row for row in before['geometries']
                 if row['geometry_id'] == geometry_id), None)
    if item is None:
        raise PreconditionFailedError('no CAD source with that id', details={
            'geometry_id': geometry_id})
    if clear and item.get('override') is None:
        raise PreconditionFailedError(
            f"{item['name']} has no deflection of its own to clear",
            details={'error': 'no_override', 'geometry_id': geometry_id})
    if angular is None:
        angular = item.get('angular_deflection_deg')
    params = {'linear_deflection': linear, 'relative': False,
              'override': not clear}
    if angular is not None:
        params['angular_deflection_deg'] = float(angular)
    if preview:
        return ops._read_result(session, command, {
            'preview': True, 'geometry_id': geometry_id,
            'name': item['name'],
            'override': (None if clear else {
                'linear_deflection_m': linear,
                'angular_deflection_deg': params.get(
                    'angular_deflection_deg')}),
            'linear_deflection_m': linear,
            'angular_deflection_deg': params.get('angular_deflection_deg'),
            'revision': None, 'readout': before})
    from .facade import refuse_locked_items

    refuse_locked_items(session, 'geometry', operation=command.operation)
    plan = {'route': 'cad', 'geometry_id': geometry_id,
            'actions': [{'action': 'cad.retessellate', 'params': params}]}
    result = await ops._geometry_repair_apply(
        session, dataclasses.replace(command, parameters={'plan': plan}))
    repaired = result.payload or {}
    tessellation = repaired.get('tessellation') or {}
    from .results import OperationResult

    return OperationResult(
        'accepted', command.operation, session.revisions,
        invalidated_outputs=('mesh', 'quality'),
        payload={
            'preview': False, 'geometry_id': geometry_id,
            'name': item['name'],
            'override': repaired.get('tessellation_override'),
            'deflection_source': repaired.get('tessellation_source'),
            'linear_deflection_m': tessellation.get('linear_deflection'),
            'angular_deflection_deg': tessellation.get(
                'angular_deflection_deg'),
            'revision': repaired.get('revision'),
            'triangles': repaired.get('cells'),
            'largest_facet_error_m': (
                (repaired.get('facet_error') or {}).get('max_m')),
            'readout': compute_readout(ops, session)})
