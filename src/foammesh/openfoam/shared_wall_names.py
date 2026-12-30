"""Which of two walls that lie on each other a face of the mesh belongs to.

DP-8166. Two parts that touch, both meshed and not coupled, have a wall each
at the same place. snappyHexMesh names a face after the surface nearest to it:
where two surfaces coincide that is decided by rounding, so the faces of both
parts came out mixed between the two names, and a condition set on the wall of
one part acted on the other as well (MEASURED on two blocks of 100 mm: 675
faces of the one name, 347 of them on cells of the first part and 328 on cells
of the second, where each has 400). No setting of the dictionary tells the two
sides apart, for both faces lie at the same place: the cell behind the face
does. So every time snappyHexMesh has ended, a face where walls coincide gets
the name of the wall of the part its cell is in. Only names change: no point,
cell or face is made, moved or removed.

What closes round a part is read from the surfaces themselves, not from how
they were imported: a wall that was cut out as a surface of its own (a region
interface) closes the parts on both sides of it.
"""
from __future__ import annotations

import gzip
import logging
import re
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from foammesh.support.foam_word import WORD
from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

#: How far two walls may stand apart at a face and still be one place, as a
#: share of the size of the face: no cell fits between them.
NEAR = 0.25
#: And how far they may be turned against each other (a cosine).
ALONG = 0.8
#: How deep behind the face its cell is asked, at least, as a share of the
#: size of the face: the first layer is thinner than a coarse surface sags.
DEPTH = 0.3

_ENTRY = re.compile(rf'({WORD})(\s*\{{)([^{{}}]*)(\}})')
_ZONE = re.compile(rb'(faceLabels\s+(?:List<label>\s*)?\d+\s*\()([^()]*)(\))')


@dataclass
class Wall:
    """One solid of one surface file, as the mesher is given it.

    *patch* is ``None`` for a surface that makes no wall of its own (an
    interface, a face zone): it only helps to close the parts beside it."""
    patch: str | None
    label: str
    row: str | None             # the part it was imported as, if any
    triangles: object
    info: dict = field(default_factory=dict)
    body: int = -1              # the closed part it bounds, set by `parts`


def solids_of(path) -> dict:
    """``{name: (n, 3, 3) array}`` of an STL file; one solid of any name for
    a binary file."""
    from foammesh.core.geometry.interface_contact import (
        _is_ascii, _read_binary, _read_solids)
    import numpy as np

    path = Path(path)
    if not _is_ascii(path):
        found = _read_binary(path)
        return {} if found is None else {'': found}
    return {name: np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
            for name, triangles in _read_solids(path, None).items()}


# -- the closed parts ------------------------------------------------------ #

def _numbered(every, step, low):
    """The corners as numbers, the same one for all within *step*."""
    import numpy as np

    where = np.floor((every - low) / step + 0.41).astype(np.int64)
    found = np.zeros(len(where), dtype=np.int64)
    for axis in range(3):
        found = found * (int(where[:, axis].max()) + 1) + where[:, axis]
        found = np.unique(found, return_inverse=True)[1].reshape(-1)
    return found


def _sides(corners):
    """``(edge, which way)`` of the three sides of every triangle."""
    import numpy as np

    begin = corners.reshape(-1)
    end = np.roll(corners, -1, axis=1).reshape(-1)
    edge = (np.minimum(begin, end) << 32) + np.maximum(begin, end)
    return edge, np.sign(end - begin)


def _edges(corners) -> dict:
    """``{edge: how often one way less how often the other}`` of the edges
    that lie on an odd number of triangles."""
    import numpy as np

    edge, way = _sides(corners)
    edge, way = edge[way != 0], way[way != 0]
    edges, which, count = np.unique(
        edge, return_inverse=True, return_counts=True)
    net = np.bincount(which.reshape(-1), way, len(edges)).astype(int)
    odd = count % 2 == 1
    return dict(zip(edges[odd].tolist(), net[odd].tolist()))


def _less(first: dict, second: dict) -> dict:
    """The open edges of two surfaces put together."""
    left = {edge: way for edge, way in first.items() if edge not in second}
    left.update({edge: way for edge, way in second.items()
                 if edge not in first})
    return left


def _closing(edges: dict, others) -> list | None:
    """The numbers of *others* that close a surface with these open *edges*,
    or ``None``. ``others``: ``(number, open edges, seen from both sides)``."""
    taken = []
    while edges:
        for number, more, both in others:
            if number in taken or not more or not more.keys() <= edges.keys():
                continue
            against = sum(edges[edge] * way < 0 for edge, way in more.items())
            if not both and 2 * against <= len(more):
                continue        # it looks the other way: the wall opposite
            taken.append(number)
            edges = _less(edges, more)
            break
        else:
            return None
    return taken


def _joined(numbers, corners) -> list:
    """*numbers* in lots that hang together by an edge of two triangles."""
    import numpy as np

    parent = {number: number for number in numbers}

    def top(number):
        while parent[number] != number:
            number = parent[number]
        return number

    of = np.concatenate([np.full(corners[number].size, number)
                         for number in numbers])
    _edges_, which, count = np.unique(
        np.concatenate([_sides(corners[number])[0] for number in numbers]),
        return_inverse=True, return_counts=True)
    which = which.reshape(-1)
    order = np.argsort(which, kind='stable')
    order = order[count[which[order]] == 2]
    for first, second in np.unique(of[order].reshape(-1, 2), axis=0).tolist():
        parent[top(first)] = top(second)
    lots: dict = {}
    for number in numbers:
        lots.setdefault(top(number), []).append(number)
    return list(lots.values())


def parts(walls) -> list:
    """The closed parts the *walls* bound, as ``(triangles, volume)``, and
    each wall's ``body``: the number of its part, -1 where it closes none."""
    import numpy as np

    from foammesh.core.geometry.zone_cells import volume

    every = np.concatenate([wall.triangles.reshape(-1, 3) for wall in walls])
    low = every.min(axis=0)
    step = float(np.linalg.norm(every.max(axis=0) - low)) * 1e-6
    if not step > 0:
        return []
    ends = np.cumsum([3 * len(wall.triangles) for wall in walls])[:-1]
    triangles = [found.reshape(-1, 3) for found in np.split(
        _numbered(every, step, low), ends)]
    edges = [_edges(item) for item in triangles]
    lots, open_rows = [], {}
    for number, wall in enumerate(walls):
        wall.body = -1
        if not edges[number]:
            lots.append([number])
        else:
            open_rows.setdefault(wall.row, []).append(number)
    for row, numbers in open_rows.items():
        whole = _edges(np.concatenate([triangles[n] for n in numbers]))
        lots.extend([numbers] if row is not None and not whole
                    else _joined(numbers, triangles))
    closed = []
    for lot in lots:
        if any(walls[number].body >= 0 for number in lot):
            continue
        left = _edges(np.concatenate([triangles[n] for n in lot]))
        more = _closing(left, [
            (number, edges[number], walls[number].patch is None)
            for number in range(len(walls))
            if number not in lot and edges[number]]) if left else []
        if more is None:
            continue
        lot = lot + more
        skin = np.concatenate([walls[number].triangles for number in lot])
        held = volume(np.arange(3 * len(skin)).reshape(-1, 3),
                      skin.reshape(-1, 3))
        across = float(np.linalg.norm(
            skin.max(axis=(0, 1)) - skin.min(axis=(0, 1))))
        if held <= 1e-9 * across ** 3:
            continue    # a wall and the one opposite it, back to back
        for number in lot:
            if walls[number].patch is not None and walls[number].body < 0:
                walls[number].body = len(closed)
        closed.append((skin, held))
    return closed


def _surface(triangles):
    import numpy as np
    from vtkmodules.util.numpy_support import (
        numpy_to_vtk, numpy_to_vtkIdTypeArray)
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    surface, corners, cells = vtkPolyData(), vtkPoints(), vtkCellArray()
    corners.SetData(numpy_to_vtk(
        np.ascontiguousarray(triangles.reshape(-1, 3)), deep=1))
    cells.SetData(3, numpy_to_vtkIdTypeArray(
        np.arange(3 * len(triangles), dtype=np.int64), deep=1))
    surface.SetPoints(corners)
    surface.SetPolys(cells)
    return surface


class _Near:
    """The nearest place on one wall, and how the wall lies there."""

    def __init__(self, triangles):
        import numpy as np
        from vtkmodules.vtkCommonCore import mutable
        from vtkmodules.vtkCommonDataModel import vtkStaticCellLocator

        sides = np.cross(triangles[:, 1] - triangles[:, 0],
                         triangles[:, 2] - triangles[:, 0])
        size = np.linalg.norm(sides, axis=1)
        self.triangles = triangles[size > 0]
        self.normals = sides[size > 0] / size[size > 0][:, None]
        self._locator = vtkStaticCellLocator()
        self._data = _surface(self.triangles)
        self._locator.SetDataSet(self._data)
        self._locator.BuildLocator()
        self._out = [0.0] * 3, mutable(0), mutable(0), mutable(0.0)

    def at(self, point) -> tuple:
        """``(distance, place, normal)``."""
        import numpy as np

        place, cell, sub, squared = self._out
        self._locator.FindClosestPoint(point, place, cell, sub, squared)
        return (float(squared) ** 0.5, np.array(place),
                self.normals[int(cell)])

    def normals_round(self, point, reach):
        """The normals of every triangle within *reach* of *point*."""
        import numpy as np

        from foammesh.core.geometry.interface_contact import _point_triangle

        box = np.flatnonzero(
            ((self.triangles.min(axis=1) - reach <= point)
             & (self.triangles.max(axis=1) + reach >= point)).all(axis=1))
        a, b, c = np.moveaxis(self.triangles[box], 1, 0)
        return self.normals[box[_point_triangle(point, a, b, c) <= reach]]


# -- the mesh -------------------------------------------------------------- #

class _Mesh:
    """One ``polyMesh``: the case's own, or one processor's."""

    def __init__(self, folder: Path):
        from foammesh.core.mesh.poly_mesh_boundary import (
            read_poly_mesh_boundary)

        self.folder = folder
        self.boundary = read_poly_mesh_boundary(
            folder, layout_expectation='any')
        self.patches = self.boundary.patches
        self.base = self.boundary.face_base
        self.name_of = self._patch_of_each()

    def _patch_of_each(self):
        import numpy as np

        found = np.full(self.boundary.total_face_count - self.base, -1)
        for number, patch in enumerate(self.patches):
            found[patch.start_face - self.base:
                  patch.end_face - self.base] = number
        return found

    def faces(self):
        """``(middle, outward normal, size)`` of every boundary face."""
        import numpy as np

        mesh = self.boundary
        starts = mesh.face_offsets[:-1]
        counts = np.diff(mesh.face_offsets)
        if not len(starts):
            return np.zeros((0, 3)), np.zeros((0, 3)), np.zeros(0)
        corners = mesh.points[mesh.face_vertices]
        middle = np.add.reduceat(corners, starts, axis=0) / counts[:, None]
        away = corners - np.repeat(middle, counts, axis=0)
        following = np.arange(len(corners)) + 1
        following[starts + counts - 1] = starts
        normal = np.add.reduceat(
            np.cross(away, away[following]), starts, axis=0) / 2.0
        area = np.linalg.norm(normal, axis=1)
        return (middle, normal / np.where(area > 0, area, 1.0)[:, None],
                np.sqrt(area))

    def cells_behind(self, chosen):
        """The middles of the cells the boundary faces *chosen* are on."""
        import numpy as np

        from foammesh.core.mesh.poly_mesh_boundary import (
            _gather_ranges, _read_faces, _read_labels, _read_points)

        owner = _read_labels(self.folder, 'owner')
        neighbour = _read_labels(self.folder, 'neighbour')
        cells, which = np.unique(owner[self.base + chosen],
                                 return_inverse=True)
        number = np.full(
            int(max(owner.max(), neighbour.max(initial=0))) + 1, -1)
        number[cells] = np.arange(len(cells))
        points = _read_points(self.folder)
        flat, offsets = _read_faces(self.folder)
        # Of the box round it: a side cut in four would pull a mean over.
        low = np.full((len(cells), 3), np.inf)
        high = -low
        for labels in (owner, neighbour):
            faces = np.flatnonzero(number[labels] >= 0)
            if not len(faces):
                continue
            sizes = offsets[faces + 1] - offsets[faces]
            corners = points[flat[_gather_ranges(offsets[faces], sizes)]]
            starts = np.concatenate(([0], np.cumsum(sizes)[:-1]))
            np.minimum.at(low, number[labels[faces]],
                          np.minimum.reduceat(corners, starts, axis=0))
            np.maximum.at(high, number[labels[faces]],
                          np.maximum.reduceat(corners, starts, axis=0))
        return ((low + high) / 2.0)[which.reshape(-1)]


def _member(folder: Path, name: str) -> Path | None:
    return next((folder / file for file in (name, f'{name}.gz')
                 if (folder / file).is_file()), None)


def _raw(path: Path) -> bytes:
    data = path.read_bytes()
    return gzip.decompress(data) if path.suffix == '.gz' else data


def _is_text(folder: Path) -> bool:
    from foammesh.core.mesh.poly_mesh_boundary import _encoding

    return all(_encoding(folder, name)[1] == 'ascii' for name in (
        'faces', 'owner', 'surfaceIndex', 'faceProcAddressing', 'faceZones'))


class _Files:
    """The new files of the meshes, put in place together when all are
    written."""

    def __init__(self):
        self.ready = []

    def write(self, path: Path, pieces) -> None:
        temporary = path.with_name(path.name + '.foammesh-names')
        self.ready.append((temporary, path))
        with (gzip.open(temporary, 'wb') if path.suffix == '.gz'
              else open(temporary, 'wb')) as stream:
            for piece in pieces:
                stream.write(piece)

    def __enter__(self):
        return self

    def __exit__(self, kind, _error, _trace):
        for temporary, path in self.ready:
            if kind is None:
                replace_retrying(temporary, path)
            else:
                temporary.unlink(missing_ok=True)


_END = (b'\n)\n\n\n// ********************************************************'
        b'***************** //\n')


def _renamed(mesh: _Mesh, names, wanted, added, removed, files) -> None:
    """Write *mesh* with the boundary face ``n`` in the patch ``wanted[n]``
    of *names* (its patches and those *added*, in the order they are in)."""
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import (
        _close_raw, _encoding, _raw_member, _read_labels, _skip_faces)

    order = np.argsort(wanted, kind='stable')
    base, folder = mesh.base, mesh.folder
    count = mesh.boundary.total_face_count

    # faces: what stands before the boundary is copied as it is.
    buffer, stream, at, declared = _raw_member(folder, 'faces')
    try:
        start = _skip_faces(buffer, at + 1, base, declared=declared)
        ids = mesh.boundary.point_ids[mesh.boundary.face_vertices].tolist()
        ends = mesh.boundary.face_offsets.tolist()
        lines = [f'{ends[n + 1] - ends[n]}'
                 f'({" ".join(map(str, ids[ends[n]:ends[n + 1]]))})'
                 for n in order.tolist()]
        # In pieces: the front of a large mesh is gigabytes.
        files.write(_member(folder, 'faces'), chain(
            (bytes(buffer[begin:min(start, begin + (1 << 26))])
             for begin in range(0, start, 1 << 26)),
            (b'\n', '\n'.join(lines).encode('ascii'), _END)))
    finally:
        _close_raw(buffer, stream)

    for name in ('owner', 'surfaceIndex', 'faceProcAddressing'):
        if _encoding(folder, name)[0] is None:
            continue
        labels = np.array(_read_labels(folder, name))
        if len(labels) != count or (labels == labels[0]).all():
            continue
        labels[base:] = labels[base:][order]
        buffer, stream, at, _declared = _raw_member(folder, name)
        try:
            head = bytes(buffer[:at + 1])
        finally:
            _close_raw(buffer, stream)
        files.write(_member(folder, name), (
            head, b'\n',
            '\n'.join(map(str, labels.tolist())).encode('ascii'), _END))

    path = _member(folder, 'faceZones')
    if path is not None:
        now = np.arange(count)
        now[base + order] = np.arange(base, count)

        def moved(found):
            labels = np.array(found.group(2).split(), dtype=np.int64)
            return (found.group(1) + b'\n' + '\n'.join(map(
                str, now[labels].tolist())).encode('ascii') + b'\n'
                + found.group(3))
        text = _raw(path)
        written = _ZONE.sub(moved, text)
        if written != text:
            files.write(path, (written,))

    counts = np.bincount(wanted, minlength=len(names))
    starts = base + np.concatenate(([0], np.cumsum(counts)[:-1]))
    kept = {name: (int(counts[n]), int(starts[n]))
            for n, name in enumerate(names) if name not in removed}
    path = _member(folder, 'boundary')
    text = _raw(path).decode('latin-1')
    entries = {found.group(1): found.group(3)
               for found in _ENTRY.finditer(text)
               if found.group(1) != 'FoamFile'}
    head = text[:text.index('}', text.index('FoamFile')) + 1]
    body = []
    for name, (faces, first) in kept.items():
        inner = added.get(name) or entries[name]
        for key, value in (('nFaces', faces), ('startFace', first)):
            inner = re.sub(rf'(\b{key}\s+)\d+(\s*;)',
                           rf'\g<1>{value}\g<2>', inner)
        body.append(f'    {name}\n    {{{inner}}}\n')
    files.write(path, (
        f'{head}\n\n{len(kept)}\n(\n{"".join(body)}'.encode('latin-1'),
        _END.lstrip(b'\n')))


def _new_entry(info) -> str:
    groups = info.get('inGroups') or ()
    groups = [groups] if isinstance(groups, str) else list(groups)
    kind = str(info.get('type') or 'wall')
    if kind != 'patch' and kind not in groups:
        groups.append(kind)
    said = (f'        inGroups        List<word> {len(groups)}'
            f'({" ".join(map(str, groups))});\n') if groups else ''
    return (f'\n        type            {kind};\n{said}'
            '        nFaces          0;\n        startFace       0;\n    ')


# -- the two together ------------------------------------------------------ #

def _touch(first, second, slack) -> bool:
    return bool((first[0] <= second[1] + slack).all()
                and (second[0] <= first[1] + slack).all())


class SharedWalls:
    """The walls of one case, asked every time snappyHexMesh has ended."""

    def __init__(self, walls):
        self.walls = [wall for wall in walls if len(wall.triangles)]
        self.moved = 0
        self.untold: dict = {}
        self._parts = None
        self._near: dict = {}
        self._boxes = [(wall.triangles.min(axis=(0, 1)),
                        wall.triangles.max(axis=(0, 1)))
                       for wall in self.walls]

    def _beside(self, number) -> list:
        """The walls of another name that could lie on this one."""
        wall, box = self.walls[number], self._boxes[number]
        slack = 1e-3 * float((box[1] - box[0]).max())
        return [other for other, item in enumerate(self.walls)
                if item.patch not in (None, wall.patch)
                and (item.row is None or item.row != wall.row)
                and (item.body < 0 or item.body != wall.body)
                and _touch(box, self._boxes[other], slack)]

    def _to(self, number) -> _Near:
        if number not in self._near:
            self._near[number] = _Near(self.walls[number].triangles)
        return self._near[number]

    def rename(self, folders) -> int:
        """Give each face of the meshes in *folders* the name of its own
        part's wall; how many had another one."""
        import numpy as np

        self.untold = {}
        if len({wall.patch for wall in self.walls} - {None}) < 2:
            return 0
        if not any(self._beside(number) for number, wall
                   in enumerate(self.walls) if wall.patch is not None):
            return 0
        if self._parts is None:
            self._parts = parts(self.walls)
        beside = {number: self._beside(number)
                  for number, wall in enumerate(self.walls)
                  if wall.patch is not None}
        if not any(beside.values()):
            return 0
        folders = [Path(folder) for folder in folders]
        meshes = [_Mesh(folder) for folder in folders
                  if (folder / 'faces').is_file()
                  or (folder / 'faces.gz').is_file()]
        wishes = [self._wishes(mesh, beside) for mesh in meshes]
        moved = sum(len(wish) for wish in wishes)
        if not moved:
            return 0
        if not all(_is_text(mesh.folder) for mesh in meshes):
            for wish, mesh in zip(wishes, meshes):
                for face, name in wish.items():
                    self.untold[frozenset((name, mesh.patches[
                        mesh.name_of[face]].name))] = (
                        'the mesh is written in binary')
            return 0
        infos = {wall.patch: wall.info for wall in self.walls}
        plans, total = [], {}
        for mesh, wish in zip(meshes, wishes):
            plans.append([patch.name for patch in mesh.patches])
        # Every part of a split mesh has the same walls in the same order.
        new = sorted({name for wish in wishes for name in wish.values()}
                     - {name for names in plans for name in names})
        for number, (mesh, wish) in enumerate(zip(meshes, wishes)):
            names = plans[number]
            at = next((n for n, patch in enumerate(mesh.patches)
                       if patch.patch_type.startswith('processor')),
                      len(names))
            names[at:at] = new
            place = {name: n for n, name in enumerate(names)}
            wanted = np.array([place[patch.name] for patch in mesh.patches],
                              dtype=np.int64)[mesh.name_of]
            for face, name in wish.items():
                wanted[face] = place[name]
            plans[number] = names, wanted
            for n, faces in enumerate(np.bincount(
                    wanted, minlength=len(names))):
                total[names[n]] = total.get(names[n], 0) + int(faces)
        # As snappyHexMesh does, a wall no face is left of is taken out.
        emptied = {name for mesh, wish in zip(meshes, wishes)
                   for name in {mesh.patches[mesh.name_of[face]].name
                                for face in wish} if not total[name]}
        added = {name: _new_entry(infos.get(name) or {}) for name in new}
        with _Files() as files:
            for mesh, (names, wanted) in zip(meshes, plans):
                _renamed(mesh, names, wanted, added, emptied, files)
        self.moved += moved
        logger.info('%d faces of walls that touch were given the name of '
                    'the part they are on', moved)
        return moved

    def _wishes(self, mesh: _Mesh, beside) -> dict:
        """``{boundary face: name}`` of the faces with a wrong name."""
        import numpy as np

        from foammesh.core.geometry.interface_contact import within

        middle, normal, size = mesh.faces()
        by_name: dict = {}
        for number, wall in enumerate(self.walls):
            by_name.setdefault(wall.patch, []).append(number)
        reached = {}
        for at, patch in enumerate(mesh.patches):
            others = {other for number in by_name.get(patch.name, ())
                      for other in beside[number]}
            faces = np.flatnonzero(mesh.name_of == at) if others else ()
            if not len(faces):
                continue
            # A castellated face stands up to a cell off the surface.
            reach = 1.5 * float(size[faces].max())
            for other in others:
                low, high = self._boxes[other]
                close = faces[((middle[faces] >= low - reach)
                               & (middle[faces] <= high + reach)).all(axis=1)]
                for face in close[within(
                        middle[close], self.walls[other].triangles, reach)]:
                    reached.setdefault(int(face), []).append(other)
        shared = {}
        for face, others in reached.items():
            found = self._coincident(
                middle[face], size[face],
                by_name[mesh.patches[mesh.name_of[face]].name], others)
            if found:
                shared[face] = found
        if not shared:
            return {}
        faces = np.fromiter(shared, dtype=np.int64)
        behind = mesh.cells_behind(faces)
        depth = np.einsum('ij,ij->i', middle[faces] - behind, normal[faces])
        shallow = depth < DEPTH * size[faces]
        behind[shallow] = (middle[faces] - DEPTH * size[faces][:, None]
                           * normal[faces])[shallow]
        holds = self._holds({self.walls[number].body for own, others
                             in shared.values()
                             for number in (*own, *others)}, behind)
        wishes = {}
        for row, (face, (own, others)) in enumerate(shared.items()):
            now = mesh.patches[mesh.name_of[face]].name
            name = self._own_name(own, others, holds, row)
            if name is None:
                self._not_told(own, others)
            elif name != now:
                wishes[face] = name
        return wishes

    def _coincident(self, point, size, own, others) -> tuple | None:
        """The walls of the face's own name, and the *others*, that lie on
        each other where the face is."""
        import numpy as np

        found = [(self._to(number).at(point), number) for number in own]
        (least, place, facing), nearest = min(
            found, key=lambda item: item[0][0])
        slack = NEAR * size
        same = []
        for other in others:
            away, _where, turned = self._to(other).at(place)
            if away > slack:
                continue
            if abs(float(facing @ turned)) < ALONG:
                # The place may be on an edge, where a triangle round the
                # corner is as near.
                one = self._to(nearest).normals_round(place, 1e-3 * size)
                two = self._to(other).normals_round(place, slack)
                if not (np.abs(one @ two.T) >= ALONG).any():
                    continue
            same.append(other)
        if not same:
            return None
        return [nearest, *(number for (away, _place, _facing), number in found
                           if number != nearest and away <= least + slack)
                ], same

    def _holds(self, bodies, points) -> dict:
        """``{part: which of points lie in it}``."""
        import numpy as np

        from foammesh.core.geometry.zone_cells import inside

        found = {}
        for body in bodies - {-1}:
            skin = self._parts[body][0]
            low = skin.min(axis=(0, 1))
            # Made one across: VTK finds no crossing with the faces of a
            # part of a millimetre in metres.
            scale = 1.0 / float((skin.max(axis=(0, 1)) - low).max())
            place = (points - low) * scale
            held = np.zeros(len(points), dtype=bool)
            near = ((place > -1e-6) & (place < 1 + 1e-6)).all(axis=1)
            held[near] = inside(_surface((skin - low) * scale), place[near])
            found[body] = held
        return found

    def _own_name(self, own, others, holds, row) -> str | None:
        """The name of the wall of the part the cell is in; ``None`` when
        that cannot be told. *own* first: it is the name the face has."""
        walls = [self.walls[number] for number in (*own, *others)]
        if any(wall.body < 0 and wall.row is None for wall in walls):
            # A sheet laid on a wall (an inlet on the end of a duct) is as
            # much the wall there as the part is.
            return None
        held = [wall for wall in walls
                if wall.body >= 0 and holds[wall.body][row]]
        if held:
            # Of parts inside each other the inner one.
            least = min(self._parts[wall.body][1] for wall in held)
            held = [wall for wall in held if self._parts[wall.body][1]
                    <= least * (1 + 1e-6)]
        else:
            held = [wall for wall in walls if wall.body < 0]
            if not held:
                return walls[0].patch   # in none of them: both are true
        names = {wall.patch for wall in held}
        if len(names) == 1:
            return names.pop()
        return None

    def _not_told(self, own, others) -> None:
        for other in others:
            pair = [self.walls[own[0]], self.walls[other]]
            loose = [wall.label for wall in pair if wall.body < 0]
            self.untold[frozenset(wall.patch for wall in pair)] = (
                f'{" and ".join(loose)} '
                f'{"do" if len(loose) > 1 else "does"} not close round a part'
                if loose else 'the parts they bound fill the same space')

    def warnings(self) -> list[str]:
        """What to say of the walls whose names could not be told apart."""
        label = {wall.patch: wall.label for wall in self.walls}
        return sorted(
            '{} and {} lie on each other, and which of the two a face of the '
            'mesh there belongs to could not be told, because {}. The faces '
            'there may have either name, so what is set on one of the two can '
            'act in the place of the other. If one of them is meant, delete '
            'the other on the Geometry step; if each bounds a part of its '
            'own, close the part on the Repair tab.'.format(
                *sorted(str(label.get(name) or name) for name in pair), why)
            for pair, why in self.untold.items() if len(pair) == 2)
