"""Transport-neutral authored extrusion options shared by UI and writers."""
from dataclasses import dataclass
from enum import Enum


class ExtrudeModel(Enum):
    PLANE = 'plane'
    WEDGE = 'wedge'


@dataclass
class ExtrudeOptions:
    model: ExtrudeModel
    thickness: str | None = None
    point: list | None = None
    axis: list | None = None
    angle: str | None = None


#: Dialog review API parity. What the Export 2D wedge dialog says under its
#: Direction field (``DirectionPicker.problem``) for an axis of 0, 0, 0; the
#: ``case.export.authored`` route refuses the same axis with it.
WEDGE_AXIS_ZERO = 'A direction cannot be 0, 0, 0.'


def wedge_axis_problem(axis) -> str:
    """The wedge dialog's sentence for a zero axis, or ``''``."""
    if axis is None:
        return ''
    try:
        values = [float(v) for v in axis]
    except (TypeError, ValueError):
        return ''
    return WEDGE_AXIS_ZERO if all(abs(v) < 1e-12 for v in values) else ''
