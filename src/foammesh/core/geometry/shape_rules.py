"""The rules a volume or open surface's numbers must keep, in words.

Dialog review 2026-12-04 (API parity). The Add/Edit Volume dialog
(``view/geometry/volume_dialog.py``) and its plane / disk / plate page
(``view/geometry/open_surface_page.py``) say under the fields which rule a
value breaks and keep OK grey on it. ``geometry.items.create`` / ``.patch``
(and ``geometry.primitive.create``, which builds the same rows) checked only
bindings and roles, so the same bad shape was saved through the local API.
Both now ask this module, so a client reads the sentence a person reads.

No Qt here: the dialogs and the facade both import it.
"""
from __future__ import annotations

from typing import Sequence

#: The least length the dialogs tell from zero (``limited_inputs.TINY``).
TINY = 1e-12

#: Shapes whose numbers are judged (a triSurfaceMesh row has none).
CLOSED_SHAPES = ('hex', 'hex6', 'sphere', 'cylinder')
OPEN_SHAPES = ('plane', 'disk', 'plate')
JUDGED_SHAPES = CLOSED_SHAPES + OPEN_SHAPES

HEX_ORDER = 'Maximum must be above minimum on {0}.'
RADIUS_ABOVE_ZERO = 'Radius must be above 0 (the stored value is {0}).'
OUTER_RADIUS_ABOVE_ZERO = ('Outer radius must be above 0 (the stored value '
                           'is {0}).')
AXIS_POINTS_SAME = ('Axis point 1 and axis point 2 are the same point; the '
                    'axis needs two different points.')
INNER_NEGATIVE = 'Inner radius cannot be negative.'
INNER_NOT_INSIDE = 'Inner radius must be smaller than the outer radius.'
NORMAL_ZERO = 'Normal cannot be 0, 0, 0.'
SPAN_RULE = 'Span needs two positive entries and one zero.'


def _floats(values) -> tuple:
    return tuple(float(v) for v in values)


def hex_problem(low: Sequence[float], high: Sequence[float]) -> str:
    """A box needs its maximum above its minimum on every axis."""
    axes = [axis for axis, a, b in zip('XYZ', _floats(low), _floats(high))
            if not a < b]
    return HEX_ORDER.format(', '.join(axes)) if axes else ''


def radius_problem(stored, *, outer: bool = False) -> str:
    """The sentence for a radius that is not above 0.

    *stored* is the value as stored (or sent), shown in the sentence.
    """
    return (OUTER_RADIUS_ABOVE_ZERO if outer else RADIUS_ABOVE_ZERO).format(
        stored)


def axis_points_problem(first: Sequence[float], second: Sequence[float]) -> str:
    """A cylinder's axis needs two different points."""
    if all(abs(a - b) < TINY for a, b in zip(_floats(first), _floats(second))):
        return AXIS_POINTS_SAME
    return ''


def annulus_problem(inner: float, outer: float) -> str:
    """The bore (Inner radius) is 0, or inside the outer radius."""
    inner, outer = float(inner), float(outer)
    if inner < 0:
        return INNER_NEGATIVE
    if inner > 0 and inner >= outer:
        return INNER_NOT_INSIDE
    return ''


def normal_problem(normal: Sequence[float]) -> str:
    """A plane's or disk's normal cannot be 0, 0, 0."""
    if all(abs(v) < TINY for v in _floats(normal)):
        return NORMAL_ZERO
    return ''


def span_problem(span: Sequence[float], *, refused: bool = False) -> str:
    """A plate's span: two positive entries and exactly one zero.

    ``refused`` is the dialog's own say that a stored entry could not be
    shown (a negative one); the API passes the numbers and a negative entry
    is refused here.
    """
    values = _floats(span)
    zeros = sum(1 for v in values if abs(v) < TINY)
    if refused or any(v < 0 for v in values) or zeros != 1:
        return SPAN_RULE
    return ''


def _number_text(value) -> str:
    return '%.12g' % float(value)


def shape_problem(shape: str, point1: Sequence[float], point2: Sequence[float],
                  radius=None, inner_radius=None) -> str:
    """The first rule a stored row breaks, in the dialog's words, or ``''``.

    ``point1`` / ``point2`` are the row's two vectors as the store keeps
    them: the box corners, the sphere centre (``point1``), the cylinder's
    axis points, the plane's point and normal, the disk's origin and normal,
    the plate's origin and span. Rules are taken in the dialog's order.
    """
    shape = str(getattr(shape, 'value', shape) or '')
    if shape in ('hex', 'hex6'):
        return hex_problem(point1, point2)
    if shape == 'sphere':
        if radius is not None and not float(radius) > 0:
            return radius_problem(_number_text(radius))
        return ''
    if shape == 'cylinder':
        outer = float(radius) if radius is not None else 1.0
        if not outer > 0:
            return radius_problem(_number_text(radius), outer=True)
        return (axis_points_problem(point1, point2)
                or annulus_problem(inner_radius or 0.0, outer))
    if shape == 'disk':
        if radius is not None and not float(radius) > 0:
            return radius_problem(_number_text(radius))
        return normal_problem(point2)
    if shape == 'plane':
        return normal_problem(point2)
    if shape == 'plate':
        return span_problem(point2)
    return ''
