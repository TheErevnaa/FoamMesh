"""The set-up data as a ``.foammesh`` carries it (Plan 55, R12, R14, R15).

The project holds the block as it was loaded and edited
(:mod:`setup_data`): its items name surfaces, bodies and pairs by FoamCAD id.
Here, for the exported mesh, each item

* names what it was exported as: a surface is ``[{region, patch}]``, a
  rotating part's zone ``{region, cellZone}``, a body its region;
* says what it names that is no longer in the case (``unresolved``);
* is held against the mesh (``check``): ``{'status': 'passed' | 'failed' |
  'notChecked', 'reason': ...}``.

A failed check stops nothing. It is a warning of the export, and the solver
application fills no field from that item.

Two steps, because they know different things: :func:`prepared` reads the
project (what is still in the case), :func:`finish` reads the manifest and
what was measured on the mesh.
"""
from __future__ import annotations

import math

from foammesh.core.import_export import handoff as v1
from foammesh.core.import_export import setup_data as sd

PASSED, FAILED, NOT_CHECKED = 'passed', 'failed', 'notChecked'

#: The item's links between :func:`prepared` and :func:`finish`.
_LINKS = '_links'
#: DP-7040. The face zones round a part whose solid was drawn in the case.
_FACES = '_faces'

#: How far, as a fraction of the mesh's diagonal, a point may be outside a
#: box and still be on it.
BOX_SLACK = 1e-4
#: A wall belongs to a zone when its box is inside the zone's, give or take
#: this fraction of the zone's diagonal (a meshed wall is not the CAD's).
WALL_SLACK = 0.02
#: The carried and the meshed normal of a flat surface agree within this.
NORMAL_DEGREES = 5.0
#: A symmetry patch lies in its plane within this fraction of the mesh's
#: diagonal.
PLANE_SLACK = 1e-3
#: The carried and the meshed volume of a region agree within this fraction.
VOLUME_FRACTION = 0.10
#: An interface is a surface of revolution when no more than this share of
#: its area faces along the turn, ...
REVOLUTION_SHARE = 0.05
#: ... and its own axis is no further from the part's than this fraction of
#: its radius.
REVOLUTION_OFFSET = 0.02
#: A zone's radius may pass its interface's largest by this fraction: the
#: corners of a meshed cylinder are on the circle, its faces are inside it.
RADIUS_FRACTION = 0.01


# --------------------------------------------------------------------------- #
# From the project
# --------------------------------------------------------------------------- #

def prepared(stored: dict, document, matrix=None) -> dict:
    """The ``setup`` block of *stored* for an export.

    FoamMesh's own record (what was sent, for the reset arrow) is left out,
    each item knows what it names, and *matrix* (what the mesh was moved by
    after it was made) is applied.
    """
    from foammesh.core.mesh.zone_names import (
        cell_zone_names, cell_zone_words)

    names = sd.CaseNames(document, stored)
    words = cell_zone_words(cell_zone_names(document))
    setup = sd.in_frame(stored.get('setup') or {}, matrix)
    for _item_id, section, item in sd.items({'setup': setup}):
        found = sd.links(section, item, names)
        for link in found:
            link['zone'] = words.get(link['name'], '')
        lost = sd.unresolved(section, item, names)
        if section == sd.PARTS:
            faces = drawn_zone_faces(document, item)
            if faces:
                item[_FACES] = faces
        for key in sd.PRIVATE:
            item.pop(key, None)
        if found:
            item[_LINKS] = found
        if lost:
            item['unresolved'] = lost
    return setup


# --------------------------------------------------------------------------- #
# What an item is in the exported mesh
# --------------------------------------------------------------------------- #

class _Mesh:
    """The manifest, read the ways the items need it."""

    def __init__(self, document: dict, details: dict, bodies: dict):
        self.document = document
        self.details = details or {}
        self.bodies = bodies or {}
        self.regions = {str(row.get('name')): row
                        for row in document.get('regions') or ()}
        self.patches = document.get('patches') or ()
        self.zones = document.get('zones') or ()
        self.relations = document.get('relations') or ()
        self.box = (document.get('meshDetails') or {}).get('boundingBox')
        self.su2 = (document.get('mesh') or {}).get('root') == 'su2'
        self.flat = (document.get('export') or {}).get(
            'dimensionality') not in (None, '3D')

    def patches_of(self, uuid: str) -> list[dict]:
        """The exported patches that come from the surface *uuid*, not the
        coupled ones the export laid on them."""
        found = [row for row in self.patches if any(
            str(source.get('patchUuid') or '') == uuid
            for source in row.get('sources') or ())]
        plain = [row for row in found if not row.get('auxiliary')
                 and not row.get('basedOn')]
        if plain or found:
            return plain or found
        # A side of a split zone interface names no source: its relation
        # says which surface each of its patches is.
        held = []
        for side in self._sides(uuid):
            held += [row for row in self.patches
                     if row.get('region') == side.get('region')
                     and row.get('name') == side.get('solverName')
                     and row not in held]
        return held

    def _sides(self, uuid: str) -> list[dict]:
        found = []
        for relation in self.relations:
            for key in ('owner', 'neighbour'):
                value = relation.get(key)
                for side in (value if isinstance(value, list) else [value]):
                    if isinstance(side, dict) and str(
                            side.get('patchUuid') or '') == uuid:
                        found.append(side)
        return found

    def internal(self, uuid: str) -> bool:
        """Whether the surface is faces inside the mesh: a face zone, or a
        side of a pair that shares its faces."""
        return any(zone.get('kind') == 'faceZone' and any(
            str(source.get('patchUuid') or '') == uuid
            for source in zone.get('sources') or ())
            for zone in self.zones) or bool(self._sides(uuid))

    def zone_of(self, link: dict) -> dict | None:
        """The cell zone the body *link* names is in the mesh, or ``None``."""
        uuid, name = link['uuid'], link['name']
        for relation in self.relations:
            block = relation.get('zoneInterface')
            if uuid and isinstance(block, dict) and str(
                    block.get('regionUuid') or '') == uuid:
                return self.zone(block.get('region'), _name(
                    block.get('cellZone')))
        names = _spellings(name)
        # DP-7808. The word the body was written as, when its name alone
        # does not say which of two zones it is.
        if any(zone.get('name') == link.get('zone') for zone in self.zones
               if zone.get('kind') == 'cellZone'):
            names = (link['zone'],)
        # The zone with cells: every region of a split mesh lists them all.
        return next((zone for zone in sorted(
            self.zones, key=lambda row: -(row.get('size') or 0))
            if zone.get('kind') == 'cellZone'
            and zone.get('name') in names), None)

    def zone(self, region, name) -> dict | None:
        return next((zone for zone in self.zones
                     if zone.get('kind') == 'cellZone'
                     and zone.get('region') == region
                     and zone.get('name') == name), None)

    def region_of(self, uuid: str, name: str) -> str | None:
        """The region a body is in the mesh, or ``None``."""
        known = self.bodies.get(uuid)
        for candidate in (known, *_spellings(name)):
            if candidate and candidate in self.regions:
                return candidate
        return next(iter(self.regions)) if len(self.regions) == 1 else None


def _name(value) -> str:
    return str((value.get('name') if isinstance(value, dict) else value)
               or '')


def _spellings(name) -> tuple:
    """*name* as the mesh may hold it: each mesher writes a name that is no
    OpenFOAM word in its own way."""
    from foammesh.core.export.poly_mesh_writer import _foam_name
    from foammesh.core.mesh.zone_names import cell_zone_word, region_word

    name = str(name or '')
    return (name, v1._foam_word(name), cell_zone_word(name),
            _foam_name(name), region_word(name)) if name else ()


def _ref(patch: dict) -> dict:
    return {'region': patch.get('region'), 'patch': patch.get('name')}


def _resolve(section: str, item: dict, links, mesh: _Mesh) -> list[dict]:
    """Write what *item* names as the mesh names it; the patches found."""
    by_role: dict[str, list] = {}
    for link in links:
        by_role.setdefault(link['role'], []).append(link)
    if not links and item.get('patchUuid') and isinstance(
            item.get('surface'), str):
        by_role['surface'] = [{'role': 'surface', 'what': 'surface',
                               'uuid': str(item['patchUuid']),
                               'name': str(item.get('surfaceName') or ''),
                               'gone': False}]
    patches: list[dict] = []
    for role in ('surface', 'walls', 'ground'):
        if role not in by_role:
            continue
        found = []
        for link in by_role[role]:
            if not link['gone']:
                found += [row for row in mesh.patches_of(link['uuid'])
                          if row not in found]
        item[role] = [_ref(row) for row in found]
        patches += found
    for link in by_role.get('interface', ()):
        item['interface'] = None if link['gone'] else link['uuid']
    for link in by_role.get('enclosure', ()):
        region = None if link['gone'] else mesh.region_of(link['uuid'],
                                                          link['name'])
        item['enclosure'] = {'region': region} if region else None
    if section == sd.JUMPS and item.get('relationId'):
        held = [name for name in (item.get('ownerPatch'),
                                  item.get('neighbourPatch')) if name]
        item['relation'] = item['relationId']
        if held:
            item['surface'] = [{'region': item.get('region'), 'patch': name}
                               for name in held]
    if section == sd.PARTS:
        _resolve_part(item, by_role.get('zone'), mesh)
    if section == sd.REGIONS and 'region' in by_role:
        _resolve_region(item, by_role['region'][0], mesh)
    return patches


def _resolve_part(item: dict, links, mesh: _Mesh) -> None:
    """``zone`` as ``{region, cellZone}``: the cell zone the part turns, with
    ``cellZone`` null when its body is a region of its own."""
    if not links:
        return
    link = links[0]
    zone = region = None
    if not link['gone']:
        zone = mesh.zone_of(link)
        region = (zone.get('region') if zone is not None
                  else mesh.region_of(link['uuid'], link['name']))
    item['zone'] = ({'region': region,
                     'cellZone': zone.get('name') if zone else None}
                    if region else None)
    if zone is not None and not isinstance(item.get('cellZone'), dict):
        # A part made by hand: its body's interface names no part.
        item['cellZone'] = {'name': zone.get('name'), 'id': zone.get('id')}
        item['region'] = item['regionName'] = zone.get('region')


def _resolve_region(item: dict, link: dict, mesh: _Mesh) -> None:
    """``region`` as the mesh's region name. A body that is a cell zone has
    no region of its own: it says ``zone`` as a rotating part does, and
    ``region`` null, so it is not read as the region round it."""
    if link['gone']:
        item['region'] = None
        return
    zone = (mesh.zone_of(link)
            if item.get('cellZone') else None)
    if zone is not None:
        item['region'] = None
        item['zone'] = {'region': zone.get('region'),
                        'cellZone': zone.get('name')}
        return
    item['region'] = mesh.region_of(link['uuid'], link['name'])


# --------------------------------------------------------------------------- #
# The checks (R14)
# --------------------------------------------------------------------------- #

class _Verdict:
    """What the parts of one item's check found."""

    def __init__(self):
        self.wrong: list[str] = []
        self.unknown: list[str] = []
        self.right = 0

    def that(self, good, wrong: str) -> None:
        if good:
            self.right += 1
        else:
            self.wrong.append(wrong)

    def skip(self, why: str) -> None:
        self.unknown.append(why)

    def record(self) -> dict:
        if self.wrong:
            return {'status': FAILED, 'reason': _sentence(self.wrong)}
        if self.unknown:
            return {'status': NOT_CHECKED, 'reason': _sentence(self.unknown)}
        if not self.right:
            return {'status': NOT_CHECKED,
                    'reason': 'There is nothing of it to check against the '
                              'mesh.'}
        return {'status': PASSED, 'reason': ''}


def _sentence(parts) -> str:
    text = '; '.join(dict.fromkeys(parts))
    return text[:1].upper() + text[1:] + '.'


def _vector(value) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return None
    try:
        return [float(part) for part in value]
    except (TypeError, ValueError):
        return None


def _is_unit(vector) -> bool:
    return vector is not None and math.isclose(
        math.sqrt(sum(part * part for part in vector)), 1.0, abs_tol=1e-6)


def _size(box) -> float:
    return math.dist(box['min'], box['max'])


def _grown(box, by: float) -> tuple[list, list]:
    return ([value - by for value in box['min']],
            [value + by for value in box['max']])


def _in_box(point, box, slack: float) -> bool:
    low, high = _grown(box, slack)
    return all(a <= value <= b for a, value, b in zip(low, point, high))


def line_meets_box(origin, direction, box, slack: float = 0.0) -> bool:
    """Whether the line (both ways) goes through *box*."""
    low, high = _grown(box, slack)
    near, far = -math.inf, math.inf
    for start, along, a, b in zip(origin, direction, low, high):
        if abs(along) < 1e-12:
            if not a <= start <= b:
                return False
            continue
        first, second = sorted(((a - start) / along, (b - start) / along))
        near, far = max(near, first), min(far, second)
    return near <= far


def _plane_meets_box(point, normal, box, slack: float) -> bool:
    centre = [(a + b) / 2.0 for a, b in zip(box['min'], box['max'])]
    reach = sum(abs(n) * (b - a) / 2.0
                for n, a, b in zip(normal, box['min'], box['max']))
    away = sum(n * (c - p) for n, c, p in zip(normal, centre, point))
    return abs(away) <= reach + slack


def _check_part(item, links, _patches, mesh: _Mesh, verdict) -> None:
    where = item.get('zone') if isinstance(item.get('zone'), dict) else None
    if mesh.su2:
        verdict.skip('an SU2 mesh holds no cell zones')
        return
    if where is None and not any(link['role'] == 'zone' for link in links):
        verdict.skip('it names no body of the case')
        return
    if where is None:
        verdict.that(False, 'the zone it turns is not in the exported mesh')
        return
    zone = (mesh.zone(where['region'], where['cellZone'])
            if where.get('cellZone') else None)
    if where.get('cellZone'):
        size = (zone or {}).get('cells', (zone or {}).get('size'))
        verdict.that(zone is not None and size != 0,
                     f'its cell zone {where["cellZone"]} has no cells')
    held = zone if zone is not None else mesh.regions.get(where['region'])
    box = (held or {}).get('boundingBox')
    origin, axis = _vector(item.get('origin')), _vector(item.get('axis'))
    verdict.that(origin is not None, 'it has no centre')
    verdict.that(_is_unit(axis), 'its axis is not a direction of length 1')
    if not box:
        verdict.skip('the size of its zone was not measured')
    elif origin is not None and _is_unit(axis):
        verdict.that(line_meets_box(origin, axis, box,
                                    BOX_SLACK * _size(box)),
                     'its axis does not pass through its zone')
    for link in links:
        if link['role'] != 'walls' or link['gone']:
            continue
        found = mesh.patches_of(link['uuid'])
        if not found:
            verdict.that(False, f'its wall {link["name"]} is no patch of '
                                'the exported mesh')
            continue
        for patch in found:
            own = (patch.get('geometry') or {}).get('boundingBox')
            if not own or not box:
                verdict.skip(f'its wall {patch["name"]} was not measured')
                continue
            slack = WALL_SLACK * _size(box)
            verdict.that(_in_box(own['min'], box, slack)
                         and _in_box(own['max'], box, slack),
                         f'its wall {patch["name"]} is not inside its zone')
    _check_interface(item, mesh, verdict)


def _check_interface(item, mesh: _Mesh, verdict) -> None:
    """Its interface is round about its axis, and the zone fits in it."""
    sides = interface_faces(item, mesh.relations)
    if not sides:
        verdict.skip('no interface round its zone was found')
        return
    largest = 0.0
    for region, kind, name in sides:
        key = _about_key(item, kind, name)
        held = ([mesh.details.get(region)] if region
                else list(mesh.details.values()))           # DP-7040
        found = next((((detail or {}).get('about') or {}).get(key)
                      for detail in held
                      if ((detail or {}).get('about') or {}).get(key)),
                     None)
        if not found or found.get('offShare') is None:
            verdict.skip(f'its interface {name} was not measured')
            continue
        largest = max(largest, found['maxRadius'])
        share = found['offShare']
        verdict.that(share <= REVOLUTION_SHARE,
                     f'its interface {name} is not round about its axis '
                     f'({100.0 * share:.3g} % of its area faces along the '
                     f'turn)')
        if found.get('offset') is not None and found.get('radius'):
            away = found['offset']
            verdict.that(away <= REVOLUTION_OFFSET * found['radius'],
                         f'the axis of its interface {name} is {away:.3g} m '
                         f'from its own (radius {found["radius"]:.3g} m)')
    radius = item.get('zoneRadius')
    if largest and isinstance(radius, (int, float)):
        verdict.that(radius <= (1.0 + RADIUS_FRACTION) * largest,
                     f'its zone radius {radius:.6g} m is larger than its '
                     f'interface ({largest:.6g} m)')


def _check_domain(item, _links, _patches, mesh: _Mesh, verdict) -> None:
    flow = _vector(item.get('flowAxis'))
    if item.get('flowAxis') is not None:
        verdict.that(_is_unit(flow),
                     'its flow axis is not a direction of length 1')
    centre = _vector((item.get('body') or {}).get('centre')
                     if isinstance(item.get('body'), dict) else None)
    if centre is not None:
        if mesh.box:
            verdict.that(_in_box(centre, mesh.box,
                                 BOX_SLACK * _size(mesh.box)),
                         "its body's centre is outside the mesh")
        else:
            verdict.skip('the mesh was not measured')


def _check_frame(item, _links, _patches, _mesh, verdict) -> None:
    if item.get('up') is not None:
        verdict.that(_is_unit(_vector(item.get('up'))),
                     'its up axis is not a direction of length 1')


def _facing(normal, patches, either_way: bool) -> str | None:
    """Whether *normal* is the normal of one of the flat *patches*: ``''``
    when it is, why not, and ``None`` when there is no flat patch."""
    best = None
    for patch in patches:
        geometry = patch.get('geometry') or {}
        own = _vector(geometry.get('normal'))
        if own is None or not geometry.get('planar'):
            continue
        cosine = max(-1.0, min(1.0, sum(a * b for a, b in zip(normal, own))))
        cosine = abs(cosine) if either_way else cosine
        best = max(best if best is not None else -1.0, cosine)
    if best is None:
        return None
    angle = math.degrees(math.acos(best))
    return '' if angle <= NORMAL_DEGREES else (
        f'its normal is {angle:.3g} degrees from the one of the mesh')


def _check_symmetry(item, links, patches, mesh: _Mesh, verdict) -> None:
    """Its patch is there, square to its normal, and lies in its plane."""
    _check_surface(item, links, patches, mesh, verdict, either_way=True)
    point, normal = _vector(item.get('planePoint')), _vector(
        item.get('planeNormal'))
    centres = [patch['geometry']['centre'] for patch in patches
               if (patch.get('geometry') or {}).get('planar')
               and _vector(patch['geometry'].get('centre'))]
    if point is None or not _is_unit(normal) or not centres or not mesh.box:
        return
    away = min(abs(sum(n * (c - p) for n, c, p in zip(normal, centre, point)))
               for centre in centres)
    verdict.that(away <= PLANE_SLACK * _size(mesh.box),
                 f'its patch is {away:.3g} m from its plane')


def _check_surface(item, links, patches, mesh: _Mesh, verdict,
                   either_way: bool = False) -> None:
    uuid = str(item.get('patchUuid') or next(
        (link['uuid'] for link in links if link['role'] == 'surface'), ''))
    if not uuid:
        verdict.skip('it names no surface of the case')
        return
    if not patches:
        if mesh.internal(uuid):
            verdict.skip('its faces are inside the mesh, where there is no '
                         'patch')
        else:
            verdict.that(False, 'it is no patch of the exported mesh')
        return
    verdict.that(True, '')
    normal = _vector(item.get('normal') or item.get('planeNormal'))
    # The one normal of a curved surface is a point's, not the surface's.
    if normal is None or item.get('surfaceType') not in (None, 'plane'):
        return
    if not any(patch.get('geometry') for patch in patches):
        verdict.skip('its patch was not measured')
        return
    said = _facing(normal, patches, either_way)
    if said is not None:
        verdict.that(not said, said)


def _check_jump(item, _links, _patches, mesh: _Mesh, verdict) -> None:
    relation = next((row for row in mesh.relations
                     if row.get('id') and row.get('id')
                     == item.get('relationId')
                     and row.get('jumpSurface')), None)
    if relation is None:
        verdict.that(False, 'the exported mesh holds no pair of patches for '
                            'it')
        return
    if relation.get('verification') == 'failed':
        verdict.that(False, str(relation.get('verificationReason')
                                or 'its two patches are not coupled')
                     .rstrip('.'))
    elif relation.get('verification') == 'verified' \
            and item.get('measured'):
        verdict.that(True, '')
    else:
        verdict.skip('its two patches were not measured')


def _check_region(item, links, _patches, mesh: _Mesh, verdict) -> None:
    if not any(link['role'] == 'region' for link in links) \
            and not item.get('regionUuid'):
        verdict.skip('it names no body of the case')
        return
    zone = item.get('zone')
    name = item.get('region')
    if isinstance(zone, dict):
        held = mesh.zone(zone['region'], zone['cellZone'])
        volume = (held or {}).get('volume')
    else:
        held = mesh.regions.get(str(name)) if name else None
        volume = (held or {}).get('volume')
        # The bodies that are a zone in this region are bodies of their own.
        for other in mesh.zones if held else ():
            if other.get('region') == name and other.get('kind') \
                    == 'cellZone' and other.get('purpose') in (
                        'rotating', 'porous'):
                part = other.get('volume')
                volume = (None if volume is None or part is None
                          else volume - part)
    verdict.that(held is not None,
                 'the exported mesh holds no region or zone for it')
    carried = item.get('volume')
    if held is None or not isinstance(carried, (int, float)) \
            or carried <= 0.0:
        return
    if mesh.flat:
        verdict.skip('a 2D or wedge mesh does not have the volume of the '
                     'model')
    elif volume is None:
        verdict.skip('its volume in the mesh was not measured')
    else:
        away = abs(volume - carried) / carried
        verdict.that(away <= VOLUME_FRACTION,
                     f'its volume in the mesh is {volume:.4g} m3 and in the '
                     f'model {carried:.4g} m3')


def _check_datum(item, _links, _patches, mesh: _Mesh, verdict) -> None:
    if not mesh.box:
        verdict.skip('the mesh was not measured')
        return
    slack = BOX_SLACK * _size(mesh.box)
    point = next((value for value in (
        _vector(item.get(key)) for key in ('position', 'point', 'origin'))
        if value is not None), None)
    if point is None:
        verdict.that(False, 'it has no position')
        return
    normal = _vector(item.get('normal'))
    along = _vector(item.get('direction') or item.get('axis'))
    if normal is not None and any(normal):
        inside = _plane_meets_box(point, normal, mesh.box, slack)
    elif along is not None and any(along):
        inside = line_meets_box(point, along, mesh.box, slack)
    else:
        inside = _in_box(point, mesh.box, slack)
    verdict.that(inside, 'it is outside the mesh')


_CHECKS = {sd.PARTS: _check_part, sd.DOMAIN: _check_domain,
           sd.FRAME: _check_frame, sd.SURFACES: _check_surface,
           sd.JUMPS: _check_jump, sd.REGIONS: _check_region,
           sd.SYMMETRY: _check_symmetry, sd.DATUMS: _check_datum}


# --------------------------------------------------------------------------- #
# The interface of a rotating part
# --------------------------------------------------------------------------- #

def drawn_zone_faces(document, part: dict) -> list[str]:
    """DP-7040. The face zones round a part whose solid was drawn in the
    case and left inside the mesh (an MRF zone): its surfaces, each written
    as a face zone of its own name. Empty for any other part."""
    key, row = sd._body_row(document, part)
    if key is None or sd._text((row or {}).get('cfdType')) != 'cellZone':
        return []
    rows = (document or {}).get('geometry') or {}
    return [sd._text(child.get('name')) for child in rows.values()
            if isinstance(child, dict)
            and sd._text(child.get('gType')) == 'surface'
            and str(child.get('volume')) == str(key)
            and sd._text(child.get('name'))
            and not sd._text(child.get('path'))]


def interface_faces(part: dict, relations) -> list[tuple[str, str, str]]:
    """``(region, 'patch' | 'faceZone', name)`` of the faces round *part*.

    The two patches of an interface that was split, the face zone of one
    that was left inside the mesh, or the patches of the pair when the part
    is a region of its own.
    """
    body = str(part.get('regionUuid') or '')
    zone = _name(part.get('cellZone'))
    pair = str(part.get('relationId') or '')
    for relation in relations or ():
        block = relation.get('zoneInterface')
        if isinstance(block, dict):
            own = str(block.get('regionUuid') or '')
            if not ((own and own == body) or (
                    not body and zone
                    and _name(block.get('cellZone')) == zone)):
                continue
            region = str(block.get('region') or '')
            split = [block.get(key) for key in ('zonePatch', 'regionPatch')]
            if all(split):
                return [(region, 'patch', str(name)) for name in split]
            name = _name(block.get('faceZone'))
            return [(region, 'faceZone', name)] if name else []
        if pair and str(relation.get('id') or '') == pair:
            found = []
            for key in ('owner', 'neighbour'):
                value = relation.get(key)
                found += [(str(side.get('region')), 'patch',
                           str(side['solverName']))
                          for side in (value if isinstance(value, list)
                                       else [value])
                          if isinstance(side, dict)
                          and side.get('solverName')]
            return found
    # DP-7040. A zone drawn in the case with no interface relation: its
    # surfaces are face zones, in whichever region the zone lies (``''``).
    return [('', 'faceZone', name) for name in part.get(_FACES) or ()]


def _about_key(part: dict, kind: str, name: str) -> str:
    return f'{part.get("id") or part.get("regionUuid")}|{kind}|{name}'


def about(setup: dict | None, relations) -> dict[str, list]:
    """``{region: [surface to hold against an axis]}``, for
    ``mesh_details.measure``: the interface of every rotating part."""
    wanted: dict[str, list] = {}
    parts = (setup or {}).get(sd.PARTS)
    for part in parts if isinstance(parts, list) else ():
        if not isinstance(part, dict):
            continue
        origin, axis = _vector(part.get('origin')), _vector(part.get('axis'))
        if origin is None or axis is None or not any(axis):
            continue
        for region, kind, name in interface_faces(part, relations):
            wanted.setdefault(region, []).append({
                'key': _about_key(part, kind, name), 'kind': kind,
                'name': name, 'origin': origin, 'axis': axis})
    return wanted


# --------------------------------------------------------------------------- #
# Into the manifest
# --------------------------------------------------------------------------- #

def finish(document: dict, *, details=None, bodies=None) -> None:
    """Resolve and check every item of ``document['setup']``.

    *document* is the version 2 manifest with everything but this done.
    *details* is what was measured by region, *bodies* ``{body id: region
    name}`` of the bodies that are a region of their own.
    """
    setup = document.get('setup') or {}
    mesh = _Mesh(document, details, bodies)
    warnings = document.setdefault('validation', {}).setdefault(
        'warnings', [])
    for _item_id, section, item in sd.items({'setup': setup}):
        links = item.pop(_LINKS, [])
        name = sd.title(section, item)
        if section not in (sd.PARTS, sd.DATUMS):
            # Named as on its page: a cell-zone body is not the region it
            # lies in.
            name = next((link['name'] for link in links if link.get('name')),
                        name)
        patches = _resolve(section, item, links, mesh)
        verdict = _Verdict()
        lost = item.get('unresolved') or []
        if section not in sd.SINGLE:
            for line in lost:
                verdict.that(False, line)
        if not verdict.wrong:
            _CHECKS[section](item, links, patches, mesh, verdict)
        item['check'] = verdict.record()
        item.pop(_FACES, None)
        said = None
        if item['check']['status'] == FAILED:
            said = item['check']['reason']
        elif lost:
            said = _sentence(lost)
        if said:
            line = (f'Set-up data, {sd.SECTIONS[section].lower()}'
                    + (f', {name}' if section not in sd.SINGLE else '')
                    + f': {said}')
            if line not in warnings:
                warnings.append(line)


# --------------------------------------------------------------------------- #
# What a zone is for (R15)
# --------------------------------------------------------------------------- #

ROTATING, POROUS, REGION = 'rotating', 'porous', 'region'
CELLS, REFINEMENT = 'cells', 'refinement'
INTERFACE, JUMP, SURFACE = 'interface', 'jump', 'surface'
#: Every purpose a zone of the manifest can have; null when FoamMesh did not
#: make the zone and the case does not say.
PURPOSES = (ROTATING, POROUS, REGION, CELLS, REFINEMENT, INTERFACE, JUMP,
            SURFACE)


def body_zones(document) -> dict[str, str]:
    """``{zone name: purpose}`` the project's own bodies and regions say.

    A region or a body meshed as one is ``region``; a volume a person made a
    cell zone is ``cells``; a refinement body of the model ``refinement``;
    a rotating or porous one its own word.
    """
    document = document if isinstance(document, dict) else {}
    found: dict[str, str] = {}
    for row in (document.get('region') or {}).values():
        if isinstance(row, dict) and row.get('name'):
            found.update(dict.fromkeys(_spellings(row['name']), REGION))
    stored = sd.read(document)
    roles = {str(body.get('regionUuid') or ''): str(body.get('role') or '')
             for body in (stored.get('bodies') or {}).values()
             if isinstance(body, dict)}
    from foammesh.core.geometry.zone_bodies import body_purposes
    from foammesh.core.mesh.zone_names import (
        cell_zone_names, cell_zone_words)

    turning = body_purposes(document)
    zones: dict[str, str] = {}
    for key, row in (document.get('geometry') or {}).items():
        if not isinstance(row, dict) or not row.get('name') \
                or sd._text(row.get('gType')) != 'volume':
            continue
        body = sd._text(row.get('regionUuid'))
        zone = sd._text(row.get('cfdType')) == 'cellZone'
        purpose = turning.get(str(key))
        if purpose is None and roles.get(body) == REFINEMENT:
            purpose = REFINEMENT
        found.update(dict.fromkeys(
            _spellings(row['name']),
            (purpose or CELLS) if zone else REGION))
        if zone:
            zones[sd._text(row['name'])] = purpose or CELLS
    # DP-7808. Bodies whose names make one word are zones of their own.
    for name, written in cell_zone_words(cell_zone_names(document)).items():
        if name in zones:
            found[written] = zones[name]
    return found


def zone_purposes(document: dict, named=None) -> None:
    """Give every zone of the manifest the purpose it was made for."""
    named = named or {}
    relations = document.get('relations') or ()
    regions = {str(row.get('name')) for row in document.get('regions') or ()}
    cells = {str(zone.get('name')) for zone in document.get('zones') or ()
             if zone.get('kind') == 'cellZone'}
    jumps, joins, names = set(), set(), {}
    for relation in relations:
        jump = isinstance(relation.get('jumpSurface'), dict)
        held = jumps if jump else joins
        block = relation.get('jumpSurface' if jump else 'zoneInterface')
        purpose = JUMP if jump else INTERFACE
        if isinstance(block, dict) and _name(block.get('faceZone')):
            names[_name(block['faceZone'])] = purpose
        names.setdefault(v1._foam_word(relation.get('name') or ''), purpose)
        for key in ('owner', 'neighbour'):
            value = relation.get(key)
            for side in value if isinstance(value, list) else [value]:
                if not isinstance(side, dict):
                    continue
                if side.get('patchUuid'):
                    held.add(str(side['patchUuid']))
                for word in (side.get('solverName'),
                             side.get('displayName')):
                    if word:
                        names.setdefault(v1._foam_word(word), purpose)
    bodies = regions | cells | set(named)
    for zone in document.get('zones') or ():
        zone.setdefault('purpose', None)
        if zone['purpose'] is not None:
            continue
        name = str(zone.get('name') or '')
        if zone.get('kind') == 'cellZone':
            zone['purpose'] = named.get(name) or (
                REGION if name in regions else None)
        elif zone.get('kind') == 'faceZone':
            own = {str(source.get('patchUuid') or '')
                   for source in zone.get('sources') or ()} - {''}
            if own & jumps:
                zone['purpose'] = JUMP
            elif own & joins:
                zone['purpose'] = INTERFACE
            elif name in names:
                zone['purpose'] = names[name]
            elif own:
                zone['purpose'] = SURFACE
            elif _between(name, bodies):
                # The Gmsh publisher's faces between two bodies.
                zone['purpose'] = INTERFACE


def _between(name: str, bodies) -> bool:
    parts = name.split('_to_')
    return any('_to_'.join(parts[:at]) in bodies
               and '_to_'.join(parts[at:]) in bodies
               for at in range(1, len(parts)))
