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
from pathlib import Path

from foammesh.core.import_export import handoff as v1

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
        'properties': {'version': {'const': SETUP_VERSION}}}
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
        'verification': {'enum': [VERIFIED, FAILED, NOT_CHECKED]},
        'verificationReason': _STR})
    zone = properties['zones']['items']['properties']
    zone.update({
        'purpose': _STR_OR_NULL, 'cells': _INT_OR_NULL, 'faces': _INT_OR_NULL,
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


def setup_from_project(db) -> dict | None:
    """The set-up data the project holds, as the ``setup`` block.

    A FoamCAD load stores the block in the project document
    (``setupData/document``, written by ``foamcad_apply``). ``None`` when
    the project holds none, so the caller writes the empty block.
    """
    import json

    section = (v1.project_document(db) or {}).get('setupData')
    raw = section.get('document') if isinstance(section, dict) else None
    if not raw:
        return None
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    block = stored.get('setup') if isinstance(stored, dict) else None
    if not isinstance(block, dict) or not has_setup(block):
        return None
    block = copy.deepcopy(block)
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


def _export_block(patches, volume) -> dict:
    """3D, 2D or wedge, read from the patch types and their geometry.

    * ``empty`` patches make the mesh 2D. Its thickness is the volume over
      half their area: the front and the back each have the area of the
      section.
    * Two ``wedge`` patches make it an axisymmetric wedge. The axis is the
      line the two planes meet in, and the angle is the one between them.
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
    return {'dimensionality': '3D', 'thickness': None, 'normal': None,
            'axis': None, 'angleDegrees': None, 'patches': []}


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
        return FAILED, ' '.join(reason for reason in reasons if reason)
    return NOT_CHECKED, ('The exported mesh was not checked against this '
                         'relation.')


def _patch_geometry(found) -> dict | None:
    if not found:
        return None
    return {'area': float(found['area']), 'normal': found['normal'],
            'axis': found.get('axis'), 'centre': found['centre'],
            'planar': bool(found['planar']),
            'planarDeviation': found['planarDeviation'],
            'boundingBox': found['boundingBox']}


def upgrade(document: dict, *, details: dict | None = None,
            setup: dict | None = None, couplings=None,
            check_mesh: dict | None = None,
            layers: dict | None = None, root: str = OPENFOAM_ROOT) -> dict:
    """The version 2 manifest made from a version 1 *document*.

    *details* is ``{region name: mesh_details.measure(...)}``; a region not
    in it is written as not measured. *layers* is ``{region: {patch:
    record}}``. Nothing of *document* is changed.
    """
    details = details or {}
    result = copy.deepcopy(document)
    result['schemaVersion'] = SCHEMA_VERSION
    result['mesh']['root'] = root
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
            'insidePoint': region.get('insidePoint'),
            'material': region.get('material'),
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

    for relation in result['relations']:
        for side in ('owner', 'neighbour'):
            value = relation.get(side)
            relation[side] = (list(value) if isinstance(value, list)
                              else [value] if value else [])
        relation.setdefault('shared', False)
        relation.setdefault('transform', {})
        relation['verification'], relation['verificationReason'] = \
            _verification(relation, failures)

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
    result['meshDetails'] = {
        'level': level,
        'counts': counts,
        'boundingBox': _union(item.get('boundingBox') for item in measured),
        'volume': volume,
        'checkMesh': check_mesh,
        'notes': notes}
    result['setup'] = copy.deepcopy(setup) if setup else empty_setup()
    result['setup'].setdefault('version', SETUP_VERSION)
    result['couplings'] = [dict(item) for item in couplings or ()]
    result['export'] = _export_block(result['patches'], volume)
    return result


def build_openfoam_document(case_root, *, source_case=None, db=None,
                            couplings=None, route: str = '',
                            setup: dict | None = None,
                            check_mesh: dict | None = None,
                            layers: dict | None = None,
                            cell_level: str = 'auto',
                            free_bytes: int | None = None) -> dict:
    """The version 2 manifest of the exported OpenFOAM case at *case_root*.

    The version 1 document of the same case (:func:`handoff
    .build_openfoam_document`: the names, the pairs and the final check),
    with each region's mesh measured where it lies (R13).
    """
    from foammesh.core.mesh import mesh_details

    case_root = Path(case_root)
    document = v1.build_openfoam_document(
        case_root, source_case=source_case, db=db, couplings=couplings,
        route=route)
    details = {
        name: mesh_details.measure(poly_mesh, cell_level=cell_level,
                                   free_bytes=free_bytes)
        for name, poly_mesh, _kind in v1.mesh_regions(case_root)}
    if setup is None and db is not None:
        setup = setup_from_project(db)
    return upgrade(document, details=details, setup=setup,
                   couplings=couplings, check_mesh=check_mesh, layers=layers)
