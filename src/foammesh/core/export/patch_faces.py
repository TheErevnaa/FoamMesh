#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Boundary faces on the point numbers of the mesh they belong to.

DP-7273. VTK's OpenFOAM reader hands each patch over with points of its own,
and the ``.su2`` and ``.msh`` writers found those again in the interior by
position. The two sides of a blocking baffle lie on two sets of points at the
same positions, so both sides landed on whichever point came last: two markers
on one side of the baffle and none on the other. The polyMesh says which point
each face uses, so that is what a patch face carries here, and a position is
used only where one point alone lies at it.

A mesh may hold as many cells as fit in memory, so node numbers are kept in
arrays throughout, never in lists. Boundary faces are rows of four, with
:data:`NO_NODE` as the fourth of a triangle.
"""
from __future__ import annotations

import numpy as np

from foammesh.core.quantities import agreeing, count_text, names_text

#: The point array a patch block carries its polyMesh point numbers in.
POINT_IDS = 'foammesh_point_ids'

#: The fourth node of a triangle in a table of boundary faces.
NO_NODE = -1
#: Rows handled at a time where a whole table at once would need a copy.
CHUNK = 1 << 16

#: VTK volume cell type -> (nodes, its faces as positions in the node list).
_CELL_FACES = {
    10: (4, ((0, 1, 2), (0, 1, 3), (1, 2, 3), (0, 2, 3))),
    12: (8, ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5),
             (2, 3, 7, 6), (3, 0, 4, 7))),
    13: (6, ((0, 1, 2), (3, 4, 5), (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5))),
    14: (5, ((0, 1, 2, 3), (0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4))),
}


def block_cells(block) -> tuple:
    """``(VTK type of each cell, offsets, node numbers)`` of a VTK block."""
    from vtkmodules.util.numpy_support import vtk_to_numpy

    if block.IsA('vtkUnstructuredGrid'):
        cells = block.GetCells()
        types = vtk_to_numpy(block.GetCellTypesArray())
    elif block.GetNumberOfCells() == block.GetNumberOfPolys():
        cells, types = block.GetPolys(), None
    else:
        raise ValueError('a patch block holds cells that are not faces')
    offsets = vtk_to_numpy(cells.GetOffsetsArray())
    if types is None:
        # What vtkPolyData.GetCellType answers: triangle, quad, polygon.
        types = np.array([7, 7, 7, 5, 9, 7], dtype=np.uint8)[
            np.minimum(np.diff(offsets), 5)]
    return types, offsets, vtk_to_numpy(cells.GetConnectivityArray())


def cells_by_type(types, offsets, nodes) -> dict:
    """``{VTK type: rows of node numbers}`` of the volume cells."""
    kinds = np.unique(types).tolist()
    if len(kinds) == 1 and kinds[0] in _CELL_FACES:
        return {kinds[0]: nodes.reshape(-1, _CELL_FACES[kinds[0]][0])}
    return {kind: nodes[offsets[:-1][types == kind][:, None]
                        + np.arange(_CELL_FACES[kind][0])]
            for kind in kinds if kind in _CELL_FACES}


def number_patch_points(case, interior, patches) -> None:
    """Give each patch block of *case* its points' numbers in *interior*.

    A block that does not match the polyMesh on disk face for face is left
    without them, and its points are then matched by position.
    """
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy

    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_poly_mesh_boundary)

    try:
        mesh = read_poly_mesh_boundary(case, layout_expectation='any')
    except (OSError, PolyMeshReadError):
        return
    if mesh.total_point_count != interior.GetNumberOfPoints():
        return
    positions = vtk_to_numpy(interior.GetPoints().GetData())
    for name, block in patches:
        try:
            patch = mesh.patch(str(name))
            _types, _offsets, drawn = block_cells(block)
        except (KeyError, ValueError):
            continue
        if patch.n_faces != block.GetNumberOfCells():
            continue
        first = patch.start_face - mesh.face_base
        offsets = mesh.face_offsets[first:first + patch.n_faces + 1]
        stored = mesh.point_ids[mesh.face_vertices[offsets[0]:offsets[-1]]]
        if len(drawn) != len(stored):
            continue
        numbers = np.full(block.GetNumberOfPoints(), -1, dtype=np.int64)
        numbers[drawn] = stored
        if (numbers < 0).any() or not np.array_equal(numbers[drawn], stored) \
                or not np.array_equal(
                    vtk_to_numpy(block.GetPoints().GetData()),
                    positions[numbers]):
            continue
        array = numpy_to_vtk(numbers, deep=True)
        array.SetName(POINT_IDS)
        block.GetPointData().AddArray(array)


def _numbers_by_position(points, wanted) -> np.ndarray:
    """The row of *points* at each *wanted* position, or -1.

    -1 is also the answer where two rows of *points* share the position.
    *points* are looked at in the precision *wanted* has (DP-7485).
    """
    points = points.astype(wanted.dtype).astype(np.float64)
    wanted = np.round(wanted.astype(np.float64), 12)
    near = np.ones(len(points), dtype=bool)
    for axis in range(3):
        near &= np.isin(np.round(points[:, axis], 12), wanted[:, axis])
    rows = np.flatnonzero(near)
    lookup: dict = {}
    for index, row in zip(rows.tolist(), np.round(points[rows], 12).tolist()):
        key = tuple(row)
        lookup[key] = -1 if key in lookup else index
    return np.array([lookup.get(tuple(row), -1) for row in wanted.tolist()],
                    dtype=np.int64)


def patch_face_nodes(points, patches):
    """Yield ``(name, faces, unmatched)`` for each patch.

    *faces* are the interior node numbers of its triangles and quadrilaterals,
    in the patch's order. *unmatched* counts the faces left out of them: one
    of the face's points is at no interior position, or at a position two
    interior points share.
    """
    from vtkmodules.util.numpy_support import vtk_to_numpy

    for name, block in patches:
        array = block.GetPointData().GetArray(POINT_IDS)
        numbers = (vtk_to_numpy(array) if array is not None else
                   _numbers_by_position(points, vtk_to_numpy(
                       block.GetPoints().GetData())))
        _types, offsets, nodes = block_cells(block)
        faces = np.full((block.GetNumberOfCells(), 4), NO_NODE,
                        dtype=np.int64)
        held = np.arange(4) < np.diff(offsets)[:, None]
        faces[held] = numbers[nodes]
        known = ((faces >= 0) | ~held).all(axis=1)
        yield name, faces[known], int((~known).sum())


def marker_face_problems(cells, markers) -> list[str]:
    """Why *markers* are not the boundary of *cells*; empty when they are.

    *cells* is ``{VTK type: rows of node numbers}`` and *markers* ``[(name,
    faces)]``, each face a row of four. A face has to be named once for each
    cell that has it. That is once, except for a baffle face whose nodes all
    lie on the baffle's rim: the rim is not split, so its two sides are one
    set of nodes, two cells and two names. A face count alone cannot tell a
    mesh whose two baffle sides are both named on one of them.

    Volume meshes only: a section's markers are edges, and neither caller
    lets one through (both refuse a file or a case that is not 3D first).
    """
    if not any(len(faces) for _name, faces in markers):
        return []
    named = np.sort(np.concatenate(
        [np.asarray(faces, dtype=np.int64) for _name, faces in markers]),
        axis=1)
    owner = np.repeat(np.arange(len(markers)),
                      [len(faces) for _name, faces in markers])
    # NO_NODE is the last entry, which no cell node reaches.
    highest = max([int(named.max())]
                  + [int(table.max()) for table in cells.values()
                     if len(table)])
    on_marker = np.zeros(highest + 2, dtype=bool)
    on_marker[named.ravel()] = True
    on_marker[NO_NODE] = False

    held = []
    for kind, table in cells.items():
        for start in range(0, len(table), CHUNK):
            part = table[start:start + CHUNK]
            marked = on_marker[part]
            for corners in _CELL_FACES[kind][1]:
                # Only a face with every node on a marker can be a marker's.
                rows = part[marked[:, corners].all(axis=1)][:, corners]
                faces = np.full((len(rows), 4), NO_NODE, dtype=np.int64)
                faces[:, :len(corners)] = rows
                held.append(np.sort(faces, axis=1))
    faces, index = np.unique(np.concatenate([named, *held]), axis=0,
                             return_inverse=True)
    index = index.ravel()
    times = np.bincount(index[:len(named)], minlength=len(faces))
    cells_with = np.bincount(index[len(named):], minlength=len(faces))
    problems = []
    for text, wrong in (
            ('the face of no cell', cells_with == 0),
            ('between two cells and named once', cells_with > times),
            ('named more than once',
             (cells_with > 0) & (cells_with < times))):
        wrong = wrong & (times > 0)
        count = int(wrong.sum())
        if count:
            guilty = np.unique(owner[wrong[index[:len(named)]]]).tolist()
            names = dict.fromkeys(markers[at][0] for at in guilty)
            problems.append(
                f'{count_text(count, "boundary face")} of '
                f'{names_text(names)} {agreeing(count, "is", "are")} {text}')
    return problems


__all__ = ('CHUNK', 'NO_NODE', 'POINT_IDS', 'block_cells', 'cells_by_type',
           'marker_face_problems', 'number_patch_points', 'patch_face_nodes')
