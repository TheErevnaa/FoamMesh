"""Ghost prisms for the layer stacks (Plan 41 GN10, M-21).

A preview, not the mesh: the surface of a patch is offset along its vertex
normals to each layer boundary of the patch's stack, so the user sees how deep
the stack reaches and whether it will meet the next one before a run.

A surface carries no inside (DP-8085), so the side the layers grow on is
asked of the bodies of the model (:class:`ModelBodies`), by the rules of the
run: it asks the solid, or how deep the shells lie in each other.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping

import numpy as np


def vertex_normals(points, triangles):
    """Unit area-weighted normal of every vertex."""
    p = np.asarray(points, float)
    t = np.asarray(triangles, int).reshape(-1, 3)
    n = np.zeros_like(p)
    face = np.cross(p[t[:, 1]] - p[t[:, 0]], p[t[:, 2]] - p[t[:, 0]])
    for k in range(3):
        np.add.at(n, t[:, k], face)
    length = np.linalg.norm(n, axis=1)
    length[length == 0] = 1.0
    return n / length[:, None]


def offset_shells(points, triangles, depths):
    """One offset copy of the surface per depth (metres, positive inward).

    The normals of the triangles face out of the cells, as
    :meth:`ModelBodies.facing_out` leaves them.  Returns
    ``[(depth, points)]``; the triangles are the input's.
    """
    p = np.asarray(points, float)
    normals = -vertex_normals(p, triangles)
    return [(float(d), p + normals * float(d)) for d in depths]


# -- DP-8085: the side of a wall its cells are on -------------------------- #

#: Where in a triangle a line is sent through the wall (barycentric), never
#: in the middle, where it would leave through an edge of a mirrored model.
_PLACES = ((.41, .33, .26), (.21, .47, .32), (.29, .16, .55),
           (.55, .27, .18), (.17, .24, .59))


def _joined(polydatas):
    """The triangles of *polydatas* as one surface, equal points merged."""
    from vtkmodules.vtkFiltersCore import (
        vtkAppendPolyData, vtkCleanPolyData, vtkTriangleFilter)

    append = vtkAppendPolyData()
    for polydata in polydatas:
        append.AddInputData(polydata)
    triangles = vtkTriangleFilter()
    triangles.SetInputConnection(append.GetOutputPort())
    triangles.PassVertsOff()
    triangles.PassLinesOff()
    clean = vtkCleanPolyData()
    clean.SetInputConnection(triangles.GetOutputPort())
    clean.SetTolerance(0.)
    clean.Update()
    return clean.GetOutput()


def _arrays(polydata):
    from vtkmodules.util.numpy_support import vtk_to_numpy

    return (vtk_to_numpy(polydata.GetPoints().GetData()).astype(float),
            vtk_to_numpy(polydata.GetPolys().GetData())
            .reshape(-1, 4)[:, 1:].astype(int))


class _Shell:
    """The surface of one body, asked where a line goes through it.

    The locator only gathers the triangles near the line.  Its own
    ``IntersectWithLine`` lost a flat wall on the border of its box, by the
    rounding of the points (31 of 300 plain boxes), and with a tolerance it
    returned one wall twice.
    """

    def __init__(self, polydata):
        from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

        self._points, self._triangles = _arrays(polydata)
        self.low, self.high = self._points.min(0), self._points.max(0)
        self._locator = vtkStaticCellLocator()
        self._locator.SetDataSet(polydata)
        self._locator.BuildLocator()

    def _near(self, point, direction, slack):
        """The triangles near the line, in boxes strung along it."""
        from vtkmodules.vtkCommonCore import vtkIdList

        middle = (self.low + self.high) / 2 - point
        at = float(middle @ direction)
        half = float(np.linalg.norm(self.high - self.low)) / 2 + slack
        ends = point + (np.linspace(at - half, at + half, 25)[:, None]
                        * direction)
        found, cells = set(), vtkIdList()
        for one, two in zip(ends, ends[1:]):
            low = np.minimum(one, two) - slack
            high = np.maximum(one, two) + slack
            if (high < self.low).any() or (low > self.high).any():
                continue
            self._locator.FindCellsWithinBounds(
                np.stack((low, high), 1).ravel().tolist(), cells)
            found.update(cells.GetId(i) for i in range(cells.GetNumberOfIds()))
        return self._triangles[sorted(found)]

    def crossings(self, point, direction, slack):
        """How far along the line each triangle it goes through lies."""
        corners = self._points[self._near(point, direction, slack)] - point
        across = np.eye(3)[np.argmin(np.abs(direction))]
        across = np.cross(direction, across)
        across /= np.linalg.norm(across)
        # Seen along the line, which is the origin of (u, v).  Term by term:
        # a corner two triangles share must come out the same in both.
        u, v, along = (sum(corners[..., k] * axis[k] for k in range(3))
                       for axis in (across, np.cross(direction, across),
                                    direction))
        inside = np.zeros(len(corners), bool)
        for a, b in ((0, 1), (1, 2), (2, 0)):
            # Each edge from its lower end, so that two triangles give one
            # answer and a line through their edge goes through one of them.
            up = v[:, a] <= v[:, b]
            u1, u2 = np.where(up, (u[:, a], u[:, b]), (u[:, b], u[:, a]))
            v1, v2 = np.where(up, (v[:, a], v[:, b]), (v[:, b], v[:, a]))
            inside ^= (v1 <= 0) & (v2 > 0) & (u1 * v2 > u2 * v1)
        u, v, along = u[inside], v[inside], along[inside]
        parts = [u[:, a] * v[:, b] - u[:, b] * v[:, a]
                 for a, b in ((1, 2), (2, 0), (0, 1))]
        whole = sum(parts)
        flat = whole == 0
        return np.where(flat, along.mean(1), sum(
            part * along[:, k] for k, part in enumerate(parts))
            / np.where(flat, 1., whole))


class ModelBodies:
    """The bodies of a model, asked which side of a wall holds its cells.

    *bodies* is ``{name: [polydata of each surface that bounds it]}``, the
    surfaces of a hole in it among them.  A body inside another one is a
    hole in it, as in the run; one named in *left_out* is not meshed.  With
    *outside* the cells are around the bodies (a generated farfield).
    """

    def __init__(self, bodies: Mapping, *, left_out: Collection[str] = (),
                 outside: bool = False):
        self._left_out, self._outside = set(left_out), bool(outside)
        self._shells = {}
        for name, surfaces in bodies.items():
            joined = _joined(surfaces)
            if joined.GetNumberOfPolys():
                self._shells[name] = _Shell(joined)
        #: What counts as on the wall: a millionth of the model, and no less
        #: than its 32-bit points are rounded by where they lie.
        self._skin = 0.
        if self._shells:
            low = np.min([each.low for each in self._shells.values()], axis=0)
            high = np.max([each.high for each in self._shells.values()], axis=0)
            self._skin = max(
                1e-6 * float(np.linalg.norm(high - low)),
                2. * float(np.finfo(np.float32).eps)
                * float(np.abs([low, high]).max()))

    def _around(self, point, direction) -> tuple[set, set]:
        """The bodies just ahead of *point* and just behind it."""
        ahead, behind = set(), set()
        for name, shell in self._shells.items():
            along = shell.crossings(point, direction, self._skin)
            for side, count in ((ahead, np.sum(along > self._skin)),
                                (behind, np.sum(along < -self._skin))):
                if count % 2:
                    side.add(name)
        return ahead, behind

    def _meshed(self, holders: set) -> bool:
        if self._outside:
            return not holders
        return len(holders) % 2 == 1 and not holders & self._left_out

    def _side(self, point, direction, growing) -> int:
        """1 where the cells are ahead, -1 behind, 0 where nothing says."""
        ahead, behind = self._around(point, direction)
        here, there = self._meshed(ahead), self._meshed(behind)
        if here and there:
            # A wall two bodies share: the layer is for the one whose other
            # walls grow layers, and the run grows none for two such bodies.
            here, there = bool(ahead & growing), bool(behind & growing)
        return int(here) - int(there)

    def facing_out(self, polydata, growing: Collection[str] = ()):
        """``(points, triangles)`` of a wall, its normals out of the cells.

        *growing* names the bodies whose own walls grow layers.  A part of
        the wall with no cells on one side only is left out; ``None`` where
        that is all of it.
        """
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkFiltersCore import (
            vtkPolyDataConnectivityFilter, vtkPolyDataNormals)

        turned = vtkPolyDataNormals()
        turned.SetInputData(_joined([polydata]))
        turned.ConsistencyOn()
        turned.SplittingOff()
        turned.ComputePointNormalsOff()
        turned.ComputeCellNormalsOn()     # with neither on it turns nothing
        parts = vtkPolyDataConnectivityFilter()
        parts.SetInputConnection(turned.GetOutputPort())
        parts.SetExtractionModeToAllRegions()
        parts.ColorRegionsOn()
        parts.Update()
        wall = parts.GetOutput()
        if not wall.GetNumberOfPolys() or not self._shells:
            return None
        points, triangles = _arrays(wall)
        part_of = vtk_to_numpy(
            wall.GetPointData().GetArray('RegionId'))[triangles[:, 0]]
        a, b, c = (points[triangles[:, k]] for k in range(3))
        normals = np.cross(b - a, c - a)
        sizes = np.linalg.norm(normals, axis=1)
        growing, kept = set(growing), []
        for part in np.unique(part_of):
            own = np.flatnonzero(part_of == part)
            largest = own[np.argsort(-sizes[own], kind='stable')]
            largest = largest[sizes[largest] > 0][:len(_PLACES)]
            if not len(largest):
                continue
            votes = 0
            for number, place in enumerate(_PLACES):
                cell = largest[number % len(largest)]
                # A little off the normal, not to run along an edge.
                direction = normals[cell] / sizes[cell]
                edge = b[cell] - a[cell]
                direction = direction + .083 * edge / np.linalg.norm(edge)
                votes += self._side(
                    np.dot(place, points[triangles[cell]]),
                    direction / np.linalg.norm(direction), growing)
            if 2 * abs(votes) > len(_PLACES):
                kept.append(triangles[own][:, ::-1] if votes > 0
                            else triangles[own])
        return (points, np.concatenate(kept)) if kept else None


def stack_depths(stack) -> list:
    """Positive depth of every layer boundary of one derived stack."""
    return [abs(float(v)) for v in stack.get('cumulativeHeights') or ()]


def reach(stack) -> float:
    depths = stack_depths(stack)
    return depths[-1] if depths else 0.0


# -- Plan 48 GM6: the layer table of an extrusion ------------------------------ #
#
# Gmsh's ``Layers{{n1, n2}, {h1, h2}}``: row k carries ``n_k`` layers up to the
# cumulative height ``h_k`` (a fraction of the whole extrusion, the last 1).
# The table is edited as rows, kept as text (``2@0.4, 3@1``) and sent as
# ``layer_counts`` and ``layer_heights``; ``sweep_preview`` (the session) says
# where the layer boundaries fall before anything is built.

import math

GRADINGS = (
    ('uniform', 'Uniform'),
    ('geometric', 'Geometric ratio'),
    ('first_height', 'First height and ratio'),
)

MAX_LAYERS = 1000


class LayerTableRefusal(ValueError):
    """The table cannot be sent; the message says what to fix."""


def parse_table(text) -> list:
    """``'2@0.4, 3@1'`` to ``[(2, 0.4), (3, 1.0)]``; blank is empty."""
    rows = []
    for part in str(text or '').replace(';', ',').split(','):
        part = part.strip()
        if not part:
            continue
        count, sep, height = part.partition('@')
        if not sep:
            raise LayerTableRefusal(
                '%r is not a layer row; write count@cumulative height, for '
                'example 2@0.4, 3@1' % part)
        try:
            rows.append((int(count), float(height)))
        except ValueError:
            raise LayerTableRefusal(
                '%r is not a layer row; the count is a whole number and the '
                'height a number' % part) from None
    validate(rows)
    return rows


def table_text(rows) -> str:
    return ', '.join('%d@%s' % (int(c), ('%.10g' % float(h)))
                     for c, h in rows)


def validate(rows) -> None:
    last = 0.0
    total = 0
    for count, height in rows:
        if int(count) < 1:
            raise LayerTableRefusal('every row needs at least one layer')
        if not last < float(height) <= 1.0 + 1e-9:
            raise LayerTableRefusal(
                'the cumulative heights must rise and stay at or below 1 '
                '(1 is the whole extrusion)')
        last = float(height)
        total += int(count)
    if rows and abs(last - 1.0) > 1e-9:
        raise LayerTableRefusal('the last cumulative height must be 1, the '
                                'whole extrusion')
    if total > MAX_LAYERS:
        raise LayerTableRefusal('%d layers is more than the %d the table '
                                'takes' % (total, MAX_LAYERS))


def counts_heights(rows) -> tuple:
    """The two lists ``session.build`` takes."""
    validate(rows)
    return [int(c) for c, _h in rows], [float(h) for _c, h in rows]


def grade(preset: str, layers: int, ratio: float = 1.0,
          first: float | None = None, total: float = 1.0) -> list:
    """A layer table from a grading preset.

    ``uniform``: *layers* equal layers (one row).  ``geometric``: *layers*
    layers, each *ratio* times thicker than the one before, filling the whole
    extrusion (one row per layer).  ``first_height``: the first layer is
    *first* thick (same unit as *total*), each next *ratio* times thicker,
    until *total* is reached (the last layer is cut to fit).
    """
    layers = int(layers)
    if preset == 'uniform':
        if layers < 1:
            raise LayerTableRefusal('give at least one layer')
        return [(layers, 1.0)]
    ratio = float(ratio)
    if ratio <= 0:
        raise LayerTableRefusal('the growth ratio must be greater than zero')
    if preset == 'geometric':
        if layers < 1:
            raise LayerTableRefusal('give at least one layer')
        if layers > MAX_LAYERS:
            raise LayerTableRefusal('%d layers is more than the %d the '
                                    'table takes' % (layers, MAX_LAYERS))
        weights = [ratio ** i for i in range(layers)]
        whole = sum(weights)
        rows, running = [], 0.0
        for i, w in enumerate(weights):
            running += w / whole
            rows.append((1, 1.0 if i == layers - 1 else running))
        return rows
    if preset == 'first_height':
        total = float(total)
        if first is None or float(first) <= 0 or total <= 0:
            raise LayerTableRefusal('give a first height and a total '
                                    'thickness greater than zero')
        if float(first) >= total:
            raise LayerTableRefusal('the first height must be smaller than '
                                    'the total thickness')
        rows, running, thick = [], 0.0, float(first)
        while running < total * (1 - 1e-9):
            running = running + thick
            # a sliver left over joins this layer instead of being a layer
            if total - running < 0.5 * thick * ratio:
                running = total
            rows.append((1, min(1.0, running / total)))
            thick *= ratio
            if len(rows) > MAX_LAYERS:
                raise LayerTableRefusal(
                    'more than %d layers are needed to reach the total '
                    'thickness; raise the ratio' % MAX_LAYERS)
        rows[-1] = (1, 1.0)
        return rows
    raise LayerTableRefusal('the grading must be one of %s'
                            % ', '.join(g for g, _t in GRADINGS))


def layer_fractions(rows) -> list:
    """The cumulative position (0..1) of every layer boundary, in order."""
    out, last = [], 0.0
    for count, height in rows:
        for i in range(1, int(count) + 1):
            out.append(last + (float(height) - last) * i / int(count))
        last = float(height)
    return out


def thicknesses(rows, total: float = 1.0) -> list:
    """The thickness of every layer for an extrusion of length *total*."""
    marks = [0.0] + layer_fractions(rows)
    return [(b - a) * float(total) for a, b in zip(marks, marks[1:])]


def summary(rows, total: float = 1.0) -> dict:
    """What the table editor shows next to the rows."""
    thick = thicknesses(rows, total)
    if not thick:
        return {'layers': 0, 'first': 0.0, 'last': 0.0, 'growth': 1.0}
    return {'layers': len(thick), 'first': thick[0], 'last': thick[-1],
            'growth': (thick[-1] / thick[0]) if thick[0] else math.inf}


def preview_segments(preview: dict) -> list:
    """Line segments for the viewport from a ``sweep_preview`` answer: the
    arrow (or the axis), and a short tick across the sweep at every layer
    boundary of every picked entity.  ``[[p0, p1], ...]``."""
    segments = []
    arrow = preview.get('arrow')
    if arrow:
        o, v = arrow['origin'], arrow['vector']
        segments.append([list(o), [o[i] + v[i] for i in range(3)]])
    axis = preview.get('axis')
    if axis:
        p, d = axis['point'], axis['direction']
        segments.append([[p[i] - d[i] for i in range(3)],
                         [p[i] + d[i] for i in range(3)]])
    for entity in preview.get('entities', ()):
        previous = entity['origin']
        for layer in entity['layers']:
            segments.append([list(previous), list(layer['point'])])
            previous = layer['point']
    return segments
