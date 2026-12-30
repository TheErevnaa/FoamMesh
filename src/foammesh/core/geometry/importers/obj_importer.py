#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Headless OBJ import via VTK.

An OBJ says where its sub-surfaces are with ``g``/``o`` lines, and until
plan 30 WP6 the reader threw them away: a two-group OBJ imported as one
boundary, so neither mesher could ever name its pieces. vtkOBJReader keeps
no record of them, so the groups are read from the file text and matched to
the faces by position -- and dropped entirely if the counts disagree, since
a mis-shifted grouping is worse than none.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import re
import tempfile

import numpy as np

from vtkmodules.vtkCommonDataModel import vtkPolyData
from vtkmodules.vtkIOGeometry import vtkOBJReader

from .base import ImportedSurface, ImportResult, empty_note, refuse_unreadable
from .stl_importer import unique_names

NOT_MATCHED = ('The groups in the file could not be matched to its faces, so '
               'it is one surface.')
TOO_FEW = ('Left out, because it has fewer than three points: 1 face.',
           'Left out, because they have fewer than three points: {0:,} faces.')
AGAIN = 'Export it again, or get a correct copy of it.'
#: How much of the text is looked at in one step. A step holds the
#: interpreter, and with it the window, until it is done.
_PIECE = 1 << 20
_REMARK = re.compile(rb'#[^\n]*+')
# With the LF before the line: it is found much sooner than its beginning.
_INDENT = re.compile(rb'\n[ \t]++')
_OTHER = re.compile(rb'(?:\n(?![vf][ \t\n])[^\n]*+(?=\n))++')
_BESIDE = re.compile(rb'(?<=\d)/[^ \t\n]*+')
_NUMBER = (rb'(?:[-+]?+(?:\d++(?:\.\d*+)?+|\.\d++)(?:[eE][-+]?+\d++)?+'
           rb'|[-+]?+(?i:nan|inf(?:inity)?+))')
#: A point of three numbers or more, and a face of three corners or more.
_WHOLE = (rb'v(?:[ \t]++' + _NUMBER + rb'){3,}+[ \t]*+\n'
          rb'|f(?:[ \t]++-?+[1-9]\d{0,8}+){3,}+[ \t]*+\n')
_ALL_WHOLE = re.compile(rb'(?:' + _WHOLE + rb')*+')
_WRONG = re.compile(rb'^(?!' + _WHOLE + rb')[^\n]++', re.M)
_SHORT = re.compile(rb'^f(?:[ \t]++[^ \t\n]++){0,2}+[ \t]*+\n', re.M)
_ZERO = re.compile(rb'^f[^\n]*[ \t]-?0++(?=[ \t\n])', re.M)
_TOO_LARGE = re.compile(rb'^f(?:[ \t]++-?+\d++){3,}+[ \t]*+$', re.M)

_GROUP = re.compile(r'\n[ \t]*+[go](?=[ \t\n]|\Z)')
_GROUP_OR_FACE = re.compile(
    r'^[ \t]*+([gof])(?:[ \t]([^\n]*+))?(?=\n|\Z)', re.M)


def _pieces(data: bytes):
    """*data* in pieces of whole lines, a line written on more than one line
    in one, each ended by one LF."""
    at = len(b'\xef\xbb\xbf') if data.startswith(b'\xef\xbb\xbf') else 0
    while at < len(data):
        end = at + _PIECE
        while True:
            cut = [found for found in (data.find(b'\n', end),
                                       data.find(b'\r', end, end + 4096))
                   if found >= 0]
            end = min(cut) + 1 if cut else len(data)
            if data[end - 1:end + 1] == b'\r\n':
                end += 1
            if not data[at:end].rstrip(b'\r\n').endswith(b'\\') \
                    or end >= len(data):
                break
        piece = data[at:end]
        at = end
        if b'\r' in piece:
            piece = piece.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        if b'\\' in piece:
            piece = piece.replace(b'\\\n', b' ')
        yield piece if piece.endswith(b'\n') else piece + b'\n'


def _kept(piece: bytes) -> bytes:
    """The points of *piece* and its faces by their points."""
    if b'#' in piece:
        piece = _REMARK.sub(b'', piece)
    piece = _INDENT.sub(b'\n', b'\n' + piece)
    piece = _OTHER.sub(b'', piece)[1:]
    if b'/' not in piece:
        return piece
    # What _BESIDE takes away, for the millions a file may have of them.
    held = np.frombuffer(piece, np.uint8)
    beside = held == ord('/')
    blank = (held == ord(' ')) | (held == ord('\t')) | (held == ord('\n'))
    if (beside[1:] & blank[:-1]).any():
        return _BESIDE.sub(b'', piece)
    at = np.arange(held.size, dtype=np.int32)
    return held[np.maximum.accumulate(np.where(blank, at, -1))
                >= np.maximum.accumulate(np.where(beside, at, -1))].tobytes()


def _refuse_line(name: str, data: bytes, wrong: bytes) -> None:
    """Refuse the file for its line that :func:`_kept` keeps as *wrong*."""
    data = data.removeprefix(b'\xef\xbb\xbf').replace(
        b'\r\n', b'\n').replace(b'\r', b'\n').replace(b'\\\n', b' \0')
    place = 1
    for line in data.split(b'\n'):
        if _kept(line.replace(b'\0', b'') + b'\n').strip() == wrong.strip():
            break
        place += 1 + line.count(b'\0')
    shown = wrong.strip().decode('latin-1')
    shown = shown if len(shown) <= 60 else shown[:57] + '...'
    raise ValueError(
        f'{name} cannot be read, because line {place:,} of it is not a whole '
        f'point or face: "{shown}". {AGAIN}')


@contextmanager
def readable_obj(path, notes: list | None = None):
    """A copy of the OBJ *path* that holds its points and its faces by their
    points, and nothing else.

    DP-9581. vtkOBJReader looks up the texture and normal numbers of a face,
    and a point of a line, in what it has read. One that is not in the file
    ended the program. FoamMesh uses neither. The reader also gave nothing at
    all for a file with one line it could not follow, for a remark after a
    face, and for a face of two points, which is no surface: it is left out, and
    *notes* say so.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError:
        data = b''              # VTK says that there is no such file
    if data.startswith(b'PK\x03\x04'):
        raise ValueError(f'{path.name} is a ZIP archive, not an OBJ file. '
                         'Unpack it and import the file inside.')
    if b'\0' in data:
        raise ValueError(f'{path.name} cannot be read, because it holds bytes '
                         f'that are not text. {AGAIN}')
    short, plain = 0, []
    for piece in _pieces(data):
        piece = _kept(piece)
        if _ALL_WHOLE.match(piece).end() != len(piece):
            piece, some = _SHORT.subn(b'', piece)
            short += some
            if _ZERO.search(piece):
                raise ValueError(
                    f'{path.name} cannot be read, because a face in it uses '
                    'point 0, and the points of an OBJ file are counted from '
                    f'1. {AGAIN}')
            if wrong := _WRONG.search(piece):
                if _TOO_LARGE.match(wrong.group()):
                    raise ValueError(_not_there(path.name, b'\n'.join(
                        map(_kept, _pieces(data)))))
                _refuse_line(path.name, data, wrong.group())
        plain.append(piece)
    if short and notes is not None:
        notes.append(TOO_FEW[short > 1].format(short))
    handle, name = tempfile.mkstemp(suffix='.obj', prefix='foammesh-')
    try:
        with os.fdopen(handle, 'wb') as out:
            out.writelines(plain)
        yield Path(name)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def _not_there(name: str, plain: bytes) -> str:
    return (f'{name} cannot be read, because a face in it uses a point that '
            f'is not in the file, which holds '
            f'{len(re.findall(rb"^v", plain, re.M)):,}. {AGAIN}')


def obj_polydata(path, notes: list | None = None):
    """The OBJ *path* as VTK reads it, in the points of the file. The one way
    an OBJ is read."""
    from ..exact_points import with_exact_points

    path = Path(path)
    with readable_obj(path, notes) as plain:
        reader = vtkOBJReader()
        reader.SetFileName(str(plain))
        reader.Update()
        polydata = vtkPolyData()
        polydata.ShallowCopy(reader.GetOutput())
        refuse_unreadable(polydata, path.name)
        if not polydata.GetNumberOfPolys():
            text = plain.read_bytes()
            if re.search(rb'^f', text, re.M):       # counted back too far
                raise ValueError(_not_there(path.name, text))
        return with_exact_points(polydata, plain)                   # DP-9467


def _text(path) -> str:
    """DP-7431. An OBJ does not say how its letters are written: UTF-8 if
    they can be read so, else the Western European Windows set."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return ''
    for encoding in ('utf-8-sig', 'cp1252'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('latin-1')


def group_names(path) -> tuple[list[str], list[int], list[str], list[str]]:
    """``(names, group index of each face, names as written, left out)``.

    No face has an index when the faces are in fewer than two groups; the
    name of the one group is given if the file has one. A nameless group
    is called ``group_<n>``, and a repeated name is suffixed, so the list can
    key a patch record. DP-7429: a group with no face is no surface; its name
    is in the last list. Faces before the first group line are in the group
    the format calls ``default``.

    Lines of one name inside an object are one group, and stay apart between
    objects. However many the file names, each is a surface (DP-9468).
    """
    written: list[str] = []
    faces: list[int] = []
    current = -1
    of_object: dict[str, int] = {}
    #: DP-9504. The groups below each object line, that line first.
    objects: list[list[int]] = []
    text = _text(path).replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace('\\\n', ' ')
    if not _GROUP.search('\n' + text):
        return [], [], [], []
    for line in _GROUP_OR_FACE.finditer(text):
        keyword, rest = line.group(1), (line.group(2) or '').replace('\t', ' ')
        if keyword in ('g', 'o'):
            name = rest.strip()
            if keyword == 'o':
                of_object = {}
                objects.append([])
            if not name or name not in of_object:
                written.append(name)
                of_object[name] = len(written) - 1
                if objects:
                    objects[-1].append(len(written) - 1)
            current = of_object[name]
        elif len(rest.partition('#')[0].split()) > 2:
            faces.append(current)
    ungrouped = -1 in faces
    if ungrouped:
        written.insert(0, 'default')
        faces = [group + 1 for group in faces]
        objects = [[group + 1 for group in held] for held in objects]
    used = sorted(set(faces))
    # An object line above groups that hold its triangles lost nothing.
    there = set(used).union(held[0] for held in objects
                            if not set(used).isdisjoint(held))
    left_out = [name for index, name in enumerate(written)
                if name and index not in there]
    if len(used) == 1:
        only = [] if ungrouped else [written[used[0]]]
        only = [name for name in only if name]
        return only, [], only, left_out
    if len(used) < 2:
        return [], [], [], []
    position = {group: index for index, group in enumerate(used)}
    written = [written[group] for group in used]
    return (unique_names(written, 'group'),
            [position[group] for group in faces], written, left_out)


def weld_coincident_points(polydata) -> int:
    """Merge points that sit at exactly the same place; return how many went.

    DP-1158. ``vtkOBJReader`` gives a corner its own point whenever its
    ``f`` entry names a different normal or texture coordinate, so an OBJ
    written with one normal per face (``f a//n b//n c//n``) -- which most
    exporters do for a faceted model -- and a plain triangle soup both
    arrive as one disconnected triangle per face. Every check downstream
    then sees thousands of one-triangle shells: MEASURED, a 1 MB soup OBJ
    peaked at 10.3 GB in the shell-pair check and a 0.56 MB per-face-normal
    OBJ raised MemoryError under 12 GB.

    Only exactly coincident coordinates are merged, so no geometry moves,
    and no cell is added or removed, so the per-face group ids still line up
    with the faces. Point data is dropped when anything merged: a normal or
    texture coordinate that differed between the faces sharing a corner has
    no single value at the welded point, and nothing downstream reads them.
    A file with no coincident points is returned exactly as read.
    """
    import numpy as np
    from vtkmodules.util.numpy_support import (numpy_to_vtk,
                                               numpy_to_vtkIdTypeArray,
                                               vtk_to_numpy)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray

    points = polydata.GetPoints()
    if points is None or points.GetNumberOfPoints() < 2:
        return 0
    coordinates = vtk_to_numpy(points.GetData())
    _, first, inverse = np.unique(coordinates, axis=0, return_index=True,
                                  return_inverse=True)
    inverse = np.asarray(inverse).reshape(-1)
    if first.size == coordinates.shape[0]:
        return 0
    # Keep the welded points in the order they first appear, so a file that
    # merges only a few points keeps its numbering otherwise.
    order = np.argsort(first, kind='stable')
    rank = np.empty_like(order)
    rank[order] = np.arange(order.size)
    remap = rank[inverse].astype(np.int64)
    welded = vtkPoints()
    welded.SetData(numpy_to_vtk(
        np.ascontiguousarray(coordinates[first[order]]), deep=True))
    # Fresh cell arrays rather than rewriting the reader's in place, which a
    # shallow copy still shares.
    for getter, setter in (('GetVerts', 'SetVerts'), ('GetLines', 'SetLines'),
                           ('GetPolys', 'SetPolys'), ('GetStrips', 'SetStrips')):
        cells = getattr(polydata, getter)()
        if cells is None or cells.GetNumberOfCells() == 0:
            continue
        offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
        connectivity = remap[vtk_to_numpy(cells.GetConnectivityArray())]
        rebuilt = vtkCellArray()
        rebuilt.SetData(numpy_to_vtkIdTypeArray(offsets, deep=True),
                        numpy_to_vtkIdTypeArray(connectivity, deep=True))
        getattr(polydata, setter)(rebuilt)
    polydata.SetPoints(welded)
    polydata.GetPointData().Initialize()
    return int(coordinates.shape[0] - first.size)


def read_obj(path) -> ImportResult:
    path = Path(path)
    notes: list[str] = []
    polydata = obj_polydata(path, notes)
    weld_coincident_points(polydata)
    names, face_groups, written, left_out = group_names(path)
    derived = False
    if len(names) > 1 and len(face_groups) == polydata.GetNumberOfCells():
        from vtkmodules.vtkCommonCore import vtkIntArray

        from ..cad.surface_split import FACE_ID_ARRAY
        face_ids = vtkIntArray()
        face_ids.SetName(FACE_ID_ARRAY)
        face_ids.SetNumberOfTuples(len(face_groups))
        for cell_id, group in enumerate(face_groups):
            face_ids.SetValue(cell_id, int(group))
        polydata.GetCellData().RemoveArray(FACE_ID_ARRAY)
        polydata.GetCellData().AddArray(face_ids)
        derived = True
    elif len(names) > 1:
        names, written = [], []
        left_out = []
        notes.append(NOT_MATCHED)
    if left_out:
        notes.append(empty_note(left_out))
    surface = ImportedSurface(name=path.stem, polydata=_triangles(polydata),
                              source_file=str(path), solid_names=names,
                              derived_names=derived, written_names=written,
                              notes=notes)
    return ImportResult(surfaces=[surface], source_format='obj')


def _triangles(polydata):
    """DP-7428. A face of an OBJ may have any number of corners; the file the
    mesher is handed holds triangles. Each keeps the group of its face."""
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    polys = polydata.GetPolys()
    if (polydata.GetNumberOfPolys() == polydata.GetNumberOfCells()
            and polys.GetMaxCellSize() <= 3):
        return polydata
    triangulated = vtkTriangleFilter()
    triangulated.SetInputData(polydata)
    triangulated.PassVertsOff()
    triangulated.PassLinesOff()
    triangulated.Update()
    return triangulated.GetOutput()
