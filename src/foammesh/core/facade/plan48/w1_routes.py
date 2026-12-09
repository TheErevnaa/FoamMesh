"""Plan 54 W1 local-API routes: the Mesh settings header and sheet.

A plain remote control for the controls Plan 54 W1 puts in the window: the
header at the right of the step bar (the route text that opens Mesh
settings…, and the "N cores" control) and the sheet itself (Change mesher…,
the Advanced fold, "Show Mesh settings when a project opens"). Each presses
the widget (the window's ``remoteMeshSettings`` and
``remoteMeshResources``, in ``view/main_window/mesh_settings_api.py``), so the same code
runs as on a click. The sheet's own fields keep their routes: the mesh size
and physics preset are ``window.mesh_size``, the Advanced decomposition
fields are ``configuration.patch`` of ``mesh.execution.*``, and Change
mesher… ends in ``mesh.engine.select``. Without a window these answer
``precondition_failed``.

Mode and cores are this machine's (the app settings), not the case's, so
the routes are READ: they write nothing in the case. The case records them
when a run starts.
"""
from __future__ import annotations

from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.plan48.pa5_routes import _api, _done, _guard, _p
from foammesh.core.facade.policy import ImpactClass

_BOOL = {'type': 'boolean'}


def _schema(**properties) -> dict:
    return {'type': 'object', 'additionalProperties': False,
            'properties': properties}


OPERATIONS = (
    OperationDescriptor(
        'window.mesh_settings', 'Mesh settings header and sheet', 'case',
        ImpactClass.READ,
        summary='The step bar header (target · mesher · size, the cores '
                'text and its tooltip) and the Mesh settings sheet (shown, '
                'the route, size and physics preset, mode and cores, '
                'whether Advanced is offered and open and its fields, '
                'whether Change core count is shown, Show on open). open '
                'opens or closes the sheet as the header does; '
                'show_on_open ticks "Show Mesh settings when a project '
                'opens"; advanced_open opens the Advanced fold '
                '(snappyHexMesh in Parallel only); change_mesher '
                '({engine_id, target_solver}) answers Change mesher…, which '
                'asks Change in a new version or Change here as on a click.',
        parameters_schema=_schema(
            open=_BOOL, show_on_open=_BOOL, advanced_open=_BOOL,
            change_mesher={
                'type': 'object', 'additionalProperties': False,
                'properties': {'engine_id': {'type': 'string'},
                               'target_solver': {'type': 'string'}}})),
    OperationDescriptor(
        'window.mesh_resources', 'Cores control in the header', 'case',
        ImpactClass.READ,
        summary='The header\'s "N cores" control: mode (auto, serial, '
                'parallel) and cores for this machine, applied to the next '
                'run (written into the case\'s mesh.execution keys when a '
                'run starts). Cores above the machine\'s are lowered and '
                'note says so; while a run goes the text says "from the '
                'next run".',
        parameters_schema=_schema(
            mode={'type': 'string', 'enum': ['auto', 'serial', 'parallel']},
            cores={'type': 'integer', 'minimum': 0})),
)


def handlers():
    def call(method):
        async def handler(session, command):
            parameters = _p(command)
            window = getattr(_api(session), 'window', None)
            function = getattr(window, method, None)

            def press():
                if function is None:
                    raise LookupError('this window has no Mesh settings')
                return function(**parameters)
            return _done(session, command, _guard(press))
        return handler

    return {
        'window.mesh_settings': call('remoteMeshSettings'),
        'window.mesh_resources': call('remoteMeshResources'),
    }
