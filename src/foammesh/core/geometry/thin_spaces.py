"""Where the space that is meshed is narrow: a thin fin, a narrow gap.

DP-8245. snappyHexMesh takes a cell away when all its corners lie on the
boundary, before it snaps. Where only one cell fits between two walls it takes
that place out of the mesh: of a heat sink with fins of 1.5 mm the cells of
0.92 mm lost four fins in ten, and the check called the mesh fine. Two cells
always fit when they are no larger than half the way across.

The size proposal reads here how fine the surfaces must be (:func:`across`),
and the check of the mesh which narrow places have no cells (:func:`lost`).
Both look at the space the inside points name, told by the closed bodies round
a point (``quality/left_out``): the inside of a body the flow goes round is not
looked at, and neither is what lies beside an open surface.
"""
from __future__ import annotations

import math

import numpy as np

#: The cells that have to fit across for one place never to be taken out.
CELLS = 2
#: Two walls face each other when they are within about 20 degrees.
FACING = 0.94
#: Points looked at on all the surfaces together, and the fewest on each.
SAMPLES, FEWEST = 6_000, 60
#: The share of a surface that may be narrower than the answer of `across`.
SHARE = 0.005
#: Points compared with the mesh, and those of them that are looked at closely.
COMPARED, LOOKED_AT = 100_000, 2_000
#: A place is lost when the mesh ends more than this many cells away from it,
#: and it is narrow when it is less than NARROW of those cells across.
AWAY, NARROW = 2.0, 3.0


class Walls:
    """The surfaces of the model and the space the inside points *seeds* name."""

    def __init__(self, shells, seeds):
        from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

        self.shells = shells
        #: VTK finds no crossing in a part of 1 mm in metres: made one across.
        self._factor = 1.0 / (shells.size or 1.0)
        corners = shells.corners
        self._middle = corners.reshape(-1, 3).mean(axis=0)
        cross = np.cross(corners[:, 1] - corners[:, 0],
                         corners[:, 2] - corners[:, 0])
        length = np.linalg.norm(cross, axis=1)
        self.areas = length / 2
        self.normals = cross / np.where(length > 0, length, 1.0)[:, None]
        self._surface = self._polydata(corners)
        self._locator = vtkStaticCellLocator()
        self._locator.SetDataSet(self._surface)
        self._locator.BuildLocator()
        self._kept = set(shells.space(
            [np.asarray(seed, dtype=float) for seed in seeds]))

    def _unit(self, points):
        return (np.asarray(points, dtype=float) - self._middle) * self._factor

    def _polydata(self, corners):
        from foammesh.core.quality.geometry_fidelity.distance import (
            as_polydata)

        return as_polydata(self._unit(corners).reshape(-1, 3),
                           np.arange(3 * len(corners)).reshape(-1, 3))

    def samples(self, held, count):
        """*count* points spread evenly over the triangles *held*, and the
        triangle of each."""
        reach = np.cumsum(self.areas[held])
        if not len(held) or not reach[-1] > 0:
            return np.zeros((0, 3)), np.zeros(0, dtype=int)
        steps = np.arange(count)
        chosen = held[np.minimum(np.searchsorted(
            reach, (steps + .5) / count * reach[-1]), len(held) - 1)]
        # An even sequence over the unit square, folded into the triangle.
        u, v = (steps * .7548776662 + .5) % 1, (steps * .5698402910 + .5) % 1
        over = u + v > 1
        u, v = np.where(over, 1 - u, u), np.where(over, 1 - v, v)
        a, b, c = np.moveaxis(self.shells.corners[chosen], 1, 0)
        return a + u[:, None] * (b - a) + v[:, None] * (c - a), chosen

    def widths(self, points, triangles, walls):
        """How far it is from each of *points* on *triangles* to the wall that
        faces it across the space that is meshed; ``inf`` with none there.
        *walls* says of every triangle whether the mesh ends at it."""
        from vtkmodules.vtkCommonCore import reference

        found = np.full((len(points), 2), np.inf)
        unit, normals = self._unit(points), self.normals[triangles]
        at, cell = reference(0.0), reference(0)
        where, inner, kind = [0.0] * 3, [0.0] * 3, reference(0)
        reach = 2.0
        for side, sign in enumerate((1.0, -1.0)):
            for index, (point, normal) in enumerate(zip(unit, normals)):
                start = point + sign * 1e-7 * normal
                end = point + sign * reach * normal
                if not self._locator.IntersectWithLine(
                        start.tolist(), end.tolist(), 1e-9, at, where, inner,
                        kind, cell):
                    continue
                met = int(cell.get())
                # Its back faces this one, whichever way it was drawn.
                if walls[met] and abs(float(
                        self.normals[met] @ normal)) >= FACING:
                    found[index, side] = math.dist(point, where) / self._factor
        for side, sign in enumerate((1.0, -1.0)):
            near = np.flatnonzero(np.isfinite(found[:, side]))
            middle = points[near] + sign * normals[near] * (
                found[near, side, None] / 2)
            found[near[~self.meshed(middle)], side] = np.inf
        return found.min(axis=1)

    def meshed(self, points):
        """Which of *points* lie in the space an inside point names."""
        from .zone_cells import inside

        points = np.asarray(points, dtype=float).reshape(-1, 3)
        round_each = [set() for _point in points]
        for number, corners, low, high in self.shells.closed:
            near = np.flatnonzero(((low < points) & (points < high)).all(1))
            if len(near):
                held = inside(self._polydata(corners), self._unit(points[near]))
                for index in near[held]:
                    round_each[index].add(number)
        open_box = [(low, high) for _n, _c, low, high in self.shells.open]
        return np.array([
            frozenset(bodies) in self._kept and not any(
                ((low <= point) & (point <= high)).all()
                for low, high in open_box)
            for bodies, point in zip(round_each, points)], dtype=bool)


def _walls(shells, surfaces):
    """``{name: triangles}`` of the *surfaces* that have some, and which of
    all the triangles belong to one."""
    held = {name: shells.of_patch[uuid] for name, uuid in surfaces.items()
            if len(shells.of_patch.get(uuid, ()))}
    mask = np.zeros(len(shells.corners) if held else 0, dtype=bool)
    for triangles in held.values():
        mask[triangles] = True
    return held, mask


def across(shells, surfaces, seeds) -> dict:
    """``{name: metres}``: how narrow the space that is meshed gets at each of
    *surfaces* (``{name: patch uuid}``, those the mesh ends at)."""
    held, mask = _walls(shells, surfaces)
    if not held or not len(seeds):
        return {}
    walls, found = Walls(shells, seeds), {}
    total = float(walls.areas[mask].sum()) or 1.0
    for name, triangles in held.items():
        share = float(walls.areas[triangles].sum()) / total
        points, chosen = walls.samples(
            triangles, max(FEWEST, int(SAMPLES * share)))
        widths = np.sort(walls.widths(points, chosen, mask))
        if len(widths):
            width = widths[max(1, int(SHARE * len(widths)))]
            if np.isfinite(width):
                found[name] = float(width)
    return found


def lost(shells, surfaces, seeds, centres, sizes, box=None) -> list:
    """The narrow places the mesh has no cells in: one row
    ``{'name', 'width', 'cell', 'place'}`` for each surface that has some.

    *centres* are the middles of the boundary faces of the mesh, where the
    geometry is, and *sizes* the cells there. *box* is the background grid:
    what lies outside it was not to be meshed.
    """
    from scipy.spatial import cKDTree

    held, mask = _walls(shells, surfaces)
    if not held or not len(seeds) or not len(centres):
        return []
    walls, tree, rows = Walls(shells, seeds), cKDTree(centres), []
    total = float(walls.areas[mask].sum()) or 1.0
    for name, triangles in held.items():
        share = float(walls.areas[triangles].sum()) / total
        points, chosen = walls.samples(
            triangles, max(FEWEST, int(COMPARED * share)))
        away, nearest = tree.query(points)
        cell = np.asarray(sizes)[nearest]
        far = away > AWAY * cell
        if box is not None:
            far &= ((points > np.asarray(box[0::2]) + cell[:, None])
                    & (points < np.asarray(box[1::2]) - cell[:, None])
                    ).all(axis=1)
        far = np.flatnonzero(far)
        far = far[::max(1, -(-len(far) // LOOKED_AT))]
        widths = walls.widths(points[far], chosen[far], mask)
        narrow = widths < NARROW * cell[far]
        far, widths = far[narrow], widths[narrow]
        if len(far) < 3:
            continue
        # One in ten may be narrower, where the walls run into each other.
        width = float(np.sort(widths)[len(widths) // 10])
        alike = np.flatnonzero(widths <= width * 1.05)
        one = far[alike[np.argmax(away[far[alike]])]]
        rows.append({'name': name, 'width': width,
                     'cell': float(np.median(cell[far])),
                     'place': [float(value) for value in points[one]]})
    return rows


def of_the_case(case_path, surfaces):
    """The surfaces of the prepared geometry (``left_out._Shells``), or
    ``None`` when it has none of *surfaces* (``{name: patch uuid}``)."""
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.quality.left_out import _Shells

    store = GeometryArtifactStore(case_path)
    shells = _Shells(store.entries(), store._polydata) if surfaces else None
    return shells if shells is not None and any(
        uuid in shells.of_patch for uuid in surfaces.values()) else None
