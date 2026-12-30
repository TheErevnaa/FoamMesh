"""The proposal store ``sizing/proposals.json`` (Plan 41 4.8.2, section 12.2 S2).

One entry per target control: the proposed value, whether the control now
holds the field's value or one the user typed, and whether it is locked.

The rule that matters: **a proposal never overwrites a value the user typed.**
A control is the field's while it is empty or still holds exactly the value
the last Apply wrote; any other value in it was typed (or edited) by the user,
which the store notices at the next Apply and remembers.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
import math
from pathlib import Path

from foammesh.support.utils import replace_retrying

#: Plan 47 SZ1. Schema 2 records which engine each proposal is for; one field
#: run proposes for both engines, and a schema 1 store is read by target.
SCHEMA_VERSION = 2
ENGINE_SNAPPY = 'snappy'
ENGINE_GMSH = 'gmsh'
SOURCE_FIELD = 'field'
SOURCE_USER = 'user'
SKIP_LOCKED = 'locked'
SKIP_TYPED = 'typed'
#: The control already holds the proposed value: nothing to write.
SKIP_UNCHANGED = 'unchanged'
#: The control belongs to a stage that already ran upstream of the page
#: applying: it is offered on its own page (the badge), not written here.
SKIP_STAGE_RAN = 'stage_ran'
#: DP-7972. The group the value goes into would be bound to a surface, and
#: the step that holds the surfaces is locked.
SKIP_STEP_LOCKED = 'step_locked'
#: DP-6676. How the rule of a value filled from a FoamCAD model starts. Such a
#: value is not made by a field run, so a run with no value for its control
#: leaves it (``propose``).
MODEL_RULE = 'FoamCAD'
#: DP-6676. How a level is counted from ``Proposal.size``: the nearest level
#: to the size, or the first level whose cell is no larger than it.
COUNT_NEAREST = 'nearest'
COUNT_CEILING = 'ceiling'


def proposals_path(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'sizing' / 'proposals.json'


def _empty(value) -> bool:
    if isinstance(value, (list, tuple)):
        return not value
    return value is None or (isinstance(value, str) and not value.strip())


def engine_of(target: str) -> str:
    """The engine a target belongs to, read from its registry id."""
    return ENGINE_GMSH if str(target).startswith('gmsh.') else ENGINE_SNAPPY


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _same(left, right) -> bool:
    a, b = _number(left), _number(right)
    if a is not None and b is not None:
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-15)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) \
            and not isinstance(left, bool) and not isinstance(right, bool):
        return math.isclose(float(left), float(right), rel_tol=1e-9,
                            abs_tol=1e-15)
    return left == right


class AnyOf(tuple):
    """Several values an untouched control may hold (Plan 47 SZ12): its
    schema default and the value the app's own default group gave it."""


def _is_default(held, default) -> bool:
    if isinstance(default, AnyOf):
        return any(_is_default(held, item) for item in default)
    return default is not None and _same(held, default)


@dataclass
class Proposal:
    target: str
    value: object
    rule: str = ''
    badge: str = ''
    source: str = SOURCE_FIELD
    locked: bool = False
    #: What the last Apply wrote into the control; ``None`` before one did.
    applied: object = None
    #: Plan 47 SZ1. ``snappy`` or ``gmsh``; empty is read off the target.
    engine: str = ''
    #: DP-6676. The size in metres a value filled from a FoamCAD model stands
    #: for, and how a snappy level is counted from it (``COUNT_*``). The level
    #: is counted again from this size when the base grid changes. ``None``
    #: for FoamMesh's own proposals and for a fill made before sizes were
    #: kept, which is not counted again. DP-7530: the base grid's own
    #: proposals keep the bulk size, and are counted again from it too.
    size: float | None = None
    count: str = ''
    #: DP-7951. Why the value is less than what was asked for. Kept here and
    #: answered to whoever asks; the window shows the number alone.
    reason: str = ''
    #: The control's name before its group was renamed, for an Undo of that.
    was: str = ''

    def __post_init__(self):
        if not self.engine:
            self.engine = engine_of(self.target)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def from_model(self) -> bool:
        """DP-6676. Whether a FoamCAD model filled this value."""
        return str(self.rule).startswith(MODEL_RULE)


class ProposalStore:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.field_digest = ''
        #: What the last Compute could not propose, said on the card (GN25f).
        self.notes: list[str] = []
        #: DP-7530. The base cell the snappy levels were counted from.
        self.base_cell: float | None = None
        self.entries: dict[str, Proposal] = {}
        #: DP-7545. How large the model was scaled when these sizes were
        #: written (``tied.scale_of``); ``None`` until the first save.
        self.scale: float | None = None

    # -- persistence ------------------------------------------------------- #

    @classmethod
    def load(cls, path) -> 'ProposalStore':
        store = cls(path)
        try:
            document = json.loads(Path(path).read_text('utf-8'))
        except (OSError, ValueError):
            return store
        store.field_digest = str(document.get('field_digest') or '')
        store.notes = [str(n) for n in document.get('notes') or ()]
        store.base_cell = _number(document.get('base_cell'))
        store.scale = _number(document.get('scale'))
        for row in document.get('entries', ()):
            names = Proposal.__dataclass_fields__
            entry = Proposal(**{k: v for k, v in row.items() if k in names})
            store.entries[entry.target] = entry
        return store

    def to_dict(self) -> dict:
        return {'schema_version': SCHEMA_VERSION,
                'field_digest': self.field_digest, 'notes': self.notes,
                'base_cell': self.base_cell,
                'scale': self.scale,
                'entries': [item.to_dict() for item in self.entries.values()]}

    def save(self) -> None:
        if self.path is None:
            return
        if self.scale is None:
            from foammesh.core.geometry import GeometryArtifactStore, tied
            self.scale = tied.scale_of(
                GeometryArtifactStore(self.path.parents[2]).entries())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self.to_dict(), indent=1), 'utf-8')
        replace_retrying(temporary, self.path)

    # -- proposing --------------------------------------------------------- #

    def propose(self, proposals, field_digest='') -> list[str]:
        """Record *proposals* (``Proposal`` or ``(target, value, rule, badge)``).

        Re-derive after a field change: every unlocked entry takes the new
        value. DP-7546: one the user typed over too, or a reset of the typed
        value took the proposal of an earlier run; whether the control is the
        user's is asked where it is written (``apply``). Returns the targets
        whose proposal changed.
        """
        changed = []
        self.field_digest = field_digest or self.field_digest
        for item in proposals:
            if not isinstance(item, Proposal):
                item = Proposal(*item)
            old = self.entries.get(item.target)
            if old is None:
                self.entries[item.target] = item
                changed.append(item.target)
                continue
            if old.locked:
                old.badge = item.badge or old.badge
                continue
            if not _same(old.value, item.value):
                changed.append(item.target)
            old.value, old.rule, old.badge = item.value, item.rule, item.badge
            old.engine = item.engine or old.engine
            # DP-6676. The run has a value for a control a model filled: the
            # control is the run's now and is not counted from the model.
            old.size, old.count = item.size, item.count
            old.reason = item.reason
        # Plan 47 SZ12 (live, elbow). A field-owned proposal the new run no
        # longer makes is gone: a surface first sized on its own and then
        # bound to `walls` left its own rows behind, each naming no row.
        # A locked or typed entry is the user's and stays.
        fresh = {item.target if isinstance(item, Proposal) else item[0]
                 for item in proposals}
        # DP-6676. So does a value a FoamCAD model filled: the run has none
        # for that control, and the model's value stays where it is (R17).
        for target in [t for t, e in self.entries.items()
                       if t not in fresh and not e.locked
                       and e.source != SOURCE_USER and not e.from_model]:
            del self.entries[target]
            changed.append(target)
        return changed

    def reasons(self) -> dict[str, str]:
        """DP-7951. ``{target: reason}`` of the proposals that have one."""
        return {target: entry.reason for target, entry in self.entries.items()
                if entry.reason}

    def lock(self, target: str, locked: bool = True) -> bool:
        entry = self.entries.get(target)
        if entry is None:
            return False
        entry.locked = bool(locked)
        return True

    def mark_user(self, target: str) -> None:
        """The user typed into the control: the field no longer owns it."""
        entry = self.entries.get(target)
        if entry is not None:
            entry.source = SOURCE_USER

    def rename(self, target: str, to: str) -> Proposal:
        """The control *target* has the name *to* now; its proposal, whose
        its value is and its lock stay."""
        entry = self.entries.pop(target)
        entry.target, entry.was = to, target
        self.entries[to] = entry
        return entry

    # -- a step of the history --------------------------------------------- #

    def give_back(self, rows: dict) -> bool:
        """DP-8093. Whose the controls were when they held what they hold now.

        *rows* are the entries of the store as it stood beside the settings
        that have just come back. What a later field run proposes stays; a
        proposal it no longer makes is there again when its value came back
        with the settings. Returns whether anything changed.
        """
        before = self.to_dict()
        for target, row in rows.items():
            if target in self.entries:
                continue
            for other in [key for key, entry in self.entries.items()
                          if key not in rows and (
                              entry.was == target or row.get('was') == key)]:
                self.rename(other, target).was = row.get('was', '')
                break
        for target, entry in self.entries.items():
            row = rows.get(target, {})
            entry.source = row.get('source', SOURCE_FIELD)
            entry.applied = row.get('applied')
        names = Proposal.__dataclass_fields__
        for target, row in rows.items():
            if target not in self.entries and row.get('applied') is not None:
                self.entries[target] = Proposal(
                    **{k: v for k, v in row.items() if k in names})
        return self.to_dict() != before

    def take_over(self, rows: dict, held: dict) -> bool:
        """DP-8139. The work of a stopped session is back, and *rows* are the
        entries it left; the controls hold *held*.

        A row that says what its control holds now is taken. The record is
        written at once and the settings within a second, so a row may tell
        of an Apply that is lost, and a control changed since the case was
        opened keeps what this record says of it. Returns whether anything
        changed.
        """
        before = self.to_dict()
        names = Proposal.__dataclass_fields__
        for target, row in rows.items():
            entry = self.entries.get(target)
            holds = held.get(target)            # None too when its row is gone
            now = entry.applied if entry is not None else None
            told, source = row.get('applied'), row.get('source', SOURCE_FIELD)
            if told is not None and source == SOURCE_FIELD:
                if not _same(told, holds):
                    continue
            elif now is not None and _same(now, holds):
                continue
            if entry is None:
                self.entries[target] = Proposal(
                    **{k: v for k, v in row.items() if k in names})
            else:
                entry.source, entry.applied = source, told
        for target, entry in self.entries.items():
            if (entry.applied is not None and target in held
                    and not _same(entry.applied, held[target])):
                entry.source = SOURCE_USER
        return self.to_dict() != before

    # -- applying ---------------------------------------------------------- #

    def apply(self, current: dict, targets=None, defaults=None, engine=None
              ) -> tuple[dict, dict]:
        """``(writes, skipped)`` for the controls whose values are *current*.

        ``writes`` maps target -> value to put in the control: exactly the
        empty or field-sourced ones. ``skipped`` maps target -> reason.
        A stored control always holds something, so one still holding its
        schema default (``defaults``) counts as empty: nobody typed it.
        ``engine`` limits the apply to that engine's proposals (Plan 47 SZ1);
        ``None`` fills both.
        """
        defaults = defaults or {}
        writes, skipped = {}, {}
        for target, entry in self.entries.items():
            if targets is not None and target not in targets:
                continue
            if engine and entry.engine != engine:
                continue
            if entry.locked:
                skipped[target] = SKIP_LOCKED
                continue
            held = current.get(target)
            # DP-2872. At its default, a control nobody typed into is empty;
            # after an Apply wrote something else, the default is a choice.
            untouched = (entry.applied is None
                         and _is_default(held, defaults.get(target)))
            field_owned = _empty(held) or untouched or (
                entry.source == SOURCE_FIELD and entry.applied is not None
                and _same(held, entry.applied))
            if not field_owned:
                entry.source = SOURCE_USER
                skipped[target] = SKIP_TYPED
                continue
            entry.source = SOURCE_FIELD
            entry.applied = entry.value
            if _same(held, entry.value):
                # FIX-H. The control already holds the proposal. Writing it
                # again changed only its stored form ("150.0" became "150")
                # and that was enough to stale a stage that had run on it.
                skipped[target] = SKIP_UNCHANGED
                continue
            writes[target] = entry.value
        return writes, skipped

    def badges(self, current: dict | None = None) -> dict:
        """The mark of each proposal the user did not type over.

        DP-7550. Given what the controls hold (*current*), only where that is
        the proposal: the mark says who proposed the value beside it.
        """
        return {target: entry.badge for target, entry in self.entries.items()
                if entry.badge and entry.source == SOURCE_FIELD
                and (current is None
                     or _same(current.get(target), entry.value))}

    def waiting(self, current: dict) -> int:
        """How many proposals a control could take and does not hold."""
        return sum(1 for target, entry in self.entries.items()
                   if target in current and not entry.locked
                   and entry.source == SOURCE_FIELD
                   and not _same(current[target], entry.value))
