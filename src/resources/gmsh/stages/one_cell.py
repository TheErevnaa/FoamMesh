"""Bodies that were extruded or revolved one cell thick (DP-9487).

Every cell of one stands on a face in front and on one behind: that is what
OpenFOAM's 2D and wedge cases need, and it is lost when a repair puts a point
between the two. Where a face that touches its axis was revolved, the cells
there are thin by nature: MEASURED (a wedge of 5 degrees, 18 of its triangles
with a corner on the axis and 17 with a side), 35 of 360 cells looked flat to
the repair, which made 471 cells of them.
"""
from __future__ import annotations

import numpy as np

QUAD, HEX = 3, 5
#: The kind of a cell by how many corners a triangle has on the axis.
TET, PRISM, PYRAMID, TRIANGLE = 4, 6, 7, 2


def _count(gmsh, dim, tag) -> int:
    return sum(map(len, gmsh.model.mesh.getElements(dim, tag)[1]))


def swept_once(gmsh, tag) -> bool:
    """Whether the volume has one layer of cells between two of its faces: no
    node inside, and on each of the two one element for each cell."""
    if len(gmsh.model.mesh.getNodes(3, tag)[0]):
        return False
    cells = _count(gmsh, 3, tag)
    return cells > 0 and sum(_count(gmsh, 2, face) == cells
               for face in gmsh.model.getAdjacencies(3, tag)[1]) >= 2


def any_swept_once(gmsh) -> bool:
    return any(swept_once(gmsh, tag) for _d, tag in gmsh.model.getEntities(3))


def _pieces(row, places):
    """The two triangles a quadrangle of corner numbers 0 to 3 is cut in: the
    better cut. ``None`` where neither has two triangles with an area."""
    def area(a, b, c):
        return np.cross(places[row[b]] - places[row[a]],
                        places[row[c]] - places[row[a]])

    whole = area(0, 1, 2) + area(0, 2, 3)
    best = max((((0, 1, 2), (0, 2, 3)), ((0, 1, 3), (1, 2, 3))),
               key=lambda cut: min(area(*one) @ whole for one in cut))
    return best if min(area(*one) @ whole for one in best) > 0 else None


def _cell(front, back):
    """The cell between two triangles that share the corners on the axis."""
    on = [at for at in range(3) if front[at] == back[at]]
    if not on:
        return PRISM, [*front, *back]
    if len(on) == 1:
        at = on[0]
        b, c = (at + 1) % 3, (at + 2) % 3
        return PYRAMID, [front[b], front[c], back[c], back[b], front[at]]
    if len(on) == 2:
        off, = set(range(3)) - set(on)
        return TET, [*front, back[off]]
    return None, None


def _volume(kind, nodes, places):
    at = [places[node] for node in nodes]
    cuts = {TET: ((0, 1, 2, 3),), PYRAMID: ((0, 1, 2, 4), (0, 2, 3, 4)),
            PRISM: ((0, 1, 2, 3), (1, 2, 3, 4), (2, 5, 3, 4))}[kind]
    return sum(np.cross(at[b] - at[a], at[c] - at[a]) @ (at[d] - at[a])
               for a, b, c, d in cuts)


#: The same cell, the other way round.
TURNED = {TET: (0, 2, 1, 3), PYRAMID: (0, 3, 2, 1, 4),
          PRISM: (3, 4, 5, 0, 1, 2)}


def cut_on_axis(gmsh) -> int:
    """Cut the quadrangles of a revolved face that touch the axis with one
    corner. Gmsh makes a hexahedron of such a one with two corners in one
    place, which has no quality and which OpenFOAM cannot read (DP-8904)."""
    mesh, count = gmsh.model.mesh, 0
    for _dim, tag in gmsh.model.getEntities(3):
        if HEX not in mesh.getElementTypes(3, tag) or not swept_once(
                gmsh, tag):
            continue
        tags, ends = mesh.getElementsByType(HEX, tag)
        rows = np.asarray(ends, dtype=np.int64).reshape(-1, 8)
        poor = np.flatnonzero((rows[:, :4] == rows[:, 4:]).any(axis=1))
        if not len(poor):
            continue
        places = {node: np.asarray(mesh.getNode(node)[0]) for node in
                  np.unique(rows[poor]).tolist()}
        gone, cells, skin = [], {}, {}
        for number in poor.tolist():
            front, back = rows[number, :4].tolist(), rows[number, 4:].tolist()
            cut = _pieces(front, places)
            made = [_cell([front[at] for at in one], [back[at] for at in one])
                    for one in cut or ()]
            if not made or any(kind is None for kind, _nodes in made):
                continue
            gone.append(tags[number])
            for kind, nodes in made:
                if _volume(kind, nodes, places) < 0:
                    nodes = [nodes[at] for at in TURNED[kind]]
                cells.setdefault(kind, []).extend(nodes)
            for side in front, back:
                skin[tuple(sorted(side))] = [
                    {side[at] for at in one} for one in cut]
        if not gone:
            continue
        mesh.removeElements(3, tag, gone)
        for kind, nodes in cells.items():
            mesh.addElementsByType(tag, kind, [], nodes)
        for face in gmsh.model.getAdjacencies(3, tag)[1]:
            _cut_face(mesh, int(face), skin)
        count += len(gone)
    return count


def _cut_face(mesh, face, skin) -> None:
    if QUAD not in mesh.getElementTypes(2, face):
        return
    tags, ends = mesh.getElementsByType(QUAD, face)
    gone, new = [], []
    for tag, row in zip(tags, np.asarray(ends).reshape(-1, 4).tolist()):
        for three in skin.get(tuple(sorted(row)), ()):
            new += [node for node in row if node in three]
            gone.append(tag)
    if gone:
        mesh.removeElements(2, face, sorted(set(gone)))
        mesh.addElementsByType(face, TRIANGLE, [], new)
