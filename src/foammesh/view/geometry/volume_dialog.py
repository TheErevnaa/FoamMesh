#!/usr/bin/env python
# -*- coding: utf-8 -*-

import qasync
from PySide6.QtWidgets import (QDialog, QFormLayout, QHBoxLayout, QLabel,  # noqa: F401
                               QMessageBox, QVBoxLayout, QWidget)
from PySide6.QtCore import QEvent, QTimer

from foammesh.support.simple_db.simple_schema import ValidationError
from foammesh.core import display_unit
from foammesh.core.geometry import shape_rules
from foammesh.core.geometry.rows import add_primitive_surfaces
from foammesh.core.facade.errors import FacadeError
from foammesh.support.weak_slot import weak_slot
from foammesh.view import inline_error
from foammesh.view.widgets.commit_guard import (CONFLICT_ERRORS, busy_refusal,
                                                commit_guard, conflict_message)
from widgets.async_message_box import AsyncMessageBox
from widgets.radio_group import RadioGroup

from foammesh.app import app
from foammesh.db.configurations_schema import Shape, GeometryType, CFDType
from foammesh.rendering.vtk_loader import (hexPolyData, cylinderPolyData, spherePolyData, polyDataToActor,
                                           planePolyData, diskPolyData, openPlatePolyData)
from foammesh.view.theming.metrics import size_stack_to_current_page, unit_cell
from foammesh.view.theming.vtk_theme import rgb
from .geometry import RESERVED_NAMES
from .move_rows import CancelStopsTheWork, move_rows
from .open_surface_page import LENGTH_DECIMALS, LengthMemory, OpenSurfacePage
from foammesh.view.widgets.limited_inputs import LimitedNumber, VectorRow
from .transform_widget import TransformWidget
from .volume_dialog_ui import Ui_VolumeDialog


BASE_NAMES = {
    Shape.HEX:      'Hex_',
    Shape.CYLINDER: 'Cylinder_',
    Shape.SPHERE:   'Sphere_',
    Shape.HEX6:     'Hex6_',
    # Plan 31. OpenFOAM 13's three open searchable surfaces. They are volume
    # *rows* like the others -- one row, one geometry entry, one child surface
    # -- but the surface they describe encloses nothing, which is why the
    # writer sends them to refinementSurfaces and not to refinementRegions.
    Shape.PLANE:    'Plane_',
    Shape.DISK:     'Disk_',
    Shape.PLATE:    'Plate_',
}

#: The shapes served by ``OpenSurfacePage`` rather than by a Designer page.
OPEN_SURFACE_SHAPES = (Shape.PLANE, Shape.DISK, Shape.PLATE)


def showStackPage(stack, page):
    for i in range(stack.count()):
        widget = stack.widget(i)
        if widget.objectName() == page:
            stack.setCurrentIndex(i)

    size_stack_to_current_page(stack)


def start_values(shape, bounds) -> dict:
    """``{stored path: text}`` a new *shape* starts with beside the model.

    DP-9112. The schema's box from 0,0,0 to 1,1,1 m and radius 1 m stood on
    every model, a 12 cm one as on a building. *bounds* is ``(xmin, xmax,
    ymin, ymax, zmin, zmax)``; the shape holds the model with a margin.
    """
    if not bounds:
        return {}
    low, high = bounds[0::2], bounds[1::2]
    spans = [hi - lo for lo, hi in zip(low, high)]
    largest = max(spans)
    if not largest > 0:
        return {}
    centre = [(lo + hi) / 2 for lo, hi in zip(low, high)]

    def text(value):
        return f'{value:.6g}'

    def place(key, point):
        return {f'{key}/{axis}': text(value)
                for axis, value in zip('xyz', point)}

    pad = .1 * largest
    if shape == Shape.HEX:
        return {**place('point1', [lo - pad for lo in low]),
                **place('point2', [hi + pad for hi in high])}
    if shape == Shape.SPHERE:
        radius = .55 * sum(span * span for span in spans) ** .5
        return {**place('point1', centre), 'radius': text(radius)}
    if shape == Shape.CYLINDER:
        along = spans.index(largest)
        ends = [list(centre), list(centre)]
        ends[0][along] = low[along] - pad
        ends[1][along] = high[along] + pad
        across = sum(span * span for axis, span in enumerate(spans)
                     if axis != along) ** .5
        return {**place('point1', ends[0]), **place('point2', ends[1]),
                'radius': text(max(.55 * across, pad))}
    return {}


class VolumeDialog(CancelStopsTheWork, QDialog):
    _cfdTypes = {
        'none': CFDType.NONE.value,
        'cellZone': CFDType.CELL_ZONE.value
    }

    def __init__(self, parent, renderingView):
        super().__init__(parent)
        self._ui = Ui_VolumeDialog()
        self._ui.setupUi(self)

        self._renderingView = renderingView
        self._typeRadios = None

        self._transformWidget = TransformWidget(self)

        self._gId = None
        #: The name the volume has; '' or None for a new one.
        self._givenName = None
        self._shape = None
        #: Plan 31. Shape -> the ``OpenSurfacePage`` built for it, created on
        #: first use so a dialog opened for a hex builds nothing extra.
        self._openSurfacePages = {}

        self._dbElement = None
        self._creationMode = True

        self._sources = None
        self._actors = []

        self._editable = True
        self._transformed = False
        #: OK moved the body: every row and drawn surface is read again.
        self.geometryMoved = False

        self._ui.dialogContent.layout().addWidget(self._transformWidget)

        #: DP-6614. Lengths shown in the display unit, stored in metres.
        self._lengths = LengthMemory()
        self._buildShapePages()
        # DP-9070. The rule is judged while typing: a good value typed over a
        # wrong one left the sentence and a grey OK until another box was
        # clicked.
        for box in self.findChildren(LimitedNumber):
            box.setKeyboardTracking(True)
        self._typeOnOneRow()
        # DP-6614. OK is the dialog's primary button; Preview is an ordinary
        # one (it used to take the default and be drawn as the main action).
        self._ui.preview.setAutoDefault(False)
        self._ui.preview.setDefault(False)
        self._ui.ok.setAutoDefault(True)
        self._ui.ok.setDefault(True)

        self._connectSignalsSlots()
        if app.themeManager is not None:
            app.themeManager.themeChanged.connect(self._applyTheme)

    def _applyTheme(self, _name):
        if app.themeManager is None or app.themeManager.tokens is None:
            return
        colour = rgb(app.themeManager.tokens.value('accent.default'))
        for actor in self._actors:
            actor.GetProperty().SetEdgeColor(*colour)
        self._renderingView.refresh()

    def gId(self):
        return self._gId

    def isForCreation(self):
        return self._creationMode

    def setupForAdding(self, shape):
        self.setWindowTitle(self.tr('Add volume'))

        self._creationMode = True
        self._gId = None
        self._givenName = None
        self._sources = {}
        self._dbElement = app.facadeClient.checkout().newElement('geometry')
        self._shape = shape

        self._dbElement.setValue('shape', shape)
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)

        for path, value in start_values(shape, model_bounds()).items():
            self._dbElement.setValue(path, value)          # DP-9112
        if shape == Shape.PLATE:
            # DP-6591. Every volume row starts with point2 = (1, 1, 1), which
            # is no plate span (OpenFOAM wants two positive entries and one
            # zero), so Add > Plate failed its own preview on open. A plate
            # starts as a 1 x 1 square facing +Z.
            for axis, value in zip('xyz', ('1', '1', '0')):
                self._dbElement.setValue(f'point2/{axis}', value)

        self._transformWidget.hide()

        self._load()
        # DP-6591. Draw on open only what can be drawn; an invalid value is
        # said under its field and nothing pops up.
        if not self._problem():
            self._previewCustomVolume()

        self.adjustSize()

    def setupForEdit(self, gId, sources):
        self.setWindowTitle(self.tr('Edit volume'))

        self._creationMode = False
        self._gId = gId
        self._sources = sources
        self._dbElement = app.facadeClient.checkout(f'geometry/{gId}')
        self._shape = Shape(self._dbElement.getValue('shape'))
        self._givenName = str(self._dbElement.getValue('name') or '')

        self._load()

        self.adjustSize()

    def disableEdit(self):
        self._ui.dialogContent.setEnabled(False)
        self._ui.ok.hide()
        self._ui.cancel.setText(self.tr('Close'))
        self._editable = False

    def showLockedNote(self, text, unlock=None):
        """DP-6733. Say why the editor is read-only, and offer the unlock."""
        from .locked_note import show_locked_note
        return show_locked_note(self, self._ui.verticalLayout_6, text, unlock)

    def event(self, ev):
        if ev.type() == QEvent.Type.LayoutRequest:
            QTimer.singleShot(0, self, weak_slot(self._adjustLater))

        return super().event(ev)

    def _adjustLater(self):
        # The rule under a field shows and hides, which asks for a layout
        # pass.
        self.adjustSize()

    def done(self, result):
        for actor in self._actors:
            self._renderingView.removeActor(actor)

        self._renderingView.refresh()

        super().done(result)

    def _connectSignalsSlots(self):
        self._transformWidget.transformed.connect(self._onTransformed)
        self._ui.preview.clicked.connect(self._previewCustomVolume)
        self._ui.ok.clicked.connect(self._accept)
        self._ui.cancel.clicked.connect(self.close)

    def _load(self):
        name = self._dbElement.getValue('name')
        if not name:
            baseName = BASE_NAMES[self._shape]
            name = f"{baseName}{app.facadeClient.checkout().getUniqueSeq('geometry', 'name', baseName, 1)}"

        self._ui.name.setText(name)

        self._typeRadios = RadioGroup(self._ui.typeRadios)
        self._typeRadios.setObjectMap(self._cfdTypes, self._dbElement.getValue('cfdType'))

        if self._shape == Shape.TRI_SURFACE_MESH:
            self._ui.geometryStack.hide()
            self._ui.preview.hide()
            if self._editable:
                self._displayPreview()
                self._transformWidget.setMeshes(self._sources)
            else:
                self._transformWidget.hide()
        else:
            self._ui.preview.setVisible(self._editable)
            self._transformWidget.hide()

            if self._shape == Shape.HEX or self._shape == Shape.HEX6:
                self._loadHexPage()
            elif self._shape == Shape.SPHERE:
                self._loadSpherePage()
            elif self._shape == Shape.CYLINDER:
                self._loadCylinderpage()
            elif self._shape in OPEN_SURFACE_SHAPES:
                self._loadOpenSurfacePage()
                self._forbidCellZone()
            self._refreshValidity()

    def _forbidCellZone(self):
        """An open surface cannot become a cell zone, so do not offer it.

        Plan 31. A cell zone is "the cells inside this shape", and OpenFOAM
        answers that question with ``hasVolumeType()`` -- which ``plane``,
        ``disk`` and ``plate`` all answer no to. Leaving the radio enabled
        would let a user ask for a zone that the case can never produce, and
        they would only find out when the meshing run came back without it.
        """
        self._ui.cellZone.setEnabled(False)
        self._ui.cellZone.setToolTip(
            self.tr('A plane, disk or plate encloses nothing, so there are no '
                    'cells inside it to collect into a zone. Use a hex, '
                    'sphere, cylinder or closed surface for a cell zone.'))
        self._ui.none.setChecked(True)

    def _openSurfacePage(self):
        """The stack page for the current open surface, built once.

        Plan 31. The page is added to the same ``geometryStack`` the Designer
        pages live in, so ``showStackPage`` and everything else in this dialog
        goes on working the way it did -- there is one stack, not two.
        """
        page = self._openSurfacePages.get(self._shape)
        if page is None:
            page = OpenSurfacePage(self._shape, self._ui.geometryStack)
            page.changed.connect(self._refreshValidity)
            self._ui.geometryStack.addWidget(page)
            self._openSurfacePages[self._shape] = page
        return page

    def _loadOpenSurfacePage(self):
        page = self._openSurfacePage()
        page.setValues(self._dbElement.getVector('point1'),
                       self._dbElement.getVector('point2'),
                       self._dbElement.getValue('radius'))
        showStackPage(self._ui.geometryStack, self._shape.value)

    def _loadHexPage(self):
        showStackPage(self._ui.geometryStack, 'hex')
        for box, value in zip(self._hexMin.boxes + self._hexMax.boxes,
                              tuple(self._dbElement.getVector('point1'))
                              + tuple(self._dbElement.getVector('point2'))):
            self._lengths.load(box, value)

    def _loadSpherePage(self):
        showStackPage(self._ui.geometryStack, 'sphere')
        for box, value in zip(self._sphereCentre.boxes,
                              self._dbElement.getVector('point1')):
            self._lengths.load(box, value)
        self._lengths.load(self._ui.sphereRadius, self._dbElement.getValue('radius'))

    def _loadCylinderpage(self):
        showStackPage(self._ui.geometryStack, 'cylinder')
        for box, value in zip(self._axis1.boxes + self._axis2.boxes,
                              tuple(self._dbElement.getVector('point1'))
                              + tuple(self._dbElement.getVector('point2'))):
            self._lengths.load(box, value)
        self._lengths.load(self._ui.outerRadius, self._dbElement.getValue('radius'))
        # LY13-D3 (A-088a): Inner radius is the bore, 0 = solid. Its maximum
        # follows the outer radius; a stored bore that is not inside the
        # outer radius is shown as stored and refused under the field.
        try:
            inner = float(self._dbElement.getValue('innerRadius') or 0)
        except (KeyError, TypeError, ValueError):
            inner = 0.0
        self._ui.innerRadius.setMaximum(
            max(self._ui.outerRadius.value(), display_unit.to_display(inner)))
        self._lengths.load(self._ui.innerRadius,
                           self._dbElement.getValue('innerRadius') or '0')

    def _annulusError(self):
        """Why the Inner / Outer radius pair is unusable, or ``None``."""
        # Dialog review API parity: the words are shape_rules', which the
        # geometry.items routes refuse with too.
        return shape_rules.annulus_problem(self._ui.innerRadius.value(),
                                           self._ui.outerRadius.value()) or None

    # -- DP-6614: the limited fields ---------------------------------------- #

    def _buildShapePages(self):
        """Hex, sphere and cylinder as flat rows of limited number boxes.

        DP-6614 (dialog review 2026-12-04). The Designer pages were group
        boxes of free-text edits, checked only at OK with "Invalid
        coordinates.", and the cylinder showed the outer radius twice (R and
        Outer R). The pages are rebuilt here in the Plane / Disk row style:
        one note, then one row per point, in the display unit. The boxes
        keep the Designer object names (``minX`` .. ``innerRadius``) and
        replace the attributes on ``self._ui``.
        """
        stack = self._ui.geometryStack
        for old in (self._ui.hex, self._ui.sphere, self._ui.cylinder):
            stack.removeWidget(old)
            old.setObjectName(old.objectName() + 'Designer')
            old.hide()
        unit = self._lengths.unit()
        self._shapeProblems = {}

        def page(name, note):
            widget = QWidget(stack)
            widget.setObjectName(name)
            layout = QVBoxLayout(widget)
            layout.setContentsMargins(0, 0, 0, 0)
            text = QLabel(note, widget)
            text.setObjectName(f'{name}Note')
            text.setWordWrap(True)
            layout.addWidget(text)
            form = QFormLayout()
            layout.addLayout(form)
            problem = QLabel(widget)
            problem.setObjectName(f'{name}Problem')
            problem.setWordWrap(True)
            problem.setProperty('foammeshStatus', 'error')
            problem.hide()
            layout.addWidget(problem)
            self._shapeProblems[name] = problem
            stack.addWidget(widget)
            return widget, form

        def vector(form, label, names):
            row = VectorRow(form.parentWidget(), unit=unit,
                            decimals=LENGTH_DECIMALS, grows=True)
            for box, name in zip(row.boxes, names):
                box.setObjectName(name)
                box.setAccessibleName(f'{label} {name[-1]}')
                setattr(self._ui, name, box)
            row.valueChanged.connect(self._refreshValidity)
            form.addRow(label, row)
            return row

        def length(form, label, name, *, positive):
            # DP-9126. A radius of 0 or below stays as typed and is refused
            # below; a least value turned it into 1 nm without a word.
            box = LimitedNumber(form.parentWidget(),
                                minimum=-1e9 if positive else 0.0,
                                maximum=1e9, value=1.0,
                                decimals=LENGTH_DECIMALS, unit=unit)
            box.setObjectName(name)
            box.setAccessibleName(label)
            box.valueChanged.connect(self._refreshValidity)
            setattr(self._ui, name, box)
            form.addRow(label, unit_cell(box, unit, form.parentWidget()))
            return box

        _, form = page('hex', self.tr(
            'A box aligned with the axes, from its minimum corner to its '
            'maximum corner. The maximum must be above the minimum on X, Y '
            'and Z.'))
        self._hexMin = vector(form, self.tr('Minimum'), ('minX', 'minY', 'minZ'))
        self._hexMax = vector(form, self.tr('Maximum'), ('maxX', 'maxY', 'maxZ'))

        _, form = page('sphere', self.tr('A sphere: its centre and a radius above 0.'))
        self._sphereCentre = vector(form, self.tr('Centre'),
                                    ('centerX', 'centerY', 'centerZ'))
        length(form, self.tr('Radius'), 'sphereRadius', positive=True)

        _, form = page('cylinder', self.tr(
            'A cylinder between two points on its axis. An inner radius above '
            '0 makes it a pipe wall; 0 is a solid cylinder.'))
        self._axis1 = vector(form, self.tr('Axis point 1'),
                             ('axis1X', 'axis1Y', 'axis1Z'))
        self._axis2 = vector(form, self.tr('Axis point 2'),
                             ('axis2X', 'axis2Y', 'axis2Z'))
        length(form, self.tr('Outer radius'), 'outerRadius', positive=True)
        length(form, self.tr('Inner radius'), 'innerRadius', positive=False)
        self._ui.innerRadius.setToolTip(self.tr(
            'From 0 (a solid cylinder) up to just below the outer radius'))
        # One number, one box: R and Outer R were the same stored `radius`.
        self._ui.cylinderRadius = self._ui.outerRadius
        self._ui.singleRadius = None
        self._ui.annulusRadius = None
        self._ui.outerRadius.valueChanged.connect(self._outerChanged)

    def _outerChanged(self, outer):
        # The bore's maximum follows the outer radius.
        self._ui.innerRadius.setMaximum(max(0.0, float(outer)))

    def _typeOnOneRow(self):
        """DP-6614 / DP-6626. None and Cell zone on one row, beside "Type"."""
        row = QWidget(self._ui.widget_5)
        row.setObjectName('typeRow')
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        for radio in (self._ui.none, self._ui.cellZone):
            radio.setParent(row)
            layout.addWidget(radio)
        self._ui.cellZone.setText(self.tr('Cell zone'))
        layout.addStretch(1)
        self._ui.formLayout_3.addRow(self.tr('Type'), row)
        self._ui.typeGroup.hide()

    def _problem(self):
        """The rule the shape's values break, in words, or ``''``."""
        shape = self._shape
        if shape in (Shape.HEX, Shape.HEX6):
            # Dialog review API parity: every sentence here is shape_rules',
            # which geometry.items.create / .patch refuse with as well.
            problem = shape_rules.hex_problem(self._hexMin.value(),
                                              self._hexMax.value())
            if problem:
                return problem
        elif shape == Shape.SPHERE:
            stored = self._lengths.clipped(self._ui.sphereRadius)
            if stored is None and self._ui.sphereRadius.value() <= 0:
                stored = f'{self._ui.sphereRadius.value():g}'
            if stored is not None:
                return shape_rules.radius_problem(stored)
        elif shape == Shape.CYLINDER:
            stored = self._lengths.clipped(self._ui.outerRadius)
            if stored is None and self._ui.outerRadius.value() <= 0:
                stored = f'{self._ui.outerRadius.value():g}'
            if stored is not None:
                return shape_rules.radius_problem(stored, outer=True)
            problem = shape_rules.axis_points_problem(self._axis1.value(),
                                                      self._axis2.value())
            if problem:
                return problem
            if (message := self._annulusError()):
                return message
        elif shape in OPEN_SURFACE_SHAPES and self._shape in self._openSurfacePages:
            return self._openSurfacePage().problem()
        return ''

    def _refreshValidity(self, *_):
        """Say the broken rule under the fields; OK and Preview grey on it."""
        if self._shape is None or self._shape == Shape.TRI_SURFACE_MESH:
            self._ui.ok.setEnabled(True)
            self._ui.preview.setEnabled(True)
            return
        text = self._problem()
        label = self._shapeProblems.get(
            'hex' if self._shape == Shape.HEX6 else self._shape.value)
        if label is not None:
            label.setText(text)
            label.setVisible(bool(text))
        self._ui.ok.setEnabled(not text)
        self._ui.preview.setEnabled(not text)

    def _nameProblem(self, name: str) -> str:
        """Why *name* cannot be given to the volume, or ``''``.

        DP-7985. The name the body has is not given now, so it is no reason
        to refuse another change: an import calls bodies "Part 1 solid 1".
        """
        if name == self._givenName:
            return ''
        if name in RESERVED_NAMES:
            return self.tr('"{0}" is an invalid geometry name.').format(name)
        if ' ' in name:
            return self.tr('Geometry name cannot contain spaces.')
        if app.facadeClient.checkout().getKeys(
                'geometry', lambda i, e: e['name'] == name and i != self._gId):
            return self.tr('Geometry "{0}" already exists.').format(name)
        return ''

    async def _updateElement(self):
        name = self._ui.name.text()
        if problem := self._nameProblem(name):
            inline_error.show(self, problem)
            return False

        self._dbElement.setValue('gType', GeometryType.VOLUME.value)
        self._dbElement.setValue('name', name)
        self._dbElement.setValue('cfdType', self._typeRadios.value())

        if self._shape == Shape.HEX or self._shape == Shape.HEX6:
            return self._updateHexData()
        elif self._shape == Shape.SPHERE:
            return self._updateSphereData()
        elif self._shape == Shape.CYLINDER:
            return self._updateCylinderData()
        elif self._shape in OPEN_SURFACE_SHAPES:
            return self._updateOpenSurfaceData()

        return True

    async def _renameBody(self):
        """DP-9506. A new name goes to all that is named after the body, as
        with Rename in the menu."""
        client, name = app.facadeClient, self._ui.name.text().strip()
        stored = client.checkout().getElement('geometry', self._gId)
        if stored.value('name') == name:
            return
        await client.run('geometry.rename',
                         {'geometry_id': str(self._gId), 'name': name})
        self._dbElement = client.checkout(f'geometry/{self._gId}')
        await self._updateElement()

    async def _moveGeometry(self):
        """Move the body everywhere it is stored (DP-6097, DP-6998).

        ``geometry.transform`` moves the body's surfaces, and no other body of
        the same file, in what is drawn, in the triangles snappyHexMesh reads
        and in the CAD solid Gmsh reads, with the points kept inside the body.
        A body that is joined to one that would stay moves with the whole
        model or not at all: ``False`` when the user wants neither.
        """
        operations = self._transformWidget.operations()
        if not self._transformed or not operations:
            return True
        if not await move_rows(self, [str(self._gId)], operations):
            return False
        self.geometryMoved = True
        self._transformed = False
        # A second OK, after a refused commit, must not move it again.
        self._transformWidget.setMeshes(self._sources)
        self._dbElement = app.facadeClient.checkout(f'geometry/{self._gId}')
        await self._updateElement()
        return True

    def _refuse(self):
        """``False`` with the rule said under the field, when one is broken."""
        if (message := self._problem()):
            self._refreshValidity()
            return message
        return None

    def _updateHexData(self):
        if self._refuse():
            return False

        # The labels are literal, one per call, so the refusal census
        # (DP-182) reads every name a refusal can use.
        self._dbElement.setValue('point1/x', self._lengths.text(self._hexMin.boxes[0]),
                                 self.tr('Minimum X'))
        self._dbElement.setValue('point1/y', self._lengths.text(self._hexMin.boxes[1]),
                                 self.tr('Minimum Y'))
        self._dbElement.setValue('point1/z', self._lengths.text(self._hexMin.boxes[2]),
                                 self.tr('Minimum Z'))
        self._dbElement.setValue('point2/x', self._lengths.text(self._hexMax.boxes[0]),
                                 self.tr('Maximum X'))
        self._dbElement.setValue('point2/y', self._lengths.text(self._hexMax.boxes[1]),
                                 self.tr('Maximum Y'))
        self._dbElement.setValue('point2/z', self._lengths.text(self._hexMax.boxes[2]),
                                 self.tr('Maximum Z'))

        return True

    def _updateCylinderData(self):
        if (message := self._refuse()):
            inline_error.show(self, message)
            return False
        self._dbElement.setValue('point1/x', self._lengths.text(self._axis1.boxes[0]),
                                 self.tr('Axis point 1 X'))
        self._dbElement.setValue('point1/y', self._lengths.text(self._axis1.boxes[1]),
                                 self.tr('Axis point 1 Y'))
        self._dbElement.setValue('point1/z', self._lengths.text(self._axis1.boxes[2]),
                                 self.tr('Axis point 1 Z'))
        self._dbElement.setValue('point2/x', self._lengths.text(self._axis2.boxes[0]),
                                 self.tr('Axis point 2 X'))
        self._dbElement.setValue('point2/y', self._lengths.text(self._axis2.boxes[1]),
                                 self.tr('Axis point 2 Y'))
        self._dbElement.setValue('point2/z', self._lengths.text(self._axis2.boxes[2]),
                                 self.tr('Axis point 2 Z'))
        self._dbElement.setValue('radius', self._lengths.text(self._ui.outerRadius),
                                 self.tr('radius'))
        self._dbElement.setValue('innerRadius', self._lengths.text(self._ui.innerRadius),
                                 self.tr('Inner radius'))

        return True

    def _updateOpenSurfaceData(self):
        """Store the two vectors -- and, for a disk, the radius.

        Plan 31. The same ``point1``/``point2`` pair the box and the cylinder
        already use: for a plane it is point and normal, for a disk origin and
        normal, for a plate origin and span. The writer knows which is which
        from the shape, so nothing has to be stored twice.
        """
        page = self._openSurfacePage()
        if page.problem():
            self._refreshValidity()
            return False
        # Each noun is translated on its own and the axis letter appended
        # afterwards. Translating the composed f-string made the lookup key
        # change with the shape, so no key was ever the one in the catalogue.
        first, second, third = (self.tr('Point'), self.tr('Normal'), None)
        if self._shape == Shape.DISK:
            first, second, third = self.tr('Origin'), self.tr('Normal'), self.tr('Radius')
        elif self._shape == Shape.PLATE:
            first, second = self.tr('Origin'), self.tr('Span')

        for axis, value in zip('xyz', page.first()):
            self._dbElement.setValue(f'point1/{axis}', value,
                                     f'{first} {axis.upper()}')
        for axis, value in zip('xyz', page.second()):
            self._dbElement.setValue(f'point2/{axis}', value,
                                     f'{second} {axis.upper()}')
        if third is not None:
            self._dbElement.setValue('radius', page.radius(), third)

        return True

    def _updateSphereData(self):
        if self._refuse():
            return False
        self._dbElement.setValue('point1/x', self._lengths.text(self._sphereCentre.boxes[0]),
                                 self.tr('Centre X'))
        self._dbElement.setValue('point1/y', self._lengths.text(self._sphereCentre.boxes[1]),
                                 self.tr('Centre Y'))
        self._dbElement.setValue('point1/z', self._lengths.text(self._sphereCentre.boxes[2]),
                                 self.tr('Centre Z'))
        self._dbElement.setValue('radius', self._lengths.text(self._ui.sphereRadius),
                                 self.tr('Radius'))

        return True

    def _onTransformed(self):
        self._transformed = True
        self._sources = self._transformWidget.meshes()
        self._displayPreview()

    @qasync.asyncSlot()
    async def _previewCustomVolume(self):
        polyData = None
        try:
            if self._shape == Shape.HEX or self._shape == Shape.HEX6:
                if points := self._validateHex():
                    polyData = hexPolyData(*points)
            elif self._shape == Shape.CYLINDER:
                if not self._problem():
                    polyData = cylinderPolyData(
                        tuple(self._lengths.metres(b) for b in self._axis1.boxes),
                        tuple(self._lengths.metres(b) for b in self._axis2.boxes),
                        self._lengths.metres(self._ui.outerRadius),
                        self._lengths.metres(self._ui.innerRadius))
            elif self._shape == Shape.SPHERE:
                if not self._problem():
                    polyData = spherePolyData(
                        tuple(self._lengths.metres(b) for b in self._sphereCentre.boxes),
                        self._lengths.metres(self._ui.sphereRadius))
            elif self._shape in OPEN_SURFACE_SHAPES:
                polyData = self._openSurfacePolyData()
        except ValueError:
            pass

        if polyData:
            self._sources = {self._gId: polyData}
        else:
            # DP-6591. No "Preview failed / Invalid coordinates." pop-up: the
            # field at fault and its rule are said under the fields.
            self._sources.clear()
            self._refreshValidity()

        self._displayPreview()

    @qasync.asyncSlot()
    async def _accept(self):
        busy = busy_refusal()
        if busy:
            inline_error.show(self, busy)
            return
        # One click, one commit: the write queue may hold this for
        # seconds on a cold machine, and a second OK in that window
        # submitted the same element twice.
        with commit_guard(self._ui.ok):
            # DP-7606. A step typed and not applied is a change too.
            if not self._transformWidget.applyTyped():
                return
            try:
                if not await self._updateElement():
                    return

                if self._creationMode:
                    db = app.facadeClient.checkout()
                    self._gId = db.addElement('geometry', self._dbElement)

                    name = self._ui.name.text()
                    # DP-7285. The same surfaces a shape made over the API gets.
                    add_primitive_surfaces(db, self._gId, name, self._shape)

                    await app.facadeClient.commit_working_copy(db, action='add volume')
                    # DP-16. Another copy may have taken this key first, in
                    # which case the commit renumbered the volume and its
                    # plates rather than refusing them. The dialog's own id
                    # has to follow, or it names a different volume.
                    self._gId = db.remappedKey('geometry', self._gId)
                else:
                    # DP-7864. The move and the edit are one press of OK.
                    async with self.workOfOk() as mark:
                        if not await self._moveGeometry():
                            return
                        await self._renameBody()
                        await app.facadeClient.commit_working_copy(
                            self._dbElement, action='edit volume', since=mark)
                    if self.stopAsked:
                        return

                super().accept()
            except CONFLICT_ERRORS as error:
                # Stay open: the user's entries are still here, and the only
                # thing that changed is what the case looked like underneath.
                await AsyncMessageBox().warning(
                    self, self.tr('Case changed'), self.tr(conflict_message(error)))
            except ValidationError as e:
                inline_error.show(self, e.toMessage())
            except FacadeError as error:
                # DP-2810. A locked step (TaskLockedError) or any other facade
                # refusal used to escape to the event loop's error handler:
                # OK did nothing, the dialog stayed open and nothing said
                # why. MEASURED live 2026-10-20 on a meshed Gmsh case: "Describe
                # geometry is locked ..." reached only the log. The dialog
                # stays open with the entries kept and says the reason.
                inline_error.show(self, self.tr('Not saved: {0}').format(error))

    def _openSurfacePolyData(self):
        """What the preview draws for a plane, a disk or a plate.

        Plan 31. A plane has no edges, so what is drawn is a square marking
        where it sits and which way it faces; a plate that OpenFOAM would
        refuse -- a span without exactly two non-zero entries -- draws nothing,
        which is the dialog's existing way of saying the numbers are wrong.
        """
        page = self._openSurfacePage()
        vectors = page.vectors()
        if vectors is None or page.problem():
            return None
        first, second = vectors
        if self._shape == Shape.PLANE:
            return planePolyData(first, second, self._planePreviewExtent(first))
        if self._shape == Shape.PLATE:
            return openPlatePolyData(first, second)
        try:
            radius = float(self._openSurfacePage().radius())
        except (TypeError, ValueError):
            return None
        return diskPolyData(first, second, radius)

    @staticmethod
    def _planePreviewExtent(point):
        """How big to draw the stand-in square for an unbounded plane.

        There is no right answer -- the surface is infinite -- so the square
        is sized off how far from the origin the user put it, which keeps it
        visible at whatever scale the model is in rather than vanishing on a
        millimetre part or filling the view on a kilometre one.
        """
        distance = max(abs(component) for component in point)
        return max(distance, 1.0)

    def _validateHex(self):
        point1 = tuple(self._lengths.metres(box) for box in self._hexMin.boxes)
        point2 = tuple(self._lengths.metres(box) for box in self._hexMax.boxes)

        minX, minY, minZ = point1
        maxX, maxY, maxZ = point2
        if not (minX < maxX and minY < maxY and minZ < maxZ):
            return None

        return point1, point2

    def _displayPreview(self):
        for actor in self._actors:
            self._renderingView.removeActor(actor)

        self._actors.clear()

        for polyData in self._sources.values():
            actor = polyDataToActor(polyData)
            self._transformWidget.place(actor)
            self.previewLook(actor)
            self._actors.append(actor)
            self._renderingView.addActor(actor)

        self._renderingView.refresh()

    @staticmethod
    def previewLook(actor):
        actor.GetProperty().SetRepresentationToSurface()
        actor.GetProperty().EdgeVisibilityOn()
        actor.GetProperty().SetLineWidth(1.0)
        actor.GetProperty().SetDiffuse(0.6)
        edge = (app.themeManager.tokens.value('accent.default')
                if app.themeManager is not None and app.themeManager.tokens is not None
                else '#00a6d6')
        actor.GetProperty().SetEdgeColor(*rgb(edge))
        actor.GetProperty().SetLineWidth(2)
