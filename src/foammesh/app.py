#!/usr/bin/env python
# -*- coding: utf-8 -*-

import asyncio
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from PySide6.QtCore import QObject, QLocale, Signal
from PySide6.QtWidgets import QApplication

from foammesh.db.project import Project
from foammesh.settings.app_settings import appSettings
from foammesh.settings.project_manager import ProjectManager
from foammesh.openfoam.file_system import FileSystem
from foammesh.core.case import mesh_guard
from foammesh.core.case import (
    ArtifactState,
    adopt_unrecorded_workflow_mesh,
    CaseKind,
    MeshOrigin,
    WorkflowMode,
    WorkflowResolution,
    classify_case,
    fingerprint_poly_mesh,
    load_case_metadata,
    resolve_workflow,
)
from foammesh.core import display_unit
from foammesh.core.geometry import surface_work
from foammesh.core.jobs import JobManager, pipeline_cancel
from foammesh.core.project import Event, EventBus
from foammesh.core.facade import CaseSession, FoamMeshFacade
from foammesh.view.facade_client import DesktopFacadeClient
from foammesh.core.shell import CapabilityRegistry
from foammesh.core.selection import SelectionService
from foammesh.support import gc_policy
from resources import resource
from foammesh.support.tasks import spawn

if TYPE_CHECKING:
    from foammesh.settings.app_settings import AppSettings


async def _on_own_thread(function, *args):
    """Run ``function(*args)`` on a thread of its own and await its answer.

    DP-6480. ``asyncio.to_thread`` queues on the loop's shared pool (ten
    workers), which start-up fills with WSL and disk probes; a case open
    must not wait in that queue. An answer that arrives after the awaiting
    task was cancelled is closed, if it can be.
    """
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def settle(result, error):
        if future.cancelled():
            close = getattr(result, 'close', None)
            if callable(close):
                close()
        elif error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def run():
        try:
            result, error = function(*args), None
        except BaseException as caught:              # noqa: BLE001
            result, error = None, caught
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass                                     # the loop is gone

    threading.Thread(target=run, name='foammesh-case-open', daemon=True).start()
    return await future


class App(QObject):
    renderingToggled = Signal(bool)
    _eventFromAnyThread = Signal(str, object)

    def __init__(self):
        super().__init__()

        self._settings = None
        self._project: Optional[Project] = None
        self._fileSystem = None
        self._workflowResolution = WorkflowResolution(
            WorkflowMode.NONE, MeshOrigin.NONE, ArtifactState.ABSENT, 'no case is open')

        self._window = None
        self._events = EventBus()
        self._eventFromAnyThread.connect(self._publishEvent)
        self._projectManager = ProjectManager(self._events)

        self._qApplication: Optional[QApplication] = None
        self._themeManager = None
        # Plan 35 CR6. Disabled until `startWslHealth`, which main() calls
        # once the window is up; until then no job probes the runtime.
        from foammesh.core.jobs.wsl_health import WslHealth
        self._wslHealth = WslHealth()
        self._wslHealth.subscribe(self._publishWslHealth)
        self._wslHealth.on_recovered(self._afterWslRecovered)
        self._jobManager = JobManager(self._events, health=self._wslHealth.for_argv)
        self._selectionService = SelectionService()
        self._capabilities = CapabilityRegistry()
        self._facade = FoamMeshFacade(capabilities=self._capabilities)
        # Plan 56. A change through the API reaches the same three steps as
        # one made in Preferences.
        self._facade.application.solver_environment_host = (
            self.solverEnvironmentChanged)
        self._caseSession = None
        #: DP-2745. The window's renderer for presentation ops (set by the
        #: main window); None in a process with no window.
        self._presentationRenderer = None
        self._facadeClient = DesktopFacadeClient(self._facade, lambda: self._caseSession)
        self._facadeClient.on_action = self._wslHealth.note_user_action

    @property
    def settings(self) -> 'AppSettings':
        assert self._settings is not None
        return self._settings

    @property
    def window(self):
        return self._window

    @property
    def project(self):
        return self._project

    @property
    def fileSystem(self):
        return self._fileSystem

    @property
    def workflowResolution(self):
        return self._workflowResolution

    @property
    def db(self):
        """Detached facade-backed compatibility view of case configuration.

        UI code may read this snapshot, but mutations have no effect until a
        working copy is explicitly committed through ``facadeClient``.
        """
        return self._facadeClient.checkout() if self._caseSession else None

    @property
    def state(self):
        """Project-state engine: the single write path for all edits.
        Views, API and CLI commit through ``app.state.commit(...)`` so every
        change is a recorded, undoable transaction.
        """
        return self._project.state() if self._project else None

    @property
    def consoleView(self):
        return self._window.consoleView

    @window.setter
    def window(self, window):
        self._window = window

    @property
    def qApplication(self):
        return self._qApplication

    @qApplication.setter
    def qApplication(self, application):
        self._qApplication = application
        from foammesh.view.theming import ThemeManager
        from foammesh.view.theming.host_theme_watch import host_theme, host_theme_file
        # DP-6971. Started from Erevnaa_AI, its theme is shown for this run
        # (never saved) and its theme file followed; otherwise nothing changes.
        host = host_theme()
        self._themeManager = ThemeManager(
            application, configured_mode=self._settings.getTheme(), persist=self._settings.setTheme,
            host=host)
        self._themeManager.apply()
        if host is not None:
            self._themeManager.follow_host_file(host_theme_file())

    @property
    def themeManager(self):
        return self._themeManager

    @property
    def jobManager(self):
        return self._jobManager

    @property
    def capabilities(self):
        return self._capabilities

    @property
    def selectionService(self):
        return self._selectionService

    @property
    def facade(self):
        """Shared case facade attached to the live desktop case session."""
        return self._facade

    @property
    def facadeClient(self):
        """The GUI's single write path (AF4): submits human GUI commands to the
        shared facade instead of touching ``app.state``/``app.db`` directly."""
        return self._facadeClient

    @property
    def caseSession(self):
        return self._caseSession

    def setPresentationRenderer(self, renderer) -> None:
        """DP-2745. The window that shows the case takes presentation ops.

        Without this the local API's presentation operations had no window
        to reach: every one answered ``presentation_unavailable`` while the
        window was open. The open case, and every case opened later, gets a
        presentation state driven through ``renderer``.
        """
        self._presentationRenderer = renderer
        if self._caseSession is not None:
            self._attachPresentation(self._caseSession)

    def _attachPresentation(self, session) -> None:
        if self._presentationRenderer is None:
            # The window is gone: nothing draws the ops, so none is taken.
            session.attach_presentation(None)
            return
        from foammesh.core.facade.presentation import PresentationState
        session.attach_presentation(PresentationState(),
                                    renderer=self._presentationRenderer)

    @property
    def events(self):
        return self._events

    def publishFromAnyThread(self, event: str, **payload) -> None:
        """Publish *event* on the thread of the window, whose subscribers draw
        it: at once when this is that thread, in its turn otherwise."""
        self._eventFromAnyThread.emit(event, payload)

    def _publishEvent(self, event: str, payload: dict) -> None:
        self._events.publish(event, **payload)

    def setupApplication(self, properties):
        appSettings.load(properties.name)
        self._settings = appSettings
        self.applyOpenFoamRuntime()

    def applyOpenFoamRuntime(self):
        """Point the capability probes at the stored OpenFOAM 13 runtime.

        Called at start-up, and again by Settings > Preferences when the
        runtime changes (DP-759), so a new distribution or bashrc is probed
        without a restart.
        """
        from foammesh.core import solver_environment
        try:
            profile_id = self._settings.getOpenFoamRuntime()['profile_id']
        except (AssertionError, TypeError, KeyError):
            # Lightweight embedders may supply a load stub; retain the exact
            # production defaults without falling back to host OpenFOAM.
            profile_id = ''
        # Plan 56: what was stored, under what this session was started with.
        in_use = solver_environment.resolve(settings=self._settings)
        self._capabilities.configure_profiles(
            (solver_environment.openfoam_profile(in_use, profile_id),))
        # Gmsh runs in the same place, so it follows the same setting.
        from foammesh.core.gmsh.launch_profiles import use_runtime
        use_runtime(in_use.distribution, in_use.user, in_use.gmsh_python,
                    in_use.kind)
        # CR6: the health banner watches the distribution the runtime is in.
        self._wslHealth.configure(in_use.distribution or None)
        forget = getattr(getattr(getattr(self, '_facade', None), 'domain', None),
                         'forget_runtime_probes', None)
        if forget is not None:
            forget()

    # -- plan 35 CR6: WSL health ------------------------------------------ #

    @property
    def wslHealth(self):
        return self._wslHealth

    def startWslHealth(self):
        """Probe the runtime now and every minute while idle (needs the loop)."""
        return self._wslHealth.start()

    def _publishWslHealth(self, snapshot):
        self._events.publish(Event.WSL_HEALTH_CHANGED, **snapshot)

    async def _afterWslRecovered(self, _monitor):
        """The runtime is back: forget what was probed and ask again."""
        await App.reprobeRuntime(self)

    async def reprobeRuntime(self):
        """Forget what was probed and ask again, off-thread.

        Clearing the caches is cheap and stays here, where the capability
        listeners (Qt) may run; the re-probe itself -- a WSL round trip -- goes
        to a worker thread.
        """
        import asyncio
        import logging
        self._capabilities.refresh()
        forget = getattr(getattr(self._facade, 'domain', None), 'forget_runtime_probes', None)
        if forget is not None:
            forget()
        try:
            # DP-6456: a WSL round trip, so on the WSL executor (DP-6403).
            from foammesh.support import wsl_executor
            await wsl_executor.run_wsl(self._capabilities.utility, 'mpirun')
        except Exception:  # noqa: BLE001 - the next question asks again
            logging.getLogger(__name__).warning(
                'capability re-probe after WSL recovery failed', exc_info=True)

    def solverEnvironmentChanged(self, search: bool = False):
        """Plan 56. Use the new solver environment now, and return the work
        that asks it again: the probes, then the menus, which follow the
        capability registry.

        The switch is done before this returns, so a run started straight
        after ``solver_environment.set`` answers is on the new machine.
        """
        self.applyOpenFoamRuntime()
        return self._askNewEnvironment(search)

    async def _askNewEnvironment(self, search: bool):
        if search:
            await self.detectOpenFoamRuntime()
        await self.reprobeRuntime()

    def findOpenFoamRuntime(self):
        """Look through WSL for OpenFOAM 13 and Gmsh; blocking, so off the GUI thread.

        The stored distribution and user are tried first, then every other
        distribution as ``foamuser`` and then as its default user.
        """
        from foammesh.core import solver_environment
        from foammesh.core.openfoam_runtime.detect import detect
        if solver_environment.managed_by():
            # Plan 56: the host said which machine; nothing is searched.
            return None
        runtime = self._settings.getOpenFoamRuntime()
        return detect(runtime['wsl_distro'], runtime['wsl_user'])

    def useOpenFoamRuntime(self, found):
        """Store a detected runtime and probe it straight away."""
        runtime = self._settings.getOpenFoamRuntime()
        self._settings.updateOpenFoamRuntime(
            profile_id=runtime['profile_id'], wsl_distro=found.distribution,
            wsl_user=found.user, bashrc=found.bashrc,
            stage_timeout=int(runtime['stage_timeout']))
        self.applyOpenFoamRuntime()

    async def detectOpenFoamRuntime(self):
        """On a first start, find the WSL runtime instead of assuming its name.

        Runs once: as soon as a runtime is stored -- found here or entered in
        Preferences -- it is used as it is. When nothing is found nothing is
        stored, so a runtime installed later is found on the next start.
        """
        import asyncio
        from foammesh.core import solver_environment
        if self._settings is None or self._settings.hasOpenFoamRuntime() \
                or not solver_environment.may_search(self._settings):
            return None
        from foammesh.support import wsl_executor   # DP-6456 (DP-6403)
        found = await wsl_executor.run_wsl(self.findOpenFoamRuntime)
        if found is not None:
            self.useOpenFoamRuntime(found)
        return found

    def applyLanguage(self):
        """Keep the desktop UI on its source-language English strings.

        No translation catalogue is loaded: strings stay wrapped in tr() so a
        catalogue can be added later, but there is no loader (Plan 40 Q6).
        """
        QLocale.setDefault(QLocale('en'))

    def createProject(self, path):
        assert(self._project is None)
        # Plan 45 start-up: the start-up heap is frozen before any project
        # object exists, even when its freeze was waiting for the first paint.
        gc_policy.freeze_pending()
        resolved = Path(path).resolve()
        self._events.publish(Event.PROJECT_OPENING, case_id=str(resolved), path=str(resolved))
        try:
            self._project = self._projectManager.createProject(path)
            self._settings.updateRecents(self._project.path, True)
            self._fileSystem = FileSystem(self._project.path)
            self._fileSystem.createCase(resource.file('openfoam/case'))
            self._attachFacadeSession()
            display_unit.adopt_from_case(self._project.path)
            self._events.publish(Event.PROJECT_OPENED, case_id=str(resolved), path=str(resolved))
            return self._project
        except Exception as error:
            self._events.publish(Event.PROJECT_ERROR, case_id=str(resolved), error=str(error))
            self.closeProject()
            raise

    def createInPlaceCase(self, path, route=None):
        """Create a new native OpenFOAM case with FoamMesh state in its sidecar.

        Plan 54 R1. *route* (``core.case.route.Route``) is the mesher and the
        target the case is written with; the window's doors always give one.
        """
        assert self._project is None

        self._events.publish(Event.PROJECT_OPENING, case_id=str(Path(path).resolve()), path=str(Path(path).resolve()))
        try:
            return self._adoptInPlaceCase(
                *self._buildInPlaceCase(path, route))
        except Exception as error:
            self._events.publish(Event.PROJECT_ERROR, case_id=str(Path(path).resolve()), error=str(error))
            self.closeProject()
            raise

    async def createInPlaceCaseAsync(self, path, route=None):
        """:meth:`createInPlaceCase` with its disk work off the GUI thread.

        DP-2714. MEASURED (2026-10-20, dev build, loaded D: drive): creating a
        case held the GUI thread 8.55 s -- the sidecar, configuration, case
        metadata and case lock 3.07 s, the native skeleton 0.47 s and the
        event journal's SQLite set-up 3.84 s of the facade attach -- and the
        window froze for all of it. That work touches only files, so it runs
        in a worker thread; the GUI thread keeps what it owns: the events, the
        workflow resolution, the facade attach and the recents.
        """
        import asyncio

        assert self._project is None
        resolved = Path(path).resolve()
        self._events.publish(Event.PROJECT_OPENING, case_id=str(resolved), path=str(resolved))
        try:
            built = await asyncio.to_thread(
                self._buildInPlaceCase, path, route)
            return self._adoptInPlaceCase(*built)
        except Exception as error:
            self._events.publish(Event.PROJECT_ERROR, case_id=str(resolved), error=str(error))
            self.closeProject()
            raise

    def _buildInPlaceCase(self, path, route=None):
        """The disk half of creating a case: no events, no widgets (DP-2714).

        Safe on a worker thread. The project is handed back to the GUI
        thread before it is returned, so it lives where it is used.
        """
        from PySide6.QtCore import QCoreApplication, QThread

        project = (self._projectManager.createInPlaceCase(path, route=route)
                   if route is not None
                   else self._projectManager.createInPlaceCase(path))
        try:
            instance = QCoreApplication.instance()
            move = getattr(project, 'moveToThread', None)
            if (move is not None and instance is not None
                    and QThread.currentThread() is not instance.thread()):
                move(instance.thread())
            fileSystem = FileSystem(project.path, case_root=project.path)
            fileSystem.createNativeCase(resource.file('openfoam/case'))
            fileSystem.ensureFoamFile()
            journal = CaseSession.prepare_journal(project.storagePath)
        except Exception:
            project.close()
            raise
        return project, fileSystem, journal

    def _adoptInPlaceCase(self, project, fileSystem, journal=None):
        """The GUI half: make the built case the open one."""
        self._project = project
        # An untitled case has no home yet: the Get started box lists it
        # while it is there, and Recent would keep it when it is gone.
        from foammesh.core.case import is_scratch_case
        if not is_scratch_case(self._project.path):
            self._listRecent(new=True)
        self._fileSystem = fileSystem
        self._refreshWorkflowResolution()
        self._project.acceptExternalChanges()
        self._attachFacadeSession(journal=journal)
        # DP-8515. As every opened case: without it no project was known to
        # be open, and the Section panel chose a unit by the model's size.
        display_unit.adopt_from_case(self._project.path)
        self._events.publish(Event.PROJECT_OPENED, case_id=str(self._project.path), path=str(self._project.path))
        return self._project

    def _listRecent(self, new=False):
        """DP-8547. The open case in Open recent: a working folder cannot be
        opened from there, so its project file is listed instead."""
        from foammesh.core.case import project_files
        path = project_files.recent_path(self._project.path)
        if path is not None:
            self._settings.updateRecents(path, new)

    def createScratchCase(self, name='untitled', route=None):
        """A real case in a temporary directory, for work that has no home yet.

        The single backend for every door that opens without one: File > New
        Untitled, importing a model with nothing open, and the empty-case page.
        It is an ordinary in-place case -- sidecar, skeleton, lock, journal --
        that happens to sit under the scratch root, so the whole workflow runs
        against it and only :meth:`isScratchCase` distinguishes it.

        Deferring the directory is the point. Requiring one up front meant a
        user holding a CAD file could not get in at all: New refused their
        folder for not being empty, Open refused it for not being a case.
        """
        from foammesh.core.case import create_scratch_dir

        return self.createInPlaceCase(create_scratch_dir(name), route=route)

    def isScratchCase(self) -> bool:
        """Whether the open case still lives in the temporary directory."""
        if self._project is None:
            return False
        from foammesh.core.case import is_scratch_case
        from foammesh.core.case.scratch import scratch_root

        # DP-6468. Asked on every menu and title refresh, and the answer
        # resolves two folders on disk: on the GUI thread that was a 7 s
        # stall on a busy disk (measured live). The open case's folder does
        # not move while it is open, so the answer is kept for the folder.
        key = (str(self._project.path), str(scratch_root()))
        kept = getattr(self, '_scratchVerdict', None)
        if kept is None or kept[0] != key:
            kept = self._scratchVerdict = (
                key, is_scratch_case(self._project.path))
        return kept[1]

    def openProject(self, path):
        assert(self._project is None)
        # Plan 45 start-up: the start-up heap is frozen before any project
        # object exists, even when its freeze was waiting for the first paint.
        gc_policy.freeze_pending()
        resolved = Path(path).resolve()
        self._events.publish(Event.PROJECT_OPENING, case_id=str(resolved), path=str(resolved))
        try:
            self._project = self._projectManager.openProject(path)
            self._settings.updateRecents(self._project.path)
            self._fileSystem = FileSystem(self._project.path)
            self._attachFacadeSession()
            display_unit.adopt_from_case(self._project.path)
            self._events.publish(Event.PROJECT_OPENED, case_id=str(resolved), path=str(resolved))
            return self._project
        except Exception as error:
            self._events.publish(Event.PROJECT_ERROR, case_id=str(resolved), error=str(error))
            self.closeProject()
            raise

    def openCase(self, path):
        """Open a native in-place FoamMesh or OpenFOAM case."""
        path, classification = self._classifyForOpen(path)
        return self._adoptOpenedCase(path, classification)

    async def openCaseAsync(self, path):
        """:meth:`openCase` with the event journal set up off the GUI thread.

        DP-6480. MEASURED (2026-11-11, live, another program keeping the disk
        busy): opening a case held the window 20.2 s, and 2.5-2.7 s three
        more times, in the journal's SQLite set-up. The journal is plain
        SQLite with its own locks and a connection per call, so it is set up
        on a worker once the case is open and locked, before the project is
        handed to the window -- the window never sees a case without its
        journal. A journal that cannot be opened fails the open as before,
        at the same point.
        """
        import asyncio

        # The local API's case routes wait while this runs (see
        # FoamMeshFacade.hold_while_opening), as they waited behind the
        # event loop the synchronous open held.
        release = self._facade.hold_while_opening()
        try:
            # DP-7382. The first read of the mesh files (the virus scanner
            # looks at each as it is opened) and their hash held the window
            # for a second and more; the open below finds both done.
            await _on_own_thread(self._readMeshForOpen, Path(path))
            path, classification = self._classifyForOpen(path)
            if classification.kind not in self._OPENABLE:
                return self._adoptOpenedCase(path, classification)
            try:
                project = self._projectManager.openInPlaceCase(path)
            except Exception as error:
                self._events.publish(Event.PROJECT_ERROR, case_id=str(path), error=str(error))
                self.closeProject()
                raise
            journal = failure = None
            try:
                # A thread of its own, not the loop's shared pool: at start-up
                # that pool is busy with WSL and disk probes, and the open
                # must not queue behind them.
                journal = await _on_own_thread(
                    CaseSession.prepare_journal, project.storagePath)
            except asyncio.CancelledError:
                project.close()
                raise
            except Exception as error:  # noqa: BLE001 - raised below, where the attach is
                failure = error
            return self._adoptOpenedCase(path, classification, project=project,
                                         journal=journal, failure=failure)
        finally:
            release()

    _OPENABLE = frozenset({
        CaseKind.EMPTY, CaseKind.OPENFOAM_CASE,
        CaseKind.RAW_POLY_MESH_CASE, CaseKind.FOAMMESH_CASE})

    def _readMeshForOpen(self, path):
        """Read what the open asks of the case's mesh files and surfaces, so
        that asking again costs nothing: the fingerprint is kept until a file
        changes."""
        from foammesh.core.geometry.store import name_surfaces
        name_surfaces(path)                                 # DP-8217
        try:
            found = self._projectManager.classifyCase(path.resolve())
            if found.poly_mesh_path is not None:
                from foammesh.core.quality.of_this_mesh import read_ahead

                mesh_guard.read_aside(path, lambda: (
                    fingerprint_poly_mesh(found.poly_mesh_path),
                    read_ahead(path)))
        except Exception:  # noqa: BLE001 - the open itself says what is wrong
            pass

    def _classifyForOpen(self, path):
        assert self._project is None
        path = Path(path).resolve()
        self._events.publish(Event.PROJECT_OPENING, case_id=str(path), path=str(path))
        return path, self._projectManager.classifyCase(path)

    def _adoptOpenedCase(self, path, classification, *, project=None,
                         journal=None, failure=None):
        """Make the case the open one; ``project``/``journal`` as already
        opened off the GUI thread by :meth:`openCaseAsync` (DP-6480), and
        ``failure`` the journal's own, raised where it always was."""
        if classification.kind in self._OPENABLE:
            try:
                self._project = (project if project is not None
                                 else self._projectManager.openInPlaceCase(path))
                from foammesh.core.case import is_scratch_case, take_up
                if is_scratch_case(self._project.path):     # DP-7471
                    take_up(self._project.path)
                else:
                    self._listRecent()
                self._fileSystem = FileSystem(self._project.path, case_root=self._project.path)
                self._fileSystem.ensureFoamFile()
                self._refreshWorkflowResolution()
                self._project.acceptExternalChanges()
                if failure is not None:
                    raise failure
                self._attachFacadeSession(journal=journal)
                display_unit.adopt_from_case(self._project.path)
                self._events.publish(Event.PROJECT_OPENED, case_id=str(path), path=str(path))
                return self._project
            except Exception as error:
                self._events.publish(Event.PROJECT_ERROR, case_id=str(path), error=str(error))
                self.closeProject()
                raise

        details = '; '.join(classification.reasons) or classification.kind.value
        self._events.publish(Event.PROJECT_ERROR, case_id=str(path), error=details)
        raise ValueError(f'cannot open case: {details}')

    def _attachFacadeSession(self, journal=None):
        """Attach the facade to the exact ProjectState already open in desktop.

        The existing ``Project`` remains responsible for its established case
        lock during AF1. The facade receives the same state and JobManager, so
        a later loopback API cannot manufacture a shadow in-memory project.
        """
        assert self._project is not None
        if self._caseSession is not None:
            # DP-6981: a re-attach keeps the case's project file open.
            self._facade.detach(self._caseSession.case_id, save=False,
                                close_file=False)
        # DP-2714: a journal set up off the GUI thread is handed over.
        prepared = {} if journal is None else {'journal': journal}
        self._caseSession = CaseSession.from_state(
            self._project.path, self._project.state(), storage_path=self._project.storagePath,
            jobs=self._jobManager, **prepared)
        # DP-7517. The project tells FoamMesh's writes from everyone else's.
        self._caseSession.case_files = self._project
        self._attachPresentation(self._caseSession)
        self._facade.attach(self._caseSession)
        self._sweepRunRecords(self._project.path)

    def _sweepRunRecords(self, case_path):
        """Plan 35 CR5 step 6: resolve runs a previous session left open.

        Off the GUI thread; the executor's gate repeats this before any run,
        so this only gets the restore done before the user asks for one.
        """
        import asyncio
        import logging
        from foammesh.core.jobs.run_records import run_directory, sweep_case
        logger = logging.getLogger(__name__)
        session = self._caseSession
        if not run_directory(case_path).is_dir():
            return
        active = tuple(getattr(self._jobManager, 'active_job_ids', ()) or ())

        def report(verdict):
            if verdict.closed:
                logger.info('recovered %d interrupted run(s) in %s: %s',
                            len(verdict.closed), case_path, ', '.join(verdict.closed))
            if verdict.blocked:
                logger.warning('case %s: %s', case_path, verdict.message)
            if verdict.closed or verdict.blocked:
                self._events.publish(
                    Event.OPERATION_RECOVERED, operation='run.sweep', recovery_id=None,
                    job_id=None, runs=list(verdict.closed), gate=verdict.to_dict())

        async def sweep():
            try:
                report(await asyncio.to_thread(sweep_case, case_path, active_run_ids=active))
            except Exception:  # noqa: BLE001 - the executor's gate still guards runs
                logger.exception('run-record sweep failed for %s', case_path)
                return
            # DP-7807. What a Run to end had finished is kept, and Resume run
            # carries on from it.
            if session is self._caseSession and session is not None:
                self._facade.domain.settle_ended_pipeline(session)
        try:
            spawn(sweep(), what='Sweeping old run records')
        except RuntimeError:
            import threading

            def run():
                try:
                    verdict = sweep_case(case_path, active_run_ids=active)
                    if verdict.closed or verdict.blocked:
                        logger.info('run-record sweep for %s: %s', case_path, verdict.to_dict())
                except Exception:  # noqa: BLE001
                    logger.exception('run-record sweep failed for %s', case_path)
            threading.Thread(target=run, name='foammesh-run-sweep', daemon=True).start()

    def closeProject(self, *, closeFile: bool = True,
                     declined: bool = False):
        """Close the open case. Its project file (Plan 54 AA4) is closed
        last, after the autosave journal, so its working folder can go; the
        window passes ``closeFile=False`` and closes the file itself once
        its case log is shut too (DP-6981). *declined*: the person chose not
        to save (DP-8156)."""
        closing = self._project.path if self._project else None
        if closing is not None:
            mesh_guard.stop_reading(closing, 5)      # DP-7381
            surface_work.stop(closing, 5)            # DP-7973
            self._events.publish(Event.PROJECT_CLOSING, case_id=str(closing), path=str(closing))
        if self._caseSession is not None:
            self._facade.detach(self._caseSession.case_id, save=False,
                                close_file=False)
            self._caseSession = None
        if self._project:
            self._project.close(**({'declined': True} if declined else {}))
        self._project = None
        self._fileSystem = None
        display_unit.reset()
        self._workflowResolution = WorkflowResolution(
            WorkflowMode.NONE, MeshOrigin.NONE, ArtifactState.ABSENT, 'no case is open')
        if closing is not None:
            self._events.publish(Event.PROJECT_CLOSED, case_id=str(closing), path=str(closing))
        if closing is not None and closeFile:
            from foammesh.core.case import project_files
            try:
                project_files.close_file(closing, save=False, remove=True)
            except project_files.pf.ProjectFileError as error:
                # DP-7253: the mesh could not be packed. The working folder
                # is kept and offered for recovery.
                import logging
                logging.getLogger(__name__).warning('%s', error.message)

    def _refreshWorkflowResolution(self):
        if self._project is None or self._fileSystem is None:
            return
        previous_mode = self._workflowResolution.workflow
        classification = classify_case(self._project.path)
        fingerprint = (
            fingerprint_poly_mesh(classification.poly_mesh_path)
            if classification.poly_mesh_path is not None else None)
        metadata = load_case_metadata(self._project.path) if self._project.isInPlace else None
        if (metadata is not None and fingerprint is not None
                and metadata.workflow is WorkflowMode.NONE):
            # DP-2811: a mesh Run to end published before DP-2748 recorded
            # nothing; its run manifest is the proof it is the workflow's own.
            # DP-9475. A run may have recorded it since it was read above.
            metadata = (adopt_unrecorded_workflow_mesh(self._project.path)
                        or load_case_metadata(self._project.path))
        resolution = resolve_workflow(metadata, fingerprint)
        if (resolution.workflow is WorkflowMode.MESH_EXTERNAL
                and previous_mode is not WorkflowMode.MESH_EXTERNAL
                and metadata is not None
                and metadata.workflow is WorkflowMode.NONE
                and pipeline_cancel.current(self._project.path) is not None):
            # DP-9475. The mesh is the running run's own, which records it
            # when it ends; the window reads the case again then.
            return
        self._workflowResolution = resolution
        if self._workflowResolution.workflow is not previous_mode:
            self._events.publish(
                Event.WORKFLOW_MODE_CHANGED, case_id=str(self._project.path),
                previous=previous_mode.value, current=self._workflowResolution.workflow.value,
                reason=self._workflowResolution.reason)

    def refreshWorkflowResolution(self):
        self._refreshWorkflowResolution()

    async def followWorkflowResolution(self):
        """The same after the mesh was replaced by a command that is not the
        window's own: the new mesh is hashed off the loop first (DP-7830)."""
        project = self._project
        if project is None:
            return

        def read():
            mesh = classify_case(project.path).poly_mesh_path
            if mesh is not None:
                fingerprint_poly_mesh(mesh)     # kept for the read below
                from foammesh.core.quality.of_this_mesh import read_ahead
                read_ahead(project.path)

        while self._project is project:
            try:
                await asyncio.to_thread(
                    mesh_guard.read_aside, project.path, read)
            except mesh_guard.MeshReplaced:                 # DP-8162
                await mesh_guard.replaced(project.path)
                continue
            self._refreshWorkflowResolution()
            return


app = App()
