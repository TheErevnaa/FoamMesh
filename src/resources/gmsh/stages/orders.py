"""Which cells Gmsh can raise to which element order, and measure (DP-4115).

MEASURED (Gmsh 4.15.2, boxes of tetrahedra, prisms, hexahedra and pyramids at
the orders 1 to 10, complete and incomplete):

* triangles, quadrangles and tetrahedra take every order;
* hexahedra and pyramids take the orders up to 9. ``setOrder(10)`` made
  hexahedra Gmsh can then neither list nor write, and stopped half-way on
  pyramids;
* prisms take the orders up to 9 as well, but Gmsh has no shape functions for
  them above order 2: ``setOrder`` makes them and they are written,
  ``generate`` ends the process, and measuring them is an error;
* incomplete pyramids above order 2 and incomplete hexahedra above order 3 are
  made and written, and measuring them ends the process;
* the Jacobian determinant of hexahedra and pyramids is prepared once for each
  type: 1.5 s at order 4, 10 s at order 5 and minutes above.
"""
from __future__ import annotations

from .common import LayerPlanRefusal

HIGHEST = 9
#: Element type -> (nodes, order) of the prisms ``getElementProperties`` does
#: not know: the complete ones, then the incomplete ones.
PRISMS = {90: (40, 3), 91: (75, 4), 106: (126, 5), 107: (196, 6),
          108: (288, 7), 109: (405, 8), 110: (550, 9),
          111: (24, 3), 112: (33, 4), 113: (42, 5), 114: (51, 6),
          115: (60, 7), 116: (69, 8), 117: (78, 9)}
#: The flat four-node cell Hex-dominant puts between a quadrangle and two
#: triangles; ``getElementProperties`` ends with an error on it (DP-8584).
TRIHEDRON = 140
#: The incomplete pyramids of the orders 3 to 9.
BARE_PYRAMIDS = frozenset(range(125, 132))
#: The incomplete hexahedra of the orders 4 to 9 (DP-8290).
BARE_HEXAHEDRA = frozenset(range(100, 106))
#: The complete hexahedra and pyramids of the orders 5 to 9.
SLOW_JACOBIAN = frozenset({*range(94, 99), *range(120, 125)})
FAMILIES = {
    'prisms': frozenset({6, 13, 18, *PRISMS}),
    'hexahedra': frozenset({5, 12, 17, *range(92, 106)}),
    'pyramids': frozenset({7, 14, 19, *range(118, 132)}),
}


class OrderRefusal(LayerPlanRefusal):
    """No thinner layer and no other try answers it."""


def _held(gmsh) -> dict:
    """Family -> cells of it in the model, tetrahedra left out."""
    held: dict = {}
    types, tags, _nodes = gmsh.model.mesh.getElements(3)
    for etype, cells in zip(types, tags):
        for family, codes in FAMILIES.items():
            if int(etype) in codes and len(cells):
                held[family] = held.get(family, 0) + len(cells)
    return held


def refuse(gmsh, order, passing=False) -> None:
    """Refuse *order* for the cells the model holds, before Gmsh is asked.

    *passing*: for a pass of the mesher, which also ends on prisms.
    """
    order = int(order or 1)
    if order <= (2 if passing else HIGHEST):
        return
    held = _held(gmsh)
    if order > HIGHEST and held:
        raise OrderRefusal(
            f'Gmsh cannot make {" and ".join(held)} of order {order}, and '
            f'this mesh holds {sum(held.values()):,} of them. Choose order '
            f'{HIGHEST} or lower.')
    if passing and held.get('prisms'):
        raise OrderRefusal(
            f'Gmsh cannot mesh to order {order} with prisms, and this mesh '
            f'holds {held["prisms"]:,} of them, from boundary layers or a '
            'swept or structured volume. Choose element order 1 or 2.')


#: What a pass of dimension 0 would do once more to the finished mesh.
_DONE = ('Mesh.Optimize', 'Mesh.OptimizeNetgen', 'Mesh.SubdivisionAlgorithm')


def finish(gmsh, order) -> None:
    """Raise the first-order volume mesh just made to *order*, as the pass
    that made it would have.

    MEASURED: a pass of dimension 0 meshes nothing and raises the order; the
    nodes and qualities were those of the one pass, also with a high-order
    optimisation, a subdivision or the Netgen optimiser asked for.
    """
    refuse(gmsh, order, passing=True)
    get, put = gmsh.option.getNumber, gmsh.option.setNumber
    held = {name: get(name) for name in _DONE}
    try:
        for name in held:
            put(name, 0)
        gmsh.model.mesh.generate(0)
    finally:
        for name, value in held.items():
            put(name, value)


def unmeasured(types) -> str:
    """Why cells of the element *types* cannot be measured ('' when all can).
    """
    codes = {int(etype) for etype in types}
    names = [name for name, kinds in (
        ('prisms above order 2', set(PRISMS)),
        ('incomplete pyramids above order 2', BARE_PYRAMIDS),
        ('incomplete hexahedra above order 3', BARE_HEXAHEDRA))
        if codes & kinds]
    if not names:
        return ''
    return (f'the quality of the volume cells is not shown: Gmsh cannot '
            f'measure {" and ".join(names)}. The mesh itself is complete')


def prepare(gmsh) -> None:
    """Let a session go on with the cells Gmsh makes and cannot describe."""
    mesh = gmsh.model.mesh
    described, graded = mesh.getElementProperties, mesh.getElementQualities

    def properties(elementType):
        try:
            return described(elementType)
        except Exception:                                    # noqa: BLE001
            if int(elementType) == TRIHEDRON:
                return 'Trihedron', 3, 1, 4, [], 4
            if int(elementType) not in PRISMS:
                raise
        nodes, order = PRISMS[int(elementType)]
        return f'Prism {nodes}', 3, order, nodes, [], 6

    def qualities(elementTags, *args, **kwargs):
        why = unmeasured(mesh.getElementTypes(3))
        if why and len(elementTags) and mesh.getElement(
                elementTags[0])[2] == 3:
            raise RuntimeError(why)
        return graded(elementTags, *args, **kwargs)

    mesh.getElementProperties = properties
    mesh.getElementQualities = qualities
