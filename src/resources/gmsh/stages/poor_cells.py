"""The few cells that make a whole mesh Poor (DP-9210).

checkMesh judges a mesh by its worst face, so a handful of flat tetrahedra
among 80,000 good ones make it Poor. No setting is right for them: smoothing,
more passes, another volume mesher each helped some models and hurt others.

So the finished mesh is measured the way checkMesh measures it. One that would
be Good or Fair is left alone, to the byte. In a Poor one, beside the bad cells
only:

* an edge a dozen times shorter than those round it is taken out. MEASURED
  (six pipes and tees from STL): a curve of the model 0.3 mm long among cells
  of 15 mm got three of them, and the layer cells on it were 80 times smaller
  than their neighbours;
* a column of layer nodes gets another height: less where the layers of two
  walls leave a gap of 0.15 mm for cells of 6 mm (finned_plate), more where it
  was cut short in a sharp corner (wedge). Never more than was asked for, and
  at a few wall points only (DP-9463): the height of the first cell is what a
  person asks for to resolve the flow at the wall;
* the tetrahedra are made anew: a node is moved, or a few cells that hang
  together are filled again from one node.

Each step is kept only where the cells it changes and their neighbours measure
better, and all of them together only where no figure of the whole mesh is
worse than it was. No node leaves the surface it is on.
"""
from __future__ import annotations

import copy
import itertools
import time

import numpy as np

from .one_cell import any_swept_once

TET, HEX, PRISM, PYRAMID = 4, 5, 6, 7
#: The sides of each cell, seen from outside; -1 where a side has three nodes.
SIDES = {
    TET: ((0, 2, 1, -1), (0, 1, 3, -1), (1, 2, 3, -1), (0, 3, 2, -1)),
    PYRAMID: ((0, 3, 2, 1), (0, 1, 4, -1), (1, 2, 4, -1), (2, 3, 4, -1),
              (3, 0, 4, -1)),
    PRISM: ((0, 2, 1, -1), (3, 4, 5, -1), (0, 1, 4, 3), (1, 2, 5, 4),
            (2, 0, 3, 5)),
    HEX: ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5),
          (2, 3, 7, 6), (3, 0, 4, 7)),
}
#: A corner of a cell with the three edges from it, as they turn in a cell
#: that is not inside out. A tetrahedron needs only its volume.
TURNS = {
    PRISM: ((0, 1, 2, 3), (1, 2, 0, 4), (2, 0, 1, 5), (3, 5, 4, 0),
            (4, 3, 5, 1), (5, 4, 3, 2)),
    HEX: ((0, 1, 3, 4), (1, 2, 0, 5), (2, 3, 1, 6), (3, 0, 2, 7),
          (4, 7, 5, 0), (5, 4, 6, 1), (6, 5, 7, 2), (7, 6, 4, 3)),
    PYRAMID: ((0, 1, 3, 4), (1, 2, 0, 4), (2, 3, 1, 4), (3, 0, 2, 4)),
}
CORNERS = {TET: 4, PYRAMID: 5, PRISM: 6, HEX: 8}
TINY = 1e-300

#: Figure -> (preferred limit, limit of Poor, largest is worst, of faces):
#: the limits of ``core.quality.checkmesh_parser``.
LIMITS = {
    'non-orthogonality': (70., 80., True, True),
    'skewness': (4., 8., True, True),
    'face interpolation weight': (.05, .02, False, True),
    'face volume ratio': (.01, .001, False, True),
    #: checkMesh counts the cells below the second one.
    'cell determinant': (.01, .001, False, False),
}
#: The cells of a boundary layer. Their determinant is small because they are
#: thin, as they were asked to be, so it is not judged (DP-9463): a first cell
#: of 0.1 mm below cells of 6 mm has 0.0003.
LAYER_KINDS = (PRISM, HEX)
#: As ``core.quality.level.SMALL_SHARE``.
SMALL_SHARE = .01


class Mesh:
    """The volume cells of a mesh and what checkMesh finds on them."""

    def __init__(self, points, groups, zones, body=None):
        #: ``groups``: [(kind, nodes (n, corners))], cells numbered in turn;
        #: ``zones``: the volume of each group; ``body``: volume -> number.
        self.body = body or {}
        self.points = points
        self.groups = groups
        self.first = np.cumsum([0, *(len(rows) for _kind, rows in groups)])
        self.count = int(self.first[-1])
        self.zones = zones
        self._join()

    @property
    def bodies(self):
        return np.repeat([self.body.get(zone, 0) for zone in self.zones],
                         [len(rows) for _kind, rows in self.groups])

    def moved(self, points):
        """The same cells with their nodes elsewhere."""
        new = copy.copy(self)
        new.points = points
        return new

    def _join(self):
        sides, owner = [], []
        for (kind, rows), first in zip(self.groups, self.first):
            for side in SIDES[kind]:
                face = np.full((len(rows), 4), -1, dtype=np.int64)
                for at, corner in enumerate(side):
                    if corner >= 0:
                        face[:, at] = rows[:, corner]
                sides.append(face)
                owner.append(first + np.arange(len(rows)))
        sides, owner = np.concatenate(sides), np.concatenate(owner)
        mixed = np.sort(sides, axis=1).astype(np.uint64)
        key = np.zeros(len(sides), dtype=np.uint64)
        for at, factor in enumerate((0x9E3779B97F4A7C15, 0xC2B2AE3D27D4EB4F,
                                     0x165667B19E3779F9, 0x27D4EB2F165667C5)):
            part = (mixed[:, at] + np.uint64(at + 1)) * np.uint64(factor)
            key = (key ^ (part ^ (part >> np.uint64(29)))) * np.uint64(
                0xBF58476D1CE4E5B9)
        order = np.argsort(key, kind='stable')
        same = np.flatnonzero(key[order[1:]] == key[order[:-1]])
        one, two = order[same], order[same + 1]
        self.inner = len(one)
        alone = np.ones(len(sides), dtype=bool)
        alone[one] = alone[two] = False
        alone = np.flatnonzero(alone)
        self.faces = sides[np.concatenate((one, alone))]
        self.own = owner[np.concatenate((one, alone))]
        self.nei = owner[two]

    def measure(self):
        """The arrays checkMesh takes its figures from."""
        points, faces, inner = self.points, self.faces, self.inner
        a, b, c = (points[faces[:, at]] for at in range(3))
        area = np.cross(b - a, c - a) / 2
        middle = (a + b + c) / 3
        four = np.flatnonzero(faces[:, 3] >= 0)
        if len(four):
            ring = points[faces[four]]
            mean = ring.mean(axis=1, keepdims=True)
            after = np.roll(ring, -1, axis=1)
            parts = np.cross(after - ring, mean - ring) / 2
            whole = parts.sum(axis=1)
            normal = whole / (np.linalg.norm(whole, axis=1) + TINY)[:, None]
            share = np.einsum('nqx,nx->nq', parts, normal)
            area[four] = whole
            middle[four] = np.einsum(
                'nq,nqx->nx', share, ring + after + mean) / (
                    3 * share.sum(axis=1) + TINY)[:, None]
        own, nei = self.own, self.nei
        ends = np.concatenate((own, nei))
        areas = np.concatenate((area, -area[:inner]))
        middles = np.concatenate((middle, middle[:inner]))

        def total(values):
            return np.bincount(ends, values, self.count)

        guess = np.stack([total(middles[:, at]) for at in range(3)], 1) \
            / total(np.ones(len(ends)))[:, None]
        part = np.einsum('nx,nx->n', areas, middles - guess[ends]) / 3
        self.volume = total(part)
        cone = .75 * middles + .25 * guess[ends]
        self.centre = np.stack([total(part * cone[:, at]) for at in range(3)],
                               1) / np.where(
                self.volume == 0, 1, self.volume)[:, None]
        size = np.linalg.norm(area, axis=1)
        here = middle - self.centre[own]
        along = np.empty_like(here)
        normal = area / (size + TINY)[:, None]
        along[:inner] = self.centre[nei] - self.centre[own[:inner]]
        along[inner:] = normal[inner:] * np.einsum(
            'nx,nx->n', normal[inner:], here[inner:])[:, None]
        length = np.linalg.norm(along, axis=1)
        through = np.einsum('nx,nx->n', area, along)
        off = here - (np.einsum('nx,nx->n', area, here)
                      / (through + TINY))[:, None] * along
        far = np.linalg.norm(off, axis=1)
        unit = off / (far + TINY)[:, None]
        reach = np.where(np.arange(len(faces)) < inner, .2, .4) * length + TINY
        for at in range(4):
            has = faces[:, at] >= 0
            reach[has] = np.maximum(reach[has], np.abs(np.einsum(
                'nx,nx->n', unit[has],
                points[faces[has, at]] - middle[has])))
        cosine = through[:inner] / (length[:inner] * size[:inner] + TINY)
        near = np.abs(np.einsum('nx,nx->n', area[:inner], here[:inner]))
        there = np.abs(np.einsum('nx,nx->n', area[:inner],
                                 self.centre[nei] - middle[:inner]))
        one, two = self.volume[own[:inner]], self.volume[nei]
        ends = np.concatenate((own[:inner], nei))
        mean = np.bincount(ends, np.tile(size[:inner], 2), self.count) \
            / np.maximum(np.bincount(ends, minlength=self.count), 1)
        spread = np.zeros((self.count, 3, 3))
        for i, j in ((0, 0), (0, 1), (0, 2), (1, 1), (1, 2), (2, 2)):
            spread[:, i, j] = spread[:, j, i] = np.bincount(
                ends, np.tile(area[:inner, i] * area[:inner, j], 2),
                self.count) / (mean ** 2 + TINY)
        self.found = {
            'non-orthogonality': np.degrees(np.arccos(
                np.clip(cosine, -1, 1))),
            'skewness': far / reach,
            'face interpolation weight': np.minimum(near, there)
            / (near + there + TINY),
            'face volume ratio': np.minimum(one, two)
            / (np.maximum(np.maximum(one, two), TINY)),
            'cell determinant': np.abs(np.linalg.det(spread)),
        }
        self.folded = self.volume <= 0
        for (kind, rows), first in zip(self.groups, self.first):
            if kind in LAYER_KINDS:
                self.found['cell determinant'][first:first + len(rows)] = 1.
            # Gmsh calls a layer cell inverted where one corner of it is.
            for corner, i, j, k in TURNS.get(kind, ()):
                here = points[rows[:, corner]]
                one, two, three = (points[rows[:, at]] - here
                                   for at in (i, j, k))
                size = np.linalg.norm(one, axis=1) * np.linalg.norm(
                    two, axis=1) * np.linalg.norm(three, axis=1)
                self.folded[first:first + len(rows)] |= np.einsum(
                    'nx,nx->n', np.cross(one, two), three) <= 1e-4 * size
        return self.found

    def figures(self) -> dict:
        """Figure -> ``(the worst, how many are beyond the preferred)``."""
        self.measure()
        out = {}
        for name, (preferred, poor, most, _of) in LIMITS.items():
            values = self.found[name]
            if not len(values):
                continue
            limit = poor if name == 'cell determinant' else preferred
            beyond = values > limit if most else values < limit
            out[name] = (float(values.max() if most else values.min()),
                         int(beyond.sum()))
        out['folded'] = (0., int(self.folded.sum()))
        return out

    def poor(self, figures) -> list:
        """The figures that make the mesh Poor."""
        out = []
        for name, (_preferred, limit, most, of_faces) in LIMITS.items():
            if name not in figures:
                continue
            worst, count = figures[name]
            if (worst >= limit if most else worst <= limit) or (
                    of_faces and count > SMALL_SHARE * len(self.faces)):
                out.append(name)
        return out


def worse(before, after) -> bool:
    """Whether a figure beyond its preferred limit is worse than it was."""
    for name, (worst, count) in after.items():
        old, had = before[name]
        if count > had:
            return True
        if name in LIMITS and count and (
                worst > old if LIMITS[name][2] else worst < old):
            return True
    return False


def read(gmsh):
    """``(mesh, element tags, skin, node tags)``, or ``None`` for a mesh with
    cells this knows nothing about."""
    api = gmsh.model.mesh
    names, places, _p = api.getNodes(-1, -1, returnParametricCoord=False)
    names = np.asarray(names, dtype=np.int64)
    order = np.argsort(names)
    names = names[order]
    points = np.asarray(places, dtype=float).reshape(-1, 3)[order]
    groups, zones, tags, parts, fixed, body = [], [], [], [], set(), {}
    named = set()
    for dim, entity in gmsh.model.getEntities():
        still = bool(dim in (1, 2) and api.getPeriodic(dim, [entity])[0]
                     != entity)
        group = tuple(gmsh.model.getPhysicalGroupsForEntity(dim, entity))
        if dim == 3:
            body[entity] = hash(group)
        elif dim == 2 and len(group):
            named.add(entity)
        for kind, elements, nodes in zip(*api.getElements(dim, entity)):
            kind = int(kind)
            wide = api.getElementProperties(kind)[3]
            if kind not in (15, 1, 2, 3, *SIDES):
                return None
            rows = np.searchsorted(names, np.asarray(
                nodes, dtype=np.int64)).reshape(-1, wide)
            elements = np.asarray(elements, dtype=np.int64)
            if dim < 3:
                parts.append((dim, entity, kind, rows, elements))
                if still or dim < 2 and len(group):
                    fixed.update(rows.ravel().tolist())
                continue
            groups.append((kind, rows))
            tags.append(elements)
            zones.append(entity)
    for dim, entity in gmsh.model.getEntities():
        if dim in (1, 2):
            partner = api.getPeriodic(dim, [entity])[0]
            if partner != entity:
                for of, other, _k, rows, _t in parts:
                    if (of, other) == (dim, partner):
                        fixed.update(rows.ravel().tolist())
    if not groups:
        return None
    return Mesh(points, groups, zones, body), tags, Skin(parts, fixed, named), \
        names


#: The sides of a tetrahedron as ``SIDES`` has them.
_SIDES = ((0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2))
_EDGES = ((0, 1), (0, 2), (0, 3), (1, 2), (1, 3), (2, 3))
_WAYS = np.array([way for way in itertools.product((-1., 0., 1.), repeat=3)
                  if any(way) and sum(map(abs, way)) != 2])
_WAYS /= np.linalg.norm(_WAYS, axis=1)[:, None]
#: A step that saves so much of what the bad cell costs is taken at once.
ENOUGH = .9
#: What one figure adds to the cost of a patch at most.
_MOST = 60.


def _low(value, limit):
    """0 above *limit*, 1 at half of it, 4 at a quarter, and so on."""
    return np.minimum(np.log2(np.maximum(limit / np.maximum(
        value, TINY), 1)) ** 2, _MOST)


class _Patch:
    """Some tetrahedra with the cells round them, and what they cost.

    *node* is the one that may move; its places are tried together.
    """

    def __init__(self, work, tets, old, node=None):
        names, rows = {}, []
        for tet in tets:
            rows.append([names.setdefault(one, len(names)) for one in tet])
        self.rows = np.array(rows)
        self.moving = names.get(node)
        self.points = np.array([work.place(one) for one in names])
        seen, sides = {}, []
        for at, tet in enumerate(tets):
            for side in _SIDES:
                key = tuple(sorted(tet[i] for i in side))
                if key in seen:
                    sides[seen[key]][4] = at
                else:
                    seen[key] = len(sides)
                    sides.append([*(names[tet[i]] for i in side), at, -1])
        far, sizes = [], []
        for key, at in seen.items():
            if sides[at][4] >= 0:
                continue
            for cell in work.side.get(key, ()):
                if cell not in old:
                    sides[at][4] = len(tets) + len(far)
                    far.append(work.centre[cell])
                    sizes.append(work.volume[cell])
        self.sides = np.array(sides)
        self.count = len(tets)
        self.far = np.array(far).reshape(-1, 3)
        self.sizes = np.array(sizes)
        self.inner = np.flatnonzero(self.sides[:, 4] >= 0)
        self.wall = np.flatnonzero(self.sides[:, 4] < 0)
        # Cell by side, where the side is not on a wall.
        self.has = np.zeros((self.count, len(self.sides)))
        for column in (3, 4):
            cells = self.sides[self.inner, column]
            ours = cells < self.count
            self.has[cells[ours], self.inner[ours]] = 1
        self.number = np.maximum(self.has.sum(axis=1), 1)

    def cost(self, places=None):
        points = self.points[None]
        if places is not None:
            points = np.repeat(points, len(places), 0)
            points[:, self.moving] = places
        many = len(points)
        a, b, c, d = (points[:, self.rows[:, at]] for at in range(4))
        volume = np.einsum('knx,knx->kn', np.cross(b - a, c - a), d - a) / 6
        folded = (volume <= 0).any(axis=1)
        length = sum(((points[:, self.rows[:, i]] - points[:, self.rows[:, j]])
                      ** 2).sum(axis=2) for i, j in _EDGES)
        shape = 12 * (3 * np.maximum(volume, 0)) ** (2 / 3) / length
        cost = (np.minimum(_low(shape, .12), 9)).sum(axis=1)
        centre = np.concatenate((
            (a + b + c + d) / 4,
            np.repeat(self.far[None], many, 0)), axis=1)
        sizes = np.concatenate((np.maximum(volume, TINY), np.repeat(
            self.sizes[None], many, 0)), axis=1)
        p, q, r = (points[:, self.sides[:, at]] for at in range(3))
        area = np.cross(q - p, r - p) / 2
        size = np.linalg.norm(area, axis=2) + TINY
        middle = (p + q + r) / 3
        own = self.sides[:, 3]
        here = middle - centre[:, own]
        along = np.empty_like(here)
        if len(self.wall):
            unit = area[:, self.wall] / size[:, self.wall, None]
            along[:, self.wall] = unit * np.einsum(
                'knx,knx->kn', unit, here[:, self.wall])[..., None]
        inner = self.inner
        nei = self.sides[inner, 4]
        along[:, inner] = centre[:, nei] - centre[:, own[inner]]
        length = np.linalg.norm(along, axis=2) + TINY
        through = np.einsum('knx,knx->kn', area, along)
        part = np.einsum('knx,knx->kn', area, here)
        off = here - (part / (through + TINY))[..., None] * along
        far = np.linalg.norm(off, axis=2)
        unit = off / (far + TINY)[..., None]
        reach = np.where(self.sides[:, 4] < 0, .4, .2) * length
        for one in (p, q, r):
            reach = np.maximum(reach, np.abs(np.einsum(
                'knx,knx->kn', unit, one - middle)))
        skew = far / reach
        cost += np.minimum((np.maximum(skew - 2.5, 0) / 1.5) ** 2,
                           _MOST).sum(axis=1)
        if len(inner):
            turn = np.degrees(np.arccos(np.clip(
                through[:, inner] / (length[:, inner] * size[:, inner]),
                -1, 1)))
            cost += ((np.maximum(turn - 62, 0) / 8) ** 2
                     + 3 * (turn > 70) + 9 * (turn > 79.5)).sum(axis=1)
            near = np.abs(part[:, inner])
            there = np.abs(np.einsum('knx,knx->kn', area[:, inner],
                                     centre[:, nei] - middle[:, inner]))
            cost += _low(np.minimum(near, there) / (near + there + TINY),
                         .1).sum(axis=1)
            one, two = sizes[:, own[inner]], sizes[:, nei]
            cost += _low(np.minimum(one, two) / np.maximum(one, two),
                         .02).sum(axis=1)
        # The determinant, of the sides that are not on a wall.
        square = (area[..., :, None] * area[..., None, :]).reshape(
            many, -1, 9)
        spread = (self.has @ square).reshape(many, -1, 3, 3)
        mean = size @ self.has.T / self.number + TINY
        cost += _low(np.abs(np.linalg.det(
            spread / (mean ** 2)[..., None, None])), .02).sum(axis=1)
        cost[folded] = np.inf
        return cost if places is not None else float(cost[0])

    def best(self, starts, reach):
        """The cheapest place found for the node: ``(cost, place)``."""
        costs = self.cost(np.array(starts))
        at = int(np.argmin(costs))
        cost, place, step = costs[at], np.array(starts[at]), .3 * reach
        for _try in range(12):
            tried = place + step * _WAYS
            costs = self.cost(tried)
            at = int(np.argmin(costs))
            if costs[at] < cost:
                cost, place = costs[at], tried[at]
            else:
                step /= 2.5
                if step < .004 * reach:
                    break
        return float(cost), place


class _Work:
    """The cells round the bad ones, ready to be made anew."""

    RINGS = 3

    def __init__(self, mesh, held, faces, edges, bad):
        self.mesh = mesh
        points = mesh.points
        self.free = {}
        self.moved, self.added = {}, {}
        kinds = np.concatenate([np.full(len(rows), kind)
                                for kind, rows in mesh.groups])
        rows = np.full((mesh.count, 4), -1, dtype=np.int64)
        zone = np.zeros(mesh.count, dtype=np.int64)
        for (kind, own), first, name in zip(mesh.groups, mesh.first,
                                            mesh.zones):
            zone[first:first + len(own)] = name
            if kind == TET:
                rows[first:first + len(own)] = own
        tets = np.flatnonzero(kinds == TET)
        near = np.zeros(mesh.count, dtype=bool)
        near[bad] = True
        near &= kinds == TET
        for _ring in range(self.RINGS):
            touched = np.zeros(len(points), dtype=bool)
            touched[rows[near]] = True
            near[tets] |= touched[rows[tets]].any(axis=1)
        inside = np.flatnonzero(near)
        self.tet = {cell: tuple(nodes) for cell, nodes in zip(
            inside.tolist(), rows[inside].tolist())}
        self.zone = dict(zip(inside.tolist(), zone[inside].tolist()))
        self.first_cells = list(self.tet)
        self.star = {}
        for cell, nodes in self.tet.items():
            for node in nodes:
                self.star.setdefault(node, set()).add(cell)
        outside = np.zeros(len(points), dtype=bool)
        outside[rows[tets[~near[tets]]]] = True
        self.still = {node for node in self.star
                      if held[node] or outside[node]}
        about = np.flatnonzero(near[mesh.own] | np.concatenate(
            (near[mesh.nei], np.zeros(len(mesh.own) - mesh.inner, bool))))
        self.side, self.centre, self.volume = {}, {}, {}
        keys = np.sort(mesh.faces[about][:, :3], axis=1).tolist()
        for at, key in zip(about.tolist(), keys):
            if mesh.faces[at, 3] >= 0:
                continue
            cells = [int(mesh.own[at])]
            if at < mesh.inner:
                cells.append(int(mesh.nei[at]))
            self.side[tuple(key)] = cells
            for cell in cells:
                self.centre[cell] = mesh.centre[cell]
                self.volume[cell] = float(mesh.volume[cell])
        self.faces, self.edges = faces, edges
        self.next_cell, self.next_node = mesh.count, len(points)

    def place(self, node):
        if node in self.moved:
            return self.moved[node]
        return self.mesh.points[node]

    def cavity(self, cells, keep=None):
        """The outside of some cells that can be filled anew, or ``None``.

        No face or edge of a surface may be inside, and no node but *keep*.
        """
        zone = {self.zone.get(cell) for cell in cells}
        if len(zone) != 1 or None in zone:
            return None
        outer = {}
        for cell in cells:
            tet = self.tet[cell]
            for side in _SIDES:
                face = tuple(tet[i] for i in side)
                key = tuple(sorted(face))
                if key in outer:
                    if key in self.faces:
                        return None
                    del outer[key]
                else:
                    outer[key] = face
        shell = {node for key in outer for node in key}
        inner = {node for cell in cells for node in self.tet[cell]} - shell
        if inner - {keep}:
            return None
        lines = {pair for one, two, three in outer
                 for pair in ((one, two), (one, three), (two, three))}
        for cell in cells:
            tet = sorted(self.tet[cell])
            for i, j in _EDGES:
                pair = (tet[i], tet[j])
                if pair not in lines and pair in self.edges:
                    return None
        return list(outer.values()), shell

    def cost(self, cells):
        return _Patch(self, [self.tet[cell] for cell in cells], cells).cost()

    def across(self, cell):
        tet = self.tet[cell]
        for side in _SIDES:
            for other in self.side[tuple(sorted(tet[i] for i in side))]:
                if other != cell and other in self.tet:
                    yield other

    def ways(self, cell):
        """``(cells, node)`` worth filling anew round a bad cell: the node is
        one inside that stays, or ``None``."""
        tet = self.tet[cell]
        beside = list(self.across(cell))
        seen = set()
        for node in tet:
            if node not in self.still:
                star = self.star[node]
                yield frozenset(star), node
                for other in beside:
                    if other not in star:
                        yield frozenset(star | {other}), node
        for other in beside:
            for node in self.tet[other]:
                if node not in tet and node not in self.still \
                        and node not in seen:
                    seen.add(node)
                    yield frozenset(self.star[node] | {cell}), node
        for i, j in _EDGES:
            ring = self.star[tet[i]] & self.star[tet[j]]
            if len(ring) < 12:
                yield frozenset(ring), None
        for size in range(1, len(beside) + 1):
            for some in itertools.combinations(beside, size):
                yield frozenset((cell, *some)), None
        for i, j in _EDGES:
            ring = self.star[tet[i]] & self.star[tet[j]]
            if len(ring) < 12:
                yield frozenset(ring | {cell, *beside}), None

    def mend(self, cell):
        """Make the cells round one bad cell anew; whether it helped."""
        best, tried = None, set()
        whole = self.cost({cell})
        for cells, node in self.ways(cell):
            if (cells, node) in tried or len(cells) > 60:
                continue
            tried.add((cells, node))
            found = self.cavity(cells, node)
            if found is None:
                continue
            outer, shell = found
            before = self.cost(cells)
            least = max(.05, best[0] if best else 0)
            if before <= least:
                continue
            if best and best[0] > ENOUGH * whole:
                break
            corners = np.array([self.place(one) for one in shell])
            middle = corners.mean(axis=0)
            reach = float(np.linalg.norm(corners - middle, axis=1).mean())
            star = self.next_node if node is None else node
            tets = [(*face, star) for face in outer]
            tets = [(a, c, b, d) for a, b, c, d in tets]
            starts = [middle]
            if node is None:
                self.moved[star] = middle
            else:
                starts.append(self.place(node))
                starts.append((middle + starts[1]) / 2)
            patch = _Patch(self, tets, cells, star)
            cost, place = patch.best(starts, reach)
            if node is None:
                del self.moved[star]
                cost += .5                   # a node more is not for nothing
            if before - cost > least:
                best = (before - cost, cells, tets, star, place)
                least = best[0]
            if node is not None:
                continue
            for corner in shell:
                tets = [(a, c, b, corner) for a, b, c in outer
                        if corner not in (a, b, c)]
                if not tets:
                    continue
                cost = _Patch(self, tets, cells).cost()
                if before - cost > least:
                    best = (before - cost, cells, tets, None, None)
                    least = best[0]
        if best is None:
            return ()
        return self.put(*best[1:])

    def put(self, cells, tets, node, place):
        if node is not None:
            self.moved[node] = place
            if node == self.next_node:
                self.next_node += 1
                self.added[node] = self.zone[next(iter(cells))]
        zone = self.zone[next(iter(cells))]
        for cell in cells:
            tet = self.tet.pop(cell)
            del self.zone[cell]
            for one in tet:
                self.star[one].discard(cell)
            for side in _SIDES:
                key = tuple(sorted(tet[i] for i in side))
                self.side[key].remove(cell)
                if not self.side[key]:
                    del self.side[key]
        made = []
        for tet in tets:
            cell, self.next_cell = self.next_cell, self.next_cell + 1
            made.append(cell)
            self.tet[cell], self.zone[cell] = tet, zone
            a, b, c, d = (self.place(one) for one in tet)
            self.centre[cell] = (a + b + c + d) / 4
            self.volume[cell] = float(np.dot(np.cross(b - a, c - a),
                                             d - a)) / 6
            for one in tet:
                self.star.setdefault(one, set()).add(cell)
            for side in _SIDES:
                self.side.setdefault(tuple(sorted(
                    tet[i] for i in side)), []).append(cell)
        return made


def bad_cells(mesh):
    """The cells beyond a preferred limit, the worst first."""
    cost = np.zeros(mesh.count)
    for name, (preferred, poor, most, of_faces) in LIMITS.items():
        values = mesh.found[name]
        beyond = np.flatnonzero(values > preferred if most
                                else values < preferred)
        if not len(beyond):
            continue
        far = ((values[beyond] - preferred) / (poor - preferred) if most else
               np.log(np.maximum(values[beyond], 1e-12) / preferred)
               / np.log(poor / preferred)) + .1
        if of_faces:
            np.maximum.at(cost, mesh.own[beyond], far)
            inner = beyond < mesh.inner
            np.maximum.at(cost, mesh.nei[beyond[inner]], far[inner])
        else:
            np.maximum.at(cost, beyond, far)
    cells = np.flatnonzero(cost)
    return cells[np.argsort(-cost[cells], kind='stable')]


ROUNDS = 6


def with_cells_made_anew(mesh, tags, skin):
    """The mesh with the tetrahedra round the bad cells made anew, or
    ``None`` where that helps nowhere."""
    bad = bad_cells(mesh)
    held = np.zeros(len(mesh.points), dtype=bool)
    for kind, rows in mesh.groups:
        if kind != TET:
            held[rows] = True
    for _dim, _entity, _kind, rows, _tags in skin.parts:
        held[rows] = True
    work = _Work(mesh, held, *skin.sets(), bad)
    todo = [cell for cell in bad.tolist() if cell in work.tet]
    changed = 0
    for _round in range(ROUNDS):
        again = []
        for cell in todo:
            if cell not in work.tet or work.cost({cell}) < 1:
                continue
            made = work.mend(cell)
            changed += bool(made)
            again.extend(made)
        todo = [cell for cell in again if cell in work.tet]
        if not todo:
            break
    if not changed:
        return None
    points = np.concatenate((mesh.points, np.zeros((
        work.next_node - len(mesh.points), 3))))
    for node, place in work.moved.items():
        points[node] = place
    gone = np.zeros(mesh.count, dtype=bool)
    gone[work.first_cells] = True
    gone[[cell for cell in work.tet if cell < mesh.count]] = False
    fresh = {}
    for cell, tet in work.tet.items():
        if cell >= mesh.count:
            fresh.setdefault((work.zone[cell], TET), []).append(tet)
    mesh, tags = _changed(mesh, tags, points, gone, fresh)
    return mesh, tags, skin, changed


def _price(found, inner, own, nei, count) -> np.ndarray:
    """What the figures cost each cell; a face counts for both its cells."""
    turn, skew = found['non-orthogonality'], found['skewness']
    faces = np.minimum((np.maximum(skew - 2.5, 0) / 1.5) ** 2, _MOST)
    faces[:inner] += (np.maximum(turn - 62, 0) / 8) ** 2 + 3 * (turn > 70) \
        + 9 * (turn > 79.5) + _low(found['face interpolation weight'], .1) \
        + _low(found['face volume ratio'], .02)
    return np.bincount(own, faces, count) \
        + np.bincount(nei, faces[:inner], count) \
        + _low(found['cell determinant'], .02)


def price(mesh) -> float:
    """What the whole mesh costs; it was measured."""
    return float(_price(mesh.found, mesh.inner, mesh.own, mesh.nei,
                        mesh.count).sum())


class _Near:
    """The cells of a mesh by node, to try a change on a few of them."""

    def __init__(self, mesh):
        self.mesh = mesh
        self.rows = np.full((mesh.count, 8), -1, dtype=np.int64)
        self.kinds = np.zeros(mesh.count, dtype=np.int64)
        for (kind, rows), first in zip(mesh.groups, mesh.first):
            self.rows[first:first + len(rows), :rows.shape[1]] = rows
            self.kinds[first:first + len(rows)] = kind
        cell, at = np.nonzero(self.rows >= 0)
        node = self.rows[cell, at]
        order = np.argsort(node, kind='stable')
        self.cell = cell[order]
        self.start = np.searchsorted(node[order],
                                     np.arange(len(mesh.points) + 1))

    def star(self, nodes):
        return np.unique(np.concatenate([
            self.cell[self.start[node]:self.start[node + 1]]
            for node in nodes])) if len(nodes) else np.zeros(0, np.int64)

    def nodes(self, cells):
        found = np.unique(self.rows[cells])
        return found[found >= 0]

    def costs(self, changed, places):
        """What the *changed* cells cost with each of the *places*, which are
        ``(nodes, points)`` that differ from the mesh as it is."""
        about = self.star(self.nodes(changed))
        names = self.nodes(about)
        many, wide = len(places), len(names)
        points = np.tile(self.mesh.points[names], (many, 1))
        for at, (nodes, spots) in enumerate(places):
            points[at * wide + np.searchsorted(names, nodes)] = spots
        kinds, groups, counted = self.kinds[about], [], []
        copy = []
        for kind in np.unique(kinds).tolist():
            mine = about[kinds == kind]
            rows = np.searchsorted(names, self.rows[mine][:, :CORNERS[kind]])
            groups.append((kind, (rows[None] + wide * np.arange(many)[
                :, None, None]).reshape(-1, rows.shape[1])))
            counted.append(np.tile(np.isin(mine, changed), many))
            copy.append(np.repeat(np.arange(many), len(mine)))
        patch = Mesh(points, groups, [0] * len(groups))
        patch.measure()
        cost = _price(patch.found, patch.inner, patch.own, patch.nei,
                      patch.count)
        counted, copy = np.concatenate(counted), np.concatenate(copy)
        cost = np.bincount(copy[counted], cost[counted], many)
        # The first place is the mesh as it is: none may fold more cells.
        folded = np.bincount(copy, patch.folded, many)
        cost[folded > folded[0]] = np.inf
        return cost


#: An edge so much shorter than those beside it is taken out.
SHORT = .08

#: The share of its area that a face of the model may lose where two of its
#: corners become one. MEASURED (DP-9488, a plate 0.8 mm thick, target 10 mm):
#: every thickness was one edge long, and the ends of the plate lost half.
FACE_LOSS = .001


def _pairs(rows):
    """The edges of triangles."""
    return np.concatenate((rows[:, (0, 1)], rows[:, (1, 2)], rows[:, (2, 0)]))


def _layered(mesh):
    """The layer cells as ``(lower side, upper side)``: node by node."""
    low, high = [np.zeros((0, 3), np.int64)], [np.zeros((0, 3), np.int64)]
    for kind, rows in mesh.groups:
        if kind == PRISM:
            low.append(rows[:, :3])
            high.append(rows[:, 3:])
    return np.concatenate(low), np.concatenate(high)


class Skin:
    """The elements on surfaces and curves: ``[(dim, entity, kind, rows,
    element tags)]``, and the nodes no step may take or move."""

    def __init__(self, parts, fixed, named=(), asked=None):
        self.parts, self.fixed, self.named = parts, fixed, set(named)
        #: Wall -> the height of all its layers that was asked for.
        self.asked = asked or {}
        #: Wall node -> the height of the layers on it as they were grown.
        self.grown = {}
        #: More wall points wanted another height than may get one.
        self.crowded = False
        #: Short edges of the model that stayed: ``[(length, place)]``.
        self.kept = []

    def sets(self):
        faces, edges = set(), set()
        for _dim, _entity, kind, rows, _tags in self.parts:
            if kind in (1, 2):
                (edges if kind == 1 else faces).update(
                    map(tuple, np.sort(rows, axis=1).tolist()))
        return faces, edges

    def merged(self, into):
        """The same with the nodes of *into* (old -> new) made one."""
        parts, news = [], np.array(sorted(into))
        for dim, entity, kind, rows, tags in self.parts:
            hit = np.isin(rows, news).any(axis=1)
            if not hit.any():
                parts.append((dim, entity, kind, rows, tags))
                continue
            keep = [(rows[~hit], tags[~hit])]
            fresh = {}
            for row in rows[hit].tolist():
                row = [into.get(one, one) for one in row]
                ring = [one for at, one in enumerate(row)
                        if one != row[at - 1]] if len(row) > 1 else []
                if kind in (1, 2, 3) and len(set(ring)) == len(ring) \
                        and len(ring) == len(row):
                    fresh.setdefault(kind, []).append(row)
            for (some, names) in keep:
                parts.append((dim, entity, kind, some, names))
            for one, made in fresh.items():
                parts.append((dim, entity, one, np.array(made),
                              np.full(len(made), -1)))
        made = Skin(parts, self.fixed, self.named, self.asked)
        made.grown, made.kept = self.grown, self.kept
        return made


class _Faces:
    """The areas of the faces of the model while corners become one."""

    def __init__(self, points, skin):
        self.points, self.rows, self.of, self.at = points, [], [], {}
        self.area, self.change = {}, {}
        for _dim, entity, kind, rows, _tags in skin.parts:
            if kind not in (2, 3):
                continue
            self.area[entity] = self.area.get(entity, 0.) \
                + self._size(rows).sum()
            for at, row in enumerate(rows.tolist(), len(self.rows)):
                self.rows.append(row)
                self.of.append(entity)
                for node in row:
                    self.at.setdefault(node, set()).add(at)

    def _size(self, rows):
        corners = self.points[np.asarray(rows)]
        across = np.zeros((len(corners), 3))
        for at in range(1, corners.shape[1] - 1):
            across += np.cross(corners[:, at] - corners[:, 0],
                               corners[:, at + 1] - corners[:, 0]) / 2
        return np.linalg.norm(across, axis=1)

    def _changes(self, one, two, into):
        def now(node):
            while node in into:
                node = into[node]
            return node
        found = {}
        for at in self.at.get(one, ()):
            row = [now(node) for node in self.rows[at]]
            new = [two if node == one else node for node in row]
            found[self.of[at]] = found.get(self.of[at], 0.) + float(
                self._size([new])[0] - self._size([row])[0])
        return found

    def lost(self, one, two, into) -> float:
        """The largest share of its area any face would have changed by."""
        return max((abs(self.change.get(entity, 0.) + more)
                    / max(self.area[entity], 1e-300)
                    for entity, more in self._changes(one, two, into).items()),
                   default=0.)

    def join(self, one, two, into):
        for entity, more in self._changes(one, two, into).items():
            self.change[entity] = self.change.get(entity, 0.) + more
        self.at.setdefault(two, set()).update(self.at.pop(one, ()))


def without_short_edges(mesh, tags, skin):
    """The mesh with the very short edges beside bad cells taken out: their
    two ends, and the layer nodes above them, become one.

    A curve of the model a hundred times shorter than a cell is meshed with
    cells as short, and those are flat ones. ``None`` where there is none.
    """
    triangles = [rows for dim, _e, kind, rows, _t in skin.parts if kind == 2]
    if not triangles:
        return None
    pairs = np.unique(np.sort(_pairs(np.concatenate(triangles)), axis=1),
                      axis=0)
    low, high = _layered(mesh)
    raised = np.zeros(len(mesh.points), dtype=bool)
    raised[high] = True
    pairs = pairs[~raised[pairs].any(axis=1)]
    long = np.linalg.norm(mesh.points[pairs[:, 0]] - mesh.points[pairs[:, 1]],
                          axis=1)
    most = np.zeros(len(mesh.points))
    np.maximum.at(most, pairs[:, 0], long)
    np.maximum.at(most, pairs[:, 1], long)
    # A node of a cluster has only short ones: look one node further.
    wide = most.copy()
    np.maximum.at(wide, pairs[:, 0], most[pairs[:, 1]])
    np.maximum.at(wide, pairs[:, 1], most[pairs[:, 0]])
    short = np.flatnonzero(long < SHORT * wide[pairs].max(axis=1))
    if not len(short):
        return None
    curves, surfaces, lines = {}, {}, {}
    faces = _Faces(mesh.points, skin)
    some = set(pairs[short].ravel().tolist())
    wanted = np.array(sorted(some))
    for _dim, entity, kind, rows, _tags in skin.parts:
        if kind not in (1, 2, 3):
            continue
        rows = rows[np.isin(rows, wanted).any(axis=1)]
        for row in rows.tolist():
            for node in row:
                (curves if kind == 1 else surfaces).setdefault(
                    node, set()).add(entity)
            if kind == 1:
                lines.setdefault(frozenset(row), entity)
    count = {}
    for _dim, entity, kind, rows, _tags in skin.parts:
        if kind == 1:
            count[entity] = count.get(entity, 0) + len(rows)
    near = _Near(mesh)
    bad = np.zeros(mesh.count, dtype=bool)
    bad[bad_cells(mesh)] = True
    cells = {}
    star = {}

    def load(nodes):
        for cell in near.star(nodes).tolist():
            if cell not in cells and cell not in gone:
                kind = int(near.kinds[cell])
                cells[cell] = (kind, near.rows[cell][:CORNERS[kind]].tolist())
                for node in cells[cell][1]:
                    star.setdefault(node, set()).add(cell)

    gone, into = set(), {}
    zones = np.zeros(mesh.count, dtype=np.int64)
    for zone, first, (_kind, rows) in zip(mesh.zones, mesh.first,
                                          mesh.groups):
        zones[first:first + len(rows)] = zone
    zone_of = {}
    next_cell = mesh.count

    def now(node):
        while node in into:
            node = into[node]
        return node

    def column(one, two):
        """The pairs above an edge: ``{old: new}``."""
        out, todo = {one: two}, [(one, two)]
        while todo:
            old, new = todo.pop()
            load((old, new))
            for cell in star[old] & star[new]:
                kind, row = cells[cell]
                if kind == TET:
                    continue
                if kind != PRISM:
                    return None
                i, j = row.index(old), row.index(new)
                if i > 2 or j > 2:
                    if (i > 2) != (j > 2):
                        return None
                    continue
                over = row[i + 3], row[j + 3]
                if over[0] in out:
                    if out[over[0]] != over[1]:
                        return None
                    continue
                out[over[0]] = over[1]
                todo.append(over)
        return out

    def may(one, two):
        """Whether node *one* may go where *two* is."""
        if one in skin.fixed:
            return False
        line = lines.get(frozenset((one, two)))
        mine = curves.get(one, set())
        if not mine:
            return surfaces.get(one, set()) <= surfaces.get(two, set())
        if line is None:
            return False
        if mine <= {line}:
            return True
        # Two corners of the model: only where no more is left between them,
        # and where that takes no face of the model away (DP-9488).
        if count[line] != 1:
            return False
        if faces.lost(one, two, into) > FACE_LOSS:
            refused[line] = one, two
            return False
        return True

    def cost(some, about, names):
        local = {node: at for at, node in enumerate(names)}
        groups, counted = [], []
        for kind in (TET, HEX, PRISM, PYRAMID):
            rows = [(row, mine) for one, row, mine in about if one == kind]
            if rows:
                groups.append((kind, np.array([[local[node] for node in row]
                                               for row, _mine in rows])))
                counted.extend(mine for _row, mine in rows)
        patch = Mesh(mesh.points[names], groups, [0] * len(groups))
        patch.measure()
        if patch.folded.any():
            return np.inf
        return float(_price(patch.found, patch.inner, patch.own, patch.nei,
                            patch.count)[np.array(counted)].sum())

    def outside(rows):
        """The faces that only one of some cells has, or ``None``."""
        seen = {}
        for kind, row in rows:
            for side in SIDES[kind]:
                key = frozenset(row[at] for at in side if at >= 0)
                seen[key] = seen.get(key, 0) + 1
        if max(seen.values()) > 2:
            return None
        return {key for key, many in seen.items() if many == 1}

    def attempt(one, two):
        nonlocal next_cell
        pairs = column(one, two)
        if pairs is None or set(pairs) & set(pairs.values()):
            return False
        load(list(pairs) + list(pairs.values()))
        both = set().union(*(star[node] for node in (
            *pairs, *pairs.values())))
        load({node for cell in both for node in cells[cell][1]})
        ring = set().union(*(star[node] for cell in both
                             for node in cells[cell][1]))
        if not any(cell >= mesh.count or bad[cell] for cell in both):
            return False
        fresh = []
        for cell in both:
            kind, row = cells[cell]
            row = [pairs.get(node, node) for node in row]
            if len(set(row)) == len(row):
                fresh.append((kind, row, cell))
            elif kind == TET:
                if len(set(row)) < 3:
                    return False
            elif len(set(row)) != 4:
                return False
        before = outside([cells[cell] for cell in both])
        after = outside([(kind, row) for kind, row, _cell in fresh])
        if before is None or after is None:
            return False
        moved, seen = set(), 0
        for face in before:
            new = frozenset(pairs.get(node, node) for node in face)
            if len(new) == len(face):
                moved.add(new)
                seen += 1
        if len(moved) != seen or moved != after:
            return False
        rest = [(*cells[cell], False) for cell in ring - both]
        names = sorted({node for cell in ring for node in cells[cell][1]})
        old = cost(both, [(*cells[cell], True) for cell in both] + rest,
                   names)
        new = cost(both, [(kind, row, True) for kind, row, _c in fresh]
                   + rest, names)
        if not new < old:
            return False
        for cell in both:
            for node in cells[cell][1]:
                star[node].discard(cell)
            if cell < mesh.count:
                gone.add(cell)
        for kind, row, cell in fresh:
            zone_of[next_cell] = zone_of.get(cell, None) \
                if cell >= mesh.count else int(zones[cell])
            cells[next_cell] = (kind, row)
            for node in row:
                star.setdefault(node, set()).add(next_cell)
            next_cell += 1
        for cell in both:
            del cells[cell]
        faces.join(one, two, into)
        into.update(pairs)
        # The curves and surfaces the two were on.
        line = lines.pop(frozenset((one, two)), None)
        if line is not None:
            count[line] -= 1
        for table in (curves, surfaces):
            table.setdefault(two, set()).update(table.pop(one, set()))
        if line is not None and not count[line]:
            for own in curves.values():
                own.discard(line)
        for key in [key for key in lines if one in key]:
            other = next(iter(key - {one}))
            lines[frozenset((two, other))] = lines.pop(key)
        return True

    changed, corners, refused = 0, [], {}
    for at in short[np.argsort(long[short], kind='stable')].tolist():
        one, two = (now(node) for node in pairs[at].tolist())
        if one == two:
            continue
        for first, second in ((one, two), (two, one)):
            corner = curves.get(first, set()) - {
                lines.get(frozenset((first, second)))}
            if may(first, second) and attempt(first, second):
                changed += 1
                if corner:
                    corners.append(float(np.linalg.norm(
                        mesh.points[first] - mesh.points[second])))
                break
    skin.kept = [
        (float(np.linalg.norm(np.subtract(*mesh.points[list(ends)]))),
         mesh.points[list(ends)].mean(axis=0).tolist())
        for line, ends in refused.items() if count[line]]
    if not changed:
        return None
    mask = np.zeros(mesh.count, dtype=bool)
    mask[list(gone)] = True
    fresh = {}
    for cell, (kind, row) in sorted(cells.items()):
        if cell >= mesh.count:
            fresh.setdefault((zone_of[cell], kind), []).append(row)
    mesh, tags = _changed(mesh, tags, mesh.points, mask, fresh)
    return (mesh, tags, skin.merged({one: now(one) for one in into}), changed,
            corners)


def _changed(mesh, tags, points, gone, fresh):
    """The mesh without the *gone* cells and with the *fresh* ones:
    ``{(zone, kind): rows}``; and the element tags, -1 for a fresh one."""
    groups, zones, names = [], [], []
    for (kind, rows), first, zone, own in zip(mesh.groups, mesh.first,
                                              mesh.zones, tags):
        keep = ~gone[first:first + len(rows)]
        groups.append((kind, rows[keep]))
        zones.append(zone)
        names.append(own[keep])
    for (zone, kind), rows in fresh.items():
        groups.append((kind, np.array(rows)))
        zones.append(zone)
        names.append(np.full(len(rows), -1, dtype=np.int64))
    return Mesh(points, groups, zones, mesh.body), names


class Columns:
    """The layer nodes in columns, from the wall up."""

    def __init__(self, mesh, skin):
        low, high = _layered(mesh)
        self.down = np.full(len(mesh.points), -1, dtype=np.int64)
        self.down[high] = low
        up = np.zeros(len(mesh.points), dtype=bool)
        up[low] = True
        self.tops = np.flatnonzero((self.down >= 0) & ~up)
        #: By level from the top; the last entry of each is the wall node.
        chain = [self.tops]
        while True:
            below = np.where(chain[-1] >= 0, self.down[chain[-1]], -1)
            if (below < 0).all():
                break
            chain.append(below)
        self.chain = np.stack(chain, 1) if len(self.tops) else \
            np.zeros((0, 1), np.int64)
        self.levels = (self.chain >= 0).sum(axis=1)
        self.foot = self.chain[np.arange(len(self.tops)), self.levels - 1]
        self.of = np.full(len(mesh.points), -1, dtype=np.int64)
        for level in range(self.chain.shape[1] - 1, -1, -1):
            has = (self.chain[:, level] >= 0) & (self.levels > level + 1)
            self.of[self.chain[has, level]] = np.flatnonzero(has)
        self.sides = high[~up[high].any(axis=1)]
        self.sides = self.of[self.sides]
        self.sides = self.sides[(self.sides >= 0).all(axis=1)]
        self._free(mesh, skin)

    def _free(self, mesh, skin):
        """Which columns may be made longer or shorter: a column that stands
        in a face of the model only where that face is flat there."""
        points = mesh.points
        foot, top = points[self.foot], points[self.tops]
        way = top - foot
        size = np.linalg.norm(way, axis=1) + TINY
        way /= size[:, None]
        self.free = np.ones(len(self.tops), dtype=bool)
        for level in range(1, self.chain.shape[1]):
            has = np.flatnonzero(self.levels > level + 1)
            here = points[self.chain[has, level]] - foot[has]
            off = here - np.einsum('nx,nx->n', here, way[has])[:, None] \
                * way[has]
            self.free[has[np.linalg.norm(off, axis=1) > .02 * size[has]]] \
                = False
        body = mesh.bodies
        real = np.arange(len(mesh.faces)) >= mesh.inner
        real[:mesh.inner] |= body[mesh.own[:mesh.inner]] != body[mesh.nei]
        rows = [mesh.faces[real]]
        for _dim, entity, kind, some, _tags in skin.parts:
            if kind in (2, 3) and entity in skin.named:
                rows.append(np.concatenate((some, np.full(
                    (len(some), 4 - some.shape[1]), -1)), axis=1))
        rows = np.concatenate(rows)
        a, b, c = (points[rows[:, at]] for at in range(3))
        normal = np.cross(b - a, c - a)
        normal /= (np.linalg.norm(normal, axis=1) + TINY)[:, None]
        for at in range(4):
            has = rows[:, at] >= 0
            mine = self.of[rows[has, at]]
            normals = normal[has][mine >= 0]
            mine = mine[mine >= 0]
            off = np.abs(np.einsum('nx,nx->n', normals, way[mine])) > .01
            self.free[mine[off]] = False
        if skin.fixed:
            self.free[np.isin(self.chain, list(skin.fixed)).any(axis=1)] \
                = False

    def asked(self, skin):
        """The height that was asked for each column, 0 where none is known.
        """
        most = {}
        for dim, entity, _kind, rows, _tags in skin.parts:
            if dim == 2 and entity in skin.asked:
                for node in np.unique(rows).tolist():
                    most[node] = max(most.get(node, 0.), skin.asked[entity])
        return np.array([most.get(foot, 0.) for foot in self.foot.tolist()])

    def first(self, points):
        """How high the first layer of each column is."""
        rows = np.arange(len(self.tops))
        return np.linalg.norm(points[self.chain[rows, self.levels - 2]]
                              - points[self.foot], axis=1)

    def places(self, points, which, scales):
        """``(nodes, points)`` of some columns made longer or shorter."""
        chain = self.chain[which]
        real = (chain >= 0) & (np.arange(chain.shape[1])[None]
                               < self.levels[which][:, None] - 1)
        row, level = np.nonzero(real)
        nodes = chain[row, level]
        foot = points[self.foot[which][row]]
        return nodes, foot + np.asarray(scales)[row, None] * (
            points[nodes] - foot)


#: How much longer or shorter one column alone may get in one step.
STRETCH = (.4, .6, .8, .9, 1.25, 1.6, 2., 2.6)
#: And in all: no less than a third of what was grown.
LEAST = 1 / 3.2
#: The share of the wall points whose layers may get another height.
FITTED = .05


def with_fitted_columns(mesh, tags, skin):
    """The mesh with single columns made longer or shorter beside the cells
    that are bad still, the worst first; ``None`` where that helps nowhere.

    DP-9463. No column gets higher than was asked for, and no more than
    :data:`FITTED` of them another height, all the times this runs together.
    """
    columns = Columns(mesh, skin)
    if not columns.free.any():
        return None
    near = _Near(mesh)
    mesh = mesh.moved(mesh.points.copy())
    near.mesh = mesh
    mesh.measure()
    high = np.linalg.norm(mesh.points[columns.tops]
                          - mesh.points[columns.foot], axis=1)
    grown = np.array([skin.grown.setdefault(foot, float(one)) for foot, one
                      in zip(columns.foot.tolist(), high)])
    most = np.maximum(columns.asked(skin), grown)
    factor = np.ones(len(columns.tops))
    fitted = np.abs(high / grown - 1) > 1e-6
    room = int(FITTED * len(columns.tops)) - int(fitted.sum())

    def fit(one):
        """Give a column the height that costs least; whether it did."""
        nonlocal room
        if not fitted[one] and room < 1:
            skin.crowded = True
            return False
        now = high[one] * factor[one]
        up = most[one] / now
        scales = [scale for scale in STRETCH
                  if scale < up and now * scale >= LEAST * grown[one]]
        if 1.02 < up < STRETCH[-1]:
            scales.append(up)
        which = np.array([one])
        places = [columns.places(mesh.points, which, np.array([scale]))
                  for scale in (1., *scales)]
        costs = near.costs(near.star(places[0][0]), places)
        at = int(np.argmin(costs))
        if not at or costs[at] >= costs[0] - .05:
            return False
        mesh.points[places[at][0]] = places[at][1]
        factor[one] *= scales[at - 1]
        room -= not fitted[one]
        fitted[one] = True
        return True

    for _round in range(3):
        done, changed = set(), False
        for cell in bad_cells(mesh).tolist():
            nodes = near.rows[cell]
            some = np.unique(columns.of[nodes[nodes >= 0]])
            some = some[some >= 0]
            for one in some[columns.free[some]].tolist():
                if one not in done:
                    done.add(one)
                    changed |= fit(one)
        if not changed:
            break
        mesh.measure()
    if not (factor != 1).any():
        return None
    share = (high * factor / most)[fitted]
    first = columns.first(mesh.points)[fitted]
    return (mesh, tags, skin, int(fitted.sum()),
            (float(share.min()), float(share.max())),
            (float(first.min()), float(first.max())))


#: The steps, in turn; the last two again while the mesh is still Poor.
STEPS = (('edges', without_short_edges), ('columns', with_fitted_columns),
         ('cells', with_cells_made_anew))


#: A mesh with more bad cells than this is no good mesh with a few bad ones,
#: and the repair would take longer than the mesh (some ms for each of them).
FEW = 10_000


def repaired(mesh, tags, skin):
    """``(mesh, element tags, skin, what was done, figures before, after)``
    or ``None``: the mesh is not Poor, or nothing makes it better.

    Where it stays Poor because more wall points would need a new height than
    may get one, the layers keep the heights they had."""
    skin.crowded = False
    made = _through(STEPS, mesh, tags, skin)
    if made is None or 'columns' not in made[3] or not (
            skin.crowded and made[0].poor(made[5])):
        return made
    return _through([step for step in STEPS if step[0] != 'columns'],
                    mesh, tags, skin)


def _squeezed(mesh) -> bool:
    """Whether most of the bad cells are flat ones between layers: every
    corner of them is a corner of a layer cell."""
    near = np.zeros(len(mesh.points), dtype=bool)
    for kind, rows in mesh.groups:
        if kind in LAYER_KINDS:
            near[rows] = True
    if not near.any():
        return False
    bad = np.isin(np.arange(mesh.count), bad_cells(mesh))
    between = flat = 0
    for (kind, rows), first in zip(mesh.groups, mesh.first):
        if kind not in LAYER_KINDS:
            mine = rows[bad[first:first + len(rows)]]
            flat += len(mine)
            between += int(near[mine].all(axis=1).sum())
    return between * 2 > flat


def cure(mesh, skin) -> str:
    """What puts right a mesh that is Poor because its last layer is thin
    beside the cells above it, or because the layers of two walls almost
    meet; ``''`` where that is not why. DP-9463: such layers are asked for, so
    they are left as they are."""
    mesh.measure()
    if 'non-orthogonality' in mesh.poor(mesh.figures()):
        if not _squeezed(mesh):
            return ''
        return ('The boundary layers of two walls leave almost no room '
                'between them, and they were left as asked for. Thinner '
                'layers or fewer of them would make this mesh better.')
    kinds = np.repeat([kind for kind, _rows in mesh.groups],
                      [len(rows) for _kind, rows in mesh.groups])
    layer = np.isin(kinds, LAYER_KINDS)
    one, two = mesh.own[:mesh.inner], mesh.nei
    top = layer[one] != layer[two]
    thinner, bad = 1., 0
    for name in ('face interpolation weight', 'face volume ratio'):
        preferred, poor, _most, _of = LIMITS[name]
        values = np.maximum(mesh.found[name], 1e-12)
        below = values < preferred
        if not (values <= poor).any() and below.sum() \
                <= SMALL_SHARE * len(mesh.faces):
            continue
        bad += int((below & top).sum())
        if (below & top).sum() * 2 < below.sum():
            return ''
        least = values[below & top].min()
        thinner = max(thinner, preferred / (1 - preferred) * (1 - least)
                      / least if 'weight' in name else preferred / least)
    if not bad:
        return ''
    columns = Columns(mesh, skin)
    said = [f'cells {thinner:.2g} times smaller on the walls']
    deep = columns.levels > 2
    if deep.any():
        chain, points = columns.chain[deep], mesh.points
        last, before = (np.linalg.norm(points[chain[:, at]]
                                       - points[chain[:, at + 1]], axis=1)
                        for at in (0, 1))
        ratio = float(np.median(last / (before + TINY)))
        count = int(np.median(columns.levels[deep])) - 1
        if ratio > 1.02:
            more = int(np.ceil(np.log(thinner) / np.log(ratio)))
            said.insert(0, f'{count + more} layers instead of {count}')
    said = ' or '.join(said)
    return ('The last boundary layer is very thin beside the cells above it, '
            'and the layers were left as asked for. '
            f'{said[0].upper()}{said[1:]} would make this mesh better.')


def _advice(mesh, skin) -> str:
    """What a person can set for a mesh that stays Poor."""
    said = [cure(mesh, skin)]
    if skin.kept:
        long, place = min(skin.kept)
        said.append(
            f'The model has an edge of only {long:.3g} m near '
            f'({", ".join(f"{one:.4g}" for one in place)}), and it was kept. '
            f'Cells of at most {8 * long:.2g} m on the faces beside it would '
            'make this mesh better.')
    return ' '.join(filter(None, said))


def _through(steps, mesh, tags, skin):
    """What :func:`repaired` gives, with these steps."""
    first = now = mesh.figures()
    if not mesh.poor(now) or now['folded'][1] or len(bad_cells(mesh)) > FEW:
        return None
    done, cost = {}, price(mesh)
    for name, step in (*steps, *steps[1:], *steps[1:]):
        if name in done and not mesh.poor(now):
            break
        if name == 'cells' and skin.crowded and _squeezed(mesh):
            continue    # no other cells fit between those layers
        made = step(mesh, tags, skin)
        if made is None:
            continue
        new, less = made[0].figures(), price(made[0])
        if new['folded'][1] or not less < cost:
            continue
        (mesh, tags, skin), now, cost = made[:3], new, less
        done.setdefault(name, []).append(made[3:])
    if not done or worse(first, now):
        return None
    return mesh, tags, skin, done, first, now


def _write(gmsh, before, after, names):
    """Bring the mesh in Gmsh to what was made of it."""
    api = gmsh.model.mesh
    (old, old_tags, old_skin), (new, new_tags, new_skin) = before, after
    wide = len(old.points)
    names = np.concatenate((names, names[-1] + 1
                            + np.arange(len(new.points) - wide)))
    parts = [(3, zone, tags) for zone, tags in zip(old.zones, old_tags)] + [
        (dim, entity, tags) for dim, entity, _k, _r, tags in old_skin.parts]
    kept = np.unique(np.concatenate(new_tags + [
        tags for *_rest, tags in new_skin.parts]))
    for dim, entity, tags in parts:
        lost = tags[~np.isin(tags, kept)]
        if len(lost):
            api.removeElements(dim, entity, lost.tolist())
    for node in np.flatnonzero(
            (old.points != new.points[:wide]).any(axis=1)).tolist():
        api.setNode(int(names[node]), new.points[node].tolist(), [])
    fresh = [(3, zone, kind, rows, tags) for zone, (kind, rows), tags in zip(
        new.zones, new.groups, new_tags)] + new_skin.parts
    placed = set()
    used = np.zeros(len(new.points), dtype=bool)
    for dim, entity, kind, rows, tags in fresh:
        used[rows] = True
        rows = rows[tags < 0]
        if not len(rows):
            continue
        added = [node for node in np.unique(rows).tolist()
                 if node >= wide and node not in placed]
        if added:
            placed.update(added)
            api.addNodes(dim, entity, names[added].tolist(),
                         new.points[added].ravel().tolist())
        api.addElementsByType(entity, kind, [], names[rows].ravel().tolist())
    # A node that an edge took with it is in no element any more.
    if not used[:wide].all():
        api.reclassifyNodes()


def _heights(rows) -> str:
    """Of the last row of heights: ``; the first layer is 0.02 to 0.04 m high
    there, 46 to 90% of what was asked for``."""
    if len(rows[-1]) < 3:
        return ''
    (low, high), (least, most) = rows[-1][1:3]
    first = f'{least:.3g}' + (f' to {most:.3g}' if f'{most:.3g}'
                              != f'{least:.3g}' else '')
    share = f'{low:.0%}' if f'{low:.0%}' == f'{high:.0%}' else \
        f'{low:.0%}'[:-1] + f' to {high:.0%}'
    return (f' (the first layer is {first} m high there, {share} of what was '
            'asked for)')


def _said(done, before, after, still) -> str:
    """One line for the person: what was done, and to which figures."""
    parts = []
    if 'edges' in done:
        many = sum(row[0] for row in done['edges'])
        parts.append(f'{many} very short '
                     f'{"edge was" if many == 1 else "edges were"} joined '
                     'into one point')
        moved = [one for row in done['edges'] for one in row[1]]
        if moved:
            many = len(moved)
            parts[-1] += (f' ({many} {"corner" if many == 1 else "corners"} '
                          f'of the model moved, by up to {max(moved):.3g} m)')
    if 'columns' in done:
        many = max(row[0] for row in done['columns'])
        parts.append(f'the layer height was changed at {many:,} wall '
                     f'{"point" if many == 1 else "points"}'
                     + _heights(done['columns']))
    if 'cells' in done:
        many = sum(row[0] for row in done['cells'])
        parts.append(f'cells were made again at {many:,} '
                     f'{"place" if many == 1 else "places"}')
    figures = []
    # A count over the limit may be what made it Poor, not the worst value.
    for name, (_preferred, limit, most, _of) in LIMITS.items():
        (was, _n), (now, _m) = before[name], after[name]
        if was >= limit if most else was <= limit:
            figures.append(f'{name} {was:.3g} to {now:.3g}')
    if not figures:
        turn = 'non-orthogonality', 'faces above 70 deg'
        figures.append(f'{turn[1]} {before[turn[0]][1]:,} to '
                       f'{after[turn[0]][1]:,}')
    start = ('Some cells make this mesh Poor, and FoamMesh could repair only '
             'part of them' if still else
             'Some cells would have made this mesh Poor, so FoamMesh repaired '
             'them')
    return (f'{start}: {"; ".join(parts)}. Before and after: '
            f'{", ".join(figures)}.')


def wanted(intent) -> bool:
    """Only for OpenFOAM, whose check these are the figures of, and only
    where the person has Optimize on."""
    intent = intent or {}
    quality, export = intent.get('quality') or {}, intent.get('export') or {}
    return str(export.get('targetSolver') or '').lower() == 'openfoam' \
        and bool(quality.get('optimize', True)) \
        and int(export.get('elementOrder') or 1) == 1


def asked_heights(run) -> dict:
    """Wall -> the height of all its layers as the person asked for it."""
    asked = (run.statistics.get('layers') or {}).get('requestedByPatch') or {}
    layers = (run.intent or {}).get('layers') or {}
    stack = layers.get('cumulativeHeights') or ()
    # A stack that was cut back to fit keeps what was asked beside it.
    share = float(layers.get('originalTotalThickness') or 0) / abs(
        float(stack[-1])) if stack and float(stack[-1]) else 1.
    out = {}
    for tag in getattr(run, 'layer_bases', None) or () if asked else ():
        row = asked.get(run.surface_patch_name(tag)[0]) or {}
        if row.get('totalThickness'):
            out[int(tag)] = float(row['totalThickness']) * max(share, 1.)
    return out


def repair(gmsh, asked=None) -> dict:
    """Repair the few bad cells of a Poor volume mesh. What was done, or
    ``{}`` where the mesh stays as it is, to the byte; only a ``note`` where
    nothing was changed and a setting would put it right.

    *asked*: wall -> the height of its layers that was asked for."""
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    started = time.perf_counter()
    if any_swept_once(gmsh):
        return {}       # DP-9487: a cell made again is no longer one thick
    with np.errstate(all='ignore'):
        found = read(gmsh)
        if found is None:
            return {}
        *was, names = found
        was[2].asked = asked or {}
        made = repaired(*was)
        if made is None:
            advice = _advice(was[0], was[2]) \
                if was[0].poor(was[0].figures()) else ''
            return {'note': advice} if advice else {}
        *now, done, before, after = made
        _write(gmsh, was, now, names)
        still = now[0].poor(after)
        advice = _advice(now[0], now[2]) if still else ''
    return {
        'note': ' '.join(filter(None, (
            _said(done, before, after, still), advice))),
        'seconds': round(time.perf_counter() - started, 3),
        'shortEdges': sum(row[0] for row in done.get('edges', ())),
        'layerColumns': max((row[0] for row in done.get('columns', ())),
                            default=0),
        'thinnestLayer': min((row[1][0] for row in done.get(
            'columns', ())[-1:]), default=1.),
        'thickestLayer': max((row[1][1] for row in done.get(
            'columns', ())[-1:]), default=1.),
        'cellsMadeAgain': sum(row[0] for row in done.get('cells', ())),
        'before': {name: row[0] for name, row in before.items()},
        'after': {name: row[0] for name, row in after.items()},
    }
