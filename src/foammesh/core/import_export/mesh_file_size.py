"""How large the mesh in a file is, read before the file is brought in.

Only the points are read. The figures are the ones the converter makes metres
of, so the person sees what the unit they choose comes to. A file whose points
are not found here gives ``None``; the converter has the last word on it.
"""
from __future__ import annotations

import re
import struct
from itertools import islice
from pathlib import Path

import numpy as np

from .converter import ConverterFormat, _star_files, _unv_blocks

#: Metres in one of the units a mesh file can be in.
UNITS = {'m': 1.0, 'mm': 1.0e-3, 'cm': 1.0e-2, 'in': 0.0254}
UNIT_NAMES = {'m': 'metres', 'mm': 'millimetres', 'cm': 'centimetres',
              'in': 'inches'}
#: Lines read before their numbers are made.
_LINES = 100_000


class _Box:
    """The box of the points that came by."""

    def __init__(self):
        self.low = np.full(3, np.inf)
        self.high = np.full(3, -np.inf)

    def add(self, points) -> None:
        points = np.asarray(points, dtype=float)
        if len(points):
            self.low = np.minimum(self.low, points.min(axis=0))
            self.high = np.maximum(self.high, points.max(axis=0))

    def rows(self, lines, columns: int, first: int, axes: int = 3) -> None:
        """Take *axes* numbers from column *first* of lines of *columns*."""
        lines = iter(lines)
        while part := list(islice(lines, _LINES)):
            text = b' '.join(part).replace(b'D', b'E').replace(b'd', b'e')
            table = np.array(text.split(), dtype=float).reshape(-1, columns)
            points = np.zeros((len(table), 3))
            points[:, :axes] = table[:, first:first + axes]
            self.add(points)

    def size(self, divide: float = 1.0):
        sides = (self.high - self.low) / divide
        return (tuple(map(float, sides))
                if np.isfinite(sides).all() and sides.any() else None)


def _until(lines, end: bytes):
    for line in lines:
        if line.strip().startswith(end):
            return
        if line.strip():
            yield line


def _gmsh(source: Path, box: _Box) -> None:
    version, binary = '1', False
    with source.open('rb') as file:
        for line in iter(file.readline, b''):
            word = line.strip()
            if word == b'$MeshFormat':
                said = file.readline().split()
                version, binary = said[0].decode(), said[1] != b'0'
            elif word in (b'$Nodes', b'$NOD', b'$ParametricNodes'):
                break
        else:
            return
        lines = iter(file.readline, b'')
        if version.startswith('4'):
            (_msh4_binary if binary else _msh4)(file, lines, box, version)
            return
        count = int(next(lines))
        if binary:
            row = np.dtype([('n', '<i4'), ('at', '<f8', 3)])
            while count > 0:
                table = np.frombuffer(
                    file.read(min(count, _LINES) * row.itemsize), dtype=row)
                if not len(table):
                    return
                box.add(table['at'])
                count -= len(table)
            return
        # Version 3 may write the entity of a node after its place.
        first = next(lines, b'')
        columns = len(first.split())
        if columns >= 4:
            box.rows([first], columns, 1)
            for line in _until(lines, b'$End'):
                if len(line.split()) != columns:
                    box.rows([b' '.join(line.split()[:4])], 4, 1)
                else:
                    box.rows([line, *islice(_until(lines, b'$End'),
                                            count - 2)], columns, 1)
                    return


def _msh4(_file, lines, box: _Box, version: str) -> None:
    for _block in range(int(next(lines).split()[0])):
        head = [int(word) for word in next(lines).split()]
        parametric, count = head[2], head[3]
        if version.startswith('4.0'):
            columns = 4
        else:
            for _tag in islice(lines, count):
                pass
            columns = 3
        if parametric:
            box.rows((b' '.join(line.split()[:columns])
                      for line in islice(lines, count)),
                     columns, columns - 3)
        else:
            box.rows(islice(lines, count), columns, columns - 3)


def _msh4_binary(file, _lines, box: _Box, version: str) -> None:
    if version.startswith('4.0'):
        return
    for _block in range(struct.unpack('<4Q', file.read(32))[0]):
        dim, _tag, parametric, count = struct.unpack('<3iQ', file.read(20))
        file.seek(8 * count, 1)
        width = 3 + (dim if parametric else 0)
        table = np.frombuffer(file.read(8 * width * count), dtype='<f8')
        box.add(table.reshape(-1, width)[:, :3])


def _fluent(source: Path, box: _Box) -> None:
    title = re.compile(rb'\s*\(\s*10\s*\(([^()]*)\)\s*(\(?)(.*)', re.S)
    with source.open('rb') as lines:
        for line in lines:
            found = title.match(line)
            words = found.group(1).split() if found else []
            if len(words) < 3 or words[0] == b'0':
                continue
            axes = int(words[4], 16) if len(words) > 4 else 3
            rest = found.group(3)
            if not found.group(2):              # opened on the next line
                rest = next(lines, b'').strip()[1:]

            def points(rest=rest):
                if rest.strip():
                    yield rest.split(b')')[0]
                    if b')' in rest:
                        return
                for line in lines:
                    here = line.split(b')')[0]
                    if here.strip():
                        yield here
                    if b')' in line:
                        return
            box.rows(points(), axes, 0, axes)


def _gambit(source: Path, box: _Box) -> None:
    with source.open('rb') as lines:
        for line in lines:
            if line.split()[:2] == [b'NODAL', b'COORDINATES']:
                rows = _until(lines, b'ENDOFSECTION')
                first = next(rows)
                columns = len(first.split())
                box.rows([first], columns, 1, columns - 1)
                box.rows(rows, columns, 1, columns - 1)


def _universal(source: Path, box: _Box) -> float:
    """The points, and the number the file says to divide them by."""
    divide, block, at = 1.0, None, 0

    def places():
        nonlocal divide, block, at
        for line, kind in _unv_blocks(source):
            if line.strip() == b'-1':
                block = None
            elif kind is not None:
                block, at = kind, 0
            elif block is not None:
                at += 1
                if block in (b'781', b'2411') and at % 2 == 0:
                    yield line
                elif block == b'164' and at == 2:
                    divide = float(line[:25].replace(b'D', b'E'))
    box.rows(places(), 3, 0)
    return divide


def _ansys(source: Path, box: _Box) -> None:
    node = re.compile(rb'\s*N\s*,')
    with source.open('rb') as lines:
        box.rows((line.split(b',', 1)[1].replace(b',', b' ')
                  for line in lines if node.match(line)), 4, 1)


def _star(source: Path, box: _Box) -> None:
    points = next((item for item in _star_files(source)
                   if item.suffix.lower() == '.vrt'), None)
    if points is None:
        return
    with points.open('rb') as lines:
        first = next(lines, b'')
        if first.startswith(b'PROSTAR_'):
            next(lines, None)
        else:
            box.rows([b' '.join(first.split()[:4])], 4, 1)
        box.rows((b' '.join(line.split()[:4]) for line in lines
                  if line.strip()), 4, 1)


def _words(source: Path) -> list[bytes]:
    text = re.sub(rb'/\*.*?\*/|//[^\n]*', b' ', source.read_bytes(),
                  flags=re.S)
    return text.split()


def _cfx4(source: Path, box: _Box) -> None:
    words = _words(source)
    blocks, patches, glues = (int(word) for word in words[:3])
    at, points = 5, 0
    for _block in range(blocks):
        x, y, z = (int(word) + 1 for word in words[at + 1:at + 4])
        points += x * y * z
        at += 4
    at += 12 * patches + 6 * glues
    box.add(np.array(words[at:at + 3 * points], dtype=float).reshape(-1, 3))


def _plot3d(source: Path, box: _Box) -> None:
    from .converter import _plot3d_arguments

    words = source.read_bytes().split()
    flags = _plot3d_arguments(source)
    single = '-singleBlock' in flags
    each = 3 if '-noBlank' in flags else 4
    blocks, at = (1, 0) if single else (int(words[0]), 1)
    sizes = np.array(words[at:at + 3 * blocks], dtype=int).reshape(-1, 3)
    at += 3 * blocks
    for points in sizes.prod(axis=1):
        box.add(np.array(words[at:at + 3 * points], dtype=float)
                .reshape(3, -1).T)
        at += each * points


_READERS = {
    ConverterFormat.GMSH: _gmsh, ConverterFormat.FLUENT: _fluent,
    ConverterFormat.GAMBIT: _gambit, ConverterFormat.IDEAS_UNV: _universal,
    ConverterFormat.ANSYS: _ansys, ConverterFormat.CFX4: _cfx4,
    ConverterFormat.STAR_CD: _star, ConverterFormat.PLOT3D: _plot3d,
}


def mesh_file_size(fmt: ConverterFormat, source) -> tuple | None:
    """Length, width and height of the mesh in *source*, in the figures of the
    file, or ``None`` where they cannot be read."""
    box = _Box()
    try:
        divide = _READERS[fmt](Path(source), box) or 1.0
        return box.size(divide)
    except (OSError, ValueError, IndexError, StopIteration, RuntimeError,
            struct.error, ZeroDivisionError, MemoryError):
        return None


__all__ = ('UNITS', 'UNIT_NAMES', 'mesh_file_size')
