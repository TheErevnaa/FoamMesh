"""DP-7715. How cells grow from the bodies to the outer domain, and how many.

The largest size of a mesh comes from the bodies (their diagonal over 40, or
the largest size of the size field). An outer domain is hundreds of times
larger than they are, so that size kept through it gave millions of cells
nobody asked for. While the size is not one a person typed, cells grow with
the distance from the bodies instead. A typed size is kept as it is.

The arithmetic of the growth is ``resources/gmsh/farfield_primitives.growth``,
which the run reads too. No Qt, no facade.
"""
from __future__ import annotations

import math

import numpy as np

from foammesh.core.gmsh.sizing import size_in_run
from foammesh.core.mesh import snappy_farfield
from foammesh.core.mesh.farfield_spec import primitives

#: Tetrahedra Gmsh makes in a cube of the edge length asked for.
TETS_PER_CUBE = 5.0
#: Leaves of the size field looked at to tell how much of it is inside a body.
SAMPLES = 4000


def distances(points, low, high) -> np.ndarray:
    """How far each point is from the box round the bodies; 0 inside it."""
    points = np.asarray(points, dtype=float)
    away = np.maximum(np.maximum(np.asarray(low) - points,
                                 points - np.asarray(high)), 0.0)
    return np.sqrt((away ** 2).sum(axis=1))


def limit(growth: dict, away) -> np.ndarray:
    """The largest size at each distance from the bodies."""
    share = np.minimum(np.asarray(away, dtype=float) / growth['reach'], 1.0)
    return growth['near'] + share * (growth['far'] - growth['near'])


def of(farfield, bounds, near, gradation=None) -> dict:
    """The growth of the case, or ``{}`` when there is nothing to grow.

    ``bounds`` is in Gmsh's order. ``gradation`` is that of the size field,
    which goes on growing at its own rate where its largest size ends.
    """
    if bounds is None or not getattr(farfield, 'enabled', False):
        return {}
    spec = farfield.spec() if hasattr(farfield, 'spec') else farfield
    return primitives().growth(spec.resolve(bounds), bounds, near,
                               gradation) or {}


def _steps(start: float, end: float, first: float, count: int = 24):
    """Cell edges from *start* to *end*, small beside *start*."""
    total = abs(end - start)
    if total <= 0:
        return []
    ratio, edges, at, step = 1.25, [], 0.0, min(first, total)
    while at + step * 1.5 < total and len(edges) < 4 * count:
        at += step
        edges.append(at)
        step *= ratio
    sign = 1.0 if end > start else -1.0
    return [start + sign * value for value in (*edges, total)]


def _cells(primitive, low, high, first):
    """Centres and volumes of blocks that fill the outer domain."""
    outer = snappy_farfield.primitive_bounds(primitive)
    axes = []
    for axis in range(3):
        a, b = float(low[axis]), float(high[axis])
        inner = list(np.linspace(a, b, 7)) if b > a else [a]
        axes.append(np.array(
            _steps(a, min(a, outer[2 * axis]), first)[::-1] + inner
            + _steps(b, max(b, outer[2 * axis + 1]), first)))
    middle = [(edges[1:] + edges[:-1]) / 2 for edges in axes]
    width = [np.diff(edges) for edges in axes]
    centres = np.stack(np.meshgrid(*middle, indexing='ij'), -1).reshape(-1, 3)
    volumes = np.einsum('i,j,k->ijk', *width).ravel()
    keep = snappy_farfield.signed_distances(primitive, centres) < 0
    return centres[keep], volumes[keep]


def count(primitive, bounds, size: float, growth=None) -> int:
    """About how many cells fill the outer domain at *size*, grown or not."""
    low, high = bounds[:3], bounds[3:]
    if not growth:
        return int(TETS_PER_CUBE * primitive['volume'] / float(size) ** 3)
    centres, volumes = _cells(primitive, low, high, float(size))
    away = distances(centres, low, high)
    cells = volumes / limit(growth, away) ** 3
    # Only the box round the bodies is known here; they fill part of it.
    cells[away == 0] *= 0.5
    return int(TETS_PER_CUBE * float(cells.sum()))


def count_field(field, primitive, bounds, cap: float, growth=None,
                inside=None, floor: float = 0.0, factor: float = 1.0) -> int:
    """About how many cells the size field makes of the outer domain.

    *cap*, *floor* and *factor* are the largest size, the smallest and the
    size factor of the run (``size_in_run``); *inside* says which points lie in a
    body, where there is no mesh.
    """
    low, high = np.asarray(bounds[:3]), np.asarray(bounds[3:])

    def sized(points, sizes):
        if not growth:
            return size_in_run(sizes, cap, floor, factor)
        away = distances(points, low, high)
        if growth.get('fieldReach'):
            sizes = np.maximum(sizes, np.minimum(
                away / growth['fieldReach'], 1.0) * growth['far'])
        return size_in_run(np.minimum(sizes, limit(growth, away)),
                           growth['far'], floor, factor)

    leaves = field.leaf_centres()
    edges = field.leaf_edges()
    # The part of a leaf on the outer domain's boundary that is in it.
    share = np.clip(0.5 - snappy_farfield.signed_distances(
        primitive, leaves) / edges, 0.0, 1.0)
    held = share > 0
    each = np.zeros(len(leaves))
    each[held] = share[held] * (edges[held] / sized(
        leaves[held], np.asarray(field.leaves_size, float)[held])) ** 3
    total = float(each.sum())
    if inside is not None and total > 0:
        rng = np.random.default_rng(7715)
        some = rng.choice(len(leaves), SAMPLES, p=each / total)
        total *= 1.0 - float(np.mean(inside(leaves[some])))

    # Beyond the octree the field stays what it is on the octree's side.
    root = np.asarray(field.origin, float)
    end = root + field.length
    centres, volumes = _cells(primitive, root, end, field.length / 8)
    beyond = np.any((centres < root) | (centres > end), axis=1)
    centres, volumes = centres[beyond], volumes[beyond]
    if len(centres):
        edge = 1e-9 * field.length
        sizes = field.lookup(np.clip(centres, root + edge, end - edge))
        sizes = np.where(np.isfinite(sizes), sizes, cap)
        total += float((volumes / sized(centres, sizes) ** 3).sum())
    return int(TETS_PER_CUBE * total)


def note(farfield, bounds, size: float, growth: dict, *, factor=1.0,
         proposed=False) -> str:
    """What the page of the global size says about the outer domain."""
    if bounds is None or not getattr(farfield, 'enabled', False):
        return ''
    primitive = farfield.spec().resolve(bounds)
    if growth:
        text = (f'cells grow from {size:.4g} m at the bodies to '
                f'{growth["far"]:.4g} m at the outer domain')
        if not proposed:
            cells = count(primitive, bounds, size * factor,
                          scaled(growth, factor))
            text += (f', about {_rounded(cells):,} cells before any '
                     'refinement')
        return text + '; type a target size to keep one size throughout'
    grown = primitives().growth(primitive, bounds, size)
    if not grown:
        return ''
    cells = count(primitive, bounds, size * factor)
    fewer = count(primitive, bounds, size * factor, scaled(grown, factor))
    if cells < 4 * fewer or cells < 1_000_000:
        return ''
    return (f'the target size {size:.4g} m is kept through the whole outer '
            f'domain, about {_rounded(cells):,} cells; clear it to let cells grow away '
            f'from the bodies, about {_rounded(fewer):,} cells')


def _rounded(cells: int) -> int:
    """Two figures: the count is an estimate."""
    return int(float(f'{cells:.2g}'))


def scaled(growth: dict, factor: float) -> dict:
    if math.isclose(factor, 1.0):
        return growth
    return dict(growth, near=growth['near'] * factor,
                far=growth['far'] * factor)
