"""DP-9128: the drawn shapes whose surface the background grid never meets.

MEASURED on OpenFOAM 13, one core and two: snappyHexMesh meshes on without a
word. A zone shape beyond the grid gives a cell zone with no cells; one round
the whole grid gives a zone of every cell and no face of its own.

Only what is certain is said: a shape is beyond the grid when their extents
are apart, and round it when it holds all eight corners.
"""
from __future__ import annotations

import re

import numpy as np

_NOT_FOUND = re.compile(r'Problem : did not find patch (\S+)')


def primitive_of(shape, point1, point2, radius) -> dict | None:
    """The shape in the terms of ``snappy_farfield``."""
    low, high = np.asarray(point1, float), np.asarray(point2, float)
    if shape in ('hex', 'hex6'):
        corner = np.minimum(low, high)
        return {'shape': 'box', 'origin': corner.tolist(),
                'span': np.abs(high - low).tolist()}
    if shape == 'sphere':
        return {'shape': 'sphere', 'centre': low.tolist(),
                'radius': float(radius)}
    length = float(np.linalg.norm(high - low))
    if shape != 'cylinder' or not length:
        return None
    return {'shape': 'cylinder', 'base': low.tolist(), 'length': length,
            'axis': ((high - low) / length).tolist(),
            'centre': ((low + high) / 2).tolist(), 'radius': float(radius)}


def place(primitive, bounds) -> str:
    """``beyond`` the box *bounds*, ``round`` all of it, or ``''``."""
    from foammesh.core.mesh.snappy_farfield import (
        primitive_bounds, signed_distances)

    held = primitive_bounds(primitive)
    if any(held[2 * axis] >= bounds[2 * axis + 1]
           or held[2 * axis + 1] <= bounds[2 * axis] for axis in range(3)):
        return 'beyond'
    corners = [(x, y, z) for x in bounds[:2] for y in bounds[2:4]
               for z in bounds[4:6]]
    return 'round' if (signed_distances(primitive, corners) < 0).all() else ''


def warnings(builder, bounds) -> list[str]:
    """What to say of the shapes *builder* writes, on the grid *bounds*."""
    from foammesh.core.mesh.zone_names import shape_word

    if bounds is None:
        return []
    written, bounding = None, builder._bounding_hex6_key()
    read, said = builder._item_value, []
    for key, row in builder._elements('geometry').items():
        shape = read(row, 'shape')
        if (read(row, 'gType') != 'volume' or str(key) == str(bounding)
                or shape not in ('hex', 'hex6', 'sphere', 'cylinder')):
            continue
        if written is None:
            written = builder._geometry_dictionary()
        name = str(read(row, 'name', f'volume_{key}'))
        if shape_word(name) not in written:
            continue                                   # asked for nothing
        primitive = primitive_of(shape, row.vector('point1'),
                                 row.vector('point2'),
                                 read(row, 'radius', 1.0))
        where = place(primitive, bounds) if primitive else ''
        zone = read(row, 'cfdType', 'none') == 'cellZone'
        if where == 'beyond':
            said.append(
                f'The shape {name} lies wholly outside the background grid, '
                + ('so its cell zone will have no cells. ' if zone
                   else 'so it changes nothing in the mesh. ')
                + 'Move it into the grid, enlarge the grid on 4. Base grid, '
                'or delete the shape.')
        elif where == 'round' and zone and not builder._cylinder_bore(row):
            said.append(
                f'The shape {name} is larger than the whole background grid, '
                'so its cell zone will take every cell and have no surface of '
                'its own. Make the shape smaller, or enlarge the grid on '
                '4. Base grid.')
    return said


def patch_not_found(cause: str) -> str:
    """snappyHexMesh's stop on a boundary it lost, in words, else ``''``."""
    found = _NOT_FOUND.search(str(cause or ''))
    if found is None:
        return ''
    name = found.group(1).removesuffix('_slave')
    return (f'OpenFOAM did not find the boundary of {name} in the mesh. Check '
            f'the shape or surface {name}: its size, its place in the '
            'background grid and what it is used for. Then run the step again.')
