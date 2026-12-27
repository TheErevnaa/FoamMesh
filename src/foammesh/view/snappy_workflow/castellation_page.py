"""Snappy workflow page: ``snappy.castellation``.

Plan 30 WP-09 / F-17. The legacy Designer page wrote eleven ``castellation/*``
keys and the eight ``snappyAdvanced`` write/debug flags, all of which the task
descriptor declares, plus the two refinement collections it opened per-row
dialogs for. The collections are edited through the shared child-control table
here, which is the same editor the Gmsh size fields and curve controls use.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QLabel

from foammesh.view.facade_client import one_press, submit
from foammesh.view.widgets.folded_note import FoldedNote
from foammesh.view.workflow_controls.child_controls import ChildControlPanel
from foammesh.view.workflow_controls.field_widgets import _connect

from . import background_estimate_label, level_cell_size
from .base import SnappyTaskPage
from .refinement_outline import (
    FEATURE_BAND, SURFACE as SURFACE_ROW, VOLUME as VOLUME_ROW, VOLUME_BAND,
    RefinementOutline,
)
from .refinement_membership import (
    SURFACE, VOLUME, RefinementMembership, bound_groups, unbind_group,
)
from foammesh.core.meshing import walls_default
from foammesh.core.quantities import names_text
from .walls_default import ensure_walls_group, prepared_manifest


def model_distance() -> float:
    """A refinement distance the size of the model suggests (DP-7717), or 0.

    One figure of a twentieth of its diagonal; 0 with no geometry.
    """
    from foammesh.view.workflow_controls.effective_values import model_bounds

    bounds = model_bounds()
    size = 0.0 if bounds is None else math.dist(bounds[::2], bounds[1::2])
    return float(f'{size / 20:.1g}') if size > 0 else 0.0


class RefinementGroupPanel(ChildControlPanel):
    """A refinement table whose row editor also says what the row refines.

    DP-490 (audit MA-04). The levels on a row are read only for the geometry
    rows bound to it, so the editor that sets the levels sets the binding too:
    the membership list is loaded for the row the editor opens on and written
    once the facade has accepted the row, when a new group has its id.
    """

    def __init__(self, facade_client, collection_id, title, kind, **kwargs):
        self.membership = RefinementMembership(facade_client, kind)
        annotations = dict(kwargs.pop('annotations', None) or {})
        annotations['group_name'] = self.membership
        super().__init__(facade_client, collection_id, title,
                         annotations=annotations, **kwargs)
        self._kind = kind
        for key in self._POINT:
            editor = self._editors.get(key)
            if editor is None:
                continue
            editor.valueChanged.connect(self._pointTyped)
            line = getattr(editor.editor, 'lineEdit', None)
            if callable(line):
                # A 0 typed over the 0 that stands there changes no value.
                _connect(line(), self._pointTyped)
            editor.reset_button.clicked.connect(self._pointReset)

    #: DP-8088. The point a cell zone is chosen by, and the mark that says a
    #: person gave it: a new group holds 0, 0, 0 and has no point.
    _POINT = ('zone_inside_point.x', 'zone_inside_point.y',
              'zone_inside_point.z')
    _POINT_MARK = 'zone_inside_point_set'

    def _byPoint(self, values) -> bool:
        mode = values.get('zone_mode')
        return str(getattr(mode, 'value', mode)) == 'insidePoint'

    def _pointTyped(self, *_args) -> None:
        self._editors[self._POINT_MARK].set_value(True)

    def _pointReset(self, *_args) -> None:
        if not any(self._editors[key].value() for key in self._POINT):
            self._editors[self._POINT_MARK].set_value(False)

    def _load_selected(self) -> None:
        super()._load_selected()
        index = self._selected_index()
        if self._POINT_MARK in self._editors and index >= 0:
            row = self._rows[index]
            if not (self._byPoint(row)
                    or any(self._editors[key].value()
                           for key in self._POINT)):
                self._editors[self._POINT_MARK].set_value(False)

    def _validated_child_values(self):
        values = super()._validated_child_values()
        if not values or self._POINT_MARK not in values:
            return values
        if not self._byPoint(values):
            # Not read, so nothing is said about it.
            values.pop(self._POINT_MARK)
        elif ('zone_mode' in self.unread_rows()
                and not values[self._POINT_MARK]
                and not any(values.get(key) for key in self._POINT)):
            # The surfaces make no cell zone, so the choice is not on the
            # form, and OK would be refused for a point nobody can give.
            values.pop('zone_mode')
            values.pop(self._POINT_MARK)
        return values

    def open_add_dialog(self) -> None:
        self.membership.load(None)
        super().open_add_dialog()

    def open_edit_dialog(self, *args) -> None:
        if self.selected_key() is None:
            return
        self.membership.load(self.selected_key())
        super().open_edit_dialog(*args)

    def _run(self, operation: str, parameters: dict) -> None:
        """The inherited write, followed by the binding it implies."""
        kind = operation.rsplit('.', 1)[-1]
        # Plan 37 UF3 DP-1035. Tracked from the press to the binding that
        # follows it, so Proceed waits for both and the task hears of them.
        write = self._open_write()
        # DP-7994. Read at the press: the answer comes after the table was
        # drawn again, and after an editor opened meanwhile.
        choice = self.membership.choice()

        def ran(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                self._close_write(write, False, result)
                return
            payload = getattr(result, 'payload', None) or {}
            group = (payload.get('entity_id') if kind == 'create'
                     else parameters.get('entity_id'))

            # DP-1190. A binding the facade refused (a step that locked
            # while the editor was open) is reported, not dropped: the table
            # is re-read either way, so it shows what the case holds.
            refusals, ticked = [], choice.checked

            def finished() -> None:
                self.refresh()
                self.childrenChanged.emit()
                if refusals:
                    self._groupStored(write, group, ticked)
                    self._close_write(write, False, refusals[0])
                else:
                    self._close_write(write, True)

            if kind == 'remove':
                unbind_group(self._client, self._kind,
                             parameters.get('entity_id'), then=finished,
                             refused=refusals.append)
            else:
                self.membership.commit(group, then=finished,
                                       refused=refusals.append,
                                       choice=choice)

        with one_press(self._client, operation):
            self._track_write(write, submit(
                self._client, operation, parameters, then=ran))

    def fresh_value(self, key: str, descriptor):
        # DP-9044. A distance-mode group started at 1 m on every model.
        if key == 'distance':
            size = model_distance()
            if size:
                return size
        return super().fresh_value(key, descriptor)


class BandPanel(ChildControlPanel):
    """A band table whose new row starts on the group it was added under.

    Plan 40 UXD9 (#44). The outline sets ``preferred_group`` to the group the
    reader had selected before it opens the editor.
    """

    preferred_group = ''

    def fresh_value(self, key: str, descriptor):
        # DP-7717. With nothing selected the first group, not an empty box,
        # and a distance the size of the part suggests, not always 1 m.
        if key == 'group_name':
            groups = [option[1] for option in self._choices.get(key, ())]
            return self.preferred_group or next(
                (value for value in groups if value), '')
        if key == 'distance':
            size = model_distance()
            if size:
                return size
        return super().fresh_value(key, descriptor)


class SnappyCastellationPage(SnappyTaskPage):
    """Refinement levels and the cell-count ceilings that bound them."""

    task_id_default = 'snappy.castellation'
    run_stage = 'castellation'

    #: Plan 33 OF-05. MEASURED at a 560 px settings column: eight columns in
    #: 480 px of table scrolled 435 px sideways, and a fifth column still
    #: scrolls 312, so four is what this width holds. These four are the
    #: refinement a row asks for; the angles, the patch groups and the zone
    #: mode are read one row at a time, which is what the row editor is.
    #: DP-570 (0924 rerun follow-up). MEASURED at the 360 px settings column
    #: a window under 1600 px wide gets: the stretched last column fell below
    #: its own heading on both tables -- `Feature edge refinement level` to
    #: 73 px of 128, `Volume refinement level` to 104 of 128. A surface row is
    #: read by its level range and a volume row by its mode and level, so the
    #: feature edge level and the distance are in the row editor, and the
    #: group name takes the room left over.
    SURFACE_COLUMNS = ('group_name',
                       'surface_refinement.minimum_level',
                       'surface_refinement.maximum_level')
    VOLUME_COLUMNS = ('group_name', 'mode', 'volume_refinement_level')
    #: C31-11. A band grades the feature refinement of one surface group with
    #: distance, so it is read next to that group's row.
    BAND_COLUMNS = ('group_name', 'distance', 'level')
    #: DP-1251. The level fields each collection's row editor carries, every
    #: one of which gets a live "Cell size at level N" readout under it and a
    #: tooltip on its table column.
    SURFACE_LEVELS = ('surface_refinement.minimum_level',
                      'surface_refinement.maximum_level',
                      'feature_edge_refinement_level')
    VOLUME_LEVELS = ('volume_refinement_level',)
    BAND_LEVELS = ('level',)

    #: Plan 40 UXD9 (#38). How the surfaces are searched and how narrow a gap
    #: counts as closed act when castellation intersects the base grid with
    #: them, so they are edited here; they sat on Domain & regions, a page
    #: that runs before the base grid exists. Written into every ``geometry``
    #: entry of snappyHexMeshDict.
    extra_field_ids = (
        'meshing.geometry.gap_detection',
        'meshing.geometry.gap_width',
        'meshing.geometry.tolerance',
        'meshing.geometry.max_tree_depth',
        'meshing.geometry.min_quality',
    )

    #: DP-517. `CaseBuilder._gap_width` reads the width only while the
    #: switch is on, so the box is live only then.
    _GAP_SWITCH = 'meshing.geometry.gap_detection'
    _GAP_WIDTH = 'meshing.geometry.gap_width'
    _MAX_GLOBAL = 'meshing.castellation.max_global_cells'

    def reload_values(self) -> None:
        super().reload_values()
        self._syncGapWidth()

    def _on_field_changed(self, field_id: str, value) -> None:
        super()._on_field_changed(field_id, value)
        if field_id == self._GAP_SWITCH:
            self._syncGapWidth()
        if field_id == self._MAX_GLOBAL:
            # DP-2401. The budget advisory follows the number as it is typed.
            self.refresh_estimate()

    def _syncGapWidth(self) -> None:
        """Gap width is editable only while Close narrow gaps is on.

        The switch's own box is read, not the stored value, so ticking it
        enables the width before Apply. The row stays -- a greyed width says
        what the switch will bring -- and applicability
        (`FieldEditor.setApplicability`) still owns whether it is shown.
        """
        switch = self._editors.get(self._GAP_SWITCH)
        width = self._editors.get(self._GAP_WIDTH)
        if switch is None or width is None:
            return
        live = (bool(switch.value()) and width.applies()
                and not width.descriptor.read_only)
        width.editor.setEnabled(live)
        width.label.setEnabled(live)
        width.unit_label.setEnabled(live)

    def build_sections(self, layout) -> None:
        # DP-1251. One base cell for the four tables, re-read on each page
        # refresh and each time a row editor opens (see `level_cell_size`).
        self.cell_size_source = level_cell_size.BaseCellSource()
        # Plan 33 OF-05. The three tables open the column, in front of the
        # ceilings and flags the task declares: what is refined is the
        # decision this page is for, and how far the refiner may go before it
        # gives up is the setting behind it. The two paragraphs that used to
        # stand above and between the tables are on the tables they described,
        # where a reader who wants them can ask.
        self.surface_panel = RefinementGroupPanel(
            self._client, 'meshing.castellation.surface_refinements',
            self.tr('Surface refinement'), SURFACE,
            columns=self.SURFACE_COLUMNS, parent=self, stretch='group_name')
        self.surface_panel.setToolTip(self.tr(
            'Splits base grid cells near a surface. Each level halves the '
            'cell size there, so a level costs roughly eight times the cells '
            'of the one before it.'))
        self.surface_panel.childrenChanged.connect(self.refresh_keeping_edits)
        layout.insertWidget(0, self.surface_panel)

        self.volume_panel = RefinementGroupPanel(
            self._client, 'meshing.castellation.volume_refinements',
            self.tr('Volume refinement'), VOLUME,
            columns=self.VOLUME_COLUMNS, parent=self, stretch='group_name')
        self.volume_panel.setToolTip(self.tr(
            'Splits base grid cells inside a named region rather than near a '
            'surface. A wake or a gap is resolved where no surface runs '
            'through it.'))
        self.volume_panel.childrenChanged.connect(self.refresh_keeping_edits)
        layout.insertWidget(1, self.volume_panel)

        self.band_panel = BandPanel(
            self._client, 'meshing.castellation.feature_bands',
            self.tr('Feature refinement bands'), columns=self.BAND_COLUMNS,
            parent=self, choice_sources={'group_name': self._group_choices})
        self.band_panel.setToolTip(self.tr(
            'Grades the feature edge refinement of one surface group with '
            'distance: one row per step, each reaching further and refining '
            'less. A group with no bands keeps the single level on its '
            'surface refinement row.'))
        self.band_panel.childrenChanged.connect(self.refresh_keeping_edits)
        layout.insertWidget(2, self.band_panel)

        # DP-586 (field audit 0924 snappy-front D13). The volume distance
        # ramp was in the schema and the writer with no workflow control.
        self.volume_band_panel = BandPanel(
            self._client, 'meshing.castellation.volume_bands',
            self.tr('Volume distance bands'), columns=self.BAND_COLUMNS,
            parent=self,
            choice_sources={'group_name': self._volume_group_choices})
        self.volume_band_panel.setToolTip(self.tr(
            'Grades a distance-mode volume group: one row per step, each '
            'reaching further and refining less. The distance and level of '
            'the group itself is one more step; a group in another mode '
            'ignores its bands.'))
        self.volume_band_panel.childrenChanged.connect(self.refresh_keeping_edits)
        layout.insertWidget(3, self.volume_band_panel)

        # DP-1251. MEASURED before: the four row editors asked for six level
        # fields between them and said nothing about the cell any of them
        # makes; the legacy dialogs had said it since R175.
        self.level_readouts = {}
        for panel, keys in ((self.surface_panel, self.SURFACE_LEVELS),
                            (self.volume_panel, self.VOLUME_LEVELS),
                            (self.band_panel, self.BAND_LEVELS),
                            (self.volume_band_panel, self.BAND_LEVELS)):
            self.level_readouts[panel.collection_id] = (
                level_cell_size.attach_readouts(
                    panel, keys, self.cell_size_source))

        # Plan 40 UXD9 (#44). One outline and one *Add refinement* chooser
        # stand for the four tables; the tables stay as the editors behind
        # it and are not drawn.
        for panel in (self.surface_panel, self.volume_panel, self.band_panel,
                      self.volume_band_panel):
            panel.setVisible(False)
        #: DP-7148. ``{(kind, key)}`` of the groups bound to nothing, as
        #: ``sync_unbound_groups`` last read them; the outline marks them.
        self._unboundRows = frozenset()
        self.outline = RefinementOutline({
            SURFACE_ROW: self.surface_panel, VOLUME_ROW: self.volume_panel,
            FEATURE_BAND: self.band_panel, VOLUME_BAND: self.volume_band_panel,
        }, self, unbound=lambda: self._unboundRows)
        # DP-7148. The Refinement step re-reads the tables without this
        # page's own refresh; whether a group is bound is read again then,
        # once for the lot (it reads the configuration).
        # A timer of the page's own (not ``QTimer.singleShot``, whose queued
        # call would hold the page after it is closed: DP-6407).
        self._unboundSync = QTimer(self)
        self._unboundSync.setSingleShot(True)
        self._unboundSync.setInterval(0)
        self._unboundSync.timeout.connect(self.sync_unbound_groups)
        for panel in (self.surface_panel, self.volume_panel):
            panel.rowsRead.connect(self._unboundSync.start)
        layout.insertWidget(0, self.outline)

        # DP-490. A group bound to no geometry is saved, listed with its
        # levels, and never written: said here, where the list reads as
        # though it were configured. Hidden while every group refines
        # something, so an empty or complete page says nothing.
        self.unbound_label = QLabel()
        self.unbound_label.setObjectName('castellationUnboundGroups')
        self.unbound_label.setWordWrap(True)
        self.unbound_label.setVisible(False)
        layout.insertWidget(5, self.unbound_label)  # DP-586: after the bands
        # DP-8118. And the other way round: the walls no group refines.
        self.bare_walls_label = QLabel()
        self.bare_walls_label.setObjectName('castellationBareWalls')
        self.bare_walls_label.setWordWrap(True)
        self.bare_walls_label.setVisible(False)
        layout.insertWidget(6, self.bare_walls_label)
        self.sync_unbound_groups()
        # Plan 37 #7. The cells this stage starts from and the RAM they take,
        # the same estimate the base-grid page shows.
        # Plan 44 FX2. One line until opened: its four wrapped lines took
        # Castellation past the 300 px sheet on a meshed case (G-FITS-1).
        self.estimate_label = FoldedNote(self)
        background_estimate_label.prepare(self.estimate_label, 'castellationBackgroundEstimate')
        layout.insertWidget(7, self.estimate_label)
        self.refresh_estimate()
        # Plan 41 GN25c. The Automatic Sizing card opens the page: the field
        # proposes the levels, bands and limits the tables and the ceilings
        # below carry, and badges them.
        from foammesh.view.sizing.automatic_sizing_card import (
            AutomaticSizingCard)
        self.sizing_card = AutomaticSizingCard(self._client, 'snappy', self)
        self.sizing_card.applied.connect(self.refresh_keeping_edits)
        self.adoptPanel(self.sizing_card)   # DP-7245: its edits are the page's
        layout.insertWidget(0, self.sizing_card)
        # Plan 44 MF27. The card is a tool a reader opens on purpose; open,
        # its 309 px took this step past the 300 px sheet. One press away.
        from .sheet_folds import fold_sizing_card
        self._sizingFold = fold_sizing_card(self, layout, self.sizing_card)

    def sizingBadgePanels(self) -> list:
        return [getattr(self, name) for name in (
            'surface_panel', 'volume_panel', 'band_panel',
            'volume_band_panel') if hasattr(self, name)]

    def refresh(self) -> None:
        source = getattr(self, 'cell_size_source', None)
        if source is not None:
            # DP-1251. The base grid may have changed since the last visit;
            # if it has, the level tooltips on the four tables are re-said.
            before = source.base()
            if source.refresh() != before:
                for name in ('surface_panel', 'volume_panel', 'band_panel',
                             'volume_band_panel'):
                    panel = getattr(self, name, None)
                    if panel is not None:
                        panel.refresh()
        super().refresh()
        # Plan 40 UXA2. The walls group is made on whichever of the two
        # pages is opened first, once per case.
        ensure_walls_group(self._client, then=self._refresh_groups)
        self.sync_unbound_groups()
        self.refresh_estimate()
        outline = getattr(self, 'outline', None)
        if outline is not None:
            outline.refresh()
        card = getattr(self, 'sizing_card', None)
        if card is not None:
            card.refresh()

    def _refresh_groups(self) -> None:
        panel = getattr(self, 'surface_panel', None)
        if panel is not None:
            panel.refresh()
        self.sync_unbound_groups()
        outline = getattr(self, 'outline', None)
        if outline is not None:
            outline.refresh()

    def refresh_estimate(self):
        """Plan 37 #7: the base-grid page's estimate, said here too."""
        return background_estimate_label.show(
            getattr(self, 'estimate_label', None), self._client,
            getattr(self, '_pending', None), budget=True)

    def unbound_groups(self) -> list:
        """The names of the refinement rows no geometry row is bound to."""
        try:
            configuration = self._client.configuration() or {}
        except Exception:                                    # noqa: BLE001
            configuration = {}
        names = []
        unbound = set()
        for panel_name, kind in (('surface_panel', SURFACE),
                                 ('volume_panel', VOLUME)):
            panel = getattr(self, panel_name, None)
            if panel is None:
                continue
            bound = bound_groups(configuration, kind)
            for row in panel.rows():
                if str(row.get('__key__')) in bound:
                    continue
                names.append(str(row.get('group_name') or row.get('__key__')))
                unbound.add((kind, str(row.get('__key__'))))
        self._unboundRows = frozenset(unbound)
        return names

    def sync_bare_walls(self) -> None:
        """DP-8118. Say which walls no refinement group holds."""
        label = getattr(self, 'bare_walls_label', None)
        if label is None:
            return
        try:
            names = walls_default.walls_without_group(
                self._client.configuration() or {},
                prepared_manifest(self._client))
        except Exception:                                    # noqa: BLE001
            names = []
        label.setText(walls_default.without_group_sentence(names))
        label.setVisible(bool(names))

    def sync_unbound_groups(self) -> None:
        self.sync_bare_walls()
        label = getattr(self, 'unbound_label', None)
        if label is None:
            return
        before = getattr(self, '_unboundRows', frozenset())
        names = self.unbound_groups()
        outline = getattr(self, 'outline', None)
        if outline is not None and self._unboundRows != before:
            outline.refresh()        # DP-7148: the rows carry the mark
        label.setText(self.tr(
            'Refines nothing yet, so it is not written to the mesher: %s. '
            'Edit the row and choose the geometry it refines.')
            % names_text(names))
        label.setVisible(bool(names))

    def _group_choices(self) -> list:
        """The surface refinement groups a band may be attached to.

        A band that names a group with no surface refinement row is never
        read, and nothing about the dictionary says so, so the field is a
        picker over the rows that exist rather than a free-text name.
        """
        return [(str(row.get('group_name') or ''),
                 str(row.get('group_name') or ''),
                 self.tr('Surface refinement group'), True)
                for row in self.surface_panel.rows()
                if str(row.get('group_name') or '').strip()]

    def _volume_group_choices(self) -> list:
        """DP-586: the volume refinement groups a distance band may name."""
        return [(str(row.get('group_name') or ''),
                 str(row.get('group_name') or ''),
                 self.tr('Volume refinement group'), True)
                for row in self.volume_panel.rows()
                if str(row.get('group_name') or '').strip()]
