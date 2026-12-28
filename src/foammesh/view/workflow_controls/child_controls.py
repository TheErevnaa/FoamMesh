"""Repeatable child controls for the Local Sizing and Boundary Layers tasks.

Plan 17 §5.10 and §5.13 model these as parent tasks owning ordered child items
with stable IDs.  The children are an ``IntKeyList`` collection in the schema,
so they are created, edited, and removed through the collection facade
operations (``<collection>.create`` / ``.patch`` / ``.remove``) rather than a
scalar configuration patch.
"""
from __future__ import annotations

from collections.abc import Mapping
from math import isclose
from pathlib import Path

from PySide6.QtCore import (
    QCoreApplication, QEvent, QPoint, QSize, Qt, QTimer, Signal)
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QGroupBox, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QPushButton, QScrollArea, QStyle,
    QStyleOptionHeaderV2, QTableWidget, QTableWidgetItem, QVBoxLayout,
    QWidget,
)

from foammesh.core.facade.field_adapters import EntityAdapter
from foammesh.core.facade.fields import REGISTRY, FieldType
from foammesh.app import app
from foammesh.core.selection import SelectionKind, SelectionStatus
from foammesh.support.weak_slot import weak_slot
from foammesh.view.facade_client import NoOpenCaseError, one_press, submit
from foammesh.view.theming.metrics import GAP_TIGHT, MARGIN_TIGHT
from foammesh.view.theming.status_colors import (
    style_tight_headings, style_tightest_headings)

from foammesh.core import display_unit
from foammesh.view.widgets.folder_header import open_folds_round
from foammesh.view.widgets.name_column import fit_name_column
from foammesh.view.widgets.row_buttons import offer_with_row
from foammesh.view.widgets.table_filling import filling

from .field_widgets import FieldEditor, _is_length
from .labels import humanise_option
from widgets import async_message_box as messages
from widgets.async_dialog import openDialog


#: DP-7111. Fields a collection keeps that no run reads, so the row editor
#: does not draw them (DP-609 greyed them with the reason).
INERT_EDITOR_FIELDS: dict = {
    'gmsh.size_fields.controls': frozenset({'priority'}),
    'gmsh.surface_sizes.controls': frozenset({'priority'}),
    'gmsh.volume_controls.controls': frozenset({'priority'}),
}

#: DP-8088. Marks the program keeps in a row: read, but no choice, so never
#: drawn and never named to a person.
KEPT_MARKS: dict = {
    'meshing.castellation.surface_refinements': frozenset({
        'zone_inside_point_set'}),
}


def collection_adapter(collection_id: str) -> EntityAdapter:
    """The same element adapter the facade validates patches with.

    Editors must be keyed by the adapter's semantic relative IDs
    (``scope_token``), not the storage schema keys (``scopeToken``):
    ``normalize_patch`` rejects unknown relative IDs, so any other keying
    produces controls whose edits the facade refuses.
    """
    return EntityAdapter(REGISTRY.collections[collection_id])


def element_descriptors(collection_id: str) -> dict:
    """Typed descriptors for one collection element, keyed by relative ID."""
    adapter = collection_adapter(collection_id)
    return {relative_id: field.descriptor
            for relative_id, field in adapter.fields.items()}


#: DP-8505. What the scope catalogue was last published from in this turn of
#: the window's loop, or None.
_published = None


def _forget_published() -> None:
    global _published
    _published = None


def _published_state(case_path):
    """What the scope catalogue is made from, or None when it cannot be told.

    The database's content is held, not its id: an id can be handed on.
    """
    try:
        db = app.facadeClient.session().state.db
        current = Path(case_path, 'foammesh', 'geometry', 'prepared',
                       'current.json')
        stat = current.stat() if current.is_file() else None
        return (app.selectionService, db, db._content, int(db._revision),
                str(case_path), stat and (stat.st_mtime_ns, stat.st_size,
                                          stat.st_ino))
    except Exception:                                        # noqa: BLE001
        return None


def _same_state(one, other) -> bool:
    return (other is not None and all(a is b for a, b in
                                      zip(one[:3], other[:3]))
            and one[3:] == other[3:])


class _NumericFloorHeader(QHeaderView):
    """A horizontal header whose number columns hold a coordinate.

    DP-535. The floor is added where the header measures a section, so it
    follows the font the theme gives the header and leaves the height --
    padding and all -- to the style.
    """

    #: A sign and three digits each side of the point.
    SAMPLE = '-000.000'

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setSectionsClickable(True)
        self.setHighlightSections(True)
        self._numeric: frozenset = frozenset()
        self._measured: dict = {}
        self._bold = None

    def set_numeric_columns(self, columns) -> None:
        self._numeric = frozenset(columns)
        self._measured.clear()

    def numeric_floor(self) -> int:
        margin = self.style().pixelMetric(
            self.style().PixelMetric.PM_HeaderMargin, None, self)
        # SG44. The coordinate is drawn in the cells, so it is measured in
        # the table's face: the theme now gives the header its own smaller
        # caption face (Plan 44 MF2), which would have floored the column at
        # the width of a caption rather than of the number under it.
        return ((self.parentWidget() or self).fontMetrics()
                .horizontalAdvance(self.SAMPLE) + 4 * margin)

    def sectionSizeFromContents(self, logical_index):       # noqa: N802
        return self.measure(logical_index, self._wrap)

    def measure(self, logical_index, wrap: bool):
        """The size one heading asks for, on one line or on two.

        Plan 45 PINQ. Kept per heading, face and wrapping: a pin or an unpin
        re-fits the headings at a width they had a press before, and every
        fit asked the style for each heading up to five times over. A style
        or font change (a theme, the tight padding) drops what is kept.
        """
        key = (logical_index, bool(wrap), self._text(logical_index),
               self.font().key(), self.styleSheet(), self._maxLines,
               logical_index in self._numeric, self.isSortIndicatorShown(),
               self.sortIndicatorSection(), self.sortIndicatorOrder())
        held = self._measured.get(key)
        if held is None:
            held = self._measure(logical_index, wrap)
            self._measured[key] = held
        return QSize(held)

    def event(self, event):                                  # noqa: D102
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange,
                            QEvent.Type.Polish):
            self._measured.clear()
            self._bold = None
        return super().event(event)

    def _measure(self, logical_index, wrap: bool):
        size = super().sectionSizeFromContents(logical_index)
        lines = self.wrapped_lines(logical_index, wrap)
        if len(lines) > 1:
            metrics = self._bold_metrics()
            text = self._text(logical_index)
            # What the style adds around the text -- margins, a sort arrow --
            # is whatever the one-line size carries beyond the line itself.
            chrome = max(0, size.width() - metrics.horizontalAdvance(text))
            size.setWidth(chrome + 2 + max(
                metrics.horizontalAdvance(line) for line in lines))
            size.setHeight(size.height()
                           + (len(lines) - 1) * metrics.lineSpacing())
        if logical_index in self._numeric:
            size.setWidth(max(size.width(), self.numeric_floor()))
        return size

    # -- DP-559: a heading that does not fit on one line takes two ---------- #

    #: Whether a heading of several words may break onto a second line.
    #: The panel turns it on only when the one-line headings would not fit.
    _wrap = False
    #: CHL (DP-2664). How many lines a heading may take: two, until a table
    #: that still overflows its viewport (a word cut by the sideways scroll)
    #: lets a long heading take a line per word.
    _maxLines = 2

    def set_max_lines(self, lines: int) -> bool:
        """Allow up to ``lines`` lines per heading; True when that changed."""
        lines = max(2, int(lines))
        if lines == self._maxLines:
            return False
        self._maxLines = lines
        count = self.count()
        if count:
            self.headerDataChanged(self.orientation(), 0, count - 1)
        return True

    def max_lines(self) -> int:
        return self._maxLines

    def set_wrapping(self, wrap: bool) -> bool:
        """Let headings break onto two lines; True when that changed."""
        wrap = bool(wrap)
        if wrap == self._wrap:
            return False
        self._wrap = wrap
        count = self.count()
        if count:
            # Drops the cached height and re-measures every section.
            self.headerDataChanged(self.orientation(), 0, count - 1)
        return True

    def wrapping(self) -> bool:
        return self._wrap

    def _text(self, logical_index) -> str:
        model = self.model()
        if model is None:
            return ''
        value = model.headerData(logical_index, self.orientation(),
                                 Qt.ItemDataRole.DisplayRole)
        return '' if value is None else str(value)

    def _bold_metrics(self) -> QFontMetrics:
        # A selected row draws every heading bold, and the column is not
        # re-measured when the selection changes, so it is measured bold.
        key = self.font().key()
        if self._bold is None or self._bold[0] != key:
            font = QFont(self.font())
            font.setBold(True)
            self._bold = (key, QFontMetrics(font))
        return self._bold[1]

    def wrapped_lines(self, logical_index, wrap=None) -> list:
        """The lines one heading is drawn on: two at most, balanced."""
        wrap = self._wrap if wrap is None else wrap
        text = self._text(logical_index)
        words = text.split()
        if not wrap or len(words) < 2:
            return [text]
        metrics = self._bold_metrics()
        widths = [metrics.horizontalAdvance(word) for word in words]
        space = metrics.horizontalAdvance(' ')
        best = None
        # Every way to cut the words into at most ``_maxLines`` runs; the
        # narrowest widest-line wins (the first, on a tie, so two lines stay
        # the balanced pair they were).
        for cuts in self._cuts(len(words), min(self._maxLines, len(words))):
            lines, widest, start = [], 0, 0
            for end in (*cuts, len(words)):
                lines.append(' '.join(words[start:end]))
                widest = max(widest, sum(widths[start:end]) + space * (end - start - 1))
                start = end
            if best is None or widest < best[0] or (
                    widest == best[0] and len(lines) < len(best[1])):
                best = (widest, lines)
        return best[1]

    @staticmethod
    def _cuts(count: int, lines: int):
        """Cut positions for 2..``lines`` runs of ``count`` words, fewest runs first."""
        from itertools import combinations
        for runs in range(2, lines + 1):
            yield from combinations(range(1, count), runs - 1)

    def paintSection(self, painter, rect, logical_index):   # noqa: N802
        lines = self.wrapped_lines(logical_index)
        if len(lines) < 2:
            super().paintSection(painter, rect, logical_index)
            return
        option = QStyleOptionHeaderV2()
        self.initStyleOption(option)
        self.initStyleOptionForIndex(option, logical_index)
        option.rect = rect
        option.text = '\n'.join(lines)
        # Eliding measures the two lines as one and would cut them back to
        # the single line this is here to avoid.
        option.textElideMode = Qt.TextElideMode.ElideNone
        painter.save()
        self.style().drawControl(QStyle.ControlElement.CE_Header, option,
                                 painter, self)
        painter.restore()


def _as_metres(value):
    """The stored number behind a length cell, or None when it is no number.

    Text ("0.001") and the other number types a store hands back (numpy,
    Decimal) count, not only int and float.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value.strip() if isinstance(value, str) else value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float('inf') else None


class ChildControlPanel(QGroupBox):
    """Table of child items plus an editor form for the selected row."""

    childrenChanged = Signal()
    #: DP-7147. The rows were read again (``refresh``), whoever wrote them:
    #: a view drawn from ``rows()`` redraws on this, not only on a write here.
    rowsRead = Signal()
    #: Plan 37 UF3 DP-1035. A row was created, changed or removed and the
    #: facade took it: the hosting task's settings have changed.
    editCommitted = Signal()
    #: FIELD-04. The prepared boundary the selected row refines, as the stable
    #: reference the catalogue knows it by -- empty when the row names none.
    #: W-O2, Plan 33 section 6 check 9: this used to say that a page owning a
    #: viewport listens to it to paint the surface, and no page does. The
    #: painting happens three lines below the emit, where this panel hands the
    #: reference to `app.selectionService.select`, and the viewport follows the
    #: selection service. What the signal is for is the other half: a page
    #: stacking several of these panels connects it so the sibling tables let
    #: go of their own row, and one selection stays one selection. The one
    #: listener in the product is `GmshSizeFieldsPage._scopeSelected`, which
    #: does exactly that and does not read the payload.
    selectedSurfaceChanged = Signal(str)

    #: DP-6619/6620/6633/6634 (dialog review 2026-12-04). A panel that sets
    #: this gets the two-column row editor (`ChildEditorDialog` twoColumn).
    TWO_COLUMN_EDITOR = False
    #: DP-6619/6620. False: the chip under `Use selected in viewport` no
    #: longer repeats the name the box above it already shows; it still
    #: says when nothing usable is selected or several are.
    SCOPE_ECHO = True
    #: DP-6678. Fields offered as a list of plain values (a pair's form),
    #: not of things in the viewport: they get no `Use selected in viewport`.
    PLAIN_CHOICE_FIELDS = frozenset()

    def editor_field_widgets(self) -> dict:
        """``key -> widget`` the row editor draws in place of that editor's
        box (DP-6619 hook). The panel keeps the two in step."""
        return {}

    def __init__(self, facade_client, collection_id: str, title: str,
                 columns=(), parent=None, *, choices=None, annotations=None,
                 headings=None, unscoped_note=None, stretch=None,
                 inline=False, short_headings=None, choice_sources=None):
        super().__init__(title, parent)
        #: DP-7959. The name of the table: a page that writes it on a fold
        #: over the table takes it off the table itself.
        self._givenTitle = title
        #: Plan 41 GN18. An inline panel never blocks: its form opens inside
        #: the panel, a notice is a line under the table and a removal asks
        #: on a strip. The Gmsh route builds every panel this way.
        self._inline = bool(inline)
        self._inlineDialog = None
        self._inlineAccepted = None
        #: DP-7835. What an open form held when it opened.
        self._openValues = None
        self._client = facade_client
        self.collection_id = collection_id
        # R60/R152. Fields whose value is an opaque index the app can name --
        # the per-surface size's `Surface Id` -- get a picker built by the
        # owning page, keyed by relative id. Empty or absent means the plain
        # typed editor, so a case with no prepared geometry still has a
        # usable control.
        self._choices = {key: list(value)
                         for key, value in dict(choices or {}).items() if value}
        #: DP-7865. ``{key: options()}`` of the pickers over rows of another
        #: table. Asked on every reading and whenever a form opens: that
        #: table also changes without an edit made in it (a group the program
        #: made, an undo, a connected program).
        self._choiceSources = dict(choice_sources or {})
        self._choices.update({key: options for key, source in
                              self._choiceSources.items()
                              if (options := list(source()))})
        # C31-11. Widgets the owning page wants shown *under* a field in the
        # editor, keyed by relative id -- the layer pattern's match preview is
        # the first. A field whose value only means something in relation to
        # the rest of the case needs to say so where it is typed; a note
        # elsewhere on the page is read after the mistake, not before it.
        self._annotations = {key: widget
                             for key, widget in dict(annotations or {}).items()
                             if widget is not None}
        #: DP-1251. ``{key: detail(value) -> str}``, a cell's tooltip.
        self._cellDetails: dict = {}
        # FIELD-07/CURVE-05. What one field is called on this page, where the
        # registry title names the store rather than the thing. `Surface id`
        # is the import order of a surface and `Geometry scope` is any scope
        # at all; the page that mounts the panel knows it is asking for a
        # boundary and for a face group, and says so. DP-162 still holds: the
        # heading over the column and the label over the editor are the same
        # string, because both are read from here.
        self._headings = {key: str(value)
                          for key, value in dict(headings or {}).items()
                          if str(value).strip()}
        # Plan 44 GFIT (DP-2693). A narrow table may draw a column under a
        # shorter word; only the table heading is shortened, the editor label
        # keeps the full one, and the heading tooltip says the full word.
        self._shortHeadings = {key: str(value)
                               for key, value in dict(short_headings or {}).items()
                               if str(value).strip()}
        self._adapter = collection_adapter(collection_id)
        self._descriptors = {relative_id: field.descriptor
                             for relative_id, field in self._adapter.fields.items()}
        self._columns = tuple(columns) or tuple(self._descriptors)
        # DP-569 (0924 rerun follow-up). The column that takes the width the
        # others leave over. By default the last one, which on most tables is
        # a number: it grew wide where a name would have used the room, and
        # being a number it raised every column's floor to a coordinate's
        # width (DP-535). A page names the column that identifies a row
        # instead, so a long name is the thing that gets read in full.
        self._stretch = (self._columns.index(stretch)
                         if stretch in self._columns
                         else len(self._columns) - 1)
        self._editors: dict[str, FieldEditor] = {}
        self._rows: list[dict] = []
        self.setObjectName(collection_id.replace('.', '_') + 'Panel')
        # The editors below are built from the catalogue, so the catalogue is
        # brought up to date before they are, and again on every refresh.
        self._live = False
        self._scope_fingerprints: dict[str, tuple] = {}
        # DP-6678. What the table's cells last read of the catalogue, and
        # whether a catalogue change may redraw them now.
        self._tableScopeDrawn: tuple = ()
        self._catalogueRedraws = True
        self._synchronizePreparedCase()
        # CURVE-01/FIELD-02. Whatever changes the catalogue -- preparing the
        # geometry again, opening another case -- changes what this picker
        # may offer, and the panel is not always the thing that caused it.
        app.selectionService.state_changed.connect(self._onCatalogueChanged)

        layout = QVBoxLayout(self)
        # DP-518. The style's 8 px margins and 6 px spacing, on a panel that
        # three stage pages stack three deep, were padding the reader scrolls
        # past; the group box's own frame and title still separate panels.
        # The tight steps of the house scale, not hand-typed numbers.
        layout.setContentsMargins(MARGIN_TIGHT, MARGIN_TIGHT,
                                  MARGIN_TIGHT, MARGIN_TIGHT)
        layout.setSpacing(GAP_TIGHT)
        self.table = QTableWidget(0, len(self._columns), self)
        self.table.setHorizontalHeader(_NumericFloorHeader(self.table))
        self.table.setHorizontalHeaderLabels(
            [self._heading(name) for name in self._columns])
        display_unit.subscribe(self._on_display_unit)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        # DP-1193. Several rows may be selected and removed together; Edit
        # still opens on one (it is offered only while one is selected).
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.setAccessibleName(title)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        # R59/R151. Stretch divided the panel width by the column count, so an
        # eight-column table drew every heading as an unreadable stub -- Size
        # fields read `Vame able ld ty etry e ins out ress riorit` -- and with
        # no horizontal scrollbar the text was unrecoverable from the GUI.
        # Sizing to contents and scrolling instead means a column is never
        # narrower than its own heading.
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        # Plan 33 OF-07. `setStretchLastSection` grows the last column into
        # spare width but never shrinks it below `defaultSectionSize`, which
        # is 100 px, so a table whose columns already fill the viewport paid
        # 100 px for its last heading however short that heading is and
        # scrolled sideways by the difference. MEASURED on the snappy layer
        # table at a 560 px settings column, in the product font: columns
        # [83, 131, 84, 100, 100] against a 492 px viewport, 6 px of scroll.
        # Stretching the last section by resize mode instead lets it fall to
        # `minimumSectionSize`: the same table measures [83, 131, 84, 100, 94]
        # and no scroll, and at a 480 px column the last falls to 55. It still
        # grows the same way when there is room, so R59/R151 is untouched --
        # every other column is still sized to its own contents.
        if self._columns:
            header.setStretchLastSection(False)
            header.setSectionResizeMode(self._stretch,
                                        QHeaderView.ResizeMode.Stretch)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        for column, name in enumerate(self._columns):
            item = self.table.horizontalHeaderItem(column)
            if item is not None:
                item.setToolTip(self._heading(name, full=True))
        self._floor_numeric_columns()
        # DP-559. Re-fit the headings whenever the width they share changes.
        self.table.viewport().installEventFilter(self)
        # DP-6575. Not `_load_selected` itself: a row clicked, or a refresh
        # re-selecting, under an open editor must not load into its form.
        self.table.itemSelectionChanged.connect(self._selectionChanged)
        # DP-1193. Delete / Backspace on the table is the Remove button.
        self.table.installEventFilter(self)
        layout.addWidget(self.table)

        # The editors are built here, not in the dialog, so a headless caller
        # can set values and commit without a dialog ever existing -- and so
        # they keep their state across openings.
        self._form = QWidget(self)
        self._form.setVisible(False)
        # DP-6517. A page builds its annotations with no parent (DP-312) and
        # only the row editor's dialog adopted them: a page whose dialog was
        # never opened left them as hidden top-level windows when it went (38
        # widgets each time a Gmsh case was opened after a snappy one and
        # back). They wait in the hidden editor host, as they do after a
        # dialog gives them back, and are deleted with the panel.
        for widget in self._annotations.values():
            self._parkAnnotation(widget)
        for key, descriptor in self._descriptors.items():
            self._editors[key] = self._build_field_editor(key, descriptor)
            # FS-B. A new editor holds whatever its widget starts as, which
            # for a text field is empty -- and the schema's default is not
            # always the empty string. A background block's three grading
            # fields default to '1' and are not optional, so pressing Add on
            # an untouched form sent '' for all three and the facade answered
            # "entity value failed validation": a panel that refuses its own
            # first row until three boxes nobody mentioned are filled in.
            # The form starts at the defaults the schema states instead.
            editor = self._editors[key]
            if descriptor.default is not None:
                editor.set_value(descriptor.default)
        self._dialog = None
        if self._inline:
            # Plan 41 GN18. A scope field takes the entity selected in the
            # viewport, and a chip names what it holds.
            from .scope_pick import addScopePickers
            if self.SCOPE_ECHO:
                addScopePickers(self)
            else:
                _addQuietScopePickers(self)

        # Plan 33 FORM-03/LAYER-05. Two wrapped lines under an empty table
        # on every child collection in the product -- MEASURED, the sentence
        # was on screen nine times across the twenty-nine task pages, and it
        # said what an empty table already says. The table itself is the
        # empty state; the words a reader cannot see from the table are the
        # table's accessible description, set in `refresh`.
        self._emptyDescription = self.tr(
            'No items yet. Leaving this empty is recorded as a skip.')

        # DP-496 (audit MA-06). A row of a scoped collection names prepared
        # geometry, and the facade refuses one that names none -- so before
        # the geometry was prepared, Add opened a form whose scope pickers
        # were empty and whose OK could only be refused. Add now says what it
        # is waiting for instead of opening that form, and the button carries
        # the same sentence before it is pressed. A page opts in by passing
        # the sentence: panels whose scope comes from elsewhere keep Add.
        self._unscopedNote = str(unscoped_note) if unscoped_note else ''

        buttons = QHBoxLayout()
        buttons.setSpacing(GAP_TIGHT)
        self._add = QPushButton(self.tr('Add…'), self)
        self._edit = QPushButton(self.tr('Edit…'), self)
        self._remove = QPushButton(self.tr('Remove'), self)
        self._add.clicked.connect(self.open_add_dialog)
        self._edit.clicked.connect(self.open_edit_dialog)
        self._remove.clicked.connect(self.remove_selected)
        self.table.itemSelectionChanged.connect(self._syncRowButtons)
        for button in (self._add, self._edit, self._remove):
            buttons.addWidget(button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self._buildInlineParts(layout)
        self.table.doubleClicked.connect(self.open_edit_dialog)
        # DP-518. The scrollbar is reserved only while there is something to
        # scroll, so the height follows the columns as they are sized.
        self.table.horizontalScrollBar().rangeChanged.connect(
            lambda *_range: self._fit_table_height())

        self.refresh()
        self._live = True

    # -- the editor, which is a dialog rather than a column of rows --------- #

    def _build_field_editor(self, key, descriptor) -> FieldEditor:
        choices = (
            self._scope_choices(key) if self._is_scope_field(key)
            else self._choices.get(key))
        if self._is_scope_field(key):
            # What this editor was built from, so a later catalogue change
            # can be told from a mere selection change without rebuilding a
            # live widget to find out.
            self._scope_fingerprints[key] = tuple(
                tuple(option) for option in (choices or ()))
        editor = FieldEditor(descriptor, self._form, choices=choices)
        # DP-162. The heading over the column and the label over the editor
        # are the same name, so they are spelled in the same place.
        label = self._label_for(key, descriptor)
        if label != editor.label.text():
            editor.label.setText(self.tr(label))
        if self._is_scope_field(key):
            editor.editor.setAccessibleName(self.tr('Stable geometry scope'))
        return editor

    def _floor_numeric_columns(self) -> None:
        """Give every real-number column room for a coordinate.

        DP-535 (audit 0924, S5/S6). Sized to contents, a column headed `X`
        is as wide as `X` and whatever values it holds at the moment, so the
        region table drew X and Y as slivers beside a Z that took the rest
        of the row as the stretched last column -- and that last column
        falls to `minimumSectionSize` once the others fill the row, which
        cut a coordinate down to its sign. A number column now asks for the
        width of a coordinate, and when the stretched column is a number the
        header will not squeeze any column below that.
        """
        header = self.table.horizontalHeader()
        numeric = {column for column, name in enumerate(self._columns)
                   if getattr(self._descriptors.get(name), 'value_type', None)
                   == FieldType.NUMBER}
        header.set_numeric_columns(numeric)
        if self._columns and self._stretch in numeric:
            header.setMinimumSectionSize(
                max(header.minimumSectionSize(), header.numeric_floor()))

    def _heading(self, name: str, full: bool = False) -> str:
        """The text over one column of the table.

        UXB3 (#44): a length column says its unit, the project display unit.
        ``full`` ignores a short heading (the header tooltip's text).
        """
        short = None if full else getattr(self, '_shortHeadings', {}).get(name)
        text = self.tr(short or self._label_for(
            name, self._descriptors.get(name)))
        descriptor = self._descriptors.get(name)
        if descriptor is not None and _is_length(descriptor):
            return f'{text} ({display_unit.current()})'
        return text

    def _on_display_unit(self) -> None:
        """The display unit changed: new headers, same stored metres."""
        try:
            self.table.setHorizontalHeaderLabels(
                [self._heading(name) for name in self._columns])
            for column, name in enumerate(self._columns):
                item = self.table.horizontalHeaderItem(column)
                if item is not None:
                    item.setToolTip(self._heading(name, full=True))
            self.refresh()
        except RuntimeError:
            pass

    def _label_for(self, name: str, descriptor=None) -> str:
        """The one name a field is shown under on this panel."""
        return self._headings.get(name) or _field_label(name, descriptor)

    def editor(self, key):
        """The live editor for one relative id, so a page can watch it."""
        return self._editors.get(key)

    def editorHost(self):
        """The hidden widget the editors wait in between openings.

        DP-1251. A widget a page builds for the row editor is parented here
        until the editor lays it out, so it is never drawn on the panel.
        """
        return self._form

    def addAnnotation(self, key: str, widget) -> None:
        """Show *widget* under *key* in the row editor (C31-11), added late.

        DP-1251. A note that needs the panel's own editor -- a readout that
        follows the value typed -- can only be built after the panel has
        built its editors, which is after the constructor's `annotations`
        were read. The editor is laid out again on its next opening.
        """
        if widget is None:
            return
        self._annotations[key] = widget
        self._parkAnnotation(widget)
        self._discard_dialog()

    def _parkAnnotation(self, widget) -> None:
        """DP-6517. Give an unowned annotation the hidden editor host as its
        parent, so it is never a window of its own and goes with the panel."""
        try:
            if widget.parent() is None:
                widget.setParent(self._form)
                widget.hide()
        except RuntimeError:
            pass

    def setCellDetail(self, key: str, detail) -> None:
        """Give *key*'s table cells a tooltip, ``detail(value) -> str``.

        DP-1251. A level column showed `3` and nothing else; the cell that
        level makes is what the reader is choosing, so the cell says it when
        asked. Applied on the next refresh, which is done here.
        """
        self._cellDetails[key] = detail
        if self._live:
            self.refresh()

    def set_choices(self, key: str, options) -> None:
        """Re-offer one field as a picker over *options*.

        C31-11. A feature refinement band names the surface refinement group
        it grades, and that list is not fixed at construction: the user adds
        the surface refinement and then the band, in that order, in the same
        sitting. Typing the group name again by hand and getting it subtly
        wrong writes a band that is silently never read, so the field is a
        picker -- and a picker that cannot be re-offered is a picker that is
        empty exactly when it is first needed.

        The editor widget is rebuilt rather than repopulated because a plain
        text box and a combo are different widgets; the dialog is dropped so
        the next open lays out the new one.
        """
        if key not in self._descriptors:
            raise KeyError(key)
        options = [tuple(option) for option in (options or ())]
        if options:
            self._choices[key] = options
        else:
            self._choices.pop(key, None)
        self._rebuild_editor(key)

    def _rebuild_editor(self, key: str) -> None:
        """Replace one editor with a fresh one over the choices as they are.

        The widget is rebuilt rather than repopulated because a plain text box
        and a combo are different widgets, and the dialog is dropped so the
        next open lays out the new one. Whatever was typed is carried over.
        """
        old = self._editors.get(key)
        previous = old.value() if old is not None else None
        self._editors[key] = self._build_field_editor(
            key, self._descriptors[key])
        if previous not in (None, ''):
            self._editors[key].set_value(previous)
        if old is not None:
            old.setParent(None)
            old.deleteLater()
        self._discard_dialog()

    def _discard_dialog(self) -> None:
        """Drop the dialog so the next open lays the current editors out.

        DP-495 (audit MA-07). The dialog borrows the editors' widgets, so it
        gives them back before it goes; deleting it with them inside took the
        untouched editors down too, and the next Add died on a deleted text
        box.
        """
        dialog = self._dialog
        self._dialog = None
        if dialog is None:
            return
        self._closeInline()
        dialog.releaseEditors(self._form)
        dialog.setParent(None)
        dialog.deleteLater()

    def refreshChoices(self) -> None:
        """Re-read the scope catalogue and rebuild every scope picker from it.

        CURVE-01/CURVE-02/FIELD-02. The pickers were filled once, in the
        constructor, from a catalogue that was itself filled once. A panel
        built before the geometry was prepared offered nothing for the rest of
        the sitting, and a panel built before a second case was opened went on
        offering the first case as `Missing geometry`. This is called from
        `refresh` and from both dialog openings, so the list a user reads was
        read after the last thing that could have changed it.
        """
        self._synchronizePreparedCase()
        self._followCatalogue()
        self._followSources()

    def _followSources(self) -> None:
        """Offer again the pickers over another table whose rows changed.

        DP-7865. As `_followCatalogue`: not under an open dialog, and nothing
        is rebuilt while the rows are the ones already offered.
        """
        if self._dialog is not None and self._dialog.isVisible():
            return
        for key, source in self._choiceSources.items():
            options = [tuple(option) for option in source()]
            if options != [tuple(option)
                           for option in self._choices.get(key, ())]:
                self.set_choices(key, options)

    def _onCatalogueChanged(self, _state=None) -> None:
        """The catalogue moved; the pickers move with it."""
        if not self._live:
            return
        try:
            self._followCatalogue()
            self._updateScopeReadiness()
            # DP-6678. The table printed each row's scope as the catalogue
            # knew it when it was drawn. A table drawn before the catalogue
            # held the case's groups read "Needs scope" and a stable id for
            # every row, and kept reading it after the groups arrived.
            if (self._catalogueRedraws
                    and self._tableScopeState() != self._tableScopeDrawn):
                self.refresh()
        except RuntimeError:
            # The panel was destroyed and the catalogue outlived it.
            try:
                app.selectionService.state_changed.disconnect(
                    self._onCatalogueChanged)
            except (KeyError, LookupError, TypeError, ValueError):
                pass

    def _followCatalogue(self) -> None:
        """Rebuild the scope pickers whose options are no longer what they were.

        Guarded by what each editor was built from, because the catalogue also
        emits on a plain selection change -- and rebuilding the widget a user
        is typing in, sixty times a drag, is its own defect.
        """
        if self._dialog is not None and self._dialog.isVisible():
            # Not under an open dialog: the openings rebuild first, which is
            # the moment in the lifecycle this is for.
            return
        for key in tuple(self._descriptors):
            if not self._is_scope_field(key):
                continue
            fingerprint = tuple(
                tuple(option) for option in self._scope_choices(key))
            if fingerprint != self._scope_fingerprints.get(key):
                self._rebuild_editor(key)

    def _synchronizePreparedCase(self) -> None:
        """Republish the catalogue for the open case, if there is one.

        Advisory, and belt-and-braces beside the facade hooks: a panel is
        allowed to be built in a process where nothing has prepared anything.
        """
        project = getattr(app, 'project', None)
        if project is None:
            return
        # DP-8505. Every table of a page asks as the page is read, some twice:
        # one answer serves them all until the window is back in its loop.
        global _published
        state = _published_state(project.path)
        if state is not None and _same_state(state, _published):
            return
        try:
            app.selectionService.synchronize_prepared_case(
                project.path, app.facadeClient.checkout())
        except (AttributeError, FileNotFoundError, OSError, ValueError):
            return
        if state is not None:
            if _published is None:
                QTimer.singleShot(0, _forget_published)
            _published = state

    # -- Plan 41 GN18: the non-modal way ------------------------------------ #

    def isInline(self) -> bool:
        return self._inline

    def _buildInlineParts(self, layout) -> None:
        """The notice line, the removal strip and the form's own place."""
        self._notice = QLabel(self)
        self._notice.setObjectName('childPanelNotice')
        self._notice.setWordWrap(True)
        self._notice.setProperty('foammeshStatus', 'warning')
        self._notice.setVisible(False)
        layout.addWidget(self._notice)

        self._confirm = QWidget(self)
        self._confirm.setObjectName('childPanelConfirm')
        row = QHBoxLayout(self._confirm)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(GAP_TIGHT)
        self._confirmText = QLabel(self._confirm)
        self._confirmText.setWordWrap(True)
        self._confirmYes = QPushButton(self.tr('Remove'), self._confirm)
        self._confirmYes.setObjectName('childPanelConfirmYes')
        self._confirmNo = QPushButton(self.tr('Keep'), self._confirm)
        self._confirmNo.setObjectName('childPanelConfirmNo')
        row.addWidget(self._confirmText, 1)
        row.addWidget(self._confirmYes)
        row.addWidget(self._confirmNo)
        self._confirmNo.clicked.connect(self._dropConfirm)
        self._confirmKeys = []
        self._confirmYes.clicked.connect(self._confirmed)
        self._confirm.setVisible(False)
        layout.addWidget(self._confirm)

        self._editorHost = QWidget(self)
        self._editorHost.setObjectName('childPanelEditorHost')
        QVBoxLayout(self._editorHost).setContentsMargins(0, 0, 0, 0)
        self._editorHost.setVisible(False)
        layout.addWidget(self._editorHost)

    def notice(self) -> str:
        """The sentence an inline panel is showing, or ''."""
        return self._notice.text() if self._notice.isVisibleTo(self) else ''

    def _tell(self, title: str, text: str) -> None:
        """Say *text*: a line in the panel inline, a box otherwise."""
        self._lastTold = text
        if self._inline:
            self._notice.setText(f'{title}: {text}' if title else text)
            self._notice.setVisible(True)
            return
        messages.warning(self, title, text)

    def clearNotice(self) -> None:
        if self._inline:
            self._notice.setVisible(False)

    def isEditing(self) -> bool:
        return self._inlineDialog is not None

    def _run_inline(self, dialog, accepted) -> None:
        self._closeInline()
        self._inlineDialog = dialog
        self._inlineAccepted = accepted
        self._openValues = self._formValues()
        dialog.finished.connect(self._inlineFinished)
        dialog.showDocked(self._editorHost)
        self._editorHost.setVisible(True)
        # DP-8315. Opened over another form the host keeps its size, and its
        # layout left the new form at the width of its own hint: OK stood
        # outside the page.
        layout = self._editorHost.layout()
        layout.invalidate()
        layout.activate()
        QTimer.singleShot(0, self._showOpenForm)

    def _showOpenForm(self) -> None:
        """DP-9337. Bring the form just opened into the view of its page.

        It opens under the table, near the foot of a page that scrolls: only
        its first two rows were in sight, and nothing said there were more.
        """
        try:
            host = self._editorHost
            if self._inlineDialog is None or not host.isVisible():
                return
            area = self.parentWidget()
            while area is not None and not isinstance(area, QScrollArea):
                area = area.parentWidget()
            if area is None or area.widget() is None:
                return
            # The page grows by the form first, or it cannot scroll to it.
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            top = host.mapTo(area.widget(), QPoint(0, 0)).y()
            bar = area.verticalScrollBar()
            view = area.viewport().height()
            if bar.value() <= top and (
                    top + host.height() <= bar.value() + view):
                return
            bar.setValue(max(0, top - max(0, view - host.height()))
                         if host.height() < view else top)
        except RuntimeError:                  # the page went meanwhile
            pass

    def _inlineFinished(self, result) -> None:
        accepted, before = self._inlineAccepted, self._openValues
        target = self.editTarget()
        self._closeInline()
        if result == QDialog.DialogCode.Accepted and accepted is not None:
            self._finishEdit(target, accepted, before)
            if self._inlineDialog is not None:
                # Refused and open again: still not saved (DP-7835).
                self._openValues = before
        self._formClosed()

    def _closeInline(self) -> None:
        dialog, self._inlineDialog = self._inlineDialog, None
        self._inlineAccepted = self._openValues = None
        self._editTarget = None                           # DP-6575
        if dialog is not None:
            try:
                dialog.finished.disconnect(self._inlineFinished)
            except (RuntimeError, TypeError):
                pass
        self._editorHost.setVisible(False)

    # -- DP-7835: a form left open holds a row nobody saved ----------------- #

    def _formOpenNow(self):
        """The form open beside the page, or ``None``. A modal one is not:
        nothing else can be pressed while it is up."""
        return self._inlineDialog

    def _formValues(self) -> dict:
        values = {}
        for key, editor in self._editors.items():
            try:
                values[key] = editor.value()
            except Exception:  # noqa: BLE001 - an unreadable field is a value
                values[key] = None
        return values

    def hasUnsavedEdit(self) -> bool:
        """The open form holds something its OK has not written yet."""
        return (self._formOpenNow() is not None and self._shownForm is None
                and self._formValues() != (self._openValues or {}))

    def formPending(self) -> bool:
        """The open form holds a row the case does not. The one question
        `save_pending` and `_storeOpenRow` both ask, so they cannot differ."""
        return self.hasUnsavedEdit() or bool(self._waitingForms())

    def rowsPending(self) -> bool:
        """Whether `settle_writes` has a row to store or to wait for."""
        return self.formPending() or bool(self.__dict__.get('_pending_writes'))

    # -- DP-9454: a row a connected program sets, shown in the form --------- #

    #: The form while it only shows such a row, else None.
    _shownForm = None

    def showRowForm(self, key=None):
        """Open the form a person uses, on the row *key* (None: a new row),
        only to show what is entered in it; None when it cannot be shown.

        OK does nothing on it: the program's call stores the row. A form the
        person has open is left alone.
        """
        if (self._shownForm is not None or self._rowsLocked
                or self.isEditing() or self.editTarget() is not None
                or self._waitingForms() or not self.isEnabled()
                or not self._pageOnScreen() or self.awaitsPreparedScope()):
            return None
        self._selectedBefore = self.selected_key()
        if key is not None:
            keys = [str(one) for one in self._rowKeys()]
            if str(key) not in keys:
                return None
            self.table.selectRow(keys.index(str(key)))
        dialog = self.editor_dialog()
        self._shownForm = dialog
        dialog.setOnlyShown(True)
        dialog.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        dialog.finished.connect(self._shownFormClosed)
        try:
            if key is None:
                self.open_add_dialog()
            else:
                self.open_edit_dialog()
        except Exception:
            self.closeShownForm()
            raise
        if self._shownForm is None or not dialog.isVisible():
            self.closeShownForm()
            return None
        return dialog

    def followShownValues(self) -> None:
        """A value was entered with its signals blocked: bring up the fields
        that follow from it, and let the notes read the row."""
        dialog = self._shownForm
        if dialog is None:
            return
        self.refreshRowNotes()
        dialog.applyRelevance()
        dialog.refreshGuard()
        self.refreshScopeChips()
        dialog._fitVectorRows()

    def closeShownForm(self) -> None:
        """Close it as Cancel does: nothing of it is kept."""
        dialog = self._shownForm
        if dialog is None:
            return
        dialog.reject()
        self._shownFormClosed()

    def _shownFormClosed(self, *_result) -> None:
        dialog, self._shownForm = self._shownForm, None
        if dialog is None:
            return
        dialog.finished.disconnect(self._shownFormClosed)
        dialog.setOnlyShown(False)
        dialog.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        keys = self._rowKeys()
        if self._selectedBefore in keys:
            self.table.selectRow(keys.index(self._selectedBefore))
        else:
            self.table.clearSelection()

    def cancelEditor(self) -> None:
        """Close an open form as Cancel would, if one is open."""
        dialog = self._formOpenNow()
        if dialog is not None:
            dialog.reject()

    def dropForms(self) -> None:
        """Close the open form and forget the refused ones (DP-7978)."""
        self._waiting = ()
        self.cancelEditor()

    def forgetCase(self) -> None:
        """DP-8168. Nor is a form left open the next project's."""
        self.dropForms()

    def _storeOpenRow(self) -> str:
        """Press OK on a form that was typed into; '' or why it stays open.

        Proceed, Save and a run ask this. A point typed in the region form
        was neither saved nor mentioned: the run used the point before it.
        A form with nothing typed in it is no setting, and stays as it is.
        """
        if not self.formPending():
            return ''
        if not self.hasUnsavedEdit() and self._waitingForms():
            # DP-7978. A refused row waits, and the form over it holds none.
            told = self._waitingForms()[0][1]
            self.cancelEditor()
            self._openWaiting()
            return self._whyFormStays(self._formOpenNow(), told)
        dialog, opened = self._formOpenNow(), self._writesOpened
        self._lastTold = ''
        # Judged first: a form OK closes and then refuses loses its values.
        if self._editedRowGone():
            self._sayEditedRowGone()
        elif self._validated_child_values() is not None:
            dialog.accept()
            if self._writesOpened > opened and self._formOpenNow() is None:
                return ''
        return self._whyFormStays(dialog)

    def _whyFormStays(self, dialog, told='') -> str:
        reason = told or self._lastTold
        if not reason and dialog is not None:
            reason = (dialog.lockedNote() or dialog.refusal.text()
                      or dialog.liveProblem())
        return self.tr('The form open in {0} was not saved: {1}').format(
            self.tableName(),
            reason or self.tr('answer the question it asks first.'))

    def tableName(self) -> str:
        """What the page calls this table, wherever it writes it (DP-7959)."""
        return self.title() or self._givenTitle or self.accessibleName()

    def revealForm(self) -> None:
        """DP-7959. Scroll the page to the open form, when it is off it."""
        form = self._formOpenNow()
        if form is None or form.isWindow() or not form.isVisible():
            return
        area = form.parent()
        while area is not None:
            inside = area.widget() if isinstance(area, QScrollArea) else None
            if inside is not None:
                top = form.mapTo(inside, QPoint(0, 0)).y()
                bar, room = area.verticalScrollBar(), area.viewport().height()
                if not (bar.value() <= top and top + min(form.height(), room)
                        <= bar.value() + room):
                    bar.setValue(max(0, top - GAP_TIGHT))
            area = area.parent()

    def _askRemoval(self, keys, question: str) -> None:
        self._confirmKeys = list(keys)
        self._confirmCase = self._openCase()
        self._confirmText.setText(question)
        self._confirm.setVisible(True)

    def _dropConfirm(self) -> None:
        self._confirmKeys = []
        self._confirm.setVisible(False)

    def _confirmed(self) -> None:
        self._checkConfirm()
        keys, self._confirmKeys = self._confirmKeys, []
        self._confirm.setVisible(False)
        self._removeKeys(keys)

    #: The rows the removal strip asks about, and the case they are in.
    _confirmKeys = ()
    _confirmCase = ''

    @staticmethod
    def _openCase() -> str:
        return str(getattr(getattr(app, 'project', None), 'path', '') or '')

    def _checkConfirm(self) -> None:
        """DP-7793. The question goes when it no longer fits: another case is
        open, or other rows are selected. Left on the page, its Remove took
        the row of that number out of the next case."""
        if self._confirmKeys and (
                self._confirmCase != self._openCase()
                or self.selected_keys() != list(self._confirmKeys)):
            self._dropConfirm()

    def editor_dialog(self):
        """The shared editor, built on first use.

        One instance per panel: the editors are the panel's, and moving them
        between dialogs on every open would reparent live widgets for nothing.
        """
        if self._dialog is None:
            from .child_editor_dialog import (
                ChildEditorDialog, greying_rules, relevance_rules)

            self._dialog = ChildEditorDialog(
                # DP-9082: a panel under a fold header has no title of its
                # own, and its window had none either.
                self.title() or self.accessibleName(), self._editors, self,
                relevance=relevance_rules(self.collection_id),
                annotations=self._annotations,
                hidden=self.unread_rows,
                greyed=greying_rules(self.collection_id),
                twoColumn=self.TWO_COLUMN_EDITOR,
                fieldWidgets=self.editor_field_widgets())
            self._dialog.missingGuard = self.missingName
            self._dialog.rowGuard = self.rowEditClash         # DP-7776
            for widget in self._annotations.values():
                changed = getattr(widget, 'unreadChanged', None)
                if changed is not None:
                    changed.connect(self._dialog.applyRelevance)
            if self._rowsLocked:
                self._dialog.setLockedNote(self._lockNote)
        return self._dialog

    def missingName(self) -> str:
        """Why OK would be refused for want of a name, or ``''`` (DP-7027).

        OK closed the form, the store answered "entity value failed
        validation", and every number typed was gone.
        """
        values = None
        # DP-7717: a band names its group, not itself.
        for key in ('name', 'group_name'):
            if key not in self._editors or not getattr(
                    self._descriptors.get(key), 'required', True):
                continue
            values = self.child_values() if values is None else values
            if key in values and not str(values[key] or '').strip():
                return (self.tr('Choose a group.') if key in self._choices
                        else self.tr('Type a name.'))
        return ''

    def unread_rows(self) -> frozenset:
        """Plan 43 LY13 D1. Field keys the row being edited does not read.

        Beyond the choice rules of the editor, a row may depend on something
        outside its own fields -- a surface refinement group on what its
        bound surfaces are. An annotation that knows says so by offering
        ``unreadKeys()``; its keys are hidden, never cleared.
        """
        out: set = set()
        for widget in self._annotations.values():
            reader = getattr(widget, 'unreadKeys', None)
            if callable(reader):
                out |= set(reader())
        # DP-7111. A greyed box that nothing reads is not drawn: the inert
        # Priority of a size field, a per-surface size and a volume control
        # (DP-609) sat greyed on every row and did nothing (lane Z1-5). It
        # stays in the schema and the local API; the form leaves it out.
        out |= set(INERT_EDITOR_FIELDS.get(
            getattr(self, 'collection_id', None), ()))
        out |= KEPT_MARKS.get(getattr(self, 'collection_id', None), set())
        return frozenset(out)

    def open_add_dialog(self) -> None:
        """Edit a fresh item, then create it.

        Reset to schema defaults first: opening on whatever the last selected
        row happened to hold means a user who presses Add and then OK has
        silently duplicated a row they were only looking at.
        """
        self.clearNotice()
        self.refreshChoices()
        if self.awaitsPreparedScope():
            if self._inline:
                self._tell(self.tr('Geometry not prepared yet'),
                           self._unscopedNote)
            else:
                messages.information(
                    self, self.tr('Geometry not prepared yet'),
                    self._unscopedNote)
            return
        for key, editor in self._editors.items():
            # DP-595: a panel may start a new row from something other than
            # the schema default (see ``fresh_value``).
            editor.set_value(self.fresh_value(key, editor.descriptor))
        self._openedRow = None                            # DP-7776
        dialog = self.editor_dialog()
        self.refreshRowNotes()
        # `set_value` blocks signals, so the rows do not re-evaluate on their
        # own. The dialog is reused, and one opened on a rotational pair would
        # otherwise still be showing rotation rows over a coincident one.
        dialog.applyRelevance()
        dialog.refreshGuard()                             # DP-6620
        self.refreshScopeChips()
        self._openingTarget = ('add', None)               # DP-6575
        self._run_editor(dialog, self.add_child)

    def refreshRowNotes(self) -> None:
        """Let each note read the row the editors now hold (DP-6676).

        `set_value` blocks signals and the editor is reused, so a note that
        speaks for one row (the ``*`` of a filled value) kept what it said
        for the row opened before: a filled level opened after an unfilled
        one showed no mark. A note that follows the row offers ``followRow``;
        it is called before the rows are judged, so a note that has nothing
        to say gives its row's height back.
        """
        for widget in self._annotations.values():
            follow = getattr(widget, 'followRow', None)
            if callable(follow):
                follow()

    def refreshScopeChips(self) -> None:
        """Say what each scope field now holds (DP-6125).

        `set_value` blocks signals, so a chip under a picker kept naming the
        value the field held before the row was reset: a new pair read
        `bottom` under a target that said `A_channel_box_2`.
        """
        for widget in self._annotations.values():
            show = getattr(widget, 'showChip', None)
            if callable(show):
                show()

    def fresh_value(self, key: str, descriptor):
        """The value a new row's *key* starts from (DP-595 hook)."""
        return descriptor.default

    def open_edit_dialog(self, *_args) -> None:
        key = self.selected_key()
        if key is None:
            return
        self.clearNotice()
        self.refreshChoices()
        self._load_selected()
        self._showBeingStored(key)
        dialog = self.editor_dialog()
        self.refreshRowNotes()                            # DP-6676
        dialog.applyRelevance()
        dialog.refreshGuard()                             # DP-6620
        self.refreshScopeChips()
        self._openingTarget = ('edit', key)               # DP-6575
        self._rememberOpened()                            # DP-7776
        self._run_editor(dialog, self.apply_selected)

    # -- DP-7776: a row changed elsewhere while its form is open -------------- #

    #: ``(key, the stored row, the values the form then held)``.
    _openedRow = None
    #: DP-7981. What this table was writing to that row as its form opened.
    _openedWhileStoring: dict = {}

    def _showBeingStored(self, key) -> None:
        """DP-7981. A row opened again before its last OK is stored shows
        what that OK writes; the stored row does not have it yet."""
        self._openedWhileStoring = {}
        for write in tuple(self.__dict__.get('_pending_writes') or ()):
            form = write.get('form')
            if form is not None and form['target'] == ('edit', key):
                self._restoreForm(form)
                self._openedWhileStoring.update(form['values'])

    def _rememberOpened(self) -> None:
        index = self._selected_index()
        self._openedRow = None if index < 0 else (
            self.selected_key(), dict(self._rows[index]), self.child_values())

    def rowEditClash(self) -> str:
        """What OK would undo of the row as it is stored now, or ``''``.

        DP-7776. OK writes every setting of the row, so a setting a connected
        program or another page had changed since the form opened went back to
        what it was. A setting not touched here takes the stored value; one
        changed in both places is said once, and the next OK stores this
        form's.
        """
        said = []
        for widget in self._annotations.values():
            taken = getattr(widget, 'takenElsewhere', None)
            if callable(taken):
                said += [self.tr('%1 was given to another group elsewhere.'
                                 ).replace('%1', name) for name in taken()]
        said += self._settingClashes()
        if not said:
            return ''
        return ' '.join(said) + ' ' + self.tr(
            'Press OK again to store what this form shows, or Cancel to keep '
            'what the project holds.')

    def _settingClashes(self) -> list:
        if self._openedRow is None:
            return []
        key, before, opened = self._openedRow
        try:
            stored = next((row for row in self._read_rows()
                           if str(row.get('__key__')) == str(key)), None)
        except Exception:                                    # noqa: BLE001
            stored = None
        if stored is None:
            return []                       # removed: `_sayEditedRowGone`
        changed = {
            name for name, editor in self._editors.items()
            if not _same_value(
                stored.get(name, editor.descriptor.default),
                before.get(name, editor.descriptor.default))
            and not (name in self._openedWhileStoring and _same_value(
                stored.get(name), self._openedWhileStoring[name]))}
        if not changed:
            return []
        from .child_editor_dialog import relevance_rules

        shown = self.child_values()
        edited = {name for name, value in shown.items()
                  if not _same_value(value, opened.get(name))}
        both = {name for name in changed & edited
                if not _same_value(stored.get(name), shown[name])}
        # A row that became another kind reads other settings: what was typed
        # here may not be one of them.
        kinds = {name for name, _branches in
                 relevance_rules(self.collection_id)}
        if edited and changed & kinds:
            both |= changed
        for name in changed - edited - both:
            self._editors[name].set_value(stored.get(
                name, self._editors[name].descriptor.default))
        if changed - edited - both:
            self.refreshRowNotes()
            self.editor_dialog().applyRelevance()
        now = self.child_values()
        self._openedRow = (key, stored, {
            name: value if name in edited else now.get(name, value)
            for name, value in opened.items()})
        said = []
        unseen = KEPT_MARKS.get(self.collection_id, ())
        for name in self._editors:
            if name not in both or name in unseen:
                continue
            there, here = self._valueWords(name, stored.get(name)), \
                self._valueWords(name, shown[name])
            unset = self.tr('no value')
            said.append(self.tr(
                '%1 was changed elsewhere (%2 there, %3 here).').replace(
                    '%1', _field_label(name, self._descriptors.get(name))
                ).replace('%2', there or unset).replace('%3', here or unset))
        return said

    def _valueWords(self, name: str, value) -> str:
        """*value* as the table shows it, a length with its unit."""
        if isinstance(value, bool):
            return self.tr('on') if value else self.tr('off')
        text, _tip = self._cell_text(name, value)
        descriptor = self._descriptors.get(name)
        if (text and descriptor is not None and _is_length(descriptor)
                and _as_metres(value) is not None):
            return display_unit.typed_length(_as_metres(value))
        return text

    # -- DP-6575: the open editor keeps its row ------------------------------ #

    def editTarget(self):
        """What the open editor writes: ``('add', None)``, ``('edit', key)``,
        or ``None`` with no editor of this panel's own open.

        DP-6575. A refresh (any applied transaction re-reads the page) and a
        click on another row used to load that row's stored values into the
        open form, so OK created a duplicate of the stored row, or wrote the
        typed edit over the row clicked, or the typed edit reverted.
        """
        return getattr(self, '_editTarget', None)

    def _selectionChanged(self) -> None:
        """A row selected: load it, unless an editor is open (DP-6575)."""
        self._checkConfirm()
        if self.editTarget() is not None:
            return
        self._load_selected()

    def _finishEdit(self, target, accepted, before=None) -> None:
        """Run *accepted* (OK) for the row the editor was opened on.

        *before*: the values the form opened on, for a form that is opened
        again when the row is refused (DP-7943).
        """
        # DP-8013. The next form fills the list of surfaces anew, so a group
        # that comes back from behind it came without the ones ticked in it.
        membership = getattr(self, 'membership', None)
        form = {'target': target, 'accepted': accepted, 'before': before,
                'values': self._formValues(), 'row': self._openedRow,
                'case': self._openCase(),
                'ticked': (None if membership is None
                           else membership.checked())}
        opened, self._lastTold = self._writesOpened, ''
        self._finishingTarget, self._finishingForm = target, form
        try:
            accepted()
        finally:
            self._finishingTarget = self._finishingForm = None
        if self._lastTold and self._writesOpened == opened:
            self._openAgain(form, self._lastTold)

    # -- DP-7943: a refused row goes back into its form ---------------------- #

    #: What opens the form being finished again, and the one a write is from.
    _finishingForm = _writingForm = None
    _openingTarget = _finishingTarget = None
    #: How many refused rows went back into their form.
    _openedAgain = 0

    def _runForm(self, form, operation: str, parameters: dict) -> None:
        """`_run` for the row of *form* (None: written without one)."""
        self._writingForm = form
        try:
            self._run(operation, parameters)
        finally:
            self._writingForm = None

    def _mayOpenAgain(self) -> bool:
        return not self.isEditing() and self.editTarget() is None

    # -- DP-7978: a refused row that cannot open now waits for the table ----- #

    #: ``(form, reason)`` of the rows refused while another form was open.
    _waiting = ()

    def _waitingForms(self) -> list:
        """The refused rows of this case that wait for their form."""
        case = self._openCase() if self._waiting else ''
        self._waiting = tuple(one for one in self._waiting
                              if one[0]['case'] == case)
        return list(self._waiting)

    def _openWaiting(self) -> None:
        """Open the first of them, once nothing else is open here."""
        try:
            waiting = self._waitingForms()
            if not waiting or not self._mayOpenAgain():
                return
        except RuntimeError:                    # the panel has gone
            return
        self._waiting = tuple(waiting[1:])
        self._openAgain(*waiting[0])

    def _formClosed(self) -> None:
        """A form closed, on OK or on Cancel: the page is told."""
        self._openWaiting()
        host = self.parent()
        while host is not None:
            tell = getattr(host, 'child_form_closed', None)
            if callable(tell):
                tell(self)
                return
            host = host.parent()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if (event.type() == QEvent.Type.EnabledChange and self._waiting
                and self.isEnabled()):
            QTimer.singleShot(0, self, weak_slot(self._openWaiting))

    # -- DP-7949: what a form holds, kept for a crash ------------------------ #

    def typedForms(self) -> list:
        """Every form of this table that holds what the case does not: the
        open one, those on their way to the case and those that wait."""
        held = []
        target = self.editTarget() or (
            self._openedOn if self._formOpenNow() is not None else None)
        if self._shownForm is None and target is not None and getattr(self, '_adjusting', None) is None:
            membership = getattr(self, 'membership', None)
            ticked = membership.checked() if membership is not None else None
            if membership is not None and ticked == membership._initial:
                ticked = None
            values = self._formValues()
            if ticked is not None or values != self._openValues:
                held.append({'target': target, 'before': self._openValues,
                             'values': values, 'row': self._openedRow,
                             'ticked': ticked})
        case = self._openCase()
        return held + [
            write['form'] for write in self.__dict__.get('_pending_writes')
            or () if write.get('form') and write['form']['case'] == case
        ] + [form for form, _reason in self._waitingForms()]

    def putTypedForm(self, form: dict, reason: str) -> None:
        """*form*, as `typedForms` answered it, opens again as soon as this
        table is on screen and no other form of it is open."""
        kind = form['target'][0]
        self._waiting = (*self._waitingForms(), ({
            **form, 'case': self._openCase(),
            'accepted': (self.add_child if kind == 'add'
                         else self.apply_selected)}, reason))
        # DP-8235. The form stood behind a closed fold, and nothing said so.
        open_folds_round(self)
        if self._pageOnScreen():
            self._openWaiting()
        else:
            self._pageWidget().installEventFilter(self)

    def _pageWidget(self):
        """What this table is on. Some tables are never drawn themselves:
        the page lists their rows (the refinement groups)."""
        return self.parentWidget() or self

    def _pageOnScreen(self) -> bool:
        return self._pageWidget().isVisible()

    def _openWaitingOnScreen(self) -> None:
        if self._pageOnScreen():
            self._pageWidget().removeEventFilter(self)
            self._openWaiting()

    def _openAgain(self, form, reason: str) -> bool:
        """Open *form* with what was typed in it and why it was refused.

        OK closes the form and the row is written after that, so a row the
        case refused took everything typed with it. False, with nothing
        done, for a write that came from no form or in another case. With
        another form open by now it waits for that one to close (DP-7978).
        """
        if form is None or form['case'] != self._openCase():
            return False
        if not self._mayOpenAgain():
            self._waiting = (*self._waitingForms(), (form, reason))
            return False
        self._restoreForm(form)
        dialog = self.editor_dialog()
        self.refreshRowNotes()
        dialog.applyRelevance()
        dialog.refreshGuard()
        self.refreshScopeChips()
        self._openedRow = form['row']
        self._openingTarget = form['target']
        self._openedAgain += 1
        self._lastTold = reason
        dialog.sayRefusal(reason)
        self._run_editor(dialog, form['accepted'])
        if form['before'] is not None and (
                self._formOpenNow() is not None
                or self.editTarget() is not None):
            self._openValues = form['before']           # still not saved
        return True

    def _restoreForm(self, form) -> None:
        for key, value in form['values'].items():
            editor = self._editors.get(key)
            if editor is not None and editor.value() != value:
                editor.set_value(value)
        ticked = form.get('ticked')
        if ticked is not None:
            self.membership.load(form['target'][1])
            self.membership.setChecked(ticked)

    def _groupStored(self, write, group, ticked) -> None:
        """The group of *write* is stored and its surfaces were refused: the
        form opened again edits that group, so OK adds no second one."""
        form = write.get('form')
        if form is not None:
            key = next((key for key in self._rowKeys()
                        if str(key) == str(group)), group)
            form.update(target=('edit', key), accepted=self.apply_selected,
                        row=None, ticked=ticked)

    def _editedKey(self):
        """The row an Edit's OK writes: the one the editor opened on (not the
        row selected now), else the selection (a headless commit)."""
        target = getattr(self, '_finishingTarget', None) or self.editTarget()
        if target is not None and target[0] == 'edit':
            return target[1]
        return self.selected_key()

    def _rowKeys(self) -> list:
        return [row.get('__key__', index)
                for index, row in enumerate(self._rows)]

    def _editedRowGone(self) -> bool:
        target = getattr(self, '_finishingTarget', None) or self.editTarget()
        return (target is not None and target[0] == 'edit'
                and target[1] not in self._rowKeys())

    def _sayEditedRowGone(self) -> None:
        self._tell(self.tr('Row removed'), self.tr(
            'The row this form edits was removed elsewhere; OK does not '
            'write it. Cancel, or Add it again.'))

    def _run_editor(self, dialog, accepted) -> None:
        """Show the editor, and call *accepted* if it closes on OK.

        Plan 36 RP2. Every panel edits its row in a modal dialog, and that
        stays the rule: the collections these tables hold are edited as forms
        and nothing else on screen means anything while one is open. A panel
        whose row is placed *in the viewport* -- a region's seed -- cannot use
        a modal dialog, because Qt refuses the viewport every mouse event
        while `exec()` runs. Such a panel overrides this to show the same
        dialog without blocking and to call *accepted* when OK is pressed.
        """
        # DP-6575. What this editor writes, fixed while it is open: an Add, or
        # the row it was opened on. A form reopened from its own OK (a refused
        # value, Plan 41 GN18) keeps the row it was finishing.
        target = (getattr(self, '_openingTarget', None)
                  or getattr(self, '_finishingTarget', None)
                  or ('edit', self.selected_key()))
        self._openingTarget = None
        if self._inline:
            self._run_inline(dialog, accepted)
            self._editTarget = target
            return
        self._editTarget = target
        self._openValues = self._formValues()             # DP-7949

        def finished(result) -> None:
            before = self._openValues
            if self._editTarget is target:
                self._editTarget = self._openValues = None
            if result == QDialog.DialogCode.Accepted:
                self._finishEdit(target, accepted, before)
            self._formClosed()

        # Plan 50 IP19 (DP-6360). Still modal, but opened without a nested
        # event loop: *accepted* runs when the dialog closes on OK.
        openDialog(dialog, finished)

    # -- data -------------------------------------------------------------- #

    def rows(self) -> list[dict]:
        return list(self._rows)

    def _tableScopeState(self) -> tuple:
        """DP-6678. What the drawn cells read of the catalogue: for each
        row's scope, whether the catalogue knows it, by what name and in
        what state. A plain selection change leaves it as it was."""
        fields = self._scope_fields()
        state = []
        for row in self._rows:
            for key in fields:
                scope = str(row.get(key) or '').strip()
                entity = (app.selectionService.entity(scope) if scope
                          else None)
                state.append((scope, None if entity is None else (
                    str(getattr(entity, 'label', '') or ''),
                    getattr(entity, 'status', None))))
        if self._unscopedNote:
            # Whether there is prepared geometry at all: `_awaitsItsSides`.
            state.append(('prepared', any(
                choice[3] for choice in self._scope_choices())))
        return tuple(state)

    def _awaitsItsSides(self, row) -> bool:
        """DP-6678. True for a row whose scopes are all set, in a case
        whose geometry is not prepared yet.

        MEASURED in the window on the snappyHexMesh route: a periodic pair
        read from a .foamcad file names its two sides, and the catalogue
        holds no prepared surface until the geometry is prepared. The
        Geometry page's table read "Needs scope: sector" in red, for a row
        that had nothing left to choose. Such a row is drawn by its name;
        once prepared surfaces are there, it is judged against them.
        """
        if not self._unscopedNote:
            return False
        fields = [key for key in self._scope_fields()
                  if self._applies(key, row)]
        if not fields or any(not str(row.get(key) or '').strip()
                             for key in fields):
            return False
        # DP-9354. After Unlock the prepared surfaces are still listed, as
        # missing: none of them is one to judge the row against.
        return not any(choice[3] for choice in self._scope_choices(fields[0]))

    def refresh(self) -> None:
        if self._live:
            # DP-6678. The catalogue may answer from inside this call; the
            # rows are drawn once, just below.
            self._catalogueRedraws = False
            try:
                self.refreshChoices()
            finally:
                self._catalogueRedraws = True
        # DP-1029. The selection is a group, not a position: the rows are
        # rebuilt by position below, so the key selected before is re-selected
        # after, wherever it has moved to.
        selected = self.selected_key()
        try:
            self._rows = self._read_rows()
        except NoOpenCaseError:
            # DP-6520. An answer that lands after File > Close (a page's
            # default-group patch, a late status read) asks for a refresh
            # with no case left to read: the panel keeps what it drew and the
            # next case's open rebuilds it.
            return
        # DP-6678. What the cells drawn below read of the catalogue, noted
        # before them: re-selecting a row further down makes the catalogue
        # speak, and that must find the table already up to date.
        self._tableScopeDrawn = self._tableScopeState()
        # DP-7793. Asked again once the rows are drawn and selected.
        asked, self._confirmKeys = self._confirmKeys, []
        with filling(self.table):
            self.table.setRowCount(len(self._rows))
            for index, row in enumerate(self._rows):
                waiting = self._awaitsItsSides(row)
                scope_problem = '' if waiting else self._scope_problem(row)
                for column, key in enumerate(self._columns):
                    display, detail = self._row_cell_text(key, row)
                    if column == 0 and scope_problem:
                        display = self.tr('Needs scope: %s') % display
                    item = QTableWidgetItem(display)
                    if self.NAMES_ARE_READ and column == self._stretch:
                        item.setToolTip(display)
                    if detail:
                        item.setToolTip(detail)
                    elif waiting and column == 0:
                        item.setToolTip(self.tr(
                            'Its sides are set. They are checked when the '
                            'geometry is prepared.'))
                    if scope_problem:
                        item.setForeground(QColor('#ff5f56'))
                        item.setToolTip(scope_problem)
                        item.setStatusTip(scope_problem)
                    if column == 0:
                        # DP-1029. The row's key rides on its own item, so what
                        # Remove and Edit act on is read off the row selected.
                        item.setData(Qt.ItemDataRole.UserRole,
                                     row.get('__key__', index))
                    self.table.setItem(index, column, item)
        empty = not self._rows
        self.table.setAccessibleDescription(
            self._emptyDescription if empty else '')
        self._syncRowButtons()
        self._updateScopeReadiness()
        self._fit_headings()
        self._fit_table_height()
        keys = [row.get('__key__', index)
                for index, row in enumerate(self._rows)]
        if selected is not None and selected in keys:
            self.table.clearSelection()
            self.table.selectRow(keys.index(selected))
        elif self._rows and not self.table.selectedItems():
            self.table.selectRow(0)
        self._syncRowButtons()
        self._confirmKeys = asked
        self._checkConfirm()
        # DP-6575. The re-selection above does not reach an open form
        # (`_selectionChanged`); a row it edits that is gone is said.
        if self._inline and self._editedRowGone():
            self._sayEditedRowGone()
        self.rowsRead.emit()

    def _scope_fields(self) -> tuple:
        return tuple(key for key in self._descriptors
                     if self._is_scope_field(key))

    def awaitsPreparedScope(self) -> bool:
        """True while this panel's rows need a scope and none can be chosen.

        DP-496. Only a panel built with an `unscoped_note` waits, and only on
        the scope fields its page does not offer as a picker of its own.
        """
        if not self._unscopedNote:
            return False
        fields = tuple(key for key in self._scope_fields()
                       if key not in self._choices)
        if not fields:
            return False
        return not any(
            enabled for key in fields
            for _label, _value, _status, enabled in self._scope_choices(key))

    def _updateScopeReadiness(self) -> None:
        if not self._unscopedNote:
            return
        waiting = self.awaitsPreparedScope()
        self._add.setToolTip(self._unscopedNote if waiting else '')
        self._add.setAccessibleDescription(
            self._unscopedNote if waiting else '')

    #: Past this the table scrolls. This panel sits under the thing it
    #: annotates -- the geometry tree -- and a table that keeps growing takes
    #: that space from the tree, which is what the user is actually looking at.
    MAX_VISIBLE_ROWS = 6
    #: The table's floor, in rows: it is what carries the empty state.
    MIN_VISIBLE_ROWS = 2

    def eventFilter(self, watched, event):                   # noqa: N802
        if (event.type() == QEvent.Type.Show and self._waiting
                and watched is self._pageWidget()):           # DP-7949
            QTimer.singleShot(0, self, weak_slot(self._openWaitingOnScreen))
        if (event.type() == QEvent.Type.Resize
                and watched is self.table.viewport()
                and self._headings_fitted != self._heading_inputs()):
            # Plan 45 PINQ: a height-only resize (a pin or an unpin) leaves
            # the headings as they were fitted.
            self._fit_headings()
        # DP-1193. Delete / Backspace on a selected row did nothing: the
        # only way to drop a row was the Remove button. The key now takes
        # the same path, confirmation and lock check included.
        if (event.type() == QEvent.Type.KeyPress
                and watched is self.table
                and event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
                and event.modifiers() in (Qt.KeyboardModifier.NoModifier,
                                          Qt.KeyboardModifier.KeypadModifier)):
            if self.selected_keys():
                self.remove_selected()
                return True
        return super().eventFilter(watched, event)

    # -- DP-1190: a step that locks under an open editor --------------------- #

    _rowsLocked = False
    _lockNote = ''

    def _syncRowButtons(self) -> None:
        """Add / Edit / Remove as the rows, the selection and the lock allow."""
        locked = self._rowsLocked
        selected = len(self.selected_keys())
        self._add.setEnabled(not locked)
        # DP-8988. With no row selected both did nothing, unsaid.
        offer_with_row(self._edit, bool(selected))
        offer_with_row(self._remove, bool(selected))
        if selected > 1:
            self._edit.setEnabled(False)
            self._edit.setToolTip(self.tr('Choose one row to edit'))
        if locked:                  # the lock gives its own reason
            for button in (self._edit, self._remove):
                button.setEnabled(False)
                button.setToolTip('')

    def setRowsLocked(self, locked: bool, note: str = '') -> None:
        """Refuse row edits while the step that owns this table is locked.

        DP-1190. A run that finishes while the row editor is open locks the
        step under it; OK then sent an edit (and the binding writes after it)
        that the facade refused, and the binding refusals were never read.
        The editor now says the step is locked and offers only Cancel, and
        Add / Edit / Remove (and the Delete key) say why they do nothing.
        """
        from .lock_refusal import locked_sentence

        self._rowsLocked = bool(locked)
        self._lockNote = (str(note) or locked_sentence()) if locked else ''
        self._syncRowButtons()
        dialog = self._dialog
        if dialog is not None and hasattr(dialog, 'setLockedNote'):
            dialog.setLockedNote(self._lockNote)

    def rowsLocked(self) -> bool:
        return self._rowsLocked

    def _refuseWhileLocked(self) -> bool:
        """True (after saying so) when the step is locked."""
        if not self._rowsLocked:
            return False
        self._tell(self.tr('Step locked'), self._lockNote)
        return True

    def _column_need(self, column: int, wrap: bool) -> int:
        """The width one column asks for: its heading or its widest cell."""
        header = self.table.horizontalHeader()
        return max(header.measure(column, wrap).width(),
                   self.table.sizeHintForColumn(column),
                   header.minimumSectionSize())

    def headings_fit(self) -> bool:
        """Whether every column has the width its heading and cells ask."""
        header = self.table.horizontalHeader()
        wrap = header.wrapping()
        return all(header.sectionSize(column) >= self._column_need(column, wrap)
                   for column in range(len(self._columns)))

    def _fit_headings(self) -> None:
        """Break a long heading onto two lines when one line does not fit.

        DP-559 (0924 rerun, S6). Sized to contents, the snappy surface
        refinement table asked 430 px of a 302 px table: the last column is
        the stretched one, so it fell to its 65 px floor and `Feature edge
        refinement level` read `ge refine`. A heading of several words now
        takes a second line when the one-line headings would pass the
        table's width, which is what lets four columns share a settings
        column without a sideways scroll.
        """
        if not self._columns:
            return
        self._headings_fitted = self._heading_inputs()
        header = self.table.horizontalHeader()
        available = self.table.viewport().width()
        one_line = sum(self._column_need(column, False)
                       for column in range(len(self._columns)))
        changed = header.set_wrapping(one_line > available)

        def wrapped_need() -> int:
            return sum(header.measure(column, True).width()
                       for column in range(len(self._columns)))

        # Plan 43 LY3. At the 300 px sheet a four-column table in the themed
        # app (Pretendard 10, 8 px of heading padding either side) asked 314
        # of 302 px even with every heading wrapped, and the stretched
        # column's heading was cut. Only then do the headings give up 3 px of
        # padding each side; a table that fits keeps the theme's padding.
        if header.wrapping() and wrapped_need() > available:
            if not header.property('tightHeadings'):
                header.setProperty('tightHeadings', True)
                style_tight_headings(header)
                changed = True
        # D3 (DP-2664). MEASURED in the MF27b live pass at the 300 px sheet:
        # "Volume" 38 of 46 px, "Target size (m)" 73 of 86, "Exclude point"
        # 54 of 77. Wrapped and tight, four columns still asked more than the
        # table has, and the stretched one gave way. 2 px of padding each side
        # is the next step; after that the stretched heading keeps the width it
        # asks and the table scrolls sideways (the R59 scroll bar) rather than
        # cut a word.
        if header.property('tightHeadings') and wrapped_need() > available:
            if not header.property('tightestHeadings'):
                header.setProperty('tightestHeadings', True)
                style_tightest_headings(header)
                changed = True
        # CHL (DP-2664). MEASURED live in MF27c, with the real faces: two lines
        # of 2 px padding still asked more than the 213 px viewport (a settings
        # column that scrolls loses 16 px to its bar) and the sideways scroll
        # cut "Transfinite" to "Trans". A heading may now take a line per
        # word, which is narrower than any padding step.
        if header.property('tightestHeadings') and wrapped_need() > available:
            if header.set_max_lines(4):
                changed = True
        floor = self._base_minimum_section()
        if (header.wrapping() and self._stretch is not None
                and wrapped_need() > available):
            floor = max(floor, header.measure(self._stretch, True).width())
        if header.minimumSectionSize() != floor:
            header.setMinimumSectionSize(floor)
            changed = True
        if changed:
            header.resizeSections()
            self._fit_table_height()
        if self.NAMES_ARE_READ:
            fit_name_column(self.table, self._stretch)

    #: DP-8950. True where the stretched column names the rows: it keeps the
    #: width of its names and the table scrolls sideways.
    NAMES_ARE_READ = False

    _headings_fitted = None

    def _heading_inputs(self):
        """What the heading fit reads, bar the rows (a row change refits
        through ``_fit_headings`` itself): the table's width and fonts."""
        return (self.table.viewport().width(), len(self._columns),
                self.table.font().key(),
                self.table.horizontalHeader().font().key())

    def _base_minimum_section(self) -> int:
        """The header's own minimum section size, as the table was built."""
        header = self.table.horizontalHeader()
        base = getattr(self, '_baseMinimumSection', None)
        if base is None:
            base = self._baseMinimumSection = header.minimumSectionSize()
        return base

    def _fit_table_height(self) -> None:
        """Size the table to its contents, floored at two rows.

        An empty table stretched to fill claims a third of the panel to say
        nothing. Plan 33: the two floored rows are what carry the empty
        state, and the sentence that used to sit under them is the table's
        accessible description.
        """
        rows = max(self.MIN_VISIBLE_ROWS,
                   min(len(self._rows), self.MAX_VISIBLE_ROWS))
        row_height = self.table.verticalHeader().defaultSectionSize()
        # DP-5650. The header's height lags its heading wrap: a fit that
        # wraps the headings reads the old height here, and the fixed table
        # stayed a line or two short of its two rows. The size hint is what
        # the header will be once laid out.
        head = self.table.horizontalHeader()
        header = max(head.height(), head.sizeHint().height())
        # R59. The columns are sized to their contents now, so the table can
        # be wider than the panel and needs somewhere to put the horizontal
        # scrollbar; without this it is drawn over the last row.
        # DP-518. Only then: MEASURED on the snappy Castellation page, each of
        # three empty tables reserved a scrollbar under two empty rows with
        # nothing to scroll. `rangeChanged` re-fits when one is needed.
        bar = self.table.horizontalScrollBar()
        scrollbar = bar.sizeHint().height() if bar.maximum() > 0 else 0
        # A row that wraps its words stands taller than the others.
        drawn = min(self.table.rowCount(), rows)
        body = (sum(self.table.rowHeight(row) for row in range(drawn))
                + (rows - drawn) * row_height)
        self.table.setFixedHeight(header + body + scrollbar
                                  + 2 * self.table.frameWidth())

    def _is_scope_field(self, key: str) -> bool:
        return key == 'scope_token' or key.endswith('_scope_token')

    def _row_cell_text(self, key: str, row: dict) -> tuple[str, str]:
        """`_cell_text` for a panel whose cell depends on the whole row."""
        return self._cell_text(key, row.get(key, ''))

    def _cell_text(self, key: str, value) -> tuple[str, str]:
        """What one cell shows, and what its tooltip adds.

        R150. Every dialog picks a scope by the name typed on the Geometry
        page and every table then printed the choice back as a raw UUID
        prefix -- `inlet_fine` showed `927...` where `inlet` was chosen -- so
        three controls on three different surfaces were indistinguishable
        from three on the same one. The name is what the user chose; the
        stable id stays reachable in the tooltip.
        """
        text = _display(value)
        if not text:
            return text, ''
        descriptor = self._descriptors.get(key)
        if descriptor is not None and _is_length(descriptor):
            # UXB3: a stored length is shown in the project display unit.
            # DP-6130. A length stored as text ("0.001") was left in metres
            # under a millimetre heading.
            metres = _as_metres(value)
            if metres is not None:
                text = display_unit.typed_length(metres, unit=False)
        detail = self._cellDetails.get(key)
        if detail is not None:
            # DP-1251. A page-supplied tooltip, the level's cell size.
            try:
                return text, str(detail(value) or '')
            except Exception:                               # noqa: BLE001
                return text, ''
        supplied = self._choices.get(key)
        if supplied is not None:
            for label, option, status_label, _enabled in supplied:
                if str(option) == text:
                    return str(label), str(status_label)
            return text, ''
        enum = tuple(getattr(descriptor, 'enum', None) or ())
        if text in enum:
            # DP-7112 (lane Z1-1). A choice is shown by the label its form
            # combo shows: Field type read `body_wake` in the table and
            # "Body and wake" in the form.
            return humanise_option(text), ''
        if not self._is_scope_field(key):
            return text, ''
        entity = app.selectionService.entity(text)
        label = str(getattr(entity, 'label', '') or '').strip()
        if not label:
            return text, self.tr('Stable ID: %s') % text
        return label, self.tr('Stable ID: %s') % text

    def _read_rows(self) -> list[dict]:
        node = _document(self._client)
        for segment in self._adapter.storage_path.split('/'):
            if not isinstance(node, Mapping):
                return []
            node = node.get(segment)
            if node is None:
                return []
        if isinstance(node, Mapping):
            items = sorted(node.items(), key=_sort_key)
        else:
            items = list(enumerate(node or ()))
        return [dict(self._semantic_row(value), **{'__key__': key})
                for key, value in items]

    def _semantic_row(self, stored: dict) -> dict:
        """Re-key one stored element from storage keys to relative IDs.

        DP-533 (audit MA24-01). A field nested in the element -- a region's
        `point/x`, a surface group's `surfaceRefinement/minimumLevel` -- is
        stored as nested dictionaries, so looking its whole path up as one
        key found nothing: the table showed those cells blank, and the row
        editor opened on the schema default and wrote that back on OK.
        """
        row = {}
        for relative_id, field in self._adapter.fields.items():
            node = stored
            for part in field.relative_path.split('/'):
                if not isinstance(node, Mapping) or part not in node:
                    break
                node = node[part]
            else:
                row[relative_id] = _plain(node)
        return row

    def _selected_index(self) -> int:
        """The row the user selected, or -1.

        DP-1029. Read from the selection model, not ``currentRow()``: the
        focused row and the selected row part company whenever the rows move
        under a selection, and Remove used to delete the focused one.
        """
        model = self.table.selectionModel()
        rows = model.selectedRows() if model is not None else []
        if not rows:
            return -1
        index = rows[0].row()
        return index if 0 <= index < len(self._rows) else -1

    def selected_key(self):
        index = self._selected_index()
        if index < 0:
            return None
        item = self.table.item(index, 0)
        key = (item.data(Qt.ItemDataRole.UserRole)
               if item is not None else None)
        return key if key is not None else self._rows[index].get(
            '__key__', index)

    def selected_keys(self) -> list:
        """DP-1193. The keys of every selected row, in table order."""
        model = self.table.selectionModel()
        rows = sorted({index.row() for index in model.selectedRows()}
                      if model is not None else ())
        keys = []
        for index in rows:
            if not 0 <= index < len(self._rows):
                continue
            item = self.table.item(index, 0)
            key = (item.data(Qt.ItemDataRole.UserRole)
                   if item is not None else None)
            keys.append(key if key is not None
                        else self._rows[index].get('__key__', index))
        return keys

    def _load_selected(self) -> None:
        index = self._selected_index()
        if index < 0:
            return
        row = self._rows[index]
        for key, editor in self._editors.items():
            editor.set_value(row.get(key, editor.descriptor.default))
        fit = getattr(getattr(self, '_openDialog', None),
                      '_fitVectorRows', None)
        if callable(fit):           # DP-8485: it hears of no value set here
            fit()
        scopes = tuple(
            str(row.get(key) or '')
            for key in self._descriptors
            if key == 'scope_token' or key.endswith('_scope_token'))
        scopes = tuple(
            scope for scope in scopes
            if scope and app.selectionService.entity(scope) is not None)
        # FIELD-04. A per-surface size names its boundary by reference rather
        # than through `scope_token`, and selecting its row highlighted
        # nothing: the one control whose whole subject is a single surface was
        # the one that never said which. The reference is the same stable id
        # the catalogue is keyed by, so it highlights the same way.
        reference = self._selected_surface_reference(row)
        self.selectedSurfaceChanged.emit(reference)
        if reference and app.selectionService.entity(reference) is not None:
            scopes = scopes + (reference,)
        if scopes:
            try:
                # A geometry-level interface row owns two faces. Selecting the
                # row must therefore highlight both the master and slave, not
                # just scalar-control rows that happen to use ``scope_token``.
                app.selectionService.select(scopes)
            except ValueError:
                pass

    def _selected_surface_reference(self, row: dict) -> str:
        """The prepared geometry one row is about, if it is about one.

        CURVE-05. A per-surface size names its boundary through
        ``surface_ref``; an edge control names a face group through
        ``scope_token``, and the faces of that group are what the viewport has
        to paint for the reader to see which curves the control reaches. Both
        are the same stable id the catalogue is keyed by, so both travel on
        the same signal. A row scoped to a region is left out: a volume is not
        a surface, and painting one as though it were would be a lie about
        what the control touches.
        """
        for key in self._descriptors:
            if key == 'surface_ref' or key.endswith('_surface_ref'):
                value = str(row.get(key) or '').strip()
                if value:
                    return value
        if self.collection_id in self.region_scoped_collections:
            return ''
        value = str(row.get('scope_token') or '').strip()
        return value

    # -- mutation ---------------------------------------------------------- #

    def child_values(self) -> dict:
        values = {key: editor.value() for key, editor in self._editors.items()}
        # DP-531. A scope the item's kind does not have is stored as none.
        # The picker on a Box size field is hidden, but a combo always holds
        # an option, so the row was saved scoped to whichever surface group
        # happened to be listed first -- a choice nobody made.
        for key in self._scope_fields():
            if key in values and not self._applies(key, values):
                values[key] = ''
        return values

    def _applies(self, key: str, values: dict) -> bool:
        """Whether *key* is a field the item described by *values* has.

        DP-531. The same rule the editor dialog hides its rows by
        (`RELEVANCE`), read from the values rather than from which rows are
        on screen, so a headless commit is judged the way a dialog is.
        """
        from .child_editor_dialog import relevance_rules

        # DP-596: every rule that names *key* must keep it.
        for controlling, branches in relevance_rules(self.collection_id):
            conditional = frozenset().union(*branches.values()) \
                if branches else frozenset()
            if key not in conditional:
                continue
            value = values.get(controlling)
            value = getattr(value, 'value', value)
            applicable = branches.get(str(value))
            # An unrecognised kind hides nothing, as in the dialog.
            if applicable is not None and key not in applicable:
                return False
        return True

    def add_child(self) -> None:
        # The collection handlers read 'fields' and 'entity_id'
        # (facade._make_collection_create/_patch/_remove); anything else is
        # silently dropped or rejected as a missing entity.
        if self._refuseWhileLocked():
            return
        form = self._finishingForm
        values = self._validated_child_values()
        if values is not None:
            self._confirmChildValues(values, lambda values: self._runForm(
                form, f'{self.collection_id}.create', {'fields': values}))

    def apply_selected(self) -> None:
        # DP-6575. The row the editor was opened on, not the one selected now.
        key = self._editedKey()
        if key is None:
            return
        if self._editedRowGone():
            self._sayEditedRowGone()
            return
        if self._refuseWhileLocked():
            return
        form = self._finishingForm
        values = self._validated_child_values()
        if values is not None:
            self._confirmChildValues(values, lambda values: self._runForm(
                form, f'{self.collection_id}.patch',
                {'entity_id': str(key), 'fields': values}))

    def _confirmChildValues(self, values, then) -> None:
        """``then(values)`` once the row may be written (Plan 50 IP19).

        A panel that asks first (a pair that does not touch, a transform that
        does not map) overrides this and asks without a nested event loop.
        No opens the form again (DP-7988): OK had closed it, and everything
        typed in it was gone.
        """
        then(values)

    def remove_selected(self) -> None:
        keys = self.selected_keys()
        if not keys:
            return
        if self._refuseWhileLocked():
            return
        # DP-9081. A step that holds the row refuses the removal: said now,
        # not after "Remove?" has been answered.
        refusal = getattr(getattr(self, '_client', None),
                          'removal_refusal', None)
        if callable(refusal) and self.collection_id != 'geometry.items':
            said = refusal(self.collection_id, keys)
            if said:
                self._tell(self.tr('Step locked'), said)
                return
        question = (
            self.tr('Remove the selected item? The mesh made from it '
                    'is then out of date.') if len(keys) == 1 else
            self.tr('Remove the %n selected items? The mesh made from them '
                    'is then out of date.', '', len(keys)))
        if self._inline:
            self._askRemoval(keys, question)
            return
        def answered(confirm):
            if confirm == QMessageBox.Yes:
                self._removeKeys(keys)

        if len(keys) == 1:
            messages.askQuestion(
                self, self.tr('Remove item'), question, then=answered)
        else:
            messages.askQuestion(
                self, self.tr('Remove items'), question, then=answered)

    def _removeKeys(self, keys) -> None:
        with one_press(self._client, f'{self.collection_id}.remove'):
            for key in keys:
                self._run(f'{self.collection_id}.remove',
                          {'entity_id': str(key)})

    def _run(self, operation: str, parameters: dict) -> None:
        # C31-12. Create/patch/remove of a child row is scheduled rather than
        # run on the GUI thread. `ran` keeps the original order: the warning,
        # or the table refresh followed by childrenChanged, both after the
        # facade has answered.
        write = self._open_write()

        def ran(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._close_write(write, False, result)
                return
            self.refresh()
            self.childrenChanged.emit()
            self._close_write(write, True)

        with one_press(self._client, operation):
            self._track_write(write, submit(
                self._client, operation, parameters, then=ran))

    # -- Plan 37 UF3 DP-1035: the row writes the workflow has to hear of --

    def _open_write(self):
        """Start tracking one row write; the handle `_close_write` takes.

        A row write is scheduled (C31-12), so Proceed pressed a moment after
        Add would save the page, settle the task and move on while the row
        was still on its way -- and the task it changes would never hear of
        it. The handle is what `settle_writes` waits on.
        """
        import asyncio
        try:
            future = asyncio.get_running_loop().create_future()
        except RuntimeError:
            future = None
        write = {'future': future, 'closed': False,
                 'form': self._writingForm}
        self._writesOpened += 1
        pending = self.__dict__.setdefault('_pending_writes', [])
        pending.append(write)
        return write

    def _track_write(self, write, task) -> None:
        """Close `write` as failed if its scheduled command is cancelled."""
        if task is not None and hasattr(task, 'add_done_callback'):
            task.add_done_callback(
                lambda done: self._close_write(write, False)
                if done.cancelled() else None)

    def _close_write(self, write, ok: bool, result=None) -> None:
        """Finish one row write: say a refusal, announce a committed row.

        A committed row is a change to the task's settings, so the page that
        hosts this table is told and records it as one (`child_edit_committed`
        -- the same news a saved field sends). Idempotent: the cancelled-task
        callback and the answer may both arrive.
        """
        if write is None or write['closed']:
            return
        write['closed'] = True
        pending = self.__dict__.get('_pending_writes') or []
        if write in pending:
            pending.remove(write)
        if not ok and result is not None:
            # DP-1190. A locked step's refusal says which step and how out.
            from .lock_refusal import locked_titles, refusal_message
            text = refusal_message(
                result, self.tr('The facade rejected the change.'))
            waited = len(self._waitingForms())
            if self._openAgain(write.get('form'), text):
                pass                        # said in the form (DP-7943)
            elif len(self._waitingForms()) > waited:
                self._tell(self.tr('Not saved'), self.tr(
                    '{0} What was typed is kept: its form opens again when '
                    'the one open now is closed.').format(text))
            elif locked_titles(result) is not None:
                self._tell(self.tr('Step locked'), text)
            else:
                self._tell(self.tr('Operation failed'), text)
        if ok:
            self.editCommitted.emit()
            host = self.parent()
            while host is not None and not hasattr(host,
                                                   'child_edit_committed'):
                host = host.parent()
            if host is not None:
                host.child_edit_committed(self)
        future = write['future']
        if future is not None and not future.done():
            future.set_result(bool(ok))

    #: Why the last `settle_writes` answered no, for the message shown.
    last_write_refusal = ''
    #: How many row writes were started, and what `_tell` last said.
    _writesOpened, _lastTold = 0, ''

    async def settle_writes(self) -> bool:
        """Wait for the row writes in flight; False if one was refused.

        Only the writes pending when this is called are waited on, and a
        refusal already reported to the user does not hold up a later press.
        A form typed into and left open is one of them (DP-7835).
        """
        import asyncio
        self.last_write_refusal = self._storeOpenRow()
        if self.last_write_refusal:
            return False
        pending = [write['future'] for write in
                   list(self.__dict__.get('_pending_writes') or ())
                   if write['future'] is not None]
        if not pending:
            return True
        again = self._openedAgain
        results = await asyncio.gather(*pending, return_exceptions=True)
        if self._openedAgain > again:
            self.last_write_refusal = self._whyFormStays(self.editor_dialog())
        elif self._waitingForms():
            self.last_write_refusal = self._whyFormStays(
                None, self._waitingForms()[0][1])
        return all(result is True for result in results)

    #: Collections scoped to volume regions rather than surface groups.
    #: Engines register their own volume-scoped collection ids here.
    region_scoped_collections = frozenset({'gmsh.volume_controls.controls'})

    def _scope_choices(self, _field='scope_token'):
        is_region = self.collection_id in self.region_scoped_collections
        kind = SelectionKind.REGION if is_region else SelectionKind.SURFACE_GROUP
        owner = 'prepared-regions' if is_region else 'prepared-groups'
        return [
            (
                entity.label, entity.stable_id, entity.status_label,
                entity.status is SelectionStatus.VALID,
            )
            for entity in app.selectionService.entities(
                kinds=(kind,))
            if entity.owner == owner
        ]

    def _scope_problem(self, row):
        scope_fields = tuple(
            key for key in self._descriptors
            if key == 'scope_token' or key.endswith('_scope_token'))
        for field in scope_fields:
            if not self._applies(field, row):
                # DP-531. A Box size field has no scope to be missing.
                continue
            scope = str(row.get(field) or '').strip()
            entity = app.selectionService.entity(scope) if scope else None
            if not scope or entity is None:
                return self.tr(
                    'This row cannot be planned until every prepared geometry '
                    'scope is selected.')
            if entity.status is not SelectionStatus.VALID:
                return self.tr(
                    'This row uses a surface or body that has changed or '
                    'is gone.')
        return ''

    def _validated_child_values(self):
        values = self.child_values()
        scope_fields = tuple(
            key for key in self._editors
            if key == 'scope_token' or key.endswith('_scope_token'))
        selected = []
        for field in scope_fields:
            if not self._applies(field, values):
                # DP-531. A hidden scope is not validated: its row cannot be
                # seen, so a refusal over it could not be acted on.
                continue
            scope = values.get(field)
            entity = app.selectionService.entity(str(scope or ''))
            if not scope or entity is None:
                self._tell(
                    self.tr('Geometry scope required'),
                    self.tr('Choose a prepared geometry scope before applying '
                            'this control.'))
                return None
            if entity.status is not SelectionStatus.VALID:
                self._tell(
                    self.tr('Geometry scope unavailable'),
                    self.tr('The selected scope has changed or is gone. Prepare '
                            'the geometry again and choose another scope.'))
                return None
            selected.append(entity.stable_id)
        if selected:
            app.selectionService.select(tuple(selected))
        return values


def _document(client) -> Mapping:
    """The case document read-only and uncopied, or the configuration.

    Plan 50 (DP-6341). ``configuration()`` round-trips the whole document
    through YAML once per revision: 2 s on the GUI thread with 500 surfaces
    (live w16), and a table refreshes after every change made elsewhere.
    """
    view = getattr(client, 'view', None)
    if callable(view):
        return view().data()
    return client.configuration()


def _same_value(left, right) -> bool:
    """Whether two readings of one setting are the same value (DP-7776).

    An editor answers 4 or 0.001 where the store holds '4' or '1e-3'.
    """
    left, right = _plain(left), _plain(right)
    if left == right or (left in (None, '') and right in (None, '')):
        return True
    if isinstance(left, bool) or isinstance(right, bool):
        return str(left).lower() == str(right).lower()
    try:
        return isclose(float(left), float(right), rel_tol=1e-9)
    except (TypeError, ValueError):
        return str(left) == str(right)


def _plain(value):
    """A value read through the view as the plain dicts and lists it was."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _sort_key(item):
    key = item[0]
    try:
        return (0, int(key))
    except (TypeError, ValueError):
        return (1, str(key))


def _display(value) -> str:
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    return '' if value is None else str(value)


def _humanise(name: str) -> str:
    """The label one control or one stored value is shown under.

    DP-143. The word-splitting and the proper-name table are shared with
    `field_widgets` now -- they disagreed before, and the registry-built
    combos were the copy that got it wrong. The one thing that stays here is
    `scope_token`, which is a field name rather than a value and reads as
    nothing useful whichever way it is split.
    """
    if name == 'scope_token':
        return 'Geometry scope'
    return humanise_option(name)


def _field_label(name: str, descriptor=None) -> str:
    """The one name a stored field is shown under.

    DP-162. There were two of them. The heading over a column was spelled
    from the storage key the column reads, and the editor that edits that
    column was spelled from the field's own title -- so seventeen of the
    ninety-one columns across the two pipelines named one setting twice, in
    two different vocabularies, and five of them named it with the raw path
    it is stored under. `Surface refinement.minimum level` stood over a
    column whose editor is headed `Minimum Level`; `Point.x`, `Point.y` and
    `Point.z` stood over editors headed `X`, `Y` and `Z`; `Points` stood
    over `Through points` and `Zone mode` over `Cell zone side`. A user
    reads the table to find the row worth changing and then changes it in a
    dialog that calls the setting something else.

    So the title wins, for both, wherever the registry has one. The scope
    family is the one thing that stays spelled here: `master_scope_token`
    is a field name rather than a value, its schema title spells the
    storage word `token`, and neither the splitter nor the title reads as
    anything a user would recognise. It is spelled once now, and the
    heading and the editor take that one spelling.
    """
    if name == 'scope_token' or name.endswith('_scope_token'):
        prefix = name[:-len('scope_token')].strip('_')
        if not prefix:
            return 'Geometry scope'
        # Plan 40 UXB1 (#34). A pair maps one side onto the other, so the
        # sides are the source and the target, whatever the stored keys say.
        prefix = {'master': 'source', 'slave': 'target'}.get(prefix, prefix)
        return '%s geometry scope' % humanise_option(prefix)
    title = str(getattr(descriptor, 'title', '') or '').strip()
    return title or _humanise(name)


def _addQuietScopePickers(panel) -> None:
    """DP-6619/6620. Pick rows whose chip does not echo the held value."""
    from .scope_pick import ScopePickRow

    class QuietScopePickRow(ScopePickRow):
        """The pick button, and a chip only for what the box cannot say."""

        def showChip(self, more: int = 0) -> None:
            editor = self._editor
            if (editor is not None
                    and getattr(self, '_watched', None) is not editor):
                editor.valueChanged.connect(lambda *_args: self.showChip())
                self._watched = editor
            if more > 0:
                self._setChip(self.tr(
                    '%d more selected; one field takes one') % more)
                return
            self._setChip('')

        def _setChip(self, text: str) -> None:
            super()._setChip(text)
            # An empty chip takes no line of the form.
            self._chip.setVisible(bool(text))

    for key in tuple(panel._editors):
        if not (panel._is_scope_field(key) or key in panel._choices):
            continue
        if key in panel._annotations or key in panel.PLAIN_CHOICE_FIELDS:
            continue
        panel._annotations[key] = QuietScopePickRow(
            panel, key, panel.editorHost())
