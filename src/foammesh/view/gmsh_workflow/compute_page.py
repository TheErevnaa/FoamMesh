"""Gmsh workflow page: gmsh.compute."""
from __future__ import annotations

import re
import threading
import weakref
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QLabel, QPushButton
from shiboken6 import isValid

from foammesh.core import display_unit
from foammesh.core.facade.plan48 import pa3_routes
from foammesh.core.engine.gmsh import ADDED_SHAPES, added_shape_names
from foammesh.core.gmsh.execution import elastic_order_refusal
from foammesh.support.late_answer import give
from foammesh.support.weak_slot import weak_slot

from .base import GmshTaskPage
from .session_tiers import SessionTiers



def _same_case(controller, case_path) -> bool:
    try:
        return Path(controller.case_path) == Path(case_path)
    except (TypeError, ValueError):
        return False


def _caseSession(client):
    """The case that is open, a new object each time one is opened."""
    try:
        return client.session()
    except Exception:                        # noqa: BLE001 - no case session
        return None


def _ofOpenCase(client, case_session, case_path):
    """The controller the open case holds, for the window and the local API.

    DP-7899. Change mesher opens the case again by itself: the model built in
    its Gmsh session (``sameGenerateController``) is still the case's, and
    from here it reads the settings of the case that is open now.
    """
    from foammesh.core.gmsh.session_generate import (
        page_intent_reader, register_controller, registered_controller)

    found = registered_controller(case_session)
    if found is not None:
        return found if _same_case(found, case_path) else None
    carried = getattr(client, '_gmshCarried', None)
    if carried is None or carried[0] is case_session:
        return None                          # the case is not closed yet
    client._gmshCarried = None
    controller = carried[1]
    if not _same_case(controller, case_path):
        return None
    controller.read_intent_from(page_intent_reader(case_session))
    register_controller(case_session, controller)
    return controller


@contextmanager
def sameGenerateController(client):
    """DP-7899. While the window closes the open case and opens it again: its
    Gmsh session goes on in it."""
    held = residentGenerateController(client)
    client._gmshCarried = None if held is None else (_caseSession(client),
                                                     held)
    if held is not None:
        held.goes_on = True             # DP-8996: what it runs is not stopped
    try:
        yield
    finally:
        if held is not None:
            held.goes_on = False
        residentGenerateController(client)       # takes it over if none has
        client._gmshCarried = None


def residentGenerateController(client):
    """The session controller of the case that is open, if one was made.

    Never makes one and never starts a session; ``None`` when no case is open
    or the controller held belongs to a case opened before (WALK-2), also
    when that one was the same folder (DP-7899).
    """
    try:
        case_path = client.case_path
    except Exception:                        # noqa: BLE001
        return None
    case_session = _caseSession(client)
    if case_session is not None:
        return _ofOpenCase(client, case_session, case_path)
    controller = getattr(client, '_gmshGenerateController', None)
    return (controller if controller is not None
            and _same_case(controller, case_path) else None)


def _endSession(controller) -> None:
    """Close *controller*'s Gmsh session; the window waits a moment at most
    (ending the process can take seconds, and a call may still hold it)."""
    def close():
        try:
            controller.close()
        except Exception:                    # noqa: BLE001
            pass

    ending = threading.Thread(target=close, name='gmsh-session-end',
                              daemon=True)
    ending.start()
    ending.join(0.5)


def sharedGenerateController(client):
    """The project's session controller, made when the first action runs.

    Plan 41 GN6. One per project client, so the Size fields page previews on
    the same resident session the Compute page generates on.
    """
    from foammesh.core.gmsh.generate_actions import ActionRefusal
    from foammesh.core.gmsh.option_catalogue import OVERRIDES_FIELD
    from foammesh.core.gmsh.session_generate import (
        GenerateController, geometry_paths_from_prepared, page_intent_reader,
        register_controller, require_picked_bodies)

    try:
        case_path = client.case_path
    except Exception:                        # noqa: BLE001
        raise ActionRefusal('open a project first') from None
    # Plan 48 DP-4007. The window and the local API share one controller (one
    # Gmsh session) per project: the case session holds it. One the local API
    # made first is adopted here, never replaced by a second.
    case_session = _caseSession(client)
    held = getattr(client, '_gmshGenerateController', None)
    if case_session is not None:
        found = _ofOpenCase(client, case_session, case_path)
    else:
        found = (held if held is not None and _same_case(held, case_path)
                 else None)
    if held is not None and held is not found:
        # WALK-2. The desktop keeps one client for its life: a controller
        # made on the case opened before this one would import, hand over
        # and write into that case. Its session ends with it. DP-7899: so
        # does one of this folder from before the case was closed; it is not
        # the one the open case holds, which every facade operation asks.
        client._gmshGenerateController = None
        _endSession(held)
    if found is not None:
        client._gmshGenerateController = found
        return found

    def overrides():
        try:
            return client.field_values((OVERRIDES_FIELD,)).get(
                OVERRIDES_FIELD) or ''
        except Exception:                    # noqa: BLE001
            return ''

    def project():
        return getattr(getattr(_caseSession(client), 'state', None), 'db',
                       None)

    def fields(rows=None):
        # Plan 41 GN6: the rows of the Size fields page, checked against
        # the algorithms chosen on Global sizing; *rows*: those it holds
        # unsaved (DP-8341).
        from foammesh.core.gmsh import field_catalogue as catalogue
        ids = (catalogue.FIELD_ID, 'gmsh.global_sizing.surface',
               'gmsh.global_sizing.volume')
        try:
            values = client.field_values(ids)
        except Exception:                    # noqa: BLE001
            return []
        raw = {key: getattr(value, 'value', value)
               for key, value in values.items()}
        if rows is None:
            rows = catalogue.rows_from_text(raw.get(catalogue.FIELD_ID))
        rows = catalogue.rebase_size_data(rows, case_path)
        require_picked_bodies(rows, case_path, catalogue.FIELD_ID,
                              catalogue.FieldRefusal, project())
        return catalogue.validate(
            rows, surface_algorithm=str(
                raw.get('gmsh.global_sizing.surface') or ''),
            volume_algorithm=str(
                raw.get('gmsh.global_sizing.volume') or '')).to_list()

    def point_sizes():
        # Plan 41 GN7: the sizes at the points picked on the Size fields page.
        from foammesh.core.gmsh import point_sizes as points
        try:
            raw = client.field_values((points.FIELD_ID,)).get(points.FIELD_ID)
        except Exception:                    # noqa: BLE001
            return []
        raw = getattr(raw, 'value', raw)
        return points.validate(points.rows_from_text(raw)).to_list()

    def entities():
        # Plan 41 GN9: the embedded entities and per-entity constraints set
        # on the Volume controls step.
        from foammesh.core.gmsh import entity_controls as entity
        try:
            raw = client.field_values((entity.FIELD_ID,)).get(entity.FIELD_ID)
        except Exception:                    # noqa: BLE001
            return []
        raw = getattr(raw, 'value', raw)
        rows = entity.rows_from_text(raw)
        require_picked_bodies(rows, case_path, entity.FIELD_ID,
                              entity.EntityRefusal, project())
        return entity.validate(rows).to_list()

    def automatic():
        # Plan 41 GN25f: the saved automatic size field as the background
        # field, when the project asks for it.
        from foammesh.core.sizing import background
        from foammesh.view.facade_client import query
        try:
            on = client.field_values((background.CLIENT_FIELD,)).get(
                background.CLIENT_FIELD)
        except Exception:                    # noqa: BLE001
            return {}
        if not bool(getattr(on, 'value', on)):
            return {}
        try:
            status = query(client, 'sizing.field.status', {})
            found = getattr(status, 'payload', None) or {}
        except Exception:                    # noqa: BLE001
            found = {}
        return background.block(
            case_path, True, str(found.get('state') or 'none'),
            geometry=str(found.get('geometry') or ''),
            flat=bool(found.get('reason')))

    controller = GenerateController(
        case_path,
        geometry_paths=lambda: geometry_paths_from_prepared(case_path),
        overrides=overrides, fields=fields, point_sizes=point_sizes,
        entities=entities, automatic=automatic,
        intent=(page_intent_reader(case_session)
                if case_session is not None else None))
    if case_session is not None:
        register_controller(case_session, controller)
    try:
        client._gmshGenerateController = controller
    except Exception:                        # noqa: BLE001
        pass
    return controller


class GmshComputePage(SessionTiers, GmshTaskPage):
    """The run, and the quality gate it will be judged by.

    R113. The shipped gate -- ``sicn``, minimum 0.1, allowed fraction 0,
    allowed count 0 -- fails a layered mesh every time, because ``sicn`` is a
    scaled inverse condition number and a thin prism is exactly what it
    penalises. MEASURED on venturi.stl: first height 0.0003 / ratio 1.125 / 4
    layers put 13,479 of 65,958 elements (20.44%) below 0.1, and the obvious
    remedy -- a gentler stack, first height 0.00015 / ratio 1.2 / 3 layers --
    made it **worse**, 24,450 of 58,699 (41.65%). The same case with layers
    disabled passed the same gate. The gate is not silently loosened here:
    the numbers are the user's to set, so the page states the conflict and
    names the controls that resolve it.
    """

    task_id_default = 'gmsh.compute'

    #: Plan 30 WP-07 (F-36). Element order is a solver contract, and the page
    #: that offers it has to say so before the run rather than after it: a
    #: second-order mesh on the OpenFOAM route used to be accepted here, meshed,
    #: and then refused at publication with a message about CAD solids.
    ELEMENT_ORDER_FIELD = 'gmsh.compute.element_order'

    GATE_FIELDS = (
        'gmsh.compute.quality_type', 'gmsh.compute.allowed_fraction',
        'gmsh.compute.allowed_count', 'gmsh.compute.min_quality',
        'gmsh.boundary_layers.enabled',
        'gmsh.global_sizing.cell_shape',
        # DP-7086. A section grows no layer, and a solid is refused.
        'gmsh.dimensionality.mode',
        # DP-7187. An order above 2 is shown by its corner nodes.
        'gmsh.compute.element_order',
        # DP-7730. Its elastic settings never end above order 2.
        'gmsh.compute.high_order_optimize',
    )

    #: DP-7187. Up to this order the page says nothing of its own.
    HIGHEST_PLAIN_ORDER = 2

    #: Plan 40 UXD9 (#54). The gate judges the mesh after it is made, so its
    #: limits are edited on Quality, which is where the verdict is read. The
    #: task still binds them (the run reads them); this page draws none.
    GATE_EDITED_ON_QUALITY = (
        'gmsh.compute.quality_type', 'gmsh.compute.min_quality',
        'gmsh.compute.allowed_fraction', 'gmsh.compute.allowed_count',
        'gmsh.compute.hard_floor', 'gmsh.compute.extra_limits',
    )

    def renders_field(self, field_id: str) -> bool:
        if field_id in self.GATE_EDITED_ON_QUALITY:
            return False
        return super().renders_field(field_id)

    def build_sections(self, layout) -> None:
        # Plan 54 W5 (rule 2). Target, mesher and cores are set in Mesh
        # settings; the run reads them, so Generate shows them read-only
        # with the way to where they are set.
        from foammesh.view.widgets.home_link import mesh_settings_link
        self._meshSettingsLink = mesh_settings_link(
            self, 'generateMeshSettings')
        layout.addWidget(self._meshSettingsLink)
        # 2026-12-15: a warning of one line; the reasons open on hover or a
        # press (the FoldedNote idiom of the run read-outs).
        from foammesh.view.widgets.folded_note import FoldedNote
        self._gateNote = FoldedNote(self)
        self._gateNote.setObjectName('gmshLayerGateNote')
        self._gateNote.setWordWrap(True)
        self._gateNote.setProperty('foammeshStatus', 'warning')
        self._gateNote.setVisible(False)
        layout.addWidget(self._gateNote)
        self.mountGenerateTier(layout)
        self.mountPluginsTier(layout)
        self.mountDisplayTier(layout)
        # Plan 48 PA3: the local API reads this page and shows its mesh.
        self._api = ComputePageApi(self)
        session = pa3_routes.announce(self._client, 'compute', self._api)
        if session is not None:
            self.destroyed.connect(
                lambda *_a, s=session, a=self._api: pa3_routes.unregister_panel(
                    s, 'compute', a))

    # -- Plan 41 GN12: the Generate actions on the resident session ---------- #

    def mountGenerateTier(self, layout) -> None:
        """A closed tier: 1D/2D/3D, optimise, order, refine, partition, ...

        Closed by default so the guided Run is as short as it was; the batch
        run above stays until every step is ported (Plan 41 Q1).
        """
        from .generate_panel import GmshGeneratePanel

        self._generateHeader = QPushButton(self.tr('Generate step by step'),
                                           self)
        self._generateHeader.setObjectName('gmshGenerateHeader')
        self._generateHeader.setCheckable(True)
        self._generateHeader.setProperty('foammeshLiveWhenLocked', True)
        self._generateHeader.setFlat(True)
        self._generateHeader.setAccessibleDescription(self.tr(
            "Run the actions of Gmsh's Mesh module one at a time on the open "
            'model, each from its own button and with its own options.'))
        self._generatePanel = GmshGeneratePanel(self.generateController, self)
        self._generatePanel.storeTyped = self._storeTyped
        self._generatePanel.elements_provider = self.sharedElements
        self._generatePanel.setVisible(False)
        self._generateHeader.toggled.connect(self._generatePanel.setVisible)
        self._generatePanel.stageFinished.connect(self.showSessionMesh)
        self._generatePanel.runEnded.connect(self._followFailedStep)
        layout.addWidget(self._generateHeader)
        layout.addWidget(self._generatePanel)
        # Plan 41 GN18 (I-05). Gmsh's own 1, 2 and 3 while this page is up.
        from .command_entries import install_shortcuts
        self._shortcuts = install_shortcuts(self, self.runGenerateAction)

    def _storeTyped(self):
        """DP-8018. The save of what the pages hold, to be awaited, or None
        where there is no window or loop to save with. An order chosen on
        this page and not stored yet was left out of the next pass."""
        import asyncio
        from foammesh.core.facade.typed_values import RUN

        store = getattr(_caseSession(self._client), 'store_typed_values',
                        None)
        if store is None:
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        return store('gmsh.mesh.run', RUN)

    def chooseGenerateAction(self, action_id: str) -> bool:
        """Open the Generate tier on *action_id*, focus on Run (Ctrl+K)."""
        if not self._generatePanel.chooseAction(action_id):
            return False
        self._generateHeader.setChecked(True)
        self._generatePanel.focusRun()
        return True

    def runGenerateAction(self, action_id: str) -> bool:
        """Gmsh's digit keys: choose the action and run it.

        A result-locked page is read-only (Plan 44 MF18): a page-level
        QShortcut is not stopped by the read-only guard, so the keys are
        refused here (DP-2553), with the reason (DP-8007).
        """
        is_read_only = getattr(self, 'isReadOnly', None)
        if callable(is_read_only) and is_read_only():
            guard = getattr(self, '_readOnly', None)
            if guard is not None:
                guard.sayReason(self._generateHeader)
            return False
        if self._generatePanel.busy():
            return False
        if not self.chooseGenerateAction(action_id):
            return False
        self._generatePanel.runSelected()
        return True

    def mountPluginsTier(self, layout) -> None:
        """Plan 41 GN20. A closed tier: Gmsh's plugins on the session mesh."""
        from .plugins_panel import GmshPluginsPanel

        self._plugins = GmshPluginsPanel(
            self.pluginController,
            self.entityViewport, self, client=self._client)
        self._plugins.meshEdited.connect(self.refreshStatistics)
        # Plan 48 DK: a section of the Gmsh tool dock while a window with the
        # dock is around; a page built alone keeps the closed tier.
        from foammesh.view.gmsh_tools import hosting
        if hosting.mount(hosting.PLUGIN_VIEWS, self._plugins, owner=self):
            self._pluginsHeader = None
            return
        self._pluginsHeader = QPushButton(self.tr('Plugins'), self)
        self._pluginsHeader.setObjectName('gmshPluginsHeader')
        self._pluginsHeader.setCheckable(True)
        self._pluginsHeader.setProperty('foammeshLiveWhenLocked', True)
        self._pluginsHeader.setFlat(True)
        self._pluginsHeader.setAccessibleDescription(self.tr(
            "Run Gmsh's plugins (Skin, mesh volume, distance, cut plane and "
            'the others) with their options; the views they make are drawn '
            'in the viewport and a size field can read them.'))
        self._plugins.setVisible(False)
        self._pluginsHeader.toggled.connect(self._plugins.setVisible)
        layout.addWidget(self._pluginsHeader)
        layout.addWidget(self._plugins)

    def pluginController(self):
        """DP-7194. The open case's controller for the Plugins panel.

        MEASURED live (1.1.16 5dae1f4f, ERE-1, lane RF5): Plugins > Mesh
        volume after Generate & Proceed answered "there is no mesh yet;
        generate one first" when another case had been open earlier in the
        window, and 0.012 in a fresh window. The panel read the controller
        this page last held, which was the earlier case's. It now asks for
        the open case's (WALK-2), which reads the accepted run's mesh
        (DP-7169); ``None`` only when no case is open.
        """
        try:
            return self.generateController()
        except Exception:                        # noqa: BLE001 - no case
            return None

    def mountDisplayTier(self, layout) -> None:
        """Gmsh's Visibility window and display options.

        Plan 48 DK (after Plan 43 LY13 D11): the panel is a section of the Gmsh
        tool dock in the side rail; every control is the panel's own, none
        dropped. A page with no main window around it (no dock to hang from)
        keeps the closed tier it always had here.
        """
        from .display_panel import GmshDisplayPanel

        self._displayPanel = GmshDisplayPanel(
            self.generateController, self.entityViewport,
            elements_provider=self.sharedElements,
            parts_provider=self.sharedParts,
            centre_provider=self.sharedRotationTool, parent=self)
        self.offerGmshHandover()
        # FIX-K (SG9): a rebuilt page (engine switch) lists the live
        # session's entities in the Parts list without the tier being opened.
        panel = self._displayPanel
        QTimer.singleShot(0, panel, weak_slot(self._restoreDisplayRows))
        panel.opened.connect(lambda: self._loadDisplayModel(True))
        self._connectDrawing(panel)
        # Plan 48 DK: the panel is a section of the Gmsh tool dock (it was in
        # the Show elements popover); a page with no dock keeps the tier.
        from foammesh.view.gmsh_tools import hosting
        if hosting.mount(hosting.VISIBILITY, panel, owner=self):
            self._displayHeader = None
            return
        self._displayHeader = QPushButton(
            self.tr('Visibility and display'), self)
        self._displayHeader.setObjectName('gmshDisplayHeader')
        self._displayHeader.setCheckable(True)
        self._displayHeader.setProperty('foammeshLiveWhenLocked', True)
        self._displayHeader.setFlat(True)
        self._displayHeader.setAccessibleDescription(self.tr(
            'Show or hide entities (and mesh only what is visible), choose '
            'element kinds, labels, colours, clip planes and the camera, and '
            'export the view as a picture in PNG or another format Gmsh '
            'writes.'))
        self._displayPanel.setVisible(False)
        self._displayHeader.toggled.connect(self._displayPanel.setVisible)
        layout.addWidget(self._displayHeader)
        layout.addWidget(self._displayPanel)

    def _restoreDisplayRows(self) -> None:
        self._restoreRows(self._displayPanel)

    def _restoreRows(self, panel) -> None:
        try:
            if getattr(self, '_displayPanel', None) is panel:
                panel.restoreRows()
        except RuntimeError:
            pass                                   # the page has gone

    def _loadDisplayModel(self, shown: bool) -> None:
        panel = getattr(self, '_displayPanel', None)
        if shown and panel is not None and not panel.visibilityModel().visible:
            panel.loadModel()

    def sharedParts(self):
        """Plan 42 SG9. The "Gmsh entities" group of the shared Parts list."""
        from foammesh.app import app

        overlay = getattr(getattr(app, 'window', None), 'viewportOverlay', None)
        getter = getattr(overlay, 'gmshEntities', None)
        return getter() if callable(getter) else None

    def sharedRotationTool(self):
        """Plan 42 SG23. The viewport toolbar, which owns the rotation centre."""
        from foammesh.app import app

        return getattr(getattr(app, 'window', None), '_renderingTool', None)

    def _connectDrawing(self, panel) -> None:
        """Plan 48 GM11a (DP-4457). The Drawing tab's values reach the mesh
        drawn by the Elements group and the geometry drawn by the entity view.

        Called once when the panel is made, and again by every change; the
        entity panel, which the geometry page makes (DP-7632), keeps the last
        values for a view it makes later.
        """
        from foammesh.view.gmsh_tools import hosting

        def apply(*_args) -> None:
            settings = panel.drawingSettings()
            elements = self.sharedElements()
            if elements is not None:
                try:
                    elements.setDrawingSettings(settings)
                except Exception:                          # noqa: BLE001
                    pass
            hosting.shareDrawing(settings)

        panel.drawingChanged.connect(apply)
        apply()

    def sharedElements(self):
        """Plan 42 SG9. The viewport's Elements group, shared by both engines."""
        from foammesh.app import app

        display = getattr(getattr(app, 'window', None), 'displayControl', None)
        getter = getattr(display, 'elementDisplay', None)
        return getter() if callable(getter) else None

    def offerGmshHandover(self) -> None:
        """Give the shared Elements group a hand-over with curve elements.

        The standard load of a session mesh holds the highest dimensions only;
        the group asks the session for 1D, 2D and 3D when the mesh on screen is
        its own. It runs on a worker thread.
        """
        elements = self.sharedElements()
        if elements is None:
            return

        # The group outlives this page (DP-6407): hold the page weakly so a
        # closed project's page is not kept alive by the hand-over.
        page = weakref.ref(self)
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread

        def handover():
            # DP-8983. It ties the controller to the page: the window's work.
            controller = on_gui_thread(
                lambda: page() and page().generateController())
            if controller is None:
                return ''
            directory = (Path(controller.case_path) / 'foammesh' / 'gmsh'
                         / 'display')
            written = controller.handover(directory, dims=[1, 2, 3],
                                          surfaces=False, geometry=False)
            return (written.get('mesh') or {}).get('host_path') or ''

        elements.setGmshHandover(handover)

    def refreshStatistics(self, *_args) -> None:
        """Plan 42 SG20. The statistics are the Mesh quality tab's; ask it."""
        from foammesh.app import app

        display = getattr(getattr(app, 'window', None), 'displayControl', None)
        info = getattr(display, 'meshQualityInfo', None)
        info = info() if callable(info) else None
        sync = getattr(info, 'syncStatistics', None)
        if callable(sync):
            sync()

    def showSessionMesh(self, stage) -> None:
        """Plan 41 GN13. A stage that left a mesh puts it in the viewport."""
        import asyncio

        from foammesh.app import app

        if not getattr(stage, 'ok', False):
            return
        manager = getattr(getattr(app, 'window', None), 'meshManager', None)
        controller = getattr(self, '_generateController', None)
        if manager is None or controller is None:
            return
        if not (stage.after or {}).get('nodes'):
            # The session holds no mesh now: the picture of it comes down.
            if manager.artifactId() == 'gmsh-session':
                gone = getattr(app.window, 'sessionMeshGone', None)
                (gone if gone is not None else manager.clear)()   # DP-8031
            self.refreshStatistics()
            plugins = getattr(self, '_plugins', None)
            if plugins is not None:
                plugins.clear()
            return
        try:
            self._sessionShow = asyncio.ensure_future(
                self._drawStepMesh(app.window, manager, controller))
            self._sessionShow.add_done_callback(
                partial(give, self.refreshStatistics))       # DP-8081
        except RuntimeError:                      # no running event loop
            return

    def _followFailedStep(self, ended: dict) -> None:
        """DP-8591. A step that was refused, failed or was cancelled can have
        taken the session's mesh away or half made it again, and the view
        went on showing the mesh from before it."""
        import asyncio

        from foammesh.app import app

        window = getattr(app, 'window', None)
        manager = getattr(window, 'meshManager', None)
        if (ended.get('outcome') == 'done' or manager is None
                or manager.artifactId() != 'gmsh-session'):
            return
        try:
            self._sessionShow = asyncio.ensure_future(
                self._drawWhatIsLeft(window, manager, ended.get('stage')))
            self._sessionShow.add_done_callback(
                partial(give, self.refreshStatistics))
        except RuntimeError:                      # no running event loop
            return

    async def _drawWhatIsLeft(self, window, manager, stage) -> None:
        controller = getattr(self, '_generateController', None)
        if controller is None:
            return
        if not await window.stepMeshHeld():
            window.sessionMeshGone()
        elif getattr(stage, 'action', '') in controller.PASSES:
            await self._drawStepMesh(window, manager, controller)

    @staticmethod
    async def _drawStepMesh(window, manager, controller) -> str:
        """Draw the mesh a step left in the session. DP-8526: the window
        named the mesh of the case, and its verdict, over the new one."""
        problem = await manager.loadSessionMesh(controller)
        shown = getattr(window, 'stepMeshShown', None)
        if (not problem and callable(shown)
                and window.meshManager is manager
                and manager.artifactId() == 'gmsh-session'):
            shown()
        return problem

    def refresh(self) -> None:
        super().refresh()
        link = getattr(self, '_meshSettingsLink', None)
        if link is not None:
            link.refreshValue()
        if not hasattr(self, '_gateNote'):
            return
        # DP-7194. A second case in the window: the Stage table is the
        # earlier case's record and goes with its controller.
        panel = getattr(self, '_generatePanel', None)
        held = getattr(panel, '_controller', None)
        try:
            case_path = self._client.case_path
        except Exception:                        # noqa: BLE001 - no case
            case_path = None
        resident = residentGenerateController(self._client)
        if held is not None and case_path is not None and (
                not _same_case(held, case_path)
                or (_caseSession(self._client) is not None
                    and held is not resident)):              # DP-7899
            panel.followCase(resident)
        for field_id in self.GATE_FIELDS:
            editor = self._editors.get(field_id)
            if editor is not None:
                editor.connectOnce(self._onGateFieldChanged)  # DP-6343
        panel = self.placeEdgeNames()
        if panel is not None:
            panel.refresh()
        self.updateGateNote()

    def _set_warnings(self, warnings) -> None:
        before = self.warningTexts()
        super()._set_warnings(warnings)
        if hasattr(self, '_gateNote') and self.warningTexts() != before:
            self.updateGateNote()

    def _onGateFieldChanged(self, *_args) -> None:
        self.updateGateNote()

    # -- the curves of a section (DP-9114) ---------------------------------- #

    EDGE_NAMES_FIELD = 'gmsh.dimensionality.edge_names'

    def placeEdgeNames(self):
        """The list of boundary curves under the Edge names row, made when
        the row is first shown, and shown and hidden with it."""
        editor = self._editors.get(self.EDGE_NAMES_FIELD)
        form = getattr(editor, '_form', None)
        row_widget = getattr(editor, '_row_widget', None)
        panel = getattr(self, '_edgeNames', None)
        if panel is not None and not (
                isValid(panel) and form is not None
                and panel.property('foammeshOrderEditor') == id(editor)
                and form.indexOf(panel) >= 0):
            if isValid(panel):
                panel.hide()
                panel.deleteLater()
            panel = self._edgeNames = None
        if form is None or row_widget is None:
            return None
        if panel is None:
            row, _role = form.getWidgetPosition(row_widget)
            if row < 0 or not editor.isRowShown():
                return None
            from .edge_names_panel import EdgeNamesPanel
            case = self._open_case_id()
            memory = getattr(self, '_edgeNamesMemory', None)
            if memory is None or memory['case'] != case:
                memory = self._edgeNamesMemory = {'case': case}
            panel = EdgeNamesPanel(editor, weak_slot(self._sectionValues),
                                   memory, row_widget.parentWidget())
            panel.tellPage = weak_slot(self._onEdgeNamesRead)
            panel.setProperty('foammeshOrderEditor', id(editor))
            form.insertRow(row + 1, panel)
            self._edgeNames = panel
        panel.setVisible(editor.isRowShown())
        return panel

    def _onEdgeNamesRead(self) -> None:
        """The list was read or let go: the note above the run follows, unless
        the model was let go because the case itself was closed."""
        has_case = getattr(self._client, 'has_case', None)
        if has_case is None or has_case():
            self.updateGateNote()

    def _sectionValues(self) -> dict:
        """What the edge names are judged with, as this page has it."""
        values = {}
        for key, field in (('mode', 'mode'), ('frontPatch', 'front_patch'),
                           ('backPatch', 'back_patch')):
            editor = self._editors.get('gmsh.dimensionality.' + field)
            if editor is not None:
                values[key] = editor.value()
        return values

    def edgeNameNotes(self) -> list:
        """A name of a curve the section no longer has, before the run."""
        panel = getattr(self, '_edgeNames', None)
        if panel is None or not isValid(panel) \
                or not self._planar(self.gateValues()):
            return []
        return panel.notes()

    def _apply_tiers(self) -> None:
        super()._apply_tiers()
        if self._editors:
            self.placeEdgeNames()

    def _on_field_changed(self, field_id: str, value) -> None:
        super()._on_field_changed(field_id, value)
        self.placeEdgeNames()

    # -- target solver ----------------------------------------------------- #

    def targetSolver(self) -> str:
        """Which solver this project is meshing for, as a plain token."""
        try:
            values = self._client.field_values(('mesh.target_solver',))
        except Exception:                        # noqa: BLE001 - advisory only
            return ''
        value = values.get('mesh.target_solver')
        return str(getattr(value, 'value', value) or '')

    def gateValues(self) -> dict:
        """The gate as a run would take it: what is typed here and not stored
        yet, then storage.

        DP-8001. The boxes of a page that is not shown are those of the last
        time it was: after a 2D case they still said 2D in the next one, and
        "Run to end" was refused there for a section it does not have.
        """
        try:
            stored = self._client.field_values(self.GATE_FIELDS)
        except Exception:                        # noqa: BLE001 - advisory note
            stored = {}
        values = {}
        for field_id in self.GATE_FIELDS:
            editor = self._editors.get(field_id)
            value = stored.get(field_id)
            if editor is not None and (
                    field_id not in stored or self._typedHere(field_id)):
                shown = editor.value()
                value = value if shown is None else shown
            values[field_id] = value
        return values

    def _typedHere(self, field_id: str) -> bool:
        """Whether the box holds an edit of the open case, not stored yet."""
        case = self._open_case_id()
        return field_id in self._pending and (
            case is None or case == self._shownCaseId)

    def gateCondemnsLayers(self) -> bool:
        """True when layers are on and the gate allows no layer elements."""
        values = self.gateValues()
        if not bool(values.get('gmsh.boundary_layers.enabled')):
            return False
        if self._planar(values):
            # DP-7086. A section is extruded one cell thick and grows no
            # layer (plan_derivation drops it), so the gate condemns none.
            return False
        measure = str(getattr(values.get('gmsh.compute.quality_type'), 'value',
                              values.get('gmsh.compute.quality_type') or '')
                      ).split('.')[-1].lower()
        if measure != 'sicn':
            return False
        try:
            fraction = float(values.get('gmsh.compute.allowed_fraction') or 0.0)
            count = int(values.get('gmsh.compute.allowed_count') or 0)
        except (TypeError, ValueError):
            return False
        return fraction <= 0.0 and count <= 0

    def noteLines(self) -> list:
        """Everything this page has to say before a run, in one note.

        The layer-gate conflict and the assembly refusal are pre-run warnings
        about the same button, so they share one block rather than each
        claiming a label of their own. (Plan 48 DP-3010: the capability table
        allows every element order on every target, so there are no
        element-order refusals to list.)
        """
        lines = []
        # DP-115. This is the button the refused run is launched from, so the
        # pre-flight belongs here as well as on Boundary Layers -- the page
        # that holds the controls is not necessarily the page the user is
        # standing on when they start the run.
        refusal = self.assemblyRefusal()
        if refusal:
            lines.append(refusal)
        # DP-8550. A shape that is not meshed was said in the tip of a label
        # that is not on screen, and no run says it. DP-8796: it is said
        # first, only a refused run (no mesh at all) comes before it.
        lines += self.missingShapeNotes()
        if self.gateCondemnsLayers():
            lines.append(self.gateNoteText())
        lines += self.hexahedralNotes()
        lines += self.edgeNameNotes()
        lines += self.changedSettingNotes()
        order_note = self.orderNoteText()
        if order_note:
            lines.append(order_note)
        return lines

    def missingShapeNotes(self) -> list:
        """The notes on shapes that will not be in the mesh."""
        return [text for text in self.warningTexts()
                if text.startswith(ADDED_SHAPES)]

    def elementOrder(self) -> int:
        """The element order as it stands on screen, else as stored."""
        raw = self.gateValues().get(self.ELEMENT_ORDER_FIELD)
        try:
            return int(float(getattr(raw, 'value', raw) or 1))
        except (TypeError, ValueError):
            return 1

    def orderNoteText(self) -> str:
        """DP-7187. What a run above order 2 will and will not give.

        DP-8290. Every order is drawn from its corner nodes and counted, and
        OpenFOAM and SU2 take order 1 only. The field offers Gmsh's own range
        (1 to 10, DP-3006), so the page says so before the run.
        """
        order = self.elementOrder()
        if order <= self.HIGHEST_PLAIN_ORDER:
            return self.firstOrderTargetNote(order)
        refusal = self.highOrderRefusalOnScreen()
        if refusal and refusal == self.elasticRefusalOnScreen():
            return refusal[0].upper() + refusal[1:]
        if refusal:
            # DP-7217. With layers on, Gmsh makes no mesh at this order: the
            # run is refused, and this line says why beside the field.
            return self.tr(
                'Element order %d with boundary layers on: Gmsh 4.15.2 crashes '
                'raising the layer prisms above order 2 and writes no mesh, '
                'so this run is refused. Turn layers off on Layers, or choose '
                'order 1 or 2.') % order
        return self.tr(
            'Element order %d: Gmsh makes this mesh and keeps it in its native '
            '.msh. FoamMesh counts it and draws every element from its corner '
            'nodes, without the curved sides. Choose order 1 for OpenFOAM or '
            'SU2.') % order

    def firstOrderTargetNote(self, order: int) -> str:
        """DP-9216, DP-9170. Order 2 writes no mesh for OpenFOAM or SU2, and
        Generate took it without a word."""
        name = {'openfoam': 'OpenFOAM', 'su2': 'SU2'}.get(self.targetSolver())
        if order < 2 or not name:
            return ''
        return self.tr(
            'Element order %d: no %s mesh is written. The native .msh keeps '
            'it. Choose order 1 for %s.') % (order, name, name)

    @staticmethod
    def _planar(values) -> bool:
        mode = values.get('gmsh.dimensionality.mode')
        return str(getattr(mode, 'value', mode) or '').split('.')[-1] in (
            'two_d', 'axisymmetric')

    def highOrderRefusalOnScreen(self) -> str:
        """DP-7217. The high-order refusal with this page's order, layer
        switch and dimension as they stand on screen."""
        values = self.gateValues()
        return self.highOrderRefusal(
            order=self.elementOrder(),
            enabled=bool(values.get('gmsh.boundary_layers.enabled')),
            mode=values.get('gmsh.dimensionality.mode') or '',
            smoothing=values.get(self.HIGH_ORDER_FIELD) or 0)

    def elasticRefusalOnScreen(self) -> str:
        """DP-7730. The elastic smoothing Gmsh never ends at this order."""
        values = self.gateValues()
        return elastic_order_refusal(
            self.elementOrder(), values.get(self.HIGH_ORDER_FIELD) or 0,
            values.get('gmsh.dimensionality.mode') or '')

    def assemblyRefusal(self) -> str:
        """The run-start pre-flight, read with this page's layer switch.

        DP-115. The patch selection is read from storage -- it is authored on
        Boundary Layers -- while the switch is taken from the editor here,
        which is the one term of the condition this page can change.

        DP-7086. The mesh dimension is on this page too: a section mode on a
        solid is refused here, in the runner's words, before the run.
        """
        values = self.gateValues()
        section = self.sectionRefusal(
            values.get('gmsh.dimensionality.mode') or '')
        if section:
            return section
        high_order = self.highOrderRefusalOnScreen()
        if high_order:
            return high_order
        return self.assemblyLayerRefusal(enabled=bool(
            values.get('gmsh.boundary_layers.enabled')))

    def runAllRefusal(self) -> str:
        """DP-123. Graded with this page's switch, not only with storage."""
        return self.assemblyRefusal()

    def gateNoteText(self) -> str:
        # DP-9377. What may happen and what to press, in plain words.
        return self.tr(
            'Boundary layers are thin cells, and the quality limit allows none '
            'below it, so the run may be refused (a measured test had 20.4% '
            'of its elements below it). Set Share of cells allowed '
            'below it or Number of cells allowed below it on Quality, or turn '
            'layers off on Layers, before running.')

    def hexahedralNotes(self) -> list:
        """DP-9395, DP-9063, DP-9227. What Hexahedral does to a 3D mesh, and
        what it does not go together with, said before the run."""
        values = self.gateValues()
        shape = values.get('gmsh.global_sizing.cell_shape')
        shape = str(getattr(shape, 'value', shape) or '').split('.')[-1]
        if shape.lower() != 'hexahedral' or self._planar(values):
            return []
        lines = [self.tr(
            'Hexahedral cells: every tetrahedron is cut into four, so edges '
            'come out at about half the target size and there are about four '
            'times as many cells.')]
        if values.get('gmsh.boundary_layers.enabled'):
            lines.append(self.tr(
                'Hexahedral cells and boundary layers often give inverted '
                'cells, and the run is then refused. Turn layers off on '
                'Layers, or choose Tetrahedral.'))
        return lines

    def gateNoteSummary(self, refusal: str, lines: list) -> str:
        """The one line the folded note shows."""
        if refusal:
            return refusal.split('. ')[0].rstrip('.') + '.'
        missing = self.missingShapeNotes()
        if missing:
            return self.tr('Not meshed by Gmsh: %s') % added_shape_names(
                missing[0])
        if self.gateCondemnsLayers():
            return self.tr('Layers are on and the quality limit allows no '
                           'thin cell: the run may be refused.')
        hexahedral = self.hexahedralNotes()
        if hexahedral:
            return hexahedral[-1].split('. ')[0].rstrip('.') + '.'
        changed = self.edgeNameNotes() + self.changedSettingNotes()
        if changed:
            return changed[0].split('. ')[0].rstrip('.') + '.'
        return ''

    def changedSettingNotes(self) -> list:
        """DP-9195, DP-9424. A setting the run will not use as typed."""
        lines = []
        for text in self.warningTexts():
            found = re.match(r'minimum size (\S+) exceeded the target (\S+?);',
                             text)
            if found:
                lines.append(self.tr(
                    'Minimum size %s is above the target size. The run uses '
                    'the target size, %s, as the minimum.')
                    % (display_unit.short_length(float(found[1])),
                       display_unit.short_length(float(found[2]))))
            elif text.startswith('the body inside the outer surface is coarse'):
                lines.append(self.tr(
                    'The body inside the outer surface is coarse: the Auto '
                    'target size comes from the outer surface. Type a smaller '
                    'one on Sizing.'))
            elif 'the field has no effect' in text:
                lines.append(self.tr(
                    'The automatic size field has no effect: all its sizes '
                    'are above the largest element size. Raise the target '
                    'size on Sizing.'))
            elif text.endswith('has Background off, so it grows no layer'):
                lines.append(self.tr(
                    'A Boundary layer size field has Background off, so it '
                    'grows no layer. Tick Background on Sizing.'))
            elif text == ('an embedded surface is not carried into the '
                          'OpenFOAM mesh'):
                lines.append(self.tr(
                    'An embedded surface only shapes the cells: the OpenFOAM '
                    'mesh has no patch or face zone for it. For a baffle, set '
                    'its role on Geometry.'))
            elif text.endswith('The farfield request was dropped.'):
                lines.append(self.tr(
                    'A two-dimensional mesh gets no outer domain here. Draw '
                    'the far field around the body in the CAD face.'))
        return lines

    def gateLines(self) -> list:
        """DP-7193. The note above the run, without the element-order line.

        MEASURED live (1.1.16 5dae1f4f, lane RF5, sphere.step at 0.15 m,
        order 3 with layers on and the default sicn gate): the order line
        sat folded under the layer summary, so nothing on screen said what
        order 3 gives. The order line is said beside the field instead
        (``orderNote``); ``noteLines`` still lists it for the local API.
        """
        order_note = self.orderNoteText()
        return [line for line in self.noteLines() if line != order_note]

    def orderNoteSummary(self) -> str:
        refusal = self.highOrderRefusalOnScreen()
        if refusal and refusal == self.elasticRefusalOnScreen():
            return self.tr('Order %d with elastic smoothing: Gmsh never ends; '
                           'the run is refused.') % self.elementOrder()
        if refusal:
            # DP-7217. Refused, not merely drawn by its corners.
            return self.tr('Order %d with layers on: Gmsh crashes; the run '
                           'is refused.') % self.elementOrder()
        target = {'openfoam': 'OpenFOAM', 'su2': 'SU2'}.get(self.targetSolver())
        if target:
            # DP-9170. The line is cut off after a few words: what matters
            # first is that the run writes no mesh for the solver.
            return self.tr('Order %d: no %s mesh.') % (self.elementOrder(),
                                                      target)
        return self.tr('Order %d: drawn from the corner nodes; not for '
                       'OpenFOAM or SU2.') % self.elementOrder()

    def orderNote(self):
        """DP-7193. The note under the Element order row, made on demand.

        It is put in the same form as the field, on the row after it, so it
        is read where the order is set. A rebuilt form makes a new one.
        """
        editor = self._editors.get(self.ELEMENT_ORDER_FIELD)
        form = getattr(editor, '_form', None)
        row_widget = getattr(editor, '_row_widget', None)
        note = getattr(self, '_orderNote', None)
        if note is not None:
            try:
                if (note.property('foammeshOrderEditor') == id(editor)
                        and form is not None
                        and form.indexOf(note) >= 0):
                    return note
                note.hide()
                note.deleteLater()
            except RuntimeError:                  # deleted with its form
                pass
            self._orderNote = None
        if editor is None or form is None or row_widget is None:
            return None
        row, _role = form.getWidgetPosition(row_widget)
        if row < 0:
            return None
        from foammesh.view.widgets.folded_note import FoldedNote
        note = FoldedNote(row_widget.parentWidget())
        note.setObjectName('gmshElementOrderNote')
        note.setWordWrap(True)
        note.setProperty('foammeshStatus', 'warning')
        note.setProperty('foammeshOrderEditor', id(editor))
        note.setVisible(False)
        # A lone widget spans both columns of the form.
        form.insertRow(row + 1, note)
        self._orderNote = note
        return note

    def updateOrderNote(self) -> None:
        text = self.orderNoteText()
        note = self.orderNote() if text else getattr(self, '_orderNote', None)
        if note is None:
            return
        try:
            text = display_unit.in_text(text)
            note.setText(text)
            note.setSummary(self.orderNoteSummary() if text else '')
            note.setToolTip(text)
            note.setAccessibleName(text)
            note.setVisible(bool(text))
        except RuntimeError:
            self._orderNote = None

    def updateGateNote(self) -> None:
        # DP-115. A refusal is not a warning: when one is in the note the
        # note says so, and the run button carries the same sentence.
        refusal = self.assemblyRefusal()
        lines = self.gateLines()
        self.updateOrderNote()
        self._gateNote.setText('\n'.join(lines))
        self._gateNote.setSummary(self.gateNoteSummary(refusal, lines),
                                  others=len(lines) - 1)
        self._gateNote.setVisible(bool(lines))
        status = 'error' if refusal else 'warning'
        if self._gateNote.property('foammeshStatus') != status:
            self._gateNote.setProperty('foammeshStatus', status)
            style = self._gateNote.style()
            style.unpolish(self._gateNote)
            style.polish(self._gateNote)
        self.setRunStageAvailable(not refusal, refusal)
        # DP-123. `_runStage` is hidden on every Gmsh page -- none of them
        # declares `run_stage` -- so the line above shuts a button no user can
        # see. This is the one that reaches "Run to end".
        self.runAllRefusalChanged.emit(refusal)


class ComputePageApi:
    """What the local API reads and does on the open Compute page (Plan 48
    PA3); registered on the case session, called by ``pa3_routes``."""

    def __init__(self, page: GmshComputePage):
        self._page = page

    @staticmethod
    def _gui(function, *args):
        from foammesh.view.gmsh_tools.window_actions import on_gui_thread
        return on_gui_thread(function, *args)

    def preflight(self) -> dict:
        """The note the page shows above the run: refusal and gate conflict."""
        def read():
            page = self._page
            page.updateGateNote()
            lines = page.noteLines()
            refusal = page.assemblyRefusal()
            note = page._gateNote                       # noqa: SLF001
            order = getattr(page, '_orderNote', None)
            try:
                order_shown = order is not None and not order.isHidden()
            except RuntimeError:
                order_shown = False
            return {'lines': lines, 'refusal': refusal,
                    # DP-7193. Said beside the Element order field.
                    'order_note': page.orderNoteText(),
                    'order_note_shown': order_shown,
                    'condemns_layers': page.gateCondemnsLayers(),
                    'text': note.text(), 'shown': not note.isHidden(),
                    'severity': 'error' if refusal else 'warning'}
        return self._gui(read)

    def show_session_mesh(self) -> dict:
        """Put the session mesh in the viewport, as a finished stage does."""
        def run():
            from types import SimpleNamespace

            page = self._page
            controller = page.generateController()
            state = controller.state()
            stage = SimpleNamespace(ok=True, after={
                'nodes': state.get('nodes', 0),
                'elements': dict(state.get('elements') or {}),
                'dims_meshed': list(state.get('dims_meshed') or [])})
            page.showSessionMesh(stage)
            return {'nodes': int(state.get('nodes', 0)),
                    'elements': dict(state.get('elements') or {}),
                    'shown': bool(state.get('nodes', 0))}
        return self._gui(run)
