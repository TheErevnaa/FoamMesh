"""The version 2 hand-off manifest: what a ``.foammesh`` says about its mesh.

``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R15. Version 1
(:mod:`handoff`) is the sidecar a plain OpenFOAM folder export keeps:
names, patch types, pairs, zones and the final check. Version 2 is that
document with what a solver set-up needs added, and it is written only into
the encrypted ``.foammesh`` (R16; :mod:`foammesh_export`):

* ``setup``: the CAD data carried for the solver application (part 1, 9.3).
  Every key of it is optional; a case with none has ``{"version": 1}``.
* ``meshDetails``: the mesh-wide measurements (R13).
* ``regions[]``: counts, volume, bounding box, centre, cell sizes.
* ``patches[]``: ``geometry`` (area, normal, centre, planar or not) and
  ``layers``.
* ``zones[]``: cells or faces, volume or area, centre, bounding box.
* ``relations[]``: ``owner`` and ``neighbour`` become **lists** of sides (a
  pair side may be several surfaces), plus ``verification`` and
  ``verificationReason``. This change of shape is why the version moved.
  ``form`` (DP-6678) says how the two sides meet in the exported mesh:
  ``conformal`` or ``nonConformal`` (a periodic pair is ``cyclic`` or
  ``nonConformalCyclic`` patches), ``null`` where the kind has no form.
* ``couplings[]``: the couplings the mesher recorded, as the export used
  them.
* ``export``: 3D, 2D with its thickness, or wedge with its axis and angle.

Every version 1 key keeps its meaning. ``mesh.files`` stays relative to the
exported case root; ``mesh.root`` names the archive folder that is that root.

Nothing here imports Qt, PyFoam or Gmsh.
"""
from __future__ import annotations

import copy
import math
import uuid
from pathlib import Path

from foammesh.core.import_export import handoff as v1
from foammesh.core.import_export import setup_data, setup_export

SCHEMA_ID = v1.SCHEMA_ID
SCHEMA_VERSION = 2

#: The manifest's name inside a ``.foammesh``.
MANIFEST_ENTRY = 'handoff.json'
#: The archive folder that holds the exported OpenFOAM case.
OPENFOAM_ROOT = 'openfoam'
#: The archive folder that holds the SU2 mesh.
SU2_ROOT = 'su2'

SETUP_VERSION = 1

SLIDING_INTERFACE = 'slidingInterface'
JUMP = 'jump'

VERIFIED = 'verified'
FAILED = 'failed'
NOT_CHECKED = 'notChecked'

_NUM = {'type': 'number'}
_NUM_OR_NULL = {'type': ['number', 'null']}
_INT_OR_NULL = {'type': ['integer', 'null']}
_STR = {'type': 'string'}
_STR_OR_NULL = {'type': ['string', 'null']}
_VECTOR_OR_NULL = {'type': ['array', 'null'], 'items': _NUM}
_BOX_OR_NULL = {'type': ['object', 'null'], 'required': ['min', 'max'],
                'properties': {'min': {'type': 'array', 'items': _NUM},
                               'max': {'type': 'array', 'items': _NUM}}}
_COUNTS = {'type': ['object', 'null'],
           'properties': {'points': _INT_OR_NULL, 'faces': _INT_OR_NULL,
                          'internalFaces': _INT_OR_NULL,
                          'cells': _INT_OR_NULL}}
_CELL_SIZE = {'type': ['object', 'null'],
              'required': ['smallest', 'largest', 'typical'],
              'properties': {'smallest': _NUM, 'largest': _NUM,
                             'typical': _NUM}}
_NOTES = {'type': 'array', 'items': _STR}
_SIDE = {'type': 'object'}


def _setup_sections() -> dict:
    """DP-6668 (R14). Every item of the set-up data carries its check."""
    item = {'type': ['object', 'null'], 'required': ['check'], 'properties': {
        'check': {
            'type': 'object', 'required': ['status', 'reason'],
            'properties': {
                'status': {'enum': [setup_export.PASSED, setup_export.FAILED,
                                    setup_export.NOT_CHECKED]},
                'reason': _STR}},
        'unresolved': {'type': 'array', 'items': _STR}}}
    return {section: item if section in setup_data.SINGLE
            else {'type': ['array', 'null'], 'items': item}
            for section in setup_data.SECTIONS}


def _schema() -> dict:
    schema = copy.deepcopy(v1.JSON_SCHEMA)
    schema['$id'] = f'urn:foammesh:{SCHEMA_ID}:{SCHEMA_VERSION}'
    schema['title'] = 'FoamMesh hand-off manifest'
    schema['required'] = list(schema['required']) + [
        'setup', 'meshDetails', 'couplings', 'export']
    properties = schema['properties']
    properties['schemaVersion'] = {'const': SCHEMA_VERSION}
    properties['mesh']['properties']['root'] = {
        'enum': [OPENFOAM_ROOT, SU2_ROOT]}
    properties['setup'] = {
        'type': 'object', 'required': ['version'],
        'properties': {'version': {'const': SETUP_VERSION},
                       **_setup_sections()}}
    properties['meshDetails'] = {
        'type': 'object',
        'required': ['level', 'counts', 'boundingBox', 'volume'],
        'properties': {
            'level': {'enum': ['cells', 'boundary', 'none']},
            'counts': _COUNTS, 'boundingBox': _BOX_OR_NULL,
            'volume': _NUM_OR_NULL,
            'checkMesh': {'type': ['object', 'null']},
            'notes': _NOTES}}
    region = properties['regions']['items']['properties']
    region.update({
        'counts': _COUNTS, 'volume': _NUM_OR_NULL, 'centre': _VECTOR_OR_NULL,
        'boundingBox': _BOX_OR_NULL, 'cellSize': _CELL_SIZE,
        'insidePoint': _VECTOR_OR_NULL, 'material': _STR_OR_NULL,
        'detailLevel': {'enum': ['cells', 'boundary', 'none']},
        'notes': _NOTES})
    patch = properties['patches']['items']['properties']
    patch['geometry'] = {
        'type': ['object', 'null'], 'required': ['area', 'normal', 'centre',
                                                 'planar'],
        'properties': {'area': _NUM, 'normal': _VECTOR_OR_NULL,
                       'axis': _VECTOR_OR_NULL, 'centre': _VECTOR_OR_NULL,
                       'planar': {'type': 'boolean'},
                       'planarDeviation': _NUM_OR_NULL,
                       'boundingBox': _BOX_OR_NULL}}
    patch['layers'] = {
        'type': ['object', 'null'],
        'properties': {'requested': _INT_OR_NULL, 'achieved': _NUM_OR_NULL,
                       'firstLayerThickness': _NUM_OR_NULL,
                       'coverage': _NUM_OR_NULL}}
    properties['surfaces']['items']['properties']['state'] = _STR_OR_NULL
    relation = properties['relations']['items']
    relation['required'] = list(relation['required']) + ['verification']
    relation['properties'].update({
        'kind': {'enum': [v1.CONFORMAL, v1.NON_CONFORMAL, v1.PERIODIC,
                          SLIDING_INTERFACE, JUMP]},
        'owner': {'type': 'array', 'items': _SIDE},
        'neighbour': {'type': 'array', 'items': _SIDE},
        'shared': {'type': 'boolean'},
        'jumpKind': {'enum': ['fan', 'porous', None]},
        # DP-6678 (R19). A jump surface's pair of patches, inside one
        # region: ``<name>_0`` and ``<name>_1``, a ``cyclic`` pair
        # (conformal) or two plain patches coupled ``nonConformalCyclic``.
        # Area, centre and normal are measured on the owner patch.
        'jumpSurface': {
            'type': 'object',
            'required': ['kind', 'form', 'region', 'ownerPatch',
                         'neighbourPatch'],
            'properties': {
                'kind': {'enum': ['fan', 'porous', None]},
                'form': {'enum': [v1.FORM_CONFORMAL, v1.FORM_NON_CONFORMAL]},
                'region': _STR, 'patchUuid': _STR_OR_NULL,
                'faceZone': {'type': ['object', 'null'],
                             'properties': {'name': _STR,
                                            'id': _STR_OR_NULL}},
                'ownerPatch': _STR, 'neighbourPatch': _STR,
                'coupledPatches': {'type': 'object',
                                   'additionalProperties': _STR},
                'area': _NUM_OR_NULL, 'centre': _VECTOR_OR_NULL,
                'normal': _VECTOR_OR_NULL}},
        # DP-6678. A cell-zone body's interface, inside one region: a
        # rotating part's (kind ``slidingInterface``) or a porous body's.
        'authoredKind': _STR_OR_NULL,
        'zoneInterface': {
            'type': 'object',
            'required': ['form', 'region', 'cellZone', 'faceZone'],
            'properties': {
                'form': {'enum': [v1.FORM_CONFORMAL, v1.FORM_NON_CONFORMAL]},
                'region': _STR,
                'cellZone': {'type': 'object', 'required': ['name', 'id'],
                             'properties': {'name': _STR,
                                            'id': _STR_OR_NULL}},
                'faceZone': {'type': 'object', 'required': ['name', 'id'],
                             'properties': {'name': _STR,
                                            'id': _STR_OR_NULL}},
                'purpose': {'enum': ['rotating', 'porous', None]},
                'regionUuid': _STR_OR_NULL,
                'zoneSide': {'enum': ['owner', 'neighbour', None]},
                # The two plain patches of a split interface, and the
                # coupled patch createNonConformalCouples made on each.
                'zonePatch': _STR_OR_NULL, 'regionPatch': _STR_OR_NULL,
                'coupledPatches': {'type': 'object',
                                   'additionalProperties': _STR}}},
        'verification': {'enum': [VERIFIED, FAILED, NOT_CHECKED]},
        'verificationReason': _STR})
    zones = properties['zones']['items']
    zones['required'] = list(zones['required']) + ['id']
    zone = zones['properties']
    zone.update({
        'id': _STR,
        # DP-6668 (R15). What the zone is for; null when the case does not
        # say (FoamMesh did not make it).
        'purpose': {'enum': [*setup_export.PURPOSES, None]},
        'cells': _INT_OR_NULL, 'faces': _INT_OR_NULL,
        'points': _INT_OR_NULL,
        'volume': _NUM_OR_NULL, 'area': _NUM_OR_NULL,
        'centre': _VECTOR_OR_NULL, 'boundingBox': _BOX_OR_NULL})
    properties['couplings'] = {'type': 'array', 'items': {'type': 'object'}}
    properties['export'] = {
        'type': 'object', 'required': ['dimensionality'],
        'properties': {
            'dimensionality': {'enum': ['3D', '2D', 'wedge']},
            'thickness': _NUM_OR_NULL, 'normal': _VECTOR_OR_NULL,
            'axis': {'type': ['object', 'null'],
                     'properties': {'point': _VECTOR_OR_NULL,
                                    'direction': _VECTOR_OR_NULL}},
            'angleDegrees': _NUM_OR_NULL,
            'patches': {'type': 'array', 'items': {'type': 'object'}}}}
    return schema


#: JSON Schema (draft 2020-12) of the version 2 manifest.
JSON_SCHEMA = _schema()


def schema_problems(document) -> list[str]:
    """Structural problems of *document* against :data:`JSON_SCHEMA`."""
    return v1.schema_problems(document, JSON_SCHEMA)


# --------------------------------------------------------------------------- #
# Building
# --------------------------------------------------------------------------- #

def empty_setup() -> dict:
    """The ``setup`` block of a case that carries no set-up data."""
    return {'version': SETUP_VERSION}


def has_setup(setup) -> bool:
    """Whether *setup* holds anything beside its version."""
    return any(key != 'version' and value not in (None, [], {})
               for key, value in (setup or {}).items())


def setup_from_project(db, matrix=None) -> dict | None:
    """The set-up data the project holds, as the ``setup`` block.

    A FoamCAD load stores the block in the project document
    (``setupData/document``, written by ``foamcad_apply``). ``None`` when
    the project holds none, so the caller writes the empty block. *matrix*
    is what the mesh was moved by after it was made (Mesh > Transform): the
    block is written in the frame of the exported mesh (DP-6668).
    """
    document = v1.project_document(db) or {}
    stored = setup_data.read(document)
    block = stored.get('setup')
    if not isinstance(block, dict) or not has_setup(block):
        return None
    block = setup_export.prepared(stored, document, matrix)
    block['version'] = SETUP_VERSION
    return block


def _union(boxes) -> dict | None:
    boxes = [box for box in boxes if box]
    if not boxes:
        return None
    return {'min': [min(box['min'][axis] for box in boxes)
                    for axis in range(3)],
            'max': [max(box['max'][axis] for box in boxes)
                    for axis in range(3)]}


def _total(values):
    values = [value for value in values if value is not None]
    return sum(values) if values else None


_LEVELS = ('none', 'boundary', 'cells')


def _unit(vector):
    length = math.sqrt(sum(value * value for value in vector))
    return [value / length for value in vector] if length > 0.0 else None


def _cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0]]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _export_block(patches, volume, flat: bool = False) -> dict:
    """3D, 2D or wedge, read from the patch types and their geometry.

    * ``empty`` patches make the mesh 2D. Its thickness is the volume over
      half their area: the front and the back each have the area of the
      section.
    * Two ``wedge`` patches make it an axisymmetric wedge. The axis is the
      line the two planes meet in, and the angle is the one between them.
    * *flat* (DP-7390): the mesh itself is 2D, an SU2 file with ``NDIME= 2``.
      It has no front and back, so no thickness.
    """
    def with_type(name):
        return [patch for patch in patches if patch['type'] == name
                and (patch.get('geometry') or {}).get('area')]

    def refs(found):
        return [{'region': patch['region'], 'patch': patch['name']}
                for patch in found]

    wedges = with_type('wedge')
    if len(wedges) >= 2:
        first, second = wedges[0]['geometry'], wedges[1]['geometry']
        block = {'dimensionality': 'wedge', 'thickness': None, 'normal': None,
                 'axis': None, 'angleDegrees': None, 'patches': refs(wedges)}
        if first['normal'] and second['normal']:
            n1, n2 = first['normal'], second['normal']
            # Outward normals of two planes that open by the angle A make
            # the angle 180 - A between them.
            cosine = max(-1.0, min(1.0, -_dot(n1, n2)))
            block['angleDegrees'] = math.degrees(math.acos(cosine))
            direction = _unit(_cross(n1, n2))
            if direction is not None:
                if direction[max(range(3),
                                 key=lambda i: abs(direction[i]))] < 0.0:
                    direction = [-value for value in direction]
                block['axis'] = {
                    'point': _line_point(n1, first['centre'], n2,
                                         second['centre'], direction),
                    'direction': direction}
        return block
    empties = with_type('empty')
    if empties:
        area = sum(patch['geometry']['area'] for patch in empties)
        normal = next((patch['geometry'].get('axis')
                       or patch['geometry'].get('normal')
                       for patch in empties
                       if patch['geometry'].get('axis')
                       or patch['geometry'].get('normal')), None)
        return {'dimensionality': '2D',
                'thickness': (2.0 * volume / area
                              if volume and area > 0.0 else None),
                'normal': normal, 'axis': None, 'angleDegrees': None,
                'patches': refs(empties)}
    return {'dimensionality': '2D' if flat else '3D',
            'thickness': None, 'normal': None, 'axis': None,
            'angleDegrees': None, 'patches': []}


def _line_point(n1, c1, n2, c2, direction):
    """The point of the line two planes meet in that is nearest their
    centres' middle. Each plane is given by its normal and a point on it."""
    import numpy as np

    middle = [(a + b) / 2.0 for a, b in zip(c1, c2)]
    try:
        point = np.linalg.solve(
            np.array([n1, n2, direction], dtype=float),
            np.array([_dot(n1, c1), _dot(n2, c2), _dot(direction, middle)]))
    except np.linalg.LinAlgError:
        return None
    return [float(value) for value in point]


def _verification(relation, failures) -> tuple[str, str]:
    reasons = [item.get('message', '') for item in failures
               if item.get('relation') == relation.get('id')]
    if relation.get('coupled') is True and not reasons:
        return VERIFIED, ''
    if relation.get('coupled') is False or reasons:
        said = ' '.join(reason for reason in reasons if reason)
        # DP-6975. A failed relation always says why.
        return FAILED, said or ('The exported mesh does not couple the two '
                                'sides of this relation.')
    return NOT_CHECKED, ('The exported mesh was not checked against this '
                         'relation.')


#: DP-6975. How far apart two nodes of an SU2 pair may be and still be the
#: same place, as a fraction of the mesh's bounding-box diagonal; and how far
#: the two sides' areas may differ, as a fraction of the larger.
SU2_PAIR_NODE_TOLERANCE = 1e-6
SU2_PAIR_AREA_TOLERANCE = 1e-5
#: The failure code of an SU2 pair whose two markers do not match.
SU2_PAIR_MISMATCH = 'su2_pair_mismatch'


def verify_su2_relations(document: dict, su2_path) -> None:
    """DP-6975. Measure each jump and periodic pair of an SU2 manifest.

    An SU2 relation is never coupled (markers are not coupling, so
    ``coupled`` stays ``False``), and the coupling test of
    :func:`_verification` would call every one failed, with no reason. What
    the file can be checked for is the geometry of the two markers:

    * a jump surface's two sides have the same faces' count and area, and
      every node of each side has a node of the other at the same place;
    * a periodic pair's two sides have the same count and area, and the
      nodes of one, moved by the pair's translation or rotation (either way
      round), each land on a node of the other.

    Each relation then reads ``verified``, ``failed`` with the reason (also a
    ``su2_pair_mismatch`` failure of the export), or ``notChecked`` with the
    reason it could not be measured.
    """
    relations = [relation for relation in document.get('relations') or ()
                 if relation.get('kind') in (JUMP, v1.PERIODIC)]
    if not relations:
        return
    error = ''
    try:
        from foammesh.core.export.su2_reader import Su2ReadError, parse_su2
        mesh = parse_su2(su2_path)
    except (Su2ReadError, OSError, ValueError) as caught:
        mesh, error = None, str(caught)
    validation = document.setdefault('validation', {})
    failures = validation.setdefault('failures', [])
    for relation in relations:
        earlier = [item.get('message', '') for item in failures
                   if item.get('relation') == relation.get('id')
                   and item.get('message')]
        if mesh is None:
            status, reason = NOT_CHECKED, (
                f'The SU2 file could not be read to measure the pair: {error}')
        else:
            status, reason = _su2_pair(mesh, relation)
            if status == FAILED:
                failures.append({
                    'code': SU2_PAIR_MISMATCH,
                    'message': f'{_pair_label(relation)}: {reason}',
                    'relation': relation.get('id')})
                validation['status'] = 'failed'
        if earlier:
            said = earlier + ([reason] if status == FAILED else [])
            status, reason = FAILED, ' '.join(said)
        relation['verification'] = status
        relation['verificationReason'] = reason


def _pair_label(relation) -> str:
    word = 'Jump surface' if relation.get('kind') == JUMP else 'Periodic pair'
    return f'{word} {relation.get("name") or relation.get("id")}'


def _side_marker(relation, side: str) -> str:
    if relation.get('kind') == JUMP:
        block = relation.get('jumpSurface') or {}
        return str(block.get('ownerPatch' if side == 'owner'
                             else 'neighbourPatch') or '')
    found = relation.get(side)
    found = found[0] if isinstance(found, list) and found else found
    return str((found or {}).get('solverName') or '') if isinstance(
        found, dict) else ''


def _su2_pair(mesh, relation) -> tuple[str, str]:
    """``(status, reason)`` of one SU2 pair, measured on *mesh*."""
    import numpy as np

    owner, neighbour = (_side_marker(relation, side)
                        for side in ('owner', 'neighbour'))
    if not (owner and neighbour):
        return NOT_CHECKED, ('The relation names no marker for one of its '
                             'sides, so the pair was not measured.')
    missing = [name for name in (owner, neighbour)
               if not mesh.markers.get(name)]
    if missing:
        return FAILED, ('the SU2 file holds no face of the marker'
                        + ('s ' if len(missing) > 1 else ' ')
                        + ' or '.join(missing) + '.')
    points = np.zeros((len(mesh.points), 3))
    raw = np.asarray(mesh.points, dtype=float)
    points[:, :raw.shape[1]] = raw[:, :3]
    faces = {name: mesh.markers[name] for name in (owner, neighbour)}
    counts = {name: len(found) for name, found in faces.items()}
    if counts[owner] != counts[neighbour]:
        return FAILED, (f'its markers have different numbers of faces '
                        f'({owner} {counts[owner]}, {neighbour} '
                        f'{counts[neighbour]}).')

    def area(found):
        total = 0.0
        for _kind, nodes in found:
            corners = points[list(nodes)]
            if len(corners) == 2:                    # a 2-D mesh's edge
                total += float(np.linalg.norm(corners[1] - corners[0]))
                continue
            for k in range(1, len(corners) - 1):
                total += 0.5 * float(np.linalg.norm(np.cross(
                    corners[k] - corners[0], corners[k + 1] - corners[0])))
        return total

    areas = {name: area(found) for name, found in faces.items()}
    larger = max(areas.values())
    if larger > 0.0 and abs(areas[owner] - areas[neighbour])             > SU2_PAIR_AREA_TOLERANCE * larger:
        return FAILED, (f'its markers have different areas ({owner} '
                        f'{areas[owner]:.9g}, {neighbour} '
                        f'{areas[neighbour]:.9g}).')
    nodes = {name: points[sorted({int(node) for _kind, found_nodes in found
                                  for node in found_nodes})]
             for name, found in faces.items()}
    diagonal = float(np.linalg.norm(points.max(axis=0) - points.min(axis=0)))
    tolerance = SU2_PAIR_NODE_TOLERANCE * max(diagonal, 1e-30)
    moves = _pair_moves(relation)
    if moves is None:
        transform = (relation.get('transform') or {}).get('transform')
        return NOT_CHECKED, (f'The pair\'s transform ({transform or "none"}) '
                             'is not a translation or a rotation, so its '
                             'nodes were not matched.')
    from scipy.spatial import cKDTree

    trees = {name: cKDTree(found) for name, found in nodes.items()}
    best = None
    for words, move in moves:
        far = 0
        for start, end, forward in ((owner, neighbour, True),
                                    (neighbour, owner, False)):
            moved = move(nodes[start], forward)
            distance, _index = trees[end].query(moved)
            far += int((distance > tolerance).sum())
        if far == 0:
            return VERIFIED, ''
        if best is None or far < best[0]:
            best = (far, words)
    far, words = best
    total = len(nodes[owner]) + len(nodes[neighbour])
    return FAILED, (f'{far} of the {total} nodes of {owner} and {neighbour} '
                    f'have no node of the other side within {tolerance:.3g} '
                    f'm{words}.')


def _pair_moves(relation):
    """The ways one side of *relation* is carried onto the other:
    ``[(words, move(points, forward))]``, or ``None`` for a transform this
    check cannot apply."""
    import numpy as np

    if relation.get('kind') == JUMP:
        return [('', lambda found, _forward: found)]
    transform = relation.get('transform') or {}
    word = str(transform.get('transform') or '').lower()

    def vector(key):
        value = transform.get(key)
        try:
            found = np.asarray(value, dtype=float).reshape(3)
        except (TypeError, ValueError):
            return None
        return found

    if word in ('translational', 'translation'):
        shift = vector('translation')
        if shift is None:
            return None
        return [(' after the translation',
                 lambda found, forward: found + (shift if forward
                                                 else -shift)),
                (' after the reverse translation',
                 lambda found, forward: found + (-shift if forward
                                                 else shift))]
    if word in ('rotational', 'rotation'):
        centre, axis = vector('rotationCentre'), vector('rotationAxis')
        try:
            angle = math.radians(float(transform.get('rotationAngleDegrees')))
        except (TypeError, ValueError):
            return None
        if centre is None or axis is None or not np.linalg.norm(axis):
            return None
        axis = axis / np.linalg.norm(axis)

        def rotate(found, theta):
            relative = found - centre
            cos, sin = math.cos(theta), math.sin(theta)
            return (centre + relative * cos + np.cross(axis, relative) * sin
                    + np.outer(relative @ axis, axis) * (1.0 - cos))

        return [(' after the rotation',
                 lambda found, forward: rotate(found, angle if forward
                                               else -angle)),
                (' after the reverse rotation',
                 lambda found, forward: rotate(found, -angle if forward
                                               else angle))]
    return None


def _patch_geometry(found) -> dict | None:
    if not found:
        return None
    return {'area': float(found['area']), 'normal': found['normal'],
            'axis': found.get('axis'), 'centre': found['centre'],
            'planar': bool(found['planar']),
            'planarDeviation': found['planarDeviation'],
            'boundingBox': found['boundingBox']}


#: The namespace of zone ids (a fixed UUID, so an id is the same on every
#: machine and in every FoamMesh build).
ZONE_ID_NAMESPACE = uuid.UUID('5f0b7a52-3a4e-4d0c-9a51-6f6d5a0e2c11')


def zone_id(zone: dict) -> str:
    """A stable id for a zone of the exported mesh.

    Made from what identifies the zone across exports of the same case: its
    region, its kind and the authored surfaces it came from (their
    ``patchUuid``s, which survive a rename), or its name when it came from
    no surface. A UUID 5, so FoamFlow can follow it as it follows a patch's
    ``patchUuid`` (part 3, G7).
    """
    sources = sorted(str(item.get('patchUuid')) for item in
                     zone.get('sources') or () if item.get('patchUuid'))
    key = '|'.join([str(zone.get('region') or ''), str(zone.get('kind') or ''),
                    ','.join(sources) if sources
                    else 'name:' + str(zone.get('name') or '')])
    return str(uuid.uuid5(ZONE_ID_NAMESPACE, key))


def _region_record(regions, name: str, count: int) -> dict:
    """The project's record of region *name*; a one-region export takes
    the one record there is, as the version 1 builder does."""
    regions = regions or {}
    if name in regions:
        return regions[name] or {}
    if count == 1 and len(regions) == 1:
        return next(iter(regions.values())) or {}
    return {}


def _setup_material(setup, name: str, count: int):
    """DP-6668 (FM-7). The material name ``setup.regions[]`` gives region
    *name*, or ``None``.

    A FoamCAD load resolves each body of the set-up block to the region it
    made (``regionName``, ``foamcad_apply._setup_document``); a body that is
    a cell zone inside a region (``cellZone``) is not that region. A
    one-region export takes the one region row there is, as
    :func:`_region_record` does. FoamCAD sends ``material`` as a name (an
    object is read for its ``name``); ``null`` when the body has none.
    """
    rows = [row for row in ((setup or {}).get('regions') or ())
            if isinstance(row, dict) and not row.get('cellZone')]
    row = next((row for row in rows
                if str(row.get('regionName') or '') == name), None)
    if row is None and count == 1 and len(rows) == 1:
        row = rows[0]
    value = (row or {}).get('material')
    if isinstance(value, dict):
        value = value.get('name')
    value = str(value).strip() if value is not None else ''
    return value or None


def _written_regions(value, words):
    """DP-7743. *value*, a set-up block, naming each region as the exported
    mesh names it: the block was filled with the names the project shows."""
    if not words:
        return value
    if isinstance(value, dict):
        return {key: (words.get(item, item)
                      if key in ('region', 'regionName')
                      and isinstance(item, str)
                      else _written_regions(item, words))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_written_regions(item, words) for item in value]
    return value


def point_zones(case_root) -> list[dict]:
    """The point zones of every region of the exported case."""
    found = []
    for name, poly_mesh, _kind in v1.mesh_regions(Path(case_root)):
        for zone in v1.read_zones(poly_mesh, 'pointZones'):
            found.append({'region': name, 'name': zone['name'],
                          'kind': 'pointZone', 'size': zone['size'],
                          'sources': []})
    return found


def _zone_interface(relation: dict, zones) -> None:
    """DP-6678. A cell-zone body's interface, as version 2 writes it.

    The version 1 relation holds ``zoneInterface`` (the form, the region,
    the cell zone and the face zone by name, the two patches of a split
    one). Here the two zones gain their ids, and the relation's kind says
    what it is in the mesh: ``slidingInterface`` when its faces are split
    into the ``nonConformalCyclic`` pair, or the zone is a rotating part
    whose faces were left internal (enough for MRF). A porous body's keeps
    the kind it was authored with; ``zoneInterface`` says it lies inside
    one region.
    """
    block = relation.get('zoneInterface')
    if not isinstance(block, dict):
        return
    for key, kind in (('cellZone', 'cellZone'), ('faceZone', 'faceZone')):
        held = block.get(key)
        name = held.get('name') if isinstance(held, dict) else held
        found = next((zone for zone in zones
                      if zone.get('region') == block.get('region')
                      and zone.get('kind') == kind
                      and zone.get('name') == name), None)
        block[key] = {'name': name,
                      'id': found.get('id') if found is not None else None}
    if (block.get('form') == v1.FORM_NON_CONFORMAL
            or block.get('purpose') == 'rotating'):
        relation['authoredKind'] = relation.get('kind')
        relation['kind'] = SLIDING_INTERFACE


#: DP-6678 (R19). How far the two patches of a jump surface may differ and
#: still be the two sides of one surface: their areas by this fraction, and
#: their centres by this fraction of the square root of the area.
JUMP_PAIR_TOLERANCE = 1e-5


def _jump_surface(relation: dict, zones, patches, validation: dict) -> None:
    """DP-6678 (R19). A jump surface's pair, as version 2 writes it.

    The version 1 relation holds ``jumpSurface`` (the kind, the form, the
    region, the face zone and the two patches by name). Here the face zone
    gains its id, the block gains the area, the centre and the normal
    measured on the owner patch, and the pair is held to R19's check: both
    patches coincide and have equal area. A pair that does not is a failure
    of the export's final check.
    """
    block = relation.get('jumpSurface')
    if not isinstance(block, dict):
        return
    region = block.get('region')
    held = block.get('faceZone')
    if isinstance(held, dict):
        found = next((zone for zone in zones
                      if zone.get('region') == region
                      and zone.get('kind') == 'faceZone'
                      and zone.get('name') == held.get('name')), None)
        block['faceZone'] = {
            'name': held.get('name'),
            'id': found.get('id') if found is not None else None}
    measured = []
    for key in ('ownerPatch', 'neighbourPatch'):
        patch = next((item for item in patches
                      if item.get('region') == region
                      and item.get('name') == block.get(key)), None)
        measured.append((patch or {}).get('geometry'))
    first, second = measured
    block.update({'area': None, 'centre': None, 'normal': None})
    if first:
        block.update({'area': first.get('area'),
                      'centre': first.get('centre'),
                      'normal': first.get('normal')})
    if not (first and second) or relation.get('coupled') is not True:
        return
    area = max(float(first.get('area') or 0.0),
               float(second.get('area') or 0.0))
    said = ''
    if area > 0.0 and abs(float(first['area']) - float(second['area'])) \
            > JUMP_PAIR_TOLERANCE * area:
        said = (f'its two patches have different areas '
                f'({block["ownerPatch"]} {first["area"]:.9g}, '
                f'{block["neighbourPatch"]} {second["area"]:.9g})')
    elif first.get('centre') and second.get('centre') and math.dist(
            first['centre'], second['centre']) \
            > JUMP_PAIR_TOLERANCE * math.sqrt(area):
        said = ('its two patches do not coincide (their centres are '
                f'{math.dist(first["centre"], second["centre"]):.9g} m '
                'apart)')
    if said:
        relation['coupled'] = False
        validation.setdefault('failures', []).append({
            'code': 'jump_pair_not_coincident',
            'message': f'Jump surface {relation.get("name")}: {said}, so '
                       'they are not the two sides of one surface.',
            'relation': relation.get('id')})
        validation['status'] = 'failed'


def _resolve_jump_surfaces(setup: dict, relations) -> None:
    """DP-6678 (R19). Resolve each ``setup.jumpSurfaces`` row to its pair.

    A row names its surface by ``patchUuid`` (set at the FoamCAD load). It
    gains the relation, the region and the two patches the surface was
    exported as, the form, and the area, the centre and the normal measured
    from the mesh (they replace the ones the CAD model stated; the
    thickness FoamCAD sent stays as it is). A jump surface made by hand has
    no row yet: it gets one, with ``source`` ``foammesh``. No pressure
    rise, curve or coefficient: FoamMesh holds none.

    ``edited`` of a row FoamCAD sent is true once the surface no longer
    holds what the load wrote: a kind other than the model's, or a form
    other than the conformal one every load gives (the model states no
    form). A row made here is all the person's and says ``false``.
    """
    found = [(relation, relation['jumpSurface']) for relation in relations
             if isinstance(relation.get('jumpSurface'), dict)]
    rows = setup.get('jumpSurfaces')
    if not found and not isinstance(rows, list):
        return
    if not isinstance(rows, list):
        rows = setup['jumpSurfaces'] = []
    by_uuid = {str(item.get('patchUuid')): item for item in rows
               if isinstance(item, dict) and item.get('patchUuid')}
    for relation, block in found:
        token = str(block.get('patchUuid') or '')
        row = by_uuid.get(token)
        if row is None:
            row = {'patchUuid': token or None,
                   'surfaceName': relation.get('name'),
                   'thickness': None, 'source': 'foammesh',
                   'edited': False}
            rows.append(row)
        elif str(row.get('source') or '') == 'foamcad':
            stated = str(row.get('kind') or '')
            row['edited'] = bool(
                row.get('edited')
                or (stated and str(block.get('kind') or '') != stated)
                or str(block.get('form') or 'conformal') != 'conformal')
        row.update({
            'kind': block.get('kind'),
            'relationId': relation.get('id'),
            'region': block.get('region'),
            'regionName': block.get('region'),
            'form': block.get('form'),
            'patches': [block.get('ownerPatch'),
                        block.get('neighbourPatch')],
            'ownerPatch': block.get('ownerPatch'),
            'neighbourPatch': block.get('neighbourPatch'),
            'coupledPatches': dict(block.get('coupledPatches') or {}),
            'faceZone': (dict(block['faceZone'])
                         if isinstance(block.get('faceZone'), dict)
                         else None),
            'measured': block.get('area') is not None})
        if row['measured']:
            # Measured on the mesh; they replace what the CAD model stated.
            row.update({'area': block.get('area'),
                        'centre': block.get('centre'),
                        'normal': block.get('normal')})
        for key in ('area', 'centre', 'normal', 'thickness'):
            row.setdefault(key, None)


def body_region_names(db, source_case=None) -> dict:
    """``{body id (regionUuid): mesh region name}`` of the project's bodies.

    DP-6678. For a body a person made a region of its own: the region of
    the mesh it is, by the one reading the meshers use (``body_regions``).
    """
    try:
        from foammesh.core.geometry.body_regions import body_regions

        document = v1.project_document(db) or {}
        geometry = document.get('geometry') or {}
        words = v1.written_words(v1._region_records(db))       # DP-7743
        found = {}
        for key, name in body_regions(document, source_case).items():
            row = geometry.get(str(key))
            uuid = str(row.get('regionUuid') or '') if isinstance(
                row, dict) else ''
            if uuid and name:
                found[uuid] = words.get(str(name), str(name))
        return found
    except Exception:  # noqa: BLE001 - the part then names no region
        return {}


def _resolve_rotating_parts(setup: dict, relations, exported=(),
                            bodies=None) -> None:
    """DP-6678. Name the cell zone each rotating part is in the mesh.

    A part names its body by ``regionUuid`` (set at the FoamCAD load); the
    relation of that body's interface says the region and the cell zone it
    was exported as. The centre (``origin``) and the axis stay as they
    are: CAD data, and no motion.

    ``region`` and ``regionName`` both say the region of the exported mesh
    the part is in, whatever the load named: the one region of a one-region
    export; for a body a person made a region of its own (*bodies*:
    ``{body id: mesh region name}``), that region.
    """
    exported = [str(name) for name in exported or ()]
    only = exported[0] if len(exported) == 1 else None
    parts = setup.get('rotatingParts')
    if not isinstance(parts, list):
        return
    by_body = {}
    for relation in relations:
        block = relation.get('zoneInterface')
        if isinstance(block, dict) and block.get('regionUuid'):
            by_body[str(block['regionUuid'])] = (relation, block)
    for part in parts:
        if not isinstance(part, dict):
            continue
        found = by_body.get(str(part.get('regionUuid') or ''))
        if found is None:
            # Not a cell zone in this mesh (the person made the body a
            # region of its own): the name the load gave says nothing here.
            if 'cellZone' in part:
                part['cellZone'] = None
            region = only or (bodies or {}).get(
                str(part.get('regionUuid') or ''))
            # A part that names no body and no region is carried as given.
            named = (part.get('regionUuid') or 'region' in part
                     or 'regionName' in part)
            if region and named and (not exported or region in exported):
                part['region'] = part['regionName'] = region
            continue
        relation, block = found
        part['region'] = block.get('region')
        if part['region']:
            part['regionName'] = part['region']
        part['cellZone'] = dict(block.get('cellZone') or {})
        part['relationId'] = part.get('relationId') or relation.get('id')


def extra_check_warnings(check_mesh) -> list[str]:
    """One sentence for each failure only an extra checkMesh check raised.

    DP-6678. ``meshDetails.checkMesh.meshOk`` says whether the checks plain
    ``checkMesh`` runs pass. A check run only with ``-allGeometry`` or
    ``-allTopology`` (concave cells and the like) does not turn it false; it
    is named here, with the region and the line checkMesh printed.
    """
    lines = []
    for item in (check_mesh or {}).get('extraChecksFailed') or ():
        if not isinstance(item, dict) or not item.get('check'):
            continue
        detail = str(item.get('detail') or '').strip().rstrip('.')
        lines.append(
            f'checkMesh extra check failed: {item["check"]} '
            f'({item.get("option") or "an extra check"}), region '
            f'{item.get("region") or "region0"}'
            + (f': {detail}' if detail else '')
            + '. Plain checkMesh does not run this check, and meshOk does '
              'not count it.')
    # DP-8911. checkMesh ended before it could judge the mesh.
    lines.extend(f'checkMesh: {line}'
                 for line in (check_mesh or {}).get('stopped') or ())
    return lines


def upgrade(document: dict, *, details: dict | None = None,
            setup: dict | None = None, couplings=None,
            check_mesh: dict | None = None,
            layers: dict | None = None, root: str = OPENFOAM_ROOT,
            regions: dict | None = None,
            body_regions: dict | None = None,
            body_zones: dict | None = None) -> dict:
    """The version 2 manifest made from a version 1 *document*.

    *details* is ``{region name: mesh_details.measure(...)}``; a region not
    in it is written as not measured. *layers* is ``{region: {patch:
    record}}``. *regions* is the project's region records (``{name:
    {'insidePoint', ...}}``). *body_zones* is what each zone of the
    project's own bodies is for (``setup_export.body_zones``). Nothing of
    *document* is changed.
    """
    details = details or {}
    result = copy.deepcopy(document)
    result['schemaVersion'] = SCHEMA_VERSION
    result['mesh']['root'] = root
    setup = _written_regions(setup, v1.written_words(regions))
    failures = result.get('validation', {}).get('failures') or []

    for region in result['regions']:
        found = details.get(region['name']) or {}
        counts = found.get('counts')
        if counts and counts.get('cells') is not None:
            region['cells'] = counts['cells']
        region.update({
            'counts': counts,
            'volume': found.get('volume'),
            'centre': found.get('centre'),
            'boundingBox': found.get('boundingBox'),
            'cellSize': found.get('cellSize'),
            'insidePoint': (region.get('insidePoint')
                            or _region_record(regions, region['name'],
                                              len(result['regions']))
                            .get('insidePoint')),
            # DP-6668 (FM-7). The material FoamCAD names for the body, in
            # its set-up block; the version 1 region never holds one.
            'material': (_setup_material(setup, region['name'],
                                         len(result['regions']))
                         or region.get('material')),
            'detailLevel': found.get('level', 'none'),
            'notes': list(found.get('notes') or ())})

    for patch in result['patches']:
        found = details.get(patch['region']) or {}
        patch['geometry'] = _patch_geometry(
            (found.get('patches') or {}).get(patch['name']))
        patch['layers'] = ((layers or {}).get(patch['region']) or {}).get(
            patch['name'])

    for zone in result['zones']:
        found = details.get(zone['region']) or {}
        zone['id'] = zone_id(zone)
        zone.setdefault('purpose', None)
        if zone['kind'] == 'cellZone':
            record = (found.get('cellZones') or {}).get(zone['name']) or {}
            zone.update({'cells': record.get('cells', zone.get('size')),
                         'volume': record.get('volume'),
                         'centre': record.get('centre'),
                         'boundingBox': record.get('boundingBox')})
        elif zone['kind'] == 'faceZone':
            record = (found.get('faceZones') or {}).get(zone['name']) or {}
            zone.update({'faces': record.get('faces', zone.get('size')),
                         'area': record.get('area'),
                         'centre': record.get('centre'),
                         'boundingBox': record.get('boundingBox')})
        elif zone['kind'] == 'pointZone':
            zone.update({'points': zone.get('size'), 'centre': None,
                         'boundingBox': None})

    for relation in result['relations']:
        for side in ('owner', 'neighbour'):
            value = relation.get(side)
            relation[side] = (list(value) if isinstance(value, list)
                              else [value] if value else [])
        relation.setdefault('shared', False)
        relation.setdefault('transform', {})
        relation.setdefault('form', None)                    # DP-6678
        relation.setdefault('coverage', None)                # DP-6678
        _jump_surface(relation, result['zones'], result['patches'],
                      result.setdefault('validation', {}))
        failures = result['validation'].get('failures') or []
        relation['verification'], relation['verificationReason'] = \
            _verification(relation, failures)
        _zone_interface(relation, result['zones'])

    measured = [details[region['name']] for region in result['regions']
                if region['name'] in details]
    level = (min((item.get('level', 'none') for item in measured),
                 key=_LEVELS.index) if measured
             and len(measured) == len(result['regions']) else 'none')
    volume = _total(item.get('volume') for item in measured)
    counts = None
    if measured and all(item.get('counts') for item in measured):
        counts = {key: _total(item['counts'].get(key) for item in measured)
                  for key in ('points', 'faces', 'internalFaces', 'cells')}
    notes = []
    if check_mesh is None:
        notes.append('checkMesh was not run on the exported mesh.')
    elif check_mesh.get('source') == 'notRun':
        notes.append('checkMesh was not run on the exported mesh: '
                     + (check_mesh.get('reason') or 'no reason recorded')
                     + '.')
    else:
        # DP-6678. What only the extra checks found is a warning, by name.
        said = result.setdefault('validation', {}).setdefault('warnings', [])
        for line in extra_check_warnings(check_mesh):
            if line not in said:
                said.append(line)
    result['meshDetails'] = {
        'level': level,
        'counts': counts,
        'boundingBox': _union(item.get('boundingBox') for item in measured),
        'volume': volume,
        'checkMesh': check_mesh,
        'notes': notes}
    result['setup'] = copy.deepcopy(setup) if setup else empty_setup()
    result['setup'].setdefault('version', SETUP_VERSION)
    _resolve_rotating_parts(
        result['setup'], result['relations'],
        [region.get('name') for region in result['regions']], body_regions)
    _resolve_jump_surfaces(result['setup'], result['relations'])
    result['couplings'] = [dict(item) for item in couplings or ()]
    result['export'] = _export_block(
        result['patches'], volume,
        flat=any(item.get('dimensions') == 2 for item in details.values()))
    # DP-6668 (R14, R15). Last, because it reads all of the above.
    setup_export.zone_purposes(result, body_zones)
    setup_export.finish(result, details=details, bodies=body_regions)
    return result


def build_openfoam_document(case_root, *, source_case=None, db=None,
                            couplings=None, route: str = '',
                            setup: dict | None = None,
                            check_mesh: dict | None = None,
                            layers: dict | None = None,
                            cell_level: str = 'auto',
                            free_bytes: int | None = None,
                            mesh_layout: dict | None = None,
                            extrusion=()) -> dict:
    """The version 2 manifest of the exported OpenFOAM case at *case_root*.

    The version 1 document of the same case (:func:`handoff
    .build_openfoam_document`: the names, the pairs and the final check),
    with each region's mesh measured where it lies (R13).
    """
    from foammesh.core.mesh import mesh_details

    case_root = Path(case_root)
    document = v1.build_openfoam_document(
        case_root, source_case=source_case, db=db, couplings=couplings,
        route=route, mesh_layout=mesh_layout, extrusion=extrusion)
    matrix = _mesh_frame(source_case)
    if setup is None and db is not None:
        setup = setup_from_project(db, matrix)
    # DP-6668 (R14). The interface of each rotating part is held against its
    # axis while its region's mesh is read.
    about = setup_export.about(setup, document.get('relations'))
    details = {
        name: mesh_details.measure(poly_mesh, cell_level=cell_level,
                                   free_bytes=free_bytes,
                                   about=(*about.get(name, ()),
                                          *about.get('', ())))
        for name, poly_mesh, _kind in v1.mesh_regions(case_root)}
    known = {(zone['region'], zone['kind'], zone['name'])
             for zone in document.get('zones') or ()}
    document['zones'] = list(document.get('zones') or ()) + [
        zone for zone in point_zones(case_root)
        if (zone['region'], zone['kind'], zone['name']) not in known]
    regions = v1._region_records(db) if db is not None else {}
    if matrix is not None:
        # The inside points are the project's, in the geometry's frame.
        regions = {name: {**record, 'insidePoint': setup_data.moved_value(
            setup_data.POINT, record.get('insidePoint'), matrix)}
                   for name, record in regions.items()}
        for region in document.get('regions') or ():
            if region.get('insidePoint'):
                region['insidePoint'] = setup_data.moved_value(
                    setup_data.POINT, region['insidePoint'], matrix)
    return upgrade(document, details=details, setup=setup,
                   couplings=couplings, check_mesh=check_mesh, layers=layers,
                   regions=regions,
                   body_regions=(body_region_names(db, source_case)
                                 if db is not None else None),
                   body_zones=(setup_export.body_zones(
                       v1.project_document(db)) if db is not None else None))


def _mesh_frame(source_case):
    """What the case's mesh was moved by after it was made (4x4), or
    ``None`` when it lies where its geometry does."""
    if source_case is None:
        return None
    from foammesh.core.mesh import transform_record

    try:
        matrix = transform_record.load(source_case)
    except Exception:  # noqa: BLE001 - no record: the mesh was not moved
        return None
    return None if setup_data.is_identity(matrix) else matrix
