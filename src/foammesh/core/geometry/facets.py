#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The facets of a surface, without the points and lines beside them.

DP-6992. ``vtkCleanPolyData`` turns a triangle whose corners it merged into a
line, and ``vtkImplicitPolyDataDistance`` reads memory it does not own when the
surface it measures to has a line or a point cell: MEASURED, a sphere's two
collapsed pole facets crashed 8 of 20 runs, the same surface without them none.
"""
from __future__ import annotations


def facets_only(surface):
    """*surface* with only its polygons and strips, and their cell data.

    *surface* itself when it has nothing else, which is the usual case.
    """
    first = surface.GetNumberOfVerts() + surface.GetNumberOfLines()
    if not first:
        return surface
    from vtkmodules.vtkCommonDataModel import vtkPolyData

    kept = surface.GetNumberOfCells() - first
    output = vtkPolyData()
    output.SetPoints(surface.GetPoints())
    output.SetPolys(surface.GetPolys())
    output.SetStrips(surface.GetStrips())
    output.GetPointData().ShallowCopy(surface.GetPointData())
    output.GetFieldData().ShallowCopy(surface.GetFieldData())
    # The cells of a vtkPolyData stand as points, lines, polygons, strips.
    output.GetCellData().CopyAllocate(surface.GetCellData(), kept)
    output.GetCellData().CopyData(surface.GetCellData(), 0, kept, first)
    return output


def distance_to(surface):
    """A ``vtkImplicitPolyDataDistance`` to the facets of *surface*."""
    from vtkmodules.vtkFiltersCore import vtkImplicitPolyDataDistance

    distance = vtkImplicitPolyDataDistance()
    distance.SetInput(facets_only(surface))
    return distance
