"""Where an exported mesh lies, held against what the project says of it.

DP-7740. Mesh > Scale / Translate / Rotate moves the mesh and leaves the
geometry, and every number typed on it, where they are
(``core/mesh/transform_record``). A step of the export that reads such a
number has to carry it to where the mesh is now, and the final check has to
see when one did not: this module holds both.
"""
from __future__ import annotations

import contextlib
from pathlib import Path

import numpy as np

from foammesh.core.mesh import moved_pairs, transform_record
from foammesh.core.mesh.extrusion_options import (
    OFF_PLANE_DEGREES, area_vectors, tilt, turn_onto_plane)
from foammesh.core.quantities import place_text
from foammesh.support.utils import replace_retrying

#: What the mesh's own ``points`` is called while the case is put back where
#: the geometry is (``in_geometry_frame``).
MOVED_POINTS = 'points.foammesh-moved'

#: A region mesh whose cells are not around its region's inside point.
REGION_ELSEWHERE = 'region_point_elsewhere'

#: A pair whose sides its own distance or turn does not bring together.
PAIR_APART = 'periodic_pair_apart'

#: The sides of a 2D mesh, off the coordinate planes OpenFOAM reads them by.
FLAT_SIDES_ASKEW = 'flat_sides_askew'


@contextlib.contextmanager
def in_geometry_frame(poly_meshes, matrix):
    """The meshes *poly_meshes*, back where the geometry is, for one step.

    ``createZones`` picks cells by boxes, cylinders, balls and closed
    surfaces typed in the geometry's place. A turned box is no box to
    OpenFOAM and a ball scaled apart is no ball, so the mesh is taken to the
    volumes and not the volumes to the mesh. The mesh's own ``points`` file
    is set aside meanwhile and put back byte for byte, whatever happens.
    """
    if transform_record.is_identity(matrix):
        yield
        return
    from foammesh.core.mesh.poly_mesh_boundary import read_points

    back = np.linalg.inv(np.asarray(matrix, dtype=float))
    aside = []
    try:
        for poly_mesh in map(Path, poly_meshes):
            points = read_points(poly_mesh) @ back[:3, :3].T + back[:3, 3]
            own = next(path for path in (poly_mesh / 'points',
                                         poly_mesh / 'points.gz')
                       if path.is_file())
            kept = poly_mesh / (MOVED_POINTS + own.suffix)
            replace_retrying(own, kept)
            aside.append((kept, own))
            with (poly_mesh / 'points').open(
                    'w', encoding='ascii', newline='\n') as stream:
                stream.write(
                    'FoamFile\n{\n    format      ascii;\n    class       '
                    'vectorField;\n    object      points;\n}\n\n'
                    f'{len(points)}\n(\n')
                np.savetxt(stream, points, fmt='(%.17g %.17g %.17g)')
                stream.write(')\n')
        yield
    finally:
        refused = []
        for kept, own in aside:
            try:
                points = own.parent / 'points'
                if own != points and points.exists():
                    replace_retrying(points, own)
                replace_retrying(kept, own)
            except OSError as error:      # DP-8011: the other regions return
                refused.append(error)
        if refused:
            raise refused[0]


# --------------------------------------------------------------------------- #
# A region's own point
# --------------------------------------------------------------------------- #

def _boundary(poly_mesh):
    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_poly_mesh_boundary)
    try:
        return read_poly_mesh_boundary(poly_mesh, layout_expectation='any')
    except (PolyMeshReadError, OSError, ValueError):
        return None


def _around(mesh, point) -> tuple[float, float]:
    """``(filled, distance)`` of *point* and the closed boundary of *mesh*.

    The boundary of a mesh closes it, so the part of the sphere it fills
    seen from a point is 1 inside and 0 outside (a half on a face); a sheet
    inside the mesh has two sides and cancels. *distance* is to the nearest face
    corner, less the longest edge of a face there: at or below zero, the
    point lies on the boundary as far as this can tell.
    """
    point = np.asarray(point, dtype=float)
    offsets, corners = mesh.face_offsets, mesh.points[mesh.face_vertices]
    sizes = np.diff(offsets)
    middle = np.add.reduceat(corners, offsets[:-1], axis=0) / sizes[:, None]
    following = np.arange(corners.shape[0]) + 1
    following[offsets[1:] - 1] = offsets[:-1]
    a = np.repeat(middle, sizes, axis=0) - point
    b = corners - point
    c = b[following]
    la, lb, lc = (np.linalg.norm(side, axis=1) for side in (a, b, c))
    above = np.einsum('ij,ij->i', a, np.cross(b, c))
    below = (la * lb * lc + np.einsum('ij,ij->i', a, b) * lc
             + np.einsum('ij,ij->i', b, c) * la
             + np.einsum('ij,ij->i', c, a) * lb)
    turns = abs(float(np.arctan2(above, below).sum())) / (2.0 * np.pi)
    at = int(np.argmin(lb))
    edge = float(np.linalg.norm(corners[following] - corners, axis=1)[
        np.flatnonzero(np.repeat(np.arange(sizes.size), sizes)
                       == np.searchsorted(offsets, at, side='right') - 1)
        ].max())
    return turns, float(lb[at]) - edge


def region_faults(meshes, points) -> list[tuple[str, str, bool]]:
    """``[(region, sentence, wrong)]``: the regions whose cells may not be
    their own, and whether that is certain.

    *meshes* is ``{region: polyMesh}`` and *points* ``{region: inside
    point}``, both where the exported mesh lies. A region whose point is in
    another region's cells holds the wrong ones; one whose point is in no
    region may still be right (the mesher can have named its cells). A point
    on the boundary (a ragged surface) is no fault, and a mesh this cannot
    read is not judged.
    """
    read = {name: _boundary(path) for name, path in meshes.items()}
    faults = []
    for name, point in points.items():
        mesh = read.get(name)
        if mesh is None or point is None or not mesh.face_offsets[1:].size:
            continue
        filled, away = _around(mesh, point)
        if filled > 0.1:
            continue
        holder = next((other for other, found in read.items()
                       if other != name and found is not None
                       and _around(found, point)[0] > 0.9), None)
        if holder is None and away <= 0.0:
            continue
        where = place_text(point)
        faults.append((name, (
            f'The inside point of region {name} at {where} lies in the cells '
            f'exported as region {holder}, so {name} holds the cells of '
            f'another region.' if holder else
            f'The inside point of region {name} at {where} lies in no region '
            f'of the exported mesh, so it does not show that {name} holds '
            f'its own cells.'), holder is not None))
    return faults


# --------------------------------------------------------------------------- #
# The sides of a 2D mesh
# --------------------------------------------------------------------------- #

def flat_side_faults(meshes) -> list[tuple[str, str, bool]]:
    """``[(region, sentence, wrong)]``: 2D meshes OpenFOAM reads wrongly.

    DP-7742. The middle plane of the two ``wedge`` sides, and the plane of
    the ``empty`` ones, has to be a coordinate plane. ``wrong`` is false for
    sides so little off that a solver may still read them rightly.
    """
    faults = []
    for region, path in meshes.items():
        text = moved_pairs.boundary_text(path)
        if 'wedge' not in text and 'empty' not in text:
            continue
        mesh = _boundary(path)
        if mesh is None:
            continue
        sides = {kind: [patch for patch in mesh.patches if patch.n_faces
                        and patch.patch_type == kind]
                 for kind in ('wedge', 'empty')}
        wedge = [area_vectors(mesh, patch) for patch in sides['wedge']]
        if wedge:
            totals = np.array([part.sum(axis=0) for part in wedge])
            facing = totals @ totals[0]
            if (facing > 0).any() and (facing < 0).any():
                middle = (totals * np.sign(facing)[:, None]).sum(axis=0)
                plane, degrees, how = turn_onto_plane(middle)
                if degrees > OFF_PLANE_DEGREES:
                    faults.append((region, (
                        f'The middle of the 2D wedge between '
                        f'{_named(sides["wedge"])} stands {degrees:.4g} '
                        f'degrees off the {plane} plane, and OpenFOAM would '
                        f'turn the flow at its sides by the wrong angle. '
                        f'{how}, then export it again.'), True))
        if sides['empty']:
            degrees, stray = tilt(np.concatenate(
                [area_vectors(mesh, patch) for patch in sides['empty']]))
            faces = sum(patch.n_faces for patch in sides['empty'])
            cells = _cells(path)
            if cells and faces % cells:
                # The first thing checkMesh asks of a 2D mesh.
                faults.append((region, (
                    f'The sides of the 2D mesh ({_named(sides["empty"])}) '
                    f'have {faces:,} faces for {cells:,} cells, and a mesh '
                    'one cell thick has two for every cell: they hold other '
                    'faces of the mesh as well. Two boundaries that touch '
                    'each other cannot be the sides of a 2D plane mesh.'),
                    True))
                continue
            wrong = degrees > OFF_PLANE_DEGREES
            # 1e-6: polyMesh::calcDirections.
            if wrong or stray > 1e-6:
                faults.append((region, (
                    f'The sides of the 2D mesh ({_named(sides["empty"])}) do '
                    'not lie along the XY, XZ or YZ plane: they stand up to '
                    f'{degrees:.3g} degrees off it. OpenFOAM leaves out '
                    'every direction they point in, so the solver '
                    f'{"would" if wrong else "may"} leave out more than one.'
                    ), wrong))
    return faults


def _cells(poly_mesh) -> int | None:
    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_counts)
    try:
        return read_counts(poly_mesh).cells
    except (PolyMeshReadError, OSError, ValueError):
        return None


def _named(patches) -> str:
    return ' and '.join(patch.name for patch in patches)


# --------------------------------------------------------------------------- #
# The two sides of a pair
# --------------------------------------------------------------------------- #

def _numbers(value) -> list[float]:
    if isinstance(value, str):
        value = value.strip().strip('()').split()
    return [float(part) for part in value]


def _carry(transform):
    """What *transform* does to points, or ``None`` for one it cannot tell.

    The keys of a cyclic patch (``transformType``, ``separation``,
    ``rotationAngle``) or of a hand-off relation (``transform``,
    ``translationX``, ``rotationAngleDegrees``), both in degrees.
    """
    kind = str(transform.get('transformType') or transform.get('transform')
               or '')

    def vector(name, otherwise=None):
        if transform.get(name) is not None:
            return np.array(_numbers(transform[name]))
        parts = [transform.get(name + axis) for axis in 'XYZ']
        if all(part is None for part in parts):
            return otherwise
        return np.array([float(part or 0.0) for part in parts])

    try:
        if kind.startswith('translat'):
            shift = vector('separation', vector('translation'))
            return None if shift is None else lambda found: found + shift
        if kind.startswith('rotat'):
            axis, centre = vector('rotationAxis'), vector('rotationCentre')
            angle = transform.get('rotationAngle',
                                  transform.get('rotationAngleDegrees'))
            if axis is None or centre is None or angle is None:
                return None
            turn = moved_pairs.turn(axis, float(angle))
            return lambda found: (found - centre) @ turn.T + centre
    except (TypeError, ValueError):
        return None
    return None


def _faces(mesh, patch) -> tuple[np.ndarray, np.ndarray]:
    """The centres of the faces of *patch*, and how far each reaches."""
    rows = np.arange(patch.start_face, patch.end_face) - mesh.face_base
    first, last = mesh.face_offsets[rows], mesh.face_offsets[rows + 1]
    corners = mesh.points[mesh.face_vertices[first[0]:last[-1]]]
    sizes, starts = last - first, first - first[0]
    centres = np.add.reduceat(corners, starts, axis=0) / sizes[:, None]
    reach = np.maximum.reduceat(np.linalg.norm(
        corners - np.repeat(centres, sizes, axis=0), axis=1), starts)
    return centres, reach


def _lost(mesh, start, end, carry, share: float) -> tuple[int, int]:
    """``(lost, all)``: the faces of the patch *start* that *carry* takes to
    no face of the patch *end*, within *share* of a face."""
    from scipy.spatial import cKDTree

    centres, reach = _faces(mesh, start)
    others, theirs = _faces(mesh, end)
    distance, _index = cKDTree(others).query(carry(centres))
    slack = 1e-9 * float(np.abs(mesh.points).max(initial=0.0))
    allowed = share * np.maximum(reach, theirs.max()) + slack
    return int((distance > allowed).sum()), len(centres)


def pair_faults(meshes, relations) -> list[tuple[str, str, dict]]:
    """``[(region, sentence, {'patch' or 'relation': ...})]``: the pairs
    whose two sides do not meet under the transform written for them.

    A ``cyclic`` patch is joined face to face, so every face has to land on
    one of the other side. A pair joined by the export (non-conformal) may
    overlap in part: it is a fault when nothing of one side lands on the
    other. A pair that states no transform, and a mesh this cannot read, are
    not judged.
    """
    faults = []
    paired = [relation for relation in relations
              if _carry(relation.get('transform') or {}) is not None]
    for region, path in meshes.items():
        text = moved_pairs.boundary_text(path)
        if not paired and 'rotational' not in text \
                and 'translational' not in text:
            continue
        mesh = _boundary(path)
        if mesh is None:
            continue
        patches = {patch.name: patch for patch in mesh.patches
                   if patch.n_faces}
        told = set()
        for patch in patches.values():
            other = patches.get(patch.neighbour_patch or '')
            carry = _carry(patch.entries)
            if patch.patch_type != 'cyclic' or other is None or carry is None:
                continue
            # The entry of a patch carries the other side onto it.
            lost, every = _lost(mesh, other, patch, carry, 0.1)
            if lost and other.name not in told:
                told.add(patch.name)
                faults.append((region, (
                    f'The periodic pair {patch.name} / {other.name}: '
                    f'{lost} of the {every} faces of {other.name} are not '
                    f'carried onto {patch.name} by the distance or the turn '
                    'written for the pair, and OpenFOAM stops on it.'),
                    {'patch': patch.name}))
        for relation in paired:
            names = [str((relation.get(side) or {}).get('solverName') or '')
                     for side in ('owner', 'neighbour')]
            first, second = (patches.get(name) for name in names)
            if first is None or second is None or told & set(names):
                continue
            carry = _carry(relation['transform'])
            # Which side is the first differs between the routes.
            counts = [_lost(mesh, start, end, carry, 1.0)
                      for start, end in ((first, second), (second, first))]
            if all(lost == every for lost, every in counts):
                faults.append((region, (
                    f'The periodic pair {relation.get("name") or names[0]}: '
                    f'its distance or its turn carries no face of {names[0]} '
                    f'onto {names[1]} in the exported mesh.'),
                    {'relation': relation.get('id')}))
    return faults
