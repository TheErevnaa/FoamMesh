"""The outline of a see-through surface, quick enough to follow the camera.

DP-8433. ``vtkPolyDataSilhouette`` works the whole outline out again at every
move of the camera: 110 ms a frame for the 300,000 triangles the spaces of a
model may have together. Here the edges and the plane of every face are put
down once, and a move only asks which faces look at the camera.

The outline is the same: every edge between a face that looks at the camera
and one that does not, and every edge that has one face only.
"""
from __future__ import annotations

import weakref

import numpy as np


class QuickSilhouette:
    """The lines of *polyData* as *camera* sees it, in `output()`.

    `follow(False)` stops working them out, while nothing of it is shown.
    """

    def __init__(self, polyData, camera):
        from vtkmodules.vtkCommonDataModel import vtkPolyData

        self._input, self._camera = polyData, camera
        self._out = vtkPolyData()
        self._edges = None                     # built when first shown
        self._seen_from = None
        self._following = False
        me = weakref.ref(self)

        def moved(*_args):
            self = me()
            if self is not None:
                self._update()

        self._stop = weakref.finalize(
            self, camera.RemoveObserver,
            camera.AddObserver('ModifiedEvent', moved))

    def output(self):
        return self._out

    def follow(self, on: bool) -> None:
        self._following = bool(on)
        self._update()

    def _build(self) -> None:
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkFiltersCore import vtkTriangleFilter

        # Strips and faces of more corners are cut; triangles pass as they are.
        cut = vtkTriangleFilter()
        cut.SetInputData(self._input)
        cut.PassVertsOff()
        cut.PassLinesOff()
        cut.Update()
        data = cut.GetOutput()
        self._out.SetPoints(data.GetPoints())
        self._normals = np.empty((0, 3))
        self._offsets = np.empty(0)
        self._edges = np.empty((0, 2), np.int64)
        self._beside = np.empty((0, 2), np.int64)
        self._always = self._edges
        if not data.GetNumberOfPolys():
            return
        points = vtk_to_numpy(data.GetPoints().GetData()).astype(float)
        faces = vtk_to_numpy(
            data.GetPolys().GetConnectivityArray()).reshape(-1, 3)
        a, b, c = (points[faces[:, at]] for at in range(3))
        self._normals = np.cross(b - a, c - a)
        self._offsets = np.einsum('ij,ij->i', self._normals, a)

        ends = np.concatenate((faces[:, [0, 1]], faces[:, [1, 2]],
                               faces[:, [2, 0]])).astype(np.int64)
        ends.sort(axis=1)
        owner = np.tile(np.arange(len(faces)), 3)
        key = ends[:, 0] * len(points) + ends[:, 1]
        order = np.argsort(key, kind='stable')
        key, ends, owner = key[order], ends[order], owner[order]
        same = key[1:] == key[:-1]
        self._edges = ends[:-1][same]
        self._beside = np.stack((owner[:-1][same], owner[1:][same]), axis=1)
        alone = ~np.r_[False, same] & ~np.r_[same, False]
        self._always = ends[alone]

    def _update(self) -> None:
        if not self._following:
            return
        from vtkmodules.util.numpy_support import numpy_to_vtkIdTypeArray
        from vtkmodules.vtkCommonDataModel import vtkCellArray

        place = self._camera.GetPosition()
        if place == self._seen_from:
            return
        self._seen_from = place
        if self._edges is None:
            self._build()
        looks = self._normals @ np.array(place) > self._offsets
        turned = looks[self._beside[:, 0]] != looks[self._beside[:, 1]]
        lines = np.concatenate((self._edges[turned], self._always))
        cells = vtkCellArray()
        cells.SetData(2, numpy_to_vtkIdTypeArray(
            lines.ravel().astype(np.int64), deep=1))
        self._out.SetLines(cells)
        self._out.Modified()
