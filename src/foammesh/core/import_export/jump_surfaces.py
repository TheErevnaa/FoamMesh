#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Jump surfaces at export: a fan, a porous sheet (DP-6678, plan item R19).

A jump surface is meshed exactly as an internal face: both routes leave its
faces inside the mesh, in a face zone of the surface's name. The pair of
patches a solver puts a pressure jump on is made here, when the case is
exported for OpenFOAM, by OpenFOAM's own utilities and through
``zone_split.py``:

* **conformal** (the default): ``createBaffles`` splits the zone's faces
  into ``<name>_0`` and ``<name>_1``, each a ``cyclic`` patch whose
  ``neighbourPatch`` is the other, as the OpenFOAM 13 tutorials
  ``incompressibleFluid/TJunctionFan`` and
  ``incompressibleVoF/damBreakPorousBaffle`` do;
* **non-conformal**, when the person chose it: ``createBaffles`` makes two
  plain patches, ``splitBaffles`` parts their points, and
  ``createNonConformalCouples`` couples them ``nonConformalCyclic`` (the
  ``Allrun-NCC`` form of ``TJunctionFan``).

Only mesh patches are written. The pressure rise, the fan curve and the
loss coefficients are fields, and FoamFlow's: FoamMesh holds the kind (fan
or porous) and nothing else.

A jump surface lies inside one region. In a multi-region export it is split
in the region that holds its faces (``-region``); one whose faces lie on the
boundary between two regions is refused before any tool runs.

This module is pure: it reads the project document and the exported mesh,
and says which utilities to run. ``authored.py`` runs them.
"""
from __future__ import annotations

from pathlib import Path

from foammesh.core.import_export import zone_split
from foammesh.core.import_export.zone_split import (
    COUPLE_CYCLIC, COUPLE_NON_CONFORMAL, FaceZoneSplit, ZoneSplitRefusal)

#: ``kind`` of the record the export keeps of a jump surface's pair, and of
#: the hand-off relation made from it.
RECORD_KIND = 'jump'
#: What the two patches add to the surface's name.
SIDE_SUFFIXES = ('_0', '_1')

#: What the export refuses (the ``error`` of the API's answer).
FACE_ZONE_MISSING = 'jump_face_zone_missing'
BETWEEN_REGIONS = 'jump_surface_between_regions'
PATCH_NAME_TAKEN = 'jump_patch_name_taken'
SIDES_MIXED = 'jump_sides_mixed'
SPLIT_NOT_MADE = 'jump_split_not_made'
KINDS_DIFFER = 'jump_kinds_differ'

_KIND_WORDS = {'fan': 'fan', 'porous': 'porous sheet'}


def side_patches(name: str) -> tuple[str, str]:
    """The two patches a jump surface published as *name* is exported as."""
    return tuple(f'{name}{suffix}' for suffix in SIDE_SUFFIXES)


def relation_id(patch_uuid: str, name: str) -> str:
    """The id of the hand-off relation of a jump surface: made from the
    surface's patch uuid (which survives a rename), else from its name."""
    return f'jump-{patch_uuid or zone_split.word(name)}'


# --------------------------------------------------------------------------- #
# What the project asks for
# --------------------------------------------------------------------------- #

def _published_names(source_case) -> dict[str, str]:
    """``{patch uuid: the name the mesher published the surface under}``."""
    found: dict[str, str] = {}
    if source_case is None:
        return found
    try:
        from foammesh.core.quality import patch_identity as pid
        identity = pid.read_case_identity(source_case)
    except Exception:  # noqa: BLE001 - named from the rows alone
        identity = None
    for item in (identity.entries if identity is not None else ()):
        if item.patch_uuid and item.solver_name:
            found[str(item.patch_uuid)] = str(item.solver_name)
    try:
        import json
        from foammesh.openfoam.case_builder import group_manifest_path
        manifest = json.loads(group_manifest_path(source_case).read_text(
            encoding='utf-8'))
        for group in manifest.get('groups') or ():
            if isinstance(group, dict) and group.get('patch_uuid') \
                    and group.get('solver_name'):
                found.setdefault(str(group['patch_uuid']),
                                 str(group['solver_name']))
    except Exception:  # noqa: BLE001 - Gmsh has no group manifest
        pass
    return found


def _minted_suffix(patch_uuid) -> str:
    """``_<8 hex>``: how the name of a surface that shares its name with
    another ends when a mesher publishes it (R97), made from its id."""
    if not patch_uuid:
        return ''
    from foammesh.core.quality import patch_identity as pid
    return '_' + pid.solver_name_suffix(str(patch_uuid))


def _minted_zone(patch_uuid, zones) -> str:
    """The face zone among *zones* published for the surface *patch_uuid*
    under a name made unique with its id, or ``''``.

    MEASURED live (2026-12-08, Gmsh, by hand): a STEP duct and a STEP sheet
    each call their first face ``face0``. The tree shows the sheet as
    ``face01``; the mesh holds its faces in the zone ``face0_a51df9c0``, the
    prepared name with eight hex characters of the surface's id. The export
    looked for a zone ``face01`` and refused a mesh that held the surface.
    """
    suffix = _minted_suffix(patch_uuid)
    if not suffix:
        return ''
    found = [str(name) for name in zones
             if str(name).endswith(suffix) and len(str(name)) > len(suffix)]
    return found[0] if len(found) == 1 else ''


def _source_zones(source_case) -> list[str]:
    """The face zones of the mesh the case holds now (every region's)."""
    names: list[str] = []
    if source_case is None:
        return names
    constant = Path(source_case) / 'constant'
    try:
        meshes = [constant / 'polyMesh',
                  *sorted(constant.glob('*/polyMesh'))]
    except OSError:
        return names
    for poly_mesh in meshes:
        if not (poly_mesh / 'faceZones').is_file():
            continue
        try:
            names.extend(zone_split._zones(poly_mesh, 'faceZones'))
        except Exception:  # noqa: BLE001 - the exported mesh is what counts
            continue
    return names


def _candidates(name: str, published: str) -> list[str]:
    """The face-zone names a surface called *name* may be published under,
    the likeliest first."""
    import re

    from foammesh.core.mesh.zone_names import shape_word

    name = str(name or '')
    found = [published, name, shape_word(name), zone_split.word(name),
             name.replace(' ', '_'),
             re.sub(r"""[\s"'/;{}]""", '', name)]
    return [item for item in dict.fromkeys(found) if item]


def project_jumps(document, source_case=None) -> list[FaceZoneSplit]:
    """The splits the project's jump surfaces ask for.

    One per valid surface whose role is jump surface and that states its
    kind. ``face_zone`` is the likeliest name; :func:`settle` finds the zone
    and the region in the exported mesh.
    """
    from foammesh.db import surface_intent as model

    if not isinstance(document, dict):
        return []
    rows = list(model.jump_surfaces(document))
    if not rows:
        return []               # no jump surface: nothing is read for one
    published = _published_names(source_case)
    zones = _source_zones(source_case)
    splits = []
    for key, row in rows:
        if model._text(row.get('intentState')) not in ('', model.VALID):
            continue
        kind = model.jump_kind(row)
        if not kind:
            continue
        name = model._text(row.get('name')) or str(key)
        token = model._text(row.get('patchUuid'))
        candidates = _candidates(
            name, published.get(token, '') or _minted_zone(token, zones))
        form = model.jump_form(row)
        zone = candidates[0]
        first, second = side_patches(zone_split.word(zone))
        splits.append(FaceZoneSplit(
            name=zone_split.word(zone), face_zone=zone,
            owner_patch=first, neighbour_patch=second,
            couple=(COUPLE_NON_CONFORMAL
                    if form == model.FORM_NON_CONFORMAL else COUPLE_CYCLIC),
            region=None, cell_zone='', split=True,
            relation_id=relation_id(token, name), purpose=kind,
            extra={'relation_name': name, 'surface': name,
                   'surface_key': str(key), 'patch_uuid': token,
                   'jump_kind': kind, 'form': form,
                   'candidates': candidates}))
    return splits


def utilities(splits) -> tuple[str, ...]:
    """The OpenFOAM utilities running *splits* will launch."""
    return zone_split.utilities(splits)


def _form_words(item) -> str:
    if item.couple == COUPLE_NON_CONFORMAL:
        return ('split into the patches {0} and {1} and coupled '
                '(nonConformalCyclic)')
    return 'split into the cyclic pair of patches {0} and {1}'


def export_notes(document, source_case=None, *,
                 target: str = 'openfoam') -> list[str]:
    """What the Export page says of the project's jump surfaces.

    One sentence or two per surface: that the mesh holds it as internal
    faces, and the pair of patches the export makes of it. An SU2 target is
    told what the capability table says. Nothing when the case has none.
    """
    from foammesh.db import surface_intent as model

    try:
        rows = model.jump_surfaces(document) if isinstance(
            document, dict) else []
    except Exception:  # noqa: BLE001 - the note never breaks its page
        return []
    if not rows:
        return []
    if str(target or '').lower() == 'su2':
        # DP-6710. The SU2 run cracks each one into two markers.
        notes = []
        for key, row in rows:
            name = model._text(row.get('name')) or key
            kind = _KIND_WORDS.get(model.jump_kind(row), 'jump surface')
            first, second = side_patches(name)
            notes.append(
                f'{name} is a jump surface ({kind}). The SU2 file holds its '
                f'two sides as the markers {first} and {second}, on '
                'duplicated nodes. FoamMesh writes the markers only: set '
                'the jump across them in the SU2 configuration.')
        return notes
    try:
        splits = project_jumps(document, source_case)
    except Exception:  # noqa: BLE001
        return []
    notes = []
    for item in splits:
        kind = _KIND_WORDS.get(item.purpose, item.purpose)
        said = (f'{item.extra["surface"]} is a jump surface ({kind}). The '
                'mesh holds its faces as internal faces; when you export, '
                'they are '
                + _form_words(item).format(item.owner_patch,
                                           item.neighbour_patch)
                + '. FoamMesh writes the patches only: the pressure jump is '
                'set in the solver set-up.')
        notes.append(said)
    if splits:
        notes[-1] += (' A mesh made in parallel is decomposed again after '
                      'the split.')
    return notes


# --------------------------------------------------------------------------- #
# The exported mesh
# --------------------------------------------------------------------------- #

def _region_word(region) -> str:
    return f'region {region}' if region else 'the mesh'


def _faces_of(poly_mesh, zone: str):
    """The sorted faces of face zone *zone*, or ``None`` if unread."""
    try:
        from foammesh.core.mesh.poly_mesh_boundary import _read_zones
        return next((sorted(int(label) for label in held.labels)
                     for held in _read_zones(Path(poly_mesh), 'faceZones')
                     if held.name == zone), None)
    except Exception:  # noqa: BLE001 - told apart by their names
        return None


def _one_wall(located, item, sizes, poly_mesh):
    """The split of *located* that holds the same faces as *item*."""
    size = sizes.get(item.face_zone)
    beside = [other for other in located if other.region == item.region
              and sizes.get(other.face_zone) == size]
    if not beside:
        return None
    faces = _faces_of(poly_mesh, item.face_zone)
    return next((other for other in beside if faces
                 and _faces_of(poly_mesh, other.face_zone) == faces), None)


def settle(splits, meshes: dict) -> list[FaceZoneSplit]:
    """*splits* held against the exported meshes, before any tool runs.

    ``meshes`` maps a region name (``None`` for a single-region case) to its
    ``polyMesh`` directory. Each split gains the face zone as the mesh names
    it and the region whose mesh holds its faces. Refuses a surface no mesh
    holds a face zone of, one whose zone has faces in several regions, and a
    patch name already taken. The wall two solids share, set on both of them,
    is one pair (DP-9106).
    """
    if not splits:
        return []
    held = {}
    for region, poly_mesh in meshes.items():
        try:
            held[region] = (zone_split._zones(poly_mesh, 'faceZones'),
                            zone_split._patches(poly_mesh))
        except Exception as error:  # noqa: BLE001 - said, not guessed
            raise ZoneSplitRefusal(
                zone_split.MESH_UNREADABLE,
                f'The zones and patches of {_region_word(region)} of the '
                f'exported case could not be read ({error}), so the jump '
                'surfaces were not made.') from error
    located = []
    taken: set[tuple] = set()
    for item in splits:
        label = item.extra.get('surface') or item.name
        candidates = item.extra.get('candidates') or [item.face_zone]
        found = [(region, name) for name in candidates
                 for region, (zones, _patches) in held.items()
                 if zones.get(name)]
        if not found:
            # A surface that shares its name with another is published
            # under a name that ends in eight hex characters of its id.
            token = item.extra.get('patch_uuid')
            found = [(region, name)
                     for region, (zones, _patches) in held.items()
                     for name in [_minted_zone(token, zones)]
                     if name and zones.get(name)]
        if not found:
            # The faces of a surface that lies on the boundary between two
            # regions are boundary faces after the split into regions.
            on_boundary = sorted({
                str(region) for region, (_zones, patches) in held.items()
                for name in candidates if name in patches
                or f'{name}_slave' in patches})
            if on_boundary:
                raise ZoneSplitRefusal(
                    BETWEEN_REGIONS,
                    f'Jump surface {label}: the exported mesh holds it as a '
                    f'boundary patch ({", ".join(on_boundary)}), not as '
                    'faces inside a region, so there is nothing to split '
                    'into a pair and nothing was exported. A jump surface '
                    'lies inside one region: mesh the case again with the '
                    'surface inside a region.')
            raise ZoneSplitRefusal(
                FACE_ZONE_MISSING,
                f'Jump surface {label}: the exported mesh holds no faces in '
                f'a face zone {candidates[0]}, so there is nothing to split '
                'into a pair and nothing was exported. Mesh the case again '
                'with the surface set as a jump surface, inside a region.')
        name = found[0][1]
        regions = [region for region, zone in found if zone == name]
        if len(regions) > 1:
            raise ZoneSplitRefusal(
                BETWEEN_REGIONS,
                f'Jump surface {label}: its face zone {name} has faces in '
                + ' and '.join(_region_word(region) for region in regions)
                + ', and a jump surface is a pair of patches inside one '
                'region, so nothing was exported. Cut the surface at the '
                'region boundary into one surface for each region.')
        region = regions[0]
        same = _one_wall(located, FaceZoneSplit(**{
            **item.__dict__, 'face_zone': name, 'region': region}),
            held[region][0], meshes[region])
        if same is not None:
            if (same.purpose, same.couple) == (item.purpose, item.couple):
                continue
            raise ZoneSplitRefusal(
                KINDS_DIFFER,
                f'Jump surfaces {same.extra.get("surface") or same.name} and '
                f'{label} are one wall, the face two solids share, and they '
                'are set differently, so nothing was exported. Choose the '
                'same kind and form for both, or keep the jump on one of '
                'them.')
        first, second = side_patches(zone_split.word(name))
        patches = held[region][1]
        for patch in (first, second):
            if patch in patches or (region, patch) in taken:
                raise ZoneSplitRefusal(
                    PATCH_NAME_TAKEN,
                    f'Jump surface {label}: its two sides are exported as '
                    f'the patches {first} and {second}, and '
                    f'{_region_word(region)} already has a patch {patch}, '
                    'so nothing was exported. Rename that surface or the '
                    'jump surface.')
            taken.add((region, patch))
        located.append(FaceZoneSplit(**{
            **item.__dict__, 'name': zone_split.word(name),
            'face_zone': name, 'region': region,
            'owner_patch': first, 'neighbour_patch': second}))
    try:
        return zone_split.settle(located, meshes)
    except ZoneSplitRefusal as refusal:
        raise _reworded(refusal) from refusal


def _reworded(refusal: ZoneSplitRefusal) -> ZoneSplitRefusal:
    """``zone_split`` words its refusals for an interface; a jump surface
    is named as one."""
    message = refusal.message
    if message.startswith('Interface '):
        message = 'Jump surface ' + message[len('Interface '):]
    code = {zone_split.SPLIT_NOT_MADE: SPLIT_NOT_MADE,
            zone_split.FACE_ZONE_MISSING: FACE_ZONE_MISSING,
            zone_split.PATCH_NAME_TAKEN: PATCH_NAME_TAKEN}.get(
        refusal.code, refusal.code)
    return ZoneSplitRefusal(code, message)


def regions_of(splits) -> list:
    """The regions *splits* lie in, in the order they are run."""
    return list(dict.fromkeys(item.region for item in splits))


def steps(splits) -> list[tuple]:
    """``[(utility, arguments, dictionary path, dictionary text), ...]`` to
    run, in order, for every region that holds a jump surface. The
    arguments are relative to the case; the caller adds ``-case``."""
    found = []
    for region in regions_of(splits):
        found.extend(zone_split.steps(splits, region))
    return found


def couple_entries(splits) -> list[str]:
    """``createNonConformalCouplesDict`` entries of the non-conformal ones."""
    return zone_split.couple_entries(splits)


def _mixed_sides(poly_mesh, patch: dict) -> int:
    """How many edges of *patch* join two faces that face opposite ways.

    The faces of one side of a sheet are oriented alike: an edge two of
    them share runs one way in the first and the other way in the second.
    An edge that runs the same way in both joins a face of one side of the
    surface to a face of the other. ``0`` when the mesh cannot be read.
    """
    try:
        from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh
        mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
    except Exception:  # noqa: BLE001
        return 0
    start = int(patch.get('startFace') or 0)
    count = int(patch.get('nFaces') or 0)
    directed: dict[tuple, int] = {}
    shared: dict[tuple, int] = {}
    offsets, vertices = mesh.face_offsets, mesh.face_vertices
    # A patch the faces file does not reach is not judged here.
    count = max(0, min(count, len(offsets) - 1 - start))
    for face in range(start, start + count):
        ring = [int(value) for value in
                vertices[int(offsets[face]):int(offsets[face + 1])]]
        for index, first in enumerate(ring):
            second = ring[(index + 1) % len(ring)]
            directed[(first, second)] = directed.get((first, second), 0) + 1
            edge = (min(first, second), max(first, second))
            shared[edge] = shared.get(edge, 0) + 1
    return sum(1 for (first, second), times in directed.items()
               if times == 2
               and shared[(min(first, second), max(first, second))] == 2)


def verify(splits, meshes: dict) -> list[dict]:
    """Check each jump surface on disk and return its record.

    Each record (``kind`` ``jump``) names the surface, its kind, the form,
    the region, the face zone and the two patches; for a non-conformal one,
    the coupled patch made on each. Raises :class:`ZoneSplitRefusal` when a
    utility ran and the mesh does not hold what was asked, or when one of
    the two patches holds faces of both sides of the surface.
    """
    if not splits:
        return []
    try:
        found = zone_split.verify(splits, meshes)
    except ZoneSplitRefusal as refusal:
        raise _reworded(refusal) from refusal
    records = []
    for item, record in zip(splits, found):
        label = item.extra.get('surface') or item.name
        poly_mesh = Path(meshes[item.region])
        patches = zone_split._patches(poly_mesh)
        mixed = _mixed_sides(poly_mesh, patches[item.owner_patch])
        if mixed:
            raise ZoneSplitRefusal(
                SIDES_MIXED,
                f'Jump surface {label}: after the split, the patch '
                f'{item.owner_patch} holds faces of both sides of the '
                f'surface ({mixed} of its edges join faces that face '
                'opposite ways), so a pressure jump across the pair would '
                'point both ways and the case is not exported. The surface '
                'is made of pieces that face opposite ways: make it one '
                'surface with one orientation, then mesh again.')
        records.append({
            'kind': RECORD_KIND, 'name': item.name,
            'relationId': item.relation_id,
            'jumpKind': item.purpose,
            'form': item.extra.get('form') or (
                'nonConformal' if item.couple == COUPLE_NON_CONFORMAL
                else 'conformal'),
            'couple': item.couple, 'region': item.region,
            'face_zone': item.face_zone,
            'owner_patch': item.owner_patch,
            'neighbour_patch': item.neighbour_patch,
            'coupled_patches': dict(record.get('coupled_patches') or {}),
            'surface': str(label),
            'surface_key': str(item.extra.get('surface_key') or ''),
            'patch_uuid': str(item.extra.get('patch_uuid') or '')})
    return records


def verify_pieces(splits, case_root, count: int) -> None:
    """Check the processor directories made after the split (one region)."""
    try:
        zone_split.verify_pieces(splits, case_root, count)
    except ZoneSplitRefusal as refusal:
        raise _reworded(refusal) from refusal


__all__ = ('RECORD_KIND', 'SIDE_SUFFIXES', 'side_patches', 'relation_id',
           'project_jumps', 'utilities', 'export_notes', 'settle',
           'regions_of', 'steps', 'couple_entries', 'verify',
           'verify_pieces', 'FACE_ZONE_MISSING', 'BETWEEN_REGIONS',
           'PATCH_NAME_TAKEN', 'SIDES_MIXED', 'SPLIT_NOT_MADE',
           'KINDS_DIFFER')
