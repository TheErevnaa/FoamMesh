"""Compact structured dialogs for U3 mesh operations."""
from __future__ import annotations

import dataclasses
import math
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QAbstractItemView, QAbstractScrollArea, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QMessageBox, QPushButton,
    QPlainTextEdit, QSizePolicy, QStyledItemDelegate, QTabWidget,
    QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.mesh import MeshBounds, MeshInfo, MeshInfoService, MeshTransformRequest, parse_vector
from foammesh.core.mesh.transform import (
    TRANSFORM_REFUSALS, parse_scale, transform_refusal)
from foammesh.core.quality import QualityReport
from foammesh.core.quality.level import (
    LEVEL_MARKS, UNCHECKED, judge_result, level_word, metric_level)
from foammesh.core.quality.verdict import facts_of_result
from foammesh.view.theming.metrics import unit_cell
from foammesh.view.theming.status_colors import set_status
from foammesh.view.widgets.limited_inputs import (
    DirectionPicker, LengthVectorRow, LimitedNumber, VectorRow, coordinate_box_width,
    tidy_bytes, tidy_number, tidy_time,
)
from foammesh.view.workflow_controls.scope_pick import breakable
from widgets import async_message_box as messages
from widgets import async_dialog

# QFileDialog stays importable from here: the tests patch it through this
# module.
__all__ = ['MeshInfoDialog', 'QualityDashboardDialog', 'TransformDialog',
           'QFileDialog']

#: DP-6600. Scale, Translate and Rotate open at one width.
TRANSFORM_DIALOG_WIDTH = 420
AXES = ('X', 'Y', 'Z')


#: DP-6660. The marks a recommendation's text may start with, stripped before
#: it is listed; a set of characters, not words, so each stands alone.
_LIST_MARKS = ''.join(('-', '→', '>', '*', ' '))

def _readonly_text(text: str) -> QPlainTextEdit:
    widget = QPlainTextEdit(text)
    widget.setReadOnly(True)
    return widget


def _earlier_note(parent, text: str) -> QLabel:
    """DP-8004. The line over a report that stayed open while the mesh went
    on: what stands below is of another mesh than the one shown."""
    note = QLabel(text, parent)
    note.setProperty('meshThere', text)
    note.setObjectName('ofAnEarlierMesh')
    note.setWordWrap(True)
    set_status(note, 'warning')
    note.setVisible(False)
    return note


def _say_no_mesh(note: QLabel, gone: bool) -> None:
    """DP-7995. The mesh was deleted and there is none to look at instead."""
    note.setText(note.tr('The case has no mesh now. What stands here is of '
                         'the mesh it had before.')
                 if gone else str(note.property('meshThere')))


def _put(table, row, column, value, *, numeric: bool = False) -> None:
    """One cell. DP-175: a count is grouped and right-aligned, always.

    The patch table drew 1284 and the status bar behind it drew 1,284
    for the same set, and every number in these tables started at the
    left edge of its column, so a column of face counts could not be
    compared by eye at all.
    """
    if value is None:
        text = ''
    elif numeric and isinstance(value, int) and not isinstance(value, bool):
        text = f'{value:,}'
    else:
        text = str(value)
    item = QTableWidgetItem(text)
    if numeric:
        item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                              | Qt.AlignmentFlag.AlignVCenter)
    table.setItem(row, column, item)


#: DP-8116. A table with more rows than this scrolls, this many in sight: a
#: check of a mesh in thousands of pieces writes a set for each of them.
ROWS_IN_SIGHT = 24


def _only_read(table: QTableWidget) -> None:
    """DP-8524. Nothing is typed into *table*, and Tab goes on past it."""
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setTabKeyNavigation(False)


def _fit_table(table: QTableWidget) -> None:
    """A read-only table no bigger than what it holds; a long one scrolls."""
    _only_read(table)
    rows = table.verticalHeader()
    rows.setVisible(False)
    table.resizeColumnsToContents()
    if table.rowCount() > ROWS_IN_SIGHT:
        rows.setDefaultSectionSize(max(
            table.sizeHintForRow(0), rows.minimumSectionSize()))
        table.setMaximumHeight(
            table.horizontalHeader().sizeHint().height()
            + ROWS_IN_SIGHT * rows.defaultSectionSize()
            + 2 * table.frameWidth())
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
    else:
        table.resizeRowsToContents()
        table.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    table.setSizeAdjustPolicy(
        QAbstractScrollArea.SizeAdjustPolicy.AdjustToContents)
    table.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)


#: Metres in one of the units a mesh report can come in.
_REPORT_UNITS = {'m': 1.0, 'cm': 1e-2, 'mm': 1e-3, 'um': 1e-6}


def shown_bounds(bounds):
    """*bounds* in the project's unit (DP-7718)."""
    unit = display_unit.current()
    if not bounds or bounds.unit == unit or bounds.unit not in _REPORT_UNITS:
        return bounds
    per = display_unit.metres_per_unit() / _REPORT_UNITS[bounds.unit]

    def shown(vector):
        # A conversion leaves 299.99999999999994 of 300; 15 figures do not.
        return tuple(float(f'{float(value) / per:.15g}') for value in vector)
    return MeshBounds(shown(bounds.minimum), shown(bounds.maximum),
                      shown(bounds.span), unit)


def shown_info(info):
    """*info* as a person copies and saves it: lengths in the project's unit."""
    bounds = shown_bounds(getattr(info, 'bounds', None))
    if bounds is getattr(info, 'bounds', None):
        return info
    return replace(info, bounds=bounds, display_unit=bounds.unit)


def bounds_rows(bounds) -> list[tuple[str, str, str, str]]:
    """DP-6600 / DP-6629. Bounds as (axis, min, max, span), rounded.

    About six significant digits; floating-point dust (below 1e-12 of the
    model's size) reads 0, so ``2.2212601681055539e-17`` is ``0``.

    DP-6600 (live capture 2026-12-04). The table shows six significant
    digits *of the model's size*: beside a max of ``0.299969`` the last digit
    shown is a millionth of a metre. A min of ``-3.02586e-7`` is smaller than
    that last digit, so it is below what the table resolves and is shown as
    ``0``, as a ruler would round it; the 1e-12 rule alone let it through
    and printed seven digits finer than every other cell. A value the table
    does resolve keeps its six significant digits.
    """
    spans = [abs(float(value)) for value in bounds.span]
    scale = max(spans + [abs(float(v)) for v in bounds.minimum]
                + [abs(float(v)) for v in bounds.maximum] + [1e-300])
    size = max(spans)
    return [(axis, bounds_text(lo, scale, size), bounds_text(hi, scale, size),
             bounds_text(span, scale))
            for axis, lo, hi, span in zip(AXES, bounds.minimum, bounds.maximum,
                                          bounds.span)]


#: Significant digits of the model's size a bounds table shows.
BOUNDS_DIGITS = 6


def bounds_text(value, scale: float, size: float = 0.0) -> str:
    """One bounds cell: ``value`` to six significant digits, and ``0`` when
    it is below the last digit the table shows for a model of size ``scale``
    (half of ``10 ** (exponent(scale) - 5)``).

    DP-8373. Far from the origin of the axes the six digits are those of the
    model's own *size*: a part of 20 mm moved by -5412345.5 mm read
    ``-5.41235e6`` to ``-5.41233e6``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isfinite(number) and scale > 0 and math.isfinite(scale):
        last_digit = 10.0 ** (math.floor(math.log10(scale)) - (BOUNDS_DIGITS - 1))
        if abs(number) < last_digit / 2.0:
            return '0'
    digits = BOUNDS_DIGITS
    if number and math.isfinite(number) and abs(number) < 1e12:
        power = math.floor(math.log10(abs(number)))
        digits = max(digits, power + 1)             # no exponent
        if size > 0:
            digits = max(digits, min(
                15, BOUNDS_DIGITS + power - math.floor(math.log10(size))))
    return tidy_number(number, digits=digits, scale=scale)


def _bounds_table(parent=None) -> QTableWidget:
    table = QTableWidget(3, 4, parent)
    table.setHorizontalHeaderLabels(('', 'Min', 'Max', 'Span'))
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setTabKeyNavigation(False)
    table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.verticalHeader().setVisible(False)
    table.horizontalHeader().setSectionResizeMode(
        QHeaderView.ResizeMode.Stretch)
    table.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.ResizeMode.ResizeToContents)
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    return table


def _fill_bounds(table: QTableWidget, bounds) -> None:
    for row, values in enumerate(bounds_rows(bounds)):
        for column, text in enumerate(values):
            _put(table, row, column, text, numeric=column > 0)
    table.resizeRowsToContents()
    height = table.horizontalHeader().sizeHint().height() + sum(
        table.rowHeight(row) for row in range(table.rowCount()))
    table.setFixedHeight(height + 2 * table.frameWidth())


# --------------------------------------------------------------------------- #
# Mesh info (DP-6629)
# --------------------------------------------------------------------------- #

class _PathDelegate(QStyledItemDelegate):
    """DP-8415. A path that may go on in the next line after any of its
    parts. Drawn so only: the cell still holds the path as it is."""

    def displayText(self, value, locale):
        return breakable(super().displayText(value, locale))


class MeshInfoDialog(QDialog):
    def __init__(self, info: MeshInfo, parent=None):
        super().__init__(parent)
        self._info = info
        self.setWindowTitle(self.tr('Mesh info'))
        self.resize(760, 560)
        layout = QVBoxLayout(self)
        self._earlierNote = _earlier_note(self, self.tr(
            'These figures are of an earlier mesh. Open Mesh\u00a0→\u00a0Info for '
            'the mesh shown now.'))
        layout.addWidget(self._earlierNote)
        tabs = QTabWidget()
        self._tabs = tabs
        tabs.addTab(self._summary(), self.tr('Summary'))
        tabs.addTab(self._patch_table(), self.tr('Patches'))
        tabs.addTab(self._zone_table(), self.tr('Zones'))
        tabs.addTab(self._file_table(), self.tr('Files'))
        tabs.addTab(_readonly_text('\n'.join(info.warnings) or self.tr('No parser warnings.')),
                    self.tr('Warnings'))
        layout.addWidget(tabs)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy_button = buttons.addButton(self.tr('Copy summary'), QDialogButtonBox.ButtonRole.ActionRole)
        save_button = buttons.addButton(self.tr('Save report…'), QDialogButtonBox.ButtonRole.ActionRole)
        # The text the API gives, with the lengths in the project's unit.
        copy_button.clicked.connect(lambda: QGuiApplication.clipboard().setText(shown_info(self._info).to_text()))
        save_button.clicked.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def polyMesh(self):
        """The folder of the mesh this report was made of."""
        return self._info.poly_mesh_path

    def followMesh(self, fingerprint: str, quality: dict | None, *,
                   gone: bool = False) -> None:
        """DP-8004. The mesh now on disk, and the last check of it: an open
        report names that check, or says it is of an earlier mesh.
        ``gone``: the case has no mesh (DP-7995)."""
        earlier = fingerprint != str(getattr(self._info, 'fingerprint', ''))
        _say_no_mesh(self._earlierNote, gone)
        self._earlierNote.setVisible(earlier)
        if earlier or quality == getattr(self._info, 'last_quality', None):
            return
        self._info = dataclasses.replace(self._info, last_quality=quality)
        current, old = self._tabs.currentIndex(), self._tabs.widget(0)
        self._tabs.removeTab(0)
        self._tabs.insertTab(0, self._summary(), self.tr('Summary'))
        self._tabs.setCurrentIndex(current)
        old.deleteLater()

    def summary_rows(self) -> list[tuple[str, str, str]]:
        """DP-6629. (item, value, tooltip) for the Summary table."""
        info = self._info

        def count(name):
            value = getattr(info, name, None)
            return self.tr('unknown') if value is None else f'{int(value):,}'

        rows = []
        poly = getattr(info, 'poly_mesh_path', None)
        if poly is not None:
            rows.append((self.tr('Mesh file') if getattr(info, 'is_file', False)
                         else self.tr('Mesh folder'), str(poly), str(poly)))
        location = getattr(info, 'mesh_location', None)
        if location:
            rows.append((self.tr('Location'), location if getattr(
                info, 'is_file', False) else '{0} (time {1})'.format(
                location, getattr(info, 'mesh_time', '')), ''))
        if any(hasattr(info, name) for name in ('cells', 'faces', 'points')):
            rows.append((self.tr('Cells'), count('cells'), ''))
            if not getattr(info, 'is_file', False):
                rows.append((self.tr('Faces'), count('faces'), ''))
                rows.append((self.tr('Internal faces'),
                             count('internal_faces'), ''))
            rows.append((self.tr('Points'), count('points'), ''))
        size = getattr(info, 'total_bytes', None)
        if size is not None:
            rows.append((self.tr('Size on disk'), tidy_bytes(size),
                         self.tr('{0:,} bytes').format(int(size))))
        fingerprint = str(getattr(info, 'fingerprint', '') or '')
        if fingerprint:
            rows.append((self.tr('Fingerprint'), fingerprint[:12], fingerprint))
        patches = getattr(info, 'boundary_patches', None)
        if patches is None:
            patches = [p.name for p in getattr(info, 'patches', ())]
        rows.append((self.tr('Patches'), ', '.join(patches) or self.tr('none'), ''))
        zones = getattr(info, 'zones', ())
        if zones:
            rows.append((self.tr('Zones'), ', '.join(
                f'{z.name} ({z.kind})' for z in zones), ''))
        quality = getattr(info, 'last_quality', None)
        if quality:
            state = (self.tr('out of date') if quality.get('stale')
                     else self.tr(level_word(quality['level']))
                     if quality.get('level')
                     else str(quality.get('severity') or self.tr('unknown')))
            when = tidy_time(quality.get('checked_at')) or self.tr('an unknown time')
            rows.append((self.tr('Last mesh check'),
                         self.tr('{0}, {1}').format(state, when),
                         str(quality.get('checked_at') or '')))
        warnings = getattr(info, 'warnings', ())
        if warnings:
            rows.append((self.tr('Warnings'), self.tr('{0} (see the Warnings tab)').format(
                len(warnings)), ''))
        return rows

    def _summary(self):
        widget = QWidget()
        widget.setObjectName('meshInfoSummaryPage')
        # DP-8199. Side by side: under each other they had no room in the band.
        layout = QHBoxLayout(widget)
        rows = self.summary_rows()
        table = QTableWidget(len(rows), 2, widget)
        table.setObjectName('meshInfoSummary')
        table.setHorizontalHeaderLabels((self.tr('Item'), self.tr('Value')))
        for row, (key, value, tip) in enumerate(rows):
            table.setItem(row, 0, QTableWidgetItem(key))
            item = QTableWidgetItem(value)
            if tip:
                item.setToolTip(tip)
            table.setItem(row, 1, item)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setTabKeyNavigation(False)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setStretchLastSection(True)
        if getattr(self._info, 'poly_mesh_path', None) is not None:
            # DP-8415. The first row is as high as its path needs.
            table.setItemDelegateForRow(0, _PathDelegate(table))

            def fit():
                table.setRowHeight(0, max(
                    table.sizeHintForRow(0),
                    table.verticalHeader().defaultSectionSize()))

            # Told of a new width the table still measures by the old one.
            later = QTimer(table)
            later.setSingleShot(True)
            later.timeout.connect(fit)
            table.horizontalHeader().sectionResized.connect(
                lambda *_sizes: later.start())
            fit()
        layout.addWidget(table, 1)
        self._summaryTable = table
        bounds = getattr(self._info, 'bounds', None)
        self._boundsTable = None
        if bounds:
            beside = QVBoxLayout()
            layout.addLayout(beside, 1)
            self._boundsCaption = QLabel(widget)
            beside.addWidget(self._boundsCaption)
            self._boundsTable = _bounds_table(widget)
            self._boundsTable.setObjectName('meshInfoBounds')
            beside.addWidget(self._boundsTable)
            beside.addStretch(1)
            self._show_bounds()
            display_unit.subscribe(self._show_bounds)
        return widget

    def _show_bounds(self):
        bounds = shown_bounds(self._info.bounds)
        self._boundsCaption.setText(self.tr('Bounds ({0})').format(bounds.unit))
        _fill_bounds(self._boundsTable, bounds)

    def _patch_table(self):
        table = QTableWidget(len(self._info.patches), 4)
        table.setHorizontalHeaderLabels((self.tr('Name'), self.tr('Type'),
                                         self.tr('Faces'), self.tr('Start face')))
        _only_read(table)
        for row, patch in enumerate(self._info.patches):
            for column, value in enumerate((patch.name, patch.patch_type,
                                            patch.face_count, patch.start_face)):
                _put(table, row, column, value, numeric=column > 1)
        table.resizeColumnsToContents()
        return table

    def _zone_table(self):
        table = QTableWidget(len(self._info.zones), 3)
        table.setHorizontalHeaderLabels((self.tr('Name'), self.tr('Kind'), self.tr('Size')))
        _only_read(table)
        for row, zone in enumerate(self._info.zones):
            for column, value in enumerate((zone.name, zone.kind, zone.size)):
                _put(table, row, column, value, numeric=column == 2)
        table.resizeColumnsToContents()
        return table

    def _file_table(self):
        table = QTableWidget(len(self._info.file_metadata), 6)
        table.setHorizontalHeaderLabels((self.tr('Object'), self.tr('Class'), self.tr('Format'),
                                         self.tr('Compression'), self.tr('Location'), self.tr('File')))
        _only_read(table)
        for row, item in enumerate(self._info.file_metadata):
            values = (item.object_name, item.file_class, item.format,
                      item.compression, item.location, item.name)
            for column, value in enumerate(values):
                table.setItem(row, column, QTableWidgetItem(value or ''))
        table.resizeColumnsToContents()
        return table

    def _save(self):
        # Plan 50 IP19: no nested event loop; written once answered.
        async_dialog.getSaveFileName(
            self, self.tr('Save mesh report'), str(self._info.case_path / 'mesh-info.json'),
            self.tr('JSON report (*.json);;CSV report (*.csv)'), then=self._saveTo)

    def _saveTo(self, path, selected_filter):
        if not path:
            return
        if not Path(path).suffix:
            path += '.csv' if 'CSV' in selected_filter else '.json'
        try:
            MeshInfoService.save_report(shown_info(self._info), path)
        except (OSError, ValueError) as error:
            messages.error(self, self.tr('The mesh report could not be saved.'),
                           why=self.tr('The file could not be written.'),
                           todo=self.tr('Check the folder and try again.'),
                           exception=error, title=self.tr('Save mesh report'))


# --------------------------------------------------------------------------- #
# Mesh check dashboard (DP-6628)
# --------------------------------------------------------------------------- #

#: Plain words for the repair actions ``repair_recommendations`` names.
ACTION_WORDS = {
    'remove_cells': 'remove cells',
    'collapse_short_edges': 'collapse short edges',
    'smooth_points': 'smooth points',
    'remove_faces': 'remove faces',
    'stitch_patches': 'stitch patches',
}

#: The set kinds the viewport can highlight (a faceSet shows the cells that
#: own its faces, ``failed_cells.discover_cell_set_files``).
HIGHLIGHTABLE_SETS = {'cellSet': 'cell set', 'faceSet': 'face set'}

#: Largest raw log read back from disk for the Raw log tab.
RAW_LOG_LIMIT = 2 * 1024 * 1024

_UNIT_SIGNS = {'deg': '°', 'm3': ' m³', 'm2': ' m²', 'm': ' m'}


def _metric_value(value, units: str) -> str:
    if value is None:
        return '–'
    if units == 'deg':
        return '{0:.1f}°'.format(float(value))
    return display_unit.in_text(
        tidy_number(value, digits=4) + _UNIT_SIGNS.get(units, ''))


class QualityDashboardDialog(QDialog):
    setSelected = Signal(str)

    def __init__(self, report: QualityReport, raw_log: str, parent=None,
                 verdict: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle(self.tr('Mesh check dashboard'))
        self.resize(820, 620)
        layout = QVBoxLayout(self)
        self._earlierNote = _earlier_note(self, self.tr(
            'This check is of an earlier mesh. Run Mesh\u00a0→\u00a0Mesh check for the '
            'mesh shown now.'))
        layout.addWidget(self._earlierNote)
        self._tabs = QTabWidget()
        self._fill(report, raw_log, verdict)
        layout.addWidget(self._tabs)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _fill(self, report: QualityReport, raw_log: str,
              verdict: dict | None) -> None:
        """One check on every tab, in place of the one shown before it."""
        self._report = report
        # DP-7375. The mesh's one verdict, as the strip shows it; judged from
        # the report where the caller has only that.
        self._judged = dict(verdict or judge_result(report.result))
        self._earlier = bool(getattr(report, 'stale', False))
        tabs = self._tabs
        current = tabs.currentIndex()
        while tabs.count():
            page = tabs.widget(0)
            tabs.removeTab(0)
            page.deleteLater()
        tabs.addTab(self._verdict_tab(), self.tr('Verdict'))
        tabs.addTab(self._metrics_tab(), self.tr('Key metrics'))
        tabs.addTab(_readonly_text('\n'.join(report.result.failed_check_details) or
                                    self.tr('No failed checks were reported.')),
                    self.tr('Failed checks'))
        tabs.addTab(self._sets_tab(), self.tr('Patches / sets'))
        tabs.addTab(_readonly_text(self._recommendations_text(report)),
                    self.tr('Recommendations'))
        # DP-6628. The log the run printed, else the log the check wrote; no
        # empty tab when there is neither.
        self.raw_log = self._raw_log_text(report, raw_log)
        if self.raw_log.strip():
            tabs.addTab(_readonly_text(self.raw_log), self.tr('Raw log'))
        tabs.setCurrentIndex(max(0, min(current, tabs.count() - 1)))
        self._say_earlier(self._earlier)

    # -- the mesh this is about -------------------------------------------- #

    #: What a verdict says here: another of these is another page.
    _SAID = ('level', 'levelLine', 'levelNotes', 'metrics')

    def followCheck(self, report: QualityReport | None,
                    verdict: dict | None, *, gone: bool = False) -> bool:
        """DP-8004. Show the mesh's last check, or say it is of another mesh.

        ``report`` is the check on file for the mesh now shown; None, or a
        stale one, means that mesh has none. The page kept the check it was
        opened with, and read "Good. The mesh is ready to use." beside the
        Poor of the mesh made after it. True when another check is shown.
        ``gone``: the case has no mesh (DP-7995).
        """
        _say_no_mesh(self._earlierNote, gone)
        if report is None or getattr(report, 'stale', False):
            self._say_earlier(True)
            return False
        same = self.isOf(report.checked_at) and (
            report.mesh_fingerprint == self._report.mesh_fingerprint)
        verdict = dict(verdict or judge_result(report.result))
        if not same or any(verdict.get(key) != self._judged.get(key)
                           for key in self._SAID):
            self._fill(report, self.raw_log if same else '', verdict)
        self._say_earlier(False)
        return not same

    def isOf(self, checked_at) -> bool:
        """Whether this is the check made at ``checked_at``."""
        return bool(checked_at) and str(checked_at) == str(
            getattr(self._report, 'checked_at', ''))

    def report(self) -> QualityReport:
        return self._report

    def _say_earlier(self, earlier: bool) -> None:
        self._earlier = earlier
        self._earlierNote.setVisible(earlier)
        self._stateLabel.setText(
            self.tr('Out of date: the mesh changed after this check.')
            if earlier else self.tr('Current'))
        # The word says whose it is; the sentence is for the mesh in use.
        if self._said is not None:
            self._said.setVisible(not earlier)
        level = str(self._judged.get('level') or UNCHECKED)
        word = self.verdict_word()
        if earlier:
            word = self.tr('Earlier mesh: {0}').format(word)
        self._badge.setText(word if earlier else f'{LEVEL_MARKS[level]} {word}')
        self._badge.setAccessibleName(
            self.tr('Mesh quality: {0}').format(word))
        self._badge.setProperty('level', UNCHECKED if earlier else level)
        self._badge.style().unpolish(self._badge)
        self._badge.style().polish(self._badge)
        # Its sets number the cells of the mesh it was made on.
        self._setsPage.setEnabled(not earlier)

    # -- verdict ---------------------------------------------------------- #

    def verdict_word(self) -> str:
        return str(self.tr(level_word(self._judged.get('level'))))

    def verdict_lines(self) -> list[str]:
        """The verdict tab as text (one line per row, no raw time or hash)."""
        report = self._report
        fingerprint = str(getattr(report, 'mesh_fingerprint', '') or '')
        lines = [self.tr('Mesh quality: {0}').format(self.verdict_word())]
        sentence = str(self._judged.get('levelLine') or '')
        if sentence:
            lines.append(sentence)
        lines.append(self.tr('Checked: {0}').format(
            tidy_time(getattr(report, 'checked_at', '')) or self.tr('unknown')))
        lines.append(self.tr('Mesh fingerprint: {0}').format(
            fingerprint[:12] or self.tr('none')))
        lines.append(self.tr('State: out of date (the mesh changed after this check)')
                     if self._earlier
                     else self.tr('State: current'))
        return lines

    def _verdict_tab(self):
        report = self._report
        widget = QWidget()
        widget.setObjectName('qualityVerdictPage')
        layout = QVBoxLayout(widget)
        badge = QLabel('', widget)      # its word: _say_earlier
        badge.setObjectName('qualityVerdictBadge')
        font = badge.font()
        font.setPointSizeF(max(font.pointSizeF(), 9.0) * 2.2)
        font.setBold(True)
        badge.setFont(font)
        # DP-6660: its colours are the theme's (dialogs.qss.tmpl), keyed on
        # the level property above.
        badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
        layout.addWidget(badge, 0, Qt.AlignmentFlag.AlignLeft)
        self._badge = badge
        lines = self.verdict_lines()[1:]
        form = QFormLayout()
        sentence = str(self._judged.get('levelLine') or '')
        self._said = None
        if sentence:
            said = QLabel(sentence, widget)
            self._said = said
            said.setObjectName('qualityVerdictSentence')
            said.setWordWrap(True)
            layout.addWidget(said)
            lines = lines[1:]
        checked = QLabel(tidy_time(getattr(report, 'checked_at', ''))
                         or self.tr('unknown'), widget)
        checked.setObjectName('qualityCheckedAt')
        checked.setToolTip(str(getattr(report, 'checked_at', '') or ''))
        form.addRow(self.tr('Checked'), checked)
        fingerprint = str(getattr(report, 'mesh_fingerprint', '') or '')
        row = QHBoxLayout()
        short = QLabel(fingerprint[:12] or self.tr('none'), widget)
        short.setObjectName('qualityFingerprint')
        short.setToolTip(fingerprint)
        short.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(short)
        copy = QPushButton(self.tr('Copy'), widget)
        copy.setObjectName('qualityFingerprintCopy')
        copy.setToolTip(self.tr('Copy the full fingerprint'))
        copy.setEnabled(bool(fingerprint))
        copy.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(fingerprint))
        row.addWidget(copy)
        row.addStretch(1)
        form.addRow(self.tr('Mesh fingerprint'), row)
        state = QLabel('', widget)
        state.setObjectName('qualityState')
        self._stateLabel = state
        form.addRow(self.tr('State'), state)
        layout.addLayout(form)
        layout.addStretch(1)
        return widget

    # -- metrics ---------------------------------------------------------- #

    def metric_cells(self) -> list[tuple[str, str, str]]:
        """(label, value, limit line) for every figure the grid shows."""
        result = self._report.result
        cells = []
        for name, title in (('cells', self.tr('Cells')), ('faces', self.tr('Faces')),
                            ('points', self.tr('Points')),
                            ('patches', self.tr('Patches')),
                            ('regions', self.tr('Regions'))):
            value = getattr(result, name, None)
            if value is not None:
                cells.append((title, f'{int(value):,}', ''))
        verdict = (self._judged if self._judged.get('metrics')
                   else facts_of_result(result))
        levels = {row.get('measure'): self.tr(level_word(
                      metric_level(row, verdict)))
                  for row in verdict.get('metrics') or ()}
        indicators = getattr(result, 'quality_indicators', None)
        for indicator in (indicators() if callable(indicators) else ()):
            if indicator.get('critical') is None:
                continue
            kind = 'Max' if indicator.get('critical_kind') == 'max' else 'Min'
            label = f"{kind} {indicator.get('name', '')}"
            value = _metric_value(indicator['critical'], indicator.get('units', ''))
            limit = self.tr('Limit: {0} · {1}').format(
                indicator.get('acceptable', ''),
                levels.get(indicator.get('name'), ''))
            if indicator.get('average') is not None:
                limit += self.tr(' · average {0}').format(
                    _metric_value(indicator['average'], indicator.get('units', '')))
            cells.append((label, value, limit))
        failed = getattr(result, 'failed_checks', None)
        if failed is not None:
            cells.append((self.tr('Failed checks'), f'{int(failed):,}', ''))
        return cells

    def _metrics_tab(self):
        widget = QWidget()
        widget.setObjectName('qualityMetricsPage')
        grid = QGridLayout(widget)
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(12)
        cells = self.metric_cells()
        columns = 4 if len(cells) > 9 else 3
        for index, (label, value, limit) in enumerate(cells):
            box = QFrame(widget)
            box.setObjectName('qualityMetric')
            inner = QVBoxLayout(box)
            inner.setContentsMargins(0, 0, 0, 0)
            inner.setSpacing(0)
            title = QLabel(label[:1].upper() + label[1:], box)
            title.setProperty('foammeshTone', 'secondary')
            inner.addWidget(title)
            number = QLabel(value, box)
            font = number.font()
            font.setBold(True)
            font.setPointSizeF(max(font.pointSizeF(), 9.0) * 1.3)
            number.setFont(font)
            inner.addWidget(number)
            if limit:
                note = QLabel(limit, box)
                note.setWordWrap(True)
                note.setProperty('foammeshTone', 'secondary')
                inner.addWidget(note)
            grid.addWidget(box, index // columns, index % columns,
                           Qt.AlignmentFlag.AlignTop)
        if not cells:
            grid.addWidget(QLabel(self.tr('checkMesh reported no figures.'), widget), 0, 0)
        grid.setRowStretch(grid.rowCount(), 1)
        return widget

    # -- recommendations -------------------------------------------------- #

    @staticmethod
    def _recommendations_text(report: QualityReport) -> str:
        """Render the deterministic checkMesh-failure → remedy mapping.

        Uses the shared ``repair_recommendations`` table (the authoritative
        advice source). DP-6628: only real failures -- checkMesh's routine
        lines ("No time specified", "<<Writing ... to set") are not failures
        -- in plain words, without internal action ids.
        """
        from foammesh.core.quality.checkmesh_parser import substantive_warnings
        from foammesh.core.quality.repair_recommendations import recommendations
        result = report.result
        failed = substantive_warnings([str(line).strip() for line in
                                       getattr(result, 'failed_check_details', ()) or ()])
        warnings = substantive_warnings([str(line).strip() for line in
                                         getattr(result, 'warnings', ()) or ()])
        lines = []
        if failed or warnings:
            shown = SimpleNamespace(failed_check_details=failed, warnings=warnings)
            for item in recommendations(shown):
                failure = str(item['failure']).strip().lstrip(_LIST_MARKS).strip()
                lines.append(f'• {failure}')
                lines.append(f"    What to do: {item['advice']}")
                if item['actions']:
                    lines.append('    Mesh repair can: {0}.'.format(', '.join(
                        ACTION_WORDS.get(action, action.replace('_', ' '))
                        for action in item['actions'])))
        general = list(getattr(result, 'recommendations', ()) or ())
        if general:
            if lines:
                lines.append('')
            lines.append('General advice:')
            lines.extend(f'  - {line}' for line in general)
        if lines:
            return '\n'.join(lines)
        return 'No failed checks were reported, so nothing needs fixing.'

    # -- raw log ---------------------------------------------------------- #

    @staticmethod
    def _raw_log_text(report, raw_log: str) -> str:
        if raw_log and raw_log.strip():
            return raw_log
        path = getattr(report, 'log_path', None)
        try:
            path = Path(path) if path else None
            if path is not None and path.is_file():
                with path.open('r', encoding='utf-8', errors='replace') as handle:
                    return handle.read(RAW_LOG_LIMIT)
        except (OSError, TypeError, ValueError):
            pass
        return ''

    # -- sets ------------------------------------------------------------- #

    def highlight_text(self, kind: str | None) -> str:
        noun = HIGHLIGHTABLE_SETS.get(str(kind or ''), self.tr('set'))
        return self.tr('Highlight selected {0}').format(noun)

    def _sets_tab(self):
        widget = QWidget()
        self._setsPage = widget
        layout = QVBoxLayout(widget)
        table = QTableWidget(len(self._report.sets), 3)
        table.setHorizontalHeaderLabels((self.tr('Name'), self.tr('Kind'), self.tr('Count')))
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        for row, item in enumerate(self._report.sets):
            for column, key in enumerate(('name', 'kind', 'count')):
                _put(table, row, column, item.get(key, ''),
                     numeric=column == 2)
        _fit_table(table)
        layout.addWidget(table, 0, Qt.AlignmentFlag.AlignLeft)
        highlight = QPushButton(self.highlight_text(None))
        highlight.setObjectName('qualityHighlightSet')
        highlight.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        def kind_at(row):
            if row < 0 or row >= len(self._report.sets):
                return None
            return self._report.sets[row].get('kind')

        def refresh(*_):
            row = table.currentRow()
            kind = kind_at(row)
            highlight.setText(self.highlight_text(kind))
            usable = row >= 0 and str(kind or '') in HIGHLIGHTABLE_SETS
            highlight.setEnabled(usable)
            highlight.setToolTip(
                '' if usable else
                self.tr('Select a cell set or a face set to see its cells.')
                if row < 0 else
                self.tr('Only cell sets and face sets can be shown in the view.'))

        table.currentCellChanged.connect(refresh)
        table.itemSelectionChanged.connect(refresh)
        highlight.clicked.connect(
            lambda: self.setSelected.emit(table.item(table.currentRow(), 0).text())
            if table.currentRow() >= 0 else None)
        refresh()
        layout.addWidget(highlight, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)
        return widget


# --------------------------------------------------------------------------- #
# Mesh scale, translate, rotate (DP-6600)
# --------------------------------------------------------------------------- #

class _TextField:
    """The old one-line text box, kept as a way in for scripts and tests.

    ``setText('1 1 1')``, ``setText('X')`` and ``setText('0 0 1')`` set the
    new controls exactly as typing that into the old box did; ``text()``
    reads them back in the same form.
    """

    def __init__(self, read, write):
        self._read = read
        self._write = write

    def text(self) -> str:
        return self._read()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt name)
        self._write(str(text))


def _render(values) -> str:
    return ' '.join(format(float(value), '.12g') for value in values)


class TransformDialog(QDialog):
    def __init__(self, operation: str, info: MeshInfo, parent=None, *,
                 fields_present: bool = False, field_transform_supported: bool = False):
        super().__init__(parent)
        self._operation = operation
        self._info = info
        self._text_error = ''
        self._building = True
        # DP-171. `.title()` was the only reason three of the product's
        # window titles were capitalised mid-sentence.
        self.setWindowTitle(self.tr('Mesh {0}').format(operation))
        # DP-6600. One width for all three; `event` makes it wider for a
        # number that needs the room.
        self.setFixedWidth(TRANSFORM_DIALOG_WIDTH)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._form = form
        # DP-6600 (live capture 2026-12-04). With 96 px boxes the X, Y, Z
        # rows needed 437 px of a 420 px dialog: Scale's Z box lost its right
        # border and Translate's "Move by" label was squeezed to 0 px. The
        # boxes are now as wide as a coordinate needs (sign + 8 figures), and
        # a row that still cannot sit beside its label goes under it rather
        # than squeezing the label away.
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        box = coordinate_box_width(self)
        self._transform_fields = QCheckBox(self.tr('Rotate vector/tensor fields'))
        self._source_unit = QComboBox(); self._target_unit = QComboBox()
        for combo in (self._source_unit, self._target_unit):
            combo.addItems(('m', 'cm', 'mm', 'um'))
        self._target_unit.setCurrentText('m')
        self._angle = LimitedNumber(minimum=-360.0, maximum=360.0, value=90.0,
                                    decimals=3)
        self._angle.setObjectName('transformAngle')
        if operation == 'rotate':
            self._axis = DirectionPicker(signed=False, value=(0.0, 0.0, 1.0))
            self._axis.setObjectName('transformAxis')
            form.addRow(self.tr('Axis'), self._axis)
            # DP-164. `(degrees)` was the app's fifth spelling of `deg`.
            form.addRow(self.tr('Angle'), unit_cell(self._angle, 'deg'))
            self._about_point = QCheckBox(self.tr('About a point'))
            self._about_point.setObjectName('transformAboutPoint')
            form.addRow('', self._about_point)
            self._pivot_row = LengthVectorRow(box_width=box, grows=True)
            self._pivot_row.setObjectName('transformPivot')
            self._centre = QPushButton(self.tr('Mesh centre'))
            self._centre.setObjectName('transformMeshCentre')
            self._centre.setToolTip(self.tr('Use the centre of the mesh bounding box'))
            self._centre.clicked.connect(self._use_centre)
            pivot = QWidget()
            pivot_layout = QVBoxLayout(pivot)
            pivot_layout.setContentsMargins(0, 0, 0, 0)
            pivot_layout.addWidget(self._pivot_row)
            pivot_layout.addWidget(self._centre, 0, Qt.AlignmentFlag.AlignLeft)
            self._pivot_box = pivot
            form.addRow(self.tr('Point'), pivot)
            self._about_point.toggled.connect(self._pivot_shown)
            self._pivot_shown(False)
            self._axis.valueChanged.connect(self._update_preview)
            self._pivot_row.valueChanged.connect(self._update_preview)
            self._about_point.toggled.connect(self._update_preview)
            self._angle.valueChanged.connect(self._update_preview)
            if fields_present:
                self._transform_fields.setEnabled(field_transform_supported)
                form.addRow(self.tr('Existing fields'), self._transform_fields)
        elif operation == 'scale':
            self._uniform = QCheckBox(self.tr('Same in X, Y and Z'))
            self._uniform.setObjectName('transformUniform')
            self._uniform.setChecked(True)
            # DP-9230. 0 stays 0, and is refused under the boxes: a box that
            # starts just above 0 made 0.000000001 of it, and Enter shrank
            # the whole mesh to a point.
            self._factor = LimitedNumber(value=1.0, decimals=9,
                                         minimum=0.0, maximum=1e9)
            self._factor.setObjectName('transformFactor')
            self._factors = VectorRow(value=(1.0, 1.0, 1.0),
                                      decimals=9, minimum=0.0, maximum=1e9,
                                      box_width=box, grows=True)
            self._factors.setObjectName('transformFactors')
            form.addRow('', self._uniform)
            form.addRow(self.tr('Factor'), self._factor)
            form.addRow(self.tr('Factors'), self._factors)
            self._factorLabel = form.labelForField(self._factor)
            self._factorsLabel = form.labelForField(self._factors)
            mirror = QHBoxLayout()
            self._mirror = []
            for axis in AXES:
                box = QCheckBox(self.tr('Mirror in {0}').format(axis))
                box.setObjectName(f'transformMirror{axis}')
                box.toggled.connect(self._update_preview)
                mirror.addWidget(box)
                self._mirror.append(box)
            mirror.addStretch(1)
            form.addRow(self.tr('Mirror'), mirror)
            units = QHBoxLayout(); units.addWidget(self._source_unit); units.addWidget(QLabel('→'))
            units.addWidget(self._target_unit)
            apply_units = QPushButton(self.tr('Use conversion'))
            apply_units.clicked.connect(self._use_units)
            units.addWidget(apply_units)
            units.addStretch(1)
            form.addRow(self.tr('Unit shortcut'), units)
            self._uniform.toggled.connect(self._uniform_toggled)
            self._factor.valueChanged.connect(self._update_preview)
            self._factors.valueChanged.connect(self._update_preview)
            self._uniform_toggled(True)
        else:
            self._offset = LengthVectorRow(box_width=box, grows=True)
            self._offset.setObjectName('transformOffset')
            form.addRow(self.tr('Move by'), self._offset)
            self._offset.valueChanged.connect(self._update_preview)
        layout.addLayout(form)
        # The old one-line boxes, as a way in for scripts and tests.
        self._vector = _TextField(self._vector_text, self._set_vector_text)
        self._pivot = _TextField(self._pivot_text, self._set_pivot_text)
        self._rule = QLabel()
        self._rule.setObjectName('transformRule')
        self._rule.setWordWrap(True)
        self._rule.setProperty('foammeshTone', 'secondary')
        layout.addWidget(self._rule)
        self._warning = QLabel()
        self._warning.setWordWrap(True)
        layout.addWidget(self._warning)
        self._preview = QLabel()
        self._preview.setWordWrap(True)
        layout.addWidget(self._preview)
        self._previewTable = _bounds_table(self)
        self._previewTable.setObjectName('transformPreviewBounds')
        layout.addWidget(self._previewTable)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self._run = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._run.setText(self.tr('Run'))
        buttons.accepted.connect(self._accept_validated)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        # DP-9116. Run follows the number as it is typed: with the value
        # taken only on Enter or Tab it stayed grey, and a grey button does
        # not take the focus from the box.
        for box in self.findChildren(QAbstractSpinBox):
            box.setKeyboardTracking(True)
        self._building = False
        self._update_preview()
        display_unit.subscribe(self._update_preview)

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest:
            # DP-8373. A box grew for -5412345.5, or is small again.
            width = max(TRANSFORM_DIALOG_WIDTH,
                        self.layout().minimumSize().width())
            if width != self.width():
                self.setFixedWidth(width)
            self._fit_height(width)
        return super().event(event)

    #: The height before a row went under its label; None while none has.
    _usual_height = None

    def _fit_height(self, width: int) -> None:
        """DP-8373. As high as its rows need, and as it was before after.

        The row of three long numbers goes under its label, and the dialog
        kept its height: Run lay over the last row of the bounds.
        """
        needed = self.layout().totalHeightForWidth(width)
        if needed > self.height():
            if self._usual_height is None:
                self._usual_height = self.height()
            self.resize(width, needed)
        elif self._usual_height is not None:
            height = max(self._usual_height, needed)
            if height == self._usual_height:
                self._usual_height = None
            if height < self.height():
                self.resize(width, height)

    # -- the controls ------------------------------------------------------ #

    def _uniform_toggled(self, uniform: bool) -> None:
        """The tick changed: carry the factor across, then show the boxes."""
        if uniform:
            # One factor: the X box's, so a person sees a number they typed.
            self._factor.blockSignals(True)
            self._factor.setValue(self._factors.value()[0])
            self._factor.blockSignals(False)
        else:
            self._factors.blockSignals(True)
            self._factors.setValue((self._factor.value(),) * 3)
            self._factors.blockSignals(False)
        self._show_uniform(uniform)

    def _show_uniform(self, uniform: bool) -> None:
        for widget in (self._factor, self._factorLabel):
            if widget is not None:
                widget.setVisible(uniform)
        for widget in (self._factors, self._factorsLabel):
            if widget is not None:
                widget.setVisible(not uniform)
        self._update_preview()

    def _pivot_shown(self, shown: bool) -> None:
        self._pivot_box.setEnabled(shown)
        self._centre.setEnabled(shown and bool(getattr(self._info, 'bounds', None)))

    def _use_centre(self) -> None:
        bounds = getattr(self._info, 'bounds', None)
        if not bounds:
            return
        low, high = bounds.minimum, bounds.maximum
        self._pivot_row.setValue(display_unit.rounded(      # DP-8478
            [(float(lo) + float(hi)) / 2.0 for lo, hi in zip(low, high)],
            low, high))

    def _scale_vector(self) -> tuple:
        if self._uniform.isChecked():
            magnitudes = (self._factor.value(),) * 3
        else:
            magnitudes = self._factors.value()
        return tuple(-value if box.isChecked() else value
                     for value, box in zip(magnitudes, self._mirror))

    def _set_scale(self, vector) -> None:
        magnitudes = tuple(abs(float(value)) for value in vector)
        for value, box in zip(vector, self._mirror):
            box.blockSignals(True)
            box.setChecked(float(value) < 0)
            box.blockSignals(False)
        uniform = len(set(magnitudes)) == 1
        self._uniform.blockSignals(True)
        self._uniform.setChecked(uniform)
        self._uniform.blockSignals(False)
        self._factor.blockSignals(True)
        self._factor.setValue(magnitudes[0])
        self._factor.blockSignals(False)
        self._factors.blockSignals(True)
        self._factors.setValue(magnitudes)
        self._factors.blockSignals(False)
        self._show_uniform(uniform)

    # -- the old text way in ----------------------------------------------- #

    def _vector_text(self) -> str:
        if self._operation == 'scale':
            # Always X Y Z, as the old box read ("1 1 1").
            return _render(self._scale_vector())
        if self._operation == 'rotate':
            vector = self._axis.value()
            named = {(1.0, 0.0, 0.0): 'X', (0.0, 1.0, 0.0): 'Y', (0.0, 0.0, 1.0): 'Z'}
            return named.get(tuple(float(v) for v in vector), _render(vector))
        return _render(self._offset.value())

    def _set_vector_text(self, text: str) -> None:
        try:
            if self._operation == 'scale':
                vector = parse_scale(text)
                refusal = transform_refusal('scale', vector)
                if refusal:
                    raise ValueError(refusal)
                self._set_scale(vector)
            elif self._operation == 'rotate':
                key = text.strip().lower()
                axes = {'x': (1.0, 0.0, 0.0), 'y': (0.0, 1.0, 0.0), 'z': (0.0, 0.0, 1.0)}
                self._axis.setValue(axes[key] if key in axes else parse_vector(text))
            else:
                self._offset.setValue(parse_vector(text))
            self._text_error = ''
        except ValueError as error:
            self._text_error = str(error)
        self._update_preview()

    def _pivot_text(self) -> str:
        if self._operation != 'rotate' or not self._about_point.isChecked():
            return ''
        return _render(self._pivot_row.value())

    def _set_pivot_text(self, text: str) -> None:
        if self._operation != 'rotate':
            return
        try:
            if text.strip():
                self._pivot_row.setValue(parse_vector(text))
                self._about_point.setChecked(True)
            else:
                self._about_point.setChecked(False)
            self._text_error = ''
        except ValueError as error:
            self._text_error = str(error)
        self._update_preview()

    # -- the request ------------------------------------------------------- #

    def request(self) -> MeshTransformRequest:
        if self._text_error:
            raise ValueError(self._text_error)
        if self._operation == 'rotate':
            if not self._axis.isValid():
                raise ValueError(self._axis.problem())
            pivot = (tuple(self._pivot_row.value())
                     if self._about_point.isChecked() else None)
            request = MeshTransformRequest.rotation(
                tuple(self._axis.value()), self._angle.value(), pivot)
            return MeshTransformRequest(
                request.operation, request.vector, request.angle_degrees,
                request.pivot, self._transform_fields.isChecked())
        if self._operation == 'scale':
            return MeshTransformRequest('scale', self._scale_vector())
        return MeshTransformRequest(self._operation, tuple(self._offset.value()))

    def problem(self) -> str:
        """Why Run is grey, or ''."""
        if self._text_error:
            if self._text_error in TRANSFORM_REFUSALS:
                return self.tr(self._text_error)
            return self.tr('Enter a valid transform: {0}').format(self._text_error)
        # Dialog review 2026-12-04: the sentences are the local API's too
        # (core/mesh/transform.py transform_refusal, mesh.transform.*).
        if self._operation == 'translate':
            refusal = transform_refusal('translate', self._offset.value())
        elif self._operation == 'rotate':
            refusal = transform_refusal('rotate', self._axis.value(),
                                        self._angle.value())
            if not refusal and not self._axis.isValid():
                return self._axis.problem()
        else:
            refusal = transform_refusal('scale', self._scale_vector())
        return self.tr(refusal) if refusal else ''

    def _rule_text(self) -> str:
        if self._operation == 'scale':
            return self.tr('Each factor is above 0. Tick Mirror to flip an axis.')
        if self._operation == 'translate':
            return self.tr('The distance is in {0}.').format(display_unit.current())
        return self.tr('The angle is from -360 to 360 deg, positive by the '
                       'right-hand rule about the axis.')

    def _use_units(self):
        request = MeshTransformRequest.scale_units(
            self._source_unit.currentText(), self._target_unit.currentText())
        self._set_scale(request.vector)
        self._update_preview()

    def _update_preview(self, *_args):
        if getattr(self, '_building', True):
            return
        problem = self.problem()
        self._run.setEnabled(not problem)
        self._rule.setText(problem or self._rule_text())
        self._rule.setProperty('foammeshTone', 'error' if problem else 'secondary')
        try:
            request = self.request()
            bounds = getattr(self._info, 'bounds', None)
            preview = request.preview_bounds(bounds) if bounds else None
            self._warning.setText(
                self.tr('The mesh becomes its mirror image.')
                if request.has_negative_scale else '')
            if preview:
                preview = shown_bounds(preview)
                self._preview.setText(self.tr(
                    'Resulting bounds ({0}): min, max and span').format(preview.unit))
                _fill_bounds(self._previewTable, preview)
                self._previewTable.setVisible(True)
            else:
                self._preview.setText(
                    self.tr('Bounding-box preview is unavailable for this mesh.'))
                self._previewTable.setVisible(False)
        except ValueError as error:
            self._preview.setText(self.tr('Enter a valid transform to preview it: {0}').format(error))
            self._previewTable.setVisible(False)

    def _accept_validated(self):
        try:
            self.request().argv()
        except ValueError as error:
            messages.error(self, self.tr('The request could not be read.'),
                           why=self.tr('One of the values is not valid.'),
                           todo=self.tr('Correct it and try again.'),
                           exception=error, title=self.windowTitle())
            return
        if not self.request().has_negative_scale:
            self.accept()
            return
        # Plan 50 IP19: asked without a nested event loop.
        messages.ask(
            QMessageBox.Icon.Warning, self, self.windowTitle(),
            self.tr('The mesh becomes its mirror image. Mesh\u00a0\u2192\u00a0Restore '
                    'previous mesh brings the old one back. Continue?'),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
            then=lambda answer: answer == QMessageBox.StandardButton.Yes
            and self.accept())
