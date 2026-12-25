"""Points that long thin triangles make a tip of, on a surface that is round.

DP-7840. The size field tool takes the bend at a point from the normals of the
triangles there, over the width of these triangles. At the top of a ball
written to STL the triangles meet in a fan and are thin: a point that stands
0.2 mm proud of a facet 2 mm wide, as every point of the ball does, had a bend
of 32 on a ball of bend 2, and the field a spot of tiny cells there.

What tells such a point from a real tip is the points around it. Those of a
round surface lie on a quadric, whatever triangles join them, and it passes
through the point; no quadric fitted to the points around the tip of a cone
does. A point where it does, and bends much less than the triangles say, is
left out of what the tool is given; the facets around it close over it.

DP-7842. The top of an ellipsoid from STEP has thousands of points, many of
them in one line and a few hundredths of a millimetre apart: those an edge
joins to a point say little of the surface there, and no way to close the
facets over it was better than what was there. So all the points round it are
asked (``_Surface``), and where they tell the bend, any facets that follow the
surface will do. A point that has to stay is as sharp as those that make thin
triangles with it: they are taken out in its place.
"""
from __future__ import annotations

import numpy as np

#: A triangle lower than this over its longest side is thin.
THIN = 0.2
#: A bend this many times that of the quadric is one of the triangles only.
OVER = 1.5
#: How far the point may be from the quadric of its neighbours, over how far
#: it stands off the plane of those next to it.
MISSED = 0.25
#: How far the points around it may be from it, over its own depth.
LOOSE = 0.15
#: The points this far from a point, over its longest edge, tell how much the
#: surface bends there: those of these that say the least.
REACHES = (2, 1, .3, .1, .03, .01)
#: So many points tell it, at least.
ENOUGH = 8
#: What does not lie on the quadric bends the surface more: how far a point
#: there may be from it, over its depth there, ...
EVEN = 0.002
#: ... how much the edges at the point may turn from it, over its turn there,
STRAIGHT = 0.01
#: ... and what the digits of a file may move a point, over its coordinates.
DIGITS = 2e-7
#: The area of a hole of thin triangles over its outline squared, at most: that
#: of a disc is 0.08.
SMALL = 0.03
#: Each pass takes out points that are not close to each other.
PASSES = 400
#: This many edges around its points are at hand for the passes.
NEAR = 12
_ROWS = 1_000_000


def _unit(vectors):
    return vectors / np.maximum(
        np.linalg.norm(vectors, axis=1), 1e-300)[:, None]


def _sum(at, values, count):
    return np.column_stack([np.bincount(at, column, minlength=count)
                            for column in values.T])


def _frame(normals):
    first = _unit(np.cross(
        normals, np.eye(3)[np.argmin(np.abs(normals), axis=1)]))
    return first, np.cross(normals, first)


def bends(points, faces):
    """The bend at every point as the tool works it out (Rusinkiewicz)."""
    count = len(points)
    normal = _unit(np.cross(points[faces[:, 1]] - points[faces[:, 0]],
                            points[faces[:, 2]] - points[faces[:, 0]]))
    at = faces.T.ravel()
    normals = _unit(_sum(at, np.tile(normal, (3, 1)), count))
    u = _unit(points[faces[:, 1]] - points[faces[:, 0]])
    v = np.cross(normal, u)
    dot = lambda a, b: np.einsum('ij,ij->i', a, b)
    uu = uv = vv = ru = rv = su = sv = 0.0
    for a, b in ((2, 1), (0, 2), (1, 0)):
        side = points[faces[:, b]] - points[faces[:, a]]
        turn = normals[faces[:, b]] - normals[faces[:, a]]
        x, y, p, q = dot(side, u), dot(side, v), dot(turn, u), dot(turn, v)
        uu, uv, vv = uu + x * x, uv + x * y, vv + y * y
        ru, rv, su, sv = ru + x * p, rv + y * p, su + x * q, sv + y * q
    with np.errstate(all='ignore'):
        det = uu * vv - uv * uv
        a, d = (vv * ru - uv * rv) / det, (uu * sv - uv * su) / det
        b = ((uu * rv - uv * ru) + (vv * su - uv * sv)) / det / 2
    a, b, d = (np.nan_to_num(item, nan=0, posinf=0, neginf=0)
               for item in (a, b, d))
    first, second = _frame(normals)
    tensor = np.zeros((count, 3))
    for corner in faces.T:
        p, q = _unit(np.column_stack([dot(first[corner], u),
                                      dot(first[corner], v)])).T
        r, s = _unit(np.column_stack([dot(second[corner], u),
                                      dot(second[corner], v)])).T
        tensor += _sum(corner, np.column_stack([
            p * p * a + 2 * p * q * b + q * q * d,
            p * r * a + (p * s + q * r) * b + q * s * d,
            r * r * a + 2 * r * s * b + s * s * d]), count)
    a, b, d = (tensor / np.maximum(
        np.bincount(at, minlength=count), 1)[:, None]).T
    return np.abs(a + d) / 2 + np.hypot((a - d) / 2, b), normals


def _matrix(rows, columns, shape):
    from scipy.sparse import coo_matrix
    found = coo_matrix((np.ones(len(rows), dtype=np.int32), (rows, columns)),
                       shape=shape).tocsr()
    found.sum_duplicates()
    return found


def _lowest(beside, values):
    """The least of every point's own value and those next to it."""
    lowest = values.copy()
    has = np.flatnonzero(np.diff(beside.indptr))
    lowest[has] = np.minimum(lowest[has], np.minimum.reduceat(
        values[beside.indices], beside.indptr[has]))
    return lowest


def _quadrics(points, normals, beside, chosen):
    """``(bend of the quadric, whether it goes through the point, its
    gradient and bends in the frame of the point)`` of the points *chosen*,
    each fitted to the points up to two edges away, itself left out."""
    near = beside[chosen]
    wide = (near @ beside + near).tocsr()
    first, second = _frame(normals[chosen])

    def local(around, width=None):
        row = np.repeat(np.arange(len(chosen)), np.diff(around.indptr))
        apart = points[around.indices] - points[chosen][row]
        other = np.any(apart != 0, axis=1)
        row, apart = row[other], apart[other]
        if width is None:
            width = np.zeros(len(chosen))
            np.maximum.at(width, row, np.linalg.norm(apart, axis=1))
        apart = apart / width[row, None]
        return row, width, *(np.einsum('ij,ij->i', apart, axis[row])
                             for axis in (first, second, normals[chosen]))

    def fit(row, terms, height):
        size = terms.shape[1]
        square = np.zeros((len(chosen), size, size))
        right = np.zeros((len(chosen), size))
        for i in range(size):
            right[:, i] = np.bincount(row, terms[:, i] * height,
                                      minlength=len(chosen))
            for j in range(size):
                square[:, i, j] = np.bincount(
                    row, terms[:, i] * terms[:, j], minlength=len(chosen))
        weights = np.linalg.eigvalsh(square)
        return (np.einsum('ijk,ik->ij', np.linalg.pinv(
            square, rcond=1e-10, hermitian=True), right),
            weights[:, 0] > 1e-8 * weights[:, -1])

    row, width, x, y, z = local(wide)
    terms = np.column_stack([np.ones(len(x)), x, y, x * x / 2, x * y,
                             y * y / 2])
    found, sure = fit(row, terms, z)
    off = np.zeros(len(chosen))
    np.maximum.at(off, row, np.abs(z - np.einsum(
        'ij,ij->i', terms, found[row])))
    a, b, d = found[:, 3:].T
    bend = np.abs(a + d) / 2 + np.hypot((a - d) / 2, b)
    row, _width, x, y, z = local(near, width)
    plane, _sure = fit(row, np.column_stack([np.ones(len(x)), x, y]), z)
    through = (sure & (off <= LOOSE * bend / 2)
               & (np.abs(found[:, 0]) <= MISSED * np.abs(plane[:, 0])))
    return bend / width, through, first, second, found[:, 1:] / np.column_stack(
        [np.ones((len(chosen), 2)), np.repeat(width[:, None], 3, axis=1)])


class _Surface:
    """The surface at a point as all the points round it tell, those that no
    edge joins to it as well: the points next to it can stand in one line."""

    def __init__(self, points, parts):
        from scipy.spatial import cKDTree
        # The points of another part are not of this surface.
        self.size = float(np.abs(points).max())
        self.apart = 10 * self.size * parts
        self.points = points
        self.tree = cKDTree(np.column_stack([points, self.apart]))
        count = len(points)
        self.seen = np.zeros(count, dtype=bool)
        #: The most it bends there, and the frame and quadric that tell so.
        self.bend = np.full(count, np.inf)
        self.frame = np.zeros((count, 3, 3))
        self.shape = np.zeros((count, 5))

    def look(self, at, normals, row, beside):
        """Work it out for the points *at* not seen yet; *beside* are the
        points an edge joins to that of *row*."""
        edge = np.linalg.norm(self.points[beside] - self.points[at[row]],
                              axis=1)
        longest = np.zeros(len(at))
        np.maximum.at(longest, row, edge)
        left = ~self.seen[at]
        self.seen[at] = True
        # How close the points are that it takes to tell.
        close = np.zeros(len(at))
        close[left] = self.tree.query(np.column_stack(
            [self.points[at[left]], self.apart[at[left]]]),
            k=[ENOUGH + 1], workers=-1)[0][:, 0]
        for reach in REACHES:
            some = np.flatnonzero(left & (close < 2.1 * reach * longest))
            if not len(some):
                continue
            place = np.full(len(at), -1)
            place[some] = np.arange(len(some))
            mine = place[row] >= 0
            left[some[self._fit(at[some], normals[some],
                                reach * longest[some], place[row[mine]],
                                beside[mine])]] = False

    def _fit(self, at, normals, reach, row, beside):
        frame = np.stack([*_frame(normals), normals], axis=1)
        turn = np.pi / 4 * np.arange(8)
        around = np.column_stack([np.cos(turn), np.sin(turn)])
        around = np.concatenate([around, around @ [[.46, .19], [-.19, .46]]])
        wanted = self.points[at][:, None] + reach[:, None, None] * np.einsum(
            'kj,njl->nkl', around, frame[:, :2])
        near = self.tree.query(np.concatenate([
            wanted, np.broadcast_to(self.apart[at][:, None, None],
                                    (*wanted.shape[:2], 1))], axis=2),
            workers=-1)[1]
        near.sort(axis=1)
        new = np.ones(near.shape, dtype=bool)
        new[:, 1:] = near[:, 1:] != near[:, :-1]
        apart = np.einsum('nkj,nlj->nkl', self.points[near]
                          - self.points[at][:, None], frame
                          ) / reach[:, None, None]
        flat = np.sum(apart[..., :2] ** 2, axis=2)
        new &= (near != at[:, None]) & (flat < 4)

        def terms(x, y):
            return np.stack([np.ones_like(x), x, y, x * x / 2, x * y,
                             y * y / 2], axis=-1)

        held = terms(apart[..., 0], apart[..., 1]) * new[..., None]
        height = apart[..., 2] * new
        square = np.einsum('nki,nkj->nij', held, held)
        weights, axes = np.linalg.eigh(square)
        sure = (new.sum(axis=1) >= ENOUGH) & (
            weights[:, 0] > 1e-4 * weights[:, -1])
        found = np.einsum('nij,nj->ni', axes, np.einsum(
            'nki,nk,nij->nj', held, height, axes, optimize=True) / np.where(
                weights > 1e-15 * weights[:, -1:], weights, np.inf))
        a, b, d = found[:, 3:].T
        bend = np.abs(a + d) / 2 + np.hypot((a - d) / 2, b)
        digits = DIGITS * self.size / reach
        miss = np.abs(height - np.einsum('nki,ni->nk', held, found))
        most = np.maximum(bend, 2 / EVEN * np.maximum(
            np.abs(found[:, 0]) - digits, 0))
        most = np.maximum(most, np.max(2 * np.maximum(
            miss - digits[:, None], 0) / (LOOSE * flat + EVEN), axis=1))
        # The points next to it stand where the quadric has them.
        x, y, z = (np.einsum('nj,nlj->nl', self.points[beside]
                             - self.points[at[row]], frame[row])
                   / reach[row, None]).T
        flat = x * x + y * y
        miss = np.abs(z - np.einsum('ni,ni->n', terms(x, y), found[row]
                                    ) + found[row, 0])
        np.maximum.at(most, row, 2 * np.maximum(miss - digits[row], 0)
                      / np.maximum(LOOSE * flat + STRAIGHT * np.sqrt(flat),
                                   1e-300))
        most = np.where(sure, most / reach, np.inf)
        less = most < self.bend[at]
        to = at[less]
        self.bend[to] = most[less]
        self.frame[to] = frame[less]
        self.shape[to] = (found[:, 1:] / np.column_stack(
            [np.ones((len(at), 2)), np.repeat(reach[:, None], 3, axis=1)])
            )[less]
        return most <= 1.1 * bend / reach


def _closed(points, faces, star, ring, beside, point, first, second, normal,
            shape, bend):
    """The triangles *star* around *point* with it moved onto the neighbour
    that leaves them closest to the quadric *shape*: ``(rows of star, their
    corners)``, or ``None`` where none is better than what is there nor as
    close as the triangles of a surface that bends by *bend* are."""
    held = faces[star]
    near = points[held] - points[point]
    apart = points[ring] - points[point]
    apart = np.sqrt(np.einsum('ij,ij->i', apart, apart))
    ring = ring[np.argsort(apart, kind='stable')[:16]]
    # The triangles as they are, then with the point on each of these.
    corners = np.concatenate([near[None], np.where(
        (held == point)[None, :, :, None],
        (points[ring] - points[point])[:, None, None], near[None])])
    a, b = (corners[:, :, k] - corners[:, :, 0] for k in (1, 2))
    across = np.stack([a[..., i] * b[..., j] - a[..., j] * b[..., i]
                       for i, j in ((1, 2), (2, 0), (0, 1))], axis=-1)
    centre = corners.sum(axis=2) / 3
    x, y = centre @ first, centre @ second
    want = (normal - (shape[0] + shape[2] * x + shape[3] * y)[..., None]
            * first - (shape[1] + shape[3] * x + shape[4] * y)[..., None]
            * second)
    size = np.einsum('...j,...j->...', across, across)
    score = np.where(size > 0, np.einsum('...j,...j->...', across, want)
                     / np.sqrt(np.maximum(size * np.einsum(
                         '...j,...j->...', want, want), 1e-300)), -1.0)
    # Those with the neighbour in them go.
    gone = np.any(held[None] == ring[:, None, None], axis=2)
    score[1:][gone] = np.inf
    score = score.min(axis=1)
    least = min(float(score[0]), float(np.cos(min(
        np.pi, bend * apart.max() / 2))))
    around_it = set(beside.indices[
        beside.indptr[point]:beside.indptr[point + 1]].tolist())
    for best in np.argsort(-score[1:], kind='stable').tolist():
        if not score[best + 1] > least:
            break
        other = ring[best]
        if gone[best].sum() != 2 or gone[best].all() or len(
                around_it.intersection(beside.indices[beside.indptr[
                    other]:beside.indptr[other + 1]].tolist())) != 2:
            continue
        rows = ~gone[best]
        return rows, np.where(held[rows] == point, other, held[rows])
    return None


def _around(faces, points, rings):
    """*points* (which of them) and those up to *rings* edges away."""
    for _ring in range(rings):
        wider = points.copy()
        wider[faces[points[faces].any(axis=1)]] = True
        points = wider
    return points


def _pass(points, faces, seeds, fast, surface, names, border):
    """One pass around the points *seeds*, those *fast* (added to) left where
    they are; *names* are their numbers in *surface*. Returns ``(faces with the
    points taken out, which of them are left, the points to look at next)``,
    or ``None`` where that reaches the *border* of what is at hand."""
    whole = _around(faces, seeds, 3)
    if (whole & border).any():
        return None
    mine = np.flatnonzero(whole[faces].any(axis=1))
    numbers, local = np.unique(faces[mine], return_inverse=True)
    local, count = local.reshape(-1, 3), len(numbers)
    at = points[numbers]
    bend, normals = bends(at, local)

    a = np.concatenate([local[:, 0], local[:, 1], local[:, 2]])
    b = np.concatenate([local[:, 1], local[:, 2], local[:, 0]])
    beside = _matrix(np.concatenate([a, b]), np.concatenate([b, a]),
                     (count, count))
    # Every edge of an inner point has two triangles, one from either side.
    mine_to_see = whole[numbers] & seeds[numbers]
    rim = np.zeros(count, dtype=bool)
    rim[np.repeat(np.arange(count), np.diff(beside.indptr))[
        beside.data != 2]] = True
    stays = rim | fast[numbers]
    lowest = _lowest(beside, _lowest(beside, bend))
    sharp = mine_to_see & (bend > OVER * lowest)
    if not sharp.any():
        return faces, None, None
    # Where a sharp point has to stay, one next to it can make it so.
    slim = local[_thin(at[local])]
    beside_it = np.zeros(count, dtype=bool)
    beside_it[slim[(sharp & stays)[slim].any(axis=1)]] = True
    chosen = np.flatnonzero(
        sharp | beside_it & whole[numbers] & ~stays)
    near = beside[chosen]
    named = names[numbers]
    surface.look(named[chosen], normals[chosen], np.repeat(
        np.arange(len(chosen)), np.diff(near.indptr)), named[near.indices])
    quadric = surface.bend[named[chosen]]
    even = np.isfinite(quadric)
    frame = surface.frame[named[chosen]]
    shape = surface.shape[named[chosen]]
    over = np.where(sharp[chosen], bend[chosen] / np.maximum(
        quadric, 1e-300), 0)
    # Where the points round it do not tell, those joined to it may.
    rest = np.flatnonzero((over <= OVER) & sharp[chosen] & ~stays[chosen])
    if len(rest):
        reached = np.asarray(near[rest] @ np.diff(beside.indptr)).ravel()
        for part in np.split(rest, np.flatnonzero(np.diff(
                np.cumsum(reached) // _ROWS)) + 1):
            least, through, first, second, bent = _quadrics(
                at, normals, beside, chosen[part])
            more = bend[chosen[part]] / np.maximum(least, 1e-300)
            told = through & (more > OVER)
            part = part[told]
            over[part], even[part], shape[part] = more[told], False, bent[told]
            frame[part] = np.stack([
                first[told], second[told], normals[chosen[part]]], axis=1)
    false = np.zeros(count)
    false[chosen] = np.where(over > OVER, over, 0)
    own = ~stays[chosen] & (false[chosen] > 0)
    held = np.zeros(count)
    held[chosen] = np.where(even & stays[chosen], false[chosen], 0)
    worst = np.zeros(count)
    for corner in range(3):
        np.maximum.at(worst, slim[:, corner], held[slim].max(axis=1))
    false = np.where(stays, 0, np.maximum(false, worst))
    order = np.flatnonzero(own | even & (false[chosen] > 0))
    if not len(order):
        return faces, None, None
    # The worst first, and none whose neighbours are those of one taken out,
    # but for one: a point in the middle of a fan is next to hundreds.
    order = order[np.argsort(-false[chosen[order]], kind='stable')]
    taken = np.zeros(count, dtype=bool)
    stars = _matrix(local.ravel(), np.repeat(np.arange(len(local)), 3),
                    (count, len(local)))
    faces, left = faces.copy(), np.ones(len(faces), dtype=bool)
    seen = np.zeros(len(points), dtype=bool)
    for index in order:
        point = chosen[index]
        ring = beside.indices[beside.indptr[point]:beside.indptr[point + 1]]
        if taken[point] or np.count_nonzero(taken[ring]) > 1:
            continue
        star = stars.indices[stars.indptr[point]:stars.indptr[point + 1]]
        closed = _closed(at, local, star, ring, beside, point,
                         *frame[index], shape[index],
                         quadric[index] if even[index] else 0)
        if closed is None:
            fast[numbers[point]] = True
            continue
        rows, corners = closed
        faces[mine[star[rows]]] = numbers[corners]
        left[mine[star[~rows]]] = False
        taken[ring] = taken[point] = True
        fast[numbers[ring]] = False
        seen[numbers[ring]] = True
    seen[numbers[chosen[order]]] = True
    return faces, left, _around(faces, seen, 2)


def _thin(corners):
    """Which of the triangles *corners* are thin and have an area."""
    long = np.zeros(len(corners))
    for k in range(3):
        np.maximum(long, np.sum(
            (corners[:, k] - corners[:, k - 1]) ** 2, axis=1), out=long)
    double = np.linalg.norm(np.cross(
        corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1)
    return (double < THIN * long) & (double > 1e-12 * long)


def false_edges(points, faces, surface, beside, ends, turn, sharp, normals,
                areas, angle):
    """Which of the edges *ends*, between the triangles *beside* that turn by
    *turn* degrees, are *sharp* only because of a few thin triangles: a hole
    in the surface without them, small, that the surface goes on around in one
    way, and at whose points it bends no more than that."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    found = np.zeros(len(ends), dtype=bool)
    slim = np.zeros(len(faces), dtype=bool)
    slim[beside[sharp].ravel()] = True
    at = np.flatnonzero(slim)
    slim[at] = _thin(points[faces[at]])
    if not slim.any():
        return found
    on = slim[beside]
    both = beside[on.all(axis=1)]
    hole = connected_components(coo_matrix(
        (np.ones(len(both)), (both[:, 0], both[:, 1])),
        shape=(len(faces), len(faces))), directed=False)[1]
    count = int(hole.max()) + 1
    first, second = on[:, 0] & ~on[:, 1], on[:, 1] & ~on[:, 0]
    of = hole[np.concatenate([beside[first, 0], beside[second, 1]])]
    out = normals[np.concatenate([beside[first, 1], beside[second, 0]])]
    rim = ends[np.concatenate([np.flatnonzero(first), np.flatnonzero(second)])]
    rim = np.bincount(of, np.linalg.norm(
        points[rim[:, 0]] - points[rim[:, 1]], axis=1), minlength=count)
    mean = _unit(_sum(of, out, count))
    apart = np.zeros(count)
    np.maximum.at(apart, of, 1 - np.einsum('ij,ij->i', out, mean[of]))
    # The two sides of a sharp edge are never within half its angle.
    fits = (np.bincount(of, minlength=count) > 1) & (
        apart < 1 - np.cos(np.radians(angle) / 2)) & (
        np.bincount(hole, areas, minlength=count) < SMALL * rim ** 2)
    slim = np.flatnonzero(sharp & (on & fits[hole[beside]]).any(axis=1))
    if not len(slim):
        return found
    # A point has a number for each surface it is in.
    numbers, own = np.unique(
        surface[:, None] * np.int64(len(points)) + faces, return_inverse=True)
    own, places = own.reshape(-1, 3), points[numbers % len(points)]
    ends = np.searchsorted(numbers, surface[beside[slim, :1]] * np.int64(
        len(points)) + ends[slim])
    at, ends = np.unique(ends, return_inverse=True)
    ends = ends.reshape(-1, 2)
    mine = np.zeros(len(places), dtype=bool)
    mine[at] = True
    near = own[mine[own].any(axis=1)]
    corners = places[near]
    across = np.cross(corners[:, 1] - corners[:, 0],
                      corners[:, 2] - corners[:, 0])
    normals = _unit(_sum(near.T.ravel(), np.tile(across, (3, 1)),
                         len(places)))[at]
    pairs = np.concatenate([near[:, [i, j]] for i in range(3)
                            for j in range(3) if i != j])
    pairs = pairs[mine[pairs[:, 0]]]
    told = _Surface(places, numbers // len(points))
    told.look(at, normals, np.searchsorted(at, pairs[:, 0]), pairs[:, 1])
    corners = points[faces[beside[slim]]]
    wide = np.linalg.norm(corners - np.roll(corners, 1, axis=2),
                          axis=3).max(axis=(1, 2))
    # At a real step the points beside it stand off by over ten times its turn.
    found[slim] = told.bend[at][ends].max(axis=1) * wide \
        < 5 * np.radians(turn[slim])
    return found


def without_false_tips(points, faces, parts):
    """``(points, faces, which of the triangles given are left)`` without the
    points that only the triangles make sharp, or ``None`` where there is
    none. The points on the rim of a part are never touched."""
    thin = _thin(points[faces])
    if not thin.any():
        return None
    # A point has a number for each part it is in: parts are not neighbours.
    numbers, own = np.unique(
        parts[:, None] * np.int64(len(points)) + faces, return_inverse=True)
    own, places = own.reshape(-1, 3), points[numbers % len(points)]
    seeds = np.zeros(len(places), dtype=bool)
    seeds[own[thin]] = True
    # One with a corner twice is none: the edges it doubles are no rim.
    result = np.all(own != np.roll(own, 1, axis=1), axis=1)
    whole = np.count_nonzero(result)
    fast = np.zeros(len(places), dtype=bool)
    surface = _Surface(places, numbers // len(points))
    passes = PASSES
    while passes and seeds.any():
        # Only what is around these points: a pass is no work for the rest.
        at = np.flatnonzero(result & _around(own[result], seeds, NEAR)[
            own].any(axis=1))
        names, near = np.unique(own[at], return_inverse=True)
        near = near.reshape(-1, 3)
        rest = result.copy()
        rest[at] = False
        border = np.zeros(len(places), dtype=bool)
        border[own[rest]] = True
        border, here, held = border[names], seeds[names], fast[names]
        seeds = np.zeros(len(places), dtype=bool)
        while passes:
            done = _pass(places[names], near, here, held, surface, names,
                         border)
            if done is None:
                seeds[names[here]] = True
                break
            passes -= 1
            near, kept, here = done
            if kept is None:
                break
            result[at[~kept]] = False
            near, at = near[kept], at[kept]
        own[at] = names[near]
        fast[names] = held
    if np.count_nonzero(result) == whole:
        return None
    return places, own[result], result
