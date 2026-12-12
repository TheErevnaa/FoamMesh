"""Plan 57 local-API routes: the Get started box and the project folder.

``application.window.get_started``
    The box FoamMesh starts on: its list of cases, its fields, what Create
    would make; change a field, choose a folder, create, open a listed case, a
    version file from anywhere or an example, open or close the box. Each goes through the box's own
    widgets. An application operation: no case is open when the box shows.
``application.project_folder``
    The project folder of this run, where cases are proposed and saved
    (``<folder>/FoamMesh``): read it, set it, or let it go. A program that
    starts FoamMesh names it with ``--project-folder``, and here when its
    project changes while FoamMesh runs. Nothing is stored.
"""
from __future__ import annotations

from pathlib import Path

from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.plan48.drw_routes import (
    _application_window, _schema)
from foammesh.core.facade.plan48.pa5_routes import _guard, _p
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult, RevisionSnapshot

ACTIONS = ('open', 'close', 'create', 'open_case', 'open_example')
_TEXT = {'type': 'string'}

OPERATIONS = (
    OperationDescriptor(
        'application.window.get_started', 'Get started box', 'application',
        ImpactClass.READ,
        summary='The Get started box as shown: the cases it lists (group '
                'in_this_folder or recent, name, path, when), the project '
                'folder, what Create would make or why it cannot, the target '
                'and mesher, and the mesh size, physics preset, mode and '
                'cores. reading_folder says the folder is still being read. '
                'The field parameters change the box as typing does. action '
                'open or close shows or closes it; create makes the case; '
                'open_case opens one of cases, or any .foammesh file, by its '
                'path; open_example '
                'opens one of examples by its name. The case opens after the '
                'answer; a case with unsaved changes is asked about in the '
                'window.',
        parameters_schema=_schema(
            action={'type': 'string', 'enum': list(ACTIONS)},
            project_folder=_TEXT, path=_TEXT, example=_TEXT,
            target_solver=_TEXT, engine_id=_TEXT, size_preset=_TEXT,
            physics_preset=_TEXT,
            mode={'type': 'string', 'enum': ['auto', 'serial', 'parallel']},
            cores={'type': 'integer', 'minimum': 0})),
    OperationDescriptor(
        'application.project_folder', 'Project folder of this run',
        'application', ImpactClass.READ,
        summary='The project folder of the program that started FoamMesh, or '
                'null. path sets it for this run (an existing folder); an '
                'empty path lets it go. New cases are proposed there and a '
                'case with no project of its own is saved there, as the next '
                'version in its FoamMesh folder.',
        parameters_schema=_schema(path=_TEXT)),
)


def _answer(command, payload) -> OperationResult:
    return OperationResult('accepted', command.operation,
                           RevisionSnapshot(0, 0, 0, 0), payload=payload)


def _known(command) -> dict:
    parameters = _p(command)
    schema = next(d for d in OPERATIONS
                  if d.operation == command.operation).parameters_schema
    unknown = sorted(set(parameters) - set(schema['properties']))
    if unknown:
        raise ValidationFailedError('unknown parameter',
                                    details={'parameters': unknown})
    return parameters


def handlers():
    def get_started(application, command):
        parameters = _known(command)
        api = _application_window(application)
        return _answer(command, _guard(
            lambda: api.get_started(**parameters)))

    def project_folder(application, command):
        from foammesh.core.case import project
        parameters = _known(command)
        if 'path' in parameters:
            path = str(parameters['path'] or '').strip()
            if path and not Path(path).is_dir():
                raise ValidationFailedError(
                    f'There is no folder {path}.', details={'path': path})
            project.set_host_project(path or None)
        held = project.host_project()
        return _answer(command, {
            'project_folder': None if held is None else str(held)})

    return {'application.window.get_started': get_started,
            'application.project_folder': project_folder}
