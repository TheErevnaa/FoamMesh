"""The Gmsh option catalogue as a panel: search, edit, save, restore.

Plan 41 GN2 (O-01..O-03, O-10, T-01).  Every option of the installed Gmsh
build is listed with its default and its manual text; a value typed here is
stored in the project as ``gmsh.options.overrides`` and applied by the runner
after every page control, so the value the user chose is the one Gmsh meshes
with.  An option the page has its own control for stays reachable here; the
Options value wins and the derivation says so.

One panel serves two places:

* the complete, searchable list on the Compute page (``page_id=None``), which
  is what the plan calls the Options dock -- the application has no dock
  widget to host it, so it lives where a run is started;
* an Advanced tier on each of the other Gmsh pages (``page_id='gmsh....'``),
  rendered from the same catalogue and restricted to the options that page
  owns.
"""
from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, Qt, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QPushButton, QStyledItemDelegate, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.facade.field_help import SettingHelp
from foammesh.core.facade.plan48.pa4_routes import replacement_set
from foammesh.core.gmsh import next_run_options
from foammesh.core.gmsh import option_catalogue as catalogue
from foammesh.core.gmsh.export_writers import SCALING_HELD_NOTE
from foammesh.view.main_window.flow_layout import FlowLayout
from foammesh.view.workflow_controls.length_box import (
    LENGTH_ROLE, LengthItemDelegate, mark_length_item, mark_number_item,
)
from foammesh.view.workflow_controls.list_edits import told
from foammesh.view.widgets.answer_label import AnswerLabel
from foammesh.view.widgets.row_buttons import offer_with_row
from widgets import async_dialog

#: Plan 48 GM2. There is no row cut-off: every option of the build is a row,
#: and the label says how many matched the search and the group.
_REMOVE = object()


def _text(value) -> str:
    if isinstance(value, (list, tuple)):
        return ', '.join(str(int(item)) for item in value)
    if isinstance(value, float) and value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return str(value)


#: DP-6618. Width of the Value column.
VALUE_COLUMN_WIDTH = 140
#: DP-6618 (live 2026-12-04). The Default column takes its content up to
#: this width (one long default string made it 5,041 px wide).
DEFAULT_COLUMN_MAX = 90
#: DP-7160. The narrowest the Value and Default columns are made to give the
#: option name room on a narrow sheet: "255, 255, 255, 255" and the longest
#: number Gmsh writes still read whole at these widths.
VALUE_COLUMN_MIN = 104
DEFAULT_COLUMN_MIN = 64
#: DP-7160. Padding a name cell needs beside its text (margins and the frame).
NAME_PADDING = 14
#: The columns. "Also on a page" and "Unit" stay in the model (hidden), and
#: what they say is shown where it reads: the unit after each length number
#: and "· page" after the name of an option a page control also sets.
(COLUMN_NAME, COLUMN_VALUE, COLUMN_DEFAULT, COLUMN_PAGE, COLUMN_UNIT,
 COLUMN_SET_BY) = range(6)
#: D07-S1. The narrowest table that has room for the Set by column; under it
#: the word is read after the option name.
SET_BY_COLUMN_FROM = 520
#: The item role that marks an option a page control also sets.
PAGE_ROLE = Qt.ItemDataRole.UserRole + 7
#: D07-S1. The word after the option name: who sets the value.
SET_BY_ROLE = Qt.ItemDataRole.UserRole + 8


def set_by_words(source: str) -> str:
    """D07-S1. Who sets the value of an option, in the fewest words."""
    return {
        next_run_options.LIST: QCoreApplication.translate(
            'GmshOptionsPanel', 'this list'),
        next_run_options.DEFAULTS: QCoreApplication.translate(
            'GmshOptionsPanel', 'my defaults'),
        next_run_options.PAGE: QCoreApplication.translate(
            'GmshOptionsPanel', 'page'),
        next_run_options.GMSH: 'Gmsh'}[source]


#: DP-7167. Options FoamMesh holds whatever is typed: shown, not editable,
#: with the reason. The manual round (lane N4) set Geometry.OCCScaling to 0.5
#: and 2 here and got the mesh of 1; the row said a value set here wins.
HELD_OPTIONS = {
    'Geometry.OCCScaling': (
        'Held at 1 by FoamMesh: ' + SCALING_HELD_NOTE + '.'),
}


#: Where the Gmsh manual explains the options of a group.
OPTIONS_MANUAL = 'https://gmsh.info/doc/texinfo/gmsh.html'
MANUAL_SECTIONS = {group: f'#{group}-options'
                   for group in ('General', 'Geometry', 'Mesh', 'Solver')}


def _help_of(option) -> SettingHelp:
    """DP-8174. What the Help pane shows of *option*."""
    return SettingHelp(
        option.name, option.label, GmshOptionsPanel._describe(option),
        keyword=option.name,
        manual_url=OPTIONS_MANUAL + MANUAL_SECTIONS.get(option.group, ''))


class _NameDelegate(QStyledItemDelegate):
    """DP-6618. The option name, cut in the middle when it must be cut (the
    group and the last word stay), with who sets it ("· page") when
    the table has no room for the Set by column. The item's text stays the option name."""

    def initStyleOption(self, option, index) -> None:    # noqa: N802
        super().initStyleOption(option, index)
        # DP-9035: "Geomet...erence" told no two options apart. The group
        # goes first when the name does not fit, then its start.
        option.textElideMode = Qt.TextElideMode.ElideLeft
        suffix = ''
        if index.data(SET_BY_ROLE) and index.model() is not None and (
                self.parent().isColumnHidden(COLUMN_SET_BY)):
            suffix = '  · ' + index.data(SET_BY_ROLE)
        name = option.text
        width = option.rect.width() - NAME_PADDING
        if width > 0 and option.fontMetrics.horizontalAdvance(
                name + suffix) > width:
            name = name.split('.', 1)[-1]
        option.text = name + suffix


class _UnitLengthDelegate(LengthItemDelegate):
    """DP-6618. A length shows its display unit after the number, so the
    Unit column is not needed to read it."""

    def initStyleOption(self, option, index) -> None:    # noqa: N802
        super().initStyleOption(option, index)
        if index.data(LENGTH_ROLE) and option.text:
            option.text = f'{option.text} {display_unit.current()}'


class _OptionsTable(QTableWidget):
    """The options table; a row's drop-down is made when it is wanted.

    DP-7663. MEASURED: a drop-down for each of the some 400 bool and enum
    options, made with the list, held the window for 1.3 s as the page was
    built, nearly all of it for rows nobody had scrolled to. A row's
    drop-down is made as the row comes into view, or as it is asked for.
    """

    #: Rows made beside the ones in view, so a wheel step shows them ready.
    SPARE_ROWS = 4

    def __init__(self, rows, columns, parent=None):
        super().__init__(rows, columns, parent)
        self._makers: dict = {}
        self.verticalScrollBar().valueChanged.connect(self.makeRowsInView)

    def help_descriptor(self, row=None):
        """What the Help pane shows: the option of *row*, or of the current
        one."""
        item = self.item(self.currentRow() if row is None else row,
                         COLUMN_NAME)
        return None if item is None else _help_of(
            catalogue.get(item.data(Qt.ItemDataRole.UserRole)))

    def setMakers(self, makers: dict) -> None:
        """``row -> callable`` for the rows whose value is a drop-down."""
        self._makers = dict(makers)
        self.makeRowsInView()

    def _make(self, row: int) -> None:
        maker = self._makers.pop(row, None)
        if maker is not None:
            self.setCellWidget(row, COLUMN_VALUE, maker())

    def cellWidget(self, row, column):                     # noqa: N802
        if column == COLUMN_VALUE:
            self._make(row)
        return super().cellWidget(row, column)

    def makeRowsInView(self, *_args) -> None:              # noqa: N802
        if not self._makers or not self.isVisible():
            return
        first = self.rowAt(0)
        if first < 0:
            return
        last = self.rowAt(self.viewport().height() - 1)
        last = self.rowCount() - 1 if last < 0 else last
        for row in range(max(0, first - self.SPARE_ROWS),
                         min(self.rowCount(), last + self.SPARE_ROWS + 1)):
            self._make(row)

    def showEvent(self, event):                            # noqa: N802
        super().showEvent(event)
        self.makeRowsInView()

    def resizeEvent(self, event):                          # noqa: N802
        super().resizeEvent(event)
        self.makeRowsInView()


class GmshOptionsPanel(QWidget):
    """Edits ``gmsh.options.overrides``; adoptable by a task page."""

    #: The settings edited here (the command palette finds them by it).
    edited_fields = (catalogue.OVERRIDES_FIELD,)

    dirtyChanged = Signal(bool)

    def __init__(self, client, page_id=None, parent=None):
        super().__init__(parent)
        self._client = client
        self._page_id = page_id
        self._embedded = False
        self._stored: dict = {}
        #: Whether the table has been filled once (IP10: a same-value reload
        #: leaves it as it is).
        self._filled = False
        #: DP-9478. What sets an option this list does not: the start-up
        #: defaults and the page controls (read when the list is seen).
        self._startup: dict = {}
        self._page: dict = {}
        self._pageWhy = ''
        self._pageKey = None
        self._pending: dict = {}
        #: DP-7776. What each pending option was stored as when it was
        #: changed here, and the stored ones the person has been told of.
        self._edited_from: dict = {}
        #: DP-7981. The edits on their way to the case.
        self._sent = None
        self._told: dict = {}
        self._filling = False
        self._error = ''
        self.setObjectName('gmshOptionsPanel' if page_id is None
                           else 'gmshOptionsTier')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self._summary = QLabel(self)
        self._summary.setObjectName('gmshOptionsSummary')
        self._summary.setWordWrap(True)
        layout.addWidget(self._summary)

        row = QHBoxLayout()
        self._search = QLineEdit(self)
        self._search.setObjectName('gmshOptionsSearch')
        self._search.setPlaceholderText(self.tr('Search names and help'))
        self._search.setAccessibleName('Search the Gmsh options')
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(self._fill)
        row.addWidget(self._search, 1)
        self._group = QComboBox(self)
        self._group.setObjectName('gmshOptionsGroup')
        self._group.setAccessibleName('Option group')
        self._group.addItem(self.tr('All groups'), '')
        for group in catalogue.GROUPS:
            self._group.addItem(group, group)
        self._group.currentIndexChanged.connect(self._fill)
        row.addWidget(self._group)
        layout.addLayout(row)
        # DP-6618. "Set by me" was cut to "Set ..."; the short words fit.
        # DP-7082. They did not either: beside the search box and the group
        # list on the Generate sheet (about 380 px) the sheet's eliser gave
        # the box its 60 px minimum and it read "Ch…". It has a line of its
        # own under the search, where the whole label always fits.
        self._changed = QCheckBox(self.tr('Changed only'), self)
        self._changed.setToolTip(self.tr('Show only the options you have set'))
        self._changed.setObjectName('gmshOptionsChangedOnly')
        self._changed.toggled.connect(self._fill)
        second = QHBoxLayout()
        second.addWidget(self._changed)
        second.addStretch(1)
        # D07-S1. The same words as in the list.
        self._setBy = QComboBox(self)
        self._setBy.setObjectName('gmshOptionsSetBy')
        self._setBy.setAccessibleName('Set by')
        self._setBy.setToolTip(self.tr(
            'Show only the options whose value comes from here. This list '
            'wins over your defaults, those win over the pages, and Gmsh '
            'uses its own value for the rest.'))
        self._setBy.addItem(self.tr('Set by: any'), '')
        for source in next_run_options.SET_BY:
            self._setBy.addItem(
                self.tr('Set by: %1').replace('%1', set_by_words(source)),
                source)
        self._setBy.currentIndexChanged.connect(self._fill)
        second.addWidget(self._setBy)
        layout.addLayout(second)
        if page_id is not None:
            self._group.setVisible(False)
        # DP-8007. They choose which rows are listed, never a value, so a
        # locked step keeps them.
        for control in (self._search, self._group, self._changed,
                        self._setBy):
            control.setProperty('foammeshLiveWhenLocked', True)

        self._table = _OptionsTable(0, 6, self)
        self._table.setObjectName('gmshOptionsTable')
        self._table.setHorizontalHeaderLabels(
            [self.tr('Option'), self.tr('Value'), self.tr('Default'),
             self.tr('Also on a page'), self.tr('Unit'),
             self.tr('Set by')])
        # UXB3c. A length option holds model units and shows the display unit.
        self._lengths = _UnitLengthDelegate(self._table)
        self._table.setItemDelegateForColumn(1, self._lengths)
        self._table.setItemDelegateForColumn(2, self._lengths)
        self._names = _NameDelegate(self._table)
        self._table.setItemDelegateForColumn(COLUMN_NAME, self._names)
        display_unit.subscribe(self._on_display_unit)
        self._table.verticalHeader().setVisible(False)
        # DP-6618 (dialog review 2026-12-04). The Value column took the
        # width and the names were cut ("Geometry.Auto..."), "Default" read
        # "Defaul" and a horizontal scroll bar appeared. The name stretches
        # (full name and help in its tooltip), Value is a fixed ~140 px and
        # the rest take their content; nothing scrolls sideways.
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(1, VALUE_COLUMN_WIDTH)
        self._table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Live 2026-12-04: the five columns came to 539 px in a 410 px
        # table, so the name got 100 px and "Also on a page" and "Unit" sat
        # off the edge where nothing could reach them. Default takes its
        # content up to DEFAULT_COLUMN_MAX; the page note and the unit are
        # shown in the name and the numbers (the columns stay, hidden, for
        # whatever reads them), so three columns share the width.
        header.setSectionResizeMode(
            COLUMN_DEFAULT, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(
            COLUMN_SET_BY, QHeaderView.ResizeMode.Fixed)
        header.setMinimumSectionSize(36)
        header.setStretchLastSection(False)
        self._table.setColumnHidden(COLUMN_PAGE, True)
        self._table.setColumnHidden(COLUMN_UNIT, True)
        self._table.setMinimumWidth(0)
        self._table.setMinimumHeight(220)
        self._table.itemChanged.connect(self._on_item_changed)
        self._table.currentCellChanged.connect(self._on_current)
        # DP-7160. The widths are shared again whenever the table is resized.
        self._nameWidth = 0
        self._table.viewport().installEventFilter(self)
        layout.addWidget(self._table)

        self._help = QLabel(self)
        self._help.setObjectName('gmshOptionsHelp')
        self._help.setWordWrap(True)
        layout.addWidget(self._help)
        self._errorLabel = AnswerLabel(self)
        self._errorLabel.setObjectName('gmshOptionsError')
        self._errorLabel.setProperty('foammeshStatus', 'error')
        self._errorLabel.setVisible(False)
        layout.addWidget(self._errorLabel)
        self._fileNote = QLabel(self)                         # DP-9526
        self._fileNote.setObjectName('gmshOptionsFileNote')
        self._fileNote.setWordWrap(True)
        self._fileNote.setVisible(False)
        layout.addWidget(self._fileNote)

        # DP-6618 (live): six buttons are wider than the panel on the Compute
        # page; they wrap onto a second line instead of running off it.
        buttons = FlowLayout(spacing=6)
        for attribute, text, slot in (
                ('_resetOne', self.tr('Reset option'), self.reset_current),
                ('_resetAll', self.tr('Reset all'), self.reset_all),
                ('_openOpt', self.tr('Open .opt…'), self._choose_open),
                ('_saveOpt', self.tr('Save .opt…'), self._choose_save),
                ('_saveDefault', self.tr('Save as my defaults'),
                 self.save_as_defaults),
                ('_useDefault', self.tr('Use my defaults'),
                 self.use_defaults)):
            button = QPushButton(text, self)
            button.clicked.connect(lambda _checked=False, slot=slot: slot())
            setattr(self, attribute, button)
            buttons.addWidget(button)
        # DP-9478. What the four that touch the defaults do, and to whom.
        self._saveDefault.setToolTip(self.tr(
            'Every project starts with your defaults, also the ones you '
            'already have: an option a project does not set takes them. This '
            'adds the options set here to them. To take one out, set it to '
            "Gmsh's own value and save again."))
        self._useDefault.setToolTip(self.tr(
            'Store your defaults in this project, in place of the options '
            'set here, so that a later change of them does not reach it'))
        self._resetOne.setToolTip(self.tr(
            'Take the option out of this list. Your default then applies, or '
            "the page's value, or Gmsh's own."))
        self._resetAll.setToolTip(self.tr(
            'Take every option out of this list. Your defaults, the pages '
            'and Gmsh then set them.'))
        if page_id is not None:
            for attribute in ('_openOpt', '_saveOpt', '_saveDefault',
                              '_useDefault'):
                getattr(self, attribute).setVisible(False)
        layout.addLayout(buttons)
        self._offerReset()
        self.reload()

    def _on_display_unit(self) -> None:
        """The display unit changed: same stored values, new words."""
        try:
            self._fill()
        except RuntimeError:
            pass

    # -- the FieldGroupPage-shaped surface a task page adopts --------------- #

    def setEmbedded(self, embedded: bool = True) -> None:
        self._embedded = bool(embedded)

    @property
    def is_dirty(self) -> bool:
        return bool(self._pending)

    def effective(self) -> dict:
        """What the project will hold once the pending edits are committed."""
        return self._over(self._stored)

    def _over(self, stored) -> dict:
        mapping = dict(stored)
        for name, value in self._pending.items():
            if value is _REMOVE:
                mapping.pop(name, None)
            else:
                mapping[name] = value
        return mapping

    def pending_patch(self) -> dict:
        if not self._pending:
            return {}
        return {catalogue.OVERRIDES_FIELD:
                catalogue.overrides_to_text(self._over(self._stored_now()))}

    def _stored_now(self) -> dict:
        """The options as the case stores them now (DP-7776)."""
        try:
            raw = self._client.field_values(
                (catalogue.OVERRIDES_FIELD,)).get(catalogue.OVERRIDES_FIELD)
            return catalogue.overrides_from_text(getattr(raw, 'value', raw))
        except Exception:                                # noqa: BLE001
            return self._stored

    def rowEditClash(self) -> str:
        """DP-7776. The options changed here and, since, in the project."""
        stored = self._stored_now()
        clashes = {}
        for name, value in self._pending.items():
            there = stored.get(name, _REMOVE)
            before = self._edited_from.get(name, there)
            if not (self._alike(name, there, before)
                    or self._alike(name, there, value)):
                clashes[name] = there
        if not clashes or clashes == self._told:
            return ''
        self._told = clashes
        said = [self.tr('%1 was changed elsewhere and here (%2 there, %3 '
                        'here).').replace('%1', name).replace(
                            '%2', self._words(there)).replace(
                                '%3', self._words(self._pending[name]))
                for name, there in clashes.items()]
        return told(self, self.tr('Gmsh options'), said)

    def _editsSent(self) -> None:
        """DP-7981. These edits go to the case now."""
        self._sent = dict(self._pending), dict(self._stored)

    def _ownStored(self, sent: dict) -> None:
        """DP-7981. The patch *sent* is stored now, from here: an option set
        again meanwhile was not changed elsewhere, and one put back
        meanwhile is an edit of what is stored."""
        going, self._sent = self._sent, None
        if going is None or catalogue.OVERRIDES_FIELD not in sent:
            return
        edits, before = going
        for name, value in edits.items():
            if name not in self._pending:           # put back meanwhile
                self._filled = False
            now = self._pending.get(name, before.get(name, _REMOVE))
            if self._alike(name, now, value):
                self._pending.pop(name, None)
                self._edited_from.pop(name, None)
            else:
                self._pending[name] = now
                self._edited_from[name] = value

    def _words(self, value) -> str:
        return self.tr('default') if value is _REMOVE else str(value)

    @staticmethod
    def _alike(name, left, right) -> bool:
        if left is _REMOVE or right is _REMOVE:
            return left is right
        return catalogue.same_value(catalogue.get(name), left, right)

    def reload(self, *, discard_pending: bool = True) -> None:
        dropped = discard_pending and bool(self._pending)
        if discard_pending:
            self._pending.clear()
            self._edited_from.clear()
            self._told = {}
            self._sent = None
        stored = self._read_stored()
        # Plan 50 IP10 (DP-6343). A page refresh reloads this panel (DP-7091);
        # when the stored overrides are the ones already shown and no edit was
        # dropped, the table stays as it is: rebuilding it made and destroyed
        # some 2,000 widgets (a combo box per bool and enum option) on every
        # refresh of the Generate page.
        # DP-9478: what the pages and the saved defaults set is shown too.
        below = self._readBelow()
        if self._filled and not dropped and not below and (
                stored == self._stored):
            return
        self._stored = stored
        self._fill()
        self.dirtyChanged.emit(self.is_dirty)

    def _readBelow(self, force: bool = False) -> bool:
        """DP-9478. Read what applies where this list says nothing; whether
        it changed. The pages are read when the list is on screen, or when an
        edit needs them (*force*), and once per state of the project."""
        before = self._startup, self._page, self._pageWhy
        self._startup = catalogue.live_startup_defaults()
        reader = getattr(self._client, 'gmsh_page_options', None)
        if reader is not None and (force or self.isVisible()):
            try:
                key = self._client.revisions()
            except Exception:                            # noqa: BLE001
                key = None
            if key is None or key != self._pageKey:
                self._pageKey = key
                try:
                    self._page, self._pageWhy = reader()
                except Exception as error:               # noqa: BLE001
                    self._page, self._pageWhy = {}, str(error)
        return before != (self._startup, self._page, self._pageWhy)

    def showEvent(self, event):                          # noqa: N802
        super().showEvent(event)
        if self._readBelow():
            self._fill()

    def revert(self) -> None:
        self.reload(discard_pending=True)

    def _read_stored(self) -> dict:
        try:
            values = self._client.field_values((catalogue.OVERRIDES_FIELD,))
            raw = values.get(catalogue.OVERRIDES_FIELD)
            raw = getattr(raw, 'value', raw)
            return catalogue.overrides_from_text(raw)
        except Exception as error:                       # noqa: BLE001
            self._show_error(str(error))
            return {}

    # -- the table ----------------------------------------------------------- #

    def _scope(self):
        group = self._group.currentData() or ''
        if self._page_id is not None:
            words = self._search.text().lower().split()
            return [option for option in catalogue.options_for_page(
                        self._page_id)
                    if all(word in (option.name + ' ' + option.help).lower()
                           for word in words)]
        return list(catalogue.search(self._search.text(), group))

    def _fill(self, *_args) -> None:
        self._filled = True
        mapping = self.effective()
        options = self._scope()
        if self._changed.isChecked():
            options = [o for o in options if o.name in mapping]
        wanted = self._setBy.currentData() or ''
        if wanted:
            options = [o for o in options
                       if self._next(o, mapping)[1] == wanted]
        shown = options
        makers = {}
        self._filling = True
        self._table.setUpdatesEnabled(False)
        try:
            self._table.setMakers({})
            self._table.clearContents()
            self._table.setRowCount(len(shown))
            for index, option in enumerate(shown):
                name_item = QTableWidgetItem(option.name)
                name_item.setFlags(Qt.ItemFlag.ItemIsEnabled
                                   | Qt.ItemFlag.ItemIsSelectable)
                name_item.setToolTip(
                    option.name + chr(10) * 2 + option.help if option.help
                    else option.name)
                name_item.setData(Qt.ItemDataRole.UserRole, option.name)
                # DP-9478: what the next run uses, not Gmsh's default.
                value, source = self._next(option, mapping)
                value_item = QTableWidgetItem(_text(value))
                flags = (Qt.ItemFlag.ItemIsEnabled
                         | Qt.ItemFlag.ItemIsSelectable)
                held = option.name in HELD_OPTIONS
                if not option.read_only and not held:
                    flags |= Qt.ItemFlag.ItemIsEditable
                value_item.setFlags(flags)
                value_item.setToolTip(self._describe(option))
                if option.name in mapping:
                    font = value_item.font()
                    font.setBold(True)
                    value_item.setFont(font)
                default_item = QTableWidgetItem(_text(option.default))
                default_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                default_item.setToolTip(
                    self.tr('Default: %s') % _text(option.default))
                set_by_item = QTableWidgetItem()
                set_by_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                self._sayWho(name_item, set_by_item, option, source)
                unit_item = QTableWidgetItem(
                    display_unit.current() if option.is_length else '')
                unit_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                if option.is_length:
                    mark_length_item(value_item)
                    mark_length_item(default_item)
                elif (option.storage == 'number'
                        and option.kind not in ('bool', 'enum')):
                    mark_number_item(value_item, whole=option.kind in (
                        'int', 'bitmask'))                      # DP-8953
                self._table.setItem(index, 0, name_item)
                self._table.setItem(index, 1, value_item)
                self._table.setItem(index, 2, default_item)
                # Plan 42 SG20. An option a page control also sets: say so,
                # and which one wins.
                note = catalogue.precedence_note(option.name)
                # DP-6618: the page note reads after the name ("· page"),
                # in full in the name's tooltip and on the help line.
                name_item.setData(PAGE_ROLE, bool(note))
                if note:
                    name_item.setToolTip(name_item.toolTip() + chr(10) * 2
                                         + note)
                page_item = QTableWidgetItem(
                    self.tr('page control: Options wins') if note else '')
                page_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
                page_item.setToolTip(note)
                self._table.setItem(index, 3, page_item)
                self._table.setItem(index, 4, unit_item)
                self._table.setItem(index, COLUMN_SET_BY, set_by_item)
                if not option.read_only and option.kind in ('bool', 'enum'):
                    makers[index] = (
                        lambda option=option, value=value:
                        self._combo_for(option, value))
            self._table.setMakers(makers)
        finally:
            self._table.setUpdatesEnabled(True)
            self._filling = False
        self._offerReset()
        self._fitDefaultColumn()
        self._sayCounts(len(shown), mapping)

    def _next(self, option, mapping) -> tuple:
        """``(value, set by)`` of *option* in the next run."""
        return next_run_options.value_of(
            option, mapping, self._startup, self._page)

    def _sayWho(self, name_item, item, option, source) -> None:
        """D07-S1. Who sets *option*: in its column, and after its name on a
        table too narrow for the column."""
        words = set_by_words(source)
        name_item.setData(SET_BY_ROLE, '' if source == next_run_options.GMSH
                          else words)
        item.setText(words)
        item.setToolTip({
            next_run_options.LIST: self.tr('Set in this list.'),
            next_run_options.DEFAULTS: self.tr(
                'Set by your defaults, which every project starts with. A '
                'value set here wins.'),
            next_run_options.PAGE: self.tr(
                'Set by a control on a page. A value set here wins.'),
            next_run_options.GMSH: self.tr(
                "Gmsh's own default; nothing sets it.")}[source])

    def _sayCounts(self, shown: int, mapping) -> None:
        text = f'{shown} options shown. {len(mapping)} set from this list'
        # DP-9478. "0 set from this list" was said of a project that my
        # defaults changed.
        mine = sum(1 for name in self._startup if name not in mapping)
        text += f', {mine} from my defaults.' if mine else '.'
        if self._pageWhy:
            text += ' ' + self.tr(
                'The values the pages set are not shown: %1').replace(
                    '%1', self._pageWhy)
        self._summary.setText(display_unit.in_text(text))

    def _fitDefaultColumn(self) -> None:
        """DP-6618. Default is as wide as what it shows, up to
        :data:`DEFAULT_COLUMN_MAX` (a longer default is cut, whole in its
        own tooltip); the name takes the rest."""
        table = self._table
        header = table.horizontalHeader()
        wanted = max(table.sizeHintForColumn(COLUMN_DEFAULT),
                     header.sectionSizeFromContents(COLUMN_DEFAULT).width())
        self._defaultWanted = max(header.minimumSectionSize(),
                                  min(wanted, DEFAULT_COLUMN_MAX))
        metrics = table.fontMetrics()
        widest = 0
        self._setByWanted = 0
        for row in range(table.rowCount()):
            item = table.item(row, COLUMN_NAME)
            if item is None:
                continue
            width = metrics.horizontalAdvance(item.text())
            if self._table.viewport().width() < SET_BY_COLUMN_FROM and (
                    item.data(SET_BY_ROLE)):
                width += metrics.horizontalAdvance(
                    '  · ' + item.data(SET_BY_ROLE))
            widest = max(widest, width)
        self._nameWidth = widest + NAME_PADDING if widest else 0
        self._setByWanted = NAME_PADDING + max(
            metrics.horizontalAdvance(set_by_words(source))
            for source in next_run_options.SET_BY)
        self._shareColumns()

    def _shareColumns(self) -> None:
        """DP-7160. Give the option name the width it needs before Value
        and Default take theirs.

        MEASURED in the manual round (Generate sheet at 1600x1000, Search
        "Color"): Value held a fixed 140 px and Default 90 px of a 380 px
        table, so the name had about 140 px and read "General.Co...bientLight".
        Value now gives way first (down to :data:`VALUE_COLUMN_MIN`), then
        Default (down to :data:`DEFAULT_COLUMN_MIN`); the name stretches into
        what is left. A wide table keeps the old widths.
        """
        table = self._table
        available = table.viewport().width()
        default = getattr(self, '_defaultWanted', DEFAULT_COLUMN_MAX)
        value = VALUE_COLUMN_WIDTH
        need = self._nameWidth
        # D07-S1. A narrow sheet reads who sets a value after its name.
        wide = available >= SET_BY_COLUMN_FROM
        if table.isColumnHidden(COLUMN_SET_BY) is wide:
            table.setColumnHidden(COLUMN_SET_BY, not wide)
        if wide:
            words = getattr(self, '_setByWanted', 80)
            table.setColumnWidth(COLUMN_SET_BY, words)
            available -= words
        if need and available > 0:
            short = need + value + default - available
            if short > 0:
                give = min(short, max(0, value - VALUE_COLUMN_MIN))
                value -= give
                short -= give
            if short > 0:
                default -= min(short, max(0, default - DEFAULT_COLUMN_MIN))
        table.setColumnWidth(COLUMN_VALUE, value)
        table.setColumnWidth(COLUMN_DEFAULT, default)

    def eventFilter(self, watched, event):                 # noqa: N802
        if (event.type() == QEvent.Type.Resize
                and watched is self._table.viewport()):
            self._shareColumns()
        return super().eventFilter(watched, event)

    @staticmethod
    def _choices_of(option):
        if option.kind == 'bool':
            return ((0, 'off'), (1, 'on'))
        return tuple(option.choices)

    def _combo_for(self, option, value):
        """Plan 48 GM2. A bool or an enum is picked from its native range."""
        combo = QComboBox(self._table)
        combo.setObjectName('gmshOptionCombo')
        combo.setAccessibleName(option.name)
        combo.setProperty('optionName', option.name)
        combo.help_descriptor = _help_of(option)
        choices = self._choices_of(option)
        try:
            current = int(float(value))
        except (TypeError, ValueError):
            current = None
        for key, label in choices:
            combo.addItem(f'{key}: {label}', key)
        index = combo.findData(current)
        if index < 0 and current is not None:
            combo.addItem(f'{current}', current)
            index = combo.count() - 1
        combo.setCurrentIndex(max(index, 0))
        combo.setToolTip(self._describe(option))
        combo.activated.connect(
            lambda _i, combo=combo, name=option.name:
            self._combo_picked(name, combo.currentData()))
        return combo

    def _combo_picked(self, name, key) -> None:
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.text() == name:
                self._filling = True
                try:
                    self._table.item(row, 1).setText(_text(key))
                finally:
                    self._filling = False
        self.set_option(name, key, _from_table=True)

    @staticmethod
    def _describe(option) -> str:
        text = option.help
        if option.kind == 'enum':
            text += ' | allowed: ' + ', '.join(
                f'{key}: {label}' for key, label in option.choices)
        elif option.kind == 'bitmask' and option.bits:
            text += ' | bits: ' + ', '.join(
                f'{2 ** bit} = {label}' if option.name.endswith('Clip')
                else f'digit {bit} = {label}' for bit, label in option.bits)
        elif option.minimum is not None or option.maximum is not None:
            low = '' if option.minimum is None else f'{option.minimum:g}'
            high = '' if option.maximum is None else f'{option.maximum:g}'
            text += f' | range: {low} to {high}'
        if option.read_only:
            text += ' | read-only'
        if option.name in HELD_OPTIONS:
            # DP-7167: say it is pinned, and why, instead of the page note
            # that said a value here wins.
            return text + ' | ' + HELD_OPTIONS[option.name]
        note = catalogue.precedence_note(option.name)
        if note:
            text += ' | ' + note
        return text

    def _row_option(self, row: int):
        item = self._table.item(row, 0)
        return catalogue.get(item.data(Qt.ItemDataRole.UserRole)) \
            if item else None

    def _on_current(self, row, _column, _prow, _pcol) -> None:
        option = self._row_option(row) if row >= 0 else None
        self._help.setText('' if option is None else self._describe(option))
        self._offerReset()

    def _offerReset(self) -> None:
        """DP-8988. With no row chosen the button did nothing, unsaid."""
        row = self._table.currentRow()
        offer_with_row(self._resetOne, 0 <= row < self._table.rowCount())

    def _on_item_changed(self, item) -> None:
        if self._filling or item.column() != 1:
            return
        option = self._row_option(item.row())
        if option is None:
            return
        self.set_option(option.name, item.text(), _from_table=True)

    # -- editing ------------------------------------------------------------- #

    def set_option(self, name: str, raw, *, _from_table: bool = False) -> bool:
        """Set one option; ``False`` (with the reason shown) if refused."""
        try:
            value = catalogue.parse_value(name, raw)
        except catalogue.OptionRefusal as error:
            self._show_error(str(error))
            if _from_table:
                self._mark_invalid(name)
            return False
        self._show_error('')
        option = catalogue.get(name)
        value = list(value) if isinstance(value, tuple) else value
        # DP-9478. Gmsh's own value is a choice where my defaults or a page
        # set another one: only a value the run uses anyway needs no row.
        self._readBelow(force=True)
        if not self._pageWhy and next_run_options.needs_no_row(
                option, value, self._startup, self._page):
            self._stage(name, _REMOVE)
        else:
            self._stage(name, value)
        if not _from_table:
            self._fill()
        else:
            self._restyle_row(name)
        return True

    def _stage(self, name, value) -> None:
        stored = self._stored.get(name, _REMOVE)
        if value is _REMOVE and stored is _REMOVE:
            same = True
        elif value is _REMOVE or stored is _REMOVE:
            same = False
        else:
            same = catalogue.same_value(catalogue.get(name), value, stored)
        if same:
            self._pending.pop(name, None)
            self._edited_from.pop(name, None)
        else:
            if name not in self._pending:
                self._edited_from[name] = stored
            self._pending[name] = value
        self.dirtyChanged.emit(self.is_dirty)

    def _mark_invalid(self, name) -> None:
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.text() == name:
                self._table.item(row, 1).setForeground(
                    QBrush(QColor('#c62828')))

    def _restyle_row(self, name) -> None:
        mapping = self.effective()
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item and item.text() == name:
                self._filling = True
                try:
                    value_item = self._table.item(row, 1)
                    value_item.setForeground(QBrush())
                    font = value_item.font()
                    font.setBold(name in mapping)
                    value_item.setFont(font)
                    # DP-9478: who sets it, and the value that then applies.
                    option = catalogue.get(name)
                    value, source = self._next(option, mapping)
                    if name not in mapping:
                        value_item.setText(_text(value))
                    self._sayWho(item, self._table.item(row, COLUMN_SET_BY),
                                 option, source)
                finally:
                    self._filling = False
        self._sayCounts(self._table.rowCount(), mapping)

    def reset_current(self) -> None:
        row = self._table.currentRow()
        option = self._row_option(row) if row >= 0 else None
        if option is not None:
            self._stage(option.name, _REMOVE)
            self._fill()

    def reset_all(self) -> None:
        for name in list(self.effective()):
            self._stage(name, _REMOVE)
        self._fill()

    def replace_with(self, mapping: dict) -> bool:
        """Make *mapping* the whole set (an .opt file, the user's defaults).

        Validated first: a file with one bad line changes nothing.
        """
        try:
            catalogue.resolve_overrides(mapping)
        except catalogue.OptionRefusal as error:
            self._show_error(str(error))
            return False
        self._show_error('')
        self._readBelow(force=True)
        wanted = replacement_set(mapping, self._page)
        for name in list(self.effective()):
            if name not in wanted:
                self._stage(name, _REMOVE)
        for name, value in wanted.items():
            self._stage(name, value)
        self._fill()
        return True

    # -- files ---------------------------------------------------------------- #

    def load_opt_file(self, path) -> bool:
        left_out = []
        try:
            mapping = catalogue.read_opt_file(path, left_out)
        except (OSError, catalogue.OptionRefusal) as error:
            self._show_error(str(error))
            return False
        done = self.replace_with(mapping)
        if done and left_out:
            self._fileNote.setText(self.tr(
                'Left out, because Gmsh only reports them: {0}.').format(
                    ', '.join(left_out)))
            self._fileNote.setVisible(True)
        return done

    def save_opt_file(self, path) -> bool:
        try:
            catalogue.write_opt_file(path, self.effective())
        except OSError as error:
            self._show_error(str(error))
            return False
        return True

    def _choose_open(self) -> None:
        # Plan 50 IP19: no nested event loop.
        async_dialog.getOpenFileName(
            self, self.tr('Open a Gmsh options file'), '',
            self.tr('Gmsh options (*.opt)') + ';;' + self.tr('All files (*)'),
            then=lambda path, _filter: path and self.load_opt_file(path))

    def _choose_save(self) -> None:
        async_dialog.getSaveFileName(
            self, self.tr('Save the Gmsh options'), 'options.opt',
            self.tr('Gmsh options (*.opt)'),
            then=lambda path, _filter: path and self.save_opt_file(path))

    def save_as_defaults(self) -> bool:
        try:
            catalogue.save_defaults(catalogue.defaults_with(self.effective()))
        except (OSError, catalogue.OptionRefusal) as error:
            self._show_error(str(error))
            return False
        self._show_error('')
        self._readBelow()
        self._fill()
        return True

    def use_defaults(self) -> bool:
        try:
            mapping = catalogue.load_defaults()
        except catalogue.OptionRefusal as error:
            self._show_error(str(error))
            return False
        return self.replace_with(mapping)

    def _show_error(self, text: str) -> None:
        self._error = text
        self._errorLabel.setText(display_unit.in_text(text))
        self._errorLabel.setVisible(bool(text))
        self._fileNote.setVisible(False)

    def last_error(self) -> str:
        return self._error
