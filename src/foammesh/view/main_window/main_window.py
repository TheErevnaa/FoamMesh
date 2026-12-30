#!/usr/bin/env python
# -*- coding: utf-8 -*-

import asyncio
import functools
import logging
import platform
import sys
import threading
import time
import warnings
import weakref
from dataclasses import replace
from functools import partial

import qasync
from filelock import Timeout
from foammesh.core import display_unit
from foammesh.core.quantities import aligned
from logging.handlers import RotatingFileHandler
from foammesh.support.deferred_log import DeferredHandler
from pathlib import Path
from typing import Optional
from PySide6.QtWidgets import (QApplication, QDialog, QLabel, QMainWindow, QMenu, QFileDialog,
                               QMessageBox, QInputDialog, QVBoxLayout,
                               QTabWidget, QPlainTextEdit, QSizePolicy,
                               QWidget,
                               QWidget, QPushButton)
from PySide6.QtCore import QObject, QPoint, QRect, Signal, QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QAction, QDesktopServices, QGuiApplication, QKeySequence, QShortcut)

from analytics import Analytics
from app_properties import meshAppProperties

from foammesh.support.simple_db.simple_schema import ValidationError
from foammesh.support.utils import getFit
from foammesh.support import being_drawn, gc_policy, shares
from foammesh.db.configurations_schema import Shape, Step
from widgets.async_dialog import asyncExec
from widgets.rendering import rendering_widget as rendering_widget_module
from widgets.async_message_box import AsyncMessageBox, closeNotices
from widgets.new_project_dialog import NewProjectDialog
from widgets.progress_dialog import ProgressDialog, closeProgressWindowsOf
from foammesh.db.project import StateSaveCancelled

from foammesh.app import app
from foammesh.view import closed_case
from foammesh.view.configuration_read import case_configuration
from foammesh.view.main_window.copy_progress import CopyCancelled, copying
from foammesh.view.main_window.external_mesh_page import ExternalMeshPage
from foammesh.core.facade import FacadeError, left_work
from foammesh.core.facade.typed_values import PUTS_BACK
from foammesh.core.project import typed_file
from foammesh.core.documentation import manual_url, tutorial_url
from foammesh.core.case import CaseConflictError, WorkflowMode
from foammesh.core.case import mesh_guard
from foammesh.core.case.mesh_guard import stop_reading
from foammesh.core.format_registry import foamcad_among
from foammesh.core.jobs import pipeline_cancel
from foammesh.core.shell import (
    ACTION_OBJECT_NAMES, ActionId, ActionPolicy, AppSnapshot, Capability,
    ContentState, JobState, job_state_from_manager, mesh_quality_capability,
    terminal_capability,
)
from foammesh.core.shell.action_policy import SAVE_WHILE_RUNNING
from foammesh.core.mesh import (
    MeshInfoService, MeshRecoveryService, MeshRepairService,
    RepairOperation, RepairRequest, named_cell_sets,
)
from foammesh.core.quality import MeshCheckService
from foammesh.core.quality import (
    discover_cell_set_files, mesh_stamp, sets_of_this_mesh)
from foammesh.rendering import click_turn, layers_grown
from foammesh.core.gmsh import quality as gmsh_quality, run_reference
from foammesh.core.gmsh.manifest import metres_per_file_unit

#: The legend of the volume's exterior colouring in the viewport's stack.
VOLUME_LEGEND_KEY = 'meshColour'
#: DP-9577. The legend of a section coloured by a value.
SECTION_LEGEND_KEY = 'sectionColour'


def _listedParts(items) -> list:
    """DP-9207. ``(id, row)`` of the parts the Parts panel lists: those in
    the scene. The eye of a part a view took out of it did nothing."""
    return [(key, item) for key, item in items.items()
            if not getattr(item, 'isHidden', lambda: False)()]
from foammesh.core.quality import (QualityReport, apply_layer_coverage,
                                   apply_waivers, verdict_of_payload,
                                   verdict_with_gate)
from foammesh.core.quality.check_stopped import is_cannot_open
from foammesh.core.quality.level import (
    FAIR, GOOD, for_mesher, judge_result, level_word, metric_level, with_level)
from foammesh.core.project import Event
from foammesh.core.import_export import (
    ConverterFormat, ConverterImportService, extract_converter_warnings,
)
from foammesh.core.import_export.converter import FOAMMESH_HANDOFF_ENTRY
from foammesh.view.display_control.display_control import (
    DisplayControl, countedPartIds)
from foammesh.core.section.modes import SectionMode
from foammesh.view.display_control import view_modes
from foammesh.view.engine_context import (
    configured_engine, engine_from_listing, refresh_engine_context,
    refresh_mesh_provenance,
    wire_mesh_provenance)
from foammesh.view.widgets.job_progress import JobProgressWidget
from foammesh.view.widgets.justification_dialog import JustificationDialog
from foammesh.core.import_export.mesh_file_size import mesh_file_size
from foammesh.view.widgets.mesh_import_dialog import (
    MeshImportDialog, MeshUnitDialog, size_text)
from foammesh.view.menu.help.about_dialog import AboutDialog
from foammesh.view.menu.help.license_dialog import LicenseDialog
from foammesh.view.menu.help.step_help_dialog import StepHelpDialog
from foammesh.view.menu.help.step_help_texts import setup_help
from foammesh.support import lifecycle
from .close_request import CloseRequestFilter
from .crash_notice import CrashNoticeBanner, CrashReportDialog
from foammesh.view.menu.settings.preferences_dialog import PreferencesDialog
from foammesh.view.workflow_controls.task_page import EngineTaskPage
from foammesh.view.menu.mesh import MeshInfoDialog, QualityDashboardDialog, TransformDialog
from foammesh.view.geometry.geometry_manager import GeometryManager
from widgets.themed_icon import load_themed_icon
from foammesh.view.widget_factory import compose, make
from foammesh.view.theming.fonts import warm_application_font
from foammesh.view.theming.host_tab import host_rect_logical, hosted_in_tab
from .recent_files_menu import RecentFilesMenu
from .navigation_view import NavigationView
from .step_ribbon import StepRibbon
from .rendering_tool import RenderingTool
from .console_view import Console
from .run_panel import install_run_panel
from foammesh.core.mesh.presentation import count_text
from .mesh_composition import cell_count_text, composition_text
from .mesh_manager import MeshManager
from .step_manager import StepManager
from .history_panel import HistoryPanel
from .notification_centre import (
    drop_outcome, install_notification_centre, say_outcome, say_routine)
from .main_window_ui import Ui_MainWindow
from . import asked_open, case_coming
from .recovery_offer import offer_recovery
from . import typed_drafts
from .wsl_health_bar import WslHealthBar, show_runtime_diagnostics
from .retry_prompt import RetryPrompt
from .takeover_prompt import TakeoverPrompt
from .dock_layout import OUTLINE_DOCK, dock_the_regions
from .settings_sheet import NOTE as SETTINGS_SHEET_NOTE, SettingsSheet
from .three_region_shell import (
    REGION_A_MINIMUM, install_three_region_shell, layout_worth_recording,
    reveal_output_band, details_height, readable_band_height,
)
from .output_tabs import OutputTabRegistry
from .capture_manager import CaptureManager
from .captures_page import CapturesPage
from foammesh.core.capture import captures_dir, delete_capture
from foammesh.core.quality.geometry_fidelity import hotspot
from foammesh.rendering import (
    boundary_feature_edges, feature_overlay, patch_lines)
from foammesh.core.quality.geometry_fidelity import report as fidelity_report
from foammesh.core.viewport_state import (
    ViewStateError, delete_view, load_views, save_view)
from foammesh.view.display_control.region_picker import (
    RegionFilter, picker_entries)
from foammesh.view.display_control.viewport_overlay import (
    ViewportOverlay, part_role)
from foammesh.view.main_window.shortcut_registry import (
    REGISTRY as SHORTCUTS, adopt as adoptShortcut)
from foammesh.view.main_window.viewport_rail import ViewportRail
from foammesh.view.main_window.viewport_tool_edges import ViewportToolEdges
from foammesh.view.main_window.legend_controller import LegendController
from foammesh.view.display_control.deviation_panel import (
    DeviationPanel, deviationScalarBar, markDeviationBar)
from foammesh.core.quality.geometry_fidelity import live_distance
from .mesh_quality_tab import MeshQualityTab
from foammesh.core.geometry.diagnostics.repair import (
    REPAIR_BANDS, TESSELLATED_ACTIONS, apply_action, write_surface,
)
from foammesh.view.facade_client import FailedResult, query, submit
from foammesh.view.outside_task import modal

from .run_narration import (
    describe_cancellation, describe_start, show_run_verdict)
from .run_status_strip import RunStatusStrip
from .window_ties import WindowTies, later, ties_of
from widgets import async_message_box as messages
from foammesh.support.tasks import set_reporter as set_task_reporter, spawn
from widgets import async_dialog as dialogs


logger = logging.getLogger(__name__)


def _closeLoopIsRunning() -> bool:
    """DP-6762. True when an event loop is running to step a close task."""
    try:
        return asyncio.get_running_loop().is_running()
    except RuntimeError:
        return False

#: How long the verdict strip waits for a stored quality report before it
#: settles for "not checked". Reading a persisted report is a filesystem
#: operation; anything slower than this is a fault, not a slow disk.
QUALITY_READ_TIMEOUT = 5.0


def with_layer_coverage(verdict: dict) -> dict:
        """DP-664. The verdict, with any requested layers that were not grown.

        checkMesh grades the cells that exist, so a layer stage that grew
        nothing left the strip and Export reading `Every metric grades good`
        while the layer record said `no prism layers were added`. A stale
        verdict describes a different mesh and is left as it is.
        """
        if not verdict or verdict.get('stale'):
            return verdict
        try:
            result = query(app.facadeClient, 'mesh.layer_coverage')
        except (FacadeError, RuntimeError, OSError, ValueError, KeyError,
                AttributeError):
            logger.debug('no readable layer coverage', exc_info=True)
            return verdict
        payload = getattr(result, 'payload', result)
        return apply_layer_coverage(
            verdict, payload if isinstance(payload, dict) else {})


def holdBatchLock(ui, locked: bool) -> None:
    """DP-756. While a batch runs, Undo and Redo stay off whatever else
    refreshes the menus, so neither the menu nor Ctrl+Z can reach them."""
    if locked:
        ui.actionUndo.setEnabled(False)
        ui.actionRedo.setEnabled(False)
        # DP-5711. The File menu stays open during a batch; its entries are
        # what is held, and Save says why it is off.
        for action in fileMenuEntries(ui) or ():
            action.setEnabled(False)
        save = getattr(ui, 'actionSave', None)
        if save is not None and hasattr(save, 'setToolTip'):
            save.setToolTip(SAVE_WHILE_RUNNING)
            save.setStatusTip(SAVE_WHILE_RUNNING)


def fileMenuEntries(ui):
    """The File menu's entries, separators aside; None for a stand-in menu
    that cannot list them (DP-5711)."""
    menu = getattr(ui, 'menuFile', None)
    actions = getattr(menu, 'actions', None)
    if not callable(actions):
        return None
    return [action for action in actions() if not action.isSeparator()]


class _ChipClick(QObject):
    """Turns a left click on the collapsed verdict chip into a signal."""

    clicked = Signal()

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton
                and watched.rect().contains(event.position().toPoint())):
            # A click on Details has its own handler; leave it be.
            child = watched.childAt(event.position().toPoint())
            if not isinstance(child, QPushButton):
                self.clicked.emit()
        return False


#: Plan 50 IP9 (DP-6271). The events whose refresh reads the mesh again
#: unconditionally: they announce that the mesh itself was replaced (a stage,
#: a publish, an import or convert, an unlock that restored the mesh, a
#: recovery restore). Every other scene or history event only asks the mesh
#: manager to reload, and its guard returns at once when the request and the
#: polyMesh files are those of the mesh on screen -- so a committed field no
#: longer re-reads a mesh it did not touch.
MESH_REPLACING_EVENTS = (Event.ARTIFACT_MESH_CHANGED, Event.ARTIFACT_RESTORED)
#: DP-7872. The commands that put an earlier mesh back over a later run's.
MESH_RESTORING_OPERATIONS = ('mesh.restore', 'mesh.workflow.undo_unlock')
#: DP-7918, DP-8008. The commands that put another mesh in the case and do not
#: draw and name it themselves.
MESH_MOVING_OPERATIONS = ('history.undo', 'history.redo', 'mesh.engine.select',
                          'mesh.import.')


def _brings_a_case(method=None, *, kind=case_coming.MAKING, refused=None,
                   asks=lambda named: named.get('ask', True)):
    """Plan 57. Held while a case is opened or made. Going from one case to
    the next closes the first: the window keeps its parts meanwhile, and the
    Get started button does not come up between the box and the case.

    DP-8547. While one is on its way no other is begun (``case_coming``): the
    reason goes to the status line and *refused* is answered (called with the
    arguments when it can be), or it is raised when *asks* says that the
    caller is not a person. An OPENING has its file as first argument."""
    if method is None:
        return functools.partial(_brings_a_case, kind=kind, refused=refused,
                                 asks=asks)

    @functools.wraps(method)
    async def held(window, *args, **kwargs):
        path = args[0] if kind == case_coming.OPENING and args else ''
        first = case_coming.under_way(window) is None
        coming = None
        try:
            with case_coming.held(window, kind, path) as coming:
                window._casesComing = getattr(window, '_casesComing', 0) + 1
                window._caseNotOpened = False
                try:
                    return await method(window, *args, **kwargs)
                finally:
                    window._casesComing -= 1
                    arrange = getattr(window, '_arrangeForCase', None)
                    if callable(arrange):
                        arrange()
        except case_coming.StillComing as error:
            if not asks(kwargs):
                raise
            MainWindow._sayStillComing(window, error)
            return refused(*args, **kwargs) if callable(refused) else refused
        finally:
            if first and coming is not None and coming.left_out:
                MainWindow._sayLeftOut(window, coming)
    return held


def _give_back(holder, name, mine, clear=None) -> None:
    """Clear a hook of the app this window filled, unless another has it."""
    if getattr(holder, name, None) == mine:
        clear() if clear is not None else setattr(holder, name, None)


def _drop_log(handler) -> None:
    logging.getLogger().removeHandler(handler)
    handler.close()


def _saveDialogStart(directory):
    """DP-7969. Every save dialog opens in a folder that stays: the case may
    be a working copy that Close removes. A folder made to open in goes again
    when nothing is saved there."""
    from foammesh.core.case import project as projects
    project = app.project
    case = project.path if project is not None else None
    start = projects.save_start(case, directory,
                                app.settings.getRecentLocation())
    folder = projects.person_folder(case) if case else None
    made = projects.lend_folder(folder) if folder is not None \
        and folder in (Path(start), Path(start).parent) else []

    def answered(path):
        if not path or Path(path).parent != folder:
            projects.take_back(made)

    return start, answered


def _reads_again_when_taken(read):
    """DP-8162. A read of the mesh for the screen that ended because the mesh
    was taken away is no fault to report: what there is then is read."""
    @functools.wraps(read)
    async def reading(self, *args, **options):
        project = app.project
        try:
            await read(self, *args, **options)
        except mesh_guard.MeshReplaced:
            await MainWindow._readVerdictAgain(self, project)
    return reading


class MainWindow(QMainWindow):
    _vtkReaderProgress = Signal(str)
    #: DP-8105. Build solid changed the model of this case (any thread).
    _builtModelChanged = Signal(str)
    _closeTriggered = Signal(bool)

    def __init__(self, *, staged: bool = False):
        super().__init__()
        # DP-7967. What the window hears and has asked to be called for, let
        # go in one place when it closes or is deleted without closing.
        self._ties = WindowTies()
        self.destroyed.connect(lambda *_args, ties=self._ties: ties.leave())
        #: Plan 45 start-up. Building the window held the GUI thread ~2.5 s in
        #: one piece before the event loop ran (measured live, 17 October
        #: 2026). With ``staged`` -- the application's own start -- the event
        #: queue is served between the stages below, so no single stretch
        #: holds the thread long; ``MainWindow()`` builds it all in one go, as
        #: it always did. The window stays hidden until it is shown by
        #: :meth:`start`.
        self._stagedConstruction = staged
        #: Zero-delay calls the stages ask for, held until the last stage has
        #: run so none of them meets a half-built window.
        self._afterConstruction = [] if staged else None
        if staged:
            # The first text in the application font costs ~0.3 s once; it
            # is paid in a turn of its own instead of inside setupUi's.
            warm_application_font()
            self._constructionTurn()
        self._ui = Ui_MainWindow()
        if staged:
            # Plan 45 BOOT2. The viewport is ~0.45 s of setupUi's ~0.5 s
            # (MEASURED live, 17 October 2026); it serves the queue between
            # its own stages while the window is built in stages.
            rendering_widget_module.constructionTurn = self._constructionTurn
        try:
            self._ui.setupUi(self)
        finally:
            rendering_widget_module.constructionTurn = None
        # Plan 40 UXE1 (F7b). The keys the user rebound apply to every
        # shortcut made from here on.
        SHORTCUTS.attach(app.settings)
        dialogs.setSaveRule(_saveDialogStart)
        # Plan 40 UXE4 (F7e): a model dragged from the file manager imports.
        self.setAcceptDrops(True)
        self._constructionTurn()
        self._threeRegionShell = install_three_region_shell(self._ui)
        # Non-visual compatibility alias for controller/tests that inspect the
        # former member. It is permanent and has no hide/toggle action.
        self._sidebar = self._ui.regionAHost
        layout_state = getattr(
            app.settings, 'getThreeRegionLayout', lambda: {})()
        self._savedRegionSizes = layout_state.get('sizes')
        self._regionSplitterUserMoved = False
        # Plan 40 UXC3. The regions live in Qt-ADS docks from here on; the
        # saved arrangement (which dock floated, where, on which screen) is
        # restored before the sizes are applied.
        self._dockLayout = dock_the_regions(self._ui, self._threeRegionShell)
        # Plan 45 BOOT2. Docking (~0.2 s), restoring the saved arrangement
        # (~0.3 s) and the settings sheet were one ~0.55 s stage.
        self._constructionTurn()
        # Plan 43 LY3. A layout saved before the settings sheet is not
        # applied (it is kept under a backup key for a release); whoever had
        # one is told once.
        self._layoutNoteDue = bool(getattr(
            app.settings, 'migrateLayout', lambda: False)())
        saved_docks = getattr(app.settings, 'getDockLayout', lambda: None)()
        if saved_docks is not None:
            self._dockLayout.restore(saved_docks)
            self._constructionTurn()
        self._settingsSheet = SettingsSheet(
            layout=self._dockLayout, region_b=self._ui.regionBHost,
            host=self._ui.regionCHost, stack=self._ui.content,
            store=app.settings, step_name=self._currentStepName,
            step_question=self._currentStepQuestion,
            parent=self)
        self._ui.settingsSheet = self._settingsSheet
        if self._layoutNoteDue:
            self._soon(self._showLayoutNote)
        self._dockLayout.regions.moved.connect(
            lambda: setattr(self, '_regionSplitterUserMoved', True))
        self._dockLayout.arrangementChanged.connect(
            lambda: self._applyRegionSizes())
        self._threeRegionShell.apply_sizes(
            max(self.width(), 1280), self._savedRegionSizes)
        self._soon(self._applyRegionSizes)
        # Plan 43 LY2. The outline dock is retired, so its minimum width is
        # not a width the window has to keep.
        self.setMinimumWidth(
            self._threeRegionShell.minimum_window_width - REGION_A_MINIMUM
            - self._dockLayout.regions.handleWidth()
            if self._dockLayout.isRetired(OUTLINE_DOCK)
            else self._threeRegionShell.minimum_window_width)
        self._constructionTurn()

        self._applyThemedIcons()
        if app.themeManager is not None:
            app.themeManager.themeChanged.connect(self._applyVtkTheme)
            if app.themeManager.tokens is not None:
                self._applyVtkTheme(app.themeManager.resolved_name)

        self._ui.renderingSplitter.setStretchFactor(0, 0)
        self._ui.renderingSplitter.setStretchFactor(1, 1)

        self._recentFilesMenu = RecentFilesMenu(self._ui.menuOpen_Recent)
        self._recentFilesMenu.setRecents(app.settings.getRecentCases())

        self._navigationView = NavigationView(self._ui)
        # DP-134. The outline learns how wide it needs to be only once it has
        # rows -- the engine branch installs thirteen of them when a meshing
        # method is chosen -- so the pane has to be able to follow it.
        self._navigationView.paneWidthChanged.connect(
            lambda _width: self._applyRegionSizes())
        # MF27. The sheet header read the outline's current row only when the
        # page stack changed, which happens before an engine route moves the
        # current row: snappy "5. Base grid" was headed "4. Domain & regions".
        # Follow the outline itself, as the ribbon does.
        self._navigationView.outlineChanged.connect(
            self._settingsSheet.refresh_step_name)
        self._installOutlineRail()
        self._displayControl = DisplayControl(self._ui)
        self._renderingTool = RenderingTool(self._ui)
        # DP-2745. Presentation ops over the local API move this window.
        setRenderer = getattr(app, 'setPresentationRenderer', None)
        if callable(setRenderer):
            from foammesh.view.presentation_bridge import (
                DesktopPresentationRenderer)
            # DP-6556. Kept: a closing case resets what it remembers.
            self._presentationRenderer = DesktopPresentationRenderer(
                view=self._ui.renderingView, tool=self._renderingTool,
                display=self._displayControl, ui=self._ui)
            setRenderer(self._presentationRenderer)
            self._ties.hold(functools.partial(
                _give_back, app, '_presentationRenderer',
                self._presentationRenderer, lambda: setRenderer(None)))
        # Dialog review 2026-12-04. The window's questions that stand with no
        # case open (the project-open error) answer over the local API too.
        from foammesh.view.main_window import window_review_api
        window_review_api.register_application(self)
        # DP-8566. A command for the case that made way for the next one is
        # told that one is on its way.
        app.facade.case_on_its_way = coming = functools.partial(
            case_coming.refusal, self)
        self._ties.hold(functools.partial(
            _give_back, app.facade, 'case_on_its_way', coming))
        self._constructionTurn()
        self._outputTabs = OutputTabRegistry(self._ui.regionCTabHost)
        # Plan 26 WP3: the mesh viewport is no longer one of these tabs. It is
        # a permanent sibling above them, so watching the console during a run
        # no longer hides the mesh and inspecting the mesh no longer hides the
        # log. Registering it here again would restore exactly that defect.
        self._consoleView = Console()
        self._consoleView.setObjectName('regionCConsole')
        self._consoleView.setAccessibleName(self.tr('Meshing job console'))
        self._outputTabs.register_permanent(
            'console', self._consoleView, self.tr('Console'))
        self._meshQualityTab = MeshQualityTab()
        self._outputTabs.register_permanent(
            'quality', self._meshQualityTab, self.tr('Mesh quality'))
        # Plan 40 UXD1: the live run panel, fed by the same job events.
        self._runPanel = install_run_panel(self._outputTabs)
        self._verdictStrip = self._ui.meshVerdictStrip
        self._verdictStrip.activated.connect(self.showQualityReport)
        # Plan 43 LY9. A failed check names the step to look at, and the strip
        # opens it.
        from foammesh.view.engine_context import read_engine
        self._verdictStrip.engineProvider = lambda: read_engine(
            app.facadeClient.checkout())
        self._verdictStrip.stepRequested.connect(self.openLikelyStep)
        self._installOutputBandControls()
        # Plan 40 UXC4: taskbar progress, flash, opt-in notification.
        from foammesh.view.main_window.job_attention import (
            install_job_attention)
        self._jobAttention = install_job_attention(
            self, app.events, self._ui.menuView, settings=app.settings)
        # DP-7397. What this window holds, for the Erevnaa.AI tab it is in.
        from foammesh.view import host_state
        self._hostState = host_state.install(self)
        if self._hostState is not None:
            self._ties.hold(self._hostState.stop_writing)
        self._meshQualityTab.acceptRequested.connect(self._acceptMeshQuality)
        self._meshQualityTab.runCheckRequested.connect(
            self._runMeshCheckDashboard)
        self._meshQualityTab.elementSelected.connect(self._focusQualityElement)
        self._meshQualityTab.sizeSelected.connect(self._showSizedPlace)
        # Plan 39 VI8: the ranked worst-cell list is asked for from the tab.
        self._meshQualityTab.rankRequested.connect(
            lambda metric: self._displayControl.meshQualityInfo()
            .requestRanking(self._meshQualityTab, metric,
                            self._meshQualityTab.rank_count()))
        self._wireQualityInspector()
        self._meshQualityTab.saveSelectionRequested.connect(
            self._saveElementSelection)
        self._meshQualityTab.showSelectionRequested.connect(
            self._showElementSelection)
        self._meshQualityTab.deleteSelectionRequested.connect(
            self._deleteElementSelection)
        #: WP3.3. Auto-raise Quality when a run finishes -- console is what a
        #: user wants *during* a run, quality *after* -- but never once the user
        #: has chosen a tab themselves, or it steals focus mid-read.
        self._outputTabSelectedByUser = False
        self._ui.regionCTabHost.tabBarClicked.connect(
            lambda _index: setattr(self, '_outputTabSelectedByUser', True))
        active_output = str(layout_state.get('active_output') or 'console')
        self._outputTabs.show(
            active_output if self._outputTabs.contains(active_output)
            else 'console')
        if app.themeManager is not None and app.themeManager.tokens is not None:
            self._applyVtkTheme(app.themeManager.resolved_name)

        self._geometryManager: Optional[GeometryManager] = None
        #: Which of the five view modes the viewport is in. Empty until the
        #: user picks one: an empty case is not "Geometry mode with nothing
        #: in it", it is a viewport that has not been asked for anything yet.
        self._viewMode: str = ''
        #: Where the failed-cell walk is. -1 means "not started".
        self._failedCellSetIndex: int = -1
        self._meshManager = None
        self._stepManager = StepManager(self._navigationView, self._ui)
        # Plan 54 W1. While a run goes, a change of cores says it applies
        # from the next run.
        header = getattr(self, '_meshSettingsHeader', None)
        if header is not None:
            self._stepManager.batchStarted.connect(
                lambda: header.setRunning(True))
            self._stepManager.batchStopped.connect(
                lambda: header.setRunning(False))
        # Plan 40 UXC5 (F6d). The status bar keeps what it is told, behind a
        # bell with a *Go to* for each entry.
        install_notification_centre(
            self, self._notificationTarget, self._goToNotification)
        self._installTopBand()
        self.setTabOrder(
            self._ui.workflowStepTree, self._ui.wizardBackButton)
        self.setTabOrder(
            self._ui.wizardBackButton, self._ui.wizardProceedButton)
        self.setTabOrder(
            self._ui.wizardProceedButton, self._ui.regionCTabHost)
        self._actionPolicy = ActionPolicy()
        self._policyActions = {}
        self._menuRefreshPending = False
        self._projectRefreshPending = False
        self._apiGeometryPending = False
        #: DP-2851/DP-2852. Draws of a mesh still under way: an API run's
        #: result and the stored result of a case just opened.
        self._meshDraws = set()
        # DP-363. Set when a pending refresh is a history move, which has
        # to repaint the forms; cleared when it is flushed.
        self._projectRefreshRepaintsForms = False
        # DP-397. What the pending refresh is *for*. `_projectRefreshWide` is
        # set by anything this window cannot read as a rename, and a wide
        # refresh rebuilds the scene as it always did; the list holds the
        # (id, name) pairs of the renames seen since the last flush.
        self._projectRefreshWide = False
        self._projectRefreshRenames = []
        # Plan 50 IP9 (DP-6271). Set when a pending refresh holds an event
        # that replaced the mesh; the flush then reads it again whatever the
        # mesh manager's same-mesh guard would say.
        self._projectRefreshForcesMesh = False
        # Plan 50 IP13 (DP-6272). The menus' disk facts, read off the GUI
        # thread: the cache, the facts an event made stale, the count of
        # such events (a probe overtaken by one reads again), the last
        # terminal answer, and whether a probe is out.
        self._menuDisk = None
        self._menuDiskStaleKeys = set()
        self._menuDiskEpoch = 0
        self._menuTerminal = None
        self._menuDiskProbing = False
        self._capabilityWarmPending = False
        self._capabilityProbeFailure = None
        self._capabilityWanted = set()
        self._jobStateUnsubscribe = app.jobManager.subscribe_state(
            self._scheduleMenuRefresh)
        # DP-464. The menu is not the only thing a finished job frees.
        self._stepLockUnsubscribe = app.jobManager.subscribe_state(
            self._stepManager.refreshStepLock)
        # DP-7519. A run is active between two of its programs as well, and
        # what it held is given back when it ends, not with its last program.
        self._runStateUnsubscribe = pipeline_cancel.subscribe(
            self._runStateChanged)
        self._capabilityStateUnsubscribe = app.capabilities.subscribe_state(
            self._capabilitiesReprobed)
        # DP-7966. A window that goes without its close event leaves as well:
        # it went on being told of the runs, with its pages gone.
        self._ties.hold(
            self._jobStateUnsubscribe, self._stepLockUnsubscribe,
            self._runStateUnsubscribe, self._capabilityStateUnsubscribe,
            *self._bandUnsubscribes)
        # C3. The designed window is 1065 px tall; on a 1080 px screen the
        # status bar -- the only progress surface a task-page run has, and the
        # only place its Cancel lives -- was drawn below the bottom edge.
        self._jobProgress = JobProgressWidget(
            app.events, app.jobManager,
            lambda: self.showOutputTab('console'), self)
        self.statusBar().addPermanentWidget(self._jobProgress)
        # Plan 50 IP19 (DP-6361). Work started and not awaited that dies says
        # so here, on the status line, as well as in the log.
        # Held weakly: the reporter outlives a window a test closes.
        window = weakref.ref(self)
        set_task_reporter(lambda sentence: window() is not None
                          and MainWindow._reportLostTask(window(), sentence))
        # Plan 35 CR6. Up only while the WSL runtime is unreachable:
        # [Retry connection] [Restart WSL runtime] [Open diagnostics].
        self._wslHealthBar = self._installWslHealthBar()
        # A run lost to the WSL transport or to memory offers [Retry] (and
        # [Retry with fewer cores]) once, before its failure is reported.
        client = getattr(app, 'facadeClient', None)
        if client is not None and hasattr(client, 'retry_prompt'):
            client.retry_prompt = prompt = RetryPrompt(self)
            self._ties.hold(functools.partial(
                _give_back, client, 'retry_prompt', prompt))
        if client is not None and hasattr(client, 'takeover_prompt'):
            client.takeover_prompt = prompt = TakeoverPrompt(self)
            self._ties.hold(functools.partial(
                _give_back, client, 'takeover_prompt', prompt))
        self._constructionTurn()

        #: Feature-line actors while the overlay is shown.
        self._featureActors = []
        #: True while the fidelity colouring sits on the patches.
        self._fidelityPainted = False
        self._captureManager = CaptureManager(
            self._ui.renderingView, self._displayControl)
        self._viewportOverlay = ViewportOverlay(self._ui.renderingView)
        # FX1 (DP-2620). Placed by the clear area (`_placeViewportOverlay`),
        # not once in view coordinates: at (12, 12) it sat under the sheet.
        self._viewportOverlay.show()
        # DP-713. The deviation colouring's histogram, figures and legend.
        self._deviationPanel = DeviationPanel(self._ui.renderingView)
        self._deviationPanel.toleranceChanged.connect(
            self._deviationToleranceEdited)
        self._deviationPanel.scaleChanged.connect(
            self._deviationScaleEdited)
        self._deviationPanel.surfaceToggled.connect(
            self._deviationSurfaceToggled)
        self._deviationLegend = None
        self._deviationToleranceMm = None
        # Plan 43 LY11. One legend: Patches / Quality / Deviation.
        self._legendController = LegendController(
            self, self._ui.renderingView)
        qualityInfo = self._displayControl.meshQualityInfo()
        qualityInfo.highlightingChanged.connect(
            self._qualityColouringChanged)
        qualityInfo.scaleChanged.connect(self._legendController.refresh)
        # Plan 45 BOOT2. The rail (~0.25-0.35 s) is a stage of its own.
        self._constructionTurn()
        self._installViewportRail()
        self._mountGmshTools()
        self._prepareSectionPopover()
        self._installClearAreaFloats()
        self._adoptPreviewNotice()
        self._installResourceUsageAction()
        self._installShowStepsAction()
        self._stepManager.caseOpenChanged.connect(self._caseOpenChanged)
        self._stepManager.editsChanged.connect(self._pageEditsChanged)
        self._connectViewportControls()
        self._constructionTurn()

        self._dialog = None

        self._readyToQuit = False
        #: True only while an untitled case is being given a permanent home.
        #: The close guard must stay quiet for that one close.
        self._relocatingScratch = False

        self.setWindowIcon(meshAppProperties.icon())

        # OEM variants with analytics disabled get no Privacy page in
        # Preferences (DP-760: it is no longer a Help entry as well).
        self._privacyConfigured = Analytics().configured

        self._installStepHelpActions()
        self._installDiagnosticsActions()
        self._installShortcutsHelp()
        self._installUserManualHelp()
        #: Plan 35 CR0 step 6: the banner about a session that died, if any.
        self._crashNotice = None

        self._setupShortcuts()

        self._connectSignalsSlots()
        self._installConsoleMenu()
        self._installMeshQualityViews()
        self._wireClearAreaConsumers()
        # Plan 43 LY8. The View actions made above, laid out in the groups of
        # the plan's section 6.
        from foammesh.view.main_window.view_menu import install_view_menu
        install_view_menu(self)
        # Plan 43 LY3 / LY8. The settings column is a sheet; View > Settings
        # sheet (LY8's entries) is read by it.
        self._settingsSheet.bind_view_state(
            self._viewState, self._viewMenu)
        # The tool edges read the View menu's choices (pins, bottom bar,
        # Parts panel and chip, how the edges are revealed).
        self._viewportToolEdges.bindViewState(self._viewState)
        self._qualityViews.bind(self._viewState,
                                show_report=self.showQualityReport)

        # Plan 30 WP-08 (F-09). What a run did is said in one line, without
        # taking the window away, instead of in a modal raised over the
        # viewport that is drawing the mesh the sentence is about.
        #
        # QA-04. That line used to sit in the page footer, directly above the
        # Unlock / Finish / Next row, where it competed with the control that
        # moves the job forward and pushed the page up every time a run ended.
        # The footer is for walking the workflow. The sentence and its Cancel,
        # its offer and its log button are kept exactly as they are and moved
        # into a view of their own, reached from Help and from the quality
        # page, so a run can be read about deliberately rather than read over.
        #: The allocation of the run currently on the strip, so cancelling it
        #: can name the workers it stopped rather than only the job count.
        self._lastRunAllocation = None
        self._runStatusStrip = RunStatusStrip(self)
        self._runStatusStrip.cancelRequested.connect(self._cancelRunningJobs)
        self._runStatusStrip.offerAccepted.connect(self._drawOfferedResult)
        self._runStatusStrip.logRequested.connect(self._openRunLog)
        self._runStatusStrip.setWaitSource(                     # D06-S3
            lambda: getattr(getattr(app, 'jobManager', None),
                            'waiting_for_wsl', lambda: None)())
        # DP-9245. One Cancel by a run: the footer's, while it is on screen.
        self._stepManager.footerCancelShown.connect(
            self._runStatusStrip.setCancelElsewhere)
        self._stepManager.footerCancelShown.connect(
            self._jobProgress.setCancelElsewhere)
        # VI12 (F6c). The strip's Cancel used to be reachable only through
        # Help > Run details. While a run is going, a copy of the strip is
        # docked under the page footer, where the Cancel of the run is looked
        # for; the Run details view keeps the strip itself.
        self._runDockStrip = self._dockRunStrip()
        #: CP-02. The earlier accepted result the strip is currently offering,
        #: set when a run ends with no mesh of its own. Never drawn until the
        #: user takes the offer.
        self._offeredResult = None
        #: The run details view. Not modal, and never raised by the product:
        #: it opens when the user asks for it, from Help > Run details or
        #: from the Details control on the quality page.
        self._runDetailsView = QDialog(self)
        self._runDetailsView.setObjectName('runDetailsView')
        self._runDetailsView.setWindowTitle(self.tr('Run details'))
        self._runDetailsView.setModal(False)
        # DP-753. What the case has recorded is read here too, on a History
        # tab, instead of in a message box off the Edit menu.
        runDetailsOuter = QVBoxLayout(self._runDetailsView)
        self._runDetailsTabs = QTabWidget(self._runDetailsView)
        self._runDetailsTabs.setObjectName('runDetailsTabs')
        runDetailsOuter.addWidget(self._runDetailsTabs)
        runDetailsPage = QWidget(self._runDetailsTabs)
        self._runDetailsTabs.addTab(runDetailsPage, self.tr('Last run'))
        # UXD7. The tab is the History panel: every step Undo and Redo walk
        # (settings changes and mesh stage runs), with a jump to any of them;
        # the case's recorded transactions stay readable beneath it.
        historyPage = QWidget(self._runDetailsTabs)
        historyLayout = QVBoxLayout(historyPage)
        self._historyPanel = HistoryPanel(historyPage)
        self._historyPanel.jumpRequested.connect(self._jumpHistory)
        historyLayout.addWidget(self._historyPanel, 2)
        self._runHistoryText = QPlainTextEdit(historyPage)
        self._runHistoryText.setObjectName('runHistoryText')
        self._runHistoryText.setReadOnly(True)
        historyLayout.addWidget(self._runHistoryText, 1)
        self._runDetailsTabs.addTab(historyPage, self.tr('History'))
        self._historyTab = historyPage
        self._historyAction = QAction(self.tr('&History…'), self)
        self._historyAction.setObjectName('actionHistory')
        self._historyAction.setToolTip(self.tr(
            'List the steps undo and redo walk, and go to any of them'))
        self._historyAction.triggered.connect(lambda *_: self.showHistory())
        self._ui.menuEdit.addAction(self._historyAction)
        # Undo and Redo name the newest step as the menu opens, whatever
        # recorded it (a mesh stage run records one without an event).
        self._ui.menuEdit.aboutToShow.connect(self._updateMenuStates)
        runDetailsLayout = QVBoxLayout(runDetailsPage)
        # The strip hides itself when there is nothing to say, so the view
        # says that in words rather than opening on an empty rectangle.
        self._runDetailsEmpty = QLabel(
            self.tr('No run has been made in this case yet.'),
            self._runDetailsView)
        self._runDetailsEmpty.setObjectName('runDetailsEmpty')
        self._runDetailsEmpty.setWordWrap(True)
        runDetailsLayout.addWidget(self._runDetailsEmpty)
        runDetailsLayout.addWidget(self._runStatusStrip)
        runDetailsLayout.addStretch(1)
        # DP-6598. The view opened 315 x 582 px: the Last run tab held one
        # sentence in a tall empty box and every History line wrapped two or
        # three times. It opens about 560 px wide, and its height follows the
        # tab in front (Last run is as tall as what it says).
        self._runDetailsView.setMinimumWidth(MainWindow.RUN_DETAILS_WIDTH)
        self._runHistoryText.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._runDetailsTabs.currentChanged.connect(
            lambda _index: MainWindow._runDetailsTabChanged(self))

        # C3. `availableVirtualGeometry()` is the union of every attached
        # monitor, so a window opening on a 1080 px screen was clamped against
        # the tallest screen in the set -- and the bottom of the window, which
        # is where the status bar lives, ended up under the taskbar. The status
        # bar is the only progress surface a task-page run has and the only
        # place its Cancel button lives, so losing it is not cosmetic.
        self.setGeometry(MainWindow.startGeometry())
        # DP-6586. After the geometry, before the first show.
        self._installWindowChrome()
        self._finishConstruction()

    #: The window's size when there is no saved geometry to use.
    DEFAULT_GEOMETRY = (200, 100, 1280, 770)

    @staticmethod
    def startGeometry():
        """Where the window opens.

        Standalone: the saved geometry, fitted to the screen it is on.
        Erevnaa tab handover (2026-12-19): hosted by Erevnaa.AI in a tab, the
        saved geometry is not restored (the tab places the window); the
        window opens on the tab's rectangle, else at the default size, at
        normal size (never minimised or maximised)."""
        if hosted_in_tab():
            geometry = host_rect_logical()
            if geometry is not None:
                return geometry
            geometry = QRect(*MainWindow.DEFAULT_GEOMETRY)
        else:
            geometry = app.settings.getLastMainWindowGeometry()
        screen = (QGuiApplication.screenAt(geometry.center())
                  or app.qApplication.primaryScreen())
        return getFit(geometry, screen.availableGeometry())

    @staticmethod
    def rememberGeometry(geometry) -> bool:
        """Save *geometry* for the next start; False when it is not saved.
        Erevnaa tab handover (2026-12-19): hosted by Erevnaa.AI in a tab, the
        tab's geometry is never saved over the standalone window's."""
        if hosted_in_tab():
            return False
        app.settings.updateLastMainWindowGeometry(geometry)
        return True

    def _constructionTurn(self) -> None:
        """Plan 45 start-up: serve the event queue between two stages.

        Only for the application's staged start, which builds the window
        before its event loop runs; nothing is shown yet, so no input reaches
        the half-built window, and calls it queues are held by :meth:`_soon`.
        """
        if self._stagedConstruction:
            QApplication.processEvents()

    def _finishConstruction(self) -> None:
        self._stagedConstruction = False
        held, self._afterConstruction = self._afterConstruction, None
        for call in held or ():
            later(self, 0, call)

    def _soon(self, call) -> None:
        """*call* on the next turn, held while the window is built.

        DP-6637. The window is the timer's context: a window closed and
        deleted in the same turn it was built drops the call with it, where
        a bare callable still ran ``_applyRegionSizes`` on the deleted
        window ("Internal C++ object (MainWindow) already deleted").
        """
        if self._afterConstruction is not None:
            self._afterConstruction.append(call)
        else:
            later(self, 0, call)

    def _dockRunStrip(self):
        """Mount the run strip's docked copy under the footer, or None."""
        bar = getattr(self._ui, 'wizardActionBar', None)
        host = bar.parentWidget() if bar is not None else None
        layout = host.layout() if host is not None else None
        if layout is None:
            return None
        dock = RunStatusStrip(host, docked=True)
        layout.insertWidget(layout.indexOf(bar) + 1, dock, 0)
        dock.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._runStatusStrip.addMirror(dock)
        return dock

    @property
    def renderingView(self):
        return self._ui.renderingView

    @property
    def consoleView(self):
        return self._consoleView

    def showOutputTab(self, key: str):
        """Select one existing Region C output without changing Regions A/B."""
        self.openOutputBand()
        return self._outputTabs.show(key)

    # -- Plan 40 UXC2: the output band on demand, and focus mode -------------- #

    # -- Plan 43 LY5: the clear area and the centring ---------------------- #

    @property
    def clearArea(self):
        """The controller that centres the model between the sheet and the
        console. The settings sheet registers itself with
        ``clearArea.add_occluder(sheet, 'left' | 'right')``."""
        return self._clearArea

    # -- Plan 44 MF3: the top band, the status strip, the clear area ---------- #

    #: The menu bar's height, in the title bar row or in a row of its own.
    MENU_HEIGHT = 24
    #: The step ribbon under the top row.
    RIBBON_HEIGHT = 36

    def menuBar(self):
        """The window's menu bar, also while it sits in the title bar row.

        Once the row is the menu widget, ``QMainWindow.menuBar()`` finds no
        QMenuBar there, makes a new empty one and sets it in the row's place
        (which deletes the row), so every caller reaches the real one here.
        """
        menubar = getattr(getattr(self, '_ui', None), 'menubar', None)
        if menubar is not None:
            return menubar
        return super().menuBar()

    def titleBar(self):
        """FoamMesh's own title bar row, or None with the native caption."""
        return getattr(self, '_titleBar', None)

    def topRowHeight(self) -> int:
        """The row above the ribbon: the 32 px title bar row, or the 24 px
        menu row under the native caption."""
        bar = self.titleBar()
        return bar.HEIGHT if bar is not None else self.MENU_HEIGHT

    def _installTopBand(self) -> None:
        """One band over the viewport with no margin, gap or gutter between
        it and the view: the 32 px title bar row (icon, menus, title, window
        buttons) above the 36 px ribbon, 68 px in all (DP-6586).
        With the native caption (``FOAMMESH_NATIVE_TITLE_BAR=1``, or the
        offscreen platform), a 24 px menu row above the ribbon, 60 px."""
        self._titleBar = None
        self._windowChrome = None
        self.menuBar().setFixedHeight(self.MENU_HEIGHT)
        from foammesh.view.theming import window_chrome
        if window_chrome.wanted():
            self._buildTitleBar()
        central = self.centralWidget()
        layout = central.layout() if central is not None else None
        if layout is not None:
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
        # The viewport's frame: no gutter at its right or bottom either.
        box = getattr(self._ui, 'groupBox_24', None)
        if box is not None and box.layout() is not None:
            box.layout().setContentsMargins(0, 0, 0, 0)
        # The run and progress strip lives in the status strip (U7): the
        # viewport's own copy of it stays off the picture. Its Cancel is the
        # status strip's, and reaches every wait the same way.
        self._runHostInStatusBar = True
        self._syncStripToStatusBar()

    def _buildTitleBar(self) -> None:
        """The menu bar moves into the title bar row, which becomes the menu
        widget. Moving the menu bar out of the window takes it off the main
        window's layout (Qt clears the layout's menu bar when that child
        leaves), so ``setMenuWidget`` has nothing to delete."""
        from foammesh.view.main_window.title_bar import TitleBar
        menubar = self.menuBar()
        self._menubarFit = (menubar.sizePolicy(), menubar.minimumWidth(),
                            menubar.maximumWidth())
        bar = TitleBar(self, menubar)
        bar.set_app_name(meshAppProperties.fullName)
        self.setMenuWidget(bar)
        self._titleBar = bar
        self._placeMeshSettingsHeader()

    def _dropTitleBar(self) -> None:
        """Back to the native caption and a menu row of its own."""
        bar = self._titleBar
        if bar is None:
            return
        self._titleBar = None
        menubar = self.menuBar()
        self.removeEventFilter(bar)
        menubar.removeEventFilter(bar)
        menubar.setParent(self)
        policy, minimum, maximum = self.__dict__.pop(
            '_menubarFit', (menubar.sizePolicy(), 0, 16777215))
        menubar.setSizePolicy(policy)
        menubar.setMinimumWidth(minimum)
        menubar.setMaximumWidth(maximum)
        # The header leaves the row before setMenuBar deletes the row.
        for widget in (getattr(self, '_meshSettingsHeader', None),
                       getattr(self, '_resourceMeters', None)):
            if widget is not None and widget.parent() is bar:
                hidden = widget.isHidden()
                widget.setParent(self)
                widget.setHidden(hidden)
        # setMenuBar deletes the row it replaces.
        self.setMenuBar(menubar)
        menubar.show()
        self._placeMeshSettingsHeader()

    def _installWindowChrome(self) -> None:
        """Tell the window system about the title bar row: before the first
        show and after the geometry is set, because the Windows chrome keeps
        the client area where it is when it takes the caption away and the
        generic one changes the window flags. When it cannot be installed
        the window keeps the native caption and the old layout."""
        bar = self._titleBar
        if bar is None:
            return
        from foammesh.view.theming import window_chrome
        chrome = window_chrome.install(self, bar)
        if chrome is None:
            logger.warning('Own title bar not installed: the native caption '
                           'and the 24 px menu row are used')
            self._dropTitleBar()
            return
        self._windowChrome = chrome
        if not hasattr(chrome, 'normal_geometry'):
            # The Windows chrome connects the system menu itself.
            bar.systemMenuRequested.connect(chrome.show_system_menu)
        chrome.sync()
        self._syncTitleBarTheme()

    def windowChrome(self):
        """The installed window chrome, or None with the native caption."""
        return getattr(self, '_windowChrome', None)

    def _syncTitleBarTheme(self) -> None:
        """The frameless chrome paints its own 1 px border in the theme's
        border colour. The Windows chrome needs nothing here: the theme
        manager's ``window_frame.apply_to_all`` sets the border colour and
        the dark/light frame on every shown window already, and the row
        itself is styled by the application style sheet."""
        chrome = getattr(self, '_windowChrome', None)
        setter = getattr(chrome, 'set_border_color', None)
        if not callable(setter):
            return
        manager = getattr(app, 'themeManager', None)
        tokens = getattr(manager, 'tokens', None)
        try:
            setter(tokens.value('border.default') if tokens is not None
                   else None)
        except Exception:                                    # noqa: BLE001
            logger.debug('the window border colour was not set',
                         exc_info=True)

    def nativeEvent(self, eventType, message):
        """Windows messages for the title bar row go to the window chrome
        first (hit test, caption area, the maximise button's snap layouts);
        it answers None for everything else."""
        chrome = getattr(self, '_windowChrome', None)
        if chrome is not None:
            answer = chrome.native_event(eventType, message)
            if answer is not None:
                return answer
        return super().nativeEvent(eventType, message)

    def _syncStripToStatusBar(self) -> None:
        view = getattr(getattr(self, '_ui', None), 'renderingView', None)
        strip = getattr(view, '_strip', None)
        setter = getattr(strip, 'setSuppressed', None)
        if callable(setter):
            setter(bool(getattr(self, '_runHostInStatusBar', False)))

    def _syncSizeGrip(self) -> None:
        """No size grip when maximised; a grip when the window is a window."""
        bar = self.statusBar()
        if hasattr(bar, 'setSizeGripEnabled'):
            bar.setSizeGripEnabled(
                not (self.isMaximized() or self.isFullScreen()))

    def _applyCaption(self) -> None:
        """Q5: the native caption in the chrome colour (a no-op off Windows).
        Used while the window keeps the native caption; with the title bar
        row the Windows chrome's ``sync`` colours the frame instead."""
        try:
            from foammesh.view.theming import window_frame
            manager = getattr(app, 'themeManager', None)
            tokens = getattr(manager, 'tokens', None)
            if tokens is None:
                return
            window_frame.apply_caption(
                self, dark=(manager.resolved_name == 'dark'),
                caption=tokens.value('background.chrome'),
                border=tokens.value('border.default'))
        except Exception:                                    # noqa: BLE001
            logger.debug('the caption colour was not applied', exc_info=True)

    def showEvent(self, event):
        super().showEvent(event)
        chrome = getattr(self, '_windowChrome', None)
        if chrome is None:
            self._applyCaption()
        elif hasattr(chrome, 'normal_geometry') and not event.spontaneous():
            # The Windows chrome, after the first show: by now the native-
            # sibling rule may have made the row a native window, whose hit
            # test it has to hand on; its sync also colours the frame. The
            # generic chrome follows shows itself.
            chrome.sync()
        self._syncSizeGrip()

    def clearRectOfView(self):
        """The clear area in the viewport's pixels: the view's own
        ``clearRect()`` (Plan 44 MF7), else the controller's."""
        view = self._ui.renderingView
        accessor = getattr(view, 'clearRect', None)
        rect = accessor() if callable(accessor) else None
        if isinstance(rect, QRect):
            return rect
        controller = getattr(self, '_clearArea', None)
        return controller.clearRect() if controller is not None else None

    def _wireClearAreaConsumers(self) -> None:
        """What lays itself out against the clear area is told when it moves.

        * MF23: the layout-C inspector card is hosted on the view and placed
          in the clear area; it shows while the model is coloured by quality.
        * MF16: the worst-value labels keep inside the clear rectangle.
        """
        self._meshQualityTab.attach_inspector_card(
            self._ui.renderingView, self.clearRectOfView)
        self._syncInspectorOnModel()
        card = self._meshQualityTab.inspector_card()
        if card is not None:
            # DP-2685: the layout-C inspector card is a floating item too, so
            # the viewport overlay (placed last) stands off it.
            from foammesh.view.main_window import clear_area as ca
            self._clearArea.add_float(card, ca.FLOAT_RANK_PANEL, card.place)
            self._placeViewportOverlay()
        self._clearArea.changed.connect(self._clearRectChanged)
        info = self._displayControl.meshQualityInfo()
        info.highlightingChanged.connect(
            lambda _on: self._syncInspectorOnModel())

    def _clearRectChanged(self, _rect=None) -> None:
        layer = getattr(getattr(self, '_qualityViews', None), '_layer', None)
        if layer is not None:
            self.feedClearRect(layer)

    def feedClearRect(self, layer) -> None:
        """Give a ``WorstLabelLayer`` the clear rectangle: render pixels,
        y down, as ``clear_area.clear_rect`` returns it."""
        from foammesh.view.main_window.clear_area import clear_rect
        controller = self._clearArea
        view = self._ui.renderingView
        setKeepOut = getattr(layer, 'set_keep_out', None)
        if callable(setKeepOut):
            setKeepOut(self.overlayKeepOut)
        layer.set_clear_rect(clear_rect(
            int(view.width()), int(view.height()), controller.insets()))

    def modelScreenRect(self):
        """Plan 45 V6. The model on screen as a QRect in the view's pixels
        (y down): the projected box of the parts drawn, or None."""
        boxes = []
        for name in ('_meshManager', '_geometryManager'):
            manager = getattr(self, name, None)
            getter = getattr(manager, 'getDisplayedBounds', None)
            try:
                bounds = getter() if callable(getter) else None
            except Exception:                                # noqa: BLE001
                bounds = None
            if bounds is not None:
                boxes.append(tuple(bounds.toTuple()))
        view = self._ui.renderingView
        getRenderer = getattr(view, 'renderer', None)
        renderer = getRenderer() if callable(getRenderer) else None
        if not boxes or renderer is None:
            return None
        width, height = renderer.GetSize()
        if width <= 0 or height <= 0 or view.width() <= 0:
            return None
        scale = view.width() / float(width)
        xs, ys = [], []
        for box in boxes:
            for x in box[0:2]:
                for y in box[2:4]:
                    for z in box[4:6]:
                        renderer.SetWorldPoint(x, y, z, 1.0)
                        renderer.WorldToDisplay()
                        dx, dy, _dz = renderer.GetDisplayPoint()
                        xs.append(dx * scale)
                        ys.append((height - dy) * scale)
        left, top = int(min(xs)), int(min(ys))
        return QRect(left, top, max(1, int(max(xs)) - left),
                     max(1, int(max(ys)) - top))

    def overlayKeepOut(self) -> list:
        """Plan 45 V3/V10. ``[(x0, y0, x1, y1)]`` in the view's pixels (y
        down): the widgets standing over the picture -- the clear area's
        floating items (the overlay card, the legend, the deviation panel,
        an open popover), the tool bars at the top and the bottom and the
        rail (DP-8832), and the axis cross (DP-8669). What is written on the
        model is placed off them."""
        rects = []
        controller = getattr(self, '_clearArea', None)
        floats = getattr(controller, 'float_rects', None)
        if callable(floats):
            rects.extend(floats())
        edges = getattr(self, '_viewportToolEdges', None)
        rail = getattr(self, '_viewportRail', None)
        view = self._ui.renderingView
        for frame in (getattr(edges, '_topFrame', None),
                      getattr(edges, '_bottomFrame', None),
                      rail.bar() if rail is not None else None):
            try:
                if frame is not None and frame.isVisible():
                    # DP-6831. Through the window the two share, never the
                    # screen: a native child's screen position is stale after
                    # the window is placed (clear_area.rect_in_view, DP-6760).
                    from foammesh.view.main_window.clear_area import (
                        rect_in_view)
                    corner = rect_in_view(view, frame).topLeft()
                    rects.append(QRect(corner, frame.size()))
            except RuntimeError:
                pass
        cross = getattr(view, 'cornerBox', None)             # DP-8669
        cross = cross() if callable(cross) else None
        if cross is not None:
            rects.append(cross)
        scales = getattr(view, 'legendBoxes', None)         # DP-8678
        return [(r.x(), r.y(), r.x() + r.width(), r.y() + r.height())
                for r in rects if r is not None and not r.isEmpty()] + (
                    list(scales() or ()) if callable(scales) else [])

    def _syncInspectorOnModel(self) -> None:
        """The inspector card follows the colouring: on while the model is
        coloured by quality (the Quality view mode, or the poor cells
        highlighted)."""
        control = getattr(self, '_displayControl', None)
        getter = getattr(control, 'meshQualityInfo', None)
        info = getter() if callable(getter) else None
        highlighting = bool(info is not None and info.isHighlighting())
        colour_mode = (view_modes.QUALITY
                       if self._viewMode == view_modes.QUALITY
                       or highlighting else '')
        tab = getattr(self, '_meshQualityTab', None)
        if tab is None:
            return
        tab.set_inspector_on_model(
            colour_mode == view_modes.QUALITY)

    def _installClearArea(self, band) -> None:
        from foammesh.view.main_window.clear_area import ClearAreaController
        self._clearArea = ClearAreaController(self._ui.renderingView)
        self._clearArea.add_occluder(band.band_widget, 'bottom')
        band.subscribe_geometry(self._clearArea.update)
        # The settings sheet (Plan 43 LY3) is an occluder while it floats or
        # is minimised to its tab; pinned, it sits in the dock beside the
        # viewport and takes nothing from it (its frame is hidden then).
        sheet = getattr(self, '_settingsSheet', None)
        if sheet is not None:
            self.registerSheet(sheet.frame, lambda: sheet.side, tab=sheet.tab)
            sheet.changed.connect(self._clearArea.update)
            # Plan 45 PINQ: one re-centre per pin or unpin, at its end.
            hold = getattr(sheet, 'add_arrangement_hold', None)
            if hold is not None:
                hold(self._clearArea.held)
        # Plan 43 section 1: re-centre on every sheet, console and tab change.
        # A tab or page change can resize either without a Resize reaching the
        # watcher first (the tab's content sets the band's wanted height).
        for source, signal in (
                (getattr(self._ui, 'regionCTabHost', None), 'currentChanged'),
                (getattr(self._ui, 'content', None), 'currentChanged')):
            if source is not None and hasattr(source, signal):
                getattr(source, signal).connect(
                    lambda *_a: self._clearArea.update())

    def _installClearAreaFloats(self) -> None:
        """FX1 (DP-2620, DP-2621). The floating items of the clear area keep
        off one another by one rule (`ClearAreaController.add_float`): the
        rail's popovers and the notice strip first, then the Parts chip, the
        legend (bound by its controller) and last the viewport overlay, which
        stands at the clear area's top left and follows it."""
        from foammesh.view.main_window import clear_area as ca
        controller = self._clearArea
        rail = getattr(self, '_viewportRail', None)
        if rail is not None:
            for key in rail.tools():
                popover = rail.popover(key)
                if popover is not None:
                    controller.add_float(popover, ca.FLOAT_RANK_POPOVER)
        getter = getattr(self._ui.renderingView, 'noticeStrip', None)
        strip = getter() if callable(getter) else None
        if isinstance(strip, QWidget):
            controller.add_float(strip, ca.FLOAT_RANK_NOTICE)
        edges = getattr(self, '_viewportToolEdges', None)
        chip = edges.chip() if edges is not None else None
        if chip is not None:
            controller.add_float(chip, ca.FLOAT_RANK_CHIP)
        panel = getattr(self, '_deviationPanel', None)
        if panel is not None:
            # V16 (DP-2650): the deviation panel stands in the clear area.
            controller.add_float(panel, ca.FLOAT_RANK_PANEL, panel.place)
            panel.setClearArea(controller)
        controller.add_float(self._viewportOverlay, ca.FLOAT_RANK_OVERLAY,
                             self._placeViewportOverlay)
        self._placeViewportOverlay()
        keepOff = getattr(self._ui.renderingView, 'setOverlayKeepOut', None)
        if callable(keepOff):                                   # DP-8832
            keepOff(self.overlayKeepOut)

    def viewportOverlayRect(self) -> QRect:
        """Where the viewport overlay should stand, in the view's pixels: the
        clear area's top left, 6 px in, below the top pill when the two
        share columns (the Parts chip's rule), and off every floating item
        placed before it (DP-8691: which must not put it back under the
        pill)."""
        from foammesh.view.main_window.clear_area import (
            OVERLAY_INSET, avoid_rect)
        overlay = self._viewportOverlay
        controller = self._clearArea
        clear = controller.clearRect()
        wanted = overlay.rect().translated(clear.x() + OVERLAY_INSET,
                                           clear.y() + OVERLAY_INSET)
        edges = getattr(self, '_viewportToolEdges', None)
        top_rect = getattr(edges, '_topRect', None)
        pill = None
        if callable(top_rect):
            try:
                pill = QRect(top_rect())
            except (RuntimeError, AttributeError, TypeError):
                pill = None
            if pill is not None and wanted.intersects(pill.adjusted(
                    -OVERLAY_INSET, -OVERLAY_INSET,
                    OVERLAY_INSET, OVERLAY_INSET)):
                wanted.moveTop(pill.y() + pill.height() + OVERLAY_INSET)
        return avoid_rect(wanted, clear,
                          [pill, *controller.float_blockers(overlay)])

    def _placeViewportOverlay(self) -> None:
        overlay = getattr(self, '_viewportOverlay', None)
        if overlay is None or getattr(self, '_clearArea', None) is None:
            return
        rect = self.viewportOverlayRect()
        if overlay.pos() != rect.topLeft():
            overlay.move(rect.topLeft())

    def registerSheet(self, sheet, side='left', *, tab=None) -> None:
        """Make the settings sheet (floating or pinned, left or right) and
        its minimised tab occluders of the viewport (Plan 43 LY5)."""
        self._clearArea.register_sheet(sheet, side, tab=tab)

    def openOutputBand(self) -> None:
        """Open the band under the viewport (a run, a failure, a click)."""
        band = getattr(self._ui, 'regionCBandController', None)
        if band is not None:
            band.open()

    def _bringOutputUp(self) -> None:
        """DP-8423. The tab just shown answers a press: it is seen.

        With the console folded, Mesh > Info put its numbers in a tab nobody
        saw, and the press did nothing.
        """
        opener = getattr(self, 'openOutputBand', None)
        if callable(opener):
            opener()
        splitter = getattr(getattr(self, '_ui', None), 'regionCSplitter', None)
        if splitter is not None:
            reveal_output_band(splitter)

    def _installOutputBandControls(self) -> None:
        """Wire Ctrl+J, F11 / Esc, the chip click and the run triggers."""
        from foammesh.view.main_window.console_band import ConsoleLayout
        band = self._ui.regionCBandController.configure(
            layout=ConsoleLayout.from_dict(
                getattr(app.settings, 'getConsoleLayout', lambda: {})()),
            window_height=self.height,
            current_tab_key=lambda: self._outputTabs.key_for_current(),
            save=lambda value: getattr(
                app.settings, 'updateConsoleLayout',
                lambda _v: None)(value.to_dict()))
        self._ui.regionCBandController = band
        # Plan 43 LY4 (DP-1660): the console is docked at the sheet's edge.
        band.follow_sheet(self._settingsSheet)
        band.subscribe_geometry(self._applyRegionSizes)
        self._installClearArea(band)
        self._bandAction = self._ui.menuView.addAction(
            self.tr('Output pa&nel'))
        self._bandAction.setObjectName('actionOutputBand')
        self._bandAction.setShortcut('Ctrl+J')
        adoptShortcut('view.outputBand', self._bandAction)
        self._bandAction.setCheckable(True)
        self._bandAction.setToolTip(self.tr(
            'Show or hide the console and the Mesh quality report under '
            'the viewport'))
        self._bandAction.triggered.connect(lambda _checked=False: self._toggleBand())
        self._arrangeAction = self._ui.menuView.addAction(
            self.tr('Arran&ge panels'))
        self._arrangeAction.setObjectName('actionArrangePanels')
        self._arrangeAction.setCheckable(True)
        self._arrangeAction.setToolTip(self.tr(
            'Show the title bars of the outline and the settings column so '
            'they can be dragged, tabbed together or floated'))
        self._arrangeAction.toggled.connect(
            lambda on: self._dockLayout.set_title_bars(on))
        self._resetLayoutAction = self._ui.menuView.addAction(
            self.tr('Standard la&yout'))
        self._resetLayoutAction.setObjectName('actionResetLayout')
        self._resetLayoutAction.setToolTip(self.tr(
            'Put the outline, the settings column, the console and the '
            'viewport back where they start, and forget the saved '
            'arrangement'))
        self._resetLayoutAction.setShortcut('Ctrl+0')
        adoptShortcut('view.standardLayout', self._resetLayoutAction)
        self._resetLayoutAction.triggered.connect(
            lambda _checked=False: self.resetLayout())
        self._focusAction = self._ui.menuView.addAction(
            self.tr('Focu&s mode'))
        self._focusAction.setObjectName('actionFocusMode')
        self._focusAction.setShortcut('F11')
        adoptShortcut('view.focusMode', self._focusAction)
        self._focusAction.setCheckable(True)
        self._focusAction.setToolTip(self.tr(
            'Hide the outline, the page and the output panel so the model '
            'fills the window. Esc brings them back.'))
        self._focusAction.triggered.connect(
            lambda _checked=False: self._toggleFocusMode())
        # Esc only means something while focus mode is on; off, it is left to
        # dialogs, popups and the console's search bar.
        self._focusEscape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._focusEscape.setContext(Qt.ShortcutContext.WindowShortcut)
        adoptShortcut('view.focusExit', self._focusEscape)
        self._focusEscape.setEnabled(False)
        self._focusEscape.activated.connect(self._toggleFocusMode)
        band.subscribe(self._bandStateChanged)
        # The chip is a button as a whole: a click anywhere on it opens the band.
        self._bandChipFilter = _ChipClick(self)
        self._verdictStrip.installEventFilter(self._bandChipFilter)
        self._bandChipFilter.clicked.connect(self._toggleBand)
        # A run starting and a run failing both bring the console up.
        self._bandUnsubscribes = [
            app.events.subscribe(Event.JOB_STARTED, self._onJobOpensBand),
            app.events.subscribe(Event.JOB_FAILED, self._onJobFailsBand),
            app.events.subscribe(Event.JOB_FINISHED, self._onJobEndsBand),
            app.events.subscribe(Event.JOB_CANCELLED, self._onJobEndsBand),
        ]
        self._bandStateChanged(band.is_open, band.in_focus_mode)

    def _installConsoleMenu(self) -> None:
        """Plan 43 LY4: View > Console, the console's choices in one place.

        The existing View actions (Output panel, Ctrl+J; Console, Ctrl+Shift+C;
        Notify when a run ends) stay where they are; the submenu holds them
        too, with the new ones beside them."""
        from foammesh.view.main_window.console_band import (
            HEIGHT_PRESETS, WIDTH_PRESETS, exclusive_group)
        from foammesh.view.main_window.shortcut_registry import (
            REGISTRY as _SHORTCUTS)
        band = self._ui.regionCBandController
        menu = self._ui.menuView.addMenu(self.tr('Conso&le'))
        menu.setObjectName('menuConsole')
        self._consoleMenu = menu
        menu.addAction(self._bandAction)
        self._minimiseAction = menu.addAction(self.tr('&Minimised'))
        self._minimiseAction.setObjectName('actionConsoleMinimised')
        self._minimiseAction.setCheckable(True)
        self._minimiseAction.setShortcut('Ctrl+`')
        adoptShortcut('view.consoleMinimise', self._minimiseAction)
        self._minimiseAction.setToolTip(self.tr(
            'Fold the console to a 28 px header, or open it again'))
        self._minimiseAction.triggered.connect(
            lambda _checked=False: band.toggle_minimised())
        # Ctrl+Shift+C stays on the View > Console action it always was on;
        # this entry reaches the same tab from the submenu. The key is shown
        # as a hint after the tab (DP-1659); it is not bound a second time.
        openTab = menu.addAction(
            self.tr('Open at the &console tab') + '\t'
            + ', '.join(_SHORTCUTS.keys('view.console')))
        openTab.setObjectName('actionConsoleOpenAtTab')
        openTab.triggered.connect(lambda _c=False: self.showOutputTab('console'))
        self._openOnRunAction = menu.addAction(
            self.tr('Open when a run &starts'))
        self._openOnRunAction.setObjectName('actionConsoleOpenOnRun')
        self._openOnRunAction.setCheckable(True)
        self._openOnRunAction.setChecked(band.layout.open_on_run)
        self._openOnRunAction.toggled.connect(band.set_open_on_run)
        notify = getattr(self._jobAttention, 'action', None)
        if notify is not None:
            menu.addAction(notify)
        menu.addSeparator()
        heightGroup = exclusive_group(self)
        height_menu = menu.addMenu(self.tr('&Height'))
        height_menu.setObjectName('menuConsoleHeight')
        self._consoleHeightActions = {}
        for value in (None,) + HEIGHT_PRESETS:
            text = (self.tr('Standard') if value is None
                    else self.tr('%1 px').replace('%1', str(value)))
            action = height_menu.addAction(text)
            action.setObjectName(
                'actionConsoleHeight' + ('Standard' if value is None
                                         else str(value)))
            action.setCheckable(True)
            heightGroup.addAction(action)
            action.triggered.connect(
                lambda _c=False, v=value: band.set_height(v))
            self._consoleHeightActions[value] = action
        widthGroup = exclusive_group(self)
        width_menu = menu.addMenu(self.tr('&Width'))
        width_menu.setObjectName('menuConsoleWidth')
        self._consoleWidthActions = {}
        for value in (None,) + WIDTH_PRESETS:
            text = (self.tr('To the right edge') if value is None
                    else self.tr('%1 px').replace('%1', str(value)))
            action = width_menu.addAction(text)
            action.setObjectName(
                'actionConsoleWidth' + ('Edge' if value is None
                                        else str(value)))
            action.setCheckable(True)
            widthGroup.addAction(action)
            action.triggered.connect(
                lambda _c=False, v=value: band.set_width(v))
            self._consoleWidthActions[value] = action
        band.subscribe_geometry(self._consoleMenuState)
        band.subscribe(lambda _open, _focus: self._consoleMenuState())
        self._consoleMenuState()

    def _installMeshQualityViews(self) -> None:
        """Plan 43 LY10: the Mesh quality tab's layout, the worst values on
        the model and the statistics caption, and their View menus."""
        from foammesh.view.main_window.quality_views import (
            install_quality_views)

        views = install_quality_views(self, self._meshQualityTab, app.settings)
        self._qualityViews = views
        info = self._displayControl.meshQualityInfo()
        for signal in (info.scaleChanged, info.highlightingChanged):
            signal.connect(lambda *_a: views.refresh())
        info.availabilityChanged.connect(
            lambda available: None if available else views.clear())
        self._displayControl.visibilityChanged.connect(
            lambda *_a: views.follow_parts())

    def _consoleMenuState(self) -> None:
        """Keep the Console submenu's checks true to the band."""
        band = self._ui.regionCBandController
        if not hasattr(self, '_consoleHeightActions'):
            return
        self._minimiseAction.blockSignals(True)
        self._minimiseAction.setChecked(band.is_minimised)
        self._minimiseAction.blockSignals(False)
        for table, current in ((self._consoleHeightActions,
                                band.layout.height),
                               (self._consoleWidthActions,
                                band.layout.width)):
            match = current if current in table else 'custom'
            for key, action in table.items():
                action.setChecked(key == match)

    # -- Plan 54 W1: the Mesh settings header and sheet ------------------ #

    def _installMeshSettingsHeader(self, ribbon) -> None:
        """The route text and the cores control in the title bar row, just
        after the case's name (Plan 57), and the CPU and RAM meters at its
        right end; the route text opens Mesh settings…."""
        from foammesh.view.main_window.mesh_settings_header import (
            MeshSettingsHeader)
        header = MeshSettingsHeader(self, settings=app.settings)
        self._meshSettingsHeader = header
        self._meshSettingsSheet = None
        header.setVisible(False)
        self._installResourceMeters()
        self._placeMeshSettingsHeader()
        header.settingsRequested.connect(self.showMeshSettings)
        header.statusMessage.connect(
            lambda text: self.statusBar().showMessage(text, 8000))
        header.resourcesChanged.connect(self._meshResourcesChanged)

    def _placeMeshSettingsHeader(self) -> None:
        """The controls and the meters into the title bar row, or, under the
        native caption, the menu row's right-hand corner. Called again when
        the row changes."""
        header = getattr(self, '_meshSettingsHeader', None)
        if header is None:
            return
        meters = getattr(self, '_resourceMeters', None)
        menubar = self.menuBar()
        bar = self.titleBar()
        corner = self.__dict__.pop('_menuRowCorner', None)
        if bar is not None:
            bar.setControls(header)
            if meters is not None:
                bar.setMeters(meters)
            if corner is not None:
                menubar.setCornerWidget(None, Qt.Corner.TopRightCorner)
                corner.deleteLater()
            return
        from foammesh.view.main_window.title_bar import MenuRowCorner
        if corner is None:
            corner = MenuRowCorner(self, header, meters)
            menubar.setCornerWidget(corner, Qt.Corner.TopRightCorner)
            corner.show()
        self._menuRowCorner = corner

    def _installResourceMeters(self) -> None:
        """The CPU and RAM meters (Plan 57 TB3), shown unless View > Show
        resource usage is off."""
        from foammesh.view.main_window.resource_meters import ResourceMeters
        view = weakref.ref(self._ui.renderingView)

        def videoMemory():
            read = getattr(view(), 'videoMemory', None)
            return read() if callable(read) else None
        self._resourceMeters = ResourceMeters(self, gpu=videoMemory)
        read = getattr(app.settings, 'getResourceMeters', None)
        self._resourceMeters.setVisible(read() if callable(read) else True)

    def resourceMeters(self):
        return getattr(self, '_resourceMeters', None)

    def meshSettingsHeader(self):
        return getattr(self, '_meshSettingsHeader', None)

    def remoteMeshSettings(self, **parameters) -> dict:
        """The local API's ``window.mesh_settings`` (Plan 54 W1)."""
        from foammesh.view.main_window import mesh_settings_api
        return mesh_settings_api.mesh_settings(self, **parameters)

    def remoteMeshResources(self, **parameters) -> dict:
        """The local API's ``window.mesh_resources`` (Plan 54 W1)."""
        from foammesh.view.main_window import mesh_settings_api
        return mesh_settings_api.mesh_resources(self, **parameters)

    def _meshResourcesChanged(self, _values=None) -> None:
        sheet = getattr(self, '_meshSettingsSheet', None)
        if sheet is not None:
            sheet.refresh()

    def refreshMeshSettingsHeader(self, *, opened: bool = False) -> None:
        """Show the case's target, mesher and size on the header. On a case
        that has just opened, cores above this machine's are lowered (one
        status line), and the sheet is shown if the preference asks."""
        header = getattr(self, '_meshSettingsHeader', None)
        if header is None:
            return
        client = getattr(app, 'facadeClient', None)
        route = {}
        if app.project is not None and client is not None:
            from foammesh.view.meshing_method.mesh_settings_sheet import (
                case_route)
            try:
                route = case_route(client)
            except Exception:                                # noqa: BLE001
                route = {}
        engine = str(route.get('engine_id') or '')
        if engine == 'unselected':
            engine = ''
        target = str(route.get('target_solver') or '')
        if target == 'unselected':
            target = ''
        header.setRoute(target, engine, str(route.get('size_preset') or ''))
        header.setVisible(bool(route))
        sheet = getattr(self, '_meshSettingsSheet', None)
        if sheet is not None and sheet.isVisible():
            sheet.refresh()
        if opened and route:
            header.lowerToMachine()
            if app.settings.getShowMeshSettingsOnOpen():
                self.showMeshSettings()

    def meshSettingsSheet(self, *, create: bool = True):
        """The Mesh settings sheet (made once, hidden until asked for)."""
        sheet = getattr(self, '_meshSettingsSheet', None)
        if sheet is None and create and app.project is not None:
            from foammesh.view.meshing_method.mesh_settings_sheet import (
                MeshSettingsSheet)
            sheet = MeshSettingsSheet(
                app.facadeClient, self, settings=app.settings,
                refusal=lambda: MainWindow._noChangeNow(self))
            sheet.changeMesherRequested.connect(self._sheetChangeMesher)
            sheet.changeRefused.connect(self._mesherNotChanged)
            sheet.statusMessage.connect(
                lambda text: self.statusBar().showMessage(text, 8000))
            self._meshSettingsSheet = sheet
        return sheet

    def showMeshSettings(self):
        """Mesh settings…: open the sheet (modeless), refreshed."""
        sheet = self.meshSettingsSheet()
        if sheet is None:
            self.statusBar().showMessage(
                self.tr('Open or make a case first.'), 5000)
            return None
        sheet.refresh()
        sheet.show()
        sheet.raise_()
        sheet.activateWindow()
        return sheet

    def closeMeshSettings(self) -> None:
        sheet = getattr(self, '_meshSettingsSheet', None)
        if sheet is not None:
            sheet.hide()

    def _dropMeshSettingsSheet(self) -> None:
        """A closed case's sheet goes with it (it holds that case's
        client)."""
        sheet = getattr(self, '_meshSettingsSheet', None)
        self._meshSettingsSheet = None
        if sheet is not None:
            sheet.hide()
            sheet.deleteLater()

    @qasync.asyncSlot(str, str)
    async def _sheetChangeMesher(self, engine_id, target_solver):
        """Change mesher… on the sheet: the window's own door."""
        try:
            await self.changeMesher(engine_id, target_solver=target_solver)
        except CopyCancelled as error:
            self.statusBar().showMessage(str(error), 8000)
        except (FacadeError, OSError, ValueError) as error:
            text, details = messages.reasonOf(
                error, self.tr('The mesher was not changed.'))
            await AsyncMessageBox().warning(
                self, self.tr('Change mesher'), text, detailedText=details)

    @qasync.asyncSlot(str)
    async def _mesherNotChanged(self, reason):
        await AsyncMessageBox().warning(
            self, self.tr('Change mesher'), reason)

    def _noChangeNow(self) -> str:
        """DP-7799. Why the mesher cannot be changed at this moment, or ''.
        The change is a command, and behind a run it waited unseen."""
        if pipeline_cancel.run_active(
                getattr(app, 'jobManager', None),
                getattr(app.project, 'path', None)):
            return self.tr(
                'A run of this case is going on. Stop it or wait until it '
                'has ended, then change the mesher.')
        return ''

    def _installOutlineRail(self) -> None:
        """Plan 43 LY2. The step ribbon replaces the Outline dock.

        The outline tree stays as the model the ribbon reads; the ribbon is
        one line under the menu bar. Ctrl+B keeps its key and means the
        ribbon's compact form (numbers only); Ctrl+PageUp and Ctrl+PageDown
        step between the usable steps.
        """
        ribbon = StepRibbon(self._navigationView, self)
        self._stepRibbon = ribbon
        self._dockLayout.host_box.insertWidget(0, ribbon)
        self._installMeshSettingsHeader(ribbon)
        # The ribbon is one 36 px line; a gap under it would be a second line.
        self._dockLayout.host_box.setSpacing(0)
        self._dockLayout.host_box.setContentsMargins(0, 0, 0, 0)
        ribbon.setOptions(getattr(
            app.settings, 'getStepRibbon', lambda: {})())
        ribbon.optionsChanged.connect(self._onRibbonOptionsChanged)
        # Plan 44 F4. A tab that cannot be used yet says why on the status
        # bar when it is clicked (the mockup's flash); the step stays shut.
        ribbon.unavailableClicked.connect(
            lambda text: self.statusBar().showMessage(text, 8000))

        view = self._ui.menuView
        self._railAction = view.addAction(self.tr('Step ribbon: &numbers only'))
        self._railAction.setObjectName('actionOutlineRail')
        self._railAction.setShortcut('Ctrl+B')
        adoptShortcut('view.outlineRail', self._railAction)
        self._railAction.setCheckable(True)
        self._railAction.setToolTip(self.tr(
            'Show the step ribbon as step numbers only, or with full labels '
            'again'))
        self._railAction.triggered.connect(
            lambda _checked=False: self.toggleOutlineRail())
        self._navigationView.railToggleRequested.connect(
            self.toggleOutlineRail)

        self._ribbonColourAction = view.addAction(
            self.tr('Step ribbon: colour by &state'))
        self._ribbonColourAction.setObjectName('actionStepRibbonColour')
        self._ribbonColourAction.setCheckable(True)
        self._ribbonColourAction.toggled.connect(ribbon.setColourByState)
        self._ribbonLocksAction = view.addAction(
            self.tr('Step ribbon: show &locks'))
        self._ribbonLocksAction.setObjectName('actionStepRibbonLocks')
        self._ribbonLocksAction.setCheckable(True)
        self._ribbonLocksAction.toggled.connect(ribbon.setShowLocks)
        self._stepPreviousAction = view.addAction(self.tr('Previous step'))
        self._stepPreviousAction.setObjectName('actionStepPrevious')
        self._stepPreviousAction.setShortcut('Ctrl+PgUp')
        adoptShortcut('view.stepPrevious', self._stepPreviousAction)
        self._stepPreviousAction.triggered.connect(
            lambda _checked=False: ribbon.step(-1))
        self._stepNextAction = view.addAction(self.tr('Next step'))
        self._stepNextAction.setObjectName('actionStepNext')
        self._stepNextAction.setShortcut('Ctrl+PgDown')
        adoptShortcut('view.stepNext', self._stepNextAction)
        self._stepNextAction.triggered.connect(
            lambda _checked=False: ribbon.step(1))
        self._syncRibbonActions()
        # The page column tells the window how wide the page on screen needs
        # to be, so a wide table page gets its room in a large window.
        self._ui.regionBPageColumn.wantedWidthChanged.connect(
            lambda _width: self._applyRegionSizes())

    def _syncRibbonActions(self) -> None:
        ribbon = self._stepRibbon
        for action, checked in ((self._railAction, ribbon.numbersOnly()),
                                (self._ribbonColourAction, ribbon.colourByState()),
                                (self._ribbonLocksAction, ribbon.showLocks())):
            action.blockSignals(True)
            action.setChecked(checked)
            action.blockSignals(False)

    def _onRibbonOptionsChanged(self, record: dict) -> None:
        self._syncRibbonActions()
        getattr(app.settings, 'setStepRibbon', lambda _r: None)(record)
    def _onNoStep(self) -> bool:
        """The page on screen is no step, whatever row the steps stand on
        (DP-8074): the settings sheet shows the page's own title."""
        return self._noCase or isinstance(
            self._ui.content.currentWidget(), ExternalMeshPage)

    def _currentStepQuestion(self) -> str:
        """Plan 54 W5 (rule 1). The question of the step on screen, for the
        line under the settings sheet's title; '' on a page that is no step."""
        if self._onNoStep():
            return ''
        try:
            row = self._navigationView.currentRowId()
        except (AttributeError, RuntimeError):
            return ''
        if not row:
            return ''
        from foammesh.view.engine_context import engine_context
        from foammesh.view.main_window.step_questions import question
        try:
            engine = engine_context(app).engine
        except Exception:                                    # noqa: BLE001
            engine = ''
        return question(row, engine)

    def _currentStepName(self) -> str:
        """The step on screen, for the minimised settings sheet's tab."""
        if self._onNoStep():
            return ''           # Plan 57: the page's own title, "Get started"
        try:
            tree = self._navigationView._tree
            return str(tree.currentIndex().data(Qt.ItemDataRole.DisplayRole)
                       or '').strip()
        except (AttributeError, RuntimeError):
            return ''

    def _showLayoutNote(self) -> None:
        """Plan 43 LY3. The one-time note after the saved layout was retired."""
        try:
            self.statusBar().showMessage(SETTINGS_SHEET_NOTE, 30000)
        except RuntimeError:                # the window is already gone
            pass

    def resetLayout(self) -> None:
        """View > Reset layout: the default arrangement and default sizes."""
        band = getattr(self._ui, 'regionCBandController', None)
        if band is not None and band.in_focus_mode:
            band.leave_focus()
        if band is not None and hasattr(band, 'standard'):
            band.standard()
        self._restoreColourStandard()
        self._threeRegionShell.set_rail(False)
        self._stepRibbon.setOptions({})
        getattr(app.settings, 'setStepRibbon', lambda _r: None)(
            self._stepRibbon.options())
        self._syncRibbonActions()
        self._arrangeAction.setChecked(False)
        self._dockLayout.reset()
        # Plan 43 LY8. Ctrl+0: the View menu's own choices go back too.
        viewState = getattr(self, '_viewState', None)
        if viewState is not None:
            viewState.reset_layout()
        self._settingsSheet.reset()
        self._regionSplitterUserMoved = False
        self._savedRegionSizes = None
        getattr(app.settings, 'updateThreeRegionLayout', lambda **_kw: None)(
            sizes=None, active_output=self._outputTabs.key_for_current())
        getattr(app.settings, 'updateDockLayout', lambda _r: None)(None)
        self._applyRegionSizes()
        clear_area = getattr(self, '_clearArea', None)
        if clear_area is not None:
            clear_area.reset()

    def _restoreColourStandard(self) -> None:
        """Ctrl+0 puts the colour back to the user's standard (Plan 43 section
        4). The standard itself arrives with LY11/LY12; until it is saved
        there is nothing to restore and the colour is left as it is."""
        standard = getattr(app.settings, 'getColourStandard', lambda: None)()
        apply = getattr(self._ui.renderingView, 'applyColourStandard', None)
        if standard and apply is not None:
            apply(standard)

    def toggleOutlineRail(self) -> bool:
        """Ctrl+B. Returns whether the step ribbon shows numbers only after."""
        band = getattr(self._ui, 'regionCBandController', None)
        if band is not None and band.in_focus_mode:
            # The ribbon is hidden in focus mode; Ctrl+B waits for Esc.
            return self._stepRibbon.numbersOnly()
        self._stepRibbon.setNumbersOnly(not self._stepRibbon.numbersOnly())
        self._syncRibbonActions()
        return self._stepRibbon.numbersOnly()

    def _onJobOpensBand(self, **_kwargs) -> None:
        try:
            self._ui.regionCBandController.run_started()
        except RuntimeError:        # the window is being torn down
            pass

    def _onJobFailsBand(self, **_kwargs) -> None:
        try:
            self._ui.regionCBandController.run_failed()
        except RuntimeError:
            pass

    def _onJobEndsBand(self, **_kwargs) -> None:
        """UXR: a band a run opened folds once the last run has ended well.

        The wait lets a pipeline's next job start before the band flickers
        shut and open again."""
        try:
            band = self._ui.regionCBandController
            band.run_ended()
            later(self, 1500, self._settleBand)
            # A stage run is a step in the undo history; the Edit menu's Undo
            # (label, and whether it is enabled at all) must say so.
            later(self, 1500, self._refreshMenusAfterRun)
        except RuntimeError:
            pass

    def _refreshMenusAfterRun(self) -> None:
        try:
            self._updateMenuStates()
        except RuntimeError:        # the window is being torn down
            pass

    def _settleBand(self) -> None:
        try:
            self._ui.regionCBandController.settle_after_runs()
        except RuntimeError:
            pass

    def _toggleBand(self) -> None:
        self._ui.regionCBandController.toggle()

    def _toggleFocusMode(self) -> None:
        self._ui.regionCBandController.toggle_focus()

    def inFocusMode(self) -> bool:
        return self._ui.regionCBandController.in_focus_mode

    def _bandStateChanged(self, is_open: bool, in_focus: bool) -> None:
        for action, checked in ((self._bandAction, is_open),
                                (self._focusAction, in_focus)):
            action.blockSignals(True)
            action.setChecked(checked)
            action.blockSignals(False)
        self._focusEscape.setEnabled(in_focus)
        ribbon = getattr(self, '_stepRibbon', None)
        if ribbon is not None:
            ribbon.setVisible(not in_focus and not self._noCase)
        sheet = getattr(self, '_settingsSheet', None)
        if sheet is not None:
            sheet.set_focus_mode(in_focus)
        # The 8 px frame round the regions is the page's breathing room; with
        # the page gone it is only wasted model.
        layout = self.centralWidget().layout()
        if layout is not None:
            if in_focus:
                if not hasattr(self, '_marginsBeforeFocus'):
                    self._marginsBeforeFocus = layout.contentsMargins()
                layout.setContentsMargins(0, 0, 0, 0)
            elif hasattr(self, '_marginsBeforeFocus'):
                layout.setContentsMargins(self._marginsBeforeFocus)
                del self._marginsBeforeFocus
        if not in_focus:
            self._applyRegionSizes()

    #: True from a close until the next open (Plan 57).
    _noCase = False

    def _caseOpenChanged(self, is_open: bool) -> None:
        """With no case open the window has no steps, no Proceed and no mesh
        to speak of, and no settings column, console or viewport tools: the
        menus and the empty viewport are left (user, 2026-12-11)."""
        self._noCase = not is_open
        self._stepRibbon.setVisible(is_open and not self.inFocusMode())
        self._ui.wizardProceedButton.setVisible(is_open)
        self._verdictStrip.setVisible(is_open)
        self._settingsSheet.refresh_step_name()
        if is_open:
            self._caseNotOpened = False
        self._arrangeForCase()

    #: Whether ``start`` has run. A window built by a test keeps its parts.
    _startedOnce = False
    #: How many opens are under way, and whether the last one failed with its
    #: reason in the console.
    _casesComing = 0
    _caseNotOpened = False

    def _arrangeForCase(self) -> None:
        """The column, the console and the viewport's tools are on screen
        while a case is open, and the Get started button while neither a case
        nor the box is."""
        if not self._startedOnce:
            return
        empty = self._noCase or getattr(app, 'project', None) is None
        page = self._stepManager.welcomePage
        if not empty or not self._casesComing or self._caseNotOpened:
            self._settingsSheet.set_withheld(empty)
            self._ui.regionCBandController.set_withheld(
                empty and not self._caseNotOpened)
            self._viewportToolEdges.setWithheld(empty)
            self._viewportOverlay.setWithheld(empty)
        page.offer(empty and not self._casesComing
                   and self._getStartedBox() is None)

    # -- WP7/WP8: the viewport's own controls ------------------------------ #

    def _previewActionRequested(self, action: str):
        """Plan 35 CR3. A button under the viewport's preview notice."""
        manager = getattr(self, '_meshManager', None)
        if manager is None:
            return
        if action == 'retry':
            spawn(manager.retryPreview(), what='Retrying the preview')
        elif action == 'load_volume':
            spawn(manager.loadFullVolume(), what='Loading the full volume')
        elif action == 'build_anyway':
            self._confirmBuildPreviewAnyway(
                lambda yes: yes and spawn(manager.buildPreviewAnyway(),
                                          what='Building the preview'))

    def _confirmBuildPreviewAnyway(self, then) -> None:
        """"Build anyway" warns first: the worker may take most of the memory.

        ``then(True)`` on Yes (Plan 50 IP19: asked without a nested loop).
        """
        from foammesh.support import resource_budget

        total, _available = resource_budget.physical_memory()
        messages.ask(
            QMessageBox.Icon.Warning,
            self, self.tr('Build the preview anyway?'),
            self.tr('The preview worker will be allowed up to {0} (90% of '
                    'this computer\'s memory). Other programs may slow down '
                    'or be paged out while it runs, and the worker is still '
                    'stopped if it goes over. FoamMesh itself is not at '
                    'risk.').format(resource_budget.format_bytes(
                        int(total * 0.9))),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            then=lambda answer: then(answer == QMessageBox.StandardButton.Yes))

    def _adoptPreviewNotice(self):
        """Plan 43 LY7. The preview notice (Try again, Build anyway, Load
        full volume) stands in the Viewport notice strip at the top centre of
        the view, with the progress strip, not in the Parts card."""
        getter = getattr(self._ui.renderingView, 'noticeStrip', None)
        strip = getter() if callable(getter) else None
        if strip is not None:
            strip.adoptNotice(self._viewportOverlay.previewNoticeWidget())

    def _installViewportRail(self):
        """Plan 40 UXE2. The tool rail and its popovers (section 4.4 item 6).

        The lists that used to open on top of the model -- the parts, the cut
        plane, the section, the display switches -- are popovers hung from a
        narrow rail at the viewport's right edge. The widgets are the ones
        they always were, moved, so each control still has one copy.
        """
        overlay = self._viewportOverlay
        tool = self._renderingTool
        rail = ViewportRail(self._ui.renderingView)
        self._viewportRail = rail
        overlay.setRailMode(True)
        # A short rail folds the highest ``fold`` first (Plan 45 N): the
        # background and the axes go first, Parts and the Inspector last.
        rail.addTool('parts', self.tr('Parts'), 'volume.svg',
                     overlay.takePartsPanel(),
                     tip=self.tr('Parts: show, hide, isolate and explode'))
        # Plan 45 N (P9, Q3 b). The display switches are rail tools of their
        # own, one button each, in a group under a rule after Parts; Show
        # elements stays a panel, opened by its own button. The Display
        # popover that held them all is gone.
        for key, title, widget, button, tip, fold in tool.railDisplayTools():
            rail.adoptTool(key, title, widget, button=button, tip=tip,
                           group=1, fold=fold)
        rail.addTool('elements', self.tr('Show elements'), 'face.svg',
                     tool.displayPanel(), group=1, fold=4,
                     tip=self.tr('Show elements: colour by, cell types, '
                                 'nodes, shrink, labels'))
        # Plan 45 N (Q1 a). No Cut plane or Section tool on the rail: the top
        # bar's Section button opens the one section panel, with its Cut
        # plane and Section tabs (Plan 45 L, ``openSectionPanel``).
        rail.addTool('inspector', self.tr('Inspector'), 'poorCells.svg', None,
                     group=2, fold=1,
                     tip=self.tr('Inspector: the mesh quality report'))
        overlay.partsRequested.connect(lambda: rail.open('parts'))
        rail.actionRequested.connect(self._railToolPressed)
        overlay.sceneEmptyChanged.connect(
            lambda empty: rail.setSceneEmpty(empty, ('parts',)))
        rail.setSceneEmpty(overlay.isSceneEmpty(), ('parts',))
        settings = app.settings
        if hasattr(settings, 'getViewportRail'):
            rail.setPreferences(settings.getViewportRail())
            rail.preferencesChanged.connect(settings.updateViewportRail)
        # Customise: right-click the horizontal toolbar as well as the rail.
        toolbar = self._ui.toolbar
        toolbar.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        toolbar.customContextMenuRequested.connect(
            lambda point: rail.showCustomiseMenu(toolbar.mapToGlobal(point)))
        action = self._ui.menuView.addAction(self.tr('&Viewport tool rail'))
        action.setObjectName('actionViewportRail')
        action.setCheckable(True)
        action.setChecked(rail.preferences()['rail'])
        action.setToolTip(self.tr(
            'Show or hide the tool rail at the right edge of the viewport'))
        action.toggled.connect(
            lambda on: rail.setPreferences(
                {**rail.preferences(), 'rail': on}, emit=True))
        rail.preferencesChanged.connect(
            lambda prefs: action.setChecked(prefs['rail']))
        # Its own name: `_railAction` is UXC1's outline rail (Ctrl+B), whose
        # check mark `toggleOutlineRail` keeps. Sharing the name left Ctrl+B
        # without its action and ticked this one when the outline folded.
        self._viewportRailAction = action
        # Plan 43 LY6, LY7. The top bar, the bottom bar and the rail fold to
        # nubs; the Parts chip opens the Parts panel.
        self._viewportToolEdges = ViewportToolEdges(self, rail)
        # Plan 44 MF3: the pills stand on the clear area's centre line and
        # follow it (a sheet or the console moved, a resize).
        self._viewportToolEdges.attachClearArea(self._clearArea)
        self._installViewActions(rail)

    def _installViewActions(self, rail) -> None:
        """Plan 39 VI15. View > Copy view, Save view as..., Hover readout; the
        tool rail's width is the overlay layout's right inset."""
        view = self._ui.renderingView
        menu = self._ui.menuView

        def applyInset(pixels=None):
            layout = view.overlayLayout()
            if layout is None:      # a view without the overlay layout
                return
            layout.setRightInset(int(rail.extent() if pixels is None
                                     else pixels))
            view.arrangeOverlays()
        rail.extentChanged.connect(applyInset)
        applyInset()

        copy = menu.addAction(self.tr('&Copy view'))
        copy.setObjectName('actionCopyView')
        copy.setToolTip(self.tr(
            'Copy the viewport to the clipboard as an image at twice the '
            'window size'))
        copy.triggered.connect(lambda _c=False: view._copyView())
        save = menu.addAction(self.tr('Save &view as…'))
        save.setObjectName('actionSaveViewAs')
        save.setToolTip(self.tr(
            'Save the viewport as an image, optionally with a transparent '
            'background'))
        save.triggered.connect(lambda _c=False: view._saveViewAs())
        hover = menu.addAction(self.tr('&Hover readout'))
        hover.setObjectName('actionHoverReadout')
        hover.setCheckable(True)
        hover.setChecked(bool(view.hoverReadoutEnabled()))
        hover.setToolTip(self.tr(
            'Show the cell or face under the cursor with its field values'))
        hover.toggled.connect(view.setHoverReadoutEnabled)
        # VI14. A cell picked on a cut says what the volume cell it stands
        # for is, not what the cut surface kept.
        view.setHoverVolumeProvider(self._hoverVolume)
        view.setHoverNameProvider(self._hoverName)
        view.setHoverInfoProvider(self._hoverInfo)
        self._copyViewAction = copy
        self._saveViewAction = save
        self._hoverReadoutAction = hover

    def _hoverName(self, name: str) -> str:
        """DP-9564. A surface of the geometry is drawn under its number; the
        card calls it what the list does."""
        surfaces = getattr(self, '_geometryManager', None)
        info = surfaces.actorInfo(name) if surfaces is not None else None
        return str(info.name()) if info is not None else name

    def _hoverInfo(self, name: str) -> dict:
        """DP-9662. The mesh the cells of *name* are numbered in: a zone, or
        the failed cells, holds a copy of its own."""
        from foammesh.rendering.actor_info import MeshActor
        if not isinstance(self._meshManager.actorInfo(name), MeshActor):
            return {}
        region, category, _zone = ('', *str(name).split(':'))[-3:] \
            if str(name).count(':') == 2 else ('', '', '')
        whole = self._meshManager.actorInfo(
            f'{region}:internalMesh' if category else 'internalMesh')
        return {'mesh': whole.dataSet() if whole is not None else None}

    def _hoverVolume(self, name: str):
        """The whole volume the viewport actor *name* was cut from."""
        from foammesh.core.mesh import cell_inspect
        from foammesh.rendering.actor_info import MeshActor
        info = self._meshManager.actorInfo(name)
        data = info.dataSet() if hasattr(info, 'dataSet') else None
        # DP-8158. A patch of a Gmsh mesh too: a cut one has other points.
        return data if (isinstance(info, MeshActor)
                        or cell_inspect.has_identity(data)) else None

    def _installResourceUsageAction(self) -> None:
        """View > Show resource usage: the meters in the title bar (Plan 57;
        a panel over the viewport before), remembered."""
        settings = app.settings
        meters = self._resourceMeters
        action = self._ui.menuView.addAction(self.tr('Show resource &usage'))
        action.setObjectName('actionShowResourceUsage')
        action.setCheckable(True)
        action.setToolTip(self.tr(
            'Show the processor and memory load in the title bar'))
        action.setChecked(not meters.isHidden())

        def toggled(checked):
            meters.setVisible(checked)
            if hasattr(settings, 'updateResourceMeters'):
                settings.updateResourceMeters(checked)
        action.toggled.connect(toggled)
        self._resourceAction = action

    def _installShowStepsAction(self) -> None:
        """Plan 60. View > Show steps made by a connected program: each
        step a program driving the window takes is shown and held."""
        from foammesh.view.main_window import show_steps
        try:
            show_steps.install(self, app.settings, getattr(app, 'facade', None))
        except Exception:                                  # noqa: BLE001
            logger.exception('the Show steps row could not be added')
        from foammesh.view.main_window import settings_follower
        settings_follower.install(self, app)                    # DP-7449

    def _railToolPressed(self, key: str) -> None:
        if key == 'inspector':
            self.showQualityReport()

    def _prepareSectionPopover(self):
        """Plan 45 L (P4, P5, Q1 a). The top bar's Section button is the one
        home of slicing: the cut tool's own `SectionPanel` (one instance,
        taken off the Display Control page) in a popover docked under the
        button, with its *Cut plane* and *Section* tabs.

        The overlay's copy is mirrored onto the same section only while the
        rail still carries a *Cut plane* or *Section* tool (package N retires
        them); with neither left there is one panel and no mirror.

        Plan 45 start-up: the popover itself is made the first time it is
        asked for (:meth:`sectionPopover`). It is hidden until the Section
        button opens it, and moving the whole panel into it held the start
        ~0.14 s. :meth:`_installSectionPopover` makes it."""
        cut = self._displayControl.cutTool()
        rail = getattr(self, '_viewportRail', None)
        if rail is not None and any(
                key in rail.tools() for key in ('cut', 'section')):
            cut.addMirror(self._viewportOverlay.sectionPanel())
        cut.hidePageCopy()
        self._sectionPopover = None
        cut.panel().sectionChanged.connect(self._syncSectionButton)
        cut.colouredAnew.connect(self._showSectionLegend)       # DP-9577

    def _installSectionPopover(self):
        """Make the popover and hang it in the clear area (on first use)."""
        from .section_popover import SectionPopover
        cut = self._displayControl.cutTool()
        rail = getattr(self, '_viewportRail', None)
        view = self._ui.renderingView
        clearArea = getattr(self, '_clearArea', None)

        def clearRect():
            # The clear area, less the rail at its right edge.
            if clearArea is None:
                return None
            rect = clearArea.clearRect()
            if rail is not None:
                rect.setRight(rect.right() - rail.extent())
            return rect

        edges = getattr(self, '_viewportToolEdges', None)
        popover = SectionPopover(
            cut.panel(), view,
            anchor=getattr(self._renderingTool, '_sectionButton', None),
            clearRect=clearRect, keepOff=getattr(edges, 'bottomRect', None))
        self._sectionPopover = popover
        if edges is not None:
            edges.bottomChanged.connect(popover.place)
        # DP-7078. Clear took every plane down and left the panel standing
        # over the view; only its cross put it away. Clear now folds it too
        # (the toolbar's second press still folds it and keeps the planes).
        cut.panel().cleared.connect(self.closeSectionPanel)
        if clearArea is not None:
            changed = getattr(clearArea, 'changed', None)
            if changed is not None:
                changed.connect(lambda *_a: popover.place())
            from foammesh.view.main_window import clear_area as ca
            clearArea.add_float(popover, ca.FLOAT_RANK_POPOVER)
        return popover

    def _syncSectionButton(self):
        """The top bar's Section reads on while a plane cuts the model."""
        tool = self._displayControl.cutTool()
        self._renderingTool.setInspectionActive(
            'section', tool.isSectionActive())
        MainWindow._showSectionLegend(self)                     # DP-9577
        MainWindow._showCutCells(self, tool)                    # DP-9290
        MainWindow._sectionInViewNotChosen(self, tool.isSectionActive())
        MainWindow._syncViewModeBox(self)                       # DP-8745

    def _showCutCells(self, tool) -> None:
        """DP-9290. *Cut cells* asked for in the Boundary mesh view, which
        hides the volume: only the ring where the patches meet the plane was
        drawn. The cells are shown in the Slice view."""
        if (getattr(self, '_viewMode', '') != view_modes.BOUNDARY
                or getattr(self, '_enteringViewMode', False)
                or not tool.isSectionActive()
                or tool.panel().mode() is not SectionMode.CUT_CELLS
                or not self.viewScene().volume):
            return
        self.applyViewMode(view_modes.SLICE)

    def sectionPopover(self):
        """Plan 45 L. The popover under the top bar's Section button, made
        on the first call (Plan 45 start-up)."""
        popover = getattr(self, '_sectionPopover', None)
        if popover is None and hasattr(self, '_displayControl'):
            popover = self._installSectionPopover()
        return popover

    def openSectionPanel(self, tab: str = 'cut') -> bool:
        """Plan 45 L. Open the section panel under the top bar's Section
        button on its *Cut plane* (``'cut'``) or *Section* (``'section'``)
        tab. The entry point every other way into slicing uses (the rail's
        former Cut plane and Section tools, View mode > Slice). False when
        there is no popover to open."""
        popover = self.sectionPopover()
        if popover is None:
            return False
        popover.open('section' if tab == 'section' else 'cut')
        return True

    def closeSectionPanel(self) -> None:
        """Fold the section panel away; the planes stay."""
        popover = getattr(self, '_sectionPopover', None)
        if popover is not None:
            popover.dismiss()

    def _connectViewportControls(self):
        tool = self._renderingTool
        tool.sectionRequested.connect(self._quickSection)
        # Plan 43 LY15. The camera button, Ctrl+Shift+P and View > Camera >
        # Save view as... are one popover; `captureViewport` stays as the
        # no-dialog writer the tests and sequences call.
        tool.captureRequested.connect(self.showSnapshot)
        tool.galleryRequested.connect(self._showCaptureGallery)
        tool.isolateRequested.connect(self._isolateSelection)
        tool.zoomSelectionRequested.connect(self._zoomToSelection)
        tool.fitSelectionOrAllRequested.connect(self._fitSelectionOrAll)
        tool.showAllRequested.connect(self._showEveryPart)
        tool.poorCellsRequested.connect(self._highlightPoorCells)
        tool.failedCellsRequested.connect(self._showFailedCellsFromViewport)
        tool.fidelityRequested.connect(self.toggleGeometryFidelity)
        tool.featuresRequested.connect(self.toggleFeatureCapture)
        tool.viewModeRequested.connect(self.applyViewMode)
        tool.layerCoverageRequested.connect(self.showLayerCoverage)
        tool.colourMeshRequested.connect(self.colourMeshBy)

        self._displayControl.meshQualityInfo().statusMessage.connect(
            lambda text: self.statusBar().showMessage(text, 8000))
        self._viewportOverlay.previewActionRequested.connect(
            self._previewActionRequested)

        # F-44. Not `setChip` directly: what the chip counts is a question
        # about the mesh, and only the window can see both the mesh and the
        # scene.
        self._displayControl.visibilityChanged.connect(
            lambda *_args: self._refreshOverlayChip())
        self._displayControl.visibilityChanged.connect(
            lambda *_args: self._refreshOverlayParts())
        self._viewportOverlay.visibilityToggled.connect(
            self._setPartVisible)
        self._viewportOverlay.soloRequested.connect(
            lambda key: self._displayControl.isolate([key]))
        # UXB5. The toolbar's model tools follow whether the viewport holds
        # anything: the overlay says so, the tool gates its controls.
        self._viewportOverlay.sceneEmptyChanged.connect(
            self._renderingTool.setSceneEmpty)
        self._renderingTool.setSceneEmpty(self._viewportOverlay.isSceneEmpty())
        # DP-8105. And for the model of the Gmsh session, which is no part.
        drawn = getattr(self._ui.renderingView, 'gmshModelDrawn', None)
        if hasattr(drawn, 'connect'):
            drawn.connect(self._viewportOverlay.setModelDrawn)
            drawn.connect(self._gmshModelDrawn)                # DP-8344
        views = getattr(self._ui.renderingView, 'gmshResultsChanged', None)
        if hasattr(views, 'connect'):
            views.connect(self._gmshViewsChanged)              # DP-8742
        scales = getattr(self._ui.renderingView, 'legendsChanged', None)
        if hasattr(scales, 'connect'):
            scales.connect(self._scalesChanged)                # DP-8677
        self._builtModelChanged.connect(
            self._showBuiltModelChanged, Qt.ConnectionType.QueuedConnection)
        self._viewportOverlay.regionFilterChanged.connect(
            self._applyRegionFilter)
        # DP-712. A row click selects the part; Fit and Isolate follow.
        self._viewportOverlay.partSelectionRequested.connect(
            lambda key, additive: self._displayControl.selectParts(
                [key], additive))
        self._displayControl.selectedActorsChanged.connect(
            lambda *_args: self._viewportOverlay.setSelectedParts(
                self._displayControl.selectedActorIds()))
        self._displayControl.visibilityChanged.connect(
            lambda *_args: self._syncRegionPicker())
        # DP-9260. And the View mode box: with every part hidden it names
        # nothing, and it has to name the view again when one comes back.
        self._displayControl.visibilityChanged.connect(
            lambda *_args: self._syncViewModeBox())

        tool.explodeChanged.connect(self._setExplode)
        tool.orbitRequested.connect(self._recordOrbit)
        tool.sweepRequested.connect(self._recordSectionSweep)
        tool.saveViewRequested.connect(self._saveNamedView)
        tool.saveNamedViewRequested.connect(self.saveNamedView)
        tool.namedViewRequested.connect(self._recallNamedView)
        tool.deleteViewRequested.connect(self._forgetNamedView)
        self._viewportOverlay.explodeChanged.connect(self._setExplode)
        # One binding instead of a call at every site that happens to change
        # the scene; a site that forgets is a stale overlay.
        self._displayControl.partsChanged.connect(self.rebuildOverlayParts)

        # Rule 2: the picture answers "what is this" without a trip to a panel.
        self._ui.renderingView.actorHovered.connect(self._hoveredActorChanged)
        # Rule 3: nothing drops detail without saying so.
        self._ui.renderingView.detailReduced.connect(self._detailReduced)
        # Plan 35 CR8: nor draws differently, nor stops drawing, silently.
        view = self._ui.renderingView
        for name, slot in (('hoverReadout', self._hoverCardChanged),
                           ('renderNote', self._viewportRenderNote),
                           ('viewportReset', self._viewportReset)):
            signal = getattr(view, name, None)
            if signal is not None and hasattr(signal, 'connect'):
                signal.connect(slot)

    # -- WP5.2 / WP7.5 / WP8.3 --------------------------------------------- #

    def _installViewportEffectActions(self):
        """The Render quality presets, and WP6's reduce-detail preference.

        render0925 DP-726. Cavity shading and FXAA used to be two loose check
        boxes, defaulting off because their cost had not been measured. It
        has now (plans/evidence/viewport-audit-20260925/render-after), and
        FXAA over the viewport's 8x multisampling turned out to draw a black
        frame -- so they became one exclusive choice that cannot ask for
        that, each option saying what it costs. Balanced is the default.
        """
        from PySide6.QtGui import QActionGroup
        from foammesh.rendering import render_style

        view = self._ui.renderingView
        self._effectActions = {}
        menu = self._ui.menuView.addMenu(self.tr('Render &quality'))
        menu.setObjectName('menuRenderQuality')
        self._renderQualityMenu = menu
        group = QActionGroup(menu)
        group.setExclusive(True)
        self._renderQualityActions = {}
        for name in render_style.PRESETS:
            label, tip = render_style.LABELS[name]
            action = menu.addAction(self.tr(label))
            action.setCheckable(True)
            action.setToolTip(self.tr(tip))
            action.setStatusTip(self.tr(tip))
            action.setData(name)
            group.addAction(action)
            self._renderQualityActions[name] = action
        menu.setToolTipsVisible(True)
        settings = getattr(app, '_settings', None)
        saved = render_style.DEFAULT_PRESET
        if settings is not None and hasattr(settings, 'getRenderQuality'):
            saved = settings.getRenderQuality()
        self._renderQualityActions[saved].setChecked(True)
        view.setRenderQuality(saved)
        group.triggered.connect(self._renderQualityChosen)
        # Plan 35 CR8: in graphics safe mode the preset is not the user's;
        # the saved choice stays and applies at the next normal start.
        isSafeMode = getattr(view, 'isSafeMode', None)
        if callable(isSafeMode) and isSafeMode() is True:
            menu.setTitle(self.tr('Render &quality (safe mode)'))
            menu.setEnabled(False)
            menu.menuAction().setStatusTip(self.tr(
                'Graphics safe mode draws with the simplest settings; your '
                'choice applies again at the next normal start.'))

        entries = (
            (self.tr('Re&duce detail while moving'),
             self.tr('Keeps large meshes responsive during a drag, and says '
                     'so on screen while it does.'),
             view.setInteractiveDecimation),
        )
        for label, tip, setter in entries:
            action = self._ui.menuView.addAction(label)
            action.setCheckable(True)
            action.setChecked(False)
            action.setToolTip(tip)
            action.setStatusTip(tip)
            action.toggled.connect(
                lambda checked, apply=setter, item=action:
                self._applyViewportEffect(apply, item, checked))
            self._effectActions[label] = action

    def _buildColourScaleMenu(self, app):
        """Plan 43 LY12. The colour standard redraws the picture.

        The controls are View > Colour scale (the View menu's group, bound to
        the standard in ``view_menu.bind_colour``) and Preferences >
        Appearance > Colour scale. A change lasts for the session until
        *Make this my standard*.
        """
        from foammesh.support import colour_standard

        settings = getattr(app, '_settings', None)
        if settings is not None and not hasattr(settings, 'getColourStandard'):
            settings = None
        self._colourStandardFollower = self._colourStandardChanged
        colour_standard.subscribe(self._colourStandardFollower)
        ties_of(self).hold(functools.partial(
            colour_standard.unsubscribe, self._colourStandardFollower))
        self._colourStandardChanged(colour_standard.current(settings))

    def _colourStandardChanged(self, _standard=None):
        """The legends show or hide, and the picture redraws, at once."""
        view = self._ui.renderingView
        apply = getattr(view, 'applyColourStandard', None)
        if callable(apply):
            apply()

    def _renderQualityChosen(self, action):
        name = action.data()
        self._applyViewportEffect(
            lambda _checked: self._ui.renderingView.setRenderQuality(name),
            action, True)
        settings = getattr(app, '_settings', None)
        if settings is not None and hasattr(settings, 'updateRenderQuality'):
            settings.updateRenderQuality(name)

    def _applyViewportEffect(self, setter, action, checked):
        """Apply an effect, and untick it if this VTK build cannot do it.

        A checked box over a renderer that ignored the request is the same
        silent lie as any other control that does nothing when pressed.
        """
        accepted = setter(checked)
        if accepted is False:
            action.setChecked(False)
            action.setEnabled(False)
            action.setToolTip(
                self.tr('This VTK build does not provide it'))
            self.statusBar().showMessage(
                self.tr('{0} is not available in this VTK build.').format(
                    action.text()), 6000)

    def _viewportRenderNote(self, text: str):
        if text:
            self.statusBar().showMessage(text, 10000)

    def _viewportReset(self, reason: str):
        self.statusBar().showMessage(self.tr(
            'The viewport stopped drawing ({0}). Use Recreate viewport to '
            'draw it again.').format(reason), 15000)

    def _detailReduced(self, reduced: bool):
        if reduced:
            self.statusBar().showMessage(
                self.tr('Showing reduced detail while the view moves.'), 4000)

    def _isolateSelection(self):
        """DP-353. Isolate says why it did nothing, like its neighbour does.

        `DisplayControl.isolate()` answers False when the selection is empty,
        and this was wired as `lambda: self._displayControl.isolate()`, which
        threw the answer away: the button was enabled, the press was accepted
        and the window neither changed nor spoke. MEASURED by
        `verify_plan31_v_cp09.py` V15.2 on a meshed tee -- `isolate` enabled,
        `scene_changed: false`, `status_message: ""`.

        `Zoom to selection`, two buttons along, has always answered the same
        condition with a sentence. CP-09 item 2 asks that every enabled action
        have an observable effect; saying "there is nothing selected" is one.
        """
        if not self._displayControl.isolate():
            self.statusBar().showMessage(
                self.tr('Select a part first, then show only it.'), 5000)

    def _showEveryPart(self):
        """DP-353. And the way back says what it did.

        Pressing `Show all` when nothing is hidden is a legitimate press with
        no picture to change, which is exactly the case that used to leave the
        window silent. It now confirms the state it put the scene in, which is
        also the answer to "did that press land?".
        """
        control = self._displayControl
        mode = getattr(self, '_viewMode', '')
        plan = (view_modes.plan(mode, self.viewScene())
                if mode in view_modes.MODE_IDS
                else MainWindow._viewNotChosen(self))
        if plan is None or not plan.is_available() or not plan.hidden:
            hidden = control.hiddenActorCount()
            control.showAll()
            # DP-2744: one part "was" hidden.
            self.statusBar().showMessage(
                self.tr('Showing every part again (1 was hidden).')
                if hidden == 1 else
                self.tr('Showing every part again ({0} were hidden).').format(
                    hidden) if hidden else
                self.tr('Every part is already shown.'), 5000)
            return
        # DP-705 (viewport audit 0925 F12). In Boundary mode Show all also
        # brought the geometry back, so the picture mixed two views. Within a
        # mode it now means every part *of that mode*; the rest stay hidden.
        hidden = sum(1 for info in control.actorInfosFor(plan.visible)
                     if not info.isVisible())
        control.setVisibilities({**{key: False for key in plan.hidden},
                                 **{key: True for key in plan.visible}})
        label = self.tr(view_modes.mode(plan.mode).label)
        self.statusBar().showMessage(
            self.tr('{0}: showing every part again (1 was hidden).').format(
                label) if hidden == 1 else
            self.tr('{0}: showing every part again ({1} were hidden).').format(
                label, hidden) if hidden else
            self.tr('{0}: every part is already shown.').format(label), 5000)

    def _zoomToSelection(self):
        """WP5.3. Fit the camera to the selected parts rather than the scene.

        On a mesh large enough that dragging to find one patch is hopeless,
        this is the only practical way to get to it -- which is exactly the
        size of mesh where it was never wired to anything.
        """
        control = self._displayControl
        props = [prop
                 for info in control.actorInfosFor(control.selectedActorIds())
                 for prop in info.renderProps()]
        if not props:
            self.statusBar().showMessage(
                self.tr('Select a part first, then fit the view to it.'), 5000)
            return
        if not self._ui.renderingView.zoomToProps(props):
            self.statusBar().showMessage(
                self.tr('The selected parts have no extent to fit to.'), 5000)
            return
        self._renderingTool.updateHistoryButtons()

    def _fitSelectionOrAll(self):
        """DP-697. `F`: frame the selection, or the whole model without one."""
        control = self._displayControl
        if control.selectedActorIds():
            self._zoomToSelection()
            return
        self._renderingTool._fitCamera()
        self.statusBar().showMessage(
            self.tr('Nothing is selected, so the whole model is framed.'), 5000)

    def _setExplode(self, factor: float):
        if self._meshManager is not None:
            self._meshManager.setExplode(factor)
        if self._geometryManager is not None:
            self._geometryManager.setExplode(factor)
        MainWindow._keepPartsInView(self, factor)

    def _keepPartsInView(self, factor: float) -> None:
        """DP-9206. Parts the slider pushed out of the picture are brought
        back by a fit that Back undoes."""
        view = getattr(getattr(self, '_ui', None), 'renderingView', None)
        visible = getattr(view, '_visibleBounds', None)
        if not factor or visible is None:
            return
        bounds = visible()
        if bounds and bounds[0] <= bounds[1] and not view._boundsInView(bounds):
            view.fitCameraFromUser()

    def refreshNamedViews(self):
        root = self._captureManager.caseRoot()
        names = load_views(root).keys() if root is not None else ()
        self._renderingTool.setNamedViews(names)

    def _saveNamedView(self):
        root = self._captureManager.caseRoot()
        if root is None:
            self.statusBar().showMessage(
                self.tr('Open a case before saving a view.'), 5000)
            return
        # Plan 50 IP19: no nested event loop.
        dialogs.getText(
            self, self.tr('Save current view'), self.tr('Name this view'),
            then=lambda name, accepted: accepted and name.strip()
            and self.saveNamedView(name))

    def saveNamedView(self, name: str) -> bool:
        """DP-2765. Save the view on screen as ``name``: what *Save current
        view…* does once its dialog is answered."""
        root = self._captureManager.caseRoot()
        if root is None:
            self.statusBar().showMessage(
                self.tr('Open a case before saving a view.'), 5000)
            return False
        if not str(name or '').strip():
            self.statusBar().showMessage(
                self.tr('A saved view needs a name.'), 5000)
            return False
        try:
            save_view(root, name, self._ui.renderingView.cameraState())
        except (OSError, ViewStateError) as error:
            self.statusBar().showMessage(str(error), 8000)
            return False
        self.refreshNamedViews()
        self.statusBar().showMessage(
            self.tr('Saved the view "{0}".').format(name.strip()), 5000)
        return True

    def _recallNamedView(self, name: str):
        root = self._captureManager.caseRoot()
        camera = load_views(root).get(name) if root is not None else None
        if not camera:
            self.statusBar().showMessage(
                self.tr('That view is no longer saved.'), 5000)
            self.refreshNamedViews()
            return
        self._ui.renderingView.rememberView()
        self._ui.renderingView.restoreCameraState(camera)
        self._renderingTool.updateHistoryButtons()

    def _forgetNamedView(self, name: str):
        root = self._captureManager.caseRoot()
        if root is not None:
            delete_view(root, name)
        self.refreshNamedViews()

    def _recordOrbit(self):
        spawn(self._recordSequence(self.tr('Orbit'),
                                   self._captureManager.renderOrbit()),
              what='Recording the orbit')

    async def _recordSequence(self, label: str, recording):
        self._reportSequence(label, await recording)

    def _recordSectionSweep(self):
        tool = self._displayControl.cutTool()
        if not tool.panel().enabledPlanes():
            self.statusBar().showMessage(
                self.tr('Raise a section plane before sweeping it.'), 6000)
            return
        spawn(self._recordSequence(
            self.tr('Section sweep'),
            self._captureManager.renderSectionSweep(tool)),
            what='Recording the section sweep')

    def _reportSequence(self, label: str, frames):
        """Say where the frames went, and why there is no video if there isn't.

        Announced after the frames exist rather than before, so a machine with
        no encoder still gets its deliverable instead of an error at the end of
        a long render. ``None`` is a recording that was cancelled.
        """
        if frames is None:
            self.statusBar().showMessage(
                self.tr('The recording was cancelled.'), 6000)
            return
        if not frames:
            self.statusBar().showMessage(
                self.tr('{0}: no frames were written.').format(label), 6000)
            return
        available, detail = self._captureManager.encoderAvailable()
        message = self.tr('{0}: {1} frames in the Captures tab.').format(
            label, len(frames))
        if not available:
            message = f'{message}  {detail}'
        self.statusBar().showMessage(message, 12000)
        self.showCaptures()

    def _meshOutdatesTheRefusal(self, **_payload):
        self._stepManager.dropKeptFailure()

    def _hoverCardChanged(self, *_card):
        self._hoveredActorChanged(self._ui.renderingView.hoveredName())

    def _hoveredActorChanged(self, actorId: str):
        """Name the part under the cursor, with its size when it has one."""
        item = self._displayControl._items.get(actorId)
        # DP-7644. The card says it already; the tip lay over its first lines.
        if item is None or self._ui.renderingView.hoverReadoutText():
            self._ui.renderingView.setToolTip('')
            return
        info = item.actorInfo()
        dataSet = info.dataSet()
        cells = dataSet.GetNumberOfCells() if dataSet is not None else 0
        mesh = self._meshManager
        ofCells = (mesh is not None and actorId in mesh.actorIds()
                   and actorId not in mesh.patchIds())
        text = (self.tr('{0} — {1:,} cells') if ofCells
                else self.tr('{0} — {1:,} faces'))
        self._ui.renderingView.setToolTip(
            text.format(info.name(), cells) if cells else info.name())

    # -- CP-09 item 5: what the viewport is for, right now ----------------- #

    def viewScene(self) -> view_modes.Scene:
        """The entities a view mode can be built from, in the mesh's own terms.

        Read off what the two managers already publish -- the geometry's
        actors, the mesh's patches, zones and internal volume -- so a mode
        cannot drift from what is actually in the scene.
        """
        geometry = ()
        manager = getattr(self, '_geometryManager', None)
        if manager is not None:
            geometry = tuple(manager.actorIds())
        built = getattr(self, '_builtInView', False)
        mesh = getattr(self, '_meshManager', None)
        if mesh is None or mesh.isEmpty():
            return view_modes.Scene(geometry=geometry, built=built)
        patches = tuple(mesh.patchIds())
        zones = tuple(mesh.zoneIds())
        named = set(patches) | set(zones)
        volume = tuple(key for key in mesh.actorIds() if key not in named)
        notice = mesh.previewNotice() if callable(
            getattr(mesh, 'previewNotice', None)) else None
        deferred = bool(not volume and isinstance(notice, dict)
                        and 'load_volume' in (notice.get('actions') or ()))
        return view_modes.Scene(geometry=geometry, patches=patches,
                                volume=volume, zones=zones,
                                volume_deferred=deferred, built=built,
                                base_grid=bool(getattr(mesh, 'isBaseGrid',
                                                       lambda: False)()))

    def applyViewMode(self, modeId: str) -> bool:
        """Enter a view mode, or say in words why this case has no such view.

        A mode that cannot be shown leaves the picture alone: blanking the
        viewport to honour a request is worse than not honouring it, because
        the user then has to work out whether the mesh or the button is
        broken.
        """
        deviation = getattr(self._renderingTool, 'DEVIATION_MODE', 'deviation')
        if modeId == deviation:
            # DP-9612. Without a mesh it measured nothing and said so of
            # "this mesh"; the reason is the one of the other views.
            if callable(getattr(self, 'viewScene', None)):
                scene = self.viewScene()
                if not scene.mesh_parts():
                    self.statusBar().showMessage(self.tr(view_modes.plan(
                        view_modes.BOUNDARY, scene).unavailable), 10000)
                    self._syncViewModeBox()
                    return False
            # DP-2746. The box's Deviation entry is the fidelity toggle.
            if not (getattr(self, '_fidelityPainted', False)
                    or self.isLiveDeviationPending()):
                self.toggleGeometryFidelity()
            self._syncViewModeBox()
            return bool(getattr(self, '_fidelityPainted', False)
                        or self.isLiveDeviationPending())
        scene = self.viewScene()
        if modeId == view_modes.GEOMETRY:
            page = MainWindow._ofTheGeometryStep(self)
            has = getattr(page, '_hasBuiltModel', None)
            drawn = getattr(app.selectionService.pick_source, 'isDrawn', None)
            scene = replace(scene, built=bool(
                callable(has) and has()
                or callable(drawn) and drawn() is True))         # DP-8589
        plan = view_modes.plan(modeId, scene)
        if not plan.is_available():
            self.statusBar().showMessage(self.tr(plan.unavailable), 10000)
            self._syncViewModeBox()     # a deviation on screen stays there
            return False
        if self.isLiveDeviationPending():
            self._cancelLiveDeviation()
        if getattr(self, '_fidelityPainted', False):
            # Modes are exclusive: leaving Deviation takes its colouring off,
            # so the box and the legend's tab name the same view.
            self.toggleGeometryFidelity()
        entering, self._enteringViewMode = (
            getattr(self, '_enteringViewMode', False), True)
        try:
            return MainWindow._enterViewMode(
                self, plan, scene,
                page if modeId == view_modes.GEOMETRY else None)
        finally:
            self._enteringViewMode = entering

    def _enterViewMode(self, plan, scene, page) -> bool:
        """Put *plan* on the screen, and take off what it does not show."""
        self._meshViewOwed = ''
        remember = getattr(getattr(self, '_meshManager', None),
                           'rememberHidden', None)
        if callable(remember):
            remember()                                          # DP-8786
        self._displayControl.applyViewPlan(plan)
        self._setSectionEnabled(plan.section)
        getter = getattr(self._displayControl, 'meshQualityInfo', None)
        info = getter() if callable(getter) else None
        if plan.quality:
            # Poor cells is a toggle: entering Quality while its colouring is
            # already on must not take it off.
            if info is None or not info.isHighlighting():
                self._colourWholeMesh()
            self._qualityByMode = True
        elif (getattr(self, '_qualityByMode', False)
              or plan.mode != view_modes.SLICE
              and info is not None and info.isHighlighting()):
            # Plan 45 V6. Leaving Quality takes its colouring off: the cell
            # filter, the legend's Quality page and the worst-cell tags
            # stayed on screen over the Boundary mesh.
            # Unconditionally: a measurement still running for it is
            # abandoned too, so it cannot paint after the mode is left.
            self._qualityByMode = False
            if info is not None:
                info.clearHighlight()
            self._renderingTool.setInspectionActive('poorCells', False)
        # DP-8690. Nor does a colouring of parts the mode hides stay, with
        # its legend, over a picture that does not show it.
        if (plan.mode != view_modes.BOUNDARY
                and getattr(self, '_layersGrownLegend', None) is not None):
            self._dropLayersGrown()
        if (plan.mode != view_modes.VOLUME
                and getattr(self, '_volumeLegend', None) is not None):
            self._dropVolumeColour()
            self._renderingTool.setColourMeshChoice(layers_grown.SOLID)
        self._viewMode = plan.mode
        self._viewEnded = False
        self._builtInView = scene.built and plan.mode == view_modes.GEOMETRY
        MainWindow._placeGmshModel(self, plan.mode == view_modes.GEOMETRY)
        if self._builtInView:
            page.drawBuiltModel(shown=True)     # not read yet in this session
        MainWindow._aimSurfaceOpacity(self, plan.mode)          # DP-7077
        lines = getattr(self, '_featureLines', None)
        if lines is not None:
            lines.follow()                                      # DP-9574
        # Plan 45 V5. The Parts count follows the mode: what the mode hides
        # is not a part the user hid.
        if (getattr(self, '_viewportOverlay', None) is not None
                and hasattr(self._displayControl, '_items')):
            self._refreshOverlayChip()
        self._syncInspectorOnModel()
        controller = getattr(self, '_legendController', None)
        if controller is not None:
            controller.viewModeEntered(plan.mode)
        self._renderingTool.showViewMode(plan.mode)
        MainWindow._refreshWorstValues(self)    # the caption names the view
        self.statusBar().showMessage(
            self.tr('{0}: showing {1}.').format(
                self.tr(view_modes.mode(plan.mode).label), plan.summary), 8000)
        return True

    def _qualityColouringChanged(self, on: bool) -> None:
        """DP-8690. The quality colouring came on or went.

        It is drawn on the cells of the volume, which every view but Slice
        and Quality hides or draws in front of them: turned on there (by the
        toolbar, the legend's metric or a connected program), it brings the
        Quality view."""
        if on:
            MainWindow._dropGmshViews(self)
        if (on and not getattr(self, '_enteringViewMode', False)
                and getattr(self, '_viewMode', '') not in (
                    view_modes.QUALITY, view_modes.SLICE)):
            self.applyViewMode(view_modes.QUALITY)
        self._legendController.refresh()
        MainWindow._showSectionLegend(self)

    def leaveQualityView(self) -> None:
        """DP-8690. The colouring was taken off by hand: a Quality view of
        plain cells is left for the boundary mesh."""
        if (getattr(self, '_viewMode', '') == view_modes.QUALITY
                and not self._displayControl.meshQualityInfo()
                .isHighlighting()):
            (self.applyViewMode(view_modes.BOUNDARY)
             or self.applyViewMode(view_modes.VOLUME))

    #: DP-8511. Geometry view shows the model made with Build solid.
    _builtInView = False
    #: DP-8745. The mesh drawn last ended a view, which had parts hidden.
    _viewEnded = False

    def _placeGmshModel(self, inView: bool = False, *,
                        refresh: bool = True) -> None:
        """DP-8511. The model of the Gmsh session, its labels and its picks
        are drawn where an imported body would be: not over a mesh, which has
        taken the place of the bodies, unless a view mode shows them
        (*inView*). It stayed over its mesh until the case was opened again.
        """
        covers = getattr(getattr(self, '_meshManager', None),
                         'coversGeometry', None)
        host = getattr(getattr(self, '_ui', None), 'renderingView', None)
        if host is None:
            return
        host.gmshModelAside = bool(
            callable(covers) and covers()) and not inView
        held = getattr(host, 'gmshModelView', None)
        model = held() if callable(held) else None
        if hasattr(model, 'setAside'):
            model.setAside(host.gmshModelAside, refresh)
            control = getattr(self, '_displayControl', None)
            if hasattr(control, 'sceneChanged'):
                control.sceneChanged()           # DP-8594
        leave = getattr(getattr(self, '_geometryManager', None),
                        'leaveReplacedOut', None)
        if inView and callable(leave):
            leave()

    def _meshOnScreenChanged(self, said: str) -> None:
        """A mesh was drawn, which hides the bodies, or was taken away. The
        mesh is not all in the scene yet: its own drawing shows the change."""
        self._builtInView = False
        self._meshJustDrawn = bool(said)                         # DP-9083
        mode = getattr(self, '_viewMode', '')
        MainWindow._dropGmshViews(self)          # DP-8676. Of the last mesh.
        if said:
            click_turn.mesh_drawn(getattr(getattr(self, '_ui', None),
                                          'renderingView', None))
        if not said:
            MainWindow._dropMeshColouring(self)
            if (getattr(self, '_featureActors', None)
                    or getattr(self, '_featureJob', None)):
                MainWindow._dropFeatureActors(self)              # DP-8777
        elif mode and (mode in (view_modes.GEOMETRY, view_modes.QUALITY)
                       or not view_modes.plan(
                           mode, MainWindow.viewScene(self)).is_available()):
            # DP-8745. The mesh took the place of the bodies or of the
            # coloured cells, or has no volume (not loaded, or none): that
            # view is over, and the box went on naming it.
            self._viewMode = ''
            self._viewEnded = True
            self._qualityByMode = False
            MainWindow._refreshWorstValues(self)
        tell = getattr(getattr(self, '_displayControl', None),
                       'meshChanged', None)
        if tell is not None:
            tell.emit(bool(said))                # DP-8750
        MainWindow._placeGmshModel(self, refresh=not said)
        MainWindow._syncViewModeBox(self)

    def _dropGmshViews(self) -> None:
        """The views of Gmsh leave the picture; their list stays."""
        host = getattr(getattr(self, '_ui', None), 'renderingView', None)
        if host is not None:
            from foammesh.rendering.gmsh_plugin_view import clear_in
            clear_in(host)

    def _scalesChanged(self, key: str) -> None:
        """DP-8677. The caption names what colours the model: the size field,
        the layers grown, the volume's or the elements' colours too. The
        quality, the deviation and a view of Gmsh tell it themselves."""
        if (key in ('quality', 'deviation') or key.startswith('gmshView')
                or getattr(self, '_fidelityPainted', False)
                or self._displayControl.meshQualityInfo().isHighlighting()):
            return
        MainWindow._refreshWorstValues(self)

    def _gmshViewsChanged(self, on: bool) -> None:
        """DP-8675. The model has one colouring at a time: a view of Gmsh
        lies on the mesh, so the one under it goes, with its scale."""
        if on:
            manager = self._meshManager
            if getattr(self, '_fidelityPainted', False):
                self.toggleGeometryFidelity()
                self._syncViewModeBox()
            info = self._displayControl.meshQualityInfo()
            if info.isHighlighting():
                info.clearHighlight()
                self._renderingTool.setInspectionActive('poorCells', False)
                self.leaveQualityView()
            if manager is not None and (
                    getattr(self, '_layersGrownLegend', None) is not None
                    or getattr(self, '_volumeLegend', None) is not None):
                self.colourMeshBy(layers_grown.SOLID)
                self._renderingTool.setColourMeshChoice(layers_grown.SOLID)
        MainWindow._refreshWorstValues(self)

    def _dropMeshColouring(self) -> None:
        """DP-8590. The mesh left the view: what was painted on it goes too,
        with its legend, its histogram and its surface rows. They gave the
        figures of a deleted mesh until the next one was drawn."""
        manager = getattr(self, '_meshManager', None)
        if manager is None:
            return
        graded = self._fidelityPainted
        self._cancelLiveDeviation()
        manager.cancelDeviationSurfaces()
        if (manager.deviationReadout() is not None
                or manager.layersGrownReadout() is not None):
            manager.clearFidelityColouring()
        self._hideDeviationReadout()
        self._fidelityPainted = False
        self._hideLayersGrownLegend()
        self._dropVolumeColour()
        info = self._displayControl.meshQualityInfo()
        if info.isHighlighting() or info.isMeasuring():
            info.clearHighlight()
        tool = self._renderingTool
        tool.setColourMeshChoice(layers_grown.SOLID)
        for name in ('fidelity', 'poorCells'):
            tool.setInspectionActive(name, False)
        if graded:
            self._syncViewModeBox()

    #: DP-8838. The section modes that show what the plane goes through; the
    #: clips show the volume, less what is on one side.
    _SLICES = (SectionMode.SLICE, SectionMode.CUT_CELLS)
    _modeBeforeSlice = None

    def _setSectionEnabled(self, enabled: bool):
        """Raise or drop the section plane the Slice mode is made of.

        Plan 45 L (P5): Slice opens the same panel the top bar's Section
        does, on its Cut plane tab."""
        tool = self._displayControl.cutTool()
        panel = tool.panel()
        if enabled:
            if panel.mode() not in self._SLICES:
                # DP-8838. The view is what lies on the plane; a clip chosen
                # for the section comes back when the view is left.
                self._modeBeforeSlice = panel.mode()
                panel.setMode(SectionMode.SLICE)
            self._quickSection(toggle=False)
            return
        cutting = False
        for index, plane in enumerate(panel.planes()):
            if plane.enabled:
                panel._planeToggled(index, False)
                cutting = True
        if cutting:
            # DP-9039. Its panel goes with the plane the view made.
            MainWindow.closeSectionPanel(self)
        before, self._modeBeforeSlice = self._modeBeforeSlice, None
        if before is not None and panel.mode() is SectionMode.SLICE:
            panel.setMode(before)

    def highlightScope(self, names) -> view_modes.ScopeMatch:
        """Light up the entities a control is scoped to.

        CP-09 item 5's second half. A refinement or layer setting names
        patches; until now the only way to find out which parts of the picture
        it governed was to read the names and hunt for them in the tree.
        """
        mesh = getattr(self, '_meshManager', None)
        if mesh is None or mesh.isEmpty():
            return view_modes.ScopeMatch(missing=tuple(str(n) for n in names))
        match = view_modes.resolve_scope(
            names, patches=mesh.patchIds(), zones=mesh.zoneIds(),
            regions=mesh.regions())
        self._displayControl.setSelectedActors(list(match.found))
        if match.missing:
            self.statusBar().showMessage(
                self.tr('This setting names parts that are not in the '
                        'current mesh: {0}').format(', '.join(match.missing)),
                10000)
        return match

    def _quickSection(self, toggle: bool = True):
        """The top bar's Section button: a plane along the view, and the
        section panel under the button.

        VIEW-02 raised a plane along the current view normal in one click.
        Plan 45 L (P5, Q1 a): the click also opens the section panel docked
        under the button, so the controls of the plane just raised are where
        the hand already is. A second click (*toggle*) folds the panel away
        and leaves the planes cutting: the panel's *Clear* takes them down.
        A plane already cutting is not raised again.
        """
        tool = self._displayControl.cutTool()
        popover = getattr(self, '_sectionPopover', None)
        if toggle and popover is not None and popover.isOpen():
            popover.dismiss()
            self._renderingTool.setInspectionActive(
                'section', tool.isSectionActive())
            return
        if not tool.isSectionActive():
            if not tool.updateBounds():
                self._renderingTool.setInspectionActive('section', False)
                self.statusBar().showMessage(
                    self.tr('Nothing is loaded to cut yet.'), 5000)
                return
            panel = tool.panel()
            index = panel.activeIndex()
            tool._useViewNormal()
            # VI10 (F2a, F3a). The plane comes up the way the user left it:
            # not locked (a locked plane takes no drag, which read as a plane
            # that will not move; Lock stays a choice the user makes and
            # keeps), and with its handle shown unless they hid it.
            panel._planeToggled(index, True)
        self._renderingTool.setInspectionActive(
            'section', tool.isSectionActive())
        self._renderingTool.updateHistoryButtons()
        # The popover is made the first time it is wanted (Plan 45 start-up).
        make = getattr(self, 'sectionPopover', None)
        popover = make() if callable(make) else popover
        if popover is not None:
            # DP-9577. A choice in the panel that brings another view comes
            # through here too: the tab it was made on stays in front.
            tab = 'cut'
            if popover.isOpen():
                tab = tool.panel().currentTab()
            popover.open(tab)

    def _setPartVisible(self, key: str, visible: bool):
        item = self._displayControl._items.get(key)
        if item is None:
            return
        item.setActorVisible(visible)
        self._displayControl._visibilityChanged()

    def _refreshOverlayParts(self):
        """Keep the overlay a view of the actor state, never a second copy."""
        parts = []
        for key, item in _listedParts(self._displayControl._items):
            info = item.actorInfo()
            parts.append((key, info.name(), info.color(), info.isVisible()))
        shown = getattr(self, '_overlayPartsShown', None)
        if shown is not None and [part[0] for part in parts] \
                != [part[0] for part in shown[0]]:
            self.rebuildOverlayParts()                          # DP-9207
            return
        self._viewportOverlay.updateParts(
            [(key, color, visible) for key, _name, color, visible in parts])

    def rebuildOverlayParts(self):
        if getattr(self, '_overlayRebuildHeld', False):
            # DP-2717: `_clear` is removing every actor; it rebuilds once.
            self._overlayRebuildPending = True
            return
        parts = []
        groups = {}
        roles = {}
        groupPath = getattr(self._displayControl, '_groupPath', None)
        for key, item in _listedParts(self._displayControl._items):
            info = item.actorInfo()
            parts.append((key, info.name(), info.color(), info.isVisible()))
            # DP-712. The rows file under the tree's own headings.
            if groupPath is not None:
                groups[key] = ' / '.join(groupPath(info))
            # Plan 44 F1 (MF21). The row's small role text.
            roles[key] = part_role(info)
        # DP-2717. `setParts` builds a row of widgets per part (1.1-1.25 s
        # per call MEASURED on a loaded host), and a load announces the
        # scene more than once with nothing changed in between.
        shown = (tuple(parts), tuple(groups.items()),
                 tuple(roles.items()))
        if shown != getattr(self, '_overlayPartsShown', None):
            self._viewportOverlay.setParts(parts, groups, roles)
            self._overlayPartsShown = shown
        # DP-713. A reload drops the colouring with the actors it was on;
        # the legend and the button have to drop it too.
        if (getattr(self, '_fidelityPainted', False)
                and getattr(self, '_deviationLegend', None) is not None):
            readout = getattr(self._meshManager, 'deviationReadout', None)
            if readout is None or readout() is None:
                self._hideDeviationReadout()
                self._fidelityPainted = False
                self._renderingTool.setInspectionActive('fidelity', False)
                self._syncViewModeBox()
        # Plan 39 VI16. Nor does a reload keep the Layers grown colouring.
        if (getattr(self, '_layersGrownLegend', None) is not None
                and (self._meshManager is None
                     or self._meshManager.layersGrownReadout() is None)):
            self._hideLayersGrownLegend()
            self._renderingTool.setColourMeshChoice(layers_grown.SOLID)
        # Plan 39 VI16. Nor does a reload keep the volume's exterior colour.
        if (getattr(self, '_volumeLegend', None) is not None
                and (self._meshManager is None
                     or not self._meshManager.volumeColoured())):
            self._hideVolumeLegend()
            self._renderingTool.setColourMeshChoice(layers_grown.SOLID)
        # Plan 45 P11. Nor do feature lines drawn on a mesh no longer there.
        MainWindow._dropStaleFeatureActors(self)
        # DP-711. A new scene gets a fresh Region picker.
        refreshPicker = getattr(self, '_refreshRegionPicker', None)
        if refreshPicker is not None:
            refreshPicker()
        if getattr(self, '_meshJustDrawn', False):
            self._meshJustDrawn = False
            MainWindow._showViewNotChosen(self)                 # DP-9083
        self._refreshOverlayChip()
        MainWindow._syncViewModeBox(self)                       # DP-8745
        self._renderingTool.updateScaleReadout()
        self._refreshQualityActions()

    def _regionPickerScope(self):
        """``(regions, volume parts, picker rows)`` for the scene on screen."""
        manager = getattr(self, '_meshManager', None)
        if manager is None or manager.isEmpty():
            return {}, [], []
        regions = manager.regions()
        volumes = manager.volumePartIds()
        return regions, volumes, picker_entries(regions, volumes)

    def _refreshRegionPicker(self):
        """DP-711. A new scene gets a fresh picker: everything ticked."""
        filter_ = getattr(self, '_regionFilter', None)
        if filter_ is None:
            filter_ = self._regionFilter = RegionFilter()
        filter_.reset()
        _regions, _volumes, entries = self._regionPickerScope()
        self._viewportOverlay.setRegionEntries(entries)

    def _syncRegionPicker(self):
        """Show all brings every part back, so the picker ticks All again."""
        filter_ = getattr(self, '_regionFilter', None)
        if filter_ is None or not filter_.isFiltering():
            return
        if all(item.actorInfo().isVisible()
               for item in self._displayControl._items.values()):
            self._refreshRegionPicker()

    def _applyRegionFilter(self, checked):
        """DP-711 (viewport audit 0925 F1): show only the ticked regions."""
        regions, volumes, entries = self._regionPickerScope()
        if not entries:
            return
        filter_ = getattr(self, '_regionFilter', None)
        if filter_ is None:
            filter_ = self._regionFilter = RegionFilter()
        items = self._displayControl._items
        current = {key: item.actorInfo().isVisible()
                   for key, item in items.items()}
        self._displayControl.setVisibilities(
            filter_.apply(regions, volumes, entries, checked, current))

    def _countedParts(self):
        """Which parts the chip counts, and the noun for them (F-44).

        The rows list every prop, because every prop is something a user can
        hide. The *count* is a different question: "how many parts is this
        mesh", and the answer is its patches and its zones. A duct read "14
        parts" because the STL surfaces it was meshed from, the four patches,
        the internal volume and the zones are all props in one scene.
        """
        partIds = getattr(getattr(self, '_meshManager', None),
                          'meshPartIds', None)
        ids = list(partIds()) if partIds is not None else []
        if ids:
            # DP-9258. Seeded regions the picker offers are parts too: with
            # one unticked its patches are hidden and the other is drawn.
            seeded = getattr(self._meshManager, 'regionPartIds', None)
            regions = list(seeded()) if seeded is not None else []
            ids += regions if len(regions) > 1 else []
            return ids, self.tr('mesh parts')
        # DP-679. Not every row: a region seed marker is not a part.
        return countedPartIds(self._displayControl._items), self.tr('parts')

    def _modeHiddenParts(self) -> set:
        """Plan 45 V5. The parts the view mode on screen hides by itself.

        Quality draws the volume and hides the boundary patches; that is the
        mode drawing differently, not the user hiding parts, so those parts
        are not counted as hidden ("2 of 2 hidden" with nothing hidden)."""
        mode = getattr(self, '_viewMode', '')
        if mode not in view_modes.MODE_IDS:
            plan = MainWindow._viewNotChosen(self)
            return set(plan.hidden) if plan is not None else set()
        try:
            plan = view_modes.plan(mode, self.viewScene())
        except Exception:                                    # noqa: BLE001
            logger.debug('view mode plan unavailable', exc_info=True)
            return set()
        return set(plan.hidden) if plan.is_available() else set()

    def _refreshOverlayChip(self):
        keys, noun = self._countedParts()
        items = self._displayControl._items
        modeHidden = getattr(self, '_modeHiddenParts', None)
        byMode = modeHidden() if callable(modeHidden) else set()
        hidden = sum(1 for key in keys
                     if key not in byMode and not (
                         key in items and items[key].actorInfo().isVisible()))
        self._viewportOverlay.setChip(len(keys) - hidden, len(keys), noun,
                                      self._compositionText())

    def _compositionText(self) -> str:
        """What the mesh on screen is made of, by name (CP-09 item 6).

        A count answers "how many"; the question people actually bring to a
        finished mesh is "is my inlet there, and did the porous zone survive".
        ``MeshManager`` has grouped the scene by region, patch and zone since
        it was written and nothing has ever read the names back out.
        """
        manager = getattr(self, '_meshManager', None)
        if manager is None or manager.isEmpty():
            return ''
        try:
            return composition_text(sorted(manager.regions()),
                                    manager.patchIds(), manager.zoneIds())
        except Exception:                                    # noqa: BLE001
            logger.debug('mesh composition unavailable', exc_info=True)
            return ''

    def showRunResult(self, handle):
        """Name the run whose mesh the viewport is showing (F-37).

        Run id, how the run ended, and the cell count of *that* artifact --
        not of whatever the case root happens to hold.

        The same sentence goes to the run details view (F-09), which is what
        replaced the completion modal.

        GEO-05. A result is news about one case. Reading a stored result is
        asynchronous, so a handle read for the case that is closing can
        arrive after the next case is open, and this method used to draw
        whatever it was handed. MEASURED on the 16 September campaign: a new
        empty SU2 case carried `gmsh-ae088d48b38041e9 · accepted · 21,952
        cells · polyMesh`, a sentence about a case that was no longer open.
        So the handle is asked where it came from, and one that did not come
        from under the open case is not drawn at all.

        The handle carries its own case root, and falls back to the artifact
        it names, because a handle rebuilt from an older record may carry
        only the path of the file. A result with neither is let through: a
        result that cannot say where it came from is not evidence that it
        came from somewhere else.
        """
        home = str(getattr(getattr(app, 'project', None), 'path', '') or '')
        origin = str(getattr(handle, 'case_root', '')
                     or getattr(handle, 'artifact_path', '') or '')
        if handle is not None and home and origin:
            try:
                root = Path(home).resolve()
                came_from = Path(origin).resolve()
                mine = came_from == root or root in came_from.parents
            except (OSError, ValueError):
                mine = False
            if not mine:
                logger.debug('run result %s is not from the open case',
                             getattr(handle, 'run_id', ''))
                return
        description = handle.describe() if handle is not None else ''
        self._runMeshStage = ''
        self._offeredResult = None
        self._historicalResult = None
        self._viewportOverlay.setResult(description)
        MainWindow._sayMeshOutOfDate(self)
        MainWindow._caseMeshShown(self)                         # DP-8526
        self.showRunStatus(description)

    #: DP-8526. While the picture is of a mesh made step by step in the Gmsh
    #: session, which is not in the case yet: the line of the case's mesh it
    #: took the place of, else None.
    _lineUnderStep = None

    def stepMeshShown(self) -> None:
        """DP-8526. A step's own mesh was drawn. The mesh of the case, one
        made with earlier settings, went on being named above it, with its
        check in the strip and the Mesh quality tab."""
        if self._lineUnderStep is None:
            line, (shown, covered) = (str(self._viewportOverlay.resultText()
                                          or ''), self._outOfDateLine)
            if self._historicalResult is not None:
                line = self._historicalResult
            self._lineUnderStep = covered if shown and line == shown else line
        self._historicalResult = None
        self._outOfDateLine = ('', '')
        self._viewportOverlay.setResult('')
        self.clearMeshVerdict(gone=False)

    def _caseMeshShown(self) -> None:
        """DP-8526. The mesh of the case is on screen again, and its check
        counts for what is seen."""
        if self.__dict__.get('_lineUnderStep') is not None:
            self._lineUnderStep = None
            self.refreshMeshVerdictSoon()

    #: DP-8317. Whether the mesh of the case was made with other settings
    #: than the case has now, and the line above the view that says so with
    #: the one it covers.
    _meshOutOfDate = False
    _outOfDateLine = ('', '')

    def _sayMeshOutOfDate(self, moved_on: bool | None = None) -> None:
        """Name the mesh on screen out of date while it is."""
        if moved_on is not None:
            self._meshOutOfDate = bool(moved_on)
        overlay = getattr(self, '_viewportOverlay', None)
        read = getattr(overlay, 'resultText', None)
        if not callable(read) or self._historicalResult is not None:
            return
        line, (shown, covered) = str(read() or ''), self._outOfDateLine
        if shown and line == shown:
            if not self._meshOutOfDate:
                self._outOfDateLine = ('', '')
                overlay.setResult(covered)
        elif line and self._meshOutOfDate:
            said = self.tr('out of date, the settings changed since')
            parts = [part for part in line.split(' · ') if part != 'accepted']
            parts.insert(1, said)
            shown = ' · '.join(parts)
            self._outOfDateLine = (shown, line)
            overlay.setResult(shown)

    def nameStageResult(self, stage: str) -> None:
        """DP-7599. Name the stage that wrote the mesh now drawn.

        Only the line above the picture: the status strip keeps what the
        stage's own run said, but no longer offers an earlier result.
        DP-8383: a step that writes no mesh (checkMesh, the feature edges
        extracted before a castellation) leaves the line of the mesh there is.
        """
        from datetime import datetime, timezone

        from foammesh.core.mesh.mesh_stage import STEP_NAMES
        from foammesh.core.run_result import stage_result

        home = str(getattr(getattr(app, 'project', None), 'path', '') or '')
        if not home or stage not in (*STEP_NAMES, 'snappyHexMesh'):
            return
        self._offeredResult = None
        self._historicalResult = None
        made = stage_result(
            home, StepManager._resumeStageName(stage),
            finished_at=datetime.now(timezone.utc).isoformat())
        self._viewportOverlay.setResult(made.describe())
        MainWindow._nameDrawnMesh(self, made)                   # DP-8717
        MainWindow._sayMeshOutOfDate(self)                      # DP-8317
        MainWindow._caseMeshShown(self)                         # DP-8526

    def _nameDrawnMesh(self, handle) -> None:
        """DP-8717. The mesh on screen is *handle*'s, for the report of its
        quality and what is written beside a picture."""
        name = getattr(getattr(self, '_meshManager', None), 'nameResult',
                       None)
        if callable(name):
            name(handle)

    #: Plan 37 I2. The run line as it read before an unlock labelled the mesh
    #: historical, or None while no such label is up.
    _historicalResult = None

    def showHistoricalResult(self, stage: str, revision: int = 0) -> None:
        """Label the mesh on screen as the output an unlock kept (I2).

        After "Unlock and discard later results" the viewport still draws
        the mesh on disk, and that mesh is the previous result: none of the
        edits about to be made on the unlocked step are in it. Plan 37 I2
        forbids showing it as though they were, and a page notice is not
        where the mesh is. So the run line over the picture says so, until a
        run publishes (:meth:`clearHistoricalResult`) or the unlock is
        undone.
        """
        manager = getattr(self, '_meshManager', None)
        empty = getattr(manager, 'isEmpty', None)
        if callable(empty) and empty():
            return
        if self._historicalResult is None:
            self._historicalResult = self._viewportOverlay.resultText()
        label = self.tr('Previous mesh — edits to {0} not applied').format(
            stage)
        if revision:
            label = f'{label} · {self.tr("revision {0}").format(int(revision))}'
        self._viewportOverlay.setResult(label)

    def openLikelyStep(self, task_id: str) -> None:
        """Plan 43 LY9. Open the step a failed quality check pointed at."""
        from foammesh.view.main_window.meshing_method_branch import (
            TASK_TOKEN_PREFIX)
        setup = {'setup.geometry': Step.GEOMETRY,
                 'setup.preparation': Step.GEOMETRY_REPAIR}
        if task_id in setup:
            self._navigationView.openStep(setup[task_id])
        else:
            self._navigationView.requestBranch(TASK_TOKEN_PREFIX + task_id)

    def discardResultsOnScreen(self, *, comesBack: bool = False) -> None:
        """Plan 43 LY9. An unlock deleted the mesh and the quality results.

        The viewport, the cell count, the verdict strip and the Mesh quality
        tab show a mesh that is no longer in the case, so they are emptied
        with it (the same as a Base Grid reset, R87). Nothing is labelled
        "previous mesh": there is none. *comesBack*: a mesh is drawn next, in
        the view this one had.
        """
        self._historicalResult = None
        if not comesBack:
            self._meshOutOfDate = False     # DP-8591: nor is one out of date
        self._lineUnderStep = None                                  # DP-8526
        self._storedDraws = getattr(self, '_storedDraws', 0) + 1    # DP-7975
        manager = getattr(self, '_meshManager', None)
        # DP-7630. `unload` only takes the actors out of the scene, and what
        # asks for the mesh or its cells went on hearing of the deleted one.
        for method in ('unload', 'clear'):
            call = getattr(manager, method, None)
            if callable(call):
                call()
        page = MainWindow._ofTheGeometryStep(self)
        if page is not None:
            page.meshTakenAway()
        MainWindow.showGeometryAgain(self, comesBack=comesBack)
        self._viewportOverlay.setResult('')
        self.clearMeshVerdict()

    def showGeometryAgain(self, *, comesBack: bool = False) -> None:
        """The mesh is out of the picture: show what it was drawn over."""
        page = MainWindow._ofTheGeometryStep(self)
        # DP-7605. The mesh took the geometry off the screen when it was
        # drawn; with the mesh gone the viewport stayed empty until the
        # Geometry step was opened. Paused 3D drawing stays paused.
        reveal = getattr(getattr(self, '_geometryManager', None),
                         'reveal', None)
        control = getattr(self, '_displayControl', None)
        if callable(reveal) and (control is None or control.isEnabled()):
            reveal()
            # DP-8340. A model made with Build solid is not among them.
            draw = getattr(page, 'drawBuiltModel', None)
            if callable(draw):
                draw()
        MainWindow.leaveMeshView(self, comesBack=comesBack)

    #: DP-8031. The view of the mesh to go back to when it is drawn again.
    _meshViewOwed = ''

    def leaveMeshView(self, *, comesBack: bool = False) -> None:
        """DP-8031. The mesh left the picture: show the bodies again.

        A view of the mesh (Boundary mesh, Slice and the others) hides the
        bodies, and they stayed hidden with no mesh to look at: an empty
        picture until Geometry was chosen by hand. *comesBack*: the mesh is
        only put aside, and is drawn again in the same view.
        """
        mode = getattr(self, '_viewMode', '')
        ended, self._viewEnded = getattr(self, '_viewEnded', False), False
        if comesBack and not mode and not ended:
            return      # DP-8242. Not drawn again yet: its view is still owed
        self._meshViewOwed = ''
        if mode in ('', view_modes.GEOMETRY) and not ended:
            return
        manager = getattr(self, '_geometryManager', None)
        bodies = view_modes.Scene(geometry=tuple(
            manager.actorIds() if manager is not None else ())).parts()
        self._displayControl.applyViewPlan(
            view_modes.ViewPlan(view_modes.GEOMETRY, bodies, display_mode=''))
        MainWindow._placeGmshModel(self, True)
        if mode == view_modes.SLICE:
            self._setSectionEnabled(False)
        if getattr(self, '_qualityByMode', False):
            self._qualityByMode = False
            self._displayControl.meshQualityInfo().clearHighlight()
            self._renderingTool.setInspectionActive('poorCells', False)
        from foammesh.rendering import actor_info

        actor_info.setSurfaceTarget('model')
        self._viewMode = ''
        self._meshViewOwed = mode if comesBack else ''
        MainWindow._syncViewModeBox(self)
        self._refreshOverlayChip()

    def _forgetViewMode(self) -> None:
        """DP-8149. The view of the closing case is not the next one's: the
        View mode box went on naming Quality over a case without a mesh."""
        mode = getattr(self, '_viewMode', '')
        self._viewMode = self._meshViewOwed = ''
        self._viewEnded = False
        if mode == view_modes.SLICE:
            self._setSectionEnabled(False)
        if getattr(self, '_qualityByMode', False):
            self._qualityByMode = False
            self._displayControl.meshQualityInfo().clearHighlight()
            self._renderingTool.setInspectionActive('poorCells', False)
        if mode:
            from foammesh.rendering import actor_info

            actor_info.setSurfaceTarget('model')
        self._syncViewModeBox()

    def _takeUpMeshView(self) -> None:
        """The mesh that was put aside is drawn again, in the view it had."""
        mode = getattr(self, '_meshViewOwed', '')
        self._meshViewOwed = ''
        if mode and not self._meshManager.isEmpty():
            remember = getattr(self._meshManager, 'rememberHidden', None)
            hidden = (remember() or ()) if callable(remember) else ()
            if self.applyViewMode(mode) and hidden:
                # DP-8786. What was hidden by hand in it is hidden in it.
                self._displayControl.setVisibilities(
                    dict.fromkeys(hidden, False))

    def sessionMeshGone(self) -> None:
        """DP-8031. The Gmsh session holds no mesh any more: its picture
        makes room for the mesh of the case, or for the bodies."""
        manager = getattr(self, '_meshManager', None)
        if manager is None or manager.artifactId() != 'gmsh-session':
            return
        self.discardResultsOnScreen()
        self._trackMeshDraw(self._drawMeshBroughtBack())
        self.refreshMeshVerdictSoon()

    def _ofTheGeometryStep(self):
        steps = getattr(self, '_stepManager', None)
        return getattr(steps, '_pages', {}).get(Step.GEOMETRY)

    def restoreResultsOnScreen(self) -> None:
        """Plan 43 LY9. Undo put the mesh and the quality results back: draw
        them again, and show the stored verdict."""
        if getattr(self, '_meshManager', None) is not None:
            try:
                self._trackMeshDraw(self._drawMeshBroughtBack())
            except RuntimeError:                    # no running event loop
                logger.debug('the restored mesh could not be drawn',
                             exc_info=True)
        refresh = getattr(self, 'refreshMeshVerdictSoon', None)
        if callable(refresh):
            try:
                refresh()
            except Exception:                                # noqa: BLE001
                logger.debug('the restored verdict could not be shown',
                             exc_info=True)

    async def _drawMeshBroughtBack(self) -> None:
        """DP-7630. Draw the mesh of the case where nothing is drawn.

        A command put a mesh back in a case whose picture had been emptied.
        The Geometry page keeps the mesh out of sight and draws it when it is
        left, so there it is only told that there is one.
        """
        try:
            app.facadeClient.session().clear_event_context()
        except (AttributeError, RuntimeError):
            pass
        manager = getattr(self, '_meshManager', None)
        if (manager is None or not manager.showsNoMesh()
                or self.__dict__.get('_bringingMeshBack')):
            return
        page = MainWindow._ofTheGeometryStep(self)
        if page is not None and page.meshBroughtBack():
            return
        self._bringingMeshBack = True
        try:
            await self.drawStoredResult()
        finally:
            self._bringingMeshBack = False

    async def _followCaseMesh(self, moved: bool = False) -> None:
        """DP-7630. The mesh of the case was replaced or removed: show what
        the case holds now, or nothing when it holds none.

        *moved*: by an Undo or a Redo, an import or a change of mesher. The
        mesh is of another origin then, so it is named again and not only
        drawn again (DP-7918, DP-8008).
        """
        manager = self._meshManager
        if manager is None:
            return                              # the case closed meanwhile
        gone = getattr(manager, 'sourceGone', None)
        if gone is not None and await gone():
            self.discardResultsOnScreen()
            await self.drawStoredResult()
            return
        if self._meshManager is not manager:
            return
        if moved:
            if not manager.showsNoMesh():       # else `_drawMeshBroughtBack`
                await self.drawStoredResult()
            elif await self._noMeshToDraw() and manager.showsNoMesh():
                # DP-7975. The Geometry step had it out of sight, or the next
                # Undo came before it was drawn: its name goes with it.
                self.discardResultsOnScreen()
            return
        before = getattr(manager, '_load_generation', None)
        if (await manager.reload(force=True) and before is not None
                and manager._load_generation == before + 1):
            self._nameTheRunsMesh(manager)

    #: DP-8302. The step whose mesh a run going on has left in the case.
    _runMeshStage = ''

    def _nameTheRunsMesh(self, manager) -> None:
        """DP-8302. A run drew the mesh of one of its steps: the line names
        that step. It went on naming the mesh before the run over the new
        count. A mesh is not read while a step writes it, so the last step
        heard of is the one that was read."""
        if (self._runMeshStage and self._meshManager is manager
                and getattr(manager, '_nativePath', None) is None):
            self._meshOutOfDate = False         # DP-8490: this run made it
            self.nameStageResult(self._runMeshStage)

    async def _noMeshToDraw(self) -> bool:
        """Whether the open case holds no mesh of any kind (DP-7975)."""
        from foammesh.core.run_result import result_on_open

        project = app.project
        if project is None:
            return False                        # the case closed meanwhile
        try:
            held = (await asyncio.to_thread(self._shouldDrawMeshOnOpen)
                    or await asyncio.to_thread(result_on_open, project.path)
                    is not None)
        except OSError:
            return False
        return not held and app.project is project

    async def _followWorkflowMode(self) -> None:
        """DP-7830. A loaded mesh came or went by a restore, an Undo, a Redo
        or a connected program: the window goes to External mesh or back to
        the steps. It stayed where it was until the case was opened again."""
        await app.followWorkflowResolution()
        if app.project is not None and self._stepManager.followWorkflowMode():
            self._updateMenuStates()

    async def _followRestoredMesh(self) -> None:
        """DP-7872. An earlier mesh was put back: draw it and name the run
        that made it. The picture could be of a later run's own file, which is
        still there, and was read again. An empty picture is filled by
        `_drawMeshBroughtBack`."""
        manager = self._meshManager
        if manager is None:
            return                              # the case closed meanwhile
        if not manager.showsNoMesh():
            await self.drawStoredResult()

    def clearHistoricalResult(self, restore: bool = False) -> None:
        """Take the historical label down (I2).

        ``restore`` puts back the run line it covered, for an undo that made
        that run's mesh current again. Without it the line is left empty for
        the run that has just published to name.
        """
        if not restore:
            self._meshOutOfDate = False         # DP-8317: a run has published
        previous = self._historicalResult
        if previous is None:
            return
        self._historicalResult = None
        self._viewportOverlay.setResult(previous if restore else '')

    def historicalResultShown(self) -> bool:
        return self._historicalResult is not None

    def offerSurfacePass(self, handle) -> bool:
        """Say a run kept its surface mesh, and draw it only if asked.

        DP-133. The surface mesh exists for the length of the volume pass and
        was then discarded unshown, which is why a Gmsh leg of the sweep
        captured two stages against snappy's five. The runner keeps it now,
        and this is where it becomes reachable.

        Offered, never substituted. The volume mesh is what the run produced
        and it stays on screen; swapping it for the surface would be F-37 in
        a new coat -- one run's artifact shown under another artifact's
        sentence. The same one-slot offer the earlier-result path uses, so
        there is no second way for a mesh to reach the viewport.

        Returns whether an offer was made.
        """
        strip = getattr(self, '_runStatusStrip', None)
        surface = (handle.surface_result()
                   if hasattr(handle, 'surface_result') else None)
        if strip is None or surface is None:
            return False
        self._offeredResult = surface
        strip.showOffer(
            f'{handle.describe()} · '
            f'{self.tr("this run also kept its surface mesh")}',
            self.tr('Show the surface mesh'), failed=False,
            # The finished run's log is still the thing a user reaches for
            # next; the offer must not take it away to put a button there.
            log=strip.logPath())
        return True

    def offerPreviousResult(self, message: str, handle, *,
                            failed: bool = True) -> bool:
        """Say a run left no mesh, and name the one the case still has.

        CP-02. A run that produced nothing used to leave the previous mesh on
        screen with the new run's verdict beside it, which is F-37 exactly.
        Clearing the viewport is right; leaving the user with nothing and no
        route back to the mesh the case still holds is not. So the earlier
        accepted result is named here and drawn only when asked for, and when
        it is drawn it is labelled as the earlier run's, not this one's.

        DP-6462. *failed* is False for a run the user cancelled: the strip
        says so in its plain state, not the failed one.
        """
        strip = getattr(self, '_runStatusStrip', None)
        if handle is None or strip is None:
            self._offeredResult = None
            self.showRunStatus(message, failed=failed)
            return False
        self._offeredResult = handle
        self._historicalResult = None
        self._viewportOverlay.setResult(message)
        MainWindow._caseMeshShown(self)                         # DP-8526
        said = (f'{message} {self.tr("The case still holds")} '
                f'{handle.describe()}.')
        self._offeredWords = said, failed
        strip.showOffer(said, self.tr('Show that mesh'))
        return True

    #: What the strip says with the offer, and whether the run failed.
    _offeredWords = ('', False)

    async def stepMeshHeld(self) -> bool:
        """DP-8591. Whether the view is of a mesh made step by step which the
        Gmsh session still holds, or the Geometry page has it put aside. A
        run in one go does not touch it."""
        from foammesh.view.gmsh_workflow.compute_page import (
            residentGenerateController)
        manager = getattr(self, '_meshManager', None)
        page = MainWindow._ofTheGeometryStep(self)
        if manager is None or not (
                manager.artifactId() == 'gmsh-session'
                or manager.showsNoMesh() and page is not None
                and page.sessionMeshAside()):
            return False
        controller = residentGenerateController(app.facadeClient)
        if controller is None:
            return False
        if getattr(getattr(controller, 'session', None), 'busy', False):
            return True
        try:
            state = await asyncio.to_thread(controller.state)
        except Exception:                                     # noqa: BLE001
            logger.debug('the Gmsh session did not answer', exc_info=True)
            return False
        return bool((state or {}).get('nodes'))

    async def drawKeptMesh(self) -> None:
        """DP-8591. After a run that made no mesh: draw the one the case
        still has, named as the earlier one. The strip goes on saying why the
        run made none."""
        handle, manager = self._offeredResult, self._meshManager
        if handle is None or manager is None:
            return
        page = MainWindow._ofTheGeometryStep(self)
        if page is not None and page.meshBroughtBack():
            return                          # drawn when that page is left
        said, failed = self._offeredWords
        self._storedDraws = asked = getattr(self, '_storedDraws', 0) + 1
        if not handle.artifact_id or manager.artifactId() != handle.artifact_id:
            problem = await manager.loadResult(handle)
            if (asked != self._storedDraws or self._meshManager is not manager
                    or self._offeredResult is not handle):
                return
            if problem:
                self._offeredResult = None
                MainWindow.showGeometryAgain(self)
                MainWindow._tellRun(self, f'{said} {problem}', failed=True)
                return
            away = MainWindow._geometryKeptItAway(self)
        else:
            away = False
            old = getattr(manager, 'pictureIsOld', None)
            if callable(old) and await old():
                # DP-8631. The run drew the mesh of its steps under the same
                # name, and the case's own is still being read: its figures
                # come with it.
                if (asked != self._storedDraws
                        or self._offeredResult is not handle):
                    return
                self._viewportOverlay.setMesh('')
            MainWindow._nameDrawnMesh(self, handle)             # DP-8717
        self._offeredResult = None
        self._viewportOverlay.setResult(
            f'{self.tr("Showing earlier result")} · {handle.describe()}')
        MainWindow._sayMeshOutOfDate(self)
        if not away:
            MainWindow._takeUpMeshView(self)
        self.showRunStatus(said, failed=failed)
        self.refreshMeshVerdictSoon()

    @qasync.asyncSlot()
    async def _drawOfferedResult(self):
        """Draw the earlier result the strip offered, on request."""
        handle = self._offeredResult
        self._offeredResult = None
        if handle is None:
            return
        problem = await self._meshManager.loadResult(handle)
        if problem:
            MainWindow._tellRun(self, problem, failed=True)
            return
        # Named as the earlier run's mesh, deliberately shown -- not as the
        # result of the run that just failed.
        description = (f'{self.tr("Showing earlier result")} · '
                       f'{handle.describe()}')
        self._historicalResult = None
        self._viewportOverlay.setResult(description)
        MainWindow._caseMeshShown(self)                         # DP-8526
        self.showRunStatus(description)

    async def drawSessionMesh(self) -> bool:
        """DP-8127. Draw again the mesh the Gmsh session holds; whether it
        was. No session is started for it."""
        from foammesh.view.gmsh_workflow.compute_page import (
            residentGenerateController)
        manager = self._meshManager
        controller = residentGenerateController(app.facadeClient)
        if manager is None or controller is None:
            return False
        if await manager.loadSessionMesh(controller, keep=False):
            return False
        if self._meshManager is manager:
            MainWindow._takeUpMeshView(self)
        return True

    async def drawStoredResult(self) -> str:
        """Draw what this case already holds, named by the run that made it.

        CP-02 item 7. Reopening asked `meshManager.load(0)`, which reads
        `constant/polyMesh` and nothing else -- so a native Gmsh case, which
        since CP-01 publishes no polyMesh at all unless a solver target asks
        for one, reopened empty over a mesh that was on disk, and a case that
        did have a polyMesh drew it with no idea which run it belonged to.

        Returns '' when something was drawn or there was nothing to draw, and
        the read failure otherwise.
        """
        from foammesh.core.case import ArtifactState
        from foammesh.core.run_result import result_on_open

        # DP-794. A root mesh changed since the run that wrote it is not that
        # run's result, whatever its publication record says.
        resolution = getattr(app, 'workflowResolution', None)
        stale = getattr(resolution, 'artifact_state', None) is ArtifactState.STALE
        # DP-7920. The case can close before this is reached, and while the
        # disk is read: then there is nothing to draw, or it is another case.
        project = app.project
        if project is None:
            return ''
        # DP-7975. Undo pressed again while this reads: the mesh it was asked
        # for is not the case's any more, and is not named over the next one.
        self._storedDraws = asked = getattr(self, '_storedDraws', 0) + 1
        handle = None
        # DP-6478. Both questions are disk reads (MEASURED live: 17.3 s in a
        # `stat` of `_hasMeshOnDisk` on the GUI thread); a worker asks them.
        try:
            handle = await asyncio.to_thread(
                result_on_open, project.path, root_mesh_stale=stale)
        except OSError:
            logger.debug('stored results could not be read', exc_info=True)
        if (app.project is not project or self._meshManager is None
                or asked != self._storedDraws):
            return ''
        if handle is not None:
            problem = await self._meshManager.loadResult(handle)
            if asked != self._storedDraws:
                return ''
            if problem:
                MainWindow._tellRun(self, problem, failed=True)
                return problem
            away = MainWindow._geometryKeptItAway(self)
            self.showRunResult(handle)
            if not away:
                MainWindow._takeUpMeshView(self)
            return ''
        # A mesh this resolver cannot name -- multi-region, a time directory,
        # or one the user pointed the case at. Still a mesh, still drawn.
        if await asyncio.to_thread(self._shouldDrawMeshOnOpen):
            if app.project is project and self._meshManager is not None:
                await self._meshManager.load(0)
                if (self._meshManager is not None
                        and not MainWindow._geometryKeptItAway(self)):
                    MainWindow._takeUpMeshView(self)
                    MainWindow._caseMeshShown(self)             # DP-8526
        return ''

    def _geometryKeptItAway(self) -> bool:
        """DP-8545. Whether the Geometry page came on screen while the mesh
        was read, and took it out of the view before it was in it. The page is
        told: the mesh stayed away when it was left, and its line stood over
        the geometry."""
        away = getattr(self._meshManager, 'showsNoMesh', None)
        if not callable(away) or not away():
            return False
        page = MainWindow._ofTheGeometryStep(self)
        return page is not None and page.meshBroughtBack()

    def _reportLostTask(self, sentence: str) -> None:
        """A fire-and-forget task died (Plan 50 IP19): say so for 15 s."""
        try:
            self.statusBar().showMessage(sentence, 15000)
        except RuntimeError:
            pass                # the window is already gone

    def showRunStatus(self, message: str, *, failed: bool = False,
                      log: str = '') -> None:
        """Say what a run did, inline. Replaces the completion modal (F-09).

        Plan 31 CP-07 item 6: ``log`` puts the run's own log one click away,
        so the answer to "what went wrong on four workers" is not "go and
        read the case directory", which is where the processor directories
        are.
        """
        if closed_case.silenced(message):                   # DP-8104
            return
        strip = getattr(self, '_runStatusStrip', None)
        if strip is not None:
            strip.showResult(message, failed=failed, log=log)
        # A run that ended has just recorded its step in the undo history.
        later(self, 0, self._refreshMenusAfterRun)

    def _tellRun(self, message: str, *, failed: bool = False) -> None:
        """DP-8278. Say it on the strip, which is in Run details, and where
        a person sees it with that closed."""
        self.showRunStatus(message, failed=failed)
        say_outcome(self.statusBar(), message, 10000)

    def showHistory(self) -> None:
        """Open the History panel (Edit > History)."""
        self.showRunDetails()
        self._runDetailsTabs.setCurrentWidget(self._historyTab)

    def _runDetailsTabChanged(self) -> None:
        """DP-8323. Edit > History opened a window titled "Run details"."""
        MainWindow.fitRunDetails(self)
        history = self._runDetailsTabs.currentWidget() is self._historyTab
        self._runDetailsView.setWindowTitle(
            self.tr('History') if history else self.tr('Run details'))

    def _refreshHistoryPanel(self) -> None:
        panel = getattr(self, '_historyPanel', None)
        if panel is None or app.project is None:
            return
        result = query(app.facadeClient, 'history.query', {'limit': 1})
        # DP-8182. Held while Undo is, and for the same reason.
        undo = self._actionPolicy.evaluate(AppSnapshot(
            project_ready=True, job=MainWindow._menuJobState(self),
            undo_available=True))[ActionId.UNDO]
        panel.setEntries(result.payload.get('undo_history') or {},
                         held='' if undo.enabled else self.tr(undo.reason))

    def _jumpHistory(self, direction: str, steps: int) -> None:
        """Go to a step the History panel chose: as many Undos or Redos."""
        def done(result):
            MainWindow._sayStepKept(self, result)
            if (getattr(result, 'payload', None) or {}).get('steps'):
                MainWindow._sayStepTaken(
                    self, result, self.tr('Went to the chosen step.'))
                if direction == 'redo':
                    MainWindow._standOnStep(self, result)
            self._updateMenuStates()
            self._refreshHistoryPanel()

        MainWindow._stepsMovedByHistory(self)
        submit(app.facadeClient, f'history.{direction}', {'steps': steps},
               then=done)

    def showRunDetails(self) -> None:
        """Open the run details view (QA-04).

        The one route to the run sentence now that it has left the page
        footer. Reached from Help > Run details, and from the Details
        control on the quality page, which W-I wires to this slot.

        Never raised by the product itself: a run that ends still says so
        without taking the window away, and this is where a user goes to
        read it, cancel what is still running, take the offer of an earlier
        mesh, or open the log.
        """
        view = getattr(self, '_runDetailsView', None)
        if view is None:
            return
        strip = getattr(self, '_runStatusStrip', None)
        empty = getattr(self, '_runDetailsEmpty', None)
        if empty is not None:
            empty.setVisible(strip is None or strip.state == 'idle')
        history = getattr(self, '_runHistoryText', None)
        if history is not None:
            history.setPlainText(self._historyText())
        self._refreshHistoryPanel()
        MainWindow.fitRunDetails(self)
        view.show()
        view.raise_()
        view.activateWindow()

    #: DP-6598. The run details view opens this wide, so log lines fit.
    RUN_DETAILS_WIDTH = 560

    def fitRunDetails(self) -> None:
        """DP-6598. Size the run details view to the tab in front.

        A ``QTabWidget`` is as tall as its tallest page, so the one-sentence
        Last run tab stood as tall as History. The pages not in front ignore
        their size, and the view takes the height of the one that is.
        """
        tabs = getattr(self, '_runDetailsTabs', None)
        view = getattr(self, '_runDetailsView', None)
        if tabs is None or view is None:
            return
        current = tabs.currentWidget()
        for index in range(tabs.count()):
            page = tabs.widget(index)
            policy = (QSizePolicy.Policy.Preferred if page is current
                      else QSizePolicy.Policy.Ignored)
            page.setSizePolicy(policy, policy)
            # DP-6598 (third live capture 2026-12-04). On Windows, Qt holds
            # a window to its layout's height-for-width whatever it is
            # resized to, and the tab stack takes that from every page,
            # hidden ones too, policy or not: History's wrapped hint kept
            # Last run 519 px tall. A page not in front gives up its word
            # wrap, so only the page in front has a height for a width.
            for label in page.findChildren(QLabel):
                if page is current:
                    if label.property('runDetailsWrap'):
                        label.setProperty('runDetailsWrap', None)
                        label.setWordWrap(True)
                elif label.wordWrap():
                    label.setProperty('runDetailsWrap', True)
                    label.setWordWrap(False)
            # The page's layout keeps the height-for-width it worked out
            # with the wrap on until it is told the labels changed.
            if page.layout() is not None:
                page.layout().invalidate()
        if current is None:
            return
        # DP-6598 (live capture 2026-12-04). Opened on History and then
        # switched to Last run, the view stayed 550 px tall: the window's
        # minimum height was still History's, set the last time the layout
        # ran, so the resize below was clamped to it. The layout is run now,
        # with the new policies, before the view is resized.
        for index in range(tabs.count()):
            tabs.widget(index).updateGeometry()
        tabs.updateGeometry()
        layout = view.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        # QTabWidget's own size hint is its tallest page whatever the
        # policies say, so the height is added up from the page in front.
        page = current.sizeHint().expandedTo(current.minimumSizeHint())
        bar = tabs.tabBar().sizeHint().height()
        frame = 2 * tabs.style().pixelMetric(
            tabs.style().PixelMetric.PM_DefaultFrameWidth) + 4
        layout = view.layout()
        margins = layout.contentsMargins() if layout is not None else None
        outer = 0 if margins is None else margins.top() + margins.bottom()
        height = page.height() + bar + frame + outer
        width = max(MainWindow.RUN_DETAILS_WIDTH, view.minimumWidth())
        view.resize(width, max(height, view.minimumHeight()))

    def showRunStarted(self, message: str, *, allocation=None) -> None:
        """A run is under way, and this is where its Cancel lives (F-09).

        The allocation is kept so that cancelling can say what it stopped:
        the cancel payload counts jobs, not workers, and "1 job stopped" over
        a four-worker run is the kind of half-truth this work package is
        supposed to remove.
        """
        self._lastRunAllocation = allocation
        drop_outcome(self.statusBar())                          # DP-8352
        strip = getattr(self, '_runStatusStrip', None)
        if strip is not None:
            strip.showRunning(message)

    def _openRunLog(self, path: str) -> None:
        """Open the log the strip is offering, in whatever reads text here.

        A log that cannot be opened says so on the strip rather than doing
        nothing: a dead button is indistinguishable from a broken product.
        """
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        target = Path(path)
        if not target.is_file():
            self.showRunStatus(
                self.tr('That log is no longer on disk: {0}').format(path),
                failed=True)
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            self.showRunStatus(
                self.tr('This system offered nothing that opens {0}').format(
                    path), failed=True)

    @qasync.asyncSlot()
    async def _cancelRunningJobs(self):
        """Stop whatever this case is running, from the strip's Cancel.

        One call reaches both engines: a snappy stage and a Gmsh run are the
        same kind of thing to the job manager, which owns their process groups
        and kills the group -- the WSL child tree included.
        """
        client = getattr(app, 'facadeClient', None)
        if client is None:
            return
        from foammesh.core.jobs import session_actions
        putting_back = session_actions.putting_back()
        try:
            result = await client.cancel_active_jobs()
        except Exception as error:                            # noqa: BLE001
            logger.warning('cancel could not be delivered: %s', error)
            MainWindow._tellRun(
                self, self.tr('Cancel could not be delivered: {0}').format(
                    error), failed=True)
            return
        if putting_back or session_actions.putting_back():
            return                      # DP-8452: that says what becomes of it
        # Plan 31 CP-07 item 6. Cancelling used to end in silence: the button
        # greyed out, the strip kept the sentence from before, and a user who
        # had just stopped a four-worker run had no way to learn whether half
        # a mesh had been adopted as the case mesh. Say how many jobs stopped
        # and that the case mesh is untouched, in those words.
        MainWindow._tellRun(
            self,
            describe_cancellation(getattr(result, 'payload', None),
                                  self._lastRunAllocation))

    def _refreshQualityActions(self):
        """Every disabled control on the toolbar says why it cannot act.

        Poor-cells is gated on there being a mesh, not on the mesh already
        carrying the fields. It used to be gated on the fields, which disabled
        it on every mesh FoamMesh produces and explained that the user should
        "run a mesh check that writes them" -- a command Foundation v13 does
        not have. The fields are computed from the polyMesh on first use.
        """
        manager = self._meshManager
        hasMesh = manager is not None and not manager.isEmpty()
        # DP-8146. The lit cells went with their mesh; the button stayed
        # pressed over a mesh that shows none.
        if (self._renderingTool.isInspectionActive('failedCells')
                and (manager is None
                     or manager.actorInfo('failedCells') is None)):
            self._failedCellSetIndex = -1
            self._renderingTool.setInspectionActive('failedCells', False)
        failed = bool(MainWindow._failedSets(self))
        self._renderingTool.setQualityActionsEnabled(
            hasMesh,
            self.tr('No mesh is loaded'),
            failed,
            MainWindow._noFailedSetsReason(self))
        # Recording an orbit or a section sweep needs something in the scene
        # to orbit around. The gate was written and never called, so the menu
        # offered both on an empty viewport and the recording came out blank.
        self._renderingTool.setSequencesEnabled(
            hasMesh or getattr(self, '_geometryManager', None) is not None,
            self.tr('Load a geometry or a mesh to record a sequence'))
        self._refreshInspectionActions(hasMesh)
        self._refreshLayerAction(hasMesh)

    def _refreshInspectionActions(self, hasMesh: bool):
        """Fidelity and feature overlays only exist where a run wrote them.

        Both buttons were permanently live. Pressing either on a case that had
        never run the geometry-fidelity task -- every case, until it does --
        produced a status-bar sentence that expired in nine seconds and no
        change to the picture, which reads as a broken button rather than an
        unavailable one.
        """
        report = self._latestFidelityReport() if hasMesh else None
        noMesh = self.tr('No mesh is loaded')
        noRun = self.tr(
            'This mesh has not been checked against its reference geometry. '
            'Run the geometry fidelity task to colour deviation here.')
        # DP-713. With the reference geometry loaded, deviation is measured
        # on the spot, so only a mesh with neither is refused -- and told
        # both ways out.
        geometry = getattr(self, '_geometryManager', None)
        hasReference = False
        if hasMesh and geometry is not None:
            try:
                # DP-8314. Asked, not made: this runs after every change of
                # the scene, and joining 210 surfaces each time held it.
                hasReference = geometry.hasReferenceSurface()
            except Exception:                                 # noqa: BLE001
                logger.debug('no reference surface', exc_info=True)
        if hasMesh and not hasReference:
            hasReference = MainWindow._runReference(self) is not None
        fidelityReason = noMesh if not hasMesh else self.tr(
            'This mesh has not been checked against its reference geometry, '
            'and none is loaded to measure it against. Run the geometry '
            'fidelity task, or import the geometry the mesh was made from, '
            'to colour deviation here.')
        features = False
        featuresReason = noMesh if not hasMesh else noRun
        if report is not None:
            task_id = str(report.get('task_id') or '')
            root = self._captureManager.caseRoot()
            sections = {}
            if task_id and root is not None:
                try:
                    sections = hotspot.read_features(root, task_id) or {}
                except Exception:                             # noqa: BLE001
                    logger.debug('no readable feature measurements',
                                 exc_info=True)
            if sections and self.nativeMeasurementRefusal(report):
                sections = {}
            features = bool(sections) or bool(self._featureActors)
            if not features:
                featuresReason = self.tr(
                    'The fidelity run recorded no feature measurements, so '
                    'there are no declared feature lines to draw. Declare '
                    'features on the geometry and run it again.')
        if not features and hasMesh and MainWindow._nativeCurveFeatures(self):
            # Plan 41 GN23. A Gmsh mesh always has its curve entities to show.
            features = True
        if not features and hasMesh and (
                MainWindow._boundaryFeatureDataSets(self)
                or getattr(self, '_featureActors', None)):
            # Plan 45 P11 (Q5 a). Any boundary on screen has edges of its own
            # to draw, and drawn edges keep their way off.
            features = True
        # A painted viewport keeps its own way back: the button that put the
        # colouring on is the button that takes it off, so disabling it while
        # the colour is still there would strand the reader.
        fidelity = (report is not None or self._fidelityPainted
                    or hasReference)
        # Plan 48 GM12 (DP-4366). The one rule for the button, shared with
        # the local API: a session reference or a CAD file enables it too,
        # and what is missing is the tooltip when it is not.
        native = hasMesh and MainWindow._nativeMeshFile(self) is not None
        sessionReference = False
        if native and not fidelity:
            try:
                # DP-8548. Asked, not made: the surface took 22 s here.
                controller = MainWindow._sessionReferenceController(self)
                sessionReference = (controller is not None
                                    and controller.has_reference_surface())
            except Exception:                                 # noqa: BLE001
                logger.debug('no Gmsh session reference', exc_info=True)
        enabled, why = gmsh_quality.deviation_availability(
            has_mesh=hasMesh, session_reference=sessionReference,
            stored_report=report is not None,
            geometry_reference=hasReference,
            cad_reference=MainWindow._nativeCadReference(self) is not None)
        fidelity = fidelity or enabled
        if not enabled and native:
            # The snappy route keeps its own sentence.
            fidelityReason = self.tr(why)
        if hasMesh and not fidelity and MainWindow._isOnlyABuild(self):
            fidelityReason = self.tr(run_reference.NOT_KEPT)
        self._renderingTool.setInspectionActionsEnabled(
            fidelity, fidelityReason, features, featuresReason)

    def _refreshLayerAction(self, hasMesh: bool):
        """Gate the layer-coverage entry on a layer run having happened.

        Separate from the fidelity gate above because it asks a different
        question of a different source -- the stored coverage document rather
        than the fidelity report -- and because a layer stage is a snappy
        thing that a Gmsh case will never have.
        """
        native = MainWindow._nativeMeshFile(self) if hasMesh else None
        if native is not None:
            # Plan 48 GM12 (DP-4358). A Gmsh mesh is measured on the file when
            # the entry is used; the gate only reads what was measured, and
            # stays open until a measurement says there are no layer cells.
            held = MainWindow._gmshLayerCached(self, native)
            self._renderingTool.setLayerCoverageEnabled(
                held is None or bool(held.rows),
                self.tr('This mesh has no prism or hexahedral layer cells, '
                        'so there is no coverage to show.'))
            return
        coverage = (self.layerCoverage() if hasMesh
                    else view_modes.LayerCoverage())
        self._renderingTool.setLayerCoverageEnabled(
            coverage.measured,
            self.tr('No mesh is loaded') if not hasMesh else self.tr(
                'No boundary-layer run has been measured on this case, so '
                'there is no coverage to show. Run the layer stage first.'))

    def _gmshLayerCached(self, native):
        """The layer coverage already measured for *native*, else None."""
        held = getattr(self, '_gmshLayerHeld', None)
        if held is None:
            return None
        try:
            stamp = Path(native).stat().st_mtime_ns
        except OSError:
            return None
        return held[2] if held[:2] == (str(native), stamp) else None

    def gmshLayerCoverage(self, native=None) -> view_modes.LayerCoverage:
        """Plan 48 GM12 (DP-4358). Layers counted on the Gmsh mesh file.

        The rows are what ``layers_grown.gmsh_layer_coverage`` measures, in
        the shape the snappy path hands the same viewport tools; a patch the
        project record gave no request for reads its layers as grown.
        """
        native = native or MainWindow._nativeMeshFile(self)
        if native is None:
            return view_modes.LayerCoverage()
        cached = MainWindow._gmshLayerCached(self, native)
        if cached is not None:
            return cached
        try:
            measured = layers_grown.gmsh_layer_coverage(
                native, MainWindow._resultRoots(self))
        except Exception:                                     # noqa: BLE001
            logger.debug('no layer coverage on the Gmsh mesh', exc_info=True)
            return view_modes.LayerCoverage()
        rows = []
        for row in measured.get('objects') or ():
            full = getattr(row, 'full', None)
            faces = int(getattr(row, 'faces', 0) or 0)
            share = (100.0 * full / faces if full is not None and faces
                     else 0.0)
            rows.append(view_modes.LayerRow(
                row.patch, float(row.layers),
                int(row.requested) if row.requested_known else 0,
                share, bool(row.frozen)))
        coverage = view_modes.LayerCoverage(True, tuple(rows))
        try:
            self._gmshLayerHeld = (str(native), Path(native).stat().st_mtime_ns,
                                   coverage)
        except OSError:
            pass
        return coverage

    def _nativeCadReference(self):
        """Plan 48 GM12. The CAD file the Gmsh mesh on screen was made from,
        from the project record, or None."""
        native = MainWindow._nativeMeshFile(self)
        if native is None:
            return None
        if native.suffix.lower() in ('.msh', '.su2'):
            # DP-8559. The CAD of a model built here lies beside its mesh.
            kept = run_reference.beside(native)
            if kept is not None:
                return str(kept)
        try:
            from foammesh.core import provenance
            found = provenance.cad_reference(provenance.find(
                MainWindow._resultRoots(self), native))
        except Exception:                                     # noqa: BLE001
            return None
        path = (found.value or {}).get('path') if found.is_measured else None
        return path if path and Path(path).is_file() else None

    def _caseRoot(self):
        capture = getattr(self, '_captureManager', None)
        return capture.caseRoot() if capture is not None else None

    def _runReference(self):
        """DP-8559. The CAD the Gmsh run kept of a model built here, for the
        case's own mesh on screen, or ``None``."""
        if MainWindow._nativeMeshFile(self) is not None:
            return None
        try:
            return run_reference.of_case(MainWindow._caseRoot(self))
        except Exception:                                     # noqa: BLE001
            logger.debug('no CAD of the run', exc_info=True)
            return None

    def _wasBuiltOn(self) -> bool:
        """Whether Build solid made or changed the model of the case, so that
        the imported geometry is not its surface."""
        from foammesh.core.gmsh.execution import has_built_model
        try:
            root = MainWindow._caseRoot(self)
            return root is not None and has_built_model(root)
        except Exception:                                     # noqa: BLE001
            return False

    def _isOnlyABuild(self) -> bool:
        """Whether the case has a model made with Build solid and no other."""
        from foammesh.core.gmsh.execution import is_only_a_build
        try:
            root = MainWindow._caseRoot(self)
            return root is not None and is_only_a_build(root)
        except Exception:                                     # noqa: BLE001
            return False

    def layerCoverage(self) -> view_modes.LayerCoverage:
        """What the layer stage achieved, read through the facade.

        Empty rather than raising when the operation is unknown or the case
        has none: the answer "nobody measured" is the one the caller needs,
        and it is the same answer either way.
        """
        stored = MainWindow._storedLayerCoverage()
        if MainWindow._nativeMeshFile(self) is None:
            return stored
        # Plan 48 GM12 (DP-4358). A Gmsh mesh: counted on the file.
        counted = MainWindow.gmshLayerCoverage(self)
        # DP-9572. The report of the run that made this file, which the check
        # judges by, where it is of the walls counted on it.
        told = {row.patch: row.layers for row in stored.rows if row.requested}
        grown = {row.patch: row.layers for row in counted.rows if row.layers}
        return stored if told and told == {
            name: grown.get(name, 0.0) for name in told} else counted

    @staticmethod
    def _storedLayerCoverage() -> view_modes.LayerCoverage:
        """What the layer record of the case says, for either mesher."""
        try:
            result = query(app.facadeClient, 'mesh.layer_coverage')
        except (FacadeError, RuntimeError, OSError, ValueError, KeyError):
            logger.debug('no readable layer coverage', exc_info=True)
            return view_modes.LayerCoverage()
        # DP-667. The document is the result's payload. Handing on the result
        # itself read as "not measured" on every case, measured or not.
        return view_modes.summarise_layers(getattr(result, 'payload', None))

    def showLayerCoverage(self) -> bool:
        """Put the patches whose prism layers fell short on the screen.

        CP-09 item 8. `mesh.layer_coverage` has written achieved per-patch
        layers on every layer run since Plan 26 WP6.1 and no view module read
        it, so the one place the numbers could not be seen was the picture
        they describe -- and a layer run in which every layer was rejected
        still exits successfully, so silence was indistinguishable from
        success.
        """
        coverage = self.layerCoverage()
        if not coverage.measured or not coverage.rows:
            self.statusBar().showMessage(self.tr(coverage.describe()), 10000)
            return False
        self.applyViewMode(view_modes.BOUNDARY)
        if coverage.short:
            self.highlightScope(coverage.short)
        self.statusBar().showMessage(self.tr(coverage.describe()), 15000)
        return True

    def colourMeshBy(self, key: str) -> bool:
        """Plan 39 VI16 (I6). *Colour mesh by*: Solid, or the layers grown.

        Layers grown paints each patch with the count the stored layer report
        says the run achieved on it; patches that asked for none are grey. The
        legend sits in the viewport's stack with the others, and Solid (or a
        new mesh) takes both away.
        """
        tool = self._renderingTool
        manager = self._meshManager
        if manager is None:
            tool.setColourMeshChoice(layers_grown.SOLID)
            return False
        if layers_grown.is_volume_choice(key):
            return self._colourVolume(key)
        self._dropVolumeColour()
        if key not in layers_grown.OF_THE_LAYERS:
            self._dropLayersGrown()
            return True
        heights = key == layers_grown.FIRST_HEIGHT
        coverage = (MainWindow._storedLayerCoverage() if heights
                    else self.layerCoverage())
        if not coverage.measured or not coverage.rows:
            tool.setColourMeshChoice(layers_grown.SOLID)
            self.statusBar().showMessage(self.tr(coverage.describe()), 10000)
            return False
        if heights and not any(row.first_height for row in coverage.rows):
            self._dropLayersGrown()
            self.statusBar().showMessage(self.tr(
                'The height of the cells on the walls was not measured in '
                'this mesh. Run the mesh check, which measures it.'), 12000)
            return False
        if self._fidelityPainted:
            # One colouring on the patches at a time.
            self.toggleGeometryFidelity()
            tool.setInspectionActive('fidelity', False)
        if getattr(self, '_viewMode', '') not in ('', view_modes.BOUNDARY):
            self.applyViewMode(view_modes.BOUNDARY)      # DP-8690
        painted = manager.showLayersGrown(
            coverage.rows, *((key,) if heights else ()))
        self._showLayersGrownLegend()
        if heights:
            self.statusBar().showMessage(self.tr(
                'First cell height on {0}, the middle one of each; patches '
                'without layers are grey.'
            ).format(count_text(painted, 'patch', 'patches')), 12000)
            return True
        self.statusBar().showMessage(self.tr(
            'Layers grown on {0}; patches that asked for none are grey.'
        ).format(count_text(painted, 'patch', 'patches')), 12000)
        return True

    def _colourVolume(self, key: str) -> bool:
        """Plan 39 VI16 (I6). Colour the volume's exterior by *key*.

        The same choices and mapping as *Colour cut by* in the section: cell
        type, refinement level, region / zone and quality. A level or a zone
        is read from the case off the GUI thread, so with an event loop the
        paint lands when the read does.
        """
        tool = self._renderingTool
        self._dropLayersGrown()
        tool.setColourMeshChoice(key)
        work = self._paintVolume(key)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return bool(asyncio.run(work))
        self._volumeColouring = ties_of(self).own(
            being_drawn.drawing(spawn(work, what='Colouring the volume')))
        return True

    async def _paintVolume(self, key: str) -> bool:
        tool = self._renderingTool
        manager = self._meshManager
        try:
            mapped, reason = await manager.colourVolumeBy(key)
        except Exception as error:  # noqa: BLE001 - the viewport must not take the window down
            logger.warning('could not colour the volume by %s: %s', key, error)
            mapped, reason = {'kind': 'none'}, str(error)
        if tool.colourMeshChoice() != key:
            # Another choice was made while this one was being worked out.
            return False
        if mapped.get('kind') == 'none':
            self._hideVolumeLegend()
            manager.clearVolumeColour()
            tool.setColourMeshChoice(layers_grown.SOLID)
            self.statusBar().showMessage(self.tr(reason), 12000)
            return False
        # DP-8690, DP-8769: a case just opened has no mode yet, and its
        # patches lie over the volume. A base grid shows its colours there.
        mode = getattr(self, '_viewMode', '')
        if mode != view_modes.VOLUME and (mode or not manager.isBaseGrid()):
            self.applyViewMode(view_modes.VOLUME)
        self._showVolumeLegend(mapped)
        self.statusBar().showMessage(self.tr(
            'The volume is coloured by {0}. Solid takes the colour off.'
        ).format(mapped.get('label', '')), 10000)
        return True

    def _showVolumeLegend(self, mapped):
        display = getattr(self, '_displayControl', None)
        self._hideVolumeLegend()
        if display is None:
            return
        self._volumeLegend = MainWindow._colourLegend(
            self, mapped, 'volumeColourLegend')
        MainWindow._dropGmshViews(self)
        display.addLegend(VOLUME_LEGEND_KEY, self._volumeLegend)

    #: DP-9577. The legend of a coloured section, and what it was made of.
    _sectionLegend = None

    def _showSectionLegend(self):
        """DP-9577. The colours of a section can be read in the view: it has
        their legend for as long as it cuts and is coloured. Where the
        Quality legend is of the same values, that is the one."""
        display = getattr(self, '_displayControl', None)
        reader = getattr(display, 'cutTool', None)
        tool = reader() if callable(reader) else None
        mapping = getattr(tool, 'sectionColourMapping', None)
        mapped = mapping() if callable(mapping) else {}
        shown = (mapped.get('kind') in ('scalar', 'categorical')
                 and tool.isSectionActive())
        if shown:
            info = display.meshQualityInfo()
            shown = not (info.isHighlighting() and mapped.get('array')
                         == info.activeIndex().value)
        asked = repr((mapped.get('label'), mapped.get('range'),
                      mapped.get('categories'),
                      display_unit.current())) if shown else None
        if asked == self._sectionLegend:
            return
        if self._sectionLegend is not None:
            display.removeLegend(SECTION_LEGEND_KEY)
        self._sectionLegend = asked
        if shown:
            display.addLegend(SECTION_LEGEND_KEY, MainWindow._colourLegend(
                self, mapped, 'sectionColourLegend'))

    def _colourLegend(self, mapped, name):
        """The scalar bar of a colour mapping, titled with what it shows."""
        from vtkmodules.vtkRenderingAnnotation import vtkScalarBarActor

        from foammesh.rendering.section_colour_map import lookupTable

        from foammesh.core.section import section_colour

        title = section_colour.legendTitle(mapped)
        # DP-7718. A cell size is read in the project's unit, which is named.
        mapped = section_colour.shown(mapped)
        bar = vtkScalarBarActor()
        bar.SetObjectName(name)
        bar.SetLookupTable(lookupTable(mapped))
        bar.SetTitle(title)
        if mapped.get('kind') == 'categorical':
            bar.SetNumberOfLabels(0)
        else:
            bar.SetNumberOfLabels(5)
            bar.SetLabelFormat('%.3g')
        bar.UnconstrainedFontSizeOn()
        bar.SetTitleRatio(0.5)
        bar.SetBarRatio(0.25)
        bar.SetWidth(0.2)
        bar.SetHeight(0.45)
        if app.themeManager is not None and app.themeManager.tokens is not None:
            from foammesh.view.theming.vtk_theme import apply_scalar_bar_theme
            apply_scalar_bar_theme(bar, app.themeManager.tokens)
        return bar

    def _hideVolumeLegend(self):
        if getattr(self, '_volumeLegend', None) is None:
            return
        display = getattr(self, '_displayControl', None)
        if display is not None:
            display.removeLegend(VOLUME_LEGEND_KEY)
        self._volumeLegend = None

    def _dropVolumeColour(self):
        """Take the volume's exterior colour and its legend off."""
        manager = self._meshManager
        clear = getattr(manager, 'clearVolumeColour', None)
        if clear is not None:
            clear()
        self._hideVolumeLegend()

    def _volumeColourDropped(self):
        """The volume's colour went (a cut began): the menu and legend follow."""
        self._hideVolumeLegend()
        tool = self._renderingTool
        if layers_grown.is_volume_choice(tool.colourMeshChoice()):
            tool.setColourMeshChoice(layers_grown.SOLID)

    def _showLayersGrownLegend(self):
        from vtkmodules.vtkRenderingAnnotation import vtkScalarBarActor

        readout = self._meshManager.layersGrownReadout()
        display = getattr(self, '_displayControl', None)
        self._hideLayersGrownLegend()
        if readout is None or display is None:
            return
        bar = vtkScalarBarActor()
        bar.SetObjectName('layersGrownLegend')
        bar.SetLookupTable(readout['table'])
        key = readout.get('key', layers_grown.LAYERS_GROWN)
        bar.SetTitle(layers_grown.legend_title(key))
        bar.SetNumberOfLabels(
            int(readout['range'][1]) + 1 if readout['range'][1] <= 8
            and key == layers_grown.LAYERS_GROWN else 5)
        bar.SetLabelFormat('%.3g')
        bar.UnconstrainedFontSizeOn()
        bar.SetTitleRatio(0.5)
        bar.SetBarRatio(0.25)
        bar.DrawNanAnnotationOn()
        bar.SetNanAnnotation('no layers' if key == layers_grown.FIRST_HEIGHT
                             else 'asked for none')
        bar.SetWidth(0.2)
        bar.SetHeight(0.45)
        if app.themeManager is not None and app.themeManager.tokens is not None:
            from foammesh.view.theming.vtk_theme import apply_scalar_bar_theme
            apply_scalar_bar_theme(bar, app.themeManager.tokens)
        self._layersGrownLegend = bar
        MainWindow._dropGmshViews(self)
        display.addLegend(layers_grown.LEGEND_KEY, bar)

    def _hideLayersGrownLegend(self):
        if getattr(self, '_layersGrownLegend', None) is None:
            return
        display = getattr(self, '_displayControl', None)
        if display is not None:
            display.removeLegend(layers_grown.LEGEND_KEY)
        self._layersGrownLegend = None

    def _dropLayersGrown(self):
        """Take the Layers grown colouring and its legend off."""
        manager = self._meshManager
        if manager is not None and manager.layersGrownReadout() is not None:
            manager.clearLayersGrown()
        self._hideLayersGrownLegend()
        self._renderingTool.setColourMeshChoice(layers_grown.SOLID)

    def toggleGeometryFidelity(self):
        """WP3.3. Colour the surface by how far it left the reference geometry.

        Two resolutions, and the viewport says which one it is showing. The
        per-face field only exists where a fidelity run produced it; the
        per-section verdict comes from the stored report and works on any case
        that has ever been qualified. Falling back silently would leave a user
        reading a patch-level colour as if it located the problem.

        DP-200: the same press takes the colouring off again. Painting is a
        door, and a door a user cannot walk back through is a trap -- the
        only way out of the deviation colours used to be reloading the mesh.
        """
        wasPainted = bool(getattr(self, '_fidelityPainted', False))
        if getattr(self, '_liveDeviationPending', False):
            # DP-2741. The same press takes back a measurement in flight.
            self._cancelLiveDeviation()
            self.statusBar().showMessage(self.tr(
                'Deviation measurement cancelled.'), 4000)
            self._renderingTool.setInspectionActive('fidelity', False)
            self._syncViewModeBox()
            return
        try:
            if not self._fidelityPainted and getattr(
                    self, '_layersGrownLegend', None) is not None:
                self._dropLayersGrown()
            if self._fidelityPainted:
                if self._meshManager is not None:
                    self._meshManager.clearFidelityColouring()
                self._hideDeviationReadout()
                self._fidelityPainted = False
                self.statusBar().showMessage(self.tr(
                    'Fidelity colouring cleared.'), 4000)
                return

            root = self._captureManager.caseRoot()
            if root is None and self._meshManager is not None:
                # Plan 42 SG2. A mesh on screen that no case holds (a native
                # Gmsh mesh from the session) keeps its results beside itself.
                root = self._meshManager.nativeStoreRoot()
            if root is None or self._meshManager is None:
                self.statusBar().showMessage(
                    self.tr('Open a case with a mesh first.'), 5000)
                return

            report = self._latestFidelityReport()
            if report is None:
                # DP-713. No stored run: measure against the geometry.
                if self._paintLiveDeviation() is not None:
                    return
                self.statusBar().showMessage(self.tr(
                    'This mesh has not been checked against its reference '
                    'geometry. Run the geometry fidelity task first.'), 9000)
                return

            refusal = self.nativeMeasurementRefusal(report)
            if refusal:
                # Plan 42 SG2. A stored result that is not of this mesh is no
                # reason not to measure it now.
                if self._paintLiveDeviation() is not None:
                    return
                self.statusBar().showMessage(refusal, 12000)
                return

            task_id = str(report.get('task_id') or '')
            fields = hotspot.read(root, task_id) if task_id else {}
            if fields:
                painted = self._meshManager.showFidelityHotspots(
                    fields, unit=self._caseLengthUnit(),
                    tolerance=self._deviationTolerance(report))
                self._fidelityPainted = painted > 0
                self._showDeviationReadout()
                self.statusBar().showMessage(self.tr(
                    'Deviation from the reference geometry, per face, on {0}.'
                ).format(count_text(painted, 'patch', 'patches')), 12000)
                return

            # DP-713. A run with no per-face field says which patch; the
            # geometry, when it is loaded, says where.
            if self._paintLiveDeviation():
                return
            verdicts = {
                str(section.get('name') or ''): str(section.get('verdict') or '')
                for section in report.get('sections') or ()
            }
            painted = self._meshManager.showSectionFidelity(verdicts)
            self._fidelityPainted = painted > 0
            self.statusBar().showMessage(self.tr(
                'Fidelity verdict per patch on {0} — no per-face field was '
                'recorded for this run, so this shows which patch, not where.'
            ).format(count_text(painted, 'patch', 'patches')), 12000)
        finally:
            # VIEW-04. Every exit above either paints, clears or refuses,
            # and the toolbar icon has to end up saying which -- a refusal
            # used to leave it looking exactly like a success.
            if self._fidelityPainted and not wasPainted:
                self._enterDeviationView()
            self._renderingTool.setInspectionActive(
                'fidelity', bool(self._fidelityPainted))
            self._syncViewModeBox()

    #: DP-2736. The modes that hide the boundary patches the deviation is
    #: painted on: Quality, Volume and Slice draw the volume instead
    #: (DP-8690) and Geometry no mesh at all.
    _DEVIATION_HIDDEN_IN = (view_modes.QUALITY, view_modes.GEOMETRY,
                            view_modes.VOLUME, view_modes.SLICE)

    def _enterDeviationView(self) -> None:
        """DP-2736. Show the patches the deviation was painted on.

        Measured on the dev build: Deviation turned on in Quality mode
        painted the elbow patch while the mode kept it hidden; the model on
        screen was the volume's poor cells coloured by non-orthogonality
        (mostly blue), under the deviation legend and the deviation labels.
        The Poor cells colouring is taken off too: its cells are drawn in
        front of the patches (DP-737's bias).
        """
        getter = getattr(getattr(self, '_displayControl', None),
                         'meshQualityInfo', None)
        info = getter() if callable(getter) else None
        mode = getattr(self, '_viewMode', '') or ''
        if mode in self._DEVIATION_HIDDEN_IN:
            # Not painted yet as far as applyViewMode is concerned: it must
            # not take the colouring straight back off.
            painted, self._fidelityPainted = self._fidelityPainted, False
            line = getattr(self, 'statusBar', None)
            said = line().currentMessage() if callable(line) else ''
            try:
                self.applyViewMode(view_modes.BOUNDARY)
            finally:
                self._fidelityPainted = painted
            if said:
                # DP-9613. Not "Boundary mesh: showing 5 boundary patches."
                # in place of what was measured.
                line().showMessage(said, 12000)
        if info is not None and info.isHighlighting():
            self._qualityByMode = False
            info.clearHighlight()
            self._renderingTool.setInspectionActive('poorCells', False)

    def _syncViewModeBox(self) -> None:
        """DP-2746. The View mode box names the view on screen: Deviation
        while the model is graded by deviation, else the mode entered."""
        tool = getattr(self, '_renderingTool', None)
        show = getattr(tool, 'showViewMode', None)
        if show is None:
            return
        grey = getattr(tool, 'setViewModesWithoutMesh', None)
        if grey is not None and hasattr(self, 'viewScene'):     # DP-9566
            scene = self.viewScene()
            grey('' if scene.mesh_parts() else self.tr(
                view_modes.plan(view_modes.BOUNDARY, scene).unavailable))
        if getattr(self, '_fidelityPainted', False):
            show(getattr(tool, 'DEVIATION_MODE', 'deviation'))
            MainWindow._aimSurfaceOpacity(self, 'deviation')
        else:
            named = getattr(tool, 'currentViewMode', str)
            before = named()
            mode, entered = MainWindow._viewOnScreen(self)
            show(mode, entered=entered)
            # DP-9083. A mesh drawn without a view being chosen too.
            MainWindow._aimSurfaceOpacity(self, mode)
            if named() != before:
                MainWindow._refreshWorstValues(self)    # the caption too
        lines = getattr(self, '_featureLines', None)
        if lines is not None:
            lines.follow()                                      # DP-9574

    def _aimSurfaceOpacity(self, mode: str) -> None:
        """DP-9568. The Surface opacity tool sets what *mode* shows, never a
        surface that is not on the screen."""
        from foammesh.rendering import actor_info

        changed = (actor_info.setSurfaceTarget('model')
                   if mode in ('', view_modes.GEOMETRY)
                   else actor_info.setSurfaceTarget('mesh', mode))
        if changed:
            view = getattr(getattr(self, '_ui', None), 'renderingView', None)
            if view is not None:
                view.refresh()

    # -- DP-9083: a mesh drawn without a view being chosen ----------------- #

    #: A mesh was drawn, and what its view hides is not hidden yet.
    _meshJustDrawn = False
    #: A section shows the volume in the view nobody chose.
    _volumeForSection = False

    def _viewNotChosen(self):
        """The plan of the Boundary mesh view a mesh comes up in, or None:
        a view was chosen, a section shows the cells, or the mesh is the base
        grid or has no patches. The bodies are not named in it: the mesh takes
        their place by itself."""
        if getattr(self, '_viewMode', '') or not hasattr(self, 'viewScene'):
            return None
        scene = self.viewScene()
        if scene.base_grid or not scene.patches:
            return None
        cut = getattr(getattr(self, '_displayControl', None), 'cutTool', None)
        if callable(cut) and cut().isSectionActive():
            return None
        plan = view_modes.plan(view_modes.BOUNDARY,
                               replace(scene, geometry=(), built=False))
        return plan if plan.is_available() else None

    def _showViewNotChosen(self) -> None:
        """Hide the cells behind the patches, as the view does when it is
        chosen. They have the same faces: the model stayed opaque behind faded
        patches, and a hidden patch left a grey face."""
        plan = MainWindow._viewNotChosen(self)
        control = getattr(self, '_displayControl', None)
        if plan is None or not hasattr(control, 'drawBoundaryOnly'):
            return
        control.drawBoundaryOnly(plan.visible, plan.hidden)

    def _sectionInViewNotChosen(self, active: bool) -> None:
        """A section in the view nobody chose is of the cells: they come back
        for it, and go again with it."""
        if active == self._volumeForSection:
            return
        self._volumeForSection = active
        if getattr(self, '_viewMode', ''):
            return
        if not active:
            MainWindow._showViewNotChosen(self)
            return
        scene = self.viewScene()
        kept = getattr(self._meshManager, '_keptHidden', ()) or ()
        cells = [key for key in (*scene.volume, *scene.zones)
                 if key not in kept]
        if scene.patches and cells:
            self._displayControl.setVisibilities(dict.fromkeys(cells, True))

    def _viewOnScreen(self) -> tuple[str, bool]:
        """DP-8745. The view the picture shows, and whether it was entered.

        A mesh is drawn, and the bodies come back, without a view being
        chosen. The box is told by what is in the scene then: a mesh shows
        its boundary, or its volume when it is cut, is the base grid or has
        no patches; the bodies alone are the geometry."""
        from foammesh.view.display_control.display_control import _rowHidden

        mode = getattr(self, '_viewMode', '') or ''
        items = getattr(getattr(self, '_displayControl', None), '_items', None)
        if not isinstance(items, dict) or not hasattr(self, 'viewScene'):
            return mode, bool(mode)
        drawn = {key for key, item in items.items()
                 if not _rowHidden(item) and item.actorInfo().isVisible()}
        scene = self.viewScene()
        volume = (drawn & {*scene.volume, *scene.zones}) - {'meshOutline'}
        patches = drawn & set(scene.patches)
        if mode != view_modes.GEOMETRY and (volume or patches):
            if mode and mode != view_modes.SLICE:
                return mode, True
            cut = self._displayControl.cutTool()
            if volume and (mode or cut.isSectionActive()):
                # DP-8838. A clip is a view of the volume.
                sliced = (cut.isSectionActive()
                          and cut.panel().mode() in MainWindow._SLICES)
                return (view_modes.SLICE if sliced
                        else view_modes.VOLUME), bool(mode)
            return (view_modes.VOLUME if scene.base_grid and volume
                    or not patches else view_modes.BOUNDARY), False
        model = getattr(getattr(getattr(self, '_ui', None), 'renderingView',
                                None), '__dict__', {})
        if drawn & set(scene.parts()) or (
                model.get('gmshModelSurface') is not None
                and not model.get('gmshModelAside')):
            return view_modes.GEOMETRY, mode == view_modes.GEOMETRY
        return '', False

    def _paintLiveDeviation(self):
        """DP-713. Colour deviation measured now against the loaded geometry.

        Viewport audit 0925 F8. ``None`` when there is no geometry to
        measure against, else how many patches were coloured.
        """
        geometry = getattr(self, '_geometryManager', None)
        manager = self._meshManager
        if manager is None:
            return None
        cad = MainWindow._nativeCadReference(self)
        if cad is not None and MainWindow._liveDeviationOffThread():
            # Plan 48 GM12 (DP-4366). A Gmsh mesh made from a CAD file is
            # measured to the trimmed faces of that file, on the file.
            return MainWindow._paintNativeDeviation(self, cad)
        kept = MainWindow._runReference(self)
        if (kept is not None and MainWindow._liveDeviationOffThread()
                and callable(getattr(manager, 'measureLiveDeviation', None))):
            # DP-8559. Before the imported geometry: Build solid changed it.
            return MainWindow._paintMadeDeviation(
                self, self.tr('the model made with Build solid'),
                MainWindow._readRunReference, MainWindow._caseRoot(self), kept)
        if (MainWindow._nativeMeshFile(self) is not None
                and callable(getattr(manager, 'measureLiveDeviation', None))
                and MainWindow._liveDeviationOffThread()
                and MainWindow._wasBuiltOn(self)):
            pending = MainWindow._paintSessionDeviation(
                self, self.tr('the open Gmsh model'))
            if pending is not None:
                return pending
        reference = (geometry.referenceSurface()
                     if geometry is not None else None)
        source = self.tr('the loaded geometry')
        if reference is not None:
            reference = self._referenceInMeshUnit(reference)
        else:
            # Plan 42 SG2 (D13). A model opened only in the Gmsh session has
            # no geometry in the shared step: its own surface is the
            # reference.
            source = self.tr('the open Gmsh model')
            if (callable(getattr(manager, 'measureLiveDeviation', None))
                    and MainWindow._liveDeviationOffThread()):
                return MainWindow._paintSessionDeviation(self, source)
            reference = self.gmshSessionReference()
        if reference is None:
            return None
        measure = getattr(manager, 'measureLiveDeviation', None)
        if callable(measure) and MainWindow._liveDeviationOffThread():
            # DP-2741: measured in a worker process; painted when it answers.
            self._liveDeviationPending = True
            # DP-6551. Answers to this press only (the manager checks the
            # data sets it measured).
            ticket = MainWindow._nextDeviationTicket(self)
            task = asyncio.ensure_future(measure(
                reference, unit=self._caseLengthUnit(),
                tolerance=self._deviationTolerance(),
                identity=self._patchIdentity()))
            task.add_done_callback(
                lambda done: self._liveDeviationMeasured(
                    done, source, ticket))
            being_drawn.drawing(task)
            self.statusBar().showMessage(self.tr(
                'Measuring the deviation from {0}…').format(source), 60000)
            return MainWindow.LIVE_DEVIATION_PENDING
        painted = manager.showLiveDeviation(
            reference, unit=self._caseLengthUnit(),
            tolerance=self._deviationTolerance(),
            identity=self._patchIdentity())
        # Called on stand-ins in the tests: the helper by the class.
        MainWindow._deviationPainted(self, painted, source)
        return painted

    def _paintSessionDeviation(self, source):
        """DP-8548. Measure from the open Gmsh model's own surface, which is
        made beside the window; ``None`` where no model is open."""
        controller = MainWindow._sessionReferenceController(self)
        if controller is None or not controller.has_reference_surface():
            return None
        return MainWindow._paintMadeDeviation(
            self, source, MainWindow._readSessionReference, controller)

    def _paintMadeDeviation(self, source, read, *what):
        """Measure from the surface ``read(*what)`` makes beside the window:
        polygons, or ``None`` where they could not be made."""
        ticket = MainWindow._nextDeviationTicket(self)
        identity = MainWindow._deviationMeshIdentity(self)
        self._liveDeviationPending = True

        async def measured():
            reference, why = None, (
                'The surface of the open Gmsh model could not be made, '
                'so the deviation was not measured.')
            try:
                reference = await asyncio.get_running_loop().run_in_executor(
                    None, read, *what)
            except run_reference.ReferenceRefused as refused:
                why = str(refused)
            if not MainWindow._deviationAnswerIsCurrent(
                    self, ticket, identity):
                return None
            if reference is None:
                self.statusBar().showMessage(self.tr(why), 12000)
                return None
            patches = self._patchIdentity()
            return await self._meshManager.measureLiveDeviation(
                reference, unit=self._caseLengthUnit(),
                tolerance=self._deviationTolerance(),
                identity=patches and patches.of_the_model())

        task = asyncio.ensure_future(measured())
        task.add_done_callback(
            lambda done: self._liveDeviationMeasured(done, source, ticket))
        being_drawn.drawing(task)
        self.statusBar().showMessage(self.tr(
            'Measuring the deviation from {0}…').format(source), 60000)
        return MainWindow.LIVE_DEVIATION_PENDING

    #: DP-2741. What `_paintLiveDeviation` answers while the worker measures:
    #: true (something will be shown) and not ``None`` (there is geometry).
    LIVE_DEVIATION_PENDING = -1

    @staticmethod
    def _liveDeviationOffThread() -> bool:
        """DP-2741. Measure in a worker only with an event loop to paint on."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def isLiveDeviationPending(self) -> bool:
        return bool(getattr(self, '_liveDeviationPending', False))

    def _cancelLiveDeviation(self) -> None:
        self._liveDeviationPending = False
        # DP-6551. A measurement still running answers to an old ticket.
        self._deviationTicket = getattr(self, '_deviationTicket', 0) + 1
        cancel = getattr(self._meshManager, 'cancelLiveDeviation', None)
        if callable(cancel):
            cancel()

    def _nextDeviationTicket(self) -> int:
        """DP-6551. The ticket a deviation measurement now starting answers
        to; a cancel, a close or another press moves it on."""
        self._deviationTicket = getattr(self, '_deviationTicket', 0) + 1
        return self._deviationTicket

    def _deviationMeshIdentity(self):
        """DP-6551. What a deviation answer must still be on screen to be
        painted: the mesh manager, the patch data sets it holds and the
        native mesh file -- as the snappy live path checks its data sets
        (``MeshManager.measureLiveDeviation``)."""
        manager = getattr(self, '_meshManager', None)
        if manager is None:
            return None
        infos = getattr(manager, '_actorInfos', {}) or {}
        patches = tuple(
            (name, infos[name].dataSet() if infos.get(name) is not None
             else None)
            for name in getattr(manager, '_patchIds', ()) or ())
        native = getattr(manager, 'nativePath', None)
        return (manager, patches, native() if callable(native) else None)

    def _deviationAnswerIsCurrent(self, ticket, identity) -> bool:
        """DP-6551. The answer is to the last press, on the mesh it measured."""
        if ticket is not None and ticket != getattr(
                self, '_deviationTicket', 0):
            return False
        if identity is None:
            return True
        now = MainWindow._deviationMeshIdentity(self)
        return (now is not None and now[0] is identity[0]
                and now[2] == identity[2]
                and len(now[1]) == len(identity[1])
                and all(a[0] == b[0] and a[1] is b[1]
                        for a, b in zip(now[1], identity[1])))

    def _paintNativeDeviation(self, cad):
        """Plan 48 GM12 (DP-4366). Measure the Gmsh mesh file to its CAD file in
        a worker thread; ``_nativeDeviationMeasured`` paints the answer."""
        import functools

        native = MainWindow._nativeMeshFile(self)
        if native is None:
            return None
        loop = asyncio.get_running_loop()
        job = functools.partial(
            gmsh_quality.surface_deviation, native, cad,
            tolerance_mm=self._deviationTolerance() or None,
            **MainWindow._nativeDeviationOptions(self, native))
        source = self.tr('the CAD file {0}').format(Path(cad).name)
        self._liveDeviationPending = True
        # DP-6551. The answer is painted only for this press, on this mesh.
        ticket = MainWindow._nextDeviationTicket(self)
        identity = MainWindow._deviationMeshIdentity(self)
        task = asyncio.ensure_future(loop.run_in_executor(None, job))
        task.add_done_callback(
            lambda done: self._nativeDeviationMeasured(
                done, source, ticket, identity))
        being_drawn.drawing(task)
        self.statusBar().showMessage(self.tr(
            'Measuring the deviation from {0}…').format(source), 60000)
        return MainWindow.LIVE_DEVIATION_PENDING

    def _nativeDeviationOptions(self, native) -> dict:
        """DP-7364. How the mesh file and its CAD file are brought to one
        unit. A run's mesh is held against the CAD in metres: its file may be
        in another unit, and a STEP file is read in millimetres unless Gmsh
        is told. The session's hand-over and its CAD share a unit."""
        options = {'unit': self._caseLengthUnit()}
        if Path(native).suffix.lower() == '.msh':
            options.update(mesh_scale=metres_per_file_unit(native),
                           occ_target_unit='M')
        return options

    def _nativeDeviationMeasured(self, task, source, ticket=None,
                                 identity=None) -> None:
        """Plan 48 GM12 (DP-4366). Draw ``surface_deviation`` in the shared
        panel: on the patches whose faces match the elements, and always as
        the readout.

        DP-6551. An answer to an older press, or measured on a mesh that is
        no longer on screen (another case, a new run), paints nothing.
        """
        if not getattr(self, '_liveDeviationPending', False):
            return
        if not MainWindow._deviationAnswerIsCurrent(self, ticket, identity):
            if ticket is None or ticket == getattr(
                    self, '_deviationTicket', 0):
                self._liveDeviationPending = False
                self._renderingTool.setInspectionActive('fidelity', False)
                self._syncViewModeBox()
            return
        self._liveDeviationPending = False
        try:
            result = task.result()
        except asyncio.CancelledError:
            return
        except Exception as error:                          # noqa: BLE001
            logger.warning('the Gmsh deviation measurement failed: %s', error)
            self._renderingTool.setInspectionActive('fidelity', False)
            self.statusBar().showMessage(self.tr(
                'The deviation could not be measured: {0}').format(error),
                12000)
            return
        painted = MainWindow._paintNativeFields(self, result)
        readout = gmsh_quality.deviation_readout(result)
        if painted:
            self._deviationPainted(painted, source)
        else:
            self._fidelityPainted = True
            panel = getattr(self, '_deviationPanel', None)
            if panel is not None:
                panel.setReferenceName(source)
            self._showDeviationReadout(readout)
            self.statusBar().showMessage(self.tr(
                'Deviation from {0}: {1}').format(
                    source, readout.notice), 12000)
        if self._fidelityPainted:
            self._enterDeviationView()
        self._renderingTool.setInspectionActive(
            'fidelity', bool(self._fidelityPainted))
        self._syncViewModeBox()

    def _paintNativeFields(self, result) -> int:
        """Colour each patch whose face count equals its element count."""
        import numpy as np

        manager = self._meshManager
        paint = getattr(manager, '_paintDeviation', None)
        if not callable(paint):
            return 0
        fields = {}
        surfaces = {}
        for actor_id in getattr(manager, '_patchIds', ()):
            info = manager._actorInfos.get(actor_id)
            data = info.dataSet() if info is not None else None
            if data is None:
                continue
            surfaces[actor_id] = data
            values = result['fields'].get(str(actor_id).rsplit(':', 1)[-1])
            if values is not None and len(values) == data.GetNumberOfCells():
                fields[actor_id] = (np.arange(len(values), dtype=np.int64),
                                    np.asarray(values, dtype=np.float64))
        if not fields:
            return 0
        readout = gmsh_quality.deviation_readout(result)
        return paint(
            fields, {name: 0 for name in surfaces}, 'live', signed=False,
            tolerance=readout.tolerance, scale=readout.scale,
            universe=[(name, name in fields, '') for name in surfaces],
            ticked=set(fields), notice=readout.notice)

    def _liveDeviationMeasured(self, task, source, ticket=None) -> None:
        """DP-2741. The worker answered: paint, as the press would have."""
        if not getattr(self, '_liveDeviationPending', False):
            return
        if not MainWindow._deviationAnswerIsCurrent(self, ticket, None):
            return                                   # DP-6551
        self._liveDeviationPending = False
        try:
            painted = task.result()
        except asyncio.CancelledError:
            return
        except Exception:                                   # noqa: BLE001
            logger.exception('the live deviation measurement failed')
            painted = 0
        if painted is None:
            return
        self._deviationPainted(painted, source)
        if self._fidelityPainted:
            self._enterDeviationView()
        self._renderingTool.setInspectionActive(
            'fidelity', bool(self._fidelityPainted))
        self._syncViewModeBox()

    def _deviationPainted(self, painted, source) -> None:
        self._fidelityPainted = painted > 0
        if painted:
            panel = getattr(self, '_deviationPanel', None)
            if panel is not None:
                # The panel says what the measurement is against, as the
                # status line does (Plan 42 SG2).
                panel.setReferenceName(source)
            self._showDeviationReadout()
            said = self.tr(
                'Deviation from {0}, measured now per face, on {1}.'
            ).format(source, count_text(painted, 'patch', 'patches'))
            # DP-8559. The patches that stay uncoloured are counted.
            readout = getattr(self._meshManager, 'deviationReadout', None)
            readout = readout() if callable(readout) else None
            left = readout.left_out() if readout is not None else 0
            if left:
                said += ' ' + (self.tr(
                    '{0} has no reference and is left out.') if left == 1
                    else self.tr('{0} have no reference and are left out.')
                ).format(count_text(left, 'patch', 'patches'))
            self.statusBar().showMessage(said, 12000)
        else:
            self.statusBar().showMessage(self.tr(
                'No patch of this mesh could be measured against {0}.'
            ).format(source), 9000)

    def _referenceInMeshUnit(self, reference):
        """Plan 42 SG2. The imported geometry is in metres; a native mesh in
        another unit is measured in its own, so the reference is scaled to it."""
        manager = self._meshManager
        scale = getattr(manager, 'nativeScaleToMetres', None)
        scale = scale() if callable(scale) else 1.0
        native = getattr(manager, 'nativePath', None)
        if native is None or native() is None or abs(scale - 1.0) < 1e-12:
            return reference
        from vtkmodules.vtkCommonTransforms import vtkTransform
        from vtkmodules.vtkFiltersGeneral import vtkTransformPolyDataFilter

        transform = vtkTransform()
        transform.Scale(1.0 / scale, 1.0 / scale, 1.0 / scale)
        moved = vtkTransformPolyDataFilter()
        moved.SetTransform(transform)
        moved.SetInputData(reference)
        moved.Update()
        return moved.GetOutput()

    def gmshSessionReference(self):
        """Plan 42 SG2 (D13). The open Gmsh model's own surface as polydata,
        or ``None`` when no session holds a model.

        The session tessellates its CAD finely without touching its mesh
        (``reference_surface``); the surface is in the model's own unit,
        which is the unit of the mesh it made.
        """
        controller = MainWindow._sessionReferenceController(self)
        return (None if controller is None
                else MainWindow._readSessionReference(controller))

    def _sessionReferenceController(self):
        """The controller of the open Gmsh model, or ``None``."""
        from foammesh.view.gmsh_workflow.compute_page import (
            residentGenerateController)
        client = getattr(app, 'facadeClient', None)
        return (residentGenerateController(client)
                if client is not None else None)

    @staticmethod
    def _readRunReference(case, path):
        """DP-8559. The fine surface of the CAD a run kept, in the frame of
        the mesh of *case*. What stands against it is said by the error."""
        from foammesh.core.mesh import transform_record
        try:
            return GeometryManager._inMeshFrame(
                run_reference.surface_of_case(case, path),
                transform_record.load(case))
        except run_reference.ReferenceRefused:
            raise
        except Exception as error:                            # noqa: BLE001
            logger.warning('no surface of the run\'s model: %s', error)
            raise run_reference.ReferenceRefused(
                run_reference.NOT_MADE) from error

    @staticmethod
    def _readSessionReference(controller):
        """The surface *controller*'s session makes, or ``None``. It takes
        seconds: not for the window's thread (DP-8548)."""
        import tempfile

        try:
            with tempfile.TemporaryDirectory(
                    prefix='foammesh-reference-') as directory:
                written = controller.reference_surface(directory)
                path = written.get('host_path')
                if not path or not written.get('cells'):
                    return None
                from vtkmodules.vtkIOXML import vtkXMLPolyDataReader
                reader = vtkXMLPolyDataReader()
                reader.SetFileName(str(path))
                reader.Update()
                surface = reader.GetOutput()
                return surface if surface.GetNumberOfCells() else None
        except Exception:                                     # noqa: BLE001
            logger.debug('no Gmsh session reference', exc_info=True)
            return None

    def _showDeviationReadout(self, readout=None):
        """DP-713. The legend, histogram and figures for the colouring.

        Plan 48 GM12: *readout* is given when a Gmsh measurement drew no patch
        and the numbers are all there is to show.
        """
        manager = self._meshManager
        if readout is None:
            readout = getattr(manager, 'deviationReadout', None)
            readout = readout() if readout is not None else None
        if readout is None:
            return
        self._hideDeviationReadout()
        MainWindow._dropGmshViews(self)
        tokens = (app.themeManager.tokens
                  if app.themeManager is not None else None)
        display = getattr(self, '_displayControl', None)
        if display is not None:
            self._deviationLegend = deviationScalarBar(
                readout.lookup_table, tokens,
                signed=bool(getattr(readout, 'signed', True)))
            # Plan 43 LY11. The one Qt legend draws the bar; this actor stays
            # for the picture-taking path and is not shown on screen.
            # DP-2740. As a bare hidden overlay it was in no picture either:
            # only the view's picture-only legends are shown for a capture.
            self._deviationLegend.SetVisibility(False)
            # DP-2738/2739: its ends and the tolerance, as on screen.
            markDeviationBar(self._deviationLegend, readout)
            display.addLegend('deviation', self._deviationLegend)
            pictureOnly = getattr(self._ui.renderingView,
                                  'setLegendOnScreen', None)
            if pictureOnly is not None:
                pictureOnly('deviation', False)
        panel = getattr(self, '_deviationPanel', None)
        if panel is not None:
            panel.setReadout(
                readout, getattr(readout, 'tolerance', None)
                if getattr(readout, 'tolerance', None) is not None
                else self._deviationTolerance())
        self._refreshWorstValues()
        self._legendController.refresh()

    def _hideDeviationReadout(self):
        legend = getattr(self, '_deviationLegend', None)
        display = getattr(self, '_displayControl', None)
        if legend is not None and display is not None:
            display.removeLegend('deviation')
        self._deviationLegend = None
        panel = getattr(self, '_deviationPanel', None)
        if panel is not None:
            panel.clearReadout()
        self._refreshWorstValues()
        controller = getattr(self, '_legendController', None)
        if controller is not None:
            controller.refresh()

    def _refreshWorstValues(self) -> None:
        views = getattr(self, '_qualityViews', None)
        if views is not None:
            views.refresh()

    def _deviationTolerance(self, report=None) -> float:
        """The tolerance the figures count against, in mm.

        The user's own once they have set one -- zero included, a value like
        any other (Plan 39 VI6, F4g). Until then a stored run's own tolerance
        (``report``, F4e), else a tenth of the base cell, or a thousandth of
        the model when there is no cell size. A proposed value never replaces
        one the user typed.
        """
        chosen = getattr(self, '_deviationToleranceMm', None)
        if chosen is not None:
            return chosen
        run = self._runToleranceMm(report)
        if run is not None:
            return run
        cellSize = extent = None
        geometry = getattr(self, '_geometryManager', None)
        try:
            cellSize = geometry.getCellSize() if geometry is not None else None
        except Exception:                                     # noqa: BLE001
            logger.debug('no base cell size', exc_info=True)
        try:
            bounds = self._meshManager.getBounds().toTuple()
            extent = max(bounds[1] - bounds[0], bounds[3] - bounds[2],
                         bounds[5] - bounds[4])
        except Exception:                                     # noqa: BLE001
            logger.debug('no mesh extent', exc_info=True)
        return live_distance.default_tolerance(
            cellSize, extent, self._caseLengthUnit())

    def _caseLengthUnit(self) -> float:
        """Metres in one unit of the mesh on screen (Plan 39 VI5, F4c).

        The geometry and a generated mesh are in metres; Mesh\u00a0\u2192\u00a0Scale makes
        one unit ``1 / factor`` metres, and the case records that scale.
        """
        from foammesh.core.mesh import transform_record
        # Plan 42 SG2. A native mesh is in the unit its session recorded, not
        # the case's.
        manager = getattr(self, '_meshManager', None)
        native = getattr(manager, 'nativePath', None)
        if native is not None and native() is not None:
            return float(manager.nativeScaleToMetres())
        try:
            return transform_record.metres_per_unit(
                transform_record.load(app.project.path))
        except Exception:                                     # noqa: BLE001
            return 1.0

    def _runToleranceMm(self, report):
        """The smallest tolerance a stored run rated its sections by, in mm."""
        if not report:
            return None
        found = []
        for section in report.get('sections') or ():
            try:
                tolerance = float(section.get('tolerance'))
            except (TypeError, ValueError, AttributeError):
                continue
            if tolerance > 0.0:
                found.append(tolerance)
        if not found:
            return None
        return min(found) * live_distance.unit_to_mm(self._caseLengthUnit())

    def _patchIdentity(self):
        """The patch-identity map written beside this mesh, or None."""
        from foammesh.core.quality import patch_identity
        try:
            # Plan 42 SG2. The sidecar sits beside the mesh on screen: a
            # native mesh's own store, else the case.
            manager = getattr(self, '_meshManager', None)
            native = getattr(manager, 'nativePath', None)
            root = (manager.nativeStoreRoot()
                    if native is not None and native() is not None
                    else self._captureManager.caseRoot())
        except Exception:                                     # noqa: BLE001
            return None
        if root is None:
            return None
        quality = Path(root) / 'foammesh' / 'quality'
        for sidecar in (quality / 'geometry' / patch_identity.IDENTITY_FILENAME,
                        quality / patch_identity.IDENTITY_FILENAME):
            try:
                return patch_identity.read(sidecar)
            except (OSError, ValueError):
                continue
        return None

    def _deviationToleranceEdited(self, value):
        """Plan 39 VI6 (F4a, F4g). The tolerance moves the neutral band.

        The value is kept whatever it is (zero too); the model's table is
        refilled without measuring again, and the panel's histogram, drawn in
        that table's colours, follows.
        """
        self._deviationToleranceMm = float(value)
        manager = getattr(self, '_meshManager', None)
        change = getattr(manager, 'setDeviationTolerance', None)
        if change is not None:
            change(float(value))
        legend = getattr(self, '_deviationLegend', None)
        readout = getattr(manager, 'deviationReadout', None)
        if legend is not None and readout is not None:
            markDeviationBar(legend, readout(), float(value))
        panel = getattr(self, '_deviationPanel', None)
        if panel is not None:
            panel.refresh()
        controller = getattr(self, '_legendController', None)
        if controller is not None:
            controller.syncTolerance(float(value))
            controller.refresh()

    def _deviationScaleEdited(self, value):
        """The scale the ramp reaches changed (0 = automatic): repaint."""
        manager = getattr(self, '_meshManager', None)
        change = getattr(manager, 'setDeviationScale', None)
        if change is not None and change(float(value) or None):
            self._refreshDeviationReadout()

    def _deviationSurfaceToggled(self, name, ticked):
        """A patch ticked or unticked in the Surfaces list: re-measure it only."""
        manager = getattr(self, '_meshManager', None)
        change = getattr(manager, 'setDeviationSurface', None)
        if change is not None and change(str(name), bool(ticked)):
            self._refreshDeviationReadout()

    def _refreshDeviationReadout(self):
        """Follow a repaint with the same legend and panel, not new ones."""
        readout = getattr(self._meshManager, 'deviationReadout', None)
        readout = readout() if readout is not None else None
        if readout is None:
            self._hideDeviationReadout()
            return
        legend = getattr(self, '_deviationLegend', None)
        if legend is not None:
            legend.SetLookupTable(readout.lookup_table)
            markDeviationBar(legend, readout)
        panel = getattr(self, '_deviationPanel', None)
        if panel is not None:
            panel.setReadout(readout, readout.tolerance)
        self._refreshWorstValues()
        self._legendController.refresh()

    def toggleFeatureCapture(self):
        """WP3.1. Draw the declared features, coloured by whether they survived.

        "Did the mesher capture my feature" was previously answerable only by
        exporting and eyeballing, and before that not at all -- the feature
        measurement existed and nothing ever called it.
        """
        if self._featureActors or getattr(self, '_featureJob', None):
            for actor in self._featureActors:
                self._displayControl.removeOverlay(actor)
            self._featureActors = []
            self._featureJob = None
            self._featureKey = None
            MainWindow._closeFeatureLines(self)
            self._renderingTool.setInspectionActive('features', False)
            self.statusBar().showMessage(self.tr('Feature lines hidden.'), 4000)
            return

        root = self._captureManager.caseRoot()
        report = self._latestFidelityReport() if root is not None else None
        task_id = str((report or {}).get('task_id') or '')
        sections = {}
        if task_id and not self.nativeMeasurementRefusal(report):
            sections = hotspot.read_features(root, task_id)
        curves = MainWindow._nativeCurveFeatures(self) if not sections else {}
        if curves:
            # Plan 41 GN23. A native mesh with no measured features shows the
            # model's own curves; they are drawn as what they are, unmeasured.
            sections = curves
        if not sections:
            # Plan 45 P11 (Q5 a). Nothing declared and no Gmsh curves: the
            # boundary's own creases, rims and non-manifold edges.
            MainWindow._drawBoundaryFeatures(self)
            return

        tokens = (app.themeManager.tokens
                  if app.themeManager is not None else None)
        actors = feature_overlay.build_actors(sections, tokens)
        parts = MainWindow._boundaryFeatureParts(self)
        if parts:
            data = [part[2] for part in parts]
            MainWindow._addFeatureLines(self, [
                (patch_lines.actor_like(actor, piece), key, info)
                for actor in actors
                for piece, (key, info, _data) in zip(patch_lines.split_lines(
                    actor.GetMapper().GetInput(), data), parts)
                if piece is not None])
        else:
            self._featureActors = actors
            for actor in actors:
                self._displayControl.addOverlay(actor)
        self._featureKey = MainWindow._boundaryFeatureKey(self)
        self._renderingTool.setInspectionActive(
            'features', bool(self._featureActors))

        counts = feature_overlay.summarise(sections)
        self.statusBar().showMessage(self.tr(
            'Declared features: {0}.').format(', '.join(
                f'{count} {verdict}' for verdict, count
                in sorted(counts.items()))), 12000)

    def _addFeatureLines(self, rows) -> None:
        """DP-9574, DP-9575. Lines that are shown and move with the patch
        each lies on; *rows* are ``(actor, key, patch)``."""
        self._featureLines = patch_lines.PatchLines(
            rows, lambda key, info: MainWindow._featureLinesShown(
                self, key, info))
        self._featureActors = self._featureLines.actors()
        for actor in self._featureActors:
            self._displayControl.addOverlay(actor)

    def _closeFeatureLines(self) -> None:
        lines, self._featureLines = getattr(self, '_featureLines', None), None
        if lines is not None:
            lines.close()

    def _featureLinesShown(self, key, info) -> bool:
        """Whether the feature lines of a patch are drawn: with the patch, and
        in a view that shows something else in its place unless a person hid
        the patch."""
        visible = getattr(info, 'isVisible', None)
        if not callable(visible) or visible():
            return True
        if key in (getattr(self._meshManager, '_keptHidden', ()) or ()) \
                or key not in MainWindow._modeHiddenParts(self):
            return False
        items = getattr(self._displayControl, '_items', {})
        scene = self.viewScene()
        shown = (scene.parts()
                 if getattr(self, '_viewMode', '') == view_modes.GEOMETRY
                 else (*scene.volume, *scene.zones))
        return any(name in items and items[name].isActorVisible()
                   for name in shown if name not in scene.zones
                   or not scene.volume)

    def _boundaryFeatureDataSets(self) -> list:
        """Plan 45 P11. The boundary patches' datasets on screen, or ``[]``."""
        return [part[2] for part in MainWindow._boundaryFeatureParts(self)]

    def _boundaryFeatureParts(self) -> list:
        """``(name, patch, its dataset)`` of the patches with faces."""
        mesh = getattr(self, '_meshManager', None)
        patchIds = getattr(mesh, 'patchIds', None)
        actorInfo = getattr(mesh, 'actorInfo', None)
        if not callable(patchIds) or not callable(actorInfo):
            return []
        try:
            if mesh.isEmpty():
                return []
            found = []
            for key in patchIds():
                info = actorInfo(key)
                data = info.dataSet() if info is not None else None
                if data is not None and data.GetNumberOfCells() > 0:
                    found.append((key, info, data))
            return found
        except Exception:                                     # noqa: BLE001
            logger.debug('no readable boundary datasets', exc_info=True)
            return []

    def _boundaryFeatureKey(self) -> tuple:
        """Which boundary the drawn feature lines belong to."""
        return tuple(id(data) for data in
                     MainWindow._boundaryFeatureDataSets(self))

    def _dropFeatureActors(self):
        """Take the feature lines down: unload, or a different mesh."""
        MainWindow._closeFeatureLines(self)
        control = getattr(self, '_displayControl', None)
        for actor in getattr(self, '_featureActors', None) or ():
            if control is not None:
                control.removeOverlay(actor)
        self._featureActors = []
        self._featureJob = None
        self._featureKey = None
        tool = getattr(self, '_renderingTool', None)
        if tool is not None:
            tool.setInspectionActive('features', False)

    def _dropStaleFeatureActors(self):
        """Drop feature lines drawn over a boundary no longer on screen."""
        if ((getattr(self, '_featureActors', None)
             or getattr(self, '_featureJob', None))
                and getattr(self, '_featureKey', None)
                != MainWindow._boundaryFeatureKey(self)):
            MainWindow._dropFeatureActors(self)

    def _drawBoundaryFeatures(self):
        """Plan 45 P11 (Q5 a). Draw the boundary's own feature edges.

        The angle is the project feature angle (the one Surface features'
        includedAngle is derived from), 30 degrees by default. A large
        boundary is read on a worker thread; a press while it runs, or a
        new mesh, abandons it.
        """
        data = MainWindow._boundaryFeatureDataSets(self)
        if not data:
            self._renderingTool.setInspectionActive('features', False)
            self.statusBar().showMessage(self.tr(
                'No boundary is on screen to draw feature edges from.'), 9000)
            return
        from foammesh.view.geometry.feature_angle_panel import (
            project_feature_angle)
        angle = project_feature_angle()
        key = tuple(id(item) for item in data)
        if (boundary_feature_edges.face_count(data)
                > boundary_feature_edges.SYNC_FACE_LIMIT):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                job = object()
                self._featureJob = job
                self._renderingTool.setInspectionActive('features', True)
                self.statusBar().showMessage(self.tr(
                    "Finding the boundary's feature edges…"), 9000)
                ties_of(self).own(being_drawn.drawing(spawn(
                    MainWindow._drawBoundaryFeaturesLater(
                        self, job, key, data, angle),
                    what='Finding the feature edges')))
                return
        MainWindow._showBoundaryFeatures(
            self, *MainWindow._featureEdges(data, angle), key, angle)

    @staticmethod
    def _featureEdges(data, angle):
        """The edges of the boundary, and those of each patch of it."""
        edges = boundary_feature_edges.extract_edges(data, angle)
        return edges, ([] if edges is None
                       else patch_lines.split_edges(edges, data))

    async def _drawBoundaryFeaturesLater(self, job, key, data, angle):
        try:
            edges, pieces = await asyncio.to_thread(
                MainWindow._featureEdges, data, angle)
        except Exception:                                     # noqa: BLE001
            logger.exception('could not extract the boundary feature edges')
            edges, pieces = None, []
        if getattr(self, '_featureJob', None) is not job:
            return
        self._featureJob = None
        if MainWindow._boundaryFeatureKey(self) != key:
            self._renderingTool.setInspectionActive('features', False)
            return
        MainWindow._showBoundaryFeatures(self, edges, pieces, key, angle)

    def _showBoundaryFeatures(self, edges, pieces, key, angle):
        tokens = (app.themeManager.tokens
                  if app.themeManager is not None else None)
        actor = boundary_feature_edges.build_actor(edges, tokens)
        if actor is None:
            self._renderingTool.setInspectionActive('features', False)
            self.statusBar().showMessage(self.tr(
                'The boundary has no edge sharper than {0:g} degrees.'
            ).format(angle), 9000)
            return
        self._featureKey = key
        MainWindow._addFeatureLines(self, [
            (patch_lines.actor_like(actor, piece), name, info)
            for piece, (name, info, _data) in zip(
                pieces, MainWindow._boundaryFeatureParts(self))
            if piece is not None])
        self._renderingTool.setInspectionActive('features', True)
        self.statusBar().showMessage(self.tr(
            'Boundary feature edges at {0:g} degrees: {1}.').format(
                angle, count_text(edges.GetNumberOfLines(), 'edge', 'edges')),
            12000)

    def _nativeCurveFeatures(self) -> dict:
        """Plan 41 GN23. The curve entities of the native mesh on screen as
        feature records (``unrated``: nothing measured them), or ``{}``."""
        mesh = getattr(self, '_meshManager', None)
        curves = getattr(mesh, 'nativeCurves', None)
        found = curves() if callable(curves) else {}
        return {
            name: [{'feature_uuid': f'{name}#{index}', 'verdict': 'unrated',
                    'critical': False, 'max_distance': 0.0,
                    'length_coverage': 0.0,
                    'points': [[float(v) for v in point]
                               for point in chain]}
                   for index, chain in enumerate(chains)]
            for name, chains in found.items() if chains}

    def _latestFidelityReport(self):
        """The most recent stored fidelity report for this case, or None.

        Plan 48 GM12 (DP-4351). A Gmsh project keeps its reports in the
        native store beside the mesh, so both roots are looked in and the
        newer report wins.
        """
        roots = MainWindow._resultRoots(self)
        if not roots:
            return None
        try:
            from foammesh.core.gmsh import quality as gmsh_quality
            return gmsh_quality.latest_report(roots)
        except Exception:
            logger.debug('no readable fidelity report', exc_info=True)
            return None

    def _resultRoots(self) -> list:
        """Plan 48 GM12. ``[case root, native store root]``, those that exist."""
        roots = []
        try:
            case = self._captureManager.caseRoot()
        except Exception:                                     # noqa: BLE001
            case = None
        if case is not None:
            roots.append(case)
        manager = getattr(self, '_meshManager', None)
        store = getattr(manager, 'nativeStoreRoot', None)
        try:
            store = store() if callable(store) else None
        except Exception:                                     # noqa: BLE001
            store = None
        if store is not None and all(
                Path(store) != Path(root) for root in roots):
            roots.append(store)
        return roots

    def _nativeMeshFile(self):
        """Plan 48 GM12. The Gmsh ``.msh`` on screen, or None (a case mesh)."""
        manager = getattr(self, '_meshManager', None)
        getter = getattr(manager, 'nativePath', None)
        try:
            found = getter() if callable(getter) else None
        except Exception:                                     # noqa: BLE001
            found = None
        return Path(found) if found else None

    def _colourWholeMesh(self) -> None:
        """DP-8835. The Quality view: every cell coloured by the metric. Only
        the worst cells were drawn, with no button that said so."""
        info = self._displayControl.meshQualityInfo()
        info.setHighlightObserver(
            lambda on: self._renderingTool.setInspectionActive('poorCells', on))
        if not info.colourWhole():
            self.statusBar().showMessage(
                self.tr('No mesh is loaded to measure.'), 6000)

    def _highlightPoorCells(self):
        """Colour the worst tenth of the metric range, and uncolour it.

        VIEW-01 and VIEW-04. The press painted and never unpainted, and the
        control said nothing either way -- a mesh with no measurement yet
        paints seconds later, so the icon follows the colouring rather than
        the click, through the observer installed here.
        """
        tool = self._renderingTool
        info = self._displayControl.meshQualityInfo()
        info.setHighlightObserver(
            lambda active: tool.setInspectionActive('poorCells', active))
        if info.isShowingWorst():
            info.clearHighlight()
            MainWindow.leaveQualityView(self)
            return
        if not info.highlightWorst():
            tool.setInspectionActive('poorCells', False)
            self.statusBar().showMessage(
                self.tr('No mesh is loaded to measure.'), 6000)
            return
        # True can also mean "a measurement is running"; the observer says
        # when it actually paints, so the icon is never lit on a promise.
        tool.setInspectionActive('poorCells', info.isShowingWorst())
        if getattr(info, 'isMeasuring', bool)():
            self._qualityByMode = True      # a view chosen meanwhile wins

    def _resetInspectionView(self):
        """Put the plain model back, whatever inspection left on it.

        VIEW-05. Every overlay had its own way off, and nothing put them all
        back at once. The two controls that looked like the way back --
        Previous view and Next view -- walk the camera history and leave
        every colour, cut and overlay exactly where it was, so a user who had
        stacked a section over a quality colouring had no single answer to
        "show me the mesh again".
        """
        tool = self._renderingTool
        info = self._displayControl.meshQualityInfo()
        found = MainWindow._inspectionOnView(self)
        info.clearHighlight()
        cut = self._displayControl.cutTool()
        cut.clearSection()
        # DP-9570. Nor do the frozen cells of a section stay, nor its stages.
        cut.unfreezeCells()
        cut.clearStageCompare()
        # DP-9576. Nor the feature edges and the elements.
        MainWindow._dropFeatureActors(self)
        elements = getattr(self._displayControl, 'elementDisplay', None)
        elements = elements() if callable(elements) else None
        if elements is not None and elements.isShown():
            elements.setShownByTick(False)
        # DP-9068. The deviation's legend and panel go with its colouring.
        cancel = getattr(self, '_cancelLiveDeviation', None)
        if callable(cancel):
            cancel()
        hide = getattr(self, '_hideDeviationReadout', None)
        if self._meshManager is not None:
            self._meshManager.clearFailedCells()
            self._meshManager.clearFidelityColouring()
        if callable(hide):
            hide()
        # DP-9097. Nor do the labels and marks of the cells stay.
        views = getattr(self, '_qualityViews', None)
        if views is not None:
            views.reset()
        self._hideLayersGrownLegend()
        self._dropVolumeColour()
        pick = getattr(tool, 'setColourMeshChoice', None)
        if pick is not None:
            pick(layers_grown.SOLID)
        self._failedCellSetIndex = -1
        self._fidelityPainted = False
        for name in ('poorCells', 'section', 'failedCells', 'fidelity'):
            tool.setInspectionActive(name, False)
        MainWindow.leaveQualityView(self)
        MainWindow._syncViewModeBox(self)
        tool.updateHistoryButtons()
        self.statusBar().showMessage(
            self.tr('Inspection overlays cleared.') if found else
            self.tr('No inspection overlay was on the view.'), 4000)

    def _inspectionOnView(self) -> bool:
        """Whether *Reset inspection* has something to take off (DP-9576)."""
        control, tool = self._displayControl, self._renderingTool
        cut, elements = control.cutTool(), getattr(
            control, 'elementDisplay', None)
        elements = elements() if callable(elements) else None
        views = getattr(self, '_qualityViews', None)
        return bool(
            any(tool.isInspectionActive(name)
                for name in tool.INSPECTION_BUTTONS)
            or control.meshQualityInfo().isHighlighting()
            or cut.isSectionActive() or cut.frozenSelection() is not None
            or getattr(cut, '_compare', None) is not None
            or elements is not None and elements.isShown()
            or getattr(self, '_featureJob', None)
            or getattr(self, '_fidelityPainted', False)
            or getattr(self, '_liveDeviationPending', False)
            or getattr(self, '_volumeLegend', None) is not None
            or getattr(self, '_layersGrownLegend', None) is not None
            or views is not None and views.hasMarks())

    def nativeMeasurementRefusal(self, report) -> str:
        """Plan 41 GN23. ``''`` when a stored measurement is of the native
        Gmsh file on screen, else why it is not drawn over it.

        A stored deviation field or feature record is keyed by the labels of
        one mesh; the native task records the digest of the file it measured,
        and only that file is painted.
        """
        mesh = getattr(self, '_meshManager', None)
        getter = getattr(mesh, 'nativePath', None)
        if getter is None or getter() is None:
            return ''
        recorded = str((report or {}).get('native_mesh_digest') or '')
        if recorded and recorded == mesh.nativeDigest():
            return ''
        if recorded:
            return self.tr(
                'This measurement is of another Gmsh mesh than the one on '
                'screen (the mesh was meshed again, or another file is '
                'open). Run the native mesh fidelity task again.')
        return self.tr(
            'This stored measurement does not say which Gmsh mesh it is of, '
            'so it is not drawn over the one on screen. Run the native mesh '
            'fidelity task again.')

    def caseOverlayRefusal(self) -> str:
        """Why a case-root overlay must not be drawn over what is on screen.

        CP-09 item 8, and the honest half of the CP-02 seam. `checkMesh
        -writeSets` writes cell *indices* into `constant/polyMesh`, and the
        viewport may be showing a native `.msh` from a run directory -- a
        refused Gmsh candidate, drawn straight from the mesher's own file.
        Those indices address a different mesh, so painting them there colours
        arbitrary cells and calls them failures.

        CP-05 owns binding a run id into the QA report; until it lands the
        report carries a *task* id and no artifact id, so this cannot check
        identity. It checks the one thing it can see: whether the artifact on
        screen is the published case at all.
        """
        mesh = getattr(self, '_meshManager', None)
        getter = getattr(mesh, 'nativePath', None)
        if getter is None or getter() is None:
            return ''
        return self.tr(
            'The viewport is showing the mesh file this run wrote, and the '
            'mesh check wrote its cell sets against the published case. The '
            'cell numbers do not mean the same thing in both, so they are '
            'not drawn here. Accept this result to inspect its failed cells.')

    def _caseMeshOnScreen(self) -> bool:
        """The viewport shows, or will show, the case's own polyMesh, not a
        native mesh file whose cell numbers the sets do not address."""
        manager = getattr(self, '_meshManager', None)
        getter = getattr(manager, 'nativePath', None)
        return getter is None or getter() is None

    def _noFailedSetsReason(self) -> str:
        manager = getattr(self, '_meshManager', None)
        getter = getattr(manager, 'nativePath', None)
        if getter is not None and getter() is not None:
            return self.tr('The quality gate has named no offending elements '
                           'of this Gmsh mesh')
        return self.tr('No mesh check has written a failed-cell set yet')

    # -- Plan 41 GN23 (FM-04): named selections of elements ---------------- #

    SELECTION_PREFIX = 'selection: '

    def _selectionStore(self):
        """Plan 42 SG14 (D8). Where saved selections are kept: beside the
        native mesh on screen, else in the case of the mesh read from it."""
        manager = getattr(self, '_meshManager', None)
        getter = getattr(manager, 'nativeStoreRoot', None)
        root = getter() if callable(getter) else None
        if root is None:
            case = getattr(manager, 'caseRoot', None)
            root = case() if callable(case) else None
        return root

    def _meshIdentity(self) -> dict:
        getter = getattr(getattr(self, '_meshManager', None),
                         'meshIdentity', None)
        return getter() if callable(getter) else {}

    def refreshElementSelections(self) -> None:
        from foammesh.core.gmsh import named_selections
        store = self._selectionStore()
        here = MainWindow._meshIdentity(self)
        marked = {}
        for name, record in (named_selections.load(store).items()
                             if store else ()):
            if record.get('kind') == named_selections.ELEMENT:
                marked[name] = named_selections.origin_notice(record, here)
        self._meshQualityTab.set_selections(sorted(marked), marked)

    def _saveElementSelection(self, name, tags) -> None:
        from foammesh.core.gmsh import named_selections
        store = self._selectionStore()
        if store is None:
            self.statusBar().showMessage(self.tr(
                'Selections are kept with the project; load a mesh '
                'first.'), 6000)
            return
        try:
            named_selections.save(store, name, elements=tags,
                                  mesh=MainWindow._meshIdentity(self))
        except named_selections.SelectionError as error:
            self.statusBar().showMessage(
                self.tr('Not saved: {0}.').format(error), 6000)
            return
        self.refreshElementSelections()
        self.statusBar().showMessage(self.tr(
            'Saved "{0}": {1:,} cells.').format(str(name).strip(), len(tags)),
            6000)

    def _showElementSelection(self, name) -> None:
        sets = MainWindow._failedSets(self)
        key = self.SELECTION_PREFIX + str(name)
        cells = sets.get(key)
        tool = self._renderingTool
        from foammesh.core.gmsh import named_selections
        store = self._selectionStore()
        record = (named_selections.load(store).get(str(name), {})
                  if store else {})
        notice = named_selections.origin_notice(
            record, MainWindow._meshIdentity(self))
        if not cells:
            # WALK-2 (SG14). A selection made on the other engine's mesh can
            # number past every cell here; the note is why it found none.
            self.statusBar().showMessage(self.tr(
                '"{0}" has no cells in the mesh on screen.').format(name)
                + (' ' + self.tr(notice) if notice else ''), 10000)
            return
        self._meshManager.showFailedCells(list(cells), key)
        tool.setInspectionActive('failedCells', True)
        tool.setFailedCellSetShown(key)
        self.statusBar().showMessage(
            self.tr('{0}: {1:,} cells.').format(key, len(cells))
            + (' ' + self.tr(notice) if notice else ''), 10000)

    def _deleteElementSelection(self, name) -> None:
        from foammesh.core.gmsh import named_selections
        store = self._selectionStore()
        if store is not None:
            named_selections.delete(store, name)
        self.refreshElementSelections()

    def failedCellSetNames(self) -> list:
        return list(MainWindow._failedSets(self))

    def _failedSets(self) -> dict:
        """``{set name: cell positions}`` the failed-cells button steps
        through: checkMesh's written sets, or for a native Gmsh mesh the
        elements the quality gate named as offending, one set per measure."""
        manager = getattr(self, '_meshManager', None)
        getter = getattr(manager, 'nativePath', None)
        native = getter is not None and getter() is not None
        strip = getattr(self, '_verdictStrip', None)
        rows = ((getattr(strip, 'verdict', None) or {}).get('offending') or ()
                if native else ())
        by_measure: dict = {}
        for row in rows:
            if isinstance(row, dict) and row.get('tag') is not None:
                by_measure.setdefault(
                    str(row.get('measure') or 'quality'), []).append(
                        int(row['tag']))
        found = (dict(MainWindow._checkedCellSets(self))
                 if not native else {})
        for measure, tags in by_measure.items():
            cells = manager.nativeCellsForTags(tags)
            if cells:
                found[self.tr('{0} below the limit').format(measure)] = cells
        store = MainWindow._selectionStore(self)
        if store is not None:
            from foammesh.core.gmsh import named_selections
            for name, record in sorted(named_selections.load(store).items()):
                if record.get('kind') != named_selections.ELEMENT:
                    continue
                cells = manager.cellsForElements(record.get('elements', ()))
                if cells:
                    found[MainWindow.SELECTION_PREFIX + name] = cells
        return found

    def _keepFailedCellSets(self, cell_sets, case_path) -> None:
        """What a check wrote of the mesh now in *case_path*. Its list is
        shown from the first set on."""
        self._lastFailedCellSets = cell_sets
        self._failedCellSetsOf = (case_path, mesh_stamp(case_path))
        self._failedCellSetIndex = -1

    def _checkedCellSets(self) -> dict:
        """DP-8040. The sets of the last check, while its mesh is the one in
        the case: they are cell numbers, and name other cells of another."""
        sets = getattr(self, '_lastFailedCellSets', None) or {}
        of = getattr(self, '_failedCellSetsOf', None)
        if not sets or (of is not None and mesh_stamp(of[0]) != of[1]):
            return {}
        return sets

    def _showFailedCellsFromViewport(self):
        """Step to the next failed-cell set, rather than only ever the first.

        MEASURED: this took `next(iter(sets))` and stopped. checkMesh routinely
        writes several -- skewFaces, nonOrthoFaces, wrongOrientedFaces -- and
        the toolbar could reach exactly one of them, chosen by dictionary
        order, with nothing on screen saying the others existed.

        VIEW-03 and VIEW-04. Stepping wrapped round to the first set, so the
        overlay had no off state at all; the press after the last set now
        takes it off, the menu names every set and carries an `Off` entry of
        its own, and a request that is refused or finds nothing leaves the
        control dark rather than lit over an unchanged picture.
        """
        tool = self._renderingTool
        requested = tool.requestedFailedCellSet()
        sets = MainWindow._failedSets(self)
        names = list(sets or ())
        # Off: asked for by name from the menu, or reached by stepping past
        # the last set. Wrapping to the first set again meant the only exit
        # from the overlay was reloading the mesh.
        # DP-9067. A second press takes the overlay off, as on the other
        # switches; another set is picked from the button's menu.
        shown = getattr(self, '_failedCellSetIndex', -1) >= 0
        if requested == '' or (requested is None and shown):
            if self._meshManager is not None:
                self._meshManager.clearFailedCells()
            self._failedCellSetIndex = -1
            tool.setInspectionActive('failedCells', False)
            self.statusBar().showMessage(self.tr('Failed cells hidden.'), 4000)
            return
        if not sets:
            tool.setInspectionActive('failedCells', False)
            # checkMesh's sets index the polyMesh; with a native mesh on
            # screen they are refused in words, not silently dropped.
            case_sets = MainWindow._checkedCellSets(self)
            text = (self.caseOverlayRefusal() if case_sets
                    else MainWindow._noFailedSetsReason(self) + '.')
            self.statusBar().showMessage(text, 6000)
            return
        refusal = ('' if getattr(self._meshManager, 'nativePath', None)
                   and self._meshManager.nativePath() is not None
                   else self.caseOverlayRefusal())
        if refusal:
            tool.setInspectionActive('failedCells', False)
            self.statusBar().showMessage(refusal, 12000)
            return
        index = names.index(requested) if requested in names else 0
        self._failedCellSetIndex = index
        name = names[index]
        ids = list(sets[name])
        self._meshManager.showFailedCells(ids, name)
        tool.setInspectionActive('failedCells', True)
        tool.setFailedCellSetShown(name)
        position = '' if len(names) <= 1 else self.tr(
            '  ({0} of {1} sets — the button\'s menu lists the others)'
        ).format(index + 1, len(names))
        self.statusBar().showMessage(
            self.tr('{0}: {1:,} cells.').format(name, len(ids)) + position,
            10000)

    # -- the snapshot popover (Plan 43 LY15) -------------------------------- #

    def showSnapshot(self, *_args):
        """Open the Snapshot popover under the camera button."""
        from .snapshot_popover import SnapshotPopover

        view = self._ui.renderingView
        popover = getattr(self, '_snapshotPopover', None)
        if popover is None:
            popover = make(SnapshotPopover, self)
            popover.saveRequested.connect(self._saveWhenDrawn)
            popover.copyRequested.connect(self._copyWhenDrawn)
            self._snapshotPopover = popover
        popover.attach(view)
        root = self._captureManager.caseRoot()
        popover.setCaseFolder(self._captureManager.folderText(),
                              captures_dir(root) if root else '')
        popover.setSuggestedName(self._captureManager.suggestedName(
            popover.options().format))
        popover.setNote('')
        # DP-2742. It opens under the camera button that opened it. The
        # clear-area spot (clear-left + 16, top 56) put it at the far left of
        # the viewport under the cell-count chip, away from the button, with
        # its title cut off.
        button = getattr(self._renderingTool, '_captureButton', None)
        if button is not None and button.isVisible():
            popover.showBelow(button, within=self)
            name = getattr(popover, 'nameEdit', None)        # DP-9367
            if name is not None:
                name.setFocus()
            return popover
        clear = self.clearRectOfView()
        if clear is not None and view.isVisible():
            # The button is in the overflow menu: the clear area, as before.
            popover.showInClearArea(view, clear)
            return popover
        popover.showBelow(view, within=self)
        return popover

    def _saveWhenDrawn(self):
        self._pictureWhenDrawn(self._snapshotSave)

    def _copyWhenDrawn(self):
        self._pictureWhenDrawn(self._snapshotCopy)

    def _pictureWhenDrawn(self, take):
        """DP-8712. *take* the picture as it was asked for, once every part
        of the view is drawn."""
        options = self._snapshotPopover.options()
        if being_drawn.busy():
            self._snapshotPopover.setNote(self.tr(
                'The picture is taken as soon as the view is drawn.'))
        being_drawn.when_drawn(lambda: take(options), ties_of(self).own)

    def _snapshotSave(self, options=None):
        popover = self._snapshotPopover
        options = options or popover.options()
        self.snapshotFlash().clear()
        from foammesh.rendering import label_pass

        # DP-2741: the PNG is encoded and written on a worker thread; the
        # GUI held 0.22 s of a 0.71 s Save writing a 2x picture. DP-8740: so
        # is a drawing, which held it 10 s at 200,000 faces.
        with label_pass.deferred_writes() as pending:
            path = self._captureManager.snapshot(options)
        message = self._captureManager.snapshotMessage
        if path is None:
            pending.drop()
            popover.setNote(message)
            self.statusBar().showMessage(message, 8000)
            return None
        writer = pending.start()
        popover.hide()
        self._flashViewport()
        in_the_case = options.directory is None
        if writer is not None:
            self.statusBar().showMessage(
                self.tr('Saving {0}…').format(Path(path).name))
            self._snapshotWritten(writer, path, message, in_the_case)
            return path
        self.statusBar().showMessage(message, 10000)
        if in_the_case:
            self.showCaptures()
        return path

    def _snapshotWritten(self, writer, path, message, in_the_case):
        """Say *message*, and open the Captures page (its thumbnail reads the
        file), once *writer* has put the file down; on a later turn of the
        event loop. DP-8124: or say why there is no file."""
        from .capture_manager import not_written

        root = self._captureManager.caseRoot()

        def check():
            if writer.is_alive():
                later(self, 30, check)
                return
            problem = not_written(path, writer)
            self.statusBar().showMessage(problem or message,
                                         15000 if problem else 10000)
            if in_the_case and not problem \
                    and self._captureManager.caseRoot() == root:
                self.showCaptures()
        later(self, 0, check)

    def _snapshotCopy(self, options=None):
        from .view_capture import COPY_SCALE, copyView
        from foammesh.core import snapshot as snapshot_core

        popover = self._snapshotPopover
        options = (options or popover.options()).normalised()
        self.snapshotFlash().clear()
        scale = options.scale if snapshot_core.is_raster(options.format) \
            else COPY_SCALE
        image = compose(
            copyView, self._ui.renderingView, scale=scale,
            transparent=bool(options.includes.get('transparent')),
            overlay=options.overlay, includes=dict(options.includes))
        if image is None:
            self.statusBar().showMessage(self.tr(
                'The viewport is not drawing, so there is nothing to copy.'), 6000)
            return None
        popover.hide()
        self._flashViewport()
        self.statusBar().showMessage(self.tr(
            'Copied the view to the clipboard ({0} × {1}).').format(
                image.width(), image.height()), 6000)
        return image

    def snapshotFlash(self):
        """The VTK-drawn flash over the view (Plan 44 MF22), made on first use."""
        from .snapshot_flash import SnapshotFlash

        flash = getattr(self, '_snapshotFlash', None)
        if flash is None:
            flash = SnapshotFlash(self._ui.renderingView, self)
            self._snapshotFlash = flash
        return flash

    def _flashViewport(self) -> bool:
        """A white veil over the view fading .75 -> 0 in 450 ms: the picture
        was taken. Drawn by VTK, because the native viewport paints over a
        plain widget. Skipped under reduced motion or a render hold."""
        return self.snapshotFlash().fire()

    def captureViewport(self, *, scale: int = 2):
        """Write a PNG plus its view record into the case, with no dialog."""
        if self._meshManager is None and self._geometryManager is None:
            self.statusBar().showMessage(
                self.tr('Open a case before capturing the viewport.'), 5000)
            return None
        path = self._captureManager.capture(scale=scale)
        if path is None:
            self.statusBar().showMessage(
                self.tr('Open a case before capturing the viewport.'), 5000)
            return None
        self.statusBar().showMessage(
            self.tr('Captured {0}').format(path.name), 6000)
        # The capture is only useful if the user can see it. This used to
        # refresh the tab when one happened to be open and do nothing at all
        # otherwise, so the first capture of a session looked like a no-op.
        self.showCaptures()
        return path

    def _showCaptureGallery(self):
        """The gallery button, which has to answer even when nothing moves.

        DP-353. `Open the capture gallery` was wired straight at
        `showCaptures`, whose whole effect is to bring the Captures page up in
        the output panel. Press it while that page is already up -- which is
        the state every capture leaves behind, because taking one opens it --
        and the window neither redraws nor says anything. An enabled control
        that answers a press with nothing at all is indistinguishable from a
        broken one. So the press names what it opened and how much is in it.
        """
        page = self.showCaptures()
        if page is None:
            self.statusBar().showMessage(
                self.tr('Open a case before opening the capture gallery.'),
                5000)
            return None
        MainWindow._bringOutputUp(self)
        count = len(self._captureManager.captures())
        self.statusBar().showMessage(
            self.tr('Captures: {0} saved for this case.').format(count)
            if count else
            self.tr('Captures: none yet — press Capture to save the view.'),
            6000)
        return page

    def showCaptures(self):
        page = self._outputTabs.show(
            'captures', self.tr('Captures'), CapturesPage)
        if page is None:
            return None
        # A page that was never connected has nothing to disconnect, and
        # PySide6 says so with a RuntimeWarning rather than an error.
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', RuntimeWarning)
            try:
                page.restoreRequested.disconnect()
                page.deleteRequested.disconnect()
            except (RuntimeError, TypeError):
                pass
        page.restoreRequested.connect(self._restoreCapture)
        page.deleteRequested.connect(self._deleteCapture)
        root = self._captureManager.caseRoot()
        if root is not None:
            page.setCaptures(
                self._captureManager.captures(), captures_dir(root),
                self._captureManager.meshFingerprint())
        return page

    def _restoreCapture(self, record):
        if self._captureManager.restore(record):
            self._renderingTool.updateHistoryButtons()
            self.statusBar().showMessage(
                self.tr('View restored from the capture.'), 5000)

    def _deleteCapture(self, record):
        root = self._captureManager.caseRoot()
        if root is None:
            return
        delete_capture(root, record.image)
        self.showCaptures()

    @staticmethod
    def _selectConsole(window):
        """Route legacy job call sites to the Region C Console tab."""
        if hasattr(window, 'showOutputTab'):
            window.showOutputTab('console')
            return
        console = getattr(window, '_consoleView', None)
        toggle = getattr(console, 'toggleViewAction', None)
        if toggle is not None:
            toggle().setChecked(True)

    @staticmethod
    def _sayInConsole(window, text) -> None:
        """A sentence of the app's own: its lengths in the project's unit.
        What a tool writes goes to ``_appendConsole`` as it stands."""
        MainWindow._appendConsole(window, display_unit.in_text(text))

    @staticmethod
    def _appendConsole(window, text: str):
        console = getattr(window, '_consoleView', None)
        if console is None:
            return
        target = console
        if not hasattr(target, 'append') and hasattr(target, 'widget'):
            target = target.widget()
        append = getattr(target, 'append', None)
        if append is not None:
            append(text)

    def showEffectiveSetup(self, payload: dict):
        """Show immutable runtime-derived setup in one keyed Region C tab."""
        from .output_pages import EffectiveSetupPage
        page = self._outputTabs.show(
            'effective_setup', self.tr('Effective meshing setup'),
            lambda: EffectiveSetupPage(payload, self._ui.regionCTabHost),
            replace=True)               # DP-8387: the setup as it is now
        MainWindow._bringOutputUp(self)
        return page

    def showEffectiveEnginePlan(self, payload: dict):
        from .output_pages import JsonOutputPage
        page = self._outputTabs.show(
            'effective_engine_plan', self.tr('Effective mesher plan'),
            lambda: JsonOutputPage(
                self.tr('Frozen mesher plan'), payload,
                self._ui.regionCTabHost), replace=True)             # DP-8387
        MainWindow._bringOutputUp(self)
        return page

    def setScaleNote(self, note):
        """Let the current step page annotate the viewport scale readout."""
        self._renderingTool.setScaleNote(note)

    def _dropScaleNoteOffItsPage(self, step):
        """The base-cell clause belongs to the page that computes it.

        DP-106. the legacy base-grid page's `hide` cleared the note, and the note was still
        seen on frames of a Gmsh run -- a route that has no base grid and
        never will -- which means at least one way of leaving that page does
        not go through `hide`. Rather than hunt for it, the note is dropped
        whenever the displayed step is not the one that owns it, so no route
        out of the page can strand it.
        """
        if step is not Step.BASE_GRID:
            self._renderingTool.setScaleNote('')

    @property
    def displayControl(self):
        return self._displayControl

    @property
    def viewportOverlay(self):
        """Plan 42 SG9. The card and Parts list over the viewport."""
        return self._viewportOverlay

    @property
    def geometryManager(self) -> GeometryManager:
        return self._geometryManager

    @property
    def meshManager(self):
        return self._meshManager

    _DROP_SUFFIXES = ('.foamcad', '.stl', '.obj', '.step', '.stp', '.iges',
                      '.igs', '.brep')

    @staticmethod
    def droppedGeometryFiles(mime):
        """The geometry files a drag carries, in the order dragged."""
        if mime is None or not mime.hasUrls():
            return []
        found = []
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.suffix.lower() in MainWindow._DROP_SUFFIXES:
                found.append(path)
        return found

    def dragEnterEvent(self, event):
        if MainWindow.droppedGeometryFiles(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event):
        files = MainWindow.droppedGeometryFiles(event.mimeData())
        if not files:
            event.ignore()
            return
        event.acceptProposedAction()
        # Out of the event handler: the import runs, and may ask, on the loop.
        later(self, 0, lambda: self._importDropped(files))

    @qasync.asyncSlot()
    async def _importDropped(self, files):
        """Import dropped model files as the Import dialog's OK would."""
        model = foamcad_among(files)
        if model is not None:
            # A FoamCAD model is loaded on its own, and its load decides
            # which case it goes into: no case is started for it here.
            await self.receiveFoamCad(model, leftOut=len(files) - 1)
            return
        if app.project is None and not await self._startScratchCase(
                files[0].stem):
            return
        try:
            await self._stepManager.importGeometryFiles(files)
        except (OSError, RuntimeError, ValueError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('Geometry import error'), str(error))

    @qasync.asyncSlot()
    async def receiveFoamCad(self, path, route=None, leftOut=0):
        """Load a FoamCAD model (``.foamcad``) into this window.

        The one door for it: File → Import, a drop on the window, the Gmsh
        import panel, ``FoamMesh.exe --import <file>`` and a second process
        handing its file to this window all come through here. Loading the
        file is the apply: nothing is asked before it. ``route`` is the
        mesher to load it for (``gmsh`` or ``snappy``); left out, the load
        chooses. ``leftOut`` is how many other files were chosen or dropped
        with it; a FoamCAD model is loaded on its own, and the status line
        says they were not imported.

        Calling it starts the load and returns its task, which a caller on
        the loop can await: True when the model was applied.
        """
        self._bringToFront()
        MainWindow._closeGetStarted(self)
        opening = self.__dict__.pop('_startupOpening', None)
        if asyncio.isfuture(opening) and not opening.done():
            # Started with a case and a model: the case is open first.
            await asyncio.wait([opening])
        refused = case_coming.refusal(self, path)
        if refused is not None:                                 # DP-8547
            MainWindow._sayStillComing(self, refused)
            return False
        from foammesh.view import foamcad_receive
        try:
            applied = await foamcad_receive.receive_foamcad(
                self, Path(path), route=route)
        except (OSError, RuntimeError, ValueError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('FoamCAD model'), str(error))
            return False
        if applied and leftOut:
            self.statusBar().showMessage(self.tr(
                'The FoamCAD model was loaded on its own; the other files '
                'chosen with it were not imported.'), 12000)
        return bool(applied)

    @qasync.asyncSlot()
    async def receiveFoamMeshFile(self, path):
        """Open a ``.foammesh`` given to this window (DP-6970).

        A double-click on a ``.foammesh`` while this window runs: the later
        start hands the path over and exits. What the file is decides
        (``classify_open_target``), as File → Open decides: a project file
        is opened, and a mesh-only file of an earlier build becomes a new
        untitled case with its mesh (DP-7036).

        Calling it starts the work and returns its task: True when the file
        was opened.
        """
        self._bringToFront()
        MainWindow._closeGetStarted(self)
        path = Path(path)
        coming = case_coming.under_way(self)
        if coming is not None and coming.is_file(path):         # DP-8547
            MainWindow._sayStillComing(self, coming.refuse(path))
            return False
        opening = self.__dict__.pop('_startupOpening', None)
        if asyncio.isfuture(opening) and not opening.done():
            await asyncio.wait([opening])
        from foammesh.core.case import project_files
        # DP-7472. A file on a share is asked about off the window's thread.
        target = await asyncio.to_thread(
            project_files.classify_open_target, path)
        opened = await MainWindow._openChosen(self, path)
        if target.kind == 'handoff':
            return bool(opened)
        if target.kind != 'project_file' or app.project is None:
            return False
        session = project_files.session_for(path)
        return (session is not None and Path(app.project.path).resolve()
                == Path(session.working).resolve())

    def _bringToFront(self):
        """Put this window in front of the others, restored if minimised."""
        if self.isMinimized():
            self.setWindowState(
                self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event):
        MainWindow._closeGetStarted(self)
        if not self._readyToQuit:
            if app.project is None and not (
                    case_coming.under_way(self) and _closeLoopIsRunning()):
                # DP-6762. With no case open the close has nothing to save
                # and nothing to ask, so it is done here and now, as
                # `_closeProject(toQuit=True)` would do it. Handing it to a
                # task instead let `QApplication.quit()` (a scripted walk's
                # last line, or any quit that closes the windows) stop the
                # loop before the task ran: "loop ... is not the running
                # loop" and "coroutine '_closeProject' was never awaited".
                self._readyToQuit = True
            elif _closeLoopIsRunning():
                self._closeTriggered.emit(True)
                event.ignore()
                return
            else:
                # DP-6762. A case is open and no event loop runs to ask its
                # questions: a task scheduled now would never run. The case
                # is not let go without the person's answer, so the window
                # stays open, and says why in the log.
                logger.warning(
                    'Close ignored: a case is open and the event loop is '
                    'not running, so its save questions cannot be asked.')
                event.ignore()
                return

        # DP-2100.  A second close of a window that has already been taken down
        # (a test, or a shutdown path that closes twice) must not walk the
        # dock layout again: its floating containers are queued for deletion
        # and reading their screen is an access violation.
        if getattr(self, '_teardownDone', False):
            super().closeEvent(event)
            return
        self._teardownDone = True
        if getattr(self, '_hostState', None) is not None:
            self._hostState.close()

        MainWindow.rememberGeometry(self.geometry())
        # Hidden panes report no width; put them back before the split is read.
        self._ui.regionCBandController.leave_focus()
        for unsubscribe in getattr(self, '_bandUnsubscribes', ()):
            unsubscribe()
        self._bandUnsubscribes = []
        if getattr(self, '_jobAttention', None) is not None:
            self._jobAttention.unsubscribe()
        sizes = (
            self._ui.regionSplitter.sizes()
            if layout_worth_recording(
                self._regionSplitterUserMoved, self._savedRegionSizes)
            else None)
        getattr(app.settings, 'updateThreeRegionLayout', lambda **_kw: None)(
            sizes=sizes, active_output=self._outputTabs.key_for_current())
        getattr(app.settings, 'updateDockLayout', lambda _r: None)(
            self._dockLayout.snapshot())
        self._dockLayout.dispose()
        if self._jobStateUnsubscribe is not None:
            self._jobStateUnsubscribe()
            self._jobStateUnsubscribe = None
        if self._stepLockUnsubscribe is not None:
            self._stepLockUnsubscribe()
            self._stepLockUnsubscribe = None
        if self._runStateUnsubscribe is not None:
            self._runStateUnsubscribe()
            self._runStateUnsubscribe = None
        if self._capabilityStateUnsubscribe is not None:
            self._capabilityStateUnsubscribe()
            self._capabilityStateUnsubscribe = None
        # DP-7967. And everything else it hears or has asked to be called for,
        # the timers of its pages included.
        ties_of(self).leave()
        if '_ties' in self.__dict__:
            for timer in self.findChildren(QTimer):
                timer.stop()
        self._jobProgress.shutdown()
        if self._wslHealthBar is not None:
            self._wslHealthBar.dispose()
            self._wslHealthBar = None
        client = getattr(app, 'facadeClient', None)
        if isinstance(getattr(client, 'retry_prompt', None), RetryPrompt):
            client.retry_prompt = None
        if isinstance(getattr(client, 'takeover_prompt', None),
                      TakeoverPrompt):
            client.takeover_prompt = None
        # A finished export window nobody dismissed stayed on screen after
        # this window had closed (the guided walks, 2026-10-11).
        closeProgressWindowsOf(self)
        # DP-2745. Nothing draws presentation ops once the window is gone.
        setRenderer = getattr(app, 'setPresentationRenderer', None)
        if callable(setRenderer):
            setRenderer(None)

        super().closeEvent(event)

    def _applyRegionSizes(self, total_width: int | None = None):
        """Re-apply the A/B/C split, asking the outline what width it needs.

        DP-134. A drag of the handle still wins: once the user has moved it,
        the current sizes are what get re-applied and the outline's request is
        only a starting point it no longer gets to change.
        """
        if not hasattr(self, '_threeRegionShell'):
            return
        band = getattr(self._ui, 'regionCBandController', None)
        if band is not None and band.in_focus_mode:
            return
        if total_width is None:
            total_width = max(self.width(), 1280)
        sizes = self._ui.regionSplitter.sizes()
        saved = (sizes if self._regionSplitterUserMoved and len(sizes) == 3
                 else self._savedRegionSizes)
        navigation = getattr(self, '_navigationView', None)
        # Plan 43 LY2. The outline dock is retired, so no pane waits for room.
        wanted = (navigation.wantedPaneWidth() if navigation is not None
                  and not self._dockLayout.isRetired(OUTLINE_DOCK) else None)
        if (saved is not None and wanted and not self._regionSplitterUserMoved
                and len(saved) == 3 and saved[0] < wanted):
            # Plan 40 UXB4 (#8). A width restored from an earlier session is
            # not one dragged in this one: MEASURED, a saved 190 px kept
            # "4. Domai... region" clipped at 1280 px for ever. The outline's
            # own width is the floor; the settings column gives it up.
            give = wanted - saved[0]
            saved = [wanted, max(saved[1] - give, 0), saved[2]]
        page_column = getattr(self._ui, 'regionBPageColumn', None)
        b_wanted = page_column.wantedWidth() if page_column is not None else None
        sheet = getattr(self, '_settingsSheet', None)
        # Plan 45 I. The sheet sets the three widths itself (it owns the
        # middle one), so the shell only measures when there is a sheet.
        sizes = self._threeRegionShell.apply_sizes(
            total_width, saved, wanted, b_wanted, commit=sheet is None)
        if sheet is not None:
            sheet.apply_to_sizes(sizes)

    def resizeEvent(self, event):
        """Clamp the permanent regions while leaving user-adjusted A/B intact."""
        if not hasattr(self, '_threeRegionShell'):
            super().resizeEvent(event)
            return
        self._applyRegionSizes(event.size().width())
        self._ui.regionAHost.setProperty(
            'compactMode', event.size().width() < 1000)
        super().resizeEvent(event)

    def focusNextPrevChild(self, next_):                  # noqa: N802
        """DP-9361. Tab walks the page's fields, Back and the main button,
        then the other panels, the 3D view last: from it Tab goes to the
        page's first field."""
        held = self.focusWidget()
        # A widget that is going away leaves the focus to Qt.
        if held is not None and held.isVisible():
            stops = self._tabStops()
            if held in stops:
                step = 1 if next_ else -1
                stops[(stops.index(held) + step) % len(stops)].setFocus(
                    Qt.FocusReason.TabFocusReason if next_
                    else Qt.FocusReason.BacktabFocusReason)
                return True
        return super().focusNextPrevChild(next_)

    def _tabStops(self) -> list:
        """What Tab stops at, in order. Read off where the widgets stand, not
        Qt's chain: a page builds its fields after the panels around it."""
        column = getattr(self._ui, 'regionBPageColumn', None)
        if column is None:
            return []
        buttons = [self._ui.wizardBackButton, self._ui.wizardProceedButton]
        view = getattr(self._ui.renderingView, '_widget', None)
        fields, rest = [], []
        for widget in self.findChildren(QWidget):
            if (not widget.focusPolicy() & Qt.FocusPolicy.TabFocus
                    or widget.focusProxy() is not None
                    or widget.window() is not self
                    or not widget.isVisible() or not widget.isEnabled()
                    or widget in buttons or widget == view):
                continue
            # The sheet's own head and Help buttons are not fields.
            if (column.isAncestorOf(widget) and not widget.objectName()
                    .startswith(('sheet', 'taskMoreMenu', 'helpPaneToggle'))):
                fields.append(widget)
            else:
                rest.append(widget)

        def place(widget):
            point = widget.mapTo(self, QPoint(0, 0))
            return point.y(), point.x()

        stops = [*sorted(fields, key=place),
                 *(button for button in buttons
                   if button.isVisible() and button.isEnabled()),
                 *sorted(rest, key=place)]
        if isinstance(view, QWidget) and view.isVisible():
            stops.append(view)
        return stops

    def changeEvent(self, event):
        if event.type() == QEvent.Type.LanguageChange:
            self._ui.retranslateUi(self)
            self._stepManager.retranslatePages()
            self._updateMenuStates()
        elif event.type() == QEvent.Type.WindowStateChange:
            self._syncSizeGrip()

        super().changeEvent(event)

    async def start(self, initial_case=None):
        # Before the window shows: the empty column never flashes up.
        self._startedOnce = True
        MainWindow._arrangeForCase(self)
        self.show()
        self._clear()
        self._updateMenuStates()
        self._pruneStaleScratchCases()
        MainWindow._removeClosedWorkingFolders(initial_case)
        self.statusBar().showMessage(self.tr('Open a case or create a new case to begin.'))
        # Work left in a working folder by a crash is offered when that file
        # is opened, never at the start (user, 2026-12-11).
        if initial_case is not None:
            # The window is intentionally visible before an optional case is
            # inspected.  A bad path therefore leaves a usable empty shell.
            # _openProject is an @asyncSlot: calling it schedules the task
            # itself and returns that Task. Wrapping it in create_task raises
            # TypeError ("a coroutine was expected"), which silently broke
            # every `foammesh <case>` launch.
            # DP-6480. The local API starts while this open is still under
            # way (its journal is set up on a worker); its case routes wait
            # from now until the open has settled, so a client that pairs
            # finds the case the window was started on.
            hold = getattr(getattr(app, 'facade', None),
                           'hold_while_opening', None)
            if hold is not None:
                self._releaseStartupOpen = hold()
            # DP-6590: an open that fails says "the last case".
            self._startupCasePath = str(initial_case)
            opening = self._openChosenSlot(str(initial_case))
            # A FoamCAD model given at the same start waits for this open.
            self._startupOpening = opening
            release = self.__dict__.get('_releaseStartupOpen')
            if release is not None and hasattr(opening, 'add_done_callback'):
                opening.add_done_callback(lambda _done: release())

    def _setupShortcuts(self):
        self._ui.actionNew.setShortcut('Ctrl+N')
        self._ui.actionOpen.setShortcut('Ctrl+O')
        self._ui.actionSave.setShortcut('Ctrl+S')
        self._ui.actionSaveProjectAs.setShortcut('Ctrl+Shift+S')
        # DP-755. Ctrl+W and Ctrl+Y are what other applications use; the
        # keys this window had before stay, so no one's habit breaks.
        self._ui.actionClose.setShortcuts([QKeySequence('Ctrl+W'), QKeySequence('Ctrl+E')])
        self._ui.actionExit.setShortcut('Ctrl+Q')
        self._ui.actionUndo.setShortcut('Ctrl+Z')
        self._ui.actionRedo.setShortcuts([QKeySequence('Ctrl+Shift+Z'), QKeySequence('Ctrl+Y')])
        # The viewport owns Ctrl+Shift+F. The menu entry shows that key so it
        # can be found, and is scoped to the menu so it is never a second
        # window-wide binding of it.
        self._ui.actionViewZoomSelection.setShortcut(QKeySequence(RenderingTool.ZOOM_SELECTION_SHORTCUT))
        self._ui.actionViewZoomSelection.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        # DP-759. The key every desktop platform uses for its preferences.
        self._ui.actionPreferences.setShortcut(QKeySequence('Ctrl+,'))
        # Plan 40 UXE1. Every key above belongs to the shortcut registry, which
        # applies the user's own keys over these defaults.
        for command_id, action in (
                ('file.new', self._ui.actionNew),
                ('file.open', self._ui.actionOpen),
                ('file.save', self._ui.actionSave),
                ('file.saveAs', self._ui.actionSaveProjectAs),
                ('file.close', self._ui.actionClose),
                ('file.exit', self._ui.actionExit),
                ('edit.undo', self._ui.actionUndo),
                ('edit.redo', self._ui.actionRedo),
                ('viewport.zoomSelection', self._ui.actionViewZoomSelection),
                ('file.preferences', self._ui.actionPreferences)):
            adoptShortcut(command_id, action)

    def _applyVtkTheme(self, _name):
        self._applyThemedIcons()
        if app.themeManager is not None and app.themeManager.tokens is not None:
            tokens = app.themeManager.tokens
            self._ui.renderingView.applyTheme(tokens)
            if hasattr(self, '_renderingTool'):
                self._renderingTool.applyTheme(tokens)
            if hasattr(self, '_displayControl'):
                self._displayControl.applyTheme(tokens)
            if getattr(self, '_geometryManager', None) is not None:
                self._geometryManager.applyTheme(tokens)
            if getattr(self, '_meshManager', None) is not None:
                self._meshManager.applyTheme(tokens)
        if getattr(self, '_meshManager', None) is not None:
            self._meshManager.rethemeFailedCells()
        self._syncTitleBarTheme()

    def _applyThemedIcons(self):
        """Repaint SVG toolbar icons after each runtime palette change."""
        # One drawing language across the whole viewport toolbar. The buttons
        # used to borrow from three different icon sets -- imported artwork at
        # mixed stroke weights plus two general-purpose `:/icons` glyphs -- and
        # adding well-formed ones only made the mismatch obvious.
        icons = {
            self._ui.axis: ':/graphicsIcons/originAxes.svg',
            self._ui.cubeAxis: ':/graphicsIcons/cubeAxes.svg',
            self._ui.ruler: ':/graphicsIcons/measure.svg',
            self._ui.perspective: ':/graphicsIcons/projection.svg',
            self._ui.fit: ':/graphicsIcons/fit.svg',
            self._ui.alignAxis: ':/graphicsIcons/alignAxis.svg',
            self._ui.rotate: ':/graphicsIcons/roll.svg',
            self._ui.rotationCenter: ':/graphicsIcons/rotationCenter.svg',
        }
        for widget, path in icons.items():
            widget.setIcon(load_themed_icon(path))
        self._applyAccessibleNames()

    def _applyAccessibleNames(self):
        """U7.4: icon-only controls must expose screen-reader names.

        Covers the viewport toolbar, the cut-plane/slice handles and the
        icon-only page buttons. A live a11y sweep of the real window found the
        latter two groups unnamed, so the check below is enforced by
        tests/unit/test_u7_accessibility.py rather than left to inspection.
        """
        names = {
            self._ui.axis: self.tr('Toggle origin axes'),
            self._ui.cubeAxis: self.tr('Toggle cube axes'),
            self._ui.ruler: self.tr('Measure distance'),
            self._ui.perspective: self.tr('Toggle parallel projection'),
            self._ui.fit: self.tr('Fit view to model'),
            self._ui.alignAxis: self.tr('Align view to nearest axis'),
            self._ui.rotate: self.tr('Roll view 90 degrees'),
            self._ui.rotationCenter: self.tr('Set rotation centre'),
        }
        for widget, name in names.items():
            widget.setAccessibleName(name)
            if not widget.toolTip():
                widget.setToolTip(name)

    def _connectSignalsSlots(self):
        app.renderingToggled.connect(self._setRenderingEnabled)

        # Plan 40 UXD2 (F7a). Ctrl+K finds any action, step or setting by name.
        from foammesh.view.main_window.command_palette import (
            install as installCommandPalette)
        self._commandPalette = installCommandPalette(self)
        # Plan 40 UXE1. The palette's key and the Gmsh route's keys are made
        # elsewhere; they are listed and rebindable all the same.
        palette_key = getattr(self._commandPalette, '_shortcut', None)
        if palette_key is not None:
            adoptShortcut('view.palette', palette_key)
        SHORTCUTS.sweep(self)
        QApplication.instance().focusChanged.connect(self._sweepShortcuts)

        self._consoleAction = self._ui.menuView.addAction(self.tr('&Console'))
        self._consoleAction.setShortcut('Ctrl+Shift+C')
        adoptShortcut('view.console', self._consoleAction)
        self._consoleAction.triggered.connect(
            lambda: self.showOutputTab('console'))
        self._installViewportEffectActions()
        self._buildColourScaleMenu(app)

        self._recentFilesMenu.projectSelected.connect(self._openRecent)
        self._recentFilesMenu.clearRequested.connect(self._clearRecents)
        self._installWelcomePanel()

        self._stepManager.workingStepChanged.connect(self._displayControl.openedStepChanged)
        self._stepManager.displayStepChanged.connect(self._displayControl.currentStepChanged)
        self._stepManager.displayStepChanged.connect(self._dropScaleNoteOffItsPage)

        self._stepManager.batchStarted.connect(self._disableMenubar)
        self._stepManager.batchStopped.connect(self._enableMenubar)
        # DP-5711. Moving to another row saves the case.
        self._stepManager.routeEntered.connect(self._saveAtStepBoundary)
        # DP-8461. And ends the pick the page left open.
        self._stepManager.routeEntered.connect(self._endPickOffItsPage)

        self._closeTriggered.connect(self._closeProject)
        self._bindPolicyActions()

    def _setRenderingEnabled(self, enabled):
        # `app.renderingToggled` outlives the window (as DP-2103's selection
        # service does). A window whose widgets are gone unsubscribes instead
        # of writing into a deleted panel.
        from shiboken6 import isValid
        if not isValid(self) or not isValid(self._ui.displayControl):
            try:
                app.renderingToggled.disconnect(self._setRenderingEnabled)
            except (KeyError, LookupError, RuntimeError, TypeError, ValueError):
                pass
            return
        self._displayControl.setEnabled(enabled)
        if self._geometryManager is None or self._meshManager is None:
            return
        if enabled:
            self._renderingTool.enable()
            self._geometryManager.show()
            if app.workflowResolution.workflow is WorkflowMode.MESH_EXTERNAL:
                spawn(self._meshManager.load(0), what='Loading the mesh')
                return
            # DP-7256. The mesh that was on screen, not the page's: an
            # engine's row has no output time and drew none.
            ties_of(self).own(
                spawn(self._resumeDrawing(), what='Loading the mesh'))
        else:
            self._renderingTool.disable()
            self._geometryManager.hide()
            self._meshManager.pause()

    async def _resumeDrawing(self) -> None:
        """Draw the mesh again that pausing 3D drawing put away."""
        problem = await self._meshManager.resume()
        if problem:
            MainWindow._tellRun(self, problem, failed=True)

    def _bindPolicyActions(self):
        """Bind every shell action once; policy decides whether it may run."""
        # DP-5711. Every policy action carries its reason as a tooltip, and
        # QMenu shows none unless told to: a greyed Save said nothing.
        for menu_name in ('menuFile', 'menuEdit', 'menuMesh'):
            menu = getattr(self._ui, menu_name, None)
            if hasattr(menu, 'setToolTipsVisible'):
                menu.setToolTipsVisible(True)
        self._policyActions = {
            action_id: getattr(self._ui, object_name)
            for action_id, object_name in ACTION_OBJECT_NAMES.items()
        }
        handlers = {
            ActionId.NEW_CASE: self._actionNew,
            ActionId.NEW_SCRATCH_CASE: self._actionNewUntitled,
            ActionId.OPEN_PROJECT: self._actionOpen,
            ActionId.SAVE: self._actionSave,
            ActionId.SAVE_AS: self._actionSaveAs,
            ActionId.SAVE_PROJECT_AS: self._saveProjectAs,
            ActionId.LOAD_GEOMETRY: self._loadGeometry,
            ActionId.LOAD_MESH: self._loadNativeMesh,
            ActionId.CLOSE_PROJECT: self._closeProject,
            ActionId.EXIT: lambda: self.close(),
            ActionId.UNDO: self._undo,
            ActionId.REDO: self._redo,
            ActionId.MESH_INFO: self.showMeshInfo,
            ActionId.MESH_SCALE: lambda: self._runMeshTransformV13('scale'),
            ActionId.MESH_TRANSLATE: lambda: self._runMeshTransformV13('translate'),
            ActionId.MESH_ROTATE: lambda: self._runMeshTransformV13('rotate'),
            ActionId.MESH_QUALITY: self._actionParameters,
            ActionId.MESH_CHECK: self._runMeshCheckDashboard,
            ActionId.MESH_REPAIR: self._runMeshRepair,
            ActionId.MESH_RESTORE: self._restorePreviousMesh,
            ActionId.VIEW_FIT: lambda: self._ui.fit.click(),
            ActionId.VIEW_ZOOM_SELECTION: self._zoomToSelection,
            ActionId.VIEW_AXIS: lambda: self._ui.axis.click(),
            ActionId.VIEW_CUBE_AXIS: lambda: self._ui.cubeAxis.click(),
            ActionId.VIEW_RULER: lambda: self._ui.ruler.click(),
            ActionId.VIEW_PARALLEL_PROJECTION: lambda: self._ui.perspective.click(),
            ActionId.VIEW_ALIGN_AXIS: lambda: self._ui.alignAxis.click(),
            ActionId.VIEW_ROLL: lambda: self._ui.rotate.click(),
            ActionId.VIEW_ROTATION_CENTER: lambda: self._ui.rotationCenter.click(),
            ActionId.PREFERENCES: self._openPreferences,
            ActionId.SETTINGS_MESH_QUALITY: self._actionParameters,
            ActionId.START_WINDOW: self._openStartWindow,
            ActionId.TERMINAL_HERE: self._openTerminalHere,
            ActionId.TUTORIALS: self._openTutorials,
            ActionId.LICENSE: self._openLicense,
            ActionId.ABOUT: self._actionAbout,
            ActionId.RUN_DETAILS: self.showRunDetails,
        }
        if set(handlers) != set(self._policyActions):
            missing = set(self._policyActions) - set(handlers)
            extra = set(handlers) - set(self._policyActions)
            raise RuntimeError(f'invalid shell action registry; missing={missing}, extra={extra}')
        for action_id, handler in handlers.items():
            self._policyActions[action_id].triggered.connect(handler)
        for action_id, button in (
                (ActionId.VIEW_AXIS, self._ui.axis),
                (ActionId.VIEW_CUBE_AXIS, self._ui.cubeAxis),
                (ActionId.VIEW_RULER, self._ui.ruler),
                (ActionId.VIEW_PARALLEL_PROJECTION, self._ui.perspective),
                (ActionId.VIEW_ROTATION_CENTER, self._ui.rotationCenter)):
            action = self._policyActions[action_id]
            action.setChecked(button.isChecked())
            button.toggled.connect(action.setChecked)
        for action in self._policyActions.values():
            description = action.toolTip().strip() or action.text().replace('&', '')
            action.setProperty('foammeshDescription', description)

    def _hasMeshOnDisk(self) -> bool:
        """Is there a complete polyMesh anywhere this case is allowed to keep one?

        R116. MEASURED: editing Boundary Layers on a case that had just meshed
        reset the quality strip and the Mesh quality tab to their dormant
        no-mesh lines -- two different sentences then, one since DP-107 --
        while the mesh from
        ninety seconds earlier was still on disk and still the only mesh in the
        case. `clearMeshVerdict` -- the one thing that writes those two lines --
        is reached from exactly one place, `refreshMeshVerdict`, gated on this
        answer, and every edit re-asks it. So a false "no" here is the app
        reporting data loss.

        The two probes it used to run were `classify_case`, which looks at
        `constant/polyMesh` and nothing else, and a time-directory sweep that
        never looked in `constant/` at all. Between them they miss a
        multi-region case, whose mesh lives in `constant/<region>/polyMesh`,
        and they miss a complete mesh in a case `classify_case` refused for a
        reason that has nothing to do with the mesh -- an unreadable sidecar,
        say. Invalidating downstream tasks after an upstream edit is right;
        saying the mesh was never made is not, so the question asked here is
        the plain one: is a mesh on the disk.
        """
        from foammesh.support.openfoam.polymesh import isPolyMesh

        try:
            constant = app.project.path / 'constant'
            if isPolyMesh(constant / 'polyMesh'):
                return True
            if constant.is_dir():
                for child in constant.iterdir():
                    if child.is_dir() and isPolyMesh(child / 'polyMesh'):
                        return True
            return any(app.fileSystem.hasPolyMesh(time)
                       for time in app.fileSystem.times())
        except OSError:
            return False

    def _diskFacts(self, path, engine) -> dict:
        """The part of the menu state that is read from the disk.

        Plan 50 IP13 (DP-6272). Called live by ``_actionSnapshot()`` and on
        a worker thread for the menus (``_menuDiskFacts``); it touches no Qt.
        ``surface_files`` is ``None`` when ``constant/triSurface`` could not
        be listed, which the snapshot reads as the OSError it used to be.
        """
        from foammesh.core.facade.mesh_presence import has_engine_mesh

        facts = {'content_ok': True, 'has_mesh': False,
                 'surface_files': False}
        try:
            # The engine is asked in the words it answers in. Both probes
            # this line used to hold -- `classify_case(...).has_mesh` and
            # `_hasMeshOnDisk()` -- look for `constant/polyMesh` and nothing
            # else, and Plan 28 makes a Gmsh run targeting SU2 skip the
            # polyMesh publication on purpose. MEASURED on the 16 September
            # elbow campaign: 21,952 cells in the viewport and `No mesh has
            # been produced in this case yet` on the quality page, because
            # this answer was `False` and `refreshMeshVerdict` clears both
            # quality surfaces unless it is `True`.
            facts['has_mesh'] = bool(has_engine_mesh(path, engine)
                                     or self._hasMeshOnDisk())
        except OSError:
            facts['content_ok'] = False
        try:
            geometry_root = path / 'constant' / 'triSurface'
            facts['surface_files'] = (geometry_root.is_dir() and any(
                item.is_file() for item in geometry_root.iterdir()))
        except OSError:
            facts['surface_files'] = None
        # DP-8105. A model made with Build solid is geometry to mesh.
        try:
            from foammesh.core.gmsh.execution import has_built_model
            facts['built_model'] = engine == 'gmsh' and has_built_model(path)
        except (OSError, ValueError):
            facts['built_model'] = False
        facts['terminal'] = terminal_capability()
        facts['recovery'] = MeshRecoveryService().has_available(path)
        return facts

    def _actionSnapshot(self, cached: bool = False):
        """What the action policy judges the menus by.

        Plan 50 IP13. ``cached`` (the menus) takes the disk facts from
        ``_menuDiskFacts`` -- read on a worker thread, and absent while not
        yet known -- instead of probing on the GUI thread. Without it the
        disk is read live, which is what ``refreshMeshVerdict`` (R116) and
        the repair action need.
        """
        global_capabilities = frozenset()
        if app.project is None:
            return AppSnapshot(capabilities=global_capabilities)
        if cached:
            disk = self._menuDiskFacts()
        else:
            disk = MainWindow._diskFacts(self, app.project.path,
                                         configured_engine(app))
        content = ContentState.EMPTY
        try:
            if not disk['content_ok']:
                raise OSError('the case could not be read')
            has_mesh = disk['has_mesh']
            has_geometry = case_configuration(app).elementCount('geometry') > 0
            if not has_geometry:
                if disk['surface_files'] is None:
                    raise OSError('constant/triSurface could not be read')
                has_geometry = (disk['surface_files']
                                or disk.get('built_model', False))
            if has_mesh and has_geometry:
                content = ContentState.GEOMETRY_AND_MESH
            elif has_mesh:
                content = ContentState.MESH
            elif has_geometry:
                content = ContentState.GEOMETRY
        except OSError:
            pass
        capabilities = global_capabilities | frozenset({
            ActionId.SAVE_AS.value,
            ActionId.CLOSE_PROJECT.value,
            ActionId.MESH_INFO.value,
            ActionId.PREFERENCES.value,
            ActionId.START_WINDOW.value,
            ActionId.LOAD_MESH.value,
            ActionId.SAVE_PROJECT_AS.value,
            ActionId.LOAD_GEOMETRY.value,
        })
        capability_reasons = {}
        # DP-752. The thresholds are snappy's; a Gmsh case is told why not.
        quality_available, quality_reason = mesh_quality_capability(
            configured_engine(app))
        if quality_available:
            capabilities = capabilities | frozenset({
                ActionId.MESH_QUALITY.value,
                ActionId.SETTINGS_MESH_QUALITY.value})
        else:
            capability_reasons[ActionId.MESH_QUALITY.value] = quality_reason
            capability_reasons[
                ActionId.SETTINGS_MESH_QUALITY.value] = quality_reason
        terminal_available, terminal_reason = disk['terminal']
        if terminal_available:
            capabilities = capabilities | frozenset({ActionId.TERMINAL_HERE.value})
        else:
            capability_reasons[ActionId.TERMINAL_HERE.value] = terminal_reason
        check_mesh = self._capability('checkMesh')
        if check_mesh.available:
            capabilities = capabilities | frozenset({ActionId.MESH_CHECK.value})
        else:
            capability_reasons[ActionId.MESH_CHECK.value] = check_mesh.reason
        transform_points = self._capability('transformPoints')
        if transform_points.available:
            capabilities = capabilities | frozenset({
                ActionId.MESH_SCALE.value, ActionId.MESH_TRANSLATE.value,
                ActionId.MESH_ROTATE.value,
            })
        else:
            for action_id in (ActionId.MESH_SCALE, ActionId.MESH_TRANSLATE, ActionId.MESH_ROTATE):
                capability_reasons[action_id.value] = transform_points.reason
        if (self._repairUtilities(self._capability)
                or content in (ContentState.GEOMETRY, ContentState.GEOMETRY_AND_MESH)):
            capabilities = capabilities | frozenset({ActionId.MESH_REPAIR.value})
        else:
            capability_reasons[ActionId.MESH_REPAIR.value] = (
                check_mesh.reason if check_mesh.transient else
                'No supported mesh repair utility was found in the configured environment')
        if disk['recovery']:
            capabilities = capabilities | frozenset({ActionId.MESH_RESTORE.value})
        else:
            capability_reasons[ActionId.MESH_RESTORE.value] = (
                'No previous-mesh recovery point exists for this case yet')
        history = app.facadeClient.history_status()
        return AppSnapshot(
            project_ready=True,
            content=content,
            workflow=app.workflowResolution.workflow,
            dirty=bool(MainWindow._unsaved(self)),
            job=MainWindow._menuJobState(self),
            undo_available=history['can_undo'],
            redo_available=history['can_redo'],
            undo_reason=self.tr(history['undo_reason']),
            redo_reason=self.tr(history['redo_reason']),
            undo_label=history['undo_label'],
            redo_label=history['redo_label'],
            rendering_available=self._meshManager is not None,
            capabilities=capabilities,
            capability_reasons=capability_reasons,
        )

    # -- Plan 50 IP13 (DP-6272): the disk half of the menu state, cached ----- #

    #: Facts an event may have changed and which are then treated as absent
    #: until read again. A transaction or a geometry event can move
    #: triSurface files but cannot remove a mesh (every removal is an
    #: operation that publishes ARTIFACT_MESH_CHANGED), so it re-reads only
    #: that; every other subscribed event re-reads the mesh facts too.
    _MENU_DISK_ALL = frozenset({'content_ok', 'has_mesh', 'surface_files',
                                'recovery', 'built_model'})
    _MENU_DISK_SURFACE_ONLY = frozenset({'surface_files', 'built_model'})

    #: What the menu assumes about a fact it does not know: nothing the disk
    #: would have to grant. Every action gated on these is shown disabled
    #: (with its "not found" reason) for the one worker-thread hop it takes
    #: to learn otherwise -- never enabled on a precondition that has gone.
    _MENU_DISK_UNKNOWN = {'content_ok': True, 'has_mesh': False,
                          'surface_files': False, 'recovery': False,
                          'built_model': False}

    def _menuDiskKey(self):
        return (str(app.project.path), str(configured_engine(app) or ''))

    def _menuDiskFacts(self) -> dict:
        """The disk facts for the menus, from the cache; never read here.

        A miss (none yet, another case or engine, or facts an event made
        stale) starts one probe on a worker thread and answers with
        ``_MENU_DISK_UNKNOWN`` for what it does not know. The terminal
        answer (``shutil.which``) does not depend on the case, so the last
        one is kept across a miss; before the first it reads as being
        checked.
        """
        key = self._menuDiskKey()
        held = getattr(self, '_menuDisk', None)
        stale = getattr(self, '_menuDiskStaleKeys', set())
        if held is not None and held.get('key') != key:
            held = None
        if held is None or stale:
            self._startMenuDiskProbe()
        facts = dict(self._MENU_DISK_UNKNOWN)
        if held is not None:
            facts.update({name: held[name] for name in self._MENU_DISK_ALL
                          if name not in stale and name in held})
        facts['terminal'] = getattr(self, '_menuTerminal', None) or (
            False, self.tr('Checking for a terminal…'))
        return facts

    def _startMenuDiskProbe(self) -> None:
        """Read the disk facts off the GUI thread (once at a time).

        Each pass notes the invalidation count and the case it read for; an
        answer overtaken by an event, or by another case, is read again
        rather than kept. The menus are repainted when it lands.
        """
        if getattr(self, '_menuDiskProbing', False):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return              # no loop, no window to repaint either
        self._menuDiskProbing = True

        async def probe():
            landed = False
            try:
                while app.project is not None:
                    epoch = getattr(self, '_menuDiskEpoch', 0)
                    key = self._menuDiskKey()
                    failed = False
                    try:
                        facts = await asyncio.to_thread(
                            MainWindow._diskFacts, self, Path(key[0]),
                            key[1])
                    except Exception:                    # noqa: BLE001
                        logger.debug('menu disk probe failed',
                                     exc_info=True)
                        facts = dict(self._MENU_DISK_UNKNOWN)
                        failed = True
                    if app.project is None:
                        break
                    if (epoch != getattr(self, '_menuDiskEpoch', 0)
                            or key != self._menuDiskKey()):
                        continue
                    if 'terminal' in facts:
                        self._menuTerminal = facts['terminal']
                    self._menuDisk = dict(facts, key=key)
                    self._menuDiskStaleKeys = set()
                    landed = not failed
                    break
            finally:
                self._menuDiskProbing = False
            try:
                self._scheduleMenuRefresh()
                if landed:
                    # DP-6478. The verdict drawn from the cache is redrawn
                    # if what the disk said differs.
                    MainWindow._verdictAfterProbe(self)
            except RuntimeError:
                pass            # the window closed while the probe was out

        ties_of(self).own(spawn(probe(), what='Reading the disk facts'))

    def _menuDiskEvent(self, *_args, **payload) -> None:
        """An event that may have changed what the disk says (IP13)."""
        event = payload.get('event')
        changed = (self._MENU_DISK_SURFACE_ONLY
                   if event in (Event.TRANSACTION_APPLIED,
                                Event.ARTIFACT_GEOMETRY_CHANGED)
                   else self._MENU_DISK_ALL)
        self._menuDiskEpoch = getattr(self, '_menuDiskEpoch', 0) + 1
        self._menuDiskStaleKeys = (
            set(getattr(self, '_menuDiskStaleKeys', set())) | set(changed))
        self._scheduleMenuRefresh()

    def _gmshModelDrawn(self, _drawn: bool) -> None:
        """DP-8344. The imported surfaces a build step took off the model go
        from the picture with it."""
        follow = getattr(self._geometryManager, 'buildDrawn', None)
        view = self._ui.renderingView
        held = getattr(view, 'gmshModelView', None)
        alone = getattr(held() if callable(held) else None, 'alone', False)
        if callable(follow):
            # DP-8595. One drawn without the import took nothing off it.
            follow(None if alone else getattr(view, 'gmshModelSurface', None))
        leave = getattr(self._geometryManager, 'leaveReplacedOut', None)
        if self._builtInView and callable(leave):
            leave()
        self._displayControl.sceneChanged()      # DP-8594: what is cut
        MainWindow._syncViewModeBox(self)        # DP-8745

    def gmshModelFollowed(self) -> None:
        """DP-8781. The model of the Gmsh session is another one now."""
        self._stepManager.gmshModelFollowed()

    def _showBuiltModelChanged(self, folder: str) -> None:
        """DP-8105. Build solid made or removed something: the steps, the
        Geometry list and the Mesh menu follow, whoever did it."""
        if app.project is None or Path(folder) != Path(app.project.path):
            return
        self._menuDiskEvent(event=Event.ARTIFACT_GEOMETRY_CHANGED)
        self._stepManager.builtModelChanged()

    def _knownMeshOnDisk(self):
        """The cache's answer to "is there a mesh on disk"; ``None`` while
        it is not known (none yet, another case, or made stale)."""
        held = getattr(self, '_menuDisk', None)
        if (held is None or 'has_mesh' not in held
                or held.get('key') != self._menuDiskKey()
                or 'has_mesh' in getattr(self, '_menuDiskStaleKeys', set())):
            return None
        return bool(held.get('content_ok', True) and held['has_mesh'])

    def _meshOnDiskForVerdict(self, probed: bool = False):
        """Whether the quality surfaces stand over a mesh (DP-6478).

        MEASURED live: ``refreshMeshVerdict`` read this from the disk on the
        GUI thread through ``_actionSnapshot()`` and held the window 3.1 s
        and 12.1 s (a ``stat`` in the time-directory sweep) while another
        program kept the disk busy. The answer now comes from the cache the
        menus use (IP13), and every call asks the worker for a fresh read;
        when that read lands with an answer other than the one the verdict
        was drawn from, the verdict is drawn again -- so it never goes on
        claiming a mesh the disk no longer holds. ``None``: not known yet.
        """
        known = MainWindow._knownMeshOnDisk(self)
        if not probed or known is None:
            self._verdictProbeWanted = True
            # A read already out may predate what prompted this one; the
            # probe loop reads again when the count moved.
            self._menuDiskEpoch = getattr(self, '_menuDiskEpoch', 0) + 1
            self._startMenuDiskProbe()
        self._verdictHasMesh = known
        return known

    def _verdictAfterProbe(self) -> None:
        """A disk read the verdict asked for has landed (DP-6478)."""
        if not getattr(self, '_verdictProbeWanted', False):
            return
        self._verdictProbeWanted = False
        fresh = MainWindow._knownMeshOnDisk(self)
        if fresh is not None and fresh != getattr(self, '_verdictHasMesh', None):
            ties_of(self).own(spawn(self.refreshMeshVerdict(probed=True),
                                    what='Checking the mesh verdict'))

    def _menuJobState(self):
        """The job state the menus are judged by.

        DP-5711. A batch (Run to end) is one run of several jobs, and between
        two of them the job manager is briefly idle. The batch is writing the
        case the whole time, so the menus treat it as one running mutation:
        Save stays off for all of it and says why, rather than flickering on
        between stages.
        """
        state = job_state_from_manager(app.jobManager)
        if (getattr(self, '_batchLocked', False)
                or MainWindow._runHeld()) and state in (
                JobState.IDLE, JobState.RUNNING_READ):
            return JobState.RUNNING_MUTATION
        return state

    @staticmethod
    def _runHeld() -> bool:
        """DP-7519. A run of the open case goes on, whoever started it and
        whether or not one of its programs runs now."""
        path = getattr(getattr(app, 'project', None), 'path', None)
        return path is not None and pipeline_cancel.current(path) is not None

    def _runStateChanged(self):
        self._scheduleMenuRefresh()
        self._stepManager.refreshStepLock()
        if (getattr(app, 'project', None) is not None
                and not MainWindow._runHeld()
                and app.workflowResolution.workflow
                is not WorkflowMode.AUTHORED):
            # DP-9475. The run has recorded its mesh by now. One stopped
            # before that was read as an external mesh, and stayed one.
            spawn(self._followWorkflowMode(), what='Reading the case again')

    #: DP-7519. How long a close waits for the run it cancelled, in turns of
    #: 0.05 s. The case stays open when the run takes longer.
    RUN_STOP_TURNS = 1200

    async def _stopRun(self) -> bool:
        """Cancel the run of the open case and wait until it has ended:
        its programs, its own steps after them and the command it came with.
        False when it takes too long."""
        path = app.project.path

        def running():
            return (pipeline_cancel.run_active(app.jobManager, path)
                    or bool(getattr(app.project, 'commandRunning', None)
                            and app.project.commandRunning()))
        self.statusBar().showMessage(self.tr('Stopping the run…'))
        pipeline_cancel.set_quiet(path, True)
        await app.facadeClient.cancel_all_jobs()
        for turn in range(1, MainWindow.RUN_STOP_TURNS):
            if not running():
                # What waited for the run takes its last steps.
                await asyncio.sleep(0.05)
                self.statusBar().showMessage('')
                return True
            if turn % 40 == 0 and not getattr(
                    app.jobManager, 'has_cancelling_job', False):
                # A run that was past its last safe stop started another
                # program (the check of the new mesh).
                await app.facadeClient.cancel_all_jobs()
            await asyncio.sleep(0.05)
        pipeline_cancel.set_quiet(path, False)
        return False

    @staticmethod
    def _repairUtilities(lookup=None):
        """Return only utility paths that were positively discovered.

        `lookup` defaults to the registry call that answers whatever it
        costs, which is what running a repair wants. Rebuilding a menu
        passes the non-blocking one instead."""
        probe = app.capabilities.utility if lookup is None else lookup
        return {
            operation.utility_name: capability.executable
            for operation in RepairOperation
            if (capability := probe(operation.utility_name)).available
            and capability.executable is not None
        }

    def _capability(self, name):
        """Report what is known about a utility without ever waiting for it.

        R194's sibling on this side of the shell. `app.capabilities.utility()`
        may start a cold WSL runtime to answer, and every path that rebuilds
        the menus called it on the GUI thread -- so opening a project drew the
        window, then froze it for the length of the probe. Here a cached answer
        is used when there is one, and when there is not the action is reported
        unavailable *for now*: transient, so nothing downstream mistakes the
        placeholder for a verdict, and carrying a reason that says the
        environment is being checked rather than that the utility is missing.
        The probe fills the cache for every utility the menus asked about --
        not one chosen name. `CapabilityRegistry` caches per name, so warming
        `checkMesh` leaves `transformPoints` unknown, and a snapshot that asks
        about both warms again on every rebuild. MEASURED as a second 100% CPU
        spin, the same shape as DP-116 and reached by the opposite route: a
        probe that *succeeded*.
        """
        known = app.capabilities.utility_if_known(name)
        if known is not None:
            return known
        failure = self._capabilityProbeFailure
        if failure is not None:
            # The probe already ran and could not reach the runtime. R194
            # leaves that answer uncached on purpose, so `utility_if_known`
            # says `None` again every time it is asked -- and warming again
            # here arms the refresh that asked, which asks again. MEASURED as
            # a permanent 100% CPU spin with the window still drawn and no
            # further output. Report what the probe actually found, and ask
            # again only when something re-probes.
            return Capability(name, False, None, failure, transient=True)
        self._warmCapabilities(name)
        return Capability(
            name, False, None,
            self.tr('Checking the OpenFOAM environment…'), transient=True)

    def _warmCapabilities(self, name):
        """Probe off the GUI thread, every name the menus have asked about."""
        self._capabilityWanted.add(name)
        if self._capabilityWarmPending:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No loop yet means no window to refresh either.
            return
        self._capabilityWarmPending = True

        async def warm():
            failure = None
            try:
                # Drained rather than iterated: a name the menus ask about
                # while this probe is out belongs to this probe too, and the
                # first answer warms the runtime the rest of them share.
                while self._capabilityWanted:
                    wanted = self._capabilityWanted.pop()
                    asked = getattr(app.capabilities, 'generation', 0)
                    try:
                        probed = await asyncio.to_thread(
                            app.capabilities.utility, wanted)
                    except Exception as error:               # noqa: BLE001
                        probed = Capability(
                            wanted, False, None, str(error), transient=True)
                    if asked != getattr(app.capabilities, 'generation', 0):
                        # Plan 56. Another environment was chosen while this
                        # probe was out: its answer, or its failure, is the
                        # old one's. The refresh below asks the new one.
                        continue
                    if probed.transient:
                        # Nothing reached the runtime, so the names still
                        # waiting would each fail the same way, slowly.
                        failure = probed.reason
                        break
            finally:
                self._capabilityWarmPending = False
            # Remember what the probe could not answer, so that the refresh
            # below does not send the next snapshot straight back here.
            self._capabilityProbeFailure = failure
            try:
                self._scheduleMenuRefresh()
            except RuntimeError:
                # The window closed while the probe was out.
                pass

        ties_of(self).own(spawn(warm(), what='Probing the runtime'))

    def _capabilitiesReprobed(self, *_args, **_kwargs):
        """A re-probe is the one thing that makes a failed probe worth redoing."""
        self._capabilityProbeFailure = None
        self._scheduleMenuRefresh()

    def _scheduleMenuRefresh(self, *_args, **_kwargs):
        """Coalesce noisy state notifications into one next-turn refresh."""
        if self._menuRefreshPending:
            return
        self._menuRefreshPending = True
        later(self, 0, self._flushMenuRefresh)

    def _flushMenuRefresh(self):
        self._menuRefreshPending = False
        self._updateMenuStates()

    def _geometryFromApi(self, **_payload):
        """Show geometry an API command changed in the open case.

        DP-2730 adopts store entries an import wrote. DP-7059: any other
        change (``geometry.patches.split_by_angle``, a rename, a removal) was
        left out of the Geometry list: the scene refresh this event asks for
        keeps the page on screen as it is (DP-363), so its tree went on
        showing the boundaries from before. A change made from outside the
        window now has the tree read again, as coming back to the page does.
        """
        try:
            source = app.facadeClient.session().event_source()
        except (AttributeError, RuntimeError):
            return
        if source not in self._OUTSIDE_SOURCES:
            return
        # The refresh itself is already asked for: this event is one of the
        # scene events (`_scheduleProjectRefresh`), which flushes next turn.
        self._geometryRowsOwed = True
        if self._apiGeometryPending:
            return
        self._apiGeometryPending = True
        self._stepManager.expectStoreGeometry(True)
        later(self, 0, self._adoptApiGeometry)

    def _restoreLanded(self, **payload):
        """DP-8299. "Restore previous mesh and settings" puts the geometry
        back too, and the Geometry list on screen went on naming what was
        discarded. This event is the last one the restore sends, whoever
        asked for it: the surfaces are in the case by then. DP-8371: the
        pages are locked again, and a value typed before could neither be
        stored nor left: Next was refused for it."""
        if payload.get('operation') == 'mesh.workflow.undo_unlock':
            self.showStoredGeometry()
            self._stepManager.takeStoredValues()

    #: DP-7059. Command sources that are not the window's own controls.
    _OUTSIDE_SOURCES = frozenset({'rest', 'cli', 'automation'})
    #: DP-8840. What finishes a step, unlocks it or gives it back.
    _LOCK_OPERATIONS = frozenset({
        'mesh.workflow.task_transition', 'mesh.workflow.unlock',
        'mesh.workflow.undo_unlock'})

    # -- DP-2851..2853: work done over the local API, shown as the window's --

    #: The runs whose mesh the window draws when they end.
    API_RUN_OPERATIONS = frozenset({'workflow.run_pipeline', 'mesh.gmsh.run'})

    def _apiJobOutput(self, **payload):
        """DP-2853. A local API job's output, in the Console.

        The window's own runs subscribe the Console to their output while
        they run; a run started over the API had nobody listening, so the
        Console stayed empty beside a running mesher. Only output raised by
        a REST command is taken here, so the window's own runs are not
        printed twice; the session actions print their own (session_activity).
        """
        if payload.get('session_action'):
            return
        try:
            source = app.facadeClient.session().event_source()
        except (AttributeError, RuntimeError):
            return
        if source != 'rest':
            return
        line = payload.get('line', '')
        if line:
            MainWindow._appendConsole(self, str(line))

    @staticmethod
    def importSummary(payload: dict) -> str:
        """DP-2853. The Console line an import leaves, from its own result."""
        name = Path(str(payload.get('source') or payload.get('name') or
                        'geometry')).name
        parts = []
        cells = payload.get('cells')
        if isinstance(cells, int):
            parts.append(f'{cells:,} triangles')
        patches = payload.get('patches')
        if isinstance(patches, list) and patches:
            parts.append(count_text(len(patches), 'patch', 'patches'))
        unit = payload.get('source_unit')
        if unit:
            parts.append(f'unit {unit}')
        line = f'Imported {name}'
        if parts:
            line += ': ' + ', '.join(parts)
        warnings = payload.get('diagnostic_warnings') or ()
        lines = [line + '.']
        lines.extend(f'    {warning}' for warning in warnings)
        return '\n'.join(lines)

    def _commandEnded(self, command, result):
        """DP-2851/DP-2853. A command ended: say and show what it made.

        Called by the session after every command, from the window's own
        loop. An import is written to the Console whoever sent it. A run
        sent over the local API is drawn the way the window draws its own:
        the verdict, then the run's own mesh -- until now the window never
        heard the run end, and Volume, Worst cells and the rest were refused
        over a mesh on disk.
        """
        operation = getattr(command, 'operation', '')
        status = getattr(result, 'status', '')
        payload = getattr(result, 'payload', None)
        payload = payload if isinstance(payload, dict) else {}
        if operation == 'geometry.import' and status == 'accepted':
            MainWindow._sayInConsole(self, MainWindow.importSummary(payload))
        beside = (payload.get('outer_domain')
                  if operation in ('geometry.import',
                                   'geometry.import_foamcad')
                  and status == 'accepted' else None)
        if beside and str(getattr(getattr(command, 'source', None),
                                  'value', '')) != 'gui':
            # DP-9457. The model brought its own fluid volume. The window's
            # own load says it with the rest of its report.
            self.statusBar().showMessage(beside['note'], 15000)
            MainWindow._sayInConsole(self, beside['note'])
        if (operation == 'configuration.patch' and status == 'accepted'
                and payload.get('notes')):
            # DP-8792. What the edit changed besides, whoever sent it. The
            # Console keeps it: a run started with the edit has the line next.
            said = ' '.join(map(str, payload['notes']))
            self.statusBar().showMessage(said, 15000)
            MainWindow._sayInConsole(self, said)
        if (operation and operation == self.__dict__.get('_meshReplacedBy')
                and status == 'accepted'
                and operation not in self.API_RUN_OPERATIONS
                and operation != MainWindow.API_STAGE_OPERATION):
            # DP-7630. A run draws its own mesh. Any other command that put
            # one in the case (an undo, a restore) had nothing to redraw when
            # the picture was empty.
            self._meshReplacedBy = None
            self._trackMeshDraw(self._drawMeshBroughtBack())
        if (operation == 'mesh.workflow.task_transition'
                and status == 'accepted'
                and payload.get('transition') != 'lock'):
            # DP-8994. A step set after the mesh was made puts it out of date
            # once the step is marked, which is after the setting was stored
            # and the verdict read again.
            self.refreshMeshVerdictSoon()
        if (operation == 'gmsh.export.load_run_mesh'
                and status == 'accepted' and payload.get('loaded')):
            self.sessionMeshReplaced()
        if (operation == 'mesh.engine.select' and status == 'accepted'
                and isinstance(payload.get('version'), dict)
                and not getattr(self, '_changingMesher', False)):
            # Plan 54 R4. A change of mesher sent from outside
            # ``changeMesher`` (the local API) made the next version: the
            # window opens it, as Change in a new version does.
            path = str(payload['version']['path'])
            coming = case_coming.refusal(self, path)
            if coming is None:
                # DP-9029. Nobody is there to answer "Save changed": what the
                # new version was made from is saved in this one.
                spawn(MainWindow._openCaseFile(self, path, saveChanges=True),
                      what='Opening the new version')
            else:
                # DP-8566. Another case was opened while the version was
                # made: the answer says so, and so does the status line.
                payload.update(opened=False, reason=str(coming))
                MainWindow._sayStillComing(self, coming)
        source = getattr(getattr(command, 'source', None), 'value',
                         getattr(command, 'source', None))
        if (source in MainWindow._OUTSIDE_SOURCES and status != 'failed'
                and operation in MainWindow._LOCK_OPERATIONS):
            later(self, 0, self._stepManager.followCaseLocks)   # DP-8840
        elif (operation == 'mesh.workflow.task_transition'
                and status != 'failed'
                and payload.get('transition') == 'lock'):
            # DP-8840. A finish that no page here asked for, whatever it says
            # of who sent it. Proceed has shown its own by then.
            finished = str(command.parameters.get('task_id') or '')
            later(self, 250, lambda: self._stepManager.followFinish(finished))
        if source == 'rest' and operation == MainWindow.API_STAGE_OPERATION:
            self._apiStageRunEnded(command, result)
            return
        if source != 'rest' or operation not in self.API_RUN_OPERATIONS:
            return
        stepManager = getattr(self, '_stepManager', None)
        show = getattr(stepManager, 'showApiRunResult', None)
        if show is None:
            return

        async def draw():
            # The draw is the window's own work, not the API command's: its
            # task inherited the command's event source, and clears it.
            try:
                app.facadeClient.session().clear_event_context()
            except (AttributeError, RuntimeError):
                pass
            await show(result)

        self._trackMeshDraw(draw())

    def sessionMeshReplaced(self) -> None:
        """DP-7823. The mesh of the accepted run took the place of the one the
        Gmsh session held. A picture of the session shows the new one; any
        other picture is not the session's and stays."""
        manager = getattr(self, '_meshManager', None)
        if manager is None or manager.artifactId() != 'gmsh-session':
            return
        info = self.displayControl.meshQualityInfo()
        from foammesh.view.gmsh_workflow.compute_page import (
            residentGenerateController)
        controller = residentGenerateController(app.facadeClient)
        if controller is None:
            return

        async def draw():
            problem = await manager.loadSessionMesh(controller, keep=False)
            if problem:
                MainWindow._tellRun(self, problem, failed=True)
            elif self.__dict__.get('_lineUnderStep') is not None:   # DP-8526
                self._viewportOverlay.setResult(self._lineUnderStep)
                MainWindow._sayMeshOutOfDate(self)
                MainWindow._caseMeshShown(self)
            info.syncStatistics()

        self._trackMeshDraw(draw())

    #: DP-6488. A single stage run: drawn the way the window's own stage
    #: run draws it (``EngineBranchView._reload_mesh``), not as a pipeline.
    API_STAGE_OPERATION = 'workflow.run_stage'

    def _apiStageRunEnded(self, command, result):
        """DP-6488. A stage run sent over the local API, shown when it ends.

        MEASURED live (Plan 50, w-basegrid-ext): after `workflow.run_stage`
        blockMesh or castellation over the API the header named the cells
        and the viewport kept the geometry. The window's own "Run this step"
        and "Run & Proceed" hand over the verdict and load the case mesh;
        the refresh the run's mesh event schedules only re-reads a mesh that
        was already on screen. This does what the window's own stage run
        does, for the same stages: an accepted stage that writes a mesh.
        """
        if getattr(result, 'status', '') != 'accepted':
            return
        parameters = getattr(command, 'parameters', None) or {}
        if str(parameters.get('stage') or '') in ('', 'checkMesh'):
            return
        payload = getattr(result, 'payload', None)
        payload = payload if isinstance(payload, dict) else {}
        show_run_verdict(self, payload)
        self._trackMeshDraw(self._drawApiStageMesh())
        name = getattr(self, 'nameStageResult', None)
        if callable(name):
            self._meshOutOfDate = False         # DP-8490: this run made it
            name(str(parameters.get('stage') or ''))

    async def _drawApiStageMesh(self):
        # The draw is the window's own work, not the API command's.
        try:
            app.facadeClient.session().clear_event_context()
        except (AttributeError, RuntimeError):
            pass
        # Plan 37 I2, as the window's own run: what is drawn next is this
        # run's result, not an unlocked step's retained output.
        clear = getattr(self, 'clearHistoricalResult', None)
        if callable(clear):
            clear(False)
        manager = getattr(self, '_meshManager', None)
        if manager is None:
            return
        try:
            await manager.load(0)
        except Exception as error:                          # noqa: BLE001
            logger.warning('could not draw the mesh that was just written',
                           exc_info=True)
            statusbar = getattr(getattr(self, '_ui', None), 'statusbar', None)
            if statusbar is not None:
                statusbar.showMessage(
                    self.tr('The mesh was written but could not be drawn: %s')
                    % error, 10000)

    def _trackMeshDraw(self, coroutine):
        """Run a mesh draw, kept until it ends so `meshSettled` can wait."""
        task = asyncio.ensure_future(coroutine)
        self._meshDraws.add(task)

        def ended(done):
            self._meshDraws.discard(done)
            if not done.cancelled() and done.exception() is not None:
                logger.error('could not draw the mesh',
                             exc_info=done.exception())
        task.add_done_callback(ended)
        return task

    def _meshNeedsTheWindow(self) -> bool:
        """DP-7380. Whether a mesh is on its way and it is this thread, not a
        worker, that has the next thing to do for it."""
        if not self._meshDraws:
            return False
        away = getattr(self._meshManager, 'readsElsewhere', None)
        return not (callable(away) and away())

    async def meshSettled(self):
        """DP-2851/DP-2852. Return once the mesh on its way is on screen.

        The draw of an API run's result or of an opened case's stored mesh,
        and any read the viewport has under way. A read that waits for a job
        still writing the mesh is not waited for: that mesh is not done.
        """
        while self._meshDraws:
            await asyncio.wait(set(self._meshDraws))
        manager = getattr(self, '_meshManager', None)
        settled = getattr(manager, 'loadsSettled', None)
        if settled is None:
            return
        writing = getattr(manager, '_writerActive', None)
        if callable(writing) and writing():
            return
        await settled()

    def showStoredGeometry(self):
        """Show in the Geometry tree the rows a load has just written
        (DP-6678): a FoamCAD model, loaded by one operation.

        The tree is read in the scene refresh, straight after the scene is
        rebuilt and not before: each row's swatch and show / hide button
        wire to the actors that exist when the row is built (DP-6099). A
        refresh the load's commit already asked for is the one that does
        it; otherwise one is asked for here.
        """
        self._geometryRowsOwed = True
        self._scheduleProjectRefresh()

    def _adoptApiGeometry(self):
        if not self._apiGeometryPending:
            self._stepManager.expectStoreGeometry(False)
            return                  # the case it was owed to has closed
        self._apiGeometryPending = False
        self._programsAdopting = self.__dict__.get('_programsAdopting', 0) + 1

        async def adopt():
            try:
                await self._stepManager.adoptStoreGeometry()
            except Exception:                            # noqa: BLE001
                logger.exception('could not show geometry imported over the API')
            finally:
                self._stepManager.expectStoreGeometry(False)
                self._programsAdopting -= 1
                MainWindow._programImportShown(self)

        ties_of(self).own(
            spawn(adopt(), what='Showing the imported geometry'))

    #: DP-8564. The commands that bring geometry into the case.
    IMPORT_OPERATIONS = frozenset({
        'geometry.import', 'geometry.import_foamcad'})

    def _followsImport(self, command) -> bool:
        source = getattr(command, 'source', None)
        return (getattr(command, 'operation', '') in self.IMPORT_OPERATIONS
                and getattr(source, 'value', source) in self._OUTSIDE_SOURCES)

    def _putBackBegan(self, command) -> None:
        """DP-9000. Proceed and Run to end are shut while an Undo, a Redo or
        a Restore puts a mesh back. A short one does not make them blink; a
        press in that time is refused in words."""
        if command.operation in PUTS_BACK:
            later(self, 300, self._putBackShown)
        if command.operation in ('history.undo', 'history.redo'):
            # DP-9557. Also when a connected program asked for it.
            self._stepsMovedByHistory()

    def _putBackEnded(self, command, _result=None, _error=None) -> None:
        if command.operation in PUTS_BACK:
            self._putBackShown()

    def _putBackShown(self) -> None:
        self._stepManager._updateWizardActions()
        branch = self._stepManager._methodBranch.branch
        if branch is not None:
            branch._gradeRunAll()

    def _programImportBegan(self, command) -> None:
        """DP-8564. An import of a connected program shows on the Geometry
        page as one of this window: the page said "No geometry yet" with
        Proceed ready for the 78 s that two million triangles took."""
        if self._followsImport(command):
            self._programImports = self.__dict__.get('_programImports', 0) + 1
            self._stepManager.programImports(True)

    def _programImportEnded(self, command, _result=None, _error=None) -> None:
        if self._followsImport(command) and self.__dict__.get(
                '_programImports'):
            self._programImports -= 1
            self._programImportShown()

    def _programImportShown(self) -> None:
        """The sign goes when the import has ended and what it brought is
        in the list."""
        if not (self.__dict__.get('_programImports')
                or self.__dict__.get('_programsAdopting')
                or self._apiGeometryPending):
            self._stepManager.programImports(False)

    def _noteMeshReplaced(self, payload) -> None:
        """Plan 50 IP9: an event in ``MESH_REPLACING_EVENTS`` forces the
        flush's mesh reload past the same-mesh guard."""
        if isinstance(payload, dict) and \
                payload.get('event') in MESH_REPLACING_EVENTS:
            self._projectRefreshForcesMesh = True
            self._meshReplacedBy = payload.get('operation')
            stage = str(self._meshReplacedBy or '')
            if stage.startswith('workflow.pipeline.'):
                # The other nodes only split, join or check that mesh.
                stage = stage.rsplit('.', 1)[-1]
                if stage in ('blockMesh', 'castellation', 'snap', 'layers',
                             'snappyHexMesh'):
                    self._runMeshStage = stage
            else:
                self._runMeshStage = ''
            self._historyMovedMesh = str(
                payload.get('operation') or '').startswith(
                    MESH_MOVING_OPERATIONS)
            if self._meshReplacedBy in MESH_RESTORING_OPERATIONS:
                self._projectRefreshRestoresMesh = True

    def _scheduleProjectRefresh(self, *_args, **kwargs):
        """Coalesce artifact/history events into one truthful scene refresh."""
        if kwargs.get('removed') and \
                kwargs.get('event') == Event.ARTIFACT_MESH_CHANGED:
            # DP-7630. The mesh and the results on it were deleted, whoever
            # asked for that. Nothing else of the scene changed.
            self._scheduleMenuRefresh()
            self.discardResultsOnScreen()
            if getattr(self._stepManager, '_externalMeshMode', False):
                # DP-8039. A loaded mesh is gone: back to the steps.
                spawn(self._followWorkflowMode(), what='Reading the case again')
            return
        self._scheduleMenuRefresh()
        self._noteMeshReplaced(kwargs)
        self._noteRefreshCause(kwargs)
        if self._projectRefreshPending:
            return
        self._projectRefreshPending = True
        later(self, 0, self._projectRefreshDue)

    def _noteRefreshCause(self, payload):
        """Remember what changed, not only that something did (DP-397).

        The publisher names the changed row three times over -- in the
        transaction's target, in the geometry event's `geometry_id`, and in
        the operation's result -- and this subscriber used to discard all
        three and rebuild the whole scene. On a 129-face import that cost a
        minute per rename.

        Anything that cannot be read as a rename widens the refresh back to
        the full rebuild, and the window stays wide until it is flushed: a
        rename that lands in the same event-loop turn as an import must not
        narrow the import's refresh.
        """
        if self._projectRefreshWide:
            return
        renamed = self._renamedGeometry(payload)
        if renamed is None:
            self._projectRefreshWide = True
            self._projectRefreshRenames = []
            return
        self._projectRefreshRenames.append(renamed)

    @staticmethod
    def _renamedGeometry(payload):
        """The (id, new name) a payload describes, or None if it describes more.

        Two events carry one rename -- `geometry.rename` publishes
        ARTIFACT_GEOMETRY_CHANGED and the commit publishes
        TRANSACTION_APPLIED -- so both shapes are read here, and a turn that
        holds both stays narrow. Read conservatively: a payload that is not
        exactly this returns None and pays for the rebuild.
        """
        if not isinstance(payload, dict):
            return None
        if str(payload.get('operation') or '') == 'geometry.rename':
            geometry_id = payload.get('geometry_id')
            after = payload.get('after')
            if geometry_id is not None and after is not None:
                return (str(geometry_id), str(after))
            return None
        transaction = payload.get('transaction')
        if transaction is None:
            return None
        if getattr(transaction, 'action', None) != 'rename geometry':
            return None
        target = getattr(transaction, 'target', None)
        if not isinstance(target, str):
            return None
        parts = target.split('/')
        if len(parts) != 3 or parts[0] != 'geometry' or parts[2] != 'name':
            return None
        # `reason` is 'previous -> new', which is where the committed name is.
        after = str(getattr(transaction, 'reason', '') or '')
        if '->' not in after:
            return None
        after = after.split('->')[-1].strip()
        return (parts[1], after) if after else None

    def _scheduleProjectReload(self, *_args, **_kwargs):
        """A refresh that must repaint the forms too (DP-363).

        Undo, redo and a restored artifact replace the stored values under
        the user, so the page they are looking at has to show what is
        stored now. Every other scene event is a consequence of a write
        and must leave an unapplied edit where the user typed it.
        """
        self._projectRefreshRepaintsForms = True
        self._noteMeshReplaced(_kwargs)
        self._scheduleProjectRefresh()

    def _projectRefreshDue(self):
        """DP-7346. The refresh, unless the case it was owed to has closed
        since it was asked for: then it goes with that case. Loading the
        steps would say a case is open before it found there is none."""
        if not self._projectRefreshPending:
            return                  # it went with its case; another is open
        if app.facadeClient.has_case():
            self._flushProjectRefresh()
            return
        MainWindow._forgetProjectRefresh(self)

    def _forgetProjectRefresh(self):
        """What a refresh still due would show goes with the closing case:
        run on the next one it would put that case's mesh down as replaced."""
        self._projectRefreshPending = False
        self._projectRefreshRepaintsForms = False
        self._projectRefreshForcesMesh = False
        self._historyMovedMesh = False
        self.__dict__.pop('_projectRefreshRestoresMesh', None)
        self._projectRefreshWide = False
        self._projectRefreshRenames = []
        self._geometryRowsOwed = False
        self._apiGeometryPending = False
        if self.__dict__.pop('_programImports', 0):             # DP-8564
            MainWindow._programImportShown(self)

    def _flushProjectRefresh(self):
        self._projectRefreshPending = False
        repaintsForms = self._projectRefreshRepaintsForms
        self._projectRefreshRepaintsForms = False
        forcesMesh = getattr(self, '_projectRefreshForcesMesh', False)
        self._projectRefreshForcesMesh = False
        moved = self.__dict__.pop('_historyMovedMesh', False)
        restoresMesh = self.__dict__.pop('_projectRefreshRestoresMesh', False)
        wide = self._projectRefreshWide or not self._projectRefreshRenames
        renames = self._projectRefreshRenames
        self._projectRefreshWide = False
        self._projectRefreshRenames = []
        from foammesh.view.facade_client import NoOpenCaseError
        if self._geometryManager is not None:
            try:
                if wide:
                    self._geometryManager.load()
                else:
                    # DP-397. A rename moves one label and touches nothing
                    # about any geometry, so the other actors are already
                    # right. Moving the label is O(1); rebuilding the scene
                    # to show it was the whole of the cost.
                    for geometry_id, name in renames:
                        self._geometryManager.renameGeometry(geometry_id,
                                                             name)
                    self._geometryManager.applyToDisplay()
            except NoOpenCaseError:
                # DP-6661. The case closed between the event and this turn,
                # by a close that did not come through `_clear` (which drops
                # the managers): there is no stored state left to show, and
                # the error used to escape from inside Qt's event filters.
                # The refresh was owed to that case and goes with it.
                return
        try:
            self._stepManager.load(preserveCurrentPage=not repaintsForms)
        except NoOpenCaseError:
            # DP-7251. Close wrote what was typed and let the case go in one
            # turn, before the refresh that write asked for.
            return
        page = MainWindow._ofTheGeometryStep(self)
        if page is not None and hasattr(page, 'followStoredChoices'):
            page.followStoredChoices()                          # DP-8322
        if self.__dict__.pop('_geometryRowsOwed', False):
            # DP-6678. The page on screen was kept as it is; a load that
            # wrote the geometry rows asked for its tree to be read again.
            try:
                self._stepManager.showStoredGeometry()
            except Exception:                            # noqa: BLE001
                logger.exception('could not show the loaded geometry rows')
        if repaintsForms or restoresMesh or (forcesMesh and str(
                getattr(self, '_meshReplacedBy', '')).startswith('mesh.import.')):
            spawn(self._followWorkflowMode(), what='Reading the case again')
        if self._meshManager is not None:
            # Plan 50 IP9. Guarded unless an event replaced the mesh: a
            # reload of the mesh on screen returns without reading it.
            if forcesMesh and moved:
                # DP-7918. The verdict on screen is of the mesh that went.
                self.clearMeshVerdict(gone=False)
                follow = self._followCaseMesh(moved=True)
            elif restoresMesh:
                self.clearMeshVerdict(gone=False)               # DP-7958
                follow = self._followRestoredMesh()
            elif forcesMesh:
                follow = self._followCaseMesh()
            else:
                follow = self._meshManager.reload(force=False)
            ties_of(self).own(spawn(follow, what='Reloading the mesh'))
        self.refreshMeshVerdictSoon()
        MainWindow._putTypedBack(self)

    # -- WP3: the verdict strip and its tab ------------------------------- #

    def _meshVerdictSuperseded(self, *_args, **_kwargs):
        """The configuration changed after this mesh was produced."""
        self._verdictStrip.mark_stale()
        if self._verdictStrip.state == 'stale':                    # DP-8597
            MainWindow._sayMeshOutOfDate(self, True)

    def _wireQualityInspector(self) -> None:
        """Plan 39 VI9. The Quality inspector and the colouring it drives.

        One metric, one limit, one picture: the tab's controls and the
        controller that paints share them, and a section coloured by the same
        metric is repainted on the same band.
        """
        tab = self._meshQualityTab
        info = self._displayControl.meshQualityInfo()
        info.bindInspector(tab)
        # The histogram redraws once a drag has settled; the line itself and
        # the field follow the hand at once.
        self._inspectorTimer = QTimer(self)
        self._inspectorTimer.setSingleShot(True)
        self._inspectorTimer.setInterval(120)
        self._inspectorTimer.timeout.connect(self._inspectorRefresh)

        info.availabilityChanged.connect(self._inspectorAvailable)
        info.limitChanged.connect(self._inspectorLimitHeld)
        info.elementInspected.connect(tab.show_inspection)
        tab.pickElementToggled.connect(info.setPickingElements)
        info.pickingElementsEnded.connect(
            lambda: tab.set_picking_element(False))
        info.highlightingChanged.connect(
            lambda _on: tab.set_show_beyond(info.isShowingBeyondLimit()))
        info.scaleChanged.connect(self._recolourSectionForInspector)
        tab.metricChanged.connect(self._inspectorMetricChanged)
        tab.patchChanged.connect(self._inspectorPatchChanged)
        tab.limitChanged.connect(self._inspectorLimitEdited)
        tab.limitSourceRequested.connect(self._inspectorLimitSource)
        tab.showBeyondToggled.connect(self._inspectorShowBeyond)
        tab.measureRequested.connect(
            lambda _metric: info.refreshDistribution(tab))
        self._inspectorAvailable(info.isVisible())
        self._inspectorShowLimit()

    def _inspectorShowLimit(self) -> None:
        """Put the active metric's limit and its sources in the tab."""
        info = self._displayControl.meshQualityInfo()
        index = info.activeIndex()
        self._meshQualityTab.set_limit(info.limitFor(index))
        self._meshQualityTab.set_limit_sources(
            info.mesherLimitFor(index), info.checkLimitFor(index))

    def _inspectorAvailable(self, available: bool) -> None:
        self._meshQualityTab.set_inspector_available(bool(available))
        strip = getattr(self, '_verdictStrip', None)
        if strip is not None:
            # DP-8697. The stage a stopped run kept is drawn after the run
            # cleared this line, and nothing asked again what the case holds.
            strip.set_mesh_shown(bool(available))
            if (available and strip.state == 'dormant'
                    and not strip.run_note()):
                self.refreshMeshVerdictSoon()
        MainWindow.refreshElementSelections(self)
        if available:
            self._inspectorShowLimit()

    def _inspectorMetricChanged(self, name: str) -> None:
        from foammesh.rendering.actor_info import MeshQualityIndex

        info = self._displayControl.meshQualityInfo()
        info.setWorstChoice(MeshQualityIndex(name))
        info.repaint(measure=False)
        self._inspectorShowLimit()
        # Only what is already measured: a metric change never starts a pass.
        info.refreshDistribution(self._meshQualityTab, mayCompute=False)
        self._meshQualityTab.set_beyond_count(
            info.beyondCount(), info.limitFor(info.activeIndex()))

    def _inspectorPatchChanged(self, name: str) -> None:
        """The count beyond the limit and the worst cells listed follow."""
        info = self._displayControl.meshQualityInfo()
        tab = self._meshQualityTab
        info.setPatch(name)
        if tab.lists_worst():
            info.requestRanking(tab, tab.rank_metric(), tab.rank_count())

    def _inspectorLimitHeld(self, metric: str, value) -> None:
        info = self._displayControl.meshQualityInfo()
        if metric == info.activeIndex().value:
            self._meshQualityTab.set_limit(value)

    def _inspectorLimitEdited(self, value) -> None:
        info = self._displayControl.meshQualityInfo()
        info.setLimit(info.activeIndex(), value)
        self._inspectorTimer.start()

    def _inspectorRefresh(self) -> None:
        """Redraw the counts and, if the cells beyond are shown, repaint."""
        info = self._displayControl.meshQualityInfo()
        if not info.isVisible():
            return
        info.refreshDistribution(self._meshQualityTab, mayCompute=False)
        self._meshQualityTab.set_beyond_count(
            info.beyondCount(), info.limitFor(info.activeIndex()))
        info.repaint()

    def _inspectorLimitSource(self, source: str) -> None:
        info = self._displayControl.meshQualityInfo()
        if info.useLimit(info.activeIndex(), source) is None:
            self.statusBar().showMessage(
                self.tr('There is no {0} limit for this metric.').format(
                    self.tr('mesher') if source == 'mesher'
                    else self.tr('check')), 6000)
            return
        self._inspectorRefresh()

    def _inspectorShowBeyond(self, on: bool) -> None:
        info = self._displayControl.meshQualityInfo()
        if not info.showBeyondLimit(bool(on)) and on:
            self._meshQualityTab.set_show_beyond(False)

    def _recolourSectionForInspector(self) -> None:
        """A section coloured by the metric the inspector paints follows it."""
        cut = self._displayControl.cutTool()
        key = cut.sectionColour()
        if str(key).startswith('quality.'):
            cut.setSectionColour(key)

    def _showSizedPlace(self, asked: dict) -> None:
        """Take the camera to what a size control is set on."""
        went = False
        try:
            went = self._displayControl.meshQualityInfo().flyToSized(asked)
        except Exception as error:  # noqa: BLE001 - as for an element
            logger.warning('could not go to the size control: %s', error)
        name = str(asked.get('control') or '')
        self.statusBar().showMessage(
            (self.tr('The frame in the view shows where {0} is set.') if went else self.tr(
                'The viewport could not be moved to {0}.')).format(name), 8000)

    def _focusQualityElement(self, element: dict) -> None:
        """Answer a click on an offending element in the Quality tab.

        Plan 39 VI8 (F5b). The camera goes to the element: it dollies to the
        centroid at twenty cell diameters and outlines the cell, and Back
        returns to where the user was. The status bar names the element and
        where it is.
        """
        centroid = element.get('centroid') or ()
        views = getattr(self, '_qualityViews', None)
        if views is not None:
            views.select(element)
        # DP-165. The same point the quality table shows, to the same
        # precision, and to one precision across its three axes.
        where = ', '.join(aligned(display_unit.to_display(value)
                                  for value in centroid))
        went = False
        try:
            went = self._displayControl.meshQualityInfo().flyToElement(element)
        except Exception as error:  # noqa: BLE001 - the viewport must not take the tab down
            logger.warning('could not go to the selected element: %s', error)
        self.statusBar().showMessage(
            self.tr('Element {0} at ({1}) {2}.').format(
                element.get('tag', ''), where, display_unit.current())
            + ('' if went else self.tr(
                '  The viewport could not be moved there.')),
            8000)

    def showMeshVerdict(self, verdict: dict, *,
                        session_mesh: bool = False) -> None:
        """Publish a fresh verdict to the strip and the Quality tab.

        Called when a run finishes. Raising Quality is deliberate and bounded:
        the console is what a user wants *during* a run and the quality report
        is what they want *after*, but a tab the user picked themselves is
        never taken away from them mid-read.

        ``session_mesh``: of a Gmsh session's mesh, not the one of the case.
        """
        if closed_case.left():                              # DP-8104
            return
        verdict = with_layer_coverage(verdict)
        if not session_mesh:
            self._lineUnderStep = None      # DP-8526: a run's mesh is judged
        self._verdictStrip.show_verdict(verdict)
        self._meshQualityTab.show_verdict(verdict)
        self._refreshQualityActions()
        if verdict.get('stale'):
            # A stored check whose fingerprint no longer matches the loaded
            # polyMesh. It describes a different mesh, so it must not read as
            # a live verdict -- and the settings-changed wording would be a
            # different, wrong explanation.
            self._verdictStrip.mark_stale(self.tr(
                'This check was run against a different mesh'))
        MainWindow._meshReportsFollowVerdict(self, verdict, session_mesh)
        if not session_mesh:
            MainWindow._outlineFollowsVerdict(self, verdict)
        if verdict and not self._outputTabSelectedByUser:
            self.showQualityReport()

    def _showVerdictOf(self, verdict: dict) -> None:
        """The verdict on the case's mesh, and whether it still counts."""
        self._verdictStrip.show_verdict(verdict)
        self._meshQualityTab.show_verdict(verdict)
        MainWindow._outlineFollowsVerdict(self, verdict)
        if verdict.get('stale'):
            self._verdictStrip.mark_stale(self.tr(
                'This check was run against a different mesh'))
        elif verdict.get('settingsMovedOn'):
            self._verdictStrip.mark_stale()

    def _outlineFollowsVerdict(self, verdict: dict) -> None:
        """DP-8050. The Quality step says what the check that accepted the
        mesh said of it, a warning included."""
        verdict = verdict if verdict.get('level') else with_level(verdict)
        said = (for_mesher(verdict.get('levelLine'), MeshQualityTab._engine())
                if verdict.get('level') in (GOOD, FAIR)
                and not verdict.get('stale')
                and not verdict.get('settingsMovedOn') else '')
        outline = getattr(self, '_navigationView', None)
        if outline is not None:
            outline.setMeshJudgement(display_unit.in_text(said))

    def _meshReportPage(self, key: str, follow: str):
        """The open ``key`` report of the console that can follow the mesh."""
        page = getattr(getattr(self, '_outputTabs', None), 'page', None)
        found = page(key) if callable(page) else None
        return found if hasattr(found, follow) else None

    def _meshReportsFollowVerdict(self, verdict: dict, session_mesh: bool):
        """DP-8004. A verdict just shown is that of the open Mesh check too.

        It carries no report. The page of the same check takes its word; for
        any other check the report on file for the mesh is read.
        """
        page = MainWindow._meshReportPage(self, 'mesh_check', 'followCheck')
        if session_mesh:
            if page is not None:
                page.followCheck(None, None)
        elif page is not None and page.isOf(verdict.get('checkedAt')):
            page.followCheck(None if verdict.get('stale') else page.report(),
                             verdict)
        elif page is not None:
            spawn(MainWindow._readMeshReports(self), what='Reading the mesh check')

    @_reads_again_when_taken
    async def _readMeshReports(self) -> None:
        project = app.project
        try:
            result = await MainWindow._readBeside(
                lambda: query(app.facadeClient, 'quality.report'))
        except mesh_guard.MeshReplaced:
            raise
        except Exception:                                    # noqa: BLE001
            logger.debug('no readable quality report', exc_info=True)
            return
        if app.project is not project:
            return
        data = (result.payload or {}).get('report')
        await MainWindow._meshReportsFollow(
            self, QualityReport.from_dict(data) if data else None,
            with_layer_coverage(verdict_of_payload(result.payload)))

    @staticmethod
    async def _readBeside(read):
        """*read* something of the case's mesh for the screen, on another
        thread. DP-8162: it ends in ``MeshReplaced`` when an unlock, a run or
        a restore takes the mesh, which it must not keep open."""
        path = getattr(app.project, 'path', None)
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: mesh_guard.read_aside(path, read))

    @staticmethod
    async def _setsBeside(path) -> dict:
        """``sets_of_this_mesh`` through :meth:`_readBeside`; none when they
        cannot be read."""
        try:
            return await MainWindow._readBeside(
                lambda: sets_of_this_mesh(path))
        except OSError:
            logger.warning('the sets of the mesh were not read', exc_info=True)
            return {}

    async def _readVerdictAgain(self, project) -> None:
        """The mesh was taken away under a read of it: once that is done,
        show what is known of the mesh there is now."""
        if project is None or self.__dict__.get('_verdictOwed') is project:
            return
        self._verdictOwed = project
        try:
            await mesh_guard.replaced(getattr(project, 'path', None))
        finally:
            self._verdictOwed = None
        if app.project is project:
            self.refreshMeshVerdictSoon()

    async def _meshReportsFollow(self, report, verdict: dict) -> None:
        """DP-8004. Mesh check and Mesh info, while open, are of this mesh.

        They kept the mesh they were opened on, so the tab read Good beside
        the headline Poor of the mesh made after it. ``report`` is the check
        on file and ``verdict`` the words the strip shows for it.
        """
        project = app.project
        path = getattr(project, 'path', None)
        page = MainWindow._meshReportPage(self, 'mesh_check', 'followCheck')
        if page is not None and page.followCheck(report, verdict):
            self._meshCheckSets = {}        # of the check shown before it
            sets = await MainWindow._setsBeside(path)
            if app.project is not project:
                return
            self._meshCheckSets = sets
            self._meshCheckSetsOf = mesh_stamp(path)
        page = MainWindow._meshReportPage(self, 'mesh_info', 'followMesh')
        if page is not None:
            from foammesh.core.mesh.info import mesh_and_check_now

            folder = page.polyMesh()
            now = await MainWindow._readBeside(
                lambda: mesh_and_check_now(path, folder))
            if (app.project is project and page is MainWindow._meshReportPage(
                    self, 'mesh_info', 'followMesh')):
                page.followMesh(*now)

    def showQualityReport(self) -> None:
        """Raise the Mesh quality tab *and* make it big enough to read.

        R62/R114. Raising the tab was the whole of `Details`, and the band it
        raised into was about 40 px tall: the headline clipped to one line and
        the Metrics and Offending-elements tables showed their headers with no
        room for a single row, so the report read as two empty tables under a
        sentence. Region C's own splitter is the thing that has to move, and
        the user should not have to find its handle to see the report the app
        is asking them to accept.
        """
        self.openOutputBand()
        self._outputTabs.show('quality')
        splitter = getattr(self._ui, 'regionCSplitter', None)
        if splitter is not None:
            reveal_output_band(splitter, minimum=details_height(
                sum(splitter.sizes()[:2]),
                readable_band_height(splitter.widget(1))))

    def refreshMeshVerdictSoon(self) -> None:
        """Schedule :meth:`refreshMeshVerdict` from synchronous code.

        The implementation used to carry ``@qasync.asyncSlot()`` and be invoked
        bare from two synchronous methods. In this environment that wrapper did
        not schedule anything -- Python reported the coroutine as never awaited
        -- so the refresh had never once run on opening a case, and the strip
        sat on its dormant no-mesh line over a mesh that was on screen.

        One implementation, one scheduler, and every entry point uses one of
        the two rather than guessing which calling convention applies.
        """
        ties_of(self).own(spawn(self.refreshMeshVerdict(),
                                what='Checking the mesh verdict'))

    @_reads_again_when_taken
    async def refreshMeshVerdict(self, *, probed: bool = False) -> None:
        """Publish whatever quality is already known about the loaded mesh.

        The quality surfaces used to be filled by exactly one path -- accepting
        a Gmsh gate refusal -- so opening a case whose mesh had already been
        checked left the strip on its dormant no-mesh line above a mesh that was
        drawn on screen and a stored report that said `warning`. `quality.report`
        is a READ of that persisted report, so this costs nothing and is the
        difference between a surface that is empty and one that is honest.

        ``probed``: called again because the disk was just read (DP-6478).
        """
        if app.project is None or not hasattr(self, '_outputTabs'):
            return
        # "Not checked" is only honest about a mesh that exists. Said about an
        # empty case it invites the user to run checkMesh on nothing, so the
        # dormant no-mesh line stands until there is something to measure.
        # DP-6478. Whether there is one is read from the disk-facts cache,
        # never from the disk here; an unknown answer leaves the surfaces as
        # they are until the worker's read lands and calls this again.
        has_mesh = self._meshOnDiskForVerdict(probed)
        if has_mesh is None:
            return
        if not has_mesh:
            # DP-9010. A mesh with a file missing counts as none, and its
            # check has said that it cannot be used: page 7 shows that too.
            damaged = await MainWindow._verdictOfADamagedMesh(self)
            if getattr(self, '_verdictHasMesh', False) is not False:
                return      # a mesh came meanwhile, and has its own reading
            if damaged is not None:
                MainWindow._showVerdictOf(self, damaged)
                return
            # DP-7218. The redraw after a run that made no mesh keeps the
            # reason that run gave.
            self.clearMeshVerdict(keep_note=True)
            return
        if self.__dict__.get('_lineUnderStep') is not None:
            return      # DP-8526. The picture is of a step, not of that mesh

        # The strip's dormant state means "there is no mesh". Once a mesh
        # exists it must never read that way again, whatever happens below --
        # a mesh drawn on screen under a line saying no mesh exists is the
        # plainest kind of lying surface. Every failure path therefore lands on
        # the `unrated` verdict, which names the command that would produce a
        # real one, rather than on a bare `return`.
        report = None
        gate = None
        waivers: list = []
        read = False
        taken = None
        moved_on = False
        project = app.project
        try:
            # `quality.report` is a READ of a persisted file. Routed through
            # the async job path it never returned at all -- traced on an
            # opened mesh, the await simply never resumed -- so the strip sat
            # on its dormant text forever. Reads go through `query`, which
            # skips the write queue instead of waiting behind a mesh run.
            result = await MainWindow._readBeside(
                lambda: query(app.facadeClient, 'quality.report'))
            data = (result.payload or {}).get('report')
            report = QualityReport.from_dict(data) if data else None
            # R119. The waivers bound to the mesh-quality gate report on disk.
            # checkMesh and that gate measure different things, so this re-read
            # -- which runs immediately after **Accept anyway** -- was
            # repainting `Quality limits: pass · quality: good` over a recorded
            # override of a sicn failure.
            waivers = list((result.payload or {}).get('waivers') or ())
            # Plan 41 GN14 (F5d). The Gmsh element gate's own stored report,
            # whose offending rows a checkMesh verdict cannot carry.
            gate = (result.payload or {}).get('gate') or None
            moved_on = bool((result.payload or {}).get('settings_moved_on'))
            read = True
        except mesh_guard.MeshReplaced as error:
            taken = error       # said as unread now, and read when it is back
        except Exception:
            # A case with no stored report is the common case, not an error,
            # and the operation signals it differently depending on how the
            # case was opened. None of those variants may leave the strip
            # dormant, so the class of failure does not change what is shown.
            logger.debug('no readable quality report for this case',
                         exc_info=True)
        if app.project is not project:
            return      # DP-7869. Another case was opened meanwhile.

        if read:
            MainWindow._sayMeshOutOfDate(self, moved_on)
        published = self._verdictStrip.verdict or {}
        if (report is None and not gate
                and published.get('verdict') not in (None, 'unrated')):
            # A real verdict is already on screen for this mesh; a failed
            # re-read must not downgrade it to "not checked".
            # DP-8597. Or a changed setting put the word on the strip alone.
            said = (self._verdictStrip.state == 'stale'
                    and not published.get('stale'))
            if read and (said != moved_on or moved_on != bool(
                    published.get('settingsMovedOn'))):
                MainWindow._showVerdictOf(
                    self, {**published, 'settingsMovedOn': moved_on})
            if read:
                await MainWindow._meshReportsFollow(self, None, {})
            if taken is not None:
                raise taken
            return

        verdict = with_layer_coverage(
            apply_waivers(verdict_with_gate(report, gate), waivers))
        if moved_on:                                        # DP-8317
            verdict = {**verdict, 'settingsMovedOn': True}
        MainWindow._showVerdictOf(self, verdict)
        # DP-2722. A case opened with its check's sets on disk: the button
        # acts on them, as it does on the sets a check run here wrote.
        if (report is not None and not verdict.get('stale')
                and not MainWindow._checkedCellSets(self)
                and MainWindow._caseMeshOnScreen(self)):
            path = app.project.path
            sets = await MainWindow._setsBeside(path)
            if (sets and app.project is not None and app.project.path == path
                    and not MainWindow._checkedCellSets(self)):
                MainWindow._keepFailedCellSets(self, sets, path)
        # Plan 41 GN23. The failed-cells button follows the gate's offending
        # elements on a native mesh, so it follows the verdict.
        self._refreshQualityActions()
        if read:
            await MainWindow._meshReportsFollow(self, report, verdict)
        if taken is not None:
            raise taken

    async def _verdictOfADamagedMesh(self) -> dict | None:
        """The verdict of a check that could not open the files that are left
        of the case's mesh, or None (DP-9010)."""
        project = app.project
        path = getattr(project, 'path', None)
        if path is None or self.__dict__.get('_lineUnderStep') is not None:
            return None

        def read():
            if not (Path(path) / 'constant' / 'polyMesh').is_dir():
                return None
            return query(app.facadeClient, 'quality.report').payload

        try:
            data = (await MainWindow._readBeside(read) or {}).get('report')
            report = QualityReport.from_dict(data) if data else None
        except Exception:                                   # noqa: BLE001
            logger.debug('no readable quality report', exc_info=True)
            return None
        if (app.project is not project or report is None or report.stale
                or report.mesh_source
                or not is_cannot_open(report.result.stopped)):
            return None
        return verdict_with_gate(report, None)

    def clearMeshVerdict(self, *, keep_note: bool = False,
                         gone: bool = True) -> None:
        self._verdictStrip.clear(keep_note=keep_note)
        self._meshQualityTab.clear()
        MainWindow._outlineFollowsVerdict(self, {})
        # DP-8004, DP-7995. The open reports are of an earlier mesh. *gone*:
        # no other mesh took its place.
        page = MainWindow._meshReportPage(self, 'mesh_check', 'followCheck')
        if page is not None:
            page.followCheck(None, None, gone=gone)
        page = MainWindow._meshReportPage(self, 'mesh_info', 'followMesh')
        if page is not None:
            page.followMesh('', None, gone=gone)

    def showNoMeshReason(self, line: str, *,
                         over_verdict: bool = False) -> None:
        """DP-7218. Why the last run made no mesh, on the no-mesh line."""
        strip = getattr(self, '_verdictStrip', None)
        if strip is not None:
            strip.show_run_note(line, over_verdict=over_verdict)

    def _acceptMeshQuality(self, verdict: dict) -> None:
        """Re-run the publication with the user's recorded acceptance.

        The decision is not applied here: the facade records it as a waiver
        bound to this mesh, refuses anything the verdict does not permit, and
        publishes only then. A GUI that flipped a flag locally would produce
        exactly the untraceable override WP1.4 exists to prevent.
        """
        if not verdict:
            return
        # Plan 50 IP19 (DP-6360). Each question opens without a nested event
        # loop and the next step follows its answer.
        messages.askQuestion(
            self, self.tr('Accept this mesh?'),
            self.tr('This mesh did not meet its quality limits:\n\n%s\n\n'
                    'Accepting it records the decision against this mesh. The '
                    'record lapses if the mesh or the limits change.')
            % str(verdict.get('reason') or ''),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            then=lambda confirmed: MainWindow._askMeshJustification(
                self, verdict, confirmed))

    def _askMeshJustification(self, verdict: dict, confirmed) -> None:
        if confirmed != QMessageBox.StandardButton.Yes:
            return
        # R124. The waiver used to store the app's own failure sentence played
        # back as the reason -- every record read "1107 of 90418 elements are
        # below the requested sicn 0.1", which says what the gate found and
        # nothing about why a human shipped it anyway. The Repair page's
        # `Use as-is` has always asked for written justification first; this is
        # the more consequential of the two decisions. Refusing an empty answer
        # follows that page exactly.
        # R197. `QInputDialog.getMultiLineText` gives a six-line editor
        # that does not wrap: MEASURED here, a typed paragraph became one
        # long line behind a horizontal scrollbar showing its tail. The
        # sentence above promises a reviewer will read this.
        def written(reason):
            if not reason:
                return
            spawn(self._runAcceptedMesh(
                reason, str(verdict.get('run_id') or '')),
                what='Running the accepted mesh')

        JustificationDialog.ask(
            self, self.tr('Why is this mesh acceptable?'),
            self.tr('Explain why this mesh may be used despite failing its '
                    'quality limits. This is recorded against the mesh and is '
                    'what a reviewer will read.'),
            then=written)

    async def _runAcceptedMesh(self, reason: str = '',
                               run_id: str = '') -> None:
        # Plan 30 F-02. The operation was always `mesh.gmsh.run`: accepting a
        # snappy mesh meshed the case with Gmsh instead, or failed outright on
        # a case with no prepared geometry -- either way the user's decision
        # was recorded against a mesh nobody had accepted. Gmsh's gate refuses
        # *before* the mesh is published, so its whole run is what an
        # acceptance re-runs; snappy has already published, so only its QA
        # check is. Each engine names its own route; a listing that cannot be
        # read lands on the engine-neutral check rather than on a guess.
        from foammesh.core.engine.base import accept_quality_route

        try:
            listing = await app.facadeClient.run('mesh.engine.list')
            engines = dict(getattr(listing, 'payload', None) or {})
        except (FacadeError, OSError, ValueError, TypeError):
            logger.debug('the engine listing could not be read', exc_info=True)
            engines = {}
        operation = accept_quality_route(
            engine_from_listing(engines),
            target_solver=engines.get('target_solver'))
        # Plan 31 CP-05 item 4. The Gmsh route accepts a *candidate*, so it
        # has to be told which one. The verdict on screen names it; a verdict
        # that predates this field (a reopened case) is matched to the newest
        # judged run rather than being turned into a fresh mesh.
        parameters = {'accept_quality': True, 'accept_reason': reason}
        if operation == 'mesh.run.accept':
            run_id = run_id or await self._candidateRunId()
            if not run_id:
                # Plan 37 UF20 follow-up: every box a coroutine here opens
                # is opened with no task current (`outside_task`), so its
                # nested loop does not refuse -- and drop -- the tasks it
                # steps.
                await modal(
                    messages.warning,
                    self, self.tr('Not accepted'),
                    self.tr('This case holds no meshing run to accept. Run '
                            'the mesh again and accept the result of that '
                            'run.'))
                return
            parameters = {'run_id': run_id, 'accept_reason': reason}
        # R198. The Gmsh route re-runs `mesh.gmsh.run` end to end -- mesh,
        # publish, checkMesh -- because the decision is recorded by the facade
        # rather than flipped here. MEASURED on tee / gmsh, that is about 90 s
        # during which the Console showed the *previous* run's last line and
        # the only sign of life was a counter in the status bar. The wizard's
        # own run subscribes to JOB_OUTPUT for exactly this reason; so does
        # this one. The snappy route runs only its QA check, which is quick --
        # and is the one route that does not re-mesh anything.
        console = self.consoleView
        unsubscribe = None
        try:
            unsubscribe = app.facadeClient.subscribe(
                Event.JOB_OUTPUT,
                lambda **event: console.append(event.get('line', '')))
            result = await app.facadeClient.run(operation, parameters)
        except Exception as error:                           # noqa: BLE001
            await modal(messages.warning,
                        self, self.tr('Not accepted'), str(error))
            return
        finally:
            if unsubscribe is not None:
                unsubscribe()
        payload = getattr(result, 'payload', {}) or {}
        if getattr(result, 'status', '') != 'accepted':
            await modal(
                messages.warning,
                self, self.tr('Not accepted'),
                str(payload.get('reason') or self.tr('The mesh was refused.')))
            return
        # R198. The accepted run publishes a mesh. Leaving the viewport on the
        # STL with `0 cells` beside it is the same defect R95/R156 fixed for
        # the pipeline runs -- a mesh on disk that the app does not show.
        await self._drawPublishedMesh()
        await MainWindow._nameAcceptedRun(self)
        # R119. The gate verdict this run produced is still the failing one --
        # accepting never rewrote it -- so the strip is shown the override
        # beside it rather than the bare verdict, and reads `waived` from the
        # moment the decision is taken instead of flipping green.
        override = payload.get('quality_override')
        show_run_verdict(self, {**payload, 'quality_verdict': apply_waivers(
            payload.get('quality_verdict') or {},
            [override] if override else [])})

    async def _nameAcceptedRun(self) -> None:
        """DP-7604. Name the run again once its mesh has been accepted.

        The line above the mesh went on reading "candidate, refused on
        quality" and the strip "Gmsh mesh was not accepted".
        """
        from foammesh.core.run_result import result_on_open

        closeNotices(self)
        path = getattr(getattr(app, 'project', None), 'path', None)
        show = getattr(self, 'showRunResult', None)
        if path is None or not callable(show):
            return
        try:
            handle = await asyncio.to_thread(result_on_open, path)
        except OSError:
            logger.debug('the accepted run could not be read', exc_info=True)
            return
        if handle is not None:
            show(handle)

    async def _candidateRunId(self) -> str:
        """The newest run that was judged, for a verdict that names none.

        Only a fallback. A verdict published by a run carries its own
        ``run_id`` (Plan 31 CP-05 item 4) and that is always preferred; this
        covers a case reopened before the run that produced the verdict on
        screen, where the newest judged run *is* the one the strip is
        describing. Returning nothing is a refusal, not a re-mesh.
        """
        try:
            listing = await app.facadeClient.run('mesh.gmsh.runs')
            runs = list((getattr(listing, 'payload', None) or {}).get('runs')
                        or ())
        except (FacadeError, OSError, ValueError, TypeError):
            logger.debug('the run listing could not be read', exc_info=True)
            return ''
        judged = [item for item in runs if item.get('quality_verdict')]
        if not judged:
            return ''
        judged.sort(key=lambda item: str(item.get('started_at') or ''))
        return str(judged[-1].get('run_id') or '')

    async def _drawPublishedMesh(self) -> None:
        """Draw the mesh that was just written to `constant/polyMesh` (time 0).

        A mesh that cannot be drawn does not turn a published run into a failed
        one, so this reports and returns rather than raising.
        """
        manager = getattr(self, 'meshManager', None)
        load = getattr(manager, 'load', None)
        if load is None:
            return
        try:
            await load(0)
        except Exception as error:                           # noqa: BLE001
            logger.warning('the accepted mesh could not be drawn',
                           exc_info=True)
            self.statusBar().showMessage(
                self.tr('The mesh was written but could not be drawn: %s')
                % error, 10000)

    def _updateMenuStates(self):
        # Plan 50 IP13: the disk half comes from the worker-thread cache.
        snapshot = self._actionSnapshot(cached=True)
        for action_id, presentation in self._actionPolicy.evaluate(snapshot).items():
            action = self._policyActions.get(action_id)
            if action is None:
                continue
            action.setEnabled(presentation.enabled)
            action.setVisible(presentation.visible)
            description = action.property('foammeshDescription') or action.text().replace('&', '')
            message = display_unit.in_text(
                presentation.reason or description)
            action.setToolTip(message)
            action.setStatusTip(message)
        self._ui.actionUndo.setText(
            self.tr('&Undo {0}').format(snapshot.undo_label)
            if snapshot.undo_label else self.tr('&Undo'))
        if MainWindow._typedPage(self) is not None:       # DP-9389
            self._ui.actionUndo.setText(self.tr('&Undo typed values'))
            self._ui.actionUndo.setEnabled(True)
        self._ui.actionRedo.setText(
            self.tr('&Redo {0}').format(snapshot.redo_label)
            if snapshot.redo_label else self.tr('&Redo'))
        holdBatchLock(self._ui, getattr(self, '_batchLocked', False))
        self._updateWindowTitle()
        view = getattr(self, '_runDetailsView', None)
        if view is not None and view.isVisible():
            self._refreshHistoryPanel()

    def _pruneStaleScratchCases(self):
        """Sweep the untitled cases the person discarded a week ago.

        DP-7471. A case left by a crash is never swept: the Get started box
        lists it until the person opens it and keeps or discards it. A locked
        case is left for whichever FoamMesh still holds it.
        """
        from foammesh.core.case import prune_stale

        try:
            removed = prune_stale()
        except OSError:
            # Housekeeping never fails a launch.
            logger.debug('could not sweep scratch cases', exc_info=True)
            return
        if removed:
            logger.info('removed %d discarded untitled case(s)', len(removed))

    @staticmethod
    def _removeClosedWorkingFolders(opening=None):
        """DP-8493. Remove, on a thread, the working folders that a case let
        go could not remove because a file in them was in use. Work a crash
        left is kept, and offered when its file is opened."""
        from threading import Thread

        from foammesh.core.case import project_files

        def sweep():
            try:
                project_files.remove_closed_folders(opening)
            except Exception:                               # noqa: BLE001
                # Housekeeping never fails a launch.
                logger.debug('could not remove closed working folders',
                             exc_info=True)
        Thread(target=sweep, name='closed-working-folders',
               daemon=True).start()

    def _updateWindowTitle(self):
        if app.project is None:
            self.setWindowTitle(meshAppProperties.fullName)
            self.setToolTip('')
            return
        self._typedMarked = MainWindow._typedOnPages(self)
        dirty = ' *' if MainWindow._unsaved(self) else ''
        # An untitled case says so in the one place a user always sees. Its
        # folder name is a temporary one they never chose, so showing it as
        # though it were a case name would read as saved work.
        name = (self.tr('Untitled') if app.isScratchCase()
                else app.project.name())
        # Plan 54 Addendum A (AA2). A version file shows its <model>-vN and
        # its own path, never the hidden working folder.
        from foammesh.core.case import project_files
        session = project_files.session_for(app.project.path)
        if session is not None:
            name = session.version
            name = self._withProject(name, session.path)
            if session.read_only:
                name = self.tr('{0} (read-only)').format(name)
        self.setWindowTitle(f'{meshAppProperties.fullName} — {name}{dirty}')
        path = str(session.path if session is not None else app.project.path)
        self.setToolTip(path)
        bar = self.titleBar()
        if bar is not None:
            bar.setToolTip(self.tr('Temporary case, not saved yet')
                           if app.isScratchCase() else path)

    def _pageEditsChanged(self) -> None:
        """DP-7867. An edit on a page set or cleared the unsaved mark."""
        if (app.project is not None and MainWindow._typedOnPages(self)
                != self.__dict__.get('_typedMarked')):
            self._updateWindowTitle()

    @staticmethod
    def _withProject(name: str, path) -> str:
        """``Site A · pump-v3`` when the project folder has another name than
        the case (Plan 57), else the case's name alone."""
        from foammesh.core.case import project
        folder = project.project_of_version(path)
        model = project.parse_version(name)
        if folder is None or model is None:
            return name
        named = project.model_name(folder.name)
        return name if named.casefold() == model[0].casefold() \
            else f'{folder.name} · {name}'

    def _sayStepKept(self, result) -> None:
        """DP-7980. A step was not taken for what is typed on a page.
        DP-8182: nor is any other refusal silent."""
        if getattr(result, 'status', '') != 'failed':
            return
        typed = result.payload.get('error') == 'typed_value_not_saved'
        messages.warning(self, self.tr('Settings not saved') if typed
                         else self.tr('Step not taken'), str(result.message))

    def _typedPage(self):
        ask = getattr(getattr(self, '_stepManager', None),
                      'shownTypedPage', None)
        return ask() if callable(ask) else None

    def _undo(self):
        # C31-12. Undo used to call `undo_sync`, which reached
        # `facade.execute_sync` directly -- it neither queued behind whatever
        # write was in flight nor gave the window back. It is a scheduled
        # write like every other one now, and the status line is written when
        # the facade says what it undid.
        # DP-9389: values typed and not applied are the last thing done
        typed = MainWindow._typedPage(self)
        if typed is not None:
            typed.revert()
            self.statusBar().showMessage(
                self.tr('Took back the typed values, which were not applied '
                        'yet.'), 3000)
            self._updateMenuStates()
            return
        label = app.facadeClient.history_status()['undo_label']

        def undone(result):
            MainWindow._sayStepKept(self, result)
            if (getattr(result, 'payload', None) or {}).get('undone'):
                # DP-8422. The step had this name when it was whole.
                name = app.facadeClient.history_status().get(
                    'redo_label') or label
                MainWindow._sayStepTaken(
                    self, result, self.tr('Undid {0}.').format(name) if name
                    else self.tr('Undid the last step.'))
            self._updateMenuStates()

        MainWindow._stepsMovedByHistory(self)
        submit(app.facadeClient, 'history.undo', {}, then=undone)

    def _redo(self):
        # C31-12. See `_undo`.
        label = app.facadeClient.history_status()['redo_label']

        def redone(result):
            MainWindow._sayStepKept(self, result)
            if (getattr(result, 'payload', None) or {}).get('redone'):
                # DP-8422. The step had this name when it was whole.
                name = app.facadeClient.history_status().get(
                    'undo_label') or label
                MainWindow._sayStepTaken(
                    self, result, self.tr('Redid {0}.').format(name) if name
                    else self.tr('Redid the last step.'))
                MainWindow._standOnStep(self, result)
            self._updateMenuStates()

        MainWindow._stepsMovedByHistory(self)
        submit(app.facadeClient, 'history.redo', {}, then=redone)

    def _standOnStep(self, result) -> None:
        """DP-9025. Going forward opens the step that was brought back: the
        Undo had led to 1. Geometry, and the window stayed there."""
        task_id = result.payload.get('task_id')
        if task_id:
            MainWindow.openLikelyStep(self, task_id)

    def _sayStepTaken(self, result, text) -> None:
        """DP-7830. An Undo or a Redo that replaced a loaded mesh says where
        that mesh is."""
        kept = result.payload.get('loaded_mesh_kept')
        if kept:
            text += ' ' + self.tr('The loaded mesh is kept: use Mesh → '
                                  'Restore previous mesh.')
        self.statusBar().showMessage(text, 10000 if kept else 3000)

    def _historyText(self) -> str:
        """The case's state and artifact history, one line per entry (DP-753).

        DP-6598. Each entry was "2026-12-02 19:32:30  Artifact
        workflow.run_pipeline  [done; recovery: none]" and wrapped over two
        or three lines. It is now one line in plain words, in local time:
        "2 Dec 2026 19:32  Meshing run finished".
        """
        if app.project is None:
            return self.tr('Open a case to see its history.')
        result = query(app.facadeClient, 'history.query', {'limit': 50})
        history = ([{'kind': 'state', **item} for item in result.payload['transactions']] +
                   [{'kind': 'artifact', **item} for item in result.payload['artifacts']])
        history.sort(key=lambda item: item.get('timestamp', ''))
        lines = []
        for item in history[-50:]:
            lines.append(MainWindow.historyLine(self, item))
        # DP-9224. A case made with another's settings carries its history.
        from foammesh.core.case import CaseMetadataError, load_case_metadata
        try:
            source = (load_case_metadata(app.project.path).provenance
                      or {}).get('state_saved_from_name')
        except (CaseMetadataError, AttributeError, OSError):
            source = None
        if source and lines:
            lines.insert(0, self.tr('This case was made from {0}; its older '
                                    'entries are from there.').format(source))
        return ('\n'.join(lines)
                or self.tr('Nothing has been recorded in this case yet: no '
                           'settings changes, runs or exports.'))

    #: DP-6598. What a recorded status reads as, after the entry's name.
    _HISTORY_STATUS = {
        'done': 'finished', 'accepted': 'finished', 'applied': 'finished',
        'committed': '', 'succeeded': 'finished', 'success': 'finished',
        'published': 'finished', 'ok': 'finished',
        'failed': 'failed', 'error': 'failed', 'refused': 'refused',
        'cancelled': 'stopped', 'canceled': 'stopped', 'stopped': 'stopped',
        'rolled_back': 'undone', 'reverted': 'undone',
        'running': 'started', 'pending': 'started', 'started': 'started'}
    #: DP-6598. Operations whose words are not their spelled-out id.
    _HISTORY_NAMES = {
        'mesh.check': 'Mesh check', 'workflow.run_pipeline': 'Meshing run',
        'mesh.restore': 'Mesh restore', 'mesh.publish': 'Mesh publish',
        'mesh.info': 'Mesh information', 'case.save': 'Save',
        # Live capture 2026-12-04: these read "Workflow run stage finished"
        # and "Workflow generate dictionaries finished".
        'workflow.run_stage': 'Mesh stage run',
        'workflow.generate_dictionaries': 'Case file update',
        'export:foammesh': 'FoamMesh file export',
        'edit': 'Settings changed', 'undo': 'Undo', 'redo': 'Redo'}

    def historyLine(self, item: dict) -> str:
        """DP-6598. One history entry as one line of plain words."""
        from foammesh.core.naming import humanise_option
        from foammesh.view.widgets.limited_inputs import tidy_time
        tr = getattr(self, 'tr', None) or (lambda text: text)
        stamp = tidy_time(item.get('timestamp') or '')
        if item.get('kind') == 'artifact':
            operation = str(item.get('operation') or '')
        else:
            operation = str(item.get('action') or '')
        name = MainWindow._HISTORY_NAMES.get(operation)
        if name is None and operation.startswith('export:'):
            name = tr('{0} export').format(
                humanise_option(operation.split(':', 1)[1]))
        if name is None and operation.startswith('workflow.pipeline.'):
            # DP-8733. A part of a run that is no step has a name of its own.
            named = MainWindow.recoveryStepName(operation)
            name = (tr('{0} stage').format(named)
                    if MainWindow.recoveryIsStep(operation) else named)
        if name is None:
            from foammesh.core.facade.stage_history import GEOMETRY_STEPS
            spelled = ' '.join(operation.replace('.', ' ').replace(':', ' ')
                               .replace('_', ' ').split())
            name = (GEOMETRY_STEPS.get(operation)
                    or (humanise_option(spelled) if spelled else '')
                    or tr('Recorded change'))
        status = str(item.get('status') or '').lower()
        word = MainWindow._HISTORY_STATUS.get(
            status, humanise_option(status).lower() if status else '')
        sentence = name if not word else '{0} {1}'.format(name, tr(word))
        return '{0}  {1}'.format(stamp, sentence).strip()

    @qasync.asyncSlot()
    async def showMeshInfo(self):
        if app.project is None:
            return
        project = app.project
        try:
            result = await app.facadeClient.run('mesh.info')
            from foammesh.core.mesh import MeshInfo
            info = MeshInfo.from_dict(result.payload)
        except (FacadeError, OSError, ValueError) as error:
            self.statusBar().showMessage(str(error), 5000)
            return
        if app.project is not project:
            return      # DP-7897. That mesh's case is closed.
        self._dialog = MeshInfoDialog(info, self)
        if hasattr(self, '_outputTabs'):
            self._dialog.setWindowFlags(Qt.WindowType.Widget)
            # `replace`: this builds a fresh dialog from a fresh `mesh.info`
            # run every time. Without it the registry kept the first page and
            # dropped this one, so re-opening Mesh info showed the numbers from
            # whenever it was first opened -- and did nothing visible at all
            # when its tab was already in front.
            self._outputTabs.show(
                'mesh_info', self.tr('Mesh info'), lambda: self._dialog,
                replace=True)
            MainWindow._bringOutputUp(self)
        else:
            self._dialog.open()

    async def _qaOperationName(self) -> str:
        """Which QA operation this project's mesh answers to.

        The rule lives on the engine seam (F-24) so the menu, the QA row, the
        CLI and the facade cannot disagree about which check judges a mesh;
        the facade's own answer is preferred when it can be asked.
        """
        from foammesh.core.engine.base import qa_operation
        from foammesh.view.mesh_check_action import operation_from_listing

        try:
            listing = await app.facadeClient.run('mesh.engine.list')
            payload = dict(getattr(listing, 'payload', None) or {})
        except (FacadeError, OSError, ValueError, TypeError):
            return qa_operation(None)
        return operation_from_listing(payload)

    @qasync.asyncSlot()
    async def _runMeshCheckDashboard(self):
        if app.project is None:
            return
        # Plan 42 SG7. One "Run mesh check" for every mesh. A Gmsh session
        # mesh has no polyMesh behind it, so its check is the judgement of
        # every element against the mesher's limits; any other mesh is
        # checked by the engine's own check below.
        tab = getattr(self, '_meshQualityTab', None)
        if tab is not None and tab.on_session_mesh():
            tab.judge_session_mesh()
            return
        # Plan 28 WP4. Which check depends on the solver the mesh is for: an
        # SU2 project is usually meshed on a machine with no OpenFOAM, and
        # this menu item then only ever produced a runtime error. Both checks
        # file the same report, so everything below is unchanged.
        operation = await self._qaOperationName()
        self.statusBar().showMessage(
            self.tr('Checking the mesh is readable by SU2…')
            if operation == 'quality.su2_readiness'
            else self.tr('Running checkMesh…'))
        MainWindow._selectConsole(self)
        unsubscribe = app.facadeClient.subscribe(
            Event.JOB_OUTPUT,
            lambda **payload: MainWindow._appendConsole(
                self, payload.get('line', '')))
        # Plan 42 SG18. The same submit the Quality page and the footer use;
        # this door only waits for the result so it can draw the console
        # table and the report dialog below.
        from foammesh.view.mesh_check_action import run_mesh_check

        finished = asyncio.get_running_loop().create_future()
        try:
            run_mesh_check(app.facadeClient,
                           lambda result: finished.done()
                           or finished.set_result(result),
                           operation=operation)
            execution = await finished
        finally:
            unsubscribe()
        refusal = getattr(execution, 'error', None)
        if refusal is not None:
            await AsyncMessageBox().warning(
                self, self.tr('Mesh check error'), str(refusal))
            return
        report_result = await app.facadeClient.run('quality.report')
        report_data = report_result.payload.get('report')
        from foammesh.core.quality import QualityReport
        report = QualityReport.from_dict(report_data) if report_data else None
        job = execution.payload.get('job', {})
        # Only a missing report means checkMesh did not finish. The operation
        # reports 'failed' whenever the mesh fails a check, and that case has
        # a report and a verdict -- which is exactly what the user asked for.
        if report is None:
            self.statusBar().showMessage(
                self.tr('checkMesh did not complete: {0}').format(
                    job.get('error') or job.get('status', 'failed')), 8000)
            return
        # DP-7375. The level and its sentence, the same as the strip and the
        # tab show: how good the mesh is, the one thing that matters most and
        # what to do about it.
        verdict = with_layer_coverage(verdict_of_payload(report_result.payload))
        line = for_mesher(verdict.get('levelLine'), MeshQualityTab._engine())
        self.statusBar().showMessage(line, 15000)
        MainWindow._appendConsole(self, '')
        MainWindow._sayInConsole(self, line)
        levels = {str(row.get('measure')): level_word(metric_level(row, verdict))
                  for row in verdict.get('metrics') or ()}
        MainWindow._appendConsole(self, '    {0:<26} {1:>14}  {2:>12}  {3:<9} {4}'.format(
            'indicator', 'critical', 'average', 'level', 'ideal'))
        for indicator in report.result.quality_indicators():
            if indicator['critical'] is None:
                continue
            factor, unit = (display_unit.power_unit(3)
                            if indicator.get('units') == 'm3' else (1.0, ''))
            critical = '{0} {1:g} {2}'.format(
                indicator['critical_kind'], indicator['critical'] * factor,
                unit).rstrip()
            average = ('{0:g}'.format(indicator['average'] * factor)
                       if indicator['average'] is not None else '-')
            MainWindow._appendConsole(self, '    {0:<26} {1:>14}  {2:>12}  {3:<9} {4}'.format(
                indicator['name'], critical, average,
                levels.get(indicator['name'], ''), indicator['ideal']))
            MainWindow._appendConsole(self, ' ' * 8 + indicator['note'])
        for note in verdict.get('levelNotes') or ():
            MainWindow._sayInConsole(self, f'    Note: {note}.')
        for finding in (*report.result.blocking_findings,
                        *report.result.advisory_findings):
            MainWindow._appendConsole(self, f'    In the log: {finding}')
        # DP-8116. A set for each loose piece: a mesh in thousands of pieces
        # held the window for 17 s here.
        project, stamp = app.project, mesh_stamp(app.project.path)
        self.statusBar().showMessage(
            self.tr('Reading the cells the check marked…'))
        try:
            cell_sets = await MainWindow._readBeside(
                lambda: discover_cell_set_files(project.path))
        except (OSError, mesh_guard.MeshReplaced):      # it was taken away
            logger.debug('the sets were not read', exc_info=True)
            cell_sets = {}
        if app.project is not project:
            return
        if mesh_stamp(project.path) != stamp:
            cell_sets = {}              # cell numbers of a mesh that is gone
        self.statusBar().showMessage(line, 15000)
        # What checkMesh -writeSets just wrote is what the toolbar's
        # failed-cells button acts on. Nothing recorded it, so the button was
        # permanently disabled with "no mesh check has written a set yet"
        # immediately after a mesh check had written several.
        # A fresh check is a fresh list; leaving the cursor where the last
        # run left it would open on whichever set happens to sit at that
        # position now.
        MainWindow._keepFailedCellSets(self, cell_sets, app.project.path)
        self._refreshQualityActions()
        if self._meshManager is not None:
            self._meshManager.clearFailedCells()
        raw_log = job.get('output', '')
        if job.get('output_truncated'):
            raw_log += '\n\n[Output truncated; the complete log remains in the case journal.]'
        self._dialog = QualityDashboardDialog(
            report, raw_log, self, verdict=verdict)
        self._meshCheckSets = cell_sets
        self._meshCheckSetsOf = mesh_stamp(app.project.path)
        self._dialog.setSelected.connect(
            lambda name: MainWindow._showSetOfTheCheck(self, name))
        if hasattr(self, '_outputTabs'):
            self._dialog.setWindowFlags(Qt.WindowType.Widget)
            # A key of its own. This used to ask for 'quality', which WP3 had
            # since taken for the permanent Mesh quality tab -- so the registry
            # returned that tab, this dashboard was discarded, and running
            # checkMesh looked like it did nothing whatever. The two are
            # different surfaces: this is one run's full log and set list, that
            # is the standing verdict for the loaded mesh.
            self._outputTabs.show(
                'mesh_check', self.tr('Mesh check'), lambda: self._dialog,
                replace=True)
            MainWindow._bringOutputUp(self)
        else:
            self._dialog.open()
        # The run that just finished is also the freshest answer for the strip.
        self.showMeshVerdict(verdict)
        self._updateMenuStates()

    def _showSetOfTheCheck(self, name) -> None:
        """A set chosen in the open Mesh check tab. DP-8040: of an earlier
        mesh it is said; its numbers name other cells of the one shown."""
        if (app.project is not None
                and mesh_stamp(app.project.path) != self._meshCheckSetsOf):
            self.statusBar().showMessage(self.tr(
                '{0} names cells of an earlier mesh. Check the mesh again.')
                .format(name), 8000)
            return
        self._highlightFailedSet(name, self._meshCheckSets)

    def _highlightFailedSet(self, name, cell_sets):
        if self._meshManager is None or name not in cell_sets:
            self.statusBar().showMessage(
                self.tr('{0} is not a cell set that can be highlighted.').format(name), 5000)
            return
        if self._meshManager.showFailedCells(cell_sets[name], name):
            self.statusBar().showMessage(
                self.tr('Highlighted {0} from {1}.').format(
                    count_text(len(cell_sets[name]), 'failed cell'),
                    name), 8000)

    @qasync.asyncSlot()
    async def _runMeshTransformV13(self, operation):
        if app.project is None:
            return
        # Plan 35 CR7: a cold runtime answers this on a worker thread.
        utility = (await asyncio.to_thread(
            app.capabilities.utility, 'transformPoints')).executable
        # The first transform of a session waits on a cold WSL `transformPoints
        # -help` probe -- measured at 2.6s -- before its dialog can be built.
        # Nothing said so, so the click was indistinguishable from a dead menu
        # item, and a user who moved on never saw the dialog arrive.
        self.statusBar().showMessage(
            self.tr('Preparing mesh {0}…').format(operation))
        try:
            app.project.assertUnchanged()
            info_result, help_result = await asyncio.gather(
                app.facadeClient.run('mesh.info'),
                asyncio.to_thread(app.capabilities.help, 'transformPoints'))
            from foammesh.core.mesh import MeshInfo
            info = MeshInfo.from_dict(info_result.payload)
            if info.is_file:
                raise ValueError(self.tr(
                    'The mesh of this case is a Gmsh file. Only an OpenFOAM '
                    'mesh can be transformed here.'))
            if not help_result.available:
                raise ValueError(help_result.reason)
            fields_present = self._caseHasResultFields(app.project.path)
            field_support = '-rotateFields' in help_result.output
            if fields_present and operation != 'rotate':
                proceed = await messages.askAsync(
                    QMessageBox.Icon.Warning,
                    self, self.tr('Existing result fields'),
                    self.tr('This case contains result fields. The selected transform changes mesh points '
                            'but does not transform those fields. Continue?'),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if proceed != QMessageBox.StandardButton.Yes:
                    self.statusBar().clearMessage()
                    return
            dialog = TransformDialog(
                operation, info, self, fields_present=fields_present,
                field_transform_supported=field_support)
            if await asyncExec(dialog) != dialog.DialogCode.Accepted:
                # "Preparing..." must not outlive the preparation it describes.
                self.statusBar().clearMessage()
                return
            request = dialog.request()
            request.argv(utility, app.project.path)
        except (FacadeError, OSError, ValueError, CaseConflictError) as error:
            # DP-7260: the facade's refusal of `mesh.info` is a RuntimeError.
            self.statusBar().clearMessage()
            text, details = messages.reasonOf(error, self.tr('The transform could not be applied.'))
            await AsyncMessageBox().warning(self, self.tr('Invalid transform'), text, detailedText=details)
            return
        self.statusBar().showMessage(self.tr('Running mesh {0}…').format(operation))
        MainWindow._selectConsole(self)
        from .engine_branch import stage_timeout_parameters
        parameters = {
            'vector': list(request.vector),
            'angle_degrees': request.angle_degrees,
            'pivot': list(request.pivot) if request.pivot else None,
            'transform_fields': request.transform_fields,
            **stage_timeout_parameters(),                      # DP-8878
        }
        unsubscribe = app.facadeClient.subscribe(
            Event.JOB_OUTPUT,
            lambda **payload: MainWindow._appendConsole(
                self, payload.get('line', '')))
        try:
            completed = await app.facadeClient.run(
                f'mesh.transform.{operation}', parameters)
        except FacadeError as error:
            self.statusBar().clearMessage()             # DP-7260
            text, details = messages.reasonOf(error, self.tr('The mesh could not be transformed.'))
            await AsyncMessageBox().warning(self, self.tr('Mesh transform error'), text, detailedText=details)
            return
        finally:
            unsubscribe()
        if completed.status != 'accepted':
            job = completed.payload.get('job', {})
            detail = job.get('error') or job.get('status', 'failed')
            self.statusBar().showMessage(
                self.tr('Mesh {0} failed; the previous mesh was restored: {1}').format(
                    operation, detail), 8000)
        else:
            app.refreshWorkflowResolution()
            # DP-9230. An outcome: the packing of the file does not write
            # over the way back.
            say_outcome(self.statusBar(), self.tr(
                'Mesh {0} completed. Mesh\u00a0\u2192\u00a0Restore previous mesh brings the '
                'old one back.').format(operation), 10000)
            if self._meshManager is not None:
                await self._meshManager.load(0)
        self._updateMenuStates()

    @staticmethod
    def _caseHasResultFields(case_path):
        case = Path(case_path)
        for directory in case.iterdir():
            try:
                float(directory.name)
            except (ValueError, TypeError):
                continue
            if directory.is_dir() and any(path.is_file() for path in directory.iterdir()):
                return True
        return False

    @qasync.asyncSlot()
    async def _loadGeometry(self):
        """Import a model, creating somewhere to put it if there is nowhere.

        This used to return silently with no case open, and the menu entry was
        disabled anyway -- so the most common way to start, "I have a CAD file",
        was the one thing the app would not let you do until you had already
        chosen a folder. And the folder a user actually had was refused by New
        for not being empty and by Open for not being a case.
        """
        made = app.project is None
        if made and not await self._startScratchCase():
            return
        try:
            dialog = await self._stepManager.openGeometryImport()
            if made and hasattr(dialog, 'rejected'):
                # DP-9340: cancelled, the case made for it goes with it
                dialog.rejected.connect(
                    lambda: asyncio.ensure_future(
                        MainWindow._closeUnused(self)))
        except (OSError, RuntimeError, ValueError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('Geometry import error'), str(error))

    async def _closeUnused(self):
        """DP-9340. Close the untitled case in which nothing was done."""
        if app.project is None or app.db.getElements('geometry') \
                or app.facadeClient.history_status().get('can_undo'):
            return
        await self._closeProject(saveChanges=False)

    def _creationRoute(self, engine_id=None, target_solver=None):
        """Plan 54 R1. The target and mesher a case is made with here.

        What is left out is the pair last used (app settings), and OpenFOAM
        + snappyHexMesh before any was. ``ValueError`` for a pair that
        cannot work (SU2 + snappyHexMesh), with the reason.
        """
        from foammesh.core.case import route as case_route
        if isinstance(engine_id, case_route.Route):
            return engine_id
        try:
            last = app.settings.getLastRoute()
        except Exception:  # noqa: BLE001 - settings never stop a new case
            last = None
        return case_route.resolve(engine_id, target_solver, last=last)

    @_brings_a_case
    async def _startScratchCase(self, name='untitled', route=None) -> bool:
        """Open a case in the temporary directory. The one backend for it.

        Every door that opens without a directory comes through here -- File →
        New Untitled, importing a model with nothing open, and the empty-case
        page -- rather than each making its own case a slightly different way.

        Plan 54 R1. The case is made with a target and a mesher: *route*
        (``core.case.route.Route``) when the door asked, else the pair last
        used. A sheet that asks afterwards (the import sheet) starts from it.
        """
        hadCase = getattr(app, 'project', None) is not None
        if not await self._closeProject():
            asked_open.refused(self.tr('The open case was not closed.'))
            return False
        self._clear()
        try:
            if app.createScratchCase(
                    name, route=self._creationRoute(route)) is None:
                await MainWindow._bringBackCase(self, hadCase)
                return False
        except (OSError, ValueError) as error:
            reason = messages.wordsOf(error)                        # DP-8388
            asked_open.refused(reason)
            await MainWindow._bringBackCase(self, hadCase)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), reason)
            return False
        self._projectOpened()
        self.statusBar().showMessage(self.tr(
            'Untitled case in a temporary folder. Save it somewhere before '
            'you close FoamMesh.'), 12000)
        return True

    @qasync.asyncSlot()
    async def _actionNewUntitled(self):
        await self._startScratchCase()

    @qasync.asyncSlot()
    async def _openTerminalHere(self):
        if app.project is None:
            return
        try:
            await app.facadeClient.run('client_shell.terminal')
        except (FacadeError, OSError, RuntimeError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('Terminal error'), str(error))

    @qasync.asyncSlot()
    async def _runMeshRepair(self):
        if app.project is None:
            return
        if not self._actionSnapshot().has_mesh:
            await self._runSurfaceRepair()
            return
        # Plan 35 CR7: probing a cold runtime waits; the window does not.
        utilities = await asyncio.to_thread(self._repairUtilities)
        check_utility = (await asyncio.to_thread(
            app.capabilities.utility, 'checkMesh')).executable
        service = MeshRepairService(utilities, app.jobManager, check_utility=check_utility)
        operations = service.available_operations(app.project.path)
        if not operations:
            self.statusBar().showMessage(
                self.tr('No configured mesh repair utility is available for this case.'), 6000)
            return
        labels = [operation.label for operation in operations]
        selected, accepted = await dialogs.getItemAsync(
            self, self.tr('Mesh repair'), self.tr('Repair operation'), labels, 0, False)
        if not accepted:
            return
        operation = operations[labels.index(selected)]
        cell_set = None
        subset_destination = None
        if operation is RepairOperation.SUBSET_CELLS:
            # DP-9088. Offered from the case, not typed blind.
            sets = await asyncio.to_thread(named_cell_sets, app.project.path)
            if sets:
                cell_set, accepted = await dialogs.getItemAsync(
                    self, self.tr('Subset mesh'), self.tr('Cell set'), sets,
                    0, False)
            else:
                cell_set, accepted = await dialogs.getTextAsync(
                    self, self.tr('Subset mesh'),
                    self.tr('Existing cell-set name'))
            if not accepted:
                return
            parent = await dialogs.getExistingDirectoryAsync(
                self, self.tr('Select parent for subset case'), app.settings.getRecentLocation(),
                QFileDialog.Option.ShowDirsOnly)
            if not parent:
                return
            name, accepted = await dialogs.getTextAsync(
                self, self.tr('Subset mesh'), self.tr('New subset case directory name'),
                text=f'{app.project.name()}-subset')
            if not accepted or not name.strip():
                return
            subset_destination = Path(parent) / name.strip()
        angles = {}
        if operation is RepairOperation.COMBINE_PATCH_FACES:
            from foammesh.core.mesh.repair import (
                CONCAVE_ANGLE, FEATURE_ANGLE)
            for key, usual, label in (
                    ('feature_angle', FEATURE_ANGLE, self.tr(
                        'Join neighbouring faces that meet at less than '
                        '(degrees)')),
                    ('concave_angle', CONCAVE_ANGLE, self.tr(
                        'Keep faces apart where the joined face would bend '
                        'inward by more than (degrees)'))):
                angles[key], accepted = await dialogs.getDoubleAsync(
                    self, self.tr('Combine flat patch faces'), label, usual,
                    0.0, 180.0, 1)
                if not accepted:
                    return

        try:
            preview = service.preview(
                app.project.path, RepairRequest(operation, cell_set, **angles))
        except (OSError, ValueError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('Mesh repair unavailable'), str(error))
            return
        warning = self.tr(
            'This operation creates a verified recovery point before changing the mesh.\n'
            'Command: {0}').format(' '.join(preview.command))
        if preview.configuration_path:
            warning += self.tr('\nConfiguration: {0}').format(preview.configuration_path)
        if operation is RepairOperation.SUBSET_CELLS:
            warning = self.tr('This destructive operation runs only in a new copied case.')
        confirmation = await messages.questionAsync(
            self, self.tr('Run mesh repair'), warning,
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if confirmation != QMessageBox.StandardButton.Ok:
            return
        # Repair raised the Console and then left it empty for the whole run.
        # `mesh.repair` publishes JOB_OUTPUT like every other job -- nothing
        # here was listening -- so a thirty-second renumber was indis-
        # tinguishable from a click that did nothing at all.
        unsubscribe = app.facadeClient.subscribe(
            Event.JOB_OUTPUT,
            lambda **payload: MainWindow._appendConsole(
                self, payload.get('line', '')))
        try:
            app.project.assertUnchanged()
            MainWindow._selectConsole(self)
            prior_report = await asyncio.to_thread(
                MeshCheckService.load_report, app.project.path)
            from .engine_branch import stage_timeout_parameters
            completed = await app.facadeClient.run('mesh.repair', {
                'repair': operation.value, 'cell_set': cell_set,
                'subset_destination': (str(subset_destination)
                                       if subset_destination else None),
                **angles,
                **stage_timeout_parameters(),                  # DP-8878
            })
        except (FacadeError, OSError, ValueError, RuntimeError, CaseConflictError) as error:
            text, details = messages.reasonOf(error, self.tr('The mesh could not be repaired.'))
            await AsyncMessageBox().warning(self, self.tr('Mesh repair error'), text, detailedText=details)
            return
        finally:
            unsubscribe()
        if completed.status != 'accepted':
            # Say *why*. A rollback with no reason is what made a repair that
            # ran, failed validation and restored itself look like a dead menu
            # item; the service already carries the sentence that explains it.
            detail = (completed.payload.get('validation_error') or
                      (completed.payload.get('job') or {}).get('error') or '')
            self.statusBar().showMessage(
                self.tr('Mesh repair failed; the previous mesh was restored: {0}').format(detail)
                if detail else
                self.tr('Mesh repair failed; the previous mesh was restored.'), 12000)
            return
        before = completed.payload['before']
        after = completed.payload['after']
        summary = self.tr(
            '{0} completed. Mesh bytes: {1:,} → {2:,}; patches: {3} → {4}.').format(
                operation.label, before['total_bytes'], after['total_bytes'],
                len(before['boundary_patches']), len(after['boundary_patches']))
        quality = completed.payload.get('quality')
        if quality is not None:
            prior = self.tr('unchecked')
            if prior_report is not None:
                prior = level_word(judge_result(prior_report.result)['level'])
                if prior_report.stale:
                    prior = self.tr('{0} (stale)').format(prior)
            summary += self.tr(' Readiness: {0} → {1}.').format(
                prior, level_word(quality['level'])
                if quality.get('level') else quality['severity'])
            # Per-metric before/after delta from the post-repair re-check.
            if prior_report is not None and completed.payload.get('copied_from') is None:
                try:
                    comparison = await app.facadeClient.run(
                        'quality.compare', {'baseline': prior_report.to_dict()})
                    changed = [
                        self.tr('{0} {1} → {2}').format(
                            metric.replace('_', ' '), item['baseline'], item['current'])
                        for metric, item in comparison.payload['metrics'].items()
                        if item['trend'] in ('improved', 'regressed')]
                    if changed:
                        summary += self.tr(' Quality delta: {0}.').format('; '.join(changed))
                except (FacadeError, OSError, ValueError, RuntimeError, CaseConflictError):
                    pass
        if completed.payload.get('copied_from') is not None:
            await modal(
                messages.information,
                self, self.tr('Subset case created'),
                summary + '\n' + self.tr('New case: {0}').format(
                    completed.payload['case_path']))
        else:
            app.refreshWorkflowResolution()
            if self._meshManager is not None:
                await self._meshManager.load(0)
            self.statusBar().showMessage(summary, 10000)
        self._updateMenuStates()

    #: DP-6630. Operations that run one mesh stage. Their recovery point
    #: keeps the mesh the stage started from (``source.stage``), so the step
    #: that ran is the one after it.
    _STAGE_RUN_OPERATIONS = frozenset(('workflow.run_stage',))

    #: DP-7830. Load mesh, as the recovery point of an import is named.
    _MESH_LOADS = ('native_mesh_import', 'converter')

    @staticmethod
    def recoveryStepName(operation, source=None) -> str:
        """DP-6630. A recovery point's operation as the workflow names it.

        ``workflow.pipeline.layers`` is the Layers step. ``workflow.run_stage``
        is named from the stage snapshot the point keeps (*source*): a point
        that keeps the Snap mesh was taken before the Layers step ran. A
        geometry operation has its history label; anything else is spelled
        in words.
        """
        from foammesh.core.facade.stage_history import GEOMETRY_STEPS, STAGE_NAMES
        from foammesh.core.mesh.mesh_stage import step_name
        from foammesh.core.naming import humanise_option
        text = str(operation or '').strip()
        if not text:
            return ''
        if text in GEOMETRY_STEPS:
            return GEOMETRY_STEPS[text]
        if text in MainWindow._STAGE_RUN_OPERATIONS:
            ran = MainWindow.stageAfter(
                (source or {}).get('stage') if isinstance(source, dict) else None)
            return STAGE_NAMES.get(ran, '') if ran else ''
        if text.partition(':')[0] in MainWindow._MESH_LOADS:
            return 'Load mesh'                                  # DP-7830
        node = text.rsplit('.', 1)[-1]
        if node in STAGE_NAMES:
            return STAGE_NAMES[node]
        if step_name(node) != node:
            return step_name(node)                              # DP-8733
        return humanise_option(node.replace('_', ' ')) or text

    @staticmethod
    def stageAfter(stage) -> str:
        """DP-6630. The mesh stage that reads *stage*'s mesh, or ''."""
        from foammesh.core.jobs.stage_snapshots import PREDECESSOR, STAGE_ORDER
        stage = str(stage or '')
        if stage not in STAGE_ORDER:
            return ''
        # The staged order (Castellation after the base grid, not the
        # all-in-one snappyHexMesh run, which keeps no stage of its own).
        following = [name for name in STAGE_ORDER
                     if PREDECESSOR.get(name) == stage]
        return following[0] if following else ''

    #: DP-8733. What was done to the mesh by a part of a run that is no step
    #: of the workflow, for "the copy saved before ...".
    _PARTS_OF_RUN = {
        'decomposePar': 'the mesh was split for the parallel run',
        'reconstructPar': 'the parts of the parallel mesh were joined',
        'reconstructSnap': 'the parts of the parallel mesh were joined',
        'createNonConformalCouples': 'the interfaces were joined'}

    @staticmethod
    def _partOfRun(operation) -> str:
        node = str(operation or '').rsplit('.', 1)[-1]
        return MainWindow._PARTS_OF_RUN.get(node.rstrip('0123456789'), '')

    @staticmethod
    def recoveryIsStep(operation, source=None) -> bool:
        """True when the point's step is a workflow step ("the Layers step")."""
        text = str(operation or '')
        if MainWindow._partOfRun(text):
            return False
        return bool(MainWindow.recoveryStepName(text, source)) and (
            text.startswith('workflow.pipeline.')
            or text in MainWindow._STAGE_RUN_OPERATIONS)

    def restoreQuestionText(self, payload) -> str:
        """DP-6630. The restore question in plain words, in local time."""
        from foammesh.view.widgets.limited_inputs import tidy_time
        tr = getattr(self, 'tr', None) or (lambda text: text)
        operation, source = payload.get('operation'), payload.get('source')
        step = MainWindow.recoveryStepName(operation, source)
        stamp = tidy_time(payload.get('created_at') or '')
        day, _, clock = stamp.rpartition(' ')
        when = ''
        if day and ':' in clock:
            when = tr(', on {0} at {1}').format(day, clock)
        part = MainWindow._partOfRun(operation)
        if part:
            first = tr('Replace the current mesh with the copy saved before '
                       '{0}{1}?').format(tr(part), when)
        elif step and MainWindow.recoveryIsStep(operation, source):
            first = tr('Replace the current mesh with the copy saved before '
                       'the {0} step ran{1}?').format(step, when)
        elif step:
            first = tr('Replace the current mesh with the copy saved before '
                       '{0} ran{1}?').format(step, when)
        elif str(operation or '') in MainWindow._STAGE_RUN_OPERATIONS:
            first = tr('Replace the current mesh with the copy saved before '
                       'the last mesh step ran{0}?').format(when)
        else:
            first = tr('Replace the current mesh with the copy saved before '
                       'the last step ran{0}?').format(when)
        return first + ' ' + tr('This is not Undo, and the mesh check will '
                                'need to run again.')

    def restoredText(self, payload) -> str:
        """DP-6630. The status line after a restore, in the same words."""
        tr = getattr(self, 'tr', None) or (lambda text: text)
        operation, source = payload.get('operation'), payload.get('source')
        step = MainWindow.recoveryStepName(operation, source)
        part = MainWindow._partOfRun(operation)
        if part:
            return tr('Restored the mesh saved before {0}.').format(tr(part))
        if step and MainWindow.recoveryIsStep(operation, source):
            return tr('Restored the mesh saved before the {0} step ran.').format(step)
        if step:
            return tr('Restored the mesh saved before {0} ran.').format(step)
        return tr('Restored the previous mesh.')

    @qasync.asyncSlot()
    async def _restorePreviousMesh(self):
        if app.project is None:
            return
        recovery = await app.facadeClient.run('mesh.recovery.list')
        # DP-7830. The copy the restore puts back. The question named the last
        # of the list, which is in no order of time.
        restores = recovery.payload.get('restores')
        payload = next((
            point for point in recovery.payload.get('recovery_points', ())
            if point.get('recovery_id') == restores), None)
        if payload is None:
            await AsyncMessageBox().warning(
                self, self.tr('Restore previous mesh'),
                self.tr('No verified previous-mesh recovery point is available.'))
            self._updateMenuStates()
            return
        # DP-6630. The question named an internal stage id, a raw ISO time
        # with microseconds and "artifact restore", and Yes (which replaces
        # the mesh) was the primary button. Now: the step as the workflow
        # shows it, local time, Restore / Cancel with Cancel the default.
        # The answer is still Yes (Restore) or not, so the seam and the
        # local API's ``mesh.restore`` route are unchanged.
        confirmation = await messages.questionAsync(
            self, self.tr('Restore previous mesh'),
            MainWindow.restoreQuestionText(self, payload),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
            dress={'labels': {QMessageBox.StandardButton.Yes: self.tr('Restore')},
                   'primary': QMessageBox.StandardButton.Cancel})
        if confirmation != QMessageBox.StandardButton.Yes:
            return
        try:
            app.project.assertUnchanged()
            outcome = await app.facadeClient.run(
                'mesh.restore', {'recovery_id': restores} if restores else {})
        except (FacadeError, OSError, ValueError, CaseConflictError) as error:
            await AsyncMessageBox().warning(
                self, self.tr('Restore previous mesh failed'), str(error))
            return
        app.refreshWorkflowResolution()
        if self._meshManager is not None:
            self._meshManager.clearFailedCells()
            await self._meshManager.load(0)
        # DP-6630. The status line named the raw operation id
        # ("workflow.run_stage"); it names the step, as the question did.
        restored = (outcome.payload or {}).get('operation')
        named = (payload if not restored or restored == payload.get('operation')
                 else {'operation': restored})
        self.statusBar().showMessage(MainWindow.restoredText(self, named), 8000)
        self._updateMenuStates()

    async def _runSurfaceRepair(self):
        surfaces = {
            g_id: geometry for g_id, geometry in app.db.getElements('geometry').items()
            if geometry.value('shape') == Shape.TRI_SURFACE_MESH.value
            and geometry.value('path')
        }
        if not surfaces or self._geometryManager is None:
            self.statusBar().showMessage(
                self.tr('No imported surface geometry is available for repair.'), 6000)
            return
        locked = app.facadeClient.geometry_refusal('geometry.repair.apply')
        if locked:                                              # DP-8656
            # Said once, first. A repaired copy changes nothing in the case,
            # so that way stays open; replacing is not offered below.
            goOn = await messages.questionAsync(
                self, self.tr('Geometry repair'),
                locked + '\n\n' + self.tr(
                    'A repaired copy can still be saved to a file.'),
                QMessageBox.StandardButton.Ok
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Ok)
            if goOn != QMessageBox.StandardButton.Ok:
                return
        # DP-9465. A repair is of a whole geometry of the case, the one the
        # mesher reads; its surfaces one by one are open where they meet.
        stored = await asyncio.to_thread(MainWindow._storedGeometries)
        choices, seen = [], set()
        for g_id, geometry in surfaces.items():
            entry = stored.get(str(geometry.value('geometryId') or ''))
            if entry is None:
                choices.append((geometry.value('name'), g_id, None))
            elif entry['geometry_id'] not in seen:
                seen.add(entry['geometry_id'])
                choices.append((entry.get('name'), g_id, entry))
        labels = [f'{name} [{g_id}]' for name, g_id, _entry in choices]
        selected, accepted = await dialogs.getItemAsync(
            self, self.tr('Geometry repair'), self.tr('Surface'), labels, 0, False)
        if not accepted:
            return
        name, g_id, entry = choices[labels.index(selected)]
        # Plan 26 WP7.1. This menu offered three operations; the catalogue it
        # now uses has eight, ordered by risk band so a user can tell what is
        # safe to apply blindly from what moves geometry.
        operations = sorted(
            TESSELLATED_ACTIONS,
            key=lambda name: (TESSELLATED_ACTIONS[name].band, name))
        labels = [
            f'{name}  —  {REPAIR_BANDS[TESSELLATED_ACTIONS[name].band][0]}'
            for name in operations]
        operation_label, accepted = await dialogs.getItemAsync(
            self, self.tr('Geometry repair'), self.tr('Operation'),
            labels, 0, False)
        if not accepted:
            return
        operation = operations[labels.index(operation_label)]
        hole_size = 1e6
        if operation == 'tess.fill_holes':
            hole_size, accepted = await dialogs.getDoubleAsync(
                self, self.tr('Fill surface holes'),
                self.tr('Maximum hole size ({0})').format(
                    display_unit.current()),
                *map(display_unit.to_display, (1e6, 1e-12, 1e18)), 6)
            if not accepted:
                return
            hole_size = display_unit.from_display(hole_size)
        try:
            if entry is None:
                surface = self._geometryManager.polyData(g_id)
            else:
                from foammesh.core.geometry.store import surface_of
                surface = await asyncio.to_thread(surface_of, entry)
            result = await asyncio.to_thread(
                apply_action, surface, operation, hole_size=hole_size)
        except (OSError, ValueError) as error:
            text, details = messages.reasonOf(error, self.tr('The geometry could not be repaired.'))
            await AsyncMessageBox().warning(self, self.tr('Geometry repair error'), text, detailedText=details)
            return
        before_counts = {item.kind: item.count for item in result.before.findings}
        after_counts = {item.kind: item.count for item in result.after.findings}
        summary = self.tr(
            'Before score: {0}/100\nAfter score: {1}/100\n'
            'Open edges: {2} → {3}\nNon-manifold edges: {4} → {5}\n'
            'Duplicate points: {6} → {7}\n\n').format(
                result.before.score, result.after.score,
                before_counts.get('open_edges', 0), after_counts.get('open_edges', 0),
                before_counts.get('non_manifold_edges', 0),
                after_counts.get('non_manifold_edges', 0),
                before_counts.get('duplicate_points', 0),
                after_counts.get('duplicate_points', 0))
        answers = (QMessageBox.StandardButton.No
                   | QMessageBox.StandardButton.Cancel)
        if not locked:
            answers |= QMessageBox.StandardButton.Yes
            summary += self.tr('Yes: replace the working surface') + '\n'
        summary += self.tr('No: save a repaired copy\nCancel: keep unchanged')
        choice = await messages.questionAsync(
            self, self.tr('Geometry repair preview'), summary, answers,
            QMessageBox.StandardButton.Cancel)
        if choice not in (QMessageBox.StandardButton.Yes,
                          QMessageBox.StandardButton.No):
            return
        if choice == QMessageBox.StandardButton.No or locked:
            path, _ = await dialogs.getSaveFileNameAsync(
                self, self.tr('Save repaired geometry copy'),
                str(app.project.path / f'{name}-repaired.stl'),
                self.tr('STL surface (*.stl);;OBJ surface (*.obj)'))
            if path:
                try:
                    # DP-362. The copy keeps the name the surface is known
                    # by, so an STL saved here can still be keyed on.
                    await asyncio.to_thread(
                        partial(write_surface, result.polydata, path,
                                solid_name=name))
                    self.statusBar().showMessage(
                        self.tr('Saved repaired geometry copy to {0}.').format(path), 8000)
                except (OSError, ValueError) as error:
                    await AsyncMessageBox().warning(
                        self, self.tr('Save repaired geometry error'), str(error))
            return
        if entry is not None:
            await MainWindow._replaceStoredGeometry(
                self, entry, operation, hole_size)
            return
        data = app.facadeClient.checkout()
        data.updateGeometryPolyData(surfaces[g_id].value('path'), result.polydata)
        try:
            await app.facadeClient.commit_working_copy(
                data, action=f'repair geometry: {operation}',
                target=str(g_id))
        except FacadeError as error:
            # DP-7925. The step may have locked while the questions stood.
            await AsyncMessageBox().warning(
                self, self.tr('Geometry repair error'),
                self.tr('Not saved: {0}').format(error))
            return
        self._geometryManager.update(g_id, result.polydata)
        self._geometryManager.applyToDisplay()
        self.statusBar().showMessage(self.tr('Working surface replaced with repaired geometry.'), 6000)
        self._updateMenuStates()

    @staticmethod
    def _storedGeometries() -> dict:
        """The geometries of the open case by id, as the mesher reads them."""
        from foammesh.core.geometry import GeometryArtifactStore
        return {str(entry['geometry_id']): entry for entry in
                GeometryArtifactStore(app.project.path).entries()}

    async def _replaceStoredGeometry(self, entry, operation, hole_size):
        """DP-9465. Write the repair as the next revision of *entry*, as the
        Preparation page does. Only the picture was replaced before, and the
        mesher read the broken surface."""
        params = ({'max_hole_size': hole_size}
                  if operation == 'tess.fill_holes' else {})
        plan = {'geometry_id': entry['geometry_id'], 'route': 'tessellated',
                'base_revision': int(entry['revision']),
                'actions': [{'action': operation, 'params': params,
                             'enabled': True}]}
        try:
            await app.facadeClient.run('geometry.repair.apply', {'plan': plan})
        except (FacadeError, OSError, RuntimeError, ValueError) as error:
            text = str((getattr(error, 'details', None) or {}).get('error')
                       or error)
            if 'repair_no_effect' in text:
                self.statusBar().showMessage(self.tr(
                    'This repair changes nothing in the surface.'), 6000)
                return
            await AsyncMessageBox().warning(
                self, self.tr('Geometry repair error'),
                self.tr('Not saved: {0}').format(display_unit.in_text(text)))
            return
        self.showStoredGeometry()
        self.statusBar().showMessage(self.tr('Working surface replaced with repaired geometry.'), 6000)
        self._updateMenuStates()

    @qasync.asyncSlot()
    async def _loadNativeMesh(self):
        if app.project is None:
            return
        utilities = await asyncio.to_thread(self._converterUtilities)
        service = ConverterImportService(utilities, app.jobManager)
        dialog = MeshImportDialog(service.import_entries(), self)
        if await asyncExec(dialog) != dialog.DialogCode.Accepted:
            return
        entry = dialog.selected_entry()
        if entry is None:
            return
        if entry.entry_id == 'native':
            await self._loadNativeMeshFromCase()
            return
        if entry.entry_id == FOAMMESH_HANDOFF_ENTRY:   # Plan 54 AA3
            await MainWindow._loadFoamMeshHandoff(self)
            return

        fmt = ConverterFormat(entry.entry_id)
        source, _ = await dialogs.getOpenFileNameAsync(
            self, self.tr('Select {0}').format(fmt.label), app.settings.getRecentLocation(), fmt.file_filter())
        if not source:
            return
        question = MeshUnitDialog(
            await asyncio.to_thread(mesh_file_size, fmt, source), self)
        if await asyncExec(question) != question.DialogCode.Accepted:
            return
        try:
            app.project.assertUnchanged()
            MainWindow._selectConsole(self)
            completed = await app.facadeClient.run(
                'mesh.import.converter', {
                    'format': fmt.value, 'source': source,
                    'unit': question.unit()})
        except (FacadeError, OSError, RuntimeError, ValueError, CaseConflictError) as error:
            text, details = messages.reasonOf(error, self.tr('The mesh could not be converted.'))
            await AsyncMessageBox().warning(self, self.tr('Mesh conversion error'), text, detailedText=details)
            return
        if completed.status != 'accepted':
            detail = (completed.payload.get('validation_error') or
                      completed.payload.get('job', {}).get('error') or 'conversion failed')
            recovery = (self.tr('The previous mesh was restored.')
                        if completed.payload.get('restored') else
                        self.tr('No replacement mesh was committed.'))
            await AsyncMessageBox().warning(
                self, self.tr('Mesh conversion failed'), f'{detail}\n{recovery}')
            return
        app.refreshWorkflowResolution()
        self._stepManager.load()
        if self._meshManager is not None:
            await self._meshManager.load(0)
        await self._showConversionSummary(fmt, completed)
        self._updateMenuStates()

    async def _showConversionSummary(self, fmt, completed):
        """§13.2 step 8: conversion warnings plus a patch summary after commit."""
        lines = [self.tr('{0} conversion completed.').format(fmt.label)]
        try:
            path = app.project.path
            info = await asyncio.to_thread(
                mesh_guard.read_aside, path,
                lambda: MeshInfoService().inspect(path))
        except (OSError, ValueError, mesh_guard.MeshReplaced):
            info = None
        if info is not None:
            names = ', '.join(info.boundary_patches[:8])
            if len(info.boundary_patches) > 8:
                names += ', ...'
            lines.append(self.tr('Patches ({0}): {1}').format(len(info.patches), names))
            if info.cells is not None:
                lines.append(self.tr('Cells: {0:,}').format(info.cells))
            if getattr(info, 'bounds', None) is not None:
                lines.append(self.tr(
                    'Size: {0} (the file was read in {1})').format(
                        size_text(info.bounds.span),
                        completed.payload.get('unit') or 'm'))
        warnings = (*completed.warnings, *extract_converter_warnings(
            completed.payload.get('job', {}).get('output', '')))
        if warnings:
            lines.append('')
            lines.append(self.tr('Converter warnings:'))
            lines.extend(warnings)
        await AsyncMessageBox().information(self, self.tr('Mesh conversion'), '\n'.join(lines))

    @staticmethod
    def _converterUtilities():
        return {
            fmt.utility_name: capability.executable
            for fmt in ConverterFormat
            if (capability := app.capabilities.utility(fmt.utility_name)).available
            and capability.executable is not None
        }

    async def _loadNativeMeshFromCase(self):
        source = await dialogs.getExistingDirectoryAsync(
            self, self.tr('Select OpenFOAM mesh case'), app.settings.getRecentLocation(),
            QFileDialog.Option.ShowDirsOnly)
        if not source:
            return
        # §13.1 native import contract: ask copy versus replace explicitly.
        box = messages.box(self)
        box.setWindowTitle(self.tr('Import native mesh'))
        box.setText(self.tr('How should the selected polyMesh be imported?'))
        replace = box.addButton(self.tr('Replace current mesh'), QMessageBox.ButtonRole.AcceptRole)
        copy = box.addButton(self.tr('Import into new case copy'), QMessageBox.ButtonRole.ActionRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)  # destructive choice is never the default
        box.setInformativeText(self.tr(
            'Replace keeps the current mesh as a recovery copy. '
            'A new case copy leaves this case untouched.'))
        await asyncExec(box)
        if box.clickedButton() is replace:
            await self._replaceNativeMesh(source)
        elif box.clickedButton() is copy:
            await self._importNativeMeshIntoCopy(source)

    async def _loadFoamMeshHandoff(self, source=None):
        """Plan 54 AA3. Load mesh → FoamMesh hand-off: the OpenFOAM mesh
        of a ``.foammesh`` hand-off (Export → FoamMesh file) replaces the
        case's mesh, which is kept as a recovery copy
        (``mesh.import.foammesh``)."""
        if source is None:
            source, _ = await dialogs.getOpenFileNameAsync(
                self, self.tr('Select FoamMesh hand-off'),
                app.settings.getRecentLocation(),
                self.tr('FoamMesh hand-off (*.foammesh)'))
        if not source:
            return False
        if Path(source).is_file():
            # DP-9138: a file that is no hand-off is said before the question
            from foammesh.core.import_export import foammesh_import
            try:
                foammesh_import.describe_handoff(source)
            except (foammesh_import.FoamMeshExportError, OSError,
                    ValueError) as error:
                await AsyncMessageBox().warning(
                    self, self.tr('Mesh import error'), str(error))
                return False
        confirmation = await messages.questionAsync(
            self, self.tr('Load FoamMesh hand-off'),
            self.tr('Replace the mesh of this case with the mesh in {0}? '
                    'The current mesh is kept as a recovery copy.').format(
                        Path(source).name),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel)
        if confirmation != QMessageBox.StandardButton.Ok:
            return False
        try:
            app.project.assertUnchanged()
            await app.facadeClient.run('mesh.import.foammesh',
                                       {'source': str(source)})
        except (FacadeError, OSError, ValueError, CaseConflictError) as error:
            text, details = messages.reasonOf(
                error, self.tr('The hand-off could not be loaded.'))
            await AsyncMessageBox().warning(
                self, self.tr('Mesh import error'), text, detailedText=details)
            return False
        app.refreshWorkflowResolution()
        self._stepManager.load()
        if self._meshManager is not None:
            await self._meshManager.load(0)
        self.statusBar().showMessage(
            self.tr('Loaded the mesh of {0}.').format(Path(source).name), 5000)
        self._updateMenuStates()
        return True

    async def _replaceNativeMesh(self, source):
        try:
            app.project.assertUnchanged()
            imported = await app.facadeClient.run(
                'mesh.import.native', {'source': source})
        except (FacadeError, OSError, ValueError, CaseConflictError) as error:
            text, details = messages.reasonOf(error, self.tr('The mesh could not be imported.'))
            await AsyncMessageBox().warning(self, self.tr('Mesh import error'), text, detailedText=details)
            return
        app.refreshWorkflowResolution()
        self._stepManager.load()
        if self._meshManager is not None:
            await self._meshManager.load(0)
        self.statusBar().showMessage(self.tr('Native mesh import completed.'), 5000)
        self._updateMenuStates()
        said = getattr(imported, 'warnings', ())
        if said:                                                # DP-7825
            await AsyncMessageBox().information(
                self, self.tr('Import native mesh'), '\n'.join(said))

    async def _newVersionTarget(self, title, note=None):
        """DP-6912. Where a copy of the open case goes as a version file:
        ``(destination, project)``. Inside a project it is the model's next
        ``<model>-vN.foammesh`` with no question; outside one the project
        sheet asks for the folder (as Save case does). None on Cancel."""
        from foammesh.core.case import project as projects
        current = Path(app.project.path)
        model = projects.model_of_case(current, app.project.name())
        project = projects.project_of_version(current)
        if project is not None:
            return (await asyncio.to_thread(
                projects.next_version, project, model), Path(project))
        dialog = NewProjectDialog(
            self, title, MainWindow._recentLocation(),
            note=note, projectVersion=model, mode='save')
        if await asyncExec(dialog) != QDialog.DialogCode.Accepted:
            return None
        if dialog.projectPath() is None:
            return None
        return Path(dialog.projectPath()), Path(dialog.projectFolder())

    async def _closeNewFile(self, destination) -> None:
        """A version file made beside the open case and not opened: packed
        already, so its working folder goes."""
        from foammesh.core.case import project_files
        session = project_files.session_for(destination)
        if session is not None:
            await asyncio.to_thread(session.close, save=False, remove=True)

    @_brings_a_case(kind=case_coming.SAVING)
    async def _importNativeMeshIntoCopy(self, source):
        # DP-6912. The copy is the next version file of the project (or of
        # the project folder the sheet asks for), not a case folder: a
        # folder case is not opened by this FoamMesh (Plan 54 A5).
        if not await MainWindow._savePageEdits(self):
            return
        target = await MainWindow._newVersionTarget(
            self, self.tr('Import into new case copy'),
            self.tr('The mesh is imported into a new version of this case; '
                    'this case is left untouched.'))
        if target is None:
            return
        destination, project = target
        warned = []                                             # DP-7825
        try:
            await MainWindow._caseIntoNewFile(
                self, destination, project, carry_history=False,
                operation='mesh.import.native', warned=warned,
                parameters={'source': source}, into='copy_destination',
                written_key='target_case', held_state=True,
                title=self.tr('Import into new case copy'))
        except CopyCancelled as error:
            self.statusBar().showMessage(str(error), 8000)
            return
        except (FacadeError, OSError, ValueError, FileExistsError) as error:
            text, details = messages.reasonOf(error, self.tr('The mesh could not be imported.'))
            case_coming.let_go(self)
            await AsyncMessageBox().warning(self, self.tr('Mesh import error'), text, detailedText=details)
            return
        open_copy = await messages.questionAsync(
            self, self.tr('Import complete'), '\n\n'.join((*warned, self.tr(
                'Imported the mesh into {0}. Open that case now?').format(
                    destination))),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if open_copy == QMessageBox.StandardButton.Yes:
            await self._openProject(str(destination))
        else:
            await MainWindow._closeNewFile(self, destination)
            self.statusBar().showMessage(
                self.tr('Imported mesh into new case {0}.').format(
                    destination), 8000)

    async def _picturesWritten(self) -> None:
        """DP-8740. A picture still being written is waited for: the case it
        goes in is about to be closed or copied."""
        from foammesh.rendering import label_pass
        await label_pass.all_written()

    @qasync.asyncSlot()
    async def _saveProjectAs(self):
        await MainWindow._picturesWritten(self)
        if app.project is None or not await MainWindow._savePageEdits(self):
            return
        if app.isScratchCase():
            await self._relocateScratchCase()
            return
        if not await MainWindow._writeCase(self):
            return
        # Plan 53 (DP-6726, C4a). Inside a project, Save case as makes the
        # next version with no question and opens it. Outside one (a case
        # saved before Plan 53), the sheet asks for a project folder only.
        from foammesh.core.case import project as projects
        current = Path(app.project.path)
        folder = projects.project_of_case(current)
        reason = await asyncio.to_thread(
            projects.unusable_reason, folder) if folder else None
        if folder is not None and reason is None:
            await self.saveNextVersion(folder)
            return
        model = projects.model_of_case(current, app.project.name())
        dialog = NewProjectDialog(
            self, self.tr('Save case as'),
            MainWindow._recentLocation(),
            note=reason, projectVersion=model, mode='save')
        if await asyncExec(dialog) != QDialog.DialogCode.Accepted:
            return
        if dialog.projectPath() is None:
            return
        await self.saveNextVersion(dialog.projectFolder(),
                                   destination=dialog.projectPath())

    @_brings_a_case(kind=case_coming.SAVING,
                    refused=lambda project, **_named: {
                        'saved': False, 'path': None, 'project': str(project),
                        'version': None, 'working_folder': None,
                        'mesh_packed': None})
    async def saveNextVersion(self, project, *, destination=None,
                              ask=True) -> dict:
        """Plan 53. Copy the open saved case to the next version of its
        project and open it; says what became of it.

        One callable outside the menu slot (Plan 54's Change mesher makes a
        new version here too). *destination* is the version folder the sheet
        already showed; left out, it is the next one in *project*. With
        ``ask`` False (the local API) a copy that fails raises with the
        reason instead of showing it.
        """
        from foammesh.core.case import project as projects
        await MainWindow._picturesWritten(self)
        answer = {'saved': False, 'path': None, 'project': str(project),
                  'version': None, 'working_folder': None,
                  'mesh_packed': None}
        current = Path(app.project.path)
        if destination is None:
            destination = await asyncio.to_thread(
                projects.next_version, project,
                projects.model_of_case(current, app.project.name()))
        destination = Path(destination)
        back = MainWindow._reopenPath(self)
        # Plan 54 Addendum A (AA2). The version is a .foammesh file: the case
        # is copied into the file's working folder, its project recorded
        # there, and the folder packed into the file, which is then opened.
        try:
            MainWindow._refuseUnreadableCopy(self)
            session = await MainWindow._caseIntoNewFile(
                self, destination, project, carry_history=False)
        except CopyCancelled as error:
            if not ask:
                raise
            self.statusBar().showMessage(str(error), 8000)
            return answer
        except (FacadeError, OSError, ValueError, FileExistsError) as error:
            if not ask:
                raise
            text, details = messages.reasonOf(error, self.tr('The case could not be copied.'))
            case_coming.let_go(self)
            await AsyncMessageBox().warning(self, self.tr('Copy error'), text, detailedText=details)
            return answer
        # DP-7476. The new version holds every change, so the close of this
        # one asks nothing about them; its folder goes once the new one is
        # open, and gives the changes back when that does not open.
        if not ask and MainWindow._changedSinceCopy(self):
            # Nobody to ask what becomes of those changes.
            await MainWindow._closeNewFile(self, destination)
            raise ValueError(MainWindow._notInTheCopy(self, destination))
        before = MainWindow._fileSession(self)
        if (before is not None and not MainWindow._unsaved(self)
                and await asyncio.to_thread(before.refusal)):
            # DP-7459. Its close writes nothing into a file changed outside.
            before.kept_elsewhere()
        # DP-7970. A change that was saved too: its close asks nothing.
        left_there = (MainWindow._changedSinceCopy(self)
                      and not MainWindow._unsaved(self))
        self._copiedFrom = back
        try:
            opened = await MainWindow._openNewVersion(
                self, destination, back, ask=ask)
        finally:
            self._copiedFrom = self._copiedLeft = self._copyHolds = None
        if opened and before is not None:
            await asyncio.to_thread(before.let_left_go)
        if not opened:
            self.statusBar().showMessage(self.tr(
                'Saved to {0}, but it could not be opened; this is still the '
                'case it was saved from.').format(destination), 15000)
            return answer
        answer.update(session.answer())
        answer.update(saved=True, path=str(destination),
                      version=destination.stem)
        said = self.tr('Saved as {0} in {1}.').format(
            destination.name, destination.parent)
        moved = MainWindow._exportsMoved(self, before) if before else ''
        if left_there:
            moved = self.tr(
                'A change saved while it was written is in {0} only. {1}'
            ).format(Path(back).name, moved)
        self.statusBar().showMessage(f'{said} {moved}'.rstrip(),
                                     15000 if moved else 8000)
        return answer

    def _refuseUnreadableCopy(self):
        """DP-6988. Raise ``ValueError`` when the open case holds a value a
        case is not opened with, before a copy of it is written: the copy
        could not be opened."""
        read = getattr(getattr(app, 'db', None), 'readError', None)
        error = read() if read is not None else None
        if error is not None:
            raise ValueError(
                f'The case was not saved as a new version, because that '
                f'version could not be opened: the value at '
                f'"{error.fieldPath}" {error.message}. Set it, or remove that '
                f'entry, and save again. This case is still open.')

    def _notInTheCopy(self, destination) -> str:
        return self.tr(
            '{0} was written, but this case was changed while that was done, '
            'and the change is not in it. This case is still open; save it '
            'again to keep the change.').format(Path(destination).name)

    async def _openNewVersion(self, destination, back, *, ask=True) -> bool:
        """Open the version file *destination* just written; whether it is
        the open case now.

        DP-6988. Opening closes the case it was copied from first, so a
        version that did not open left the window with no case. *back* (what
        opened that case) is opened again then. With ``ask`` False nothing is
        shown and the reason is raised. Either way it is the same case, for
        what was begun in it as well (DP-8104).
        """
        from contextlib import nullcontext
        moving = getattr(getattr(app, 'facadeClient', None), 'moving',
                         nullcontext)
        with moving():
            return await MainWindow._openAtNewPlace(
                self, destination, back, ask=ask)

    async def _openAtNewPlace(self, destination, back, *, ask) -> bool:
        reason = None
        if ask:
            await self._openProject(str(destination))
        else:
            try:
                await self._openCaseFile(str(destination), ask=False)
            except (OSError, ValueError) as error:
                reason = error
        if reason is None and MainWindow._isOpenAt(self, destination):
            return True
        if app.project is None:
            if ask:
                await self._openProject(str(back))
            else:
                try:
                    await self._openCaseFile(str(back), ask=False)
                except (OSError, ValueError) as error:
                    raise ValueError(
                        f'{reason} The case it was saved from could not be '
                        f'opened again either: {error}') from error
        if not ask:
            raise ValueError(
                f'Saved to {destination}, but it could not be opened, so the '
                f'case it was saved from is still the open one. '
                f'{reason or ""}'.strip())
        return False

    # -- Plan 54 Addendum A: the project file ----------------------------- #

    @staticmethod
    def _recentLocation() -> Path:
        """The folder a sheet offers first; a share is not asked about it
        here (DP-7472)."""
        return Path(shares.full_path(app.settings.getRecentLocation()))

    def _workRoot(self):
        """A3. Where project files are unpacked while open: the Preferences
        value, else %LOCALAPPDATA%\\FoamMesh\\work."""
        from foammesh.core.case import project_files
        reader = getattr(app.settings, 'getWorkFolder', None)
        return project_files.work_root(reader() if callable(reader) else '')

    async def _caseIntoNewFile(self, destination, project, *,
                               carry_history, operation='case.copy',
                               parameters=None, into='destination',
                               written_key='destination',
                               held_state=False, warned=None, title=None):
        """Copy the open case into the working folder of the new version
        file *destination*, record *project* there and pack it into the
        file; the file is left open on that folder (the caller opens it).
        Raises with the reason; nothing is left behind on a failure.

        DP-6912. *operation* is what writes the copy (``case.copy``, or
        ``mesh.import.native`` with the copy's folder in *into*); the
        folder it wrote is answered under *written_key*.

        DP-7516. Those copy the case as it is on disk. *held_state* writes
        the settings FoamMesh holds into the copy, for a caller that has not
        saved them into the case first. *warned*, a list, takes the warnings
        of *operation*.

        DP-7970. The window answers meanwhile, held by a progress window
        named *title*; its Cancel raises :class:`CopyCancelled` and leaves
        no file. The state of the case that was copied is kept in
        ``_copyHolds``."""
        self._copyHolds = None
        async with copying(self, app.project.path,
                           title or self.tr('Save case as')) as copy:
            try:
                return await MainWindow._writeNewFile(
                    self, copy, Path(destination), project, carry_history,
                    operation, parameters, into, written_key, held_state,
                    warned)
            except Exception as error:
                if not copy.run.cancelled:
                    raise
                raise CopyCancelled(self.tr(
                    'Cancelled. {0} was not written; this case is as it '
                    'was.').format(Path(destination).name)) from error

    async def _writeNewFile(self, copy, destination, project, carry_history,
                            operation, parameters, into, written_key,
                            held_state, warned):
        """:meth:`_caseIntoNewFile` as *copy* (``copy_progress.Copying``)."""
        from foammesh.core.case import project as projects
        from foammesh.core.case import project_files
        from foammesh.core.case.project_file import ProjectFileError
        if await asyncio.to_thread(destination.exists):
            raise FileExistsError(
                f'{destination.name} is already there, so it was not '
                f'written over.')
        root = MainWindow._workRoot(self)
        # DP-9429. The window said nothing until the folder was ready.
        copy.say(self.tr('Copying this case to {0}…').format(destination.name))
        try:
            staging = await asyncio.to_thread(
                project_files.staging_folder, destination, work_root=root)
        except ProjectFileError as error:               # DP-7792
            raise OSError(error.message) from error
        parameters = dict(parameters or {})
        parameters[into] = str(staging)
        if carry_history:
            parameters['carry_history'] = True
        parameters['on_progress'] = copy.went
        try:
            result = await app.facadeClient.run(operation, parameters)
            self._copyHolds = getattr(result, 'revisions', None)
            written = Path(result.payload[written_key])
            copy.say(self.tr('Writing {0}…').format(destination.name))
            if warned is not None:
                warned.extend(getattr(result, 'warnings', ()))
            if held_state:
                await asyncio.to_thread(app.project.saveStateCopy, written)
            await asyncio.to_thread(projects.record_project, written, project)
            return await asyncio.to_thread(
                project_files.create_file, destination, written,
                work_root=root, stop=copy.check, committing=copy.commit)
        except ProjectFileError as error:
            await asyncio.to_thread(
                project_files.discard_staging, destination, work_root=root)
            raise OSError(error.message) from error
        except BaseException:
            await asyncio.to_thread(
                project_files.discard_staging, destination, work_root=root)
            raise

    def _changedSinceCopy(self) -> bool:
        """DP-7970. Whether the open case is not the one ``_caseIntoNewFile``
        copied any more: a command of a connected program that waited for the
        copy changed it before the new version was open."""
        held = self.__dict__.get('_copyHolds')
        if held is None:
            return False
        now = app.facadeClient.session().revisions
        return ((now.authored_revision, now.artifact_sequence)
                != (held.authored_revision, held.artifact_sequence))

    async def _saveIntoFile(self, *, ask=True) -> bool:
        """Pack the saved case's changed parts into its project file (none
        for an untitled case); whether that went well. The answer is kept
        in ``_lastFileSave`` for the local API."""
        from foammesh.core.case.project_file import ProjectFileError
        session = MainWindow._fileSession(self)
        if session is None:
            return True
        said = False
        try:
            saving = asyncio.ensure_future(asyncio.to_thread(session.save))
            # DP-8650. A large surface takes seconds to pack: say so.
            await asyncio.wait({saving}, timeout=0.5)
            if not saving.done():
                said = True
                self.statusBar().showMessage(
                    self.tr('Saving to {0}…').format(session.path.name))
            answer = await saving
        except (ProjectFileError, OSError) as error:
            if said:
                self.statusBar().clearMessage()
            reason = getattr(error, 'message', None) or str(error)
            if not ask:
                raise OSError(reason) from error
            if getattr(error, 'code', '') not in MainWindow._ASKED_REFUSALS:
                await AsyncMessageBox().warning(
                    self, self.tr('Save error'), reason)
                return False
            back = str(session.path)
            where = await MainWindow._saveElsewhere(self, session, error)
            if where is None:
                return False
            if where != session.path:
                opened = await MainWindow._openNewVersion(self, where, back)
                held = MainWindow._fileSession(self)
                self._lastFileSave = held.answer() if held else {}
                self.statusBar().showMessage(
                    self.tr('Saved to {0}; {1} was left as it is.').format(
                        where.name, session.path.name) if opened else self.tr(
                            'Saved to {0}, but it could not be opened.').format(
                                where), 15000)
                return True
            answer = session.answer()
        answer.pop('parts', None)
        without_mesh = answer.pop('without_mesh', None)
        self._lastFileSave = answer
        # DP-7253: the unsaved mark is judged against the file.
        self._updateMenuStates()
        saved = (self.tr('Saved to {0}.').format(session.path.name) if
                 answer['mesh_packed'] or (without_mesh is None
                                           and not session.has_mesh) else
                 self.tr('Saved to {0}; the mesh is being packed.').format(
                     session.path.name) if session.has_mesh else
                 # DP-8142. What File, Save writes after an unlock.
                 self.tr('Saving to {0}, without a mesh: the case has '
                         'none now.').format(session.path.name)
                 if without_mesh else
                 # DP-8272. The mesh of this save went since (an unlock):
                 # what the file holds is said when the pack ends.
                 '')
        if answer.get('handoff_set_aside'):
            # DP-7037: the export for FoamFlow was of the earlier mesh.
            saved = (saved + ' ' + self.tr(
                'The mesh changed, so the FoamMesh export of the earlier '
                'mesh was set aside; export again for FoamFlow.')).strip()
        if saved:
            self.statusBar().showMessage(saved, 8000 if answer.get(
                'handoff_set_aside') else 4000)
        if not answer['mesh_packed']:
            MainWindow._startMeshPack(self, asked=ask)
        return True

    #: DP-7457, DP-7459. A save that asks what to do instead.
    _ASKED_REFUSALS = ('changed_outside', 'would_lose_work', 'file_missing')

    async def _saveElsewhere(self, session, refused):
        """Ask what Save does with a project file it must not write into as
        it is (*refused* says why), and do it. The file this case went into:
        the next version beside it, or the file itself; None when it went
        into none, so the case stays open."""
        from foammesh.core.case import project_files
        from foammesh.core.case.project_file import ProjectFileError
        if refused.code == 'file_missing':
            # DP-8920. Beside it is a folder that may not be there either.
            again = await AsyncMessageBox().question(
                self, self.tr('Project file not saved'),
                self.tr('{0}\n\nYes: Write this case as {1} again\n'
                        'Cancel: Return without saving').format(
                            refused.message, session.path),
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.Cancel)
            if again != QMessageBox.StandardButton.Yes:
                return None
            try:
                await asyncio.to_thread(session.save_over)
            except (ProjectFileError, OSError) as error:
                await AsyncMessageBox().warning(
                    self, self.tr('Save error'),
                    getattr(error, 'message', None) or str(error))
                return None
            return session.path
        beside = await asyncio.to_thread(
            project_files.next_beside, session.path)
        choice = await AsyncMessageBox().question(
            self, self.tr('Project file not saved'),
            self.tr('{0}\n\nYes: Save this case as {1}, beside it\n'
                    'No: Write this case over {2}\n'
                    'Cancel: Return without saving').format(
                        refused.message, beside.name, session.path.name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel)
        if choice not in (QMessageBox.StandardButton.Yes,
                          QMessageBox.StandardButton.No):
            return None
        try:
            if choice == QMessageBox.StandardButton.Yes:
                return await asyncio.to_thread(session.save_beside, beside)
            await asyncio.to_thread(session.save_over)
        except (ProjectFileError, OSError) as error:
            reason = getattr(error, 'message', None) or str(error)
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), reason)
            return None
        return session.path

    async def _mayCloseFile(self, *, ask) -> bool:
        """Before the case closes: whether its project file takes what is to
        be saved. Asked now, because a file changed outside is asked about
        while the case is still open. With *ask* False the reason is raised."""
        session = MainWindow._fileSession(self)
        if session is None:
            return True

        refused = await asyncio.to_thread(
            lambda: session.refusal() if session.unsaved() else None)
        if refused is None:
            return True
        if not ask:
            raise ValueError(refused.message)
        if refused.code not in MainWindow._ASKED_REFUSALS:
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), refused.message)
            return False
        where = await MainWindow._saveElsewhere(self, session, refused)
        if where is not None and where != session.path:
            app.settings.updateRecents(where, True)
        return where is not None

    def _reopenPath(self) -> str:
        """What opens the open case again: its project file when it has one
        (its working folder goes at the close before the reopen)."""
        session = MainWindow._fileSession(self)
        return str(session.path if session is not None else app.project.path)

    def _fileSession(self):
        """The open project file of the open case, or None."""
        from foammesh.core.case import project_files
        path = getattr(app.project, 'path', None)
        if path is None:
            return None
        return project_files.session_for(path)

    def _unsaved(self) -> tuple[str, ...]:
        """DP-7253. What a Close that does not save loses: ``settings``,
        ``geometry``, ``mesh``; nothing for a case that is saved.

        The unsaved mark and the question at Close both ask this. A case with
        a project file is judged against that file: leaving a step writes the
        working folder, and a Discard removes that folder. For a case folder
        the step save is the save. What is typed on a page and waits there is
        lost too (DP-7867).
        """
        dirty = (('settings',) if app.project.isDirty
                 or MainWindow._typedOnPages(self) else ())
        session = MainWindow._fileSession(self)
        if session is None:
            return dirty
        lost = session.unsaved()
        return lost if 'settings' in lost else dirty + lost

    def _typedOnPages(self) -> bool:
        """Whether a page holds typed values the case does not (DP-7251)."""
        ask = getattr(getattr(self, '_stepManager', None),
                      'hasUnsavedEdits', None)
        return bool(callable(ask) and ask())

    def _saveQuestion(self, lost) -> str:
        """DP-7253. The question at Close, with what Discard goes back to and
        what is lost with it."""
        question = self.tr('Do you want to save your changes?')
        session = MainWindow._fileSession(self)
        if session is None:
            return question
        saved = time.localtime(session.saved_at)
        today = time.localtime()[:3] == saved[:3]
        names = {'settings': self.tr('the settings'),
                 'geometry': self.tr('the geometry'),
                 'mesh': self.tr('the mesh')}
        when = time.strftime('%H:%M' if today else '%Y-%m-%d %H:%M', saved)
        # DP-8142. An unlock took the mesh out of the case, not of the file.
        if session.mesh_taken_away:
            lost = [one for one in lost if one != 'mesh']
            text = self.tr('{0}\n\nDiscard goes back to {1} as it was saved '
                           'at {2}, with its mesh.')
        else:
            text = self.tr('{0}\n\nDiscard goes back to {1} as it was saved '
                           'at {2}.')
        text = text.format(question, session.path.name, when)
        if lost:
            text += self.tr(' What changed since then is lost: {0}.').format(
                ', '.join(names[one] for one in lost))
        return text + MainWindow._stepsSince(self, session.saved_at)

    #: How many steps the question at Close names.
    _STEPS_NAMED = 5

    def _stepsSince(self, when: float) -> str:
        """The last steps of the history taken after the time *when*, for the
        question at Close; nothing when there are none. What is typed on the
        pages and not stored yet comes after them (DP-9618)."""
        try:
            steps = list(app.facadeClient.steps_after(when))
        except (AttributeError, FacadeError, RuntimeError):
            steps = []
        try:
            steps += typed_file.lines(typed_drafts.capture(self))
        except (AttributeError, RuntimeError):
            logger.debug('the typed values were not named', exc_info=True)
        if not steps:
            return ''
        named = [f'\u2022 {step}' for step in reversed(
            steps[-MainWindow._STEPS_NAMED:])]
        if len(steps) > len(named):
            named.append(self.tr('\u2026 and {0} more').format(
                len(steps) - len(named)))
        return self.tr('\n\nDone since then, the latest first:\n{0}').format(
            '\n'.join(named))

    def _isOpenAt(self, destination) -> bool:
        """Whether the open case is the file *destination* (or its working
        folder)."""
        if app.project is None:
            return False
        opened = Path(app.project.path).resolve()
        if shares.same_text(opened) == shares.same_text(
                shares.full_path(destination)):
            return True
        from foammesh.core.case import project_files
        session = project_files.session_for(destination)
        return session is not None and opened == Path(session.working).resolve()

    @staticmethod
    def _recentPath():
        """DP-8547. What Open recent lists for the open case: its project
        file, never the working folder of one; None for a case with neither
        yet."""
        from foammesh.core.case import project_files
        return project_files.recent_path(app.project.path)

    def _listOpenedCase(self):
        listed = MainWindow._recentPath()
        if listed is not None:
            self._recentFilesMenu.addRecentest(listed)

    def _recordFileRecent(self):
        """Recent cases list the project file, never its working folder."""
        session = MainWindow._fileSession(self)
        if session is None:
            return
        try:
            app.settings.removeRecent(session.working)
            app.settings.updateRecents(session.path, True)
            self._recentFilesMenu.setRecents(app.settings.getRecentCases())
        except Exception:  # noqa: BLE001 - a recent list only
            logger.debug('the recent list was not updated', exc_info=True)

    async def _openProjectFile(self, path, *, ask=True):
        """Open the project file *path* into its working folder; the folder,
        or None when it was not opened (the reason was shown). A working
        folder left from before is offered for recovery (Plan 35's offer,
        pointed at the working folder). With ``ask`` False the reason is
        raised as ``ValueError`` and nothing is shown or asked."""
        from foammesh.core.case import project_files
        from foammesh.core.case import project_file as pf
        target = await asyncio.to_thread(
            project_files.classify_open_target, path)
        if target.kind == 'missing':
            app.settings.removeRecent(path)
            self._recentFilesMenu.setRecents(app.settings.getRecentCases())
        if target.kind != 'project_file':
            MainWindow._sayCaseNotOpened(self, target.refusal)
            if not ask:
                raise ValueError(target.refusal)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Project open error'), target.refusal)
            return None
        await MainWindow._waitForClosingFile(self, path)
        root = MainWindow._workRoot(self)
        leftover, newer = pf.LEFTOVER_REFUSE, False
        # DP-7476. Its next version did not open: it opens again as it was,
        # with the changes that are not saved in it.
        back = self.__dict__.get('_copiedLeft') == str(path)
        if back:
            leftover = pf.LEFTOVER_ADOPT
        # DP-9139. The answers to a file somebody else has open.
        asked = asked_open.current()
        how = {'read_only': bool(asked and asked.read_only),
               'take_over': bool(asked and asked.take_over)}
        # A case that was open for reading only comes back the same way.
        if not ask and self.__dict__.get('_readOnlyFile') == str(path):
            how['read_only'] = True
        while True:
            try:
                session = await asyncio.to_thread(
                    project_files.open_file, path, work_root=root,
                    leftover=leftover, **how)
            except pf.ProjectFileError as error:
                if ask and error.code == 'open_elsewhere':
                    if asked is not None and asked.by_program:
                        # A connected program gives its answer in the call.
                        reason = left_work._with_way_in(error)
                        MainWindow._sayCaseNotOpened(self, reason)
                        asked_open.refused(reason, error.code)
                        case_coming.let_go(self)
                        return None
                    how = await MainWindow._askOpenElsewhere(self, error)
                    if how is not None:
                        continue
                    case_coming.let_go(self)
                    return None
                if (ask and error.code == 'leftover_working_folder'
                        and leftover == pf.LEFTOVER_REFUSE):
                    newer = bool(error.details.get('file_is_newer'))
                    # DP-7877. A connected program gave the answer already.
                    asked = asked_open.current()
                    if asked is not None and asked.leftover is not None:
                        leftover = (pf.LEFTOVER_ADOPT
                                    if asked.leftover == left_work.RECOVER
                                    else pf.LEFTOVER_DISCARD)
                        continue
                    beside = await asyncio.to_thread(
                        project_files.next_beside, path) if newer else None
                    text = (self.tr(
                        '{0}\n\nYes: Recover it as {1}, beside the file\n'
                        'No: Discard it and open the file as saved\n'
                        'Cancel: Do not open the file').format(
                            error.message, beside.name)
                        if newer else self.tr(
                            '{0}\n\nYes: Recover it; {1} is changed only '
                            'when you save\n'
                            'No: Discard it and open the file as saved\n'
                            'Cancel: Do not open the file').format(
                                error.message, Path(path).name))
                    box = AsyncMessageBox()
                    with asked_open.question(self, box, error):
                        choice = await box.question(
                            self, self.tr('Recover unsaved work?'), text,
                            QMessageBox.StandardButton.Yes
                            | QMessageBox.StandardButton.No
                            | QMessageBox.StandardButton.Cancel)
                    if choice == QMessageBox.StandardButton.Yes:
                        leftover = pf.LEFTOVER_ADOPT
                        continue
                    if choice == QMessageBox.StandardButton.No:
                        leftover = pf.LEFTOVER_DISCARD
                        continue
                    return None
                MainWindow._sayCaseNotOpened(self, error.message)
                asked_open.refused(error.message, error.code)
                if not ask:
                    raise ValueError(error.message) from error
                case_coming.let_go(self)
                await AsyncMessageBox().warning(
                    self, self.tr('Project open error'), error.message)
                return None
            if how['read_only']:
                self._readOnlyFile = str(path)
            elif self.__dict__.get('_readOnlyFile') == str(path):
                del self._readOnlyFile
            if leftover == pf.LEFTOVER_ADOPT:
                await asyncio.to_thread(session.work_recovered)
                self._typedComesBack = str(session.working)     # DP-7949
                if back:
                    return session.working
                return await MainWindow._recoverInto(self, session, newer)
            if leftover == pf.LEFTOVER_DISCARD:
                asked_open.left_work(state='discarded',
                                     project_file=str(session.path))
            return session.working

    async def _askOpenElsewhere(self, error):
        """DP-9139. What to do with a project file somebody else has open:
        how to open it, or None to leave it closed."""
        details = error.details
        other = details['can_take_over']
        text = self.tr(
            '{0}\n\nYes: Open it for reading only; Save case as keeps your '
            'changes in a file of their own\n').format(error.message)
        buttons = (QMessageBox.StandardButton.Yes
                   | QMessageBox.StandardButton.Cancel)
        if other:
            text += self.tr(
                'No: Take it over, when FoamMesh on {0} is no longer '
                'running\n').format(details['computer'])
            buttons |= QMessageBox.StandardButton.No
        text += self.tr('Cancel: Do not open the file')
        while True:
            choice = await AsyncMessageBox().question(
                self, self.tr('Project is open elsewhere'), text, buttons,
                QMessageBox.StandardButton.Cancel)
            if choice == QMessageBox.StandardButton.Yes:
                return {'read_only': True, 'take_over': False}
            if choice != QMessageBox.StandardButton.No:
                return None
            sure = await AsyncMessageBox().question(
                self, self.tr('Take the project over?'), self.tr(
                    'Is FoamMesh on {0} really closed? If it still has the '
                    'project open, one of you will lose work.').format(
                        details['computer']),
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if sure == QMessageBox.StandardButton.Yes:
                return {'read_only': False, 'take_over': True}

    async def _recoverInto(self, session, newer: bool):
        """The folder with the work of a stopped session, all of it, to be
        opened: the person has said Yes and is not asked again. The file of
        *session* stays the last save until they save (DP-8170). With *newer*
        (the file was changed since) the work is packed into the next version
        beside it, and the folder is that one's. None when nothing was
        recovered (the reason was shown), and then no file is written and the
        folder stays."""
        from foammesh.core.case import project_files
        from foammesh.core.case import project_file as pf
        from foammesh.core.case.open_check import check_case_opens
        beside = await asyncio.to_thread(
            project_files.next_beside, session.path)

        def bring():
            check_case_opens(session.working)
            try:
                found = left_work.restore_changes(session.working)
            except Exception:  # noqa: BLE001 - asked again, with the reason
                if newer:
                    raise
                logger.exception('the unsaved changes in %s were not put '
                                 'into the case', session.working)
                return {}           # they wait in the bar of the open case
            if newer:
                session.save_beside(beside)
            return found
        note = {'state': 'recovered', 'project_file': str(session.path)}
        try:
            found = await asyncio.to_thread(bring)
        except pf.ProjectFileError as error:
            reason, code = error.message, error.code
        except Exception as error:  # noqa: BLE001 - said
            toMessage = getattr(error, 'toMessage', None)
            reason = getattr(error, 'sentence', None) or (
                toMessage() if callable(toMessage) else str(error))
            code = getattr(error, 'code', None)
        else:
            left_out = found.get('left_out', ())
            if left_out:                                        # DP-7231
                MainWindow._appendConsole(self, self.tr(
                    'Recovered values that were left out, because the same '
                    'setting was changed later: {0}.').format(
                        ', '.join(left_out)))
            if found.get('typed_unreadable'):                   # DP-7949
                spawn(MainWindow._sayTypedLost(self, []),
                      what='Saying what was typed is lost')
            if not newer:
                asked_open.left_work(**{
                    **note, **{key: value for key, value in found.items()
                               if value},
                    **await asyncio.to_thread(
                        left_work.still_unsaved, session)})
                return session.working
            typed = await asyncio.to_thread(
                typed_file.left_in, session.working)            # DP-7949
            await asyncio.to_thread(session.close, save=False, remove=True)
            MainWindow._appendConsole(self, self.tr(
                'The unsaved work was recovered as {0}; {1} was left as it '
                'is.').format(beside.name, session.path.name))
            asked_open.left_work(**{**note, 'project_file': str(beside),
                                    **found})
            working = await MainWindow._openProjectFile(self, beside)
            try:
                if working is None:
                    raise OSError('the recovered file is not open')
                await asyncio.to_thread(typed_file.carry, typed, working)
                self._typedComesBack = str(working)
            except OSError:
                if typed:
                    await MainWindow._sayTypedLost(
                        self, typed_file.lines(typed))
            return working
        await asyncio.to_thread(session.close, save=False, remove=False)
        text = self.tr(
            'The work left in {0} was not recovered: {1}\n\n{2} was not '
            'changed. Open it again and choose No to open it as it was '
            'saved.').format(session.working, reason, session.path.name)
        MainWindow._sayCaseNotOpened(self, text)
        asked_open.refused(text, code or 'not_recovered')
        case_coming.let_go(self)
        await AsyncMessageBox().warning(
            self, self.tr('Project open error'), text)
        return None

    async def _waitForClosingFile(self, path=None) -> None:
        """DP-7518. A close lets its case go before the file is packed, and
        holds the file until then: *path* (every file without it) is waited
        for instead of being called open in another program."""
        name, packing = self.__dict__.get('_fileClosing') or ('', None)
        if packing is None or packing.done() or (
                path is not None and shares.same_text(shares.full_path(path))
                != shares.same_text(shares.full_path(name))):
            return
        self.statusBar().showMessage(
            self.tr('{0} is still being saved…').format(Path(name).name))
        await asyncio.wait([packing])
        self.statusBar().showMessage('')

    async def _closeProjectFile(self, path, *, discarded: bool,
                                keep: bool = False) -> None:
        """Close the project file of the case just closed at *path*: every
        changed part is packed and the working folder removed; after a
        Discard nothing is packed, so the file keeps what was last saved.
        With *keep* the working folder stays (DP-7476).
        A pack that fails keeps the folder, offered for recovery at the next
        open. Waits for a mesh pack in progress (A1)."""
        from foammesh.core.case import project_files
        from foammesh.core.case.project_file import ProjectFileError
        session = project_files.session_for(path)
        if session is None:
            return
        MainWindow._stopPackWatch(self)
        if session.packing:
            self.statusBar().showMessage(self.tr(
                'Waiting for the mesh to be packed into {0}…').format(
                    session.path.name))
        try:
            await asyncio.to_thread(session.close, save=not discarded,
                                    remove=not keep)
            moved = MainWindow._exportsMoved(self, session)
            if moved:
                self.statusBar().showMessage(moved, 15000)
        except (ProjectFileError, OSError) as error:
            reason = getattr(error, 'message', None) or str(error)
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), self.tr(
                    '{0}\n\nThe work is kept in its working folder and is '
                    'offered for recovery the next time the file is '
                    'opened.').format(reason))

    def _exportsMoved(self, session) -> str:
        """DP-7969. What to say about files that were in the working folder
        of *session* when it was removed; '' when there were none."""
        moved = session.exports_moved
        return self.tr(
            'Exported files that were in the working folder are now in '
            '{0}: {1}.').format(
                moved[0].parent, ', '.join(path.name for path in moved)
            ) if moved else ''

    def _meshChangedForFile(self, *_args, **_kwargs):
        """A1. A meshing step changed the mesh: it is packed into the file
        in the background when the command that runs the step ends, with the
        settings and step states that made it (DP-7252)."""
        session = MainWindow._fileSession(self)
        if session is not None:
            session.mesh_changed()

    def _startMeshPack(self, *, asked=False):
        """*asked*: for a Save of the person at the window, who is told in a
        box when it fails (DP-9541)."""
        session = MainWindow._fileSession(self)
        if session is None:
            return
        session.pack_mesh_in_background()
        MainWindow._watchMeshPack(self, asked=asked)

    def _watchMeshPack(self, *_command, asked=False):
        """Say on the status line that the mesh is being packed into the
        file, and then what the file holds."""
        # The end of a command looks again: the Save is still waited for.
        asked = asked or bool(self.__dict__.get('_packWatch')
                              and self.__dict__.get('_packAsked'))
        self._packAsked = asked
        session = MainWindow._fileSession(self)
        if session is None or (not session.packing
                               and not session.pack_waiting):
            return
        say_routine(self.statusBar(), (                      # DP-8352
            self.tr('Packing the mesh into {0}…') if session.has_mesh
            else self.tr('Writing {0}…')).format(session.path.name))
        MainWindow._stopPackWatch(self)
        timer = QTimer(self)                     # goes with the window
        timer.setInterval(400)

        def check():
            # DP-7265: a pack asked for meanwhile runs first.
            if session.packing or session.pack_waiting:
                return
            MainWindow._stopPackWatch(self)
            refresh = getattr(self, '_updateMenuStates', None)
            if callable(refresh):
                refresh()                        # the unsaved mark (DP-7253)
            outcome = session.pack_outcome()
            if outcome == 'failed':
                MainWindow._sayPackFailed(self, session, asked)
            say = (self.statusBar().showMessage if outcome == 'failed'
                   else partial(say_routine, self.statusBar()))
            say({
                'packed': self.tr('The mesh is packed into {0}.').format(
                    session.path.name),
                'no_mesh': self.tr('The case has no mesh now, so {0} holds '
                                   'none.').format(session.path.name),
                'kept': (self.tr('The case has no mesh now. {0} keeps the '
                                 'mesh it was saved with.')
                         if not session.has_mesh else       # DP-8255
                         self.tr('{0} keeps the mesh it was saved with '
                                 'until you save.')).format(
                                     session.path.name),
                'changed': self.tr('The mesh changed while it was packed; '
                                   'the next save packs it into {0}.').format(
                                       session.path.name),
                'failed': self.tr('The mesh could not be packed into {0}: '
                                  '{1}').format(session.path.name,
                                                session.pack_error),
            }[outcome], 6000)
        timer.timeout.connect(check)
        timer.start()
        self._packWatch = timer

    def _sayPackFailed(self, session, asked) -> None:
        """DP-9541. The status line cuts the reason off, and is gone after
        some seconds."""
        MainWindow._sayInConsole(self, self.tr(
            'The mesh could not be packed into {0}: {1}').format(
                session.path.name, session.pack_error))
        if asked:
            spawn(MainWindow._sayNotWritten(self, session.pack_error),
                  what='Saying why the mesh was not saved')

    def _stopPackWatch(self):
        timer = self.__dict__.pop('_packWatch', None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()

    def _forgetFileMesh(self):
        for forget in self.__dict__.pop('_fileMeshUnsubscribe', ()):
            forget()

    def _fileOpened(self):
        """After a case opened: recents name the file, and a mesh change
        starts its background pack."""
        MainWindow._forgetFileMesh(self)
        if MainWindow._fileSession(self) is None:
            return
        MainWindow._recordFileRecent(self)
        events = getattr(app, 'events', None)
        if events is not None:
            self._fileMeshUnsubscribe = [
                events.subscribe(
                    Event.ARTIFACT_MESH_CHANGED,
                    lambda *args, **kwargs: MainWindow._meshChangedForFile(
                        self, *args, **kwargs)),
                app.facadeClient.session().observe_command_lifecycle(
                    lambda _command: None,
                    lambda *_ended: MainWindow._watchMeshPack(self))]
            ties_of(self).hold_case(*self._fileMeshUnsubscribe)
        try:
            MainWindow._updateWindowTitle(self)
        except Exception:  # noqa: BLE001 - a title only
            logger.debug('title not updated', exc_info=True)

    @qasync.asyncSlot()
    async def _changeMesherRequested(self):
        """Plan 54 R4. The slot of Change mesher…: the other mesher."""
        other = 'snappy' if configured_engine() == 'gmsh' else 'gmsh'
        try:
            await MainWindow.changeMesher(self, other)
        except CopyCancelled as error:
            self.statusBar().showMessage(str(error), 8000)
        except (FacadeError, OSError, ValueError) as error:
            text, details = messages.reasonOf(
                error, self.tr('The mesher was not changed.'))
            await AsyncMessageBox().warning(
                self, self.tr('Change mesher'), text, detailedText=details)

    @_brings_a_case(kind=case_coming.CHANGING, asks=lambda _named: False)
    async def changeMesher(self, engine_id, *, new_version=None,
                           target_solver='') -> dict:
        """Plan 54 R4. Change mesher…, as its entry point runs it.

        Shows the preview ``mesh.engine.select`` makes (what carries over,
        what is made again, the FoamCAD reload) and asks: in a project,
        **Change in a new version** (the default action; the next version
        is made and opened, the one left keeps its mesh) or **Change
        here**; Cancel is the default button. With *new_version* True or
        False the question is answered and no box is shown. A FoamCAD model
        that has moved is asked for. The case the change landed in is then
        opened, so every step is the new mesher's. The sequence is
        ``core.engine.change_mesher.change``; returns its answer
        (``changed``, ``cancelled``, ``new_version``, ``version``, ``text``).
        *target_solver* is changed in the same step (DP-7795).
        """
        from foammesh.core.engine import change_mesher
        from foammesh.view import foamcad_load
        if app.project is None:
            raise ValueError('no case is open')
        refused = MainWindow._noChangeNow(self)
        if refused:
            raise ValueError(refused)
        held = MainWindow._storedRoute()
        moves = (bool(target_solver) and bool(held.get('target_solver'))
                 and target_solver != held['target_solver'])
        stays = moves and engine_id == held.get('engine_id')
        ask = new_version is None
        if not await MainWindow._savePageEdits(self, ask=ask):
            if not ask:
                raise ValueError(MainWindow._pageRefusal(self))
            return {'changed': False, 'cancelled': True, 'text': ''}
        if not await MainWindow._leaveLockedEdits(self, ask=ask):
            return {'changed': False, 'cancelled': True, 'text': ''}
        # DP-7258. A new version saves this case first, and a change here
        # saves it after: checked before either, so nothing is half changed.
        MainWindow._refuseOutsideChange(self)

        async def question(text, choices):
            box = messages.box(self)
            box.setWindowTitle(self.tr('Change mesher'))
            box.setText(
                self.tr('Change the target to {0}?').format(
                    change_mesher.target_name(target_solver)) if stays else
                self.tr('Change the mesher to {0}?').format(
                    change_mesher.mesher_name(engine_id)))
            session = MainWindow._fileSession(self)
            if session is not None:
                # DP-7798. It is written there, with what was not saved yet.
                text += '\n' + self.tr(
                    'Change here saves this case into {0}.').format(
                        session.path.name)
            box.setInformativeText(text)
            buttons = {}
            if change_mesher.NEW_VERSION in choices:
                buttons[box.addButton(
                    self.tr('Change in a new version'),
                    QMessageBox.ButtonRole.AcceptRole)] = \
                    change_mesher.NEW_VERSION
            buttons[box.addButton(
                self.tr('Change here'),
                QMessageBox.ButtonRole.ActionRole)] = change_mesher.HERE
            box.setDefaultButton(
                box.addButton(QMessageBox.StandardButton.Cancel))
            clicked = await messages.openBoxAsync(box)
            return buttons.get(clicked, change_mesher.CANCEL)

        async def choose_file(stored):
            folder = Path(stored).parent if stored else None
            source, _filter = await dialogs.getOpenFileNameAsync(
                self, self.tr('Find {0}').format(
                    Path(stored).name or self.tr('the FoamCAD model')),
                str(folder) if folder is not None and folder.is_dir()
                else app.settings.getRecentLocation(),
                self.tr('FoamCAD (*.foamcad)'))
            return source

        async def run(operation, parameters):
            if not parameters.get('dry_run') and not parameters.get(
                    'new_version'):
                await MainWindow._refuseIntoFile(self)
            if parameters.get('dry_run') or not parameters.get('new_version'):
                return await app.facadeClient.run(operation, parameters)
            # DP-7970. The whole case is copied and packed.
            async with copying(self, app.project.path,
                               self.tr('Change mesher')) as copy:
                copy.say(self.tr('Making the new version…'))
                try:
                    return await app.facadeClient.run(operation, parameters)
                except Exception as error:
                    if not copy.run.cancelled:
                        raise
                    raise CopyCancelled(self.tr(
                        'Cancelled. No new version was made; this case is '
                        'as it was.')) from error

        self._changingMesher = True
        try:
            answer = await change_mesher.change(
                run, engine_id, question=question,
                choose_file=choose_file, new_version=new_version,
                target_solver=target_solver)
            if answer.get('changed'):
                version = answer.get('version')
                if not version:
                    # Changed here: saved, then opened again so every step
                    # and panel is rebuilt for the new mesher.
                    try:
                        await MainWindow._writeCase(self, ask=False)
                        await MainWindow._saveIntoFile(self, ask=False)
                    except (FacadeError, OSError, ValueError) as error:
                        raise ValueError(self.tr(
                            'The mesher was changed, but the case was not '
                            'saved: {0}').format(error)) from error
                # DP-7798. The change was asked about and is saved: the
                # close of this reopen has nothing to ask.
                self._reopeningCase = not version
                from contextlib import nullcontext
                from foammesh.view.gmsh_workflow.compute_page import (
                    sameGenerateController)
                left = None if app.project is None else \
                    MainWindow._reopenPath(self)
                try:
                    with (nullcontext() if version else       # DP-7899
                          sameGenerateController(app.facadeClient)):
                        await self._openProject(
                            str(version['path']) if version
                            else MainWindow._reopenPath(self))
                finally:
                    self._reopeningCase = False
                foamcad_load.announce(
                    self, (answer.get('result') or {}).get('foamcad') or {})
                self.statusBar().showMessage(MainWindow._mesherChanged(
                    self, engine_id, target_solver if moves else '',
                    version, left), 8000)
            elif not answer.get('cancelled') and answer.get('text'):
                self.statusBar().showMessage(answer['text'], 8000)
        finally:
            self._changingMesher = False
        return answer

    @staticmethod
    def _storedRoute() -> dict:
        """The mesher and the target the open case stores ('' for none)."""
        from foammesh.view.meshing_method.mesh_settings_sheet import case_route
        return case_route(app.facadeClient)

    async def _refuseIntoFile(self) -> None:
        """DP-7798. Raise ``ValueError`` when the project file cannot take
        this case, before a change that is to be saved into it."""
        session = MainWindow._fileSession(self)
        refused = None if session is None else await asyncio.to_thread(
            session.refusal)
        if refused is not None:
            text = self.tr('{0}\n\nThe mesher was not changed.').format(
                refused.message)
            if refused.code in MainWindow._ASKED_REFUSALS:
                text += ' ' + self.tr(
                    'Use File → Save to choose what to keep first.')
            raise ValueError(text)

    def _mesherChanged(self, engine_id, target_solver, version, left) -> str:
        """The line after a change, from what the open case stores."""
        from foammesh.core.engine import change_mesher
        mesher = change_mesher.mesher_name(engine_id)
        target = change_mesher.target_name(target_solver)
        held = MainWindow._storedRoute()
        if held.get('engine_id') and (
                held['engine_id'] != engine_id or (
                    target_solver
                    and held.get('target_solver') != target_solver)):
            if version and app.project is not None \
                    and MainWindow._reopenPath(self) == left:
                return self.tr(
                    '{0} was made with the change; {1} is still open, as it '
                    'was.').format(version['name'], Path(left).stem)
            return self.tr('The mesher of the open case is {0}.').format(
                change_mesher.mesher_name(held['engine_id']))
        where = version['name'] if version else self.tr('this case')
        if target_solver:
            return self.tr('The target is {0} and the mesher is {1} in '
                           '{2}.').format(target, mesher, where)
        return self.tr('The mesher is {0} in {1}.').format(mesher, where)

    async def saveCaseToProject(self, *, project=None, location=None,
                                ask=True, note=None) -> dict:
        """Plan 53. Save case for an untitled case; says what became of it.

        The case becomes the next version of its project folder,
        ``<project>/FoamMesh/<model>-vN``. *project* names the folder; left
        out, the case's own is used (``core.case.project.project_of_case``:
        a reopened version, its record, or the folder its ``.foamcad`` came
        from). With none, the sheet asks for a project folder only, or, with
        ``ask`` False (the local API ``window.save_case``), *location* is the
        project folder and nothing is shown. Returns ``{saved, path, project,
        version}``.
        """
        if app.project is None:
            raise ValueError('no case is open')
        if not ask and pipeline_cancel.run_active(
                app.jobManager, app.project.path):
            # DP-6988. The close before the open would ask about it.
            raise LookupError('a case operation is running; wait for it or '
                              'cancel it, then save the case')
        if not app.isScratchCase():
            # Save case as, from the local API: a saved case is copied to
            # the next version of *project*, of its own project folder, or
            # of *location*, and that version is opened.
            from foammesh.core.case import project as projects
            folder = (Path(project) if project
                      else projects.project_of_case(Path(app.project.path)))
            if folder is None and location:
                folder = Path(location)
            if folder is None:
                raise ValueError('the case has no project folder; name '
                                 'project or location')
            reason = projects.unusable_reason(folder)
            if reason is not None:
                raise ValueError(reason)
            # DP-6988. The copy reads the case's folder, so what was edited
            # since the last save is written there first, as File > Save case
            # as does.
            if not await MainWindow._savePageEdits(self, ask=False):
                raise ValueError(MainWindow._pageRefusal(self))
            MainWindow._refuseUnreadableCopy(self)
            await MainWindow._writeCase(self, ask=False)
            return await self.saveNextVersion(folder, ask=ask)
        saved = await self._relocateScratchCase(
            note, project=project, location=location, ask=ask)
        answer = dict(getattr(self, '_lastSaveCase', None) or {})
        answer.setdefault('path', None)
        answer.setdefault('project', None)
        answer.setdefault('version', None)
        answer.setdefault('working_folder', None)
        answer.setdefault('mesh_packed', None)
        answer['saved'] = bool(saved)
        return answer

    @_brings_a_case(kind=case_coming.SAVING, refused=False)
    async def _relocateScratchCase(self, note: str = None, *, project=None,
                                   location=None, ask=True) -> bool:
        """Give an untitled case a permanent home. Returns whether it moved.

        A *move*, not a copy: this is the same case arriving at the address it
        should have had, so it takes its history with it -- a case that forgot
        everything it did on the way there has lost real provenance. The
        temporary original is removed once the destination is open, and only
        then, so a failure anywhere leaves the work exactly where it was.
        """
        from foammesh.core.case import discard_scratch_case, suggested_name

        await MainWindow._picturesWritten(self)
        if self._relocatingScratch:
            return False
        from foammesh.core.case import project as projects
        self._lastSaveCase = {}
        scratch = Path(app.project.path)
        model = projects.model_of_case(scratch, suggested_name(scratch))
        # Plan 53 (DP-6724). "If a project folder is there, that is the
        # project; don't ask for a case folder" (user, 2026-12-09): a case
        # with a project folder goes to its next version with no sheet.
        if project:
            folder = Path(project)
            reason = await asyncio.to_thread(projects.unusable_reason, folder)
            if reason is not None and not ask:
                raise ValueError(reason)
        else:
            folder = projects.project_of_case(scratch)
            reason = await asyncio.to_thread(
                projects.unusable_reason, folder) if folder else None
        if reason is not None:
            folder = None
        if folder is None and location and not ask:
            folder = Path(location)
            refused = await asyncio.to_thread(
                projects.unusable_reason, folder)
            if refused is not None:
                raise ValueError(refused)
        if folder is not None:
            destination = await asyncio.to_thread(
                projects.next_version, folder, model)
        elif not ask:
            raise ValueError(reason or (
                'the case has no project folder; name project or location'))
        else:
            # D7. Folder chooser, then name prompt, then a confirmation about
            # the save that had already happened: one sheet now. Plan 53
            # (DP-6725): with no project folder it asks for that folder only,
            # and the case lands in its next version folder.
            text = note or self.tr(
                'This case is untitled and lives in a temporary folder, '
                'which Windows may empty.')
            if reason:
                text = f'{reason}\n\n{text}'
            dialog = NewProjectDialog(
                self, self.tr('Save case'),
                MainWindow._recentLocation(),
                note=text, projectVersion=model, mode='save')
            if await asyncExec(dialog) != QDialog.DialogCode.Accepted:
                return False
            if dialog.projectPath() is None:  # DP-6722
                return False
            destination = Path(dialog.projectPath())
            folder = dialog.projectFolder()

        # DP-7251. The case is copied and opened again from its folder, so
        # what is typed on a page goes with it only when it is saved first.
        if not await MainWindow._savePageEdits(self, ask=ask):
            if not ask:
                raise ValueError(MainWindow._pageRefusal(self))
            return False
        if not await MainWindow._leaveLockedEdits(self, ask=ask):
            return False
        try:
            MainWindow._refuseUnreadableCopy(self)
        except ValueError as error:
            if not ask:
                raise
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), str(error))
            return False
        if not await MainWindow._writeCase(self, ask=ask):
            return False
        # Plan 54 Addendum A (AA2). The version is a .foammesh file: the
        # case moves (with its history) into the file's working folder,
        # which is packed into the file and opened.
        try:
            session = await MainWindow._caseIntoNewFile(
                self, destination, folder, carry_history=True,
                title=self.tr('Save case'))
        except CopyCancelled as error:
            if not ask:
                raise
            self.statusBar().showMessage(str(error), 8000)
            return False
        except (FacadeError, OSError, ValueError, FileExistsError) as error:
            if not ask:
                raise
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), str(error))
            return False
        if MainWindow._changedSinceCopy(self):
            # DP-7970. The temporary case goes once the copy is open, and
            # the change with it: it stays the open one.
            await MainWindow._closeNewFile(self, destination)
            said = MainWindow._notInTheCopy(self, destination)
            if not ask:
                raise ValueError(said)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Save case'), said)
            return False
        self._lastSaveCase = {'path': str(destination),
                              'project': str(folder),
                              'version': destination.stem,
                              **session.answer()}

        # Opening the destination closes the scratch case, which would put the
        # "this case has never been saved" guard in front of a case that is
        # being saved right now -- a second prompt whose only honest answers
        # are the one already taken. Measured, not reasoned about: it deadlocks
        # the relocation outright, because nothing ever answers it.
        # R168. Reopening the case rebuilds the panel from the saved step, so
        # a save asked for by Base Grid's own Generate button landed the user
        # on 2. Repair for the whole run. The save moves the case, not the
        # user.
        route = self._stepManager.routeMemo()
        self._relocatingScratch = True
        try:
            opened = await MainWindow._openNewVersion(
                self, destination, scratch, ask=ask)
        finally:
            self._relocatingScratch = False
            self._copyHolds = None
        if not opened:
            # The copy is on disk but did not open. Say so and keep the
            # temporary original, which is now the only openable copy.
            self.statusBar().showMessage(self.tr(
                'Saved to {0}, but it could not be opened; the untitled case '
                'is still open.').format(destination), 15000)
            return False

        discard_scratch_case(scratch)
        self._stepManager.restoreRouteMemo(route)
        self.statusBar().showMessage(
            self.tr('Saved as {0} in {1}.').format(
                destination.name, destination.parent), 8000)
        return True

    async def _requireSavedCase(self, what: str) -> bool:
        """Make an untitled case choose a home before it produces something.

        Meshing into a temporary directory is how a user loses an afternoon:
        the result is real, the folder is not, and nothing said so at the time.
        The prompt is offered once, at the point the work starts to matter,
        rather than as a modal on the way in.
        """
        if not app.isScratchCase():
            return True
        # D7. This used to be a message box whose only content was the reason,
        # in front of a folder chooser, in front of a name prompt: three
        # dialogs to answer one question. The save sheet now carries the
        # reason, and Cancel on it is the same "no" the message box offered.
        return await self._relocateScratchCase(
            self.tr('This case is untitled and lives in a temporary folder, '
                    'which Windows may empty. Choose somewhere to '
                    'keep it before {0}.').format(what))

    @_brings_a_case(kind=case_coming.SAVING, refused=False)
    async def _saveConflictCopy(self):
        # DP-6912. The conflict-safe copy is the next version file of the
        # project (or of the folder the sheet asks for), not a case folder;
        # it is written and closed, and this case stays open.
        target = await MainWindow._newVersionTarget(
            self, self.tr('Save copy'),
            self.tr('This case changed outside FoamMesh. What FoamMesh holds '
                    'is saved as a new version; this case stays open.'))
        if target is None:
            return False
        destination, project = target
        try:
            await MainWindow._caseIntoNewFile(
                self, destination, project, carry_history=False,
                held_state=True, title=self.tr('Save copy'))
        except CopyCancelled as error:
            self.statusBar().showMessage(str(error), 8000)
            return False
        except (FacadeError, OSError, ValueError, FileExistsError) as error:
            text, details = messages.reasonOf(error, self.tr('The copy could not be saved.'))
            case_coming.let_go(self)
            await AsyncMessageBox().warning(self, self.tr('Save copy error'), text, detailedText=details)
            return False
        await MainWindow._closeNewFile(self, destination)
        self.statusBar().showMessage(
            self.tr('Saved a conflict-safe copy to {0}.').format(
                destination), 8000)
        return True

    def _openPreferences(self):
        # DP-759. The theme is one page of it; the runtime, diagnostics and
        # qualification pages write through the setters their readers use.
        from foammesh.core import solver_environment_check        # Plan 56

        def applyRuntime():
            # Used at once, then asked again, as a change through the API is.
            app.applyOpenFoamRuntime()
            spawn(app.reprobeRuntime(), what='Probing the runtime')

        self._dialog = PreferencesDialog(
            self, settings=app.settings, themeManager=app.themeManager,
            applyRuntime=applyRuntime,
            findRuntime=app.findOpenFoamRuntime,
            searchRuntime=lambda: spawn(
                app.solverEnvironmentChanged(search=True)),
            validateRuntime=lambda given: solver_environment_check.validate(
                given, app.settings),
            privacy=self._openPrivacySettings if self._privacyConfigured else None)
        self._dialog.open()

    def _openRecent(self, path):
        return self._openChosenSlot(path)

    def _installWelcomePanel(self):
        """Wire the empty window's button (Plan 57) and File > Open example."""
        from foammesh.core.examples import list_examples

        self._stepManager.welcomePage.getStartedRequested.connect(
            self._openStartWindow)
        self._stepManager.welcomePage.standIn(self._ui.renderingView)

        menu = QMenu(self.tr('Open &example'), self._ui.menuFile)
        menu.setObjectName('menuOpenExample')
        menu.setToolTipsVisible(True)
        for example in list_examples():
            action = menu.addAction(example.title)
            action.setObjectName('actionOpenExample_' + example.name)
            action.setToolTip(example.summary)
            action.setStatusTip(example.summary)
            action.triggered.connect(
                lambda _checked=False, n=example.name: self._openExample(n))
        actions = self._ui.menuFile.actions()
        recent = self._ui.menuOpen_Recent.menuAction()
        after = actions.index(recent) + 1 if recent in actions else 0
        before = actions[after] if after < len(actions) else None
        if before is None:
            self._ui.menuFile.addMenu(menu)
        else:
            self._ui.menuFile.insertMenu(before, menu)
        self._exampleMenu = menu

    @qasync.asyncSlot()
    @_brings_a_case
    async def _openExample(self, name):
        """Make a new case from an example and stand on its first mesh step.

        The geometry is copied into a new case in the temporary folder (the
        same door File > New Untitled uses) and imported as the Import dialog
        would, then Geometry is settled the way Proceed settles it.
        """
        from foammesh.core.examples import find_example, stage_example
        try:
            example = find_example(name)
        except ValueError as error:
            asked_open.refused(error)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Open example'), str(error))
            return
        if not await self._startScratchCase(example.name):
            return
        try:
            staged = stage_example(example, app.project.path)
            await self._stepManager.importGeometryFiles([staged])
            atFirstStep = await self._stepManager.openFirstMeshStep()
        except (OSError, RuntimeError, ValueError) as error:
            asked_open.refused(error)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Open example'), str(error))
            return
        asked_open.opened()
        if not atFirstStep:
            # Plan 42 SG8: Preparation refused it and said why; saying it
            # opened at the next step would write over that.
            return
        # Plan 54 R0 C1 #34: "is open at {step}", the step it stands on.
        step = self._navigationView.currentRowLabel() if hasattr(
            self._navigationView, 'currentRowLabel') else ''
        self.statusBar().showMessage(self.tr(
            '{0} is open at {1}. Save the case somewhere before you '
            'close FoamMesh.').format(example.title, step or self.tr(
                'its first mesh step')), 12000)

    def _clearRecents(self):
        app.settings.clearRecents()
        self._recentFilesMenu.setRecents([])
        self.statusBar().showMessage(self.tr('Recent cases cleared.'), 3000)

    def _actionNew(self):
        # Plan 57. File > New case, File > Get started, the empty window's
        # button and the start itself all open the one box.
        self._openStartWindow()

    @qasync.asyncSlot()
    @_brings_a_case
    async def _newProjectCase(self, project, destination=None, route=None,
                              meshSettings=None):
        route = route or self._creationRoute()
        made = await self.createProjectCase(
            project, destination=destination, engine_id=route.engine_id,
            target_solver=route.target_solver)
        if made and meshSettings:
            # Plan 54 W1. The start sheet's mesh size, physics preset, mode
            # and cores, written once the case exists.
            from foammesh.view.meshing_method.mesh_settings_sheet import (
                apply_start_settings)
            told = {}
            failure = await apply_start_settings(
                app.facadeClient, meshSettings, app.settings, told=told)
            if failure:
                self.statusBar().showMessage(failure, 8000)
            # DP-7878. A connected program is told in the answer.
            asked = asked_open.current()
            if asked is not None:
                asked.physics_preset = told.get('physics_preset')
                asked.settings_refusal = failure
            self.refreshMeshSettingsHeader()
        if made:
            asked_open.opened()

    @_brings_a_case(refused=False)
    async def createProjectCase(self, project, model=None, *,
                                destination=None, engine_id=None,
                                target_solver=None) -> bool:
        """Plan 53. File → New in *project*: a case made as its next version.

        The one place a new case is made in a project folder; *model* left
        out is the project folder's own name. *destination* is the version
        folder the sheet already showed. Whether the case was made and is
        open.

        Plan 54 R1. The case is written with its mesher and its target:
        *engine_id* and *target_solver*, each the pair last used when left
        out (OpenFOAM + snappyHexMesh before any was). A pair that cannot
        work is refused with the reason and nothing is made. The pair is
        remembered as the next sheet's default.
        """
        from foammesh.core.case import project as projects
        try:
            route = self._creationRoute(engine_id, target_solver)
        except ValueError as error:
            asked_open.refused(error)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), str(error))
            return False
        from foammesh.core.case import CaseMetadataError, project_files
        from foammesh.core.case.project_file import ProjectFileError
        project = Path(project)
        if destination is None:
            destination = await asyncio.to_thread(
                projects.next_version, project,
                model or projects.model_name(project.name))
        destination = Path(destination)
        # Plan 54 Addendum A (AA2). The version is the file
        # <project>/FoamMesh/<model>-vN.foammesh: the case is made in the
        # file's working folder and packed into the file, which stays open.
        root = MainWindow._workRoot(self)
        hadCase = app.project is not None
        try:
            # DP-7792: a working folder that cannot be made is said here.
            folder = await asyncio.to_thread(
                project_files.staging_folder, destination, work_root=root)
            if await asyncio.to_thread(destination.exists):
                raise FileExistsError(
                    f'{destination.name} is already there, so it was not '
                    f'written over.')
            projects.make_version_folder(folder)
        except (ProjectFileError, OSError) as error:
            reason = messages.wordsOf(error)                        # DP-8388
            asked_open.refused(reason)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), reason)
            return False
        await self._createInPlaceCase(folder, route=route)
        if app.project is None or Path(app.project.path) != folder.resolve():
            # Nothing was made: no working folder is left behind.
            await asyncio.to_thread(
                project_files.discard_staging, destination, work_root=root)
            return False
        try:
            # DP-7881: a refusal here was raised unhandled, and the case
            # stayed open with no project file.
            await asyncio.to_thread(projects.record_project, folder, project)
            await asyncio.to_thread(project_files.create_file, destination,
                                    folder, work_root=root)
        except (ProjectFileError, CaseMetadataError, OSError) as error:
            # DP-6914. The case made in the working folder is closed and
            # the folder removed: nothing is left open on a file that is
            # not there.
            app.closeProject(closeFile=False)
            self._projectClosed()
            self._clear()
            await asyncio.to_thread(project_files.discard_failed_create,
                                    destination, work_root=root)
            reason = messages.wordsOf(error)                        # DP-8388
            asked_open.refused(reason)
            await MainWindow._bringBackCase(self, hadCase)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), reason)
            return False
        MainWindow._fileOpened(self)
        try:
            app.settings.updateLastRoute(route.engine_id, route.target_solver)
        except Exception:  # noqa: BLE001 - a remembered default only
            logger.debug('the last target and mesher were not remembered',
                         exc_info=True)
        return True

    def _actionOpen(self):
        # Plan 54 Addendum A (AA2). A version is a .foammesh file.
        self._dialog = QFileDialog(self, self.tr('Open FoamMesh project'), app.settings.getRecentLocation())
        if platform.system() == 'Darwin':  # "show()" for native File dialog does not seem to work on macOS
            self._dialog.setOption(QFileDialog.Option.DontUseNativeDialog)

        self._dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        self._dialog.setNameFilter(self.tr('FoamMesh project (*.foammesh)'))
        self._dialog.fileSelected.connect(self._openChosenSlot)
        self._dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._dialog.show()

    @qasync.asyncSlot()
    async def _actionSave(self):
        await MainWindow.saveCase(self)

    async def saveFoamMeshFile(self, handOff, *, project=None,
                               ask=True) -> dict:
        """DP-7330 (user, 2026-12-23). The Export page's Save.

        The case is saved as File > Save does; one with no project file yet
        asks for it on the Save case sheet (with ``ask`` False, *project*
        names the folder). Then the file gets its mesh and, with *handOff*
        (the parameters of ``case.export.foammesh``), the hand-off FoamFlow
        and SU2Flow open. Answers ``{saved, path, handed_over, reason}``;
        ``reason`` says why the hand-off, or the save, was not made. With
        ``ask`` False a save that fails raises.
        """
        from foammesh.core.case.project_file import ProjectFileError
        answer = {'saved': False, 'path': None, 'handed_over': False,
                  'reason': ''}
        if app.project is None:
            raise ValueError('no case is open')
        if MainWindow._fileSession(self) is None:
            if not ask:
                await self.saveCaseToProject(project=project, ask=False)
            elif app.isScratchCase():
                await self._relocateScratchCase(self.tr(
                    'This case is untitled. Choose the project folder its '
                    '.foammesh file goes into.'))
            else:
                await self._saveProjectAs()
        elif await self.saveCase(ask=ask) != 'saved':
            answer['reason'] = str(
                getattr(self._stepManager, 'saveRefusal', '') or '')
            return answer
        file = MainWindow._fileSession(self)
        if file is None:                     # Cancel, or a failure it said
            return answer
        try:
            answer.update(await self._stepManager.exportPage().saveFoamMesh(
                file, handOff))
        except (ProjectFileError, OSError) as error:
            reason = getattr(error, 'message', None) or str(error)
            if not ask:
                raise OSError(reason) from error
            await AsyncMessageBox().warning(
                self, self.tr('Save error'), reason)
            answer['reason'] = reason
            return answer
        answer.update(saved=True, path=str(file.path))
        self._updateMenuStates()
        self.statusBar().showMessage(
            self.tr('Saved to {0}.').format(file.path.name), 4000)
        return answer

    def _pageRefusal(self) -> str:
        """Why the pages' edits were not saved, as one sentence."""
        return (str(getattr(self._stepManager, 'saveRefusal', '') or '')
                or self.tr('The page shown has an entry that cannot be saved. '
                           'Correct it, then save the case.'))

    async def _savePageEdits(self, *, ask=True) -> bool:
        """DP-7251. Write what is typed on the pages into the case.

        Every save and Close ask this first. A refused value is named in a
        box; with ``ask`` False (the local API) the caller says it instead,
        from ``_pageRefusal``.
        """
        if await self._stepManager.saveCurrentPage():
            return True
        if ask:
            await AsyncMessageBox().warning(
                self, self.tr('Settings not saved'),
                MainWindow._pageRefusal(self))
        return False

    def _lockedEdits(self) -> str:
        """DP-7944. The typed values a save leaves out, or ''."""
        left = getattr(self._stepManager, 'lockedEdits', None)
        text = left() if callable(left) else ''
        return text if isinstance(text, str) else ''

    async def _leaveLockedEdits(self, *, ask=True) -> bool:
        """DP-7944. Asked before the case is opened again: False to go back
        to values typed on a locked step, which the opening forgets.
        ``ValueError`` names them for a connected program."""
        text = MainWindow._lockedEdits(self)
        if not text:
            return True
        if not ask:
            raise ValueError(text)                              # DP-7980
        return await AsyncMessageBox().question(
            self, self.tr('Settings not saved'),
            self.tr('{0}\n\nOK goes on without it. Cancel goes back to '
                    'it.').format(text),
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel
        ) == QMessageBox.StandardButton.Ok

    async def _sayLockedEdits(self, *, ask=True) -> None:
        """DP-7944. After a save that left them out and kept them on the
        page: said once, not again on every save."""
        text = MainWindow._lockedEdits(self)
        said, self._lockedEditsSaid = (
            self.__dict__.get('_lockedEditsSaid', ''), text)
        if ask and text and text != said:
            await AsyncMessageBox().warning(
                self, self.tr('Settings not saved'),
                self.tr('{0}\n\nIt stays on the page. Everything else is '
                        'saved.').format(text))

    def _refuseOutsideChange(self) -> None:
        """DP-7258. Raise ``ValueError`` when the case was changed outside
        FoamMesh, so a save does not write over it."""
        try:
            app.project.assertUnchanged()
        except CaseConflictError as error:
            raise ValueError(MainWindow._outsideChange(self, error)) from error

    def _outsideChange(self, error) -> str:
        return self.tr(
            'The {0}. Nothing was saved. Use File → Save to choose what to '
            'keep.').format(error)

    async def _sayingWhatItWaitsFor(self, work):
        """DP-8681. Await *work*, a part of a save, and say on the status
        line when it waits for something else that runs in the case."""
        waiting, said = asyncio.ensure_future(work), ''
        try:
            await asyncio.wait({waiting}, timeout=0.5)
            if not waiting.done():
                try:
                    held = app.facadeClient.session().running_operation
                except (AttributeError, FacadeError, RuntimeError,
                        ValueError):
                    held = None
                if held == 'geometry.readiness':
                    said = self.tr(
                        'The save waits for the check of the geometry to '
                        'end.')
                elif held and held not in (             # its own two steps
                        'case.save', 'configuration.commit_working_copy'):
                    said = self.tr(
                        'The save waits for what runs in the case to end.')
                if said:
                    self.statusBar().showMessage(said)
            return await waiting
        finally:
            waiting.cancel()                        # no effect once it ended
            if said and self.statusBar().currentMessage() == said:
                self.statusBar().clearMessage()                 # DP-9617

    async def _writeCase(self, *, ask=True) -> bool:
        """DP-7258. ``case.save`` for every save the window makes.

        A case changed outside FoamMesh is not written over, and a write
        that fails is said in a box; False then. With ``ask`` False the
        reason is raised and no box is shown. File > Save asks what to do
        about an outside change itself (``saveCase``).
        """
        try:
            MainWindow._refuseOutsideChange(self)
            try:
                await MainWindow._sayingWhatItWaitsFor(
                    self, app.facadeClient.run('case.save'))
            except CaseConflictError as error:
                raise ValueError(
                    MainWindow._outsideChange(self, error)) from error
        except (FacadeError, OSError, ValueError) as error:
            if not ask:
                raise
            await MainWindow._sayNotWritten(self, error)
            return False
        return True

    async def _sayNotWritten(self, error) -> None:
        text, details = messages.reasonOf(
            error, self.tr('The case could not be saved.'))
        await AsyncMessageBox().warning(
            self, self.tr('Save error'), text, detailedText=details)

    async def saveCase(self, *, ask=True):
        """File > Save, as the menu runs it; says what became of it.

        Plan 48 PA5. The menu asks the person about a case changed outside
        FoamMesh (Reload, Save copy, Cancel). A caller that cannot be asked
        (``ask=False``, the local API) gets the conflict back as
        ``CaseConflictError`` and nothing is reloaded or copied.
        Returns ``'saved'``, ``'not saved'`` (no case, the page would not
        save, or the write failed) or ``'conflict'`` (the person was asked
        and chose).
        """
        if (app.project is not None
                and await MainWindow._sayingWhatItWaitsFor(
                    self, MainWindow._savePageEdits(self, ask=ask))):
            try:
                # The facade owns the write, so save-time conflict detection has
                # to be asserted here; otherwise a case edited outside FoamMesh
                # would be overwritten without ever offering reload/save-copy.
                app.project.assertUnchanged()
                await MainWindow._sayingWhatItWaitsFor(
                    self, app.facadeClient.run('case.save'))
            except CaseConflictError as error:
                if not ask:
                    raise
                choice = await AsyncMessageBox().question(
                    self, self.tr('Case changed outside FoamMesh'),
                    self.tr('{0}\n\nYes: Reload case\nNo: Save copy\nCancel: Return without saving.').format(error),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No |
                    QMessageBox.StandardButton.Cancel)
                if choice == QMessageBox.StandardButton.Yes:
                    await self._reloadAfterConflict()
                elif choice == QMessageBox.StandardButton.No:
                    await self._saveConflictCopy()
                return 'conflict'
            except (FacadeError, OSError, ValueError) as error:
                # DP-7258. A write that failed said nothing.
                if not ask:
                    raise
                await MainWindow._sayNotWritten(self, error)
                return 'not saved'
            self._updateMenuStates()
            # Plan 54 Addendum A (AA2). The changed parts go into the project
            # file; a changed mesh is packed in the background (A1).
            self._lastFileSave = None
            if not await MainWindow._saveIntoFile(self, ask=ask):
                return 'not saved'
            # DP-5711. Save is offered on a clean case too; say it was done.
            if app.isScratchCase():         # DP-8075
                self.statusBar().showMessage(self.tr(
                    'Saved in a temporary folder only. To keep this case, '
                    'use File\u00a0→\u00a0Save case as.'), 12000)
            elif self._lastFileSave is None:
                self.statusBar().showMessage(self.tr('Case saved.'), 4000)
            await MainWindow._sayLockedEdits(self, ask=ask)
            return 'saved'
        return 'not saved'

    @staticmethod
    def _endPickOffItsPage():
        """DP-8461. The pick a page left open ends when another is shown."""
        shared = sys.modules.get('foammesh.view.gmsh_workflow.shared_pick')
        if shared is not None:           # else no page has asked for a pick
            shared.end_pick_off_its_page()

    def _saveAtStepBoundary(self):
        """Save the case when the person moves to another row (DP-5711).

        Finished stages were already kept as they finished (R182/R202), but
        what was set on a row reached the disk only on File > Save, so a case
        closed without it came back without those settings. Moving off a row
        is the boundary: the case is saved there through the same `case.save`
        File > Save uses, when something is unsaved and nothing is writing the
        case. A case changed outside FoamMesh is not overwritten in silence;
        the status line points at File > Save, which asks.
        """
        project = getattr(app, 'project', None)
        if project is None:
            return False
        if not project.isDirty:
            # DP-8156. The step just finished counts as saved, as it does
            # when its settings are written below.
            keep = getattr(project, 'keepRecords', None)
            if callable(keep) and MainWindow._menuJobState(
                    self) is JobState.IDLE:
                keep()
            return False
        if getattr(self, '_stepBoundarySave', None) is not None:
            return False
        if MainWindow._menuJobState(self) is not JobState.IDLE:
            return False
        try:
            if app.facadeClient.session().read_only:
                return False
        except Exception:                                    # noqa: BLE001
            return False
        try:
            project.assertUnchanged()
        except CaseConflictError:
            self.statusBar().showMessage(self.tr(
                'Not saved automatically: the case was changed outside '
                'FoamMesh. Use File → Save to choose what to keep.'), 8000)
            return False

        def saved(result):
            self._stepBoundarySave = None
            if isinstance(result, FailedResult):
                self.statusBar().showMessage(self.tr(
                    'The case could not be saved automatically: {0}').format(
                        result.message), 8000)
            # A success says nothing on the status line, which may be telling
            # the person something about the row they moved to; the title
            # bar's unsaved mark going away says it.
            self._updateMenuStates()

        self._stepBoundarySave = True
        task = submit(app.facadeClient, 'case.save', {}, then=saved)
        if task is not None:
            self._stepBoundarySave = task
        return True

    @_brings_a_case(kind=case_coming.OPENING)
    async def _reloadAfterConflict(self):
        if app.project is None:
            return
        path = app.project.path
        app.closeProject(closeFile=False)  # Reload explicitly discards the conflicted in-memory state.
        self._projectClosed()
        self._clear()
        try:
            await MainWindow._openCaseOffGuiThread(self, path)
            self._projectOpened()
            MainWindow._fileOpened(self)
        except (OSError, ValueError, Timeout) as error:
            text, details = messages.reasonOf(error, self.tr('The case could not be reloaded.'))
            case_coming.let_go(self)
            await AsyncMessageBox().warning(self, self.tr('Reload error'), text, detailedText=details)

    def _actionSaveAs(self):
        # Plan 53 (DP-6726). Save settings to a new case starts a project
        # elsewhere: the project sheet in create mode asks for the folder
        # only, and the state is written as that folder's next version.
        from foammesh.core.case import project as projects
        model = (projects.model_of_case(app.project.path, app.project.name())
                 if app.project is not None else None)
        # Plan 54 R1. The copy keeps the case's target and mesher: the rows
        # show them and cannot be changed here (changing the mesher is its
        # own command).
        from foammesh.core.case import route as case_route
        try:
            held = (case_route.of_configuration(app.db)
                    if app.project is not None else None)
        except Exception:  # noqa: BLE001 - the sheet still opens
            held = None
        if held is None or case_route.UNSELECTED in held.values():
            # A case from before Plan 54 with no pair yet: nothing to show.
            held = False
        self._dialog = NewProjectDialog(
            self, self.tr('Save as new project'),
            MainWindow._recentLocation(),
            projectVersion=model, mode='create', route=held,
            routeOptions={'fixed': True, 'fixedReason': self.tr(
                'The new project keeps the target and the mesher of this '
                'case.')})
        self._dialog.pathSelected.connect(self._saveAs)
        self._dialog.open()

    def _actionParameters(self):
        """Mesh > Quality thresholds and Settings > Mesh quality (DP-1470)."""
        self._openQualityThresholds()

    def _openQualityThresholds(self):
        """Plan 43 LY13 (D7, D8). Settings > Mesh quality and Mesh > Quality
        thresholds open the one MeshQualityParametersDialog (DP-1470: the item
        used to stand on a Snap row the outline does not have and did nothing).
        Applying it hands the limits to the Quality inspector, so the legend's
        limit line and the cells beyond the limit follow what was typed."""
        from foammesh.view.menu.mesh_quality.mesh_quality_parameters_dialog import (
            MeshQualityParametersDialog)
        # Plan 44 HNG (DP-2689): every open built a child dialog that was never
        # destroyed (a long pass piled them up on the main window); the one
        # that was closed is released before the next is built.
        from shiboken6 import isValid
        old = getattr(self, '_qualityDialog', None)
        if old is not None and isValid(old) and not old.isVisible():
            old.deleteLater()
        self._qualityDialog = MeshQualityParametersDialog(self)
        self._qualityDialog.accepted.connect(self._qualityThresholdsApplied)
        self._qualityDialog.open()

    def _qualityThresholdsApplied(self):
        info = self._displayControl.meshQualityInfo()
        info.applyThresholds()
        self._legendController.refresh()
        if hasattr(self, '_inspectorTimer'):
            self._inspectorShowLimit()
            self._inspectorRefresh()

    def _openStartWindow(self):
        """Plan 57. The Get started box: the cases to open, and a new case.

        Plan 53 and 54 R1: a new case asks for the project folder and the
        target and mesher (the pair last used first) and is made as the
        folder's next version. The box is opened, not run (Plan 50 IP19), so
        a case that opens any other way closes it.
        """
        from foammesh.core.examples import list_examples
        from foammesh.core.case import untitled_cases
        from widgets.get_started_dialog import GetStartedDialog
        if self._getStartedBox() is not None:
            self._startDialog.raise_()
            return
        dialog = GetStartedDialog(
            self, MainWindow._recentLocation(),
            recents=app.settings.getRecentCases(),
            route=app.settings.getLastRoute(), examples=list_examples(),
            untitled=untitled_cases)

        def began(task):
            #: What Create, a case or an example started; the local API
            #: answers when it has ended (DP-7877 to 7879).
            self._startTask = task

        dialog.pathSelected.connect(
            lambda path: began(self._newProjectCase(
                dialog.projectFolder(), path, dialog.route(),
                dialog.meshSettings())))
        dialog.openRequested.connect(
            lambda path: (dialog.accept_choice(),
                          began(self._openRecent(path))))
        dialog.exampleRequested.connect(
            lambda name: (dialog.accept_choice(),
                          began(self._openExample(name))))
        dialog.fileRequested.connect(self._actionOpen)
        dialog.finished.connect(self._getStartedClosed)
        dialog.finished.connect(lambda _result: dialog.deleteLater())
        self._startDialog = dialog
        # DP-7399. The box takes the window, and Qt drops a close request
        # (a tab that closes, the taskbar) sent to a window that is taken.
        self._closeWatch = CloseRequestFilter(self, dialog.reject)
        dialog.finished.connect(self._closeWatch.remove)
        dialog.open()
        self._arrangeForCase()

    def _getStartedClosed(self, result) -> None:
        """Closed without a choice, the button comes up. A choice brings a
        case, and the window is arranged when that has ended."""
        if result != QDialog.DialogCode.Accepted:
            self._arrangeForCase()

    def _getStartedBox(self):
        """The Get started box while it shows, else None."""
        from shiboken6 import isValid
        box = self.__dict__.get('_startDialog')
        if box is None or not isValid(box) or box.isHidden():
            return None
        return box

    def _closeGetStarted(self):
        """A case opens another way: the box gives way."""
        box = MainWindow._getStartedBox(self)
        if box is not None:
            box.reject()

    async def offerGetStarted(self):
        """Plan 57. The box at a start with no file. ``main`` asks for it,
        so a window built by a test or a harness never shows it."""
        if app.project is None and not self._readyToQuit:
            self._openStartWindow()

    #: Object names for the two Plan 33 FORM-03/FORM-02 Help entries, so a
    #: gate can find them without matching on the words.
    STEP_HELP_ACTION = 'actionWhatThisStepIsFor'
    STEP_DETAILS_ACTION = 'actionCalculatedSettingsForThisStep'

    def _installStepHelpActions(self):
        """Put the step page's own two explanations in the Help menu.

        Plan 33 FORM-03 and FORM-02. Each task page used to carry a help
        band of its own -- a header row the height of a control, holding one
        `?` -- and ten of them ended their settings column with a read-only
        table of native mappings. Neither is a setting, and both are now
        where a reader looks for an explanation they did not ask for.

        Added here rather than in the form, because the form is generated.
        """
        menu = getattr(self._ui, 'menuHelp', None)
        if menu is None:
            return
        first = menu.actions()[0] if menu.actions() else None
        menu.setToolTipsVisible(True)  # DP-758
        self._stepHelpAction = QAction(self.tr('What this step is for'), self)
        self._stepHelpAction.setObjectName(self.STEP_HELP_ACTION)
        self._stepHelpAction.triggered.connect(self._openStepHelp)
        self._stepDetailsAction = QAction(
            self.tr('Calculated settings for this step'), self)
        self._stepDetailsAction.setObjectName(self.STEP_DETAILS_ACTION)
        self._stepDetailsAction.triggered.connect(self._openStepDetails)
        separator = QAction(self)
        separator.setSeparator(True)
        for action in (self._stepHelpAction, self._stepDetailsAction,
                       separator):
            menu.insertAction(first, action)
        menu.aboutToShow.connect(self._updateStepHelpActions)
        self._updateStepHelpActions()

    def _notificationTarget(self):
        """Where the user stands now: (step, branch route token or None)."""
        manager = getattr(self, '_stepManager', None)
        if manager is None or manager._externalMeshMode:
            return None
        return (manager._navigation.currentStep(), manager.routeMemo())

    def _goToNotification(self, entry):
        """Stand back where a notification was raised."""
        if entry.target is None:
            return
        step, token = entry.target
        manager = self._stepManager
        if token and manager.restoreRouteMemo(token):
            return
        manager._open(step)

    def _currentStepPage(self):
        """The task page the middle region is showing, if it is showing one."""
        for page in self.findChildren(EngineTaskPage):
            if page.isVisible():
                return page
        return None

    #: DP-6631. The setup steps, as the completion lock names them.
    _SETUP_HELP_STEPS = ((Step.GEOMETRY, 'setup.geometry'),
                         (Step.GEOMETRY_REPAIR, 'setup.preparation'))

    def _currentSetupStep(self):
        """DP-6631. The setup step on screen, when no task page is.

        Geometry and Preparation are not engine task pages, so Help > What
        this step is for was grey on them (live capture 2026-12-04). Their
        help is written in `step_help_texts`. Plan 54 R5: Mesh setup is no
        longer a step.
        """
        manager = getattr(self, '_stepManager', None)
        pages = getattr(manager, '_pages', None) or {}
        for step, step_id in MainWindow._SETUP_HELP_STEPS:
            widget = getattr(pages.get(step), '_widget', None)
            if widget is not None and widget.isVisible():
                return step_id
        return None

    def _updateStepHelpActions(self):
        """Offer each entry only where it has something to open.

        DP-758: a disabled entry says why, on hover and in the status bar,
        instead of being grey with no explanation.

        DP-6631: every step has help. A task page whose purpose is empty
        still opens the window, which says "This step has no description";
        Geometry, Preparation and Mesh setup open their written help.
        """
        page = self._currentStepPage()
        setup = (getattr(self, '_currentSetupStep', lambda: None)()
                 if page is None else None)
        if page is None and setup is None:
            reasons = (self.tr('Open a meshing task to see its help'),) * 2
        elif page is None:
            reasons = ('', self.tr('This step has no calculated settings'))
        else:
            reasons = (
                '',
                '' if page.detailRows()
                else self.tr('This step has no calculated settings'))
        for action, reason in zip(
                (self._stepHelpAction, self._stepDetailsAction), reasons):
            action.setEnabled(not reason)
            action.setToolTip(reason or action.text())
            action.setStatusTip(reason)

    def _openStepHelp(self):
        page = self._currentStepPage()
        if page is not None:
            self._dialog = page.showStepHelp()
            return
        setup = getattr(self, '_currentSetupStep', lambda: None)()
        written = setup_help(setup)
        if written is not None:
            dialog = StepHelpDialog(self.tr(written.title),
                                    self.tr(written.purpose),
                                    self.tr(written.prerequisites), self,
                                    task_id=setup, how_to=[self.tr(step)
                                            for step in written.how_to])
            self._dialog = dialog
            dialog.open()

    def _openStepDetails(self):
        page = self._currentStepPage()
        if page is not None:
            self._dialog = page.showDetails()

    def _actionAbout(self):
        self._dialog = AboutDialog(self)
        self._dialog.open()

    SHORTCUTS_ACTION = 'actionKeyboardShortcuts'

    def _sweepShortcuts(self, *_args):
        """Pick up the Gmsh pages' keys once they exist (Plan 40 UXE1).

        Called on every focus change, and Qt moves the focus while a focused
        widget is being destroyed: walking the window's children then wraps
        half-destroyed objects and the process dies (DP-5736). So the sweep
        runs on the next turn of the event loop, once per burst of changes,
        from a timer the window owns (it dies with the window).
        """
        timer = getattr(self, '_shortcutSweepTimer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(0)
            timer.timeout.connect(lambda: SHORTCUTS.sweep(self))
            self._shortcutSweepTimer = timer
        timer.start()

    def _installShortcutsHelp(self):
        """Help > Keyboard shortcuts... (Plan 40 UXE1). F1 opens it as well."""
        menu = getattr(self._ui, 'menuHelp', None)
        if menu is None:
            return
        self._shortcutsAction = QAction(
            self.tr('Keyboard shortcuts…'), self)
        self._shortcutsAction.setObjectName(self.SHORTCUTS_ACTION)
        self._shortcutsAction.setToolTip(self.tr(
            'Every key of the window in one list. Search it, give a command '
            'other keys, or print the sheet.'))
        self._shortcutsAction.triggered.connect(
            lambda _checked=False: self.showShortcuts())
        first = menu.actions()[0] if menu.actions() else None
        menu.insertAction(first, self._shortcutsAction)

    #: Object name of Help > User manual (DP-7190).
    USER_MANUAL_ACTION = 'actionUserManual'

    def _installUserManualHelp(self):
        """Help > User manual, the first entry (DP-7190).

        Opens the manual shipped in docs/manual in the default browser. F1
        stays Keyboard shortcuts (Plan 40 UXE1), so this has no key of its
        own; the command palette finds it by name.
        """
        menu = getattr(self._ui, 'menuHelp', None)
        if menu is None:
            return
        self._userManualAction = QAction(self.tr('User manual'), self)
        self._userManualAction.setObjectName(self.USER_MANUAL_ACTION)
        self._userManualAction.setToolTip(self.tr(
            'Open the FoamMesh user manual in your web browser: every step, '
            'tool and option, with pictures'))
        self._userManualAction.triggered.connect(
            lambda _checked=False: self._openUserManual())
        first = menu.actions()[0] if menu.actions() else None
        menu.insertAction(first, self._userManualAction)

    def _openUserManual(self):
        if not QDesktopServices.openUrl(manual_url()):
            self.statusBar().showMessage(
                self.tr('Could not open the FoamMesh user manual.'), 6000)

    def showShortcuts(self):
        from foammesh.view.main_window import shortcuts_dialog
        SHORTCUTS.sweep(self)
        return shortcuts_dialog.show(self)

    #: Object names for the Plan 35 CR0 Help entries.
    CRASH_REPORT_ACTION = 'actionCreateCrashReport'
    OPEN_LOGS_ACTION = 'actionOpenLogsFolder'

    def _installDiagnosticsActions(self):
        """Help > "Open logs folder" and "Create crash report..." (Plan 35 CR0)."""
        menu = getattr(self._ui, 'menuHelp', None)
        if menu is None:
            return
        menu.addSeparator()
        self._openLogsAction = QAction(self.tr('Open logs folder'), self)
        self._openLogsAction.setObjectName(self.OPEN_LOGS_ACTION)
        self._openLogsAction.triggered.connect(self._openLogsFolder)
        self._crashReportAction = QAction(self.tr('Create crash report\u2026'), self)
        self._crashReportAction.setObjectName(self.CRASH_REPORT_ACTION)
        self._crashReportAction.setStatusTip(self.tr(
            'Save the logs, crash dumps and system details to a zip on your '
            'Desktop; nothing is sent'))
        self._crashReportAction.triggered.connect(self._createCrashReport)
        menu.addAction(self._openLogsAction)
        menu.addAction(self._crashReportAction)
        # Plan 54 W1. Mesh setup's Diagnostics fold, now under Help.
        from foammesh.view.menu.help import diagnostics_menu
        self._diagnosticsMenu = diagnostics_menu.install(self, menu)

    @staticmethod
    def _logsFolder() -> Path:
        directory = lifecycle.log_directory()
        return Path(directory) if directory else Path(app.settings.settingsPath()) / 'logs'

    def _openLogsFolder(self):
        # The lifecycle log made the folder at start; nothing is created here.
        folder = self._logsFolder()
        if not folder.is_dir() or not QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(folder))):
            self.statusBar().showMessage(
                self.tr('Could not open {0}.').format(folder), 6000)

    def showPreviousCrash(self, records):
        """Plan 35 CR0 step 6: say, without a modal, that a session died."""
        if not records:
            return None
        if self._crashNotice is not None:
            self._crashNotice.dismiss()
        banner = CrashNoticeBanner(records, self._ui.centralwidget)
        banner.reportRequested.connect(self._createCrashReport)
        banner.openLogsRequested.connect(self._openLogsFolder)
        banner.safeModeRequested.connect(self._safeModeNextTime)
        banner.destroyed.connect(lambda *_: setattr(self, '_crashNotice', None))
        self._ui.verticalLayout_23.insertWidget(0, banner)
        self._crashNotice = banner
        return banner

    def _safeModeNextTime(self):
        """Plan 35 CR8: the crash notice's "Start in safe mode next time"."""
        from foammesh.support import safe_mode

        safe_mode.remember_next_start(self._logsFolder())
        lifecycle.record('graphics safe mode chosen for the next start')
        self.statusBar().showMessage(self.tr(
            'FoamMesh will start in graphics safe mode next time.'), 8000)

    def _glInformation(self) -> dict:
        """The OpenGL vendor/renderer a view that has rendered reports."""
        from foammesh.rendering import gl_health
        from widgets.rendering.rendering_widget import RenderingWidget

        # Plan 35 CR8: the strings each view read once it had a context,
        # else the ones this or the last session recorded in the logs.
        for widget in self.findChildren(RenderingWidget):
            information = getattr(widget, 'glInformation', None)
            info = information() if callable(information) else {}
            if info:
                return info
        info = gl_health.recorded(lifecycle.log_directory())
        if info:
            return info
        for widget in self.findChildren(RenderingWidget):
            try:
                window = widget.interactor().GetRenderWindow()
                # Asking a window with no context yet would create one here.
                if window is None or window.GetNeverRendered():
                    continue
                report = window.ReportCapabilities() or ''
            except Exception:                              # noqa: BLE001
                continue
            info = {}
            for line in report.splitlines():
                key, _, value = line.partition(':')
                key = key.strip().lower()
                for name in ('vendor', 'renderer', 'version'):
                    if key == f'opengl {name} string':
                        info[name] = value.strip()
            if info:
                return info
        return {}

    @qasync.asyncSlot()
    async def _createCrashReport(self):
        """Help > Create crash report...: show the list, then write the zip."""
        from foammesh.support import crash_report

        caseRoot = self._captureManager.caseRoot()
        self.statusBar().showMessage(self.tr('Collecting the crash report\u2026'))
        try:
            manifest = await asyncio.to_thread(
                crash_report.collect, caseRoot, log_dir=self._logsFolder(),
                version=meshAppProperties.version,
                gl_info=self._glInformation())
        except Exception as error:                         # noqa: BLE001
            logger.warning('Could not collect a crash report', exc_info=True)
            self.statusBar().clearMessage()
            await AsyncMessageBox().warning(
                self, self.tr('Crash report'),
                self.tr('The crash report could not be collected: {0}').format(error))
            return
        self.statusBar().clearMessage()
        destination = crash_report.default_destination()
        dialog = CrashReportDialog(
            manifest.describe(), destination,
            crash_report._size_text(manifest.size), self)
        self._dialog = dialog
        if await asyncExec(dialog) != QDialog.DialogCode.Accepted:
            return
        try:
            path = await asyncio.to_thread(crash_report.write, manifest, destination)
        except OSError as error:
            await AsyncMessageBox().warning(
                self, self.tr('Crash report'),
                self.tr('The crash report could not be saved: {0}').format(error))
            return
        logger.info('Crash report written to %s', path)
        self.statusBar().showMessage(
            self.tr('Crash report saved to {0}').format(path), 15000)

    def _openLicense(self):
        self._dialog = LicenseDialog(self)
        self._dialog.open()

    def _openTutorials(self):
        if not QDesktopServices.openUrl(tutorial_url()):
            self.statusBar().showMessage(self.tr('Could not open the FoamMesh tutorials.'), 6000)

    @qasync.asyncSlot()
    async def _openPrivacySettings(self):
        await Analytics().editConsent(parent=self)

    @qasync.asyncSlot()
    @_brings_a_case
    async def _createInPlaceCase(self, path, route=None):
        # Plan 54 R1: *route* is the target and mesher the case is written
        # with (``core.case.route.Route``); left out, the pair last used.
        route = self._creationRoute(route)

        # H5. This refused every folder that was not brand new -- including
        # one holding a case made in the same folder minutes earlier, which
        # came back as `new case directory is not empty` or, through the
        # chooser, as the flatly wrong `is not a FoamMesh project`. A folder
        # that already holds a case is not an obstruction; it is the case the
        # user meant. Offer it instead of refusing it.
        from foammesh.core.case import CaseKind, classify_case

        path = Path(path)
        kind = None
        reasons = ''
        if path.is_dir():
            try:
                classification = classify_case(path)
            except (OSError, ValueError):
                classification = None
            if classification is not None:
                kind = classification.kind
                reasons = '; '.join(classification.reasons)

        if kind is CaseKind.FOAMMESH_CASE:
            answer = await AsyncMessageBox().question(
                self, self.tr('Case already here'),
                self.tr('{0} already holds a FoamMesh case.\n\n'
                        'Open it instead?').format(path.name))
            if answer == QMessageBox.StandardButton.Yes:
                await self._openProject(str(path))
            return
        if kind in {CaseKind.OPENFOAM_CASE, CaseKind.RAW_POLY_MESH_CASE}:
            answer = await AsyncMessageBox().question(
                self, self.tr('Case already here'),
                self.tr('{0} already holds an OpenFOAM case.\n\n'
                        'Adopt it instead? Its mesh and dictionaries are '
                        'read where they are; nothing is copied or '
                        'overwritten.').format(path.name))
            if answer == QMessageBox.StandardButton.Yes:
                await self._openProject(str(path))
            return
        if kind is CaseKind.INVALID:
            text = self.tr('{0} cannot hold a new case: {1}').format(
                path, reasons or self.tr('it is not empty'))
            asked_open.refused(text)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), text)
            return

        # DP-7259: the open case is closed once the folder is known to do.
        hadCase = app.project is not None
        if not await self._closeProject():
            asked_open.refused(self.tr('The open case was not closed.'))
            return
        self._clear()

        try:
            # DP-2714: the case's files are written off the GUI thread.
            if await app.createInPlaceCaseAsync(path, route=route):
                MainWindow._listOpenedCase(self)
                self._projectOpened()
            else:
                await MainWindow._bringBackCase(self, hadCase)
        except (FileExistsError, OSError, ValueError) as error:
            reason = messages.wordsOf(error)                        # DP-8388
            asked_open.refused(reason)
            await MainWindow._bringBackCase(self, hadCase)
            await AsyncMessageBox().warning(
                self, self.tr('Case create error'), reason)

    # Compatibility entry point for callers that still invoke the old name.
    async def _createProject(self):
        if self._dialog is None:
            return
        path = getattr(self._dialog, 'projectPath', lambda: None)()
        if path:
            await self._createInPlaceCase(path)

    async def _openCaseOffGuiThread(self, path):
        """Open the case with its event journal set up off the GUI thread.

        DP-6480. MEASURED live: the journal's SQLite set-up held the window
        20.2 s on opening a case while another program kept the disk busy.
        An application object without ``openCaseAsync`` (a stand-in) opens
        it as before.
        """
        try:
            opening = getattr(app, 'openCaseAsync', None)
            if opening is None:
                return app.openCase(path)
            return await opening(path)
        finally:
            # The start-up hold on the local API's case routes (see `start`)
            # ends once the case is open or has failed to open -- not after
            # the error box, which waits for the person.
            release = self.__dict__.pop('_releaseStartupOpen', None)
            if release is not None:
                release()

    @qasync.asyncSlot()
    async def _openProject(self, file):
        await MainWindow._openCaseFile(self, file)

    @_brings_a_case(kind=case_coming.OPENING)
    async def _openCaseFile(self, file, *, ask=True, saveChanges=None):
        """Close the open case and open *file*.

        With *saveChanges* the question whether to save the open case is
        answered already, as for ``_closeProject``.

        With ``ask`` False (the local API, DP-6988) a case that does not open
        raises ``ValueError`` with the sentence the box would show, and no
        box is shown. Not a slot: ``asyncSlot`` also hands a raised error to
        ``sys.excepthook``. A mesh-only ``.foammesh`` opens as a new untitled
        case (DP-7036).

        DP-7259. *file* is unpacked and its settings read while the open case
        is still open, so a file that cannot be opened, or Cancel on its
        recovery, leaves that case as it is. When the open itself fails after
        that, the earlier case is opened again.
        """
        from foammesh.core.case import project_files
        from foammesh.core.case.open_check import check_case_opens
        target = await asyncio.to_thread(
            project_files.classify_open_target, file)
        if target.kind == 'handoff':
            await MainWindow._openMeshOnlyFile(self, file, ask=ask)
            return
        path = Path(file)
        hadCase = getattr(app, 'project', None) is not None
        held = MainWindow._fileSession(self) if hadCase else None
        # The open file again (Change mesher here): it is closed first, for
        # its working folder is unpacked afresh.
        again = held is not None and held is await asyncio.to_thread(
            project_files.session_of_file, path)
        if again:
            path = Path(held.path)
        elif project_files.is_project_file_path(path):
            path = await MainWindow._unpackForOpen(self, path, ask=ask)
            if path is None:
                return
        if hadCase and not again:
            try:
                await asyncio.to_thread(check_case_opens, path)
            except Exception as error:  # noqa: BLE001 - said, or raised again
                await MainWindow._caseDidNotOpen(self, path, error, ask=ask)
                return
        if not await (self._closeProject() if saveChanges is None
                      else self._closeProject(saveChanges=saveChanges)):
            await MainWindow._letUnopenedGo(self, path)
            asked_open.refused(self.tr('The open case was not closed.'))
            if not ask:
                raise ValueError('the open case was not closed')
            return
        self._clear()
        if again:
            path = await MainWindow._unpackForOpen(self, path, ask=ask)
            if path is None:
                return
        try:
            await MainWindow._openCaseOffGuiThread(self, path)
            MainWindow._listOpenedCase(self)
            self._projectOpened()
            MainWindow._fileOpened(self)
        except Exception as error:  # noqa: BLE001 - said, or raised again
            await MainWindow._caseDidNotOpen(
                self, path, error, ask=ask, hadCase=hadCase and not again)
            return
        asked_open.opened()
        MainWindow._sayEarlierState(self, ask=ask)
        if self.__dict__.get('_startupCasePath') in (str(file), str(path)):
            self._startupCasePath = None

    def _sayEarlierState(self, *, ask) -> None:
        """DP-7797. Say that the opened project file lacks its last save:
        in the Console and on the status line, and with *ask* in a box."""
        session = MainWindow._fileSession(self)
        notice = '' if session is None else session.notice
        if not notice:
            return
        asked_open.warned(notice)
        MainWindow._sayInConsole(self, notice)
        self.statusBar().showMessage(notice, 30000)
        if ask:
            spawn(AsyncMessageBox().warning(
                self, self.tr('Earlier state opened'), notice),
                what='Saying that an earlier state was opened')

    async def _unpackForOpen(self, file, *, ask):
        """The working folder the project file *file* was unpacked into, or
        None when it was not opened (the reason was said)."""
        # Plan 54 Addendum A (AA2). A version file opens into its working
        # folder, which is the case the window works on.
        working = None
        try:
            working = await MainWindow._openProjectFile(self, file, ask=ask)
        finally:
            if working is None and self.__dict__.get(
                    '_startupCasePath') == str(file):
                self._startupCasePath = None
        return None if working is None else Path(working)

    async def _caseDidNotOpen(self, path, error, *, ask, hadCase=False):
        """Say why the case at *path* did not open, or raise it with ``ask``
        False. With *hadCase* the case closed for it is opened again first,
        so the reason is not wiped off the status line by that open."""
        await MainWindow._letUnopenedGo(self, path)
        await MainWindow._bringBackCase(self, hadCase)
        try:
            await MainWindow._sayWhyNotOpened(self, path, error, ask=ask)
        finally:
            if self.__dict__.get('_startupCasePath') == str(path):
                self._startupCasePath = None

    async def _sayWhyNotOpened(self, path, error, *, ask):
        sentence, offer = '', False
        if isinstance(error, FileNotFoundError):
            app.settings.removeRecent(path)
            self._recentFilesMenu.setRecents(app.settings.getRecentCases())
            # H5. This said `is not a FoamMesh project` for a folder that had
            # simply been moved, renamed or deleted -- a diagnosis of the
            # wrong thing entirely, and one that sent people looking for a
            # case format problem that was not there.
            sentence = self.tr(
                '{0} is no longer there. It has been moved, renamed '
                'or deleted since it was last opened.').format(path)
        elif isinstance(error, Timeout):
            sentence = self.tr('{0} is already open in another program.').format(path.name)
        elif isinstance(error, ValidationError):
            # DP-6475. This said "Configuration error: <path> — <name>." in a
            # box only, and nothing at all reached the status line, the
            # Console or the log -- so a case named on the command line that
            # could not be read left the window at "No case open" with no
            # word why. The sentence names the case and the field.
            sentence = getattr(error, 'sentence', None)
            if not sentence:
                toMessage = getattr(error, 'toMessage', None)
                sentence = self.tr('The case in {0} cannot be opened: {1}').format(
                    path, toMessage() if callable(toMessage) else error)
            MainWindow._sayCaseNotOpened(self, sentence)
        elif isinstance(error, (OSError, ValueError)):
            # DP-6590. This read "cannot open case: directory is neither an
            # empty, OpenFOAM, nor FoamMesh case" -- a raw exception string
            # that did not name the folder -- with OK as the only way on.
            sentence = MainWindow.caseNotOpenedSentence(self, path, error)
            MainWindow._sayCaseNotOpened(self, sentence)
            offer = True
        else:
            raise error
        asked_open.refused(sentence)
        if not ask:
            raise ValueError(sentence) from error
        case_coming.let_go(self)
        if offer:
            MainWindow.offerAnotherCase(self, sentence)
        else:
            await AsyncMessageBox().warning(
                self, self.tr('Project open error'), sentence)

    async def _letUnopenedGo(self, path):
        """Close the project file unpacked at *path* when its case is not the
        open one. Its working folder is kept for recovery when it holds
        anything the file does not."""
        from foammesh.core.case import project_files
        opened = getattr(app, 'project', None)
        if opened is not None and shares.same_text(
                opened.path) == shares.same_text(shares.full_path(path)):
            return
        session = project_files.session_for(path)
        if session is None or Path(session.working) != Path(path):
            return

        def close():
            session.close(save=False, remove=not session.changed_parts())
        await asyncio.to_thread(close)

    async def _bringBackCase(self, hadCase=True) -> bool:
        """DP-7259. Open the case closed last again, when the one it was
        closed for did not open and no case is open now. *hadCase* False:
        none was open before, so there is nothing to bring back."""
        back = self.__dict__.get('_closedCase')
        if (not hadCase or back is None or app.project is not None
                or not await asyncio.to_thread(Path(back).exists)):
            return False
        try:
            with asked_open.during(None):       # not the case asked for
                await MainWindow._openCaseFile(self, back, ask=False)
        except (FacadeError, OSError, ValueError) as error:
            logger.warning('The earlier case was not opened again: %s', error)
        return app.project is not None

    @_brings_a_case(kind=case_coming.OPENING)
    async def _openChosen(self, file):
        """Open, Recent cases and ``--open``: a ``.foammesh`` version file,
        or an untitled case. A case folder saved by an earlier build is
        refused in one line (Plan 54 A5). A mesh-only ``.foammesh`` becomes a
        new untitled case with its mesh (DP-7036)."""
        with asked_open.opening(file) as asked:
            opened = await MainWindow._openChosenCase(self, file)
            # DP-7877. The changes that wait in the case are answered as its
            # bar's buttons answer them.
            offer = getattr(self.__dict__.get('_autosaveBars'), 'offer', None)
            if asked.opened and offer is not None:
                asked.left_work = offer.answer(asked.leftover,
                                               asked.left_work)
            return opened

    async def _openChosenCase(self, file):
        from foammesh.core.case import project_files
        MainWindow._closeGetStarted(self)
        target = await asyncio.to_thread(
            project_files.classify_open_target, file)
        if target.kind == 'handoff':
            if self.__dict__.get('_startupCasePath') == str(file):
                self._startupCasePath = None
            return await MainWindow._openMeshOnlyFile(self, target.path)
        # DP-7472. A file that is not on its share is said now: every further
        # look at a share that is gone takes 21 seconds.
        gone = (target.kind == 'missing' and shares.on_share(file)
                and project_files.is_project_file_path(file))
        if gone or target.kind in ('folder_case', 'other'):
            if self.__dict__.get('_startupCasePath') == str(file):
                self._startupCasePath = None
            if gone or target.kind == 'folder_case':
                app.settings.removeRecent(file)
                self._recentFilesMenu.setRecents(app.settings.getRecentCases())
            MainWindow._sayCaseNotOpened(self, target.refusal)
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Project open error'), target.refusal)
            return
        await self._openProject(str(file))

    async def _openMeshOnlyFile(self, path, *, ask=True) -> bool:
        """DP-7036. A ``.foammesh`` that holds one mesh and no project
        (Export → FoamMesh file, up to 1.1.13): a new untitled case with that
        mesh in it. The case is made first, so a mesh that cannot be read
        leaves the open case open. The file itself is left as it is. Whether
        the new case is open; with ``ask`` False a reason is raised, not
        shown."""
        from foammesh.core.case import discard_scratch_case
        from foammesh.core.import_export import foammesh_import
        path = Path(path)
        self.statusBar().showMessage(
            self.tr('Reading the mesh of {0}…').format(path.name))
        try:
            folder = await asyncio.to_thread(
                foammesh_import.case_from_handoff, path)
        except (FacadeError, foammesh_import.FoamMeshExportError, OSError,
                ValueError) as error:
            text, details = messages.reasonOf(
                error, self.tr('The mesh could not be read.'))
            MainWindow._sayCaseNotOpened(self, text)
            if not ask:
                raise ValueError(text) from error
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Project open error'), text,
                detailedText=details)
            return False
        opened = False
        try:
            await self._openCaseFile(folder, ask=ask)
            opened = (app.project is not None and
                      Path(app.project.path).resolve() == folder.resolve())
        finally:
            if not opened:
                await asyncio.to_thread(discard_scratch_case, folder)
        if opened:
            self.statusBar().showMessage(self.tr(
                '{0} holds a mesh and no project, so its mesh is in a new '
                'untitled case. Save the case to keep it.').format(path.name),
                12000)
        return opened

    @qasync.asyncSlot()
    async def _openChosenSlot(self, file):
        await MainWindow._openChosen(self, file)

    #: DP-6590. The object name of the project-open error box.
    OPEN_ERROR_BOX = 'projectOpenErrorBox'

    def caseNotOpenedSentence(self, path, error) -> str:
        """DP-6590. Why a case did not open, as a sentence naming the folder."""
        tr = getattr(self, 'tr', None) or (lambda text: text)
        which = (tr('the last case') if self.__dict__.get('_startupCasePath')
                 == str(path) else tr('the case'))
        text = str(error)
        if 'neither an empty, OpenFOAM, nor FoamMesh case' in text:
            return tr('FoamMesh could not open {0}, {1}. The folder is not '
                      'empty and is not an OpenFOAM or FoamMesh case.').format(
                          which, path)
        reason = text
        for prefix in ('cannot open case in place: ', 'cannot open case: '):
            if reason.startswith(prefix):
                reason = reason[len(prefix):]
                break
        reason = reason.strip().rstrip('.')
        if reason:
            reason = reason[:1].upper() + reason[1:] + '.'
        return tr('FoamMesh could not open {0}, {1}. {2}').format(
            which, path, reason).strip()

    def offerAnotherCase(self, sentence: str):
        """DP-6590. The open error, with the ways on: Open another…, Get
        started…, OK. Not awaited: the box waits for the person, the window
        does not."""
        tr = getattr(self, 'tr', None) or (lambda text: text)
        if QApplication.instance() is None:
            # No application, no box (a head-less shell): the status line,
            # the Console and the log already carry the sentence.
            return None
        mbox = messages.box(QMessageBox.Icon.Warning, tr('Project open error'),
                            sentence, QMessageBox.StandardButton.NoButton,
                            self if isinstance(self, QWidget) else None)
        mbox.setObjectName(MainWindow.OPEN_ERROR_BOX)
        another = mbox.addButton(tr('Open another…'),
                                 QMessageBox.ButtonRole.ActionRole)
        another.setObjectName('openAnotherCase')
        start = mbox.addButton(tr('Get started…'), QMessageBox.ButtonRole.ActionRole)
        start.setObjectName('openStartWindow')
        ok = mbox.addButton(QMessageBox.StandardButton.Ok)
        mbox.setDefaultButton(ok)
        mbox._ownActionButtons = (another, start)

        def chosen(clicked):
            if clicked is another:
                self._actionOpen()
            elif clicked is start:
                self._openStartWindow()

        return messages.openBox(mbox, chosen)

    def _sayStillComing(self, error) -> None:
        """DP-8547. Why a request to open is not taken now. The case on its
        way goes on; a box would stand in front of it."""
        asked_open.refused(error, error.code)
        self.statusBar().showMessage(str(error))

    def _sayLeftOut(self, coming) -> None:
        """DP-8547. The files refused while *coming* was on its way, once it
        has ended: opening a case empties the status line."""
        text = coming.left_out_text()
        MainWindow._sayInConsole(self, text)
        if not self.statusBar().currentMessage():
            self.statusBar().showMessage(text, 12000)

    def _sayCaseNotOpened(self, sentence: str):
        """DP-6475. Where a person looks when a case did not open: the status
        line, the Console and the log. The box that follows is not modal and
        may sit behind the window, so it is not the only word."""
        logger.warning('Case not opened: %s', sentence)
        asked_open.refused(sentence)
        self.statusBar().showMessage(sentence)
        MainWindow._sayInConsole(self, sentence)
        # With no case open the console is off the screen; the reason is in it.
        self._caseNotOpened = True
        arrange = getattr(self, '_arrangeForCase', None)
        if callable(arrange):
            arrange()

    @qasync.asyncSlot()
    async def _saveAs(self, path):
        await MainWindow.saveStateAs(self, path)

    @_brings_a_case(kind=case_coming.SAVING,
                    asks=lambda named: named.get('open_copy') is None,
                    refused=lambda path, **_named: {
                        'saved': False, 'path': str(path), 'opened': False})
    async def saveStateAs(self, path, *, open_copy=None):
        """File > Save as, as the menu runs it; says what became of it.

        Plan 48 PA5. Written as the menu writes it: the settings and the
        geometry (the mesh is not copied). With ``open_copy``
        left out the person is shown the progress and asked whether to open
        the copy. With ``open_copy`` True or False the question is answered
        and no dialog is raised (the local API): a copy that cannot be
        written raises ``OSError``/``ValueError`` with the reason the dialog
        would give. Returns ``{'saved', 'path', 'opened'}``. Without the
        dialog, Cancel is ``cancelSaveAs`` (the local API's
        ``window.save_as.cancel``), polled between the copy's writes as the
        dialog's Cancel is.
        """
        answered = open_copy is not None
        if not await MainWindow._savePageEdits(self, ask=not answered):
            answer = {'saved': False, 'path': str(path), 'opened': False}
            if answered:
                answer['reason'] = MainWindow._pageRefusal(self)
            return answer
        progressDialog = None
        cancelEvent = threading.Event()
        self._saveAsCancel = cancelEvent
        if not answered:
            # Plan 39 VI1 (F6b). Cancel is polled between the copy's writes, so a
            # cancelled Save as leaves no destination at all.
            progressDialog = ProgressDialog(
                self, self.tr('Save FoamMesh state as'), cancelable=True,
                autoCloseOnCancel=False)
            progressDialog.open()

            progressDialog.setLabelText(self.tr(
                'Copying the settings and the geometry; the mesh is not '
                'copied.'))
        # Plan 54 Addendum A (AA2). A new project's version is a .foammesh
        # file: the state is written into the file's working folder and
        # packed into the file.
        from foammesh.core.case import project_files
        from foammesh.core.case.project_file import ProjectFileError
        target = Path(path)
        asFile = project_files.is_project_file_path(target)
        root = MainWindow._workRoot(self) if asFile else None
        if asFile and await asyncio.to_thread(target.exists):
            self._saveAsCancel = None
            error = FileExistsError(
                f'{target.name} is already there, so it was not written '
                f'over.')
            if answered:
                raise error
            if progressDialog is not None:
                progressDialog.close()
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Save state error'), str(error))
            return {'saved': False, 'path': str(path), 'opened': False}
        try:
            written = (await asyncio.to_thread(
                project_files.staging_folder, target, work_root=root)
                       if asFile else target)
            await asyncio.to_thread(
                app.project.saveStateAsCase, written,
                cancelled=(progressDialog.isCanceled
                           if progressDialog is not None else cancelEvent.is_set))
        except StateSaveCancelled:
            if asFile:
                await asyncio.to_thread(
                    project_files.discard_staging, target, work_root=root)
            if progressDialog is not None:
                progressDialog.close()
            self.statusBar().showMessage(
                self.tr('Save as cancelled; nothing was written.'), 8000)
            return {'saved': False, 'path': str(path), 'opened': False}
        except ProjectFileError as error:
            # DP-8460. The working folder cannot be made; nothing is written.
            if answered:
                raise OSError(error.message) from error
            progressDialog.close()
            case_coming.let_go(self)
            await AsyncMessageBox().warning(
                self, self.tr('Save state error'), error.message)
            return {'saved': False, 'path': str(path), 'opened': False}
        except (OSError, ValueError, FileExistsError) as error:
            if asFile:
                await asyncio.to_thread(
                    project_files.discard_staging, target, work_root=root)
            if answered:
                raise
            progressDialog.close()
            text, details = messages.reasonOf(error, self.tr('The state could not be saved.'))
            case_coming.let_go(self)
            await AsyncMessageBox().warning(self, self.tr('Save state error'), text, detailedText=details)
            return {'saved': False, 'path': str(path), 'opened': False}
        finally:
            if self._saveAsCancel is cancelEvent:
                self._saveAsCancel = None
        if progressDialog is not None:
            progressDialog.close()
        session = None
        if asFile:
            from foammesh.core.case import CaseMetadataError
            from foammesh.core.case import project as projects
            try:
                # Plan 53. A copy written as a version records its project.
                # DP-8449: a refusal of it was raised unhandled.
                owner = projects.project_of_version(path)
                if owner is not None:
                    await asyncio.to_thread(
                        projects.record_project, written, owner)
                session = await asyncio.to_thread(
                    project_files.create_file, target, written,
                    work_root=root)
            except (ProjectFileError, CaseMetadataError, OSError) as error:
                await asyncio.to_thread(
                    project_files.discard_staging, target, work_root=root)
                reason = messages.wordsOf(error)                    # DP-8388
                if answered:
                    raise OSError(reason) from error
                case_coming.let_go(self)
                await AsyncMessageBox().warning(
                    self, self.tr('Save state error'), reason)
                return {'saved': False, 'path': str(path), 'opened': False}
        if not answered:
            open_copy = await messages.questionAsync(
                self, self.tr('Settings copied'),
                # DP-9120. In plain words.
                self.tr('The settings and the geometry were copied to the new '
                        'case, without a mesh. Open it now?'),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            open_copy = open_copy == QMessageBox.StandardButton.Yes
        answer = {'saved': True, 'path': str(path), 'opened': bool(open_copy)}
        if session is not None:
            answer.update(session.answer())
        if session is not None and not open_copy:
            # Not opened here: the file is closed and its folder removed.
            await asyncio.to_thread(session.close, save=False, remove=True)
            answer['working_folder'] = None
        if open_copy:
            await self._openProject(str(path))
        else:
            self.statusBar().showMessage(
                self.tr('Saved FoamMesh state to {0}.').format(path), 8000)
        return answer

    def cancelSaveAs(self) -> bool:
        """Cancel the Save as that is running without its dialog, as the
        dialog's Cancel does; whether one was running."""
        event = getattr(self, '_saveAsCancel', None)
        if event is None:
            return False
        return event.set() is not False

    def _disableMenubar(self):
        # DP-5711. The File menu used to go grey as a whole, so during a run
        # Save could not even be pointed at to learn why it was off. The menu
        # now stays open and each of its entries is held off instead (the
        # same lock: nothing in it can be chosen), and Save's tooltip says why.
        entries = fileMenuEntries(self._ui)
        if entries is None:
            self._ui.menuFile.setEnabled(False)
        elif not getattr(self, '_batchLocked', False):
            self._batchFileHeld = [action for action in entries
                                   if action.isEnabled()]
        self._ui.menuMesh.setEnabled(False)
        # DP-756. An undo under a running batch rewrites the case the batch
        # is still writing, so Edit goes too, and its keys with it.
        self._ui.menuEdit.setEnabled(False)
        self._batchLocked = True
        holdBatchLock(self._ui, True)

    def _enableMenubar(self):
        self._ui.menuFile.setEnabled(True)
        # DP-5711. Give back what the batch held; the policy refresh below
        # then settles the entries it owns (Save is offered again at once).
        for action in getattr(self, '_batchFileHeld', None) or ():
            action.setEnabled(True)
        self._batchFileHeld = []
        self._ui.menuMesh.setEnabled(True)
        self._ui.menuEdit.setEnabled(True)
        self._batchLocked = False
        self._updateMenuStates()

    def keepUntitledText(self) -> str:
        """DP-6592. The untitled-case question: one sentence, no button key."""
        tr = getattr(self, 'tr', None) or (lambda text: text)
        return tr('This case has never been saved anywhere permanent. It is '
                  'in a temporary folder, which Windows may empty.')

    def keepUntitledDress(self, scratch) -> dict:
        """DP-6592. Keep… (primary), Discard, Cancel; the path small and muted."""
        tr = getattr(self, 'tr', None) or (lambda text: text)
        return {'labels': {QMessageBox.StandardButton.Ok: tr('Keep…'),
                           QMessageBox.StandardButton.Discard: tr('Discard'),
                           QMessageBox.StandardButton.Cancel: tr('Cancel')},
                'primary': QMessageBox.StandardButton.Ok,
                'informative': str(scratch), 'mutedInformative': True}

    async def _askAboutRun(self):
        """The button pressed on "A case operation is running". DP-7947: with
        the run over there is nothing to ask, so the box goes; the case stays
        open, the one answer that loses nothing."""
        path = getattr(app.project, 'path', None)
        box = AsyncMessageBox()
        asked = asyncio.ensure_future(box.question(
            self, self.tr('Active operation'),
            self.tr('A case operation is running.\n\nYes: Cancel operation\n'
                    'No: Keep running and keep this case open\nCancel: Return'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No |
            QMessageBox.StandardButton.Cancel))
        while not asked.done():
            await asyncio.wait({asked}, timeout=0.2)
            if not asked.done() and not pipeline_cancel.run_active(
                    app.jobManager, path):
                box.answer(QMessageBox.StandardButton.Cancel)
                self.statusBar().showMessage(self.tr(
                    'The operation has ended. The case is still open.'), 8000)
                break
        return await asked

    @qasync.asyncSlot()
    async def _closeProject(self, toQuit=False, saveChanges=None):
        # DP-2764. ``saveChanges`` answers the close's questions as their
        # buttons would -- True is *Save changed*'s Ok, False its Discard
        # (and the untitled-case question's Discard) -- for a signed client
        # closing over the local API; None asks the person, as a click does.
        # A queued close signal can outlive the native QMainWindow when a
        # second, already-authorized close arrives before this coroutine is
        # scheduled. Never dereference a deleted Qt wrapper.
        from shiboken6 import isValid
        if not isValid(self):
            return False
        if toQuit and case_coming.under_way(self) is not None:
            # DP-8547. A window that went while a case was on its way left the
            # working folder, asked about at the next open.
            if self.__dict__.get('_quitWaits'):
                return False
            self._quitWaits = True
            try:
                await case_coming.settled(self)
            finally:
                self._quitWaits = False
            if not isValid(self):
                return False
        await MainWindow._picturesWritten(self)
        if not isValid(self):
            return False
        if app.project is None:
            if toQuit:
                await MainWindow._waitForClosingFile(self)
                if self._readyToQuit:
                    return True
                self._readyToQuit = True
                self.close()
            return True

        if pipeline_cancel.run_active(
                app.jobManager, getattr(app.project, 'path', None)):
            choice = await MainWindow._askAboutRun(self)
            if choice == QMessageBox.StandardButton.Yes:
                if not await MainWindow._stopRun(self):
                    self.statusBar().showMessage(
                        self.tr('Cancellation is still completing; the case remains open.'), 5000)
                    return False
            else:
                return False

        # DP-7251. What is typed on a page counts as a change here, and it is
        # written only once the person says Ok: saving it before the question
        # would change the case Discard is about to leave alone, and a value
        # the case refuses would leave no way to close it.
        typed = MainWindow._typedOnPages(self)

        # D7. A relocation has just written the case; asking again whether
        # to save it is the fourth dialog of a four-dialog save, and its only
        # honest answer is the one already given.
        discarded = False
        lost = MainWindow._unsaved(self)
        # DP-7476. Save case as has just written these changes to the next
        # version. What is typed since then is not in it, and is asked about.
        since = (bool(self.__dict__.get('_copiedFrom')          # DP-7970
                      or self._relocatingScratch)
                 and MainWindow._changedSinceCopy(self))
        if since and self._relocatingScratch:
            return False        # the temporary case goes with that change
        copied = (bool(lost) and not typed and not app.project.isDirty
                  and not since and self.__dict__.get('_copiedFrom')
                  == MainWindow._reopenPath(self))
        if copied:
            discarded = True
            self._copiedLeft = self._copiedFrom
        elif lost and not self._relocatingScratch:
            left = MainWindow._lockedEdits(self)                # DP-7944
            if self.__dict__.get('_reopeningCase'):
                # DP-7798. Answered with the change it is reopened for.
                confirm = QMessageBox.StandardButton.Ok
            elif saveChanges is None:
                box = AsyncMessageBox()
                asked = box.question(
                    self, self.tr('Save changes'),
                    MainWindow._saveQuestion(self, lost) + (self.tr(
                        '\n\nThis case was changed while the new version '
                        'was written. That change is not in the new '
                        'version.') if since else '') + (self.tr(
                        '\n\n{0} It is lost when the case closes; Cancel '
                        'goes back to it.').format(left) if left else ''),
                    QMessageBox.StandardButton.Ok
                    | QMessageBox.StandardButton.Cancel
                    | QMessageBox.StandardButton.Discard)
                # DP-9122. The button says what it does.
                if (shown := getattr(box, '_mbox', None)) is not None:
                    shown.button(QMessageBox.StandardButton.Ok).setText(
                        self.tr('Save'))
                confirm = await asked
            else:
                confirm = (QMessageBox.StandardButton.Ok if saveChanges
                           else QMessageBox.StandardButton.Discard)

            if confirm == QMessageBox.StandardButton.Ok:
                # Not saved: the case stays open, and Close can be asked for
                # again to discard instead. A caller that answered for the
                # person reads the reason on the status line.
                ask = saveChanges is None
                try:
                    if not await MainWindow._savePageEdits(self, ask=ask):
                        if not ask:
                            self.statusBar().showMessage(
                                MainWindow._pageRefusal(self))
                        return False
                    if not await MainWindow._writeCase(self, ask=ask):
                        return False
                    if not await MainWindow._mayCloseFile(self, ask=ask):
                        return False
                except (FacadeError, OSError, ValueError) as error:
                    text, _details = messages.reasonOf(
                        error, self.tr('The case could not be saved.'))
                    self.statusBar().showMessage(text)
                    return False
            elif confirm == QMessageBox.StandardButton.Cancel:
                return False
            else:
                discarded = True

        # The one guard that actually prevents loss. An untitled case is in
        # the temporary folder, and "save" above only wrote it back there --
        # so closing is the moment to be told, and it must name the folder
        # rather than say "unsaved".
        letGo = False
        if (app.isScratchCase() and not self._relocatingScratch
                and not self.__dict__.get('_reopeningCase')):
            scratch = Path(app.project.path)
            # DP-6592. The body explained each button ("Ok: choose where to
            # keep it ..."), which meant the buttons were badly named. They
            # say what they do now -- Keep… (primary), Discard, Cancel --
            # and the temporary path sits beneath, smaller and muted. The
            # answers are the same StandardButtons (Ok keeps, Discard lets
            # it go, Cancel goes back), so every caller reads them as before.
            confirm = QMessageBox.StandardButton.Discard if saveChanges is False else \
                await messages.questionAsync(
                self, self.tr('Keep this untitled case?'),
                MainWindow.keepUntitledText(self),
                QMessageBox.StandardButton.Ok
                | QMessageBox.StandardButton.Cancel
                | QMessageBox.StandardButton.Discard,
                QMessageBox.StandardButton.Ok,
                dress=MainWindow.keepUntitledDress(self, scratch))
            if confirm == QMessageBox.StandardButton.Cancel:
                return False
            if confirm == QMessageBox.StandardButton.Ok:
                if not await self._relocateScratchCase():
                    return False
                # Relocation opened the saved case, so the scratch one this
                # call was asked to close no longer exists. Close that.
                return await self._closeProject(toQuit, saveChanges)
            letGo = True

        # DP-6479. A run-list entry still queued for its writer thread is
        # on disk before the case it belongs to is let go.
        from foammesh.core.jobs import run_listing
        await asyncio.to_thread(run_listing.flush, 60)
        # DP-8984. Nor does a check that the last run started go on into the
        # case that is opened next.
        try:
            await app.facade.domain.checks_make_way(
                app.facadeClient.session())
        except (AttributeError, FacadeError):
            logger.debug('no checks to stop', exc_info=True)
        closing = Path(app.project.path)
        self._lockedEditsSaid = ''
        # DP-7259: what opens this case again when the next one does not.
        self._closedCase = MainWindow._reopenPath(self)
        # DP-8156: a Discard gives back the geometry and the steps as well.
        app.closeProject(closeFile=False, declined=discarded and not letGo)
        self._projectClosed()
        self._clear()
        if letGo:       # DP-7471: listed no more, and swept a week later
            from foammesh.core.case import mark_discarded
            await asyncio.to_thread(mark_discarded, closing)
        # Plan 54 Addendum A (AA2). The project file is packed and its
        # working folder removed (after a Discard the file keeps what was
        # last saved).
        # DP-7518. Remembered: the same file opened again waits for it.
        packing = asyncio.ensure_future(MainWindow._closeProjectFile(
            self, closing, discarded=discarded, keep=copied))
        self._fileClosing = (self._closedCase, packing)
        await packing

        if toQuit:
            self._readyToQuit = True
            self.close()

        return True

    def _cancelSectionJobs(self, reason):
        tool = self._displayControl.cutTool()
        cancel = getattr(tool, 'cancelSectionJobs', None)
        if cancel is not None:
            cancel(reason)

    def _sectionRemeshEvent(self, **_payload):
        # Any rewrite of the mesh stops a section worker still cutting it.
        self._cancelSectionJobs('remesh')

    def _stepsMovedByHistory(self, **_payload):
        """DP-8999. The steps an Undo, a Redo or a Restore opens are not
        unlocked by a person. Preparation was cleared as after an unlock:
        that threw the prepared geometry away, and was a new step of the
        history, so that nothing could be redone any more. Said as the move
        begins: the window is told of a long one after its first step."""
        steps = getattr(self, '_stepManager', None)
        if steps is not None:
            steps.unlockedFromOutside = True

    def _sectionUnlockEvent(self, **payload):
        # `mesh.workflow.unlock` publishes a quality change for its task.
        steps = getattr(self, '_stepManager', None)
        if (str(payload.get('operation') or '').startswith('history.')
                and steps is not None):
            # DP-8847. A step opened by an Undo keeps the prepared geometry:
            # the Redo is of a case that has it.
            steps.unlockedFromOutside = True
        if payload.get('operation') == 'mesh.workflow.unlock':
            self._cancelSectionJobs('unlock')
            try:                                                # DP-8840
                source = app.facadeClient.session().event_source()
            except (AttributeError, RuntimeError):
                source = None
            if steps is not None:
                steps.unlockedFromOutside = (
                    source in MainWindow._OUTSIDE_SOURCES)

    def _mountGmshTools(self):
        # Plan 48 GM11b: the Gmsh tool dock, menus and keys (view/gmsh_tools).
        from foammesh.view.gmsh_tools import mount
        mount.mount(self)

    def _printLoadNotes(self):
        """DP-5712. Say in the Console what the load read differently."""
        try:
            notes = list(getattr(app.project.db(), 'loadNotes', ()) or ())
        except Exception:  # noqa: BLE001 - never block opening a case
            return
        for note in notes:
            MainWindow._sayInConsole(self, str(note))

    def _projectOpened(self):
        MainWindow._closeGetStarted(self)
        from foammesh.view.gmsh_tools import mount
        mount.project_opened(self)
        from foammesh.view.main_window import window_api
        window_api.project_opened(self)
        listed = MainWindow._recentPath()
        if listed is not None:
            self._recentFilesMenu.updateRecentest(listed)
        # MEASURED 2026-09-03: the start-up prompt "Open a case or create a
        # new case to begin." stayed in the status bar through the whole
        # meshing route, because nothing ever cleared a message that has no
        # timeout. An open project is the answer to that prompt.
        self.statusBar().clearMessage()
        MainWindow._printLoadNotes(self)

        # 10MB(=10,485,760=1024*1024*10)
        # Plan 39 VI14d. Written by a thread of its own: a record logged on this
        # thread waited a second for the file system (virus scanner) once.
        self._handler = DeferredHandler(RotatingFileHandler(
            app.project.storagePath / 'log.txt', maxBytes=10485760,
            backupCount=5))
        self._handler.setFormatter(logging.Formatter("[%(asctime)s][%(name)s] ==> %(message)s"))
        logging.getLogger().addHandler(self._handler)
        scene_events = (
            Event.TRANSACTION_APPLIED,
            Event.ARTIFACT_GEOMETRY_CHANGED, Event.ARTIFACT_MESH_CHANGED,
        )
        # DP-363. These three replace the stored values under the user, so
        # the form they are looking at has to be repainted to match.
        history_events = (
            Event.UNDONE, Event.REDONE, Event.ARTIFACT_RESTORED,
        )
        menu_events = (
            Event.ARTIFACT_QUALITY_CHANGED, Event.ARTIFACT_STALE,
            Event.WORKFLOW_MODE_CHANGED, Event.WORKFLOW_STEP_STALE,
            Event.PROJECT_SAVED, Event.PROJECT_UNSAVED,
        )
        from foammesh.core.gmsh.geometry_build import watch_builds
        self._projectEventUnsubscribes = [
            app.events.subscribe(event, self._scheduleProjectRefresh)
            for event in scene_events
        ] + [
            app.events.subscribe(event, self._stepsMovedByHistory)
            for event in history_events
        ] + [
            app.events.subscribe(event, self._scheduleProjectReload)
            for event in history_events
        ] + [
            app.events.subscribe(event, self._scheduleMenuRefresh)
            for event in menu_events
        ] + [
            # Plan 50 IP13 (DP-6272). The menus read the disk from a cache
            # filled off the GUI thread; these are the events after which
            # what it holds may no longer be true.
            app.events.subscribe(event, self._menuDiskEvent)
            for event in (
                Event.TRANSACTION_APPLIED, Event.ARTIFACT_GEOMETRY_CHANGED,
                Event.ARTIFACT_MESH_CHANGED, Event.ARTIFACT_RESTORED,
                Event.UNDONE, Event.REDONE, Event.OPERATION_SUCCEEDED,
                Event.OPERATION_FAILED, Event.OPERATION_RECOVERED,
                Event.JOB_FINISHED, Event.JOB_FAILED, Event.JOB_CANCELLED,
                Event.ARTIFACT_STALE, Event.WORKFLOW_MODE_CHANGED,
                Event.ARTIFACT_QUALITY_CHANGED,
            )
        ] + [
            # A re-probe is what changes a capability answer; the rest of the
            # menu events only change what the answer is being used for.
            app.events.subscribe(
                Event.CAPABILITIES_CHANGED, self._capabilitiesReprobed),
        ] + [
            # WP3.1. A verdict for a mesh the settings have moved on from must
            # not keep reading as current.
            app.events.subscribe(
                Event.MESH_VERDICT_STALE, self._meshVerdictSuperseded),
        ] + [
            # DP-2730. An import over the local API writes the store only;
            # the Geometry page adds its rows so the tree, the viewport and
            # the Preparation lock see it.
            app.events.subscribe(
                Event.ARTIFACT_GEOMETRY_CHANGED, self._geometryFromApi),
            app.events.subscribe(
                Event.ARTIFACT_QUALITY_CHANGED, self._restoreLanded),
        ] + [
            # R143. MEASURED: the snappy Quality row ran checkMesh -allTopology
            # -allGeometry -writeSets on the 67,662-cell mesh, wrote every
            # metric plus `failed_checks: 1` and the concave-cell finding to
            # foammesh/quality/latest.json, and set the outline row to
            # warning -- and the Mesh quality tab underneath still read "This
            # mesh has not been checked", the strip "Quality limits: not
            # checked". Both surfaces read that exact file, through
            # `quality.report`; nothing ever asked them to read it again.
            # ARTIFACT_QUALITY_CHANGED is what every writer of that report
            # publishes -- mesh.check, the pipeline's own final check, the
            # SU2 readiness pass -- and it was subscribed to the menu refresh
            # alone, which repaints menu enablement and touches no verdict.
            # The mesh-changed events that do refresh the verdict all fire
            # *before* the check runs, so the surfaces were showing the
            # pre-check answer and inviting a two-minute re-run of the check
            # that had just finished.
            app.events.subscribe(
                Event.ARTIFACT_QUALITY_CHANGED,
                lambda **_payload: self.refreshMeshVerdictSoon()),
        ] + [
            # Plan 37 UF10. A section worker cutting a mesh that is being
            # remeshed or unlocked is stopped and its answer taken down.
            app.events.subscribe(
                Event.ARTIFACT_MESH_CHANGED, self._sectionRemeshEvent),
            app.events.subscribe(
                Event.ARTIFACT_QUALITY_CHANGED, self._sectionUnlockEvent),
        ] + [
            # DP-7637. A mesh made by any route outdates the last refusal.
            app.events.subscribe(
                Event.ARTIFACT_MESH_CHANGED,
                self._meshOutdatesTheRefusal),
        ] + [
            # DP-2853. Output of a job a local API command started goes to
            # the Console, as the window's own runs put theirs there.
            app.events.subscribe(Event.JOB_OUTPUT, self._apiJobOutput),
        ] + [
            watch_builds(self._builtModelChanged.emit),              # DP-8105
        ]
        # DP-2851. A command this window did not send (a local API run) is
        # shown when it ends, the way the window shows its own.
        try:
            self._projectEventUnsubscribes.append(
                app.facadeClient.session().observe_commands(
                    self._commandEnded))
            # DP-6454. A meshing run shows on the run strip and the status
            # bar whoever started it; a run a page started is the page's.
            session = app.facadeClient.session()
            # DP-8564. So does an import of a connected program.
            self._projectEventUnsubscribes.append(
                session.observe_command_lifecycle(
                    self._programImportBegan, self._programImportEnded))
            self._projectEventUnsubscribes.append(
                session.observe_command_lifecycle(              # DP-9000
                    self._putBackBegan, self._putBackEnded))
            # DP-7515. What the pages hold is stored before anything starts.
            session.store_typed_values = typed = \
                self._stepManager.storeTypedValues
            self._projectEventUnsubscribes.append(functools.partial(
                _give_back, session, 'store_typed_values', typed))
            # DP-8561. And a run takes the cores the header shows.
            session.record_run_resources = cores = \
                self._stepManager._recordRunResources
            self._projectEventUnsubscribes.append(functools.partial(
                _give_back, session, 'record_run_resources', cores))
            # DP-9559. A shape is drawn for a program as Preview draws it.
            from foammesh.view.geometry.shape_preview import ShapePreview
            session.draw_shape = drawing = ShapePreview(
                self._ui.renderingView)
            self._projectEventUnsubscribes.append(
                lambda s=session, d=drawing: (
                    d(None), _give_back(s, 'draw_shape', d)))
            # DP-8377. And what they hold follows a renamed surface.
            session.surfaces_renamed = follow = \
                self._stepManager.followNewNames
            self._projectEventUnsubscribes.append(functools.partial(
                _give_back, session, 'surfaces_renamed', follow))
            from .run_follower import install_run_follower
            self._projectEventUnsubscribes.append(install_run_follower(
                app.facadeClient.session(), lambda: self))
            if getattr(self, '_hostState', None) is not None:
                self._projectEventUnsubscribes.append(
                    self._hostState.follow(app.facadeClient.session()))
        except Exception:       # noqa: BLE001 - no session, no commands
            logger.debug('no session to observe commands of')

        self._updateWindowTitle()

        self._geometryManager = GeometryManager()
        self._meshManager = MeshManager()
        self._meshManager.cellCountChanged.connect(self._cellCountChanged)
        self._meshManager.volumeColourDropped.connect(
            self._volumeColourDropped)
        # DP-6558. A Surfaces tick measured off the GUI thread was painted.
        self._meshManager.deviationSurfaceMeasured.connect(
            lambda _name: self._refreshDeviationReadout())
        # Plan 42 SG1. The mesh on screen is the context's provenance source.
        wire_mesh_provenance(app, self._meshManager)
        # DP-485. A job that rewrites the mesh waits for the viewport to
        # finish reading it.
        try:
            self._projectEventUnsubscribes.append(
                app.facadeClient.session().jobs.add_read_barrier(
                    self._meshManager.readsFinished))
            # DP-7381. So does the read ahead for the Export page.
            self._projectEventUnsubscribes.append(
                app.facadeClient.session().jobs.add_read_barrier(
                    functools.partial(asyncio.to_thread, stop_reading,
                                      app.facadeClient.case_root)))
        except Exception:       # noqa: BLE001 - no session, no writers
            logger.debug('no job manager to hold for mesh reads')
        # DP-7967. A window deleted with the case still open leaves it too.
        ties_of(self).hold_case(
            *self._projectEventUnsubscribes,
            functools.partial(_drop_log, self._handler),
            getattr(self._meshManager, 'abandonLoads', lambda: None))
        # DP-96. What is on screen and how big it is, said where the user
        # is already looking rather than in a panel they have to open.
        self._meshManager.meshSummaryChanged.connect(
            self._viewportOverlay.setMesh)
        # DP-8380. The caption and the worst cells are of the mesh shown.
        self._meshManager.meshSummaryChanged.connect(self._qualityViews.refresh)
        self._meshManager.meshSummaryChanged.connect(self._meshOnScreenChanged)
        self._meshOnScreenChanged('')
        # Plan 35 CR3. A decimated, surface-only or unbuilt preview says so,
        # with Try again / Build anyway / Load full volume under it.
        self._meshManager.previewNoticeChanged.connect(
            self._viewportOverlay.setPreviewNotice)

        self._geometryManager.load()
        self._stepManager.load()
        # DP-7380. The mesh is drawn before the pages nobody has opened yet
        # are built, which holds this thread for seconds.
        self._stepManager.holdPageWarmUp(self._meshNeedsTheWindow)
        drawn = self._trackMeshDraw(self.drawStoredResult())
        self._stepManager.showKeptMeshOnOpen(drawn)
        # An opened case may already carry a checkMesh report. Reading it here
        # is what makes the quality surfaces reflect the mesh a user just
        # loaded rather than only one this session generated.
        self.refreshMeshVerdictSoon()
        self.refreshNamedViews()
        self._updateMenuStates()
        self._offerRecovery()

    def _installWslHealthBar(self):
        health = getattr(app, 'wslHealth', None)
        central = self.centralWidget()
        layout = central.layout() if central is not None else None
        if health is None or layout is None:
            return None
        try:
            bar = WslHealthBar(health, app.events,
                               on_diagnostics=self.showRuntimeDiagnostics,
                               parent=layout.parentWidget())
        except Exception:       # noqa: BLE001 - a missing banner must not stop the window
            logger.exception('could not build the WSL health banner')
            return None
        layout.insertWidget(0, bar)
        ties_of(self).hold(bar.leave)
        return bar

    def showRuntimeDiagnostics(self):
        """The runtime diagnostics window: profile, WSL health, shutdown."""
        return show_runtime_diagnostics(
            self, app.facadeClient, getattr(app, 'wslHealth', None))

    def _offerRecovery(self):
        """Plan 35 CR9. Unsaved changes a dead session left, and whether
        this one's are being protected, as bars over the window."""
        previous = getattr(self, '_autosaveBars', None)
        if previous is not None:
            previous.dispose()
        opened = getattr(app.project, 'autosave', None)
        autosave = opened() if callable(opened) else None
        saidYes = self.__dict__.pop('_typedComesBack', None) == str(
            getattr(app.project, 'path', ''))
        try:
            self._autosaveBars = offer_recovery(
                self, autosave, ask_typed=not saidYes,
                on_restored=self._unsavedChangesRestored,
                on_save=self._ui.actionSave.trigger,
                on_save_as=self._ui.actionSaveAs.trigger)
        except Exception:       # noqa: BLE001 - never block opening a case
            logger.exception('could not offer the unsaved changes')
            self._autosaveBars = None
        if autosave is None or not isinstance(self, QWidget):
            return
        # DP-7949. What is typed is written down from here on; what was
        # typed when FoamMesh stopped comes back after Yes or Restore.
        MainWindow._stopKeepingTyped(self)
        self._typedKeeper = typed_drafts.TypedKeeper(
            self, lambda: getattr(app.project, 'autosave', lambda: None)())
        if saidYes and getattr(self._autosaveBars, 'offer', None) is None:
            self._typedOwed = True
            self._scheduleProjectReload()
        if autosave.typed.unreadable:
            spawn(MainWindow._sayTypedLost(self, []),
                  what='Saying what was typed is lost')

    def _stopKeepingTyped(self) -> None:
        keeper = self.__dict__.pop('_typedKeeper', None)
        if keeper is not None:
            keeper.stop()

    def _putTypedBack(self) -> None:
        """DP-7949. The values typed when FoamMesh stopped, on their pages
        again and as little stored as before."""
        if not self.__dict__.pop('_typedOwed', False):
            return
        autosave = app.project.autosave() if app.project is not None else None
        typed = left_work.typed_offer(autosave)
        if not typed:
            return
        titles, missing = typed_drafts.put_back(self, typed)
        self._typedKeeper.keep()
        autosave.typed.settle()
        if titles:
            MainWindow._appendConsole(self, self.tr(
                'What was typed before FoamMesh stopped is back, not stored '
                'yet: {0}.').format(', '.join(titles)))
        if missing:
            spawn(MainWindow._sayTypedLost(self, missing),
                  what='Saying what was typed is lost')

    async def _sayTypedLost(self, lines) -> None:
        """Name the typed values a crash took; none: they are not known."""
        if lines:
            text = self.tr('This was typed before FoamMesh stopped and could '
                           'not be brought back:') + '\n\n' + '\n'.join(lines)
        else:
            text = self.tr('What was typed and not stored before FoamMesh '
                           'stopped could not be read.')
        MainWindow._appendConsole(self, text)
        await AsyncMessageBox().warning(
            self, self.tr('Typed values lost'), text)

    def _unsavedChangesRestored(self, _count, _filesRestored):
        self._typedOwed = True
        # The restore replaced the stored values (and any geometry) under the
        # user: repaint the forms and reload the geometry from the store.
        self._scheduleProjectReload()

    def _shouldDrawMeshOnOpen(self) -> bool:
        """Does this case have a mesh the viewport should be showing?

        R210. This asked `workflow is MESH_EXTERNAL` -- true only for a mesh
        somebody else produced -- so a case this application meshed itself
        reopened showing the STL it started from, with the mesh sitting in
        `constant/polyMesh` untouched.

        MEASURED on tee_gmsh_r2, booted through the real window: zero actors,
        zero cells, over a polyMesh holding 39,921 cells, four patches and
        three cell zones. `meshManager.load(0)` on that same window returned
        eight actors and the whole count. The load path was never broken.
        Nothing called it.

        An externally sourced mesh still answers yes on its own account: its
        polyMesh may be somewhere `_hasMeshOnDisk` does not look, and that mesh
        is the entire content of the case.
        """
        if app.workflowResolution.workflow is WorkflowMode.MESH_EXTERNAL:
            return True
        return self._hasMeshOnDisk()

    def _projectClosed(self):
        # DP-7604. The notices about the case go with it. DP-8312: only when
        # a case closes, not at every _clear: what was said since the close
        # ("the work is kept in its working folder") is for the person.
        closeNotices(self)
        drop_outcome(self.statusBar())                          # DP-8352
        # DP-9193. An ended job's window stayed over the next project.
        closeProgressWindowsOf(self, ended_only=True)
        from foammesh.view.gmsh_tools import mount
        mount.project_closed(self)
        from foammesh.view.main_window import window_api
        window_api.project_closed(self)
        MainWindow._stopKeepingTyped(self)
        self.__dict__.pop('_typedOwed', None)
        bars = getattr(self, '_autosaveBars', None)
        if bars is not None:
            bars.dispose()
            self._autosaveBars = None
        if hasattr(self, '_projectEventUnsubscribes'):
            for unsubscribe in self._projectEventUnsubscribes:
                unsubscribe()
            del self._projectEventUnsubscribes
        MainWindow._stopPackWatch(self)
        MainWindow._forgetFileMesh(self)
        MainWindow._forgetProjectRefresh(self)
        if hasattr(self, '_handler'):
            _drop_log(self._handler)
            del self._handler
        ties_of(self).case_closed()
        self._updateMenuStates()

    def _clear(self):
        self.setWindowTitle(f'{meshAppProperties.fullName}')
        self.setToolTip('')
        self._stepManager.unload()
        if isinstance(self, QWidget):
            from foammesh.view.case_change import forget_case
            forget_case(self)                   # DP-7933
        # Plan 35 CR3. The closing case's actors are released here, on the
        # GUI thread and against the viewport's own context, rather than
        # left for the cyclic collector to destroy on whatever thread trips
        # it once the managers below are dropped.
        # DP-2717. MEASURED on the two-engine walk: 1.85 s on the GUI thread
        # here, because every actor the disposal removed announced
        # `partsChanged` and each announcement rebuilt the whole overlay
        # part list from the parts still left -- quadratic in the parts. The
        # rebuilds are held while the case's actors go and made once after.
        self._overlayRebuildHeld = True
        self._overlayRebuildPending = False
        MainWindow._dropCaseDeviation(self)
        MainWindow._forgetViewMode(self)
        MainWindow.closeSectionPanel(self)      # DP-9192
        # DP-7869. Nor is the list under the bell: its Go to would open a
        # step of the next case.
        bar = getattr(getattr(self, '_ui', None), 'statusbar', None)
        log = getattr(bar, 'log', None)
        if log is not None:
            log.clear()
        # DP-7218. The closing case's last refusal is not the next case's.
        # DP-7869. Nor is its verdict: a case opened next whose mesh was never
        # checked went on showing it, on the strip and in the Mesh quality tab.
        if getattr(self, '_verdictStrip', None) is not None:
            MainWindow.clearMeshVerdict(self)
        # DP-7869. The History list in it would undo steps of the next case.
        details = getattr(self, '_runDetailsView', None)
        if details is not None:
            details.hide()
        self._stepManager.dropKeptFailure()
        # DP-6556. The last snapshot was the closing case's.
        renderer = getattr(self, '_presentationRenderer', None)
        forget = getattr(renderer, 'forgetCase', None)
        if callable(forget):
            forget()
        try:
            for manager in (getattr(self, '_geometryManager', None),
                            getattr(self, '_meshManager', None)):
                dispose = getattr(manager, 'dispose', None)
                if callable(dispose):
                    dispose()
            # Plan 45 P11. The feature lines belong to the closing mesh.
            MainWindow._dropFeatureActors(self)
            # The actors go first: the toolbar readout is derived from what
            # the view is holding, so clearing it before the view leaves the
            # closing case's model extent on screen (R49).
            self._displayControl.clear()
        finally:
            self._overlayRebuildHeld = False
        if self._overlayRebuildPending:
            self._overlayRebuildPending = False
            self.rebuildOverlayParts()
        self._renderingTool.clear()
        self._consoleView.clear()
        self._viewportOverlay.setParts([])
        self._overlayPartsShown = None
        # The run line named a mesh from the case that is closing.
        self._historicalResult = self._lineUnderStep = None
        self._viewportOverlay.setResult('')
        self._viewportOverlay.setMesh('')
        self._renderingTool.showViewMode('')    # DP-8745. Nothing is shown.
        # GEO-05. So did the run strip, and nothing here ever cleared it, so
        # the previous case's run id, verdict and cell count were still on
        # screen over a case that held no mesh at all. The offer and the
        # allocation go with it: both name workers and a mesh belonging to
        # the case that is closing.
        strip = getattr(self, '_runStatusStrip', None)
        if strip is not None:
            strip.clear()
        self._offeredResult = None
        self._lastRunAllocation = None
        # The sets belong to the case that is closing; carrying them into the
        # next one would enable a button that acts on cells that are gone.
        self._lastFailedCellSets = {}
        self._failedCellSetIndex = -1
        self._geometryManager = None
        self._meshManager = None
        # What the closing case left behind is reaped now, on this thread.
        gc_policy.collect_full('project close')

        # DP-7897. What these tabs show is of the closing case: its figures,
        # its folder, its pictures (Delete there would reach the next case).
        if hasattr(self, '_outputTabs'):
            for key in ('mesh_info', 'mesh_check', 'captures',
                        'effective_setup', 'effective_engine_plan'):
                self._outputTabs.close_dynamic(key)
        self._cellCountChanged(0)
        self._updateMenuStates()

    def _dropCaseDeviation(self) -> None:
        """The deviation goes with the case that is closing.

        DP-6551: a measurement still running is cancelled (its answer would
        be painted on the next case). DP-6552: the panel, the legend and the
        lit Deviation button are taken down now, not when the next case's
        parts arrive. DP-6557: a tolerance typed for this case is not the
        band of the next one.
        """
        self._cancelLiveDeviation()
        manager = getattr(self, '_meshManager', None)
        drop = getattr(manager, 'cancelDeviationSurfaces', None)
        if callable(drop):
            drop()
        self._hideDeviationReadout()
        self._fidelityPainted = False
        self._deviationToleranceMm = None
        tool = getattr(self, '_renderingTool', None)
        if tool is not None:
            tool.setInspectionActive('fidelity', False)
        self._syncViewModeBox()

    def _cellCountChanged(self, visible: int, total: int = 0):
        """The cell readout, and *which mesh* it counts.

        F-44. The number changed the moment a section plane was dragged, with
        nothing to say whether the mesh had been cut or was simply that size.

        CP-09 item 6 finishes the sentence. "12,004 / 39,921 shown" is honest
        about the fraction and silent about what follows from it: while a
        section is cut, every statistic on screen -- the quality range, the
        worst-cell colouring, a measured distance -- is a statistic about the section.
        The readout is labelled, so a slice-only number is never read as a
        whole-mesh one.
        """
        # Plan 45 V5. Say what took the cells away: a section, or the quality
        # filter that shows only the worst cells (no section is cut then).
        causeOf = getattr(getattr(self, '_meshManager', None),
                          'cellCountCause', None)
        cause = (causeOf() if callable(causeOf) else '') or 'section'
        text, tip = cell_count_text(visible, total, cause)
        # Plan 42 SG1. A new mesh on screen is a new provenance.
        refresh_mesh_provenance(app)
        self._ui.cellCount.setText(text)
        self._ui.cellCount.setToolTip(tip)
        # DP-811. The whole-mesh count is on the overlay card; the toolbar
        # keeps the readout only while a section makes the two numbers differ.
        readout = getattr(self._ui, 'widget_17', None) or self._ui.cellCount
        sectioned = 0 < visible < total
        isHidden = getattr(readout, 'isHidden', None)
        if callable(isHidden) and isHidden() == sectioned:
            readout.setVisible(sectioned)
