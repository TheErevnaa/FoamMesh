"""Plan 57: the Get started box for the local API.

The window's side of ``application.window.get_started``
(``core/facade/plan48/get_started_routes.py``). Every answer goes through the
box's own widgets and signals, so the same code runs as on a click. The box
shows with no case open, so it is reached through the application session, as
the project-open error question is.

Create, a case and an example are answered when they have ended (DP-7877 to
DP-7879): the case that is open, or why there is none. An answer given while a
question waits in the window names the question.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

from foammesh.core.case.project_files import is_project_file_path
from foammesh.core.facade import left_work
from foammesh.core.facade.errors import PreconditionFailedError
from foammesh.support import shares
from foammesh.view.main_window import asked_open

ACTIONS = ('open', 'close', 'create', 'open_case', 'open_example')

#: A case that takes longer to open is answered as still under way.
FOLLOW_SECONDS = 120.0

#: DP-8063. A share that says nothing about the project folder for this long
#: ends a create. Windows itself gives up on a share after about 21 seconds.
LOOK_SECONDS = 60.0


def _question(started=None) -> dict | None:
    """The question that takes the window, None without one. The Get started
    box itself, *started*, is none (DP-8641)."""
    from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

    from widgets.progress_dialog import ProgressDialog
    box = QApplication.activeModalWidget()
    if (not isinstance(box, QDialog) or isinstance(box, ProgressDialog)
            or box is started):
        return None
    title = box.windowTitle()
    text = box.text() if isinstance(box, QMessageBox) else ''
    # DP-8567. A box that says nothing asks nothing: the case came in after
    # an answer that it had not opened, beside an empty question.
    return {'title': title, 'text': text} if title or text else None


class GetStartedMixin:
    """``self.window`` is the main window."""

    def get_started(self, action=None, *, project_folder=None, path=None,
                    example=None, target_solver=None, engine_id=None,
                    size_preset=None, physics_preset=None, mode=None,
                    cores=None, leftover=None, read_only=None,
                    take_over=None):
        """The box as it is now, or the coroutine that answers when what
        *action* started has ended."""
        if action is not None and action not in ACTIONS:
            raise ValueError(f'action is one of: {", ".join(ACTIONS)}')
        left_work.checked(leftover)
        if leftover is not None and action != 'open_case':
            raise ValueError('leftover goes with action open_case')
        if (read_only is not None or take_over is not None) \
                and action != 'open_case':                      # DP-9139
            raise ValueError(
                'read_only and take_over go with action open_case')
        window = self.window
        waiting = window.__dict__.get('_leftWorkQuestion')
        if (leftover is not None and waiting is not None
                and waiting.waits is not None
                and (path is None or shares.same_text(shares.full_path(path))
                     == shares.same_text(shares.full_path(waiting.path)))):
            # The question of this case is on screen: its button is pressed.
            waiting.answer(leftover)
            return self._followed(waiting, {'showing': False,
                                            'opening': waiting.path})
        if leftover is not None:
            found = self._answered_bar(path, leftover)
            if found is not None:
                return found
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
            state = {'showing': False}
            if waiting is not None and waiting.waits is not None:
                state['left_work'] = waiting.waits
            return state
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
            if box.lookingForFolder():
                return self._found_and_made(box)
            return self._create(box)
        elif action == 'open_case':
            # DP-7031. A listed case, or any version file: Open file... takes
            # one from anywhere.
            listed = {row['path'] for row in box.cases()}
            if path not in listed and not (
                    path and is_project_file_path(path)
                    and (shares.on_share(path) or Path(path).is_file())):
                raise LookupError(f'{path} is not in the list and is not a '
                                  '.foammesh file that is there')
            asked = asked_open.AskedOpen(path, leftover, read_only,
                                         take_over)
            asked.by_program = True                             # DP-9139
            return self._begun(asked,
                               lambda: box.openRequested.emit(path),
                               {'showing': False, 'opening': path})
        elif action == 'open_example':
            names = [one['name'] for one in box.examples()]
            if example not in names:
                raise LookupError(f'example is one of: {", ".join(names)}')
            return self._begun(asked_open.AskedOpen(example),
                               lambda: box.exampleRequested.emit(example),
                               {'showing': False, 'opening': example})
        return self._get_started_state(box)

    def _answered_bar(self, path, leftover) -> dict | None:
        """DP-7916. *leftover* for the changes that wait in the open case: its
        bar's button is pressed. None when *path* is another case, or the open
        one has no such bar: then it is opened as any other."""
        from foammesh.app import app
        window = self.window
        folder = getattr(app.project, 'path', None)
        if folder is None:
            return None
        file = window._fileSession()
        here = str(folder if file is None else file.path)
        if path is not None and shares.same_text(shares.full_path(path)) not in (
                shares.same_text(shares.full_path(one))
                for one in (folder, here)):
            return None
        bar = getattr(window.__dict__.get('_autosaveBars'), 'offer', None)
        found = None if bar is None else bar.answer(leftover)
        if found is not None:
            box = window._getStartedBox()
            return {'showing': box is not None and not box.isHidden(),
                    'opening': here, 'opened': True, 'left_work': found}
        if bar is not None and bar.answered is not None:
            raise PreconditionFailedError(
                f'The unsaved work of this case was already '
                f'{bar.answered["state"]}. This call changed nothing.',
                details={'path': here, 'code': 'already_answered',
                         'left_work': dict(bar.answered)})
        if path is None:
            raise PreconditionFailedError(
                'No unsaved work waits for an answer in the open case.',
                details={'path': here, 'code': 'nothing_to_answer'})
        return None

    def _create(self, box):
        made = box.projectPath()
        if made is None:
            raise LookupError(box.refusal() or 'the project folder cannot '
                              'be used')
        return self._begun(asked_open.AskedOpen(made), box._accept,
                           {'showing': False, 'creating': str(made)})

    async def _found_and_made(self, box) -> dict:
        """DP-8063. Create once a share has answered about the folder. The
        box asks it on a worker thread and Create stays off meanwhile, so the
        caller was refused with "Looking for ..." for a good folder."""
        folder = box.folder()
        typed = box.typedFolder()
        end = time.monotonic() + LOOK_SECONDS
        while True:
            if self.window._getStartedBox() is not box:
                raise LookupError('the Get started box was closed before '
                                  f'{folder} was found; no case was made')
            if box.typedFolder() != typed:
                raise LookupError('the project folder was changed in the '
                                  f'window to {box.folder()}; no case was '
                                  'made')
            if not box.lookingForFolder():
                break
            if time.monotonic() > end:
                raise LookupError(
                    f'{folder} did not answer within {LOOK_SECONDS:.0f} '
                    'seconds; no case was made. Check that its drive or '
                    'share is connected, or choose another folder')
            await asyncio.sleep(0.05)
        answer = self._create(box)
        return await answer if asyncio.iscoroutine(answer) else answer

    def _begun(self, asked, press, answer):
        """*press* the box's button and answer when its work has ended."""
        self.window.__dict__.pop('_startTask', None)
        with asked_open.during(asked):
            press()
        asked.task = self.window.__dict__.pop('_startTask', None)
        return answer if asked.task is None else self._followed(asked, answer)

    async def _followed(self, asked, answer) -> dict:
        end = time.monotonic() + FOLLOW_SECONDS
        while not asked.task.done():
            if asked.waits is not None:
                return {**answer, 'opened': False, 'left_work': asked.waits}
            # DP-8641. The box stands over the window until the case is in: an
            # open answered "not opened" beside a question named Get started.
            question = _question(self.window._getStartedBox())
            if question is not None or time.monotonic() > end:
                return {**answer, 'opened': False,
                        **({'question': question} if question else {})}
            await asyncio.sleep(0.05)
        error = (None if asked.task.cancelled() else asked.task.exception())
        if error is not None or not asked.opened:
            raise PreconditionFailedError(
                str(error or asked.refusal or 'The case was not opened.'),
                details={'path': asked.path,
                         **({'code': asked.code} if asked.code else {})}
            ) from error
        answer = {**answer, 'opened': True}
        for name in ('left_work', 'physics_preset', 'warnings'):
            if getattr(asked, name) is not None:
                answer[name] = getattr(asked, name)
        if asked.settings_refusal and asked.physics_preset is None:
            answer['settings_refusal'] = asked.settings_refusal
        return answer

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
