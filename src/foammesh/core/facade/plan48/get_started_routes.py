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

import inspect
from pathlib import Path

from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.left_work import CHOICES
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.plan48.drw_routes import (
    _application_window, _schema)
from foammesh.core.facade.plan48.pa5_routes import (
    _aguard, _guard, _p)
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult, RevisionSnapshot

ACTIONS = ('open', 'close', 'create', 'open_case', 'open_example')
_TEXT = {'type': 'string'}

OPERATIONS = (
    OperationDescriptor(
        'application.window.get_started', 'Get started box', 'application',
        ImpactClass.READ,
        summary='The Get started box as shown: the cases it lists (group '
                'in_this_folder, recent or untitled, name, path, when; '
                'untitled is a case never saved to a file, left by a '
                'FoamMesh that ended), the project '
                'folder, what Create would make or why it cannot, the target '
                'and mesher, and the mesh size, physics preset, mode and '
                'cores. reading_folder says the folder is still being read. '
                'The field parameters change the box as typing does. action '
                'open or close shows or closes it; create makes the case; '
                'open_case opens one of cases, or any .foammesh file, by its '
                'path; open_example '
                'opens one of examples by its name. These three are answered '
                'when the case is open (opened true) and refused with the '
                'reason when it is not. opened false: it is still under way, '
                'or question or left_work names what waits in the window. '
                'leftover answers, with open_case, for unsaved work a '
                'stopped session left: recover puts it into the case, '
                'discard opens the case as saved; left_work says what became '
                'of it, or state waiting, and open_case again with leftover '
                'answers that, for the open case with or without its path and '
                'with the box closed; it is refused when that was answered '
                'already. Without leftover nothing is discarded. '
                'physics_preset of create lists the settings filled in, or '
                'the refusal; warnings says that the file opened lacks its '
                'last save. A file somebody else has open is refused: '
                'read_only true opens it without saving into it, and '
                'take_over true opens one that another PC left open.',
        parameters_schema=_schema(
            action={'type': 'string', 'enum': list(ACTIONS)},
            project_folder=_TEXT, path=_TEXT, example=_TEXT,
            target_solver=_TEXT, engine_id=_TEXT, size_preset=_TEXT,
            physics_preset=_TEXT,
            mode={'type': 'string', 'enum': ['auto', 'serial', 'parallel']},
            cores={'type': 'integer', 'minimum': 0},
            leftover={'type': 'string', 'enum': list(CHOICES)},
            read_only={'type': 'boolean'}, take_over={'type': 'boolean'})),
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
        value = _guard(lambda: api.get_started(**parameters))
        if inspect.isawaitable(value):
            return later(command, value)
        return _answer(command, value)

    async def later(command, value):
        return _answer(command, await _aguard(value))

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
