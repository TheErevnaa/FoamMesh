"""The boundary curves of a 2D section, listed and picked to be named.

DP-9114. It stands under the Edge names row of Generate mesh and writes only
the text of that row (``core/gmsh/section_curves``), so what is stored, saved
and sent stays the one value it was. The curves are those of the model shown
to pick in (the entity panel of the Geometry row): nothing is read twice, and
reading runs where that panel reads, never on the window's own thread.
"""
from __future__ import annotations

import re

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)
from shiboken6 import isValid

from foammesh.core import display_unit
from foammesh.core.gmsh import section_curves
from foammesh.core.gmsh.plan_derivation import (
    PlanDerivationError, derive_dimensionality)
from foammesh.core.quantities import count_text
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.view.widgets.empty_state import attach_empty_state
from foammesh.view.widgets.row_buttons import offer_with_row
from foammesh.view.widgets.table_filling import filling
from foammesh.view.workflow_controls.length_box import length_header

from .shared_pick import SharedPick

COLUMN_CURVE, COLUMN_LENGTH, COLUMN_NAME = range(3)
TYPING_RESTS_MS = 400
_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
_UNNAMED = re.compile(r'^edge_\d+$', re.IGNORECASE)


class EdgeNamesPanel(QWidget):
    """The list of curves beside the text *editor* of the edge names.

    *others*: ``() -> {'mode', 'frontPatch', 'backPatch'}`` as the page has
    them. *memory*: what outlives this widget when the form is built again:
    ``read``, whether the curves of the open case have been read.
    """

    def __init__(self, editor, others, memory=None, parent=None):
        super().__init__(parent)
        self._editor, self._others = editor, others
        self._memory = {} if memory is None else memory
        self._pickTool = SharedPick('gmsh.edge_names', parent=self)
        self._pickTool.pickAccepted.connect(self._onPicked)
        self._pickTool.pickRefused.connect(self._say)
        self._watched = None
        self._answer = ''
        #: A text being typed is read when the typing rests, not half written.
        self._typing = QTimer(self)
        self._typing.setSingleShot(True)
        self._typing.setInterval(TYPING_RESTS_MS)
        self._typing.timeout.connect(self._readText)
        self._curves: list = []
        self._filling = False
        self.setObjectName('gmshEdgeNames')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        buttons = QHBoxLayout()
        self._show = QPushButton(self.tr('Show curves'), self)
        self._show.setObjectName('gmshEdgeNamesShow')
        self._show.setToolTip(self.tr(
            'List the boundary curves of the geometry as it is now, and '
            'draw it in the viewport'))
        self._show.setProperty('foammeshLiveWhenLocked', True)
        self._show.clicked.connect(self.showCurves)
        self._pick = QPushButton(self.tr('Pick curves'), self)
        self._pick.setObjectName('gmshEdgeNamesPick')
        self._pick.setToolTip(self.tr(
            'Click curves in the viewport; shift-click adds more; Enter '
            'accepts. Their rows are then chosen in the list.'))
        self._pick.clicked.connect(self.beginPick)
        buttons.addWidget(self._show)
        buttons.addWidget(self._pick)
        layout.addLayout(buttons)

        self._table = QTableWidget(0, 3, self)
        self._table.setObjectName('gmshEdgeNamesTable')
        self._table.setAccessibleName(self.tr('Boundary curves'))
        self._table.setProperty('foammeshLiveWhenLocked', True)
        self._table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setTabKeyNavigation(False)
        self._table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.verticalHeader().setVisible(False)
        header = self._table.horizontalHeader()
        for column in (COLUMN_CURVE, COLUMN_LENGTH):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(COLUMN_NAME, QHeaderView.ResizeMode.Stretch)
        self._table.itemSelectionChanged.connect(self._onChosen)
        layout.addWidget(self._table)
        #: Under the headings of the empty list: what to do to see curves.
        self._empty = attach_empty_state(
            self._table, '', 'gmshEdgeNamesEmpty', cap_rows=6)

        naming = QHBoxLayout()
        self._name = QLineEdit(self)
        self._name.setObjectName('gmshEdgeNamesName')
        self._name.setAccessibleName(self.tr('Name of the chosen curves'))
        self._name.setPlaceholderText(self.tr('Name'))
        self._name.setToolTip(self.tr(
            'The patch name of every chosen curve. Leave it empty to take '
            'their name away.'))
        self._name.returnPressed.connect(self.nameChosen)
        self._set = QPushButton(self.tr('Set name'), self)
        self._set.setObjectName('gmshEdgeNamesSet')
        self._set.clicked.connect(self.nameChosen)
        naming.addWidget(self._name, 1)
        naming.addWidget(self._set)
        layout.addLayout(naming)

        self._status = AnswerLabel(self)
        self._status.setObjectName('gmshEdgeNamesStatus')
        layout.addWidget(self._status)

        editor.connectOnce(self._onText)
        display_unit.subscribe(self._onUnit)
        self.refresh()

    # -- what there is ------------------------------------------------------ #

    def text(self) -> str:
        return str(self._editor.value() or '')

    def _source(self):
        """The panel the model is picked in; heard from now on."""
        source = self._pickTool.service().pick_source
        if source is not None and source is not self._watched:
            for name, slot in (('modelDrawn', self._onModel),
                               ('modelForgotten', self._onForgotten),
                               ('modelRefused', self._onRefused)):
                signal = getattr(source, name, None)
                if signal is not None:
                    signal.connect(slot)
            self._watched = source
        return source

    def _names(self) -> tuple:
        """``({number: name}, why the text is refused or '')``."""
        try:
            return section_curves.names_by_tag(self.text()), ''
        except PlanDerivationError as error:
            return {}, str(error)

    def _picker(self):
        source = self._source()
        return source.picker() if source is not None else None

    def curves(self) -> list:
        """The boundary curves of the model shown, with their names."""
        source = self._source()
        rows = getattr(source, 'entityRows', None)
        if rows is None or not source.hasModel():
            return []
        return section_curves.boundary_curves(rows(), self._names()[0])

    def notes(self) -> list:
        """What the page says of the names before a run."""
        names, _bad = self._names()
        if not names:
            return []
        source = self._source()
        if source is None or not source.hasModel():
            return [self._stale()] if self._memory.get('read') else []
        gone = section_curves.missing_text(
            section_curves.missing(names, self.curves()))
        return [gone] if gone else []

    def _stale(self) -> str:
        return self.tr('The geometry changed after the edge names were '
                       'checked. Press Show curves to check them again.')

    # -- the list ----------------------------------------------------------- #

    def refresh(self) -> None:
        """The list and the line under it, as the model and the text are."""
        if not (isValid(self) and isValid(self._table)):
            return                                    # deleted with its form
        source = self._source()
        chosen = self.chosen()
        self._curves = self.curves()
        names, bad = self._names()
        self._filling = True
        try:
            with filling(self._table):
                self._table.setHorizontalHeaderLabels(
                    [self.tr('Curve'), length_header(self.tr('Length')),
                     self.tr('Name')])
                self._table.setRowCount(len(self._curves))
                for row, curve in enumerate(self._curves):
                    self._fillRow(row, curve)
            self._choose(chosen)
        finally:
            self._filling = False
        shown = source is not None and source.hasModel()
        if shown:
            self._memory['read'] = True
        for widget in (self._name, self._set):
            widget.setVisible(bool(self._curves))
        self._offerNaming(bad)
        self._empty.setText(self._emptyLine(source, shown, names))
        gone = section_curves.missing_text(section_curves.missing(
            names, self._curves)) if self._curves else ''
        self._status.setText(display_unit.in_text(
            bad or gone or self._answer))
        self._status.setVisible(bool(self._status.text()))

    def _emptyLine(self, source, shown, names) -> str:
        if shown:
            return self.tr('The model shown has no flat section, so it has '
                           'no boundary curves to name.')
        if source is not None and not source.idle():
            return self.tr('Reading the curves…')
        if names and self._memory.get('read'):
            return self._stale()
        return self.tr('Press Show curves to list the boundary curves of '
                       'the section and name them.')

    def _fillRow(self, row, curve) -> None:
        length = ('' if curve.length is None else display_unit.significant(
            display_unit.to_display(curve.length)))
        where = ''
        if curve.midpoint is not None:
            where = self.tr('Midpoint (%s) %s') % (', '.join(
                display_unit.significant(display_unit.to_display(value))
                for value in curve.midpoint), display_unit.current())
        for column, text in ((COLUMN_CURVE, str(curve.tag)),
                             (COLUMN_LENGTH, length),
                             (COLUMN_NAME, curve.patch)):
            item = QTableWidgetItem(text)
            item.setToolTip(where)
            if column != COLUMN_NAME:
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                      | Qt.AlignmentFlag.AlignVCenter)
            self._table.setItem(row, column, item)

    def chosen(self) -> list:
        """The numbers of the chosen rows."""
        rows = {index.row() for index in
                self._table.selectionModel().selectedRows()}
        return [curve.tag for row, curve in enumerate(self._curves)
                if row in rows]

    def _choose(self, tags) -> None:
        model = self._table.selectionModel()
        model.clearSelection()
        first = None
        for row, curve in enumerate(self._curves):
            if curve.tag in tags:
                model.select(self._table.model().index(row, 0),
                             QItemSelectionModel.SelectionFlag.Select
                             | QItemSelectionModel.SelectionFlag.Rows)
                first = row if first is None else first
        if first is not None:
            self._table.scrollToItem(self._table.item(first, 0))

    def choose(self, tags) -> None:
        """Choose the rows of *tags*, and light the curves in the view."""
        self._filling = True
        try:
            self._choose({int(tag) for tag in tags})
        finally:
            self._filling = False
        self._onChosen()

    def _onChosen(self) -> None:
        if self._filling:
            return
        tags = self.chosen()
        held = {curve.name for curve in self._curves if curve.tag in tags}
        self._name.setText(held.pop() if len(held) == 1 else '')
        self._offerNaming(self._names()[1])
        picker = self._picker()
        if picker is not None and not picker.active:
            picker.preview([(1, tag) for tag in tags])

    def _offerNaming(self, bad: str) -> None:
        chosen = bool(self.chosen())
        self._name.setEnabled(chosen and not bad)
        offer_with_row(self._set, chosen)
        if bad:
            self._set.setEnabled(False)
            self._set.setToolTip(self.tr(
                'Correct the text in the box above first'))

    # -- what is pressed ---------------------------------------------------- #

    def showCurves(self) -> None:
        source = self._source()
        if source is None:
            self._say(self.tr('Open the Geometry step first, then press '
                              'Show curves.'))
            return
        self._answer = ''
        press = getattr(source, 'pressShow', None) or source.showModel
        press()
        self.refresh()

    def beginPick(self) -> None:
        if not self._pickTool.pickFor('Curves'):
            self._say(self._pickTool.status())
            return
        self._say(self.tr('Click curves in the viewport; Enter accepts.'))

    def _onPicked(self, entities) -> None:
        self._answer = ''
        self.refresh()
        there = {curve.tag for curve in self._curves}
        tags = [int(tag) for dim, tag in entities if int(dim) == 1]
        inside = [tag for tag in tags if tag not in there]
        self.choose(tags)
        if inside:
            self._say(self.tr('Not on the boundary of the section, so not '
                              'chosen: curve %s.')
                      % ', '.join(map(str, inside)))
        else:
            self._say(count_text(len(tags), self.tr('curve'))
                      + self.tr(' chosen. Type a name and press Set name.'))

    def nameChosen(self) -> None:
        """Give every chosen curve the name in the box."""
        name, tags = self._name.text().strip(), self.chosen()
        if not tags:
            return
        if name and not _NAME.match(name):
            self._say(self.tr('A name is one word of letters, digits and '
                              'underscores that does not start with a digit.'))
            return
        if _UNNAMED.match(name):
            self._say(self.tr('%s is what a curve without a name is called. '
                              'Give another name.') % name)
            return
        try:
            text = section_curves.with_name(self.text(), tags, name)
            derive_dimensionality({**self._others(), 'edgeNames': text})
        except PlanDerivationError as error:
            self._say(str(error))
            return
        said = count_text(len(tags), self.tr('curve'))
        answer = (self.tr('%s: %s.') % (name, said) if name else
                  self.tr('%s without a name.') % said)
        self._editor.set_value(text)
        self._editor.valueChanged.emit(
            self._editor.field_id, self._editor.value())
        self._say(answer)

    # -- what happens elsewhere --------------------------------------------- #

    def _say(self, text: str) -> None:
        self._answer = str(text or '')
        self.refresh()
        said = display_unit.in_text(self._answer)
        if said and self._status.text() != said:
            self._status.setText(said)
            self._status.show()

    def _onText(self, *_args) -> None:
        if self._editor.editor.hasFocus():
            self._typing.start()
        else:
            self._readText()

    def _readText(self) -> None:
        self._typing.stop()
        self._answer = ''
        self.refresh()
        self._tellPage()

    def _onModel(self) -> None:
        if not isValid(self):
            return
        self._answer = ''
        self.refresh()
        self._tellPage()

    def _onForgotten(self) -> None:
        if not isValid(self):
            return
        self._answer = ''
        self.refresh()
        self.checkAgain()
        self._tellPage()

    def _onRefused(self, reason: str) -> None:
        if not isValid(self):
            return
        self._say(' '.join(part for part in (
            str(reason or '').strip(), self.tr(
                'Names can still be typed above, by curve number.')) if part))

    def checkAgain(self) -> None:
        """The geometry changed under names that had been checked: they are
        checked again by themselves, once the page is looked at. Not where
        that would prepare the import first; then the page says to press."""
        source = self._source()
        if (source is None or source.hasModel() or not self.isVisible()
                or not self._memory.get('read') or not self._names()[0]):
            return
        again = getattr(source, 'readAgain', None)
        if again is not None and again():
            self.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()
        self.checkAgain()

    #: Set by the page: its note above the run is written again.
    tellPage = None

    def _tellPage(self) -> None:
        if callable(self.tellPage):
            self.tellPage()

    def _onUnit(self) -> None:
        self.refresh()


__all__ = ['EdgeNamesPanel']
