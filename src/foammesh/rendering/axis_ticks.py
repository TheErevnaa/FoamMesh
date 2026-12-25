"""The numbers along one axis of the axes box.

`vtkCubeAxesActor` picks them itself and does not say which; the viewport
needs them to know whether they fit, and a drawing (SVG, PDF) to write them.
Both need where they are on the screen. No Qt, no VTK.
"""
from __future__ import annotations

import math
from typing import NamedTuple

import numpy as np


#: The name of a helper that writes some of the numbers of the axes box.
AXIS_NUMBERS = 'axis numbers'


def cubeAxisTicks(lo: float, hi: float) -> list[float]:
    """The values `vtkCubeAxesActor` labels along one axis.

    DP-8128. Measured on VTK 9.5 from the grid lines it draws: the power of
    ten below the range is the step, halved or cut in five when that gives
    too few of them. It was a guess of at most six intervals, which missed
    ranges such as 0 to 0.15 (every 0.02) or 0 to 0.9 (every 0.1).
    """
    span = float(hi) - float(lo)
    if not math.isfinite(span) or span <= 0:
        return [float(lo)]
    power = 10.0 ** math.floor(math.log10(span) + 1e-9)
    whole = int(span / power + 1e-9)
    step = power / (5 if whole < 2 else 2 if whole < 4 else 1)
    first = math.ceil(float(lo) / step - 1e-9)
    last = math.floor(float(hi) / step + 1e-9)
    return [number * step for number in range(first, last + 1)] or [float(lo)]


def cubeAxisLabels(lo: float, hi: float) -> list[str]:
    """Roughly the strings `vtkCubeAxesActor` draws along one axis.

    The actor ignores the label format for the text it draws: it prints each
    tick with only the decimals the step needs -- "-30", "0.20" -- and one of
    a range below 10^-1.5 with three figures: "0.0100".
    """
    ticks = cubeAxisTicks(lo, hi)
    if max(abs(float(lo)), abs(float(hi))) < 10 ** -1.5:
        return [f'{value:#.3g}' for value in ticks]
    step = abs(ticks[1] - ticks[0]) if len(ticks) > 1 else 1.0
    decimals = max(0, -math.floor(math.log10(step) + 1e-9)) if step > 0 else 0
    return [f'{value:.{decimals}f}' for value in ticks]


def outerEdges(corners, depth) -> dict:
    """The edge of the box each axis is drawn on: axis -> its first corner.

    *corners* are on the screen, y up; bit *n* of a corner's number says which
    end of axis *n* it is at. This is VTK's own rule for its outer edges.
    """
    start = int(np.argmin((corners ** 2).sum(axis=1)))
    ways = [corners[start ^ 1 << axis] - corners[start] for axis in range(3)]
    first, least, slope = 0, np.inf, 0.0
    for axis, (across, up) in enumerate(ways):
        if across != 0:
            slope = up / across
        if across > 0 and slope < least:
            first, least = axis, slope
    ways = [way / (np.hypot(*way) or 1.0) for way in ways]
    one, two = (first + 1) % 3, (first + 2) % 3
    second = one if ways[first] @ ways[one] < ways[first] @ ways[two] else two
    third = 3 - first - second
    a, b = start ^ 1 << first, start ^ 1 << second
    other = a if depth[a ^ 1 << third] < depth[b ^ 1 << third] else b
    return {axis: corner & ~(1 << axis) for axis, corner in
            ((first, start), (second, start), (third, other))}


def depthsOnScreen(renderer, points) -> np.ndarray:
    """DP-8766. How far off VTK takes *points* to be. In the standard view two
    edges of a cube are equally far, and the last digit of its own sum says
    which of them has the numbers."""
    held, found = renderer.GetWorldPoint(), []
    for point in points:
        renderer.SetWorldPoint(*point, 1.0)
        renderer.WorldToDisplay()
        found.append(renderer.GetDisplayPoint()[2])
    renderer.SetWorldPoint(held)
    return np.array(found)


class AxisOnScreen(NamedTuple):
    """One axis of the box as drawn: pixels, x to the right and y down."""

    first: int          #: the corner of the box it starts at
    ends: np.ndarray
    out: np.ndarray     #: away from the box
    down: np.ndarray    #: under the text, which runs along the axis
    turn: float         #: of the text, in degrees clockwise
    ticks: list         #: (value, text, its point on the axis) of each number


def axesOnScreen(project, bounds, ranges, height: float) -> dict:
    """Where each axis of the box and its numbers are drawn, by axis.

    *project* gives (pixels, depth) of points; *ranges* are what the axes
    count. An axis seen end-on is left out, and all when a corner is nowhere.
    """
    bounds = np.array(bounds, dtype=float).reshape(3, 2)
    bits = np.array([[n & 1, n >> 1 & 1, n >> 2 & 1] for n in range(8)])
    xy, depth = project(bounds[np.arange(3), bits])
    found = {}
    if not np.all(np.isfinite(xy)):
        return found
    middle = xy.mean(axis=0)
    for index, first in outerEdges(xy * (1, -1) + (0, height), depth).items():
        ends = xy[[first, first | 1 << index]]
        along = ends[1] - ends[0]
        length = float(np.hypot(*along))
        if length < 1e-6:
            continue
        along = along / length
        out = np.array([-along[1], along[0]])
        if out @ (ends.mean(axis=0) - middle) < 0:
            out = -out
        # The text runs along its axis, never upside down; up a steep one.
        turn = float(np.degrees(np.arctan2(along[1], along[0])))
        turn = turn - 180 if turn > 60 else turn + 180 if turn <= -120 else turn
        down = np.array([-np.sin(np.radians(turn)), np.cos(np.radians(turn))])
        ticks, (lo, hi) = [], ranges[index]
        if hi > lo:
            values = cubeAxisTicks(lo, hi)
            points = np.repeat(np.where(bits[first], bounds[:, 1],
                                        bounds[:, 0])[None], len(values), 0)
            points[:, index] = bounds[index, 0] + (np.array(values) - lo) / (
                hi - lo) * (bounds[index, 1] - bounds[index, 0])
            ticks = list(zip(values, cubeAxisLabels(lo, hi),
                             project(points)[0]))
        found[index] = AxisOnScreen(first, ends, out, down, turn, ticks)
    return found


def crossingNumbers(axes: dict, size: float, movable=None) -> dict:
    """DP-8138. The numbers to leave out so that no two axes write on one spot.

    At the corner two axes share, the last number of one lay over the last of
    the other. Of two that meet, the axis with more numbers left gives up its
    own; one not in *movable* only when neither is. Returns axis -> places in
    its ticks. *axes* are those that show numbers.
    """
    boxes = {index: _numberBoxes(axis, size) for index, axis in axes.items()}
    left_out = {index: set() for index in axes}

    def rank(index):
        return ((movable is None or index in movable),
                len(boxes[index]) - len(left_out[index]), index)

    order = sorted(boxes)
    for place, one in enumerate(order):
        for other in order[place + 1:]:
            for i, a in enumerate(boxes[one]):
                for j, b in enumerate(boxes[other]):
                    if i in left_out[one] or j in left_out[other] \
                            or not _overlap(a, b):
                        continue
                    if rank(one) > rank(other):
                        left_out[one].add(i)
                    else:
                        left_out[other].add(j)
    return left_out


def _box(axis: AxisOnScreen, at, away: float, half: float, thick: float):
    turn = math.radians(axis.turn)
    return (float(at[0] + away * axis.out[0]),
            float(at[1] + away * axis.out[1]),
            math.cos(turn), math.sin(turn), half, thick)


def _numberBoxes(axis: AxisOnScreen, size: float) -> list:
    # wider than the text: seen end-on its place is less certain
    return [_box(axis, mark, 2.1 * size,
                 0.41 * size * len(text) + 0.4 * size, 0.95 * size)
            for _value, text, mark in axis.ticks]


def titlesThatFit(axes: dict, size: float, wanted: dict, left_out: dict,
                  movable=()) -> dict:
    """DP-8192. The title of each axis that no other text lies under.

    An axis without room for its numbers says its two ends in its title, which
    is then longer than the axis and ran into the numbers and the title of the
    next one. *wanted* holds the titles of each axis, the fullest first; an
    axis longer on the screen chooses before a shorter one, and one with no
    room at all gets ' '. *left_out* are the places of the numbers not
    written, by axis; an axis that is not in it writes none. One number of a
    *movable* axis gives way to a title, and is added to *left_out*.
    """
    numbers = {index: _numberBoxes(axes[index], size) for index in left_out}
    titles, chosen = [], {}
    for index in sorted(axes, key=lambda at: -float(
            np.hypot(*(axes[at].ends[1] - axes[at].ends[0])))):
        axis, chosen[index] = axes[index], ' '
        away = (5.0 if index in left_out else 4.0) * size
        for title in wanted[index]:
            box = _box(axis, axis.ends.mean(axis=0), away,
                       0.52 * size * len(title) + 0.4 * size, 1.1 * size)
            met = {other: [at for at, number in enumerate(boxes)
                           if at not in left_out[other]
                           and _overlap(box, number)]
                   for other, boxes in numbers.items() if other != index}
            if any(_overlap(box, other) for other in titles) or any(
                    places and (len(places) > 1 or other not in movable
                                or len(numbers[other])
                                - len(left_out[other]) < 3)
                    for other, places in met.items()):
                continue
            for other, places in met.items():
                left_out[other].update(places)
            titles.append(box)
            chosen[index] = title
            break
    return chosen


def _overlap(a: tuple, b: tuple) -> bool:
    """Whether two turned boxes (centre, direction, half sizes) meet."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if math.hypot(dx, dy) > a[4] + a[5] + b[4] + b[5]:
        return False
    for ux, uy in ((a[2], a[3]), (-a[3], a[2]), (b[2], b[3]), (-b[3], b[2])):
        reach = sum(half * abs(cx * ux + cy * uy)
                    + thick * abs(cx * uy - cy * ux)
                    for _x, _y, cx, cy, half, thick in (a, b))
        if abs(dx * ux + dy * uy) >= reach:
            return False
    return True
