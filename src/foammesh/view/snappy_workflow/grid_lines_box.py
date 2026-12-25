"""Plan 58 (GL): how the base grid is drawn while its step is open.

*Show on* chooses no slice, one slice or three; one slice asks which way it
faces. Each slice has its place, blank for the middle of the model, and can be
pulled in the viewport (``rendering.grid_slices``). It is a way to look at the
grid and no part of the case: the choice is kept with the application's
settings, and the places last as long as the case is open.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QComboBox, QFrame, QGroupBox, QLabel, QVBoxLayout)

from foammesh.core import display_unit
from foammesh.core.mesh.grid_lines import AXES
from foammesh.view.theming.sheet_form import SheetForm
from foammesh.view.workflow_controls.length_box import (
    ModelLengthBox, length_cell)


class GridLinesBox(QGroupBox):
    """The controls, and the slices they put in the viewport."""

    SLICES = (0, 1, 3)
    #: Another choice: the page works the grid out again and calls `follow`.
    chosen = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle(self.tr('Grid lines'))
        self.setObjectName('baseGridLinesBox')
        self._shape = None
        self._shown = False
        self._model = None
        self._reason = ''
        self._places: dict = {name: None for name in AXES}
        self._drawn = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, outer.contentsMargins().top(),
                                 0, outer.contentsMargins().bottom())
        rows = QFrame(self)
        self._form = SheetForm(rows)
        self._form.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(rows)

        self._slices = QComboBox(rows)
        self._slices.setObjectName('gridLinesSlices')
        self._slices.setAccessibleName(self.tr('Show on'))
        for words, count in ((self.tr('Off'), 0), (self.tr('One slice'), 1),
                             (self.tr('Three slices'), 3)):
            self._slices.addItem(words, count)
        self._slices.setToolTip(self.tr(
            'Draw the cells of the base grid in the viewport, on slices '
            'through it. They follow every change on this page. Refinement '
            'at the surfaces comes later and is not shown.'))
        self._form.addRow(QLabel(self.tr('Show on'), rows), self._slices)

        self._axis = QComboBox(rows)
        self._axis.setObjectName('gridLinesAxis')
        self._axis.setAccessibleName(self.tr('Slice'))
        for name, plane in zip(AXES, ('YZ', 'XZ', 'XY')):
            self._axis.addItem(self.tr('Across {0} ({1} plane)').format(
                name.upper(), plane), name)
        self._form.addRow(QLabel(self.tr('Slice'), rows), self._axis)

        self._boxes: dict = {}
        for name in AXES:
            box = ModelLengthBox(rows, minimum=None)
            box.setObjectName(f'gridLinesAt{name.upper()}')
            box.setAccessibleName(self.tr('Slice at {0}').format(
                name.upper()))
            box.setToolTip(self.tr(
                'Where the slice stands. Pull its ball in the viewport, or '
                'type a number; clear it to go back to the middle of the '
                'model.'))
            box.setUnsetDefault(self.tr('Middle'))
            box.setModelValue(None)
            box.modelValueChanged.connect(
                lambda value, which=name: self._typed(which, value))
            self._boxes[name] = box
            self._form.addRow(
                QLabel(self.tr('At {0}').format(name.upper()), rows),
                length_cell(box, rows))

        self._note = QLabel(self)
        self._note.setObjectName('gridLinesNote')
        self._note.setWordWrap(True)
        outer.addWidget(self._note)

        held = self._settings().getGridLines()
        self._slices.setCurrentIndex(self._slices.findData(held['slices']))
        self._axis.setCurrentIndex(self._axis.findData(held['axis']))
        self._slices.currentIndexChanged.connect(self._chosen)
        self._axis.currentIndexChanged.connect(self._chosen)
        self._show_rows()

    @staticmethod
    def _settings():
        from foammesh.settings.app_settings import appSettings
        return appSettings

    # -- what the page knows -------------------------------------------------- #

    def form(self):
        return self._form

    def follow(self, shape, model, shown: bool, reason: str = '') -> None:
        """Draw *shape*; *model* is the extent the middle is taken from, and
        *reason* says why there is no shape."""
        self._shape, self._shown = shape, bool(shown)
        self._model = None if model is None else tuple(model)
        self._reason = reason
        self._draw()

    def restart(self) -> None:
        """Another case: its slices start at the middle of its model."""
        self._places = {name: None for name in AXES}
        for box in self._boxes.values():
            box.setModelValue(None)

    # -- the choices ------------------------------------------------------------ #

    def slices(self) -> int:
        return int(self._slices.currentData())

    def axis(self) -> str:
        return str(self._axis.currentData())

    def axes_shown(self) -> tuple:
        return {0: (), 1: (self.axis(),), 3: tuple(AXES)}[self.slices()]

    def choose(self, slices=None, axis=None) -> None:
        for combo, value in ((self._slices, slices), (self._axis, axis)):
            if value is not None:
                combo.setCurrentIndex(combo.findData(value))

    def place(self, axis: str, at) -> None:
        """Put one slice at *at* metres, or in the middle with ``None``."""
        self._places[axis] = None if at is None else float(at)
        self._boxes[axis].setModelValue(self._places[axis])
        self._draw()

    def positions(self) -> dict:
        """Where each slice on show stands, inside the block."""
        if self._shape is None:
            return {}
        bounds = self._shape.bounds
        found = {}
        for name in self.axes_shown():
            index = AXES.index(name)
            low, high = bounds[2 * index], bounds[2 * index + 1]
            at = self._places[name]
            found[name] = (self._middle(index) if at is None
                           else min(max(at, low), high))
        return found

    def _middle(self, index: int) -> float:
        held = self._model or self._shape.bounds
        return (float(held[2 * index]) + float(held[2 * index + 1])) / 2

    def drawn(self):
        """The slices in the viewport (``GridSlices``), or ``None``."""
        return self._drawn

    def note(self) -> str:
        return '' if self._note.isHidden() else self._note.text()

    # -- following a change -------------------------------------------------------- #

    def _chosen(self, _index) -> None:
        self._settings().updateGridLines(self.slices(), self.axis())
        self._show_rows()
        self.chosen.emit()

    def _typed(self, axis: str, value) -> None:
        self._places[axis] = None if value is None else float(value)
        self._draw()

    def _show_rows(self) -> None:
        self._form.setRowVisible(1, self.slices() == 1)
        shown = self.axes_shown()
        for row, name in enumerate(AXES, start=2):
            self._form.setRowVisible(row, name in shown)

    def _say(self) -> None:
        text = ''
        if self.slices() and self._shape is None:
            text = self._reason
        elif self._drawn is not None and self._drawn.isThinned():
            text = self.tr(
                'Some lines are left out at this zoom. Zoom in to see every '
                'cell.')
        self._note.setText(display_unit.in_text(text))
        self._note.setVisible(bool(text))

    def _draw(self) -> None:
        for index, name in enumerate(AXES):
            self._boxes[name].setUnsetDefault(
                self.tr('Middle'),
                None if self._shape is None else self._middle(index))
            if self._places[name] is None:
                self._boxes[name].setModelValue(None)
        at = self.positions()
        if not (self._shown and at):
            self.take_away()
            self._say()
            return
        if self._drawn is None:
            from foammesh.rendering.grid_slices import GridSlices
            from foammesh.rendering.zone_handles import viewport

            view = viewport()
            if view is None:
                self._say()
                return
            self._drawn = GridSlices(view, self)
            self._drawn.thinned.connect(self._thinned)
            self._drawn.placed.connect(self._pulled)
        from foammesh.core.mesh.fine_zone import fitted_bounds

        # Beside the model, where the eye is, not out at the block's corner.
        held = fitted_bounds(self._model or self._shape.bounds)
        self._drawn.show(self._shape, at, held[1::2])
        self._say()

    def _thinned(self, _left_out: bool) -> None:
        self._say()

    def _pulled(self, changed: dict) -> None:
        for axis, at in changed.items():
            self.place(axis, at)

    def take_away(self) -> None:
        """Take the slices out of the viewport."""
        if self._drawn is not None:
            drawn, self._drawn = self._drawn, None
            drawn.close()
            drawn.deleteLater()


__all__ = ['GridLinesBox']
