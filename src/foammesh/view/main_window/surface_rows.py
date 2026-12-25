"""Plan 43 LY11: the Mesh quality tab's surface rows.

While the model is coloured by deviation, the tab carries the figures of the
surfaces (max, mean, RMS and the share within the tolerance) and the
tolerance control, the second home of the control the legend's range row
carries. Both write the one tolerance.
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFormLayout, QGroupBox, QLabel, QVBoxLayout)

from foammesh.view.workflow_controls.length_box import DistanceBox, length_cell


class SurfaceRowsBox(QGroupBox):
    """Deviation figures and the tolerance, inside the Mesh quality tab."""

    #: Tolerance in mm.
    toleranceChanged = Signal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName('meshQualitySurfaceRows')
        self.setTitle(self.tr('Surface rows'))
        layout = QVBoxLayout(self)
        self._stats = QLabel(self)
        self._stats.setObjectName('surfaceRowsStats')
        self._stats.setWordWrap(True)
        layout.addWidget(self._stats)
        form = QFormLayout()
        self._tolerance = DistanceBox(0.0, 1.0e6, 0.01)
        self._tolerance.setObjectName('surfaceTolerance')
        self._tolerance.setAccessibleName(self.tr('Tolerance'))
        self._tolerance.setToolTip(self.tr(
            'Faces within this distance of the reference count as on it'))
        form.addRow(self.tr('Tolerance ±'),
                    length_cell(self._tolerance))
        layout.addLayout(form)
        self._tolerance.valueChanged.connect(
            lambda _v: self.toleranceChanged.emit(self.tolerance()))
        self.setVisible(False)

    def tolerance(self) -> float:
        return self._tolerance.mm()

    def toleranceBox(self) -> DistanceBox:
        return self._tolerance

    def statsText(self) -> str:
        return self._stats.text()

    def adoptTolerance(self, value: float) -> None:
        """Show a tolerance edited elsewhere, without a signal."""
        self._tolerance.showMm(abs(float(value)))

    def showDeviation(self, spec, tolerance: float) -> None:
        """Show the deviation figures of a legend spec."""
        self.adoptTolerance(tolerance)
        self._stats.setText('\n'.join(spec.statistics))
        self.setVisible(True)

    def clearDeviation(self) -> None:
        self._stats.setText('')
        self.setVisible(False)
