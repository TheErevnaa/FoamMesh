"""What a fine zone looks like in the viewport, and which numbers a mouse sets.

Plan 58. The base grid's fine zone and the seven Gmsh size patterns are places:
a box, a pair of planes, a ball, a tube. ``guide`` turns the numbers of one into
line segments to draw and handles to drag. A handle lies at a point, moves along
one direction, and says which numbers change and by how much for each metre it
travels, so the viewport needs to know nothing about boxes or patterns. Free of
Qt and VTK.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math

AXES = ('x', 'y', 'z')
INF = math.inf
#: Two sides of a zone never meet: this share of their distance is kept.
HANDLE_GAP = 1e-3
_CIRCLE = 48
#: The twelve edges of a box, corners numbered by bits (x, y, z).
_EDGES = ((0, 1), (2, 3), (4, 5), (6, 7), (0, 2), (1, 3), (4, 6), (5, 7),
          (0, 4), (1, 5), (2, 6), (3, 7))


@dataclass(frozen=True)
class Handle:
    """One thing to grab: where it is and what pulling it changes."""

    key: str
    label: str
    point: tuple
    axis: tuple
    #: ``{number: change per metre travelled}``.
    rates: dict = field(default_factory=dict)
    #: How far it may travel, against and along *axis*.
    low: float = -INF
    high: float = INF

    def moved(self, values: dict, travel: float) -> dict:
        """*values* after the handle travelled, held inside its limits."""
        travel = min(max(float(travel), self.low), self.high)
        return {**values, **{name: float(values[name]) + rate * travel
                             for name, rate in self.rates.items()}}


@dataclass(frozen=True)
class Guide:
    segments: tuple = ()
    handles: tuple = ()

    def handle(self, key: str) -> Handle | None:
        return next((item for item in self.handles if item.key == key), None)


def _unit(axis: int) -> tuple:
    return tuple(1.0 if index == axis else 0.0 for index in range(3))


def _along(point, direction, distance) -> tuple:
    return tuple(p + d * distance for p, d in zip(point, direction))


def _loop(points) -> list:
    points = list(points)
    return list(zip(points, points[1:] + points[:1]))


def _circle(centre, v, w, radius) -> list:
    return _loop(
        tuple(c + radius * (math.cos(a) * p + math.sin(a) * q)
              for c, p, q in zip(centre, v, w))
        for a in (2 * math.pi * step / _CIRCLE for step in range(_CIRCLE)))


def box(values: dict, low_keys, high_keys) -> Guide:
    """A box whose six sides are the six numbers named."""
    low = [float(values[key]) for key in low_keys]
    high = [float(values[key]) for key in high_keys]
    if not all(b > a for a, b in zip(low, high)):
        return Guide()
    corners = [tuple((high if index >> axis & 1 else low)[axis]
                     for axis in range(3)) for index in range(8)]
    middle = [(a + b) / 2 for a, b in zip(low, high)]
    handles = []
    for axis in range(3):
        room = (high[axis] - low[axis]) * (1 - HANDLE_GAP)
        for name, side, limits, key in (
                ('From', low, (-INF, room), low_keys[axis]),
                ('To', high, (-room, INF), high_keys[axis])):
            point = list(middle)
            point[axis] = side[axis]
            handles.append(Handle(
                key, f'{name} {AXES[axis].upper()}', tuple(point),
                _unit(axis), {key: 1.0}, *limits))
    return Guide(tuple((corners[a], corners[b]) for a, b in _EDGES),
                 tuple(handles))


def _frame_of(direction) -> tuple | None:
    """*direction* as a unit vector and two square to it, or ``None``."""
    from foammesh.core.gmsh.size_patterns import _frame

    length = math.sqrt(sum(item * item for item in direction))
    if length < 1e-12:
        return None
    u = tuple(item / length for item in direction)
    return (u, *_frame(u))


def _band(values, bounds) -> Guide:
    axis = str(getattr(values.get('band_axis'), 'value',
                       values.get('band_axis')) or 'x').lower()
    axis = AXES.index(axis) if axis in AXES else 0
    start, end = float(values['band_from']), float(values['band_to'])
    if end <= start:
        return Guide()
    others = [index for index in range(3) if index != axis]
    middle = [(bounds[2 * i] + bounds[2 * i + 1]) / 2 for i in range(3)]
    half = [max(bounds[2 * i + 1] - bounds[2 * i], 0) * 0.6
            or (end - start) / 2 for i in range(3)]
    segments = []
    rings = []
    for at in (start, end):
        ring = []
        for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
            corner = list(middle)
            corner[axis] = at
            corner[others[0]] += a * half[others[0]]
            corner[others[1]] += b * half[others[1]]
            ring.append(tuple(corner))
        rings.append(ring)
        segments += _loop(ring)
    segments += list(zip(*rings))
    room = (end - start) * (1 - HANDLE_GAP)
    handles = []
    for key, label, at, limits in (
            ('band_from', 'From', start, (-INF, room)),
            ('band_to', 'To', end, (-room, INF))):
        point = list(middle)
        point[axis] = at
        handles.append(Handle(key, label, tuple(point), _unit(axis),
                              {key: 1.0}, *limits))
    return Guide(tuple(segments), tuple(handles))


def _centre(values) -> tuple:
    return tuple(float(values[f'centre.{axis}']) for axis in AXES)


def _centre_rates(direction) -> dict:
    return {f'centre.{axis}': part for axis, part in zip(AXES, direction)
            if abs(part) > 1e-12}


def _plane(values, bounds) -> Guide:
    centre = _centre(values)
    frame = _frame_of([float(values[f'direction.{a}']) for a in AXES])
    if frame is None:
        return Guide()
    u, v, w = frame
    height = max(float(values.get('plane_height') or 0), 0.0)
    half = 0.6 * max(bounds[2 * i + 1] - bounds[2 * i] for i in range(3))
    half = half if half > 0 else max(height, 1.0)
    segments = []
    for offset in sorted({-height, 0.0, height}):
        middle = _along(centre, u, offset)
        segments += _loop(
            _along(_along(middle, v, a * half), w, b * half)
            for a, b in ((-1, -1), (1, -1), (1, 1), (-1, 1)))
    return Guide(tuple(segments), (
        Handle('centre', 'Plane', centre, u, _centre_rates(u)),
        Handle('plane_height', 'Height',
               _along(_along(centre, v, half), u, height), u,
               {'plane_height': 1.0}, low=-height)))


def _point(values, _bounds) -> Guide:
    centre, radius = _centre(values), float(values.get('radius') or 0)
    if radius <= 0:
        return Guide()
    x, y, z = (_unit(axis) for axis in range(3))
    segments = [*_circle(centre, x, y, radius), *_circle(centre, y, z, radius),
                *_circle(centre, z, x, radius)]
    return Guide(tuple(segments), (
        *(Handle(f'centre.{name}', f'Centre {name.upper()}',
                 _along(centre, axis, -radius), axis, _centre_rates(axis))
          for name, axis in zip(AXES, (x, y, z))),
        Handle('radius', 'Radius', _along(centre, x, radius), x,
               {'radius': 1.0}, low=-radius * (1 - HANDLE_GAP))))


def _line(values, bounds) -> Guide:
    centre, radius = _centre(values), float(values.get('radius') or 0)
    frame = _frame_of([float(values[f'direction.{a}']) for a in AXES])
    if frame is None or radius <= 0:
        return Guide()
    u, v, w = frame
    # The line has no ends; it is drawn across the model.
    corners = [tuple(bounds[2 * axis + (index >> axis & 1)]
                     for axis in range(3)) for index in range(8)]
    reach = [sum((c - p) * d for c, p, d in zip(corner, centre, u))
             for corner in corners]
    low, high = min(*reach, -radius), max(*reach, radius)
    ends = [_along(centre, u, low), _along(centre, u, high)]
    segments = [(ends[0], ends[1])]
    for end in ends:
        segments += _circle(end, v, w, radius)
    for direction in (v, w):
        for side in (-radius, radius):
            segments.append(tuple(_along(end, direction, side)
                                  for end in ends))
    return Guide(tuple(segments), (
        Handle('centre.v', 'Centre', _along(centre, v, -radius), v,
               _centre_rates(v)),
        Handle('centre.w', 'Centre', _along(centre, w, -radius), w,
               _centre_rates(w)),
        Handle('radius', 'Radius', _along(centre, v, radius), v,
               {'radius': 1.0}, low=-radius * (1 - HANDLE_GAP))))


_BOX = (tuple(f'box_min.{axis}' for axis in AXES),
        tuple(f'box_max.{axis}' for axis in AXES))


def _tube(values, end_radius_key=None) -> Guide:
    """DP-7114. A cylinder or a frustum from the numbers its row sends Gmsh.

    A cylinder's axis is its half-length (``field_graph``: XAxis...), so it
    runs from centre - axis to centre + axis; a frustum runs from the centre
    to centre + axis, its radius at the start and ``radius_end`` at the end.
    """
    centre = _centre(values)
    axis = [float(values[f'axis.{a}']) for a in AXES]
    frame = _frame_of(axis)
    radius = float(values.get('radius') or 0)
    if frame is None or radius <= 0:
        return Guide()
    _u, v, w = frame
    if end_radius_key is None:
        start = _along(centre, axis, -1.0)
        end, radii = _along(centre, axis, 1.0), (radius, radius)
    else:
        start, end = centre, _along(centre, axis, 1.0)
        radii = (radius, max(float(values.get(end_radius_key) or 0), 0.0))
    segments = [(start, end)]
    for at, size in zip((start, end), radii):
        if size > 0:
            segments += _circle(at, v, w, size)
    for direction in (v, w):
        for side in (-1.0, 1.0):
            segments.append((_along(start, direction, side * radii[0]),
                             _along(end, direction, side * radii[1])))
    handles = [Handle(f'centre.{name}', f'Centre {name.upper()}',
                      _along(centre, unit, -radius), unit,
                      _centre_rates(unit))
               for name, unit in zip(AXES, (_unit(i) for i in range(3)))]
    handles.append(Handle('radius', 'Radius', _along(start, v, radii[0]), v,
                          {'radius': 1.0},
                          low=-radius * (1 - HANDLE_GAP)))
    return Guide(tuple(segments), tuple(handles))


#: DP-7114. The size-field types that are a place of their own (lane Z1-2:
#: the patterns drew their zone and these drew nothing).
SHAPE_KINDS = frozenset({'box', 'ball', 'cylinder', 'frustum'})


def shape(kind: str, values: dict) -> Guide:
    """The guide of a Box, Ball, Cylinder or Frustum size-field row."""
    values = {key: 0.0 if value in (None, '') else value
              for key, value in values.items()}
    try:
        if kind == 'box':
            return box(values, *_BOX)
        if kind == 'ball':
            return _point(values, None)
        if kind == 'cylinder':
            return _tube(values)
        if kind == 'frustum':
            return _tube(values, 'radius_end')
    except (KeyError, TypeError, ValueError):
        return Guide()
    return Guide()


def pattern(kind: str, values: dict, bounds=None) -> Guide:
    """The guide of one size pattern from the numbers its form holds.

    *bounds* is the geometry's extent; a plane, a band and a line have no size
    of their own and are drawn as large as it. Numbers that make no zone give
    an empty guide: the form already says what is wrong with them.
    """
    bounds = tuple(bounds) if bounds else (-0.5, 0.5) * 3
    values = {key: 0.0 if value in (None, '') else value
              for key, value in values.items()}
    try:
        if kind in ('around_body', 'body_wake'):
            return box(values, *_BOX)
        return {'axis_band': _band, 'axis_ramp': _band, 'near_plane': _plane,
                'around_point': _point, 'around_line': _line}[kind](
                    values, bounds)
    except (KeyError, TypeError, ValueError):
        return Guide()
