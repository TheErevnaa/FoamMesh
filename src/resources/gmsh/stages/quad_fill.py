"""A volume pass on quadrangles that fills the inside of a body (DP-8450).

Gmsh's Delaunay takes the size at a node of the surface from the sides of the
triangles there, and reads no quadrangle. A node with none got the longest side
of the first tetrahedra, which go from wall to wall: they looked small enough,
and where that held for every one of them the inside was not filled at all, and
nothing said. MEASURED (4.15.2, 20 sizes each, cells of 8 to 15 sizes): 9 of 20
boxes, 18 of 20 boxes with a hole, 13 of 20 models of two bodies, none with
triangles; whatever ``Mesh.OptimizePyramids``, the optimisers and the threads,
in one pass from nothing as step by step. ``Mesh.MeshSizeExtendFromBoundary``
2 fills them, with five times the cells.

Gmsh reads the triangles of the whole model. So during the pass each quadrangle
lies, as two triangles, on a surface that bounds nothing.
"""
from __future__ import annotations

from contextlib import contextmanager

import numpy as np

from .pyramid_tips import QUADS

ONLY_VISIBLE = 'Mesh.MeshOnlyVisible'
DISCRETE = 'Discrete surface'
#: The side of the face of :func:`_counted`, of the longest side of the model.
SMALL = 1e-3


def fill(gmsh, dim=3) -> None:
    """``gmsh.model.mesh.generate(3)`` where the surfaces hold quadrangles or
    get them in this pass."""
    quiet = getattr(gmsh, '_t', gmsh)       # no line of the session's script
    with _counted(quiet):
        _surfaces_first(quiet, dim)
        with _halves(quiet):
            gmsh.model.mesh.generate(int(dim))


def _surfaces_first(gmsh, dim) -> None:
    """All a volume pass does before the volumes.

    Gmsh makes the surfaces again in it when it does not count every one of
    them as meshed: where a body was left out, for one. Gmsh ends (signal 11)
    on triangles whose nodes are gone, so that has to be over before.
    """
    model, option = gmsh.model, gmsh.option
    only = option.getNumber(ONLY_VISIBLE)
    seen = {pair: model.getVisibility(*pair) for pair in model.getEntities()}
    volumes = [pair for pair in seen if pair[0] == 3]
    unseen = [] if only else [pair for pair, value in seen.items()
                              if pair[0] < 3 and not value]
    if unseen:
        model.setVisibility(unseen, 1)      # hidden on screen, but meshed
    model.setVisibility(volumes, 0)
    option.setNumber(ONLY_VISIBLE, 1)

    def back():
        option.setNumber(ONLY_VISIBLE, only)
        model.setVisibility([pair for pair in volumes if seen[pair]], 1)
        if unseen:
            model.setVisibility(unseen, 0)

    with _then(back):
        model.mesh.generate(int(dim))


@contextmanager
def _then(back):
    """*back* after the block; a session that ended in it answers nothing more
    and must not put its own reason in the place of the first."""
    try:
        yield
    except BaseException:
        try:
            back()
        except Exception:                                    # noqa: BLE001
            pass
        raise
    back()


@contextmanager
def _halves(gmsh):
    model, mesh, halves = gmsh.model, gmsh.model.mesh, []
    for kind in sorted(set(map(int, mesh.getElementTypes(2))) & QUADS):
        count = int(mesh.getElementProperties(kind)[3])
        halves.append(np.asarray(mesh.getElementsByType(kind)[1]).reshape(
            -1, count)[:, (0, 1, 2, 0, 2, 3)].ravel())
    if not halves:
        yield
        return
    surface = model.addDiscreteEntity(2)

    def back():
        mesh.clear([(2, surface)])
        model.removeEntities([(2, surface)])

    with _then(back):
        mesh.addElementsByType(surface, 2, [], np.concatenate(halves))
        yield


@contextmanager
def _counted(gmsh):
    """Have Gmsh keep the surfaces of a model that has read ones alone.

    It never counts those as meshed, and makes them again in every volume
    pass. With one small face of another kind among them, meshed with them, it
    counts them all.
    """
    model, faces = gmsh.model, gmsh.model.getEntities(2)
    if not faces or any(model.getType(*face) != DISCRETE for face in faces):
        yield
        return
    with _beside(gmsh) as (small, (x, y, z), side):
        small.append((2, model.occ.addRectangle(x, y, z, side, side)))
        model.occ.synchronize()
        for _dim, edge in model.getBoundary(small, oriented=False):
            model.mesh.setTransfiniteCurve(edge, 2)
        model.mesh.setTransfiniteSurface(small[0][1])
        yield


@contextmanager
def surfaces_as_made(gmsh):
    """Round a volume pass on read surfaces that were split into quadrangles
    (DP-8530).

    Gmsh makes read surfaces again in every volume pass and splits none in it.
    MEASURED (4.15.2, a box, a hole, two bodies, an outer domain, a ball): the
    5,742 quadrangles of 2D were 1,916 triangles after 3D. In a model that has
    a cell of a body that was not read it makes no surface at all, whatever
    that body is; so there is a small one with one cell during the pass.
    """
    gmsh = getattr(gmsh, '_t', gmsh)            # no line of the script
    model = gmsh.model
    with _beside(gmsh) as (small, (x, y, z), side):
        small.append((3, model.occ.addBox(x, y, z, side, side, side)))
        model.occ.synchronize()
        first = int(model.mesh.getMaxNodeTag()) + 1
        nodes = list(range(first, first + 4))
        model.mesh.addNodes(3, small[0][1], nodes, [
            x, y, z, x + side, y, z, x, y + side, z, x, y, z + side])
        model.mesh.addElementsByType(small[0][1], 4, [], nodes)
        yield


@contextmanager
def _beside(gmsh):
    """``(list, place, size)`` for a small shape; what the block puts in the
    list is gone after it."""
    model, occ = gmsh.model, gmsh.model.occ
    tops = [occ.getMaxTag(dim) for dim in range(4)]
    x, y, z, *far = model.getBoundingBox(-1, -1)
    side = SMALL * max(b - a for a, b in zip((x, y, z), far))
    small = []

    def back():
        if small:
            model.mesh.clear(small)
            model.removeEntities(small, True)
            occ.remove(small, True)
            occ.synchronize()
        for dim, top in enumerate(tops):
            occ.setMaxTag(dim, top)

    with _then(back):
        for dim, top in enumerate(tops):
            occ.setMaxTag(dim, max(
                [top, *(tag for _dim, tag in model.getEntities(dim))]))
        yield small, (x, y, z), side
