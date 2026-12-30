"""DP-7535. How many cells snappyHexMesh makes of the sizes it is given.

The card showed the count of the size field's own octree. The mesh is not that
octree: a wall is refined to whole levels and to its curvature, eight cells
stand between two levels, and layers are added; on an elbow the mesh had four
times the cells shown (MEASURED on ERE-5: 7,008 against 27,343).

This walks the refinement snappyHexMesh does, on samples: the background cells
are split where a surface, a feature edge, a distance ramp or the buffer of a
finer level asks for it, and the cells of the seeded space are counted. Where
a level holds more cells than :data:`SAMPLES`, a random part of them stands for
all, so the time does not grow with the mesh. No Qt.
"""
from __future__ import annotations

from dataclasses import dataclass, field as _field
import math

import numpy as np

#: Cells looked at on each level; the rest are counted through them.
SAMPLES = 12000
#: DP-7778. Crossings of the surfaces with the lines between the cells looked
#: at for one level, and into how many pieces of the walls they are divided
#: when a level has more. A bound on time, not on the mesh.
HITS, PATCHES = 150_000, 24
#: Pieces of one file told apart.
PIECES = 40
#: What Gmsh puts in a cube, and on a square, of the edge length asked for.
#: Its tetrahedra are not the regular ones the size field tool counts (8.5):
#: MEASURED on Gmsh 4.15.2, a box without layers has 5.3.
TETS_PER_CUBE, TRIANGLES_PER_SQUARE = 5.0, 4 / math.sqrt(3)
#: Points of one surface where the cells its layers grow on are looked up.
WALL_SAMPLES = 2000
#: Points that stand for the surfaces.
SURFACE_POINTS = 12000


@dataclass
class Surface:
    """One surface as snappy refines it."""

    triangles: np.ndarray
    minimum: int = 0
    maximum: int = 0
    layers: int = 0
    #: ``[[distance, level], ...]``, nearest first.
    ramp: list = _field(default_factory=list)
    #: Its feature edges, (n, 2, 3), and their level.
    edges: np.ndarray | None = None
    edge_level: int = 0


class Region:
    """One entry of ``refinementRegions`` (DP-8859).

    *mode* and *bands* (``[[distance, level], ...]``, nearest first) are those
    written, *across* the cells across a span, and *skin* a
    ``volume_level_at_walls.Skin`` of the body or shape.
    """

    def __init__(self, mode, bands, skin, across: int = 0):
        self.mode, self.skin, self.across = str(mode), skin, int(across or 0)
        self.bands = [(float(d), int(level)) for d, level in bands]
        self.top = max((level for _d, level in self.bands), default=0)
        self._near = self._spans = None

    def box(self):
        """``(low, high)`` round all it refines, or ``None`` without end."""
        if self.mode == 'outside' \
                or not len(self.skin.triangles):
            return None
        points = self.skin.triangles.reshape(-1, 3)
        more = 0 if self.mode == 'inside' else max(d for d, _l in self.bands)
        return points.min(axis=0) - more, points.max(axis=0) + more

    def _away(self, points):
        """How far *points* are from the surface."""
        from foammesh.core.geometry.clear_point import _distances
        from foammesh.openfoam.volume_level_at_walls import LARGE
        triangles = self.skin.triangles
        if len(triangles) <= LARGE:
            return _distances(self.skin.surface(), points)
        if self._near is None:          # as good, and quick, on fine ones
            from scipy.spatial import cKDTree
            self._near = cKDTree(np.concatenate(
                [triangles.mean(axis=1), triangles[:, 0]]))
        return self._near.query(points)[0]

    def _held(self, points):
        solids = self.skin.solids()
        return (_inside(points, solids).any(axis=1) if solids else None)

    def _span_levels(self, edge, rng):
        """``(tree of wall points, level each asks for)`` of a span mode: the
        level that puts *across* cells between two faces of the surface."""
        if self._spans is None:
            from scipy.spatial import cKDTree
            triangles = self.skin.triangles
            pick, share, _normals, _total = _spread(
                triangles, WALL_SAMPLES, rng)
            if not len(pick):
                self._spans = None, None
                return self._spans
            # OpenFOAM blends the gaps at the corners of the nearest triangle.
            gap = (corner_gaps(triangles, pick, self.mode == 'outsideSpan')
                   * share).sum(axis=1)
            # At least 1, however wide the gap and where there is none:
            # OpenFOAM takes the log2 of the ratio as a whole number, and
            # that of 0 as 0.
            level = np.floor(np.log2(np.maximum(
                self.across * edge / np.maximum(gap, 1e-30), 1.0)
                )).astype(int) + 1
            self._spans = (
                cKDTree((triangles[pick] * share[:, :, None]).sum(axis=1)),
                np.minimum(level, self.top))
        return self._spans

    def splits(self, points, level, raised, edge, between, rng):
        """Whether cells of *level* at the centres *points* are split.

        *edge* is that of a background cell. Round a finer region stand
        *between* cells of each level between, as round a wall.
        """
        out = np.zeros(len(points), dtype=bool)
        if self.top + raised <= level or not len(points):
            return out
        if self.mode.endswith('Span'):
            tree, asked = self._span_levels(edge / 2 ** raised, rng)
            if tree is None:
                return out
            away, index = tree.query(
                points, distance_upper_bound=self.bands[0][0])
            # On both sides: snappyHexMesh asks the nearest wall alone.
            near = np.isfinite(away)
            out[near] = asked[index[near]] + raised > level
            return out

        def aside(top):
            return between * edge / 2 ** level * (
                1 - 2.0 ** (1 - (top + raised - level)))
        if self.mode == 'distance':
            away = self._away(points)
            for distance, top in self.bands:
                if top + raised > level:
                    out |= away <= distance + aside(top)
            return out
        held = self._held(points)
        if held is None:                # it does not close: snappy skips it
            return out
        out = held == (self.mode == 'inside')
        rest = np.nonzero(~out)[0]
        if aside(self.top) and len(rest):
            out[rest] = self._away(points[rest]) <= aside(self.top)
        return out


def _spread(triangles, count, rng):
    """``(which triangle, share of each corner, normals, doubled area)`` of
    *count* points spread over *triangles*; *normals* are not of length 1."""
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    normals = np.cross(b - a, c - a)
    double = np.linalg.norm(normals, axis=1)
    total = float(double.sum())
    if not total or count < 1:
        return np.zeros(0, dtype=int), np.zeros((0, 3)), normals, 0.0
    pick = np.searchsorted(np.cumsum(double) / total,
                           (np.arange(count) + rng.random(count)) / count)
    pick = np.minimum(pick, len(triangles) - 1)
    u, v = rng.random(count), rng.random(count)
    over = u + v > 1
    u[over], v[over] = 1 - u[over], 1 - v[over]
    return pick, np.column_stack((1 - u - v, u, v)), normals, total


def _on_triangles(triangles, count, rng):
    """``(points, normals, area each stands for)`` spread over *triangles*."""
    pick, share, normals, total = _spread(triangles, count, rng)
    if not len(pick):
        return np.zeros((0, 3)), np.zeros((0, 3)), 0.0
    normals = normals[pick]
    return ((triangles[pick] * share[:, :, None]).sum(axis=1),
            normals / np.linalg.norm(normals, axis=1)[:, None],
            0.5 * total / count)


#: DP-8946. The faces a gap ends on: those whose normal, times that of the
#: face it starts on, is below this. ``surfaceFeatures`` has 80 for the angle
#: of tolerance where the dictionary has none, and takes it for radians:
#: ``cos(pi - 80)``. So a face at a right angle ends a gap as well.
OPPOSITE = math.cos(math.pi - 80)


def corner_gaps(triangles, pick, outside: bool) -> np.ndarray:
    """The gap at the three corners of the triangles *pick*, (n, 3).

    DP-8946. ``triSurface::extractPointCloseness``: one value for each corner,
    the least of its triangles, each looked along its normal from a tenth of
    the way to its centre. In single precision, as an STL file is read: a gap
    of 0.2 m is a little more than that, and 16 cells of 0.025 m across it are
    level 1, not 2.
    """
    from vtkmodules.vtkCommonCore import reference
    from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

    from foammesh.openfoam.volume_level_at_walls import Skin
    triangles = triangles.astype(np.float32).astype(float)
    normals = np.cross(triangles[:, 1] - triangles[:, 0],
                       triangles[:, 2] - triangles[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1), 1e-300)[:, None]
    points = triangles.reshape(-1, 3)
    size = float(np.ptp(points, axis=0).max())
    # Which corners are one point.
    order = np.lexsort(points.T)
    new = np.any(points[order][1:] != points[order][:-1], axis=1)
    corner = np.empty(len(points), dtype=int)
    corner[order] = np.concatenate(([0], np.cumsum(new)))
    corner = corner.reshape(-1, 3)
    wanted = np.zeros(corner.max() + 1, dtype=bool)
    wanted[corner[pick]] = True
    face, slot = np.nonzero(wanted[corner])
    way = (1.0 if outside else -1.0) * normals[face]
    start = .9 * triangles[face, slot] + .1 * triangles[face].mean(axis=1)
    locator = vtkStaticCellLocator()
    locator.SetDataSet(Skin(triangles).surface())
    locator.BuildLocator()
    found = np.full(len(face), 1e15)
    share, sub, cell = reference(0.0), reference(0), reference(0)
    hit, where = [0.0] * 3, [0.0] * 3
    for index, (a, b) in enumerate(zip(
            (start + 1e-6 * size * way).tolist(),
            (start + 2 * size * way).tolist())):
        if locator.IntersectWithLine(
                a, b, 0.0, share, hit, where, sub, cell) and float(
                    normals[face[index]] @ normals[cell.get()]) < OPPOSITE:
            found[index] = math.dist(start[index], hit)
    gaps = np.full(len(wanted), 1e15)
    np.minimum.at(gaps, corner[face, slot], found)
    return gaps[corner[pick]]


def _crossings(place, along, low, high):
    """Where the lines of whole numbers along axis *along* cross triangles.

    ``(triangle, whole numbers of the two other axes, how far along)``; only
    the lines from *low* up to *high* are looked at.
    """
    a, b = (along + 1) % 3, (along + 2) % 3
    # Most triangles of a fine surface lie between the lines.
    least, most = place.min(axis=1), place.max(axis=1)
    kept = np.nonzero((np.ceil(least[:, a]) <= most[:, a])
                      & (np.ceil(least[:, b]) <= most[:, b]))[0]
    place = place[kept]
    normals = np.cross(place[:, 1] - place[:, 0], place[:, 2] - place[:, 0])
    faced = np.abs(normals[:, along]) > 1e-9 * np.linalg.norm(normals, axis=1)

    def spread(first, last):
        many = np.where(np.isfinite(first) & np.isfinite(last),
                        np.maximum(last - first + 1, 0), 0).astype(np.int64)
        item = np.repeat(np.arange(len(many)), many)
        return item, first[item] + np.arange(len(item)) - np.repeat(
            np.cumsum(many) - many, many)

    # The rows a triangle reaches over, then the lines between its two sides
    # in each.
    first = np.maximum(np.ceil(place[:, :, b].min(axis=1)), low[b])
    item, row = spread(np.where(faced, first, np.inf), np.minimum(
        np.floor(place[:, :, b].max(axis=1)), high[b]))
    left, right = np.full(len(item), np.inf), np.full(len(item), -np.inf)
    for one, two in ((0, 1), (1, 2), (2, 0)):
        p, q = place[item, one], place[item, two]
        with np.errstate(divide='ignore', invalid='ignore'):
            share = (row - p[:, b]) / (q[:, b] - p[:, b])
            at = p[:, a] + share * (q[:, a] - p[:, a])
        met = (share >= 0) & (share <= 1)
        left = np.where(met, np.minimum(left, at), left)
        right = np.where(met, np.maximum(right, at), right)
    line, across = spread(np.maximum(np.ceil(left), low[a]),
                          np.minimum(np.floor(right), high[a]))
    item, row = item[line], row[line]
    start, normal = place[item, 0], normals[item]
    with np.errstate(divide='ignore', invalid='ignore'):
        depth = start[:, along] - (
            (across - start[:, a]) * normal[:, a]
            + (row - start[:, b]) * normal[:, b]) / normal[:, along]
    return (kept[item], across.astype(np.int64), row.astype(np.int64),
            depth)


def _hits(triangles, origin, edge, low, high):
    """The triangles snappyHexMesh finds between a cell and the next ones.

    On the grid of cells *edge* from *origin*, *low* up to *high*: where the
    line from cell centre to cell centre crosses them, and where the lines to
    the four halves of the next cell do, should that be split. Two times
    ``(cell, triangle)``.
    """
    low, high = np.asarray(low) - 1, np.asarray(high) + 1
    # A hair off the centres, so that no line runs along an edge.
    place = (triangles - origin) / edge - 0.5 - np.array([3e-7, 5e-7, 7e-7])
    found = {0: ([], []), 1: ([], [])}

    def add(finer, along, item, across, row, cell):
        cells = np.empty((len(item), 3), dtype=np.int64)
        cells[:, (along + 1) % 3], cells[:, (along + 2) % 3] = across, row
        cells[:, along] = cell
        inside = np.all((cells >= low) & (cells <= high), axis=1)
        found[finer][0].append(cells[inside])
        found[finer][1].append(item[inside])

    for along in range(3):
        a, b = (along + 1) % 3, (along + 2) % 3
        item, across, row, depth = _crossings(place, along, low, high)
        for beside in (0, 1):
            add(0, along, item, across, row, np.floor(depth) + beside)
        # The centres of the halves are 3/4 on and 1/4 aside. Leaned back and
        # three times as wide, those lines are lines of whole numbers too.
        for lean_a in (-1, 1):
            for lean_b in (-1, 1):
                leant = place.copy()
                leant[:, :, a] = 3 * place[:, :, a] \
                    - lean_a * place[:, :, along]
                leant[:, :, b] = 3 * place[:, :, b] \
                    - lean_b * place[:, :, along]
                least, most = low.astype(float), high.astype(float)
                for axis, lean in ((a, lean_a), (b, lean_b)):
                    ends = lean * low[along], lean * high[along]
                    least[axis] = 3 * low[axis] - max(ends)
                    most[axis] = 3 * high[axis] - min(ends)
                item, across, row, depth = _crossings(
                    leant, along, least, most)
                for cell, on in ((np.floor(depth), 1), (np.ceil(depth), -1)):
                    at_a = across + lean_a * cell.astype(np.int64)
                    at_b = row + lean_b * cell.astype(np.int64)
                    real = (at_a % 3 == 0) & (at_b % 3 == 0) & (
                        on * (depth - cell) <= 0.75)
                    add(1, along, item[real], at_a[real] // 3,
                        at_b[real] // 3, cell[real])
    return [(np.concatenate(cells), np.concatenate(which))
            for cells, which in found.values()]


def _turned(cells, normals, angle):
    """The cells snappyHexMesh refines because the surface turns in them.

    DP-7778. Its own two tests (``markSurfaceCurvatureRefinement``): two
    normals met by the lines of one cell are further apart than *angle*, or
    one of a cell and one of the cell beside it, unless all that one of them
    meets the other meets too. *cells* are ``(key, steps to the next cells)``,
    a key for each of *normals*.
    """
    keys, steps = cells
    order = np.argsort(keys, kind='stable')
    keys, normals = keys[order], normals[order]
    _here, starts, sizes = np.unique(keys, return_index=True,
                                     return_counts=True)
    # Where that many triangles cross one cell, a few tell as much.
    few = np.arange(len(keys)) - np.repeat(starts, sizes) < 24
    keys, normals = keys[few], normals[few]
    here, starts, sizes = np.unique(keys, return_index=True, return_counts=True)
    own = np.repeat(np.arange(len(here)), sizes)
    limit, turned = math.cos(math.radians(angle)), np.zeros(len(here), bool)
    for apart in range(1, int(sizes.max())):
        first = np.nonzero(own[apart:] == own[:-apart])[0]
        turned[own[first[np.einsum('ij,ij->i', normals[first],
                                   normals[first + apart]) < limit]]] = True

    def against(one, two):
        """Every normal of cells *one* against every one of cells *two*:
        whether two are further apart, and whether *two* has all of *one*."""
        count = sizes[one] * sizes[two]
        pair = np.repeat(np.arange(len(one)), count)
        place = np.arange(len(pair)) - np.repeat(np.cumsum(count) - count, count)
        row, column = place // sizes[two][pair], place % sizes[two][pair]
        mine = normals[starts[one][pair] + row]
        other = normals[starts[two][pair] + column]
        wide = np.bincount(pair, np.einsum('ij,ij->i', mine, other) < limit,
                           len(one)) > 0
        begins = np.nonzero(column == 0)[0]
        shared = np.logical_or.reduceat(
            ((mine - other) ** 2).sum(axis=1) < 1e-6, begins)
        return wide, np.bincount(pair[begins], shared,
                                 len(one)) >= sizes[one]

    for step in steps:
        at = np.minimum(np.searchsorted(here, here + step), len(here) - 1)
        one = np.nonzero(here[at] == here + step)[0]
        if not len(one):
            continue
        two = at[one]
        wide, within = against(one, two)
        both = wide & ~within & ~against(two, one)[1]
        turned[one[both]] = turned[two[both]] = True
    return here[turned]


def _reached(sure, loose, steps, through):
    """*sure*, and the cells of *loose* that are beside one, or beside such a
    cell in turn; with the cells *through* as well where there are any."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    every = np.union1d(sure, loose)
    if not len(every):
        return every
    pairs = []
    for step in steps:
        at = np.minimum(np.searchsorted(every, every + step), len(every) - 1)
        one = np.nonzero(every[at] == every + step)[0]
        pairs.append(np.stack([one, at[one]]))
    pairs = np.concatenate(pairs, axis=1)
    count, part = connected_components(coo_matrix(
        (np.ones(pairs.shape[1], bool), pairs), (len(every),) * 2), False)
    begun = np.zeros(count, bool)
    begun[part[np.isin(every, sure) | np.isin(every, through)]] = True
    return every[begun[part]]


def _turning(points, triangles, normals, origin, edge, counts, angle, rng):
    """Which *points* of the surfaces lie where the surface turns by *angle*
    in the cells *edge* large.

    A cell beside a split one is compared with its halves, and so more of the
    wall turns there: what is split at a rim goes on along a pipe. Up to
    :data:`HITS` crossings all cells are looked at; on finer ones
    :data:`PATCHES` pieces of the walls, and a point takes the answer of the
    nearest point looked at.
    """
    from scipy.spatial import cKDTree
    top = np.asarray(counts) - 1
    cell = np.clip(np.floor((points - origin) / edge).astype(np.int64), 0, top)
    out = np.zeros(len(points), dtype=bool)
    area = np.abs(0.5 * np.cross(triangles[:, 1] - triangles[:, 0],
                                 triangles[:, 2] - triangles[:, 0]))
    crossings = float((area.sum(axis=0) * edge / float(edge.prod())).sum())
    whole = 2 * crossings <= HITS
    if whole:
        windows = [(np.zeros(3, dtype=np.int64), top)]
    else:
        # So many cells across that all pieces together hold HITS crossings.
        half = max(2, int(math.sqrt(HITS / PATCHES / 6) / 2))
        windows = [(np.maximum(at - half, 0), np.minimum(at + half, top))
                   for at in cell[rng.permutation(len(cell))[:PATCHES]]]
    low, high = triangles.min(axis=1), triangles.max(axis=1)
    looked = []
    for least, most in windows:
        near = np.all((high >= origin + (least - 2) * edge)
                      & (low <= origin + (most + 3) * edge), axis=1)
        first, span = least - 2, most - least + 5
        steps = np.array([span[1] * span[2], span[2], 1], dtype=np.int64)
        (plain, which), (finer, also) = _hits(
            triangles[near], origin, edge, least, most)
        plain, finer = (plain - first) @ steps, (finer - first) @ steps
        turns = normals[near]
        sure = _turned((plain, steps), turns[which], angle) \
            if len(plain) else plain
        keys, which = np.concatenate([plain, finer]), np.concatenate(
            [which, also])
        loose = _turned((keys, steps), turns[which], angle) \
            if len(keys) else keys
        # What comes into a piece from outside it is not seen.
        place = np.stack(np.unravel_index(loose, span), axis=1) + first
        border = loose[np.any(((place <= least) & (least > 0)) | (
            (place >= most) & (most < top)), axis=1)]
        looked.append((least, most, first, steps, sure, loose, border))
    begun = any(len(item[4]) for item in looked)
    seen = np.zeros(len(points), dtype=bool)
    for least, most, first, steps, sure, loose, border in looked:
        mine = np.all((cell >= least) & (cell <= most), axis=1)
        seen |= mine
        out[mine] |= np.isin((cell[mine] - first) @ steps, _reached(
            sure, loose, steps, border if begun else border[:0]))
    if seen.any() and not seen.all():
        _d, nearest = cKDTree(points[seen]).query(points[~seen], workers=-1)
        out[~seen] = out[seen][nearest]
    return out


def _curved(laid, block, counts, edge, raised, angle, rng):
    """The level the walls get at the points *laid* on each surface: its
    minimum, and more where the surfaces turn, from one to the next as well."""
    levels = [np.full(len(p), item.minimum) for item, p, _n, _each in laid]
    for step in range(min((item.minimum for item, *_ in laid), default=0),
                      max((item.maximum for item, *_ in laid), default=0)):
        asked = [k for k, (item, *_) in enumerate(laid)
                 if item.maximum > step and (levels[k] == step).any()]
        if not asked:
            continue
        triangles = np.concatenate([item.triangles for item, *_ in laid
                                    if item.maximum > step])
        normals = np.cross(triangles[:, 1] - triangles[:, 0],
                           triangles[:, 2] - triangles[:, 0])
        size = np.linalg.norm(normals, axis=1)
        whole = size > 0
        turning = _turning(
            np.concatenate([laid[k][1][levels[k] == step] for k in asked]),
            triangles[whole], normals[whole] / size[whole][:, None],
            block[:, 0], edge / 2 ** (raised + step),
            counts * 2 ** (raised + step), angle, rng)
        for k in asked:
            here = np.nonzero(levels[k] == step)[0]
            levels[k][here[turning[:len(here)]]] = step + 1
            turning = turning[len(here):]
    return levels


def _in_a_body(rows, of_file) -> np.ndarray:
    """Whether a point is in a body: *rows* of :func:`_inside`. In the hole
    of a body it is outside that one."""
    around = np.zeros((len(rows), max(of_file) + 1), dtype=int)
    np.add.at(around.T, of_file, rows.T)
    return np.any(around % 2, axis=1)


def cells_in_bodies(field, files, layered, layers: int,
                    cap: float = 0.0, floor: float = 0.0,
                    factor: float = 1.0) -> int | None:
    """The cells Gmsh makes of a size field in the closed bodies of *files*.

    DP-7778. ``layered`` is the triangles of each surface with *layers* on it,
    ``cap``, ``floor`` and ``factor`` the largest size, the smallest and the
    size factor of the run (``size_in_run``). ``None`` where *files* close no body.
    """
    from foammesh.core.gmsh.sizing import size_in_run
    solids, of_file = _pieces(files, PIECES)
    if not solids:
        return None
    rng = np.random.default_rng(7778)

    def capped(sizes):
        return size_in_run(sizes, cap, floor, factor)

    edges, centres = field.leaf_edges(), field.leaf_centres()
    # The bodies may fill little of the field: looked for in their box only.
    boxes = np.array([solid.GetBounds() for solid in solids]).reshape(-1, 3, 2)
    least = np.maximum(centres - edges[:, None] / 2, boxes[:, :, 0].min(axis=0))
    most = np.minimum(centres + edges[:, None] / 2, boxes[:, :, 1].max(axis=0))
    each = np.prod(np.clip(most - least, 0, None), axis=1) / capped(
        np.asarray(field.leaves_size, float)) ** 3
    if not each.sum():
        return None
    some = rng.choice(len(each), SAMPLES, p=each / each.sum())
    points = least[some] + rng.random((SAMPLES, 3)) * (most - least)[some]
    total = TETS_PER_CUBE * float(each.sum()) * float(
        _in_a_body(_inside(points, solids), of_file).mean())
    for triangles in layered if layers else ():
        at, _normals, area = _on_triangles(triangles, WALL_SAMPLES, rng)
        if len(at):
            sizes = capped(field.lookup(at, outside=float(field.hbulk)))
            total += layers * TRIANGLES_PER_SQUARE * area * float(
                (1.0 / sizes ** 2).sum())
    return int(round(total))


def bodies_hold(files) -> tuple[float, float] | None:
    """The volume and the area of the closed bodies of *files*, ``None``
    where they close none. A hole in a body is counted as filled."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    volume = area = 0.0
    solids = _pieces(files, PIECES)[0]
    for solid in solids:
        points = vtk_to_numpy(solid.GetPoints().GetData())
        corners = points[vtk_to_numpy(
            solid.GetPolys().GetConnectivityArray()).reshape(-1, 3)]
        corners = corners - points.mean(axis=0)
        normals = np.cross(corners[:, 1] - corners[:, 0],
                           corners[:, 2] - corners[:, 0])
        volume += abs(float((corners[:, 0] * normals).sum())) / 6
        area += float(np.linalg.norm(normals, axis=1).sum()) / 2
    return (volume, area) if solids else None


def _inside(points, solids) -> np.ndarray:
    """``(points, solids)``: whether each point is inside each closed solid."""
    import vtkmodules.vtkCommonCore  # noqa: F401
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkPolyData
    from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints
    cloud = vtkPolyData()
    held = vtkPoints()
    held.SetData(numpy_to_vtk(np.ascontiguousarray(points, dtype=float),
                              deep=True))
    cloud.SetPoints(held)
    out = np.zeros((len(points), len(solids)), dtype=bool)
    for index, solid in enumerate(solids):
        box = np.asarray(solid.GetBounds()).reshape(3, 2)
        if not np.any(np.all((points >= box[:, 0]) & (points <= box[:, 1]),
                             axis=1)):
            continue
        test = vtkSelectEnclosedPoints()
        test.SetInputData(cloud)
        test.SetSurfaceData(solid)
        test.SetTolerance(1e-7)
        test.Update()
        out[:, index] = vtk_to_numpy(
            test.GetOutput().GetPointData().GetArray('SelectedPoints')) > 0
    return out


def _solids(files):
    """The closed solids of ``[triangles of one file, ...]``.

    Files that are open are taken together: six files of one face each are a
    box. What is still open then bounds nothing and is left out.
    """
    return _pieces(files, 1)[0]


def _pieces(files, most):
    """``(closed solids, file of each)``, with a file of several bodies told
    apart into at most *most*.

    DP-7778. Each piece of a file is a solid of its own: two pipes in one file
    are two spaces, and only the one with the seed in it is meshed. Of more
    than *most* the smallest stay together.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk, numpy_to_vtkIdTypeArray
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    from .features import _weld

    def edges_of(faces):
        """Of every triangle its three edges, and how many share each."""
        ends = np.sort(faces[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
        _edges, index, shared = np.unique(
            ends, axis=0, return_inverse=True, return_counts=True)
        return index.ravel(), shared

    def closed(triangles):
        # DP-8633. Bodies that touch share an edge between four triangles.
        _points, faces = _weld(np.asarray(triangles, float), 1e-9)
        return bool(len(faces)) and not np.any(edges_of(faces)[1] % 2)

    def pieces(triangles):
        points, faces = _weld(np.asarray(triangles, float), 1e-9)
        # DP-8633. Joined over their edges, two and two as the file has them:
        # it holds one body after the other, so bodies that touch come apart.
        order = np.argsort(edges_of(faces)[0], kind='stable')
        links = (order // 3).reshape(-1, 2)
        count, piece = connected_components(coo_matrix(
            (np.ones(len(links), bool), links.T), (len(faces),) * 2), False)
        low, high = np.full((count, 3), np.inf), np.full((count, 3), -np.inf)
        for corner in points[faces].transpose(1, 0, 2):
            np.minimum.at(low, piece, corner)
            np.maximum.at(high, piece, corner)
        rank = np.empty(count, int)
        rank[np.argsort(-np.linalg.norm(high - low, axis=1),
                        kind='stable')] = np.arange(count)
        rank = np.minimum(rank, most - 1)[piece]
        return [poly(points, faces[rank == k])
                for k in range(rank.max() + 1)]

    def poly(points, faces):
        data, held, cells = vtkPolyData(), vtkPoints(), vtkCellArray()
        held.SetData(numpy_to_vtk(np.ascontiguousarray(points), deep=True))
        cells.SetCells(len(faces), numpy_to_vtkIdTypeArray(
            np.column_stack([np.full(len(faces), 3), faces]).astype(
                np.int64).ravel(), deep=True))
        data.SetPoints(held)
        data.SetPolys(cells)
        return data

    whole, open_files = [], []
    for triangles in files:
        (whole if closed(triangles) else open_files).append(triangles)
    if open_files:
        joined = np.concatenate(open_files)
        if closed(joined):
            whole.append(joined)
    split = [pieces(triangles) for triangles in whole]
    return ([solid for parts in split for solid in parts],
            [index for index, parts in enumerate(split) for _s in parts])


def cells(block, counts, surfaces, *, files, seeds=(), between: int = 3,
          resolve_angle: float = 30.0, far=None, near=None,
          raised: int = 0, regions=()) -> int:
    """The cells of the mesh, layers included.

    ``block`` and ``counts`` are the background grid. ``raised`` is how many
    levels the writer adds to every one of *surfaces* because it coarsened a
    far field, and ``near`` the box it refines back by as many. ``files`` is
    the triangles of each surface file, ``seeds`` the points in the spaces that
    are kept, ``far`` a function that says which points lie in the far field.
    ``regions`` are the :class:`Region` the cells are refined in as well.
    """
    from scipy.spatial import cKDTree
    # DP-9603. The trees are asked with one thread. MEASURED for a car of
    # 400 mm: 1.2 s of window, and 7.3 s with a thread for each processor,
    # made anew at each of the hundred questions.
    rng = np.random.default_rng(7535)
    block = np.asarray(block, dtype=float).reshape(3, 2)
    counts = np.asarray(counts, dtype=int)
    edge = (block[:, 1] - block[:, 0]) / counts
    base = float(edge.max())

    # The surfaces as points: more where the cells are smaller.
    areas = [0.5 * float(np.linalg.norm(np.cross(
        s.triangles[:, 1] - s.triangles[:, 0],
        s.triangles[:, 2] - s.triangles[:, 0]), axis=1).sum())
        if len(s.triangles) else 0.0 for s in surfaces]
    shares = [area * 4.0 ** min(s.maximum, 8)
              for area, s in zip(areas, surfaces)]
    points, normals, levels, spacing, grown = [], [], [], [], []
    ramps = []
    laid = [(item, *_on_triangles(item.triangles, max(200, int(
        SURFACE_POINTS * share / max(sum(shares), 1e-300))), rng))
            for item, area, share in zip(surfaces, areas, shares) if area]
    for (item, p, n, each), level in zip(laid, _curved(
            laid, block, counts, edge, raised, resolve_angle, rng)):
        points.append(p)
        normals.append(n)
        levels.append(level + raised)
        spacing.append(np.full(len(p), math.sqrt(each)))
        if item.layers:
            some = rng.permutation(len(p))[:WALL_SAMPLES]
            # The faces a piece of wall has: those of the cells across it.
            faces = (np.abs(n[some]) * edge).max(axis=1) / float(edge.prod())
            grown.append((item.layers * each * len(p) / len(some) * faces,
                          p[some], n[some]))
        for distance, wanted in item.ramp or ():
            ramps.append((float(distance), int(wanted) + raised, p))
        if item.edges is not None and len(item.edges):
            lengths = np.linalg.norm(item.edges[:, 1] - item.edges[:, 0], axis=1)
            step = max(base / 2 ** (item.edge_level + raised) / 2,
                       float(lengths.sum()) / 20000, 1e-30)
            parts = np.maximum(1, np.ceil(lengths / step).astype(int))
            which = np.repeat(np.arange(len(parts)), parts)
            along = (np.arange(len(which)) - np.repeat(
                np.cumsum(parts) - parts, parts) + 0.5) / parts[which]
            ends = item.edges[which]
            points.append(ends[:, 0] + along[:, None] * (ends[:, 1] - ends[:, 0]))
            normals.append(np.zeros((len(which), 3)))
            levels.append(np.full(len(which), item.edge_level + raised))
            spacing.append(np.full(len(which), step))
    regions = [item for item in regions if item.top + raised > 0]
    if not points and not regions:
        return int(counts.prod())
    points, normals = (np.concatenate(found or [np.zeros((0, 3))])
                       for found in (points, normals))
    levels = np.concatenate(levels or [np.zeros(0, dtype=int)])
    spacing = np.concatenate(spacing or [np.zeros(0)])
    finest = int(max(levels.max(initial=0), raised, *(r[1] for r in ramps),
                     *(item.top + raised for item in regions), 0))
    on_walls, on_edges = {}, {}
    faced = np.any(normals, axis=1)
    for level in range(1, finest + 1):
        for found, which in ((on_walls, faced), (on_edges, ~faced)):
            mine = np.nonzero((levels >= level) & which)[0]
            if len(mine):
                found[level] = (cKDTree(points[mine]), mine)
    ramp_trees = [(distance, level, cKDTree(p)) for distance, level, p in ramps]
    size = [base / 2 ** level for level in range(finest + 2)]

    solids, of_file = _pieces(files, PIECES)
    # No seed says which space is kept: all that is inside a file is.
    kept = {tuple(row) for row in _inside(np.asarray(
        seeds, dtype=float).reshape(-1, 3), solids)} if len(seeds) else None

    def wanted(centres, level):
        """Whether the cells of *level* at *centres* are split."""
        half = edge / 2 ** (level + 1)
        split = np.zeros(len(centres), dtype=bool)
        if raised > level and near is not None:
            box = np.asarray(near, dtype=float).reshape(3, 2)
            split |= np.all((centres + half > box[:, 0])
                            & (centres - half < box[:, 1]), axis=1)
        # A cell is split where the line from its centre to that of the next
        # cell meets a surface, or where a feature edge passes through it.
        for found, across in ((on_walls, 2 * half), (on_edges, half)):
            rest = np.nonzero(~split)[0]
            if level + 1 not in found or not len(rest):
                continue
            tree, mine = found[level + 1]
            reach = float(np.linalg.norm(across) + spacing[mine].max())
            away, index = tree.query(centres[rest], distance_upper_bound=reach)
            hit = np.isfinite(away)
            rest, at = rest[hit], mine[index[hit]]
            offset = centres[rest] - points[at]
            if found is on_edges:
                split[rest] = np.all(
                    np.abs(offset) <= half + spacing[at][:, None] / 2, axis=1)
                continue
            plane = np.einsum('ij,ij->i', offset, normals[at])
            beside = np.abs(offset - plane[:, None] * normals[at])
            split[rest] = (np.abs(plane) <= (1 + 1e-6) * (
                np.abs(normals[at]) * across).max(axis=1)) & np.all(
                beside <= half + spacing[at][:, None], axis=1)
        for above in range(level + 1, finest + 1):
            # Whole cells of the levels between; a wall keeps as many of its
            # own level. DP-7778: up to two are counted from face to face,
            # more as a length from the centres of the cells at the wall
            # (``hexRef8::consistentSlowRefinement2``), in the shortest side
            # of a cell.
            by_length = between > 2
            one = float(edge.min()) / 2 ** above if by_length else size[above]
            between_them = between * (2 ** (above - level) - 2) * one
            for found, reach in (
                    (on_walls, between_them + (
                        (between + 0.5) * one if by_length else 0.0)),
                    (on_edges, between_them)):
                rest = np.nonzero(~split)[0]
                if above not in found or not reach or not len(rest):
                    continue
                away, index = found[above][0].query(
                    centres[rest], p=2 if by_length else 1,
                    distance_upper_bound=reach)
                hit = np.isfinite(away)
                if by_length and found is on_walls:
                    # On a side of the grid it is the cell that would follow
                    # whose centre is taken.
                    at = points[found[above][1][index[hit]]]
                    side = np.any(np.abs(at[:, :, None] - block)
                                  < edge[:, None] / 2 ** (above + 1), axis=(1, 2))
                    hit[hit] = away[hit] <= reach - side * one
                split[rest] |= hit
        for distance, to, tree in ramp_trees:
            rest = np.nonzero(~split)[0]
            if to <= level or not len(rest):
                continue
            away, _i = tree.query(centres[rest], distance_upper_bound=distance)
            split[rest] |= np.isfinite(away)
        for item in regions:
            rest = np.nonzero(~split)[0]
            split[rest] = item.splits(
                centres[rest], level, raised, float(edge.max()), between, rng)
        return split

    def held(centres):
        """Which cells at *centres* are in the space that is kept."""
        keep = np.ones(len(centres), dtype=bool)
        if far is not None:
            keep &= np.asarray(far(centres), dtype=bool)
        if solids and keep.any():
            rows = _inside(centres[keep], solids)
            if kept is not None:
                keep[keep] = [tuple(row) in kept for row in rows]
            elif far is None:
                keep[keep] = _in_a_body(rows, of_file)
        return keep

    corners = np.array(list(np.ndindex(2, 2, 2))) - 0.5

    def walked(centres, weight):
        """The cells made of the background cells at *centres*."""
        total = 0.0
        for level in range(finest + 1):
            split = (wanted(centres, level) if level < finest
                     else np.zeros(len(centres), dtype=bool))
            total += weight * float(held(centres[~split]).sum())
            parents = centres[split]
            if not len(parents):
                break
            centres = (parents[:, None, :] + corners[None] * (
                edge / 2 ** (level + 1))).reshape(-1, 3)
            if len(centres) > SAMPLES:
                some = rng.choice(len(centres), SAMPLES, replace=False)
                weight *= len(centres) / SAMPLES
                centres = centres[some]
        return total

    def picked(shape, most):
        """Some of the cells of a grid of *shape*, and how many each is."""
        everything = int(np.prod(shape))
        pick = (np.arange(everything) if everything <= most
                else rng.choice(everything, most, replace=False)
                if everything < 50_000_000
                else np.unique(rng.integers(0, everything, most)))
        return (np.stack(np.unravel_index(pick, shape), axis=1),
                everything / len(pick))

    # DP-8859. A region may lie in a few of the background cells and hold most
    # of the mesh: the cells round each region are looked at by themselves.
    windows = []
    for item in regions:
        box = item.box()
        if box is None:
            continue
        # A cell more, and the cells of the levels between round it.
        first, last = (np.clip(np.floor((end - block[:, 0]) / edge + way * (
            between + 1)), 0, counts - 1).astype(np.int64)
            for end, way in zip(box, (-1, 1)))
        if np.prod(last - first + 1) < counts.prod() / 2:
            windows.append((first, last))
    windows.sort(key=lambda window: int(np.prod(window[1] - window[0] + 1)))

    def in_window(index, window):
        return np.all((index >= window[0]) & (index <= window[1]), axis=1)

    total = 0.0
    for place, window in enumerate(
            [*windows, (np.zeros(3, dtype=np.int64), counts - 1)]):
        index, weight = picked(tuple(window[1] - window[0] + 1), (
            SAMPLES if place == len(windows)
            else max(1500, SAMPLES // len(windows))))
        index = index + window[0]
        for before in windows[:place]:
            index = index[~in_window(index, before)]
        if len(index):
            total += walked(block[:, 0] + (index + 0.5) * edge, weight)
    # A layer has a cell on every face of the walls, as large as the cell there.
    # DP-7778. The wall of a space that is not kept has none.
    # DP-8246. One between two spaces that are kept has them on both sides.
    for share, at, normal in grown:
        aside = 1e-3 * float(edge.min()) / 2 ** finest * normal
        sides = held(at + aside).astype(int) + held(at - aside)
        if kept is None:                # no seed: which side is not known
            sides = np.minimum(sides, 1)
        beside = sides > 0
        share, at = (share * sides)[beside], at[beside]
        reached = np.zeros(len(at), dtype=int)
        for level in range(finest):
            here = np.nonzero(reached == level)[0]
            if not len(here):
                break
            step = edge / 2 ** level
            inside = np.clip(at[here], block[:, 0], block[:, 1] - 1e-9 * step)
            split = wanted(block[:, 0] + step * (
                np.floor((inside - block[:, 0]) / step) + 0.5), level)
            reached[here[split]] = level + 1
        total += float(np.sum(share * 4.0 ** reached))
    return int(round(total))
