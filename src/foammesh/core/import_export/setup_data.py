"""The set-up data a case carries: read, edited, moved (Plan 55, DP-6668).

A FoamCAD load keeps the model's ``setup`` block in the project
(``setupData/document``): its rotating parts, domain, surfaces, jump
surfaces, regions, symmetry planes and datums, in metres and in the frame of
the geometry. A person can read and change every value of it, add a rotating
part or a datum by hand in a case that came from no FoamCAD model, and move
the geometry without the block going wrong. This module is all of that on
the stored document, with no Qt and no facade.

* **The field table** (:data:`FIELDS`) says what each value is. Everything
  else follows from it: what the page shows, what an edit accepts, and how a
  value follows a move of the geometry.
* **An edited item keeps what was sent** (``sent``, by field), so a value can
  be reset. It moves with the item, and the export leaves it out.
* **An item is unresolved** when the surface, body or pair it names is no
  longer in the case. That is worked out each time it is read, never stored.

No speed, direction of rotation, motion, gravity or other solver value is
held here, and :func:`edit` takes no field that is not in the table.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import math
import uuid

import numpy as np

from foammesh.core.geometry import moves

SETUP_VERSION = 1
FOAMCAD = 'foamcad'
BY_HAND = 'foammesh'

# -- what a value is --------------------------------------------------------- #

POINT = 'point'            # three coordinates, metres
DIRECTION = 'direction'    # a unit vector that turns with the model
NORMAL = 'normal'          # a unit vector normal to a surface
BOX = 'box'                # {'min': point, 'max': point}
LENGTH = 'length'
AREA = 'area'
VOLUME = 'volume'
MASS = 'mass'              # follows the volume: the density is the model's
DENSITY = 'density'
INERTIA = 'inertia'        # a 3x3 tensor
RATIO = 'ratio'
COUNT = 'count'
TEXT = 'text'
CHOICE = 'choice'

#: How a number of each kind follows a uniform scale: its power of length.
_POWER = {LENGTH: 1, AREA: 2, VOLUME: 3, MASS: 3, DENSITY: 0, RATIO: 0}
_UNITS = {POINT: 'm', BOX: 'm', LENGTH: 'm', AREA: 'm2', VOLUME: 'm3',
          MASS: 'kg', DENSITY: 'kg/m3', INERTIA: 'kg m2'}


@dataclass(frozen=True)
class Field:
    """One value of an item: its key (``a.b`` inside a dictionary), its
    label, what it is, and the words it may be when it is a choice."""

    key: str
    label: str
    kind: str
    choices: tuple = ()
    #: Shown, not edited: the value is set by another control, or it is what
    #: the model's shape is rather than a number of it.
    read_only: bool = False

    @property
    def unit(self) -> str:
        return _UNITS.get(self.kind, '')


DOMAIN, FRAME = 'domain', 'frame'
PARTS, SURFACES, JUMPS = 'rotatingParts', 'surfaces', 'jumpSurfaces'
REGIONS, SYMMETRY, DATUMS = 'regions', 'symmetry', 'datums'

#: The sections in the order the page lists them, with their titles.
SECTIONS = {
    PARTS: 'Rotating parts', DOMAIN: 'Domain', FRAME: 'Up axis',
    SURFACES: 'Surfaces', JUMPS: 'Jump surfaces', REGIONS: 'Regions',
    SYMMETRY: 'Symmetry planes', DATUMS: 'Points and planes'}
#: The sections that are one item, not a list.
SINGLE = (DOMAIN, FRAME)

DATUM_POINT, DATUM_PLANE, DATUM_FRAME = 'point', 'plane', 'frame'

FIELDS = {
    PARTS: (
        Field('name', 'Name', TEXT),
        Field('origin', 'Centre', POINT),
        Field('axis', 'Axis', DIRECTION),
        Field('bladeCount', 'Blades', COUNT),
        Field('bladeHand', 'Blade hand', CHOICE, ('right', 'left')),
        Field('diameter', 'Diameter', LENGTH),
        Field('tipRadius', 'Tip radius', LENGTH),
        Field('hubRadius', 'Hub radius', LENGTH),
        Field('zoneRadius', 'Zone radius', LENGTH),
        Field('zoneHeight', 'Zone height', LENGTH)),
    DOMAIN: (
        Field('flowAxis', 'Flow axis', DIRECTION),
        Field('bounds', 'Bounds', BOX),
        Field('body.centre', 'Body centre', POINT),
        Field('body.extentAlongFlow', 'Body length', LENGTH),
        Field('body.projectedArea', 'Body frontal area', AREA),
        Field('body.blockageRatio', 'Blockage ratio', RATIO)),
    FRAME: (
        Field('up', 'Up', DIRECTION),
        Field('handedness', 'Handedness', CHOICE, ('right', 'left'))),
    SURFACES: (
        Field('surfaceType', 'Shape', TEXT, read_only=True),
        Field('area', 'Area', AREA),
        Field('centre', 'Centre', POINT),
        Field('normal', 'Normal', NORMAL),
        Field('axis', 'Axis', DIRECTION),
        Field('radius', 'Radius', LENGTH),
        Field('perimeter', 'Perimeter', LENGTH),
        Field('hydraulicDiameter', 'Hydraulic diameter', LENGTH),
        Field('boundingBox', 'Bounding box', BOX)),
    JUMPS: (
        Field('kind', 'Kind', TEXT, read_only=True),
        Field('thickness', 'Thickness', LENGTH),
        Field('area', 'Area', AREA),
        Field('centre', 'Centre', POINT),
        Field('normal', 'Normal', NORMAL)),
    REGIONS: (
        Field('regionType', 'Type', TEXT, read_only=True),
        Field('insidePoint', 'Inside point', POINT, read_only=True),
        Field('material', 'Material', TEXT),
        Field('density', 'Density', DENSITY),
        Field('mass', 'Mass', MASS),
        Field('volume', 'Volume', VOLUME),
        Field('centre', 'Centre', POINT),
        Field('boundingBox', 'Bounding box', BOX),
        Field('inertia', 'Inertia', INERTIA, read_only=True)),
    SYMMETRY: (
        Field('planePoint', 'Point', POINT),
        Field('planeNormal', 'Normal', NORMAL)),
}
_DATUM_FIELDS = {
    DATUM_POINT: (Field('name', 'Name', TEXT),
                  Field('position', 'Position', POINT)),
    DATUM_PLANE: (Field('name', 'Name', TEXT),
                  Field('point', 'Point', POINT),
                  Field('normal', 'Normal', NORMAL)),
    DATUM_FRAME: (Field('name', 'Name', TEXT),
                  Field('origin', 'Origin', POINT),
                  Field('e1', 'First axis', DIRECTION),
                  Field('e2', 'Second axis', DIRECTION)),
}
#: A datum of a kind this build does not know is read by the keys it has, so
#: that it still moves with the model.
_ANY_DATUM = (
    Field('name', 'Name', TEXT), Field('position', 'Position', POINT),
    Field('point', 'Point', POINT), Field('origin', 'Origin', POINT),
    Field('normal', 'Normal', NORMAL),
    Field('direction', 'Direction', DIRECTION),
    Field('axis', 'Axis', DIRECTION), Field('e1', 'First axis', DIRECTION),
    Field('e2', 'Second axis', DIRECTION))

#: The keys of an item that name something of the model by its FoamCAD id.
REFERENCES = {PARTS: ('zone', 'interface', 'walls'),
              DOMAIN: ('enclosure', 'ground'), SURFACES: ('surface',),
              JUMPS: ('surface',), REGIONS: ('region',),
              SYMMETRY: ('surface',), DATUMS: (), FRAME: ()}

#: What :func:`add` can make, and the section each goes in.
ADD_KINDS = {'rotatingPart': PARTS, 'point': DATUMS, 'plane': DATUMS,
             'domain': DOMAIN, 'frame': FRAME}

#: The keys of an item that are FoamMesh's own record, not the model's data.
#: The export leaves them out.
PRIVATE = ('sent', 'bodyRow')
#: The keys of the stored document this module keeps, beside the load's own.
_MOVED, _REMOVED = 'moved', 'removed'

#: Two values that differ by less than this fraction are one value.
SAME = 1e-9


class SetupDataError(Exception):
    """The set-up data cannot be changed that way. ``code`` is stable."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


# --------------------------------------------------------------------------- #
# The stored document
# --------------------------------------------------------------------------- #

def read(document) -> dict:
    """The stored set-up document of project *document* (``{}`` if none)."""
    held = (document or {}).get('setupData') if isinstance(
        document, dict) else None
    text = (held or {}).get('document') if isinstance(held, dict) else ''
    if not text:
        return {}
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write(data, stored: dict) -> None:
    """Put *stored* back into the project *data* (a checked-out document)."""
    data.setValue('setupData/version', SETUP_VERSION)
    data.setValue('setupData/document', json.dumps(
        stored, sort_keys=True, ensure_ascii=False))


def block(stored: dict) -> dict:
    """The ``setup`` block of *stored*, made when there is none."""
    held = stored.get('setup')
    if not isinstance(held, dict):
        held = stored['setup'] = {'version': SETUP_VERSION}
    return held


def fields(section: str, item=None) -> tuple:
    """The fields of one item of *section*."""
    if section == DATUMS:
        item = item or {}
        known = _DATUM_FIELDS.get(str(item.get('kind') or ''))
        # `origin` is also the word the load writes for where an item came
        # from, so a key counts only when it holds what the field is.
        return known or tuple(
            entry for entry in _ANY_DATUM
            if entry.key == 'name' or isinstance(item.get(entry.key), list))
    return FIELDS.get(section, ())


def field(section: str, item, key: str) -> Field | None:
    return next((entry for entry in fields(section, item)
                 if entry.key == key), None)


def get(item, key: str):
    """The value at ``a.b`` of *item*, or ``None``."""
    for part in key.split('.'):
        if not isinstance(item, dict):
            return None
        item = item.get(part)
    return item


def put(item: dict, key: str, value) -> None:
    *parents, last = key.split('.')
    for part in parents:
        held = item.get(part)
        if not isinstance(held, dict):
            held = item[part] = {}
        item = held
    item[last] = value


def item_key(section: str, item: dict, index: int = 0) -> str:
    """What identifies *item* in its section, across edits and re-imports."""
    if section in SINGLE:
        return section
    own = item.get('id')
    if not own:
        own = next((item.get(name) for name in REFERENCES.get(section, ())
                    if isinstance(item.get(name), str) and item.get(name)),
                   None)
    return str(own or item.get('patchUuid') or f'#{index}')


def items(stored: dict):
    """``(item id, section, item)`` of everything the block holds."""
    held = (stored or {}).get('setup')
    if not isinstance(held, dict):
        return
    for section in SECTIONS:
        value = held.get(section)
        if section in SINGLE:
            if isinstance(value, dict):
                yield section, section, value
            continue
        for index, item in enumerate(value if isinstance(value, list)
                                     else ()):
            if isinstance(item, dict):
                yield (f'{section}/{item_key(section, item, index)}',
                       section, item)


def find(stored: dict, item_id: str) -> tuple[str, dict]:
    for found, section, item in items(stored):
        if found == str(item_id):
            return section, item
    raise SetupDataError('no_such_item',
                         f'The case holds no set-up item {item_id}.',
                         item=str(item_id))


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #

def _number(value, name: str, *, above=None, least=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        raise SetupDataError('not_a_number', f'{name} must be a number.',
                             field=name)
    value = float(value)
    if above is not None and not value > above:
        raise SetupDataError('out_of_range',
                             f'{name} must be above {above:g}.', field=name)
    if least is not None and not value >= least:
        raise SetupDataError('out_of_range',
                             f'{name} must be {least:g} or more.', field=name)
    return value


def _three(value, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise SetupDataError('not_three_numbers',
                             f'{name} must be three numbers.', field=name)
    return [_number(part, name) for part in value]


def checked(entry: Field, value):
    """*value* as field *entry* stores it. ``None`` clears the field.

    Raises :class:`SetupDataError` with a sentence a person can act on.
    """
    name, kind = entry.label, entry.kind
    if value is None:
        return None
    if kind == POINT:
        return _three(value, name)
    if kind in (DIRECTION, NORMAL):
        vector = _three(value, name)
        length = math.sqrt(sum(part * part for part in vector))
        if length < 1e-12:
            raise SetupDataError('zero_direction',
                                 f'{name} cannot be 0, 0, 0.', field=name)
        return [part / length for part in vector]
    if kind == BOX:
        if not isinstance(value, dict) or set(value) != {'min', 'max'}:
            raise SetupDataError('not_a_box', f'{name} must be a minimum and '
                                 'a maximum.', field=name)
        box = {key: _three(value[key], name) for key in ('min', 'max')}
        if any(low > high for low, high in zip(box['min'], box['max'])):
            raise SetupDataError(
                'box_is_inside_out', f'{name}: the maximum must not be below '
                'the minimum in X, Y or Z.', field=name)
        return box
    if kind in (LENGTH, DENSITY):
        return _number(value, name, above=0.0)
    if kind in (AREA, VOLUME, MASS, RATIO):
        return _number(value, name, least=0.0)
    if kind == COUNT:
        number = _number(value, name, least=1.0)
        if number != int(number):
            raise SetupDataError('not_whole', f'{name} must be a whole '
                                 'number.', field=name)
        return int(number)
    if kind == CHOICE:
        if value not in entry.choices:
            raise SetupDataError(
                'not_a_choice', f'{name} must be one of '
                + ', '.join(entry.choices) + '.', field=name)
        return str(value)
    text = str(value).strip()
    return text or None


def same(first, second) -> bool:
    """Whether two values of one field are one value."""
    if isinstance(first, dict) and isinstance(second, dict):
        return set(first) == set(second) and all(
            same(first[key], second[key]) for key in first)
    if isinstance(first, (list, tuple)) and isinstance(second, (list, tuple)):
        return len(first) == len(second) and all(
            same(one, other) for one, other in zip(first, second))
    numbers = all(isinstance(value, (int, float))
                  and not isinstance(value, bool)
                  for value in (first, second))
    if numbers:
        return math.isclose(first, second, rel_tol=SAME, abs_tol=1e-12)
    return first == second


# --------------------------------------------------------------------------- #
# Edit, add, remove, reset
# --------------------------------------------------------------------------- #

def _editable(section: str, item: dict, key) -> Field:
    entry = field(section, item, str(key))
    if entry is None or entry.read_only:
        known = ', '.join(one.key for one in fields(section, item)
                          if not one.read_only)
        raise SetupDataError(
            'unknown_field', f'{key} is not a value of this item that can '
            f'be set. It has: {known}.', field=str(key))
    return entry


def _name_is_free(stored: dict, section: str, name, item=None) -> None:
    rows = block(stored).get(section)
    if any(str(row.get('name') or '') == name for row in
           (rows if isinstance(rows, list) else ())
           if isinstance(row, dict) and row is not item):
        raise SetupDataError('name_taken', f'"{name}" is the name of '
                             'another item here.', field='name')


def edit(stored: dict, item_id: str, values: dict) -> list[str]:
    """Set *values* (``{field key: value}``) of one item; the keys changed.

    All of them or none: a value that is refused changes nothing.
    """
    section, item = find(stored, item_id)
    if not isinstance(values, dict) or not values:
        raise SetupDataError('no_values', 'Give at least one value to set.')
    accepted = {}
    for key, value in values.items():
        entry = _editable(section, item, key)
        value = checked(entry, value)
        if entry.key == 'name':
            if value is None:
                raise SetupDataError('needs_name', 'Name must not be empty.',
                                     field='name')
            _name_is_free(stored, section, value, item)
        accepted[entry.key] = value
    changed = []
    for key, value in accepted.items():
        now = get(item, key)
        if same(now, value):
            continue
        sent = item.setdefault('sent', {})
        if key not in sent:
            sent[key] = now
        elif same(sent[key], value):
            # Typed back to what was sent: it is not an edit any more, and
            # the sent digits are the ones kept.
            value = sent.pop(key)
        put(item, key, value)
        changed.append(key)
    _mark(item)
    return changed


def _mark(item: dict) -> None:
    """``edited`` says whether the item holds anything FoamCAD did not send.
    An item made by hand is all the person's, and says ``False``."""
    if item.get('source') == BY_HAND:
        item.pop('sent', None)
        item['edited'] = False
        return
    if not item.get('sent'):
        item.pop('sent', None)
    item.setdefault('source', FOAMCAD)
    item['edited'] = bool(item.get('sent'))


def reset(stored: dict, item_id: str, keys=None) -> list[str]:
    """Put back what FoamCAD sent: *keys*, or every value of the item.

    A FoamCAD item that was removed comes back.
    """
    item_id = str(item_id)
    gone = (stored.get(_REMOVED) or {}).get(item_id)
    if gone is not None:
        section, item = gone['section'], gone['item']
        held = block(stored)
        if section in SINGLE:
            held[section] = item
        else:
            rows = held.setdefault(section, [])
            rows.insert(min(int(gone.get('index') or 0), len(rows)), item)
        del stored[_REMOVED][item_id]
        if not stored[_REMOVED]:
            del stored[_REMOVED]
        return ['restored']
    _section, item = find(stored, item_id)
    sent = item.get('sent') or {}
    wanted = list(sent) if keys is None else [str(key) for key in keys]
    changed = []
    for key in wanted:
        if key in sent:
            put(item, key, sent.pop(key))
            changed.append(key)
    _mark(item)
    return changed


def remove(stored: dict, item_id: str) -> dict:
    """Take one item out. A FoamCAD item is kept aside, so :func:`reset`
    can bring it back; one made by hand is gone (Undo brings it back)."""
    item_id = str(item_id)
    section, item = find(stored, item_id)
    held = block(stored)
    index = 0
    if section in SINGLE:
        del held[section]
    else:
        rows = held[section]
        index = next(at for at, row in enumerate(rows) if row is item)
        rows.pop(index)
        if not rows:
            del held[section]
    if item.get('source') != BY_HAND:
        stored.setdefault(_REMOVED, {})[item_id] = {
            'section': section, 'index': index, 'item': item}
    return item


def removed(stored: dict) -> list[tuple[str, str, dict]]:
    """``(item id, section, item)`` of the FoamCAD items taken out."""
    return [(item_id, held['section'], held['item'])
            for item_id, held in (stored.get(_REMOVED) or {}).items()]


def needed(kind: str) -> tuple:
    """The fields :func:`add` needs a value for, for *kind*."""
    section = ADD_KINDS[kind]
    item = {'kind': kind}
    keys = {PARTS: ('name', 'origin', 'axis'), DOMAIN: ('flowAxis',),
            FRAME: ('up',)}.get(section)
    return tuple(entry for entry in fields(section, item)
                 if keys is None or entry.key in keys)


def add(stored: dict, kind: str, values: dict, *, body=None) -> str:
    """Add an item made by hand; its id.

    *kind* is one of :data:`ADD_KINDS`. *body* (a rotating part only) names
    the body it turns: ``{'bodyRow', 'regionUuid', 'cellZone',
    'regionName'}``.
    """
    kind = str(kind)
    section = ADD_KINDS.get(kind)
    if section is None:
        raise SetupDataError('unknown_kind', 'kind is one of '
                             + ', '.join(ADD_KINDS) + '.')
    held = block(stored)
    item: dict = {'source': BY_HAND, 'edited': False}
    if section in SINGLE:
        if isinstance(held.get(section), dict):
            raise SetupDataError(
                'already_there', f'The case has this item already '
                f'({SECTIONS[section]}). Edit it.', item=section)
        if section == FRAME:
            item['handedness'] = 'right'
        item_id = section
    elif section == PARTS:
        item['id'] = f'rot_{uuid.uuid4().hex}'
        item.update({key: value for key, value in (body or {}).items()
                     if value})
        item_id = f'{section}/{item["id"]}'
    else:
        item.update(id=f'datum_{uuid.uuid4().hex}', kind=kind)
        item_id = f'{section}/{item["id"]}'
    given = dict(values or {})
    for entry in needed(kind):
        if given.get(entry.key) in (None, ''):
            raise SetupDataError('needs_value',
                                 f'{entry.label} is needed.', field=entry.key)
    for key, value in given.items():
        entry = _editable(section, item, key)
        if value is not None:
            put(item, entry.key, checked(entry, value))
    if section in SINGLE:
        held[section] = item
        return item_id
    _name_is_free(stored, section, item.get('name'))
    held.setdefault(section, []).append(item)
    return item_id


# --------------------------------------------------------------------------- #
# Moving with the geometry (R12)
# --------------------------------------------------------------------------- #

def _matrix(value) -> np.ndarray:
    return np.asarray(value, dtype=float).reshape(4, 4)


def is_identity(matrix) -> bool:
    return bool(np.allclose(_matrix(matrix), np.eye(4), atol=1e-12))


def _uniform(linear) -> float | None:
    """The one length factor of *linear*, or ``None`` when it stretches."""
    product = linear.T @ linear
    factor = float(np.trace(product)) / 3.0
    if factor <= 0.0 or not np.allclose(
            product, factor * np.eye(3), atol=1e-9 * factor):
        return None
    return math.sqrt(factor)


def _floats(values) -> list[float]:
    # ``+ 0.0`` turns a -0.0 a quarter turn leaves into 0.0.
    return [float(part) + 0.0 for part in values]


def moved_value(kind: str, value, matrix):
    """*value* of kind *kind* after the geometry moved by *matrix* (4x4).

    A number that a stretch leaves undefined (a length after an unequal
    scale) becomes ``None``: nothing keeps a value that is known wrong.
    """
    if value is None:
        return None
    matrix = _matrix(matrix)
    linear, shift = matrix[:3, :3], matrix[:3, 3]
    if kind == POINT:
        return _floats(linear @ np.asarray(value, dtype=float) + shift)
    if kind in (DIRECTION, NORMAL):
        turned = linear if kind == DIRECTION else np.linalg.inv(linear).T
        vector = turned @ np.asarray(value, dtype=float)
        length = float(np.linalg.norm(vector))
        return _floats(vector / length) if length > 0.0 else None
    if kind == BOX:
        low, high = value.get('min'), value.get('max')
        if not low or not high:
            return value
        corners = np.array([[(low, high)[(index >> axis) & 1][axis]
                             for axis in range(3)] for index in range(8)],
                           dtype=float)
        placed = corners @ linear.T + shift
        return {'min': _floats(placed.min(axis=0)),
                'max': _floats(placed.max(axis=0))}
    factor = _uniform(linear)
    if kind in _POWER:
        power = _POWER[kind]
        if power == 0:
            return value
        if factor is None:
            if power == 3:
                return float(value) * abs(float(np.linalg.det(linear)))
            return None
        return float(value) * factor ** power
    if kind == INERTIA:
        tensor = _tensor(value)
        if tensor is None:
            return value
        if factor is None:
            return None
        turn = linear / factor
        return [_floats(row) for row in
                turn @ tensor @ turn.T * factor ** 5]
    return value


def _tensor(value):
    """A 3x3 array of an inertia as any of the shapes a file may hold."""
    try:
        if isinstance(value, dict):
            parts = [float(value[key]) for key in (
                'xx', 'xy', 'xz', 'yy', 'yz', 'zz')]
        else:
            flat = np.asarray(value, dtype=float).ravel()
            if flat.size == 9:
                return flat.reshape(3, 3)
            if flat.size != 6:
                return None
            parts = [float(part) for part in flat]
    except (KeyError, TypeError, ValueError):
        return None
    xx, xy, xz, yy, yz, zz = parts
    return np.array([[xx, xy, xz], [xy, yy, yz], [xz, yz, zz]])


_OTHER_HAND = {'right': 'left', 'left': 'right'}
#: The value of each section a mirror turns into the other one.
_HANDED = {PARTS: 'bladeHand', FRAME: 'handedness'}


def move_item(section: str, item: dict, matrix) -> None:
    """Every value of *item*, and what was sent for it, moved by *matrix*."""
    mirrored = float(np.linalg.det(_matrix(matrix)[:3, :3])) < 0.0
    sent = item.get('sent') or {}
    for entry in fields(section, item):
        if entry.kind in (TEXT, CHOICE, COUNT):
            if mirrored and entry.key == _HANDED.get(section):
                for place in (item, sent):
                    if place.get(entry.key) in _OTHER_HAND:
                        place[entry.key] = _OTHER_HAND[place[entry.key]]
            continue
        if get(item, entry.key) is not None:
            put(item, entry.key,
                moved_value(entry.kind, get(item, entry.key), matrix))
        if sent.get(entry.key) is not None:
            sent[entry.key] = moved_value(entry.kind, sent[entry.key],
                                          matrix)
    if item.get('centreOfMass') is not None:
        item['centreOfMass'] = moved_value(POINT, item['centreOfMass'],
                                           matrix)


#: The lengths each list of ``setup.meshing`` holds.
_MESHING = {
    'surfaces': ('sizeHint', 'minCurvatureRadius', 'minFeatureSize',
                 'tessellationDeviation'),
    'gaps': ('width',), 'wallThickness': ('min', 'thickness')}


def _meshing_rows(meshing):
    """``(list name, row)`` of the rows that belong to a surface or body."""
    for key in _MESHING if isinstance(meshing, dict) else ():
        rows = meshing.get(key)
        for row in rows if isinstance(rows, list) else ():
            if isinstance(row, dict):
                yield key, row


def _move_meshing_row(key: str, row: dict, matrix) -> None:
    for name in _MESHING[key]:
        if row.get(name) is not None:
            row[name] = moved_value(LENGTH, row[name], matrix)


def _move_meshing_model(meshing, matrix) -> None:
    """The parts of ``setup.meshing`` that belong to no one surface."""
    if not isinstance(meshing, dict):
        return
    for row in meshing.get('refinementVolumes') or ():
        if not isinstance(row, dict):
            continue
        if row.get('min') and row.get('max'):
            row.update(moved_value(
                BOX, {'min': row['min'], 'max': row['max']}, matrix))
        for name, kind in (('centre', POINT), ('point1', POINT),
                           ('point2', POINT), ('axis', DIRECTION),
                           ('radius', LENGTH), ('size', LENGTH)):
            if row.get(name) is not None:
                row[name] = moved_value(kind, row[name], matrix)
    health = meshing.get('health')
    if isinstance(health, dict) and health.get('tolerance') is not None:
        health['tolerance'] = moved_value(LENGTH, health['tolerance'],
                                          matrix)


def _body_row(document, item: dict):
    """``(key, geometry row)`` of the body *item* names, or ``(None, None)``."""
    geometry = (document or {}).get('geometry') or {}
    body = str(item.get('regionUuid') or '')
    if body:
        for key, row in geometry.items():
            if isinstance(row, dict) and _text(row.get('regionUuid')) == body \
                    and _text(row.get('gType')) == 'volume':
                return str(key), row
    key = str(item.get('bodyRow') or '')
    row = geometry.get(key) if key and not body else None
    return (key, row) if isinstance(row, dict) else (None, None)


#: What an item moves with when no one surface or body says so.
MODEL = 'model'


def _owner(document, item: dict) -> str | None:
    """The surface or body *item* moves with, a key of :func:`_subjects`.

    ``None`` when it names none that is still there: it then moves with the
    model as a whole.
    """
    patch = str(item.get('patchUuid') or '')
    if patch:
        for row in ((document or {}).get('geometry') or {}).values():
            if isinstance(row, dict) and _text(row.get('patchUuid')) == patch:
                return f'surface:{patch}'
    key, _row = _body_row(document, item)
    return None if key is None else f'body:{key}'


def _subjects(document, entries, group) -> dict[str, set]:
    """``{what can move: the (geometry id, patch uuid) it is made of}``.

    Each surface, each body (the surfaces under its volume) and the model:
    every surface of the files in *group*. A body that no file holds, a shape
    drawn in the case, has none and never moves.
    """
    held = {str(entry.get('geometry_id')): set(moves.patch_ids(entry))
            for entry in entries}
    out: dict[str, set] = {}
    rows = {str(key): row for key, row in
            ((document or {}).get('geometry') or {}).items()
            if isinstance(row, dict)}
    named: dict[str, set] = {}
    for row in rows.values():
        geometry_id, patch = (_text(row.get('geometryId')),
                              _text(row.get('patchUuid')))
        if _text(row.get('gType')) == 'volume' or geometry_id not in held:
            continue
        own = {(geometry_id, uuid) for uuid in (
            [patch] if patch in held[geometry_id] else held[geometry_id])}
        if patch:
            out.setdefault(f'surface:{patch}', set()).update(own)
        body = _text(row.get('volume'))
        if body:
            out.setdefault(f'body:{body}', set()).update(own)
        named.setdefault(geometry_id, set()).update(own)
    for key, row in rows.items():
        geometry_id = _text(row.get('geometryId'))
        if _text(row.get('gType')) == 'volume' and geometry_id in held:
            out.setdefault(f'body:{key}', {
                (geometry_id, uuid) for uuid in held[geometry_id]})
    # A surface a person deleted has no row and is moved by nothing.
    out[MODEL] = {patch for geometry_id in group if geometry_id in held
                  for patch in named.get(geometry_id) or {
                      (geometry_id, uuid) for uuid in held[geometry_id]}}
    return {key: patches for key, patches in out.items() if patches}


def _alike(left, right) -> bool:
    left, right = _matrix(left), _matrix(right)
    return bool(np.allclose(left, right, rtol=0.0, atol=SAME * max(
        1.0, float(np.abs(left).max()))))


def _patches(entry, move) -> set:
    """``{(geometry id, patch uuid)}`` that *move* of *entry* took."""
    ids = moves.patch_ids(entry)
    taken = move.get('patches')
    return {(str(entry.get('geometry_id')), uuid) for uuid in ids
            if taken is None or uuid in taken}


def _steps(before, after) -> list[tuple]:
    """``(matrix, patches)`` of the moves between two states of the store,
    in the order they act; a move that was taken back acts as its inverse."""
    was = {str(entry.get('geometry_id')): entry for entry in before}
    undone, done = {}, {}
    for entry in after:
        old = was.get(str(entry.get('geometry_id')))
        if old is None:
            continue
        left, right = moves.chain(old), moves.chain(entry)
        same = 0
        while same < min(len(left), len(right)) \
                and left[same]['id'] == right[same]['id']:
            same += 1
        for held, entry_of, steps in ((reversed(left[same:]), old, undone),
                                      (right[same:], entry, done)):
            for move in held:
                # One move of several files is one step of each.
                matrix, patches = steps.setdefault(
                    move['id'], (_matrix(move['matrix']), set()))
                patches |= _patches(entry_of, move)
    return [(np.linalg.inv(matrix), patches)
            for matrix, patches in undone.values()] + list(done.values())


def _common(counts, returns: bool) -> int:
    """How far a thing has moved whose surfaces have moved *counts* times.

    As far as all of them have, either way: one surface ahead of the others
    moves nothing yet. *returns* is a move that is its own way back.
    """
    if returns:
        return int(all(count % 2 for count in counts))
    return max(0, min(counts)) + min(0, max(counts))


def _moved_subjects(subjects, before, steps):
    """``(matrix, {the keys of *subjects* it moves})`` for each of *steps*."""
    history = [(_matrix(move['matrix']), _patches(entry, move))
               for entry in before for move in moves.chain(entry)]
    for matrix, patches in steps:
        back = np.linalg.inv(matrix)
        returns = _alike(matrix, back)
        counts: dict = {}
        for other, taken in history:
            by = (1 if _alike(other, matrix)
                  else -1 if _alike(other, back) else 0)
            for patch in taken if by else ():
                counts[patch] = counts.get(patch, 0) + by
        moved = set()
        for key, own in subjects.items():
            had = [counts.get(patch, 0) for patch in own]
            has = [counts.get(patch, 0) + (patch in patches) for patch in own]
            if _common(had, returns) != _common(has, returns):
                moved.add(key)
        history.append((matrix, patches))
        yield matrix, moved


def geometry_moved(stored: dict, document, before, after) -> bool:
    """Take *stored* along with a move of the geometry; whether it changed.

    *before* and *after* are the geometry store's entries around it: a
    transform, or a restored revision that goes back over some. An item of a
    surface moves when its surface did, an item of a body when its body did.
    What belongs to the model as a whole (the domain, the up axis, a datum, an
    item whose surface is gone) moves once every surface of the model has had
    the same move, in one step or body by body.
    """
    held = (stored or {}).get('setup')
    if not isinstance(held, dict):
        return False
    steps = [step for step in _steps(before, after) if step[1]
             and not is_identity(step[0])]
    if not steps:
        return False
    made = stored.get('model') or {}
    present = [str(entry.get('geometry_id')) for entry in after]
    group = [str(value) for value in (made.get('geometryIds')
                                      or [made.get('geometryId')])
             if str(value) in present] or present
    subjects = _subjects(document, after, group)
    changed = False
    for matrix, moved in _moved_subjects(subjects, before, steps):
        changed = changed or bool(moved)
        for _item_id, section, item in [*items(stored), *removed(stored)]:
            owner = None if section in SINGLE else _owner(document, item)
            if (owner or MODEL) in moved:
                move_item(section, item, matrix)
        for key, row in _meshing_rows(held.get('meshing')):
            if (_owner(document, row) or MODEL) in moved:
                _move_meshing_row(key, row, matrix)
        if MODEL in moved:
            _move_meshing_model(held.get('meshing'), matrix)
        total = stored.setdefault(_MOVED, {})
        for key in moved:
            total[key] = _floats((matrix @ _matrix(
                total.get(key) or np.eye(4))).ravel())
    return changed


def in_frame(setup: dict, matrix) -> dict:
    """A copy of the ``setup`` block with every value moved by *matrix*.

    For the export of a mesh that Mesh > Scale, Translate or Rotate moved
    after it was made: the mesh is in another frame than the geometry, and
    the file's block is in the frame of the file's mesh.
    """
    setup = copy.deepcopy(setup)
    if matrix is None or is_identity(matrix):
        return setup
    for _item_id, section, item in items({'setup': setup}):
        move_item(section, item, matrix)
    for key, row in _meshing_rows(setup.get('meshing')):
        _move_meshing_row(key, row, matrix)
    _move_meshing_model(setup.get('meshing'), matrix)
    return setup


# --------------------------------------------------------------------------- #
# What an item names, and whether it is still there
# --------------------------------------------------------------------------- #

def _text(value) -> str:
    return str(getattr(value, 'value', value) or '')


class CaseNames:
    """What the case holds now, for the links of the set-up items."""

    def __init__(self, document, stored: dict):
        self.document = document or {}
        rows = [row for row in (self.document.get('geometry') or {}).values()
                if isinstance(row, dict)]
        self.surfaces = {_text(row.get('patchUuid')): _text(row.get('name'))
                         for row in rows
                         if _text(row.get('gType')) == 'surface'
                         and _text(row.get('patchUuid'))}
        self.bodies = {_text(row.get('regionUuid')): _text(row.get('name'))
                       for row in rows
                       if _text(row.get('gType')) == 'volume'
                       and _text(row.get('regionUuid'))}
        self.pairs = {_text(row.get('relationId')): _text(row.get('name'))
                      for row in (self.document.get('surfaceRelations')
                                  or {}).values() if isinstance(row, dict)}
        stored = stored or {}
        self._stored = (
            ('surface', stored.get('surfaces') or {}, 'patchUuid',
             self.surfaces),
            ('body', stored.get('bodies') or {}, 'regionUuid', self.bodies),
            ('pair', stored.get('pairs') or {}, 'relationId', self.pairs))

    def link(self, token) -> dict | None:
        """``{'what', 'uuid', 'name', 'gone'}`` of the FoamCAD id *token*."""
        token = str(token)
        for what, records, key, held in self._stored:
            record = records.get(token)
            if isinstance(record, dict):
                own = str(record.get(key) or '')
                return {'what': what, 'uuid': own,
                        'name': held[own] if own in held
                        else str(record.get('name') or token),
                        'gone': own not in held}
        return None


_WHAT = {'surface': 'the surface', 'body': 'the region or zone',
         'pair': 'the pair'}
_ROLE_WHAT = {'walls': 'surface', 'surface': 'surface', 'ground': 'surface',
              'interface': 'pair'}


def links(section: str, item: dict, names: CaseNames) -> list[dict]:
    """What *item* names: ``{'role', 'what', 'uuid', 'name', 'gone'}``."""
    found = []
    for role in REFERENCES.get(section, ()):
        value = item.get(role)
        for token in value if isinstance(value, list) else [value]:
            if not isinstance(token, str) or not token:
                continue
            found.append({'role': role, **(names.link(token) or {
                'what': _ROLE_WHAT.get(role, 'body'), 'uuid': '',
                'name': token, 'gone': True})})
    if section == PARTS and item.get('source') == BY_HAND and (
            item.get('regionUuid') or item.get('bodyRow')):
        # A part made by hand names the body it turns by FoamMesh's own id.
        _key, row = _body_row(names.document, item)
        found.append({
            'role': 'zone', 'what': 'body',
            'uuid': str(item.get('regionUuid') or ''),
            'name': (_text(row.get('name')) if row is not None
                     else str(item.get('cellZone')
                              or item.get('regionName') or '')),
            'gone': row is None})
    return found


def unresolved(section: str, item: dict, names: CaseNames) -> list[str]:
    """One sentence for each thing *item* names that is gone."""
    return [f'{_WHAT[link["what"]]} {link["name"]} is no longer in the case'
            for link in links(section, item, names) if link['gone']]


def title(section: str, item: dict, names: CaseNames | None = None) -> str:
    """The name of *item* on its row."""
    if section in SINGLE:
        return SECTIONS[section]
    if section == PARTS and item.get('name'):
        return str(item['name'])
    if names is not None and section != DATUMS:
        found = next(iter(links(section, item, names)), None)
        if found is not None:
            return found['name']
    return str(item.get('name') or item.get('surfaceName')
               or item.get('regionName') or item.get('id') or '')


def describe(stored: dict, document) -> list[dict]:
    """Every item as the page and the local API show it, in page order; an
    item FoamCAD sent that a person removed has ``removed`` true."""
    names = CaseNames(document, stored)

    def row(item_id, section, item, gone=False):
        sent = item.get('sent') or {}
        return {
            'id': item_id, 'section': section,
            'section_title': SECTIONS[section],
            'name': title(section, item, names),
            'kind': item.get('kind') if section == DATUMS else None,
            'source': item.get('source') or FOAMCAD,
            'edited': bool(sent), 'removed': gone,
            'unresolved': [] if gone else unresolved(section, item, names),
            'links': links(section, item, names),
            'fields': [{
                'key': entry.key, 'label': entry.label, 'kind': entry.kind,
                'unit': entry.unit, 'choices': list(entry.choices),
                'read_only': entry.read_only,
                'value': get(item, entry.key),
                'edited': entry.key in sent,
                'sent': sent.get(entry.key)}
                for entry in fields(section, item)]}

    rows = [row(*entry) for entry in items(stored)]
    rows += [row(*entry, gone=True) for entry in removed(stored)]
    order = list(SECTIONS)
    rows.sort(key=lambda entry: order.index(entry['section']))
    return rows


# --------------------------------------------------------------------------- #
# Loading the same model again (R5, R12)
# --------------------------------------------------------------------------- #

def _unmoved(stored: dict, document):
    """A copy of *stored* in the frame the model was loaded in.

    A load brings the geometry back where FoamCAD has it, so what a person
    set after moving the geometry is compared, and kept, in that frame.
    """
    def back(matrix):
        return (None if not matrix or is_identity(matrix)
                else np.linalg.inv(_matrix(matrix)))

    stored = copy.deepcopy(stored)
    own = {key: back(value)
           for key, value in (stored.get(_MOVED) or {}).items()}
    for _item_id, section, item in [*items(stored), *removed(stored)]:
        owner = None if section in SINGLE else _owner(document, item)
        matrix = own.get(owner or MODEL)
        if matrix is not None:
            move_item(section, item, matrix)
    return stored


def reimport_conflicts(previous: dict, document, setup: dict) -> list:
    """The values a person set that the file's *setup* states differently:
    ``{'id', 'setup', 'name', 'field', 'label', 'kind', 'mine', 'theirs'}``."""
    before = _unmoved(previous, document)
    sent = {item_id: item
            for item_id, _section, item in items({'setup': setup})}
    names = CaseNames(document, previous)
    conflicts = []
    for item_id, section, item in items(before):
        theirs = sent.get(item_id)
        for key in (item.get('sent') or {}) if theirs is not None else ():
            entry = field(section, item, key)
            mine, other = get(item, key), get(theirs, key)
            if entry is None or same(mine, other):
                continue
            conflicts.append({
                'id': f'setup:{item_id}:{key}', 'setup': item_id,
                'name': title(section, item, names), 'field': 'setup',
                'label': entry.label, 'kind': entry.kind,
                'mine': mine, 'theirs': other})
    return conflicts


def carry_over(previous: dict, document, stored: dict, taken=()) -> None:
    """Keep in *stored* (just loaded) what the person did to *previous*.

    Values they set stay, except the conflicts in *taken* (their ids), which
    were answered with FoamCAD's value; items they removed stay removed;
    items they made by hand stay.
    """
    before = _unmoved(previous, document)
    taken = set(taken)
    now = {item_id: item for item_id, _section, item in items(stored)}
    for item_id, section, item in items(before):
        if item.get('source') == BY_HAND:
            held = block(stored)
            if section in SINGLE:
                held.setdefault(section, item)
            else:
                held.setdefault(section, []).append(item)
            continue
        fresh = now.get(item_id)
        for key in (item.get('sent') or {}) if fresh is not None else ():
            mine, theirs = get(item, key), get(fresh, key)
            if f'setup:{item_id}:{key}' in taken or same(mine, theirs):
                continue
            fresh.setdefault('sent', {})[key] = theirs
            put(fresh, key, mine)
            _mark(fresh)
    for item_id, _section, _item in removed(before):
        if item_id in now:
            remove(stored, item_id)
