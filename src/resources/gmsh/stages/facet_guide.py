"""DP-8437. The guiding field of algorithms 9 and 11 for read triangles.

Packing of parallelograms and the quasi-structured quadrangles first mesh the
model, work a field of sizes and directions out of that mesh and delete it.
The shape Gmsh gives read triangles stands on the nodes of its points, which
that frees (as in ``session_mesh_v1.empty_mesh``). MEASURED (Gmsh 4.15.2):
every box read from an STL then never ended, with algorithm 6 on the same
state too; a ball and a cylinder, without a corner, were meshed.

So that first mesh is made here with Gmsh's own settings for it, the field is
worked out on a copy of it, and Gmsh finds it there and makes none itself.
MEASURED against the same shapes as CAD: 1,444 triangles for 1,450 and, with
a size field, 2,026 for 2,034.
"""
from __future__ import annotations

import numpy as np

COPY = 'foammesh guiding copy'
#: Gmsh makes that mesh with three quarters of the size. MEASURED: without it
#: the edges beside a size field of 0.04 were 0.059 long.
FINER = .75


def needed(gmsh) -> bool:
    """Whether surfaces of read triangles are meshed, and all of them can."""
    from round_patches import remeshed_facets
    read = {tag for _dim, tag in gmsh.model.getEntities(2)
            if gmsh.model.getType(2, tag) == 'Discrete surface'}
    return bool(read) and read <= set(remeshed_facets(gmsh))


def make(gmsh) -> None:
    """Leave the guiding field on the model, as its background, and no mesh."""
    from session_mesh_v1 import empty_mesh

    from .threads import mesh
    option, field = gmsh.option, gmsh.model.mesh.field
    algorithm = option.getNumber('Mesh.Algorithm')
    first = {'Mesh.Algorithm': 6, 'Mesh.ElementOrder': 1,
             'Mesh.RecombineAll': 0, 'Mesh.SubdivisionAlgorithm': 0,
             'Mesh.MeshOnlyEmpty': 0, 'Mesh.MeshSizeFactor':
             FINER * option.getNumber('Mesh.MeshSizeFactor'),
             # What it says of its surfaces is not said of the mesh to come.
             'General.Verbosity': 1}
    before = {name: option.getNumber(name) for name in first}
    gmsh.logger.write('Working the guiding field out on a copy of the '
                      'imported triangles')
    try:
        for name, value in first.items():
            option.setNumber(name, value)
        empty_mesh(gmsh)
        mesh(gmsh, 2)
        option.setNumber('Mesh.Algorithm', algorithm)
        view = _on_a_copy(gmsh)
        empty_mesh(gmsh)
    finally:
        for name, value in before.items():
            option.setNumber(name, value)
    guide = field.add('PostView')
    field.setNumber(guide, 'ViewTag', view)
    field.setAsBackgroundMesh(guide)


def _on_a_copy(gmsh) -> int:
    """The view of the guiding field of the mesh there is."""
    from .threads import mesh
    model, main = gmsh.model, gmsh.model.getCurrent()
    parts = []
    for dim in (0, 1, 2):
        for _dim, tag in model.getEntities(dim):
            nodes, places, _ = model.mesh.getNodes(dim, tag)
            edges = [int(t) for _d, t in model.getBoundary(
                [(dim, tag)], combined=False, oriented=False)] if dim else []
            parts.append((dim, tag, edges, nodes, places,
                          _simplices(*model.mesh.getElements(dim, tag))))
    views = set(gmsh.view.getTags())
    model.add(COPY)
    try:
        for dim, tag, edges, *_ in parts:
            model.addDiscreteEntity(dim, tag, sorted(set(edges)))
        for dim, tag, _edges, nodes, places, _cells in parts:
            if len(nodes):
                model.mesh.addNodes(dim, tag, nodes, places)
        for dim, tag, *_, cells in parts:
            if len(cells):
                model.mesh.addElementsByType(tag, {1: 1, 2: 2}[dim], [],
                                             cells)
        mesh(gmsh, 1)
    finally:
        model.remove()
        if model.getCurrent() != main:
            model.setCurrent(main)
    made = [int(tag) for tag in gmsh.view.getTags() if tag not in views]
    if len(made) != 1:
        raise RuntimeError(
            'Gmsh made no guiding field from the imported triangles for this '
            'surface algorithm; choose another Surface algorithm on the '
            'Sizing page')
    return made[0]


def _simplices(types, _tags, nodes) -> np.ndarray:
    """The nodes of the lines or triangles; a quadrangle is two of these."""
    found = [np.zeros(0, dtype=np.uint64)]
    for kind, cells in zip(types, nodes):
        if int(kind) in (1, 2):
            found.append(np.asarray(cells))
        elif int(kind) == 3:
            quads = np.asarray(cells).reshape(-1, 4)
            found.append(quads[:, [0, 1, 2, 0, 2, 3]].ravel())
    return np.concatenate(found).astype(np.uint64)
