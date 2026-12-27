"""Geometry > Set-up data… (Plan 55 S7, DP-6668).

What a FoamCAD model said about its rotating parts, domain, surfaces, regions,
symmetry planes and datums, or what a person added by hand. The export hands
it on to the solver application, so a wrong centre or axis is put right here.
The same sheet serves both meshing routes; the mesh does not depend on it.

The left side lists the items; the right side holds the values of the chosen
one, each with the reset arrow while it differs from what FoamCAD sent. Apply
writes them in one undoable edit. "Measure axis from selected surfaces" fills
the centre and the axis of a rotating part from its round surfaces. The sheet
does not hold the window: the surfaces are selected in the tree or the
viewport while it is open, and the viewport draws the chosen item.

No speed, direction of rotation, motion or gravity is asked for or held: they
belong to the solver set-up.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFormLayout,
                               QHBoxLayout, QLabel, QLineEdit, QMenu,
                               QPushButton, QScrollArea, QToolButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                               QWidget)

from foammesh.core import display_unit
from foammesh.core.naming import humanise_option
from foammesh.core.project.events import Event
from foammesh.view import inline_error
from foammesh.view.facade_client import query, submit
from foammesh.view.theming.metrics import unit_cell
from foammesh.view.widgets.commit_guard import busy_refusal, commit_guard
from foammesh.view.widgets.limited_inputs import (DirectionPicker,
                                                  LimitedNumber, VectorRow)

#: The power of the display unit each kind of value is measured in, and the
#: sign its unit is written with.
_LENGTHS = {'point': (1, ''), 'box': (1, ''), 'length': (1, ''),
            'area': (2, '²'), 'volume': (3, '³')}
_POSITIVE = ('length', 'density')
_DECIMALS = 9
_ID = Qt.ItemDataRole.UserRole


def _factor(kind: str) -> float:
    """Metres (to the kind's power) in one of what the field shows."""
    return display_unit.metres_per_unit() ** _LENGTHS.get(kind, (0, ''))[0]


def has_length(kind) -> bool:
    """True for a kind of value that is a length, an area or a volume."""
    return kind in _LENGTHS


def unit_of(row: dict) -> str:
    """The unit the field of *row* is shown in."""
    if row['kind'] in _LENGTHS:
        return display_unit.current() + _LENGTHS[row['kind']][1]
    return str(row.get('unit') or '')


def shown(row: dict) -> str:
    """A value that is not edited here, as text."""
    value = row.get('value')
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    factor = _factor(row['kind'])

    def words(part):
        if isinstance(part, str):
            return part
        if isinstance(part, dict):
            return '; '.join(f'{key} {words(one)}'
                             for key, one in part.items())
        if isinstance(part, (list, tuple)):
            deep = any(isinstance(one, (list, tuple)) for one in part)
            return ('; ' if deep else ', ').join(words(one) for one in part)
        return display_unit.typed(part / factor, 6)

    return ' '.join(part for part in (words(value), unit_of(row)) if part)


class _Box(QWidget):
    """The minimum and the maximum corner of a box."""

    valueChanged = Signal()

    def __init__(self, parent=None, unit: str = ''):
        super().__init__(parent)
        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        self.low = VectorRow(self, unit=unit, decimals=_DECIMALS,
                             grows=True, stacked=True)
        self.low.setObjectName('boxMinimum')
        self.high = VectorRow(self, unit=unit, decimals=_DECIMALS,
                              grows=True, stacked=True)
        self.high.setObjectName('boxMaximum')
        form.addRow(self.tr('Minimum'), self.low)
        form.addRow(self.tr('Maximum'), self.high)
        self.low.valueChanged.connect(self._changed)
        self.high.valueChanged.connect(self._changed)

    def _changed(self, *_args):
        self.valueChanged.emit()

    def value(self) -> tuple:
        return self.low.value(), self.high.value()

    def setValue(self, value) -> None:                            # noqa: N802
        self.low.setValue(value[0])
        self.high.setValue(value[1])

    def problem(self) -> str:
        if all(low <= high for low, high in zip(*self.value())):
            return ''
        return self.tr('The maximum must not be below the minimum in X, Y '
                       'or Z.')


class ValueEditor(QWidget):
    """One value of an item: the control its kind needs, in the display unit.

    ``value()`` is what the case stores (metres, or ``None`` for a value that
    is not set). Until a person changes the control it is the value given,
    digit for digit, however many of them the box shows.
    """

    changed = Signal()

    def __init__(self, row: dict, parent=None, *, required: bool = False):
        super().__init__(parent)
        self.row = row
        self.kind = row['kind']
        # The unit the boxes were made in, also once another one is chosen.
        self._scale = _factor(self.kind)
        self.setObjectName('setupValue_' + row['key'])
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        unit = unit_of(row)
        self.control = self._make(unit)
        single = isinstance(self.control, LimitedNumber)
        layout.addWidget(unit_cell(self.control, unit, self) if single
                         else self.control)
        self.off = None
        if not required and self.kind not in ('text', 'choice'):
            self.off = QCheckBox(self.tr('Not set'), self)
            self.off.setObjectName('setupNotSet')
            self.off.setAccessibleName(
                self.tr('{0} is not set').format(self.tr(row['label'])))
            layout.addWidget(self.off)
        layout.addStretch(1)
        #: ``(what the control reads, the exact value that stands for)`` of
        #: the value given, and of one filled in by a measurement.
        self._given = (None, None)
        self._filled = None
        self.setValue(row.get('value'))
        if self.off is not None:
            self.off.toggled.connect(self._toggled)
        signal = (self.control.textChanged if self.kind == 'text'
                  else self.control.currentIndexChanged
                  if self.kind == 'choice' else self.control.valueChanged)
        signal.connect(self._edited)

    def _make(self, unit: str):
        row, kind = self.row, self.kind
        label = self.tr(row['label'])
        if kind == 'text':
            control = QLineEdit(self)
        elif kind == 'choice':
            control = QComboBox(self)
            control.addItem(self.tr('Not set'), None)
            for choice in row.get('choices') or ():
                control.addItem(self.tr(humanise_option(choice)), choice)
        elif kind == 'point':
            control = VectorRow(self, unit=unit, decimals=_DECIMALS,
                                grows=True, stacked=True)
        elif kind in ('direction', 'normal'):
            control = DirectionPicker(self)
            control.combo.setAccessibleName(label)
        elif kind == 'box':
            control = _Box(self, unit)
        elif kind == 'count':
            control = LimitedNumber(self, minimum=1, decimals=0, value=1)
        else:
            control = LimitedNumber(
                self, minimum=0.0, maximum=1e15, decimals=_DECIMALS,
                positive=kind in _POSITIVE, value=1.0)
        control.setAccessibleName(label)
        return control

    def _edited(self, *_args):
        self.changed.emit()

    def _toggled(self, off: bool):
        self.control.setEnabled(not off)
        self.changed.emit()

    def _read(self):
        """What the controls hold, as they hold it."""
        if self.off is not None and self.off.isChecked():
            return None
        if self.kind == 'text':
            return self.control.text().strip() or None
        if self.kind == 'choice':
            return self.control.currentData()
        return self.control.value()

    def value(self):
        held = self._read()
        for known in (self._given, self._filled):
            if known is not None and held == known[0]:
                return known[1]
        if held is None or self.kind in ('text', 'choice'):
            return held
        factor = self._scale
        if self.kind == 'box':
            return {name: [part * factor for part in corner]
                    for name, corner in zip(('min', 'max'), held)}
        if isinstance(held, tuple):
            return [part * factor for part in held]
        return int(held) if self.kind == 'count' else held * factor

    def isChanged(self) -> bool:                                  # noqa: N802
        return self._read() != self._given[0]

    def _put(self, value) -> None:
        control, kind = self.control, self.kind
        if self.off is not None:
            self.off.setChecked(value is None)
            control.setEnabled(value is not None)
        factor = self._scale
        if kind == 'text':
            control.setText(str(value or ''))
        elif kind == 'choice':
            control.setCurrentIndex(max(control.findData(value), 0))
        elif value is None:
            return
        elif kind == 'box':
            control.setValue([[part / factor for part in value[name]]
                              for name in ('min', 'max')])
        elif isinstance(value, (list, tuple)):
            control.setValue([part / factor for part in value])
        else:
            control.setValue(value / factor)

    def setValue(self, value) -> None:                            # noqa: N802
        """Show the stored *value*; the editor is unchanged until edited."""
        self._put(value)
        self._given, self._filled = (self._read(), value), None

    def fill(self, value) -> None:
        """Put *value* in as a person's edit."""
        self._put(value)
        self._filled = (self._read(), value)
        self.changed.emit()

    def problem(self) -> str:
        if self.off is not None and self.off.isChecked():
            return ''
        problem = getattr(self.control, 'problem', None)
        return problem() if callable(problem) else ''


def _measured(values) -> list:
    """DP-9274. *values* to seven figures of the largest of them: points
    held in single precision read 50.000000745 where the part says 50."""
    largest = max((abs(float(value)) for value in values), default=0.0)
    if not largest:
        return [float(value) for value in values]
    places = 6 - math.floor(math.log10(largest))
    return [round(float(value), places) + 0.0 for value in values]


class SetupSheet(QDialog):
    """The Set-up data sheet."""

    #: The chosen item as the viewport should draw it: ``{'section',
    #: 'fields'}`` with the values on screen, or ``None`` for nothing.
    itemShown = Signal(object)
    #: The case changed somewhere else (Undo, a transform, the local API).
    _elsewhere = Signal()

    #: The section an item of each new kind is drawn as.
    _NEW_SECTION = {'rotatingPart': 'rotatingParts', 'domain': 'domain',
                    'frame': 'frame'}

    def __init__(self, client, parent=None, *, surfaces=None, bounds=None):
        """*surfaces()* gives the geometry ids of the selected surfaces;
        *bounds* is the model's ``(x0, y0, z0, x1, y1, z1)``."""
        super().__init__(parent)
        self._client = client
        self._surfaces = surfaces or (lambda: [])
        self._bounds = bounds
        self._payload: dict = {}
        self._row: dict | None = None
        self._new: dict | None = None
        self._editors: dict[str, ValueEditor] = {}
        self._resets: dict[str, QToolButton] = {}
        self._body = None
        self._busy = False
        self.setObjectName('setupSheet')
        self.setWindowTitle(self.tr('Set-up data'))
        self.setModal(False)
        self.resize(600, 520)          # DP-9381: half the window clear

        page = QVBoxLayout(self)
        sides = QHBoxLayout()
        page.addLayout(sides, 1)

        left = QVBoxLayout()
        sides.addLayout(left)
        self._tree = QTreeWidget(self)
        self._tree.setObjectName('setupItems')
        self._tree.setAccessibleName(self.tr('Set-up items'))
        self._tree.setHeaderHidden(True)
        self._tree.setMinimumWidth(230)
        self._tree.currentItemChanged.connect(self._picked)
        left.addWidget(self._tree, 1)
        row = QHBoxLayout()
        left.addLayout(row)
        self._add = self._button(row, 'setupAdd', self.tr('Add'))
        self._menu = QMenu(self._add)
        self._add.setMenu(self._menu)
        self._remove = self._button(row, 'setupRemove', self.tr('Remove'),
                                    self._removeClicked)
        row.addStretch(1)

        right = QVBoxLayout()
        sides.addLayout(right, 1)
        self._note = QLabel(self)
        self._note.setObjectName('setupNote')
        self._note.setWordWrap(True)
        right.addWidget(self._note)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName('setupValues')
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        right.addWidget(self._scroll, 1)
        row = QHBoxLayout()
        right.addLayout(row)
        self._measure = self._button(
            row, 'setupMeasure',
            self.tr('Measure axis from selected surfaces'),
            self._measureClicked)
        self._measure.setToolTip(self.tr(
            'Select the surfaces of the hub, the shroud or the interface in '
            'the tree or the viewport, then press this: the centre and the '
            'axis are filled from them'))
        self._resetAll = self._button(row, 'setupResetAll', '',
                                      lambda: self._reset(None))
        row.addStretch(1)

        row = QHBoxLayout()
        page.addLayout(row)
        row.addStretch(1)
        self._apply = self._button(row, 'setupApply', self.tr('Apply'),
                                   self._applyClicked)
        self._apply.setDefault(True)
        self._button(row, 'setupClose', self.tr('Close'), self.reject)

        self._elsewhere.connect(self._reloadIfIdle,
                                Qt.ConnectionType.QueuedConnection)
        self._unsubscribe = []
        self._over = False
        self._watch()
        display_unit.subscribe(self._unitChanged)
        self.finished.connect(self._closed)
        self.reload()

    def _button(self, row, name: str, text: str, slot=None) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName(name)
        button.setAutoDefault(False)
        if slot is not None:
            button.clicked.connect(lambda _checked=False: slot())
        row.addWidget(button)
        return button

    # -- the case ------------------------------------------------------------- #

    def _watch(self):
        """Follow a change made anywhere else while the sheet is open."""
        subscribe = getattr(self._client, 'subscribe', None)
        if subscribe is None:
            return
        for event in (Event.TRANSACTION_APPLIED, Event.UNDONE, Event.REDONE):
            self._unsubscribe.append(subscribe(event, self._told))

    def _told(self, **_event):
        # May come from the thread the write ran on, so it is queued.
        self._elsewhere.emit()

    def _closed(self, *_args):
        self._over = True
        for stop in self._unsubscribe:
            stop()
        self._unsubscribe = []
        self.itemShown.emit(None)

    def _reloadIfIdle(self):
        if not self._busy and self._unsubscribe:
            self.reload()

    def reload(self, choose=None) -> None:
        """Read the items as the case holds them now.

        The chosen item stays chosen, and values typed and not applied yet
        stay on screen.
        """
        try:
            self._payload = dict(query(self._client, 'setup.items.list',
                                       {}).payload or {})
        except Exception as error:                           # noqa: BLE001
            inline_error.show(self, str(error))
            return
        typed, before = self._typed(), self.currentId()
        self._fillMenu()
        self._fillTree()
        if self._new is not None and choose is None:
            return
        item = self._treeItem(choose or before) or self._firstItem()
        self._setCurrent(item)
        self._show(self._rowOf(item))
        if self.currentId() == before:
            for key, value in typed.items():
                if key in self._editors:
                    self._editors[key].fill(value)

    def items(self) -> list:
        return list(self._payload.get('items') or ())

    def _rowOf(self, item):
        key = item.data(0, _ID) if item is not None else None
        return next((row for row in self.items() if row['id'] == key), None)

    def _fillTree(self):
        self._tree.blockSignals(True)
        self._tree.clear()
        heads: dict[str, QTreeWidgetItem] = {}
        for row in self.items():
            head = heads.get(row['section'])
            if head is None:
                head = QTreeWidgetItem([self.tr(row['section_title'])])
                head.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self._tree.addTopLevelItem(head)
                heads[row['section']] = head
            name = row['name'] or self.tr('(no name)')
            if row['removed']:
                name = self.tr('{0} (removed)').format(name)
            elif row['unresolved']:
                name = self.tr('{0} (not in the case)').format(name)
            item = QTreeWidgetItem(head, [name])
            item.setData(0, _ID, row['id'])
            item.setToolTip(0, '\n'.join(row['unresolved']) or name)
        self._tree.expandAll()
        self._tree.blockSignals(False)

    def _allItems(self):
        for index in range(self._tree.topLevelItemCount()):
            head = self._tree.topLevelItem(index)
            for child in range(head.childCount()):
                yield head.child(child)

    def _treeItem(self, item_id):
        return next((item for item in self._allItems()
                     if item.data(0, _ID) == item_id), None)

    def _firstItem(self):
        return next(self._allItems(), None)

    def _setCurrent(self, item):
        """Mark *item* in the list without acting on it as a pick."""
        self._tree.blockSignals(True)
        self._tree.setCurrentItem(item)
        self._tree.blockSignals(False)

    def _fillMenu(self):
        self._menu.clear()
        for entry in self._payload.get('can_add') or ():
            action = self._menu.addAction(self.tr(entry['label']))
            action.setObjectName('setupAdd_' + entry['kind'])
            action.triggered.connect(
                lambda _checked=False, kind=entry['kind']: self.startNew(kind))

    # -- the chosen item ------------------------------------------------------ #

    def currentId(self) -> str | None:                            # noqa: N802
        return self._row['id'] if self._row is not None else None

    def choose(self, item_id: str) -> bool:
        item = self._treeItem(item_id)
        if item is not None:
            self._tree.setCurrentItem(item)
        return item is not None

    def _picked(self, item, _before=None):
        if item is None or item.data(0, _ID) is None:
            return
        if self._row is not None and self._isChanged():
            # Leaving an item keeps what was typed, as Apply does; a value
            # that cannot be kept holds the sheet on its item.
            if self.problem():
                self._setCurrent(self._treeItem(self.currentId()))
                inline_error.show(self, self.problem())
                return
            self._send('setup.items.edit', {
                'item_id': self.currentId(), 'values': self._typed()},
                choose=item.data(0, _ID))
            return
        self._show(self._rowOf(item))

    def _show(self, row, new=None):
        """Build the right side for *row*, or for the item *new* to add."""
        inline_error.clear(self)
        self._row, self._new = row, new
        self._editors, self._resets, self._body = {}, {}, None
        gone = bool(row) and row['removed']
        host = QWidget()
        form = QFormLayout(host)
        for entry in (new or row or {}).get('fields') or ():
            if entry.get('read_only') or gone:
                self._words(form, 'setupShown_' + entry['key'],
                            self.tr(entry['label']), shown(entry))
                continue
            editor = ValueEditor(entry, host, required=new is not None)
            editor.changed.connect(self._valuesChanged)
            self._editors[entry['key']] = editor
            cell = QWidget(host)
            line = QHBoxLayout(cell)
            line.setContentsMargins(0, 0, 0, 0)
            line.addWidget(editor, 1)
            if row is not None and row['source'] == 'foamcad':
                line.addWidget(self._resetButton(entry, cell))
            form.addRow(self.tr(entry['label']), cell)
        if new is not None and new['kind'] == 'rotatingPart':
            self._body = QComboBox(host)
            self._body.setObjectName('setupBody')
            self._body.setAccessibleName(self.tr('Solid the part turns'))
            self._body.addItem(self.tr('None'), None)
            for solid in self._payload.get('bodies') or ():
                self._body.addItem(solid['name'] or str(solid['geometry_id']),
                                   str(solid['geometry_id']))
            form.addRow(self.tr('Solid'), self._body)
        if row is not None and row['section'] not in ('surfaces', 'regions'):
            # A surface or a region is named by its own row.
            linked = row['links']
            if row['section'] == 'rotatingParts':
                # DP-9273. The form for adding asks for the solid; the form
                # for changing says which one it is, read-only.
                self._words(form, 'setupSolid', self.tr('Solid'), ', '.join(
                    link['name'] for link in linked
                    if link['role'] == 'zone') or self.tr('None'))
                linked = [link for link in linked if link['role'] != 'zone']
            self._words(form, 'setupLinks', self.tr('Belongs to'), ', '.join(
                dict.fromkeys(link['name'] for link in linked)))
        # Not setWidget alone: that deletes the old side at once, and a
        # press of its reset arrow is still running in it.
        old = self._scroll.takeWidget()
        if old is not None:
            old.hide()
            old.deleteLater()
        self._scroll.setWidget(host)
        self._note.setText(self._noteText())
        self._note.setVisible(bool(self._note.text()))
        self._note.setProperty('foammeshStatus', 'warning' if row and row[
            'unresolved'] else None)
        self._valuesChanged()

    def _words(self, form, name: str, title: str, text: str):
        if not text:
            return
        label = QLabel(text)
        label.setObjectName(name)
        label.setWordWrap(True)
        label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow(title, label)

    def _noteText(self) -> str:
        row = self._row
        if self._new is not None:
            return self.tr('New: {0}').format(self.tr(self._new['label']))
        if row is None:
            return self.tr('The case holds no set-up data. A FoamCAD model '
                           'brings its own; Add makes one by hand.')
        if row['removed']:
            return self.tr('Removed: the export leaves it out.')
        return ' '.join(f'{text}.' for text in row['unresolved'])

    def _resetButton(self, entry, parent):
        from foammesh.view.theming.icons import load_themed_icon
        from foammesh.view.theming.status_colors import apply_sheet
        from foammesh.view.workflow_controls.field_widgets import (
            RESET_BUTTON_SIZE, RESET_ICON, RESET_ICON_SIZE)

        button = QToolButton(parent)
        button.setObjectName('setupReset_' + entry['key'])
        button.setIcon(load_themed_icon(RESET_ICON))
        button.setIconSize(QSize(RESET_ICON_SIZE, RESET_ICON_SIZE))
        button.setFixedSize(RESET_BUTTON_SIZE, RESET_BUTTON_SIZE)
        button.setAutoRaise(True)
        # The theme's button padding leaves no room for a 12 px picture.
        apply_sheet(button, 'QToolButton { padding: 0px; }')
        sent = shown({**entry, 'value': entry['sent'] if entry['edited']
                      else entry['value']})
        button.setToolTip(
            self.tr('Reset to FoamCAD: {0}').format(sent) if sent
            else self.tr('Reset to FoamCAD: not set'))
        button.setAccessibleName(
            self.tr('Reset {0} to FoamCAD').format(self.tr(entry['label'])))
        # Keeps its room while hidden, so the boxes do not move.
        policy = button.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        button.setSizePolicy(policy)
        button.clicked.connect(
            lambda _checked=False, key=entry['key']: self._resetOne(key))
        self._resets[entry['key']] = button
        return button

    def _typed(self) -> dict:
        """The values on screen that are not in the case yet."""
        return {key: editor.value() for key, editor in self._editors.items()
                if editor.isChanged()}

    def _isChanged(self) -> bool:
        return any(editor.isChanged() for editor in self._editors.values())

    def problem(self) -> str:
        """Why Apply is grey, or ``''``."""
        for editor in self._editors.values():
            text = editor.problem()
            if text:
                return f'{self.tr(editor.row["label"])}: {text}'
        name = self._editors.get('name')
        if self._new is not None and name is not None and not name.value():
            return self.tr('Name it.')
        return ''

    def _valuesChanged(self):
        row, new = self._row, self._new
        for key, button in self._resets.items():
            editor = self._editors[key]
            button.setVisible(bool(editor.row['edited'])
                              or editor.isChanged())
        gone = row is not None and row['removed']
        problem = self.problem()
        self._apply.setText(self.tr('Add') if new is not None
                            else self.tr('Apply'))
        self._apply.setToolTip(problem)
        self._apply.setEnabled(not problem and not self._busy and (
            new is not None or self._isChanged()))
        self._remove.setEnabled(row is not None and not gone)
        self._measure.setVisible(
            {'origin', 'axis'} <= set(self._editors))
        self._resetAll.setVisible(
            row is not None and row['source'] == 'foamcad'
            and (gone or row['edited']))
        self._resetAll.setText(self.tr('Put back') if gone
                               else self.tr('Reset to FoamCAD'))
        self._draw()

    def _draw(self):
        """Tell the viewport what is on screen."""
        source = self._new or self._row
        if source is None or source.get('removed'):
            self.itemShown.emit(None)
            return
        self.itemShown.emit({'section': source['section'], 'fields': [
            {'key': entry['key'], 'kind': entry['kind'],
             'value': (self._editors[entry['key']].value()
                       if entry['key'] in self._editors
                       else entry.get('value'))}
            for entry in source['fields']]})

    def _unitChanged(self):
        """Show the values in the new unit, the ones being typed too."""
        typed = self._typed()
        self._show(self._row, self._new)
        for key, value in typed.items():
            if key in self._editors:
                self._editors[key].fill(value)

    # -- add, apply, remove, reset, measure ------------------------------------ #

    def startNew(self, kind: str) -> bool:                        # noqa: N802
        """Show the values a new item of *kind* needs; Add writes it."""
        entry = next((one for one in self._payload.get('can_add') or ()
                      if one['kind'] == kind), None)
        if entry is None:
            return False
        low, high = ((self._bounds[:3], self._bounds[3:])
                     if self._bounds and len(self._bounds) == 6
                     else ((0.0,) * 3, (0.0,) * 3))
        start = {'point': list(display_unit.proposed(       # DP-8478
                     [(a + b) / 2 for a, b in zip(low, high)], low, high)),
                 'direction': [0.0, 0.0, 1.0], 'normal': [0.0, 0.0, 1.0],
                 'text': self._freeName(entry['label'])}
        self._setCurrent(None)
        self._show(None, {
            'kind': kind, 'label': entry['label'],
            'section': self._NEW_SECTION.get(kind, 'datums'),
            'fields': [{**field, 'value': start.get(field['kind'])}
                       for field in entry['fields']]})
        return True

    def _freeName(self, label: str) -> str:
        taken = {row['name'] for row in self.items()}
        stem = label.lower().replace(' ', '_')
        return next(name for name in (f'{stem}_{number}' for number in
                                      range(1, len(taken) + 2))
                    if name not in taken)

    def _applyClicked(self):
        if self.problem() or self._busy:
            return
        if self._new is None:
            values = self._typed()
            if values:
                self._send('setup.items.edit', {
                    'item_id': self.currentId(), 'values': values})
            return
        parameters = {'kind': self._new['kind'], 'values': {
            key: editor.value() for key, editor in self._editors.items()}}
        if self._body is not None and self._body.currentData():
            parameters['geometry_id'] = self._body.currentData()
        self._send('setup.items.add', parameters)

    def _removeClicked(self):
        if self._row is not None:
            self._send('setup.items.remove', {'item_id': self.currentId()})

    def _resetOne(self, key: str):
        editor = self._editors[key]
        if editor.row['edited']:
            self._reset([key])
            return
        # Typed and not applied: the case still holds FoamCAD's value.
        editor.setValue(editor.row['value'])
        self._valuesChanged()

    def _reset(self, keys):
        if self._row is None:
            return
        parameters = {'item_id': self.currentId()}
        if keys:
            parameters['fields'] = list(keys)
        self._send('setup.items.reset', parameters)

    def _measureClicked(self):
        inline_error.clear(self)
        surfaces = [str(key) for key in self._surfaces() or ()]
        if not surfaces:
            inline_error.show(self, self.tr(
                'Select the round surfaces of the part in the tree or the '
                'viewport first.'))
            return
        try:
            found = query(self._client, 'setup.items.measure',
                          {'surfaces': surfaces}).payload
        except Exception as error:                           # noqa: BLE001
            inline_error.show(self, str(error))
            return
        for key in ('origin', 'axis'):
            self._editors[key].fill(_measured(found[key]))

    def _send(self, operation: str, parameters: dict, *, choose=None):
        """Write through *operation*, then show the item it wrote."""
        inline_error.clear(self)
        busy = busy_refusal()
        if busy:
            if choose is not None:
                self._setCurrent(self._treeItem(self.currentId()))
            inline_error.show(self, busy)
            return
        self._busy = True
        guard = commit_guard(self._apply, self._remove, self._resetAll)
        guard.__enter__()

        def done(result):
            guard.__exit__(None, None, None)
            self._busy = False
            if self._over:
                # The page closed the sheet while the write ran.
                return
            if getattr(result, 'status', '') != 'accepted':
                if choose is not None:
                    self._setCurrent(self._treeItem(self.currentId()))
                self._valuesChanged()
                inline_error.show(
                    self, str(getattr(result, 'message', '') or self.tr(
                        'The set-up data was not changed.')))
                return
            # What was written is in the case now. A value typed and not
            # written (the reset of another one) stays on screen.
            for key in (parameters.get('fields') or list(self._editors)):
                self._editors.pop(key, None)
            self._resets = {}
            self.reload(choose or (result.payload or {}).get('item_id'))

        submit(self._client, operation, parameters, then=done)


__all__ = ('SetupSheet', 'ValueEditor', 'shown', 'unit_of')
