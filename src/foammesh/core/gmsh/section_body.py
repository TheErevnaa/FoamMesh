"""DP-8940. The body a flat section flows round: its small holes.

An automatic size is a part of the diagonal of the model. In 3D the outer
domain is no part of it, but the outer edge of a section is, so an aerofoil of
1 m in a section of 16 x 10 m was meshed in cells of 472 mm, with 6 edges a
side. The holes are now what the size is taken from, near them, where

* they are not round: "Points per circle" divides a round one, however small;
* the box round them is at most ``SMALL`` of the diagonal of the section.

Away from them cells grow to the size there was before, and no further.

MEASURED (Gmsh 4.15.2, Coarse), edges on the holes and triangles in all, sized
by the section and by the holes: aerofoil 12 and 2,514, 86 and 5,006; plate of
100 x 60 mm with a bolt hole of 10 mm 12 and 1,840, 89 and 5,033; duct with
two cylinders 24 and 976, 50 and 2,096; plate with a window of 40 x 20 mm 42
and 1,502, 108 and 3,192. The last three need no more than they had. No Qt.
"""
from __future__ import annotations

import logging
import math

import numpy as np

logger = logging.getLogger(__name__)

#: The largest box round the holes, of the diagonal of the section.
SMALL = 0.1
#: How far the corners of a round hole may be off one radius, and how far in
#: the middle of its edges may lie: a polygon of seven sides or more.
ROUND, FLAT = 0.02, 0.9


def holes(triangles) -> list:
    """The corners of each hole of the flat *triangles*, in order."""
    triangles = np.asarray(triangles, float).reshape(-1, 3, 3)
    points = triangles.reshape(-1, 3)
    diagonal = float(np.linalg.norm(np.ptp(points, axis=0))) \
        if len(points) else 0.0
    if not diagonal:
        return []
    keys, at = np.unique(np.round(points / (1e-7 * diagonal)).astype(np.int64),
                         axis=0, return_inverse=True)
    corners = keys * (1e-7 * diagonal)
    middle = corners - corners.mean(axis=0)
    _values, axes = np.linalg.eigh(middle.T @ middle)       # the plane
    if np.abs(middle @ axes[:, 0]).max() > 1e-5 * diagonal:
        return []
    flat = middle @ axes[:, 1:]
    rows = at.reshape(-1, 3)
    turned = _area(flat[rows]) < 0
    rows[turned] = rows[turned][:, ::-1]
    edges = {(int(a), int(b)) for k in range(3)
             for a, b in zip(rows[:, k], rows[:, (k + 1) % 3]) if a != b}
    after = {a: b for a, b in edges if (b, a) not in edges}
    found = []
    while after:
        start, node = after.popitem()
        loop = [start]
        while node in after:
            loop.append(node)
            node = after.pop(node)
        if len(loop) > 2 and _area(flat[loop][None])[0] < -1e-9 * diagonal**2:
            found.append(corners[loop])
    return found


def _area(loops) -> np.ndarray:
    """The area of each polygon ``(n, corners, 2)``; below 0 clockwise."""
    x, y = loops[..., 0], loops[..., 1]
    return (x * np.roll(y, -1, 1) - np.roll(x, -1, 1) * y).sum(axis=1) / 2


def is_round(loop) -> bool:
    centre = (loop.max(axis=0) + loop.min(axis=0)) / 2
    away = np.linalg.norm(loop - centre, axis=1)
    inside = np.linalg.norm(
        (loop + np.roll(loop, -1, axis=0)) / 2 - centre, axis=1)
    radius = away.max()
    return bool(away.min() > (1 - ROUND) * radius
                and inside.min() > FLAT * radius)


def of_triangles(triangles) -> tuple | None:
    """The box round what the section is sized by, in Gmsh's order."""
    found = [loop for loop in holes(triangles) if not is_round(loop)]
    if not found:
        return None
    points = np.concatenate(found)
    low, high = points.min(axis=0), points.max(axis=0)
    whole = np.ptp(np.asarray(triangles, float).reshape(-1, 3), axis=0)
    if math.dist(low, high) > SMALL * float(np.linalg.norm(whole)):
        return None
    return (*map(float, low), *map(float, high))


#: ``{'last': ((case, signature of the surfaces), box or None)}``
_FOUND: dict = {}


def of_case(case_path) -> tuple | None:
    """:func:`of_triangles` of the prepared surfaces of the case."""
    from foammesh.core.sizing import service, staging

    from .execution import has_built_model
    try:
        if case_path is None or has_built_model(case_path):
            return None
        key = str(case_path), service.prepared_surfaces(case_path)[0]
        found = _FOUND.get('last')
        if not key[1] or found is None or found[0] != key:
            found = key, of_triangles(np.concatenate([
                triangles for item in service.stage_case(case_path)[0]
                for _name, triangles in staging.staged_solids(item.path)]))
            _FOUND['last'] = found
        return found[1]
    except Exception:                                       # noqa: BLE001
        logger.info('the holes of the section could not be read',
                    exc_info=True)
        return None


def of_project(db, case_path) -> tuple | None:
    """:func:`of_case` where the case meshes a flat section."""
    from foammesh.core.engine.registry import (
        ENGINE_REGISTRY, configured_engine_id)

    try:
        section = getattr(ENGINE_REGISTRY.get(configured_engine_id(db)),
                          'meshes_a_section', None)
    except LookupError:
        return None
    return of_case(case_path) if section is not None and section(db) else None


def diagonal_of_project(db, case_path) -> float | None:
    box = of_project(db, case_path)
    return math.dist(box[:3], box[3:]) if box else None


def squares(bounds, growth, factor: float = 1.0) -> float:
    """How many squares of the size there each part of the section holds.

    ``bounds`` is the box of the section, in Gmsh's order. Gmsh also spreads
    the size of the edges inwards, so cells stay small further out than the
    growth asks: with half the way to the nearest side the count was within
    35 % of the mesh on the aerofoil, a slot and a duct.
    """
    from . import domain_growth

    low, high = np.asarray(growth['low']), np.asarray(growth['high'])
    axes = sorted(range(3), key=lambda k: bounds[k + 3] - bounds[k])[1:]
    edges = [np.array(
        domain_growth._steps(low[k], min(low[k], bounds[k]),
                             growth['near'])[::-1]
        + list(np.linspace(low[k], high[k], 7))
        + domain_growth._steps(high[k], max(high[k], bounds[k + 3]),
                               growth['near'])) for k in axes]
    x, y = np.meshgrid(*((e[1:] + e[:-1]) / 2 for e in edges), indexing='ij')
    side = min(min(low[k] - bounds[k], bounds[k + 3] - high[k]) for k in axes)
    growth = dict(growth, reach=max(growth['reach'], side / 2))
    points = np.tile(low.astype(float), (x.size, 1))
    points[:, axes[0]], points[:, axes[1]] = x.ravel(), y.ravel()
    away = domain_growth.distances(points, low, high)
    areas = np.outer(*(np.diff(e) for e in edges)).ravel()
    held = areas / (domain_growth.limit(growth, away) * factor) ** 2
    held[away == 0] *= 0.5                  # the holes fill part of their box
    return float(held.sum())


def growth(box, near: float, far: float) -> dict:
    """How cells grow from the holes in *box*, as to an outer domain."""
    from foammesh.core.mesh.farfield_spec import primitives

    return {'low': list(box[:3]), 'high': list(box[3:]), 'near': near,
            'far': far, 'reach': (far - near) / primitives().GROWTH_RATE}
