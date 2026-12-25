"""Which bodies a row's entity tags were picked among (DP-7581).

A row of the Structure page, an entity control and a size field name points,
curves, surfaces and volumes by their Gmsh tag. Gmsh numbers the entities in
the order the bodies are imported, which is the order of their names, so a
body added before a picked one, or renamed past it, moves the tag to another
body; a repair of a CAD body can number its entities anew (DP-7733). Each row
therefore keeps a mark of the bodies that decide its numbers (``picked_on``),
and a run whose bodies are no longer those is refused, naming the row, instead
of meshing the wrong place.

Which bodies decide was MEASURED (DP-7734, DP-7836; Gmsh 4.15.2):

* A solid that touches no other keeps the numbers it was read with, whatever
  is added after it. Its mark holds the bodies up to it, and which of them the
  row is on (``on``); one that touches these later moves their numbers.
* Solids that touch are joined, and what they share is numbered anew, behind
  everything else: any body added, even one far away, moves their numbers. So
  does a surface embedded in a solid. The mark then holds every body and how
  the touching ones lie to each other (``with``).
* A surface body (STL) is cut into surfaces and curves numbered behind the
  last body: any body moves them, and so does a repair or a wrap.
* DP-8221. A repair of the import that takes one small face out of a CAD body
  gives every surface behind it another number: of 14 faces, seven kept their
  number and stood in another place. The angle a surface body is cut at does
  the same, and so does a pair of touching bodies kept apart or joined. The
  mark therefore also holds what the bodies were read with (``read``).

A mark written before DP-7733 holds every body there was and no repairs, one
from before DP-7836 not which body the row is on, and one from before DP-8221
not what the bodies were read with. They stand while nothing
that could move the numbers was added.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from foammesh.core.quantities import names_text

KEY = 'picked_on'

#: Field id -> the section and the page the row is on, as the window titles
#: them (DP-7989: the refusal sent people to a "Volume controls page").
ROW_FIELDS = {
    'gmsh.structure.rows': 'under Transfinite and blocks on the Structure',
    'gmsh.entity_controls.rows': 'under Entity controls on the Structure',
    'gmsh.native_fields.rows': 'under Gmsh size fields on the Sizing',
}


@dataclass(frozen=True)
class Body:
    geometry_id: str
    #: By dimension, what numbered its entities when the import did not.
    numbered: tuple[str, ...] = ('', '', '', '')
    #: How many points, curves, surfaces and volumes Gmsh reads from it.
    counts: tuple | None = None
    #: ``(xmin, xmax, ymin, ymax, zmin, zmax)`` in metres.
    box: tuple | None = None
    #: Meshed from its triangles, not from a CAD solid.
    surface: bool = False
    #: The surfaces embedded in it; ``None`` where the reader does not know.
    sheets: tuple | None = None
    #: DP-8221. The settings that number what is read from it, and those that
    #: number what it shares with another; ``None`` where they are not known.
    read: str | None = None
    joined: str | None = None

    @classmethod
    def of(cls, record: dict, counts=None, *, surface=False,
           sheets=None, reading=None) -> 'Body':
        identity = str(record.get('geometry_id') or '')
        repaired = record.get('numbered_by') or {}
        made = str(record.get('cad_superseded_by') or '')
        return cls(
            identity,
            tuple(f'{repaired.get(str(dim)) or ""}{made}'
                  for dim in range(4)),
            counts, tuple(record.get('bbox') or ()) or None, surface,
            None if sheets is None else tuple(sorted(
                sheets.get(identity) or ())),
            *((reading['surface' if surface else 'cad'], reading['joined'])
              if reading else ()))

    def touches(self, other: 'Body') -> bool:
        """Whether the two may meet; ``True`` when a box is not known."""
        if not (self.box and other.box):
            return True
        near = 1e-6 * max(high - low for box in (self.box, other.box)
                          for low, high in zip(box[::2], box[1::2]))
        return all(self.box[k] <= other.box[k + 1] + near
                   and other.box[k] <= self.box[k + 1] + near
                   for k in (0, 2, 4))


def _counts(entry: dict) -> tuple | None:
    """The entities of a CAD body by dimension; ``None`` where not known. An
    entry from before DP-7734 knows its surfaces and volumes."""
    from foammesh.core.geometry.patches.cad_faces import patch_faces
    from foammesh.core.geometry.store import is_cad_entry

    if not is_cad_entry(entry):
        return None
    if entry.get('entity_counts'):
        return tuple(entry['entity_counts'])
    faces = {face for group in (patch_faces(entry) or {}).values()
             for face in group}
    left_out = sum(1 for _place, read in
                   (entry.get('gmsh_faces') or {}).values() if not read)
    solids = [region.get('solid') for region in entry.get('regions') or ()]
    return (None, None, len(faces) - left_out if faces else None,
            solids.count(True) if solids and None not in solids else None)


#: DP-8221. The repairs a CAD body is read with, each off unless ticked, and
#: the Gmsh option behind it.
REPAIRS = (('sewFaces', 'OCCSewFaces'), ('makeSolids', 'OCCMakeSolids'),
           ('fixDegenerated', 'OCCFixDegenerated'),
           ('fixSmallEdges', 'OCCFixSmallEdges'),
           ('fixSmallFaces', 'OCCFixSmallFaces'))


def _reading(db, changed=None) -> dict | None:
    """What the settings of *db* say of how bodies are read, as text that is
    the same while the entity numbers are. *changed*: ``{key: value}`` of the
    healing settings about to be stored."""
    from foammesh.db import surface_intent as si

    from .execution import _gmsh_section
    from .plan_derivation import _stored_overrides
    from .topology import TopologyError, derive_healing

    if db is None:
        return None
    try:
        native = _gmsh_section(db)
        healing = derive_healing(
            {**(native.get('healing') or {}), **(changed or {})}).to_dict()
        options = _stored_overrides(native.get('options'))
        apart = sorted(
            sorted(str(getattr(value, 'value', value)) for value in (
                pair.get('ownerSurface'), pair.get('neighbourSurface')))
            for pair in (db.data().get('surfaceRelations') or {}).values()
            if getattr(pair.get('kind'), 'value', pair.get('kind'))
            == si.NON_CONFORMAL)
    except (TopologyError, AttributeError, TypeError, ValueError, KeyError):
        return None                      # the run says what is wrong with it
    repairs = [key for key, option in REPAIRS
               if float(options.get(f'Geometry.{option}', healing[key]))]
    if repairs:
        repairs += [healing['healShapes'], options.get(
            'Geometry.Tolerance', healing['importTolerance'])]
    return {'cad': repr(repairs),
            'surface': repr(healing['classificationAngle']),
            'joined': repr((healing['removeDuplicateFaces'], apart))}


def bodies_of_case(case_path, db=None, *, healing=None) -> tuple[Body, ...]:
    """The case's bodies in the order a run imports them. *db*: the project,
    which says what surfaces a run embeds in them and how they are read;
    *healing*: the healing settings about to be stored in it."""
    from foammesh.core.geometry.store import (
        GeometryArtifactStore, is_cad_entry, ordered_entries)

    try:
        entries = GeometryArtifactStore(case_path).entries()
    except (OSError, ValueError):
        return ()
    sheets = _embedded(db, [
        {**patch, 'geometry_id': entry.get('geometry_id')}
        for entry in entries for patch in entry.get('patches') or ()])
    reading = _reading(db, healing) if entries else None
    return tuple(Body.of(
        entry if entry.get('cad_artifact')
        else {**entry, 'cad_superseded_by': None}, _counts(entry),
        surface=not is_cad_entry(entry), sheets=sheets, reading=reading)
        for entry in ordered_entries(entries))


def _embedded(db, patches) -> dict | None:
    from .surface_roles import embedded_sheets

    return None if db is None else embedded_sheets(db, patches)


def bodies_of_prepared(prepared_geometry, db=None) -> tuple[Body, ...]:
    """The bodies of a prepared revision, in the order a run imports them."""
    from .execution import _group_manifest, prepared_manifest

    sheets = _embedded(db, _group_manifest(prepared_geometry).get('groups')
                       or ()) if db is not None else None
    reading = _reading(db)
    return tuple(Body.of(record, surface='surface_source_path' in record
                         and 'cad_source_path' not in record, sheets=sheets,
                         reading=reading)
                 for record in
                 prepared_manifest(prepared_geometry).get('sources') or ()
                 if isinstance(record, dict))


def _key(lines) -> str:
    return hashlib.sha256('\n'.join(lines).encode()).hexdigest()[:16]


def _mark(bodies, dims) -> dict:
    return {'bodies': len(bodies), 'key': _key(
        ['entities', *(' '.join([body.geometry_id, *(body.numbered[dim]
                                                     for dim in dims)])
                       for body in bodies)])}


def _read(bodies, together: bool) -> dict:
    """DP-8221. What the mark of a row on *bodies* holds of how they are read;
    *together*: its numbers depend on what the bodies share."""
    if not bodies or any(body.read is None for body in bodies):
        return {}
    return {'read': _key([body.read for body in bodies]
                         + [bodies[0].joined] * together)}


def _joined(index: int, bodies) -> bool:
    """Whether the numbers of one body depend on every other (DP-7836)."""
    body = bodies[index]
    return bool(body.surface or body.sheets or any(
        body.touches(other) for place, other in enumerate(bodies)
        if place != index))


def _placed(bodies) -> str:
    """How the bodies that touch lie to each other, wherever they are."""
    lines = []
    for index, one in enumerate(bodies):
        for place, two in enumerate(bodies[:index]):
            if not one.touches(two):
                continue
            line = [str(place), str(index)]
            if one.box and two.box:
                size = max(high - low for low, high in
                           zip(two.box[::2], two.box[1::2])) or 1.
                line += [str(round((a - b) / size * 1e4))
                         for a, b in zip(one.box, two.box)]
            lines.append(' '.join(line))
    return _key(lines)


@dataclass(frozen=True)
class DrawnFrom:
    """DP-7976. The geometry a model to pick in was read from."""
    bodies: tuple[Body, ...]
    healed: bool
    #: Equal while the geometry and what numbers its entities are unchanged.
    key: str
    #: How the bodies are read (healing and importer options).
    reading: str = ''

    def mark(self, row: dict) -> dict | None:
        """The mark of *row*, whose entities were picked in that model."""
        picked = _picked(row)
        return (_made(picked, self.bodies, _dims(row), self.healed)
                if self.bodies and picked is not None else None)

    def mark_of(self, entities) -> dict:
        """DP-8010. The mark of a saved selection of *entities*: one of each
        dimension, as a row of it has, and the geometry as it was read."""
        return {'geometry': _key([self.key]), 'reading': _key([self.reading]),
                'dims': {str(dim): _made([dim, tags], self.bodies, [dim],
                                         self.healed)
                         for dim, tags in _by_dim(entities).items()
                         if self.bodies}}

    def holds(self, entities, mark) -> bool:
        """Whether the numbers of *entities*, saved with *mark*, are still
        those of the same ones in this geometry."""
        if mark.get('geometry') == _key([self.key]):
            return True
        marks = mark.get('dims') or {}
        return bool(
            self.bodies and mark.get('reading') == _key([self.reading])
            and all(_readable(marks.get(str(dim))) and _stands(
                marks[str(dim)], self.bodies, [dim], [dim, tags])
                for dim, tags in _by_dim(entities).items()))


def _by_dim(entities) -> dict:
    found: dict = {}
    for dim, tag in (pair for pair in entities if 0 <= int(pair[0]) <= 3):
        found.setdefault(int(dim), []).append(int(tag))
    return found


def _made(picked, bodies, dims, healed: bool) -> dict:
    """The mark of a row picked on *bodies*."""
    on = None if healed else _picked_bodies(picked, bodies)
    places = range(len(bodies)) if on is None else on
    if any(_joined(index, bodies) for index in places):
        sheets = sorted(item for body in bodies for item in body.sheets or ())
        return {**_mark(bodies, range(4)), 'with': _placed(bodies),
                **({'sheets': sheets} if sheets else {}),
                **_read(bodies, True)}
    first = bodies[:max(places) + 1]
    return {**_mark(first, dims), 'on': list(places), **_read(first, False)}


def _dims(row: dict) -> list[int]:
    """The dimensions a row names entities of, its corner points included."""
    dims = {dim for dim, _tag in _named(_picked(row))}
    if row.get('corners'):
        dims.add(0)
    return sorted(dims) if dims <= {0, 1, 2, 3} else [0, 1, 2, 3]


def _stands(mark: dict, bodies, dims, picked) -> bool:
    """Whether what *mark* was made on still decides the same numbers."""
    count = int(mark.get('bodies') or 0)
    first = bodies[:count]
    if len(first) != count:
        return False
    read = _read(first, 'with' in mark)
    if read and mark.get('read', read['read']) != read['read']:
        return False
    if 'with' in mark:
        return (len(bodies) == count
                and mark.get('key') == _mark(first, range(4))['key']
                and mark['with'] == _placed(first)
                and (any(body.sheets is None for body in first)
                     or sorted(item for body in first for item in body.sheets)
                     == list(mark.get('sheets') or ())))
    if mark.get('key') == _key([body.geometry_id for body in first]):
        if any(body.numbered[dim] for body in first for dim in dims):
            return False
    elif mark.get('key') != _mark(first, dims)['key']:
        return False
    on = mark.get('on')
    if on is None:
        if len(bodies) == count:
            return True
        on = _picked_bodies(picked, first)
    return not any(_joined(int(index), bodies)
                   for index in (range(count) if on is None else on)
                   if 0 <= int(index) < count)


def _named(picked) -> list[tuple[int | None, int]]:
    """``(dimension, tag)`` of all that :func:`_picked` answered."""
    if isinstance(picked, dict):
        from .field_catalogue import ENTITY_DIMENSIONS
        pairs = [(ENTITY_DIMENSIONS.get(name), tags)
                 for name, tags in picked.items()]
    else:
        pairs = [tuple(picked)]
    out = []
    for dim, tags in pairs:
        try:
            out.extend((dim, abs(int(tag))) for tag in tags)
        except (TypeError, ValueError):
            out.append((None, 0))
    return out


def _picked_bodies(picked, bodies) -> list[int] | None:
    """The places in *bodies* of those the row names something of; ``None``
    when that is not certain."""
    on = set()
    for dim, tag in _named(picked):
        if dim not in (0, 1, 2, 3) or tag < 1:
            return None
        for index, body in enumerate(bodies):
            count = body.counts[dim] if body.counts else None
            if count is None:
                return None
            tag -= count
            if tag <= 0:
                on.add(index)
                break
        else:
            return None
    return sorted(on) or None


def _picked(row: dict):
    """What the row names by tag; ``None`` for a row that names nothing."""
    if 'type' in row and 'kind' not in row:
        from .field_catalogue import TYPES
        kind = TYPES.get(str(row.get('type') or ''))
        params = row.get('params') or {}
        named = {option.name: params[option.name]
                 for option in (kind.options if kind else ())
                 if option.kind == 'entities' and params.get(option.name)}
        return named or None
    return [row.get('dim'), row.get('tags')] if row.get('tags') else None


def _rows(text):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        rows = json.loads(text)
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = rows.get('rows')
    return rows if (isinstance(rows, list)
                    and all(isinstance(row, dict) for row in rows)) else None


class MarkRefusal(ValueError):
    """A ``picked_on`` that was not written by FoamMesh."""


def _readable(mark) -> bool:
    return (isinstance(mark, dict) and type(mark.get('bodies')) is int
            and isinstance(mark.get('key'), str)
            and isinstance(mark.get('with', ''), str)
            and isinstance(mark.get('read', ''), str)
            and all(isinstance(mark.get(name, []), list)
                    for name in ('on', 'sheets'))
            and all(type(index) is int for index in mark.get('on', [])))


def _shared(one, two) -> int:
    """How many of the entities *one* are among *two*; a row that leaves its
    dimension out is compared by the numbers."""
    return sum(any(tag == other and (dim == where or None in (dim, where))
                   for where, other in two) for dim, tag in one)


def _of_program(row: dict, picked, before, bodies) -> dict | None:
    """DP-7950. The mark a row sent by a program keeps; ``None``: its numbers
    are those of the bodies there are now.

    A person picks in the window, so a row that comes from there without a
    mark was picked now. A program says it with the mark it sends: the one
    the case answered for the bodies its numbers were read from. Without one,
    entities the row had already are still those it was picked on, whatever
    else of the row changed.
    """
    own, dims = row.get(KEY), _dims(row)
    if own is not None:
        if not _readable(own):
            raise MarkRefusal(
                f'picked_on of the row {str(row.get("name") or "")!r} cannot '
                'be read; send the one the case answered, or leave it out')
        return None if _stands(own, bodies, dims, picked) else own
    named, found = set(_named(picked)), []
    for old in before:
        mark, was = old.get(KEY), _picked(old)
        if not mark or was is None:
            continue
        held = set(_named(was))
        shared, other = _shared(named, held), old.get('name') != row.get('name')
        stands = _stands(mark, bodies, dims, picked)
        if shared == len(named) == len(held):
            found.append((0, other, stands, mark))
        elif not stands and shared and (shared == len(named) or not other):
            found.append((1, other, stands, mark))
    return min(found, key=lambda one: one[:3])[3] if found else None


def _of_window(row: dict, picked, bodies) -> dict | None:
    """DP-7976. The mark a row picked in the window keeps: that of the model
    it was picked in, when the geometry changed before the row was stored."""
    own = row.get(KEY)
    return own if own and _readable(own) and not _stands(
        own, bodies, _dims(row), picked) else None


def taken_for(tables: dict, bodies, *, healed=False) -> dict:
    """What a program is told of the rows it sent (DP-7950): the bodies the
    entity numbers of each are taken for. *tables*: ``{field id: text}``."""
    rows, why = [], []
    for field_id, text in tables.items():
        found = _rows(text) or ()
        for index, row in enumerate(found):
            picked = _picked(row)
            if picked is None:
                continue
            earlier = bool(moved_rows([dict(row, enabled=True)], bodies))
            rows.append({
                'field_id': field_id, 'row': index,
                'name': str(row.get('name') or ''),
                'taken_for': 'earlier' if earlier else 'present',
                'picked_on': _made(picked, bodies, _dims(row), healed)
                if bodies else None})
        why.append(refusal([dict(row, enabled=True) for row in found],
                           bodies, field_id))
    said = {'geometry_ids': [body.geometry_id for body in bodies],
            'rows': rows}
    if any(why):
        said['message'] = '; '.join(filter(None, why)) + (
            '. A row marked "earlier" keeps the geometry it was picked on. '
            'Once its entities are read again, send it with the picked_on '
            'given here')
    return said


def marked(text, stored, bodies, *, healed=False, program=False):
    """*text* with every row marked with the bodies its tags are among.

    A row that brings the mark and the tags of a *stored* one keeps the mark,
    whatever it is called now (DP-7732); a row that comes without a mark was
    picked now, and one with another mark on what that says. *healed*: the run repairs what it
    imports, so the counts of the bodies do not tell which one a number is of.
    *program*: the rows do not come from the window (:func:`_of_program`).
    """
    rows = _rows(text)
    if not rows:
        return text
    before, changed = _rows(stored) or (), False
    for row in rows:
        picked = _picked(row)
        keep = row.get(KEY) and any(
            row[KEY] == old.get(KEY) and picked == _picked(old)
            for old in before)
        want = (None if picked is None else row[KEY] if keep
                else (_of_program(row, picked, before, bodies) if program
                      else _of_window(row, picked, bodies))
                or (_made(picked, bodies, _dims(row), healed)
                    if bodies else None))
        if row.get(KEY) != want:
            changed = True
            row.pop(KEY, None)
            if want is not None:
                row[KEY] = want
    return json.dumps(rows, separators=(',', ':'), sort_keys=True) \
        if changed else text


def moved_rows(rows, bodies) -> list[str]:
    """The enabled rows whose tags no longer mean what was picked."""
    out = []
    for row in rows or ():
        mark = row.get(KEY)
        if (not bodies or not isinstance(mark, dict)
                or not row.get('enabled', True) or _picked(row) is None):
            continue
        if not _stands(mark, bodies, _dims(row), _picked(row)):
            out.append(str(row.get('name') or row.get('kind') or ''))
    return out


def moved_by_a_sheet(native: dict, prepared_geometry, db) -> str:
    """Why a row of the ``gmsh`` section cannot be applied with the surfaces
    a run embeds now; empty when every one can."""
    if prepared_geometry is None:
        return ''
    tables = {field_id: [row for row in _rows(
        (native.get(section) or {}).get('rows')) or () if row.get(KEY)]
        for field_id, section in (
            ('gmsh.structure.rows', 'structure'),
            ('gmsh.entity_controls.rows', 'entityControls'),
            ('gmsh.native_fields.rows', 'nativeFields'))}
    if not any(tables.values()):
        return ''
    bodies = bodies_of_prepared(prepared_geometry, db)
    return next(filter(None, (refusal(rows, bodies, field_id)
                              for field_id, rows in tables.items())), '')


def refusal(rows, bodies, field_id: str) -> str:
    """Why these rows cannot be applied to *bodies*; empty when they can."""
    names = moved_rows(rows, bodies)
    if not names:
        return ''
    one = len(names) == 1
    return (
        ('the row ' if one else 'the rows ')
        + names_text(repr(name) for name in names) + ' '
        + ROW_FIELDS[field_id] + ' page '
        + ('was' if one else 'were') + ' made before a body was added, '
        'moved, removed, renamed or repaired, a surface was embedded in one, '
        'or the repairs of the import, the angle surfaces are cut at or the '
        'type of a pair were changed, and the entity tags may now belong to other entities. Pick the '
        'entities of ' + ('that row' if one else 'those rows')
        + ' again, or remove ' + ('it' if one else 'them')
        + ', then run again')
