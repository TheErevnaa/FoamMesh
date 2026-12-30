"""The side of the outer domain being set, lit in the 3-D view.

While a row of the Outer domain window has the focus, its side is filled in
the accent colour, with an arrow from the model to the side and a label with
its distance, its name and its type. The radius, the length, the axis and the
centre of a sphere or a cylinder are shown the same way.

The fill is part of the scene. The outline, the arrow and the label are in a
layer over it, so a side behind the model is seen through the model.
"""
from __future__ import annotations

import math

import numpy as np

from foammesh.rendering import label_pass
from foammesh.rendering.domain_box_actor import WALLS, _accent, corners
from foammesh.rendering.farfield_actor import labelActor
from foammesh.rendering.measure import length_text

FILL_OPACITY = 0.30
OUTLINE_WIDTH = 4.0
ARROW_WIDTH = 3.0
#: Half the length of an arrow head, as a share of the outer domain.
HEAD = 0.022
#: The layer the drawing handles use too.
_LAYER = 1

SIDES = tuple(str(name) for name, _corners in WALLS)
DIMENSIONS = ('radius', 'length', 'axis', 'centre')


def _limits(primitive):
    from foammesh.core.mesh.snappy_farfield import primitive_bounds

    return primitive_bounds(primitive)


def side_quad(primitive, side: str) -> list:
    """The four corners of *side* of a box."""
    points = corners(_limits(primitive))
    return [points[index] for index in dict(WALLS)[side]]


def side_gap(primitive, model, side: str) -> tuple:
    """``(start, end, distance)``: from the model to *side*, straight."""
    axis, high = 'xyz'.index(side[0]), side.endswith('Max')
    start = [(model[at] + model[at + 3]) / 2.0 for at in range(3)]
    end = list(start)
    start[axis] = float(model[axis + 3 * high])
    end[axis] = float(_limits(primitive)[2 * axis + high])
    return tuple(start), tuple(end), abs(end[axis] - start[axis])


def on_the_model(primitive, distance: float) -> bool:
    limits = _limits(primitive)
    size = max(limits[2 * at + 1] - limits[2 * at] for at in range(3))
    return distance <= 1e-9 * size


def side_text(primitive, model, side: str, name: str = '',
              kind: str = '') -> str:
    """``X min 3.000 m, inflow, inlet``."""
    from foammesh.core.mesh.farfield_spec import primitives

    title = primitives().side_title(side)
    distance = side_gap(primitive, model, side)[2]
    first = (f'{title} on the model' if on_the_model(primitive, distance)
             else f'{title} {length_text(distance)}')
    return ', '.join(part for part in (first, name, kind) if part)


def _ring(centre, axis, radius: float, pieces: int = 96) -> list:
    axis = np.asarray(axis, dtype=float)
    axis = axis / np.linalg.norm(axis)
    across = np.cross(axis, np.eye(3)[int(np.argmin(np.abs(axis)))])
    across /= np.linalg.norm(across)
    up = np.cross(axis, across)
    angle = np.linspace(0.0, 2.0 * math.pi, pieces + 1)
    return [tuple(point) for point in (
        np.asarray(centre, dtype=float) + radius * (
            np.outer(np.cos(angle), across) + np.outer(np.sin(angle), up)))]


def _ends(primitive) -> tuple:
    base = np.asarray(primitive['base'], dtype=float)
    top = base + (np.asarray(primitive['axis'], dtype=float)
                  * float(primitive['length']))
    return tuple(base), tuple(top)


def highlight(primitive, model, key: str, name: str = '',
              kind: str = '') -> dict:
    """What to draw for *key*, a side of a box or a dimension of a round one.

    ``fill``: the corners of the side, or empty; ``lines``: each a list of
    points; ``arrow``: ``(from, to)`` or ``None``; ``text`` and ``at``, its
    place. Empty where *primitive* has no such side or dimension.
    """
    if key in SIDES:
        if primitive['shape'] != 'box':
            return {}
        quad = side_quad(primitive, key)
        start, end, distance = side_gap(primitive, model, key)
        lies_on = on_the_model(primitive, distance)
        return {'fill': quad, 'lines': [quad + quad[:1]],
                'arrow': None if lies_on else (start, end),
                'text': side_text(primitive, model, key, name, kind),
                # A side on the model has its name in the middle already.
                'at': tuple(np.mean([*quad, *quad[:2] * 2] if lies_on
                                    else (start, end), axis=0))}
    if key not in DIMENSIONS or primitive['shape'] == 'box':
        return {}
    centre = tuple(float(value) for value in primitive['centre'])
    radius = float(primitive['radius'])
    found = {'fill': [], 'lines': [], 'arrow': None, 'at': centre}
    if key == 'centre':
        reach = 0.25 * radius
        for at in range(3):
            step = np.eye(3)[at] * reach
            found['lines'].append([tuple(np.subtract(centre, step)),
                                   tuple(np.add(centre, step))])
        found['text'] = 'Centre'
        return found
    cylinder = primitive['shape'] == 'cylinder'
    if key == 'radius':
        axis = primitive['axis'] if cylinder else (0.0, 0.0, 1.0)
        ring = _ring(centre, axis, radius)
        found.update(lines=[ring], arrow=(centre, ring[0]),
                     text=f'Radius {length_text(radius)}',
                     at=tuple(np.mean((centre, ring[0]), axis=0)))
        return found
    if not cylinder:
        return {}
    base, top = _ends(primitive)
    found.update(
        lines=[_ring(end, primitive['axis'], radius) for end in (base, top)],
        arrow=(base, top),
        text=('Axis' if key == 'axis' else
              f'Length {length_text(float(primitive["length"]))}'))
    return found


# -- the actors --------------------------------------------------------------- #

def _polyData(cells, *, faces: bool):
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    points, found = vtkPoints(), vtkCellArray()
    points.SetDataTypeToDouble()
    for cell in cells:
        found.InsertNextCell(len(cell), [
            points.InsertNextPoint(*(float(value) for value in point))
            for point in cell])
    data = vtkPolyData()
    data.SetPoints(points)
    (data.SetPolys if faces else data.SetLines)(found)
    return data


def _actor(data, name: str, colour, width: float = 1.0, opacity: float = 1.0):
    from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

    mapper = vtkPolyDataMapper()
    mapper.SetInputData(data)
    mapper.ScalarVisibilityOff()
    actor = vtkActor()
    actor.SetMapper(mapper)
    actor.SetObjectName(f'sideHighlight:{name}')
    actor.PickableOff()
    prop = actor.GetProperty()
    prop.SetColor(*colour)
    prop.SetOpacity(opacity)
    prop.SetLineWidth(width)
    prop.SetLighting(False)
    return actor


def _heads(start, end, size: float):
    """The two heads of the arrow as one surface; empty for a short one."""
    from vtkmodules.vtkFiltersCore import vtkAppendPolyData
    from vtkmodules.vtkFiltersSources import vtkConeSource

    way = np.subtract(end, start)
    length = float(np.linalg.norm(way))
    size = min(size, length / 5.0)
    way = way / length
    both = vtkAppendPolyData()
    for tip, turn in ((end, 1.0), (start, -1.0)):
        cone = vtkConeSource()
        cone.SetCenter(*(np.asarray(tip) - turn * way * size))
        cone.SetDirection(*(turn * way))
        cone.SetHeight(2.0 * size)
        cone.SetRadius(0.6 * size)
        cone.SetResolution(20)
        cone.Update()
        both.AddInputData(cone.GetOutput())
    both.Update()
    return both.GetOutput()


def highlightActors(primitive, model, key: str, name: str = '',
                    kind: str = '') -> tuple[list, list]:
    """``(in the scene, over the scene)`` for :func:`highlight`."""
    from foammesh.view.theming.vtk_theme import rgb

    found = highlight(primitive, model, key, name, kind)
    if not found:
        return [], []
    accent = _accent()
    colour = rgb(accent)
    scene = ([_actor(_polyData([found['fill']], faces=True), 'fill', colour,
                     opacity=FILL_OPACITY)] if found['fill'] else [])
    over = [_actor(_polyData(found['lines'], faces=False), 'outline', colour,
                   OUTLINE_WIDTH)]
    if found['arrow'] is not None:
        limits = _limits(primitive)
        size = HEAD * max(limits[2 * at + 1] - limits[2 * at]
                          for at in range(3))
        over += [_actor(_polyData([found['arrow']], faces=False), 'arrow',
                        colour, ARROW_WIDTH),
                 _actor(_heads(*found['arrow'], size), 'heads', colour)]
    over.append(labelActor(found['text'], found['at'], accent,
                           'sideHighlight:label'))
    return scene, over


class SideHighlight:
    """The lit side in one view; ``show`` replaces it, ``clear`` takes it out."""

    def __init__(self, view):
        self._view = view
        self._scene: list = []
        self._layer = self._window = self._observer = None

    def actors(self) -> list:
        over = []
        if self._layer is not None:
            props = self._layer.GetViewProps()
            over = [props.GetItemAsObject(at)
                    for at in range(props.GetNumberOfItems())]
        return [*self._scene, *over]

    def _main(self):
        renderer = getattr(self._view, 'renderer', None)
        return renderer() if callable(renderer) else renderer

    def _overlay(self):
        main = self._main()
        window = main.GetRenderWindow() if main is not None else None
        if window is None:
            return None
        if self._layer is None:
            from vtkmodules.vtkRenderingCore import vtkCamera, vtkRenderer

            layer = vtkRenderer()
            layer.SetLayer(_LAYER)
            layer.InteractiveOff()
            layer.SetActiveCamera(vtkCamera())
            layer.SetPreserveDepthBuffer(False)
            if window.GetNumberOfLayers() < _LAYER + 1:
                window.SetNumberOfLayers(_LAYER + 1)
            window.AddRenderer(layer)
            self._observer = layer.AddObserver('StartEvent', self._sync)
            self._layer, self._window = layer, window
        return self._layer

    def _sync(self, *_args) -> None:
        main = self._main()
        if (main is None or self._layer is None
                or label_pass.capturing()):       # a tile of a picture
            return
        self._layer.GetActiveCamera().DeepCopy(main.GetActiveCamera())
        self._layer.ResetCameraClippingRange()

    def show(self, primitive, model, key: str, name: str = '',
             kind: str = '') -> None:
        self._empty()
        scene, over = highlightActors(primitive, model, key, name, kind)
        layer = self._overlay() if over else None
        if layer is None:
            self.clear()
            return
        for actor in scene:
            self._view.addActor(actor)
        self._scene = scene
        for actor in over:
            layer.AddViewProp(actor)
        self._view.refresh()

    def _empty(self) -> None:
        for actor in self._scene:
            self._view.removeActor(actor)
        self._scene = []
        if self._layer is not None:
            self._layer.RemoveAllViewProps()

    def clear(self) -> None:
        if self._layer is None and not self._scene:
            return
        self._empty()
        if self._layer is not None:
            self._layer.RemoveObserver(self._observer)
            self._window.RemoveRenderer(self._layer)
        self._layer = self._window = self._observer = None
        self._view.refresh()


__all__ = ['DIMENSIONS', 'SIDES', 'SideHighlight', 'highlight',
           'highlightActors', 'side_text']
