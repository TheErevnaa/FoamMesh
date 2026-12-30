#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Headless STL import via VTK.

Plan 28 WP7. An ASCII STL may hold several ``solid`` blocks, and those are
the only sub-surface structure the format can carry: a CAD exporter writes
one per face group, and FoamMesh's own named-solid writer writes one per
patch. Until WP7 the reader flattened every file to one surface, so a
multi-solid file imported as one boundary and a split geometry lost its
patches on the first re-read. Now a file with two or more solids comes back
tagged per solid in the ``cadFaceId`` cell array -- the same array a CAD
tessellation carries -- with the solid names kept on the surface.

Solids named ``face<N>`` (what the store writes) keep ``N`` as their id, so
a revision written from a split and read back has the ids its patch
records refer to. Any other names are numbered in file order.
"""
from __future__ import annotations

from contextlib import contextmanager
import io
import os
from pathlib import Path
import re
import tempfile

from vtkmodules.vtkIOGeometry import vtkSTLReader

from .base import ImportedSurface, ImportResult, refuse_unreadable

#: The array vtkSTLReader fills with the 0-based solid index of each facet.
_SOLID_TAG_ARRAY = 'STLSolidLabeling'
#: Matched on text decoded byte for byte (``latin-1``), so ``\s`` and ``\b``
#: may only mean the ASCII ones: the bytes of a letter are not a blank.
_SOLID_LINE = re.compile(r'^\s*solid\b\s*(.*?)\s*$', re.IGNORECASE | re.ASCII)
_SOLID_END = re.compile(rb'\bend[ \t]*solid\b[^\r\n]*', re.IGNORECASE)
_SOLID_PART = re.compile(rb'\b(solid|facet|endfacet)\b', re.IGNORECASE)
_OWN_NAME = re.compile(r'^face(\d+)$')
_BOM = b'\xef\xbb\xbf'


#: DP-7433. What a file that stops too early is told as.
NO_END = ('The file ends without closing its last surface, so it may be cut '
          'off and triangles may be missing. Check it against the original.')
CUT_OFF = ('the file is cut off: it ends in the middle of a triangle or a '
           'surface. Get a complete copy of it.')


def _is_ascii_stl(path: Path) -> bool:
    """A binary STL may start with the word ``solid`` too; the facet keyword
    inside the first kilobyte is what tells them apart.

    DP-7431. Letters outside English do not make a file binary: they are
    what a solid is called. A NUL byte does, and so does a size that is
    exactly what the facet count of a binary file asks for.
    """
    try:
        with path.open('rb') as stream:
            head = stream.read(1024)
        size = path.stat().st_size
    except OSError:
        return False
    text = head.removeprefix(_BOM).lstrip().lower()
    if not text.startswith(b'solid') or b'\0' in head:
        return False
    if len(head) >= 84 and size == 84 + 50 * int.from_bytes(
            head[80:84], 'little'):
        return False
    return b'facet' in text or b'endsolid' in text


def _name(raw: str) -> str:
    """The name in *raw*, which holds one character per byte of the file.

    An STL does not say how its letters are written: UTF-8 if they can be
    read so, else the Western European Windows set.
    """
    data = raw.encode('latin-1')
    for encoding in ('utf-8', 'cp1252'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw


def written_names(path) -> list[str]:
    """The ``solid`` names of an ASCII STL as the file writes them, ``''``
    for a solid with no name. Empty for a binary file."""
    path = Path(path)
    if not _is_ascii_stl(path):
        return []
    names: list[str] = []
    with path.open('rb') as stream:
        # DP-8091. Line by line only where the word is: a million triangles
        # are seven million lines, and took 6 s at every reading.
        while part := stream.read(1 << 20):
            part += stream.readline()
            if b'solid' not in part.lower():
                continue
            for line in io.StringIO(part.decode('latin-1'), newline=None):
                if not names and not line.isascii():
                    line = line.removeprefix(_BOM.decode('latin-1'))
                match = _SOLID_LINE.match(line)
                if match is not None:
                    names.append(_name(match.group(1)))
    return names


def _ending(path: Path) -> str:
    """How an ASCII STL stops: ``'whole'``, ``'unclosed'`` after a complete
    triangle with no ``endsolid``, or ``'broken'`` anywhere else."""
    with path.open('rb') as stream:
        stream.seek(max(0, path.stat().st_size - 8192))
        tail = stream.read()
    rest = _SOLID_END.split(tail)[-1]
    if not _SOLID_PART.search(rest):
        return 'whole'
    return ('unclosed' if rest.rstrip().lower().endswith(b'endfacet')
            else 'broken')


def _missing_note(path: Path) -> str:
    """What a binary STL shorter than its own triangle count says."""
    declared = facet_count(path)
    if declared is None:
        return ''
    held = (path.stat().st_size - 84) // 50
    if held >= declared:
        return ''
    return (f'The file says it holds {declared:,} triangles and has room for '
            f'{held:,}, so it may be cut off. Check it against the original.')


def unique_names(written, nameless: str = 'solid') -> list[str]:
    """*written* with a nameless piece called ``<nameless>_<index>`` and a
    repeated name suffixed, so the list can serve as region keys."""
    names: list[str] = []
    taken: set[str] = set()
    for position, name in enumerate(written, 1):
        name = name or f'{nameless}_{position}'
        candidate, suffix = name, 2
        while candidate in taken:
            candidate = f'{name}_{suffix}'
            suffix += 1
        taken.add(candidate)
        names.append(candidate)
    return names


def solid_names(path) -> list[str]:
    """The ``solid`` block names of an ASCII STL, in file order.

    Empty for a binary file. A nameless block is called ``solid_<index>``
    and a repeated name is suffixed, so the list can serve as region keys.
    """
    return unique_names(written_names(path))


@contextmanager
def readable_stl(path):
    """*path*, or a plain copy of it where VTK would misread the file.

    DP-7431. vtkSTLReader takes an ASCII file for a binary one when its
    first bytes hold a letter outside English or a byte order mark. The
    names are read from the file itself (:func:`written_names`).

    DP-7433. It also reads an ASCII file that is cut off as a binary one,
    which gives nothing or triangles that are not in the file. One that
    stops after a complete triangle is closed in the copy; any other is
    refused.
    """
    path = Path(path)
    if not _is_ascii_stl(path):
        yield path
        return
    ending = _ending(path)
    if ending == 'broken':
        raise ValueError(f'{path.name} cannot be read, because {CUT_OFF}')
    with path.open('rb') as stream:
        head = stream.read(1024)
    if head.isascii() and head.startswith(b'solid') and ending == 'whole':
        yield path
        return
    plain = bytes(range(128)) + b'_' * 128
    handle, name = tempfile.mkstemp(suffix='.stl', prefix='foammesh-')
    try:
        with os.fdopen(handle, 'wb') as out, path.open('rb') as stream:
            head = stream.read(1024).removeprefix(_BOM).lstrip()
            out.write(b'solid' + head[5:].translate(plain))
            while block := stream.read(1 << 20):
                out.write(block.translate(plain))
            if ending == 'unclosed':
                out.write(b'\nendsolid\n')
        yield Path(name)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def facet_count(path) -> int | None:
    """How many facets the file itself declares, before anything reads it.

    ``None`` when the number cannot be had from the file alone. A binary STL
    states its count in the four bytes after the 80-byte header; an ASCII one
    is counted by its ``facet`` keywords. This is deliberately not a VTK read:
    the whole point is to know what the reader was given, not what it kept.
    """
    path = Path(path)
    try:
        if not _is_ascii_stl(path):
            with path.open('rb') as stream:
                header = stream.read(84)
            if len(header) < 84:
                return None
            return int.from_bytes(header[80:84], 'little')
        facets = 0
        with path.open('r', encoding='ascii', errors='replace') as stream:
            for line in stream:
                if line.lstrip().lower().startswith('facet'):
                    facets += 1
        return facets
    except OSError:
        return None


def refuse_misread(polydata, names: list, name: str) -> None:
    """DP-9582. Refuse a text STL whose triangles are in a solid it does not
    have: VTK took the damaged text for a binary file, and none of the
    triangles is in it."""
    tags = polydata.GetCellData().GetArray(_SOLID_TAG_ARRAY)
    if not names or tags is None or not tags.GetNumberOfTuples():
        return
    from vtkmodules.util.numpy_support import vtk_to_numpy
    held = vtk_to_numpy(tags)
    if not ((held >= 0) & (held < len(names))).all():       # nan is neither
        raise ValueError(
            f'{name} cannot be read, because its text is damaged. Export it '
            'again, or get a correct copy of it.')


def face_ids_for(names: list[str]) -> list[int]:
    """The ``cadFaceId`` each solid gets: its own number when every name is
    ``face<N>`` with distinct ``N``, else its position in the file."""
    numbers = [_OWN_NAME.match(name) for name in names]
    if names and all(numbers):
        ids = [int(match.group(1)) for match in numbers]
        if len(set(ids)) == len(ids):
            return ids
    return list(range(len(names)))


#: More shells than this and the file is a mesh of loose facets, not an
#: assembly: naming each one would bury the geometry list under noise.
_MAX_DERIVED_GROUPS = 64
TOO_MANY_PIECES = ('The file names none of its {0:,} separate pieces, and they '
                   'are too many to be told apart, so it is one surface.')


def component_groups(polydata, stem: str, notes: list | None = None):
    """Tag each connected shell of *polydata* as its own face, or None.

    The binary STL format carries no names at all, so the only sub-surface
    structure such a file has is where its triangles stop touching. Two or
    more shells are two or more boundaries -- the same answer the ASCII
    reader gets from ``solid`` blocks -- and returning them here is what
    makes them patches. Returns ``(polydata, names)``; ``None`` when there
    is one shell, or so many that they cannot be meant as boundaries, which
    is added to *notes* (DP-9468).
    """
    from vtkmodules.vtkCommonCore import vtkIntArray
    from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter

    from ..cad.surface_split import FACE_ID_ARRAY

    if polydata.GetNumberOfCells() <= 0:
        return None
    connectivity = vtkPolyDataConnectivityFilter()
    connectivity.SetInputData(polydata)
    connectivity.SetExtractionModeToAllRegions()
    connectivity.ColorRegionsOn()
    connectivity.Update()
    count = int(connectivity.GetNumberOfExtractedRegions())
    if count > _MAX_DERIVED_GROUPS and notes is not None:
        notes.append(TOO_MANY_PIECES.format(count))
    if count < 2 or count > _MAX_DERIVED_GROUPS:
        return None
    output = connectivity.GetOutput()
    if output.GetNumberOfCells() != polydata.GetNumberOfCells():
        return None
    # Which array `ColorRegionsOn` fills depends on the VTK build: some write
    # the cell array, some only the point one. A triangle belongs to the
    # region of its points either way.
    regions = output.GetCellData().GetArray('RegionId')
    point_regions = output.GetPointData().GetArray('RegionId')
    if regions is None and point_regions is None:
        return None
    face_ids = vtkIntArray()
    face_ids.SetName(FACE_ID_ARRAY)
    face_ids.SetNumberOfTuples(output.GetNumberOfCells())
    for cell_id in range(output.GetNumberOfCells()):
        if regions is not None:
            region = int(regions.GetTuple1(cell_id))
        else:
            cell = output.GetCell(cell_id)
            region = int(point_regions.GetTuple1(cell.GetPointId(0)))
        face_ids.SetValue(cell_id, region)
    output.GetCellData().RemoveArray('RegionId')
    output.GetPointData().RemoveArray('RegionId')
    output.GetCellData().RemoveArray(FACE_ID_ARRAY)
    output.GetCellData().AddArray(face_ids)
    # DP-9466. These names do not say that somebody meant each piece.
    from ..diagnostics.checks import UNNAMED_PIECES
    mark = vtkIntArray()
    mark.SetName(UNNAMED_PIECES)
    output.GetFieldData().AddArray(mark)
    return output, [f'{stem}_{index + 1}' for index in range(count)]


def read_stl(path) -> ImportResult:
    path = Path(path)
    reader = vtkSTLReader()
    reader.ScalarTagsOn()
    with readable_stl(path) as readable:
        reader.SetFileName(str(readable))
        reader.Update()
    from ..exact_points import rounding_note, with_exact_points
    polydata = reader.GetOutput()
    refuse_unreadable(polydata, path.name)
    polydata = with_exact_points(polydata, path)                # DP-9467
    written = written_names(path)
    refuse_misread(polydata, written, path.name)
    names = unique_names(written)
    derived = False
    notes: list[str] = []
    cell_data = polydata.GetCellData()
    tags = cell_data.GetArray(_SOLID_TAG_ARRAY)
    if len(names) >= 2 and tags is not None:
        from vtkmodules.vtkCommonCore import vtkIntArray

        from ..cad.surface_split import FACE_ID_ARRAY

        ids = face_ids_for(names)
        face_ids = vtkIntArray()
        face_ids.SetName(FACE_ID_ARRAY)
        face_ids.SetNumberOfTuples(polydata.GetNumberOfCells())
        for cell_id in range(polydata.GetNumberOfCells()):
            index = int(tags.GetTuple1(cell_id))
            face_ids.SetValue(cell_id, ids[index] if 0 <= index < len(ids) else index)
        cell_data.RemoveArray(FACE_ID_ARRAY)
        cell_data.AddArray(face_ids)
    elif not names:
        # Binary: the file said nothing, so its shells are the only structure
        # it has. Until now every binary STL imported as a single boundary,
        # whatever it held.
        grouped = component_groups(polydata, path.stem, notes)
        if grouped is not None:
            polydata, names = grouped
            written = list(names)
            cell_data = polydata.GetCellData()
            derived = True
    else:
        names, written = names[:1], written[:1]
    # The reader's own tag array is a detail of this function; nothing
    # downstream reads it, and leaving it as the active scalars would make
    # every later writer and filter carry it along.
    cell_data.RemoveArray(_SOLID_TAG_ARRAY)
    if not _is_ascii_stl(path):
        note = _missing_note(path)
    else:
        note = NO_END if _ending(path) == 'unclosed' else ''
    rounded = rounding_note(polydata)
    if rounded:
        notes.append(rounded)
    surface = ImportedSurface(name=path.stem, polydata=polydata,
                              source_file=str(path), solid_names=names,
                              derived_names=derived, written_names=written,
                              notes=[*([note] if note else []), *notes])
    return ImportResult(surfaces=[surface], source_format='stl')
