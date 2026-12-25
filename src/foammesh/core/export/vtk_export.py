#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""VTK/VTU export for visualization and diagnostics (headless)."""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path


def _set_points(block, points) -> None:
    from vtkmodules.util.numpy_support import numpy_to_vtk
    from vtkmodules.vtkCommonCore import vtkPoints

    held = vtkPoints()
    held.SetData(numpy_to_vtk(points, deep=True))
    block.SetPoints(held)


def _restore_precision(case, interior):
    """Give *interior* the points of its polyMesh, and return them.

    DP-7485. The reader rounds every coordinate to single precision; what is
    written to a file has to be the mesh. ``None`` where the case holds no
    points the reader could have rounded: the check of the export says so.
    """
    from vtkmodules.util.numpy_support import vtk_to_numpy

    from foammesh.core.export.source_mesh import source_points

    if interior.GetPoints() is None:
        return None
    found = source_points(case, vtk_to_numpy(interior.GetPoints().GetData()))
    if found is None:
        return None
    if _is_time_folder(found[0], case) and _in_constant(case):
        raise ValueError(
            'the case has a mesh of its own in constant/polyMesh, but the '
            f'one read is in {found[0].relative_to(case).as_posix()}; move '
            'that folder out of the case, then export again')
    _set_points(interior, found[1])
    return found[1]


def _in_constant(case) -> bool:
    return any(next(iter((case / 'constant').glob(f'{below}polyMesh/points*')),
                    None) for below in ('', '*/'))


def _is_time_folder(poly_mesh, case) -> bool:
    try:
        return poly_mesh.relative_to(case).parts[0] != 'constant'
    except (ValueError, IndexError):
        return False


#: One reading at a time: see the stand-in for time 0 below.
_READING = threading.Lock()


@contextlib.contextmanager
def _read_as_the_case(case):
    """The file that opens *case* in VTK's reader, at the mesh the case holds.

    DP-7668. That mesh is ``constant/polyMesh``. The reader starts at the
    first time folder, and takes a mesh found there instead: the 1, 2 and 3 a
    snappyHexMesh run without ``-overwrite`` leaves. Only at time 0 does it
    read ``constant``, so a case without that folder is lent an empty one.
    """
    marker = next(iter(sorted(case.glob('*.foam'))), None)
    transient = None if marker else case / '.foammesh-export.foam'
    start = None
    with _READING:
        if _in_constant(case) and not (case / '0').is_dir() and any(
                next(iter(case.glob(f'[0-9]*/{below}polyMesh')), None)
                for below in ('', '*/')):
            start = case / '0'
        try:
            if transient is not None:
                transient.write_text('', encoding='utf-8')
            if start is not None:
                try:
                    start.mkdir()
                except OSError as error:
                    raise ValueError(
                        'the case also holds a mesh in a time folder, and its '
                        'own mesh in constant/polyMesh cannot be read apart '
                        f'from it because {case} cannot be written to '
                        f'({error.strerror}); allow writing there, or move '
                        'the time folder out of the case') from error
            yield marker or transient
        finally:
            if transient is not None:
                transient.unlink(missing_ok=True)
            if start is not None:
                with contextlib.suppress(OSError):
                    start.rmdir()       # never one that holds something


def load_case_dataset(case_path):
    """Read a case's internal mesh into a ``vtkUnstructuredGrid`` headlessly.

    Uses VTK's own OpenFOAM reader, so no solver installation or PyFoam is
    required.  Raises ``ValueError`` when no internal mesh can be read.
    The points are the polyMesh's, in full precision.
    """
    from vtkmodules.vtkCommonDataModel import vtkDataObjectTreeIterator, vtkUnstructuredGrid
    from vtkmodules.vtkIOGeometry import vtkOpenFOAMReader

    case = Path(case_path)
    with _read_as_the_case(case) as marker:
        reader = vtkOpenFOAMReader()
        reader.SetFileName(str(marker))
        reader.SetCreateCellToPoint(False)
        reader.EnableAllPatchArrays()
        reader.Update()
        output = reader.GetOutput()
        iterator = vtkDataObjectTreeIterator()
        iterator.SetDataSet(output)
        iterator.VisitOnlyLeavesOn()
        iterator.InitTraversal()
        while not iterator.IsDoneWithTraversal():
            leaf = iterator.GetCurrentDataObject()
            if isinstance(leaf, vtkUnstructuredGrid) and leaf.GetNumberOfCells() > 0:
                _restore_precision(case, leaf)
                return leaf
            iterator.GoToNextItem()
        raise ValueError('VTK could not read an internal mesh from this case')


def load_case_blocks(case_path):
    """``(internal mesh, [(patch name, patch block)])`` for one case.

    Plan 31 DP-23. The reader has to be told twice to hand over the patches:
    ``EnableAllPatchArrays()`` leaves the individual arrays at status 0, so a
    caller that stops there gets the interior alone and every export built on
    it loses the boundaries. This is the one place that knows that, rather
    than each exporter learning it separately -- the SU2 export learned it
    first (Plan 28) and the Gmsh export needed exactly the same blocks.

    Raises ``ValueError`` when no internal mesh can be read.
    """
    from vtkmodules.vtkCommonDataModel import (
        vtkCompositeDataSet, vtkDataObjectTreeIterator, vtkPolyData,
        vtkUnstructuredGrid,
    )
    from vtkmodules.vtkIOGeometry import vtkOpenFOAMReader

    case = Path(case_path)
    with _read_as_the_case(case) as marker:
        reader = vtkOpenFOAMReader()
        reader.SetFileName(str(marker))
        reader.SetCreateCellToPoint(False)
        reader.EnableAllPatchArrays()
        reader.UpdateInformation()
        for index in range(reader.GetNumberOfPatchArrays()):
            reader.SetPatchArrayStatus(reader.GetPatchArrayName(index), 1)
        reader.Update()
        iterator = vtkDataObjectTreeIterator()
        iterator.SetDataSet(reader.GetOutput())
        iterator.VisitOnlyLeavesOn()
        iterator.InitTraversal()

        interior = None
        patches = []
        while not iterator.IsDoneWithTraversal():
            leaf = iterator.GetCurrentDataObject()
            name = ''
            if iterator.HasCurrentMetaData():
                name = iterator.GetCurrentMetaData().Get(
                    vtkCompositeDataSet.NAME()) or ''
            # Plan 28: classify by block name, not by sampling cell types.
            # The reader calls the interior `internalMesh` and every other leaf
            # is a patch, which is a fact about the reader rather than a guess.
            # Sampling the first 64 cells got both halves of the decision wrong
            # on a snappy mesh: a block of polyhedra matched neither set, so it
            # was silently dropped.
            if isinstance(leaf, (vtkUnstructuredGrid, vtkPolyData)) and \
                    leaf.GetNumberOfCells():
                if str(name) == 'internalMesh' or (
                        not name and isinstance(leaf, vtkUnstructuredGrid)):
                    if interior is None:
                        interior = leaf
                else:
                    patches.append((str(name) or f'patch_{len(patches)}', leaf))
            iterator.GoToNextItem()
        if interior is None:
            raise ValueError('no internal mesh could be read from this case')
        # DP-7273. Two points may share a position (the sides of a baffle),
        # so each patch carries the numbers its points have in the interior.
        # DP-7485. Then the points themselves, which the reader had rounded.
        from vtkmodules.util.numpy_support import vtk_to_numpy

        from foammesh.core.export.patch_faces import (
            POINT_IDS, number_patch_points)
        number_patch_points(case, interior, patches)
        points = _restore_precision(case, interior)
        for _name, block in patches if points is not None else ():
            numbers = block.GetPointData().GetArray(POINT_IDS)
            if numbers is not None:
                _set_points(block, points[vtk_to_numpy(numbers)])
        return interior, patches


def _read_vtu(path):
    from vtkmodules.vtkIOXML import vtkXMLUnstructuredGridReader

    reader = vtkXMLUnstructuredGridReader()
    reader.SetFileName(str(path))
    reader.Update()
    return reader.GetOutput()


def read_vtu_counts(path) -> tuple[int, int]:
    """Independent read-back used to validate a written .vtu file."""
    grid = _read_vtu(path)
    return grid.GetNumberOfPoints(), grid.GetNumberOfCells()


#: DP-7490. VTK volume cell of order 1 or 2 -> (the straight one, its corners).
#: The second-order prisms are numbered the other way round.
_STRAIGHT = {10: (10, range(4)), 12: (12, range(8)), 13: (13, range(6)),
             14: (14, range(5)), 24: (10, range(4)), 25: (12, range(8)),
             29: (12, range(8)), 26: (13, (0, 2, 1, 3, 5, 4)),
             32: (13, (0, 2, 1, 3, 5, 4)), 27: (14, range(5))}


def native_vtu_problems(path, source) -> list[str]:
    """Why the written ``.vtu`` is not the Gmsh mesh in *source* (DP-7488)."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    from foammesh.core.export.patch_faces import block_cells
    from foammesh.core.export.source_mesh import native_problems

    grid = _read_vtu(path)
    types, offsets, nodes = block_cells(grid)
    cells: dict = {}
    for written in np.unique(types).tolist():
        if written not in _STRAIGHT:
            continue
        kind, corners = _STRAIGHT[written]
        cells.setdefault(kind, []).append(nodes[
            offsets[:-1][types == written][:, None] + np.array(corners)])
    return native_problems(
        source, vtk_to_numpy(grid.GetPoints().GetData()),
        {kind: np.concatenate(rows) for kind, rows in cells.items()})


def vtu_problems(path, case, *, scale: float = 1.0) -> list[str]:
    """Why the written ``.vtu`` is not the polyMesh of *case* (DP-7485)."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    from foammesh.core.export.patch_faces import block_cells, cells_by_type
    from foammesh.core.export.source_mesh import mesh_problems

    grid = _read_vtu(path)
    if grid.GetPoints() is None or not grid.GetNumberOfCells():
        return ['it holds no mesh']
    types, offsets, nodes = block_cells(grid)
    polyhedra = None
    if (types == 42).any():
        faces = grid.GetPolyhedronFaces()
        ends = vtk_to_numpy(faces.GetOffsetsArray())
        sums = np.add.reduceat(
            vtk_to_numpy(faces.GetConnectivityArray()), ends[:-1])
        cells = grid.GetPolyhedronFaceLocations()
        rows = np.diff(vtk_to_numpy(cells.GetOffsetsArray()))
        total = np.append(0, np.cumsum(
            sums[vtk_to_numpy(cells.GetConnectivityArray())]))
        after = np.cumsum(rows)
        polyhedra = tuple(each[types == 42] for each in (
            rows, total[after] - total[after - rows]))
    return mesh_problems(
        case, vtk_to_numpy(grid.GetPoints().GetData()),
        cells_by_type(types, offsets, nodes), types, polyhedra=polyhedra,
        scale=scale)


def write_legacy_vtk(dataset, path) -> Path:
    """Write legacy ASCII .vtk — the interchange format Gmsh can open."""
    from vtkmodules.vtkIOLegacy import vtkUnstructuredGridWriter

    path = Path(path)
    writer = vtkUnstructuredGridWriter()
    writer.SetFileName(str(path))
    writer.SetInputData(dataset)
    if hasattr(writer, 'SetFileVersion'):
        # VTK 9.1+ writes legacy 5.1 (OFFSETS/CONNECTIVITY cell blocks),
        # which Gmsh does not read: every conversion failed with "Error
        # loading". The 4.2 layout is what Gmsh, and everything else that
        # reads legacy VTK, expects.
        writer.SetFileVersion(42)
    if writer.Write() != 1:
        raise OSError(f'could not write legacy VTK file: {path}')
    return path


def write_vtu(dataset, path) -> Path:
    """Write a vtkUnstructuredGrid (or polydata via append) to a .vtu file."""
    from vtkmodules.vtkIOXML import vtkXMLUnstructuredGridWriter
    from vtkmodules.vtkCommonDataModel import vtkUnstructuredGrid

    grid = dataset
    if not isinstance(dataset, vtkUnstructuredGrid):
        from vtkmodules.vtkFiltersCore import vtkAppendFilter
        app = vtkAppendFilter()
        app.SetInputData(dataset)
        app.Update()
        grid = app.GetOutput()

    path = Path(path)
    writer = vtkXMLUnstructuredGridWriter()
    writer.SetFileName(str(path))
    writer.SetInputData(grid)
    if writer.Write() != 1:
        raise OSError(f'could not write the VTU file: {path}')
    return path
