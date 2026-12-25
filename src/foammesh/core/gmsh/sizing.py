"""Global sizing derivation, bounds-aware and never silently degrading.

The pipeline this replaces carried a bookkeeping helper that returned ``None``
for years without anyone noticing, so every derived size fell back to a
constant. Every derivation here records where its value came from, and any
degradation appends a warning that travels with the job.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

CALCULATION_VERSION = 'gmsh.sizing.v1'

#: Target element size as a fraction of the bounding-box diagonal when the
#: user has not chosen one. Measured over the catalogue: a divisor of 40 gives
#: 8k-47k cells, which meshes in seconds and passes checkMesh on all fifteen.
DEFAULT_DIAGONAL_DIVISOR = 40.0

#: No fixed element cap (2026-10-01: a mesh may go beyond 150 M cells when
#: the RAM holds it). A size is refused only when the mesh it asks for needs
#: more RAM than is free (``resource_budget.mesher_memory_refusal``). This
#: only keeps a runaway estimate a finite integer.
ESTIMATE_CEILING = 10 ** 15

#: Plan 30 WP12. The Gmsh field each combiner choice becomes. The runner used
#: to hard-code ``Min``, so a user asking a size field to *coarsen* a region
#: was outvoted by every other field in the list and nothing said why.
FIELD_COMBINERS = {'min': 'Min', 'max': 'Max'}


#: Plan 48 D4 (DP-2952). ``Mesh.MeshSizeExtendFromBoundary``: choice -> the
#: Gmsh number, the whole set Gmsh has.
from foammesh.db.configurations_schema import (  # noqa: E402
    GMSH_SIZE_EXTENSION_CODES as EXTEND_FROM_BOUNDARY, gmshCode, gmshJobCode)


class SizingError(ValueError):
    pass


class NoSizeKnown(SizingError):
    """No size is typed and there is no geometry to take one from."""


@dataclass(frozen=True)
class GlobalSizing:
    target_size: float
    minimum_size: float
    size_factor: float
    from_curvature: int
    from_points: bool
    #: Plan 48 D4 (DP-2952). The Gmsh number, one of
    #: :data:`EXTEND_FROM_BOUNDARY` (0, 1, 2, -2, -3); it was on/off.
    extend_from_boundary: int
    #: Plan 30 WP12. 'min' or 'max': which Gmsh field folds the size fields
    #: into the single background field. Always Min before this.
    field_combiner: str = 'min'
    #: Plan 31 FC-B. The curve-discretisation floors. Gmsh's own defaults
    #: (7, 3, 0, off) so an untouched case meshes exactly as before.
    minimum_circle_points: int = 7
    minimum_curve_points: int = 3
    #: Plan 31 FC-C. Gmsh's barycentric subdivision, which MEASURED as a
    #: refinement rather than a change of family -- 415 tetrahedra became
    #: 1660 tetrahedra on a one-metre box, behind the same 260 boundary
    #: triangles -- so it travels with the sizing rather than the cell shape.
    barycentric_refinement: bool = False
    #: Where each value came from: 'configured' or 'derived'.
    sources: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    calculation_version: str = CALCULATION_VERSION
    #: DP-8940. How cells grow from the holes a flat section is sized by.
    section_growth: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            'targetSize': self.target_size,
            'minimumSize': self.minimum_size,
            'sizeFactor': self.size_factor,
            'fromCurvature': self.from_curvature,
            'fromPoints': self.from_points,
            'extendFromBoundary': gmshJobCode(self.extend_from_boundary),
            'fieldCombiner': self.field_combiner,
            'minimumCirclePoints': self.minimum_circle_points,
            'minimumCurvePoints': self.minimum_curve_points,
            'barycentricRefinement': self.barycentric_refinement,
            'sources': dict(self.sources),
            'warnings': list(self.warnings),
            'calculation_version': self.calculation_version,
        }


def bounding_box_diagonal(bbox) -> float | None:
    """Diagonal length of a bounding box, or ``None`` when it is unusable.

    Returning ``None`` rather than a plausible number is deliberate: callers
    must warn about the fallback instead of quietly meshing at the wrong scale.
    """
    if bbox is None:
        return None
    try:
        spans = (
            float(bbox.xmax) - float(bbox.xmin),
            float(bbox.ymax) - float(bbox.ymin),
            float(bbox.zmax) - float(bbox.zmin),
        )
    except (AttributeError, TypeError, ValueError):
        return None
    if not all(math.isfinite(item) for item in spans):
        return None
    diagonal = math.sqrt(sum(item * item for item in spans))
    return diagonal if diagonal > 0 else None


def size_in_run(sizes, largest: float = 0.0, smallest: float = 0.0,
                factor: float = 1.0):
    """DP-8634. The size Gmsh meshes with where *sizes* are asked for.

    ``Mesh.MeshSizeMax`` and ``MeshSizeMin`` bound it, the smallest never
    above the largest, as below; ``MeshSizeFactor`` then scales it. The one
    place the estimates take it from.
    """
    import numpy as np
    sizes = np.asarray(sizes, float)
    if largest > 0:
        sizes = np.minimum(sizes, largest)
        smallest = min(smallest, largest)
    if smallest > 0:
        sizes = np.maximum(sizes, smallest)
    return sizes * (factor if factor > 0 else 1.0)


def derive_global_sizing(values: dict, bbox=None,
                         diagonal_divisor: float | None = None,
                         curvature_default: int | None = None,
                         *, check_memory: bool = True, bodies=None,
                         section_body=None
                         ) -> GlobalSizing:
    """Turn persisted sizing values into the numbers the runner will set.

    Plan 40 UXA1. ``diagonal_divisor`` is what an unset target size divides
    the bounding diagonal by: the Mesh size choice (core/sizing/derive.py).
    ``check_memory`` refuses a size the machine cannot mesh *now*; a reader
    asking what size a finished mesh was asked for passes False, because the
    free RAM of the moment says nothing about a request already made.
    ``bodies`` gives the volume and the area of the closed bodies, or
    ``None``; asked only for a size the box round them is too large for.
    ``section_body`` gives the box round the holes a flat section is sized by
    (``section_body.py``), or ``None``; asked only for a size left on Auto.
    """
    divisor = float(diagonal_divisor or DEFAULT_DIAGONAL_DIVISOR)
    values = dict(values or {})
    warnings: list[str] = []
    sources: dict[str, str] = {}
    diagonal = bounding_box_diagonal(bbox)

    section_growth: dict = {}
    target = _positive(values.get('targetSize'))
    if target is None:
        if diagonal is None:
            raise NoSizeKnown(
                'a target element size is required: it could not be derived '
                'because the geometry has no usable bounding box')
        target = diagonal / divisor
        sources['targetSize'] = 'derived'
        box = section_body() if section_body is not None else None
        # DP-614: the number itself, because this is where the Global
        # Sizing page tells the user what "Auto" came to.
        if box is None:
            warnings.append(
                f'target size {target:.4g} m derived from the bounding-box '
                f'diagonal ({diagonal:.6g} m / {divisor:g}); '
                'type a size to override it')
        else:                                               # DP-8940
            from .section_body import growth

            across, far = math.dist(box[:3], box[3:]), target
            target = across / divisor
            section_growth = growth(box, target, far)
            warnings.append(
                f'target size {target:.4g} m derived from the diagonal of '
                f'the holes ({across:.6g} m / {divisor:g}), growing to '
                f'{far:.4g} m away from them; type a size to override it')
    else:
        sources['targetSize'] = 'configured'

    minimum = _positive(values.get('minimumSize'))
    if minimum is None:
        minimum = target / 10.0
        sources['minimumSize'] = 'derived'
    else:
        sources['minimumSize'] = 'configured'
    if minimum > target:
        warnings.append(
            f'minimum size {minimum:.6g} exceeded the target {target:.6g}; '
            'clamped to the target')
        minimum = target
        sources['minimumSize'] = 'clamped'

    factor = _positive(values.get('sizeFactor')) or 1.0
    # Plan 48 DP-3005 / DP-2952. The range is Gmsh's own, read from the option
    # catalogue so the page and the catalogue cannot disagree again.
    from foammesh.core.gmsh import option_catalogue
    factor_option = option_catalogue.get('Mesh.MeshSizeFactor')
    low = 0.001 if factor_option.minimum is None else factor_option.minimum
    high = 1000.0 if factor_option.maximum is None else factor_option.maximum
    if not low <= factor <= high:
        raise SizingError(f'sizeFactor {factor} is outside {low:g}-{high:g}')

    # UXA1: unset means the Mesh size choice's points per circle; a typed
    # value (including zero) is never replaced.
    typed_curvature = values.get('fromCurvature')
    if typed_curvature is None:
        curvature = int(curvature_default if curvature_default is not None
                        else 12)
    else:
        curvature = int(typed_curvature or 0)
    if not 0 <= curvature <= 50:
        raise SizingError(f'fromCurvature {curvature} is outside 0-50')

    if diagonal is not None and check_memory:
        estimate = _element_estimate(bbox, target * factor)
        from foammesh.support.resource_budget import mesher_memory_refusal

        refusal = mesher_memory_refusal('gmsh', estimate)
        held = bodies() if refusal is not None and bodies else None
        if held is not None:
            # DP-8875. A bent pipe or a shell fills little of its box.
            estimate = min(estimate, _elements_in(*held, target * factor))
            refusal = mesher_memory_refusal('gmsh', estimate)
        if refusal is not None:
            raise SizingError(
                f'a target size of {target * factor:.6g} m across a '
                f'{diagonal:.6g} m domain asks for roughly {estimate:,} '
                f'elements: {refusal}; increase the target size or refine '
                'locally with a size field')

    combiner = str(getattr(values.get('fieldCombiner', 'min'),
                           'value', values.get('fieldCombiner', 'min'))
                   or 'min').split('.')[-1].lower()
    if combiner not in FIELD_COMBINERS:
        raise SizingError(
            f'unknown field combiner {combiner!r}; expected one of '
            + ', '.join(sorted(FIELD_COMBINERS)))

    circle_points = _bounded(values, 'minimumCirclePoints', 7, 3, 200)
    curve_points = _bounded(values, 'minimumCurvePoints', 3, 2, 200)
    # Plan 31 FC-B measured that a per-turn floor drives the curvature
    # adaptation on its own (annulus 17,697 -> 83,490 elements). That floor
    # was Mesh.MinimumElementsPerTwoPi, the older name of
    # Mesh.MeshSizeFromCurvature; Plan 48 DP-3035 left one control for it,
    # ``fromCurvature``, and migrateDocument moves a stored old value there.

    return GlobalSizing(
        target_size=target, minimum_size=minimum, size_factor=factor,
        from_curvature=curvature,
        from_points=bool(values.get('fromPoints', True)),
        extend_from_boundary=_extension(values.get('extendFromBoundary')),
        field_combiner=combiner,
        minimum_circle_points=circle_points,
        minimum_curve_points=curve_points,
        barycentric_refinement=bool(values.get('barycentricRefinement',
                                               False)),
        sources=sources, warnings=tuple(warnings),
        section_growth=section_growth)


def refuse_section_memory(bbox, sizing, recombine: bool, split: bool,
                          subdivision: int) -> None:
    """DP-8933. ``check_memory`` of a flat section: it is meshed in cells of
    an area, and was refused for the tetrahedra of a cube on its diagonal."""
    from foammesh.support.resource_budget import mesher_memory_refusal

    one, other = _section(bbox)
    size = sizing.target_size * sizing.size_factor
    grown = ' at the holes' if sizing.section_growth else ''
    estimate = section_cells(bbox, sizing, recombine, split, subdivision)
    refusal = mesher_memory_refusal('gmsh', estimate)
    if refusal is not None:
        raise SizingError(
            f'a target size of {size:.6g} m{grown} on a section of {one:.6g} m by '
            f'{other:.6g} m asks for roughly {estimate:,} cells: {refusal}; '
            'increase the target size or refine locally with a size field')


def _section(bbox) -> list:
    spans = [abs(float(getattr(bbox, f'{axis}max'))
                 - float(getattr(bbox, f'{axis}min'))) for axis in 'xyz']
    return sorted(spans)[1:]


def section_cells(bbox, sizing, recombine: bool, split: bool,
                  subdivision: int) -> int:
    """About how many cells a flat section gets of the sizes asked for."""
    one, other = _section(bbox)
    size = sizing.target_size * sizing.size_factor
    if sizing.barycentric_refinement and not subdivision:
        subdivision = 3
    held = one * other / size ** 2
    if sizing.section_growth:                               # DP-8940
        from .section_body import squares

        held = squares([float(getattr(bbox, f'{axis}{end}'))
                        for end in ('min', 'max') for axis in 'xyz'],
                       sizing.section_growth, sizing.size_factor)
    cells = held * cells_per_square(recombine, split, subdivision)
    return int(min(cells, float(ESTIMATE_CEILING)))


def cells_per_square(recombine: bool, split: bool, subdivision: int) -> float:
    """The cells Gmsh makes on a square of the size asked for.

    DP-8933. MEASURED with Gmsh 4.15.2 on a rectangle, Frontal-Delaunay:
    triangles 2.33, all quadrangles 7.0 (three of each triangle), recombined
    1.17, recombined and subdivided 4.65 (four of each quadrangle).
    """
    triangles = 4 / math.sqrt(3)
    if not recombine:
        return triangles * (3 if subdivision in (1, 3) else 1)
    if split:
        return triangles
    return triangles / 2 * (4 if subdivision == 1 else 1)


def _extension(value) -> int:
    """``Mesh.MeshSizeExtendFromBoundary`` as Gmsh takes it (DP-2952)."""
    try:
        return gmshCode(value, EXTEND_FROM_BOUNDARY, 1)
    except ValueError as error:
        raise SizingError(f'extend sizes from the boundary: {error}') from None


def _bounded(values: dict, key: str, default: int, low: int, high: int) -> int:
    """An integer within its range, or a refusal naming the range."""
    raw = values.get(key, default)
    if raw is None or raw == '':
        return default
    try:
        number = int(raw)
    except (TypeError, ValueError):
        raise SizingError(f'{key} must be a whole number, not {raw!r}') from None
    if not low <= number <= high:
        raise SizingError(f'{key} {number} is outside {low}-{high}')
    return number


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _element_estimate(bbox, size: float) -> int:
    """The most tetrahedra of this size the box *bbox* holds.

    DP-8875. This was a cube on the diagonal of the box. MEASURED: a pipe of
    1 m by 20 mm at 1 mm was refused for 6 thousand million elements, and
    Gmsh makes 1.4 million of it.
    """
    if size <= 0:
        return ESTIMATE_CEILING
    cubes = 6.0
    for axis in 'xyz':
        span = float(getattr(bbox, f'{axis}max')) - float(
            getattr(bbox, f'{axis}min'))
        cubes *= max(abs(span) / size, 1.0)
    return int(min(cubes, float(ESTIMATE_CEILING)))


def _elements_in(volume: float, area: float, size: float) -> int:
    """The tetrahedra in closed bodies. The area counts where a wall is
    thinner than one of them."""
    if size <= 0:
        return ESTIMATE_CEILING
    return int(min(6.0 * volume / size ** 3 + 3.0 * area / size ** 2,
                   float(ESTIMATE_CEILING)))
