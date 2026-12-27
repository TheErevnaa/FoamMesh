#!/usr/bin/env python
# -*- coding: utf-8 -*-

import qasync
import copy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QDialog, QLabel

from foammesh.support.simple_db.simple_schema import ValidationError
from foammesh.core.facade.errors import FacadeError, ValidationFailedError
from foammesh.view import inline_error
from foammesh.view.combo_items import set_item_enabled
from foammesh.view.widgets.commit_guard import (CONFLICT_ERRORS, busy_refusal,
                                                commit_guard, conflict_message)
from widgets.async_message_box import AsyncMessageBox

from foammesh.app import app
from foammesh.core import display_unit
from foammesh.core.geometry.measure import surface_measurements
from foammesh.db import surface_authoring as authoring
from foammesh.db import surface_intent as intent
from foammesh.rendering.vtk_loader import polyDataToActor
from foammesh.view.theming.vtk_theme import rgb
from .move_rows import CancelStopsTheWork, move_rows
from .surface_dialog_ui import Ui_SurfaceDialog
from .transform_widget import TransformWidget
from foammesh.view.widgets.answer_label import make_room
from foammesh.view.widgets.limited_inputs import tidy_number


#: Plan 49 SR2. The five roles, in plain words (plan section 3).
ROLE_TEXT = (
    (intent.EXTERNAL, 'External boundary'),
    (intent.INTERNAL, 'Internal face'),
    (intent.CONFORMAL, 'Region interface, conformal'),
    (intent.NON_CONFORMAL, 'Region interface, non-conformal'),
    (intent.BAFFLE, 'Blocking baffle'),
    # DP-6678 (R19). Internal faces with a pressure jump: a fan, a porous
    # sheet.
    (intent.JUMP, 'Jump surface'),
)

#: DP-6678 (R19). The two kinds of jump surface.
JUMP_KIND_TEXT = (
    (intent.JUMP_FAN, 'Fan'),
    (intent.JUMP_POROUS, 'Porous'),
)
JUMP_TIP = ('A jump surface is meshed as an internal face. When you export '
            'OpenFOAM, its faces are split into two patches, name_0 and '
            'name_1, joined as a pair. FoamMesh stores the kind only: the '
            'pressure rise or the loss is set in the solver set-up.')

#: DP-6087. How an interface finds its other side.
AUTOMATIC, MANUAL = 'automatic', 'manual'
PAIRING_TEXT = (
    (AUTOMATIC, 'Automatic: find the walls this surface touches'),
    (MANUAL, 'Manual: choose the surfaces'),
)

PURPOSE_TEXT = {
    'wall': 'Wall', 'inlet': 'Inlet', 'outlet': 'Outlet',
    'far_field': 'Far field', 'symmetry': 'Symmetry', 'wedge': 'Wedge',
    'unclassified': 'Unclassified', 'interface': 'Interface',
}


#: DP-6625. Significant digits of the measurements line.
MEASURE_DIGITS = 4


def measurement_text(measurements: dict | None) -> str:
    """The facets, area and box of a surface, rounded for reading.

    DP-6625 (dialog review 2026-12-04). The line printed ``X: 2.221e-17 to
    0.3 m`` for a face at 0. Each number now has about four significant
    digits, and a coordinate below 1e-12 of the surface's own size is shown
    as 0 (``tidy_number`` with that scale). Same words and units as
    ``measure.format_measurements`` (DP-6115: the project display unit).
    """
    if not measurements:
        return ''
    unit = display_unit.current()
    per = display_unit.metres_per_unit()
    bounds = [value / per for value in measurements['bounds']]
    spans = [bounds[2 * i + 1] - bounds[2 * i] for i in range(3)]
    size = sum(span * span for span in spans) ** 0.5 or max(
        (abs(value) for value in bounds), default=0.0) or 1.0

    def number(value):
        return tidy_number(value, digits=MEASURE_DIGITS, scale=size)

    box = ', '.join(
        '{0}: {1} to {2} {3}'.format(axis, number(bounds[2 * i]),
                                     number(bounds[2 * i + 1]), unit)
        for i, axis in enumerate(('X', 'Y', 'Z')))
    return '{0} facets, area {1} {2}², {3}'.format(
        measurements['facets'],
        tidy_number(measurements['area'] / per ** 2, digits=MEASURE_DIGITS),
        unit, box)


#: DP-6625. How Purpose and Mesh type differ, on both rows.
PURPOSE_TIP = ('What the surface is for: wall, inlet, outlet, far field and so '
               'on. Choosing a purpose also sets the mesh type to match it.')
PATCH_TYPE_TIP = ('The patch type written into the mesh (wall, patch, symmetry, '
                  '...). It follows the purpose; choose another one here only '
                  'when the solver needs a different type.')


def _patchTypeText(patchType) -> str:
    """The OpenFOAM type name; ``empty``/``wedge`` say they are not checked."""
    if patchType in authoring.UNCHECKED_PATCH_TYPES:
        return f'{patchType} (not checked)'
    return patchType


class SurfaceDialog(CancelStopsTheWork, QDialog):
    def __init__(self, parent, renderingView):
        super().__init__(parent)
        self._ui = Ui_SurfaceDialog()
        self._ui.setupUi(self)

        self._renderingView = renderingView

        self._transformWidget = TransformWidget(self)

        self._gIds = None
        self._affected = []
        self._dbElement = None

        self._sources = None
        self._actors = []

        self._editable = True
        self._transformed = False
        #: OK moved the surfaces: every row and drawn surface is read again.
        self.geometryMoved = False

        # Plan 49 SR2. One role, a purpose and a mesh type for an external
        # boundary, a partner and the region on each side for an interface.
        # These edit the SR1 model only; the legacy type radios and the two
        # interface switches are gone (``surface_authoring`` derives the
        # legacy fields the unmoved readers still need).
        for role, text in ROLE_TEXT:
            self._ui.role.addItem(self.tr(text), role)
        for patchType in intent.FREE_PATCH_TYPES:
            self._ui.patchType.addItem(_patchTypeText(patchType), patchType)
            if patchType in authoring.UNCHECKED_PATCH_TYPES:
                index = self._ui.patchType.count() - 1
                self._ui.patchType.setItemData(
                    index, self.tr('Needs a one-cell-thick extruded (empty) or '
                                   'revolved (wedge) mesh; nothing checks that '
                                   'until the mesh is published.'),
                    Qt.ItemDataRole.ToolTipRole)
        self._ui.intentIssue.hide()
        for widget, tip in ((self._ui.purpose, PURPOSE_TIP),
                            (self._ui.purposeLabel, PURPOSE_TIP),
                            (self._ui.patchType, PATCH_TYPE_TIP),
                            (self._ui.patchTypeLabel, PATCH_TYPE_TIP)):
            widget.setToolTip(self.tr(tip))
        self._mountPairing()
        self._mountJump()
        self._mountInterfaceFormNote()
        #: The document the dialog opened on, for the live preview.
        self._document = None
        self._refusal = None
        #: Controls the person changed; an untouched one keeps its value.
        self._touched = set()
        self._loading = False
        self._purpose = None

        self._ui.dialogContent.layout().addWidget(self._transformWidget)

        # R45. The dialog offered a name and a type and no way to tell which
        # surface it was editing: after a split the five parts arrive as
        # `tee_1`..`tee_5`, and the bounds that identify them could only be
        # read out of rev2.stl from outside the application. Sits outside
        # dialogContent so it stays readable when the page is locked and the
        # editable content is greyed out.
        self._measurements = QLabel(self)
        self._measurements.setObjectName('measurements')
        self._measurements.setWordWrap(True)
        self._measurements.hide()
        self.layout().insertWidget(1, self._measurements)

        self._connectSignalsSlots()
        if app.themeManager is not None:
            app.themeManager.themeChanged.connect(self._applyTheme)

    def _applyTheme(self, _name):
        if app.themeManager is None or app.themeManager.tokens is None:
            return
        colour = rgb(app.themeManager.tokens.value('accent.default'))
        for actor in self._actors:
            actor.GetProperty().SetEdgeColor(*colour)
        self._renderingView.refresh()

    def gIds(self):
        return self._gIds

    def editedIds(self):
        """DP-8793. The surfaces OK wrote: the ones the dialog was opened
        on and the other side of an interface made or let go."""
        return list(dict.fromkeys([*self._keys(), *self._affected]))

    def setData(self, gIds, sources):
        self._gIds = gIds
        self._sources = sources
        self._load()

    def disableEdit(self):
        self._ui.dialogContent.setEnabled(False)
        self._ui.ok.hide()
        self._ui.cancel.setText(self.tr('Close'))
        self._editable = False

    def showLockedNote(self, text, unlock=None):
        """DP-6733. Say why the editor is read-only, and offer the unlock."""
        from .locked_note import show_locked_note
        return show_locked_note(self, self._ui.verticalLayout_10, text, unlock)

    def done(self, result):
        for actor in self._actors:
            self._renderingView.removeActor(actor)

        self._renderingView.refresh()

        super().done(result)

    @qasync.asyncSlot()
    async def _accept(self):
        busy = busy_refusal()
        if busy:
            inline_error.show(self, busy)
            return
        # One click, one commit: the write queue may hold this for
        # seconds on a cold machine, and a second OK in that window
        # submitted the same element twice.
        with commit_guard(self._ui.ok):
            if self._automatic():
                await self._acceptAutomatic()
                return
            # DP-7606. A step typed and not applied is a change too.
            if not self._transformWidget.applyTyped():
                return
            if self._takesBack():
                await self._acceptTakingBack()
                return
            try:
                # Plan 49 SR2. An edit the model cannot hold is refused
                # before anything is written, the rename included.
                try:
                    authoring.plan_edit(app.facadeClient.checkout().data(),
                                        self._gIds, self._edit())
                except authoring.EditRefused as error:
                    inline_error.show(self, str(error))
                    return
                # DP-7864. Name, move and edit are one press of OK.
                async with self.workOfOk() as mark:
                    if len(self._gIds) == 1:
                        # The name lives in two stores - the tree row and the
                        # artifact's patch manifest - and geometry.rename is the
                        # only thing that moves both. Running it before the
                        # working copy is taken keeps a refused name free: nothing
                        # else has been written yet.
                        try:
                            await app.facadeClient.run('geometry.rename', {
                                'geometry_id': self._gIds[0],
                                'name': self._ui.name.text()})
                        except ValidationFailedError as error:
                            inline_error.show(self, str(error))
                            return

                    if not await self._moveGeometry():
                        return
                    db = app.facadeClient.checkout()

                    # Planned against the copy that is committed, so a rename
                    # that just landed is what the relation labels read.
                    try:
                        plan = authoring.plan_edit(
                            db.data(), self._gIds, self._edit())
                    except authoring.EditRefused as error:
                        inline_error.show(self, str(error))
                        return
                    authoring.write_plan(db, plan)
                    self._affected = list(plan.affected)

                    await app.facadeClient.commit_working_copy(
                        db, action='edit surface', since=mark)
                if self.stopAsked:
                    return

                super().accept()
            except CONFLICT_ERRORS as error:
                # Stay open: the user's entries are still here, and the only
                # thing that changed is what the case looked like underneath.
                await AsyncMessageBox().warning(
                    self, self.tr('Case changed'), self.tr(conflict_message(error)))
            except ValidationError as e:
                inline_error.show(self, e.toMessage())
            except FacadeError as error:
                # DP-6078. A locked step (TaskLockedError) escaped to the event
                # loop's error handler: OK did nothing and nothing said why.
                # MEASURED on the packaged build 2026-10-26 on a meshed snappy
                # case. The dialog stays open, the entries kept, the reason shown.
                inline_error.show(self, self.tr('Not saved: {0}').format(error))

    async def _acceptAutomatic(self):
        """Rename if asked, then pair the touching walls (DP-6087).

        DP-8951. A conformal pair cuts this surface into a new one, and the
        name went with the old: the new one is given the typed name.
        """
        client = app.facadeClient
        data, typed = client.checkout(), self._ui.name.text().strip()
        current = (data.getElement('geometry', self._gIds[0])
                   if len(self._gIds) == 1 else None)
        named = current is not None and current.value('name') != typed
        cuts = self._role() == intent.CONFORMAL
        volumes = {str(key): str(row.value('volume') or '') for key, row
                   in data.getElements('geometry').items()} if cuts else {}
        try:
            if named and cuts:      # refused before anything is cut
                from foammesh.core.facade.domain_operations import (
                    DomainOperations)
                DomainOperations.judge_name(self._keys()[0], typed, data)
                mark = client.history_mark()
            elif named:
                await client.run('geometry.rename', {
                    'geometry_id': self._gIds[0], 'name': typed})
            self._sayAuto(self.tr('Pairing…'))
            result = await client.run('geometry.surface_intent.auto_pair', {
                'surface_role': self._role(),
                'geometry_ids': self._keys()})
        except CONFLICT_ERRORS as error:
            await AsyncMessageBox().warning(
                self, self.tr('Case changed'), self.tr(conflict_message(error)))
            return
        except FacadeError as error:
            inline_error.show(self, self.tr('Not paired: {0}').format(error))
            return
        self.geometryRebuilt = True
        if named and cuts:
            try:
                await self._nameTheCut(result.payload, typed, volumes, mark)
            except FacadeError as error:
                await AsyncMessageBox().warning(
                    self, self.tr('Name not kept'),
                    self.tr('The surfaces are paired, but not named {0}: {1}')
                    .format(typed, error))
        super().accept()

    async def _nameTheCut(self, payload, typed, volumes, mark):
        """Name what this surface was cut into, in one step with the cut.

        A surface that touches several bodies is cut into several: the first
        takes the name, the next ``<name>_1`` and on.
        """
        own = self._keys()[0]
        bodies = {frozenset(volumes.get(key, '') for key in item['surfaces'])
                  for item in payload.get('contacts') or ()
                  if own in item['surfaces']}
        made = [key for item in payload.get('interfaces') or ()
                if frozenset((item['volume'], item['partner_volume']))
                in bodies for key in item['added']]
        client = app.facadeClient
        taken = {str(row.value('name')) for row in
                 client.checkout().getElements('geometry').values()}
        name, number = typed, 0
        for key in made or [own]:
            while name in taken:
                number += 1
                name = f'{typed}_{number}'
            taken.add(name)
            await client.run('geometry.rename',
                             {'geometry_id': key, 'name': name})
        await client.commit_working_copy(
            client.checkout(), action='pair touching walls', since=mark)

    def _takesBack(self):
        """DP-8492. External boundary chosen on Gmsh for an interface cut out
        between two bodies of one file: the cut itself is taken back."""
        if 'role' not in self._touched or self._role() != intent.EXTERNAL:
            return False
        from foammesh.core.facade.interface_takeback import takes_back
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.view.engine_context import (
            WHEN_GMSH, engine_holds, read_engine)
        db = app.facadeClient.checkout()
        path = getattr(getattr(app, 'project', None), 'path', None)
        return (bool(path) and engine_holds(read_engine(db), *WHEN_GMSH)
                and bool(takes_back(
                    db.data(), GeometryArtifactStore(path).entries(),
                    'gmsh', self._keys())))

    async def _acceptTakingBack(self):
        edit = self._edit()
        parameters = {'geometry_ids': self._keys(),
                      'surface_role': intent.EXTERNAL}
        for name, value in (('boundary_category', edit.category),
                            ('mesh_patch_type', edit.patch_type)):
            if value is not authoring.KEEP:
                parameters[name] = value
        try:
            await app.facadeClient.run('geometry.surface_intent.edit',
                                       parameters)
        except CONFLICT_ERRORS as error:
            await AsyncMessageBox().warning(
                self, self.tr('Case changed'), self.tr(conflict_message(error)))
            return
        except FacadeError as error:
            inline_error.show(self, self.tr('Not saved: {0}').format(error))
            return
        # The surface is gone and its bodies are whole: a new tree and scene.
        self.geometryRebuilt = True
        super().accept()

    def _connectSignalsSlots(self):
        # DP-8492. External boundary chosen again is chosen, too.
        self._ui.role.activated.connect(lambda _index: self._touch('role'))
        self._ui.role.currentIndexChanged.connect(self._onRoleChanged)
        self._pairing.currentIndexChanged.connect(self._onPairingChanged)
        self._jumpKind.currentIndexChanged.connect(self._onJumpKindChanged)
        self._jumpForm.currentIndexChanged.connect(self._onJumpFormChanged)
        self._ui.purpose.currentIndexChanged.connect(self._onPurposeChanged)
        self._ui.patchType.currentIndexChanged.connect(self._onIntentEdited)
        self._ui.partner.currentIndexChanged.connect(self._onPartnerChanged)
        self._ui.ownRegion.currentIndexChanged.connect(self._onIntentEdited)
        self._ui.partnerRegion.currentIndexChanged.connect(
            self._onIntentEdited)
        self._transformWidget.transformed.connect(self._onTransformed)
        self._ui.ok.clicked.connect(self._accept)
        self._ui.cancel.clicked.connect(self.close)

    def _load(self):
        surfaces = app.facadeClient.checkout().getElements(
            'geometry', lambda i, e: i in self._gIds)

        first = surfaces[self._gIds[0]]
        if len(surfaces) > 1:
            self._ui.nameSetting.hide()
            self._transformWidget.hide()
        else:
            self._ui.name.setText(first.value('name'))
            # R45/R146. The preview is what tells the user which anonymous
            # split part they are naming, so it is drawn whenever a source
            # mesh was handed over -- not only for a top-level surface, which
            # is the one case that also gets the transform widget.
            if self._sources:
                self._displayPreview()
                self._showMeasurements()
            if first.value('volume') is None and self._editable:
                self._transformWidget.setMeshes(self._sources)
            else:
                self._transformWidget.hide()

        self._loadIntent()

    async def _moveGeometry(self):
        """Move the surfaces everywhere they are stored (DP-7006, DP-6998).

        What is drawn, the triangles snappyHexMesh reads and the CAD solid
        Gmsh reads, and of a file with several surfaces only the edited ones.
        ``False`` when they are joined to others and the user does not want
        the whole model moved; nothing has been written then.
        """
        operations = self._transformWidget.operations()
        if not self._transformed or not operations:
            return True
        if not await move_rows(self, self._keys(), operations):
            return False
        self.geometryMoved = True
        self._transformed = False
        # A second OK, after a refused commit, must not move it again.
        self._transformWidget.setMeshes(self._sources)
        return True

    def _showMeasurements(self):
        """Say how big the surface being edited is and where it sits.

        Silently stays hidden when the source is not measurable: a readout is
        a courtesy and must never stop the dialog from opening.
        """
        polyData = next(iter(self._sources.values()), None)
        text = measurement_text(surface_measurements(polyData))
        if not text:
            self._measurements.hide()
            return

        self._measurements.setText(text)
        self._measurements.show()

    def _onTransformed(self):
        self._transformed = True
        self._sources = self._transformWidget.meshes()
        self._showMeasurements()  # DP-9425: the extents follow each step
        self._displayPreview()

    # -- Plan 49 SR2: role, purpose, mesh type and partner ---------------- #

    def _keys(self):
        return [str(gId) for gId in self._gIds]

    # -- DP-6087: Automatic or Manual pairing ----------------------------- #

    def _mountPairing(self):
        """Put the Automatic/Manual choice right under the role.

        DP-6087 (user design, 2026-10-29). Split interfaces was a Geometry
        tab button a person had to know to press first, and choosing the
        other side by hand offered only the bodies already seeded. The choice
        now sits where the interface type is chosen: Automatic measures which
        walls of other bodies touch this one and pairs them (conformal: cut
        into one shared surface; non-conformal: the two walls kept), Manual
        is the partner and regions as before.
        """
        layout = self._ui.typeGroupLayout
        self._pairingLabel = QLabel(self.tr('Pairing'), self._ui.typeGroup)
        self._pairing = QComboBox(self._ui.typeGroup)
        self._pairing.setObjectName('pairing')
        for mode, text in PAIRING_TEXT:
            self._pairing.addItem(self.tr(text), mode)
        layout.insertRow(1, self._pairingLabel, self._pairing)
        self._autoNote = QLabel(self._ui.typeGroup)
        self._autoNote.setObjectName('autoPairNote')
        self._autoNote.setWordWrap(True)
        layout.insertRow(2, self._autoNote)
        #: The last preview the facade answered, for OK and the tests.
        self._autoPreview = None
        self._previewToken = 0
        #: DP-6089. True once Automatic has paired: a conformal pairing cuts
        #: the bodies into new surfaces and removes the ones this dialog was
        #: opened on, so the page rebuilds the tree and the scene from the
        #: database instead of re-reading these rows.
        self.geometryRebuilt = False

    def _automatic(self):
        return (self._role() in intent.INTERFACE_ROLES
                and self._pairing.currentData() == AUTOMATIC)

    # -- DP-6678 (R19): the kind and form of a jump surface ---------------- #

    def _mountJump(self):
        """Put Kind and Form under the role, shown for a jump surface.

        Kind is fan or porous. Form is the pair Form field's notion
        (``workflow_controls.pair_form``): conformal, a ``cyclic`` pair of
        patches, or non-conformal; a form the target cannot take is greyed,
        with one sentence under the field saying why.
        """
        layout = self._ui.typeGroupLayout
        row, _role = layout.getWidgetPosition(self._autoNote)
        self._jumpKindLabel = QLabel(self.tr('Kind'), self._ui.typeGroup)
        self._jumpKind = QComboBox(self._ui.typeGroup)
        self._jumpKind.setObjectName('jumpKind')
        for kind, text in JUMP_KIND_TEXT:
            self._jumpKind.addItem(self.tr(text), kind)
        layout.insertRow(row + 1, self._jumpKindLabel, self._jumpKind)
        self._jumpFormLabel = QLabel(self.tr('Form'), self._ui.typeGroup)
        self._jumpForm = QComboBox(self._ui.typeGroup)
        self._jumpForm.setObjectName('jumpForm')
        layout.insertRow(row + 2, self._jumpFormLabel, self._jumpForm)
        self._jumpFormNote = QLabel(self._ui.typeGroup)
        self._jumpFormNote.setObjectName('jumpFormNote')
        self._jumpFormNote.setWordWrap(True)
        layout.insertRow(row + 3, self._jumpFormNote)
        for widget in (self._jumpKind, self._jumpKindLabel,
                       self._jumpForm, self._jumpFormLabel):
            widget.setToolTip(self.tr(JUMP_TIP))

    def _fillJumpForms(self):
        """The forms this case's method and target offer a jump surface."""
        from foammesh.view.workflow_controls.pair_form import form_state
        state = form_state(self._document or {}, intent.JUMP)
        combo = self._jumpForm
        combo.clear()
        for label, value, short, enabled in state['choices']:
            text = self.tr(label)
            if short and not enabled:
                text = '{0} ({1})'.format(text, self.tr(short))
            combo.addItem(text, value)
            if not enabled:
                set_item_enabled(combo, combo.count() - 1, False)
        self._jumpFormNote.setText(self.tr(state['sentence'])
                                   if state['sentence'] else '')

    # -- Plan 54 R3: the interface forms the case's mesher builds ---------- #

    def _mountInterfaceFormNote(self):
        """One sentence under the regions: why a role or a partner is
        greyed (``interfaceFormNote``)."""
        layout = self._ui.typeGroupLayout
        row, _role = layout.getWidgetPosition(self._ui.intentIssue)
        self._interfaceFormNote = QLabel(self._ui.typeGroup)
        self._interfaceFormNote.setObjectName('interfaceFormNote')
        self._interfaceFormNote.setWordWrap(True)
        layout.insertRow(row, self._interfaceFormNote)
        layout.setRowVisible(row, False)

    def _greyed(self, combo, index, label, state):
        """Show entry *index* of *combo* offered or greyed, as the jump
        Form box does: the few words beside the name, the sentence as its
        tip."""
        refused = not state['supported']
        text = label
        if refused and state['short']:
            text = '{0} ({1})'.format(label, self.tr(state['short']))
        combo.setItemText(index, text)
        combo.setItemData(
            index, ' '.join(self.tr(part) for part in (
                state['reason'], state['remedy']) if part) if refused
            else None, Qt.ItemDataRole.ToolTipRole)
        set_item_enabled(combo, index, not refused)

    def _greyWedge(self):
        """DP-9037: a wedge is offered where the run can build one."""
        from foammesh.view.engine_context import (
            WHEN_GMSH, WHEN_SNAPPY, engine_holds, read_engine)

        combo = self._ui.patchType
        index = combo.findData('wedge')
        if index < 0:
            return
        try:
            db = app.facadeClient.checkout()
            engine = read_engine(db)
            gmsh = engine_holds(engine, *WHEN_GMSH)
            mode = ''
            if gmsh:
                value = db.getValue('gmsh/dimensionality/mode')
                mode = str(getattr(value, 'value', value) or '')
                mode = mode.split('.')[-1].lower()
        except Exception:                                    # noqa: BLE001
            return
        if gmsh and mode != 'axisymmetric':
            short, reason, remedy = (
                'axisymmetric only', 'A wedge is a side of a revolved sector '
                'one cell thick.', 'Choose the axisymmetric section '
                '(Dimension) first.')
        elif engine_holds(engine, *WHEN_SNAPPY):
            short, reason, remedy = (
                'not on snappyHexMesh', 'snappyHexMesh makes a three-'
                'dimensional mesh, which has no wedge patch.', '')
        else:
            short = reason = remedy = ''
        self._greyed(combo, index, _patchTypeText('wedge'), {
            'supported': not reason, 'short': short, 'reason': reason,
            'remedy': remedy})

    def _applyInterfaceForms(self):
        """Grey the roles and the partners whose interface form the case's
        mesher and target cannot build, each with its reason.

        Plan 54 R3 (plan section 4.3). The rule is the authoring layer's
        (``surface_authoring.interface_role_states``, ``partner_choices``);
        the edit refuses the same forms with ``interface_form_unsupported``.
        A greyed value the surface already has stays shown.
        """
        document = self._document or {}
        sentences = []
        states = authoring.interface_role_states(document)
        role = self._role()
        for value, text in ROLE_TEXT:
            index = self._ui.role.findData(value)
            if index < 0 or value not in states:
                continue
            self._greyed(self._ui.role, index, self.tr(text), states[value])
            if value == role and not states[value]['supported']:
                sentences.append((states[value]['reason'],
                                  states[value]['remedy']))
        combo = self._ui.partner
        if role in intent.INTERFACE_ROLES and len(self._gIds) == 1 \
                and combo.count() > 1:
            own = (self._ui.ownRegion.currentData() or ''
                   if self._ui.ownRegion.currentIndex() >= 0
                   else authoring.KEEP)
            for row in authoring.partner_choices(
                    document, self._keys()[0], role, own_region=own):
                index = combo.findData(row['value'])
                if index < 0:
                    continue
                label = (self.tr('This surface (both sides)')
                         if row['value'] == authoring.SHARED
                         else row['label'])
                self._greyed(combo, index, label, row)
                if not row['supported'] and not sentences:
                    sentences.append((row['reason'], row['remedy']))
        note = ' '.join(self.tr(part) for part in (sentences[0] if sentences
                                                   else ()) if part)
        self._interfaceFormNote.setText(display_unit.in_text(note))
        interface = (role in intent.INTERFACE_ROLES
                     and not self._automatic()) or (
                         role in intent.INTERFACE_ROLES
                         and not states.get(role, {}).get('supported', True))
        self._setRowVisible(self._interfaceFormNote,
                            bool(note) and interface)

    def interfaceFormState(self):
        """The roles and partners as offered or greyed, for the tests and
        the walk: ``{'roles': {value: enabled}, 'partners': {value:
        enabled}, 'texts': {value: text}, 'note': sentence}``."""
        from foammesh.view.combo_items import item_enabled

        def entries(combo):
            return {combo.itemData(index): index
                    for index in range(combo.count())
                    if combo.itemData(index) not in (None, '')}
        roles, partners = entries(self._ui.role), entries(self._ui.partner)
        return {
            'roles': {value: item_enabled(self._ui.role, index)
                      for value, index in roles.items()},
            'partners': {value: item_enabled(self._ui.partner, index)
                         for value, index in partners.items()},
            'texts': {**{value: self._ui.role.itemText(index)
                         for value, index in roles.items()},
                      **{value: self._ui.partner.itemText(index)
                         for value, index in partners.items()}},
            'note': self._interfaceFormNote.text()}

    def jumpState(self):
        """Kind and Form as they stand, for the tests and the walk."""
        return {'visible': self._role() == intent.JUMP,
                'kind': self._jumpKind.currentData(),
                'form': self._jumpForm.currentData(),
                'note': self._jumpFormNote.text()}

    def _onJumpKindChanged(self, _index):
        if self._loading:
            return
        self._touch('jumpKind')
        self._onIntentEdited()

    def _onJumpFormChanged(self, _index):
        if self._loading:
            return
        self._touch('jumpForm')
        self._onIntentEdited()

    def _setRowVisible(self, widget, visible):
        layout = self._ui.typeGroupLayout
        row, _role = layout.getWidgetPosition(widget)
        if row >= 0:
            layout.setRowVisible(row, visible)

    def _onPairingChanged(self, _index):
        if self._loading:
            return
        self._touch('pairing')
        self._updateRows()
        self._onIntentEdited()

    @qasync.asyncSlot()
    async def _refreshAutoPreview(self):
        """Say which walls Automatic would pair, before anything is written."""
        self._previewToken += 1
        token = self._previewToken
        self._sayAuto(self.tr('Looking for the walls this surface '
                              'touches...'))
        # OK stays off until this measure says what it would pair.
        self._autoPreview = None
        self._autoOk()
        try:
            result = await app.facadeClient.run(
                'geometry.surface_intent.auto_pair', {
                    'surface_role': self._role(),
                    'geometry_ids': self._keys(), 'preview': True})
        except FacadeError as error:
            if token == self._previewToken:
                self._autoPreview = None
                self._sayAuto(display_unit.in_text(error))
                self._autoOk()
            return
        if token != self._previewToken:
            return
        self._autoPreview = dict(result.payload or {})
        self._sayAuto(self._autoText(self._autoPreview))
        self._autoOk()

    def _autoText(self, payload):
        lines = []
        for item in payload.get('contacts') or ():
            first, second = item.get('names') or ('', '')
            if payload.get('surface_role') == intent.CONFORMAL:
                lines.append(self.tr('{0} touches {1}: the shared triangles '
                                     'become one interface surface.')
                             .format(first, second))
            else:
                lines.append(self.tr('{0} touches {1}: the two are paired, '
                                     'each body its own side.')
                             .format(first, second))
        for item in payload.get('skipped') or ():
            lines.append(self.tr('Not paired: {0}. {1}').format(
                item.get('reason'), item.get('remedy')))
        if not lines and len(self._gIds) > 1:
            # DP-8793. Manual is for one surface: Pairing is grey here.
            lines.append(self.tr('No surface of another body touches these. '
                                 'To pair two surfaces by hand, edit one of '
                                 'them alone and choose Manual.'))
        elif not lines:
            lines.append(self.tr('No surface of another body touches this '
                                 'one. Choose Manual to pair it by hand.'))
        return display_unit.in_text('\n'.join(lines))

    def _autoOk(self):
        if self._editable:
            self._ui.ok.setEnabled(
                bool((self._autoPreview or {}).get('contacts')))

    def _loadIntent(self):
        """Fill the controls from the stored model, then show its issues.

        A value the selected surfaces do not share is shown blank and left
        as it is unless the person picks one.
        """
        document = app.facadeClient.checkout().data()
        self._document = copy.deepcopy(document) if document is not None \
            else {}
        rows = [authoring._row(self._document, key) or {}
                for key in self._keys()]

        def shared(field):
            values = {intent._text(row.get(field)) for row in rows}
            return values.pop() if len(values) == 1 else None

        self._loading = True
        try:
            roles = {self._roleOf(row) for row in rows}
            # DP-8249. As the list calls it; External boundary chosen here
            # makes it one.
            self._ui.role.setPlaceholderText(
                self.tr('Not a boundary') if roles == {''} and rows
                and intent._text(rows[0].get('surfaceRole')) else '')
            self._setData(self._ui.role,
                          roles.pop() if len(roles) == 1 else None)
            category = shared('boundaryCategory')
            self._fillPurposes(category)
            self._setData(self._ui.purpose, category)
            self._purpose = category
            self._setData(self._ui.patchType, shared('meshPatchType'))
            # DP-6678 (R19). A jump surface's kind and the form it is
            # exported in; a surface that is not one yet shows the default
            # form once the role is chosen.
            self._fillJumpForms()
            kinds = {intent.jump_kind(row) for row in rows}
            self._setData(self._jumpKind,
                          kinds.pop() if len(kinds) == 1 else None)
            forms = {intent.jump_form(row) for row in rows}
            self._setData(self._jumpForm,
                          forms.pop() if len(forms) == 1 else None)
            self._fillPartners()
            self._fillRegions()
            if len(self._gIds) == 1:
                key = self._keys()[0]
                _relationKey, relation = authoring.interface_relation(
                    self._document, key)
                self._setData(self._pairing,
                              MANUAL if relation is not None else AUTOMATIC)
                if relation is not None:
                    self._setData(self._ui.partner,
                                  authoring.partner_of(relation, key))
                    own, other = authoring.regions_of(relation, key)
                    # DP-6940. A region held in the mesh region's own form
                    # shows as the entry that stands for it.
                    self._setData(self._ui.ownRegion,
                                  authoring.offered_region(
                                      self._document, own) or own)
                    self._setData(self._ui.partnerRegion,
                                  authoring.offered_region(
                                      self._document, other) or other)
                else:
                    self._setData(self._ui.partner, '')
                    self._setData(self._ui.ownRegion,
                                  authoring.zone_region(self._document, key))
            # Nothing the person has touched yet: every control keeps.
            self._touched = set()
        finally:
            self._loading = False
        self._updateRows()
        self._showIssues(authoring.all_issues(self._document, self._keys()))

    @staticmethod
    def _setData(combo, value):
        index = combo.findData(value) if value not in (None, '') else -1
        if index < 0 and value == '':
            index = combo.findData('')
        combo.setCurrentIndex(index)

    def _fillPurposes(self, stored):
        self._ui.purpose.clear()
        purposes = list(authoring.PURPOSES)
        if stored and stored not in purposes:
            purposes.append(stored)  # a legacy value migration stored
        for purpose in purposes:
            self._ui.purpose.addItem(
                self.tr(PURPOSE_TEXT.get(purpose, purpose)), purpose)

    def _fillPartners(self):
        combo = self._ui.partner
        combo.clear()
        combo.addItem('', '')
        combo.addItem(self.tr('This surface (both sides)'), authoring.SHARED)
        if len(self._gIds) != 1:
            return
        mine = self._keys()[0]
        for key, row in intent._sorted_items(
                (self._document or {}).get('geometry')):
            if str(key) == mine or not authoring._is_surface(row):
                continue
            combo.addItem(intent._text(row.get('name')) or str(key), str(key))

    def _fillRegions(self):
        for combo in (self._ui.ownRegion, self._ui.partnerRegion):
            combo.clear()
            combo.addItem('', '')
            for reference, label in authoring.region_choices(self._document):
                text = (self.tr('Surrounding')
                        if reference == intent.SURROUNDING_REGION else label)
                combo.addItem(text, reference)

    def _roleOf(self, row) -> str:
        """The stored role of *row*, none for a drawn shape that is no
        boundary though every new surface is stored as one (DP-8249).

        DP-8914. What somebody stated of a face of a Hex6 is shown, with
        :meth:`_hex6Note`: it holds as soon as that box is the base grid's.
        """
        if self._drawnAsIs(row) and intent._text(
                row.get('intentOrigin')) not in intent.STATED_ORIGINS:
            return ''
        return intent._text(row.get('surfaceRole'))

    def _drawnAsIs(self, row) -> bool:
        return intent.drawn_as_is(row, ((self._document or {}).get(
            'baseGrid') or {}).get('boundingHex6'))

    def _hex6Note(self) -> str:
        """DP-8914. Why External boundary on a face of a Hex6 that is not the
        box of the base grid makes no boundary yet, or ``''``."""
        if self._role() != intent.EXTERNAL or not any(
                self._drawnAsIs(row)
                and intent._text(row.get('shape')) in intent._HEX6_FACES
                for row in (authoring._row(self._document, key) or {}
                            for key in self._keys())):
            return ''
        from foammesh.view.engine_context import (
            WHEN_GMSH, engine_holds, read_engine)
        if engine_holds(read_engine(app.facadeClient.checkout()), *WHEN_GMSH):
            return self.tr(      # that route has no Base grid step
                'Gmsh makes no boundary of the faces of a drawn Hex6. The '
                'role and purpose set here are kept and not used.')
        return self.tr(
            'The faces of a Hex6 are boundaries of the mesh only when it is '
            'chosen in Box around geometry of the Base grid step. The role '
            'and purpose set here are kept until then.')

    def _role(self):
        role = self._ui.role.currentData()
        if role is None and self._document is not None:
            values = {self._roleOf(authoring._row(self._document, key) or {})
                      for key in self._keys()}
            role = values.pop() if len(values) == 1 else None
        return role or None

    def _updateRows(self):
        """Show the controls the role uses, and only those."""
        role = self._role()
        external = role == intent.EXTERNAL
        isInterface = role in intent.INTERFACE_ROLES
        # Several surfaces at once are paired only automatically.
        if isInterface and len(self._gIds) != 1:
            loading, self._loading = self._loading, True
            try:
                self._setData(self._pairing, AUTOMATIC)
            finally:
                self._loading = loading
        self._pairing.setEnabled(len(self._gIds) == 1)
        automatic = self._automatic()
        interface = isInterface and len(self._gIds) == 1 and not automatic
        ui = self._ui
        jump = role == intent.JUMP
        for widget, visible in ((ui.purpose, external),
                                (ui.patchType, external),
                                (self._jumpKind, jump),
                                (self._jumpForm, jump),
                                (self._jumpFormNote,
                                 jump and bool(self._jumpFormNote.text())),
                                (self._pairing, isInterface),
                                (self._autoNote, automatic),
                                (ui.partner, interface),
                                (ui.ownRegion, interface),
                                (ui.partnerRegion, interface)):
            self._setRowVisible(widget, visible)
        # One surface is both sides of a conformal interface, and (DP-6738)
        # of a non-conformal one around a cell zone; the edit says when the
        # regions do not hold a cell zone.
        shared = self._ui.partner.findData(authoring.SHARED)
        if shared >= 0:
            # DP-6453 (DP-1447): no QStandardItem wrapper for the entry.
            set_item_enabled(self._ui.partner, shared,
                             role in (intent.CONFORMAL,
                                      intent.NON_CONFORMAL))
        # Plan 54 R3. The forms the case's mesher cannot build are greyed.
        self._applyInterfaceForms()
        self._greyWedge()

    def _edit(self):
        """The edit the controls ask for; an untouched mixed control keeps."""
        def value(combo, name):
            if name not in self._touched \
                    and combo.currentIndex() < 0:
                return authoring.KEEP
            if name not in self._touched:
                return authoring.KEEP
            data = combo.currentData()
            return None if data in (None, '') else data

        edit = authoring.SurfaceEdit()
        if not self._touched:
            # OK on an untouched dialog renames at most: a surface's
            # inferred purpose is not turned into an authored one unseen.
            return edit
        role = self._ui.role.currentData()
        if role:
            edit.role = role
        if role == intent.EXTERNAL:
            edit.category = value(self._ui.purpose, 'purpose')
            edit.patch_type = value(self._ui.patchType, 'patchType')
        if role in intent.INTERFACE_ROLES and len(self._gIds) == 1:
            edit.partner = value(self._ui.partner, 'partner')
            edit.own_region = value(self._ui.ownRegion, 'ownRegion')
            edit.partner_region = value(self._ui.partnerRegion,
                                        'partnerRegion')
        if role == intent.JUMP:
            # DP-6678 (R19).
            edit.jump_kind = value(self._jumpKind, 'jumpKind')
            edit.form = value(self._jumpForm, 'jumpForm')
        return edit

    def _touch(self, name):
        if not self._loading:
            self._touched = self._touched | {name}

    def _onRoleChanged(self, _index):
        self._touch('role')
        if not self._loading:
            role = self._ui.role.currentData()
            if role == intent.EXTERNAL and self._ui.purpose.currentIndex() < 0 \
                    and len(self._gIds) == 1:
                # The purpose and type this surface would take, shown so the
                # person sees what OK writes.
                row = authoring._row(self._document, self._keys()[0]) or {}
                category = intent._text(row.get('boundaryCategory')) or \
                    intent.category_for_name(
                        intent._text(row.get('name')),
                        intent.default_category(self._document))
                self._loading = True
                try:
                    self._setData(self._ui.purpose, category)
                    self._setData(self._ui.patchType,
                                  intent._text(row.get('meshPatchType'))
                                  or authoring.default_patch_type(category))
                finally:
                    self._loading = False
            if role == intent.JUMP and self._jumpKind.currentIndex() < 0:
                # DP-6678 (R19). A jump surface has a kind: the first one is
                # shown, so the person sees what OK writes.
                self._loading = True
                try:
                    self._setData(self._jumpKind, intent.JUMP_FAN)
                finally:
                    self._loading = False
                self._touched.add('jumpKind')
        self._updateRows()
        self._onIntentEdited()

    def _onPurposeChanged(self, _index):
        if self._loading:
            return
        previous = self._purpose
        self._touch('purpose')
        category = self._ui.purpose.currentData()
        current = self._ui.patchType.currentData()
        # The type follows the purpose unless it was chosen apart from it.
        if current in (None, authoring.default_patch_type(previous)):
            self._loading = True
            try:
                self._setData(self._ui.patchType,
                              authoring.default_patch_type(category))
            finally:
                self._loading = False
            self._touched.add('patchType')
        self._purpose = category
        self._onIntentEdited()

    def _onPartnerChanged(self, _index):
        if self._loading:
            return
        self._touch('partner')
        partner = self._ui.partner.currentData()
        if partner and self._pairing.currentData() != MANUAL:
            # A partner chosen is a pairing made by hand.
            self._loading = True
            try:
                self._setData(self._pairing, MANUAL)
            finally:
                self._loading = False
            self._touch('pairing')
            self._updateRows()
        if partner and 'partnerRegion' not in self._touched:
            region = (intent.SURROUNDING_REGION if partner == authoring.SHARED
                      else authoring.zone_region(self._document, partner))
            self._loading = True
            try:
                self._setData(self._ui.partnerRegion, region)
            finally:
                self._loading = False
            self._touched.add('partnerRegion')
        self._onIntentEdited()

    def _onIntentEdited(self, *_args):
        """Validate as the person edits: refusals block OK, drafts are shown."""
        if self._loading or self._document is None:
            return
        sender = self.sender()
        for name in ('patchType', 'ownRegion', 'partnerRegion'):
            if sender is getattr(self._ui, name):
                self._touch(name)
        if sender is self._ui.ownRegion:
            # Plan 54 R3. The region on this side decides which partners
            # make a form the mesher builds (a cell zone's own interface).
            self._applyInterfaceForms()
        if self._automatic():
            # Nothing is planned by hand: the facade measures the contacts.
            # The role itself may still be one the surface cannot take (a
            # periodic side); that refusal stands in either mode.
            try:
                authoring.preview(self._document, self._keys(),
                                  authoring.SurfaceEdit(role=self._role()))
            except authoring.EditRefused as error:
                refused = error
                if error.code == 'interface_form_unsupported' \
                        and authoring.interface_role_states(
                            self._document)[self._role()]['supported']:
                    # Plan 54 R3. The partner the surface has now makes a
                    # form the mesher cannot build; Automatic finds the
                    # other side itself, so that partner is not kept.
                    refused = None
            else:
                refused = None
            if refused is not None:
                self._refusal = str(refused)
                self._ui.intentIssue.setText(self._refusal)
                self._ui.intentIssue.show()
                self._fitToIssue()
                self._autoNote.clear()
                if self._editable:
                    self._ui.ok.setEnabled(False)
                return
            self._refusal = None
            self._showIssues(())
            self._autoPreview = None
            if self._editable:
                self._ui.ok.setEnabled(False)
            self._refreshAutoPreview()
            return
        try:
            found = authoring.preview(self._document, self._keys(),
                                      self._edit())
        except authoring.EditRefused as error:
            self._refusal = str(error)
            self._ui.intentIssue.setText(self._refusal)
            self._ui.intentIssue.show()
            self._fitToIssue()
            if self._editable:
                self._ui.ok.setEnabled(False)
            return
        self._refusal = None
        if self._editable:
            self._ui.ok.setEnabled(True)
        self._showIssues(found)

    def _showIssues(self, found):
        """One plain line per unresolved surface: which, why, what to do."""
        text = '\n'.join(filter(None, (
            *(issue.text() for issue in found), self._hex6Note())))
        self._ui.intentIssue.setText(display_unit.in_text(text))
        self._ui.intentIssue.setVisible(bool(text))
        self._fitToIssue()

    def _sayAuto(self, text):
        """The line under Automatic. DP-8231: the whole of it, by the way
        :meth:`_fitToIssue` goes; "Not paired: ..." was cut off."""
        self._autoNote.setText(text)
        self._fitTo(self._autoNote)
        make_room(self._autoNote)

    def _fitToIssue(self):
        """Grow the dialog until the whole note under the controls shows.

        DP-6079. The note is a word-wrapped label, and a dialog that was
        already open kept its height when a long refusal arrived: the
        symmetryPlane line was cut off after "and OpenFOAM" (MEASURED on the
        packaged build 2026-10-26).
        """
        self._fitTo(self._ui.intentIssue)

    def _fitTo(self, label):
        # The label sits in a group box whose layout does not pass the wrap
        # height up, so it is asked for outright: the dialog then grows to
        # the label's minimum.
        label.setMinimumHeight(0)
        if label.isVisibleTo(self) and label.width() > 0:
            label.setMinimumHeight(label.heightForWidth(label.width()))

    def _displayPreview(self):
        for actor in self._actors:
            self._renderingView.removeActor(actor)

        self._actors.clear()

        for polyData in self._sources.values():
            actor = polyDataToActor(polyData)
            self._transformWidget.place(actor)
            actor.GetProperty().SetRepresentationToSurface()
            actor.GetProperty().EdgeVisibilityOn()
            actor.GetProperty().SetLineWidth(1.0)
            actor.GetProperty().SetDiffuse(0.6)
            edge = (app.themeManager.tokens.value('accent.default')
                    if app.themeManager is not None and app.themeManager.tokens is not None
                    else '#00a6d6')
            actor.GetProperty().SetEdgeColor(*rgb(edge))
            actor.GetProperty().SetLineWidth(2)
            self._actors.append(actor)
            self._renderingView.addActor(actor)

        self._renderingView.refresh()
