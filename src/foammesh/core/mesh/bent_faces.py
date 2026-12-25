#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Faces that are bent in, drawn with their notch.

DP-8665. The renderer fills a face with triangles from its first corner to all
others. That is right when the first corner sees the whole face, and paints
over the notch of a bent-in face when it does not. A face says the same from
whichever corner its list begins, so the list of such a face is made to begin
at the corner that sees most of it: no triangle more, and the face, its number,
its edges and its data stay what they are.
"""
from __future__ import annotations

import numpy as np

#: The share of a face painted beside it that is worth turning the face for.
#: A face of a mesh is seldom flat, and a warped one is off by a little less.
LEAST = 1e-3
#: Faces looked at in one go, to hold little memory.
_AT_ONCE = 200_000


def _beside(corners, start: int):
    """How much a fan from the corner *start* paints beside each face, as a
    share of the face. *corners* is ``(faces, corners, 3)``."""
    fan = np.roll(corners, -start, axis=1)
    arms = fan[:, 1:] - fan[:, :1]
    a, b = arms[:, :-1], arms[:, 1:]
    size = np.stack([
        a[..., 1] * b[..., 2] - a[..., 2] * b[..., 1],
        a[..., 2] * b[..., 0] - a[..., 0] * b[..., 2],
        a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]], axis=-1)
    whole = size.sum(axis=1)
    square = (whole * whole).sum(axis=1)
    along = np.einsum('ijk,ik->ij', size, whole)
    # What is turned the other way is painted twice, and once beside the face.
    away = -2.0 * np.minimum(along, 0.0).sum(axis=1)
    return np.divide(away, square, out=np.zeros(len(corners)),
                     where=square > 0.0)


def turned(points, connectivity, offsets):
    """The *connectivity* with the bent-in faces turned, or None when no face
    has to be; *offsets* has one more than there are faces."""
    sizes = np.diff(offsets)
    made = None
    for size in np.unique(sizes):
        if size < 4:
            continue
        faces = np.flatnonzero(sizes == size)
        for first in range(0, len(faces), _AT_ONCE):
            some = offsets[faces[first:first + _AT_ONCE]]
            at = some[:, None] + np.arange(size)
            now = _beside(points[connectivity[at]], 0)
            bent = np.flatnonzero(now > LEAST)
            if not len(bent):
                continue
            nodes = connectivity[at[bent]]
            corners = points[nodes].astype(np.float64)
            ways = np.stack([_beside(corners, start)
                             for start in range(size)], axis=1)
            best = ways.argmin(axis=1)
            better = ways[np.arange(len(best)), best] < ways[:, 0]
            if not better.any():
                continue
            if made is None:
                made = np.array(connectivity)
            order = (best[better, None] + np.arange(size)) % size
            made[at[bent[better]]] = np.take_along_axis(
                nodes[better], order, axis=1)
    return made


def turn(surface) -> bool:
    """Make the bent-in faces of the polydata *surface* begin at the corner
    they are filled right from. Whether any was turned."""
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray, vtk_to_numpy)
    from vtkmodules.vtkCommonDataModel import vtkCellArray

    polys = surface.GetPolys() if surface is not None else None
    if polys is None or polys.GetNumberOfConnectivityIds() \
            <= 3 * polys.GetNumberOfCells():
        return False
    connectivity = vtk_to_numpy(polys.GetConnectivityArray())
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    made = turned(vtk_to_numpy(surface.GetPoints().GetData()), connectivity,
                  offsets)
    if made is None:
        return False
    hold = numpy_to_vtkIdTypeArray if made.dtype == np.int64 else numpy_to_vtk
    cells = vtkCellArray()
    cells.SetData(polys.GetOffsetsArray(), hold(made, deep=True))
    surface.SetPolys(cells)
    return True


def filled_right(surface):
    """*surface*, made to be filled right: turned, and cut into triangles when
    a face of it is bent so that none of its corners sees the whole of it (a
    U, which a mesh does not have but a CAD program may write)."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    turn(surface)
    polys = surface.GetPolys()
    if polys is None or polys.GetMaxCellSize() < 5:
        return surface
    points = vtk_to_numpy(surface.GetPoints().GetData())
    connectivity = vtk_to_numpy(polys.GetConnectivityArray())
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    sizes = np.diff(offsets)
    for size in np.unique(sizes[sizes > 4]):
        at = offsets[:-1][sizes == size][:, None] + np.arange(size)
        if (_beside(points[connectivity[at]].astype(np.float64), 0)
                > LEAST).any():
            cut = vtkTriangleFilter()
            cut.SetInputData(surface)
            cut.Update()
            return cut.GetOutput()
    return surface
