"""Plan 58 (GL): the base grid's lines on slices through it, in the viewport.

``GridSlices`` draws what ``core.mesh.grid_lines`` works out, one actor for
each slice, among the model so that the model hides the lines behind it. Each
slice has a round handle, in its axis's colour, that moves it
(``rendering.zone_handles``).

Lines that would stand closer than :data:`LEAST_PIXELS` on screen are left
out, so a dense grid stays lines and not a grey patch; zooming in brings them
back. ``thinned`` says when that changes.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QObject, QTimer, Signal

from foammesh.core.mesh import grid_lines
from foammesh.core.mesh.zone_guides import Guide, Handle
from foammesh.rendering.zone_handles import ZoneHandles
from foammesh.support.weak_slot import weak_slot

#: Two lines nearer than this on screen are drawn as one.
LEAST_PIXELS = 5.0
OPACITY = 0.45
#: Of three slices, which stand one behind the other.
OPACITY_OF_THREE = 0.28


def handle_guide(shape, corner, values: dict) -> Guide:
    """One handle for each slice of *values* (``{'x': metres}``).

    It stands on the slice at *corner* (x, y, z), beside the model, where no
    handle of the fine zone is.
    """
    bounds = shape.bounds
    handles = []
    for name, at in values.items():
        axis = grid_lines.AXES.index(name)
        point = [min(max(corner[i], bounds[2 * i]), bounds[2 * i + 1])
                 for i in range(3)]
        point[axis] = at
        handles.append(Handle(
            name, f'Grid lines at {name.upper()}', tuple(point),
            tuple(1.0 if i == axis else 0.0 for i in range(3)), {name: 1.0},
            bounds[2 * axis] - at, bounds[2 * axis + 1] - at))
    return Guide((), tuple(handles))


class GridSlices(QObject):
    """The slices on show. Without a viewport it still holds its numbers."""

    #: A slice is being pulled: ``{axis: metres}`` of all of them.
    moving = Signal(dict)
    #: The pull ended: ``{axis: metres}`` of the one that moved.
    placed = Signal(dict)
    #: Whether lines are left out at this zoom.
    thinned = Signal(bool)

    def __init__(self, view, parent=None):
        super().__init__(parent)
        self._view = view
        self._shape = None
        self._at: dict = {}
        self._corner = (0.0, 0.0, 0.0)
        self._actors: dict = {}
        self._observer = None
        self._spacing = 0.0
        self._is_thinned = False
        self._handles: ZoneHandles | None = None
        self._closed = False
        renderer = self.renderer()
        if renderer is not None:
            self._observer = renderer.AddObserver(
                'StartEvent', self._before_render)

    # -- state ---------------------------------------------------------------- #

    def renderer(self):
        found = getattr(self._view, 'renderer', None)
        return found() if callable(found) else None

    def handles(self) -> ZoneHandles | None:
        return self._handles

    def actors(self) -> dict:
        return dict(self._actors)

    def positions(self) -> dict:
        return dict(self._at)

    def isThinned(self) -> bool:
        return self._is_thinned

    def show(self, shape, at: dict, corner) -> None:
        """Draw *shape* on the slices of *at*, ``{'x': metres, ...}``."""
        if self._closed:
            return
        if (shape is self._shape and at == self._at
                and tuple(corner) == self._corner):
            return
        self._shape, self._at = shape, dict(at)
        self._corner = tuple(corner)
        self._draw()
        self._place_handles()
        self._refresh()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        renderer = self.renderer()
        if renderer is not None:
            if self._observer is not None:
                renderer.RemoveObserver(self._observer)
            for actor in self._actors.values():
                renderer.RemoveActor(actor)
        self._observer, self._actors = None, {}
        if self._handles is not None:
            self._handles.close()
            self._handles = None
        self._refresh()

    def _refresh(self) -> None:
        refresh = getattr(self._view, 'refresh', None)
        if callable(refresh):
            refresh()

    # -- the handles ------------------------------------------------------------ #

    def _place_handles(self) -> None:
        shape, corner = self._shape, self._corner

        def build(values):
            return handle_guide(shape, corner, values)

        if self._handles is not None and (
                set(self._handles.values()) != set(self._at)):
            self._handles.close()
            self._handles = None
        if self._handles is None:
            self._handles = ZoneHandles(self._view, build, self._at, self)
            self._handles.moving.connect(self._moved)
            self._handles.placed.connect(self.placed)
        else:
            self._handles.setValues(self._at, build)

    def _moved(self, values: dict) -> None:
        self._at = dict(values)
        self._draw()
        self.moving.emit(dict(values))

    # -- the lines ---------------------------------------------------------------- #

    def wanted_spacing(self) -> float:
        """The least distance between two lines at this zoom, in metres: a
        whole power of two of the smallest cell, so that the lines left do
        not change with every turn of the wheel."""
        renderer = self.renderer()
        if renderer is None or self._shape is None:
            return 0.0
        camera = renderer.GetActiveCamera()
        height = max(1, renderer.GetSize()[1])
        if camera.GetParallelProjection():
            span = 2.0 * camera.GetParallelScale()
        else:
            span = 2.0 * camera.GetDistance() * math.tan(
                math.radians(camera.GetViewAngle()) / 2.0)
        least = LEAST_PIXELS * span / height
        smallest = self._shape.smallest
        if not math.isfinite(least) or least <= smallest:
            return 0.0
        return smallest * 2 ** math.ceil(math.log2(least / smallest) - 1e-9)

    def _before_render(self, *_args) -> None:
        if self._closed or self._shape is None or not self._at:
            return
        spacing = self.wanted_spacing()
        if spacing != self._spacing:
            self._draw(spacing)
        self._keep_in_view()

    def _keep_in_view(self) -> None:
        """The far field is larger than what the camera is fitted to; take
        the slices into its clipping range without moving it."""
        renderer = self.renderer()
        camera = renderer.GetActiveCamera()
        position = camera.GetPosition()
        ahead = camera.GetDirectionOfProjection()
        bounds = self._shape.bounds
        depths = [sum((bounds[2 * i + (corner >> i & 1)] - position[i])
                      * ahead[i] for i in range(3)) for corner in range(8)]
        near, far = camera.GetClippingRange()
        deepest = max(depths) * 1.001
        nearest = max(min(depths) * 0.999, deepest * 1e-3)
        if deepest > 0 and (deepest > far or nearest < near):
            camera.SetClippingRange(min(near, nearest), max(far, deepest))

    def _draw(self, spacing: float | None = None) -> None:
        renderer = self.renderer()
        if renderer is None or self._shape is None:
            return
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper
        from foammesh.rendering.seed_gizmo import _textColour
        from foammesh.view.theming.vtk_theme import rgb

        self._spacing = self.wanted_spacing() if spacing is None else spacing
        for name in [name for name in self._actors if name not in self._at]:
            renderer.RemoveActor(self._actors.pop(name))
        for name, at in self._at.items():
            actor = self._actors.get(name)
            if actor is None:
                actor = self._actors[name] = vtkActor()
                actor.SetMapper(vtkPolyDataMapper())
                actor.SetObjectName(f'gridSlices:{name}')
                actor.PickableOff()
                # Zoom to fit is for the model.
                actor.UseBoundsOff()
                prop = actor.GetProperty()
                prop.SetLighting(False)
                prop.SetLineWidth(1.0)
                prop.SetColor(*rgb(_textColour()))
                renderer.AddActor(actor)
            actor.GetProperty().SetOpacity(
                OPACITY if len(self._at) == 1 else OPACITY_OF_THREE)
            actor.GetMapper().SetInputData(line_data(grid_lines.lines(
                self._shape, grid_lines.AXES.index(name), at,
                self._spacing)))
        if (self._spacing > 0) != self._is_thinned:
            self._is_thinned = self._spacing > 0
            # Said after the render this may be called from.
            QTimer.singleShot(0, self, weak_slot(self._say_thinned))

    def _say_thinned(self) -> None:
        if not self._closed:
            self.thinned.emit(self._is_thinned)


def line_data(lines):
    """*lines* (an array of ``(line, end, xyz)``) as VTK line cells."""
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    points = vtkPoints()
    points.SetData(numpy_to_vtk(
        np.ascontiguousarray(lines.reshape(-1, 3)), deep=True))
    count = len(lines)
    cells = vtkCellArray()
    cells.SetData(
        numpy_to_vtkIdTypeArray(np.arange(0, 2 * count + 1, 2,
                                          dtype=np.int64), deep=True),
        numpy_to_vtkIdTypeArray(np.arange(2 * count, dtype=np.int64),
                                deep=True))
    data = vtkPolyData()
    data.SetPoints(points)
    data.SetLines(cells)
    return data


__all__ = ['GridSlices', 'LEAST_PIXELS', 'handle_guide', 'line_data']
