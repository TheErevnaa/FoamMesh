"""The Automatic Sizing card: one widget, both routes (Plan 41 GN25c, 4.8.2).

It sits at the top of the Castellation page on the snappy route and at the top
of the Sizing row on the Gmsh route. It runs the shared field
(``sizing.field.compute``), shows what the field says before any mesh exists
(the colour map in the viewport through the overlay layout, the size
histogram, the estimate with its RAM), applies the proposals to the controls
that are empty or still the field's, and, on the snappy route, offers the
conformity map and the opt-in Refine to field pass. A proposal never replaces
a value the user typed.
"""
from __future__ import annotations

import asyncio

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox, QFormLayout, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.core.quantities import count_text, names_text, names_tip
from foammesh.view.engine_context import (
    GMSH, SNAPPY, WHEN_GMSH, WHEN_SNAPPY, engine_holds)
from foammesh.core.sizing.tool_setup import SETUP_ACTION
from foammesh.view.facade_client import query, submit
from foammesh.view.sizing.case_watch import CaseWatch, page_left
from foammesh.view.widgets.enable_in_place import enable_in_place
from foammesh.view.widgets.folder_header import FolderHeader
from foammesh.view.widgets.link_button import as_link, link_row
from foammesh.view.workflow_controls.field_widgets import FieldEditor
from foammesh.view.workflow_controls.list_edits import told
from foammesh.view.workflow_controls.typed_edits import TypedOverStored
from foammesh.view.widgets.info_hint import InfoHint, with_hint

#: The cells across a body the flow goes round. Gmsh's own field has no
#: option for it, so it is on the card of both meshers.
ACROSS_BODY = 'sizing.field.cells_across_body'
#: Field ids of the card's inputs, in the order they are drawn. The feature
#: angle is the project's own (shown as text); anisotropic is Gmsh-only.
INPUT_FIELDS = ('sizing.field.minimum_size', 'sizing.field.bulk_size',
                'sizing.field.maximum_size', 'sizing.field.gradation',
                'sizing.field.nodes_per_two_pi',
                'sizing.field.nodes_per_gap', ACROSS_BODY,
                'sizing.field.smoothing')
GMSH_ONLY_FIELDS = ('sizing.field.anisotropic',
                    'sizing.field.use_as_background')


def length_text(metres: float) -> str:
    try:
        return display_unit.format_length(float(metres))
    except Exception:                                        # noqa: BLE001
        return f'{float(metres):.4g} m'


class SizeHistogram(QWidget):
    """The field's sizes at the surfaces, on a log axis (O10)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('sizeFieldHistogram')
        self.setMinimumSize(220, 90)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Preferred)
        self.setAccessibleName('Size field histogram')
        self._edges: list = []
        self._counts: list = []

    def setDistribution(self, histogram: dict) -> None:
        self._edges = [float(e) for e in (histogram or {}).get('edges') or ()]
        self._counts = [int(c) for c in (histogram or {}).get('counts') or ()]
        low = length_text(self._edges[0]) if self._edges else ''
        high = length_text(self._edges[-1]) if self._edges else ''
        self.setToolTip('Field size at the surfaces, log scale: '
                        f'{low} to {high}' if self._edges else '')
        self.update()

    def edges(self) -> list:
        return list(self._edges)

    def counts(self) -> list:
        return list(self._counts)

    def paintEvent(self, event):                             # noqa: N802
        with QPainter(self) as painter:
            text = self.palette().windowText().color()
            painter.setPen(QPen(text))
            if not self._counts or len(self._edges) < 2:
                painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                                 self.tr('No field computed'))
                return
            label = float(self.fontMetrics().height() + 2)
            area = QRectF(4.0, 4.0, self.width() - 8.0,
                          self.height() - 8.0 - label)
            tallest = max(self._counts) or 1
            count = len(self._counts)
            width = area.width() / count
            bar = QColor(self.palette().highlight().color())
            for index, value in enumerate(self._counts):
                if value <= 0:
                    continue
                height = max(1.0, value / tallest * area.height())
                painter.fillRect(QRectF(area.left() + index * width + 0.5,
                                        area.bottom() - height,
                                        max(1.0, width - 1.0), height), bar)
            painter.drawLine(int(area.left()), int(area.bottom()),
                             int(area.right()), int(area.bottom()))
            labels = QRectF(area.left(), area.bottom() + 2, area.width(), label)
            painter.drawText(labels, Qt.AlignmentFlag.AlignLeft,
                             length_text(self._edges[0]))
            painter.drawText(labels, Qt.AlignmentFlag.AlignRight,
                             length_text(self._edges[-1]))


def _label(name: str, parent, wrap=True) -> QLabel:
    label = QLabel(parent)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


class AutomaticSizingCard(TypedOverStored, QFrame):
    """Compute, preview, apply: the shared card."""

    applied = Signal()
    computed = Signal()
    #: M-20. The Gmsh route's settings live in the Automatic mesh size row of
    #: the Size fields table; the card asks the page to show that row.
    rowOpenRequested = Signal(str)
    #: DP-7245. A value typed here waits like one typed on the page: the page
    #: adopts the card (`EngineTaskPage.adoptPanel`) and counts, saves and
    #: reverts it with its own.
    dirtyChanged = Signal(bool)

    def __init__(self, client, engine: str = 'snappy', parent=None, *,
                 overlay_factory=None):
        super().__init__(parent)
        self._client = client
        self.engine = GMSH if str(engine).lower().startswith(GMSH) \
            else SNAPPY
        self._overlay_factory = overlay_factory
        self._overlay = None
        self._summary: dict = {}
        self._reading_preview = False
        self._outcome, self._outcome_at = '', None      # DP-8092
        self._summary_key = None
        self._not_computed = ''
        self._state = 'none'
        self._computing = False                         # DP-8277
        self.setObjectName('automaticSizingCard')
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setAccessibleName('Automatic sizing')

        outer = QVBoxLayout(self)
        title = _label('automaticSizingTitle', self, wrap=False)
        title.setText(self.tr('Automatic sizing'))
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        outer.addWidget(title)
        # Said once, to a reader who asks: on the title, not as a paragraph.
        title.setToolTip(self.tr(
            'Sizes the mesh from the shape: finer where the surface curves '
            'or two surfaces come close, coarser away from them. The same '
            'field serves both meshers. It proposes values; a value you '
            'typed is never replaced.'))

        # FIX-H, Plan 40 UXD4. The field's inputs are Common-tier settings
        # (each defaults from the model), so they sit behind the card's own
        # fold, closed, as every UXD4 page folds its Common tier;
        # Compute, Preview and Apply stay on the default screen. Nine inputs
        # on the default screen took Sizing past its census (26 against 17).
        # FIX-I: the fold is named for what its inputs are (the field's
        # own inputs), not for the structure around them.
        self._commonHeader = FolderHeader(self.tr('Field inputs'), self)
        self._commonHeader.setObjectName('automaticSizingAdvanced')
        self._commonHeader.setToolTip(self.tr(
            "The size field's inputs. Each one starts from the model; "
            'Compute works without opening this.'))
        outer.addWidget(self._commonHeader)
        self.inputs = QWidget(self)
        self.inputs.setObjectName('automaticSizingInputs')
        inputs = QVBoxLayout(self.inputs)
        inputs.setContentsMargins(0, 0, 0, 0)
        form = QFormLayout()
        form.setContentsMargins(0, 0, 0, 0)
        self.editors: dict[str, FieldEditor] = {}
        #: Typed and not stored yet: field id -> value.
        self._pending: dict[str, object] = {}
        # M-20. On the Gmsh route the settings are the row's (hMin, hBulk,
        # gradation ... and its Background box = use as background): the
        # card holds no copy. Only what Gmsh's field has no option for stays
        # here: the cells across a body and the anisotropic switch.
        ids = ((ACROSS_BODY, 'sizing.field.anisotropic')
               if engine_holds(self.engine, *WHEN_GMSH) else INPUT_FIELDS)
        for field_id in ids:
            try:
                descriptor = client.descriptor(field_id)
            except Exception:                                # noqa: BLE001
                continue
            editor = FieldEditor(descriptor, self)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.addWidget(editor.editor, 1)
            row.addWidget(editor.unit_label)
            holder = QWidget(self)
            holder.setLayout(row)
            form.addRow(editor.label, holder)
            editor.valueChanged.connect(self._typed)
            self.editors[field_id] = editor
            if field_id == 'sizing.field.anisotropic':
                # DP-9297. The mesh takes the field's sizes and no metric
                # from it: the tick changed nothing, with any algorithm.
                editor.editor.setEnabled(False)
                editor.editor.setToolTip(self.tr(
                    'Not used: the mesh takes the sizes of the field only'))
        inputs.addLayout(form)
        self.angle_label = _label('automaticSizingAngle', self.inputs)
        inputs.addWidget(self.angle_label)
        self.reuse_check = QCheckBox(self.tr('Reuse last field'), self.inputs)
        self.reuse_check.setObjectName('automaticSizingReuse')
        self.reuse_check.setToolTip(self.tr(
            'Use the size field worked out last while nothing it depends '
            'on has changed'))
        self.reuse_check.setChecked(True)
        inputs.addWidget(self.reuse_check)
        outer.addWidget(self.inputs)
        # M-20. The shortcut to the row that holds the settings.
        self.row_button = None
        self.row_note = InfoHint('', self)
        self.row_note.setObjectName('automaticSizingRowNote')
        if engine_holds(self.engine, *WHEN_GMSH):
            self.row_button = QPushButton(
                self.tr('Open the settings row'), self)
            self.row_button.setObjectName('automaticSizingOpenRow')
            self.row_button.setToolTip(self.tr(
                'The settings of the automatic size field are one row in '
                'the Gmsh size fields table, with every option Gmsh gives '
                'it. This opens that row, making it first if there is none.'))
            self.row_button.clicked.connect(self.openRow)
            outer.addWidget(with_hint(link_row(
                self, 'automaticSizingOpenRowRow', self.row_button),
                self.row_note, self, stretch=False))
        else:
            self.row_note.setVisible(False)
        self._commonHeader.toggled.connect(self.inputs.setVisible)
        self._commonHeader.setChecked(False)
        self.inputs.setVisible(False)

        # FIX-H. Two rows, not three buttons on one: the row stood 296 px
        # and the card 314, wider than the 314 px compact column it sits in.
        buttons = QHBoxLayout()
        self.compute_button = QPushButton(self.tr('Compute'), self)
        self.compute_button.setObjectName('automaticSizingCompute')
        self.compute_button.clicked.connect(self.compute)
        self.preview_button = QPushButton(self.tr('Preview'), self)
        self.preview_button.setObjectName('automaticSizingPreview')
        self.preview_button.setCheckable(True)
        # DP-8180. It only shows and hides a picture: a run locks the step,
        # and the map lay over the new mesh with no way to take it off.
        self.preview_button.setProperty('foammeshLiveWhenLocked', True)
        self.preview_button.toggled.connect(self.setPreviewShown)
        self.apply_button = QPushButton(self.tr('Apply proposals'), self)
        self.apply_button.setObjectName('automaticSizingApply')
        self.apply_button.clicked.connect(self.apply)
        for button in (self.compute_button, self.preview_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        outer.addLayout(buttons)
        apply_row = QHBoxLayout()
        apply_row.addWidget(self.apply_button)
        apply_row.addStretch(1)
        outer.addLayout(apply_row)

        # GN25e. Shown only when Compute found no size-field tool in the
        # runtime: one click copies the file FoamMesh ships (no download).
        self.setup_button = QPushButton(
            self.tr('Set up automatic sizing'), self)
        self.setup_button.setObjectName('automaticSizingSetup')
        self.setup_button.setToolTip(self.tr(
            'Copies the size-field tool that comes with FoamMesh into your '
            'OpenFOAM 13 runtime, under your home folder there. Nothing is '
            'downloaded and no administrator rights are needed.'))
        self.setup_button.clicked.connect(self.setUpTool)
        self.setup_button.setVisible(False)
        outer.addWidget(self.setup_button)

        self.status_label = _label('automaticSizingStatus', self)
        self.estimate_label = _label('automaticSizingEstimate', self)
        self.histogram = SizeHistogram(self)
        # 2026-12-15: why some controls got no proposal is an explanation.
        self.proposals_label = InfoHint('', self)
        self.proposals_label.setObjectName('automaticSizingProposals')
        self.thin_label = _label('automaticSizingThin', self)
        self.thin_label.setProperty('foammeshStatus', 'warning')
        self.split_label = _label('automaticSizingSplit', self)
        for widget in (self.status_label,
                       # 2026-12-15: the (i) sits at the end of the cell
                       # count it explains, not on a line of its own.
                       with_hint(self.estimate_label, self.proposals_label,
                                 self),
                       self.histogram, self.thin_label, self.split_label):
            outer.addWidget(widget)

        # Snappy only: the conformity map and the opt-in Refine to field.
        self.after_mesh = QWidget(self)
        after = QVBoxLayout(self.after_mesh)
        after.setContentsMargins(0, 0, 0, 0)
        self.conformity_button = QPushButton(
            self.tr('Measure size conformity'), self.after_mesh)
        self.conformity_button.setObjectName('automaticSizingConformity')
        # It reads the mesh, which is there only while the step is locked.
        self.conformity_button.setProperty('foammeshLiveWhenLocked', True)
        self.conformity_button.clicked.connect(self.measureConformity)
        self.conformity_label = _label('automaticSizingConformityResult',
                                       self.after_mesh)
        self.conformity_view = QCheckBox(self.tr('Show on the mesh'),
                                         self.after_mesh)
        self.conformity_view.setObjectName('automaticSizingConformityShow')
        self.conformity_view.setProperty('foammeshLiveWhenLocked', True)
        self.conformity_view.setToolTip(self.tr(
            'Colour the mesh by how each cell size compares with the size '
            'that was asked for'))
        self.conformity_view.toggled.connect(self._conformityShown)
        self.refine_check = QCheckBox(
            self.tr('Offer refining to the field'), self.after_mesh)
        self.refine_check.setObjectName('automaticSizingRefineOffer')
        self.refine_check.setToolTip(self.tr(
            'Off by default. When on, Refine to field can split the cells '
            'the field finds too coarse.'))
        self.refine_button = QPushButton(self.tr('Refine to field'),
                                         self.after_mesh)
        self.refine_button.setObjectName('automaticSizingRefine')
        self.refine_button.setEnabled(False)
        self.refine_button.setToolTip(self.tr(
            'Splits the cells larger than 1.5 times the field with '
            'refineMesh. For gaps the surface levels cannot reach.'))
        self.refine_check.toggled.connect(self.refine_button.setEnabled)
        self.refine_button.clicked.connect(self.refineToField)
        self.refine_label = _label('automaticSizingRefineResult',
                                   self.after_mesh)
        # Plan 44 MF20. The two actions are text links beside the box they
        # belong to, not two buttons the width of the card.
        after.addWidget(link_row(
            self.after_mesh, 'automaticSizingConformityRow',
            self.conformity_button))
        for widget in (self.conformity_label, self.conformity_view):
            after.addWidget(widget)
        after.addWidget(self.refine_check)
        after.addWidget(link_row(
            self.after_mesh, 'automaticSizingRefineRow', self.refine_button))
        after.addWidget(self.refine_label)
        outer.addWidget(self.after_mesh)
        self.after_mesh.setVisible(
            engine_holds(self.engine, *WHEN_SNAPPY))
        self._conformity: dict = {}
        # DP-7244. The pictures go with the case they show, on any page.
        self._watch = CaseWatch(self._client, self)
        self._watch.geometryChanged.connect(self._geometryChanged)
        self._watch.meshChanged.connect(self._meshChanged)
        self._set_idle_text()

    # -- text ---------------------------------------------------------------- #

    def _set_idle_text(self) -> None:
        for label in (self.estimate_label, self.proposals_label,
                      self.thin_label, self.split_label,
                      self.conformity_label, self.refine_label):
            label.setText('')
            label.setVisible(False)
        self._say_idle()

    def _say_idle(self, why: str = '') -> None:
        """No field yet: said on Compute, not as a line in the column.

        FIX-H. The status line is a result, shown once there is one (a field,
        a Compute, an Apply), like the estimate and conformity lines beside
        it; with no field it stood in the settings column as prose.
        """
        idle = why or self.tr(
            'No field yet. Compute needs a prepared geometry.')
        self.status_label.setText(idle)
        self.status_label.setVisible(False)
        self.compute_button.setToolTip(idle)

    def _status(self, text: str) -> None:
        self._outcome, self._outcome_at = '', None
        self.compute_button.setToolTip('')
        self._say(self.status_label, text)

    def _tell(self, text: str) -> None:
        """DP-8092. What the button just pressed did. A refresh of the page
        leaves it in the line until the next action: another press here, or
        a change of the settings or of the field."""
        self._status(text)
        self._outcome = text

    def _kept_outcome(self, status: dict) -> str:
        """The outcome that is still to be read, or ``''``."""
        if not self._outcome:
            return ''
        try:
            stored = self._client.revisions()['authored_revision']
        except Exception:                                    # noqa: BLE001
            stored = None
        now = (status.get('state'), status.get('key'), stored)
        if self._outcome_at is None:
            self._outcome_at = now      # what the press itself changed
        return self._outcome if now == self._outcome_at else ''

    def _say(self, label: QLabel, text: str) -> None:
        label.setText(display_unit.in_text(text))
        label.setVisible(bool(text))

    # -- reading ------------------------------------------------------------ #

    def _query(self, operation, parameters=None):
        try:
            result = query(self._client, operation, parameters or {})
        except Exception as error:                           # noqa: BLE001
            return {'available': False, 'reason': str(error)}
        payload = getattr(result, 'payload', None)
        return payload if isinstance(payload, dict) else {}

    def refresh(self) -> None:
        """Read the field's state, the stored inputs and the preview."""
        self._load_inputs()
        status = self._query('sizing.field.status')
        self._state = str(status.get('state') or 'none')
        if self._state != 'ready':
            self._take_field_down()
            self._forget_conformity()
        told, at = self._kept_outcome(status), self._outcome_at
        if self._state == 'none':
            if self._computing:
                self._status(self._computing_text())
            elif not told:
                self._status('')
                self._say_idle(str(status.get('reason') or ''))
            self.reuse_check.setEnabled(False)
            self._summary = {}
            self._summary_key = None
            self._take_figures_down()
        else:
            stale = self._state == 'stale'
            line = (
                self.tr('Field is out of date: the geometry or the inputs changed '
                        'since it was computed.') if stale else
                self.tr('Field ready: {0}.').format(count_text(
                    int(status.get('leaves') or 0), 'octree leaf',
                    'octree leaves')))
            if told:
                # An out-of-date field is still said, after it.
                line = f'{told} {line}' if stale else told
            if self._computing:
                # DP-8277. It is being made for what is stored now.
                line = self._computing_text()
            self._status(line)
            self._outcome, self._outcome_at = told, at if told else None
            self.reuse_check.setEnabled(not stale)
            key = (status.get('key'), *self._counted_with())
            if self._not_computed and told != self._not_computed:
                self._not_computed, self._summary_key = '', None
            if self._not_computed:
                self._take_figures_down()           # DP-8970
            elif key != self._summary_key or not self._summary:
                self._read_preview()
                # What a stale field shows is read again once it is current.
                self._summary_key = None if stale else key
        self._show_proposal_count()
        self._refresh_enablement()

    def _counted_with(self) -> tuple:
        """DP-8792, DP-8634. The controls that size the cells beside the
        field: they are counted again when one of these changes."""
        fields = ('sizing.field.use_as_background',
                  'gmsh.global_sizing.target_size',
                  'gmsh.global_sizing.minimum_size',
                  'gmsh.global_sizing.size_factor')
        try:
            values = self._client.field_values(fields)
        except Exception:                                    # noqa: BLE001
            return ()
        return tuple(str(getattr(values.get(name), 'value', values.get(name)))
                     for name in fields)

    # -- typed, not stored yet (DP-7245) ------------------------------------- #

    def _typed(self, field_id: str, value) -> None:
        self._pending[field_id] = value
        self.dirtyChanged.emit(True)

    @property
    def is_dirty(self) -> bool:
        return bool(self._pending)

    def pending_patch(self) -> dict:
        return dict(self._pending)

    def reload(self, *, discard_pending: bool = True) -> None:
        """Show the stored inputs; a typed one goes unless it is to be kept."""
        spent = discard_pending and bool(self._pending)
        if spent:
            self._pending.clear()
            self.refresh()            # the field may be out of date now
        else:
            self._load_inputs()
        self.dirtyChanged.emit(self.is_dirty)

    def revert(self) -> None:
        self.reload()

    def forgetCase(self) -> None:
        """DP-8276. Preview stayed pressed over a case that closed: the next
        one opened with the colour bar over a plain geometry."""
        self._take_field_down()
        self._forget_conformity()
        self._state, self._summary, self._summary_key = 'none', {}, None
        self._not_computed = ''
        self.histogram.setDistribution({})
        self.reuse_check.setChecked(True)
        self._set_idle_text()
        self._refresh_enablement()

    @property
    def _editors(self) -> dict:
        return self.editors

    def rowEditClash(self) -> str:
        """DP-7886. An input typed here and stored elsewhere meanwhile."""
        said = self._typedClashes()
        return told(self, '', said) if said else ''

    def setEmbedded(self, _embedded: bool = True) -> None:
        """The card is always a section of a page."""

    def _forget_stored(self, sent: dict) -> None:
        """Take what Compute stored off the typed values, and only that: a
        box changed again meanwhile is still to be stored."""
        for field_id in [key for key, value in self._pending.items()
                         if key in sent and sent[key] == value]:
            del self._pending[field_id]
            self._boxRead(field_id, sent[field_id])
        self.dirtyChanged.emit(self.is_dirty)

    # -- the row (M-20) ------------------------------------------------------ #

    def _stored_rows(self) -> list:
        from foammesh.core.gmsh import field_catalogue as catalogue
        try:
            raw = self._client.field_values((catalogue.FIELD_ID,)).get(
                catalogue.FIELD_ID)
            return catalogue.rows_from_text(getattr(raw, 'value', raw))
        except Exception:                                    # noqa: BLE001
            return []

    def openRow(self) -> str:
        """Make the Automatic mesh size row if there is none, then show it."""
        from foammesh.core.gmsh import field_catalogue as catalogue
        field_id = catalogue.AUTOMATIC_BACKGROUND_FIELD
        on = self._client.field_values((field_id,)).get(field_id)
        rows, row, created = catalogue.with_automatic_row(
            self._stored_rows(), bool(getattr(on, 'value', on)),
            {key: getattr(value, 'value', value) for key, value in
             self._client.field_values(tuple(
                 key for key, _none in catalogue.AUTOMATIC_INPUTS.values())
             ).items()})
        name = row['name']
        if not created:
            self.rowOpenRequested.emit(name)
            return name

        def stored(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._tell(self._refusal(result))
                return
            self.rowOpenRequested.emit(name)

        submit(self._client, 'configuration.patch',
               {'patch': {catalogue.FIELD_ID: catalogue.rows_to_text(rows)}},
               then=stored)
        return name

    def _show_row_note(self) -> None:
        if self.row_button is None:
            return
        from foammesh.core.gmsh import field_catalogue as catalogue
        row = catalogue.automatic_row(self._stored_rows())
        if row is None:
            self._say(self.row_note, self.tr(
                'The settings are one row in the Gmsh size fields table. '
                'Open the row to make it.'))
            return
        text = self.tr('The settings are the row {0} in the Gmsh size '
                       'fields table.').format(row['name'])
        reason = catalogue.TYPES[catalogue.AUTOMATIC_TYPE].refusal
        if reason:
            # DP-9609. The row's Background box decides whether the mesh
            # follows the field of Compute; the note never said which.
            text += ' ' + (self.tr(
                'This Gmsh cannot run the field itself (it was built '
                'without p4est). Background is ticked in the row, so the '
                'mesh run uses the field made by Compute here.')
                if row.get('background') else self.tr(
                'This Gmsh cannot run the field itself (it was built '
                'without p4est), so the mesh run goes on without it. Tick '
                'Background in the row to have it use the field made by '
                'Compute here.'))
        self._say(self.row_note, text)

    def _load_inputs(self) -> None:
        self._show_row_note()
        try:
            values = self._client.field_values(tuple(self.editors))
        except Exception:                                    # noqa: BLE001
            values = {}
        for field_id, editor in self.editors.items():
            # DP-7245. Any refresh of the page before Compute put the stored
            # value back over the one just typed.
            if field_id in values and field_id not in self._pending:
                self._boxRead(field_id, values[field_id])
                editor.set_value(values[field_id])
        try:
            angle = self._client.field_value('mesh.feature_angle')
            angle = getattr(angle, 'value', angle)
        except Exception:                                    # noqa: BLE001
            angle = None
        self._say(self.angle_label, self.tr(
            'Feature angle {0} degrees, from the project.').format(angle)
            if angle not in (None, '') else '')

    def _read_preview(self) -> None:
        summary = self._query('sizing.field.preview')
        if not summary.get('waits'):
            self._show_preview(summary)
            return
        # DP-8215. Of a large geometry it is read beside the window. Until
        # then no figure of the field before is shown.
        self._summary = {}
        self._take_figures_down()
        if not self._reading_preview:
            self._reading_preview = True
            submit(self._client, 'sizing.field.preview', {},
                   then=self._preview_read)

    def _preview_read(self, result) -> None:
        self._reading_preview = False
        found = getattr(result, 'payload', None) or {}
        if self._state == 'none' or self._not_computed:
            return
        if getattr(result, 'status', '') == 'failed' or found.get('waits'):
            self._show_preview({})
        else:
            self._read_preview()        # of the case as it is by now

    def _take_figures_down(self) -> None:
        self.histogram.setDistribution({})
        for label in (self.estimate_label, self.thin_label, self.split_label):
            self._say(label, '')

    def _say_not_computed(self, text: str) -> None:
        """DP-8970. Why Compute made no field, and nothing under it.

        The graph and the cell count of the field before stood under "stopped
        by the time limit" as if they were what Compute had found. They come
        back when the line goes: at the next press or change.
        """
        self._tell(text)
        self._not_computed = self._outcome
        # What is stored now, not at the next refresh: that one came with the
        # first change, which then counted as part of the press.
        self._kept_outcome(self._query('sizing.field.status'))
        self._take_field_down()
        self._take_figures_down()

    def _show_preview(self, summary: dict) -> None:
        self._summary = summary
        if not summary.get('available'):
            self._take_field_down()
            return
        self.histogram.setDistribution(summary.get('histogram') or {})
        self._say(self.estimate_label, summary.get('estimate_text') or '')
        self.estimate_label.setProperty(
            'warning', bool((summary.get('estimate') or {}).get('over_ram')))
        thin = summary.get('thin_text') or ()
        self._say(self.thin_label, (self.tr('Thin regions: ')
                                    + '; '.join(thin)) if thin else '')
        offers = summary.get('split') or ()
        self._say(self.split_label, self._split_text(offers))
        self.split_label.setToolTip(names_tip(o['surface'] for o in offers))
        if self.preview_button.isChecked():
            self._draw_field()

    def _split_text(self, offers) -> str:
        if not offers:
            return ''
        names = names_text(
            '{0} (levels {1} to {2})'.format(
                o['surface'], o['minimum_level'], o['maximum_level'])
            for o in offers)
        return self.tr(
            'Split proposal: these surfaces need levels two or more apart, '
            'so one refinement row cannot serve all of them: {0}. Split '
            'them by solid or by feature angle and give each part its own '
            'levels.').format(names)

    def _show_proposal_count(self) -> None:
        payload = self._query('sizing.proposals.get', {'badges_only': True})
        # DP-9333. The marks stand beside their boxes and are not counted
        # here. DP-7550: a box not holding its proposal has no mark to say so.
        waiting = int(payload.get('waiting') or 0)
        text = count_text(
            waiting, 'proposed value is not filled in.',
            'proposed values are not filled in.') if waiting else ''
        # GN25f. What the field could not propose (STL has no curves).
        notes = ' '.join(str(note) for note in payload.get('notes') or ())
        self._say(self.proposals_label, ' '.join(
            part for part in (text, notes) if part))

    def _refresh_enablement(self) -> None:
        # DP-7547. An out-of-date field is not applied, as it is not shown.
        ready = self._state == 'ready'
        # DP-9546. Off, each says what it waits for.
        why = ('' if ready else self.tr(
            'The field is out of date: press Compute first')
            if self._state == 'stale' else self.tr('Press Compute first'))
        for button in (self.preview_button, self.apply_button):
            enable_in_place(button, ready)
            button.setToolTip(why)

    # -- acting -------------------------------------------------------------- #

    def _patch(self) -> dict:
        patch = {field_id: editor.value()
                 for field_id, editor in self.editors.items()}
        if self.row_button is not None:
            # M-20. The tool records the inputs it ran with; they are read
            # from the row, never typed in the card.
            # DP-8275. With no row, what is stored is what they are.
            from foammesh.core.gmsh import field_catalogue as catalogue
            rows = self._stored_rows()
            if catalogue.automatic_row(rows) is not None:
                patch.update(catalogue.automatic_patch(rows))
        return patch

    def _page_stored(self, then) -> None:
        """DP-8179. Store what stands on the page, then call *then*.

        MEASURED live on Gmsh: hMax typed in the settings row, Compute
        pressed, and the field was that of the settings before; a second
        press gave the new one. The row waits on the page like every value
        there, and Compute read the stored rows. Apply proposals took a
        control typed on the page for one nobody had typed. A value that
        cannot be stored stops the press, and why is said here.
        """
        page = self.parentWidget()
        while page is not None and not hasattr(page, 'settle_child_writes'):
            page = page.parentWidget()
        buttons = (self.compute_button, self.apply_button)
        if page is None:
            then()
            return
        # The box the cursor is still in gives its value when it is left.
        typing = page.focusWidget()
        if typing is not None and typing not in buttons:
            typing.clearFocus()

        async def store() -> None:
            stored, why, page.last_save_refusal = False, '', ''
            try:
                stored = await page.settle_child_writes() \
                    and await page.save()
                why = page.last_save_refusal
            except Exception as error:                       # noqa: BLE001
                why = str(error)
            if stored:
                then()
                return
            enable_in_place(self.compute_button, True)
            self._refresh_enablement()
            self._tell(' '.join(filter(None, (self.tr(
                'Not done: what is typed on this page could not be stored.'),
                why))))

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            page.apply()            # no loop: written where it stands
            then()
            return
        for button in buttons:
            enable_in_place(button, False)
        self._storing = loop.create_task(store())

    def compute(self) -> None:
        """Store the inputs, run the field (or reuse it), then show it."""
        self._page_stored(self._compute)

    def _computing_text(self) -> str:
        return self.tr('Computing the size field…')

    def _compute(self) -> None:
        enable_in_place(self.compute_button, False)
        self._computing = True
        self._status(self._computing_text())
        patch = self._patch()

        def finished(result) -> None:
            self._computing = False
            enable_in_place(self.compute_button, True)
            if getattr(result, 'status', 'accepted') != 'accepted':
                text = self._refusal(result)
                self._say_not_computed(text)
                self.setup_button.setVisible(SETUP_ACTION in text)
                return
            # The cells are counted from the levels of the case too: one typed
            # since then left the field, and so the figure, as it was. Not
            # after every edit: the count takes up to a second (DP-6503).
            self._summary_key = None
            self.refresh()
            self.computed.emit()

        def stored(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._computing = False
                enable_in_place(self.compute_button, True)
                self._say_not_computed(self._refusal(result))
                return
            self._forget_stored(patch)
            from foammesh.view.main_window import engine_branch
            submit(self._client, 'sizing.field.compute',
                   {'reuse': self.reuse_check.isChecked(),
                    **engine_branch.stage_timeout_parameters()},
                   then=finished)

        submit(self._client, 'configuration.patch', {'patch': patch},
               then=stored)

    def setUpTool(self) -> None:
        """Copy the shipped size-field tool into the runtime, then say so."""
        enable_in_place(self.setup_button, False)
        self._status(self.tr('Copying the size-field tool into the runtime…'))

        def done(result) -> None:
            enable_in_place(self.setup_button, True)
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._tell(self._refusal(result))
                return
            payload = getattr(result, 'payload', None) or {}
            self.setup_button.setVisible(False)
            self._tell(str(payload.get('message') or self.tr(
                'The size-field tool is set up. Compute again.')))

        submit(self._client, 'sizing.tool.setup', {}, then=done)

    def _refusal(self, result) -> str:
        warnings = getattr(result, 'warnings', ()) or ()
        message = (warnings[0] if warnings else
                   getattr(result, 'message', '') or self.tr(
                       'The size field could not be computed.'))
        return str(message)

    def apply(self) -> None:
        self._page_stored(self._apply)

    def _apply(self) -> None:
        def done(result) -> None:
            enable_in_place(self.compute_button, True)
            self._refresh_enablement()
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._tell(self._refusal(result))
                return
            payload = getattr(result, 'payload', None) or {}
            # What the last Apply wrote and skipped, for a reader of the card.
            self.last_apply = dict(payload)
            skipped = payload.get('skipped') or {}
            typed = sum(1 for why in skipped.values() if why == 'typed')
            # DP-7972. With the step that is locked, where one is.
            steps = payload.get('locked_steps') or {}
            ran = sum(1 for target, why in skipped.items()
                      if why == 'stage_ran' and target not in steps)
            text = count_text(
                len(payload.get('applied') or ()),
                'control set from the field.',
                'controls set from the field.')
            if typed:
                text += ' ' + count_text(
                    typed, 'typed value kept.', 'typed values kept.')
            if ran:
                # FIX-H. Base grid and surface features already ran: their
                # proposals are not written here.
                text += ' ' + count_text(
                    ran,
                    'belongs to a step already run or locked; change '
                    'it there.',
                    'belong to a step already run or locked; change '
                    'them there.')
            for step in dict.fromkeys(steps.values()):
                left = sum(1 for title in steps.values() if title == step)
                text += ' ' + self.tr(
                    '{0} left as it is: {1} is locked.' if left == 1 else
                    '{0} left as they are: {1} is locked.').format(left, step)
            # DP-7915. Such as the layers it switched off, and why.
            self._tell(' '.join([text, *map(
                str, payload.get('notes') or ())]))
            self._summary_key = None                # counted again: as above
            self.applied.emit()
            self._show_proposal_count()

        submit(self._client, 'sizing.proposals.apply', {}, then=done)

    # -- the viewport -------------------------------------------------------- #

    def _display(self):
        try:
            from foammesh.app import app
            return app.window._displayControl
        except Exception:                                    # noqa: BLE001
            return None

    def overlay(self):
        if self._overlay is None:
            if self._overlay_factory is not None:
                self._overlay = self._overlay_factory()
            else:
                display = self._display()
                if display is None:
                    return None
                from foammesh.app import app
                from foammesh.rendering.size_field_overlay import (
                    SizeFieldOverlay)
                tokens = (app.themeManager.tokens
                          if app.themeManager is not None else None)
                self._overlay = SizeFieldOverlay(display, tokens)
        return self._overlay

    def setPreviewShown(self, shown: bool) -> None:
        overlay = self.overlay()
        if overlay is None:
            return
        if not shown:
            overlay.clear_field()
        else:
            self._draw_field()
        self._follow()

    def _follow(self) -> None:
        """DP-7244. Hear of a change while there is a picture it would age."""
        if self.preview_button.isChecked() or self._conformity:
            self._watch.start()
        else:
            self._watch.stop()

    def _take_field_down(self) -> None:
        self.preview_button.setChecked(False)

    def _meshChanged(self) -> None:
        self._take_field_down()            # DP-8342: it hides the new mesh
        self._forget_conformity()

    def hideEvent(self, event) -> None:               # noqa: N802 - Qt naming
        """DP-8342. The colour map and its bar stayed on the pages after this
        one and were drawn through the mesh."""
        super().hideEvent(event)
        if self.preview_button.isChecked() and page_left(self):
            self._take_field_down()

    def _geometryChanged(self) -> None:
        self._summary_key = None
        self._take_field_down()
        self._forget_conformity()

    def _forget_conformity(self) -> None:
        """The cells measured, their counts and their points in the viewport."""
        self._conformity = {}
        self._say(self.conformity_label, '')
        self.conformity_view.setChecked(False)
        self._follow()

    def _draw_field(self) -> dict:
        import numpy as np
        path = self._summary.get('overlay')
        overlay = self.overlay()
        if not path or overlay is None:
            return {}
        try:
            with np.load(path) as data:
                arrays = {name: data[name] for name in data.files}
        except (OSError, ValueError):
            return {}
        return overlay.show_field(arrays)

    # -- snappy: conformity and Refine to field ------------------------------ #

    def measureConformity(self) -> None:
        enable_in_place(self.conformity_button, False)

        def done(result) -> None:
            enable_in_place(self.conformity_button, True)
            payload = getattr(result, 'payload', None) or {}
            if not payload.get('available'):
                self._forget_conformity()
                self._say(self.conformity_label, str(payload.get('reason')
                          or self._refusal(result)))
                return
            self._conformity = payload
            self._follow()
            cells = int(payload.get('cells') or 0)
            self._say(self.conformity_label, self.tr(
                'Size conformity of {0:,} cells: {1:,} above {2:g} '
                '(too coarse), {3:,} below {4:g} (too fine).').format(
                cells, int(payload.get('under') or 0),
                float(payload.get('under_limit', 2)),
                int(payload.get('over') or 0),
                float(payload.get('over_limit', 0.5))))
            if self.conformity_view.isChecked():
                self._conformityShown(True)

        submit(self._client, 'sizing.conformity', {}, then=done)

    def _conformityShown(self, shown: bool) -> None:
        overlay = self.overlay()
        if overlay is None:
            return
        if not shown:
            overlay.clear_conformity()
            return
        import numpy as np
        path = self._conformity.get('overlay')
        if not path:
            return
        try:
            with np.load(path) as data:
                overlay.show_conformity(data['centres'], data['ratio'])
        except (OSError, ValueError, KeyError):
            return

    def refineToField(self) -> None:
        enable_in_place(self.refine_button, False)

        def done(result) -> None:
            enable_in_place(self.refine_button, self.refine_check.isChecked())
            payload = getattr(result, 'payload', None) or {}
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._say(self.refine_label, self._refusal(result))
                return
            self._say(self.refine_label, self.tr(
                'Refined {0:,} of {1:,} cells.').format(
                int(payload.get('to_refine') or 0),
                int(payload.get('cells') or 0)))

        from foammesh.view.main_window import engine_branch
        submit(self._client, 'sizing.refine_to_field',
               engine_branch.stage_timeout_parameters(), then=done)


class ThinRegionsNote(QLabel):
    """The Boundary layer page's warning: layers thicker than the gap."""

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self._client = client
        self._reading = False
        self.setObjectName('thinRegionsNote')
        self.setWordWrap(True)
        self.setProperty('foammeshStatus', 'warning')
        self.setVisible(False)

    def refresh(self) -> str:
        try:
            result = query(self._client, 'sizing.field.preview')
            payload = getattr(result, 'payload', None) or {}
        except Exception:                                    # noqa: BLE001
            payload = {}
        if payload.get('waits') and not self._reading:
            self._reading = True                                # DP-8215
            submit(self._client, 'sizing.field.preview', {}, then=self._read)
        return self._show(payload)

    def _read(self, result) -> None:
        self._reading = False
        found = getattr(result, 'payload', None) or {}
        if getattr(result, 'status', '') != 'failed' \
                and not found.get('waits'):
            self.refresh()

    def _show(self, payload: dict) -> str:
        lines = payload.get('thin_text') or () \
            if payload.get('available') else ()
        text = (self.tr('Thin regions, before the layers are added: ')
                + '; '.join(lines)) if lines else ''
        self.setText(text)
        self.setVisible(bool(text))
        return text


def mount_mesh_size(page, layout, index: int = 0):
    """Plan 54 W1. Mesh size and the physics preset on the Sizing step.

    Base grid (snappyHexMesh) and Sizing (Gmsh) ask them too: one field
    each, read and written as on Mesh settings. The panel is a section of
    the page, not of the Automatic sizing card: inside the card its labels
    stood the card's margins right of the page's one label column (DP-154),
    and only a page can adopt a panel, so inside the card it was a panel
    with no page to commit it (DP-157). Only the host pages call this, so
    the folded card on Castellation does not ask twice.
    """
    from foammesh.view.meshing_method.size_page import MeshSizePage
    panel = MeshSizePage(page._client, page)
    panel.setObjectName('sizingMeshSize')
    page.adoptPanel(panel)          # embeds it (DP-155/157, DP-6894)
    layout.insertWidget(index, panel)
    # Plan 44 MF27: open, the panel took both Sizing steps past the 300 px
    # sheet (MEASURED 2026-12-09: Gmsh Sizing 41 px over at 1280x800), so
    # it opens closed, one press away, as the Automatic sizing card does.
    from foammesh.view.snappy_workflow.sheet_folds import (
        fold_behind, open_on_filter)
    title = page.tr('Mesh size and physics preset')
    page.meshSizeFold = fold_behind(
        layout, panel, title, 'sizingMeshSizeFold',
        tooltip=page.tr(MeshSizePage.purpose))
    open_on_filter(page, page.meshSizeFold)
    return panel
