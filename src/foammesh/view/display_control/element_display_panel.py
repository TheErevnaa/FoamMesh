"""Elements: one display group in the viewport's Display popover.

Plan 42 SG9 (D2, D3).  ``GmshMeshView`` used to be a second drawing of the
Gmsh mesh behind its own tier, switched in by hiding the standard mesh.  It is
a producer now: this group builds its arrays from the mesh on screen -- a Gmsh
hand-over or a snappyHexMesh scene -- and the producer puts its actors in the
one viewport beside the standard ones.  Nothing is hidden.

The group has one set of controls.  An item the mesh on screen cannot use is
hidden, and a frame with nothing left hides too: the Gmsh frame (light,
normals, tangents, Voronoi) is not shown on a snappy mesh, and Curve elements
is not shown when the mesh has no 1D cells.
"""
from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFormLayout, QFrame, QGridLayout, QLabel,
    QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from foammesh.core import display_unit
from foammesh.support import being_drawn
from foammesh.support.weak_slot import weak_slot
from foammesh.view.case_change import AsBuilt
from foammesh.view.label_note import LabelNote
from foammesh.view.theming.metrics import GAP, GAP_TIGHT, CompactDoubleSpinBox
from foammesh.core.gmsh import session_display as sd
from foammesh.core.mesh import element_display as ed
from foammesh.core.quantities import count_text

LEGEND_KEY = 'elementColours'
#: DP-6603. Number boxes hold 1-6 digit values, so they are about 80 px wide.
NUMBER_WIDTH = 80
#: DP-6603. The show/hide ticks sit in two columns.
TICK_COLUMNS = 2


def _spin(name, low, high, value, decimals=2, step=1.0):
    box = CompactDoubleSpinBox()
    box.setObjectName(name)
    box.setAccessibleName(name)
    box.setDecimals(decimals)
    box.setRange(low, high)
    box.setSingleStep(step)
    box.setValue(value)
    box.setFixedWidth(NUMBER_WIDTH)
    return box


class _Bridge(QObject):
    done = Signal(object)
    failed = Signal(str)


#: DP-9291. A mesh of more cells than this is read off the GUI thread.
BACKGROUND_CELLS = 500_000


def sceneCells() -> int:
    """The cells of the mesh in the viewport, 0 when that is not known."""
    try:
        from foammesh.app import app

        return int(app.window.meshManager.getNumberOfCells())
    except Exception:                                       # noqa: BLE001
        return 0


def sceneSource(manager) -> ed.ElementSource:
    """The arrays of the mesh the viewport shows, from the mesh manager.

    A Gmsh hand-over is read from its ``mesh.vtu``; any other scene is read
    from the datasets the viewport already holds (the internal mesh and the
    patches), so the producer sees what the user sees.
    """
    from foammesh.core.mesh import handover_scene
    from foammesh.rendering.actor_info import ActorType

    if manager is None:
        raise ValueError('There is no mesh in the viewport yet.')
    away = getattr(manager, 'showsNoMesh', None)
    if callable(away) and away():
        # DP-8750. A mesh that was put away left its data behind.
        raise ValueError('There is no mesh in the viewport yet.')
    path = manager.nativePath()
    if path is not None and handover_scene.is_handover(path):
        return ed.source_from_gmsh(sd.read_arrays(path),
                                   sd.read_group_names(path))
    volume, patches = None, {}
    for key, info in manager._actorInfos.items():
        data = info.dataSet() if hasattr(info, 'dataSet') else None
        if data is None:
            continue
        if key == 'internalMesh' or (
                data.IsA('vtkUnstructuredGrid') and volume is None
                and info.type() is ActorType.MESH):
            volume = data
        elif info.type() is ActorType.BOUNDARY:
            patches[str(info.name())] = data
    if volume is None and not patches:
        raise ValueError('There is no mesh in the viewport yet.')
    return ed.source_from_foam(volume, patches)


class ElementDisplayPanel(QWidget):
    """Colour by, cell types, nodes, shrink, labels, for any mesh."""

    changed = Signal()

    def __init__(self, view=None, parent=None):
        super().__init__(parent)
        self.setObjectName('elementDisplayPanel')
        self._view = view
        self._provider = None             # () -> ElementSource
        self._gmshHandover = None         # () -> path of a [1,2,3] hand-over
        self._legendSink = None           # (add(key, bar), remove(key))
        self._source = None
        self._mesh_view = None
        #: DP-8765. What was said last, before the note on the labels.
        self._said, self._labelNote = '', LabelNote(self, self._sayLabels)
        self._legend = None
        self._options = sd.DisplayOptions()
        #: Plan 48 GM11a. The values of the Gmsh display options
        #: (:class:`sd.GmshDisplaySettings`): the 24 the controls below hold
        #: are put into it on every draw, the rest (colours, dual, smooth
        #: normals, clip mask) are read by the drawing.
        self._drawing = None
        self._busy = False
        #: DP-8750. Counts the meshes drawn and taken away (and the drawings
        #: let go): what was read for an earlier one is not drawn.
        self._turn = self._readFor = 0
        #: The elements were shown when their mesh went; the next is drawn so.
        self._owed = False
        being_drawn.ask(self, lambda panel: panel._busy and isValid(panel))
        #: The Gmsh entity mask and clip planes (set by the Gmsh page).
        self._hidden = set()
        #: Plan 42 SG12. The Section tool's section, as the producer takes it:
        #: ``(clip, planes, whole, rule, curves)`` or ``None``.
        self._section = None
        self._pulled = False
        self._bridge = _Bridge(self)
        self._bridge.done.connect(self._onSource)
        self._bridge.failed.connect(self._failed)
        self._kindBoxes = {}
        self._building = False
        #: DP-6603. Every form row's label, so all forms share one label
        #: width and their fields start at one x.
        self._formLabels = []
        #: DP-6603. Each two-column tick grid and the ticks in it, in order.
        self._tickGrids = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        self._show = QCheckBox(self.tr('Show elements'))
        self._show.setObjectName('elementShow')
        self._show.setToolTip(self.tr(
            'Draw the elements of the mesh on screen beside the standard '
            'view: colour them by what they are, pick the cell types, show '
            'nodes and labels. Nothing is hidden; use Parts for that.'))
        self._show.toggled.connect(self.setShown)
        layout.addWidget(self._show)

        # Plan 45 P12. The answer to a refused request lives OUTSIDE the
        # body, which is hidden on a refusal; it stays until the next action.
        self._notice = QLabel('')
        self._notice.setObjectName('elementNotice')
        self._notice.setWordWrap(True)
        self._notice.setVisible(False)
        layout.addWidget(self._notice)

        self._body = QWidget()
        self._body.setObjectName('elementBody')
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(GAP)
        layout.addWidget(self._body)

        form = self._form()
        self._colour = QComboBox()
        self._colour.setObjectName('elementColourBy')
        self._colour.setAccessibleName(self.tr('Colour elements by'))
        self._colour.currentIndexChanged.connect(self._changed)
        self._row(form, self.tr('Colour by'), self._colour)
        body.addLayout(form)

        # Cell types: one check per kind the mesh has.
        self._kindFrame = self._frame(body, 'elementKindFrame')
        self._kindLabel = QLabel(self.tr('Cell types'))
        self._kindGrid = QGridLayout()
        self._kindFrame.layout().addWidget(self._kindLabel)
        self._kindFrame.layout().addLayout(self._kindGrid)
        self._kindNote = QLabel('')
        self._kindNote.setObjectName('elementKindNote')
        self._kindNote.setWordWrap(True)
        self._kindFrame.layout().addWidget(self._kindNote)

        # What is drawn.
        self._drawFrame = self._frame(body, 'elementDrawFrame')
        self._flag = {}
        drawTicks = self._tickGrid(self._drawFrame)
        for name, text, default in (
                ('points', self.tr('Show nodes'), False),
                ('lines', self.tr('Curve elements'), True),
                ('surface_faces', self.tr('Surface faces'), True),
                ('surface_edges', self.tr('Surface edges'), True),
                ('volume_faces', self.tr('Volume faces'), True),
                ('volume_edges', self.tr('Volume edges'), True),
                ('draw_skin_only', self.tr('Skin only'), True)):
            self._flag[name] = self._check(drawTicks, text,
                                           'element_' + name, default)
        self._flag['draw_skin_only'].setToolTip(self.tr(
            'On: only the faces on the outside of the volume. Off: every '
            'face of every volume element.'))
        grid = self._form()
        self._nodeSize = _spin('elementNodeSize', 0.5, 50.0, 4.0, 1)
        self._nodeStyle = QComboBox()
        self._nodeStyle.setObjectName('elementNodeStyle')
        self._nodeStyle.addItems([self.tr('Dots'), self.tr('Spheres')])
        self._lineWidth = _spin('elementLineWidth', 0.5, 20.0, 1.0, 1)
        self._shrink = _spin('elementShrink', 0.01, 1.0, 1.0, 2, 0.05)
        self._shrink.setToolTip(self.tr(
            'Shrink each element about its centre; 1 draws whole elements'))
        for text, widget in ((self.tr('Node size'), self._nodeSize),
                             (self.tr('Node style'), self._nodeStyle),
                             (self.tr('Line width'), self._lineWidth),
                             (self.tr('Shrink elements'), self._shrink)):
            self._row(grid, text, widget)
        for widget in (self._nodeSize, self._lineWidth, self._shrink):
            widget.valueChanged.connect(self._changed)
        self._nodeStyle.currentIndexChanged.connect(self._changed)
        self._drawFrame.layout().addLayout(grid)

        # Labels.
        self._labelFrame = self._frame(body, 'elementLabelFrame')
        self._labelType = QComboBox()
        self._labelType.setObjectName('elementLabelType')
        self._labelType.setAccessibleName(self.tr('Label type'))
        self._labelType.currentIndexChanged.connect(self._changed)
        form = self._form()
        self._row(form, self.tr('Label type'), self._labelType)
        self._sampling = _spin('elementLabelSampling', 1, 100000, 1, 0)
        self._sampling.valueChanged.connect(self._changed)
        self._row(form, self.tr('One label in every'), self._sampling)
        self._labelFrame.layout().addLayout(form)
        labelTicks = self._tickGrid(self._labelFrame)
        self._flag['element_labels'] = self._check(
            labelTicks, self.tr('Element labels'),
            'element_element_labels', False)
        self._flag['node_labels'] = self._check(
            labelTicks, self.tr('Node labels'),
            'element_node_labels', False)

        # Gmsh items: shown while the mesh on screen is a Gmsh mesh.
        self._gmshFrame = self._frame(body, 'elementGmshFrame')
        gmshTicks = self._tickGrid(self._gmshFrame)
        for name, text, default in (
                ('light', self.tr('Light'), True),
                ('light_two_side', self.tr('Light both sides'), True),
                ('voronoi', self.tr('Voronoi'), False)):
            self._flag[name] = self._check(gmshTicks, text,
                                           'element_' + name, default)
        form = self._form()
        self._normals = _spin('elementNormals', 0.0, 20.0, 0.0, 2, 0.25)
        self._tangents = _spin('elementTangents', 0.0, 20.0, 0.0, 2, 0.25)
        self._subEdges = _spin('elementSubEdges', 1, 64, 2, 0)
        self._subEdges.setToolTip(self.tr(
            'Pieces each edge of a second-order or higher element is drawn '
            'in; 1 draws it straight'))
        # Plan 48 GM11a (DP-4458). Mesh.LightLines: which mesh edges are lit.
        self._lightLines = QComboBox()
        self._lightLines.setObjectName('elementLightLines')
        for code, text in ((0, self.tr('No')), (1, self.tr('Surface')),
                           (2, self.tr('Volume and surface'))):
            self._lightLines.addItem(text, code)
        self._lightLines.setCurrentIndex(2)
        self._lightLines.setToolTip(self.tr(
            'Light the mesh edges: none, those of surfaces, or those of '
            'surfaces and volumes (Mesh.LightLines)'))
        self._lightLines.currentIndexChanged.connect(self._changed)
        self._row(form, self.tr('Light the edges'), self._lightLines)
        for text, widget in ((self.tr('Normals (length, 0 off)'),
                              self._normals),
                             (self.tr('Tangents (length, 0 off)'),
                              self._tangents),
                             (self.tr('Edge pieces, high order'),
                              self._subEdges)):
            self._row(form, text, widget)
            widget.valueChanged.connect(self._changed)
        self._gmshFrame.layout().addLayout(form)

        self._status = QLabel('')
        self._status.setObjectName('elementStatus')
        self._status.setWordWrap(True)
        body.addWidget(self._status)
        self._body.setVisible(False)
        self._alignLabels()
        self._applyEngineVisibility()
        self._asBuilt = AsBuilt(self)

    # -- building blocks ------------------------------------------------------ #

    def _frame(self, layout, name):
        frame = QFrame()
        frame.setObjectName(name)
        inner = QVBoxLayout(frame)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(GAP_TIGHT)
        layout.addWidget(frame)
        return frame

    def _check(self, ticks, text, name, checked):
        box = QCheckBox(text)
        box.setObjectName(name)
        box.setChecked(checked)
        box.toggled.connect(self._changed)
        grid, boxes = ticks
        boxes.append(box)
        self._reflowTicks(grid, boxes, set())
        return box

    def _tickGrid(self, frame):
        """DP-6603. A two-column grid of ticks at the top of *frame*."""
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(GAP)
        grid.setVerticalSpacing(GAP_TIGHT)
        for column in range(TICK_COLUMNS):
            grid.setColumnStretch(column, 1)
        frame.layout().addLayout(grid)
        ticks = (grid, [])
        self._tickGrids.append(ticks)
        return ticks

    @staticmethod
    def _reflowTicks(grid, boxes, hidden) -> None:
        """Lay the ticks that are not hidden into two columns, in order, so a
        hidden tick (Curve elements on a mesh without 1D cells) leaves no gap."""
        for box in boxes:
            grid.removeWidget(box)
        place = 0
        for box in boxes:
            if box in hidden:
                continue
            grid.addWidget(box, place // TICK_COLUMNS, place % TICK_COLUMNS)
            place += 1

    def _form(self):
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        return form

    def _row(self, form, text, widget) -> None:
        label = QLabel(text)
        label.setBuddy(widget)
        self._formLabels.append(label)
        form.addRow(label, widget)

    def _alignLabels(self) -> None:
        """DP-6603. One label width for every form in the panel."""
        width = max((label.sizeHint().width() for label in self._formLabels),
                    default=0)
        for label in self._formLabels:
            label.setFixedWidth(width)

    def labelColumnWidth(self) -> int:
        """The one width of the label column (DP-6603)."""
        return self._formLabels[0].width() if self._formLabels else 0

    def _sayLabels(self, _text: str) -> None:
        self._say(self._said)

    def _say(self, text: str) -> None:
        self._said = text
        text = ' '.join(part for part in (text, self._labelNote.text) if part)
        self._status.setText(display_unit.in_text(text))
        self.updateGeometry()

    def status(self) -> str:
        return self._status.text()

    def kindNote(self) -> str:
        """The note under the cell-type boxes (Plan 48 PA1)."""
        return self._kindNote.text()

    # -- wiring --------------------------------------------------------------- #

    def setSourceProvider(self, provider) -> None:
        """``provider() -> ElementSource`` for the mesh on screen."""
        self._provider = provider

    def setGmshHandover(self, provider) -> None:
        """``provider() -> path``: a hand-over with curve elements (the Gmsh
        page owns the session). Run off the GUI thread."""
        self._gmshHandover = provider

    def setLegendSink(self, add, remove) -> None:
        self._legendSink = (add, remove)

    def attachSection(self, cutTool) -> None:
        """Cut the producer's actors with the Section tool's planes."""
        self._cutTool = cutTool
        signal = getattr(cutTool, 'sectionApplied', None)
        if signal is not None:
            signal.connect(self._followSection)
        follow = getattr(cutTool, 'followPull', None)
        if follow is not None:
            follow(self)

    def previewCut(self, planes) -> None:
        """DP-8785. The elements follow a plane that is being pulled, and are
        cut when it is let go (`_followSection`, `cutAgain`)."""
        view = self._mesh_view
        if view is not None and view.loaded:
            view.previewCut(planes, first=not self._pulled)
            self._pulled = True

    def cutAgain(self) -> None:
        """The pull is not followed any more: the last cut comes back."""
        if self._pulled:
            self._redrawNow()

    def setEntityMask(self, hidden) -> dict:
        """Entities the Gmsh Visibility window hides (``(dim, tag)`` pairs)."""
        self._hidden = {tuple(h) for h in hidden}
        return self._redrawNow()

    def _redrawNow(self) -> dict:
        if self._source is None or self._mesh_view is None:
            return {}
        return self._draw()

    def _followSection(self) -> None:
        """The Section tool's cut, on the producer's actors: the one clip of
        both engines (Plan 42 SG12), with Gmsh's whole-element rule."""
        view = self._mesh_view
        tool = self._cutTool
        self._pulled = False
        option = tool.option()
        if option is None:
            self._section = None
        else:
            from .section_panel import CutType
            from foammesh.core.section.modes import SectionMode

            self._section = (
                option[0] == CutType.CLIP, list(option[1]),
                tool.sectionMode() is SectionMode.CLIP_WHOLE_CELLS,
                tool.cellRule().value, tool.clipCurves())
        if self._drawing is not None and int(self._drawing.get(
                'Geometry.Clip')):
            # DP-7632. The geometry follows the plane its option names.
            from foammesh.view.gmsh_tools import hosting
            hosting.shareDrawing(self._drawing)
        if view is None or not view.loaded:
            return
        self._applySection(view)

    def clipPlanes(self) -> list:
        """The planes of a clip as Gmsh writes them (a slice has none)."""
        from foammesh.rendering.gmsh_mesh_view import clip_plane_of

        if self._section is None or not self._section[0]:
            return []
        return [clip_plane_of(plane) for plane in self._section[1]]

    def _applySection(self, view, draw: bool = True) -> dict:
        if self._section is None:
            return view.applySection(None, [], draw=draw)
        clip, planes, whole, rule, curves = self._section
        return view.applySection(clip, planes, whole, rule, curves,
                                 draw=draw)

    def meshChanged(self, shown: bool) -> None:
        """DP-8750. Another mesh is being drawn (*shown*), or the mesh went:
        its elements, their colours and picks go with it. Elements that were
        on are drawn of the next mesh, when its parts are in the scene."""
        owed = self._owed or self._show.isChecked()
        self.clear()
        self._owed = owed and not shown
        if owed:
            self._tick(shown)
        self.changed.emit()

    def _tick(self, on: bool) -> None:
        self._show.blockSignals(True)
        self._show.setChecked(on)
        self._show.blockSignals(False)
        self._body.setVisible(on)
        self.updateGeometry()

    def sceneChanged(self) -> None:
        """The viewport's parts changed: draw again from what is there now."""
        if self._show.isChecked():
            QTimer.singleShot(0, self, weak_slot(self._follow))

    def _follow(self) -> None:
        if self._show.isChecked():              # the mesh may have gone since
            self.request()

    # -- source ----------------------------------------------------------------- #

    def meshView(self):
        return self._mesh_view

    def source(self):
        return self._source

    def isShown(self) -> bool:
        return self._show.isChecked()

    def setShownByTick(self, on: bool) -> None:
        """Show or hide the elements as the tick does, the tick with them."""
        self._show.setChecked(bool(on))

    def notice(self) -> str:
        """Why the last request was refused ('' when it was not)."""
        return self._notice.text()

    def _setNotice(self, text: str) -> None:
        self._notice.setText(display_unit.in_text(text))
        self._notice.setVisible(bool(text))
        self.updateGeometry()

    def setShown(self, on: bool) -> None:
        self._setNotice('')
        self._owed = self._owed and bool(on)
        self._body.setVisible(bool(on))
        self.updateGeometry()
        if not on:
            self.clear()
            self.changed.emit()
            return
        self.request()
        self.updateGeometry()

    def request(self) -> None:
        """Read the mesh on screen and draw it."""
        if self._busy:
            return
        self._readFor = self._turn
        if self._gmshHandover is not None and self._onGmshSession():
            self._busy = True
            self._status.setText(self.tr('Reading the session mesh…'))

            def work():
                try:
                    path = self._gmshHandover()
                    if not path:
                        raise ValueError('The session holds no mesh to draw; '
                                         'generate one first.')
                    self._bridge.done.emit(ed.source_from_gmsh(
                        sd.read_arrays(path), sd.read_group_names(path)))
                except Exception as error:               # noqa: BLE001
                    self._bridge.failed.emit(str(error))

            threading.Thread(target=work, name='element-display',
                             daemon=True).start()
            return
        cells = sceneCells()
        if self._provider is not None and cells > BACKGROUND_CELLS:
            # DP-9291. Read and built aside, so the window answers meanwhile.
            self._busy = True
            self._say(self.tr('Building the elements of {0}…').format(
                count_text(cells, 'cell')))
            provider = self._provider

            def read():
                try:
                    self._bridge.done.emit(provider())
                except Exception as error:               # noqa: BLE001
                    self._bridge.failed.emit(str(error)
                                             or type(error).__name__)

            threading.Thread(target=read, name='element-display',
                             daemon=True).start()
            return
        try:
            if self._provider is None:
                raise ValueError('There is no mesh in the viewport yet.')
            source = self._provider()
        except Exception as error:                        # noqa: BLE001
            # Any failure of the producer is an answer, not a silent no-op
            # (a raise in a toggled slot only reaches the console).
            self._refused(str(error) or type(error).__name__)
            return
        self.showSource(source)

    def _onGmshSession(self) -> bool:
        try:
            from foammesh.app import app

            manager = getattr(getattr(app, 'window', None), 'meshManager',
                              None)
            return bool(manager is not None
                        and manager.artifactId() == 'gmsh-session')
        except Exception:                                 # noqa: BLE001
            return False

    def _refused(self, reason: str) -> None:
        # The box is unticked: nothing is drawn, so a tick would lie; the
        # reason stays under it until the user's next action.
        self._busy = False
        self._say('')
        self.clear()                    # DP-8750. Nor does the last drawing.
        self._setNotice(reason)
        self._tick(False)
        if self._wantColour is not None:
            self._wantColour = None
            if self._colourRefused is not None:
                self._colourRefused(reason)
        self.changed.emit()

    def _onSource(self, source) -> None:
        self._busy = False
        if not self._readAgain():
            self.showSource(source)

    def _failed(self, reason: str) -> None:
        self._busy = False
        if not self._readAgain():
            self._refused(reason)

    def _readAgain(self) -> bool:
        """DP-8750. What was read is of a mesh that is gone: the one on
        screen now is read, if the elements are still wanted."""
        if self._readFor == self._turn:
            return False
        if self._show.isChecked():
            self.request()
        return True

    def sessionMeshShown(self) -> bool:
        """DP-9348. The mesh on screen is the Gmsh session's, and its
        elements can be read."""
        return self._gmshHandover is not None and self._onGmshSession()

    def showElements(self) -> None:
        """Tick *Show elements*; ``changed`` says when they are drawn."""
        self._show.setChecked(True)

    #: DP-9309. A colouring asked for before the elements were drawn.
    _wantColour = None
    #: DP-9579. Told when that colouring cannot be; and whether the elements
    #: were asked for only to colour them.
    _colourRefused = None
    _onlyToColour = False

    def showColoured(self, mode, refused=None) -> None:
        """Show the elements, coloured by *mode* once they are drawn. Where
        the mesh has no such colouring nothing is shown, and *refused* is
        called, with the reason where it is another one."""
        self._wantColour, self._colourRefused = mode, refused
        self._onlyToColour = not self._show.isChecked()
        if self._source is None:
            self._tick(True)
            self.setShown(True)
        else:
            self._pickColour()

    def _pickColour(self) -> None:
        mode, self._wantColour = self._wantColour, None
        if mode is None:
            return
        index = self._colour.findData(mode)
        if index >= 0:
            self._colour.setCurrentIndex(index)
        elif self._colourRefused is None:
            self._say(self.tr('This mesh has not been partitioned.'))
        else:
            self._colourRefused()
        self.changed.emit()

    def _nothingToColour(self, source) -> bool:
        """DP-9579. The elements of *source* were asked for only for a
        colouring it has not: they stay off."""
        if self._wantColour is None or not self._onlyToColour or any(
                mode == self._wantColour
                for mode, _label in ed.colour_modes(source)):
            return False
        self._wantColour = None
        self.clear()
        self._tick(False)
        if self._colourRefused is not None:
            self._colourRefused()
        self.changed.emit()
        return True

    def showSource(self, source) -> dict:
        """Draw *source* and fit the controls to it."""
        from foammesh.rendering.gmsh_mesh_view import GmshMeshView

        if self._nothingToColour(source):
            return {}
        self._source = source
        if self._mesh_view is None or self._mesh_view._view is not self._view:
            self._mesh_view = GmshMeshView(self._view)
            self._labelNote.follow(self._mesh_view)
        self._fitControls()
        if not self._show.isChecked():
            self._tick(True)
        self._setNotice('')
        self.updateGeometry()
        drawn = self._draw()
        self._pickColour()
        return drawn

    def clear(self) -> None:
        self._turn += 1
        if self._mesh_view is not None:
            self._mesh_view.clear()
        self._source = None
        offer = getattr(getattr(self, '_cutTool', None),
                        'setCurvesOffered', None)
        if callable(offer):
            offer(False)
        self._dropLegend()
        self._say('')
        self._fadeFullMesh()

    def _fadeFullMesh(self) -> None:
        """DP-9095. The full mesh fades while shrunk elements are drawn."""
        from foammesh.rendering.actor_info import setMeshShrunk

        setMeshShrunk(self._source is not None
                      and self._show.isChecked()
                      and self._options.explode < 1.0)
        refresh = getattr(self._view, 'refresh', None)
        if callable(refresh):
            refresh()

    def forgetCase(self) -> None:
        """DP-8168. What was drawn of the last mesh, and how, goes with it."""
        self.clear()
        self._owed = False
        self._setNotice('')
        self._tick(False)
        self._building = True
        try:
            self._asBuilt.putBack()
            for box in self._kindBoxes.values():
                box.setChecked(True)
        finally:
            self._building = False

    # -- controls follow the mesh ------------------------------------------------ #

    def _fitControls(self) -> None:
        source = self._source
        self._building = True
        try:
            # Colour by: only what the arrays can distinguish.
            wanted = self._colour.currentData()
            self._colour.clear()
            for mode, label in ed.colour_modes(source):
                self._colour.addItem(self.tr(label), mode)
            index = self._colour.findData(
                wanted if wanted is not None else 1)
            self._colour.setCurrentIndex(max(index, 0))
            # Cell types.
            while self._kindGrid.count():
                item = self._kindGrid.takeAt(0)
                if item.widget() is not None:
                    item.widget().deleteLater()
            kept = {kind: box.isChecked()
                    for kind, box in self._kindBoxes.items()}
            self._kindBoxes = {}
            for place, kind in enumerate(ed.kinds_on_screen(source)):
                box = QCheckBox(self.tr(kind))
                box.setObjectName('elementKind' + kind)
                box.setChecked(kept.get(kind, True))
                box.setToolTip(self.tr('%d in this mesh.')
                               % source.kind_counts[kind])
                box.toggled.connect(self._changed)
                self._kindBoxes[kind] = box
                self._kindGrid.addWidget(box, place // 3, place % 3)
            self._kindNote.setText(ed.polyhedra_note(source))
            self._kindNote.setVisible(bool(self._kindNote.text()))
            # Labels.
            wanted = self._labelType.currentIndex()
            self._labelType.clear()
            self._labelType.addItems(
                [self.tr(name) for name in source.label_names()])
            self._labelType.setCurrentIndex(max(wanted, 0))
            self._applyEngineVisibility()
        finally:
            self._building = False

    def _applyEngineVisibility(self) -> None:
        """Items the mesh on screen cannot use are hidden; so are the frames
        that are left with nothing."""
        source = self._source
        gmsh = source is not None and source.kind == ed.GMSH
        self._gmshFrame.setVisible(gmsh)
        has_lines = source is not None and bool(
            source.kind_counts.get('Lines'))
        self._flag['lines'].setVisible(has_lines)
        hidden = set() if has_lines else {self._flag['lines']}
        for grid, boxes in self._tickGrids:
            self._reflowTicks(grid, boxes, hidden)
        # Plan 42 SG12. The Section tool offers its curves-and-points switch
        # while a mesh with line elements is on screen.
        offer = getattr(getattr(self, '_cutTool', None),
                        'setCurvesOffered', None)
        if callable(offer):
            offer(has_lines)
        self._kindFrame.setVisible(source is not None)
        self._kindLabel.setVisible(source is not None)

    # -- options ------------------------------------------------------------------ #

    def options(self) -> sd.DisplayOptions:
        return self._options

    def collectOptions(self) -> sd.DisplayOptions:
        flags = {name: box.isChecked() for name, box in self._flag.items()}
        mode = self._colour.currentData()
        # Fields no control holds (``label_kinds``) keep the value they have.
        return self._options.with_(
            kinds=tuple(kind for kind, box in self._kindBoxes.items()
                        if box.isChecked()),
            explode=self._shrink.value(), point_size=self._nodeSize.value(),
            line_width=self._lineWidth.value(),
            point_type=self._nodeStyle.currentIndex(),
            colour_mode=int(mode if mode is not None else 1),
            label_type=max(self._labelType.currentIndex(), 0),
            label_sampling=int(self._sampling.value()),
            normals=self._normals.value(), tangents=self._tangents.value(),
            num_sub_edges=int(self._subEdges.value()),
            light_lines=int(self._lightLines.currentData() or 0),
            **flags)

    def _changed(self, *_args) -> None:
        if self._building or self._source is None:
            return
        self._draw()

    def _draw(self) -> dict:
        try:
            options = self.collectOptions()
            options.validate()
        except ValueError as error:
            self._say(str(error))
            return {}
        self._options = options
        self._pulled = False
        view = self._mesh_view
        view.options = options
        if self._drawing is not None:
            self._drawing.take_display_options(options)
            view.settings = self._drawing
        gmsh = self._source.kind == ed.GMSH
        view.hidden = set(self._hidden) if gmsh else set()
        self._applySection(view, draw=False)                    # DP-8784
        report = view.showSource(self._source)
        self._showLegend()
        said = self.tr('%(cells)d elements drawn.') % report
        if options.node_labels and report.get('cells') \
                and not report.get('node_labels'):
            said += ' ' + self.tr('Its nodes have no numbers to show: only '
                                  'the patches of this mesh are loaded.')
        self._say(said)
        self._fadeFullMesh()
        self.changed.emit()
        return report

    # -- the Gmsh display options (Plan 48 GM11a) ------------------------------ #

    def setDrawingSettings(self, settings) -> dict:
        """Draw by *settings* (:class:`sd.GmshDisplaySettings`, or ``None``
        for the plain look): the values the Drawing tab and the local API
        hold.  The controls here follow it (:meth:`syncFromSettings`)."""
        self._drawing = settings
        if settings is None:
            if self._mesh_view is not None:
                self._mesh_view.settings = None
            return self._redrawNow()
        return self.syncFromSettings()

    def drawingSettings(self):
        return self._drawing

    def syncFromSettings(self) -> dict:
        """Take the 24 options the Elements controls hold from the settings
        (the Drawing tab or the API may have changed them) and draw."""
        if self._drawing is None:
            return {}
        if self._source is None:
            return {}
        from foammesh.rendering.gmsh_mesh_view import options_of

        merged = options_of(self._drawing, self.collectOptions())
        self._building = True
        try:
            for name, box in self._flag.items():
                box.setChecked(bool(getattr(merged, name)))
            for kind, box in self._kindBoxes.items():
                box.setChecked(kind in merged.kinds)
            self._shrink.setValue(merged.explode)
            self._nodeSize.setValue(merged.point_size)
            self._lineWidth.setValue(merged.line_width)
            self._nodeStyle.setCurrentIndex(int(merged.point_type))
            index = self._colour.findData(int(merged.colour_mode))
            if index >= 0:
                self._colour.setCurrentIndex(index)
            self._labelType.setCurrentIndex(int(merged.label_type))
            self._sampling.setValue(int(merged.label_sampling))
            self._normals.setValue(merged.normals)
            self._tangents.setValue(merged.tangents)
            self._subEdges.setValue(int(merged.num_sub_edges))
            index = self._lightLines.findData(int(merged.light_lines))
            if index >= 0:
                self._lightLines.setCurrentIndex(index)
        finally:
            self._building = False
        self._options = merged
        return self._draw()

    # -- the one categorical legend --------------------------------------------- #

    def legendRows(self) -> list:
        if self._source is None:
            return []
        rows = ed.legend_rows(self._source, self._options.colour_mode)
        view = self._mesh_view
        if self._drawing is not None and view is not None and view.loaded:
            # The legend is in the colours the view draws (the carousel table
            # and the element-type colours of the Gmsh options).
            colours = view.legend_colours(self._options.colour_mode)
            rows = [(label, colour)
                    for (label, _old), colour in zip(rows, colours)]
        return rows

    def _showLegend(self) -> None:
        self._dropLegend()
        rows = self.legendRows()
        if not rows or self._legendSink is None:
            return
        from vtkmodules.vtkCommonCore import vtkLookupTable
        from vtkmodules.vtkRenderingAnnotation import vtkScalarBarActor

        table = vtkLookupTable()
        table.IndexedLookupOn()
        table.SetNumberOfTableValues(len(rows))
        for index, (label, (red, green, blue)) in enumerate(rows):
            table.SetTableValue(index, red / 255.0, green / 255.0,
                                blue / 255.0, 1.0)
            table.SetAnnotation(index, label)
        bar = vtkScalarBarActor()
        bar.SetObjectName(LEGEND_KEY)
        bar.SetLookupTable(table)
        bar.SetTitle(self._colour.currentText())
        bar.SetNumberOfLabels(0)
        bar.DrawAnnotationsOn()
        # DP-8267. The names go to the side the numbers of a scale are not on,
        # and that was left of the bar, outside the window.
        bar.SetTextPositionToPrecedeScalarBar()
        bar.UnconstrainedFontSizeOn()
        bar.SetBarRatio(0.2)
        bar.SetTitleRatio(0.1)
        bar.SetWidth(0.2)
        bar.SetHeight(0.45)
        from foammesh.app import app

        if getattr(app.themeManager, 'tokens', None) is not None:
            from foammesh.view.theming.vtk_theme import apply_scalar_bar_theme
            apply_scalar_bar_theme(bar, app.themeManager.tokens)
        bar.namedFirst = ed.rows_seen_first(self._source, self._options)
        self._legend = bar
        self._legendSink[0](LEGEND_KEY, bar)

    def _dropLegend(self) -> None:
        if self._legend is not None and self._legendSink is not None:
            self._legendSink[1](LEGEND_KEY)
        self._legend = None
