"""Measure tool: a distance, a cell's size, a face's area (Plan 39 VI17, I8).

The viewport's pick finds a cell and a point on it. This module turns those
into the numbers: the distance between two picked points, the size of a
picked cell (bounding diagonal, volume and, where the mesh records it, the
first-layer thickness), the area of a picked face. Lengths are shown in the
project's display unit (``core.display_unit``), the unit the section Offset
is typed in; areas and volumes in its square and cube.

The scene holds points in single precision. Far from the origin, or on small
cells, that shows in the figures: the measurement is then read again from the
mesh in full precision (``core.mesh.exact_points``), and where the mesh cannot
say, the readout gives the resolution of what is on screen (DP-7494).

Nothing here draws or picks; ``MeasureState`` keeps the clicks and the
readout lines and the viewport draws them.
"""
from __future__ import annotations

import math

import numpy as np
from vtkmodules.vtkCommonCore import VTK_FLOAT

from foammesh.core import display_unit
from foammesh.core.mesh.exact_points import resolution

#: Optional cell-data array holding the thickness of a layer cell.
LAYER_THICKNESS_ARRAY = 'layerThickness'

#: The share of a length its coordinates may be off by: the four figures shown.
FIGURES = 1e-4


def distance(p0, p1) -> float:
    """The straight-line distance between two points, in scene units."""
    return math.sqrt(sum((float(a) - float(b)) ** 2 for a, b in zip(p0, p1)))


def _figures(value: float) -> str:
    """Four significant figures, trailing zeros kept: ``1.000``."""
    return f'{value:#.4g}'.rstrip('.') if value else '0'


def length_text(metres: float) -> str:
    return '{0} {1}'.format(_figures(display_unit.to_display(metres)),
                            display_unit.current())


def area_text(square_metres: float) -> str:
    scale = display_unit.metres_per_unit() ** 2
    return '{0} {1}²'.format(_figures(square_metres / scale),
                             display_unit.current())


def volume_text(cubic_metres: float) -> str:
    scale = display_unit.metres_per_unit() ** 3
    return '{0} {1}³'.format(_figures(cubic_metres / scale),
                             display_unit.current())


def cell_points(data, cell: int) -> np.ndarray:
    """The corners of one cell, as the scene holds them."""
    points = data.GetCell(int(cell)).GetPoints()
    return np.array([points.GetPoint(at)
                     for at in range(points.GetNumberOfPoints())])


def one_cell(data, cell: int):
    """One cell of *data* on its own, so a click does not hold the mesh."""
    from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkUnstructuredGrid

    ids, points = vtkIdList(), vtkPoints()
    points.SetDataType(data.GetPoints().GetDataType())
    for corner in cell_points(data, cell):
        ids.InsertNextId(points.InsertNextPoint(*corner))
    grid = vtkUnstructuredGrid()
    grid.SetPoints(points)
    grid.InsertNextCell(data.GetCellType(int(cell)), ids)
    return grid


def _steps(picked) -> tuple:
    """The resolution of a picked cell's points, and of its measures: 0 for
    points held in full, and where the four figures shown are right."""
    if picked is None or picked.GetPoints().GetDataType() != VTK_FLOAT:
        return 0.0, 0.0
    corners = cell_points(picked, 0)
    step = resolution(corners)
    apart = np.linalg.norm(corners[:, None] - corners[None], axis=2)
    np.fill_diagonal(apart, np.inf)
    return step, step if step > FIGURES * apart.min() else 0.0


def on_exact(picked, point, exact) -> tuple:
    """Where the pick at *point* of a cell is on its corners *exact*."""
    from vtkmodules.vtkCommonCore import mutable

    shown = cell_points(picked, 0)
    weights = [0.0] * len(shown)
    inside = picked.GetCell(0).EvaluatePosition(
        list(point), [0.0] * 3, mutable(0), [0.0] * 3, mutable(0.0), weights)
    if inside < 0 or not np.isfinite(weights).all():
        return tuple(np.asarray(point) + (exact - shown).mean(axis=0))
    return tuple(np.asarray(weights) @ exact)


def _cell_measure(data, cell: int, corners) -> tuple:
    """``(area, volume)`` of one cell from VTK; the one that does not apply is 0."""
    from vtkmodules.vtkCommonCore import vtkIdList, vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkUnstructuredGrid
    from vtkmodules.vtkFiltersVerdict import vtkCellSizeFilter

    ids, points = vtkIdList(), vtkPoints()
    points.SetDataTypeToDouble()
    for corner in corners - corners[0]:
        ids.InsertNextId(points.InsertNextPoint(*corner))
    grid = vtkUnstructuredGrid()
    grid.SetPoints(points)
    grid.InsertNextCell(data.GetCellType(int(cell)), ids)
    size = vtkCellSizeFilter()
    size.SetInputData(grid)
    size.ComputeAreaOn()
    size.ComputeVolumeOn()
    size.ComputeLengthOff()
    size.ComputeVertexCountOff()
    size.Update()
    out = size.GetOutput().GetCellData()
    area, volume = out.GetArray('Area'), out.GetArray('Volume')
    return (abs(area.GetValue(0)) if area is not None else 0.0,
            abs(volume.GetValue(0)) if volume is not None else 0.0)


def describe_cell(data, cell: int, corners=None) -> dict:
    """What a pick of one cell measures.

    ``kind`` is ``'cell'`` for a solid cell and ``'face'`` for a surface cell.
    A cell has a bounding diagonal, a volume and, when recorded, a layer
    thickness; a face has an area. *corners* are the cell's points in full
    precision, when they are known.
    """
    if data is None or cell < 0 or cell >= data.GetNumberOfCells():
        return {}
    dimension = data.GetCell(int(cell)).GetCellDimension()
    if corners is None:
        corners = cell_points(data, cell)
    area, volume = _cell_measure(data, cell, corners)
    if dimension >= 3:
        diagonal = float(np.linalg.norm(np.ptp(corners, axis=0)))
        out = {'kind': 'cell', 'diagonal': diagonal, 'volume': volume}
        layer = data.GetCellData().GetArray(LAYER_THICKNESS_ARRAY)
        if layer is not None and layer.GetValue(int(cell)) > 0:
            out['layer'] = float(layer.GetValue(int(cell)))
        return out
    return {'kind': 'face', 'area': area}


def cell_lines(info: dict) -> list:
    """The readout lines for ``describe_cell``'s answer."""
    if info.get('kind') == 'cell':
        lines = ['Cell size: ' + length_text(info['diagonal']) + ' diagonal',
                 'Cell volume: ' + volume_text(info['volume'])]
        if 'layer' in info:
            lines.append('First layer thickness: ' + length_text(info['layer']))
        return lines
    if info.get('kind') == 'face':
        return ['Face area: ' + area_text(info['area'])]
    return []


class MeasureState:
    """The clicks of one measurement and the lines the readout shows."""

    #: DP-2747. What the readout says when a click found nothing to measure.
    MISSED = 'That click is not on the model. Click on a face or an edge.'
    FIRST = 'Click a point on the model.'

    def __init__(self):
        self.active = False
        self.points: list = []
        self.info: dict = {}
        self.missed = False
        #: The cell under each point (``one_cell``; None for a typed point),
        #: the resolution of the point, and of the last cell's measures.
        self.cells: list = []
        self.steps: list = []
        self.cell_step = 0.0
        #: Counts the changes, so a late answer knows its click is gone.
        self.turn = 0

    def setActive(self, on: bool) -> None:
        self.active = bool(on)
        if not self.active:
            self.clear()

    def clear(self) -> None:
        self.points, self.cells, self.steps = [], [], []
        self.info, self.cell_step = {}, 0.0
        self.missed = False
        self.turn += 1

    def click(self, point, info: dict | None = None, cell=None) -> None:
        """A pick: the third point starts a new pair. *cell* is what is
        under it (``one_cell``)."""
        if len(self.points) >= 2:
            self.points, self.cells, self.steps = [], [], []
        step, self.cell_step = _steps(cell)
        self.points.append(tuple(float(c) for c in point))
        self.cells.append(cell)
        self.steps.append(step)
        self.info = info or {}
        self.missed = False
        self.turn += 1

    def coarse(self) -> list:
        """The points whose rounding shows in the figures."""
        last = len(self.points) - 1
        return [at for at, step in enumerate(self.steps)
                if step and (self.resolution()
                             or at == last and self.cell_step)]

    def refine(self, at: int, exact) -> None:
        """DP-7494. Point *at* and its cell, now that the cell's corners
        are known in full precision."""
        cell = self.cells[at]
        self.points[at] = tuple(
            float(c) for c in on_exact(cell, self.points[at], exact))
        self.steps[at] = 0.0
        if at == len(self.points) - 1:
            self.info = {**self.info, **describe_cell(cell, 0, exact)}
            self.cell_step = 0.0

    def miss(self) -> None:
        """A click that found nothing: the points so far are kept."""
        self.missed = True

    def distance(self) -> float | None:
        return distance(*self.points) if len(self.points) == 2 else None

    def resolution(self) -> float:
        """The resolution of the distance, or 0 when its figures are right."""
        value, step = self.distance(), max(self.steps, default=0.0)
        return step if value is not None and step > FIGURES * value else 0.0

    def lines(self) -> list:
        lines = []
        if self.missed:
            lines.append(self.MISSED)
        value = self.distance()
        if value is not None:
            lines.append('Distance: ' + length_text(value))
        elif len(self.points) == 1:
            lines.append('Click a second point.')
        elif self.active and not self.missed:
            # DP-2747. Measure on with nothing picked said nothing at all.
            lines.append(self.FIRST)
        lines += cell_lines(self.info)
        step = max(self.resolution(), self.cell_step if self.info else 0.0)
        if step:
            lines.append('Resolution on screen here: ' + length_text(step))
        return lines
