"""The Add/Edit Volume form for OpenFOAM's three open searchable surfaces.

Plan 31. ``VolumeDialog`` carried a Designer stack with one page per shape,
and every shape it had was a closed volume. OpenFOAM 13 also offers ``plane``,
``disk`` and ``plate`` -- an infinite plane, a circular disc and an
axis-aligned rectangle -- and none of them could be reached from anywhere in
this program, so refining along a shear layer, across a fan disc or over a
splitter plate meant leaving the app and authoring an STL for a shape OpenFOAM
already knows analytically.

The page is built in code rather than added to ``volume_dialog.ui`` for one
practical reason: the generated ``*_ui.py`` modules are not in the repository
and are regenerated per checkout, so a Designer row is a row that can be
missing in a fresh clone while the Python that reads it is not. Building it
here also lets one widget serve all three shapes, which is what they are: two
vectors, and for the disk a radius.

Field names follow OpenFOAM 13's own keys, because that is what the writer
emits and what the user will read in the dictionary:
``plane`` takes ``point`` and ``normal`` (``plane.C:146``), ``disk`` takes
``origin``, ``normal`` and ``radius`` (``disk_searchableSurface.C:179-181``),
``plate`` takes ``origin`` and ``span`` (``plate_searchableSurface.C:257``).
"""
from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QFormLayout, QLabel, QVBoxLayout, QWidget

from foammesh.core import display_unit
from foammesh.core.geometry import shape_rules
from foammesh.db.configurations_schema import Shape
from foammesh.view.theming.metrics import unit_cell
from foammesh.view.widgets.limited_inputs import (TINY, DirectionPicker,
                                                  LimitedNumber, VectorRow)

#: Decimals a length box keeps (DP-6614). Nine, so a stored metre value with
#: micrometre detail shows and comes back unchanged.
LENGTH_DECIMALS = 9


def number_text(value) -> str:
    """A float as the text the volume rows have always stored ("2", "0.5")."""
    return '%.12g' % float(value)


class LengthMemory:
    """Lengths stored in metres, shown and typed in the display unit.

    DP-6614 (dialog review 2026-12-04). The box counts the project display
    unit; the row keeps metres. A box the person did not change writes back
    the text it was loaded from, so opening and accepting the dialog never
    rounds a stored value. A stored value the box cannot hold (a radius of 0
    in a box that refuses 0) is remembered as ``clipped``: the dialog says so
    under the field and keeps OK grey until the person types a value.
    """

    def __init__(self):
        self._loaded = {}
        self._clipped = {}

    @staticmethod
    def unit() -> str:
        return display_unit.current()

    def load(self, box, stored, *, scale: bool = True) -> None:
        try:
            number = float(stored)
        except (TypeError, ValueError):
            number = 0.0
        shown = display_unit.to_display(number) if scale else number
        box.blockSignals(True)
        box.setValue(shown)
        box.blockSignals(False)
        key = id(box)
        self._loaded[key] = (str(stored), box.value())
        if abs(box.value() - shown) > max(TINY, abs(shown) * 1e-9):
            self._clipped[key] = str(stored)
        else:
            self._clipped.pop(key, None)

    def clipped(self, box):
        """The stored text the box could not show, while it is untouched."""
        key = id(box)
        entry = self._loaded.get(key)
        if key in self._clipped and entry is not None and box.value() == entry[1]:
            return self._clipped[key]
        return None

    def text(self, box, *, scale: bool = True) -> str:
        entry = self._loaded.get(id(box))
        if entry is not None and box.value() == entry[1] and id(box) not in self._clipped:
            return entry[0]
        value = box.value()
        return number_text(display_unit.from_display(value) if scale else value)

    def metres(self, box, *, scale: bool = True) -> float:
        return float(self.text(box, scale=scale))


#: Shape -> (page title, first vector label, second vector label, has radius).
#: The labels are OpenFOAM's own words for the two vectors, so what the form
#: asks for and what the dictionary says are the same thing.
OPEN_SURFACE_FORMS = {
    Shape.PLANE: ('Plane', 'Point', 'Normal', False),
    Shape.DISK: ('Disk', 'Origin', 'Normal', True),
    Shape.PLATE: ('Plate', 'Origin', 'Span', False),
}

#: What each shape is for, and the one rule that will otherwise cost the user
#: a failed meshing run. The plate rule is OpenFOAM's:
#: ``plate_searchableSurface.C:59-85`` refuses a span that does not have two
#: positive entries and exactly one zero one.
OPEN_SURFACE_NOTES = {
    Shape.PLANE: ('An unbounded plane. It cuts the whole domain, so it is for '
                  'refining along a shear layer or a symmetry cut, not for '
                  'enclosing anything.'),
    Shape.DISK: ('A flat circular disc facing along the normal — a fan face, '
                 'an actuator disc, an orifice.'),
    Shape.PLATE: ('A flat rectangle aligned with the axes. The span needs two '
                  'positive entries and exactly one zero; the zero names the '
                  'direction the plate faces.'),
}


class OpenSurfacePage(QWidget):
    """One stack page for a plane, a disk or a plate.

    ``objectName`` is the shape's OpenFOAM name, because ``showStackPage``
    finds a page by object name and the dialog already keys everything else
    off the same string.

    DP-6615 (dialog review 2026-12-04): the compact rows stay; the point is
    a ``VectorRow`` in the display unit, the normal a ``DirectionPicker``
    (+X .. -Z or Custom, Custom refuses 0, 0, 0), the radius a positive
    number box, and the plate span a row of lengths that must hold two
    positive entries and one zero (DP-6591). The rule broken is said under
    the field; ``problem()`` is what the dialog greys OK on.
    """

    #: Emitted whenever a value or its validity changes.
    changed = Signal()

    def __init__(self, shape: Shape, parent=None):
        super().__init__(parent)
        self._shape = shape
        title, firstLabel, secondLabel, hasRadius = OPEN_SURFACE_FORMS[shape]
        self.setObjectName(shape.value)
        self._memory = LengthMemory()
        unit = self._memory.unit()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        note = QLabel(self.tr(OPEN_SURFACE_NOTES[shape]), self)
        note.setWordWrap(True)
        note.setObjectName(f'{shape.value}Note')
        layout.addWidget(note)

        form = QFormLayout()
        self._first = self._vectorRow(form, firstLabel, f'{shape.value}First', unit)
        if shape == Shape.PLATE:
            self._second = self._vectorRow(form, secondLabel,
                                           f'{shape.value}Second', unit,
                                           minimum=0.0)
            self._direction = None
        else:
            self._direction = DirectionPicker(self, value=(0.0, 0.0, 1.0))
            self._direction.setObjectName(f'{shape.value}Second')
            self._direction.combo.setAccessibleName(self.tr(secondLabel))
            for axis, box in zip('XYZ', self._direction.custom.boxes):
                box.setObjectName(f'{shape.value}Second{axis}')
            self._direction.valueChanged.connect(self._emit)
            form.addRow(self.tr(secondLabel), self._direction)
            self._second = None
        self._radius = None
        if hasRadius:
            self._radius = LimitedNumber(self, minimum=0.0, maximum=1e9, value=1.0,
                                         decimals=LENGTH_DECIMALS, unit=unit,
                                         positive=True)
            self._radius.setObjectName(f'{shape.value}Radius')
            self._radius.setAccessibleName(self.tr('Radius'))
            self._radius.valueChanged.connect(self._emit)
            form.addRow(self.tr('Radius'), unit_cell(self._radius, unit, self))
        layout.addLayout(form)

        self._problem = QLabel(self)
        self._problem.setObjectName(f'{shape.value}Problem')
        self._problem.setWordWrap(True)
        self._problem.setProperty('foammeshStatus', 'error')
        self._problem.hide()
        layout.addWidget(self._problem)
        self._loadedNormal = None

    def _vectorRow(self, form: QFormLayout, label: str, prefix: str, unit: str,
                   minimum: float = -1e9):
        row = VectorRow(self, unit=unit, minimum=minimum, maximum=1e9,
                        decimals=LENGTH_DECIMALS, grows=True)
        row.setObjectName(prefix)
        for axis, box in zip('XYZ', row.boxes):
            box.setObjectName(f'{prefix}{axis}')
            box.setAccessibleName(f'{self.tr(label)} {axis}')
        row.valueChanged.connect(self._emit)
        form.addRow(self.tr(label), row)
        return row

    def _emit(self, *_):
        self._showProblem()
        self.changed.emit()

    # values ---------------------------------------------------------------

    def setValues(self, first, second, radius=None) -> None:
        for box, value in zip(self._first.boxes, first):
            self._memory.load(box, value)
        if self._second is not None:
            for box, value in zip(self._second.boxes, second):
                self._memory.load(box, value)
        else:
            texts = tuple(str(value) for value in second)
            try:
                numbers = tuple(float(value) for value in second)
            except (TypeError, ValueError):
                numbers = (0.0, 0.0, 0.0)
            self._loadedNormal = (texts, numbers)
            self._direction.blockSignals(True)
            self._direction.setValue(numbers)
            self._direction.blockSignals(False)
        if self._radius is not None and radius is not None:
            self._memory.load(self._radius, radius)
        self._showProblem()

    def first(self) -> tuple[str, str, str]:
        return tuple(self._memory.text(box) for box in self._first.boxes)

    def second(self) -> tuple[str, str, str]:
        if self._second is not None:
            return tuple(self._memory.text(box) for box in self._second.boxes)
        value = tuple(self._direction.value())
        if self._loadedNormal is not None and value == self._loadedNormal[1]:
            return self._loadedNormal[0]
        return tuple(number_text(v) for v in value)

    def radius(self) -> str | None:
        return None if self._radius is None else self._memory.text(self._radius)

    def vectors(self):
        """The two vectors as floats (metres; the normal as typed).

        Returning ``None`` rather than raising is what the dialog's preview
        already expects of every other shape.
        """
        try:
            return ([float(text) for text in self.first()],
                    [float(text) for text in self.second()])
        except ValueError:
            return None

    def problem(self) -> str:
        """The first rule a value breaks, in words, or ``''``."""
        # Dialog review API parity: the sentences are shape_rules', which
        # geometry.items.create / .patch refuse the same shapes with.
        if self._radius is not None:
            stored = self._memory.clipped(self._radius)
            if stored is not None:
                return shape_rules.radius_problem(stored)
        if self._direction is not None and not self._direction.isValid():
            return shape_rules.NORMAL_ZERO
        if self._second is not None:
            stored = [self._memory.clipped(box) for box in self._second.boxes]
            return shape_rules.span_problem(
                [box.value() for box in self._second.boxes],
                refused=any(s is not None for s in stored))
        return ''

    def problemLabel(self) -> QLabel:
        return self._problem

    def _showProblem(self) -> None:
        text = self.problem()
        self._problem.setText(text)
        self._problem.setVisible(bool(text))
