"""The sides that make a mesh two-dimensional, when the mesh is turned.

DP-9533. OpenFOAM reads which direction is not solved from the ``empty`` or
``wedge`` sides, and only along the coordinate axes: a mesh turned out of its
plane by any other angle is of no use to a solver.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

KINDS = ('empty', 'wedge')
#: How far a side may lean off its axis; the points are stored rounded.
_LEAN = 1e-4


def _on_an_axis(direction) -> bool:
    size = np.abs(np.asarray(direction, dtype=float))
    total = float(np.linalg.norm(size))
    return total > 0 and float(np.sort(size)[-2]) <= _LEAN * total


def _in_plane(faces: dict[str, list], turn) -> bool:
    """Whether all sides face along an axis after *turn*."""
    empty = [np.asarray(v) @ turn.T for v in faces['empty']]
    if any(not _on_an_axis(np.abs(v).sum(axis=0)) for v in empty):
        return False
    # The two sides of a wedge lean apart; the plane between them counts.
    middle = np.zeros(3)
    for vectors in faces['wedge']:
        side = vectors.sum(axis=0)
        side = side / (float(np.linalg.norm(side)) or 1.0)
        middle += side if float(side @ middle) >= 0 else -side
    return not faces['wedge'] or _on_an_axis(turn @ middle)


def refusal(case_path, request) -> str:
    """Why the mesh cannot be turned as *request* asks, or ``''``."""
    from .moved_pairs import boundary_text
    from .poly_mesh_boundary import face_area_vectors, read_poly_mesh_boundary
    from .transform_record import request_matrix

    if request.operation != 'rotate':
        return ''
    try:
        text = boundary_text(Path(case_path) / 'constant' / 'polyMesh')
        if not any(kind in text for kind in KINDS):
            return ''
        mesh = read_poly_mesh_boundary(case_path, layout_expectation='any')
        sides = [patch for patch in mesh.patches
                 if patch.patch_type in KINDS and patch.n_faces]
        faces = {kind: [face_area_vectors(mesh, np.arange(
            patch.start_face, patch.start_face + patch.n_faces))
            for patch in sides if patch.patch_type == kind] for kind in KINDS}
    except (OSError, ValueError):
        return ''       # unread: what cannot be read here the check judges
    turn = request_matrix(request)[:3, :3]
    if not sides or not _in_plane(faces, np.eye(3)) or _in_plane(faces, turn):
        return ''
    names = ', '.join(patch.name for patch in sides)
    return (
        f'This mesh is two-dimensional (the empty or wedge sides {names}), '
        'and OpenFOAM reads such a mesh only when its plane stays square to '
        'the X, Y or Z axis. This turn would tilt the plane. Turn it by 90 '
        'degrees, or by any angle about the axis its plane is square to.')
