"""DP-8514. The pointed tip of a cone.

A circle round the tip is only as long as its distance times the angle of the
cone. Where the surface meshers place the first nodes there is often room for
two only, and the wall gets two triangles back to back, on the same three
nodes, with nothing between them. MEASURED (Gmsh 4.15.2, 200 mm high):

* on a radius of 50 mm, Frontal-Delaunay did it at 10 mm and Delaunay at 6 and
  20, and the volume was refused ("overlapping facets");
* on 20 and 10 mm every algorithm did it, at 24 smallest sizes each;
* Gmsh then turns to MeshAdapt (Mesh.AlgorithmSwitchOnFailure), which there
  never ended or, with layers, left the wall without one triangle.

So such a wall is not meshed with MeshAdapt (Automatic takes it for a curved
one), Gmsh does not turn to it in a model with a tip, and the end of the wall
that holds such triangles is made anew: straight triangles from the tip to the
first ring with room for :data:`ROOM` nodes. The side of a cone is straight,
so they lie on it.
"""
from __future__ import annotations

import math

import numpy as np

from quantities import place_text

from .common import LayerTip
from .empty_faces import given

LINE, TRIANGLE = 1, 2
#: Surface algorithms: MeshAdapt and Automatic, and the one used instead.
ADAPTING, DELAUNAY = (1, 2), 5
SMALLEST, SWITCH = 'Mesh.MeshSizeMin', 'Mesh.AlgorithmSwitchOnFailure'
#: The fewest nodes of the ring the new triangles stand on.
ROOM = 5
#: ``(surface algorithm, times the smallest size)``, 0: the one it has.
WAYS = ((5, 1), (0, 1.5), (5, 1.5), (6, 1.5), (6, 2.5), (5, 2.5), (6, .7),
        (5, .7))
#: MEASURED: a wall with more such triangles than this had them in every way.
HOPELESS = 4
#: The widest angle, in degrees, between two edges of a pointed corner.
NARROW = 45.


def _corners(mesh, tag) -> list:
    """The three corners of the triangles of a surface."""
    rows = []
    for kind, _ids, nodes in zip(*mesh.getElements(2, tag)):
        shape, _dim, _order, per, *_rest = mesh.getElementProperties(kind)
        if shape.startswith('Triangle'):
            rows += map(tuple, np.asarray(
                nodes, dtype=np.int64).reshape(-1, per)[:, :3].tolist())
    return rows


def pairs(gmsh, surfaces) -> list:
    """The triangles on the nodes of another one, ``(surface, nodes)``."""
    where, rows = [], []
    for tag in surfaces:
        own = _corners(gmsh.model.mesh, tag)
        rows += own
        where += [tag] * len(own)
    if not rows:
        return []
    low = np.sort(np.asarray(rows, dtype=np.int64), axis=1)
    order = np.lexsort(low.T)
    same = (low[order][1:] == low[order][:-1]).all(axis=1)
    found = sorted({*order[:-1][same].tolist(), *order[1:][same].tolist()})
    return [(where[at], rows[at]) for at in found]


def poor(gmsh, walls) -> list:
    """Those of the *walls* with such triangles, or with none at all."""
    return sorted({tag for tag, _nodes in pairs(gmsh, walls)} | {
        int(tag) for tag in walls if gmsh.model.getType(2, tag) == 'Cone'
        and not sum(map(len, gmsh.model.mesh.getElements(2, tag)[1]))})


def tips(gmsh) -> dict:
    """``{point: (its surfaces, its curves)}`` of the pointed tips: every
    surface that meets there is a cone's. (Its edge of no length, "Unknown",
    and what the layers grew are no part of it.)"""
    model, found = gmsh.model, {}
    cones = {int(tag) for _dim, tag in model.getEntities(2)
             if model.getType(2, tag) == 'Cone'}
    for cone in cones:
        for _dim, curve in model.getBoundary([(2, cone)], False, False):
            if model.getType(1, curve) != 'Line':
                continue
            for _dim, point in model.getBoundary([(1, curve)], False, False):
                if point in found:
                    continue
                curves = [int(tag) for tag in model.getAdjacencies(0, point)[0]
                          if model.getType(1, tag) != 'Unknown'
                          and 'oundary' not in model.getType(1, tag)]
                walls = {int(tag) for item in curves
                         for tag in model.getAdjacencies(1, item)[0]
                         if 'oundary' not in model.getType(2, tag)}
                if walls <= cones and all(
                        model.getType(1, item) == 'Line' for item in curves):
                    found[int(point)] = sorted(walls), curves
    return found


def mend(gmsh, found, but=()) -> int:
    """Make the end of every wall anew that holds two triangles on the same
    nodes, those of the surfaces *but* excepted; how many tips were."""
    raw = getattr(gmsh, '_t', gmsh)          # only the changes are written down
    bad = [(point, walls, curves) for point, (walls, curves) in found.items()
           if not set(walls) & set(but) and pairs(raw, walls)]
    if not bad:
        return 0
    if int(raw.option.getNumber('Mesh.ElementOrder') or 1) > 1:
        gmsh.model.mesh.setOrder(1)
    return sum(_fan(gmsh, raw, *item) for item in bad)


def _fan(gmsh, raw, point, walls, curves) -> bool:
    mesh = raw.model.mesh
    tip = int(mesh.getNodes(0, point)[0][0])
    rows = [(wall, row) for wall in walls for row in _corners(mesh, wall)]
    held = {}
    for dim, tags in ((2, walls), (1, curves), (0, [point])):
        for tag in tags:
            names, places, params = mesh.getNodes(dim, tag, False, dim > 0)
            held[dim, tag] = dict(zip(map(int, names), zip(
                np.reshape(places, (-1, 3)).tolist(),
                np.reshape(params, (-1, dim)).tolist() if dim
                else [()] * len(names))))
    lines = {tag: np.asarray(mesh.getElementsByType(LINE, tag)[1],
                             dtype=np.int64).reshape(-1, 2).tolist()
             for tag in curves}
    at = {node: np.asarray(mesh.getNode(node)[0])
          for node in {node for _wall, row in rows for node in row}}
    far = {node: float(np.linalg.norm(place - at[tip]))
           for node, place in at.items()}
    inner = {node for nodes in held.values() for node in nodes}
    for reach in sorted({far[node] for node in inner}):
        gone = {node for node in at if far[node] <= reach * (1 + 1e-9)}
        if not gone <= inner:
            return False                    # the rim of the cone is too near
        ring = _ring(rows, gone, lines, at, tip)
        if ring:
            break
    else:
        return False
    change = gmsh.model.mesh
    for wall in walls:
        change.clear([(2, wall)])
    for curve in curves:
        change.clear([(1, curve)])
        _put(change, 1, curve, held, gone)
        kept = [line for line in lines[curve] if not set(line) & gone]
        ends = [line for line in lines[curve] if len(set(line) & gone) == 1]
        change.addElementsByType(curve, LINE, [], [
            node for line in kept + [
                [tip if node in gone else node for node in line]
                for line in ends] for node in line])
    for wall in walls:
        _put(change, 2, wall, held, gone)
        change.addElementsByType(wall, TRIANGLE, [], [
            node for own, row in rows + ring
            if own == wall and (tip in row or not set(row) & gone)
            and ((own, row) in ring or tip not in row) for node in row])
    return True


def _put(mesh, dim, tag, held, gone) -> None:
    """Give an entity its nodes again, but those that are *gone*."""
    kept = {node: value for node, value in held[dim, tag].items()
            if node not in gone}
    if kept:
        mesh.addNodes(dim, tag, list(kept),
                      [x for place, _uv in kept.values() for x in place],
                      [x for _place, uv in kept.values() for x in uv])


def _ring(rows, gone, lines, at, tip) -> list:
    """The triangles from the tip to what is left of the wall without the
    nodes *gone*; ``[]`` where that is no sound ring round the tip."""
    out, stay = {}, set()
    seams = {frozenset(line) for own in lines.values() for line in own}
    for wall, row in rows:
        edges = list(zip(row, row[1:] + row[:1]))
        if set(row) & gone:
            for edge in edges:
                if not set(edge) & gone and frozenset(edge) not in seams:
                    if edge in out:
                        return []
                    out[edge] = wall
        else:
            for edge in edges:
                if (wall, edge) in stay:
                    return []
                stay.add((wall, edge))
    # An edge between two triangles that both go is no edge of the ring.
    out = {edge: wall for edge, wall in out.items()
           if out.get(edge[::-1]) != wall}
    if len(out) < ROOM or any((wall, edge[::-1]) not in stay
                              for edge, wall in out.items()):
        return []
    beside = {}
    for one, two in out:
        beside.setdefault(one, []).append(two)
        beside.setdefault(two, []).append(one)
    if len(beside) != len(out) or any(len(set(own)) != 2
                                      for own in beside.values()):
        return []
    first = before = next(iter(beside))
    now, walked = beside[first][0], 1
    while now != first:
        before, now = now, next(node for node in beside[now] if node != before)
        walked += 1
    if walked != len(out):
        return []
    # Once round the axis, which is the middle of the ways to the ring.
    ways = {node: (at[node] - at[tip]) / np.linalg.norm(at[node] - at[tip])
            for node in beside}
    axis = sum(ways.values())
    if np.linalg.norm(axis) < 1e-9:
        return []
    axis = axis / np.linalg.norm(axis)
    flat = {node: way - axis * (way @ axis) for node, way in ways.items()}
    turn, before, now = 0., first, beside[first][0]
    for _step in range(walked):
        one, two = flat[before], flat[now]
        turn += math.atan2(float(axis @ np.cross(one, two)), float(one @ two))
        before, now = now, next(node for node in beside[now] if node != before)
    if abs(abs(turn) - 2 * math.pi) > .1:
        return []
    return [(wall, (*edge, tip)) for edge, wall in out.items()]


def _made_otherwise(gmsh, run, own, found, had) -> None:
    """Have Gmsh mesh the walls the layers stand on in another way.

    Layers are extruded only from a wall that Gmsh meshed in the same pass:
    MEASURED, on one made anew here they had no node inside, and their volume
    was refused ("Could not find extruded vertex"). Which way gives a sound tip
    cannot be told beforehand; of 20 cones of 50 mm on 200 each had one among
    the first four. A slimmer one had none, and :class:`LayerTip` has it
    meshed without its layers."""
    raw = getattr(gmsh, '_t', gmsh)
    smallest = raw.option.getNumber(SMALLEST)
    walls = poor(raw, own)
    try:
        for algorithm, share in WAYS:
            if len(pairs(raw, own)) > HOPELESS:
                break
            if share != 1 and not smallest:
                continue
            gmsh.option.setNumber(SMALLEST, smallest * share)
            for tag in walls:
                gmsh.model.mesh.setAlgorithm(2, tag, algorithm or had[tag])
            run.clear_layer_mesh()                  # the layers are made too
            gmsh.model.mesh.generate(1)
            gmsh.model.mesh.generate(2)
            if not poor(raw, own):
                return
    finally:
        gmsh.option.setNumber(SMALLEST, smallest)
        for tag in walls:
            gmsh.model.mesh.setAlgorithm(2, tag, had[tag])
    left = poor(raw, own)
    raise LayerTip(left, next(
        (raw.model.getValue(0, point, []) for point, (of, _c) in found.items()
         if set(of) & set(left)), ()))


def generate(gmsh, dim, run=None) -> None:
    """``generate(dim)``, with no such tip left."""
    raw = getattr(gmsh, '_t', gmsh)
    make = gmsh.model.mesh.generate
    found = tips(raw)
    if not found:
        make(dim)
        return
    if dim > 2:
        # MEASURED: a volume that was refused once is left empty by the next
        # pass, without a word; so the surfaces are looked at before it.
        if not any(len(raw.model.mesh.getElementTypes(2, tag))
                   for _dim, tag in raw.model.getEntities(2)):
            generate(gmsh, 2, run)
        make(dim)
        return
    own = [int(base) for base, _top in getattr(run, 'layer_columns', None)
           or ()]
    before = raw.option.getNumber(SWITCH)
    chosen = int(raw.option.getNumber('Mesh.Algorithm') or 0)
    theirs = given(gmsh)
    had = {tag: theirs.get(tag) or chosen
           for walls, _curves in found.values() for tag in walls}
    unsafe = [tag for tag in had if had[tag] in ADAPTING]
    gmsh.option.setNumber(SWITCH, 0)
    for tag in unsafe:
        had[tag] = DELAUNAY
        gmsh.model.mesh.setAlgorithm(2, tag, DELAUNAY)
    try:
        make(dim)
        if own and poor(raw, own):
            _made_otherwise(gmsh, run, own, found,
                            {**dict.fromkeys(own, chosen), **had})
        if mend(gmsh, found, own):
            order = int(raw.option.getNumber('Mesh.ElementOrder') or 1)
            if order > 1:
                gmsh.model.mesh.setOrder(order)
    finally:
        gmsh.option.setNumber(SWITCH, before)
        for tag in had:
            if tag in unsafe or own:
                gmsh.model.mesh.setAlgorithm(2, tag, theirs.get(tag, 0))


def sharp_tip_at(gmsh, place, within):
    """The :class:`LayerTip` of the pointed tip nearest to *place*: that of a
    cone, or a corner whose edges are all less than :data:`NARROW` apart."""
    model = gmsh.model
    cones, near = tips(gmsh), []
    for _dim, point in model.getEntities(0):
        away = math.dist(at := model.getValue(0, point, []), place)
        if away <= within:
            near.append((away, int(point), at))
    for _away, point, at in sorted(near):
        if point in cones:
            return LayerTip(cones[point][0], at)
        ways, walls = [], set()
        for curve in map(int, model.getAdjacencies(0, point)[0]):
            if 'oundary' in model.getType(1, curve):
                continue
            ends = [tag for _dim, tag in model.getBoundary(
                [(1, curve)], False, False)]
            if model.getType(1, curve) != 'Line' or len(set(ends)) != 2:
                break
            way = np.subtract(model.getValue(
                0, next(tag for tag in ends if tag != point), []), at)
            ways.append(way / np.linalg.norm(way))
            walls |= {int(tag) for tag in model.getAdjacencies(1, curve)[0]
                      if 'oundary' not in model.getType(2, tag)}
        else:
            if len(ways) > 2 and min(
                    float(one @ two) for one in ways for two in ways
                    ) > math.cos(math.radians(NARROW)):
                return LayerTip(sorted(walls), at)
    return None


def words(at) -> str:
    """Why the wall of such a tip has no layer."""
    return ('Gmsh cannot mesh the pointed tip'
            + (f' at {place_text(at)}' if len(at) else '')
            + ' with layers on it')
