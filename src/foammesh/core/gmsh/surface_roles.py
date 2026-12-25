"""Plan 49 SR5. The surface roles and relations, lowered for the Gmsh route.

SR1 stores what each surface is for (``surfaceRole``, ``meshPatchType``,
``boundaryCategory``) and one ``surfaceRelations`` record per coupling
(``foammesh.db.surface_intent``). Before SR5 the Gmsh route read none of it:
the job a prepared surface wrote was the same whatever role the surface had
(DP-5783). This module is the bridge from that store to the job.

* :func:`lowered_surface_intent` reads the project's intent for the prepared
  patches of this revision and returns the ``surfaceIntent`` block the job
  intent carries (so the job digest covers it). A project whose every surface
  is an external boundary typed as its prepared category, with no relation,
  lowers to nothing, and its job stays byte-identical to the one it wrote
  before.
* :func:`relation_interface_pairs` turns the region-interface relations into
  the job's ``interfacePairs`` rows the runner already builds from
  (pair-local fusion, ``stages/geometry.py``), leaving out the legacy rows a
  relation was migrated from so no pair is built twice.
* :func:`relation_periodic_pairs` is DP-5805's adapter: the periodic
  relations as Gmsh periodic pairs.
* :func:`surface_intent_refusal` refuses, before a job is written, a role the
  Gmsh route cannot build for the chosen target.

Nothing here imports Qt or Gmsh: the job is plain data.
"""
from __future__ import annotations

import copy
import logging
from typing import Iterable, Mapping

from foammesh.core.engine.surface_capabilities import KEPT_APART
from foammesh.core.quantities import names_text
from foammesh.db import surface_intent as si

logger = logging.getLogger(__name__)

#: Written into ``intent['surfaceIntent']['version']``.
SURFACE_INTENT_VERSION = 1

#: Gmsh periodic transform names for the relation's (legacy pair) ones.
_PERIODIC_TRANSFORMS = {'translational': 'translation',
                        'translation': 'translation',
                        'rotational': 'rotation', 'rotation': 'rotation'}

_TESSELLATED = ('.stl', '.obj', '.ply')


def _text(value) -> str:
    value = getattr(value, 'value', value)
    return '' if value is None else str(value).strip()


def _float(value, default=0.0) -> float:
    try:
        return float(getattr(value, 'value', value))
    except (TypeError, ValueError):
        return float(default)


def _document(db) -> dict:
    """The project document with every surface row assessed (in memory).

    A saved project is migrated on load; a row created since -- or a test
    database built row by row -- may still carry only ``cfdType`` and the
    switches. The migration is run on a copy so the job reads the same
    assessment the load would make, and the project is not touched.
    """
    content = getattr(db, 'data', None)
    if not callable(content):
        return {}
    try:
        document = copy.deepcopy(content() or {})
    except Exception:  # noqa: BLE001 - a db with no document has no intent
        return {}
    if not isinstance(document, dict):
        return {}
    si.migrate_surface_intent(document, [])
    return document


def _groups(prepared_geometry) -> list[dict]:
    from foammesh.core.gmsh.execution import _group_manifest
    if prepared_geometry is None:
        return []
    return [group for group in
            _group_manifest(prepared_geometry).get('groups') or ()
            if isinstance(group, dict)
            and _text(group.get('patch_uuid'))]


def _entries(groups) -> list[dict]:
    return [{'geometry_id': _text(group.get('geometry_id')),
             'patches': [{'patch_uuid': _text(group.get('patch_uuid')),
                          'name': _text(group.get('display_name')
                                        or group.get('name'))}]}
            for group in groups]


def _solver_name(group) -> str:
    return _text(group.get('solver_name') or group.get('name')
                 or group.get('display_name'))


def _transform(relation) -> dict:
    return {
        'transform': _text(relation.get('transform')) or 'coincident',
        'matchTolerance': _float(relation.get('matchTolerance'), 1e-6)
        or 1e-6,
        'translation': [_float(relation.get(f'translation{axis}'))
                        for axis in 'XYZ'],
        'rotationCentre': [_float(relation.get(f'rotationCentre{axis}'))
                           for axis in 'XYZ'],
        'rotationAxis': [_float(relation.get(f'rotationAxis{axis}'),
                                1.0 if axis == 'Z' else 0.0)
                         for axis in 'XYZ'],
        'rotationAngleDegrees': _float(
            relation.get('rotationAngleDegrees')),
    }


def _relation_entries(document, names, tokens=None) -> list[dict]:
    """The relations naming a patch in *tokens* (every relation if None)."""
    relations = []
    # DP-6678. The interfaces of a cell-zone body inside a region (a
    # rotating or a porous body), by relation key.
    from foammesh.core.geometry.zone_bodies import zone_interfaces
    try:
        zones = {item.relation_key: item
                 for item in zone_interfaces(document)}
    except Exception:  # noqa: BLE001 - read as plain interfaces
        zones = {}
    for key, relation in sorted(
            (document.get('surfaceRelations') or {}).items(),
            key=lambda item: str(item[0])):
        if not isinstance(relation, dict):
            continue
        owner = _text(relation.get('ownerPatchUuid'))
        neighbour = _text(relation.get('neighbourPatchUuid'))
        if tokens is not None and owner not in tokens \
                and neighbour not in tokens:
            continue
        kind = _text(relation.get('kind'))
        entry = {
            'relationId': _text(relation.get('relationId')) or str(key),
            'name': _text(relation.get('name')) or str(key),
            'kind': kind,
            'ownerScope': owner,
            'neighbourScope': neighbour,
            'ownerName': names.get(owner, _text(relation.get('ownerLabel'))),
            'neighbourName': names.get(neighbour,
                                       _text(relation.get('neighbourLabel'))),
            'shared': bool(getattr(relation.get('sharedSurface'), 'value',
                                   relation.get('sharedSurface'))),
            'ownerRegion': _text(relation.get('ownerRegion')),
            'neighbourRegion': _text(relation.get('neighbourRegion')),
            'state': _text(relation.get('state')) or si.VALID,
            'stateReason': _text(relation.get('stateReason')),
            'legacySource': _text(relation.get('legacySource')),
        }
        zone = zones.get(str(key))
        if zone is not None:
            # Named only on such an interface, so every other job reads
            # (and digests) as it always did.
            entry['zoneInterface'] = {
                'cellZone': zone.zone_name, 'side': zone.zone_side,
                'form': zone.form, 'purpose': zone.purpose}
        if kind == si.PERIODIC:
            entry.update(_transform(relation))
            # DP-6678. Named only when the pair is not Gmsh's own form, so a
            # job with conformal pairs reads (and digests) as it always did.
            if si.relation_form(relation, 'gmsh') == si.FORM_NON_CONFORMAL:
                entry['form'] = si.FORM_NON_CONFORMAL
        relations.append(entry)
    return relations


def project_relations(db) -> dict:
    """Every relation of the project, as a ``surfaceIntent``-shaped block.

    DP-5805. The periodic adapter needs no prepared revision: a relation
    names its two patches by the prepared patch uuid already.
    """
    document = _document(db)
    if not document:
        return {}
    relations = _relation_entries(document, {})
    return {'relations': relations} if relations else {}


#: DP-6710. What the two sides of a jump surface add to its name: the
#: OpenFOAM export's pair (``jump_surfaces.SIDE_SUFFIXES``), and the SU2
#: markers the Gmsh runner cracks the sheet into.
JUMP_SIDE_SUFFIXES = ('_0', '_1')


def jump_sides(name: str) -> tuple[str, str]:
    """The two sides a jump surface published as *name* is written as."""
    return tuple(f'{name}{suffix}' for suffix in JUMP_SIDE_SUFFIXES)


def target_of(document) -> str:
    """``openfoam``, ``su2`` or ``''``: the target the project is meshed for
    (``mesh/targetSolver``)."""
    mesh = (document or {}).get('mesh')
    value = mesh.get('targetSolver') if isinstance(mesh, dict) else None
    return _text(value).split('.')[-1].lower()


def lowered_surface_intent(db, prepared_geometry) -> dict:
    """The ``surfaceIntent`` block for this revision's job, or ``{}``.

    ``surfaces`` lists every prepared patch whose role is not a plain
    external boundary typed as its prepared category (or that is
    unresolved); ``relations`` lists every relation naming a patch of this
    revision. Each entry names its patch by the scope token (the prepared
    patch uuid) the runner resolves to Gmsh tags, and by the solver patch
    name it publishes under.
    """
    groups = _groups(prepared_geometry)
    if not groups:
        return {}
    document = _document(db)
    if not document:
        return {}
    intent = si.prepared_surface_intent(document, _entries(groups))
    by_token = {_text(group.get('patch_uuid')): group for group in groups}
    su2 = target_of(document) == 'su2'
    zone_files = _zone_body_files(db, document, prepared_geometry)
    surfaces = []
    for token, group in by_token.items():
        found = intent.get(token)
        if not found:
            continue
        role = _text(found.get('role'))
        jump = None
        if role == si.JUMP:
            # DP-6678 (R19). A jump surface is meshed exactly as an internal
            # face: an embedded surface, published as a face zone. Its kind
            # and form are the export's, read from the project then, so the
            # job is the one an internal face makes.
            role = si.INTERNAL
            if su2 and _text(found.get('form')) != si.FORM_NON_CONFORMAL:
                # DP-6710. SU2 takes the two sides as two markers on
                # duplicated nodes: the runner cracks the sheet after the
                # volume mesh (Plugin(Crack)) and names the sides as the
                # OpenFOAM export names its pair. Only an SU2 job says so;
                # every other job is the one an internal face makes.
                jump = {'kind': _text(found.get('jump_kind')),
                        'sides': list(jump_sides(_solver_name(group)))}
        state = _text(found.get('state')) or si.VALID
        mesh_type = _text(found.get('mesh_patch_type'))
        category = _text(group.get('category')) or 'wall'
        # An external boundary nobody typed (migrated or inferred) is typed
        # by its prepared category exactly as before; one the user typed is
        # lowered only when the type differs from what that category writes.
        # DP-8069. A face read as symmetry from its name is ``symmetry``,
        # which the category alone is not written as.
        named_symmetry = mesh_type == category == 'symmetry'
        plain = (role == si.EXTERNAL and state != si.UNRESOLVED
                 and ((_text(found.get('origin')) not in si.STATED_ORIGINS
                       and not named_symmetry)
                      or not mesh_type
                      or mesh_type == si.legacy_patch_type(category)))
        if plain:
            continue
        entry = {
            'scope': token,
            'name': _solver_name(group),
            'role': role or si.EXTERNAL,
            'meshPatchType': mesh_type,
            'boundaryCategory': _text(found.get('boundary_category')),
            'preparedCategory': category,
            'state': state,
            'issue': _text(found.get('issue')),
            'origin': _text(found.get('origin')),
        }
        if jump is not None:
            entry['jump'] = jump
        if role == si.INTERNAL and _text(
                group.get('geometry_id')) in zone_files:
            entry['closesZone'] = zone_files[_text(group.get('geometry_id'))]
        surfaces.append(entry)
    names = {token: _solver_name(group) for token, group in by_token.items()}
    relations = _relation_entries(document, names, set(by_token))
    if not surfaces and not relations:
        return {}
    return {'version': SURFACE_INTENT_VERSION, 'surfaces': surfaces,
            'relations': relations}


def _zone_body_files(db, document, prepared_geometry) -> dict[str, str]:
    """``{geometry id: cell zone}`` of the files that hold one cell-zone
    body and nothing else.

    DP-8034. The internal faces of such a body close it: they are its shell,
    not sheets to embed in the volume around it. Said on the surface, so
    every other job reads (and digests) as it always did.
    """
    from foammesh.core.geometry.zone_bodies import zones_of_internal_faces

    try:
        if not zones_of_internal_faces(document):
            return {}
        from .execution import _group_manifest, cell_zone_region_names

        names = cell_zone_region_names(db, prepared_geometry)
        held: dict[str, list] = {}
        for region in _group_manifest(prepared_geometry).get('regions') or ():
            if isinstance(region, dict) and region.get('included', True):
                held.setdefault(_text(region.get('geometry_id')), []).append(
                    names.get(_text(region.get('region_uuid'))))
        return {source: zones[0] for source, zones in held.items()
                if source and len(zones) == 1 and zones[0]}
    except Exception:  # noqa: BLE001 - read as plain internal faces
        logger.warning('the cell-zone bodies of the job were not read',
                       exc_info=True)
        return {}


def embedded_sheets(db, patches) -> dict[str, list[str]]:
    """``{geometry id: [patch uuid]}`` of the surfaces a run embeds in the
    solid of their own file (DP-7836): an internal face, a jump surface or a
    baffle that lies beside the file's solids. A face of a solid is in the
    model whatever its role."""
    from foammesh.core.geometry.patches.cad_faces import references

    loose = []
    for patch in patches or ():
        faces = references(patch)
        if faces and all(face.get('gmsh_reads') is False for face in faces):
            loose.append({
                'geometry_id': _text(patch.get('geometry_id')),
                'patch_uuid': _text(patch.get('patch_uuid')),
                'name': _text(patch.get('display_name') or patch.get('name'))})
    if not loose:
        return {}
    intent = si.prepared_surface_intent(_document(db), _entries(loose))
    found: dict[str, list[str]] = {}
    for patch in loose:
        role = intent.get(patch['patch_uuid']) or {}
        if (_text(role.get('role')) in (si.INTERNAL, si.BAFFLE, si.JUMP)
                and (_text(role.get('state')) or si.VALID) == si.VALID):
            found.setdefault(patch['geometry_id'], []).append(
                patch['patch_uuid'])
    return found


def window_surface_names(db, prepared_geometry) -> dict:
    """The name the window shows a surface by -> the name the run imports.

    DP-6472. MEASURED live (two STL cubes, split): the geometry tree and the
    surface-roles list call the surfaces ``left_surface`` and
    ``right_surface``; the prepared groups, the Gmsh job, the published
    polyMesh and the hand-off manifest call them ``left`` and ``right``. The
    tree cannot take ``left`` -- its names are unique across volume and
    surface rows, and the volume row already has it -- so a setting made on
    the name a person can pick is mapped here to the surface it stands for.

    A row is joined to a prepared group the way ``prepared_surface_intent``
    joins it: by the patch uuid it was stamped with, then by its artifact and
    name; and (DP-636) a single-boundary artifact with a single surface row
    is that row's whether the names agree or not. Only names that differ are
    listed, and a row name that is itself the imported name of another
    surface is left out rather than guessed at.
    """
    groups = _groups(prepared_geometry)
    content = getattr(db, 'data', None)
    if not groups or not callable(content):
        return {}
    try:
        geometry = (content() or {}).get('geometry') or {}
    except Exception:  # noqa: BLE001 - a db with no document has no rows
        return {}
    rows = [row for row in geometry.values() if isinstance(row, dict)
            and _text(row.get('gType')) == 'surface' and _text(row.get('name'))]
    by_uuid, by_artifact_name, by_artifact = {}, {}, {}
    for row in rows:
        token = _text(row.get('patchUuid'))
        artifact = _text(row.get('geometryId'))
        if token:
            by_uuid.setdefault(token, row)
        by_artifact_name.setdefault((artifact, _text(row.get('name'))), row)
        if artifact:
            by_artifact.setdefault(artifact, []).append(row)
    groups_of: dict = {}
    for group in groups:
        groups_of.setdefault(_text(group.get('geometry_id')), []).append(group)
    imported = {_solver_name(group) for group in groups}
    names = {}
    for group in groups:
        artifact = _text(group.get('geometry_id'))
        row = by_uuid.get(_text(group.get('patch_uuid')))
        if row is None:
            row = by_artifact_name.get(
                (artifact, _text(group.get('display_name') or group.get('name'))))
        if (row is None and artifact and len(groups_of.get(artifact, ())) == 1
                and len(by_artifact.get(artifact, ())) == 1):
            row = by_artifact[artifact][0]
        if row is None:
            continue
        shown, solver = _text(row.get('name')), _solver_name(group)
        if shown and solver and shown != solver and shown not in imported:
            names.setdefault(shown, solver)
    return names


def _valid_pair_relations(block, kind) -> list[dict]:
    return [relation for relation in (block or {}).get('relations') or ()
            if relation.get('kind') == kind
            and relation.get('state') == si.VALID
            and not relation.get('shared')
            and relation.get('ownerScope') and relation.get('neighbourScope')]


def _legacy_key(relation) -> str:
    source = _text(relation.get('legacySource'))
    prefix = 'interfacePairs/'
    return source[len(prefix):] if source.startswith(prefix) else ''


def relation_interface_pairs(block, legacy_rows: Iterable[Mapping]) -> list:
    """The job's ``interfacePairs``: the legacy rows plus the relations.

    A region-interface relation (conformal or non-conformal, two surfaces,
    valid) becomes a coincident pair row the runner fuses or keeps apart.
    A legacy row the relation was migrated from is left out, so one coupling
    is one pair. A relation that is shared (one surface between two regions)
    needs no pair: the surface already lies between the two volumes.

    DP-6678. The interface of a cell-zone body inside a region (a rotating
    or a porous body) is fused in both forms: the zone and the region around
    it are one conformal mesh with the faces between them internal, and the
    export splits those faces into the sliding pair when the form is
    non-conformal (``core.import_export.zone_split``).
    """
    legacy_rows = [dict(row) for row in legacy_rows or ()]
    rows_by_side = {}
    for row in legacy_rows:
        rows_by_side.setdefault(frozenset((
            _text(row.get('masterScope')), _text(row.get('slaveScope')))),
            []).append(row)
    extra = []
    replaced: set[int] = set()
    for kind, coupling in ((si.CONFORMAL, 'conformal'),
                           (si.NON_CONFORMAL, 'non_conformal')):
        for relation in _valid_pair_relations(block, kind):
            sides = frozenset((relation['ownerScope'],
                               relation['neighbourScope']))
            legacy = _legacy_key(relation)
            for row in rows_by_side.get(sides, ()):
                if (not legacy or legacy in (_text(row.get('pairId')),
                                             _text(row.get('name')))
                        or _text(row.get('name')) == relation['name']):
                    replaced.add(id(row))
            extra.append({
                'pairId': relation['relationId'],
                'name': relation['name'],
                'coupling': ('conformal' if relation.get('zoneInterface')
                             else coupling),
                'transform': 'coincident',
                'masterScope': relation['ownerScope'],
                'slaveScope': relation['neighbourScope'],
                'matchTolerance': 1e-6,
                'relationId': relation['relationId'],
                'origin': 'surfaceRelations',
            })
    kept = [row for row in legacy_rows if id(row) not in replaced]
    return kept + extra


#: The Gmsh periodic transforms a periodic relation lowers to.
_LOWERED_PERIODIC = ('translation', 'rotation')


def _prepared_mapping(prepared):
    """The prepared geometry with its manifests, whether a run's reference
    or a page's whole revision was given (DP-7020)."""
    from foammesh.core.geometry.interface_contact import prepared_in_full
    return prepared_in_full(prepared)


def periodic_relation_rows(db, prepared=None) -> tuple[list, list]:
    """DP-5805. ``(lowered, refused)``: the periodic relations, for Gmsh.

    The relation store is the one source (SR3: every translation or rotation
    pair, edited on the Gmsh Periodic page or as a cyclic pair on the
    Geometry page, is a periodic relation). ``surface_intent.periodic_pairs``
    gives each in the Gmsh pair's shape. With *prepared*, the relations whose
    measurement is stale or missing are measured again first (the document is
    a copy: the project is not written). A ``valid`` relation with a
    translation or rotation is lowered; every other one is refused, by name,
    with its reason -- never dropped.

    DP-6678. A pair whose form is non-conformal is checked the same way and
    then not lowered: its two sides are meshed with no periodic constraint
    and published as plain patches, and the export couples them
    (:func:`non_conformal_periodic_pairs`).
    """
    document = _document(db)
    if not document:
        return [], []
    prepared = _prepared_mapping(prepared)
    if prepared is not None:
        from foammesh.core.geometry import periodic_relations
        periodic_relations.verify_periodic_relations(document, prepared)
        si.refresh_surface_intent(document)
    lowered, refused = [], []
    for row in si.periodic_pairs(document):
        name = row.get('name') or row.get('relationId') or 'unnamed'
        if row.get('state') != si.VALID:
            reason = row.get('stateReason') or row.get(
                'verificationReason') or 'its relation is not resolved'
            refused.append(f'the periodic pair {name!r} is not meshed: '
                           f'{reason}')
            continue
        if row.get('transform') not in _LOWERED_PERIODIC:
            refused.append(
                f'the periodic pair {name!r} is not meshed: it has no '
                'translation or rotation to map one side onto the other. '
                'Give the pair its transform.')
            continue
        if (si.pair_form(row.get('statedForm'), 'gmsh')
                == si.FORM_NON_CONFORMAL):
            # DP-6678. No periodic constraint: the two sides are meshed
            # apart and coupled at export (non_conformal_periodic_pairs).
            continue
        lowered.append(row)
    return lowered, refused


def non_conformal_periodic_pairs(block) -> list[dict]:
    """DP-6678. The job's periodic pairs that are meshed non-conformal.

    Read from the job's ``surfaceIntent`` block: each valid periodic relation
    marked ``form: nonConformal``, as ``{'name', 'relationId', 'ownerPatch',
    'neighbourPatch'}`` plus its transform in the export's words
    (``transform``, and ``separation`` or ``rotationAxis``,
    ``rotationCentre``, ``rotationAngle`` in degrees). The publisher types
    the two sides ``patch`` and records the coupling the export makes.
    """
    pairs = []
    for relation in (block or {}).get('relations') or ():
        if (not isinstance(relation, dict)
                or relation.get('kind') != si.PERIODIC
                or relation.get('form') != si.FORM_NON_CONFORMAL
                or relation.get('state', si.VALID) != si.VALID):
            continue
        owner = _text(relation.get('ownerName'))
        neighbour = _text(relation.get('neighbourName'))
        if not owner or not neighbour:
            continue
        pair = {'name': _text(relation.get('name')),
                'relationId': _text(relation.get('relationId')),
                'ownerPatch': owner, 'neighbourPatch': neighbour}
        transform = _text(relation.get('transform'))
        if transform == 'translational':
            pair.update(transform='translational', separation=[
                _float(value) for value in relation.get('translation')
                or (0.0, 0.0, 0.0)])
        elif transform == 'rotational':
            pair.update(
                transform='rotational',
                rotationAxis=[_float(value) for value in
                              relation.get('rotationAxis') or (0.0, 0.0, 1.0)],
                rotationCentre=[_float(value) for value in
                                relation.get('rotationCentre')
                                or (0.0, 0.0, 0.0)],
                rotationAngle=_float(relation.get('rotationAngleDegrees')))
        else:
            pair['transform'] = transform
        pairs.append(pair)
    return pairs


def affine_periodic_refusal(section, *, publishes_poly_mesh: bool,
                            writes_su2: bool) -> str:
    """DP-5832 (the Gmsh half). Why an affine Gmsh pair cannot be built here.

    An affine pair (Plan 41 GN11) is a native Gmsh control: ``setPeriodic``
    takes the matrix and the ``.msh`` keeps it. An OpenFOAM cyclic patch
    takes only a translation or a rotation, and SU2's periodic markers the
    same, so a run that publishes a polyMesh or writes SU2 is refused with
    the pair's name; a native Gmsh output keeps it.
    """
    if not (publishes_poly_mesh or writes_su2):
        return ''
    pairs = (section or {}).get('periodicPairs') or {}
    rows = pairs.values() if isinstance(pairs, dict) else pairs
    names = [str(row.get('name') or 'unnamed') for row in rows
             if isinstance(row, dict) and row.get('enabled', True)
             and str(row.get('transform') or '') == 'affine']
    if not names:
        return ''
    target = ' and '.join(item for item, wanted in (
        ('an OpenFOAM polyMesh', publishes_poly_mesh),
        ('an SU2 mesh', writes_su2)) if wanted)
    return (f'the periodic pair{"s" if len(names) > 1 else ""} '
            + names_text(repr(name) for name in names)
            + f' {"are" if len(names) > 1 else "is"} affine, and this run '
            f'writes {target}, whose periodic patches take only a translation '
            'or a rotation. Give the pair a translation or a rotation, or '
            'export only the native Gmsh mesh.')


def surface_intent_refusal(block, *, target_solver, geometry=(),
                           dimensionality_mode='three_d') -> str:
    """Why the Gmsh route cannot build these roles for this target, or ''.

    * ``empty`` is a one-cell-thick extrusion's front and back, and ``wedge``
      a revolved sector's: offered only with that construction (the section
      route), refused on a three-dimensional job.
    * SU2's native file is single-zone (SR0 probe 6, DP-5765): a region
      interface, conformal or not, loses the volume identity it is between,
      and a non-conformal pair has nothing to couple it. Refused rather than
      exported as plain markers.
    * A non-conformal relation on a tessellated import has no two CAD faces
      to keep apart (the pair check in ``check_job`` says the same for the
      legacy rows).
    """
    if not block:
        return ''
    reasons = []
    mode = str(dimensionality_mode or 'three_d')
    for surface in block.get('surfaces') or ():
        mesh_type = surface.get('meshPatchType')
        name = surface.get('name') or surface.get('scope')
        if mesh_type == 'empty' and mode != 'two_d':
            reasons.append(
                f'{name} is typed empty, and an empty patch is the front or '
                'back of a mesh one cell thick: this job meshes '
                + ('an axisymmetric wedge' if mode == 'axisymmetric'
                   else 'a three-dimensional volume')
                + '. Choose the two-dimensional section (Dimension) or give '
                  'the surface another type.')
        if mesh_type == 'wedge' and mode != 'axisymmetric':
            reasons.append(
                f'{name} is typed wedge, and a wedge patch is a side of a '
                'revolved sector one cell thick: this job meshes '
                + ('a planar section' if mode == 'two_d'
                   else 'a three-dimensional volume')
                + '. Choose the axisymmetric section (Dimension) or give '
                  'the surface another type.')
    target = _text(target_solver).lower()
    if target == 'su2':
        # DP-6678. SU2's periodic markers are joined node to node.
        apart = non_conformal_periodic_pairs(block)
        if apart:
            reasons.append(
                'the periodic pair' + ('s ' if len(apart) > 1 else ' ')
                + names_text(repr(pair['name']) for pair in apart)
                + (' are' if len(apart) > 1 else ' is')
                + ' set non-conformal, and SU2 joins a periodic pair node to '
                  'node (MARKER_PERIODIC), so the two sides must match. Set '
                  'the form to conformal, or export OpenFOAM.')
        coupled = [relation for relation in block.get('relations') or ()
                   if relation.get('kind') in si.INTERFACE_ROLES
                   and relation.get('state') == si.VALID]
        # DP-6678. A cell zone inside the region (a rotating or a porous
        # body) is said as what it is.
        zoned = [relation for relation in coupled
                 if relation.get('zoneInterface')]
        coupled = [relation for relation in coupled
                   if not relation.get('zoneInterface')]
        if zoned:
            from foammesh.core.geometry.zone_bodies import (
                ROTATING, su2_refusal)
            reason, remedy = su2_refusal(
                list(dict.fromkeys(
                    _text(relation['zoneInterface'].get('cellZone'))
                    or relation['name'] for relation in zoned)),
                rotating=any(
                    _text(relation['zoneInterface'].get('purpose'))
                    == ROTATING for relation in zoned))
            reasons.append(f'{reason}. {remedy}')
        if coupled:
            reasons.append(
                'SU2 is written by Gmsh as one zone, so the region '
                'interface' + ('s ' if len(coupled) > 1 else ' ')
                + names_text(repr(relation['name']) for relation in coupled)
                + ' would reach it as plain markers with the volumes on '
                  'either side merged and no coupling. Export '
                  'OpenFOAM for a multi-region case, or make the surfaces '
                  'external boundaries.')
        # MEASURED (SR5 live probe): Gmsh writes an embedded sheet's group to
        # the .su2 file as a marker, a boundary marker inside the domain.
        # DP-6710. A jump surface the runner cracks into two markers is no
        # internal face of the SU2 file.
        internal = [surface.get('name') or surface.get('scope')
                    for surface in block.get('surfaces') or ()
                    if surface.get('role') == si.INTERNAL
                    and not isinstance(surface.get('jump'), dict)
                    and surface.get('state', si.VALID) == si.VALID]
        if internal:
            reasons.append(
                names_text(repr(name) for name in internal)
                + (' are internal faces' if len(internal) > 1
                   else ' is an internal face')
                + ', and SU2 has no face zone: Gmsh would write it as a '
                  'boundary marker inside the domain. Export OpenFOAM to '
                  'keep it as a face zone, or make it a blocking baffle or '
                  'an external boundary.')
    tessellated = [str(item) for item in geometry or ()
                   if str(item).lower().endswith(_TESSELLATED)]
    if tessellated and [relation for relation in _valid_pair_relations(
            block, si.NON_CONFORMAL) if not relation.get('zoneInterface')]:
        reasons.append(
            'a non-conformal region interface is met on the Gmsh route by '
            'meshing its two solids apart, and a surface-mesh import has no '
            'solids to keep apart. ' + KEPT_APART)
    return ' '.join(reasons)


def unresolved_warnings(block) -> list[str]:
    """One warning per unresolved surface or relation the job carries.

    Blocking a run on an unresolved role is SR7's (plan D7); until then the
    Gmsh route meshes such a surface as the external boundary it published
    as before, and says so.
    """
    warnings = []
    for surface in (block or {}).get('surfaces') or ():
        if surface.get('state') == si.UNRESOLVED:
            warnings.append(
                f'surface {surface.get("name")!r} has an unresolved role'
                + (f' ({surface["issue"]})' if surface.get('issue') else '')
                + '; it is meshed as an external boundary until it is '
                  'repaired')
    for relation in (block or {}).get('relations') or ():
        if relation.get('state') == si.UNRESOLVED:
            warnings.append(
                f'relation {relation.get("name")!r} is unresolved'
                + (f' ({relation["stateReason"]})'
                   if relation.get('stateReason') else '')
                + ' and is not built')
    return warnings


__all__ = ('SURFACE_INTENT_VERSION', 'lowered_surface_intent',
           'project_relations',
           'relation_interface_pairs', 'periodic_relation_rows',
           'non_conformal_periodic_pairs',
           'affine_periodic_refusal',
           'surface_intent_refusal', 'unresolved_warnings',
           'window_surface_names')
