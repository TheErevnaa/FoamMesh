"""The places Packing of parallelograms leaves on its surfaces (DP-8554).

A node of a surface has a place in space and one in the parameters of the
surface. MEASURED (Gmsh 4.15.2, a box with a hole): those of this algorithm do
not agree, by up to 1.7 m on a face of 1 m. The triangles are right, and all
Gmsh puts between two nodes by the parameters is not: "all quads" folded 1,483
of 2,382 quadrangles, and the volume was refused ("overlapping facets"); order
2 inverted 823 of 1,448 tetrahedra, and nothing said so.

So the surfaces are made of plain triangles, the parameters are put right, and
what splits or bends the triangles is done after it.

:func:`on_each_surface` (DP-8963) is how FoamMesh's own Gmsh makes them.
"""
from __future__ import annotations

from contextlib import contextmanager

import numpy as np

PACKING, FRONTAL = 9, 6
LATER = {'Mesh.SubdivisionAlgorithm': 0, 'Mesh.ElementOrder': 1}
#: How far the two places of a node may lie apart, of the size of the surface.
APART = 1e-6


@contextmanager
def put_right(gmsh):
    """Round a surface pass."""
    get, put = gmsh.option.getNumber, gmsh.option.setNumber
    if int(get('Mesh.Algorithm') or 0) != PACKING:
        yield
        return
    held = {name: get(name) for name in LATER}
    try:
        for name, value in LATER.items():
            put(name, value)
        with on_each_surface(gmsh):
            yield
        agree(getattr(gmsh, '_t', gmsh))        # no line of the script
    finally:
        for name, value in held.items():
            put(name, value)
    if any(held[name] > value for name, value in LATER.items()):
        # Splits and raises the mesh there is, and makes none.
        getattr(gmsh, '_t', gmsh).model.mesh.generate(0)


@contextmanager
def on_each_surface(gmsh, dim=2):
    """Round a pass of dimension *dim*: Packing of parallelograms as the
    algorithm of every surface, and not of the model, on FoamMesh's own Gmsh
    (DP-8963).

    MEASURED (build revoropt-6): with it as the algorithm of the model Gmsh
    ends every surface pass with ``UntangleTris``, and that untangler ends the
    process with signal 11 on every shape, a square and a ball too (its
    ``untangleGFaceMeanPlane`` has no return; the official wheel gets past
    it). Gmsh does so only where the option of the model says 9. The edges and
    the guiding field are made with that, then the surfaces, each with its
    own. A box, a cylinder, a ball and a box with a hole got as many triangles
    as from the official wheel, and their nodes the right parameters. The
    volume pass of read triangles makes the surfaces again and needs it too.
    """
    from .untangle import _own_build
    raw = getattr(gmsh, '_t', gmsh)              # only the changes are written
    if int(raw.option.getNumber('Mesh.Algorithm') or 0) != PACKING \
            or not _own_build(raw):
        yield
        return
    from . import empty_faces, stretched_faces
    from .threads import _guides, _has_mesh
    made = _has_mesh(raw)
    if not made or int(dim) == 2 and (made > 1 or not _guides(raw)[0]):
        gmsh.model.mesh.generate(1)
    model = str(raw.model.getCurrent())
    given = empty_faces.given(raw)
    but = {*empty_faces._FILLED.get(model, ()),
           *stretched_faces._CHANGED.get(model, ()),
           *(tag for tag, value in given.items() if value not in (0, PACKING))}
    tags = [int(tag) for _dim, tag in raw.model.getEntities(2)
            if tag not in but]
    for tag in tags:
        gmsh.model.mesh.setAlgorithm(2, tag, PACKING)
    gmsh.option.setNumber('Mesh.Algorithm', FRONTAL)
    try:
        yield
    finally:
        gmsh.option.setNumber('Mesh.Algorithm', PACKING)
        there = {int(tag) for _dim, tag in raw.model.getEntities(2)}
        for tag in tags:
            if tag in there:
                gmsh.model.mesh.setAlgorithm(2, tag, given.get(tag, 0))


def agree(gmsh) -> int:
    """How many nodes got the parameters of the place they are at."""
    model, count = gmsh.model, 0
    for dim, tag in model.getEntities(2):
        if model.getType(dim, tag) == 'Discrete surface':
            continue
        nodes, places, own = model.mesh.getNodes(dim, tag)
        if not len(nodes) or len(own) != 2 * len(nodes):
            continue
        places = np.asarray(places, dtype=float).reshape(-1, 3)
        there = np.asarray(model.getValue(dim, tag, own)).reshape(-1, 3)
        size = np.ptp(places, axis=0).max()
        wrong = np.flatnonzero(
            ~(np.linalg.norm(there - places, axis=1) <= APART * size))
        if not len(wrong):
            continue
        right = np.asarray(model.getParametrization(
            dim, tag, places[wrong].ravel())).reshape(-1, 2)
        for at, own in zip(wrong.tolist(), right.tolist()):
            model.mesh.setNode(int(nodes[at]), places[at].tolist(), own)
        count += len(wrong)
    return count
