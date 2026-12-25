"""DP-8230. Give the wall two bodies have in common one triangulation.

Two bodies that touch are meshed as neighbours where both draw the wall
between them with the same triangles (``runner_v1.separate_shared_faces``).
Two files seldom do: the same square is cut along its other diagonal, or one
wall is larger than the other. MEASURED on two cubes with a full side in
common: 1440 faces of that side joined the two and 1094 more were left a wall
of each, without a word; a small block on a larger one was not joined at all.

:func:`join_common_walls` makes the triangles of the two agree on exactly the
area they both cover, before the shared faces are looked for:

1. every pair of triangles of two surfaces that lie on each other is found:
   facing opposite ways for bodies side by side, and the same way where a body
   stands inside another on its wall (DP-8410);
2. the corners of either on an edge of the other, and the points where their
   edges cross, become corners of both;
3. the area a pair has in common is cut into the same triangles on both
   sides, and what is left of each triangle is cut up to fit;
4. every other triangle that has one of the divided edges is divided with it.

No surface is moved or bent by more than the tolerance, and each stays closed.
The functions here take plain node tables and triangle lists, so they are
tested without Gmsh; :func:`join_model` is the Gmsh side.
"""
from __future__ import annotations

import itertools
import math

import numpy as np

#: How far apart two walls may be and still be one, as a share of the size of
#: the model: the seven digits of an STL, with room to spare.
TOLERANCE = 1e-6

#: How many pairs of triangles are looked at in one step.
CHUNK = 400_000


def _sub(left, right):
    return (left[0] - right[0], left[1] - right[1], left[2] - right[2])


def _dot(left, right):
    return left[0] * right[0] + left[1] * right[1] + left[2] * right[2]


def _cross(left, right):
    return (left[1] * right[2] - left[2] * right[1],
            left[2] * right[0] - left[0] * right[2],
            left[0] * right[1] - left[1] * right[0])


def _key(first, second):
    return (first, second) if first < second else (second, first)


def _turn(a, b, c):
    """Twice the area of a, b, c in a plane; positive when anticlockwise."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _shape(a, b, c):
    """From 0 (flat) to 1 (equal sides), negative when clockwise."""
    longest = max((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2,
                  (c[0] - b[0]) ** 2 + (c[1] - b[1]) ** 2,
                  (a[0] - c[0]) ** 2 + (a[1] - c[1]) ** 2)
    return _turn(a, b, c) / longest / 0.8660254 if longest > 0.0 else 0.0


class _Plane:
    """The plane of one triangle, seen from the side its normal points to."""

    def __init__(self, corners):
        self.origin, second, third = corners
        along = _sub(second, self.origin)
        normal = _cross(along, _sub(third, self.origin))
        size, length = math.sqrt(_dot(normal, normal)), math.sqrt(
            _dot(along, along))
        self.flat = size <= 1e-12 * length * length or not size
        if self.flat:
            return
        self.normal = tuple(value / size for value in normal)
        self.across = tuple(value / length for value in along)
        self.up = _cross(self.normal, self.across)
        self.corners = [self.at(corner) for corner in corners]

    def at(self, point):
        offset = _sub(point, self.origin)
        return _dot(offset, self.across), _dot(offset, self.up)

    def above(self, point):
        return _dot(_sub(point, self.origin), self.normal)


# --------------------------------------------------------------------------- #
# Which triangles lie on each other
# --------------------------------------------------------------------------- #

def _box(points):
    return tuple(zip(*((min(axis), max(axis)) for axis in zip(*points))))


def _alike(rows):
    """Rows of numbers that are the same: ``(number of each row's group,
    where each group begins, its size, the rows in order of group)``."""
    order = np.lexsort(rows.T[::-1])
    new = np.ones(len(rows), dtype=bool)
    new[1:] = (rows[order[1:]] != rows[order[:-1]]).any(axis=1)
    starts = np.flatnonzero(new)
    group = np.empty(len(rows), dtype=np.int64)
    group[order] = np.cumsum(new) - 1
    return group, starts, np.diff(np.append(starts, len(rows))), order


def _corners(coordinates, faces):
    """``(n, 3, 3)`` of the corners of *faces*."""
    return np.array([coordinates[node] for face in faces for node in face],
                    dtype=float).reshape(-1, 3, 3)


def _boxes(corners):
    """``(n, 2, 3)``: the lowest and the highest corner of each box."""
    return np.stack([corners.min(axis=1), corners.max(axis=1)], axis=1)


def _in_box(boxes, box, reach):
    """Which of *boxes* meet the one *box*."""
    return ((boxes[:, 0] <= box[1] + reach).all(axis=1)
            & (boxes[:, 1] >= box[0] - reach).all(axis=1))


def _around(boxes):
    return np.stack([boxes[:, 0].min(axis=0), boxes[:, 1].max(axis=0)])


def _held(cells, spans):
    """``(rows, cells)`` of every cell that each box is in."""
    rows, held = [], []
    for step in itertools.product((0, 1), repeat=3):
        within = np.flatnonzero((spans >= step).all(axis=1))
        rows.append(within)
        held.append(cells[within] + step)
    return np.concatenate(rows), np.concatenate(held)


def _near(left, right, reach):
    """``(rows, rows)`` of the boxes of two tables that meet, in chunks.

    Each pair is looked for in cells of the size of its larger box, where
    either box is in two cells a side at most: a few long triangles among
    many small ones are not held against all of them.
    """
    if not len(left) or not len(right):
        return
    left_rows = np.flatnonzero(_in_box(left, _around(right), reach))
    right_rows = np.flatnonzero(_in_box(right, _around(left), reach))
    if not len(left_rows) or not len(right_rows):
        return
    wide = 0.5 * reach
    tables = [boxes[rows] + np.array([[-wide], [wide]])
              for boxes, rows in ((left, left_rows), (right, right_rows))]
    low = np.minimum(*(table[:, 0].min(axis=0) for table in tables))
    sizes = [(table[:, 1] - table[:, 0]).max(axis=1) for table in tables]
    extent = max(float((table[:, 1] - low).max()) for table in tables)
    unit = max(min(float(np.median(size)) for size in sizes), 4.0 * reach,
               1e-6 * extent, 1e-300)
    levels = [np.ceil(np.log2(np.maximum(size / unit, 1.0))).astype(int)
              for size in sizes]
    for level in np.unique(np.concatenate(levels)):
        size = unit * 2.0 ** level * (1.0 + 1e-9)
        cells = [np.floor((table - low) / size).astype(np.int64)
                 for table in tables]
        many = max(int(cell.max()) for cell in cells) + 2
        for first, second in ((levels[0] == level, levels[1] <= level),
                              (levels[0] < level, levels[1] == level)):
            held = []
            for cell, chosen in zip(cells, (first, second)):
                chosen = np.flatnonzero(chosen)
                rows, places = _held(cell[chosen, 0],
                                     cell[chosen, 1] - cell[chosen, 0])
                keys = (places[:, 0] * many + places[:, 1]) * many + places[
                    :, 2]
                held.append((chosen[rows], keys))
            (ones, keys), (others, sought) = held
            order = np.argsort(sought, kind='stable')
            others, sought = others[order], sought[order]
            start = np.searchsorted(sought, keys, 'left')
            count = np.searchsorted(sought, keys, 'right') - start
            some = count > 0
            ones, keys, start, count = (
                values[some] for values in (ones, keys, start, count))
            ends = np.cumsum(count)
            begun = 0
            while begun < len(ones):
                done = ends[begun - 1] if begun else 0
                until = max(begun + 1, int(np.searchsorted(
                    ends, done + CHUNK, 'right')))
                part = slice(begun, until)
                begun = until
                one = np.repeat(ones[part], count[part])
                place = np.repeat(start[part] - np.concatenate(
                    ([0], np.cumsum(count[part])[:-1])), count[part])
                other = others[place + np.arange(len(one))]
                # Two boxes can have eight cells in common: it is taken in
                # the lowest one.
                first_cell = np.maximum(cells[0][one, 0], cells[1][other, 0])
                kept = ((first_cell[:, 0] * many + first_cell[:, 1]) * many
                        + first_cell[:, 2]) == np.repeat(keys[part],
                                                         count[part])
                one, other = one[kept], other[kept]
                kept = ((tables[0][one, 0] <= tables[1][other, 1])
                        & (tables[1][other, 0] <= tables[0][one, 1])
                        ).all(axis=1)
                if kept.any():
                    yield left_rows[one[kept]], right_rows[other[kept]]


def _turns(a, b, c):
    """:func:`_turn` of rows of points."""
    return ((b[..., 0] - a[..., 0]) * (c[..., 1] - a[..., 1])
            - (b[..., 1] - a[..., 1]) * (c[..., 0] - a[..., 0]))


def _after(polygons, counts):
    """The next corner of every corner of rows of polygons."""
    index = np.arange(polygons.shape[1])[None, :] + 1
    index = np.where(index < counts[:, None], index, 0)
    return np.take_along_axis(polygons, index[..., None], axis=1)


def _clipped(polygons, triangles):
    """The parts of *polygons* inside anticlockwise *triangles*, row by row,
    and how many corners each has; 0 where nothing is left."""
    counts = np.full(len(polygons), polygons.shape[1])
    for index in range(3):
        start = triangles[:, None, index]
        end = triangles[:, None, (index + 1) % 3]
        there = np.arange(polygons.shape[1])[None, :] < counts[:, None]
        after = _after(polygons, counts)
        side, next_side = _turns(start, end, polygons), _turns(
            start, end, after)
        crossed = there & (((side > 0.0) & (next_side < 0.0))
                           | ((side < 0.0) & (next_side > 0.0)))
        share = side / np.where(crossed, side - next_side, 1.0)
        points = np.stack([polygons, polygons + share[..., None]
                           * (after - polygons)], axis=2)
        points = points.reshape(len(points), 2 * points.shape[1], 2)
        kept = np.stack([there & (side >= 0.0), crossed], axis=2)
        kept = kept.reshape(points.shape[:2])
        counts = kept.sum(axis=1)
        counts[counts < 3] = 0
        order = np.argsort(~kept, axis=1, kind='stable')[
            :, :max(3, int(counts.max(initial=0)))]
        polygons = np.take_along_axis(points, order[..., None], axis=1)
    return polygons, counts


class _Planes:
    """:class:`_Plane` of rows of triangles."""

    def __init__(self, corners):
        self.points = corners
        self.origin = corners[:, 0]
        along = corners[:, 1] - self.origin
        normal = np.cross(along, corners[:, 2] - self.origin)
        size = np.sqrt((normal ** 2).sum(axis=1))
        length = np.sqrt((along ** 2).sum(axis=1))
        self.flat = (size <= 1e-12 * length * length) | (size == 0.0)
        self.normal = normal / np.where(self.flat, 1.0, size)[:, None]
        self.across = along / np.where(length == 0.0, 1.0, length)[:, None]
        self.up = np.cross(self.normal, self.across)

    def at(self, rows, points):
        offset = points - self.origin[rows, None]
        return np.stack([(offset * axis[rows, None]).sum(axis=2)
                         for axis in (self.across, self.up)], axis=2)

    def above(self, rows, points):
        return ((points - self.origin[rows, None])
                * self.normal[rows, None]).sum(axis=2)


def _lie_on_each_other(one, rows, other, others, tolerance):
    """Which rows of triangles share an area, facing opposite ways or the
    same."""
    facing = (one.normal[rows] * other.normal[others]).sum(axis=1)
    lying = np.flatnonzero(~one.flat[rows] & ~other.flat[others]
                           & (np.abs(facing) >= 0.9))
    above = one.above(rows[lying], other.points[others[lying]])
    lying = lying[~((above > tolerance).all(axis=1)
                    | (above < -tolerance).all(axis=1))]
    rows, others = rows[lying], others[lying]
    drawn = other.points[others]
    common, counts = _clipped(
        one.at(rows, np.where(facing[lying, None, None] < 0.0,
                              drawn[:, ::-1], drawn)),
        one.at(rows, one.points[rows]))
    after = _after(common, counts)
    there = np.arange(common.shape[1])[None, :] < counts[:, None]
    area = 0.5 * np.where(there, common[..., 0] * after[..., 1]
                          - common[..., 1] * after[..., 0], 0.0).sum(axis=1)
    edge = np.where(there, np.hypot(*np.moveaxis(after - common, 2, 0)),
                    0.0).sum(axis=1)
    places = (one.origin[rows, None]
              + common[..., :1] * one.across[rows, None]
              + common[..., 1:] * one.up[rows, None])
    off = there & (np.abs(other.above(others, places)) > tolerance)
    return lying[(counts > 0) & ~off.any(axis=1)
                 & (area > np.maximum(4.0 * tolerance * edge,
                                      16.0 * tolerance ** 2))]


def _pairs(coordinates, triangles, tolerance, within=None):
    """``[((tag, triangle), (tag, triangle))]`` that lie on each other.

    Those that face the same way count only for surfaces *within* says yes of.
    """
    tags = sorted(tag for tag, faces in triangles.items() if faces)
    if len(tags) < 2:
        return []
    corners = {tag: _corners(coordinates, triangles[tag]) for tag in tags}
    boxes = {tag: _boxes(corners[tag]) for tag in tags}
    whole = np.stack([_around(boxes[tag]) for tag in tags])
    drawn = {}
    found = []
    for position, first in enumerate(tags):
        meeting = np.flatnonzero(_in_box(whole[position + 1:],
                                         whole[position], tolerance))
        for second in (tags[position + 1 + int(index)] for index in meeting):
            sides = []
            for tag, other in ((first, second), (second, first)):
                near = _in_box(boxes[tag], _around(boxes[other]), tolerance)
                sides.append(np.flatnonzero(near))
            if not all(map(len, sides)):
                continue
            for tag in (first, second):
                if tag not in drawn:
                    drawn[tag] = [frozenset(face) for face in triangles[tag]]
            alike = ({drawn[first][row] for row in sides[0]}
                     & {drawn[second][row] for row in sides[1]})
            if alike:
                sides = [np.array([row for row in rows
                                   if drawn[tag][row] not in alike], dtype=int)
                         for tag, rows in zip((first, second), sides)]
            if not all(map(len, sides)):
                continue
            one, other = (_Planes(corners[tag][rows])
                          for tag, rows in zip((first, second), sides))
            pairs = []
            for rows, others in _near(boxes[first][sides[0]],
                                      boxes[second][sides[1]], tolerance):
                lying = _lie_on_each_other(one, rows, other, others,
                                           tolerance)
                rows, others = rows[lying], others[lying]
                same = _dots(one.normal[rows], other.normal[others]) > 0.0
                if same.any() and not (within and within(first, second)):
                    rows, others = rows[~same], others[~same]
                pairs.extend(zip(sides[0][rows].tolist(),
                                 sides[1][others].tolist()))
            found.extend(((first, triangles[first][row]),
                          (second, triangles[second][other_row]))
                         for row, other_row in sorted(pairs))
    return found


def corners_that_agree(coordinates, triangles, tolerance, pairs=None) -> dict:
    """``{node: node}`` for the corners of common walls within *tolerance*."""
    if pairs is None:
        pairs = _pairs(coordinates, triangles, tolerance)
    into: dict = {}

    def last(node):
        while node in into:
            node = into[node]
        return node

    for (_tag, one), (_other, two) in pairs:
        for first in one:
            for second in two:
                kept, moved = sorted((last(first), last(second)))
                if kept != moved and math.dist(
                        coordinates[kept], coordinates[moved]) <= tolerance:
                    into[moved] = kept
    return {node: last(node) for node in into}


# --------------------------------------------------------------------------- #
# Cutting triangles up
# --------------------------------------------------------------------------- #

class _Places:
    """Corners in the plane of a triangle, and which lie on one line.

    Rounding puts a corner that was made on an edge a hair beside it. Three
    corners of one edge are on a line because of that edge, not because of
    their numbers.
    """

    def __init__(self, at, lines):
        self.at = at
        self.lines = {node: lines.get(node, frozenset()) for node in at}

    def turn(self, a, b, c):
        if self.lines[a] & self.lines[b] & self.lines[c]:
            return 0.0
        return _turn(self.at[a], self.at[b], self.at[c])

    def shape(self, a, b, c):
        if self.lines[a] & self.lines[b] & self.lines[c]:
            return 0.0
        return _shape(self.at[a], self.at[b], self.at[c])


def _fan(polygon, places):
    """Triangles of a convex polygon, whose corners may lie on one line."""
    ring = list(polygon)
    made = []
    while len(ring) > 3:
        best, chosen = 0.0, None
        for index, node in enumerate(ring):
            before, after = ring[index - 1], ring[(index + 1) % len(ring)]
            shape = places.shape(before, node, after)
            if shape <= best:
                continue
            # What is left must still have an area: not all on one line.
            left = [other for other in ring if other != node]
            if any(places.turn(before, other, after) < 0.0
                   for other in left if other not in (before, after)):
                best, chosen = shape, index
        if chosen is None:
            return None
        made.append((ring[chosen - 1], ring[chosen],
                     ring[(chosen + 1) % len(ring)]))
        del ring[chosen]
    if places.turn(*ring) <= 0.0:
        return None
    made.append(tuple(ring))
    return made


class _Sheet:
    """Triangles in a plane, cut up along the edges they are given."""

    def __init__(self, places, triangles, tolerance):
        self.places = places
        self.tolerance = tolerance
        self.edges: dict = {}
        self.triangles = set()
        for triangle in triangles:
            self.add(triangle)

    def add(self, triangle):
        self.triangles.add(triangle)
        for index in range(3):
            self.edges[triangle[index], triangle[(index + 1) % 3]] = (
                triangle)

    def drop(self, triangle):
        self.triangles.discard(triangle)
        for index in range(3):
            del self.edges[triangle[index], triangle[(index + 1) % 3]]

    @staticmethod
    def third(triangle, first, second):
        return next(node for node in triangle
                    if node != first and node != second)

    def place(self, node):
        """Make *node* a corner, in the triangle or on the edge it lies."""
        best, where = -math.inf, None
        at = self.places.at
        for triangle in self.triangles:
            sides = []
            for index in range(3):
                first, second = triangle[index], triangle[(index + 1) % 3]
                sides.append((self.places.turn(first, second, node)
                              / math.dist(at[first], at[second]),
                              first, second))
            if min(sides)[0] > best:
                best, where = min(sides)[0], (triangle, min(sides))
        triangle, (height, first, second) = where
        if height > self.tolerance or (second, first) not in self.edges:
            parts = [(triangle, None)]
        else:
            parts = [(self.edges[first, second], (first, second)),
                     (self.edges[second, first], (second, first))]
        for triangle, _edge in parts:
            self.drop(triangle)
        for triangle, edge in parts:
            for index in range(3):
                side = triangle[index], triangle[(index + 1) % 3]
                if side != edge:
                    self.add((*side, node))

    def beside(self, first, second):
        """The corners across from an edge, when it can be flipped."""
        one, other = (self.edges.get((first, second)),
                      self.edges.get((second, first)))
        if one is None or other is None:
            return None
        left = self.third(one, first, second)
        right = self.third(other, first, second)
        if (self.places.turn(left, right, second) <= 0.0
                or self.places.turn(right, left, first) <= 0.0):
            return None
        return left, right

    def flip(self, first, second):
        """The other diagonal of the two triangles beside an edge."""
        left, right = self.beside(first, second)
        self.drop(self.edges[first, second])
        self.drop(self.edges[second, first])
        self.add((left, right, second))
        self.add((right, left, first))
        return left, right

    def lay(self, first, second) -> bool:
        """Make the line between two corners an edge, by flips."""
        turn = self.places.turn

        def crosses(one, other):
            return (not {one, other} & {first, second}
                    and turn(first, second, one)
                    * turn(first, second, other) < 0.0
                    and turn(one, other, first)
                    * turn(one, other, second) < 0.0)

        if (first, second) in self.edges or (second, first) in self.edges:
            return True
        waiting = [edge for edge in self.edges if edge[0] < edge[1]
                   and edge[::-1] in self.edges and crosses(*edge)]
        for _round in range(20 * len(waiting) * len(waiting) + 20):
            if not waiting:
                break
            edge = waiting.pop(0)
            if self.beside(*edge) is None:
                waiting.append(edge)
                continue
            made = self.flip(*edge)
            if crosses(*made):
                waiting.append(made)
        return (first, second) in self.edges or (second, first) in self.edges

    def better(self, fixed):
        """Flip away thin triangles, leaving the edges in *fixed*."""
        shape = self.places.shape
        waiting = [edge for edge in self.edges if edge[0] < edge[1]]
        for _round in range(20 * len(waiting) + 20):
            if not waiting:
                return
            first, second = waiting.pop()
            if (first, second) in fixed or (second, first) in fixed:
                continue
            across = self.beside(first, second)
            if across is None:
                continue
            left, right = across
            now = min(shape(first, second, left), shape(second, first, right))
            then = min(shape(left, right, second), shape(right, left, first))
            if then <= now * 1.0001 + 1e-15:
                continue
            self.flip(first, second)
            waiting.extend(((left, first), (first, right), (right, second),
                            (second, left)))


def _within(point, plane):
    """Whether *point*, in the plane, is inside the triangle."""
    return all(_turn(plane.corners[index], plane.corners[(index + 1) % 3],
                     point) > 0.0 for index in range(3))


# --------------------------------------------------------------------------- #
# The whole
# --------------------------------------------------------------------------- #

class _Walls:
    def __init__(self, coordinates, triangles, tolerance, next_node, pairs):
        self.coordinates = dict(coordinates)
        self.triangles = triangles
        self.tolerance = tolerance
        self.last = int(next_node)
        self.pairs = pairs
        self.planes = {face: _Plane([self.coordinates[node] for node in face])
                       for pair in pairs for _tag, face in pair}
        self.on_edge: dict = {}
        self.crossings: dict = {}
        self.created: dict = {}
        self.lines: dict = {}

    def share(self, edge, point):
        """How far along *edge* a point is, and how far beside it."""
        start, end = (self.coordinates[node] for node in edge)
        along = _sub(end, start)
        offset = _sub(point, start)
        share = _dot(offset, along) / _dot(along, along)
        beside = tuple(offset[axis] - share * along[axis]
                       for axis in range(3))
        return share, math.sqrt(_dot(beside, beside))

    def rests(self, node, edge) -> bool:
        if node in edge:
            return True
        share, beside = self.share(edge, self.coordinates[node])
        if not 0.0 < share < 1.0 or beside > self.tolerance:
            return False
        self.on_edge.setdefault(edge, {})[node] = share
        return True

    def meet(self, tag, one, two):
        """The corners the edges of two triangles give each other."""
        plane = self.planes[one]
        edges = [[_key(face[index], face[(index + 1) % 3])
                  for index in range(3)] for face in (one, two)]
        for first in edges[0]:
            for second in edges[1]:
                resting = [self.rests(node, second) for node in first]
                resting += [self.rests(node, first) for node in second]
                if any(resting) or (first, second) in self.crossings:
                    continue
                a, b, c, d = (plane.at(self.coordinates[node])
                              for node in (*first, *second))
                beside = _turn(c, d, a), _turn(c, d, b)
                if (beside[0] * beside[1] >= 0.0
                        or _turn(a, b, c) * _turn(a, b, d) >= 0.0):
                    continue
                share = beside[0] / (beside[0] - beside[1])
                start, end = (self.coordinates[node] for node in first)
                self.last += 1
                node = self.last
                self.coordinates[node] = tuple(
                    start[axis] + share * (end[axis] - start[axis])
                    for axis in range(3))
                self.created[node] = tag
                self.crossings[first, second] = node
                self.crossings[second, first] = node
                self.on_edge.setdefault(first, {})[node] = share
                self.on_edge.setdefault(second, {})[node] = self.share(
                    second, self.coordinates[node])[0]

    def places(self, plane, nodes):
        return _Places({node: plane.at(self.coordinates[node])
                        for node in nodes}, self.lines)

    def rim(self, face):
        """The corners along the rim of a triangle, in its own order."""
        ring = []
        for index in range(3):
            first, second = face[index], face[(index + 1) % 3]
            held = self.on_edge.get(_key(first, second), {})
            ring.append(first)
            ring.extend(sorted(held, key=held.get, reverse=first > second))
        return ring

    def common(self, one, two, rims):
        """The common area of two triangles, as a polygon in the first."""
        plane, other = self.planes[one], self.planes[two]
        inside = [node for node in rims[one] if node in rims[two] or _within(
            other.at(self.coordinates[node]), other)]
        inside += [node for node in rims[two]
                   if node not in rims[one] and _within(
                       plane.at(self.coordinates[node]), plane)]
        inside = list(dict.fromkeys(inside))
        if len(inside) < 3:
            return []
        places = [plane.at(self.coordinates[node]) for node in inside]
        middle = [sum(values) / len(places) for values in zip(*places)]
        order = sorted(range(len(inside)), key=lambda index: math.atan2(
            places[index][1] - middle[1], places[index][0] - middle[0]))
        return [inside[index] for index in order]

    def rest(self, face, rim, covered):
        """The triangles of the part of *face* that no polygon covers."""
        left = {(rim[index - 1], rim[index]) for index in range(len(rim))}
        for ring in covered:
            for index in range(len(ring)):
                edge = ring[index - 1], ring[index]
                if edge in left:
                    left.discard(edge)
                else:
                    left.add(edge[::-1])
        if not left:
            return []
        plane = self.planes[face]
        nodes = {node for edge in left for node in edge} | set(face)
        places = self.places(plane, nodes)
        outer = [node for node in rim if node in nodes]
        begun = _fan(outer, places)
        if begun is None:
            return None
        sheet = _Sheet(places, begun, self.tolerance)
        for node in sorted(nodes - set(outer)):
            sheet.place(node)
        for edge in sorted(left):
            if not sheet.lay(*edge):
                return None
        sheet.better(left)
        # What is left lies to the left of its rim; go in from there.
        found = {sheet.edges[edge] for edge in left if edge in sheet.edges}
        if any(edge not in sheet.edges for edge in left):
            return None
        queue = list(found)
        while queue:
            triangle = queue.pop()
            for index in range(3):
                edge = triangle[index], triangle[(index + 1) % 3]
                if edge in left:
                    continue
                other = sheet.edges.get(edge[::-1])
                if other is None:
                    return None
                if other not in found:
                    found.add(other)
                    queue.append(other)
        return sorted(found)

    def run(self):
        """``{tag: [triangles]}`` of the surfaces that changed, or None."""
        for (tag, one), (_other, two) in self.pairs:
            self.meet(tag, one, two)
        for edge, held in self.on_edge.items():
            for node in (*edge, *held):
                self.lines.setdefault(node, set()).add(edge)
        partners: dict = {}
        for one, two in self.pairs:
            partners.setdefault(one, []).append(two)
            partners.setdefault(two, []).append(one)
        rims = {face: self.rim(face) for _tag, face in partners}
        cut: dict = {item: [] for item in partners}
        rings: dict = {item: [] for item in partners}
        for one, two in self.pairs:
            ring = self.common(one[1], two[1], rims)
            plane = self.planes[one[1]]
            made = (_fan(ring, self.places(plane, ring)) if len(ring) > 2
                    else None)
            if made is None:
                return None
            cut[one].extend(made)
            rings[one].append(ring)
            if _dot(plane.normal, self.planes[two[1]].normal) > 0.0:
                cut[two].extend(made)
                rings[two].append(ring)
            else:
                cut[two].extend((c, b, a) for a, b, c in made)
                rings[two].append(ring[::-1])
        for item, ring in rings.items():
            rest = self.rest(item[1], rims[item[1]], ring)
            if rest is None:
                return None
            cut[item].extend(rest)
        changed = {}
        for tag, faces in self.triangles.items():
            kept, new = [], False
            for face in faces:
                made = cut.get((tag, face))
                if made is None and any(
                        _key(face[index], face[(index + 1) % 3])
                        in self.on_edge for index in range(3)):
                    plane = _Plane([self.coordinates[node] for node in face])
                    ring = self.rim(face)
                    made = None if plane.flat else _fan(
                        ring, self.places(plane, ring))
                    if made is None:
                        return None
                if made is None:
                    kept.append(face)
                else:
                    kept.extend(made)
                    new = True
            if new:
                changed[tag] = kept
        return changed if self.kept(changed) else None

    def kept(self, changed) -> bool:
        """Whether every surface has the area and the rim it had."""
        def measured(faces):
            corners = _corners(self.coordinates, faces)
            area = 0.5 * float(np.sqrt((np.cross(
                corners[:, 1] - corners[:, 0],
                corners[:, 2] - corners[:, 0]) ** 2).sum(axis=1)).sum())
            nodes = np.array(faces, dtype=np.int64)
            edges = np.concatenate([nodes[:, [0, 1]], nodes[:, [1, 2]],
                                    nodes[:, [2, 0]]])
            step = np.where(edges[:, 0] < edges[:, 1], 1, -1)
            edges.sort(axis=1)
            _group, starts, _sizes, order = _alike(edges)
            count = np.add.reduceat(step[order], starts)
            open_ = np.flatnonzero(count)
            return area, {tuple(edge): held for edge, held in zip(
                edges[order[starts[open_]]].tolist(), count[open_].tolist())}

        for tag, faces in changed.items():
            area, rim = measured(self.triangles[tag])
            now, rim_now = measured(faces)
            whole: dict = {}
            length = 0.0
            for edge, count in rim.items():
                held = self.on_edge.get(edge, {})
                ring = [edge[0], *sorted(held, key=held.get), edge[1]]
                length += math.dist(*(self.coordinates[node]
                                      for node in edge))
                for first, second in zip(ring, ring[1:]):
                    step = count if first < second else -count
                    whole[_key(first, second)] = whole.get(
                        _key(first, second), 0) + step
            whole = {edge: count for edge, count in whole.items() if count}
            if whole != rim_now or abs(now - area) > (
                    1e-6 * area + 4.0 * self.tolerance * length):
                return False
        return True


def join_common_walls(coordinates, triangles, tolerance, next_node,
                      within=None):
    """Give the walls the surfaces of *triangles* have in common one drawing.

    *coordinates* is ``{node: (x, y, z)}`` and *triangles* ``{tag: [(a, b,
    c)]}``; new nodes are numbered from ``next_node + 1``. Returns ``None``
    when nothing lies on anything else, or a dict. *within* says of two tags
    whether a body of the one lies in a body of the other
    (:class:`shell_topology.BodiesWithin`); without it only bodies side by
    side are joined.

    ``triangles``
        ``{tag: [(a, b, c)]}`` of the surfaces that changed; ``None`` when a
        common wall was found and could not be cut up;
    ``created``
        ``{node: (point, tag)}`` of the new corners;
    ``moved``
        ``{node: node}`` of the corners another one was near enough to stand
        for;
    ``surfaces``
        the pairs of tags that have a wall in common.
    """
    triangles = {tag: [tuple(face) for face in faces]
                 for tag, faces in triangles.items()}
    pairs = _pairs(coordinates, triangles, tolerance, within)
    if len(triangles) < 3 or not any(_same_way(coordinates, one[1], two[1])
                                     for one, two in pairs):
        return _joined(coordinates, triangles, tolerance, next_node, pairs,
                       within)
    # DP-8410. A body in a body in a hall, all on its floor: three surfaces
    # draw one area. Each is joined to one other at a time, until all agree.
    coordinates = dict(coordinates)
    found = {'triangles': {}, 'created': {}, 'moved': {}, 'surfaces': set()}
    for _round in range(ROUNDS):
        taken, chosen = set(), set()
        for one, two in pairs:
            names = one[0], two[0]
            if names not in chosen and not taken & set(names):
                chosen.add(names)
                taken.update(names)
        joined = _joined(coordinates, triangles, tolerance, next_node,
                         pairs, within, chosen)
        if joined is None:
            break
        if joined['triangles'] is None:
            return {**found, 'triangles': None}
        for node, (point, _tag) in joined['created'].items():
            coordinates[node] = point
            next_node = max(next_node, node)
        found['created'].update(joined['created'])
        near = joined['moved']
        found['moved'] = {node: near.get(kept, kept) for node, kept
                          in found['moved'].items()} | near
        found['surfaces'].update(joined['surfaces'])
        found['triangles'].update(joined['triangles'])
        triangles.update(joined['triangles'])
        pairs = _pairs(coordinates, triangles, tolerance, within)
        if not pairs:
            break
    else:
        found['triangles'] = None
    return {**found, 'surfaces': sorted(found['surfaces'])}


#: How often the surfaces of :func:`join_common_walls` are gone through when
#: more than two of them draw the same area.
ROUNDS = 24


def _same_way(coordinates, one, two) -> bool:
    first, second = (_Plane([coordinates[node] for node in face])
                     for face in (one, two))
    return _dot(first.normal, second.normal) > 0.0


def _joined(coordinates, triangles, tolerance, next_node, pairs, within=None,
            only=None):
    """:func:`join_common_walls` once, for the pairs of surfaces *only*."""
    triangles = dict(triangles)
    moved: dict = {}
    altered = set()

    def wanted(pairs):
        return [pair for pair in pairs
                if only is None or (pair[0][0], pair[1][0]) in only]

    pairs = wanted(pairs)
    for _round in range(4):
        near = corners_that_agree(coordinates, triangles, tolerance, pairs)
        if not near:
            break
        moved = {node: near.get(kept, kept) for node, kept in moved.items()}
        moved.update(near)
        for tag, faces in triangles.items():
            if any(node in near for face in faces for node in face):
                altered.add(tag)
                faces = [tuple(near.get(node, node) for node in face)
                         for face in faces]
                triangles[tag] = [face for face in faces
                                  if len(set(face)) == 3]
        pairs = wanted(_pairs(coordinates, triangles, tolerance, within))
    work = _Walls(coordinates, triangles, tolerance, next_node, pairs)
    if not work.pairs and not moved:
        return None
    changed = work.run()
    if changed is not None:
        changed = {**{tag: triangles[tag] for tag in altered}, **changed}
    return {'triangles': changed,
            'created': {node: (work.coordinates[node], tag)
                        for node, tag in work.created.items()},
            'moved': moved,
            'surfaces': sorted({(one[0], two[0]) for one, two
                                in work.pairs})}


def model_tolerance(points) -> float:
    """:data:`TOLERANCE` of the size of what *points* span."""
    low, high = _box(points)
    return TOLERANCE * math.dist(low, high)


class CommonWallError(RuntimeError):
    """A wall two bodies have in common could not be cut up for both."""


def _model(gmsh):
    """``(node table, triangles by surface)`` of the discrete model."""
    triangles = {}
    for _dim, tag in gmsh.model.getEntities(2):
        _elements, nodes = gmsh.model.mesh.getElementsByType(2, tag)
        flat = [int(value) for value in nodes]
        triangles[int(tag)] = [tuple(flat[start:start + 3])
                               for start in range(0, len(flat) - 2, 3)]
    if len(triangles) < 2:
        return {}, triangles
    tags, flat, _parametric = gmsh.model.mesh.getNodes()
    flat = [float(value) for value in flat]
    return {int(tag): tuple(flat[3 * index:3 * index + 3])
            for index, tag in enumerate(tags)}, triangles


def have_a_common_wall(coordinates, triangles, within) -> bool:
    """Whether a wall of one surface lies on a wall of another (DP-8447)."""
    return bool(_pairs(coordinates, triangles,
                       model_tolerance(coordinates.values()), within))


def model_apart(gmsh, shared=(), paired=(), within=None) -> list:
    """:func:`walls_apart` on the model, without the *shared* surfaces."""
    coordinates, triangles = _model(gmsh)
    if not coordinates:
        return []
    shared = {int(tag) for tag in shared}
    return walls_apart(
        coordinates, {tag: faces for tag, faces in triangles.items()
                      if tag not in shared},
        model_tolerance(coordinates.values()), paired, within)


def join_model(gmsh, within=None) -> int:
    """:func:`join_common_walls` on the discrete surfaces of the model.

    Rewrites the triangles of the surfaces that changed and adds the corners
    that were made. Returns the number of pairs of surfaces that have a wall
    in common; 0, and the model untouched, when none has or they already
    draw it alike.
    """
    coordinates, triangles = _model(gmsh)
    if not coordinates:
        return 0
    joined = join_common_walls(
        coordinates, triangles, model_tolerance(coordinates.values()),
        int(gmsh.model.mesh.getMaxNodeTag()), within)
    if joined is None:
        return 0
    if joined['triangles'] is None:
        raise CommonWallError(
            'the wall two bodies have in common could not be given the same '
            'triangles on both')
    for node, (point, tag) in sorted(joined['created'].items()):
        gmsh.model.mesh.addNodes(2, int(tag), [int(node)], list(point))
    for tag, faces in sorted(joined['triangles'].items()):
        gmsh.model.mesh.removeElements(2, int(tag))
        gmsh.model.mesh.addElementsByType(
            int(tag), 2, [], [node for face in faces for node in face])
    if joined['moved']:
        # No triangle uses them now. On their stand-ins they are duplicates,
        # which Gmsh takes away.
        for node, kept in joined['moved'].items():
            gmsh.model.mesh.setNode(int(node), list(coordinates[kept]), [])
        gmsh.model.mesh.removeDuplicateNodes()
    gmsh.model.mesh.reclassifyNodes()
    return len(joined['surfaces'])



# --------------------------------------------------------------------------- #
# Walls that touch and cannot be given one drawing
# --------------------------------------------------------------------------- #

#: The steepest turn between two facets of one curved wall, in degrees: past
#: it they are two sides of a corner. The angle the patches are cut at.
CORNER = 40.0

#: How far apart the walls may be, in sags of their facets. Two drawings of
#: one curved wall differ by one sag at most, their corners lying on it.
SAGS = 1.1

#: The share of the smaller body's surface that has to lie on the other: a
#: body that only touches another along a line has none.
APART_SHARE = 0.01


def _bodies(nodes):
    """The body of each face of *nodes*, faces joined by edges that two of
    them use; and the rows of the two, and of more, faces of each edge."""
    edges = np.sort(np.concatenate(
        [nodes[:, [0, 1]], nodes[:, [1, 2]], nodes[:, [2, 0]]]), axis=1)
    _group, starts, sizes, order = _alike(edges)
    faces = order % len(nodes)
    twice = starts[sizes == 2]
    one, two = faces[twice], faces[twice + 1]
    body = np.arange(len(nodes))
    while True:
        first, second = body[one], body[two]
        apart = first != second
        if not apart.any():
            break
        np.minimum.at(body, np.maximum(first, second)[apart],
                      np.minimum(first, second)[apart])
        while True:
            root = body[body]
            if (root == body).all():
                break
            body = root
    more = [np.unique(faces[start:start + size]) for start, size in zip(
        starts[sizes > 2].tolist(), sizes[sizes > 2].tolist())]
    beside = [(one, two)]
    for held in more:
        rows = np.array(list(itertools.combinations(held, 2)),
                        dtype=np.int64).reshape(-1, 2)
        beside.append((rows[:, 0], rows[:, 1]))
    one, two = (np.concatenate(side) for side in zip(*beside))
    same = (one != two) & (body[one] == body[two])
    return body, one[same], two[same]


def _dots(left, right):
    return (left * right).sum(axis=-1)


def _away(points, corners):
    """The distance from each of *points* to its own triangle."""
    a, b, c = corners[:, 0], corners[:, 1], corners[:, 2]
    normal = np.cross(b - a, c - a)
    size = np.sqrt(_dots(normal, normal))
    inside = np.ones(len(points), dtype=bool)
    nearest = np.full(len(points), np.inf)
    for start, end in ((a, b), (b, c), (c, a)):
        along, offset = end - start, points - start
        inside &= _dots(np.cross(along, offset), normal) >= 0.0
        share = np.clip(_dots(offset, along) / _dots(along, along), 0.0, 1.0)
        beside = offset - share[:, None] * along
        nearest = np.minimum(nearest, np.sqrt(_dots(beside, beside)))
    return np.where(inside, np.abs(_dots(points - a, normal)) / size, nearest)


def _meet(corners, normals, rows, others, tolerance):
    """Which pairs of facets are not one behind the other."""
    reached = np.ones(len(rows), dtype=bool)
    for here, there in ((rows, others), (others, rows)):
        above = ((corners[here] - corners[there][:, :1])
                 * normals[there][:, None]).sum(axis=2)
        reached &= above.max(axis=1) >= -tolerance
    return reached


def apart_words(first: str, second: str) -> str:
    """Why two walls that :func:`walls_apart` found cannot be meshed."""
    return (
        f'{first} and {second} lie on each other, but each has facets of its '
        'own there, so the two bodies would be meshed apart and nothing '
        'would pass between them. Import the bodies as a STEP of solids, or '
        'export both with the same facets on that wall.')


def walls_apart(coordinates, triangles, tolerance, paired=(), within=None):
    """The pairs of surfaces that lie on each other and stay two walls.

    Two drawings of one curved wall with different facets lie beside each
    other by up to the sag of a facet, cross, and leave slivers of gap and
    of overlap; no common set of triangles stands for both. MEASURED on a
    core of 24 sides in a bore of 36: accepted, and meshed as two regions
    that nothing passes between.

    *triangles* are those of :func:`join_common_walls`, or as drawn. *paired*
    holds ``(tags, tags)`` of walls that are to stay apart; no wall is made
    one then, so those drawn alike are reported too. *within* is that of
    :func:`join_common_walls`. Returns ``[(tag,
    tag)]``, the largest contact first.
    """
    items = [(tag, face) for tag, faces in triangles.items()
             for face in faces]
    if not items:
        return []
    names, tag_of = np.unique(np.array([tag for tag, _face in items]),
                              return_inverse=True)
    tag_of = tag_of.reshape(-1)
    nodes = np.array([face for _tag, face in items], dtype=np.int64)
    corners = _corners(coordinates, (face for _tag, face in items))
    normals = np.cross(corners[:, 1] - corners[:, 0],
                       corners[:, 2] - corners[:, 0])
    sizes = np.sqrt(_dots(normals, normals))
    solid = sizes > 0.0
    normals = normals / np.where(solid, sizes, 1.0)[:, None]
    areas = 0.5 * sizes
    bodies, one, two = _bodies(nodes)
    whole = np.bincount(bodies, areas, len(items))
    if len(np.unique(bodies)) < 2:
        return []
    # The sag of a facet, from its turn to the one beside it.
    common = (nodes[one][:, :, None] == nodes[two][:, None, :]).any(axis=2)
    along = (corners[one, np.argmax(common, axis=1)]
             - corners[one, 2 - np.argmax(common[:, ::-1], axis=1)])
    lengths = np.sqrt(_dots(along, along))
    turn = _dots(normals[one], normals[two])
    curved = (solid[one] & solid[two] & (lengths > 0.0)
              & (turn > math.cos(math.radians(CORNER))))
    bend = np.tan(np.arccos(np.minimum(1.0, turn[curved])) / 4.0) / lengths[
        curved]
    sag = np.zeros(len(items))
    for side in (one[curved], two[curved]):
        np.maximum.at(sag, side, areas[side] * bend)
    asked = solid.copy()
    group, _starts, count, _order = _alike(np.sort(nodes, axis=1))
    alike = count[group] > 1
    if not paired:
        asked &= ~alike
    reach = SAGS * sag + tolerance
    boxes = _boxes(corners)
    boxes[:, 0] -= reach[:, None]
    boxes[:, 1] += reach[:, None]
    asked = np.flatnonzero(asked)
    asked = asked[np.argsort(bodies[asked], kind='stable')]
    order, starts = np.unique(bodies[asked], return_index=True)
    sides = np.split(asked, starts[1:])
    around = (np.stack([_around(boxes[side]) for side in sides])
              if len(order) else np.zeros((0, 2, 3)))
    middles = corners.mean(axis=1)
    found: dict = {}
    for index in range(len(order)):
        meeting = np.flatnonzero(_in_box(around[index + 1:], around[index],
                                         0.0))
        for other_index in (index + 1 + meeting).tolist():
            left, right = sides[index], sides[other_index]
            heres, theres = [], []
            for rows, others in _near(boxes[left], boxes[right], 0.0):
                rows, others = left[rows], right[others]
                turn = _dots(normals[rows], normals[others])
                # DP-8410. Facing the same way, one lies in the other: on its
                # wall where neither is wholly behind the other's facet, and
                # not where a gap is left between the two.
                facing = turn <= -0.7
                if within is not None:
                    facing |= ((turn >= 0.7) & ~alike[rows] & ~alike[others]
                               & _meet(corners, normals, rows, others,
                                       tolerance))
                rows, others = rows[facing], others[facing]
                reach = SAGS * np.maximum(sag[rows], sag[others]) + tolerance
                for here, there in ((rows, others), (others, rows)):
                    close = _away(middles[here], corners[there]) <= reach
                    heres.append(here[close])
                    theres.append(there[close])
            if not heres:
                continue
            here, which = np.unique(np.concatenate(heres), return_index=True)
            there = np.concatenate(theres)[which]
            ends = np.sort(np.stack([tag_of[here], tag_of[there]], axis=1),
                           axis=1)
            for ends_of in np.unique(ends, axis=0).tolist():
                tags = tuple(int(names[end]) for end in ends_of)
                if any((tags[0] in one_side and tags[1] in two_side)
                       or (tags[1] in one_side and tags[0] in two_side)
                       for one_side, two_side in paired):
                    continue
                rows = (ends == ends_of).all(axis=1)
                if _dots(normals[here[rows]], normals[there[rows]]).max(
                        ) > 0.0 and not within(*tags):
                    rows &= _dots(normals[here], normals[there]) < 0.0
                    if not rows.any():
                        continue
                chosen = here[rows]
                body = bodies[chosen] == order[index]
                area = float(max(areas[chosen[body]].sum(),
                                 areas[chosen[~body]].sum()))
                if area >= APART_SHARE * min(whole[order[index]],
                                             whole[order[other_index]]):
                    found[tags] = max(found.get(tags, 0.0), area)
    return sorted(found, key=lambda tags: (-found[tags], tags))


__all__ = ('CommonWallError', 'TOLERANCE', 'apart_words',
           'join_common_walls', 'join_model', 'model_apart',
           'model_tolerance', 'walls_apart')
