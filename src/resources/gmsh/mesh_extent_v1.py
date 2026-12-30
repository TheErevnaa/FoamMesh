"""The size of a mesh: the volume of its cells, how many are inside out, the
smallest one, and the area of each named surface.

DP-9464. A mesh whose nodes were moved has every node and every cell still: a
count cannot tell it from the right one. Both the mesh in the session and the
file read back are measured, and the two are compared.
"""
from __future__ import annotations

import numpy as np

#: Corner nodes of a cell -> the tetrahedra it is cut in.
CUTS = {4: ((0, 1, 2, 3),),
        5: ((0, 1, 2, 4), (0, 2, 3, 4)),
        6: ((0, 1, 2, 3), (1, 2, 3, 4), (2, 5, 3, 4)),
        8: ((0, 1, 3, 4), (1, 2, 3, 6), (1, 3, 4, 6), (1, 6, 4, 5),
            (3, 4, 6, 7))}
#: The total of all surfaces, beside those with a name.
ALL = ''


class Extent:
    def __init__(self, gmsh):
        self.gmsh, self.kinds = gmsh, {}
        self.cells, self.areas, self.least = {}, {}, None
        names, places, _uv = gmsh.model.mesh.getNodes(
            returnParametricCoord=False)
        names = np.asarray(names, dtype=np.int64)
        order = np.argsort(names)
        self.names = names[order]
        self.places = np.asarray(places, dtype=float).reshape(-1, 3)[order]

    def _corners(self, kind, nodes, dim):
        """The corners of the elements of one Gmsh type, or ``None``."""
        if kind not in self.kinds:
            found = self.gmsh.model.mesh.getElementProperties(kind)
            self.kinds[kind] = found[1], found[3], found[5]
        own, width, corners = self.kinds[kind]
        if own != dim or not len(nodes):
            return None
        rows = np.asarray(nodes, dtype=np.int64).reshape(-1, width)
        return self.places[np.searchsorted(self.names, rows[:, :corners])]

    def add_cells(self, kind, nodes) -> None:
        """A format may turn every cell of a type round, so the few are taken
        for the ones inside out, whichever way they lie."""
        kind = int(kind)
        spots = self._corners(kind, nodes, 3)
        if spots is None or spots.shape[1] not in CUTS:
            return
        size = np.zeros(len(spots))
        for a, b, c, d in CUTS[spots.shape[1]]:
            size += np.einsum(
                'nx,nx->n', np.cross(spots[:, b] - spots[:, a],
                                     spots[:, c] - spots[:, a]),
                spots[:, d] - spots[:, a]) / 6
        if size.sum() < 0:
            size = -size
        held = self.cells.setdefault(kind, [0., 0])
        held[0] += float(size.sum())
        held[1] += int((size <= 0).sum())
        least = float(size.min())
        self.least = least if self.least is None else min(self.least, least)

    def add_faces(self, kind, nodes, names=()) -> None:
        spots = self._corners(int(kind), nodes, 2)
        if spots is None:
            return
        across = np.zeros((len(spots), 3))
        for at in range(1, spots.shape[1] - 1):
            across += np.cross(spots[:, at] - spots[:, 0],
                               spots[:, at + 1] - spots[:, 0]) / 2
        size = float(np.linalg.norm(across, axis=1).sum())
        for name in {ALL, *names}:
            self.areas[name] = self.areas.get(name, 0.) + size

    def result(self) -> dict:
        return {'cells': self.cells, 'least': self.least, 'areas': self.areas}


def group_names(gmsh, dim, tag) -> list:
    return [name for name in (
        gmsh.model.getPhysicalName(dim, group) for group in
        gmsh.model.getPhysicalGroupsForEntity(dim, tag)) if name]


def measured(gmsh, blocks) -> dict:
    """What :class:`Extent` reads of *blocks*, ``(dim, tag, [(type, tags,
    nodes)])``; ``{}`` where that cannot be read: the counts are compared all
    the same, and measuring must not stop a file from being written."""
    try:
        extent = Extent(gmsh)
        for dim, tag, items in blocks:
            for kind, _tags, nodes in items:
                if dim == 3:
                    extent.add_cells(kind, nodes)
                elif dim == 2:
                    extent.add_faces(kind, nodes, group_names(gmsh, dim, tag))
        return extent.result()
    except Exception:                                        # noqa: BLE001
        return {}
