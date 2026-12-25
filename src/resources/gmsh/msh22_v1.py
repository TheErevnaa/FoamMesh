"""Write a Gmsh mesh file again as MSH 2.2 text, which OpenFOAM reads.

``msh22_v1.py job.json`` with ``source``, ``target`` and ``answer``, all paths
of this machine. The answer is a JSON file: ``error`` says why nothing was
written, and ``shared`` names the groups that lost members to another one.
The coordinates are written as they are read.
"""
import json
import sys

#: The volume elements a mesh in OpenFOAM can hold: the tetrahedron, the
#: hexahedron, the prism and the pyramid of first order.
CELLS = (4, 5, 6, 7)


def refusal(gmsh):
    types = gmsh.model.mesh.getElementTypes(3)
    if not len(types):
        return {'error': 'no_cells',
                'surface': bool(len(gmsh.model.mesh.getElementTypes(2)))}
    said = [gmsh.model.mesh.getElementProperties(item)[:3] for item in types]
    high = [(name, int(order)) for name, _dim, order in said if order > 1]
    if high:
        return {'error': 'order', 'kinds': [name for name, _order in high]}
    odd = [name for item, (name, _dim, _order) in zip(types, said)
           if item not in CELLS]
    return {'error': 'kinds', 'kinds': odd} if odd else None


def one_group_each(gmsh, dimension):
    """Leave every entity in one group, the one with the fewest members.

    A file of 2.2 repeats an element for each group it is in, and a cell or a
    face is in a mesh once. Returns the names of the groups that lost any.
    """
    groups = [(tag, gmsh.model.getPhysicalName(dimension, tag),
               [abs(int(item)) for item in
                gmsh.model.getEntitiesForPhysicalGroup(dimension, tag)])
              for _dim, tag in gmsh.model.getPhysicalGroups(dimension)]
    taken, shared = set(), []
    for tag, name, members in sorted(groups, key=lambda item: len(item[2])):
        left = [item for item in members if item not in taken]
        taken.update(left)
        if len(left) == len(members):
            continue
        shared.append(name or str(tag))
        gmsh.model.removePhysicalGroups([(dimension, tag)])
        if left:
            gmsh.model.addPhysicalGroup(dimension, left, tag, name)
    return taken, shared


def convert(job):
    try:
        import gmsh
    except ImportError as error:
        return {'error': 'no_gmsh', 'message': str(error)}
    # The options of the person's own Gmsh could scale or thin the mesh.
    gmsh.initialize(readConfigFiles=False)
    try:
        gmsh.model.add('mesh')
        gmsh.merge(job['source'])
        refused = refusal(gmsh)
        if refused:
            return refused
        _surfaces, shared = one_group_each(gmsh, 2)
        taken, more = one_group_each(gmsh, 3)
        # Gmsh writes only what is in a group as soon as there is one.
        rest = [tag for _dim, tag in gmsh.model.getEntities(3)
                if tag not in taken
                and len(gmsh.model.mesh.getElementTypes(3, tag))]
        if rest and gmsh.model.getPhysicalGroups():
            gmsh.model.addPhysicalGroup(3, rest)
        gmsh.option.setNumber('Mesh.MshFileVersion', 2.2)
        gmsh.option.setNumber('Mesh.Binary', 0)
        gmsh.write(job['target'])
        return {'shared': shared + more}
    except Exception as error:  # noqa: BLE001 - Gmsh raises only this
        return {'error': 'gmsh', 'message': str(error)}
    finally:
        gmsh.finalize()


if __name__ == '__main__':
    with open(sys.argv[1], encoding='utf-8') as text:
        JOB = json.load(text)
    ANSWER = convert(JOB)
    with open(JOB['answer'], 'w', encoding='utf-8') as text:
        json.dump(ANSWER, text)
    sys.exit(1 if 'error' in ANSWER else 0)
