"""The few flat or inverted cells Gmsh leaves by quadrangles (DP-8475).

MEASURED (4.15.2, a box with a hole read from triangles, 24 sizes, 15,000 to
45,000 cells): one to six inverted cells in every second mesh, and some of no
thickness in the others, whichever optimiser runs and however often. No place
of a node mends them: the nodes round them hold one another, or lie on the
surface. Made again from other random numbers the volume has others.

So the cells round such a one are taken out, and the pocket is filled from one
point that sees all its sides. Nothing of the surface changes.
"""
from __future__ import annotations

import time

import numpy as np

from .one_cell import swept_once
from .pyramid_tips import (CORNERS, FLAT, PYRAMID, PYRAMID_SIDES, TET,
                           TET_SIDES, _cells, _held_nodes, _highest)

#: checkMesh's cell determinant: it calls less than the first poor. A pocket is
#: filled when all its new cells have the second.
POOR, FAIR = 1e-3, 1e-2
#: The largest pocket, and how many rings of cells round one are looked at; and
#: the largest at first for a cell that is flat and not inverted, which takes
#: half the time and leaves few.
MOST, RINGS, MOST_FLAT = 90, 6, 45
#: How many places are looked for (2,000 a second) for the flat cells: so many,
#: or one for so many cells. MEASURED (DP-8531): 3 of 100 cells were flat with
#: "Mesh.OptimizePyramids", and 9,000 cells took 44 s, half a million would
#: have taken 40 minutes. Worst first, and the log says how many are left; the
#: inverted ones are all seen to.
PLACES, CELLS_A_PLACE = 40_000, 4
TRIANGLE = 2
QUAD_CORNERS = ((0, 1, 2), (0, 2, 3), (0, 1, 3), (1, 2, 3))


def _area(places):
    """The area vectors of sides of three or four corners."""
    if places.shape[1] == 3:
        return np.cross(places[:, 1] - places[:, 0],
                        places[:, 2] - places[:, 0]) / 2
    return np.cross(places[:, 2] - places[:, 0],
                    places[:, 3] - places[:, 1]) / 2


def _determinants(areas, inside):
    """checkMesh's, of cells with the area vectors (n, sides, 3) of which
    *inside* (n, sides) are not on the surface."""
    size = np.linalg.norm(areas, axis=2) * inside
    mean = size.sum(1) / np.maximum(inside.sum(1), 1)
    unit = areas * inside[..., None] / np.maximum(mean, 1e-300)[:, None, None]
    return np.abs(np.linalg.det(np.einsum('nsi,nsj->nij', unit, unit)))


def _six_volumes(points, cells):
    """Six times the least volume over the longest side cubed."""
    if cells.shape[1] == 4:
        fours = points[cells][:, None]
        real = np.ones((len(cells), 1), dtype=bool)
    else:
        places = points[cells]
        whole = _area(places[:, :4])
        fours = places[:, CORNERS]
        real = np.einsum('nci,ni->nc', np.cross(
            fours[:, :, 1] - fours[:, :, 0],
            fours[:, :, 2] - fours[:, :, 0]), whole) > 0
    a, b, c, d = (fours[:, :, i] for i in range(4))
    six = np.einsum('nci,nci->nc', np.cross(b - a, c - a), d - a)
    long = np.max([np.linalg.norm(p - q, axis=2) for p, q in (
        (a, b), (a, c), (a, d), (b, c), (b, d), (c, d))], axis=0)
    return np.where(real, six / np.maximum(long, 1e-300) ** 3, np.inf).min(1)


def _sides(cell):
    """Each side of a cell as seen from outside."""
    if len(cell) == 4:
        return [tuple(cell[i] for i in side) for side in TET_SIDES]
    return [tuple(cell[i] for i in side) for side in PYRAMID_SIDES] + [
        (cell[3], cell[2], cell[1], cell[0])]


def _key(side):
    return tuple(sorted(side))


def _cross(a, b, c, d):
    """(b - a) x (d - c), of plain numbers: numpy takes 20 times as long."""
    p, q, r = b[0] - a[0], b[1] - a[1], b[2] - a[2]
    x, y, z = d[0] - c[0], d[1] - c[1], d[2] - c[2]
    return q * z - r * y, r * x - p * z, p * y - q * x


def _sense(side):
    """Which way a side of three corners runs round."""
    a, b, c = side
    return (a < b) + (b < c) + (c < a) > 1


class _Near:
    """The cells round the poor ones, and what lies on which side."""

    def __init__(self, points, cells, held, walls):
        self.points, self.cells = points, dict(enumerate(cells))
        self.held, self.walls = held, walls     # walls: sides that stay
        self.next, self.by_side, self.by_node = len(cells), {}, {}
        self.faces, self.planes = {}, {}
        # DP-8531. The pockets that came to nothing, and up to which one: from
        # many poor cells beside one another the same are come to again.
        self.vain, self.fills, self.changed = {}, 0, {}
        self.places, self.most = 0, MOST
        for number in self.cells:
            self._put(number)
        self.folded = set()     # sides two cells are on the same side of
        self._look(self.by_side)

    def _look(self, keys):
        """Which of the sides more than two cells have, or two that run round
        them in one sense: one of them lies inside another (DP-8585)."""
        for key in keys:
            some = self.by_side[key]
            if len(key) == 3 and len(some) > 1 and (len(some) > 2 or len(
                    {_sense(self._side(key, one)) for one in some}) < 2):
                self.folded.add(key)
            else:
                self.folded.discard(key)

    def _side(self, key, number):
        return next(side for side, own in self.faces[number] if own == key)

    def _put(self, number):
        cell = self.cells[number]
        self.faces[number] = [(side, _key(side)) for side in _sides(cell)]
        for _side, key in self.faces[number]:
            self.by_side.setdefault(key, set()).add(number)
        for node in cell:
            self.by_node.setdefault(node, set()).add(number)

    def other(self, key, pocket):
        for found in self.by_side[key]:
            if found not in pocket:
                return found
        return None

    def _with_those_inside(self, number):
        """A cell, and all at the folded sides of it."""
        return {number}.union(*(
            self.by_side[key] for _side, key in self.faces[number]
            if key in self.folded))

    def _still_to_take(self, pocket, shell):
        """The cells a pocket with folded sides cannot leave outside: those at
        a node that would go, more than one behind a side of the skin, those
        round an edge the skin meets itself at, and those that lie on the
        inner side of it. Turns the sides of the skin outward."""
        nodes = {node for key in shell for node in key}
        more = set()
        for node in {n for one in pocket for n in self.cells[one]} - nodes:
            more |= self.by_node[node] - pocket
        for key in self.folded.intersection(shell):
            outside = self.by_side[key] - pocket
            if len(outside) != 1:
                more |= outside
        if more:
            return more
        ends = {}
        for key, (side, _one) in shell.items():
            for a, b in zip(side, (*side[1:], side[0])):
                ends.setdefault(_key((a, b)), []).append(key)
        for (a, b), some in ends.items():
            if len(some) != 2:
                more |= self.by_node[a] & self.by_node[b]
        if more or not shell:
            return more - pocket
        if not self._turn(shell, ends):
            return more
        for key, (side, _one) in shell.items():
            outside = self.by_side[key] - pocket
            if len(key) == 3 and key not in self.walls and any(
                    _sense(self._side(key, one)) == _sense(side)
                    for one in outside):
                more |= outside
        return more

    def _turn(self, shell, ends):
        """Turn the sides of a skin all outward: a cell that was turned round
        has them the wrong way. Whether it is one skin with two sides."""
        first = next(iter(shell))
        done, todo = {first: shell[first][0]}, [first]
        while todo:
            side = done[todo.pop()]
            for a, b in zip(side, (*side[1:], side[0])):
                for key in ends[_key((a, b))]:
                    other = done.get(key) or shell[key][0]
                    wrong = (a, b) in zip(other, (*other[1:], other[0]))
                    if key not in done:
                        done[key] = other[::-1] if wrong else other
                        todo.append(key)
                    elif wrong and other != side:
                        return False
        if len(done) != len(shell):
            return False
        middle = self.points[side[0]]
        size = 0.
        for side in done.values():
            places = self.points[list(side)] - middle
            for n in range(2, len(side)):
                size += np.linalg.det(places[[0, n - 1, n]])
        for key, side in done.items():
            shell[key] = side if size > 0 else side[::-1], shell[key][1]
        return True

    def score(self, cells):
        """The least determinant; below 0 where a cell is flat or back."""
        least = np.inf
        for count, form in ((4, TET_SIDES), (5, PYRAMID_SIDES)):
            some = np.array([c for c in cells if len(c) == count])
            if not len(some):
                continue
            if (_six_volumes(self.points, some) < FLAT).any():
                return -1.
            areas = _area(self.points[some[:, np.array(form)]].reshape(
                -1, 3, 3)).reshape(len(some), -1, 3)
            if count == 5:
                areas = np.concatenate([areas, _area(
                    self.points[some[:, (3, 2, 1, 0)]])[:, None]], axis=1)
            inside = np.array([[_key(side) not in self.walls
                                for side in _sides(c)] for c in some.tolist()])
            least = min(least, float(_determinants(areas, inside).min()))
        return least

    def mend(self, number, need=FAIR, wide=False):
        """Fill the pocket round a cell anew with cells no worse than *need*;
        whether that was done. *wide*: from all cells at a node of it too."""
        starts = [self._with_those_inside(number)]
        if wide:
            starts += [set(self.by_node[node]) for node in self.cells[number]]
        found = [best for best in (self._pocket(start, need)
                                   for start in starts) if best]
        if not found:
            return False
        best = max(found, key=lambda one: one[0])
        self.worst = best[0]
        self._fill(*best[1:])
        return True

    def _pocket(self, pocket, need):
        best = spot = None
        shell, tried = {}, []
        for one in sorted(pocket):
            self._around(shell, one)
        folds = any(key in self.folded for one in pocket
                    for _side, key in self.faces[one])
        while len(pocket) <= self.most:
            more = self._still_to_take(pocket, shell) if folds else ()
            if more:
                pocket |= more
                for one in sorted(more):
                    self._around(shell, one)
                continue
            if not shell:       # they fill nothing: all of them can go
                return np.inf, set(pocket), [], self.points[-1].copy()
            if best is None:
                tried.append((frozenset(pocket), need, self.most))
                if self._in_vain(tried[-1]):
                    break
            self.places += 1
            spot, low = self._spot(list(shell.values()), spot)
            if spot is None:
                break
            sides = list(shell.values())
            if low.min() > 0 and self._is_ball(pocket, sides):
                self.points[-1] = spot
                new = self._filled(sides, len(self.points) - 1)
                score = self.score(new)
                if score >= need and (best is None or score > best[0]):
                    best = score, set(pocket), new, spot.copy()
                    if score > 20 * FAIR:
                        break
                elif best is not None and len(pocket) > 2 * len(best[1]):
                    break
            # The side the point sees least of goes, with the cell behind it.
            for at in np.argsort(low, kind='stable'):
                side, one = sides[at]
                key = _key(side)
                behind = self.other(key, pocket)
                if behind is not None and key not in self.walls:
                    folds = folds or any(own in self.folded for _side, own
                                         in self.faces[behind])
                    pocket.add(behind)
                    self._around(shell, behind)
                    break
            else:
                break
        if best is None:
            last = self.vain.get(tried[-1]) if tried and self._in_vain(
                tried[-1]) else (self.fills, frozenset(pocket))
            self.vain.update((one, last) for one in tried)
        return best

    def _in_vain(self, one):
        """Whether a pocket led to nothing, and all it led to is as it was."""
        when, cells = self.vain.get(one, (0, None))
        return cells is not None and all(
            cell in self.cells and self.changed.get(cell, 0) <= when
            for cell in cells)

    def _around(self, shell, one):
        """The skin of a pocket once the cell *one* is in it."""
        for side, key in self.faces[one]:
            if key in shell:
                del shell[key]
            else:
                shell[key] = side, one

    def _plane(self, side):
        """The planes of a side, and the heights they start at; of one of
        four corners those of its triangles that look outward."""
        places = self.points[list(side)].tolist()
        if len(side) == 3:
            corners, whole = ((0, 2, 1),), None
        else:
            corners = [(a, c, b) for a, b, c in QUAD_CORNERS]
            whole = _cross(places[0], places[2], places[1], places[3])
        rows = []
        for a, b, c in corners:
            normal = _cross(places[a], places[b], places[a], places[c])
            if whole and sum(p * q for p, q in zip(normal, whole)) >= 0:
                continue
            size = sum(value * value for value in normal) ** .5
            if not size:
                return None
            normal = [value / size for value in normal]
            rows.append((*normal, sum(
                p * q for p, q in zip(normal, places[a]))))
        return rows

    def _spot(self, shell, start=None):
        """The point farthest inside all sides, and how far for each. *start*
        is a place to look from."""
        rows, firsts, owner = [], [], []
        for at, (side, _one) in enumerate(shell):
            if side not in self.planes:
                self.planes[side] = self._plane(side)
            planes = self.planes[side]
            if planes is None:
                return None, None
            if planes:
                firsts.append(len(rows))
                owner.append(at)
                rows += planes
        if not rows:
            return None, None
        rows = np.array(rows)
        normals, offsets = rows[:, :3], rows[:, 3]
        every = self.points[list({n for side, _one in shell for n in side})]
        middle = every.mean(axis=0) if start is None else start
        reach = float(np.abs(every - middle).max())
        best = _highest(normals, offsets, middle, reach)
        if best is None:
            return None, None
        low = np.full(len(shell), np.inf)
        low[owner] = np.minimum.reduceat(normals @ best[:3] - offsets, firsts)
        return best[:3], low

    def _is_ball(self, pocket, shell):
        """The shell is one closed skin, and holds every node that stays."""
        edges = {}
        for side, _one in shell:
            for a, b in zip(side, (*side[1:], side[0])):
                edges[a, b] = edges.get((a, b), 0) + 1
        if any(count > 1 or (b, a) not in edges
               for (a, b), count in edges.items()):
            return False
        nodes = {node for side, _one in shell for node in side}
        if len(nodes) - len(edges) // 2 + len(shell) != 2:
            return False
        inner = {node for one in pocket for node in self.cells[one]} - nodes
        return not inner & self.held

    @staticmethod
    def _filled(shell, top):
        return [(side[0], side[2], side[1], top) if len(side) == 3 else
                (side[3], side[2], side[1], side[0], top)
                for side, _one in shell]

    def _fill(self, pocket, new, spot):
        self.points[-1] = spot
        self.points = np.vstack([self.points, spot])    # one to try with
        keys = set()
        for one in pocket:
            for _side, key in self.faces.pop(one):
                self.by_side[key].discard(one)
                keys.add(key)
            for node in self.cells.pop(one):
                self.by_node[node].discard(one)
        for cell in new:
            self.cells[self.next] = cell
            self._put(self.next)
            self.next += 1
        self._look(keys)
        self.fills += 1
        self.changed.update((one, self.fills) for node in {
            n for cell in new for n in cell} for one in self.by_node[node])


def _poor(points, tets, pyramids, kept):
    """``(determinants, walls)`` of all cells, a flat or inverted one below 0;
    *kept* are the nodes of cells of other kinds."""
    sides = [tets[:, np.array(TET_SIDES)].reshape(-1, 3),
             pyramids[:, np.array(PYRAMID_SIDES)].reshape(-1, 3)]
    every = np.sort(np.concatenate(sides), axis=1)
    _found, back, count = np.unique(every, axis=0, return_inverse=True,
                                    return_counts=True)
    single = count[back.ravel()] == 1
    order = np.concatenate(sides)
    turned = (order < np.roll(order, -1, axis=1)).sum(axis=1) > 1
    ways = np.bincount(back.ravel(), np.where(turned, 1, -1))
    folded = ((count > 2) | (count == 2) & (ways != 0))[back.ravel()]
    walls = {tuple(row) for row in every[single].tolist()}
    walls |= {tuple(row) for row in np.sort(pyramids[:, :4], axis=1).tolist()}
    # Behind a side of a cell of another kind there is a cell.
    outer = single & ~np.isin(every, kept).all(axis=1)
    cut = 4 * len(tets)
    result = []
    for cells, own, form in ((tets, outer[:cut], TET_SIDES),
                             (pyramids, outer[cut:], PYRAMID_SIDES)):
        if not len(cells):
            result.append(np.zeros(0))
            continue
        areas = _area(points[cells[:, np.array(form)]].reshape(
            -1, 3, 3)).reshape(len(cells), -1, 3)
        inside = ~own.reshape(len(cells), -1)
        if cells is pyramids:
            areas = np.concatenate([areas, _area(
                points[cells[:, (3, 2, 1, 0)]])[:, None]], axis=1)
            inside = np.concatenate([inside, np.isin(
                cells[:, :4], kept).all(axis=1)[:, None]], axis=1)
        value = _determinants(areas, inside)
        value[_six_volumes(points, cells) < FLAT] = -1
        # DP-8585. MEASURED (4.15.2, a read body with a hole, all quads): Gmsh
        # leaves a tetrahedron inside a pyramid, both of a good volume: one
        # side then has four cells, or two that are on the same side of it.
        many = folded[:cut] if cells is tets else folded[cut:]
        value[many.reshape(len(cells), -1).any(axis=1)] = -1
        result.append(value)
    return np.concatenate(result), walls


#: What the volume pass is at, for the line that says the run still goes on.
DOING = ['']
AT_SAID = 'filling flat cells anew, {done:,} of {of:,}'
EVERY = 5.                                      # seconds between two lines


def _said(gmsh, todo):
    """DP-8531. Each of *todo*, and in the log how far they are: on a large
    body this is the longest part of the pass, and nothing told of it."""
    last = 0.
    try:
        for done, one in enumerate(todo):
            DOING[0] = AT_SAID.format(done=done, of=len(todo))
            if time.monotonic() - last > EVERY:
                last = time.monotonic()
                gmsh.logger.write(DOING[0], 'info')
            yield one
    finally:
        DOING[0] = ''


def refill(gmsh) -> dict:
    """``{'poor': n, 'left': n}`` of the volumes with pyramids: the flat or
    inverted cells there were, and those that are still there."""
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    found = {'poor': 0, 'left': 0}
    for _dim, tag in gmsh.model.getEntities(3):
        if PYRAMID not in gmsh.model.mesh.getElementTypes(3, tag) or any(
                dim for dim, _tag in gmsh.model.mesh.getEmbedded(3, tag)) \
                or _lent(gmsh, tag) or swept_once(gmsh, tag):   # DP-9487
            continue
        _without_twins(gmsh, tag)                               # DP-8530
        poor, left = _refill_volume(gmsh, tag)
        found['poor'] += poor
        found['left'] += left
    return found


def _without_twins(gmsh, tag) -> int:
    """Take out the pairs of tetrahedra that stand on the same four nodes.

    Gmsh's optimizer leaves them where a pyramid was turned inside out: of the
    two one had a negative volume before it was turned round, so together
    they fill nothing. MEASURED (4.15.2, a read body with a hole, all quads):
    up to 4 sides of three or four cells of 128,000. A pair goes where all its
    sides have the cells they need without it, also beside a second pair or on
    a triangle of the surface (DP-8585); else one of the two stays.
    """
    mesh = gmsh.model.mesh
    tags, ends = mesh.getElementsByType(TET, tag)
    tags = np.asarray(tags)
    nodes = np.sort(np.asarray(ends, dtype=np.int64).reshape(-1, 4), axis=1)
    _found, back, count = np.unique(nodes, axis=0, return_inverse=True,
                                    return_counts=True)
    back = back.ravel()
    twins = [np.flatnonzero(back == one) for one in np.flatnonzero(count > 1)]
    if not twins:
        return 0
    pyramids = _cells(gmsh, tag, PYRAMID)
    sides = np.sort(np.concatenate([
        nodes[:, np.array(TET_SIDES)].reshape(-1, 3),
        pyramids[:, np.array(PYRAMID_SIDES)].reshape(-1, 3)]), axis=1)
    skin = {_key(three) for three in np.asarray(
        mesh.getElementsByType(TRIANGLE)[1],
        dtype=np.int64).reshape(-1, 3).tolist()}
    gone = []
    for some in twins:
        four = nodes[some[0]]
        others = [int((sides == np.delete(four, n)).all(axis=1).sum())
                  - len(some) for n in range(4)]
        stay = len(some) % 2 if all(
            n % 2 == (_key(np.delete(four, at).tolist()) in skin)
            for at, n in enumerate(others)) else 1
        gone += tags[some[stay:]].tolist()
    if gone:
        mesh.removeElements(3, tag, gone)
    return len(gone)


def _lent(gmsh, tag) -> bool:
    """Whether another volume stands on nodes of this one, as in some meshes
    read from a file (DP-8227)."""
    mesh = gmsh.model.mesh
    others = [nodes for dim, other in gmsh.model.getEntities(3)
              if other != tag for nodes in mesh.getElements(dim, other)[2]]
    return bool(others) and bool(np.isin(mesh.getNodes(
        3, tag, returnParametricCoord=False)[0],
        np.concatenate(others)).any())


def _refill_volume(gmsh, tag):
    mesh = gmsh.model.mesh
    tets, pyramids = _cells(gmsh, tag, TET), _cells(gmsh, tag, PYRAMID)
    names, places, _p = mesh.getNodes(-1, -1, returnParametricCoord=False)
    names = np.asarray(names, dtype=np.int64)
    order = np.argsort(names)
    names = names[order]
    points = np.asarray(places, dtype=float).reshape(-1, 3)[order]
    tets, pyramids = (np.searchsorted(names, cells)
                      for cells in (tets, pyramids))
    kept = np.searchsorted(names, np.unique(_held_nodes(gmsh, tag)))
    value, walls = _poor(points, tets, pyramids, kept)
    poor = np.flatnonzero(value < POOR)
    if not len(poor):
        return 0, 0

    # The cells round them alone.
    near = np.zeros(len(names), dtype=bool)
    near[tets[poor[poor < len(tets)]].ravel()] = True
    near[pyramids[poor[poor >= len(tets)] - len(tets)].ravel()] = True
    for _ring in range(RINGS):
        some = near[tets].any(axis=1), near[pyramids].any(axis=1)
        near[tets[some[0]].ravel()] = True
        near[pyramids[some[1]].ravel()] = True
    chosen = np.flatnonzero(np.concatenate(some))
    cells = [tuple(row) for row in tets[some[0]].tolist()] + [
        tuple(row) for row in pyramids[some[1]].tolist()]
    own = np.searchsorted(names, np.asarray(mesh.getNodes(
        3, tag, returnParametricCoord=False)[0], dtype=np.int64))
    corner = np.zeros(len(names), dtype=bool)
    corner[own] = True
    corner[kept] = False
    corner[pyramids[:, :4].ravel()] = False
    used = np.unique(np.concatenate([np.ravel(c) for c in cells]))
    here = _Near(np.vstack([points, np.zeros(3)]), cells,
                 set(used[~corner[used]].tolist()), walls)
    at = np.searchsorted(chosen, poor)
    todo = at[np.argsort(value[poor], kind='stable')].tolist()
    was = dict(zip(at.tolist(), value[poor].tolist()))
    most = max(PLACES, len(value) // CELLS_A_PLACE)

    def mended(one, largest, *how):
        here.most = MOST if was[one] <= 0 else largest
        return (was[one] <= 0 or here.places < most) and here.mend(one, *how)
    # One filled may free another.
    for largest, wide in (MOST_FLAT, False), (MOST_FLAT, True), (MOST, True):
        todo = [n for n in _said(gmsh, todo)
                if n in here.cells and not mended(n, largest, FAIR, wide)]
    # Where none is good, one that is not worse than it was, and not inverted.
    left = sum(n in here.cells and not (
        mended(n, MOST, max(2 * was[n], POOR / 100), True) and here.worst >= POOR)
        for n in _said(gmsh, todo))
    gone = [n for n in range(len(cells)) if n not in here.cells]
    if gone:
        _write(gmsh, tag, names, here, chosen[np.array(gone)], len(tets),
               [here.cells[n] for n in sorted(here.cells) if n >= len(cells)])
    return len(poor), left


def _write(gmsh, tag, names, here, gone, count, new):
    """The volume anew: Gmsh takes no single node out of one."""
    mesh = gmsh.model.mesh
    nodes, places, _p = mesh.getNodes(3, tag, returnParametricCoord=False)
    rows = {int(kind): [np.asarray(part) for part in
                        mesh.getElementsByType(int(kind), tag)]
            for kind in mesh.getElementTypes(3, tag)}
    for kind, there in ((TET, gone[gone < count]),
                        (PYRAMID, gone[gone >= count] - count)):
        if kind in rows:
            tags, ends = rows[kind]
            rows[kind] = [np.delete(tags, there), np.delete(
                ends.reshape(len(tags), -1), there, axis=0).ravel()]

    old = len(names)
    added = sorted({node for cell in new for node in cell if node >= old})
    top = int(mesh.getMaxNodeTag())
    name = {node: top + 1 + at for at, node in enumerate(added)}
    top = int(mesh.getMaxElementTag())
    for kind, length in ((TET, 4), (PYRAMID, 5)):
        some = [[name.get(node) or int(names[node]) for node in cell]
                for cell in new if len(cell) == length]
        if some:
            tags, ends = rows.get(kind) or (np.zeros(0, int), np.zeros(0, int))
            rows[kind] = [
                np.concatenate([tags, top + 1 + np.arange(len(some))]),
                np.concatenate([ends, np.ravel(some)])]
            top += len(some)
    nodes = np.asarray(nodes, dtype=np.int64)
    used = np.isin(nodes, np.concatenate([row[1] for row in rows.values()]))
    mesh.clear([(3, tag)])
    mesh.addNodes(3, tag, np.concatenate(
        [nodes[used], np.array(list(name.values()), dtype=np.int64)]),
        np.concatenate([np.asarray(places).reshape(-1, 3)[used].ravel(),
                        here.points[added].ravel()]))
    for kind, (tags, ends) in rows.items():
        mesh.addElementsByType(tag, kind, tags, ends)
