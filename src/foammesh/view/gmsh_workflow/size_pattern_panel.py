"""Plan 58: the row form of the spatial size fields, with the size patterns.

A pattern is a field type whose numbers become a formula
(``core/gmsh/size_patterns.py``). The form shows the numbers of the type
chosen, as it does for a box or a ball, and under the type the tools a pattern
has: *Growth* (Gentle to Fast, or Custom when the boxes were typed), *Fit*,
and the *Formula* with *Copy to an own formula*.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox, QGridLayout, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
    QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

from foammesh.app import app
from foammesh.core.gmsh import size_patterns
from foammesh.view.facade_client import query
from foammesh.view.widgets.limited_inputs import DirectionPicker
from foammesh.view.workflow_controls.child_controls import ChildControlPanel

#: The growth presets: a name and the ratio it sets on every growth box shown.
GROWTHS = (('Gentle', 1.05), ('Moderate', 1.1), ('Normal', 1.2), ('Fast', 1.3))


#: DP-7028. A list here gives way to the settings column: asking for its
#: longest entry made the form wider than the column, and cut every box.
NARROWEST = 60


def _plain(value):
    return getattr(value, 'value', value)


class FitRow(QWidget):
    """``Fit to [geometry ▾] [Fit]``: an extent of the prepared geometry.

    ``fitted(tuple)`` carries ``xmin, xmax, ymin, ymax, zmin, zmax``. The list
    holds the whole geometry, its solids and its boundaries; a boundary or
    solid selected in the viewport is taken when the list says so.
    """

    fitted = Signal(tuple)
    SELECTED = 'selected'

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.setObjectName('fitRow')
        self._client = client
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.combo = QComboBox(self)
        self.combo.setObjectName('fitScope')
        self.combo.setAccessibleName(self.tr('Fit to'))
        self.combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(8)
        self.combo.setMinimumWidth(NARROWEST)
        self.button = QPushButton(self.tr('Fit'), self)
        self.button.setObjectName('fitButton')
        self.button.setToolTip(self.tr(
            'Place it on the geometry chosen beside this button'))
        self.button.clicked.connect(self.fit)
        row.addWidget(self.combo, 1)
        row.addWidget(self.button)
        # Filled by `reload`, which the form calls each time it opens: a page
        # is built without reading the case.
        self._ready()

    def reload(self) -> None:
        held = self.combo.currentData()
        try:
            rows = query(self._client, 'geometry.fit_extent', {}
                         ).payload.get('scopes') or []
        except Exception:                                    # noqa: BLE001
            rows = []
        blocked = self.combo.blockSignals(True)
        try:
            self.combo.clear()
            for item in rows:
                self.combo.addItem(
                    self.tr('Whole geometry') if item['kind'] == 'model'
                    else str(item['name']), item['token'])
                if item['kind'] == 'model':
                    self.combo.addItem(self.tr('Selected in viewport'),
                                       self.SELECTED)
            self.combo.setCurrentIndex(max(0, self.combo.findData(held)))
        finally:
            self.combo.blockSignals(blocked)
        self._ready()

    def _ready(self) -> None:
        ready = self.combo.count() > 0
        self.combo.setEnabled(ready)
        self.button.setEnabled(ready)
        self.combo.setToolTip('' if ready else self.tr(
            'Prepare the geometry first'))

    def scope(self) -> str:
        """The token to fit to; the viewport's selection when that is chosen."""
        token = str(self.combo.currentData() or '')
        if token != self.SELECTED:
            return token
        offered = {str(self.combo.itemData(index))
                   for index in range(self.combo.count())}
        return next((str(item) for item in
                     app.selectionService.snapshot().selected_ids
                     if str(item) in offered), '')

    def fit(self) -> None:
        token = self.scope()
        problem = ''
        bounds = None
        if not token:
            problem = self.tr('Select a boundary in the viewport first.')
        else:
            try:
                bounds = query(self._client, 'geometry.fit_extent',
                               {'scope': token}).payload.get('bounds')
            except Exception as error:                       # noqa: BLE001
                problem = str(error)
            if not bounds and not problem:
                problem = self.tr('The size of this part could not be read.')
        self.button.setToolTip(problem or self.tr(
            'Place it on the geometry chosen beside this button'))
        if bounds:
            self.fitted.emit(tuple(float(value) for value in bounds))
        else:
            from PySide6.QtWidgets import QToolTip
            QToolTip.showText(
                self.button.mapToGlobal(self.button.rect().bottomLeft()),
                problem, self.button)


class PatternTools(QWidget):
    """Growth, Fit and Formula, under the type of a size pattern."""

    #: The row form judges its rows again (shown for a pattern only).
    unreadChanged = Signal()

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self.setObjectName('sizePatternTools')
        self._panel = panel
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        self._growthLabel = QLabel(self.tr('Growth'), self)
        self.growth = QComboBox(self)
        self.growth.setObjectName('sizePatternGrowth')
        self.growth.setAccessibleName(self.tr('Growth'))
        self.growth.setMinimumWidth(NARROWEST)
        for name, ratio in GROWTHS:
            self.growth.addItem(f'{self.tr(name)} ({ratio:g})', ratio)
        self.growth.addItem(self.tr('Custom'), None)
        self.growth.setToolTip(self.tr(
            'How many times larger each element is than the one before it, '
            'on every side. Custom: the sides are set one by one below.'))
        self.growth.activated.connect(self._growthPicked)
        self._growthLabel.setBuddy(self.growth)
        grid.addWidget(self._growthLabel, 0, 0)
        grid.addWidget(self.growth, 0, 1)
        fitLabel = QLabel(self.tr('Fit to'), self)
        self.fitRow = FitRow(panel.client(), self)
        fitLabel.setBuddy(self.fitRow.combo)
        self._fitLabel = fitLabel
        grid.addWidget(fitLabel, 1, 0)
        grid.addWidget(self.fitRow, 1, 1)
        grid.setColumnStretch(1, 1)
        outer.addLayout(grid)
        self.formulaToggle = QToolButton(self)
        self.formulaToggle.setObjectName('sizePatternFormulaToggle')
        self.formulaToggle.setText(self.tr('Formula'))
        self.formulaToggle.setCheckable(True)
        self.formulaToggle.toggled.connect(self._formulaShown)
        outer.addWidget(self.formulaToggle)
        self.formula = QPlainTextEdit(self)
        self.formula.setObjectName('sizePatternFormula')
        self.formula.setToolTip(self.tr(
            'The formula this pattern gives Gmsh. It is made from the '
            'values above.'))
        self.formula.setReadOnly(True)
        self.formula.setAccessibleName(self.tr('Formula'))
        self.formula.setFixedHeight(4 * self.formula.fontMetrics().lineSpacing()
                                    + 12)
        self.formula.setSizePolicy(QSizePolicy.Policy.Ignored,
                                   QSizePolicy.Policy.Fixed)
        self.formula.setVisible(False)
        outer.addWidget(self.formula)
        self.copyButton = QPushButton(
            self.tr('Copy to an own formula'), self)
        self.copyButton.setObjectName('sizePatternCopy')
        self.copyButton.setToolTip(self.tr(
            'Change this row to Own formula, holding this text, to edit it'))
        self.copyButton.setVisible(False)
        self.copyButton.clicked.connect(panel.copyFormula)
        outer.addWidget(self.copyButton)
        self.fitRow.fitted.connect(panel.applyFit)
        from foammesh.rendering.zone_handles import ZoneOfForm
        self.zone = ZoneOfForm(panel.placeZone)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.drawZone()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous():
            self.zone.follow(False)

    def drawZone(self) -> None:
        """The pattern in the viewport, with its sides to pull."""
        from foammesh.core.mesh import zone_guides

        kind = self._panel.patternKind()
        shape = self._panel.zoneKind() if not kind else ''
        if not (kind or shape) or not self.isVisible():
            self.zone.follow(False)
            return
        if shape:
            # DP-7114. A Box, Ball, Cylinder or Frustum row draws its place
            # too, with the same handles to pull.
            self.zone.follow(
                True, lambda values: zone_guides.shape(shape, values),
                self._panel.formValues())
            return
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)
        bounds = model_bounds()
        self.zone.follow(
            True, lambda values: zone_guides.pattern(kind, values, bounds),
            self._panel.formValues())

    def _formulaShown(self, shown: bool) -> None:
        self.formula.setVisible(shown)
        self.copyButton.setVisible(shown)

    def _growthPicked(self, _index) -> None:
        ratio = self.growth.currentData()
        if ratio is not None:
            self._panel.setGrowth(float(ratio))

    def followRow(self) -> None:
        """Show what the form's row holds (called on opening and on change)."""
        kind = self._panel.patternKind()
        # DP-7114. A shape row keeps this (empty) host on screen so its zone
        # is drawn and closed with the form; the pattern tools stay hidden.
        shown = bool(kind or self._panel.zoneKind())
        changed = shown == self.isHidden()
        self.setVisible(shown)
        for widget in (self._fitLabel, self.fitRow, self.formulaToggle):
            widget.setVisible(bool(kind))
        if not kind:
            for widget in (self.growth, self._growthLabel, self.formula,
                           self.copyButton):
                widget.setVisible(False)
        elif self.formulaToggle.isChecked():
            self._formulaShown(True)
        if kind:
            held = {round(value, 9) for value in self._panel.growths()}
            index = self.growth.count() - 1
            if len(held) == 1:
                value = next(iter(held))
                index = next((i for i, (_n, r) in enumerate(GROWTHS)
                              if abs(r - value) < 1e-9), index)
            self.growth.setCurrentIndex(index)
            for widget in (self.growth, self._growthLabel):
                widget.setVisible(bool(held))
            text, problem = self._panel.formula()
            self.formula.setPlainText(text or problem)
            self.copyButton.setEnabled(bool(text))
        self.drawZone()
        if changed:
            self.unreadChanged.emit()


class SizeFieldPanel(ChildControlPanel):
    """The spatial size fields, whose first types are the size patterns."""

    TWO_COLUMN_EDITOR = True

    def __init__(self, facade_client, *args, **kwargs):
        self._patternTools = None
        self._directionPicker = None
        super().__init__(facade_client, *args, **kwargs)
        self._directionPicker = DirectionPicker(
            self.editorHost(), value=(1.0, 0.0, 0.0))
        self._directionPicker.setObjectName('sizePatternDirection')
        self._directionPicker.valueChanged.connect(self._directionPicked)
        self._patternTools = PatternTools(self, self.editorHost())
        self.addAnnotation('field_type', self._patternTools)
        for key, editor in self._editors.items():
            editor.valueChanged.connect(
                lambda *_args, key=key: self._rowEdited(key))
        self._kindShown = ''
        #: DP-9549. The direction Near a plane was given Z in place of, until
        #: the person sets one; and whether a plane of theirs faces X.
        self._turnedFrom = None
        self._planeFacesX = False

    def client(self):
        return self._client

    def editor_field_widgets(self) -> dict:
        return {} if self._directionPicker is None else {
            'direction': self._directionPicker}

    def editor_dialog(self):
        dialog = super().editor_dialog()
        dialog.liveGuard = self.patternProblem
        return dialog

    def fresh_value(self, key: str, descriptor):
        """A new row is named, so OK has nothing to refuse (DP-7027)."""
        if key != 'name':
            return super().fresh_value(key, descriptor)
        held = {str(row.get('name') or '') for row in self.rows()}
        # DP-9135. A row whose OK is not stored yet has its name already.
        for write in tuple(self.__dict__.get('_pending_writes') or ()):
            values = (write.get('form') or {}).get('values') or {}
            held.add(str(values.get('name') or ''))
        number = 1
        while self.tr('Size field {0}').format(number) in held:
            number += 1
        return self.tr('Size field {0}').format(number)

    # -- the row in the form ---------------------------------------------------- #

    def patternKind(self) -> str:
        """The pattern the form's row is, or ``''``."""
        editor = self.editor('field_type')
        kind = str(_plain(editor.value()) if editor is not None else '')
        return kind if kind in size_patterns.PATTERN_KINDS else ''

    def zoneKind(self) -> str:
        """DP-7114. The shape the form's row is (box, ball, cylinder,
        frustum), or ``''``."""
        from foammesh.core.mesh.zone_guides import SHAPE_KINDS

        editor = self.editor('field_type')
        kind = str(_plain(editor.value()) if editor is not None else '')
        return kind if kind in SHAPE_KINDS else ''

    def formValues(self) -> dict:
        return {key: _plain(editor.value())
                for key, editor in self._editors.items()}

    def formRow(self) -> dict:
        """The form's values under their stored names."""
        return size_patterns.stored_row(self.formValues())

    def placeZone(self, values) -> None:
        """Type what was pulled in the viewport."""
        for key, value in values.items():
            self._write(key, value)

    def formula(self) -> tuple:
        """``(formula, '')`` or ``('', why there is none)``."""
        kind = self.patternKind()
        if not kind:
            return '', ''
        try:
            return size_patterns.compile_pattern(
                kind, self.formRow()).expression, ''
        except size_patterns.SizePatternError as error:
            text = str(error)
            return '', text[:1].upper() + text[1:] + '.'

    def patternProblem(self) -> str:
        return self.formula()[1]

    def _write(self, key: str, value) -> None:
        editor = self.editor(key)
        if editor is None:
            return
        editor.set_value(value)
        editor.valueChanged.emit(editor.field_id, editor.value())

    def _growthKeys(self) -> tuple:
        from foammesh.core.gmsh.fields import editor_keys_for_field_type
        return tuple(sorted(
            key for key in editor_keys_for_field_type(self.patternKind())
            if key.startswith('growth')))

    def growths(self) -> list:
        return [float(self.editor(key).value() or 0)
                for key in self._growthKeys()]

    def setGrowth(self, ratio: float) -> None:
        for key in self._growthKeys():
            self._write(key, ratio)

    def applyFit(self, bounds) -> None:
        kind = self.patternKind()
        if not kind:
            return
        values = size_patterns.fitted(kind, bounds, self.formRow())
        for key, value in size_patterns.editor_row(values).items():
            self._write(key, value)
        self._showDirection()

    def copyFormula(self) -> None:
        text = self.formula()[0]
        if text:
            self._write('expression', text)
            self._write('field_type', 'math_eval')

    # -- keeping the three views of a row in step ------------------------------- #

    def _rowEdited(self, key: str) -> None:
        tools = self._patternTools
        if tools is None:
            return
        if key == 'field_type':
            kind = self.patternKind()
            turned, self._turnedFrom = self._turnedFrom, None
            if self._kindShown == 'near_plane' != kind:
                self._planeFacesX = self._direction() == (1.0, 0.0, 0.0)
            if turned and kind != 'near_plane' \
                    and self._direction() == (0.0, 0.0, 1.0):
                # DP-9549. Only looked at: the direction it had comes back.
                for axis, value in zip('xyz', turned):
                    self._write(f'direction.{axis}', value)
                self._showDirection()
            if kind == 'near_plane' and self._kindShown != kind \
                    and not self._planeFacesX \
                    and self._direction() == (1.0, 0.0, 0.0):
                # A ground is the plane people mean; X is the flow's default.
                self._kindShown = kind
                turned = self._direction()
                for axis, value in zip('xyz', (0.0, 0.0, 1.0)):
                    self._write(f'direction.{axis}', value)
                self._turnedFrom = turned
                self._showDirection()
            self._kindShown = kind
        elif key.startswith('direction.'):
            self._turnedFrom = None
        tools.followRow()

    def _direction(self) -> tuple:
        return tuple(float(self.editor(f'direction.{axis}').value() or 0)
                     for axis in 'xyz')

    def _directionPicked(self, value) -> None:
        if getattr(self, '_showingDirection', False):
            return
        for axis, item in zip('xyz', value):
            if float(self.editor(f'direction.{axis}').value() or 0) != item:
                self._write(f'direction.{axis}', float(item))

    def _showDirection(self) -> None:
        self._showingDirection = True
        try:
            self._directionPicker.setValue(self._direction())
        finally:
            self._showingDirection = False

    def refreshRowNotes(self) -> None:
        if self._patternTools is not None:
            self._kindShown = self.patternKind()
            self._turnedFrom, self._planeFacesX = None, False
            self._showDirection()
            self._patternTools.fitRow.reload()
        super().refreshRowNotes()
