"""Gmsh workflow page: gmsh.boundary_layers."""
from __future__ import annotations

from foammesh.core import display_unit

from foammesh.support.weak_slot import weak_slot
from foammesh.view.widgets.folded_note import FoldedNote
from foammesh.view.widgets.only_walls_note import (
    OnlyWallsNote, outer_domain_on)
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QHeaderView, QTableWidget,
    QCheckBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel, QVBoxLayout,
    QWidget)

from foammesh.app import app
from foammesh.core.facade.fields import REGISTRY
from foammesh.core.geometry.boundary_roles import (
    LAYER_ROLES, boundaries_from_manifest, defaulted_targets_sentence,
    inside_surfaces)
from foammesh.core.gmsh.layer_targets import (
    MODE_ALL_WALLS, MODE_SELECTED, boundary_category, eligible_wall_names,
    normalise_mode)
from foammesh.core.gmsh.execution import (
    PLANAR_MODES, canonical_patch_names, default_layer_walls_beside_a_holed_volume,
    holed_selection_refusal,
    geometry_build_steps, nothing_chosen_layer_refusal, prepared_volume_count)
from foammesh.core.layer_patterns import renamed_list, renamed_names
from foammesh.core.quantities import names_text, names_tip
from foammesh.view.configuration_read import counting_the_pairs_of_now
from foammesh.view.theming.metrics import MARGIN_TIGHT, apply_form_metrics
from foammesh.view.theming.status_colors import apply_color_swatch, swatch_color
from foammesh.view.workflow_controls.effective_values import (
    length_words, model_bounds)
from foammesh.view.workflow_controls.y_plus_helper import YPlusButton, fill_editor

from .base import GmshTaskPage
from .folds import add_fold, clip_header, count_fold, fold_rows


class _ShownTable(QTableWidget):
    """A table that says when it comes on screen."""

    shown = Signal()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.shown.emit()


class GmshBoundaryLayersPage(GmshTaskPage):
    """Prism layers grown into the volume, on the patches that need them.

    R118. The page used to say Gmsh could not restrict layers to chosen
    patches, because every closure tried until now reused the *original*
    un-extruded surface -- which double-covers the plane the extrusion's own
    lateral faces already sit in, leaving the core hollow. The runner deletes
    each un-extruded surface instead and rebuilds it from the extrusion's
    inner rim. MEASURED live (gmsh 4.15.2) on a 0.1 x 0.1 x 0.6 m duct: with
    layers on the wall only, 0 prisms on either end plane against 388 with the
    whole boundary extruded, 0.005999988 m^3 against an analytic 0.006, and
    every boundary face still named by a patch (inlet 308, outlet 310,
    wall_duct 4178).
    """

    task_id_default = 'gmsh.boundary_layers'

    #: LAYER-01. Announces which prepared boundary the page is now about, so
    #: that anything showing a second selection can let go of it. The payload
    #: is the prepared boundary's own stable id, which is what the selection
    #: service and every other page key a surface by. W-O2, Plan 33 section 6
    #: check 9: the highlight a reader sees is not done by anyone listening to
    #: this -- `highlightSurface` calls `app.selectionService.select` itself,
    #: on the line after the emit, and that is what
    #: `test_the_layer_selector_is_first.py` measures.
    selectedSurfaceChanged = Signal(str)

    #: The field the selection is stored in. It stays reachable as a text
    #: field under Advanced: it is what the job file records, and a patch the
    #: prepared geometry cannot name has to remain typeable.
    PATCH_FIELD = 'gmsh.boundary_layers.patches'

    #: Plan 33 section 1.1. Whether the list above is the answer, or whether
    #: the run reads every eligible wall off the geometry it imports.
    PATCH_MODE_FIELD = 'gmsh.boundary_layers.patch_mode'

    #: Categories whose patches are pre-selected. MEASURED on the venturi:
    #: layers on the inlet and the outlet put the worst elements of the mesh
    #: on the two flow faces (z=0.004999 and z=0.5937), which is wrong for
    #: every flow case.
    #:
    #: Plan 32 W4: the answer is the core rule, not a copy of it. This page
    #: and the snappy layers page were each deciding which boundary grows
    #: layers, so the same question had two homes; it now has one, in
    #: ``core/geometry/boundary_roles``, and this is the name it goes by here.
    LAYER_CATEGORIES = LAYER_ROLES

    SCOPE_NOTE = (
        'Layers grow on the surfaces ticked here and on no others. A layer '
        'on an inlet or an outlet puts prism cells across the flow face, so '
        'the walls are ticked to begin with.')

    #: W-O1. What becomes of the requested first-layer height once a run has
    #: happened. A constant rather than a literal at the call site because
    #: two controls are told it and DP-185 refuses the same sentence written
    #: twice in one file.
    MEASURED_NOTE = (
        'After a run, the achieved first-layer height is measured from the '
        'mesh and reported beside the requested one.')

    #: Storage keys :func:`derive_boundary_layers` reads, against the semantic
    #: field ids this page edits.
    _STACK_FIELDS = {
        'mode': 'gmsh.boundary_layers.mode',
        'layerCount': 'gmsh.boundary_layers.layer_count',
        'ratio': 'gmsh.boundary_layers.ratio',
        'firstHeight': 'gmsh.boundary_layers.first_height',
        'totalThickness': 'gmsh.boundary_layers.total_thickness',
    }
    #: Which field each mode derives rather than reads. R61/R117/R154: the
    #: page presented all four as independent controls, so two contradictory
    #: definitions of one stack sat four rows apart with nothing saying which
    #: the mesher would use.
    _DERIVED_FIELD = {
        'first_and_ratio': 'gmsh.boundary_layers.total_thickness',
        'total_and_count': 'gmsh.boundary_layers.first_height',
    }

    def build_sections(self, layout) -> None:
        self._onlyWalls = OnlyWallsNote(self)
        layout.addWidget(self._onlyWalls)
        # LAYER-01. Everything about *where* a layer stands, in one box that
        # sits directly under `Enabled` and above every thickness. The
        # thicknesses are claimed into a box of this page's own below it,
        # because the shared form draws its guided fields before
        # `build_sections` is ever called and would otherwise put them first.
        self._surfaceBox = QGroupBox(self.tr('Surfaces receiving layers'),
                                     self)
        self._surfaceBox.setObjectName('gmshLayerSurfaceBox')
        surfaces = QVBoxLayout(self._surfaceBox)
        self._surfaceForm = QFormLayout()
        apply_form_metrics(self._surfaceForm)
        # DP-154. This form is nested inside the box layout rather than being
        # the box layout, so it paid the box layout's default margin on top
        # of its own and its editors began 9 px to the right of every other
        # editor on the page. MEASURED before this line, in the product font:
        # the editors of `gmshLayerSurfaceBox` began at x=134 and those of
        # `gmshLayerStackBox`, Guided and Advanced at x=125. The margin that
        # keeps the form off the border is carried by the box layout, which
        # is what puts the notes and the tick list on the same edge, and the
        # form itself adds nothing further.
        surfaces.setContentsMargins(self._surfaceForm.contentsMargins())
        self._surfaceForm.setContentsMargins(0, 0, 0, 0)
        surfaces.addLayout(self._surfaceForm)

        scope = QLabel(self.tr(self.SCOPE_NOTE), self._surfaceBox)
        scope.setObjectName('gmshLayerScopeNote')
        scope.setWordWrap(True)
        # W-O1. What the tick list means is an explanation of the control
        # below it, so it is that control's tooltip and accessible
        # description rather than a paragraph above it. The label carries the
        # words; `describeSurfaceBox` draws them, and adds the catalogue
        # sentence when there is nothing to tick.
        scope.setVisible(False)
        self._scopeNote = scope
        surfaces.addWidget(scope)

        # R118. The selection the runner honours, offered as the patch names
        # the user gave the boundaries two steps earlier rather than as tags,
        # each beside the colour its boundary is drawn in.
        # Plan 40 UXD9 (#46). A table, the way the snappy layer pages pick
        # their boundaries, and the only place the selection is edited: the
        # stored text field below it is kept for the job file and is not
        # shown (see `field_form`).
        self._patchTable = _ShownTable(0, 2, self._surfaceBox)
        self._patchTable.help_descriptor = REGISTRY.get(self.PATCH_FIELD)
        self._patchTable.edited_fields = ()     # none until it has rows
        self._patchTable.setObjectName('gmshLayerPatchTable')
        self._patchTable.setHorizontalHeaderLabels(
            [self.tr('Colour'), self.tr('Grow layers on')])
        self._patchTable.verticalHeader().setVisible(False)
        self._patchTable.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self._patchTable.setTabKeyNavigation(False)
        self._patchTable.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        self._patchTable.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._patchTable.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        header = self._patchTable.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._patchTable.setVisible(False)
        self._patchChecks = {}
        self._patchSwatches = {}
        self._patchRows, self._patchTicks, self._rowsMade = [], {}, 0
        self._patchTable.shown.connect(self._fillRowsSoon)
        # Plan 44 FIT (DP-2668). While the list is locked (All eligible
        # walls) it is a read-out, not a choice; the count under it is the
        # line and the list is one press away. It is open whenever the reader
        # has to tick something.
        from foammesh.view.widgets.folder_header import FolderHeader
        self._patchFold = FolderHeader(self.tr('Surface list'), self._surfaceBox)
        self._patchFold.setObjectName('gmshLayerPatchFold')
        self._patchFold.setChecked(False)
        self._patchFold.setVisible(False)
        self._patchFold.setContents(self._patchTable)
        self._patchFold.toggled.connect(lambda _on: self._syncPatchTable())
        surfaces.addWidget(self._patchFold)
        surfaces.addWidget(self._patchTable)
        # The stored text of the selection lives in an editor nobody sees.
        self._patchStore = QWidget(self)
        self._patchStore.setObjectName('gmshLayerPatchStore')
        self._patchStore.never_drawn = True
        self._patchStoreForm = QFormLayout(self._patchStore)
        self._patchStore.setVisible(False)

        # Plan 44 CHR2 (G-FITG-1): the count is the line; the locked-list
        # essay behind it opens on a press (FX2 idiom).
        self._selectedCount = FoldedNote(self._surfaceBox)
        self._selectedCount.setObjectName('gmshLayerSelectedCount')
        self._selectedCount.setWordWrap(True)
        surfaces.addWidget(self._selectedCount)

        # LAYER-02. When the catalogue cannot be read the box says so in one
        # sentence and stays where it is. Hiding it left the free-text field
        # under Advanced as the only way to name a surface, which is the one
        # arrangement in which a user cannot tell that a list exists.
        self._catalogueNote = QLabel(self._surfaceBox)
        self._catalogueNote.setObjectName('gmshLayerCatalogueNote')
        self._catalogueNote.setWordWrap(True)
        # W-O1. LAYER-02's sentence is the state of the case -- no prepared
        # geometry has been read -- and it is said on the box that would have
        # listed the boundaries, where a reader who wonders why the list is
        # empty is already looking. The box stays exactly where it was.
        self._catalogueNote.setVisible(False)
        surfaces.addWidget(self._catalogueNote)

        self._patchNote = FoldedNote(self._surfaceBox)
        self._patchNote.setObjectName('gmshLayerPatchNote')
        self._patchNote.setWordWrap(True)
        surfaces.addWidget(self._patchNote)
        # W-O1. A tooltip from the first paint, before any refresh has run.
        self.describeSurfaceBox(True)

        self._stackBox = QGroupBox(self.tr('How thick the layers are'), self)
        self._stackBox.setObjectName('gmshLayerStackBox')
        # Plan 43 LY13 D1 (C-134). The form sits inside a box layout so the
        # y+ helper can stand under the rows without being a row of the form
        # the shared code fills; it carries the margin the box layout would
        # have given it (the DP-154 arrangement of the surface box).
        stackOuter = QVBoxLayout(self._stackBox)
        self._stackForm = QFormLayout()
        apply_form_metrics(self._stackForm)
        stackOuter.setContentsMargins(self._stackForm.contentsMargins())
        self._stackForm.setContentsMargins(0, 0, 0, 0)
        stackOuter.addLayout(self._stackForm)
        self.yplus_button = YPlusButton(self._fillFirstHeight, self._stackBox)
        stackOuter.addWidget(self.yplus_button)

        # W-O1. This stood under the stack box as a paragraph promising a
        # measurement that is made somewhere else. It explains one field --
        # what happens to the first-layer height after a run -- so it is that
        # field's tooltip and the stack box's description, and the promise is
        # kept by the Boundary layers panel on Qualification summary, which
        # is where the achieved numbers are actually shown.
        self._stackBox.setToolTip(self.tr(self.MEASURED_NOTE))
        self._stackBox.setAccessibleDescription(self.tr(self.MEASURED_NOTE))
        first = self._editors.get('gmsh.boundary_layers.first_height')
        if first is not None:
            first.editor.setToolTip(self.tr(self.MEASURED_NOTE))

        # R117. `Total Thickness` stayed at its shipped 0.002 while first
        # height / ratio / count implied 0.001444, and nothing on the page
        # marked it inactive or recomputed it.
        # Plan 44 FIT (DP-2668): one line until opened, as the other run
        # read-outs of the page; the whole text is its tooltip.
        # DP-9225 (user, 2026-12-27): wrapped, not folded to one line.
        self._stackNote = QLabel(self)
        self._stackNote.setObjectName('gmshLayerStackNote')
        self._stackNote.setWordWrap(True)
        self._stackNote.setVisible(False)

        # DP-52/DP-53/DP-88. An assembly carries layers only where every
        # ticked patch bounds the same volume, and the run seam refuses
        # anything else. Grading the selection here means the answer is
        # met before the stack is filled in rather than after.
        self._assemblyNote = FoldedNote(self)
        self._assemblyNote.setObjectName('gmshLayerAssemblyNote')
        self._assemblyNote.setWordWrap(True)
        self._assemblyNote.setVisible(False)

        # Plan 41 GN10 (M-34). Layers per patch: a stack of its own for any
        # patch, beside the one above.
        from .layer_stacks_panel import LayerStacksPanel

        self.stacks_panel = self.adoptPanel(
            LayerStacksPanel(self._client, self, self))
        self._perPatchBox = QGroupBox(self.tr('Layers per patch'), self)
        self._perPatchBox.setObjectName('gmshLayerPerPatchBox')
        QVBoxLayout(self._perPatchBox).addWidget(self.stacks_panel)

        index = layout.indexOf(self._guided) + 1
        layout.insertWidget(index, self._surfaceBox)
        index += 1
        # Plan 44 GFIT (DP-2668, user decision 2026-10-16). The stack is the
        # secondary section of the step -- its defaults let the user proceed
        # -- so it stands behind a fold that opens closed; the header says
        # the current values in one line. Nothing is removed.
        self._foldStack = add_fold(
            self, layout, name='LayerStack',
            title=self.tr('How thick the layers are'),
            description=self.tr(
                'The first layer height, growth ratio, layer count and total '
                'thickness of the boundary layers.'),
            panel=self._stackBox, index=index)
        clip_header(self._foldStack)
        self._foldStack.setWrapping(True)                  # DP-9225
        index += 2
        # Plan 44 FIT-G (MF27). The per-patch stacks override the one stack
        # above for chosen patches, so they are the secondary section of the
        # step. MEASURED at b59ac794 in the 300 px sheet of a 1280x800 window:
        # the box's 326 px ran the page 43 px past its 491 px scroller, and
        # with layers on the stack box adds its rows above it. It is one press
        # away, and the header counts the stacks behind it. The box keeps its
        # own title so the panel reads the same open.
        self._foldLayerStacks = add_fold(
            self, layout, name='LayerStacks',
            title=self.tr('Layers per patch'),
            description=self.tr(
                'A layer stack of its own for any patch, beside the one '
                'above.'),
            panel=self._perPatchBox, index=index)
        index += 2
        for widget in (self._stackNote, self._assemblyNote):
            layout.insertWidget(index, widget)
            index += 1

    # -- where each control lands ------------------------------------------ #

    def field_form(self, field_id: str, classification):
        """Put the where-question above the how-thick one (LAYER-01).

        Both halves are `DERIVATION` fields, so the shared form would draw
        them in declaration order inside one `Guided` box, with the free-text
        patch list first and the named list of boundaries nowhere near it.
        """
        if not hasattr(self, '_surfaceForm'):
            return None
        if field_id == self.PATCH_MODE_FIELD:
            return self._surfaceForm
        if field_id in self._STACK_FIELDS.values() or field_id == (
                'gmsh.boundary_layers.elements_per_layer'):
            return self._stackForm
        if field_id == self.PATCH_FIELD:
            # Plan 40 UXD9 (#46). The selection is made in the table; the
            # field is its storage, so its editor exists (the table reads and
            # writes through it) and is never drawn. A name in it that no
            # prepared patch answers to shows in the table as "not in the
            # prepared geometry", where it can be unticked.
            return self._patchStoreForm
        return None

    def renders_field(self, field_id: str) -> bool:
        """Plan 41 GN10. The per-patch stacks are the panel's rows."""
        if field_id == 'gmsh.boundary_layers.stacks':
            return False
        return super().renders_field(field_id)

    def field_forms(self):
        return ((self._surfaceForm, self._stackForm)
                if hasattr(self, '_surfaceForm') else ())

    def advancedHolds(self, editor) -> bool:
        """Whether the Advanced box is what draws this editor's row."""
        return self._advanced.isAncestorOf(editor.editor)

    def _fillFirstHeight(self, metres: float) -> bool:
        """Plan 43 LY13 D1. The y+ estimate goes into First height."""
        editor = self._editors.get('gmsh.boundary_layers.first_height')
        if editor is None:
            return False
        fill_editor(editor, metres)
        return True

    def derived_quantities(self) -> tuple:
        """LAYER-04. The total the four inputs add up to, in metres.

        R117 showed the stack twice and let the two copies disagree. The
        total is the number a reader checks the near-wall resolution with,
        so it is stated beside the inputs rather than left to be multiplied
        out by hand.
        """
        stack, _values = self.derivedStack()
        if stack is None:
            return ()
        return ((self.tr('Total thickness'),
                 display_unit.significant(
                     display_unit.to_display(stack.total_thickness)),
                 display_unit.current()),)

    def refresh(self) -> None:
        super().refresh()
        if hasattr(self, '_foldLayerStacks'):
            count_fold(self._foldLayerStacks, fold_rows(self.stacks_panel))
        if not hasattr(self, '_stackNote'):
            return
        editor = self._editors.get(self.PATCH_MODE_FIELD)
        if editor is not None:
            editor.connectOnce(self._onPatchModeChanged)  # DP-6343
            self.describeModeChoices(editor)
        self.updatePatchSelector()
        self._onlyWalls.say(
            () if outer_domain_on(self._client) or self.meshesASection()
            else self.preparedPatches())
        # A refresh that changes the field set builds new editors, so the
        # live hook is connected here, once per editor (DP-6343).
        for field_id in self._STACK_FIELDS.values():
            editor = self._editors.get(field_id)
            if editor is not None:
                editor.connectOnce(self._onStackFieldChanged)  # DP-6343
        self.updateStackNote()
        self.updateAssemblyNote()
        switch = self._editors.get(self.SWITCH_FIELD)
        if switch is not None:
            switch.connectOnce(self.followLayerSwitch)  # DP-6343
        self.followLayerSwitch()

    SWITCH_FIELD = 'gmsh.boundary_layers.enabled'

    def followLayerSwitch(self, *_args) -> None:
        """Plan 40 UXB6 (#47). The page's own boxes follow the switch.

        The thickness rows leave through their registry clause; the box they
        sit in leaves with its last row. The tick list keeps its selection
        and is disabled, because a proposed selection is stored while the
        switch is off.
        """
        if not hasattr(self, '_surfaceBox'):
            return
        editor = self._editors.get(self.SWITCH_FIELD)
        on = bool(editor.value()) if editor is not None else True
        # DP-9091. A flat section grows none, so what would size and place
        # them is off; the switch and the note above say why.
        self._surfaceBox.setEnabled(on and not self._sectionSaid)
        self._stackBox.setEnabled(not self._sectionSaid)
        live = [self._editors[field_id] for field_id in self._STACK_FIELDS.values()
                if field_id in self._editors]
        applies = not live or any(item.applies() for item in live)
        fold = getattr(self, '_foldStack', None)
        if fold is None:
            self._stackBox.setVisible(applies)
        else:
            # GFIT: the box stands behind its fold, which leaves with it.
            fold.setVisible(applies)
            self._stackBox.setVisible(applies and fold.isChecked())

    # -- which patches grow layers ----------------------------------------- #

    def preparedPatches(self) -> list:
        """``(patch name, boundary category)`` for the prepared geometry.

        R118. These are the names the user gave the boundaries two steps
        earlier -- `inlet`, `outlet`, `wall_venturi` -- which is what makes a
        selection something a user can make. The category is the one snappy
        publication reads, so both engines agree on which patch is a wall.
        """
        # DP-5717. A geometry build replaced the prepared surfaces: the
        # boundaries a layer can stand on are the built model's, named as the
        # run names them, with front/back of a 2D case as `empty`.
        # DP-7873. What a surface was made (a fan, a baffle, one side of a
        # pair) decides, as it does in the run: such a surface is no wall.
        # DP-9608. A pair made since the geometry was prepared counts too.
        manifest = counting_the_pairs_of_now(
            self._client, self.preparedGroupManifest())
        built = self.builtPatches(dict(boundaries_from_manifest(manifest)))
        if built:
            inside = inside_surfaces(manifest)
            return [(name, 'interface' if name in inside else category)
                    for name, category in built]
        categories = dict(boundaries_from_manifest(manifest))
        # DP-92. Through the canonical map, because the second half of an
        # interface written twice is merged away before the mesher sees it:
        # offering it here is offering a patch layers cannot grow on.
        canonical = canonical_patch_names(manifest)
        patches, seen = [], set()
        for group in manifest.get('groups') or ():
            if not isinstance(group, dict):
                continue
            name = str(group.get('solver_name')
                       or group.get('name') or '').strip()
            if not name or canonical.get(name, name) != name or name in seen:
                continue
            seen.add(name)
            patches.append((name, str(
                categories.get(name) or group.get('category')
                or 'wall').lower()))
        # DP-8143. And the surfaces Build solid made beside them, all by the
        # names the run knows them by.
        try:
            from foammesh.core.gmsh import geometry_build

            now, known, made = geometry_build.model_surfaces(
                self._client.case_path, dict(patches))
        except Exception:                        # noqa: BLE001 - advisory
            return patches
        rows = {}
        for name, category in patches:
            name = now.get(name, name)
            rows.setdefault(name, known.get(name, category))
        for name in made:
            rows.setdefault(name, known[name])
        return list(rows.items())

    def insideWords(self) -> dict:
        """Name -> what it is, for each surface inside the model."""
        words = {'fan': self.tr('fan'), 'porous': self.tr('porous face'),
                 'blockingBaffle': self.tr('baffle')}
        return {name: words.get(kind, self.tr('internal face'))
                for name, kind in inside_surfaces(
                    self.preparedGroupManifest()).items()}

    def builtPatches(self, categories=None) -> list:
        """DP-5717. ``(patch name, category)`` of the model the geometry
        build made, when it replaced the prepared surfaces; else ``[]``."""
        try:
            case_path = self._client.case_path
        except Exception:                        # noqa: BLE001
            return []
        if not case_path:
            return []
        try:
            from foammesh.core.gmsh import geometry_build

            built = geometry_build.built_model(case_path, categories)
        except Exception:                        # noqa: BLE001 - advisory
            return []
        return [(str(row['name']), str(row.get('category') or 'wall'))
                for row in built.get('patches') or ()]

    def oneCellBuild(self) -> list:
        """DP-5717. The front/back patches of a built 2D-case or wedge model
        (declared ``empty``/``wedge``), or ``[]``."""
        return [name for name, category in self.builtPatches()
                if category in ('empty', 'wedge')]

    MAKE_SOLIDS_FIELD = 'gmsh.describe_geometry.make_solids'

    def meshesASection(self) -> bool:
        """DP-8942. Whether the run meshes a flat section, which grows no
        layer: Mesh dimension says so, or the geometry is faces alone. That
        field stands on a later page and starts at three-dimensional."""
        if self.dimensionTyped() in PLANAR_MODES:
            return True
        volumes, counted_by = prepared_volume_count(self.preparedRevision())
        if counted_by != 'cad_regions' or volumes:
            return False
        try:
            if self._client.field_values((self.MAKE_SOLIDS_FIELD,)).get(
                    self.MAKE_SOLIDS_FIELD):
                return False                # the import may close the faces
            case_path = getattr(self._client, 'case_path', None)
            if not case_path or not geometry_build_steps(case_path):
                return True
            from foammesh.core.gmsh.geometry_build import built_volumes

            return not built_volumes(case_path)
        except Exception:                        # noqa: BLE001 - advisory
            return False

    def preparedRegions(self) -> list:
        """The prepared regions, or none on a model a geometry build
        replaced: their patch lists name surfaces that are gone."""
        if self.builtPatches():
            return []
        return super().preparedRegions()

    def preparedIdentity(self) -> dict:
        """Patch name -> what the viewport and the selection know it by.

        LAYER-01. A row that names a surface has to be able to point at it:
        the actor is keyed by geometry id and the selection service by the
        prepared boundary's stable id, and both are recorded on the group the
        name came from.
        """
        identity = {}
        for group in self.preparedGroupManifest().get('groups') or ():
            if not isinstance(group, dict):
                continue
            name = str(group.get('solver_name')
                       or group.get('name') or '').strip()
            if not name or name in identity:
                continue
            geometry_id = str(group.get('geometry_id') or '').strip()
            if not geometry_id:
                for ref in group.get('source_refs') or ():
                    if isinstance(ref, dict):
                        geometry_id = str(ref.get('geometry_id') or '').strip()
                        if geometry_id:
                            break
            patch_uuid = str(group.get('patch_uuid') or '').strip()
            identity[name] = (self._drawnAs(patch_uuid) or geometry_id,
                              patch_uuid)
        return identity

    @staticmethod
    def _drawnAs(patch_uuid: str) -> str:
        """The id the view keeps the surface of *patch_uuid* under, or ''.

        DP-8062. The group records the id of the imported file, which the
        view has no actor for. The selection service has the row of each
        prepared surface.
        """
        try:
            entity = app.selectionService.entity(patch_uuid)
        except (AttributeError, ValueError):
            return ''
        return next(iter(entity.geometry_ids), '') if entity else ''

    def surfaceColour(self, geometry_id: str):
        """The colour the viewport draws one prepared boundary in."""
        if not geometry_id:
            return None
        window = getattr(app, 'window', None)
        manager = getattr(window, 'geometryManager', None)
        if manager is None:
            return None
        try:
            info = manager.actorInfo(geometry_id)
        except Exception:                        # noqa: BLE001 - advisory only
            return None
        return None if info is None else info.color()

    def surfaceSwatches(self) -> dict:
        """Patch name -> the swatch drawn beside its row."""
        return dict(getattr(self, '_patchSwatches', {}))

    def eligibleWalls(self) -> tuple:
        """The prepared boundaries a layer may stand on.

        LAYER-03. One rule, shared with the run: `eligible_wall_names` is the
        same function `runner_v1` calls when the choice is every eligible
        wall, so the list a user ticks from cannot differ from the list Gmsh
        extrudes.
        """
        return tuple(eligible_wall_names(self.preparedPatches()))

    def layeredWalls(self) -> tuple:
        """The walls the page grows layers on: ticked, or every eligible.

        A solid needs no layer: under every eligible wall its own walls grow
        none beside a fluid, as in the run (DP-6739).
        """
        if self.patchMode() != MODE_ALL_WALLS:
            return tuple(self.selectedPatches())
        walls, solid = self.eligibleWalls(), self.solidRegions()
        owners = self.regionsByPatch(self.preparedRegions())
        kept = tuple(name for name in walls
                     if not owners.get(name) or owners[name] - solid)
        return kept or walls

    def solidRegions(self) -> set:
        """The prepared regions that are solid, imported or typed so."""
        from foammesh.core.gmsh.execution import solid_labels

        return solid_labels(self.preparedGroupManifest(), self.typedSolids())

    def patchMode(self) -> str:
        """Whether the ticks are the answer, or every eligible wall is."""
        editor = self._editors.get(self.PATCH_MODE_FIELD)
        if editor is None:
            return ''
        return normalise_mode(editor.value())

    def preparedFaceFacts(self) -> dict:
        """The same, with each interface folded onto the face that survives.

        DP-92. The merged-away half of an interface takes its neighbours with
        it. Leaving them behind is how the first version of this read that
        the `annulus_shell` interface touched nothing in its own volume,
        which is the whole of what [DP-91](#dp-91) refuses.
        """
        measured = self.measuredFaces()
        canonical = {name: (fact['interface'] or name)
                     for name, fact in measured.items()}
        facts = {}
        for name, fact in measured.items():
            home = canonical.get(name, name)
            entry = facts.setdefault(
                home, {'planar': fact['planar'], 'adjacent': set(),
                       'interface': fact['interface']})
            entry['adjacent'].update(
                canonical.get(other, other) for other in fact['adjacent'])
        for name, entry in facts.items():
            entry['adjacent'] = sorted(entry['adjacent'] - {name})
        return facts

    def followedNames(self, names) -> list:
        """DP-8391. *names* as the run reads them: a wall put in another
        group since it was ticked goes by the name it has now."""
        try:
            from foammesh.core.gmsh import geometry_build
            from foammesh.core.gmsh.execution import geometry_build_steps

            case_path = self._client.case_path
            if not names or not case_path \
                    or not geometry_build_steps(case_path):
                return list(names)
            return geometry_build.followed_selection(
                case_path, names, lambda: {
                    name for name, _category in self.preparedPatches()})
        except Exception:                        # noqa: BLE001 - advisory
            return list(names)

    def selectedPatches(self) -> list:
        """The patch names the field holds, in the order they were written,
        each as the model names its wall now."""
        editor = self._editors.get(self.PATCH_FIELD)
        raw = editor.value() if editor is not None else ''
        names, seen = [], set()
        for candidate in str(raw or '').replace('\n', ',').split(','):
            name = candidate.strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return self.followedNames(names)

    def chosenPatches(self, selected=None) -> list:
        """DP-9004. The walls the choice on screen names. The field is empty
        under "All eligible walls" on a case whose mesh held the step: the
        walls are then read off the geometry, as the list and the run do."""
        if selected is None:
            selected = self.selectedPatches()
        if self.patchMode() == MODE_ALL_WALLS:
            walls = list(self.eligibleWalls())
            if walls and set(walls) != set(selected):
                return walls
        return list(selected)

    def followNewNames(self, names: dict) -> None:
        """DP-8377. Surfaces were renamed, old name to new: ticks not stored
        yet stay on their surfaces, and so do the rows below."""
        self.stacks_panel.followNewNames(names)
        case, own = self._ownChoice
        if own is not None:
            self._ownChoice = (case, renamed_names(own, names))
        self._boxFollowed(self.PATCH_FIELD,
                          lambda text: renamed_list(text, names))
        editor = self._editors.get(self.PATCH_FIELD)
        if editor is None or self.PATCH_FIELD not in self._pending:
            return
        held = [name.strip() for name in str(editor.value() or '').replace(
            '\n', ',').split(',') if name.strip()]
        if set(held) & set(names):
            self.writeSelection(renamed_names(held, names))
            self._onPatchFieldEdited()

    def patchesWereSet(self) -> bool:
        """Whether the case has an answer for the list, empty or not.

        DP-1031. The stored field is None until something writes it, and ''
        once a user unticks every surface and presses Update. Both used to
        read as "empty", so the walls were proposed over the user's choice
        on the refresh that Update itself triggers. A pending edit counts as
        an answer too.
        """
        if self.PATCH_FIELD in getattr(self, '_pending', {}):
            return True
        try:
            raw = self._client.field_values((self.PATCH_FIELD,)).get(
                self.PATCH_FIELD)
        except Exception:                                   # noqa: BLE001
            return False
        return raw is not None

    def describeModeChoices(self, editor) -> None:
        """DP-1031. Say at the choice that it locks the list below."""
        combo = getattr(editor, 'editor', None)
        if combo is None or not hasattr(combo, 'findData'):
            return
        index = combo.findData(MODE_ALL_WALLS)
        if index < 0:
            index = combo.findText(self.tr('All eligible walls'))
        if index >= 0:
            combo.setItemData(index, self.lockedListText(),
                              Qt.ItemDataRole.ToolTipRole)

    def lockedListText(self) -> str:
        return str(self.tr(
            'The list is locked: every eligible wall is ticked, and the run '
            'reads them off the geometry it imports. Choose Selected to tick '
            'or untick surfaces yourself.'))

    def writeField(self, field_id, value) -> None:
        """Put a value the page proposes into one of its own editors."""
        editor = self._editors.get(field_id)
        if editor is None or editor.value() == value:
            return
        editor.set_value(value)
        self._on_field_changed(field_id, value)

    def writeSelection(self, names) -> None:
        """Put a selection into the field the runner actually reads."""
        editor = self._editors.get(self.PATCH_FIELD)
        if editor is None:
            return
        value = ', '.join(names)
        if str(editor.value() or '') == value:
            return
        editor.set_value(value)
        # `set_value` blocks the editor's own signal, so the edit has to be
        # recorded here or `Update` would stay disabled over a changed field.
        self._on_field_changed(self.PATCH_FIELD, value)

    def updatePatchSelector(self) -> None:
        """Rebuild the tick boxes, and default them to the walls.

        Plan 33 section 1.1. An empty field used to mean every boundary
        surface, which is what the pipeline shipped and what put prisms on
        the venturi inlet and outlet planes. It now means nothing is chosen
        and the run is refused, so the page proposes the wall boundaries and
        says that it has done so. `All eligible walls` is the other answer:
        the ticks then follow the geometry in front of the run.
        """
        if not hasattr(self, '_surfaceBox'):
            return
        editor = self._editors.get(self.PATCH_FIELD)
        if editor is not None:
            editor.connectOnce(self._onPatchFieldEdited)  # DP-6343
        patches = self.preparedPatches()
        regions = self.preparedRegions()
        selected = self.selectedPatches()
        mode = self.patchMode()
        known = {name for name, _category in patches}
        if self._heldByItsMesh():
            # DP-7876. The run read these walls off the geometry itself, so
            # nothing is owed to the settings its mesh was made from: they
            # are shown, and stored once the step is unlocked.
            self._modeRead = (self._caseRead(), mode)       # DP-8557
            if mode != MODE_ALL_WALLS:
                self._ownChoice = ('', None)
            if mode == MODE_ALL_WALLS:
                selected = list(self.eligibleWalls()) or selected
            self.rebuildPatchChecks(patches, selected, regions)
            self.updateCatalogueNote(patches)
            self.updateSelectedCount(mode)
            self.updatePatchNote(patches, selected, [])
            return
        if self._followMode(mode, selected):
            selected = self.selectedPatches()
        if (patches and selected and self._proposedNames
                and set(selected) == set(self.followedNames(
                    self._proposedNames))
                and (self._proposedAgainst != known
                     or set(selected) & set(self.insideWords()))):
            # LAYER-02. The list is the current prepared revision, so a
            # proposal this page made against an earlier one is withdrawn and
            # made again. Only the page's own proposal is dropped: a name a
            # user typed is theirs, and it goes on showing even where the
            # prepared geometry cannot answer to it.
            self.writeSelection([])
            selected = []
            withdrawn = True
        else:
            withdrawn = False
        proposed = []
        if (mode == MODE_ALL_WALLS and len(regions) > 1
                and not self.patchesWereSet()
                and self.assemblyLayerRefusal(
                    enabled=True, patches=list(self.eligibleWalls()),
                    patch_mode=mode)):
            # DP-2875. A new case grows layers on every eligible wall (Plan 40
            # UXA1), and on an assembly those walls bound more than one
            # volume, which the run refuses. MEASURED on `gmsh jacketed_pipe`
            # with every default: Generate refused "boundary layers are not
            # supported on a 2-volume assembly ...". Nobody chose that mode,
            # so the page answers as it does for a selection nobody made
            # (DP-88): the walls of one volume, ticked, and layers off when
            # no such set meshes.
            mode = MODE_SELECTED
            self.writeField(self.PATCH_MODE_FIELD, MODE_SELECTED)
            # DP-6678. Where the refusal is a volume with another inside it,
            # the walls of the fluid volumes (a solid needs no layer), else
            # of the volume with the hole alone; otherwise as before.
            proposed = (self.wallsBesideAHoledVolume(patches)
                        or self.proposedSelection(patches, regions))
            if proposed and self.assemblyLayerRefusal(
                    enabled=True, patches=proposed, patch_mode=MODE_SELECTED):
                # A patch bounding both volumes is still one volume's wall to
                # the ranking; the run's own pre-flight is the judge.
                proposed = []
            if proposed:
                self.writeSelection(proposed)
                self.rememberProposal(proposed, known)
            else:
                self.writeField(self.SWITCH_FIELD, False)
            self.storeProposal(self.PATCH_MODE_FIELD, self.SWITCH_FIELD)
            selected = self.selectedPatches()
        elif mode == MODE_ALL_WALLS:
            # The choice is the answer, so the names are only a record of it.
            # Keeping them in step means a saved case still reads as the set
            # it would grow on, and a reader can see which surfaces those are.
            walls = list(self.eligibleWalls())
            if walls and set(walls) != set(selected):
                self.writeSelection(walls)
                self.rememberProposal(walls, known)
                self.storeProposal()
                selected = self.selectedPatches()
        elif patches and not selected and (
                withdrawn or not self.patchesWereSet()):
            # DP-1031. Only a list nobody has answered is proposed for. An
            # empty list a user stored is their answer: nothing grows, and
            # the note below says the run will be refused.
            proposed = self.proposedSelection(patches, regions)
            if proposed:
                self.writeSelection(proposed)
                self.rememberProposal(proposed, known)
                self.storeProposal()
                selected = self.selectedPatches()
        self.rebuildPatchChecks(patches, selected, regions)
        self.updateCatalogueNote(patches)
        self.updateSelectedCount(mode)
        self.updatePatchNote(patches, selected, proposed)

    #: The case and the mode the list was last read with, and the case and
    #: the ticks a person had made before every eligible wall was chosen.
    _modeRead: tuple = ('', '')
    _ownChoice: tuple = ('', None)

    def _caseRead(self) -> str:
        return str(getattr(self._client, 'case_path', None) or '')

    def _followMode(self, mode: str, selected) -> bool:
        """Keep a person's ticks over `All eligible walls` and back.

        DP-8557. Under that choice the list records the walls of the model,
        written over the ticks: back at `Selected`, 904 of 906 were all 906.
        True when the ticks were put back. A list that left no wall out, or
        that this page proposed, is nobody's choice: the page's own rule
        answers for it, with the walls the model has by then.
        """
        case = self._caseRead()
        before, self._modeRead = self._modeRead, (case, mode)
        if before[0] != case or before[1] == mode:
            return False
        if mode == MODE_ALL_WALLS:
            own = (self.patchesWereSet() and set(selected) not in (
                set(self.eligibleWalls()),
                set(self.followedNames(self._proposedNames))
                if self._proposedNames else None))
            self._ownChoice = (case, list(selected) if own else None)
            return False
        (made_in, names), self._ownChoice = self._ownChoice, ('', None)
        if (names is None or made_in != case
                or set(selected) != set(self.eligibleWalls())):
            return False
        self.writeSelection(self.followedNames(names))
        self.storeProposal()
        return True

    def _onPatchModeChanged(self, *_args) -> None:
        """Choosing `All eligible walls` re-reads the prepared geometry."""
        if getattr(self, '_readingMode', False):
            return
        self._readingMode = True
        try:
            self.updatePatchSelector()
            self.updateAssemblyNote()
        finally:
            self._readingMode = False

    #: The selection this page proposed, and the boundaries it was proposed
    #: against. A proposal is the page's own answer to one prepared revision;
    #: a name the user typed is not, and is never withdrawn behind their back.
    _proposedNames: tuple = ()
    _proposedAgainst: frozenset = frozenset()

    def _heldByItsMesh(self) -> bool:
        """Whether this step is locked, by the page or already by the case.

        DP-7876. The page is read again before the lock reaches it, so the
        states it was read with answer too.
        """
        state = self.page_model().get('state') or {}
        return self._resultLockedFlag or any(
            self.task_id in (state.get(key) or ())
            for key in ('locked', 'locked_steps'))

    def rememberProposal(self, names, known) -> None:
        """Record that this selection is the page's own, not the user's."""
        self._proposedNames = tuple(names)
        self._proposedAgainst = frozenset(known)

    def storeProposal(self, *fields) -> None:
        """Write the proposed selection through, instead of leaving it dirty.

        R118 pre-ticks the wall patches so layers do not grow across the inlet
        and outlet. It wrote that proposal into the widget only. The stored
        field stayed empty, and an empty field means *every* boundary surface
        -- so the page showed wall-only ticks while a run would have layered
        the flow faces, which is the exact defect R118 records fixing.

        MEASURED in the T1 strict-GUI sweep, every Gmsh run of ten: the
        proposal re-dirtied the page inside `refresh()` immediately after each
        successful Update, so `Update` stayed lit over an edit the user had
        just saved, the page could never reach a clean state, and the harness
        recorded `the page refused the edit and kept it pending` on all ten.

        The proposal is the page's own, not the user's, so it is stored at the
        moment it is made. `apply()` refreshes on success, which re-enters
        `updatePatchSelector`; by then the field answers and no second
        proposal is made, but the guard makes that termination explicit rather
        than incidental.

        DP-7945. *fields* are the ones the page filled in besides the list.
        Refused, they are no edit of anybody's: held as one, they were sent
        again by every Next, which was refused again.
        """
        if getattr(self, '_storingProposal', False):
            return
        self._storingProposal = True
        try:
            self.apply(proposal=True, own=(self.PATCH_FIELD, *fields))
        finally:
            self._storingProposal = False

    def rebuildPatchChecks(self, patches, selected, regions=()) -> None:
        """Show one row a surface, making only what is not shown already.

        DP-8505. MEASURED with a part of 906 surfaces: 14 s and 18 s of one
        Proceed went on these rows, made twice for a page that was not open,
        and every row added measured all the rows before it.
        """
        rows, ticks = [], {}

        def row(name, label, checked, geometry_id=''):
            rows.append((name, label, geometry_id, locked))
            ticks[name] = checked
        chosen = set(selected)
        locked = self.patchMode() == MODE_ALL_WALLS
        identity = self.preparedIdentity()
        # DP-88. On an assembly the rule is which volume a patch bounds,
        # and a user told to "name the patches of one volume" had nothing
        # on screen saying which those were.
        owners = self.regionsByPatch(regions) if len(regions) > 1 else {}
        inside = self.insideWords()
        for name, category in patches:
            if locked and name in inside:
                continue                # DP-7873: no wall, so not in the list
            label = f'{name} ({inside.get(name, category)})'
            volumes = sorted(owners.get(name, ()))
            if volumes:
                label = str(self.tr('%s — %s')) % (label,
                                                   ', '.join(volumes))
            row(name, label, name in chosen,
                identity.get(name, ('', ''))[0])
        # A name in the field that no prepared patch answers to still has to
        # show, or the boxes would quietly contradict the field -- and the
        # runner warns about exactly that name when the run reaches it.
        replaced = set(self.buildReplacedNames()) if any(
            name not in ticks for name in selected) else set()
        for name in selected:
            if name not in ticks and not (
                    locked and name in inside):
                # DP-5717. A wall the geometry build took away says so.
                text = (self.tr('%s — replaced by the geometry build')
                        if name in replaced
                        else self.tr('%s — not in the prepared geometry'))
                row(name, str(text) % name, True)
        self._patchLocked = locked
        if rows == self._patchRows:
            self._tickRows(ticks)
        else:
            self._layRows(rows, ticks)
        self._syncPatchTable()

    #: Rows made in one go; of a longer list the rest follows in slices, and
    #: only while the list is on screen.
    ROWS_AT_ONCE = 60

    def _tickRows(self, ticks) -> None:
        """The same rows again: their ticks and colours as they are now."""
        self._patchTicks = ticks
        for name, box in self._patchChecks.items():
            if box.isChecked() != ticks[name]:
                box.blockSignals(True)
                box.setChecked(ticks[name])
                box.blockSignals(False)
        for name, _label, geometry_id, _locked in self._patchRows:
            swatch = self._patchSwatches.get(name)
            if swatch is None:
                continue
            colour = self.surfaceColour(geometry_id)
            shown = swatch_color(swatch)
            if (colour and colour.name()) != (shown and shown.name()):
                apply_color_swatch(swatch, colour)

    def _layRows(self, rows, ticks) -> None:
        """Show *rows*: those made already are written anew where they stand.

        DP-8542. MEASURED: taking 906 rows out to put the same ones back held
        the window for 4 s when the walls layers grow on were changed from
        all to selected.
        """
        table = self._patchTable
        # Taken out one by one, the cell widgets unparented first:
        # `deleteLater` alone leaves a widget in the tree until the event loop
        # next runs, so a refresh that renamed every boundary showed both
        # namings at once.
        for index in range(len(rows), self._rowsMade):
            for column in range(table.columnCount()):
                widget = table.cellWidget(index, column)
                if widget is not None:
                    widget.setParent(None)
                    widget.deleteLater()
        before = self._patchRows
        self._patchRows, self._patchTicks = rows, ticks
        self._rowsMade = min(self._rowsMade, len(rows))
        self._patchChecks = {}
        self._patchSwatches = {}
        for index in range(self._rowsMade):
            name = rows[index][0]
            self._patchChecks[name] = table.cellWidget(index, 1)
            self._patchSwatches[name] = table.cellWidget(
                index, 0).findChild(QLabel, 'gmshLayerSwatch')
            if rows[index] != before[index]:
                self._writeRow(index)
        self._tickRows(ticks)
        if table.rowCount() != len(rows):
            table.setRowCount(len(rows))
        table.setFixedHeight(
            table.horizontalHeader().height() + 2 + sum(
                table.rowHeight(index) for index in range(len(rows))))
        if len(rows) <= self.ROWS_AT_ONCE:
            self._makeRows()

    def _makeRows(self) -> None:
        """Make the next rows of the list, from the top down."""
        end = min(self._rowsMade + self.ROWS_AT_ONCE, len(self._patchRows))
        for index in range(self._rowsMade, end):
            self._makeRow(index)
        self._rowsMade = end

    def _fillRows(self) -> None:
        """Make the rows still missing, a slice in each turn of the loop."""
        self._fillingRows = False
        if (self._rowsMade < len(self._patchRows)
                and self._patchTable.isVisible()):
            self._makeRows()
            self._fillRowsSoon()

    def _fillRowsSoon(self) -> None:
        if (not self._fillingRows and self._rowsMade < len(self._patchRows)):
            self._fillingRows = True
            QTimer.singleShot(0, self, weak_slot(self._fillRows))

    _fillingRows = False

    def tickedPatches(self) -> list:
        """The ticked names, of rows not made yet too, in the list's order."""
        return [name for name, *_rest in self._patchRows
                if self._patchTicks.get(name)]

    def _syncPatchTable(self) -> None:
        """The table shows when it has rows and is a choice, or is asked for."""
        rows = self._patchTable.rowCount() > 0
        self._patchTable.edited_fields = (self.PATCH_FIELD,) if rows else ()
        locked = bool(getattr(self, '_patchLocked', False))
        fold = getattr(self, '_patchFold', None)
        if fold is not None:
            fold.setVisible(rows and locked)
        self._patchTable.setVisible(
            rows and (not locked or fold is None or fold.isChecked()))
        self._fillRowsSoon()

    def _makeRow(self, row: int) -> None:
        """One row: the colour the surface is drawn in, then its name.

        LAYER-01. The colour is the only thing that ties a name in this
        column to a face in the viewport, and it is read from the actor
        rather than assigned here, so a row cannot show a colour the surface
        is not drawn in.
        """
        name, _label, geometry_id, _locked = self._patchRows[row]
        table = self._patchTable
        swatch = QLabel(table)
        swatch.setObjectName('gmshLayerSwatch')
        swatch.setFixedSize(16, 16)
        swatch.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        apply_color_swatch(swatch, self.surfaceColour(geometry_id))
        holder = QWidget(table)
        QHBoxLayout(holder).addWidget(swatch)
        holder.layout().setContentsMargins(MARGIN_TIGHT, 0, MARGIN_TIGHT, 0)
        table.setCellWidget(row, 0, holder)
        box = QCheckBox(table)
        box.setObjectName('gmshLayerPatch')
        box.setChecked(self._patchTicks[name])
        box.toggled.connect(
            lambda state: self._onPatchToggled(self._patchRows[row][0], state))
        table.setCellWidget(row, 1, box)
        self._patchChecks[name] = box
        self._patchSwatches[name] = swatch
        self._writeRow(row)

    def _writeRow(self, row: int) -> None:
        """What the box of a row says, and whether it can be ticked."""
        name, label, _geometry_id, locked = self._patchRows[row]
        box = self._patchChecks[name]
        box.setText(label)
        box.setProperty('foammeshLayerPatch', name)
        box.setAccessibleName(str(self.tr('Grow layers on %s')) % name)
        box.setEnabled(not locked)
        # DP-1031. A disabled box with no reason read as a broken list.
        box.setToolTip(self.lockedListText() if locked else '')
        if box.isVisible():         # its new text is cut to the width it has
            QApplication.sendEvent(box, QResizeEvent(box.size(), box.size()))

    def updateCatalogueNote(self, patches) -> None:
        """LAYER-02. One sentence when the boundaries cannot be listed."""
        if not hasattr(self, '_catalogueNote'):
            return
        empty = not patches
        if empty:
            self._catalogueNote.setText(self.tr(
                'No prepared geometry has been read, so the boundaries of '
                'this case cannot be listed here yet'))
        # W-O1. Never on the form. See `describeSurfaceBox`.
        self._catalogueNote.setVisible(False)
        self.describeSurfaceBox(empty)

    def describeSurfaceBox(self, empty: bool) -> None:
        """Say what the tick list is, and why it is empty when it is.

        W-O1. One tooltip on one box rather than two paragraphs stacked over
        it. Composed here so the two sentences cannot disagree about whether
        there is anything to tick.
        """
        box = getattr(self, '_surfaceBox', None)
        scope = getattr(self, '_scopeNote', None)
        if box is None or scope is None:
            return
        said = scope.text()
        if empty:
            said = (said + ' ' + self._catalogueNote.text()).strip()
        box.setToolTip(said)
        box.setAccessibleDescription(said)

    def updateSelectedCount(self, mode: str = '') -> None:
        """LAYER-01. How many of the listed surfaces a layer stands on."""
        if not hasattr(self, '_selectedCount'):
            return
        total = len(self._patchRows)
        chosen = len(self.tickedPatches())
        text = str(self.tr('%d of %d surfaces chosen')) % (chosen, total)
        if mode == MODE_ALL_WALLS:
            text += ' ' + self.lockedListText()
        self._selectedCount.setText(text)
        self._selectedCount.setSummary(
            str(self.tr('%d of %d surfaces chosen')) % (chosen, total))
        # W-O1. A count of a list that has no rows counts nothing: on a case
        # with no prepared geometry this read "0 of 0 surfaces chosen" over
        # an empty box. It is a derived quantity once there is something to
        # derive it from, and Plan 33 section 1 keeps those.
        self._selectedCount.setVisible(total > 0)

    def highlightSurface(self, name: str) -> None:
        """Show the surface a row names, where the user can see it.

        LAYER-01. The same stable id every other page keys a boundary by, so
        ticking a row here lights up the same face the geometry list does.
        The lighting up is the `select` call below; the signal above it only
        says the page moved on, for anything holding a stale selection.
        """
        reference = self.preparedIdentity().get(name, ('', ''))[1]
        self.selectedSurfaceChanged.emit(reference)
        if not reference:
            return
        try:
            if app.selectionService.entity(reference) is not None:
                app.selectionService.select((reference,))
        except (AttributeError, ValueError):
            pass

    def _onPatchToggled(self, name: str = '', checked: bool = False) -> None:
        if name:
            self._patchTicks[name] = bool(checked)
        self.writeSelection(self.tickedPatches())
        self.updateSelectedCount(self.patchMode())
        self.updatePatchNote(self.preparedPatches(), self.selectedPatches(),
                             [])
        self.updateAssemblyNote()
        if name and checked:
            self.highlightSurface(name)

    def _onPatchFieldEdited(self, *_args) -> None:
        """Typing in the field is the same edit as ticking a box."""
        patches = self.preparedPatches()
        selected = self.chosenPatches()
        self.rebuildPatchChecks(patches, selected, self.preparedRegions())
        self.updatePatchNote(patches, selected, [])
        self.updateAssemblyNote()

    def updatePatchNote(self, patches, selected, proposed) -> None:
        """Say what a run would do now, in patch names."""
        selected = self.chosenPatches(selected)
        self._sectionSaid = self.meshesASection()
        self._patchNote.setToolTip('')
        thin = self.oneCellBuild()
        if thin:
            # DP-5718. A one-cell-thick built case grows its layer in its own
            # plane (`stages.layers.grow_in_plane_layers`), off the edges the
            # ticked walls share with the front and back; the page says how,
            # since the front and back are not walls to tick.
            text = str(self.tr(
                'The geometry build made a mesh one cell thick (%s). The '
                'layer grows in that plane, off the edges each ticked wall '
                'shares with those faces, and the one cell carries it '
                'through. Tick walls only: %s are not walls.')) % (
                    ', '.join(thin), ' and '.join(thin))
            self._patchNote.setText(display_unit.in_text(text))
            self._patchNote.setSummary(text.split('. ')[0])
            self._patchNote.setVisible(True)
            return
        if not patches and not selected:
            self._patchNote.setText(self.tr(
                'No prepared geometry yet, so there are no patch names to '
                'offer. Prepare the geometry, or type a comma-separated list '
                'of patch names into Patches.'))
            # W-O1. The state of the case, plus what to type where. Neither
            # is a setting, and the second one names a field this page owns,
            # so both go onto that field and the box around the list.
            self._patchNote.setVisible(False)
            editor = self._editors.get(self.PATCH_FIELD)
            if editor is not None:
                editor.editor.setToolTip(self._patchNote.text())
            return
        if not selected:
            # Plan 33 section 1.1. This used to read "layers grow on every
            # boundary surface", which is what the runner did and what put
            # prism cells across the inlet and the outlet. Nothing ticked is
            # now nothing grown, and the run says so before it starts.
            text = str(self.tr(
                'Nothing is ticked, so no layer would grow anywhere and the '
                'run will be refused. Tick the surfaces a layer stands on, '
                'or choose every eligible wall above.'))
            # DP-444. When the offer itself came back empty, the sentence
            # above says what to do and not why there is nothing to do it
            # with. The names are on screen; the categories are not, and the
            # category is the entire reason a surface was not offered. So
            # when every prepared surface was disqualified, name the readings
            # that disqualified them.
            if patches and not eligible_wall_names(patches):
                text += ' ' + str(self.tr(
                    'None of the %d prepared surfaces is offered: a layer '
                    'grows on a wall, and these read as %s. A surface takes '
                    'its category from the leading word of its name unless '
                    'the Geometry page sets one.')) % (
                        len(patches), self.categoriesRead(patches))
            self._patchNote.setText(display_unit.in_text(text))
            self._patchNote.setSummary(text.split('. ')[0])
            self._patchNote.setVisible(True)
            return
        chosen = set(selected)
        inside = self.insideWords()
        flat = [name for name, _category in patches
                if name not in chosen and name not in inside]
        grown = [name for name in selected if name not in inside]
        if self.patchMode() == MODE_ALL_WALLS:
            # DP-9409. The run gives the walls of a solid volume none, so
            # they are not named as growing one.
            solid = self.solidRegions()
            known = self.regionsByPatch(self.preparedRegions())
            grown = [name for name in grown
                     if not known.get(name) or known[name] - solid] or grown
        # DP-9275. Nor those of a volume that goes without layers for a
        # curved wall it shares: the run grows none on them.
        gone = set(self.volumesGivingWay(selected))
        if gone:
            known = self.regionsByPatch(self.preparedRegions())
            grown = [name for name in grown
                     if not known.get(name) or known[name] - gone]
        if self._sectionSaid:
            # DP-8942. The run drops the layers of a section.
            names = grown or list(selected)
            text = str(self.tr(
                'A two-dimensional section grows no boundary layers, so none '
                'will be grown on %s.')) % names_text(names)
            self._patchNote.setText(display_unit.in_text(text))
            self._patchNote.setSummary(text)
            self._patchNote.setToolTip(names_tip(names) or '')
            self._patchNote.setVisible(True)
            return
        text = ((str(self.tr('Layers grow on %s.')) % names_text(grown))
                if grown else '')
        if flat:
            # DP-9391. One surface stays, several stay.
            text += ' ' + (str(self.tr(
                '%s stays flat; FoamMesh rebuilds it from the inner edge of '
                'the layers, so the mesh still closes.')) if len(flat) == 1
                else str(self.tr(
                    '%s stay flat; FoamMesh rebuilds them from the inner edge '
                    'of the layers, so the mesh still closes.'))
            ) % names_text(flat)
        text = ' '.join([text, *self.insideNotes(
            patches, selected, inside)]).strip()
        # DP-8543. Every name of the lists the sentences cut short.
        whole = [grown, flat]
        # DP-8318. Said before the run, which leaves these walls bare.
        for walls, curved in self.layersEndingOnACurve(selected):
            whole += [walls, curved]
            text += ' ' + str(self.tr(
                'No layer would grow on %s: it would end on %s, which is '
                'curved and grows none, and only a flat patch can be closed '
                'there. Layers are needed on %s as well.')) % (
                    names_text(walls), names_text(curved),
                    names_text(curved))
        # DP-5716. A geometry build that took the ticked walls away: the run
        # drops them, and the page says so in the same words.
        replaced = self.buildReplacedNames()
        if replaced:
            from foammesh.core.gmsh.geometry_build import replaced_layer_note

            note = replaced_layer_note(selected, replaced)
            if note:
                text += ' ' + note
        if proposed:
            # Plan 32 W4: say which targets were defaulted, in the words the
            # snappy layers page uses for the same event. The sentence this
            # replaced also read wrongly -- `storeProposal` saves the
            # selection as it is made, so there was nothing left for the
            # user to press Update for.
            text += ' ' + defaulted_targets_sentence(proposed)
        self._patchNote.setText(display_unit.in_text(text))
        self._patchNote.setSummary(text.split('. ')[0])
        self._patchNote.setToolTip('\n\n'.join(
            filter(None, map(names_tip, whole))))
        self._patchNote.setVisible(True)

    def insideNotes(self, patches, selected, inside) -> list:
        """DP-7873. What becomes of the surfaces inside the model."""
        there = [name for name, _category in patches if name in inside]
        ticked = [name for name in there if name in set(selected)]
        bare = [name for name in there if name not in ticked]
        notes = []
        if bare:
            notes.append(str(self.tr(
                'No layer grows on %s: inside the model, not a wall.'))
                % self._withKinds(bare, inside))
        if ticked:
            notes.append(str(self.tr(
                '%s: inside the model, not a wall. A layer grows there only '
                'where it divides the volume; otherwise the run leaves it '
                'bare and says so.')) % self._withKinds(ticked, inside))
        return notes

    @staticmethod
    def _withKinds(names, kinds) -> str:
        return names_text(f'{name} ({kinds[name]})' for name in names)

    def buildReplacedNames(self) -> list:
        """The prepared patch names the project's geometry build took off
        the model (DP-5716), as the session followed it; empty without a
        build."""
        try:
            case_path = self._client.case_path
        except Exception:                        # noqa: BLE001
            return []
        if not case_path:
            return []
        try:
            from foammesh.core.gmsh import geometry_build
            from foammesh.core.gmsh.execution import geometry_build_steps

            if not geometry_build_steps(case_path):
                return []
            return geometry_build.load_replaced(case_path)
        except Exception:                        # noqa: BLE001 - advisory
            return []

    def categoriesRead(self, patches) -> str:
        """The categories the prepared surfaces announce, in first order.

        DP-444. Read through the same rule the offer itself is built from,
        so the note cannot name a category the offer disagreed with.
        """
        seen = []
        for name, category in (patches or ()):
            reading = boundary_category(name, category)
            if reading not in seen:
                seen.append(reading)
        return ', '.join(seen)

    # -- derived-vs-entered thickness -------------------------------------- #

    def _onStackFieldChanged(self, *_args) -> None:
        self.updateStackNote()

    def storedOrTyped(self, field_id: str):
        """The value of *field_id* the run would read: typed, or stored."""
        if field_id in self._pending:
            return self._pending[field_id]
        try:
            return self._client.field_values((field_id,)).get(field_id)
        except Exception:                        # noqa: BLE001 - advisory only
            editor = self._editors.get(field_id)
            return None if editor is None else editor.value()

    def stackValues(self) -> dict:
        """The layer stack as the derivation would read it, live.

        Editor values are preferred over persisted ones so the note answers
        the numbers on screen, not the ones last accepted.
        """
        try:
            stored = self._client.field_values(
                tuple(self._STACK_FIELDS.values()))
        except Exception:                        # noqa: BLE001 - advisory note
            stored = {}
        values = {}
        for key, field_id in self._STACK_FIELDS.items():
            editor = self._editors.get(field_id)
            value = stored.get(field_id)
            if editor is not None and editor.isDerived():
                value = self._pending.get(field_id, value)
            elif editor is not None:
                shown = editor.value()
                if shown is not None or field_id in self._pending:
                    value = shown
            values[key] = value
        return values

    def derivedStack(self):
        """What ``derive_boundary_layers`` makes of the values on screen."""
        from foammesh.core.gmsh.layers import LayerError, derive_boundary_layers

        values = dict(self.stackValues())
        # The note describes the stack the numbers define; whether layers are
        # switched on is a separate question and is answered separately.
        values['enabled'] = True
        if self.firstLayerUnknown(values):
            return None, values
        try:
            return derive_boundary_layers(
                values, first_default=self._automaticFirst), values
        except (LayerError, TypeError, ValueError):
            return None, values

    def derivedStacks(self, rows):
        """DP-7923. The stacks of single patches as the run derives them.

        ``None`` while the stack they take their missing numbers from hangs
        on a first layer nobody can state yet.
        """
        from foammesh.core.gmsh.layers import derive_boundary_layers

        values = dict(self.stackValues())
        if self.firstLayerUnknown(values):
            return None
        more = {'elementsPerLayer': 'gmsh.boundary_layers.elements_per_layer',
                'quads': 'gmsh.boundary_layers.quads'}
        for key, field_id in more.items():
            editor = self._editors.get(field_id)
            value = (editor.value() if editor is not None
                     else self.storedOrTyped(field_id))
            if value is not None:
                values[key] = value
        return derive_boundary_layers(
            {**values, 'enabled': True, 'stacks': rows},
            first_default=self._automaticFirst).stacks

    #: DP-7923. What First height comes to on Auto, in metres, as the run
    #: works it out; ``None`` until there is a geometry to take it from.
    _automaticFirst: float | None = None

    def firstLayerUnknown(self, values) -> bool:
        """Whether the stack hangs on a first layer nobody can state yet."""
        mode = str(values.get('mode') or '').split('.')[-1].lower()
        return (mode != 'total_and_count' and not self._automaticFirst
                and values.get('firstHeight') in (None, ''))

    def effective_values(self) -> dict:
        found = super().effective_values()
        self._automaticFirst = self.automaticFirst()
        if self._automaticFirst:
            found['gmsh.boundary_layers.first_height'] = length_words(
                self._automaticFirst)
        return found

    def automaticFirst(self):
        """DP-7923. The first layer the run would take for *Auto*.

        The page stated 0.6 mm and the run made 1.04 mm: the page derived
        its stack without the size the run derives it from.
        """
        from types import SimpleNamespace

        from foammesh.core.facade.domain_operations import _prepared_bbox
        from foammesh.core.geometry.bbox import BBox
        from foammesh.core.gmsh import layer_room
        from foammesh.core.gmsh.execution import bbox_with_build
        from foammesh.core.gmsh.plan_derivation import automatic_first_layer

        size = 'gmsh.global_sizing.target_size'
        try:
            prepared = self.preparedRevision()
            box = _prepared_bbox(SimpleNamespace(
                manifest=prepared.get('manifest'), root=(
                    prepared.get('reference') or {}).get('root')))
            if box is None and (extent := model_bounds()) is not None:
                box = BBox.from_bounds(extent)
            case_path = getattr(self._client, 'case_path', None)
            box = bbox_with_build(case_path, box)       # as the run has it
            domain = 'gmsh.describe_geometry.enabled'
            values = self._client.field_values(
                ('mesh.size_preset', size, domain))
            return automatic_first_layer(
                values.get('mesh.size_preset'), box, values.get(size),
                inside=(not values.get(domain)
                        and self.dimensionOnFile() not in PLANAR_MODES),
                sides=lambda: layer_room.sides(case_path, {
                    'patchMode': self.patchMode(),
                    'patches': self.selectedPatches()}))
        except Exception:                        # noqa: BLE001 - advisory only
            return None

    # `preparedTopology` lives on :class:`GmshTaskPage`: DP-115 gave the same
    # reading to the Compute Mesh page, which shuts the run button this page
    # only warns about.

    def layersEnabled(self) -> bool:
        """Whether layers are switched on, reading the screen before the file.

        The geometry cannot carry layers either way, but a page whose layer
        switch is off has nothing to warn about, and a warning shown then is
        one the user learns to scroll past.
        """
        field_id = 'gmsh.boundary_layers.enabled'
        editor = self._editors.get(field_id)
        if editor is not None:
            return bool(editor.value())
        try:
            return bool(self._client.field_values((field_id,)).get(field_id))
        except Exception:                        # noqa: BLE001 - advisory only
            return False

    def wallsBesideAHoledVolume(self, patches) -> list:
        """DP-6678. The default where every eligible wall names the walls
        of several volumes and one of them holds another: a set the run
        accepts, or ``[]`` where that is not what is refused."""
        offered = {name for name, _category in patches}
        try:
            walls = default_layer_walls_beside_a_holed_volume(
                self.preparedRevision())
        except Exception:                        # noqa: BLE001 - advisory only
            return []
        return [name for name in walls if name in offered]

    def proposedSelection(self, patches, regions) -> list:
        """The patches the page pre-ticks when nothing is stored yet.

        DP-88. On a single volume this is every wall, which is what R118
        shipped. On an assembly it is the walls of *one* volume: the runner
        carves a single core out and refuses a selection that spans two, so
        ticking every wall of a two-volume geometry proposed the one
        selection that cannot mesh. MEASURED on `gmsh annulus_shell` in the
        strict-GUI sweep: the page proposed all seven walls, saved them for
        the user, and the run refused them 71 s later. The volume proposed is
        the one with the most wall patches, then the first by name, so the
        same geometry always proposes the same thing.
        """
        # Plan 32 W4. The role rule is asked for, not re-implemented: the
        # snappy page asks the same function the same question, so the two
        # engines cannot disagree about which boundary is a wall.
        # Plan 33 LAYER-03. The rule the run applies, not a second copy of
        # it: `eligible_wall_names` is what `runner_v1` calls for
        # `All eligible walls`, so the page cannot propose a surface the run
        # would not have grown on.
        walls = list(eligible_wall_names(patches))
        if len(regions) < 2 or not walls:
            return walls
        # DP-123. The same defect, on the geometry the volume rule cannot
        # see: a wrapped STL holding a box inside a box is prepared as one
        # patch whose faces bound the domain outside it and the domain
        # inside it. MEASURED on `two_solid_block` -- two regions, one wall
        # each, so the tie went to `two_solid_block` by name, it was
        # proposed, stored, and refused by the runner 69 s later. A patch
        # that cannot be placed on one volume cannot be the proposal.
        spanning = self.spanningSelection(walls)
        if spanning:
            walls = [name for name in walls if name not in set(spanning)]
            if not walls:
                return []
        ranked = []
        for label, members in regions:
            owned = [name for name in walls if name in set(members)]
            if owned:
                ranked.append((-len(owned), label, owned))
        if not ranked:
            return walls
        ranked.sort(key=lambda item: (item[0], item[1]))
        return self.selectionThatMeshes(ranked[0][2])

    def selectionThatMeshes(self, walls) -> list:
        """Thin the proposal down to a set the mesher will accept.

        DP-92. One volume is necessary and was not sufficient. Two more
        things decide whether a layer selection meshes, and until the CAD
        import measured them the page could not ask either:

        * a patch left without a layer has its opening closed with a plane,
          so an uncovered patch has to be flat -- [DP-90];
        * bases whose layers grow in opposite directions go into separate
          extrusion calls, and a curve shared by two of them would be
          extruded twice, which Gmsh finds only part-way through the 3D pass
          -- [DP-91].

        Within one volume the faces that can be wound the other way are its
        interfaces, so a pair is in doubt when they share an edge and exactly
        one of them is an interface. Those pairs are broken by dropping the
        flat side, which is the side the rebuild can close, largest first.

        MEASURED on `annulus_shell`: the volume's walls are the interface
        cylinder and the outer cylinder, which do not touch, and the two end
        caps, which touch the interface. Dropping the caps leaves
        `annulus_shell_wall1` and `annulus_shell_wall4` -- 302474 cells and
        0.01256056 m3 against an analytic 0.01256637, in 46 s. Every other
        selection the page could reach was refused.

        Where nothing was measured, or where no flat side can be dropped, the
        proposal is returned as it was: the run then refuses with the message
        [DP-90](#dp-90) or [DP-91](#dp-91) writes, which names the way out.
        """
        facts = self.preparedFaceFacts()
        held = [name for name in walls if name in facts]
        if len(held) < 2:
            return list(walls)
        # A face the file carried twice, one copy per solid. It is the only
        # kind that can be wound the other way from its own volume's walls.
        interfaces = {name for name in held if facts[name]['interface']}
        kept = list(walls)
        for _round in range(len(held)):
            chosen = set(kept)
            touching = [
                (one, other) for one in held if one in chosen
                for other in facts[one]['adjacent']
                if other in chosen and one < other
                and (one in interfaces) != (other in interfaces)]
            if not touching:
                return kept
            counts: dict = {}
            for one, other in touching:
                for name in (one, other):
                    if facts.get(name, {}).get('planar'):
                        counts[name] = counts.get(name, 0) + 1
            if not counts:
                break
            drop = sorted(counts, key=lambda name: (-counts[name], name))[0]
            kept = [name for name in kept if name != drop]
        return list(walls)

    def assemblyNoteText(self, volumes, regions) -> str:
        """What an assembly means for the selection that is on screen now."""
        head = str(self.tr(
            'This geometry holds %d volumes. Boundary layers are supported on '
            'an assembly: the layer is carved out of each volume a ticked '
            'patch bounds, and the others are meshed exactly as they were '
            'imported.')) % volumes
        # DP-8310. What two volumes share, as the run decides it.
        shared = str(self.tr(
            'A flat patch that two of them share grows no layer. A curved one '
            'grows its layer into one volume, and the other volume is meshed '
            'without layers. So does a shared patch that is the only wall of '
            'a volume with an inlet or an outlet: its layer grows into that '
            'volume.'))
        every = self.patchMode() == MODE_ALL_WALLS
        selected = self.selectedPatches()
        if every and selected:
            solid = self.solidRegions()
            known = self.regionsByPatch(regions)
            selected = tuple(name for name in selected if not known.get(name)
                             or known[name] - solid) or selected
        if not selected:
            # Plan 50 IP28 (DP-6437). Ticks that are the answer and name
            # nothing were refused above (Plan 37 F3d); here no tick means
            # every eligible wall, grown volume by volume.
            return head + ' ' + str(self.tr(
                'No patch is named, so the layer grows on every eligible wall '
                'of the %d volumes.')) % volumes + ' ' + shared
        owners = self.regionsByPatch(regions)
        state, common = self.gradeSelection(selected, owners)
        if state == 'ungraded':
            return head + ' ' + str(self.tr(
                'This prepared revision does not record which patch bounds '
                'which volume, so the selection is graded by the run.'))
        if state == 'single':
            rest = [label for label, _members in regions
                    if label != common[0]]
            beside = self.volumesBeforeInALayer(common[0], rest, every)
            if beside:
                return head + ' ' + str(self.tr(
                    'The ticked patches all bound %s, so the layer grows into '
                    'that volume. Where one of them also bounds %s, it grows '
                    'into that one instead, and %s is meshed without '
                    'layers.')) % (
                        common[0], str(self.tr(' or ')).join(beside),
                        common[0])
            text = head + ' ' + str(self.tr(
                'The ticked patches all bound %s, so the layer grows into '
                'that volume.')) % common[0]
            if rest:
                text += ' ' + (str(self.tr('%s is meshed without layers.'))
                               if len(rest) == 1 else str(self.tr(
                                   '%s are meshed without layers.'))
                               ) % ', '.join(rest)
            return text
        if state == 'shared':
            from foammesh.core.gmsh.execution import side_of_shared_patches

            side = side_of_shared_patches(
                self.preparedGroupManifest(), common, self.typedSolids())
            if side:
                return head + ' ' + str(self.tr(
                    'Every ticked patch is shared by %d volumes (%s). The '
                    'layer grows into %s.')) % (
                        len(common), ', '.join(common), side)
            return head + ' ' + str(self.tr(
                'Every ticked patch is shared by %d volumes (%s), so nothing '
                'says which side the layer belongs on, and the run will be '
                'refused. Tick a patch that bounds only one of them as '
                'well, or set which of them is a solid on the Structure '
                'page.')) % (len(common), ', '.join(common))
        spread = names_text((
            '%s bounds %s' % (name, ', '.join(sorted(owners.get(name, ())))
                              or str(self.tr('no recorded volume')))
            for name in selected), '; ')
        gone = self.volumesGivingWay(selected)
        if gone:
            # DP-8318. By name, as the run names them.
            return ' '.join([head, str(self.tr(
                'The ticked patches span more than one volume (%s).'))
                % spread, *(str(self.tr(
                    '%s is curved and grows its layer into %s, so %s is '
                    'meshed without layers.')) % (face, side, volume)
                    for volume, (side, face) in gone.items())])
        # Plan 50 IP28 (DP-6437). Grown volume by volume; a flat patch two
        # layered volumes share grows none. DP-6685: a curved one grows into
        # one of them and the other volume is meshed without a layer. Both
        # are named in the run's warnings.
        return head + ' ' + str(self.tr(
            'The ticked patches span more than one volume (%s), so the layer '
            'grows into each of them.')) % spread + ' ' + shared

    def volumesGivingWay(self, selected) -> dict:
        """``{volume: (the volume a curved wall grows into, that wall)}``."""
        from foammesh.core.gmsh.execution import volumes_giving_way

        return volumes_giving_way(
            self.preparedGroupManifest(), selected, self.typedSolids(),
            self.patchMode() == MODE_ALL_WALLS)

    def layersEndingOnACurve(self, selected) -> list:
        """The ticked walls whose layer cannot be closed, and on what."""
        from foammesh.core.gmsh.execution import (
            layers_ending_on_a_curve, side_of_shared_patches)

        if self.builtPatches():
            return []
        manifest = self.preparedGroupManifest()
        regions = self.preparedRegions()
        owners = self.regionsByPatch(regions)
        every = self.patchMode() == MODE_ALL_WALLS
        labels = {label for label, _members in regions}
        state, common = self.gradeSelection(selected, owners)
        if state == 'shared':
            grown = {side_of_shared_patches(manifest, common,
                                            self.typedSolids())}
        elif state == 'single':
            grown = {label for label in self.volumesBeforeInALayer(
                common[0], labels - set(common), every)
                if any(label in owners.get(name, ()) for name in selected)
                } or set(common)
        else:
            grown = {label for name in selected
                     if len(owners.get(name, ())) == 1
                     for label in owners[name]}
            grown -= set(self.volumesGivingWay(selected))
        if every:
            grown -= self.solidRegions()
        return layers_ending_on_a_curve(manifest, selected, grown)

    def volumesBeforeInALayer(self, volume, others, every) -> list:
        """The *others* that the layer of a patch *volume* shares with them
        grows into, as the run decides it (DP-8310)."""
        from foammesh.core.gmsh.execution import flow_labels

        solid = self.solidRegions()
        flow = flow_labels(self.preparedGroupManifest()) if every else set()
        if volume in solid:
            return [label for label in others if label not in solid]
        return [label for label in others
                if volume not in flow and label in flow - solid]

    def updateAssemblyNote(self) -> None:
        """Say what this geometry's volumes mean for the layer selection.

        DP-85 made layers work on an assembly whose bases all bound one
        volume. This note went on saying they were not supported on an
        assembly at all and that the run would be refused, and offered only
        the two things that do not work -- mesh without layers, or split the
        job. DP-88 grades the live selection instead, by the same rule the
        runner applies. MEASURED: `gmsh annulus_shell` reached the real
        refusal 71 s into the run, on a selection this page had proposed. A
        revision prepared before the count was recorded says `unknown`, and
        an unknown count with no regions on it says nothing here.
        """
        if not hasattr(self, '_assemblyNote'):
            return
        # DP-115. The run's own pre-flight, asked at page-open. Everything it
        # reads -- layers on, no patch named, a prepared revision that counted
        # more than one volume -- is known before the user authors anything,
        # and it is a refusal rather than an observation: it is said in the
        # refusal's own words and it shuts the button instead of sitting
        # beside it.
        selected = self.selectedPatches()
        refusal = self.assemblyLayerRefusal(enabled=self.layersEnabled(),
                                            patches=selected,
                                            patch_mode=self.patchMode())
        self.setAssemblyRefusal(refusal)
        if refusal and refusal == nothing_chosen_layer_refusal():
            # Plan 37 F3d. The patch note already says nothing is ticked and
            # the run will be refused; the buttons now hold to it, and the
            # same sentence is not said twice.
            self._assemblyNote.setVisible(False)
            return
        regions = self.preparedRegions()
        # Plan 50 IP28 (DP-6437). A selection over several volumes, a patch
        # covering shells of two of them included, is grown volume by volume
        # now, so it is no longer a refusal the note has to explain.
        if refusal and (not (regions and selected)
                        or refusal == holed_selection_refusal(
                            self.preparedRevision(), selected,
                            self.patchMode())):
            # DP-6678. Layers in several volumes, one of which holds
            # another, is a refusal that names its volume: it is said here
            # in the run's own words rather than as "grows into each".
            #
            # DP-123. With a graded selection on screen the note below says
            # which patch bounds which volume and what to untick, which is
            # more than the refusal's own sentence can. Without one -- an
            # empty selection, or a revision that records no membership --
            # the refusal is all there is to say, so it is what is said.
            #
            # A patch that covers shells of two volumes is the third case.
            # The note below would grade it as bounding one volume and say
            # so, because that grading holds one set of volumes per patch
            # name; the refusal is right and the prose would not be, so the
            # refusal is said and the patch is named.
            self._assemblyNote.setText(display_unit.in_text(refusal))
            self._assemblyNote.setVisible(True)
            return
        topology = self.preparedTopology()
        try:
            volumes = int(topology.get('volumes') or 0)
        except (TypeError, ValueError):
            volumes = 0
        if str(topology.get('volumes_source') or 'unknown') == 'unknown':
            volumes = 0
        volumes = max(volumes, len(regions))
        if volumes < 2 or not self.layersEnabled():
            self._assemblyNote.setVisible(False)
            return
        self._assemblyNote.setText(self.assemblyNoteText(volumes, regions))
        self._assemblyNote.setVisible(True)

    def spanningNoteText(self, refusal: str, spanning) -> str:
        """The refusal, plus which ticked patch cannot be placed on a volume.

        DP-123. MEASURED on `two_solid_block`: one STL holding a box inside a
        box is prepared as one patch, and its faces bound the farfield on the
        outside and its own interior on the inside. The refusal alone says to
        name the patches of one volume; it does not say that this patch is
        not one of them, and the list it was ticked from offers no other way
        to find out.
        """
        names = names_text(spanning)
        return refusal + ' ' + self.tr(
            '%s covers the boundary of more than one volume on this prepared '
            'geometry, so ticking it alone still spans them. Untick it.'
        ) % names

    def setAssemblyRefusal(self, refusal: str) -> None:
        """Shut this page's run button, in the words the run would use.

        DP-115. The button stays where it is and says why it will not go,
        which is the rule the rest of the workflow follows: a live control
        that cannot do anything reads its silence as a failure.
        """
        self.setRunStageAvailable(not refusal, refusal)
        # DP-123. And the branch's "Run to end", which is the button the run
        # is actually started from.
        self.runAllRefusalChanged.emit(refusal)
        status = 'error' if refusal else ''
        if self._assemblyNote.property('foammeshStatus') != status:
            self._assemblyNote.setProperty('foammeshStatus', status)
            style = self._assemblyNote.style()
            style.unpolish(self._assemblyNote)
            style.polish(self._assemblyNote)

    def stackSummary(self) -> str:
        """The current stack in one line, for the closed fold's header."""
        stack, values = self.derivedStack()
        if stack is None:
            return ''
        return self.tr('first %s, ratio %.4g, %d layers') % (
            display_unit.typed_length(stack.first_height), stack.ratio,
            stack.layer_count)

    def updateStackFoldHeader(self) -> None:
        fold = getattr(self, '_foldStack', None)
        if fold is None:
            return
        title = str(fold.property('foammeshFoldTitle') or '')
        said = self.stackSummary()
        fold.setWrappedText(f'{title}: {said}' if said else title)
        fold.setToolTip(f'{title}: {said}' if said else title)

    def refresh_derived(self) -> None:
        """The case changed under the page: the stack is worked out again."""
        super().refresh_derived()
        if hasattr(self, '_stackNote'):
            self._apply_effective_values()
            self.updateStackNote()
            self.followSection()

    #: What :meth:`meshesASection` said when the note was last written.
    _sectionSaid = False

    def followSection(self) -> None:
        """DP-8942. The note is written again when Mesh dimension, or a solid
        that was built or removed, changed what it has to say."""
        if self.meshesASection() != self._sectionSaid:
            self.updatePatchNote(self.preparedPatches(),
                                 self.selectedPatches(), [])
            self.followLayerSwitch()

    def updateStackNote(self) -> None:
        self._updateStackNote()
        self.updateStackFoldHeader()
        if hasattr(self, 'stacks_panel'):
            self.stacks_panel.followPage()

    def _updateStackNote(self) -> None:
        """Name the derived member of the stack and print its value.

        R61/R117/R154. In `First and ratio` mode the total is fully determined
        by the other three inputs -- first 0.0003, ratio 1.125, 4 layers stack
        to 0.001444 m -- and the field went on reading 0.002. The value is now
        shown where it was entered and the field is disabled, so the page
        carries one specification of the stack rather than two.
        """
        mode = str(self.stackValues().get('mode') or '').split('.')[-1].lower()
        derived_id = self._DERIVED_FIELD.get(mode)
        for field_id in self._STACK_FIELDS.values():
            editor = self._editors.get(field_id)
            if editor is None:
                continue
            if editor.isDerived() and field_id != derived_id:
                # DP-7923. A box that is read again shows what is stored or
                # typed, which the run reads, not what was worked out.
                editor.set_value(self.storedOrTyped(field_id))
                editor.editor.setToolTip(editor.label.toolTip())
            # A setting the run will not read stays off (UXD4 made the mode
            # one of them when layers are off), DP-7924: whoever asks.
            editor.setDerived(field_id == derived_id)
        stack, values = self.derivedStack()
        editor = self._editors.get(derived_id) if derived_id else None
        if stack is None or editor is None:
            unknown = editor is not None and self.firstLayerUnknown(values)
            if unknown:
                self._stackNote.setText(self.tr(
                    'The first layer follows the mesh size. The stack is '
                    'stated here once there is a geometry.'))
            self._stackNote.setVisible(unknown)
            return
        derived_value = (stack.total_thickness
                         if mode == 'first_and_ratio' else stack.first_height)
        editor.set_value(derived_value)
        editor.editor.setToolTip(self.tr(
            'Derived from the other layer settings in this mode; the mesher '
            'does not read a value entered here'))
        name = editor.descriptor.title or derived_id.rsplit('.', 1)[-1]
        if mode == 'first_and_ratio':
            self._stackNote.setText(self.tr(
                '%s is derived in this mode: %d layers from %s growing at '
                '%.6g stack to %s. The mesher uses that, not a value '
                'typed here.') % (name, stack.layer_count,
                                  display_unit.typed_length(stack.first_height),
                                  stack.ratio,
                                  display_unit.format_length(stack.total_thickness)))
        else:
            self._stackNote.setText(self.tr(
                '%s is derived in this mode: %d layers growing at %.6g to a '
                'total of %s start at %s. The mesher uses that, not a '
                'value typed here.') % (name, stack.layer_count, stack.ratio,
                                        display_unit.typed_length(stack.total_thickness),
                                        display_unit.format_length(stack.first_height)))
        self._stackNote.setVisible(True)
