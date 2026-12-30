#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""The points of a model far from the origin, in double precision.

DP-9467. The VTK readers hold a point in single precision, which has about
seven digits. A 2 m tank at map coordinates (500 000, 4 123 456) was rounded
to steps of 0.25 m: its facets were bent, some fell together, and the area
came out up to 18 % too large. For such a model the points are read again
from the file as they are written. A model near the origin is left as read.

Nothing here imports Qt.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import numpy as np

#: How many times its own size a model may lie from the origin before its
#: points are read in double precision. Single precision keeps a point to
#: 6e-8 of its distance, so at this limit to 6e-6 of the size of the model.
FAR = 100.0

_NUMBER = rb'[^\S\r\n]+(\S+)'
_VERTEX = re.compile(rb'^[^\S\r\n]*vertex' + 3 * _NUMBER, re.I | re.M)
_SOLID = re.compile(rb'^[^\S\r\n]*solid\b[^\S\r\n]*([^\r\n]*)', re.I | re.M)
SOLID_TAGS = 'STLSolidLabeling'

ROUNDED = (
    'The model is far from the origin, and this file keeps its points only '
    'to about {0} in the unit of the file. Small shapes are rounded. Move the '
    'model near the origin in the CAD program, or save it as a text STL.')


def is_far(bounds) -> bool:
    """Whether a model with these bounds is far from the origin for its size."""
    if bounds is None:
        return False
    values = [float(value) for value in bounds]
    size = math.dist(values[0::2], values[1::2])
    largest = max(map(abs, values))
    return math.isfinite(largest) and 0 < size * FAR < largest


def _bounds(points) -> tuple:
    low, high = points.min(axis=0), points.max(axis=0)
    return tuple(value for pair in zip(low, high) for value in pair)


def _is_double(polydata) -> bool:
    from vtkmodules.vtkCommonCore import VTK_DOUBLE

    return polydata.GetPoints().GetDataType() == VTK_DOUBLE


def far_and_exact(polydata) -> bool:
    """Whether *polydata* must be written with every digit of its points."""
    points = getattr(polydata, 'GetPoints', lambda: None)()
    return (points is not None and _is_double(polydata)
            and is_far(polydata.GetBounds()))


def welded(points):
    """``(points, number of each)``: corners at one place are one point.

    Two corners are at one place when they are so in single precision
    measured from the middle of the model, as they are for a model at the
    origin.
    """
    middle = (points.min(axis=0) + points.max(axis=0)) / 2
    near = (points - middle).astype(np.float32) + np.float32(0)
    keys = np.ascontiguousarray(near).view([('', np.float32)] * 3).ravel()
    _, first, number = np.unique(keys, return_index=True, return_inverse=True)
    order = np.argsort(first, kind='stable')
    rank = np.empty_like(order)
    rank[order] = np.arange(order.size)
    return points[first[order]], rank[np.asarray(number).reshape(-1)]


def surface(points, corners, sizes=None, tags=None):
    """Polydata in double precision of cells with *corners* into *points*."""
    from vtkmodules.util.numpy_support import (numpy_to_vtk,
                                               numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    held, cells, out = vtkPoints(), vtkCellArray(), vtkPolyData()
    held.SetDataTypeToDouble()
    held.SetData(numpy_to_vtk(np.ascontiguousarray(points, float), deep=True))
    corners = np.asarray(corners, np.int64).reshape(-1)
    sizes = (np.full(corners.size // 3, 3) if sizes is None
             else np.asarray(sizes))
    offsets = np.concatenate(([0], np.cumsum(sizes))).astype(np.int64)
    cells.SetData(numpy_to_vtkIdTypeArray(offsets, deep=True),
                  numpy_to_vtkIdTypeArray(corners, deep=True))
    out.SetPoints(held)
    out.SetPolys(cells)
    for name, values in (tags or {}).items():
        array = numpy_to_vtk(np.ascontiguousarray(values, np.int32), deep=True)
        array.SetName(name)
        out.GetCellData().AddArray(array)
    return out


def text_solids(path):
    """``(names, triangles (n, 3, 3), solid of each)`` of a text STL, or None."""
    from foammesh.core.sizing.staging import _is_binary

    raw = Path(path).read_bytes()
    if _is_binary(raw):
        return None
    names, places = [], []
    for found in _SOLID.finditer(raw):
        names.append(found.group(1).decode('utf-8', 'replace').strip())
        places.append(found.start())
    corners, at = [], []
    for found in _VERTEX.finditer(raw):
        corners.append(found.groups())
        at.append(found.start())
    if not corners or len(corners) % 3:
        return None
    try:
        points = np.array(corners).astype(float)
    except ValueError:
        return None
    solid = np.maximum(np.searchsorted(places, at[::3]) - 1, 0)
    return names or [''], points.reshape(-1, 3, 3), solid


def _of_stl(path):
    read = text_solids(path)
    if read is None:
        return None
    _names, triangles, solid = read
    points, number = welded(triangles.reshape(-1, 3))
    number = number.reshape(-1, 3)
    # As the reader does: a facet whose corners fall together is none.
    whole = ((number[:, 0] != number[:, 1]) & (number[:, 1] != number[:, 2])
             & (number[:, 2] != number[:, 0]))
    if not whole.any():
        return None
    return surface(points, number[whole], tags={SOLID_TAGS: solid[whole]})


def _of_obj(path, faces: int):
    """The faces of an OBJ in the order of the file, None if not *faces*."""
    points, corners, sizes = [], [], []
    text = Path(path).read_bytes().decode('latin-1').replace('\\\r\n', ' ')
    try:
        for line in text.replace('\\\n', ' ').splitlines():
            words = line.split()
            if not words:
                continue
            if words[0] == 'v':
                points.append([float(word) for word in words[1:4]])
            elif words[0] == 'f':
                face = [int(word.partition('/')[0]) for word in words[1:]
                        if not word.startswith('#')]
                corners.extend(n - 1 if n > 0 else len(points) + n
                               for n in face)
                sizes.append(len(face))
        points = np.array(points, float).reshape(-1, 3)
    except ValueError:
        return None
    if (len(sizes) != faces or not corners or min(corners) < 0
            or max(corners) >= len(points)):
        return None
    used, number = np.unique(corners, return_inverse=True)
    points, held = welded(points[used])
    return surface(points, held[np.asarray(number).reshape(-1)], sizes)


def with_exact_points(polydata, path):
    """*polydata*, read from the STL or OBJ *path*, in the points of the file.

    The same object for a model near the origin, a binary STL (which holds
    single precision itself) and a file that cannot be read again.
    """
    if polydata is None or not polydata.GetNumberOfPoints() \
            or not is_far(polydata.GetBounds()):
        return polydata
    suffix = Path(path).suffix.lower()
    try:
        exact = (_of_stl(path) if suffix == '.stl'
                 else _of_obj(path, polydata.GetNumberOfPolys())
                 if suffix == '.obj' else None)
    except OSError:
        exact = None
    return polydata if exact is None else exact


def rounding_note(polydata) -> str:
    """What to say of a surface that is far away and still rounded, or ''."""
    if polydata.GetPoints() is None or _is_double(polydata) \
            or not is_far(polydata.GetBounds()):
        return ''
    from foammesh.core.display_unit import significant

    largest = max(map(abs, polydata.GetBounds()))
    step = float(np.spacing(np.float32(largest)))
    return ROUNDED.format(significant(step))


def digits(points) -> str:
    """The format that keeps *points* of a text STL: more digits when far."""
    points = np.asarray(points, float).reshape(-1, 3)
    return '%.16g' if len(points) and is_far(_bounds(points)) else '%.9g'


# What OpenFOAM is handed ---------------------------------------------------
#: OpenFOAM reads an STL in single precision and an OBJ in double.
_MADE_FROM = '# The points of {0} in double precision\n'


def _group(name: str) -> str:
    """*name* as OpenFOAM reads the name of a solid."""
    name = re.sub(r'[\s"\'/;{}\\]', '', name) or 'patch0'
    return name if name[0].isalpha() or name[0] == '_' else f'"{name}"'


def _write_obj(source: Path, destination: Path) -> bool:
    from foammesh.support.utils import replace_retrying

    read = text_solids(source)
    if read is None:
        return False
    names, triangles, solid = read
    points, number = welded(triangles.reshape(-1, 3))
    number = number.reshape(-1, 3) + 1
    temporary = destination.with_suffix('.obj.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as stream:
        stream.write(_MADE_FROM.format(source.name))
        stream.writelines('v %.16g %.16g %.16g\n' % tuple(point)
                          for point in points)
        for index in dict.fromkeys(solid.tolist()):
            stream.write(f'g {_group(names[index])}\n')
            stream.writelines('f %d %d %d\n' % tuple(row)
                              for row in number[solid == index])
    replace_retrying(temporary, destination)
    return True


def _made_here(path: Path) -> bool:
    try:
        with path.open('rb') as stream:
            return stream.readline().decode('utf-8', 'replace').startswith(
                _MADE_FROM.partition('{')[0])
    except OSError:
        return False


def for_openfoam(text: str, folder, bounds) -> str:
    """The dictionary *text* with each STL of *folder* it names handed over as
    an OBJ of the same name, when the model of *bounds* is far away."""
    folder = Path(folder)
    if not is_far(bounds):
        return text

    def named(found):
        source = folder / f'{found.group(1)}.stl'
        exact = source.with_suffix('.obj')
        if not source.is_file() or (exact.exists() and not _made_here(exact)):
            return found.group(0)
        if exact.exists() and \
                exact.stat().st_mtime_ns >= source.stat().st_mtime_ns:
            return f'"{exact.name}"'
        return f'"{exact.name}"' if _write_obj(source, exact) \
            else found.group(0)

    return re.sub(r'"([^"/\\]+)\.stl"', named, text)


def drop_unused(folder, bounds) -> None:
    """Remove the OBJ files made here whose STL is gone or near the origin."""
    folder = Path(folder)
    if not folder.is_dir():
        return
    for path in folder.glob('*.obj'):
        if _made_here(path) and not (
                is_far(bounds) and path.with_suffix('.stl').is_file()):
            path.unlink(missing_ok=True)
