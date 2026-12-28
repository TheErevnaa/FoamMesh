"""Plan 40 UXA1: the Mesh size control on Mesh setup."""
from __future__ import annotations

from dataclasses import replace

from PySide6.QtCore import QTimer
from shiboken6 import isValid
from PySide6.QtWidgets import (
    QScrollArea,
    QComboBox, QHBoxLayout, QLabel, QPushButton, QWidget)

from foammesh.core import display_unit
from foammesh.core.sizing.proposals import _same as same_value
from foammesh.view.engine_context import (
    ENGINE_FIELD, WHEN_GMSH, WHEN_SNAPPY, engine_holds)
from foammesh.view.facade_client import query, submit

from foammesh.view.workflow_controls.field_group_page import FieldGroupPage


class MeshSizePage(FieldGroupPage):
    """Coarse / Medium / Fine / Custom and a one-line readout of what it means.

    One choice sizes both meshers (``core/sizing/derive.py``). It is written
    the moment it is chosen, like the target solver above it: nothing else on
    this page needs it applied first, and a reader who chose Fine and pressed
    the footer must get Fine.
    """

    token = 'mesh.size'
    heading = 'Mesh size'
    field_ids = ('mesh.size_preset',)
    purpose = (
        'Coarse, Medium or Fine sizes every value you leave on Auto, for '
        'either mesher. A size you type on a later page wins and turns this '
        'to Custom.')

    #: DP-9047. Written as chosen, so nothing waits to be overtaken: a second
    #: choice made while the first was on its way was refused as a change
    #: made elsewhere.
    _applies_at_once = True

    #: The sizes whose being typed makes the choice Custom.
    TYPED_FIELDS = ('meshing.base_grid.target_cell_size',
                    'gmsh.global_sizing.target_size')

    def build(self) -> None:
        super().build()
        self._readout = QLabel(self)
        self._readout.setObjectName('meshSizeReadout')
        self._readout.setWordWrap(True)
        self._readout.setProperty('foammeshTone', 'muted')
        self._form.layout().addRow(self._readout)
        self._refreshReadout()
        self._buildPresets()

    # -- physics presets (Plan 40 UXD8) -------------------------------------- #

    def _buildPresets(self) -> None:
        from foammesh.core.facade.fields import REGISTRY
        from foammesh.core.presets import preset_titles

        row = QWidget(self)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        self._presetBox = QComboBox(row)
        self._presetBox.setObjectName('physicsPresetBox')
        self._presetBox.help_descriptor = REGISTRY.get(
            'mesh.physics_preset')                           # DP-8174
        self._presetBox.setAccessibleName(self.tr('Physics preset'))
        self._presetBox.addItem(self.tr('None'), '')
        for key, title in preset_titles().items():
            self._presetBox.addItem(title, key)
        # Plan 54 R1 (R0 decision 2). The choice is the stored field
        # `mesh.physics_preset` (`mesh/physicsPreset`): the box opens on the
        # case's value and writes it when it is changed. Apply preset still
        # does the filling.
        self._syncPresetBox()
        self._presetBox.currentIndexChanged.connect(self._storePhysicsPreset)
        self._presetApply = QPushButton(self.tr('Apply preset'), row)
        self._presetApply.setObjectName('physicsPresetApply')
        self._presetApply.setToolTip(self.tr(
            'Fills only the settings you have not changed, and lists them'))
        # DP-385: `clicked` hands over its flag, which is not a preset key.
        self._presetApply.clicked.connect(lambda: self.applyPreset())
        layout.addWidget(self._presetBox, 1)
        layout.addWidget(self._presetApply)
        self._presetResult = QLabel(self)
        self._presetResult.setObjectName('physicsPresetResult')
        self._presetResult.setWordWrap(True)
        self._presetResult.setProperty('foammeshTone', 'muted')
        # Plan 44 F1. An empty line under the preset row reserved 22 px of
        # the 700 px column for a sentence that only Apply writes; it shows
        # when there is something to say.
        self._presetResult.setVisible(False)
        # The row's label names the box it sits beside, so a screen reader
        # hears the label the screen shows (DP-218).
        label = QLabel(self)
        label.setText(self.tr('Physics preset'))
        label.setBuddy(self._presetBox)
        self._form.layout().addRow(label, row)
        self._form.layout().addRow(self._presetResult)
        # Plan 44 F4 (MF14). The preset names size the box to the longest
        # one; it elides in the sheet column, the full name in its tooltip.
        from foammesh.view.theming.sheet_form import elide_combos
        elide_combos(self._form)

    PRESET_FIELD = 'mesh.physics_preset'

    def _syncPresetBox(self) -> None:
        """Show the case's stored physics preset in the box.

        DP-7072. Two pages carry this row: the sizing step's and the Mesh
        settings sheet's. A preset chosen on one is stored in the case, but
        the other read the case only when it was built, so the sheet went
        on saying None after the sizing step's Apply preset had filled six
        fields (MEASURED on ERE-2, 1.1.15, lane E). Every reload reads it
        again. Setting the box writes nothing back: ``_storePhysicsPreset``
        finds the value already stored.
        """
        box = getattr(self, '_presetBox', None)
        if box is None:
            return
        stored = self._storedPhysicsPreset()
        index = box.findData('' if stored == 'none' else stored)
        if index >= 0 and index != box.currentIndex():
            box.setCurrentIndex(index)

    def _storedPhysicsPreset(self) -> str:
        try:
            value = self._client.field_values(
                (self.PRESET_FIELD,)).get(self.PRESET_FIELD)
        except Exception:                                   # noqa: BLE001
            return 'none'
        return str(getattr(value, 'value', value) or 'none')

    def _storePhysicsPreset(self, *_):
        key = self._presetBox.currentData() or 'none'
        if key == self._storedPhysicsPreset():
            return None
        return submit(self._client, 'configuration.patch',
                      {'patch': {self.PRESET_FIELD: key}},
                      then=self._presetStored)

    def _presetStored(self, result) -> None:
        """DP-7925. A refused preset says so; it read as written."""
        if getattr(result, 'status', 'accepted') == 'accepted':
            return
        self._presetResult.setText(self.tr('Not saved: {0}').format(
            getattr(result, 'message', '')
            or self.tr('The facade rejected the edit.')))
        self._presetResult.setVisible(True)

    def forgetCase(self) -> None:
        """DP-7933. What Apply preset filled was in the case that closed."""
        if getattr(self, '_presetResult', None) is not None:
            self._presetResult.setText('')
            self._presetResult.setVisible(False)

    def presetPlan(self, key: str):
        """What ``key`` would write now: untouched fields only.

        DP-8959. Of those, the fields of the mesher in use that no locked
        step holds.
        """
        from foammesh.core.presets import plan_for_case, read_filled

        plan = plan_for_case(
            key, self._client.field_values,
            lambda field_id: self._client.descriptor(field_id).default,
            read_filled(self._casePath()), self._ownFluid()
        ).for_mesher(self._otherMesher())
        locked = getattr(self._client, 'locked_fields', None)
        return plan if locked is None else plan.past_locks(
            locked(tuple(plan.fill)))

    def _ownFluid(self) -> list:
        """The fluid volumes the model brings (DP-9457)."""
        from foammesh.core.mesh.fluid_domain import own_fluid
        try:
            return own_fluid(self._client.configuration())
        except Exception:                                   # noqa: BLE001
            return []

    def _casePath(self):
        try:
            return self._client.session().case_path
        except Exception:                                   # noqa: BLE001
            return None

    def _fieldName(self, field_id: str) -> str:
        """DP-9435. A setting as its page names it."""
        try:
            return str(self._client.descriptor(field_id).title or field_id)
        except Exception:                                   # noqa: BLE001
            return field_id

    def _presetFilled(self, result, case_path, fill) -> None:
        if getattr(result, 'status', 'accepted') == 'accepted':
            from foammesh.core.presets import remember_filled

            remember_filled(case_path, fill)                # DP-9351
        self._presetStored(result)

    def _otherMesher(self) -> str:
        """How the ids of the mesher not used here begin (DP-8927)."""
        from foammesh.core.presets.physics import (
            GMSH_LEAVES_OUT, SNAPPY_LEAVES_OUT)

        engine = self._client.field_values((ENGINE_FIELD,)).get(ENGINE_FIELD)
        engine = str(getattr(engine, 'value', engine))
        return (SNAPPY_LEAVES_OUT if engine_holds(engine, *WHEN_SNAPPY)
                else GMSH_LEAVES_OUT if engine_holds(engine, *WHEN_GMSH)
                else '')

    def applyPreset(self, key=None):
        """Write the chosen preset's untouched fields and list them."""
        if not isinstance(key, str):
            key = self._presetBox.currentData()
        if not key:
            return None
        plan = self.presetPlan(key)
        self._presetResult.setText(plan.summary(self._fieldName))
        self._presetResult.setVisible(bool(self._presetResult.text()))
        self._showPresetResult()
        if not plan.fill:
            return None
        fill, case_path = dict(plan.fill), self._casePath()
        return submit(self._client, 'configuration.patch', {'patch': fill},
                      then=lambda result: self._presetFilled(
                          result, case_path, fill))

    def _showPresetResult(self) -> None:
        """DP-9435. The answer is scrolled to: below the fold it read as
        nothing said."""
        holder = self._presetResult.parentWidget()
        while holder is not None and not isinstance(holder, QScrollArea):
            holder = holder.parentWidget()
        if holder is not None:
            QTimer.singleShot(0, lambda: holder.ensureWidgetVisible(
                self._presetResult) if isValid(self._presetResult) else None)

    # -- what the control reads --------------------------------------------- #

    def typedSizes(self) -> dict:
        try:
            values = self._client.field_values(self.TYPED_FIELDS)
        except Exception:                                   # noqa: BLE001
            return {}
        found = {key: value for key, value in values.items()
                 if value not in (None, '')}
        written = self._sizedValues() if found else {}
        return {key: value for key, value in found.items()
                if key not in written or not same_value(value, written[key])}

    def _sizedValues(self) -> dict:
        """``{control: value}`` that Apply of the automatic sizing wrote.

        DP-7536. Such a value is not one a person typed, as long as the
        control still holds it.
        """
        try:
            rows = query(self._client,
                         'sizing.proposals.get').payload['proposals']
            return {row['target']: row['applied'] for row in rows
                    if row.get('source') == 'field'
                    and row.get('applied') is not None}
        except Exception:                                   # noqa: BLE001
            return {}

    def _meshedCell(self, bounds):
        """``(cell, cells, wall cell)`` the open route meshes with now.

        DP-7536. On the snappyHexMesh route the cell and the count are those
        of the grid that will be written, counts typed or proposed included.
        ``None`` where the choice above says it.
        """
        from foammesh.core.mesh import background_estimate
        from foammesh.view.snappy_workflow import background_estimate_label

        try:
            if self._pending:
                db = self._client.checkout()
                background_estimate_label.overlay(db, self._pending)
            else:
                db = self._client.view()
            found = background_estimate.estimate(db, bounds, available_bytes=0)
        except Exception:                                   # noqa: BLE001
            return None
        cell = found and (found.near_cell or found.cell)
        if not cell:
            return None
        levels = [int(float(value)) for target, value in
                  self._sizedValues().items()
                  if target.endswith('.surfaceRefinement.maximumLevel')]
        return cell, found.cells, (
            cell / 2 ** max(levels) if levels else None)

    def proposal(self):
        from foammesh.core.sizing import derive_sizes, effective_preset
        from foammesh.view.workflow_controls.effective_values import (
            section_body)

        stored = (self._pending.get('mesh.size_preset')
                  or self._storedPreset())
        typed = self.typedSizes()
        bounds = self.modelBounds()
        found = None
        if bounds is not None:
            try:
                values = self._client.field_values(
                    (*self.TYPED_FIELDS, ENGINE_FIELD))
            except Exception:                               # noqa: BLE001
                values = {}
            base, target, engine = (values.get(key) for key in (
                *self.TYPED_FIELDS, ENGINE_FIELD))
            engine = str(getattr(engine, 'value', engine))
            meshed = self._meshedCell(bounds) if engine_holds(
                engine, *WHEN_SNAPPY) else None
            cell = (meshed[0] if meshed
                    else target if engine_holds(engine, *WHEN_GMSH)
                    else base)
            found = derive_sizes(stored, bounds, typed={
                'background_cell': cell, 'gmsh_target_size': target},
                section_body=section_body(self._client))
            if found is not None and meshed:
                found = replace(
                    found, background_cells=meshed[1],
                    wall_cell=(replace(found.wall_cell, value=meshed[2])
                               if meshed[2] else found.wall_cell))
        return found, effective_preset(stored, tuple(typed.values()))

    def _storedPreset(self):
        try:
            return self._client.field_values(
                ('mesh.size_preset',)).get('mesh.size_preset')
        except Exception:                                   # noqa: BLE001
            return None

    def modelBounds(self):
        """The model's extent as ``(xmin, xmax, ymin, ymax, zmin, zmax)``."""
        from foammesh.view.workflow_controls.effective_values import (
            model_bounds)

        return model_bounds()

    def showEvent(self, event) -> None:
        # 2026-12-15 GUI audit: the line was written when the page was built,
        # before a geometry was there, and still said "Import a geometry"
        # with one on screen. It is read again whenever the page shows.
        super().showEvent(event)
        self._refreshReadout()

    def readoutText(self) -> str:
        return self._readout.text()

    def presetState(self) -> dict:
        """The physics preset row as shown (Plan 48 AG)."""
        box = self._presetBox
        return {'preset': box.currentData() or '',
                'presets': {str(box.itemData(i) or ''): box.itemText(i)
                            for i in range(box.count())},
                'preset_result': self._presetResult.text(),
                'preset_result_shown': not self._presetResult.isHidden()}

    def choosePreset(self, key: str) -> None:
        """Choose ``key`` in the preset box, as the reader does."""
        index = self._presetBox.findData(str(key or ''))
        if index < 0:
            raise ValueError(f'{key} is not a physics preset')
        self._presetBox.setCurrentIndex(index)

    def pressApplyPreset(self) -> None:
        """The *Apply preset* button."""
        self._presetApply.click()

    def _onGmsh(self) -> bool:
        try:
            engine = self._client.field_values((ENGINE_FIELD,)).get(
                ENGINE_FIELD)
        except Exception:                                   # noqa: BLE001
            return False
        return engine_holds(str(getattr(engine, 'value', engine)),
                            *WHEN_GMSH)

    def _refreshReadout(self) -> None:
        from foammesh.core.sizing import (
            CUSTOM, DEFAULT_PRESET, normalise_preset, readout_text)
        from foammesh.core.naming import humanise_option

        readout = getattr(self, '_readout', None)
        if readout is None:
            return
        proposal, effective = self.proposal()
        text = readout_text(proposal, gmsh=self._onGmsh())
        if effective == CUSTOM:
            # DP-7536. The rest follow the stored choice, not always Medium.
            stored = normalise_preset(self._pending.get('mesh.size_preset')
                                      or self._storedPreset())
            followed = DEFAULT_PRESET if stored in (None, CUSTOM) else stored
            text += ('  Custom: a size you typed is kept; the rest follow '
                     f'{humanise_option(followed)}.')
        readout.setText(display_unit.in_text(text))

    def reload(self, *, discard_pending: bool = True) -> None:
        super().reload(discard_pending=discard_pending)
        from foammesh.core.sizing import CUSTOM, effective_preset

        editor = self._editors.get('mesh.size_preset')
        if editor is not None and not self._pending:
            # Custom is shown as soon as a derived size was typed.
            shown = effective_preset(
                self._storedPreset(), tuple(self.typedSizes().values()))
            if shown == CUSTOM:
                editor.set_value(CUSTOM)
        self._syncPresetBox()
        self._refreshReadout()

    def _on_changed(self, field_id: str, value) -> None:
        super()._on_changed(field_id, value)
        self._refreshReadout()
        self.apply()

    def _applyRefused(self) -> None:
        # DP-7352. Written the moment it is chosen, so a refused choice (the
        # step it sizes is locked) goes back to the stored one.
        self.reload()
