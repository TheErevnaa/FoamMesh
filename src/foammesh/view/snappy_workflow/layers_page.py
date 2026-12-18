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

from PySide6.QtWidgets import QLabel

from foammesh.core.geometry.boundary_roles import (
    boundaries_from_manifest, default_layer_pattern, default_layer_targets,
    defaulted_targets_sentence, flat_boundaries)
from foammesh.core import display_unit
from foammesh.view.facade_client import query, submit
from foammesh.view.widgets.folded_note import FoldedNote, FoldedNotes
from foammesh.view.workflow_controls.child_controls import ChildControlPanel
from foammesh.view.workflow_controls.y_plus_helper import (
    YPlusButton, fill_editor, prompts as y_plus_prompts)

from .base import SnappyTaskPage
from .mesher_limits import MesherLimitsGroup, fold_limits
from .layer_membership import (
    BY_PATTERN, LayerMembership, begin_group_write, bound_layer_groups,
    end_group_write, hold_binding, release_binding, unbind_layer_group,
)
from .layer_pattern_preview import (
    LayerPatternPreview, candidate_patch_names,
)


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
    from foammesh.core.quality.layer_report import NOT_GROWN_REMEDY

    partial = ''
    warnings = [str(item) for item in coverage.get('warnings') or ()
                if str(item).strip()]
    line = layer_shortfall_line(coverage)
    if warnings or line:
        body = warnings or [line[0].upper() + line[1:] + '.']
        partial = PARTIAL_LAYERS_HEADING + '\n- ' + '\n- '.join(body)
        if 'not grown' in line:
            partial += '\n' + NOT_GROWN_REMEDY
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


class LayerGroupPanel(ChildControlPanel):
    """The layer group table, whose row editor also says what it covers.

    DP-524. A group on the default ``geometry`` selector is written only for
    the geometry rows bound to it, so the editor that sets its layers sets
    the binding too -- the same shape as DP-490's refinement groups. The
    membership list sits under ``Selects patches by`` and is written once the
    facade has accepted the row, when a new group has its id.
    """

    def __init__(self, facade_client, collection_id, title, **kwargs):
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
        relative = self.editor('relative_sizes')
        if relative is None or not relative.value():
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

    def _selectorValue(self):
        editor = self.editor('patch_selector')
        return editor.value() if editor is not None else None

    def open_add_dialog(self) -> None:
        self.membership.load(None)
        super().open_add_dialog()

    def fresh_value(self, key: str, descriptor):
        """DP-595: a new group starts on the setting every group shares.

        Foundation 13 reads ``relativeSizes`` once for the whole layer
        addition, so the facade copies it across the groups; a new group
        opening on the schema default would flip all the others.
        """
        if key == 'relative_sizes':
            for row in self.rows():
                if row.get(key) is not None:
                    return row.get(key)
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
        super().open_edit_dialog(*args)

    def _run(self, operation: str, parameters: dict) -> None:
        """The inherited write, followed by the binding it implies."""
        kind = operation.rsplit('.', 1)[-1]
        # Plan 37 UF3 DP-1035. Tracked from the press to the binding that
        # follows it, so Proceed waits for both and the task hears of them.
        write = self._open_write()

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
                                       refused=refusals.append)

        self._track_write(write, submit(self._client, operation, parameters,
                                        then=ran))


class SnappyLayersPage(SnappyTaskPage):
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
        label.setText(self.tr(
            'Covers no patch yet, so it is not written to the mesher: %s. '
            'Edit the row and choose its boundaries, or give it a patch name '
            'pattern.') % ', '.join(names))
        label.setVisible(bool(names))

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
        disagree.
        """
        try:
            payload = query(self._client,
                            'geometry.prepared.current', {}).payload or {}
        except Exception:                        # noqa: BLE001 - advisory only
            return ()
        prepared = payload.get('prepared')
        if not isinstance(prepared, dict):
            return ()
        manifest = prepared.get('group_manifest')
        if not isinstance(manifest, dict) or not manifest:
            manifest = prepared if 'groups' in prepared else {}
        return boundaries_from_manifest(manifest)

    def patchNames(self) -> tuple:
        """The patches the layer stage will be handed, named as the writer
        names them: the prepared groups first, the geometry rows when nothing
        was prepared (DP-491)."""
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
        # DP-1028. The sentence is about a group on screen; once the user has
        # deleted every group it describes nothing.
        panel = getattr(self, 'panel', None)
        if panel is not None and not panel.rows():
            targets = ()
        if not targets:
            self._defaultNote.clear()
            self._defaultNote.setVisible(False)
            return
        boundaries = self.preparedBoundaries()
        self._defaultNote.setText(defaulted_targets_sentence(
            targets, flat_boundaries(boundaries)))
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
        limits = getattr(self, '_limits', None)
        if limits is not None:
            # DP-339. A refresh keeps an uncommitted edit.
            limits.reload(discard_pending=False)
            # DP-156. The panel's reload aligns its own unit column alone;
            # the page puts it back in the page's one column after it.
            self._align_field_columns()
        if hasattr(self, 'panel'):
            self.defaultTargetGroup()
        self.updateDefaultNote()
        self.sync_preview()
        self.sync_unbound_groups()
        self.sync_result_notes()
