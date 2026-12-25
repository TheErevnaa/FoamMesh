"""The nodes "all quads" puts on the edges of read surfaces (DP-8530).

Gmsh splits a triangle into three quadrangles by a node on each edge and one
inside, and puts those of an edge on the shape. The borders between the patches
of a read body follow its triangles, and are crooked where they cross a flat or
round place. MEASURED (4.15.2, three bodies read from triangles): there the
node lay up to 0.31 of the edge beside it, quadrangles of thin triangles were
folded (down to -0.98), and the volume was refused ("overlapping facets") or
had inverted cells.

In the middle of its edge a node lies on the triangle there was, and the
quadrangles are as sound as that. So those that lie far beside go there, and
those of a quadrangle that is folded or nearly so.
"""
from __future__ import annotations

import numpy as np

QUAD = 3
#: Of the edge. On an arc that is a turn of 45 degrees from node to node.
BESIDE = .1
#: ``minSICN`` of a quadrangle that is as good as folded.
FOLDED = .15
ROUNDS = 10


def _pieces(quads):
    """``(corner, middle, inside, middle)`` of each quadrangle, or ``None``
    where they are not the thirds or quarters of other elements.

    Gmsh writes the pieces of one element one after another; the node inside
    is the only one they share.
    """
    out, at, rows = [], 0, quads.tolist()
    names, count = np.unique(quads, return_counts=True)
    count = dict(zip(names.tolist(), count.tolist()))
    while at < len(rows):
        shared = set(rows[at]).intersection(*rows[at + 1:at + 3])
        if len(shared) != 1:
            return None
        inside = shared.pop()
        pieces = rows[at:at + count[inside]]
        if len(pieces) not in (3, 4) or any(
                inside not in piece for piece in pieces):
            return None
        for piece in pieces:
            turn = piece.index(inside) - 2
            out.append([piece[(n + turn) % 4] for n in range(4)])
        at += len(pieces)
    return np.array(out, dtype=np.int64)


def straighten(gmsh) -> int:
    """After a surface pass that split: how many nodes of the read surfaces
    were put in the middle of their edge."""
    from round_patches import remeshed_facets
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    mesh, tags, found = gmsh.model.mesh, [], []
    for surface in remeshed_facets(gmsh):
        some, nodes = mesh.getElementsByType(QUAD, surface)
        pieces = _pieces(np.asarray(nodes, dtype=np.int64).reshape(-1, 4)) \
            if len(some) else None
        if pieces is not None:
            tags.append(np.asarray(some))
            found.append(pieces)
    if not found:
        return 0
    tags, pieces = np.concatenate(tags), np.concatenate(found)
    nodes, places, _p = mesh.getNodes(-1, -1, returnParametricCoord=False)
    order = np.argsort(nodes)
    names, at = np.unique(pieces, return_inverse=True)
    at = at.reshape(-1, 4)
    points = np.asarray(places, dtype=float).reshape(-1, 3)[
        order[np.searchsorted(nodes, names, sorter=order)]]
    # The two corners of the edge each middle lies on.
    middle = np.concatenate([at[:, 1], at[:, 3]])
    corner = np.concatenate([at[:, 0], at[:, 0]])
    low = np.full(len(names), len(names))
    high = np.full(len(names), -1)
    np.minimum.at(low, middle, corner)
    np.maximum.at(high, middle, corner)
    edge = high > low
    straight = points.copy()
    straight[edge] = (points[low[edge]] + points[high[edge]]) / 2
    long = np.linalg.norm(points[high[edge]] - points[low[edge]], axis=1)
    wrong = np.zeros(len(names), dtype=bool)
    wrong[edge] = np.linalg.norm(points[edge] - straight[edge],
                                 axis=1) > BESIDE * long
    # The one inside lies in the middle of the corners round it.
    inside = np.zeros(len(names), dtype=bool)
    inside[at[:, 2]] = True
    straight[inside] = 0
    np.add.at(straight, at[:, 2], points[at[:, 0]])
    straight[inside] /= np.bincount(at[:, 2], minlength=len(names))[
        inside, None]
    done = np.zeros(len(names), dtype=bool)
    for _round in range(ROUNDS):
        # With a middle go the insides beside it.
        near = wrong[at[:, 1]] | wrong[at[:, 3]]
        wrong[at[near, 2]] = True
        for one in np.flatnonzero(wrong & ~done).tolist():
            mesh.setNode(int(names[one]), straight[one].tolist(), [])
        done |= wrong
        good = np.asarray(mesh.getElementQualities(tags, 'minSICN'))
        folded = np.isin(at[:, 2], at[~(good > FOLDED), 2])
        before = int(done.sum())
        wrong[at[folded][:, 1:].ravel()] = True
        if int((wrong | done).sum()) == before:
            break
    return int((done & edge).sum())
