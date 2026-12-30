#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""What a case holds, besides its points, that lies in the model's own frame.

DP-7545. :mod:`moves` carries the points of a case (seeds, points inside
zones, excluded points) and its periodic pairs with a move of the geometry.
Everything else that is written in coordinates or in metres stayed behind: a
refinement box refined empty space, and nothing said so. This is the table of
those things and of what a move, a turn, a mirror and a scale does to each.

* **Points and axes** go by the matrix, the normal of a plane so that it stays
  normal to the plane.
* **Boxes and bands lie along the axes.** They go exactly under a move, a
  mirror, a scale and a turn by a right angle. Under any other turn the centre
  goes, the size is kept, and the person is told.
* **Radii and thicknesses of a shape** grow with an even scale. An uneven scale
  would make an ellipsoid, which no mesher has: the radius grows by the mean
  and the person is told.
* **Typed cell sizes and layer heights** (the entry :data:`LENGTHS`) grow with
  an even scale of all of the model, and the person is told the new values.
  They are kept under any other, and the person is told that.
* **Formulas and grid files** cannot go, nor can what is set by axis (cells,
  grading, side names) turn: :func:`left` names them.

Relative layer sizes, levels, multiples (the farfield's padding), tolerances
and quality limits say nothing about where or how large the model is. Section
planes, named sections and the rotation centre are how it is looked at.

A thing is known by its path, which is kept with the move in the geometry's
history (``places``), so a restored revision brings it back.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math

import numpy as np

from .moves import keeps_shape, mirrors

AXES = 'xyz'
#: The entry that stands for every typed cell size and layer height.
LENGTHS = 'lengths'
VERTICES = 'baseGrid/vertices'
FINE_ZONE = 'baseGrid/fineZone'
FARFIELD = 'gmsh/farfield'
SUBSET_BOX = 'surfaceFeatures/subsetBox'
SUBSET_PLANE = 'surfaceFeatures/subsetPlane'
SIZE_FIELDS = 'gmsh/sizeFields'
NATIVE_FIELDS = 'gmsh/nativeFields'
POINT_SIZES = 'gmsh/pointSizes'

#: What a thing is, for the rule of what goes when (``Move.places``).
SHAPE, PART, DOMAIN = 'shape', 'part', 'domain'

#: Why a thing went only in part.
LINED_UP, ROUND, INSIDE_OUT = 'lined_up', 'round', 'inside_out'

_BOXES = ('hex', 'hex6', 'plate')
_PRIMITIVES = (*_BOXES, 'sphere', 'cylinder', 'plane', 'disk')


@dataclass(frozen=True)
class Tied:
    """One thing: what to call it, where it is and how far it reaches.

    *low* and *high* are ``None`` for a thing without an end (a plane, a
    band), *centre* for one that is in no single place.
    """

    label: str
    kind: str = SHAPE
    centre: tuple | None = None
    low: tuple | None = None
    high: tuple | None = None


def _text(value) -> str:
    return str(getattr(value, 'value', value) or '')


def _number(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _vector(row, name, default=(0.0, 0.0, 0.0)) -> list[float]:
    value = row.get(name) or {}
    return [_number(value.get(axis), default[i]) for i, axis in enumerate(AXES)]


def _dig(document, path):
    for name in path.split('/'):
        document = (document or {}).get(name)
    return document


def _named(rows) -> dict:
    """``{name: row}`` of a stored JSON list of named rows."""
    return {str(row.get('name') or index): row
            for index, row in enumerate(rows, start=1)}


def _native(document) -> list[dict]:
    from foammesh.core.gmsh.field_catalogue import FieldRefusal, rows_from_text
    try:
        return rows_from_text(_dig(document, 'gmsh/nativeFields/rows') or '')
    except FieldRefusal:
        return []


def _point_sizes(document) -> list[dict]:
    from foammesh.core.gmsh.point_sizes import PointSizeRefusal, rows_from_text
    try:
        return rows_from_text(_dig(document, 'gmsh/pointSizes/rows') or '')
    except PointSizeRefusal:
        return []


# -- the matrix ---------------------------------------------------------------- #

def _linear(matrix):
    return np.asarray(matrix, float).reshape(4, 4)[:3, :3]


def grown(matrix) -> float:
    """By how much a radius grows: the mean of the three scales."""
    size = abs(float(np.linalg.det(_linear(matrix)))) ** (1.0 / 3.0)
    return 1.0 if abs(size - 1.0) < 1e-9 else size


def _axes(matrix):
    """``[(from axis, factor)]`` for x, y and z when *matrix* takes axes to
    axes, else ``None``."""
    linear = _linear(matrix)
    big = np.abs(linear) > 1e-9 * np.abs(linear).max()
    if not (big.sum(0) == 1).all() or not (big.sum(1) == 1).all():
        return None
    return [(int(np.flatnonzero(row)[0]), float(line[np.flatnonzero(row)[0]]))
            for row, line in zip(big, linear)]


def turns_axes(matrix) -> bool:
    """Whether x, y or z points elsewhere, or the other way, after *matrix*."""
    axes = _axes(matrix)
    return axes is None or any(
        source != axis or factor < 0 for axis, (source, factor)
        in enumerate(axes))


def _at(matrix, point) -> list[float]:
    return [_place(value) for value in
            (np.asarray(matrix, float).reshape(4, 4) @ [*point, 1.0])[:3]]


def _place(value) -> float:
    # + 0.0: no minus zero in a box of the window.
    return float(round(float(value), 12)) + 0.0


def _along(matrix, vector) -> list[float]:
    return [_place(value) for value in _linear(matrix) @ vector]


def _normal(matrix, vector) -> list[float]:
    """A normal of a plane, with the length it had."""
    turned = np.linalg.inv(_linear(matrix)).T @ np.asarray(vector, float)
    length = float(np.linalg.norm(turned))
    if length <= 0:
        return list(vector)
    return [_place(value) for value in
            turned * (float(np.linalg.norm(vector)) / length)]


def _length(value) -> float:
    return float(f'{float(value):.12g}')


def _box(matrix, low, high):
    """``(low, high, exact)`` of a box along the axes.

    An end may be ``None`` (it follows the geometry by itself); ``None`` for
    the whole answer when such a box would have to turn.
    """
    axes = _axes(matrix)
    shift = np.asarray(matrix, float).reshape(4, 4)[:3, 3]
    if axes is not None:
        first, last = [], []
        for axis, (source, factor) in enumerate(axes):
            ends = [None if end is None
                    else _place(factor * end + shift[axis])
                    for end in (low[source], high[source])]
            if factor < 0:
                ends.reverse()
            first.append(ends[0])
            last.append(ends[1])
        return first, last, True
    if any(end is None for end in (*low, *high)):
        return None
    low, high = np.asarray(low, float), np.asarray(high, float)
    centre = np.asarray(_at(matrix, (low + high) / 2.0))
    half = (high - low) / 2.0 * grown(matrix)
    return ([_place(v) for v in centre - half],
            [_place(v) for v in centre + half], False)


# -- what there is ------------------------------------------------------------- #

def _stated_walls(geometry) -> set[str]:
    """The drawn shapes that bound the mesh: solid bodies and interfaces.

    DP-7863. Every shape gets a surface that starts as a boundary, and that
    says nothing: snappyHexMesh keeps it as internal faces (DP-668). Only a
    boundary somebody chose, or the model file brought, makes it a wall.
    """
    from foammesh.db import surface_intent as intent

    out = set()
    for row in geometry.values():
        kind = _text(row.get('cfdType'))
        if kind == 'interface' or (
                kind == 'boundary'
                and _text(row.get('surfaceRole')) == intent.EXTERNAL
                and _text(row.get('intentOrigin')) in intent.STATED_ORIGINS):
            out.add(_text(row.get('volume')))
    return out - {''}


def only_refining(document) -> set[str]:
    """The ids of the drawn shapes, and of their surfaces, that are no part
    of the model: a refinement box, ball or cylinder.

    DP-7863. The base grid is made to hold the model, not these: grown to
    reach a box left behind, it hid that the box refines nothing.
    """
    geometry = document.get('geometry') or {}
    walls = _stated_walls(geometry)
    out = {str(key) for key, row in geometry.items()
           if _text(row.get('gType')) == 'volume'
           and _text(row.get('shape')) in _PRIMITIVES
           and _text(row.get('shape')) != 'hex6'
           and _text(row.get('cfdType')) in ('', 'none')
           and str(key) not in walls}
    return out | {str(key) for key, row in geometry.items()
                  if _text(row.get('volume')) in out}

def items(document) -> dict[str, Tied]:
    """``{path: Tied}`` of everything here but :data:`LENGTHS`."""
    out: dict[str, Tied] = {}
    geometry = document.get('geometry') or {}
    base = document.get('baseGrid') or {}
    parts = _stated_walls(geometry)
    chosen = _text(base.get('boundingHex6'))
    for key, row in geometry.items():
        shape = _text(row.get('shape'))
        if _text(row.get('gType')) != 'volume' or shape not in _PRIMITIVES:
            continue
        kind = SHAPE
        if chosen == str(key) and shape == 'hex6':
            kind = DOMAIN
        elif str(key) in parts or _text(row.get('cfdType')) in (
                'boundary', 'interface'):
            kind = PART
        out[f'geometry/{key}'] = _primitive(row, shape, kind)
    if base.get('vertices'):
        points = [_vector({'v': row}, 'v') for row in base['vertices'].values()]
        scale = _number(base.get('scale'), 1.0)
        out[VERTICES] = Tied(
            'the background blocks', DOMAIN,
            *_reach(np.min(points, 0) * scale, np.max(points, 0) * scale))
    zone = base.get('fineZone') or {}
    ends = [value for name in ('from', 'to')
            for value in (zone.get(name) or {}).values()]
    if any(value is not None for value in ends):
        low, high = (_ends(zone.get(name)) for name in ('from', 'to'))
        whole = all(value is not None for value in ends)
        out[FINE_ZONE] = Tied('the fine zone of the base grid', SHAPE,
                              *(_reach(low, high) if whole else ()))
    far = _dig(document, FARFIELD) or {}
    # A box set side by side reads no centre.
    typed = _text(far.get('centreMode')) == 'explicit' and not _sided(far)
    if typed or (far.get('enabled') and _text(far.get('shape')) in (
            'sphere', 'cylinder')):
        out[FARFIELD] = Tied('the farfield', DOMAIN if typed else SHAPE)
    elif _sides_differ(far):
        # Each side is a distance from the model, so they go with it.
        out[FARFIELD] = Tied('the sides of the outer domain')
    features = document.get('surfaceFeatures') or {}
    if _text(features.get('subsetBox')) not in ('', 'none'):
        out[SUBSET_BOX] = Tied('the box that picks feature edges', SHAPE, *_reach(
            _vector(features, 'subsetBoxMin'), _vector(features, 'subsetBoxMax')))
    if features.get('subsetPlane'):
        out[SUBSET_PLANE] = Tied('the plane that picks feature edges', SHAPE,
                                 tuple(_vector(features, 'subsetPlanePoint')))
    for key, row in (_dig(document, SIZE_FIELDS) or {}).items():
        found = _size_field(row)
        if found is not None:
            out[f'{SIZE_FIELDS}/{key}'] = found
    for name, row in _named(_native(document)).items():
        found = _native_field(row, name)
        if found is not None:
            out[f'{NATIVE_FIELDS}/{name}'] = found
    for name, row in _named(_point_sizes(document)).items():
        if all(row.get(axis) is not None for axis in AXES):
            out[f'{POINT_SIZES}/{name}'] = Tied(
                f'the point size {name!r}', SHAPE,
                tuple(_number(row[axis]) for axis in AXES))
    return out


def _sided(far) -> bool:
    """Whether the outer domain is a box set side by side (DP-9111)."""
    return bool(far.get('eachSide')) and _text(
        far.get('shape')) in ('', 'box')


def _side_rows(far) -> dict:
    """``{(axis, end): what is stored of that side}``, end 0 for the min."""
    rows = far.get('sides') or {}
    return {(axis, end): dict(rows.get(f'{name}{label}') or {})
            for axis, name in enumerate(AXES)
            for end, label in enumerate(('Min', 'Max'))}


def _sides_differ(far) -> bool:
    """Whether it matters which side of the outer domain is which."""
    if not _sided(far):
        return False
    padding = _number(far.get('padding'), 2.0)
    return len({(padding if row.get('distance') is None
                 else _number(row['distance']), _text(row.get('name')),
                 _text(row.get('type')) or 'far_field')
                for row in _side_rows(far).values()}) > 1


def _ends(row) -> list:
    row = row or {}
    return [None if row.get(axis) is None else _number(row[axis])
            for axis in AXES]


def _reach(low, high) -> tuple:
    low, high = np.asarray(low, float), np.asarray(high, float)
    low, high = np.minimum(low, high), np.maximum(low, high)
    return tuple((low + high) / 2.0), tuple(low), tuple(high)


def _round(first, last, radius) -> tuple:
    """The reach of a ball or a cylinder, no smaller than it is."""
    centre, low, high = _reach(first, last)
    return centre, tuple(np.subtract(low, radius)), tuple(np.add(high, radius))


def _primitive(row, shape, kind) -> Tied:
    label = repr(_text(row.get('name')))
    first, second = _vector(row, 'point1'), _vector(row, 'point2')
    radius = _number(row.get('radius'), 1.0)
    if shape == 'plane':
        return Tied(label, kind, tuple(first))
    if shape == 'disk':
        return Tied(label, kind, *_round(first, first, radius))
    if shape == 'sphere':
        return Tied(label, kind, *_round(first, first, radius))
    if shape == 'cylinder':
        return Tied(label, kind, *_round(first, second, radius))
    if shape == 'plate':
        second = np.add(first, second)
    return Tied(label, kind, *_reach(first, second))


def _size_field(row) -> Tied | None:
    kind = _text(row.get('fieldType'))
    label = f"the size field {_text(row.get('name'))!r}"
    centre = _vector(row, 'centre')
    radius = _number(row.get('radius'), 0.05)
    axis = _vector(row, 'axis', (0.0, 0.0, 1.0))
    if kind in ('box', 'around_body', 'body_wake'):
        return Tied(label, SHAPE, *_reach(
            _vector(row, 'boxMin'), _vector(row, 'boxMax')))
    if kind == 'ball':
        return Tied(label, SHAPE, *_round(
            centre, centre, radius + _number(row.get('thickness'))))
    if kind == 'around_point':
        return Tied(label, SHAPE, *_round(centre, centre, radius))
    if kind == 'cylinder':
        return Tied(label, SHAPE, *_round(
            np.subtract(centre, axis), np.add(centre, axis), radius))
    if kind == 'frustum':
        return Tied(label, SHAPE, *_round(
            centre, np.add(centre, axis),
            max(radius, _number(row.get('radiusEnd'), 0.1))))
    if kind in ('near_plane', 'around_line'):
        return Tied(label, SHAPE, tuple(centre))
    if kind in ('axis_band', 'axis_ramp'):
        return Tied(label, SHAPE)
    return None


#: The corners, the points, the vectors and the radii of Gmsh's own shapes.
_NATIVE = {
    'Ball': {'points': (('XCenter', 'YCenter', 'ZCenter'),),
             'radii': ('Radius', 'Thickness')},
    'Box': {'box': (('XMin', 'YMin', 'ZMin'), ('XMax', 'YMax', 'ZMax')),
            'radii': ('Thickness',)},
    'Cylinder': {'points': (('XCenter', 'YCenter', 'ZCenter'),),
                 'vectors': (('XAxis', 'YAxis', 'ZAxis'),),
                 'radii': ('Radius',)},
    'Frustum': {'points': (('X1', 'Y1', 'Z1'), ('X2', 'Y2', 'Z2')),
                'radii': ('InnerR1', 'InnerR2', 'OuterR1', 'OuterR2')},
}


def _param(row, name) -> float:
    from foammesh.core.gmsh.field_catalogue import TYPES
    value = (row.get('params') or {}).get(name)
    if value in (None, ''):
        value = TYPES[row['type']].option(name).default
    return _number(value)


def _native_field(row, name) -> Tied | None:
    kind = str(row.get('type'))
    if kind not in _NATIVE:
        return None
    label = f'the size field {name!r}'

    def triple(names):
        return [_param(row, one) for one in names]
    spec = _NATIVE[kind]
    if kind == 'Box':
        low, high = map(triple, spec['box'])
        reach = _param(row, 'Thickness')
        return Tied(label, SHAPE, *_reach(np.subtract(low, reach),
                                          np.add(high, reach)))
    points = [triple(names) for names in spec['points']]
    first, last = points[0], points[-1]
    if kind == 'Cylinder':
        axis = triple(spec['vectors'][0])
        first, last = np.subtract(first, axis), np.add(first, axis)
    radius = sum(_param(row, one) for one in spec['radii']) \
        if kind == 'Ball' else max(_param(row, one) for one in spec['radii'])
    return Tied(label, SHAPE, *_round(first, last, radius))


# -- one of them, moved -------------------------------------------------------- #

def carry(document, path, matrix) -> tuple[dict, str]:
    """``({field path: value}, why it went only in part)`` of *path*.

    Empty for a thing the case no longer has.
    """
    matrix = np.asarray(matrix, float).reshape(4, 4)
    if path == LENGTHS:
        return lengths(document, grown(matrix))[0], ''
    if path not in items(document):
        return {}, ''
    if path == VERTICES:
        return _carry_blocks(document, matrix)
    if path == FINE_ZONE:
        zone = document['baseGrid']['fineZone']
        return _box_change(matrix, FINE_ZONE, _ends(zone.get('from')),
                           _ends(zone.get('to')), ('from', 'to'))
    if path == FARFIELD:
        return _carry_farfield(document, matrix)
    if path == SUBSET_BOX:
        features = document['surfaceFeatures']
        return _box_change(matrix, 'surfaceFeatures',
                           _vector(features, 'subsetBoxMin'),
                           _vector(features, 'subsetBoxMax'),
                           ('subsetBoxMin', 'subsetBoxMax'))
    if path == SUBSET_PLANE:
        features = document['surfaceFeatures']
        return {
            **_triple('surfaceFeatures/subsetPlanePoint',
                      _at(matrix, _vector(features, 'subsetPlanePoint'))),
            **_triple('surfaceFeatures/subsetPlaneNormal',
                      _normal(matrix, _vector(features, 'subsetPlaneNormal',
                                              (1.0, 0.0, 0.0))))}, ''
    if path.startswith('geometry/'):
        return _carry_primitive(document, path, matrix)
    if path.startswith(f'{SIZE_FIELDS}/'):
        return _carry_size_field(document, path, matrix)
    if path.startswith(f'{NATIVE_FIELDS}/'):
        return _carry_native(document, path, matrix)
    return _carry_point_size(document, path, matrix)


def _triple(path, values) -> dict:
    return {f'{path}/{axis}': value for axis, value in zip(AXES, values)}


def _box_change(matrix, path, low, high, names) -> tuple[dict, str]:
    moved = _box(matrix, low, high)
    if moved is None:
        return {}, LINED_UP
    return {**_triple(f'{path}/{names[0]}', moved[0]),
            **_triple(f'{path}/{names[1]}', moved[1])}, \
        '' if moved[2] else LINED_UP


def _radii(matrix, path, row, names) -> tuple[dict, str]:
    """The radii *names* of *row*, and whether they could follow."""
    factor = grown(matrix)
    changed = {} if factor == 1.0 else {
        f'{path}/{name}': _length(_number(row.get(name)) * factor)
        for name in names if _number(row.get(name)) > 0}
    return changed, '' if keeps_shape(matrix) else ROUND


def _carry_primitive(document, path, matrix) -> tuple[dict, str]:
    row = document['geometry'][path.split('/', 1)[1]]
    shape = _text(row.get('shape'))
    first, second = _vector(row, 'point1'), _vector(row, 'point2')
    if shape in _BOXES:
        plate = shape == 'plate'
        low, high = (first, np.add(first, second)) if plate \
            else (np.minimum(first, second), np.maximum(first, second))
        low, high, exact = _box(matrix, low, high)
        if plate:
            high = [_place(b - a) for a, b in zip(low, high)]
        return {**_triple(f'{path}/point1', low),
                **_triple(f'{path}/point2', high)}, '' if exact else LINED_UP
    changed = _triple(f'{path}/point1', _at(matrix, first))
    if shape == 'cylinder':
        changed |= _triple(f'{path}/point2', _at(matrix, second))
    elif shape in ('plane', 'disk'):
        changed |= _triple(f'{path}/point2', _normal(matrix, second))
    if shape == 'plane':
        return changed, ''
    radii, why = _radii(matrix, path, row, (
        'radius', 'innerRadius') if shape == 'cylinder' else ('radius',))
    return changed | radii, why


def _carry_blocks(document, matrix) -> tuple[dict, str]:
    from foammesh.openfoam.background_mesh import parse_points
    if mirrors(matrix):
        return {}, INSIDE_OUT
    base = document['baseGrid']
    # The vertices are in units of the block's Scale.
    matrix = matrix.copy()
    matrix[:3, 3] /= _number(base.get('scale'), 1.0) or 1.0
    changed = {}
    for key, row in base['vertices'].items():
        changed |= _triple(f'{VERTICES}/{key}',
                           _at(matrix, _vector({'v': row}, 'v')))
    for key, row in (base.get('edges') or {}).items():
        text = _text(row.get('points'))
        try:
            points = parse_points(text) if text else ()
        except ValueError:
            continue
        if points:
            changed[f'baseGrid/edges/{key}/points'] = ' '.join(
                '({:.12g} {:.12g} {:.12g})'.format(*_at(matrix, point))
                for point in points)
    return changed, ''


def _carry_farfield(document, matrix) -> tuple[dict, str]:
    row = document['gmsh']['farfield']
    if _sided(row):
        return _carry_sides(row, matrix), ''
    changed, why = {}, ''
    if _text(row.get('centreMode')) == 'explicit':
        changed = _triple(f'{FARFIELD}/centre',
                          _at(matrix, _vector(row, 'centre')))
    shape = _text(row.get('shape'))
    if shape in ('sphere', 'cylinder'):
        radii, why = _radii(matrix, FARFIELD, row, (
            'radius', 'length') if shape == 'cylinder' else ('radius',))
        changed |= radii
    if shape == 'cylinder':
        changed |= _triple(f'{FARFIELD}/axis', _along(
            matrix, _vector(row, 'axis', (1.0, 0.0, 0.0))))
    return changed, why


def _carry_sides(far, matrix) -> dict:
    """DP-9471. Each side goes round with the side of the model it stands at.

    The distances are in model diagonals, which a mirror and a turn by a right
    angle keep. Under any other turn they stay, and :func:`left` says so.
    """
    axes = _axes(matrix)
    if axes is None:
        return {}
    rows, changed = _side_rows(far), {}
    for axis, (source, factor) in enumerate(axes):
        for end, label in enumerate(('Min', 'Max')):
            old, new = rows[axis, end], rows[source, end ^ (factor < 0)]
            changed |= {
                f'{FARFIELD}/sides/{AXES[axis]}{label}/{leaf}': value
                for leaf, value in new.items() if value != old.get(leaf)}
    return changed


def sides_went(settings) -> str:
    """What to tell the person when *settings*, the values a move changed,
    has sides of the outer domain."""
    if not any(path.startswith(f'{FARFIELD}/sides/') for path in settings):
        return ''
    return ('The sides of the outer domain turned with the model: each '
            'distance, patch name and type is now at the side its part of the '
            'model went to. Check them in Edit outer domain.')


def _carry_size_field(document, path, matrix) -> tuple[dict, str]:
    row = document['gmsh']['sizeFields'][path.rsplit('/', 1)[1]]
    kind = _text(row.get('fieldType'))
    if kind in ('axis_band', 'axis_ramp'):
        return _carry_band(row, path, matrix, kind)
    changed, why = {}, ''
    if kind in ('box', 'around_body', 'body_wake'):
        changed, why = _box_change(
            matrix, path, _vector(row, 'boxMin'), _vector(row, 'boxMax'),
            ('boxMin', 'boxMax'))
        axes = _axes(matrix)
        if kind == 'around_body' and axes is not None:
            # The growth on each side goes round with its side.
            growth = [_vector(row, name, (1.2,) * 3)
                      for name in ('growthMin', 'growthMax')]
            for side, name in enumerate(('growthMin', 'growthMax')):
                changed |= _triple(f'{path}/{name}', [
                    growth[side ^ (factor < 0)][source]
                    for source, factor in axes])
    else:
        changed = _triple(f'{path}/centre', _at(matrix, _vector(row, 'centre')))
    if kind in ('cylinder', 'frustum'):
        changed |= _triple(f'{path}/axis', _along(
            matrix, _vector(row, 'axis', (0.0, 0.0, 1.0))))
    if kind in ('body_wake', 'around_line'):
        changed |= _triple(f'{path}/direction', _along(
            matrix, _vector(row, 'direction', (1.0, 0.0, 0.0))))
    if kind == 'near_plane':
        changed |= _triple(f'{path}/direction', _normal(
            matrix, _vector(row, 'direction', (1.0, 0.0, 0.0))))
    names = {'ball': ('radius', 'thickness'), 'cylinder': ('radius',),
             'frustum': ('radius', 'radiusEnd'), 'near_plane': ('planeHeight',),
             'around_point': ('radius',), 'around_line': ('radius',)}.get(kind)
    if names:
        radii, why = _radii(matrix, path, row, names)
        changed |= radii
    return changed, why


def _carry_band(row, path, matrix, kind) -> tuple[dict, str]:
    """A band across one axis, or a size that changes steadily along one."""
    axes = _axes(matrix)
    if axes is None:
        return {}, LINED_UP
    along = AXES.index(_text(row.get('bandAxis')) or 'x')
    low, high = [None] * 3, [None] * 3
    low[along] = _number(row.get('bandFrom'))
    high[along] = _number(row.get('bandTo'), 0.1)
    axis, factor = next((axis, factor) for axis, (source, factor)
                        in enumerate(axes) if source == along)
    low, high, _exact = _box(matrix, low, high)
    changed = {f'{path}/bandAxis': AXES[axis],
               f'{path}/bandFrom': low[axis], f'{path}/bandTo': high[axis]}
    if factor < 0:
        first, second = ('sizeStart', 'sizeEnd') if kind == 'axis_ramp' \
            else ('growthBefore', 'growthAfter')
        changed[f'{path}/{first}'] = _number(row.get(second))
        changed[f'{path}/{second}'] = _number(row.get(first))
    return changed, ''


def _carry_native(document, path, matrix) -> tuple[dict, str]:
    from foammesh.core.gmsh.field_catalogue import rows_to_text
    rows = _native(document)
    row = _named(rows)[path.split('/', 2)[2]]
    params = row['params'] = dict(row.get('params') or {})
    spec, why = _NATIVE[row['type']], ''

    def put(names, values):
        params.update(zip(names, values))
    if 'box' in spec:
        low, high, exact = _box(matrix, *(
            [_param(row, one) for one in names] for names in spec['box']))
        put(spec['box'][0], low)
        put(spec['box'][1], high)
        why = '' if exact else LINED_UP
    for names in spec.get('points', ()):
        put(names, _at(matrix, [_param(row, one) for one in names]))
    for names in spec.get('vectors', ()):
        put(names, _along(matrix, [_param(row, one) for one in names]))
    factor = grown(matrix)
    for name in spec['radii']:
        value = _param(row, name)
        if value > 0 and factor != 1.0:
            params[name] = _length(value * factor)
    if 'box' not in spec and not keeps_shape(matrix):
        why = ROUND
    return {'gmsh/nativeFields/rows': rows_to_text(rows)}, why


def _carry_point_size(document, path, matrix) -> tuple[dict, str]:
    from foammesh.core.gmsh.point_sizes import rows_to_text
    rows = _point_sizes(document)
    row = _named(rows)[path.split('/', 2)[2]]
    row.update(zip(AXES, _at(matrix, [_number(row[axis]) for axis in AXES])))
    return {'gmsh/pointSizes/rows': rows_to_text(rows)}, ''


# -- the typed cell sizes and layer heights ------------------------------------ #

#: ``(path, what it is called, when it is read)``. A length that nothing reads
#: is left as it is.
_LENGTHS = (
    ('baseGrid/targetCellSize', 'base cell size', None),
    ('gmsh/globalSizing/targetSize', 'target size', None),
    ('gmsh/globalSizing/minimumSize', 'minimum size', None),
    ('gmsh/dimensionality/thickness', 'slab thickness',
     lambda d: _text(_dig(d, 'gmsh/dimensionality/mode')) not in (
         '', 'three_d', '3d')),
    ('gmsh/boundaryLayers/firstHeight', 'first layer height', None),
    ('gmsh/boundaryLayers/totalThickness', 'layer thickness',
     lambda d: _dig(d, 'gmsh/boundaryLayers/enabled') and (
         _text(_dig(d, 'gmsh/boundaryLayers/mode')) == 'total_and_count'
         or _text(_dig(d, 'gmsh/boundaryLayers/stacks')))),
    ('sizeField/minimumSize', 'smallest size of the size field', None),
    ('sizeField/maximumSize', 'largest size of the size field', None),
    ('sizeField/bulkSize', 'bulk size of the size field', None),
    ('addLayers/firstLayerHeight', 'first layer height',
     lambda d: _text(_dig(d, 'addLayers/firstLayerMode'))
     == 'first_layer_height'),
    ('surfaceFeatures/trimMinLength', 'shortest feature edge', None),
    ('surfaceFeatures/maxFeatureProximity', 'feature proximity',
     lambda d: _dig(d, 'surfaceFeatures/featureProximity')),
    ('snappyGeometry/gapWidth', 'gap width',
     lambda d: _dig(d, 'snappyGeometry/gapDetection')),
)

#: Gmsh options that are a length, by their names in this and older releases.
_OPTIONS = ('Mesh.MeshSizeMax', 'Mesh.MeshSizeMin', 'Mesh.ToleranceEdgeLength',
            'Mesh.CharacteristicLengthMax', 'Mesh.CharacteristicLengthMin')


def _rows(document, path) -> list[tuple[str, dict]]:
    return [(f'{path}/{key}', row)
            for key, row in (_dig(document, path) or {}).items()]


def _row_lengths(document):
    """``(path, row, {field: (what it is called, power)})`` of the lists."""
    from foammesh.core.gmsh.fields import EDITOR_FIELD_PARAMETERS
    from foammesh.core.meshing.layers import (
        thickness_is_read, thickness_is_share)
    for path, row in _rows(document, SIZE_FIELDS):
        read = EDITOR_FIELD_PARAMETERS.get(_text(row.get('fieldType')), ())
        name = _text(row.get('name'))
        yield path, row, {
            field: (f'{what} of {name!r}', power)
            for field, what, power in (
                ('sizeInside', 'size inside', 1),
                ('sizeOutside', 'size outside', 1),
                ('sizeStart', 'first size', 1), ('sizeEnd', 'last size', 1),
                ('distanceMin', 'near distance', 1),
                ('distanceMax', 'far distance', 1),
                ('curvatureDelta', 'curvature step', 1),
                ('curvatureMin', 'least curvature', -1),
                ('curvatureMax', 'most curvature', -1)) if field in read}
    for path, row in _rows(document, 'gmsh/surfaceSizes'):
        name = _text(row.get('name'))
        yield path, row, {'targetSize': (f'size of {name!r}', 1),
                          'blendDistance': (f'blend distance of {name!r}', 1)}
    for path, row in _rows(document, 'gmsh/curveControls'):
        if _text(row.get('mode')) == 'size':
            yield path, row, {
                'localSize': (f"size of {_text(row.get('name'))!r}", 1)}
    for path, row in _rows(document, 'gmsh/volumeControls'):
        yield path, row, {
            'targetSize': (f"size of {_text(row.get('name'))!r}", 1)}
    away = {'distance', 'insideSpan', 'outsideSpan'}
    for path, row in _rows(document, 'castellation/refinementVolumes'):
        if _text(row.get('mode')) not in away:
            continue
        name = _text(row.get('groupName'))
        yield path, row, {'distance': (f'distance of {name!r}', 1)}
        for inner, band in _rows(row, 'bands'):
            yield f'{path}/{inner}', band, {
                'distance': (f'distance of {name!r}', 1)}
    for path in ('castellation/volumeBands', 'castellation/featureBands'):
        for path, row in _rows(document, path):
            name = _text(row.get('groupName'))
            yield path, row, {'distance': (f'distance of {name!r}', 1)}
    # DP-8135. A thickness the group's model does not read, and every one
    # while the case sets one height for all groups (DP-6533), is left as it
    # is: the form does not show it.
    one_height = (_text(_dig(document, 'addLayers/firstLayerMode'))
                  == 'first_layer_height')
    for path, row in _rows(document, 'addLayers/layers'):
        if one_height:
            break
        name = _text(row.get('groupName'))
        yield path, row, {
            field: (f'{what} of {name!r}', 1) for field, what in (
                ('firstLayerThickness', 'first layer height'),
                ('finalLayerThickness', 'last layer height'),
                ('thickness', 'layer thickness'),
                ('minThickness', 'least layer thickness'))
            if thickness_is_read(field, _text(row.get('thicknessModel')))
            and not thickness_is_share(                         # DP-8120
                field, row.get('thicknessModel'), row.get('relativeSizes'))}


def scale_of(entries) -> float:
    """How often as large the typed lengths are as they were typed.

    Read off the moves the stored geometry *entries* have had, so an undo, a
    redo and a restored revision answer it without being told.
    """
    from foammesh.core.geometry import moves
    return float(np.prod([
        grown(np.asarray(move['matrix'], float).reshape(4, 4))
        for move in moves.carried(entries, LENGTHS)] or [1.0]))


def lengths(document, factor: float) -> tuple[dict, list[str]]:
    """Every typed length of the case times *factor*.

    ``({field path: value}, ['target size 0.01 m', ...])``: the changes, and
    what to tell the person. With *factor* 1 it answers what there is.
    """
    changed: dict = {}
    told: list[str] = []

    def put(value, label, power=1):
        new = _length(value * factor ** power)
        told.append(f'{label} {new:.6g} {"m" if power > 0 else "1/m"}')
        return new
    for path, label, used in _LENGTHS:
        value = _number(_dig(document, path))
        if value > 0 and (used is None or used(document)):
            changed[path] = put(value, label)
    for path, row, fields in _row_lengths(document):
        for field, (label, power) in fields.items():
            value = _number(row.get(field))
            if value > 0:
                changed[f'{path}/{field}'] = put(value, label, power)
    changed |= _stored_rows(document, put)
    return changed, told


def _stored_rows(document, put) -> dict:
    """The lengths inside the lists that are kept as text."""
    from foammesh.core.gmsh.field_catalogue import (
        TYPES, rows_to_text as fields_text)
    from foammesh.core.gmsh.point_sizes import rows_to_text as points_text
    changed = {}
    rows, any_ = _native(document), False
    for name, row in _named(rows).items():
        known = TYPES.get(str(row.get('type')))
        if known is None or known.gmsh == 'LonLat':
            continue
        spec = _NATIVE.get(known.gmsh, {})
        shape = {one for names in (*spec.get('points', ()), *spec.get(
            'vectors', ()), *spec.get('box', ())) for one in names} \
            | set(spec.get('radii', ()))
        params = row['params'] = dict(row.get('params') or {})
        for option in known.options:
            value = params.get(option.name)
            if option.unit != 'm' or option.name in shape \
                    or value in (None, ''):
                continue
            label = f'{option.name} of {name!r}'
            if option.kind == 'float' and _number(value) > 0:
                params[option.name] = put(_number(value), label)
                any_ = True
            elif option.kind == 'reals' and isinstance(value, (list, tuple)):
                params[option.name] = [
                    put(_number(one), label) for one in value]
                any_ = True
    if any_:
        changed['gmsh/nativeFields/rows'] = fields_text(rows)
    rows = _point_sizes(document)
    if rows:
        for name, row in _named(rows).items():
            row['size'] = put(_number(row.get('size')), f'size at {name!r}')
        changed['gmsh/pointSizes/rows'] = points_text(rows)
    path = 'gmsh/boundaryLayers/stacks'
    stacks = _json(_dig(document, path))
    held = stacks.get('rows') if isinstance(stacks, dict) else stacks
    any_ = False
    for row in held if isinstance(held, list) else ():
        for field, what in (('firstHeight', 'first layer height'),
                            ('totalThickness', 'layer thickness')):
            if isinstance(row, dict) and _number(row.get(field)) > 0:
                row[field] = put(_number(row[field]),
                                 f"{what} on {_text(row.get('patch'))!r}")
                any_ = True
    if any_:
        changed[path] = json.dumps(stacks, separators=(',', ':'),
                                   sort_keys=True)
    path = 'gmsh/options/overrides'
    options = _json(_dig(document, path))
    used = [name for name in _OPTIONS if isinstance(options, dict)
            and 0 < _number(options.get(name)) < 1e20]
    for name in used:
        options[name] = put(_number(options[name]), name)
    if used:
        changed[path] = json.dumps(options, sort_keys=True)
    return changed


def _json(text):
    try:
        return json.loads(_text(text) or 'null')
    except ValueError:
        return None


# -- what stays, and what lies outside ----------------------------------------- #

def left(document, matrix) -> list[str]:
    """What cannot follow *matrix* though all of the model has had it."""
    out = []
    formulas = [_text(row.get('name')) for _path, row
                in _rows(document, SIZE_FIELDS)
                if _text(row.get('fieldType')) == 'math_eval']
    files = []
    from foammesh.core.gmsh.field_catalogue import TYPES
    for name, row in _named(_native(document)).items():
        known = TYPES.get(str(row.get('type')))
        if known is None:
            continue
        kinds = {option.kind for option in known.options
                 if (row.get('params') or {}).get(option.name)
                 not in (None, '')}
        if 'expression' in kinds:
            formulas.append(name)
        elif known.gmsh in ('Structured', 'PostView', 'ExternalProcess',
                            'LonLat'):
            files.append(name)
    if formulas:
        out.append(f'{_names(map(repr, formulas))} '
                   f'{verb(formulas, "is a formula", "are formulas")} in x, y '
                   'and z, which cannot move with the model. Change '
                   f'{verb(formulas, "it", "them")} by hand.')
    if files:
        out.append(f'{_names(map(repr, files))} '
                   f'{verb(files, "reads its", "read their")} sizes from a '
                   'file or a program, which cannot move with the model.')
    if turns_axes(matrix) and _by_axis(document):
        out.append('The base grid settings that belong to x, y and z (cells, '
                   'grading, side names and types) did not turn with the '
                   'model. Check them.')
    far = _dig(document, FARFIELD) or {}
    if far.get('enabled') and _axes(matrix) is None and _sides_differ(far):
        out.append('The sides of the outer domain lie along x, y and z and '
                   'could not turn with the model. Check the distance, patch '
                   'name and type of each side in Edit outer domain.')
    return out


def _by_axis(document) -> bool:
    """Whether the base grid is set differently along x, y and z."""
    base = document.get('baseGrid') or {}
    if _text(base.get('sizingMode')) == 'counts' and len({
            int(_number(base.get(f'numCells{axis}'), 10))
            for axis in 'XYZ'}) > 1:
        return True
    zone = base.get('fineZone') or {}
    if _text(zone.get('method')) not in ('', 'none') and (
            len({bool(v) for v in (zone.get('axes') or {}).values()}) > 1
            or len({_number(v) for name in ('growthBefore', 'growthAfter')
                    for v in (zone.get(name) or {}).values()}) > 1):
        return True
    return any(_number(v, 1.0) != 1.0
               for v in (base.get('grading') or {}).values()) \
        or any(_text(v) for v in (base.get('boundaryNames') or {}).values()) \
        or any(_text(v) not in ('', 'patch')
               for v in (base.get('boundaryTypes') or {}).values()) \
        or any(_text(v) not in ('', 'unclassified') for v
               in (base.get('boundaryCategories') or {}).values())


def _names(values) -> str:
    values = [str(value) for value in values]
    shown = ', '.join(values[:6])
    return f'{shown} and {len(values) - 6} more' if len(values) > 6 else shown


def verb(values, single, many) -> str:
    """*single* or *many*, by how many *values* there are."""
    return single if len(values) == 1 else many


def listed(values) -> str:
    """``a, b, c and 3 more``."""
    return _names(values)


def names(values) -> str:
    """'a, b and 3 more', starting a sentence."""
    text = _names(values)
    return text[:1].upper() + text[1:]


def apart(low, high, other_low, other_high) -> bool:
    """Whether two boxes have no point in common."""
    size = float(np.max(np.subtract(other_high, other_low)))
    slack = 1e-9 * max(size, 1e-30)
    return bool(np.any(np.subtract(low, other_high) > slack)
                or np.any(np.subtract(other_low, high) > slack))


def outside(document, low, high, *, route) -> list[str]:
    """The refinements of *route* that do nothing in the box *low*, *high*.

    A refinement volume for ``snappy``, a size field with an end for ``gmsh``.
    """
    held = items(document)
    out = []
    if route == 'snappy':
        groups = _dig(document, 'castellation/refinementVolumes') or {}
        for path, item in held.items():
            row = path.startswith('geometry/') and (
                document['geometry'][path.split('/', 1)[1]])
            group = row and row.get('castellationGroup')
            group = groups.get(str(group)) if group not in (None, '') else None
            if group is None or _text(group.get('mode')) not in (
                    '', 'inside', 'distance'):
                continue
            reach = 0.0
            if _text(group.get('mode')) == 'distance':
                name = _text(group.get('groupName'))
                reach = max([_number(group.get('distance'), 1.0)]
                            + [_number(band.get('distance')) for _p, band in (
                                *_rows(group, 'bands'),
                                *_rows(document, 'castellation/volumeBands'))
                               if _text(band.get('groupName')) in ('', name)])
            if item.low is not None and apart(
                    np.subtract(item.low, reach), np.add(item.high, reach),
                    low, high):
                out.append(item.label)
        return out
    enabled = {f'{SIZE_FIELDS}/{key}' for key, row
               in (_dig(document, SIZE_FIELDS) or {}).items()
               if row.get('enabled', True)}
    enabled |= {f'{NATIVE_FIELDS}/{name}' for name, row
                in _named(_native(document)).items()
                if row.get('enabled', True)}
    return [item.label for path, item in held.items()
            if path in enabled and item.low is not None
            and apart(item.low, item.high, low, high)]
