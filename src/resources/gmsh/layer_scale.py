"""A scalar field that scales a boundary-layer stack node by node.

Plan 50 IP28 (DP-6436, DP-6438). ``geo.extrudeBoundaryLayer`` takes a view:
a scalar view there multiplies every node's extrusion by the view's value at
that node. MEASURED on Gmsh 4.15.2 (``scripts/probe_gmsh_layers_local_thickness.py``,
``pipe.step``, three layers): a view that is 1 on one half and 0.3 on the
other grew 10.0 on one half and 3.0 on the other, with no bad cell. A view
that holds no cell over half the model scaled that half too (3.0 where 10.0
was asked), so the field built here always covers the whole bounding box.

The field is the smaller of two parts:

- a *patch* part, the scale of the nearest base node: how a call that
  carries patches with different total thicknesses (unlike stacks that touch,
  ``scripts/probe_gmsh_layers_unlike_stacks.py``) gives each its own. The
  nodes are those of the walls once meshed (DP-7725);
- a *cap* part from the places a previous attempt folded: at each spot the
  stack is cut to the thickness the wall carried there, and the cut blends
  back to the full stack over ``radius``.

It is written as an octree of hexahedra (``SH`` list data) refined only where
the field changes, so its size follows the spots and patch borders rather
than the model. Needs numpy, but not Gmsh.
"""
from __future__ import annotations

import math

#: Refinement stops once the field changes by less than this over a cell.
TOLERANCE = 0.02
#: An octree never gets deeper than this.
MAX_DEPTH = 20
#: Nor holds more leaves than this; past it the field is still whole, coarser.
MAX_LEAVES = 300000
#: How far the octree is moved off the middle of the model, in its own size.
#: Walls lie on the middle plane of a symmetric model, and a node on the face
#: two leaves share reads either of them.
OFF_CENTRE = (0.0031, -0.0043, 0.0037)


def smoothstep(value):
    value = min(1.0, max(0.0, value))
    return value * value * (3.0 - 2.0 * value)


class _Grid:
    """Points hashed into cubes of side *size*, for nearest and range asks."""

    def __init__(self, points, size):
        self.size = max(float(size), 1e-300)
        self.cells = {}
        for index, point in enumerate(points):
            self.cells.setdefault(self.key(point), []).append(index)
        self.points = points

    def key(self, point):
        return tuple(int(math.floor(point[axis] / self.size))
                     for axis in range(3))

    def near(self, point, reach):
        rings = int(math.ceil(reach / self.size))
        base = self.key(point)
        for i in range(-rings, rings + 1):
            for j in range(-rings, rings + 1):
                for k in range(-rings, rings + 1):
                    yield from self.cells.get(
                        (base[0] + i, base[1] + j, base[2] + k), ())

    def any_within(self, point, reach):
        """True when some point lies within *reach* of *point*."""
        rings = int(math.ceil(reach / self.size))
        base = self.key(point)
        if (2 * rings + 1) ** 3 > len(self.cells):
            keys = [key for key in self.cells
                    if all(abs(key[axis] - base[axis]) <= rings
                           for axis in range(3))]
        else:
            keys = [(base[0] + i, base[1] + j, base[2] + k)
                    for i in range(-rings, rings + 1)
                    for j in range(-rings, rings + 1)
                    for k in range(-rings, rings + 1)]
        for key in keys:
            for index in self.cells.get(key, ()):
                if _distance(point, self.points[index]) <= reach:
                    return True
        return False


def _distance(one, other):
    return math.sqrt(sum((one[axis] - other[axis]) ** 2 for axis in range(3)))


class ScaleField:
    """The scale at a point: min(patch part, cap part).

    *samples*: ``(x, y, z, scale)`` base nodes with the scale of the patch
    they belong to; with none, the patch part is 1.
    *spots*: ``(x, y, z, scale)`` places where the stack is cut to *scale*,
    the full cut over half of *radius*, blending back to 1 by *radius*.
    """

    def __init__(self, samples=(), spots=(), radius=0.0):
        self.samples = [tuple(float(v) for v in item[:4]) for item in samples]
        self.spots = [tuple(float(v) for v in item[:4]) for item in spots]
        self.radius = float(radius)
        scales = {round(item[3], 12) for item in self.samples}
        # One scale everywhere needs no lookup at all.
        self.uniform = (scales.pop() if len(scales) == 1 else
                        (1.0 if not scales else None))
        #: Nodes the octree could not give the scale of their own wall.
        self.missed = 0
        self._spots = (_Grid([item[:3] for item in self.spots],
                             max(self.radius, 1e-300))
                       if self.spots else None)

    def cap_near(self, centre, half_diagonal):
        return self._spots is not None and self._spots.any_within(
            centre, self.radius + half_diagonal)

    def patch_part(self, point):
        """The scale of the nearest base node."""
        if self.uniform is not None:
            return self.uniform
        return min(self.samples,
                   key=lambda item: _distance(point, item[:3]))[3]

    def cap_part(self, point):
        if self._spots is None or self.radius <= 0.0:
            return float('inf')
        best = float('inf')
        for index in self._spots.near(point, self.radius):
            x, y, z, scale = self.spots[index]
            distance = _distance(point, (x, y, z))
            if distance >= self.radius:
                continue
            # The full cut holds over the inner half of the radius, so a
            # trilinear cell of a quarter radius around the spot carries it
            # whole; it blends back to the full stack over the outer half.
            value = scale + (1.0 - scale) * smoothstep(
                2.0 * distance / self.radius - 1.0)
            best = min(best, value)
        return best

    def __call__(self, point):
        return min(self.patch_part(point), self.cap_part(point))

    @property
    def trivial(self):
        """True when the field is 1 everywhere: no view is needed."""
        return not self.spots and self.uniform is not None             and abs(self.uniform - 1.0) < 1e-12


def _corners(low, size):
    return [(low[0] + size * i, low[1] + size * j, low[2] + size * k)
            for k in (0, 1) for j in (0, 1) for i in (0, 1)]


# Gmsh's hexahedron node order: the bottom face counter-clockwise, then the top.
_HEX_ORDER = (0, 1, 3, 2, 4, 5, 7, 6)


def octree_leaves(field, box, finest):
    """The leaves of an octree over *box*, refined where *field* changes.

    Each leaf is ``(low_corner, size, corner_values)`` with the eight values
    in Gmsh's hexahedron order. The root is the cube around *box*, a little
    larger, so every node of the model lies inside a leaf.

    A cell is split until its base nodes have one scale, which it then takes
    at all eight corners, exactly, however large it is: every node reads the
    scale of its own wall. One that holds no node takes the scale of the node
    nearest to it, for a wall meshed again puts its nodes a little elsewhere.
    A cell within reach of a spot is split down to *finest*. The largest
    cells are split first, so that a field too large for :data:`MAX_LEAVES`
    is coarse everywhere alike; ``field.missed`` counts the nodes that then
    read another wall's scale.
    """
    import numpy as np
    from collections import deque

    span = max(box[3] - box[0], box[4] - box[1], box[5] - box[2], 1e-12)
    span *= 1.02
    root = tuple((box[axis] + box[axis + 3]) / 2.0
                 + (OFF_CENTRE[axis] - 0.5) * span for axis in range(3))
    finest = max(float(finest), span / (2 ** MAX_DEPTH))
    mixing = field.uniform is None
    samples = np.asarray(field.samples if mixing else [], float)
    places, scales = samples.reshape(-1, 4)[:, :3], samples.reshape(-1, 4)[:, 3]

    def nearest(members, point):
        away = ((places[members] - point) ** 2).sum(axis=1)
        return float(scales[members[int(away.argmin())]])
    every = np.arange(len(places))
    leaves, pending = [], deque([(root, span, 0, every, every)])
    field.missed = 0
    while pending:
        low, size, depth, inside, near = pending.popleft()
        centre = tuple(low[axis] + size / 2.0 for axis in range(3))
        held = scales[inside]
        mixed = len(held) > 1 and held.max() - held.min() > 1e-12
        capped = field.cap_near(centre, size * math.sqrt(3.0) / 2.0)
        if ((mixed or (capped and size > finest)) and depth < MAX_DEPTH
                and len(leaves) + len(pending) + 8 <= MAX_LEAVES):
            half = size / 2.0
            octant = ((places[inside] >= np.asarray(centre))
                      * np.array([1, 2, 4])).sum(axis=1)
            for number, corner in enumerate(_corners(low, half)):
                pending.append((corner, half, depth + 1,
                                inside[octant == number],
                                inside if len(inside) else near))
            continue
        if not mixing:
            value = field.uniform
        elif len(inside) and not mixed:
            value = float(held[0])
        else:
            value = nearest(inside if len(inside) else near, centre)
            field.missed += int((abs(held - value) > 1e-12).sum())
        base = [value] * 8
        if capped:
            base = [min(value, field.cap_part(point))
                    for point in _corners(low, size)]
        leaves.append((low, size, [base[index] for index in _HEX_ORDER]))
    return leaves


def list_data(leaves):
    """``SH`` list data for ``gmsh.view.addListData``: the count and values."""
    data = []
    for low, size, values in leaves:
        points = [_corners(low, size)[index] for index in _HEX_ORDER]
        data.extend(point[0] for point in points)
        data.extend(point[1] for point in points)
        data.extend(point[2] for point in points)
        data.extend(values)
    return len(leaves), data


def direction_data(places, steps, faces, most=40000):
    """Directions for ``extrudeBoundaryLayer`` as list data (DP-8910).

    With a view of vectors Gmsh moves a node along the vector it finds there,
    as long as it is, and leaves one that finds none where it stands. MEASURED
    (4.15.2): tetrahedra are looked in before hexahedra, in whatever order
    they were added. So every node has a tetrahedron of its own, much smaller
    than the faces round it, and the boxes behind them give a node that a
    later pass put a little elsewhere the direction of those near it.
    *faces* are rows of positions in *places*. Yields ``(kind, count, data)``.
    """
    import numpy as np
    from collections import deque

    places, steps = np.asarray(places, float), np.asarray(steps, float)
    small = np.full(len(places), np.inf)
    for rows in faces:
        for one in range(rows.shape[1]):
            for other in range(one):
                a, b = rows[:, one], rows[:, other]
                long = np.linalg.norm(places[a] - places[b], axis=1)
                np.minimum.at(small, a, long)
                np.minimum.at(small, b, long)
    span = float(max(np.ptp(places, axis=0).max(), 1e-12))
    small[~np.isfinite(small)] = span
    around = np.array([(-1, -1, -1), (3, -1, -1), (-1, 3, -1), (-1, -1, 3)])
    corners = places[:, None] + 1e-3 * small[:, None, None] * around
    yield 'VS', len(places), np.concatenate(
        [corners.transpose(0, 2, 1).reshape(len(places), 12),
         np.tile(steps, 4)], axis=1).ravel()

    size = 1.2 * span
    middle = (places.min(axis=0) + places.max(axis=0)) / 2.0
    every = np.arange(len(places))
    boxes, values = [], []
    pending = deque([(middle - size / 2.0 + np.array(OFF_CENTRE) * size,
                      size, 0, every, every)])
    while pending:
        low, size, depth, inside, near = pending.popleft()
        spread = np.ptp(steps[inside], axis=0).max() if len(inside) else 0.0
        if spread > 0.05 and depth < MAX_DEPTH \
                and len(boxes) + len(pending) + 8 <= most:
            half = size / 2.0
            octant = ((places[inside] >= low + half)
                      * np.array([1, 2, 4])).sum(axis=1)
            for number, corner in enumerate(_corners(low, half)):
                pending.append((np.array(corner), half, depth + 1,
                                inside[octant == number], inside))
            continue
        near = inside if len(inside) else near
        away = ((places[near] - (low + size / 2.0)) ** 2).sum(axis=1)
        points = np.array(_corners(low, size))[list(_HEX_ORDER)]
        boxes.append(points.T.ravel())
        values.append(np.tile(steps[near[int(away.argmin())]], 8))
    yield 'VH', len(boxes), np.concatenate(
        [np.array(boxes), np.array(values)], axis=1).ravel()


def merge_spots(old, new, radius):
    """Spots of two attempts as one list, the lower scale kept where close.

    A spot of the new attempt within half a radius of an old one replaces it
    when it cuts deeper and is dropped when it does not, so the list grows
    with the places that folded rather than with the attempts.
    """
    kept = [list(item) for item in old]
    for spot in new:
        spot = list(spot)
        for item in kept:
            if _distance(item[:3], spot[:3]) < radius / 2.0:
                if spot[3] < item[3]:
                    item[:] = spot
                break
        else:
            kept.append(spot)
    return kept


def thin_spots(spots, radius, limit=2000):
    """At most *limit* spots, one per half-radius cube, the deepest kept."""
    cells = {}
    size = max(radius / 2.0, 1e-300)
    for spot in spots:
        key = tuple(int(math.floor(spot[axis] / size)) for axis in range(3))
        if key not in cells or spot[3] < cells[key][3]:
            cells[key] = list(spot)
    kept = sorted(cells.values(), key=lambda item: item[3])
    return kept[:limit]
