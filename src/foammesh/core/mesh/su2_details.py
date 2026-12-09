"""What FoamMesh measures on an exported SU2 mesh for the solver set-up.

``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R13 and R15: the SU2 side of
the version 2 manifest carries what the OpenFOAM side carries, so SU2Flow
gets what FoamFlow gets. The result has the shape of
:func:`mesh_details.measure`, so :func:`handoff_v2.upgrade` reads either:

* counts (points, volume elements as ``cells``, marker elements as
  ``faces``), bounding box, volume and centre;
* per marker the area, area-weighted normal, centre, bounding box, planar
  or not with the largest distance from its plane, and an axis when its
  faces face both ways along one line. The marker faces are measured with
  the same code as a polyMesh patch (cut into triangles about the mean of
  their points);
* the cell sizes (cube root of element volume: smallest, largest, median).

The volume is summed from the volume elements, cut into tetrahedra, so it
does not depend on which way the marker faces are numbered. An SU2 file is
one zone of markers, so there are no cell or face zones.

A file that cannot be read is reported in ``notes``, never raised.
Nothing here imports Qt, VTK or Gmsh.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from foammesh.core.mesh import mesh_details as md

#: Each linear volume element (VTK code) cut into tetrahedra, by local node.
_TETRAHEDRA = {
    10: ((0, 1, 2, 3),),
    14: ((0, 1, 2, 4), (0, 2, 3, 4)),
    13: ((0, 1, 2, 3), (1, 2, 3, 4), (2, 3, 4, 5)),
    12: ((0, 1, 3, 4), (1, 2, 3, 6), (1, 4, 5, 6), (3, 4, 6, 7),
         (1, 3, 4, 6)),
}
#: 2D elements (an ``NDIME= 2`` file): the area stands for the volume.
_TRIANGLES = {5: ((0, 1, 2),), 9: ((0, 1, 2), (0, 2, 3))}


@dataclass
class _Patch:
    name: str
    start_face: int
    n_faces: int


@dataclass
class _Faces:
    """The marker faces of an SU2 file in the layout a polyMesh has."""

    points: np.ndarray
    face_vertices: np.ndarray
    face_offsets: np.ndarray
    patches: list = field(default_factory=list)
    face_base: int = 0


def _faces(mesh) -> _Faces:
    vertices, offsets, patches = [], [0], []
    for name, elements in mesh.markers.items():
        start = len(offsets) - 1
        for _code, nodes in elements:
            vertices.extend(nodes)
            offsets.append(len(vertices))
        patches.append(_Patch(name, start, len(offsets) - 1 - start))
    return _Faces(np.asarray(mesh.points, dtype=float),
                  np.asarray(vertices, dtype=np.int64),
                  np.asarray(offsets, dtype=np.int64), patches)


def _element_volumes(mesh, points: np.ndarray):
    """``(volume, centre of its nodes)`` of every volume element."""
    volumes = np.zeros(len(mesh.cells))
    centres = np.zeros((len(mesh.cells), 3))
    by_code: dict[int, list[int]] = {}
    for index, (code, _nodes) in enumerate(mesh.cells):
        by_code.setdefault(code, []).append(index)
    for code, indices in by_code.items():
        nodes = np.asarray([mesh.cells[i][1] for i in indices],
                           dtype=np.int64)
        indices = np.asarray(indices, dtype=np.int64)
        centres[indices] = points[nodes].mean(axis=1)
        if mesh.dimensions == 2 and code in _TRIANGLES:
            for a, b, c in _TRIANGLES[code]:
                cross = np.cross(points[nodes[:, b]] - points[nodes[:, a]],
                                 points[nodes[:, c]] - points[nodes[:, a]])
                volumes[indices] += 0.5 * np.linalg.norm(cross, axis=1)
            continue
        for a, b, c, d in _TETRAHEDRA.get(code, ()):
            origin = points[nodes[:, a]]
            volumes[indices] += np.abs(np.einsum(
                'ij,ij->i', points[nodes[:, b]] - origin,
                np.cross(points[nodes[:, c]] - origin,
                         points[nodes[:, d]] - origin))) / 6.0
    return volumes, centres


def measure(su2_path) -> dict:
    """The details of the SU2 file at *su2_path* (see the module notes)."""
    from foammesh.core.export.su2_reader import Su2ReadError, parse_su2

    result = {'level': 'none', 'counts': None, 'boundingBox': None,
              'volume': None, 'centre': None, 'patches': {},
              'cellSize': None, 'cellZones': {}, 'faceZones': {},
              'notes': []}
    try:
        mesh = parse_su2(su2_path)
    except (Su2ReadError, OSError) as error:
        result['notes'].append(f'The SU2 mesh was not measured: {error}')
        return result
    faces = _faces(mesh)
    points = faces.points
    result['counts'] = {
        'points': int(len(points)), 'faces': int(len(faces.face_offsets) - 1),
        'internalFaces': None, 'cells': int(len(mesh.cells))}
    low, high = points.min(axis=0), points.max(axis=0)
    origin = 0.5 * (low + high)
    scale = float(max(np.abs(low).max(), np.abs(high).max()))
    result['boundingBox'] = md._box(low, high)
    for patch in faces.patches:
        record, _volume, _moment = md._patch_details(faces, patch, origin,
                                                     scale)
        result['patches'][patch.name] = record
    try:
        volumes, centres = _element_volumes(mesh, points)
    except (IndexError, ValueError) as error:
        result['level'] = 'boundary'
        result['notes'].append(
            f'The SU2 elements could not be measured: {error}')
        return result
    total = float(volumes.sum())
    result['volume'] = total
    if total > 0.0 and len(mesh.cells):
        result['centre'] = md._vector(
            (volumes[:, None] * centres).sum(axis=0) / total)
    positive = volumes[volumes > 0.0]
    if positive.size:
        sizes = (np.cbrt(positive) if mesh.dimensions == 3
                 else np.sqrt(positive))
        result['cellSize'] = {'smallest': float(sizes.min()),
                              'largest': float(sizes.max()),
                              'typical': float(np.median(sizes))}
    result['level'] = 'cells'
    return result
