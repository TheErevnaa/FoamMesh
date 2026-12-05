"""Inputs that only take values that can be right (dialog review 2026-12-04).

User rule (2026-12-04): a person should never type a value that cannot be
right. A direction is a choice of axis, a scale factor is above zero, an angle
stops at its real range. These widgets are the one place those limits live,
so every dialog offers the same controls:

* :class:`LimitedNumber` -- a number box with a range, a unit suffix and no
  magic "off" values. ``positive=True`` refuses zero and below.
* :class:`VectorRow` -- X, Y and Z boxes on one row with the unit once.
  ``refuse_zero=True`` marks the row invalid while all three are zero.
* :class:`DirectionPicker` -- +X, -X, +Y, -Y, +Z, -Z or Custom; Custom shows a
  :class:`VectorRow` that refuses 0, 0, 0.
* :class:`OptionalNumber` -- an "Off" tick beside a number box, in place of
  sentinel values such as -1 or -1e30.
* ``tidy_number``, ``tidy_bytes``, ``tidy_time`` -- readable numbers: about six
  significant digits, floating-point dust shown as 0, bytes as MB/GB, times
  in local short form without microseconds.

Every widget keeps a ``validChanged(bool)`` signal and an ``isValid()``
method so a dialog can keep OK grey while a value is wrong, and a
``problem()`` text to show under the field.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Optional, Sequence, Tuple

from PySide6.QtCore import QRect, Signal
from PySide6.QtWidgets import (QAbstractSpinBox, QCheckBox, QComboBox,
                               QDoubleSpinBox, QHBoxLayout, QLabel, QSizePolicy,
                               QStyle, QStyleOptionSpinBox, QVBoxLayout,
                               QWidget)

from foammesh.view.theming.metrics import (GAP, GAP_TIGHT, CompactDoubleSpinBox,
                                           UnitLabel)

#: The smallest value a ``positive`` box accepts.
TINY = 1e-12
#: Width of a number box (the compact 130 px box used across the app).
NUMBER_BOX_WIDTH = 130
#: DP-6620/6633/6634 (live capture 2026-12-04). What one coordinate box of an
#: X, Y, Z row must show whole: the sign and eight characters, as in
#: ``-0.001406`` or ``-0.123456``. Boxes of 52-58 px cut 0.123456 to "0.12"
#: and -0.001406 to "-0.00".
COORDINATE_SAMPLE = '-0.000000'
#: What a line edit keeps beside its text: two 2 px margins and the cursor.
_LINE_EDIT_TEXT_ALLOWANCE = 5


def coordinate_box_width(widget=None) -> int:
    """The width of a number box that shows ``COORDINATE_SAMPLE`` whole.

    Measured, not guessed. The style says how much of a box its frame,
    padding and (hidden or shown) step buttons take: the edit field of a
    200 px box is asked for and the rest is that chrome. *widget* is the
    spin box to size, or any widget whose font and style sheet a probe box
    should take. A row that cannot fit three such boxes stacks them rather
    than cutting them (``ChildEditorDialog``) or wraps under its label.
    """
    probe = None
    box = widget if isinstance(widget, QAbstractSpinBox) else None
    if box is None:
        probe = CompactDoubleSpinBox(widget)
        probe.setVisible(False)
        if widget is not None:
            probe.setFont(widget.font())
        box = probe
    box.ensurePolished()
    option = QStyleOptionSpinBox()
    box.initStyleOption(option)
    option.rect = QRect(0, 0, 200, max(box.sizeHint().height(), 20))
    field = box.style().subControlRect(
        QStyle.ComplexControl.CC_SpinBox, option,
        QStyle.SubControl.SC_SpinBoxEditField, box)
    chrome = max(0, 200 - field.width())
    width = (box.fontMetrics().horizontalAdvance(COORDINATE_SAMPLE)
             + chrome + _LINE_EDIT_TEXT_ALLOWANCE)
    if probe is not None:
        probe.setParent(None)
        probe.deleteLater()
    return width


def tidy_number(value, digits: int = 6, scale: Optional[float] = None) -> str:
    """Return ``value`` with about ``digits`` significant digits.

    A value smaller than ``1e-12`` (or ``1e-12 * scale`` when a model size is
    given) is floating-point dust and is shown as ``0``.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if math.isnan(number) or math.isinf(number):
        return str(number)
    floor = TINY * (abs(scale) if scale else 1.0)
    if abs(number) < floor:
        return '0'
    text = '%.*g' % (digits, number)
    if 'e' in text:
        mantissa, exponent = text.split('e')
        exp = int(exponent)
        if -4 <= exp < digits:
            text = ('%.*f' % (max(0, digits - 1 - exp), number)).rstrip('0').rstrip('.')
        else:
            text = '%se%d' % (mantissa, exp)
    return text


def tidy_bytes(count) -> str:
    """Return a byte count as KB, MB or GB (1024 based)."""
    try:
        size = float(count)
    except (TypeError, ValueError):
        return str(count)
    for unit in ('bytes', 'KB', 'MB', 'GB', 'TB'):
        if abs(size) < 1024 or unit == 'TB':
            if unit == 'bytes':
                return '%d bytes' % int(size)
            return '%.1f %s' % (size, unit)
        size /= 1024.0
    return str(count)


def tidy_time(value) -> str:
    """Return an ISO time stamp as local short time, e.g. ``2 Dec 2026 19:21``."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value or '').strip()
        if not text:
            return ''
        try:
            moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone()
    return '%d %s %d %02d:%02d' % (local.day, local.strftime('%b'), local.year,
                                   local.hour, local.minute)


class LimitedNumber(QDoubleSpinBox):
    """A number box with a real range, measured in ``unit``.

    DP-6660: the unit is not written into the box (DP-164: it would be part
    of the number). It is kept as ``unit`` for the caller to stand beside the
    box with ``metrics.unit_cell``, as every other unit in the app stands.

    ``positive=True`` sets the least value just above zero. The box shows
    trailing zeros trimmed, so ``1`` reads ``1`` and not ``1.000000``.
    """

    validChanged = Signal(bool)

    def __init__(self, parent=None, *, minimum: float = -1e9, maximum: float = 1e9,
                 value: float = 0.0, decimals: int = 6, unit: str = '',
                 positive: bool = False, step: float = 1.0,
                 width: int = NUMBER_BOX_WIDTH):
        super().__init__(parent)
        if positive:
            minimum = max(minimum, 10 ** -decimals)
        self.setDecimals(decimals)
        self.setRange(minimum, maximum)
        self.setSingleStep(step)
        self.setKeyboardTracking(False)
        self.setCorrectionMode(QAbstractSpinBox.CorrectionMode.CorrectToNearestValue)
        self.unit = unit
        if width:
            self.setFixedWidth(width)
        self.setValue(value)

    def textFromValue(self, value: float) -> str:  # noqa: N802 (Qt name)
        return tidy_number(value, digits=max(6, self.decimals()))

    def isValid(self) -> bool:  # noqa: N802
        return True

    def problem(self) -> str:
        return ''


class VectorRow(QWidget):
    """Three number boxes, X Y Z, on one row with the unit once."""

    valueChanged = Signal(tuple)
    validChanged = Signal(bool)

    def __init__(self, parent=None, *, value: Sequence[float] = (0.0, 0.0, 0.0),
                 unit: str = '', minimum: float = -1e9, maximum: float = 1e9,
                 decimals: int = 6, refuse_zero: bool = False,
                 positive: bool = False, box_width: int = 96):
        super().__init__(parent)
        self._refuse_zero = refuse_zero
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        # DP-6633. Never narrower than a coordinate needs (sign + 8 figures).
        if box_width:
            box_width = max(int(box_width), coordinate_box_width(self))
        self.boxes = []
        for axis, start in zip('XYZ', value):
            label = QLabel(axis, self)
            box = LimitedNumber(self, minimum=minimum, maximum=maximum, value=float(start),
                                decimals=decimals, positive=positive, width=box_width)
            box.setObjectName('axis' + axis)
            box.setAccessibleName(axis)
            box.valueChanged.connect(self._changed)
            layout.addWidget(label)
            layout.addWidget(box)
            self.boxes.append(box)
        self.unitLabel = QLabel(unit, self)
        self.unitLabel.setVisible(bool(unit))
        layout.addWidget(self.unitLabel)
        layout.addStretch(1)
        self._valid = self.isValid()

    def value(self) -> Tuple[float, float, float]:
        return tuple(box.value() for box in self.boxes)

    def setValue(self, value: Sequence[float]) -> None:  # noqa: N802
        for box, number in zip(self.boxes, value):
            box.blockSignals(True)
            box.setValue(float(number))
            box.blockSignals(False)
        self._changed()

    def setUnit(self, unit: str) -> None:  # noqa: N802
        self.unitLabel.setText(unit)
        self.unitLabel.setVisible(bool(unit))

    def isZero(self) -> bool:  # noqa: N802
        return all(abs(v) < TINY for v in self.value())

    def isValid(self) -> bool:  # noqa: N802
        return not (self._refuse_zero and self.isZero())

    def problem(self) -> str:
        return self.tr('X, Y and Z cannot all be 0.') if not self.isValid() else ''

    def _changed(self, *_):
        self.valueChanged.emit(self.value())
        valid = self.isValid()
        if valid != getattr(self, '_valid', None):
            self._valid = valid
            self.validChanged.emit(valid)


AXIS_CHOICES = (('+X', (1.0, 0.0, 0.0)), ('-X', (-1.0, 0.0, 0.0)),
                ('+Y', (0.0, 1.0, 0.0)), ('-Y', (0.0, -1.0, 0.0)),
                ('+Z', (0.0, 0.0, 1.0)), ('-Z', (0.0, 0.0, -1.0)))
CUSTOM = 'Custom'


class DirectionPicker(QWidget):
    """A direction as +X, -X, +Y, -Y, +Z, -Z or Custom.

    ``signed=False`` offers only X, Y and Z (an axis of rotation, where the
    sign is carried by the angle). Custom shows three boxes that refuse 0, 0, 0.
    """

    valueChanged = Signal(tuple)
    validChanged = Signal(bool)

    def __init__(self, parent=None, *, value: Sequence[float] = (0.0, 0.0, 1.0),
                 signed: bool = True):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP_TIGHT)
        self.combo = QComboBox(self)
        self.combo.setObjectName('directionCombo')
        self._choices = [c for c in AXIS_CHOICES if signed or c[0].startswith('+')]
        for name, vector in self._choices:
            self.combo.addItem(name if signed else name[1:], vector)
        self.combo.addItem(self.tr(CUSTOM), None)
        self.combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.custom = VectorRow(self, refuse_zero=True, minimum=-1e6, maximum=1e6)
        self.custom.setObjectName('customDirection')
        layout.addWidget(self.combo)
        layout.addWidget(self.custom)
        self.combo.currentIndexChanged.connect(self._picked)
        self.custom.valueChanged.connect(self._emit)
        self.custom.validChanged.connect(lambda *_: self._emit())
        self._valid = True
        self.setValue(value)

    def value(self) -> Tuple[float, float, float]:
        data = self.combo.currentData()
        return tuple(data) if data is not None else self.custom.value()

    def setValue(self, value: Sequence[float]) -> None:  # noqa: N802
        vector = tuple(float(v) for v in value)
        for index in range(self.combo.count() - 1):
            if tuple(self.combo.itemData(index)) == vector:
                self.combo.setCurrentIndex(index)
                self.custom.setVisible(False)
                self._emit()
                return
        self.custom.setValue(vector)
        self.combo.setCurrentIndex(self.combo.count() - 1)
        self.custom.setVisible(True)
        self._emit()

    def isValid(self) -> bool:  # noqa: N802
        return self.combo.currentData() is not None or self.custom.isValid()

    def problem(self) -> str:
        return '' if self.isValid() else self.tr('A direction cannot be 0, 0, 0.')

    def _picked(self, *_):
        self.custom.setVisible(self.combo.currentData() is None)
        self._emit()

    def _emit(self, *_):
        self.valueChanged.emit(self.value())
        valid = self.isValid()
        if valid != self._valid:
            self._valid = valid
            self.validChanged.emit(valid)


class OptionalNumber(QWidget):
    """An "Off" tick and a number box, in place of sentinel values.

    ``value()`` returns ``None`` while Off is ticked; the caller writes its own
    sentinel (``-1``, ``-1e30``) to the file, never into the box.
    """

    valueChanged = Signal(object)

    def __init__(self, parent=None, *, value: Optional[float] = None,
                 minimum: float = 0.0, maximum: float = 1e9, decimals: int = 6,
                 unit: str = '', off_text: str = 'Off', fallback: float = 0.0):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(GAP)
        self.box = LimitedNumber(self, minimum=minimum, maximum=maximum,
                                 decimals=decimals, unit=unit,
                                 value=fallback if value is None else float(value))
        self.off = QCheckBox(self.tr(off_text), self)
        self.off.setChecked(value is None)
        self.box.setEnabled(value is not None)
        layout.addWidget(self.box)
        # DP-6660: the unit beside the box, not inside it.
        self.unitLabel = UnitLabel(unit, self)
        self.unitLabel.setVisible(bool(unit))
        layout.addWidget(self.unitLabel)
        layout.addWidget(self.off)
        layout.addStretch(1)
        self.off.toggled.connect(self._toggled)
        self.box.valueChanged.connect(lambda *_: self.valueChanged.emit(self.value()))

    def value(self) -> Optional[float]:
        return None if self.off.isChecked() else self.box.value()

    def setValue(self, value: Optional[float]) -> None:  # noqa: N802
        self.off.setChecked(value is None)
        if value is not None:
            self.box.setValue(float(value))

    def isValid(self) -> bool:  # noqa: N802
        return True

    def _toggled(self, off: bool) -> None:
        self.box.setEnabled(not off)
        self.valueChanged.emit(self.value())
