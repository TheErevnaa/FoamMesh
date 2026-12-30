"""Entity picking, labels and physical groups on the Gmsh session (Plan 41 GN4).

Gmsh's own GUI picks points, curves, surfaces and volumes in the model view
(``Geometry > Physical groups > Add``: click, shift-click, ``e`` to end, ``q`` to
abort).  This module is that interaction without a window, so it can be tested
and so the viewport only has to feed it clicks:

* :class:`EntityMap` reads the per-cell entity tags the session writes into
  ``geometry.vtp`` (``gmshEntityDim`` / ``gmshEntityTag``) and the entity table
  of ``session.entities``; a rendered cell id becomes an entity.
* :class:`EntityPicker` is the state machine: a selection filter (Points,
  Curves, Surfaces, Volumes), hover, click, shift-click, accept, abort, and the
  chip list.
* :class:`PhysicalGroupEditor` adds, renames, re-fills and removes physical
  groups over picked entities through the session, and reads them back.
* :func:`entity_labels` is the text and anchor of the "Entity labels" toggle.
* :func:`coherence` is Geometry > Coherence as an explicit action.

Nothing here imports Qt or VTK except :meth:`EntityMap.from_vtp`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import numpy as np

from foammesh.core.quantities import names_text
from foammesh.support.utils import replace_retrying

#: Selection filter -> entity dimension.  ``Cells`` is the mesh element
#: filter of the same chip row (Plan 48 PK, DP-4503; GN13 called it
#: ``Elements``); the mesh viewport carries it and a picked element is the
#: pair ``(ELEMENT_DIM, element tag)``.
FILTERS = {'Points': 0, 'Curves': 1, 'Surfaces': 2, 'Volumes': 3}
CELLS = 'Cells'
ELEMENT_DIM = 4
FILTER_ORDER = tuple(FILTERS) + (CELLS,)
_PREFIX = {0: 'P', 1: 'C', 2: 'S', 3: 'V', ELEMENT_DIM: 'E'}
_DIM_NAME = {0: 'point', 1: 'curve', 2: 'surface', 3: 'volume',
             ELEMENT_DIM: 'element'}

Entity = tuple  # (dim, tag)


class PickRefusal(ValueError):
    """The operation cannot be done; the message says why."""


def chip_text(entity: Entity, name: str = '') -> str:
    """The chip for one entity: ``S12`` or ``S12 inlet``."""
    dim, tag = entity
    base = '%s%s%d' % ('-' if tag < 0 else '', _PREFIX[dim], abs(tag))
    return '%s %s' % (base, name) if name else base


_CHIP = re.compile(r'(-?)([PCSV])([0-9]+)', re.IGNORECASE)
_CHIP_DIM = {'P': 0, 'C': 1, 'S': 2, 'V': 3}


def typed_entity(part: str) -> tuple[str, str]:
    """``(dimension, tag)`` of one typed entity, as text; the dimension is
    '' where none was given. ``S5`` and ``-C5``, as :func:`chip_text` writes
    them, ``2:5`` and ``5`` are read; what they say is not checked here
    (DP-8810, DP-8813)."""
    chip = _CHIP.fullmatch(part)
    if chip:
        return str(_CHIP_DIM[chip[2].upper()]), chip[1] + chip[3]
    dim, _, tag = part.rpartition(':')
    return dim, tag


def typed_as_stored(text: str, dim=None) -> str:
    """DP-8813. The typed list *text* in the form that is stored and sent:
    ``2:5, 3:1``, or ``5, 6`` in a box that takes only dimension *dim*. An
    entry that is not an entity of the box stays as typed, for its refusal."""
    out = []
    for part in re.split(r'[,;\s]+', re.sub(r'\s*:\s*', ':', str(text))):
        given, tag = typed_entity(part)
        if dim is None and given:
            part = f'{given}:{tag}'
        elif dim is not None and given == str(dim):
            part = tag
        if part:
            out.append(part)
    return ', '.join(out)


# --------------------------------------------------------------------------- #
# The model's entities and the cell -> entity map
# --------------------------------------------------------------------------- #

@dataclass
class EntityRecord:
    dim: int
    tag: int
    name: str = ''
    physical: tuple = ()
    centre: tuple = (0.0, 0.0, 0.0)
    xyz: tuple | None = None
    up: tuple = ()
    #: DP-9114. Of a boundary curve of a section: where and how long it is.
    midpoint: tuple | None = None
    length: float | None = None

    @property
    def key(self) -> Entity:
        return (self.dim, self.tag)


class EntityMap:
    """Rendered cell id -> Gmsh entity, plus the entity table."""

    def __init__(self, cell_dim, cell_tag, records: Iterable[EntityRecord] = (),
                 cell_centres=None):
        self.cell_dim = np.asarray(cell_dim, dtype=np.int64)
        self.cell_tag = np.asarray(cell_tag, dtype=np.int64)
        self.records = {r.key: r for r in records}
        self.cell_centres = (None if cell_centres is None
                             else np.asarray(cell_centres, dtype=float))
        self._cells: dict = {}
        for index in range(len(self.cell_dim)):
            self._cells.setdefault(
                (int(self.cell_dim[index]), int(self.cell_tag[index])),
                []).append(index)

    # -- construction ------------------------------------------------------ #

    @classmethod
    def from_session(cls, rows: Iterable[dict], cell_dim=(), cell_tag=(),
                     cell_centres=None) -> 'EntityMap':
        records = [EntityRecord(
            dim=int(r['dim']), tag=int(r['tag']), name=r.get('name') or '',
            physical=tuple(r.get('physical') or ()),
            centre=tuple(r.get('centre') or (0.0, 0.0, 0.0)),
            xyz=tuple(r['xyz']) if r.get('xyz') is not None else None,
            up=tuple(r.get('up') or ()),
            midpoint=(tuple(r['midpoint'])
                      if r.get('midpoint') is not None else None),
            length=r.get('length')) for r in rows]
        return cls(cell_dim, cell_tag, records, cell_centres)

    @classmethod
    def from_vtp(cls, path, rows: Iterable[dict] = ()) -> 'EntityMap':
        """Read ``geometry.vtp`` written by ``session.handover``."""
        import vtk
        from vtk.util.numpy_support import vtk_to_numpy

        reader = vtk.vtkXMLPolyDataReader()
        reader.SetFileName(str(path))
        reader.Update()
        data = reader.GetOutput()
        cell_data = data.GetCellData()
        dim = cell_data.GetArray('gmshEntityDim')
        tag = cell_data.GetArray('gmshEntityTag')
        if dim is None or tag is None:
            raise PickRefusal('%s carries no gmshEntityDim/gmshEntityTag cell '
                              'arrays; it was not written by the Gmsh '
                              'session' % path)
        centres = vtk.vtkCellCenters()
        centres.SetInputData(data)
        centres.Update()
        points = vtk_to_numpy(centres.GetOutput().GetPoints().GetData())
        return cls.from_session(rows, vtk_to_numpy(dim), vtk_to_numpy(tag),
                                points)

    # -- lookups ----------------------------------------------------------- #

    def entity_of_cell(self, cell: int) -> Entity | None:
        if cell < 0 or cell >= len(self.cell_dim):
            return None
        return (int(self.cell_dim[cell]), int(self.cell_tag[cell]))

    def cells_of(self, entity: Entity) -> list:
        return list(self._cells.get(tuple(entity), ()))

    def entities(self, dim: int | None = None) -> list:
        keys = set(self.records) | set(self._cells)
        return sorted(k for k in keys if dim is None or k[0] == dim)

    def name_of(self, entity: Entity) -> str:
        record = self.records.get(tuple(entity))
        return record.name if record else ''

    def anchor(self, entity: Entity):
        """Where a label sits: a point's coordinates, a curve or surface's
        middle cell centre (on the entity, unlike a bounding-box centre), a
        volume's bounding-box centre."""
        entity = tuple(entity)
        record = self.records.get(entity)
        if entity[0] == 0 and record is not None and record.xyz is not None:
            return tuple(record.xyz)
        cells = self._cells.get(entity)
        if cells and self.cell_centres is not None:
            return tuple(self.cell_centres[cells[len(cells) // 2]])
        if record is not None:
            return tuple(record.centre)
        return None


# --------------------------------------------------------------------------- #
# The picker
# --------------------------------------------------------------------------- #

class EntityPicker:
    """Selection filter, hover, add / extend, accept, abort.

    ``begin`` starts a pick for a purpose (a physical group, a transform, an
    entity-list field); ``hover`` and ``click`` take what the viewport's cell
    picker returned (a cell id, or a world point for a point entity);
    ``accept`` (Enter, ``e``) hands the chips to the purpose; ``abort``
    (Escape, ``q``) drops them and says the pick was cancelled.
    """

    def __init__(self, entity_map: EntityMap, point_tolerance: float = 0.0):
        self.map = entity_map
        self.point_tolerance = float(point_tolerance)
        self._filter = 'Surfaces'
        self._hover: Entity | None = None
        self._chosen: list = []
        self._on_accept: Callable | None = None
        self._on_abort: Callable | None = None
        self._listeners: list = []
        self._active = False
        #: DP-6153: entities hidden from the viewport (Gmsh's ``h``); they are
        #: neither drawn nor picked until shown again.
        self.hidden: set = set()
        #: DP-6159. What the last pick accepted, kept lit in the viewport
        #: until the next pick begins (or ``preview`` shows something else).
        self.last_accepted: tuple = ()
        #: DP-6155: the last surface clicked and which parent volume it chose.
        self._volume_turn: tuple = (None, 0)

    # -- state ------------------------------------------------------------- #

    @property
    def active(self) -> bool:
        return self._active

    @property
    def filter(self) -> str:
        return self._filter

    @property
    def hovered(self) -> Entity | None:
        return self._hover

    @property
    def selection(self) -> tuple:
        return tuple(self._chosen)

    def chips(self) -> list:
        return [chip_text(e, self.map.name_of(e)) for e in self._chosen]

    def subscribe(self, listener: Callable[[str], None]) -> None:
        self._listeners.append(listener)

    def _notify(self, what: str) -> None:
        for listener in list(self._listeners):
            listener(what)

    # -- the interaction --------------------------------------------------- #

    def set_filter(self, name: str) -> None:
        if name not in FILTER_ORDER:
            raise PickRefusal('selection filter %r is not one of %s'
                              % (name, ', '.join(FILTER_ORDER)))
        if name != self._filter:
            self._filter = name
            self._hover = None
            # Picks of another kind are not mixed into one list.
            dim = ELEMENT_DIM if name == CELLS else FILTERS[name]
            self._chosen = [e for e in self._chosen if e[0] == dim]
            self._notify('filter')

    def begin(self, filter_name: str | None = None, *,
              on_accept: Callable | None = None,
              on_abort: Callable | None = None) -> None:
        if filter_name:
            self.set_filter(filter_name)
        self._chosen = []
        self._hover = None
        self.last_accepted = ()
        self._on_accept, self._on_abort = on_accept, on_abort
        self._active = True
        self._notify('begin')

    def resolve(self, cell: int | None = None, world=None) -> Entity | None:
        """The entity under the cursor for the current filter, or None."""
        if self._filter == CELLS:
            return None             # the mesh viewport answers: click_element
        dim = FILTERS[self._filter]
        if dim == 0:
            return self._nearest_point(world)
        if cell is None:
            return None
        found = self.map.entity_of_cell(int(cell))
        if found is None or found in self.hidden:
            return None
        if found[0] == dim:
            return found
        if dim == 3 and found[0] == 2:
            record = self.map.records.get(found)
            if record is not None and record.up:
                parents = [int(t) for t in record.up
                           if (3, int(t)) not in self.hidden]
                if not parents:
                    return None
                last, turn = self._volume_turn
                return (3, parents[turn % len(parents)
                                   if last == found else 0])
        return None

    def _nearest_point(self, world) -> Entity | None:
        if world is None:
            return None
        target = np.asarray(world, dtype=float)
        best, best_distance = None, None
        for key, record in self.map.records.items():
            if key[0] != 0 or record.xyz is None or key in self.hidden:
                continue
            distance = float(np.linalg.norm(np.asarray(record.xyz) - target))
            if best_distance is None or distance < best_distance:
                best, best_distance = key, distance
        if best is None:
            return None
        if self.point_tolerance and best_distance > self.point_tolerance:
            return None
        return best

    def hover(self, cell: int | None = None, world=None) -> Entity | None:
        found = self.resolve(cell, world) if self._active else None
        if found != self._hover:
            self._hover = found
            self._notify('hover')
        return found

    def click(self, cell: int | None = None, world=None, *,
              shift: bool = False, toggle: bool = False) -> Entity | None:
        """A click replaces the pending list; shift-click or ctrl-click extends
        it (and removes the entity when it is already in the list). A plain
        click on nothing clears the list (DP-6157)."""
        if not self._active:
            return None
        self._turn_volume(cell)
        found = self.resolve(cell, world)
        if found is None:
            if not (shift or toggle) and self._chosen:
                self._chosen = []
                self._notify('selection')
            return None
        if shift or toggle:
            if found in self._chosen:
                self._chosen.remove(found)
            else:
                self._chosen.append(found)
        else:
            self._chosen = [found]
        self._notify('selection')
        return found

    def _turn_volume(self, cell) -> None:
        """A second click on the same surface under the Volumes filter moves
        to the next volume that surface bounds (DP-6155), so the inner of
        two nested volumes can be picked; any other click starts over."""
        if self._filter != 'Volumes' or cell is None:
            return
        face = self.map.entity_of_cell(int(cell))
        last, turn = self._volume_turn
        if face is not None and face == last:
            record = self.map.records.get(face)
            parents = [t for t in (record.up if record else ())
                       if (3, int(t)) not in self.hidden]
            self._volume_turn = (face, (turn + 1) % max(len(parents), 1))
        else:
            self._volume_turn = (face, 0)

    def preview(self, entities) -> None:
        """Light *entities* in the viewport without a pick (a row's stored
        tags); an empty list clears it."""
        self.last_accepted = tuple(tuple(e) for e in entities)
        self._notify('selection')

    def hide(self, entities=None) -> int:
        """Hide the given entities (default: the pending picks); Gmsh's ``h``."""
        targets = [tuple(e) for e in (self._chosen if entities is None
                                      else entities)]
        self.hidden.update(targets)
        self._chosen = [e for e in self._chosen if e not in self.hidden]
        self._hover = None
        self._notify('hidden')
        self._notify('selection')
        return len(targets)

    def show_all(self) -> None:
        """Show everything again; Gmsh's ``Shift+h``."""
        if self.hidden:
            self.hidden.clear()
            self._notify('hidden')

    def undo(self) -> Entity | None:
        """Drop the last entity picked (Gmsh's ``u``)."""
        if not self._active or not self._chosen:
            return None
        gone = self._chosen.pop()
        self._notify('selection')
        return gone

    def select_many(self, entities, *, remove: bool = False,
                    extend: bool = False) -> int:
        """A box selection (DP-6152): the entities of the filter's dimension
        among ``entities`` replace the list, join it (``extend``) or leave it
        (``remove``). Returns how many it touched."""
        if not self._active or self._filter == CELLS:
            return 0
        dim = FILTERS[self._filter]
        hit = [tuple(e) for e in entities if e[0] == dim]
        if remove:
            self._chosen = [e for e in self._chosen if e not in hit]
        else:
            base = list(self._chosen) if extend else []
            self._chosen = base + [e for e in hit if e not in base]
        self._notify('selection')
        return len(hit)

    def hover_element(self, tag: int | None) -> Entity | None:
        """The mesh viewport's hover under the Cells filter."""
        found = ((ELEMENT_DIM, int(tag)) if self._active
                 and self._filter == CELLS and tag is not None else None)
        if found != self._hover:
            self._hover = found
            self._notify('hover')
        return found

    def click_element(self, tag: int | None, *,
                      shift: bool = False) -> Entity | None:
        """A click on a mesh element (its tag) under the Cells filter; the
        same rules as :meth:`click`."""
        if not self._active or self._filter != CELLS or tag is None:
            return None
        found = (ELEMENT_DIM, int(tag))
        if shift:
            if found in self._chosen:
                self._chosen.remove(found)
            else:
                self._chosen.append(found)
        else:
            self._chosen = [found]
        self._notify('selection')
        return found

    def remove_chip(self, entity: Entity) -> None:
        entity = tuple(entity)
        if entity in self._chosen:
            self._chosen.remove(entity)
            self._notify('selection')

    def accept(self) -> tuple:
        if not self._active:
            raise PickRefusal('there is no pick in progress')
        if not self._chosen:
            raise PickRefusal('nothing is picked; click an entity, or abort')
        chosen = tuple(self._chosen)
        callback = self._on_accept
        self._finish()
        self.last_accepted = chosen
        self._notify('accept')
        if callback is not None:
            callback(chosen)
        return chosen

    def abort(self) -> None:
        if not self._active:
            return
        callback = self._on_abort
        self._finish()
        self._notify('abort')
        if callback is not None:
            callback()

    def _finish(self) -> None:
        self._active = False
        self._hover = None
        self._chosen = []
        self._on_accept = self._on_abort = None

    def key(self, key: str) -> bool:
        """Gmsh's keys: ``e`` / Enter ends, ``q`` / Escape aborts, ``u`` / Backspace undoes the last pick, ``h`` / ``x`` hides it, Shift+``h`` / Shift+``x`` shows all."""
        if not self._active:
            return False
        if key in ('e', 'E', 'Return', 'Enter'):
            try:
                self.accept()
            except PickRefusal:
                return False
            return True
        if key in ('q', 'Q', 'Escape'):
            self.abort()
            return True
        if key in ('u', 'U', 'BackSpace'):
            return self.undo() is not None
        # Gmsh hides with h and shows with Shift+h; the plane handle owns H in
        # this window, so x and Shift+x do the same.
        if key in ('h', 'x'):
            return self.hide() > 0
        if key in ('H', 'X'):
            had = bool(self.hidden)
            self.show_all()
            return had
        return False


# --------------------------------------------------------------------------- #
# Labels
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Label:
    entity: Entity
    text: str
    xyz: tuple


def entity_labels(entity_map: EntityMap, kinds: Iterable[str] = (
        'Points', 'Curves', 'Surfaces', 'Volumes'), *,
        with_names: bool = True) -> list:
    """The labels of the "Entity labels" toggle, one per entity of the kinds."""
    wanted = {FILTERS[k] for k in kinds if k in FILTERS}
    out = []
    for entity in entity_map.entities():
        if entity[0] not in wanted:
            continue
        where = entity_map.anchor(entity)
        if where is None:
            continue
        name = entity_map.name_of(entity) if with_names else ''
        out.append(Label(entity, chip_text(entity, name), tuple(where)))
    return out


# --------------------------------------------------------------------------- #
# Physical groups
# --------------------------------------------------------------------------- #

@dataclass
class PhysicalGroup:
    dim: int
    tag: int
    name: str
    entities: tuple

    @property
    def title(self) -> str:
        return self.name or ('%s group %d' % (_DIM_NAME[self.dim], self.tag))


class PhysicalGroupEditor:
    """Add / remove / rename / re-fill physical groups over picked entities.

    *session* is the :class:`GmshSession` client (or anything with
    ``call(op, *args, **kwargs)``).  Every change is a plain Gmsh API call, so
    it is logged and replayed with the rest of the model.
    """

    def __init__(self, session, before_change=None, own=None, changed=None,
                 now=None):
        self._session = session
        #: ``now(dim, tags)``: the numbers picked entities have on a model
        #: whose boundary layers are grown (DP-8133).
        self._now = now or (lambda dim, tags: list(tags))
        #: Called with every group of the model after one was changed: the
        #: names a run gives its patches follow them (DP-8064).
        self._changed = changed or (lambda groups: None)
        #: The :class:`OwnGroups` that keeps what is changed here.
        self._own = own
        #: Called with the dimension of a group before it is changed; it
        #: raises when the group may not change (DP-7902).
        self._before_change = before_change or (lambda dim: None)

    def groups(self) -> list:
        reply = self._session.call('session.physical_groups')
        return [PhysicalGroup(g['dim'], g['tag'], g['name'],
                              tuple(g['entities'])) for g in reply['groups']]

    def _find(self, dim: int, tag: int) -> PhysicalGroup:
        for group in self.groups():
            if (group.dim, group.tag) == (dim, tag):
                return group
        raise PickRefusal('there is no %s physical group %d'
                          % (_DIM_NAME.get(dim, dim), tag))

    @staticmethod
    def _members(entities) -> tuple:
        entities = [tuple(e) for e in entities]
        if not entities:
            raise PickRefusal('pick at least one entity first')
        dims = {e[0] for e in entities}
        if ELEMENT_DIM in dims:
            raise PickRefusal('mesh elements cannot be put in a physical '
                              'group; pick points, curves, surfaces or '
                              'volumes')
        if len(dims) != 1:
            raise PickRefusal(
                'a physical group holds one kind of entity; the pick mixes %s'
                % ', '.join(_DIM_NAME[d] + 's' for d in sorted(dims)))
        return dims.pop(), tuple(sorted({e[1] for e in entities}))

    def _own_word(self, dim: int, name: str, tag: int = -1) -> None:
        """Refuse a name the mesh files would hold as another group's.

        DP-8872. `wall top` and `wall_top` are one word there. A group of
        curves or points beside a volume is in no such file.
        """
        from foammesh.core.export.poly_mesh_writer import one_word

        for group in self.groups() if dim >= 2 else ():
            if group.dim != dim or group.tag == tag or not group.name:
                continue
            found = one_word((group.name, name))
            if found:
                raise PickRefusal(
                    f'{name!r} and the {_DIM_NAME[dim]} group '
                    f'{group.name!r} would both be called {found[2]} in the '
                    'OpenFOAM mesh; give it another name')

    def add(self, name: str, entities, tag: int = -1) -> PhysicalGroup:
        name = (name or '').strip()
        if not name:
            raise PickRefusal('a physical group needs a name; it is what the '
                              'mesh files carry')
        dim, tags = self._members(entities)
        for group in self.groups():
            if group.dim == dim and group.name == name:
                raise PickRefusal(
                    'a %s physical group named %r already exists (tag %d); '
                    'rename it or use Set members' % (_DIM_NAME[dim], name,
                                                      group.tag))
        self._own_word(dim, name)
        self._before_change(dim)
        made = self._session.call('model.addPhysicalGroup', dim,
                                  self._now(dim, tags),
                                  tag=int(tag), name=name)
        return self._kept(PhysicalGroup(dim, int(made), name, tags))

    def _kept(self, group: PhysicalGroup) -> PhysicalGroup:
        if self._own is not None:
            self._own.keep(self._session, group)
            self._changed(self.groups())
        return group

    def set_members(self, dim: int, tag: int, entities) -> PhysicalGroup:
        """Replace a group's members (Gmsh re-adds a group under its tag)."""
        old = self._find(dim, tag)
        new_dim, tags = self._members(entities)
        if new_dim != dim:
            raise PickRefusal('group %d holds %ss; the pick is %ss'
                              % (tag, _DIM_NAME[dim], _DIM_NAME[new_dim]))
        self._replace(dim, tag, old.name, tags)
        return self._kept(PhysicalGroup(dim, tag, old.name, tags))

    def rename(self, dim: int, tag: int, name: str) -> PhysicalGroup:
        name = (name or '').strip()
        if not name:
            raise PickRefusal('a physical group needs a name')
        old = self._find(dim, tag)
        for group in self.groups():
            if (group.dim == dim and group.name == name
                    and group.tag != tag):
                raise PickRefusal('a %s physical group named %r already '
                                  'exists' % (_DIM_NAME[dim], name))
        self._own_word(dim, name, tag)
        self._replace(dim, tag, name, old.entities)
        return self._kept(PhysicalGroup(dim, tag, name, old.entities))

    def _replace(self, dim: int, tag: int, name: str, tags) -> None:
        """Re-create a group under its own tag.

        Measured on Gmsh 4.15.2: ``setPhysicalName`` keeps the first name it
        was given, and ``addPhysicalGroup`` with a tag in use is refused
        ("Physical surface N already exists"), so a rename or a new member
        list is a remove followed by an add under the same tag.
        """
        self._before_change(dim)
        self._session.call('model.removePhysicalGroups', [[dim, tag]])
        self._session.call('model.addPhysicalGroup', dim,
                           self._now(dim, tags), tag=int(tag), name=name)

    def remove(self, dim: int, tag: int) -> None:
        self._find(dim, tag)
        self._before_change(dim)
        self._session.call('model.removePhysicalGroups', [[dim, tag]])
        if self._own is not None:
            self._own.held.pop((dim, tag), None)
            self._own.save()
            self._changed(self.groups())


class OwnGroups:
    """DP-8010. The physical groups a person made or changed in the session.

    They are in the session's model and nowhere else, and that model starts
    again from the prepared geometry whenever a body, an importer option or an
    entity control changes: the groups were gone without a word. They are made
    again, each on the entities that lie where the picked ones lay, whatever
    those are numbered now; one whose entities are not there is named. They
    are kept with the project, for the next time it is opened (DP-8058).
    """

    def __init__(self, case_path=None):
        self._path = case_path and (
            Path(case_path) / 'foammesh' / 'gmsh' / 'own_groups.json')
        #: ``{(dim, tag): (name, [(tag, box, how many lie there, of all)])}``
        self.held: dict = {}
        #: DP-8324. The same key -> what the group held before a fillet or
        #: another step cut its entities back, the last first, for its Undo.
        self.earlier: dict = {}
        #: The names of those that could not be made again, not told yet.
        self.lost: list = []
        #: ``picked()``: the entity rows a person picks from while the model
        #: holds others, its boundary layers grown (DP-8133); else ``None``.
        self.picked = lambda: None
        try:
            for dim, tag, name, *picks in json.loads(self._path.read_text(
                    encoding='utf-8')) if self._path else ():
                picks = [[(of, tuple(box), alike, count)
                          for of, box, alike, count in picked]
                         for picked in picks]
                self.held[(dim, tag)] = (name, picks[0])
                self.earlier[(dim, tag)] = picks[1:]
        except (OSError, IndexError, TypeError, ValueError):
            self.held, self.earlier = {}, {}

    def save(self) -> None:
        if self._path is None or not (self.held or self._path.exists()):
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        scratch = self._path.with_suffix('.json.tmp')
        scratch.write_text(json.dumps(
            [[*key, *group, *self.earlier.get(key, ())]
             for key, group in self.held.items()]),
            encoding='utf-8')
        replace_retrying(scratch, self._path)

    def take(self, held) -> None:
        self.held = dict(held)
        self.save()

    def forget(self) -> None:
        self.lost = []
        self.take({})

    def _boxes(self, session, dim: int) -> dict:
        return {int(row['tag']): tuple(float(v) for v in row['bbox'])
                for row in self.picked() or entity_rows(session)
                if int(row['dim']) == dim and row.get('bbox')}

    @staticmethod
    def _there(box, boxes: dict) -> list:
        near = 1e-6 * max((abs(v) for v in box), default=0.) or 1e-12
        return [tag for tag, other in boxes.items()
                if all(abs(a - b) <= near for a, b in zip(box, other))]

    def keep(self, session, group: PhysicalGroup) -> None:
        boxes = self._boxes(session, group.dim)
        self.held[(group.dim, group.tag)] = (group.name, [
            (tag, boxes[tag], len(self._there(boxes[tag], boxes)), len(boxes))
            for tag in group.entities if tag in boxes])
        self.earlier.pop((group.dim, group.tag), None)
        self.save()

    def follow(self, session) -> None:
        """DP-8324. A step cut entities back, or was undone: the groups hold
        them still, as the session has them, and their boxes are other ones.
        """
        if not self.held:
            return
        now = {(group.dim, group.tag): group
               for group in PhysicalGroupEditor(session).groups()}
        for key, (_name, picked) in list(self.held.items()):
            if key not in now or not now[key].entities:
                continue
            earlier = self.earlier.get(key, [])
            self.keep(session, now[key])
            places = [row[1] for row in self.held[key][1]]
            if earlier and places == [row[1] for row in earlier[0]]:
                earlier = earlier[1:]                   # the step was undone
            elif places != [row[1] for row in picked]:
                earlier = [picked, *earlier]
            self.earlier[key] = earlier
        self.save()

    def _now(self, picked, boxes: dict):
        """The tags of the *picked* entities now; None when one is gone or
        cannot be told from another."""
        found = []
        for tag, box, alike, count in picked:
            there = self._there(box, boxes)
            if len(there) == alike == 1:
                found.append(there[0])
            elif tag in there and (len(there), len(boxes)) == (alike, count):
                found.append(tag)
            else:
                return None
        return sorted(found) or None

    def make_again(self, session) -> None:
        if not self.held:
            return
        held, self.held = self.held, {}
        before, self.earlier = self.earlier, {}
        editor = PhysicalGroupEditor(session)
        for (dim, tag), (name, picked) in held.items():
            try:
                boxes = self._boxes(session, dim)
                states = [picked, *before.get((dim, tag), ())]
                tags = None
                while tags is None and states:
                    tags = self._now(states.pop(0), boxes)
                if tags is None:
                    raise PickRefusal('its entities are not there')
                same = next((group for group in editor.groups()
                             if (group.dim, group.tag) == (dim, tag)), None)
                if same is not None and set(same.entities) == set(tags):
                    if same.name != name:       # one of the build, renamed
                        editor._replace(dim, tag, name, tags)
                else:
                    tag = editor.add(name, [(dim, t) for t in tags],
                                     tag=-1 if same else tag).tag
                self.keep(session, PhysicalGroup(dim, tag, name, tuple(tags)))
                self.earlier[(dim, tag)] = states
            except Exception:                        # noqa: BLE001
                self.lost.append(name)
        self.save()

    def told(self) -> str:
        """What to say of the groups that could not be made again, once."""
        names, self.lost = self.lost, []
        if not names:
            return ''
        one = len(names) == 1
        return (('The physical group ' if one else 'The physical groups ')
                + names_text(repr(name) for name in names)
                + (' was' if one else ' were') + ' removed: the geometry '
                'changed, and the entities ' + ('it' if one else 'they')
                + ' held are no longer where they were picked. Pick them '
                'again and add ' + ('the group' if one else 'the groups')
                + ' again.')


def coherence(session) -> dict:
    """Geometry > Coherence: remove duplicate entities on the open model."""
    return session.call('session.coherence')


def entity_rows(session) -> list:
    return session.call('session.entities')['entities']
