"""A meshing run shows on the window whoever started it (DP-6454).

MEASURED on the dev build: a run started through the local API
(``workflow.run_pipeline`` or ``workflow.run_stage``) left the window's status
bar empty and the run status strip idle for the whole run. The strip, its
Cancel and the sentence a run ends with were driven only by the page code that
starts a run from its own button (``showRunStarted`` before it submits,
``showRunStatus`` when it has its result), so a run the application executed
for any other caller ran unseen.

The one place every run passes through is the facade's command lifecycle: the
session says when a queued command starts and when it ends, whether it
returned or raised (:meth:`CaseSession.observe_command_lifecycle`). This
follows that lifecycle for the meshing runs and drives the window's existing
surfaces from it -- the run status strip (running, with the stage the run is
in, and its Cancel) and the status bar -- on the GUI thread. There is no
second indicator.

A run a page started is the page's to report: the page puts its own plan on
the strip before it submits and its own verdict after, with the offers and
modals that go with them. So a command whose source is the window itself
(``gui``) is left alone here, and nothing is reported twice.
"""
from __future__ import annotations

import asyncio
import logging
from functools import partial
from pathlib import PurePath

from PySide6.QtCore import QObject, Qt, Signal

from foammesh.core.mesh.mesh_stage import step_name

from .notification_centre import say_outcome
from .run_narration import (
    describe_result, layer_warning_lines, missing_lines, moved_seed_lines,
    newest_log, warning_lines)

logger = logging.getLogger(__name__)

#: The commands that are a meshing run: the ones a page shows on the strip.
RUN_OPERATIONS = frozenset({
    'workflow.run_pipeline', 'workflow.run_stage', 'mesh.gmsh.run'})

#: What a job's command line is running, by the tool it names (only the tools
#: FoamMesh runs: the capability matrix reads a name here as a claim). The Gmsh
#: runner is a Python script; everything else is the OpenFOAM utility.
_STAGE_TOOLS = (
    'blockMesh', 'surfaceFeatures',
    'snappyHexMesh', 'checkMesh', 'decomposePar',
    'reconstructPar', 'redistributePar', 'extrudeMesh', 'createPatch',
    'renumberMesh', 'transformPoints')

#: How long the status bar keeps the sentence a run ended with, as the
#: page's own reports do.
END_MESSAGE_MS = 10000


def stage_of(argv) -> str:
    """The stage a job's command line runs, or ``''`` when it names none."""
    words = []
    for part in argv or ():
        for word in str(part).replace(';', ' ').split():
            words.append(PurePath(word.strip('\'"')).name)
    for word in words:
        if 'runner_v1' in word or word.startswith('gmsh'):
            return 'Gmsh'
    for word in words:
        for tool in _STAGE_TOOLS:
            if word == tool:
                return tool
    return ''


def run_title(operation: str, parameters) -> str:
    """The running sentence before the run has said which stage it is in."""
    parameters = parameters if isinstance(parameters, dict) else {}
    if operation == 'workflow.run_stage':
        stage = str(parameters.get('stage') or '').strip()
        return f'Running {step_name(stage)}' if stage else 'Running a meshing stage'
    if operation == 'mesh.gmsh.run':
        return 'Running Gmsh'
    return 'Running the mesher'


def _cancelled(payload: dict) -> bool:
    """Whether the run ended because it was cancelled (as the page reads it)."""
    if payload.get('cancelled') is True:
        return True
    if str((payload.get('job') or {}).get('status') or '') == 'cancelled':
        return True
    return (str(payload.get('reason') or '')
            == 'the run was cancelled before it finished')


def refused_before_start(payload: dict) -> bool:
    """DP-6487. Whether the recovery gate refused the run before anything
    started: a stage's or the pipeline's first execution's exit kind."""
    payload = payload if isinstance(payload, dict) else {}
    if str(payload.get('exit_kind') or '') == 'recovery_pending':
        return True
    jobs = [payload.get('job')]
    jobs += [(item or {}).get('job') for item in payload.get('executions') or ()
             if isinstance(item, dict)]
    return any(isinstance(job, dict)
               and str((job.get('exit') or {}).get('kind') or '')
               == 'recovery_pending' for job in jobs)


def had_started(payload: dict) -> bool:
    """DP-8977. Whether a program of the run was started, however it ended.

    A job refused before its launch, or whose program could not be found
    (126, 127), did not start one.
    """
    payload = payload if isinstance(payload, dict) else {}
    jobs = [item.get('job') for item in payload.get('executions') or ()
            if isinstance(item, dict)] or [payload.get('job')]
    return any(isinstance(job, dict)
               and job.get('transport') != 'not-started'
               and job.get('error_category') != 'launch'
               and job.get('returncode') not in (126, 127)
               and (job.get('returncode') is not None
                    or bool(job.get('transport'))
                    or job.get('status') == 'timed_out')
               for job in jobs)


def end_sentence(result=None, error=None) -> tuple[str, bool, str]:
    """``(sentence, failed, log)`` for a run that ended."""
    if isinstance(error, asyncio.CancelledError):
        return 'The run was cancelled.', False, ''
    if error is not None:
        details = getattr(error, 'details', None)
        if isinstance(details, dict) and details.get('cancelled') is True:
            # DP-6498. A run stopped before its stage began (while the case
            # was being split for parallel) ends as an error that says so.
            return 'The run was cancelled.', False, ''
        text = str(error).strip() or type(error).__name__
        return f'The run failed: {text}', True, ''
    payload = getattr(result, 'payload', None)
    payload = payload if isinstance(payload, dict) else {}
    log = newest_log(payload)
    run_id = str(payload.get('run_id') or '').strip()
    if _cancelled(payload):
        named = f'Run {run_id}' if run_id else 'The run'
        return f'{named} was cancelled.', False, log
    if str(getattr(result, 'status', '')) == 'failed':
        if refused_before_start(payload):
            # DP-6487. Nothing ran: the refusal's own sentence, alone.
            reason = str(payload.get('reason') or payload.get('error') or '')
            return (reason.strip() or 'The run was not started.'), True, log
        sentence = describe_result(payload, failed=True)
        reason = str(payload.get('reason') or payload.get('error') or '')
        reason = reason.strip()
        if reason:
            sentence = f'{sentence} {reason[0].upper()}{reason[1:]}'
            if not sentence.endswith('.'):
                sentence += '.'
        return sentence, True, log
    return describe_result(payload), False, log


class RunFollower(QObject):
    """Drives the window's run strip and status bar from the run lifecycle.

    Created on the GUI thread. The lifecycle and the job events may arrive on
    any thread; each is handed to the GUI thread through ``_relay`` (a queued
    connection when the sender is another thread, a direct call otherwise).
    """

    _relay = Signal(object)

    def __init__(self, window_getter, parent=None):
        super().__init__(parent)
        self._window_getter = window_getter
        #: command id -> (title, stage) of the run this follower is showing.
        self._shown: dict[str, list] = {}
        self._ofGmsh = False
        self._relay.connect(self._call)

    # -- what the session and the bus call --------------------------------- #

    def command_started(self, command) -> None:
        if not self._follows(command):
            return
        self._relay.emit(partial(
            self._started, str(command.command_id),
            run_title(command.operation, command.parameters)))

    def command_ended(self, command, result=None, error=None) -> None:
        if not self._follows(command):
            return
        self._relay.emit(partial(
            self._ended, str(command.command_id), result, error))

    def job_started(self, **payload) -> None:
        stage = stage_of(payload.get('argv'))
        self._ofGmsh = stage == 'Gmsh'
        if stage:
            self._relay.emit(partial(self._stage, stage, ''))

    def job_progress(self, **payload) -> None:
        progress = payload.get('progress')
        percent = None
        if isinstance(progress, dict):
            # DP-9635. A line of Gmsh counts one of its many small steps; the
            # report every few seconds says how much of the run is done. Shown
            # in turn, the number went 50, 35, 15, 50, 35.
            if not self._ofGmsh:
                percent = progress.get('percent')
        elif payload.get('fraction') is not None:
            try:
                percent = float(payload['fraction']) * 100.0
            except (TypeError, ValueError):
                percent = None
        if percent is None:
            return
        try:
            done = f'{float(percent):.0f}%'
        except (TypeError, ValueError):
            return
        self._relay.emit(partial(self._stage, None, done))

    # -- on the GUI thread ------------------------------------------------- #

    @staticmethod
    def _follows(command) -> bool:
        if getattr(command, 'operation', '') not in RUN_OPERATIONS:
            return False
        source = getattr(command, 'source', None)
        source = getattr(source, 'value', source)
        # A page that starts a run reports it itself (see the module note).
        return source != 'gui'

    def _call(self, function) -> None:
        try:
            function()
        except RuntimeError:            # the window is being torn down
            logger.debug('run follower: window gone', exc_info=True)

    def _window(self):
        try:
            return self._window_getter()
        except RuntimeError:
            return None

    def _started(self, command_id: str, title: str) -> None:
        if self._shown:
            # A run started inside a run this is showing: the outer one is
            # what the strip is about.
            self._shown[command_id] = None
            return
        self._shown[command_id] = [title, '', '']
        self._show(title)

    def _stage(self, stage, done) -> None:
        current = next((item for item in self._shown.values() if item), None)
        if current is None:
            return
        if stage is not None:
            current[1], current[2] = stage, ''
        if done:
            current[2] = done
        title, stage, done = current
        text = f'{title}: {stage}' if stage else title
        if done:
            text = f'{text} · {done}'
        self._show(text)

    def _show(self, text: str) -> None:
        window = self._window()
        if window is None:
            return
        strip = getattr(window, '_runStatusStrip', None)
        if getattr(strip, 'state', '') == 'cancelling':
            # The user pressed Cancel; the strip says so until the run ends.
            return
        sentence = f'{text}…'
        window.showRunStarted(sentence)
        window.statusBar().showMessage(sentence)

    def _ended(self, command_id: str, result, error) -> None:
        shown = self._shown.pop(command_id, None)
        if shown is None:
            return
        if self._shown:
            # The outer run ended while an inner one was still recorded.
            self._shown.clear()
        sentence, failed, log = end_sentence(result, error)
        window = self._window()
        if window is None:
            return
        # DP-6483. A run stopped at Max global cells said so only in its
        # answer and on a tooltip; the sentence goes to the Console, whole.
        # DP-8077. So do the ones about the region points, and after a run
        # that failed too: a point in the wrong place may be why it did.
        if error is None:
            from foammesh.core import display_unit
            from .session_activity import _console_append
            payload = getattr(result, 'payload', None)
            for line in (warning_lines(payload)
                         + layer_warning_lines(payload)
                         + moved_seed_lines(payload)         # DP-9187
                         + missing_lines(payload)):
                _console_append(window, display_unit.in_text(line))
        window.showRunStatus(sentence, failed=failed, log=log)
        say_outcome(window.statusBar(), sentence, END_MESSAGE_MS)


class RunningStage(QObject):
    """Opens the outline row of the stage a meshing run is in (DP-6664).

    MEASURED on the packaged 1.1.12 build, driven over the local API: a run's
    record is written when the run ends, so while it ran the row of the
    stage it was on read locked ("Base grid opens once Domain & regions is
    finished.") and neither a person nor `window.navigate` could open it.
    The executor names each stage it starts (`operation.started`,
    `workflow.pipeline.<stage>`; a Gmsh run is one job); while a run is in
    flight, whoever started it, the engine branch holds that stage's row
    open, and lets it go when the last run ends.
    """

    _relay = Signal(object)

    def __init__(self, window_getter, parent=None):
        super().__init__(parent)
        self._window_getter = window_getter
        self._runs: set[str] = set()
        # Queued, even on the window's own thread: the executor announces a
        # stage from inside the run's call, and the outline repaint makes
        # facade calls of its own, which clear the event identity of the
        # context they run in. Run there, they cleared the run's 'rest'
        # identity before the stage's job copied it, and the Console dropped
        # every line of the run as not the API's (measured, 0 lines).
        self._relay.connect(self._call, Qt.ConnectionType.QueuedConnection)

    def command_started(self, command) -> None:
        if getattr(command, 'operation', '') in RUN_OPERATIONS:
            self._relay.emit(partial(self._begun, str(command.command_id)))

    def command_ended(self, command, result=None, error=None) -> None:
        if getattr(command, 'operation', '') in RUN_OPERATIONS:
            self._relay.emit(partial(self._ended, str(command.command_id)))

    def operation_started(self, **payload) -> None:
        operation = str(payload.get('operation') or '')
        if operation:
            self._relay.emit(partial(self._stage, operation))

    def _call(self, function) -> None:
        try:
            function()
        except RuntimeError:            # the window is being torn down
            logger.debug('running stage: window gone', exc_info=True)

    def _branch(self):
        try:
            window = self._window_getter()
        except RuntimeError:
            return None
        method = getattr(getattr(window, '_stepManager', None),
                         '_methodBranch', None)
        branch = getattr(method, 'branch', None)
        return branch if hasattr(branch, 'setRunningOperation') else None

    def _begun(self, command_id: str) -> None:
        self._runs.add(command_id)
        self.tell_meters(True)

    def tell_meters(self, running: bool) -> None:
        """While a mesher runs the title bar's meters read WSL from inside
        (Plan 57)."""
        try:
            window = self._window_getter()
        except RuntimeError:
            return
        meters = getattr(window, '_resourceMeters', None)
        if meters is not None:
            meters.setRunning(running)

    def _stage(self, operation: str) -> None:
        if not self._runs:
            return
        branch = self._branch()
        if branch is not None:
            branch.setRunningOperation(operation)

    def _ended(self, command_id: str) -> None:
        self._runs.discard(command_id)
        if self._runs:
            return
        self.tell_meters(False)
        branch = self._branch()
        if branch is not None:
            branch.setRunningOperation('')


def install_run_follower(session, window_getter):
    """Follow *session*'s meshing runs on the window; returns the undo."""
    from foammesh.core.project import Event

    follower = RunFollower(window_getter)
    running = RunningStage(window_getter)
    undo = [
        session.observe_command_lifecycle(
            follower.command_started, follower.command_ended),
        session.state.bus.subscribe(Event.JOB_STARTED, follower.job_started),
        session.state.bus.subscribe(Event.JOB_PROGRESS, follower.job_progress),
        session.observe_command_lifecycle(
            running.command_started, running.command_ended),
        session.state.bus.subscribe(
            Event.OPERATION_STARTED, running.operation_started),
    ]

    def release():
        for forget in undo:
            try:
                forget()
            except Exception:                               # noqa: BLE001
                logger.debug('run follower release', exc_info=True)
        undo.clear()
        try:
            running.tell_meters(False)
        except RuntimeError:            # the window is being torn down
            pass
        follower.deleteLater()
        running.deleteLater()

    release.follower = follower
    release.running = running
    return release
