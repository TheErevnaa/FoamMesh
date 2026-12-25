"""DP-7515. The commands that use the stored settings of a case.

A run, a check, an export or a preview works from what the case stores, while
a window may show values typed and not stored yet. ``FoamMeshFacade`` stops
at each of these commands first and calls ``CaseSession.store_typed_values``,
which the window sets: it stores what its pages hold, whoever sent the
command. With no window nothing is set, and nothing happens.

DP-7980. A change of the mesher drops every page of settings and builds those
of the other mesher, so what was typed is stored before it too. A step back or
forward in the history cannot store first (that would be the newest step), so
it is refused while a page holds typed values.
"""
from __future__ import annotations

from .errors import InteractionBusyError

RUN = 'the mesh'
CHECK = 'the check'
EXPORT = 'the export'
PREVIEW = 'the preview'
MESHER = 'the change of mesher'

#: These bring stored settings back, the mesher among them.
BRINGS_BACK = frozenset({
    'history.undo', 'history.redo', 'history.revert_change_set',
    'mesh.workflow.undo_unlock'})

#: DP-9000. What each command that puts an earlier state of the case, and the
#: mesh of it, back is called.
PUTS_BACK = {
    'history.undo': 'Undo', 'history.redo': 'Redo',
    'history.revert_change_set': 'Undo',
    'mesh.restore': 'Restore previous mesh',
    'mesh.workflow.undo_unlock': 'Undo of the unlock'}

#: Checks a page reads by itself, also while a mesh is put back.
_READ_BY_PAGES = frozenset({'sizing.conformity', 'quality.mesh_report'})

#: Those that make the whole mesh again from the stored settings.
WHOLE_RUNS = frozenset({'workflow.run_pipeline', 'mesh.gmsh.run'})

#: DP-8561. Those that divide their work over the cores the case stores.
TAKES_CORES = WHOLE_RUNS | {'workflow.run_stage'}

#: Reads a page asks by itself while a person types are not here.
_STARTS = {
    **dict.fromkeys((
        *WHOLE_RUNS, 'workflow.run_stage', 'workflow.generate_dictionaries',
        'gmsh.mesh.run', 'gmsh.mesh.key', 'mesh.redistribute',
        'case.parallel.redistribute', 'sizing.refine_to_field'), RUN),
    **dict.fromkeys((
        'mesh.check', 'quality.canonical', 'quality.fidelity',
        'quality.resolution', 'quality.summary', 'quality.su2_readiness',
        'quality.mesh_report', 'sizing.conformity'), CHECK),
    **dict.fromkeys((
        'case.archive', 'case.open_in_flow', 'gmsh.export.write',
        'gmsh.script.save', 'gmsh.structure.write_grid',
        'mesh.canonical.export.openfoam', 'quality.report.export',
        'artifact.report.generate'), EXPORT),
    **dict.fromkeys((
        'sizing.field.compute', 'gmsh.fields.preview', 'gmsh.fields.overlay',
        'gmsh.fields.visualize', 'gmsh.structure.preview_grid',
        'workflow.effective_dictionaries', 'mesh.plan.derive'), PREVIEW),
}


def started_by(operation: str, parameters=None) -> str:
    """What the command starts (``the mesh``, ...), or '' for any other."""
    if operation == 'mesh.workflow.task_transition':
        transition = str((parameters or {}).get('transition') or '').strip()
        return CHECK if transition == 'run' else ''
    if (operation.startswith('case.export.')
            and operation != 'case.export.entries'):
        return EXPORT
    return _STARTS.get(operation, '')


def putting_back(session) -> str:
    """DP-9000. Why nothing may start now: an Undo, a Redo or a Restore is
    under way. '' when none is."""
    name = PUTS_BACK.get(getattr(session, 'running_operation', None) or '')
    return (f'{name} is still under way. Try again when it has finished.'
            if name else '')


def refuse_while_putting_back(session, command) -> None:
    """DP-9000. MEASURED on 600 thousand cells: an Undo took 15 s, and a run
    started meanwhile was made of the mesh that was being taken away."""
    why = putting_back(session)
    if not why or command.operation in _READ_BY_PAGES:
        return
    what = started_by(command.operation, command.parameters)
    if what in (RUN, CHECK, EXPORT):
        raise InteractionBusyError(
            f'{what[0].upper()}{what[1:]} was not started: {why}', details={
                'operation': command.operation,
                'under_way': session.running_operation})


def mesher_changed_by(session, command) -> str:
    """DP-7980. ``MESHER`` when *command* ends with another mesher than the
    open case has, or in another case; else ''."""
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id, configured_target_solver)
    db = session.state.db
    held = configured_engine_id(db)
    given = command.parameters or {}

    def token(name):
        return str(given.get(name) or '').strip().lower()

    wanted = ''
    if command.operation == 'mesh.engine.select':
        if given.get('dry_run'):
            return ''
        wanted = token('engine_id')
        if (wanted == held and given.get('new_version') is not False
                and token('target_solver')
                and token('target_solver') != configured_target_solver(db)):
            return MESHER               # made in the next version
    elif command.operation == 'mesh.target_solver.set':
        wanted = token('engine_id')
    elif command.operation in ('geometry.import', 'geometry.import_foamcad'):
        wanted = token('engine_id') or token('route')
    elif command.operation in BRINGS_BACK:
        wanted = _brought_back(session, command)
        return MESHER if wanted and wanted != held else ''
    return MESHER if wanted != held and wanted in ENGINE_REGISTRY.ids() else ''


def _brought_back(session, command) -> str:
    """The mesher of the settings a ``BRINGS_BACK`` command restores."""
    from foammesh.core.engine.registry import configured_engine_id
    given = command.parameters or {}
    if command.operation == 'mesh.workflow.undo_unlock':
        from foammesh.core.jobs import unlock_transaction
        record = unlock_transaction.undo_available(session.case_path) or {}
        return str(record.get('engine_id') or '')
    if command.operation == 'history.revert_change_set':
        # The newest steps of the change set; refused elsewhere otherwise.
        from .session import applied_edits
        steps = len([1 for one in applied_edits(session.change_sets)
                     if one['change_set_id'] == given.get('change_set_id')])
        direction = 'undo'
    else:
        try:
            steps = max(1, int(given.get('steps') or 1))
        except (TypeError, ValueError):
            return ''
        direction = command.operation.rsplit('.', 1)[-1]
    settings = session.state.settings_after(direction, steps) if steps else None
    return '' if settings is None else configured_engine_id(settings)
