"""The closed bodies the fluid goes round: how thin they are, and how much of
them the mesh leaves standing.

A flat sided body has no curvature and no gap, which is all the size field
measures: a post of 40 mm in a duct was given cells of 57 mm and came out as a
sheet of two faces, a plate of 5 mm lost a fifth of itself, and the check
called both meshes good. The size proposal reads here how thin each body is
(:func:`across`), and the check of the mesh how much of a body the cells have
filled (:func:`filled`).

A body is one closed skin of the prepared surfaces. The fluid goes round it
when the space beside it is meshed and the space in it is not.
"""
from __future__ import annotations

import math

import numpy as np

#: Two flat sides are across from each other within about 6 degrees. The two
#: sides of a wing run into each other at more than that near its sharp edge,
#: where no size would hold it.
FACING = 0.995
#: Points looked at on one body, and on all of them together.
SAMPLES, SAMPLES_IN_ALL = 400, 20_000
FEWEST = 40
#: The share of its surface a body has to be this thin at.
SHARE = 0.05
#: Points spread through a body to see how much of it the mesh fills.
WITHIN = 600
#: A body has not got its shape when more than this share of it is mesh.
LOST = 0.1


class Body:
    """One closed skin: its number, its triangles and points in it."""

    def __init__(self, shells, number, corners, low, high):
        self.number, self.corners = number, corners
        self.low, self.high = low, high
        self.triangles = np.flatnonzero(shells.shell == number)
        self._middle = (low + high) / 2
        # VTK finds no crossing in a part of 1 mm in metres: made one across.
        self._factor = 1.0 / (float((high - low).max()) or 1.0)

    def _unit(self, points):
        return (np.asarray(points, dtype=float) - self._middle) * self._factor

    def _polydata(self):
        from foammesh.core.quality.geometry_fidelity.distance import (
            as_polydata)

        return as_polydata(self._unit(self.corners).reshape(-1, 3),
                           np.arange(3 * len(self.corners)).reshape(-1, 3))

    def holds(self, points):
        """Which of *points* lie in the body."""
        from .zone_cells import inside

        return inside(self._polydata(), self._unit(points))

    def thickness(self, count=SAMPLES) -> tuple:
        """``(metres, points)``: how thick the body is where it is thinnest
        from one flat side to the other, ``inf`` when nothing faces anything,
        and some points in the middle of it there."""
        from vtkmodules.vtkCommonCore import reference
        from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

        cross = np.cross(self.corners[:, 1] - self.corners[:, 0],
                         self.corners[:, 2] - self.corners[:, 0])
        length = np.linalg.norm(cross, axis=1)
        normals = cross / np.where(length > 0, length, 1.0)[:, None]
        reach = np.cumsum(length)
        if not len(reach) or not reach[-1] > 0:
            return math.inf, np.zeros((0, 3))
        steps = np.arange(count)
        chosen = np.minimum(np.searchsorted(
            reach, (steps + .5) / count * reach[-1]), len(reach) - 1)
        # An even sequence over the unit square, folded into the triangle.
        u, v = (steps * .7548776662 + .5) % 1, (steps * .5698402910 + .5) % 1
        over = u + v > 1
        u, v = np.where(over, 1 - u, u), np.where(over, 1 - v, v)
        a, b, c = np.moveaxis(self._unit(self.corners[chosen].reshape(
            -1, 3)).reshape(-1, 3, 3), 1, 0)
        points = a + u[:, None] * (b - a) + v[:, None] * (c - a)
        surface, locator = self._polydata(), vtkStaticCellLocator()
        locator.SetDataSet(surface)
        locator.BuildLocator()
        at, cell, kind = reference(0.0), reference(0), reference(0)
        where, inner = [0.0] * 3, [0.0] * 3
        found = np.full((2, count), np.inf)
        ends = np.zeros((2, count, 3))
        for side, sign in enumerate((1.0, -1.0)):
            for index, (point, normal) in enumerate(zip(
                    points, normals[chosen])):
                if locator.IntersectWithLine(
                        (point + sign * 1e-7 * normal).tolist(),
                        (point + sign * 2.0 * normal).tolist(), 1e-9, at,
                        where, inner, kind, cell) and abs(float(
                            normals[int(cell.get())] @ normal)) >= FACING:
                    found[side, index] = math.dist(point, where)
                    ends[side, index] = where
        middles = (points[None] + ends) / 2
        met = np.isfinite(found)
        if met.any():
            from .zone_cells import inside

            held = np.zeros_like(met)
            held[met] = inside(surface, middles[met])
            found[~held] = np.inf
        widths = found.min(axis=0)
        order = np.argsort(widths, kind='stable')
        width = widths[order[max(0, math.ceil(SHARE * count) - 1)]]
        if not np.isfinite(width):
            return math.inf, np.zeros((0, 3))
        near = order[:max(1, int(np.searchsorted(
            widths[order], width * 1.001)))][::max(1, count // 40)][:8]
        side = found[:, near].argmin(axis=0)
        return float(width) / self._factor, (
            middles[side, near] / self._factor + self._middle)


def _kept(shells, seeds, outside) -> set:
    """The spaces that are meshed: those of the region points *seeds*, and
    round every body when *outside* (an outer domain). With neither, the
    space next to the outermost skins that hold others."""
    kept = set(shells.space([np.asarray(seed, float) for seed in seeds]))
    if outside:
        kept.add(frozenset())
    if kept:
        return kept
    middles = [corners[0].mean(axis=0) for _n, corners, _l, _h
               in shells.closed]
    round_each = shells.space(middles)
    for (number, *_rest), others in zip(shells.closed, round_each):
        if not others - {number} and any(
                number in spaces and other[0] != number
                for other, spaces in zip(shells.closed, round_each)):
            kept.add(frozenset({number}))
    return kept


def obstacles(shells, walls, seeds, outside=False) -> list:
    """The bodies the fluid goes round, each with its :attr:`width`.

    *walls* are the surfaces the mesh ends at, ``{name: patch uuid}``: a body
    with another surface (a zone, an interface) is none. *shells* is what
    ``thin_spaces.of_the_case`` gives.
    """
    ends = np.zeros(len(shells.corners), dtype=bool)
    for uuid in walls.values():
        ends[shells.of_patch.get(uuid, np.zeros(0, int))] = True
    kept = _kept(shells, seeds, outside)
    found = []
    count = max(FEWEST, min(SAMPLES, SAMPLES_IN_ALL // max(
        1, len(shells.closed))))
    for number, corners, low, high in shells.closed:
        body = Body(shells, number, corners, low, high)
        if not ends[body.triangles].all():
            continue
        body.width, middles = body.thickness(count)
        spaces = shells.space(list(middles)) if len(middles) else ()
        if spaces and sum(space not in kept and space - {number} in kept
                          for space in spaces) * 2 > len(spaces):
            body.names = [name for name, uuid in walls.items()
                          if len(np.intersect1d(
                              shells.of_patch.get(uuid, ()),
                              body.triangles))]
            found.append(body)
    return found


def across(shells, walls, seeds, outside=False) -> dict:
    """``{name: metres}``: how thin the thinnest body with a surface *name*
    is, of the bodies the fluid goes round (:func:`obstacles`)."""
    found = {}
    for body in obstacles(shells, walls, seeds, outside):
        for name in body.names:
            found[name] = min(found.get(name, math.inf), body.width)
    return found


def filled(shells, walls, seeds, skin, box=None, outside=False) -> list:
    """The bodies the mesh runs through: ``{'name', 'share', 'width'}``.

    *skin* is the boundary of the mesh as a closed surface (``polydata``),
    where the geometry is: a point in the body that lies in it has a cell of
    the mesh. *share* is how much of the body that is. *box* is the background
    grid; what of a body lies outside it was not to be meshed round.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    from .zone_cells import inside

    low, high = np.reshape(skin.GetBounds(), (3, 2)).T
    middle, factor = (low + high) / 2, 1.0 / (float((high - low).max()) or 1.)
    held = vtkPolyData()
    held.ShallowCopy(skin)
    corners = type(skin.GetPoints())()
    corners.SetData(numpy_to_vtk((vtk_to_numpy(
        skin.GetPoints().GetData()) - middle) * factor, deep=True))
    held.SetPoints(corners)
    rows = []
    for body in obstacles(shells, walls, seeds, outside):
        points = np.stack([
            body.low[axis] + (body.high[axis] - body.low[axis])
            * ((np.arange(8 * WITHIN) + .5) * step % 1)
            for axis, step in enumerate((
                .8191725134, .6710436067, .5497004779))], axis=1)
        points = points[body.holds(points)][:WITHIN]
        if box is not None and len(points):
            points = points[((points > np.asarray(box[0::2]))
                             & (points < np.asarray(box[1::2]))).all(axis=1)]
        if len(points) < 20:
            continue
        share = float(inside(held, (points - middle) * factor).mean())
        rows.append({'name': body.names, 'share': share,
                     'width': body.width})
    return rows
