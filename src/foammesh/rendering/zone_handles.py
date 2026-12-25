"""A fine zone in the viewport, set by pulling its sides.

Plan 58 (GB4, FZ3). Draws the guide ``core.mesh.zone_guides`` makes of a form's
numbers -- a box, two planes, a ball, a tube -- with a round handle for each
number that has a place. Pulling one changes the number as it would be typed.

It shares the seed handle's ways (``seed_gizmo``): an overlay renderer so the
model never hides it, interactor observers that run before the camera style, a
press that is taken only on a handle, moves held to one a frame, and Esc to put
a pull back.
"""
from __future__ import annotations

import math

from PySide6.QtCore import QObject, QTimer, Signal

from foammesh.core import display_unit
from foammesh.core.mesh.zone_guides import Guide
from foammesh.core.quantities import places_for
from foammesh.rendering import label_pass
from foammesh.rendering.pick_alone import drawing_only
from foammesh.rendering.seed_gizmo import (
    _LAYER, _PRIORITY, _READOUT_OFFSET, _READOUT_SIZE, _dot,
    _sub, _textColour, axisColours)

#: The size of a handle on screen, at any zoom: its radius.
HANDLE_PIXELS = 8.0
#: What is added to it for the press, so a small ball is easy to hit.
_HOVER_SCALE = 1.5
_LINE_WIDTH = 2.0
_FALLBACK_ACCENT = '#3f8ae0'


def along(origin, axis, rayOrigin, rayDirection):
    """How far along unit *axis* from *origin* the mouse ray passes closest.

    ``None`` when the two run side by side, where no answer is stable.
    """
    offset = _sub(origin, rayOrigin)
    b = _dot(axis, rayDirection)
    dd = _dot(rayDirection, rayDirection)
    denominator = dd - b * b
    if denominator <= 1e-3 * max(dd, 1e-300):
        return None
    return (b * _dot(rayDirection, offset)
            - dd * _dot(axis, offset)) / denominator


def zone_size(guide: Guide, handle) -> float:
    """How large the zone is along *handle*, in metres; 0 when it has no size.

    DP-7248. What the numbers of a pull are rounded to. A zone that is flat
    that way (a plane without a height) is measured across instead, and slices
    without lines of their own by how far they may travel.
    """
    ends = [end for segment in guide.segments for end in segment]
    if not ends:
        room = handle.high - handle.low
        return room if math.isfinite(room) else 0.0
    along_it = [_dot(end, handle.axis) for end in ends]
    size = max(along_it) - min(along_it)
    across = max(max(part) - min(part) for part in zip(*ends))
    return size if size > 1e-6 * across else across


class ZoneHandles(QObject):
    """The zone of one form. Without a viewport it still holds its numbers."""

    #: A pull ended: ``{number: value}`` of the numbers it changed.
    placed = Signal(dict)
    #: A pull goes on: every number as it stands now.
    moving = Signal(dict)

    def __init__(self, view, build, values, parent=None):
        super().__init__(parent)
        self._view = view
        self._build_guide = build
        self._values = dict(values)
        self._guide = build(self._values)
        self._renderer = self._window = self._picker = None
        self._lines = self._readout = None
        self._balls: dict = {}
        self._observers: list = []
        self._closed = False
        self._hovered = None
        self._grabbed = None                      # the Handle as it was taken
        self._start = None                        # (values, grab distance)
        self._size = 0.0                          # of the zone, as taken
        self._pending = self._hover = None
        self._frame = QTimer(self)
        self._frame.setSingleShot(True)
        self._frame.setInterval(0)
        self._frame.timeout.connect(self._applyFrame)
        self._build()

    # -- building ------------------------------------------------------------- #

    def _of_view(self, name):
        found = getattr(self._view, name, None)
        return found() if callable(found) else None

    def _build(self) -> None:
        main = self._of_view('renderer')
        window = main.GetRenderWindow() if main is not None else None
        if window is None:
            return
        from vtkmodules.vtkRenderingCore import (
            vtkActor, vtkCamera, vtkPolyDataMapper, vtkPropPicker,
            vtkRenderer, vtkTextActor)
        from foammesh.rendering.domain_box_actor import _accent
        from foammesh.view.theming.vtk_theme import rgb

        overlay = vtkRenderer()
        overlay.SetLayer(_LAYER)
        overlay.InteractiveOff()
        overlay.SetActiveCamera(vtkCamera())
        overlay.SetPreserveDepthBuffer(False)
        if window.GetNumberOfLayers() < _LAYER + 1:
            window.SetNumberOfLayers(_LAYER + 1)
        window.AddRenderer(overlay)
        self._renderer, self._window = overlay, window
        self._accent = rgb(_accent() or _FALLBACK_ACCENT)

        self._lines = vtkActor()
        self._lines.SetMapper(vtkPolyDataMapper())
        self._lines.SetObjectName('zoneHandles:lines')
        self._lines.PickableOff()
        prop = self._lines.GetProperty()
        prop.SetColor(*self._accent)
        prop.SetLineWidth(_LINE_WIDTH)
        prop.SetLighting(False)
        overlay.AddActor(self._lines)

        self._readout = vtkTextActor()
        self._readout.SetObjectName('zoneHandles:readout')
        text = self._readout.GetTextProperty()
        text.SetFontSize(_READOUT_SIZE)
        text.SetColor(*rgb(_textColour()))
        text.ShadowOn()
        self._readout.PickableOff()
        self._readout.VisibilityOff()
        overlay.AddViewProp(self._readout)

        self._picker = vtkPropPicker()
        self._picker.PickFromListOn()
        self._observers.append((overlay, overlay.AddObserver(
            'StartEvent', self._beforeRender)))
        interactor = self._of_view('interactor')
        if interactor is not None and hasattr(interactor, 'AddObserver'):
            for event, callback in (
                    ('LeftButtonPressEvent', self._pressed),
                    ('MouseMoveEvent', self._moved),
                    ('LeftButtonReleaseEvent', self._released),
                    ('KeyPressEvent', self._keyPressed)):
                self._observers.append((interactor, interactor.AddObserver(
                    event, callback, _PRIORITY)))
        self._draw()

    def _colour(self, handle) -> tuple:
        """An axis's own colour on that axis, the accent on any other."""
        from foammesh.view.theming.vtk_theme import rgb

        for index, colour in enumerate(axisColours()):
            if handle.key != 'radius' and abs(abs(handle.axis[index]) - 1) < 1e-6:
                return rgb(colour)
        return self._accent

    def _draw(self) -> None:
        """Put the guide's lines and handles into the overlay."""
        if self._renderer is None:
            return
        from vtkmodules.vtkCommonCore import vtkPoints
        from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData
        from vtkmodules.vtkFiltersSources import vtkSphereSource
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

        points, cells = vtkPoints(), vtkCellArray()
        points.SetDataTypeToDouble()
        for ends in self._guide.segments:
            cells.InsertNextCell(
                2, [points.InsertNextPoint(*end) for end in ends])
        data = vtkPolyData()
        data.SetPoints(points)
        data.SetLines(cells)
        self._lines.GetMapper().SetInputData(data)
        wanted = {handle.key: handle for handle in self._guide.handles}
        for key in [key for key in self._balls if key not in wanted]:
            self._renderer.RemoveActor(self._balls.pop(key))
        for key, handle in wanted.items():
            actor = self._balls.get(key)
            if actor is None:
                source = vtkSphereSource()
                source.SetThetaResolution(20)
                source.SetPhiResolution(20)
                source.SetRadius(1.0)
                source.Update()
                mapper = vtkPolyDataMapper()
                mapper.SetInputData(source.GetOutput())
                actor = self._balls[key] = vtkActor()
                actor.SetMapper(mapper)
                actor.SetObjectName(f'zoneHandles:{key}')
                actor.GetProperty().SetAmbient(0.35)
                actor.GetProperty().SetDiffuse(0.75)
                self._renderer.AddActor(actor)
            actor.GetProperty().SetColor(*self._colour(handle))
            actor.SetPosition(*handle.point)
        self._picker.InitializePickList()
        for actor in self._balls.values():
            self._picker.AddPickList(actor)

    def close(self) -> None:
        """Take the zone out of the viewport and let go of the interactor."""
        if self._closed:
            return
        self._closed = True
        self._frame.stop()
        for subject, tag in self._observers:
            try:
                subject.RemoveObserver(tag)
            except Exception:                                 # noqa: BLE001
                pass
        self._observers = []
        if self._window is not None:
            self._window.RemoveRenderer(self._renderer)
        self._renderer = self._window = self._picker = None
        self._lines = self._readout = self._grabbed = None
        self._balls = {}
        self._refresh()

    # -- state ------------------------------------------------------------------ #

    def values(self) -> dict:
        return dict(self._values)

    def guide(self) -> Guide:
        return self._guide

    def setValues(self, values, build=None) -> None:
        """Follow the form. A pull in progress is the mouse's, and stays."""
        if self._closed or self._grabbed is not None:
            return
        self._build_guide = build or self._build_guide
        self._values = dict(values)
        guide = self._build_guide(self._values)
        if guide != self._guide:
            self._guide = guide
            self._draw()
            self._refresh()

    def isDragging(self) -> bool:
        return self._grabbed is not None

    def actors(self) -> dict:
        return dict(self._balls)

    def renderer(self):
        return self._renderer

    def readoutText(self) -> str:
        if self._readout is None or not self._readout.GetVisibility():
            return ''
        return self._readout.GetInput() or ''

    def _refresh(self) -> None:
        refresh = getattr(self._view, 'refresh', None)
        if callable(refresh):
            refresh()

    # -- on screen ---------------------------------------------------------------- #

    def _syncCamera(self) -> None:
        main = self._of_view('renderer')
        if main is not None and self._renderer is not None:
            self._renderer.GetActiveCamera().DeepCopy(main.GetActiveCamera())

    def _worldPerPixel(self, point) -> float:
        camera = self._renderer.GetActiveCamera()
        height = max(1, self._renderer.GetSize()[1])
        if camera.GetParallelProjection():
            return 2.0 * camera.GetParallelScale() / height
        distance = abs(_dot(_sub(point, camera.GetPosition()),
                            camera.GetDirectionOfProjection()))
        return (2.0 * (distance or camera.GetDistance()) * math.tan(
            math.radians(camera.GetViewAngle()) / 2.0) / height)

    def _place(self) -> None:
        self._syncCamera()
        if label_pass.capturing():     # DP-8366: a tile of a picture
            return
        current = self._hovered if self._grabbed is None else self._grabbed.key
        for handle in self._guide.handles:
            actor = self._balls.get(handle.key)
            if actor is None:
                continue
            scale = HANDLE_PIXELS * self._worldPerPixel(handle.point)
            if handle.key == current:
                scale *= _HOVER_SCALE
            if math.isfinite(scale) and scale > 0:
                actor.SetScale(scale, scale, scale)

    def _beforeRender(self, *_args) -> None:
        if self._renderer is None:
            return
        self._place()
        self._renderer.ResetCameraClippingRange()

    def _ray(self, x, y) -> tuple:
        ends = []
        for depth in (0.0, 1.0):
            self._renderer.SetDisplayPoint(float(x), float(y), depth)
            self._renderer.DisplayToWorld()
            world = self._renderer.GetWorldPoint()
            ends.append(tuple(world[index] / world[3] for index in range(3)))
        return ends[0], _sub(ends[1], ends[0])

    def pick(self, x, y):
        """The key of the handle under a display pixel, or ``None``."""
        if self._renderer is None:
            return None
        self._place()
        with drawing_only(self._renderer):
            if not self._picker.Pick(float(x), float(y), 0.0, self._renderer):
                return None
        prop = self._picker.GetViewProp()
        return next((key for key, actor in self._balls.items()
                     if actor is prop), None)

    # -- the mouse ------------------------------------------------------------------ #

    def _takeEvent(self, interactor) -> None:
        """Stop the camera style from seeing this event."""
        for subject, tag in self._observers:
            command = (interactor.GetCommand(tag)
                       if subject is interactor else None)
            if command is not None:
                command.SetAbortFlag(1)

    def _pressed(self, interactor, _event) -> None:
        if self._renderer is None:
            return
        x, y = interactor.GetEventPosition()
        key = self.pick(x, y)
        if key is None:
            return
        self._takeEvent(interactor)
        handle = self._guide.handle(key)
        grab = along(handle.point, handle.axis, *self._ray(x, y))
        if grab is None:
            # It moves straight at the eye: turn the view to pull it.
            return
        self._grabbed, self._start = handle, (dict(self._values), grab)
        self._size = zone_size(self._guide, handle)
        self._say(x, y)
        self._refresh()

    def _moved(self, interactor, _event) -> None:
        if self._renderer is None:
            return
        position = interactor.GetEventPosition()
        if self._grabbed is None:
            self._hover = position
        else:
            self._takeEvent(interactor)
            self._pending = position
        if not self._frame.isActive():
            self._frame.start()

    def _released(self, interactor, _event) -> None:
        if self._grabbed is None:
            return
        self._takeEvent(interactor)
        self._applyFrame()
        handle, before = self._grabbed, self._start[0]
        self._letGo()
        changed = {name: self._values[name] for name in handle.rates
                   if self._values[name] != before[name]}
        self._refresh()
        if changed:
            self.placed.emit(changed)

    def _keyPressed(self, interactor, _event) -> None:
        if self._grabbed is None or interactor.GetKeySym() != 'Escape':
            return
        self._takeEvent(interactor)
        self.cancelDrag()

    def cancelDrag(self) -> None:
        """Put the zone back as it was before the pull in progress."""
        if self._grabbed is None:
            return
        before = self._start[0]
        self._letGo()
        self._values = before
        self._guide = self._build_guide(before)
        self._draw()
        self.moving.emit(dict(before))
        self._refresh()

    def _letGo(self) -> None:
        self._frame.stop()
        self._grabbed = self._start = self._pending = None
        if self._readout is not None:
            self._readout.VisibilityOff()

    def _applyFrame(self) -> None:
        if self._closed:
            return
        if self._grabbed is None:
            hover, self._hover = self._hover, None
            found = self.pick(*hover) if hover is not None else None
            if found != self._hovered:
                self._hovered = found
                self._refresh()
            return
        pending, self._pending = self._pending, None
        if pending is None:
            return
        self._syncCamera()
        handle = self._grabbed
        values, grab = self._start
        travel = along(handle.point, handle.axis, *self._ray(*pending))
        if travel is None:
            return
        moved = handle.moved(values, travel - grab)
        # What lands in the box is a number a person would have typed.
        # DP-7248. Five figures of the zone, not of the coordinate: at
        # x = 500 000 m those were steps of ten metres.
        self._values = {name: self._rounded(value) if name in handle.rates
                        else value for name, value in moved.items()}
        self._guide = self._build_guide(self._values)
        self._draw()
        self._say(*pending)
        self.moving.emit(dict(self._values))
        self._refresh()

    def _rounded(self, value: float) -> float:
        if self._size <= 0:
            return float(f'{value:.5g}')
        return round(value, places_for(self._size))

    def _say(self, x, y) -> None:
        # DP-7249. In the project's unit, to the figures the pull lands on.
        places = max(0, places_for(display_unit.to_display(self._size)))
        said = ', '.join(
            f'{display_unit.to_display(self._values[name]):z.{places}f}'
            for name in self._grabbed.rates)
        self._readout.SetInput(
            f'{self._grabbed.label}: {said} {display_unit.current()}')
        self._readout.SetDisplayPosition(int(x) + _READOUT_OFFSET[0],
                                         int(y) + _READOUT_OFFSET[1])
        self._readout.VisibilityOn()


def viewport():
    """The window's 3-D view, or ``None`` where there is no window."""
    from foammesh.app import app

    window = getattr(app, 'window', None)
    display = getattr(window, 'displayControl', None) if window else None
    view = getattr(display, 'view', None)
    return view() if callable(view) else None


class ZoneOfForm:
    """Keeps one form's zone in the viewport while the form is on screen.

    ``follow`` is called whenever the form changes; ``placed(key, value)`` types
    what the mouse set into the form, and ``moving(values)`` hears a pull as it
    goes on.
    """

    def __init__(self, place, moving=None):
        self._place = place
        self._moving = moving
        self._handles: ZoneHandles | None = None

    def handles(self) -> ZoneHandles | None:
        return self._handles

    def follow(self, shown: bool, build=None, values=None) -> None:
        if not shown:
            if self._handles is not None:
                self._handles.close()
                self._handles = None
            return
        if self._handles is not None:
            self._handles.setValues(values, build)
            return
        view = viewport()
        if view is None:
            return
        self._handles = ZoneHandles(view, build, values)
        self._handles.placed.connect(self._place)
        if self._moving is not None:
            self._handles.moving.connect(self._moving)
        refresh = getattr(view, 'refresh', None)
        if callable(refresh):
            refresh()


__all__ = ['HANDLE_PIXELS', 'ZoneHandles', 'ZoneOfForm', 'along', 'viewport']
