"""The closed skin of each body, whatever parts its faces were sorted into.

DP-8735. A section fills a body, and a body is seldom one part: an imported
solid lists its faces one by one, a face can be hidden or be in a group of its
own, and one group can hold faces of two bodies. Each part capped alone is an
open sheet. Here the faces are put together again.

A body is what one volume of the geometry list bounds. Surfaces of no volume
belong together where the edge of one is the edge of the other. A face a
person hid is still a face of its body: a body is filled as long as something
of it is shown, and one that is hidden altogether is not. What a skin lacks is
looked for among the other surfaces, and what lies loose on it is another
body's. A skin that does not close is given as it is: the section says so.
"""
from __future__ import annotations

from collections import namedtuple

import numpy as np

from foammesh.rendering.section_fill import _MERGE, _nearlyOne, _triangles

__all__ = ['Net', 'Surface', 'bodySkins', 'filledOf', 'mendedSkin']

#: *data*: its polydata; *body*: the volume it is listed under ('' for none);
#: *shown*: whether it is on screen.
Surface = namedtuple('Surface', 'data body shown')


def _different(rows):
    """The different *rows* in order, and the number of each row among them.

    Not ``np.unique(axis=0)``: this sorts without holding the other threads.
    """
    order = np.lexsort(rows.T[::-1])
    ranked = rows[order]
    first = np.ones(len(rows), bool)
    first[1:] = (ranked[1:] != ranked[:-1]).any(axis=1)
    number = np.empty(len(rows), np.int64)
    number[order] = np.cumsum(first) - 1
    return ranked[first], number


class Net:
    """The triangles of all the surfaces with their edges, points at the same
    place being one, and the pieces each surface falls into. It does not
    depend on what is shown, so it can be kept."""

    def __init__(self, datas):
        found = [_triangles(data) for data in datas]
        starts = np.cumsum([0] + [len(points) for _ids, points in found])
        self.surface = np.repeat(np.arange(len(found)),
                                 [len(ids) for ids, _points in found])
        corners = np.concatenate(
            [ids + start for (ids, _p), start in zip(found, starts)])
        points = np.concatenate([points for _ids, points in found])
        used, corners = np.unique(corners, return_inverse=True)
        self.points, one = _different(points[used] + 0)
        self._take(one[corners.reshape(-1)].reshape(-1, 3))
        loose = np.unique(self.edges[self._odd(slice(None))])
        if len(loose):
            # The rounding of a file's numbers, at the open edges alone.
            size = float(np.linalg.norm(np.ptp(self.points, axis=0)))
            same, _where = _nearlyOne(
                self.points[loose].astype(float), _MERGE * size)
            if same.max() + 1 < len(loose):
                first = np.full(same.max() + 1, -1)
                first[same[::-1]] = loose[::-1]
                one = np.arange(len(self.points))
                one[loose] = first[same]
                self._take(one[self.corners])
        self._cut()

    def _take(self, corners):
        """Take the triangles *corners*, without those that are only a line."""
        solid = ((corners[:, 0] != corners[:, 1])
                 & (corners[:, 1] != corners[:, 2])
                 & (corners[:, 2] != corners[:, 0]))
        self.corners, self.surface = corners[solid], self.surface[solid]
        ends = np.sort(self.corners[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2),
                       axis=1)
        many = len(self.points) + 1
        edges, sides = np.unique(ends[:, 0] * many + ends[:, 1],
                                 return_inverse=True)
        self.edges = np.stack(np.divmod(edges, many), axis=1)
        self.sides = sides.reshape(-1, 3)

    def _odd(self, triangles):
        """For each edge whether an odd number of *triangles* has it."""
        return np.bincount(self.sides[triangles].ravel(),
                           minlength=len(self.edges)) % 2 == 1

    def _joined(self, triangles, through):
        """The number of the connected part each of *triangles* is in, going
        from one to the next over the edges *through*."""
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components

        count, sides = len(triangles), self.sides[triangles]
        row = np.repeat(np.arange(count), 3)
        over = through[sides].ravel()
        links = coo_matrix(
            (np.ones(int(over.sum()), np.int8),
             (row[over], count + sides.ravel()[over])),
            shape=(count + len(self.edges),) * 2)
        return np.unique(connected_components(links, directed=False)[1][
            :count], return_inverse=True)[1].reshape(-1)

    def _cut(self):
        """Cut each surface into pieces: where another surface meets it, and
        where more than two faces meet."""
        uses = np.bincount(self.sides.ravel(), minlength=len(self.edges))
        low = np.full(len(self.edges), len(self.corners))
        high = np.full(len(self.edges), -1)
        of = np.repeat(self.surface, 3)
        np.minimum.at(low, self.sides.ravel(), of)
        np.maximum.at(high, self.sides.ravel(), of)
        self.piece = self._joined(np.arange(len(self.corners)),
                                  (uses == 2) & (low == high))
        self.count = int(self.piece.max()) + 1 if len(self.piece) else 0
        order = np.argsort(self.piece, kind='stable')
        self.members = np.split(order, np.cumsum(np.bincount(
            self.piece, minlength=self.count))[:-1])
        #: The surface of each piece, and the edges it ends at.
        self.owner = np.array([self.surface[m[0]] for m in self.members], int)
        self.rims = []
        for member in self.members:
            sides, times = np.unique(self.sides[member], return_counts=True)
            self.rims.append(sides[times % 2 == 1])

    def pieces(self, surfaces) -> set:
        return set(np.flatnonzero(np.isin(self.owner, list(surfaces)))
                   .tolist())

    def _open(self, pieces):
        loose = np.zeros(len(self.edges), bool)
        for piece in pieces:
            loose[self.rims[piece]] ^= True
        return loose

    def closed(self, pieces) -> bool:
        return bool(pieces) and not self._open(pieces).any()

    def mended(self, pieces, others):
        """*pieces* with those of *others* that fit what is open in them, or
        ``None`` when that does not close them."""
        pieces, loose = set(pieces), self._open(pieces)
        for piece in sorted(set(others) - pieces):
            rim = self.rims[piece]
            if len(rim) and loose[rim].all():
                loose[rim] = False
                pieces.add(piece)
        return pieces if pieces and not loose.any() else None

    def whole(self, pieces, others):
        """The skin *pieces* are of: without what lies loose on it, or with
        what it lacks. ``None`` when it does not close."""
        if self.closed(pieces):
            return pieces
        loose = self._open(pieces)
        held = {piece for piece in pieces if not len(self.rims[piece])
                or not loose[self.rims[piece]].all()}
        if self.closed(held):
            return held
        return self.mended(pieces, others) or (
            self.mended(held, others) if held else None)

    def shells(self, pieces) -> list:
        """The parts of *pieces* that do not touch, each a set of pieces."""
        member = np.concatenate([self.members[piece] for piece in pieces])
        part = self._joined(member, np.ones(len(self.edges), bool))
        found = [set() for _ in range(int(part.max()) + 1)]
        for number, piece in zip(part.tolist(), self.piece[member].tolist()):
            found[number].add(piece)
        return found

    def data(self, pieces):
        from vtkmodules.util.numpy_support import (
            numpy_to_vtk, numpy_to_vtkIdTypeArray)
        from vtkmodules.vtkCommonCore import vtkPoints
        from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

        corners = self.corners[np.sort(np.concatenate(
            [self.members[piece] for piece in pieces]))]
        used, corners = np.unique(corners, return_inverse=True)
        where = vtkPoints()
        where.SetData(numpy_to_vtk(self.points[used], deep=True))
        cells = vtkCellArray()
        cells.SetData(
            numpy_to_vtkIdTypeArray(np.arange(
                0, corners.size + 1, 3, dtype=np.int64), deep=True),
            numpy_to_vtkIdTypeArray(
                corners.reshape(-1).astype(np.int64), deep=True))
        data = vtkPolyData()
        data.SetPoints(where)
        data.SetPolys(cells)
        return data

    def within(self, shell, skin) -> bool:
        """Whether the closed *shell* lies inside the closed *skin*."""
        from vtkmodules.vtkCommonCore import vtkPoints
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

        corner = self.corners[self.members[min(shell)][0]]
        where = vtkPoints()
        where.InsertNextPoint(*self.points[corner].mean(axis=0))
        asked = vtkPolyData()
        asked.SetPoints(where)
        inside = vtkSelectEnclosedPoints()
        inside.SetInputData(asked)
        inside.SetSurfaceData(self.data(skin))
        inside.Update()
        return bool(inside.IsInside(0))


def _groups(net, surfaces) -> list:
    """The surfaces of each volume, and those of none that share an edge."""
    listed: dict = {}
    for index, surface in enumerate(surfaces):
        listed.setdefault(surface.body or (index,), set()).add(index)
    loose = [key for key in listed if isinstance(key, tuple)]
    parent = {key: key for key in loose}

    def top(key):
        while parent[key] != key:
            key = parent[key]
        return key

    at: dict = {}
    for key in loose:
        for edge in np.flatnonzero(net._open(net.pieces(key))).tolist():
            parent[top(key)] = top(at.setdefault(edge, key))
    for key in loose:
        if top(key) != key:
            listed[top(key)] |= listed.pop(key)
    return list(listed.values())


def filledOf(surfaces) -> list:
    """Those of *surfaces* that have faces."""
    return [surface for surface in surfaces
            if surface.data is not None
            and surface.data.GetPolys().GetNumberOfCells()
            + surface.data.GetStrips().GetNumberOfCells()]


def bodySkins(surfaces, net=None) -> list:
    """The surfaces to fill the cut of, one for each body that is shown.

    *net*: the `Net` of the surfaces, which have faces all of them."""
    if net is None:
        surfaces = filledOf(surfaces)
    if len(surfaces) < 2:
        return [surface.data for surface in surfaces if surface.shown]
    if net is None:
        net = Net([surface.data for surface in surfaces])
    everything = set(range(net.count))
    skins, taken = [], set()
    for group in _groups(net, surfaces):
        shown = {index for index in group if surfaces[index].shown}
        if not shown:
            continue
        own, seen = net.pieces(group), net.pieces(shown)
        # What is shown with the hidden faces it needs, else all of the body.
        skin = net.mended(seen, own - seen)
        if skin is None:
            skin = net.whole(own, everything - own)
            if skin is not None and own != seen:
                skin = set().union(*(
                    shell for shell in net.shells(skin) if shell & seen)) \
                    or skin
        if skin is None:
            skins.append((group, own, None))
            continue
        rest = own - skin
        if rest - seen:
            # A hidden wall of a hollow in it.
            for shell in net.shells(rest):
                if net.closed(shell) and net.within(shell, skin):
                    skin = skin | shell
        taken |= skin
        skins.append((group, own, skin))
    found = []
    for group, own, skin in skins:
        if len(group) == 1 and skin in (None, own):
            if skin is None and own <= taken:
                continue                # a wall between bodies that are filled
            found.append(surfaces[next(iter(group))].data)
        elif skin is not None or not own <= taken:
            found.append(net.data(skin or own))
    return found


def mendedSkin(net, shown):
    """The surfaces of *net* with the numbers *shown* as one, closed with the
    others that fit what is open in them; ``None`` when they are closed or
    cannot be."""
    own = net.pieces(shown)
    if net.closed(own):
        return None
    skin = net.mended(own, set(range(net.count)) - own)
    return None if skin is None else net.data(skin)
