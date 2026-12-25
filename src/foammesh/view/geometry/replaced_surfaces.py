"""DP-8344: the imported surfaces a geometry build took off the model.

The model a build step left is drawn over the imported surfaces. A hole that
was filled, or the corner a fillet cut away, was still seen: the imported
surface stood there until there was a mesh.
"""
from __future__ import annotations

import math

#: How far from the model a point of a surface may be, as a part of the
#: model's diagonal.
NEAR = 2e-3
#: A round edge is drawn as chords, and the model has fewer of them than the
#: import: how far a corner of a surface may be, as a part of its own size.
NEAR_EDGE = 2e-2
#: The same for the middle of a round surface, as a part of the shortest side
#: of the model's triangle there.
NEAR_ROUND = 0.12
#: No more triangles of one surface are looked at.
SAMPLES = 400


def _corners(data, index) -> list:
    points = data.GetCell(index).GetPoints()
    return [points.GetPoint(i) for i in range(points.GetNumberOfPoints())]


def _normal(corners) -> tuple:
    a, b, c = corners[:3]
    u, v = [[q[i] - a[i] for i in range(3)] for q in (b, c)]
    n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2],
         u[0] * v[1] - u[1] * v[0])
    size = math.hypot(*n)
    return tuple(x / size for x in n) if size else (0., 0., 0.)


def _along(one, other) -> float:
    return abs(sum(a * b for a, b in zip(one, other)))


def off_the_model(model, surfaces: dict) -> set:
    """The ids of *surfaces* (id -> polydata) that are not wholly on the
    faces of *model*, the polydata of the entities as they are drawn."""
    from vtkmodules.vtkCommonCore import mutable
    from vtkmodules.vtkCommonDataModel import vtkCellLocator, vtkPolyData

    if model is None or not model.GetNumberOfPolys():
        return set()
    faces = vtkPolyData()                    # its curves are left out
    faces.SetPoints(model.GetPoints())
    faces.SetPolys(model.GetPolys())
    locator = vtkCellLocator()
    locator.SetDataSet(faces)
    locator.BuildLocator()
    near = NEAR * faces.GetLength()
    found, cell, sub, apart = [0.0] * 3, mutable(0), mutable(0), mutable(0.0)

    def away(point) -> float:
        locator.FindClosestPoint(point, found, cell, sub, apart)
        return math.sqrt(float(apart))

    def leaves(data) -> bool:
        count = data.GetNumberOfCells() if data is not None else 0
        held = [_corners(data, index) for index
                in range(0, count, max(1, -(-count // SAMPLES)))]
        held = [(corners, _normal(corners)) for corners in held
                if len(corners) > 2]
        held = [row for row in held if any(row[1])]
        flat = all(_along(held[0][1], normal) > .9998 for _c, normal in held)
        edge = max(near, NEAR_EDGE * data.GetLength()) if held else near
        for corners, normal in held:
            middle = tuple(sum(axis) / len(corners) for axis in zip(*corners))
            gap = away(middle)
            if gap > near:
                there = _corners(faces, int(cell))
                if flat or _along(normal, _normal(there)) < .85 \
                        or gap > NEAR_ROUND * min(
                            math.dist(there[i - 1], there[i])
                            for i in range(len(there))):
                    return True
            if any(away(corner) > edge for corner in corners):
                return True
        return False

    return {key for key, data in surfaces.items() if leaves(data)}
