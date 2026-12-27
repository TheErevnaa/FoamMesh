"""Plan 54 W4 local-API routes: Geometry → Rotating or porous zone….

A plain remote control for the sheet's own controls:

* ``geometry.zone.read`` -- what the sheet shows: the solids a zone can be
  made of, the kinds, and the shapes the case's mesher can make a zone of;
* ``geometry.zone.create`` -- OK on the sheet. One undoable edit
  (``add zone``) writes the three things a person set by hand before: the
  solid (an existing one, or a new box, cylinder or sphere), its type
  *Cell zone*, and the role of its surfaces in the form the kind needs:

  ==========  ============================================================
  kind        surfaces of the solid
  ==========  ============================================================
  ``mrf``     internal faces: the cells inside are a zone, the mesh is
              continuous across its surface (a rotating frame of reference)
  ``porous``  internal faces, as ``mrf`` (a filter, a packed bed)
  ``sliding`` a non-conformal interface, the surface on both sides, between
              the zone and the region around it: the export makes the
              coupled pair of patches (a rotating mesh)
  ==========  ============================================================

Only the surfaces of the solid that lie inside the mesh, where another body
that is meshed or the space around the bodies is on their other side, take that
role (``core/geometry/zone_faces.py``). Its outer walls stay what they are.

The roles are planned and written by ``db/surface_authoring.py`` exactly as
the surface tab writes them, so the sheet and the tab cannot differ. No
speed, axis of rotation or resistance is stored: the mesh holds the zone
and the interface, and the solver set-up says what the zone does.

DP-7040. A rotating zone (``mrf`` or ``sliding``) of a cylinder also adds a
rotating part to the set-up data, in the same edit: its name, centre (the
middle of the axis), axis (``point1`` to ``point2``), zone radius and zone
height, tied to the solid (``bodyRow``). The hand-off then carries the part
with its cell zone, as it carries one from a FoamCAD model, and checks it
against the mesh. A part that names the solid already is left as it is (a
FoamCAD model's part wins); a box, a sphere or a solid of the model has no
axis to take, so no part is added and the answer says why: the person adds
one on the set-up page. Still no speed or direction is stored.
"""
from __future__ import annotations

from foammesh.core.facade import surface_intent_api as api
from foammesh.core.facade.errors import ValidationFailedError
from foammesh.core.facade.operations import OperationDescriptor
from foammesh.core.facade.policy import ImpactClass
from foammesh.core.facade.results import OperationResult
from foammesh.core.geometry import zone_faces
from foammesh.core.geometry.rows import add_primitive_surfaces
from foammesh.db import surface_authoring as authoring
from foammesh.db import surface_intent as model
from foammesh.core.import_export.setup_data import (
    items as sd_items, read as sd_read, write as sd_write)

MRF = 'mrf'
SLIDING = 'sliding'
POROUS = 'porous'
KINDS = (MRF, SLIDING, POROUS)
SHAPES = ('hex', 'cylinder', 'sphere')

#: The label each kind has on the sheet.
KIND_LABELS = {MRF: 'Rotating, frame of reference (MRF)',
               SLIDING: 'Rotating, sliding interface',
               POROUS: 'Porous'}

#: Why a Gmsh case makes a zone of a solid of the model only.
SHAPE_NEEDS_SNAPPY = (
    'On Gmsh a zone is a solid of the model: import it, or make it with '
    'Build solid…, then choose it here. A box, cylinder or sphere drawn here '
    'is a snappyHexMesh shape, which Gmsh does not read.')

_VECTOR = {'type': 'array', 'items': {'type': 'number'}, 'minItems': 3,
           'maxItems': 3}

_CREATE_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['kind'],
    'properties': {
        'kind': {'type': 'string', 'enum': list(KINDS)},
        'geometry_id': {'type': ['string', 'integer']},
        'shape': {'type': 'string', 'enum': list(SHAPES)},
        'name': {'type': 'string'},
        'point1': _VECTOR, 'point2': _VECTOR,
        'radius': {'type': 'number', 'exclusiveMinimum': 0},
    }}

OPERATIONS = (
    OperationDescriptor(
        'geometry.zone.read', 'Rotating or porous zone sheet', 'case',
        ImpactClass.READ,
        summary='What Geometry → Rotating or porous zone… shows: solids '
                '(each solid a zone can be made of, with its surfaces and '
                'whether it is a cell zone already), kinds (mrf, sliding, '
                'porous, with the label of each), shapes (the shapes the '
                'case\'s mesher can make a zone of: hex, cylinder, sphere on '
                'snappyHexMesh, none on Gmsh) and shape_note (why none).',
        parameters_schema={'type': 'object', 'additionalProperties': False,
                           'properties': {}}),
    OperationDescriptor(
        'geometry.zone.create', 'Add a rotating or porous zone', 'case',
        ImpactClass.REVERSIBLE_EDIT, reversible=True, recovery='undo',
        summary='OK on Geometry → Rotating or porous zone…, in one undoable '
                'edit (history.undo). kind is mrf, sliding or porous. The '
                'solid is geometry_id (a volume of the case) or a new shape '
                '(hex with point1 = minimum and point2 = maximum; cylinder '
                'with point1 and point2 on its axis and radius; sphere with '
                'point1 = centre and radius; metres) named name; a new '
                'shape is refused on Gmsh. The solid becomes a cell zone. '
                'Its surfaces inside the mesh become internal faces (mrf, '
                'porous) or a non-conformal interface between the zone and '
                'the region around it, the surface on both sides (sliding); '
                'the walls it has at the outside of the mesh stay walls. '
                'An interface it has with another solid stays an interface; '
                'sliding makes it part of the sliding one. '
                'Returns '
                'geometry_id, surfaces, kind, rotating_part and '
                'surface_issues (what is still unresolved or not buildable '
                'on the configured route). An mrf or sliding zone '
                'of a cylinder also adds a rotating part to the set-up data '
                '(name, centre, axis, zone radius and height, tied to the '
                'solid), which the hand-off to FoamFlow / SU2Flow carries; '
                'rotating_part says {added, item_id} or why none was added '
                '(a box, sphere or model solid has no axis to take; a part '
                'for the solid is there already).',
        parameters_schema=_CREATE_SCHEMA),
)


def _refuse(code: str, message: str, **details) -> ValidationFailedError:
    return ValidationFailedError(message, details={
        'error': 'zone_refused', 'code': code, **details})


def _text(value) -> str:
    return model._text(value)


def _rows(document) -> list:
    return model._sorted_items(document.get('geometry') or {})


def solids(document) -> list[dict]:
    """The solids a zone can be made of, in the order the tree lists them."""
    found = []
    rows = _rows(document)
    for key, row in rows:
        if not isinstance(row, dict) or _text(row.get('gType')) != 'volume':
            continue
        found.append({
            'geometry_id': str(key), 'name': _text(row.get('name')),
            'shape': _text(row.get('shape')),
            'cell_zone': _text(row.get('cfdType')) == 'cellZone',
            'surfaces': [str(other) for other, child in rows
                         if isinstance(child, dict)
                         and _text(child.get('gType')) == 'surface'
                         and str(child.get('volume')) == str(key)]})
    return found


def shapes_for(engine_id) -> tuple:
    """The shapes the sheet offers on the case's mesher.

    The engine says whether it zones a shape drawn in the case
    (``zones_drawn_shapes``); a case with no mesher chosen yet is offered
    them, and the mesher that cannot is refused at the press.
    """
    from foammesh.core.engine import ENGINE_REGISTRY

    if not str(engine_id or ''):
        return SHAPES
    try:
        engine = ENGINE_REGISTRY.get(str(engine_id))
    except LookupError:
        return SHAPES
    return SHAPES if getattr(engine, 'zones_drawn_shapes', False) else ()


def surface_edit(kind: str, volume_key) -> authoring.SurfaceEdit:
    """What *kind* makes of one surface of the solid *volume_key*."""
    if kind == SLIDING:
        return authoring.SurfaceEdit(
            role=model.NON_CONFORMAL, partner=authoring.SHARED,
            own_region=model.region_ref(volume_key),
            partner_region=model.SURROUNDING_REGION)
    return authoring.SurfaceEdit(role=model.INTERNAL)


def make_zone(session, data, key, kind) -> None:
    """Give the surfaces of the solid *key* what *kind* asks of them.

    DP-8960. An interface the solid has with another body stays one: the flow
    goes through it and it bounds the zone (``zone_bodies``). A sliding zone
    has one interface all round it, which its joined faces become part of.
    """
    walls = outer_walls(session, data, key)
    joined = zone_faces.interfaces_of(data.data(), key)
    for surface in zone_faces.bounding_surfaces(data.data(), key):
        role = _text(data.data()['geometry'][surface].get('surfaceRole'))
        if surface in joined and kind != SLIDING:
            continue
        if surface not in walls:
            api.write(data, [surface], surface_edit(kind, key))
        elif role in (model.INTERNAL, model.NON_CONFORMAL):
            # What a zone made before of a wall there is no mesh behind.
            api.write(data, [surface],
                      authoring.SurfaceEdit(role=model.EXTERNAL))


def outer_walls(session, data, key) -> set[str]:
    """DP-8944. The surfaces of the solid *key* that are walls of the mesh
    and stay so when it is made a zone."""
    from foammesh.core.engine.interface_intent import cuts_one_side
    from foammesh.core.facade.facade import _session_engine

    return zone_faces.outer_walls(
        data, data.data(), key,
        seeded=cuts_one_side(_session_engine(session)))


def _vector(parameters, name, shape):
    value = parameters.get(name)
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or not all(isinstance(item, (int, float))
                       and not isinstance(item, bool) for item in value)):
        raise _refuse('needs_' + name,
                      f'a {shape} needs {name}: three numbers, in metres')
    return [float(item) for item in value]


def _radius(parameters, shape):
    value = parameters.get('radius')
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not value > 0):
        raise _refuse('needs_radius',
                      f'a {shape} needs a radius above 0, in metres')
    return float(value)


def _shape_values(parameters, shape) -> dict:
    """The stored values of a new shape, or a refusal naming what is wrong."""
    values = {}
    point1 = _vector(parameters, 'point1', shape)
    if shape == 'sphere':
        values['radius'] = _radius(parameters, shape)
    else:
        point2 = _vector(parameters, 'point2', shape)
        if shape == 'hex':
            if not all(high > low for low, high in zip(point1, point2)):
                raise _refuse(
                    'box_is_flat', 'the box maximum must be above its '
                    'minimum in X, Y and Z')
        else:
            if point1 == point2:
                raise _refuse(
                    'axis_has_no_length', 'the two axis points of the '
                    'cylinder are the same point')
            values['radius'] = _radius(parameters, shape)
        for axis, value in zip('xyz', point2):
            values[f'point2/{axis}'] = value
    for axis, value in zip('xyz', point1):
        values[f'point1/{axis}'] = value
    return values


def _new_solid(session, data, parameters) -> str:
    from foammesh.core.facade.facade import _session_engine

    shape = str(parameters.get('shape') or '')
    if shape not in SHAPES:
        raise _refuse('needs_solid', 'choose a solid of the case '
                      '(geometry_id) or a shape: ' + ', '.join(SHAPES))
    if shape not in shapes_for(_session_engine(session)):
        raise _refuse('shape_needs_snappy', SHAPE_NEEDS_SNAPPY)
    name = str(parameters.get('name') or '').strip()
    if not name or ' ' in name:
        raise _refuse('needs_name', 'the zone needs a name without spaces')
    document = data.data()
    if any(isinstance(row, dict) and _text(row.get('name')) == name
           for _key, row in _rows(document)):
        raise _refuse('name_taken', f'geometry "{name}" already exists',
                      name=name)
    values = _shape_values(parameters, shape)
    volume = data.newElement('geometry')
    volume.setValue('gType', 'volume')
    volume.setValue('name', name)
    volume.setValue('shape', shape)
    volume.setValue('cfdType', 'cellZone')
    for path, value in values.items():
        volume.setValue(path, str(value))
    key = data.addElement('geometry', volume)
    add_primitive_surfaces(data, key, name, shape)
    return str(key)


ROTATING_KINDS = (MRF, SLIDING)


def _cylinder(row) -> dict | None:
    """``{point1, point2, radius}`` of a drawn cylinder row, else ``None``."""
    if not isinstance(row, dict) or _text(row.get('shape')) != 'cylinder':
        return None
    try:
        points = [[float((row.get(name) or {})[axis]) for axis in 'xyz']
                  for name in ('point1', 'point2')]
        radius = float(row.get('radius'))
    except (KeyError, TypeError, ValueError):
        return None
    if points[0] == points[1] or not radius > 0:
        return None
    return {'point1': points[0], 'point2': points[1], 'radius': radius}


def part_of_cylinder(name: str, cylinder: dict) -> dict:
    """The set-up values of a rotating part that turns *cylinder*."""
    import math

    low, high = cylinder['point1'], cylinder['point2']
    along = [b - a for a, b in zip(low, high)]
    length = math.sqrt(sum(value * value for value in along))
    return {'name': name,
            'origin': [(a + b) / 2.0 for a, b in zip(low, high)],
            'axis': [value / length for value in along],
            'zoneRadius': cylinder['radius'], 'zoneHeight': length}


def add_rotating_part(data, key: str, kind: str) -> dict:
    """DP-7040. Add the rotating part a rotating zone of a cylinder is.

    Answers ``{'added': bool, 'item_id' or 'reason'}``.
    """
    from foammesh.core.facade.plan48.setup_routes import _body
    from foammesh.core.import_export import setup_data as sd

    if kind not in ROTATING_KINDS:
        return {'added': False, 'reason': 'a porous zone turns nothing'}
    document = data.data()
    row = (document.get('geometry') or {}).get(str(key))
    name = _text((row or {}).get('name'))
    stored = sd.read(document)
    body = _body(document, key)
    for _item_id, section, item in sd.items(stored):
        if section == sd.PARTS and (
                str(item.get('bodyRow') or '') == str(key)
                or (body['regionUuid'] and str(item.get('regionUuid') or '')
                    == body['regionUuid'])):
            return {'added': False, 'item_id': _item_id,
                    'reason': f'the set-up data has a rotating part for '
                              f'{name} already'}
    cylinder = _cylinder(row)
    if cylinder is None:
        return {'added': False,
                'reason': f'{name} is not a cylinder drawn in the case, so '
                          'its axis is not known: add its rotating part on '
                          'the set-up page'}
    try:
        item_id = sd.add(stored, 'rotatingPart',
                         part_of_cylinder(name, cylinder), body=body)
    except sd.SetupDataError as error:
        return {'added': False, 'reason': error.message}
    sd.write(data, stored)
    return {'added': True, 'item_id': item_id}


def _existing_solid(data, key) -> str:
    key = str(key)
    row = (data.data().get('geometry') or {}).get(key)
    if not isinstance(row, dict):
        raise _refuse('no_such_solid', f'geometry {key} does not exist',
                      geometry_id=key)
    if _text(row.get('gType')) != 'volume':
        raise _refuse('not_a_solid',
                      f'{_text(row.get("name")) or key} is a surface: a '
                      'zone is made of a solid', geometry_id=key)
    return key


def _refuse_for_su2(session, data, key, kind) -> None:
    """DP-9280. Refuse at OK what the SU2 run refuses later: an SU2 mesh has
    no cell zone, so no kind of zone reaches it."""
    from foammesh.core.engine.registry import configured_target_solver
    from foammesh.core.geometry.zone_bodies import su2_refusal

    try:
        target = str(configured_target_solver(session.state.db) or '')
    except Exception:       # noqa: BLE001 - no target chosen is not SU2
        return
    if target.lower() != 'su2':
        return
    name = _text(((data.data().get('geometry') or {}).get(key) or {})
                 .get('name')) or key
    reason, remedy = su2_refusal([name], rotating=kind in ROTATING_KINDS)
    raise _refuse('su2_has_no_cell_zone', f'{reason}. {remedy}',
                  geometry_id=str(key))


def handlers():
    def read(session, command):
        from foammesh.core.facade.facade import _session_engine

        engine_id = _session_engine(session)
        offered = shapes_for(engine_id)
        return OperationResult(
            'accepted', command.operation, session.revisions, payload={
                'solids': solids(session.state.checkout().data()),
                'kinds': [{'kind': kind, 'label': KIND_LABELS[kind]}
                          for kind in KINDS],
                'shapes': list(offered),
                'shape_note': '' if offered else SHAPE_NEEDS_SNAPPY})

    def create(session, command):
        from foammesh.core.facade.facade import (
            _publish_verdict_staleness, _source, _with_surface_issues,
            refuse_locked_edit)

        session.require_writable()
        parameters = dict(command.parameters or {})
        kind = str(parameters.get('kind') or '')
        if kind not in KINDS:
            raise _refuse('unknown_kind',
                          'kind is one of ' + ', '.join(KINDS))
        chosen = parameters.get('geometry_id')
        if chosen not in (None, '') and parameters.get('shape'):
            raise _refuse('solid_or_shape', 'give geometry_id (a solid of '
                          'the case) or shape (a new one), not both')
        data, before = session.state.checkout(), None
        if chosen in (None, ''):
            key = _new_solid(session, data, parameters)
        else:
            key = _existing_solid(data, chosen)
            # A zone made again starts from what the solid was before it.
            session.zone_roles.undone(data, key)
            before = session.zone_roles.held(data.data())
            data.setValue(f'geometry/{key}/cfdType', 'cellZone')
        _refuse_for_su2(session, data, key, kind)            # DP-9280
        surfaces = next(row['surfaces'] for row in solids(data.data())
                        if row['geometry_id'] == key)
        if not surfaces:
            raise _refuse('solid_has_no_surface',
                          'this solid has no surface to make the zone '
                          'boundary of', geometry_id=key)
        make_zone(session, data, key, kind)
        part = add_rotating_part(data, key, kind)            # DP-7040
        refuse_locked_edit(session, data)
        transaction = session.state.commit(
            data, action='add zone', source=_source(command.source),
            target=f'geometry.items/{key}',
            reason=f'actor={command.actor.id}')
        moved = str(data.remappedKey('geometry', key))
        if before is not None:                              # DP-8943
            session.zone_roles.made(key, before, session.zone_roles.held(
                session.state.db.data()))
        if part.get('added') and moved != str(key):
            # The solid was renumbered at the commit: the part follows it.
            follow = session.state.checkout()
            stored = sd_read(follow.data())
            for _id, section, item in sd_items(stored):
                if str(item.get('bodyRow') or '') == str(key):
                    item['bodyRow'] = moved
            sd_write(follow, stored)
            session.state.commit(follow, action='add zone',
                                 source=_source(command.source),
                                 target=f'geometry.items/{moved}',
                                 reason=f'actor={command.actor.id}')
        key = moved
        surfaces = [str(data.remappedKey('geometry', surface))
                    for surface in surfaces]
        latest = session.latest_change_set()
        changed = tuple(f'geometry.items/{item}'
                        for item in (key, *surfaces))
        _publish_verdict_staleness(session, ('mesh', 'quality'), changed)
        result = OperationResult(
            'accepted', command.operation, session.revisions,
            payload={'geometry_id': key, 'surfaces': surfaces, 'kind': kind,
                     'rotating_part': part,
                     'transaction_id': transaction.tx_id,
                     'change_set_id': (latest['change_set_id'] if latest
                                       else None)},
            changed_fields=changed, invalidated_outputs=('mesh', 'quality'))
        return _with_surface_issues(session, result, surfaces)

    return {'geometry.zone.read': read, 'geometry.zone.create': create}


__all__ = ('OPERATIONS', 'handlers', 'KINDS', 'SHAPES', 'KIND_LABELS',
           'solids', 'shapes_for', 'surface_edit', 'SHAPE_NEEDS_SNAPPY')
