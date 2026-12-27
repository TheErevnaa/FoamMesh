"""A cell-zone shape that lies inside another one.

DP-9411. A cell is in one zone only. MEASURED (snappy, a duct): a rotating
zone drawn inside another was accepted without a word, got no cells in the
mesh, and was exported holding the cells of the outer zone as well.
"""
from __future__ import annotations

import math

#: Points round an end of a cylinder, and over a sphere.
_ROUND = 64


def _text(value) -> str:
    return str(getattr(value, 'value', value) or '')


def _shape(row):
    """``(inside(point), outline)`` of a closed shape, or ``None``."""
    kind = _text(row.value('shape'))
    try:
        low = [float(v) for v in row.vector('point1')]
        high = [float(v) for v in row.vector('point2')]
        radius = float(row.value('radius') or 0.0)
    except (TypeError, ValueError, KeyError):
        return None
    slack = 1e-9
    if kind == 'hex':
        return (lambda p: all(a - slack <= v <= b + slack
                              for a, v, b in zip(low, p, high)),
                [(x, y, z) for x in (low[0], high[0])
                 for y in (low[1], high[1]) for z in (low[2], high[2])])
    if kind == 'sphere' and radius > 0:
        outline = []
        for i in range(_ROUND * 4):
            z = 1.0 - (2 * i + 1) / (_ROUND * 4)
            ring, turn = math.sqrt(1.0 - z * z), i * math.pi * (3 - 5 ** .5)
            outline.append(tuple(c + radius * u for c, u in zip(
                low, (ring * math.cos(turn), ring * math.sin(turn), z))))
        return (lambda p: math.dist(p, low) <= radius + slack, outline)
    if kind == 'cylinder' and radius > 0:
        axis = [b - a for a, b in zip(low, high)]
        length = math.hypot(*axis)
        if length <= 0:
            return None
        axis = [v / length for v in axis]
        aside = [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0]
        dot = sum(a * b for a, b in zip(aside, axis))
        first = [a - dot * b for a, b in zip(aside, axis)]
        first = [v / math.hypot(*first) for v in first]
        second = [axis[1] * first[2] - axis[2] * first[1],
                  axis[2] * first[0] - axis[0] * first[2],
                  axis[0] * first[1] - axis[1] * first[0]]
        outline = [tuple(end[k] + radius * (
            math.cos(2 * math.pi * i / _ROUND) * first[k]
            + math.sin(2 * math.pi * i / _ROUND) * second[k])
            for k in range(3))
            for end in (low, high) for i in range(_ROUND)]

        def inside(p):
            along = sum((v - a) * u for v, a, u in zip(p, low, axis))
            off = math.dist(p, [a + along * u for a, u in zip(low, axis)])
            return (-slack <= along <= length + slack
                    and off <= radius + slack)

        return inside, outline
    return None


def refusal(rows, key) -> str:
    """Why the cell-zone shape in row *key* of *rows* cannot be kept, or ''."""
    def zone(row):
        return (_text(row.value('gType')) == 'volume'
                and _text(row.value('cfdType')) == 'cellZone')

    mine = rows.get(key)
    if mine is None or not zone(mine) or (shape := _shape(mine)) is None:
        return ''
    name = str(mine.value('name'))
    for other, row in rows.items():
        if other == key or not zone(row) or (found := _shape(row)) is None:
            continue
        theirs = str(row.value('name'))
        for inner, outer, within, around in (
                (name, theirs, shape, found), (theirs, name, found, shape)):
            if all(around[0](point) for point in within[1]):
                return (f'The cell zone "{inner}" would lie inside the cell '
                        f'zone "{outer}". A cell can be in one zone only, so '
                        f'"{inner}" would get no cells. Move it outside '
                        f'"{outer}", or make one zone of the two.')
    return ''
