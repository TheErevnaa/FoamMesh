"""Geometry > Rotating or porous zone… (Plan 54 W4, Q10).

One sheet for the zone a propeller, a fan or a filter needs. Until now a
person set three things in three places: made or picked the solid, opened
it to set Type *Cell zone*, then opened its surface to choose the role and
the partner. The sheet asks what the zone is for and which solid it is, and
OK writes all three in one undoable edit (``geometry.zone.create``):

* **Rotating, frame of reference (MRF)** and **Porous**: the solid is a cell
  zone and its surfaces are internal faces, so the mesh is continuous
  across them;
* **Rotating, sliding interface**: the solid is a cell zone and its surface
  is a non-conformal interface between the zone and the region around it;
  the export makes the coupled pair of patches.

What the sheet offers follows the mesher of the case, read from
``geometry.zone.read``: a snappyHexMesh case may draw the zone as a box, a
cylinder or a sphere; a Gmsh case makes it of a solid of the model, and the
sheet says so. The sheet stores no speed, axis or resistance: those belong
to the solver set-up.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QDialogButtonBox,
                               QFormLayout, QLabel, QLineEdit, QVBoxLayout,
                               QWidget)

from foammesh.core import display_unit
from foammesh.view import inline_error
from foammesh.view.facade_client import query, submit
from foammesh.view.theming.metrics import unit_cell
from foammesh.view.widgets.commit_guard import busy_refusal, commit_guard
from foammesh.view.widgets.limited_inputs import LimitedNumber, VectorRow
from foammesh.view.widgets.info_hint import InfoHint, with_hint

#: What each kind makes, said under the choice.
KIND_NOTES = {
    'mrf': 'The solid becomes a cell zone and its surfaces inside the mesh '
           'internal faces: the mesh is continuous across them, and the '
           'solver turns the frame of reference inside the zone.',
    'sliding': 'The solid becomes a cell zone and its surface a '
               'non-conformal interface between the zone and the region '
               'around it. The export makes the coupled pair of patches the '
               'zone slides on.',
    'porous': 'The solid becomes a cell zone and its surfaces inside the '
              'mesh internal faces: the mesh is continuous across them, and '
              'the solver sets the resistance inside the zone.',
}

#: The label of each new shape, and of its two points.
SHAPE_FORMS = {
    'hex': ('New box', 'Minimum', 'Maximum', False),
    'cylinder': ('New cylinder', 'Axis point 1', 'Axis point 2', True),
    'sphere': ('New sphere', 'Centre', '', True),
}

_DECIMALS = 9


class ZoneSheet(QDialog):
    """The Rotating or porous zone sheet."""

    #: The geometry id of the zone's solid, after OK wrote it.
    zoneAdded = Signal(str)

    def __init__(self, client, parent=None, *, selected=None, bounds=None):
        super().__init__(parent)
        self._client = client
        self._bounds = bounds
        self.setObjectName('zoneSheet')
        self.setWindowTitle(self.tr('Rotating or porous zone'))
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._form = form
        layout.addLayout(form)

        self._kind = QComboBox(self)
        self._kind.setObjectName('zoneKind')
        self._kind.setAccessibleName(self.tr('Kind of zone'))
        self._kindNote = InfoHint('', self)
        self._kindNote.setObjectName('zoneKindNote')
        form.addRow(self.tr('Kind'), with_hint(self._kind, self._kindNote, self))

        self._solid = QComboBox(self)
        self._solid.setObjectName('zoneSolid')
        self._solid.setAccessibleName(self.tr('Solid of the zone'))
        self._shapeNote = InfoHint('', self)
        self._shapeNote.setObjectName('zoneShapeNote')
        form.addRow(self.tr('Solid'), with_hint(self._solid, self._shapeNote, self))

        # The new shape's own values, shown while a new shape is chosen.
        self._shapeBox = QWidget(self)
        self._shapeBox.setObjectName('zoneShapeBox')
        shapeForm = QFormLayout(self._shapeBox)
        shapeForm.setContentsMargins(0, 0, 0, 0)
        self._name = QLineEdit(self._shapeBox)
        self._name.setObjectName('zoneName')
        self._name.setAccessibleName(self.tr('Name of the zone'))
        shapeForm.addRow(self.tr('Name'), self._name)
        unit = display_unit.current()
        self._point1 = VectorRow(self._shapeBox, unit=unit,
                                 decimals=_DECIMALS, grows=True)
        self._point1.setObjectName('zonePoint1')
        self._point1Label = QLabel(self._shapeBox)
        shapeForm.addRow(self._point1Label, self._point1)
        self._point2 = VectorRow(self._shapeBox, unit=unit,
                                 decimals=_DECIMALS, grows=True)
        self._point2.setObjectName('zonePoint2')
        self._point2Label = QLabel(self._shapeBox)
        shapeForm.addRow(self._point2Label, self._point2)
        # DP-9276. Not `positive`: that box turned 0 and a negative radius
        # into the smallest number it holds, and the zone was made with it.
        self._radius = LimitedNumber(self._shapeBox,
                                     decimals=_DECIMALS, value=1.0)
        self._radius.setObjectName('zoneRadius')
        self._radius.setAccessibleName(self.tr('Radius'))
        self._radiusLabel = QLabel(self.tr('Radius'), self._shapeBox)
        self._radiusCell = unit_cell(self._radius, unit, self._shapeBox)
        shapeForm.addRow(self._radiusLabel, self._radiusCell)
        self._shapeProblem = QLabel(self._shapeBox)
        self._shapeProblem.setObjectName('zoneShapeProblem')
        self._shapeProblem.setWordWrap(True)
        self._shapeProblem.setProperty('foammeshStatus', 'warning')
        shapeForm.addRow('', self._shapeProblem)
        layout.addWidget(self._shapeBox)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self._buttons.setObjectName('zoneButtons')
        self._ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setObjectName('zoneOk')
        self._buttons.accepted.connect(self._accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

        self._kind.currentIndexChanged.connect(self._kindChanged)
        self._solid.currentIndexChanged.connect(self._solidChanged)
        self._name.textChanged.connect(self._refreshValidity)
        self._point1.valueChanged.connect(self._refreshValidity)
        self._point2.valueChanged.connect(self._refreshValidity)
        self._radius.valueChanged.connect(self._refreshValidity)
        self.reload(selected)

    # -- what the sheet offers ----------------------------------------------- #

    def reload(self, selected=None) -> None:
        """Read the solids, kinds and shapes of the case as it is now."""
        try:
            payload = query(self._client, 'geometry.zone.read', {}).payload
        except Exception as error:                           # noqa: BLE001
            payload = {}
            inline_error.show(self, str(error))
        self._kind.blockSignals(True)
        self._kind.clear()
        for item in payload.get('kinds') or ():
            self._kind.addItem(self.tr(item['label']), item['kind'])
        self._kind.blockSignals(False)
        self._solid.blockSignals(True)
        self._solid.clear()
        for solid in payload.get('solids') or ():
            label = solid['name'] or solid['geometry_id']
            if solid.get('cell_zone'):
                label = self.tr('{0} (cell zone)').format(label)
            self._solid.addItem(label, 'solid:' + str(solid['geometry_id']))
        for shape in payload.get('shapes') or ():
            self._solid.addItem(self.tr(SHAPE_FORMS[shape][0]),
                                'shape:' + shape)
        if selected is not None:
            index = self._solid.findData('solid:' + str(selected))
            if index >= 0:
                self._solid.setCurrentIndex(index)
        self._solid.blockSignals(False)
        note = str(payload.get('shape_note') or '')
        if not self._solid.count() and not note:
            note = self.tr('The case holds no solid yet: import one, or '
                           'make one with Build solid…')
        self._shapeNote.setText(self.tr(note) if note else '')
        self._shapeNote.setVisible(bool(note))
        self._kindChanged()
        self._solidChanged()

    def kind(self) -> str:
        return str(self._kind.currentData() or '')

    def source(self) -> tuple:
        """``('solid', geometry id)``, ``('shape', shape)`` or ``('', '')``."""
        what, _colon, value = str(self._solid.currentData() or '').partition(
            ':')
        return (what, value) if value else ('', '')

    def setKind(self, kind: str) -> bool:
        index = self._kind.findData(kind)
        if index >= 0:
            self._kind.setCurrentIndex(index)
        return index >= 0

    def setSource(self, what: str, value) -> bool:
        index = self._solid.findData('{0}:{1}'.format(what, value))
        if index >= 0:
            self._solid.setCurrentIndex(index)
        return index >= 0

    def _kindChanged(self, *_args) -> None:
        self._kindNote.setText(self.tr(KIND_NOTES.get(self.kind(), '')))
        self._refreshValidity()

    def _solidChanged(self, *_args) -> None:
        what, value = self.source()
        new = what == 'shape'
        self._shapeBox.setVisible(new)
        if new:
            _title, first, second, radius = SHAPE_FORMS[value]
            self._point1Label.setText(self.tr(first))
            self._point2Label.setText(self.tr(second))
            for widget in (self._point2Label, self._point2):
                widget.setVisible(bool(second))
            for widget in (self._radiusLabel, self._radiusCell):
                widget.setVisible(radius)
            self._startShape(value)
        self._refreshValidity()

    def _startShape(self, shape: str) -> None:
        """Start a new shape inside the model, not at the origin."""
        if getattr(self, '_started', None) == shape:
            return
        self._started = shape
        bounds = self._bounds
        if not bounds or len(bounds) != 6:
            low, high = (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
        else:
            low, high = tuple(bounds[:3]), tuple(bounds[3:])
        centre = tuple((a + b) / 2 for a, b in zip(low, high))
        span = max(max(b - a for a, b in zip(low, high)), 1e-9)
        def show(*values):                              # DP-8478
            unit = display_unit.to_display
            return list(display_unit.rounded(
                map(unit, values), [unit(v) for v in low],
                [unit(v) for v in high]))
        if shape == 'hex':
            self._point1.setValue(show(*(c - span / 4 for c in centre)))
            self._point2.setValue(show(*(c + span / 4 for c in centre)))
        elif shape == 'cylinder':
            self._point1.setValue(show(*centre[:2], centre[2] - span / 4))
            self._point2.setValue(show(*centre[:2], centre[2] + span / 4))
            self._radius.setValue(*show(span / 4))
        else:
            self._point1.setValue(show(*centre))
            self._radius.setValue(*show(span / 4))

    # -- what OK would send --------------------------------------------------- #

    def problem(self) -> str:
        """Why OK is grey, or ``''``."""
        if not self.kind():
            return self.tr('Choose the kind of zone.')
        what, value = self.source()
        if not what:
            return self.tr('Choose the solid of the zone.')
        if what == 'solid':
            return ''
        name = self._name.text().strip()
        if not name:
            return self.tr('Name the zone.')
        if ' ' in name:
            return self.tr('The name cannot contain spaces.')
        if value == 'hex' and not all(
                high > low for low, high in zip(self._point1.value(),
                                                self._point2.value())):
            return self.tr('The maximum must be above the minimum in X, Y '
                           'and Z.')
        if value == 'cylinder' and (self._point1.value()
                                    == self._point2.value()):
            return self.tr('The two axis points are the same point.')
        if value != 'hex' and not self._radius.value() > 0:
            return self.tr('The radius must be above 0.')
        return ''

    def parameters(self) -> dict:
        """The ``geometry.zone.create`` parameters of the sheet as it is."""
        what, value = self.source()
        found = {'kind': self.kind()}
        if what == 'solid':
            found['geometry_id'] = value
            return found
        metres = display_unit.from_display
        found.update(shape=value, name=self._name.text().strip(),
                     point1=[metres(v) for v in self._point1.value()])
        if value != 'sphere':
            found['point2'] = [metres(v) for v in self._point2.value()]
        if value != 'hex':
            found['radius'] = metres(self._radius.value())
        return found

    def _refreshValidity(self, *_args) -> None:
        text = self.problem()
        what, _value = self.source()
        self._shapeProblem.setText(text if what == 'shape' else '')
        self._shapeProblem.setVisible(bool(text) and what == 'shape')
        self._ok.setEnabled(not text)

    # -- OK ------------------------------------------------------------------- #

    def rotatingPartText(self, part) -> str:
        """DP-7040. What the status line says about the zone's rotating
        part: added to the set-up data, or why not."""
        if not isinstance(part, dict):
            return ''
        if part.get('added'):
            return self.tr('Rotating part added to the set-up data (centre, '
                           'axis, radius and height of the cylinder); it '
                           'goes to FoamFlow / SU2Flow with the mesh.')
        reason = str(part.get('reason') or '')
        if not reason or reason == 'a porous zone turns nothing':
            return ''
        return self.tr('No rotating part was added: {0}.').format(reason)

    def _sayRotatingPart(self, part) -> None:
        from foammesh.app import app

        text = self.rotatingPartText(part)
        window = getattr(app, 'window', None)
        bar = getattr(window, 'statusBar', None)
        if text and callable(bar):
            bar().showMessage(text, 15000)

    def _accept(self) -> None:
        if self.problem():
            return
        inline_error.clear(self)
        busy = busy_refusal()
        if busy:
            inline_error.show(self, busy)
            return
        guard = commit_guard(self._ok)
        guard.__enter__()

        def done(result):
            guard.__exit__(None, None, None)
            if getattr(result, 'status', '') != 'accepted':
                inline_error.show(
                    self, str(getattr(result, 'message', '') or self.tr(
                        'The zone was not added.')))
                return
            self.result_payload = dict(result.payload or {})
            self._sayRotatingPart(self.result_payload.get('rotating_part'))
            self.zoneAdded.emit(str(self.result_payload.get('geometry_id')))
            self.accept()

        submit(self._client, 'geometry.zone.create', self.parameters(),
               then=done)
