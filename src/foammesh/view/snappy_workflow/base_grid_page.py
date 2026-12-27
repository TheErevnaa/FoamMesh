"""Snappy workflow page: ``snappy.base_grid``.

Plan 30 WP-09 / F-17. The legacy Designer page wrote seventeen registry field
ids through ``apply_fields``; sixteen of them are declared on the
``snappy.base_grid`` task and render from the descriptor. ``standoff`` is not
declared there -- it is not a snappy control key, it widens the derived
bounding box -- so it is named here rather than being lost in the port.

Plan 31 FS-B adds the two halves of the background mesh that existed in the
writer and nowhere on screen:

* the *name* and the *category* of each of the six derived faces. Twelve
  registered fields that no task declared, which made the case builder's
  refusal -- "the background face xMin is declared a inlet but still carries
  the name this product generated for it" -- unreachable and unsatisfiable
  from the GUI. They are declared on the task now, and drawn face by face
  rather than split between a guided box and a collapsed advanced one,
  because it is the pairing of the two the writer refuses on.
* the authored multi-block topology -- vertices, blocks, curved edges, named
  patches, merge pairs. A complete validated writer with a passing test that
  a user of this product could not reach. It is opt-in: the five collections
  are empty on every existing project, ``background_mesh.from_records``
  returns ``None`` when no block is authored, and the derived single box is
  written byte for byte as before.

Plan 37 UF12 gives every graded direction a side as well as a ratio: the
ratio is the largest cell over the smallest and "Fine cells at" says where the
small ones go, so nobody types a reciprocal -- the arithmetic that put the
old "toward start" switch's cells at the wrong end (DP-1033).
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel, QPushButton,
    QRadioButton, QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.facade import applicability
from foammesh.core.geometry.prepared import (THE_MESH_WRITES,
                                             written_names)
from foammesh.core.mesh import grading as background_mesh
from foammesh.view.theming.metrics import ReflowGrid, apply_form_metrics
from foammesh.view.workflow_controls.child_controls import ChildControlPanel
from foammesh.view.theming.sheet_form import SheetForm
from foammesh.view.widgets.folder_header import FolderHeader
from foammesh.view.widgets.segmented_control import SegmentedControl
from foammesh.view.workflow_controls.task_page import FilledInItsOwnTurn
from foammesh.view.workflow_controls.conditional_fields import (
    condition_context,
)

from . import background_estimate_label
from .base import SnappyTaskPage


#: The six derived faces, in the order the dictionary writes them: the schema
#: key, the title of the group they are drawn in, and the storage label the
#: writer's refusal names when the face is left unnamed.
FACES = (
    ('x_min', 'xMin', 'Low X'),
    ('x_max', 'xMax', 'High X'),
    ('y_min', 'yMin', 'Low Y'),
    ('y_max', 'yMax', 'High Y'),
    ('z_min', 'zMin', 'Low Z'),
    ('z_max', 'zMax', 'High Z'),
)

#: Plan 37 UF12. Each axis of the one derived block: its ratio, then the side
#: its small cells go on, in the order the Grading group draws them.
GRADING_FIELDS = tuple(
    field_id for axis in 'xyz' for field_id in (
        f'meshing.base_grid.grading.{axis}',
        f'meshing.base_grid.grading_fine.{axis}'))

#: Plan 58. Where the target size holds and how the cells grow outside it, in
#: the order the Fine zone card draws them.
ZONE = 'meshing.base_grid.fine_zone.'
ZONE_METHOD = ZONE + 'method'
ZONE_BOUNDS = tuple(f'{ZONE}{end}.{axis}'
                    for axis in 'xyz' for end in ('from', 'to'))
ZONE_GROWTHS = tuple(f'{ZONE}growth_{side}.{axis}'
                     for axis in 'xyz' for side in ('before', 'after'))
ZONE_FIELDS = (ZONE_METHOD, *ZONE_BOUNDS, ZONE + 'levels',
               *(f'{ZONE}axes.{axis}' for axis in 'xyz'), *ZONE_GROWTHS)

#: The words the derived block's side is offered under. The block is axis
#: aligned, so its start is the minus side of the world axis and the plan
#: names both, rather than the stored word alone.
FINE_LABELS = {
    'start': '− side (start)',
    'end': '+ side (end)',
    'centre': 'Centre',
    'both_edges': 'Both edges',
}

#: The note the grading migration leaves, said once until dismissed.
GRADING_NOTICE = 'meshing.base_grid.grading_notice'


class DismissedNotes:
    """Which grading notes this user has dismissed, kept on this machine.

    The note is read-only in the project -- it records what the migration
    did, and a field whose change stales nothing is not a field AF2 lets a
    page write -- so dismissing it is the viewer's, not the case's.
    """

    KEY = 'plan37/dismissedGradingNotes'

    def _settings(self):
        from PySide6.QtCore import QSettings
        return QSettings('FoamMesh', 'FoamMesh')

    def __contains__(self, token: str) -> bool:
        try:
            return token in (self._settings().value(self.KEY) or [])
        except Exception:                                    # noqa: BLE001
            return False

    def add(self, token: str) -> None:
        try:
            settings = self._settings()
            seen = list(settings.value(self.KEY) or [])
            if token not in seen:
                settings.setValue(self.KEY, (seen + [token])[-200:])
        except Exception:                                    # noqa: BLE001
            pass

#: Field id prefixes claimed by the per-face groups.
_FACE_PREFIXES = (
    'meshing.base_grid.boundary_types.',
    'meshing.base_grid.boundary_names.',
    'meshing.base_grid.boundary_categories.',
)


class SnappyBaseGridPage(FilledInItsOwnTurn, SnappyTaskPage):
    """The background hex mesh every later snappy stage cuts out of."""

    task_id_default = 'snappy.base_grid'
    #: Plan 54 W1. The Sizing step (Base grid) asks the mesh size and the
    #: physics preset too (``mount_mesh_size``, first on the page).
    MESH_SIZE_HOST = True
    #: Runs blockMesh alone. The whole-pipeline run is the branch's
    #: "Run to end"; §7.1 allows this page exactly one Run.
    run_stage = 'blockMesh'
    #: Written by this task, absent from its descriptor. Without it the port
    #: would silently drop a field the legacy page could set. Plan 37 UF12:
    #: the three sides ride here too -- declaring them on the task would
    #: change the workflow digest and discard every saved case's progress.
    extra_field_ids = ('meshing.base_grid.standoff',
                       'meshing.base_grid.grading_fine.x',
                       'meshing.base_grid.grading_fine.y',
                       'meshing.base_grid.grading_fine.z', *ZONE_FIELDS)

    VERTEX_COLUMNS = ('x', 'y', 'z')
    #: Plan 33 OF-03. MEASURED at a 560 px settings column: nine columns
    #: scrolled the block table 374 px sideways. A block is its corners and
    #: how finely they are divided; the three gradings and the zone are read
    #: one block at a time, which is what the row editor is for.
    BLOCK_COLUMNS = ('name', 'vertices', 'num_cells_x', 'num_cells_y',
                     'num_cells_z')
    EDGE_COLUMNS = ('kind', 'start', 'end', 'points')
    #: DP-571 (0924 rerun follow-up). The five tables below are hidden until
    #: blocks written by hand are chosen, and no width gate ever chose them.
    #: MEASURED at the 360 px settings column a window under 1600 px wide
    #: gets: the patch table's stretched `Faces` fell to 50 px of the 60 its
    #: heading needs. A patch is read by its name, its type, what it is for
    #: and its faces; the optional `inGroups` entry is in the row editor.
    PATCH_COLUMNS = ('name', 'type', 'category', 'faces')
    MERGE_COLUMNS = ('master', 'slave')

    def build_sections(self, layout) -> None:
        # Plan 33 OF-03. The choice first, because it decides what the rest
        # of the page means. The paragraph that used to open the column said
        # what a base grid is; it is on the group that offers the two of them
        # now, where it is read by someone who wants it and skipped by
        # someone who does not.
        layout.insertWidget(0, self._build_mode_choice())
        # Plan 41 GN25c. Sizing starts here: the Automatic Sizing card needs
        # only the geometry, so it is reachable before any stage has run and
        # Apply here stales nothing (the same card sits on Castellation).
        from foammesh.view.sizing.automatic_sizing_card import (
            AutomaticSizingCard)
        self.sizing_card = AutomaticSizingCard(self._client, 'snappy', self)
        self.sizing_card.applied.connect(self.refresh_keeping_edits)
        self.adoptPanel(self.sizing_card)   # DP-7245: its edits are the page's
        layout.insertWidget(0, self.sizing_card)
        # Plan 37 #7. What the sizing above costs, under the choice it
        # follows from: the far-field and near-body cells, the cells
        # castellation starts from, and the RAM that takes.
        self._estimate_label = QLabel(self)
        background_estimate_label.prepare(self._estimate_label, 'baseGridBackgroundEstimate')
        layout.insertWidget(1, self._estimate_label)
        # Plan 43 D1. Said when the stored Hex6 no longer names a Hex6.
        self._hex6_note = QLabel(self)
        self._hex6_note.setObjectName('baseGridHex6Note')
        self._hex6_note.setWordWrap(True)
        self._hex6_note.setProperty('foammeshStatus', 'warning')
        self._hex6_note.setVisible(False)
        layout.insertWidget(2, self._hex6_note)
        # Plan 44 MF27 (after the two inserts above, which count from the
        # card). The card is a tool a reader opens on purpose; open,
        # its 309 px took this step past the 300 px sheet. One press away.
        from .sheet_folds import fold_sizing_card
        self._sizingFold = fold_sizing_card(self, layout, self.sizing_card)
        # Plan 54 W1: Mesh size and the physics preset, first on the step.
        from foammesh.view.sizing.automatic_sizing_card import mount_mesh_size
        self.mesh_size = mount_mesh_size(self, layout, 0)
        self._zone_box = self._build_zone()
        layout.addWidget(self._zone_box)
        self._grading_box = self._build_grading()
        layout.addWidget(self._grading_box)
        # Plan 58 GL. The cells of all the above, seen in the viewport.
        from .grid_lines_box import GridLinesBox
        self.grid_lines = GridLinesBox(self)
        self.grid_lines.chosen.connect(self.draw_grid)
        # DP-7055 (2026-12-15): where the viewport draws the grid is a view
        # aid, not a setting of the mesh; open, its four rows pushed Base grid
        # 85 px past the 300 px sheet of a 1280x800 window. It folds closed
        # like the faces below it, and the fold says its name once.
        self._lines_fold = FolderHeader(self.tr('Grid lines'), self)
        self._lines_fold.setObjectName('baseGridLinesFold')
        self._lines_fold.setChecked(False)
        self.grid_lines.setAccessibleName(self._lines_fold.text())
        self.grid_lines.setTitle('')
        self.grid_lines.setProperty('foammeshUntitled', True)
        self._lines_fold.setContents(self.grid_lines)
        layout.addWidget(self._lines_fold)
        layout.addWidget(self.grid_lines)
        self._faces_box = self._build_faces()
        # Plan 40 UXD9 (#41). Eighteen fields for six faces nobody has named
        # are folded away; the fold's title says how many faces are set and
        # how many still need a name (Plan 44 MF27), and the reader's own
        # press is kept.
        self._faces_touched = False
        self._applying_fold = False
        self._faces_fold = FolderHeader(self.tr('Background faces'), self)
        self._faces_fold.setObjectName('baseGridFacesFold')
        self._faces_fold.setChecked(False)
        self._faces_fold.setContents(self._faces_box)
        self._faces_fold.toggled.connect(self._on_faces_fold_touched)
        layout.addWidget(self._faces_fold)
        layout.addWidget(self._faces_box)
        self._build_authoring(layout)
        self.sync_authoring()

    # -- which of the two background meshes this case has ------------------- #

    def aligned_forms(self):
        """Plan 54 W1: the Mesh size panel reads in the page's one column."""
        forms = list(super().aligned_forms())
        panel = getattr(self, 'mesh_size', None)
        if panel is not None:
            forms.append(panel.form_layout())
        tools = getattr(self, '_zone_tools', None)
        if tools is not None:
            forms.append(tools.layout())
        lines = getattr(self, 'grid_lines', None)
        if lines is not None:
            forms.append(lines.form())
        return tuple(forms)

    # -- the fine zone (Plan 58) --------------------------------------------- #

    def _build_zone(self) -> QGroupBox:
        """The method, then what it reads, with Fit and Growth by name.

        The boxes are ordinary rows of the page. *Fit to* types the extent of
        the part chosen into them; *Growth* sets every side at once, and the
        six sides show only when it says Custom.
        """
        from PySide6.QtWidgets import QComboBox
        from foammesh.view.gmsh_workflow.size_pattern_panel import (
            GROWTHS, FitRow)

        box = QGroupBox(self.tr('Fine zone'), self)
        box.setObjectName('baseGridZoneBox')
        outer = QVBoxLayout(box)
        outer.setContentsMargins(0, outer.contentsMargins().top(),
                                 0, outer.contentsMargins().bottom())

        def form(parent):
            made = SheetForm(parent)
            made.setContentsMargins(0, 0, 0, 0)
            outer.addWidget(parent)
            return made

        self._zone_method_form = form(QFrame(box))
        self._zone_tools = QFrame(box)
        tools = form(self._zone_tools)
        self._zone_fit = FitRow(self._client, self._zone_tools)
        self._zone_fit.fitted.connect(self.fit_zone)
        tools.addRow(QLabel(self.tr('Fit to'), self._zone_tools),
                     self._zone_fit)
        self._zone_growth = QComboBox(self._zone_tools)
        self._zone_growth.setObjectName('baseGridZoneGrowth')
        self._zone_growth.setAccessibleName(self.tr('Growth'))
        for name, ratio in GROWTHS:
            self._zone_growth.addItem(f'{self.tr(name)} ({ratio:g})', ratio)
        self._zone_growth.addItem(self.tr('Custom'), None)
        self._zone_growth.setToolTip(self.tr(
            'How many times larger each cell is than the one before it, on '
            'every side of the zone. Custom: the sides are set one by one '
            'below.'))
        self._zone_growth.activated.connect(self._zone_growth_picked)
        self._zone_custom = False
        tools.addRow(QLabel(self.tr('Growth'), self._zone_tools),
                     self._zone_growth)
        self._zone_form = form(QFrame(box))
        from foammesh.rendering.zone_handles import ZoneOfForm
        self.zone = ZoneOfForm(
            lambda values: self._type_all(values.items()),
            self.draw_grid)
        return box

    def draw_zone(self) -> None:
        """The fine zone in the viewport, with its six sides to pull."""
        from foammesh.core.mesh import fine_zone, zone_guides
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)

        zone = getattr(self, 'zone', None)
        if zone is None:
            return
        values = {}
        if self.isVisible() and self._zone_in_force():
            bounds = model_bounds()
            fitted = ((None,) * 6 if bounds is None
                      else fine_zone.fitted_bounds(bounds))
            for field_id, automatic in zip(ZONE_BOUNDS, fitted):
                typed = self._grading_value(field_id, None)
                value = automatic if typed in (None, '') else typed
                if value is not None:
                    values[field_id] = float(value)
        if len(values) != len(ZONE_BOUNDS):
            zone.follow(False)
            return
        zone.follow(
            True, lambda held: zone_guides.box(
                held, ZONE_BOUNDS[0::2], ZONE_BOUNDS[1::2]), values)

    def draw_grid(self, pulled=None) -> None:
        """The base grid's lines, with the edits; *pulled* holds the numbers
        of a side being pulled, which are typed when it is let go."""
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)

        lines = getattr(self, 'grid_lines', None)
        if lines is None:
            return
        case = getattr(self._client, 'case_id', None)
        if case != getattr(self, '_grid_lines_case', None):
            self._grid_lines_case = case
            lines.restart()
        if not (self.isVisible() and lines.slices()):
            lines.follow(None, None, False)
            return
        if pulled is None:
            self._grid_lines_copy = None
        elif getattr(self, '_grid_lines_copy', None) is None:
            self._grid_lines_copy = self._client.checkout()
        shape, reason = background_estimate_label.grid_shape(
            self._client, {**(getattr(self, '_pending', None) or {}),
                           **(pulled or {})}, self._grid_lines_copy)
        lines.follow(shape, model_bounds(), True, self.tr(reason))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.draw_zone()
        self.draw_grid()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous() and getattr(self, 'zone', None):
            self.zone.follow(False)
            self.grid_lines.follow(None, None, False)

    def zone_method(self) -> str:
        value = self._grading_value(ZONE_METHOD, 'none')
        return str(getattr(value, 'value', value) or 'none')

    def _zone_in_force(self) -> bool:
        editor = self._editors.get(ZONE_METHOD)
        return (editor is not None and editor.applies()
                and self.zone_method() != 'none')

    def _type(self, field_id: str, value) -> None:
        """Put *value* in a box the way typing it does."""
        editor = self._editors.get(field_id)
        if editor is not None:
            editor.set_value(value)
            self._on_field_changed(field_id, value)

    def fit_zone(self, bounds) -> None:
        """Type the extent of a part, and the margin round it, as the zone."""
        from foammesh.core.mesh import fine_zone
        self._type_all(
            (field_id, float(f'{value:.6g}')) for field_id, value in
            zip(ZONE_BOUNDS, fine_zone.fitted_bounds(bounds)))

    def set_zone_growth(self, ratio: float) -> None:
        self._type_all((field_id, float(ratio)) for field_id in ZONE_GROWTHS)

    def _type_all(self, items) -> None:
        """Type several boxes and count the cells once, at the end."""
        self._estimate_held = True
        try:
            for field_id, value in items:
                self._type(field_id, value)
        finally:
            self._estimate_held = False
        self.refresh_estimate()

    def _zone_growth_picked(self, _index) -> None:
        ratio = self._zone_growth.currentData()
        self._zone_custom = ratio is None
        if ratio is not None:
            self.set_zone_growth(ratio)
        self.sync_zone()

    def sync_zone(self) -> None:
        """Show what the method reads, and the growth the sides hold."""
        box = getattr(self, '_zone_box', None)
        if box is None:
            return
        method = self._editors.get(ZONE_METHOD)
        box.setVisible(method is not None and method.applies()
                       and not self.authoring_is_chosen())
        shown = self._zone_in_force()
        bands = shown and self.zone_method() == 'bands'
        if shown and self._zone_tools.isHidden() or (
                shown and not self._zone_fit.combo.count()):
            self._zone_fit.reload()
        self._zone_tools.setVisible(shown)
        self._zone_tools.layout().setRowVisible(1, bands)
        held = {round(float(self._grading_value(item) or 0), 9)
                for item in ZONE_GROWTHS
                if item in self._editors and self._editors[item].applies()}
        index = self._zone_growth.count() - 1
        if len(held) == 1 and not self._zone_custom:
            value = next(iter(held))
            index = next((position for position in range(index)
                          if abs(self._zone_growth.itemData(position)
                                 - value) < 1e-9), index)
        self._zone_growth.setCurrentIndex(index)
        custom = self._zone_growth.currentData() is None
        for field_id in ZONE_GROWTHS:
            editor = self._editors.get(field_id)
            if editor is not None:
                editor.setTierHidden(not custom)

    def _build_mode_choice(self) -> QGroupBox:
        """Name the choice a checkable group box used to hide.

        A checkbox on a group is a disclosure: it says whether a section is
        shown. This one carried a choice between two mutually exclusive
        background meshes, and said so in the fifth sentence of a paragraph
        inside the section it was hiding -- "The settings above stop being
        used the moment a block exists here". Two radio buttons say it in the
        one place it has to be read, before either mesh is on screen.
        """
        box = QGroupBox(self.tr('Background mesh'), self)
        box.setObjectName('baseGridModeBox')
        box.setToolTip(self.tr(
            'The block the mesh is carved from. Its cell size sets the '
            'coarsest cell in the result, and every refinement level halves '
            'it.'))
        inner = QVBoxLayout(box)
        # Plan 44 MF14. Two exclusive answers are one segmented row. The two
        # radios below stay as hidden aliases (Q8): same objects, names and
        # `toggled` signal.
        self._modeSegments = SegmentedControl(box)
        self._modeSegments.setObjectName('baseGridModeSegments')
        self._modeSegments.setAccessibleName(self.tr('Background mesh'))
        inner.addWidget(self._modeSegments)

        self._automatic = QRadioButton(
            self.tr('One block around the geometry'), box)
        self._automatic.setObjectName('baseGridModeAutomatic')
        self._automatic.setAccessibleDescription(self.tr(
            'A single box derived from the bounding box of the geometry, '
            'with the standoff and the faces below.'))

        self._custom = QRadioButton(
            self.tr('Blocks I write myself'), box)
        self._custom.setObjectName('baseGridModeCustom')
        self._custom.setAccessibleDescription(self.tr(
            'The block topology written out by hand: vertices first, then '
            'the blocks that use them, then a patch for every external '
            'face.'))

        # 2026-12-15 GUI audit: the segments read whole at the column's
        # width ("One block around the geo..." was cut); the radios keep
        # the long words and the descriptions.
        self._modeSegments.addOption(
            self.tr('Automatic box'), key='automatic', alias=self._automatic,
            tooltip=self._automatic.text() + ': '
            + self._automatic.accessibleDescription())
        self._modeSegments.addOption(
            self.tr('My own blocks'), key='custom', alias=self._custom,
            tooltip=self._custom.text() + ': '
            + self._custom.accessibleDescription())
        self._automatic.setChecked(True)
        self._automatic.toggled.connect(self._apply_mode)
        return box

    def authoring_is_chosen(self) -> bool:
        """Whether this case writes its own blocks rather than the box."""
        return bool(getattr(self, '_custom', None) is not None
                    and self._custom.isChecked())

    def _apply_mode(self, *_args) -> None:
        """Show the mesh that was chosen and only that one.

        FIELD-02 one level up: an input that is not read is not on the page.
        The derived faces are not read once a block exists, and the five
        collections are not read while the box is derived, so each set is
        here only while the run reads it. DP-580: so are the fields that size
        the derived box -- blocks written by hand carry their own counts and
        grading. Plan 37 #9: Scale is read only for the blocks written by
        hand, and its label says what it does to them in that mode.
        """
        custom = self.authoring_is_chosen()
        self.sync_grading_box()
        fold = getattr(self, '_faces_fold', None)
        if fold is not None:
            fold.setVisible(not custom)
            self._faces_box.setVisible(not custom and fold.isChecked())
        for panel in self.authoring_panels():
            panel.setVisible(custom)
        self._say_no_block()
        self._refresh_sizing_rows()

    # -- the six derived faces --------------------------------------------- #

    def _build_faces(self) -> QWidget:
        """One small form per face, holding that face's three coupled fields.

        Left to the default routing the category landed in Guided (it is a
        derivation) and the name and type behind the collapsed Advanced box
        (they are writer keys), which is the one arrangement in which the
        refusal that couples them cannot be read.
        """
        # The fold above it carries the heading (Plan 40 UXD9). SG2: a plain
        # container, not an untitled group box. Under the theme a QGroupBox
        # is a card (Plan 44 MF2: a border and 8 px of padding), which no
        # contents margin set here can take off, so the six face cards sat
        # one card deeper than every other card: MEASURED, face labels at
        # x=34 against the page's 26 at the 635 px column.
        box = QWidget(self)
        box.setObjectName('baseGridFacesBox')
        box.setToolTip(self.tr(
            'Each face carries a patch type, the name it is delivered under, '
            'and what it is for. A face given anything but "unclassified" '
            'must also be named: the mesh will not be written offering a '
            'generated label as your inlet.'))
        outer = QVBoxLayout(box)
        # Plan 33 section 6 check 4, W-O2. The faces are a level of nesting
        # deeper than the rest of the page -- this box, then the grid, then
        # one group per face -- and every level was adding its own left
        # margin. MEASURED at a 635 px settings column: the page put its
        # labels at x=26 and the faces put theirs at x=43, a 17 px jog down
        # one settings column that said nothing to the reader except that the
        # column had moved. The box's own frame inset and this layout's
        # margin are the 17, and they buy nothing here: the group title above
        # already says where the section starts, and the faces carry frames
        # of their own. Zeroing the two horizontally lands the face forms on
        # the page's one label column.
        margins = box.contentsMargins()
        box.setContentsMargins(0, margins.top(), 0, margins.bottom())
        outer.setContentsMargins(0, outer.contentsMargins().top(),
                                 0, outer.contentsMargins().bottom())

        # DP-160. Three across needs 822 px and the panel gives the page a
        # 615 px viewport that does not scroll sideways, so the third column
        # was clipped away entirely. `ReflowGrid` counts the columns that fit.
        self._face_grid = ReflowGrid(box)
        outer.addWidget(self._face_grid)
        self._face_forms: dict[str, SheetForm] = {}
        for key, label, side in FACES:
            group = QGroupBox('%s (%s)' % (self.tr(side), label),
                              self._face_grid)
            group.setObjectName('baseGridFace_' + key)
            # DP-7053: a hairline section of one list, not a card each.
            group.setProperty('foammeshSubsection', True)
            form = SheetForm(group)
            form.setContentsMargins(0, 0, 0, 0)
            # The same setters every other registry-backed form on the page
            # gets. Left to the `QFormLayout` default these six carried a
            # 9 px margin where the page carries 4, which was the other half
            # of the jog. `wrap=False` because a grid cell is already at its
            # narrowest and the width watcher would wrap every row of it.
            self._face_forms[key] = form
            self._face_grid.addCell(group)
        return box

    # -- grading of the derived block (Plan 37 UF12) ------------------------ #

    def _build_grading(self) -> QGroupBox:
        """Each axis as a ratio and a side, with what they will write.

        Holds the migration's one-time note too: a project that stored a
        ratio below one opens showing its reciprocal with the side at End,
        and a changed number with no word about it reads as a lost setting.
        """
        box = QGroupBox(self.tr('Grading'), self)
        box.setObjectName('baseGridGradingBox')
        box.setToolTip(self.tr(
            'The ratio is the largest cell divided by the smallest, never '
            'below 1; 1 is uniform. Fine cells at says which side the small '
            'cells go on.'))
        outer = QVBoxLayout(box)
        # DP-1047. Left to the layout default the grading form's labels
        # started 9 px right of the page's one label column. The box keeps
        # its frame inset -- its form sits straight inside it, where the
        # faces above sit inside frames of their own -- and loses the
        # layout's margin.
        outer.setContentsMargins(0, outer.contentsMargins().top(),
                                 0, outer.contentsMargins().bottom())
        self._grading_notice = QFrame(box)
        self._grading_notice.setObjectName('baseGridGradingNotice')
        notice = QHBoxLayout(self._grading_notice)
        notice.setContentsMargins(0, 0, 0, 0)
        self._grading_notice_text = QLabel(self._grading_notice)
        self._grading_notice_text.setWordWrap(True)
        self._grading_notice_text.setObjectName('baseGridGradingNoticeText')
        notice.addWidget(self._grading_notice_text, 1)
        self._grading_dismiss = QPushButton(self._grading_notice)
        self._grading_dismiss.setText(self.tr('Dismiss'))
        self._grading_dismiss.setObjectName('baseGridGradingDismiss')
        self._grading_dismiss.setAccessibleName(self.tr(
            'Dismiss the grading note'))
        self._grading_dismiss.clicked.connect(self.dismiss_grading_notice)
        notice.addWidget(self._grading_dismiss)
        self._grading_notice.setVisible(False)
        outer.addWidget(self._grading_notice)
        container = QFrame(box)
        self._grading_form = SheetForm(container)
        self._grading_form.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(container)
        self._grading_report = QLabel(box)
        self._grading_report.setObjectName('baseGridGradingReport')
        self._grading_report.setWordWrap(True)
        outer.addWidget(self._grading_report)
        return box

    def _populate_fields(self, fields) -> None:
        """Put each side straight after its ratio, then name the sides.

        The sides arrive last, as extra fields; a Grading group reading
        ratio X, ratio Y, ratio Z and only then the three sides makes the
        reader pair them up by hand.
        """
        fields = list(fields)
        ordered = [field for field in fields
                   if field.get('field_id') not in GRADING_FIELDS
                   and field.get('field_id') not in ZONE_FIELDS]
        by_id = {field.get('field_id'): field for field in fields}
        ordered += [by_id[field_id] for field_id in ZONE_FIELDS + GRADING_FIELDS
                    if field_id in by_id]
        super()._populate_fields(ordered)
        for axis in 'xyz':
            editor = self._editors.get(f'meshing.base_grid.grading_fine.{axis}')
            combo = getattr(editor, 'editor', None)
            if combo is None or not hasattr(combo, 'itemData'):
                continue
            for index in range(combo.count()):
                value = str(combo.itemData(index))
                if value in FINE_LABELS:
                    combo.setItemText(index, self.tr(FINE_LABELS[value]))
        method = getattr(self._editors.get(ZONE_METHOD), 'editor', None)
        if method is not None and hasattr(method, 'findData'):
            for index in range(method.count()):
                if str(getattr(method.itemData(index), 'value',
                               method.itemData(index))) == 'none':
                    method.setItemText(index, self.tr('No fine zone'))
        self._refresh_grading_report()

    def _grading_value(self, field_id, default=None):
        if field_id in self._pending:
            return self._pending[field_id]
        editor = self._editors.get(field_id)
        if editor is not None:
            return editor.value()
        return default

    def grading_report(self) -> str:
        """What the three axes will write, one sentence per graded axis."""
        mode = self._grading_value(self.SIZING_MODE, 'counts')
        counted = str(getattr(mode, 'value', mode) or 'counts') == 'counts'
        if not counted and self.zone_method() != 'none':
            return ''                   # the ratios are not used (Plan 58)
        lines = []
        for axis in 'xyz':
            ratio = self._grading_value(f'meshing.base_grid.grading.{axis}', 1)
            fine = self._grading_value(
                f'meshing.base_grid.grading_fine.{axis}', 'start')
            count = self._grading_value(f'meshing.base_grid.cells.{axis}')
            if not counted:
                # The count follows from the target size at write time, so
                # only the side is known here; the writer refuses a split
                # that cannot grade.
                count = None
            sentence = background_mesh.grading_summary(
                count, fine, ratio if ratio not in (None, '') else 1,
                axis.upper())
            if sentence:
                lines.append(sentence)
        return '\n'.join(lines)

    def _refresh_grading_report(self) -> None:
        label = getattr(self, '_grading_report', None)
        if label is None:
            return
        text = self.grading_report()
        label.setText(display_unit.in_text(text))
        label.setVisible(bool(text))
        self._refresh_grading_notice()
        self.sync_grading_box()

    #: Where dismissals are kept; a test swaps in a plain set.
    dismissed_notes = DismissedNotes()

    def _notice_token(self, text: str) -> str:
        import hashlib
        case = str(getattr(self._client, 'case_root', '') or '')
        return hashlib.sha1(f'{case}|{text}'.encode()).hexdigest()

    def grading_notice(self) -> str:
        """The migration's note, unless this user has dismissed it here."""
        try:
            value = self._client.field_values((GRADING_NOTICE,))[GRADING_NOTICE]
        except Exception:                                    # noqa: BLE001
            return ''
        text = str(value or '').strip()
        if text and self._notice_token(text) in self.dismissed_notes:
            return ''
        return text

    def _refresh_grading_notice(self) -> None:
        frame = getattr(self, '_grading_notice', None)
        if frame is None:
            return
        text = self.grading_notice()
        self._grading_notice_text.setText(display_unit.in_text(text))
        frame.setVisible(bool(text))

    def grading_box_has_content(self) -> bool:
        """Whether the Grading card holds anything the reader can see.

        Plan 44 MF14 (audit B12). The card is shown only while it has a row
        that applies, a note, or a report; a frame around nothing is not
        drawn.
        """
        form = getattr(self, '_grading_form', None)
        live = form is not None and any(
            form.isRowVisible(row) for row in range(form.rowCount()))
        notice = getattr(self, '_grading_notice', None)
        report = getattr(self, '_grading_report', None)
        return bool(live
                    or (notice is not None and not notice.isHidden())
                    or (report is not None and not report.isHidden()
                        and bool(report.text())))

    def _apply_tiers(self) -> None:
        """The grading rows are Expert rows, so showing or hiding Expert
        settings changes whether the Grading card has anything in it."""
        super()._apply_tiers()
        self.sync_zone()
        self.sync_grading_box()

    def sync_grading_box(self) -> None:
        box = getattr(self, '_grading_box', None)
        if box is None:
            return
        wanted = self.grading_box_has_content() and not self.authoring_is_chosen()
        if box.isVisibleTo(self) != wanted:
            box.setVisible(wanted)

    def dismiss_grading_notice(self) -> None:
        """Put the note away: it is said once, and this is the once."""
        text = self._grading_notice_text.text().strip()
        if text:
            self.dismissed_notes.add(self._notice_token(text))
        self._grading_notice.setVisible(False)

    def field_form(self, field_id: str, classification):
        if field_id in GRADING_FIELDS:
            return getattr(self, '_grading_form', None)
        if field_id == ZONE_METHOD:
            return getattr(self, '_zone_method_form', None)
        if field_id in ZONE_FIELDS:
            return getattr(self, '_zone_form', None)
        forms = getattr(self, '_face_forms', {})
        for prefix in _FACE_PREFIXES:
            if field_id.startswith(prefix):
                return forms.get(field_id[len(prefix):])
        return None

    def field_forms(self):
        forms = tuple(getattr(self, '_face_forms', {}).values())
        grading = getattr(self, '_grading_form', None)
        zone = tuple(form for form in (
            getattr(self, '_zone_method_form', None),
            getattr(self, '_zone_form', None)) if form is not None)
        return forms + zone + ((grading,) if grading is not None else ())

    # -- which sizing the run reads ------------------------------------------ #

    #: DP-579. The field whose value decides which of the two sizings apply.
    SIZING_MODE = 'meshing.base_grid.sizing_mode'
    #: DP-580 (field audit 0924 snappy-front D7). What sizes the one derived
    #: box, and is not read once the blocks are written by hand. The
    #: bounding Hex6 still keeps its volume out of ``geometry{}``. Scale is
    #: the other way round: read only for the blocks written by hand
    #: (`SCALE`).
    DERIVED_BOX_FIELDS = (
        'meshing.base_grid.sizing_mode', 'meshing.base_grid.target_cell_size',
        'meshing.base_grid.cells.x', 'meshing.base_grid.cells.y',
        'meshing.base_grid.cells.z', 'meshing.base_grid.grading.x',
        'meshing.base_grid.grading.y', 'meshing.base_grid.grading.z',
        'meshing.base_grid.grading_fine.x', 'meshing.base_grid.grading_fine.y',
        'meshing.base_grid.grading_fine.z',
        'meshing.base_grid.standoff', *ZONE_FIELDS)

    #: Plan 37 #9. blockMeshDict's ``scale``. The one block around the
    #: geometry is held at 1 by the writer (`CaseBuilder._block_scale`): its
    #: vertices are already metres, and a factor moved the block off the
    #: geometry, which is never scaled, so Scale is off in that mode with the
    #: reason, the way the Gmsh import scaling is (DP-631). Vertices written
    #: by hand are typed in the user's unit, and Scale converts them
    #: (`CaseBuilder.authored_scale`), so it is on in that mode and its own
    #: row label says what it does there (the column carries no paragraphs).
    SCALE = 'meshing.base_grid.scale'
    SCALE_REASON = (
        'Held at 1 for the one block around the geometry. The geometry is put '
        'in metres when it is imported, and the block is written in metres '
        'around it; a factor here moved and resized the block off the '
        'geometry. To mesh a part drawn in another unit, re-import it with '
        'that unit. Scale applies to blocks you write yourself.')
    SCALE_IGNORED = 'This case saved a Scale of {value}; it is not applied.'
    SCALE_LABEL = 'Scale × typed vertices'
    SCALE_APPLIES = (
        'Scale multiplies the vertices you typed: blockMesh builds every '
        'vertex times Scale, in metres. Typed in millimetres, set it to '
        '0.001.')

    def scale_reason(self, stored) -> str:
        """Why Scale is off, naming an old project's value once it differs."""
        reason = self.tr(self.SCALE_REASON)
        try:
            ignored = stored not in (None, '') and float(stored) != 1.0
        except (TypeError, ValueError):
            ignored = True
        if ignored:
            reason += ' ' + self.tr(self.SCALE_IGNORED).format(value=stored)
        return reason

    # -- the six faces' fold (Plan 40 UXD9, #41) ----------------------------- #

    #: What an unset face purpose is called. The stored word stays
    #: ``unclassified``; the reader sees what it means.
    NOT_SET = 'Not set'

    def _on_faces_fold_touched(self, _checked=False) -> None:
        if not self._applying_fold:
            self._faces_touched = True

    def faces_set(self) -> list:
        """The faces that carry a name or a purpose, by their schema key."""
        found = []
        for key, _label, _side in FACES:
            name = self._editors.get('meshing.base_grid.boundary_names.' + key)
            purpose = self._editors.get(
                'meshing.base_grid.boundary_categories.' + key)
            named = name is not None and str(name.value() or '').strip()
            chosen = (purpose is not None
                      and str(purpose.value() or '') not in ('', 'unclassified'))
            if named or chosen:
                found.append(key)
        return found

    def faces_unnamed(self) -> list:
        """The faces given a purpose but no name, which cannot be written."""
        found = []
        for key, _label, _side in FACES:
            name = self._editors.get('meshing.base_grid.boundary_names.' + key)
            purpose = self._editors.get(
                'meshing.base_grid.boundary_categories.' + key)
            named = name is not None and str(name.value() or '').strip()
            chosen = (purpose is not None
                      and str(purpose.value() or '') not in ('', 'unclassified'))
            if chosen and not named:
                found.append(key)
        return found

    def _say_written_names(self) -> None:
        """DP-9033. A name OpenFOAM cannot take is written changed: its own
        box says as what, while it goes on holding what was typed."""
        editors = {key: self._editors.get(
            'meshing.base_grid.boundary_names.' + key)
            for key, _label, _side in FACES}
        typed = {key: str(editor.value() or '').strip()
                 for key, editor in editors.items() if editor is not None}
        written = written_names(typed.values())
        for key, name in typed.items():
            box = editors[key]._editor                      # noqa: SLF001
            if not hasattr(self, '_name_tips'):
                self._name_tips = {}
            plain = self._name_tips.setdefault(key, box.toolTip())
            changed = name and written[name] != name
            box.setToolTip(
                self.tr('The mesh writes this name as {0}.').format(
                    written[name]) if changed else plain)

    def sync_faces_fold(self, *, reposition: bool = True) -> None:
        """Relabel the unset purposes and say on the fold how many faces
        are set and how many cannot be written yet."""
        self._say_written_names()
        for key, _label, _side in FACES:
            editor = self._editors.get(
                'meshing.base_grid.boundary_categories.' + key)
            combo = getattr(editor, 'editor', None)
            if combo is None or not hasattr(combo, 'findData'):
                continue
            index = combo.findData('unclassified')
            if index >= 0:
                combo.setItemText(index, self.tr(self.NOT_SET))
        fold = getattr(self, '_faces_fold', None)
        if fold is None:
            return
        count = len(self.faces_set())
        unnamed = len(self.faces_unnamed())
        if unnamed:
            # Plan 44 MF27. The fold stays closed, so a face that cannot be
            # written is said on its title.
            text = (self.tr('Background faces (%d of %d set, %d need a name)')
                    % (count, len(FACES), unnamed))
        elif count:
            text = (self.tr('Background faces (%d of %d set)')
                    % (count, len(FACES)))
        else:
            text = self.tr('Background faces (not set)')
        fold.setText(text)
        if reposition and not self._faces_touched:
            # Plan 44 MF27. The six faces are 616 px, more than the whole
            # 491 px a 300 px sheet scrolls, so the fold no longer opens by
            # itself: its title says how many faces are set and how many
            # still need a name. The reader's own press is kept.
            self._applying_fold = True
            try:
                fold.setChecked(False)
            finally:
                self._applying_fold = False
        self._faces_box.setVisible(
            not self.authoring_is_chosen() and fold.isChecked())

    # -- the box around the geometry, chosen by name (Plan 43 D1) ---------- #

    HEX6 = 'meshing.base_grid.bounding_hex6'

    def _geometry_rows(self) -> dict:
        try:
            geometry = (self._client.configuration() or {}).get('geometry')
        except Exception:                                    # noqa: BLE001
            geometry = None
        return {str(key): dict(row) for key, row in (geometry or {}).items()
                if isinstance(row, dict)}

    @staticmethod
    def _id_value(key):
        text = str(key)
        return int(text) if text.isdigit() else text

    def _stored_hex6(self):
        """The id the case holds, or None; ids are compared as strings."""
        pending = getattr(self, '_pending', None) or {}
        if self.HEX6 in pending:
            value = pending[self.HEX6]
        else:
            try:
                value = self._client.field_values((self.HEX6,)).get(self.HEX6)
            except Exception:                                # noqa: BLE001
                value = None
        text = '' if value is None else str(value).strip()
        return None if text in ('', 'None') else text

    def hex6_choices(self, selected=None) -> list:
        """Every Hex6 volume by name, the derived box, and a stale id kept."""
        rows = self._geometry_rows()

        def shape(row):
            value = row.get('shape')
            return str(getattr(value, 'value', value))

        options = [(self.tr('None — use the geometry bounds'), None,
                    self.tr('The block is derived from the geometry and the '
                            'standoff'), True)]
        hex6 = sorted(((key, row) for key, row in rows.items()
                       if shape(row) == 'hex6'),
                      key=lambda item: (not item[0].isdigit(),
                                        int(item[0]) if item[0].isdigit() else 0,
                                        item[0]))
        for key, row in hex6:
            name = str(row.get('name') or '').strip() or self.tr(
                'Hex6 {0}').format(key)
            options.append((name, self._id_value(key),
                            self.tr('Hex6 volume'), True))
        chosen = self._stored_hex6() if selected is None else selected
        if chosen not in (None, '') and str(chosen) not in {k for k, _ in hex6}:
            row = rows.get(str(chosen))
            what = (self.tr('names no geometry row') if row is None
                    else self.tr('is not a Hex6 volume'))
            options.append((self.tr('Geometry {0} ({1})').format(chosen, what),
                            self._id_value(chosen), what, True))
        return options

    def field_choices(self, field_id: str):
        if field_id == self.HEX6:
            return self.hex6_choices()
        return None

    def hex6_note(self) -> str:
        """The legacy "Hex6 not found" sentence, for a stored id that fails."""
        stored = self._stored_hex6()
        if stored is None:
            return ''
        rows = self._geometry_rows()
        row = rows.get(stored)
        value = None if row is None else row.get('shape')
        if row is not None and str(getattr(value, 'value', value)) == 'hex6':
            return ''
        if row is None:
            return self.tr(
                'There is no Hex6 with id {0}. Choose a Hex6 volume by name, '
                'or None to use the geometry bounds.').format(stored)
        return self.tr(
            'Geometry {0} ({1}) is not a Hex6 volume. Choose a Hex6 volume '
            'by name, or None to use the geometry bounds.').format(
                stored, row.get('name') or stored)

    def sync_hex6_choices(self) -> None:
        """Re-offer the Hex6 volumes after the geometry rows change."""
        editor = getattr(self, '_editors', {}).get(self.HEX6)
        combo = getattr(editor, 'editor', None)
        if combo is not None and hasattr(combo, 'itemData'):
            current = editor.value()
            options = self.hex6_choices('' if current is None else current)
            blocked = combo.blockSignals(True)
            try:
                combo.clear()
                for label, value, status, enabled in options:
                    combo.addItem(label, value)
                    combo.setItemData(combo.count() - 1,
                                      f'{status}; stable ID: {value}',
                                      Qt.ItemDataRole.ToolTipRole)
                self._select_hex6(combo, current)
            finally:
                combo.blockSignals(blocked)
        self._say_notes()

    def _say_notes(self) -> None:
        """What was set here and is not made as set: the Hex6 that is gone,
        and (DP-8550) the names the mesh writes differently, which stood only
        in the tip of a label that is not on screen."""
        note = getattr(self, '_hex6_note', None)
        if note is None:
            return
        said = [self.hex6_note()]
        said += [text for text in self.warningTexts()
                 if text.startswith(THE_MESH_WRITES)]
        text = '\n'.join(each for each in said if each)
        note.setText(display_unit.in_text(text))
        note.setVisible(bool(text))

    def _set_warnings(self, warnings) -> None:
        super()._set_warnings(warnings)
        self._say_notes()

    def _select_hex6(self, combo, value) -> None:
        index = 0
        if value is not None:
            for position in range(combo.count()):
                if str(combo.itemData(position)) == str(value):
                    index = position
                    break
        combo.setCurrentIndex(index)

    def reload_values(self) -> None:
        super().reload_values()
        editor = getattr(self, '_editors', {}).get(self.HEX6)
        if editor is not None:
            self._select_stored_hex6(editor)
        self.sync_hex6_choices()
        self.sync_faces_fold()
        self._zone_custom = False
        # DP-580. The shared rule judged the clauses from the saved values
        # only; the hand-written-blocks choice is this page's, so it is
        # applied again over it.
        self._refresh_sizing_rows()
        self.refresh_estimate()

    def _on_field_changed(self, field_id: str, value) -> None:
        super()._on_field_changed(field_id, value)
        if field_id.startswith(_FACE_PREFIXES):
            self.sync_faces_fold(reposition=False)
        if field_id == self.SCALE:
            self._say_typed_unit()
        if field_id in (self.SIZING_MODE, ZONE_METHOD) \
                or field_id.startswith(ZONE + 'axes.'):
            self._refresh_sizing_rows()
        if (field_id == self.SIZING_MODE
                and str(getattr(value, 'value', value)) == 'counts'
                and getattr(self, '_advancedHeader', None) is not None):
            # DP-9125. The three counts are Advanced rows: choosing counts
            # opens them, or nothing to type appears where it was chosen.
            self._advancedHeader.setChecked(True)
        if field_id == ZONE_METHOD:
            self._refresh_grading_report()
        elif field_id in ZONE_GROWTHS:
            self.sync_zone()
        if field_id in GRADING_FIELDS or field_id == self.SIZING_MODE \
                or field_id.startswith('meshing.base_grid.cells.'):
            self._refresh_grading_report()
        if field_id in self.DERIVED_BOX_FIELDS or field_id == self.HEX6:
            self.refresh_estimate()

    def _select_stored_hex6(self, editor) -> None:
        """Show the stored id by its name (the editor matched ints only)."""
        stored = self._stored_hex6()
        combo = editor.editor
        blocked = combo.blockSignals(True)
        try:
            self._select_hex6(combo, stored)
        finally:
            combo.blockSignals(blocked)

    def refresh_derived(self) -> None:
        """Re-judge the sizing rows and the estimate against the edits.

        DP-1222. `refresh_keeping_edits` puts the typed values back after the
        re-read and then applies the shared applicability rule, which knows
        nothing of this page's hand-written-blocks choice (DP-580) and judges
        a typed sizing mode as if it were not typed; and the estimate it had
        just drawn was the stored sizing's. Both are this page's to redo.
        """
        if getattr(self, '_editors', None):
            self._refresh_sizing_rows()
            self._refresh_grading_report()
        super().refresh_derived()
        self.sync_hex6_choices()
        self.sync_faces_fold()

    def refresh_estimate(self):
        """Plan 37 #7: say what the background will hold, edits included."""
        from foammesh.view.workflow_controls.effective_values import (
            base_grid_edited_on)
        base_grid_edited_on(self)
        if getattr(self, '_estimate_held', False):
            return None
        found = background_estimate_label.show(
            getattr(self, '_estimate_label', None), self._client,
            getattr(self, '_pending', None))
        self._say_zone_auto(found)
        self.draw_zone()
        self.draw_grid()
        return found

    def _say_zone_auto(self, found) -> None:
        """Put the number in the brackets of *Auto* (Plan 58)."""
        from foammesh.core import display_unit
        from foammesh.core.mesh import fine_zone
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)

        if not self._zone_in_force():
            if getattr(self, '_zone_said', False):
                self._zone_said = False
                self._apply_effective_values()
            self._say_auto_cell(found)
            return
        self._zone_said = True
        bounds = model_bounds()
        fitted = None if bounds is None else fine_zone.fitted_bounds(bounds)
        for index, field_id in enumerate(ZONE_BOUNDS):
            editor = self._editors.get(field_id)
            if editor is not None:
                editor.set_effective(
                    None if fitted is None else display_unit.significant(
                        display_unit.to_display(fitted[index]), 4))
        level = (None if found is None else found.level
                 or (fine_zone.AUTO_BAND_LEVELS if found.largest_cell else 0))
        editor = self._editors.get(ZONE + 'levels')
        if editor is not None:
            editor.set_effective(None if level is None else str(level))
        self._say_auto_cell(found)

    def _say_auto_cell(self, found) -> None:
        """DP-8382. What Auto comes to for the grid as it is being edited."""
        from foammesh.view.workflow_controls.effective_values import (
            BASE_CELL, length_words)

        editor = self._editors.get(BASE_CELL)
        cell = None if found is None else found.auto_cell
        if editor is not None and cell:
            editor.set_effective(length_words(cell))

    def _refresh_sizing_rows(self) -> None:
        """Judge the page's clauses against the mode as it is being edited.

        DP-579 (field audit 0924 snappy-front D6). The counts and the target
        size declare which sizing mode reads them, and the shared rule takes
        the unread set away -- but only from the saved value, so switching
        the mode left the old set on screen, and editable, until Update. The
        pending mode is what the next Update writes, so it is what decides
        here; a value typed into a set the mode has just put out of reach is
        dropped from the patch rather than written behind the user.
        """
        editors = getattr(self, '_editors', None) or {}
        if not editors:
            return
        values, titles = condition_context(self._client, editors)
        values.update(self._pending)
        custom = self.authoring_is_chosen()
        # Plan 58. The method places the target cell size, so with counts it
        # is not read and the ratios still are.
        mode = values.get(self.SIZING_MODE)
        zone = values.get(ZONE_METHOD)
        zoned = (str(getattr(mode, 'value', mode)) == 'target_size'
                 and str(getattr(zone, 'value', zone) or 'none') != 'none')
        inactive: dict[str, str] = {}
        for field_id, editor in editors.items():
            verdict = applicability.evaluate(
                getattr(editor.descriptor, 'applies_when', ()) or (),
                values, titles=titles)
            applies, reason = verdict.applies, verdict.reason
            if custom and field_id in self.DERIVED_BOX_FIELDS:
                applies, reason = False, self.tr(
                    'This sizes the one block around the geometry. The '
                    'blocks written by hand carry their own cell counts and '
                    'grading, so the run will not read it.')
            if zoned and field_id in GRADING_FIELDS and applies:
                applies, reason = False, self.tr(
                    'The fine zone says how the cells grow, so this ratio '
                    'is not used. Set Cells outside to Automatic to use it.')
            if field_id == self.SCALE and not custom:
                applies, reason = False, self.scale_reason(
                    self._stored_scale(editor))
            editor.setApplicability(applies, reason)
            if field_id == self.SCALE and applies:
                editor.label.setText(self.tr(self.SCALE_LABEL))
                editor._editor.setToolTip(self.tr(self.SCALE_APPLIES))
                editor.label.setToolTip(self.tr(self.SCALE_APPLIES))
                editor._editor.setAccessibleDescription(
                    self.tr(self.SCALE_APPLIES))
            if not applies:
                inactive[field_id] = reason
                self._pending.pop(field_id, None)
        self._inactive_fields = inactive
        self._say_typed_unit()
        # The rows just judged decide whether the Grading card has anything
        # to show (MF14 B12), so the card is judged after them, not before:
        # back on the one block its rows apply again and the card returns.
        self.sync_zone()
        self.sync_grading_box()
        if getattr(self, '_expert', None) is not None:
            # DP-8238. Judged before Scale went: an empty frame stood there.
            self._update_expert_chrome()

    def _stored_scale(self, editor):
        """The Scale this case saved, or ``None`` when it cannot be read."""
        try:
            return self._client.field_values((self.SCALE,))[self.SCALE]
        except Exception:                                    # noqa: BLE001
            value = getattr(editor, 'value', None)
            return value() if callable(value) else None

    def _say_typed_unit(self) -> None:
        """DP-8121. The hand-written places name the unit the Scale gives."""
        panels = [panel for panel in (getattr(self, 'vertex_panel', None),
                                      getattr(self, 'edge_panel', None))
                  if panel is not None]
        if not panels:
            return
        scale = self._pending.get(self.SCALE) if self.SCALE in self._pending \
            else self._stored_scale(self._editors.get(self.SCALE))
        for panel in panels:
            panel.say_unit(display_unit.typed_unit(scale))

    # -- the authored multi-block topology --------------------------------- #

    def _say_no_blocks(self) -> None:
        """DP-9330. Without a block the run makes the automatic box."""
        label = getattr(self, '_no_blocks', None)
        if label is not None:
            # With vertices written, the warning above says it (DP-9109).
            vertices = getattr(self, 'vertex_panel', None)
            label.setVisible(self.authoring_is_chosen()
                             and not self.block_panel.rows()
                             and not (vertices and vertices.rows()))

    def _build_authoring(self, layout) -> None:
        """The five collections blockMesh reads, as five sections of the page.

        They used to live inside a checkable group box, under a five-sentence
        hint, with two more paragraphs between the tables. The group box is
        the mode choice above now, so each collection is a section in its own
        right and says what it is by its own title.
        """
        self._noBlockNote = QLabel(self.tr(
            'No block is written yet, so the run makes the one block around '
            'the geometry.'), self)
        self._noBlockNote.setObjectName('baseGridNoBlockNote')
        self._noBlockNote.setWordWrap(True)
        self._noBlockNote.setProperty('foammeshStatus', 'warning')
        self._noBlockNote.setVisible(False)
        layout.addWidget(self._noBlockNote)
        self.vertex_panel = TypedLengthPanel(
            self._client, 'base_grid.vertices', self.tr('Vertices'),
            columns=self.VERTEX_COLUMNS, parent=self)
        layout.addWidget(self.vertex_panel)

        self.block_panel = BlockPanel(
            self._client, 'base_grid.blocks', self.tr('Blocks'),
            columns=self.BLOCK_COLUMNS, parent=self)
        layout.addWidget(self.block_panel)
        self._no_blocks = QLabel(self.tr(
            'No block yet. Without one the mesh starts from the automatic '
            'box.'), self)
        self._no_blocks.setObjectName('baseGridNoBlocks')
        self._no_blocks.setWordWrap(True)
        self._no_blocks.hide()
        layout.addWidget(self._no_blocks)
        self.block_panel.childrenChanged.connect(self._say_no_blocks)

        self.edge_panel = TypedLengthPanel(
            self._client, 'base_grid.edges', self.tr('Curved edges'),
            columns=self.EDGE_COLUMNS, parent=self)
        self.edge_panel.setToolTip(self.tr(
            'Bends the straight line between two vertices, so the block '
            'follows a real curve instead of chording it. An arc takes one '
            'point it passes through; the spline kinds take a list.'))
        layout.addWidget(self.edge_panel)

        self.patch_panel = ChildControlPanel(
            self._client, 'base_grid.patches', self.tr('Patches'),
            columns=self.PATCH_COLUMNS, parent=self)
        layout.addWidget(self.patch_panel)

        self.merge_panel = MergePanel(
            self._client, 'base_grid.merge_pairs', self.tr('Merge pairs'),
            columns=self.MERGE_COLUMNS, parent=self,
            choice_sources={'master': self._patch_choices,
                            'slave': self._patch_choices})
        self.merge_panel.setToolTip(self.tr(
            'Fuses two patches into one internal interface, so blocks meshed '
            'separately become one region. Both patches leave the delivered '
            'boundary.'))
        layout.addWidget(self.merge_panel)

        for panel in self.authoring_panels():
            panel.childrenChanged.connect(self.refresh_keeping_edits)
        self.block_panel.childrenChanged.connect(self._say_no_block)
        self.vertex_panel.childrenChanged.connect(self._say_no_block)
        self._say_typed_unit()

    def authoring_panels(self) -> tuple:
        """The five collection panels, in the order blockMesh reads them."""
        return tuple(
            panel for panel in
            (getattr(self, name, None) for name in
             ('vertex_panel', 'block_panel', 'edge_panel', 'patch_panel',
              'merge_panel'))
            if panel is not None)

    def sync_authoring(self) -> None:
        """Choose the authored mesh when a project already has rows in it.

        Opt-in must not mean hidden: a saved project that authored a topology
        would otherwise open on a page showing the derived-box controls that
        its own blocks have overridden. The choice is only ever moved towards
        what the case holds, so a reader who picked a mode keeps it.
        """
        if getattr(self, '_custom', None) is None:
            return
        written = any(panel.rows() for panel in self.authoring_panels())
        case = getattr(self._client, 'case_id', None)
        if case != getattr(self, '_authoring_case', None):
            # DP-9109. The window keeps this page from project to project:
            # the next one does not take the choice of the last.
            self._authoring_case = case
            (self._custom if written else self._automatic).setChecked(True)
        elif written:
            self._custom.setChecked(True)
        self._apply_mode()

    def _say_no_block(self) -> None:
        """DP-9109. Vertices written and no block: the run still makes the
        one box. With nothing written the page adds no sentence."""
        self._say_no_blocks()
        note = getattr(self, '_noBlockNote', None)
        if note is None:
            return
        panel = getattr(self, 'block_panel', None)
        written = getattr(self, 'vertex_panel', None)
        note.setVisible(self.authoring_is_chosen()
                        and written is not None and bool(written.rows())
                        and panel is not None and not panel.rows())

    def _patch_choices(self) -> list:
        """The authored patch names a merge pair may name.

        ``mergePatchPairs`` takes patch names, and a name that matches no
        patch is a merge blockMesh never performs. The rows exist in the table
        above, so the field is a picker over them rather than the name typed
        a second time.
        """
        panel = getattr(self, 'patch_panel', None)
        if panel is None:
            return []
        return [(str(row.get('name') or ''), str(row.get('name') or ''),
                 self.tr('Authored background patch'), True)
                for row in panel.rows()
                if str(row.get('name') or '').strip()]

    def refresh(self) -> None:
        super().refresh()
        self.sync_authoring()
        self.refresh_estimate()
        card = getattr(self, 'sizing_card', None)
        if card is not None:
            card.refresh()


class TypedLengthPanel(ChildControlPanel):
    """Places written by hand, in the unit the mesh's Scale gives (DP-8121).

    DP-9072: the vertices stand under their numbers, which blocks, edges and
    faces name them by.

    They named no unit. The numbers stay as typed: blockMesh scales them.
    """

    LENGTHS = ('x', 'y', 'z', 'points')
    typed_unit = 'm'

    def refresh(self) -> None:
        super().refresh()
        if self.collection_id == 'base_grid.vertices':
            header = self.table.verticalHeader()
            self.table.setVerticalHeaderLabels(
                [str(row) for row in range(self.table.rowCount())])
            header.setVisible(self.table.rowCount() > 0)

    def _heading(self, name: str, full: bool = False) -> str:
        text = super()._heading(name, full)
        return f'{text} ({self.typed_unit})' if name in self.LENGTHS else text

    def _build_field_editor(self, key, descriptor):
        editor = super()._build_field_editor(key, descriptor)
        self._name_unit(key, editor)
        return editor

    def _name_unit(self, key, editor) -> None:
        if key in self.LENGTHS:
            editor.unit_label.setText(self.typed_unit)

    def say_unit(self, unit: str) -> None:
        if unit == self.typed_unit:
            return
        self.typed_unit = unit
        for key, editor in self._editors.items():
            self._name_unit(key, editor)
        self._on_display_unit()


class MergePanel(ChildControlPanel):
    """The merge pairs. DP-9086: a new pair starts on two different patches."""

    def fresh_value(self, key, descriptor):
        if key in ('master', 'slave'):
            names = [value for _label, value, *_rest
                     in self._choices.get(key) or ()]
            index = 0 if key == 'master' else 1
            if len(names) > index:
                return names[index]
            return ''
        return super().fresh_value(key, descriptor)


class BlockPanel(ChildControlPanel):
    """The block table, whose editor keeps each direction's two authorities apart.

    Plan 37 UF12. A direction is either a side and a ratio -- and then the
    text beside them is what they write, regenerated as they change -- or a
    Custom profile, and then the text is the grading, written as typed.
    Typing in the text while a side is chosen is a request for the text, so
    the side falls back to Custom profile rather than the text being thrown
    away on the next change of ratio.

    Start and End follow the block's own vertex order, which is not the
    world's: each side says which vertex the direction starts from and which
    it runs toward, read off the vertices typed above it.
    """

    #: blockMesh hex order: local X runs 0 -> 1, Y 0 -> 3, Z 0 -> 4.
    AXIS_ENDS = {'X': (0, 1), 'Y': (0, 3), 'Z': (0, 4)}

    def __init__(self, facade_client, collection_id: str, title: str,
                 *args, **kwargs):
        self._directions = {axis: QLabel() for axis in 'XYZ'}
        for axis, label in self._directions.items():
            label.setWordWrap(True)
            label.setObjectName(f'blockGradingDirection{axis}')
        annotations = dict(kwargs.pop('annotations', None) or {})
        annotations.update({f'grading_{axis.lower()}_fine': label
                            for axis, label in self._directions.items()})
        super().__init__(facade_client, collection_id, title, *args,
                         annotations=annotations, **kwargs)
        self._syncing = False
        for axis in 'xyz':
            for key in (f'grading_{axis}_fine', f'grading_{axis}_ratio'):
                editor = self.editor(key)
                if editor is not None:
                    editor.valueChanged.connect(
                        lambda *_a, a=axis: self.regenerate(a))
            text = self.editor(f'grading_{axis}')
            if text is not None:
                text.valueChanged.connect(
                    lambda *_a, a=axis: self._text_typed(a))
        vertices = self.editor('vertices')
        if vertices is not None:
            vertices.valueChanged.connect(lambda *_a: self.describe_directions())
        self.describe_directions()

    @staticmethod
    def _plain(value):
        return str(getattr(value, 'value', value) or '')

    def regenerate(self, axis: str) -> None:
        """Write the side and ratio of one direction into its text."""
        fine = self._plain(self.editor(f'grading_{axis}_fine').value())
        ratio_editor = self.editor(f'grading_{axis}_ratio')
        custom = fine not in background_mesh.FINE_PRESETS
        ratio_editor.editor.setEnabled(not custom)
        if custom:
            return
        try:
            # Shown the way a profile is typed, without the outer brackets
            # the dictionary puts round one direction's segments.
            text = background_mesh.preset_text(fine, ratio_editor.value())
        except (background_mesh.BackgroundMeshError, TypeError, ValueError):
            return
        self._syncing = True
        try:
            self.editor(f'grading_{axis}').set_value(text)
        finally:
            self._syncing = False

    def _text_typed(self, axis: str) -> None:
        if self._syncing:
            return
        fine = self.editor(f'grading_{axis}_fine')
        if self._plain(fine.value()) in background_mesh.FINE_PRESETS:
            fine.set_value(background_mesh.FINE_CUSTOM_PROFILE)
            self.editor(f'grading_{axis}_ratio').editor.setEnabled(False)

    def describe_directions(self) -> None:
        """Say where Start is for this block, from the vertices typed."""
        editor = self.editor('vertices')
        texts = self.directionDescriptions(
            str(editor.value() if editor is not None else ''))
        for axis, text in texts.items():
            self._directions[axis].setText(text)

    @classmethod
    def directionDescriptions(cls, vertices: str) -> dict:
        """Where each local direction starts and ends, for the typed vertices.

        The sentences the three labels under the grading boxes carry
        (Plan 48 PA5: one text, for the window and for the local API).
        """
        from PySide6.QtCore import QCoreApplication
        translate = lambda text: QCoreApplication.translate(  # noqa: E731
            'BlockPanel', text)
        numbers = str(vertices or '').split()
        texts = {}
        for axis, (first, last) in cls.AXIS_ENDS.items():
            if len(numbers) == 8:
                texts[axis] = translate(
                    'Local {0} runs from vertex {1} (Start) toward vertex {2} '
                    '(End), in this block\'s own vertex order.').format(
                        axis, numbers[first], numbers[last])
            else:
                texts[axis] = translate(
                    'Local {0} runs from the first vertex listed (Start) '
                    'toward the {1} (End).').format(
                        axis, {'X': 'second', 'Y': 'fourth',
                               'Z': 'fifth'}[axis])
        return texts

    @classmethod
    def gradingFields(cls, axis: str, fine=None, ratio=None,
                      text=None) -> dict:
        """The block fields one direction's grading writes.

        The widget's rule (Plan 37 UF12): a side (Start, End, Centre, Both
        edges) with a ratio *regenerates* the text beside them; Custom
        profile keeps the typed text and leaves the ratio alone. Returns the
        ``grading_<axis>_fine`` / ``_ratio`` / ``grading_<axis>`` values to
        store, or raises ``ValueError`` with the refusal the widget would
        not even let through.
        """
        axis = str(axis).lower()
        if axis not in ('x', 'y', 'z'):
            raise ValueError('axis is x, y or z')
        values = {}
        if fine is not None:
            fine = str(getattr(fine, 'value', fine))
            values[f'grading_{axis}_fine'] = fine
        if ratio is not None:
            values[f'grading_{axis}_ratio'] = ratio
        if text is not None:
            values[f'grading_{axis}'] = str(text)
        side = values.get(f'grading_{axis}_fine')
        if side in background_mesh.FINE_PRESETS:
            if ratio is None:
                raise ValueError('a side needs its ratio (never below 1)')
            try:
                values[f'grading_{axis}'] = background_mesh.preset_text(
                    side, ratio)
            except (background_mesh.BackgroundMeshError, TypeError,
                    ValueError) as error:
                raise ValueError(str(error)) from error
        elif side is None and text is not None:
            # Typing in the text while a side is chosen is a request for the
            # text: the side falls back to Custom profile.
            values[f'grading_{axis}_fine'] = background_mesh.FINE_CUSTOM_PROFILE
        return values

    def _load_selected(self) -> None:
        super()._load_selected()
        self._after_load()

    def editor_dialog(self):
        # Reached by Add and by Edit after the values are set, both of which
        # set them with signals blocked.
        self._after_load()
        return super().editor_dialog()

    def _after_load(self) -> None:
        """Values are loaded with signals blocked; bring the extras along."""
        self.describe_directions()
        for axis in 'xyz':
            fine = self.editor(f'grading_{axis}_fine')
            ratio = self.editor(f'grading_{axis}_ratio')
            if fine is not None and ratio is not None:
                ratio.editor.setEnabled(
                    self._plain(fine.value()) in background_mesh.FINE_PRESETS)
