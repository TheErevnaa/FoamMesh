#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The polyMesh an export is written from, and what the file is checked by.

DP-7485. VTK's OpenFOAM reader keeps points in single precision, whatever the
file holds. 4 km from the origin that is 0.1 mm: thin layer cells were written
flat or inside out, and the check read the rounded file against the same
rounded points. The coordinates of an export come from here instead, in full
precision, and :func:`mesh_problems` holds the written file against the
polyMesh itself: the same coordinates, and in every cell the same volume with
the same sign.

Everything is numpy, a block of cells at a time: there is no cell limit.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np

from foammesh.core.export.patch_faces import CHUNK
from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, read_counts, read_points, read_poly_mesh)
from foammesh.core.quantities import agreeing, count_text

#: VTK volume cell -> its faces, each turned out of the cell.
OUTWARD_FACES = {
    10: ((0, 2, 1), (0, 1, 3), (1, 2, 3), (0, 3, 2)),
    12: ((0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5),
         (2, 3, 7, 6), (3, 0, 4, 7)),
    13: ((0, 1, 2), (3, 5, 4), (0, 3, 4, 1), (1, 4, 5, 2), (2, 5, 3, 0)),
    14: ((0, 3, 2, 1), (0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4)),
}

#: Two volumes are one when they differ by less than this share of the larger.
_SAME_VOLUME = 1e-6


def _directories(case) -> list[Path]:
    """Every folder of *case* that holds mesh points, the main one first."""
    case = Path(case)
    if case.name == 'polyMesh':
        return [case]
    found = [case / 'constant' / 'polyMesh',
             *sorted(case.glob('constant/*/polyMesh')),
             *sorted(case.glob('[0-9]*/polyMesh')),
             *sorted(case.glob('[0-9]*/*/polyMesh'))]
    return [path for path in found
            if (path / 'points').is_file() or (path / 'points.gz').is_file()]


def _agree(exact, held) -> bool:
    """Whether *held* is *exact*, as far as the precision of *held* shows."""
    if exact.shape != held.shape:
        return False
    for start in range(0, len(exact), CHUNK):
        part = held[start:start + CHUNK]
        if not (np.abs(exact[start:start + CHUNK] - part)
                <= 2 * np.spacing(np.abs(part))).all():
            return False
    return True


def source_points(case, held) -> tuple[Path, np.ndarray] | None:
    """``(polyMesh folder, its points)`` that *held* was read from.

    A case may hold several meshes (regions, time folders), so the one meant
    is the one whose points *held* are. ``None`` when there is none.
    """
    for directory in _directories(case):
        try:
            points = read_points(directory, count=len(held))
        except (OSError, PolyMeshReadError):
            continue
        if points is not None and _agree(points, held):
            return directory, points
    return None


def cell_volumes(points, kind: int, rows) -> np.ndarray:
    """The signed volume of every cell of VTK type *kind*.

    Positive when the cell is numbered as VTK numbers it. A face is cut into
    triangles about the mean of its points, as OpenFOAM does.
    """
    volumes = np.zeros(len(rows))
    for start in range(0, len(rows), CHUNK):
        part = rows[start:start + CHUNK]
        here = points[part] - points[part[:, :1]]
        for corners in OUTWARD_FACES[kind]:
            face = here[:, corners]
            apex = face.mean(axis=1)
            for at in range(len(corners)):
                volumes[start:start + CHUNK] += np.einsum(
                    'ij,ij->i', apex, np.cross(
                        face[:, at], face[:, (at + 1) % len(corners)])) / 6.0
    return volumes


def _poly_mesh_volumes(mesh) -> np.ndarray:
    """The volume OpenFOAM gives each cell of *mesh*."""
    cells, points = mesh.cell_count, mesh.points
    offsets, internal = mesh.face_offsets, mesh.internal_face_count
    corner = np.zeros(cells, dtype=np.int64)
    corner[mesh.owner] = mesh.face_vertices[offsets[:-1]]
    corner[mesh.neighbour] = mesh.face_vertices[offsets[:internal]]
    volumes = np.zeros(cells)
    for first in range(0, mesh.face_count, CHUNK):
        last = min(first + CHUNK, mesh.face_count)
        low = int(offsets[first])
        sizes = np.diff(offsets[first:last + 1])
        starts = offsets[first:last] - low
        base = points[mesh.face_vertices[offsets[first:last]]]
        here = (points[mesh.face_vertices[low:int(offsets[last])]]
                - np.repeat(base, sizes, axis=0))
        following = np.arange(1, len(here) + 1)
        following[starts + sizes - 1] = starts
        apex = np.add.reduceat(here, starts, axis=0) / sizes[:, None]
        cross = np.cross(here, here[following])
        # About the first point of the face, then moved to one of the cell.
        own = np.einsum('ij,ij->i', np.repeat(apex, sizes, axis=0), cross)
        own = np.add.reduceat(own, starts) / 6.0
        area = 0.5 * np.add.reduceat(cross, starts, axis=0)
        for labels, sign, count in (
                (mesh.owner[first:last], 1.0, last - first),
                (mesh.neighbour[first:last], -1.0,
                 max(0, min(last, internal) - first))):
            labels = labels[:count]
            away = base[:count] - points[corner[labels]]
            volumes += sign * np.bincount(
                labels, minlength=cells, weights=own[:count] + np.einsum(
                    'ij,ij->i', away, area[:count]) / 3.0)
    return volumes


def _polyhedra_differ(mesh, which, polyhedra) -> int:
    """How many of the cells *which* of *mesh* have other faces in a file.

    *polyhedra* is ``(faces of each, sum of the points of its faces)``.
    """
    sizes = np.diff(mesh.face_offsets)
    sums = np.add.reduceat(mesh.face_vertices, mesh.face_offsets[:-1])
    differ = np.zeros(len(which), dtype=bool)
    for each_face, held in zip((np.ones_like(sizes), sums), polyhedra):
        of_cell = np.zeros(mesh.cell_count, dtype=np.int64)
        np.add.at(of_cell, mesh.owner, each_face)
        np.add.at(of_cell, mesh.neighbour,
                  each_face[:mesh.internal_face_count])
        differ |= of_cell[which] != held
    return int(differ.sum())


def cells_without_volume(poly_mesh) -> int | None:
    """How many cells of the polyMesh folder have a volume of zero or less.

    Measured as the hand-off measures it, and like it not at all (``None``)
    where the mesh cannot be read or the free memory does not hold it: the
    hand-off's notes then say so (DP-7486).
    """
    from foammesh.core.mesh.mesh_details import (
        _Block, _blocks, _free_bytes, cell_level_bytes)

    try:
        if cell_level_bytes(read_counts(poly_mesh)) > _free_bytes():
            return None
        mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
    except (PolyMeshReadError, MemoryError, OSError):
        return None
    volumes = np.zeros(mesh.cell_count)
    origin = 0.5 * (mesh.points.min(axis=0) + mesh.points.max(axis=0))
    inner = mesh.internal_face_count
    for first, last in _blocks(0, mesh.face_count):
        share = _Block(mesh.points, mesh.face_vertices, mesh.face_offsets,
                       first, last, origin, volumes=True).volumes
        volumes += np.bincount(mesh.owner[first:last], weights=share,
                               minlength=len(volumes))
        if first < inner:
            of = mesh.neighbour[first:min(last, inner)]
            volumes -= np.bincount(of, weights=share[:len(of)],
                                   minlength=len(volumes))
    return int((volumes <= 0.0).sum())


def mesh_problems(case, points, cells, types=None, *, polyhedra=None,
                  scale: float = 1.0, slack: float = 0.0) -> list[str]:
    """Why the cells of a written file are not the mesh in *case*.

    *points* and *cells* (``{VTK type: rows of node numbers}``) were read back
    from the file, in VTK's node order. *types* is the VTK type of each cell
    when the file keeps the cells in the order of the mesh; without it their
    volumes are compared in order of size. *polyhedra* describes the cells of
    type 42, see :func:`_polyhedra_differ`. *scale* is how many units of the
    file one metre is, *slack* the share of a coordinate its text may lose.
    """
    points = np.asarray(points, dtype=np.float64)
    found = source_points(case, (points / scale).astype(np.float32))
    if found is None:
        return ['its points are not those of the mesh in the case']
    directory, exact = found
    if scale != 1.0:
        exact = exact * scale
    moved = (np.abs(points - exact) > slack * np.abs(exact)).any(axis=1)
    if moved.any():
        count = int(moved.sum())
        far = float(np.abs(points[moved] - exact[moved]).max())
        return [f'{count_text(count, "point")} {agreeing(count, "is", "are")} '
                f'not where the mesh has {agreeing(count, "it", "them")} '
                f'(up to {far:.3g} away)']
    try:
        mesh = _with_topology(case, directory)
    except (OSError, PolyMeshReadError) as error:
        return [f'the mesh in the case could not be read again: {error}']
    held = (len(types) if types is not None
            else sum(len(rows) for rows in cells.values()))
    if mesh.cell_count != held:
        return [f'it holds {held} cells, the mesh has {mesh.cell_count}']
    expected = _poly_mesh_volumes(replace(mesh, points=exact))
    volumes = {kind: cell_volumes(points, kind, rows)
               for kind, rows in cells.items() if kind in OUTWARD_FACES}
    if types is None:
        pairs = [(np.sort(np.concatenate(list(volumes.values()))),
                  np.sort(expected))]
    else:
        types = np.asarray(types)
        pairs = [(here, expected[types == kind])
                 for kind, here in volumes.items()]
    wrong = turned = 0
    if polyhedra is not None:
        wrong = _polyhedra_differ(mesh, np.flatnonzero(types == 42), polyhedra)
    for here, there in pairs:
        noise = 64 * np.finfo(float).eps * float(np.abs(there).max(initial=0))
        turned += max(0, int((here < -noise).sum())
                      - int((there < -noise).sum()))
        wrong += int((np.abs(here - there) > noise + _SAME_VOLUME * np.maximum(
            np.abs(here), np.abs(there))).sum())
    if turned:
        return [f'{count_text(turned, "cell")} '
                f'{agreeing(turned, "is", "are")} inside out']
    if wrong:
        return [f'{count_text(wrong, "cell")} '
                f'{agreeing(wrong, "has", "have")} another shape than in '
                'the mesh']
    return []


def msh_problems(case, path, *, scale: float = 1.0) -> list[str]:
    """Why the ``.msh`` at *path* is not the polyMesh of *case*.

    Read with FoamMesh's own MSH reader, not by the Gmsh that wrote it. Gmsh
    writes 16 digits, one short of every double, and sorts the cells by type.
    """
    from foammesh.core.gmsh.publish import PublishError, read_msh
    from foammesh.core.mesh.msh_scene import volume_cells

    try:
        document = read_msh(path)
        cells = volume_cells(document)
    except (PublishError, ValueError) as error:
        return [f'it could not be read back: {error}']
    points = np.asarray(document.points, dtype=np.float64)
    # By node number: the interchange numbered them in the mesh's order.
    order = place = document.lookup()(np.arange(1, len(points) + 1))
    if (order >= 0).all() and source_points(
            case, (points[order] / scale).astype(np.float32)) is not None:
        place = np.empty(len(order), dtype=np.int64)
        place[order] = np.arange(len(order))
    else:
        order, place = _same_places(case, points, scale)
        if order is None:
            return ['its points are not those of the mesh in the case']
    return mesh_problems(
        case, points[order],
        {kind: place[rows] for kind, rows in cells.items()},
        scale=scale, slack=1e-15)


def _same_places(case, points, scale) -> tuple:
    """``(point of the file at each point of the mesh, and the other way)``.

    By where they are: Gmsh numbers the nodes anew, entity by entity, when it
    writes the named elements only. Two points of the mesh at one place (the
    sides of a baffle) may be taken for each other, which moves no cell.
    ``(None, None)`` when a point has no partner.
    """
    from scipy.spatial import cKDTree

    for directory in _directories(case):
        try:
            exact = read_points(directory, count=len(points))
        except (OSError, PolyMeshReadError):
            continue
        if exact is None or exact.shape != points.shape:
            continue
        exact = exact * scale
        near = 4e-15 * float(np.abs(exact).max(initial=0.0))
        found = []
        for held, wanted in ((points, exact), (exact, points)):
            away, index = cKDTree(held).query(
                wanted, distance_upper_bound=max(near, 1e-300), workers=-1)
            found.append(index if np.isfinite(away).all() else None)
        if found[0] is not None and found[1] is not None:
            return tuple(found)
    return None, None


def native_problems(path, points, cells) -> list[str]:
    """Why a written file is not the mesh of the Gmsh run in *path*.

    *cells* is as in :func:`mesh_problems`. Which way round a cell is is asked
    of the ``.msh`` in its own node order, so a wrong reordering shows.
    """
    from foammesh.core.gmsh.publish import PublishError, read_msh
    from foammesh.core.mesh.connectivity import signed_cell_volumes
    from foammesh.core.mesh.model import CellBlock, CellType
    from foammesh.core.mesh.msh_scene import DRAWN_VOLUME_TYPES, volume_cells

    try:
        document = read_msh(path)
        source = volume_cells(document)
    except (PublishError, ValueError) as error:
        return [f'the mesh of the run could not be read again: {error}']
    exact = np.asarray(document.points, dtype=np.float64)
    if exact.shape != np.shape(points) or not np.array_equal(exact, points):
        return ['its points are not where the mesh of the run has them']
    names = {10: CellType.TETRA, 12: CellType.HEXAHEDRON,
             13: CellType.PRISM, 14: CellType.PYRAMID}
    total = dict.fromkeys(names, 0.0)
    lookup = document.lookup()
    for chunk in document.chunks:
        kind, size = DRAWN_VOLUME_TYPES.get(int(chunk.element_type), (0, 0))
        for start in range(0, len(chunk.nodes) if kind else 0, CHUNK):
            rows = lookup(chunk.nodes[start:start + CHUNK, :size])
            total[kind] += float(signed_cell_volumes(
                exact, CellBlock(names[kind], rows, np.arange(len(rows)),
                                 np.zeros(len(rows)))).sum())
    for kind, rows in source.items():
        written = cells.get(kind, rows[:0])
        if len(written) != len(rows):
            return [f'it holds {len(written)} cells of a kind the mesh of '
                    f'the run has {len(rows)} of']
        here = cell_volumes(exact, kind, written)
        if float(here.sum()) * total[kind] < 0.0:
            return [f'{count_text(len(rows), "cell")} '
                    f'{agreeing(len(rows), "is", "are")} inside out']
        here = np.sort(np.abs(here))
        there = np.sort(np.abs(cell_volumes(exact, kind, rows)))
        noise = 64 * np.finfo(float).eps * float(there.max(initial=0))
        wrong = int((np.abs(here - there)
                     > noise + _SAME_VOLUME * there).sum())
        if wrong:
            return [f'{count_text(wrong, "cell")} '
                    f'{agreeing(wrong, "has", "have")} another shape than '
                    'in the mesh']
    return []


def _with_topology(case, directory):
    """The mesh of *directory*; a moved mesh keeps its faces in constant."""
    if any((directory / name).is_file() for name in ('faces', 'faces.gz')):
        return read_poly_mesh(directory, layout_expectation='any')
    return read_poly_mesh(case, layout_expectation='any')


__all__ = ('OUTWARD_FACES', 'cell_volumes', 'cells_without_volume',
           'mesh_problems', 'msh_problems',
           'native_problems', 'source_points')
