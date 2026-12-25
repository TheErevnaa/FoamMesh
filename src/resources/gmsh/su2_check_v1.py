"""Is a written SU2 mesh one body with every outer face in one marker?

DP-7812, DP-7813. SU2 has no check of its own that says so: a file whose
layer cells lay over the cells of the core, and one whose markers each held
the faces of all of them, were both reported as good. Read here from the file
itself, after it is written:

* a face that more than two elements use (elements overlap);
* a face one element uses that is in no marker (a boundary with no name);
* a face that is in two markers, or twice in one;
* a marker face that is on no element;
* fewer elements than the mesh has;
* an element of a two-dimensional mesh that has no area (DP-8892).

A marker on a face between two elements (an internal face, an interface) is
left alone: a solver can use it.

Faces are compared by a number made from their corners, whatever their order,
sorted once, so the cost grows as a sort does. MEASURED: 4 s for
10.4 million tetrahedra (a 497 MB file), one core. Numpy only.
"""
from __future__ import annotations

import mmap
import sys
from pathlib import Path

import numpy as np

try:
    from quantities import agreeing
except ImportError:         # the application loads this file by its path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from quantities import agreeing

#: VTK code -> (nodes in the file, corners of each face or edge).
_TRIANGLE = ((0, 1), (1, 2), (2, 0))
_QUAD = ((0, 1), (1, 2), (2, 3), (3, 0))
_TETRA = ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3))
_HEXA = ((0, 1, 2, 3), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5),
         (2, 3, 7, 6), (3, 0, 4, 7))
_PRISM = ((0, 1, 2), (3, 4, 5), (0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5))
_PYRAMID = ((0, 1, 2, 3), (0, 1, 4), (1, 2, 4), (2, 3, 4), (3, 0, 4))
CELLS = {10: (4, _TETRA), 12: (8, _HEXA), 13: (6, _PRISM), 14: (5, _PYRAMID),
         24: (10, _TETRA), 25: (20, _HEXA), 26: (15, _PRISM),
         27: (13, _PYRAMID)}
CELLS_2D = {5: (3, _TRIANGLE), 9: (4, _QUAD), 22: (6, _TRIANGLE),
            23: (8, _QUAD)}
#: VTK code of a marker element -> (nodes in the file, corners).
MARKERS = {3: (2, 2), 5: (3, 3), 9: (4, 4), 21: (3, 2), 22: (6, 3),
           23: (8, 4)}
#: How much text is turned into numbers at a time.
CHUNK = 64 << 20


class Unreadable(ValueError):
    """The file is not laid out as the Gmsh writer lays one out."""


def _mixed(count: int, seed: int):
    """One well mixed 64-bit number per node (splitmix64)."""
    with np.errstate(over='ignore'):
        value = (np.arange(count, dtype=np.uint64) + np.uint64(seed)) \
            * np.uint64(0x9E3779B97F4A7C15)
        value = (value ^ (value >> np.uint64(30))) \
            * np.uint64(0xBF58476D1CE4E5B9)
        value = (value ^ (value >> np.uint64(27))) \
            * np.uint64(0x94D049BB133111EB)
        return value ^ (value >> np.uint64(31))


def _runs(numbers, nodes_of, tail: int):
    """``(code, rows)`` of every run of one element type in *numbers*."""
    at = 0
    while at < len(numbers):
        code = int(numbers[at])
        if code not in nodes_of:
            raise Unreadable(f'element type {code}')
        width = 1 + nodes_of[code] + tail
        reach = 1024
        while True:
            codes = numbers[at:at + reach * width:width]
            other = np.flatnonzero(codes != code)
            if len(other) or at + reach * width >= len(numbers):
                break
            reach *= 8
        rows = int(other[0]) if len(other) else len(codes)
        end = at + rows * width
        if end > len(numbers):
            raise Unreadable('a row is cut short')
        yield code, numbers[at:end].reshape(rows, width)[:, 1:]
        at = end


def _block(text, start: int, count: int, known):
    """The *count* rows from *start*, in pieces, and where they end.

    The writer puts the number of the element after its nodes, except in a
    marker; which of the two it is, is read off the first row.
    """
    line = text[start:text.find(b'\n', start)].split()
    code = int(line[0])
    if code not in known:
        raise Unreadable(f'element type {code}')
    tail = len(line) - 1 - known[code]
    if tail not in (0, 1):
        raise Unreadable('a row of unexpected length')
    left, at = count, start
    while left > 0:
        stop = at + CHUNK
        if stop >= len(text):
            stop = len(text)
        else:
            stop = text.rfind(b'\n', at, stop) + 1
        letters = np.frombuffer(text, dtype=np.uint8, count=stop - at,
                                offset=at)
        ends = np.flatnonzero(letters == 10)
        del letters
        if len(ends) >= left:
            stop = at + int(ends[left - 1]) + 1
            rows = left
        else:
            rows = len(ends)
            if not rows:
                raise Unreadable('the file ends inside a block')
        numbers = np.fromstring(text[at:stop], dtype=np.int64, sep=' ')
        yield from _runs(numbers, known, tail)
        left -= rows
        at = stop


def _header(text, name: bytes, start: int = 0):
    """``(value, end of the line)`` of the next ``NAME=`` line."""
    at = text.find(name, start)
    while at > 0 and text[at - 1:at] != b'\n':
        at = text.find(name, at + 1)
    if at < 0:
        return None, -1
    end = text.find(b'\n', at)
    end = len(text) if end < 0 else end
    return text[at + len(name):end].strip(), end + 1


def _keys(text, seed: int):
    """The face numbers of the elements, sorted, those of each marker, and how
    many elements there are."""
    value, _ = _header(text, b'NPOIN=')
    points = int(value.split()[0]) if value else 0
    value, start = _header(text, b'NELEM=')
    if value is None:
        raise Unreadable('no NELEM')
    count = int(value.split()[0])
    mixed = _mixed(points, seed)
    faces, filled = np.zeros(0, dtype=np.uint64), 0
    if count:
        code = int(text[start:text.find(b'\n', start)].split()[0])
        cells = CELLS_2D if code in CELLS_2D else CELLS
        size, _end = _header(text, b'NDIME=')
        if cells is CELLS_2D and int((size or b'2').split()[0]) != 2:
            raise Unreadable('it is the mesh of a surface, not of a body')
        # Room for the most faces there can be; what is not used is never
        # touched, and one array is all a large mesh has to pay for.
        faces = np.empty(count * max(len(item[1]) for item in cells.values()),
                         dtype=np.uint64)
        for code, rows in _block(text, start, count,
                                 {key: item[0] for key, item
                                  in cells.items()}):
            corners = [mixed[rows[:, one]] for one
                       in range(max(map(max, cells[code][1])) + 1)]
            with np.errstate(over='ignore'):
                for face in cells[code][1]:
                    key = faces[filled:filled + len(rows)]
                    key[:] = corners[face[0]]
                    for one in face[1:]:
                        key += corners[one]
                    filled += len(rows)
    markers, at = [], 0
    while True:
        name, at = _header(text, b'MARKER_TAG=', at)
        if name is None:
            break
        value, at = _header(text, b'MARKER_ELEMS=', at)
        held, own = int((value or b'0').split()[0]), []
        if held:
            for code, rows in _block(text, at, held,
                                     {key: item[0] for key, item
                                      in MARKERS.items()}):
                with np.errstate(over='ignore'):
                    own.append(mixed[rows[:, :MARKERS[code][1]]].sum(
                        axis=1, dtype=np.uint64))
        markers.append((name.decode('utf-8', 'replace'),
                        np.concatenate(own) if own
                        else np.zeros(0, dtype=np.uint64)))
    faces = faces[:filled]
    faces.sort()
    return faces, markers, count


#: An element is flat below this share of the square of its longest side.
NO_AREA = 1e-12


def without_area(text) -> int:
    """How many elements of a two-dimensional mesh have no area.

    DP-8892. The file of a section that stands on the XY plane is a line, and
    every other rule here holds for it. A file whose points are not two
    numbers and an index is not judged.
    """
    size, _end = _header(text, b'NDIME=')
    value, start = _header(text, b'NPOIN=')
    if size is None or int(size.split()[0]) != 2 or value is None:
        return 0
    count = int(value.split()[0])
    width = len(text[start:text.find(b'\n', start)].split())
    if not count or width not in (2, 3):
        return 0
    stop = text.find(b'=', start)
    stop = len(text) if stop < 0 else text.rfind(b'\n', start, stop) + 1
    numbers = np.array(text[start:stop].split()[:count * width], dtype=float)
    points = numbers.reshape(-1, width)[:, :2]
    value, start = _header(text, b'NELEM=')
    count, flat = int(value.split()[0]), 0
    if not count:
        return 0
    for code, rows in _block(text, start, count, {
            key: item[0] for key, item in CELLS_2D.items()}):
        ring = points[rows[:, :len(CELLS_2D[code][1])]]
        after = np.roll(ring, -1, axis=1)
        area = np.abs((ring[..., 0] * after[..., 1]
                       - after[..., 0] * ring[..., 1]).sum(axis=1)) / 2
        side = ((after - ring) ** 2).sum(axis=2).max(axis=1)
        flat += int((area <= NO_AREA * side).sum())
    return flat


def area_problem(path) -> str:
    """That the 2D mesh at *path* has elements with no area, or ``''``."""
    try:
        with open(path, 'rb') as stream, mmap.mmap(
                stream.fileno(), 0, access=mmap.ACCESS_READ) as text:
            flat = without_area(text)
    except (OSError, ValueError, IndexError, BufferError, MemoryError):
        return ''
    return _no_area(flat) if flat else ''


def _no_area(flat: int) -> str:
    return (f'{flat:,} ' + agreeing(flat, 'cell has', 'cells have')
            + ' no area in the XY plane, which is all SU2 reads')


def _judge(text, seed: int) -> dict:
    keys, markers, count = _keys(text, seed)
    # A face used once differs from the one before it and the one after it;
    # one used more than twice has two like it straight after it.
    same = np.zeros(len(keys) + 1, dtype=bool)
    same[1:-1] = keys[1:] == keys[:-1]
    outer = keys[~(same[:-1] | same[1:])]
    third = same[1:-1] & same[2:] if len(keys) > 2 else same[:0]
    # The first place of each run of three or more, so a face counts once.
    over = int((third & ~same[:-2]).sum()) if len(third) else 0
    del same, third
    marked = (np.concatenate([own for _name, own in markers])
              if markers else np.zeros(0, dtype=np.uint64))
    owner = np.repeat(np.arange(len(markers)),
                      [len(own) for _name, own in markers])
    order = np.argsort(marked, kind='stable')
    marked, owner = marked[order], owner[order]
    again = np.flatnonzero(marked[1:] == marked[:-1])
    twice = sorted(markers[int(one)][0] for one in np.unique(
        np.concatenate((owner[again], owner[again + 1]))))
    at = np.searchsorted(keys, marked)
    known = np.zeros(len(marked), dtype=bool)
    inside = at < len(keys)
    known[inside] = keys[at[inside]] == marked[inside]
    at = np.searchsorted(marked, outer)
    named = np.zeros(len(outer), dtype=bool)
    inside = at < len(marked)
    named[inside] = marked[at[inside]] == outer[inside]
    return {'elements': count, 'outerFaces': int(len(outer)),
            'markerFaces': int(len(marked)), 'overlapping': over,
            'unnamed': int((~named).sum()), 'twice': int(len(again)),
            'twiceIn': twice, 'orphans': int((~known).sum())}


#: What a count above nought means, in the words the run ends with.
_FAULTS = (
    ('overlapping', 'face has more than two cells on it, so cells overlap',
     'faces have more than two cells on them, so cells overlap'),
    ('unnamed', 'face of the boundary is in no marker',
     'faces of the boundary are in no marker'),
    ('twice', 'face is in a marker more than once',
     'faces are in a marker more than once'),
    ('orphans', 'marker face is on no cell', 'marker faces are on no cell'),
)


def check(path, elements: int | None = None) -> dict:
    """What is wrong with the SU2 mesh at *path*.

    ``problems`` is empty for a mesh a solver can use. *elements* is how many
    the mesh has. A file with an element type this does not know, or that is
    not laid out as expected, is not judged: ``checked`` is false.
    """
    try:
        with open(path, 'rb') as stream, mmap.mmap(
                stream.fileno(), 0, access=mmap.ACCESS_READ) as text:
            found = _judge(text, 1)
            if any(found[name] for name, *_words in _FAULTS):
                # Two unlike faces can share a number, once in some hundred
                # meshes of 10^8 cells. Never twice.
                other = _judge(text, 7_777_777)
                for name, *_words in _FAULTS:
                    found[name] = min(found[name], other[name])
            found['noArea'] = without_area(text)
    except (OSError, ValueError, IndexError, BufferError,
            MemoryError) as error:
        return {'checked': False, 'problems': [], 
                'reason': str(error) or type(error).__name__}
    problems = []
    if elements is not None and found['elements'] < elements:
        missing = elements - found['elements']
        problems.append(f'{missing:,} of its {elements:,} cells '
                        + agreeing(missing, 'is in no group and is missing',
                                   'are in no group and are missing')
                        + ' from the file')
    for name, one, more in _FAULTS:
        if found[name]:
            problems.append(f'{found[name]:,} '
                            + agreeing(found[name], one, more)
                            + (' (' + ', '.join(found['twiceIn']) + ')'
                               if name == 'twice' else ''))
    if found['noArea']:
        problems.append(_no_area(found['noArea']))
    return dict(found, checked=True, problems=problems)
