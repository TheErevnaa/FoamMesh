"""Bodies left out of the mesh, for the passes made step by step (DP-8331).

A volume control that leaves a body out removes the volume alone: its faces
stay, because a size field may name them, and a run meshes them without
writing them. Step by step the mesh in the model is the one that is counted,
drawn and handed over, so there those faces are neither meshed nor kept.
"""
from __future__ import annotations

from contextlib import contextmanager


def bounds_of(gmsh, volumes) -> set:
    """The faces, curves and points of *volumes*, asked for while they are
    still in the model."""
    found, pairs = set(), [(3, int(tag)) for tag in volumes]
    while pairs:
        pairs = {(int(dim), abs(int(tag))) for dim, tag in
                 gmsh.model.getBoundary(list(pairs), combined=False,
                                        oriented=False)}
        found |= pairs
        pairs = [pair for pair in pairs if pair[0] > 0]
    return found


def loose(gmsh, run) -> list:
    """What only bodies that were left out still have in the model.

    Not a wall shared with a meshed body, nor a sheet inside one, nor what a
    physical group names: a run writes those.
    """
    bounds = getattr(run, 'left_out_bounds', None)
    if not bounds:
        return []
    model = gmsh.model
    kept = {(2, int(tag)) for _dim, volume in model.getEntities(3)
            for dim, tag in model.mesh.getEmbedded(3, volume) if dim == 2}
    found = set()
    for dim in (2, 1, 0):
        for _dim, tag in model.getEntities(dim):
            pair = dim, int(tag)
            if pair not in bounds or pair in kept:
                continue
            above = model.getAdjacencies(*pair)[0]
            if all((dim + 1, int(up)) in found for up in above) \
                    and not len(model.getPhysicalGroupsForEntity(*pair)):
                found.add(pair)
    return sorted(found, reverse=True)


def idle_nodes(gmsh, run) -> int:
    """The nodes those points keep where the shape stands on them."""
    return sum(len(gmsh.model.mesh.getNodes(*pair)[0])
               for pair in loose(gmsh, run) if pair[0] == 0
               and not len(gmsh.model.mesh.getElements(*pair)[1]))


@contextmanager
def left_out(gmsh, run):
    """Take away what a pass left on them (its elements, the triangles as they
    were read, and the points)."""
    try:
        yield
    finally:
        out = loose(gmsh, run)
        if out:
            _empty(gmsh, out)


@contextmanager
def hidden(gmsh, run):
    """Mesh the model without them, in a pass that goes on from curves that
    are meshed when theirs are not. A pass from nothing has them, as a run
    has: MEASURED, the volume had 653 cells without them where the run made
    673."""
    out = loose(gmsh, run)
    bare = {pair for pair in gmsh.model.getEntities(1)
            if not any(map(len, gmsh.model.mesh.getElements(*pair)[1]))
            } if out else set()
    if not any(pair in bare for pair in out if pair[0] == 1) \
            or bare >= set(gmsh.model.getEntities(1)):
        yield
        return
    model, option = gmsh.model, 'Mesh.MeshOnlyVisible'
    only = gmsh.option.getNumber(option)
    unseen = [pair for pair in model.getEntities()
              if not model.getVisibility(*pair)]
    if unseen and not only:
        model.setVisibility(unseen, 1)      # hidden on screen, but meshed
    model.setVisibility(out, 0)
    gmsh.option.setNumber(option, 1)
    try:
        yield
    finally:
        gmsh.option.setNumber(option, only)
        model.setVisibility([pair for pair in out if pair not in unseen], 1)
        if unseen:
            model.setVisibility(unseen, 0)


def _empty(gmsh, out) -> None:
    from session_mesh_v1 import _on_facets, clear_mesh

    facets = _on_facets(gmsh)
    clear_mesh(gmsh, [pair for pair in out if pair[0] or not facets])
    if facets:
        # The shape stands on the nodes of its points (DP-8326).
        for pair in out:
            if pair[0] == 0:
                gmsh.model.mesh.removeElements(*pair, [])
