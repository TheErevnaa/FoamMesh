"""Plan 49 SR6: the FoamMesh -> FoamFlow hand-off sidecar and the final check.

A separate step that runs **after** a finished export and changes nothing the
export wrote (Plan 49 section 12 point 5: no exporter is restructured, no new
polyMesh writer). It reads the exported mesh on disk plus FoamMesh's own
records -- the patch-identity sidecar (``core/quality/patch_identity``, the one
identity authority), the project's surface roles and relations
(``db/surface_intent``) and the couplings the mesher recorded
(``couplings.recorded_couplings``) -- and writes one small, versioned JSON file
beside the exported mesh:

* OpenFOAM: ``<exported case>/constant/foammesh_handoff.json``. FoamFlow's
  import resolves every selection to the exported ``constant/`` folder and
  copies only ``regionProperties`` and the ``polyMesh`` folders from it
  (``plans/evidence/plan49/foamflow-inventory/NOTE_FOR_13.md`` A), so that is
  the one place it can find the file; FoamFlow has to copy it itself.
* SU2: ``<name>.foammesh_handoff.json`` beside ``<name>.su2``.

The same step **verifies** the export: every authored role is on disk with the
expected type, every relation is coupled, every coupled patch has its partner
pointing back, the empty non-conformal patches were kept. A mismatch is a
failure recorded in ``validation`` and raised to the export's caller
(:class:`HandoffVerificationError`); it is never passed over in silence.

The document is described by :data:`JSON_SCHEMA` (``schemaVersion`` 1), and in
words in ``plans/evidence/plan49/sr6/SIDECAR.md``. It holds no absolute
machine path: every path is relative to the exported case root (OpenFOAM) or
is the bare file name (SU2).

Nothing here imports Qt, PyFoam or Gmsh.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Iterable, Mapping

from foammesh.core.quality import patch_identity as pid

SCHEMA_ID = 'foammesh-handoff'
SCHEMA_VERSION = 1

#: The OpenFOAM sidecar's name, inside the exported ``constant/``.
OPENFOAM_SIDECAR = 'foammesh_handoff.json'
#: The SU2 sidecar is ``<stem>`` + this, beside the ``.su2`` file.
SU2_SIDECAR_SUFFIX = '.foammesh_handoff.json'

#: OpenFOAM's name for the mesh in ``constant/polyMesh`` of a one-region case.
DEFAULT_REGION = 'region0'
#: DP-6678. The ``kind`` of the record the export stage keeps of a
#: cell-zone body's interface (``zone_split.RECORD_KIND``).
ZONE_INTERFACE = 'zone_interface'

#: The polyMesh files whose checksums identify the exported mesh.
MESH_FILES = ('boundary', 'faces', 'owner', 'neighbour', 'points')

#: The sentence every SU2 export result carries (DP-5765, Plan 49 section 4).
MARKERS_ARE_NOT_COUPLING = (
    'SU2 markers are not coupling: the .su2 file is one zone of named '
    'boundary markers, and no region interface, periodic pair or other '
    'coupling is carried by a marker. Any coupling has to be set in the SU2 '
    'configuration.')

#: Mesh patch types that join a patch to a partner, of those FoamMesh's
#: exports write. (``mapped``/``mappedPatch`` are left out: they may sample
#: one-sidedly.)
_PAIRED_TYPES = ('mappedWall', 'cyclic', 'nonConformalCyclic',
                 'nonConformalMappedWall')

#: ``db/surface_intent`` words, repeated so this module reads plain data.
EXTERNAL = 'externalBoundary'
INTERNAL = 'internalFace'
CONFORMAL = 'regionInterfaceConformal'
NON_CONFORMAL = 'regionInterfaceNonConformal'
BAFFLE = 'blockingBaffle'
#: DP-6678 (R19). The role of a fan or porous surface; the ``kind`` of its
#: relation and of the export's record of its pair of patches
#: (``jump_surfaces.RECORD_KIND``); and the ``origin`` of each patch
#: ``createBaffles`` made of one side of it.
JUMP = 'jumpSurface'
JUMP_RELATION = 'jump'
EXPORT_JUMP_SIDE = 'createBaffles'
PERIODIC = 'periodic'
VALID = 'valid'
#: DP-6678. A relation's ``form``: how its two sides meet in the mesh.
FORM_CONFORMAL = 'conformal'
FORM_NON_CONFORMAL = 'nonConformal'
_FORM_WORDS = {FORM_CONFORMAL: 'conformal', FORM_NON_CONFORMAL: 'non-conformal'}


class HandoffVerificationError(RuntimeError):
    """The exported mesh does not carry what was authored; names each fault.

    Raised after the sidecar is written, so the failures are on disk too.
    """

    def __init__(self, message: str, result: 'HandoffResult'):
        super().__init__(message)
        self.result = result


@dataclass(frozen=True)
class HandoffResult:
    """One sidecar written, and what its validation found."""

    path: Path
    document: dict = field(default_factory=dict)
    #: Relative to the export destination (OpenFOAM: the case root), or
    #: the bare file name (SU2).
    relative_path: str = ''

    @property
    def failures(self) -> list[dict]:
        return list(self.document.get('validation', {}).get('failures') or ())

    @property
    def passed(self) -> bool:
        return not self.failures

    def summary(self) -> dict:
        """What an export result names: the file, its schema, its verdict.

        ``path`` is relative to the export destination for OpenFOAM (the
        case root) and is the bare file name for SU2.
        """
        validation = self.document.get('validation') or {}
        return {
            'path': self.relative_path or self.path.name,
            'schema': SCHEMA_ID,
            'schemaVersion': SCHEMA_VERSION,
            'status': validation.get('status', ''),
            'failures': [item.get('message', '') for item in self.failures],
            # Plan 49 SR8 (DP-6007). The final check's codes, so a caller
            # can act on a fault without parsing its sentence.
            'failure_codes': [item.get('code', '') for item in self.failures],
            'failure_items': [
                {key: value for key, value in item.items()}
                for item in self.failures],
            'warnings': list(validation.get('warnings') or ()),
        }


# --------------------------------------------------------------------------- #
# The schema
# --------------------------------------------------------------------------- #

_STR = {'type': 'string'}
_STR_OR_NULL = {'type': ['string', 'null']}
_INT = {'type': 'integer'}
#: DP-6678. One side of a couple, as createNonConformalCouples reports it.
_COVERAGE_SIDE = {
    'type': 'object', 'required': ['patch', 'faces', 'min', 'average', 'max'],
    'properties': {'patch': _STR, 'faces': _INT,
                   'min': {'type': ['number', 'null']},
                   'average': {'type': ['number', 'null']},
                   'max': {'type': ['number', 'null']}}}
_REF = {'type': 'object', 'required': ['region', 'patch'],
        'properties': {'region': _STR, 'patch': _STR, 'type': _STR}}
_SOURCE = {'type': 'object', 'required': ['patchUuid', 'displayName'],
           'properties': {'patchUuid': _STR_OR_NULL, 'displayName': _STR,
                          'solverName': _STR, 'origin': _STR}}

#: JSON Schema (draft 2020-12) of the sidecar. FoamFlow (SR11) implements
#: against it; ``plans/evidence/plan49/sr6/SIDECAR.md`` explains each field.
JSON_SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    '$id': f'urn:foammesh:{SCHEMA_ID}:{SCHEMA_VERSION}',
    'title': 'FoamMesh hand-off sidecar',
    'type': 'object',
    'required': ['schema', 'schemaVersion', 'producer', 'route', 'target',
                 'mesh', 'regions', 'patches', 'surfaces', 'relations',
                 'zones', 'auxiliaryPatches', 'unsupported', 'validation'],
    'properties': {
        'schema': {'const': SCHEMA_ID},
        'schemaVersion': {'const': SCHEMA_VERSION},
        'producer': {'type': 'object', 'required': ['application', 'version'],
                     'properties': {'application': _STR, 'version': _STR,
                                    'exportedAt': _STR,
                                    'identityVersion': _INT}},
        'route': {'enum': ['snappy', 'gmsh', 'unknown']},
        'target': {'enum': ['openfoam', 'su2']},
        'mesh': {
            'type': 'object', 'required': ['format', 'lengthUnit', 'files',
                                           'revision'],
            'properties': {
                'format': {'enum': ['openfoam-polyMesh', 'su2']},
                'lengthUnit': {'const': 'm'},
                'files': {'type': 'object', 'additionalProperties': {
                    'type': 'object', 'required': ['sha256', 'bytes'],
                    'properties': {'sha256': _STR, 'bytes': _INT}}},
                'revision': _STR,
            }},
        'regions': {'type': 'array', 'items': {
            'type': 'object', 'required': ['name', 'fluidSolid', 'meshPath'],
            'properties': {
                'name': _STR, 'id': _STR_OR_NULL,
                'fluidSolid': {'enum': ['fluid', 'solid', 'unknown']},
                'meshPath': _STR, 'cells': {'type': ['integer', 'null']}}}},
        'patches': {'type': 'array', 'items': {
            'type': 'object',
            'required': ['region', 'name', 'type', 'nFaces', 'origin',
                         'sources', 'purpose', 'parameters'],
            'properties': {
                'region': _STR, 'name': _STR, 'type': _STR, 'nFaces': _INT,
                'startFace': {'type': ['integer', 'null']},
                'origin': {'enum': [
                    pid.EXPORT_PUBLISHED, pid.EXPORT_BAFFLE_SECOND_SIDE,
                    pid.EXPORT_COUPLING, pid.EXPORT_COUPLING_ERROR,
                    pid.EXPORT_REGION_SPLIT, pid.EXPORT_UNIDENTIFIED,
                    EXPORT_JUMP_SIDE]},
                'identity': _STR, 'side': _STR, 'basedOn': _STR,
                'auxiliary': {'type': 'boolean'},
                'sources': {'type': 'array', 'items': _SOURCE},
                'role': _STR_OR_NULL, 'purpose': _STR_OR_NULL,
                'purposeSource': _STR_OR_NULL,
                'relationIds': {'type': 'array', 'items': _STR},
                'parameters': {'type': 'object',
                               'additionalProperties': _STR}}}},
        'surfaces': {'type': 'array', 'items': {
            'type': 'object', 'required': ['patchUuid', 'displayName',
                                           'exportedPatches'],
            'properties': {'patchUuid': _STR, 'displayName': _STR,
                           'solverName': _STR, 'role': _STR_OR_NULL,
                           'purpose': _STR_OR_NULL,
                           'meshPatchType': _STR_OR_NULL,
                           'exportedPatches': {'type': 'array',
                                               'items': _REF},
                           'faceZones': {'type': 'array', 'items': _STR}}}},
        'relations': {'type': 'array', 'items': {
            'type': 'object', 'required': ['id', 'kind', 'state', 'owner',
                                           'neighbour', 'coupled'],
            'properties': {
                'id': _STR, 'name': _STR,
                'kind': {'enum': [CONFORMAL, NON_CONFORMAL, PERIODIC,
                                  JUMP_RELATION]},
                # DP-6678 (R19). A jump surface's relation: its kind, and
                # the pair of patches its faces were split into.
                'jumpKind': {'enum': ['fan', 'porous', None]},
                'jumpSurface': {
                    'type': 'object',
                    'required': ['kind', 'form', 'region', 'ownerPatch',
                                 'neighbourPatch'],
                    'properties': {
                        'kind': {'enum': ['fan', 'porous', None]},
                        'form': {'enum': [FORM_CONFORMAL,
                                          FORM_NON_CONFORMAL]},
                        'region': _STR, 'patchUuid': _STR_OR_NULL,
                        'faceZone': {'type': ['object', 'null']},
                        'ownerPatch': _STR, 'neighbourPatch': _STR,
                        'coupledPatches': {'type': 'object',
                                           'additionalProperties': _STR}}},
                'state': _STR, 'coupled': {'type': ['boolean', 'null']},
                'transform': {'type': 'object'},
                # DP-6678. How the two sides meet in the exported mesh. A
                # periodic pair always says: ``conformal`` is a ``cyclic``
                # pair, ``nonConformal`` a ``nonConformalCyclic`` pair. A
                # region interface repeats its kind.
                'form': {'enum': [FORM_CONFORMAL, FORM_NON_CONFORMAL, None]},
                # DP-6678. What createNonConformalCouples reported when it
                # joined the two sides of a non-conformal couple: how many
                # face-to-face couplings it made, and for each side the
                # lowest, the average and the highest share of a face's
                # area that is joined (1 is all of it). ``low`` says the
                # average of a side is under ``threshold``. ``null`` for a
                # relation that utility did not make (a conformal one), or
                # did not report on.
                'coverage': {
                    'type': ['object', 'null'],
                    'required': ['couplings', 'low', 'threshold', 'source',
                                 'target'],
                    'properties': {
                        'couplings': _INT, 'low': {'type': 'boolean'},
                        'threshold': {'type': 'number'},
                        'source': _COVERAGE_SIDE, 'target': _COVERAGE_SIDE}},
                'owner': {'type': 'object'}, 'neighbour': {'type': 'object'},
                'exportedPatches': {'type': 'array', 'items': _REF}}}},
        'zones': {'type': 'array', 'items': {
            'type': 'object', 'required': ['region', 'name', 'kind'],
            'properties': {'region': _STR, 'name': _STR,
                           'kind': {'enum': ['faceZone', 'cellZone',
                                             'pointZone']},
                           'size': {'type': ['integer', 'null']},
                           'sources': {'type': 'array', 'items': _SOURCE}}}},
        'auxiliaryPatches': {'type': 'array', 'items': _REF},
        'unsupported': {'type': 'array', 'items': {'type': 'object'}},
        # DP-7074. Optional, information only: the exported mesh is the
        # joined one (``decomposed`` false), whatever the run meshed on.
        'meshLayout': {
            'type': 'object',
            'required': ['decomposed', 'meshedOnCores'],
            'properties': {'decomposed': {'const': False},
                           'meshedOnCores': _INT,
                           'decompositionMethod': _STR_OR_NULL}},
        'validation': {
            'type': 'object', 'required': ['status', 'failures'],
            'properties': {
                'status': {'enum': ['passed', 'failed']},
                'checkedAgainst': _STR,
                'failures': {'type': 'array', 'items': {
                    'type': 'object', 'required': ['code', 'message']}},
                'warnings': {'type': 'array', 'items': _STR},
                'unresolved': {'type': 'array', 'items': {'type': 'object'}},
                'sharedValidation': {}}},
    },
}


def schema_problems(document, schema=None) -> list[str]:
    """Structural problems of *document* against :data:`JSON_SCHEMA`.

    A small reader of the schema's ``required``/``type``/``enum``/``const``
    keywords -- enough for this product's own tests and for a reader with no
    JSON Schema library. It is not a general validator. *schema* replaces
    :data:`JSON_SCHEMA`: the version 2 manifest inside a ``.foammesh`` is
    checked against its own (``handoff_v2.JSON_SCHEMA``).
    """
    problems: list[str] = []

    def kind_ok(value, expected) -> bool:
        names = expected if isinstance(expected, list) else [expected]
        checks = {'object': lambda v: isinstance(v, dict),
                  'array': lambda v: isinstance(v, list),
                  'string': lambda v: isinstance(v, str),
                  'integer': lambda v: isinstance(v, int)
                  and not isinstance(v, bool),
                  'number': lambda v: isinstance(v, (int, float))
                  and not isinstance(v, bool),
                  'boolean': lambda v: isinstance(v, bool),
                  'null': lambda v: v is None}
        return any(checks[name](value) for name in names)

    def walk(value, schema, where):
        if 'const' in schema and value != schema['const']:
            problems.append(f'{where}: expected {schema["const"]!r}')
            return
        if 'enum' in schema and value not in schema['enum']:
            problems.append(f'{where}: {value!r} is not one of '
                            f'{schema["enum"]}')
            return
        if 'type' in schema and not kind_ok(value, schema['type']):
            problems.append(f'{where}: expected {schema["type"]}')
            return
        if isinstance(value, dict):
            for key in schema.get('required', ()):
                if key not in value:
                    problems.append(f'{where}: missing {key}')
            for key, sub in (schema.get('properties') or {}).items():
                if key in value:
                    walk(value[key], sub, f'{where}.{key}')
            extra = schema.get('additionalProperties')
            if isinstance(extra, dict):
                known = schema.get('properties') or {}
                for key, item in value.items():
                    if key not in known:
                        walk(item, extra, f'{where}.{key}')
        if isinstance(value, list) and isinstance(schema.get('items'), dict):
            for index, item in enumerate(value):
                walk(item, schema['items'], f'{where}[{index}]')

    walk(document, JSON_SCHEMA if schema is None else schema, '$')
    return problems


# --------------------------------------------------------------------------- #
# Reading an OpenFOAM mesh on disk
# --------------------------------------------------------------------------- #

def _existing(path: Path) -> Path | None:
    if path.is_file():
        return path
    compressed = path.with_name(path.name + '.gz')
    return compressed if compressed.is_file() else None


def _read_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    return gzip.decompress(data) if path.suffix == '.gz' else data


def _strip_comments(text: str) -> str:
    text = re.sub(r'/\*.*?\*/', ' ', text, flags=re.DOTALL)
    return re.sub(r'//[^\n]*', ' ', text)


def _after_header(text: str) -> str:
    match = re.search(r'FoamFile\s*\{', text)
    if not match:
        return text
    depth, index = 1, match.end()
    while index < len(text) and depth:
        if text[index] == '{':
            depth += 1
        elif text[index] == '}':
            depth -= 1
        index += 1
    return text[index:]


def _statements(body: str) -> dict[str, str]:
    """``key value;`` statements of one flat dictionary body."""
    entries: dict[str, str] = {}
    depth, start = 0, 0
    for index, char in enumerate(body):
        if char in '({':
            depth += 1
        elif char in ')}':
            depth -= 1
        elif char == ';' and depth == 0:
            statement = body[start:index].strip()
            start = index + 1
            if not statement:
                continue
            parts = statement.split(None, 1)
            entries[parts[0]] = (re.sub(r'\s+', ' ', parts[1]).strip()
                                 if len(parts) > 1 else '')
    return entries


def parse_boundary(text: str) -> list[dict]:
    """The patches of a ``polyMesh/boundary`` file, in order.

    Each is ``{'name': ..., <key>: <value text>, ...}``; ``nFaces`` and
    ``startFace`` are integers.
    """
    body = _after_header(_strip_comments(text))
    open_list = body.find('(')
    if open_list < 0:
        return []
    patches = []
    depth, index, word_start = 0, open_list + 1, None
    name = ''
    while index < len(body):
        char = body[index]
        if char == '{':
            if depth == 0:
                name = body[word_start:index].split()[-1] \
                    if word_start is not None else ''
                body_start = index + 1
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                entry = _statements(body[body_start:index])
                record = {'name': name, **entry}
                for key in ('nFaces', 'startFace'):
                    try:
                        record[key] = int(entry.get(key, ''))
                    except ValueError:
                        record[key] = None
                patches.append(record)
                word_start = index + 1
        elif char == ')' and depth == 0:
            break
        elif depth == 0 and word_start is None and not char.isspace():
            word_start = index
        index += 1
    return patches


def read_boundary(poly_mesh: Path) -> list[dict]:
    path = _existing(Path(poly_mesh) / 'boundary')
    if path is None:
        return []
    return parse_boundary(_read_bytes(path).decode('utf-8', 'replace'))


def parse_region_properties(text: str) -> dict[str, str]:
    """``{region: 'fluid' | 'solid' | <other list name>}``, in file order."""
    body = _after_header(_strip_comments(text))
    match = re.search(r'\bregions\s*\((.*)\)\s*;', body, re.DOTALL)
    if not match:
        return {}
    result: dict[str, str] = {}
    for kind, names in re.findall(r'(\w+)\s*\(([^()]*)\)', match.group(1)):
        for name in names.split():
            result[name] = kind
    return result


#: A zone entry: its name on a line of its own, ``{``, then either a
#: ``type`` line (the zones FoamMesh's own writers add) or straight away its
#: label list. OpenFOAM 13 writes no ``type`` line, so the face zone
#: snappyHexMesh made for an internal face was read as no zone at all
#: (DP-6067).
_ZONE = re.compile(
    rb'(?m)^[ \t]*([^\s{}();/]+)[ \t]*\r?\n[ \t]*\{[ \t]*\r?\n[ \t]*'
    rb'(?:type[ \t]+(faceZone|cellZone|pointZone)[ \t]*;'
    rb'|(?:face|cell|point)Labels\b)')
_ZONE_SIZE = re.compile(rb'(?:faceLabels|cellLabels|pointLabels)\s+'
                        rb'List<label>\s+(\d+)')
#: The zone kind a zone file holds, for an entry that does not say.
_ZONE_KIND = {'faceZones': 'faceZone', 'cellZones': 'cellZone',
              'pointZones': 'pointZone'}


def read_zones(poly_mesh: Path, kind: str) -> list[dict]:
    """``[{'name', 'kind', 'size'}]`` of ``faceZones``/``cellZones``.

    Read by pattern, so an ASCII or binary zone file of any size is scanned
    without parsing its label lists.
    """
    path = _existing(Path(poly_mesh) / kind)
    if path is None:
        return []
    data = _read_bytes(path)
    zones = []
    for match in _ZONE.finditer(data):
        size = _ZONE_SIZE.search(data, match.start(), match.end() + 400)
        zone_kind = (match.group(2).decode('ascii') if match.group(2)
                     else _ZONE_KIND.get(path.name.split('.')[0], kind))
        zones.append({'name': match.group(1).decode('utf-8', 'replace'),
                      'kind': zone_kind,
                      'size': int(size.group(1)) if size else None})
    return zones


def _cell_count(poly_mesh: Path) -> int | None:
    path = _existing(Path(poly_mesh) / 'owner')
    if path is None:
        return None
    try:
        if path.suffix == '.gz':
            with gzip.open(path, 'rb') as handle:
                head = handle.read(4096)
        else:
            with path.open('rb') as handle:
                head = handle.read(4096)
    except OSError:
        return None
    match = re.search(rb'nCells:\s*(\d+)', head)
    if match:
        return int(match.group(1))
    return _counted_cells(path, head)


def _counted_cells(path: Path, head: bytes) -> int | None:
    """DP-6070. The cells of an ASCII ``owner`` with no ``note`` header.

    OpenFOAM's own writers put ``nCells:`` in the header; FoamMesh's Gmsh
    publisher and other meshers do not, and the hand-off said no cell count
    for every Gmsh export. Every cell owns a face, so the count is the
    largest owner label plus one. A binary list is not read.
    """
    import numpy as np

    if b'binary' in head.split(b'}', 1)[0]:
        return None
    try:
        data = (gzip.open(path, 'rb').read() if path.suffix == '.gz'
                else path.read_bytes())
    except OSError:
        return None
    body = data.split(b'}', 1)[-1]
    body = re.sub(rb'//[^\n]*', b'', body)
    start, end = body.find(b'('), body.rfind(b')')
    if start < 0 or end <= start:
        return None
    try:
        labels = np.array(body[start + 1:end].split(), dtype=np.int64)
    except ValueError:
        return None
    return int(labels.max()) + 1 if labels.size else 0


def mesh_regions(case_root: Path) -> list[tuple[str, Path, str]]:
    """``(region name, polyMesh folder, regionProperties list)`` per region.

    ``constant/regionProperties`` names the regions of a multi-region case;
    a one-region case is ``constant/polyMesh``, named :data:`DEFAULT_REGION`.
    """
    constant = Path(case_root) / 'constant'
    properties = _existing(constant / 'regionProperties')
    kinds = (parse_region_properties(
        _read_bytes(properties).decode('utf-8', 'replace'))
        if properties else {})
    if kinds:
        return [(name, constant / name / 'polyMesh', kind)
                for name, kind in kinds.items()
                if (constant / name / 'polyMesh').is_dir()]
    if _existing(constant / 'polyMesh' / 'boundary'):
        return [(DEFAULT_REGION, constant / 'polyMesh', '')]
    found = []
    if constant.is_dir():
        for item in sorted(constant.iterdir()):
            if item.is_dir() and _existing(item / 'polyMesh' / 'boundary'):
                found.append((item.name, item / 'polyMesh', ''))
    return found


def file_checksum(path: Path) -> dict:
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return {'sha256': digest.hexdigest(), 'bytes': Path(path).stat().st_size}


def _revision(files: Mapping[str, Mapping]) -> str:
    joined = '\n'.join(f'{name}:{files[name]["sha256"]}'
                       for name in sorted(files))
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()


# --------------------------------------------------------------------------- #
# FoamMesh's own records
# --------------------------------------------------------------------------- #

def _text(value) -> str:
    value = getattr(value, 'value', value)
    return '' if value is None else str(value).strip()


@dataclass(frozen=True)
class ProjectSnapshot:
    """What a manifest reads from the project, read once.

    The builder reads the project in three places: its document, its region
    table and the shared validation. An export that builds the manifest away
    from the thread that owns the project (the ``.foammesh`` export measures
    and packs a mesh of any size in a worker thread) reads the three here
    first, on the owning thread, and passes the snapshot where *db* goes.
    """

    document: dict = field(default_factory=dict)
    regions: dict = field(default_factory=dict)
    validation: list | None = None


def snapshot_project(db) -> ProjectSnapshot:
    """The project as the manifest builder reads it, taken now."""
    if isinstance(db, ProjectSnapshot):
        return db
    return ProjectSnapshot(project_document(db), _region_records(db),
                           shared_validation(db))


def project_document(db) -> dict:
    """The project document with its surface intent assessed, in memory.

    The same reading the meshers make (``core/gmsh/surface_roles``): a copy,
    migrated, so the project is not touched. ``{}`` for a database that
    holds no document (a test double, a project with no geometry).
    """
    if isinstance(db, ProjectSnapshot):
        return db.document
    content = getattr(db, 'data', None)
    if not callable(content):
        return {}
    try:
        document = copy.deepcopy(content() or {})
    except Exception:  # noqa: BLE001 - a db with no document has no intent
        return {}
    if not isinstance(document, dict):
        return {}
    try:
        from foammesh.db import surface_intent as si
        si.migrate_surface_intent(document, [])
    except Exception:  # noqa: BLE001 - unreadable intent is reported below
        pass
    return document


def shared_validation(db) -> list[dict] | None:
    """SR7's shared validation result for this project at export time.

    Plan 49 SR7: ``core/engine/surface_capabilities.export_verdict`` -- the
    same verdict the surface dialog shows and the export gate applied, one
    item per issue (subject, route, target, reason, remedy, code, text);
    ``[]`` when nothing is wrong, ``None`` when the case has no meshing
    route to judge (an imported mesh, no engine chosen).
    """
    if isinstance(db, ProjectSnapshot):
        return db.validation
    from foammesh.core.engine.surface_capabilities import export_verdict
    return export_verdict(db, 'openfoam')


def _region_records(db) -> dict[str, dict]:
    """``{region name: {'id', 'type'}}`` of the regions the export split by:
    the project's region table, or on Gmsh its typed solids (DP-6058)."""
    if isinstance(db, ProjectSnapshot):
        return db.regions
    from foammesh.core.import_export.export_regions import export_regions
    try:
        elements = export_regions(db)
    except Exception:  # noqa: BLE001
        return {}
    result = {}
    bodies = None
    for key, element in (elements or {}).items():
        try:
            name = _text(element.value('name'))
        except Exception:  # noqa: BLE001
            continue
        try:
            kind = _text(element.value('type'))
        except Exception:  # noqa: BLE001
            kind = ''
        point = _point(element)
        if point is None and getattr(element, 'solid', False):
            # DP-6716. A Gmsh region is a solid and has no seed row; its
            # inside point is its body's, where the FoamCAD load wrote it.
            if bodies is None:
                bodies = _body_inside_points(db)
            point = bodies.get(_solid_body(db, key))
        result[name] = {'id': str(key), 'type': kind, 'insidePoint': point}
    return result


def _field(row, name):
    """*name* of a project row: an element, or a plain mapping."""
    if isinstance(row, dict):
        return row.get(name)
    try:
        return row.value(name)
    except Exception:  # noqa: BLE001 - a row without the field
        return None


def _solid_body(db, control) -> str:
    """The body (``regionUuid``) the Gmsh solid of volume control *control*
    is: its ``scopeToken``, set by the FoamCAD load. ``''`` when unknown."""
    try:
        rows = db.getElements('gmsh/volumeControls') or {}
        return _text(_field(rows.get(control) or rows.get(str(control)),
                            'scopeToken'))
    except Exception:  # noqa: BLE001 - a case without the list
        return ''


def _body_inside_points(db) -> dict[str, list]:
    """DP-6716. ``{regionUuid: [x, y, z]}`` of the bodies whose inside point
    is set: the volume rows' ``zoneInsidePoint``, which the FoamCAD load
    writes for each body (the point its region row gets on snappy)."""
    try:
        rows = db.getElements('geometry') or {}
    except Exception:  # noqa: BLE001
        return {}
    found = {}
    for row in rows.values():
        uuid = _text(_field(row, 'regionUuid'))
        if not uuid or _text(_field(row, 'gType')) != 'volume'                 or _text(_field(row, 'zoneInsidePointSet')).lower() not in (
                    'true', '1'):
            continue
        point = None
        if isinstance(row, dict):
            value = row.get('zoneInsidePoint')
            if isinstance(value, dict):
                value = [value.get(axis) for axis in 'xyz']
        else:
            try:
                value = row.vector('zoneInsidePoint')
            except Exception:  # noqa: BLE001
                value = None
        try:
            point = [float(getattr(item, 'value', item)) for item in value]
        except (TypeError, ValueError):
            point = None
        if point and len(point) == 3:
            found[uuid] = point
    return found


def _point(element) -> list | None:
    """The seed point of a region row, ``None`` for a Gmsh solid (it has
    none; see :func:`_body_inside_points`) or a row whose point cannot be
    read."""
    try:
        value = element.vector('point')
    except Exception:  # noqa: BLE001
        return None
    try:
        point = [float(getattr(item, 'value', item)) for item in value]
    except (TypeError, ValueError):
        return None
    return point if len(point) == 3 else None


def _intent_by_uuid(document, identity) -> dict[str, dict]:
    if not document or identity is None:
        return {}
    entries = [{'geometry_id': '', 'patches': [
        {'patch_uuid': item.patch_uuid, 'name': item.display_name}]}
        for item in identity.entries if item.patch_uuid]
    try:
        from foammesh.db import surface_intent as si
        return si.prepared_surface_intent(document, entries)
    except Exception:  # noqa: BLE001
        return {}


def _with_zone_only_surfaces(identity, source_case, document):
    """*identity* plus the internal faces the mesher made a face zone of.

    DP-6067. The patch-identity sidecar joins the mesher's *patches* to the
    prepared groups; a surface authored ``internalFace`` becomes no patch
    (snappyHexMesh writes it as ``faceZone <name>; faceType internal;``),
    so it had no entry, the hand-off listed no surface for it, no zone was
    traced to it and the internal-face check never ran: the authored face
    could vanish with the export passing. The case's own group manifest
    (``foammesh/geometry/group-manifest.json``, written by the case builder)
    names every prepared group with its patch uuid; the groups it lists that
    the sidecar does not, and that are authored ``internalFace``, are added
    here, in memory only (the sidecar on disk is the fidelity check's and
    stays a list of patches).
    """
    if identity is None or source_case is None or not document:
        return identity
    try:
        from foammesh.openfoam.case_builder import group_manifest_path
        manifest = json.loads(group_manifest_path(source_case).read_text(
            encoding='utf-8'))
    except (OSError, ValueError, ImportError):
        return identity
    groups = manifest.get('groups') if isinstance(manifest, dict) else None
    known_uuids = {item.patch_uuid for item in identity.entries
                   if item.patch_uuid}
    known_names = {item.solver_name for item in identity.entries}
    candidates = []
    for group in groups or ():
        if not isinstance(group, dict):
            continue
        token = _text(group.get('patch_uuid'))
        name = _text(group.get('solver_name'))
        if not token or not name or token in known_uuids \
                or name in known_names:
            continue
        candidates.append(pid.PatchIdentity(
            solver_name=name, patch_uuid=token,
            display_name=_text(group.get('display_name')) or name,
            category=_text(group.get('category')), origin='prepared'))
    if not candidates:
        return identity
    try:
        from foammesh.db import surface_intent as si
        intent = si.prepared_surface_intent(document, [
            {'geometry_id': '', 'patches': [
                {'patch_uuid': item.patch_uuid, 'name': item.display_name}]}
            for item in candidates])
    except Exception:  # noqa: BLE001 - unreadable intent adds nothing
        return identity
    # DP-6678 (R19): a jump surface is meshed as an internal face is.
    added = tuple(item for item in candidates
                  if (intent.get(item.patch_uuid) or {}).get('role')
                  in (INTERNAL, JUMP))
    if not added:
        return identity
    import dataclasses
    return dataclasses.replace(identity, entries=identity.entries + added)


def _jump_records(couplings) -> list[dict]:
    """DP-6678 (R19). What the export made of each jump surface."""
    return [dict(item) for item in couplings or ()
            if isinstance(item, Mapping)
            and _text(item.get('kind')) == JUMP_RELATION]


def _with_jump_surfaces(identity, jumps):
    """*identity* plus the jump surfaces it does not name yet.

    DP-6678 (R19). A jump surface is no patch of the mesher's, so the
    patch-identity sidecar may not list it (see
    :func:`_with_zone_only_surfaces`). The export's own record of the pair
    names the surface, its patch uuid and its face zone.
    """
    if identity is None or not jumps:
        return identity
    known = {item.patch_uuid for item in identity.entries if item.patch_uuid}
    added = []
    for record in jumps:
        token = _text(record.get('patch_uuid'))
        name = _text(record.get('face_zone')) or _text(record.get('name'))
        if not token or not name or token in known:
            continue
        known.add(token)
        added.append(pid.PatchIdentity(
            solver_name=name, patch_uuid=token,
            display_name=_text(record.get('surface')) or name,
            origin='prepared'))
    if not added:
        return identity
    import dataclasses
    return dataclasses.replace(identity,
                               entries=identity.entries + tuple(added))


def _jump_region(record, region_names) -> str:
    """The exported region a jump record lies in, by name."""
    return _text(record.get('region')) or (
        region_names[0] if len(region_names) == 1 else DEFAULT_REGION)


def _jump_identity(identity, jumps, region_names, region, name, patch_type,
                   original_patch):
    """The identity of a patch made of a jump surface, or ``None``.

    DP-6678 (R19). ``<name>_0`` and ``<name>_1`` are the two sides
    ``createBaffles`` made of the surface's faces; a non-conformal patch
    whose ``originalPatch`` is one of them is that side's coupled patch
    (or the coupling's error patch).
    """
    for record in jumps:
        if _jump_region(record, region_names) != region:
            continue
        sides = (_text(record.get('owner_patch')),
                 _text(record.get('neighbour_patch')))
        coupled = (patch_type.startswith('nonConformal')
                   and original_patch in sides)
        if name not in sides and not coupled:
            continue
        token = _text(record.get('patch_uuid'))
        source = next((item for item in identity.entries
                       if token and item.patch_uuid == token), None) \
            if identity is not None else None
        sources = (source,) if source is not None else ()
        if name in sides:
            return pid.ExportedIdentity(
                EXPORT_JUMP_SIDE, sources,
                side='first' if name == sides[0] else 'second',
                based_on=_text(record.get('face_zone')))
        generator = (pid.EXPORT_COUPLING_ERROR
                     if patch_type == 'nonConformalError'
                     or name.startswith('nonConformalError')
                     else pid.EXPORT_COUPLING)
        return pid.ExportedIdentity(generator, sources,
                                    based_on=original_patch)
    return None


def _jump_relations(jumps, region_names) -> list[dict]:
    """DP-6678 (R19). One relation of kind ``jump`` per jump surface.

    Its two sides are the two patches the surface's faces were split into,
    both in the region that holds the surface. :func:`_check_jump` holds it
    against the mesh.
    """
    result = []
    for record in jumps:
        token = _text(record.get('patch_uuid')) or None
        label = _text(record.get('surface')) or _text(record.get('name'))
        region = _jump_region(record, region_names)
        sides = {
            side: {'patchUuid': token, 'displayName': label,
                   'solverName': _text(record.get(f'{side}_patch')),
                   'region': region}
            for side in ('owner', 'neighbour')}
        result.append({
            'id': _text(record.get('relationId'))
            or f'jump-{token or label}',
            'name': label, 'kind': JUMP_RELATION,
            'jumpKind': _text(record.get('jumpKind')) or None,
            'state': VALID, 'shared': False, 'transform': {},
            'form': (FORM_NON_CONFORMAL
                     if _text(record.get('form')) == FORM_NON_CONFORMAL
                     else FORM_CONFORMAL),
            'owner': sides['owner'], 'neighbour': sides['neighbour'],
            'exportedPatches': [], 'coupled': None})
    return result


def _foam_word(name) -> str:
    return re.sub(r"""[\s"'/;{}]""", '', str(name)) or str(name)


def _region_name_for(document, reference: str, regions: Iterable[str],
                     bodies=None) -> str:
    """The exported region a relation's ``geometry:<key>`` side names, or
    the one its ``region:<name>`` side is (DP-6062).

    *bodies* is :func:`foammesh.core.geometry.body_regions.body_regions`:
    a body whose name is not a region's is matched by the region it holds."""
    reference = _text(reference)
    regions = list(regions)
    if reference.startswith('region:'):
        name = reference[len('region:'):]
        for candidate in (name, _foam_word(name),
                          re.sub(r'[^A-Za-z0-9_]', '_', name)):
            if candidate and candidate in regions:
                return candidate
        return ''
    if not reference.startswith('geometry:'):
        return ''
    row = ((document or {}).get('geometry') or {}).get(
        reference[len('geometry:'):])
    if not isinstance(row, dict):
        return ''
    name = _text(row.get('name'))
    regions = list(regions)
    for candidate in (name, _foam_word(name),
                      re.sub(r'[^A-Za-z0-9_]', '_', name)):
        if candidate and candidate in regions:
            return candidate
    found = (bodies or {}).get(reference[len('geometry:'):])
    return found if found in regions else ''


# --------------------------------------------------------------------------- #
# Building the OpenFOAM sidecar
# --------------------------------------------------------------------------- #

def _source(item: pid.PatchIdentity) -> dict:
    return {'patchUuid': item.patch_uuid, 'displayName': item.display_name,
            'solverName': item.solver_name, 'origin': item.origin}


def _relation_kind_word(kind: str) -> str:
    return {CONFORMAL: 'region interface (conformal)',
            NON_CONFORMAL: 'region interface (non-conformal)',
            PERIODIC: 'periodic pair',
            JUMP_RELATION: 'jump surface'}.get(kind, kind)


def _producer() -> dict:
    try:
        from app_properties import APP_VERSION
    except Exception:  # noqa: BLE001
        APP_VERSION = ''
    return {'application': 'FoamMesh', 'version': str(APP_VERSION),
            'exportedAt': datetime.now(timezone.utc).strftime(
                '%Y-%m-%dT%H:%M:%SZ'),
            'identityVersion': pid.EXPORTED_IDENTITY_VERSION}


def _route(source_case, identity) -> str:
    engine = identity.engine_id if identity is not None else ''
    if not engine and source_case is not None:
        try:
            from foammesh.core.gmsh.manifest import accepted_run_engine
            kept = accepted_run_engine(source_case)
            engine = kept['engine_id'] if kept else ''
        except Exception:  # noqa: BLE001
            engine = ''
    # DP-6452. These are the manifest's route values (FoamFlow reads them),
    # not display names: a parallel snappy run is recorded as reconstructPar.
    engine = 'snappy' if str(engine) == 'reconstructPar' else str(engine)
    return engine if engine in ('gmsh', 'snappy') else 'unknown'


def build_openfoam_document(case_root, *, source_case=None, db=None,
                            couplings=None, route: str = '',
                            mesh_layout: dict | None = None) -> dict:
    """The sidecar document for the exported OpenFOAM case at *case_root*.

    *source_case* is the meshing case (its patch-identity sidecar and run
    records); *db* the project (roles, relations, region table); *couplings*
    what the export coupled after the split. Each may be ``None``: the
    sidecar then describes the patches as they are, and says what it could
    not check. *mesh_layout* (DP-7074) is the run's layout as information,
    under ``meshLayout``; with ``None`` there is no such key.
    """
    case_root = Path(case_root)
    identity = (pid.read_case_identity(source_case)
                if source_case is not None else None)
    document = project_document(db) if db is not None else {}
    identity = _with_zone_only_surfaces(identity, source_case, document)
    # DP-6678 (R19). The pairs of patches the export made of jump surfaces.
    jumps = _jump_records(couplings)
    identity = _with_jump_surfaces(identity, jumps)
    intent = _intent_by_uuid(document, identity)
    region_table = _region_records(db) if db is not None else {}
    failures: list[dict] = []
    warnings: list[str] = []

    def fail(code, message, **where):
        failures.append({'code': code, 'message': message, **where})

    layout = mesh_regions(case_root)
    if not layout:
        fail('no_mesh', 'The exported case holds no polyMesh '
             '(constant/polyMesh or constant/<region>/polyMesh).')

    files: dict[str, dict] = {}
    regions, patches, zones = [], [], []
    region_names = [name for name, _path, _kind in layout]
    for name, poly_mesh, kind in layout:
        for item in MESH_FILES:
            found = _existing(poly_mesh / item)
            if found is not None:
                files[found.relative_to(case_root).as_posix()] = \
                    file_checksum(found)
        record = region_table.get(name) or (
            next(iter(region_table.values()))
            if len(layout) == 1 and len(region_table) == 1 else {})
        fluid_solid = (kind if kind in ('fluid', 'solid')
                       else _text(record.get('type')) or 'unknown')
        if fluid_solid not in ('fluid', 'solid'):
            fluid_solid = 'unknown'
        regions.append({
            'name': name, 'id': record.get('id'),
            'fluidSolid': fluid_solid,
            'meshPath': poly_mesh.relative_to(case_root).as_posix(),
            'cells': _cell_count(poly_mesh)})
        seen: set[str] = set()
        for entry in read_boundary(poly_mesh):
            patch_name = entry['name']
            if patch_name in seen:
                fail('duplicate_patch', f'Region {name} names patch '
                     f'{patch_name} twice.', region=name, patch=patch_name)
            seen.add(patch_name)
            patch_type = str(entry.get('type') or '')
            found = _jump_identity(
                identity, jumps, region_names, name, patch_name, patch_type,
                str(entry.get('originalPatch') or '')
            ) or pid.exported_identity(
                identity, patch_name, patch_type=patch_type,
                original_patch=str(entry.get('originalPatch') or ''),
                region=name,
                neighbour_region=str(entry.get('neighbourRegion') or ''))
            parameters = {key: str(value) for key, value in entry.items()
                          if key not in ('name', 'type', 'nFaces',
                                         'startFace')}
            patches.append({
                'region': name, 'name': patch_name, 'type': patch_type,
                'nFaces': entry.get('nFaces') if entry.get('nFaces')
                is not None else 0,
                'startFace': entry.get('startFace'),
                'origin': found.generator,
                'side': found.side, 'basedOn': found.based_on,
                'auxiliary': found.auxiliary,
                'sources': [_source(item) for item in found.sources],
                'parameters': parameters,
                '_identity': found})
        for kind_name in ('faceZones', 'cellZones'):
            for zone in read_zones(poly_mesh, kind_name):
                sources = []
                if identity is not None:
                    match = identity.get(zone['name']) or next(
                        (item for item in identity.entries
                         if _foam_word(item.display_name) == zone['name']),
                        None)
                    if match is not None:
                        sources = [_source(match)]
                zones.append({'region': name, 'name': zone['name'],
                              'kind': zone['kind'], 'size': zone['size'],
                              'sources': sources})

    # Purpose and role, from the authored intent (else the published one).
    for patch in patches:
        found = patch.pop('_identity')
        source = found.sources[0] if found.sources else None
        role = purpose = purpose_source = None
        relation_ids: list[str] = []
        if source is not None:
            authored = intent.get(source.patch_uuid or '') or {}
            role = authored.get('role')
            purpose = authored.get('boundary_category') or None
            purpose_source = (authored.get('origin') or None) \
                if purpose else None
            relation_ids = [item['relation_id'] for item
                            in authored.get('relations') or ()
                            if item.get('relation_id')]
            if not purpose and source.category and \
                    found.generator in (pid.EXPORT_PUBLISHED,
                                        pid.EXPORT_BAFFLE_SECOND_SIDE):
                purpose = source.category
                purpose_source = ('background' if source.origin == 'background'
                                  else 'prepared')
        patch['identity'] = (source.origin if source is not None else '')
        patch['role'] = role
        patch['purpose'] = purpose
        patch['purposeSource'] = purpose_source
        patch['relationIds'] = relation_ids

    by_region = {name: {p['name']: p for p in patches if p['region'] == name}
                 for name in region_names}
    _check_pairs(patches, by_region, fail)

    surfaces = _surfaces(identity, intent, patches, zones)
    bodies = {}
    if document and len(region_names) > 1:
        from foammesh.core.geometry.body_regions import body_regions

        try:
            bodies = body_regions(document, source_case)
        except Exception:  # noqa: BLE001 - matched by name alone, as before
            bodies = {}
    relations = _relations(document, identity, couplings or [], patches,
                           region_names, bodies,
                           route=route or _route(source_case, identity))
    relations += _jump_relations(jumps, region_names)
    if document or identity is not None:
        _check_intent(surfaces, relations, patches, zones, by_region,
                      couplings or [], fail, warnings)
        _attribute_split_patches(relations, patches, surfaces, identity)
        _attach_coverage(relations, couplings or [], warnings)
    else:
        warnings.append(
            'No patch identity and no authored intent were available, so '
            'the export was checked as a mesh only (coupled patches and '
            'their partners), not against roles and relations.')
    unresolved = _unresolved(document)
    auxiliary = [{'region': p['region'], 'patch': p['name'],
                  'type': p['type']} for p in patches if p['auxiliary']]
    return {
        'schema': SCHEMA_ID,
        'schemaVersion': SCHEMA_VERSION,
        'producer': _producer(),
        'route': route or _route(source_case, identity),
        'target': 'openfoam',
        'mesh': {'format': 'openfoam-polyMesh', 'lengthUnit': 'm',
                 'files': files, 'revision': _revision(files) if files
                 else ''},
        'regions': regions,
        'patches': patches,
        'surfaces': surfaces,
        'relations': relations,
        'zones': zones,
        'auxiliaryPatches': auxiliary,
        'unsupported': [],
        'validation': {
            'status': 'failed' if failures else 'passed',
            'checkedAgainst': (
                'the authored roles and relations of the project at export, '
                'and the patch identity the mesher published'
                if document or identity is not None else 'the mesh only'),
            'failures': failures,
            'warnings': warnings,
            'unresolved': unresolved,
            'sharedValidation': shared_validation(db),
        },
        **({'meshLayout': dict(mesh_layout)} if mesh_layout else {}),
    }


def _attach_coverage(relations, couplings, warnings) -> None:
    """DP-6678. Each relation's ``coverage``: what was measured when the
    export joined its two sides.

    The export stage hangs on each coupling record what
    ``createNonConformalCouples`` reported for it
    (``couplings.with_coverage``). A record names its relation; one that
    does not is matched by the coupled patches the relation was exported
    as. A couple that joined with low coverage is a warning of the
    document, in the words the Export page says.
    """
    measured = [item for item in couplings
                if isinstance(item, dict)
                and isinstance(item.get('coverage'), dict)]
    for relation in relations:
        relation['coverage'] = None
        exported = {_text(ref.get('patch'))
                    for ref in relation.get('exportedPatches') or ()}
        found = next(
            (item for item in measured
             if _text(item.get('relationId')) == relation.get('id')), None)
        if found is None:
            found = next(
                (item for item in measured
                 if not _text(item.get('relationId'))
                 and exported & set(
                     item['coverage'].get('coupledPatches') or ())), None)
        if found is None:
            continue
        coverage = found['coverage']
        if 'couplings' not in coverage:
            # Not reported on: nothing measured, and the note says so.
            if coverage.get('note') and coverage['note'] not in warnings:
                warnings.append(str(coverage['note']))
            continue
        relation['coverage'] = {
            'couplings': int(coverage.get('couplings') or 0),
            'low': bool(coverage.get('low')),
            'threshold': coverage.get('threshold'),
            'source': dict(coverage.get('source') or {}),
            'target': dict(coverage.get('target') or {})}
        if coverage.get('note') and coverage['note'] not in warnings:
            warnings.append(str(coverage['note']))


def _attribute_split_patches(relations, patches, surfaces,
                             identity) -> None:
    """Give ``splitMeshRegions``' mapped walls the surface they were cut at.

    The split names its pair ``<region>_to_<neighbour>`` after the regions,
    not after any surface, so the identity alone leaves them sourceless; the
    conformal relation that coupled them names the surface.
    """
    if identity is None:
        return
    by_uuid = {item.patch_uuid: item for item in identity.entries
               if item.patch_uuid}
    by_id = {relation['id']: relation for relation in relations}
    surfaces_by_uuid = {surface['patchUuid']: surface for surface in surfaces}
    for patch in patches:
        if patch['origin'] != pid.EXPORT_REGION_SPLIT or patch['sources']:
            continue
        for relation_id in patch['relationIds']:
            relation = by_id.get(relation_id)
            if relation is None or relation['kind'] != CONFORMAL:
                continue
            for token in dict.fromkeys(
                    relation[side]['patchUuid']
                    for side in ('owner', 'neighbour')):
                item = by_uuid.get(token or '')
                if item is None:
                    continue
                patch['sources'].append(_source(item))
                surface = surfaces_by_uuid.get(token)
                if surface is not None:
                    surface['exportedPatches'].append(
                        {'region': patch['region'], 'patch': patch['name'],
                         'type': patch['type']})


def _check_pairs(patches, by_region, fail) -> None:
    """Every coupled patch has its partner, and the partner points back."""
    for patch in patches:
        if patch['type'] not in _PAIRED_TYPES:
            continue
        parameters = patch['parameters']
        region = patch['region']
        other_region = (parameters.get('neighbourRegion')
                        or parameters.get('sampleRegion') or region)
        other_name = (parameters.get('neighbourPatch')
                      or parameters.get('samplePatch') or '')
        where = f'{patch["name"]} ({patch["type"]}) in region {region}'
        if not other_name:
            fail('unpaired_coupled_patch',
                 f'Patch {where} names no neighbour patch.',
                 region=region, patch=patch['name'])
            continue
        partner = by_region.get(other_region, {}).get(other_name)
        if partner is None:
            fail('unpaired_coupled_patch',
                 f'Patch {where} is coupled to {other_name} in region '
                 f'{other_region}, which the exported mesh does not hold.',
                 region=region, patch=patch['name'])
            continue
        back = partner['parameters']
        back_region = (back.get('neighbourRegion') or back.get('sampleRegion')
                       or other_region)
        back_name = back.get('neighbourPatch') or back.get('samplePatch') or ''
        if back_name != patch['name'] or back_region != region:
            fail('unpaired_coupled_patch',
                 f'Patch {where} is coupled to {other_name} in region '
                 f'{other_region}, which does not point back to it.',
                 region=region, patch=patch['name'])


def _surfaces(identity, intent, patches, zones) -> list[dict]:
    if identity is None:
        return []
    result = []
    for item in identity.entries:
        if not item.patch_uuid:
            continue
        authored = intent.get(item.patch_uuid) or {}
        exported = [{'region': p['region'], 'patch': p['name'],
                     'type': p['type']} for p in patches
                    if any(s['patchUuid'] == item.patch_uuid
                           for s in p['sources'])]
        face_zones = sorted({f'{z["region"]}/{z["name"]}' for z in zones
                             if z['kind'] == 'faceZone'
                             and any(s['patchUuid'] == item.patch_uuid
                                     for s in z['sources'])})
        result.append({
            'patchUuid': item.patch_uuid, 'displayName': item.display_name,
            'solverName': item.solver_name,
            'role': authored.get('role'),
            'purpose': authored.get('boundary_category') or item.category
            or None,
            'meshPatchType': authored.get('mesh_patch_type'),
            'state': authored.get('state'),
            'exportedPatches': exported, 'faceZones': face_zones})
    return result


def _relation_sides(relation, identity, couplings):
    """The published names of a relation's two sides (owner, neighbour)."""
    names = []
    for side in ('owner', 'neighbour'):
        token = _text(relation.get(f'{side}PatchUuid'))
        found = None
        if identity is not None and token:
            found = next((item for item in identity.entries
                          if item.patch_uuid == token), None)
        names.append(found.solver_name if found is not None else '')
    relation_id = _text(relation.get('relationId'))
    for coupling in couplings:
        if relation_id and relation_id in (
                _text(coupling.get('relation_id')),
                _text(coupling.get('relationId'))):
            names[0] = names[0] or _text(coupling.get('owner_patch'))
            names[1] = names[1] or _text(coupling.get('neighbour_patch'))
    return names


def _transform(relation) -> dict:
    keys = ('transform', 'matchTolerance', 'translationX', 'translationY',
            'translationZ', 'rotationCentreX', 'rotationCentreY',
            'rotationCentreZ', 'rotationAxisX', 'rotationAxisY',
            'rotationAxisZ', 'rotationAngleDegrees')
    return {key: getattr(relation.get(key), 'value', relation.get(key))
            for key in keys if key in relation}


def _relation_form(relation, route: str = '') -> str | None:
    """DP-6678. The form *relation* is authored in on *route*, or ``None``.

    A region interface's form is its kind. A periodic pair's is the one its
    row states, else the one the meshing method makes (Gmsh conformal,
    snappyHexMesh non-conformal); ``None`` when neither is known (a mesh
    with no recorded method), until the exported patches say.
    """
    from foammesh.db import surface_intent as si

    return si.relation_form(relation, route) or None


def _relations(document, identity, couplings, patches,
               region_names, bodies=None, route: str = '') -> list[dict]:
    result = []
    for key, relation in sorted(
            ((document or {}).get('surfaceRelations') or {}).items(),
            key=lambda item: str(item[0])):
        if not isinstance(relation, dict):
            continue
        kind = _text(relation.get('kind'))
        if kind not in (CONFORMAL, NON_CONFORMAL, PERIODIC):
            continue
        owner, neighbour = _relation_sides(relation, identity, couplings)
        sides = {}
        for side, name in (('owner', owner), ('neighbour', neighbour)):
            sides[side] = {
                'patchUuid': _text(relation.get(f'{side}PatchUuid')) or None,
                'displayName': _text(relation.get(f'{side}Label')),
                'solverName': name,
                'region': (_region_name_for(
                    document, relation.get(f'{side}Region'), region_names,
                    bodies)
                    or _text(relation.get(f'{side}Region'))),
            }
        result.append({
            'id': _text(relation.get('relationId')) or str(key),
            'name': _text(relation.get('name')) or str(key),
            'kind': kind,
            'state': _text(relation.get('state')) or VALID,
            'shared': bool(getattr(relation.get('sharedSurface'), 'value',
                                   relation.get('sharedSurface'))),
            'transform': _transform(relation) if kind == PERIODIC else {},
            'form': _relation_form(relation, route),
            'owner': sides['owner'], 'neighbour': sides['neighbour'],
            'exportedPatches': [],
            'coupled': None,
        })
    return result


def _settle_side_regions(relation, exported, all_regions) -> None:
    """Name each side by the region its exported patches are in.

    DP-6057. A side is authored against the regions SR1 records -- a
    cell-zone volume or ``surrounding`` -- and regions a seed made are
    neither, so a coupled relation could reach the hand-off with sides named
    ``geometry:1`` and ``surrounding``, which no region of the mesh is. Plan
    49 §5 asks for region-qualified sides. A side whose authored region is
    not an exported region takes the region of the pair it was exported as,
    and keeps what was authored as ``authoredRegion``; a side that names an
    exported region keeps it and orients the pair.
    """
    owner, neighbour = relation['owner'], relation['neighbour']
    known = set(all_regions)
    if owner['region'] in known and neighbour['region'] in known:
        return
    if relation['kind'] == NON_CONFORMAL:
        found = {side: {p['region'] for p in exported
                        if p['parameters'].get('originalPatch')
                        == relation[side]['solverName']}
                 for side in ('owner', 'neighbour')}
        pair = {side: next(iter(regions)) for side, regions in found.items()
                if len(regions) == 1}
    else:
        regions = list(dict.fromkeys(p['region'] for p in exported))
        if len(regions) == 1:
            pair = {'owner': regions[0], 'neighbour': regions[0]}
        elif len(regions) == 2:
            first, second = regions
            if neighbour['region'] == first or owner['region'] == second:
                first, second = second, first
            pair = {'owner': first, 'neighbour': second}
        else:
            pair = {}
    for side, record in (('owner', owner), ('neighbour', neighbour)):
        region = pair.get(side)
        if region and record['region'] not in known:
            record['authoredRegion'] = record['region']
            record['region'] = region


def _ncc_on(patches, original: str, types) -> list[dict]:
    return [p for p in patches if p['type'] in types
            and p['parameters'].get('originalPatch') == original]


def _check_zone_interface(relation, record, patches, zones, fail) -> None:
    """DP-6678. Hold a cell-zone body's interface against the mesh.

    A rotating or a porous body is a cell zone inside one region, and its
    interface is inside that region too: *conformal* is the zone's faces
    left internal, with a face zone; *nonConformal* is those faces split
    into two plain patches coupled ``nonConformalCyclic``. *record* is what
    the export stage read back from disk (``zone_split.verify``). The
    relation gains ``zoneInterface``: the form, the region, the cell zone
    and the face zone by name, and the two patches of a split one.
    """
    label = f'{_relation_kind_word(relation["kind"])} {relation["name"]}'
    label = label[0].upper() + label[1:]
    region = _text(record.get('region')) or next(
        (zone['region'] for zone in zones), DEFAULT_REGION)
    form = (FORM_NON_CONFORMAL
            if _text(record.get('form')) == FORM_NON_CONFORMAL
            else FORM_CONFORMAL)
    purpose = _text(record.get('purpose'))

    def zone(kind, name):
        return next((item for item in zones if item['region'] == region
                     and item['kind'] == kind and item['name'] == name), None)

    cell_zone = _text(record.get('cell_zone'))
    face_zone = _text(record.get('face_zone'))
    cells, faces = zone('cellZone', cell_zone), zone('faceZone', face_zone)
    coupled = True
    if cells is None or not cells.get('size'):
        coupled = False
        fail('zone_interface_cell_zone_missing',
             f'{label}: the exported mesh holds no cells in the cell zone '
             f'{cell_zone or "(none named)"} it is the interface of.',
             relation=relation['id'])
    elif purpose:
        cells['purpose'] = purpose
    if faces is None or not faces.get('size'):
        coupled = False
        fail('zone_interface_face_zone_missing',
             f'{label}: the exported mesh holds no faces in the face zone '
             f'{face_zone or "(none named)"} around the cell zone '
             f'{cell_zone}.', relation=relation['id'])
    on_zone = _text(record.get('zone_patch'))
    on_region = _text(record.get('region_patch'))
    exported, made = [], {}
    if form == FORM_NON_CONFORMAL:
        plain = [p for p in patches if p['region'] == region
                 and p['name'] in (on_zone, on_region) and p['nFaces']]
        ncc = {name: [p for p in _ncc_on(patches, name,
                                         ('nonConformalCyclic',))
                      if p['region'] == region]
               for name in (on_zone, on_region)}
        exported = plain + [p for found in ncc.values() for p in found]
        made = {name: found[0]['name'] for name, found in ncc.items()
                if found}
        if len(plain) != 2 or len(made) != 2:
            coupled = False
            fail('relation_not_coupled',
                 f'{label}: set non-conformal, so its faces are split into '
                 f'the patches {on_zone} and {on_region} of region {region} '
                 'and coupled nonConformalCyclic, and the exported mesh '
                 'holds '
                 + (', '.join(sorted(p['name'] for p in exported))
                    or 'neither')
                 + '. Mesh the case again with the relation in place, then '
                 'export.', relation=relation['id'])
    relation['form'] = form
    relation['exportedPatches'] = [
        {'region': p['region'], 'patch': p['name'], 'type': p['type']}
        for p in exported]
    relation['coupled'] = coupled
    relation['zoneInterface'] = {
        'form': form, 'region': region,
        'cellZone': {'name': cell_zone}, 'faceZone': {'name': face_zone},
        'purpose': purpose or None,
        'regionUuid': _text(record.get('zone_uuid')) or None,
        'zoneSide': _text(record.get('zone_side')) or None,
        'zonePatch': on_zone or None, 'regionPatch': on_region or None,
        'coupledPatches': made}
    zone_side = _text(record.get('zone_side'))
    for side in ('owner', 'neighbour'):
        held = relation[side]
        if held.get('region') != region:
            # By the name a person sees: the body's, or the region's. Never
            # the row key the side is stored by (``geometry:<key>``).
            authored = _text(held.get('region'))
            seen = (_text(record.get('zone_body')) or cell_zone
                    if side == zone_side else _text(record.get('parent')))
            if not seen and ':' in authored:
                kind, _colon, name = authored.partition(':')
                authored = name if kind == 'region' else ''
            if seen or authored:
                held['authoredRegion'] = seen or authored
            held['region'] = region
        if form != FORM_NON_CONFORMAL:
            continue
        # The side's patch is the one the split made for it.
        held['solverName'] = _text(record.get(f'{side}_patch')) \
            or held.get('solverName')
    for patch in exported:
        if relation['id'] not in patch['relationIds']:
            patch['relationIds'].append(relation['id'])


def _check_jump(relation, record, patches, zones, fail) -> None:
    """DP-6678 (R19). Hold a jump surface's pair of patches against the mesh.

    Both patches are in the surface's region, with faces, as many each.
    *Conformal*: each is ``cyclic`` and the other's ``neighbourPatch``.
    *Non-conformal*: each is the ``originalPatch`` of a
    ``nonConformalCyclic`` patch. The relation gains ``jumpSurface``: the
    kind, the form, the region, the face zone and the two patches by name.
    """
    label = f'Jump surface {relation["name"]}'
    region = relation['owner']['region']
    first = relation['owner']['solverName']
    second = relation['neighbour']['solverName']
    form = relation['form']
    here = {p['name']: p for p in patches if p['region'] == region}
    sides = [here[name] for name in (first, second)
             if name in here and here[name]['nFaces']]
    exported, made = list(sides), {}
    coupled = len(sides) == 2
    if not coupled:
        fail('jump_not_split',
             f'{label}: its faces are exported as the pair of patches '
             f'{first} and {second} of region {region}, and the exported '
             'mesh holds '
             + (', '.join(p['name'] for p in sides) or 'neither')
             + ' with faces. Mesh the case again with the surface set as a '
             'jump surface, then export.', relation=relation['id'])
    elif sides[0]['nFaces'] != sides[1]['nFaces']:
        coupled = False
        fail('jump_pair_unequal',
             f'{label}: its two patches hold different numbers of faces '
             f'({first} {sides[0]["nFaces"]}, {second} '
             f'{sides[1]["nFaces"]}), so they are not the two sides of one '
             'surface.', relation=relation['id'])
    elif form == FORM_NON_CONFORMAL:
        ncc = {name: [p for p in _ncc_on(patches, name,
                                         ('nonConformalCyclic',))
                      if p['region'] == region]
               for name in (first, second)}
        exported += [p for found in ncc.values() for p in found]
        made = {name: found[0]['name'] for name, found in ncc.items()
                if found}
        if len(made) != 2:
            coupled = False
            fail('relation_not_coupled',
                 f'{label}: set non-conformal, so its two patches {first} '
                 f'and {second} are coupled nonConformalCyclic, and the '
                 'exported mesh holds '
                 + (', '.join(sorted(made.values())) or 'no coupled patch')
                 + '.', relation=relation['id'])
    else:
        wrong = [p for p, other in ((sides[0], second), (sides[1], first))
                 if p['type'] != 'cyclic'
                 or p['parameters'].get('neighbourPatch') != other]
        if wrong:
            coupled = False
            fail('relation_not_coupled',
                 f'{label}: set conformal, so its two patches are a cyclic '
                 'pair, each the neighbourPatch of the other, and '
                 + ', '.join(f'{p["name"]} is {p["type"]}' for p in wrong)
                 + '.', relation=relation['id'])
    face_zone = _text(record.get('face_zone'))
    held = next((zone for zone in zones if zone['region'] == region
                 and zone['kind'] == 'faceZone'
                 and zone['name'] == face_zone), None)
    relation['exportedPatches'] = [
        {'region': p['region'], 'patch': p['name'], 'type': p['type']}
        for p in exported]
    relation['coupled'] = coupled
    relation['jumpSurface'] = {
        'kind': relation.get('jumpKind'), 'form': form, 'region': region,
        'patchUuid': relation['owner'].get('patchUuid'),
        'faceZone': {'name': face_zone} if held is not None else None,
        'ownerPatch': first, 'neighbourPatch': second,
        'coupledPatches': made}
    for patch in exported:
        if relation['id'] not in patch['relationIds']:
            patch['relationIds'].append(relation['id'])


def _check_intent(surfaces, relations, patches, zones, by_region, couplings,
                  fail, warnings) -> None:
    """Hold the exported mesh against the authored roles and relations."""
    # DP-6678. What the export stage made of each cell-zone interface.
    zone_records = {
        _text(item.get('relationId')): item for item in couplings
        if _text(item.get('kind')) == ZONE_INTERFACE
        and _text(item.get('relationId'))}
    # DP-6678 (R19). And of each jump surface, by its relation and by the
    # surface it is.
    jump_records = {
        _text(item.get('relationId')): item for item in couplings
        if _text(item.get('kind')) == JUMP_RELATION}
    jump_surfaces = {_text(item.get('patch_uuid'))
                     for item in jump_records.values()}
    names_anywhere: dict[str, list[dict]] = {}
    for patch in patches:
        names_anywhere.setdefault(patch['name'], []).append(patch)
    periodic_sides = set()
    for relation in relations:
        if relation['kind'] == PERIODIC:
            periodic_sides.update(
                relation[side]['patchUuid'] for side in ('owner', 'neighbour'))

    for surface in surfaces:
        if surface.get('state') not in (None, VALID):
            continue
        role = surface.get('role')
        name = surface['solverName']
        label = surface['displayName'] or name
        found = names_anywhere.get(name, [])
        if role == EXTERNAL:
            if not found:
                fail('missing_boundary',
                     f'Surface {label}: an external boundary, but the '
                     f'exported mesh holds no patch {name}.',
                     surface=surface['patchUuid'], patch=name)
                continue
            expected = surface.get('meshPatchType')
            if not expected and (surface.get('purpose') == 'wall'):
                expected = 'wall'
            if expected and surface['patchUuid'] not in periodic_sides:
                wrong = [p for p in found if p['type'] != expected]
                for patch in wrong:
                    fail('wrong_type',
                         f'Surface {label}: authored as type {expected}, '
                         f'exported as {patch["type"]} ({name} in region '
                         f'{patch["region"]}).',
                         surface=surface['patchUuid'], patch=name,
                         region=patch['region'])
        elif role == BAFFLE:
            second = names_anywhere.get(f'{name}_slave', [])
            regions = {p['region'] for p in found} & \
                {p['region'] for p in second}
            if not found or not second or not regions:
                fail('baffle_incomplete',
                     f'Surface {label}: a blocking baffle needs its two '
                     f'sides {name} and {name}_slave in one region; the '
                     f'exported mesh holds '
                     f'{", ".join(sorted({p["name"] for p in found + second})) or "neither"}.',
                     surface=surface['patchUuid'], patch=name)
                continue
            for patch in found + second:
                if patch['type'] != 'wall':
                    fail('wrong_type',
                         f'Surface {label}: a blocking baffle side must be '
                         f'a wall; {patch["name"]} in region '
                         f'{patch["region"]} is {patch["type"]}.',
                         surface=surface['patchUuid'], patch=patch['name'],
                         region=patch['region'])
        elif role == INTERNAL:
            if found or names_anywhere.get(f'{name}_slave'):
                fail('internal_face_is_boundary',
                     f'Surface {label}: an internal face, but the exported '
                     f'mesh holds it as a boundary patch {name}.',
                     surface=surface['patchUuid'], patch=name)
            if not surface['faceZones']:
                fail('internal_face_missing_zone',
                     f'Surface {label}: an internal face, but the exported '
                     f'mesh holds no face zone for it.',
                     surface=surface['patchUuid'])
        elif role == JUMP:
            # DP-6678 (R19). Its pair is held by its relation (_check_jump);
            # a jump surface the export made no pair of is said here.
            if surface['patchUuid'] not in jump_surfaces:
                fail('jump_not_split',
                     f'Surface {label}: a jump surface, but the export '
                     'did not split its faces into a pair of patches.',
                     surface=surface['patchUuid'])

    all_regions = list(by_region)
    for relation in relations:
        if relation['state'] != VALID:
            continue
        kind = relation['kind']
        owner = relation['owner']['solverName']
        neighbour = relation['neighbour']['solverName']
        label = (f'{_relation_kind_word(kind)} {relation["name"]}')
        if kind == JUMP_RELATION:
            _check_jump(relation, jump_records.get(relation['id']) or {},
                        patches, zones, fail)
            continue
        if relation['id'] in zone_records:
            _check_zone_interface(relation, zone_records[relation['id']],
                                  patches, zones, fail)
            continue
        if kind in (NON_CONFORMAL, PERIODIC) and not (owner and neighbour):
            warnings.append(
                f'{label[0].upper()}{label[1:]}: its sides could not be '
                'named from the patch identity or the recorded couplings, '
                'so its coupling was not checked by side.')
            continue
        exported: list[dict] = []
        coupled = False
        if kind == NON_CONFORMAL:
            first = _ncc_on(patches, owner, ('nonConformalMappedWall',))
            second = _ncc_on(patches, neighbour, ('nonConformalMappedWall',))
            exported = first + second
            coupled = bool(first and second and {p['region'] for p in first}
                           .isdisjoint({p['region'] for p in second}))
        elif kind == PERIODIC:
            ncc = (_ncc_on(patches, owner, ('nonConformalCyclic',))
                   + _ncc_on(patches, neighbour, ('nonConformalCyclic',)))
            cyclic = [p for p in patches if p['type'] == 'cyclic'
                      and p['name'] in (owner, neighbour)
                      and p['parameters'].get('neighbourPatch')
                      in (owner, neighbour)]
            exported = ncc or cyclic
            coupled = (len({p['parameters'].get('originalPatch')
                            for p in ncc}) == 2 or len(cyclic) == 2)
            # DP-6678. The relation says the form the mesh holds, and that
            # is the form it was set to.
            built = (FORM_NON_CONFORMAL if ncc else FORM_CONFORMAL
                     if cyclic else None)
            if coupled and built:
                authored = relation.get('form')
                relation['form'] = built
                if authored and authored != built:
                    fail('relation_form_mismatch',
                         f'{label[0].upper()}{label[1:]}: set '
                         f'{_FORM_WORDS[authored]}, but the exported mesh '
                         f'couples it {_FORM_WORDS[built]} ('
                         + ', '.join(sorted({p['name'] for p in exported}))
                         + f' of type {exported[0]["type"]}). Mesh the case '
                         'again, then export.',
                         relation=relation['id'])
        elif kind == CONFORMAL:
            wanted = {relation['owner']['region'],
                      relation['neighbour']['region']} & set(all_regions)
            mapped = [p for p in patches if p['type'] == 'mappedWall'
                      and p['parameters'].get('neighbourRegion')
                      and p['parameters'].get('neighbourRegion')
                      != p['region']]
            # DP-6061. A relation is one pair of regions. With a third, a
            # mapped patch touching one authored region may be another
            # interface's: the steel of the CHT tube meets both fluids, and
            # every relation claimed all four of its patches. Both sides
            # known: that pair only. Otherwise the pairs the known side is
            # in, and only when that is one pair.
            pairs = {frozenset((p['region'],
                                p['parameters'].get('neighbourRegion')))
                     for p in mapped}
            if len(wanted) == 2:
                pairs = {pair for pair in pairs if pair == wanted}
            elif wanted:
                pairs = {pair for pair in pairs if wanted <= pair}
            if len(pairs) > 1:
                fail('relation_ambiguous',
                     f'{label[0].upper()}{label[1:]}: its sides name '
                     + (f'only the region {next(iter(wanted))}'
                        if wanted else 'no exported region')
                     + ', and the exported mesh couples '
                     + ', '.join(sorted(' and '.join(sorted(pair))
                                        for pair in pairs))
                     + '. Name both regions on the relation, then export.',
                     relation=relation['id'])
                relation['exportedPatches'] = []
                relation['coupled'] = False
                continue
            mapped = [p for p in mapped
                      if frozenset((p['region'],
                                    p['parameters'].get('neighbourRegion')))
                      in pairs]
            exported = mapped
            coupled = len(all_regions) > 1 and len(mapped) >= 2
        relation['exportedPatches'] = [
            {'region': p['region'], 'patch': p['name'], 'type': p['type']}
            for p in exported]
        relation['coupled'] = coupled
        if coupled:
            _settle_side_regions(relation, exported, all_regions)
        for patch in exported:
            if relation['id'] not in patch['relationIds']:
                patch['relationIds'].append(relation['id'])
        if not coupled:
            fail('relation_not_coupled',
                 f'{label[0].upper()}{label[1:]}: authored, but the exported '
                 f'mesh does not couple it'
                 + (f' (sides {owner} and {neighbour})'
                    if owner or neighbour else '')
                 + '. '
                 + ('A non-conformal pair is coupled only when OpenFOAM is the '
                    'selected target: select it, mesh the case again with the '
                    'relation in place, then export.'
                    if kind == NON_CONFORMAL else
                    'Mesh the case again with the relation in place, then '
                    'export.'),
                 relation=relation['id'])

    for coupling in couplings:
        kind = _text(coupling.get('kind'))
        if kind == ZONE_INTERFACE:
            continue                    # held by _check_zone_interface
        if kind == JUMP_RELATION:
            continue                    # held by _check_jump (DP-6678, R19)
        name = _text(coupling.get('name')) or 'coupling'
        types = (('nonConformalMappedWall',) if kind == 'non_conformal'
                 else ('nonConformalCyclic',))
        sides = [_text(coupling.get('owner_patch')),
                 _text(coupling.get('neighbour_patch'))]
        missing = [side for side in sides if side
                   and not _ncc_on(patches, side, types)]
        if missing:
            fail('coupling_patch_missing',
                 f'Coupling {name}: the exported mesh holds no '
                 f'{types[0]} patch made from {", ".join(missing)}; the '
                 'coupled patches (empty by design) must be kept.',
                 coupling=name)


def _unresolved(document) -> list[dict]:
    items = []
    for key, row in sorted(((document or {}).get('geometry') or {}).items(),
                           key=lambda item: str(item[0])):
        if isinstance(row, dict) and _text(row.get('intentState')) \
                == 'unresolved':
            items.append({'surface': _text(row.get('name')) or str(key),
                          'patchUuid': _text(row.get('patchUuid')) or None,
                          'reason': _text(row.get('intentIssue'))})
    for key, relation in sorted(
            ((document or {}).get('surfaceRelations') or {}).items(),
            key=lambda item: str(item[0])):
        if isinstance(relation, dict) and _text(relation.get('state')) \
                not in ('', VALID):
            items.append({'relation': _text(relation.get('relationId'))
                          or str(key),
                          'name': _text(relation.get('name')),
                          'kind': _text(relation.get('kind')),
                          'reason': _text(relation.get('stateReason'))})
    return items


def _write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(document, indent=2, sort_keys=False)
                         + '\n', encoding='utf-8', newline='\n')
    os.replace(temporary, path)


def _raise_if_failed(result: HandoffResult, what: str) -> HandoffResult:
    if result.passed:
        return result
    lines = '; '.join(item['message'] for item in result.failures)
    raise HandoffVerificationError(
        f'The {what} does not carry what was authored, so it is not reported '
        f'as exported: {lines} (details in {result.summary()["path"]}).',
        result)


def write_openfoam_handoff(case_root, *, source_case=None, db=None,
                           couplings=None, route: str = '',
                           raise_on_failure: bool = True,
                           check_warnings=(),
                           mesh_layout: dict | None = None) -> HandoffResult:
    """Write ``<case_root>/constant/foammesh_handoff.json`` and verify.

    Run once, at the very end of the OpenFOAM export, after the last utility
    and the void-patch sweep, so the checksums are of the files as delivered.
    Raises :class:`HandoffVerificationError` (after writing) when the export
    does not carry the authored intent.

    DP-6678. *check_warnings* are sentences about the Quality step's
    checkMesh (``foammesh_records.stored_extra_check_warnings``), listed in
    the validation warnings: this export runs no check of its own.
    """
    case_root = Path(case_root)
    document = build_openfoam_document(
        case_root, source_case=source_case, db=db, couplings=couplings,
        route=route, mesh_layout=mesh_layout)
    listed = document['validation']['warnings']
    listed.extend(line for line in dict.fromkeys(check_warnings or ())
                  if line and line not in listed)
    path = case_root / 'constant' / OPENFOAM_SIDECAR
    _write_json(path, document)
    result = HandoffResult(path, document, f'constant/{OPENFOAM_SIDECAR}')
    return _raise_if_failed(result, 'exported mesh') \
        if raise_on_failure else result


# --------------------------------------------------------------------------- #
# SU2
# --------------------------------------------------------------------------- #

_MARKER = re.compile(r'MARKER_TAG\s*=\s*(\S+)\s*\r?\n\s*MARKER_ELEMS\s*=\s*'
                     r'(\d+)')


def su2_markers(path: Path) -> list[tuple[str, int]]:
    """``(marker, element count)`` per ``MARKER_TAG`` of an SU2 file."""
    text = Path(path).read_text(encoding='utf-8', errors='replace')
    return [(name, int(count)) for name, count in _MARKER.findall(text)]


def run_surface_intent(run: Mapping | None) -> dict:
    """The ``surfaceIntent`` block of a kept Gmsh run's own ``job.json``."""
    if not run:
        return {}
    root = Path(str(run.get('run_path') or ''))
    try:
        job = json.loads((root / 'job.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    block = ((job.get('intent') or {}).get('surfaceIntent') or {}) \
        if isinstance(job, dict) else {}
    return block if isinstance(block, dict) else {}


def su2_intent_refusal(case_path, run: Mapping | None) -> str:
    """Why the authored intent of the run cannot be exported as SU2, or ``''``.

    DP-5765. SU2's file is one zone of markers (SR0 probe 6): a region
    interface, conformal or not, and an internal face have no form in it,
    so the export is refused and the reason names each one. A periodic pair
    and a blocking baffle are not refused: their markers are written and the
    coupling is the SU2 configuration's (:func:`su2_notes`).
    """
    block = run_surface_intent(run)
    named = []
    for relation in block.get('relations') or ():
        if not isinstance(relation, dict):
            continue
        if relation.get('kind') in (CONFORMAL, NON_CONFORMAL) and \
                relation.get('state', VALID) == VALID:
            named.append(f'{_relation_kind_word(relation["kind"])} '
                         f'{relation.get("name") or relation.get("relationId")}')
    for surface in block.get('surfaces') or ():
        if isinstance(surface, dict) and surface.get('role') == INTERNAL \
                and not isinstance(surface.get('jump'), dict) \
                and surface.get('state', VALID) == VALID:
            # DP-6710. A jump surface the run cracked into two markers is
            # not an internal face of the SU2 file (``su2_jumps``).
            named.append(f'internal face {surface.get("name")}')
    try:
        from foammesh.core.gmsh.role_publication import recorded_couplings
        recorded = recorded_couplings(case_path) if case_path else []
    except Exception:  # noqa: BLE001
        recorded = []
    for coupling in recorded:
        label = (f'region interface (non-conformal) '
                 f'{coupling.get("name") or coupling.get("relationId")}')
        if coupling.get('kind') == 'non_conformal' and not any(
                str(coupling.get('name') or '') in item for item in named):
            named.append(label)
    if not named:
        return ''
    return ('SU2 cannot express what this mesh was authored with: '
            + ', '.join(dict.fromkeys(named))
            + '. An SU2 file is one zone of boundary markers; a region '
              'interface needs one zone per region and an internal face is '
              'not a boundary, so writing markers for them would drop the '
              'coupling without a word. Export OpenFOAM instead, or remove '
              'the interface / internal face and mesh again for SU2.')


def su2_jumps(run: Mapping | None) -> list[dict]:
    """DP-6710. The jump surfaces an SU2 run cracked into two markers.

    One ``{'name', 'scope', 'kind', 'sides': [first, second]}`` per
    surface of the run's job that carries ``jump`` (an SU2 job only:
    ``core/gmsh/surface_roles.lowered_surface_intent``).
    """
    found = []
    for surface in run_surface_intent(run).get('surfaces') or ():
        if not isinstance(surface, dict) or surface.get('state', VALID) \
                != VALID:
            continue
        jump = surface.get('jump')
        sides = jump.get('sides') if isinstance(jump, dict) else None
        if not isinstance(sides, list) or len(sides) != 2:
            continue
        found.append({'name': str(surface.get('name') or ''),
                      'scope': str(surface.get('scope') or '') or None,
                      'kind': str(jump.get('kind') or '') or None,
                      'sides': [str(sides[0]), str(sides[1])]})
    return found


def su2_notes(run: Mapping | None) -> list[str]:
    """What an SU2 export result says beside its markers."""
    notes = [MARKERS_ARE_NOT_COUPLING]
    for jump in su2_jumps(run):
        first, second = jump['sides']
        kind = {'fan': 'a fan', 'porous': 'a porous sheet'}.get(
            jump['kind'] or '', 'a jump surface')
        notes.append(
            f'Jump surface {jump["name"]} ({kind}): the file holds its two '
            f'sides as the markers {first} and {second}, on duplicated '
            'nodes, not the jump across them. Set the jump in the SU2 '
            'configuration on those two markers.')
    for relation in run_surface_intent(run).get('relations') or ():
        if not isinstance(relation, dict) or relation.get('kind') != PERIODIC:
            continue
        name = relation.get('name') or relation.get('relationId')
        owner = relation.get('ownerName') or relation.get('ownerScope')
        neighbour = relation.get('neighbourName') \
            or relation.get('neighbourScope')
        centre = ' '.join(f'{v:g}' for v in relation.get('rotationCentre')
                          or (0.0, 0.0, 0.0))
        axis = relation.get('rotationAxis') or (0.0, 0.0, 1.0)
        angle = float(relation.get('rotationAngleDegrees') or 0.0)
        angles = ' '.join(f'{float(v) * angle:g}' for v in axis) \
            if relation.get('transform') in ('rotation', 'rotational') \
            else '0 0 0'
        shift = ' '.join(f'{float(v):g}' for v in relation.get('translation')
                         or (0.0, 0.0, 0.0))
        notes.append(
            f'Periodic pair {name}: the file holds the two markers {owner} '
            f'and {neighbour}, not their coupling. Set it in the SU2 '
            f'configuration: MARKER_PERIODIC= ( {owner}, {neighbour}, '
            f'{centre}, {angles}, {shift} ) (rotation centre, rotation '
            f'angles in degrees, translation).')
    return notes


def write_su2_handoff(su2_path, *, case_path=None, run: Mapping | None = None,
                      notes: Iterable[str] = ()) -> HandoffResult:
    """Write ``<stem>.foammesh_handoff.json`` beside an exported ``.su2``."""
    su2_path = Path(su2_path)
    identity = pid.read_case_identity(case_path) if case_path else None
    block = run_surface_intent(run)
    roles = {str(item.get('name')): item for item in block.get('surfaces')
             or () if isinstance(item, dict)}
    patches, failures = [], []
    names = set()
    # DP-6710. Each side of a cracked jump surface: its surface and side.
    jumps = su2_jumps(run)
    sides_of = {side: (jump, index) for jump in jumps
                for index, side in enumerate(jump['sides'])}
    for marker, count in su2_markers(su2_path):
        found = pid.exported_identity(identity, marker)
        jump_side = sides_of.get(marker)
        if jump_side is not None and not found.sources:
            jump, index = jump_side
            base = pid.exported_identity(identity, jump['name'])
            found = pid.ExportedIdentity(
                base.generator, base.sources,
                side=('first', 'second')[index], based_on=jump['name'])
        source = found.sources[0] if found.sources else None
        authored = roles.get(marker) or roles.get(found.based_on) or {}
        if jump_side is not None:
            authored = {**authored, 'role': JUMP}
        if marker in names:
            failures.append({'code': 'duplicate_patch',
                             'message': f'The SU2 file names marker {marker} '
                                        'twice.', 'patch': marker})
        names.add(marker)
        patches.append({
            'region': DEFAULT_REGION, 'name': marker, 'type': 'marker',
            'nFaces': count, 'startFace': None, 'origin': found.generator,
            'identity': source.origin if source is not None else '',
            'side': found.side, 'basedOn': found.based_on,
            'auxiliary': False,
            'sources': [_source(item) for item in found.sources],
            'role': authored.get('role') or None,
            'purpose': (authored.get('boundaryCategory')
                        or (source.category if source is not None else '')
                        or None),
            'purposeSource': ('authored' if authored.get('boundaryCategory')
                              else 'prepared' if source is not None
                              else None),
            'relationIds': [], 'parameters': {}})
    counts = {patch['name']: patch['nFaces'] for patch in patches}
    jump_relations = []
    for jump in jumps:
        first, second = jump['sides']
        relation_id = f'jump-{jump["scope"] or jump["name"]}'
        missing = [side for side in (first, second) if side not in counts]
        if missing:
            failures.append({
                'code': 'jump_sides_missing',
                'message': f'Jump surface {jump["name"]}: the SU2 file holds '
                           f'no marker {" or ".join(missing)}, so its two '
                           'sides were not written.',
                'relation': relation_id})
        elif counts[first] != counts[second]:
            failures.append({
                'code': 'jump_sides_mixed',
                'message': f'Jump surface {jump["name"]}: its markers '
                           f'{first} ({counts[first]} faces) and {second} '
                           f'({counts[second]} faces) are not the two sides '
                           'of one sheet.',
                'relation': relation_id})
        for patch in patches:
            if patch['name'] in (first, second):
                patch['relationIds'].append(relation_id)
        sides = {
            side: {'solverName': name, 'patchUuid': jump['scope'],
                   'displayName': jump['name'], 'region': DEFAULT_REGION}
            for side, name in (('owner', first), ('neighbour', second))}
        jump_relations.append({
            'id': relation_id, 'name': jump['name'], 'kind': JUMP_RELATION,
            'jumpKind': jump['kind'], 'state': VALID, 'shared': False,
            'form': FORM_CONFORMAL, 'transform': {},
            'owner': sides['owner'], 'neighbour': sides['neighbour'],
            'exportedPatches': [
                {'region': DEFAULT_REGION, 'patch': name, 'type': 'marker'}
                for name in (first, second) if name in counts],
            # Markers are not coupling: the jump is the SU2 configuration's.
            'coupled': False,
            'jumpSurface': {
                'kind': jump['kind'], 'form': FORM_CONFORMAL,
                'region': DEFAULT_REGION, 'patchUuid': jump['scope'],
                'faceZone': None, 'ownerPatch': first,
                'neighbourPatch': second, 'coupledPatches': {}}})
    unsupported = []
    for relation in block.get('relations') or ():
        if isinstance(relation, dict) and relation.get('kind') == PERIODIC:
            unsupported.append({
                'relation': relation.get('relationId'),
                'name': relation.get('name'), 'kind': PERIODIC,
                'reason': 'SU2 carries the two markers; the periodic '
                          'coupling is MARKER_PERIODIC in the SU2 '
                          'configuration, which FoamMesh does not write.'})
    unsupported.append({'kind': 'regions', 'reason':
                        'An SU2 file is one zone; volume (region) identity '
                        'is not carried.'})
    relations = []
    for relation in block.get('relations') or ():
        if not isinstance(relation, dict):
            continue
        relations.append({
            'id': str(relation.get('relationId') or ''),
            'name': str(relation.get('name') or ''),
            'kind': relation.get('kind'), 'state': relation.get('state', VALID),
            # DP-6678. SU2 joins a periodic pair node to node: conformal.
            'form': (FORM_CONFORMAL
                     if relation.get('kind') in (PERIODIC, CONFORMAL)
                     else FORM_NON_CONFORMAL
                     if relation.get('kind') == NON_CONFORMAL else None),
            'transform': {key: relation.get(key) for key in (
                'transform', 'translation', 'rotationCentre', 'rotationAxis',
                'rotationAngleDegrees') if key in relation},
            'owner': {'solverName': relation.get('ownerName'),
                      'patchUuid': relation.get('ownerScope')},
            'neighbour': {'solverName': relation.get('neighbourName'),
                          'patchUuid': relation.get('neighbourScope')},
            'exportedPatches': [], 'coupled': False})
    relations += jump_relations
    jump_names = {jump['name'] for jump in jumps}
    surfaces = []
    if identity is not None:
        for item in identity.entries:
            if item.patch_uuid:
                surfaces.append({
                    'patchUuid': item.patch_uuid,
                    'displayName': item.display_name,
                    'solverName': item.solver_name,
                    'role': (JUMP if item.solver_name in jump_names
                             else (roles.get(item.solver_name)
                                   or {}).get('role')),
                    'purpose': item.category or None,
                    'meshPatchType': None,
                    'exportedPatches': [
                        {'region': DEFAULT_REGION, 'patch': p['name'],
                         'type': 'marker'} for p in patches
                        if any(s['patchUuid'] == item.patch_uuid
                               for s in p['sources'])],
                    'faceZones': []})
    files = {su2_path.name: file_checksum(su2_path)}
    document = {
        'schema': SCHEMA_ID, 'schemaVersion': SCHEMA_VERSION,
        'producer': _producer(), 'route': 'gmsh', 'target': 'su2',
        'mesh': {'format': 'su2', 'lengthUnit': 'm', 'files': files,
                 'revision': _revision(files)},
        'regions': [{'name': DEFAULT_REGION, 'id': None,
                     'fluidSolid': 'unknown', 'meshPath': su2_path.name,
                     'cells': None}],
        'patches': patches, 'surfaces': surfaces, 'relations': relations,
        'zones': [], 'auxiliaryPatches': [], 'unsupported': unsupported,
        'validation': {
            'status': 'failed' if failures else 'passed',
            'checkedAgainst': 'the markers of the SU2 file and the surface '
                              'roles of the Gmsh run that wrote it',
            'failures': failures, 'warnings': list(notes),
            'unresolved': [], 'sharedValidation': None},
    }
    path = su2_path.with_name(su2_path.stem + SU2_SIDECAR_SUFFIX)
    _write_json(path, document)
    return HandoffResult(path, document, path.name)
