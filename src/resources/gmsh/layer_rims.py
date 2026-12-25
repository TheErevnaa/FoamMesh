"""Whether the rims of the boundary layer still close a patch without layers.

DP-7621. A patch that grows no layer is rebuilt smaller: its new outline is
the rims of the layer tops round it. A stack deeper than the wall cells at a
corner carries the corner past its neighbours there, and the outline crosses
itself. MEASURED on Gmsh 4.15.2 (a 60 degree sector, 9.93 mm of layers, 2 mm
cells): Gmsh splits the edges that cross and tries again without end, so the
surface pass never finished (stopped after 1,000 s). The outline is therefore
read before that patch is meshed, and with it the share of the stack at which
it still closes. Needs numpy, but not Gmsh.
"""
from __future__ import annotations

import numpy as np

#: Halvings of the stack when looking for the share that still closes.
HALVINGS = 12


def _sides(one, other, points):
    """Which side of the lines *one*-*other* the *points* lie on."""
    along, off = other - one, points - one
    return along[..., 0] * off[..., 1] - along[..., 1] * off[..., 0]


def outline_crosses(points, edges) -> bool:
    """True when two *edges* that share no point pass through each other."""
    low = np.minimum(points[edges[:, 0]], points[edges[:, 1]])
    high = np.maximum(points[edges[:, 0]], points[edges[:, 1]])
    order = np.argsort(low[:, 0])
    starts = low[order, 0]
    for place, index in enumerate(order):
        # Only the edges that begin before this one ends can meet it.
        stop = int(np.searchsorted(starts, high[index, 0], side='right'))
        others = order[place + 1:stop]
        others = others[(low[others, 1] <= high[index, 1])
                        & (high[others, 1] >= low[index, 1])]
        if not len(others):
            continue
        a, b = edges[index]
        pairs = edges[others]
        pairs = pairs[~np.isin(pairs, (a, b)).any(axis=1)]
        if not len(pairs):
            continue
        one, other = points[pairs[:, 0]], points[pairs[:, 1]]
        first = _sides(points[a], points[b], one)
        second = _sides(points[a], points[b], other)
        third = _sides(one, other, points[a])
        fourth = _sides(one, other, points[b])
        if ((first * second < 0.0) & (third * fourth < 0.0)).any():
            return True
    return False


def share_that_closes(base, top, edges):
    """The share of the stack at which the outline stops closing its patch.

    *base* and *top* are the places of the outline's nodes at the wall and at
    the top of the layer, ``(nodes, 3)``; *edges* are pairs of indices into
    them. ``None`` where the outline holds all the way up, or where it does
    not hold at the wall either, which a thinner layer would not mend.
    """
    base, top = np.asarray(base, float), np.asarray(top, float)
    edges = np.asarray(edges, dtype=np.int64).reshape(-1, 2)
    if len(edges) < 3:
        return None
    # The patch is flat, or it could not have been rebuilt (DP-6439).
    centre = base.mean(axis=0)
    axes = np.linalg.svd(base - centre, full_matrices=False)[2][:2]
    low, high = (base - centre) @ axes.T, (top - centre) @ axes.T
    before = low[edges[:, 1]] - low[edges[:, 0]]

    def fails(share):
        here = low + share * (high - low)
        after = here[edges[:, 1]] - here[edges[:, 0]]
        # An edge that runs backwards is a corner carried past its neighbour.
        return bool(((before * after).sum(axis=1) < 0.0).any()) \
            or outline_crosses(here, edges)

    if not fails(1.0) or fails(0.0):
        return None
    holds, crossed = 0.0, 1.0
    for _step in range(HALVINGS):
        middle = (holds + crossed) / 2.0
        if fails(middle):
            crossed = middle
        else:
            holds = middle
    return holds
