"""``UntangleMeshGeometry`` on FoamMesh's own Gmsh (DP-8106).

MEASURED (Gmsh 4.15.2, build revoropt-6): the method ends the process with
signal 11 as soon as the model has a meshed flat face (a box, a cylinder); a
sphere and a torus are done as the official wheel does them. Gmsh ignores the
entities it is given here. In a copy of the mesh without the CAD no face is
flat to Gmsh, so there it untangles the volumes and leaves the surfaces, and
the nodes of the volumes are brought back.
"""
from __future__ import annotations

METHOD = 'UntangleMeshGeometry'
#: The build option only FoamMesh's own build has. DP-8336: asked for an
#: option it does not know, Gmsh runs no optimiser until its next mesh pass,
#: so the official wheel did not untangle.
OWN_BUILD = 'Revoropt'
COPY = 'foammesh-untangle'


def _own_build(gmsh) -> bool:
    try:
        return OWN_BUILD in str(
            gmsh.option.getString('General.BuildOptions')).split()
    except Exception:                                        # noqa: BLE001
        return False


def flat_faces(gmsh) -> list:
    """The meshed faces the untangler of the own build ends on."""
    if getattr(gmsh.model, 'getType', None) is None:
        return []
    return [tag for dim, tag in gmsh.model.getEntities(2)
            if gmsh.model.getType(dim, tag) == 'Plane'
            and any(len(tags) for tags in
                    gmsh.model.mesh.getElements(dim, tag)[1])]


def _read(gmsh) -> list:
    """Every entity with its boundary, own nodes and elements."""
    rows = []
    for dim, tag in gmsh.model.getEntities():
        bound = [t for _d, t in gmsh.model.getBoundary(
            [(dim, tag)], combined=False, oriented=True)] if dim else []
        nodes, points, _p = gmsh.model.mesh.getNodes(
            dim, tag, returnParametricCoord=False)
        rows.append((dim, tag, bound, nodes, points,
                     gmsh.model.mesh.getElements(dim, tag)))
    return rows


def refuse_prisms(gmsh) -> None:
    """DP-8234. The untangler of Gmsh stops at the first prism with "prism
    not supported yet, abort", which says nothing of what to do."""
    if any(len(tags) and str(gmsh.model.mesh.getElementProperties(kind)[0])
           .startswith('Prism')
           for kind, tags in zip(*gmsh.model.mesh.getElements(3)[:2])):
        raise RuntimeError(
            'Gmsh cannot untangle a mesh with prisms, such as boundary '
            'layers; the mesh is unchanged. Use another optimiser, or '
            'generate the mesh without layers')


def optimize(gmsh, call):
    """*call* the untangler, on a copy without the CAD where it needs one."""
    refuse_prisms(gmsh)
    if not (_own_build(gmsh) and flat_faces(gmsh)):
        return call()
    if not any(len(tags) for tags in gmsh.model.mesh.getElements(3)[1]):
        raise RuntimeError(
            "FoamMesh's Gmsh untangles volumes only when the model has a "
            'flat face; generate the volume mesh first')
    rows, home = _read(gmsh), gmsh.model.getCurrent()
    gmsh.model.add(COPY)
    try:
        for dim, tag, bound, _n, _p, _e in rows:
            gmsh.model.addDiscreteEntity(dim, tag, bound)
        for dim, tag, _b, nodes, points, _e in rows:
            if len(nodes):
                gmsh.model.mesh.addNodes(dim, tag, nodes, points)
        for dim, tag, _b, _n, _p, (kinds, tags, ends) in rows:
            if len(kinds):
                gmsh.model.mesh.addElements(dim, tag, kinds, tags, ends)
        answer = call()
        moved = [gmsh.model.mesh.getNodes(dim, tag,
                                          returnParametricCoord=False)[:2]
                 for dim, tag, *_rest in rows if dim == 3]
    finally:
        gmsh.model.setCurrent(COPY)
        gmsh.model.remove()
        gmsh.model.setCurrent(home)
    was = {}
    for dim, _t, _b, nodes, points, _e in rows:
        if dim == 3:
            was.update(zip(map(int, nodes), points.reshape(-1, 3).tolist()))
    for nodes, points in moved:
        for node, point in zip(map(int, nodes), points.reshape(-1, 3).tolist()):
            if was.get(node) != point:
                gmsh.model.mesh.setNode(node, point, [])
    return answer
