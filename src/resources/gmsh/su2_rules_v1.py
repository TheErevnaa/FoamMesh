"""What an SU2 file cannot hold, said by name before one is written.

DP-8892, DP-8893, DP-8894. An SU2 file is one zone, and a two-dimensional one
holds x and y of its points and nothing else. A section in the XZ or YZ plane
was written as a line and called a mesh, a section about another axis was
handed over as if it turned about x, and a solid body went into the zone of
the fluid. Read by the runner, the session and the application, so that all of
them refuse in the same words. The standard library only.
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

try:
    from quantities import aligned, names_text
except ImportError:         # the application loads this file by its path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from quantities import aligned, names_text

#: Of the longest side of the section, and the slack OpenCASCADE gives a box.
FLAT, SLACK = 1e-6, 2.5e-7
_PLANES = {0: 'YZ', 1: 'XZ'}


def _spread(name, low, high) -> str:
    first, last = aligned((low, high))
    return f'{name} runs from {first} to {last} m'


def section_problem(bounds, mode: str = '', axis: str = 'x') -> str:
    """Why the section in *bounds* cannot be an SU2 mesh, or ``''``.

    *bounds* are ``(xmin, ymin, zmin, xmax, ymax, zmax)`` in metres, *mode*
    the mesh dimension of the job and *axis* the axis a section is revolved
    about. A section in any plane parallel to XY is good: SU2 does not read z.
    """
    values = [float(value) for value in bounds or ()]
    if len(values) != 6:
        return ''
    low, high = values[:3], values[3:]
    sizes = [after - before for before, after in zip(low, high)]
    margin = FLAT * max(sizes) + SLACK
    if sizes[2] > margin:
        flat = [_PLANES[one] for one in (0, 1) if sizes[one] <= margin]
        where = (f'lies in the {flat[0]} plane' if len(flat) == 1 else
                 'is not parallel to the XY plane ('
                 + _spread('z', low[2], high[2]) + ')')
        what = 'would have no area' if flat else 'would be out of shape'
        return (f'the section {where}, and SU2 reads x and y only, so its '
                f'mesh {what}. Rotate the geometry into the XY plane and '
                'mesh again.')
    if str(mode) != 'axisymmetric':
        return ''
    if str(axis or 'x').lower() != 'x':
        return (f'the wedge axis is {str(axis).lower()}, and SU2 revolves a '
                'mesh about the x axis only. Rotate the geometry so that its '
                'axis is the x axis and the section lies above it, set the '
                'wedge axis to x, and mesh again.')
    if low[1] < -margin:
        return ('the section goes below the x axis ('
                + _spread('y', low[1], high[1]) + '), and SU2 revolves a '
                'mesh about that axis: an axisymmetric section has to lie at '
                'y = 0 or above. Move or rotate the geometry and mesh again.')
    return ''


def solid_problem(solid, volumes) -> str:
    """Why these bodies cannot be one SU2 mesh, or ``''``.

    *solid* are the names of the solid ones among *volumes*, the names of all
    that is meshed. Bodies that are all solid, or all fluid, are one zone.
    """
    volumes = {str(name) for name in volumes or ()}
    named = sorted({str(name) for name in solid or ()} & volumes)
    if not named or len(named) == len(volumes):
        return ''
    many = len(named) > 1
    return ('SU2 is written by Gmsh as one zone, so the solid '
            + ('bodies ' if many else 'body ') + names_text(named)
            + ' would reach it as part of the fluid, with no boundary '
            'between them. Export OpenFOAM for a multi-region case, or take '
            + ('these bodies' if many else 'this body')
            + ' out of the mesh and mesh again.')


def _signed_area(gmsh, tag) -> float:
    """Of the first element of a surface that has an area, seen from +z."""
    types, _tags, nodes = gmsh.model.mesh.getElements(2, tag)
    for kind, held in zip(types, nodes):
        _name, _dim, _order, width, _local, corners = (
            gmsh.model.mesh.getElementProperties(int(kind)))
        for at in range(0, min(len(held), 50 * width), width):
            points = [gmsh.model.mesh.getNode(int(node))[0]
                      for node in held[at:at + corners]]
            area = sum(a[0] * b[1] - b[0] * a[1] for a, b
                       in zip(points, points[1:] + points[:1])) / 2.0
            if area:
                return area
    return 0.0


@contextmanager
def counter_clockwise(gmsh):
    """The elements of a section run counter-clockwise while this is open.

    DP-8894. They run as the face was drawn, and a section drawn the other
    way round went to SU2 with a negative area. The mesh is put back.
    """
    turned = []
    if not any(len(tags) for _dim, one in gmsh.model.getEntities(3)
               for tags in gmsh.model.mesh.getElements(3, one)[1]):
        turned = [(2, tag) for _dim, tag in gmsh.model.getEntities(2)
                  if _signed_area(gmsh, tag) < 0]
    if turned:                      # none named would mean all of them
        gmsh.model.mesh.reverse(turned)
    try:
        yield
    finally:
        if turned:
            gmsh.model.mesh.reverse(turned)
