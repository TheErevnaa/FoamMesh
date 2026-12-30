#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""CAD assembly panel: shows the imported CAD tree (bodies -> faces with names &
colors) and exposes tessellation controls.

Built programmatically (no .ui) so it is self-contained.
``retessellateRequested`` carries the chosen TessellationParams back to the
import flow (re-mesh without re-import).

The panel is filled from the geometry artifact store, by ``setStoreEntries``,
because the store is what the case keeps. It once had a second filler,
``setModel``, written against a live ``CadModel`` held by an importer the
Geometry page discards the moment an import finishes. DP-293 recorded that it
was reached by no product code and left it standing; Plan 33 W-O2 took it out,
and with it the last caller of the ``cad_tree_rows`` view-model, which is
still exercised on its own by ``tests/unit/test_cad_pipeline.py``.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QGroupBox, QTreeWidget, QTreeWidgetItem,
    QCheckBox, QPushButton, QLabel,
)

from foammesh.core.geometry.cad import TessellationParams
from foammesh.core.geometry.store import stored_tessellation
from foammesh.core.mesh.presentation import count_text
from foammesh.view.case_change import AsBuilt
from foammesh.view.theming.metrics import CompactDoubleSpinBox, unit_cell
from foammesh.view.workflow_controls.length_box import (
    ModelLengthBox, length_cell)


class CadPanel(QWidget):
    retessellateRequested = Signal(object)   # emits TessellationParams

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        # DP-9003. The page has its own margin; with a second one the form
        # was wider than the settings column.
        margins = layout.contentsMargins()
        layout.setContentsMargins(0, margins.top(), 0, margins.bottom())

        self._summary = QLabel('No CAD imported.')
        self._summary.setObjectName('cadSummary')
        layout.addWidget(self._summary)

        self._tree = QTreeWidget()
        self._tree.setObjectName('cadTree')
        # DP-B2. The third column was headed `Colour` and the only live
        # writer of it -- ``setStoreEntries`` -- put the tessellation *unit*
        # in it for the part row and nothing at all in the face rows. The
        # colour a surface is drawn in lives on the Geometry list, which is
        # where the user is choosing between the surfaces.
        self._tree.setHeaderLabels([self.tr('Body / face'), self.tr('Patch')])
        layout.addWidget(self._tree)

        box = QGroupBox(self.tr('Tessellation'))
        form = QFormLayout(box)
        # DP-9020. The number boxes of Windows 11 are wider: beside their
        # names they made the page wider than its column.
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self._linear = ModelLengthBox(minimum=1e-6, maximum=10.0, step=1e-4)
        self._linear.setObjectName('cadLinearDeflection')
        # DP-520, DP-7926. Metres to the import and the repair route; shown
        # and typed in the project's unit, which stands beside the box.
        self._linear.setModelValue(TessellationParams().linear_deflection)
        # Plan 54 T1. Until a person types a linear deflection, an import
        # facets each CAD file at one derived from its own size; the box
        # then shows what the last import used. A typed value wins.
        self._linearTyped = False
        self._settingLinear = False
        self._linear.valueChanged.connect(self._linearEdited)
        self._linear.setToolTip(self.tr(
            'Left as it is, each CAD file is faceted at a deflection '
            'derived from its own size. A value typed here is used instead.'))
        self._angular = CompactDoubleSpinBox()
        self._angular.setObjectName('cadAngularDeflection')
        self._angular.setRange(1.0, 179.0); self._angular.setValue(20.0)
        self._relative = QCheckBox()
        self._relative.setObjectName('cadRelativeDeflection')
        self._parallel = QCheckBox(); self._parallel.setChecked(True)
        self._parallel.setObjectName('cadParallelTessellation')
        # DP-164. `(deg)` was one of seven spellings of one unit. The unit
        # goes where the registry rows put it: its own column after the box.
        form.addRow(self.tr('Linear deflection'), length_cell(self._linear))
        form.addRow(self.tr('Angular deflection'),
                    unit_cell(self._angular, 'deg'))
        form.addRow(self.tr('Relative'), self._relative)
        form.addRow(self.tr('Parallel'), self._parallel)
        layout.addWidget(box)

        self._entries = []
        self._retess = QPushButton(self.tr('Re-tessellate'))
        self._retess.setObjectName('cadRetessellate')
        self._retess.clicked.connect(self._emitRetessellate)
        layout.addWidget(self._retess)
        self._asBuilt = AsBuilt(box)

    def forgetCase(self) -> None:
        """DP-8168. A deflection typed in one project faceted the CAD files
        of the next, in place of the one derived from their own size."""
        self._asBuilt.putBack()
        self._linearTyped = False

    def _linearEdited(self, _value) -> None:
        if not self._settingLinear:
            self._linearTyped = True

    def linearTyped(self) -> bool:
        """Whether a person has set the linear deflection (Plan 54 T1)."""
        return self._linearTyped

    def params(self) -> TessellationParams:
        """The deflection the boxes show, as numbers: what Re-tessellate
        re-facets at."""
        return TessellationParams(
            linear_deflection=self._linear.modelValue(),
            angular_deflection_deg=self._angular.value(),
            relative=self._relative.isChecked(),
            parallel=self._parallel.isChecked(),
        )

    def importParams(self) -> TessellationParams:
        """What the next CAD import is faceted at (Plan 54 T1).

        As :meth:`params`, except that the linear deflection is ``None`` --
        each file's own size decides it -- until a person types one. The
        box showing what the last import used is not a typed value.
        """
        import dataclasses

        params = self.params()
        if not self._linearTyped:
            params = dataclasses.replace(params, linear_deflection=None)
        return params

    def setParams(self, values) -> None:
        """Show *values* (a mapping of TessellationParams fields) as the
        current deflection, so the controls open on what the part in the case
        was actually faceted at rather than on the widget's own defaults."""
        if not values:
            return
        values = dict(values)
        if values.get('linear_deflection') is not None:
            self._settingLinear = True
            try:
                self._linear.setModelValue(float(values['linear_deflection']))
            finally:
                # Shown, not typed: an untouched box leaves the next import
                # sized by its own file; a typed value stays typed.
                self._settingLinear = False
        if 'angular_deflection_deg' in values:
            self._angular.setValue(float(values['angular_deflection_deg']))
        if 'relative' in values:
            self._relative.setChecked(bool(values['relative']))
        if 'parallel' in values:
            self._parallel.setChecked(bool(values['parallel']))

    def setStoreEntries(self, entries) -> None:
        """Fill the panel from the geometry artifact store's CAD entries.

        F-10. The panel was written against a ``CadModel`` held by an importer
        that the Geometry page discards the moment an import finishes, so
        there was nothing to mount it with and the deflection controls were
        unreachable: every STEP in the application was faceted at a fixed
        0.1 nobody could see or change. What the case keeps is the store's
        entries, and they carry the same facts this panel shows -- the parts,
        their faces, the unit they are stored in and the deflection each was
        faceted at.
        """
        entries = [entry for entry in entries if entry.get('cad_artifact')]
        self._entries = entries
        faces = sum(not patch.get('no_faces') for entry in entries
                    for patch in entry.get('patches') or ())
        if entries:
            formats = sorted({str(entry.get('format') or '').upper()
                              for entry in entries} - {''})
            self._summary.setText(
                f"{'/'.join(formats) or 'CAD'} · "
                f"{count_text(len(entries), 'part')} · "
                f"{count_text(faces, 'face')} · "
                f"unit {entries[-1].get('unit') or 'm'}")
        else:
            self._summary.setText('No CAD imported.')
        self._tree.clear()
        for entry in entries:
            item = QTreeWidgetItem([str(entry.get('name') or ''), ''])
            for patch in entry.get('patches') or ():
                if patch.get('no_faces'):
                    continue
                source = patch.get('source_ref') or {}
                face = source.get('original_name') or (
                    f"face{source.get('face_index')}"
                    if source.get('face_index') is not None else '')
                item.addChild(QTreeWidgetItem(
                    [str(face), str(patch.get('name') or '')]))
            self._tree.addTopLevelItem(item)
            item.setExpanded(True)
        if entries:
            self.setParams(stored_tessellation(entries[-1]))

    def geometryIds(self) -> list:
        """The CAD geometries the panel is showing, newest last."""
        return [str(entry.get('geometry_id')) for entry in getattr(self, '_entries', ())]

    def setWorking(self, working: bool) -> None:
        """DP-8360. Off while bodies get new triangles."""
        self._retess.setEnabled(not working)

    def _emitRetessellate(self):
        self.retessellateRequested.emit(self.params())
