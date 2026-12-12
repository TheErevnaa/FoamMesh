"""The chosen set-up item, drawn over the model (Plan 55 S7, DP-6668).

Geometry → Set-up data… holds numbers: a centre, an axis, a plane, a box. This
draws them where they are, so a wrong axis is seen and not read. A rotating
part is a line through its centre along its axis with an arrow at the end; a
plane is a square with its normal; a point is a cross; bounds are a box.

``shapes`` is the arithmetic (no VTK), ``setupItemActor`` the one actor for
all of it: lines only, in the accent colour, drawn over the surfaces so that
an axis inside a solid is not hidden, never picked, and left out of Fit.
"""
from __future__ import annotations

import math

#: Lengths as fractions of the model's diagonal.
AXIS_HALF, ARROW, CROSS, PLANE_HALF = 0.6, 0.18, 0.03, 0.25
_HEAD = 0.25
_FALLBACK_COLOUR = '#00a6d6'


def _add(point, direction, length) -> tuple:
    return tuple(a + length * b for a, b in zip(point, direction))


def _cross(a, b) -> tuple:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _unit(vector):
    length = math.sqrt(sum(float(part) ** 2 for part in vector))
    return (None if length < 1e-12
            else tuple(float(part) / length for part in vector))


def _sides(direction) -> tuple:
    """Two unit vectors square to *direction* and to each other."""
    first = min(range(3), key=lambda index: abs(direction[index]))
    side = _unit(_cross(direction, tuple(
        1.0 if index == first else 0.0 for index in range(3))))
    return side, _cross(direction, side)


def _arrow(start, direction, length) -> list:
    tip = _add(start, direction, length)
    back = _add(tip, direction, -_HEAD * length)
    return [(start, tip)] + [
        (tip, _add(back, side, sign * 0.4 * _HEAD * length))
        for side in _sides(direction) for sign in (1, -1)]


def _box(low, high) -> list:
    corners = [(x, y, z) for x in (low[0], high[0])
               for y in (low[1], high[1]) for z in (low[2], high[2])]
    # Two corners one bit apart are the ends of an edge.
    return [(corners[a], corners[a | bit]) for bit in (1, 2, 4)
            for a in range(8) if not a & bit]


def shapes(section: str, fields, bounds=None) -> list:
    """``[(start, end)]``, the lines that show one item.

    *fields* are rows of ``setup.items.list`` (``key``, ``kind``, ``value``);
    *bounds* is the model's ``(x0, y0, z0, x1, y1, z1)``.
    """
    held = [(row['kind'], row.get('value')) for row in fields
            if row.get('value') is not None]
    if bounds is None:
        bounds = (0.0, 0.0, 0.0, 1.0, 1.0, 1.0)
    span = math.dist(bounds[:3], bounds[3:]) or 1.0
    points = [tuple(value) for kind, value in held if kind == 'point']
    anchor = points[0] if points else tuple(
        (low + high) / 2 for low, high in zip(bounds[:3], bounds[3:]))
    lines = []
    for point in points:
        for step in ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)):
            lines.append((_add(point, step, -CROSS * span),
                          _add(point, step, CROSS * span)))
    for kind, value in held:
        if kind == 'box':
            lines += _box(value['min'], value['max'])
        direction = (_unit(value) if kind in ('direction', 'normal')
                     else None)
        if direction is None:
            continue
        if section == 'rotatingParts':
            lines.append((_add(anchor, direction, -AXIS_HALF * span), anchor))
            lines += _arrow(anchor, direction, AXIS_HALF * span)
            continue
        lines += _arrow(anchor, direction, ARROW * span)
        if kind == 'normal' and section in ('symmetry', 'datums'):
            one, two = _sides(direction)
            half = PLANE_HALF * span
            ring = [_add(_add(anchor, one, a * half), two, b * half)
                    for a, b in ((1, 1), (1, -1), (-1, -1), (-1, 1))]
            lines += list(zip(ring, ring[1:] + ring[:1]))
    return lines


def setupItemActor(lines, colour: str | None = None):             # noqa: N802
    """One actor for *lines* (:func:`shapes`), or ``None`` for none."""
    if not lines:
        return None
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
    from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

    from foammesh.rendering.farfield_actor import _token
    from foammesh.view.theming.vtk_theme import rgb

    points, cells = vtkPoints(), vtkCellArray()
    points.SetDataTypeToDouble()
    for start, end in lines:
        cells.InsertNextCell(2)
        cells.InsertCellPoint(points.InsertNextPoint(*start))
        cells.InsertCellPoint(points.InsertNextPoint(*end))
    data = vtkPolyData()
    data.SetPoints(points)
    data.SetLines(cells)
    mapper = vtkPolyDataMapper()
    mapper.SetInputData(data)
    # Drawn over the surfaces: the axis of a part is inside its solid.
    mapper.SetResolveCoincidentTopologyToPolygonOffset()
    mapper.SetRelativeCoincidentTopologyLineOffsetParameters(0, -66000)
    actor = vtkActor()
    actor.SetMapper(mapper)
    prop = actor.GetProperty()
    prop.SetColor(*rgb(colour or _token('accent.default', _FALLBACK_COLOUR)))
    prop.SetLineWidth(2.5)
    prop.SetLighting(False)
    actor.PickableOff()
    actor.UseBoundsOff()
    actor.SetObjectName('setupItem')
    return actor


__all__ = ('shapes', 'setupItemActor')
