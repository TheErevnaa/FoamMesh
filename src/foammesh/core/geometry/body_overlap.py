"""Closed bodies that occupy the same space, found before the mesher is asked.

DP-6133. Each geometry is graded alone, so two closed solids whose shells
pass through each other (a cylinder standing in a channel with its caps flush
to the floor and roof) came out as two clean geometries, and the first anyone
heard of it was the volume mesher's "the surface mesh crosses itself".

Three arrangements have intersecting shells and only one of them is a fault:

* touching bodies (a conjugate pair sharing a wall) have intersecting
  *surfaces* but no common volume -- not a fault;
* a body strictly inside another has no intersection at all -- not a fault;
* a body inside another that stands on its wall (a bed from wall to wall, a
  block on the floor) is cut out of it on the Gmsh route (DP-8410) -- not a
  fault;
* bodies of which each has a part outside the other, or that are the same
  body twice, are what no mesher can join -- the fault.

So the shell test only nominates a pair, and the pair is reported when a
point just inside one body is also inside the other, unless every such point
of the one is and not every one of the other.
"""
from __future__ import annotations

from pathlib import Path

#: How many surface samples each body offers the other.
_SAMPLES = 200

#: The step inward, as a share of the body's bounding-box diagonal.
_INWARD = 1e-3

#: Seconds of work for one pair (DP-8386). A large pair is compared in a
#: process of its own.
_PAIR_SECONDS = 60.0


def _boxes_meet(first, second) -> bool:
    return all(first[2 * axis] <= second[2 * axis + 1]
               and second[2 * axis] <= first[2 * axis + 1]
               for axis in range(3))


def _inside(polydata, points) -> list[bool]:
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

    cloud = vtkPolyData()
    holder = vtkPoints()
    for point in points:
        holder.InsertNextPoint(*point)
    cloud.SetPoints(holder)
    selector = vtkSelectEnclosedPoints()
    selector.SetInputData(cloud)
    selector.SetSurfaceData(polydata)
    selector.SetTolerance(1e-9)
    selector.Update()
    return [bool(selector.IsInside(index)) for index in range(len(points))]


def _inward_samples(polydata, near) -> list[tuple]:
    """Points a hair inside *polydata*, taken on its own faces: of many, on
    those in the box *near* (DP-8386), or a small body beside a large one
    could fall between them."""
    from vtkmodules.vtkFiltersCore import vtkPolyDataNormals, vtkTriangleFilter

    triangles = vtkTriangleFilter()
    triangles.SetInputData(polydata)
    triangles.Update()
    normals = vtkPolyDataNormals()
    normals.SetInputData(triangles.GetOutput())
    normals.ComputeCellNormalsOn()
    normals.ComputePointNormalsOff()
    normals.SplittingOff()
    normals.ConsistencyOn()
    normals.AutoOrientNormalsOff()
    normals.Update()
    surface = normals.GetOutput()
    count = int(surface.GetNumberOfCells())
    if not count:
        return []
    low, high = surface.GetBounds()[0::2], surface.GetBounds()[1::2]
    step = _INWARD * sum((h - l) ** 2 for l, h in zip(low, high)) ** 0.5
    cells = range(count)
    if count > _SAMPLES:
        cells = _cells_in(surface, near)
    stride = max(1, len(cells) // _SAMPLES)
    cell_normals = surface.GetCellData().GetNormals()
    pairs = []
    # DP-9416: where the bodies overlap, not only touch
    near = (near[0::2], near[1::2])
    deep = min(b - a for a, b in zip(*near)) > 4 * step
    for cell in cells[::stride]:
        ids = surface.GetCell(cell).GetPointIds()
        corners = [surface.GetPoint(ids.GetId(i)) for i in range(3)]
        centre = tuple(sum(c[a] for c in corners) / 3.0 for a in range(3))
        if deep and count <= _SAMPLES:
            part = _part_in(corners, *near)
            if part is not None:
                centre = tuple(part)
        normal = cell_normals.GetTuple3(cell)
        pairs.append((centre, normal))
    candidates = []
    for centre, normal in pairs:
        candidates.append(tuple(c - step * n for c, n in zip(centre, normal)))
        candidates.append(tuple(c + step * n for c, n in zip(centre, normal)))
    own = _inside(polydata, candidates)
    # Orientation is not trusted: the side that is inside the body itself is
    # the inward one, and a face with neither (a sliver) is left out.
    return [candidates[2 * i + (0 if own[2 * i] else 1)]
            for i in range(len(pairs))
            if own[2 * i] != own[2 * i + 1]]


def _cells_in(surface, box) -> list[int]:
    """The triangles of *surface* whose boxes meet *box*."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    corners = vtk_to_numpy(surface.GetPoints().GetData())[vtk_to_numpy(
        surface.GetPolys().GetConnectivityArray()).reshape(-1, 3)]
    return np.flatnonzero(
        np.all(corners.min(axis=1) <= np.array(box[1::2]), axis=1)
        & np.all(corners.max(axis=1) >= np.array(box[0::2]), axis=1)).tolist()


def _wound(polydata):
    """The triangles of closed *polydata* as ``(n, 3, 3)``, in the order of
    its own, each turned so that its normal points out."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkPolyDataNormals

    normals = vtkPolyDataNormals()
    normals.SetInputData(polydata)
    normals.SplittingOff()
    normals.ConsistencyOn()
    normals.AutoOrientNormalsOff()
    normals.Update()
    surface = normals.GetOutput()
    points = vtk_to_numpy(surface.GetPoints().GetData()).astype(float)
    corners = points[vtk_to_numpy(
        surface.GetPolys().GetConnectivityArray()).reshape(-1, 3)]
    away = corners - corners[:1, :1]
    volume = np.einsum('ij,ij->i', away[:, 0],
                       np.cross(away[:, 1], away[:, 2])).sum()
    return corners[:, ::-1] if volume < 0 else corners


def _enclosed(corners, points):
    """Which *points* the closed surface *corners* goes round (its solid
    angle seen from there). `_inside` casts rays, and MEASURED now and then
    takes a point a hair outside a wall for one inside."""
    import numpy as np

    to = corners[None] - points[:, None, None]
    a, b, c = to[:, :, 0], to[:, :, 1], to[:, :, 2]
    la, lb, lc = (np.linalg.norm(item, axis=2) for item in (a, b, c))
    angle = 2 * np.arctan2(
        np.einsum('ijk,ijk->ij', a, np.cross(b, c)),
        la * lb * lc + np.einsum('ijk,ijk->ij', a, b) * lc
        + np.einsum('ijk,ijk->ij', b, c) * la
        + np.einsum('ijk,ijk->ij', c, a) * lb)
    return np.abs(angle.sum(axis=1)) > 2 * np.pi


def goes_on_inside(body, cells, other, budget) -> bool:
    """Whether closed *other* holds a point right behind one of the triangles
    *cells* of closed *body* (DP-8308). Both are of triangles only."""
    import numpy as np

    corners, around = _wound(body), _wound(other)
    walls = corners[cells]
    normal = np.cross(walls[:, 1] - walls[:, 0], walls[:, 2] - walls[:, 0])
    size = np.linalg.norm(normal, axis=1)
    step = 1e-5 * float(np.linalg.norm(np.ptp(corners, axis=(0, 1))))
    walls, normal = walls[size > 0], normal[size > 0] / size[size > 0, None]
    points = walls.mean(axis=1) - step * normal
    points = points[np.all((points > around.min(axis=(0, 1)))
                           & (points < around.max(axis=(0, 1))), axis=1)]
    if len(points) * len(around) > 20_000_000:
        # Too many to be exact about each: the rays choose which to ask.
        points = points[np.array(_inside(other, points), dtype=bool)]
    part = max(1, 200_000 // len(around))
    for start in range(0, len(points), part):
        budget.check_in(progress='the walls of two shells that touch')
        if _enclosed(around, points[start:start + part]).any():
            return True
    return False


def lies_inside(body, other, budget) -> bool:
    """Whether closed *body* is whole in closed *other*, whose walls it may
    stand on (DP-8447). Only for two whose walls do not pass through each
    other: then a part outside has a triangle, or a corner of one, outside."""
    import numpy as np

    corners, around = _wound(body), _wound(other)
    size = float(np.linalg.norm(np.ptp(corners, axis=(0, 1))))
    if ((corners.min(axis=(0, 1)) < around.min(axis=(0, 1)) - 1e-6 * size)
            | (corners.max(axis=(0, 1)) > around.max(axis=(0, 1))
               + 1e-6 * size)).any():
        return False
    normal = np.cross(corners[:, 1] - corners[:, 0],
                      corners[:, 2] - corners[:, 0])
    area = np.linalg.norm(normal, axis=1)
    corners, normal = corners[area > 0], normal[area > 0] / area[
        area > 0, None]
    middle = corners.mean(axis=1)
    points = np.concatenate([middle, *(
        middle + 0.8 * (corners[:, k] - middle) for k in range(3))])
    points = points - 1e-5 * size * np.tile(normal, (4, 1))
    # As many as can be asked exactly, spread over the whole body.
    points = points[::len(points) * len(around) // 80_000_000 + 1]
    part = max(1, 200_000 // len(around))
    for start in range(0, len(points), part):
        budget.check_in(progress='the walls of two shells that touch')
        if not _enclosed(around, points[start:start + part]).all():
            return False
    return len(points) > 0


def _held(corners, points):
    """:func:`_enclosed`, a part of the points at a time."""
    import numpy as np

    part = max(1, 200_000 // len(corners))
    return np.concatenate([np.zeros(0, dtype=bool), *(
        _enclosed(corners, points[start:start + part])
        for start in range(0, len(points), part))])


def _part_in(triangle, low, high):
    """The middle of the part of *triangle* in the box from *low* to *high*,
    ``None`` when no part of it is there.

    DP-9416. The middle of the whole of it says nothing of a wall of two
    triangles. MEASURED: of two boxes that overlap at a corner no middle was
    in the other box, and both were meshed in full, one over the other.
    """
    import numpy as np

    corners = [np.asarray(corner, dtype=float) for corner in triangle]
    whole = np.linalg.norm(np.cross(corners[1] - corners[0],
                                    corners[2] - corners[0]))
    for axis in range(3):
        for sign, wall in ((1.0, high[axis]), (-1.0, -low[axis])):
            kept = []
            for one, two in zip(corners, corners[1:] + corners[:1]):
                here, there = (sign * at[axis] - wall for at in (one, two))
                if here <= 0:
                    kept.append(one)
                if here * there < 0:
                    kept.append(one + here / (here - there) * (two - one))
            corners = kept
            if len(corners) < 3:
                return None
    fan = [(corners[0] + one + two, np.linalg.norm(
        np.cross(one - corners[0], two - corners[0])))
        for one, two in zip(corners[1:], corners[2:])]
    area = sum(size for _middle, size in fan)
    if area <= 1e-9 * whole:
        return None
    return sum(middle / 3 * size for middle, size in fan) / area


def _behind(corners, other, share=0.02):
    """Points a little way in from some of the triangles *corners*, which are
    wound outwards: *share* of the size of the body, less where it is thin.
    Fewer are taken the more triangles there are, here or in *other*."""
    import numpy as np

    most = min(48, max(8, 20_000_000 // max(len(corners), len(other))))
    walls = corners[::max(1, len(corners) // most)]
    normal = np.cross(walls[:, 1] - walls[:, 0], walls[:, 2] - walls[:, 0])
    size = np.linalg.norm(normal, axis=1)
    walls, normal = walls[size > 0], normal[size > 0] / size[size > 0, None]
    middle = walls.mean(axis=1)
    step = share * float(np.linalg.norm(np.ptp(corners, axis=(0, 1))))
    low = np.maximum(corners.min(axis=(0, 1)), other.min(axis=(0, 1)))
    high = np.minimum(corners.max(axis=(0, 1)), other.max(axis=(0, 1)))
    room, found = float((high - low).min()), []
    # DP-9416. Of few and large triangles, also behind the part of each that
    # is where the other body may be.
    if room > share * step and len(corners) <= most:
        step = np.full((len(middle), 1), step)
        parts = [(at, way) for at, way in (
            (_part_in(wall, low, high), way)
            for wall, way in zip(walls, normal)) if at is not None]
        if parts:
            middle = np.vstack([middle, [at for at, _way in parts]])
            normal = np.vstack([normal, [way for _at, way in parts]])
            step = np.vstack([step, np.full(
                (len(parts), 1), min(float(step[0, 0]), room / 4))])
    for _halved in range(6):
        points = middle - step * normal
        own = _held(corners, points)
        found.extend(points[own])
        middle, normal, step = middle[~own], normal[~own], (
            step[~own] if np.ndim(step) else step) / 2
        if not len(middle):
            break
    return np.array(found).reshape(-1, 3)


def pass_through(first, second) -> bool:
    """Whether each of two closed bodies has a part outside the other, and
    the two have a part in common (DP-8410). Both are ``(n, 3, 3)`` corners
    of triangles wound outwards."""
    if not all((one.max(axis=(0, 1)) > other.min(axis=(0, 1))).all()
               for one, other in ((first, second), (second, first))):
        return False
    inside = [_held(other, _behind(one, other))
              for one, other in ((first, second), (second, first))]
    return (any(held.any() for held in inside)
            and not any(held.all() for held in inside))


def share_volume(first, second) -> bool:
    """True when closed surfaces *first* and *second* hold common volume."""
    if not _boxes_meet(first.GetBounds(), second.GetBounds()):
        return False
    one, two = first.GetBounds(), second.GetBounds()
    common = [(min if at % 2 else max)(one[at], two[at]) for at in range(6)]
    for body, other in ((first, second), (second, first)):
        samples = _inward_samples(body, common)
        if samples and any(_inside(other, samples)):
            return True
    return False


def _one_holds_the_other(first, second) -> bool:
    """Whether one body lies in the other, on its wall or clear of it."""
    first, second = _wound(first), _wound(second)
    inside = [_held(other, _behind(body, other))
              for body, other in ((first, second), (second, first))]
    return [bool(held.all()) for held in inside].count(True) == 1


def shells_cross(first, second) -> bool | None:
    """Whether the walls of two closed bodies pass through each other;
    ``None`` when the work took too long to say.

    DP-8386. Every triangle of both used to be tested, against itself too:
    with a million of them the time was up before the first pair, which was
    read as "they do not cross", and a box half in a ball was called ready.
    """
    from .diagnostics.budget import (
        BudgetExceeded, Cancelled, budget_from_settings)
    from .diagnostics.checks import passes_through

    budget = budget_from_settings('overlapping_bodies')
    budget.workload = 0.0
    budget.minimum_seconds = _PAIR_SECONDS
    # Gone through one by one are the triangles of the first.
    if first.GetNumberOfCells() > second.GetNumberOfCells():
        first, second = second, first
    try:
        return passes_through(first, second, budget)
    except (BudgetExceeded, Cancelled):
        # A few points of each can still show that they do.
        return True if pass_through(_wound(first), _wound(second)) else None


def overlapping_pairs(bodies, unchecked=None) -> list[tuple[str, str]]:
    """``[(id, id)]`` of the bodies in ``{id: polydata}`` that overlap. The
    pairs that could not be compared are added to the list *unchecked*."""
    keys = sorted(bodies)
    found = []
    for index, one in enumerate(keys):
        for other in keys[index + 1:]:
            first, second = bodies[one], bodies[other]
            if not _boxes_meet(first.GetBounds(), second.GetBounds()):
                continue
            crossing = shells_cross(first, second)
            if crossing is None and unchecked is not None:
                unchecked.append((one, other))
            if (crossing and share_volume(first, second)
                    and not _one_holds_the_other(first, second)):
                found.append((one, other))
    return found


def entry_label(entry) -> str:
    return str(entry.get('name') or Path(str(entry.get('artifact', ''))).stem)
