"""Which surfaces of different bodies touch, and whether their triangles match.

The surface roles editor's Automatic choice (DP-6087). A person choosing
"Region interface" no longer has to know which wall of the other body lies
against this one: FoamMesh measures it.

Two answers per touching pair, because the two interface kinds need different
things:

* **shared triangles** -- the same three corners drawn by both bodies (the
  test :mod:`interface_split` cuts on). A conformal interface on snappy is one
  shared surface, so only these can be cut into one;
* **touching faces** -- a part of one surface lies on the other within a
  tolerance, both looking along the same line there. A non-conformal interface
  couples two separate walls whose triangles need not match, so this is what
  pairs them.

Two walls that touch but share no triangles are reported as such, so the
editor can say a conformal cut is not possible there and offer non-conformal,
instead of doing nothing.
"""
from __future__ import annotations

from dataclasses import dataclass, field

#: The share of the area of either surface that must lie on the other for the
#: two to count as touching. A wall that only meets another along an edge, at
#: an angle or in one plane with it, has nothing lying on it (:func:`lying`).
TOUCH_SHARE = 0.01
#: How many points a surface is measured at, about.
TOUCH_SAMPLES = 1000

#: The most room there is for the sag of the facets of two round walls, as a
#: share of the smaller surface's median triangle edge.
EDGE_SHARE = 0.05

#: DP-8720. And how much of the sag two facets have (:func:`sags`): a flat
#: wall has none, so one 5 mm above another does not touch it. A triangle of
#: a sphere sags up to three times what its bend across one edge says.
SAG_SHARE = 3.0
#: Two triangles that meet at more than this are two walls, not a bend.
BEND = 1.1      # radians, 63 degrees: a prism of six sides may be a cylinder

#: And never below this share of the model's size (floating-point noise).
SIZE_SHARE = 1e-6
#: DP-8720. Flat walls touch up to this share of it: six digits of a file.
FLAT_SHARE = 1e-5


@dataclass
class Wall:
    """One surface of one body: ``triangles`` is an ``(n, 3, 3)`` array."""
    key: str
    name: str
    body: str
    triangles: object
    low: object = field(init=False)
    high: object = field(init=False)

    def __post_init__(self):
        import numpy as np

        self.triangles = np.asarray(self.triangles, dtype=float).reshape(-1, 3, 3)
        if len(self.triangles):
            points = self.triangles.reshape(-1, 3)
            self.low, self.high = points.min(0), points.max(0)
        else:
            self.low = self.high = np.zeros(3)


@dataclass
class Contact:
    a: str
    b: str
    a_name: str
    b_name: str
    a_body: str
    b_body: str
    shared: int        # triangles both bodies draw at the same corners
    touching: float    # share of the smaller surface lying on the other
                       # (or of the larger, where that is more)
    tolerance: float
    exact: bool = False    # the common part is drawn at the same places by
                           # both (flat walls), not a facet's sag apart

    @property
    def conformal(self) -> bool:
        """Can the two be cut into one shared surface?"""
        return self.shared > 0

    def to_dict(self) -> dict:
        return {'surfaces': [self.a, self.b],
                'names': [self.a_name, self.b_name],
                'bodies': [self.a_body, self.b_body],
                'shared_triangles': self.shared,
                'touching_share': round(self.touching, 4),
                'tolerance': self.tolerance,
                'conformal_possible': self.conformal}


def triangles_of(polydata):
    """The triangles of a VTK polydata as an ``(n, 3, 3)`` array."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    if polydata is None or polydata.GetNumberOfCells() == 0:
        return np.zeros((0, 3, 3))
    triangulate = vtkTriangleFilter()
    triangulate.SetInputData(polydata)
    triangulate.PassVertsOff()
    triangulate.PassLinesOff()
    triangulate.Update()
    surface = triangulate.GetOutput()
    points = vtk_to_numpy(surface.GetPoints().GetData()).astype(float)
    cells = vtk_to_numpy(surface.GetPolys().GetData()).reshape(-1, 4)[:, 1:]
    return points[cells]


def _corner_keys(triangles) -> set:
    """Each triangle as its three corners, rounded as the cut welds them."""
    import numpy as np

    rounded = np.round(triangles, 9) + 0.0
    keys = set()
    for triangle in rounded:
        keys.add(tuple(sorted(tuple(corner) for corner in triangle)))
    return keys


def _areas(triangles):
    import numpy as np

    return 0.5 * np.linalg.norm(np.cross(
        triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0]),
        axis=-1)


def _median_edge(triangles) -> float:
    import numpy as np

    if not len(triangles):
        return 0.0
    edges = np.linalg.norm(triangles - np.roll(triangles, 1, axis=1), axis=-1)
    return float(np.median(edges))


def sags(triangles):
    """How far each triangle may lie inside the round wall it stands for.

    DP-8720. A chord of the length ``w`` between two others that it meets at
    the angle ``t`` sags ``w / 2 * tan(t / 4)``. ``w`` is the smaller height
    of the two triangles, so that a large flat side has no more of it than
    the narrow facets of the rounded edge beside it.
    """
    import numpy as np

    triangles = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    found = np.zeros(len(triangles))
    if len(triangles) < 2:
        return found
    normals = np.cross(triangles[:, 1] - triangles[:, 0],
                       triangles[:, 2] - triangles[:, 0])
    size = np.linalg.norm(normals, axis=1)
    normals /= np.where(size > 0, size, 1.0)[:, None]
    _places, corners = np.unique(np.round(triangles.reshape(-1, 3), 9) + 0.0,
                                 axis=0, return_inverse=True)
    corners = corners.reshape(-1, 3)
    edges = np.sort(np.stack([corners, np.roll(corners, -1, axis=1)], axis=2)
                    .reshape(-1, 2), axis=1)
    keys = edges[:, 0].astype(np.int64) * len(_places) + edges[:, 1]
    order = np.argsort(keys, kind='stable')
    same = np.flatnonzero(keys[order[1:]] == keys[order[:-1]])
    one, other = order[same], order[same + 1]
    first, second = one // 3, other // 3
    # Two sheets may be drawn with either side up.
    turn = np.arccos(np.clip(np.abs(
        (normals[first] * normals[second]).sum(axis=1)), 0.0, 1.0))
    length = np.linalg.norm(
        triangles - np.roll(triangles, -1, axis=1), axis=2).reshape(-1)
    height = np.minimum(size[first], size[second]) / np.where(
        length[one] > 0, length[one], np.inf)
    bent = np.where((turn <= BEND) & (size[first] > 0) & (size[second] > 0),
                    0.5 * height * np.tan(turn / 4), 0.0)
    np.maximum.at(found, first, bent)
    np.maximum.at(found, second, bent)
    return found


def _spread(triangles, areas, samples):
    """``(points, normals, areas, triangles)`` of about *samples* equal
    pieces: the middles of the equal parts each triangle is cut into, and the
    number of the triangle."""
    import numpy as np

    parts = np.clip(np.ceil(np.sqrt(
        areas / areas.sum() * samples)).astype(int), 1, 40)
    points, normals, weights, rows = [], [], [], []
    unit = np.cross(triangles[:, 1] - triangles[:, 0],
                    triangles[:, 2] - triangles[:, 0])
    unit /= np.linalg.norm(unit, axis=1)[:, None]
    for count in np.unique(parts):
        chosen = np.flatnonzero(parts == count)
        shares = [((i + 1 / 3) / count, (j + 1 / 3) / count)
                  for i in range(count) for j in range(count - i)]
        shares += [((i + 2 / 3) / count, (j + 2 / 3) / count)
                   for i in range(count - 1) for j in range(count - 1 - i)]
        a, b, c = (triangles[chosen, corner] for corner in range(3))
        for u, v in shares:
            points.append(a + u * (b - a) + v * (c - a))
            normals.append(unit[chosen])
            weights.append(areas[chosen] / len(shares))
            rows.append(chosen)
    return (np.concatenate(points), np.concatenate(normals),
            np.concatenate(weights), np.concatenate(rows))


def lying(side, other, tolerance, floor=0.0, room=None) -> tuple[float, bool]:
    """The share of *side*'s area that lies on *other* (0 to 1), and whether
    all of that is no farther than *floor* from it.

    DP-8253. A point lies on a triangle that is near, looks along the same
    line, and is met along that line. The wall that stands on a cube's top is
    as near to the points beside its foot, but at a right angle; the wall that
    goes on beside another in one plane is met sideways.

    *room* ``(sags of side, sags of other, least)`` holds each point to what
    the two triangles sag there, within *tolerance* (DP-8720).
    """
    import numpy as np

    from .interface_contact import within

    side = np.asarray(side, dtype=float).reshape(-1, 3, 3)
    other = np.asarray(other, dtype=float).reshape(-1, 3, 3)
    areas = _areas(side)
    kept = _areas(other) > 0
    if room is not None:
        sag, other_sag, least = room
        sag, other_sag = sag[areas > 0], other_sag[kept]
    side, areas = side[areas > 0], areas[areas > 0]
    other = other[kept]
    if not len(side) or not len(other):
        return 0.0, False
    points, normals, weights, of = _spread(side, areas, TOUCH_SAMPLES)
    facing = np.cross(other[:, 1] - other[:, 0], other[:, 2] - other[:, 0])
    facing /= np.linalg.norm(facing, axis=1)[:, None]

    def accept(rows, which, distance):
        height = np.abs(((points[rows] - other[which, 0])
                         * facing[which]).sum(-1))
        along = np.abs((normals[rows] * facing[which]).sum(-1)) >= 0.7
        along &= (distance <= floor) | (height >= 0.7 * distance)
        if room is not None:
            along &= distance <= np.maximum(
                least, SAG_SHARE * (sag[of[rows]] + other_sag[which]))
        return along

    on = within(points, other, tolerance, accept)
    share = float(weights[on].sum() / weights.sum())
    return share, bool(on.any() and within(points[on], other, floor).all())


def lie_on_each_other(first, second) -> bool:
    """Whether two walls have a part in common to couple them on."""
    return bool(touching([Wall('a', 'a', 'a', first),
                          Wall('b', 'b', 'b', second)]))


def touching(walls: list[Wall]) -> list[Contact]:
    """Every pair of surfaces of different bodies that touch."""
    import numpy as np

    walls = [wall for wall in walls if len(wall.triangles)]
    if len(walls) < 2:
        return []
    low = np.min([wall.low for wall in walls], axis=0)
    high = np.max([wall.high for wall in walls], axis=0)
    size = float(np.linalg.norm(high - low))
    floor, flat = SIZE_SHARE * size, FLAT_SHARE * size
    keys: dict = {}
    bends: dict = {}
    contacts = []
    for index, first in enumerate(walls):
        for second in walls[index + 1:]:
            if first.body == second.body:
                continue
            small, large = ((first, second)
                            if len(first.triangles) <= len(second.triangles)
                            else (second, first))
            tolerance = max(flat, EDGE_SHARE * _median_edge(small.triangles))
            if np.any(small.low > large.high + tolerance) \
                    or np.any(large.low > small.high + tolerance):
                continue
            # Of the larger one, one triangle in so many stands for the rest.
            step = 1 + len(large.triangles) // (4 * TOUCH_SAMPLES)
            share, exact = max(
                lying(small.triangles, large.triangles, tolerance, floor),
                lying(large.triangles[::step], small.triangles, tolerance,
                      floor))
            if share and not exact:
                # DP-8720. Not at one place: apart by the sag of round
                # facets, or by a gap?
                for wall in (small, large):
                    if wall.key not in bends:
                        bends[wall.key] = sags(wall.triangles)
                one, two = bends[small.key], bends[large.key]
                share, exact = max(
                    lying(small.triangles, large.triangles, tolerance, floor,
                          (one, two, flat)),
                    lying(large.triangles[::step], small.triangles, tolerance,
                          floor, (two[::step], one, flat)))
            if not share:
                continue
            for wall in (first, second):
                if wall.key not in keys:
                    keys[wall.key] = _corner_keys(wall.triangles)
            shared = len(keys[first.key] & keys[second.key])
            # Triangles both bodies draw at the same corners are a contact
            # however small a share of the wall they are (a whole-body skin).
            if shared == 0 and share < TOUCH_SHARE:
                continue
            contacts.append(Contact(
                first.key, second.key, first.name, second.name, first.body,
                second.body, shared, share, tolerance, exact))
    return contacts


#: DP-7561. A side may be left out of the mesh only when no more than this
#: share of its area lies off the surface that is cut in its place: the rims
#: and corners of two separately faceted skins, never a wall of the body.
OFF_SHARE = 0.02
#: How far the two facetings of one face may stand apart, as a share of the
#: longer median triangle edge (the chord sag of a coarse cylinder).
OFF_EDGE_SHARE = 0.1
#: How many points a surface is measured at, about.
OFF_SAMPLES = 4000


#: DP-8286. What makes an interface of two walls that differ in size.
#: DP-8309. Conformal: the faces of a body share one file, and snappyHexMesh
#: keeps two walls apart only where each is a file of its own.
SPLIT_THE_CONTACT = (
    'In the program the bodies come from, make the contact a face of its own, '
    'the same on both bodies, import them again, and make those two faces a '
    'conformal interface.')


def gmsh_remedy(contact, surface_mesh: bool) -> str:
    """What to do with two walls Gmsh cannot be given as a pair."""
    if not surface_mesh:
        return ('Leave them as they are: Gmsh joins the solids of CAD files '
                'where they touch.')
    if contact.exact:
        return ('Leave them as they are: the run joins walls that lie flat on '
                'each other by itself.')
    return ('Import the two bodies again with the same triangles on the wall '
            'they share, or as solids of one STEP file.')


def surface_mesh_files(entries) -> dict:
    """``{geometry id: file name}`` of the imports that are triangles."""
    from pathlib import PurePath

    found = {}
    for entry in entries or ():
        name = PurePath(str(entry.get('source_name') or entry.get('source')
                            or '').replace('\\', '/')).name
        if name.lower().endswith(('.stl', '.obj', '.ply')):
            found[str(entry.get('geometry_id'))] = name
    return found


def share_off(side, kept) -> float:
    """The share of *side*'s area that does not lie on *kept* (0 to 1).

    DP-7561. A snappy mesh is cut by one side of an interface, and the other
    is left out: right only while all of it lies on the side that is cut.
    Every point of *side* is held against the nearest triangle of *kept*: it
    must be near and lie along it. The far face of a plate thinner than its
    triangles are long is near too, but it looks the other way than the
    contact does: where both ways are met, the farther has to coincide.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import mutable, vtkPoints
    from vtkmodules.vtkCommonDataModel import (
        vtkCellArray, vtkPolyData, vtkStaticCellLocator)

    side = np.asarray(side, dtype=float).reshape(-1, 3, 3)
    kept = np.asarray(kept, dtype=float).reshape(-1, 3, 3)
    areas = _areas(side)
    side, areas = side[areas > 0], areas[areas > 0]
    kept = kept[_areas(kept) > 0]
    side_sag, kept_sag = sags(side), sags(kept)
    if not len(side):
        return 0.0
    if not len(kept):
        return 1.0
    if len(side) > 5 * OFF_SAMPLES:
        # Of a fine surface, one triangle in so many stands for the rest.
        step = len(side) // (2 * OFF_SAMPLES)
        side, areas, side_sag = side[::step], areas[::step], side_sag[::step]
    low = np.minimum(side.min(axis=(0, 1)), kept.min(axis=(0, 1)))
    high = np.maximum(side.max(axis=(0, 1)), kept.max(axis=(0, 1)))
    size = float(np.linalg.norm(high - low))
    floor, flat = SIZE_SHARE * size, FLAT_SHARE * size
    reach = max(flat, OFF_EDGE_SHARE * max(_median_edge(side),
                                            _median_edge(kept)))

    points, normals, weights, of = _spread(side, areas, OFF_SAMPLES)

    surface = vtkPolyData()
    corners = vtkPoints()
    corners.SetData(numpy_to_vtk(kept.reshape(-1, 3), deep=1))
    cells = vtkCellArray()
    cells.SetData(3, numpy_to_vtkIdTypeArray(
        np.arange(3 * len(kept), dtype=np.int64), deep=1))
    surface.SetPoints(corners)
    surface.SetPolys(cells)
    locator = vtkStaticCellLocator()
    locator.SetDataSet(surface)
    locator.BuildLocator()
    facing = np.cross(kept[:, 1] - kept[:, 0], kept[:, 2] - kept[:, 0])
    facing /= np.linalg.norm(facing, axis=1)[:, None]
    distance = np.full(len(points), np.inf)
    turn = np.zeros(len(points))
    room = np.zeros(len(points))        # DP-8720: what both facets sag there
    nearest, cell, sub, squared = [0.0] * 3, mutable(0), mutable(0), mutable(0.0)
    for index, point in enumerate(points):
        locator.FindClosestPoint(point, nearest, cell, sub, squared)
        distance[index] = float(squared) ** 0.5
        turn[index] = float(normals[index] @ facing[int(cell)])
        room[index] = side_sag[of[index]] + kept_sag[int(cell)]
    on = (distance <= np.clip(SAG_SHARE * room, flat, reach)) & (np.abs(turn) >= 0.7)
    one, two = on & (turn > 0), on & (turn < 0)
    if one.any() and two.any():
        far = max((one, two), key=lambda part: np.average(
            distance[part], weights=weights[part]))
        on &= ~far | (distance <= floor)
    return float(weights[~on].sum() / weights.sum())
