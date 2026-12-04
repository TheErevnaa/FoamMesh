#!/usr/bin/env python
# -*- coding: utf-8 -*-

import qasync
from PySide6.QtWidgets import QDialog, QLabel, QWidget, QVBoxLayout

from widgets.async_message_box import AsyncMessageBox
from widgets.new_project_widget import NewProjectWidget
from widgets.selector_dialog import SelectorDialog, SelectorItem

from foammesh.app import app
from foammesh.db.configurations_schema import CFDType
from foammesh.core.mesh.extrusion_options import ExtrudeOptions, ExtrudeModel
from foammesh.view import inline_error
from foammesh.core import display_unit
from foammesh.view.theming.metrics import FORM_MARGIN, place_unit
from foammesh.view.workflow_controls.length_box import model_text
from foammesh.view.widgets.limited_inputs import (
    DirectionPicker, LimitedNumber, VectorRow)
from .export_2D_plane_dialog import _replace
from .export_2D_wedge_dialog_ui import Ui_Export2DWedgeDialog
from .export_2D_region_widgets import Export2DWedgeRegionWidget


class Export2DWedgeDialog(QDialog):
    def __init__(self, parent, path=None):
        super().__init__(parent)

        self._ui = Ui_Export2DWedgeDialog()
        self._ui.setupUi(self)

        self._pathWidget = NewProjectWidget(self._ui.path, suffix=None)

        self.setWindowTitle(self.tr('Export 2D wedge mesh'))

        # DP-202. The form used to declare a `Run solver after export`
        # checkbox that this line hid on every open, and an
        # `isRunAfterExportChecked()` that no caller in the product ever
        # asked. FoamMesh meshes; it does not run a solver. A control the
        # reader can never see is not a setting, and an accessor whose only
        # readers are tests asserting the value permanent invisibility
        # guarantees is not an answer. Both are gone from the form.

        # DP-6599 (dialog review 2026-12-04). The angle was a text box
        # checked against (0, 90) only at OK. It is a number box that stops
        # at its real range, 0.01 to 90 degrees, starting at 5.
        self._ui.angle = _replace(
            self._ui.angle,
            LimitedNumber(self._ui.widget, minimum=WEDGE_ANGLE_RANGE[0],
                          maximum=WEDGE_ANGLE_RANGE[1],
                          value=WEDGE_ANGLE_DEFAULT, decimals=2))
        self._ui.angle.setToolTip(self.tr(
            'The wedge angle, from 0.01 to 90 degrees'))
        # DP-198. The row said `Angle (deg)` while the refusal beneath it
        # said `Angle`; one name, and the unit beside the box.
        place_unit(self._ui.angle, 'deg')

        # DP-6599. Origin and direction were six text boxes in two group
        # boxes. The origin is one X Y Z row in the project display unit
        # (UXB3c: a point, so it is scaled to model units on the way out);
        # the direction is an axis choice whose Custom refuses 0, 0, 0.
        form = self._ui.formLayout
        self._origin = VectorRow(self._ui.widget, value=(0.0, 0.0, 0.0),
                                 unit=display_unit.current())
        self._origin.setObjectName('origin')
        self._direction = DirectionPicker(self._ui.widget,
                                          value=(1.0, 0.0, 0.0))
        self._direction.setObjectName('direction')
        self._directionRule = QLabel(self._ui.widget)
        self._directionRule.setObjectName('directionRule')
        self._directionRule.setProperty('foammeshStatus', 'error')
        self._directionRule.setWordWrap(True)
        self._directionRule.setVisible(False)
        form.addRow(self.tr('Origin'), self._origin)
        form.addRow(self.tr('Direction'), self._direction)
        form.addRow('', self._directionRule)
        axis = self._ui.groupBox
        self._ui.verticalLayout.removeWidget(axis)
        axis.setParent(None)
        axis.deleteLater()
        for name in ('groupBox', 'groupBox_2', 'groupBox_3',
                     'originX', 'originY', 'originZ',
                     'directionX', 'directionY', 'directionZ'):
            delattr(self._ui, name)

        self._regionWidgets = []

        self._boundaries = []
        self._dialog = None

        layout = QVBoxLayout(self._ui.path)
        layout.addWidget(self._pathWidget)
        # DP-201. This used to call `hideValidationMessage()`. R42 took
        # the same call out of the Export mesh dialog because the label
        # that reads "<location> is not a folder." was being written and
        # never drawn: the reason the destination was refused sat one
        # widget away from the reader and was delivered instead by a
        # modal after a press, which is a round trip for a sentence that
        # was already on the form.

        regionsWidget = QWidget()
        regionsWidget.setObjectName('regions')
        self._ui.parameters.layout().insertWidget(0, regionsWidget)

        layout = QVBoxLayout(regionsWidget)
        layout.setContentsMargins(0, FORM_MARGIN, 0, 0)

        db = app.facadeClient.checkout()
        for region in db.getElements('region').values():
            widget = Export2DWedgeRegionWidget(region.value('name'))
            widget.p1SelectClicked.connect(self._openBoundarySelectorDialog)
            widget.p2SelectClicked.connect(self._openBoundarySelectorDialog)
            layout.addWidget(widget)
            self._regionWidgets.append(widget)

        for gId, geometry in db.getElements(
                'geometry', lambda i, e: e['cfdType'] == CFDType.BOUNDARY.value).items():
            name = geometry.value('name')
            self._boundaries.append(SelectorItem(name, name, gId))

        # DP-6599. With no regions the container was an empty band at the
        # top of the parameters box.
        regionsWidget.setVisible(bool(self._regionWidgets))

        self._connectSignalsSlots()
        self._updateOk()
        # DP-6599. As tall as the rows: the form's own height left bands.
        self.resize(600, self.sizeHint().height())

    def projectPath(self):
        return self._pathWidget.projectPath()

    def origin(self):
        """The origin as the boxes show it, in the display unit."""
        return self._origin.value()

    def direction(self):
        return self._direction.value()

    def extrudeOptions(self):
        # DP-6599. The payload is the one the text boxes produced: the
        # origin as model-unit texts (`model_text`), the direction and the
        # angle as plain number texts ('1', '0', '-1', '5').
        return ([(b.rname(), b.p1(), b.p2()) for b in self._regionWidgets],
                ExtrudeOptions(ExtrudeModel.WEDGE,
                               point=[model_text(repr(float(v)))
                                      for v in self._origin.value()],
                               axis=[_number_text(v)
                                     for v in self._direction.value()],
                               angle=_number_text(self._ui.angle.value())))

    def _connectSignalsSlots(self):
        self._ui.ok.clicked.connect(self._accept)
        self._pathWidget.pathChanged.connect(self._updateOk)
        self._direction.valueChanged.connect(self._updateOk)
        self._direction.validChanged.connect(self._updateOk)

    def _updateOk(self, *_):
        """DP-6599. OK is grey while a value is wrong, and the rule is said
        under the field it belongs to."""
        problem = self._direction.problem()
        self._directionRule.setText(problem)
        self._directionRule.setVisible(bool(problem))
        self._ui.ok.setEnabled(self._pathWidget.projectPath() is not None
                               and not problem)

    def _openBoundarySelectorDialog(self, widget):
        self._dialog = self._createBoundarySelector()
        self._dialog.accepted.connect(lambda: widget.setText(self._dialog.selectedText()))
        self._dialog.open()

    def _createBoundarySelector(self):
        return SelectorDialog(self, self.tr('Select boundary'), self.tr('Select boundary'), self._boundaries)

    @qasync.asyncSlot()
    async def _accept(self):
        path = self._pathWidget.projectPath()
        if path is None:
            if self._pathWidget.validationMessage():
                inline_error.show(self, self._pathWidget.validationMessage())
                return
            else:
                inline_error.show(self, self.tr('Enter a project name.'))
                return

        for widget in self._regionWidgets:
            if not widget.p1():
                inline_error.show(self, self.tr('Select P1 — {0}').format(widget.rname()))
                return

            if not widget.p2():
                inline_error.show(self, self.tr('Select P2 — {0}').format(widget.rname()))
                return

        if not self._direction.isValid():
            inline_error.show(self, self.tr('Direction cannot be a zero vector.'))
            return

        super().accept()


#: DP-6599. The wedge angle a person can type, in degrees, and where it starts.
WEDGE_ANGLE_RANGE = (0.01, 90.0)
WEDGE_ANGLE_DEFAULT = 5.0


def _number_text(value) -> str:
    """A number as the text box would have held it: ``1``, ``-1``, ``2.5``."""
    return format(float(value) + 0.0, '.12g')   # never '-0'
