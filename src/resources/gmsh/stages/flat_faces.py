"""Flat patches without layers stay in their plane (DP-8910).

Gmsh moves each node of a wall along the mean normal of the triangles round
it. On a curved wall those triangles are tilted, and at the edge to a patch
that grows none there is nothing on the other side to level them out: the
layer left the plane of that patch, and the patch, closed from the rims of
the layer, went with it. MEASURED on Gmsh 4.15.2, half a pipe of 0.5 m and
0.1 m across, its inlet, outlet and symmetry faces bare: a stack of 2.9 mm
left the inlet 6.9 mm and the symmetry faces 0.17 mm out of their planes, and
checkMesh found nothing wrong. A wall that meets such a patch at a slant, the
side of a cone, left it as well.

So the layers are grown once and read, and where a node on the edge of a bare
patch left its plane they are grown again along directions given in a view:
those Gmsh took itself, and at such an edge those directions laid into the
plane, with the same thickness square to the wall.
"""
from __future__ import annotations

import math

from quantities import names_text

from .common import MeshFailure

#: Of the size of a patch: how far a node may be off its plane.
OFF = 1e-6
#: A direction laid into the plane is made at most this much longer.
LONGEST = 2.0


def _plane_through(points):
    """``(normal, middle, how far the points are off)``."""
    import numpy as np
    middle = points.mean(axis=0)
    _u, _s, axes = np.linalg.svd(points - middle, full_matrices=False)
    return axes[-1], middle, float(abs((points - middle) @ axes[-1]).max())


def _outline(gmsh, tag):
    """Points of the edges of a face, off its mesh where it has no CAD."""
    import numpy as np
    points = []
    for _dim, curve in gmsh.model.getBoundary(
            [(2, int(tag))], combined=False, oriented=False):
        curve = abs(int(curve))
        try:
            low, high = gmsh.model.getParametrizationBounds(1, curve)
            steps = [low[0] + (high[0] - low[0]) * k / 16 for k in range(17)]
            points.append(gmsh.model.getValue(1, curve, steps))
        except Exception:                    # noqa: BLE001 - discrete curve
            points.append(gmsh.model.mesh.getNodes(1, curve, True, False)[1])
    if gmsh.model.getType(2, int(tag)) == 'Discrete surface':
        points.append(gmsh.model.mesh.getNodes(2, int(tag), True, False)[1])
    flat = np.concatenate(points) if points else np.zeros(0)
    return np.asarray(flat, float).reshape(-1, 3)


def record(run, selected, skipped) -> bool:
    """Read the planes of the bare patches while they are still there.

    True where the layers of the walls beside them may leave those planes: a
    wall that is curved, or meets the patch at a slant.
    """
    gmsh = run.gmsh
    run.bare_planes = planes = {}
    walls = {int(tag): {abs(int(c)) for c in run.surface_curves(tag)}
             for tag in selected}
    flat, leaves = {}, False

    def ends(curves):
        return {abs(int(point)) for curve in curves for _dim, point
                in gmsh.model.getBoundary([(1, curve)], combined=False,
                                          oriented=False)}

    corners = {tag: ends(curves) for tag, curves in walls.items()}
    for tag in skipped:
        points = _outline(gmsh, tag)
        if len(points) < 3:
            continue
        normal, middle, off = _plane_through(points)
        size = float(math.dist(points.min(axis=0), points.max(axis=0)))
        if not run.patch_lies_in_a_plane(
                int(tag), gmsh.model.getBoundingBox(2, int(tag))) \
                or off > 1e-3 * size:
            continue                          # curved: refused by the rebuild
        curves = {abs(int(curve)) for curve in run.surface_curves(tag)}
        points = ends(curves)
        planes[int(tag)] = {
            'normal': normal, 'middle': middle, 'slack': off + OFF * size,
            'least': 1e-9 * size, 'curves': curves, 'points': points}
        for wall, own in walls.items():
            if leaves or not (own & curves or corners[wall] & points):
                continue
            if wall not in flat:
                here = _outline(gmsh, wall)
                level, _at, bent = _plane_through(here)
                flat[wall] = level if bent <= OFF * math.dist(
                    here.min(axis=0), here.max(axis=0)) \
                    and run.patch_lies_in_a_plane(
                        wall, gmsh.model.getBoundingBox(2, wall)) else None
            leaves = flat[wall] is None or abs(flat[wall] @ normal) > OFF
    return leaves


def lean_allowed(run, curve) -> float:
    """The least cosine between a column and the edge it shortens (DP-8955).

    `steer` lays the column into both patches that meet in the edge, so it may
    lean off it as far as that can make up for. MEASURED on half a pipe from an
    STL file with 32 facets round it: the wall is half a facet off square at
    the edge, 0.9988, and the three bare patches were not closed one by one
    but with one face; with 42 facets, 0.9993, they were.
    """
    beside = sum(int(curve) in plane['curves'] for plane in (
        getattr(run, 'bare_planes', None) or {}).values())
    if getattr(run, 'bare_planes_left', False) and beside == 2:
        return 1.0 / LONGEST
    return 1.0 - 1e-3


def _grown(run, pairs):
    """``{wall node: (its place, where the layer took it)}``, or None where
    the top of a layer is not its wall node for node."""
    import numpy as np
    gmsh = run.gmsh
    tags, places, _params = gmsh.model.mesh.getNodes()
    tags = np.asarray(tags, dtype=np.int64)
    if not len(tags):
        return None
    places = np.asarray(places, dtype=float).reshape(-1, 3)
    index = np.zeros(int(tags.max()) + 1, dtype=np.int64)
    index[tags] = np.arange(len(tags))
    low, high = [], []
    for base, top in pairs:
        one, other = (gmsh.model.mesh.getElements(2, abs(int(tag)))[2]
                      for tag in (base, top))
        if [len(block) for block in one] != [len(block) for block in other]:
            return None
        low += [np.asarray(block, dtype=np.int64) for block in one]
        high += [np.asarray(block, dtype=np.int64) for block in other]
    if not low:
        return None
    nodes, first = np.unique(np.concatenate(low), return_index=True)
    return (nodes, places[index[nodes]],
            places[index[np.concatenate(high)[first]]])


def _planes_at(run, nodes):
    """``{position in nodes: planes of the bare patches it lies on}``."""
    import numpy as np
    gmsh, held, seen = run.gmsh, {}, {}
    for tag, plane in run.bare_planes.items():
        for dim, entities in ((1, plane['curves']), (0, plane['points'])):
            for entity in entities:
                if (dim, entity) not in seen:
                    try:
                        seen[dim, entity] = np.asarray(
                            gmsh.model.mesh.getNodes(dim, entity)[0],
                            dtype=np.int64)
                    except Exception:        # noqa: BLE001 - gone with it
                        seen[dim, entity] = np.zeros(0, dtype=np.int64)
                at = np.searchsorted(nodes, seen[dim, entity])
                for place, node in zip(at.tolist(),
                                       seen[dim, entity].tolist()):
                    if place < len(nodes) and nodes[place] == node:
                        held.setdefault(place, {})[tag] = plane
    return held


def _worst(places, tops, held, allowed='slack'):
    """``(how far, patch)`` of the node that left its plane the most, over
    what that patch is allowed, or None."""
    worst = None
    for place, planes in held.items():
        for tag, plane in planes.items():
            off = abs(float((tops[place] - places[place]) @ plane['normal']))
            if off > plane[allowed] and (worst is None or off > worst[0]):
                worst = (off, tag)
    return worst


def _laid_in(step, normals):
    """*step* in every plane of *normals*, as thick square to the wall."""
    import numpy as np
    length = float(np.linalg.norm(step))
    basis, laid = [], np.array(step, float)
    for normal in normals:
        rest = np.array(normal, float)
        for one in basis:
            rest -= (rest @ one) * one
        size = float(np.linalg.norm(rest))
        if size > 1e-3:                       # not a plane it is in already
            basis.append(rest / size)
    for _again in range(2):                   # once more for the rounding
        for one in basis:
            laid -= (laid @ one) * one
    left = float(np.linalg.norm(laid))
    if left < 1e-3 * length or not length:
        return None
    return laid * min(length / left, LONGEST) * (length / left)


def steer(run, again) -> None:
    """Grow the layers again where they left the plane of a bare patch.

    *again* takes the mesh off the layers and makes it anew.
    """
    from layer_scale import direction_data
    calls = getattr(run, 'layer_calls', None) or ()
    if not calls or not getattr(run, 'bare_planes', None):
        return
    given, off = [], None
    for view, total, pairs in calls:
        grown = _grown(run, pairs)
        if grown is None:
            return                            # `check` reads the mesh itself
        nodes, places, tops = grown
        held = _planes_at(run, nodes)
        found = _worst(places, tops, held, 'least')
        off = max(filter(None, (off, found)), default=None,
                  key=lambda item: item[0])
        steps = (tops - places) / total
        for place, planes in held.items():
            laid = _laid_in(steps[place], [
                plane['normal'] for plane in planes.values()])
            if laid is None:
                refuse(run, abs(total), next(iter(planes)))
            steps[place] = laid
        given.append((view, places, steps, [
            block for base, _top in pairs for block
            in _triangles(run.gmsh, base, nodes)]))
    if off is None:
        return
    run.place_layer_views(run.layer_scales_due)
    for view, places, steps, edges in given:
        for kind, count, data in direction_data(places, steps, edges):
            run.gmsh.view.addListData(view, kind, count, data)
    again()
    for _view, _total, pairs in calls:
        grown = _grown(run, pairs)
        if grown is None:
            continue
        nodes, places, tops = grown
        left = _worst(places, tops, _planes_at(run, nodes))
        if left is not None:
            refuse(run, *left)
    run.statistics['layers']['laidIntoBarePatches'] = {
        'wasOff': off[0], 'patch': run.surface_patch_name(off[1])[0]}


def _triangles(gmsh, tag, nodes):
    """The faces of a wall as rows of positions in *nodes*."""
    import numpy as np
    for kind, _tags, corners in zip(*gmsh.model.mesh.getElements(
            2, abs(int(tag)))):
        per = int(gmsh.model.mesh.getElementProperties(kind)[3])
        yield np.searchsorted(nodes, np.asarray(
            corners, dtype=np.int64)).reshape(-1, per)


def refuse_one_face_for(run, tags, names) -> None:
    """Refuse one flat face in the place of patches at an angle.

    MEASURED on half a pipe from an STL file: inlet, outlet and symmetry were
    closed with one face, 0.2 mm off them, and most of the inlet was published
    as symmetry. Since DP-8955 each of those is closed by itself, and this is
    what is left for the shapes that `rebuild_touching_unextruded` cannot.
    """
    planes = [run.bare_planes[tag] for tag in tags
              if tag in (getattr(run, 'bare_planes', None) or {})]
    if any(abs(planes[0]['normal'] @ plane['normal']) < 1 - 1e-6
           for plane in planes[1:]):
        raise MeshFailure(
            f'the patches {names_text(names)} grow no boundary layer and meet '
            'at an angle, and the layer beside them leaves one opening across '
            'all of them. One flat face would have to stand for them, so the '
            'mesh would not be the shape that was drawn. Grow the layer on '
            'them too, use a STEP file of this shape, mesh it with '
            'snappyHexMesh, or turn layers off.')


def refuse(run, off, tag):
    name = run.surface_patch_name(tag)[0]
    raise MeshFailure(
        f'the boundary layer takes {name}, which grows none, {off:.4g} m off '
        'its own surface, so the mesh would not be the shape that was drawn. '
        'Ask for a thinner layer or a smaller cell size, grow the layer on '
        f'{name} too, or turn layers off.')


def check(run) -> None:
    """Refuse a mesh with a flat bare patch that is not in its plane,
    whatever moved it: the faces that stand for the patch are measured."""
    import numpy as np
    worst = None
    for tag, plane in (getattr(run, 'bare_planes', None) or {}).items():
        for face in run.layer_replacements.get(tag) or ():
            try:
                places = np.asarray(run.gmsh.model.mesh.getNodes(
                    2, int(face), True, False)[1], float).reshape(-1, 3)
            except Exception:                # noqa: BLE001 - replaced since
                continue
            if not len(places):
                continue
            off = float(abs((places - plane['middle'])
                            @ plane['normal']).max())
            if off > plane['slack'] and (worst is None or off > worst[0]):
                worst = (off, tag)
    if worst is not None:
        refuse(run, *worst)
