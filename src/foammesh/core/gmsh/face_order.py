"""The order in which the shapes of a drawing cover each other.

SVG, PDF and EPS have no depth: what is written later covers what is written
before. The middle of a face tells the order of small faces, not of large
ones: the floor of a tall box is nearer by its middle than the walls in front
of it, and lay over them (DP-8411); two see-through bodies at one place took
turns (DP-8194). So the few large faces are compared where both of them are,
and each small face and each piece of a line is put among them where it is
(DP-8365: a large triangle of a body among the small faces of a mesh round it
got one depth, before some of those behind it and after some of those before).

Depths are those of the screen, larger is farther.
"""
from __future__ import annotations

import heapq

import numpy as np

#: Wider or higher than this, in window dots, a face or a line is large.
_LARGE = 32.0
#: The most faces that are compared with each other, the largest ones.
_MOST = 1500
#: Depths nearer to each other than this the screen does not tell apart.
_SAME = 1e-7
#: Between the turns of two large faces that cover each other.
_STEP = 1e-7
#: The most pairs of small faces that are looked at, and how many at a time:
#: some 10 s for a drawing of a very large mesh.
_PAIRS, _AT_ONCE = 60_000_000, 2048


def put_in_order(scene, drawn) -> None:
    """Give the large faces and the lines of *scene* the depth of their turn.

    *drawn* holds blocks of faces: ``(first, xy, depth, forward)``, the index
    of the first in ``scene.polygons``, the corners, their depths and how far
    the screen brings the block forward.
    """
    blocks = [block for block in drawn if len(block) == 4]
    if not blocks:
        return
    index = np.concatenate([first + np.arange(len(xy))
                            for first, xy, _d, _f in blocks])
    turn = np.concatenate([depth.mean(axis=1) + forward
                           for _i, _xy, depth, forward in blocks])
    size = np.concatenate([np.ptp(xy, axis=1).max(axis=1)
                           for _i, xy, _d, _f in blocks])
    starts = np.cumsum([0] + [len(xy) for _i, xy, _d, _f in blocks])
    large = np.flatnonzero(size > _LARGE)
    large = np.sort(large[np.argsort(-size[large], kind='stable')[:_MOST]])
    small = np.ones(len(index), bool)
    small[large] = False
    settled = _settle_small(blocks, starts, small, index, turn)
    for row in np.flatnonzero(settled != turn):
        at = index[row]
        scene.polygons[at] = (float(settled[row]), *scene.polygons[at][1:])
    turn = settled
    faces = []
    for at in large:
        block = np.searchsorted(starts, at, side='right') - 1
        _first, xy, depth, forward = blocks[block]
        row = at - starts[block]
        faces.append(_Face(int(index[at]), xy[row], depth[row] + forward,
                           _solid(scene.polygons[index[at]])))
    turns = _place(faces)
    for face, new in zip(faces, turns):
        scene.polygons[face.index] = (new, *scene.polygons[face.index][1:])
    if faces:
        _place_small(scene, faces, turns, blocks, starts, small, index, turn)
    _place_lines(scene, faces, turns)
    _place_points(scene, faces, turns)


def _solid(shape) -> bool:
    look = shape[2] or shape[3]
    return not look or len(look) < 4


class _Face:
    """A large face: its corners, its plane and the sides it ends at."""

    def __init__(self, index, xy, depth, solid):
        self.index, self.solid = index, solid
        self.corners = np.column_stack([xy, depth])
        self.low, self.high = xy.min(axis=0), xy.max(axis=0)
        self.turn = float(depth.mean())
        self.middle = xy.mean(axis=0)
        flat = np.column_stack([xy - self.middle, np.ones(len(xy))])
        self.plane = np.linalg.lstsq(flat, depth, rcond=None)[0]
        self.sides = []                 # a corner and the way in, for each side
        for here, there in zip(xy, np.roll(xy, -1, axis=0)):
            run = there - here
            length = float(np.hypot(*run))
            if length > 1e-6:
                inward = np.array([-run[1], run[0]]) / length
                if inward @ (self.middle - here) < 0:
                    inward = -inward
                self.sides.append((here, inward))

    def depth_at(self, xy):
        return (xy - self.middle) @ self.plane[:2] + self.plane[2]

    def over(self, xy, slack=0.0):
        """Which of the places *xy* it covers."""
        found = ((xy >= self.low - slack) & (xy <= self.high + slack)
                 ).all(axis=1)
        some = np.flatnonzero(found)
        for corner, inward in self.sides:
            some = some[(xy[some] - corner) @ inward > -slack]
        return some


class _Small:
    """The small faces of one block, as arrays: their corners on the screen,
    and the plane each lies in."""

    def __init__(self, xy, depth, rows, index, turn):
        self.rows, self.index, self.turn = rows, index, turn
        self.xy = xy
        self.low, self.high = xy.min(axis=1), xy.max(axis=1)
        self.near, self.far = depth.min(axis=1), depth.max(axis=1)
        self.middle = np.column_stack([xy.mean(axis=1), depth.mean(axis=1)])
        whole = np.dstack([xy, depth]) - self.middle[:, None]
        normal = np.cross(whole, np.roll(whole, -1, axis=1)).sum(axis=1)
        self.area = normal[:, 2] / 2                # its sign: which way round
        self.slope = -normal[:, :2] / np.where(
            abs(normal[:, 2:]) < 1e-9, np.inf, normal[:, 2:])
        # The middle, the corners and the middles of the sides, pulled in a
        # little.
        rim = np.concatenate([whole, (whole + np.roll(whole, -1, axis=1)) / 2],
                             axis=1)[..., :2]
        self.spots = self.middle[:, None, :2] + np.concatenate(
            [0 * rim[:, :1], .9 * rim], axis=1)

    def depth_at(self, some, spots):
        """At the places *spots* (n, m, 2) in the planes of the faces *some*."""
        return self.middle[some, 2, None] + np.einsum(
            'nmi,ni->nm', spots - self.middle[some, None, :2],
            self.slope[some])

    def holds(self, some, spots):
        """Which of the places *spots* (n, m, 2) are in the faces *some*."""
        corners = self.xy[some]
        inside = np.ones(spots.shape[:2], bool)
        way = np.sign(self.area[some])[:, None]
        for here, there in zip(np.moveaxis(corners, 1, 0), np.moveaxis(
                np.roll(corners, -1, axis=1), 1, 0)):
            run, away = (there - here)[:, None], spots - here[:, None]
            inside &= way * (run[..., 0] * away[..., 1]
                             - run[..., 1] * away[..., 0]) >= 0
        return inside


def _boxes(low, high, cell, across):
    """``(cell of the screen, face)`` for each cell a face is in."""
    first, last = (low // cell).astype(int), (high // cell).astype(int)
    wide = last - first + 1
    count = wide[:, 0] * wide[:, 1]
    face = np.repeat(np.arange(len(low)), count)
    step = np.arange(count.sum()) - np.repeat(count.cumsum() - count, count)
    return ((first[face, 1] + step // wide[face, 0]) * across
            + first[face, 0] + step % wide[face, 0]), face


def _settle_small(blocks, starts, small, index, turn):
    """DP-8667. The turns of the small faces, with those of one body put
    before or behind the faces of another that they cover.

    By their middles alone, paint a little behind a slanted surface was before
    the faces beside the one it is under, and came out over them. The faces of
    the block with fewer of them are moved, between those behind and those
    before them where both are. Large faces are seen to elsewhere.
    """
    groups = []
    for start, (_first, xy, depth, forward) in zip(starts, blocks):
        rows = np.flatnonzero(small[start:start + len(xy)])
        good = np.isfinite(xy[rows]).all(axis=(1, 2)) & np.isfinite(
            depth[rows]).all(axis=1)
        rows = rows[good & (xy[rows].max(axis=1) >= 0).all(axis=1)]
        if len(rows):
            groups.append(_Small(xy[rows].astype(float),
                                 depth[rows].astype(float) + forward,
                                 start + rows, index[start + rows],
                                 turn[start + rows]))
    turn, left = turn.copy(), _PAIRS
    groups.sort(key=lambda group: -len(group.rows))
    for at, group in enumerate(groups[1:], 1):
        far = np.full(len(group.rows), np.inf)
        near = np.full(len(group.rows), -np.inf)
        for other in groups[:at]:
            left = _hold_against(group, other, far, near, left)
        moved = (far > near) & (np.isfinite(far) | np.isfinite(near))
        group.turn = np.where(moved, np.clip(
            group.turn, near + _STEP / 2, far - _STEP / 2), group.turn)
        turn[group.rows] = group.turn
    return turn


def _hold_against(group, other, far, near, left) -> int:
    """Take in *far* the turn of the first face of *other* to be drawn over
    which each face of *group* lies, in *near* of those it is under. *left*: how many
    pairs may still be looked at."""
    cell = max(4.0, float(np.percentile(np.ptp(other.xy, axis=1), 90)))
    across = int(max(group.high[:, 0].max(), other.high[:, 0].max())
                 // cell) + 2
    low = [np.maximum(some.low, 0) for some in (group, other)]
    places, whose = _boxes(low[1], np.maximum(other.high, 0), cell, across)
    order = np.argsort(places, kind='stable')
    places, whose = places[order], whose[order]
    for start in range(0, len(group.rows), _AT_ONCE):
        if left <= 0:
            break
        here = slice(start, start + _AT_ONCE)
        mine, who = _boxes(low[0][here], group.high[here], cell, across)
        first = np.searchsorted(places, mine)
        count = np.searchsorted(places, mine, side='right') - first
        left -= int(count.sum())
        step = np.arange(count.sum()) - np.repeat(
            count.cumsum() - count, count)
        a = np.repeat(who, count) + start
        b = whose[np.repeat(first, count) + step]
        meet = ((group.low[a] < other.high[b]) & (group.high[a] > other.low[b])
                ).all(axis=1)
        a, b = np.unique(np.column_stack([a[meet], b[meet]]), axis=0).T \
            if meet.any() else (a[:0], b[:0])
        # Those that are farther at every place come in the right order.
        apart = np.where(group.near[a] > other.far[b], 1,
                         np.where(group.far[a] < other.near[b], -1, 0))
        spots = np.concatenate([group.spots[a], other.spots[b]], axis=1)
        inside = group.holds(a, spots) & other.holds(b, spots)
        meets = inside.any(axis=1)
        a, b, spots, inside, apart = (
            some[meets] for some in (a, b, spots, inside, apart))
        gap = group.depth_at(a, spots) - other.depth_at(b, spots)
        # Where they go through each other, by the most of what they share.
        gap = np.where(inside, gap, 0).sum(axis=1) / inside.sum(axis=1)
        same = abs(gap) < _SAME
        over = np.where(apart != 0, apart < 0, np.where(
            same, group.index[a] > other.index[b], gap < 0))
        np.minimum.at(far, a[over], other.turn[b[over]])
        np.maximum.at(near, a[~over], other.turn[b[~over]])
    return left


def _place(faces) -> list:
    """The turn of each large face, after all that it is before."""
    after = [set() for _ in faces]                 # what is drawn after each
    waits = [0] * len(faces)
    low = np.array([face.low for face in faces]).reshape(-1, 2)
    high = np.array([face.high for face in faces]).reshape(-1, 2)
    behind = [[] for _ in faces]
    for a, one in enumerate(faces):
        meet = ((low[a + 1:] < one.high) & (high[a + 1:] > one.low)).all(axis=1)
        for b in (np.flatnonzero(meet) + a + 1).tolist():
            other = faces[b]
            nearer = _nearer(one, other)
            if nearer is None:
                continue
            if abs(nearer) < _SAME:     # at one place: a see-through one over
                nearer = ((not one.solid) - (not other.solid)
                          or one.index - other.index)
            first, then = (b, a) if nearer > 0 else (a, b)
            after[first].add(then)
            behind[then].append(first)
            waits[then] += 1
    turns = [None] * len(faces)
    ready = [(-face.turn, k) for k, face in enumerate(faces) if not waits[k]]
    heapq.heapify(ready)
    rest = sorted(range(len(faces)), key=lambda k: faces[k].turn)
    while len(rest):
        if ready:
            _turn, k = heapq.heappop(ready)
        else:                          # a ring of faces: the farthest is first
            k = rest.pop()
        if turns[k] is not None:
            continue
        turns[k] = min([faces[k].turn, *(turns[j] - _STEP for j in behind[k]
                                         if turns[j] is not None)])
        for then in after[k]:
            waits[then] -= 1
            if not waits[then]:
                heapq.heappush(ready, (-faces[then].turn, then))
        while rest and turns[rest[-1]] is not None:
            rest.pop()
    return turns


def _among(faces, turns, spots, owner, count, over_at_same, slack=0.0,
           same=_SAME):
    """For *count* shapes the turns they lie between: ``(far, near)``.

    *far* is that of the nearest large face behind the shape, *near* of the
    farthest before it. *spots* are places (x, y, depth) in the shapes,
    *owner* says of which; ``over_at_same(face, spots)`` which lie over a face
    they are in.
    """
    far, near = np.full(count, np.inf), np.full(count, -np.inf)
    order = np.argsort(spots[:, 0], kind='stable')
    spots, owner = spots[order], owner[order]
    for face, turn in zip(faces, turns):
        start, end = np.searchsorted(spots[:, 0], [
            face.low[0] - slack, face.high[0] + slack])
        some = start + face.over(spots[start:end, :2], slack)
        if not len(some):
            continue
        deeper = spots[some, 2] - face.depth_at(spots[some, :2])
        over = np.where(abs(deeper) < same,
                        over_at_same(face, order[some]), deeper < 0)
        mine = owner[some]
        far[mine[over]] = np.minimum(far[mine[over]], turn)
        near[mine[~over]] = np.maximum(near[mine[~over]], turn)
    return far, near


def _between(depth, far, near):
    """*depth* moved between the turns *far* and *near*.

    What is moved to one turn keeps its own order there.
    """
    return (np.maximum(np.minimum(depth, far - _STEP / 2), near + _STEP / 2)
            + depth * _STEP / 8)


def _place_small(scene, faces, turns, blocks, starts, small, index, depth):
    """Put each small face among the large ones, where it is."""
    count = len(index)
    later = np.zeros(count, bool)
    later[small] = [not _solid(scene.polygons[at])
                    for at in index[small].tolist()]

    def between(inside):
        """By the middle, or by the corners, pulled in a little."""
        spots, owner = [], []
        for start, (_first, xy, deep, forward) in zip(starts, blocks):
            rows = np.flatnonzero(small[start:start + len(xy)])
            whole = np.dstack([xy[rows], deep[rows] + forward])
            middle = whole.mean(axis=1, keepdims=True)
            places = middle + .8 * (whole - middle) if inside else middle
            spots.append(places.reshape(-1, 3))
            owner.append(np.repeat(start + rows, places.shape[1]))
        spots, owner = np.concatenate(spots), np.concatenate(owner)

        def over(face, at):
            who = owner[at]
            return np.where(later[who] == (not face.solid),
                            index[who] > face.index, later[who])

        return _among(faces, turns, spots, owner, count, over)

    far, near = between(inside=False)
    # One whose middle is beside a large face may still be partly before it.
    # One that goes through a large face is where its middle is.
    wider = between(inside=True)
    both = np.minimum(far, wider[0]), np.maximum(near, wider[1])
    fits = both[0] > both[1]
    far, near = np.where(fits, both[0], far), np.where(fits, both[1], near)
    place = _between(depth, far, near)
    for row in np.flatnonzero(small & (np.isfinite(far) | np.isfinite(near))):
        at = index[row]
        scene.polygons[at] = (float(place[row]), *scene.polygons[at][1:])


def _nearer(one, other):
    """How far *one* is before *other* where both are; None if nowhere."""
    both = one.corners
    for corner, inward in other.sides:
        inside = (both[:, :2] - corner) @ inward
        kept = []
        for here, there, a, b in zip(both, np.roll(both, -1, axis=0),
                                     inside, np.roll(inside, -1)):
            if a >= 0:
                kept.append(here)
            if a * b < 0:
                kept.append(here + (there - here) * (a / (a - b)))
        if len(kept) < 3:
            return None
        both = np.array(kept)
    x, y = both[:, 0], both[:, 1]
    if abs(x @ np.roll(y, -1) - y @ np.roll(x, -1)) < 0.5:
        return None                                # they only touch
    spot = both.mean(axis=0)
    return float(other.depth_at(spot[:2]) - spot[2])


def _where(faces, turns, spots):
    """:func:`_among` for places that lie over a face they are in."""
    return _among(faces, turns, spots, np.arange(len(spots)), len(spots),
                  lambda _face, at: np.ones(len(at), bool), .5, 10 * _SAME)


def _place_points(scene, faces, turns) -> None:
    if not faces or not scene.points:
        return
    spots = np.array([(*xy, depth) for depth, xy, *_look in scene.points])
    place = _between(spots[:, 2], *_where(faces, turns, spots))
    scene.points[:] = [(float(turn), *point[1:])
                       for turn, point in zip(place, scene.points)]


def _place_lines(scene, faces, turns) -> None:
    """Cut the long lines, and put each piece among the large faces.

    A line that lies in a face is over it, one behind a face is under it.
    """
    if not faces:
        return
    lines, spots, others = [], [], []
    for index, (turn, ends, *look) in enumerate(scene.lines):
        depths = scene.line_depths.get(index)
        if depths is None:                         # a ruler, the axes box
            others.append((turn, ends, *look))
            continue
        whole = np.column_stack([ends, depths])
        size = np.ptp(whole[:, :2], axis=0).max()
        # One that runs far out of the window is not cut without end.
        pieces = int(min(max(np.ceil(size / _LARGE), 1), 500)) \
            if np.isfinite(size) else 1
        along = np.linspace(0, 1, pieces + 1)[:, None]
        cuts = whole[0] + along * (whole[1] - whole[0])
        for a, b in zip(cuts, cuts[1:]):
            lines.append((np.array([a[:2], b[:2]]), *look))
            spots.append((a + b) / 2)
    if not lines:
        return
    spots = np.array(spots)
    far, near = _where(faces, turns, spots)
    # DP-8433. Of two lines in one place (a model's edge and the outline of its
    # space) the later is over the other in all pieces, not by rounding.
    place = _between(spots[:, 2].round(7), far, near)
    scene.lines[:] = others + [
        (float(turn), *line) for turn, line in zip(place, lines)]
    scene.line_depths.clear()


def met(xy, places, width, height):
    """Which of the faces *xy* have one of the *places* in their box.

    DP-8413. Every piece of the outline of the cutting plane was held against
    every face of the mesh; this counts the places in all boxes at once.
    """
    def dots(at):
        return np.clip(np.nan_to_num(at), 0, [width - 1, height - 1]
                       ).astype(int)

    counted = np.zeros((height + 1, width + 1), int)
    at = dots(places)
    np.add.at(counted, (at[:, 1] + 1, at[:, 0] + 1), 1)
    counted = counted.cumsum(axis=0).cumsum(axis=1)
    low, high = dots(xy.min(axis=1)), dots(xy.max(axis=1)) + 1
    return (counted[high[:, 1], high[:, 0]] - counted[low[:, 1], high[:, 0]]
            - counted[high[:, 1], low[:, 0]]
            + counted[low[:, 1], low[:, 0]]) > 0
