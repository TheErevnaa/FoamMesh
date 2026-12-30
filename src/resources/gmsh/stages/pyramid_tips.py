"""The tips of the pyramids Gmsh puts on quadrangles (DP-8298, DP-8445).

Gmsh starts them flat and moves their tips into the volume. Its fast smoother
(``Mesh.OptimizePyramids`` 0, Gmsh's own default) pushes some through the cells
opposite: those then lie in others, and Gmsh turns them round, so that every
volume reads positive. Its other one (1) does not, and is no way out. MEASURED
(4.15.2, a cylinder of 1 x 2 m, all quads, 114,000 to 289,000 cells): 876
tetrahedra of no thickness left where the fast one leaves none, mean quality
0.27 for 0.47, four times the time, and the end of Gmsh (signal 11) in 4 of 17
passes: its "Optimize" comes to edges of those cells whose neighbours it has
freed.

So the fast one runs, and the few tips it pushed too far are put where all
their cells have a volume again. MEASURED: that is done before Gmsh optimises
the cells. After it each tip has fewer and flatter cells round it, and there
is no such place for up to 20 cells of 213,000; before it there was for all of
them, in all of 8 models, in 1 s of 14.
"""
from __future__ import annotations

from contextlib import contextmanager
from itertools import combinations

import numpy as np

from .one_cell import cut_on_axis, swept_once

TET, PYRAMID = 4, 7
#: The sides of a cell, seen from outside.
TET_SIDES = ((0, 2, 1), (0, 1, 3), (0, 3, 2), (1, 2, 3))
PYRAMID_SIDES = ((0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4))
#: A pyramid on a bent quadrangle is right when all four of these are.
CORNERS = ((0, 1, 2, 4), (0, 2, 3, 4), (0, 1, 3, 4), (1, 2, 3, 4))
#: Six times the volume over the longest side cubed: flat below it.
FLAT = 1e-6
ROUNDS = 30
#: What a pass does once the cells are there.
AFTER = ('Mesh.Optimize', 'Mesh.OptimizeNetgen', 'Mesh.SubdivisionAlgorithm')
QUADS = frozenset((3, 10, 16, 36, 37, 38))


def expected(gmsh) -> bool:
    """Whether the volume pass may come to a surface of quadrangles: there is
    one, or there are no surface cells yet."""
    kinds = {int(kind) for kind in gmsh.model.mesh.getElementTypes(2)}
    return not kinds or bool(kinds & QUADS)


@contextmanager
def mended(gmsh, quads=True):
    """Round the volume pass for cells of order 1: the tips are seen to
    between the making of the cells and all Gmsh does to them. A pass of
    dimension 0 does the rest of it, and nothing before. *quads*: a body has
    quadrangles on its surface, and not only its layers on their sides."""
    get, put, mesh = (gmsh.option.getNumber, gmsh.option.setNumber,
                      gmsh.model.mesh)
    held = {name: get(name) for name in AFTER}
    try:
        for name in held:
            put(name, 0)
        yield
        cut_on_axis(gmsh)                                       # DP-9487
        found = mend(gmsh)
    finally:
        for name, value in held.items():
            put(name, value)
    if any(held.values()):
        mesh.generate(0)
    if found['left']:
        # Gmsh turned them so that their volumes read positive.
        found['left'] = mend(gmsh)['left']
    if quads:
        from .pockets import refill
        flat = refill(gmsh)                                 # DP-8475
        if flat['poor']:
            gmsh.logger.write(FLAT_SAID.format(**flat), 'info')
            found['left'] = min(found['left'], flat['left'])
    if found['cells']:
        gmsh.logger.write(SAID.format(**found), 'info')


SAID = ('cells beside pyramids that lay in others: {cells}; nodes moved: '
        '{moved}; cells that still do: {left}')
FLAT_SAID = ('flat or inverted cells whose surroundings were filled anew: '
             '{poor}; still flat: {left}')


def _tags(gmsh, tag, kind):
    return np.asarray(gmsh.model.mesh.getElementsByType(kind, tag)[0],
                      dtype=np.int64)


def _cells(gmsh, tag, kind):
    tags, nodes = gmsh.model.mesh.getElementsByType(kind, tag)
    return np.asarray(nodes, dtype=np.int64).reshape(-1, 4 if kind == TET
                                                     else 5)


def _turned(tets, pyramids):
    """Which cells lie the wrong way round among their neighbours.

    Two cells on the two sides of a face see it turned opposite ways. Where
    they see it the same way one lies in the other, whatever its volume says.
    """
    sides = np.concatenate([tets[:, TET_SIDES].reshape(-1, 3),
                            pyramids[:, PYRAMID_SIDES].reshape(-1, 3)])
    owner = np.concatenate([np.repeat(np.arange(len(tets)), 4),
                            len(tets) + np.repeat(np.arange(len(pyramids)), 4)])
    a, b, c = sides.T
    even = ((a < b).astype(int) + (b < c) + (c < a)) == 2
    low = np.sort(sides, axis=1)
    order = np.lexsort(low.T[::-1])
    low, owner, even = low[order], owner[order], even[order]
    same = np.flatnonzero((low[1:] == low[:-1]).all(axis=1))
    one, two = owner[same], owner[same + 1]
    wrong = even[same] == even[same + 1]
    count = len(tets) + len(pyramids)
    turned = np.zeros(count, dtype=bool)
    if not wrong.any():
        return turned
    # The parts whose cells agree, and which way round each part lies.
    part = np.arange(count)
    first, second = one[~wrong], two[~wrong]
    while True:
        lower = part.copy()
        np.minimum.at(lower, part[first], part[second])
        np.minimum.at(lower, part[second], part[first])
        lower = lower[lower]
        lower = lower[part]
        if (lower == part).all():
            break
        part = lower
    near: dict = {}
    for left, right in {(int(x), int(y)) for x, y in
                        zip(part[one[wrong]], part[two[wrong]])}:
        near.setdefault(left, set()).add(right)
        near.setdefault(right, set()).add(left)
    names, sizes = np.unique(part, return_counts=True)
    way = {}
    for start in names[np.argsort(-sizes, kind='stable')].tolist():
        if start in way or start not in near:
            continue
        way[start], queue = False, [start]
        while queue:
            here = queue.pop()
            for other in near[here]:
                if other not in way:
                    way[other] = not way[here]
                    queue.append(other)
    back = [name for name, is_back in way.items() if is_back]
    return np.isin(part, back)


BOX = np.concatenate([np.eye(3), -np.eye(3)])
_FOURS = {9: np.array(list(combinations(range(9), 4)))}
#: The last of five, with three of the four others.
_SWAPS = np.array([(*three, 4) for three in combinations(range(4), 3)])


def _highest(normals, offsets, start, reach):
    """The place in a box round *start* farthest above all planes, and how far.

    ``normals @ x - offsets`` is the height over each. A linear programme in
    four unknowns: the place rests on four planes, and one that is too high
    takes the place of one of them, until none is (DP-8531: all fours of up to
    20 planes were solved before, 27 s of 95).
    """
    planes = len(normals)
    rows = np.zeros((planes + 6, 4))
    rows[:planes, :3], rows[:planes, 3] = normals, -1
    rows[planes:, :3] = BOX
    right = np.concatenate([offsets, BOX @ start - reach])
    held = list(range(planes, planes + 6)) + np.argsort(
        normals @ start - offsets)[:3].tolist()
    fours = _FOURS[len(held)] if len(held) in _FOURS else np.array(
        list(combinations(range(len(held)), 4)))
    held = np.array(held)
    fours, best, seen = held[fours], None, set()
    for _step in range(100):
        square = rows[fours]
        fine = np.abs(np.linalg.det(square)) > 1e-9
        fours, square = fours[fine], square[fine]
        if not len(fours):
            break
        places = np.linalg.solve(square, right[fours][..., None])[..., 0]
        kept = (places @ rows[held].T - right[held] >= -1e-9 * reach).all(axis=1)
        if not kept.any():
            break
        fours, places = fours[kept], places[kept]
        top = int(np.argmax(places[:, 3]))
        best = places[top]
        short = rows @ best - right
        worst = int(np.argmin(short))
        rest = tuple(sorted(fours[top].tolist()))
        if short[worst] >= -1e-7 * reach or worst in rest or rest in seen:
            break
        seen.add(rest)
        held = np.array([*rest, worst])
        fours = held[_SWAPS]
    if best is not None:
        best[3] = (normals @ best[:3] - offsets).min()
    return best


def _volumes(points, corners):
    a, b, c, d = (points[corners[:, i]] for i in range(4))
    six = np.einsum('ij,ij->i', np.cross(b - a, c - a), d - a)
    longest = np.max([np.linalg.norm(p - q, axis=1) for p, q in
                      combinations((a, b, c, d), 2)], axis=0)
    return six / np.maximum(longest, 1e-300) ** 3


def mend(gmsh) -> dict:
    """``{'cells': n, 'moved': n, 'left': n}`` of the volumes with pyramids:
    the cells that lay in others, the nodes moved, the cells that still do."""
    found = {'cells': 0, 'moved': 0, 'left': 0}
    for _dim, tag in gmsh.model.getEntities(3):
        if PYRAMID in gmsh.model.mesh.getElementTypes(3, tag) \
                and not swept_once(gmsh, tag):
            for name, count in _mend_volume(gmsh, tag).items():
                found[name] += count
    return found


def _mend_volume(gmsh, tag) -> dict:
    tets, pyramids = _cells(gmsh, tag, TET), _cells(gmsh, tag, PYRAMID)
    names, every = np.unique(np.concatenate(
        [tets.ravel(), pyramids.ravel()]), return_inverse=True)
    every = every.ravel()
    tets, pyramids = (every[:tets.size].reshape(-1, 4),
                      every[tets.size:].reshape(-1, 5))
    nodes, places, _p = gmsh.model.mesh.getNodes(
        -1, -1, returnParametricCoord=False)
    order = np.argsort(nodes)
    points = np.asarray(places, dtype=float).reshape(-1, 3)[
        order[np.searchsorted(nodes, names, sorter=order)]]
    turned = _turned(tets, pyramids)
    # A corner where the quadrangle is hollow is right for no tip at all.
    base = points[pyramids[:, :4]]
    whole = np.cross(base[:, 2] - base[:, 0], base[:, 3] - base[:, 1])
    real = np.stack([np.einsum('ij,ij->i', whole, np.cross(
        base[:, b] - base[:, a], base[:, c] - base[:, a])) > 0
        for a, b, c, _tip in CORNERS], axis=1).ravel()
    corners = np.concatenate([tets, pyramids[:, CORNERS].reshape(-1, 4)[real]])
    cell = np.concatenate([np.arange(len(tets)), len(tets) + np.repeat(
        np.arange(len(pyramids)), 4)[real]])
    swap = turned[cell]
    corners[swap] = corners[swap][:, (1, 0, 2, 3)]
    if _volumes(points, corners).sum() < 0:         # the larger part is back
        corners, turned = corners[:, (1, 0, 2, 3)], ~turned
    if turned.any():
        # As their neighbours see them. What cannot be mended then counts as
        # inverted, which it is.
        gmsh.model.mesh.reverseElements(np.concatenate(
            [_tags(gmsh, tag, TET), _tags(gmsh, tag, PYRAMID)])[turned].tolist())

    # Not those of a surface or an edge, also one inside the volume.
    free = np.isin(names, np.asarray(gmsh.model.mesh.getNodes(
        3, tag, returnParametricCoord=False)[0], dtype=np.int64))
    free[pyramids[:, :4].ravel()] = False
    free[np.isin(names, _held_nodes(gmsh, tag))] = False
    by_node = np.argsort(corners.ravel(), kind='stable')
    starts = np.searchsorted(corners.ravel()[by_node], np.arange(
        len(names) + 1))

    def bad():
        return _volumes(points, corners) < FLAT

    wrong, moved = bad(), set()
    count = len(np.unique(cell[wrong]))
    if not count:
        return {}
    least = count
    kept_points, kept = points.copy(), set()
    for _round in range(ROUNDS):
        tips = np.unique(corners[wrong])
        for node in tips[free[tips]].tolist():
            around = by_node[starts[node]:starts[node + 1]]
            own, at = corners[around // 4], around % 4
            # the side opposite the node, seen from the node's own side
            turn = np.array(((1, 3, 2), (0, 2, 3), (0, 3, 1), (0, 1, 2)))[at]
            a, b, c = (points[own[np.arange(len(own)), turn[:, i]]]
                       for i in range(3))
            normal = np.cross(b - a, c - a)
            size = np.linalg.norm(normal, axis=1)
            real = size > 0
            normal, a = normal[real] / size[real, None], a[real]
            reach = float(np.abs(np.concatenate([a, b, c])
                                 - points[node]).max())
            offsets = np.einsum('ij,ij->i', normal, a)
            best = _highest(normal, offsets, points[node], reach)
            now = normal @ points[node] - offsets
            if best is None or best[3] <= now.min() or (
                    best[3] <= 0 and ((normal @ best[:3] - offsets) <= 0).sum()
                    > (now <= 0).sum()):
                continue                    # no better place, or worse for more
            points[node] = best[:3]
            moved.add(node)
        wrong = bad()
        left = len(np.unique(cell[wrong]))
        if left < least:
            least, kept_points, kept = left, points.copy(), set(moved)
        if not left:
            break
    for node in kept:
        gmsh.model.mesh.setNode(int(names[node]), kept_points[node].tolist(),
                                [])
    return {'cells': count, 'moved': len(kept), 'left': least}


def _held_nodes(gmsh, tag):
    """The nodes of the cells of other kinds: prisms and hexahedra."""
    held = [np.asarray(gmsh.model.mesh.getElementsByType(kind, tag)[1])
            for kind in gmsh.model.mesh.getElementTypes(3, tag)
            if kind not in (TET, PYRAMID)]
    return np.concatenate(held) if held else np.zeros(0, dtype=np.int64)
