"""Plan 58 (GL): the lines of the base grid on one plane through it.

The plane is square to X, Y or Z and can stand anywhere in the block. What is
drawn is read from the blockMesh block the case is written with, so a cell
size, a grading ratio, graded bands and a coarsened far field all show as the
mesher gets them. A box refined back by snappyHexMesh (the fine zone, or the
box round the bodies in a far field) is drawn with its steps. Refinement at
the surfaces comes later and is not shown. Free of Qt and VTK.

How far snappyHexMesh carries each step past the box is MEASURED on OpenFOAM
13 (2026-12-11, two and three levels with ``nCellsBetweenLevels`` 1, 3 and 5;
``tests/unit/test_plan58_grid_lines.py`` keeps the counts):

* the finest cells fill every parent cell whose centre lies in the box;
* a cell is split to level ``j`` when its centre is nearer to the centre of
  one of those parents than ``2 n`` cells of each finer level together, which
  rounds the corners, and always when a finer cell is on its other side.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

AXES = 'xyz'
_EPS = 1e-9


@dataclass(frozen=True)
class GridShape:
    """The base grid: where its planes stand, and the box refined back."""

    #: The planes of the block along X, Y and Z, low to high.
    planes: tuple
    level: int = 0
    near: tuple | None = None
    #: ``nCellsBetweenLevels``.
    buffer: int = 3

    @property
    def bounds(self) -> tuple:
        return tuple(value for axis in self.planes
                     for value in (float(axis[0]), float(axis[-1])))

    @property
    def smallest(self) -> float:
        least = min(float(np.diff(axis).min()) for axis in self.planes)
        return least / 2 ** (self.level if self.near else 0)


def positions(low: float, high: float, count: int, spec) -> np.ndarray:
    """Where blockMesh puts the planes of one direction (``lineDivide.C``)."""
    from foammesh.openfoam.background_mesh import segment_cells

    spec = spec.resolved()
    segments = spec.segments or ((1.0, 1.0, spec.ratio),)
    cells = segment_cells(count, segments)
    if not cells:
        return np.linspace(low, high, count + 1)
    total = sum(segment[0] for segment in segments)
    found, start = [low], 0.0
    for (length, _share, expansion), number in zip(segments, cells):
        if number < 1:
            start += length / total
            continue
        ratio = expansion ** (1 / (number - 1)) if number > 1 else 1.0
        sizes = ratio ** np.arange(number)
        steps = np.cumsum(sizes) / sizes.sum() * length / total
        found.extend(low + (high - low) * (start + steps))
        start += length / total
    found[-1] = high
    return np.array(found)


def shape_for(db, bounds) -> GridShape | None:
    """`shape_of` the case *db* round geometry of *bounds* (or ``None``)."""
    from foammesh.core.geometry import BBox
    from foammesh.openfoam.case_builder import CaseBuilder

    return shape_of(CaseBuilder(db, None if bounds is None else BBox(
        *(float(value) for value in bounds))))


def shape_of(builder) -> GridShape | None:
    """The grid *builder* (``CaseBuilder``) writes; ``None`` for blocks
    written by hand, which need not be square to the axes."""
    if builder._authored_background() is not None:
        return None
    topology = builder.background_topology()
    block = topology.blocks[0]
    scale = float(topology.scale or 1)
    corners = np.array([topology._point(index)
                        for index in block.vertices]) * scale
    low, high = corners.min(axis=0), corners.max(axis=0)
    specs = topology.direction_gradings(block)
    planes = tuple(
        positions(float(low[axis]), float(high[axis]), block.count(axis),
                  specs[axis]) for axis in range(3))
    plan = builder._farfield_coarsening()
    if plan is None or not plan.get('level') or not plan.get('near'):
        return GridShape(planes)
    return GridShape(planes, int(plan['level']), tuple(plan['near']),
                     builder._int('castellation/nCellsBetweenLevels', 3))


@dataclass(frozen=True)
class Splits:
    """The cells of one level that snappyHexMesh splits, as a rounded box."""

    origin: tuple
    #: The edge of the cells split, per axis, and how many stand in the block.
    size: tuple
    counts: tuple
    #: The centres of the innermost parents: the box distances start from.
    seed: tuple
    reach: float
    #: The box of the next finer splits. A cell that meets it across a face
    #: is split too, so that no two neighbours differ by more than one level.
    finer: tuple | None

    def index(self, axis: int, at: float) -> int:
        number = math.floor((at - self.origin[axis]) / self.size[axis] + _EPS)
        return min(max(number, 0), self.counts[axis] - 1)

    def _off(self, axis, index):
        centre = self.origin[axis] + (index + 0.5) * self.size[axis]
        return np.maximum(0.0, np.maximum(
            self.seed[2 * axis] - centre, centre - self.seed[2 * axis + 1]))

    def _cells(self, axis, edge: float) -> tuple:
        """First and last cell the finer box stands in (*edge* > 0) or at
        least touches (*edge* < 0)."""
        low, high = ((self.finer[2 * axis + end] - self.origin[axis])
                     / self.size[axis] for end in (0, 1))
        return math.floor(low + edge), math.ceil(high - edge) - 1

    def spans(self, axis: int, at: float, u: int, w: int) -> tuple:
        """The split cells of the slice through *at*, column by column of *u*:
        ``(columns, first cell on w, last cell on w)``."""
        here = self.index(axis, at)
        side = self.size[u]
        first = max(0, math.floor(
            (self.seed[2 * u] - self.reach - self.origin[u]) / side) - 2)
        last = min(self.counts[u] - 1, math.ceil(
            (self.seed[2 * u + 1] + self.reach - self.origin[u]) / side) + 2)
        columns = np.arange(first, last + 1)
        room = ((self.reach * (1 - _EPS)) ** 2 - self._off(axis, here) ** 2
                - self._off(u, columns) ** 2)
        wide = np.sqrt(np.maximum(room, 0.0))
        low = np.ceil((self.seed[2 * w] - wide - self.origin[w])
                      / self.size[w] - 0.5 - _EPS)
        high = np.floor((self.seed[2 * w + 1] + wide - self.origin[w])
                        / self.size[w] - 0.5 + _EPS)
        none = room <= 0
        low[none], high[none] = np.inf, -np.inf
        if self.finer is not None:
            held = [self._cells(which, 1e-6) for which in (axis, u, w)]
            met = [self._cells(which, -1e-6) for which in (axis, u, w)]

            def on(cells, which):
                return (cells >= which[0]) & (cells <= which[1])

            level, columned = on(here, held[0]), on(columns, held[1])
            for rows, ends in ((level & columned, met[2]),
                               (level & on(columns, met[1]), held[2]),
                               (on(here, met[0]) & columned, held[2])):
                low = np.where(rows, np.minimum(low, ends[0]), low)
                high = np.where(rows, np.maximum(high, ends[1]), high)
        low = np.maximum(low, 0)
        high = np.minimum(high, self.counts[w] - 1)
        kept = low <= high
        return (columns[kept], low[kept].astype(int), high[kept].astype(int))

    def box(self) -> tuple:
        """How far the splits of this level stand, per axis."""
        found = []
        for axis in range(3):
            u, w = (i for i in range(3) if i != axis)
            middle = (self.seed[2 * w] + self.seed[2 * w + 1]) / 2
            columns, _low, _high = self.spans(w, middle, axis, u)
            found.extend((
                self.origin[axis] + columns[0] * self.size[axis],
                self.origin[axis] + (columns[-1] + 1) * self.size[axis]))
        return tuple(found)


def splits(shape: GridShape) -> tuple:
    """The splits of *shape*, coarsest level first."""
    if not shape.level or not shape.near:
        return ()
    level, near = shape.level, shape.near
    low = tuple(float(axis[0]) for axis in shape.planes)
    counts = tuple(len(axis) - 1 for axis in shape.planes)
    base = tuple((float(axis[-1]) - float(axis[0])) / (len(axis) - 1)
                 for axis in shape.planes)

    def seeds(step):
        """The centres of the cells of level *step* that lie in the box."""
        found = []
        for axis in range(3):
            size = base[axis] / 2 ** step
            first = max(0, math.ceil(
                (near[2 * axis] - low[axis]) / size - 0.5 - _EPS))
            last = min(counts[axis] * 2 ** step - 1, math.floor(
                (near[2 * axis + 1] - low[axis]) / size - 0.5 + _EPS))
            if last < first:
                return None
            found.extend((low[axis] + (first + 0.5) * size,
                          low[axis] + (last + 0.5) * size))
        return tuple(found)

    if seeds(0) is None:
        return ()       # no cell centre lies in the box, so none is split
    seed, edge = seeds(level - 1), max(base)
    made, reach, finer = [], 0.0, None
    for step in range(level - 1, -1, -1):
        size = tuple(value / 2 ** step for value in base)
        made.append(Splits(
            low, size, tuple(count * 2 ** step for count in counts), seed,
            reach or min(size) * 1e-3, finer))
        finer = made[-1].box()
        reach += 2 * shape.buffer * edge / 2 ** (step + 1)
    return tuple(reversed(made))


def _thinned(planes: np.ndarray, spacing: float) -> np.ndarray:
    """*planes* with those nearer than *spacing* to the one kept before left
    out; both ends stay."""
    if spacing <= 0 or float(np.diff(planes).min()) >= spacing * (1 - 1e-6):
        return planes
    kept, at = [planes[0]], planes[0]
    for value in planes[1:-1]:
        if (value - at >= spacing * (1 - 1e-6)
                and planes[-1] - value >= spacing * (1 - 1e-6)):
            kept.append(value)
            at = value
    return np.array([*kept, planes[-1]])


def lines(shape: GridShape, axis: int, at: float, spacing: float = 0.0):
    """The grid on the plane square to *axis* at *at*: an array of
    ``(line, end, xyz)``.

    Lines that would stand closer than *spacing* are left out: single planes
    of the block, and whole steps of the box refined back.
    """
    u, w = (index for index in range(3) if index != axis)
    found = []

    def add(along, across, places, low, high):
        ends = np.empty((len(places), 2, 3))
        ends[:, :, axis] = at
        ends[:, :, across] = np.asarray(places)[:, None]
        ends[:, 0, along], ends[:, 1, along] = low, high
        found.append(ends)

    for across, along in ((u, w), (w, u)):
        add(along, across, _thinned(shape.planes[across], spacing),
            shape.planes[along][0], shape.planes[along][-1])
    for held in splits(shape):
        if min(held.size[u], held.size[w]) / 2 < spacing * (1 - 1e-6):
            break
        for across, along in ((u, w), (w, u)):
            columns, low, high = held.spans(axis, at, across, along)
            add(along, across,
                held.origin[across] + (columns + 0.5) * held.size[across],
                held.origin[along] + low * held.size[along],
                held.origin[along] + (high + 1) * held.size[along])
    return np.concatenate(found)


__all__ = ['GridShape', 'Splits', 'lines', 'positions', 'shape_for',
           'shape_of', 'splits']
