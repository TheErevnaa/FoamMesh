#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Plan 54 T2/T3: the CAD tessellation readout, as a self-contained widget.

Shows what ``geometry.cad.tessellation_readout`` answers, one line per CAD
source -- triangles, the largest facet error, the finest snappyHexMesh
surface cell -- and, when the facets are coarser than that cell allows, the
warning with a one-press **Re-tessellate to match**.

The widget holds no facade client and writes nothing: the page that mounts
it asks the facade for the readout and hands the answer to
:meth:`TessellationReadout.setReadout`, and runs ``geometry.cad.retessellate``
when :attr:`TessellationReadout.retessellateRequested` fires, with the ids it
carries (an empty list means "every source the readout marks coarse").

Plan 54 T4. Each CAD body has a row of its own: a linear deflection (m) and
an angular deflection (deg) in limited number boxes, **Apply** (runs
``geometry.cad.tessellation_override`` for that body, through
:attr:`TessellationReadout.overrideRequested`) and **Clear override**
(:attr:`TessellationReadout.overrideCleared`). The rows show only where the
mesher meshes the facets (``applies``).
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QGridLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from foammesh.core import display_unit
from foammesh.core.quantities import count_text


def _length(metres) -> str:
    from foammesh.core.geometry.units import _length_text

    return _length_text(float(metres))


#: DP-8231. Nothing is known of the bodies: the panel shows for a project
#: with CAD, so its walls are no longer the triangles the CAD was cut into.
NO_READOUT = ('The surfaces have been changed since the CAD was imported, '
              'so there are no CAD triangles to measure.')


def _facet_error(item: dict) -> str:
    """DP-8231. Flat walls answer the rounding of the kernel (MEASURED:
    5.684e-11 µm); under a millionth of the deflection is none."""
    error = float(item['largest_facet_error_m'])
    deflection = float(item.get('linear_deflection_m') or 0.0)
    if abs(error) < max(1e-6 * deflection, 1e-15):
        error = 0.0
    return _length(error)


def geometry_line(item: dict) -> str:
    """One CAD source's readout, as a person reads it."""
    parts = [str(item.get('name') or ''),
             count_text(int(item.get('triangles') or 0), 'triangle')]
    error = item.get('largest_facet_error_m')
    if error is not None:
        word = ('largest facet error'
                if item.get('facet_error_source') == 'occt_measured'
                else 'facet error up to')
        parts.append(f'{word} {_facet_error(item)}')
    finest = item.get('finest_cell_m')
    if finest is not None:
        parts.append(f'finest surface cell {_length(finest)}')
    deflection = item.get('linear_deflection_m')
    if deflection is not None:
        origin = {'size': ' (from the part size)',
                  'override': ' (this body\'s own)'}.get(
                      item.get('deflection_source'), '')
        parts.append(f'deflection {_length(deflection)}{origin}')
    return ' · '.join(part for part in parts if part)


class TessellationReadout(QWidget):
    """The readout lines, the warning and the Re-tessellate-to-match press."""

    #: The geometry ids to re-tessellate; empty means every coarse source.
    retessellateRequested = Signal(list)
    #: Plan 54 T4: geometry id, linear deflection (m), angular (deg).
    overrideRequested = Signal(str, float, float)
    #: Plan 54 T4: the geometry id whose own deflection is dropped.
    overrideCleared = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._lines = QLabel()
        self._lines.setObjectName('cadTessellationReadout')
        self._lines.setWordWrap(True)
        layout.addWidget(self._lines)
        self._warning = QLabel()
        self._warning.setObjectName('cadTessellationWarning')
        self._warning.setWordWrap(True)
        self._warning.setVisible(False)
        layout.addWidget(self._warning)
        self._match = QPushButton(self.tr('Re-tessellate to match'))
        self._match.setObjectName('cadRetessellateToMatch')
        self._match.setToolTip(self.tr(
            'Re-facet the CAD at the deflection that brings the facet error '
            'within a tenth of the finest snappyHexMesh surface cell. '
            'Surface names are kept.'))
        self._match.setVisible(False)
        self._match.clicked.connect(self._emitMatch)
        layout.addWidget(self._match)
        # Plan 54 T4: one row per body, rebuilt with each readout.
        self._bodies = QWidget(self)
        self._bodies.setObjectName('cadBodyDeflections')
        self._bodyGrid = QGridLayout(self._bodies)
        self._bodyGrid.setContentsMargins(0, 0, 0, 0)
        self._bodies.setVisible(False)
        layout.addWidget(self._bodies)
        self._rows: dict[str, dict] = {}
        self._coarse: list[str] = []
        self._readout: dict = {}

    def setReadout(self, readout: dict | None) -> None:
        """Show a ``geometry.cad.tessellation_readout`` answer."""
        readout = dict(readout or {})
        self._readout = readout
        geometries = list(readout.get('geometries') or ())
        if not geometries:
            self._lines.setText(self.tr(NO_READOUT))
        else:
            self._lines.setText('\n'.join(
                geometry_line(item) for item in geometries))
        applies = bool(readout.get('applies'))
        warnings = [str(text) for text in readout.get('warnings') or ()
                    if text] if applies else []
        self._coarse = [str(item.get('geometry_id')) for item in geometries
                        if applies and item.get('coarse')]
        self._warning.setText(display_unit.in_text('\n'.join(warnings)))
        self._warning.setVisible(bool(warnings))
        self._match.setVisible(bool(self._coarse))
        self._match.setEnabled(bool(self._coarse))
        self._setBodyRows(geometries if applies else [])

    def readout(self) -> dict:
        """What is shown, as it was handed in."""
        return dict(self._readout)

    def setWorking(self, working: bool) -> None:
        """DP-8360. Off while bodies get new triangles; the rows a readout
        makes meanwhile are off with it."""
        self._match.setEnabled(not working)
        self._bodies.setEnabled(not working)

    def coarseGeometryIds(self) -> list[str]:
        """The CAD sources whose facets are coarser than snappy's cells."""
        return list(self._coarse)

    def _emitMatch(self) -> None:
        if self._coarse:
            self.retessellateRequested.emit(list(self._coarse))

    # -- Plan 54 T4: the per-body deflection --------------------------------

    def bodyRow(self, geometryId: str) -> dict | None:
        """The controls of one body's row: ``linear``, ``angular``,
        ``apply``, ``clear`` and ``label``; ``None`` if it has none."""
        return self._rows.get(str(geometryId))

    def _setBodyRows(self, geometries: list) -> None:
        from foammesh.view.theming.metrics import unit_cell
        from foammesh.view.widgets.limited_inputs import LimitedNumber
        from foammesh.view.workflow_controls.length_box import (
            ModelLengthBox, length_cell)

        while self._bodyGrid.count():
            item = self._bodyGrid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._rows = {}
        if geometries:
            header = QLabel(self.tr('Deflection per body'), self._bodies)
            header.setToolTip(self.tr(
                'A body given its own deflection keeps it: the size-aware '
                'default and the CAD tessellation box above do not change '
                'it. Apply re-facets that body alone.'))
            self._bodyGrid.addWidget(header, 0, 0, 1, 2)
        # DP-7723. Three lines a body: the four controls beside the name were
        # wider than the settings column. DP-9003: so were the two boxes
        # beside each other, and the page was cut at its right edge.
        for row, item in enumerate(geometries):
            row = 4 * row + 1
            geometryId = str(item.get('geometry_id') or '')
            override = item.get('override') or None
            linearValue = ((override or {}).get('linear_deflection_m')
                           or item.get('linear_deflection_m') or 1e-4)
            angularValue = ((override or {}).get('angular_deflection_deg')
                            or item.get('angular_deflection_deg') or 20.0)
            label = QLabel(str(item.get('name') or geometryId), self._bodies)
            label.setWordWrap(True)
            linear = ModelLengthBox(self._bodies, minimum=1e-7, maximum=10.0,
                                    step=1e-4)
            linear.setModelValue(float(linearValue))
            linear.setObjectName('cadBodyLinearDeflection')
            linear.setProperty('geometryId', geometryId)
            angular = LimitedNumber(self._bodies, minimum=0.1, maximum=179.0,
                                    value=float(angularValue), decimals=2,
                                    unit='deg', step=1.0)
            angular.setObjectName('cadBodyAngularDeflection')
            angular.setProperty('geometryId', geometryId)
            apply = QPushButton(self.tr('Apply'), self._bodies)
            apply.setObjectName('cadBodyDeflectionApply')
            apply.setProperty('geometryId', geometryId)
            apply.setToolTip(self.tr(
                'Give this body its own deflection and re-facet it alone'))
            clear = QPushButton(self.tr('Clear override'), self._bodies)
            clear.setObjectName('cadBodyDeflectionClear')
            clear.setProperty('geometryId', geometryId)
            clear.setEnabled(override is not None)
            clear.setToolTip(self.tr(
                'Drop this body\'s own deflection and re-facet it at the '
                'CAD tessellation box (or from its size)'))
            apply.clicked.connect(
                lambda _=False, g=geometryId: self._emitOverride(g))
            clear.clicked.connect(
                lambda _=False, g=geometryId: self.overrideCleared.emit(g))
            self._bodyGrid.addWidget(label, row, 0, 1, 2)
            self._bodyGrid.addWidget(length_cell(linear, self._bodies),
                                     row + 1, 0, 1, 2)
            self._bodyGrid.addWidget(unit_cell(angular, 'deg', self._bodies),
                                     row + 2, 0, 1, 2)
            self._bodyGrid.addWidget(apply, row + 3, 0)
            self._bodyGrid.addWidget(clear, row + 3, 1)
            self._rows[geometryId] = {'label': label, 'linear': linear,
                                      'angular': angular, 'apply': apply,
                                      'clear': clear}
        self._bodies.setVisible(bool(geometries))

    def _emitOverride(self, geometryId: str) -> None:
        row = self._rows.get(geometryId)
        if row is None:
            return
        self.overrideRequested.emit(geometryId, float(row['linear'].modelValue()),
                                    float(row['angular'].value()))
