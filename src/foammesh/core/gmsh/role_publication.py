"""Plan 49 SR5. What the surface roles change in a Gmsh polyMesh publication.

The publisher (``publish.publish`` -> ``build_canonical`` ->
``FoamPolyMeshWriter``) is unchanged in shape; this module supplies what the
roles add to it:

* an external boundary's authored mesh patch type (``patch``, ``wall``,
  ``symmetry``, ``symmetryPlane``; ``empty``/``wedge`` as declared types the
  constrained-mesh check holds to their contract);
* a blocking baffle's two sides (the Crack plugin's) both typed ``wall`` and
  declared a ``baffle`` pair, so the validator lets their duplicated points
  stand (SR0 probe 3: the points must not be merged);
* an internal face's faces, which ``build_canonical`` drops from the boundary
  because they are interior, written as a face zone after the writer (no
  patch, no change to the mesh itself);
* each non-conformal region interface's two regions, read off the cells that
  own its two patches, for the coupling the export makes after the region
  split (DP-5762: the coupling has to be made then, in the dictionary form,
  naming both regions);
* each periodic pair whose form is non-conformal (DP-6678): its two sides
  were meshed with no periodic constraint, are typed ``patch``, and are
  recorded as a ``periodic`` coupling the export makes with the pair's
  transform (``createNonConformalCouples`` -> ``nonConformalCyclic``).
"""
from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from foammesh.core.quantities import names_text

#: meshPatchType -> the prepared category the writer types it from.
_CATEGORY_FOR_TYPE = {'wall': 'wall', 'patch': 'patch',
                      'symmetryPlane': 'symmetryPlane',
                      'symmetry': 'symmetry', 'empty': 'empty',
                      'wedge': 'wedge'}
#: Types the writer cannot reach from a category, set on the patch directly.
_EXPLICIT_TYPES = ('symmetry',)


class RolePublicationError(ValueError):
    """A role the published mesh cannot carry, named and explained."""


@dataclass
class RolePublication:
    categories: dict = field(default_factory=dict)
    declared: dict = field(default_factory=dict)
    patch_types: dict = field(default_factory=dict)
    baffles: list = field(default_factory=list)
    internal: list = field(default_factory=list)
    #: DP-9106. A second name of an internal face -> the name it is meshed
    #: under: the wall two solids share has one name from each.
    internal_names: dict = field(default_factory=dict)
    non_conformal: list = field(default_factory=list)
    #: DP-6678. Periodic pairs meshed non-conformal (see
    #: ``surface_roles.non_conformal_periodic_pairs`` for the shape).
    periodic: list = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.categories or self.declared or self.patch_types
                    or self.baffles or self.internal or self.non_conformal
                    or self.periodic)


def role_publication(surface_roles) -> RolePublication:
    """Read the run's ``surfaceRoles`` block (job + runner record).

    ``surface_roles`` is ``{'surfaces': [job surfaceIntent surfaces],
    'baffles': [{'name', 'slave'}], 'internalFaces': [name],
    'internalFaceNames': {second name: name},
    'nonConformal': [{'name', 'masterSolverName', 'slaveSolverName'}],
    'periodicNonConformal': [{'name', 'relationId', 'ownerPatch',
    'neighbourPatch', 'transform', ...}]}``.
    """
    plan = RolePublication()
    surface_roles = surface_roles or {}
    for surface in surface_roles.get('surfaces') or ():
        if not isinstance(surface, dict):
            continue
        if surface.get('role') != 'externalBoundary' \
                or surface.get('state', 'valid') != 'valid':
            continue
        name = str(surface.get('name') or '')
        mesh_type = str(surface.get('meshPatchType') or '')
        category = _CATEGORY_FOR_TYPE.get(mesh_type)
        if not name or category is None:
            continue
        plan.categories[name] = category
        if mesh_type in ('empty', 'wedge'):
            plan.declared[name] = mesh_type
        if mesh_type in _EXPLICIT_TYPES:
            plan.patch_types[name] = mesh_type
    for baffle in surface_roles.get('baffles') or ():
        if isinstance(baffle, dict) and baffle.get('name') \
                and baffle.get('slave'):
            plan.baffles.append((str(baffle['name']), str(baffle['slave'])))
            plan.categories[str(baffle['name'])] = 'wall'
            plan.categories[str(baffle['slave'])] = 'wall'
    plan.internal = sorted({str(name) for name in
                            surface_roles.get('internalFaces') or ()
                            if str(name)})
    plan.internal_names = {
        str(name): str(meshed) for name, meshed in dict(
            surface_roles.get('internalFaceNames') or {}).items()}
    plan.non_conformal = [dict(pair) for pair in
                          surface_roles.get('nonConformal') or ()
                          if isinstance(pair, dict)]
    # DP-6678. The two sides of a non-conformal periodic pair are the
    # original patches of a nonConformalCyclic pair: plain ``patch``, never a
    # wall (a wall would count in wall distance and wall functions).
    for pair in surface_roles.get('periodicNonConformal') or ():
        if not isinstance(pair, dict) or not pair.get('ownerPatch') \
                or not pair.get('neighbourPatch'):
            continue
        plan.periodic.append(dict(pair))
        for side in ('ownerPatch', 'neighbourPatch'):
            plan.categories[str(pair[side])] = 'patch'
            plan.declared.pop(str(pair[side]), None)
            plan.patch_types.pop(str(pair[side]), None)
    return plan


def apply_role_metadata(metadata: dict, plan: RolePublication) -> dict:
    """Set the explicit patch types and the baffle pairs on *metadata*."""
    for name, patch_type in plan.patch_types.items():
        item = metadata.setdefault(name, {
            'name': name, 'solver_name': name, 'stable_id': name,
            'category': plan.categories.get(name, 'patch')})
        item['patch_type'] = patch_type
    for name, slave in plan.baffles:
        for side, role, neighbour in ((name, 'master', slave),
                                      (slave, 'slave', name)):
            item = metadata.setdefault(side, {
                'name': side, 'solver_name': side, 'stable_id': side})
            item['category'] = 'wall'
            item['interface'] = {
                'coupling': 'baffle', 'pair_id': name, 'role': role,
                'neighbour_stable_id': neighbour,
                'neighbour_solver_name': neighbour}
    return metadata


# --------------------------------------------------------------------------- #
# Internal faces -> face zones
# --------------------------------------------------------------------------- #

def _cell_regions(mesh) -> np.ndarray:
    return np.concatenate([block.region_ids for block in mesh.cell_blocks])


def _region_name(mesh, region_id) -> str:
    from foammesh.core.export.poly_mesh_writer import _foam_name

    item = mesh.regions.get(int(region_id), {})
    return _foam_name(item.get('solver_name') or item.get('name')
                      or f'region_{region_id}')


def _rows_by_position(points) -> dict:
    """``{(x, y, z): [mesh points there]}``.

    DP-7356. The nodes of a baffle's edge are doubled, so two mesh points can
    share a position, and an internal face that ends on that edge has only one
    of them. Reading the last one lost the faces along the edge.
    """
    rows: dict[tuple, list[int]] = {}
    for index, point in enumerate(points.tolist()):
        rows.setdefault(tuple(point), []).append(index)
    return rows


def _face_keys(position, document, nodes) -> list[tuple]:
    """Every sorted vertex row the MSH face *nodes* can be in the mesh.

    One row, or several where a node's position is shared; at most one of
    them is a face of the mesh.
    """
    return [tuple(sorted(rows)) for rows in itertools.product(*(
        position.get(tuple(document.points[
            document.node_index[node]].tolist()), ()) for node in nodes))]


def internal_face_keys(mesh, document, names) -> set:
    """Sorted vertex rows of every mesh face the *names* surfaces hold.

    DP-6131. The writer merges edge cells and must not remove a face a role
    labels, so it is told which faces those are before it builds the topology.
    """
    from foammesh.core.gmsh.publish import SURFACE_TYPES

    wanted = {int(tag) for (dim, tag), name in document.physical_names.items()
              if dim == 2 and str(name) in set(names)}
    if not wanted:
        return set()
    position = _rows_by_position(mesh.points)
    keys = set()
    # Plan 50 IP14: the surface rows only, not a row for every cell.
    for element_type, physical, nodes in document.iter_elements(SURFACE_TYPES):
        if int(physical) not in wanted:
            continue
        _kind, size = SURFACE_TYPES[element_type]
        keys.update(_face_keys(position, document, nodes[:size]))
    return keys


def _facing_one_way(mesh, topology, labels, flips) -> np.ndarray:
    """*flips* made to say one side of the surface for all of its faces.

    DP-9106. MEASURED (Gmsh 4.15.2, two solids that share a face, layers on):
    60 of the 118 surface elements faced one solid and 58 the other, and the
    zone's flip map, read off the elements, put faces of both sides in each
    patch of a jump surface. Between two regions the owner cell's region says
    the side. Inside one region the faces are walked over their shared edges.
    Which side is the first one stays what most of the elements say.
    """
    labels = np.asarray(labels, dtype=np.int64)
    flips = np.asarray(flips, dtype=bool)
    if len(labels) < 2:
        return flips
    regions = (topology.cell_regions if topology.cell_regions is not None
               else _cell_regions(mesh))
    owner = np.asarray(regions[topology.owner[labels]])
    beside = np.asarray(regions[topology.neighbour[labels]])
    first, second = np.minimum(owner, beside), np.maximum(owner, beside)
    if first[0] != second[0] and (first == first[0]).all() \
            and (second == second[0]).all():
        side = owner != first[0]
        return ~side if (side != flips).sum() * 2 > len(labels) else side

    edges: dict[tuple, list] = {}
    for index, label in enumerate(labels):
        ring = [int(value) for value in
                topology.faces[label][:int(topology.face_sizes[label])]]
        for one, two in zip(ring, ring[1:] + ring[:1]):
            edges.setdefault((min(one, two), max(one, two)), []).append(
                (index, one < two))
    joined: list[list] = [[] for _label in labels]
    for held in edges.values():
        if len(held) == 2:
            (one, forward), (two, onward) = held
            # Two faces of one side run their shared edge opposite ways.
            joined[one].append((two, forward == onward))
            joined[two].append((one, forward == onward))
    found = np.zeros(len(labels), dtype=bool)
    seen = np.zeros(len(labels), dtype=bool)
    for start in range(len(labels)):
        if seen[start]:
            continue
        seen[start], piece = True, [start]
        for index in piece:
            for other, turned in joined[index]:
                if not seen[other]:
                    seen[other] = True
                    found[other] = found[index] != turned
                    piece.append(other)
        piece = np.asarray(piece)
        if (found[piece] != flips[piece]).sum() * 2 > len(piece):
            found[piece] = ~found[piece]
    return found


def internal_face_zones(mesh, document, names, topology=None,
                        second_names=None) -> list[dict]:
    """``[{'name', 'labels', 'flips'}]``: each internal face's mesh faces.

    The faces are found by their points in the interior faces of the
    writer's own topology (the one ``FoamPolyMeshWriter`` numbered the faces
    file with), so the labels are the written face labels. Pass the
    *topology* the writer will use when it is not the plain one.
    *second_names* (``{second name: name}``) are the surfaces meshed under
    another name: each is written as a zone of the same faces.
    """
    from foammesh.core.export.poly_mesh_writer import _foam_topology
    from foammesh.core.gmsh.publish import SURFACE_TYPES

    wanted = {int(tag): str(name)
              for (dim, tag), name in document.physical_names.items()
              if dim == 2 and str(name) in set(names)}
    if not wanted:
        return []
    position = _rows_by_position(mesh.points)
    if topology is None:
        topology = _foam_topology(mesh)
    internal = int(topology.internal_count)
    keys = {}
    for label in range(internal):
        size = int(topology.face_sizes[label])
        keys[tuple(sorted(int(value) for value in
                          topology.faces[label][:size]))] = label
    found: dict[str, dict] = {name: {'labels': [], 'flips': [], 'missed': 0}
                              for name in wanted.values()}
    points = mesh.points
    # Plan 50 IP14: the surface rows only, not a row for every cell.
    for element_type, physical, nodes in document.iter_elements(SURFACE_TYPES):
        if int(physical) not in wanted:
            continue
        _kind, size = SURFACE_TYPES[element_type]
        entry = found[wanted[int(physical)]]
        label = next((keys[key] for key in _face_keys(
            position, document, nodes[:size]) if key in keys), None)
        if label is None:
            entry['missed'] += 1
            continue
        face = [int(value) for value in topology.faces[label][:size]]
        corners = [document.points[document.node_index[node]]
                   for node in nodes[:3]]
        element_normal = np.cross(corners[1] - corners[0],
                                  corners[2] - corners[0])
        face_normal = np.cross(points[face[1]] - points[face[0]],
                               points[face[2]] - points[face[0]])
        entry['labels'].append(label)
        entry['flips'].append(bool(np.dot(element_normal, face_normal) < 0))
    zones = []
    for name, entry in sorted(found.items()):
        if not entry['labels']:
            raise RolePublicationError(
                f'{name} is an internal face and none of its '
                f'{entry["missed"]} mesh faces lies inside the mesh: it is '
                'a boundary of the volume rather than a face within it. '
                'Make it an external boundary, or place it inside the '
                'region.')
        order = np.argsort(entry['labels'])
        labels = [entry['labels'][i] for i in order]
        flips = _facing_one_way(mesh, topology, labels,
                                [entry['flips'][i] for i in order])
        zones.append({'name': name, 'labels': labels,
                      'flips': [bool(flip) for flip in flips],
                      'missed': entry['missed']})
    held = {zone['name']: zone for zone in zones}
    zones.extend({**held[meshed], 'name': name} for name, meshed
                 in sorted(dict(second_names or {}).items())
                 if meshed in held and name not in held)
    return zones


def _zone_text(zone) -> str:
    from foammesh.core.export.poly_mesh_writer import _foam_name

    lines = [f'{_foam_name(zone["name"])}\n{{\n    type faceZone;\n'
             f'    faceLabels List<label>\n    {len(zone["labels"])}\n    (\n']
    lines.extend(f'        {int(label)}\n' for label in zone['labels'])
    lines.append('    );\n    flipMap List<bool>\n'
                 f'    {len(zone["flips"])}\n    (\n')
    # DP-565: 0 and 1, which vtkOpenFOAMReader reads.
    lines.extend('        %d\n' % (1 if flip else 0) for flip in zone['flips'])
    lines.append('    );\n}\n')
    return ''.join(lines)


def write_face_zones(poly_mesh: Path, zones) -> None:
    """Add *zones* to ``faceZones``, creating it if the writer wrote none."""
    from foammesh.core.export.poly_mesh_writer import _header

    path = Path(poly_mesh) / 'faceZones'
    added = ''.join(_zone_text(zone) for zone in zones)
    if path.is_file():
        text = path.read_text(encoding='ascii')
        match = re.search(r'\n(\d+)\n\(\n', text)
        end = text.rstrip().rfind(')')
        if match is None or end < 0:
            raise RolePublicationError(f'{path} is not a faceZone list')
        count = int(match.group(1)) + len(zones)
        text = (text[:match.start(1)] + str(count) + text[match.end(1):end]
                + added + ')\n')
    else:
        text = (_header('faceZoneList', 'faceZones') + f'{len(zones)}\n(\n'
                + added + ')\n')
    with path.open('w', encoding='ascii', newline='\n') as stream:
        stream.write(text)


# --------------------------------------------------------------------------- #
# Non-conformal interfaces -> the regions they join
# --------------------------------------------------------------------------- #

def non_conformal_couplings(mesh, pairs, topology=None) -> list[dict]:
    """The post-split couplings for *pairs*, each naming its two regions.

    ``pairs`` are ``{'name', 'masterSolverName', 'slaveSolverName'}``. A side
    whose faces are owned by cells of more than one region, or two sides in
    one region, are refused: the coupling joins two regions.
    """
    if not pairs:
        return []
    from foammesh.core.export.poly_mesh_writer import _foam_name

    names_by_id = {}
    for block in mesh.boundary_blocks:
        for patch_id in np.unique(block.patch_ids):
            item = mesh.patches.get(int(patch_id), {})
            names_by_id[int(patch_id)] = _foam_name(
                item.get('solver_name') or item.get('name')
                or f'patch_{int(patch_id)}')
    from foammesh.core.export.poly_mesh_writer import _foam_topology

    if topology is None:
        topology = _foam_topology(mesh)
    regions = (topology.cell_regions if topology.cell_regions is not None
               else _cell_regions(mesh))
    internal = int(topology.internal_count)
    owners = topology.owner[internal:]
    patch_ids = topology.patch_ids
    side_regions: dict[str, set] = {}
    for patch_id, name in names_by_id.items():
        selected = owners[patch_ids == patch_id]
        side_regions[name] = {int(value) for value in regions[selected]}
    if len({int(value) for value in regions}) < 2:
        names = names_text(repr(str(pair.get('name'))) for pair in pairs)
        raise RolePublicationError(
            f'the non-conformal region interface {names} joins two regions, '
            'and this mesh has one: both sides were meshed into one cell '
            'zone. Give the two bodies their own regions, or make the '
            'interface conformal.')
    couplings = []
    for pair in pairs:
        name = str(pair.get('name') or '')
        master = _foam_name(pair.get('masterSolverName') or '')
        slave = _foam_name(pair.get('slaveSolverName') or '')
        sides = []
        for patch in (master, slave):
            found = side_regions.get(patch) or set()
            if len(found) != 1:
                raise RolePublicationError(
                    f'the non-conformal region interface {name!r}: its side '
                    f'{patch} is owned by cells of '
                    + (f'{len(found)} regions' if found else 'no region')
                    + ', so it cannot be coupled as one side of one region.')
            sides.append(_region_name(mesh, next(iter(found))))
        if sides[0] == sides[1]:
            raise RolePublicationError(
                f'the non-conformal region interface {name!r}: both its '
                f'sides lie in region {sides[0]}, so it joins no two '
                'regions.')
        couplings.append({
            'kind': 'non_conformal', 'name': _foam_name(name),
            'owner_patch': master, 'neighbour_patch': slave,
            'owner_zone': sides[0], 'neighbour_zone': sides[1],
            'relationId': str(pair.get('relationId') or ''),
            'source': 'gmsh'})
    return couplings


def periodic_couplings(mesh, pairs) -> list[dict]:
    """DP-6678. The export couplings of the non-conformal periodic *pairs*.

    The same record the case builder writes for a snappyHexMesh periodic
    pair (``kind: periodic``, the two patches and the transform), so the
    export's one coupling path (``core/import_export/couplings.plan``) makes
    the ``nonConformalCyclic`` pair. A pair whose side is not a patch of the
    published mesh is refused by name.
    """
    if not pairs:
        return []
    from foammesh.core.export.poly_mesh_writer import _foam_name

    published = set()
    for block in mesh.boundary_blocks:
        for patch_id in np.unique(block.patch_ids):
            item = mesh.patches.get(int(patch_id), {})
            published.add(_foam_name(
                item.get('solver_name') or item.get('name')
                or f'patch_{int(patch_id)}'))
    couplings = []
    for pair in pairs:
        name = str(pair.get('name') or pair.get('relationId') or 'pair')
        owner = _foam_name(pair.get('ownerPatch') or '')
        neighbour = _foam_name(pair.get('neighbourPatch') or '')
        missing = [side for side in (owner, neighbour)
                   if side not in published]
        if missing:
            raise RolePublicationError(
                f'the periodic pair {name!r} is set non-conformal and the '
                f'mesh holds no patch {" or ".join(missing)}, so its two '
                'sides cannot be coupled. Mesh the case again.')
        record = {'kind': 'periodic', 'name': _foam_name(name),
                  'relation_id': str(pair.get('relationId') or ''),
                  'relationId': str(pair.get('relationId') or ''),
                  'owner_patch': owner, 'neighbour_patch': neighbour,
                  'transform': str(pair.get('transform') or ''),
                  'source': 'gmsh'}
        for key in ('separation', 'rotationAxis', 'rotationCentre'):
            if pair.get(key) is not None:
                record[key] = [float(value) for value in pair[key]]
        if pair.get('rotationAngle') is not None:
            record['rotationAngle'] = float(pair['rotationAngle'])
        couplings.append(record)
    return couplings


def couplings_path(case_path) -> Path:
    """Where a Gmsh publication records its post-split couplings."""
    return Path(case_path) / 'foammesh' / 'gmsh' / 'couplings.json'


def record_couplings(case_path, couplings) -> Path | None:
    """Write (or clear) the Gmsh couplings record of *case_path*."""
    import json

    path = couplings_path(case_path)
    if not couplings:
        if path.is_file():
            path.unlink()
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'couplings': list(couplings)}, indent=2),
                    encoding='utf-8')
    return path


def recorded_couplings(case_path) -> list[dict]:
    """The couplings the last Gmsh publication of *case_path* recorded.

    The hook for the export (SR4's ``core/import_export/couplings``): a
    case whose mesh came from Gmsh carries its non-conformal region
    interfaces here, in the same shape the case builder records them for
    snappy, to be made after ``splitMeshRegions``; and (DP-6678) its
    periodic pairs whose form is non-conformal.
    """
    import json

    path = couplings_path(case_path)
    if not path.is_file():
        return []
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    return [item for item in (document.get('couplings') or ())
            if isinstance(item, dict)]


__all__ = ('RolePublication', 'RolePublicationError', 'apply_role_metadata',
           'couplings_path', 'internal_face_keys', 'internal_face_zones',
           'non_conformal_couplings', 'periodic_couplings',
           'record_couplings', 'recorded_couplings', 'role_publication',
           'write_face_zones')
