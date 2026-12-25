"""Some surfaces meshed anew in a mesh whose elements are split (DP-8453).

"All quads" (``Mesh.SubdivisionAlgorithm`` 1) halves every edge of the curves
and splits every element, at the end of a surface pass and for all surfaces.
So a surface made anew among others that stay could not be split: MEASURED
(4.15.2, a box), it came back as 9,402 triangles at the halved edges.

It is made from the curves as they were before, and split alone: the mesh is
put aside, the curves round it get every second node, one pass makes and
splits the surfaces, and all the rest is put back.
"""
from __future__ import annotations

import numpy as np

SPLIT = 'Mesh.SubdivisionAlgorithm'
EMPTY = 'Mesh.MeshOnlyEmpty'
VISIBLE = 'Mesh.MeshOnlyVisible'
LINE = 1


class _Unfit(Exception):
    """A curve whose edges are not halves."""


def _chain(mesh, tag):
    """The nodes along a curve with every second one, end to end."""
    tags, ends = mesh.getElementsByType(LINE, tag)
    ends = np.asarray(ends, dtype=np.int64).reshape(-1, 2)
    if len(ends) % 2 or not len(ends) or any(
            int(kind) != LINE for kind in mesh.getElementTypes(1, tag)):
        raise _Unfit
    after = dict(ends.tolist())
    starts = set(after) - set(after.values())
    if len(after) != len(ends) or len(starts) > 1:
        raise _Unfit
    own = set(np.asarray(mesh.getNodes(1, tag)[0], dtype=np.int64).tolist())
    # A closed curve starts at its point, which is no node of its own.
    first = starts or set(after) - own
    if len(first) != 1:
        raise _Unfit
    node, chain = first.pop(), []
    chain.append(node)
    for _edge in range(len(ends)):
        node = after.get(node)
        chain.append(node)
    if None in chain:
        raise _Unfit
    return chain


def _kept(gmsh, dim=-1):
    mesh = gmsh.model.mesh
    return {pair: (mesh.getNodes(*pair), mesh.getElements(*pair))
            for pair in gmsh.model.getEntities(dim)}


def _put(gmsh, pair, nodes, elements):
    mesh = gmsh.model.mesh
    if len(nodes[0]):
        # A node Gmsh put there itself may have no parameters.
        full = len(nodes[2]) == pair[0] * len(nodes[0])
        mesh.addNodes(*pair, *nodes[:2], nodes[2] if full else [])
    if len(elements[0]):
        mesh.addElements(*pair, *elements)


def clear_all_but_points(gmsh) -> None:
    """A read point has no node but the one it was read with, and a pass over
    a curve without its ends does not come to an end."""
    quiet = getattr(gmsh, '_t', gmsh)
    points = _kept(quiet, 0)
    quiet.model.mesh.clear()
    for pair, there in points.items():
        _put(quiet, pair, *there)


def remake(gmsh, surfaces, make) -> bool:
    """Whether *surfaces*, which hold no mesh, were made and split, from the
    curves round them as they are. ``make(dim)`` is a pass.

    False, with the mesh as it was, where the edges round them are no halves.
    """
    quiet = getattr(gmsh, '_t', gmsh)           # no line of the script
    model, mesh, option = quiet.model, quiet.model.mesh, quiet.option
    surfaces = [int(tag) for tag in surfaces]
    curves = sorted({abs(int(tag)) for surface in surfaces for _dim, tag in [
        *model.getBoundary([(2, surface)], combined=False, oriented=False),
        *(pair for pair in mesh.getEmbedded(2, surface) if pair[0] == 1)]})
    try:
        chains = {tag: _chain(mesh, tag) for tag in curves}
    except _Unfit:
        return False
    kept, only = _kept(quiet), option.getNumber(EMPTY)
    split, made = option.getNumber(SPLIT), None
    points = {pair for pair in kept if pair[0] == 0}
    seen, seen_only = ({pair: model.getVisibility(*pair) for pair in kept},
                       option.getNumber(VISIBLE))
    wanted = {*points, *((1, tag) for tag in curves),
              *((2, tag) for tag in surfaces)}

    def show(to):
        for value in (0, 1):
            pairs = [pair for pair in kept if bool(to(pair)) == bool(value)]
            if pairs:
                model.setVisibility(pairs, value)
    try:
        mesh.clear()
        for pair in points:
            _put(quiet, pair, *kept[pair])
        for tag in chains:
            nodes, elements = kept[1, tag]
            coarse = chains[tag][::2]
            at = np.isin(nodes[0], coarse[1:-1])
            own = np.asarray(nodes[2])
            nodes = (np.asarray(nodes[0])[at],
                     np.asarray(nodes[1]).reshape(-1, 3)[at].ravel(),
                     own[at] if len(own) == len(at) else [])
            ends = np.stack([coarse[:-1], coarse[1:]], axis=1).ravel()
            elements = ([LINE], [[]], [ends])
            _put(quiet, (1, tag), nodes, elements)
        show(wanted.__contains__)
        option.setNumber(VISIBLE, 1)
        option.setNumber(EMPTY, 1)
        option.setNumber(SPLIT, 1)
        make(2)
        made = {(2, tag): (mesh.getNodes(2, tag), mesh.getElements(2, tag))
                for tag in surfaces}
        made.update({(1, tag): (mesh.getNodes(1, tag),
                                mesh.getElements(1, tag)) for tag in curves})
        made.update({pair: (mesh.getNodes(*pair), mesh.getElements(*pair))
                     for pair in points if not len(kept[pair][0][0])})
        made = _named(kept, chains, made)
    finally:
        option.setNumber(EMPTY, only)
        option.setNumber(SPLIT, split)
        option.setNumber(VISIBLE, seen_only)
        show(seen.get)
        mesh.clear()
        made = made or {}
        for pair, there in kept.items():
            _put(quiet, pair, *made.get(pair, there))
    if made:
        from .split_nodes import straighten
        straighten(gmsh)                    # by the middles there are
    return bool(made)


def _named(kept, chains, made) -> dict | None:
    """What was made, on the nodes there were; None where one has no
    counterpart. The curves that stay are left out."""
    top = 1 + max([int(max(nodes[0])) for nodes, _e in kept.values()
                   if len(nodes[0])], default=0)
    most = 1 + max([int(max(tags)) for _n, elements in kept.values()
                    for tags in elements[1] if len(tags)], default=0)
    points = {node for pair, (nodes, _e) in kept.items() if pair[0] == 0
              for node in np.asarray(nodes[0]).tolist()}
    name = {node: node for node in points}
    for tag, chain in chains.items():
        nodes = made[1, tag][0]
        own = np.asarray(kept[1, tag][0][0], dtype=np.int64)
        old = np.asarray(kept[1, tag][0][1]).reshape(-1, 3)
        new = np.asarray(nodes[1]).reshape(-1, 3)
        if len(old) != len(new):
            return None
        if not len(old):
            continue
        reach = np.ptp(np.concatenate([old, new]), axis=0).max()
        place = np.array([np.argmin(((old - spot) ** 2).sum(1))
                          for spot in new])
        gap = np.sqrt(((old[place] - new) ** 2).sum(1))
        # DP-8456. On a read body a middle lies on the shape or on the edge,
        # as split_nodes left it: it is known by the two nodes beside it.
        at = {node: n for n, node in enumerate(np.asarray(nodes[0]).tolist())}
        beside: dict = {}
        for one, two in np.concatenate(made[1, tag][1][2]).reshape(
                -1, 2).tolist():
            beside.setdefault(one, set()).add(two)
            beside.setdefault(two, set()).add(one)
        fixed = set(chain[::2])

        def known(node):
            found = int(own[place[at[node]]]) if node in at else node
            return found if found in fixed else None
        middles = {frozenset(chain[n:n + 3:2]): chain[n + 1]
                   for n in range(0, len(chain) - 1, 2)}
        index = {int(node): n for n, node in enumerate(own)}
        if len(middles) * 2 == len(chain) - 1:
            for node, n in at.items():
                middle = None if node not in beside else middles.get(
                    frozenset(map(known, beside[node])))
                if middle in index:
                    place[n], gap[n] = index[middle], 0
        if len(set(place.tolist())) != len(place) \
                or gap.max() > .25 * reach / len(chain):
            return None
        name.update(zip(np.asarray(nodes[0]).tolist(), own[place].tolist()))
    out = {}
    for pair, (nodes, elements) in made.items():
        for node in np.asarray(nodes[0]).tolist():
            if node not in name:
                name[node], top = top, top + 1
    for pair, (nodes, elements) in made.items():
        if pair[0] == 1 and pair[1] in chains:
            continue
        kinds, tags, ends = elements
        if pair[0] == 2 and not len(kinds):
            return None
        fresh = []
        for some in tags:
            fresh.append(np.arange(most, most + len(some)))
            most += len(some)
        try:
            out[pair] = (
                (np.array([name[n] for n in np.asarray(nodes[0]).tolist()],
                          dtype=np.int64), nodes[1], nodes[2]),
                (kinds, fresh, [np.array(
                    [name[n] for n in np.asarray(some).tolist()],
                    dtype=np.int64) for some in ends]))
        except KeyError:
            return None
    return out
