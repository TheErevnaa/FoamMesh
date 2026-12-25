"""Do two drawn shapes share a space? (DP-8866)

Two cell zones drawn over each other cannot both have the cells in both.
Shapes that only touch share nothing.
"""
from __future__ import annotations

from functools import lru_cache, partial

from .clear_point import box_distance, cylinder_distance, sphere_distance

#: What counts as touching, as a part of the space the two bounds share.
_TOUCHING = 1e-6


def overlap(one: dict, other: dict) -> bool:
    """Whether the shapes *one* and *other* share a space.

    Each is ``{'shape': 'hex' | 'sphere' | 'cylinder', 'point1', 'point2',
    'radius', 'bore'}``, a box by two opposite corners.
    """
    return _overlap(_fixed(one), _fixed(other))


def _fixed(shape) -> tuple:
    return (str(shape['shape']), tuple(map(float, shape['point1'])),
            tuple(map(float, shape['point2'])), float(shape['radius']),
            float(shape.get('bore') or 0.0))


def _measured(shape):
    """``(low, high, distance)``: the bounds, and how far a point is from
    the surface, negative inside."""
    import numpy as np

    kind, one, two, radius, bore = shape
    first, second = np.array(one), np.array(two)
    if kind == 'hex':
        return (np.minimum(first, second), np.maximum(first, second),
                partial(box_distance, one, two))
    if kind == 'sphere':
        return (first - radius, first + radius,
                partial(sphere_distance, one, radius))
    axis = second - first
    length = np.linalg.norm(axis)
    if not length > 0:
        return first, first, None
    reach = radius * np.sqrt(np.maximum(0.0, 1 - (axis / length) ** 2))
    return (np.minimum(first, second) - reach,
            np.maximum(first, second) + reach,
            partial(cylinder_distance, one, two, radius, bore=bore))


@lru_cache(maxsize=256)
def _overlap(one, other) -> bool:
    import numpy as np

    low, high, near = _measured(one)
    low2, high2, near2 = _measured(other)
    low, high = np.maximum(low, low2), np.minimum(high, high2)
    size = high - low
    whole = max(*np.abs(low), *np.abs(high), *size)
    if near is None or near2 is None or size.min() <= _TOUCHING * whole:
        return False
    margin = _TOUCHING * float(size.min())

    def depth(point) -> float:
        """Below 0 in both; without a bore a convex function."""
        point = tuple(map(float, point))
        return max(near(point), near2(point))

    # A lattice finds most overlaps, and those beside a bore.
    steps = [low[axis] + size[axis] * (np.arange(9) + .5) / 9
             for axis in range(3)]
    if any(depth((x, y, z)) < -margin
           for x in steps[0] for y in steps[1] for z in steps[2]):
        return True
    # The ellipsoid method finds the lowest place of a convex function, so a
    # thin overlap between the lattice points as well.
    at = low + size * (.5137, .4871, .5219)
    shape = np.diag(size ** 2)
    step = 1e-7 * float(size.max())
    for _turn in range(500):
        value = depth(at)
        if value < -margin:
            return True
        slope = np.array([
            (depth(at + move) - depth(at - move)) / (2 * step)
            for move in np.eye(3) * step])
        reach = float(np.sqrt(max(0.0, slope @ shape @ slope)))
        if reach <= 0 or value - reach > -margin:
            return False
        along = shape @ slope / reach
        at = at - along / 4
        shape = 9 / 8 * (shape - np.outer(along, along) / 2)
    return False
