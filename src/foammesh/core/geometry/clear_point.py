#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""A point of a body that lies clear of the shapes and zones inside it.

DP-7803. A body beside another names its cells by a point inside it:
snappyHexMesh walks from that point to every cell it reaches without crossing
a surface that makes faces, and puts them in the body's cell zone. The point
is mostly the middle of the body, and a porous or rotating zone drawn over
the middle holds it: the walk then stayed in the zone, and the body's own
cell zone was left empty.

The new point is looked for along straight lines from the old one that reach
no wall, so it is in the same space without the body having to be closed.
"""
from __future__ import annotations

import itertools
import math

#: How many points are tried on each line, and how many bends are allowed.
SAMPLES = 24
BENDS = 2
#: The steps along the longest side when the parts of a body are looked for.
GRID = 40

#: Along the axes and the diagonals, a little askew: a line that meets the
#: edge between two triangles exactly can pass between them.
DIRECTIONS = tuple(
    tuple(value / math.hypot(*step) for value in step) for step in (
        tuple(a + b for a, b in zip(step, (.0031, .0047, -.0039)))
        for step in itertools.product((-1, 0, 1), repeat=3) if any(step)))


def inside_point(surface, widest: bool = False):
    """``(point, depth)`` in the closed *surface*, or ``None`` where it holds
    no space. *widest* looks for the deepest of it, not only a sound one.

    DP-8958. Points of its box all miss a thin bent body. From the middle of
    a triangle a line goes to the first wall on either side; halfway there is
    inside, where the surface encloses it. The deepest of some triangles is
    the answer, the largest first.
    """
    import numpy as np
    from vtkmodules.vtkCommonCore import reference, vtkIdList, vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

    from foammesh.core.geometry.facets import facets_only

    corners = _corners(surface)
    if not len(corners):
        return None
    normals = np.cross(corners[:, 1] - corners[:, 0],
                       corners[:, 2] - corners[:, 0])
    areas = np.linalg.norm(normals, axis=1)
    low, high = corners.min(axis=(0, 1)), corners.max(axis=(0, 1))
    reach = 2.0 * float(np.linalg.norm(high - low))
    # Nearer than a file's own rounding a line meets its own triangle.
    least = 1e-7 * reach + 5e-7 * float(np.abs(corners).max())
    locator = vtkStaticCellLocator()
    locator.SetDataSet(facets_only(surface))
    locator.BuildLocator()

    def next_wall(start, direction):
        hits = vtkPoints()
        locator.IntersectWithLine(start, start + direction * reach, 0.0,
                                  hits, vtkIdList())
        away = [math.dist(start, hits.GetPoint(index))
                for index in range(hits.GetNumberOfPoints())]
        return min((value for value in away if value > least), default=None)

    def depth(point) -> float:
        closest, away = [0.0, 0.0, 0.0], reference(0.0)
        locator.FindClosestPoint(point, closest, reference(0), reference(0),
                                 away)
        return math.sqrt(float(away))

    ranked = np.argsort(-areas, kind='stable')
    ranked = ranked[areas[ranked] > 0]
    # Then some of every size as well.
    spread = np.linspace(0, len(ranked) - 1, 512).astype(int)
    every = (np.unique(np.r_[ranked[:512], ranked[spread]])
             if len(ranked) else ranked)
    for tried in (every,) if widest else (ranked[:8], ranked[:64], every):
        candidates = []
        for index in tried:
            centre = corners[index].mean(axis=0)
            normal = normals[index] / areas[index]
            for direction in (normal, -normal):
                away = next_wall(centre, direction)
                if away is not None:
                    candidates.append(centre + direction * away / 2)
        found = [(depth(point), tuple(map(float, point)))
                 for point, inside in zip(candidates, _enclosed(
                     surface, candidates)) if inside]
        found = [item for item in found if item[0] > least / 2]
        if found:
            # The first of equal ones: rounding does not choose.
            most = max(found)[0] * (1 - 1e-6)
            away, point = next(item for item in found if item[0] >= most)
            for _step in range(4 if widest else 0):
                # DP-8967. Halfway to the wall across from the nearest one.
                near = [0.0, 0.0, 0.0]
                locator.FindClosestPoint(point, near, reference(0),
                                         reference(0), reference(0.0))
                over = (np.subtract(point, near)
                        / max(math.dist(point, near), least))
                across = next_wall(np.array(near), over)
                if across is None:
                    break
                centre = np.array(near) + over * across / 2
                if (depth(centre) <= away
                        or not _enclosed(surface, [centre])[0]):
                    break
                away, point = depth(centre), tuple(map(float, centre))
            return point, away
    return None


def _corners(surface):
    """The three corners of every triangle of *surface*."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    cells = surface.GetPolys()
    if surface.GetNumberOfStrips() or (
            cells.GetNumberOfConnectivityIds() != 3 * cells.GetNumberOfCells()):
        triangles = vtkTriangleFilter()
        triangles.SetInputData(surface)
        triangles.PassLinesOff()
        triangles.PassVertsOff()
        triangles.Update()
        surface = triangles.GetOutput()
        cells = surface.GetPolys()
    if not cells.GetNumberOfCells():
        return np.empty((0, 3, 3))
    places = vtk_to_numpy(surface.GetPoints().GetData()).astype(float)
    return places[vtk_to_numpy(cells.GetConnectivityArray()).reshape(-1, 3)]


def _enclosed(surface, points) -> list:
    """Which of *points* the closed *surface* encloses."""
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

    places = vtkPoints()
    places.SetDataTypeToDouble()
    for point in points:
        places.InsertNextPoint(point)
    asked = vtkPolyData()
    asked.SetPoints(places)
    selector = vtkSelectEnclosedPoints()
    selector.SetInputData(asked)
    selector.SetSurfaceData(surface)
    # Of the box: with VTK's own 1e-4 a thin wall can hold nothing.
    selector.SetTolerance(1e-9)
    selector.Update()
    return [bool(selector.IsInside(index)) for index in range(len(points))]


def box_distance(low, high, point) -> float:
    """How far *point* is from the surface of a box; negative inside it."""
    low, high = [min(a, b) for a, b in zip(low, high)], [
        max(a, b) for a, b in zip(low, high)]
    out = [max(a - p, p - b) for a, b, p in zip(low, high, point)]
    if max(out) <= 0:
        return max(out)
    return math.sqrt(sum(max(value, 0.0) ** 2 for value in out))


def sphere_distance(centre, radius, point) -> float:
    return math.dist(centre, point) - float(radius)


def cylinder_distance(point1, point2, radius, point, bore=0.0) -> float:
    """The same for a cylinder; a hollow one's bore is outside it."""
    length = math.dist(point1, point2)
    if not length > 0:
        return math.inf
    axis = [(b - a) / length for a, b in zip(point1, point2)]
    along = sum((p - a) * n for p, a, n in zip(point, point1, axis))
    off = math.sqrt(max(0.0, math.dist(point1, point) ** 2 - along ** 2))
    side = off - float(radius)
    if bore > 0:
        side = max(side, float(bore) - off)
    end = max(-along, along - length)
    if max(side, end) <= 0:
        return max(side, end)
    return math.hypot(max(side, 0.0), max(end, 0.0))


class Solid:
    """A closed surface in one or more pieces: a zone body from a file."""

    def __init__(self, pieces):
        self.pieces = list(pieces)
        self._trees = [_tree(piece) for piece in self.pieces]
        self._distances = [_distance(piece) for piece in self.pieces]
        bounds = [piece.GetBounds() for piece in self.pieces]
        self._reach = 3 * sum(
            max(b[2 * axis + 1] for b in bounds)
            - min(b[2 * axis] for b in bounds) for axis in range(3))

    def __call__(self, point) -> float:
        near = min(distance(point) for distance in self._distances)
        # A line that is not along an axis meets no edge of a box squarely.
        far = [p + self._reach * d for p, d in zip(point, (.531, .673, .515))]
        crossed = sum(len(_hits(tree, point, far)) for tree in self._trees)
        return -near if crossed % 2 else near


def clear_point(point, shapes, walls, room=0.0):
    """``(point, clearance)`` of a place in the space of *point* that lies in
    none of *shapes*, or ``None`` when no such place is found.

    *shapes* are functions that give the distance to a shape, negative inside
    it; *walls* the surfaces (polydata) that bound the body. *point* itself
    is the answer when it is *room* or more clear of every shape.
    """
    point = tuple(float(value) for value in point)

    def clearance(where):
        return min((shape(where) for shape in shapes), default=math.inf)

    own = clearance(point)
    if own > 0 and own >= room:
        return point, own
    trees = [_tree(wall) for wall in walls]
    distances = [_distance(wall) for wall in walls]
    if not trees:
        return (point, own) if own > 0 else None
    bounds = [wall.GetBounds() for wall in walls]
    reach = 2 * math.dist(
        [min(b[2 * axis] for b in bounds) for axis in range(3)],
        [max(b[2 * axis + 1] for b in bounds) for axis in range(3)])
    best = (point, own) if own > 0 else None
    starts = [point]
    for _bend in range(BENDS + 1):
        ends = []
        for start in starts:
            for direction in DIRECTIONS:
                far = [p + reach * d for p, d in zip(start, direction)]
                met = [math.dist(start, hit) for tree in trees
                       for hit in _hits(tree, start, far)]
                if not met:
                    continue            # out through a gap: not known
                length = min(met)
                for index in range(1, SAMPLES):
                    where = tuple(p + length * index / SAMPLES * d
                                  for p, d in zip(start, direction))
                    clear = clearance(where)
                    if clear > 0:
                        clear = min(clear, *(
                            distance(where) for distance in distances))
                        if clear > 0 and (best is None or clear > best[1]):
                            best = where, clear
                ends.append(tuple(p + .9 * length * d
                                  for p, d in zip(start, direction)))
        if best is not None:
            return best
        starts = ends[:len(DIRECTIONS)]
    return best


def other_parts(point, shapes, walls, room=0.0) -> list:
    """One point in each part of the body that *shapes* cut off from *point*.

    A filter over the whole section of a duct leaves two spaces, and the walk
    from one point reaches one of them. The space of *point* is filled on a
    grid of :data:`GRID` steps, first with the walls alone and then with the
    shapes as well. A step nearer to a wall than half its own diagonal is
    never entered, so the fill cannot pass a wall; a passage narrower than
    that may be answered twice, which names the same cells again.
    """
    import numpy as np
    from scipy import ndimage

    if not shapes or not walls:
        return []
    bounds = np.array([wall.GetBounds() for wall in walls])
    low, high = bounds[:, 0::2].min(axis=0), bounds[:, 1::2].max(axis=0)
    if not all(a < value < b for a, value, b in zip(low, point, high)):
        return []
    step = float((high - low).max()) / GRID
    counts = np.maximum(np.ceil((high - low) / step).astype(int), 1)
    centres = [a + step * (np.arange(n) + .5) for a, n in zip(low, counts)]
    where = np.stack(np.meshgrid(*centres, indexing='ij'), axis=-1)
    clear = step * math.sqrt(3) / 2
    free = np.full(tuple(counts), np.inf)
    for wall in walls:
        free = np.minimum(free, _distances(wall, where))
    body, _count = ndimage.label(free > clear)
    start = _nearest(body, where, point, clear)
    if start is None:
        return []
    inside = body == body[start]
    around = np.full(tuple(counts), np.inf)
    for index in zip(*np.nonzero(inside)):
        around[index] = min(shape(tuple(map(float, where[index])))
                            for shape in shapes)
    parts, count = ndimage.label(inside & (around > clear))
    held = _nearest(parts, where, point, 2 * clear)
    found = []
    for part in range(1, count + 1):
        if held is not None and parts[held] == part:
            continue
        space = np.where(parts == part, np.minimum(free, around), -1.0)
        best = np.unravel_index(int(space.argmax()), space.shape)
        if space[best] >= room:
            found.append(tuple(map(float, where[best])))
    return found


def _nearest(labels, where, point, reach):
    """The index of the labelled step nearest to *point*, within *reach*."""
    import numpy as np

    away = np.linalg.norm(where - np.asarray(point, float), axis=-1)
    away = np.where(labels > 0, away, np.inf)
    index = np.unravel_index(int(away.argmin()), away.shape)
    return index if away[index] <= reach else None


def _distances(polydata, where):
    """How far each of the points *where* is from *polydata*."""
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkDoubleArray

    from foammesh.core.geometry.facets import distance_to

    points = numpy_to_vtk(
        np.ascontiguousarray(where.reshape(-1, 3), dtype=float), deep=True)
    values = vtkDoubleArray()
    distance_to(polydata).EvaluateFunction(points, values)
    return np.abs(vtk_to_numpy(values)).reshape(where.shape[:-1])


def wall_of(triangles, coordinates):
    """``(polydata, distance)`` of a surface given as its triangles."""
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    points, cells = vtkPoints(), vtkCellArray()
    points.SetDataTypeToDouble()
    for place in coordinates:
        points.InsertNextPoint(place)
    for triangle in triangles:
        cells.InsertNextCell(3, list(triangle))
    polydata = vtkPolyData()
    polydata.SetPoints(points)
    polydata.SetPolys(cells)
    return polydata, _distance(polydata)


def _tree(polydata):
    from vtkmodules.vtkFiltersGeneral import vtkOBBTree

    tree = vtkOBBTree()
    tree.SetDataSet(polydata)
    tree.BuildLocator()
    return tree


def _hits(tree, start, end) -> list:
    from vtkmodules.vtkCommonCore import vtkPoints

    points = vtkPoints()
    tree.IntersectWithLine(list(start), list(end), points, None)
    return [points.GetPoint(index)
            for index in range(points.GetNumberOfPoints())]


def _distance(polydata):
    from foammesh.core.geometry.facets import distance_to

    measured = distance_to(polydata)
    return lambda point: abs(float(measured.EvaluateFunction(tuple(point))))
