"""Whether an outside wrap went inside the surface it was to go round.

DP-8966. The outside comes in through an opening wider than the maximum gap,
and the wrap is then a closed skin round both sides of the walls. Of that
skin alone nobody can tell it from a sound thin shell; the wrap still has
its input and what the flood filled. It went inside when both hold:

* with the opening shut, some of what the flood filled is cut off from the
  outside. That is not so of a plate, a plate with a hole or a bent sheet;
* the flood lies on both sides of the same sheet. That is not so of the walls
  of a body with a thickness, whose port the wrap rightly follows.
"""
from __future__ import annotations

import math

KIND = 'wrap_went_inside'
#: How many lines are drawn from the space the wrap came into.
LINES = 200


def _open_surface(polydata, tolerance: float):
    """``(surface, whether it is all of it)``: the parts of *polydata* that
    are open when what lies within *tolerance* is one, or ``(None, ...)``."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
    from vtkmodules.vtkFiltersCore import vtkCleanPolyData, vtkTriangleFilter
    from vtkmodules.util.numpy_support import numpy_to_vtkIdTypeArray

    from .wrap import _regions

    triangles = vtkTriangleFilter()
    triangles.SetInputData(polydata)
    triangles.PassLinesOff()
    triangles.PassVertsOff()
    joined = vtkCleanPolyData()
    joined.SetInputConnection(triangles.GetOutputPort())
    joined.ToleranceIsAbsoluteOn()
    joined.SetAbsoluteTolerance(tolerance)
    joined.ConvertPolysToLinesOff()
    joined.Update()
    surface = joined.GetOutput()
    if not surface.GetNumberOfCells():
        return None, False
    corners = vtk_to_numpy(
        surface.GetPolys().GetConnectivityArray()).reshape(-1, 3)
    sides = np.sort(corners[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    _edges, first, used = np.unique(
        sides, axis=0, return_index=True, return_counts=True)
    if not (used == 1).any():
        return None, False
    region = _regions(surface)
    open_ones = np.unique(region[first[used == 1] // 3])
    kept = np.isin(region, open_ones)
    if kept.all():
        return surface, True
    corners = corners[kept].astype(np.int64)
    cells = vtkCellArray()
    cells.SetData(
        numpy_to_vtkIdTypeArray(
            np.arange(0, corners.size + 1, 3, dtype=np.int64), deep=True),
        numpy_to_vtkIdTypeArray(corners.reshape(-1), deep=True))
    part = vtkPolyData()
    part.SetPoints(surface.GetPoints())
    part.SetPolys(cells)
    return part, False


def _lids(surface, widest: float):
    """A lid of triangles over each opening of *surface* wider than *widest*,
    or ``None`` where there is none."""
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    from .wrap import _boundary_openings

    points, cells = vtkPoints(), vtkCellArray()
    points.SetDataTypeToDouble()
    for opening in _boundary_openings(surface):
        if opening['span'] <= widest:
            continue
        rim = opening['locations']
        middle = points.InsertNextPoint(
            *(sum(place[axis] for place in rim) / len(rim)
              for axis in range(3)))
        first = middle + 1
        for place in rim:
            points.InsertNextPoint(place)
        for one, other in opening['edges']:
            cells.InsertNextCell(3, (middle, first + one, first + other))
    if not cells.GetNumberOfCells():
        return None
    lids = vtkPolyData()
    lids.SetPoints(points)
    lids.SetPolys(cells)
    return lids


def _outside(distance, near: float, dimensions):
    """What the outside reaches of the grid farther than *near* from the
    walls. The grid's own rim is outside."""
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkImageData
    from vtkmodules.vtkImagingMorphological import vtkImageThresholdConnectivity

    is_free = distance > near
    for axis in range(3):
        for end in (0, -1):
            np.moveaxis(is_free, axis, 0)[end] = True
    free = vtkImageData()
    free.SetDimensions(*dimensions)
    free.GetPointData().SetScalars(numpy_to_vtk(
        is_free.astype(np.uint8).ravel(), deep=True))
    corners = vtkPoints()
    for x in (0, dimensions[0] - 1):
        for y in (0, dimensions[1] - 1):
            for z in (0, dimensions[2] - 1):
                corners.InsertNextPoint(x, y, z)
    flood = vtkImageThresholdConnectivity()
    flood.SetInputData(free)
    flood.SetSeedPoints(corners)
    flood.ThresholdBetween(1, 1)
    flood.SetInValue(1)
    flood.SetOutValue(0)
    flood.ReplaceInOn()
    flood.ReplaceOutOn()
    flood.Update()
    return vtk_to_numpy(
        flood.GetOutput().GetPointData().GetScalars()).reshape(
            distance.shape).astype(bool)


def _behind_thin_walls(surface, place, reached, origin, cell: float) -> bool:
    """Whether the flood lies right behind most walls seen from *place*.

    Where another wall comes before it, the first one is a side of a body
    with a thickness.
    """
    import numpy as np
    from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

    walls = vtkStaticCellLocator()
    walls.SetDataSet(surface)
    walls.BuildLocator()
    dims = np.array(reached.shape[::-1])
    steps = np.arange(0, 2 * int(np.linalg.norm(dims)) + 1) * cell / 2
    # Directions spread evenly over a sphere.
    turn = np.arange(LINES) * math.pi * (3 - math.sqrt(5))
    height = 1 - (np.arange(LINES) + .5) * 2 / LINES
    round_it = np.sqrt(1 - height ** 2)
    seen = thin = 0
    for direction in np.column_stack(
            (np.cos(turn) * round_it, np.sin(turn) * round_it, height)):
        hits = vtkPoints()
        walls.IntersectWithLine(place, place + direction * steps[-1], 0.0,
                                hits, vtkIdList())
        away = sorted(math.dist(place, hits.GetPoint(index))
                      for index in range(hits.GetNumberOfPoints()))
        if not away:
            continue
        seen += 1
        # A line through an edge meets both triangles at one place.
        behind = next((one for one in away if one > away[0] + cell * 1e-3),
                      math.inf)
        beyond = steps[(steps > away[0]) & (steps < behind)]
        places = np.rint((place + np.outer(beyond, direction) - origin)
                         / cell).astype(int)
        i, j, k = places[((places >= 0) & (places < dims)).all(axis=1)].T
        thin += bool(reached[k, j, i].any())
    return thin > seen / 2


def went_inside(polydata, sampled, fluid, gap: float) -> dict | None:
    """``{'max_gap', 'inside'}`` where the wrap went inside *polydata*.

    *sampled* is the distance to the surface and *fluid* what the flood from
    outside filled, both on the wrap's grid. ``inside`` is a point of the
    space it came into.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    from .occupancy import sampled_distance

    cell = fluid.GetSpacing()[0]
    surface, whole = _open_surface(polydata, cell / 2)
    if surface is None:
        return None
    dims, box = fluid.GetDimensions(), fluid.GetBounds()

    def distances(of):
        image = of if of.IsA('vtkImageData') else sampled_distance(
            of, box, dims)
        return np.abs(vtk_to_numpy(
            image.GetPointData().GetScalars())).reshape(dims[::-1])

    reached = vtk_to_numpy(fluid.GetPointData().GetScalars()).reshape(
        dims[::-1]) > .5
    origin = np.array(fluid.GetOrigin())
    away = distances(sampled if whole else surface)

    def cut_off(distance, near):
        """The deepest point the outside no longer reaches."""
        lost = np.where(reached & ~_outside(distance, near, dims),
                        distance, 0.0)
        at = int(lost.argmax())
        if lost.flat[at] <= near + 2 * cell:
            return None
        k, j, i = np.unravel_index(at, lost.shape)
        place = origin + np.array((i, j, k)) * cell
        return place if _behind_thin_walls(
            surface, place, reached, origin, cell) else None

    inside = None
    lids = _lids(surface, gap)
    if lids is not None:
        inside = cut_off(np.minimum(away, distances(lids)), gap / 2)
    # Between sheets that are not joined no rim goes round the opening.
    near, most = gap / 2, max(dims) * cell / 4
    while inside is None and near < most:
        near *= 1.4
        inside = cut_off(away, near)
    return None if inside is None else {
        'max_gap': gap, 'inside': [float(value) for value in inside]}


def sentence(leak: dict, *, outer_domain: bool = False) -> str:
    said = ('The wrap went inside through an opening wider than the maximum '
            f'gap ({leak["max_gap"]:.4g} m)')
    if outer_domain:
        return (said + ', so the inside is meshed too. If it was not meant '
                'to be, raise the maximum gap or close the opening, and '
                'wrap again.')
    return (said + '. Raise the maximum gap or close the opening, and wrap '
            'again.')


def finding(leak: dict, surface):
    """What the readiness list says of *leak*; ``None`` when *surface*, made
    of that wrap since, does hold the space it had come into."""
    from .clear_point import _enclosed
    from .diagnostics.checks import Finding, Severity

    if _enclosed(surface, [leak['inside']])[0]:
        return None
    return Finding(
        KIND, 1, Severity.ERROR, sentence(leak), (tuple(leak['inside']),),
        details={'max_gap': leak['max_gap']})


def with_finding(diagnosis, leak, surface, engine=None):
    """*diagnosis* of *surface*, a ``GeometryHealth``, with that finding."""
    from .diagnostics.readiness import classify
    from .diagnostics.report import score_for

    found = finding(leak, surface) if leak else None
    if found is not None:
        diagnosis.findings = [*diagnosis.findings, found]
        diagnosis.readiness = classify(
            diagnosis.findings, cell_count=int(surface.GetNumberOfCells()),
            engine=engine)
        diagnosis.score = score_for(diagnosis.findings,
                                    watertight=diagnosis.watertight)
    return diagnosis


def of_entry(entry) -> dict | None:
    """The leak of the wrap the current revision of *entry* is made of, with
    its point where the moves since then have taken it."""
    import numpy as np

    records = {int(item['revision']): item
               for item in entry.get('revisions') or ()}
    at, moves = entry.get('revision'), []
    while at is not None and int(at) in records:
        # A record leaves with its number, so that no circle is gone round.
        record = records.pop(int(at))
        leak = (record.get('report') or {}).get('leak')
        if leak:
            place = np.array([*leak['inside'], 1.0])
            for move in reversed(moves):
                place = np.asarray(move, float).reshape(4, 4) @ place
            return {**leak, 'inside': [float(value) for value in place[:3]]}
        move = (record.get('provenance') or {}).get('last_move')
        if move:
            moves.append(move['matrix'])
        at = record.get('parent_revision')
    return None
