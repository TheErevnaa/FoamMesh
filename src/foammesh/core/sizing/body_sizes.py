"""The size field held to the bodies the flow goes round.

Gmsh takes its sizes from the field alone, and the field measures bends and
gaps, not how thick a body is: a plate of 5 mm with flat sides got elements of
the size of the free stream on its narrow sides. After the tool has run, the
field round such a body is made no larger than the size that puts the cells
asked for across it, growing from there as the field itself does.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from .field_model import ROOT_LEVEL

#: A leaf of the octree near a body is at most this many of the cells there.
CELLS_IN_A_LEAF = 4
_CORNERS = np.array([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0),
                     (0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)])


def _distance(body):
    """``f(points)``: how far each point is from the skin of *body*."""
    from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkDoubleArray
    from vtkmodules.vtkFiltersCore import vtkImplicitPolyDataDistance

    implicit = vtkImplicitPolyDataDistance()
    implicit.SetInput(body._polydata())

    def of(points):
        if not len(points):
            return np.zeros(0)
        given = numpy_to_vtk(np.ascontiguousarray(body._unit(points)),
                             deep=True)
        found = vtkDoubleArray()
        implicit.FunctionValue(given, found)
        return np.abs(vtk_to_numpy(found)) / body._factor
    return of


def _children(corner_sizes):
    """The sizes at the corners of the eight parts of each leaf (N, 8, 8)."""
    at = (_CORNERS[:, None, :] + _CORNERS[None, :, :]) / 2.0
    weights = np.prod(np.where(
        _CORNERS[None, None, :, :] == 1, at[:, :, None, :],
        1.0 - at[:, :, None, :]), axis=3)
    return np.einsum('pck,nk->npc', weights, corner_sizes)


def _held(arrays, origin, length, distance, near: float, growth: float):
    """*arrays* with the sizes near one body at most *near*, growing by
    *growth* for each metre away from it, and leaves small enough to say so."""
    ijk = arrays['leaves_ijk'].astype(np.int64)
    level = arrays['leaves_level'].astype(np.int64)
    size = arrays['leaves_size'].astype(float)
    nodes, sizes = arrays['nodes_xyz'], arrays['nodes_size'].astype(float)
    hexes = arrays['hexes']
    unit = length / 2.0 ** ROOT_LEVEL

    def target(points):
        return near + growth * distance(points)

    def middle(ijk, level):
        edge = length / 2.0 ** level
        return origin + ijk * unit + edge[:, None] / 2, edge

    corners = np.arange(0)
    kept = np.ones(len(level), dtype=bool)
    new = []
    front = (ijk, level, size, None)
    first = True
    while len(front[1]):
        at, edge = middle(front[0], front[1])
        away = np.maximum(distance(at) - edge * .8661, 0.0)
        split = (edge > CELLS_IN_A_LEAF * (near + growth * away) * 1.0001) \
            & (near + growth * away < front[2]) & (front[1] < ROOT_LEVEL)
        if first:
            kept = ~split
            corners = sizes[hexes[split]]
            first = False
        else:
            new.append([part[~split] for part in front])
            corners = front[3][split]
        if not split.any():
            break
        inner = front[1][split] + 1
        step = (1 << (ROOT_LEVEL - inner))[:, None, None] * _CORNERS[None]
        front = ((front[0][split][:, None, :] + step).reshape(-1, 3),
                 np.repeat(inner, 8), np.repeat(front[2][split], 8),
                 _children(corners).reshape(-1, 8))
    out_ijk = [ijk[kept], *(part[0] for part in new)]
    out_level = [level[kept], *(part[1] for part in new)]
    out_size = [size[kept], *(part[2] for part in new)]
    hexes, sizes = hexes[kept], np.minimum(sizes, target(nodes))
    if new:
        made = np.concatenate([part[0] for part in new])
        steps = 1 << (ROOT_LEVEL - np.concatenate([part[1] for part in new]))
        at = (made[:, None, :] + steps[:, None, None] * _CORNERS[None]
              ).reshape(-1, 3)
        given = np.concatenate([part[3] for part in new]).reshape(-1)
        points, back = np.unique(at, axis=0, return_inverse=True)
        back = back.reshape(-1)
        least = np.full(len(points), np.inf)
        np.minimum.at(least, back, given)
        points = origin + points * unit
        hexes = np.concatenate([hexes, (back + len(nodes)).reshape(-1, 8)])
        nodes = np.concatenate([nodes, points])
        sizes = np.concatenate([sizes, np.minimum(least, target(points))])
    ijk, level = np.concatenate(out_ijk), np.concatenate(out_level)
    size = np.concatenate(out_size)
    size = np.minimum(size, target(middle(ijk, level)[0]))
    return {name: np.asarray(value, dtype=arrays[name].dtype)
            for name, value in (
                ('leaves_ijk', ijk), ('leaves_level', level),
                ('leaves_size', size), ('nodes_xyz', nodes),
                ('nodes_size', sizes), ('hexes', hexes))}


def _on(body, path) -> bool:
    """Whether the staged surface at *path* is part of the skin of *body*."""
    from .staging import read_stl_solids

    triangles = np.concatenate([
        np.asarray(part, dtype=float).reshape(-1, 3, 3)
        for _name, part in read_stl_solids(path)])
    middles = triangles.mean(axis=1)
    within = ((middles >= body.low - 1e-6 / body._factor)
              & (middles <= body.high + 1e-6 / body._factor)).all(axis=1)
    if not within.all():
        return False
    some = middles[::max(1, len(middles) // 200)]
    return bool((_distance(body)(some) < 1e-5 / body._factor).all())


def to_hold(case_path, inputs, outside: bool) -> list:
    """``[(body, size)]``: the bodies of the prepared geometry the field is
    too coarse for. *outside*: an outer domain goes round the model."""
    from foammesh.core.geometry import GeometryArtifactStore, thin_bodies
    from foammesh.core.quality.left_out import _Shells

    if not inputs.cells_across_body:
        return []
    store = GeometryArtifactStore(case_path)
    shells = _Shells(store.entries(), store._polydata)
    wanted = []
    for body in thin_bodies.obstacles(
            shells, {uuid: uuid for uuid in shells.of_patch}, (), outside):
        near = max(body.width / inputs.cells_across_body, inputs.hmin)
        if near < min(inputs.hmax, inputs.hbulk) * .999:
            wanted.append((body, near))
    return wanted


def hold(case_path, folder, inputs, outside: bool) -> int:
    """Hold the field in *folder* to those bodies; how many there were."""
    wanted = to_hold(case_path, inputs, outside)
    if not wanted:
        return 0
    folder = Path(folder)
    names = ('leaves_ijk', 'leaves_level', 'leaves_size', 'nodes_xyz',
             'nodes_size', 'hexes')
    arrays = {name: np.load(folder / f'{name}.npy') for name in names}
    path = folder / 'field.json'
    meta = json.loads(path.read_text('utf-8'))
    origin = np.array(meta['root']['origin'], dtype=float)
    length = float(meta['root']['length'])

    def cells(held):
        return float(((length / 2.0 ** held['leaves_level'].astype(float)
                       / held['leaves_size']) ** 3).sum())

    before = cells(arrays)
    # The field grows by its gradation from one cell to the next.
    growth = max(float(inputs.gradation) - 1.0, .01)
    rows = {row['name']: row for row in meta.get('per_surface') or ()}
    staged = {path.stem: path for path in folder.parent.joinpath(
        'staged').glob('*.stl')}
    for body, near in wanted:
        arrays = _held(arrays, origin, length, _distance(body), near, growth)
        for name, row in rows.items():
            if name in staged and _on(body, staged[name]):
                row.update({key: min(value, near) for key, value
                            in row.items() if key.startswith('size_')})
    more = cells(arrays) / before if before > 0 else 1.0
    for key in ('estimated_tets_in_octree_box', 'estimated_tets',
                'estimated_hex_cells_in_octree_box', 'estimated_hex_cells'):
        if meta.get(key):
            meta[key] = int(math.ceil(meta[key] * more))
    levels, counts = np.unique(arrays['leaves_level'], return_counts=True)
    meta.update(leaves=int(len(arrays['leaves_level'])), leaves_by_level={
        str(level): int(count) for level, count in zip(levels, counts)})
    for name in names:
        np.save(folder / f'{name}.npy', arrays[name])
    path.write_text(json.dumps(meta, indent=1), 'utf-8')
    return len(wanted)
