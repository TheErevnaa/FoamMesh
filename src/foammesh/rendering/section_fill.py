"""A closed surface's cross-section on a plane, filled.

Plan 36 RP9. While a region's seed is placed on a section plane, the space
the seed will mesh (RP6's region volume) is shown on the cut as a solid
shape: on the annulus with a Z-normal section, a filled ring. A translucent
volume seen edge-on says nothing about depth; the filled section says exactly
which part of the plane the space occupies, so the seed can be dropped into
it by eye.

DP-8730. The section is made from the edges of the surface that cross the
plane: a point of the surface is on one side of the plane or on the other,
never on it, so a closed surface gives closed loops wherever the plane is --
through its points, along its edges or along a face. Points at the same place
are one point: a surface whose points were split along sharp edges
(``vtkPolyDataNormals``' default) is closed all the same. The loops are filled
by ``vtkContourTriangulator``, which also takes a loop inside a loop as a
hole; it gives up on points that nearly coincide, so those are thinned out,
the area it filled is checked, and what it did not fill is filled in strips.

`SectionFill` is the hook the region-volume actor calls: one per surface,
told where the plane is (`setPlane`) and when it goes away (`clear`).

Plan 37 UF6 (DP-1037). The section tool caps what it clips when there are no
cells to cut: a boundary-only mesh preview and imported geometry. A cap is a
claim about the inside of a body, so `sectionCap` draws one only from loops
it has checked are closed -- an even number of segments at every point of the
cut -- and says why when it will not: an open sheet or a non-manifold
crossing gets no cap rather than a triangulated guess. Holes and separate
bodies come out as the loops say (a ring stays a ring, two bodies stay two);
the cap is trimmed by the other planes that are cutting, is never pickable,
and is labelled approximate when the surface was decimated.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from foammesh.core.section.notices import (
    CAP_APPROXIMATE, CAP_CLOSED, CAP_MISSED, CAP_OPEN)

__all__ = ['CAP_APPROXIMATE', 'CAP_CLOSED', 'CAP_MISSED', 'CAP_OPEN',
           'CapResult', 'FILL_OPACITY', 'SectionFill', 'fillArea',
           'sectionCap', 'sectionFill']

#: The fill is drawn nearly opaque: it is a cut face, not a volume.
FILL_OPACITY = 0.85


def sectionFill(surface, origin, normal):
    """The filled section of closed *surface* on the plane, as triangles.

    An empty ``vtkPolyData`` when the plane misses the surface.
    """
    return sectionCap(surface, origin, normal, approximate=True).polyData


#: Points of a surface that does not close are taken as one when they are
#: closer than this fraction of the diagonal: the rounding of a file's numbers.
_MERGE = 1e-6
#: Points of a loop closer than this fraction of the loop's size are one to
#: the fill.
_THIN = 1e-6
#: On a decimated surface, loose ends closer than this fraction of the
#: diagonal are joined: patches decimated one by one no longer meet exactly.
_GAP = 1e-3


@dataclass
class CapResult:
    """A cap, or the reason there is none."""
    #: ``CAP_CLOSED``, ``CAP_APPROXIMATE``, ``CAP_OPEN`` or ``CAP_MISSED``.
    status: str
    #: The filled triangles (empty unless the status is closed/approximate).
    polyData: object
    #: How many closed loops the cut made.
    loops: int = 0


def _empty():
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    return vtkPolyData()


def capArea(caps) -> float:
    """The area of these caps together."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    area = 0.0
    for cap in caps:
        polys = cap.polyData.GetPolys()
        if not polys.GetNumberOfCells():
            continue
        points = vtk_to_numpy(cap.polyData.GetPoints().GetData())
        start = vtk_to_numpy(polys.GetOffsetsArray())[:-1]
        size = np.diff(vtk_to_numpy(polys.GetOffsetsArray()))
        ids = vtk_to_numpy(polys.GetConnectivityArray())
        for corner in range(1, int(size.max()) - 1):
            has = start[size > corner + 1]
            a, b, c = (points[ids[has + i]].astype(float)
                       for i in (0, corner, corner + 1))
            area += float(np.linalg.norm(
                np.cross(b - a, c - a), axis=1).sum()) / 2.0
    return area


def _triangles(surface):
    """The corners of the surface's triangles (n, 3) and all its points."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    if surface.GetStrips().GetNumberOfCells():
        split = vtkTriangleFilter()
        split.PassLinesOff()
        split.PassVertsOff()
        split.SetInputData(surface)
        split.Update()
        surface = split.GetOutput()
    polys = surface.GetPolys()
    if not polys.GetNumberOfCells():
        return np.zeros((0, 3), dtype=np.int64), np.zeros((0, 3))
    ids = vtk_to_numpy(polys.GetConnectivityArray())
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    points = vtk_to_numpy(surface.GetPoints().GetData())
    size = np.diff(offsets)
    if (size == 3).all():
        return ids.reshape(-1, 3), points
    # DP-8698. A face of a mesh as a fan from its first point: every side of
    # it stays the side of one triangle, however flat the face or a corner is.
    start = offsets[:-1]
    fans = [np.stack([ids[start[size > corner + 1] + k]
                      for k in (0, corner, corner + 1)], axis=1)
            for corner in range(1, int(size.max()) - 1)]
    return np.concatenate(fans or [np.zeros((0, 3), np.int64)]), points


def _nearlyOne(points, gap):
    """For each point the number of the point it is one with, and those."""
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints
    from vtkmodules.vtkCommonDataModel import (
        vtkPolyData, vtkStaticPointLocator)

    where = vtkPoints()
    where.SetData(numpy_to_vtk(np.ascontiguousarray(points), deep=True))
    data = vtkPolyData()
    data.SetPoints(where)
    locator = vtkStaticPointLocator()
    locator.SetDataSet(data)
    locator.BuildLocator()
    one, near = np.full(len(points), -1), vtkIdList()
    kept = []
    for index, point in enumerate(points):
        if one[index] >= 0:
            continue
        locator.FindPointsWithinRadius(gap, point, near)
        for k in range(near.GetNumberOfIds()):
            if one[near.GetId(k)] < 0:
                one[near.GetId(k)] = len(kept)
        one[index] = len(kept)
        kept.append(point)
    return one, np.array(kept)


def _uniqueRows(rows, count):
    """``np.unique`` of the rows of numbers below *count*, with the index and
    the inverse. DP-8632: as one number a row they are sorted far faster."""
    import numpy as np

    if count ** rows.shape[1] >= 2 ** 63:
        return np.unique(rows, axis=0, return_index=True, return_inverse=True)
    one = np.zeros(len(rows), dtype=np.int64)
    for column in rows.T:
        one = one * count + column
    _, first, same = np.unique(one, return_index=True, return_inverse=True)
    return rows[first], first, same


def _crossing(corners, points, origin, normal, side, merge):
    """The cut as ``(points, segments)``: one point for each edge that has
    its ends on two sides of the plane, one segment for each triangle.

    A point on the plane counts as on its *side* (1 or -1), so the cut is the
    one a hair to the other side. *merge* > 0 takes points that near as one.
    """
    import numpy as np

    used, corners = np.unique(corners, return_inverse=True)
    corners = corners.reshape(-1, 3)
    where = points[used].astype(float)
    if merge:
        one, where = _nearlyOne(where, merge)
    else:
        where, one = np.unique(where + 0.0, axis=0, return_inverse=True)
    corners = one.reshape(-1)[corners]
    corners = corners[(corners[:, 0] != corners[:, 1])
                      & (corners[:, 1] != corners[:, 2])
                      & (corners[:, 2] != corners[:, 0])]
    # A face that is there twice: the wall two bodies share when the two are
    # turned against each other (no wall of the pair), else one face.
    turn = np.argsort(corners, axis=1)
    odd = ((turn[:, 1] - turn[:, 0]) % 3 == 1)
    _, first, same = _uniqueRows(np.sort(corners, axis=1), len(where))
    net = np.bincount(same.reshape(-1), np.where(odd, 1.0, -1.0),
                      minlength=len(first))
    corners = corners[first[net != 0]]

    distance = (where - origin) @ normal
    distance[abs(distance) <= _held(points, where)] = 0.0
    above = distance > 0 if side < 0 else distance >= 0
    count = above[corners].sum(axis=1)
    corners = corners[(count == 1) | (count == 2)]
    # The corner alone on its side; the two edges from it cross the plane.
    high = above[corners]
    alone = np.argmax(high == (high.sum(axis=1) == 1)[:, None], axis=1)
    row = np.arange(len(corners))
    ends = np.stack([np.stack([corners[row, alone],
                               corners[row, (alone + k) % 3]], axis=1)
                     for k in (1, 2)], axis=1).reshape(-1, 2)
    edges, _, segments = _uniqueRows(np.sort(ends, axis=1), len(where))
    a, b = edges[:, 0], edges[:, 1]
    part = distance[a] / np.where(len(edges), distance[a] - distance[b], 1.0)
    cut = where[a] + part[:, None] * (where[b] - where[a])
    return cut, segments.reshape(-1, 2)


def _held(points, where):
    """How near the plane a point is on it: what the coordinates can hold."""
    import numpy as np

    if not len(where):
        return 0.0
    kind = points.dtype if points.dtype.kind == 'f' else np.dtype(float)
    return (4 * float(np.finfo(kind).eps) * float(abs(where).max())
            + 1e-7 * float(np.linalg.norm(np.ptp(where, axis=0))))


def _joinLooseEnds(points, segments, gap):
    """Join the ends of open lines pairwise, nearest first, when closer than
    *gap*."""
    import numpy as np

    degree = np.bincount(segments.ravel(), minlength=len(points))
    ends = np.flatnonzero(degree % 2)
    if len(ends) < 2:
        return segments
    where = points[ends]
    distance = np.linalg.norm(where[:, None, :] - where[None, :, :], axis=2)
    np.fill_diagonal(distance, np.inf)
    flat = np.argsort(distance, axis=None)
    rows, cols = np.unravel_index(flat, distance.shape)
    used = set()
    added = []
    for i, j in zip(rows, cols):
        if distance[i, j] > gap:
            break
        if i >= j or i in used or j in used:
            continue
        used.update((int(i), int(j)))
        added.append((ends[i], ends[j]))
    if not added:
        return segments
    return np.concatenate([segments, np.array(added, dtype=np.int64)])


def _corners(loop, least):
    """The points of a closed *loop* without those that nearly coincide with
    another or lie on the line between others, by *least*."""
    kept, last, reach = [loop[0]], None, 0.0
    low = high = heading = 0.0
    for point in loop[1:] + loop[:1]:
        while True:
            x, y = point[0] - kept[-1][0], point[1] - kept[-1][1]
            far = math.hypot(x, y)
            if last is None:
                if far <= least:
                    break
                heading, spread = math.atan2(y, x), math.asin(least / far)
                low, high, last, reach = -spread, spread, point, far
                break
            turn = math.remainder(math.atan2(y, x) - heading, 2 * math.pi)
            if far < reach - least or not low <= turn <= high:
                kept.append(last)               # a corner; on from there
                last = None
                continue
            spread = math.asin(min(1.0, least / far))
            low, high = max(low, turn - spread), min(high, turn + spread)
            if far >= reach:
                last, reach = point, far
            break
    if last is not None and math.dist(last, kept[0]) > least:
        kept.append(last)
    return kept


def _plainCorners(loop, least):
    """What `_corners` keeps of an ordinary *loop*, or ``None``.

    DP-8632: `_corners` walks from point to point, 0.1 s for the 900 holes of
    a plate. In an ordinary loop each point is a clear corner or lies alone on
    the line between two of them, as where a side crosses a diagonal.
    """
    import numpy as np

    def off(point, start, end):
        """How far *point* is from the line, times its length, and that."""
        a, b = point - start, end - start
        return (abs(a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]),
                np.hypot(b[:, 0], b[:, 1]))

    before, after = np.roll(loop, 1, axis=0), np.roll(loop, -1, axis=0)
    away, span = off(loop, before, after)
    corner = away > 2 * least * span
    alone = ~corner
    step = np.hypot(*(loop - before).T)
    if (not corner[0] or (step <= 2 * least).any()
            or (alone & np.roll(alone, 1)).any()
            or (alone & ((away > 0.5 * least * span)
                         | (span <= np.maximum(step, np.roll(step, -1))))
                ).any()):
        return None
    # Each corner as it is seen from the one before it.
    away, span = off(loop, np.where(np.roll(alone, 1)[:, None],
                                    np.roll(loop, 2, axis=0), before), after)
    if (away <= 2 * least * span)[corner].any():
        return None
    return loop[corner]


def _loops(flat, segments):
    """The closed loops of the cut as arrays of points in the plane, points
    that nearly coincide or lie on a line taken out; loops around
    nothing are left out."""
    import numpy as np

    at = [[] for _ in range(len(flat))]
    for index, (a, b) in enumerate(segments.tolist()):
        at[a].append((index, b))
        at[b].append((index, a))
    used = bytearray(len(segments))
    loops = []
    for start in range(len(flat)):
        while True:
            chain, here = [], start
            while True:
                while at[here] and used[at[here][-1][0]]:
                    at[here].pop()
                if not at[here]:
                    break
                index, here = at[here].pop()
                used[index] = 1
                chain.append(here)
                if here == start:
                    break
            if not chain:
                break
            loop = flat[chain]
            least = _THIN * float(np.linalg.norm(np.ptp(loop, axis=0)))
            # From a corner, so that the start is not a point of a line.
            first = int(np.argmax(loop[:, 0] + 1e-3 * loop[:, 1]))
            loop = np.roll(loop, -first, axis=0)
            thin = _plainCorners(loop, least)
            if thin is None:
                thin = _corners(loop.tolist(), least)
            if len(thin) > 2:
                loops.append(np.array(thin))
    return loops


def _strips(loops):
    """What the loops enclose, a loop in a loop as a hole, as strips across:
    their corners (n, 4, 2) and their area; ``None`` when loops cross
    each other."""
    import numpy as np

    a = np.concatenate(loops)
    b = np.concatenate([np.roll(loop, -1, axis=0) for loop in loops])
    levels = [np.unique(a[:, k]) for k in (0, 1)]
    # Across the direction that takes the fewer pieces.
    ranges = [[np.searchsorted(levels[k], f(a[:, k], b[:, k]))
               for f in (np.minimum, np.maximum)] for k in (0, 1)]
    up = int((ranges[1][1] - ranges[1][0]).sum()
             <= (ranges[0][1] - ranges[0][0]).sum())
    level, (low, high) = levels[up], ranges[up]
    count = high - low
    edge = np.repeat(np.arange(len(a)), count)
    strip = (np.arange(len(edge)) - np.repeat(np.cumsum(count) - count, count)
             + low[edge])

    def across(at):
        rise = b[edge, up] - a[edge, up]
        return a[edge, 1 - up] + (level[at] - a[edge, up]) / rise * (
            b[edge, 1 - up] - a[edge, 1 - up])

    bottom, top = across(strip), across(strip + 1)
    # A line along a level that another one runs through.
    along = np.flatnonzero(low == high)
    through = strip + 1 < high[edge]
    places = np.sort(4.0 * (strip[through] + 1) + top[through])
    sides = np.sort([a[along, 1 - up], b[along, 1 - up]], axis=0)
    if (np.searchsorted(places, 4.0 * low[along] + sides[0] + 1e-5)
            < np.searchsorted(places, 4.0 * low[along] + sides[1] - 1e-5)
            ).any():
        return None
    order = np.lexsort((bottom + top, strip))
    strip, bottom, top = strip[order], bottom[order], top[order]
    crossed = (strip[1:] == strip[:-1]) & (
        np.minimum(bottom[1:] - bottom[:-1], top[1:] - top[:-1]) < -1e-5)
    if crossed.any():
        return None
    left, right = slice(0, None, 2), slice(1, None, 2)
    lower, upper = level[strip[left]], level[strip[left] + 1]
    area = float((((bottom[right] - bottom[left])
                   + (top[right] - top[left])) * (upper - lower)).sum()) / 2.0
    corners = np.stack([
        np.stack([bottom[left], lower], axis=1),
        np.stack([bottom[right], lower], axis=1),
        np.stack([top[right], upper], axis=1),
        np.stack([top[left], upper], axis=1)], axis=1)
    return corners if up else corners[..., ::-1], area


def _polygons(points, cells, lines=False):
    """A ``vtkPolyData`` of *points* and *cells* (n, corners)."""
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    where = vtkPoints()
    where.SetData(numpy_to_vtk(np.ascontiguousarray(points, float), deep=True))
    array = vtkCellArray()
    array.SetData(
        numpy_to_vtkIdTypeArray(np.arange(
            len(cells) + 1, dtype=np.int64) * cells.shape[1], deep=True),
        numpy_to_vtkIdTypeArray(
            np.ascontiguousarray(cells, np.int64).ravel(), deep=True))
    data = vtkPolyData()
    data.SetPoints(where)
    (data.SetLines if lines else data.SetPolys)(array)
    return data


#: DP-8726. ``vtkContourTriangulator`` joins every hole to the rim, and its
#: time grows far faster than the section: 200 holes 0.3 s, a rim of 20,000
#: points 0.9 s, and the 900 holes of a perforated plate (64,804 points) had
#: not ended after minutes, in the window's own thread. Above either number
#: the strips, which are the same section to the eye, are drawn (0.3 s).
_JOINED_LOOPS = 200
_JOINED_POINTS = 10_000


def _filled(loops):
    """The inside of the *loops* as ``(points, cells)`` in the plane, or
    ``None`` when they cross each other."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersGeneral import vtkContourTriangulator

    strips = _strips(loops)
    if strips is None:
        return None
    corners, area = strips
    if len(loops) > _JOINED_LOOPS \
            or sum(map(len, loops)) > _JOINED_POINTS:
        return _quads(corners)
    points = np.concatenate(loops)
    after, start = [], 0
    for loop in loops:
        after.append(start + (np.arange(len(loop)) + 1) % len(loop))
        start += len(loop)
    lines = np.stack([np.arange(start), np.concatenate(after)], axis=1)
    fill = vtkContourTriangulator()
    fill.SetInputData(_polygons(
        np.column_stack([points, np.zeros(len(points))]), lines, True))
    fill.TriangulationErrorDisplayOff()
    fill.Update()
    done = fill.GetOutput()
    if not fill.GetTriangulationError() and done.GetNumberOfPolys() \
            and math.isclose(capArea([CapResult(CAP_CLOSED, done)]), area,
                             rel_tol=1e-4):
        cells = vtk_to_numpy(done.GetPolys().GetConnectivityArray())
        return (vtk_to_numpy(done.GetPoints().GetData())[:, :2].astype(float),
                cells.reshape(-1, 3))
    return _quads(corners)


def _quads(corners):
    """The strips as triangles."""
    import numpy as np

    first = 4 * np.arange(len(corners))[:, None]
    return corners.reshape(-1, 2), np.concatenate(
        [first + (0, 1, 2), first + (0, 2, 3)])


def sectionCap(surface, origin, normal, trims=(), approximate=False):
    """The cap of *surface* on the plane, drawn only from closed loops.

    *trims* are the other planes cutting (``vtkPlane``; the kept side is the
    side their normal points to, as every clip in the viewport keeps). With
    *approximate* (a decimated surface) loose ends a hair apart are joined,
    and a cap that is drawn says it is approximate.
    """
    import numpy as np
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersCore import vtkClipPolyData

    if surface is None or not surface.GetNumberOfCells():
        return CapResult(CAP_MISSED, _empty())
    bounds = surface.GetBounds()
    diagonal = float(np.linalg.norm(np.array(bounds[1::2])
                                    - np.array(bounds[0::2]))) or 1.0
    middle = np.add(bounds[0::2], bounds[1::2]) / 2.0
    normal = np.array(normal, float) / (np.linalg.norm(normal) or 1.0)
    if abs(np.dot(np.subtract(middle, origin), normal)) > 0.51 * diagonal:
        return CapResult(CAP_MISSED, _empty())          # nowhere near it

    # On the plane, near the middle of the model.
    origin = middle - np.dot(np.subtract(middle, origin), normal) * normal
    triangles, points = _triangles(surface)
    distance = (points - origin) @ normal
    near = _held(points, points) + _MERGE * diagonal
    triangles = triangles[
        (distance <= near)[triangles].any(axis=1)
        & (distance >= -near)[triangles].any(axis=1)]
    if not len(triangles):
        return CapResult(CAP_MISSED, _empty())

    # A plane along a face: the side the plane keeps, or the other one when
    # the body only touches the plane from there.
    for side in (-1, 1):
        for merge in (0.0, _MERGE * diagonal):
            cut, segments = _crossing(triangles, points, origin, normal, side,
                                      merge)
            if not (np.bincount(segments.ravel()) % 2).any():
                break
        if len(segments):
            break
    if not len(segments):
        return CapResult(CAP_MISSED, _empty())
    if approximate:
        segments = _joinLooseEnds(cut, segments, _GAP * diagonal)
    if (np.bincount(segments.ravel()) % 2).any():
        return CapResult(CAP_OPEN, _empty())

    # In the plane, the cut about as large as 1, whatever the model's size.
    across = np.cross(normal, np.eye(3)[np.argmin(abs(normal))])
    across /= np.linalg.norm(across)
    axes = np.stack([across, np.cross(normal, across)])
    flat = (cut - origin) @ axes.T
    centre = (flat.min(axis=0) + flat.max(axis=0)) / 2.0
    size = float(np.ptp(flat, axis=0).max())
    loops = _loops((flat - centre) / size, segments) if (
        size > _MERGE * diagonal) else []
    if not loops:
        return CapResult(CAP_MISSED, _empty())          # it only touches
    filled = _filled(loops)
    if filled is None:
        return CapResult(CAP_OPEN, _empty())
    where, cells = filled
    data = _polygons(origin + (where * size + centre) @ axes, cells)
    for plane in trims or ():
        clip = vtkClipPolyData()
        clip.SetInputData(data)
        clip.SetClipFunction(plane)
        clip.InsideOutOff()
        clip.Update()
        data = clip.GetOutput()
    result = vtkPolyData()
    result.DeepCopy(data)
    status = CAP_APPROXIMATE if approximate else CAP_CLOSED
    return CapResult(status, result, len(loops))


def fillArea(polyData) -> float:
    """The area a fill covers (0 for an empty one)."""
    if polyData is None or not polyData.GetNumberOfCells():
        return 0.0
    from vtkmodules.vtkFiltersCore import vtkMassProperties

    mass = vtkMassProperties()
    mass.SetInputData(polyData)
    mass.Update()
    return float(mass.GetSurfaceArea())


class SectionFill:
    """One surface's filled section, drawn as an actor that follows a plane.

    The actor takes no pick and never widens a camera fit (DP-695's lesson:
    only handles grab). It is hidden until a plane is given.
    """

    def __init__(self, surface, colour='#3f8ae0', opacity=FILL_OPACITY):
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper
        from foammesh.rendering.render_style import paintInFront
        from foammesh.view.theming.vtk_theme import rgb

        self._surface = surface
        self._plane = None
        self._data = vtkPolyData()
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(self._data)
        # The fill lies on the cut face of the geometry; pulled forward so
        # the two do not fight for the same depth.
        paintInFront(mapper)
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.SetObjectName('sectionFill')
        prop = actor.GetProperty()
        prop.SetColor(*rgb(colour))
        prop.SetOpacity(opacity)
        prop.SetLighting(False)
        actor.PickableOff()
        actor.UseBoundsOff()
        actor.VisibilityOff()
        self._actor = actor

    def actor(self):
        return self._actor

    def polyData(self):
        return self._data

    def plane(self):
        """``(origin, normal)`` the fill was last cut on, or ``None``."""
        return self._plane

    def area(self) -> float:
        return fillArea(self._data) if self._plane is not None else 0.0

    def setColour(self, colour) -> None:
        from foammesh.view.theming.vtk_theme import rgb
        self._actor.GetProperty().SetColor(*rgb(colour))

    def setSurface(self, surface) -> None:
        """A new surface for the same space; re-cut on the current plane."""
        self._surface = surface
        if self._plane is not None:
            self.setPlane(*self._plane)

    def setPlane(self, origin, normal) -> None:
        """Cut the surface on this plane and show the filled section."""
        self._plane = (tuple(float(v) for v in origin),
                       tuple(float(v) for v in normal))
        self._data.DeepCopy(sectionFill(self._surface, *self._plane))
        self._data.Modified()
        self._actor.SetVisibility(self._data.GetNumberOfCells() > 0)

    def clear(self) -> None:
        """No plane: nothing is drawn."""
        self._plane = None
        self._actor.VisibilityOff()


class SectionCapActor:
    """Plan 37 UF6. One cap the section tool draws on a cut face.

    Like `SectionFill`'s actor: no pick, no part in a camera fit, and drawn
    forward of the cut face it lies on. It carries no quality colours -- a
    cap is not cells.
    """

    def __init__(self, colour='#9aa4b2'):
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper
        from foammesh.rendering.render_style import paintInFront
        from foammesh.view.theming.vtk_theme import rgb

        self._data = vtkPolyData()
        self._result = None
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(self._data)
        mapper.ScalarVisibilityOff()
        paintInFront(mapper)
        actor = vtkActor()
        actor.SetMapper(mapper)
        actor.SetObjectName('sectionCap')
        actor.GetProperty().SetColor(*rgb(colour))
        actor.PickableOff()
        actor.UseBoundsOff()
        actor.VisibilityOff()
        self._actor = actor

    def actor(self):
        return self._actor

    def polyData(self):
        return self._data

    def result(self):
        """The `CapResult` shown, or ``None``."""
        return self._result

    def setColour(self, colour) -> None:
        from foammesh.view.theming.vtk_theme import rgb
        self._actor.GetProperty().SetColor(*rgb(colour))

    def show(self, result: CapResult) -> None:
        self._result = result
        self._data.DeepCopy(result.polyData)
        self._data.Modified()
        self._actor.SetVisibility(self._data.GetNumberOfCells() > 0)

    def clear(self) -> None:
        self._result = None
        self._data.Initialize()
        self._data.Modified()
        self._actor.VisibilityOff()
