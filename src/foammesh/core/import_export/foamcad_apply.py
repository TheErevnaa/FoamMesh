"""Applying a FoamCAD model (``.foamcad``) to a case.

Loading the file is the apply (FoamCAD hand-off part 2, R2 to R5, R10 and
R17): the geometry of the mesh route is taken into the case's geometry store,
and everything the model states -- surface names and types, bodies, pairs,
the set-up data -- is written to the project in one transaction. The facade
operation ``geometry.import_foamcad`` runs :class:`FoamCadApply`; the window
and the local API both go through that operation.

The pieces, each usable on its own:

* :func:`plan_import` -- what a hand-off says is to be written (pure);
* :func:`match_faces` -- which held BREP face each named face is (pure);
* :class:`FoamCadApply` -- open, stage the files, write the rows; a failure
  at any step leaves the case as it was.

No Qt here.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from foammesh.db import surface_intent as model

from .foamcad_file import FoamCadRefusal, open_foamcad

logger = logging.getLogger(__name__)

ROUTES = ('gmsh', 'snappy')
OPERATION = 'geometry.import_foamcad'
STEP_LABEL = 'Load FoamCAD model'

#: The role name a fan or porous surface arrives under.
JUMP_SURFACE = 'jumpSurface'
JUMP_REASON = ('FoamMesh does not make the coupled patches of a fan or porous '
               'surface yet')

KEEP_MINE = 'keep_mine'
TAKE_THEIRS = 'take_theirs'
CHOICES = (KEEP_MINE, TAKE_THEIRS)

#: How close a held face must be to the one the model names, as a fraction
#: of the model's diagonal (and of its square for the area).
FACE_TOLERANCE = 1e-6

_KINDS = {'periodic': model.PERIODIC,
          'regionInterfaceConformal': model.CONFORMAL,
          'regionInterfaceNonConformal': model.NON_CONFORMAL,
          'slidingInterface': model.NON_CONFORMAL}
_CATEGORIES = ('wall', 'inlet', 'outlet', 'symmetry', 'wedge', 'far_field',
               'interface', 'unclassified')
#: What FoamCAD states on a surface for sizing, with the words the report
#: uses for one that filled no field.
_SURFACE_HINTS = {
    'sizeHint': 'size at a surface',
    'curvaturePoints': 'curvature points per circle',
    'minCurvatureRadius': 'smallest curvature radius',
    'minFeatureSize': 'smallest feature size',
    'tessellationDeviation': 'tessellation deviation',
}
#: How a value this load filled is told from FoamMesh's own proposals.
SIZING_RULE = 'FoamCAD'
#: The range of a surface refinement level (``configurations_schema``).
MAX_LEVEL = 10
#: Set-up entries FoamMesh keeps and has no sizing field for.
_MESHING_KEPT = {
    'wallThickness': 'wall thickness of thin solids',
    'featureEdges': 'feature edges',
    'refinementVolumes': 'refinement volumes',
    'gaps': 'gaps between surfaces',
}
#: Never kept from a set-up block: the model states no motion.
_MOTION_KEYS = frozenset({'speed', 'rpm', 'omega', 'angularVelocity',
                          'angularSpeed', 'motion', 'direction', 'gravity'})


class ApplyRefusal(Exception):
    """Why a ``.foamcad`` that opened cannot be applied: nothing is written.

    The same three things a :class:`FoamCadRefusal` carries: ``code``,
    the sentence for the person and the ids it is about.
    """

    def __init__(self, code: str, message: str, ids=()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.ids = [str(item) for item in ids]


# --------------------------------------------------------------------------- #
# The plan: what the hand-off says is to be written
# --------------------------------------------------------------------------- #

@dataclass
class SurfacePlan:
    id: str
    name: str
    body: str
    #: The Plan 49 role, or '' where the model's role is one FoamMesh does
    #: not build (``issue`` then says why).
    role: str
    category: str | None
    patch_type: str | None
    issue: str = ''
    jump: bool = False
    #: ``[{index, area, centroid}]`` of the BREP faces, as the file gives.
    faces: list = field(default_factory=list)
    step_name: str = ''
    stl_file: str = ''

    def stated(self) -> dict:
        """The values a person can change after the load (R5)."""
        return {'role': self.role or None, 'category': self.category,
                'patch_type': self.patch_type}


@dataclass
class BodyPlan:
    id: str
    name: str
    region_type: str
    role: str
    inside_point: tuple | None
    surfaces: list


@dataclass
class RelationPlan:
    id: str
    name: str
    kind: str
    #: ``conformal`` or ``nonConformal``: the form the pair arrives in.
    form: str
    file_kind: str
    owner: str
    neighbour: str
    #: The ids of the bodies on its two sides, and of its rotating zone.
    owner_region: str
    neighbour_region: str
    zone: str
    #: The relation's transform fields, by their storage names.
    fields: dict = field(default_factory=dict)
    check: dict | None = None
    sector_count: int | None = None


@dataclass
class ImportPlan:
    route: str
    document: str
    surfaces: list
    bodies: list
    relations: list
    unsupported: list
    setup: dict
    provenance: dict
    #: ``{surface id: {sizeHint, curvaturePoints, minCurvatureRadius,
    #: minFeatureSize, tessellationDeviation}}``: what FoamCAD states on a
    #: surface for sizing, the positive numbers only.
    hints: dict
    #: What the set-up's meshing block holds that fills no field here.
    meshing_kept: list
    warnings: list

    def surface(self, identity) -> SurfacePlan | None:
        return next((item for item in self.surfaces
                     if item.id == identity), None)

    def body(self, identity) -> BodyPlan | None:
        return next((item for item in self.bodies if item.id == identity),
                    None)


def _vector(value) -> tuple | None:
    try:
        numbers = tuple(float(item) for item in value)
    except (TypeError, ValueError):
        return None
    return numbers if len(numbers) == 3 else None


def _form(kind: str, relation_kind: str, route: str) -> str:
    if kind == 'cyclic':
        # Snappy makes a periodic pair non-conformal; the form stays a field
        # the person can change.
        return 'nonConformal' if route == 'snappy' else 'conformal'
    if kind == 'regionInterface':
        return ('conformal' if relation_kind == 'regionInterfaceConformal'
                else 'nonConformal')
    if relation_kind == 'regionInterfaceConformal':
        return 'conformal'
    return 'nonConformal'


def _transform_fields(pair: dict) -> dict:
    transform = pair.get('transform') or {}
    kind = str(transform.get('type') or 'coincident')
    values: dict = {'transform': kind if kind in (
        'coincident', 'translational', 'rotational') else 'coincident'}
    if kind == 'translational':
        vector = _vector(transform.get('separationVector'))
        if vector is not None:
            for axis, number in zip('XYZ', vector):
                values[f'translation{axis}'] = number
    elif kind == 'rotational':
        centre = _vector(transform.get('rotationCentre'))
        axis_vector = _vector(transform.get('rotationAxis'))
        for prefix, vector in (('rotationCentre', centre),
                               ('rotationAxis', axis_vector)):
            if vector is not None:
                for axis, number in zip('XYZ', vector):
                    values[f'{prefix}{axis}'] = number
        angle = transform.get('rotationAngleDegrees')
        if isinstance(angle, (int, float)):
            values['rotationAngleDegrees'] = float(angle)
    tolerance = pair.get('matchTolerance')
    if isinstance(tolerance, (int, float)) and tolerance > 0:
        values['matchTolerance'] = float(tolerance)
    return values


def _without_motion(value):
    if isinstance(value, dict):
        return {key: _without_motion(item) for key, item in value.items()
                if key not in _MOTION_KEYS}
    if isinstance(value, list):
        return [_without_motion(item) for item in value]
    return value


def plan_import(handoff: dict, route: str) -> ImportPlan:
    """What loading *handoff* on *route* writes. Pure: reads nothing else.

    Raises :class:`ApplyRefusal` for a route the file has no geometry for,
    or a set-up entry that names a pair the file does not describe.
    """
    if route not in ROUTES:
        raise ApplyRefusal('unknown_route',
                           f'The mesh route must be one of {", ".join(ROUTES)}.')
    pair_rows = [row for row in handoff.get('pairs') or ()
                 if isinstance(row, dict)]
    relation_of = {}
    for row in pair_rows:
        kind = _KINDS.get(str(row.get('relationKind') or ''))
        if kind is None:
            continue
        for side in (row.get('sideA'), row.get('sideB')):
            relation_of[side] = kind

    unsupported = [dict(item) for item in handoff.get('unsupported') or ()
                   if isinstance(item, dict)]
    surfaces = []
    for row in handoff.get('surfaces') or ():
        role = str(row.get('surfaceRole') or '')
        issue = ''
        jump = role == JUMP_SURFACE
        coupled = relation_of.get(row.get('id'))
        if jump:
            issue, role = JUMP_REASON, ''
            unsupported.append({'id': row.get('id'), 'kind': JUMP_SURFACE,
                                'name': row.get('name'),
                                'message': JUMP_REASON})
        elif coupled is not None:
            # The pair says what its sides are: a periodic side stays an
            # external boundary, an interface side takes the relation's kind.
            role = model.EXTERNAL if coupled == model.PERIODIC else coupled
        elif role not in model.ROLES:
            issue = (f'the model calls this surface "{role}", which FoamMesh '
                     'has no role for' if role else
                     'the model does not say what this surface is')
            unsupported.append({'id': row.get('id'), 'kind': 'surfaceRole',
                                'name': row.get('name'), 'message': issue})
            role = ''
        category = patch_type = None
        if role == model.EXTERNAL:
            category = str(row.get('boundaryCategory') or '')
            if category not in _CATEGORIES:
                category = 'unclassified'
            patch_type = str(row.get('meshPatchType') or '')
            if patch_type not in model.FREE_PATCH_TYPES:
                # A side of a pair arrives with no type of its own: the
                # coupled type is made from its relation, and the surface
                # holds the plain type an external boundary needs.
                from foammesh.db.surface_authoring import default_patch_type
                patch_type = default_patch_type(category)
        source = row.get('in') or {}
        surfaces.append(SurfacePlan(
            id=str(row.get('id')), name=str(row.get('name') or row.get('id')),
            body=str(row.get('body') or ''), role=role, category=category,
            patch_type=patch_type, issue=issue, jump=jump,
            faces=[dict(item) for item in
                   (source.get('brep') or {}).get('faces') or ()],
            step_name=str((source.get('step') or {}).get('faceName') or ''),
            stl_file=str((source.get('stl') or {}).get('file') or '')))

    bodies = [BodyPlan(
        id=str(row.get('id')), name=str(row.get('name') or row.get('id')),
        region_type='solid' if row.get('regionType') == 'solid' else 'fluid',
        role=str(row.get('role') or ''),
        inside_point=_vector(row.get('insidePoint')),
        surfaces=[str(item) for item in row.get('boundarySurfaces') or ()])
        for row in handoff.get('bodies') or () if isinstance(row, dict)]

    relations = []
    for row in pair_rows:
        relation_kind = str(row.get('relationKind') or '')
        kind = _KINDS.get(relation_kind)
        if kind is None:
            unsupported.append({
                'id': row.get('id'), 'kind': 'pair', 'name': row.get('name'),
                'message': f'a "{relation_kind}" pair is a kind FoamMesh '
                           'has no relation for'})
            continue
        relations.append(RelationPlan(
            id=str(row.get('id')), name=str(row.get('name') or row.get('id')),
            kind=kind,
            form=_form(str(row.get('kind') or ''), relation_kind, route),
            file_kind=str(row.get('kind') or ''),
            owner=str(row.get('sideA')), neighbour=str(row.get('sideB')),
            owner_region=str(row.get('regionA') or ''),
            neighbour_region=str(row.get('regionB') or ''),
            zone=str(row.get('zone') or ''),
            fields=_transform_fields(row),
            check=dict(row['check']) if isinstance(row.get('check'), dict)
            else None,
            sector_count=row.get('sectorCount')
            if isinstance(row.get('sectorCount'), int) else None))

    setup = _without_motion(dict(handoff.get('setup') or {}))
    known_pairs = {str(row.get('id')) for row in pair_rows}
    unknown = sorted({str(item.get('pair')) for item in _items(setup)
                      if isinstance(item.get('pair'), str)
                      and item['pair'] not in known_pairs})
    if unknown:
        raise ApplyRefusal(
            'unknown_pair',
            'The set-up data of this .foamcad names a pair the file does '
            'not describe (' + ', '.join(unknown) + '). Save the model '
            'again in FoamCAD.', unknown)
    for item in setup.get('jumpSurfaces') or ():
        if isinstance(item, dict):
            item.setdefault('reason', JUMP_REASON)
    listed = {str(item.get('surface')) for item in
              setup.get('jumpSurfaces') or () if isinstance(item, dict)}
    for surface in surfaces:
        if surface.jump and surface.id not in listed:
            setup.setdefault('jumpSurfaces', []).append(
                {'surface': surface.id, 'name': surface.name,
                 'reason': JUMP_REASON})

    meshing = setup.get('meshing') if isinstance(
        setup.get('meshing'), dict) else {}
    hints = {}
    for item in meshing.get('surfaces') or ():
        if not isinstance(item, dict):
            continue
        stated = {key: float(item[key]) for key in _SURFACE_HINTS
                  if isinstance(item.get(key), (int, float))
                  and not isinstance(item.get(key), bool)
                  and math.isfinite(item[key]) and item[key] > 0}
        if stated:
            hints[str(item.get('surface'))] = stated
    kept = [label for key, label in _MESHING_KEPT.items()
            if meshing.get(key)]

    listed_geometry = [row for row in handoff.get('geometry') or ()
                       if isinstance(row, dict)]
    provenance = {
        'operation': OPERATION,
        'units': handoff.get('units'),
        'producer': handoff.get('producer'),
        'model': handoff.get('source'),
        'sha256': {
            **{str(row['file']): row.get('sha256') for row in listed_geometry
               if row.get('file')},
            **{str(row.get('directory') or '') + str(name): digest
               for row in listed_geometry
               for name, digest in (row.get('sha256ByFile') or {}).items()}},
    }
    return ImportPlan(
        route=route,
        document=str((handoff.get('source') or {}).get('document') or ''),
        surfaces=surfaces, bodies=bodies, relations=relations,
        unsupported=unsupported, setup=setup, provenance=provenance,
        hints=hints, meshing_kept=kept,
        warnings=[dict(item) if isinstance(item, dict) else
                  {'message': str(item)}
                  for item in (handoff.get('validation') or {})
                  .get('findings') or ()])


def _items(value):
    """Every mapping inside *value*, at any depth."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _items(item)
    elif isinstance(value, list):
        for item in value:
            yield from _items(item)


# --------------------------------------------------------------------------- #
# BREP faces: which held face each named face is
# --------------------------------------------------------------------------- #

def _same_face(wanted: dict, held: dict, diagonal: float) -> bool:
    length = FACE_TOLERANCE * max(float(diagonal), 1e-30)
    try:
        if abs(float(wanted['area']) - float(held['area'])) \
                > FACE_TOLERANCE * max(float(diagonal) ** 2, 1e-30):
            return False
        return math.dist([float(item) for item in wanted['centroid']],
                         [float(item) for item in held['centroid']]) <= length
    except (KeyError, TypeError, ValueError):
        return False


def match_faces(wanted: list, held: list, diagonal: float) -> dict:
    """``{position in wanted: key of the held face}``, or a refusal.

    *wanted* is ``[{surface, name, body, index, area, centroid}]``: the faces
    the model names, with the 1-based ``TopExp::MapShapes`` index it gives
    each. *held* is ``[{key, index, body, area, centroid}]``: the faces read
    from the BREP, in metres. A face is taken by its index when the area and
    the centre of area agree within :data:`FACE_TOLERANCE` of *diagonal*.
    One that does not agree is looked for by area and centre among the faces
    not yet taken; two coincident copies (the two sides of an interface) are
    told apart by the solid the rest of the body's faces were found in.

    Raises :class:`ApplyRefusal` naming the faces when one cannot be found
    or the match is not unique.
    """
    by_index: dict = {}
    for item in held:
        by_index.setdefault(int(item.get('index') or 0), []).append(item)
    taken: dict = {}
    found: dict = {}
    body_of: dict = {}

    def take(position, item):
        found[position] = item['key']
        taken[item['key']] = position
        if item.get('body') is not None:
            body_of.setdefault(wanted[position].get('body'), set()).add(
                item['body'])

    pending = []
    for position, face in enumerate(wanted):
        candidates = [item for item in by_index.get(int(face.get('index')
                                                        or 0), ())
                      if item['key'] not in taken
                      and _same_face(face, item, diagonal)]
        if candidates:
            take(position, candidates[0])
        else:
            pending.append(position)

    def candidates_of(position):
        return [item for item in held if item['key'] not in taken
                and _same_face(wanted[position], item, diagonal)]

    # The ones only one held face can be, first: each fixes the solid its
    # body was read as, which is what tells two coincident copies apart.
    progress = True
    while pending and progress:
        progress = False
        for position in list(pending):
            options = candidates_of(position)
            homes = body_of.get(wanted[position].get('body')) or set()
            if len(options) > 1 and len(homes) == 1:
                options = [item for item in options
                           if item.get('body') in homes]
            if len(options) == 1:
                take(position, options[0])
                pending.remove(position)
                progress = True

    if pending:
        missing = [position for position in pending
                   if not candidates_of(position)]
        chosen = missing or pending

        def label(position):
            face = wanted[position]
            return f'{face.get("name")} (face {face.get("index")})'

        names = ', '.join(label(position) for position in chosen)
        ids = sorted({str(wanted[position].get('surface'))
                      for position in chosen})
        if missing:
            raise ApplyRefusal(
                'face_not_found',
                'The geometry in this .foamcad does not hold the faces its '
                f'description names: {names}. Save the model again in '
                'FoamCAD.', ids)
        raise ApplyRefusal(
            'face_match_not_unique',
            'These faces could not be told apart in the geometry of this '
            f'.foamcad (more than one face has the same area and centre): '
            f'{names}. Save the model again in FoamCAD.', ids)
    return found


# --------------------------------------------------------------------------- #
# The model a case was made from (R5)
# --------------------------------------------------------------------------- #

def stored_setup(document) -> dict:
    """The set-up data a case holds, as written by the last load ({} if none)."""
    block = (document or {}).get('setupData') if isinstance(
        document, dict) else None
    text = (block or {}).get('document') if isinstance(block, dict) else ''
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def made_from(document, handoff: dict) -> bool:
    """Whether the case *document* belongs to was made from this model.

    The same ``source.document`` and at least one surface or body id in
    common: a later save of the model adds and removes some, never all.
    """
    stored = stored_setup(document)
    loaded = stored.get('model') or {}
    name = str((handoff.get('source') or {}).get('document') or '')
    if not name or str(loaded.get('document') or '') != name:
        return False
    held = set(stored.get('surfaces') or {}) | set(stored.get('bodies') or {})
    named = {str(row.get('id')) for key in ('surfaces', 'bodies')
             for row in handoff.get(key) or () if isinstance(row, dict)}
    return bool(held & named)


def default_route(document, handoff: dict) -> str:
    """The case's engine; else the route this model was last loaded for;
    else the route the file has geometry for (Gmsh first)."""
    engine = model._text(((document or {}).get('mesh') or {})
                         .get('engine')).lower()
    if engine in ROUTES:
        return engine
    if made_from(document, handoff):
        last = str((stored_setup(document).get('model') or {})
                   .get('route') or '')
        if last in ROUTES:
            return last
    roles = [str(row.get('role') or '') for row in handoff.get('geometry')
             or () if isinstance(row, dict)]
    return 'gmsh' if 'gmsh' in roles or 'snappy' not in roles else 'snappy'


def prepare(package, document, route: str | None = None) -> ImportPlan:
    """What loading *package* into the case of *document* would write.

    *route* left out is the case's engine, else the route the file has
    geometry for. Raises :class:`ApplyRefusal` when the route is unknown,
    a pair names a surface the file does not hold, or the file carries no
    geometry for the route. Nothing is read from disk or written.
    """
    handoff = package.handoff
    route = str(route or '').strip().lower() or default_route(
        document, handoff)
    plan = plan_import(handoff, route)
    if package.geometry('gmsh' if route == 'gmsh' else 'snappy') is None:
        raise ApplyRefusal(
            'no_geometry',
            f'This .foamcad carries no geometry for the {route} route. '
            'Save the model again in FoamCAD with that route chosen.')
    return plan


# --------------------------------------------------------------------------- #
# The apply
# --------------------------------------------------------------------------- #

class _StoreSnapshot:
    """The geometry store as it was, to put back when a load fails."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.existed = self.root.is_dir()
        self.files = {}
        self.folders = set()
        self.sections = set()
        if self.existed:
            for path in self.root.iterdir():
                if path.is_file():
                    self.files[path.name] = path.read_bytes()
                else:
                    self.folders.add(path.name)
            sections = self.root / 'foamcad'
            if sections.is_dir():
                self.sections = {path.name for path in sections.iterdir()}

    def restore(self) -> None:
        if not self.root.is_dir():
            return
        if not self.existed:
            shutil.rmtree(self.root, ignore_errors=True)
            return
        for path in list(self.root.iterdir()):
            if path.is_file():
                if path.name not in self.files:
                    path.unlink()
            elif path.name == 'foamcad':
                for section in list(path.iterdir()):
                    if section.name not in self.sections:
                        shutil.rmtree(section, ignore_errors=True)
                if 'foamcad' not in self.folders and not any(path.iterdir()):
                    path.rmdir()
            elif path.name not in self.folders:
                shutil.rmtree(path, ignore_errors=True)
        for name, data in self.files.items():
            target = self.root / name
            if not target.is_file() or target.read_bytes() != data:
                target.write_bytes(data)


def _ascii_stl(path: Path, name: str, polydata) -> int:
    """Write the triangles of *polydata* as one ASCII solid; their count."""
    import numpy as np
    from vtkmodules.util.numpy_support import vtk_to_numpy

    count = int(polydata.GetNumberOfCells())
    lines = [f'solid {name}']
    if count:
        points = vtk_to_numpy(polydata.GetPoints().GetData()).astype(float)
        cells = vtk_to_numpy(polydata.GetPolys().GetConnectivityArray())
        offsets = vtk_to_numpy(polydata.GetPolys().GetOffsetsArray())
        count = 0
        for begin, end in zip(offsets[:-1], offsets[1:]):
            if end - begin != 3:
                continue
            a, b, c = (points[index] for index in cells[begin:end])
            normal = np.cross(b - a, c - a)
            length = float(np.linalg.norm(normal))
            normal = normal / length if length else normal
            lines.append('facet normal {0!r} {1!r} {2!r}'.format(
                *map(float, normal)))
            lines.append('outer loop')
            lines += ['vertex {0!r} {1!r} {2!r}'.format(*map(float, point))
                      for point in (a, b, c)]
            lines += ['endloop', 'endfacet']
            count += 1
    lines.append(f'endsolid {name}')
    path.write_text('\n'.join(lines) + '\n', encoding='ascii')
    return count


class FoamCadApply:
    """One load of a ``.foamcad`` into a case.

    ``open`` reads and checks the file and says whether a re-import has
    values to choose between; ``stage`` takes the geometry into the store
    (files only, so it may run off the owner thread); ``write`` writes every
    row in one transaction and returns the report. ``rollback`` puts the
    store back when any of them fails. :func:`apply` runs them in order.

    *resolve* answers a re-import's conflicts: ``keep_mine`` or
    ``take_theirs`` for all of them, or ``{conflict id: choice}``.
    *fail_at* is called with the name of each step reached, for tests.
    """

    def __init__(self, session, path, *, route: str | None = None,
                 resolve=None, keys=None, fail_at=None):
        self.session = session
        self.path = Path(path)
        self.route = route
        self.resolve = resolve
        self._keys = keys
        self._fail_at = fail_at or (lambda step: None)
        self.package = None
        self.plan: ImportPlan | None = None
        self.reimport = False
        self.conflicts: list = []
        self.choices: dict = {}
        self.notes: list = []
        self._digest = ''
        #: ``{target: Proposal}`` of the sizing values this load filled.
        self._proposals: dict = {}
        self._snapshot = None
        #: The store entries this load made. One on Gmsh; on snappy one for
        #: the boundaries and one for each surface snappyHexMesh reads from
        #: a file of its own (:meth:`_stage_stl`). ``_entry`` is the first.
        self._entries: list = []
        self._entry = None
        #: ``{foamcad surface id: geometry id of the entry that holds it}``.
        self._home: dict = {}
        self._pieces: dict = {}
        self._unnamed: list = []
        self._previous: dict = {}

    # -- open ---------------------------------------------------------------- #

    def open(self) -> dict | None:
        """Read the file and plan the load.

        Raises :class:`FoamCadRefusal` or :class:`ApplyRefusal`. Returns the
        conflicts result when a re-import has values a person edited and
        *resolve* does not answer every one; nothing is written then.
        """
        self.package = open_foamcad(self.path, keys=self._keys)
        self._digest = _file_sha256(self.path)
        handoff = self.package.handoff
        document = self.session.state.db.data()
        self.plan = prepare(self.package, document, self.route)
        route = self.route = self.plan.route
        from foammesh.core.engine.registry import (
            configured_target_solver, engine_incompatibility)

        # The route becomes the case's meshing method, so a route the case's
        # solver cannot read is refused the way that choice is.
        unreadable = engine_incompatibility(
            route, configured_target_solver(self.session.state.db))
        if unreadable:
            raise ApplyRefusal(
                'route_incompatible',
                f'This case cannot take the {route} route: {unreadable}.')
        self.reimport = made_from(document, handoff)
        held = str((stored_setup(document).get('model') or {})
                   .get('document') or '')
        if held and not self.reimport:
            # A case keeps the set-up data of one model; a second one would
            # take the first one's place.
            raise ApplyRefusal(
                'another_model',
                f'This case was made from the FoamCAD model {held}. Load '
                f'{self.path.name} into a case of its own.')
        if self.reimport:
            self._previous = stored_setup(document)
            self.conflicts = self._find_conflicts(document)
            self.choices = self._read_choices()
            open_ids = [item['id'] for item in self.conflicts
                        if item['id'] not in self.choices]
            if open_ids:
                return {
                    'status': 'conflicts', 'applied': False,
                    'reimport': True, 'route': route,
                    'file': str(self.path), 'model': self.plan.document,
                    'conflicts': self.conflicts, 'unanswered': open_ids}
        return None

    def _read_choices(self) -> dict:
        resolve = self.resolve
        if resolve in (None, '', {}):
            return {}
        if isinstance(resolve, str):
            if resolve not in CHOICES:
                raise ApplyRefusal(
                    'unknown_choice',
                    f'resolve must be one of {", ".join(CHOICES)}, or a '
                    'mapping of conflict id to one of them.')
            return {item['id']: resolve for item in self.conflicts}
        if isinstance(resolve, dict):
            wrong = sorted(str(key) for key, value in resolve.items()
                           if value not in CHOICES)
            if wrong:
                raise ApplyRefusal(
                    'unknown_choice',
                    f'resolve must give one of {", ".join(CHOICES)} for '
                    'each conflict.', wrong)
            return {str(key): value for key, value in resolve.items()}
        raise ApplyRefusal('unknown_choice',
                           'resolve must be a word or a mapping.')

    def _rows_of(self, document) -> dict:
        """``{foamcad surface id: (row key, row)}`` of the last load."""
        geometry = (document.get('geometry') or {})
        wanted = self._previous.get('surfaces') or {}
        by_patch = {model._text(row.get('patchUuid')): (str(key), row)
                    for key, row in geometry.items()
                    if isinstance(row, dict) and model._is_surface(row)}
        return {identity: by_patch[str(item.get('patchUuid'))]
                for identity, item in wanted.items()
                if isinstance(item, dict)
                and str(item.get('patchUuid')) in by_patch}

    def _find_conflicts(self, document) -> list:
        """The values a person changed after the load that this file would
        change again: both values, by conflict id."""
        conflicts = []
        rows = self._rows_of(document)
        before = self._previous.get('surfaces') or {}
        for surface in self.plan.surfaces:
            found = rows.get(surface.id)
            if found is None:
                continue
            key, row = found
            mine = {'role': model._text(row.get('surfaceRole')) or None,
                    'category': model._text(row.get('boundaryCategory'))
                    or None,
                    'patch_type': model._text(row.get('meshPatchType'))
                    or None}
            theirs = surface.stated()
            if model._text(row.get('intentOrigin')) != model.IMPORTED \
                    and mine != theirs:
                conflicts.append({
                    'id': f'{surface.id}:type', 'surface': surface.id,
                    'name': model._text(row.get('name')), 'field': 'type',
                    'key': key, 'mine': mine, 'theirs': theirs})
            was = str((before.get(surface.id) or {}).get('name') or '')
            now = model._text(row.get('name'))
            if was and now != was and now != surface.name:
                conflicts.append({
                    'id': f'{surface.id}:name', 'surface': surface.id,
                    'name': now, 'field': 'name', 'key': key,
                    'mine': now, 'theirs': surface.name})
        relations = document.get('surfaceRelations') or {}
        by_id = {model._text(item.get('relationId')): (str(key), item)
                 for key, item in relations.items() if isinstance(item, dict)}
        for relation in self.plan.relations:
            stored = (self._previous.get('pairs') or {}).get(relation.id) or {}
            found = by_id.get(str(stored.get('relationId') or ''))
            if found is None:
                continue
            key, record = found
            theirs = _pair_values(relation.kind, relation.form,
                                  relation.fields)
            mine = _pair_values(
                model._text(record.get('kind')),
                stored_form(record.get('kind'), record.get('couplingForm')),
                record)
            # A periodic pair is edited through its row in the pair table,
            # which leaves the relation's origin as it was; so a pair counts
            # as edited when it no longer holds what the last load wrote.
            loaded = stored.get('loaded')
            edited = (model._text(record.get('origin')) != model.IMPORTED
                      or (isinstance(loaded, dict)
                          and not _same_values(mine, loaded)))
            if edited and not _same_values(mine, theirs):
                conflicts.append({
                    'id': f'{relation.id}:pair', 'pair': relation.id,
                    'name': model._text(record.get('name')) or relation.name,
                    'field': 'pair', 'key': key, 'mine': mine,
                    'theirs': theirs})
        return conflicts

    # -- stage: files and the store ------------------------------------------ #

    def stage(self, budget=None) -> None:
        """Unpack the section and take the route's geometry into the store."""
        from foammesh.core.geometry import GeometryArtifactStore

        store = GeometryArtifactStore(self.session.case_path)
        self._snapshot = _StoreSnapshot(store.root)
        section = store.root / 'foamcad' / uuid4().hex[:12]
        files = self.package.extract(section)
        self._fail_at('extracted')
        stem = Path(self.plan.document or self.path.name).stem
        if self.route == 'gmsh':
            entry, groups, bodies = self._stage_cad(store, files, budget)
            staged = [(stem, entry, groups)]
        else:
            staged, bodies = self._stage_stl(store, files, section, budget)
        self._fail_at('imported')
        groups = [group for _name, _entry, part in staged for group in part]
        named = {surface['foamcad_id'] for surface in groups}
        lost = [item.name for item in self.plan.surfaces
                if item.id not in named]
        if lost:
            raise ApplyRefusal(
                'missing_surface',
                'The geometry of this .foamcad does not hold these surfaces: '
                + ', '.join(lost) + '. Save the model again in FoamCAD.',
                [item.id for item in self.plan.surfaces
                 if item.id not in named])
        claimed = {value for surface in groups
                   for value in surface['patch_uuids']}
        from foammesh.core.geometry.patches import manifest

        self._unnamed = [str(item.get('patch_uuid'))
                         for _name, entry, _part in staged
                         for item in manifest.records(entry)
                         if str(item.get('patch_uuid')) not in claimed]
        # A name the person chose to keep is the surface's name here too.
        kept = {item['surface']: str(item['mine'])
                for item in self.conflicts if item['field'] == 'name'
                and self.choices.get(item['id']) == KEEP_MINE}
        from foammesh.core.geometry.patches.pieces import patch_polydata

        self._entries, self._home, self._pieces, rows = [], {}, {}, []
        for position, (name, entry, part) in enumerate(staged):
            # The bodies are regions of the first entry: a body is bounded
            # by surfaces of several entries and belongs to none of them.
            entry = store.name_from_model(
                entry['geometry_id'], name=name,
                surfaces=[{**group, 'name': kept.get(group['foamcad_id'],
                                                     group['name'])}
                          for group in part],
                bodies=bodies if position == 0 else (),
                provenance={**self.plan.provenance, 'file': str(self.path),
                            'route': self.route})
            self._entries.append(entry)
            for group in part:
                self._home[group['foamcad_id']] = str(entry['geometry_id'])
            own = manifest.rows([entry])
            rows.extend(own)
            # Keyed by identity: two faces may share a name, never an
            # identity.
            self._pieces.update(patch_polydata(
                entry['artifact'],
                [{**row, 'name': str(row['patch_uuid'])} for row in own]))
        self._entry = self._entries[0]
        absent = [str(row['name']) for row in rows
                  if str(row['patch_uuid']) not in self._pieces]
        if absent:
            raise ApplyRefusal(
                'missing_surface',
                'These surfaces have no triangles in the geometry of this '
                '.foamcad: ' + ', '.join(absent) + '.')
        self._fail_at('stored')

    def _stage_cad(self, store, files, budget):
        from foammesh.core.geometry.diagnostics.budget import Cancelled

        entry = None
        used = ''
        problem = ''
        for name in ('geometry.brep', 'geometry.step'):
            if name not in files:
                continue
            try:
                entry = store.import_file(
                    files[name], budget=budget,
                    unit='m' if name.endswith('.brep') else None)
                used = name
                break
            except Cancelled:
                raise
            except Exception as error:  # noqa: BLE001 - the next file is tried
                problem = f'{name} could not be read ({error})'
                logger.warning('FoamCAD load: %s', problem)
        if entry is None:
            raise ApplyRefusal(
                'geometry_unreadable',
                'The geometry of this .foamcad could not be read'
                + (f': {problem}.' if problem else '.'))
        if used == 'geometry.step':
            self.notes.append(
                (f'{problem}; ' if problem
                 else 'This .foamcad carries no geometry.brep; ')
                + 'geometry.step was used instead.')
        from foammesh.core.geometry.patches import manifest

        factor = float(store._unit_factor(entry.get('reader_unit')) or 1.0) \
            if entry.get('cad_unit_factor', 1.0) == 1.0 else 1.0
        held = []
        for record in manifest.records(entry):
            ref = record.get('source_ref') or {}
            order = record.get('face_order')
            centroid = record.get('centroid')
            held.append({
                'key': str(record['patch_uuid']),
                'index': int(record.get('map_index')
                             or (order + 1 if isinstance(order, int) else 0)),
                'body': ref.get('body_index'),
                'name': str(ref.get('xde_name') or record.get('name') or ''),
                'area': (float(record['area']) * factor * factor
                         if record.get('area') is not None else None),
                'centroid': ([float(value) * factor for value in centroid]
                             if centroid else None)})
        box = entry.get('bbox') or [0, 0, 0, 0, 0, 0]
        diagonal = math.dist(box[0::2], box[1::2])
        wanted = [{'surface': surface.id, 'name': surface.name,
                   'body': surface.body, **face}
                  for surface in self.plan.surfaces for face in surface.faces]
        if used == 'geometry.step':
            found = self._match_step(wanted, held, diagonal)
        else:
            found = match_faces(wanted, held, diagonal)
        groups: dict = {}
        for position, face in enumerate(wanted):
            groups.setdefault(face['surface'], []).append(found[position])
        if used == 'geometry.step':
            for surface in self.plan.surfaces:
                if surface.id in groups or not surface.step_name:
                    continue
                named = [item['key'] for item in held
                         if item['name'] == surface.step_name]
                if named:
                    groups[surface.id] = named
        body_of_patch = {item['key']: item['body'] for item in held}
        regions = {index: region for index, region in
                   enumerate(entry.get('regions') or ())}
        bodies = []
        for body in self.plan.bodies:
            homes = {body_of_patch.get(value)
                     for surface in body.surfaces
                     for value in groups.get(surface, ())} - {None}
            region = regions.get(next(iter(homes))) if len(homes) == 1 \
                else None
            bodies.append({'foamcad_id': body.id, 'name': body.name,
                           'region_type': body.region_type,
                           'surfaces': body.surfaces,
                           'region_uuid': (region or {}).get('region_uuid')})
        return entry, [
            {'foamcad_id': surface.id, 'name': surface.name,
             'patch_uuids': list(dict.fromkeys(groups[surface.id]))}
            for surface in self.plan.surfaces if surface.id in groups], bodies

    @staticmethod
    def _match_step(wanted, held, diagonal) -> dict:
        """STEP faces carry the surface's name; the BREP facts settle the
        rest where the names did not come through."""
        named = {}
        for item in held:
            named.setdefault(item['name'], []).append(item['key'])
        if all(face['name'] in named for face in wanted):
            found, used = {}, set()
            for position, face in enumerate(wanted):
                free = [key for key in named[face['name']] if key not in used]
                if not free:
                    break
                found[position] = free[0]
                used.add(free[0])
            else:
                return found
        return match_faces(wanted, held, diagonal)

    def _stage_stl(self, store, files, section: Path, budget):
        """The surface files of the snappy route, as store entries.

        snappyHexMesh reads face zones, baffles and cell zones per surface
        file, and leaves the neighbour side of a non-conformal interface out
        only as a file of its own. So every surface that is not an external
        boundary is an entry of its own, and the boundaries share one.
        Returns ``([(entry name, entry, surfaces)], bodies)``; the entry
        that holds the boundaries is first when there is one.

        A closed surface in a file of its own is written wound outward
        (:func:`_wind_outward`): the cavity one body leaves for another
        faces into the cavity in the model, and alone in a file it would be
        a closed surface wound inside-out.
        """
        from foammesh.core.geometry.patches import manifest

        texts = {}
        for surface in self.plan.surfaces:
            name = f'surfaces/{surface.stl_file}' if surface.stl_file else ''
            if name not in files:
                raise ApplyRefusal(
                    'missing_surface',
                    f'This .foamcad has no surface file for {surface.name}. '
                    'Save the model again in FoamCAD.', [surface.id])
            text = Path(files[name]).read_bytes()
            if not text.lstrip().lower().startswith(b'solid'):
                raise ApplyRefusal(
                    'geometry_unreadable',
                    f'The surface file of {surface.name} is not an ASCII '
                    'STL.', [surface.id])
            texts[surface.id] = (text if text.endswith(b'\n')
                                 else text + b'\n')
        # A role a person gave the surface counts as the file's does: the
        # next load may keep it.
        held = (self._rows_of(self.session.state.db.data())
                if self.reimport else {})
        alone = [surface for surface in self.plan.surfaces
                 if _own_file(surface.role) or _own_file(model._text(
                     (held.get(surface.id) or (None, {}))[1]
                     .get('surfaceRole')))]
        together = [surface for surface in self.plan.surfaces
                    if surface not in alone]
        stem = Path(self.plan.document or self.path.name).stem
        parts = [(stem, f'{stem}.stl', together, False)] if together else []
        parts += [(f'{stem}_{surface.name}', f'{stem}_{number:03d}.stl',
                   [surface], True) for number, surface in enumerate(alone, 1)]
        staged = []
        for name, file_name, members, own in parts:
            combined = section / file_name
            combined.write_bytes(b''.join(texts[surface.id]
                                          for surface in members))
            try:
                if own:
                    _wind_outward(combined)
                entry = store.import_file(combined, budget=budget, unit='m')
            except (OSError, ValueError, RuntimeError) as error:
                raise ApplyRefusal(
                    'geometry_unreadable',
                    'The surfaces of this .foamcad could not be read: '
                    f'{error}.') from error
            records = manifest.records(entry)
            if len(records) != len(members):
                raise ApplyRefusal(
                    'geometry_unreadable',
                    f'The surfaces of this .foamcad hold {len(records)} '
                    f'solids for {count_of(members)}.',
                    [surface.id for surface in members])
            staged.append((name, entry, [
                {'foamcad_id': surface.id, 'name': surface.name,
                 'patch_uuids': [str(record['patch_uuid'])]}
                for surface, record in zip(members, records)]))
        bodies = [{'foamcad_id': body.id, 'name': body.name,
                   'region_type': body.region_type, 'surfaces': body.surfaces,
                   'region_uuid': None} for body in self.plan.bodies]
        return staged, bodies

    # -- write: every row, one transaction ----------------------------------- #

    def write(self) -> dict:
        """Write the rows, measure the pairs and commit once."""
        from foammesh.core.geometry import GeometryArtifactStore
        from foammesh.core.geometry.patches import manifest
        from foammesh.core.project import Source
        from foammesh.db.surface_authoring import legacy_fields

        plan, entry = self.plan, self._entry
        state = self.session.state
        data = state.checkout()
        document = data.data()
        geometry_id = str(entry['geometry_id'])
        geometry_ids = [str(item['geometry_id']) for item in self._entries]
        records = {str((item.get('source_ref') or {}).get('foamcad_id')): item
                   for held in self._entries
                   for item in manifest.records(held)
                   if (item.get('source_ref') or {}).get('foamcad_id')}
        regions = {str((item.get('source_ref') or {}).get('foamcad_id')): item
                   for item in entry.get('regions') or ()
                   if (item.get('source_ref') or {}).get('foamcad_id')}
        old_rows = self._rows_of(document) if self.reimport else {}
        old_bodies = self._previous.get('bodies') or {}
        old_pairs = self._previous.get('pairs') or {}
        before = self._previous.get('model') or {}
        old_geometry = {str(value) for value in (
            before.get('geometryIds') or [before.get('geometryId')])
            if value}
        report = {'surfaces': [], 'zones': [], 'pairs': [], 'added': [],
                  'removed': [], 'kept': [], 'failed_pairs': []}

        def unique(path, name):
            return name + str(data.getUniqueSeq(path, 'name', name, ''))

        def set_point(path, prefix, point):
            for axis, value in zip('xyz', point):
                data.setValue(f'{path}/{prefix}/{axis}', str(float(value)))

        volumes = {model._text(row.get('regionUuid')): str(key)
                   for key, row in (document.get('geometry') or {}).items()
                   if isinstance(row, dict)
                   and model._text(row.get('gType')) == 'volume'
                   and model._text(row.get('regionUuid'))}
        region_rows = {model._text(row.get('name')): str(key)
                       for key, row in (document.get('region') or {}).items()
                       if isinstance(row, dict)}
        controls = {model._text(row.get('scopeToken')): str(key)
                    for key, row in ((document.get('gmsh') or {})
                                     .get('volumeControls') or {}).items()
                    if isinstance(row, dict)}

        # What the model no longer has leaves first, so that a new surface
        # or body may take a name an old one had.
        if self.reimport:
            named = {surface.id for surface in plan.surfaces}
            staying = {key for identity, (key, _row) in old_rows.items()
                       if identity in named}
            gone = set()
            for identity, (key, row) in old_rows.items():
                if identity in named:
                    continue
                if row.get('path'):
                    data.removeGeometryPolyData(row.get('path'))
                data.removeElement('geometry', key)
                gone.add(str(key))
                report['removed'].append(model._text(row.get('name')))
            bodies_now = {body.id for body in plan.bodies}
            for identity, before in old_bodies.items():
                before = before or {}
                token = str(before.get('regionUuid') or '')
                if identity in bodies_now:
                    if token in volumes:
                        staying.add(volumes[token])
                    continue
                name = str(before.get('regionName') or '')
                if name in region_rows:
                    data.removeElement('region', region_rows.pop(name))
                if token in controls:
                    data.removeElement('gmsh/volumeControls',
                                       controls.pop(token))
                report['removed'].append(str(before.get('name') or identity))
            # And every other row of the geometry being replaced: the
            # volume of a body that left, a face no surface named.
            for key, row in list((document.get('geometry') or {}).items()):
                if str(key) in staying | gone or not isinstance(row, dict):
                    continue
                if model._text(row.get('geometryId')) not in old_geometry:
                    continue
                if row.get('path'):
                    data.removeGeometryPolyData(row.get('path'))
                data.removeElement('geometry', key)

        # Bodies: a volume row, a region of the mesh and, on Gmsh, its type.
        volume_key, region_name, stored_bodies = {}, {}, {}
        for body in plan.bodies:
            region = regions[body.id]
            before = old_bodies.get(body.id) or {}
            key = volumes.get(str(before.get('regionUuid') or ''))
            if key is None:
                element = data.newElement('geometry')
                element.setValue('gType', 'volume')
                element.setValue('name', unique('geometry', body.name))
                element.setValue('shape', 'triSurfaceMesh')
                element.setValue('cfdType', 'none')
                key = str(data.addElement('geometry', element))
                if self.reimport:
                    report['added'].append(body.name)
            path = f'geometry/{key}'
            data.setValue(f'{path}/geometryId', geometry_id)
            data.setValue(f'{path}/regionUuid', str(region['region_uuid']))
            if body.inside_point is not None:
                set_point(path, 'zoneInsidePoint', body.inside_point)
                data.setValue(f'{path}/zoneInsidePointSet', True)
            volume_key[body.id] = key
            name = str(before.get('regionName') or '')
            if name in region_rows:
                row_key = region_rows[name]
            else:
                name = unique('region', body.name)
                row_key, element = data.addNewElement('region')
                element.setValue('name', name)
                row_key = str(row_key)
            data.setValue(f'region/{row_key}/type', body.region_type)
            if body.inside_point is not None:
                set_point(f'region/{row_key}', 'point', body.inside_point)
            region_name[body.id] = name
            control = controls.get(str(before.get('regionUuid') or ''))
            if control is None and self.route == 'gmsh':
                control, element = data.addNewElement('gmsh/volumeControls')
                element.setValue('name', name)
                element.setValue('enabled', True)
                element.setValue('included', True)
            if control is not None:
                # The body's Gmsh row follows it on either route, so a load
                # for the other route and back finds the same row.
                base = f'gmsh/volumeControls/{control}'
                data.setValue(f'{base}/scopeToken',
                              str(region['region_uuid']))
                data.setValue(f'{base}/volumeType', body.region_type)
            stored_bodies[body.id] = {
                'name': body.name, 'regionName': name,
                'regionUuid': str(region['region_uuid']),
                'regionType': body.region_type, 'role': body.role}
            report['zones'].append({
                'id': body.id, 'name': name, 'type': body.region_type,
                'role': body.role})

        # Surfaces.
        surface_key, stored_surfaces = {}, {}
        remap = {}
        for surface in plan.surfaces:
            record = records[surface.id]
            patch_uuid = str(record['patch_uuid'])
            found = old_rows.get(surface.id)
            fresh = found is None
            if fresh:
                element = data.newElement('geometry')
                element.setValue('gType', 'surface')
                element.setValue('name', unique('geometry', surface.name))
                element.setValue('shape', 'triSurfaceMesh')
                element.setValue('cfdType', 'boundary')
                key = str(data.addElement('geometry', element))
                if self.reimport:
                    report['added'].append(surface.name)
            else:
                key, row = found
                remap[model._text(row.get('patchUuid'))] = patch_uuid
                old_path = row.get('path')
                if old_path:
                    data.removeGeometryPolyData(old_path)
            path = f'geometry/{key}'
            if surface.body in volume_key:
                data.setValue(f'{path}/volume', volume_key[surface.body])
            data.setValue(f'{path}/geometryId',
                          self._home.get(surface.id, geometry_id))
            data.setValue(f'{path}/patchUuid', patch_uuid)
            data.setValue(f'{path}/path',
                          data.addGeometryPolyData(self._pieces[patch_uuid]))
            take_name = fresh or self.choices.get(
                f'{surface.id}:name', TAKE_THEIRS) == TAKE_THEIRS
            if not fresh and take_name:
                current = model._text(document['geometry'][key].get('name'))
                if current != surface.name:
                    data.setValue(f'{path}/name',
                                  unique('geometry', surface.name))
            edited = (not fresh and model._text(
                document['geometry'][key].get('intentOrigin'))
                != model.IMPORTED)
            if edited and self.choices.get(
                    f'{surface.id}:type', TAKE_THEIRS) == KEEP_MINE:
                report['kept'].append(f'{surface.id}:type')
            else:
                values = {
                    'surfaceRole': surface.role or None,
                    'boundaryCategory': surface.category,
                    'meshPatchType': surface.patch_type,
                    'intentOrigin': model.IMPORTED,
                    'intentState': (model.UNRESOLVED if surface.issue
                                    else model.VALID),
                    'intentIssue': surface.issue}
                if surface.role:
                    values.update(legacy_fields(document, key, surface.role))
                else:
                    # Not meshed as anything until a person says what it is.
                    values.update({'cfdType': 'none', 'nonConformal': False,
                                   'interRegion': False})
                for name, value in values.items():
                    data.setValue(f'{path}/{name}', value)
            surface_key[surface.id] = key
            shown = model._text(document['geometry'][key].get('name'))
            stored_surfaces[surface.id] = {'name': shown,
                                           'patchUuid': patch_uuid}
            report['surfaces'].append({
                'id': surface.id, 'name': shown, 'key': key,
                'role': surface.role or None,
                'patch_type': surface.patch_type,
                'category': surface.category,
                **({'issue': surface.issue} if surface.issue else {})})

        # Faces of the geometry no surface of the model names.
        unnamed = []
        by_uuid = {str(item.get('patch_uuid')): item
                   for held in self._entries
                   for item in manifest.records(held)}
        home = {str(item.get('patch_uuid')): str(held['geometry_id'])
                for held in self._entries
                for item in manifest.records(held)}
        for patch_uuid in self._unnamed:
            element = data.newElement('geometry')
            element.setValue('gType', 'surface')
            name = unique('geometry', str(by_uuid[patch_uuid].get('name')
                                          or 'face'))
            element.setValue('name', name)
            element.setValue('shape', 'triSurfaceMesh')
            element.setValue('cfdType', 'boundary')
            element.setValue('geometryId', home[patch_uuid])
            element.setValue('patchUuid', patch_uuid)
            element.setValue('path', data.addGeometryPolyData(
                self._pieces[patch_uuid]))
            data.addElement('geometry', element)
            unnamed.append(name)

        self._follow_patches(data, document, remap)

        # Pairs.
        relation_keys, stored_pairs = {}, {}
        existing = {model._text(item.get('relationId')): str(key)
                    for key, item in (document.get('surfaceRelations')
                                      or {}).items() if isinstance(item, dict)}
        asked = {item['id'] for item in self.conflicts}
        for relation in plan.relations:
            owner, neighbour = (surface_key.get(relation.owner),
                                surface_key.get(relation.neighbour))
            interface = relation.kind != model.PERIODIC
            before = old_pairs.get(relation.id) or {}
            key = existing.get(str(before.get('relationId') or ''))
            conflict = f'{relation.id}:pair'
            keep = (key is not None and conflict in asked
                    and self.choices.get(conflict, TAKE_THEIRS) == KEEP_MINE)
            source = ''
            if keep:
                # The person's pair stays as it is. Its sides were pointed at
                # the new faces with every other reference (_follow_patches).
                source = model._text(
                    document['surfaceRelations'][key].get('legacySource'))
                report['kept'].append(conflict)
                if not interface:
                    source = self._keep_periodic_row(data, document, key,
                                                     source)
            elif not interface:
                source = self._periodic_row(
                    data, document, model._text(before.get('formSource')),
                    relation.name,
                    _pair_values(relation.kind, relation.form,
                                 relation.fields),
                    model._text((document['geometry'].get(owner) or {})
                                .get('patchUuid')),
                    model._text((document['geometry'].get(neighbour) or {})
                                .get('patchUuid')))
            loaded = _pair_values(relation.kind, relation.form,
                                  relation.fields)
            record = model._relation(
                relation.kind, owner_key=owner,
                owner_row=document['geometry'].get(owner),
                neighbour_key=neighbour,
                neighbour_row=document['geometry'].get(neighbour),
                owner_region=(model.mesh_region_ref(
                    region_name[relation.owner_region])
                    if interface and relation.owner_region in region_name
                    else ''),
                neighbour_region=(model.mesh_region_ref(
                    region_name[relation.neighbour_region])
                    if interface and relation.neighbour_region in region_name
                    else ''),
                name=relation.name, legacy_source=source,
                transform={name: value for name, value in loaded.items()
                           if name not in ('kind', 'form')})
            record['origin'] = model.IMPORTED
            # A region interface's form is its kind: the role its two
            # surfaces hold, where a person changes it. Only a periodic
            # pair, which has no such field, keeps the form it arrived in.
            record['couplingForm'] = (relation.form if not interface else '')
            if (not interface and self.route == 'gmsh'
                    and relation.form == 'nonConformal'):
                self.notes.append(
                    f'Pair {relation.name} is non-conformal in the model. '
                    'The Gmsh method meshes a periodic pair conformal '
                    '(cyclic).')
            if keep:
                if not interface:
                    data.setValue(f'surfaceRelations/{key}/couplingForm',
                                  relation.form)
                loaded = before.get('loaded') or loaded
            elif key is not None:
                record['relationId'] = before['relationId']
                for name, value in record.items():
                    data.setValue(f'surfaceRelations/{key}/{name}', value)
            else:
                element = data.newElement('surfaceRelations')
                for name, value in record.items():
                    element.setValue(name, value)
                key = str(data.addElement('surfaceRelations', element))
                if self.reimport:
                    report['added'].append(relation.name)
            relation_keys[relation.id] = key
            stored_pairs[relation.id] = {
                'relationId': model._text(
                    document['surfaceRelations'][key].get('relationId')),
                'name': relation.name, 'kind': relation.file_kind,
                'relationKind': relation.kind, 'form': relation.form,
                'zone': relation.zone or None,
                'zoneRegion': region_name.get(relation.zone),
                # Which side of the relation lies on the zone's body: that
                # side's region (ownerRegion or neighbourRegion) names it.
                'zoneSide': ({relation.owner_region: 'owner',
                              relation.neighbour_region: 'neighbour'}
                             .get(relation.zone) if relation.zone else None),
                'check': relation.check, 'sectorCount': relation.sector_count,
                'formSource': source or None, 'loaded': loaded,
                'source': 'foamcad', 'edited': keep}
        for identity, before in old_pairs.items():
            before = before or {}
            key = existing.get(str(before.get('relationId') or ''))
            if identity in relation_keys or key is None:
                continue
            # A pair the model no longer has leaves, unless a person changed
            # it after the load: then it is theirs and it stays.
            record = document['surfaceRelations'][key]
            loaded = before.get('loaded')
            edited = (model._text(record.get('origin')) != model.IMPORTED
                      or (isinstance(loaded, dict) and not _same_values(
                          _pair_values(
                              model._text(record.get('kind')),
                              stored_form(record.get('kind'),
                                          record.get('couplingForm')),
                              record), loaded)))
            source = model._text(record.get('legacySource'))
            if edited:
                if model._text(record.get('kind')) == model.PERIODIC:
                    self._keep_periodic_row(data, document, key, source)
                continue
            root, _slash, row_key = source.rpartition('/')
            if root in model.PERIODIC_SOURCES and row_key in _rows_at(
                    document, root):
                data.removeElement(root, row_key)
            data.removeElement('surfaceRelations', key)
            report['removed'].append(str(before.get('name') or identity))

        self._verify(data, document, relation_keys, report)
        sizing = self._fill_sizing(
            data, document, records,
            {identity: item['name']
             for identity, item in stored_surfaces.items()})

        stored = self._setup_document(stored_surfaces, stored_bodies,
                                      stored_pairs, geometry_ids)
        version = plan.setup.get('version')
        data.setValue('setupData/version',
                      version if isinstance(version, int) else None)
        data.setValue('setupData/document',
                      json.dumps(stored, sort_keys=True, ensure_ascii=False))

        # The route is the case's meshing method: written by that choice's
        # own writer, in this transaction.
        from foammesh.core.engine import EngineSelectionService

        engine_changed = EngineSelectionService().stage(data, self.route)

        self._fail_at('before_commit')
        state.commit(data, action='load FoamCAD model', source=Source.GUI,
                     target='geometry', reason=self.path.name)
        self._record_fills()
        replaced = sorted(old_geometry - set(geometry_ids))
        if self.reimport and replaced:
            try:
                GeometryArtifactStore(self.session.case_path).remove(
                    replaced)
            except (OSError, ValueError):
                logger.warning('the replaced FoamCAD geometry %s could not '
                               'be set aside', ', '.join(replaced),
                               exc_info=True)
        final = state.db.data()
        for item in report['surfaces']:
            row = (final.get('geometry') or {}).get(item['key']) or {}
            item['state'] = model._text(row.get('intentState')) or None
            issue = model._text(row.get('intentIssue'))
            if issue:
                item['issue'] = issue
        for item in report['pairs']:
            record = (final.get('surfaceRelations') or {}).get(
                item['key']) or {}
            item['state'] = model._text(record.get('state')) or None
            reason = model._text(record.get('stateReason'))
            if reason:
                item['state_reason'] = reason
        return {
            'status': 'applied', 'applied': True, 'reimport': self.reimport,
            'route': self.route, 'engine': self.route,
            'engine_changed': engine_changed, 'file': str(self.path),
            'model': plan.document, 'geometry_id': geometry_id,
            'geometry_ids': geometry_ids,
            'artifact': entry.get('artifact'),
            'cad_artifact': entry.get('cad_artifact'),
            'surfaces': report['surfaces'], 'zones': report['zones'],
            'pairs': report['pairs'], 'failed_pairs': report['failed_pairs'],
            'unsupported': list(plan.unsupported),
            'warnings': list(plan.warnings), 'notes': list(self.notes),
            'unnamed_faces': unnamed, 'added': report['added'],
            'removed': report['removed'], 'kept': report['kept'],
            'conflicts': self.conflicts, 'sizing': sizing,
            'history_step': STEP_LABEL}

    def _periodic_store(self, transform) -> str:
        """The table a periodic pair is edited in on this route.

        Gmsh: the Periodic step's own pairs (``gmsh/periodicPairs``), which
        is also what says that step has something set. Snappy: the ``cyclic``
        interface pairs of the Geometry page. A pair with no translation or
        rotation has no Gmsh row to be, so it is an interface pair on either
        route, where its relation says what it lacks.
        """
        if self.route == 'gmsh' and model._text(transform) in model._GMSH_WORD:
            return model.GMSH_PERIODIC
        return model.INTERFACE_PAIRS

    def _periodic_row(self, data, document, source: str, name: str,
                      values: dict, owner: str, neighbour: str) -> str:
        """Write a periodic pair's row in this route's table; its source.

        Every commit carries the row into its relation, so the loaded pair
        gets the row a person would make and is listed and edited where
        every other periodic pair of the route is. *source* is the row the
        pair had ('' for none): it is written again where it is, or, on a
        load for the other route, taken out of that route's table and
        written in this one's. *values* are the relation's own words
        (:func:`_pair_values`); *owner* and *neighbour* the two faces.
        """
        root = self._periodic_store(values['transform'])
        old_root, _slash, key = model._text(source).rpartition('/')
        held = (old_root in model.PERIODIC_SOURCES
                and key in _rows_at(document, old_root))
        if held and old_root != root:
            data.removeElement(old_root, key)
        if not held or old_root != root:
            key, _element = data.addNewElement(root)
        base = f'{root}/{key}'
        data.setValue(f'{base}/name', name)
        data.setValue(f'{base}/enabled', True)
        data.setValue(f'{base}/masterScopeToken', owner)
        data.setValue(f'{base}/slaveScopeToken', neighbour)
        if root == model.GMSH_PERIODIC:
            data.setValue(f'{base}/transform',
                          model._GMSH_WORD[model._text(values['transform'])])
            for prefix in ('translation', 'rotationCentre', 'rotationAxis'):
                for axis in 'xyz':
                    data.setValue(
                        f'{base}/{prefix}/{axis}',
                        str(float(values[f'{prefix}{axis.upper()}'])))
            for field_name in ('rotationAngleDegrees', 'matchTolerance'):
                data.setValue(f'{base}/{field_name}', values[field_name])
        else:
            data.setValue(f'{base}/coupling', 'cyclic')
            data.setValue(f'{base}/transform', values['transform'])
            for field_name in model._NUMBERS:
                data.setValue(f'{base}/{field_name}', values[field_name])
        return f'{root}/{key}'

    def _keep_periodic_row(self, data, document, relation_key: str,
                           source: str) -> str:
        """A periodic pair a person keeps, in this route's table; its source.

        The row stays as the person left it. After a load for the other
        route it is written, with their values, in this route's table, and
        its relation follows it there.
        """
        held = model._periodic_form_rows(document).get(source)
        if held is None or source.startswith(
                self._periodic_store(held['transform']) + '/'):
            return source
        moved = self._periodic_row(
            data, document, source, held['name'], held,
            held['ownerPatchUuid'], held['neighbourPatchUuid'])
        data.setValue(f'surfaceRelations/{relation_key}/legacySource', moved)
        return moved

    @staticmethod
    def _follow_patches(data, document, remap: dict) -> None:
        """Point what named a replaced face by its identity at the new one."""
        if not remap:
            return
        gmsh = document.get('gmsh') or {}
        for key, row in (gmsh.get('surfaceSizes') or {}).items():
            token = model._text((row or {}).get('surfaceRef'))
            if token in remap:
                data.setValue(f'gmsh/surfaceSizes/{key}/surfaceRef',
                              remap[token])
        for root, rows in ((model.INTERFACE_PAIRS,
                            document.get(model.INTERFACE_PAIRS) or {}),
                           (model.GMSH_PERIODIC,
                            gmsh.get('periodicPairs') or {})):
            for key, row in list(rows.items()):
                for field in ('masterScopeToken', 'slaveScopeToken'):
                    token = model._text((row or {}).get(field))
                    if token in remap:
                        data.setValue(f'{root}/{key}/{field}', remap[token])
        for key, record in (document.get('surfaceRelations') or {}).items():
            for prefix in ('owner', 'neighbour'):
                token = model._text((record or {}).get(f'{prefix}PatchUuid'))
                if token in remap:
                    data.setValue(
                        f'surfaceRelations/{key}/{prefix}PatchUuid',
                        remap[token])

    # -- R4: FoamMesh's own measurement of each pair ------------------------- #

    def _verify(self, data, document, relation_keys: dict, report) -> None:
        """Measure every loaded pair on the faces this case holds.

        The same measurements the relation checks make on a prepared
        geometry (``periodic_match`` and ``face_contact``), given each side
        as its own surface. The model's own ``check`` is kept beside the
        result and decides nothing.
        """
        from foammesh.core.geometry import interface_contact, periodic_relations

        if not relation_keys:
            return
        relations = document.get('surfaceRelations') or {}
        geometry = document.get('geometry') or {}
        deflection = float(((self._entry.get('tessellation') or {})
                            .get('linear_deflection')) or 0.0) \
            if self.route == 'gmsh' else 0.0
        with tempfile.TemporaryDirectory(prefix='foamcad-pairs-') as folder:
            sources, groups = [], []
            for key in relation_keys.values():
                record = relations[key]
                for prefix in ('owner', 'neighbour'):
                    token = model._text(record.get(f'{prefix}PatchUuid'))
                    if not token or token not in self._pieces \
                            or any(item['patch_uuid'] == token
                                   for item in groups):
                        continue
                    name = f'side{len(groups)}'
                    path = Path(folder) / f'{name}.stl'
                    _ascii_stl(path, name, self._pieces[token])
                    sources.append({
                        'geometry_id': token,
                        'surface_source_path': str(path),
                        'tessellation': {'linear_deflection': deflection}})
                    groups.append({'patch_uuid': token, 'geometry_id': token,
                                   'display_name': name,
                                   'source_refs': [{'original_name': name}]})
            held = {'reference': {}, 'manifest': {'sources': sources},
                    'group_manifest': {'groups': groups, 'regions': []}}
            sample = {'geometry': geometry, 'surfaceRelations': {
                key: dict(relations[key]) for key in relation_keys.values()
                if model._text(relations[key].get('kind')) == model.PERIODIC}}
            periodic_relations.verify_periodic_relations(sample, held)
            results = {}
            for key, record in sample['surfaceRelations'].items():
                results[key] = (record.get('verification'),
                                record.get('verificationReason'),
                                record.get('verificationKey'))
            for key in relation_keys.values():
                record = relations[key]
                if key in results:
                    continue
                contact = interface_contact.face_contact(
                    held, model._text(record.get('ownerPatchUuid')),
                    model._text(record.get('neighbourPatchUuid')),
                    float(record.get('matchTolerance') or 0.0))
                verdict = {True: 'verified', False: 'failed'}.get(
                    contact.touching, 'unverified')
                results[key] = (verdict, contact.reason, '')
        names = {key: identity for identity, key in relation_keys.items()}
        for key, (verdict, reason, digest) in results.items():
            base = f'surfaceRelations/{key}'
            data.setValue(f'{base}/verification', verdict or 'unverified')
            data.setValue(f'{base}/verificationReason', reason or '')
            data.setValue(f'{base}/verificationKey', digest or '')
            relation = next(item for item in self.plan.relations
                            if item.id == names[key])
            record = relations[key]
            entry = {'id': relation.id,
                     'name': model._text(record.get('name')) or relation.name,
                     'key': key,
                     'kind': model._text(record.get('kind')) or relation.kind,
                     'form': stored_form(record.get('kind'),
                                         record.get('couplingForm'))
                     or relation.form,
                     'verification': verdict or 'unverified',
                     'reason': reason or '', 'foamcad_check': relation.check}
            zone = next((body['name'] for body in report['zones']
                         if body['id'] == relation.zone), None)
            if zone:
                # A sliding interface: the region its rotating side is in.
                entry['zone'] = zone
            report['pairs'].append(entry)
            if verdict == 'failed':
                report['failed_pairs'].append(
                    {'id': relation.id, 'name': relation.name,
                     'reason': reason or ''})

    # -- R17: FoamCAD's sizes where FoamMesh has none ------------------------ #

    def _fill_sizing(self, data, document, records: dict,
                     names: dict) -> dict:
        """Fill sizing fields from the model where the case has no value.

        What a person set on a surface in FoamCAD, and what FoamCAD measured
        on it, fills that surface's own sizing field: on Gmsh the size at
        the surface, on snappy its refinement level range, counted from the
        cell the case's base grid gives. A field that holds a value of the
        person's or of FoamMesh's own sizing is left alone. Each filled
        value is recorded as a proposed one (:meth:`_record_fills`), so it
        is marked as proposed values are and FoamMesh's own sizing replaces
        it when it has a value for the field. *names* is ``{surface id: the
        surface row's name}``. Everything else in the set-up's meshing
        block is kept in the set-up data and fills no field.
        """
        from foammesh.core.sizing import service

        filled, used = [], set()
        store = service.store_for(self.session.case_path)
        hints = {identity: hint for identity, hint in self.plan.hints.items()
                 if identity in names and records.get(identity) is not None}
        if self.route == 'gmsh':
            self._fill_gmsh_sizes(data, document, records, names, hints,
                                  store, filled, used)
        else:
            self._fill_snappy_levels(data, names, hints, store, filled, used)
        not_applied = [label for key, label in _SURFACE_HINTS.items()
                       if key not in used and any(
                           key in hint for hint in self.plan.hints.values())]
        return {'filled': filled,
                'not_applied': not_applied + list(self.plan.meshing_kept)}

    def _fill_gmsh_sizes(self, data, document, records, names, hints, store,
                         filled, used) -> None:
        """The size a person set on a surface becomes its Gmsh size row."""
        from foammesh.core.sizing import service
        from foammesh.core.sizing.proposals import _same

        rows = (document.get('gmsh') or {}).get('surfaceSizes') or {}
        sized = {model._text(row.get('surfaceRef')): (str(key), row)
                 for key, row in rows.items() if isinstance(row, dict)}
        for identity, hint in hints.items():
            size = hint.get('sizeHint')
            if size is None:
                continue
            record = records[identity]
            token = str(record['patch_uuid'])
            members = [record, *(record.get('members') or ())]
            orders = sorted(member['face_order'] for member in members
                            if isinstance(member.get('face_order'), int)
                            and member['face_order'] >= 0)
            if not orders:
                continue
            if token in sized:
                key, row = sized[token]
                name = model._text(row.get('name'))
                target = _size_target(service, name)
                held = row.get('targetSize')
                if not _filled_here(store, target, held):
                    continue        # the person's value, or FoamMesh's
                used.add('sizeHint')
                if _same(held, size):
                    continue
                data.setValue(f'gmsh/surfaceSizes/{key}/targetSize',
                              float(size))
            else:
                name = names[identity]
                target = _size_target(service, name)
                if target in store.entries:
                    continue        # FoamMesh's own sizing has a value
                _key, element = data.addNewElement('gmsh/surfaceSizes')
                element.setValue('name', name)
                element.setValue('enabled', True)
                element.setValue('surfaceId', orders[0] + 1)
                element.setValue('surfaceRef', token)
                element.setValue('targetSize', float(size))
                used.add('sizeHint')
            filled.append({'surface': identity, 'name': name,
                           'field': 'gmsh/surfaceSizes/targetSize',
                           'value': float(size)})
            self._proposed(target, float(size), 'gmsh',
                           'size set on the surface', f'{float(size):g} m')

    def _fill_snappy_levels(self, data, names, hints, store, filled,
                            used) -> None:
        """The sizes of a surface become its refinement level range.

        The minimum level is the level whose cell is the size the person
        set; the maximum is the level that resolves the smallest feature and
        the smallest curvature radius (with the points per circle the person
        set, else FoamMesh's own cells per radius). Levels are counted from
        the cell the case's base grid gives, as FoamMesh's own sizing counts
        them, and stay within the field's range.
        """
        from foammesh.core.sizing import service, snappy_mapping

        bounds = self._bounds()
        base = (service.user_base_cell(self.session.state.db, bounds)
                if bounds else None)
        if not base or not hints:
            return

        def needed(size):
            return max(0, int(math.ceil(math.log2(base / size) - 1e-9)))

        for identity, hint in hints.items():
            name = names[identity]
            size = hint.get('sizeHint')
            feature = hint.get('minFeatureSize')
            radius = hint.get('minCurvatureRadius')
            points = hint.get('curvaturePoints')
            low = (None if size is None
                   else snappy_mapping.level_for(base, size))
            levels = {} if low is None else {'sizeHint': low}
            if feature is not None:
                levels['minFeatureSize'] = needed(feature)
            if radius is not None:
                if points is not None and points >= 3:
                    levels['curvaturePoints'] = levels[
                        'minCurvatureRadius'] = needed(
                            2.0 * math.pi * radius / points)
                else:
                    levels['minCurvatureRadius'] = needed(
                        radius / snappy_mapping.CELLS_PER_RADIUS)
            if not levels:
                continue
            key = service._safe(name)
            low_target, high_target = (
                snappy_mapping.row_target(
                    snappy_mapping.SURFACES, key,
                    f'surfaceRefinement.{element}')
                for element in ('minimumLevel', 'maximumLevel'))
            wanted = {} if low is None else {low_target: low}
            wanted[high_target] = max(levels.values())
            path, _reason = service.resolve_target(data, high_target)
            if path is None:
                if any(target in store.entries for target in wanted):
                    continue        # FoamMesh's own sizing has a value
                if not service.ensure_groups(data, [high_target]):
                    continue
                writes = dict(wanted)
            else:
                # The surface is refined by a group already: only a value
                # an earlier load filled, still as it was, follows the model.
                writes = {}
                for target, level in wanted.items():
                    held = service._get(
                        data, service.resolve_target(data, target)[0])
                    if _filled_here(store, target, held):
                        writes[target] = level
                if not writes:
                    continue
            # The range stays a range: the end that is written gives way to
            # the end that is not.
            held = {target: int(float(service._get(
                data, service.resolve_target(data, target)[0]) or 0))
                for target in (low_target, high_target)}
            if high_target in writes:
                writes[high_target] = max(
                    writes[high_target],
                    writes.get(low_target, held[low_target]))
            else:
                writes[low_target] = min(writes[low_target],
                                         held[high_target])
            writes = {target: min(int(level), MAX_LEVEL)
                      for target, level in writes.items()}
            current, _missing = service.current_values(data, list(writes))
            used.update(levels)
            for target in service.write_values(data, data, writes)[0]:
                level = writes[target]
                self._proposed(
                    target, level, 'snappy', 'sizes of the surface',
                    f'level {level}')
                if str(current.get(target)) == str(level):
                    continue
                element = target.rpartition('.')[2]
                filled.append({
                    'surface': identity, 'name': name,
                    'field': 'castellation/refinementSurfaces/'
                             f'surfaceRefinement/{element}',
                    'value': level})

    def _bounds(self) -> tuple | None:
        """The box around every face of the loaded geometry."""
        boxes = [piece.GetBounds() for piece in self._pieces.values()
                 if piece is not None and piece.GetNumberOfPoints()]
        if not boxes:
            return None
        return tuple(pick(box[axis] for box in boxes)
                     for axis, pick in enumerate((min, max) * 3))

    def _proposed(self, target: str, value, engine: str, rule: str,
                  badge: str) -> None:
        from foammesh.core.sizing.proposals import Proposal

        self._proposals[target] = Proposal(
            target, value, f'{SIZING_RULE}: {rule}', f'FoamCAD: {badge}',
            applied=value, engine=engine)

    def _record_fills(self) -> None:
        """Record what the load filled as proposed values.

        They join the proposals FoamMesh's own sizing keeps
        (``sizing/proposals.json``): a filled field is marked as a proposed
        one, and when FoamMesh's sizing has a value for it that value takes
        its place at the next Apply. A field the person edits is theirs.
        """
        if not self._proposals:
            return
        from foammesh.core.sizing import service

        try:
            store = service.store_for(self.session.case_path)
            store.entries.update(self._proposals)
            store.save()
        except OSError:
            logger.warning('the sizes filled from the FoamCAD model could '
                           'not be recorded as proposed values',
                           exc_info=True)

    # -- R10: the set-up data kept in the case ------------------------------- #

    def _setup_document(self, surfaces: dict, bodies: dict, pairs: dict,
                        geometry_ids: list) -> dict:
        """What the case keeps of the model: its set-up block with every
        FoamCAD id resolved to FoamMesh's own, and where each value came
        from. Lengths are metres. No speed and no motion."""
        setup = json.loads(json.dumps(self.plan.setup))
        for item in _items(setup):
            for value in [value for value in item.values()
                          if isinstance(value, str)]:
                if value in surfaces:
                    item.setdefault('patchUuid', surfaces[value]['patchUuid'])
                    item.setdefault('surfaceName', surfaces[value]['name'])
                elif value in bodies:
                    item.setdefault('regionUuid', bodies[value]['regionUuid'])
                    item.setdefault('regionName', bodies[value]['regionName'])
                elif value in pairs:
                    item.setdefault('relationId', pairs[value]['relationId'])
        for key, value in setup.items():
            if not isinstance(value, list):
                continue
            for item in value:
                if isinstance(item, dict):
                    item['source'] = 'foamcad'
                    item['edited'] = False
                    # A rotating part's `origin` is its centre; elsewhere
                    # the word says where the value came from.
                    item.setdefault('origin', model.IMPORTED)
        handoff = self.package.handoff
        return {
            'model': {'document': self.plan.document,
                      'revision': (handoff.get('source') or {}).get(
                          'revision'),
                      'file': str(self.path), 'sha256': self._digest,
                      'route': self.route,
                      'geometryId': geometry_ids[0],
                      'geometryIds': list(geometry_ids),
                      'producer': handoff.get('producer'),
                      'units': handoff.get('units')},
            'setup': setup,
            'surfaces': surfaces, 'bodies': bodies, 'pairs': pairs,
            'unsupported': [{**item, 'source': 'foamcad'}
                            for item in self.plan.unsupported],
            'warnings': list(self.plan.warnings),
        }

    # -- failure ------------------------------------------------------------- #

    def rollback(self) -> None:
        """Put the geometry store back as it was before :meth:`stage`."""
        if self._snapshot is not None:
            try:
                self._snapshot.restore()
            except OSError:
                logger.exception('the geometry store could not be put back '
                                 'after a failed FoamCAD load')
            self._snapshot = None


def _own_file(role) -> bool:
    """Whether snappyHexMesh reads a surface of *role* from a file of its
    own: every role but an external boundary (and no role at all)."""
    return bool(role) and role != model.EXTERNAL


def count_of(surfaces) -> str:
    """``1 surface`` or ``N surfaces``."""
    return f'{len(surfaces)} surface' + ('' if len(surfaces) == 1 else 's')


def _wind_outward(path: Path) -> bool:
    """Rewrite the STL at *path* wound outward when it is a closed surface
    wound inward throughout; says whether it was rewritten.

    A FoamCAD surface faces out of the body it belongs to, so the cavity a
    tank leaves for a rotating zone faces into the cavity. As a file of its
    own that is a closed surface wound inside-out, which the geometry check
    stops as an error. Which body a side belongs to is recorded by its pair
    and its region, and snappyHexMesh keeps a region by its inside point, so
    the winding of the file carries nothing: it is written the way every
    closed surface is expected. A surface that is open, or wound two ways at
    once, is left as the model has it. Read with the store's own reader and
    judged with the check's own two readings, so the answer here is the
    answer the Preparation step gives.
    """
    from foammesh.core.geometry.diagnostics import checks
    from foammesh.core.geometry.importers import import_surface

    surfaces = import_surface(path).surfaces
    if len(surfaces) != 1:
        return False
    polydata = surfaces[0].polydata
    if not checks.is_watertight(polydata):
        return False
    volume = 0.0
    for index in range(polydata.GetNumberOfCells()):
        cell = polydata.GetCell(index)
        if cell.GetNumberOfPoints() != 3:
            continue
        a, b, c = (polydata.GetPoint(cell.GetPointId(corner))
                   for corner in range(3))
        volume += (a[0] * (b[1] * c[2] - b[2] * c[1])
                   + a[1] * (b[2] * c[0] - b[0] * c[2])
                   + a[2] * (b[0] * c[1] - b[1] * c[0])) / 6.0
    # One count is the inward winding alone; more means the surface also
    # disagrees with itself, which turning every triangle does not mend.
    if volume >= 0 or checks.orientation(polydata).count != 1:
        return False
    path.write_bytes(_reversed_stl(path.read_bytes()))
    return True


def _reversed_stl(text: bytes) -> bytes:
    """The ASCII STL *text* with every triangle wound the other way: the
    second and third corner of each facet change places and its normal
    changes sign. Names, order and every digit stay as they are."""
    def negated(token: bytes) -> bytes:
        try:
            if float(token) == 0.0:
                return token
        except ValueError:
            return token
        return token[1:] if token[:1] == b'-' else b'-' + token.lstrip(b'+')

    lines, corners = [], []
    for line in text.splitlines(keepends=True):
        words = line.split()
        word = words[0].lower() if words else b''
        if word == b'vertex':
            corners.append(line)
            if len(corners) == 3:
                lines.extend((corners[0], corners[2], corners[1]))
                corners = []
            continue
        if word == b'facet' and len(words) == 5:
            body = line.rstrip(b'\r\n')
            indent = body[:len(body) - len(body.lstrip())]
            line = (indent + b' '.join(
                words[:2] + [negated(token) for token in words[2:]])
                + line[len(body):])
        lines.append(line)
    return b''.join(lines + corners)


def _size_target(service, name: str) -> str:
    """The sizing target of the Gmsh size row named *name*."""
    return f'gmsh.surface_sizes.controls[{service._safe(name)}].targetSize'


def _filled_here(store, target: str, held) -> bool:
    """Whether *held* is a value an earlier load filled and nobody changed.

    True only for a proposal this module recorded that still owns its
    field: not locked, not typed over, and the field holds what was
    written.
    """
    from foammesh.core.sizing.proposals import SOURCE_FIELD, _same

    entry = store.entries.get(target)
    return (entry is not None and str(entry.rule).startswith(SIZING_RULE)
            and entry.source == SOURCE_FIELD and not entry.locked
            and entry.applied is not None and _same(held, entry.applied))


def _file_sha256(path: Path) -> str:
    """The SHA-256 of the ``.foamcad`` as it stands on disk."""
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def stored_form(kind, coupling_form='') -> str:
    """The form a relation has: ``conformal`` or ``nonConformal``.

    A region interface's form is its kind, which is the role its two
    surfaces hold and where a person changes it. A periodic pair has no such
    field: its form is the one it was loaded in (*coupling_form*; '' for a
    pair made in FoamMesh).
    """
    kind = model._text(kind)
    if kind == model.CONFORMAL:
        return 'conformal'
    if kind == model.NON_CONFORMAL:
        return 'nonConformal'
    return model._text(coupling_form)


def _rows_at(document, root: str) -> dict:
    """The rows of the table at *root* (``a/b``) in *document*, by key."""
    node = document
    for part in str(root).split('/'):
        node = node.get(part) if isinstance(node, dict) else None
    return node if isinstance(node, dict) else {}


def _pair_values(kind: str, form: str, fields) -> dict:
    """What a pair states, with every number present: its kind, its form,
    its transform and tolerance. *fields* may leave defaults out."""
    values = {'kind': kind, 'form': form,
              'transform': model._text(fields.get('transform'))
              or 'coincident'}
    for name in model._NUMBERS:
        values[name] = model._number(
            fields.get(name), model._NUMBER_DEFAULTS.get(name, 0.0))
    return values


def _same_values(first: dict, second: dict) -> bool:
    for key in set(first) | set(second):
        a, b = first.get(key), second.get(key)
        a = getattr(a, 'value', a)
        b = getattr(b, 'value', b)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) \
                and not isinstance(a, bool) and not isinstance(b, bool):
            if not math.isclose(float(a), float(b), rel_tol=1e-12,
                                abs_tol=1e-12):
                return False
        elif (a in (None, '')) and (b in (None, '')):
            continue
        elif str(a) != str(b):
            return False
    return True


def apply(session, path, *, route: str | None = None, resolve=None,
          keys=None, fail_at=None, budget=None) -> dict:
    """Load the ``.foamcad`` at *path* into *session*'s case; the report.

    All or nothing: a refusal or a failure at any step leaves the project,
    the geometry store and the files as they were. A re-import with values
    a person edited returns ``status: 'conflicts'`` and writes nothing until
    *resolve* answers them.
    """
    job = FoamCadApply(session, path, route=route, resolve=resolve,
                       keys=keys, fail_at=fail_at)
    pending = job.open()
    if pending is not None:
        return pending
    try:
        job.stage(budget)
        return job.write()
    except BaseException:
        job.rollback()
        raise


def summary_lines(report: dict) -> list[str]:
    """The load in a few plain lines: surfaces, pairs, zones, what FoamMesh
    does not build, FoamCAD's own findings and the pairs that failed."""
    if not report.get('applied'):
        return []
    lines = ['{0}: {1} surfaces, {2} pairs, {3} zones ({4} route).'.format(
        Path(str(report.get('file') or '')).name,
        len(report.get('surfaces') or ()), len(report.get('pairs') or ()),
        len(report.get('zones') or ()), report.get('route'))]
    if report.get('reimport'):
        added, removed = report.get('added') or (), report.get('removed') or ()
        lines.append('Updated from the same model: {0} added, {1} removed.'
                     .format(len(added), len(removed))
                     + (' Added: ' + ', '.join(added) + '.' if added else '')
                     + (' Removed: ' + ', '.join(removed) + '.'
                        if removed else ''))
    for item in report.get('failed_pairs') or ():
        lines.append(f'Pair {item.get("name")} failed its check: '
                     f'{item.get("reason")}')
    for item in report.get('unsupported') or ():
        lines.append('Not built: {0}: {1}'.format(
            item.get('name') or item.get('id') or item.get('kind'),
            item.get('message')))
    for item in report.get('warnings') or ():
        lines.append('FoamCAD: ' + str(
            item.get('message') or item.get('code') or item))
    lines.extend(str(note) for note in report.get('notes') or ())
    unnamed = report.get('unnamed_faces') or ()
    if unnamed:
        lines.append(f'{len(unnamed)} faces of the geometry are in no '
                     'surface of the model: ' + ', '.join(unnamed) + '.')
    return lines


def detail_lines(report: dict) -> list[str]:
    """Every surface, pair and zone of the load by name, one line each."""
    if not report.get('applied'):
        return []
    lines = []
    for item in report.get('surfaces') or ():
        stated = ' '.join(str(word) for word in (
            item.get('role'), item.get('category'), item.get('patch_type'))
            if word)
        lines.append('Surface {0}: {1}'.format(
            item.get('name'), stated or 'no type set'))
    for item in report.get('pairs') or ():
        lines.append('Pair {0}: {1} ({2}), check {3}{4}'.format(
            item.get('name'), item.get('kind'), item.get('form'),
            item.get('verification'),
            ': ' + str(item.get('reason')) if item.get('reason') else ''))
    for item in report.get('zones') or ():
        lines.append('Zone {0}: {1}'.format(
            item.get('name'), item.get('type')))
    return lines
