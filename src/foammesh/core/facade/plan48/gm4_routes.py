"""Plan 48 GM4: the Export page's honesty controls, on the local API.

Plain remote control of what a person has on the Export page:

``gmsh.export.matrix``
    The measured target compatibility matrix the page reads (section 4.9.1):
    its rows, and for one writer the cell of a mesh (SUPPORTED, CONVERTED or
    REFUSED, with the reason, the conversions and what it drops).
``gmsh.export.check``
    What the Export page says before a write: the refusal, the conversions the
    user may choose, and what the write leaves out.
``gmsh.export.msh_choice``
    The ``.msh`` options as chosen: the file Gmsh would write, or why it
    refuses (version, binary, SaveParametric, partition split).
``gmsh.export.unit_pins``
    The two import-unit pins with who set them, and the ``configuration.patch``
    that unlocks or locks them.
``gmsh.export.publisher_copy``
    The hidden MSH 2.2 copy OpenFOAM is built from, beside a ``.msh``.
``gmsh.export.write``
    Write the session mesh as the Export page does.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from foammesh.core.facade.errors import (
    PreconditionFailedError, ValidationFailedError,
)
from foammesh.core.facade.file_names import named_to_write
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult

_OBJECT = {'type': 'object'}

OPERATIONS = (
    OperationDescriptor(
        'gmsh.export.matrix', 'Target compatibility matrix', 'case',
        ImpactClass.READ,
        parameters_schema={'type': 'object', 'properties': {
            'writer': {'type': 'string'}, 'options': _OBJECT,
            'facts': _OBJECT}},
        summary='The measured matrix of what each writer does with a mesh of '
                'each kind. With a writer and the mesh facts (the open '
                'session when omitted), the cell for that mesh.'),
    OperationDescriptor(
        'gmsh.export.check', 'What an export says before it writes', 'case',
        ImpactClass.READ,
        parameters_schema={'type': 'object', 'required': ['writer'],
                           'properties': {
                               'writer': {'type': 'string'},
                               'options': _OBJECT,
                               'convert': {'type': 'array',
                                           'items': {'type': 'string'}},
                               'facts': _OBJECT}},
        summary='The refusal (or none), the conversions that can be chosen '
                'and what the write leaves out, for the open session mesh or '
                'the facts given.'),
    OperationDescriptor(
        'gmsh.export.msh_choice', 'The .msh as chosen', 'case',
        ImpactClass.READ,
        parameters_schema={'type': 'object', 'properties': {
            'options': _OBJECT}},
        summary='The five MSH versions Gmsh writes, and for the options given '
                'the file label, the matrix row and the measured refusal.'),
    OperationDescriptor(
        'gmsh.export.unit_pins', 'Import-unit pins', 'case', ImpactClass.READ,
        parameters_schema={'type': 'object', 'properties': {
            'unit': {'type': 'string'}, 'scaling': {}}},
        summary='Geometry.OCCTargetUnit and Geometry.OCCScaling with who set '
                'them, and the configuration.patch that unlocks (at unit and '
                'scaling) or locks them again.'),
    OperationDescriptor(
        'gmsh.export.publisher_copy', 'The hidden publisher copy', 'case',
        ImpactClass.READ,
        parameters_schema={'type': 'object', 'required': ['path'],
                           'properties': {'path': {'type': 'string'}}},
        summary='Where the hidden MSH 2.2 copy of a .msh sits, whether it '
                'exists, and which file the OpenFOAM publisher reads.'),
    OperationDescriptor(
        'gmsh.export.write', 'Write the session mesh', 'case',
        ImpactClass.FILE_PRODUCING,
        parameters_schema={'type': 'object', 'required': ['writer', 'path'],
                           'properties': {
                               'writer': {'type': 'string'},
                               'path': {'type': 'string'},
                               'options': _OBJECT,
                               'convert': {'type': 'array',
                                           'items': {'type': 'string'}},
                               'overwrite': {'type': 'boolean'},
                               'extrusion': _OBJECT,
                               'check_mesh': {'type': 'boolean'}}},
        summary='Write the open Gmsh session mesh in a format, as the Export '
                'page does: the options as given, a chosen conversion, the '
                'result read back. Passes the surface-intent check and the '
                'export authorisation first. OpenFOAM cases and SU2 files are '
                'refused here: case.export.authored and case.export.su2 write '
                'them.'),
)


def _result(session, command, payload) -> OperationResult:
    return OperationResult('accepted', command.operation, session.revisions,
                           payload=payload)


def _writers():
    from foammesh.core.gmsh import export_writers
    return export_writers


def _writer(name):
    writers = _writers()
    sentence = writers.retired(name)
    if sentence:
        # DP-1437: Medit (.mesh) export is retired; same error code as an
        # unknown writer, with the retirement sentence and ``retired: true``.
        raise ValidationFailedError(
            sentence,
            details={'writer': str(name), 'retired': True,
                     'writers': [item.id for item in writers.WRITERS]})
    try:
        return writers.writer(str(name))
    except KeyError as error:
        raise ValidationFailedError(
            f'{name!r} is not a writer',
            details={'writers': [item.id for item in writers.WRITERS]}
        ) from error


def _controller(session):
    from foammesh.core.gmsh.session_generate import (
        controller_for_case_session)
    return controller_for_case_session(session)


def _overrides_text(session) -> str:
    controller = _controller(session)
    return controller._overrides() if controller._overrides else ''


def _stored_options(session) -> dict:
    """The project's own stored options (what lock/unlock writes back)."""
    from foammesh.core.gmsh import option_catalogue as catalogue
    try:
        return catalogue.overrides_from_text(_overrides_text(session))
    except Exception:                                        # noqa: BLE001
        return {}


def startup_options() -> dict:
    """DP-6546. The start-up defaults (``{}`` when they cannot be read)."""
    from foammesh.core.gmsh import option_catalogue as catalogue
    try:
        return catalogue.startup_defaults()
    except Exception:                                        # noqa: BLE001
        return {}


def _effective_options(session) -> dict:
    """DP-6546. The options the mesh was made with: the project's over the
    start-up defaults, as ``session_generate.stored_overrides`` gives the
    run. A start-up ``Geometry.OCCTargetUnit`` scales the written file."""
    from foammesh.core.gmsh import session_generate
    try:
        return session_generate.stored_overrides(_overrides_text(session))
    except Exception:                                        # noqa: BLE001
        return {}


def _facts(session, params):
    writers = _writers()
    given = params.get('facts')
    if given:
        return writers.MeshFacts.from_dict(given)
    controller = _controller(session)
    live = getattr(controller, 'session', None)
    if live is None or not getattr(live, 'alive', False):
        raise PreconditionFailedError(
            'there is no Gmsh session with a mesh yet: generate one first, '
            'or pass the mesh facts')
    return writers.MeshFacts.from_dict(live.export_facts())


def _cell(writers, item, facts, options) -> dict | None:
    cell = writers.cell_for(item, facts, options)
    if cell is None:
        return None
    return {'state': cell.state, 'reason': cell.reason,
            'drops': list(cell.drops), 'conversions': list(cell.conversions),
            'evidence': cell.evidence}


def _matrix(session, command) -> OperationResult:
    writers = _writers()
    params = command.parameters
    document = writers.load_matrix()
    payload = {
        'present': bool(document),
        'path': document.get('_path', ''),
        'gmsh': document.get('gmsh', ''),
        'measured_cases': document.get('measured_cases', 0),
        'key': document.get('key', ''),
        'axes': document.get('axes', {}),
        'rows': sorted((document.get('rows') or {})),
        'conversions': {name: {'label': label, 'description': text}
                        for name, (label, text) in
                        writers.CONVERSIONS.items()},
    }
    if params.get('writer'):
        item = _writer(params['writer'])
        options = dict(params.get('options') or {})
        row = writers.row_id(item, options)
        payload['writer'] = item.id
        payload['row'] = row
        payload['cells'] = ((document.get('rows') or {}).get(row) or {}
                            ).get('cells', {})
        try:
            facts = _facts(session, params)
        except PreconditionFailedError:
            facts = None
        if facts is not None:
            payload['mesh_class'] = writers.mesh_class(facts)
            payload['cell'] = _cell(writers, item, facts, options)
    return _result(session, command, payload)


def _check(session, command) -> OperationResult:
    writers = _writers()
    params = command.parameters
    item = _writer(params['writer'])
    options = dict(params.get('options') or {})
    convert = list(params.get('convert') or ())
    unknown = [name for name in convert if name not in writers.CONVERSIONS]
    if unknown:
        raise ValidationFailedError(
            f'unknown conversion {unknown[0]!r}',
            details={'conversions': sorted(writers.CONVERSIONS)})
    facts = _facts(session, params)
    return _result(session, command, {
        'writer': item.id,
        'row': writers.row_id(item, options),
        'refusal': writers.refusal(item.id, facts, options, convert=convert),
        'conversions': writers.conversions(item, facts, options),
        'drops': writers.stated_drops(item, facts, options),
        'cell': _cell(writers, item, facts, options),
    })


def _msh_choice(session, command) -> OperationResult:
    writers = _writers()
    options = dict(command.parameters.get('options') or {})
    choice = writers.MshChoice.from_options(options)
    return _result(session, command, {
        'versions': [{'version': number, 'label': name}
                     for number, name in writers.MSH_VERSIONS],
        'label': choice.label, 'row': choice.row,
        'refusal': choice.refusal(),
        'drops': writers.msh_choice_drops(options),
    })


def _unit_pins(session, command) -> OperationResult:
    from foammesh.core.gmsh import option_catalogue as catalogue
    writers = _writers()
    params = command.parameters
    stored = _stored_options(session)
    startup = startup_options()
    # DP-6546. A pin the start-up defaults set reads as theirs, and
    # unlocking keeps the value shown (not FoamMesh's own).
    rows = writers.unit_pin_rows(stored, startup)
    payload = {
        'rows': rows,
        'metres_per_unit': writers.metres_per_unit(stored, startup),
        'field': catalogue.OVERRIDES_FIELD,
    }
    unit, scaling = params.get('unit'), params.get('scaling')
    try:
        unlocked = writers.with_unit_pins(
            stored, unlock=True,
            unit=rows[0]['value'] if unit is None else unit,
            scaling=rows[1]['value'] if scaling is None else scaling)
    except catalogue.OptionRefusal as error:
        raise ValidationFailedError(str(error)) from error
    payload['unlock_patch'] = {
        catalogue.OVERRIDES_FIELD: catalogue.overrides_to_text(unlocked)}
    payload['lock_patch'] = {
        catalogue.OVERRIDES_FIELD: catalogue.overrides_to_text(
            writers.with_unit_pins(
                stored, unlock=False, startup=startup))}
    return _result(session, command, payload)


def _publisher_copy(session, command) -> OperationResult:
    from foammesh.core.gmsh import publish
    path = Path(str(command.parameters['path']))
    copy = publish.publisher_copy_path(path)
    source = publish.publisher_source(path)
    return _result(session, command, {
        'msh': str(path), 'copy': str(copy), 'copy_exists': copy.is_file(),
        'publisher_reads': str(source), 'hidden': True,
        'copy_format': {'version': 2.2, 'binary': False},
    })


#: DP-6559. The writers whose files a solver is handed with FoamMesh's own
#: checks: an OpenFOAM case carries ``constant/foammesh_handoff.json`` and an
#: SU2 file the SU2 marker checks, and both are judged for the target solver.
#: They are written by the shared Export form (``case.export.authored``,
#: ``case.export.su2``) and only there, so each format has one place it is
#: written from; ``gmsh.export.write`` refuses them and says where.
FORM_ONLY_WRITERS = {
    'openfoam': ('case.export.authored', 'an OpenFOAM case'),
    'su2': ('case.export.su2', 'an SU2 file'),
}


def form_only_refusal(writer_id: str) -> str:
    """Why *writer_id* is not written here, or ``''`` (DP-6559)."""
    found = FORM_ONLY_WRITERS.get(str(writer_id))
    if found is None:
        return ''
    _operation, what = found
    return (f'{what[0].upper()}{what[1:]} is written by the Export form above, '
            f'from the accepted run, where the qualification, the surface '
            f'intent check and the hand-off to the solver are made; this '
            f'section writes the other formats.')


_GATES = None


def _gates():
    """The facade's own export gates (Plan 23 section 8.6, Plan 49 SR7).

    DP-6559. The same ``DomainOperations`` methods every ``case.export.*``
    handler calls, so a Gmsh write is authorised and intent-checked exactly
    as they are, not by a copy of the rules.
    """
    global _GATES
    if _GATES is None:
        from foammesh.core.facade.domain_operations import DomainOperations
        _GATES = DomainOperations()
    return _GATES


def authorize_export(session, command, target: str | None = 'native',
                     summary=None) -> dict:
    """DP-6559. The surface-intent gate, then the export authorisation.

    Called before anything is written. Returns the qualification stamp the
    result carries. *target* is what the intent is judged for (``native``:
    a file carrying the mesh's named groups and no solver coupling); ``None``
    skips the intent gate, for a file that is not the case's mesh (a CVT
    surface). *summary* stands in for the quality summary of the case where
    the file is not the mesh that was judged.
    """
    gates = _gates()
    if target is not None:
        gates._export_intent_gate(session, target)
    if summary is not None:
        return gates._require_export_authorization(session, command, summary)
    return gates._require_export_authorization(session, command)


async def _write(session, command) -> OperationResult:
    from foammesh.core.gmsh.execution import _gmsh_section
    from foammesh.core.gmsh.export_service import ExportRefused, MeshExporter
    params = command.parameters
    writers = _writers()
    item = _writer(params['writer'])
    named_to_write(params['path'])
    refused = form_only_refusal(item.id)
    if refused:
        operation, _what = FORM_ONLY_WRITERS[item.id]
        raise ValidationFailedError(refused, details={
            'error': 'written_by_the_export_form', 'writer': item.id,
            'operation': operation})
    # DP-6559. Authorised and intent-checked before the destination exists.
    from foammesh.core.gmsh import run_mesh as rm
    from foammesh.core.gmsh.session_generate import registered_controller
    held = registered_controller(session)
    if rm.loaded(held) or rm.edited(held):                      # DP-8974
        from foammesh.core.facade.stage_history import refuse_an_old_mesh
        refuse_an_old_mesh(session)
    # DP-8922. The run was judged, not what was made of its mesh since.
    changed_here = rm.edited_note(registered_controller(session))
    qualification = authorize_export(
        session, command, 'native', {'stale': True} if changed_here else None)
    controller = _controller(session)
    from foammesh.core.import_export.fluent_zones import (
        boundary_purposes, region_kinds)
    exporter = MeshExporter(
        lambda: controller.session,
        overrides=lambda: _effective_options(session),   # DP-6546
        kinds=region_kinds(session.state.db),            # DP-7845
        purposes=boundary_purposes(session.state.db),    # DP-9078
        section=_gmsh_section(session.state.db).get('dimensionality'),
        doubt=getattr(controller, 'surface_doubt', None))
    if rm.loaded(controller) or rm.edited(controller):
        # DP-7500. The session may have opened the run's mesh before the mesh
        # in the case was changed.
        changed = await asyncio.to_thread(
            rm.mesh_changed_refusal, session.case_path)
        if changed:
            raise PreconditionFailedError(
                changed, details={'error': 'mesh_changed_after_run'})
    options = dict(params.get('options') or {})
    convert = list(params.get('convert') or ())
    destination = str(Path(str(params['path'])).expanduser().resolve())

    def work():
        return exporter.write(
            item.id, destination, options,
            overwrite=bool(params.get('overwrite')),
            check_mesh=bool(params.get('check_mesh')),
            convert=convert, extrusion=params.get('extrusion'))

    try:
        outcome = await asyncio.to_thread(work)
    except ExportRefused as error:
        unloaded = _run_mesh_not_loaded(session, str(error))
        if unloaded:
            raise PreconditionFailedError(
                unloaded['message'], details=unloaded['details']) from error
        raise PreconditionFailedError(str(error)) from error
    except writers.catalogue.OptionRefusal as error:
        raise ValidationFailedError(str(error)) from error
    payload = dict(outcome.to_dict())
    if changed_here:
        payload['notes'] = [*(payload.get('notes') or ()), changed_here]
    if not payload.get('problems'):
        from foammesh.core.facade.domain_operations import DomainOperations
        DomainOperations._record_export_intent(session, 'native', destination)
    payload['qualification'] = qualification
    return _result(session, command, payload)


def _run_mesh_not_loaded(session, reason: str) -> dict | None:
    """DP-7136. A write refused for "no mesh" while the accepted run has one.

    The guided Generate runs in its own process; its mesh reaches the
    resident Gmsh session only when it is loaded (the Export page does that
    when its source is the accepted run; ``gmsh.export.load_run_mesh`` does
    it for a caller). A write before that was refused "there is no mesh to
    write: generate one first" beside a Generate step showing 4,712 cells.
    """
    if not reason.startswith('there is no mesh to write'):
        return None
    from foammesh.core.gmsh import run_mesh as rm
    try:
        changed = rm.mesh_changed_refusal(session.case_path)
        if changed:                                          # DP-7500
            return {'message': changed,
                    'details': {'error': 'mesh_changed_after_run'}}
        run = rm.accepted_mesh(Path(session.case_path))
    except Exception:                                        # noqa: BLE001
        return None
    return {
        'message': (
            f'the mesh of the accepted run {run.run_id} is not open in the '
            'Gmsh session yet, so there is nothing to write; load it first '
            '(the Export page does this when its source is the accepted run) '
            'and write again'),
        'details': {'error': 'run_mesh_not_loaded', 'run_id': run.run_id,
                    'operation': 'gmsh.export.load_run_mesh'}}


def handlers() -> dict:
    return {
        'gmsh.export.matrix': _matrix,
        'gmsh.export.check': _check,
        'gmsh.export.msh_choice': _msh_choice,
        'gmsh.export.unit_pins': _unit_pins,
        'gmsh.export.publisher_copy': _publisher_copy,
        'gmsh.export.write': _write,
    }
