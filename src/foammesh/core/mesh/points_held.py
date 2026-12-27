"""Whether a finished mesh has cells where a point is.

DP-9211. A space the region detection counts as separate, on its own coarse
grid, can be open in the mesh: the refinement resolved the passage to it.
"""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def held(case_path, points) -> list | None:
    """For each of *points*, whether a cell of the mesh of *case_path* holds
    it; ``None`` where there is no mesh that can be read."""
    from foammesh.core.import_export import region_zones
    from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh

    try:
        mesh = read_poly_mesh(Path(case_path) / 'constant' / 'polyMesh',
                              layout_expectation='any')
        centres = region_zones._cell_centres(mesh)
        return [region_zones._cell_at(mesh, centres, point)[2]
                == region_zones.HELD for point in points]
    except Exception as error:  # noqa: BLE001 - only a mention
        logger.info('the mesh was not asked about the points: %s', error)
        return None
