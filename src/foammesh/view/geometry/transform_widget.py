#!/usr/bin/env python
# -*- coding: utf-8 -*-
import qasync
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QFormLayout, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QWidget)
from vtkmodules.vtkCommonTransforms import vtkTransform
from vtkmodules.vtkFiltersGeneral import vtkTransformPolyDataFilter

from foammesh.core import display_unit
from foammesh.core.geometry import transform as core_transform
from foammesh.core.mesh.seed_work import is_large
from foammesh.view.theming.metrics import (FULL_FIGURES, plain_number,
                                           unit_cell)
from foammesh.view.widgets.limited_inputs import (DirectionPicker, LimitedNumber,
                                                  VectorRow)

from .transform_widget_ui import Ui_TransformWidget

#: The least scale factor a box takes (DP-6626): 0 flattened the geometry.
MIN_SCALE = 1e-6
AXIS_NAMES = {(1.0, 0.0, 0.0): 'X', (0.0, 1.0, 0.0): 'Y', (0.0, 0.0, 1.0): 'Z'}


def axisAngleToEulerXYZ(angleDegrees, axis):
    """XYZ Euler angles (degrees) for a rotation of *angleDegrees* about *axis*.

    The artifact store composes ``Rz @ Ry @ Rx``; this reads those three
    angles back out of the axis-angle matrix. A zero axis has no rotation.
    The arithmetic is ``core.geometry.transform``'s, which the
    ``geometry.transform`` route's axis + angle form uses as well.
    """
    return core_transform.axis_angle_to_euler_xyz(angleDegrees, axis)


class TransformWidget(QWidget):
    """Scale, rotate and move a body, one listed step at a time.

    DP-6626 (dialog review 2026-12-04). Each tab's button applied its
    transform at once and added it to the ones before, with nothing on
    screen saying what had been applied: Scale pressed twice with 2 gave 4.
    The factors were free text (0 flattened the body, a negative factor
    mirrored it unannounced) and a zero rotation axis was dropped from the
    stored operations while the preview still turned.

    Now the factors are positive boxes with a Uniform tick, mirroring is its
    own tick per axis (written as the same signed factor as before), the
    axis is X, Y, Z or a custom direction that refuses 0, 0, 0, and every
    applied step is listed under the tabs ("Applied: scale 2, 2, 2; rotate
    90 deg about Z") with Undo last. OK saves exactly the listed steps:
    ``operations()`` is the steps' artifact-store operations, in order.

    DP-7606. Enter in a tab presses that tab's Apply; it used to press the
    dialog's OK, which dropped the numbers just typed without a word. OK
    applies what is typed and not yet applied. Lengths are typed in the
    project's unit and stored in metres.
    """

    transformed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._ui = Ui_TransformWidget()
        self._ui.setupUi(self)

        self._meshes = None
        #: DP-8184. A large surface is shown moved (:meth:`place`) and is not
        #: moved itself: where it was before the steps, or ``None``.
        self._placed = None
        #: The meshes as they were before any step, for Undo last.
        self._originals = None
        #: The applied steps: (description, operations, vtkTransform).
        self._steps = []
        #: The tabs with typed numbers not applied yet, in the order typed.
        self._typed = []

        self._buildTabs()
        self._connectSignalsSlots()
        self._showSteps()

    # -- building ------------------------------------------------------------ #

    @staticmethod
    def _clear(layout):
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _buildTabs(self):
        ui = self._ui

        # Scale: positive factors, Uniform, and mirroring as its own choice.
        layout = ui.scaleTab.layout()
        self._clear(layout)
        form = QFormLayout()
        layout.addLayout(form)
        factors = QWidget(ui.scaleTab)
        row = QHBoxLayout(factors)
        row.setContentsMargins(0, 0, 0, 0)
        for axis in 'XYZ':
            box = LimitedNumber(factors, minimum=MIN_SCALE, maximum=1e6, value=1.0,
                                decimals=6, positive=True, width=90)
            box.setObjectName('scale' + axis)
            box.setAccessibleName(self.tr('Scaling factor ') + axis)
            row.addWidget(QLabel(axis, factors))
            row.addWidget(box)
            setattr(ui, 'scale' + axis, box)
        row.addStretch(1)
        form.addRow(self.tr('Factors'), factors)
        self._uniform = QCheckBox(self.tr('Uniform (one factor for X, Y and Z)'), ui.scaleTab)
        self._uniform.setObjectName('scaleUniform')
        self._uniform.setChecked(True)
        form.addRow('', self._uniform)
        mirrors = QWidget(ui.scaleTab)
        row = QHBoxLayout(mirrors)
        row.setContentsMargins(0, 0, 0, 0)
        self._mirrors = []
        for axis in 'XYZ':
            box = QCheckBox(axis, mirrors)
            box.setObjectName('mirror' + axis)
            box.setToolTip(self.tr('Mirror the body across the plane normal to '
                                   '{0}: the factor is written negative.').format(axis))
            row.addWidget(box)
            self._mirrors.append(box)
        row.addStretch(1)
        form.addRow(self.tr('Mirror'), mirrors)
        ui.scale = self._applyButton(layout, self.tr('Apply scale'), 'scale')

        # Rotate: an angle, a centre and an axis that cannot be 0, 0, 0.
        layout = ui.rotateTab.layout()
        self._clear(layout)
        form = QFormLayout()
        layout.addLayout(form)
        ui.rotationAngle = LimitedNumber(ui.rotateTab, minimum=-360.0, maximum=360.0,
                                         value=10.0, decimals=6, unit='deg')
        ui.rotationAngle.setObjectName('rotationAngle')
        ui.rotationAngle.setAccessibleName(self.tr('Rotation angle'))
        form.addRow(self.tr('Rotation angle'),
                    unit_cell(ui.rotationAngle, 'deg', ui.rotateTab))
        self._origin = VectorRow(
            ui.rotateTab, unit=display_unit.current(), box_width=90,
            grows=True)
        self._origin.setObjectName('rotationOrigin')
        for axis, box in zip('XYZ', self._origin.boxes):
            box.setObjectName('origin' + axis)
            box.setAccessibleName(self.tr('Rotation origin ') + axis)
            setattr(ui, 'origin' + axis, box)
        form.addRow(self.tr('Rotation origin'), self._origin)
        self._axis = DirectionPicker(ui.rotateTab, value=(0.0, 0.0, 1.0), signed=False)
        self._axis.setObjectName('rotationAxis')
        self._axis.combo.setObjectName('rotationAxisChoice')
        self._axis.combo.setAccessibleName(self.tr('Rotation axis'))
        for axis, box in zip('XYZ', self._axis.custom.boxes):
            box.setObjectName('axis' + axis)
            box.setAccessibleName(self.tr('Rotation axis ') + axis)
            setattr(ui, 'axis' + axis, box)
        form.addRow(self.tr('Rotation axis'), self._axis)
        self._axisProblem = QLabel(ui.rotateTab)
        self._axisProblem.setObjectName('rotationAxisProblem')
        self._axisProblem.setWordWrap(True)
        self._axisProblem.setProperty('foammeshStatus', 'error')
        self._axisProblem.hide()
        layout.addWidget(self._axisProblem)
        ui.rotate = self._applyButton(layout, self.tr('Apply rotation'), 'rotate')

        # Move.
        layout = ui.translateTab.layout()
        self._clear(layout)
        form = QFormLayout()
        layout.addLayout(form)
        self._offset = VectorRow(
            ui.translateTab, unit=display_unit.current(), box_width=90,
            grows=True)
        self._offset.setObjectName('translationOffset')
        for axis, box in zip('XYZ', self._offset.boxes):
            box.setObjectName('translate' + axis)
            box.setAccessibleName(self.tr('Translation offset ') + axis)
            setattr(ui, 'translate' + axis, box)
        form.addRow(self.tr('Translation offset'), self._offset)
        ui.translate = self._applyButton(layout, self.tr('Apply move'), 'translate')

        # The list of what is applied, under the tabs, and Undo last.
        self._appliedRow = QWidget(self)
        row = QHBoxLayout(self._appliedRow)
        row.setContentsMargins(0, 0, 0, 0)
        self._applied = QLabel(self._appliedRow)
        self._applied.setObjectName('appliedSteps')
        self._applied.setWordWrap(True)
        self._undo = QPushButton(self.tr('Undo last'), self._appliedRow)
        self._undo.setObjectName('undoLastStep')
        self._undo.setAutoDefault(False)
        row.addWidget(self._applied, 1)
        row.addWidget(self._undo)
        self.layout().addWidget(self._appliedRow)

        # Height to the content: no spacer is left in any tab.
        ui.tabWidget.setSizePolicy(QSizePolicy.Policy.Preferred,
                                   QSizePolicy.Policy.Maximum)

    def _applyButton(self, layout, text, name):
        row = QHBoxLayout()
        row.addStretch(1)
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setAutoDefault(False)
        row.addWidget(button)
        layout.addLayout(row)
        return button

    # -- what the dialogs read ------------------------------------------------ #

    def setMeshes(self, sources):
        if sources is None or not is_large(sources.values()):
            self._placed = None
        elif self._placed is None or sources is not self._meshes:
            self._placed = vtkTransform()
        else:
            self._placed = self._whereNow()     # the steps were saved
        self._meshes = sources
        self._originals = dict(sources) if sources is not None else None
        self._steps = []
        self._typed = []
        for row in (self._origin, self._offset):
            row.setUnit(display_unit.current())
        self._showSteps()

    def meshes(self):
        return self._meshes

    def _whereNow(self):
        now = vtkTransform()
        now.PostMultiply()
        for transform in (self._placed,
                          *(step[2] for step in self._steps)):
            now.Concatenate(transform.GetMatrix())
        return now

    def place(self, actor):
        """Show *actor*, of one of the meshes, where the steps put it."""
        if self._placed is not None:
            actor.SetUserTransform(self._whereNow())

    def operations(self):
        return [dict(op) for _text, ops, _transform in self._steps for op in ops]

    def steps(self):
        """What the Applied line lists, one text per step."""
        return [text for text, _ops, _transform in self._steps]

    def scaleFactors(self):
        """The signed factors a Scale step writes (a mirrored axis negative)."""
        return [(-1.0 if mirror.isChecked() else 1.0) * box.value()
                for mirror, box in zip(self._mirrors, (self._ui.scaleX, self._ui.scaleY,
                                                       self._ui.scaleZ))]

    def showEvent(self, ev):
        if not ev.spontaneous():
            self._ui.tabWidget.setCurrentIndex(0)

        return super().showEvent(ev)

    def _connectSignalsSlots(self):
        # At once, not a turn later: an OK pressed next must find the step.
        self._ui.scale.clicked.connect(self.applyScale)
        self._ui.rotate.clicked.connect(self.applyRotation)
        self._ui.translate.clicked.connect(self.applyMove)
        self._undo.clicked.connect(self.undoLast)
        self._applies = {'scale': self.applyScale, 'rotate': self.applyRotation,
                         'translate': self.applyMove}
        for tab, box in (
                *(('scale', box) for box in (self._ui.scaleX, self._ui.scaleY,
                                             self._ui.scaleZ)),
                ('rotate', self._ui.rotationAngle), ('rotate', self._origin),
                ('rotate', self._axis), ('translate', self._offset)):
            box.valueChanged.connect(lambda *_, tab=tab: self._typedIn(tab))
        for mirror in self._mirrors:
            mirror.toggled.connect(lambda *_: self._typedIn('scale'))
        for box in (self._ui.scaleX, self._ui.scaleY, self._ui.scaleZ):
            box.valueChanged.connect(lambda value, source=box: self._uniformFrom(source, value))
        self._uniform.toggled.connect(
            lambda on: on and self._uniformFrom(self._ui.scaleX, self._ui.scaleX.value()))
        self._axis.validChanged.connect(self._axisValidity)
        self._axis.valueChanged.connect(lambda *_: self._axisValidity())

    def _uniformFrom(self, source, value):
        if not self._uniform.isChecked():
            return
        for box in (self._ui.scaleX, self._ui.scaleY, self._ui.scaleZ):
            if box is not source and box.value() != value:
                box.blockSignals(True)
                box.setValue(value)
                box.blockSignals(False)

    def _axisValidity(self, *_):
        problem = self._axis.problem()
        # Dialog review API parity: geometry.transform refuses a zero axis
        # with this same sentence.
        self._axisProblem.setText(core_transform.ROTATION_AXIS_ZERO
                                  if problem else '')
        self._axisProblem.setVisible(bool(problem))
        self._ui.rotate.setEnabled(not problem)

    # -- typed, not applied yet (DP-7606) ------------------------------------- #

    def _typedIn(self, tab):
        if tab in self._typed:
            self._typed.remove(tab)
        if not self._changesNothing(tab):
            self._typed.append(tab)

    def _changesNothing(self, tab) -> bool:
        if tab == 'scale':
            return self.scaleFactors() == [1.0, 1.0, 1.0]
        if tab == 'rotate':
            return self._ui.rotationAngle.value() == 0
        return self._offset.isZero()

    def applyTyped(self) -> bool:
        """Apply what is typed and not applied yet; False when it cannot be."""
        for box in self.findChildren(LimitedNumber):
            box.interpretText()
        for tab in list(self._typed):
            if not self._applies[tab]():
                self._ui.tabWidget.setCurrentWidget(self._ui.rotateTab)
                return False
        return True

    def keyPressEvent(self, event):  # noqa: N802
        if event.key() not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            super().keyPressEvent(event)
            return
        event.accept()
        held = self.focusWidget()
        if not isinstance(held, QPushButton):
            tabs = {self._ui.scaleTab: self._ui.scale,
                    self._ui.rotateTab: self._ui.rotate,
                    self._ui.translateTab: self._ui.translate}
            held = tabs.get(self._ui.tabWidget.currentWidget())
        if held is not None:
            held.click()

    # -- the steps ------------------------------------------------------------ #

    def _showSteps(self):
        if self._steps:
            self._applied.setText(self.tr('Applied: {0}. OK saves these steps.')
                                  .format('; '.join(self.steps())))
        else:
            self._applied.setText(self.tr('Nothing applied yet. Each Apply adds '
                                          'a step here; OK saves them.'))
        self._undo.setEnabled(bool(self._steps))

    def _transformMeshes(self, transform):
        if not self._meshes or self._placed is not None:
            return
        for gId, source in self._meshes.items():
            transformFilter = vtkTransformPolyDataFilter()
            transformFilter.SetInputData(source)
            transformFilter.SetTransform(transform)
            transformFilter.Update()
            self._meshes[gId] = transformFilter.GetOutput()

    def _push(self, tab, text, operations, transform):
        if tab in self._typed:
            self._typed.remove(tab)
        self._steps.append((text, operations, transform))
        self._transformMeshes(transform)
        self._showSteps()
        self.transformed.emit()

    def undoLast(self):
        """Take the last step back: replay the others on the original meshes."""
        if not self._steps:
            return
        self._steps.pop()
        if self._meshes is not None and self._originals is not None:
            for gId, source in self._originals.items():
                self._meshes[gId] = source
            for _text, _ops, transform in self._steps:
                self._transformMeshes(transform)
        self._showSteps()
        self.transformed.emit()

    @staticmethod
    def _numbers(values):
        # DP-8271. As they were typed: a move of -5412345.5 read -5412346.
        return ', '.join(plain_number(value, 0, FULL_FIGURES)
                         for value in values)

    @qasync.asyncSlot()
    async def _scale(self):
        self.applyScale()

    @qasync.asyncSlot()
    async def _rotate(self):
        self.applyRotation()

    @qasync.asyncSlot()
    async def _translate(self):
        self.applyMove()

    def applyScale(self) -> bool:
        x, y, z = self.scaleFactors()
        transform = vtkTransform()
        transform.Scale(x, y, z)
        text = self.tr('scale {0}').format(self._numbers((x, y, z)))
        mirrored = [axis for axis, box in zip('XYZ', self._mirrors) if box.isChecked()]
        if mirrored:
            text += self.tr(' (mirrored on {0})').format(', '.join(mirrored))
        self._push('scale', text, [{'kind': 'scale', 'values': [x, y, z]}],
                   transform)
        return True

    def applyRotation(self) -> bool:
        if not self._axis.isValid():
            self._axisValidity()
            return False
        angle = self._ui.rotationAngle.value()
        originX, originY, originZ = map(display_unit.from_display,
                                        self._origin.value())
        axisX, axisY, axisZ = self._axis.value()

        transform = vtkTransform()
        transform.PostMultiply()
        transform.Translate(-originX, -originY, -originZ)
        transform.RotateWXYZ(angle, axisX, axisY, axisZ)
        transform.Translate(originX, originY, originZ)
        # The store rotates about the origin by XYZ Euler angles; the same
        # rotation about another point is a translate on either side of it
        # (core_transform.rotation_operations, which geometry.transform's
        # axis + angle form also uses).
        try:
            operations = core_transform.rotation_operations(
                angle, (axisX, axisY, axisZ), (originX, originY, originZ))
        except ValueError:
            operations = []
        axis = AXIS_NAMES.get((float(axisX), float(axisY), float(axisZ)))
        about = axis if axis else '({0})'.format(self._numbers((axisX, axisY, axisZ)))
        text = self.tr('rotate {0}\N{DEGREE SIGN} about {1}').format(
            self._numbers((angle,)), about)
        if any((originX, originY, originZ)):
            text += self.tr(' through {0} {1}').format(
                self._numbers(self._origin.value()), display_unit.current())
        self._push('rotate', text, operations, transform)
        return True

    def applyMove(self) -> bool:
        x, y, z = map(display_unit.from_display, self._offset.value())
        transform = vtkTransform()
        transform.Translate(x, y, z)
        self._push('translate',
                   self.tr('move {0} {1}').format(
                       self._numbers(self._offset.value()),
                       display_unit.current()),
                   [{'kind': 'translate', 'values': [x, y, z]}], transform)
        return True
