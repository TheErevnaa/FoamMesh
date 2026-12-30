"""Geometry > Farfield...: the one farfield record, edited from the Geometry page.

Plan 37 (user request after UF13/UF14): "add a Farfield entry to the Geometry
page". The farfield -- a box, sphere or cylinder around the model with the
bodies cut out of it -- is one authored record, ``gmsh/farfield``, read by
both engines through ``farfield_spec.read`` (plans/evidence/plan37/
farfield-spec.md). Until now it could be switched on only among the Gmsh
import-and-healing settings on Preparation, and a snappy case could only read
a note about it.

This dialog is not a Geometry-page primitive (DP-668 keeps the Add dialog's
box, sphere and cylinder as refinement and zone shapes): it edits the same
facade fields the Gmsh panel edits, through ``configuration.patch``, so there
is no second store to drift. Every control is the registry's own
``FieldEditor``; which of them are offered follows the shape and centre mode
as they are changed (``farfield_spec.leaves_read``), and a spec the engines
would refuse -- a zero axis, a sphere too small to hold the geometry -- is
said here and cannot be accepted.
"""
from __future__ import annotations

from dataclasses import replace
from functools import partial

import qasync
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox, QFormLayout,
                               QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.core.mesh import farfield_spec, fluid_domain
from foammesh.core.naming import humanise_option
from foammesh.view.theming.metrics import align_unit_column, apply_form_metrics
from foammesh.view.workflow_controls.field_widgets import (
    FieldEditor, LengthDoubleSpinBox, add_editor_row)
from foammesh.view.widgets.info_hint import InfoHint
from foammesh.view.widgets.limited_inputs import coordinate_box_width

PREFIX = 'gmsh.describe_geometry.'

#: Field id -> the ``gmsh/farfield`` leaf it writes. The Gmsh panel renders
#: the same ids (``ui_location == workflow.gmsh.describe_geometry``).
FIELDS = (
    (PREFIX + 'enabled', 'enabled'),
    (PREFIX + 'shape', 'shape'),
    (PREFIX + 'centre_mode', 'centreMode'),
    (PREFIX + 'centre.x', 'centre'),
    (PREFIX + 'centre.y', 'centre'),
    (PREFIX + 'centre.z', 'centre'),
    (PREFIX + 'padding', 'padding'),
    (PREFIX + 'radius', 'radius'),
    (PREFIX + 'length', 'length'),
    (PREFIX + 'axis.x', 'axis'),
    (PREFIX + 'axis.y', 'axis'),
    (PREFIX + 'axis.z', 'axis'),
    # DP-9111, DP-9379: a box side by side.
    (PREFIX + 'each_side', 'eachSide'),
    (PREFIX + 'one_patch', 'onePatch'),
    *((f'{PREFIX}sides.{axis}_{end}.{leaf}', 'sides')
      for axis in 'xyz' for end in ('min', 'max')
      for leaf in farfield_spec.SIDE_LEAVES),
)
EACH_SIDE = PREFIX + 'each_side'
#: Plan 54 W2 (R0 decision 18). Stored under ``gmsh/farfield`` and drawn by
#: the healing panel until now: which of the volumes the outer-domain cut
#: leaves is meshed. It is edited here, with the rest of the outer domain,
#: and is not part of the ``FarfieldSpec`` (the Gmsh runner reads it).
SEALED_CAVITIES = PREFIX + 'sealed_cavities'
SEALED_CAVITIES_GMSH_ONLY = (
    'Read by the Gmsh mesher only: snappyHexMesh meshes the region its '
    'inside point names.')
ONE_PATCH_SNAPPY_ONLY = (
    'Read by snappyHexMesh only: Gmsh always gives each side of the box a '
    'patch of its own.')
ENABLED = PREFIX + 'enabled'
SHAPE = PREFIX + 'shape'
CENTRE_MODE = PREFIX + 'centre_mode'
ALWAYS = ('enabled', 'shape', 'centreMode')
#: DP-6617. The padding's unit, spelled out, and what it means.
PADDING_UNIT = '× model diagonal'
PADDING_TIP = ('Padding is counted in model diagonals: 2 puts two lengths of '
               'the diagonal of the bounding box of the geometry between the '
               'geometry and each side of the box.')
PARAGRAPH = chr(10) * 2

def spec_from_values(values: dict) -> farfield_spec.FarfieldSpec:
    """A ``FarfieldSpec`` from field-id values (the dialog's or the store's)."""
    leaves: dict = {}
    for field_id, leaf in FIELDS:
        if field_id not in values:
            continue
        value = values[field_id]
        if leaf in ('centre', 'axis'):
            leaves.setdefault(leaf, {})[field_id.rsplit('.', 1)[-1]] = value
        elif leaf == 'sides':
            side, part = field_id.split('.')[-2:]
            leaves.setdefault(leaf, {}).setdefault(
                side[0] + humanise_option(side[2:]), {})[part] = value
        else:
            leaves[leaf] = value
    for leaf in ('centre', 'axis'):
        if leaf in leaves:
            part = leaves[leaf]
            default = (0.0, 0.0, 0.0) if leaf == 'centre' else (1.0, 0.0, 0.0)
            leaves[leaf] = tuple(
                part.get(axis, default[index])
                for index, axis in enumerate('xyz'))
    return farfield_spec.FarfieldSpec.from_values(leaves)


def read_spec(client) -> farfield_spec.FarfieldSpec:
    """The case's farfield, read through the facade client's fields."""
    ids = tuple(field_id for field_id, _leaf in FIELDS)
    try:
        values = client.field_values(ids)
    except Exception:                                        # noqa: BLE001
        return farfield_spec.FarfieldSpec()
    return spec_from_values(values)


def lock_text(error) -> str:
    """UF5: why the write was refused, and the way through (unlock)."""
    details = getattr(error, 'details', None) or {}
    titles = [str(title) for title in (details.get('titles') or ())]
    what = ', '.join(titles) if titles else 'A meshing step'
    verb = 'is' if len(titles) <= 1 else 'are'
    if details.get('reason') == 'finished':
        # DP-7085. Proceed locked it; no mesh was made from it.
        return (f'Not saved: {what} {verb} locked, because '
                f'{"it was" if len(titles) <= 1 else "they were"} finished '
                'with Proceed. Unlock the step (press the padlock on its tab) '
                'to change it; the results after it are discarded.')
    if details.get('reason') == 'no_mesh':                       # DP-8033
        return (f'Not saved: {what} {verb} locked, because a run used this '
                'outer domain. There is no mesh any more. Unlock the step '
                '(press the padlock on its tab) to change it.')
    return (f'Not saved: {what} {verb} locked, because the mesh on disk was '
            'made with this outer domain. Unlock the step (press the padlock '
            'on its tab) to change it; the results after it are discarded.')


#: No side stands farther off than this, in metres.
_FAR = 1e12


def _side_id(label: str, leaf: str) -> str:
    """The field of side *label* (``xMin``)."""
    return f'{PREFIX}sides.{label[0]}_{label[1:].lower()}.{leaf}'


class _SideLabel(QLabel):
    """The name of a side; a press on it goes to its row."""

    pressed = Signal()

    def mousePressEvent(self, event) -> None:
        super().mousePressEvent(event)
        self.pressed.emit()


def beside(view, size, screen):
    """Where a window of *size* stands beside the rectangle *view*: left of
    it, else right of it, else over its left edge as little as can be."""
    from PySide6.QtCore import QPoint

    x = view.left() - size.width()
    if x < screen.left():
        right = view.right() + 1
        x = (right if right + size.width() <= screen.right() + 1
             else screen.left())
    y = view.top() + (view.height() - size.height()) // 2
    y = max(screen.top(), min(y, screen.bottom() + 1 - size.height()))
    return QPoint(x, y)


class FarfieldDialog(QDialog):
    """Switch the farfield on or off and say its shape and size."""

    #: Emitted after the facade accepted the edit.
    farfieldChanged = Signal()
    #: The outer domain as it is typed, resolved; ``None`` for none. Not
    #: emitted for values that are refused: the last good one stays drawn.
    previewChanged = Signal(object)
    #: The side whose row has the focus (``xMin``), or the ``radius``,
    #: ``length``, ``axis`` or ``centre``; empty for any other field.
    sideFocused = Signal(str)

    def __init__(self, client, parent=None, *, bounds=None):
        """*bounds* is the model extent in Gmsh order (``xmin ymin zmin xmax
        ymax zmax``, metres) or ``None`` when there is no geometry yet."""
        super().__init__(parent)
        self.setObjectName('farfieldDialog')
        # Plan 54 W4 (Q10). "Outer domain" in the window; the code and the
        # stored record keep "farfield".
        self.setWindowTitle(self.tr('Outer domain'))
        self._client = client
        self._bounds = list(bounds) if bounds is not None else None
        self._editors: dict[str, FieldEditor] = {}
        self._loaded: dict = {}
        #: DP-9509. What the surfaces of the model are called in the mesh,
        #: and what the name boxes say of themselves.
        self._modelNames: set | None = None

        self._fitTimer = QTimer(self)
        self._fitTimer.setSingleShot(True)
        self._fitTimer.setInterval(0)
        self._fitTimer.timeout.connect(self._fitContents)
        self._previewTimer = QTimer(self)
        self._previewTimer.setSingleShot(True)
        self._previewTimer.setInterval(30)
        self._previewTimer.timeout.connect(self._sendPreview)
        self._side = ''
        self._sideLabels: dict = {}
        self._lengths: dict = {}
        #: The view this window stands beside, and where it was put.
        self._beside = self._placed = None

        outer = QVBoxLayout(self)
        intro = InfoHint(self.tr(
            'The outer domain of an external flow: a box, sphere or '
            'cylinder of air around the geometry, with the bodies cut out '
            'of it. It is stored with the case and built by the mesher when '
            'the mesh is made.'), self)
        intro.setObjectName('farfieldDialogIntro')

        form_host = QWidget(self)
        self._form = QFormLayout(form_host)
        apply_form_metrics(self._form)
        # DP-6617 (dialog review 2026-12-04). Labels left-aligned and flush
        # with the intro above, not right-aligned in a narrow centre band.
        self._form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft
                                     | Qt.AlignmentFlag.AlignVCenter)
        margins = self._form.contentsMargins()
        self._form.setContentsMargins(0, margins.top(), margins.right(),
                                      margins.bottom())
        self._cells: dict = {}
        for field_id in (*(f for f, leaf in FIELDS if leaf != 'sides'),
                         'sides', SEALED_CAVITIES):
            if field_id == 'sides':
                self._addSides(form_host)
                continue
            editor = FieldEditor(client.descriptor(field_id), self)
            row = QHBoxLayout()
            add_editor_row(row, editor)       # DP-2873: compact numbers
            cell = QWidget(form_host)
            cell.setLayout(row)
            self._form.addRow(editor.label, cell)
            editor.setRow(self._form, cell)
            editor.valueChanged.connect(self._changed)
            self._editors[field_id] = editor
            self._cells[field_id] = cell
        outer.addWidget(form_host)
        # 2026-12-15: the intro is an instruction; its (i) mark sits on the
        # first row, beside "Enclose in outer domain".
        first = self._cells[FIELDS[0][0]].layout()
        first.addWidget(intro, 0, Qt.AlignmentFlag.AlignVCenter)
        # DP-6617. "diagonals" alone did not say of what.
        padding = self._editors[PREFIX + 'padding']
        padding.unit_label.setText(self.tr(PADDING_UNIT))
        padding.unit_label.setToolTip(self.tr(PADDING_TIP))
        padding.label.setToolTip(PARAGRAPH.join(
            part for part in (self.tr(PADDING_TIP), padding.label.toolTip()) if part))

        self._fitNote = QLabel(self)
        self._fitNote.setObjectName('farfieldDialogFitNote')
        self._fitNote.setWordWrap(True)
        self._fitNote.hide()
        outer.addWidget(self._fitNote)

        self._problems = QLabel(self)
        self._problems.setObjectName('farfieldDialogProblems')
        self._problems.setWordWrap(True)
        self._problems.setProperty('foammeshStatus', 'error')
        self._problems.hide()
        outer.addWidget(self._problems)

        # Plan 37 UF5. A write to a locked step is refused by the facade; the
        # refusal is said here, under the fields it refused, and the dialog
        # stays open with what was typed.
        self._lockNotice = QLabel(self)
        self._lockNotice.setObjectName('farfieldDialogLockNotice')
        self._lockNotice.setWordWrap(True)
        self._lockNotice.setProperty('foammeshStatus', 'error')
        self._lockNotice.hide()
        outer.addWidget(self._lockNotice)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel, self)
        self._buttons.setObjectName('farfieldDialogButtons')
        self._ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._ok.setObjectName('farfieldDialogOk')
        self._buttons.button(
            QDialogButtonBox.StandardButton.Cancel).setObjectName(
                'farfieldDialogCancel')
        self._buttons.accepted.connect(self._okClicked)
        self._buttons.rejected.connect(self.reject)
        outer.addWidget(self._buttons)

        self.load()
        focus = QApplication.instance()
        focus.focusChanged.connect(self._focusMoved)
        self.finished.connect(
            lambda _result: focus.focusChanged.disconnect(self._focusMoved))

    # -- the side being set ------------------------------------------------- #

    def side(self) -> str:
        return self._side

    def setSide(self, label: str) -> None:
        """Go to the row of side *label* (``xMin``), as a click on it does."""
        box = (self._editors[_side_id(label, 'distance')].editor
               if self._unit.currentData() == 'diagonals'
               else self._lengths[label])
        box.setFocus(Qt.FocusReason.OtherFocusReason)
        self._light(label)

    def sideWords(self, key: str) -> tuple[str, str]:
        """The name the mesh writes for side *key*, and its type in words."""
        if _side_id(key, 'name') not in self._editors:
            return '', ''
        from foammesh.core.geometry.prepared import solver_stem

        typed = str(
            self._editors[_side_id(key, 'name')].value() or '').strip()
        name = (solver_stem(typed) if typed
                else farfield_spec.primitives().side_name(key))
        return name, humanise_option(
            self._editors[_side_id(key, 'type')].value()).lower()

    def isApplied(self) -> bool:
        """Whether the case has everything that is typed here."""
        return not self.pendingPatch()

    def _focusMoved(self, _old, now) -> None:
        """Light what the field with the focus sets. A button leaves the
        light on, and so does another window."""
        while now is not None and now is not self:
            for label, box in self._lengths.items():
                if now is box:
                    self._light(label)
                    return
            for field_id, editor in self._editors.items():
                if now is editor.editor:
                    self._light(self._keyOf(field_id))
                    return
            now = now.parentWidget()

    @staticmethod
    def _keyOf(field_id: str) -> str:
        parts = field_id[len(PREFIX):].split('.')
        if parts[0] == 'sides':
            return parts[1][0] + humanise_option(parts[1][2:])
        return parts[0] if parts[0] in (
            'radius', 'length', 'axis', 'centre') else ''

    def _light(self, key: str) -> None:
        for label, words in self._sideLabels.items():
            font = words.font()
            font.setBold(label == key)
            words.setFont(font)
        if key != self._side:
            self._side = key
            self.sideFocused.emit(key)

    def _sendPreview(self) -> None:
        spec = self.spec()
        if self._bounds is None or not spec.enabled:
            self.previewChanged.emit(None)
            return
        try:
            primitive = spec.resolve(self._bounds)
        except ValueError:
            return
        self.previewChanged.emit(primitive)

    def placeBeside(self, view) -> None:
        """Stand beside *view*, so that it can be seen; stay there while this
        window grows, until it is moved by hand."""
        self._beside = view
        self._stand()

    def _stand(self) -> None:
        screen = self.screen()
        if self._beside is None or screen is None:
            return
        if self._placed is not None and self.pos() != self._placed:
            self._beside = None
            return
        from PySide6.QtCore import QPoint, QRect

        self.move(beside(
            QRect(self._beside.mapToGlobal(QPoint(0, 0)),
                  self._beside.size()),
            self.frameGeometry().size(), screen.availableGeometry()))
        self._placed = self.pos()

    def _addSides(self, form_host) -> None:
        """DP-9111, DP-9379. A line for each side of the box, and the limits
        and the size that come out, whatever the shape."""
        self._sidesTable = QWidget(form_host)
        self._sidesTable.setObjectName('farfieldDialogSides')
        grid = QGridLayout(self._sidesTable)
        grid.setContentsMargins(0, 0, 0, 0)
        self._addStartFrom(grid)
        for column, text in enumerate((
                '', self.tr('Patch name'), self.tr('Type')), 1):
            if column == 1:
                grid.addWidget(self._distanceUnit(), 1, column)
                continue
            grid.addWidget(QLabel(text, self._sidesTable), 1, column)
        # The lines have labels of their own; the editors keep theirs here.
        names = QWidget(self._sidesTable)
        names.hide()
        for field_id, leaf in FIELDS:
            if leaf != 'sides':
                continue
            side, part = field_id.split('.')[-2:]
            label = side[0] + humanise_option(side[2:])
            line = 2 + farfield_spec.primitives().SIDES.index(label)
            column = 1 + farfield_spec.SIDE_LEAVES.index(part)
            if column == 1:
                words = _SideLabel(farfield_spec.primitives().side_title(
                    label), self._sidesTable)
                words.pressed.connect(partial(self.setSide, label))
                self._sideLabels[label] = words
                grid.addWidget(words, line, 0)
            editor = FieldEditor(self._client.descriptor(field_id), self)
            editor.label.setParent(names)
            cell = QWidget(self._sidesTable)
            row = QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            add_editor_row(row, editor)
            grid.addWidget(cell, line, column)
            if part == 'distance':
                editor.unit_label.setText('\u00d7')
                editor.unit_label.setToolTip(self.tr(PADDING_TIP))
                box = self._lengthBox(label)
                box.setToolTip(editor.editor.toolTip())
                grid.addWidget(box, line, column)
            elif part == 'name':
                editor.editor.setPlaceholderText(
                    farfield_spec.primitives().side_name(label))
            editor.valueChanged.connect(self._changed)
            self._editors[field_id] = editor
            self._cells[field_id] = cell
        self._form.addRow(self._sidesTable)

        self._limits = QLabel(form_host)
        self._limits.setObjectName('farfieldDialogLimits')
        self._limits.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._form.addRow(self.tr('Limits and size'), self._limits)
        self._blocked = QLabel(form_host)
        self._blocked.setObjectName('farfieldDialogBlocked')
        self._blocked.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self._blocked.setToolTip(self.tr(
            'How much of the section of the outer domain the model fills, '
            'seen along each axis. It is counted for the box round the model, '
            'so a slender or slanted body fills less. A small share keeps the '
            'sides from squeezing the flow.'))
        self._form.addRow(self.tr('Section blocked'), self._blocked)

    # -- ready set-ups ------------------------------------------------------- #

    def _addStartFrom(self, grid) -> None:
        """The list that fills the six sides once, and what it asks."""
        host = QWidget(self._sidesTable)
        row = QHBoxLayout(host)
        row.setContentsMargins(0, 0, 0, 0)
        self._startFrom = QComboBox(host)
        self._startFrom.setObjectName('farfieldStartFrom')
        self._startFrom.setToolTip(self.tr(
            'Fill the distance, the name and the type of all six sides. '
            'Everything can be changed afterwards.'))
        for text, kind in zip((
                self.tr('Choose\u2026'), self.tr('Open air'),
                self.tr('On the ground'), self.tr('Half model'),
                self.tr('Ground and half model')),
                ('', *farfield_spec.START_FROM)):
            self._startFrom.addItem(text, kind)
        self._flow = QComboBox(host)
        self._flow.setObjectName('farfieldStartFlow')
        self._flow.setToolTip(self.tr(
            'The way the flow goes: it comes in at the inlet and leaves at '
            'the outlet'))
        for axis in 'xyz':
            for sign in '+-':
                self._flow.addItem(self.tr('Flow along {0}').format(
                    sign + axis.upper()), sign + axis)
        self._flow.addItem(self.tr('No inlet or outlet'), '')
        self._cutAt = QComboBox(host)
        self._cutAt.setObjectName('farfieldStartSymmetry')
        self._cutAt.setToolTip(self.tr(
            'The side the model is cut at. It becomes the symmetry plane.'))
        for box in (self._startFrom, self._flow, self._cutAt):
            box.currentIndexChanged.connect(self._fillSides)
            row.addWidget(box)
        row.addStretch(1)
        self._offerCuts()
        words = QLabel(self.tr('Start from'), self._sidesTable)
        words.setBuddy(self._startFrom)
        grid.addWidget(words, 0, 0)
        grid.addWidget(host, 0, 1, 1, 3)

    def _offerCuts(self) -> None:
        kind = str(self._startFrom.currentData())
        half = kind in ('half', 'ground_half')
        held = self._cutAt.currentData()
        self._cutAt.blockSignals(True)
        self._cutAt.clear()
        for label in farfield_spec.symmetry_sides(
                kind, str(self._flow.currentData())):
            self._cutAt.addItem(self.tr('Symmetry at {0}').format(
                farfield_spec.primitives().side_title(label)), label)
        self._cutAt.setCurrentIndex(max(0, self._cutAt.findData(held)))
        self._cutAt.blockSignals(False)
        self._cutAt.setVisible(half)
        self._flow.setVisible(bool(kind))

    def _fillSides(self, _index=0) -> None:
        self._offerCuts()
        kind = str(self._startFrom.currentData())
        if not kind:
            return
        for label, row in farfield_spec.start_from(
                kind, str(self._flow.currentData()),
                str(self._cutAt.currentData())).items():
            for leaf, value in zip(farfield_spec.SIDE_LEAVES, row):
                self._editors[_side_id(label, leaf)].set_value(value)
        self._lockNotice.hide()
        self._refresh()

    # -- a distance as a length or a position -------------------------------- #

    #: How the distances are shown, the same the next time the window opens.
    _shownAs = 'diagonals'

    def _distanceUnit(self):
        self._unit = QComboBox(self._sidesTable)
        self._unit.setObjectName('farfieldDistanceUnit')
        self._unit.addItem(self.tr('Distance (\u00d7 diagonal)'), 'diagonals')
        self._unit.setToolTip(self.tr(PADDING_TIP))
        if self._diagonal():
            unit = display_unit.current()
            self._unit.addItem(self.tr('Distance ({0})').format(unit), 'length')
            self._unit.addItem(self.tr('Position ({0})').format(unit),
                               'position')
            self._unit.setToolTip(PARAGRAPH.join((
                self.tr('Give each side by its distance from the model, or by '
                        'the place it stands at. The distance is kept in '
                        'model diagonals, so it follows a model that changes '
                        'size.'), self.tr(PADDING_TIP))))
            self._unit.setCurrentIndex(max(
                0, self._unit.findData(FarfieldDialog._shownAs)))
        self._unit.currentIndexChanged.connect(self._unitChosen)
        return self._unit

    def _diagonal(self) -> float:
        return 0.0 if self._bounds is None else (
            farfield_spec.primitives().diagonal_of(self._bounds))

    def _unitChosen(self, _index) -> None:
        FarfieldDialog._shownAs = str(self._unit.currentData())
        self._showLengths()

    def _lengthBox(self, label: str):
        box = LengthDoubleSpinBox(self._sidesTable)
        box.setObjectName(f'farfieldLength_{label}')
        box.setFixedWidth(coordinate_box_width(box))
        box.valueChanged.connect(partial(self._lengthTyped, label))
        self._lengths[label] = box
        return box

    def lengthBox(self, label: str):
        """The box of side *label* while distances are shown as lengths."""
        return self._lengths[label]

    def _showLengths(self) -> None:
        """Each distance in the boxes of the unit chosen."""
        shown = str(self._unit.currentData())
        diagonal = self._diagonal()
        padding = self._editors[PREFIX + 'padding'].value()
        for label, box in self._lengths.items():
            field_id = _side_id(label, 'distance')
            self._cells[field_id].setVisible(shown == 'diagonals')
            box.setVisible(shown != 'diagonals')
            if shown == 'diagonals':
                continue
            distance = self._editors[field_id].value()
            gap = (padding if distance is None else distance) * diagonal
            low, high = 0.0, _FAR
            if shown == 'position':
                at = 'xyz'.index(label[0])
                if label.endswith('Max'):
                    low, high = self._bounds[at + 3], _FAR
                    gap = low + gap
                else:
                    low, high = -_FAR, self._bounds[at]
                    gap = high - gap
            blocked = box.blockSignals(True)
            box.setRange(display_unit.to_display(low),
                         display_unit.to_display(high))
            if not box.hasFocus() or abs(box.metres() - gap) > (
                    1e-9 * diagonal):
                box.setMetres(gap)
            box.blockSignals(blocked)

    def _lengthTyped(self, label: str, _value) -> None:
        metres, at = self._lengths[label].metres(), 'xyz'.index(label[0])
        if self._unit.currentData() == 'position':
            metres = (metres - self._bounds[at + 3] if label.endswith('Max')
                      else self._bounds[at] - metres)
        field_id = _side_id(label, 'distance')
        self._editors[field_id].set_value(max(0.0, metres) / self._diagonal())
        self._changed(field_id, None)

    def limitsText(self) -> str:
        """From, to and size on each axis; empty with nothing to show."""
        spec = self.spec()
        if self._bounds is None or not spec.enabled or self.problems():
            return ''
        from foammesh.core.mesh.snappy_farfield import primitive_bounds
        try:
            limits = primitive_bounds(spec.resolve(self._bounds))
        except ValueError:
            return ''
        return '\n'.join(
            self.tr('{0}: {1} to {2}, size {3}').format(
                name.upper(),
                display_unit.format_length(limits[2 * at], unit=False),
                display_unit.format_length(limits[2 * at + 1]),
                display_unit.format_length(
                    limits[2 * at + 1] - limits[2 * at]))
            for at, name in enumerate('xyz'))

    def blockedText(self) -> str:
        """The share of each section the model fills; empty for none."""
        spec = self.spec()
        if self._bounds is None or not spec.enabled or self.problems():
            return ''
        try:
            shares = farfield_spec.blockage(
                spec.resolve(self._bounds), self._bounds)
        except (ValueError, ZeroDivisionError):
            return ''
        return '' if shares is None else self.tr(
            'along X {0} %, along Y {1} %, along Z {2} %').format(
                *(f'{100.0 * share:.2g}' for share in shares))

    # -- reading ------------------------------------------------------------ #

    def load(self) -> None:
        values = self._client.field_values(tuple(self._editors))
        self._loaded = {}
        for field_id, editor in self._editors.items():
            value = values.get(field_id, editor.descriptor.default)
            editor.set_value(value)
            # What the editor shows, so an unchanged control writes nothing.
            self._loaded[field_id] = editor.value()
        self._lockNotice.hide()
        self._refresh()

    def editor(self, field_id: str) -> FieldEditor:
        return self._editors[field_id]

    def values(self) -> dict:
        return {field_id: editor.value()
                for field_id, editor in self._editors.items()}

    def spec(self) -> farfield_spec.FarfieldSpec:
        return spec_from_values(self.values())

    def shownFieldIds(self) -> tuple[str, ...]:
        return tuple(field_id for field_id, editor in self._editors.items()
                     if editor.applies())

    def problems(self) -> list[str]:
        spec = self.spec()
        return farfield_spec.check(spec, self._bounds) or (
            self._namesOfTheModel(spec))

    def _namesOfTheModel(self, spec) -> list[str]:
        """DP-9509. A side named as a surface of the model is: Generate
        refused it, two steps later."""
        if not spec.enabled or not spec.sided:
            return []
        if self._modelNames is None:
            from foammesh.core.facade.default_layers import surface_groups
            try:
                self._modelNames = {
                    str(group.get('solver_name')) for group in surface_groups(
                        self._client.case_path, self._client.checkout())}
            except Exception:                               # noqa: BLE001
                self._modelNames = set()
        taken = [name for name in farfield_spec.primitives().side_categories(
            spec.to_values()) if name in self._modelNames]
        return [self.tr(
            'the outer domain has a side called {0}, and so has the model; '
            'give the side another name').format(', '.join(taken))
            ] if taken else []

    def _sayWrittenNames(self, spec) -> None:
        """DP-9509, as DP-9033 on Base grid: the box of a name the mesh
        writes changed says as what."""
        from foammesh.core.geometry.prepared import solver_stem

        for field_id, editor in self._editors.items():
            if not field_id.endswith('.name'):
                continue
            typed = str(editor.value() or '').strip()
            written = solver_stem(typed) if typed else ''
            box = editor.editor
            box.setToolTip(self.tr('The mesh writes this name as {0}.').format(
                written) if written != typed else editor.plainTip())

    def _ownFluid(self) -> list:
        """The fluid volumes the model brings, on the Gmsh mesher."""
        try:
            return (fluid_domain.own_fluid(self._client.configuration())
                    if self._onGmsh() else [])
        except Exception:                                   # noqa: BLE001
            return []

    def pendingPatch(self) -> dict:
        """The edited fields the store does not hold yet.

        Only what was changed: an untouched radius on a box is not rewritten,
        so opening and accepting the dialog stales nothing; and a control
        the chosen shape does not read is kept out, as on every field page.
        """
        values = self.values()
        unticked = (self._loaded.get(EACH_SIDE)              # DP-9510
                    and not values.get(EACH_SIDE))
        return {field_id: value for field_id, value in values.items()
                if (self._editors[field_id].applies()
                    or unticked and field_id.endswith('.distance'))
                and value != self._loaded.get(field_id)}

    @staticmethod
    def _onGmsh() -> bool:
        """True on the Gmsh mesher (the one that reads sealed cavities)."""
        from foammesh.view.engine_context import (
            WHEN_GMSH, configured_engine, engine_holds)
        return engine_holds(configured_engine(), *WHEN_GMSH)

    def lockNotice(self) -> QLabel:
        return self._lockNotice

    def problemsLabel(self) -> QLabel:
        return self._problems

    def okButton(self):
        return self._ok

    # -- live behaviour ----------------------------------------------------- #

    def _changed(self, field_id: str, _value) -> None:
        self._lockNotice.hide()
        if '.sides.' in field_id and self._startFrom.currentIndex():
            # The set-up was a start: another flow must not undo an edit.
            self._startFrom.blockSignals(True)
            self._startFrom.setCurrentIndex(0)
            self._startFrom.blockSignals(False)
            self._offerCuts()
        if field_id == EACH_SIDE:
            # Every side starts where the one padding had it. DP-9510: a side
            # left there follows the padding again once the tick is off.
            padding = self._editors[PREFIX + 'padding'].value()
            held, new = ((None, padding) if self._editors[EACH_SIDE].value()
                         else (padding, None))
            for side_id, editor in self._editors.items():
                if side_id.endswith('.distance') and editor.value() == held:
                    editor.set_value(new)
        if field_id in (SHAPE, CENTRE_MODE, ENABLED):
            self._fit()
        self._refresh()

    def _fit(self) -> None:
        """A sphere or cylinder chosen too small is sized to hold the model.

        ``farfield_primitives.suggest``, the rule the spec names for this: a
        new sphere or cylinder should not start out refused. Only with an
        automatic centre -- an explicit one is the user's -- and only when
        the current size would be refused for containment, or is the start
        value of an outer domain that was never round (DP-9386): 1 m and 2 m
        along X beside a 0.4 m propeller said nothing about the model.
        """
        self._fitNote.hide()
        spec = self.spec()
        if (self._bounds is None or not spec.enabled
                or spec.shape == 'box' or spec.centre_mode != 'auto'
                or spec.problems()):
            return
        base = farfield_spec.primitives()
        refused = bool(farfield_spec.check(spec, self._bounds))
        # DP-9511: or that has only been a box, as a preset leaves it.
        new = (not self._loaded.get(ENABLED)
               or self._loaded.get(SHAPE) == 'box')
        radius_new = new and spec.radius == base.DEFAULT_RADIUS
        length_new = (new and spec.shape == 'cylinder'
                      and spec.length == base.DEFAULT_LENGTH)
        if not (refused or radius_new or length_new):
            return
        axis = None
        if length_new and tuple(spec.axis) == tuple(base.DEFAULT_AXIS):
            spans = [self._bounds[at + 3] - self._bounds[at]
                     for at in range(3)]
            longest = max(range(3), key=spans.__getitem__)
            if spans[longest] > 1.2 * spans[0]:
                axis = tuple(float(at == longest) for at in range(3))
                spec = replace(spec, axis=axis)
        sized = farfield_spec.fitted(spec, self._bounds)
        radius, length = display_unit.proposed(             # DP-8478
            (sized.radius, sized.length), self._bounds[:3], self._bounds[3:])
        if axis is not None:
            for name, value in zip('xyz', axis):
                self._editors[PREFIX + 'axis.' + name].set_value(value)
        if refused or radius_new:
            self._editors[PREFIX + 'radius'].set_value(radius)
        if spec.shape == 'cylinder' and (refused or length_new):
            self._editors[PREFIX + 'length'].set_value(length)
        self._fitNote.setText(self.tr(
            'Sized to hold the geometry with room around it; change it if you '
            'need a different size.'))
        self._fitNote.show()

    def _engineRefusal(self, spec) -> str:
        """Why the chosen mesher cannot build *spec* on this geometry."""
        from foammesh.app import app
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.core.geometry.store import is_cad_entry
        from foammesh.view.engine_context import read_engine

        try:
            engine = read_engine(self._client.checkout())
            entries = list(GeometryArtifactStore(app.project.path).entries())
        except Exception:                                    # noqa: BLE001
            return ''
        if not entries or any(is_cad_entry(entry) for entry in entries):
            return ''
        answer = farfield_spec.support(spec, engine,
                                       farfield_spec.TESSELLATED)
        if answer.supported:
            return ''
        return self.tr('{0}.').format(
            answer.reason[:1].upper() + answer.reason[1:])

    def _refresh(self) -> None:
        """Offer what the shape reads; say what would be refused."""
        spec = self.spec()
        read = set(ALWAYS) | set(farfield_spec.leaves_read(
            spec.shape, spec.centre_mode, spec.each_side))
        if spec.sided:
            read.discard('centreMode')      # a distance is from the model
        for field_id, leaf in FIELDS:
            editor = self._editors[field_id]
            applies = leaf in read
            reason = '' if applies else self.tr(
                'The outer domain {0} does not read this.').format(spec.shape)
            if leaf == 'onePatch' and applies and self._onGmsh():
                applies, reason = False, self.tr(ONE_PATCH_SNAPPY_ONLY)
            if editor.applies() != applies:
                editor.setApplicability(applies, reason)
        sealed = self._editors.get(SEALED_CAVITIES)
        if sealed is not None:
            gmsh = self._onGmsh()
            if sealed.applies() != gmsh:
                sealed.setApplicability(
                    gmsh, '' if gmsh else self.tr(SEALED_CAVITIES_GMSH_ONLY))
        align_unit_column((self._form,))
        self._form.setRowVisible(self._sidesTable, spec.sided)
        limits = self.limitsText()
        self._limits.setText(limits)
        self._form.setRowVisible(self._limits, bool(limits))
        blocked = self.blockedText()
        self._blocked.setText(blocked)
        self._form.setRowVisible(self._blocked, bool(blocked))
        self._showLengths()
        self._enableUnderTick(spec.enabled)
        self._sayWrittenNames(spec)

        problems = self.problems()
        # DP-9508. The rule speaks in metres; the boxes are in the unit of
        # the project.
        said = [display_unit.in_text(
            self.tr('Not accepted: {0}.').format(problem))
            for problem in problems]
        refusal = '' if problems else self._engineRefusal(spec)
        if refusal:  # DP-9177: said here, not first by Generate
            said.append(refusal)
        fluid = self._ownFluid() if spec.enabled else []
        if fluid:  # DP-9457
            said.append(self.tr(fluid_domain.conflict(fluid)))
        self._problems.setText('\n'.join(said))
        self._problems.setVisible(bool(said))
        self._ok.setEnabled(not problems)

        self._previewTimer.start()
        self._fitContents()
        # Rows just shown settle their heights on the next pass of the
        # event loop; fit again once they have.
        self._fitTimer.start()

    def _enableUnderTick(self, enabled: bool) -> None:
        """DP-6617. The rows under "Enclose in farfield" grey while it is off.

        They looked live with the tick off. The values are kept (and are
        not written: an untouched row is not in the patch).
        """
        for field_id, editor in self._editors.items():
            if field_id == ENABLED:
                continue
            editor.label.setEnabled(bool(enabled) and editor.applies())
            cell = self._cells.get(field_id)
            if cell is not None:
                cell.setEnabled(bool(enabled))

    def _fitContents(self) -> None:
        """Grow to what the fields and the notes under them need.

        Plan 37 UF20. A top-level window does not follow a word-wrapped
        label's height-for-width, so a "Not accepted" line or a support
        note appearing under the fields took its height out of the rows
        above: live, the shape, centre and radius were drawn clipped to half
        their height while the refusal named the radius. Grow only, so a
        dialog the user made larger keeps its size.
        """
        if not self.isVisible():
            return
        layout = self.layout()
        layout.activate()
        # Plan 37 UF20 follow-up, MEASURED live (FOLLOWUP_WALK.md DP
        # candidate 5): the cylinder rows widen the form, and the dialog kept
        # the width the box had -- 332 px against a 364 px size hint -- so
        # the radius spinbox was drawn clipped ("2.0920025C"). Grow the width
        # to the size hint too (within the screen), then the height for it.
        width = self.width()
        hint = layout.totalSizeHint().width()
        screen = self.screen()
        if screen is not None:
            hint = min(hint, screen.availableGeometry().width())
        width = max(width, hint)
        need = (layout.totalHeightForWidth(width)
                if layout.hasHeightForWidth()
                else layout.totalSizeHint().height())
        if width > self.width() or need > self.height():
            self.resize(width, max(need, self.height()))
            self._stand()

    def showEvent(self, event) -> None:
        # The first size is the layout's size hint, which leaves out the
        # wrapped intro's height-for-width as well.
        super().showEvent(event)
        self._fitContents()

    # -- writing ------------------------------------------------------------ #

    @qasync.asyncSlot()
    async def _okClicked(self):
        if await self.save():
            self.accept()

    async def save(self) -> bool:
        """Write the edit through the facade; ``True`` once it is accepted."""
        if self.problems():
            self._refresh()
            return False
        patch = self.pendingPatch()
        if not patch:
            return True
        from foammesh.core.facade.domain_operations import TaskLockedError
        from foammesh.core.facade.errors import FacadeError

        try:
            result = await self._client.run('configuration.patch',
                                             {'patch': patch})
        except TaskLockedError as error:
            self._lockNotice.setText(self.tr(lock_text(error)))
            self._lockNotice.show()
            self._fitContents()
            return False
        except FacadeError as error:
            self._problems.setText(display_unit.in_text(
                self.tr('Not saved: {0}').format(error)))
            self._problems.show()
            self._fitContents()
            return False
        if getattr(result, 'status', 'accepted') != 'accepted':
            self._problems.setText(display_unit.in_text(
                self.tr('Not saved: {0}').format(getattr(
                    result, 'message', '') or 'the edit was refused')))
            self._problems.show()
            self._fitContents()
            return False
        self.load()
        self.farfieldChanged.emit()
        return True


async def switch_off(client) -> None:
    """Turn the farfield off, keeping its shape and size (Remove on the list).

    Raises what the facade raises -- a locked step refuses it like any other
    edit of the record.
    """
    result = await client.run('configuration.patch',
                              {'patch': {ENABLED: False}})
    if getattr(result, 'status', 'accepted') != 'accepted':
        from foammesh.core.facade.errors import FacadeError

        raise FacadeError(str(getattr(result, 'message', '')
                              or 'the outer domain could not be switched off'))
