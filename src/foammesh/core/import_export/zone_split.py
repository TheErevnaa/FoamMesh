"""Split a face zone of the exported mesh into a pair of patches.

DP-6678 (3). One export stage for both meshers, run on the exported OpenFOAM
mesh with OpenFOAM's own utilities, as the v13 tutorials do it
(``incompressibleFluid/propeller``, ``incompressibleVoF/damBreakPorousBaffle``):

1. ``createZones``: where the faces bound a cell zone, the face zone is made
   from that cell zone (``type face; cellFaces outerInternal;``), so it holds
   every face between the zone and the cells around it, each turned out of
   the zone;
2. ``createBaffles``: the faces of the zone become two patches, the *owner*
   patch on the side the faces point away from;
3. ``splitBaffles``: the points of the two sides are separated;
4. ``createNonConformalCouples``: the pair is coupled ``nonConformalCyclic``
   (``transform none``), for a sliding interface. A ``cyclic`` pair is
   coupled by ``createBaffles`` itself and needs neither 3 nor 4.

MEASURED on OpenFOAM 13 (a 20x20x10 box with a cylinder cell zone of 237
cells; ``output/dp6678_zones/probe``): the generated face zone held 292
faces; after ``createBaffles`` all 292 faces of the owner patch had their
cell in the zone; ``createNonConformalCouples`` wrote
``<name>_on_<patch>`` (``nonConformalCyclic``, ``originalPatch <patch>``)
and ``nonConformalError_on_<patch>`` for both sides, the two original
patches stayed ``patch`` with their faces, and ``checkMesh`` said Mesh OK.
``createZones`` run again under a name the mesh already has replaces that
zone.

The pure half is here: what is split (:class:`FaceZoneSplit`), the
dictionaries, the refusals and the check of what the utilities left on
disk. ``authored.AuthoredExportService`` runs the utilities.

A caller with a face zone of its own (a fan or a porous-jump surface) makes
a :class:`FaceZoneSplit` with ``cell_zone=''`` and ``couple`` ``cyclic`` or
``none``; see :func:`steps`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re

from foammesh.core.geometry.zone_regions import (
    Place, bodies_of_regions, zones_and_places, zones_of_spaces)
from foammesh.core.mesh.zone_names import region_word
from foammesh.core.quantities import names_text

#: The two patches are left as they are: two uncoupled ``patch``es.
COUPLE_NONE = 'none'
#: ``createBaffles`` makes the pair ``cyclic``, each naming the other.
COUPLE_CYCLIC = 'cyclic'
#: ``createNonConformalCouples`` couples the pair ``nonConformalCyclic``.
COUPLE_NON_CONFORMAL = 'nonConformalCyclic'
COUPLINGS = (COUPLE_NONE, COUPLE_CYCLIC, COUPLE_NON_CONFORMAL)

#: The coupling record kind the hand-off reads (``handoff._relations``).
RECORD_KIND = 'zone_interface'

FACE_ZONES_DICT = 'createZonesDict.zoneInterfaces'
BAFFLES_DICT = 'createBafflesDict'

# Refusal codes (the local API's ``details.error``).
CELL_ZONE_MISSING = 'zone_cell_zone_missing'
FACE_ZONE_MISSING = 'zone_face_zone_missing'
PATCH_NAME_TAKEN = 'zone_patch_name_taken'
PATCH_NAME_MISSING = 'zone_patch_name_missing'
SEVERAL_INTERFACES = 'zone_has_several_interfaces'
MULTI_REGION = 'zone_in_multi_region_not_built'
SEVERAL_REGIONS = 'zone_in_several_regions'
PIECES_NOT_MADE = 'zone_split_pieces_not_made'
BAD_COUPLING = 'zone_split_unknown_coupling'
SPLIT_NOT_MADE = 'zone_split_not_made'
MESH_UNREADABLE = 'zone_mesh_unreadable'


class ZoneSplitRefusal(RuntimeError):
    """What cannot be built, in words, with the code the API answers."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class FaceZoneSplit:
    """One face zone to make a pair of patches from."""
    #: The entry's name: the dictionary key, and the stem of the coupled
    #: patches (``<name>_on_<patch>``). A word.
    name: str
    face_zone: str
    #: The patch on the side the zone's faces point away from (with
    #: ``cell_zone``: the side inside the cell zone), and the other.
    owner_patch: str
    neighbour_patch: str
    couple: str = COUPLE_NON_CONFORMAL
    #: The region of a multi-region case the zone is in, else ``None``.
    region: str | None = None
    #: The cell zone the faces bound. Given, the face zone is made (again)
    #: from it; ``''`` takes the face zone as the mesh holds it.
    cell_zone: str = ''
    #: False leaves the faces internal: only the face zone is made.
    split: bool = True
    relation_id: str = ''
    #: Which side of the relation the cell zone is (``owner``/``neighbour``).
    zone_side: str = 'owner'
    purpose: str = ''
    #: False when the mesh already holds the face zone and it is kept as it
    #: is (a conformal interface the mesher zoned itself).
    make_face_zone: bool = True
    extra: dict = field(default_factory=dict)

    @property
    def makes_face_zone(self) -> bool:
        return bool(self.cell_zone) and self.make_face_zone


def word(name) -> str:
    """*name* as an OpenFOAM word."""
    return re.sub(r'[^A-Za-z0-9_.]', '_', str(name or '')).strip('_') or 'zone'


# --------------------------------------------------------------------------- #
# What the project asks for
# --------------------------------------------------------------------------- #

def _surface_names(document, source_case) -> dict[str, str]:
    """``{surface row key: the name its patch publishes under}``.

    The name the mesher published the surface under, read from the identity
    sidecar of *source_case* (a name two surfaces share is published with
    eight hex characters after it), and the row's own name for a surface the
    mesher published no patch for, or when the case has no sidecar.
    """
    # Imported with no ``try`` around it: a module that is not there must
    # stop the export, never be read as "no published names". It was hidden
    # once: this named ``foammesh.core.mesh.patch_identity``, which does not
    # exist, the ImportError was swallowed, and every name came from the
    # rows alone.
    from foammesh.core.quality import patch_identity as pid

    names: dict[str, str] = {}
    by_uuid: dict[str, str] = {}
    if source_case is not None:
        read_identity = pid.read_case_identity
        try:
            # ``None`` when the case has no sidecar or it cannot be read.
            identity = read_identity(source_case)
        except (KeyError, TypeError, AttributeError):
            # A sidecar that is not in shape (an entry with no
            # ``solver_name``, a list where a mapping belongs): named from
            # the rows alone.
            identity = None
        for item in (identity.entries if identity is not None else ()):
            if item.patch_uuid and item.solver_name:
                by_uuid[str(item.patch_uuid)] = str(item.solver_name)
    for key, row in ((document or {}).get('geometry') or {}).items():
        if not isinstance(row, dict):
            continue
        token = str(row.get('patchUuid') or '')
        names[str(key)] = by_uuid.get(token) or word(row.get('name'))
    return names


def project_splits(document, source_case=None, *,
                   region_count: int = 1,
                   region_words: dict | None = None) -> list[FaceZoneSplit]:
    """The splits the project's cell-zone interfaces ask for.

    Refuses, before any tool runs, what this stage does not build: a cell
    zone that lies in several regions, a zone with several interfaces, a
    split whose two sides do not name two patches.

    In a case of several regions each split names the region around its
    zone (``region``): the mesh is split into its regions with the zone
    kept inside that region, and the tools run there with ``-region``.
    DP-7809: where the interface names none, the region is found from the
    geometry, or left empty for the mesh to say (:func:`place`).
    """
    from foammesh.core.geometry.zone_bodies import zone_interfaces
    from foammesh.core.mesh.zone_names import (
        cell_zone_names, cell_zone_words)
    from foammesh.db import surface_intent as model

    from foammesh.core.import_export.jump_surfaces import side_patches

    interfaces = [item for item in zone_interfaces(document, source_case)
                  if model._text(((document or {}).get('surfaceRelations')
                                  or {}).get(item.relation_key, {})
                                 .get('state')) in ('', model.VALID)]
    if not interfaces:
        return []
    by_zone: dict[str, list] = {}
    for item in interfaces:
        by_zone.setdefault(item.zone_volume, []).append(item)
    joined: dict[str, list] = {}
    for zone, found in by_zone.items():
        if len(found) > 1 and _one_interface(found):
            joined[zone] = found
        elif len(found) > 1:
            raise ZoneSplitRefusal(
                SEVERAL_INTERFACES,
                f'The cell zone {found[0].zone_name} has {len(found)} '
                'interfaces to the region around it ('
                + names_text(item.name for item in found)
                + '). The export makes one interface around a cell zone, '
                'from all the faces between the zone and the cells around '
                'it, so nothing was exported. Join its surfaces into one '
                'interface.')
    parents = {item.zone_volume: item.parent for item in interfaces}
    if region_count > 1 and not all(parents.values()):
        placed = zones_and_places(document, source_case)
        for item in interfaces:
            if not parents[item.zone_volume]:
                parents[item.zone_volume] = _region_of(
                    item.zone_name, placed.get(item.zone_volume))
    names = _surface_names(document, source_case)
    written = cell_zone_words(cell_zone_names(document))
    splits = []
    for item in interfaces:
        together = joined.get(item.zone_volume) or [item]
        if item is not together[0]:
            continue                        # made with the first of them
        label = item.name
        owner = names.get(item.zone_surface, '')
        neighbour = names.get(item.parent_surface, '')
        face_zone = owner
        if len(together) > 1:
            label = ', '.join(other.name for other in together)
            face_zone = owner = neighbour = word(
                f'{item.zone_name}_interface')
        if item.split and item.shared and owner:
            # DP-6738. One surface is both sides, so it names one patch for
            # two: the two are called as a jump surface's two sides are.
            owner, neighbour = side_patches(word(owner))
        if item.split and (not owner or not neighbour or owner == neighbour):
            raise ZoneSplitRefusal(
                PATCH_NAME_MISSING,
                f'Interface {item.name}: its two sides need a surface each, '
                'which name the two patches the interface is split into, '
                'and it has ' + (f'only {owner or neighbour}'
                                 if owner or neighbour else 'none')
                + '. Give the interface its two surfaces, or make it '
                'conformal.')
        splits.append(FaceZoneSplit(
            name=word(item.name) if len(together) == 1 else face_zone,
            face_zone=face_zone or word(item.name),
            owner_patch=owner, neighbour_patch=neighbour,
            couple=COUPLE_NON_CONFORMAL,
            region=((region_words or {}).get(
                parents[item.zone_volume], parents[item.zone_volume])
                    if region_count > 1 else None),
            cell_zone=item.zone_name, split=item.split,
            relation_id=item.relation_id, zone_side=item.zone_side,
            purpose=item.purpose,
            extra={'relation_name': label, 'form': item.form,
                   'zone_uuid': item.zone_uuid,
                   'written': written.get(item.zone_name, ''),
                   # Every relation this one interface was asked for by.
                   'relations': [(other.relation_id, word(other.name),
                                  other.zone_side) for other in together],
                   # The two sides by the names a person sees.
                   'zone_body': item.zone_name, 'volume': item.zone_volume,
                   'parent': parents[item.zone_volume]}))
    return splits


def _region_of(zone: str, place) -> str:
    """The region *place* puts the cell zone called *zone* in, if one."""
    if place is not None and len(place.inside) > 1:
        raise _in_several(zone, place.inside)
    return place.region if place is not None else ''


def _in_several(zone: str, regions) -> ZoneSplitRefusal:
    return ZoneSplitRefusal(
        SEVERAL_REGIONS,
        f'The cell zone {zone} reaches into the regions '
        + ' and '.join(regions) + '. A cell zone lies inside one region, so '
        'nothing was exported. Make it smaller or move it so that it lies in '
        'one of them, or make one zone in each, and mesh again.')


@dataclass
class InnerZone:
    """A cell zone inside a region of a case of several regions."""
    #: The zone as the mesh names it, and as a person does.
    zone: str
    label: str
    #: The region around it, as the export writes it; ``''`` until the mesh
    #: has said it (:func:`place`).
    region: str = ''
    #: Regions the geometry says hold no part of it.
    clear: tuple = ()
    split: FaceZoneSplit | None = None

    def may_lie_in(self, regions) -> tuple[str, ...]:
        """Which of the names *regions* it may lie in."""
        if self.region:
            return (self.region,)
        return tuple(name for name in regions if name not in self.clear)


def inner_zones(document, source_case, splits, *, held=None,
                region_words: dict | None = None,
                joined=()) -> list[InnerZone]:
    """Every cell zone that stays inside a region when the mesh is split.

    DP-7809. The zones of *splits*, and those no interface names (a porous or
    an MRF zone as the zone sheet makes it), which were cut out as regions of
    their own. *held* are the cell zones the mesh has, ``None`` when that is
    not known; *joined* the bodies that are one space of the mesh (DP-8998).
    """
    from foammesh.core.mesh.zone_names import (
        cell_zone_names, cell_zone_words)

    words = region_words or {}
    written = cell_zone_words(cell_zone_names(document))
    placed = zones_and_places(document, source_case)
    for key, region in zones_of_spaces(document, source_case, joined).items():
        if key not in placed or not placed[key].inside:
            placed[key] = Place((region,), True)
    rows = (document or {}).get('geometry') or {}

    def named(name, word):
        if held is None:
            return word or name
        return resolve_cell_zone(name, held, written=word)

    found, done = [], set()
    for split in splits:
        if not split.cell_zone:
            continue
        done.add(str(split.extra.get('volume') or ''))
        place = placed.get(str(split.extra.get('volume') or ''))
        found.append(InnerZone(
            zone=named(split.cell_zone, str(split.extra.get('written') or ''))
            or split.cell_zone,
            label=split.cell_zone, region=split.region or '',
            clear=tuple(words.get(name, name)
                        for name in (place.clear if place else ())),
            split=split))
    for key, place in placed.items():
        name = str((rows.get(key) or {}).get('name') or '')
        zone = named(name, written.get(name, ''))
        if key in done or zone is None:
            continue                        # the mesh holds no such zone
        region = _region_of(name, place)
        found.append(InnerZone(
            zone=zone, label=name, region=words.get(region, region),
            clear=tuple(words.get(name, name) for name in place.clear)))
    return found


def zones_of_regions(document, source_case, *, held=None,
                     region_words: dict | None = None,
                     joined=()) -> dict[str, str]:
    """``{cell zone: region}`` for the zones made of a region's own body."""
    inside = zones_of_spaces(document, source_case, joined)
    words = region_words or {}
    rows = (document or {}).get('geometry') or {}
    found = {}
    for key, region in bodies_of_regions(document, source_case).items():
        name = str((rows.get(key) or {}).get('name') or '')
        zone = resolve_cell_zone(name, held or ())
        if zone is not None and key not in inside:
            found[zone] = words.get(region, region)
    return found


def place(zones, touched: dict) -> dict[str, str]:
    """``{cell zone: region}`` of *zones*, each region settled.

    *touched* is ``inner_zones.touched_regions`` of the mesh. A zone whose
    region the project does not name lies in the one region whose cells are
    around it; refused, by name, when there is not exactly one.
    """
    for item in zones:
        if item.region:
            continue
        around = [name for name in touched.get(item.zone) or ()
                  if name not in item.clear]
        if len(around) > 1:
            raise _in_several(item.label, around)
        if not around:
            raise ZoneSplitRefusal(
                MULTI_REGION,
                f'No region of the mesh is around the cell zone '
                f'{item.label}, so the export cannot tell which region to '
                'keep it in and nothing was exported. Give the interface of '
                'the zone the region around it, or make the body a region of '
                'its own (Type None, and a region for it).')
        item.region = around[0]
        if item.split is not None:
            item.split.region = around[0]
            item.split.extra['parent'] = around[0]
    return {item.zone: item.region for item in zones}


def _one_interface(found) -> bool:
    """Do the interfaces *found* of one cell zone make one interface?

    DP-6738. A cylinder from a CAD file is three surfaces, and each is set
    as both sides of the sliding interface around its zone. They ask for the
    same thing: the faces around the zone, in one form, to one region.
    Interfaces with a surface on each side name a pair of patches each, so
    they are not joined.
    """
    return (all(item.shared for item in found)
            and len({(item.form, item.parent) for item in found}) == 1)


def nested_zones(splits) -> dict[str, str]:
    """``{cell zone: region}`` for each split inside a region of a case of
    several regions: the zones the region split must leave in their region.
    """
    return {item.cell_zone: item.region for item in splits
            if item.region and item.cell_zone}


def regions_of(splits) -> list:
    """The regions the splits lie in, in order (``None``: the one region)."""
    return list(dict.fromkeys(item.region for item in splits))


def region_steps(splits) -> list[tuple]:
    """:func:`steps` for every region the splits lie in, region by region."""
    return [step for region in regions_of(splits)
            for step in steps(splits, region)]


def utilities(splits) -> tuple[str, ...]:
    """The OpenFOAM utilities running *splits* will launch."""
    found = []
    if any(item.makes_face_zone for item in splits):
        found.append('createZones')
    if any(item.split for item in splits):
        found.append('createBaffles')
    if any(item.split and item.couple == COUPLE_NON_CONFORMAL
           for item in splits):
        found += ['splitBaffles', 'createNonConformalCouples']
    return tuple(found)


def export_notes(document, source_case=None, *, region_count: int = 1,
                 target: str = 'openfoam', joined=()) -> list[str]:
    """What the Export page says of the project's cell-zone bodies.

    One sentence or two per body: that it is a cell zone inside its region,
    and what the export makes of its interface. What the export would
    refuse is said as the refusal says it, and an SU2 target is told that
    an SU2 mesh holds no cell zone. Nothing when the case has no such body.
    """
    from foammesh.core.geometry.zone_bodies import (
        ROTATING, su2_refusal, zone_interfaces)

    try:
        found = zone_interfaces(document, source_case)
    except Exception:  # noqa: BLE001 - the note never breaks its page
        return []
    if not found:
        return ([] if str(target or '').lower() == 'su2'
                else _uncoupled_notes(document, source_case, (), region_count,
                                      joined))
    if str(target or '').lower() == 'su2':
        reason, remedy = su2_refusal(
            list(dict.fromkeys(item.zone_name for item in found)),
            rotating=any(item.purpose == ROTATING for item in found))
        return [f'{reason}. {remedy}']
    try:
        splits = project_splits(document, source_case,
                                region_count=region_count)
    except ZoneSplitRefusal as refusal:
        return [refusal.message]
    except Exception:  # noqa: BLE001
        return []
    notes = []
    for item in splits:
        label = item.extra.get('relation_name') or item.name
        said = (f'{item.cell_zone} is a cell zone inside the region '
                f'{item.region}. ' if item.region else
                f'{item.cell_zone} is a cell zone inside its region. ')
        if item.split:
            said += (f'The mesh holds the faces of its interface {label} as '
                     'internal faces; when you export, they are split into '
                     f'the patches {item.owner_patch} and '
                     f'{item.neighbour_patch} and coupled '
                     '(nonConformalCyclic). A mesh made in parallel is '
                     'decomposed again after the split.')
        else:
            said += (f'The faces of its interface {label} stay internal, '
                     f'with the face zone {item.face_zone} around the cell '
                     'zone.')
        notes.append(said)
    return notes + _uncoupled_notes(
        document, source_case, splits, region_count, joined)


def _uncoupled_notes(document, source_case, splits, region_count,
                     joined=()) -> list:
    """DP-7809. The zones of a case of several regions no interface names."""
    if region_count < 2:
        return []
    try:
        zones = inner_zones(document, source_case, splits, joined=joined)
    except ZoneSplitRefusal as refusal:
        return [refusal.message]
    except Exception:  # noqa: BLE001 - the note never breaks its page
        return []
    return [f'{item.label} is a cell zone inside '
            + (f'the region {item.region}' if item.region else 'its region')
            + ' and stays in it when the mesh is split into its regions.'
            for item in zones if item.split is None]


def changes_mesh(splits) -> bool:
    """Whether running *splits* changes the exported mesh.

    When it does, processor directories written before it are no longer
    that mesh: the export decomposes the finished mesh again
    (``decomposePar -noFields``, as OpenFOAM 13's ``propeller`` tutorial
    does after ``createNonConformalCouples``).
    """
    return bool(utilities(splits))


def verify_pieces(splits, case_root, count: int) -> None:
    """Check the processor directories made after the split.

    Each of the *count* pieces must hold a mesh, of each region the splits
    lie in, with every patch the splits made there; a piece that does not
    refuses the export.
    """
    for region in regions_of(splits):
        _verify_region_pieces(
            [item for item in splits if item.region == region],
            case_root, count, region)


def _verify_region_pieces(splits, case_root, count: int, region) -> None:
    wanted = sorted({patch for item in splits if item.split
                     for patch in (item.owner_patch, item.neighbour_patch)})
    for index in range(int(count)):
        poly_mesh = (Path(case_root) / f'processor{index}' / 'constant'
                     / (region or '') / 'polyMesh')
        try:
            patches = _patches(poly_mesh)
        except Exception:  # noqa: BLE001 - said as a missing piece
            patches = None
        if not patches:
            raise ZoneSplitRefusal(
                PIECES_NOT_MADE,
                f'the mesh was split and processor{index} holds no mesh, so '
                'the parts are not the exported mesh; the '
                'case is not exported as if they were.')
        missing = [patch for patch in wanted if patch not in patches]
        if missing:
            raise ZoneSplitRefusal(
                PIECES_NOT_MADE,
                f'the mesh was split and processor{index} holds no patch '
                + names_text(missing) + ', so the parts are '
                'not the exported mesh; the case is not exported as if '
                'they were.')


# --------------------------------------------------------------------------- #
# The exported mesh
# --------------------------------------------------------------------------- #

_HASH_SUFFIX = re.compile(r'_[0-9a-f]{8}$')


def _zones(poly_mesh, kind) -> dict[str, int]:
    from foammesh.core.import_export.handoff import read_zones

    return {str(zone['name']): int(zone.get('size') or 0)
            for zone in read_zones(Path(poly_mesh), kind)}


def _patches(poly_mesh) -> dict[str, dict]:
    from foammesh.core.import_export.handoff import read_boundary

    return {str(entry['name']): entry
            for entry in read_boundary(Path(poly_mesh))}


def held_cell_zones(poly_mesh) -> list[str]:
    """The cell zones with cells in the mesh at *poly_mesh*; none when they
    cannot be read."""
    try:
        return [name for name, size in _zones(poly_mesh, 'cellZones').items()
                if size]
    except Exception:  # noqa: BLE001 - ``settle`` says it where it matters
        return []


def resolve_cell_zone(name: str, zones, *, written: str = '') -> str | None:
    """The exported cell zone a body called *name* published as.

    Its own name, that name as a word, or (Gmsh, DP-419) the name with the
    eight-hex suffix a zone takes when a patch already has its name.
    """
    zones = list(zones)
    # DP-7808. *written* tells it from another body whose name makes the
    # same word.
    candidates = [str(name), *([written] if written else ()), word(name),
                  str(name).replace(' ', '_'), region_word(name)]
    try:
        from foammesh.openfoam.case_builder import cell_zone_word
        candidates.append(cell_zone_word(str(name)))
    except Exception:  # noqa: BLE001
        pass
    for candidate in candidates:
        if candidate in zones:
            return candidate
    stems = [zone for zone in zones
             if _HASH_SUFFIX.sub('', zone) in candidates]
    return stems[0] if len(stems) == 1 else None


def settle(splits, meshes: dict) -> list[FaceZoneSplit]:
    """*splits* held against the exported meshes, before any tool runs.

    ``meshes`` maps a region name (``None`` for a single-region case) to its
    ``polyMesh`` directory. Each split's cell zone is named as the mesh
    names it; a face zone the mesh already has, around a zone that is not
    split, is kept as the mesher made it (``make_face_zone`` False). Refuses
    a cell zone or a face zone the mesh does not hold, and a patch name
    already taken.
    """
    settled = []
    for item in splits:
        if item.couple not in COUPLINGS:
            raise ZoneSplitRefusal(
                BAD_COUPLING, f'{item.name}: "{item.couple}" is not a way '
                'to couple a pair of patches; it is one of '
                + ', '.join(COUPLINGS) + '.')
        poly_mesh = meshes.get(item.region)
        if poly_mesh is None:
            raise ZoneSplitRefusal(
                MESH_UNREADABLE, f'{item.name}: the exported case has no '
                f'mesh for region {item.region or "(the one region)"}.')
        try:
            cell_zones = _zones(poly_mesh, 'cellZones')
            face_zones = _zones(poly_mesh, 'faceZones')
            patches = _patches(poly_mesh)
        except Exception as error:  # noqa: BLE001 - said, not guessed
            raise ZoneSplitRefusal(
                MESH_UNREADABLE, f'{item.name}: the zones and patches of '
                f'the exported mesh could not be read ({error}), so the '
                'interface was not made.') from error
        label = item.extra.get('relation_name') or item.name
        cell_zone = ''
        if item.cell_zone:
            cell_zone = resolve_cell_zone(
                item.cell_zone, cell_zones,
                written=str(item.extra.get('written') or '')) or ''
            if not cell_zone or not cell_zones.get(cell_zone):
                held = names_text(sorted(cell_zones)) or 'none'
                raise ZoneSplitRefusal(
                    CELL_ZONE_MISSING,
                    f'Interface {label}: the exported mesh holds no cells '
                    f'in a cell zone {item.cell_zone} (its cell zones: '
                    f'{held}), so there is no zone to put the interface '
                    'around and nothing was exported. Mesh the case again '
                    'with the body typed Cell zone and its inside point '
                    'inside it.')
        elif not face_zones.get(item.face_zone):
            raise ZoneSplitRefusal(
                FACE_ZONE_MISSING,
                f'Interface {label}: the exported mesh holds no faces in a '
                f'face zone {item.face_zone}, so there is nothing to split.')
        if item.split:
            for patch in (item.owner_patch, item.neighbour_patch):
                if patch in patches and int(
                        patches[patch].get('nFaces') or 0):
                    raise ZoneSplitRefusal(
                        PATCH_NAME_TAKEN,
                        f'Interface {label}: the exported mesh already has '
                        f'a patch {patch} with faces, and the interface is '
                        'made by splitting internal faces into that patch, '
                        'so nothing was exported. Mesh the case again with '
                        'the interface in place.')
        # Conformal, and the mesher made the face zone already: kept.
        make = item.make_face_zone and not (
            not item.split and cell_zone and face_zones.get(item.face_zone))
        settled.append(FaceZoneSplit(**{**item.__dict__,
                                        'cell_zone': cell_zone,
                                        'make_face_zone': bool(make)}))
    return settled


# --------------------------------------------------------------------------- #
# Dictionaries
# --------------------------------------------------------------------------- #

def _header(name: str, region: str | None) -> str:
    location = 'system' if not region else f'system/{region}'
    return ('FoamFile\n{\n    format      ascii;\n    class       dictionary;\n'
            f'    location    "{location}";\n'
            f'    object      {name};\n}}\n'
            '// Written by FoamMesh for a cell-zone interface (DP-6678)\n\n')


def face_zones_dict(splits, region: str | None = None) -> str:
    """``createZones`` generators: each face zone from its cell zone."""
    lines = [_header('createZonesDict', region)]
    for item in splits:
        if not item.makes_face_zone:
            continue
        lines.append(
            f'{item.face_zone}\n{{\n    type        face;\n'
            '    // every face between the zone and the cells around it,\n'
            '    // turned out of the zone\n'
            '    cellFaces   outerInternal;\n'
            # DP-7003. The cell zone by its type: the bare name also finds
            # a face zone of that name, and OpenFOAM 13 then adds faces
            # that have nothing to do with the zone.
            f'    {item.cell_zone}\n    {{\n        type        lookup;\n'
            '        zoneType    cell;\n    }\n}\n')
    return '\n'.join(lines)


def _side(name: str, other: str, couple: str) -> str:
    if couple == COUPLE_CYCLIC:
        return (f'            name        {name};\n'
                '            type        cyclic;\n'
                f'            neighbourPatch {other};\n')
    return (f'            name        {name};\n'
            '            type        patch;\n')


def baffles_dict(splits, region: str | None = None) -> str:
    """``createBafflesDict``: each face zone into its two patches."""
    lines = [_header(BAFFLES_DICT, region),
             'internalFacesOnly true;\n\nbaffles\n{\n']
    for item in splits:
        if not item.split:
            continue
        lines.append(
            f'    {item.name}\n    {{\n'
            '        type        faceZone;\n'
            f'        zoneName    {item.face_zone};\n'
            '        owner\n        {\n'
            + _side(item.owner_patch, item.neighbour_patch, item.couple)
            + '        }\n        neighbour\n        {\n'
            + _side(item.neighbour_patch, item.owner_patch, item.couple)
            + '        }\n    }\n')
    lines.append('}\n')
    return ''.join(lines)


def couple_entries(splits) -> list[str]:
    """``createNonConformalCouplesDict`` entries, one per coupled split, in
    the form ``couplings.dictionary_text`` joins."""
    entries = []
    for item in splits:
        if not item.split or item.couple != COUPLE_NON_CONFORMAL:
            continue
        lines = [f'{item.name}\n{{\n']
        if item.region:
            lines.append(f'    region {item.region};\n')
        lines.append(
            f'    patches ({item.owner_patch} {item.neighbour_patch});\n'
            '    transform none;\n}\n')
        entries.append(''.join(lines))
    return entries


def steps(splits, region: str | None = None) -> list[tuple]:
    """``[(utility, arguments, dictionary name, dictionary text), ...]`` to
    run, in order, for the *splits* of one region.

    The arguments are relative to the case; the caller adds ``-case``. The
    non-conformal coupling is not here: every couple of the export goes
    into one ``createNonConformalCouplesDict`` (:func:`couple_entries`).

    For a surface with a face zone of its own (a fan, a porous jump)::

        split = FaceZoneSplit(name='fan', face_zone='fan',
                              owner_patch='fan_half0',
                              neighbour_patch='fan_half1',
                              couple=COUPLE_CYCLIC)
        steps(settle([split], {None: poly_mesh}))
    """
    splits = [item for item in splits if item.region == region]
    where = () if not region else ('-region', region)
    folder = 'system' if not region else f'system/{region}'
    found = []
    if any(item.makes_face_zone for item in splits):
        found.append(('createZones',
                      (*where, '-dict', f'{folder}/{FACE_ZONES_DICT}'),
                      f'{folder}/{FACE_ZONES_DICT}',
                      face_zones_dict(splits, region)))
    if any(item.split for item in splits):
        found.append(('createBaffles', where, f'{folder}/{BAFFLES_DICT}',
                      baffles_dict(splits, region)))
        if any(item.split and item.couple == COUPLE_NON_CONFORMAL
               for item in splits):
            found.append(('splitBaffles', where, '', ''))
    return found


# --------------------------------------------------------------------------- #
# What the utilities left on disk
# --------------------------------------------------------------------------- #

def _owner_cells(poly_mesh, patch: dict) -> tuple | None:
    """``(the cell of every face of *patch*, the mesh)``, or ``None`` when
    the mesh is in a form this cannot read."""
    try:
        from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh
        mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
    except Exception:  # noqa: BLE001
        return None
    start = int(patch.get('startFace') or 0)
    count = int(patch.get('nFaces') or 0)
    return [int(cell) for cell in mesh.owner[start:start + count]], mesh


def verify(splits, meshes: dict) -> list[dict]:
    """Check each split on disk and return its coupling record.

    Each record names the two patches by the relation's owner and neighbour
    (``owner_patch``/``neighbour_patch``), the region, the cell zone and the
    face zone, as the hand-off reads them. Raises :class:`ZoneSplitRefusal`
    when a utility ran and the mesh does not hold what was asked.
    """
    records = []
    for item in splits:
        poly_mesh = Path(meshes[item.region])
        label = item.extra.get('relation_name') or item.name
        face_zones = _zones(poly_mesh, 'faceZones')
        if item.cell_zone and not face_zones.get(item.face_zone):
            raise ZoneSplitRefusal(
                SPLIT_NOT_MADE,
                f'Interface {label}: OpenFOAM made its zones but the exported mesh '
                f'holds no faces in the face zone {item.face_zone} around '
                f'the cell zone {item.cell_zone}; the case is not exported '
                'as if it did.')
        coupled = {}
        if item.split:
            patches = _patches(poly_mesh)
            for patch in (item.owner_patch, item.neighbour_patch):
                if not int((patches.get(patch) or {}).get('nFaces') or 0):
                    raise ZoneSplitRefusal(
                        SPLIT_NOT_MADE,
                        f'Interface {label}: OpenFOAM split it but the '
                        f'exported mesh holds no faces in the patch {patch}; '
                        'the case is not exported as if it did.')
            if item.cell_zone:
                found = _owner_cells(poly_mesh, patches[item.owner_patch])
                if found is not None:
                    cells, mesh = found
                    zone = next((zone for zone in mesh.cell_zones
                                 if zone.name == item.cell_zone), None)
                    inside = set(int(label_) for label_ in zone.labels) \
                        if zone is not None else set()
                    wrong = [cell for cell in cells if cell not in inside]
                    if zone is None or wrong:
                        raise ZoneSplitRefusal(
                            SPLIT_NOT_MADE,
                            f'Interface {label}: after the split, '
                            f'{len(wrong)} of the {len(cells)} faces of the '
                            f'patch {item.owner_patch} do not lie on the '
                            f'cell zone {item.cell_zone}, so the two sides '
                            'of the interface are not the zone and the '
                            'cells around it; the case is not exported as '
                            'if they were.')
            if item.couple == COUPLE_NON_CONFORMAL:
                for patch in (item.owner_patch, item.neighbour_patch):
                    made = [name for name, entry in patches.items()
                            if str(entry.get('type')) == 'nonConformalCyclic'
                            and str(entry.get('originalPatch')) == patch]
                    if not made:
                        raise ZoneSplitRefusal(
                            SPLIT_NOT_MADE,
                            f'Interface {label}: OpenFOAM joined it '
                            'but the exported mesh holds no '
                            f'nonConformalCyclic patch made from {patch}; '
                            'the case is not exported as if it did.')
                    coupled[patch] = made[0]
            elif item.couple == COUPLE_CYCLIC:
                for patch, other in ((item.owner_patch, item.neighbour_patch),
                                     (item.neighbour_patch, item.owner_patch)):
                    entry = patches[patch]
                    if str(entry.get('type')) != 'cyclic' or str(
                            entry.get('neighbourPatch')) != other:
                        raise ZoneSplitRefusal(
                            SPLIT_NOT_MADE,
                            f'Interface {label}: OpenFOAM split it but the '
                            f'patch {patch} is not a cyclic patch coupled '
                            f'to {other}; the case is not exported as if it '
                            'were.')
        # The relation's own owner and neighbour: the zone's side is the
        # split's owner patch.
        on_zone, on_region = item.owner_patch, item.neighbour_patch
        for relation_id, name, zone_side in item.extra.get('relations') or [
                (item.relation_id, item.name, item.zone_side)]:
            owner, neighbour = ((on_zone, on_region) if zone_side == 'owner'
                                else (on_region, on_zone))
            records.append({
                'kind': RECORD_KIND, 'name': name,
                'relationId': relation_id,
                'form': 'nonConformal' if item.split else 'conformal',
                'couple': item.couple if item.split else COUPLE_NONE,
                'region': item.region, 'cell_zone': item.cell_zone,
                'face_zone': item.face_zone, 'zone_side': zone_side,
                'zone_patch': on_zone if item.split else '',
                'region_patch': on_region if item.split else '',
                'owner_patch': owner if item.split else '',
                'neighbour_patch': neighbour if item.split else '',
                'coupled_patches': coupled, 'purpose': item.purpose,
                'zone_uuid': str(item.extra.get('zone_uuid') or ''),
                'zone_body': str(item.extra.get('zone_body') or ''),
                'parent': str(item.extra.get('parent') or '')})
    return records


__all__ = ('FaceZoneSplit', 'ZoneSplitRefusal', 'COUPLE_NONE',
           'COUPLE_CYCLIC', 'COUPLE_NON_CONFORMAL', 'RECORD_KIND',
           'project_splits', 'utilities', 'settle', 'steps',
           'couple_entries', 'face_zones_dict', 'baffles_dict', 'verify',
           'changes_mesh', 'verify_pieces', 'resolve_cell_zone', 'word',
           'export_notes')
