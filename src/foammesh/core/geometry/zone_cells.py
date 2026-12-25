"""Which cells of a mesh lie in a closed body, before and after it is made.

DP-8086. snappyHexMesh gives a cell zone the cells it reaches from a point in
the body without crossing a face zone. MEASURED (a plate of 1 mm in a duct,
cells of 2.1 mm, 2026-12-24): no cell had its centre in the plate, so no face
of the mesh stood between the cell of that point and the duct, and all
202,648 cells became the porous plate. The same plate in cells of 1.03 mm got
the 1,444 cells in it. What decides is the cell that holds the point: its
centre lies in the body, or the whole space around it is taken.

:func:`place` finds that out on the grid the mesh starts from, and names the
size the body needs. :func:`inside` and :func:`thickness` serve the check of
the finished mesh as well (``core/quality/zone_shape``).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace

#: No more cells than this are looked at; the mesh is judged when it is there.
CELLS_LOOKED_AT = 2_000_000
#: A zone with less than this share of the body is not the body.
SHARE = .5
#: How many levels above those asked for are tried for the size a body needs.
MORE_LEVELS = 10
#: A body with more lines of cell middles beside it is met by one of them.
CROSSINGS = 2_500
#: Faces the thickness is measured at.
FACES = 400


@dataclass(frozen=True)
class Place:
    """*point* is where the body's cells are reached from, or ``None`` when
    there are none; then *level* and *size* are the first that has some, and
    *cell* is the size at *now*, the level its cells are sure to reach.
    *edges*: its edges have to be refined to *level* too, for the body is so
    small that its faces alone do not get there. *least* is the level its
    cells lie in it from, where *level* is a finer one (:func:`needed`)."""
    point: tuple | None
    thickness: float = 0.0
    level: int | None = None
    size: float | None = None
    cell: float = 0.0
    now: int = 0
    edges: bool = False
    least: int = 0


def inside(polydata, points):
    """Which of the array *points* lie in the closed surface *polydata*."""
    import numpy as np
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

    points = np.ascontiguousarray(points, dtype=float).reshape(-1, 3)
    if not len(points):
        return np.zeros(0, dtype=bool)
    holder, cloud = vtkPoints(), vtkPolyData()
    holder.SetData(numpy_to_vtk(points, deep=True))
    cloud.SetPoints(holder)
    selector = vtkSelectEnclosedPoints()
    selector.SetInputData(cloud)
    selector.SetSurfaceData(polydata)
    selector.SetTolerance(1e-9)
    selector.Update()
    return vtk_to_numpy(selector.GetOutput().GetPointData().GetArray(
        'SelectedPoints')).astype(bool)


def volume(triangles, coordinates) -> float:
    """What the closed surface encloses."""
    import numpy as np

    where = np.asarray(coordinates, dtype=float)
    where = where - where.mean(axis=0)
    a, b, c = (where[np.asarray(triangles)[:, corner]] for corner in range(3))
    return abs(float(np.einsum('ij,ij->', a, np.cross(b, c)))) / 6.0


def _unit(triangles, coordinates) -> tuple:
    """``(coordinates, tree, factor)`` of the surface made one across: VTK
    finds no crossing with the faces of a cube of 1 mm in metres."""
    import numpy as np

    from .clear_point import _tree, wall_of

    where = np.asarray(coordinates, dtype=float)
    factor = 1.0 / (np.ptp(where, axis=0).max() or 1.0)
    where = (where * factor).tolist()
    return where, _tree(wall_of(triangles, where)[0]), factor


def thickness(triangles, coordinates) -> float:
    """How thick the body is over most of its surface, face to face."""
    from .clear_point import _hits
    from .interface_split import _normal

    coordinates, tree, factor = _unit(triangles, coordinates)
    reach = 4.0
    faces = sorted(((_normal(item, coordinates), item) for item in triangles),
                   key=lambda face: -face[0][1])[:FACES]
    through = []
    for (normal, area), item in faces:
        centre = [sum(coordinates[node][axis] for node in item) / 3
                  for axis in range(3)]
        for sign in (1, -1):
            start = [c + sign * 1e-5 * n
                     for c, n in zip(centre, normal)]
            met = _hits(tree, start, [c + sign * reach * n
                                      for c, n in zip(centre, normal)])
            if len(met) % 2:
                through.append((min(math.dist(centre, hit) for hit in met),
                                area))
                break
    half, total = 0.0, sum(area for _length, area in through)
    for length, area in sorted(through):
        half += area
        if half >= total / 2:
            return length / factor
    return 0.0


def share_in(polydata, around) -> float:
    """How much of the closed body lies in the closed surface *around*, from
    0 to 1, by points spread over the body."""
    import numpy as np

    box = polydata.GetBounds()
    steps = [np.linspace(box[2 * axis], box[2 * axis + 1], 25)
             for axis in range(3)]
    at = np.stack(np.meshgrid(*((step[1:] + step[:-1]) / 2
                                for step in steps), indexing='ij'), axis=-1)
    at = at.reshape(-1, 3)
    at = at[inside(polydata, at)]
    return float(inside(around, at).mean()) if len(at) else 1.0


def outer_skin(polydata, points):
    """The connected parts of a closed surface that hold all of *points*: the
    skin of a duct, without that of a space cut out of it for a rotor."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkIdList
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersCore import (
        vtkCleanPolyData, vtkPolyDataConnectivityFilter)

    clean = vtkCleanPolyData()
    clean.SetInputData(polydata)
    clean.SetTolerance(1e-7)
    clean.ConvertPolysToLinesOff()
    parts = vtkPolyDataConnectivityFilter()
    parts.SetInputConnection(clean.GetOutputPort())
    parts.SetExtractionModeToAllRegions()
    parts.ColorRegionsOn()
    parts.Update()
    if parts.GetNumberOfExtractedRegions() < 2:
        return polydata
    whole = parts.GetOutput()
    faces = whole.GetPolys()
    label = vtk_to_numpy(whole.GetPointData().GetArray('RegionId'))[
        vtk_to_numpy(faces.GetConnectivityArray())[
            vtk_to_numpy(faces.GetOffsetsArray())[:-1]]]
    for number in range(parts.GetNumberOfExtractedRegions()):
        ids = vtkIdList()
        for cell in np.flatnonzero(label == number):
            ids.InsertNextId(int(cell))
        part = vtkPolyData()
        part.SetPoints(whole.GetPoints())
        part.Allocate(ids.GetNumberOfIds())
        part.CopyCells(whole, ids)
        if inside(part, points).all():
            return part
    return polydata


def _faces(grid, level) -> list | None:
    """The places of the cell faces along x, y and z after *level* halvings
    of the background grid, or ``None`` when it is not one straight box."""
    import numpy as np

    if grid is None or len(grid.blocks) != 1:
        return None
    block = grid.blocks[0]
    if not block.is_axis_box():
        return None
    box, found = block.bounds, []
    for axis, at in enumerate(block.faces):
        at = np.asarray(at, dtype=float)
        parts = 2 ** level
        fine = np.interp(np.arange((len(at) - 1) * parts + 1) / parts,
                         np.arange(len(at)), at)
        found.append(box[2 * axis]
                     + fine * (box[2 * axis + 1] - box[2 * axis]))
    return found


def _size(grid, level) -> float:
    """The longest edge of a cell of *level*."""
    import numpy as np

    return max(float(np.diff(at).max()) for at in _faces(grid, level))


class _Cells:
    """The cells of one level round the body, and which are in it."""

    def __init__(self, polydata, grid, level, around=None):
        import numpy as np
        from scipy import ndimage

        faces, box = _faces(grid, level), polydata.GetBounds()
        self.known = faces is not None
        if not self.known:
            return
        near = []
        for axis, at in enumerate(faces):
            first = max(int(np.searchsorted(at, box[2 * axis])) - 1, 0)
            last = int(np.searchsorted(at, box[2 * axis + 1])) + 1
            near.append(at[first:last + 1])
        self.faces = near
        counts = [max(len(at) - 1, 0) for at in near]
        self.known = 0 < math.prod(counts) <= CELLS_LOOKED_AT
        if not self.known:
            return
        self.sizes = [np.diff(at) for at in near]
        self.size = max(float(size.max()) for size in self.sizes)
        self.centres = np.stack(np.meshgrid(*(
            (at[1:] + at[:-1]) / 2 for at in near), indexing='ij'), axis=-1)
        held = inside(polydata, self.centres)
        if around is not None:
            held &= inside(around, self.centres)
        held = held.reshape(counts)
        self.parts, count = ndimage.label(held)
        volumes = np.einsum('i,j,k->ijk', *self.sizes)
        filled = np.bincount(self.parts.ravel(), weights=volumes.ravel(),
                             minlength=count + 1)[1:]
        self.filled = float(filled.max()) if count else 0.0
        self.part = int(filled.argmax()) + 1 if count else -1

    def holds(self, points):
        """For each point: does its cell belong to the body?"""
        import numpy as np

        points = np.asarray(points, dtype=float).reshape(-1, 3)
        good, index = np.ones(len(points), dtype=bool), []
        for axis, at in enumerate(self.faces):
            where = np.searchsorted(at, points[:, axis], side='right') - 1
            good &= (where >= 0) & (where < len(at) - 1)
            index.append(np.clip(where, 0, len(at) - 2))
        return good & (self.parts[tuple(index)] == self.part)


def _crossed(unit, box, grid, level) -> bool:
    """Do the faces of the body stand between two neighbour cells of *level*?

    snappyHexMesh halves the cells whose centre has the surface between it
    and that of the cell beside it. MEASURED (a cube of 1 mm, level 3 asked
    for, cells of 8.3 mm, 2026-12-24): no such line met the cube, so nothing
    was halved and the cells round it stayed as they were.
    """
    import numpy as np

    from .clear_point import _hits

    _where, tree, factor = unit
    faces, middles = _faces(grid, level), []
    for axis, at in enumerate(faces):
        first = max(int(np.searchsorted(at, box[2 * axis])) - 3, 0)
        last = int(np.searchsorted(at, box[2 * axis + 1])) + 3
        near = at[first:last + 1]
        middles.append((near[1:] + near[:-1]) / 2 * factor)
    for axis in range(3):
        u, v = (axis + 1) % 3, (axis + 2) % 3
        if len(middles[u]) * len(middles[v]) > CROSSINGS:
            return True             # many cells across: it is met
    for axis in range(3):
        u, v = (axis + 1) % 3, (axis + 2) % 3
        for b in middles[u]:
            for c in middles[v]:
                ends = [[0.0] * 3, [0.0] * 3]
                for end, a in zip(ends, (middles[axis][0],
                                         middles[axis][-1])):
                    end[axis], end[u], end[v] = float(a), float(b), float(c)
                if _hits(tree, *ends):
                    return True
    return False


def _reached(unit, box, grid, level, wanted) -> int:
    """The level the cells at the body come to from *level* on."""
    while level < wanted and _crossed(unit, box, grid, level):
        level += 1
    return level


def place(point, triangles, coordinates, grid, levels, around=None,
          given=(0,)) -> Place | None:
    """Where the cells of the closed body can be reached from.

    *grid* is the background grid (``face_clearance.BackgroundGrid``) and
    *levels* the refinement levels its cells may come out at, the surest
    first. ``None`` when this cannot be told before the mesh is made. The
    given *point* is kept wherever its own cell is one of the body's.
    *around* is the closed surface of the space that is meshed, for a body
    that reaches out of it: only its cells in there are the body's.
    *given* are the levels that need no face of the body to be crossed, the
    surest first: that of its edges, and those of the refinement volumes.
    """
    import numpy as np

    from foammesh.core.mesh.face_clearance import seed_face_clearance

    from .clear_point import wall_of

    polydata, distance = wall_of(triangles, coordinates)
    point = tuple(float(value) for value in point)
    if grid is None:
        return None
    if around is None:
        held = seed_face_clearance(point, grid, 0)
        if held is None:
            return None
        if distance(point) >= held.cell * math.sqrt(3):
            return Place(point)         # thick enough at any level
    whole = volume(triangles, coordinates)
    if around is not None:
        whole *= share_in(polydata, around)
    if not whole > 0:
        return None
    if _faces(grid, 0) is None:
        return None
    unit, box = _unit(triangles, coordinates), polydata.GetBounds()
    now = _reached(unit, box, grid, given[0], levels[0])
    tried = [now]
    for level in given:
        tried += range(level, 1 + max(level, _reached(
            unit, box, grid, level, max(levels))))
    fits, sure = [], None
    for level in dict.fromkeys(tried):
        if level < now:
            continue
        cells = _Cells(polydata, grid, level, around)
        if not cells.known:
            return None
        sure = sure or cells.size
        if cells.filled >= SHARE * whole:
            fits.append(cells)
    if fits:
        if all(cells.holds([point])[0] for cells in fits):
            return Place(point)
        best = fits[0]
        where = best.centres[best.parts == best.part]
        depth = np.array([distance(tuple(at)) for at in where[:4000]])
        where = where[:4000][np.argsort(-depth, kind='stable')][:64]
        if len(fits) > 1:
            # The centre of a cell is the corner of eight of the next level.
            step = min(cells.size for cells in fits) / 3
            signs = np.array([[a, b, c] for a in (1, -1) for b in (1, -1)
                              for c in (1, -1)]) * step
            where = (where[:, None, :] + signs[None]).reshape(-1, 3)
        score = sum(cells.holds(where).astype(int) for cells in fits)
        found = where[int(score.argmax())]
        return Place(tuple(float(value) for value in found))
    thick = thickness(triangles, coordinates)
    for level in range(now + 1, now + 1 + MORE_LEVELS):
        cells = _Cells(polydata, grid, level, around)
        if not cells.known:
            # Too many to look at: cells no larger than the body is thick.
            size = _size(grid, level)
            if thick and size <= 1.05 * thick:
                return Place(None, thick, level, size, sure, now, _reached(
                    unit, box, grid, given[0], level) < level)
            continue
        if cells.filled >= SHARE * whole and (
                not thick or cells.size <= 1.05 * thick):
            return Place(None, thick, level, cells.size, sure, now, _reached(
                unit, box, grid, given[0], level) < level)
    return Place(None, thick, cell=sure, now=now)


def needed(point, triangles, coordinates, grid, level, edges, around=None,
           movable=True, across=1, thick=None) -> Place | None:
    """The level that puts *across* cells through the body, or ``None`` when
    *level* at its faces and *edges* at its edges do that already.

    DP-8175. Never coarser than the level its cells lie in it from
    (``least``), which is all that is asked with *across* 1 or 0. *thick* is
    the :func:`thickness` of the body when it is known.
    """
    body = (point, triangles, coordinates, grid)
    need = _lying(*body, level, edges, around, movable)
    least = need.level if need else level
    fine = least
    if across > 1 and _faces(grid, 0) is not None:
        thick = thick or thickness(triangles, coordinates)
        size = _size(grid, least)
        while thick and fine < least + MORE_LEVELS \
                and size * across > thick * (1 + 1e-6):
            fine, size = fine + 1, size / 2
    if fine > least:
        if not movable:         # its point lies in another cell there
            more = _lying(*body, fine, max(edges, fine) if need and need.edges
                          else edges, around, movable)
            fine = more.level if more else fine
        need = Place(None, thick, fine, _size(grid, least) / 2 ** (
            fine - least),
                     edges=bool(need and need.edges))
    return replace(need, least=least) if need else None


def _lying(point, triangles, coordinates, grid, level, edges, around=None,
           movable=True) -> Place | None:
    """The level at which the body's cells lie in it, or ``None`` when *level*
    at its faces and *edges* at its edges do that already (or nothing can be
    told). DP-8155: read by :func:`place`, so a proposal made of it is not
    refused afterwards.

    Only the level every cell at the surface gets counts here. A *point* that
    is a person's own (not *movable*) has to lie in one of the body's cells
    as it is. Edges finer than the faces refine nothing in the middle of a
    plate, so they are not counted.
    """
    need, edges = None, min(edges, level)
    for _step in range(MORE_LEVELS):
        found = place(point, triangles, coordinates, grid, [level], around,
                      [edges])
        if found is None or found.point is not None and (
                movable or found.point == tuple(map(float, point))):
            return need
        if found.point is not None:
            level += 1
            need = Place(None, thickness(triangles, coordinates), level,
                         _size(grid, level),
                         edges=bool(need and need.edges))
        elif found.level is None:
            return need
        else:
            level, small = found.level, bool(need and need.edges)
            need = replace(found, edges=found.edges or small)
        if need.edges:
            edges = max(edges, level)
    return need
