"""Plan 58: where the base grid is fine, and how it grows away from there.

The base grid's one target cell size used to fill the whole block, or (with an
Outer domain, Plan 37 #7) everything inside a box around the bodies. The user
can now say where it holds, and pick how the cells grow outside it:

``fine_zone``
    The block is meshed ``2^k`` times coarser and refined back to the target
    inside the zone by snappyHexMesh. Cells stay cubes.
``bands``
    blockMesh grades the block itself: whole target cells across the zone,
    growing by a ratio on each side up to the largest size, then uniform.
    Cells outside the zone are stretched.

This module is the arithmetic; ``openfoam/case_builder.py`` writes it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math

AXES = 'xyz'

NONE = 'none'
BOX = 'fine_zone'
BANDS = 'bands'

#: A blank zone reaches this part of the geometry's largest span past it.
MARGIN = 0.25
#: The largest band cell is this many doublings of the target while Auto.
AUTO_BAND_LEVELS = 3
#: A side with room for fewer fine cells than this is filled with fine cells:
#: there is nothing to grow over.
SHORT_SIDE_CELLS = 3


@dataclass(frozen=True)
class FineZone:
    """The stored settings, with blanks fitted to the geometry."""

    method: str
    bounds: tuple
    levels: int | None = None
    axes: tuple = (True, True, True)
    before: tuple = (1.2, 1.2, 1.2)
    after: tuple = (1.2, 1.2, 1.2)

    def largest(self, target: float) -> float:
        return target * 2 ** (self.levels or AUTO_BAND_LEVELS)


def fitted_bounds(geometry, margin: float = MARGIN) -> tuple:
    """*geometry* (xmin, xmax, ymin ...) with the margin a blank zone keeps."""
    values = [float(value) for value in geometry]
    reach = margin * max(values[2 * i + 1] - values[2 * i] for i in range(3))
    return tuple(value + (reach if index % 2 else -reach)
                 for index, value in enumerate(values))


def _number(value) -> float | None:
    if value is None or str(value).strip() == '':
        return None
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('not a finite number')
    return number


def read(value, geometry) -> FineZone | None:
    """The zone *value* (``value(path)`` below ``baseGrid/fineZone/``) says.

    ``None`` with no method, or with no geometry to fit a blank side to.
    Raises ``ValueError`` naming the side that is upside down.
    """
    method = value('method')
    method = str(getattr(method, 'value', method) or NONE)
    if method not in (BOX, BANDS):
        return None
    fitted = None if geometry is None else fitted_bounds(geometry)
    bounds = []
    for index, axis in enumerate(AXES):
        low, high = _number(value(f'from/{axis}')), _number(value(f'to/{axis}'))
        if (low is None or high is None) and fitted is None:
            return None
        low = fitted[2 * index] if low is None else low
        high = fitted[2 * index + 1] if high is None else high
        if high <= low:
            raise ValueError(
                f'the fine zone runs from {low:g} to {high:g} m on '
                f'{axis.upper()}; To must be greater than From')
        bounds.extend((low, high))

    def growth(side):
        found = []
        for axis in AXES:
            ratio = _number(value(f'{side}/{axis}')) or 1.2
            if ratio <= 1:
                raise ValueError(
                    f'the growth on {axis.upper()} must be greater than 1')
            found.append(ratio)
        return tuple(found)

    levels = _number(value('levels'))
    on = []
    for axis in AXES:
        stored = value(f'axes/{axis}')
        on.append(str(stored).strip().lower() not in ('false', '0', 'no')
                  if stored is not None else True)
    return FineZone(method, tuple(bounds),
                    None if levels is None else int(levels), tuple(on),
                    growth('growthBefore'), growth('growthAfter'))


def of_grid(value, geometry) -> FineZone | None:
    """The zone of a grid read through ``value('baseGrid/...')``, for the
    readers that only want to know the cell; ``None`` where none applies."""
    try:
        return read(lambda name: value(f'baseGrid/fineZone/{name}'), geometry)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class AxisBands:
    """One axis of the block: its ends and its runs of cells, low to high."""

    low: float
    high: float
    #: ``(length, cells, last cell / first cell)``.
    runs: tuple = field(default=())
    #: The extent the target size holds over.
    fine: tuple = (0.0, 0.0)
    #: The growth each side came out at once its cells are whole numbers.
    ratios: tuple = (None, None)

    @property
    def cells(self) -> int:
        return sum(run[1] for run in self.runs)

    @property
    def largest(self) -> float:
        """The longest cell of this axis. A side that ends before the cells
        reached the largest size asked for holds smaller ones."""
        longest = 0.0
        for length, cells, expansion in self.runs:
            ratio = expansion ** (1 / (cells - 1)) if cells > 1 else 1.0
            first = length / sum(ratio ** index for index in range(cells))
            longest = max(longest, first, first * ratio ** (cells - 1))
        return longest

    def grading(self) -> str:
        """blockMesh's grading of this direction."""
        if len(self.runs) == 1 and self.runs[0][2] == 1:
            return '1'
        length, cells = sum(run[0] for run in self.runs), self.cells
        return '(' + ' '.join(
            f'({run[0] / length!r} {run[1] / cells!r} {run[2]!r})'
            for run in self.runs) + ')'


def _total(target: float, ratio: float, cells: int) -> float:
    return sum(target * ratio ** i for i in range(1, cells + 1))


def _solved(length: float, target: float, cells: int) -> float:
    """The ratio whose *cells* cells, the first one step up from the target,
    fill *length* exactly."""
    low, high = 1e-3, 2.0
    while _total(target, high, cells) < length:
        high *= 2
    for _step in range(200):
        middle = (low + high) / 2
        if _total(target, middle, cells) > length:
            high = middle
        else:
            low = middle
    return (low + high) / 2


def _side(length: float, target: float, largest: float, growth: float):
    """``(graded length, graded cells, ratio, uniform cells)`` outward."""
    cells = max(1, round(math.log(largest / target) / math.log(growth)))
    reach = _total(target, growth, cells)
    if length < reach - largest / 2:
        # No room to reach the largest size: as many cells as it takes to get
        # there no faster than asked.
        cells = 1
        while _total(target, growth, cells) < length:
            cells += 1
        uniform = 0
    else:
        uniform = max(0, round((length - reach) / largest))
    graded = length - uniform * largest
    return graded, cells, _solved(graded, target, cells), uniform


def axis_bands(low: float, high: float, zone, target: float, largest: float,
               before: float, after: float, *, keep_ends: bool) -> AxisBands:
    """The cells of one axis of a block from *low* to *high*.

    *zone* is ``(from, to)``, or ``None`` for target cells all the way. The
    ends are kept wherever cells can be made to fit between them; target cells
    from end to end grow the block to whole cells (both sides alike), unless
    *keep_ends* says the box is the user's.
    """
    least = SHORT_SIDE_CELLS * target
    start, end = (low, high) if zone is None else (
        max(low, min(zone)), min(high, max(zone)))
    if end <= start:
        # The zone is past the block: fine at the end nearest to it.
        start = end = low if max(zone) <= low else high
    if start - low < least:
        start = low
    if high - end < least:
        end = high
    cells = max(1, math.ceil((end - start) / target - 1e-6))
    spare = cells * target - (end - start)
    if start == low and end == high:
        if not keep_ends and spare > 1e-6 * target:
            low, high = low - spare / 2, high + spare / 2
        return AxisBands(low, high, ((high - low, cells, 1),), (low, high))
    if start == low:
        end += spare
    elif end == high:
        start -= spare
    else:
        start, end = start - spare / 2, end + spare / 2
    runs, ratios = [], [None, None]
    if start > low:
        length, count, ratio, uniform = _side(
            start - low, target, largest, before)
        if uniform:
            runs.append((uniform * largest, uniform, 1))
        runs.append((length, count, 1 / ratio ** (count - 1)))
        ratios[0] = ratio
    runs.append((end - start, cells, 1))
    if end < high:
        length, count, ratio, uniform = _side(
            high - end, target, largest, after)
        runs.append((length, count, ratio ** (count - 1)))
        if uniform:
            runs.append((uniform * largest, uniform, 1))
        ratios[1] = ratio
    return AxisBands(low, high, tuple(runs), (start, end), tuple(ratios))


def block_bands(block, zone: FineZone, target: float, *,
                keep_ends: bool = False) -> tuple:
    """The three axes of *block* (xmin, xmax, ymin ...) graded by *zone*."""
    largest = zone.largest(target)
    return tuple(axis_bands(
        float(block[2 * i]), float(block[2 * i + 1]),
        zone.bounds[2 * i:2 * i + 2] if zone.axes[i] else None,
        target, largest, zone.before[i], zone.after[i], keep_ends=keep_ends)
        for i in range(3))
