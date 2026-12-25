"""The picture of the bodies that have no mesh beside one that has (DP-8476).

The CAD is drawn with a coarse surface mesh, made and emptied again. It was
made only in a model without any mesh, and the triangles of an STL are one: a
box built beside it had labels and nothing else, so it could not be picked.
MEASURED, Gmsh 4.15.2: drawn in the model itself, whatever the options for
empty or visible entities, the pass takes the mesh of a meshed body away, and
the triangles of an STL that was given a shape. So it is made on a copy.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import tempfile

import numpy as np

#: Places on a curve and on a surface, as parts of the range of each parameter.
_ALONG = (0.03, 0.31, 0.72, 0.96)
_ACROSS = ((0.21, 0.13), (0.77, 0.34), (0.42, 0.91))


def unmeshed(gmsh) -> set:
    """The curves and surfaces of the bodies without an element.

    A body here is all that hangs together by its boundaries: a surface left
    empty in a meshed one is a hole a person made, not a body to draw.
    """
    model, over = gmsh.model, {}

    def top(pair):
        while over[pair] != pair:
            over[pair] = pair = over[over[pair]]
        return pair

    filled, pairs = set(), []
    for dim in (0, 1, 2, 3):
        for _dim, tag in model.getEntities(dim):
            pair = (dim, int(tag))
            over[pair] = pair
            pairs.append(pair)
            if dim and len(model.mesh.getElementTypes(*pair)):
                filled.add(pair)
            if dim:
                for below in model.getAdjacencies(*pair)[1]:
                    if (dim - 1, int(below)) in over:
                        over[top((dim - 1, int(below)))] = top(pair)
    meshed = {top(pair) for pair in filled}
    return {pair for pair in pairs if pair[0] in (1, 2)
            and top(pair) not in meshed
            and not model.getType(*pair).startswith('Discrete')}


@contextlib.contextmanager
def _copy(gmsh, suffix):
    """The shape of the current model in a model of its own, made current."""
    from stages.layers import LayersStage

    model, current = gmsh.model, gmsh.model.getCurrent()
    folder = tempfile.mkdtemp(prefix='foammesh-picture-')
    path, names = os.path.join(folder, 'shape' + suffix), set()
    made = False
    try:
        names = set(gmsh.parser.getNames())
        gmsh.write(path)
        if suffix != '.brep':
            with open(path, encoding='utf-8') as handle:
                lines = [line for line in handle if not line.startswith(
                    (*LayersStage.NOT_THE_SHAPE, 'Merge'))]
            with open(path, 'w', encoding='utf-8') as handle:
                handle.writelines(lines)
        model.add('foammesh_picture')
        made = True
        if suffix == '.brep':
            # the places of a BREP are read as they are, not scaled to a unit
            unit = gmsh.option.getString('Geometry.OCCTargetUnit')
            gmsh.option.setString('Geometry.OCCTargetUnit', '')
            try:
                model.occ.importShapes(path, highestDimOnly=False)
                model.occ.synchronize()
            finally:
                gmsh.option.setString('Geometry.OCCTargetUnit', unit)
        else:
            gmsh.merge(path)
        yield
    finally:
        if made:
            model.remove()
            model.setCurrent(current)
        for name in set(gmsh.parser.getNames()) - names:
            gmsh.parser.clear(name)
        shutil.rmtree(folder, ignore_errors=True)


def _looks(gmsh, dim) -> tuple:
    """``(tags, places on each)`` of the OpenCASCADE entities of *dim*."""
    model, tags, rows = gmsh.model, [], []
    for _dim, tag in model.occ.getEntities(dim):
        try:
            low, high = model.getParametrizationBounds(dim, tag)
            at = [low[k] + part[k] * (high[k] - low[k]) for part in (
                [(one,) for one in _ALONG] if dim == 1 else _ACROSS)
                for k in range(dim)]
            size = model.occ.getMass(dim, tag) ** (1 / dim)
            rows.append([*model.getValue(dim, tag, at), size])
        except Exception:                                    # noqa: BLE001
            continue                      # an edge of no length has no places
        tags.append(int(tag))
    return tags, np.asarray(rows, dtype=float)


def _same(tags, rows, others, theirs) -> dict:
    """``{tag in the copy: tag in the model}``: a BREP file keeps no tags,
    the places on each entity do not change."""
    found, free = {}, np.ones(len(others), dtype=bool)
    for tag, row in zip(tags, rows):
        if not free.any():
            break
        away = np.where(free, abs(theirs - row).max(axis=1), np.inf)
        at = int(away.argmin())
        if away[at] <= 1e-5 * max(float(row[-1]), 1e-12):
            found[others[at]] = tag
            free[at] = False
    return found


def picture(gmsh, draw, collect) -> list:
    """``[(points, cells, arrays)]`` of the bodies without a mesh, as
    *collect* gives them, with the tags they have in the model."""
    wanted = unmeshed(gmsh)
    if not wanted:
        return []
    solid = {(dim, int(tag)) for dim in (1, 2)
             for _dim, tag in gmsh.model.occ.getEntities(dim)}
    drawn = []
    for suffix, some in (('.brep', wanted & solid),
                         ('.geo_unrolled', wanted - solid)):
        if not some:
            continue
        known = {dim: _looks(gmsh, dim) for dim in (1, 2)} \
            if suffix == '.brep' else {}
        with _copy(gmsh, suffix):
            model = gmsh.model
            tags = {(dim, int(tag)): int(tag) for dim in (1, 2)
                    for _dim, tag in model.getEntities(dim)}
            if known:
                tags = {(dim, copy): tag for dim, (own, rows) in known.items()
                        for copy, tag in _same(
                            own, rows, *_looks(gmsh, dim)).items()}
            shown = [pair for pair, tag in tags.items()
                     if (pair[0], tag) in some]
            model.setVisibility(model.getEntities(), 0)
            if shown:
                model.setVisibility(shown, 1, recursive=True)
            only = gmsh.option.getNumber('Mesh.MeshOnlyVisible')
            gmsh.option.setNumber('Mesh.MeshOnlyVisible', 1)
            try:
                draw(gmsh)
            except Exception:                                # noqa: BLE001
                pass         # a face Gmsh cannot mesh: the others are shown
            finally:
                gmsh.option.setNumber('Mesh.MeshOnlyVisible', only)
            points, cells, arrays = collect(gmsh)
            if cells is None:
                continue
            arrays['gmshEntityTag'] = np.array(
                [tags.get((int(dim), int(tag)), 0) for dim, tag in zip(
                    arrays['gmshEntityDim'], arrays['gmshEntityTag'])],
                dtype=np.int32)
            drawn.append((points, cells, arrays))
    return drawn


def joined(parts) -> tuple:
    """Pictures as one."""
    points, conn, ends, types, nodes, size = [], [], [], [], 0, 0
    for places, (some, offsets, kinds), _arrays in parts:
        points.append(places)
        conn.append(some + nodes)
        ends.append(offsets + size)
        types.append(kinds)
        nodes, size = nodes + len(places), size + len(some)
    return np.concatenate(points), tuple(
        np.concatenate(some) for some in (conn, ends, types)), {
        name: np.concatenate([arrays[name] for _p, _c, arrays in parts])
        for name in ('gmshEntityDim', 'gmshEntityTag', 'gmshPhysical')}
