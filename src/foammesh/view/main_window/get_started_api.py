"""Plan 57: the Get started box for the local API.

The window's side of ``application.window.get_started``
(``core/facade/plan48/get_started_routes.py``). Every answer goes through the
box's own widgets and signals, so the same code runs as on a click. The box
shows with no case open, so it is reached through the application session, as
the project-open error question is.
"""
from __future__ import annotations

from pathlib import Path

from foammesh.core.case.project_files import is_project_file_path

ACTIONS = ('open', 'close', 'create', 'open_case', 'open_example')


class GetStartedMixin:
    """``self.window`` is the main window."""

    def get_started(self, action=None, *, project_folder=None, path=None,
                    example=None, target_solver=None, engine_id=None,
                    size_preset=None, physics_preset=None, mode=None,
                    cores=None) -> dict:
        if action is not None and action not in ACTIONS:
            raise ValueError(f'action is one of: {", ".join(ACTIONS)}')
        window = self.window
        if action == 'open':
            window._openStartWindow()
        box = window._getStartedBox()
        fields = {'project_folder': project_folder,
                  'target_solver': target_solver, 'engine_id': engine_id,
                  'size_preset': size_preset, 'physics_preset': physics_preset,
                  'mode': mode, 'cores': cores}
        wanted = {name: value for name, value in fields.items()
                  if value is not None}
        if box is None:
            if wanted or action not in (None, 'open'):
                raise LookupError('the Get started box is not open; action '
                                  'open opens it')
            return {'showing': False}
        if project_folder is not None:
            box.setFolder(project_folder)
        if target_solver is not None or engine_id is not None:
            box.routeRows().setRoute(engine_id, target_solver)
        if cores is not None and mode is None:
            mode = box.meshSettings()['mode']
        box.meshSettingsRows().setValues(
            size_preset=size_preset, physics_preset=physics_preset,
            mode=mode, cores=cores)
        if action == 'close':
            box.reject()
        elif action == 'create':
            made = box.projectPath()
            if made is None:
                raise LookupError(box.refusal() or 'the project folder cannot '
                                  'be used')
            box._accept()
            return {'showing': False, 'creating': str(made)}
        elif action == 'open_case':
            # DP-7031. A listed case, or any version file: Open file... takes
            # one from anywhere.
            listed = {row['path'] for row in box.cases()}
            if path not in listed and not (
                    path and is_project_file_path(path)
                    and Path(path).is_file()):
                raise LookupError(f'{path} is not in the list and is not a '
                                  '.foammesh file that is there')
            box.openRequested.emit(path)
            return {'showing': False, 'opening': path}
        elif action == 'open_example':
            names = [one['name'] for one in box.examples()]
            if example not in names:
                raise LookupError(f'example is one of: {", ".join(names)}')
            box.exampleRequested.emit(example)
            return {'showing': False, 'opening': example}
        return self._get_started_state(box)

    @staticmethod
    def _get_started_state(box) -> dict:
        if box.isHidden():
            return {'showing': False}
        made = box.projectPath()
        return {'showing': True, 'project_folder': box.folder(),
                'creates': None if made is None else str(made),
                'refusal': box.refusal(), 'reading_folder': box.reading(),
                'cases': box.cases(), 'examples': box.examples(),
                'route': box.routeRows().readout(),
                'settings': box.meshSettings()}
