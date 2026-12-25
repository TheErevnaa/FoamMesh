"""The surfaces as the size field tool is given them.

DP-7840. The tool works out the curvature of one input at a time, from the
normals at its vertices, so that a sharp edge between two inputs is not read
as a bend. A CAD model comes as one surface per face. An STL part is one
surface with its sharp edges inside it: the rim of a cylinder had a curvature
that grew with the number of facets, and the cylinder got a thousand times
the cells of the same one from STEP. A surface is therefore given to the tool
cut along its sharp edges, those of the project's feature angle.

A point that only long thin triangles make sharp is left out (``fans``).

The pieces of all the cut surfaces that do not touch share a file, so the
command line stays short. ``ToolSurfaces.finish`` puts the figures the tool
gives per input back under the names of the surfaces.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import json
import math
import mmap
from pathlib import Path
import shutil
import tempfile
import threading

import numpy as np

from foammesh.support.utils import own_file

from . import fans
from .features import unique_rows
from .staging import (
    StagedSurface, StagingError, staged_solids, write_stl)

#: Facets turning by this much or more are the sides of a bar, not a round.
ROUND_LIMIT = 59.0
#: Facets as flat as this to each other are one facet.
FLAT = 1.0


def _edges(points, faces, surface):
    """The edges two triangles of one surface share: ``(triangles (n, 2),
    vertices (n, 2), turn from flat in degrees, normals, areas)``.

    A triangle without an area has a zero there and no edges.
    """
    cross = np.cross(points[faces[:, 1]] - points[faces[:, 0]],
                     points[faces[:, 2]] - points[faces[:, 0]])
    length = np.linalg.norm(cross, axis=1)
    sides = np.linalg.norm(points[faces] - points[np.roll(faces, 1, axis=1)],
                           axis=2).max(axis=1)
    held = np.flatnonzero(length > 1e-12 * sides ** 2)
    normals = np.zeros((len(faces), 3))
    normals[held] = cross[held] / length[held, None]
    areas = np.zeros(len(faces))
    areas[held] = length[held] / 2
    faces = faces[held]
    pairs = np.sort(np.concatenate(
        [faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
    owner = np.tile(held, 3)
    order = np.lexsort((pairs[:, 1], pairs[:, 0], surface[owner]))
    pairs, owner = pairs[order], owner[order]
    new = np.ones(len(pairs), dtype=bool)
    new[1:] = np.any(pairs[1:] != pairs[:-1], axis=1) | (
        surface[owner[1:]] != surface[owner[:-1]])
    first = np.flatnonzero(new)
    first = first[np.diff(np.append(first, len(pairs))) == 2]
    beside = np.column_stack([owner[first], owner[first + 1]])
    turn = np.degrees(np.arccos(np.clip(np.einsum(
        'ij,ij->i', normals[beside[:, 0]], normals[beside[:, 1]]), -1, 1)))
    return beside, pairs[first], turn, normals, areas


def _components(count, links):
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    return connected_components(coo_matrix(
        (np.ones(len(links), dtype=np.int8), (links[:, 0], links[:, 1])),
        shape=(count, count)), directed=False)[1]


def _round(count, beside, turn, normals, areas, angle):
    """Which edges only separate two facets of a coarse round.

    A round drawn with few facets turns by the feature angle at each of them.
    Its facets are as large as the next one and turn by the same angle about
    the same axis on both sides. A chamfer between two large faces turns so
    too, but is much smaller than they are.
    """
    found = np.zeros(len(turn), dtype=bool)
    at = np.flatnonzero((turn >= .9 * angle) & (turn < ROUND_LIMIT))
    if not len(at):
        return found
    facet = _components(count, beside[turn < FLAT])
    size = np.bincount(facet, areas)[facet[beside[at]]]
    at = at[size.max(axis=1) <= 2 * size.min(axis=1)]
    normal = np.column_stack([np.bincount(facet, normals[:, k] * areas)
                              for k in range(3)])
    normal /= np.maximum(np.linalg.norm(normal, axis=1), 1e-300)[:, None]
    # Every facet with each of its edges, an edge from either side.
    mine = facet[beside[at]].ravel()
    other = facet[beside[at][:, ::-1]].ravel()
    turns = np.repeat(turn[at], 2)
    axis = np.cross(normal[mine], normal[other])
    even = np.linalg.norm(axis, axis=1) > 1e-9
    # The axes of one facet lie in its plane, so each is one angle there. An
    # edge needs one of the same facet with that angle opposite and a turn
    # within a tenth: a search among the points (facet, angle, turn).
    across = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal), axis=1)])
    across /= np.maximum(np.linalg.norm(across, axis=1), 1e-300)[:, None]
    way = np.arctan2(
        np.einsum('ij,ij->i', axis, np.cross(normal, across)[mine]),
        np.einsum('ij,ij->i', axis, across[mine]))
    low, high = math.log(.9), math.log(1.1)
    span = math.acos(.98) / ((high - low) / 2)
    there = np.column_stack([10.0 * mine, way, span * np.log(turns)])[even]
    if not len(there):
        return found
    from scipy.spatial import cKDTree
    tree = cKDTree(np.concatenate(
        [there + [0, turn, 0] for turn in (-2 * math.pi, 0, 2 * math.pi)]))
    even[even] = np.isfinite(tree.query(
        there + [0, math.pi, -span * (low + high) / 2], p=np.inf,
        distance_upper_bound=math.acos(.98))[0])
    found[at[even.reshape(-1, 2).any(axis=1)]] = True
    return found


def _apart(beside, ends, turn, sharp, parts, faces):
    """*parts* with the two sides of every sharp edge in different ones.

    A sharp edge can run out in a smooth surface, as where two pipes meet, and
    both its sides are then one part. The triangles that touch such an edge
    are taken out of it and joined again over the flattest edges first, never
    the two sides of a sharp edge.
    """
    inner = sharp & (parts[beside[:, 0]] == parts[beside[:, 1]])
    if not inner.any():
        return parts, np.zeros(0, dtype=np.int64)
    edge = np.zeros(int(faces.max()) + 1, dtype=bool)
    edge[ends[inner]] = True
    split = np.zeros(int(parts.max()) + 1, dtype=bool)
    split[parts[beside[inner, 0]]] = True
    strip = split[parts] & edge[faces].any(axis=1)

    root = {int(t): int(t) for t in np.flatnonzero(strip)}

    def find(item):
        while root[item] != item:
            root[item] = root[root[item]]
            item = root[item]
        return item

    never = {item: set() for item in root}
    for a, b in beside[inner].tolist():
        never[a].add(b)
        never[b].add(a)
    joins = np.flatnonzero(~sharp & strip[beside].all(axis=1))
    for a, b in beside[joins[np.argsort(turn[joins], kind='stable')]].tolist():
        a, b = find(a), find(b)
        if a == b or b in never[a]:
            continue
        if len(never[a]) < len(never[b]):
            a, b = b, a
        root[b] = a
        for item in never.pop(b):
            never[item].discard(b)
            never[item].add(a)
            never[a].add(item)
    result = parts.copy()
    for item in root:
        result[item] = len(parts) + find(item)
    result = np.unique(result, return_inverse=True)[1].reshape(-1)
    return result, np.unique(result[strip])


def _points(corners):
    """``(points, point of every corner)``."""
    first, number = unique_rows(corners)
    return corners[first], number


def pieces(triangles: list, angle: float):
    """``(part of every triangle, layer of every part, whether each part is
    flat)`` of the surfaces *triangles*, one array each.

    No part holds both sides of an edge turning by *angle* degrees or more,
    and two parts that touch are never in one layer: the flatter one is in the
    lower.
    """
    return _pieces(triangles, angle)[2:]


def _pieces(triangles: list, angle: float):
    """``pieces`` after the points and the corners of all the triangles."""
    from foammesh.core.geometry.surface_work import check
    surface = np.repeat(np.arange(len(triangles)), [len(t) for t in triangles])
    corners = np.concatenate([np.asarray(t, dtype=float).reshape(-1, 3, 3)
                              for t in triangles]).reshape(-1, 3) + 0.0
    if not len(corners):
        none = np.zeros(0, dtype=np.int64)
        return corners, none.reshape(0, 3), none, none, none.astype(bool)
    check()
    points, faces = _points(corners)
    check()
    faces = faces.reshape(-1, 3)
    beside, ends, turn, normals, areas = _edges(points, faces, surface)
    check()
    sharp = turn >= angle
    sharp &= ~_round(len(faces), beside, turn, normals, areas, angle)
    # DP-7842. The thin triangles at the top of an ellipsoid stand anywhere.
    sharp &= ~fans.false_edges(points, faces, surface, beside, ends, turn,
                               sharp, normals, areas, angle)
    check()
    parts = _components(len(faces), beside[~sharp])
    parts, strips = _apart(beside, ends, turn, sharp, parts, faces)
    check()
    empty = areas == 0
    if empty.all():
        parts[:] = 0
    elif empty.any():
        # It bends nowhere: it goes with a triangle it touches.
        beside_it = np.zeros(len(points), dtype=np.int64)
        beside_it[faces[~empty].ravel()] = np.repeat(parts[~empty], 3)
        parts[empty] = beside_it[faces[empty, 0]]
        numbers, parts = np.unique(parts, return_inverse=True)
        strips = np.flatnonzero(np.isin(numbers, strips))
    count = int(parts.max()) + 1

    # How much each part bends: the turning of its edges over its area.
    within = parts[beside[:, 0]] == parts[beside[:, 1]]
    bend = np.bincount(
        parts[beside[within, 0]], np.radians(turn[within]) * np.linalg.norm(
            points[ends[within, 0]] - points[ends[within, 1]], axis=1),
        minlength=count) / np.maximum(np.bincount(parts, areas), 1e-300)
    # Where a strip and the rest of its surface meet the rest knows better.
    bend[strips] *= 0.9
    size = max(float(np.ptp(points, axis=0).max()), 1e-300)
    grade = np.maximum(-20, np.round(np.log(np.maximum(
        bend * size, 1e-300)) / math.log(1.5))).astype(int)

    from scipy.sparse import coo_matrix
    at = coo_matrix((np.ones(faces.size, dtype=np.int64), (
        np.repeat(parts, 3), faces.ravel())),
        shape=(count, len(points))).tocsr()
    touching = (at @ at.T).tocsr()
    layer = np.full(count, -1)
    for part in np.argsort(grade, kind='stable'):
        near = touching.indices[
            touching.indptr[part]:touching.indptr[part + 1]]
        near = near[layer[near] >= 0]
        lower = near[grade[near] < grade[part]]
        level = int(layer[lower].max()) + 1 if len(lower) else 0
        taken = set(layer[near].tolist())
        while level in taken:
            level += 1
        layer[part] = level
    return points, faces, parts, layer, grade <= -20


@dataclass
class ToolSurfaces:
    #: The names of the surfaces, in their order.
    names: list
    #: What the tool is given, in its order.
    given: list
    #: ``{file of pieces: the surface of each of its triangles}``.
    owners: dict = field(default_factory=dict)
    #: The surfaces that bend nowhere.
    flat: tuple = ()

    def finish(self, folder) -> None:
        """Put the figures of the pieces under the names of the surfaces."""
        # The saved run is the one these files replace.
        (Path(folder) / 'run.json').unlink(missing_ok=True)
        path = Path(folder) / 'field.json'
        document = json.loads(path.read_text('utf-8'))
        rows = {row['name']: row for row in document.get('per_surface') or ()}
        if self.owners and not set(self.names) <= set(rows):
            rows.update(self._figures(Path(folder)))
        for name in self.flat:
            # DP-7841. The points on its rim have the bend of the next face.
            if 'curvature_p50' in rows.get(name, ()):
                rows[name].update(
                    curvature_p50=0.0, curvature_p90=0.0, curvature_max=0.0)
        document['per_surface'] = [
            rows[name] for name in self.names if name in rows]
        path.write_text(json.dumps(document, indent=1), 'utf-8')

    def _figures(self, folder: Path) -> dict:
        arrays = _arrays(folder / 'surface.vtp', (
            'size', 'curvature_max', 'curvature_min', 'feature_size',
            'surface', 'connectivity'))
        faces = arrays['connectivity'].astype(np.int64).reshape(-1, 3)
        given = arrays['surface']
        owner = np.full(len(faces), -1)
        for index, item in enumerate(self.given):
            if item.name in self.owners:
                owner[given == index] = self.owners[item.name]
        bend = np.maximum(arrays['curvature_max'], arrays['curvature_min'])

        def at(values, part):
            values = np.sort(values)
            return float(values[int(part * (len(values) - 1))]) \
                if len(values) else -1.0

        rows = {}
        for index in np.unique(owner[owner >= 0]):
            nodes = np.unique(faces[owner == index])
            size = arrays['size'][nodes]
            gap = arrays['feature_size'][nodes]
            gap = gap[gap >= 0]
            rows[self.names[index]] = {
                'name': self.names[index], 'vertices': int(len(nodes)),
                **{f'size_{word}': at(size, part) for word, part in (
                    ('min', 0), ('p10', .1), ('p50', .5), ('p90', .9),
                    ('max', 1))},
                **{f'feature_size_{word}': at(gap, part) for word, part in (
                    ('min', 0), ('p10', .1), ('p50', .5))},
                **{f'curvature_{word}': at(bend[nodes], part)
                   for word, part in (('p50', .5), ('p90', .9), ('max', 1))},
                'feature_vertices': int(len(gap))}
        return rows


def _arrays(path, names) -> dict:
    """The arrays *names* of a ``.vtp`` written as text, read a block at a
    time: of a large surface it is some hundred megabytes."""
    block, found = 1 << 20, {}
    with open(path, 'rb') as file, \
            mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as text:
        for name in names:
            at = text.find(b'>', text.find(b'Name="%s"' % name.encode())) + 1
            end, values = text.find(b'<', at), []
            while at < end:
                part = text[at:min(at + block, end)]
                if at + block < end:
                    part = part[:max(part.rfind(b'\n'), part.rfind(b' ')) + 1]
                at += len(part)
                values.append(np.fromstring(part, sep=' '))
            found[name] = np.concatenate(values or [np.zeros(0)])
    return found


@asynccontextmanager
async def handed_over(staged: list[StagedSurface], out_dir, angle: float,
                      beside=asyncio.to_thread):
    """``prepare`` in a thread, by *beside*. The files of the pieces have a
    folder of their own and go with it, however the run ends."""
    for old in Path(out_dir).glob('pieces_*'):
        # Left by a program that was closed during a run.
        shutil.rmtree(old, ignore_errors=True)
    # DP-8156. The tool writes its files where they stand, and those of the
    # field of the last save are kept.
    for path in [*Path(out_dir).iterdir()]:
        if path.is_file():
            await asyncio.to_thread(own_file, path)
    folder = Path(tempfile.mkdtemp(prefix='pieces_', dir=out_dir))
    left = threading.Event()

    def work():
        try:
            return prepare(staged, folder, angle)
        finally:
            if left.is_set():
                # Cancelled meanwhile: nobody else takes them away.
                shutil.rmtree(folder, ignore_errors=True)

    try:
        yield await beside(work)
    finally:
        left.set()
        shutil.rmtree(folder, ignore_errors=True)


def _triangles(path) -> np.ndarray:
    try:
        return np.concatenate([t for _name, t in staged_solids(path)])
    except StagingError:
        # One without triangles bends nowhere; the tool passes over it too.
        return np.zeros((0, 3, 3))


def _written(item, index, triangles, folder) -> StagedSurface:
    """The surface *item* with the triangles it has now."""
    path = Path(folder) / f'surface_{index}.stl'
    write_stl(path, item.name, triangles)
    return StagedSurface(item.name, path, len(triangles), item.source)


def prepare(staged: list[StagedSurface], out_dir, angle: float
            ) -> ToolSurfaces:
    """Cut *staged* along the sharp edges and write what the tool is to be
    given instead of it to *out_dir*."""
    from foammesh.core.geometry.surface_work import check
    names = [item.name for item in staged]
    triangles = [_triangles(item.path) for item in staged]
    points, faces, parts, layer, even = _pieces(triangles, float(angle))
    check()
    changed = set()
    evened = fans.without_false_tips(points, faces, parts) \
        if len(faces) else None
    if evened is not None:
        points, faces, left = evened
        ends = np.cumsum([len(t) for t in triangles])
        kept = np.split(left, ends[:-1])
        now = np.split(points[faces], np.cumsum(
            [int(mine.sum()) for mine in kept])[:-1])
        changed = {index for index, mine in enumerate(kept) if not mine.all()}
        triangles = [now[index] if index in changed else old
                     for index, old in enumerate(triangles)]
        parts = parts[left]
    starts = np.cumsum([0] + [len(t) for t in triangles])
    whole, cut, flat = [], [], []
    for index, item in enumerate(staged):
        mine = np.unique(parts[starts[index]:starts[index + 1]])
        (whole if len(set(layer[mine])) < 2 else cut).append(index)
        if even[mine].all():
            flat.append(item.name)
    # DP-7841. The curvature at a point two inputs share is that of the last
    # one, and every point of the side of a thin cylinder is on its rims: the
    # flatter an input is, the earlier it goes.
    given = [(int(layer[parts[starts[index]]]) if len(triangles[index])
              else 0, _written(staged[index], index, triangles[index], out_dir)
              if index in changed else staged[index]) for index in whole]
    owners = {}
    files: dict = {}
    for index in cut:
        mine = layer[parts[starts[index]:starts[index + 1]]]
        for level in np.unique(mine):
            chosen = np.flatnonzero(mine == level)
            held, owner = files.setdefault(int(level), ([], []))
            held.append(triangles[index][chosen])
            owner.append(np.full(len(chosen), index))
    for level in sorted(files):
        held, owner = files[level]
        # A surface name never has this sign (staging._safe).
        name, path = f'pieces#{level}', Path(out_dir) / f'pieces_{level}.stl'
        # With the digits they were staged with, so they still meet the others.
        write_stl(path, name, np.concatenate(held))
        given.append((level, StagedSurface(
            name, path, sum(len(part) for part in held))))
        owners[name] = np.concatenate(owner)
    given = [item for _level, item in sorted(given, key=lambda g: g[0])]
    return ToolSurfaces(names, given, owners, tuple(flat))
