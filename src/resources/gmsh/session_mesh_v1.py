"""Session operations for the mesh area (Plan 48 seam, owner GM7).

A mixin of ``session_v1.Session``. ``dispatch()`` finds a public method by
name (``session.<name>``), so a method added here is reachable as the
operation ``session.<name>`` with no other change. The mixin must not import
``session_v1``: it is mixed into ``Session``, and uses ``self.gmsh`` (the
recording wrapper) and ``self.raw`` (the bare module) from it.

Plan 48 GM7 adds the mesh actions the Mesh module has beyond Generate:

* ``regularize``: the High-order tools window's second step (optimise,
  elastic analogy, fast curving) with the parameters Gmsh 4.15.2's API can
  carry.
* ``remove_elements`` / ``delete_entity_mesh``: Mesh > Delete, by element
  tags and by entities. Reverse is Gmsh's own ``mesh.reverseElements`` and
  ``mesh.reverse``, called straight from the planner; the module functions
  ``reverse_elements`` / ``reverse_entities`` are for batch jobs.
* ``reclassify_subset``: Mesh > Reclassify 2D. With no subset and no edge
  taken out it is ``classifySurfaces``; with a subset, a threshold angle and
  deletable edges the patches are built here. ``reclassify_edges`` is the
  preview.
* ``quad_layout``: Mesh > Experimental > Compute quad layout, run in a child
  process because Gmsh 4.15.2 aborts or segfaults inside it.
* ``list_mesh_elements`` / ``get_mesh_order``: reads that feed the pickers.

The functions are module level so ``runner_parts/mesh.py`` plays the same
actions in a batch job (``intent['meshActions']``).

MEASURED on Gmsh 4.15.2 (``tests/plan48/gm7``):

* ``mesh.clear`` on an entity that bounds a meshed higher entity does not
  raise and removes nothing; ``mesh.removeElements(dim, tag, [])`` removes
  every element of the entity. Native Delete does the same.
* ``Mesh.HighOrder*`` are read by ``optimize("HighOrder")`` and the Fast
  curving. The strategy, the weight on node displacement, the distance
  factor and the three patch-adaptation values of the native window are
  options only in FoamMesh's Gmsh build (G15 patch); the stock wheel refuses
  them.
* ``mesh.createTopology`` loops for ever when the old surface is removed
  while it still owns the nodes (DP-4256, G15). ``mesh.reclassifyNodes``
  before ``removeEntities`` hands the nodes to the new patches, and
  ``createTopology`` then returns in milliseconds and makes the curves.
  ``reclassifyNodes`` after the removal crashes Gmsh.
* ``computeCrossField`` needs the Jacobi preconditioner (PETSc's ILU
  aborts) and then lays out flat models only; on a curved one Gmsh
  segfaults or stops in ``CutMesh`` (DP-4255).

Nothing here imports FoamMesh: this file runs inside the Gmsh process.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

import numpy as np

try:
    from quantities import names_text
    from round_patches import keep_borders
except ImportError:         # this file is also loaded alone, by its path
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from quantities import names_text
    from round_patches import keep_borders

#: The native High-order tools window (``highOrderToolsWindow.cpp``): the
#: ranges of its fields, and which fields each algorithm leaves active
#: (``chooseopti_cb``). ``None`` as the method means the API has no call.
HIGH_ORDER_RANGES = {
    'Mesh.HighOrderThresholdMin': (0.0, 1.0),
    'Mesh.HighOrderThresholdMax': (1.0, 10.0),
    'Mesh.HighOrderNumLayers': (1, 250),
    'Mesh.HighOrderIterMax': (1, 10000),
    'Mesh.HighOrderPassMax': (1, 100),
    'Mesh.HighOrderFixBoundaryNodes': (0, 1),
    'Mesh.HighOrderStrategy': (0, 2),
    'Mesh.HighOrderDistanceFactor': (1, 20000),
    'Mesh.HighOrderMaxAdaptBlob': (1, 100),
    'Mesh.HighOrderAdaptBlobLayerFactor': (1, 100),
    'Mesh.HighOrderAdaptBlobDistFactor': (1, 100),
}
#: The six patch fields of the window: options of FoamMesh's Gmsh build only
#: (Plan 48 G15 patch, DP-5707). The stock wheel has none of them.
HIGH_ORDER_PATCH_OPTIONS = (
    'Mesh.HighOrderStrategy', 'Mesh.HighOrderWeight',
    'Mesh.HighOrderDistanceFactor', 'Mesh.HighOrderMaxAdaptBlob',
    'Mesh.HighOrderAdaptBlobLayerFactor', 'Mesh.HighOrderAdaptBlobDistFactor')
REGULARIZE_ALGORITHMS = {
    'optimization': ('HighOrder', (
        'Mesh.HighOrderThresholdMin', 'Mesh.HighOrderThresholdMax',
        'Mesh.HighOrderNumLayers', 'Mesh.HighOrderFixBoundaryNodes',
        'Mesh.HighOrderIterMax', 'Mesh.HighOrderPassMax',
        'Mesh.HighOrderPrimSurfMesh', 'Mesh.HighOrderDistCAD')
        + HIGH_ORDER_PATCH_OPTIONS),
    'elastic': ('HighOrderElastic', ()),
    'fast_curving': ('HighOrderFastCurving', ('Mesh.HighOrderNumLayers',
                                              'Mesh.HighOrderCurveOuterBL')),
    # DP-4257: the window's Fast curving with the thickness switch; FoamMesh's
    # own build reads Mesh.HighOrderFastCurvingNewAlgo for it
    # (gmsh-4.15.2-bl-curving.patch).
    'bl_curving': ('HighOrderFastCurving', ('Mesh.HighOrderNumLayers',
                                            'Mesh.HighOrderCurveOuterBL')),
}
#: The switch each fast-curving algorithm sets, as the window's cases 2 and 3.
THICKNESS_OPTION = 'Mesh.HighOrderFastCurvingNewAlgo'
THICKNESS = {'fast_curving': 0.0, 'bl_curving': 1.0}
#: What the native window sets and FoamMesh's Gmsh build cannot be told.
UNREACHABLE: dict = {}


def has_option(gmsh, name) -> bool:
    """Whether this Gmsh knows *name* (a feature test, not a version test:
    an unknown option raises)."""
    try:
        gmsh.option.getNumber(name)
    except Exception:                                    # noqa: BLE001
        return False
    return True

#: Primary (corner) nodes of the surface element types of ``getElements``.
_CORNERS = {2: 3, 3: 4, 9: 3, 10: 4, 16: 4, 20: 3, 21: 3, 22: 3, 23: 3,
            24: 3, 25: 3, 26: 3, 36: 4, 37: 4, 42: 3, 43: 3, 44: 4, 45: 4,
            46: 4, 47: 4, 52: 3, 53: 3}


class MeshActionError(ValueError):
    """An action the model cannot take, with the reason."""


def _pairs(entities):
    return [(int(d), int(t)) for d, t in (entities or [])]


def _ints(tags):
    return [int(t) for t in (tags or [])]


# -- partitions ------------------------------------------------------------- #

def is_ghost(gmsh, dim, tag) -> bool:
    """DP-7817. Whether the entity holds the ghost copies of a partition."""
    read = getattr(gmsh.model, 'getType', None)
    return read is not None and str(read(int(dim), int(tag))).startswith(
        'Ghost')


def _parents(gmsh) -> dict:
    """``{partition entity: the entity it is a part of}``, of one dimension."""
    found = {}
    for dim, tag in gmsh.model.getEntities():
        above, parent = gmsh.model.getParent(dim, tag)
        if int(above) == int(dim) and int(parent) > 0:
            found[(int(dim), int(tag))] = int(parent)
    return found


def keeping_groups(gmsh, change):
    """Run *change*, a partition call, and keep every physical group.

    DP-7811. MEASURED (4.15.2): a second ``partition`` and ``unpartition``
    drop the group of a volume that has one, and the writers then leave its
    cells out of every file.
    """
    parents = _parents(gmsh)
    kept = []
    for dim, group in gmsh.model.getPhysicalGroups():
        members = [int(tag) for tag in
                   gmsh.model.getEntitiesForPhysicalGroup(dim, group)]
        kept.append((int(dim), int(group),
                     gmsh.model.getPhysicalName(dim, group),
                     {parents.get((int(dim), abs(tag)), abs(tag))
                      for tag in members}))
    answer = change()
    parents = _parents(gmsh)
    present = {(int(dim), int(tag)) for dim, tag in gmsh.model.getEntities()}
    groups = {(int(dim), int(tag)) for dim, tag
              in gmsh.model.getPhysicalGroups()}
    for dim, group, name, own in kept:
        members = sorted({tag for tag in own if (dim, tag) in present}
                         | {tag for (of, tag), parent in parents.items()
                            if of == dim and parent in own})
        if members and (dim, group) not in groups:
            # MEASURED: a model of the built-in kernel still lists the group
            # in the kernel, and refuses the number as taken.
            gmsh.model.removePhysicalGroups([(dim, group)])
            gmsh.model.addPhysicalGroup(dim, members, group, name)
    return answer


# -- order and quality ------------------------------------------------------ #

def mesh_order(gmsh) -> int:
    """Highest element order in the model (1 when it has no mesh)."""
    order = 1
    for dim, tag in gmsh.model.getEntities():
        for etype in gmsh.model.mesh.getElements(dim, tag)[0]:
            order = max(order, int(
                gmsh.model.mesh.getElementProperties(int(etype))[2]))
    return order


def _orders(gmsh) -> set:
    """The orders of the elements in the model, its points left out."""
    found = (gmsh.model.mesh.getElementProperties(int(etype))
             for etype in gmsh.model.mesh.getElementTypes())
    return {int(row[2]) for row in found if int(row[1])}


def optimize_in_order(gmsh, optimise):
    """DP-8018. *optimise* the mesh and leave it of the order it had.

    MEASURED (Gmsh 4.15.2, the duct of the examples at order 2): the Netgen
    optimiser makes the tetrahedra first order again and leaves the surfaces
    at order 2, so the middle nodes of the walls belong to no cell. The run
    raises the order after its passes (``GmshRun.raise_element_order``).
    """
    before = max(_orders(gmsh), default=1)
    answer = optimise()
    if before > 1 and min(_orders(gmsh), default=before) < before:
        gmsh.model.mesh.setOrder(before)
        from stages.bent_cells import unfold
        said = unfold(gmsh)                                 # DP-8555
        if said and not (answer or {}).get('note'):
            return {**(answer or {}), 'note': said}
    return answer


def refuse_endless_elastic(gmsh, method) -> None:
    """DP-7730. The elastic smoother on a volume mesh above order 2."""
    if method == 'HighOrderElastic' and any(
            len(tags) for tags in gmsh.model.mesh.getElements(3)[1]):
        from stages.threads import refuse_endless_smoothing
        refuse_endless_smoothing(mesh_order(gmsh))


def _volume_quality(gmsh, measure='minSICN'):
    """(worst, inverted) over the highest meshed dimension."""
    for dim in (3, 2):
        tags = []
        for d, t in gmsh.model.getEntities(dim):
            tags += [int(x) for group in gmsh.model.mesh.getElements(d, t)[1]
                     for x in group]
        if tags:
            values = list(gmsh.model.mesh.getElementQualities(tags, measure))
            return {'dim': dim, 'elements': len(tags),
                    'worst': min(values),
                    'inverted': sum(1 for v in values if v <= 0.0)}
    return {'dim': 0, 'elements': 0, 'worst': None, 'inverted': 0}


# -- regularize ------------------------------------------------------------- #

def regularize(gmsh, algorithm='optimization', options=None, force=False,
               niter=1, entities=None) -> dict:
    """High-order tools, step 2: regularise the high-order elements."""
    if algorithm not in REGULARIZE_ALGORITHMS:
        raise MeshActionError(
            f'"{algorithm}" is not a regularisation; they are '
            + ', '.join(REGULARIZE_ALGORITHMS))
    method, allowed = REGULARIZE_ALGORITHMS[algorithm]
    if algorithm == 'bl_curving' and not has_option(
            gmsh, HIGH_ORDER_PATCH_OPTIONS[0]):
        raise MeshActionError(
            'Boundary layer curving (experimental) is Fast curving with the '
            "thickness switch, which only FoamMesh's own Gmsh build reads "
            "(Set up FoamMesh's Gmsh); the stock 4.15.2 wheel declares "
            'Mesh.HighOrderFastCurvingNewAlgo and never reads it; use Fast '
            'curving')
    options = dict(options or {})
    for name in options:
        if name not in allowed:
            raise MeshActionError(
                f'{name} is not used by this algorithm; it takes '
                + (', '.join(allowed) or 'no parameters'))
    if mesh_order(gmsh) < 2:
        raise MeshActionError(
            'there are no high-order elements to regularise; set the '
            'element order to 2 or more first')
    refuse_endless_elastic(gmsh, method)
    missing = [n for n in options if n in HIGH_ORDER_PATCH_OPTIONS
               and not has_option(gmsh, n)]
    if missing:
        raise MeshActionError(
            ', '.join(missing) + (' is' if len(missing) == 1 else ' are')
            + ' not an option of this Gmsh: the six patch fields of the '
            "High-order tools window need FoamMesh's own Gmsh build (Set up "
            "FoamMesh's Gmsh); the stock wheel runs with the window's "
            'defaults')
    from stages.threads import forget_errors
    forget_errors(gmsh)                                     # DP-8336
    before = _volume_quality(gmsh)
    for name, value in options.items():
        gmsh.option.setNumber(name, float(value))
    # DP-5707: the API runs with General.AbortOnError 2, so the first patch
    # that misses its critical value throws and ends the whole optimisation;
    # the native window (interactive) goes on, grows the failed patch
    # (MaxAdaptBlob, AdaptBlobLayerFactor, AdaptBlobDistFactor) and tries the
    # next ones. Run it as the window does and report what Gmsh said.
    abort = gmsh.option.getNumber('General.AbortOnError')
    last = _last_error(gmsh)
    gmsh.option.setNumber('General.AbortOnError', 0)
    thickness = None
    if algorithm in THICKNESS:
        thickness = gmsh.option.getNumber(THICKNESS_OPTION)
        gmsh.option.setNumber(THICKNESS_OPTION, THICKNESS[algorithm])
    try:
        gmsh.model.mesh.optimize(method, bool(force), int(niter),
                                 _pairs(entities))
    finally:
        gmsh.option.setNumber('General.AbortOnError', abort)
        if thickness is not None:
            gmsh.option.setNumber(THICKNESS_OPTION, thickness)
    error = _last_error(gmsh)
    result = {'algorithm': algorithm, 'method': method,
              'options': {k: float(v) for k, v in options.items()},
              'before': before, 'after': _volume_quality(gmsh),
              'order': mesh_order(gmsh)}
    if error and error != last:
        result['gmsh_error'] = error
    return result


def _last_error(gmsh) -> str:
    try:
        return str(gmsh.logger.getLastError() or '')
    except Exception:                                    # noqa: BLE001
        return ''


# -- elements: list, reverse, delete ---------------------------------------- #

def _entity_of(gmsh, tag):
    try:
        etype, _nodes, dim, entity = gmsh.model.mesh.getElement(int(tag))
    except Exception:                                    # noqa: BLE001
        return None
    return int(dim), int(entity)


def group_elements(gmsh, tags):
    """``{(dim, entity): [tag]}`` and the tags no element carries."""
    groups: dict = {}
    missing = []
    for tag in _ints(tags):
        key = _entity_of(gmsh, tag)
        if key is None:
            missing.append(tag)
            continue
        groups.setdefault(key, []).append(tag)
    return groups, missing


def list_mesh_elements(gmsh, entities=None, dim=None, below=None,
                       measure='minSICN', limit=100000) -> dict:
    """Element tags of *entities* (or of dimension *dim*), optionally only
    those whose *measure* is below *below*: the picker's source of tags."""
    if entities:
        wanted = _pairs(entities)
    else:
        wanted = [(d, t) for d, t in gmsh.model.getEntities(
            -1 if dim is None else int(dim))]
    tags: list = []
    where: dict = {}
    for d, t in wanted:
        for group in gmsh.model.mesh.getElements(d, t)[1]:
            for tag in group:
                tags.append(int(tag))
                where[int(tag)] = [d, t]
    if below is not None and tags:
        values = list(gmsh.model.mesh.getElementQualities(tags, measure))
        tags = [t for t, v in zip(tags, values) if v < float(below)]
    cut = tags[:int(limit)]
    return {'elements': cut, 'count': len(tags), 'truncated': len(tags)
            > len(cut), 'entities': {str(k): where[k] for k in cut[:2000]}}


def reverse_elements(gmsh, tags) -> dict:
    tags = _ints(tags)
    if not tags:
        raise MeshActionError('give the elements to reverse')
    _groups, missing = group_elements(gmsh, tags)
    if missing:
        raise MeshActionError(
            f'{len(missing)} of the elements do not exist (first: '
            f'{missing[0]})')
    gmsh.model.mesh.reverseElements(tags)
    return {'reversed': len(tags)}


def reverse_entities(gmsh, entities) -> dict:
    entities = _pairs(entities)
    if not entities:
        raise MeshActionError('give the curves, surfaces or volumes to '
                              'reverse')
    gmsh.model.mesh.reverse(entities)
    return {'reversed': [list(e) for e in entities]}


def remove_elements(gmsh, tags) -> dict:
    """Mesh > Delete > Elements: each tag is removed from its entity."""
    tags = _ints(tags)
    if not tags:
        raise MeshActionError('give the elements to delete')
    groups, missing = group_elements(gmsh, tags)
    if missing:
        raise MeshActionError(
            f'{len(missing)} of the elements do not exist (first: '
            f'{missing[0]})')
    for (dim, entity), group in groups.items():
        gmsh.model.mesh.removeElements(dim, entity, group)
    return {'removed': len(tags),
            'entities': [list(k) for k in groups]}


def _element_count(gmsh, dim, tag) -> int:
    return sum(len(g) for g in gmsh.model.mesh.getElements(dim, tag)[1])


def _on_facets(gmsh) -> bool:
    """Whether the shape is made of triangles that were read, not of CAD."""
    return any(gmsh.model.getType(*pair).startswith('Discrete')
               for dim in (1, 2) for pair in gmsh.model.getEntities(dim))


def empty_mesh(gmsh) -> None:
    """Delete the whole mesh; the model can be meshed again (DP-8326).

    The shape Gmsh gives read triangles stands on the nodes of its points, and
    ``mesh.clear`` with nothing named frees them. MEASURED (Gmsh 4.15.2, a
    cube, two touching cubes): the next surface pass never ended, ended the
    process (signal 11) or was "unable to find" a node. Those nodes stay here,
    without an element.
    """
    if not _on_facets(gmsh):
        gmsh.model.mesh.clear()
        return
    gmsh.model.mesh.clear([pair for dim in (3, 2, 1)
                           for pair in gmsh.model.getEntities(dim)])
    for pair in gmsh.model.getEntities(0):
        gmsh.model.mesh.removeElements(*pair, [])


def node_count(gmsh) -> int:
    """The nodes of the mesh; none where only those of :func:`empty_mesh`
    are left."""
    count = len(gmsh.model.mesh.getNodes()[0])
    if not count or any(_element_count(gmsh, *pair)
                        for pair in gmsh.model.getEntities()):
        return count
    left = sum(len(gmsh.model.mesh.getNodes(*pair)[0])
               for pair in gmsh.model.getEntities(0))
    return 0 if left == count and _on_facets(gmsh) else count


def put_nodes(gmsh, dim, tag, nodes, coordinates, parameters) -> None:
    """``addNodes`` on a mesh :func:`empty_mesh` emptied."""
    if not len(nodes):
        return
    if int(dim) == 0:
        held = gmsh.model.mesh.getNodes(dim, tag)[0]
        if len(held):
            if list(held) == list(nodes):
                return
            gmsh.model.mesh.clear([(dim, tag)])
    gmsh.model.mesh.addNodes(dim, tag, nodes, coordinates, parameters)


def clear_mesh(gmsh, entities) -> None:
    """DP-8227. ``mesh.clear`` that frees no node another entity stands on.

    A mesh read from a file may keep the nodes between two volumes, or those
    of a surface, in one of them. MEASURED (Gmsh 4.15.2, a pipe with layers
    read back): clearing that one frees them, and the next write or pass ends
    the process. There the elements alone are removed. An entity that bounds
    a meshed one Gmsh leaves alone itself.
    """
    mesh, entities = gmsh.model.mesh, _pairs(entities)
    others = [np.concatenate(nodes) for pair in gmsh.model.getEntities()
              if tuple(pair) not in set(entities)
              for nodes in [mesh.getElements(*pair)[2]] if len(nodes)]
    used = np.unique(np.concatenate(others)) if others else []
    for dim, tag in entities:
        above = gmsh.model.getAdjacencies(dim, tag)[0] if dim < 3 else ()
        if not any(_element_count(gmsh, dim + 1, up) for up in above) \
                and np.isin(mesh.getNodes(dim, tag)[0], used).any():
            mesh.removeElements(dim, tag, [])
        else:
            mesh.clear([(dim, tag)])


def delete_entity_mesh(gmsh, entities) -> dict:
    """Mesh > Delete > Curves / Surfaces / Volumes.

    ``mesh.clear`` is tried first, as the API offers it; Gmsh leaves an
    entity that bounds a meshed higher entity alone without an error, so the
    count is read back and the elements are removed directly, as native does.
    """
    entities = _pairs(entities)
    if not entities:
        raise MeshActionError('give the curves, surfaces or volumes whose '
                              'mesh is to be deleted')
    removed, before = {}, {
        pair: _element_count(gmsh, *pair) for pair in sorted(
            entities, key=lambda e: -e[0])}
    clear_mesh(gmsh, [pair for pair, count in before.items() if count])
    for (dim, tag), count in before.items():
        if count and _element_count(gmsh, dim, tag):
            gmsh.model.mesh.removeElements(dim, tag, [])
        removed[f'{dim}:{tag}'] = count - _element_count(gmsh, dim, tag)
    return {'removed': removed}


# -- reclassify with a subset ----------------------------------------------- #

def _surface_elements(gmsh):
    """``[(tag, type, corner nodes, entity)]`` for every surface element."""
    out = []
    for dim, entity in gmsh.model.getEntities(2):
        types, tags, nodes = gmsh.model.mesh.getElements(dim, entity)
        for etype, etags, enodes in zip(types, tags, nodes):
            per = int(gmsh.model.mesh.getElementProperties(int(etype))[3])
            corners = _CORNERS.get(int(etype), 3)
            for index, tag in enumerate(etags):
                chunk = enodes[index * per:(index + 1) * per]
                out.append((int(tag), int(etype),
                            [int(n) for n in chunk[:corners]], entity,
                            [int(n) for n in chunk]))
    return out


def _normal(points):
    ax, ay, az = points[0]
    bx, by, bz = points[1]
    cx, cy, cz = points[2]
    ux, uy, uz = bx - ax, by - ay, bz - az
    vx, vy, vz = cx - ax, cy - ay, cz - az
    n = (uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx)
    length = (n[0] ** 2 + n[1] ** 2 + n[2] ** 2) ** 0.5
    return (0.0, 0.0, 0.0) if length == 0 else (
        n[0] / length, n[1] / length, n[2] / length)


def _edge_table(gmsh, subset_tags=None):
    """Elements, node positions and edge -> element lists of the subset."""
    import math
    elements = _surface_elements(gmsh)
    if subset_tags is not None:
        wanted = set(subset_tags)
        elements = [e for e in elements if e[0] in wanted]
    node_ids, coords, _p = gmsh.model.mesh.getNodes()
    position = {int(n): (float(coords[3 * i]), float(coords[3 * i + 1]),
                         float(coords[3 * i + 2]))
                for i, n in enumerate(node_ids)}
    normals = {}
    edges: dict = {}
    for tag, _etype, corners, _entity, _all in elements:
        normals[tag] = _normal([position[n] for n in corners[:3]])
        for i in range(len(corners)):
            a, b = corners[i], corners[(i + 1) % len(corners)]
            edges.setdefault((a, b) if a < b else (b, a), []).append(tag)
    return elements, position, normals, edges, math


def _feature_edges(edges, normals, angle, boundary, math, surface=None):
    """Edges whose two elements meet at more than *angle* degrees, or are of
    two surfaces (*surface*: element -> its surface; DP-8968)."""
    limit = math.cos(math.radians(angle))
    found = set()
    for key, owners in edges.items():
        if len(owners) == 1:
            if boundary:
                found.add(key)
        elif len(owners) > 2:
            found.add(key)
        else:
            n1, n2 = normals[owners[0]], normals[owners[1]]
            if surface and surface[owners[0]] != surface[owners[1]]:
                found.add(key)
            elif n1[0] * n2[0] + n1[1] * n2[1] + n1[2] * n2[2] < limit:
                found.add(key)
    return found


def reclassify_edges(gmsh, angle=40.0, elements=None, boundary=True,
                     limit=20000) -> dict:
    """The edges Reclassify 2D would split along (its edge preview)."""
    subset = _ints(elements) or None
    table, position, normals, edges, math = _edge_table(gmsh, subset)
    if not table:
        raise MeshActionError('there are no surface elements to classify')
    found = sorted(_feature_edges(edges, normals, float(angle), boundary,
                                  math, {e[0]: e[3] for e in table}))
    cut = found[:int(limit)]
    return {'count': len(found), 'truncated': len(found) > len(cut),
            'edges': [[list(position[a]), list(position[b])]
                      for a, b in cut],
            'nodes': [[a, b] for a, b in cut]}


#: DP-8337. The patches of a subset are triangles without a shape.
VOLUME_TAKEN = (
    'the model has no volume any more: Gmsh cannot build one on surfaces that '
    'were cut up in part. To mesh the volume, run 2D and then 3D: 2D starts '
    'from the imported geometry again')
CAD_SUBSET = (
    'a part of the surfaces can be classified only where they are triangles '
    'that were read, and these are CAD faces. Pick no surface, element or '
    'edge to classify all of them; the model is as it was')


def reclassify_subset(gmsh, angle=40.0, elements=None, entities=None,
                      boundary=True, delete_edges=None, curve_angle=180.0,
                      create_geometry=True, export_discrete=True,
                      hide_unselected=False) -> dict:
    """Mesh > Reclassify 2D on a subset of the surface elements.

    The subset is *elements* (tags) and/or the surfaces *entities*; neither
    means all. Elements are cut into patches along the edges whose neighbours
    differ by more than *angle* (and, with *boundary*, along the subset's own
    border) and where two surfaces meet, minus the edges in *delete_edges*
    (node pairs the person took out of the selection). Each patch becomes
    a discrete surface; the elements outside the subset keep their surfaces.

    With no subset and no edge taken out the work is Gmsh's own
    ``classifySurfaces`` (what the native button calls), which also makes the
    curves. A subset has no such call; its patches are built here, the nodes
    are handed to them (``reclassifyNodes``, before the old surfaces go) and
    ``createTopology`` makes the curves and points between them.

    DP-8337. ``classifySurfaces`` hands the new surfaces to the volumes, which
    mesh as before; a subset has to drop them. MEASURED (Gmsh 4.15.2): on CAD
    faces ``createTopology`` ends with "Unknown GEO curve" after that.
    """
    wanted = set(_ints(elements))
    pairs = set(_pairs(entities))
    for dim, tag in gmsh.model.getEntities(3):
        if _element_count(gmsh, dim, tag):
            raise MeshActionError(
                'the model has a volume mesh; Reclassify 2D changes the '
                'surfaces that mesh rests on. Delete the volume mesh '
                '(Delete mesh, volumes) first')
    table, _position, normals, edges, math = _edge_table(gmsh, None)
    if not table:
        raise MeshActionError('there are no surface elements to classify; '
                              'open or generate a surface mesh first')
    if not wanted and not pairs and not delete_edges:
        # The whole model, no edge taken out: this is Gmsh's own call, the
        # one the native Reclassify 2D button makes.
        import math as _m
        before = len(gmsh.model.getEntities(2))
        keep_borders(gmsh, float(angle))
        gmsh.model.mesh.classifySurfaces(
            _m.radians(float(angle)), bool(boundary), bool(create_geometry),
            _m.radians(float(curve_angle)), bool(export_discrete))
        if create_geometry:
            gmsh.model.mesh.createGeometry([])
        return {'subset_elements': len(table), 'held_elements': 0,
                'patches': len(gmsh.model.getEntities(2)),
                'surfaces_before': before,
                'surfaces_after': len(gmsh.model.getEntities(2)),
                'curves': len(gmsh.model.getEntities(1)),
                'method': 'classifySurfaces', 'deleted_edges': 0}
    chosen = {e[0] for e in table
              if (not wanted and not pairs)
              or e[0] in wanted or (2, e[3]) in pairs}
    if not chosen:
        raise MeshActionError('the subset holds no surface element')
    if not all(gmsh.model.getType(2, tag).startswith('Discrete')
               for _dim, tag in gmsh.model.getEntities(2)):
        raise MeshActionError(CAD_SUBSET)
    volumes = gmsh.model.getEntities(3)
    if volumes:
        gmsh.model.removeEntities(volumes)
    held = [e for e in table if e[0] not in chosen]
    inside = [e for e in table if e[0] in chosen]
    _t, _p, sub_normals, sub_edges, _m = _edge_table(gmsh, chosen)
    feature = _feature_edges(sub_edges, sub_normals, float(angle), boundary,
                             math, {e[0]: e[3] for e in inside})
    removed = {tuple(sorted((int(a), int(b)))) for a, b in
               (delete_edges or [])}
    feature -= removed
    parent = {e[0]: e[0] for e in inside}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for key, owners in sub_edges.items():
        if len(owners) == 2 and key not in feature:
            parent[find(owners[0])] = find(owners[1])
    patches: dict = {}
    for e in inside:
        patches.setdefault(find(e[0]), []).append(e)
    before = len(gmsh.model.getEntities(2))
    # Take every surface element out, then put it back as a discrete patch.
    originals = sorted({e[3] for e in table})
    for entity in originals:
        gmsh.model.mesh.removeElements(2, entity, [])
    next_tag = max([t for _d, t in gmsh.model.getEntities(2)] or [0]) + 1
    created = []
    groups = [("held", [e for e in held if e[3] == o]) for o in originals]
    groups = [g for g in groups if g[1]]
    for entity_label, members in groups + [("patch", p) for p in
                                           patches.values()]:
        tag = next_tag
        next_tag += 1
        gmsh.model.addDiscreteEntity(2, tag)
        by_type: dict = {}
        for e in members:
            slot = by_type.setdefault(e[1], ([], []))
            slot[0].append(e[0])
            slot[1].extend(e[4])
        gmsh.model.mesh.addElements(
            2, tag, list(by_type), [v[0] for v in by_type.values()],
            [v[1] for v in by_type.values()])
        created.append(tag)
    stale = [(2, o) for o in originals if o not in created]
    # DP-4256: the nodes go to the new patches before the old surfaces are
    # removed; removed first, createTopology never returns.
    gmsh.model.mesh.reclassifyNodes()
    if stale:
        gmsh.model.removeEntities(stale)
        left = [e for e in stale if e in gmsh.model.getEntities(2)]
        if left:
            raise MeshActionError(
                'Gmsh would not remove the old surfaces '
                + names_text(f'{d}:{t}' for d, t in left)
                + ', so the classification cannot be kept')
    curves_before = len(gmsh.model.getEntities(1))
    gmsh.model.mesh.createTopology()
    made_curves = len(gmsh.model.getEntities(1)) - curves_before
    if hide_unselected and held:
        keep = {c for c in created}
        for dim, tag in gmsh.model.getEntities(2):
            gmsh.model.setVisibility([(dim, tag)], 1 if tag in keep else 0,
                                     True)
    return {'subset_elements': len(inside), 'held_elements': len(held),
            'patches': len(patches), 'surfaces_before': before,
            'surfaces_after': len(gmsh.model.getEntities(2)),
            'curves': len(gmsh.model.getEntities(1)),
            'curves_made': made_curves, 'method': 'patches',
            **({'note': VOLUME_TAKEN} if volumes else {}),
            'feature_edges': len(feature), 'deleted_edges': len(removed)}


# -- Compute quad layout ---------------------------------------------------- #

#: DP-4255 (G15): PETSc's default ILU cannot factor the cross-field saddle
#: system ("Matrix is missing diagonal entry", abort); Jacobi can. Gmsh
#: leaves no view: the layout is written to ``<model>_QLayoutResults.pos``
#: (and a dozen debug files) in the working folder, the scratch folder.
_CROSS_CHILD = r'''
import ctypes, os, shutil, sys
if sys.platform.startswith("linux"):    # DP-8996: it ends with the session
    ctypes.CDLL(None).prctl(1, 9)
import gmsh
gmsh.initialize(["", "-noenv", "-pc_type", "jacobi"], readConfigFiles=False,
                run=False)
gmsh.option.setNumber("General.Terminal", 0)
gmsh.merge(sys.argv[1])
gmsh.model.mesh.computeCrossField()
tags = gmsh.view.getTags()
for tag in tags:
    gmsh.view.write(tag, sys.argv[2], True)
if not tags:
    result = gmsh.model.getCurrent() + "_QLayoutResults.pos"
    if not os.path.exists(result):
        print("Gmsh wrote no quad layout")
        sys.exit(3)
    shutil.copyfile(result, sys.argv[2])
sys.exit(0)
'''


def quad_layout(gmsh, raw=None, timeout=600.0, python=None) -> dict:
    """Mesh > Experimental > Compute quad layout, in a child process.

    ``computeCrossField`` returns on a flat model with the Jacobi
    preconditioner and still segfaults or stops in ``CutMesh`` on a curved
    one (Gmsh 4.15.2, DP-4255), and a segfault would take this session with
    it. The mesh is written to a scratch folder, the child merges it and
    computes the field there, and the layout is merged back as a view only
    when the child returns normally. A failure comes back as
    ``{'refused': reason}`` with the exit code and the last line Gmsh
    printed. The scratch folder is removed either way.
    """
    raw = raw or gmsh
    folder = tempfile.mkdtemp(prefix='foammesh-quad-')
    mesh_file = os.path.join(folder, 'mesh.msh')
    views_file = os.path.join(folder, 'field.pos')
    try:
        return _quad_layout_in(raw, folder, mesh_file, views_file, timeout,
                               python)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _quad_layout_in(raw, folder, mesh_file, views_file, timeout, python):
    raw.write(mesh_file)
    try:
        done = subprocess.run(
            [python or sys.executable, '-c', _CROSS_CHILD, mesh_file,
             views_file], capture_output=True, text=True, timeout=timeout,
            cwd=folder)
    except subprocess.TimeoutExpired:
        return {'refused': f'the cross field was not computed in '
                           f'{timeout:g} s and was stopped'}
    tail = [line for line in (done.stdout + done.stderr).splitlines()
            if line.strip()
            and 'Skipping unknown option' not in line]           # DP-8979
    last = tail[-1].strip() if tail else ''
    if done.returncode != 0 or not os.path.exists(views_file):
        return {'refused': (
            f'Gmsh stopped while computing the cross field (exit code '
            f'{done.returncode}): {last or "no message"}. Gmsh 4.15.2 computes '
            'the quad layout of flat surfaces only; on a curved one its '
            'solver crashes or stops in CutMesh. The model was left as it '
            'was'), 'exit_code': done.returncode}
    before = set(raw.view.getTags())
    raw.merge(views_file)
    views = [v for v in raw.view.getTags() if v not in before]
    return {'views': [int(v) for v in views], 'exit_code': 0}


# -- the mixin -------------------------------------------------------------- #

class SessionMeshMixin:
    """Operations of the mesh area (GM7)."""

    __slots__ = ()

    def get_mesh_order(self, **_):
        return {'order': mesh_order(self.gmsh)}

    def list_mesh_elements(self, entities=None, dim=None, below=None,
                           measure='minSICN', limit=100000, **_):
        return list_mesh_elements(self.gmsh, entities, dim, below, measure,
                                  limit)

    def regularize(self, algorithm='optimization', options=None, force=False,
                   niter=1, entities=None, **_):
        return regularize(self.gmsh, algorithm, options, force, niter,
                          entities)

    def remove_elements(self, tags, **_):
        return remove_elements(self.gmsh, tags)

    def delete_entity_mesh(self, entities, **_):
        return delete_entity_mesh(self.gmsh, entities)

    def reclassify_edges(self, angle=40.0, elements=None, boundary=True,
                         limit=20000, **_):
        return reclassify_edges(self.gmsh, angle, elements, boundary, limit)

    def reclassify_subset(self, **kwargs):
        kwargs.pop('kwargs', None)
        return reclassify_subset(self.gmsh, **kwargs)

    def quad_layout(self, limit=600.0, **_):
        return quad_layout(self.gmsh, self.raw, limit)


# -- batch job -------------------------------------------------------------- #

#: ``intent['meshActions']``: a list of ``{'action': id, 'values': {...}}``.
def apply_job_action(gmsh, action, values):
    """Play one job action; the runner part calls this after the last pass."""
    values = dict(values or {})
    if action == 'set_order':
        from stages.threads import forget_errors, refuse_bent_compound
        for name, value in (values.get('options') or {}).items():
            gmsh.option.setNumber(name, float(value))
        order = int(values.get('order', 2))
        refuse_bent_compound(gmsh, order)
        from stages.orders import refuse
        refuse(gmsh, order)                                 # DP-4115
        forget_errors(gmsh)                                 # DP-8336
        gmsh.model.mesh.setOrder(order)
        from stages.bent_cells import unfold
        said = unfold(gmsh)                                 # DP-8555
        return {'order': mesh_order(gmsh), **({'note': said} if said else {})}
    if action == 'regularize':
        return regularize(gmsh, values.get('algorithm', 'optimization'),
                          values.get('options'), values.get('force', False),
                          values.get('niter', 1), values.get('entities'))
    if action == 'reverse_elements':
        return reverse_elements(gmsh, values.get('elements'))
    if action == 'reverse_entities':
        return reverse_entities(gmsh, values.get('entities'))
    if action == 'delete_elements':
        return remove_elements(gmsh, values.get('elements'))
    if action == 'delete_entity_mesh':
        return delete_entity_mesh(gmsh, values.get('entities'))
    if action == 'reclassify_subset':
        return reclassify_subset(gmsh, **values)
    if action in ('optimize_quad_topology', 'untangle_geometry'):
        method = ('QuadQuasiStructured' if action == 'optimize_quad_topology'
                  else 'UntangleMeshGeometry')

        def act():
            gmsh.model.mesh.optimize(method, False,
                                     int(values.get('niter', 1)), [])

        def optimise():
            if action != 'untangle_geometry':
                return act()
            from stages import untangle
            return untangle.optimize(gmsh, act)             # DP-8106

        from stages.threads import forget_errors, told_if_unchanged
        forget_errors(gmsh)                                 # DP-8336
        return {'method': method,
                **(told_if_unchanged(gmsh, optimise) or {})}
    raise MeshActionError(f'"{action}" is not a mesh action of a job')
