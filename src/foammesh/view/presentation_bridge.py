"""AF4 presentation bridge: facade presentation ops <-> the desktop renderer.

Presentation commands are declarative facade operations (§7). This bridge lets
a GUI submit them through the facade client and applies the resulting
declarative state to a renderer that implements :class:`PresentationRenderer`.
The concrete VTK renderer lives in the view layer; this module is Qt/VTK-free
so the mapping is unit-testable headlessly.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from collections import deque
from typing import Protocol
from foammesh.support import being_drawn
from foammesh.support.tasks import spawn

logger = logging.getLogger(__name__)


class PresentationRenderer(Protocol):
    """Minimal renderer surface the bridge drives from facade state."""

    def set_camera_axis(self, axis: str) -> None: ...
    def set_perspective(self, enabled: bool) -> None: ...
    def set_roll(self, degrees: float) -> None: ...
    def set_rotation_center(self, point) -> None: ...
    def fit(self) -> None: ...
    def set_overlay(self, name: str, visible: bool) -> None: ...
    def set_selection(self, entity_ids) -> None: ...
    def set_visibility(self, entity_id: str, visible: bool) -> None: ...


class PresentationBridge:
    """Submit presentation ops via the client and reflect state to a renderer."""

    def __init__(self, client, renderer: PresentationRenderer | None = None):
        self._client = client
        self._renderer = renderer

    def set_renderer(self, renderer: PresentationRenderer) -> None:
        self._renderer = renderer

    async def submit(self, operation: str, parameters: dict | None = None) -> dict:
        result = await self._client.presentation(operation, parameters or {})
        state = result.payload.get('state', {})
        if self._renderer is not None:
            self.reflect(state)
        return state

    def reflect(self, state: dict) -> None:
        """Apply a full declarative presentation state to the renderer."""
        renderer = self._renderer
        if renderer is None:
            return
        renderer.set_camera_axis(state.get('camera_axis', 'iso'))
        renderer.set_perspective(bool(state.get('perspective', True)))
        renderer.set_roll(float(state.get('roll_degrees', 0.0)))
        renderer.set_rotation_center(state.get('rotation_center'))
        for name, visible in state.get('overlays', {}).items():
            renderer.set_overlay(name, bool(visible))
        renderer.set_selection(state.get('selection', []))
        for entity_id, visible in state.get('visibility', {}).items():
            renderer.set_visibility(entity_id, bool(visible))


#: The facade's camera axes, as the viewport's presets name them.
VIEW_PRESETS = {'x': '+x', 'y': '+y', 'z': '+z', '-x': '-x', '-y': '-y',
                '-z': '-z', 'iso': 'isometric'}
#: DP-6555. A preset the camera is on, as the facade names the axis; an
#: orbit off every preset reads ``CUSTOM_AXIS``.
AXIS_OF_PRESET = {preset: axis for axis, preset in VIEW_PRESETS.items()}
CUSTOM_AXIS = 'custom'


class DesktopPresentationRenderer:
    """DP-2745. A presentation op over the local API moves the open window.

    Called by the facade, on the Qt thread the local API is served from, with
    the op and what it changed. Each op goes through the control a click
    would use -- the toolbar button, the Parts list row -- so the toolbar,
    the Parts list and the view agree afterwards. A part the window does not
    hold is refused before anything changes, with the parts it does hold.
    """

    def __init__(self, *, view, tool, display, ui, window=None, application=None):
        self._view = view
        self._tool = tool
        self._display = display
        self._ui = ui
        self._window = window
        self._app = application
        self._parameters = {}
        self._lastSnapshot = None
        self._console = ConsoleTap()
        self._status = StatusTap(getattr(ui, 'statusbar', None))
        #: DP-2741. Snapshot files still being written off the GUI thread.
        self._writing = []
        #: Plan 48 PA1. A worst-cell ranking started by the last op.
        self._pendingRanking = None
        #: Plan 48 AG. A Keep larger / smaller or a stage comparison the last
        #: op pressed, still being worked out.
        self._pendingSection = None
        #: DP-6558. A Surfaces tick the last op made, still being measured:
        #: (the answer to fill in, the deviation panel).
        self._pendingDeviation = None
        #: DP-7640. A Colour mesh by the last op chose, still being painted.
        self._pendingColour = None

    def forgetCase(self) -> None:
        """DP-6556. The window's case closed: what this renderer remembers
        of it (the last snapshot it wrote) is not the next case's."""
        self._lastSnapshot = None
        self._pendingDeviation = None

    async def settle(self) -> dict | None:
        """DP-2741. Wait, without holding the event loop, for the files the
        last op is still writing on a worker thread.

        DP-7640. Returns what the answer has to say anew, or None."""
        import asyncio

        writing, self._writing = getattr(self, '_writing', []), []
        for thread, _path, _said in writing:
            await asyncio.to_thread(thread.join)
        await self._settleRanking()
        await self._settleSection()
        await self._settleDeviation()
        late = await self._settleColour()
        for thread, path, said in writing:
            late = {**(late or {}), **self._snapshotWritten(
                path, said, thread)}
        return late

    def _snapshotWritten(self, path, said, writer=None) -> dict:
        """DP-8124. The answer to a snapshot once its file is there; refused,
        and said in the window, when it could not be written."""
        if writer is not None:
            from foammesh.view.main_window.capture_manager import not_written
            problem = not_written(path, writer)
            if problem:
                self._sayInWindow(problem)
                self._refused(problem)
        self._sayInWindow(said['message'])
        self._lastSnapshot = {**said, 'path': str(path), 'at': time.time()}
        return self._answer(path=str(path), message=said['message'])

    def _sayInWindow(self, message) -> None:
        try:
            self.window().statusBar().showMessage(message, 10000)
        except (AttributeError, RuntimeError):
            pass

    async def _settleColour(self) -> dict | None:
        """DP-7640. The volume is painted after its values are read; the
        answer says what the window says then, not what it said of the
        colouring before."""
        import asyncio

        pending = getattr(self, '_pendingColour', None)
        self._pendingColour = None
        if pending is None:
            return None
        try:
            await asyncio.wait_for(asyncio.shield(pending),
                                   self.RANKING_SETTLE_SECONDS)
        except asyncio.TimeoutError:
            return {'pending': True}
        return self._answer(colour_mesh_by=self._tool.colourMeshChoice())

    async def _settleDeviation(self) -> None:
        """DP-6558. A Surfaces tick is measured off the GUI thread; the op
        answers with the panel once the patch is painted."""
        pending = getattr(self, '_pendingDeviation', None)
        self._pendingDeviation = None
        if pending is None:
            return
        answer, panel = pending
        manager = getattr(self.window(), '_meshManager', None)
        settled = getattr(manager, 'deviationSurfacesSettled', None)
        if callable(settled):
            await settled()
        answer.update(self._deviationPanelAnswer(panel))

    #: Plan 48 AG. The longest an op waits for Keep larger / smaller or a
    #: stage comparison to finish.
    SECTION_SETTLE_SECONDS = 600.0

    async def _settleSection(self) -> None:
        """Plan 48 AG. Fill in what Keep or Compare left to finish.

        Keep larger / smaller works its sides out off the GUI thread (or in
        the section worker) and Compare cuts the kept stages in the
        background; the answer is the panel once they are done.
        """
        import asyncio

        pending = getattr(self, '_pendingSection', None)
        self._pendingSection = None
        if pending is None:
            return
        waiters, answer, cut, panel = pending
        for key, waiter in waiters.items():
            try:
                done = await asyncio.wait_for(asyncio.shield(waiter),
                                              self.SECTION_SETTLE_SECONDS)
            except asyncio.TimeoutError:
                answer[key].update(outcome='pending', note=(
                    'still being worked out; the panel shows it when done'))
                continue
            except Exception as error:                     # noqa: BLE001
                answer[key].update(outcome='failed', note=str(error))
                continue
            if key == 'keep':
                why = (done or {}).get('why', '')
                answer[key].update(outcome='failed' if why else 'set',
                                   **({'note': why} if why else {}))
            else:
                answer[key].update(outcome='done')
        self._sectionAnswer(cut, panel, answer)

    #: Plan 48 PA1. The longest an op waits for a worst-cell ranking.
    RANKING_SETTLE_SECONDS = 600.0

    async def _settleRanking(self) -> None:
        """Plan 48 PA1. Fill in the ranking the last op asked for.

        ``presentation.quality.ranking`` starts the same ranking the Rank
        button starts -- with its progress strip and Cancel -- and answers
        with the dict this fills in once the table is up.
        """
        import asyncio

        pending, self._pendingRanking = getattr(self, '_pendingRanking', None), None
        if pending is None:
            return
        task, answer, tab = pending
        try:
            outcome, rows = await asyncio.wait_for(
                asyncio.shield(task), self.RANKING_SETTLE_SECONDS)
        except asyncio.TimeoutError:
            answer.update(outcome='pending',
                          note='the ranking is still running; it will fill '
                               'the Mesh quality table when it ends')
            return
        except Exception as error:                         # noqa: BLE001
            answer.update(outcome='failed', note=str(error))
            return
        answer.update(outcome=outcome, title=tab.listed_title(),
                      rows=_plain(tab.listed_elements()), listed=len(rows))

    #: DP-2851/DP-2852. The longest an op waits for a mesh still being drawn.
    MESH_SETTLE_SECONDS = 180.0
    #: DP-8712. The longest a snapshot waits for the view to be drawn.
    DRAWN_SECONDS = 600.0

    async def prepare(self, operation: str) -> None:
        """DP-2851/DP-2852. Before an op, wait for the mesh being drawn.

        A run that ended, or a case just opened, puts its mesh on screen a
        few seconds later -- the *Loading mesh* strip is up meanwhile. A
        person waits for the picture before pressing Volume or Worst cells;
        an op that arrived in those seconds was refused with "No mesh has
        been produced" over a mesh that was on its way. Bounded, and never
        held by a job that is still writing the mesh.
        """
        import asyncio

        window = self.window()
        settled = getattr(window, 'meshSettled', None)
        if callable(settled):
            try:
                await asyncio.wait_for(settled(), self.MESH_SETTLE_SECONDS)
            except asyncio.TimeoutError:
                logger.warning(
                    '%s: the mesh was still being drawn after %.0f s',
                    operation, self.MESH_SETTLE_SECONDS)
        if operation != 'presentation.snapshot':
            return
        try:
            await asyncio.wait_for(being_drawn.settled(), self.DRAWN_SECONDS)
        except asyncio.TimeoutError:
            self._refused(being_drawn.STILL_DRAWING)

    def gmsh_display_panel(self):
        """Plan 48 PA1. The Gmsh route's Display panel, or ``None``."""
        getter = getattr(self._tool, 'gmshDisplayPanel', None)
        return getter() if callable(getter) else None

    def window(self):
        """The main window: given, or the app's."""
        if self._window is not None:
            return self._window
        from foammesh.app import app
        return getattr(app, 'window', None)

    def refresh(self, state) -> None:
        """Read the toolbar's toggles into ``state``; they may have been clicked."""
        state.overlays['cube_axis'] = bool(self._ui.cubeAxis.isChecked())
        state.overlays['ruler'] = bool(self._ui.ruler.isChecked())
        # DP-6553. The Origin axes button, as the window shows it.
        axis = getattr(self._ui, 'axis', None)
        if axis is not None:
            state.overlays['axis'] = bool(axis.isChecked())
        state.perspective = not self._ui.perspective.isChecked()
        self._refreshMore(state)

    def __call__(self, operation: str, changed: dict, parameters: dict):
        handler = getattr(self, '_' + operation.removeprefix(
            'presentation.').replace('.', '_'), None)
        if handler is None:
            from foammesh.core.facade.errors import PresentationUnavailableError
            raise PresentationUnavailableError(
                f'the window has no control for {operation}')
        self._parameters = parameters or {}
        return handler(changed)

    # -- camera and overlays ------------------------------------------------ #

    def _view_fit(self, _changed):
        self._tool._fitCamera()

    def _view_axis(self, changed):
        self._view.setViewPreset(VIEW_PRESETS[changed['camera_axis']])

    def _view_align_axis(self, changed):
        # DP-6554. No axis: the toolbar's Align, snap to the nearest axis.
        if changed.get('aligned_axis') is None:
            self._view.alignCamera()
            return
        self._view.setViewPreset(VIEW_PRESETS[changed['aligned_axis']])

    def _view_origin_axes(self, changed):
        """DP-6553. The toolbar's Origin axes button."""
        self._ui.axis.setChecked(bool(changed['axis']))

    def _view_cube_axis(self, changed):
        self._ui.cubeAxis.setChecked(bool(changed['cube_axis']))

    def _view_ruler(self, changed):
        self._ui.ruler.setChecked(bool(changed['ruler']))

    def _view_perspective(self, changed):
        # The toolbar's button is the parallel projection: checked = parallel.
        self._ui.perspective.setChecked(not changed['perspective'])

    def _view_roll(self, changed):
        # The step, not the running total the state keeps.
        self._view.rollCameraBy(float(self._parameters.get('degrees', 90.0)))

    def _view_rotation_center(self, changed):
        point = changed.get('rotation_center')
        if point is None:
            self._tool.setRotationCentreToModel()
        else:
            self._tool.setRotationCentre(*point)

    # -- parts -------------------------------------------------------------- #

    def _known(self, entity_ids) -> None:
        held = self._display.partIds()
        missing = [value for value in entity_ids if value not in held]
        if missing:
            from foammesh.core.facade.errors import ValidationFailedError
            raise ValidationFailedError('the window holds no such part', details={
                'unknown': missing, 'parts': held})

    def _select(self, changed):
        ids = list(changed['selection'])
        self._known(ids)
        self._display.selectParts(ids)

    def _visibility(self, changed):
        self._known([changed['entity_id']])
        if 'cut' in changed and not self._display.setPartsCut(
                [changed['entity_id']], changed['cut']):
            # DP-9559. No cut of the part's menu, which does nothing then.
            self._refused('no section is on, so nothing cuts the part')
        if 'visible' in changed:
            self._display.setVisibilities(
                {changed['entity_id']: changed['visible']})

    def _color(self, changed):
        from PySide6.QtGui import QColor
        if not QColor(changed['color']).isValid():
            from foammesh.core.facade.errors import ValidationFailedError
            raise ValidationFailedError('not a colour', details={
                'color': changed['color'],
                'example': '#ff8800 or a name such as red'})
        self._known([changed['entity_id']])
        self._display.setPartColour(changed['entity_id'], QColor(changed['color']))

    def _opacity(self, changed):
        self._known([changed['entity_id']])
        self._display.setPartOpacity(changed['entity_id'], changed['opacity'])

    def _surface_opacity(self, changed):
        """The rail's Surface opacity: move the slider, or just read it."""
        tool = self._tool
        asked = changed.get('surface_opacity') or {}
        if 'opacity' in asked:
            tool.setSurfaceOpacity(asked['opacity'])
        return self._answer(surface_opacity=self._surfaceOpacityRead(tool))

    @staticmethod
    def _surfaceOpacityRead(tool) -> dict:
        read = {'opacity': tool.surfaceOpacity(),
                'route': tool.surfaceOpacityRoute()}
        target = getattr(tool, 'surfaceOpacityTarget', None)
        if callable(target):
            # DP-7077. In Boundary mesh mode the tool sets the boundary
            # patches (``mesh``); otherwise the model's surfaces.
            read['surfaces'] = target()
        return read

    def _readSurfaceOpacity(self, state, tool):
        state.surface_opacity = self._surfaceOpacityRead(tool)

    def _preview_notice(self, changed):
        """DP-5734. The viewport preview notice: read it, close it, or press
        Try again, Load full volume or Build anyway as a person would.

        A control the notice does not offer is refused with what it does
        offer. Build anyway's Yes/No question is answered by the op's
        ``confirm`` (the facade refuses it without one), so the window does
        not ask it a second time.
        """
        window = self.window()
        overlay = getattr(window, '_viewportOverlay', None)
        if overlay is None:
            from foammesh.core.facade.errors import PresentationUnavailableError
            raise PresentationUnavailableError('the window has no viewport overlay')
        asked = changed.get('preview_notice') or {}
        action = asked.get('action')
        if action is not None:
            notice = overlay.previewNoticeState()
            offered = notice['actions'] + (['dismiss'] if notice['shown'] else [])
            if action not in offered:
                from foammesh.core.facade.errors import ValidationFailedError
                raise ValidationFailedError(
                    'no preview notice is shown' if not notice['shown'] else
                    'the preview notice does not offer that', details={
                        'action': action, 'offered': offered})
            if action == 'build_anyway':
                manager = getattr(window, '_meshManager', None)
                overlay._noticeDismissed = None
                spawn(manager.buildPreviewAnyway(),
                      what='Building the preview')
            else:
                overlay.pressPreviewNotice(action)
        return self._answer(preview_notice=overlay.previewNoticeState())

    def _measurement(self, changed):
        measured = changed.get('measurement')
        if measured is None:
            self._view.clearMeasure()
        else:
            self._view.measureBetween(measured['start'], measured['end'])

    # -- DP-2750..2761: the rest of the viewport ------------------------------ #
    #
    # Each op presses the control a person would: the toolbar button, the
    # combo, the panel's own field. What the window then shows is read back,
    # and the op says what the window did -- a press the window refused is
    # an error with the window's own reason, never a quiet success.

    #: The facade's inspection names -> (the toolbar's name, its button).
    INSPECTION_BUTTONS = {
        'deviation': ('fidelity', '_fidelityButton'),
        'feature_edges': ('features', '_featuresButton'),
        'worst_cells': ('poorCells', '_poorCellsButton'),
        'failed_cells': ('failedCells', '_failedCellsButton'),
        'section': ('section', '_sectionButton'),
    }
    #: The Elements group's numbers -> its spin boxes.
    ELEMENT_SPINS = {'node_size': '_nodeSize', 'line_width': '_lineWidth',
                     'shrink': '_shrink', 'label_sampling': '_sampling',
                     'normals': '_normals', 'tangents': '_tangents',
                     'sub_edges': '_subEdges'}
    #: DP-2766. The Elements group's choices -> its combos.
    ELEMENT_COMBOS = {'colour_by': '_colour', 'label_type': '_labelType',
                      'node_style': '_nodeStyle',
                      # Plan 48 PA1: Mesh.LightLines.
                      'light_lines': '_lightLines'}
    #: A part's right-click Display mode -> the slot of its menu entry.
    DISPLAY_MODE_SLOTS = {'wireframe': '_displayWireframe',
                          'surface': '_displaySurface',
                          'surface_edge': '_displayWireSurfaceWithEdges'}

    @staticmethod
    def _refused(message, **details):
        from foammesh.core.facade.errors import PreconditionFailedError
        raise PreconditionFailedError(str(message), details=details)

    @staticmethod
    def _invalid(message, **details):
        from foammesh.core.facade.errors import ValidationFailedError
        raise ValidationFailedError(str(message), details=details)

    def _statusLine(self) -> str:
        window = self.window()
        try:
            return str(window.statusBar().currentMessage())
        except (AttributeError, RuntimeError, TypeError):
            return ''

    def _answer(self, **values) -> dict:
        values['status_line'] = self._statusLine()
        return values

    def _refreshMore(self, state) -> None:
        """Read what the rest of the viewport shows into ``state``."""
        tool = self._tool
        for read in (self._readViewMode, self._readInspection,
                     self._readCameraHistory, self._readExplode,
                     self._readColours, self._readBackground,
                     self._readSection, self._readElements,
                     self._readNamedViews, self._readWorstCells,
                     self._readSurfaceOpacity,
                     # DP-6555. Read back, not echoed from the API's writes.
                     self._readParts, self._readCamera,
                     self._readRotationCentre, self._readMeasurement):
            try:
                read(state, tool)
            except (AttributeError, RuntimeError, TypeError, KeyError,
                    ValueError, IndexError):
                logger.debug('presentation read-back skipped', exc_info=True)
        state.last_snapshot = self._lastSnapshot

    def _readParts(self, state, _tool):
        """DP-6555. Visibility, colour, opacity and Display mode of every
        part as the Parts list holds it: a row hidden or recoloured by hand,
        Isolate and Show all change it, not only the API."""
        parts = self._display.partStates()
        if not isinstance(parts, dict):
            return
        state.visibility = {key: row['visible'] for key, row in parts.items()}
        state.colors = {key: row['color'] for key, row in parts.items()
                        if row.get('color') is not None}
        state.opacity = {key: row['opacity'] for key, row in parts.items()}
        state.display_modes = {key: row['display_mode']
                               for key, row in parts.items()
                               if row.get('display_mode') is not None}

    def _readCamera(self, state, _tool):
        """DP-6555. The axis the camera looks along and its roll, from the
        camera: an orbit after ``view.axis`` reads ``custom``."""
        reading = self._view.cameraReading()
        if not isinstance(reading, dict):
            return
        preset = reading.get('preset')
        state.camera_axis = AXIS_OF_PRESET.get(preset, CUSTOM_AXIS)
        state.roll_degrees = float(reading.get('roll_degrees', 0.0))

    def _readRotationCentre(self, state, tool):
        """DP-6555. The rotation-centre mode's point, or None when off."""
        centre = tool.rotationCentre()
        if centre is None:
            state.rotation_center = None
        elif isinstance(centre, (list, tuple)) and len(centre) == 3:
            state.rotation_center = tuple(float(v) for v in centre)

    def _readMeasurement(self, state, _tool):
        """DP-6555. The Measure tool's line: metres, and the length in the
        display unit as the readout writes it (Clear reads None)."""
        reading = self._view.measureReading()
        if reading is None:
            if callable(getattr(type(self._view), 'measureReading', None)):
                state.measurement = None
            return
        if not isinstance(reading, dict):
            return
        from foammesh.core import display_unit
        from foammesh.rendering.measure import length_text
        metres = float(reading['distance'])
        state.measurement = {
            'start': list(reading['start']), 'end': list(reading['end']),
            'distance': metres, 'unit': 'm',
            **{key: float(reading[key]) for key in ('resolution',)
               if key in reading},
            'display': {'value': float(display_unit.to_display(metres)),
                        'unit': display_unit.current(),
                        'text': length_text(metres)}}

    def _readNamedViews(self, state, tool):
        names = tool.namedViews()
        if isinstance(names, list):
            state.named_views = tuple(str(name) for name in names)

    def _readViewMode(self, state, tool):
        mode = tool.currentViewMode()
        if isinstance(mode, str):
            state.view_mode = mode

    def _readInspection(self, state, tool):
        for name, (key, _button) in self.INSPECTION_BUTTONS.items():
            active = tool.isInspectionActive(key)
            if isinstance(active, bool):
                state.inspection[name] = active

    def _readCameraHistory(self, state, _tool):
        back, forward = self._view.canGoBack(), self._view.canGoForward()
        if isinstance(back, bool) and isinstance(forward, bool):
            state.camera_history = {'can_go_back': back,
                                    'can_go_forward': forward}

    def _readExplode(self, state, _tool):
        overlay = getattr(self.window(), '_viewportOverlay', None)
        if overlay is not None:
            state.explode = overlay.explodeSlider().value() / 100.0

    def _readColours(self, state, tool):
        choice = tool.colourMeshChoice()
        if isinstance(choice, str):
            state.colour_mesh_by = choice
        from foammesh.support import colour_standard as cs
        state.colour_scale = cs.current().to_record()
        from foammesh.rendering.actor_info import meshLineStyle
        style = meshLineStyle()
        state.mesh_lines = {'opacity': style.opacity, 'color': style.color,
                            'width': style.width}

    def _readBackground(self, state, _tool):
        from PySide6.QtGui import QColor
        state.background = {
            'top': QColor.fromRgbF(*self._view.background2()).name(),
            'bottom': QColor.fromRgbF(*self._view.background1()).name()}

    def _readSection(self, state, _tool):
        cut = self._display.cutTool()
        panel = cut.panel()
        if not cut.isSectionActive():
            state.section = {'enabled': False}
            return
        plane = panel.activePlane()
        state.section = {'enabled': True, 'mode': panel.mode().value,
                         'origin': [float(v) for v in plane.origin],
                         'normal': [float(v) for v in plane.normal],
                         **self._sectionDetails(panel)}

    def _readWorstCells(self, state, _tool):
        """Plan 48 PA1. The choice Worst cells is pressed with."""
        info = self._display.meshQualityInfo()
        choice = info.worstChoice()
        index = choice['metric']
        state.worst_cells = {
            'metric': index.value, 'mode': choice['mode'],
            'patch': info.patch(),
            'count': choice['count'], 'limit': info.limitFor(index),
            'limit_set': bool(info.limitIsSet(index)),
            'highlighting': bool(info.isHighlighting()),
            'band': [float(v) for v in (info.band() or ())],
            'band_label': info.bandLabel(),
            'legend_title': info.legendTitle(),
            'metrics': [m.value for m in info.metricOrder()]}

    def _readElements(self, state, _tool):
        panel = self._display.elementDisplay()
        if panel is not None:
            state.elements['visible'] = bool(panel.isShown())
            state.elements.update(self._elementChoices(panel))
            state.elements.update(self._elementTexts(panel))

    # -- view mode and camera history --------------------------------------- #

    def _view_mode(self, changed):
        """The view-mode combo, as a pick from its list."""
        mode = changed['view_mode']
        combo = self._tool._modeCombo
        index = combo.findData(mode)
        if index < 0:
            self._invalid('the window has no such view mode', mode=mode)
        if combo.currentIndex() != index:
            combo.setCurrentIndex(index)
        else:
            self._tool.enterNamedView(index)                    # DP-8745
        shown = self._tool.currentViewMode()
        if shown != mode:
            self._refused(self._statusLine() or 'the window did not enter the mode',
                          mode=mode, shown=shown)
        return self._answer(view_mode=shown)

    def _camera_step(self, direction):
        can = (self._view.canGoBack() if direction == 'back'
               else self._view.canGoForward())
        if not can:
            self._refused(f'there is no camera position to go {direction} to',
                          direction=direction)
        (self._tool._goBack if direction == 'back' else self._tool._goForward)()
        return self._answer(camera_step=direction)

    def _view_back(self, _changed):
        return self._camera_step('back')

    def _view_forward(self, _changed):
        return self._camera_step('forward')

    def _view_fit_selection(self, _changed):
        """The Fit menu's *Fit the selection*."""
        if not self._display.selectedActorIds():
            self._refused('Select a part first, then fit the view to it.')
        self._tool.zoomSelectionRequested.emit()
        return self._answer(fit_selection=True)

    # -- inspection overlays ------------------------------------------------- #

    def _press(self, name, wanted):
        key, attribute = self.INSPECTION_BUTTONS[name]
        tool = self._tool
        if bool(tool.isInspectionActive(key)) == bool(wanted):
            return self._answer(inspection=name, visible=bool(wanted),
                                pressed=False)
        button = getattr(tool, attribute)
        if not button.isEnabled():
            self._refused(tool.actionReason(key) or button.toolTip()
                          or f'{name} is not available', inspection=name)
        button.click()
        now = bool(tool.isInspectionActive(key))
        # Worst cells may still be measuring: lit only once it paints.
        return self._answer(inspection=name, visible=now, pressed=True,
                            pending=bool(wanted) and not now)

    @staticmethod
    def _pendingOnlyWhileMeasuring(answer, info) -> None:
        """DP-7638. Nothing painted and nothing being measured: there is
        nothing to wait for, and ``status_line`` says why."""
        measuring = getattr(info, 'isMeasuring', None)
        if answer.get('pending') and callable(measuring) and not measuring():
            answer['pending'] = False

    def _deviation(self, changed):
        return self._press('deviation', changed['visible'])

    def _feature_edges(self, changed):
        return self._press('feature_edges', changed['visible'])

    def _worst_cells(self, changed):
        """The toolbar's Worst cells and the choice it is pressed with."""
        from foammesh.rendering.actor_info import MeshQualityIndex

        if not any(key in changed for key in (
                'metric', 'mode', 'count', 'limit', 'limit_from', 'beyond',
                'patch', 'read')):
            answer = self._press('worst_cells', changed['visible'])
            reader = getattr(self._display, 'meshQualityInfo', None)
            if callable(reader):
                self._pendingOnlyWhileMeasuring(answer, reader())
                answer['worst_cells'] = self._worstCellsRead(reader())
            return answer
        info = self._display.meshQualityInfo()
        index = None
        if changed.get('metric') is not None:
            order = info.metricOrder()
            try:
                index = MeshQualityIndex(changed['metric'])
            except ValueError:
                index = None
            if index is None or index not in order:
                self._invalid('the mesh on screen cannot be judged by '
                              'this metric', metric=changed['metric'],
                              allowed=[m.value for m in order])
        if 'patch' in changed:
            self._askPatch(info, changed['patch'])
        mode = changed.get('mode')
        count = changed.get('count')
        if count is not None:
            # The toolbar menu offers a few counts (Worst 10, 100, 1,000).
            if mode not in (None, 'count'):
                self._invalid('count goes with mode count', mode=mode)
            if count not in info.WORST_COUNTS:
                self._invalid('the Worst cells menu offers only these counts',
                              count=count, allowed=list(info.WORST_COUNTS))
            mode = 'count'
        target = index or info.activeIndex()
        if index is not None:
            info.setWorstChoice(index)
        if 'limit' in changed:
            info.setLimit(target, changed['limit'])
        if 'limit_from' in changed:
            if info.useLimit(target, changed['limit_from']) is None:
                self._refused('there is no %s limit for this metric'
                              % changed['limit_from'], metric=target.value)
        if mode == 'limit' and info.limitFor(target) is None:
            self._refused('this metric has no limit: give limit or take '
                          'the check\'s limit first', metric=target.value)
        asked = any(key in changed for key in ('metric', 'mode', 'count'))
        if asked:
            info.setWorstChoice(index, mode, count)
        if changed.get('read'):
            answer = self._answer(inspection='worst_cells',
                                  visible=bool(info.isShowingWorst()),
                                  pressed=False)
        elif (changed['visible'] and asked
                and self._tool.isInspectionActive('poorCells')):
            # Already painted: paint it again with the new choice, as the
            # Mesh quality tab's controls do.
            info.highlightWorst()
            answer = self._answer(inspection='worst_cells', visible=True,
                                  pressed=False, repainted=True)
        else:
            answer = self._press('worst_cells', changed['visible'])
            self._pendingOnlyWhileMeasuring(answer, info)
        if info.isHighlighting() and not info.isShowingWorst():
            info.repaint()          # DP-8835: the metric or limit may be new
        if ('beyond' in changed and not info.showBeyondLimit(changed['beyond'])
                and changed['beyond']):
            self._refused('there are no cells beyond the limit to show: '
                          'this metric has no limit, or no mesh is measured',
                          metric=target.value)
        if 'beyond' in changed and not info.isMeasuring():
            answer['visible'] = bool(info.isShowingWorst())
        self._showInspector(info)
        answer['worst_cells'] = self._worstCellsRead(info)
        return answer

    def _askPatch(self, info, name) -> None:
        """The Mesh quality tab's list of patches."""
        if not info.setPatch(name):
            self._invalid('the mesh on screen has no such patch', patch=name,
                          allowed=info.patchNames())

    def _showInspector(self, info) -> None:
        """The Mesh quality tab's limit, its two sources, the histogram and
        the count beyond the limit, as the window refreshes them after a
        metric or a limit changes."""
        tab = getattr(self.window(), '_meshQualityTab', None)
        if tab is None:
            return
        index = info.activeIndex()
        tab.set_limit(info.limitFor(index))
        tab.set_limit_sources(info.mesherLimitFor(index),
                              info.checkLimitFor(index))
        info.refreshDistribution(tab, mayCompute=False)
        tab.set_beyond_count(info.beyondCount(), info.limitFor(index))

    def _worstCellsRead(self, info) -> dict:
        """What the Mesh quality tab shows of the metric in force: limit,
        band, the cells beyond the limit and the distribution."""
        index = info.activeIndex()
        choice = info.worstChoice()
        beyond = info.beyondCount(index)
        histogram = info.distribution(index)
        return {
            'metric': index.value, 'mode': choice['mode'],
            'patch': info.patch(),
            'count': choice['count'], 'limit': info.limitFor(index),
            'limit_set': bool(info.limitIsSet(index)),
            'highlighting': bool(info.isHighlighting()),
            'band': [float(v) for v in (info.band() or ())],
            'band_label': info.bandLabel(),
            'legend_title': info.legendTitle(),
            'beyond_text': self._beyondText(),
            'showing_beyond': bool(info.isShowingBeyondLimit()),
            'beyond_limit': (None if beyond is None
                             else {'cells': int(beyond[0]),
                                   'of': int(beyond[1])}),
            'distribution': _plain(histogram)}

    def _beyondText(self) -> str:
        tab = getattr(self.window(), '_meshQualityTab', None)
        return tab.beyond_text() if tab is not None else ''

    # -- Plan 48 PA1: the Mesh quality tab's worst-cell table -------------------- #

    def _qualityTab(self):
        tab = getattr(self.window(), '_meshQualityTab', None)
        if tab is None:
            self._refused('the window has no Mesh quality tab')
        return tab

    def _quality_ranking(self, changed):
        """Rank button: the worst N cells of a metric, into the table."""
        from foammesh.rendering.actor_info import MeshQualityIndex

        info = self._display.meshQualityInfo()
        tab = self._qualityTab()
        asked = changed['ranking']
        metric = asked.get('metric')
        if metric is not None:
            order = [m.value for m in info.metricOrder()]
            if metric not in order:
                self._invalid('the mesh on screen cannot be ranked by this '
                              'metric', metric=metric, allowed=order)
        if 'patch' in asked:
            self._askPatch(info, asked['patch'])
        if 'count' in asked:
            tab._rank_count.setValue(asked['count'])
        count = tab.rank_count()
        if metric is not None:
            tab.set_rank_metric(metric)
        use = tab.rank_metric() or info.activeIndex().value
        task = info.requestRanking(tab, MeshQualityIndex(use), count)
        answer = {'metric': use, 'count': count, 'patch': info.patch(),
                  'outcome': 'running'}
        self._pendingRanking = (task, answer, tab)
        return self._answer(ranking=answer)

    def _quality_fly_to(self, changed):
        """A row of the table selected (the camera goes to the cell), or the
        failed cells framed."""
        info = self._display.meshQualityInfo()
        asked = changed['fly_to']
        if 'failed_cells' in asked:
            moved = bool(info.flyToFailedCells())
            if not moved:
                self._refused('no failed-cell set is on screen to fly to')
            return self._answer(fly_to={'failed_cells': True, 'moved': True})
        tab = self._qualityTab()
        tags = tab.listed_tags()
        listed = tab.listed_elements()
        if 'tag' in asked:
            if asked['tag'] not in tags:
                self._invalid('the table lists no such element', tag=asked['tag'],
                              listed=tags[:50])
            row = tags.index(asked['tag'])
        else:
            row = asked['row']
        if not 0 <= row < len(listed):
            self._invalid('the table has no such row', row=row,
                          rows=len(listed),
                          note='rank the worst cells first' if not listed else '')
        tab._elements.selectRow(row)
        focused = info.focusedElement()
        return self._answer(fly_to={
            'row': row, 'element': _plain(listed[row]),
            'moved': focused is not None,
            'focused': _plain(focused) if isinstance(focused, dict) else None})

    def _quality_inspect(self, changed):
        """Inspect element, by tag."""
        from foammesh.core.mesh import cell_inspect

        info = self._display.meshQualityInfo()
        tag = changed['inspect']['tag']
        found = info.inspectElementTag(tag)
        if not found:
            self._refused('the mesh on screen holds no element with this tag',
                          tag=tag)
        tab = getattr(self.window(), '_meshQualityTab', None)
        return self._answer(inspect={
            'tag': tag, 'element': _plain(found),
            'lines': [list(row) for row in cell_inspect.lines(found)],
            'readout': tab.inspection_text() if tab is not None else ''})

    def _quality_pick(self, changed):
        """The tab's *Inspect element: click a cell* tick."""
        info = self._display.meshQualityInfo()
        tab = self._qualityTab()
        on = changed['pick']['enabled']
        tab.set_picking_element(on)
        if info.isPickingElements() != on:
            info.setPickingElements(on)
        picked = info.inspected()
        return self._answer(pick={
            'enabled': bool(info.isPickingElements()),
            'inspected': _plain(picked),
            'readout': tab.inspection_text()})

    def _failed_cells(self, changed):
        name = changed.get('set')
        if name is None:
            if not changed['visible'] and self._tool.isInspectionActive('failedCells'):
                # The menu's *Off*: the button steps to the next set.
                self._tool._chooseFailedCellSet('')
                return self._answer(inspection='failed_cells', visible=False,
                                    pressed=True)
            return self._press('failed_cells', changed['visible'])
        names = list(self.window().failedCellSetNames() or ())
        if name not in names:
            self._invalid('the last mesh check wrote no such set',
                          set=name, sets=names)
        button = self._tool._failedCellsButton
        if not button.isEnabled():
            self._refused(self._tool.actionReason('failedCells')
                          or 'failed cells are not available')
        self._tool._chooseFailedCellSet(name)
        return self._answer(inspection='failed_cells', set=name,
                            visible=bool(self._tool.isInspectionActive('failedCells')))

    def _reset_inspection(self, _changed):
        self._tool._resetButton.click()
        return self._answer(reset=True)

    def _deviation_settings(self, changed):
        """The deviation panel's tolerance, scale and Surfaces ticks."""
        panel = getattr(self.window(), '_deviationPanel', None)
        if panel is None:
            self._refused('the window has no deviation panel')
        asked = changed['deviation']
        surfaces = asked.get('surfaces') or {}
        if surfaces:
            held = list(panel.surfaceNames())
            missing = [name for name in surfaces if name not in held]
            if missing:
                self._invalid('the deviation on screen has no such surface',
                              unknown=missing, surfaces=held,
                              note='turn the deviation colouring on first'
                              if not held else '')
            shut = [name for name in surfaces
                    if not panel.surfaceCheck(name).isEnabled()]
            if shut:
                self._refused('the stored run has no field for these surfaces',
                              surfaces=shut)
        if 'tolerance_mm' in asked:
            panel.setTolerance(asked['tolerance_mm'])
        if 'scale_mm' in asked:
            if asked['scale_mm'] == 0.0:
                panel._scaleReset()
            else:
                panel.scaleBox().typeMm(asked['scale_mm'])
                panel._scaleEdited()
        for name, ticked in surfaces.items():
            panel.surfaceCheck(name).setChecked(ticked)
        answer = self._deviationPanelAnswer(panel)
        if surfaces:
            # DP-6558. A tick is measured off the GUI thread: the answer is
            # filled in again once it is painted (``settle``).
            self._pendingDeviation = (answer, panel)
        return self._answer(deviation=answer)

    def _deviationPanelAnswer(self, panel) -> dict:
        return {'tolerance_mm': panel.tolerance(),
                'surfaces': {name: panel.surfaceCheck(name).isChecked()
                             for name in panel.surfaceNames()},
                **self._deviationState(panel)}

    @staticmethod
    def _deviationState(panel) -> dict:
        """Plan 48 PA1. What the panel says: source, scale, figures, bars."""
        reader = getattr(panel, 'readState', None)
        return _plain(reader()) if callable(reader) else {}

    def _deviation_read(self, _changed):
        """Read the deviation panel without changing it."""
        panel = getattr(self.window(), '_deviationPanel', None)
        if panel is None:
            self._refused('the window has no deviation panel')
        state = self._deviationState(panel)
        if not state.get('shown'):
            self._refused('no deviation is on screen: turn the deviation '
                          'colouring on first')
        return self._answer(deviation={
            'tolerance_mm': panel.tolerance(),
            'surfaces': {name: panel.surfaceCheck(name).isChecked()
                         for name in panel.surfaceNames()},
            **state})

    # -- colour ---------------------------------------------------------------- #

    def _colour_scale(self, changed):
        """What the colour scale panel writes: the session's standard, or one
        of its three buttons."""
        from foammesh.support import colour_standard as cs
        action = changed.get('action')
        if action == 'make_standard':
            cs.make_my_standard()
        elif action == 'back_to_standard':
            cs.go_back_to_standard()
        elif action == 'app_standard':
            cs.use_app_standard()
        else:
            cs.set_current(None, **changed['colour_scale'])
        return self._answer(colour_scale=cs.current().to_record(),
                            is_standard=cs.is_standard())

    def _colour_mesh_by(self, changed):
        """The view menu's *Colour mesh by* entry."""
        key = changed['colour_mesh_by']
        actions = self._tool._colourMeshActions
        if key not in actions:
            self._invalid('no such Colour mesh by choice', key=key,
                          allowed=list(actions))
        action = actions[key]
        if not action.isEnabled():
            self._refused(action.toolTip() or f'{key} is not available', key=key)
        if self._tool.colourMeshChoice() != key:
            action.trigger()
        shown = self._tool.colourMeshChoice()
        if shown != key:
            self._refused(self._statusLine() or 'the window kept another colouring',
                          key=key, shown=shown)
        answer = self._answer(colour_mesh_by=shown)
        task = getattr(self.window(), '_volumeColouring', None)
        if task is not None and not task.done():
            self._pendingColour = task
        return answer

    # -- section and clip -------------------------------------------------------- #

    def _section(self, changed):
        """The toolbar's Section, and the section panel's mode and plane."""
        from foammesh.core.section.modes import SectionMode
        asked = changed['section']
        cut = self._display.cutTool()
        panel = cut.panel()
        if 'enabled' not in asked:
            answer = {}
            self._sectionBeside(cut, panel, asked, answer)
            return self._answer(section=self._sectionAnswer(
                cut, panel, answer))
        if not asked['enabled']:
            if cut.isSectionActive():
                panel._clearClicked()          # the panel's Clear
            else:
                # DP-7165. No plane was cutting, so Clear was not pressed
                # and DP-7078's fold never ran: the panel stood open, every
                # plane unticked, in the manual round's pictures (lane L3,
                # ex-region-closure). Section off puts it away all the same.
                fold = getattr(self.window(), 'closeSectionPanel', None)
                if callable(fold):
                    fold()
            self._tool.setInspectionActive('section', cut.isSectionActive())
            return self._answer(section={'enabled': cut.isSectionActive()})
        if not cut.isSectionActive():
            window = self.window()
            raise_ = getattr(window, '_quickSection', None)
            if callable(raise_):
                raise_(toggle=False)           # the Section button's press
            else:
                self._tool._sectionButton.click()
            if not cut.isSectionActive():
                self._refused(self._statusLine() or 'Nothing is loaded to cut yet.')
        answer = {}
        self._sectionBeside(cut, panel, asked, answer, last=False)
        if 'plane' in asked:
            if not 0 <= asked['plane'] < len(panel.planes()):
                self._invalid('the section has no such plane',
                              plane=asked['plane'], planes=len(panel.planes()))
            panel.selectPlane(asked['plane'])
        if 'mode' in asked:
            panel.setMode(SectionMode(asked['mode']))
        if 'origin' in asked or 'normal' in asked:
            index = panel.activeIndex()
            plane = panel.planes()[index]
            panel.setPlaneGeometry(index, asked.get('origin', list(plane.origin)),
                                   asked.get('normal', list(plane.normal)))
            panel._emitChanged()
            sync = getattr(cut, '_syncGizmos', None)
            if callable(sync):
                sync()
        waiters = self._sectionExtras(cut, panel, asked, answer)
        self._sectionBeside(cut, panel, asked, answer, first=False)
        self._sectionAnswer(cut, panel, answer)
        if waiters:
            self._pendingSection = (waiters, answer, cut, panel)
        return self._answer(section=answer)

    def _sectionBeside(self, cut, panel, asked, answer, first=True,
                       last=True) -> None:
        """DP-9559. The planes list and the saved sections, Freeze cells, the
        curves, Live and the load buttons. *first*: what the other controls
        then work on. *last*: what takes the section as they left it."""
        saved, planes = asked.get('saved'), asked.get('planes')
        if first and saved and saved['action'] == 'show':
            self._savedSection(panel, saved, answer)
        if first and planes:
            index = planes.get('plane', panel.activeIndex())
            done, reason = (
                panel.addPlane(planes.get('name'))
                if planes['action'] == 'add'
                else panel.deletePlane(index) if planes['action'] == 'delete'
                else panel.renamePlane(index, planes['name']))
            if not done:
                self._refused(reason, planes=panel.planeNames())
            sync = getattr(cut, '_syncGizmos', None)
            if callable(sync):
                sync()
        if not last:
            return
        if 'live' in asked:
            panel._live.setChecked(asked['live'])
        if 'clip_curves' in asked:
            if not panel.curvesOffered():
                self._refused('the mesh on screen has no curve or point '
                              'elements to clip')
            panel._curvesBox.setChecked(asked['clip_curves'])
        if 'load' in asked:
            button = {'volume': panel._loadVolumeButton,
                      'cells': panel._loadCellsButton,
                      'cancel': panel._cancelButton}[asked['load']]
            if button.isHidden() or not button.isEnabled():
                self._refused(
                    button.toolTip() if not button.isHidden()
                    and button.toolTip() else
                    'no cut is being worked out' if asked['load'] == 'cancel'
                    else 'the section panel does not offer that now',
                    load=asked['load'], status=panel.sectionStatus())
            button.click()
            answer['load'] = asked['load']
        if 'freeze' in asked:
            button = (panel._freezeButton if asked['freeze']
                      else panel._unfreezeButton)
            if asked['freeze'] or button.isEnabled():
                button.click()
            if panel._unfreezeButton.isEnabled() != asked['freeze']:
                self._refused(panel.frozenNote() or 'no cells were frozen')
        if saved and saved['action'] != 'show':
            self._savedSection(panel, saved, answer)

    def _savedSection(self, panel, asked, answer) -> None:
        """DP-9559. The section panel's Saved list, Save and Delete."""
        action, name = asked['action'], asked.get('name')
        answer['saved'] = dict(asked)
        if action == 'list':
            return
        if action == 'save':
            if not panel._saveButton.isEnabled():
                self._refused(panel._saveButton.toolTip())
            panel._savedName.setText(name)
            panel._saveButton.click()
            if (panel.currentSavedId() is None
                    or panel._savedBox.currentText() != name):
                self._refused(panel.savedNote() or 'the section was not saved',
                              name=name)
            return
        named = {text: (sectionId, index) for index, (sectionId, text)
                 in enumerate(panel.savedSections(), 1)}
        if name not in named:
            self._invalid('no saved section has that name', name=name,
                          saved=list(named))
        box, before = panel._savedBox, panel.currentSavedId()
        held = box.blockSignals(True)
        box.setCurrentIndex(named[name][1])
        box.blockSignals(held)
        if action == 'show':
            panel._savedPicked(box.currentIndex())
            return
        panel._syncSavedActions()
        if panel._deleteSavedButton.isEnabled():
            panel._deleteSavedButton.click()
        gone = name not in [text for _id, text in panel.savedSections()]
        held = box.blockSignals(True)
        box.setCurrentIndex(max(box.findData(before), 0) if before else 0)
        box.blockSignals(held)
        panel._syncSavedActions()
        if not gone:
            self._refused(panel.savedNote() or 'the section was not deleted',
                          name=name)

    def _sectionAnswer(self, cut, panel, answer) -> dict:
        """What the section panel shows, into ``answer`` (Plan 48 AG: also
        the planes' sides after Keep, the comparison after Compare)."""
        plane = panel.activePlane()
        answer.update({
            'enabled': cut.isSectionActive(), 'mode': panel.mode().value,
            'origin': [float(v) for v in plane.origin],
            'normal': [float(v) for v in plane.normal],
            **self._sectionDetails(panel)})
        if 'keep' in answer:
            answer['keep']['sides'] = [
                {'plane': index, 'normal': [float(v) for v in state.normal]}
                for index, state in enumerate(panel.planes())
                if state.enabled]
        if 'compare' in answer:
            answer['compare'].update(results=panel.compareResults(),
                                     legend=panel.compareLegend())
        return answer

    def _sectionExtras(self, cut, panel, asked, answer) -> dict:
        """Plan 48 PA1. The section panel's other controls, in the order the
        panel lists them: the plane's tick and sheet (AG), side, how planes
        combine, the cell rule, solo, the gizmo, the step, the sheet, the
        PgUp/PgDn nudge, then the colour scale, Keep and Compare (AG).

        Answers ``{key: awaitable}`` for a press still being worked out."""
        from foammesh.core.section.pieces import CellRule, Combine

        index = panel.activeIndex()
        if 'plane_enabled' in asked:
            # The plane row's tick, as a click: ``_planeToggled`` runs.
            box = panel._enableBoxes[index]
            if box.isChecked() != asked['plane_enabled']:
                box.setChecked(asked['plane_enabled'])
            if panel.planes()[index].enabled != asked['plane_enabled']:
                self._refused('the plane tick did not change', plane=index,
                              enabled=panel.planes()[index].enabled)
        if 'sheet_visible' in asked:
            # The plane row's sheet button (``_sheetToggled``).
            button = panel._sheetButtons[index]
            if not button.isEnabled():
                self._refused(button.toolTip() or 'Turn the plane on first',
                              plane=index)
            if button.isChecked() != asked['sheet_visible']:
                button.setChecked(asked['sheet_visible'])
        if asked.get('flip'):
            panel.flipActive()
        if 'combine' in asked:
            panel.setCombine(Combine(asked['combine']))
        if 'cell_rule' in asked:
            panel.setCellRule(CellRule(asked['cell_rule']))
        if 'solo' in asked:
            panel.setSolo(asked['solo'])
            if panel.soloIndex() != asked['solo']:
                self._refused('a plane is shown on its own only while two or '
                              'more planes are on and the plane is one of them',
                              solo=asked['solo'],
                              enabled=len(panel.enabledPlanes()))
        if 'lock' in asked:
            panel.setLocked(asked['lock'])
        if 'drag_axis' in asked:
            panel.setDragAxisKey(asked['drag_axis'])
        if 'handle_visible' in asked:
            panel.setHandleVisible(panel.activeIndex(), asked['handle_visible'])
        if 'step_choice' in asked:
            panel.setStepChoice(asked['step_choice'])
        if 'step' in asked:
            panel.setTypedStep(asked['step'])
        if 'sheet_opacity' in asked:
            panel.setSheetOpacity(asked['sheet_opacity'])
        nudge = asked.get('nudge')
        if nudge:
            for _ in range(nudge['times']):
                if not panel.nudge(nudge['direction'], nudge['fine']):
                    self._refused(
                        panel.sectionStatus() or 'the plane could not be '
                        'moved: it is off, or there is no step to take',
                        step=panel.currentStep()[0])
        return self._sectionPresses(cut, panel, asked, answer)

    def _sectionPresses(self, cut, panel, asked, answer) -> dict:
        """Plan 48 AG. The Scale combo, Rescale to cut, Keep larger /
        smaller and Compare / Clear, pressed as a person presses them."""
        from foammesh.core.section.pieces import ScalePolicy

        waiters = {}
        if 'colour_scale' in asked:
            # With its signals on, so ``_scalePicked`` reaches the cut tool
            # (``setScalePolicy`` is the tool's echo and blocks them).
            box = panel._scaleBox
            box.setCurrentIndex(box.findData(ScalePolicy(asked['colour_scale'])))
        if asked.get('rescale'):
            button = panel._rescaleButton
            if not button.isEnabled():
                self._refused(button.toolTip() or 'Rescale is not available')
            button.click()
        if 'keep' in asked:
            button = (panel._largerButton if asked['keep'] == 'larger'
                      else panel._smallerButton)
            if not button.isEnabled():
                self._refused(button.toolTip(), keep=asked['keep'],
                              mode=panel.mode().value,
                              enabled=len(panel.enabledPlanes()))
            before = [list(state.normal) for state in panel.planes()]
            button.click()
            waiter = cut.keepPending()
            answer['keep'] = {'which': asked['keep']}
            if waiter is not None:
                waiters['keep'] = waiter
                answer['keep']['outcome'] = 'running'
            elif before != [list(state.normal) for state in panel.planes()]:
                answer['keep']['outcome'] = 'set'
            else:
                self._refused(panel.sectionStatus() or 'the pieces could not '
                              'be weighed: no volume is on screen and no mesh '
                              'on disk to ask', keep=asked['keep'])
        compare = asked.get('compare')
        if compare:
            offered = list(panel._compareBoxes)
            stages = compare.get('stages')
            if stages is not None:
                unknown = [stage for stage in stages if stage not in offered]
                if unknown:
                    self._invalid('the Compare stages group offers no such '
                                  'stage', unknown=unknown, allowed=offered)
                panel.setCompareStages(stages)
            button = (panel._compareButton if compare['action'] == 'compare'
                      else panel._compareClearButton)
            if not button.isEnabled():
                self._refused(
                    'a comparison is being cut' if compare['action'] == 'compare'
                    else 'no comparison is shown to clear',
                    action=compare['action'])
            button.click()
            answer['compare'] = {'action': compare['action'],
                                 'stages': panel.compareStages()}
            task = (cut.stageComparePending()
                    if compare['action'] == 'compare' else None)
            if task is not None:
                waiters['compare'] = task
                answer['compare']['outcome'] = 'running'
            else:
                answer['compare']['outcome'] = 'done'
        return waiters

    @staticmethod
    def _sectionDetails(panel) -> dict:
        """Plan 48 PA1. What the section panel shows beyond mode and plane."""
        reader = getattr(panel, 'readState', None)
        return _plain(reader()) if callable(reader) else {}

    def _explode(self, changed):
        """The Parts card's Explode slider."""
        overlay = getattr(self.window(), '_viewportOverlay', None)
        if overlay is None:
            self._refused('the window has no Explode slider')
        overlay.explodeSlider().setValue(round(changed['explode'] * 100))
        return self._answer(explode=overlay.explodeSlider().value() / 100.0)

    # -- named views (DP-2765) -------------------------------------------------- #

    def _view_named(self, changed):
        """The camera button's Saved views: list them, save the view on screen
        under a name (*Save current view…* with the name typed), apply one, or
        forget one (*Forget*)."""
        asked = changed['named_view']
        action, name = asked['action'], asked.get('name')
        tool = self._tool
        names = list(tool.namedViews())
        if action == 'save':
            window = self.window()
            if window is None or not window.saveNamedView(name):
                self._refused(self._statusLine() or 'the view was not saved',
                              name=name)
        elif action in ('apply', 'delete'):
            if name not in names:
                self._invalid('no saved view has that name', name=name,
                              named_views=names)
            done = (tool.applyNamedView(name) if action == 'apply'
                    else tool.deleteNamedView(name))
            if not done:
                self._refused(self._statusLine()
                              or f'the view {name!r} was not {action}d',
                              name=name)
        now = list(tool.namedViews())
        if action == 'save' and name not in now:
            self._refused('the saved view is not in the Saved views menu',
                          name=name, named_views=now)
        if action == 'delete' and name in now:
            self._refused('the view is still in the Saved views menu',
                          name=name, named_views=now)
        answer = {'action': action, 'named_views': now}
        if name is not None:
            answer['name'] = name
        return self._answer(named_view=answer)

    # -- snapshot ------------------------------------------------------------- #

    def _snapshot(self, changed):
        """The Snapshot popover's Save: into the folder of
        ``core.capture.captures_dir``, with the sidecar. Nothing is written anywhere else over the API."""
        from foammesh.core import snapshot as snapshot_core
        asked = changed['snapshot']
        window = self.window()
        writer = getattr(window, '_captureManager', None)
        if writer is None:
            self._refused('the window has no snapshot writer')
        includes = snapshot_core.default_includes()
        includes.update(asked['includes'])
        options = snapshot_core.SnapshotOptions(
            name=asked['name'], directory=None, format=asked['format'],
            scale=asked['scale'], includes=includes,
            **{key: asked[key] for key in ('font', 'text_size')
               if key in asked})
        from foammesh.rendering import label_pass

        # DP-2741: the picture is made and written on a worker thread, as the
        # Save button's is; the facade awaits it (`settle`) before it
        # answers, so the file named in the answer is on disk.
        with label_pass.deferred_writes() as pending:
            path = writer.snapshot(options)
        message = str(getattr(writer, 'snapshotMessage', '') or '')
        if path is None:
            pending.drop()
            self._refused(message or 'no snapshot was written')
        said = {'format': asked['format'], 'message': message}
        thread = pending.start()
        if thread is None:
            return self._snapshotWritten(path, said)
        self.__dict__.setdefault('_writing', []).append((thread, path, said))
        saving = f'Saving {Path(path).name}'
        self._sayInWindow(saving)
        return self._answer(path=str(path), message=saving)

    def _captures(self, changed):
        """DP-9560. The Captures page: its cards, Restore view and Delete."""
        asked = changed['captures']
        window = self.window()
        show = getattr(window, 'showCaptures', None)
        page = show() if callable(show) else None
        if page is None:
            self._refused('the window has no Captures page')
        action = asked['action']
        if action != 'list':
            cards = {card['image']: card for card in page.readCaptures()}
            image = asked['image']
            if image not in cards:
                self._invalid('no picture has that name', image=image,
                              captures=list(cards))
            if action == 'restore' and not cards[image]['has_view']:
                self._refused('This picture has no saved view to restore',
                              image=image)
            page.press(action, image)
            if action == 'delete' and image in [
                    card['image'] for card in page.readCaptures()]:
                self._refused('the picture was not deleted', image=image)
        return self._answer(captures=page.readCaptures(), **(
            {'image': asked['image']} if 'image' in asked else {}))

    # -- how the model is drawn ------------------------------------------------- #

    def _mesh_lines(self, changed):
        """The Mesh lines panel: opacity, colour and width of the grid."""
        asked = dict(changed['mesh_lines'])
        if 'color' in asked and asked['color'] != 'auto':
            if _colour_of(asked['color']) is None:
                self._invalid('not a colour', color=asked['color'],
                              example="#1c2530, a name such as red, or 'auto'")
            asked['color'] = _colour_of(asked['color']).name()
        self._tool._meshLinesButton.panel()._apply(**asked)
        from foammesh.rendering.actor_info import meshLineStyle
        style = meshLineStyle()
        return self._answer(mesh_lines={'opacity': style.opacity,
                                        'color': style.color,
                                        'width': style.width})

    def _background(self, changed):
        """The Background button's Top colour, Bottom colour and Reset."""
        from PySide6.QtGui import QColor
        asked = changed['background']
        tool = self._tool
        if asked.get('reset'):
            tool._resetBackground()
        else:
            for end, value in asked.items():
                if _colour_of(value) is None:
                    self._invalid('not a colour', **{end: value})
            if 'top' in asked:
                tool._setBackground2(_colour_of(asked['top']))
            if 'bottom' in asked:
                tool._setBackground1(_colour_of(asked['bottom']))
        return self._answer(background={
            'top': QColor.fromRgbF(*self._view.background2()).name(),
            'bottom': QColor.fromRgbF(*self._view.background1()).name()})

    def _elements(self, changed):
        """The Display popover's Elements group."""
        panel = self._display.elementDisplay()
        if panel is None:
            self._refused('the window has no Elements group')
        asked = changed['elements']
        options = dict(asked.get('options') or {})
        # The combos and cell types first: a bad choice changes nothing.
        picks = {key: self._elementPick(panel, key, options.pop(key))
                 for key in self.ELEMENT_COMBOS if key in options}
        kinds = options.pop('cell_types', None)
        if kinds is not None:
            held = list(panel._kindBoxes)
            unknown = [kind for kind in kinds if kind not in held]
            if unknown:
                self._invalid('the mesh on screen has no such cell type',
                              unknown=unknown, allowed=held)
        for combo, index in picks.values():
            combo.setCurrentIndex(index)
        for kind, shown in (kinds or {}).items():
            panel._kindBoxes[kind].setChecked(shown)
        for key, value in options.items():
            if key in self.ELEMENT_SPINS:
                getattr(panel, self.ELEMENT_SPINS[key]).setValue(value)
            else:
                panel._flag[key].setChecked(value)
        if 'visible' in asked and panel.isShown() != asked['visible']:
            panel._show.setChecked(asked['visible'])
        notice = panel.notice()
        if asked.get('visible') and notice:
            self._refused(notice)
        return self._answer(elements={'visible': panel.isShown(),
                                      'notice': notice,
                                      **self._elementTexts(panel),
                                      **self._elementChoices(panel)})

    @staticmethod
    def _elementTexts(panel) -> dict:
        """Plan 48 PA1. The Elements group's status line and cell-type note."""
        status = getattr(panel, 'status', None)
        note = getattr(panel, 'kindNote', None)
        # Plan 48 AG. The colour legend drawn over the viewport: its rows
        # (label and colour) and its title, the Colour by choice. Empty
        # while no legend is drawn.
        rows = getattr(panel, 'legendRows', None)
        legend = []
        if callable(rows) and getattr(panel, '_legend', None) is not None:
            legend = [{'label': str(label),
                       'colour': [int(value) for value in colour]}
                      for label, colour in rows()]
        colour = getattr(panel, '_colour', None)
        return {'status': status() if callable(status) else '',
                'kind_note': note() if callable(note) else '',
                'legend': legend,
                'legend_title': (colour.currentText()
                                 if legend and colour is not None else '')}

    def _elementPick(self, panel, key, value):
        """The combo entry ``value`` names, matched as the combo shows it."""
        combo = getattr(panel, self.ELEMENT_COMBOS[key])
        offered = [combo.itemText(index) for index in range(combo.count())]
        if not offered:
            self._refused('Show a mesh in the viewport first: the Elements '
                          'group offers its choices for the mesh on screen.',
                          option=key)
        if isinstance(value, int) and not isinstance(value, bool):
            # A code (Mesh.LightLines 0, 1, 2) is matched on the entry's data.
            index = combo.findData(value)
            if index >= 0:
                return combo, index
            self._invalid(f'the Elements group offers no such light the '
                          f'edges code', option=key, value=value,
                          allowed=offered)
        wanted = str(value).strip().lower()
        for index, text in enumerate(offered):
            if text.strip().lower() == wanted:
                return combo, index
        what = key.replace('_', ' ')
        self._invalid(f'the Elements group offers no such {what}',
                      option=key, value=value, allowed=offered)

    def _elementChoices(self, panel) -> dict:
        """What the combos and cell-type boxes show now."""
        shown = {key: getattr(panel, attribute).currentText()
                 for key, attribute in self.ELEMENT_COMBOS.items()
                 if hasattr(panel, attribute)}
        light = getattr(panel, '_lightLines', None)
        if light is not None and light.currentData() is not None:
            # The code Gmsh keeps (Mesh.LightLines), beside the words.
            shown['light_lines_code'] = light.currentData()
        shown['cell_types'] = {kind: box.isChecked()
                               for kind, box in panel._kindBoxes.items()}
        return shown

    def _display_mode(self, changed):
        """The right-click menu's Display mode, on the parts named.

        DP-2854. It used to select the parts first, so each was repainted in
        the selection colour and a colour set a moment before read as lost.
        The mode is applied to the parts named; what is selected stays so.
        """
        ids = list(changed['entity_ids'])
        self._known(ids)
        self._display.setPartsDisplayMode(ids, changed['mode'])
        return self._answer(entity_ids=ids, mode=changed['mode'])

    def _isolate(self, changed):
        """Isolate on the toolbar: the selection, or these parts."""
        ids = self._parameters.get('entity_ids')
        if ids is not None:
            ids = [str(item) for item in ids]
            self._known(ids)
            self._display.selectParts(ids)
        if not self._display.selectedActorIds():
            self._refused('Select a part first, then show only it.')
        self._tool._isolateButton.click()
        return self._answer(isolated=list(self._display.selectedActorIds()))

    def _show_all(self, _changed):
        self._tool._showAllButton.click()
        return self._answer(show_all=True)

    # -- DP-2764: close the window's case ------------------------------------ #

    async def close_case(self, *, save=None, cancel_run=False) -> dict:
        """The window's own close (File > Close): what it asks, it asks.

        ``save`` answers the questions as their buttons would: True is
        *Save changed*'s Ok, False its Discard (and Discard on *Keep this
        untitled case?*). Left out, the person is asked, and the reply waits
        for them. A running job, or an untitled case to keep somewhere, is
        the person's to settle in the window, so a pre-answered close is
        refused then. ``cancel_run`` answers the question about the job as
        its Yes would (DP-7756): it is stopped before the case is closed.
        """
        window = self.window()
        closer = getattr(window, '_closeProject', None)
        if not callable(closer):
            self._refused('the window cannot close a case')
        application = self._application()
        project = getattr(application, 'project', None)
        if project is None:
            self._refused('no case is open in the window')
        # DP-7251. Values typed on a page and not saved yet are asked about too.
        typed = getattr(getattr(window, '_stepManager', None),
                        'hasUnsavedEdits', None)
        # DP-7253. Judged as the window's own question judges it.
        unsaved = getattr(window, '_unsaved', None)
        dirty = (bool(unsaved() if callable(unsaved) else project.isDirty)
                 or bool(callable(typed) and typed()))
        from foammesh.core.jobs import pipeline_cancel

        def running():
            return pipeline_cancel.run_active(
                application.jobManager, getattr(project, 'path', None))
        if cancel_run and running() and not await window._stopRun():
            self._refused('The run was cancelled and has not ended yet, so '
                          'the case is still open. Close it again in a '
                          'moment.', error='run_active')
        if save is not None:
            if running():
                self._refused('A case operation is running. Cancel it first, '
                              'or close with cancel_run to stop it, or '
                              'without save to let the person choose.',
                              error='run_active', job_ids=list(
                                  application.jobManager.active_job_ids))
            if save and application.isScratchCase():
                self._refused('This case has never been saved anywhere '
                              'permanent; choosing where to keep it is done '
                              'in the window.')
        # DP-7944. A close that saves leaves out what a locked step refuses.
        left = getattr(getattr(window, '_stepManager', None),
                       'lockedEdits', None)
        left = str(left() or '') if save and callable(left) else ''
        closed = await closer(False, save)
        if not closed:
            self._refused(self._statusLine() or 'the case was kept open',
                          was_dirty=dirty)
        return {'closed': True, 'was_dirty': dirty, 'save': save,
                'asked': dirty and save is None,
                **({'reason': left} if left else {})}

    def _application(self):
        if self._app is not None:
            return self._app
        from foammesh.app import app
        return app

    # -- DP-2762: what the window said ------------------------------------------ #

    def console(self, *, after_line: int = 0, limit: int = 500,
                min_level: str = 'info') -> dict:
        window = self.window()
        console = getattr(window, 'consoleView', None)
        if console is None:
            return {'attached': False, 'lines': [], 'next_line': after_line,
                    'reason': 'the window has no console'}
        self._console.attach(console)
        return {'attached': True, **self._console.read(
            after_line=after_line, limit=limit, min_level=min_level)}

    def status(self, *, after: int = 0) -> dict:
        window = self.window()
        notices, run = [], None
        try:
            getter = getattr(window.renderingView, 'noticeStrip', None)
            strip = getter() if callable(getter) else None
            for widget in (strip.occupants() if strip is not None else ()):
                if widget.isVisible():
                    text = _widget_text(widget)
                    if text:
                        notices.append(text)
        except (AttributeError, RuntimeError):
            logger.debug('notice strip unreadable', exc_info=True)
        strip = getattr(window, '_runStatusStrip', None)
        if strip is not None:
            try:
                run = {'state': strip.state, 'text': strip.text()}
            except (AttributeError, RuntimeError):
                run = None
        return {'attached': True, 'status_line': self._statusLine(),
                **self._status.read(after=after), 'notices': notices,
                'run_status': run, 'local_task': self._localTask(window)}

    @staticmethod
    def _localTask(window):
        """Plan 48 AG. The status bar's mirror of a running load or export
        (``LocalTaskStatus``): its name and stage, the elapsed time and
        whether its Cancel is offered. ``None`` before any such task."""
        mirror = getattr(window, '_localTaskStatus', None)
        if mirror is None:
            return None
        try:
            mirror.refresh()               # what its one-second timer does
            shown = not mirror.isHidden()
            return {'shown': shown,
                    'text': mirror._label.text() if shown else '',
                    'elapsed': mirror._elapsed.text() if shown else '',
                    'cancelable': shown and not mirror._cancel.isHidden()}
        except (AttributeError, RuntimeError):
            logger.debug('local task status unreadable', exc_info=True)
            return None


#: DP-2768. Every name the renderer reaches on the window's own controls,
#: by the class that must have it. Many are private -- the click handlers
#: are where the behaviour lives -- so a rename there would break the API
#: quietly; ``test_dp2768_the_bridge_names_real_controls`` loads these
#: classes and fails the suite instead. A method is checked on the class;
#: a widget the class builds in ``__init__`` by its ``self.<name> =``.
WINDOW_CONTROLS = {
    'foammesh.view.main_window.rendering_tool:RenderingTool': (
        'gmshDisplayPanel',
        'surfaceOpacity', 'setSurfaceOpacity', 'surfaceOpacityRoute',
        'currentViewMode', 'enterNamedView', 'isInspectionActive', 'setInspectionActive',
        'actionReason', 'colourMeshChoice', 'zoomSelectionRequested',
        'setRotationCentre', 'setRotationCentreToModel',
        '_fitCamera', '_goBack', '_goForward', '_chooseFailedCellSet',
        '_setBackground1', '_setBackground2', '_resetBackground',
        '_modeCombo', '_colourMeshActions', '_meshLinesButton',
        '_fidelityButton', '_featuresButton', '_poorCellsButton',
        '_failedCellsButton', '_sectionButton', '_resetButton',
        '_isolateButton', '_showAllButton',
        'namedViews', 'saveNamedView', 'applyNamedView', 'deleteNamedView'),
    'foammesh.view.main_window.mesh_lines_control:MeshLinesButton': ('panel',),
    'foammesh.view.main_window.mesh_lines_control:MeshLinesPanel': ('_apply',),
    'foammesh.view.main_window.main_window:MainWindow': (
        '_closeProject', 'statusBar', 'failedCellSetNames', '_quickSection',
        'consoleView', 'renderingView', '_deviationPanel', '_captureManager',
        '_viewportOverlay', '_runStatusStrip', 'saveNamedView',
        'showCaptures'),
    'foammesh.view.main_window.captures_page:CapturesPage': (
        'readCaptures', 'press'),
    'foammesh.view.main_window.capture_manager:CaptureManager': (
        'snapshot', 'snapshotMessage'),
    'foammesh.view.main_window.console_view:Console': ('flush', '_view'),
    'foammesh.view.display_control.deviation_panel:DeviationPanel': (
        'setTolerance', 'tolerance', 'scaleBox', 'surfaceNames', 'surfaceCheck',
        '_scaleEdited', '_scaleReset', 'readState'),
    'foammesh.view.display_control.viewport_overlay:ViewportOverlay': (
        'explodeSlider',),
    'foammesh.view.display_control.display_control:DisplayControl': (
        'cutTool', 'elementDisplay', 'meshQualityInfo', 'partIds',
        'selectParts',
        'selectedActorIds', 'setVisibilities', 'setPartColour',
        'setPartOpacity', 'setPartsDisplayMode', 'setPartsCut', '_selectedItemsInfo',
        '_displayWireframe',
        '_displaySurface', '_displayWireSurfaceWithEdges'),
    'foammesh.view.display_control.cut_tool:CutTool': (
        'isSectionActive', 'panel', '_syncGizmos',
        # Plan 48 AG.
        'keepPending', 'stageComparePending'),
    'foammesh.view.display_control.section_panel:SectionPanel': (
        'mode', 'setMode', 'activeIndex', 'planes', 'activePlane',
        'setPlaneGeometry', '_emitChanged', '_clearClicked',
        'selectPlane', 'flipActive', 'setCombine', 'setCellRule', 'setSolo',
        'soloIndex', 'enabledPlanes', 'setLocked', 'setDragAxisKey',
        'setHandleVisible', 'setStepChoice', 'setTypedStep',
        'setSheetOpacity', 'nudge', 'currentStep', 'sectionStatus',
        'readState',
        # Plan 48 AG.
        '_enableBoxes', '_sheetButtons', '_scaleBox', '_rescaleButton',
        '_largerButton', '_smallerButton', '_compareBoxes',
        '_compareButton', '_compareClearButton', 'setCompareStages',
        'compareStages', 'compareResults', 'compareLegend',
        # DP-9559.
        'addPlane', 'deletePlane', 'renamePlane', 'planeNames', '_live',
        '_curvesBox', 'curvesOffered', '_loadVolumeButton',
        '_loadCellsButton', '_cancelButton', '_freezeButton',
        '_unfreezeButton', 'frozenNote', '_savedBox', '_savedName',
        '_saveButton', '_deleteSavedButton', '_savedPicked',
        '_syncSavedActions', 'savedSections', 'savedNote',
        'currentSavedId'),
    'foammesh.view.display_control.element_display_panel:ElementDisplayPanel': (
        'isShown', 'notice', '_show', '_flag', '_nodeSize', '_lineWidth',
        '_shrink', '_sampling', '_normals', '_tangents', '_subEdges',
        '_colour', '_labelType', '_nodeStyle', '_kindBoxes', '_lightLines',
        'status', 'kindNote',
        # Plan 48 AG.
        'legendRows', '_legend'),
    'foammesh.view.display_control.mesh_quality_info:MeshQualityInfo': (
        'worstChoice', 'setWorstChoice', 'setLimit', 'limitFor',
        'limitIsSet', 'highlightWorst', 'isHighlighting', 'isShowingWorst',
        'repaint', 'band',
        'bandLabel', 'legendTitle', 'metricOrder', 'activeIndex',
        'setPatch', 'patch', 'patchNames',
        'beyondCount', 'distribution', 'requestRanking', 'flyToFailedCells',
        'focusedElement', 'inspectElementTag', 'inspected',
        'setPickingElements', 'isPickingElements'),
    'foammesh.view.main_window.mesh_quality_tab:MeshQualityTab': (
        'listed_elements', 'listed_tags', 'listed_title', 'rank_count',
        'rank_metric', 'set_rank_metric', 'set_picking_element',
        'inspection_text', '_elements', '_rank_count', 'set_limit',
        'set_limit_sources', 'set_beyond_count', 'beyond_text'),
    'widgets.rendering.rendering_widget:RenderingWidget': (
        'setViewPreset', 'rollCameraBy', 'canGoBack', 'canGoForward',
        'background1', 'background2', 'measureBetween', 'clearMeasure',
        'noticeStrip'),
    # Plan 48 AG. The status bar's local-task mirror.
    'widgets.progress_dialog:LocalTaskStatus': (
        'refresh', '_label', '_elapsed', '_cancel'),
}

def _plain(value):
    """Plan 48 PA1. A value the local API can carry: numpy numbers and
    arrays, tuples and enums become plain numbers, lists and text."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    if hasattr(value, 'tolist') and not isinstance(value, (str, bytes)):
        return _plain(value.tolist())
    if hasattr(value, 'value') and hasattr(type(value), '__members__'):
        return value.value
    if isinstance(value, (bool, int, float, str)) or value is None:
        return value
    return str(value)


def _colour_of(value):
    """The colour a text names, or None when it names none."""
    from PySide6.QtGui import QColor
    return QColor(value) if QColor(value).isValid() else None


def _widget_text(widget) -> str:
    """The words a notice shows: its labels, in order."""
    from PySide6.QtWidgets import QLabel
    labels = [widget] if isinstance(widget, QLabel) else []
    labels += widget.findChildren(QLabel)
    words = [label.text().strip() for label in labels
             if label.isVisibleTo(widget) or label is widget]
    return ' '.join(word for word in words if word)


#: The console's levels by name, as its level box offers them.
CONSOLE_LEVELS = {'info': 0, 'warning': 1, 'error': 2}
CONSOLE_LEVEL_NAMES = {value: key for key, value in CONSOLE_LEVELS.items()}


class ConsoleTap:
    """DP-2762. The Console panel's lines, numbered from the first one read.

    The panel keeps the newest 20 000 lines and drops the oldest in a block,
    so a line's place in the panel is not a cursor. The tap counts the lines
    dropped off the top (``blockCountChanged``) and numbers each line by
    ``dropped + place``: a client that read up to line N asks for the lines
    after N and gets exactly the new ones, or is told how many it missed.
    """

    def __init__(self):
        self._console = None
        self._document = None
        self._dropped = 0
        self._count = 0

    def attach(self, console) -> None:
        if console is self._console:
            return
        document = console._view.document()
        self._console = console
        self._document = document
        self._dropped = 0
        self._count = document.blockCount()
        document.blockCountChanged.connect(self._counted)

    def _counted(self, count: int) -> None:
        if count < self._count:
            # Trimmed off the top, or cleared (one empty block is left).
            self._dropped += (self._count if count <= 1 else self._count - count)
        self._count = count

    def read(self, *, after_line: int = 0, limit: int = 500,
             min_level: str = 'info') -> dict:
        from foammesh.view.main_window import console_lines
        console = self._console
        try:
            console.flush()
        except (AttributeError, RuntimeError):
            pass
        floor = CONSOLE_LEVELS[min_level]
        document = self._document
        held = document.blockCount()
        first = self._dropped
        start = max(int(after_line) - first, 0)
        lines = []
        block = document.findBlockByNumber(start)
        number = first + start
        while block.isValid() and len(lines) < limit:
            text = block.text()
            if number >= after_line and (text or number + 1 < first + held):
                level = console_lines.line_level(text)
                if level >= floor:
                    lines.append({'line': number + 1, 'text': text,
                                  'level': CONSOLE_LEVEL_NAMES.get(level, 'info')})
            number += 1
            block = block.next()
        # DP-2853. An empty panel -- at start, or after Clear -- still holds
        # one empty block, and the next line printed is written into it.
        # Counted as a line, it made an empty Console answer next_line 1, so
        # a client that asked for the lines after 1 never saw the first one
        # (the import's own line, MEASURED over the local API). A trailing empty
        # block is where the next line goes, not a line.
        last = first + held
        tail = document.findBlockByNumber(held - 1)
        if tail.isValid() and not tail.text():
            last -= 1
        return {'lines': lines, 'next_line': min(number, last),
                'first_held_line': first + 1, 'last_line': last,
                'missed': max(first - int(after_line), 0),
                'more': block.isValid()}


class StatusTap:
    """DP-2762. Every message the status bar showed, numbered.

    The status bar holds one message, which a timeout then clears; the tap
    keeps the last 200 so a message shown for five seconds can still be read.
    """

    KEEP = 200

    def __init__(self, statusbar=None):
        self._messages = deque(maxlen=self.KEEP)
        self._sequence = 0
        signal = getattr(statusbar, 'messageChanged', None)
        if signal is not None and hasattr(signal, 'connect'):
            signal.connect(self.record)

    def record(self, text) -> None:
        text = str(text or '')
        if not text:
            return
        self._sequence += 1
        self._messages.append({'sequence': self._sequence, 'text': text,
                               'at': time.time()})

    def read(self, *, after: int = 0) -> dict:
        return {'messages': [m for m in self._messages if m['sequence'] > after],
                'next_sequence': self._sequence}

