"""Gmsh workflow page: gmsh.volume_controls."""
from __future__ import annotations

import dataclasses
import math

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QHBoxLayout, QHeaderView, QLabel, QVBoxLayout, QWidget)

from foammesh.core import display_unit
from foammesh.support.weak_slot import weak_slot
from foammesh.view.theming.metrics import GAP, UnitLabel
from foammesh.view.widgets.limited_inputs import LimitedNumber
from foammesh.view.workflow_controls.child_controls import ChildControlPanel


class AutoSizeControl(QWidget):
    """DP-6619. Target size as an `Auto (global)` tick and a number box.

    The box was one spin box whose floor read `Auto (the global targ...`,
    cut at the docked width, and the only way to say Auto was to spin a
    number down past its least value. Ticked, the row is meshed at the
    global target size and ``None`` is written, as before; unticked, the box
    takes only lengths above 0, in the project display unit, and the metres
    behind it are what is written.
    """

    #: ``None`` (Auto) or the size in metres.
    valueChanged = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('volumeTargetSize')
        # DP-9637. The tick under the box: beside it, it was cut to "Aut…".
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(GAP)
        row = QHBoxLayout()
        row.setSpacing(GAP)
        self.box = LimitedNumber(self, minimum=0.0, maximum=1e9, value=1.0,
                                 decimals=9, positive=True,
                                 unit=display_unit.current(), width=0)
        self.box.setObjectName('volumeTargetSizeBox')
        self.box.setMinimumWidth(72)
        self.box.setMaximumWidth(130)
        self.box.setAccessibleName(self.tr('Target size'))
        self.auto = QCheckBox(self.tr('Auto (global)'), self)
        self.auto.setObjectName('volumeTargetSizeAuto')
        self.auto.setToolTip(self.tr(
            'Mesh this volume at the global target size'))
        # DP-6660: the unit beside the box, not inside it (DP-164).
        self.unitLabel = UnitLabel(display_unit.current(), self)
        row.addWidget(self.box, 1)
        row.addWidget(self.unitLabel)
        row.addStretch()
        column.addLayout(row)
        column.addWidget(self.auto)
        self._metres = None
        self.auto.toggled.connect(self._autoToggled)
        self.box.valueChanged.connect(self._boxChanged)

    def value(self):
        """``None`` while Auto is ticked, else the size in metres."""
        if self.auto.isChecked():
            return None
        if self._metres is not None:
            return self._metres
        return display_unit.from_display(self.box.value())

    def setValue(self, metres, fallback=None) -> None:  # noqa: N802
        """Show *metres* (``None`` ticks Auto) without saying it changed.

        *fallback* is shown, greyed, in the box while Auto is ticked: the
        global size the volume is meshed at.
        """
        self.unitLabel.setText(display_unit.current())
        blocked = (self.auto.blockSignals(True), self.box.blockSignals(True))
        try:
            shown = metres if metres is not None else fallback
            number = _positive(shown)
            if number is not None:
                self.box.setValue(display_unit.to_display(number))
            self.auto.setChecked(metres is None)
            self.box.setEnabled(metres is not None)
            # The exact stored metres, until the box is typed in.
            self._metres = _positive(metres)
        finally:
            self.auto.blockSignals(blocked[0])
            self.box.blockSignals(blocked[1])

    def showRefused(self, fallback=None) -> None:
        """A stored size the schema refuses: not Auto, and not a number the
        box can hold. Auto is unticked and the box open, so the next tick or
        typed size is the user's; the panel says the stored value."""
        self.setValue(None, fallback=fallback)
        blocked = self.auto.blockSignals(True)
        try:
            self.auto.setChecked(False)
        finally:
            self.auto.blockSignals(blocked)
        self.box.setEnabled(True)
        self._metres = None

    def _autoToggled(self, on: bool) -> None:
        self.box.setEnabled(not on)
        if not on:
            self._metres = None
        self.valueChanged.emit(self.value())

    def _boxChanged(self, *_args) -> None:
        self._metres = None
        self.valueChanged.emit(self.value())

from .base import GmshTaskPage
from .folds import add_fold, count_fold, fold_rows
from .session_tiers import SessionTiers


class VolumeControlPanel(ChildControlPanel):
    """The volume-control table, whose size starts where the global one is.

    DP-502 (MA-05, G1 `jacketed_pipe`). The row's target size is optional in
    the schema, so it had no default, and a number editor shows no default as
    0 -- the one value the schema refuses. Add opened on 0, OK sent it, and
    the only answer was `entity value failed validation`, which names neither
    the field nor the rule. A new row now starts at the global target size,
    which is the size the volume would be meshed at anyway, and a size that
    is not a positive length is refused here, by name and range, with the
    form reopened on the field.
    """

    SIZE_KEY = 'target_size'
    GLOBAL_SIZE_FIELD = 'gmsh.global_sizing.target_size'

    #: DP-6619 (dialog review 2026-12-04): labels beside fields, `Enabled`
    #: beside its box, no chip repeating the volume the box shows.
    TWO_COLUMN_EDITOR = True
    SCOPE_ECHO = False

    _sizeControl = None
    _sizeEditor = None
    #: A stored size the schema refuses (0 or below), as loaded: shown and
    #: flagged until the user changes it, never quietly saved as Auto.
    _badStoredSize = None

    def sizeControl(self) -> AutoSizeControl:
        """The `Auto (global)` tick and number box the editor shows."""
        if self._sizeControl is None:
            self._sizeControl = AutoSizeControl(self.editorHost())
            self._sizeControl.hide()
            self._sizeControl.valueChanged.connect(self._sizeTyped)
        return self._sizeControl

    def editor_field_widgets(self) -> dict:
        if self.SIZE_KEY not in self._editors:
            return {}
        return {self.SIZE_KEY: self.sizeControl()}

    def editor_dialog(self):
        dialog = super().editor_dialog()
        dialog.liveGuard = self.liveSizeProblem
        self._followSizeEditor()
        self._showSize()
        return dialog

    def _followSizeEditor(self) -> None:
        editor = self._editors.get(self.SIZE_KEY)
        if editor is self._sizeEditor:
            return
        if self._sizeEditor is not None:
            try:
                self._sizeEditor.valueChanged.disconnect(self._sizeEdited)
            except (RuntimeError, TypeError):
                pass
        self._sizeEditor = editor
        if editor is not None:
            editor.valueChanged.connect(self._sizeEdited)

    def _showSize(self) -> None:
        """The control shows what the editor holds (load, reset, undo)."""
        editor = self._editors.get(self.SIZE_KEY)
        if editor is None or self._sizeControl is None:
            return
        if self._badStoredSize is not None:
            self._sizeControl.showRefused(fallback=self.globalTargetSize())
            return
        self._sizeControl.setValue(editor.value(),
                                   fallback=self.globalTargetSize())

    def _sizeEdited(self, *_args) -> None:
        if getattr(self, '_writingSize', False):
            return
        # Reset, or a value written from outside the control.
        self._badStoredSize = None
        self._showSize()

    def _sizeTyped(self, value) -> None:
        editor = self._editors.get(self.SIZE_KEY)
        if editor is None:
            return
        self._badStoredSize = None
        self._writingSize = True
        try:
            editor.set_value(value)
            editor.valueChanged.emit(editor.field_id, editor.value())
        finally:
            self._writingSize = False

    def followShownValues(self) -> None:
        self._badStoredSize = None
        self._showSize()
        super().followShownValues()

    def _load_selected(self) -> None:
        super()._load_selected()
        index = self._selected_index()
        self._badStoredSize = None
        if 0 <= index < len(self._rows):
            stored = self._rows[index].get(self.SIZE_KEY)
            if stored not in (None, '') and _positive(stored) is None:
                self._badStoredSize = stored
        self._showSize()

    def open_add_dialog(self) -> None:
        self._badStoredSize = None
        super().open_add_dialog()
        self._showSize()

    def liveSizeProblem(self) -> str:
        """The rule under the form while the size cannot be sent, or ''."""
        if self._badStoredSize is not None:
            try:
                shown = display_unit.typed_length(float(self._badStoredSize))
            except (TypeError, ValueError):
                shown = str(self._badStoredSize)
            return self.tr(
                'The saved target size, {0}, is not above 0. Tick Auto '
                '(global) or type a size above 0.').format(shown)
        return self.sizeProblem(self.child_values())

    def _fit_headings(self) -> None:
        """DP-6619. The last heading keeps a margin, so `Transf.` is whole."""
        super()._fit_headings()
        header = self.table.horizontalHeader()
        last = len(self._columns) - 1
        if last < 0 or last == self._stretch_index():
            return
        wrap = header.wrapping()
        # The margin comes out of the table's spare width only: at the
        # narrowest sheet the other headings need every pixel (DP-6619
        # took 6 px from `Volume`, chr2 d3).
        spare = self.table.viewport().width() - sum(
            self._column_need(column, wrap)
            for column in range(len(self._columns)))
        need = (header.measure(last, wrap).width()
                + max(0, min(spare,
                             header.fontMetrics().horizontalAdvance('  '))))
        if header.sectionResizeMode(last) != QHeaderView.ResizeMode.Fixed:
            header.setSectionResizeMode(last, QHeaderView.ResizeMode.Fixed)
        if header.sectionSize(last) != need:
            header.resizeSection(last, need)

    def _stretch_index(self):
        return getattr(self, '_stretch', None)

    def refreshChoices(self) -> None:
        super().refreshChoices()
        self._startAtGlobalSize()

    def globalTargetSize(self) -> float | None:
        """The global target size, or its default when none is stored."""
        size = None
        try:
            values = self._client.field_values((self.GLOBAL_SIZE_FIELD,))
            stored = values.get(self.GLOBAL_SIZE_FIELD)
            size = getattr(stored, 'value', stored)
        except (AttributeError, KeyError, LookupError, TypeError, ValueError):
            size = None
        if _positive(size) is None:
            try:
                size = self._client.descriptor(self.GLOBAL_SIZE_FIELD).default
            except (AttributeError, KeyError, LookupError, TypeError,
                    ValueError):
                size = None
        return _positive(size)

    def _startAtGlobalSize(self) -> None:
        descriptor = self._descriptors.get(self.SIZE_KEY)
        size = self.globalTargetSize()
        if descriptor is None or size is None or descriptor.default == size:
            return
        derived = dataclasses.replace(descriptor, default=size)
        self._descriptors[self.SIZE_KEY] = derived
        editor = self._editors.get(self.SIZE_KEY)
        if editor is not None:
            editor.descriptor = derived

    def sizeProblem(self, values: dict) -> str:
        """Why the row's target size cannot be sent, or '' when it can."""
        if self.SIZE_KEY not in values:
            return ''
        # DP-614: unset ("Auto") is a size the derivation accepts -- the
        # volume is meshed at the global size -- and it is where a new row
        # starts now that a new project's global size is itself Auto.
        if values.get(self.SIZE_KEY) is None:
            return ''
        if _positive(values.get(self.SIZE_KEY)) is not None:
            return ''
        hint = ''
        size = self.globalTargetSize()
        if size is not None:
            # UXB3c. The sentence speaks the project display unit.
            hint = self.tr(' The global target size is {0}.').format(
                display_unit.format_length(size))
        return self.tr(
            'Target size must be a positive length (greater than '
            '0 {0}).').format(display_unit.current()) + hint

    def add_child(self) -> None:
        if self._refuseSize():
            # Plan 41 GN18: the form stays open beside the sentence.
            self._run_editor(self.editor_dialog(), self.add_child)
            return
        super().add_child()

    def apply_selected(self) -> None:
        if self.selected_key() is not None and self._refuseSize():
            self._run_editor(self.editor_dialog(), self.apply_selected)
            return
        super().apply_selected()

    def _refuseSize(self) -> bool:
        problem = self.sizeProblem(self.child_values())
        if not problem:
            return False
        self._tell(self.tr('Target size'), problem)
        editor = self._editors.get(self.SIZE_KEY)
        widget = getattr(editor, '_editor', None)
        if widget is not None:
            QTimer.singleShot(0, widget, weak_slot(widget.setFocus))
        return True


def _app():
    from foammesh.app import app

    return app


def _geometryKey(case_path):
    """What the staged geometry is: re-measured when any artifact changes."""
    try:
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.core.gmsh.geometry_build import built_volumes

        return (repr(built_volumes(case_path)),
                *((str(entry.get('geometry_id')), str(entry.get('artifact')),
                   str(entry.get('cad_artifact') or ''))
                  for entry in GeometryArtifactStore(case_path).entries()))
    except Exception:                            # noqa: BLE001 - no geometry
        return None


def _positive(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


class GmshVolumeControlsPage(SessionTiers, GmshTaskPage):
    """Per-volume sizing and inclusion, and where the mesh is structured.

    Plan 33 VOLUME-02/04/05. The step opened on a box headed `Guided` with
    one checkbox headed `Automatic` in it, and a folded box headed
    `Advanced` with one headed `Transfinite tri`. Two of those four words
    name the form, one names a Gmsh API call, and the fourth does not say
    what is automated. The box is headed by what it decides instead, the
    switch is named after the meshing it turns on, and the triangular
    switch is drawn on the sizing step beside the other edge controls.
    """

    task_id_default = 'gmsh.volume_controls'

    #: VOLUME-05. Per volume: whether it is meshed at all, how fine it is
    #: and whether it is structured. The structured switch stays: it is a
    #: property of the one volume, unlike the automatic request above it.
    #: DP-560 (0924 rerun). MEASURED at the 420 px settings column: seven
    #: columns scrolled 181 px sideways. Those three answers, and the volume
    #: they are about, are what the table holds; whether the control is on
    #: and its priority are in the editor the row opens.
    #: DP-569 (0924 rerun follow-up). MEASURED at the 360 px settings column
    #: a window under 1600 px wide gets: the stretched `Transfinite` fell to
    #: 43 px of the 93 its heading needs. The volume is what a row is read
    #: by, so it is the column that stretches, and the control's own name --
    #: a second label for the same volume -- is in the editor the row opens.
    COLUMNS = ('scope_token', 'included', 'target_size', 'transfinite')

    #: DP-560. A volume control reaches one volume, and `Geometry scope`
    #: took two lines' worth of width to say less than that.
    HEADINGS = {'scope_token': 'Volume'}

    #: Plan 44 GFIT (DP-2693). The table needs 250 px of the 205-213 the
    #: sheet gives it at 1280x800; the two long words are drawn short, and the
    #: header tooltip (and the editor label) keep the full ones.
    SHORT_HEADINGS = {'included': 'On', 'transfinite': 'Transf.'}

    #: Plan 40 UXB1 (#52). How a three-sided face is filled is a structured
    #: meshing choice, so it sits in the Structured meshing box with the
    #: automatic switch (Plan 33 VOLUME-04 had drawn it on the sizing step).
    STRUCTURED_FIELDS = ('gmsh.volume_controls.transfinite_tri',)

    #: W-O1. What the Included column does. It explains one column of the
    #: table below and names it, so it is said on the table and in the step
    #: help rather than standing above them.
    INCLUDED_NOTE = (
        'Each included volume publishes as its own cell zone. Clear Included '
        'to drop a volume from the mesh entirely.')

    def renders_field(self, field_id: str) -> bool:
        """DP-7097. The two row stores are the tables' own.

        ``gmsh.entity_controls.rows`` and ``gmsh.structure.rows`` are the
        text each table writes; drawn as boxes they duplicated the tables
        and invited raw text. DP-7204: named by the catalogues' own ids; a
        spelling of the entity id the registry never had left its box drawn.
        """
        from foammesh.core.gmsh import entity_controls, structure
        if field_id in (entity_controls.FIELD_ID, structure.FIELD_ID):
            return False
        return super().renders_field(field_id)

    def build_sections(self, layout) -> None:
        # VOLUME-02. The box the automatic switch sits in is headed by the
        # meshing it turns on, not by the half of the form it is in.
        self._guided.setTitle(self.tr('Structured meshing'))
        note = QLabel(self)
        note.setText(self.tr(self.INCLUDED_NOTE))
        note.setObjectName('gmshVolumeIncludedNote')
        note.setWordWrap(True)
        note.setVisible(False)
        self._includedNote = note
        layout.addWidget(note)

        self.panel = VolumeControlPanel(
            self._client, 'gmsh.volume_controls.controls',
            self.tr('Volume controls'), columns=self.COLUMNS, parent=self,
            headings=self.HEADINGS, stretch='scope_token',
            inline=True, short_headings=self.SHORT_HEADINGS)
        self.panel.childrenChanged.connect(self.refresh_keeping_edits)
        self.panel.setToolTip(self.tr(self.INCLUDED_NOTE))
        self.panel.setAccessibleDescription(self.tr(self.INCLUDED_NOTE))
        layout.addWidget(self.panel)

        # Plan 41 GN9 (M-28..M-32, A-17): embedded entities, per-surface
        # recombine / algorithm / smoothing / reverse, outward orientation,
        # compounds and size from boundary.
        from .entity_controls_panel import EntityControlsPanel
        title = QLabel(self.tr('Entity controls'), self)
        title.setObjectName('gmshEntityControlsTitle')
        # Plan 44 FIT-G (MF27). MEASURED at b59ac794 in the 300 px sheet of a
        # 1280x800 window: the panel's 301 px under the volume table ran the
        # page 279 px past its 491 px scroller. The fold header says the
        # title, so the label stays built and hidden; the panel is one press
        # away and its header counts the controls behind it.
        title.setVisible(False)
        self.entity_panel = self.adoptPanel(EntityControlsPanel(self._client,
                                                                self))
        self._foldEntityControls = add_fold(
            self, layout, name='EntityControls',
            title=self.tr('Entity controls'),
            description=self.tr(
                'Embedded entities, per-surface recombine, algorithm, '
                'smoothing and reverse, outward orientation, compounds and '
                'size from boundary.'),
            panel=self.entity_panel)

        # Plan 36 RP11. On Gmsh every solid is a region: while this step is
        # up each is drawn as a translucent volume in its region colour, and
        # listed here with its type and volume. Read-only; typing a solid is
        # the Included column and `geometry.fluid_regions.apply`.
        solids = QLabel(self)
        solids.setObjectName('gmshSolidsSummary')
        solids.setWordWrap(True)
        solids.setVisible(False)
        self._solidsLabel = solids
        layout.addWidget(solids)
        self._solidVolumes = None

        # Plan 41 GN18 (section 4.1, row 3). Transfinite curves, surfaces and
        # volumes with picked corners, the automatic request, the block grid
        # on the model: they are structure, so they are on this row.
        self.mountStructureTier(layout)

    def proceedRefusal(self) -> str:
        """DP-8488. Why the run would refuse a row of this step, or ''; as
        on the sizing step, and the fold with the row opens."""
        for panel, fold, title in (
                ('entity_panel', '_foldEntityControls',
                 self.tr('Entity controls')),
                ('structurePanel', '_structureHeader',
                 self.tr('Transfinite and blocks'))):
            panel = getattr(self, panel, None)
            reason = '' if panel is None else panel.check()
            if reason:
                fold = getattr(self, fold, None)
                if fold is not None:
                    fold.setChecked(True)
                return f'{title}: {reason.rstrip(".")}.'
        return ''

    def refresh(self) -> None:
        super().refresh()
        self._moveProseBehindHelp()
        self._retypeSolids()
        if hasattr(self, '_foldEntityControls'):
            count_fold(self._foldEntityControls, fold_rows(self.entity_panel))

    # -- Plan 36 RP11: the solids, drawn ------------------------------------ #

    def solidVolumes(self):
        """The solids' viewport volumes, made on first use."""
        if self._solidVolumes is None:
            from foammesh.rendering.solid_volumes import SolidVolumes

            window = getattr(_app(), 'window', None)
            display = getattr(window, 'displayControl', None)
            self._solidVolumes = SolidVolumes(display, self)
            self._solidVolumes.solidsReady.connect(self._solidsReady)
        return self._solidVolumes

    def _solidTyping(self) -> dict:
        from foammesh.core.mesh.cad_solids import typing_of

        try:
            db = self._client.session().state.db
            return typing_of(dict(db.getElements('gmsh/volumeControls') or {}))
        except Exception:                        # noqa: BLE001 - no case yet
            return {}

    def _retypeSolids(self) -> None:
        volumes = self._solidVolumes
        if volumes is None:
            return
        volumes.setTyping(self._solidTyping())
        self._listSolids()

    def _listSolids(self) -> None:
        volumes = self._solidVolumes
        lines = volumes.lines() if volumes is not None else []
        if lines:
            lines = lines + self._sweptLines(volumes)
        heading = self.tr('Solids (each is a region):')
        shape = self._farfieldCuts(volumes) if lines else ''
        if shape:
            # DP-915: the far field cuts every solid out; they are the
            # obstacle, and the fluid is the space around them. Plan 37
            # UF13: it names the far field's shape, not always the box.
            heading = self.tr(
                'Solids (the outer domain {0} cuts them out: they are the '
                'obstacle, and the fluid is the space around them):'
            ).format(shape)
        self._solidsLabel.setText(
            heading + '\n' + '\n'.join(lines) if lines else '')
        self._solidsLabel.setVisible(bool(lines))

    def _sweptLines(self, volumes) -> list:
        """DP-9292: what Build solid extruded or revolved beside them."""
        from foammesh.core.mesh.cad_solids import swept_solids
        from foammesh.rendering.solid_volumes import describe

        try:
            found = swept_solids(self._client.case_path,
                                 list(volumes.solids()))
        except Exception:                        # noqa: BLE001 - no case yet
            return []
        return [describe(solid, None) for solid in found]

    def _farfieldCuts(self, volumes) -> str:
        """The far field's shape when it cuts every solid out, else ``''``."""
        from foammesh.core.mesh.cad_solids import (
            CaseSolids, farfield_cuts, farfield_enabled, shape_of,
        )

        try:
            db = self._client.session().state.db
            solids = list(volumes.solids())
        except Exception:                        # noqa: BLE001 - no case yet
            return ''
        farfield = farfield_enabled(db)
        if not farfield_cuts(CaseSolids(solids=solids), farfield):
            return ''
        return shape_of(farfield)

    def _solidsReady(self) -> None:
        self._retypeSolids()

    def showSolids(self, shown: bool) -> None:
        """Draw (or put away) every solid of the case as its region."""
        if not shown:
            if self._solidVolumes is not None:
                self._solidVolumes.hide()
            return
        try:
            case_path = self._client.case_path
        except Exception:                        # noqa: BLE001 - no case yet
            return
        volumes = self.solidVolumes()
        volumes.setTyping(self._solidTyping())
        volumes.request(case_path, key=_geometryKey(case_path))
        volumes.show()
        self._listSolids()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not event.spontaneous():
            self.showSolids(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous():
            self.showSolids(False)

    def _moveProseBehindHelp(self) -> None:
        """The Included sentence, through the help control DP-230 built."""
        described = self._description.text().strip()
        if self.INCLUDED_NOTE not in described:
            described = (described + ' ' + self.INCLUDED_NOTE).strip()
            self._description.setText(described)
        self._help.setDetail(described, self._prerequisites.text())

    def field_form(self, field_id, classification):
        """Put the triangular switch in Structured meshing, not Advanced.

        It is a native runner control, which routes to the folded box; the
        automatic switch it belongs with is in the guided one.
        """
        if field_id in self.STRUCTURED_FIELDS:
            return self._guided.layout()
        return None
