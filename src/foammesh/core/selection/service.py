"""Stable, engine-neutral scope selection and viewport coordination."""
from __future__ import annotations

import os
import sys
import weakref
from dataclasses import dataclass, replace
from enum import Enum
from typing import Callable, Iterable
from uuid import uuid4
from weakref import WeakSet


class SelectionError(ValueError):
    pass


#: Every live service, so the facade can republish the prepared scope
#: catalogue without owning a reference to the GUI that reads it.
_LIVE_SERVICES: 'WeakSet[SelectionService]' = WeakSet()

#: Owners whose entities belong to one case and to no other.
CASE_OWNED = ('prepared-groups', 'prepared-regions')


def _case_key(case_path) -> str:
    """One comparable spelling of a case directory."""
    try:
        return os.path.normcase(os.path.abspath(os.fspath(case_path)))
    except TypeError:
        return str(case_path)


def notify_prepared_case(case_path, db) -> None:
    """Republish the prepared scope catalogue of *case_path* everywhere.

    Plan 33 CURVE-01/FIELD-02. The catalogue was filled once, by whichever
    control panel happened to be built first, and never again: preparing the
    geometry a second time, or opening another case, left every picker
    offering the scopes of the geometry that was prepared when that panel was
    constructed. The facade calls this the moment a revision is materialized
    or selected and the moment a case is attached, so the one writer of the
    catalogue hears about the change rather than waiting to be asked.
    """
    for service in tuple(_LIVE_SERVICES):
        try:
            service.synchronize_prepared_case(case_path, db)
        except (AttributeError, FileNotFoundError, KeyError, OSError,
                ValueError):
            continue


class SelectionKind(str, Enum):
    GEOMETRY_SOURCE = 'geometry_source'
    SURFACE_GROUP = 'surface_group'
    CLOSED_VOLUME = 'closed_volume'
    REGION = 'region'
    CELL_ZONE = 'cell_zone'
    FACE_ZONE = 'face_zone'
    CANONICAL_GROUP = 'canonical_group'


class SelectionStatus(str, Enum):
    VALID = 'valid'
    STALE = 'stale'
    ORPHAN = 'orphan'


@dataclass(frozen=True)
class SelectionEntity:
    stable_id: str
    label: str
    kind: SelectionKind
    geometry_ids: tuple[str, ...] = ()
    status: SelectionStatus = SelectionStatus.VALID
    owner: str = 'project'
    removable: bool = True
    metadata: tuple[tuple[str, object], ...] = ()

    def __post_init__(self):
        stable_id = str(self.stable_id).strip()
        if not stable_id:
            raise SelectionError('selection entity requires a stable ID')
        object.__setattr__(self, 'stable_id', stable_id)
        object.__setattr__(
            self, 'geometry_ids',
            tuple(dict.fromkeys(str(value) for value in self.geometry_ids)))

    @property
    def status_label(self) -> str:
        return {
            SelectionStatus.VALID: 'Available',
            SelectionStatus.STALE: 'Stale',
            SelectionStatus.ORPHAN: 'Missing geometry',
        }[self.status]

    def to_dict(self) -> dict:
        return {
            'stable_id': self.stable_id,
            'label': self.label,
            'kind': self.kind.value,
            'geometry_ids': list(self.geometry_ids),
            'status': self.status.value,
            'status_label': self.status_label,
            'owner': self.owner,
            'removable': self.removable,
            'metadata': dict(self.metadata),
        }


@dataclass(frozen=True)
class SelectionSnapshot:
    selected_ids: tuple[str, ...] = ()
    preview_ids: tuple[str, ...] = ()
    hidden_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            'selected_ids': list(self.selected_ids),
            'preview_ids': list(self.preview_ids),
            'hidden_ids': list(self.hidden_ids),
        }


class SelectionSignal:
    """Small dependency-free signal used by core and straightforward tests.

    DP-6407. The service lives as long as the app, so a strong reference to a
    bound method kept every row panel that subscribed -- and through it the
    whole task page, its forms and editors -- alive after File > Close:
    ~7,000 Python objects and the wrappers of ~2,900 deleted widgets a round
    in the live soak. A bound method is held weakly, and a listener whose Qt
    object has been deleted is dropped, so subscribing does not keep a page.
    Plain functions and lambdas are still held strongly: nothing else owns
    them.
    """

    def __init__(self):
        self._listeners: list = []

    @staticmethod
    def _entry(listener: Callable):
        if getattr(listener, '__self__', None) is not None and hasattr(listener, '__func__'):
            return weakref.WeakMethod(listener)
        return listener

    @staticmethod
    def _resolve(entry):
        """The callable, or None once its owner is gone (or its widget deleted)."""
        listener = entry() if isinstance(entry, weakref.WeakMethod) else entry
        if listener is None:
            return None
        owner = getattr(listener, '__self__', None)
        if owner is not None and _deleted_qt_object(owner):
            return None
        return listener

    def _live(self) -> list[Callable]:
        live, kept = [], []
        for entry in self._listeners:
            listener = self._resolve(entry)
            if listener is not None:
                live.append(listener)
                kept.append(entry)
        self._listeners = kept
        return live

    def connect(self, listener: Callable) -> None:
        if listener not in self._live():
            self._listeners.append(self._entry(listener))

    def disconnect(self, listener: Callable) -> None:
        self._listeners = [entry for entry in self._listeners
                           if self._resolve(entry) not in (None, listener)]

    def emit(self, *args) -> None:
        for listener in self._live():
            listener(*args)


def _deleted_qt_object(owner) -> bool:
    """True for a Qt wrapper whose C++ object is gone (shiboken, if loaded)."""
    shiboken = sys.modules.get('shiboken6')
    if shiboken is None:
        return False
    try:
        return isinstance(owner, shiboken.Shiboken.Object) and not shiboken.isValid(owner)
    except Exception:                                       # noqa: BLE001
        return False


class SelectionService:
    """Single writer of selection, preview, visibility, and orphan state."""

    def __init__(self):
        self.selection_changed = SelectionSignal()
        self.preview_changed = SelectionSignal()
        self.visibility_changed = SelectionSignal()
        self.orphan_changed = SelectionSignal()
        self.state_changed = SelectionSignal()
        #: Emitted with the live :class:`PickRequest`, or None when it ends.
        self.pick_changed = SelectionSignal()
        self._pick = None
        self._pick_driver: Callable | None = None
        self._pick_source = None
        self._pick_reason = ''
        self._entities: dict[str, SelectionEntity] = {}
        self._snapshot = SelectionSnapshot()
        self._renderer: Callable | None = None
        self._active_editor: tuple[
            str, Callable[[tuple[str, ...]], None], frozenset[str]] | None = None
        self._applying_renderer = False
        #: The case the prepared-geometry owners were last published for.
        self._prepared_case_key = ''
        _LIVE_SERVICES.add(self)

    def entities(
            self, *, kinds: Iterable[SelectionKind | str] | None = None,
            include_invalid: bool = True) -> tuple[SelectionEntity, ...]:
        allowed = (
            {SelectionKind(value) for value in kinds}
            if kinds is not None else None)
        return tuple(
            entity for entity in self._entities.values()
            if (allowed is None or entity.kind in allowed)
            and (include_invalid or entity.status is SelectionStatus.VALID))

    def entity(self, stable_id: str) -> SelectionEntity | None:
        return self._entities.get(str(stable_id))

    def register(self, entity: SelectionEntity) -> SelectionEntity:
        self._entities[entity.stable_id] = entity
        if entity.status is not SelectionStatus.VALID:
            self.orphan_changed.emit(entity.to_dict())
        self._apply()
        return entity

    def synchronize(
            self, entities: Iterable[SelectionEntity], *, owner: str) -> None:
        incoming = {item.stable_id: item for item in entities}
        for stable_id, entity in tuple(self._entities.items()):
            if entity.owner == owner and stable_id not in incoming:
                self._entities[stable_id] = replace(
                    entity, status=SelectionStatus.ORPHAN)
                self.orphan_changed.emit(
                    self._entities[stable_id].to_dict())
        for entity in incoming.values():
            if entity.owner != owner:
                entity = replace(entity, owner=owner)
            self._entities[entity.stable_id] = entity
        self._apply()

    def remove_owner(self, owner: str) -> None:
        removed = {
            stable_id for stable_id, entity in self._entities.items()
            if entity.owner == owner}
        for stable_id in removed:
            del self._entities[stable_id]
        self._snapshot = SelectionSnapshot(
            tuple(value for value in self._snapshot.selected_ids
                  if value not in removed),
            tuple(value for value in self._snapshot.preview_ids
                  if value not in removed),
            tuple(value for value in self._snapshot.hidden_ids
                  if value not in removed),
        )
        self._apply()

    def set_status(
            self, stable_id: str, status: SelectionStatus | str) -> None:
        stable_id = str(stable_id)
        if stable_id not in self._entities:
            raise SelectionError(f'unknown stable selection ID: {stable_id}')
        self._entities[stable_id] = replace(
            self._entities[stable_id], status=SelectionStatus(status))
        self.orphan_changed.emit(self._entities[stable_id].to_dict())
        self._apply()

    def snapshot(self) -> SelectionSnapshot:
        return self._snapshot

    def restore(self, snapshot: SelectionSnapshot) -> None:
        if not isinstance(snapshot, SelectionSnapshot):
            raise TypeError('selection snapshot is required')
        self._snapshot = snapshot
        self.selection_changed.emit(snapshot.selected_ids)
        self.preview_changed.emit(snapshot.preview_ids)
        self.visibility_changed.emit(snapshot.hidden_ids)
        self._apply()

    def select(self, stable_ids: Iterable[str]) -> None:
        values = self._validated(stable_ids)
        if values == self._snapshot.selected_ids:
            return
        self._snapshot = replace(self._snapshot, selected_ids=values)
        self.selection_changed.emit(values)
        self._apply()

    def preview(self, stable_ids: Iterable[str]) -> None:
        values = self._validated(stable_ids)
        if values == self._snapshot.preview_ids:
            return
        self._snapshot = replace(self._snapshot, preview_ids=values)
        self.preview_changed.emit(values)
        self._apply()

    def clear_preview(self) -> None:
        self.preview(())

    def set_hidden(self, stable_ids: Iterable[str]) -> None:
        values = self._validated(stable_ids, allow_invalid=True)
        if values == self._snapshot.hidden_ids:
            return
        self._snapshot = replace(self._snapshot, hidden_ids=values)
        self.visibility_changed.emit(values)
        self._apply()

    # -- the one Pick tool (Plan 42 SG13) ------------------------------------ #

    @property
    def pick_source(self):
        """The object behind the driver (the picker's panel), or None."""
        if self._driver() is None:
            return None
        source = self._pick_source
        return source() if isinstance(source, weakref.ref) else source

    def set_pick_driver(self, driver: Callable | None, source=None) -> None:
        """Register the picker that serves requests; ``driver(request)``
        returns True when it started, False (after ``refuse``) when not.

        DP-6407. The service outlives every page: a bound-method driver and
        its source are held weakly, so a closed project's picker panel (and
        its page) is not kept, and a deleted picker counts as no picker.
        """
        if driver is None:
            self._pick_driver = None
            self._pick_source = None
            return
        self._pick_driver = SelectionSignal._entry(driver)
        try:
            self._pick_source = (weakref.ref(source) if source is not None
                                 else None)
        except TypeError:
            self._pick_source = source

    def _driver(self) -> Callable | None:
        """The live driver, or None (dropped once its owner is gone)."""
        if self._pick_driver is None:
            return None
        driver = SelectionSignal._resolve(self._pick_driver)
        if driver is None:
            self._pick_driver = None
            self._pick_source = None
        return driver

    def has_pick_driver(self) -> bool:
        return self._driver() is not None

    @property
    def active_pick(self):
        return self._pick

    @property
    def pick_reason(self) -> str:
        """Why the last request was refused, or ''."""
        return self._pick_reason

    def refuse(self, reason: str) -> None:
        self._pick_reason = str(reason)

    def begin_pick(self, request, *, engine: str = 'gmsh',
                   mesh_on_screen: bool | None = None) -> bool:
        """Ask the Pick tool to serve *request*; False says why in
        :attr:`pick_reason`.

        Cells and Patches are offered only while a mesh is on screen:
        *mesh_on_screen* says so, and ``None`` asks the viewport that shows
        the mesh (Plan 48 PK)."""
        from .pick import MESH_FILTERS, pick_filters

        self._pick_reason = ''
        if mesh_on_screen is None:
            from .mesh_on_screen import mesh_on_screen as _on_screen
            mesh_on_screen = _on_screen()
        offered = pick_filters(engine, mesh_on_screen=mesh_on_screen)
        missing = [name for name in request.filters if name not in offered]
        if missing and not mesh_on_screen and all(
                name in MESH_FILTERS for name in missing):
            self._pick_reason = (
                'There is no mesh on screen to pick %s in; generate or load '
                'a mesh first.' % ', '.join(missing).lower())
            return False
        if missing:
            self._pick_reason = (
                '%s cannot be picked with the %s engine here.'
                % (', '.join(missing), engine))
            return False
        driver = self._driver()
        if driver is None:
            self._pick_reason = (
                'There is no viewport to pick in; open the Geometry step '
                'first.')
            return False
        if self._pick is not None:
            self.cancel_pick()
        self._pick = request
        started = False
        try:
            started = bool(driver(request))
        finally:
            if not started:
                self._pick = None
        if started:
            self.pick_changed.emit(request)
        return started

    def accept_pick(self, chosen: Iterable) -> bool:
        """Finish the live request with *chosen*; False when none is live."""
        request, self._pick = self._pick, None
        if request is None:
            return False
        chosen = tuple(tuple(c) if isinstance(c, (list, tuple)) else c
                       for c in chosen)
        if request.multiplicity == 'one':
            chosen = chosen[:1]
        if request.on_accept is not None:
            request.on_accept(chosen)
        self.pick_changed.emit(None)
        return True

    def cancel_pick(self) -> bool:
        request, self._pick = self._pick, None
        if request is None:
            return False
        if request.on_cancel is not None:
            request.on_cancel()
        self.pick_changed.emit(None)
        return True

    def attach_editor(
            self, callback: Callable[[tuple[str, ...]], None],
            allowed_ids: Iterable[str]) -> str:
        token = uuid4().hex
        self._active_editor = (
            token, callback, frozenset(str(value) for value in allowed_ids))
        return token

    def detach_editor(self, token: str) -> None:
        if self._active_editor and self._active_editor[0] == token:
            self._active_editor = None

    def viewport_picked(self, geometry_ids: Iterable[str], *,
                        expand: str | None = None,
                        toggle: bool = False) -> tuple[str, ...]:
        """Turn a set of picked geometry ids into a selection.

        Matching on any intersection was what made one face of the imported
        duct light up all six: the closed-volume entity carries every face,
        so touching one of them touched the volume. An entity now matches
        only when the pick covers *all* of its geometry, which makes the
        finest thing under the cursor the answer; the volume is reached by
        picking every face of it, or by asking for it with ``expand``.

        :param expand: ``'volume'`` selects the closed volume owning the
            pick - what Shift+click sends.
        :param toggle: fold the match into the current selection instead of
            replacing it - what Ctrl+click sends.
        """
        if self._applying_renderer:
            return self._snapshot.selected_ids
        picked = {str(value) for value in geometry_ids}
        valid = [entity for entity in self._entities.values()
                 if entity.status is SelectionStatus.VALID]
        matched = [entity for entity in valid
                   if self._covered_by(entity, picked)]
        if expand == 'volume':
            owners = [entity for entity in valid
                      if entity.kind is SelectionKind.CLOSED_VOLUME
                      and picked.intersection(entity.geometry_ids)]
            if owners:
                matched = owners
        matches = self._coarsest(matched)
        if toggle:
            matches = self._toggled(matches)
        if self._active_editor:
            _token, callback, allowed = self._active_editor
            matches = tuple(value for value in matches if value in allowed)
            callback(matches)
        self.select(matches)
        return matches

    def selected_actor_ids(self) -> tuple[str, ...]:
        """Every geometry id the current selection stands for.

        Actors are keyed by geometry id, entities by stable id, and a volume
        is one entity over many actors. Isolate, zoom and highlight all need
        the actor side of that, from whatever source made the selection.
        """
        actors: list[str] = []
        for stable_id in self._snapshot.selected_ids:
            entity = self._entities.get(stable_id)
            if entity is None:
                continue
            actors.extend(entity.geometry_ids or (entity.stable_id,))
        return tuple(dict.fromkeys(actors))

    def governed_actor_ids(self) -> frozenset[str]:
        """Every actor id some entity stands for.

        The display control holds parts this service has no entity for - a
        mesh boundary, for one - and those rows are the user's to keep.
        Measured: applying a snapshot cleared the row list wholesale, so a
        boundary row lost its selection the moment a geometry row joined it
        and the two readers disagreed about what was selected. Saying what
        is governed lets the control leave the rest alone.
        """
        actors: set[str] = set()
        for entity in self._entities.values():
            actors.update(entity.geometry_ids or (entity.stable_id,))
        return frozenset(actors)

    @staticmethod
    def _covered_by(entity: SelectionEntity, picked: set[str]) -> bool:
        if entity.geometry_ids:
            return set(entity.geometry_ids).issubset(picked)
        return entity.stable_id in picked

    @staticmethod
    def _coarsest(entities: list[SelectionEntity]) -> tuple[str, ...]:
        """Drop anything wholly contained in another match.

        A pick that covers all six faces is a pick of the duct, not of six
        faces and the duct; keeping both would highlight the same geometry
        twice and make the tree show seven selected rows.
        """
        spans = {entity.stable_id: (set(entity.geometry_ids)
                                    or {entity.stable_id})
                 for entity in entities}
        return tuple(
            entity.stable_id for entity in entities
            if not any(other != entity.stable_id
                       and spans[entity.stable_id] < span
                       for other, span in spans.items()))

    def _toggled(self, matches: tuple[str, ...]) -> tuple[str, ...]:
        current = self._snapshot.selected_ids
        kept = [value for value in current if value not in matches]
        added = [value for value in matches if value not in current]
        return tuple(dict.fromkeys(kept + added))

    def bind_renderer(self, callback: Callable | None) -> None:
        self._renderer = callback
        self._apply()

    def forget_prepared_case(self) -> None:
        """Forget which case the prepared owners were published for.

        The entities themselves are removed with ``remove_owner``; this is the
        other half of the state, and a caller that empties the catalogue
        without clearing it would make the next case look like the same one.
        """
        self._prepared_case_key = ''

    def synchronize_prepared_case(self, case_path, db) -> tuple[SelectionEntity, ...]:
        """Publish prepared patch UUIDs as the typed engine scope catalogue.

        Plan 33 CURVE-01. ``synchronize`` marks what it no longer sees as
        ORPHAN, which is right within one case -- the boundary really did stop
        existing -- and wrong across two: closing the elbow and opening the box
        left the picker offering a disabled ``elbow_wall1 -- Missing geometry``
        from a case that is not open. A different case means the old rows are
        dropped rather than orphaned, and any selection that stood on them
        goes with them.
        """
        from foammesh.core.geometry import PreparedGeometryStore
        key = _case_key(case_path)
        if key != self._prepared_case_key:
            for owner in CASE_OWNED:
                self.remove_owner(owner)
            self._prepared_case_key = key
        store = PreparedGeometryStore(case_path)
        prepared = store.current()
        status = SelectionStatus.VALID
        if prepared is None:
            prepared = store.current(require_source_match=False)
            status = SelectionStatus.STALE
        if prepared is None:
            self.synchronize((), owner='prepared-groups')
            self.synchronize((), owner='prepared-regions')
            return ()
        names: dict[str, list[str]] = {}
        # DP-7990. A row that says which patch it is stands for that patch
        # and no other, whatever the two are called.
        patches: dict[str, list[str]] = {}
        try:
            for geometry_id, geometry in db.getElements('geometry').items():
                patch = str(geometry.value('patchUuid') or '')
                patches.setdefault(patch, []).append(str(geometry_id))
                names.setdefault(
                    str(geometry.value('name')).casefold(), []).append(
                        str(geometry_id))
        except Exception:
            names, patches = {}, {}
        entities = []
        patch_actor_ids = {}
        for group in prepared.group_manifest.get('groups', ()):
            display_name = str(group.get('display_name') or '')
            geometry_ids = tuple(
                patches.get(str(group['patch_uuid']))
                or names.get(display_name.casefold(), ()))
            group_status = status
            if status is SelectionStatus.VALID and names and not geometry_ids:
                group_status = SelectionStatus.ORPHAN
            entity = SelectionEntity(
                str(group['patch_uuid']), display_name,
                SelectionKind.SURFACE_GROUP, geometry_ids,
                group_status, owner='prepared-groups',
                metadata=(
                    ('solver_name', group.get('solver_name')),
                    ('native_token', group.get('native_token')),
                    ('category', group.get('category')),
                ))
            entities.append(entity)
            patch_actor_ids[entity.stable_id] = entity.geometry_ids
        self.synchronize(entities, owner='prepared-groups')
        region_entities = []
        for region in prepared.group_manifest.get('regions', ()):
            actor_ids = tuple(dict.fromkeys(
                actor_id
                for patch_uuid in region.get('boundary_patch_uuids', ())
                for actor_id in patch_actor_ids.get(str(patch_uuid), ())))
            region_entities.append(SelectionEntity(
                str(region['region_uuid']),
                str(region.get('display_name') or region['region_uuid']),
                SelectionKind.REGION, actor_ids, status,
                owner='prepared-regions',
                metadata=(
                    ('solver_name', region.get('solver_name')),
                    ('native_token', region.get('native_token')),
                    ('region_type', region.get('region_type')),
                )))
        self.synchronize(region_entities, owner='prepared-regions')
        return tuple(entities + region_entities)

    def _validated(
            self, values: Iterable[str], *,
            allow_invalid: bool = False) -> tuple[str, ...]:
        result = tuple(dict.fromkeys(str(value) for value in values))
        missing = [value for value in result if value not in self._entities]
        invalid = [
            value for value in result
            if value in self._entities
            and self._entities[value].status is not SelectionStatus.VALID]
        if missing:
            raise SelectionError(
                'unknown stable selection IDs: ' + ', '.join(missing))
        if invalid and not allow_invalid:
            raise SelectionError(
                'orphaned or stale selection IDs: ' + ', '.join(invalid))
        return result

    def _apply(self) -> None:
        self.state_changed.emit(self._snapshot.to_dict())
        if self._renderer is None or self._applying_renderer:
            return
        self._applying_renderer = True
        try:
            self._renderer(self._snapshot, dict(self._entities))
        finally:
            self._applying_renderer = False
