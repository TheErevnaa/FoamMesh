"""Transport-neutral authored extrusion options shared by UI and writers."""
from dataclasses import dataclass
from enum import Enum


class ExtrudeModel(Enum):
    PLANE = 'plane'
    WEDGE = 'wedge'


@dataclass
class ExtrudeOptions:
    model: ExtrudeModel
    thickness: str | None = None
    point: list | None = None
    axis: list | None = None
    angle: str | None = None


#: Dialog review API parity. What the Export 2D wedge dialog says under its
#: Direction field (``DirectionPicker.problem``) for an axis of 0, 0, 0; the
#: ``case.export.authored`` route refuses the same axis with it.
WEDGE_AXIS_ZERO = 'A direction cannot be 0, 0, 0.'


#: DP-8883. What the plane dialog says of a thickness of 0 or below.
THICKNESS_NOT_ABOVE_ZERO = 'Thickness must be above 0.'


def plane_thickness_problem(thickness) -> str:
    """Why a mesh cannot be extruded by *thickness*, or ``''``."""
    try:
        value = float(thickness)
    except (TypeError, ValueError):
        return THICKNESS_NOT_ABOVE_ZERO
    return '' if 0 < value < float('inf') else THICKNESS_NOT_ABOVE_ZERO


def wedge_axis_problem(axis) -> str:
    """The wedge dialog's sentence for a zero axis, or ``''``."""
    if axis is None:
        return ''
    try:
        values = [float(v) for v in axis]
    except (TypeError, ValueError):
        return ''
    return WEDGE_AXIS_ZERO if all(abs(v) < 1e-12 for v in values) else ''


def wedge_sides_problem(source, exposed, where: str = '') -> str:
    """Why a wedge cannot be made from *source* and *exposed*, or ``''``.

    DP-8000. Both sides of the wedge then become one boundary, which has no
    direction of its own, and extrudeMesh stops at a floating-point error. A
    mesh made from a plane does take the same boundary twice.
    """
    if not source or source != exposed:
        return ''
    place = f' for {where}' if where else ''
    return (f'P1 and P2 are both "{source}"{place}. A wedge needs two '
            'different boundaries: the one it is made from and the one on '
            'the other side of the mesh.')


def wedge_axis(poly_mesh, patch: str, point, axis, angle) -> list[float]:
    """*axis*, or the axis the other way round: the one that extrudes *patch*
    out of the mesh.

    DP-7486. ``extrudeMesh`` turns the patch about the axis by the right hand.
    Where that goes into the mesh and not out of it, every cell it makes is
    inside out. The wedge reaches half the angle to either side of the patch,
    so the same axis pointing the other way makes the same wedge, with its
    cells the right way out.

    Raises ``ValueError`` with the reason where neither way makes a wedge.
    """
    import numpy as np

    from foammesh.core.mesh.mesh_details import _Block, _blocks
    from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh

    mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
    found = [item for item in mesh.patches if item.name == patch]
    if not found or not found[0].n_faces:
        raise ValueError(f'the mesh has no faces on the boundary "{patch}" '
                         'to extrude from')
    axis = np.array([float(value) for value in axis])
    point = np.array([float(value) for value in point])
    low = high = area = reach = 0.0
    first = found[0].start_face
    for at, end in _blocks(first, first + found[0].n_faces):
        block = _Block(mesh.points, mesh.face_vertices, mesh.face_offsets,
                       at, end, point)
        turning = np.cross(axis, block.centres)
        swept = np.einsum('ij,ij->i', turning, block.area_vectors)
        low -= float(swept[swept < 0.0].sum())
        high += float(swept[swept > 0.0].sum())
        area += float(block.areas.sum())
        reach = max(reach, float(np.linalg.norm(turning, axis=1).max()))
    if max(low, high) <= 1e-6 * area * reach:
        raise ValueError(f'the wedge axis does not lie along the boundary '
                         f'"{patch}", so turning it makes no wedge')
    if min(low, high) > 1e-6 * max(low, high):
        raise ValueError(f'the boundary "{patch}" lies on both sides of the '
                         'wedge axis, so the wedge would be folded; put the '
                         'axis along its edge or outside it')
    return ([0.0 - value for value in axis.tolist()]
            if (low > high) != (float(angle) < 0.0) else axis.tolist())


# --------------------------------------------------------------------------- #
# The plane a 2D mesh lies in
# --------------------------------------------------------------------------- #

#: DP-7742. OpenFOAM works a 2D mesh out from the coordinate planes: an
#: ``empty`` side takes away every direction its faces point in, and a
#: ``wedge`` side turns the flow by its angle to the nearest coordinate plane
#: (``polyMesh::calcDirections``, ``wedgePolyPatch::calcGeometry``). How far
#: off one a side may stand, in degrees.
OFF_PLANE_DEGREES = 0.1

#: The code of the refusal of a side that stands further off.
SIDE_OFF_PLANE = 'side_off_coordinate_plane'

_PLANES = ('YZ', 'XZ', 'XY')


class SideOffPlaneError(ValueError):
    """A 2D mesh asked for from a boundary off the coordinate planes."""

    code = SIDE_OFF_PLANE


#: The refusal code of a 2D export that does not name one side, or one pair of
#: sides, for each region.
SIDES_NOT_EACH_REGION = 'extrusion_sides_not_each_region'


class RegionSidesError(ValueError):
    """A 2D export whose sides are not one entry for each region."""

    code = SIDES_NOT_EACH_REGION


class SameSidesError(RegionSidesError):
    """DP-8000. A wedge given the same boundary as both sides."""

    code = 'wedge_sides_same'


def area_vectors(mesh, patch):
    """The area vector of every face of *patch*."""
    import numpy as np
    rows = np.arange(patch.start_face, patch.end_face) - mesh.face_base
    first, last = mesh.face_offsets[rows], mesh.face_offsets[rows + 1]
    corners = mesh.points[mesh.face_vertices[first[0]:last[-1]]]
    sizes, starts = last - first, first - first[0]
    corners = corners - np.repeat(corners[starts], sizes, axis=0)
    following = np.arange(len(corners)) + 1
    following[starts + sizes - 1] = starts
    return 0.5 * np.add.reduceat(
        np.cross(corners, corners[following]), starts, axis=0)


def tilt(vectors) -> tuple[float, float]:
    """``(degrees, share)`` of faces with these area vectors.

    *degrees* is how far they stand off the coordinate planes they are
    nearest to (few faces, under 1 % of the area, are passed over), *share*
    how much of the area OpenFOAM reads along another direction.
    """
    import numpy as np
    sizes = np.abs(np.asarray(vectors, dtype=float))
    whole = float(sizes.sum())
    if not whole:
        return 0.0, 0.0
    nearest = sizes.argmax(axis=1)
    worst = stray = 0.0
    for axis in range(3):
        held = sizes[nearest == axis].sum(axis=0)
        beside = np.delete(held, axis)
        stray = max(stray, float(beside.max()) / whole)
        if held.sum() > 0.01 * whole:
            worst = max(worst, float(np.degrees(np.arctan2(
                np.linalg.norm(beside), held[axis]))))
    return worst, stray


def _spoken(values) -> str:
    # Rounded first: 4.5e-19 is a nought.
    return ' '.join(f'{round(float(value), 9) + 0.0:.4g}' for value in values)


def turn_onto_plane(normal) -> tuple[str, float, str]:
    """``(plane, degrees off it, how to turn the mesh onto it)``."""
    import numpy as np
    normal = np.asarray(normal, dtype=float)
    normal = normal / np.linalg.norm(normal)
    at = int(np.abs(normal).argmax())
    target = np.zeros(3)
    target[at] = 1.0 if normal[at] > 0 else -1.0
    axis = np.cross(normal, target)
    size = float(np.linalg.norm(axis))
    angle = float(np.degrees(np.arctan2(size, normal @ target)))
    if size:
        axis = axis / size
        if axis[int(np.abs(axis).argmax())] < 0:
            axis, angle = -axis, -angle
    return _PLANES[at], abs(angle), (
        f'Turn the mesh with Mesh → Rotate, {angle:.4g} degrees about the '
        f'direction {_spoken(axis)}')


def require_side_on_plane(poly_meshes, patch: str, model: ExtrudeModel
                          ) -> None:
    """Refuse a 2D mesh from a boundary OpenFOAM would read wrongly.

    DP-7742. The wedge was made about the chosen cut face wherever it stood
    and said to have passed; from a face at 20 degrees OpenFOAM turned the
    flow by 37.5 and 42.5 degrees where the sides stood at 17.5 and 22.5. The
    mesh is not turned here: the coordinates are the user's, and Rotate turns
    it with everything that belongs to it. *poly_meshes* are the pieces of the
    mesh; one that cannot be read, or has no such boundary, is not judged
    here.
    """
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_poly_mesh_boundary)
    found = []
    for poly_mesh in poly_meshes:
        try:
            mesh = read_poly_mesh_boundary(
                poly_mesh, layout_expectation='any')
        except (PolyMeshReadError, OSError, ValueError):
            return
        found += [area_vectors(mesh, item) for item in mesh.patches
                  if item.name == patch and item.n_faces]
    if not found:
        return
    vectors = np.concatenate(found)
    whole = vectors.sum(axis=0)
    size, area = float(np.linalg.norm(whole)), float(
        np.linalg.norm(vectors, axis=1).sum())
    wedge = model is ExtrudeModel.WEDGE
    plane, degrees, how = (turn_onto_plane(whole) if size
                           else ('', 0.0, ''))
    if wedge:
        if degrees <= OFF_PLANE_DEGREES:
            return
        why = ('OpenFOAM turns the flow at the two sides of a 2D wedge by '
               'their angle to that plane, which would be the wrong angle')
    else:
        if tilt(vectors)[0] <= OFF_PLANE_DEGREES:
            return
        why = ('OpenFOAM leaves out every direction the sides of a 2D mesh '
               'point in, which would be more than one')
        if size < area * float(np.cos(np.radians(OFF_PLANE_DEGREES))):
            raise SideOffPlaneError(
                f'The boundary "{patch}" is not flat, so no 2D mesh can be '
                f'made from it: {why}. Choose a flat boundary along the XY, '
                'XZ or YZ plane.')
    raise SideOffPlaneError(
        f'The boundary "{patch}" stands {degrees:.4g} degrees off the '
        f'{plane} plane, so no 2D mesh can be made from it: {why}. {how}, '
        'then make the 2D mesh again.')
