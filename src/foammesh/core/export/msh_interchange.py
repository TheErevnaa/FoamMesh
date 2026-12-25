#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The interchange file the Gmsh export converts from -- patch names included.

Plan 31 DP-23. ``ImportExportService.export_gmsh`` used to hand Gmsh a legacy
ASCII ``.vtk`` written from the published ``constant/polyMesh``. A legacy VTK
file has no way to say what a boundary is called, so nothing downstream of that
intermediate had a patch name to write.

MEASURED 2026-09-06 on ``tests/fixtures/cases/single_hex``, whose
``constant/polyMesh/boundary`` names exactly one patch ``walls`` with six
faces: the old route produced a 240-byte MSH 4.1 file reading back as
``{"nodes": 8, "cells": 1, "groups": []}``, with an ``$Entities`` block of
``0 0 0 1`` -- one unnamed volume and not a single surface for a name to
attach to. The geometry was right and the boundary identity was gone, so the
receiving solver had nothing to apply a boundary condition to.

The intermediate written here is MSH 2.2 ASCII instead. It is the simplest
format in the chain that carries ``$PhysicalNames``, so each polyMesh patch
becomes one named surface group and each boundary face is tagged with it.
Everything else stays as it was: Gmsh still opens the intermediate and writes
whatever the destination suffix asks for, and the file that lands is still
read back independently before the export is called a success.

Two routes were measured and rejected first:

* **A richer VTK intermediate.** The name loss is a property of the legacy
  format, so a multiblock VTK carrying block names is the obvious repair --
  except that Gmsh's VTK reader reads the legacy grammar and takes no block
  names from it, so the names would be dropped at the same seam one step
  later.
* **Copying the Gmsh run's own ``mesh.msh``**, the way the MED and UNV
  exports do. That file does keep its names, and it is the right source when
  it exists; a snappyHexMesh case has no Gmsh run at all, and this route is
  the only one such a case has. Rerouting would have deleted the export for
  every snappy mesh.

MSH has no polyhedron element, so a cell VTK reports as ``VTK_POLYHEDRON`` is
refused by name and by count rather than written as something else. That is
not a new limit: MEASURED the same day, the old route on
``test_cases/snappyhexmesh/box_with_cavity`` (70,744 cells, 12,246 of them
polyhedral) died inside the WSL Gmsh runtime with ``Unknown type of cell 42``
and surfaced as a ``RuntimeError`` rather than the ``ValueError`` the export
contract promises. The refusal below says what is wrong before anything is
written.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from foammesh.core.export.patch_faces import (
    CHUNK, NO_NODE, block_cells, cells_by_type, marker_face_problems,
    patch_face_nodes)
from foammesh.core.mesh.census import MSH_ADVICE, MSH_READER
from foammesh.core.mesh.msh_scene import (
    SURFACE_TYPES, VOLUME_TYPES)
from foammesh.core.quantities import count_text

#: VTK cell type -> MSH element type, inverted from the one table this
#: application already keeps for reading MSH files back. The node orders agree
#: between the two but for the prism -- see ``core.mesh.msh_scene``.
MSH_VOLUME_TYPE = {vtk: msh for msh, (vtk, _nodes) in VOLUME_TYPES.items()}
MSH_SURFACE_TYPE = {vtk: msh for msh, (vtk, _nodes) in SURFACE_TYPES.items()}

#: What snappyHexMesh leaves at every refinement transition, named rather than
#: numbered so a refusal reads as a sentence.
_VTK_POLYHEDRON = 42


class MshInterchangeError(ValueError):
    """The case could not be written as an MSH interchange, and why."""


@dataclass(frozen=True)
class InterchangeReport:
    """What was written, and therefore what reading it back has to give.

    The counts and names an export holds the converted file against. They come
    from the mesh that was written, never from the writer having returned.
    """

    path: Path
    nodes: int
    cells: int
    groups: tuple
    boundary_faces: int

    #: Every cell is in a named volume, so Gmsh writes them all without
    #: "save all", which costs an MSH 2.2 file its names (DP-7500).
    all_named: bool = False

    def to_dict(self) -> dict:
        return {'path': str(self.path), 'nodes': self.nodes,
                'cells': self.cells, 'groups': list(self.groups),
                'boundary_faces': self.boundary_faces}


def _refuse_unwritable(interior, patches) -> None:
    """Refuse a mesh MSH cannot hold, naming how much of it is the problem."""
    volume_offenders: dict = {}
    for index in range(interior.GetNumberOfCells()):
        code = interior.GetCellType(index)
        if code not in MSH_VOLUME_TYPE:
            volume_offenders[code] = volume_offenders.get(code, 0) + 1
    surface_offenders = 0
    for _name, block in patches:
        for index in range(block.GetNumberOfCells()):
            if block.GetCellType(index) not in MSH_SURFACE_TYPE:
                surface_offenders += 1
    if not volume_offenders and not surface_offenders:
        return

    parts = []
    total = sum(volume_offenders.values())
    if total:
        polyhedra = volume_offenders.get(_VTK_POLYHEDRON, 0)
        cells = interior.GetNumberOfCells()
        if polyhedra:
            parts.append(f'{polyhedra} of {cells} cells '
                         f'{"is" if polyhedra == 1 else "are"} polyhedral')
        other = total - polyhedra
        if other:
            codes = ', '.join(str(code) for code in sorted(volume_offenders)
                              if code != _VTK_POLYHEDRON)
            parts.append(f'{other} cells have unsupported VTK types ({codes})')
    if surface_offenders:
        parts.append(
            f'{surface_offenders} boundary '
            f'{"face has" if surface_offenders == 1 else "faces have"} '
            'five or more vertices')
    raise MshInterchangeError(
        MSH_READER + '; ' + ', and '.join(parts) + '. ' + MSH_ADVICE)


def _group_label(name: str, used: set) -> str:
    """A ``$PhysicalNames`` label: quoted, so only the quote needs removing."""
    label = str(name).replace('"', '').strip() or 'patch'
    if label in used:
        suffix = 2
        while f'{label}_{suffix}' in used:
            suffix += 1
        label = f'{label}_{suffix}'
    used.add(label)
    return label


def _msh_prisms(types, offsets, nodes):
    """*nodes* with the corners of every prism in the order MSH has them.

    DP-7488. Written in VTK's order, every prism was inside out in the file.
    """
    first = offsets[:-1][types == 13]
    if not len(first):
        return nodes
    nodes = nodes.copy()
    for low, high in ((1, 2), (4, 5)):
        nodes[first + low], nodes[first + high] = (
            nodes[first + high], nodes[first + low])
    return nodes


def _volume_tags(cells: int, regions) -> tuple:
    """``(region number of each cell, names)``; 0 is a cell of no region.

    An element is in one MSH volume only, so of two regions that share a cell
    the first keeps it.
    """
    tags = np.zeros(cells, dtype=np.int64)
    names: list = []
    used: set = set()
    for name, labels in dict(regions or {}).items():
        held = np.zeros(cells, dtype=bool)
        held[slice(None) if labels is None else np.asarray(
            labels, dtype=np.int64)] = True
        held &= tags == 0
        if held.any():
            names.append(_group_label(name, used))
            tags[held] = len(names)
    return tags, names


def write_msh_interchange(interior, patches, path,
                          regions=None) -> InterchangeReport:
    """Write *interior* plus named *patches* as MSH 2.2, and say what went in.

    *regions* is ``{name: cell numbers, or None for every cell}`` (DP-7500):
    the names of the mesh's volumes. Without it no volume is named.

    ``patches`` is the ``(name, block)`` sequence
    :func:`~foammesh.core.export.vtk_export.load_case_blocks` returns. Patch
    blocks carry their own point arrays while MSH indexes one global list, so
    patch points are matched back to interior points -- the same join the SU2
    export makes (:mod:`~foammesh.core.export.patch_faces`), and a face that
    cannot be matched aborts the write, because half a boundary is worse than
    no file.
    """
    path = Path(path)
    named = [(name, block) for name, block in patches if block.GetNumberOfCells()]
    _refuse_unwritable(interior, named)

    if not interior.GetNumberOfPoints() or not interior.GetNumberOfCells():
        raise MshInterchangeError('this case has no internal mesh to export')

    used: set = set()
    labels = [_group_label(name, used) for name, _block in named]

    from vtkmodules.util.numpy_support import vtk_to_numpy

    points = vtk_to_numpy(interior.GetPoints().GetData())
    types, offsets, nodes = block_cells(interior)
    unmatched = 0
    markers: list = []
    for name, faces, missed in patch_face_nodes(points, named):
        markers.append((name, faces))
        unmatched += missed
    if unmatched:
        raise MshInterchangeError(
            f'{count_text(unmatched, "boundary face")} could not be matched '
            'to an interior point; the exported patches would be incomplete')
    problems = marker_face_problems(
        cells_by_type(types, offsets, nodes), markers)
    if problems:
        raise MshInterchangeError(
            'the exported patches would not be the boundary of the mesh: '
            + '; '.join(problems))

    nodes = _msh_prisms(types, offsets, nodes)
    boundary_faces = sum(len(faces) for _name, faces in markers)
    volumes, volume_names = _volume_tags(len(types), regions)
    volumes[volumes > 0] += len(markers)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='ascii', newline='\n') as stream:
        stream.write('$MeshFormat\n2.2 0 8\n$EndMeshFormat\n'
                     f'$PhysicalNames\n{len(labels) + len(volume_names)}\n')
        stream.writelines(f'2 {tag} "{label}"\n'
                          for tag, label in enumerate(labels, start=1))
        # Numbered on from the surfaces: a UNV file keeps one name a number,
        # and a surface and a volume of one number lose one of the two.
        stream.writelines(f'3 {tag} "{label}"\n' for tag, label in enumerate(
            volume_names, start=len(labels) + 1))
        stream.write(f'$EndPhysicalNames\n$Nodes\n{len(points)}\n')
        for start in range(0, len(points), CHUNK):
            stream.writelines(
                f'{index} {x:.17g} {y:.17g} {z:.17g}\n'
                for index, (x, y, z) in enumerate(
                    points[start:start + CHUNK].tolist(), start + 1))
        stream.write('$EndNodes\n$Elements\n'
                     f'{len(types) + boundary_faces}\n')
        # Volume elements get an elementary entity of their own and, unless
        # *regions* names them, no physical group: the polyMesh names
        # boundaries, not the interior, and inventing a name for the volume
        # would put a group in the exported file that the case never had.
        for start in range(0, len(types), CHUNK):
            ends = offsets[start:start + CHUNK + 1]
            row = list(map(str, (nodes[ends[0]:ends[-1]] + 1).tolist()))
            ends = (ends - ends[0]).tolist()
            stream.writelines(
                f'{start + at + 1} {MSH_VOLUME_TYPE[kind]} 2 {tag} {tag + 1} '
                f'{" ".join(row[ends[at]:ends[at + 1]])}\n'
                for at, (kind, tag) in enumerate(zip(
                    types[start:start + CHUNK].tolist(),
                    volumes[start:start + CHUNK].tolist())))
        number = len(types)
        triangle, quadrilateral = MSH_SURFACE_TYPE[5], MSH_SURFACE_TYPE[9]
        for tag, (_name, faces) in enumerate(markers, start=1):
            for start in range(0, len(faces), CHUNK):
                stream.writelines(
                    f'{index} {triangle} 2 {tag} {tag + 1} '
                    f'{a + 1} {b + 1} {c + 1}\n' if d == NO_NODE else
                    f'{index} {quadrilateral} 2 {tag} {tag + 1} '
                    f'{a + 1} {b + 1} {c + 1} {d + 1}\n'
                    for index, (a, b, c, d) in enumerate(
                        faces[start:start + CHUNK].tolist(), number + 1))
                number += len(faces[start:start + CHUNK])
        stream.write('$EndElements\n')

    return InterchangeReport(
        path=path, nodes=len(points), cells=interior.GetNumberOfCells(),
        groups=(*labels, *volume_names), boundary_faces=boundary_faces,
        all_named=bool((volumes > 0).all()))
