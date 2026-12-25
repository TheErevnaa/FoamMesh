"""A section that keeps whole cells, for the highlights of the last check.

DP-8724. What a check flagged is drawn over the mesh, as no part of it. The
layer that draws it (`check_highlights`) keeps the cut in force and puts all it
shows through it: `model_cut.ModelCut` for a cut along the plane, this one
where the cells stay whole.
"""
from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtkIdTypeArray, vtk_to_numpy
from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

from foammesh.core.section.cut_cells import (
    cell_means, cell_ranges, cut_cells_mask)
from foammesh.core.section.pieces import CellRule, Combine, region_value
from foammesh.rendering.cut_cells import cellLayout
from foammesh.rendering.model_cut import ModelCut

__all__ = ['MarkedCell', 'WholeCellCut', 'edges_left', 'middle']

#: Two points this close, as a part of the scene's diagonal, are one.
SAME_POINT = 1e-6


def middle(data):
    """The mean of the points *data* draws, or None when it draws nothing."""
    corners = cellLayout(data)[1]
    if not len(corners):
        return None
    points = vtk_to_numpy(data.GetPoints().GetData())
    used = np.zeros(len(points), dtype=bool)
    used[corners] = True
    return points[used].mean(axis=0, dtype=float)


class WholeCellCut:
    """What is left where the section keeps whole cells.

    A flagged face stays whole when it meets the kept side by *rule*, as the
    faces of a patch do, or when it is a face of a cell the section kept,
    which may reach over the plane: *keptCells* are the points of the cells
    drawn, or None. With *crossing* only the cells the first plane meets are
    kept (Cut cells).
    """

    def __init__(self, planes, crossing=False, combine=Combine.COMMON,
                 rule=CellRule.ANY, size: float = 1.0, keptCells=None):
        self._planes = [(np.array(p.GetOrigin(), float),
                         np.array(p.GetNormal(), float)) for p in planes]
        self._crossing = bool(crossing)
        self._combine = Combine(combine) if len(planes) > 1 else Combine.COMMON
        self._rule = CellRule(rule)
        self._near = SAME_POINT * size
        self._kept = keptCells

    def apply(self, data):
        if not data.GetNumberOfCells():
            return data
        points = vtk_to_numpy(data.GetPoints().GetData()).astype(float)
        offsets, corners = cellLayout(data)
        keep = self._byRule(points, offsets, corners)
        keep = keep | self._ofKeptCells(points, offsets, corners, ~keep)
        return _only(data, offsets, corners, keep)

    def keepsCells(self, points, offsets, corners):
        """Per cell of the volume: did the section keep it."""
        return self._byRule(points, offsets, corners)

    def _byRule(self, points, offsets, corners):
        if self._crossing:
            return cut_cells_mask(points, offsets, corners, self._planes,
                                  rule=self._rule.value)
        away = np.array([(points - origin) @ normal
                         for origin, normal in self._planes])
        if self._rule is CellRule.CENTROID:
            return region_value(np.array([
                cell_means(row, offsets, corners) for row in away]),
                self._combine) > 0.0
        # One filter after the other for the common part, one for each plane
        # beside each other for the pieces, one of all for what is outside.
        if self._combine is Combine.REMOVE_COMMON:
            away = region_value(away, self._combine)[None]
        end = 0 if self._rule is CellRule.ENTIRE else 1
        inside = np.array([cell_ranges(row, offsets, corners)[end] >= 0.0
                           for row in away])
        return (inside.any(axis=0) if self._combine is Combine.EACH
                else inside.all(axis=0))

    def _ofKeptCells(self, points, offsets, corners, asked):
        """Of the faces *asked* about, those with every corner on a cell the
        section kept."""
        found = np.zeros(len(offsets) - 1, dtype=bool)
        kept = self._kept
        if kept is None or not len(kept) or not asked.any():
            return found
        from scipy.spatial import cKDTree

        used = np.zeros(len(points), dtype=bool)
        used[corners[np.repeat(asked, np.diff(offsets))]] = True
        low, high = points[used].min(axis=0), points[used].max(axis=0)
        kept = kept[((kept >= low - self._near)
                     & (kept <= high + self._near)).all(axis=1)]
        if not len(kept):
            return found
        used &= ((points >= kept.min(axis=0) - self._near)
                 & (points <= kept.max(axis=0) + self._near)).all(axis=1)
        there = np.zeros(len(points))
        there[used] = np.isfinite(cKDTree(kept).query(
            points[used], distance_upper_bound=self._near)[0])
        return asked & (cell_ranges(there, offsets, corners)[0] > 0.5)


class MarkedCell:
    """DP-8773. The cell or the face a value on the model is of: its label
    goes with the last of it. Made of a data set and a number in it, or of
    one point where the cell is not known."""

    def __init__(self, data=None, number=None, at=None):
        from vtkmodules.vtkCommonCore import vtkPoints

        points, polys, verts = vtkPoints(), vtkCellArray(), vtkCellArray()
        points.SetDataTypeToDouble()
        self._solid = False
        if data is None:
            points.InsertNextPoint(at)
            verts.InsertNextCell(1, (0,))
        else:
            cell = data.GetCell(number)
            ids = cell.GetPointIds()
            here = {}
            for n in range(ids.GetNumberOfIds()):
                here[ids.GetId(n)] = points.InsertNextPoint(
                    data.GetPoint(ids.GetId(n)))
            self._solid = cell.GetCellDimension() == 3
            for face in ([cell.GetFace(n) for n in range(
                    cell.GetNumberOfFaces())] if self._solid else [cell]):
                ids = face.GetPointIds()
                around = [here[ids.GetId(n)]
                          for n in range(ids.GetNumberOfIds())]
                polys.InsertNextCell(len(around), around)
        self._drawn = vtkPolyData()
        self._drawn.SetPoints(points)
        self._drawn.SetPolys(polys)
        self._drawn.SetVerts(verts)
        self._points = vtk_to_numpy(points.GetData()).astype(float)

    def left(self, cut, at):
        """Where the label for *at* stands with *cut*; None for nowhere."""
        if isinstance(cut, WholeCellCut):
            count = len(self._points)
            kept = (cut.keepsCells(self._points, np.array([0, count]),
                                   np.arange(count))[0] if self._solid
                    else cut.apply(self._drawn).GetNumberOfCells())
            return at if kept else None
        if cut.clip and cut.kept([at])[0]:
            return at
        place = middle(cut.apply(self._drawn))
        return None if place is None else tuple(float(v) for v in place)

    def seenBeside(self, planes) -> bool:
        """Whether some of it is on the side every one of *planes* keeps."""
        return any(all(plane.EvaluateFunction(point) >= 0.0
                       for plane in planes) for point in self._points)


def edges_left(grid, cut):
    """DP-8773. The edges of the cells of *grid* that the section leaves;
    in a slice, the outlines of the cells on it."""
    from vtkmodules.vtkCommonExecutionModel import vtkTrivialProducer
    from vtkmodules.vtkFiltersCore import (
        vtkAppendPolyData, vtkCutter, vtkExtractCells, vtkExtractEdges)

    edges = vtkExtractEdges()
    if isinstance(cut, WholeCellCut):
        from vtkmodules.vtkCommonCore import vtkIdList

        offsets, corners = cellLayout(grid)
        points = vtk_to_numpy(grid.GetPoints().GetData()).astype(float)
        ids = vtkIdList()
        for number in np.flatnonzero(cut.keepsCells(
                points, offsets, corners)):
            ids.InsertNextId(int(number))
        kept = vtkExtractCells()
        kept.SetInputData(grid)
        kept.SetCellList(ids)
        edges.SetInputConnection(kept.GetOutputPort())
    elif cut is not None and not cut.clip:
        source, slices = vtkTrivialProducer(), vtkAppendPolyData()
        source.SetOutput(grid)
        for plane in cut.planes():
            cutter = vtkCutter()
            cutter.SetCutFunction(plane)
            cutter.GenerateTrianglesOff()
            cutter.SetInputConnection(source.GetOutputPort())
            slices.AddInputConnection(cutter.GetOutputPort())
        edges.SetInputConnection(slices.GetOutputPort())
    else:
        edges.SetInputData(grid)
    edges.Update()
    left = vtkPolyData()
    left.ShallowCopy(edges.GetOutput())
    return cut.apply(left) if isinstance(cut, ModelCut) and cut.clip else left


def _only(data, offsets, corners, keep):
    """*data*, of faces alone or of points alone, with the cells *keep*."""
    sizes = np.diff(offsets)
    cells = vtkCellArray()
    cells.SetData(
        numpy_to_vtkIdTypeArray(np.concatenate(
            ([0], np.cumsum(sizes[keep]))).astype(np.int64), deep=True),
        numpy_to_vtkIdTypeArray(np.ascontiguousarray(
            corners[np.repeat(keep, sizes)], dtype=np.int64), deep=True))
    left = vtkPolyData()
    left.SetPoints(data.GetPoints())
    (left.SetPolys if data.GetNumberOfPolys() else left.SetVerts)(cells)
    return left
