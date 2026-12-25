"""DP-6676. The sizing values a FoamCAD model filled, kept as the model's.

Loading a ``.foamcad`` fills the sizing fields nobody has set
(``core.import_export.foamcad_apply``, R17) and records each fill in
``sizing/proposals.json`` with the size in metres it stands for. Three things
follow from that record, and all three are here:

* **A snappy level follows the base grid.** A refinement level is a size
  counted from the base cell, so it is only right for the base cell it was
  counted from. Every level that still holds the model's fill is counted
  again, from the size kept with it, in the same change that moved the base
  cell (:class:`FillFollower`, called inside ``ProjectState.commit``): the
  window, the local API and FoamMesh's own sizing all change the base grid
  through that one write path, and the level and the edit are one undo step.
* **A value a person typed is theirs.** The change that types over a fill
  marks it as the person's: it loses its ``*`` and is not counted again.
* **The mark says where the value came from** (:func:`tips`).

A fill recorded before sizes were kept has no size and is never counted
again.

DP-6705. The follower keeps FoamMesh's own proposals too: a value an Apply
wrote that a person types over loses its ``*`` in that same change, not at
the next Apply, and an Undo of the typing gives it back.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import math
import re

from .proposals import (
    COUNT_CEILING, COUNT_NEAREST, ENGINE_SNAPPY, SOURCE_FIELD, SOURCE_USER,
    ProposalStore, _same, proposals_path)

logger = logging.getLogger(__name__)

#: The range of a surface refinement level (``configurations_schema``).
MAX_LEVEL = 10
LOW, HIGH = 'minimumLevel', 'maximumLevel'
_END = re.compile(r'^(?P<row>.+)\.surfaceRefinement\.(?P<end>'
                  + LOW + '|' + HIGH + r')$')
#: What the ``*`` beside a filled value says (one short sentence; on snappy
#: the size the level stands for is added).
MODEL_TIP = 'Filled from the FoamCAD model'


# -- counting ---------------------------------------------------------------- #

def level_of(base: float, size: float, count: str) -> int:
    """The level *size* asks for from the base cell *base*, from 0 up.

    ``COUNT_NEAREST`` is the level whose cell is nearest the size (a size a
    person set on a surface, as ``snappy_mapping.level_for`` counts it);
    ``COUNT_CEILING`` is the first level whose cell is no larger than it
    (the smallest feature, the cell along the tightest curve). Not yet held
    to the field's range.
    """
    if not base or not size or base <= 0 or size <= 0:
        return 0
    steps = math.log2(base / size)
    if count == COUNT_NEAREST:
        return max(0, int(round(steps)))
    return max(0, int(math.ceil(steps - 1e-9)))


def governing(sizes):
    """The one of ``(size, count)`` that asks for the highest level.

    From any base cell: the nearest level to a size is the ceiling level of
    that size times the square root of two, so the smallest size on that
    scale governs whatever the base cell is. It is the one size kept with a
    filled maximum level.
    """
    def reach(item):
        size, count = item
        return size * math.sqrt(2.0) if count == COUNT_NEAREST else size
    return min(sizes, key=reach)


def badge_of(level: int) -> str:
    return f'FoamCAD: level {level}'


def counted(entry) -> bool:
    """Whether *entry* is a snappy level a model filled, with its size."""
    return (entry.from_model and entry.engine == ENGINE_SNAPPY
            and entry.count in (COUNT_NEAREST, COUNT_CEILING)
            and isinstance(entry.size, (int, float))
            and not isinstance(entry.size, bool) and entry.size > 0
            and _END.match(entry.target) is not None)


def watched(entry) -> bool:
    """DP-6705. Whether *entry* is a marked value the follower keeps: one
    a model filled, or one of FoamMesh's own proposals an Apply wrote."""
    return entry.from_model or (
        entry.source == SOURCE_FIELD and not entry.locked
        and entry.applied is not None)


def follows(entry, held) -> bool:
    """Whether the field still holds the model's fill, untouched."""
    return (entry.source == SOURCE_FIELD and not entry.locked
            and entry.applied is not None and _same(held, entry.applied))


def wanted_levels(db, store, base: float, live=follows) -> dict:
    """``{target: level}`` each level that follows the model should hold.

    Counted from *base* for every counted entry *live* says still follows.
    The range stays a range, as at load: a followed maximum is never under
    the minimum, and a followed minimum beside a maximum that is someone
    else's stays under it.
    """
    from . import service

    rows: dict = {}
    for target, entry in store.entries.items():
        if counted(entry):
            match = _END.match(target)
            rows.setdefault(match.group('row'), {})[match.group('end')] = entry
    wanted = {}
    for row, ends in rows.items():
        targets = {end: f'{row}.surfaceRefinement.{end}'
                   for end in (LOW, HIGH)}
        raw, missing = service.current_values(db, list(targets.values()))
        if missing:
            continue
        try:
            held = {end: int(float(raw[target]))
                    for end, target in targets.items()}
        except (TypeError, ValueError):
            continue
        levels = {end: level_of(base, entry.size, entry.count)
                  for end, entry in ends.items()
                  if live(entry, raw[targets[end]])}
        if not levels:
            continue
        if HIGH in levels:
            levels[HIGH] = max(levels[HIGH], levels.get(LOW, held[LOW]))
        else:
            levels[LOW] = min(levels[LOW], held[HIGH])
        for end, level in levels.items():
            wanted[targets[end]] = min(int(level), MAX_LEVEL)
    return wanted


def settle(entry, level: int) -> None:
    """*entry*'s field holds *level*, counted from the model's size."""
    entry.value = entry.applied = int(level)
    entry.badge = badge_of(int(level))


def recount(data, store, base: float) -> dict:
    """Count the followed levels from *base* into the checked-out *data*.

    Returns ``{target: level}`` of the levels that changed. *store* is
    updated, not saved.
    """
    from . import service

    wanted = wanted_levels(data, store, base)
    current, _missing = service.current_values(data, list(wanted))
    writes = {target: level for target, level in wanted.items()
              if not _same(current.get(target), level)}
    if not writes:
        return {}
    done, _failed = service.write_values(data, data, writes)
    for target in done:
        settle(store.entries[target], writes[target])
    return {target: writes[target] for target in done}


# -- the base cell ----------------------------------------------------------- #

def geometry_bounds(case_path):
    """The box around the case's geometry, as a run hands it to the writer."""
    from foammesh.core.geometry import GeometryArtifactStore

    store = GeometryArtifactStore(case_path)
    boxes = []
    for entry in store.entries():
        box = entry.get('bbox')
        if not box or len(box) != 6:
            try:
                box = store._polydata(entry).GetBounds()
            except Exception:                               # noqa: BLE001
                continue
        try:
            boxes.append(tuple(float(value) for value in box))
        except (TypeError, ValueError):
            continue
    if not boxes:
        return None
    return tuple(pick(box[axis] for box in boxes)
                 for axis, pick in enumerate((min, max) * 3))


def base_cell(db, case_path) -> float | None:
    """The base cell levels are counted from, as the load counts them.

    ``service.user_base_cell``: the cell the case's own base grid gives
    around the bodies (the longest edge of a cell that is not a cube).
    """
    from . import service

    bounds = geometry_bounds(case_path)
    return service.user_base_cell(db, bounds) if bounds else None


# -- the mark ---------------------------------------------------------------- #

def tip(entry) -> str:
    """What the ``*`` beside *entry*'s field says."""
    if entry.engine == ENGINE_SNAPPY and counted(entry):
        return f'{MODEL_TIP}, for a size of {float(entry.size):.4g} m'
    return MODEL_TIP


def tips(store) -> dict:
    """``{target: sentence}`` for the marked values a model filled."""
    return {target: tip(entry) for target, entry in store.entries.items()
            if entry.from_model and entry.badge
            and entry.source == SOURCE_FIELD}


# -- following --------------------------------------------------------------- #

class FillFollower:
    """Keeps the fills of one open case true to the case as it changes."""

    def __init__(self, case_path, state=None):
        self.case_path = case_path
        self._state = state
        self._lent = None
        self._paused = False
        self._set_aside = False
        #: The store file's identity when it last held no fill: not parsed
        #: again until it changes, so a case no model filled costs a stat.
        self._idle = None
        #: DP-6705. ``(identity, store)`` of the file as last parsed, so a
        #: case whose proposals an Apply wrote is not parsed at every commit.
        self._read = None
        #: DP-8093. ``(identity, rows)`` of the file, as the steps of the
        #: history keep it, and the rows an Undo or a Redo has brought back.
        self._rows = (None, {})
        self._returned = None
        if proposals_path(case_path).is_file():
            # A case that has proposals may hold a model's fills. The sizing
            # service is loaded with the case then, not inside its first
            # commit, which has the owner loop's 20 ms to answer in.
            from . import service                            # noqa: F401

    @contextmanager
    def lend(self, store):
        """Follow with *store*, which the caller holds and saves itself.

        A command that rewrites the proposals and commits (Apply) holds the
        store over its commit; the follower then works on that copy rather
        than the file, and the caller's save keeps both.
        """
        self._lent = store
        try:
            yield
        finally:
            self._lent = None

    @contextmanager
    def paused(self):
        """Leave one commit alone: its writer records its own fills.

        The load of a model writes fills and records them once its commit
        has landed; until then the record on disk is the previous load's.
        """
        self._paused = True
        try:
            yield
        finally:
            self._paused = False

    @contextmanager
    def field_set_aside(self):
        """DP-8792. The commit made here takes the size field off the mesh for
        a typed target size. That is nobody's word against the field, so it
        waits for the next Apply as one that was never applied."""
        self._set_aside = True
        try:
            yield
        finally:
            self._set_aside = False

    def _wait_for_apply(self, db) -> None:
        from .background import CLIENT_FIELD, SET_ASIDE
        from .gmsh_mapping import FROM_CURVATURE
        from .service import current_values
        path = proposals_path(self.case_path)
        if not path.is_file():
            return
        store = ProposalStore.load(path)
        entry = store.entries.get(CLIENT_FIELD)
        if entry is not None:
            entry.source, entry.applied = SOURCE_FIELD, None
            entry.reason = SET_ASIDE
        circle = store.entries.get(FROM_CURVATURE)
        if circle is not None and circle.source == SOURCE_FIELD \
                and current_values(db, [FROM_CURVATURE])[0].get(
                    FROM_CURVATURE) is None:
            circle.applied = None
        self._save(store)

    def _store(self):
        if self._lent is not None:
            return self._lent
        path = proposals_path(self.case_path)
        try:
            stat = path.stat()
        except OSError:
            return None
        identity = (stat.st_mtime_ns, stat.st_size)
        if identity == self._idle:
            return None
        if self._read is not None and self._read[0] == identity:
            return self._read[1]
        store = ProposalStore.load(path)
        if not any(watched(entry) for entry in store.entries.values()):
            self._idle = identity
            return None
        self._read = (identity, store)
        return store

    def _save(self, store) -> None:
        if store is not self._lent:
            store.save()
            try:
                stat = proposals_path(self.case_path).stat()
            except OSError:
                self._read = None
            else:
                self._read = ((stat.st_mtime_ns, stat.st_size), store)

    # -- a commit ------------------------------------------------------------ #

    def after_commit(self, db) -> None:
        """Inside a commit: mark what was typed over, count what follows."""
        if self._paused:
            return
        try:
            if self._set_aside:
                self._wait_for_apply(db)
            self._follow(db)
        except Exception:                                   # noqa: BLE001
            logger.warning('the sizes filled from the FoamCAD model could '
                           'not be kept in step with this change',
                           exc_info=True)

    def _follow(self, db) -> None:
        store = self._store()
        if store is None:
            return
        # Loaded only for a case a model filled: every commit of every case
        # passes here, and the sizing service is not a cheap import.
        from . import service

        # DP-6705. FoamMesh's own proposals an Apply wrote are marked as
        # the model's fills are, and lose the mark as they do.
        fills = [entry for entry in store.entries.values()
                 if entry.source == SOURCE_FIELD
                 and not entry.locked and entry.applied is not None]
        if not fills:
            return
        held, _missing = service.current_values(
            db, [entry.target for entry in fills])
        changed = False
        for entry in fills:
            if entry.target in held and not _same(
                    held[entry.target], entry.applied):
                # Typed over: the person's now, and no longer counted.
                entry.source = SOURCE_USER
                changed = True
        if service.applied_grid(store):
            # DP-7530. The grid an Apply wrote follows the block it divides,
            # before the levels a model filled are counted from it.
            bounds = geometry_bounds(self.case_path)
            data = db.checkout()
            if bounds and service.recount_grid(data, store, bounds):
                db.commit(data)
                changed = True
        if any(counted(entry) and entry.source == SOURCE_FIELD
               for entry in fills):
            base = base_cell(db, self.case_path)
            if base:
                data = db.checkout()
                if recount(data, store, base):
                    db.commit(data)
                    changed = True
        if changed:
            self._save(store)

    # -- a scaled model --------------------------------------------------------- #

    def rescale(self, db, scale: float, factor: float | None = None) -> None:
        """The sizes on record at *scale*, as the case's own now are.

        DP-7545. A typed size grows with the model, and so does the proposal
        it came from: left as it was, the size would pass for one the person
        typed, and a level would be counted from a size of the old model.
        *factor* is how much larger; ``None`` reads it off the record.
        """
        path = proposals_path(self.case_path)
        if not path.is_file():
            return
        store = ProposalStore.load(path)
        if factor is None:
            factor = scale / store.scale if store.scale else 1.0
        if abs(factor - 1.0) <= 1e-9 and store.scale is not None \
                and abs(scale / store.scale - 1.0) <= 1e-9:
            return
        from foammesh.core.geometry import tied
        from . import service

        lengths = set(tied.lengths(db.data(), 1.0)[0])
        for entry in store.entries.values():
            if entry.size:
                entry.size *= factor
            stored, _reason = service.resolve_target(db, entry.target)
            if stored in lengths:
                entry.value = _scaled(entry.value, factor)
                entry.applied = _scaled(entry.applied, factor)
        if store.base_cell:                                 # DP-7530
            store.base_cell *= factor
        store.scale = scale
        self._save(store)
        self._idle = None

    # -- an undo or a redo ---------------------------------------------------- #

    def rows(self) -> dict:
        """DP-8093. The record as it stands beside the settings, for the step
        that keeps both. One stat for a file that has not changed."""
        try:
            stat = proposals_path(self.case_path).stat()
        except OSError:
            return {}
        identity = (stat.st_mtime_ns, stat.st_size)
        if self._rows[0] != identity:
            try:
                document = json.loads(
                    proposals_path(self.case_path).read_text('utf-8'))
            except (OSError, ValueError):
                document = {}
            self._rows = (identity, {
                row['target']: row for row in document.get('entries', ())})
        return self._rows[1]

    def hand_back(self, rows: dict) -> None:
        """The settings beside *rows* are back: :meth:`after_restore` uses
        them once the geometry's scale is read."""
        self._returned = rows

    def opened(self, rows: dict | None) -> None:
        """DP-8139. The case is open with its saved settings, and *rows* were
        saved with them; the record on disk may be of changes that were never
        saved."""
        if rows is None:
            return
        try:
            self.hand_back(rows)
            self._give_back()
        except Exception:                                   # noqa: BLE001
            logger.warning('whose the saved sizes are could not be read',
                           exc_info=True)

    def recovered(self, records) -> None:
        """DP-8139. The unsaved work of a stopped session is back in the
        settings; *records* are the rows it left, oldest first."""
        from . import service
        try:
            store = ProposalStore.load(proposals_path(self.case_path))
            held, _missing = service.current_values(
                self._state.db, {*store.entries, *(
                    target for rows in records for target in rows)})
            if any([store.take_over(rows, held) for rows in records]):
                self._save(store)
        except Exception:                                   # noqa: BLE001
            logger.warning('whose the recovered sizes are could not be read',
                           exc_info=True)

    def _give_back(self) -> bool:
        """Whether what was kept says whose every value is."""
        rows, self._returned = self._returned, None
        if rows is None:
            return False
        if rows or proposals_path(self.case_path).is_file():
            store = ProposalStore.load(proposals_path(self.case_path))
            if store.give_back(rows):
                self._save(store)
        return True

    def after_restore(self, **_event) -> None:
        """After Undo or Redo: the record follows what the fields hold."""
        if self._state is None:
            return
        try:
            from foammesh.core.geometry import GeometryArtifactStore, tied
            if proposals_path(self.case_path).is_file():
                self.rescale(self._state.db, tied.scale_of(
                    GeometryArtifactStore(self.case_path).entries()))
            self._reconcile(self._state.db, known=self._give_back())
        except Exception:                                   # noqa: BLE001
            logger.warning('the sizes filled from the FoamCAD model could '
                           'not be read again after this step',
                           exc_info=True)

    def _reconcile(self, db, known: bool = False) -> None:
        """Say again which fields hold the model's fill.

        The settings went back or forward and the record did not. A field
        that holds what the model's size gives from the base cell there is
        now is the fill again (an undone base grid edit, an undone typing);
        one that holds anything else is the person's. *known* (DP-8093): the
        step kept whose each value is, and only what is counted is counted.
        """
        store = self._store()
        if store is None:
            return
        from . import service

        # DP-6705. FoamMesh's own proposals too: an undone typing gives
        # the Apply's value, and its mark, back.
        fills = [entry for entry in store.entries.values()
                 if not entry.locked and entry.applied is not None]
        if not fills:
            return
        held, _missing = service.current_values(
            db, [entry.target for entry in fills])
        # DP-7530. Counts that divide the block as it is now by the applied
        # cell size are the field's, whatever it was divided by before.
        grid = {}
        if service.applied_grid(store):
            bounds = geometry_bounds(self.case_path)
            found = bounds and service.writer_grid(db, bounds,
                                                   store.base_cell)
            grid = service.grid_values(found) if found else {}
            if not all(_same(held.get(target), value)
                       for target, value in grid.items()
                       if getattr(store.entries.get(target), 'applied',
                                  None) is not None):
                grid = {}
        expected = {}
        if any(counted(entry) for entry in fills):
            base = base_cell(db, self.case_path)
            if base:
                expected = wanted_levels(
                    db, store, base,
                    live=lambda entry, value: not entry.locked and (
                        entry.source == SOURCE_FIELD
                        or _same(value, entry.applied)))
        changed = False
        for entry in fills:
            if entry.target not in held:
                continue
            value = held[entry.target]
            level = expected.get(entry.target)
            before = entry.to_dict()
            if counted(entry):
                if level is None:
                    continue
                if _same(value, level) and (
                        entry.source == SOURCE_FIELD
                        or _same(value, entry.applied)):
                    entry.source = SOURCE_FIELD
                    settle(entry, level)
                elif entry.source == SOURCE_FIELD:
                    entry.source = SOURCE_USER
            elif entry.target in grid:
                entry.source = SOURCE_FIELD
                entry.value = entry.applied = grid[entry.target]
            elif known:
                continue
            elif _same(value, entry.applied):
                entry.source = SOURCE_FIELD
            else:
                entry.source = SOURCE_USER
            changed = changed or before != entry.to_dict()
        if changed:
            self._save(store)


def _scaled(value, factor: float):
    from .proposals import _number
    number = _number(value)
    return value if number is None else float(f'{number * factor:.12g}')


@contextmanager
def scaled(session, db, before, after):
    """Commit inside a move of the geometry from the entries *before* to
    *after*: the sizes on record grow with it, and go back if it fails."""
    from foammesh.core.geometry import tied

    follower = getattr(session, 'sizing_fills', None)
    old, new = tied.scale_of(before), tied.scale_of(after)
    if follower is None or abs(new / old - 1.0) <= 1e-9:
        yield
        return
    follower.rescale(db, new, new / old)
    try:
        yield
    except BaseException:
        follower.rescale(db, old, old / new)
        raise


@contextmanager
def lend(session, store):
    """:meth:`FillFollower.lend` for *session*, which may have no follower."""
    follower = getattr(session, 'sizing_fills', None)
    if follower is None:
        yield
        return
    with follower.lend(store):
        yield


@contextmanager
def paused(session):
    """:meth:`FillFollower.paused` for *session*."""
    follower = getattr(session, 'sizing_fills', None)
    if follower is None:
        yield
        return
    with follower.paused():
        yield


@contextmanager
def field_set_aside(session):
    """:meth:`FillFollower.field_set_aside` for *session*."""
    follower = getattr(session, 'sizing_fills', None)
    if follower is None:
        yield
        return
    with follower.field_set_aside():
        yield
