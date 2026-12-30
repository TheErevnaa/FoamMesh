"""Snappy workflow page: ``snappy.layers``.

Plan 30 WP-09 / F-17. The legacy Designer page wrote nineteen ``addLayers/*``
keys, all declared on this task, and edited the per-patch layer groups through
a dialog. The groups are a registered collection (``addLayers/layers``) and are
edited here through the shared child-control table, which surfaces WP-11's
``layer_policy`` (F-42) directly: a patch can be told to grow layers, to freeze
at none, or to inherit, and ``surface_layers`` may legitimately be 0.

Plan 32 W4 adds the default. A layers step with no group at all wrote
``addLayersControls { layers { } }``, which OpenFOAM 13 reads as a request for
nothing: the stage ran, reported success and changed no cell (DP-112). The
boundary roles the Geometry step already authored say which boundary a layer
belongs on, so when this page opens on a case with no group the wall
boundaries become one, it is stored rather than proposed, and the page names
the boundaries it chose.
"""
from __future__ import annotations

import logging

from PySide6.QtWidgets import QHeaderView, QLabel

from foammesh.core.geometry.boundary_roles import (
    boundaries_from_manifest, default_layer_pattern, default_layer_targets,
    defaulted_targets_sentence, flat_boundaries)
from foammesh.core import display_unit
from foammesh.core.layer_patterns import (
    BLOCK_FACE_NAMES, CORRECT_THE_PATTERN, renamed_pattern)
from foammesh.core.facade.default_layers import (
    drawn_boundaries, names_written, surface_groups)
from foammesh.core.quantities import names_text, names_tip
from foammesh.core.meshing.layers import (
    in_the_other_kind, thickness_is_share)
from foammesh.view.configuration_read import counting_the_pairs_of_now
from foammesh.view.facade_client import (
    keeps_still, one_press, query, submit)
from foammesh.view.widgets.folded_note import FoldedNote, FoldedNotes
from foammesh.view.widgets.only_walls_note import (
    OnlyWallsNote, outer_domain_on, seeds_inside_the_model)
from foammesh.view.workflow_controls.child_controls import (
    ChildControlPanel, _document)
from foammesh.view.workflow_controls.task_page import FilledInItsOwnTurn
from foammesh.view.workflow_controls.y_plus_helper import (
    YPlusButton, fill_editor, prompts as y_plus_prompts)

from .base import SnappyTaskPage
from .mesher_limits import MesherLimitsGroup, fold_limits
from .layer_membership import (
    BY_PATTERN, LayerMembership, begin_group_write, bound_layer_groups,
    bound_layer_names,
    end_group_write, hold_binding, release_binding, split_entry,
    unbind_layer_group,
)
from .layer_pattern_preview import (
    LayerPatternPreview, candidate_patch_names,
)

logger = logging.getLogger(__name__)


# Plan 50 IP8 (DP-6233). The DP-2402 staged-mesh advisory is gone. It told a
# stage-by-stage user to finish with Run to end "so every phase runs in one
# snappyHexMesh pass", but Run to end has run castellation, snap and layers as
# separate calls since DP-1234 (measured: the same cells either way), so there
# is no such pass to finish with and the advice can never be true.

#: DP-2403. Legacy completion wording, kept: snappyHexMesh exits successfully
#: even when it rejected every layer, so the page says what the mesh got.
PARTIAL_LAYERS_HEADING = (
    'Boundary layers were applied, but not every requested layer could be '
    'added:')

#: Task states in which the layers stage has produced the mesh on screen.
_RAN_STATES = ('passed', 'warning', 'completed')


def result_notes(coverage, state: str, locked: bool = False) -> str:
    """What the layers just grown fell short of, or a blank.

    *coverage* is the ``mesh.layer_coverage`` payload. Nothing is said before
    the stage has run (an unmeasured or reopened step has no result to
    qualify) and a complete result says nothing, however it was run.
    """
    if not isinstance(coverage, dict) or not coverage.get('measured', True)             or not coverage.get('patches'):
        return ''
    if state not in _RAN_STATES and not locked:
        return ''
    from foammesh.core.quality import layer_shortfall_line
    from foammesh.core.quality.layer_report import (
        MERGED_REMEDY, merged_line, not_grown_advices)

    partial = ''
    warnings = [display_unit.in_text(item)
                for item in coverage.get('warnings') or ()
                if str(item).strip()]
    line = layer_shortfall_line(coverage)
    if warnings or line:
        body = warnings or [line[0].upper() + line[1:] + '.']
        partial = PARTIAL_LAYERS_HEADING + '\n- ' + '\n- '.join(body)
        # DP-8246. Once: the line of a surface mostly says it already.
        advice = [item for item in not_grown_advices(coverage)
                  if item not in partial]
        if advice:
            partial += '\n' + ' '.join(advice)
    if merged := merged_line(coverage):                         # DP-8160
        partial = (f'{partial}\n- {merged[0].upper()}{merged[1:]}. '
                   f'{MERGED_REMEDY}').lstrip()
    return partial


def result_summaries(partial: str) -> str:
    """The one-line summary of :func:`result_notes`.

    Plan 44 FX2. Folded, the shortfall leads with what fell short (the
    patches and their counts) rather than with the heading; the line opens
    to the note in full.
    """
    if not partial:
        return ''
    bodies = [line[2:].strip() for line in partial.splitlines()
              if line.startswith('- ')]
    return '; '.join(bodies)


#: Plan 37 UF2 (DP-1028). Whether this case has had its default group.
DEFAULTED_FIELD = 'meshing.layers.defaulted'


def case_was_defaulted(client) -> bool:
    """Whether the case records that it already had its default group."""
    try:
        configuration = client.configuration() or {}
    except Exception:                            # noqa: BLE001 - advisory only
        return False
    layers = configuration.get('addLayers')
    return bool(isinstance(layers, dict) and layers.get('defaulted'))


#: DP-6533. The page field that says how the layer groups are sized.
FIRST_LAYER_MODE_FIELD = 'meshing.layers.first_layer_mode'


def first_layer_height_mode(client, live=None) -> bool:
    """DP-6533. Whether every group is sized by the case's first-layer height.

    *live* (the Layers page's own Layer sizing box) answers first, so a mode
    chosen and not yet applied with Update counts. Without it the stored
    value is read through ``field_values`` -- one value from the read-only
    view, not ``client.configuration()``, a whole document build that took
    5 s on the GUI thread after a 500-surface import (DP-6341) and ran on
    every ``applyRelevance``.
    """
    mode = None
    if live is not None:
        try:
            mode = live()
        except Exception:                        # noqa: BLE001 - advisory only
            mode = None
    if mode is None:
        try:
            mode = (client.field_values((FIRST_LAYER_MODE_FIELD,)) or {}).get(
                FIRST_LAYER_MODE_FIELD)
        except Exception:                        # noqa: BLE001 - advisory only
            return False
    return str(getattr(mode, 'value', mode)) == 'first_layer_height'


def remember_defaulted(client, then=None) -> None:
    """Record, once, that the case has had its say about layer groups.

    DP-1028. Written when the page makes the default group and when a user
    removes a group, so an empty list afterwards is the user's answer rather
    than an invitation to make "Walls" again.
    """
    if case_was_defaulted(client):
        if then is not None:
            then()
        return
    submit(client, 'configuration.patch', {'patch': {DEFAULTED_FIELD: True}},
           then=lambda _result: then() if then is not None else None)


def model_bounds():
    """The extent of the model on screen as six numbers, or ``None``."""
    try:
        from foammesh.app import app
        extent = app.window.geometryManager.getSurfaceBounds()
        return None if extent is None else tuple(extent.toTuple())
    except Exception:                            # noqa: BLE001 - no window
        return None


def prepared_manifest(client) -> dict:
    """The surface groups of the prepared geometry; empty with none."""
    try:
        payload = query(client, 'geometry.prepared.current', {}).payload or {}
    except Exception:                            # noqa: BLE001 - advisory only
        return {}
    prepared = payload.get('prepared')
    if not isinstance(prepared, dict):
        return {}
    manifest = prepared.get('group_manifest')
    if not isinstance(manifest, dict) or not manifest:
        manifest = prepared if 'groups' in prepared else {}
    return manifest


def patch_groups(client):
    """The groups that name the patches of the case, as the writer has them:
    those prepared, else those the next preparation makes (DP-8304)."""
    groups = prepared_manifest(client).get('groups')
    if groups:
        return groups
    try:
        return surface_groups(client.session().case_path, client.view())
    except Exception:                            # noqa: BLE001 - no open case
        return ()


class LayerGroupPanel(ChildControlPanel):
    #: DP-9368. Where the columns do not fit, the worded ones share the room.
    WORDED = ('group_name', 'patch_pattern', 'layer_policy')

    def _fit_headings(self) -> None:
        self._unwrapCells()
        super()._fit_headings()
        self._wrapCells()

    def _unwrapCells(self) -> None:
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(self._stretch,
                                    QHeaderView.ResizeMode.Stretch)
        for row in range(self.table.rowCount()):
            for column in range(self.table.columnCount()):
                item = self.table.item(row, column)
                if item is not None and '\u200b' in item.text():
                    item.setText(item.text().replace('\u200b', ''))
            self.table.setRowHeight(
                row, self.table.verticalHeader().defaultSectionSize())
        header.resizeSections()

    def _wrapCells(self) -> None:
        """DP-9368. At 1280 x 720 the table scrolled sideways: the worded
        columns take what the number leaves and wrap, whole in the tooltip."""
        table, header = self.table, self.table.horizontalHeader()
        worded = [column for column, key in enumerate(self._columns)
                  if key in self.WORDED]
        wrap = header.wrapping()
        need = [self._column_need(column, wrap)
                for column in range(len(self._columns))]
        room = table.viewport().width()
        if sum(need) <= room or not worded or not table.rowCount():
            return
        least = {column: header.measure(column, True).width()
                 for column in worded}
        spare = (room - sum(need) + sum(need[column] for column in worded)
                 - sum(least.values()))
        if spare < 0:
            return
        extra = {column: max(need[column] - least[column], 0)
                 for column in worded}
        total = sum(extra.values()) or 1
        header.setMinimumSectionSize(self._base_minimum_section())
        for column in worded:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            header.resizeSection(
                column, least[column] + spare * extra[column] // total)
        for row in range(table.rowCount()):
            for column in worded:
                item = table.item(row, column)
                if item is None:
                    continue
                if not item.toolTip():
                    item.setToolTip(item.text())
                # A pattern has no spaces: it may break after each bar.
                item.setText(item.text().replace('|', '|\u200b'))
        table.resizeRowsToContents()
        self._fit_table_height()

    """The layer group table, whose row editor also says what it covers.

    DP-524. A group on the default ``geometry`` selector is written only for
    the geometry rows bound to it, so the editor that sets its layers sets
    the binding too -- the same shape as DP-490's refinement groups. The
    membership list sits under ``Selects patches by`` and is written once the
    facade has accepted the row, when a new group has its id.
    """

    def __init__(self, facade_client, collection_id, title, **kwargs):
        self._turned, self._unturned = {}, {}
        # DP-6533. The page's live Layer sizing value (None: read the case).
        self._heightModeSource = kwargs.pop('height_mode_source', None)
        self.membership = LayerMembership(
            facade_client, selector=self._selectorValue)
        annotations = dict(kwargs.pop('annotations', None) or {})
        annotations['patch_selector'] = self.membership
        # Plan 43 LY13 D1 (C-134). The y+ helper stands under the first-layer
        # box, which is shown only on the thickness models that read it.
        self.yplus_button = YPlusButton(self._fillFirstLayer)
        annotations['first_layer_thickness'] = self.yplus_button
        super().__init__(facade_client, collection_id, title,
                         annotations=annotations, **kwargs)
        editor = self.editor('patch_selector')
        if editor is not None:
            editor.valueChanged.connect(self.membership.syncSelector)

    #: DP-6533. The group fields the case-wide first-layer height replaces
    #: (``CaseBuilder._layer_entry``: every growing group gets the case's
    #: height, ratio and count, ``relativeSizes false``). The group's own
    #: count still freezes it at 0, so it stays. Hidden, never cleared
    #: (Plan 43 LY13 D1), so switching back to relative sizing finds them.
    HEIGHT_MODE_UNREAD = frozenset({
        'thickness_model', 'relative_sizes', 'first_layer_thickness',
        'final_layer_thickness', 'thickness', 'expansion_ratio',
        'min_thickness'})

    # -- DP-8100: lengths, or shares of the cell at the wall ----------------- #

    #: The boxes that hold a length while Relative sizes is off, and what says
    #: which of the two they hold.
    THICKNESSES = frozenset({
        'first_layer_thickness', 'final_layer_thickness', 'thickness',
        'min_thickness'})
    THICKNESS_KINDS = frozenset({'relative_sizes', 'thickness_model'})

    def followNewNames(self, names: dict) -> None:
        """DP-8522. Surfaces were renamed, old name to new: a group in the
        open form, or waiting for it, names them as the stored groups do."""
        def renamed(values):
            if not (values or {}).get('patch_pattern'):
                return values
            return {**values, 'patch_pattern': renamed_pattern(
                values['patch_pattern'], names)}

        def row(opened):
            return opened and (opened[0], renamed(opened[1]),
                               renamed(opened[2]))

        for form in {id(form): form for form in (
                *(write.get('form') for write in
                  self.__dict__.get('_pending_writes') or ()),
                *(form for form, _reason in self._waitingForms()))
                if form}.values():
            form.update(values=renamed(form['values']),
                        before=renamed(form['before']), row=row(form['row']))
        editor = self._editors.get('patch_pattern')
        if editor is None or (self.editTarget() is None
                              and self._formOpenNow() is None):
            return
        self._openedRow = row(self._openedRow)
        self._openValues = renamed(self._openValues)
        typed = editor.value()
        if renamed_pattern(typed, names) != str(typed or ''):
            editor.set_value(renamed_pattern(typed, names))
            self.refreshRowNotes()

    def _build_field_editor(self, key, descriptor):
        if key in self.THICKNESSES:
            descriptor = descriptor.as_length()
        editor = super()._build_field_editor(key, descriptor)
        if key in self.THICKNESS_KINDS:
            editor.valueChanged.connect(self._turnThicknessKinds)
        return editor

    def _isShare(self, key: str) -> bool:
        """Whether *key* holds a share of the cell in the open group."""
        return thickness_is_share(
            key, self.editor('thickness_model').value(),
            bool(self.editor('relative_sizes').value()))

    def _sayThicknessKinds(self, *_args) -> None:
        for key in self.THICKNESSES:
            self.editor(key).setReadsShare(self._isShare(key))

    #: DP-8186. ``{box: (its number before the switch, the one after)}``, so
    #: switching back gives the first again, and the boxes that could not be
    #: turned, with the number they hold: those are left to the case.
    _turned: dict
    _unturned: dict

    def _readWallLevels(self) -> None:
        """DP-8223. Of a large geometry, begun here, so that the switch finds
        the cell; what comes before that is left to the case."""
        from foammesh.core.engine.snappy import read_wall_levels
        try:
            read_wall_levels(self._client.view(), model_bounds())
        except Exception:                        # noqa: BLE001 - not needed
            logger.debug('the wall levels were not read', exc_info=True)

    def _wallCell(self):
        """The smallest cell at the walls of the open group, or ``None``."""
        from foammesh.core.engine.snappy import layer_wall_cell
        try:
            if self.membership.byGeometry():
                walls, pattern = [split_entry(entry)[0] for entry in
                                  self.membership.checked()], ''
                groups = ()
            else:
                walls, pattern = (), str(
                    self.editor('patch_pattern').value() or '')
                groups = patch_groups(self._client)
            return layer_wall_cell(
                self._client.view(), model_bounds(), walls, pattern, groups)
        except Exception:                        # noqa: BLE001 - not known
            return None

    def _turnThicknessKinds(self, *_args) -> None:
        """The person changed what the boxes hold: each keeps its thickness.

        DP-8186. Relative sizes switched off left 0.5 of the wall cell as
        half a metre.
        """
        turned = [key for key in self.THICKNESSES
                  if self.editor(key).readsShare() != self._isShare(key)]
        cell = self._wallCell() if turned else None
        self._sayThicknessKinds()
        for key in turned:
            editor = self.editor(key)
            held = editor.value()
            before, after = self._turned.pop(key, (None, None))
            if key in self._unturned:
                self._unturned.pop(key)              # back as it was
                continue
            if after is None or held != after:
                if cell is None:
                    self._unturned[key] = held
                    continue
                before = in_the_other_kind(held, self._isShare(key), cell)
            editor.set_value(before)
            self._turned[key] = (held, editor.value())

    def child_values(self) -> dict:
        values = super().child_values()
        for key, held in self._unturned.items():
            if values.get(key) == held:
                values.pop(key)
        return values

    def refreshRowNotes(self) -> None:
        self._sayThicknessKinds()          # another row was put in the boxes
        self._turned = {}
        self._readWallLevels()
        super().refreshRowNotes()

    def _valueWords(self, name: str, value) -> str:
        if (name in self.THICKNESSES and value is not None
                and not self.editor(name).readsShare()):
            return display_unit.typed_length(float(value))
        return super()._valueWords(name, value)

    def unread_rows(self) -> frozenset:
        out = set(ChildControlPanel.unread_rows(self))
        if first_layer_height_mode(
                self._client, getattr(self, '_heightModeSource', None)):
            out |= self.HEIGHT_MODE_UNREAD
        return frozenset(out)

    def heightModeChanged(self) -> None:
        """DP-6533. The Layer sizing mode is a relevance source: an open
        group editor shows or hides the rows it replaces as it changes."""
        dialog = getattr(self, '_dialog', None)
        if dialog is not None:
            dialog.applyRelevance()

    def _relativeSizesNote(self, metres: float) -> str:
        """Why the estimate cannot be entered, or ``''`` when it can.

        ``relativeSizes`` makes the box a fraction of the local cell size
        rather than a length, and an absolute height in it would be read as a
        multiple of the cell, so a relative group is told so instead.
        """
        if not self._isShare('first_layer_thickness'):
            return ''
        return self.tr(
            'First-layer height: {0}\n'
            'The layer sizes are '
            'relative to the local cell size, so this length '
            'was not entered. Turn off the relative sizes '
            'setting to enter lengths.').format(
                display_unit.format_length(metres))

    def _fillFirstLayer(self, metres: float) -> bool:
        """Write the estimated height into the group editor's own box."""
        editor = self.editor('first_layer_thickness')
        if editor is None:
            return False
        note = self._relativeSizesNote(metres)
        if note:
            from widgets import async_message_box as messages
            messages.information(
                self, self.tr('Estimated first-layer height'), note)
            return False
        fill_editor(editor, metres)
        return True

    def estimateFirstLayer(self, target_yplus: float, velocity: float,
                           density: float, viscosity: float, length: float,
                           apply: bool = False) -> dict:
        """The y+ helper without its five dialogs (Plan 48 PA5).

        The same maths the button uses (``first_layer_height``); with
        ``apply`` the height goes where the button puts it -- into the group
        editor's own first-layer box -- or the relative-sizes sentence says
        why it did not, without the message box.
        """
        from foammesh.core.mesh.sizing import first_layer_height
        values = (target_yplus, velocity, density, viscosity, length)
        for (label, _default), value in zip(y_plus_prompts(), values):
            if not 1e-12 <= float(value) <= 1e12:
                raise ValueError(
                    f'{label} must be between 1e-12 and 1e12')
        metres = first_layer_height(*[float(v) for v in values])
        result = {'height_m': metres,
                  'text': display_unit.format_length(metres),
                  'applied': False, 'refusal': ''}
        if apply:
            editor = self.editor('first_layer_thickness')
            result['refusal'] = self._relativeSizesNote(metres)
            if editor is not None and not result['refusal']:
                fill_editor(editor, metres)
                result['applied'] = True
            self.yplus_button.last_height = metres
        return result

    #: DP-8544. ``{group: the walls bound to it}`` of the rows being drawn.
    _boundNames: dict = {}

    def _heightModeCount(self, row) -> str:
        """DP-9130, DP-9434. Under First layer height every group that
        grows takes the case's count, so the table shows that one; ``''``
        where the row's own holds."""
        try:
            if int(float(row.get('surface_layers') or 0)) < 1 \
                    or not first_layer_height_mode(
                        self._client,
                        getattr(self, '_heightModeSource', None)):
                return ''
            field = 'meshing.layers.first_layer_count'
            count = self._client.field_values((field,)).get(field)
            return str(int(float(count)))
        except Exception:                    # noqa: BLE001 - the row's own
            return ''

    def _read_rows(self) -> list[dict]:
        rows = super()._read_rows()
        self._boundNames = bound_layer_names(_document(self._client))
        return rows

    def _row_cell_text(self, key: str, row: dict) -> tuple[str, str]:
        """The walls the group is on, by whichever of the two it goes by.

        DP-8544. A group changed from Pattern to Geometry keeps its pattern,
        so that changing back finds it; the row went on showing that, and
        nothing of the walls ticked. DP-8543: the first of many names.
        """
        if key == 'surface_layers':
            count = self._heightModeCount(row)
            if count:
                return count, self.tr(
                    'The Number of layers of First layer height, for every '
                    'group that grows any.')
        if key != 'patch_pattern':
            return super()._row_cell_text(key, row)
        if str(row.get('patch_selector') or 'geometry') != BY_PATTERN:
            names = self._boundNames.get(str(row.get('__key__')), [])
            return names_text(names), names_tip(names)
        pattern = str(row.get(key) or '')
        names = pattern.split('|')
        if '(' in pattern or '[' in pattern or not names_tip(names):
            return super()._row_cell_text(key, row)
        return names_text(names, '|'), names_tip(names)

    def _selectorValue(self):
        editor = self.editor('patch_selector')
        return editor.value() if editor is not None else None

    def open_add_dialog(self) -> None:
        self.membership.load(None)
        self._unturned = {}
        super().open_add_dialog()

    def fresh_value(self, key: str, descriptor):
        """DP-595: a new group starts on the setting the first group has,
        as one made without the form does."""
        if key == 'relative_sizes':
            for row in self.rows():
                if row.get(key) is not None:
                    return row.get(key)
        if key in self.THICKNESSES and not self.fresh_value(
                'relative_sizes', self.editor('relative_sizes').descriptor):
            # DP-8186. The default is a share, and the group holds lengths.
            cell = self._wallCell()
            if cell is not None:
                return in_the_other_kind(descriptor.default, False, cell)
            self._unturned[key] = descriptor.default
        if key == 'surface_layers':
            # DP-601 (field audit 0924 snappy-back D8). The schema's 0 made
            # Add open on a "grow" group that grew nothing; a new group starts
            # on the count the page's first group gets. Saved rows are kept.
            return SnappyLayersPage.DEFAULT_SURFACE_LAYERS
        return super().fresh_value(key, descriptor)

    def open_edit_dialog(self, *args) -> None:
        if self.selected_key() is None:
            return
        self.membership.load(self.selected_key())
        self._unturned = {}
        super().open_edit_dialog(*args)

    def _run(self, operation: str, parameters: dict) -> None:
        """The inherited write, followed by the binding it implies."""
        kind = operation.rsplit('.', 1)[-1]
        # Plan 37 UF3 DP-1035. Tracked from the press to the binding that
        # follows it, so Proceed waits for both and the task hears of them.
        write = self._open_write()
        # DP-7994. Read at the press: by the answer the table has been drawn
        # again and the editors hold another row.
        choice = self.membership.choice(
            (parameters.get('fields') or {}).get('patch_selector'))
        ticked = self.membership.checked()

        # Plan 37 UF20. From the send, not the answer: the legacy page prunes
        # on the case's announcement of the create, which comes first.
        guarded = kind != 'remove'
        if guarded:
            begin_group_write()

        def ran(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                if guarded:
                    end_group_write()
                self._close_write(write, False, result)
                return
            payload = getattr(result, 'payload', None) or {}
            group = (payload.get('entity_id') if kind == 'create'
                     else parameters.get('entity_id'))

            # DP-1190. A binding the facade refused (a step that locked
            # while the editor was open) is reported, not dropped: the table
            # is re-read either way, so it shows what the case holds.
            refusals = []

            def finished() -> None:
                release_binding(group)
                self.refresh()
                self.childrenChanged.emit()
                if refusals:
                    self._groupStored(write, group, ticked)
                    self._close_write(write, False, refusals[0])
                else:
                    self._close_write(write, True)

            if kind == 'remove':
                # DP-1028. A removal is the user saying what the list holds,
                # so the case stops being one that is owed a default.
                unbind_layer_group(
                    self._client, parameters.get('entity_id'),
                    then=lambda: remember_defaulted(self._client,
                                                    then=finished),
                    refused=refusals.append)
            else:
                # Plan 37 UF20. Until the binding lands no geometry row names
                # the group, and the legacy page's prune would delete it.
                hold_binding(group)
                end_group_write()
                self.membership.commit(group, then=finished,
                                       refused=refusals.append,
                                       choice=choice)

        with one_press(self._client, operation):
            self._track_write(write, submit(
                self._client, operation, parameters, then=ran))


def bare_outer_walls(client) -> tuple:
    """DP-9565. The wall sides of the outer domain no layer group is on."""
    from foammesh.core.layer_patterns import matching_patches
    from foammesh.core.mesh.snappy_farfield import wall_sides
    try:
        walls = wall_sides(client.view())
        groups = (client.configuration().get('addLayers') or {}
                  ).get('layers') or {}
        held = {name for row in groups.values()
                for name in matching_patches(
                    str(row.get('patchPattern') or ''), walls)}
    except Exception:                        # noqa: BLE001 - advisory only
        return ()
    return tuple(name for name in walls if name not in held)


class SnappyLayersPage(FilledInItsOwnTurn, SnappyTaskPage):
    """Prism layers on the patches that asked for them."""

    task_id_default = 'snappy.layers'
    run_stage = 'layers'

    #: Plan 50 IP27 (SN-9, DP-6393). The optional case-wide first-layer
    #: height: the mode, then the three values it writes for every growing
    #: patch (shown only while the mode asks for them). Not in the task's
    #: descriptor `fields=`, so the workflow digest -- and saved progress --
    #: stays as it was.
    extra_field_ids = (
        'meshing.layers.first_layer_mode',
        'meshing.layers.first_layer_height',
        'meshing.layers.first_layer_expansion_ratio',
        'meshing.layers.first_layer_count',
    )

    #: Plan 33 OF-07. MEASURED at a 560 px settings column: twelve columns in
    #: 494 px of table scrolled 806 px sideways, so more of every row was
    #: behind the bar than in front of it, and the bar moved the header with
    #: it. These five are what one group has to say to be told apart from the
    #: next: which patches, what is being done to them, how many prisms and
    #: how thick. The rest of the row is edited in the row editor, which is
    #: built from every element field whatever the table shows.
    #: DP-570 (0924 rerun follow-up). MEASURED at the 360 px settings column
    #: a window under 1600 px wide gets: those five scrolled 100 px sideways.
    #: The pattern is what tells two groups over different patches apart, and
    #: the policy and count are what is done to them, so the thickness is in
    #: the row editor beside the thickness model that gives it its meaning,
    #: and the group name takes the room left over.
    COLUMNS = ('group_name', 'patch_pattern', 'layer_policy', 'surface_layers')

    #: The three things a group can ask for, said in words. The stored values
    #: are one word each -- grow, freeze, inherit -- and what they mean is the
    #: difference between a patch snappy leaves out of ``layers {}`` and one
    #: it writes with zero layers, which is not a difference a reader can
    #: infer from the word. It used to be explained in a paragraph above the
    #: table; it is in the picker now, where the choice is made.
    POLICY_CHOICES = (
        ('Grow layers on these patches', 'grow',
         'The group extrudes its layer count on every patch it covers'),
        ('Freeze these patches', 'freeze',
         'Written as zero layers, which stops the patch sliding as well'),
        ('Leave these patches out', 'inherit',
         'The patch is not listed, so it slides with its neighbours'),
    )

    #: What the defaulted group is called on screen. It is an ordinary group:
    #: a user can rename it, re-point it or delete it, and nothing here puts
    #: it back once the case holds a group of its own. DP-1028: that promise
    #: is kept by ``addLayers/defaulted``, which the case stores the first
    #: time it is given the group (or a user removes one), so the default is
    #: made once per case and never again from an empty list.
    DEFAULT_GROUP_NAME = 'Walls'

    #: How many layers the defaulted group asks for. The schema default for
    #: ``nSurfaceLayers`` is 0, which snappy reads as *freeze* -- a defaulted
    #: group carrying it would be DP-112 again with a row in front of it, so
    #: the count is written explicitly.
    DEFAULT_SURFACE_LAYERS = 3

    #: Task states in which a default must not be written. R185: a
    #: configuration contradicts a skip, so configuring the step on the user's
    #: behalf would un-skip the step the user had just declined.
    NOT_ENABLED_STATES = ('skipped',)

    def followNewNames(self, names: dict) -> None:
        """DP-8522. Called with the new names after a surface was renamed."""
        self.panel.followNewNames(names)

    def _liveFirstLayerMode(self):
        """DP-6533. The Layer sizing box as it stands, applied or not; None
        before the page's editors exist (the case is read instead)."""
        editor = getattr(self, '_editors', {}).get(FIRST_LAYER_MODE_FIELD)
        return None if editor is None else editor.value()

    def _on_field_changed(self, field_id: str, value) -> None:
        super()._on_field_changed(field_id, value)
        if field_id == FIRST_LAYER_MODE_FIELD:                # DP-6533
            self.panel.heightModeChanged()

    def reload_values(self) -> None:
        super().reload_values()
        # DP-6533. A mode applied elsewhere (the local API, an undo) reaches
        # an open group editor with the values.
        panel = getattr(self, 'panel', None)
        if panel is not None:
            panel.heightModeChanged()

    def build_sections(self, layout) -> None:
        # C31-11. Built before the panel, because the panel wires it into the
        # editor form as it constructs the editors. DP-312: built with no
        # parent, because until that dialog adopts it a widget parented to
        # the page belongs to none of the page's layouts, and Qt draws an
        # unmanaged child at the default (0, 0, 100, 30) -- the top left
        # corner of the settings column, over whatever the page put there.
        self.pattern_preview = LayerPatternPreview(source=self.patchNames)

        self.panel = LayerGroupPanel(
            self._client, 'meshing.layers.groups',
            self.tr('Surfaces receiving layers'),
            columns=self.COLUMNS, parent=self, stretch='group_name',
            annotations={'patch_pattern': self.pattern_preview},
            height_mode_source=self._liveFirstLayerMode)        # DP-6533
        # Offered before any editor reference is taken: re-offering a field's
        # choices rebuilds its editor and drops the cached dialog with it.
        self.panel.set_choices('layer_policy', [
            (self.tr(label), value, self.tr(explained), True)
            for label, value, explained in self.POLICY_CHOICES])
        self.panel.childrenChanged.connect(self.refresh_keeping_edits)
        # Plan 33 OF-07. First in the column: the surfaces are what this step
        # is about, and the eighteen shrinking and smoothing controls the task
        # declares are the settings behind them.
        layout.insertWidget(0, self.panel)
        # Plan 40 UXD9 (#4, #5). The relaxed limits are read only while
        # layers are added, so they are edited here; the strict ones are on
        # Snap.
        self._limits = self.adoptPanel(
            MesherLimitsGroup(self._client, self, engine_id=self.engine_id,
                              relaxed=True))
        layout.insertWidget(1, self._limits)
        # Plan 44 MF27. Behind one closed header, as on Snap: the relaxed
        # limits took Layers 101 px past the 300 px sheet.
        self._limitsFold = fold_limits(self, layout, self._limits)

        # Plan 32 W4. The mark on a defaulted target is a sentence naming it,
        # not a colour: a colour cannot be read aloud, cannot be searched for
        # and does not say why the boundary was chosen.
        self._defaultNote = QLabel(self)
        self._defaultNote.setObjectName('snappyLayerDefaultNote')
        self._defaultNote.setWordWrap(True)
        self._defaultNote.setVisible(False)
        layout.insertWidget(1, self._defaultNote)
        self._onlyWalls = OnlyWallsNote(self)
        layout.insertWidget(1, self._onlyWalls)

        # DP-524. A group that covers no boundary is saved, listed with its
        # layer count, and never written: said here, where the table reads as
        # though it were configured. Hidden while every group covers
        # something, so an empty or complete page says nothing.
        self.unbound_label = QLabel(self)
        self.unbound_label.setObjectName('snappyLayerUnboundGroups')
        self.unbound_label.setWordWrap(True)
        self.unbound_label.setVisible(False)
        layout.insertWidget(2, self.unbound_label)

        # DP-2402/2403. What the layers stage just did, said where it is read:
        # layers that did not all grow, and a mesh built stage by stage.
        # Hidden until a finished stage has something to say.
        # Plan 44 FX2. The two notes share one folded line until it is
        # opened: they took nine wrapped lines and Boundary layers past the
        # 300 px sheet on a meshed case (MF27 live pass, G-FITS-1).
        self._resultNotes = FoldedNotes(self, 'snappyLayerResultNotes')
        self._partialNote = self._resultNotes.add(FoldedNote())
        self._partialNote.setObjectName('snappyLayerPartialNote')
        self._partialNote.setWordWrap(True)
        self._partialNote.setProperty('foammeshStatus', 'warning')
        self._partialNote.setVisible(False)
        layout.insertWidget(2, self._resultNotes)

        # Plan 41 GN25c. Layers thicker than the gap they grow into, said
        # before addLayers runs.
        from foammesh.view.sizing.automatic_sizing_card import ThinRegionsNote
        self.thin_note = ThinRegionsNote(self._client, self)
        layout.insertWidget(1, self.thin_note)

        editor = self.panel.editor('patch_pattern')
        if editor is not None:
            editor.valueChanged.connect(
                lambda _field, value: self.pattern_preview.setPattern(value))
        # Selecting a row loads it into the editors with signals blocked, so
        # the preview has to be told; without this, opening the dialog on a
        # second group shows the first group's matches.
        self.panel.table.itemSelectionChanged.connect(self.sync_preview)
        self.sync_preview()
        self.sync_unbound_groups()

    def unbound_groups(self) -> list:
        """The names of the layer groups that cover no patch.

        A group selecting by geometry covers the rows bound to it; one
        selecting by pattern covers what its pattern names, so an empty
        pattern is a group over nothing as well.
        """
        panel = getattr(self, 'panel', None)
        if panel is None:
            return []
        try:
            configuration = self._client.configuration() or {}
        except Exception:                        # noqa: BLE001 - advisory only
            configuration = {}
        bound = bound_layer_groups(configuration)
        names = []
        for row in panel.rows():
            selector = str(row.get('patch_selector') or 'geometry')
            if selector == BY_PATTERN:
                covered = bool(str(row.get('patch_pattern') or '').strip())
            else:
                covered = str(row.get('__key__')) in bound
            if not covered:
                names.append(str(row.get('group_name') or row.get('__key__')))
        return names

    def sync_unbound_groups(self) -> None:
        label = getattr(self, 'unbound_label', None)
        if label is None:
            return
        names = self.unbound_groups()
        said = [self.tr(
            'Covers no patch yet, so it is not written to the mesher: %s. '
            'Edit the row and choose its boundaries, or give it a patch name '
            'pattern.') % names_text(names)] if names else []
        # DP-8525. A name no boundary has was said in a tooltip of a label
        # that is hidden here.
        said += [text for text in self.warningTexts()
                 if text.endswith(CORRECT_THE_PATTERN)]
        label.setText('\n'.join(said))
        label.setVisible(bool(said))

    def _set_warnings(self, warnings) -> None:
        super()._set_warnings(warnings)
        if hasattr(self, 'panel'):
            self.sync_unbound_groups()

    def sync_preview(self) -> None:
        """Re-read the case's patch names and re-run the current pattern."""
        preview = getattr(self, 'pattern_preview', None)
        if preview is None:
            return
        preview.refreshNames()
        editor = self.panel.editor('patch_pattern')
        preview.setPattern(editor.value() if editor is not None else '')

    # -- Plan 32 W4: which boundaries grow layers when nobody said --------- #

    def preparedBoundaries(self) -> tuple:
        """``(name, role)`` for every boundary the prepared geometry names.

        The same payload the Gmsh layers page reads, through the same facade
        query: the boundary roles are the geometry's, not an engine's, so an
        engine-specific second reading of them is a second answer waiting to
        disagree. The drawn shapes that are boundaries stand after them
        (DP-8393): the prepared files do not hold those.
        """
        found = boundaries_from_manifest(counting_the_pairs_of_now(
            self._client, prepared_manifest(self._client)))
        if not found:
            return found
        try:
            return found + drawn_boundaries(self._client.view())
        except Exception:                        # noqa: BLE001 - no open case
            return found

    def patchNames(self) -> tuple:
        """The patches the layer stage will be handed, as the writer of the
        dictionary finds them (DP-491, DP-8304); without an open case the
        prepared groups, else the geometry rows."""
        from foammesh.core.engine.snappy import patch_names
        try:
            names = patch_names(self._client.view(),
                                patch_groups(self._client))
            if names[0] not in BLOCK_FACE_NAMES:         # it has a geometry
                return names
        except Exception:                        # noqa: BLE001 - advisory only
            logger.debug('the patch names were not read', exc_info=True)
        prepared = [name for name, _role in self.preparedBoundaries()]
        try:
            configuration = self._client.configuration() or {}
        except Exception:                        # noqa: BLE001 - advisory only
            configuration = {}
        geometry = [str((row or {}).get('name') or '')
                    for row in (configuration.get('geometry') or {}).values()
                    if isinstance(row, dict)]
        return candidate_patch_names(prepared, geometry)

    def _caseKey(self):
        """Which case the page shows now (DP-7180)."""
        try:
            return str(getattr(self._client, 'case_path', None) or '')
        except Exception:                        # noqa: BLE001
            return ''

    def defaultTargets(self) -> tuple:
        """The boundaries a layer group would default to, by role."""
        return default_layer_targets(self.preparedBoundaries())

    def layersEnabled(self) -> bool:
        """Whether this step is one the case means to run.

        A step the user has skipped is not enabled, and configuring it behind
        them would contradict the skip (R185) -- Proceed would then run a
        stage nobody asked for.
        """
        try:
            return self.task_state()[0] not in self.NOT_ENABLED_STATES
        except Exception:                        # noqa: BLE001 - advisory only
            return True

    def defaultTargetGroup(self) -> None:
        """Store one layer group on the walls when the case holds none.

        DP-112: an empty ``layers { }`` is a stage that runs, succeeds and
        adds nothing. DP-228: the run must consume what the page shows, so
        the group is written through the facade at the moment it is chosen
        rather than left as an unsaved proposal.

        DP-1028. Once per case: a case that has had its default, or whose
        user has removed a group, holds ``addLayers/defaulted`` and is never
        given another, so deleting the last group leaves the list empty. The
        guard stays up until the create has landed -- dropped as soon as the
        write was merely scheduled, every refresh before it landed sent
        another "Walls".
        """
        if getattr(self, '_defaultingTargets', False):
            return
        if self.panel.rows() or not self.layersEnabled():
            return
        if keeps_still(self._client):                          # DP-8254
            return
        # DP-6493. The case, not only the rows the panel last drew: a group
        # made over the local API is in the case before the panel reads it.
        if self.panel._read_rows():
            return
        if case_was_defaulted(self._client):
            return
        targets = self.defaultTargets()
        if not targets:
            return
        self._defaultingTargets = True

        def finished() -> None:
            self._defaultingTargets = False
            self.panel.refresh()
            self.updateDefaultNote()
            self.sync_unbound_groups()

        def landed(result) -> None:
            if getattr(result, 'status', 'accepted') != 'accepted':
                finished()
                return
            self._defaultedTargets = tuple(targets)
            self._defaultedCase = self._caseKey()
            remember_defaulted(self._client, then=finished)

        submit(self._client, 'meshing.layers.groups.create', {'fields': {
            'group_name': self.DEFAULT_GROUP_NAME,
            'layer_policy': 'grow',
            'surface_layers': self.DEFAULT_SURFACE_LAYERS,
            'patch_selector': 'pattern',
            # One key selecting exactly these names. `layerParameters.C`
            # reads a quoted key as a `wordRe`, and the writer quotes it.
            'patch_pattern': default_layer_pattern(targets),
        }}, then=landed)

    def updateDefaultNote(self) -> None:
        """Name the boundaries the role rule chose, and the ones it left."""
        if not hasattr(self, '_defaultNote'):
            return
        note = getattr(self, '_onlyWalls', None)
        if note is not None:
            client = getattr(self, '_client', None)
            note.say(self.preparedBoundaries()
                     if not outer_domain_on(client)
                     and seeds_inside_the_model(client) else ())
        targets = tuple(getattr(self, '_defaultedTargets', ()) or ())
        # DP-7180 (manual lane L8). The targets were chosen for one case; a
        # page that later shows another case in the same window named the
        # earlier case's boundary ("saved for this case: sphere" on a duct).
        # They count only for the case they were chosen for; a case that
        # was defaulted before is described by its own boundaries.
        if targets and getattr(self, '_defaultedCase', None) \
                != self._caseKey():
            targets = (self.defaultTargets()
                       if case_was_defaulted(self._client) else ())
        # DP-7411. The group follows the walls, so the case says which ones
        # it is on; a group whose names a person changed is not described.
        try:
            written = names_written(self._client.configuration())
        except Exception:                        # noqa: BLE001 - advisory only
            written = None
        if written is not None:
            targets = written
        # DP-1028. The sentence is about a group on screen; once the user has
        # deleted every group it describes nothing.
        panel = getattr(self, 'panel', None)
        if panel is not None and not panel.rows():
            targets = ()
        if not targets:
            self._defaultNote.clear()
            self._defaultNote.setToolTip('')
            self._defaultNote.setVisible(False)
            return
        boundaries = self.preparedBoundaries()
        flat = (flat_boundaries(boundaries) if written is None else tuple(
            name for name, _role in boundaries if name not in targets))
        self._defaultNote.setText(defaulted_targets_sentence(
            targets, flat, bare_outer_walls(
                getattr(self, '_client', None))))
        # DP-8543. All of them, where the sentence names only the first.
        self._defaultNote.setToolTip('\n\n'.join(
            filter(None, (names_tip(targets), names_tip(flat)))))
        self._defaultNote.setVisible(True)

    def setResultLocked(self, locked: bool) -> None:
        super().setResultLocked(locked)
        # The lock is what marks the stage finished; the notes follow it.
        self.sync_result_notes()

    def sync_result_notes(self) -> None:
        """DP-2402/2403. Say what the finished layers stage left behind."""
        if not hasattr(self, '_partialNote'):
            return
        try:
            coverage = query(self._client, 'mesh.layer_coverage').payload
        except Exception:                        # noqa: BLE001 - advisory only
            coverage = None
        partial = result_notes(
            coverage, self.task_state()[0], self.isResultLocked())
        self._partialNote.setText(partial)
        self._partialNote.setVisible(bool(partial))
        # Plan 44 FX2. What the folded note says on its one line.
        self._partialNote.setSummary(result_summaries(partial))
        self._resultNotes.sync()

    def aligned_forms(self):
        """The limits panel reads as part of this page's one column (DP-154)."""
        limits = getattr(self, '_limits', None)
        return (limits.form_layout(),) if limits is not None else ()

    def sizingBadgePanels(self) -> list:
        return [self.panel] if hasattr(self, 'panel') else []

    def refresh(self) -> None:
        super().refresh()
        note = getattr(self, 'thin_note', None)
        if note is not None:
            note.refresh()
        if hasattr(self, 'panel'):
            self.defaultTargetGroup()
        self.updateDefaultNote()
        self.sync_preview()
        self.sync_unbound_groups()
        self.sync_result_notes()
