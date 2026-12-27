"""What the current step is for, and what it calculated -- on demand.

Plan 33 FORM-03 and FORM-02. Every engine task page carried a help band at
the top -- an empty header row holding a single `?` -- and a four-column
`Calculated settings` table at the bottom of its form. MEASURED across the
twenty-nine task pages of the two engines before this: the band took a
control's height off every page whether or not the reader wanted it, and ten
of the pages spent the foot of the settings column on a read-only table of
field ids, classifications and native dictionary keys.

Both are still reachable, and from the one place a user looks for an
explanation they did not ask for: the Help menu. The page's own words are
the same words -- they are still authored on the page and still readable
from `_description` and `_prerequisites` -- and the table is the same table
object the page fills, mounted here rather than in the form.
"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFrame, QHeaderView, QLabel, QScrollArea,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from foammesh.core import documentation
from foammesh.view.menu.help.step_help_texts import task_help

#: DP-6631. One width for every step's help, whatever its length: short
#: texts no longer shrink the window to 200 px, long ones no longer widen it.
STEP_HELP_WIDTH = 520
STEP_HELP_MIN_WIDTH = 420
#: DP-6631. Shown whenever a step has no purpose text of its own.
NO_DESCRIPTION = 'This step has no description.'
#: Words that open an instruction rather than a description.
_HOW_TO_VERBS = frozenset((
    'press', 'click', 'double-click', 'right-click', 'drag', 'pick', 'use',
    'type', 'hold', 'select', 'tick', 'untick', 'open', 'choose', 'declare',
    'set', 'enter', 'move', 'exclude'))
_SHORTCUT = re.compile(r'\b(?:Ctrl|Alt|Shift|Esc|Del)\b(?:\s*\+|\))|'
                       r'\b(?:Ctrl|Alt|Shift)\+|\bF\d{1,2}\b')
_SENTENCE = re.compile(r'(?<=[.!?])\s+(?=\S)')


def split_help(text: str) -> tuple:
    """`(purpose, steps)`: the description, and its how-to sentences.

    DP-6631. Long help mixed what a step is for with keyboard shortcuts and
    how to drive the tools. A sentence that names a shortcut or opens with an
    instruction goes into the bulleted "How to" list; the rest stays one
    short purpose paragraph. The first sentence always stays in the purpose,
    and text of two sentences or fewer is left whole.
    """
    text = str(text or '').strip()
    sentences = [part.strip() for part in _SENTENCE.split(text) if part.strip()]
    if len(sentences) <= 2:
        return text, ()
    purpose, steps = [sentences[0]], []
    for sentence in sentences[1:]:
        first = sentence.split(None, 1)[0].strip('(').lower()
        if _SHORTCUT.search(sentence) or first in _HOW_TO_VERBS:
            steps.append(sentence)
        else:
            purpose.append(sentence)
    if not steps:
        return text, ()
    return ' '.join(purpose), tuple(steps)


class StepHelpDialog(QDialog):
    """The step's purpose, how to use it and what it needs settled first.

    A plain dialog rather than a popup: this is opened deliberately, from a
    menu, and it should stay open while the reader looks at the page behind
    it rather than dismissing itself on the first click elsewhere.
    """

    def __init__(self, title: str, purpose: str, prerequisites: str = '',
                 parent=None, *, task_id=None, how_to=None) -> None:
        super().__init__(parent)
        self.setObjectName('stepHelpDialog')
        self.setWindowTitle(title or self.tr('What this step is for'))
        self.setAccessibleName(self.tr('What this step is for'))
        self._source = (str(purpose or ''), str(prerequisites or ''))
        layout = QVBoxLayout(self)
        # DP-6631 (live capture 2026-12-04). Split by rule, a long page text
        # kept eight lines of caveats as its purpose and cut "Declare the
        # surfaces closed to override that." away from what "that" meant.
        # A step whose help was rewritten for this window (step_help_texts)
        # paints that; a caller may hand the How-to list itself (the setup
        # steps); anything else is split from the page's words as before.
        if task_id is None:
            task_id = getattr(parent, 'task_id', None)
        self._taskId = str(task_id or '')
        written = task_help(task_id)
        if how_to is not None:
            paragraph, steps = self._source[0].strip(), tuple(how_to)
        elif written is not None:
            paragraph, steps = written.purpose, tuple(written.how_to)
        else:
            paragraph, steps = split_help(self._source[0])
        # DP-6631. A step with no purpose of its own says so, even when it
        # has a prerequisite line: "Requires: ..." alone read as the help.
        self._purpose = QLabel(paragraph or self.tr(NO_DESCRIPTION), self)
        self._purpose.setObjectName('taskHelpPurpose')
        self._purpose.setProperty('noDescription', not paragraph)
        self._howToTitle = QLabel(self.tr('How to'), self)
        # DP-6660: set in heading type by the theme's one heading rule
        # (DP-219), not by a font of its own.
        self._howToTitle.setObjectName('taskHelpHowToTitle')
        self._howTo = QLabel('\n'.join('\u2022 ' + step for step in steps),
                             self)
        self._howTo.setObjectName('taskHelpHowTo')
        self._steps = tuple(steps)
        self._requires = QLabel(self._source[1], self)
        self._requires.setObjectName('taskHelpRequires')
        for label in (self._purpose, self._howToTitle, self._howTo,
                      self._requires):
            label.setWordWrap(True)
            label.setTextFormat(Qt.TextFormat.PlainText)
            # DP-6631. Selectable with the mouse so a task name can still be
            # copied, but never focused: a focused, keyboard-selectable
            # label painted a text cursor, as if the help could be edited.
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            layout.addWidget(label)
        # DP-9360. The step's chapter of the manual, under its How to.
        self._manual = QPushButton(self.tr('Open manual'), self)
        self._manual.setObjectName('taskHelpOpenManual')
        self._manual.setFlat(True)
        self._manual.setAutoDefault(False)
        self._manual.setCursor(Qt.CursorShape.PointingHandCursor)
        self._manual.setAccessibleDescription(self.tr(
            'Open this step in the FoamMesh user manual.'))
        self._manual.clicked.connect(lambda _checked=False: self.openManual())
        layout.insertWidget(layout.indexOf(self._requires), self._manual,
                            0, Qt.AlignmentFlag.AlignLeft)
        self._manual.setVisible(
            self._taskId in documentation.STEP_MANUAL_PAGES)
        self._purpose.setVisible(True)
        self._howToTitle.setVisible(bool(steps))
        self._howTo.setVisible(bool(steps))
        self._requires.setVisible(bool(self._source[1]))
        # DP-186/DP-187. What the dialog is announced as, and what it is
        # announced to say: the same words it paints, in the same order.
        self.setAccessibleDescription('\n\n'.join(
            label.text() for label in self.labels()
            if label.isVisibleTo(self) and label.text()))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self._buttons = buttons
        # DP-6631. One width for every step (about 520 px, never under
        # 420 px), and as tall as the words need at that width.
        self.setMinimumWidth(STEP_HELP_MIN_WIDTH)
        self.resize(STEP_HELP_WIDTH,
                    max(layout.totalHeightForWidth(STEP_HELP_WIDTH),
                        layout.totalMinimumSize().height()))

    def openManual(self) -> bool:
        """Open the manual at this step's chapter (DP-9360)."""
        return QDesktopServices.openUrl(
            documentation.manual_step_url(self._taskId))

    def labels(self) -> tuple:
        """The labels that carry the words, in reading order."""
        return (self._purpose, self._howTo, self._requires)

    def steps(self) -> tuple:
        """The how-to sentences, in the order the page wrote them."""
        return self._steps

    def hasDescription(self) -> bool:
        """False when the step has no purpose text and the fallback shows."""
        return not bool(self._purpose.property('noDescription'))

    def firstLabel(self):
        """The first label the words are read from."""
        return self._purpose

    def detail(self) -> tuple:
        """`(purpose, prerequisites)` as the page wrote them."""
        return self._source

    def purposeText(self) -> str:
        """The purpose paragraph the window paints (DP-6631)."""
        return self._purpose.text()

    def taskId(self) -> str:
        """The step the help is for, when it is an engine task."""
        return self._taskId

    def showEvent(self, event):
        super().showEvent(event)
        # DP-6631. Focus goes to Close, not to the words: a focused label
        # showed a text cursor. The words are announced through the
        # window's accessible description.
        button = self._buttons.button(QDialogButtonBox.StandardButton.Close)
        if button is not None:
            button.setFocus()


#: DP-6632. The Calculated settings window opens at about 760 x 520 px, wide
#: enough for every column, and scrolls as one page when its rows are more.
DETAILS_SIZE = (760, 520)
#: The Field column is never squeezed below this to give the others room.
FIELD_FLOOR = 140
#: What a cell takes beside its text (the delegate's margins).
CELL_PAD = 12
#: Marks a block heading row in the calculated table (item data role).
BLOCK_ROLE = int(Qt.ItemDataRole.UserRole) + 61
GENERAL_BLOCK = 'General'


def _block_of(field_id: str) -> str:
    """The block a field belongs to: `cells` of `meshing.base_grid.cells.x`.

    The block is the part of the id just above the field itself, so the
    six faces of `boundary_names` are one block, and the settings directly
    under the step (`meshing.base_grid.scale`) sit under the step's name.
    """
    pieces = str(field_id).split('.')
    return pieces[-2] if len(pieces) > 1 else ''


def block_title(block: str) -> str:
    """`boundary_names` -> `Boundary names`; no block -> `General`."""
    if not block:
        return GENERAL_BLOCK
    words = block.replace('_', ' ').strip()
    return words[:1].upper() + words[1:]


def field_title(field_id: str) -> str:
    """The title the page shows for *field_id*: the registry's own words."""
    try:
        from foammesh.core.facade.fields import REGISTRY
        descriptor = REGISTRY.get(field_id)
        title = getattr(descriptor, 'title', '') if descriptor else ''
    except Exception:                                 # noqa: BLE001
        title = ''
    if title:
        return str(title)
    leaf = str(field_id).rsplit('.', 1)[-1].replace('_', ' ')
    return leaf[:1].upper() + leaf[1:]


class StepDetailsDialog(QDialog):
    """The calculated settings behind the step, and what they come to.

    The page's own `CalculatedTable` is mounted here rather than copied, so
    there is one table, filled once, by the code that has always filled it.
    It is handed back to the page, as the page filled it, when the dialog
    closes.

    DP-6632. While it is here the table shows each field by the title the
    page gives it (the id is on the cell's tooltip), grouped under a heading
    row per block, with the Field column taking the width the others leave.
    """

    #: Columns of the derived-quantities table: what it is, what it comes
    #: to, and in what.
    DERIVED_HEADINGS = ('Quantity', 'Value', 'Unit')

    def __init__(self, title: str, table=None, derived=(),
                 parent=None) -> None:
        super().__init__(parent)
        self.setObjectName('stepDetailsDialog')
        self.setWindowTitle(title or self.tr('Calculated settings'))
        self.setAccessibleName(self.tr('Calculated settings for this step'))
        layout = QVBoxLayout(self)
        # DP-6632. The tables never scroll (DP-158); the window does, as one
        # page, so it can open at a fixed size whatever the row count.
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName('stepDetailsScroll')
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(self._scroll)
        body.setObjectName('stepDetailsBody')
        inner = QVBoxLayout(body)
        inner.setContentsMargins(0, 0, 0, 0)
        self._scroll.setWidget(body)
        layout.addWidget(self._scroll, 1)
        self._derived = None
        rows = [tuple(row) for row in derived or ()]
        if rows:
            self._derived = QTableWidget(len(rows), 3, body)
            self._derived.setObjectName('stepDerivedQuantities')
            self._derived.setHorizontalHeaderLabels(
                [self.tr(name) for name in self.DERIVED_HEADINGS])
            self._derived.setAccessibleName(
                self.tr('Values derived from the settings on this step'))
            self._derived.setEditTriggers(QTableWidget.NoEditTriggers)
            self._derived.setTabKeyNavigation(False)
            self._derived.verticalHeader().setVisible(False)
            for index, row in enumerate(rows):
                for column in range(3):
                    value = str(row[column]) if column < len(row) else ''
                    self._derived.setItem(index, column,
                                          QTableWidgetItem(value))
            self._derived.resizeColumnsToContents()
            inner.addWidget(self._derived)
        self._table = table
        self._owner = table.parentWidget() if table is not None else None
        self._originals = None
        self._shown = []
        if table is not None:
            table.setParent(body)
            table.setVisible(True)
            inner.addWidget(table)
            self._present(table)
        inner.addStretch(1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close,
                                   parent=self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)
        self.resize(*DETAILS_SIZE)

    # -- DP-6632: titles, blocks and the column rule ------------------------ #

    def _present(self, table) -> None:
        """Show the page's rows by title, under one heading per block."""
        rows, columns = table.rowCount(), table.columnCount()
        if not rows:
            return
        # Copies, not the items: the page's items stay the table's to
        # delete, and the copies go back in when the dialog closes. Copied
        # with the copy constructor: an item from `clone()` crashed the
        # process once the table deleted it (PySide6 ownership).
        self._originals = [[(QTableWidgetItem(table.item(row, column))
                             if table.item(row, column) is not None
                             else None)
                            for column in range(columns)]
                           for row in range(rows)]
        ids = [(cells[0].toolTip() if cells[0] is not None else '')
               for cells in self._originals]
        blocks = {}
        for row, field_id in enumerate(ids):
            # One heading per title: `meshing.base_grid.scale` and the
            # collection `base_grid.vertices` are both "Base grid".
            blocks.setdefault(block_title(_block_of(field_id)), []).append(row)
        # A heading earns its row only on a table with something to group.
        headed = len(blocks) > 1 and rows > 4
        order = []
        for block, members in blocks.items():
            if headed:
                order.append(('block', block))
            order.extend(('row', row) for row in members)
        table.clearSpans()
        table.setRowCount(len(order))
        heading_font = QFont(table.font())
        heading_font.setBold(True)
        self._shown = []
        for index, (kind, value) in enumerate(order):
            if kind == 'block':
                words = self.tr(value)
                for column in range(columns):
                    item = QTableWidgetItem(words if column == 0 else '')
                    item.setToolTip(words)
                    item.setData(BLOCK_ROLE, value or GENERAL_BLOCK)
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                    item.setFont(heading_font)
                    table.setItem(index, column, item)
                    self._shown.append(item)
                if columns > 1:
                    table.setSpan(index, 0, 1, columns)
                continue
            for column, original in enumerate(self._originals[value]):
                item = (QTableWidgetItem(original) if original is not None
                        else QTableWidgetItem(''))
                if column == 0:
                    item.setText(field_title(ids[value]))
                    item.setToolTip(ids[value])
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole,
                                 ids[value])
                table.setItem(index, column, item)
                self._shown.append(item)
        # The Field column takes what the others leave, while it is here.
        table.fitColumns = lambda: self._fitColumns(table)

    def _fitColumns(self, table) -> None:
        """DP-6632: the Field column stretches, the others fit their text."""
        columns = [column for column in range(table.columnCount())
                   if not table.isColumnHidden(column)]
        if not columns:
            return
        header = table.horizontalHeader()
        heading = getattr(table, '_headingWidth', None)

        def floor(column):
            if heading is not None:
                return heading(column)
            item = table.horizontalHeaderItem(column)
            return header.fontMetrics().horizontalAdvance(
                item.text() if item is not None else '') + 20

        first, others = columns[0], columns[1:]
        floors = {column: floor(column) for column in columns}
        wanted = {column: max(floors[column], table.sizeHintForColumn(column))
                  for column in columns}
        wanted[first] += CELL_PAD
        available = table.viewport().width()
        rest = available - sum(wanted[column] for column in others)
        widths = dict(wanted)
        if rest >= max(wanted[first], FIELD_FLOOR):
            # Room for everything: the Field column takes the slack.
            widths[first] = rest
        else:
            # Not enough: the field titles keep what they need (they say
            # which row this is) and the other columns give up the same
            # share of what they hold above their headings; what they
            # lose is on each cell's tooltip.
            widths[first] = min(wanted[first], max(
                floors[first], available - sum(floors[c] for c in others)))
            over = sum(wanted[c] for c in others) - (available - widths[first])
            room = {c: wanted[c] - floors[c] for c in others}
            spare = sum(room.values())
            if over > 0 and spare > 0:
                for column in others:
                    cut = min(room[column], over * room[column] // spare + 1)
                    widths[column] = wanted[column] - cut
        for column in columns:
            header.setSectionResizeMode(column,
                                        QHeaderView.ResizeMode.Fixed)
            table.setColumnWidth(column, widths[column])

    def blockRows(self) -> list:
        """`[(row, block title)]` of the heading rows on screen."""
        table = self._table
        if table is None:
            return []
        found = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is not None and item.data(BLOCK_ROLE):
                found.append((row, item.text()))
        return found

    def fieldRows(self) -> list:
        """`[(row, title shown, field id)]` of the field rows on screen."""
        table = self._table
        if table is None:
            return []
        found = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is not None and not item.data(BLOCK_ROLE):
                found.append((row, item.text(), item.toolTip()))
        return found

    def _restore(self, table) -> None:
        """Give the page back its table exactly as it filled it."""
        if 'fitColumns' in vars(table):
            del table.fitColumns
        originals, self._originals = self._originals, None
        if originals is None:
            return
        mine = {id(item) for item in self._shown}
        refilled = any(
            table.item(row, 0) is not None
            and id(table.item(row, 0)) not in mine
            for row in range(table.rowCount()))
        self._shown = []
        if refilled:
            # The page refilled the table while it was here: keep its rows.
            table.clearSpans()
            return
        table.clearSpans()
        table.setRowCount(0)
        table.setRowCount(len(originals))
        for row, cells in enumerate(originals):
            for column, item in enumerate(cells):
                if item is not None:
                    table.setItem(row, column, QTableWidgetItem(item))

    def table(self):
        """The calculated-settings table, mounted in this dialog."""
        return self._table

    def derivedTable(self):
        """The per-page derived quantities table, or ``None``.

        Read by `tests/unit/test_dp158_the_calculated_table_fits_the_panel_
        it_sits_in.py`, which holds this table to the same rule as the one
        below it. W-O2 found the accessor here with no caller at all, which
        is how the second table in this dialog came to be the one surface in
        the product that DP-158 did not reach.
        """
        return self._derived

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def showEvent(self, event):
        super().showEvent(event)
        self._fit()

    def _fit(self) -> None:
        """DP-158 again, one window on: the tables fit, they do not scroll."""
        table = self._table
        if table is not None:
            fit = getattr(table, 'fitContents', None)
            if fit is not None:
                fit()
        self._fitDerived()

    def _fitDerived(self) -> None:
        """The same rule for the second table, which has no class of its own.

        Plan 33 section 6 check 9, W-O2. `CalculatedTable` carries DP-158 for
        the table below; the derived-quantities table is a plain
        `QTableWidget` and kept the Qt defaults -- a viewport about 192 px
        tall and a scrollbar on each axis for whatever did not fit.

        Stretching the first column rather than resizing all three to
        content is what makes the horizontal case impossible: the three
        widths always add up to the viewport, and the column that takes the
        slack is the one holding the words.
        """
        table = self._derived
        if table is None:
            return
        table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.resizeRowsToContents()
        rows = table.verticalHeader()
        height = table.horizontalHeader().height() + 2 * table.frameWidth()
        height += sum(rows.sectionSize(row) for row in range(table.rowCount()))
        table.setFixedHeight(height)
        header = table.horizontalHeader()
        for column in (1, 2):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)

    def done(self, result) -> None:
        # The table belongs to the page; the dialog only borrowed it.
        table, owner = self._table, self._owner
        self._table = None
        if table is not None:
            self._restore(table)
        if table is not None and owner is not None:
            table.setParent(owner)
            table.setVisible(False)
        super().done(result)
