"""How high the cells on each wall are in the finished mesh.

snappyHexMesh prints the first layer it was asked for and never the one it
made, which may be several times as high; and after it puts faces into zones
it prints no thickness at all. Both are read here from the mesh: from a wall
face through its cell to the face that lies opposite, and on through the
layers. Needs numpy and the mesh files alone, so a worker can run it.
"""
from __future__ import annotations

import numpy as np

from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMesh, _gather_ranges, face_area_vectors, read_poly_mesh)

#: The layers of a wall counted as all there, so that one height is theirs.
ALL_THERE = 0.99


def _faces_of(mesh: PolyMesh, cells):
    """``(order, first, count)``: the faces of *cells*, in their order."""
    wanted = np.zeros(mesh.cell_count, dtype=bool)
    wanted[cells] = True
    own = np.nonzero(wanted[mesh.owner])[0]
    beside = np.nonzero(wanted[mesh.neighbour])[0]
    cell = np.concatenate((mesh.owner[own], mesh.neighbour[beside]))
    order = np.argsort(cell, kind='stable')
    face, cell = np.concatenate((own, beside))[order], cell[order]
    first = np.searchsorted(cell, cells, side='left')
    return face, first, np.searchsorted(cell, cells, side='right') - first


def _opposite(mesh: PolyMesh, faces, cells):
    """The face of each cell that lies opposite the given one, else -1.

    Opposite: as many corners, and none of them shared. A cell with two such
    faces is no layer cell and has no height of its own here."""
    around, first, count = _faces_of(mesh, cells)
    row = np.repeat(np.arange(len(faces)), count)
    other = around[_gather_ranges(first, count)]
    sizes = np.diff(mesh.face_offsets)
    keep = (other != faces[row]) & (sizes[other] == sizes[faces[row]])
    row, other = row[keep], other[keep]
    apart = np.ones(len(row), dtype=bool)
    for size in np.unique(sizes[other]):
        at = np.nonzero(sizes[other] == size)[0]
        step = np.arange(size)
        here = mesh.face_vertices[
            mesh.face_offsets[faces[row[at]]][:, None] + step]
        there = mesh.face_vertices[mesh.face_offsets[other[at]][:, None] + step]
        shared = np.zeros(len(at), dtype=bool)
        for corner in range(size):
            shared |= (there == here[:, corner:corner + 1]).any(axis=1)
        apart[at] = ~shared
    row, other = row[apart], other[apart]
    found = np.full(len(faces), -1, dtype=np.int64)
    found[row] = other
    found[np.bincount(row, minlength=len(faces)) != 1] = -1
    return found


def _middles(mesh: PolyMesh, faces):
    first = mesh.face_offsets[faces]
    count = mesh.face_offsets[faces + 1] - first
    points = mesh.points[mesh.face_vertices[_gather_ranges(first, count)]]
    starts = np.concatenate(([0], np.cumsum(count)[:-1]))
    return np.add.reduceat(points, starts, axis=0) / count[:, None]


def _middle(values, weights) -> float:
    """The value half of the wall is under."""
    order = np.argsort(values)
    reach = np.cumsum(weights[order])
    return float(values[order][np.searchsorted(reach, reach[-1] / 2)])


def heights(mesh: PolyMesh, patch: str, layers: int = 1):
    """``(first, all, area)`` per face of *patch*: the height of the cell on
    it, that of *layers* cells, and its area; only faces that have both."""
    wall = mesh.patch_face_ids(patch)
    if not wall.size:
        return (np.empty(0),) * 3
    vectors = face_area_vectors(mesh, wall)
    area = np.linalg.norm(vectors, axis=1)
    at = np.nonzero(area > 0)[0]
    normal = vectors[at] / area[at][:, None]
    base = _middles(mesh, wall[at])
    face, cell = wall[at], mesh.owner[wall[at]]
    first = None
    for step in range(max(1, layers)):
        there = _opposite(mesh, face, cell)
        ok = there >= 0
        if step + 1 < layers:              # the next cell is on its far side
            ok &= there < mesh.internal_face_count
        at, face, cell = at[ok], there[ok], cell[ok]
        normal, base = normal[ok], base[ok]
        first = first[ok] if first is not None else None
        if not len(at):
            return (np.empty(0),) * 3
        if first is None or step + 1 == max(1, layers):
            reach = np.abs(np.einsum(
                'ij,ij->i', _middles(mesh, face) - base, normal))
            first = reach if first is None else first
        if step + 1 < layers:
            own = mesh.owner[face]
            cell = np.where(own == cell, mesh.neighbour[face], own)
    return first, reach, area[at]


def measure(case_path, rows) -> dict:
    """``{patch: {'first_height', 'first_smallest', 'first_largest'[,
    'thickness']}}`` in metres, of the walls of *rows* that have layers. The
    middle one is by area. *rows*: the patches of the layer record."""
    rows = [row for row in rows if float(row.get('layers') or 0) > 0]
    if not rows:
        return {}
    mesh = read_poly_mesh(case_path)
    names = {patch.name for patch in mesh.patches}
    found = {}
    for row in rows:
        name = str(row.get('patch'))
        if name not in names:
            continue
        first, _all, area = heights(mesh, name)
        if not first.size:
            continue
        found[name] = {'first_height': _middle(first, area),
                       'first_smallest': float(first.min()),
                       'first_largest': float(first.max())}
        asked = int(row.get('requested_layers') or 0)
        if (row.get('thickness') is None and asked
                and float(row['layers']) >= ALL_THERE * asked):
            _first, whole, area = heights(mesh, name, asked)
            if whole.size:
                found[name]['thickness'] = _middle(whole, area)
    return found


def run(args: dict) -> dict:
    """What the worker does (``quality.layer_heights``)."""
    return {'patches': measure(args['case_path'],
                               (args.get('parameters') or {})['rows'])}
