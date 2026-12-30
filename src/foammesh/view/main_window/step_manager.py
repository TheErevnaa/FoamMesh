#!/usr/bin/env python
# -*- coding: utf-8 -*-

import asyncio
import logging
import math
from contextlib import contextmanager, nullcontext
from enum import Enum, auto
from functools import partial
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Signal
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLabel, QMenu, QMessageBox, QPushButton, QToolButton, QWidget)

import qasync

from foammesh.app import app
from foammesh.core import display_unit
from foammesh.core.case import ExternalMeshSummary, WorkflowMode
from foammesh.core.engine.registry import ENGINE_REGISTRY
from foammesh.core.facade.errors import PreconditionFailedError
from foammesh.core.gmsh.left_out import asked_before_a_run
from foammesh.core.jobs import pipeline_cancel
from foammesh.core.mesh.mesh_stage import STEP_NAMES, step_name
from foammesh.core.naming import humanise_option
from foammesh.core.project import Event
from foammesh.core.run_result import (
    KEPT_FROM_STOPPED, RunResultHandle, _finished_at, kept_result,
    stage_result)
from foammesh.db.configurations_schema import Step
from foammesh.view import closed_case
from foammesh.view.engine_context import engine_context, read_engine
from foammesh.view.step_page import StepPage, clear_stage_once
from foammesh.view.geometry.geometry_page import GeometryPage
from foammesh.view.geometry.repair_page import GeometryRepairPage
from foammesh.view.export.export_page import ExportPage
from .retired_step_page import RetiredStepPage
from .external_mesh_page import ExternalMeshPage
from .empty_case_page import EmptyCasePage
from .meshing_method_branch import (
    DEFAULT_PROCEED, HOSTED_TASKS, METHOD_TOKEN, TASK_TOKEN_PREFIX,
    MeshingMethodBranch, how_to_mesh_again, owning_row, row_tasks,
    step_to_mesh_again,
    substep_tasks)
from widgets.async_message_box import AsyncMessageBox
from foammesh.view.facade_client import (
    FailedResult, NoOpenCaseError, query, shows_undone, submit)
from foammesh.core.quality.asked_for import wrong_of_run
from foammesh.view.outside_task import say

from .one_command import one_command
from .run_narration import (cell_limit_warnings, describe_cancellation,
                            describe_start, layer_warning_lines,
                            missing_lines, moved_seed_lines,
                            refinement_notes, region_warnings,
                            show_run_verdict, warning_lines)
from .run_follower import had_started, refused_before_start
from widgets import async_message_box as messages
from foammesh.support.tasks import spawn
from foammesh.view.configuration_read import configuration_view


logger = logging.getLogger(__name__)


async def record_transition(branch, task_id: str, transition: str) -> None:
    """Send one lifecycle transition and wait for it to land.

    DP-253. `_on_task_transition` schedules the write and returns before the
    facade has taken it (C31-12), so every settle below it read the task
    state from before its own transition, answered "not accepted" and stopped
    the press without a word. MEASURED on the guided walk, `pipe` for Gmsh:
    the press on `3. Preparation` accepted the task hosted there, refused to
    move, said nothing, and the screenshot taken afterwards shows the row it
    would not open already unlocked -- the write landed just after the press
    gave up.

    A branch that offers no awaitable transition is a stand-in with no facade
    behind it, and `submit` runs the write synchronously there, so the state
    it reports next is already the new one.
    """
    recorder = getattr(branch, 'record_transition_async', None)
    if recorder is None:
        branch._on_task_transition(task_id, transition)
        return
    await recorder(task_id, transition)


async def commit_page_edits(page, branch=None, *, rows=True) -> bool:
    """Write what the page is holding, and wait to be told whether it landed.

    DP-254. The press used to call `page.apply()` and read `is_dirty` on the
    very next line. `apply` is a button handler whose patch C31-12 made a
    scheduled write, so the flag it read was still the one from before its
    own press: the press returned in silence, on a page whose edits were
    about to be accepted. MEASURED on the guided walk, `pipe` for Gmsh: the
    press on `4. Global sizing`, with ten of ten fields authored by the walk,
    did nothing, said nothing and left the reader on that row.

    A page that offers `save` is awaited, because that is the same write with
    an answer (DP-227). A stand-in with only `apply` has no facade behind it,
    `submit` runs its write synchronously, and the flag it reports next is
    already the new one.

    Plan 37 UF3 DP-1034/DP-1035. Landing the patch is not the end of the
    save: the page announces it with `updateRequested`, and the branch
    answers with a scheduled `configure` that nobody awaited, so the settle
    after this read the task as still PASSED and moved on without meshing.
    The table rows the page hosts are writes of their own, also scheduled.
    So this waits for the page's row writes first (a refused one stops the
    press, the table has said why), then the page's own patch, then every
    transition those sent -- and only then does the press read a state.

    DP-7870. A refusal is said on the page too. MEASURED live: a row changed
    here and by a connected program was refused with a general status line;
    the page kept what had been changed to itself, counted it as said, and
    the next press stored over it.

    ``rows`` False leaves a form open on a locked step as it is (DP-7944).
    """
    if hasattr(page, 'last_save_refusal'):
        page.last_save_refusal = ''
    saved = await _write_page_edits(page, rows=rows)
    reason = str(getattr(page, 'last_save_refusal', '') or '').strip()
    if not saved:
        tell = getattr(page, 'tellFailure', None)
        if reason and callable(tell):
            tell(page.tr('Not saved'), reason)
        return False
    clear = getattr(page, 'clearFailure', None)
    if callable(clear):
        clear()
    landed = getattr(branch, 'transitions_landed', None)
    if landed is not None:
        await landed()
    return True


async def _write_page_edits(page, *, rows=True) -> bool:
    settle_children = getattr(page, 'settle_child_writes', None)
    if rows and settle_children is not None and not await settle_children():
        return False
    if getattr(page, 'is_dirty', False):
        saver = getattr(page, 'save', None)
        if saver is None:
            page.apply()
            if getattr(page, 'is_dirty', False):
                return False
        elif not await saver():
            return False
    return True


def _with_reason(sentence: str, reason) -> str:
    """*sentence*, then why, on the one line the status bar has. The bell
    keeps the whole of it."""
    return ' '.join(f'{sentence} {reason or ""}'.split())



def _one_press_at_a_time(press):
    """Let a second press of the same control join the first one.

    Plan 37 UF3 DP-1034. DP-240's guard holds the controls dead once a run
    starts, but the save and the transitions before it are awaited too, and a
    second press in that window started a second save, a second configure and
    then a second run of the same stage. A press that arrives while one is in
    flight now waits for that one and does nothing of its own: it is the same
    request, made twice.
    """
    import asyncio
    import functools

    @functools.wraps(press)
    async def shared(self, *args, **kwargs):
        request = self.__dict__.get('_proceedRequest')
        if request is not None and not request.done():
            await asyncio.shield(request)
            return None
        request = asyncio.ensure_future(press(self, *args, **kwargs))
        self.__dict__['_proceedRequest'] = request
        try:
            return await request
        finally:
            if self.__dict__.get('_proceedRequest') is request:
                self.__dict__['_proceedRequest'] = None

    return shared


def unpublished_mesh_reason(payload: dict) -> str:
    """Why an accepted run left no ``constant/polyMesh``, or '' if it did not.

    DP-483. Only a publication that *failed* counts. A run that published
    nothing by design -- an SU2-only target -- records ``skipped`` and has
    nothing to apologise for.

    DP-7580. A run for OpenFOAM that could publish none counts too: it said
    "completed", and why there was no OpenFOAM mesh was nowhere on screen.
    """
    publication = (payload or {}).get('publication') or {}
    if (publication.get('status') != 'failed'
            and not publication.get('openfoam_wanted')):
        return ''
    return str(publication.get('reason') or '').strip() or (
        'The mesh could not be written as an OpenFOAM polyMesh.')

class ButtonID(Enum):
    CANCEL  = auto()
    UNLOCK  = auto()


class StepControlButtons(QObject):
    """The footer's Cancel and Unlock.

    Plan 43 D1 (DP-2260). `Next` and `Finish all steps` walked the legacy
    numeric steps; the wizard bar's Proceed replaced them and they were
    already hidden wherever it exists. Cancel stops a running pipeline and
    Unlock is pressed by the Geometry page's `Edit geometry` control, so both
    stay.
    """

    cancelButtonClicked = Signal()
    unlockButtonClicked = Signal()
    #: DP-9245. The footer's Cancel came on screen, or left it.
    cancelShown = Signal(bool)

    def __init__(self, ui):
        super().__init__()

        self._cancelClicked = False

        self._buttons = {
            ButtonID.CANCEL:    ui.finishCancel,
            ButtonID.UNLOCK:    ui.unlock
        }

        ui.finishCancel.clicked.connect(self._onCancelButtonClicked)
        ui.unlock.clicked.connect(self.unlockButtonClicked)
        ui.finishCancel.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide):
            self.cancelShown.emit(event.type() == QEvent.Type.Show)
        return False

    def isCancelClicked(self):
        return self._cancelClicked

    def _restoreCancel(self) -> None:
        """Put Cancel back to the word it had before it was pressed."""
        text = getattr(self, '_cancelText', None)
        if text is not None:
            self._buttons[ButtonID.CANCEL].setText(text)
            self._cancelText = None

    def showButton(self, id_, enabled=True):
        self._cancelClicked = False
        self._restoreCancel()

        for i, button in self._buttons.items():
            if i == id_:
                button.show()
                button.setEnabled(enabled)
            else:
                button.hide()

    def hideAll(self):
        self._cancelClicked = False
        self._restoreCancel()
        for button in self._buttons.values():
            button.hide()

    def offerCancelAgain(self) -> None:
        """DP-7520. The run goes on, so Cancel can be pressed again."""
        self._cancelClicked = False
        self._restoreCancel()
        self._buttons[ButtonID.CANCEL].setEnabled(True)

    def _onCancelButtonClicked(self):
        self._cancelClicked = True
        # Plan 37 UF20 follow-up, MEASURED live (BUDGETS.md section 3): the
        # footer Cancel on a Gmsh run stayed enabled and nothing read
        # "cancelling" until the run had ended, 2.42 s later (budget 1 s).
        # Taken at once, and painted before the cancel is sent.
        button = self._buttons[ButtonID.CANCEL]
        if getattr(self, '_cancelText', None) is None:
            self._cancelText = button.text()
        button.setEnabled(False)
        button.setText(self.tr('Cancelling…'))
        if button.isVisible():
            button.repaint()
        self.cancelButtonClicked.emit()


def _geometry_item_lock() -> str | None:
    """DP-6730. The later step that holds the geometry, read from the open
    case, or ``None`` (no case, nothing locked)."""
    try:
        from foammesh.core.facade.facade import item_lock_task
        return item_lock_task(app.facadeClient.session(), 'geometry')
    except Exception:                                        # noqa: BLE001
        return None


def _casePath():
    return getattr(getattr(app, 'project', None), 'path', None)


def _runHeld() -> bool:
    """DP-7519. A run of the open case goes on, between two of its programs
    as well, whoever started it."""
    path = _casePath()
    return path is not None and pipeline_cancel.current(path) is not None


def _puttingBack() -> str:
    """DP-9000. An Undo, a Redo or a Restore is under way, or ''."""
    from foammesh.core.facade.typed_values import putting_back
    try:
        return putting_back(app.facadeClient.session())
    except Exception:                                        # noqa: BLE001
        return ''


def _drop_stayed(manager) -> None:
    """DP-8236. The next press answers anew: the reason of the one before
    stood on the status line of the step it then opened."""
    line = getattr(manager, '_stayedLine', '')
    manager._stayedLine = ''
    bar = manager._ui.statusbar
    if line and bar.currentMessage() == bar.shortened(
            display_unit.in_text(line)):                   # as it is shown
        bar.clearMessage()


class StepManager(QObject):
    displayStepChanged = Signal(Step)
    workingStepChanged = Signal(Step)
    batchStarted = Signal()
    #: DP-9245. The footer's Cancel came on screen, or left it.
    footerCancelShown = Signal(bool)
    batchStopped = Signal()
    #: DP-5711. The panel moved to another row (a step or a branch task).
    routeEntered = Signal()
    #: A case was opened or closed (Plan 57).
    caseOpenChanged = Signal(bool)
    #: DP-7867. What `hasUnsavedEdits` answers may have changed.
    editsChanged = Signal()

    def __init__(self, navigation, ui):
        super().__init__()

        self._ui = ui
        self._navigation = navigation
        self._workingStep = Step.NONE
        self._contentStack = ui.content
        self._buttons = StepControlButtons(ui)
        self._contentPages = {}
        self._scenePage = ui.sceneSidebarPage
        self._externalMeshPage = ExternalMeshPage(self._contentStack)
        self._contentStack.addWidget(self._externalMeshPage)
        self._emptyCasePage = EmptyCasePage(
            self._contentStack
            if isinstance(self._contentStack, QWidget) else None)
        self._emptyCasePage.setObjectName('emptyCaseRegionBPage')
        # DP-2702: the settings column titles itself from the page; without a
        # window title it fell back to the object name.
        self._emptyCasePage.setWindowTitle(self.tr('Get started'))
        self._emptyCasePage.setAccessibleName(
            self.tr('Shown when no case is open'))
        self._contentStack.addWidget(self._emptyCasePage)

        self._batchRunning = False
        # DP-5711. The first load opens a case, so it resumes where work
        # stopped (cleared by that load, set again by `unload`).
        self._resumeOnOpen = True
        # Plan 40 UXA8 (#27). Whether a case is open. With none, the footer
        # and the Geometry page's Import and Add have nothing to act on.
        self._caseOpen = False
        self._externalMeshMode = False
        # DP-464. Which step the content panel is actually showing, so that a
        # lock taken on the way in can be reconsidered without navigating.
        self._displayedStep = None
        # DP-240. Whether a press of Proceed that runs a stage is in flight.
        self._proceedBusy = False
        self._sceneVisible = False
        # R195. Routes, not widgets: `(widget, branch token or None)`.
        # Every task inside an engine branch is served by the one branch
        # widget with a different form selected in it, so a history of
        # widgets recorded nine visited Gmsh tasks as a single entry.
        self._routeHistory = []
        # R149. Every route into the content panel awaits the page it is
        # opening, and two clicks in quick succession interleaved: clicking
        # 4. Meshing Method and then 3. Region left the outline on Region and
        # the panel on Meshing Method, because the first navigation resumed
        # after the second had finished and set the stack last. A navigation
        # claims this counter on entry and gives up the moment another one
        # claims it.
        self._routeGeneration = 0
        self._methodProceedConnected = False
        # The legacy StepPage behind the branch widget on screen, so that
        # leaving the node can still save it.
        self._branchPage = None
        self._branchWidget = None

        self._pages = {
            Step.NONE: StepPage(ui, None),
            Step.GEOMETRY: GeometryPage(ui),
            Step.GEOMETRY_REPAIR: GeometryRepairPage(ui),
            # Plan 43 D1 (DP-2260). The five snappy step pages were replaced
            # by the guided `snappy.*` task pages; what the step machinery
            # still asks of them is answered by the stand-ins.
            Step.REGION: RetiredStepPage(ui, Step.REGION),
            Step.BASE_GRID: RetiredStepPage(ui, Step.BASE_GRID),
            Step.CASTELLATION: RetiredStepPage(ui, Step.CASTELLATION),
            Step.SNAP: RetiredStepPage(ui, Step.SNAP),
            Step.BOUNDARY_LAYER: RetiredStepPage(ui, Step.BOUNDARY_LAYER),
            Step.EXPORT: ExportPage(ui),
        }

        # The visible workflow is token-routed after Meshing Method.
        #
        # Plan 30 WP-09 / F-17. This is where a hand-written table used to map
        # six snappy task ids onto Designer widgets, so those six tasks were
        # routed here and skipped by `EngineBranchView._rebuild`: two page
        # systems, two refresh paths and two Run idioms for one workflow, and
        # a table that had to be kept in step with the engine's workflow
        # descriptor by hand. Every task both engines declare now has a
        # registry page (`SNAPPY_TASK_PAGES`, `GMSH_TASK_PAGES`), and the
        # branch is the one thing that routes them.
        self._methodBranch = MeshingMethodBranch(
            ui, navigation, lambda: getattr(app, 'facadeClient', None),
            parent=self)
        # Plan 30 F-03. One finisher, one route. The branch still asks by
        # engine id because that is what the page it is on knows; what it gets
        # back is the same function every time.
        self._methodBranch.pipeline_runners = {
            engine_id: partial(self._finishPipeline, engine_id)
            for engine_id in ENGINE_REGISTRY.ids()
        }
        # DP-256. A single stage run from a branch row is the same run as a
        # single stage run from the legacy page, and only the legacy page
        # wrote the dictionaries it meshes from. The rule for which engines
        # need them and the domain they are written over both live here, so
        # the branch is handed the finished act rather than a second copy of
        # the rule.
        # Plan 54 W1 (decision 3). Every stage run first records this
        # machine's mode and cores in the case, so the writer is handed for
        # every engine; only the engines that mesh from dictionaries write
        # them too.
        self._methodBranch.stage_dictionaries = {
            engine_id: partial(self._prepareStageRun, engine_id)
            for engine_id in ENGINE_REGISTRY.ids()
        }
        self._methodBranch.pageRequested.connect(self._showBranchPage)
        # DP-7850. A run this window did not start is heard of here.
        rowsSynced = getattr(self._methodBranch, 'rowsSynced', None)
        if rowsSynced is not None:
            rowsSynced.connect(self._openPassedPreparation)
        # DP-1084. A lock that changes under a shown legacy page reaches it.
        locksChanged = getattr(self._methodBranch, 'resultLocksChanged', None)
        if locksChanged is not None:
            locksChanged.connect(self.refreshResultLock)
        for holder in (self._methodBranch, self._pages[Step.GEOMETRY_REPAIR]):
            changed = getattr(holder, 'editsChanged', None)
            if changed is not None:
                changed.connect(self.editsChanged)
        # DP-8017. What the press does depends on what is typed on the page.
        self.editsChanged.connect(self._updateWizardActions)
        # R104/R162. See `_acceptExportTask`: an export that succeeded is the
        # event that finishes the workflow, and it was going nowhere.
        exported = getattr(self._pages[Step.EXPORT], 'exported', None)
        if exported is not None:
            exported.connect(self._acceptExportTask)
        if hasattr(ui, 'wizardBackButton'):
            ui.wizardBackButton.clicked.connect(self._wizardBack)
            ui.wizardProceedButton.clicked.connect(self._wizardProceed)
            more = getattr(ui, 'wizardProceedMore', None)
            if more is not None:
                menu = QMenu(more)
                menu.setObjectName('wizardProceedMenu')
                menu.setToolTipsVisible(True)
                menu.aboutToShow.connect(self._fillFooterMenu)
                more.setMenu(menu)

        self._installPrerequisiteBanner()
        self._connectSignalsSlots()

    #: Steps whose settings only mean anything once an engine has been chosen.
    #:
    #: A1. Base Grid is snappy's, and the wizard walked straight into it with
    #: the engine still unselected; the only thing that ever said so was a
    #: refusal from `Generate`, after the page had been filled in. On the Gmsh
    #: run the page is not part of the pipeline at all.
    #:
    #: R52. Which engine each of those steps belongs to, so the wizard can
    #: walk past the ones this run will never reach. A step absent from the
    #: map is common ground and belongs to every engine.
    _STEP_ENGINE = {
        Step.BASE_GRID: 'snappy',
        Step.CASTELLATION: 'snappy',
        Step.SNAP: 'snappy',
        Step.BOUNDARY_LAYER: 'snappy',
    }

    _ENGINE_SPECIFIC_STEPS = frozenset(_STEP_ENGINE)

    def _installPrerequisiteBanner(self):
        """A line above the content that says why a page cannot be used yet."""
        layout = getattr(self._ui, 'verticalLayout_2', None)
        owner = getattr(self._contentStack, 'parentWidget', None)
        parent = owner() if callable(owner) else None
        if parent is None or not hasattr(layout, 'insertWidget'):
            self._prerequisiteBanner = None
            return
        banner = QLabel(parent)
        banner.setObjectName('stepPrerequisiteBanner')
        banner.setWordWrap(True)
        banner.setTextFormat(Qt.TextFormat.RichText)
        banner.setOpenExternalLinks(False)
        banner.setVisible(False)
        banner.linkActivated.connect(self._onBannerLink)
        layout.insertWidget(0, banner)
        self._prerequisiteBanner = banner

    def _engineId(self) -> str:
        """The engine this case is committed to, or '' when it cannot be read.

        R52. '' is not 'unselected': one means the probe had no answer, and
        neither the banner nor the wizard walk may act on that.
        """
        try:
            return read_engine(configuration_view(app.facadeClient))
        except Exception:                                    # noqa: BLE001
            # No case, no engine question -- and never block on a probe that
            # could not answer.
            return ''

    def _engineChosen(self) -> bool:
        return self._engineId() != 'unselected'

    def _onBannerLink(self, link: str) -> None:
        link = str(link or '')
        if link.startswith('#unlock:'):
            branch = self._methodBranch.branch
            step_id = link[len('#unlock:'):]
            if step_id in StepManager._SETUP_STEP_IDS.values():
                # DP-6114. Released by `refreshStepLocks` once it lands.
                if branch is not None:
                    StepManager._rereadLocksWhenLanded(self, branch)
            if branch is not None:
                if getattr(self, '_unlockConfirmed', False):
                    # DP-6735. The page's chip already asked, inline.
                    branch.requestUnlock(step_id, confirmed=True)
                else:
                    branch.requestUnlock(step_id)
            else:
                self._requestSetupUnlock(step_id)
            return

    def _rereadLocksWhenLanded(self, branch) -> None:
        """Read the case's locks back once the branch's unlock lands.

        DP-6662. MEASURED live 2026-12-05 on the Straight pipe example
        standing at Mesh setup with no engine committed: Geometry > Edit
        geometry... > "Unlock and discard" released the case lock, but the
        page still read Locked. The window re-read the locks only on the
        branch's ``resultLocksChanged``, and a branch with no engine reads
        its own locks under ``unselected`` and never sees one go. The
        branch's ``taskChanged`` says the unlock landed; the locks are read
        here then, under the engine id they are stored by.
        """
        if getattr(self, '_setupUnlockWatch', None) is branch:
            return

        def landed(_task_id=None) -> None:
            self._setupUnlockWatch = None
            try:
                branch.taskChanged.disconnect(landed)
            except (RuntimeError, TypeError):
                pass
            self.refreshResultLock()
            paint = getattr(self, '_paintSetupRows', None)
            if callable(paint):
                paint()

        changed = getattr(branch, 'taskChanged', None)
        if changed is None:
            return
        changed.connect(landed)
        self._setupUnlockWatch = branch

    def _resultLockedTask(self, step) -> str | None:
        """The task a legacy snappy page stands for, when its result is locked.

        Plan 37 UF5 DP-1043. The branch pages make themselves read-only;
        the legacy step pages are Designer forms that know nothing of the
        lock, so the banner above them says it -- and the facade refuses
        their save either way (DP-1040).
        """
        setup_id = StepManager._SETUP_STEP_IDS.get(step)
        if setup_id is not None:
            # Plan 43 LY9. Geometry and Preparation are finished by Proceed
            # like every other step, and locked with it.
            if setup_id in getattr(self, '_lockedStepIds', ()):
                return setup_id
            # DP-6730. A later step that holds the geometry locks the page
            # too: the facade refuses its edits all the same.
            return (_geometry_item_lock() if step == Step.GEOMETRY
                    else None)
        task_id = self._SNAPPY_STEP_TASKS.get(step)
        branch = self._methodBranch.branch
        if task_id is None or branch is None or branch.engine_id != 'snappy':
            return None
        locked = getattr(branch, 'resultLocked', None)
        try:
            return task_id if callable(locked) and locked(task_id) else None
        except Exception:                                    # noqa: BLE001
            return None

    def _updatePrerequisiteBanner(self, step) -> None:
        banner = getattr(self, '_prerequisiteBanner', None)
        if banner is None:
            return
        # Plan 54 R5. Every case has a mesher (an old case without one is
        # asked for it once, on open), so no page waits on "pick one on Mesh
        # setup" any more.
        blocked = False
        locked = self._resultLockedTask(step)
        if locked:
            banner.setText(self.tr(
                'Locked: this step is finished and its settings are '
                'protected, so the mesh always matches them. Unlocking '
                'deletes the mesh and the quality results, if there are any; '
                'later steps keep their values but go back to not done. '
                '<a href="#unlock:{0}">Unlock and discard later '
                'results…</a>').format(locked))
        banner.setVisible(bool(blocked or locked))
        self._applyResultLock(step, bool(locked))

    def _applyResultLock(self, step, locked: bool) -> None:
        """Plan 37 UF5 DP-1063. A locked legacy page is read-only, not only
        captioned: its editors -- the Domain & Regions seed, which the
        viewport drags -- would otherwise open, take a placement and have the
        save refused. Only what this lock disabled is enabled again."""
        page = (getattr(self, '_pages', None) or {}).get(step)
        if page is None or not hasattr(page, 'lock'):
            return
        held = getattr(self, '_resultLockedPages', None)
        if held is None:
            held = self._resultLockedPages = set()
        if locked:
            page.lock()
            held.add(step)
        elif step in held:
            held.discard(step)
            stepLockHeld = getattr(self, '_stepLockHeld', None)
            if not (callable(stepLockHeld) and stepLockHeld(step)):
                page.unlock()

    # -- Plan 43 LY9: the completion lock --------------------------------- #

    #: The steps that are not engine tasks, and the ids the lock knows them by.
    _SETUP_STEP_IDS = {Step.GEOMETRY: 'setup.geometry',
                       Step.GEOMETRY_REPAIR: 'setup.preparation'}

    #: The locked step ids last read from the case (steps, not only tasks).
    _lockedStepIds: frozenset = frozenset()

    #: DP-8840. The setup steps the walk last knew locked, and whether the
    #: last unlock was asked for outside the window.
    _setupLocksHeld: frozenset = frozenset()
    unlockedFromOutside = False

    def _lockEngineId(self) -> str:
        """The engine id a lock request is sent under.

        The setup steps belong to the case; any engine's store reads and
        writes the same file. Plan 54 R5: every new case has a mesher; only
        an old case not yet answered (decision 12) has none, and ``snappy``
        stands in for it until the open prompt is answered.
        """
        engine = self._engineId()
        return engine if engine not in ('', 'unselected') else 'snappy'

    def refreshStepLocks(self, *, moveWalk: bool = True) -> None:
        """Read which steps are locked and tell the outline and the ribbon."""
        client = getattr(app, 'facadeClient', None)
        ids = ()
        try:
            payload = query(client, 'mesh.workflow.task_state',
                            {'engine_id': self._lockEngineId()}).payload or {}
            ids = tuple((payload.get('state') or {}).get('locked_steps') or ())
        except Exception:                                    # noqa: BLE001
            logger.debug('the step locks could not be read', exc_info=True)
            return              # DP-8840: not read is not unlocked
        self._lockedStepIds = frozenset(ids)
        if moveWalk:
            self._releaseUnlockedSetupSteps()
        steps, tokens = set(), set()
        by_task = {task: step for step, task in self._SNAPPY_STEP_TASKS.items()}
        by_setup = {value: key for key, value in self._SETUP_STEP_IDS.items()}
        for step_id in ids:
            if step_id in by_setup:
                steps.add(by_setup[step_id])
            elif step_id.startswith('setup.'):
                # Plan 54 R5. `setup.mesh_setup` is an old case's lock of a
                # step that is gone; it paints nothing.
                continue
            else:
                tokens.add(TASK_TOKEN_PREFIX + step_id)
                if step_id in by_task:
                    steps.add(by_task[step_id])
        # DP-8080. The page is locked by a later step as well (DP-6730), so
        # its tab says so.
        if _geometry_item_lock():
            steps.add(Step.GEOMETRY)
        tokens = self._wholeRowTokens(tokens)
        setter = getattr(self._navigation, 'setLockedRows', None)
        if callable(setter):
            setter(steps=steps, tokens=tokens)

    def holdPageWarmUp(self, held) -> None:
        """DP-7380. Ask *held* before a step page is built ahead of need."""
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        if branch is not None:
            branch.pageWarmUpHeld = held

    def _wholeRowTokens(self, tokens: set) -> set:
        """Keep a row's padlock only when every task of the row is settled.

        Plan 50 IP25 (DP-6382). Proceed locks the row's own task; the tasks
        the same press settled are accepted (and result-locked) rather than
        locked. With Surface features, Castellation and Snap on one row, a
        case whose features were locked and whose castellation never ran
        drew the Refinement row padlocked over work still to do. A required
        member counts when it is locked or accepted; an optional one nobody
        used does not hold the padlock back.
        """
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        accepted = getattr(branch, 'is_accepted', None)
        if not callable(accepted):
            return tokens
        engine_id = str(getattr(branch, 'engine_id', '') or '')
        optional = {
            str(task.get('task_id') or '')
            for task in (getattr(branch, 'workflow_tasks', ()) or ())
            if task.get('optional')}
        kept = set()
        for token in tokens:
            task_id = (token[len(TASK_TOKEN_PREFIX):]
                       if token.startswith(TASK_TOKEN_PREFIX) else '')
            members = row_tasks(engine_id, task_id) if task_id else ()
            try:
                whole = all(
                    member in self._lockedStepIds or member in optional
                    or accepted(member) for member in members[1:])
            except Exception:                                # noqa: BLE001
                whole = True
            if whole:
                kept.add(token)
        return kept

    def _releaseUnlockedSetupSteps(self) -> None:
        """Move the walk back to a setup step whose case lock was released.

        DP-6114. The page had two locks: the case's (``setup.geometry``) and
        the walk's (a step before the working step stays shut). Unlocking
        released the first only, so Geometry still read Locked, with the
        footer's Unlock under it, after "Edit geometry…" Yes. Everything
        after the step went back to not done in the case; the walk follows.
        DP-8840: whoever asked. A connected program's unlock was not known
        here, and the page stayed shut after it.
        """
        held = getattr(self, '_setupLocksHeld', frozenset())
        self._setupLocksHeld = self._lockedStepIds & frozenset(
            StepManager._SETUP_STEP_IDS.values())
        released = held - self._setupLocksHeld
        if not released:
            return
        by_setup = {value: key
                    for key, value in StepManager._SETUP_STEP_IDS.items()}
        step = min(by_setup[step_id] for step_id in released)
        if getattr(self, '_externalMeshMode', False) or step >= self._workingStep:
            return
        try:
            for later in range(step + 1, self._workingStep + 1):
                self._navigation.disableStep(later)
                page = self._pages[Step(later)]
                # A program may have prepared the geometry anew by now: what
                # it recorded is not thrown away behind it.
                (page.resetForRefresh
                 if getattr(self, 'unlockedFromOutside', False)
                 else page.clearResult)()
        except PermissionError:
            logger.warning('a later step could not be cleared', exc_info=True)
        self._setWorkingStep(step)
        self._updateControlButtons(self._navigation.currentStep())

    def followCaseLocks(self) -> None:
        """DP-8840. A step was finished, unlocked or given back from outside
        the window: the pages and the rows show it."""
        branch = getattr(self._methodBranch, 'branch', None)
        if branch is not None:
            branch.refresh_states()
        self.refreshResultLock()
        self._paintSetupRows()

    def followFinish(self, step_id: str) -> None:
        """DP-8840. *step_id* was finished: show it, unless it is shown."""
        if step_id not in self._lockedStepIds:
            self.followCaseLocks()

    def stepIsLocked(self, step_id: str) -> bool:
        return step_id in self._lockedStepIds

    def requestStepUnlock(self, step_id: str) -> bool:
        """Unlock a locked setup step by the route its banner link takes.

        DP-6114. Returns False, doing nothing, when the case holds no lock on
        ``step_id``, so a caller can fall back to the footer's unlock.
        """
        if step_id not in self._lockedStepIds:
            return False
        self._onBannerLink(f'#unlock:{step_id}')
        return True

    def _unlockFromChip(self, step_id: str) -> bool:
        """DP-6735. A setup page's chip confirmed the unlock inline (two
        presses, naming what goes): the branch does not ask again."""
        self._unlockConfirmed = True
        try:
            return self.requestStepUnlock(step_id)
        finally:
            self._unlockConfirmed = False

    def geometryLockTask(self) -> str | None:
        """DP-6730. The lock that holds the Geometry page, or ``None``: its
        own step's, else the later step's the facade refuses geometry edits
        under."""
        if self._SETUP_STEP_IDS[Step.GEOMETRY] in self._lockedStepIds:
            return self._SETUP_STEP_IDS[Step.GEOMETRY]
        return _geometry_item_lock()

    def requestTaskUnlock(self, task_id: str) -> bool:
        """DP-6730. Unlock ``task_id`` by the route its own Unlock takes: a
        setup step by its banner link, an engine task by the branch (which
        asks the user first)."""
        if not task_id:
            return False
        if task_id in self._SETUP_STEP_IDS.values():
            return self.requestStepUnlock(task_id)
        branch = self._methodBranch.branch
        if branch is None:
            return False
        branch.requestUnlock(task_id)
        return True

    def stepHeldByJob(self) -> bool:
        """DP-6732. A page is shut because something is running, not because
        a finished step is locked: no unlock is offered for that."""
        try:
            mutating = app.facadeClient.session().jobs.has_mutating_job
        except Exception:       # noqa: BLE001 - no case open is not a lock
            mutating = False
        return bool(self._batchRunning or mutating or _runHeld())

    def lockedRowTarget(self, token: str, step: int) -> str | None:
        """DP-6729. The lock a step bar padlock stands for, or ``None``.

        A setup step (Geometry, Preparation) by its step, an engine row by
        the first locked task its press settles.
        """
        try:
            setup = self._SETUP_STEP_IDS.get(Step(step)) if step >= 0 else None
        except ValueError:
            setup = None
        if setup and setup in self._lockedStepIds:
            return setup
        if setup == self._SETUP_STEP_IDS[Step.GEOMETRY]:
            return _geometry_item_lock()                    # DP-8080
        if token and str(token).startswith(TASK_TOKEN_PREFIX):
            method = getattr(self, '_methodBranch', None)
            target = getattr(method, 'unlockTarget', None)
            found = target(token) if callable(target) else None
            if found:
                return found
            task = str(token)[len(TASK_TOKEN_PREFIX):]
            if task in self._lockedStepIds:
                return task
        return None

    def unlockLockedRow(self, label: str, token: str, step: int) -> bool:
        """DP-6729. The padlock of a locked step was pressed: the step is
        open; ask to unlock it by the route its own Unlock takes (the user
        confirms before anything is discarded)."""
        target = self.lockedRowTarget(token, step)
        if target is None:
            self._ui.statusbar.showMessage(
                self.tr('{0} is not locked.').format(label), 5000)
            return False
        return StepManager.requestTaskUnlock(self, target)

    async def _lockStep(self, step_id: str) -> bool:
        """Proceed finished ``step_id``: lock it (section 2).

        Never raises. A step that could not be locked is said out loud, and
        Proceed still moves on: the lock protects a finished step, it is not
        a condition of finishing it.
        """
        client = getattr(app, 'facadeClient', None)
        runner = getattr(client, 'run', None)
        if runner is None or step_id in self._lockedStepIds:
            return step_id in self._lockedStepIds
        try:
            await runner('mesh.workflow.task_transition', {
                'engine_id': self._lockEngineId(), 'task_id': step_id,
                'transition': 'lock'})
        except NoOpenCaseError:
            # No case, nothing to protect: a stand-in shell, or a window
            # whose case closed under the press.
            return False
        except Exception as error:                           # noqa: BLE001
            logger.warning('%s could not be locked: %s', step_id, error)
            self._ui.statusbar.showMessage(
                self.tr('The step was finished but could not be locked: '
                        '{0}').format(error), 8000)
            return False
        branch = self._methodBranch.branch
        refresh = getattr(branch, 'refresh_states', None)
        if callable(refresh):
            refresh()
        self.refreshStepLocks()
        self.refreshResultLock()
        return True

    def _requestSetupUnlock(self, step_id: str) -> bool:
        """Unlock a setup step when no engine branch exists to do it."""
        engine = self._lockEngineId()
        try:
            preview = query(app.facadeClient, 'mesh.workflow.unlock_preview', {
                'engine_id': engine, 'task_id': step_id}).payload or {}
        except Exception as error:                           # noqa: BLE001
            messages.warning(app.window,
                             self.tr('Unlock and discard later results'),
                             str(error))
            return False
        if not preview.get('locked'):
            return False
        titles = list(preview.get('titles') or ())
        name = titles[0] if titles else step_id
        # DP-6124: the same words as the engine branch's confirmation.
        # DP-6593: one line for the later steps, their names behind Show
        # steps, Yes worded "Unlock and discard", Cancel the default.
        from .engine_branch import (
            EngineBranchView, unlock_confirmation_parts, unlock_deletes_text,
            unlock_dress)
        lines, later = unlock_confirmation_parts(preview, name,
                                                 EngineBranchView._bytes)
        text = '\n'.join(lines)

        def landed(result) -> None:
            self._ui.statusbar.clearMessage()
            self.refreshStepLocks()
            self.refreshResultLock()
            self._paintSetupRows()
            if (getattr(result, 'payload', None) or {}).get('held'):
                self._ui.statusbar.showMessage(self.tr(        # DP-7261
                    'The old mesh could not be deleted because a file in it '
                    'is in use. Close the program that has it open; the next '
                    'run deletes it.'), 12000)
            window = getattr(app, 'window', None)
            discard = getattr(window, 'discardResultsOnScreen', None)
            if callable(discard):
                discard()

        def answered(answer) -> bool:
            if answer != QMessageBox.StandardButton.Yes:
                return False
            self._ui.statusbar.showMessage(                    # DP-8116
                self.tr('Unlocking "{0}"…').format(name))
            submit(app.facadeClient, 'mesh.workflow.unlock', {
                'engine_id': engine, 'task_id': step_id,
                'expected_revision': preview.get('publication_revision')},
                then=landed)
            return True

        # Plan 50 IP19: asked without a nested event loop. The return is the
        # answer when it came at once, else True (the question is open).
        result = []
        messages.askQuestion(
            app.window, self.tr('Unlock and discard later results')
            if unlock_deletes_text(preview) else self.tr('Unlock this step'),
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            then=lambda answer: result.append(answered(answer)),
            dress=unlock_dress(later, preview))
        return result[0] if result else True

    def _setCaseOpen(self, isOpen: bool):
        """Enable or disable the controls that need a case (UXA8, #27)."""
        self._caseOpen = isOpen
        entry = getattr(self._pages.get(Step.GEOMETRY), '_ui', None)
        for name in ('import_', 'add'):
            button = getattr(entry, name, None)
            if button is not None:
                button.setEnabled(isOpen)
        self.caseOpenChanged.emit(isOpen)

    @property
    def welcomePage(self):
        """The page shown while no case is open (Plan 57)."""
        return self._emptyCasePage

    async def importGeometryFiles(self, files):
        """Bring these files into the open case without asking for them."""
        await self._pages[Step.GEOMETRY].importFiles(files)

    async def adoptStoreGeometry(self):
        """Show geometry imported over the local API (DP-2730)."""
        page = self._pages[Step.GEOMETRY]
        with page.adoptingGeometry():
            return await page.adoptStoreGeometry()

    def showStoredGeometry(self):
        """Read the Geometry tree again after a load wrote its rows
        (DP-6678)."""
        self._pages[Step.GEOMETRY].showStoredGeometry()

    async def openFirstMeshStep(self):
        """Settle Geometry and Preparation and stand on the mesher's first
        step (UXA8; Plan 54 R5, where Mesh setup was).

        Proceed on Geometry stops on Preparation; the second press is
        Proceed on Preparation, which goes on only when the checks call the
        geometry ready and otherwise stays on Preparation saying what must
        be fixed, as a user's press would. Returns whether the walk stands
        on an engine row.
        """
        await self._wizardProceed()
        repair = self._pages.get(Step.GEOMETRY_REPAIR)
        widget = getattr(repair, '_widget', None)
        if widget is not None and self._contentStack.currentWidget() is widget:
            settled = getattr(repair, 'readinessSettled', None)
            if settled is not None:
                await settled()
            await self._wizardProceed()
        branch = getattr(self._methodBranch, 'branch', None)
        return (branch is not None
                and self._contentStack.currentWidget() is branch)

    #: Plan 54 R5. The old name; harnesses and the example open call it.
    openMeshSetup = openFirstMeshStep

    @staticmethod
    def _strayTimes(case_root, output_time) -> list[str]:
        """The time directories past the last step's output time."""
        # DP-2731. A case opened from an empty folder has no case/ until
        # something is written there; listing it raised FileNotFoundError,
        # which the window reported as the folder having been deleted.
        try:
            if not case_root.is_dir():
                return []
            return [path.name for path in case_root.iterdir()
                    if path.is_dir()
                    and path.name.replace('.', '', 1).isdigit()
                    and float(path.name) > output_time]
        except OSError:
            logger.debug('the case time directories could not be listed',
                         exc_info=True)
            return []

    @staticmethod
    def _submitStrayTimeClears(client, times) -> None:
        for value in times:
            # C31-12. Scheduled, not blocking. `load()` runs on every applied
            # transaction, so a blocking clear here charged every commit one
            # facade round trip per stray time directory.
            clear_stage_once(client, int(float(value)))

    async def _clearStrayTimes(self, client, output_time) -> None:
        # DP-6481. Listed on a worker; the clears are scheduled from the loop.
        times = await asyncio.to_thread(
            StepManager._strayTimes, client.case_root, output_time)
        StepManager._submitStrayTimeClears(client, times)

    def load(self, *, preserveCurrentPage: bool = False):
        self._setCaseOpen(True)
        self._contentStack.show()
        self._sceneVisible = False
        self._externalMeshMode = app.workflowResolution.workflow is WorkflowMode.MESH_EXTERNAL
        self._navigation.setExternalMeshMode(self._externalMeshMode)
        if self._externalMeshMode:
            classification = query(app.facadeClient, 'case.classify').payload
            resolution = self._externalResolution = app.workflowResolution
            summary = ExternalMeshSummary(
                case_path=classification['case_path'],
                poly_mesh_path=classification['poly_mesh_path'],
                origin=resolution.mesh_origin.value.replace('_', ' '),
                artifact_state=resolution.artifact_state.value,
                reason=resolution.reason,
                has_mesh=classification['has_mesh'])
            status = query(app.facadeClient, 'workflow.status').payload
            self._externalMeshPage.setSummary(
                summary, can_return=status['can_return_to_external'])
            self._contentStack.setEnabled(True)
            self._contentStack.setCurrentWidget(self._externalMeshPage)
            self._buttons.hideAll()
            self._ui.statusbar.showMessage(
                self.tr('External mesh mode: generated-workflow steps are unavailable for this mesh.'))
            return

        self._contentStack.setEnabled(True)
        self._navigation.setExternalMeshMode(False)

        # DP-363. `unload()` clears the page's loaded flag and `load()`
        # repaints every control from the stored values, so rebuilding the
        # page the user is filling in replaces their input with the last
        # saved state. A background refresh must not do that; a history
        # move must, because changing what the form shows is the point of
        # it. The caller says which kind of refresh this is.
        keep = (self._pages.get(self._navigation.currentStep())
                if preserveCurrentPage else None)
        for page in self._pages.values():
            if page is keep:
                # DP-7649. Boxes that only show the case are read again.
                follow = getattr(page, 'followStoredValues', None)
                if callable(follow):
                    follow()
                continue
            page.reload()
        # DP-6731. `unload` forgets the page's lock and `load` does not put
        # it back, so the page on screen read unlocked over controls still
        # shut (undo/redo with Geometry open). Its lock is applied again.
        shown = getattr(self, '_displayedStep', None)
        page = self._pages.get(shown) if shown is not None else None
        if page is not None and page is not keep:
            if (self._stepLockHeld(shown)
                    or shown in self._heldByResultLock()
                    or self._resultLockedTask(shown)):
                page.lock()
            else:
                page.unlock()

        # The engine branch needs an open case, so it is built here rather than
        # in __init__. A failure to build it must not block the Snappy journey.
        # DP-6271. An existing branch re-reads its task states in this load;
        # the refresh the page resets ask for below then has nothing new to
        # read (a reset repaints, it writes no state).
        branchFresh = False
        try:
            hadBranch = getattr(self._methodBranch, 'branch', None) is not None
            branchFresh = bool(self._methodBranch.load()) and hadBranch
            changed = getattr(self._methodBranch, 'engineChanged', None)
            if not self._methodProceedConnected and changed is not None:
                # Plan 42 SG1. The shared engine context hears the choice
                # at once, not only on the next project event. Plan 54 W1:
                # the choice is made by Change mesher… or the open prompt,
                # and the branch says when it reads a new mesher.
                changed.connect(lambda *_: engine_context(app).refresh())
                self._methodProceedConnected = True
        except Exception:
            logger.exception('failed to build the meshing-method branch')

        savedStep = configuration_view(app.facadeClient).getEnum('step')
        self.refreshStepLocks(moveWalk=False)

        step = Step.GEOMETRY
        while step < savedStep and self._pages[step].isNextStepAvailable():
            self._navigation.enableStep(step)
            step += 1

        # DP-6271. Each page's reset says `stepReset`, and each of those used
        # to refresh the whole engine branch: two more passes over every task
        # page on every field commit (MEASURED live, window leg `large`,
        # 2026-11-12). The resets ask once, after the last of them.
        self._branchRefreshHeld = True
        try:
            for s in range(step + 1, Step.LAST_STEP + 1):
                self._navigation.disableStep(s)
                page = self._pages[Step(s)]
                # Plan 43 LY9 (DP-1431). A reload is a repaint: the result a
                # locked step holds is what its lock protects, and only the
                # unlock removes it.
                if self._SETUP_STEP_IDS.get(Step(s)) in self._lockedStepIds:
                    continue
                if self._SNAPPY_STEP_TASKS.get(Step(s)) in self._lockedStepIds:
                    continue
                # A stand-in page (the shell harnesses use some) has only the
                # unlock reset.
                getattr(page, 'resetForRefresh', page.clearResult)()
        finally:
            self._branchRefreshHeld = False
            if self.__dict__.pop('_branchRefreshOwed', False):
                self._refreshBranch(states=not branchFresh)

        # DP-6481. The stray time directories are listed on a worker: the
        # listing held the window 4.4 s on a busy disk (MEASURED live), and
        # `load()` runs on every applied transaction.
        try:
            spawn(self._clearStrayTimes(app.facadeClient,
                                        self._pages[Step.LAST_STEP].OUTPUT_TIME),
                  what='Clearing stray time directories')
        except RuntimeError:
            # No event loop (a headless caller): list them here, as before.
            self._submitStrayTimeClears(
                app.facadeClient, StepManager._strayTimes(
                    app.facadeClient.case_root,
                    self._pages[Step.LAST_STEP].OUTPUT_TIME))

        # R8/R12/R56/R96/R132/R149. `load()` runs on every TRANSACTION_APPLIED,
        # and it used to finish by opening a numeric step unconditionally.
        # Every commit therefore ejected the user from whatever branch task
        # they were editing and dropped them on 2. Repair or 3. Region --
        # measured on the target-solver radio, on adding a region, on Set
        # tolerance and on Update, for both engines. A refresh is a redraw of
        # the case, not a navigation: if the panel is standing on a branch
        # route that still exists, it stays there.
        # Plan 43 D1 (DP-2260). A case saved by the old model can stand on
        # a step whose page is gone; nothing but an empty shell lives
        # behind those indices now, so a reopen on one of them stops at Preparation (Export is live and
        # stays where it was saved).
        # DP-5711. The first load after a case is opened continues where the
        # work stopped; every later load is a refresh and leaves the panel be.
        resume = self.__dict__.pop('_resumeOnOpen', False)
        stood = self.routeMemo()
        # DP-8254. A step shut by an Undo stays recorded as it was: writing
        # it would be a new step of the history, and the end of Redo.
        self._stepIsShownOnly = shows_undone(app.facadeClient)
        if not self._restoreBranchRoute():
            if Step.REGION <= step <= Step.BOUNDARY_LAYER:
                step = Step.GEOMETRY_REPAIR
            # DP-6668. The same for Geometry: an edit made there on a case
            # that has gone further leaves the reader on Geometry. MEASURED
            # live: *Apply* on the Set-up data sheet of a meshed case opened
            # 2. Preparation, and that closed the sheet.
            # DP-8847. Nor does an Undo or a Redo that opens later steps.
            stays = ((preserveCurrentPage or self._stepIsShownOnly)
                     and not resume
                     and step > Step.GEOMETRY
                     and self._navigation.currentStep() == Step.GEOMETRY
                     and getattr(self, '_displayedStep', None)
                     == Step.GEOMETRY)
            if stays:
                self._pages[step].open()
                self._navigation.enableStep(step)
                self._setWorkingStep(step)
            else:
                self._open(Step(step))
            # DP-7918. So does a step that an Undo has shut under the reader.
            if (resume and step != Step.EXPORT) or (
                    stood in self._methodBranch.routeTokens()):
                self._resumeWhereWorkStopped()
        if self._stepIsShownOnly:
            # DP-8840. An Undo gives the steps back with their locks.
            self._setupLocksHeld = self._lockedStepIds & frozenset(
                self._SETUP_STEP_IDS.values())
        self._stepIsShownOnly = False
        self._releaseUnlockedSetupSteps()
        StepManager._openPassedPreparation(self)
        self._paintSetupRows()
        # Plan 54 W1. The header reads the case's target, mesher and size.
        refresh = getattr(getattr(app, 'window', None),
                          'refreshMeshSettingsHeader', None)
        if callable(refresh):
            try:
                refresh(opened=resume)
            except Exception:                                # noqa: BLE001
                logger.debug('the Mesh settings header was not read',
                             exc_info=True)
        if resume and self._engineId() == 'unselected':
            # Plan 54 R5 (decision 12). An old case is asked once, on open.
            try:
                spawn(self.askRouteForOldCase(),
                      what='Asking for the target and the mesher')
            except RuntimeError:
                pass  # no event loop (a headless caller): asked on Proceed

    def _resumeWhereWorkStopped(self) -> bool:
        """Stand a reopened case on the row after its last finished one.

        DP-5711. A reopen used to stop at `3. Preparation` whatever had been
        finished, so the person had to find their place again by hand. The
        finished rows are kept and are not re-run; this only chooses the row
        the panel opens on. A case with no finished task row, or one saved
        on Export, opens as before.
        """
        resume = getattr(self._methodBranch, 'resumeToken', None)
        try:
            token = resume() if callable(resume) else None
        except Exception:                                   # noqa: BLE001
            logger.debug('no row to resume on', exc_info=True)
            return False
        return bool(token) and bool(self.restoreRouteMemo(token))

    def _paintSetupRows(self) -> None:
        """Tick `1. Geometry` and `2. Preparation` from their records.

        DP-762. None of the three is an engine task, so nothing painted them
        anything but ready -- after an export on both engines the outline
        still read ``○`` against all three. The records asked are the ones
        Proceed already gates on: a geometry in the case, a meshing method
        that is no longer ``unselected``, and a geometry-preparation
        decision that is current for this geometry. Plan 54 R5: Mesh setup
        is no longer a step and has nothing to tick.
        """
        if self._externalMeshMode or app.facadeClient is None:
            return
        try:
            records = (
                (Step.GEOMETRY, self._pages[Step.GEOMETRY].isNextStepAvailable()),
                (Step.GEOMETRY_REPAIR,
                 self._pages[Step.GEOMETRY_REPAIR].isNextStepAvailable()),
            )
        except Exception:                                   # noqa: BLE001
            logger.debug('setup rows left as they were', exc_info=True)
            return
        for step, settled in records:
            self._navigation.setStepSettled(step, bool(settled))

    def builtModelChanged(self) -> None:
        """DP-8105. The model Build solid made is another one, or is gone."""
        page = self._pages.get(Step.GEOMETRY)
        changed = getattr(page, 'builtModelChanged', None)
        if callable(changed):
            changed()
        branch = getattr(self._methodBranch, 'branch', None)
        if branch is not None:
            branch.refresh_states()
            branch.builtModelChanged()
        self._paintSetupRows()

    def gmshModelFollowed(self) -> None:
        """DP-8781. The Geometry page names what is on the Gmsh model."""
        page = self._pages.get(Step.GEOMETRY)
        follow = getattr(page, 'gmshModelFollowed', None)
        if callable(follow):
            follow()

    def drawBuiltModel(self) -> None:
        """DP-8131. The Gmsh tools of an opened case are there: the Geometry
        page, shown before them, can draw the model that was built. DP-8105:
        and so can a page after it, which showed an empty view."""
        draw = getattr(self._pages.get(Step.GEOMETRY), 'drawBuiltModel', None)
        if callable(draw):
            draw()

    def _openPassedPreparation(self) -> None:
        """DP-7850. Open `2. Preparation` once a step after it is finished.

        The row opened only when Proceed on Geometry opened the page. A case
        meshed by a connected program never had that press, so its result was
        on screen, every row after Preparation was open, and Preparation
        itself could not be chosen.
        """
        try:
            if (self._externalMeshMode or app.facadeClient is None
                    or self._workingStep >= Step.GEOMETRY_REPAIR
                    or self._navigation.isStepEnabled(Step.GEOMETRY_REPAIR)):
                return
            if (self._methodBranch.anyRowFinished()
                    and self._pages[Step.GEOMETRY].isNextStepAvailable()):
                self._navigation.enableStep(Step.GEOMETRY_REPAIR)
        except Exception:                                   # noqa: BLE001
            logger.debug('the finished rows were not read', exc_info=True)

    def _restoreBranchRoute(self) -> bool:
        """Put the panel back on the branch task it was on before a refresh.

        Answers whether it did. The route has to still be reachable -- an
        engine switch replaces the whole child set, and a task that is no
        longer in the outline cannot be stood on -- so this re-resolves the
        token rather than trusting the retained widget.
        """
        token = getattr(self._methodBranch, 'currentToken', None)
        if not token or self._contentStack.currentWidget() is self._emptyCasePage:
            return False
        if self._branchWidget is None:
            return False
        if token not in self._methodBranch.routeTokens():
            return False
        widget = self._methodBranch.widgetForToken(token)
        if widget is None:
            return False
        self._sceneVisible = False
        self._contentStack.show()
        self._contentStack.setCurrentWidget(widget)
        # R96/R132. `_syncChildren` rebuilds the branch's rows with
        # `removeRows`, which takes the outline's highlight with them, so
        # even when the panel stayed put the tree stopped saying where the
        # user was. Put the highlight back on the route being restored.
        setCurrent = getattr(self._navigation, 'setBranchCurrent', None)
        if setCurrent is not None:
            setCurrent(token)
        self._buttons.hideAll()
        self._updateWizardActions()
        return True

    def routeMemo(self):
        """Where the user is standing, in a form a reopen can restore (R168).

        `_restoreBranchRoute` survives a refresh because the panel never let
        go of the branch widget. Saving an untitled case is not a refresh: it
        copies the case, opens the copy, and `unload()` drops the widget on
        the way through -- so pressing Generate on Base Grid answered the save
        prompt and came back on 2. Repair, watching a progress dialog for a
        step that was no longer on screen. This is the token to come back to.
        """
        if (self._externalMeshMode or self._branchWidget is None
                or self._contentStack.currentWidget() is self._emptyCasePage):
            return None
        return str(getattr(self._methodBranch, 'currentToken', '') or '') or None

    def _healingPanel(self):
        page = self._pages.get(Step.GEOMETRY_REPAIR)
        panel = getattr(page, 'healingPanel', None)
        return panel() if callable(panel) else None

    def takeStoredValues(self) -> None:
        """DP-8371. The case was put back to an earlier state: no page keeps
        what was typed before."""
        take = getattr(getattr(self._methodBranch, 'branch', None),
                       'takeStoredValues', None)
        if callable(take):
            take()
        healing = self._healingPanel()
        if healing is not None:
            healing.reload()

    def typedSettings(self) -> dict:
        """What is typed on the pages and not stored, by field id."""
        typed = getattr(getattr(self._methodBranch, 'branch', None),
                        'typedSettings', dict)()
        healing = self._healingPanel()
        return {**typed, **(healing.pending_patch() if healing else {})}

    def restoreRouteMemo(self, token) -> bool:
        """Stand back on a route remembered by `routeMemo`. Answers whether
        it could: a token the reopened case does not publish is not a place to
        put the user."""
        if not token or self._externalMeshMode:
            return False
        if token not in self._methodBranch.routeTokens():
            return False
        return self._methodBranch.route(token)

    def unload(self):
        # DP-5711. The next load opens a case: it resumes where work stopped.
        self._resumeOnOpen = True
        # DP-6982. A "Target and mesher" question asked of the closing case
        # goes with it; left open it kept the window from quitting.
        from foammesh.view.meshing_method.mesh_settings_sheet import (
            dismiss_route_question)
        if app.window is not None:
            dismiss_route_question(app.window)
        self._externalMeshMode = False
        self._sceneVisible = False
        self._navigation.setExternalMeshMode(False)
        self._ui.navigation.setEnabled(False)
        self._contentStack.show()
        self._contentStack.setEnabled(True)
        self._contentStack.setCurrentWidget(self._emptyCasePage)
        self._buttons.hideAll()
        self._routeHistory.clear()
        self.saveRefusal = ''
        self._branchPage = None
        self._branchWidget = None
        # DP-6740. The closed case's row is not carried into the next case.
        forget = getattr(self._methodBranch, 'forgetRoute', None)
        if callable(forget):
            forget()
        drop = getattr(getattr(self._methodBranch, 'branch', None),
                       'forgetTypedValues', None)
        if callable(drop):
            drop()                              # DP-7649
        for page in self._pages.values():
            page.unload()
            # DP-7649. Nor are values typed on a page and not saved.
            drop = getattr(page, 'forgetTypedValues', None)
            if callable(drop):
                drop()
        # DP-6125. A closed case kept its locks: the page said "Locked" over
        # "No case open" and the ribbon kept its padlocks until a restart.
        self._lockedStepIds = self._setupLocksHeld = frozenset()
        banner = getattr(self, '_prerequisiteBanner', None)
        if banner is not None:
            banner.setVisible(False)
        setter = getattr(self._navigation, 'setLockedRows', None)
        if callable(setter):
            setter(steps=(), tokens=())
        self._setCaseOpen(False)
        self._updateWizardActions()
        # Plan 54 W1. The closed case's sheet and header go with it.
        window = getattr(app, 'window', None)
        drop = getattr(window, '_dropMeshSettingsSheet', None)
        if callable(drop):
            drop()
        header = getattr(window, '_meshSettingsHeader', None)
        if header is not None:
            header.setVisible(False)

    def currentPage(self):
        if self._externalMeshMode:
            return self._pages[Step.NONE]
        return self._pages[self._navigation.currentStep()]

    #: DP-7251. Why the last `saveCurrentPage` answered False.
    saveRefusal = ''

    def _taskPagesWithEdits(self) -> list:
        """The engine pages holding edits nobody saved, shown one first."""
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        if branch is None or self._externalMeshMode:
            return []
        from .engine_branch import pages_with_edits
        return pages_with_edits(branch)

    def shownTypedPage(self):
        """DP-9389. The page on screen when it holds typed values not yet
        applied, or None."""
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        stack = getattr(branch, 'stack', None)
        pages = self._taskPagesWithEdits() if stack is not None else []
        if pages and pages[0] is stack.currentWidget():
            return pages[0]
        return None

    def lockedEdits(self) -> str:
        """DP-7944. The typed values no save can store, as one sentence, or
        ''. A save goes on without them (DP-7251), so whoever saves or closes
        the case says it."""
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        if branch is None or self._externalMeshMode:
            return ''
        from .engine_branch import locked_edit_titles
        titles = locked_edit_titles(branch)
        if not titles:
            return ''
        return self.tr(
            'What is typed on {0} is not saved, because the step is locked. '
            'Unlock the step to save it.').format(', '.join(titles))

    def hasUnsavedEdits(self) -> bool:
        """DP-7251. Whether a page holds typed values the case does not."""
        if self._taskPagesWithEdits() or self.lockedEdits():
            return True
        ask = getattr(self.currentPage(), 'hasUnsavedEdits', None)
        return bool((callable(ask) and ask()) or self._numberedPagesWithEdits())

    async def saveCurrentPage(self):
        """Write what is typed on the pages; False when it was refused.

        DP-7251. MEASURED by the December audit: this saved the numbered page
        behind the engine page on screen, so a size typed on Sizing was not
        in the case File > Save had just called saved. The engine pages with
        edits are saved first, and only those: saving a page with none would
        set its finished step back to configured and lock what follows it
        (`_showBranchPage`). `saveRefusal` keeps the reason for the caller.
        """
        from .engine_branch import (
            _has_pending, _page_title, holds_locked_edits)
        self.saveRefusal = ''
        for page in self._taskPagesWithEdits():
            if not _has_pending(page):
                continue                # saved with the page that carries it
            if hasattr(page, 'last_save_refusal'):
                page.last_save_refusal = ''
            if await commit_page_edits(page, self._methodBranch.branch,
                                       rows=not holds_locked_edits(page)):
                continue
            self._refuseSave(_page_title(
                page, self._methodBranch.branch), getattr(
                page, 'last_save_refusal', ''))
            return False
        page = self.currentPage()
        if not await page.save():
            reason = getattr(page, 'saveRefusal', None)
            self._refuseSave('', reason() if callable(reason) else '')
            return False
        # DP-7515. Geometry or Preparation, left with values typed on it.
        for page in self._numberedPagesWithEdits():
            if not await page.save():
                reason = getattr(page, 'saveRefusal', None)
                self._refuseSave(self._numberedPageTitle(page),
                                 reason() if callable(reason) else '')
                return False
        return True

    async def storeTypedValues(self, operation: str, what: str) -> str:
        """DP-7515. Store what the pages hold before *operation* reads it.

        The case session calls this before every command that starts a run, a
        check, an export or a preview (``typed_values.py``), so a button, a
        menu, a shortcut and a connected program all use what the pages
        show. '' when it is stored, else why not, and *operation* stops.
        """
        from foammesh.core.facade.typed_values import (
            BRINGS_BACK, MESHER, WHOLE_RUNS)
        from .engine_branch import _save_page_edits, typed_titles
        if what == MESHER:
            # DP-8566. The change closes the case and opens another one or
            # its next version. While a case is on its way the version was
            # written and not opened, said in the Console only.
            from . import case_coming
            coming = case_coming.refusal(getattr(app, 'window', None))
            if coming is not None:
                raise PreconditionFailedError(
                    self.tr('The mesher was not changed. {0}').format(coming),
                    details={'code': coming.code})
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        if operation in BRINGS_BACK:                            # DP-7980
            titles = typed_titles(branch) if branch is not None else []
            return self.tr(
                'What is typed on {0} is not saved, and this step changes the '
                'mesher, which would drop it. Nothing was changed: save it or '
                'take it back first.').format(', '.join(titles)) \
                if titles else ''
        # A mesher changed in the window: the person was asked about the
        # values of a locked step (`_leaveLockedEdits`).
        whole = operation in WHOLE_RUNS or (what == MESHER and not getattr(
            getattr(app, 'window', None), '_changingMesher', False))
        what = self.tr(what)
        if branch is not None and not self._externalMeshMode:
            refusal = await _save_page_edits(branch, '', what, whole=whole)
            if refusal:
                return refusal
        for page in self._numberedPagesWithEdits():
            if await page.save():
                continue
            reason = getattr(page, 'saveRefusal', None)
            reason = str(reason() if callable(reason) else '' or '')
            text = self.tr('The edits on %s were not saved, so %s did not '
                           'run.') % (self._numberedPageTitle(page), what)
            return text + ('\n\n' + reason if reason else '')
        return ''

    def followNewNames(self, names: dict) -> None:
        """DP-8377. A surface was renamed: what a page holds and has not
        stored goes by the new name too, as the stored settings do."""
        from .engine_branch import _built_pages
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        for _task, page in _built_pages(branch) if branch is not None else ():
            follow = getattr(page, 'followNewNames', None)
            if callable(follow):
                follow(names)

    def _numberedPagesWithEdits(self) -> list:
        """Geometry and Preparation, when they hold values not saved."""
        found = []
        for page in dict(getattr(self, '_pages', None) or {}).values():
            ask = getattr(page, 'hasUnsavedEdits', None)
            if callable(ask) and ask():
                found.append(page)
        return found

    def _numberedPageTitle(self, page) -> str:
        return (self.tr('Geometry') if page is self._pages.get(Step.GEOMETRY)
                else self.tr('Preparation'))

    def _refuseSave(self, title: str, reason) -> None:
        text = (self.tr('The edits on {0} were not saved.').format(title)
                if title else
                self.tr('The edits on this page were not saved.'))
        self.saveRefusal = ' '.join(
            part for part in (text, str(reason or '').strip()) if part)

    async def openGeometryImport(self):
        """Open the import window of the Geometry page and return it."""
        page = self._pages[Step.GEOMETRY]
        await page.openImportDialog()
        return getattr(page, '_dialog', None)

    def _stepLockHeld(self, step) -> bool:
        """Whether any of the three conditions that shut a page still holds.

        The predicate itself is unchanged and was already written twice in
        `_moveToStep`; it is named here so that the answer can be asked for
        again later, which is the whole of DP-464.
        """
        try:
            mutating = app.facadeClient.session().jobs.has_mutating_job
        except Exception:       # noqa: BLE001 - no case open is not a lock
            mutating = False
        return bool(step < self._workingStep or self._batchRunning
                    or mutating or _runHeld())

    def refreshStepLock(self):
        """Reopen the current page once the job that shut it has finished.

        DP-464. `_moveToStep` decides the lock once, on the way in, from a
        one-shot read of `has_mutating_job` -- and nothing ever asked again.
        A page opened while the case was mutating therefore stayed shut after
        the mutation ended, and the only way back was to navigate away and
        return, which re-runs the same one-shot read against a quiet case.

        MEASURED 21 September 2026 on the `buildings` snappy leg: blockMesh
        ran 317 s, the base grid submitted its `decomposePar` behind it, the
        castellation page was opened inside that window and its run button
        never came back -- `the castellation run button is disabled (a job is
        still mutating the case)`. The two earlier attempts at this both tried
        to guess from outside when the stage had finished, which is the wrong
        question: the lock is not a race to be timed, it is a condition that
        stops holding, and the job manager already says so through
        `subscribe_state`.

        Only unlocking is done here, never locking. A page that was open when
        a job started keeps whatever the user was doing on it; taking a page
        away mid-interaction would be a second defect wearing this one's
        clothes, and entry is still the moment a lock is applied.
        """
        step = self._displayedStep
        if step is None or self._externalMeshMode:
            return
        page = self._pages.get(step)
        banner = getattr(page, 'refreshLockBanner', None)
        if callable(banner):
            banner()                                        # DP-6732
        if page is None or self._stepLockHeld(step):
            return
        # Plan 37 UF5 DP-1084. The job ending is not the result lock ending:
        # a page the published result holds read-only stays so.
        if step not in (getattr(self, '_resultLockedPages', None) or ()):
            page.unlock()
        self._updateControlButtons(step)

    def _heldByResultLock(self) -> set:
        return set(getattr(self, '_resultLockedPages', None) or ())

    def refreshResultLock(self) -> None:
        """Plan 37 UF5 DP-1084. Re-read the result lock for the shown page.

        The banner and the read-only state were applied only when a legacy
        page was opened. An unlock from the outline, or a run that published
        the stage while its page was on screen, changed the lock underneath
        and left the page as it was: editable under a lock the facade then
        refused, or read-only after it was unlocked. Pages this lock holds
        that are no longer shown are released when it no longer applies.
        """
        if getattr(self, '_externalMeshMode', False):
            return
        refreshLocks = getattr(self, 'refreshStepLocks', None)
        if callable(refreshLocks):
            refreshLocks()
        stack = getattr(self, '_contentStack', None)
        widget = stack.currentWidget() if hasattr(stack, 'currentWidget') else None
        step, _page = self._legacyPageFor(widget)
        for held in self._heldByResultLock() - {step}:
            if not self._resultLockedTask(held):
                self._applyResultLock(held, False)
        if step is not None:
            self._updatePrerequisiteBanner(step)
        if step == Step.GEOMETRY:
            self._updateControlButtons(step)                # DP-8080
        # Plan 44 MF18 K4. The footer reads "Next" on a locked row and names
        # the act on an unlocked one, so a lock that changes under the shown
        # page relabels it.
        update = getattr(self, '_updateWizardActions', None)
        if callable(update) and getattr(self, '_ui', None) is not None:
            update()

    def retranslatePages(self):
        for page in self._pages.values():
            page.retranslate()

    def _connectSignalsSlots(self):
        self._navigation.currentStepChanged.connect(self._moveToStep)
        self._navigation.currentStepReactivated.connect(self._openStepAgain)
        lock_press = getattr(self._navigation, 'lockUnlockRequested', None)
        if lock_press is not None:
            lock_press.connect(self.unlockLockedRow)
        # GEO-07. The outline no longer carries a `Scene / display` row, so
        # there is no navigation signal to route here. `_showScene` stays:
        # `_showExternalMesh` calls it, and an opened mesh reaching the
        # display panel is the route that never had a workflow behind it.
        self._buttons.cancelButtonClicked.connect(self._cancelFinishSteps)
        self._buttons.cancelShown.connect(self.footerCancelShown)
        self._buttons.unlockButtonClicked.connect(self._unlockCurrentStep)
        self._externalMeshPage.showMeshRequested.connect(self._showExternalMesh)
        self._externalMeshPage.meshInfoRequested.connect(self._showExternalMeshInfo)
        self._externalMeshPage.startWorkflowRequested.connect(self._startAuthoredWorkflow)
        self._externalMeshPage.returnExternalRequested.connect(self._returnExternalMesh)

        self._pages[Step.GEOMETRY].geometryRemoved.connect(self._geometryRemoved)
        # DP-301. The controls that finish `3. Preparation` live on the page;
        # the route off a step lives here. This is the one wire between them.
        self._connectPreparationProceed()

        # R86. The task rows paint from a graph snapshot the engine branch
        # holds in memory, and only the branch's own buttons refreshed it. A
        # page that moved a task through the facade left the tree showing the
        # state before the change: after Base Grid's Reset the store read
        # `configured` with every later stage `stale`, while four checkmarks
        # stayed on screen -- MEASURED on venturi.stl, and surviving a
        # navigate-away-and-back, because nothing re-read the file. Both
        # signals every StepPage already emits now say so.
        for page in self._pages.values():
            page.stepReset.connect(self._refreshBranch)
            page.stepCompleted.connect(self._refreshBranch)
        self._pages[Step.GEOMETRY].bringingIn.connect(self._geometryComing)

    def _beginRoute(self) -> int:
        """Claim the content panel for one navigation, and say which (R149)."""
        self._routeGeneration += 1
        return self._routeGeneration

    def _routeSuperseded(self, generation: int) -> bool:
        """Whether a later navigation has taken the panel over (R149)."""
        return self._routeGeneration != generation

    def _isWorkingStep(self, step):
        return step == self._workingStep

    def _legacyPageFor(self, widget):
        """The StepPage that owns ``widget``, and the step it sits at."""
        for step, page in self._pages.items():
            if getattr(page, '_widget', None) is widget:
                return step, page
        return None, None

    @qasync.asyncSlot(object)
    async def _showBranchPage(self, widget):
        if self._externalMeshMode or not self._ui.navigation.isEnabled():
            return
        # A snappy task node routes to the Designer widget that a legacy
        # StepPage owns. Raising that widget is not the same as opening the
        # page: `show()` is what loads it. Without this, Base Grid arrived
        # with its entire Grid Span still reading the designer's "TextLabel",
        # no domain outline drawn, and every field showing a constructor
        # default rather than what the case holds.
        #
        # The mirror-image `hide()` is deliberately *not* called here. On a
        # task node the page's own action button is what saves -- and a blind
        # save on the way out writes the task's fields, which `configure()`
        # answers by moving a PASSED task to CONFIGURED and re-locking
        # everything downstream. Merely looking at a finished Base Grid would
        # have un-finished it.
        generation = self._beginRoute()
        step, page = self._legacyPageFor(widget)
        self._sceneVisible = False
        self._contentStack.show()
        if page is not None:
            # H8. `show()` gates the page's own action button on "is this the
            # working step", and branch navigation never advances
            # `_workingStep` -- so Snap arrived through its own tree node with
            # its Snap button greyed out, and the panel had no way to run the
            # stage it exists to run. Routing to a task node is the act of
            # standing on it.
            await page.show(not self._batchRunning, self._batchRunning)
            if self._routeSuperseded(generation):
                return
        self._branchPage = page
        self._branchWidget = widget
        self._updatePrerequisiteBanner(step)

        self._contentStack.setCurrentWidget(widget)
        self._buttons.hideAll()
        self._rememberPage(widget, self._methodBranch.currentToken)
        StepManager.drawBuiltModel(self)

    def _showScene(self):
        """Show the scene and display controls.

        Deliberately reachable in external-mesh mode: an opened mesh *is* a
        scene, and this is the only route to the actor tree, the section plane
        and the quality controls. Bailing out here used to leave a loaded
        polyMesh with no way to inspect it at all.
        """
        if not self._externalMeshMode and not self._ui.navigation.isEnabled():
            return
        # Synchronous, but it still has to take the panel away from any
        # awaiting navigation, or that one lands on top of the scene (R149).
        self._beginRoute()
        self._sceneVisible = True
        self._contentStack.show()
        self._contentStack.setCurrentWidget(self._scenePage)
        self._buttons.hideAll()
        self._rememberPage(self._scenePage)

    def _openStepAgain(self, step):
        """The row of the numbered step the case is on, pressed while a task
        page or the scene is open.

        DP-8127. 1. Geometry shows the bodies, and puts the mesh aside for
        them when it is shown: opened this way the mesh stayed over them.
        """
        away = self._contentStack.currentIndex() != step
        self._showWorkflowStep(step)
        if not away or step != Step.GEOMETRY or self._externalMeshMode:
            return

        async def shown():
            if self._contentStack.currentIndex() == step:      # still there
                await self._pages[step].show(self._isWorkingStep(step),
                                             self._batchRunning)
        self._geometryShown = asyncio.ensure_future(shown())

    def _showWorkflowStep(self, step):
        if self._externalMeshMode:
            return
        self._leaveBranchRoute()
        self._sceneVisible = False
        self._contentStack.show()
        self._contentStack.setCurrentIndex(step)
        current_widget = (
            self._contentStack.currentWidget()
            if hasattr(self._contentStack, 'currentWidget')
            else getattr(self._pages[step], '_widget', None)
        )
        self._rememberPage(current_widget)
        self._syncOutlineToStep(step)
        # DP-8080. A step after it can have locked this one since the page
        # was last shown: the tab had the padlock and the page was open.
        self._updatePrerequisiteBanner(step)
        self._updateControlButtons(step)

    def _leaveBranchRoute(self) -> None:
        """Stop holding the branch task the panel is moving off (DP-561).

        `_restoreBranchRoute` puts a refresh back on `_branchWidget`, which is
        right while the reader is on that task (R149) and wrong once a
        numbered step has been chosen. `_open` let go of it (DP-250); a click
        on a numbered row goes through `_moveToStep` or `_showWorkflowStep`
        instead, and neither did. MEASURED on the 0924 rerun, G6: from
        `4. Global sizing` a click on `1. Geometry` showed the Geometry page
        while a refresh inside the move put the highlight back on row 4.
        """
        self._branchPage = None
        self._branchWidget = None

    @qasync.asyncSlot()
    async def _showExternalMesh(self):
        if not self._externalMeshMode or app.window.meshManager is None:
            return
        await app.window.meshManager.load(0)
        # "Show mesh" means show the mesh *and* what you need to look at it.
        self._showScene()

    def followWorkflowMode(self) -> bool:
        """Load again when the case is no longer shown as what it is, an
        external mesh or a workflow of steps (DP-7830). True when it did."""
        resolution = app.workflowResolution
        external = resolution.workflow is WorkflowMode.MESH_EXTERNAL
        if external == self._externalMeshMode and (
                not external or resolution == self._externalResolution):
            return False
        self.load()
        return True

    def _showExternalMeshInfo(self):
        app.window.showMeshInfo()

    def _startAuthoredWorkflow(self):
        # The retained mesh is snapshotted by the transition service before
        # authored navigation becomes available.
        # Plan 50 IP19: asked without a nested event loop.
        messages.askQuestion(
            app.window, self.tr('Start meshing workflow'),
            self.tr('The external mesh will be retained as a recovery copy. '
                    'A future generated-mesh run may replace the current mesh. Continue?'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            then=lambda answer: answer == QMessageBox.StandardButton.Yes
            and StepManager._startAuthoredWorkflowConfirmed(self))

    def _startAuthoredWorkflowConfirmed(self):

        # C31-12. Scheduled: this copies the external polyMesh aside before it
        # answers, so it was one of the longer freezes in the window. The
        # resolution refresh and the reload still happen after it, and only
        # when it succeeded, exactly as the `try` did.
        def started(result):
            if isinstance(result, FailedResult):
                self._ui.statusbar.showMessage(result.message, 8000)
                return
            app.refreshWorkflowResolution()
            self.load()

        submit(app.facadeClient, 'workflow.start_authored', {}, then=started)

    def _returnExternalMesh(self):
        messages.askQuestion(
            app.window, self.tr('Return to external mesh'),
            self.tr('Restore the retained external polyMesh and suspend authored navigation?'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            then=lambda answer: answer == QMessageBox.StandardButton.Yes
            and StepManager._returnExternalMeshConfirmed(self))

    def _returnExternalMeshConfirmed(self):

        # C31-12. Scheduled for the same reason as the transition above: it
        # restores a retained polyMesh from disk before it answers.
        def returned(result):
            if isinstance(result, FailedResult):
                self._ui.statusbar.showMessage(result.message, 8000)
                return
            app.refreshWorkflowResolution()
            self.load()

        submit(app.facadeClient, 'workflow.return_to_external', {},
               then=returned)

    def _setWorkingStep(self, step):
        if self._externalMeshMode:
            return
        # DP-1084. Moving the working step onto a page does not lift the
        # result lock that holds it read-only.
        if step not in (getattr(self, '_resultLockedPages', None) or ()):
            self._pages[step].unlock()
        self._navigation.setWorkingStep(step)
        self._workingStep = step

        # Only write when the step actually moves. An unconditional commit is a
        # closed loop: the window refreshes on TRANSACTION_APPLIED, its refresh
        # calls load(), and load() lands here -- so re-recording the step the
        # case is already on re-entered the same refresh many times a second.
        # Plan 50 (DP-6341): asked through the view; the working copy is only
        # taken for a write (a 500-surface case copied 0.14 s every refresh).
        if not getattr(self, '_stepIsShownOnly', False) and int(
                configuration_view(app.facadeClient).getEnum('step')
                ) != int(step):
            db = app.facadeClient.checkout()
            db.setValue('step', step)
            # C31-12. Scheduled. This is reached from `load()`, which runs on
            # every applied transaction, so a blocking commit here put a
            # facade round trip inside the window's own refresh.
            submit(app.facadeClient, 'configuration.commit_working_copy',
                   {'working_copy': db, 'action': 'advance workflow step',
                    'reason': None, 'target': None})

        self.workingStepChanged.emit(step)

    def _open(self, step):
        if self._externalMeshMode:
            return
        self._pages[step].open()
        # DP-249. Opening a step is the decision that the workflow has
        # reached it, so the row stops being locked here -- before the
        # outline is asked to stand on it, not after. MEASURED on the
        # footer-only walk: `setCurrentStep` was handed `3. Preparation`
        # while that row was still disabled (a fresh case enables Geometry
        # alone), and `QAbstractItemView.setCurrentIndex` drops a disabled
        # index in silence. `_setWorkingStep` below enables the row two
        # lines too late, so the press that accepted the meshing method
        # left the highlight on `2. Mesh setup` and the walk stopped there.
        self._navigation.enableStep(step)
        # DP-250. And let go of the branch route on the way past. Every
        # applied transaction runs `load()`, which ends on
        # `_restoreBranchRoute()`; the press that opens this step commits
        # one, so the refresh it triggered put the panel straight back on
        # the branch page the press had just left. A redraw must not eject
        # a reader from a branch task (R149) -- but after a navigation the
        # workflow is no longer standing on that route, and holding the
        # widget is what says otherwise.
        self._branchPage = None
        self._branchWidget = None
        self._navigation.setCurrentStep(step)
        self._syncOutlineToStep(step)
        # R93. `setCurrentStep` moves the outline synchronously and leaves the
        # panel to `_moveToStep`, which is an async slot with several early
        # returns. Opening a case from File > Open recent painted the outline
        # with every step and the title bar with the case name while the panel
        # still read "No Case Open" and told the user to create one -- until
        # any outline row was clicked. Whether a case is open is not a
        # navigation decision, so the empty-case page goes as soon as one is.
        if self._contentStack.currentWidget() is self._emptyCasePage:
            self._contentStack.setCurrentIndex(int(step))
        self._setWorkingStep(step)

    def _syncOutlineToStep(self, step) -> None:
        """Point the outline at the row whose page is now on screen.

        R53. Only Geometry and Repair have top-level rows; every later step
        page is reached through the engine task that owns it, and
        `NavigationView.setCurrentStep` looks the step up in that top-level
        table. So moving the panel to Base Grid moved nothing in the outline
        and the highlight stayed on the row before it -- MEASURED as the
        outline reading `3. Region` beside a panel titled `Base Grid`. The
        outline is the only map of where the user is, so it names the page
        that is actually showing.

        `setBranchCurrent` answers False for a token the current engine does
        not publish, which is the right outcome: on Gmsh there is no snappy
        task row to stand on.
        """
        task_id = self._SNAPPY_STEP_TASKS.get(step)
        if task_id is None and step == Step.EXPORT:
            task_id = 'common.export'
        if task_id is None:
            # DP-561. A step with a row of its own was left to the mouse
            # press that chose it, and a refresh landing inside the move
            # re-selected the branch task being left. Say it here instead.
            setStepRow = getattr(self._navigation, 'setStepRowCurrent', None)
            if setStepRow is not None:
                setStepRow(step)
            return
        setCurrent = getattr(self._navigation, 'setBranchCurrent', None)
        if setCurrent is not None:
            setCurrent(TASK_TOKEN_PREFIX + task_id)

    @qasync.asyncSlot()
    async def _moveToStep(self, step, prev):
        if self._externalMeshMode:
            return
        generation = self._beginRoute()
        if step == prev:
            if self._sceneVisible:
                self._showWorkflowStep(step)
                return
            if self._contentStack.currentIndex() == step:
                return
            # F13. The content stack only ever moved off the empty-case page
            # as a side effect of a *step change*. Re-opening a case at the
            # step it was left on -- what Save-As does when the copy is
            # opened -- is not a change, so this returned early and the pane
            # still read "No Case Open" while the title bar named the case
            # and the outline listed every finished task. Showing the page is
            # this method's job whether or not the step moved.
            page = self._pages[step]
            self._leaveBranchRoute()
            await page.show(self._isWorkingStep(step), self._batchRunning)
            if self._routeSuperseded(generation):
                return
            self._displayedStep = step
            if self._stepLockHeld(step):
                page.lock()
            else:
                page.unlock()
            self._contentStack.setCurrentIndex(step)
            self._syncOutlineToStep(step)
            self._rememberPage(self._contentStack.currentWidget())
            self._updateControlButtons(step)
            self._updatePrerequisiteBanner(step)
            self.displayStepChanged.emit(step)
            return

        self._sceneVisible = False
        hidden = await self._saveLegacyPage(prev, self._pages[prev].hide)
        if self._routeSuperseded(generation):
            return
        if not hidden:
            self._navigation.setCurrentStep(prev)
            # DP-7887. The row went back without a word.
            left = self._pages[prev]
            ask = getattr(left, 'saveRefusal', None)
            reason = ask() if callable(ask) else ''
            if reason:
                self._reportNotSaved(reason, left)
            return
        # DP-561. The page being left is gone, so the branch task it may
        # have been standing on goes with it -- before the next await, where
        # a refresh would otherwise put the panel back on that task.
        self._leaveBranchRoute()

        page = self._pages[step]
        await page.show(self._isWorkingStep(step), self._batchRunning)
        if self._routeSuperseded(generation):
            return
        self._displayedStep = step
        if self._stepLockHeld(step):
            page.lock()
        else:
            page.unlock()

        self._contentStack.setCurrentIndex(step)
        self._syncOutlineToStep(step)
        current_widget = (
            self._contentStack.currentWidget()
            if hasattr(self._contentStack, 'currentWidget')
            else getattr(self._pages[step], '_widget', None)
        )
        self._rememberPage(current_widget)

        self._updateControlButtons(step)
        self._updatePrerequisiteBanner(step)
        self.displayStepChanged.emit(step)

    def _rememberPage(self, widget, token=None):
        """Record where the panel now stands, as a route (R195).

        `token` is the branch task this widget is showing, when it is
        showing one. Without it two different tasks are the same history
        entry, because they are the same widget.
        """
        if widget is None:
            return
        entry = (widget, token or None)
        moved = not self._routeHistory or self._routeHistory[-1] != entry
        if moved:
            self._routeHistory.append(entry)
        self._updateWizardActions()
        # DP-5711. A move to another row is a step boundary, where the case
        # is saved; a refresh that lands on the same row is not one.
        if moved:
            try:
                self.routeEntered.emit()
            except (AttributeError, RuntimeError):
                pass  # a stand-in manager has no signal to send it on

    def _currentRouteToken(self) -> str:
        """The branch row the footer is standing on, or nothing.

        DP-255. The footer used to read `self._methodBranch.currentToken`
        whatever page was on screen, and that token is the last branch task
        this *window* visited -- it survives a numbered step, a `Back`, and
        the closing of the whole case, because nothing resets it. MEASURED on
        the guided walk: leg one meshed `pipe` with Gmsh and exported it,
        leaving the token at `engine_task:common.export`; the window then
        opened a second case, and the footer on `1. Geometry` of that new
        case was graded by the export rule below -- no mesh in a case seconds
        old, so the button was dead, on the first row of a fresh workflow,
        with a tooltip that talked about saving this step. The walk had
        nowhere to go and the case could not be started at all.

        The row a press belongs to is a fact about the page in front of the
        reader. Only the branch shows task rows, so when the panel is on any
        other page there is no task token to grade, and the footer falls back
        to the plain forward label the numbered steps use.

        A stand-in panel that cannot say what it is showing -- the Region B
        harnesses put a plain object there -- is taken at its word that the
        branch is the page, which is what it was before this fix.
        """
        token = str(getattr(self._methodBranch, 'currentToken', '') or '')
        branch = getattr(self._methodBranch, 'branch', None)
        showing = getattr(self._contentStack, 'currentWidget', None)
        if branch is None or showing is None:
            return token
        if showing() is not branch:
            return ''
        # DP-6740. And of the branch, the row whose page is on screen: the
        # remembered token could name a finished row (Quality) while the
        # Export page stood under the Export row, and the footer read "Next".
        reconcile = getattr(self._methodBranch, 'reconcileWithShownPage', None)
        if callable(reconcile):
            return str(reconcile() or token)
        return token

    def _updateWizardActions(self):
        if not hasattr(self._ui, 'wizardBackButton'):
            return
        self._ui.wizardBackButton.setEnabled(
            self._caseOpen and (len(self._routeHistory) > 1
                                or StepManager._rowBefore(self) is not None))
        coming = _geometryIsComing(self)
        busy = _puttingBack()                                   # DP-9000
        enabled = (
            self._caseOpen
            and not self._batchRunning and not self._externalMeshMode
            # DP-240. A press that started a mesher used to leave its own
            # button live for the whole of the run, so the ordinary reflex
            # when nothing visibly happens -- click again -- queued a second
            # run of the same stage. Any of the half-dozen signals that repaint
            # this bar would switch it back on mid-run, so the guard has to be
            # read here and not only set once by the press.
            and not getattr(self, '_proceedBusy', False)
            and self._contentStack.isEnabled()
            and not coming and not busy)                        # DP-8103
        self._ui.wizardProceedButton.setEnabled(enabled)
        token = self._currentRouteToken()
        # DP-238. Plan 32 §4.2/§4.3. One table, keyed by the row, read here.
        # This button used to write its own labels, four names for one act
        # until Plan 30 WP-09 cut them to three names for nine acts. That
        # vocabulary was private to the footer, so the only cure anyone could
        # apply was to make it smaller. What the press does is a fact about
        # the row, and the row is where it is now written.
        ask = getattr(self._methodBranch, 'proceedLabel', None)
        label, tip = ask(token) if ask is not None else DEFAULT_PROCEED
        # `&` is Qt's mnemonic marker: handed over singly it vanishes and
        # underlines whatever follows it.
        self._ui.wizardProceedButton.setText(self.tr(label).replace('&', '&&'))
        self._ui.wizardProceedButton.setToolTip(                # DP-8651
            self.tr('Geometry is still coming in. Proceed opens when it is '
                    'shown.') if coming else self.tr(busy or tip))
        more = getattr(self._ui, 'wizardProceedMore', None)
        if more is not None:
            # DP-9245. During a run the menu has nothing to offer, and its
            # arrow left the button too narrow for *Generate & Proceed*.
            running = (self._batchRunning
                       or getattr(self, '_proceedBusy', False))
            more.setVisible(not running and self._footerMenuPossible())
            more.setEnabled(enabled)
        if token.endswith('common.export'):
            # R50. It was live on a case with no geometry, no region and no
            # mesh, where it can only lead to a failure or an empty case
            # directory. The page knows whether there is a mesh to write.
            canExport = getattr(self._pages.get(Step.EXPORT), 'canExport', None)
            if canExport is not None:
                self._ui.wizardProceedButton.setEnabled(enabled and canExport())
            # UXA7 (#56). After a successful export the primary opens the
            # folder; any change to the form brings Export back.
            from foammesh.view.export.export_form import inline_export_page
            ask = getattr(inline_export_page(), 'proceedOverride', None)
            override = ask() if ask is not None else None
            if override is not None:
                self._ui.wizardProceedButton.setText(
                    override[0].replace('&', '&&'))
                self._ui.wizardProceedButton.setToolTip(override[1])
            else:
                # DP-7069. Not live under the red line that says the
                # destination is refused: the press could only say it again.
                refused = getattr(inline_export_page(), 'destinationRefusal',
                                  None)
                if refused is not None and refused():
                    self._ui.wizardProceedButton.setEnabled(False)
                # DP-8117. Nor on a page that waits for another step.
                waits = getattr(inline_export_page(), 'waitsFor', None)
                waits = waits() if waits is not None else ''
                if waits:
                    self._ui.wizardProceedButton.setEnabled(False)
                    self._ui.wizardProceedButton.setToolTip(waits)

    def footerMenuActions(self) -> list:
        """What the primary button's drop-down offers on this page.

        Plan 40 UXA4 (#23, #24). ``(object name, label, tooltip, callback)``,
        only for the acts that can be pressed now: *Run to end* where a stage
        follows, *Preview only* and *Update preview* where an edit is
        pending. Quality and Export never offer *Run to end*, because
        nothing follows them.
        """
        token = self._currentRouteToken()
        if not token.startswith(TASK_TOKEN_PREFIX):
            return []
        if (self._batchRunning or getattr(self, '_proceedBusy', False)
                or not self._contentStack.isEnabled()):
            return []
        branch = getattr(self._methodBranch, 'branch', None)
        if branch is None:
            return []
        task_id = token[len(TASK_TOKEN_PREFIX):]
        actions = []
        offered = getattr(branch, 'runToEndOffered', None)
        if offered is not None and offered(task_id) and branch.runToEndEnabled():
            actions.append((
                'footerRunToEnd', self.tr('Run to end'),
                branch.runToEndTooltip(), branch.pressRunToEnd))
        # Plan 43 LY13 (D4): the acts of every page the row settles, not only
        # the row's own (`Publish again` belongs to a substep).
        row_actions = getattr(branch, 'rowFooterActions', None)
        if row_actions is not None:
            actions.extend(row_actions(task_id))
        else:
            ask = getattr(branch.page(task_id), 'footerActions', None)
            if ask is not None:
                actions.extend(ask())
        return actions

    def _footerMenuPossible(self) -> bool:
        """Whether this page could ever offer something in the drop-down."""
        token = self._currentRouteToken()
        if not token.startswith(TASK_TOKEN_PREFIX):
            return False
        branch = getattr(self._methodBranch, 'branch', None)
        if branch is None:
            return False
        task_id = token[len(TASK_TOKEN_PREFIX):]
        offered = getattr(branch, 'runToEndOffered', None)
        if offered is not None and offered(task_id):
            return True
        has = getattr(branch.page(task_id), 'hasEditsToCommit', None)
        if has is not None and has():
            return True
        row_actions = getattr(branch, 'rowFooterActions', None)
        return bool(row_actions is not None and row_actions(task_id))

    def _fillFooterMenu(self) -> None:
        more = getattr(self._ui, 'wizardProceedMore', None)
        menu = more.menu() if more is not None else None
        if menu is None:
            return
        menu.clear()
        actions = self.footerMenuActions()
        for name, label, tooltip, callback in actions:
            action = menu.addAction(label)
            action.setObjectName(name)
            action.setToolTip(str(tooltip or ''))
            action.triggered.connect(lambda _checked=False, cb=callback: cb())
        if not actions:
            action = menu.addAction(self.tr('Nothing else to do on this page'))
            action.setObjectName('footerNothingElse')
            action.setEnabled(False)

    def _proceedWillRun(self) -> bool:
        """Whether pressing Proceed now runs a utility rather than just saving.

        Only a Proceed that produces something has to have somewhere to put
        it; a Proceed that opens the next form does not (H10, H11).
        """
        widget = self._contentStack.currentWidget()
        branch = self._methodBranch.branch
        if branch is not None and widget is branch:
            return self._proceedRuns(self._methodBranch.currentToken)
        step, _page = self._legacyPageFor(widget)
        if step is None:
            return False
        if step == Step.EXPORT:
            return True
        task_id = self._SNAPPY_STEP_TASKS.get(step)
        if (task_id is None or branch is None or branch.engine_id != 'snappy'
                or task_id == 'snappy.domain_regions'
                or (branch.is_accepted(task_id)
                    and not self._skipIsContradicted(branch, task_id))):
            return False
        if not self._taskIsConfigured(task_id):
            return False
        return True

    @staticmethod
    def _preparationVerdict(page):
        """What the Preparation page says Proceed may do, or None.

        Plan 32 W3. The page holds the readiness report and the recorded
        decision; asking it, rather than re-deriving either here, is what
        keeps the wizard from refusing a geometry the page calls ready or
        naming a finding the table does not show. None means it cannot say
        -- no case, no report, a read that raised -- and the caller falls
        back to what it did before rather than treating silence as a no.
        """
        ask = getattr(page, 'preparationVerdict', None)
        if ask is None:
            return None
        try:
            return ask()
        except Exception:
            return None

    @staticmethod
    def _repairIsPrepared(page, verdict=None) -> bool:
        """Whether Proceed may leave Preparation (R203, Plan 32 W3).

        Two ways to be true, and both end with a prepared revision the
        meshers can read. Either one exists already, or the checks found
        nothing that needs a written reason, in which case this press is
        enough to record and freeze one -- repair is optional (Plan 32
        section 2), so a clean geometry does not owe the user a visit to a
        repair tab.

        The page answers this for the outline already. A page that cannot
        answer -- no facade session, a readiness call that raises -- does not
        get to block the wizard; the run refuses on its own and says why.

        ``verdict`` is the page's own answer when the caller already has it,
        so the question is asked once per press; left out, the page is asked
        here. The predicate is the same either way.
        """
        if verdict is None:
            verdict = StepManager._preparationVerdict(page)
        if verdict is not None:
            return bool(verdict.can_proceed or verdict.accept_as_is)
        ask = getattr(page, 'isNextStepAvailable', None)
        if ask is None:
            return True
        try:
            return bool(ask())
        except Exception:
            return True

    async def _requireSavedCaseBeforeProceed(self) -> bool:
        """Settle where the case lives before Proceed runs anything (H10)."""
        if not app.isScratchCase() or not self._proceedWillRun():
            return True
        return await app.window._requireSavedCase(self.tr('meshing'))

    # DP-239. `_proceedRunsPipeline` used to live here, and its one reader was
    # the footer tooltip that offered to run every remaining stage of the
    # engine -- the promise `Run to end` exists to make, made a second time by
    # a control standing next to it. The promise went back to the branch
    # heading; the predicate had nothing left to answer.

    def _proceedRuns(self, token: str) -> bool:
        """Whether Proceed on this task has to run something before moving on."""
        branch = self._methodBranch.branch
        if branch is None or not token.startswith(TASK_TOKEN_PREFIX):
            return False
        task_id = token[len(TASK_TOKEN_PREFIX):]
        if branch.is_accepted(task_id) and not self._skipIsContradicted(
                branch, task_id):
            return False
        # R181. `_proceedWillRun` already knew this row will not run, and the
        # label asked a second method that did not -- so the button read
        # `Run & Proceed` on a task the settle path was about to skip. Two
        # answers to the same question is how a button comes to promise
        # something the code below it never intended to do.
        if not self._taskIsConfigured(task_id):
            return False
        from foammesh.core.facade.domain_operations import CHECK_TASK_OPERATIONS
        return (task_id in CHECK_TASK_OPERATIONS
                or bool(branch.task_info(task_id).get('run_gated')))

    def _rowBefore(self):
        """DP-9300. A case reopened on a later step has no way walked to it,
        and Back was gone: it then goes to the step before."""
        ask = getattr(getattr(self, '_navigation', None), 'previousRow', None)
        return ask() if callable(ask) else None

    def _wizardBack(self):
        """Return to the preceding visited page without touching Region C."""
        if len(self._routeHistory) < 2:
            row = StepManager._rowBefore(self)
            if row is not None:
                self._routeHistory.clear()
                self._navigation.activateRow(row)
            return
        self._routeHistory.pop()
        widget, token = self._routeHistory[-1]
        if token:
            # R195. Back into an engine task goes through the door the
            # outline uses. Raising the branch widget on its own left the
            # branch standing on the task the user had just left, the
            # outline highlighting it, and the panel showing something
            # else -- and Proceed then answered for whichever of the two
            # it asked. Routing re-records the entry, so drop it first.
            self._routeHistory.pop()
            if self._methodBranch.route(token):
                self._updateWizardActions()
                return
            self._routeHistory.append((widget, token))
        step = _numberedStepOf(getattr(self, '_pages', None), widget)
        # DP-7254. An engine page covers the numbered step without changing
        # `_displayedStep`, so Back from the first engine row onto that step
        # counted as no move: only the page was raised, the bar, title and
        # outline stayed on the engine row, and the next refresh went there.
        onEnginePage = getattr(self, '_branchWidget', None) is not None
        if step is not None and (
                onEnginePage or step != getattr(self, '_displayedStep', None)):
            # DP-7066. Back onto a numbered step's page (Geometry, after
            # Proceed took the panel to Preparation) only raised the page:
            # the step bar and the sheet title stayed on the step left
            # ("2 Preparation" over the Geometry list). It goes through the
            # door the step bar itself uses, which moves the bar, the title
            # and the outline with the page; the history entry it records is
            # the one already on top, so nothing is added.
            navigation = getattr(self, '_navigation', None)
            setCurrent = getattr(navigation, 'setCurrentStep', None)
            if callable(setCurrent):
                setCurrent(step)
                self._updateWizardActions()
                return
        self._contentStack.setCurrentWidget(widget)
        self._updateWizardActions()

    def _findRunToEnd(self):
        """The branch heading's `Run to end`, found the way the branch names it.

        By object name rather than by attribute, so the wizard can reach a
        control it does not own without either file importing the other, and
        so a branch stand-in that is not a real widget simply has none.
        """
        branch = getattr(self._methodBranch, 'branch', None)
        find = getattr(branch, 'findChild', None)
        if find is None:
            return None
        return find(QPushButton, 'branchRunCompleteMesh')

    @contextmanager
    def _proceedInFlight(self):
        """Hold both forward controls dead for the length of one press.

        DP-240. Proceed on a generation row starts a mesher and then awaits
        it; the button stayed live for the whole of that wait, and so did
        `Run to end` beside it, so the ordinary reflex when nothing visibly
        happens -- click again -- queued a second run of the same stage
        against the same case directory. The graph refuses nothing here: while
        the first run is in flight the task is still runnable.

        A context manager, because the restore has to happen on every way out
        of the press: a refusal, and a mesher that dies raising through the
        whole stack. A failed run is when the button matters most -- left dead
        it turns a failure into a hang and the case into a dead end.

        `Run to end` is restored by asking the branch to grade it again, not
        by switching it on: it is disabled for its own reasons too, and
        handing back a control the branch had refused would be the same defect
        with the sign flipped.
        """
        self._proceedBusy = True
        branch = getattr(self._methodBranch, 'branch', None)
        if branch is not None:
            branch.told_in_act = set()                      # DP-8157
        button = getattr(self._ui, 'wizardProceedButton', None)
        if button is not None:
            button.setEnabled(False)
        runToEnd = self._findRunToEnd()
        if runToEnd is not None:
            runToEnd.setEnabled(False)
        try:
            yield
        finally:
            self._proceedBusy = False
            if branch is not None:
                branch.told_in_act = None
            self._updateWizardActions()
            grade = getattr(getattr(self._methodBranch, 'branch', None),
                            '_gradeRunAll', None)
            if grade is not None:
                grade()
            elif runToEnd is not None:
                runToEnd.setEnabled(True)

    def _preparingLine(self) -> str:
        return self.tr('Preparing the geometry for the next step…')

    def _barSaysPreparing(self) -> bool:
        bar = self._ui.statusbar
        shown = getattr(bar, 'currentMessage', None)
        return shown is None or shown() == bar.shortened(self._preparingLine())

    @contextmanager
    def _preparingGeometry(self):
        """DP-9014. Proceed on Preparation takes seconds on a CAD file: the
        button waits and the status line says so, as for a run."""
        with self._proceedInFlight():
            self._ui.statusbar.showMessage(self._preparingLine())
            try:
                yield
            finally:
                clear = getattr(self._ui.statusbar, 'clearMessage', None)
                if clear is not None and self._barSaysPreparing():
                    clear()

    @staticmethod
    def _geometryToProceedFrom(page) -> bool:
        """DP-7161. Whether the Geometry step holds anything to prepare.

        Asked of the page (``isNextStepAvailable``: a geometry row in the
        case). A page that cannot answer is not held back by this.
        """
        available = getattr(page, 'isNextStepAvailable', None)
        if not callable(available):
            return True
        try:
            return bool(available())
        except Exception:                                    # noqa: BLE001
            logger.debug('the Geometry step could not say whether it holds '
                         'geometry', exc_info=True)
            return True

    @qasync.asyncSlot()
    @_one_press_at_a_time
    async def _wizardProceed(self):
        """Settle the current task, then advance to the next one that is open.

        Settling is what was missing. Every task starts locked until its
        prerequisites are accepted, and Proceed only ever saved the page: the
        next row never unlocked and the button silently did nothing, for
        both engines. Now a manual task is accepted, a check task is run and
        a run-gated task is run -- and only a task that came out of that
        accepted lets the wizard move on.
        """
        if self._batchRunning or self._externalMeshMode:
            return
        # DP-240. The dead button is the guard a user sees; this is the one
        # that holds when the press arrives another way -- a shortcut, a
        # repaint race that re-enabled the button, a queued click delivered
        # after the run began.
        if getattr(self, '_proceedBusy', False):
            return
        _drop_stayed(self)
        busy = _puttingBack()
        if busy:                                                # DP-9000
            self._sayStayed(self.tr(busy))
            return
        # H10. The save this app demands before it will mesh used to be asked
        # for from inside the run -- after this method had already taken hold
        # of the branch widget, the task page and the task id. Saving relocates
        # the case and re-opens it, which rebuilds all three, so the settle
        # that followed was answered against dead objects: it failed, nothing
        # visible happened, and the click had to be made a second time. Ask
        # before anything is captured, and the first click is the one that
        # runs.
        if not await self._requireSavedCaseBeforeProceed():
            return
        widget = self._contentStack.currentWidget()
        if widget is self._scenePage:
            self._open(Step.GEOMETRY_REPAIR)
            return

        # A stand-in for the branch (the Region B harnesses use one) has no
        # field pages to offer, and being asked for one must not be an error --
        # so it is read through `getattr`.
        field_page_token = getattr(self._methodBranch, 'fieldPageToken', None)
        field_token = field_page_token(widget) if field_page_token else None
        if field_token is not None:
            await self._proceedFromFieldPage(widget, field_token)
            return

        page_by_widget = {
            getattr(page, '_widget', None): (step, page)
            for step, page in self._pages.items()
        }
        mapped = page_by_widget.get(widget)
        if mapped is not None:
            step, page = mapped
            with (self._preparingGeometry() if step == Step.GEOMETRY_REPAIR
                  else nullcontext()):
                saved = await self._saveLegacyPage(step, page.save)
            if not saved:
                ask = getattr(page, 'saveRefusal', None)
                self._reportNotSaved(ask() if callable(ask) else '', page)
                return
            if step == Step.GEOMETRY:
                # Plan 32 section 4.1. Geometry used to walk straight on to
                # the repair page, which then asked the user to prepare a
                # geometry for a method nobody had chosen -- and the method
                # decides what preparing it means, because only Gmsh reads
                # the import and healing settings that page now carries.
                # Plan 54 R5: the mesher is chosen when the case is made, so
                # the order is Geometry, Preparation, then the mesher's rows.
                #
                # DP-7161. Not with nothing on it. MEASURED in the manual
                # round (lanes N1, N4, N5): a new case whose import had not
                # landed was proceeded over the local API; the empty step
                # was locked, Preparation refused to open, and the case sat
                # on "Locked: this geometry has been prepared" over "No
                # geometry yet" with Import file... shut, so Generate said
                # "nothing to mesh". The footer button is dead on an empty
                # step; this holds for every other way a press arrives.
                if _geometryIsComing(self):
                    self._ui.statusbar.showMessage(self.tr(
                        'The geometry is still being added to the case. Go '
                        'on when the list shows it.'), 8000)
                    return
                if not self._geometryToProceedFrom(page):
                    self._ui.statusbar.showMessage(self.tr(
                        'Import a file or add a shape before going on: '
                        'there is no geometry to prepare yet.'), 8000)
                    return
                await self._lockStep(self._SETUP_STEP_IDS[Step.GEOMETRY])
                self._open(Step.GEOMETRY_REPAIR)
                return
            if step == Step.GEOMETRY_REPAIR:
                # R203. MEASURED on tee_gmsh_r2: Proceed walked off this page
                # having prepared nothing, nine tasks ran green on the
                # unprepared geometry, and Compute Mesh was then refused with
                # "prepare the geometry before running Gmsh" -- a sentence
                # that named no page and lived for ten seconds in the status
                # bar. The engines read PreparedGeometryStore.current(), which
                # only the Repair tabs write; the page already knows whether
                # one exists, and Proceed never asked it. Preparing on the
                # user's behalf is not the fix: accepting geometry the checks
                # call blocked is a decision with a written reason attached.
                #
                # DP-246/DP-247. A geometry the checks call ready is not
                # that geometry. MEASURED on the unit cube: the refusal
                # below fired on a surface with no finding at all, and
                # reaching the first engine row from here took three more
                # controls -- the "Use as-is" tab, its button, and Proceed
                # again -- to record a decision nobody was being asked to
                # weigh. And when there was something to weigh, the same
                # sentence named none of it. The page is asked once, and
                # its answer decides both: prepare here and go on, or stay
                # and say what must be fixed, in the words the findings
                # table above is already using.
                #
                # DP-301. The body of this branch is now `_proceedFromPreparation`,
                # because the page grew controls that finish this step --
                # `Use as-is and proceed`, `Apply repairs and proceed`,
                # `Apply wrap and proceed` -- and a second copy of the route
                # is a second answer to "which row comes next".
                with self._preparingGeometry():
                    refusal = await self._proceedFromPreparation(page)
                if refusal:
                    self._sayStayed(refusal)
                    # DP-9084. On the page too: the status bar cuts it.
                    say = getattr(page, 'showProceedRefusal', None)
                    if callable(say):
                        say(refusal)
                return
            if self._engineId() == 'unselected':
                # R52 / Plan 54 R5 (decision 12). Only an old case has no
                # mesher; it is asked for one, once, as on open.
                await self.askRouteForOldCase()
                return
            # DP-240. The legacy snappy pages run their stage through
            # `runInBatchMode`, so this press is a run too and is held the
            # same way.
            with self._proceedInFlight():
                if not await self._settleLegacyTask(step, page):
                    return
                own_task = self._SNAPPY_STEP_TASKS.get(step)
                if own_task:
                    await self._lockStep(own_task)
                await self._advanceFromLegacyStep(step)
            return

        branch = self._methodBranch.branch
        if widget is branch and branch is not None:
            task_page = branch.stack.currentWidget()
            # DP-5737. The press belongs to the row it was made on. Every
            # await below lets the window run, and a person who clicks
            # another row while this one commits (the Sizing commit takes a
            # second or two) used to have that row settled, locked and
            # stepped past: the token was read after the commit.
            # DP-6740. The row of the page on screen, which the remembered
            # token is brought to, so the check below compares like with like.
            reconcile = getattr(self._methodBranch, 'reconcileWithShownPage',
                                None)
            token = (reconcile(adopt=True) if callable(reconcile)
                     else self._methodBranch.currentToken)
            if not await commit_page_edits(task_page, branch):
                # DP-254. A press that will not move says why. It used to
                # return here without a word, which read as a dead button.
                reason = getattr(task_page, 'last_save_refusal', '')
                self._sayStayed(
                    _with_reason(self.tr(
                        'The edits on this step were not saved, so the '
                        'workflow stayed here.'), reason) if reason else
                    self.tr('The edits on this step were not saved, so the '
                            'workflow stayed here. Correct them and press '
                            'Proceed again.'), 12000 if reason else 8000)
                return
            # DP-7794. What the run would refuse of this step is said here,
            # and the step is not marked done with it.
            refuses = getattr(task_page, 'proceedRefusal', None)
            reason = refuses() if callable(refuses) else ''
            if reason:
                self._sayStayed(reason)
                self._updateWizardActions()
                return
            task_id = self._taskIdForToken(token, task_page)
            # DP-7719. The mesh this step would check is gone (an unlock takes
            # it), and the check could only say so in a box.
            again = step_to_mesh_again(
                getattr(self._methodBranch, 'branch', None),
                TASK_TOKEN_PREFIX + str(task_id or ''))
            if again:
                self._navigation.requestBranch(again[0])
                self._ui.statusbar.showMessage(
                    self.tr('This case has no mesh to check.') + ' '
                    + how_to_mesh_again(self._methodBranch.branch, again[1]),
                    12000)
                # DP-9299. That step still stands as done: its page would
                # open locked. The unlock is asked for there.
                branch = self._methodBranch.branch
                made_by = branch.stepToMesh()
                if made_by == branch.lostMeshStep():
                    branch.requestUnlock(made_by)
                return
            if task_id == 'common.export':
                # Plan 30 WP-09. Export is a branch task on both engines now,
                # so its Proceed comes through here rather than through the
                # legacy step path -- and it writes a file, it does not mesh.
                await self._proceedFromExport()
                self._updateWizardActions()
                return
            # DP-240. Everything past this line can start a mesher, so both
            # forward controls stay dead until the press settles -- whichever
            # way out of it the press takes.
            with self._proceedInFlight():
                settled = not task_id or await self._settleRow(
                    branch, task_page, task_id)
                # The outline is repainted whichever way the press went. It
                # used to be repainted only on the way forward, so a press
                # that refused left the row painted as it had been before --
                # and a row whose substep had just failed was painted green
                # by the settle that preceded it. The reader was left with a
                # button that did not move, a sentence that expires in eight
                # seconds, and an outline saying the step was done.
                if closed_case.left():
                    return                                  # DP-8104
                self._methodBranch._syncChildren()
                if not settled:
                    return
                if task_id:
                    await self._lockStep(task_id)
                if self._methodBranch.currentToken != token:
                    # The person opened another row meanwhile: stay there.
                    self._updateWizardActions()
                    return
                next_token = self._methodBranch.nextAvailableTaskToken(token)
                if next_token:
                    self._navigation.requestBranch(next_token)
                    return
                self._reportNoNextTask()

    async def _advanceFromLegacyStep(self, step) -> None:
        """Open whatever follows a legacy snappy step page."""
        self._methodBranch._syncChildren()
        # A7. `currentToken` is whatever branch node was last routed to,
        # and a legacy step page reached through the outline never routes
        # one -- so Proceed resolved "the next task" against a stale row
        # and re-opened work the user had already finished. The step knows
        # which task it stands for; ask that.
        own_task = self._SNAPPY_STEP_TASKS.get(step)
        token = (TASK_TOKEN_PREFIX + own_task if own_task
                 else self._methodBranch.currentToken)
        next_token = self._methodBranch.nextAvailableTaskToken(token)
        if next_token:
            self._navigation.requestBranch(next_token)
        elif step == Step.EXPORT:
            await self._proceedFromExport()
        else:
            self._reportNoNextTask()

    async def _proceedFromFieldPage(self, page, token: str) -> None:
        """Save a field-group page, then open the outline row beneath it.

        UX-11 / DP-227. This method knew the method page, the scene page,
        the `_pages` table keyed by Step, and the engine branch. The two
        field-group rows the outline now opens with -- `1. Mesh intent` and
        `2. Execution` -- were in none of them, so Proceed on either
        returned without a transition and without a message: on the first
        two screens of the workflow the only forward control did nothing at
        all, and nothing said why.

        The route is asked of the outline, which is the one place that
        knows what row follows what, so replacing these two rows with a
        single Mesh setup page later changes nothing here.
        """
        if not await page.save():
            self._reportNotSaved(getattr(page, 'last_save_refusal', ''), page)
            return
        route = self._navigation.nextOutlineRoute(token)
        if route is None:
            # Never silent. `_reportNoNextTask` is the sentence the engine
            # branch already uses when Proceed has nowhere to go.
            self._reportNoNextTask()
            self._updateWizardActions()
            return
        kind, value = route
        if kind == 'token':
            self._navigation.requestBranch(str(value))
        else:
            # Not `_open`: that records a new working step in the case, and
            # a reopened case standing on a later step would be regressed to
            # Geometry by a click on Proceed. This is exactly what clicking
            # the outline row does.
            self._navigation.setCurrentStep(Step(int(value)))
        self._updateWizardActions()

    def _reportNotSaved(self, reason, page) -> None:
        """DP-7887. Why *page* did not save, so Proceed or a row stayed on it.

        Said on the page too where it has a line for that: the status bar
        cuts a sentence of this length.
        """
        say = getattr(page, 'showProceedRefusal', None)
        if reason and callable(say):
            say(reason)
        if not reason:
            self._ui.statusbar.showMessage(
                self.tr('Resolve the validation errors before proceeding.'),
                5000)
            return
        self._ui.statusbar.showMessage(_with_reason(self.tr(
            'The edits on this page were not saved, so the workflow stayed '
            'here.'), reason), 12000)

    def _reportNoNextTask(self) -> None:
        """Say why Proceed stopped, and offer the row that is in the way.

        A8. When the next task's dependency was unaddressed, Proceed did
        nothing at all -- no dialog, no status line, no outline change -- so a
        blocked button and a dead button were indistinguishable.
        """
        blocked = self._methodBranch.firstBlockedTask()
        if blocked is None:
            self._ui.statusbar.showMessage(
                self.tr('Every step has been addressed.'),
                5000)
            return
        token, label = blocked

        def answered(answer) -> None:
            if answer == QMessageBox.StandardButton.Open and token:
                self._navigation.requestBranch(token)

        def offer() -> None:
            messages.askQuestion(
                app.window, self.tr('Nothing to proceed to'),
                self.tr('"{0}" is still locked, so there is no next task to '
                        'open.\n\nOpen it anyway to see what it is waiting '
                        'for?').format(label),
                QMessageBox.StandardButton.Open
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Open, then=answered)

        # Plan 37 UF20 follow-up: Proceed's task is current here, and a box
        # opened inside it has asyncio refuse (and drop) the tasks its nested
        # loop steps. The offer is opened on the loop's next turn instead.
        say(offer)

    def _reportBlockedTask(self, branch, task_id: str) -> None:
        """Name the prerequisite that is holding this task shut (A8)."""
        titles = self._methodBranch.taskTitles()
        # DP-144. The graph is the one that knows which prerequisites still
        # count, and an optional step nobody configured no longer does. A
        # branch double that predates the accessor still gets the old count.
        ask = getattr(branch, 'blocking_prerequisites', None)
        blocking = list(ask(task_id)) if callable(ask) else []
        if not blocking:
            info = branch.task_info(task_id) or {}
            blocking = [dep for dep in (info.get('depends_on') or ())
                        if not branch.is_accepted(dep)]
        if not blocking:
            self._ui.statusbar.showMessage(
                self.tr('Finish the earlier tasks before this one.'), 5000)
            return
        visible = getattr(branch, 'visibleTitles', None)
        names = ', '.join(visible(blocking) if callable(visible)
                          else (titles.get(dep, dep) for dep in blocking))

        def offer() -> None:
            # DP-9226. The box names the step that Open goes to: while the
            # first one named is locked itself, that is an earlier one.
            first = self._firstOpenable(branch, blocking[0])
            waiting = (visible([task_id])[0] if callable(visible)
                       else titles.get(task_id, task_id))
            if first == blocking[0] or first in HOSTED_TASKS:
                asked = self.tr(
                    '"{0}" is waiting on {1}.\n\nOpen the first one now?'
                ).format(waiting, names)
            else:
                asked = self.tr(
                    '"{0}" is waiting on {1}.\n\nOpen {2} now? It comes '
                    'first.').format(
                        waiting, names, visible([first])[0]
                        if callable(visible) else titles.get(first, first))
            messages.askQuestion(
                app.window, self.tr('Earlier task unfinished'), asked,
                QMessageBox.StandardButton.Open
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Open, then=answered)

        def answered(answer) -> None:
            if answer == QMessageBox.StandardButton.Open:
                first = self._firstOpenable(branch, blocking[0])
                if first in HOSTED_TASKS:
                    # DP-8426. It has no row to ask for: Preparation settles
                    # it, or Geometry while Preparation is shut behind that.
                    if not self._navigation.openStep(Step.GEOMETRY_REPAIR):
                        self._navigation.openStep(Step.GEOMETRY)
                    return
                first = owning_row(
                    str(getattr(branch, 'engine_id', '') or ''),
                    first) or first
                self._navigation.requestBranch(TASK_TOKEN_PREFIX + first)

        # Opened with no task current, as `_reportNoNextTask`'s is.
        say(offer)

    @staticmethod
    def _firstOpenable(branch, task_id: str) -> str:
        """The task to open for a blocker: ``task_id`` itself, or, while it
        is locked behind its own prerequisites, the first of those (DP-5740).

        Opening a locked row is refused, so "Open the first one now?" pointed
        at a blocker that was itself waiting did nothing and the question came
        back on the next press (window walk dp4216).
        """
        runnable = getattr(branch, 'is_runnable', None)
        ask = getattr(branch, 'blocking_prerequisites', None)
        if not callable(runnable) or not callable(ask):
            return task_id
        seen = {task_id}
        while not runnable(task_id):
            earlier = [dep for dep in (ask(task_id) or ()) if dep not in seen]
            if not earlier:
                break
            task_id = earlier[0]
            seen.add(task_id)
        return task_id

    #: Legacy snappy step pages and the tree task each one owns.
    _SNAPPY_STEP_TASKS = {
        Step.REGION: 'snappy.domain_regions',
        Step.BASE_GRID: 'snappy.base_grid',
        Step.CASTELLATION: 'snappy.castellation',
        Step.SNAP: 'snappy.snap',
        Step.BOUNDARY_LAYER: 'snappy.layers',
    }

    @staticmethod
    def _taskIdForToken(token: str, task_page) -> str | None:
        if token.startswith(TASK_TOKEN_PREFIX):
            return token[len(TASK_TOKEN_PREFIX):]
        return getattr(task_page, 'task_id', None)

    async def _saveFeedingPages(self, engine_id: str) -> bool:
        """DP-7201. Save the pages that edit what the whole run reads.

        True when there was nothing to save or it landed; a refusal is said
        in a warning and answers False, and the run does not start.
        """
        refusal = await self._feedingPagesRefusal(engine_id)
        if refusal:
            await AsyncMessageBox().warning(
                app.window, self.tr('Mesh not started'), refusal)
            return False
        return True

    async def _feedingPagesRefusal(self, engine_id: str) -> str:
        """``''`` when the pages feeding the run are saved, else why not."""
        from .engine_branch import _save_page_edits

        branch = getattr(getattr(self, '_methodBranch', None), 'branch',
                         None)
        if branch is None or getattr(branch, 'engine_id', None) != engine_id:
            return ''
        first = getattr(branch, '_run_all_task_id', None)
        task_id = first() if callable(first) else ''
        if not task_id:
            return ''
        return await _save_page_edits(branch, task_id, self.tr('the mesh'),
                                      whole=True)

    async def _runEnginePipeline(self, engine_id: str) -> None:
        if engine_id in ENGINE_REGISTRY.ids():
            await self._finishPipeline(engine_id)

    def _reportSkippedTask(self, task_id: str) -> None:
        """Say that a stage was skipped rather than run (R181).

        Skipping layers nobody configured is the right call, but the press
        that did it came from a button and the row it leaves behind is a thin
        dash in the outline that reads as a tick at a glance. MEASURED on
        tee_snappy_v2: Proceed advanced from Boundary Layers to Geometry
        Fidelity with the cell count unchanged at 15,197, no layers log and
        `snappy.layers: skipped` on disk -- and nothing on screen said so. A
        user who wanted layers and simply did not notice the empty
        Configurations table would ship a layerless mesh believing otherwise.
        """
        title = task_id
        branch = self._methodBranch.branch
        if branch is not None:
            # Plan 40 UXB1 (#13). Only a step with a row of its own is named:
            # a hosted task or a substep has no row, and "Curve controls was
            # skipped" named a step the outline does not show.
            engine_id = getattr(branch, 'engine_id', None)
            if task_id in HOSTED_TASKS or (
                    engine_id and task_id in substep_tasks(engine_id)):
                return
            title = str(branch.task_info(task_id).get('title') or task_id)
        if task_id == 'gmsh.periodic':
            # DP-9336. Nothing is set on the page, but the run is given the
            # pairs of Geometry.
            from foammesh.view.gmsh_workflow.periodic_page import (
                geometry_pair_names)
            try:
                names = geometry_pair_names(app.facadeClient.configuration())
            except Exception:                                # noqa: BLE001
                names = []
            if names:
                self._ui.statusbar.showMessage(
                    self.tr('{0}: set on Geometry ({1}).').format(
                        title, ', '.join(names)), 8000)
                return
        self._ui.statusbar.showMessage(
            self.tr('Skipped: {0} (nothing set).').format(title), 8000)

    # -- one route off Preparation (DP-301) ---------------------------------- #

    async def _proceedFromPreparation(self, page):
        """Finish `3. Preparation` and open whichever row comes next.

        DP-301, PREP-04/PREP-06. The footer's Proceed owned this walk, and the
        page's own controls owned half of it: `Use geometry as-is` recorded a
        decision, froze a revision, refreshed the page and stopped -- leaving
        the task hosted on this page unsettled and the reader on the step they
        had just finished, with a second press to find. Both controls call
        this, so there is one answer to what finishing preparation means.

        Returns ``None`` when the reader was moved on, and the sentence to say
        otherwise; ``''`` means the refusal was already reported where it
        happened.
        """
        verdict = self._preparationVerdict(page)
        if not self._repairIsPrepared(page, verdict):
            return (verdict.message if verdict is not None and verdict.message
                    else self.tr(
                        'Prepare the geometry before proceeding — the '
                        'meshers read the prepared revision, not the '
                        'import. Apply a repair plan, wrap it, or accept '
                        'it on the "Use as-is" tab.'))
        # Plan 54 R5. The mesher is chosen when the case is made (the start
        # sheet), so the row this press opens is the mesher's first step.
        # The tasks hosted on this page belong to the engine and are settled
        # before it opens (`_openAfterMethodAccepted`).
        if verdict is not None and verdict.accept_as_is:
            # The same two facade operations the "Use as-is" tab submits, in
            # the same order, with the same parameters: there is one way to
            # prepare a geometry, and nothing downstream can tell which
            # control asked for it.
            failure = await page.acceptGeometryAsIs()
            if failure is not None:
                # DP-7198. The page says it whole: no Use as-is advice
                # after a wrap, and one full stop however the reason ended.
                return page.asIsFailureText(failure)
            if closed_case.left():
                return ''                                   # DP-8104
        await self._lockStep(self._SETUP_STEP_IDS[Step.GEOMETRY_REPAIR])
        if self._engineId() == 'unselected':
            # Decision 12: an old case is asked for its mesher once.
            await self.askRouteForOldCase()
            return None
        await self._openAfterMethodAccepted()
        if (verdict is not None and verdict.accept_as_is
                and not closed_case.left() and self._barSaysPreparing()):
            # Said out loud. A decision recorded on someone's behalf that
            # they never see is not one they made. Last, so that the line
            # says what is being done until it is (DP-9014).
            self._ui.statusbar.showMessage(verdict.message, 8000)
        return None

    @qasync.asyncSlot()
    async def _preparationProceedRequested(self):
        """A control on the page asked for the route the footer takes."""
        page = self._pages.get(Step.GEOMETRY_REPAIR)
        if page is None or getattr(self, '_proceedBusy', False):
            return
        busy = _puttingBack()
        if busy:                                                # DP-9000
            page.showProceedRefusal(self.tr(busy))
            return
        # The footer saves the page before it prepares anything.
        with self._preparingGeometry():
            saved = await page.save()
        if not saved:
            ask = getattr(page, 'saveRefusal', None)            # DP-7887
            page.showProceedRefusal(
                (ask() if callable(ask) else '') or self.tr(
                    'Resolve the validation errors before proceeding.'))
            return
        with self._preparingGeometry():
            refusal = await self._proceedFromPreparation(page)
        if refusal:
            # Beside the control that was pressed, not in the status bar at
            # the bottom of a window the reader is not looking at.
            page.showProceedRefusal(refusal)

    def _connectPreparationProceed(self) -> None:
        """Let the Preparation page ask for the footer's own route."""
        page = self._pages.get(Step.GEOMETRY_REPAIR)
        requested = getattr(page, 'proceedRequested', None)
        if requested is not None:
            requested.connect(self._preparationProceedRequested)

    async def _settleHostedTasks(self) -> bool:
        """Settle the tasks that live on `3. Preparation` and have no row.

        DP-252. `HOSTED_TASKS` says it in words -- the task still exists,
        still has prerequisites and still has to be settled -- and nothing
        settled it. MEASURED by the footer-only walk on `pipe` for Gmsh:
        Preparation prepared the geometry, the press asked for the next row,
        and the status bar answered "Global sizing opens once Describe
        geometry is finished." Every Gmsh row depends on that task, the row
        that used to accept it was folded into this page, so the guided
        workflow ended on row 3 and no Gmsh case could be meshed from it.

        The band those questions now live in is already written by the press
        that gets here (DP-251), so this is the press that settles them: the
        page that asks a task's questions is the page that finishes it.

        A refusal stops the press. `_settleTask` has already said why, and
        this is the last thing standing between the reader and a row that
        will refuse to open with a sentence naming a step they cannot see.

        A branch that cannot answer `is_accepted` is a stand-in with no task
        graph behind it (the Region B harnesses use one), and asking it to
        settle anything is not a refusal -- it has nothing to settle.
        """
        branch = self._methodBranch.branch
        if branch is None or not hasattr(branch, 'is_accepted'):
            return True
        declared = [str(task.get('task_id') or '')
                    for task in getattr(branch, 'workflow_tasks', ())]
        for task_id in declared:
            if task_id not in HOSTED_TASKS:
                continue
            # No page is passed: a hosted task has no row and no page of its
            # own, and the one thing `_settleTask` reads a page for is the
            # stage a run-gated task runs. Hosting the questions of a task
            # that runs something is a different problem than this one.
            if not await self._settleTask(branch, None, task_id):
                return False
        self._methodBranch._syncChildren()
        return True

    async def _settleRow(self, branch, task_page, row_task_id: str) -> bool:
        """Settle every task the outline row owning ``row_task_id`` folds in.

        Plan 32 §4.2/§4.3 fold thirteen tasks into eight rows: `5. Quality` is
        one press and four tasks, `Generate mesh` one press and three. One
        press therefore has to settle all of them, in the order `ROW_TASKS`
        lists -- the row task first, because the substeps grade what it
        produced and settling one of them first would grade the previous run.

        A refusal stops the row where it happened and does not advance. When
        the refusal came from a substep the sentence names it: folding the row
        away took the substep's own red row with it, so without the name the
        reader is left with a button that did not move and no reason -- the
        dead-button symptom A8 exists to kill, one level down. A refusal from
        the row task itself is left alone, because `_settleTask` has already
        said why and a second sentence would overwrite the first.
        """
        engine_id = str(getattr(branch, 'engine_id', '') or '')
        tasks = row_tasks(engine_id, row_task_id)
        # Asked with a substep token -- a stale `currentToken` pointing at a
        # task the fold hid -- `row_tasks` answers the owning row, so the row
        # task is the head of that tuple and not the id this was called with.
        head = tasks[0] if tasks else row_task_id
        # DP-8696. One press, however many programs it starts: what an unlock
        # put aside stays until the last of them has ended well.
        async with one_command(branch) as command:
            command.finished = await StepManager._settleTasks(
                self, branch, task_page, tasks, head)
        return command.finished

    async def _settleTasks(self, branch, task_page, tasks, head) -> bool:
        for task_id in tasks:
            page = branch.page(task_id) or task_page
            branch.run_was_cancelled = False
            settled = await self._settleTask(branch, page, task_id)
            # DP-8457. A step that finished after a Cancel is done, and the
            # next one is not started.
            if settled and not getattr(branch, 'run_was_cancelled', False):
                continue
            if closed_case.left():
                return False                # DP-8104: nothing to say here
            if branch.run_was_cancelled:
                return False        # DP-8273: said, and nothing is to fix
            if task_id != head:
                # Plan 40 UXB4. The member that failed has no row of its
                # own, so the sentence does not name it.
                # Plan 37 UF4 DP-1025: and what to press once it is fixed,
                # named by the label the footer button carries on this row.
                try:
                    label = self._methodBranch.proceedLabel(
                        TASK_TOKEN_PREFIX + head)[0]
                except Exception:                           # noqa: BLE001
                    label = ''
                label = str(label or self.tr('Proceed'))
                self._ui.statusbar.showMessage(
                    self.tr('This step did not finish. The message shown '
                            'says why; fix that, then press "{0}" '
                            'again.').format(label), 8000)
            return False
        return True

    def _reportRunOnThisPage(self, task_id: str) -> None:
        """Say what to press once the run this page owns has finished.

        Plan 32 §4.2/§4.3. Both settle paths reach a row whose run the wizard
        cannot start for the reader, and both used to answer with a sentence
        naming a control by a name nothing on screen carries: Item E retired
        the three-word footer label for standing over nine different acts, so
        the one sentence that says what to press was pointing at a button that
        had been renamed per row. They said it two different ways as well,
        which is two sentences to keep in step with one table.

        One wording, and the name comes from the same table the footer reads,
        so neither the two paths nor the sentence and the button can part
        again.
        """
        label = self._methodBranch.proceedLabel(
            TASK_TOKEN_PREFIX + task_id)[0]
        self._ui.statusbar.showMessage(
            self.tr('Run this stage on this page, then press '
                    '"{0}".').format(label), 5000)

    async def _settleTask(self, branch, task_page, task_id: str) -> bool:
        """Bring an engine-branch task to an accepted state, or say why not."""
        from foammesh.core.facade.domain_operations import CHECK_TASK_OPERATIONS

        if branch.is_accepted(task_id) and not self._skipIsContradicted(
                branch, task_id):
            return True
        if not branch.is_runnable(task_id):
            self._reportBlockedTask(branch, task_id)
            return False
        info = branch.task_info(task_id)
        if (str(info.get('cardinality') or '').endswith('optional')
                and not self._taskIsConfigured(task_id)):
            # Plan 32 §5.2. This question used to be asked inside the
            # `run_gated` arm below, and Gmsh's five optional rows are not
            # run-gated, so none of them ever reached it: an empty Size
            # fields, Curve controls, Volume controls, Boundary layers or
            # Periodic pairs fell through to `accept`, and the outline drew a
            # finished row over a step that produced nothing. Optionality is
            # a property of the task, not of how the task is started, so it
            # is asked before the dispatch and not inside one arm of it.
            await record_transition(branch, task_id, 'skip')
            self._reportSkippedTask(task_id)
            branch.refresh_states()
            return branch.is_accepted(task_id)
        if task_id in CHECK_TASK_OPERATIONS:
            await record_transition(branch, task_id, 'run')
        elif str(info.get('engine_stage') or '') == 'checkMesh':
            # The QA row. It used to be hand-accepted here, which passed it
            # on whatever report happened to exist -- on the live snappy walk
            # the one from the base grid, three mutating stages earlier.
            await branch.run_mesh_check_async(task_id)
        elif info.get('run_gated'):
            stage = getattr(task_page, 'run_stage', None)
            if getattr(task_page, 'run_all_task_id', None) == task_id:
                await self._runEnginePipeline(branch.engine_id)
            elif stage:
                await branch.run_stage_async(task_id, stage)
            elif str(info.get('cardinality') or '').endswith('optional'):
                await record_transition(branch, task_id, 'skip')
                self._reportSkippedTask(task_id)
            else:
                # Plan 30 WP-09 / F-23: this used to click the task page's
                # hidden `Run complete mesh` button, which was never visible,
                # so the branch was unreachable in both senses.
                self._reportRunOnThisPage(task_id)
                return False
        else:
            await record_transition(branch, task_id, 'accept')
        if closed_case.left():
            # DP-8104. Its case was closed meanwhile: the steps on screen are
            # another case's, and this press neither locks nor opens one.
            return False
        branch.refresh_states()
        return branch.is_accepted(task_id)

    def _configurationFingerprint(self):
        """A digest of the authored configuration, or None if unreadable."""
        import hashlib
        import json
        client = getattr(app, 'facadeClient', None)
        reader = getattr(client, 'configuration', None)
        if reader is None:
            return None
        try:
            text = json.dumps(reader(), sort_keys=True, default=str)
        except Exception:                                    # noqa: BLE001
            return None
        return hashlib.sha1(text.encode('utf-8')).hexdigest()

    async def _saveLegacyPage(self, step, save) -> bool:
        """Save a legacy step page, and tell its task if the settings moved.

        Plan 37 UF3 DP-1036. The legacy snappy pages -- Base grid,
        Castellation, Snap, Boundary layer, Region -- commit their own
        working copies and sent no transition at all. A task that had
        already run stayed PASSED, `_settleLegacyTask` found it accepted and
        walked on, and the mesh on screen was the one made from the settings
        before the edit. The page cannot say whether its save changed
        anything, so the configuration is compared across it: a save that
        changed nothing keeps the result, one that did configures the task,
        which stales it and everything after it, so Proceed meshes again.
        """
        task_id = self._SNAPPY_STEP_TASKS.get(step)
        branch = getattr(getattr(self, '_methodBranch', None), 'branch', None)
        watched = (task_id is not None and branch is not None
                   and getattr(branch, 'engine_id', None) == 'snappy')
        before = self._configurationFingerprint() if watched else None
        saved = await save()
        if not saved or before is None:
            return saved
        after = self._configurationFingerprint()
        if after is None or after == before:
            return saved
        if branch.is_accepted(task_id):
            await record_transition(branch, task_id, 'configure')
            branch.refresh_states()
        return saved

    async def _settleLegacyTask(self, step, page) -> bool:
        """Advance the tree task a legacy snappy step page stands for.

        The legacy pages never sent a transition, so twelve of thirteen snappy
        rows stayed grey however far the user got. Region settings are a
        manual task and are accepted; the stage pages run their stage, and
        the facade records what ran.
        """
        task_id = self._SNAPPY_STEP_TASKS.get(step)
        branch = self._methodBranch.branch
        if task_id is None or branch is None or branch.engine_id != 'snappy':
            return True
        if branch.is_accepted(task_id) and not self._skipIsContradicted(
                branch, task_id):
            return True
        if not branch.is_runnable(task_id):
            self._reportBlockedTask(branch, task_id)
            return False
        if task_id == 'snappy.domain_regions':
            await record_transition(branch, task_id, 'accept')
        elif not self._taskIsConfigured(task_id):
            await record_transition(branch, task_id, 'skip')
            self._reportSkippedTask(task_id)
        else:
            runner = getattr(page, 'runInBatchMode', None)
            if runner is None:
                self._reportRunOnThisPage(task_id)
                return False
            if not await runner():
                return False
        branch.refresh_states()
        return branch.is_accepted(task_id)

    def exportPage(self):
        """The object that owns the format chooser and the export writers.

        Plan 30 WP-09. `common.export` is a registry page in both engine
        branches now; the writers are not duplicated onto it, they are called
        here, so the app keeps one implementation of "which operation writes
        which format" and one set of dialogs.
        """
        return self._pages.get(Step.EXPORT)

    async def showExportPage(self) -> str:
        """Bring up the Export page of the mesher in use; '' or why not.

        DP-7965. An export asked for while that page was not on screen did
        nothing and said nothing.
        """
        if self._externalMeshMode:
            return self.tr('This mesh was opened, not made here, so there is '
                           'no Export step.')
        if self._methodBranch.branch is None:
            return self.tr('Choose the target and the mesher first; the '
                           'Export step comes with them.')
        token = TASK_TOKEN_PREFIX + 'common.export'
        if not self._methodBranch.route(token):
            return self._methodBranch.lockRefusal(token) or self.tr(
                'The Export step cannot be opened yet: complete the steps '
                'before it first.')
        sheet = getattr(app.window, '_settingsSheet', None)
        if sheet is not None and sheet.is_minimised:
            sheet.set_minimised(False)
        page = self._methodBranch.branch.page('common.export')
        # The page is raised by a slot of its own, on the next turns.
        for _ in range(50):
            if self._contentStack.currentWidget() is self._methodBranch.branch \
                    and page.isVisible():
                return ''
            await asyncio.sleep(0.01)
        return self.tr('The Export step cannot be shown now. Open it from '
                       'the list of steps when the work on the way has ended.')

    async def _proceedFromExport(self) -> bool:
        """Proceed on the Export row exports. It does not re-mesh.

        This row used to fall through to ``_finishSteps``, which runs the
        selected engine's pipeline from the top -- so the last click of the
        wizard re-ran the mesh the user had just spent minutes producing,
        and still wrote no file. The row asks for one thing, so Proceed opens
        the format chooser and runs the writer that was picked.

        Accepting ``common.export`` is what completes the workflow, and it is
        only claimed when an export really succeeded.
        """
        page = self._pages[Step.EXPORT]
        opener = getattr(page, 'openExportDialog', None)
        if opener is None:                                # pragma: no cover
            return False
        exported = await opener()
        if not exported:
            return False
        branch = self._methodBranch.branch
        if StepManager._exportedUnchecked(branch):
            self._updateWizardActions()
            return True
        if branch is not None and not branch.is_accepted('common.export'):
            await record_transition(branch, 'common.export', 'accept')
            branch.refresh_states()
            self._methodBranch._syncChildren()
        lock = getattr(self, '_lockStep', None)
        if branch is not None and callable(lock):
            await lock('common.export')
        self._updateWizardActions()
        return True

    @staticmethod
    def _exportedUnchecked(branch) -> bool:
        """DP-7997. A mesh no check has read was written: the file is there,
        and the step is not done, since the check before it is not."""
        ask = getattr(branch, 'opensUnchecked', None)
        return bool(callable(ask) and ask('common.export'))

    def _acceptExportTask(self) -> None:
        """A finished export finishes the Export task (R104/R162).

        Measured on both engines: the dialog wrote a complete case and said
        "Export completed", and the Export row stayed grey -- the sixteen-task
        workflow had no reachable finished state. Only the wizard's own
        Proceed ever accepted the row, and pressing that re-opened the dialog
        with Project Name blank and Project Location back at the home folder,
        inviting a second copy in the wrong place. The page now says when a
        file has been written, whichever button asked for it.
        """
        branch = getattr(self._methodBranch, 'branch', None)
        if (branch is None or branch.is_accepted('common.export')
                or StepManager._exportedUnchecked(branch)):
            return
        branch._on_task_transition('common.export', 'accept')
        branch.refresh_states()
        self._methodBranch._syncChildren()
        self._updateWizardActions()

    def _skipIsContradicted(self, branch, task_id: str) -> bool:
        """Whether a skipped task now carries the configuration it lacked.

        R185. A skip is an answer to "is there anything to do here?", and it
        is the right answer while nothing is configured. It stops being an
        answer the moment something is. MEASURED on the live tee: Boundary
        Layers was proceeded past unconfigured and recorded `skipped`; a layer
        group was then added on that same page and Proceed pressed again --
        and because `SKIPPED` counts as accepted, the settle path returned
        `True` on its first line, ran nothing, said nothing, and moved on. The
        user configured a stage, asked for it, and was silently given the
        earlier refusal back.

        `is_accepted` is right everywhere else it is asked: a skipped optional
        task must not lock the rows behind it, must not hold up Export, and
        must not be re-asked on every repaint. The one place it is the wrong
        question is here, where the user has just pressed the button that
        means "do this task".
        """
        from foammesh.view.workflow_controls.configured import CONFIGURED_PATHS

        if branch is None or branch.task_state(task_id) != 'skipped':
            return False
        # Plan 32 §4.5. This used to end by naming the snappy layers row, so
        # the five Gmsh rows carrying the same question -- size fields,
        # curve controls, volume controls, boundary layers, periodic pairs --
        # answered `False` here however much the user had since put into them,
        # and every one of them kept its earlier refusal for the life of the
        # case. The row is looked up in a table now, so a sixth row is an
        # entry and not a sixth special case in a third method. A skip on a
        # task the table says nothing about is left alone: there is no
        # configuration of it that could contradict anything.
        if task_id not in CONFIGURED_PATHS:
            return False
        return self._taskIsConfigured(task_id)

    def _taskIsConfigured(self, task_id: str) -> bool:
        """Whether the optional row ``task_id`` has anything in it.

        The question is asked of storage and not of the page, because a page
        that was never opened has no dirty state, and "the user did not visit
        the tab" is not the same statement as "the user has nothing to put in
        it" -- which is exactly the difference a `Run to end` or a reload
        walks into. A task the table says nothing about is not optional and
        answers ``True``: a missing entry must never read as an empty row, or
        a required stage would be skipped by the press meant to run it.
        """
        from foammesh.view.workflow_controls.configured import (
            CONFIGURED_PATHS, task_is_configured)

        if task_id not in CONFIGURED_PATHS:
            return True
        try:
            db = app.facadeClient.checkout()
        except Exception:  # noqa: BLE001 - no case open means nothing in it
            return False
        return task_is_configured(db, task_id)

    def _showPipelineVerdict(self, payload: dict) -> None:
        show_run_verdict(getattr(app, 'window', None), payload)

    def _geometryComing(self, on: bool) -> None:
        """DP-8103. An import began, or what it brought is in the list."""
        self._pages[Step.GEOMETRY_REPAIR].holdReport(on)
        self._updateWizardActions()

    def expectStoreGeometry(self, on: bool) -> None:
        """DP-8103. Geometry a connected program changed is to be read."""
        self._pages[Step.GEOMETRY_REPAIR].holdReport(on)

    def programImports(self, on: bool) -> None:
        """DP-8564. A connected program's import runs, or is in the list."""
        page = self._pages[Step.GEOMETRY]
        if on:
            page._beginBringingIn('program')
        else:
            page._endBringingIn('program')

    def _refreshBranch(self, *_signal, states: bool = True) -> None:
        if getattr(self, '_branchRefreshHeld', False):
            self._branchRefreshOwed = True       # DP-6271: once, after load's resets
            return
        branch = self._methodBranch.branch
        if states and branch is not None and hasattr(branch, 'refresh_states'):
            branch.refresh_states()
        self._methodBranch._syncChildren()
        self._updateWizardActions()
        self._paintSetupRows()

    async def _recordRunResources(self) -> None:
        """Plan 54 W1 (decision 3). The header's mode and cores are this
        machine's; a run starting writes them into the case's
        mesh/execution keys, so the case records what it ran with."""
        from foammesh.view.meshing_method import resources as machine
        failure = await machine.write_to_case(
            getattr(app, 'facadeClient', None))
        if failure:
            raise ValueError(failure)

    async def _prepareStageRun(self, engine_id: str) -> None:
        """What a stage run on ``engine_id`` writes first: the run's
        resources, then (snappy) the dictionaries."""
        await self._recordRunResources()
        if self._needsGeneratedDictionaries(engine_id):
            await self._generateDictionaries()

    async def _generateDictionaries(self) -> None:
        """Write this case's engine dictionaries over the current domain.

        One act, two callers: the window's own pipeline and (DP-256) a single
        stage started from a branch row.
        """
        result = await app.facadeClient.run(
            'workflow.generate_dictionaries',
            {'bbox': self._snappyDomainBounds()})
        # DP-7545. A refinement volume that refines nothing is named.
        # DP-8157. Each stage of a row writes the files again: one press
        # says a note once, and the next press says it again.
        console = getattr(app, 'consoleView', None)
        told = getattr(getattr(getattr(self, '_methodBranch', None),
                               'branch', None), 'told_in_act', None)
        told = set() if told is None else told
        moved = (getattr(result, 'payload', None) or {}).get(
            'region_warnings') or ()
        for warning in getattr(result, 'warnings', None) or ():
            if console is not None and warning not in told:
                told.add(warning)
                said = (self.tr('Regions: %s') if warning in moved
                        else self.tr('Refinement: %s'))
                console.append(display_unit.in_text(said % warning))

    def _snappyDomainBounds(self) -> list:
        """The geometry extent the base grid is derived from.

        DP-576. The raw extent, like every other frontend: the case builder
        applies the saved standoff and a chosen bounding Hex6 itself. This
        used to hand over the hidden legacy page's cached, already stood-off
        box, so the same project wrote a different blockMeshDict here than
        from the CLI or the facade.

        DP-821. The surfaces' extent: the seed glyphs are held by the same
        manager, and a seed off the geometry grew the written block.
        """
        manager = app.window.geometryManager
        bounds = getattr(manager, 'getSurfaceBounds', manager.getBounds)()
        # DP-1214. No surfaces answer None, and `.toTuple()` on it raised
        # AttributeError before the refusal below could say what is wrong.
        values = ([] if bounds is None
                  else [float(value) for value in bounds.toTuple()])
        if (len(values) != 6
                or any(math.isnan(v) or math.isinf(v) for v in values)
                or any(values[i + 1] <= values[i] for i in (0, 2, 4))):
            from foammesh.core.geometry.bbox import flat_sentence
            raise ValueError(flat_sentence(values) or self.tr(   # DP-9512
                'The base grid has no valid domain. Set it on the Base grid page.'))
        return values

    _askingRoute = False

    async def askRouteForOldCase(self) -> bool:
        """Plan 54 R5 (decision 12). An old case with no mesher is asked for
        its target and mesher once; the answer opens the mesher's first
        step. Returns whether the case now has a mesher."""
        if (getattr(self, '_askingRoute', False)
                or self._engineId() != 'unselected'):
            return self._engineId() not in ('', 'unselected')
        from foammesh.view.meshing_method.mesh_settings_sheet import (
            ask_route_for_old_case)
        self._askingRoute = True
        asked = app.project

        def stillAsked() -> bool:
            # DP-6982. The same case is open and still has no mesher.
            return (app.project is asked
                    and self._engineId() in ('', 'unselected'))
        try:
            answer = await ask_route_for_old_case(app.window,
                                                  still_asked=stillAsked)
        except Exception as error:                           # noqa: BLE001
            logger.exception('the mesher could not be set')
            self._ui.statusbar.showMessage(str(error), 8000)
            return False
        finally:
            self._askingRoute = False
        if answer.get('superseded'):
            # DP-6982. Chosen another way, or the case closed: nothing to say.
            return app.project is asked and self._engineId() not in (
                '', 'unselected')
        if not answer.get('changed'):
            self._ui.statusbar.showMessage(self.tr(
                'This case has no mesher yet: its steps open once a target '
                'and a mesher are chosen.'), 8000)
            return False
        return True

    def _onWizardMethodAccepted(self, _engine_id: str):
        """Publish the engine rows, then open the row that comes next.

        Plan 54 R5. Called once the mesher is known and Preparation is
        finished: the rows after `2. Preparation` are the engine's own. The tasks hosted on Preparation (Gmsh
        `describe_geometry`) belong to the engine just chosen, and every
        Gmsh row depends on them, so they are settled here and then the
        first row that still wants something is opened. A case that reached
        this row without preparing its geometry (a project saved before the
        order changed) is sent to Preparation instead of past it.

        The rows are published first, synchronously: the reader has to see
        where the walk goes.
        """
        self._methodBranch._syncChildren()
        spawn(self._openAfterMethodAccepted(), what='Opening the next step')

    async def _openAfterMethodAccepted(self) -> None:
        page = self._pages.get(Step.GEOMETRY_REPAIR)
        try:
            prepared = bool(page is None or page.isNextStepAvailable())
        except Exception:                                    # noqa: BLE001
            prepared = True
        if not prepared:
            self._ui.statusbar.showMessage(
                self.tr('Prepare the geometry first — the next steps read '
                        'the prepared geometry.'), 8000)
            self._open(Step.GEOMETRY_REPAIR)
            return
        if not await self._settleHostedTasks():
            return
        next_token = self._methodBranch.nextAvailableTaskToken(METHOD_TOKEN)
        if next_token:
            self._navigation.requestBranch(next_token)
        else:
            self._reportNoNextTask()

    # DP-226. A modal here called the second mesher `Snappy` while the
    # page that offers it called it `Snappy Hex Mesh`. The one rule
    # that spells a stored name names both meshers now, so a reader
    # who chose a mesher meets the same word when the run reports.
    def _engineDisplayName(self, engine_id: str) -> str:
        return (humanise_option(engine_id) if str(engine_id)
                else self.tr('The mesher'))

    async def _showRunOutcome(self, payload: dict, result, engine_id: str):
        """The verdict and the run's own mesh, for any run that ended.

        DP-2851. Shared by the window's own run and a run sent over the
        local API, so the two show a finished mesh the same way. Returns the
        run's handle, whether it built a mesh, and whether it was cancelled.
        """
        self._showPipelineVerdict(payload)
        # R210. A run that built a mesh and then failed it on quality is
        # the run whose mesh most needs looking at, and it was the one run
        # that never drew it: the viewport kept the STL while the user was
        # asked to judge cells they could not see. A quality verdict in
        # the payload means a mesh exists to draw, whatever the verdict
        # says about it.
        #
        # F-37. *Which* mesh is the run's own question, not the viewport's
        # guess. snappyHexMesh mutates the case in place, so the handle
        # names `constant/polyMesh` for that engine whatever the verdict;
        # the Gmsh gate returns before the publication step, so a refused
        # run leaves `constant/polyMesh` holding whatever the last
        # *accepted* run published and the handle names this run's own
        # artifact instead. Either way the handle names it, rather than
        # the finisher assuming it.
        handle = self._runResult(payload, result, engine_id)
        built = handle.produced_a_mesh
        # CP-02. A run that *ran* and produced nothing is also this
        # method's business: leaving the previous mesh on screen under
        # this run's verdict is F-37 whether the run was refused on
        # quality or died before it wrote anything. A refusal that
        # happened before any run started has no run id, and changes
        # nothing about the mesh on disk, so it leaves the viewport alone.
        # Plan 37 UF20 follow-up: so does the user's own cancel of a
        # Gmsh run -- it stops before the publisher, the only writer of
        # the case mesh -- which used to clear the viewport over an
        # accepted mesh still on disk.
        cancelled = self._userCancelled(payload)
        if cancelled and self._caseMeshUntouched(payload):
            pass
        elif built or handle.run_id:
            await self._drawFinishedMesh(handle, cancelled=cancelled)
        # DP-8077. The line of the run keeps what the run warned of about the
        # region points, for as long as it stands; the draw has just put it up.
        strip = getattr(getattr(app, 'window', None), '_runStatusStrip', None)
        if getattr(strip, 'state', '') in ('finished', 'failed', 'offer'):
            for note in region_warnings(payload) + missing_lines(payload):
                strip.addNote(note)
        return handle, built, cancelled

    async def showApiRunResult(self, result) -> None:
        """DP-2851. Show a run the local API sent, as if it was pressed here.

        The verdict strip, the run's own mesh in the viewport and the
        branch's rows -- what `_finishPipeline` does after its own run,
        without the modals a person at the window would have to dismiss.
        """
        payload = getattr(result, 'payload', {}) or {}
        engine_id = str(payload.get('engine_id') or payload.get('engine') or
                        self._engineId() or '')
        built = False
        try:
            _handle, built, _cancelled = await self._showRunOutcome(
                payload, result, engine_id)
        finally:
            self._refreshBranch()
        if StepManager._keptMeshToShow(payload, built):
            await self._showKeptMesh(payload)

    def showKeptMeshOnOpen(self, drawn):
        """DP-7263. After an opened case is drawn, do what a stop does.

        A case closed before its kept stage was put together opens on the
        mesh from before that stage. *drawn* is the draw of the opened case;
        nothing waits for the task returned. A case another window holds is
        left as it is.
        """
        client = app.facadeClient
        if not client.has_case() or client.session().read_only:
            return None
        # Held here: the event loop keeps only a weak reference to a task.
        self._keptMeshOnOpen = asyncio.ensure_future(
            self._showKeptMeshAfter(drawn, client.session()))
        return self._keptMeshOnOpen

    async def _showKeptMeshAfter(self, drawn, session) -> None:
        from foammesh.core.facade.domain_operations import DomainOperations

        await asyncio.wait({drawn})
        waiting = await asyncio.to_thread(
            DomainOperations.mesh_in_pieces, session.case_path)
        client = app.facadeClient
        if waiting and client.has_case() and client.session() is session:
            await self._showKeptMesh()

    @staticmethod
    def _keptMeshToShow(payload, built) -> bool:
        """Whether a run that ended early left a finished stage to draw.

        In pieces after a parallel run; in the case already after a run on
        one core, which draws nothing itself either (DP-7599).
        """
        # DP-8630. The finished mesh from before the run is the case's again.
        if payload.get('earlier_mesh') == 'kept':
            return False
        return bool(payload.get('kept_mesh_pending')
                    or payload.get('earlier_mesh') == 'waiting'
                    or (payload.get('kept_stages') and not built))

    async def _showKeptMesh(self, payload=None) -> None:
        """DP-7263. Draw the stage a stopped parallel run kept in pieces.

        Until something reads it the case mesh is the one from before that
        stage, which is what the viewport has just drawn. Put together here,
        after the run is reported, so Cancel is still answered at once.

        DP-7599. The mesh change this announces re-reads only a mesh already
        on screen, and a stopped run's outcome has just cleared it: the kept
        stage was in the case and nothing was drawn, under "no mesh for this
        run". So it is drawn here, and named as what it is.
        """
        case_root = getattr(app.facadeClient, 'case_root', None)
        try:
            from .engine_branch import stage_timeout_parameters
            done = None
            if (payload is None or payload.get('kept_mesh_pending')
                    or payload.get('earlier_mesh') == 'waiting'):
                done = await app.facadeClient.run(
                    'mesh.reconstruct', stage_timeout_parameters())
        except Exception as error:                          # noqa: BLE001
            logger.warning('the kept mesh could not be put together',
                           exc_info=True)
            self._ui.statusbar.showMessage(
                self.tr('The mesh kept from the stopped run could not be '
                        'shown: %s') % error, 10000)
            return
        if (getattr(app, 'window', None) is None or not case_root
                or getattr(app.facadeClient, 'case_root', None) != case_root
                or not (Path(case_root) / 'constant' / 'polyMesh').is_dir()):
            return
        put = (getattr(done, 'payload', None) or {}).get('execution')
        if isinstance(put, dict) and put.get('earlier'):
            # DP-8630. Not a stage of the stopped run: the mesh before it.
            handle = await asyncio.to_thread(kept_result, case_root)
            if handle is not None:
                await self._drawFinishedMesh(handle, earlier=True)
                again = getattr(app.window, 'refreshMeshVerdictSoon', None)
                if callable(again):
                    again()                                     # DP-8597
            return
        payload = payload if isinstance(payload, dict) else {}
        resume = payload.get('resume')
        kept = [str(item.get('stage') or '')
                for item in (resume if isinstance(resume, dict) else {}
                             ).get('kept') or () if isinstance(item, dict)]
        await self._drawFinishedMesh(stage_result(
            case_root,
            self.tr(KEPT_FROM_STOPPED).format(
                self._resumeStageName(kept[-1])) if kept
            else self.tr('Kept from the stopped run'),
            finished_at=_finished_at(payload), finished=False))

    async def _finishPipeline(self, engine_id: str,
                              resume: bool = False) -> None:
        """Run this case's whole mesh and report it, whichever engine it is.

        DP-1262. *resume* runs it with ``{'resume': True}``: the facade starts
        after the last stage a stopped or failed run kept (DP-1234/DP-1236),
        through this same path, so a resumed run is reported, drawn and
        cancelled like any other. The report of a stopped or failed run
        offers it when the run's own payload says a resume is available.

        Plan 30 F-03. There were two of these, one per engine, and they
        differed in three things: the operation they submitted, the name in
        the modal, and whether they generated dictionaries first. All three
        are now answers the seam gives -- one operation
        (``workflow.run_pipeline``, which dispatches on the registry), a name
        read off the handle the run hands back, and a flag the engine
        declares. Everything else -- the console subscription, the verdict
        strip, drawing the artifact this run produced, the failure report and
        the button state -- was duplicated line for line, which is how the two
        drifted: only one of them drew a refused mesh until R210, and only one
        of them reported a failure anywhere but the status bar until R204.
        """
        # An untitled case chooses its home before it produces a mesh: the
        # result would be real and the folder would not, and nothing would say
        # so until the temporary directory was swept.
        if not await app.window._requireSavedCase(self.tr('meshing')):
            return
        # DP-7201. A field the run reads may be held on another step's page:
        # the Gmsh gate's further limits are edited on Quality. A limit added
        # there, then Back, Unlock and Generate & Proceed, was meshed without
        # and the table still showed it. Saved first, or the run does not
        # start and says why.
        if not await self._saveFeedingPages(engine_id):
            return
        # DP-8428. What a script made is in no run, and was missing in silence.
        if engine_id == 'gmsh' and not resume:
            left_out = asked_before_a_run(_casePath())
            if left_out and await AsyncMessageBox().question(
                    self._contentStack, self.tr('Generate & Proceed'),
                    left_out,
                    QMessageBox.StandardButton.Yes
                    | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel
                    ) != QMessageBox.StandardButton.Yes:
                return
        self._batchRunning = True
        self._buttons.showButton(ButtonID.CANCEL)
        self.batchStarted.emit()
        console = app.consoleView
        unsubscribe = None
        resumeChosen = False
        payload = {}
        built = False
        # DP-7519/7520. The run is active, and can be cancelled, from here.
        run = pipeline_cancel.start(_casePath() or '')
        try:
            await self._recordRunResources()
            if self._needsGeneratedDictionaries(engine_id):
                await self._generateDictionaries()
            unsubscribe = app.facadeClient.subscribe(
                Event.JOB_OUTPUT,
                lambda **payload: console.append(payload.get('line', '')))
            # Plan 31 CP-07 item 6. Say what this run is about to run on --
            # serial or parallel, on how many workers, and whether the CPU
            # ceiling cut the request -- before it starts, and put Cancel
            # beside the sentence. Until now the strip's Cancel had no caller
            # at all, and the only record of the split was the processor
            # directories the run left on disk.
            # DP-7218. The last run's reason is not this run's.
            self._forgetNoMeshNote()
            self.dropKeptFailure()
            await self._announceRunPlan()
            parameters = {
                'timeout_seconds':
                    app.settings.getOpenFoamRuntime()['stage_timeout'],
            }
            if resume:
                parameters['resume'] = True
            result = await app.facadeClient.run(
                'workflow.run_pipeline', parameters)
            payload = getattr(result, 'payload', {}) or {}
            run.settle()
            handle, built, cancelled = await self._showRunOutcome(
                payload, result, engine_id)
            pipeline_cancel.finish(run)
            name = self._engineDisplayName(handle.engine or engine_id)
            unpublished = unpublished_mesh_reason(payload)
            if not run.quiet and console is not None:
                # DP-8077. Only a run of one stage said what it warned of
                # about the region points, however the run ended.
                for line in (warning_lines(payload)
                             + layer_warning_lines(payload)
                             + moved_seed_lines(payload)     # DP-9187
                             + missing_lines(payload)
                             + refinement_notes(payload)):
                    console.append(display_unit.in_text(line))
            if run.quiet:
                pass                            # the case is being closed
            elif result.status == 'accepted' and unpublished:
                # DP-483. With no target solver chosen, a Gmsh mesh the
                # publisher refused still leaves the run accepted -- the
                # native mesh is kept -- and this box said "completed" over
                # a case with no constant/polyMesh at all. MEASURED on
                # tee_with_plug: the refusal was in the run manifest and
                # nowhere on screen.
                await AsyncMessageBox().warning(
                    self._contentStack,
                    self.tr('{0} mesh was built but not published').format(
                        name),
                    unpublished)
            elif result.status == 'accepted' and (
                    warning_lines(payload) or wrong_of_run(payload)):
                await self._reportPipelineWarning(
                    name, region_warnings(payload)
                    + cell_limit_warnings(payload)
                    + missing_lines(payload),
                    (payload.get('publication') or {}).get('set_aside'))
            elif result.status == 'accepted':
                await AsyncMessageBox().information(
                    self._contentStack, self.tr('Process completed'),
                    '\n\n'.join(filter(None, (
                        self.tr('The %s run completed.') % name,
                        *missing_lines(payload),                # DP-8181
                        # DP-7580. The mesh of the case is not there any more.
                        (payload.get('publication') or {}).get('set_aside')))))
            elif cancelled:
                resumeChosen = await self._reportPipelineCancelled(
                    name, payload, handle)
            else:
                resumeChosen = await self._reportPipelineFailure(
                    name, str(payload.get('reason') or ''), built=built,
                    log=str(payload.get('log') or ''),
                    details=str(payload.get('details') or ''),
                    resume=payload.get('resume'),
                    refused=refused_before_start(payload),
                    started=had_started(payload),
                    unpublished=bool(unpublished),
                    earlier=payload.get('earlier_mesh') == 'kept')
        except Exception as error:
            pipeline_cancel.finish(run)
            if run.quiet:
                logger.info('the run ended with the case: %s', error)
            elif resume and self._resumeUnavailable(error):
                await self._reportResumeUnavailable(
                    self._engineDisplayName(engine_id), error)
            else:
                await self._reportPipelineFailure(
                    self._engineDisplayName(engine_id), str(error))
        finally:
            pipeline_cancel.finish(run)
            if unsubscribe is not None:
                unsubscribe()
            self._batchRunning = False
            self._updateControlButtons(self._navigation.currentStep())
            self.batchStopped.emit()
            self._refreshBranch()
        if resumeChosen is True:
            # After the finally: the stopped run's state is fully settled
            # (buttons, strip, branch) before the resumed one starts.
            await self._finishPipeline(engine_id, resume=True)
        elif (StepManager._keptMeshToShow(payload, built)
                and not run.quiet):
            await self._showKeptMesh(payload)

    # -- DP-1262: resume a stopped or failed Run to end -------------------- #

    #: What each kept stage is called on screen (the workflow's own names).
    RESUME_STAGE_NAMES = {**STEP_NAMES,       # DP-1311
                          'checkMesh': 'the mesh check'}

    @classmethod
    def _resumeStageName(cls, stage) -> str:
        return cls.RESUME_STAGE_NAMES.get(str(stage or ''), step_name(stage))

    @classmethod
    def _resumeOffer(cls, resume) -> dict | None:
        """``{'label', 'kept'}`` when the run's payload says it can resume."""
        if not isinstance(resume, dict) or not resume.get('available'):
            return None
        kept = [cls._resumeStageName(item.get('stage'))
                for item in resume.get('kept') or ()
                if isinstance(item, dict) and item.get('stage')]
        start = resume.get('next_stage') or resume.get('from_stage')
        return {'label': 'Resume from {0}'.format(cls._resumeStageName(start)),
                'kept': kept}

    def _resumeSentence(self, offer: dict) -> str:
        kept = offer.get('kept') or ()
        if not kept:
            return ''
        return self.tr('Kept from this run: {0}. {1} starts after them '
                       'without meshing them again.').format(
            ', '.join(kept), offer['label'])

    async def _askResume(self, kind: str, headline: str, detail: str,
                         offer: dict, **extra) -> bool:
        """Show the report with a "Resume from <stage>" button; True if
        it was pressed. Retry is the button's role, relabelled."""
        buttons = (QMessageBox.StandardButton.Retry
                   | QMessageBox.StandardButton.Close)
        box = AsyncMessageBox()
        future = getattr(box, kind)(
            self._contentStack, headline, detail, buttons=buttons,
            defaultButton=QMessageBox.StandardButton.Retry, **extra)
        shown = getattr(box, '_mbox', None)
        if shown is not None:
            button = shown.button(QMessageBox.StandardButton.Retry)
            if button is not None:
                button.setText(offer['label'])
                button.setAccessibleName(offer['label'])
        answer = await future
        return answer == QMessageBox.StandardButton.Retry

    @staticmethod
    def _resumeUnavailable(error) -> bool:
        details = getattr(error, 'details', None) or {}
        return (isinstance(details, dict)
                and details.get('error') == 'resume_unavailable') or (
            'nothing to resume' in str(error).lower())

    async def _reportResumeUnavailable(self, engine: str, error) -> None:
        """The kept stages went stale between the offer and the press.

        Not a failure of the mesh: nothing ran, nothing changed. Said as
        such, with the reason the facade gave, and Run to end is the way on.
        """
        details = getattr(error, 'details', None) or {}
        why = str(((details.get('resume') or {}) if isinstance(details, dict)
                   else {}).get('reason') or '')
        headline = self.tr('{0} run cannot resume').format(engine)
        detail = self.tr('Nothing was meshed: the stages kept by the stopped '
                         'run can no longer be resumed{0}. Run to end meshes '
                         'from the start.').format(
            ' ({0})'.format(why) if why else '')
        self._ui.statusbar.showMessage(detail, 10000)
        console = app.consoleView
        if console is not None:
            console.append(display_unit.in_text(
                '{0}: {1}'.format(headline, detail)))
        await AsyncMessageBox().information(
            self._contentStack, headline, detail)

    async def _announceRunPlan(self) -> None:
        """Put the run's own plan on the status strip, with its Cancel.

        Read from the facade rather than re-derived here: the ceiling
        precedence is one rule, and a second copy of it in the view is how
        the dialog and ``decomposeParDict`` came to disagree.  A plan that
        cannot be read is not worth guessing at, so the strip says the
        neutral sentence instead of inventing a worker count.
        """
        window = getattr(app, 'window', None)
        announce = getattr(window, 'showRunStarted', None)
        if not callable(announce):
            return
        document = {}
        try:
            result = await app.facadeClient.run('mesh.execution.plan', {})
            document = getattr(result, 'payload', None) or {}
        except Exception:                                   # noqa: BLE001
            document = {}
        allocation = document.get('allocation') or {}
        message = describe_start(allocation)
        reason = str(document.get('reason') or '')
        if reason:
            message = f'{message} {reason[0].upper()}{reason[1:]}.'
        # Plan 56: more memory than the mesher has, with the limit named.
        warning = str(document.get('memory_warning') or '')
        if warning:
            message = f'{message} {warning}'
            console = app.consoleView
            if console is not None:
                console.append(display_unit.in_text(warning))
        try:
            announce(message, allocation=allocation)
        except TypeError:
            announce(message)

    @staticmethod
    def _needsGeneratedDictionaries(engine_id: str) -> bool:
        """Whether this engine meshes from dictionaries somebody has to write.

        snappy does -- blockMeshDict, surfaceFeaturesDict and
        snappyHexMeshDict have to be on disk before its run starts. Gmsh
        writes its own job at the moment it runs, and generating snappy's
        dictionaries for it would fail on a case that has no bounding hex.
        """
        try:
            engine = ENGINE_REGISTRY.get(str(engine_id))
        except Exception:                                   # noqa: BLE001
            return False
        return bool(getattr(engine, 'needs_generated_dictionaries', False))

    @staticmethod
    def _runResult(payload: dict, result, engine: str) -> RunResultHandle:
        """The handle for the run that just finished (F-37)."""
        return RunResultHandle.from_payload(
            payload, status=getattr(result, 'status', ''),
            case_path=app.facadeClient.case_root, engine=engine)

    async def _drawFinishedMesh(self, handle: RunResultHandle, *,
                                cancelled: bool = False,
                                earlier: bool = False) -> None:
        """Draw the artifact *this* run produced, and name it. *earlier*: it
        is the mesh from before the run, which may be out of date (DP-8597).

        A mesh that cannot be drawn does not turn a finished run into a failed
        one, but it is reported rather than discarded: six recorded runs ended
        with a mesh on disk, an empty viewport, and nothing anywhere saying why
        (R95/R156).

        F-37. The handle decides which case root the loader opens. A refused
        Gmsh candidate is not in the case root at all, and when nothing in its
        run directory can be read the previous mesh comes *off* the screen:
        showing one run's cells under another run's verdict is a worse failure
        than showing none, because nothing on screen says which is which.
        """
        manager = getattr(app.window, 'meshManager', None)
        loadResult = getattr(manager, 'loadResult', None)
        report = getattr(app.window, 'showRunResult', None)
        fresh = getattr(app.window, 'clearHistoricalResult', None)
        # DP-8591. A Gmsh run that made nothing left the mesh of the steps
        # before it where it was: in the session, and in the view.
        held = getattr(app.window, 'stepMeshHeld', None)
        if (not handle.drawable and getattr(handle, 'engine', '') == 'gmsh'
                and callable(held) and await held()):
            self._sayNoMesh(handle, cancelled=cancelled, stepHeld=True)
            return
        if handle.drawable and callable(fresh) and not earlier:
            fresh()     # DP-8490: "out of date" was said of the mesh before
        if report is not None:
            report(handle)
        if loadResult is None:
            return
        if not handle.drawable:
            self._clearAndOfferPrevious(manager, handle, cancelled=cancelled)
            draw = getattr(app.window, 'drawKeptMesh', None)
            if callable(draw):
                await draw()
            return
        try:
            problem = await loadResult(handle)
        except Exception as error:                          # noqa: BLE001
            logger.warning('the mesh was written but could not be drawn',
                           exc_info=True)
            problem = str(error)
        if problem:
            # CP-02. The actual read failure, said out loud. An unreadable
            # artifact is not the same news as a run that made nothing, and
            # neither is the same as a mesh that is fine -- and all three used
            # to leave the same empty viewport.
            self._ui.statusbar.showMessage(
                self.tr('The mesh was written but could not be drawn: %s')
                % problem, 10000)
            status = getattr(app.window, 'showRunStatus', None)
            if status is not None:
                status(self.tr('The mesh could not be drawn: %s') % problem,
                       failed=True)
            back = getattr(app.window, 'showGeometryAgain', None)
            if callable(back):
                back()                                          # DP-8591
            return
        takeUp = getattr(app.window, '_takeUpMeshView', None)
        if callable(takeUp):
            takeUp()                                            # DP-8591
        # DP-133. Last, and only when the volume mesh is actually on screen:
        # the offer replaces the result line, and replacing it with an offer
        # to see the surface of a mesh that could not be drawn would be an
        # offer about a picture that is not there.
        offer = getattr(app.window, 'offerSurfacePass', None)
        if offer is not None:
            offer(handle)

    def _clearAndOfferPrevious(self, manager, handle, *,
                               cancelled: bool = False) -> None:
        """Take the failed run down, and name what the case still has.

        CP-02 item 6. Leaving the previous mesh up under this run's verdict
        is F-37. But the mesh the case still has is a real result, so it is
        named as the earlier one here and then drawn again under that name
        (DP-8591, ``drawKeptMesh``), never as this run's own. With none the
        geometry comes back: the mesh had hidden it, and the view was empty.

        DP-6462. A run the user cancelled is not a run that failed. MEASURED
        live (Plan 50, walk ``fin5-cancel-layers-c2``): a Run to end sent over
        the local API and cancelled while the layers grew ended with the
        status strip in its failed state reading "No mesh for this run:
        snappy-ae53... left nothing this viewport can read", written over the
        "was cancelled" sentence the run had just been given. So a cancelled
        run says it was cancelled, in the plain state, and names no run id.

        DP-7868. When the run kept the stages it finished, the box that
        follows lists them and the last one is drawn after it, so nothing
        here says that the run left no mesh, or offers an earlier one.
        """
        from foammesh.core.case import ArtifactState
        from foammesh.core.run_result import kept_result

        previous = None
        try:
            if not getattr(handle, 'kept', False):
                previous = kept_result(
                    app.facadeClient.case_root, exclude_run=handle.run_id,
                    root_mesh_stale=getattr(
                        getattr(app, 'workflowResolution', None),
                        'artifact_state', None) is ArtifactState.STALE)
        except (OSError, AttributeError):
            logger.debug('earlier results could not be read', exc_info=True)
        shown = getattr(manager, 'artifactId', None)
        if not (previous is not None and callable(shown) and shown()
                and shown() == previous.artifact_id):
            discard = getattr(app.window, 'discardResultsOnScreen', None)
            unload = getattr(manager, 'unload', None)
            if callable(discard):
                discard(comesBack=previous is not None
                        or bool(getattr(handle, 'kept', False)))
                report = getattr(app.window, 'showRunResult', None)
                if callable(report):
                    report(handle)              # the line went with the mesh
            elif unload is not None:
                unload()
        message = self._sayNoMesh(handle, cancelled=cancelled,
                                  offered=previous is not None)
        offer = getattr(app.window, 'offerPreviousResult', None)
        if offer is not None:
            offer(message, previous, failed=not cancelled)

    def _sayNoMesh(self, handle, *, cancelled: bool, offered: bool = False,
                   stepHeld: bool = False) -> str:
        """Say that this run made no mesh and why, and what the view shows
        instead; for *stepHeld* on the strip too."""
        reason = str(getattr(handle, 'reason', '') or '').strip().rstrip('.')
        kept = bool(getattr(handle, 'kept', False))
        if kept and cancelled:
            message = self.tr('The run was cancelled before it finished. The '
                              'stages it finished are kept.')
        elif kept:
            message = self.tr('The run did not finish: {0}. The stages it '
                              'finished are kept.').format(
                                  reason or self.tr('it gave no reason'))
            self._noteNoMesh(message)
        elif cancelled:
            message = self.tr('The run was cancelled before it finished. It '
                              'left no mesh.')
        elif reason:
            # DP-7133. The run's own reason, where the user looks: the strip
            # and the status bar said only that there was no mesh, while the
            # reason sat in a run line the console cut off.
            message = self.tr('No mesh for this run: {0}.').format(reason)
            # DP-7218. And on the no-mesh line beside the Console.
            self._noteNoMesh(message)
        else:
            # DP-6494. No internal run id on the status line.
            message = self.tr('No mesh for this run: it left nothing this '
                              'viewport can read.')
        if stepHeld:
            message = '{0} {1}'.format(message, self.tr(
                'The mesh of the last step is kept. It is not in the case.'))
            status = getattr(app.window, 'showRunStatus', None)
            if callable(status):
                status(message, failed=not cancelled)
        elif not (kept or offered):
            message = '{0} {1}'.format(message, self.tr(
                'The view shows the geometry.'))
        self._ui.statusbar.showMessage(
            '{0} {1}'.format(message, self.tr(
                'The case still holds its earlier mesh.'))
            if offered else message, 10000)
        return message

    @staticmethod
    def _userCancelled(payload: dict) -> bool:
        """Whether this run ended because the user stopped it.

        The Gmsh compute says so in ``cancelled``; a snappy node's job
        carries ``status='cancelled'`` and the facade's cancel sentence.
        """
        if payload.get('cancelled'):
            return True
        if str((payload.get('job') or {}).get('status') or '') == 'cancelled':
            return True
        return (str(payload.get('reason') or '')
                == 'the run was cancelled before it finished')

    @staticmethod
    def _caseMeshUntouched(payload: dict) -> bool:
        """Whether a cancelled run left the case mesh as it was.

        ``cancelled`` is set only by the Gmsh compute, which stops before the
        publisher -- the one writer of the case mesh -- so whatever the case
        held is still there and still what the viewport should show. A snappy
        stage rewrites the case mesh in place, so its cancel is not this.
        """
        return bool(payload.get('cancelled'))

    async def _reportPipelineCancelled(self, engine: str, payload: dict,
                                       handle) -> bool:
        """Say the user's own cancel landed, worded as a cancel.

        Plan 37 UF20 follow-up, MEASURED live (BUDGETS.md section 3): a
        cancelled Gmsh run was reported in a box titled "Gmsh pipeline did
        not run" -- the heading for a run that was refused -- over a viewport
        cleared although the accepted mesh was still on disk.
        """
        headline = self.tr('{0} run cancelled').format(engine)
        detail = self.tr('The run was cancelled before it finished, as you '
                         'asked.')
        if (self._caseMeshUntouched(payload)
                or payload.get('earlier_mesh') == 'kept'):
            detail = '{0} {1}'.format(detail, self.tr(
                'The case mesh is unchanged.'))
        console = app.consoleView
        if console is not None:
            console.append('{0}: {1}'.format(headline, detail))
        self._ui.statusbar.showMessage(detail, 10000)
        status = getattr(getattr(app, 'window', None), 'showRunStatus', None)
        if callable(status):
            status(self.tr('{0} · cancelled · {1}').format(
                getattr(handle, 'run_id', '') or engine, detail),
                log=str(payload.get('log') or ''))
        # DP-1262. A stopped Run to end keeps its finished stages; say which,
        # and offer to carry on from them.
        offer = self._resumeOffer(payload.get('resume'))
        if offer is not None:
            kept = self._resumeSentence(offer)
            return await self._askResume(
                'information', headline,
                '{0} {1}'.format(detail, kept) if kept else detail, offer)
        await AsyncMessageBox().information(
            self._contentStack, headline, detail)
        return False

    async def _reportPipelineWarning(self, name: str, warnings,
                                     set_aside='') -> None:
        """DP-6483. A run that stopped refining at Max global cells says so
        in the status bar and the box, each sentence whole; the Console has
        them already (DP-8077), with those about the region points."""
        done = self.tr('The %s run completed with a warning.') % name
        self._ui.statusbar.showMessage(
            done + ' ' + self.tr('See the Console.'), 10000)
        # DP-172: a warning icon never shares its title with the plain
        # "Process completed" notice.
        await AsyncMessageBox().warning(
            self._contentStack, self.tr('Completed with a warning'),
            '\n\n'.join(filter(None, [done, *warnings, set_aside])))

    async def _reportPipelineFailure(self, engine: str, reason: str,
                                     *, built: bool = False, log: str = '',
                                     details: str = '',
                                     resume=None, refused=False,
                                     unpublished=False, earlier=False,
                                     started=False) -> bool:
        """Say a run did not finish, where the user is already looking (R204).

        MEASURED on tee_gmsh_r2: Compute Mesh refused because no prepared
        geometry existed, and the whole report was a status-bar line that
        expired in ten seconds. The Console sat open and empty beside it --
        empty because the refusal came before any job output, and the
        fallback sentence sent the user to read it. A finished run gets a
        modal; a run that never started was quieter than one that worked.
        """
        # R205. MEASURED on tee_gmsh_r2: Gmsh built 39,921 cells, the
        # quality limits rejected 42 of them, and the box that carried
        # that number was titled 'Gmsh pipeline did not run' -- printed in
        # the Console directly beneath '[100%] mesh complete'. Both
        # outcomes end in the same else-branch, so one sentence covered a
        # run that was refused and a mesh that was built and measured.
        # They are not the same news and do not lead to the same next
        # step: one asks the user to go back and prepare something, the
        # other to loosen a limit, refine, or accept with a reason.
        detail = reason.strip() or (
            self.tr('The mesh was measured and gave no reason.') if built
            else self.tr('The run was refused and gave no reason.'))
        if earlier:                                             # DP-8630
            detail = '{0}. {1}'.format(detail.rstrip('. '), self.tr(
                'The case mesh is unchanged.'))
        headline = (self.tr('{0} mesh was not accepted') if built
                    # DP-8977. It ran, and crashed or gave up.
                    else self.tr('{0} stopped with an error') if started
                    else self.tr('{0} did not run')).format(engine)
        console = app.consoleView
        if console is not None:
            console.appendError(display_unit.in_text(       # DP-8187
                '{0}: {1}'.format(headline, detail)))
            if log:
                console.appendError(self.tr('Log: %s') % log)
        self._ui.statusbar.showMessage(detail, 10000)
        # DP-506 (MA-02). The log the failure is written in, and the block of
        # it that says why, travel with the failure: the Gmsh compute and the
        # snappy whole-pipeline run report the way a single stage does.
        extra = {}
        if log:
            extra['informativeText'] = self.tr('Log: %s') % log
        if details.strip():
            extra['detailedText'] = details.strip()
        # Plan 37 UF20 follow-up (DP-1130 path), MEASURED on GU3: a footer
        # run refused for boundary layers with nothing ticked left the run
        # strip reading "Meshing on a single worker." in the running state,
        # Cancel and all, for a run that never started. The plan's line is
        # replaced with the refusal -- unless the draw already put up its own
        # line or offer, which is about this run too.
        window = getattr(app, 'window', None)
        strip = getattr(window, '_runStatusStrip', None)
        status = getattr(window, 'showRunStatus', None)
        # DP-6487. A run the recovery gate refused says "not started"
        # once, in its own sentence, not under "did not run".
        line = detail if refused else '{0}: {1}'.format(headline, detail)
        # DP-7197. ``idle`` too: nothing about this run is on the strip then
        # either, and a refusal that came before the run's plan was put up
        # left it saying nothing.
        ours = callable(status) and getattr(strip, 'state', 'running') in (
            'running', 'cancelling', 'idle')
        if ours:
            status(line, failed=True, log=log)
        if not built or unpublished:
            # DP-7218. The line the user reads once the box is closed.
            # DP-7221. A mesh the publisher refused is not the case's mesh:
            # the line says why there is none, not the candidate's verdict.
            self._noteNoMesh(line, over_verdict=unpublished)
        # DP-1262. A failed Run to end keeps the stages that finished before
        # the failure; offer to resume from them once the cause is fixed.
        offer = self._resumeOffer(resume)
        if offer is not None:
            kept = self._resumeSentence(offer)
            chosen = await self._askResume(
                'warning', headline,
                '{0}\n\n{1}'.format(detail, kept) if kept else detail,
                offer, **extra)
            if chosen is not True:
                self._keepFailureInView(line, log, ours, built=built,
                                        unpublished=unpublished)
            return chosen
        await AsyncMessageBox().warning(
            self._contentStack, headline, detail, **extra)
        self._keepFailureInView(line, log, ours, built=built,
                                unpublished=unpublished)
        return False

    @staticmethod
    def _noteNoMesh(line: str, *, over_verdict: bool = False) -> None:
        """DP-7218. Put why there is no mesh on the line beside the Console.

        DP-7221. *over_verdict*: the run built a mesh the publisher refused,
        so the line drops that candidate's verdict for the reason.
        """
        show = getattr(getattr(app, 'window', None), 'showNoMeshReason', None)
        if not callable(show):
            return
        if over_verdict:
            show(line, over_verdict=True)
        else:
            show(line)

    def _sayStayed(self, line: str, timeout: int = 12000) -> None:
        """Say why this Proceed does not move (``_drop_stayed``)."""
        self._stayedLine = line
        self._ui.statusbar.showMessage(line, timeout)

    def dropKeptFailure(self) -> None:
        """DP-7637. A new run, a new mesh or another case: the refusal kept
        on the status line is about none of them."""
        line, self._keptFailure = getattr(self, '_keptFailure', ''), ''
        bar = self._ui.statusbar
        if line and bar.currentMessage() == bar.shortened(
            display_unit.in_text(line)):                   # as it is shown
            bar.clearMessage()

    @staticmethod
    def _forgetNoMeshNote() -> None:
        strip = getattr(getattr(app, 'window', None), '_verdictStrip', None)
        forget = getattr(strip, 'forget_run_note', None)
        if callable(forget):
            forget()

    def _keepFailureInView(self, line: str, log: str, ours: bool, *,
                           built: bool = False,
                           unpublished: bool = False) -> None:
        """DP-7197. The reason stays where the user looks once the box shuts.

        MEASURED live on 1.1.16 (lane RF1): a Param field with FX = "F0"
        alone was refused with a box "Gmsh did not run: size field 'par1': a
        Param field needs FY"; once it was closed the status line and the run
        strip said only "No mesh has been produced in this case yet". The
        status-bar line was given ten seconds, and they ran out behind the
        box. It is said again, with no time limit, once the box is closed, and
        the strip is put back to it unless something newer replaced it.
        """
        self._ui.statusbar.showMessage(line)
        self._keptFailure = line
        if not built or unpublished:
            # DP-7218. Measured live, cd2edc17 alone did not hold: the status
            # bar's messages go to the notification list, and the run strip
            # is in Run details. The line beside the Console is the one the
            # user reads, and the redraw after the run had cleared it.
            self._noteNoMesh(line, over_verdict=unpublished)
        if not ours:
            return
        window = getattr(app, 'window', None)
        strip = getattr(window, '_runStatusStrip', None)
        status = getattr(window, 'showRunStatus', None)
        if callable(status) and getattr(strip, 'state', 'idle') == 'idle':
            status(line, failed=True, log=log)

    @qasync.asyncSlot()
    async def _cancelFinishSteps(self):
        # The footer Cancel is the one a Gmsh run offers on the page; the
        # run strip's Cancel is the same request, so the strip says it was
        # taken too rather than still reading "running".
        strip = getattr(getattr(app, 'window', None), '_runStatusStrip', None)
        mark = getattr(strip, 'markCancelling', None)
        if callable(mark) and getattr(strip, 'state', '') == 'running':
            mark()
        result = await app.facadeClient.cancel_active_jobs()
        payload = getattr(result, 'payload', None)
        if isinstance(payload, dict) and not payload.get('cancelled'):
            # DP-7520. Nothing was stopped, so the run goes on: say why, and
            # leave a button that can be pressed again.
            self._buttons.offerCancelAgain()
            status = getattr(getattr(app, 'window', None), 'showRunStatus',
                             None)
            if callable(status):
                status(describe_cancellation(payload))
            bar = getattr(getattr(self, '_ui', None), 'statusbar', None)
            if bar is not None:                              # DP-8278
                bar.showMessage(describe_cancellation(payload), 10000)

    @qasync.asyncSlot()
    async def _unlockCurrentStep(self):
        if self._externalMeshMode:
            return
        currentStep = self._navigation.currentStep()
        # DP-7598. The case's own lock first, by the route that asks what may
        # go. Only the walk was moved back here: the page stayed locked, the
        # button and the padlock went, and the prepared geometry was thrown
        # away with no question.
        if StepManager.requestStepUnlock(
                self, StepManager._SETUP_STEP_IDS.get(
                    Step(currentStep), '')):
            return
        # DP-8080. Geometry held by a later step: that step is unlocked.
        if currentStep == Step.GEOMETRY and StepManager.requestTaskUnlock(
                self, _geometry_item_lock()):
            return

        try:
            for step in range(currentStep + 1, self._workingStep + 1):
                self._navigation.disableStep(step)
                self._pages[Step(step)].clearResult()
        except PermissionError:
            await AsyncMessageBox().warning(
                self._contentStack,
                self.tr('Permission error'),
                self.tr('A file in the project folder might be open in another program.\n'
                        'Close the file and try again.'))

            return

        self._setWorkingStep(currentStep)

        # self._buttons.nextButton.setEnabled(True)
        # self._buttons.setToOpenedMode()
        self._updateControlButtons(currentStep)

    def _geometryRemoved(self):
        self._pages[Step.CASTELLATION].unload()
        self._pages[Step.BOUNDARY_LAYER].unload()
        # DP-1213. Preparation drew the set before the removal, the removed
        # body still in it; it is redrawn from the store when next shown.
        forget = getattr(self._pages[Step.GEOMETRY_REPAIR],
                         'forgetRemovedGeometry', None)
        if forget is not None:
            forget()

    def _updateControlButtons(self, step):
        if self._batchRunning or self._externalMeshMode:
            return

        # Plan 43 D1 (DP-2260). Unlock is the one footer button left on a
        # page: a step the walk has moved past and whose result still
        # stands. Next and Finish went with the legacy step pages.
        # DP-8080. And on Geometry whenever the case holds it locked, wherever
        # the walk is: no other page is without an unlock of its own.
        if ((step == Step.GEOMETRY
             and StepManager._resultLockedTask(self, step))
                or (self._pages[step].isNextStepAvailable()
                    and not self._isWorkingStep(step))):
            self._buttons.showButton(ButtonID.UNLOCK)
        else:
            self._buttons.hideAll()


def _geometryIsComing(manager) -> bool:
    """DP-8103. The page on screen is Geometry, and an import is not in it."""
    page = (getattr(manager, '_pages', None) or {}).get(Step.GEOMETRY)
    ask = getattr(page, 'isBringingIn', None)
    return bool(callable(ask) and ask()
                and manager._contentStack.currentWidget() is page._widget)


def _numberedStepOf(pages, widget):
    """DP-7066. The numbered step whose page *widget* is, or None.

    Not named ..._Page: the AF0 inventory reads a call ending in Page as a
    control being built, and this only looks one up.
    """
    if widget is None:
        return None
    for step, page in (pages or {}).items():
        # The empty-case page is no step the bar can stand on.
        if step != Step.NONE and getattr(page, '_widget', None) is widget:
            return step
    return None
