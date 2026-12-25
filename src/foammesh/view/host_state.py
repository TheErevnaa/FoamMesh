"""DP-7397. The state file of a tab in Erevnaa.AI.

When FoamMesh runs in a tab, ``EREVNAA_TAB_DIR`` names the folder of that tab.
``state.json`` in it says what the window holds: the open file, whether it has
unsaved changes, and what the mesher or an export is doing, with the cores it
uses. Without the variable nothing here is made.

The window is read on the GUI thread, on a timer, so ``updated`` stops when
the window hangs. The file is written on a thread of its own, so a slow or
missing folder never holds the window or a run.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from foammesh.support.tab_state import StateWriter
from foammesh.support.weak_slot import weak_slot
from foammesh.view.main_window.run_follower import (
    RUN_OPERATIONS, end_sentence, run_title, stage_of)

logger = logging.getLogger(__name__)

TAB_DIR = 'EREVNAA_TAB_DIR'
TAB_ID = 'EREVNAA_TAB_ID'

#: The window is read this often, so a run writes at most this often between
#: its start and its end.
READ_MS = 2000
#: A run with nothing new still says it is alive after this long (10 s asked).
ALIVE_SECONDS = 7.0
LABEL_LIMIT = 200

IDLE = {'state': 'idle', 'kind': None, 'label': '', 'percent': None,
        'cores': None, 'started': None}


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _short(text) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= LABEL_LIMIT else f'{text[:LABEL_LIMIT - 1]}…'


def kind_of(operation: str) -> str:
    """``mesh``, ``export``, or ``''`` for a command that is neither."""
    if operation in RUN_OPERATIONS:
        return 'mesh'
    if (operation.startswith('case.export.')
            or operation == 'mesh.canonical.export.openfoam'):
        return 'export'
    return ''


def cores_of(kind: str, operation: str, parameters: dict) -> int:
    """The cores the command will use, known before it starts."""
    if kind == 'export':
        return 1
    if parameters.get('mode') == 'serial':
        return 1
    try:
        asked = int(parameters.get('cores') or 0)
    except (TypeError, ValueError):
        asked = 0
    if asked > 0:
        return asked
    from foammesh.app import app
    from foammesh.view.engine_context import read_engine
    from foammesh.view.meshing_method import resources
    engine = ('gmsh' if operation == 'mesh.gmsh.run'
              else read_engine(app.facadeClient.checkout()))
    return resources.count(resources.current(), engine)


def outcome(kind: str, result=None, error=None) -> tuple[str, str]:
    """``(state, label)`` of a command that ended.

    Only a result that was accepted is ``finished``. A cancelled run left no
    mesh of its own, so it is ``failed`` and its label says it was cancelled.
    """
    sentence, failed, _log = end_sentence(result, error)
    accepted = (error is None and not failed
                and str(getattr(result, 'status', '')) == 'accepted'
                and 'cancelled' not in sentence)
    if kind == 'export':
        payload = getattr(result, 'payload', None)
        payload = payload if isinstance(payload, dict) else {}
        reason = error or payload.get('error') or payload.get('reason') or ''
        sentence = ('The export finished.' if accepted
                    else f'The export failed: {reason}' if str(reason)
                    else 'The export did not finish.')
    return ('finished' if accepted else 'failed'), _short(sentence)


class HostState(QObject):
    """Follows one main window and keeps its tab's ``state.json`` current."""

    _relay = Signal(object)

    def __init__(self, window, folder, tab=None):
        super().__init__(window)
        self._window = window
        self._tab = tab or None
        self._writer = StateWriter(Path(folder))
        self._file = None
        self._work = dict(IDLE)
        self._running: dict[str, str] = {}      # command id -> kind
        self._asking: set[str] = set()          # silent jobs, asked about
        self._written = None
        self._writtenAt = 0.0
        self._relay.connect(self._call)
        self._timer = QTimer(self)
        self._timer.setInterval(READ_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        QTimer.singleShot(0, self, weak_slot(self.refresh))

    # -- the open case ------------------------------------------------------ #

    def follow(self, session):
        """Follow *session*'s runs and exports; returns the undo."""
        from foammesh.core.project import Event
        bus = session.state.bus
        undo = [
            session.observe_command_lifecycle(self._begin, self._end),
            bus.subscribe(Event.JOB_STARTED, self._jobStarted),
            bus.subscribe(Event.JOB_IDLE, self._jobIdle),
        ] + [bus.subscribe(event, self._jobEnded) for event in (
            Event.JOB_FINISHED, Event.JOB_FAILED, Event.JOB_CANCELLED)]

        def release():
            while undo:
                undo.pop()()
            self._relay.emit(self._caseGone)
        return release

    # Heard on any thread; each is handed to the GUI thread.

    def _begin(self, command) -> None:
        kind = kind_of(str(command.operation))
        if kind:
            self._relay.emit(partial(self._started, command, kind))

    def _end(self, command, result=None, error=None) -> None:
        if kind_of(str(command.operation)):
            self._relay.emit(partial(
                self._ended, str(command.command_id), result, error))

    def _jobStarted(self, **payload) -> None:
        stage = stage_of(payload.get('argv'))
        if stage:
            self._relay.emit(partial(self._stage, stage))

    def _jobIdle(self, *, job_id, state='idle', **_payload) -> None:
        change = self._asking.add if state == 'idle' else self._asking.discard
        self._relay.emit(partial(change, str(job_id)))

    def _jobEnded(self, *, job_id, **_payload) -> None:
        self._relay.emit(partial(self._asking.discard, str(job_id)))

    def _call(self, function) -> None:
        try:
            function()
        except Exception:                                   # noqa: BLE001
            logger.debug('tab state', exc_info=True)

    def _started(self, command, kind: str) -> None:
        outer = not self._running
        self._running[str(command.command_id)] = kind
        if not outer:
            return
        parameters = command.parameters
        parameters = parameters if isinstance(parameters, dict) else {}
        try:
            cores = cores_of(kind, command.operation, parameters)
        except Exception:                                   # noqa: BLE001
            logger.debug('tab state: cores', exc_info=True)
            cores = None
        self._title = ('Exporting' if kind == 'export'
                       else run_title(command.operation, parameters))
        self._work = {'state': 'running', 'kind': kind, 'label': self._title,
                      'percent': None, 'cores': cores, 'started': _now()}
        self.refresh(now=True)

    def _stage(self, stage: str) -> None:
        # Its percentage is of one stage, not of the run: `percent` stays
        # unknown.
        if self._running and self._work['kind'] == 'mesh':
            self._work = dict(self._work, label=f'{self._title}: {stage}')

    def _ended(self, command_id: str, result, error) -> None:
        kind = self._running.pop(command_id, None)
        if kind is None or self._running:
            return
        state, label = outcome(kind, result, error)
        self._asking.clear()
        self._work = dict(self._work, state=state, label=label, cores=None)
        self.refresh(now=True)

    def _caseGone(self) -> None:
        self._running.clear()
        self._asking.clear()

    # -- what is written ---------------------------------------------------- #

    def _document(self) -> tuple:
        """``(file, title, unsaved)`` of the window."""
        from foammesh.app import app
        project = app.project
        if project is None:
            return None, None, False
        # DP-7867. What the title's mark and the question at Close go by: a
        # project file can also lack a mesh or a step the folder holds.
        unsaved = bool(self._window._unsaved())
        if app.isScratchCase():
            return None, 'Untitled', True
        from foammesh.core.case import project_files
        session = project_files.session_for(project.path)
        if session is not None:
            return str(session.path), session.version, unsaved
        return str(project.path), project.name(), unsaved

    def _question(self) -> str:
        """What a box on screen asks, or ``''``."""
        box = QApplication.activeModalWidget()
        if isinstance(box, QMessageBox):
            return box.text() or box.windowTitle() or 'A question is open'
        if self._asking:
            return 'The run has been silent for a while: keep waiting or stop?'
        return ''

    def state(self) -> dict:
        file, title, unsaved = self._document()
        if file != self._file:
            self._file = file
            if not self._running:             # another file: its own story
                self._work = dict(IDLE)
        work = self._work
        question = self._question()
        if question:
            work = dict(work, state='waiting', kind=work['kind'] or 'other',
                        label=_short(question))
        return {'version': 1, 'app': 'foammesh', 'pid': os.getpid(),
                'tab': self._tab, 'file': file, 'title': title,
                'unsaved': unsaved, 'work': work}

    def refresh(self, *, now: bool = False) -> None:
        """Write the state if it changed, or if a run must show it is alive."""
        try:
            clock = time.monotonic()
            if (self._running and not now
                    and clock - self._writtenAt < READ_MS / 1000 * 0.9):
                return
            state = self.state()
            if (state == self._written and self._writer.landed
                    and not (self._running
                             and clock - self._writtenAt >= ALIVE_SECONDS)):
                return
            self._written, self._writtenAt = state, clock
            self._writer.put(dict(state, updated=_now()))
        except Exception:                                   # noqa: BLE001
            logger.debug('tab state', exc_info=True)

    def close(self) -> None:
        """The window closes; the file stays."""
        self._timer.stop()
        self.stop_writing()

    def stop_writing(self) -> None:
        self._writer.stop()


def install(window) -> HostState | None:
    """The state file of *window*'s tab, or ``None`` outside a tab."""
    folder = os.environ.get(TAB_DIR, '').strip()
    if not folder:
        return None
    return HostState(window, folder, os.environ.get(TAB_ID, '').strip())
