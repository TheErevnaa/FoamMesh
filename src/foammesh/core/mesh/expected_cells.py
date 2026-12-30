"""About how many cells a snappyHexMesh mesh will have, before it is made.

DP-9420. For one choice only: how many ranks Auto takes for a small mesh. The
answer is meant to be too high rather than too low, since a small mesh on too
many ranks loses seconds and a large one on too few loses hours. Where the
settings do not tell (a refinement volume, a narrow gap, no geometry yet) there
is no answer, and Auto takes the cores as before.
"""
from __future__ import annotations

#: The faces of a body against those of the box round it: fins, holes and
#: both sides of a thin wall are more than its own box has.
SURFACE_SHARE = 3.0
#: Each level holds a quarter of the cells of the one below it.
ALL_LEVELS = 4.0 / 3.0


def _rows(document, name) -> list:
    rows = document.get(name) or {}
    return list(rows.values() if isinstance(rows, dict) else rows)


def expected(configuration: dict, background, bounds) -> int | None:
    """Cells of the finished mesh, or ``None`` when the settings do not tell.

    *background* is ``background_estimate.estimate``'s answer; *bounds* are
    ``(x0, x1, y0, y1, z0, z1)`` of the geometry in metres.
    """
    settings = (configuration or {}).get('castellation')
    if background is None or not settings or not bounds:
        return None
    cell = background.near_cell or background.cell
    if not background.cells or not cell or cell <= 0:
        return None
    if (_rows(settings, 'refinementVolumes')
            or int(settings.get('gapLevelIncrement') or 0)):
        return None
    level = 0
    for row in _rows(settings, 'refinementSurfaces'):
        if int(row.get('gapLevelIncrement') or 0):
            return None
        level = max(
            level, int(row.get('featureEdgeRefinementLevel') or 0),
            int((row.get('surfaceRefinement') or {}).get('maximumLevel') or 0))
    for row in _rows(settings, 'featureBands'):
        level = max(level, int(row.get('level') or 0))
    x, y, z = (float(bounds[2 * axis + 1]) - float(bounds[2 * axis])
               for axis in range(3))
    faces = SURFACE_SHARE * 2.0 * (x * y + y * z + z * x)
    fine = float(cell) / 2 ** level
    # Cells of a level beside the wall. The mesh is on one side of it; the
    # few walls with a mesh on both are within SURFACE_SHARE.
    thick = max(1, int(settings.get('nCellsBetweenLevels') or 1))
    return round(background.cells + ALL_LEVELS * thick * faces / fine ** 2)
