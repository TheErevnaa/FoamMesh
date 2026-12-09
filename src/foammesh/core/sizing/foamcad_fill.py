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
        #: The store file's identity when it last held no fill: not parsed
        #: again until it changes, so a case no model filled costs a stat.
        self._idle = None
        #: DP-6705. ``(identity, store)`` of the file as last parsed, so a
        #: case whose proposals an Apply wrote is not parsed at every commit.
        self._read = None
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

    # -- an undo or a redo ---------------------------------------------------- #

    def after_restore(self, **_event) -> None:
        """After Undo or Redo: the record follows what the fields hold."""
        if self._state is None:
            return
        try:
            self._reconcile(self._state.db)
        except Exception:                                   # noqa: BLE001
            logger.warning('the sizes filled from the FoamCAD model could '
                           'not be read again after this step',
                           exc_info=True)

    def _reconcile(self, db) -> None:
        """Say again which fields hold the model's fill.

        The settings went back or forward and the record did not. A field
        that holds what the model's size gives from the base cell there is
        now is the fill again (an undone base grid edit, an undone typing);
        one that holds anything else is the person's.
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
            before = (entry.source, entry.applied)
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
            elif _same(value, entry.applied):
                entry.source = SOURCE_FIELD
            else:
                entry.source = SOURCE_USER
            changed = changed or before != (entry.source, entry.applied)
        if changed:
            self._save(store)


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
