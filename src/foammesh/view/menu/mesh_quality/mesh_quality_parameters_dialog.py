#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The mesh-quality record, edited from the Mesh menu.

Plan 30 WP-04 (F-29). This dialog and the snappy QA page
(``ui_location = workflow.quality``) edit the same ``meshQuality`` record, but
each carried its own hand-written list of which leaves that record has: this
one sixteen ``getValue``/``setValue`` pairs plus an eleven-name ``RELAXED``
tuple, the page a twenty-seven-entry tuple of semantic ids. Nothing checked
that the two lists agreed, so "the QA page shows the numbers the summary
shows" was a coincidence maintained by hand (R191).

Both editors now take their field list from :mod:`foammesh.core.quality.policy`
-- one tuple, one order -- so agreeing is what the code does rather than what
someone remembered to do.

DP-6621 (dialog review 2026-12-04). One row per quantity, Strict | Relaxed |
unit, so the dialog no longer needs a scroll bar. Every box takes only a
number in the quantity's own range (the schema's), and the checks OpenFOAM
switches off with a magic number (``-1``, ``-1e30``) have an "Off" tick
instead. The record still receives exactly that number when Off is ticked:
the conversion happens here, at the boundary, and the stored format is
unchanged. A value already saved outside the range is shown, flagged and kept
as it is unless the person changes it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import Qt, Signal
from shiboken6 import isValid
from PySide6.QtWidgets import (  # noqa: F401 (tests patch QMessageBox)
    QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QSizePolicy, QWidget)

from widgets import async_message_box as messages
from widgets.typed_number import NumberValidator, read_number

from foammesh.support.simple_db.simple_schema import ValidationError

from foammesh.app import app
from foammesh.core.facade.errors import FacadeError
from foammesh.core.facade.fields import REGISTRY
from foammesh.core.quality.policy import (
    NOT_INHERITED_BY_RELAXED,
    OPTIONAL_LIMITS,
    RELAXABLE_LIMITS,
    RELAXED_WITH_DEFAULT,
    STORAGE_ROOT,
    TIER_RELAXED,
    TIER_STRICT,
    storage_paths,
)
from foammesh.view.quality_tier_note import TierNote, tier_tag
from foammesh.view import inline_error
from foammesh.view.theming.metrics import GAP, GAP_SECTION, place_unit
from .mesh_quality_parameters_dialog_ui import Ui_MeshQualityParametersDialog
from widgets.layout_widgets import form_widgets

#: The narrowest one number box of the table is drawn. The real width is
#: measured from the font and the theme's box padding (`_box_width`).
BOX_WIDTH = 72
#: Width of the unit column.
UNIT_WIDTH = 30
#: DP-6621 (live capture 2026-12-04). "same as strict" was cut to
#: "same as st..." in a 92 px box; the column header already says Relaxed.
RELAXED_PLACEHOLDER = 'as strict'
#: The texts a box must show whole: its placeholder and the longest limits.
_BOX_SAMPLES = (RELAXED_PLACEHOLDER, '0.000001', '-1e-15')
#: Rows per column: the limits stand in two columns side by side, so the
#: dialog opens about 420 px tall with no scroll bar (DP-6621).
COLUMNS = 2
#: A long limit name wraps after about this many average characters.
LABEL_CHARS = 18
#: Space between the rows of one column.
ROW_GAP = 4


def _box_width(parent) -> int:
    """The width that shows every sample whole in this theme's line edit.

    One polished probe box gives the frame and padding the style sheet adds
    (``QLineEdit.sizeHint`` is 17 x-widths plus exactly that), so the width
    follows the font and the theme rather than a guessed number.
    """
    probe = QLineEdit(parent)
    probe.ensurePolished()
    metrics = probe.fontMetrics()
    padding = probe.sizeHint().width() - 17 * metrics.horizontalAdvance('x')
    text = max(metrics.horizontalAdvance(sample) for sample in _BOX_SAMPLES)
    probe.setParent(None)
    probe.deleteLater()
    return max(BOX_WIDTH, text + padding + 4)


@dataclass(frozen=True)
class LimitRange:
    """The values a limit can take, from ``configurations_schema``.

    ``off`` is the number OpenFOAM reads as "check off", written when the Off
    tick is set; ``is_off`` says which stored numbers already mean off.
    """

    low: Optional[float] = None
    high: Optional[float] = None
    low_open: bool = False
    high_open: bool = False
    integer: bool = False
    off: Optional[str] = None
    off_below: Optional[float] = None
    off_at_or_below: Optional[float] = None

    def contains(self, value: float) -> bool:
        if math.isnan(value) or math.isinf(value):
            return False
        if self.integer and value != int(value):
            return False
        if self.low is not None and (value < self.low
                                     or (self.low_open and value == self.low)):
            return False
        if self.high is not None and (value > self.high
                                      or (self.high_open and value == self.high)):
            return False
        return True

    def is_off(self, value: float) -> bool:
        if self.off is None:
            return False
        if self.off_at_or_below is not None and value <= self.off_at_or_below:
            return True
        return self.off_below is not None and value < self.off_below

    def off_edge_hidden(self) -> bool:
        """True when the floor is the switch-off edge, not a real limit.

        DP-6621 (live capture 2026-12-04). A volume or tet quality is off at
        about -1e30; the floor at -1e29 only keeps a typed number from
        switching the check off by accident. That number is never said: a
        raw sentinel must not reach a tooltip or a rule.
        """
        return (self.off_at_or_below is not None and self.low is not None
                and self.low == self.off_at_or_below
                and abs(self.off_at_or_below) >= 1e20)

    def describe(self, off_tick: bool = True) -> str:
        if self.integer:
            return 'a whole number, 0 or more'
        if self.off_edge_hidden() and self.high is None:
            return ('any number (tick Off to switch the check off)' if off_tick
                    else 'any number that leaves the check on')
        if self.low is not None and self.high is not None:
            if self.low_open and self.high_open:
                return f'a number above {_g(self.low)} and below {_g(self.high)}'
            return f'a number from {_g(self.low)} to {_g(self.high)}'
        if self.low is not None:
            return (f'a number above {_g(self.low)}' if self.low_open
                    else f'a number of {_g(self.low)} or more')
        return 'a number'


def _g(value: float) -> str:
    return format(value, 'g')


#: DP-6621. The checks OpenFOAM switches off with a magic number, the number
#: written when Off is ticked, and which saved numbers already mean "off".
#: A skewness of 0 or less skips the check (``motionSmootherAlgoCheck``); a
#: very negative volume or tet quality, or a negative collapse ratio or face
#: area, does the same. Keyed by keyword: the list of leaves this dialog edits
#: is the quality policy's (``storage_paths``), never a list kept here.
SWITCH_OFF = dict(
    maxBoundarySkewness=('-1', 'at_or_below', 0.0),
    maxInternalSkewness=('-1', 'at_or_below', 0.0),
    minVol=('-1e30', 'at_or_below', -1e29),
    minTetQuality=('-1e30', 'at_or_below', -1e29),
    minVolCollapseRatio=('-1', 'below', 0.0),
    minArea=('-1', 'below', 0.0),
)


def limit_range(name: str, relaxed: bool = False) -> LimitRange:
    """The range of one limit, read from ``configurations_schema``.

    The schema is the one place the ranges live (DP-597): the angles are
    0-180 (180 switches the check off), a twist is -1..1, a face weight is
    at most one half, and ``errorReduction`` lies strictly between 0 and 1.
    Two things are added at the boundary, never stored: a limit with a
    switch-off number takes only the values that leave the check on (a
    skewness above 0, a collapse ratio of 0 or more), and a limit capped at
    1 or below with no floor in the schema (determinant, face weight, volume
    ratio) starts at 0.
    """
    from foammesh.db.configurations_schema import schema
    from foammesh.support.simple_db.simple_schema import IntType

    block = schema.get(STORAGE_ROOT, {})
    if relaxed and isinstance(block.get('relaxed'), dict):
        kind = block['relaxed'].get(name) or block.get(name)
    else:
        kind = block.get(name)
    low = getattr(kind, '_lowLimit', None)
    high = getattr(kind, '_highLimit', None)
    low_open = not getattr(kind, '_lowLimitInclusive', True)
    high_open = not getattr(kind, '_highLimitInclusive', True)
    integer = isinstance(kind, IntType)
    off = off_at_or_below = off_below = None
    switch = SWITCH_OFF.get(name)
    if switch is not None:
        off, rule, edge = switch
        if rule == 'at_or_below':
            off_at_or_below = edge
            if low is None or low <= edge:
                low, low_open = edge, True
        else:
            off_below = edge
            if low is None or low < edge:
                low, low_open = edge, False
    if low is None and high is not None and high <= 1:
        low, low_open = 0.0, False
    return LimitRange(
        None if low is None else float(low),
        None if high is None else float(high),
        low_open, high_open, integer, off, off_below, off_at_or_below)


#: One validator per kind, shared by every box (a line edit does not own the
#: validator it is given). A box each was 29 Python objects per dialog, and
#: the extra garbage-collection passes showed in the CP10 build p95.
_VALIDATORS: dict = {}


def _number_validator(integer: bool) -> NumberValidator:
    validator = _VALIDATORS.get(integer)
    if validator is None or not isValid(validator):
        validator = _VALIDATORS[integer] = NumberValidator(whole=integer)
    return validator


class LimitEdit(QLineEdit):
    """One limit's number box: a number in the limit's range, or empty.

    Built here rather than from ``LimitedNumber`` (limited_inputs): these
    limits run from ``1e-15`` to ``1e30`` and are typed in scientific
    notation, and a relaxed box has a real empty state ("same as strict"),
    neither of which a spin box can hold.
    """

    def __init__(self, limit: LimitRange, *, empty_ok: bool, parent=None,
                 width: int = BOX_WIDTH):
        super().__init__(parent)
        self.limit = limit
        self.empty_ok = empty_ok
        #: The text the record held when the dialog opened.
        self.loaded = ''
        #: True when the record held no value here when the dialog opened.
        self.loaded_empty = False
        #: True when an "Off" tick stands beside this box.
        self.off_tick = False
        self.setValidator(_number_validator(limit.integer))
        self.setFixedWidth(width)

    def number(self) -> float:
        """What is typed (DP-8926); ``ValueError`` when it is no number."""
        return float(read_number(self.text(), self.limit.integer))

    def plainText(self) -> str:  # noqa: N802
        """The text as the record keeps it: a number with a point."""
        return self.validator().fixup(self.text())

    def focusOutEvent(self, event) -> None:  # noqa: N802
        self._write_plain()
        super().focusOutEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._write_plain()
        super().keyPressEvent(event)

    def _write_plain(self) -> None:
        plain = self.plainText()
        if plain != self.text():
            self.setText(plain)

    def kept(self) -> bool:
        """The saved value, untouched: written back as it was."""
        return bool(self.loaded) and self.text().strip() == self.loaded.strip()

    def out_of_range(self) -> bool:
        try:
            value = self.number()
        except ValueError:
            return False
        return not self.limit.contains(value)

    def problem(self) -> str:
        text = self.text().strip()
        if not text:
            # A record that never held this limit may leave it empty: the
            # dialog writes nothing and the mesher keeps its own default.
            return '' if (self.empty_ok or self.loaded_empty) else 'enter a value'
        if self.kept():
            return ''
        try:
            value = self.number()
        except ValueError as error:
            if ',' in text:
                return str(error)           # 1,500: write 1.5 or 1500
            return f'enter {self.limit.describe(self.off_tick)}'
        if not self.limit.contains(value):
            if self.limit.off_edge_hidden() and value <= self.limit.low:
                # DP-6621. A number that low means "off" to the mesher.
                return ('a number that low switches the check off: tick Off '
                        'instead' if self.off_tick else
                        'a number that low switches the check off; leave the '
                        'box empty to use the Strict value')
            return f'enter {self.limit.describe(self.off_tick)}'
        return ''


_OFF_COLUMN: dict = {}


def _off_column_width(text: str) -> int:
    """The width of the "Off" tick column, measured once per wording."""
    width = _OFF_COLUMN.get(text)
    if width is None:
        probe = QCheckBox(text)
        width = _OFF_COLUMN[text] = probe.sizeHint().width() + 2
        probe.deleteLater()
    return width


class LimitCell(QWidget):
    """A box and, where OpenFOAM has a switch-off value, its "Off" tick.

    ``text()`` / ``setText()`` speak the record's own strings, so the record,
    the tests and any script read and write exactly what the dictionary gets:
    with Off ticked ``text()`` is the switch-off number (``-1``, ``-1e30``),
    or empty for a limit that is off by being absent.
    """

    changed = Signal()

    def __init__(self, path: str, limit: LimitRange, *, relaxed: bool,
                 optional: bool, off_column: int, parent=None,
                 box_width: int = BOX_WIDTH):
        super().__init__(parent)
        self.path = path
        self.relaxed = relaxed
        self.optional = optional
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        name = path.rsplit('/', 1)[-1]
        empty_ok = (relaxed and name not in RELAXED_WITH_DEFAULT)
        self.edit = LimitEdit(limit, empty_ok=empty_ok, parent=self,
                              width=box_width)
        self.edit.setObjectName(f'{name}Relaxed' if relaxed else name)
        layout.addWidget(self.edit)
        self.off = None
        has_off = not relaxed and (limit.off is not None or optional)
        if has_off:
            self.off = QCheckBox(self.tr('Off'), self)
            self.off.setObjectName(f'{name}Off')
            # DP-6621. Says what Off does, never the number it writes.
            self.off.setToolTip(
                self.tr('Switch this check off: the mesher is given no '
                        'value for it.') if limit.off is None
                else self.tr('Switch this check off: the mesher is given '
                             'the value that tells it to skip the check.'))
            self.off.setFixedWidth(off_column)
            layout.addWidget(self.off)
            self.edit.off_tick = True
            self.off.toggled.connect(self._offToggled)
        elif not relaxed:
            # A blank space, not a widget: 29 rows of empty widgets made the
            # dialog slow to build (CP10 dialog latency gate).
            # DP-6651: a box layout puts no spacing beside a spacer item, so
            # the blank takes the gap a tick would have had as well; without
            # it these cells were GAP narrower and their Relaxed boxes stood
            # about 7 px left of the others.
            layout.addSpacing(GAP + off_column)
        self._offLoaded = False
        self._loadedOffText = ''
        # Signal to signal: no Python closure per box (CP10 build p95).
        self.edit.textChanged.connect(self.changed)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    # -- the record's strings --------------------------------------------- #

    def isOff(self) -> bool:  # noqa: N802
        return self.off is not None and self.off.isChecked()

    def text(self) -> str:
        if self.isOff():
            if self._offLoaded and self._loadedOffText:
                return self._loadedOffText
            return self.edit.limit.off or ''
        return self.edit.plainText()

    def setText(self, text) -> None:  # noqa: N802
        text = '' if text is None else str(text)
        stripped = text.strip()
        if self.off is not None:
            off = False
            if not stripped:
                off = self.optional
            else:
                try:
                    off = self.edit.limit.is_off(float(stripped))
                except ValueError:
                    off = False
            if off:
                self.edit.blockSignals(True)
                self.edit.clear()
                self.edit.blockSignals(False)
                self.off.setChecked(True)
                self.edit.setEnabled(False)
                self.changed.emit()
                return
            self.off.blockSignals(True)
            self.off.setChecked(False)
            self.off.blockSignals(False)
            self.edit.setEnabled(True)
        self.edit.setText(text)
        self.changed.emit()

    def load(self, text) -> None:
        """Show the value the record holds, and remember it as saved."""
        text = '' if text is None else str(text)
        self.setText(text)
        self._offLoaded = self.isOff()
        self._loadedOffText = text.strip() if self._offLoaded else ''
        self.edit.loaded = '' if self._offLoaded else text.strip()
        self.edit.loaded_empty = not text.strip()
        self.refresh()

    def stored(self):
        """What the record gets: a string, or ``None`` for "not set"."""
        if self.isOff():
            return None if self.edit.limit.off is None else self.text()
        text = self.edit.plainText().strip()
        return text or None

    # -- what a person sees ------------------------------------------------ #

    def placeholderText(self) -> str:  # noqa: N802
        return self.edit.placeholderText()

    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        self.edit.setPlaceholderText(text)

    def toolTip(self) -> str:  # noqa: N802
        return self.edit.toolTip()

    def setToolTip(self, text: str) -> None:  # noqa: N802
        self.edit.setToolTip(text)

    def problem(self) -> str:
        return '' if self.isOff() else self.edit.problem()

    def flagged(self) -> bool:
        """A saved value outside the range, kept because it was not touched."""
        return not self.isOff() and self.edit.kept() and self.edit.out_of_range()

    def refresh(self) -> None:
        state = 'error' if self.problem() else ('warning' if self.flagged() else '')
        if (self.edit.property('foammeshState') or '') != state:
            self.edit.setProperty('foammeshState', state)
            if not self.edit.testAttribute(Qt.WidgetAttribute.WA_WState_Polished):
                # Not shown yet: Qt polishes it with the property set. A
                # re-polish of every box while the dialog was being built was
                # a third of its constructor (CP10 dialog latency gate).
                return
            self.edit.style().unpolish(self.edit)
            self.edit.style().polish(self.edit)

    def _offToggled(self, off: bool) -> None:
        self.edit.setEnabled(not off)
        if off:
            self.edit.setPlaceholderText(self.tr('off'))
        else:
            self.edit.setPlaceholderText('')
        self.changed.emit()


class MeshQualityParametersDialog(QDialog):
    # Plan 29 WP7.4. The thresholds that had a strict box and no relaxed one.
    # snappyLayerDriver merges the relaxed sub-dictionary over the strict one,
    # so a key left out of relaxed keeps its strict value -- which is what an
    # empty box here means. The list is the policy's now, not a second copy.
    RELAXED = RELAXABLE_LIMITS

    def __init__(self, parent):
        super().__init__(parent)
        self._ui = Ui_MeshQualityParametersDialog()
        self._ui.setupUi(self)
        # DP-6621. The Designer rows (two per limit, a free-text box each) go;
        # the same form holds one row per limit instead. DP-213/UF15 still
        # hold: minTriangleTwist has no row (v13 has no key for it) and
        # minFaceFlatness has one, bound through the quality policy.
        form = self._ui.formLayout
        # DP-213 took two rows out of the form as "not consumed by
        # Foundation 13 snappy mesh quality". That was right for
        # `minTriangleTwist`, which v13 has no key for, so its row stays
        # out. It was wrong for `minFaceFlatness`: v13's
        # `meshCheck::checkMesh` (src/meshCheck/checkMesh.C:78-83) runs the
        # flatness check whenever the key is present (Plan 37 UF15), so it
        # has a row below, bound through the quality policy.
        form.removeRow(self._ui.minTriangleTwist)
        # DP-6621. The remaining Designer rows (two per limit, a free-text
        # box each) give way to one row per limit, built below.
        while form.rowCount():
            form.removeRow(0)

        #: Storage path (relative to ``meshQuality``) -> the cell editing it.
        self._editors: dict[str, LimitCell] = {}
        #: The same keys -> the label the user sees, for validation messages.
        self._titles: dict[str, str] = {}
        self._buildEditors()
        #: The relaxed boxes under their leaf name, for the tests and the
        #: harness that walk them.
        self._relaxed = {path.split('/', 1)[1]: edit
                         for path, edit in self._editors.items()
                         if path.startswith('relaxed/')}

        # Plan 44 MF26. The sheet look: a caps title, the 78 px label column
        # and the buttons on the right, Cancel then OK.
        self.sheetTitle = messages.makeSheet(self, self.windowTitle())
        for column in self._forms:
            messages.labelGrid(column)
            # DP-6621. Compact rows: the sheet's 8 px between rows made
            # sixteen limits 722 px tall.
            column.setVerticalSpacing(ROW_GAP)
        self._narrowLabels()

        self._rule = QLabel(self)
        self._rule.setObjectName('meshQualityRule')
        self._rule.setWordWrap(True)
        self._rule.setProperty('foammeshTone', 'secondary')
        layout = self.layout()
        layout.insertWidget(layout.indexOf(self._ui.buttonBox), self._rule)

        self._dbElement = app.facadeClient.checkout(STORAGE_ROOT)
        for path, cell in self._editors.items():
            cell.load(self._dbElement.getValue(path))
        for cell in self._editors.values():
            cell.changed.connect(self._refresh)
        self._refresh()
        # DP-6621. Open at the height the rows need (about 420 px), not the
        # Designer's 564 px: the layout grows a top-level to its minimum on
        # show, so asking for nothing here costs no layout pass now (the
        # CP10 dialog latency gate times this constructor).
        self.resize(1, 1)

    # -- building ---------------------------------------------------------- #

    def _buildEditors(self):
        """One row per limit the policy says this record has.

        DP-170. The label is the registry's, not a second wording typed into
        Designer beside the same field.

        DP-6621 (live capture 2026-12-04). One column of sixteen rows opened
        722 px tall and still scrolled. The rows now stand in two columns
        side by side, each headed Strict gate | Relaxed gate, so the dialog
        opens about 420 px tall with nothing to scroll. The left column is
        the Designer form (``_ui.formLayout``); the right one is a second
        form beside it, built the same way.
        """
        form = self._ui.formLayout
        form.setContentsMargins(0, 0, 0, 0)
        prefix = f'{STORAGE_ROOT}/'
        paths = [full[len(prefix):] for full in storage_paths()]
        relaxed_names = {path.split('/', 1)[1] for path in paths
                         if path.startswith('relaxed/')}
        off_column = _off_column_width(self.tr('Off'))
        self._offColumn = off_column
        self._boxWidth = box_width = _box_width(self)
        rows = {}
        for path in paths:
            relaxed = path.startswith('relaxed/')
            name = path.rsplit('/', 1)[-1]
            full = f'{prefix}{path}'
            title = self._registryTitle(full) or name
            limit = limit_range(name, relaxed)
            optional = (path in OPTIONAL_LIMITS) or (
                relaxed and name not in RELAXED_WITH_DEFAULT)
            cell = LimitCell(path, limit, relaxed=relaxed, optional=optional,
                             off_column=off_column, parent=self,
                             box_width=box_width)
            self._editors[path] = cell
            self._titles[path] = title
            if relaxed:
                if name in NOT_INHERITED_BY_RELAXED:
                    # Plan 37 UF15. OpenFOAM 13 finds this key in the relaxed
                    # block without looking at the strict one, so "same as
                    # strict" would be a promise the mesher does not keep.
                    cell.setPlaceholderText(self.tr('off'))
                    cell.setToolTip(self.tr(
                        'Limit used only in the phases snappyHexMesh is '
                        'allowed to relax, layer addition above all. This one '
                        'does not inherit the strict value: leave it empty and '
                        'there is no such check in those phases. Takes {0}.')
                        .format(limit.describe(False)))
                elif name in RELAXED_WITH_DEFAULT:
                    cell.setToolTip(self.tr(
                        'Limit used only in the phases snappyHexMesh is '
                        'allowed to relax, layer addition above all. Takes '
                        '{0}.').format(limit.describe(False)))
                else:
                    cell.setPlaceholderText(self.tr(RELAXED_PLACEHOLDER))
                    cell.setToolTip(self.tr(
                        'Limit used only in the phases snappyHexMesh is '
                        'allowed to relax, layer addition above all. Leave '
                        'empty and the strict limit governs there too. Takes '
                        '{0}.').format(limit.describe(False)))
            else:
                cell.setToolTip(self.tr('Takes {0}.').format(
                    limit.describe(cell.off is not None)))
            row = rows.setdefault(name, {'strict': None, 'relaxed': None,
                                         'title': None})
            row['relaxed' if relaxed else 'strict'] = cell
            if not relaxed:
                row['title'] = title
        built = []
        for name, row in rows.items():
            strict = row['strict']
            if strict is None:
                continue
            descriptor = REGISTRY.by_storage_path(f'{prefix}{name}')
            unit = descriptor.unit if descriptor else ''
            built.append((row['title'], strict, row['relaxed'], unit,
                          name in relaxed_names))
        self._buildColumns(built)
        self._markTiers()

    def _buildColumns(self, built):
        """Lay the rows out in ``COLUMNS`` forms side by side."""
        left = self._ui.formLayout
        host = self._ui.widget
        right_host = QWidget(self)
        right_host.setObjectName('meshQualityRightColumn')
        right = QFormLayout(right_host)
        right.setContentsMargins(0, 0, 0, 0)
        #: The forms the rows stand in, left to right.
        self._forms = [left, right]
        columns = QWidget(self)
        columns.setObjectName('meshQualityColumns')
        across = QHBoxLayout(columns)
        across.setContentsMargins(0, 0, 0, 0)
        # Two section gaps between the columns (DP-194: a step of the scale).
        across.setSpacing(GAP_SECTION * 2)
        layout = self.layout()
        index = layout.indexOf(host)
        layout.removeWidget(host)
        host.setParent(columns)
        right_host.setParent(columns)
        across.addWidget(host, 0, Qt.AlignmentFlag.AlignTop)
        across.addWidget(right_host, 0, Qt.AlignmentFlag.AlignTop)
        across.addStretch(1)
        layout.insertWidget(max(index, 0), columns)
        self._columns = columns
        per_column = -(-len(built) // COLUMNS)
        self._headers = []
        for number, form in enumerate(self._forms):
            header = self._headerRow(
                'meshQualityHeader' if number == 0
                else f'meshQualityHeader{number + 1}')
            self._headers.append(header)
            form.addRow('', header)
            for title, strict, relaxed, unit, has_relaxed in \
                    built[number * per_column:(number + 1) * per_column]:
                form.addRow(title, self._limitRow(strict, relaxed, unit,
                                                  has_relaxed))
        #: The first column's header, and its two tags.
        self._header = self._headers[0]

    def _narrowLabels(self):
        """DP-6621. A long name wraps onto a second line instead of widening
        its column (``labelGrid`` sized every label to its full text, so one
        long name set the width of the whole form). Both columns share one
        label width, so their boxes stand in line."""
        widest = self.fontMetrics().averageCharWidth() * LABEL_CHARS
        labels = []
        for form in self._forms:
            for label in form_widgets(form, QFormLayout.ItemRole.LabelRole):
                if isinstance(label, QLabel):
                    label.setWordWrap(True)
                    label.setMaximumWidth(widest)
                    labels.append(label)
        column = min(widest, max([label.minimumWidth() for label in labels]
                                 + [messages.SHEET_LABEL_WIDTH]))
        for label in labels:
            label.setMinimumWidth(column)
            if label.fontMetrics().horizontalAdvance(label.text()) > column:
                # A top-level's minimum height ignores height-for-width, so
                # a wrapped name would get one line's height and lose its
                # second line: ask for both lines outright.
                label.setMinimumHeight(label.heightForWidth(column))

    def _headerRow(self, name):
        widget = QWidget(self)
        widget.setObjectName(name)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        # Plan 40 UXD9 (N7) / DP-6621. The two tier tags head their columns,
        # so they no longer push the first boxes out of line.
        strict = tier_tag(TIER_STRICT, widget)
        strict.setFixedWidth(self._boxWidth + GAP + self._offColumn)
        relaxed = tier_tag(TIER_RELAXED, widget)
        relaxed.setFixedWidth(self._boxWidth)
        layout.addWidget(strict)
        layout.addWidget(relaxed)
        layout.addSpacing(UNIT_WIDTH)
        layout.addStretch(1)
        if not hasattr(self, '_tierTags'):
            self._tierTags = {TIER_STRICT: strict, TIER_RELAXED: relaxed}
        return widget

    def _limitRow(self, strict, relaxed, unit, has_relaxed):
        widget = QWidget(self)
        widget.setObjectName(f'{strict.path}Row')
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        strict.setParent(widget)
        layout.addWidget(strict)
        if relaxed is not None:
            relaxed.setParent(widget)
            layout.addWidget(relaxed)
        else:
            spacer = QWidget(widget)
            spacer.setFixedWidth(self._boxWidth)
            layout.addWidget(spacer)
        # DP-198: the unit stands beside the last box of the row, in the
        # one unit column every form uses.
        last = relaxed if relaxed is not None else spacer
        label = place_unit(last, unit or '')
        label.setFixedWidth(UNIT_WIDTH)
        layout.addStretch(1)
        return widget

    def _markTiers(self):
        """Plan 40 UXD9 (N7). Say which tier of max non-orthogonality is which.

        Three values stay three (65 strict gate, 70 checkMesh report, 75
        relaxed gate). The two columns this dialog edits are headed by their
        tags; the line above the columns names all three and where the
        third is edited. DP-6621: the line spans both columns, so it is one
        line, not three.
        """
        self._tierNote = TierNote('', app.facadeClient, self)
        layout = self.layout()
        layout.insertWidget(layout.indexOf(self._columns), self._tierNote)

    def tier_tags(self) -> dict:
        return {tier: tag.text() for tier, tag in self._tierTags.items()}

    def _registryTitle(self, storage_path):
        """The one name this field has (DP-170, DP-198)."""
        descriptor = REGISTRY.by_storage_path(storage_path)
        return '' if descriptor is None else descriptor.title

    # -- checking ---------------------------------------------------------- #

    def problems(self) -> list[str]:
        """Every value that cannot be right, as "<name>: <rule>"."""
        return [f'{self._titles[path]}: {cell.problem()}'
                for path, cell in self._editors.items() if cell.problem()]

    def _refresh(self, *_):
        problems = self.problems()
        flagged = [self._titles[path] for path, cell in self._editors.items()
                   if cell.flagged()]
        for cell in self._editors.values():
            cell.refresh()
        ok = self._ui.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        if ok is not None:
            ok.setEnabled(not problems)
        if problems:
            self._rule.setText(problems[0] + '.')
            self._rule.setProperty('foammeshTone', 'error')
        elif flagged:
            self._rule.setText(self.tr(
                'Saved outside the usual range and kept as it is unless you '
                'change it: {0}.').format(', '.join(flagged)))
            self._rule.setProperty('foammeshTone', 'warning')
        else:
            self._rule.setText(self.tr(
                'Off switches a check off. An empty Relaxed box uses the '
                'Strict value.'))
            self._rule.setProperty('foammeshTone', 'secondary')

    def accept(self):
        problems = self.problems()
        if problems:
            inline_error.show(self, problems[0] + '.')
            return
        try:
            for path, cell in self._editors.items():
                # ``stored()`` is None for an empty relaxed box (unset means
                # "the strict limit governs here too", snappyHexMesh's own
                # rule) and for minFaceFlatness left Off (Plan 37 UF15: no
                # shipped value, so the key is not written and the check
                # stays off); the switch-off number when Off is ticked on a
                # limit that has one; else the text as typed or as saved.
                self._dbElement.setValue(path, cell.stored(), self._titles[path])

            # C31-12. One of the two synchronous facade calls left in the
            # view, and it stays synchronous on purpose: this dialog closes by
            # returning from `accept()`, and it must stay open when the commit
            # is refused. Scheduling the write would close the dialog first
            # and discover the refusal afterwards, with the values gone.
            app.facadeClient.commit_working_copy_sync(
                self._dbElement, action='update mesh quality parameters')

            super().accept()
        except ValidationError as e:
            inline_error.show(self, e.toMessage())
        except FacadeError as error:
            # DP-9087. A finished step is locked: OK did nothing and said
            # nothing, and the change was lost on Cancel.
            inline_error.show(self, self._refusedWords(error))

    def _refusedWords(self, error) -> str:
        details = getattr(error, 'details', None) or {}
        titles = details.get('titles') if isinstance(details, dict) else None
        if not titles or not details.get('unlock_operation'):
            return str(error)
        return self.tr(
            'Not saved: {0} is locked. Press Cancel, unlock that step, then '
            'change the thresholds.').format(', '.join(map(str, titles)))
