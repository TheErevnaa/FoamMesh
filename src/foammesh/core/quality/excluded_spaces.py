"""DP-7983: is the space of an exclude point in the mesh after all?

An excluded space is left out only when it is closed off from every region
point. Joined to one -- an opening wider than the cells, an open surface, a
refinement that lets the cells through -- it is meshed, and nothing said so:
the region count of the result is the expected one. snappyHexMesh is not given
the exclude points of a case with a region point, and would not help if it
was: measured on OpenFOAM 13, it lets the region point win, and two rooms
joined by a hole came out in one piece and the run ended well
(``CaseBuilder._seeds_leave_them_out``).

So the mesh itself is asked, before it is taken as good: a cell that holds an
exclude point is a mesh with a space in it that was to be left out. The
region point it is joined to is named from the mesh's own connectivity,
through the faces of zones (cells go through those) and, in a split case,
through the faces between two processors.

A castellated mesh does not follow the surfaces yet. A cell cut by a wall is
kept for the side its centre is on and may still hold a point on the other
side, so a point held by nothing but such cells is left to the check after
Snap. Snap may leave a cell across a wall too: measured on a ball whose inside
was removed, one point in ten within a sixth of a cell of its wall was in a
cell of the outside. So a point with a surface between it and the middle of
its cell is said to be untested, not judged.

A piece joined to no region point is not made by a case FoamMesh writes. A
dictionary with ``outsidePoints`` of its own leaves such pieces along the walls
of the space it removed. The region count of the result speaks of those
(``retained_regions``); where one is thicker than a cell, a point in it is in
the mesh and fails the run, with other words: there is no opening to close.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

#: The steps whose mesh is tested. Layers moves no cell into another space.
STEPS = ('castellation', 'snap', 'snappyHexMesh')

_PROCESSOR_PATCH = re.compile(r'\AprocBoundary(\d+)to(\d+)(.*)\Z')
#: How far outside a face plane still counts as inside, of the face's size.
_ON_FACE = 1e-6


class _Part:
    """One ``polyMesh``: the case's own, or one processor's."""

    def __init__(self, folder: Path, first_cell: int):
        import numpy as np

        from foammesh.core.mesh.poly_mesh_boundary import (
            _read_boundary, _read_faces, _read_labels, _read_points,
        )

        self.folder = folder
        self.first_cell = first_cell
        self.owner = _read_labels(folder, 'owner')
        self.neighbour = _read_labels(folder, 'neighbour')
        self.cells = int(max(
            self.owner.max(initial=-1), self.neighbour.max(initial=-1))) + 1
        self.points = np.asarray(_read_points(folder), dtype=float)
        self.flat, self.offsets = _read_faces(folder)
        self.patches = _read_boundary(folder, any_format=True)
        self.low = np.full((self.cells, 3), np.inf)
        self.high = np.full((self.cells, 3), -np.inf)
        internal = self.neighbour.size
        for axis in range(3 if self.owner.size else 0):
            values = self.points[self.flat, axis]
            low = np.minimum.reduceat(values, self.offsets[:-1])
            high = np.maximum.reduceat(values, self.offsets[:-1])
            np.minimum.at(self.low[:, axis], self.owner, low)
            np.minimum.at(self.low[:, axis], self.neighbour, low[:internal])
            np.maximum.at(self.high[:, axis], self.owner, high)
            np.maximum.at(self.high[:, axis], self.neighbour, high[:internal])

    def holding(self, point) -> list[int]:
        """The cells *point* lies in (more than one on a shared face)."""
        import numpy as np

        slack = _ON_FACE * (self.high - self.low)
        near = np.flatnonzero(((self.low - slack <= point)
                               & (point <= self.high + slack)).all(axis=1))
        return [int(cell) for cell in near if self._inside(point, cell)]

    def _inside(self, point, cell) -> bool:
        import numpy as np

        for labels, sign in ((self.owner, 1.0), (self.neighbour, -1.0)):
            for face in np.flatnonzero(labels == cell):
                ring = self.points[
                    self.flat[self.offsets[face]:self.offsets[face + 1]]]
                centre = ring.mean(axis=0)
                normal = np.cross(ring - centre, np.roll(ring, -1, axis=0)
                                  - centre).sum(axis=0) / 2.0
                area = float(np.linalg.norm(normal))
                if area and sign * float(np.dot(
                        point - centre, normal)) > _ON_FACE * area ** 1.5:
                    return False
        return True

    def middle(self, cell: int):
        """The middle of the corners of *cell*."""
        import numpy as np

        corners = np.concatenate([
            self.flat[self.offsets[face]:self.offsets[face + 1]]
            for labels in (self.owner, self.neighbour)
            for face in np.flatnonzero(labels == cell)])
        return self.points[np.unique(corners)].mean(axis=0)

    def nearest(self, point) -> tuple[float, int]:
        import numpy as np

        if not self.cells:
            return float('inf'), -1
        away = np.linalg.norm(
            (self.low + self.high) / 2.0 - point, axis=1)
        cell = int(away.argmin())
        return float(away[cell]), cell

    def at_a_wall(self, cell: int) -> bool:
        """Whether *cell* has a boundary face that is not between two parts."""
        return any(
            (self.owner[patch.start_face:patch.end_face] == cell).any()
            for patch in self.patches
            if not _PROCESSOR_PATCH.match(patch.name))


def _pieces(parts, *, through_zones: bool):
    """The connected piece of every cell, over all parts."""
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    from foammesh.core.mesh.poly_mesh_boundary import _read_zones

    first, second, between = [], [], {}
    for part in parts:
        open_face = np.ones(part.owner.size, dtype=bool)
        if not through_zones:
            for zone in _read_zones(part.folder, 'faceZones'):
                open_face[zone.labels] = False
        internal = part.neighbour.size
        inner = open_face[:internal]
        first.append(part.owner[:internal][inner] + part.first_cell)
        second.append(part.neighbour[inner] + part.first_cell)
        for patch in part.patches:
            named = _PROCESSOR_PATCH.match(patch.name)
            if named is None:
                continue
            mine, other = int(named[1]), int(named[2])
            faces = slice(patch.start_face, patch.end_face)
            # Both sides write their shared faces in the same order.
            between.setdefault(
                (min(mine, other), max(mine, other), named[3]), []).append(
                (part.owner[faces] + part.first_cell, open_face[faces]))
    for sides in between.values():
        if len(sides) == 2 and sides[0][0].size == sides[1][0].size:
            joined = sides[0][1] & sides[1][1]
            first.append(sides[0][0][joined])
            second.append(sides[1][0][joined])
    first, second = np.concatenate(first), np.concatenate(second)
    cells = sum(part.cells for part in parts)
    return connected_components(coo_matrix(
        (np.ones(first.size, dtype=np.int8), (first, second)),
        shape=(cells, cells)), directed=False)[1]


def crossed(first, second, triangles) -> bool:
    """Whether a surface lies between two points. *triangles*: (N, 3, 3)."""
    import numpy as np

    if not len(triangles):
        return False
    first, second = np.asarray(first, float), np.asarray(second, float)
    low, high = np.minimum(first, second), np.maximum(first, second)
    near = ((triangles.min(axis=1) <= high)
            & (triangles.max(axis=1) >= low)).all(axis=1)
    corner, one, other = np.moveaxis(triangles[near], 1, 0)
    one, other, line = one - corner, other - corner, second - first
    across = np.cross(line, other)
    level = np.einsum('ij,ij->i', one, across)
    faces = np.abs(level) > 1e-300
    level = np.where(faces, level, 1.0)
    away = first - corner
    u = np.einsum('ij,ij->i', away, across) / level
    turned = np.cross(away, one)
    v = turned @ line / level
    at = np.einsum('ij,ij->i', other, turned) / level
    edge = 1e-9
    return bool((faces & (u >= -edge) & (v >= -edge) & (u + v <= 1.0 + edge)
                 & (at >= 0.0) & (at <= 1.0)).any())


def meshed(folders, excludes, seeds, *, follows_surfaces: bool,
           triangles=None) -> list[dict]:
    """The exclude points whose space is in the mesh.

    *folders* are the ``polyMesh`` folders of one mesh; *excludes* and
    *seeds* are ``[(name, xyz), ...]``.
    ``[{'name', 'joined', 'by_zone', 'unsure'}]``: ``joined`` names the
    region points in the same connected piece, ``by_zone`` says that only the
    faces of a zone lie between, and ``unsure`` that one of the *triangles*
    of the geometry lies between the point and the middle of its cell.
    *triangles* is called when it is needed, for a cell at a wall.
    """
    import numpy as np

    parts, cells = [], 0
    for folder in folders:
        parts.append(_Part(Path(folder), cells))
        cells += parts[-1].cells
    found = []
    for name, point in excludes:
        point = np.asarray([float(value) for value in point])
        held = [(part, cell) for part in parts for cell in part.holding(point)
                if follows_surfaces or not part.at_a_wall(cell)]
        if held:
            # A cell with no wall says most.
            part, cell, wall = min((
                (part, cell, part.at_a_wall(cell)) for part, cell in held),
                key=lambda one: one[2])
            found.append((str(name), part.first_cell + cell,
                          (point, part.middle(cell)) if wall else None))
    if not found:
        return []
    at = {}
    for label, point in seeds:
        point = np.asarray([float(value) for value in point])
        held = [part.first_cell + cell for part in parts
                for cell in part.holding(point)[:1]]
        if held:
            at[str(label)] = held[0]
        else:
            _away, at[str(label)] = min(
                (away, part.first_cell + cell) for part in parts
                for away, cell in (part.nearest(point),))
    open_pieces = _pieces(parts, through_zones=True)
    closed_pieces = _pieces(parts, through_zones=False)
    rows, surfaces = [], None
    for name, cell, wall in found:
        joined = [label for label, seed in at.items()
                  if open_pieces[seed] == open_pieces[cell]]
        if wall and not joined:
            continue            # a cut-off cell of a space that was removed
        unsure = False
        if wall and triangles is not None:
            surfaces = triangles() if surfaces is None else surfaces
            unsure = crossed(*wall, surfaces)
        direct = [label for label in joined
                  if closed_pieces[at[label]] == closed_pieces[cell]]
        rows.append({'name': name, 'joined': direct or joined,
                     'by_zone': bool(joined) and not direct,
                     'unsure': unsure})
    return rows


def _listed(names) -> str:
    names = list(names)
    return names[0] if len(names) == 1 else (
        ', '.join(names[:-1]) + ' and ' + names[-1])


def message(rows) -> str:
    """What the failed run says: which point, joined to what, what to do."""
    lines = []
    for row in rows:
        text = (f'The space of exclude point {row["name"]} is in the mesh, '
                'and it was to be left out.')
        if row['joined']:
            points = 'point' if len(row['joined']) == 1 else 'points'
            text += (f' It is joined to region {points} '
                     f'{_listed(row["joined"])}')
            text += (': only the faces of a zone lie between them, and those '
                     'do not close a space.' if row['by_zone'] else
                     ', through an opening wider than the cells there.')
        else:
            text += (' No region point is joined to it: it is a piece '
                     'cut off from the rest of the mesh.')
        lines.append(text)
    if any(row['joined'] for row in rows):
        lines.append('Close the opening, or put a wall between the two '
                     'spaces, and run again.')
    if not all(row['joined'] for row in rows):
        lines.append('Move the exclude point away from the walls, into the '
                     'middle of its space, and run again.')
    lines.append(
        'If the space belongs in the mesh, delete the exclude point.')
    return ' '.join(lines)


class ExcludedSpaceCheck:
    """Asked once by the run, on a worker, before its mesh is taken as good.

    The call answers why the mesh is refused, or ``''``. ``unchecked`` then
    holds what to say when the mesh could not be tested.
    """

    def __init__(self, case_path, excludes, seeds, *, step: str,
                 decomposed: bool = False, triangles=None):
        self.case_path = Path(case_path)
        self.excludes = [(str(name), tuple(point)) for name, point in excludes]
        self.seeds = [(str(label), tuple(point)) for label, point in seeds]
        self.step = step
        self.decomposed = decomposed
        self.triangles = triangles
        self.unchecked = ''

    def _folders(self) -> list[Path]:
        if not self.decomposed:
            return [self.case_path / 'constant' / 'polyMesh']
        return [folder / 'constant' / 'polyMesh' for folder in sorted(
            self.case_path.glob('processor[0-9]*')) if folder.is_dir()]

    def __call__(self) -> str:
        from foammesh.core.quality.thin_regions import memory_needed
        from foammesh.support.resource_budget import memory_refusal

        try:
            folders = self._folders()
            refusal = memory_refusal(
                'testing the mesh for the excluded spaces',
                sum(memory_needed(folder) for folder in folders))
            if refusal is None:
                rows = meshed(folders, self.excludes, self.seeds,
                              follows_surfaces=self.step != 'castellation',
                              triangles=self.triangles)
                sure = [row for row in rows if not row['unsure']]
                if sure:
                    return message(sure)
                if not rows:
                    return ''
                refusal = ('too near a wall to tell which side of it is in '
                           'the mesh')
                self.excludes = [one for one in self.excludes
                                 if one[0] in {row['name'] for row in rows}]
        except Exception as error:  # noqa: BLE001 - said, never raised
            logger.warning('the mesh was not tested for excluded spaces',
                           exc_info=True)
            refusal = error
        names = [name for name, _point in self.excludes]
        points = 'point' if len(names) == 1 else 'points'
        self.unchecked = (
            f'The mesh was not tested for the space of exclude {points} '
            f'{_listed(names)}: {str(refusal).rstrip(".")}. Look at the mesh '
            'there before you use it.')
        return ''
