#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Which labels at places of the model are drawn: those a person can see.

DP-8748. A label at a world point was drawn whatever hid it: numbers of the far
side stood on the opaque near side, and a point behind the camera had its label
mirrored into the picture. DP-8765. Every label of a mesh went to VTK, which
holds a text for each: a million cells took all memory of the computer.

Before the labels of a frame are drawn, and after the model of that frame is,
:class:`LabelSight` reads the depth of the picture and gives each label actor
the labels that are in the picture, in front of the camera, not behind an
opaque face, and with room to be read. The labels left out for want of room
appear on zooming in. A see-through face and a wireframe hide nothing.

A magnified picture and a drawing take what the label actors hold, so they
show the labels of the window.
"""
from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)

#: The most labels one actor draws. MEASURED on ERE-5: VTK takes 14 ms a frame
#: for 300, 34 ms for 1000 and 128 ms for 3000 while the view turns.
MOST = 600
#: Depth given to a label beside its own size, in pixels of its place.
NEAR_ENOUGH = 2.0


class Sight:
    """The camera of a renderer: where points are drawn, and how far off."""

    def __init__(self, renderer, size=None):
        camera = renderer.GetActiveCamera()
        self.width, self.height = (int(v) for v in (
            size or renderer.GetSize()))
        aspect = self.width / max(self.height, 1)
        matrix = camera.GetCompositeProjectionTransformMatrix(aspect, -1, 1)
        self.matrix = np.array([[matrix.GetElement(i, j) for j in range(4)]
                                for i in range(4)])
        self.place = np.array(camera.GetPosition())
        self.toward = np.array(camera.GetDirectionOfProjection())
        self.near, self.far = camera.GetClippingRange()
        self.flat = bool(camera.GetParallelProjection())
        self._reach = (
            2.0 * camera.GetParallelScale() if self.flat else
            2.0 * np.tan(np.radians(camera.GetViewAngle()) / 2.0)) / (
                self.width if camera.GetUseHorizontalViewAngle()
                and not self.flat else max(self.height, 1))

    def away(self, points) -> np.ndarray:
        """How far each point is ahead of the camera (negative: behind)."""
        return points @ self.toward - self.place @ self.toward

    def ahead(self, away) -> np.ndarray:
        """Which of these distances are in front of the camera."""
        return away > (self.near if self.flat else 1e-6 * abs(self.far))

    def pixel(self, away):
        """The size in the model of a pixel at this distance."""
        return self._reach * (1.0 if self.flat else away)

    def distances(self, depth) -> np.ndarray:
        """The distance of what a depth picture shows, inf where nothing is;
        of a pixel and those up to two beside it the farthest: the lines of
        a mesh are drawn a little nearer than its faces."""
        depth = np.asarray(depth, dtype=np.float32)
        for axis in (0, 1, 0, 1):
            grown = depth.copy()
            one, two = [slice(None)] * 2, [slice(None)] * 2
            one[axis], two[axis] = slice(1, None), slice(None, -1)
            one, two = tuple(one), tuple(two)
            np.maximum(grown[one], depth[two], out=grown[one])
            np.maximum(grown[two], depth[one], out=grown[two])
            depth = grown
        near, far = np.float32(self.near), np.float32(self.far)
        with np.errstate(divide='ignore'):
            found = (near + depth * (far - near) if self.flat
                     else near * far / (far - depth * (far - near)))
        found[depth >= 1.0] = np.inf
        return found


def behind_camera(renderer) -> list:
    """The visible texts tied to a point of the model that is behind the
    camera. VTK draws them, mirrored, over what is in front of it."""
    found, sight = [], None
    props = renderer.GetViewProps()
    every = props.NewIterator()
    while not every.IsDoneWithTraversal():
        prop = every.GetCurrentObject()
        every.GoToNextItem()
        if not prop.IsA('vtkTextActor') or not prop.GetVisibility():
            continue
        place = prop.GetPositionCoordinate()
        place = place.GetReferenceCoordinate() or place
        if place.GetCoordinateSystemAsString() != 'World':
            continue
        sight = sight or Sight(renderer)
        if not sight.ahead(sight.away(np.array(place.GetValue()))):
            found.append(prop)
    return found


def hide_behind_camera(renderer) -> None:
    """Leave the :func:`behind_camera` texts out of every frame."""
    hidden = []

    def start(*_args):
        hidden[:] = behind_camera(renderer)
        for prop in hidden:
            prop.VisibilityOff()

    def end(*_args):
        for prop in hidden:
            prop.VisibilityOn()
        hidden.clear()

    # After what lays the labels out, and shown again before anything asks.
    renderer.AddObserver('StartEvent', start, -2.0)
    renderer.AddObserver('EndEvent', end, 2.0)


class Places:
    """Points of the model, held so that each frame can look at millions."""

    def __init__(self, where, extent=None):
        where = np.asarray(where, dtype=float).reshape(-1, 3)
        self.count = len(where)
        self.middle = (0.5 * (where.min(axis=0) + where.max(axis=0))
                       if len(where) else np.zeros(3))
        self.columns = (where - self.middle).T.astype(np.float32, order='C')
        self.extent = (None if extent is None else np.asarray(extent)
                       .T.astype(np.float32, order='C'))


def seen(sight: Sight, places: Places, distances=None) -> tuple:
    """``(rows, pixels)`` of the places that can be seen.

    The *extent* of the places is half the size of what each label names: a
    label in the middle of a cell is seen with the near side of the cell."""
    project = sight.matrix[[0, 1, 3]]
    ahead = np.append(sight.toward, -sight.toward @ sight.place)[None]
    rows4 = np.concatenate([project, ahead])
    turn = rows4[:, :3].astype(np.float32)
    shift = (rows4[:, 3] + rows4[:, :3] @ places.middle).astype(
        np.float32)[:, None]
    half = np.array([[sight.width], [sight.height]], dtype=np.float32) / 2
    slant = np.abs(sight.toward).astype(np.float32)
    nearest = np.float32(sight.near if sight.flat
                         else 1e-6 * abs(sight.far))
    found, pixels = [], []
    # A part at a time: it stays in the cache of the processor, 5 times
    # as quick at a million points.
    for start in range(0, places.count, 1 << 15):
        part = slice(start, start + (1 << 15))
        across, up, scale, away = turn @ places.columns[:, part] + shift
        rows = np.flatnonzero((away > nearest) & (np.abs(across) < scale)
                              & (np.abs(up) < scale))
        if not len(rows):
            continue
        away, scale = away[rows], scale[rows]
        x = (across[rows] / scale + 1) * half[0]
        y = (up[rows] / scale + 1) * half[1]
        if distances is not None:
            room = np.float32(sight.pixel(1.0) * NEAR_ENOUGH) * (
                1 if sight.flat else away)
            if places.extent is not None:
                room = room + slant @ places.extent[:, part][:, rows]
            free = away - room <= distances[
                np.minimum(y.astype(np.int64), sight.height - 1),
                np.minimum(x.astype(np.int64), sight.width - 1)]
            rows, x, y = rows[free], x[free], y[free]
        found.append(rows + start)
        pixels.append(np.stack([x, y], axis=1))
    if not found:
        return np.zeros(0, dtype=np.int64), np.zeros((0, 2))
    return np.concatenate(found), np.concatenate(pixels).astype(float)


def kept_by(centre, planes, half=None) -> np.ndarray:
    """Which places a section by *planes* ``(normal, d)`` leaves: those on the
    side of every normal, or with *half* sizes those any plane passes."""
    keep = np.full(len(centre), half is None or not planes)
    for normal, d in planes:
        away = centre @ normal + d
        if half is None:
            keep &= away >= 0.0
        else:
            keep |= np.abs(away) <= half @ np.abs(normal)
    return keep


#: Less of a cell than this share of its size is a rounding, not a part.
_NOTHING = 1e-4


def on_the_cut(arrays, centres, cells, planes) -> tuple:
    """DP-8774. Those of *cells* the planes ``(normal, d)`` leave less than
    half of, and where the label of each is: on the cut, before the middle
    that is cut away. Of a cell that only touches a plane nothing is left."""
    away = np.stack([centres[cells] @ normal + d for normal, d in planes])
    out = (away < 0.0).any(axis=0)
    cells, away = cells[out], away[:, out]
    nothing = cells[:0], np.zeros((0, 3))
    if not len(cells):
        return nothing
    first, count = arrays.offsets[cells], arrays.sizes()[cells]
    begin = np.cumsum(count) - count
    nodes = arrays.connectivity[
        np.arange(count.sum()) + np.repeat(first - begin, count)]
    points = arrays.points[nodes]
    beyond = np.stack([points @ normal + d for normal, d in planes])
    # a node counts as left only with some of the cell before it
    size = (np.maximum.reduceat(beyond, begin, axis=1)
            - np.minimum.reduceat(beyond, begin, axis=1))
    beyond -= np.repeat(_NOTHING * size, count, axis=1)
    left = (beyond > 0.0).all(axis=0)
    many = np.add.reduceat(left, begin, dtype=int)
    inside = np.add.reduceat(np.where(left[:, None], points, 0.0), begin)
    inside /= np.maximum(many, 1)[:, None]
    found = many > 0
    if len(planes) > 1:
        _between(points, beyond, begin, count, inside, found)
    cells, away, inside = cells[found], away[:, found], inside[found]
    if not len(cells):
        return nothing
    # from the middle to a place that is left, as far as the last plane
    share = np.zeros(len(cells))
    for (normal, d), here in zip(planes, away):
        there = inside @ normal + d
        behind = here < 0.0
        share[behind] = np.maximum(
            share[behind], here[behind] / (here - there)[behind])
    start = centres[cells]
    return cells, start + share[:, None] * (inside - start)


def _between(points, beyond, begin, count, inside, found) -> None:
    """A place in each cell not *found*, of which several planes leave a
    part without a corner: the middle of what they leave of the lines from
    corner to corner."""
    for size in np.unique(count[~found]):
        rows = np.flatnonzero(~found & (count == size))
        one, two = np.triu_indices(size, 1)
        for part in np.array_split(rows, len(rows) * len(one) // 1000000 + 1):
            at = begin[part][:, None]
            low = np.zeros((len(part), len(one)))
            high = np.ones_like(low)
            for away in beyond:
                a, b = away[at + one], away[at + two]
                with np.errstate(divide='ignore', invalid='ignore'):
                    meets = a / (a - b)
                low = np.where(a < 0, np.where(
                    b < 0, 2.0, np.maximum(low, meets)), low)
                high = np.where((b < 0) & (a >= 0),
                                np.minimum(high, meets), high)
            on = high > low
            middle = 0.5 * (low + high)[..., None]
            place = np.where(on[..., None], (1 - middle) * points[at + one]
                             + middle * points[at + two], 0.0)
            inside[part] = place.sum(axis=1) / np.maximum(
                on.sum(axis=1), 1)[:, None]
            found[part] = on.any(axis=1)


def readable(xy, box, picture, most: int = MOST) -> np.ndarray:
    """Which of the labels at pixels *xy* are drawn, each *box* ``(w, h)``.

    One label stands in each cell of a grid no finer than *box* and *most*
    allow, the first in the list, and none runs into an earlier one."""
    if not len(xy):
        return np.zeros(0, dtype=np.int64)
    wide, high = (max(float(v), 1.0) for v in box)
    grow = max(1.0, np.sqrt(
        picture[0] * picture[1] / (wide * high) / max(most, 1)))
    step = np.array([wide * grow, high * grow])
    if (np.ceil(np.asarray(picture) / step)).prod() > most:
        step *= np.sqrt(np.ceil(np.asarray(picture) / step).prod() / most)
    grid = (xy / step).astype(np.int64)
    columns = int(picture[0] / step[0]) + 1
    cell = grid[:, 1] * columns + grid[:, 0]
    first = np.full(int(cell.max()) + 1, -1, dtype=np.int64)
    first[cell[::-1]] = np.arange(len(cell))[::-1]
    chosen = np.sort(first[first >= 0])[:most]
    at = xy[chosen]
    meets = ((np.abs(at[:, None, 0] - at[None, :, 0]) < wide)
             & (np.abs(at[:, None, 1] - at[None, :, 1]) < high))
    free = np.ones(len(chosen), dtype=bool)
    for row in range(len(chosen)):
        if free[row]:
            free[row + 1:] &= ~meets[row, row + 1:]
    return chosen[free]


def share(sets, picture, most: int = MOST) -> list:
    """DP-8783. Which labels of each kind are drawn, when several kinds are
    in one picture: *sets* has ``(xy, box)`` for each. No label runs into one
    of another kind, and the kind with the fewest drawn is next, so that none
    has all the room; what one does not need is left to the others."""
    chosen, left = [None] * len(sets), most
    order = sorted(range(len(sets)), key=lambda n: len(sets[n][0]))
    for turn, kind in enumerate(order):
        xy, box = sets[kind]
        chosen[kind] = readable(xy, box, picture,
                                max(left // (len(sets) - turn), 1))
        left -= len(chosen[kind])
    if len(sets) < 2:
        return chosen
    waiting = [(one, sets[kind][0][one]) for kind, one in enumerate(chosen)]
    half = np.array([box for _xy, box in sets], dtype=float) / 2
    drawn = [[] for _ in sets]
    while any(len(rows) for rows, _at in waiting):
        kind = min((n for n in order if len(waiting[n][0])),
                   key=lambda n: len(drawn[n]))
        rows, at = waiting[kind]
        here = at[0]
        drawn[kind].append(rows[0])
        waiting[kind] = rows[1:], at[1:]
        for other, (rows, at) in enumerate(waiting):
            if other != kind:                 # its own are clear already
                free = (np.abs(at - here) >= half[other] + half[kind]).any(
                    axis=1)
                waiting[other] = rows[free], at[free]
    return [np.array(one, dtype=np.int64) for one in drawn]


def _held(where, texts):
    """The labels as VTK takes them: points with a ``gmshLabel`` column."""
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints, vtkStringArray
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    data, points, verts = vtkPolyData(), vtkPoints(), vtkCellArray()
    points.SetData(numpy_to_vtk(np.ascontiguousarray(where, dtype=float)
                                .reshape(-1, 3), deep=True))
    data.SetPoints(points)
    verts.SetData(numpy_to_vtkIdTypeArray(
        np.arange(len(where) + 1, dtype=np.int64), deep=True),
        numpy_to_vtkIdTypeArray(np.arange(len(where), dtype=np.int64),
                                deep=True))
    data.SetVerts(verts)
    if isinstance(texts, np.ndarray) and texts.dtype.kind in 'iu':
        # numbers go to VTK as one array (the mapper formats them)
        labels = numpy_to_vtk(np.ascontiguousarray(texts, dtype=np.int64),
                              deep=True)
    else:
        labels = vtkStringArray()
        for text in texts:
            labels.InsertNextValue(str(text))
    labels.SetName('gmshLabel')
    data.GetPointData().AddArray(labels)
    return data


class Labels:
    """The labels of one actor: all there are, and those that are drawn."""

    def __init__(self, where, texts, *, extent=None, font_size=11,
                 colour=(1.0, 1.0, 1.0)):
        """*texts* ``(rows)`` answers the texts of these rows: only of what
        is drawn is a text ever made."""
        from vtkmodules.vtkRenderingCore import vtkActor2D
        from vtkmodules.vtkRenderingLabel import vtkLabeledDataMapper

        self.where = np.asarray(where, dtype=float).reshape(-1, 3)
        self.texts, self.places = texts, Places(self.where, extent)
        self.rows = self._allowed = None
        #: How many can be seen, and how many of them are drawn.
        self.in_sight = self.drawn = 0
        mapper = self._mapper = vtkLabeledDataMapper()
        mapper.SetLabelModeToLabelFieldData()
        mapper.SetFieldDataName('gmshLabel')
        prop = mapper.GetLabelTextProperty()
        prop.SetFontSize(font_size)
        prop.SetColor(*colour)
        prop.SetBackgroundColor(0.1, 0.12, 0.15)
        prop.SetBackgroundOpacity(0.7)
        prop.SetJustificationToCentered()
        self.actor = vtkActor2D()
        self.actor.SetMapper(mapper)
        self._letters = max(len(str(text)) for text in texts(
            np.unique(np.linspace(0, len(self.where) - 1, 200).astype(int)))) \
            if len(self.where) else 1
        # Until a picture is drawn nothing is known of what is seen.
        self.allow(None)

    def __len__(self) -> int:
        return len(self.where)

    def allow(self, keep) -> None:
        """Leave out the labels a cut of the model takes away: *keep* has a
        yes or no for each, ``None`` allows all."""
        self._allowed = keep
        self.give((np.arange(len(self.where)) if keep is None
                   else np.flatnonzero(keep))[:MOST])

    def give(self, rows) -> bool:
        """Draw the labels *rows*; whether they are others than before."""
        rows = np.asarray(rows, dtype=np.int64)
        if self.rows is not None and np.array_equal(rows, self.rows):
            return False
        self.rows = rows
        self._mapper.SetInputData(_held(self.where[rows], self.texts(rows)))
        return True

    def look(self, sight: Sight, distances) -> tuple:
        """``(rows, pixels, box)`` of the labels that can be seen."""
        size = self._mapper.GetLabelTextProperty().GetFontSize()
        rows, xy = seen(sight, self.places, distances)
        if self._allowed is not None:
            free = self._allowed[rows]
            rows, xy = rows[free], xy[free]
        return rows, xy, (0.62 * size * self._letters + 4, 1.35 * size)


class LabelSight:
    """Gives the label actors of one view their labels, picture by picture.

    ``prop`` goes into the renderer before the label actors: it draws nothing,
    and VTK asks it for its input after the model of a frame is drawn."""

    def __init__(self, view, told=None):
        from vtkmodules.vtkCommonDataModel import vtkPolyData
        from vtkmodules.vtkFiltersCore import vtkAppendPolyData
        from vtkmodules.vtkRenderingCore import (
            vtkActor2D, vtkPolyDataMapper2D)

        self._view, self._told = view, told
        self.sets: list = []
        self._observed = None
        self._ask = vtkAppendPolyData()
        self._ask.AddInputData(vtkPolyData())
        self._ask.AddObserver('StartEvent', lambda *_: self._look())
        mapper = vtkPolyDataMapper2D()
        mapper.SetInputConnection(self._ask.GetOutputPort())
        self.prop = vtkActor2D()
        self.prop.SetMapper(mapper)
        self.prop.SetObjectName('labelSight')
        self.prop.PickableOff()

    def start(self) -> None:
        getter = getattr(self._view, 'renderer', None)
        renderer = getter() if callable(getter) else None
        if self._observed is None and hasattr(renderer, 'GetActiveCamera'):
            self._observed = renderer, renderer.AddObserver(
                'StartEvent', lambda *_: self._ask.Modified())

    def stop(self) -> None:
        if self._observed is not None:
            self._observed[0].RemoveObserver(self._observed[1])
        self._observed, self.sets = None, []
        if self._told is not None:
            self._told()

    def left_out(self) -> tuple | None:
        """``(drawn, in sight)`` when there is no room for every label that
        can be seen, else ``None``."""
        shown = [one for one in self.sets if one.actor.GetVisibility()]
        drawn = sum(one.drawn for one in shown)
        in_sight = sum(one.in_sight for one in shown)
        return (drawn, in_sight) if drawn < in_sight else None

    def _look(self) -> None:
        from foammesh.rendering import label_pass

        if self._observed is None or label_pass.capturing():
            return                          # a picture has the window's labels
        renderer = self._observed[0]
        shown = [one for one in self.sets if one.actor.GetVisibility()]
        if not shown:
            return
        try:
            sight = Sight(renderer)
            distances = sight.distances(depth_picture(renderer))
            found = [one.look(sight, distances) for one in shown]
            given = share([(xy, box) for _rows, xy, box in found],
                          (sight.width, sight.height))
            for one, (rows, _xy, _box), chosen in zip(shown, found, given):
                one.in_sight, one.drawn = len(rows), len(chosen)
                if one.give(rows[chosen]):
                    # The labels of this frame were built before the model
                    # was drawn.
                    one.actor.GetMapper().RenderOpaqueGeometry(
                        renderer, one.actor)
            if self._told is not None:
                self._told()
        except Exception:                                     # noqa: BLE001
            logger.exception('the labels were not laid out')


def depth_picture(renderer) -> np.ndarray:
    """The depth of what the frame has drawn, the lowest row first."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkFloatArray

    window = renderer.GetRenderWindow()
    (left, low), (width, height) = renderer.GetOrigin(), renderer.GetSize()
    held = vtkFloatArray()
    window.GetZbufferData(left, low, left + width - 1, low + height - 1, held)
    return vtk_to_numpy(held).reshape(height, width)
