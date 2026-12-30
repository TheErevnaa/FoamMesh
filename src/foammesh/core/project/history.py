#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Undo/redo over project-state snapshots.

The engine takes a snapshot of the project's configuration before each
committed change. Undo restores the previous snapshot; redo re-applies an
undone one. A bounded depth keeps memory in check on large projects.

A snapshot is opaque here: this class stores it and hands it back, and only
the state engine that produced it knows what it holds. Today that is a copy of
the configuration document. It used to be that document serialized to YAML
text, which cost about forty times as much to take — DP-72.

A snapshot covers the configuration state only. What lives outside it -- a mesh
stage run, a geometry operation, an accepted step -- rides in the entry's
``companion`` (UXD7), which the facade applies in the same move.
"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from typing import Any

_ids = itertools.count(1)


class _Entry:
    """One step of the history: the state before it, its name, and what else
    moves with it.

    ``companion`` is the part of the change the settings snapshot cannot hold
    (UXD7). It is ``{'kind': ..., 'undo': <action>, 'redo': <action>}`` and the
    facade applies the action for the direction taken, together with the
    settings snapshot. The kinds are ``stage`` (a mesh stage run: the mesh on
    disk), ``geometry`` (a geometry operation: the geometry manifest) and
    ``task`` (an accepted or finished step: the task-state documents).

    ``transactions`` are the ids of the changes the step is made of (DP-7280):
    one for an edit, several for the edits folded into one step.

    ``states`` are the step states of the case before and after the last move
    over the step (DP-8317): the way back puts the first ones back.
    """
    __slots__ = ('snapshot', 'label', 'companion', 'entry_id', 'at',
                 'transactions', 'states')

    def __init__(self, snapshot, label, companion=None, transactions=()):
        self.snapshot = snapshot
        self.label = label
        self.companion = companion
        self.transactions = tuple(transactions)
        self.states = None
        self.entry_id = next(_ids)
        self.at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')

    def describe(self) -> dict:
        kind = (self.companion or {}).get('kind', 'stage') if self.companion else ''
        return {'id': self.entry_id, 'label': self.label, 'at': self.at,
                'stage': kind == 'stage', 'kind': kind,
                'unlock': bool((self.companion or {}).get('unlock'))}


#: DP-8144. What there is to say of a step that is away with its mesh.
STEPS_AWAY = (
    'A loaded mesh is in the case, and the steps made before it are put '
    'away. Mesh\u00a0→\u00a0Restore previous mesh brings them back.')


class History:
    def __init__(self, max_depth: int = 50):
        self._undo: list[_Entry] = []
        self._redo: list[_Entry] = []
        #: DP-8254. Whether an Undo or a Redo was the last thing done.
        self.moved = False
        #: DP-8999. Whether a Restore was: a step of its own, after which the
        #: program proposes as little as after an Undo.
        self.restored = False
        #: The steps made before a mesh was loaded over them.
        self._away: frozenset = frozenset()
        self._max_depth = max_depth

    def record(self, snapshot, label: str = '', companion: dict | None = None,
               transactions=()) -> None:
        """Record the state *before* a change so it can be undone to."""
        self.moved = self.restored = False
        self._undo.append(_Entry(snapshot, label, companion, transactions))
        if len(self._undo) > self._max_depth:
            self._undo.pop(0)
        self._redo.clear()

    def mark(self) -> int:
        """Where the history stands now, for :meth:`squash_since`."""
        return self._undo[-1].entry_id if self._undo else 0

    def steps_since(self, mark: int) -> list:
        """The steps taken since *mark*, oldest first."""
        return [entry for entry in self._undo if entry.entry_id > mark]

    def labels_after(self, when: float) -> list[str]:
        """The names of the steps taken after the time *when* (seconds, as
        ``time.time`` gives them), oldest first."""
        return [entry.label for entry in self._undo
                if datetime.fromisoformat(entry.at.replace('Z', '+00:00'))
                .timestamp() > when]

    def last_steps(self, wanted) -> tuple[int, list]:
        """The last steps that are all *wanted*, oldest first, and the mark
        before them; none while there is something to redo.
        *wanted(step, last)* is asked from the last one back."""
        first = end = len(self._undo)
        while (not self._redo and first
               and wanted(self._undo[first - 1], first == end)):
            first -= 1
        return (self._undo[first - 1].entry_id if first else 0,
                self._undo[first:])

    def squash_since(self, mark: int, snapshot, label: str,
                     companion: dict | None, transactions=()) -> None:
        """Make every step taken since *mark* one step (UXD7).

        An operation that moves something the settings cannot hold often also
        commits settings as it goes (a geometry operation reopens the
        preparation decision). The user did one thing, so Undo takes it back
        in one move: the state before the first folded step is the state
        before the operation, and *snapshot* is that state when nothing was
        committed in between.
        """
        self.moved = self.restored = False
        first = next((index for index, entry in enumerate(self._undo)
                      if entry.entry_id > mark), len(self._undo))
        folded = self._undo[first:]
        del self._undo[first:]
        if folded:
            snapshot = folded[0].snapshot
        inside = [tx_id for entry in folded for tx_id in entry.transactions]
        self._undo.append(_Entry(snapshot, label, companion,
                                 (*inside, *transactions)))
        if len(self._undo) > self._max_depth:
            self._undo.pop(0)
        self._redo.clear()

    def drop_undone(self) -> None:
        """Forget what Redo would take: it is of a change that failed."""
        self.moved = False
        self._redo.clear()

    def put_steps_away(self) -> None:
        """DP-8144. A mesh was loaded in place of the one these steps made.

        Undo went on offering the last of them: it changed settings nobody
        saw and left the loaded mesh. Only a mesh run may still be taken
        back: it puts its own mesh in place of the loaded one (DP-7830).
        """
        self._away = frozenset(
            entry.entry_id for entry in (*self._undo, *self._redo))

    def bring_steps_back(self) -> None:
        self._away = frozenset()

    @property
    def steps_away(self) -> bool:
        return bool(self._away)

    def away_reason(self, direction: str, steps: int = 1) -> str:
        """Why the next *steps* that way are not to be taken now, or ``''``."""
        entries = self._undo if direction == 'undo' else self._redo
        return (STEPS_AWAY if self._open_steps(direction)
                < min(steps, len(entries)) else '')

    def _open_steps(self, direction: str) -> int:
        """DP-8182. How far one can go that way: up to a step that is away,
        unless a mesh run comes before it. That brings the steps back."""
        entries = self._undo if direction == 'undo' else self._redo
        for count, entry in enumerate(reversed(entries)):
            if entry.companion and entry.companion.get(
                    'kind', 'stage') == 'stage':
                break
            if entry.entry_id in self._away:
                return count
        return len(entries)

    def can_undo(self) -> bool:
        return bool(self._undo) and not self.away_reason('undo')

    def can_redo(self) -> bool:
        return bool(self._redo) and not self.away_reason('redo')

    def undo_label(self) -> str:
        return self._undo[-1].label if self._undo else ''

    def redo_label(self) -> str:
        return self._redo[-1].label if self._redo else ''

    def undo_companion(self) -> dict | None:
        return self._undo[-1].companion if self._undo else None

    def redo_companion(self) -> dict | None:
        return self._redo[-1].companion if self._redo else None

    def undo_transactions(self) -> tuple:
        """The changes the next Undo takes back (DP-7280)."""
        return self._undo[-1].transactions if self._undo else ()

    def redo_transactions(self) -> tuple:
        """The changes the next Redo puts back."""
        return self._redo[-1].transactions if self._redo else ()

    def last_moved(self, direction: str) -> _Entry | None:
        """The step that an Undo or a Redo, *direction*, has just moved."""
        entries = self._redo if direction == 'undo' else self._undo
        return entries[-1] if entries else None

    def newest_moves_states(self, before, after) -> None:
        """The newest step moved the step states too (DP-8974): Undo of it
        puts *before* back while nothing but *after* came since."""
        if self._undo:
            self._undo[-1].states = (before, after)

    def newest_steps(self) -> list[tuple[str, dict | None, tuple]]:
        """``(label, companion, transactions)`` of each step taken, newest
        first."""
        return [(entry.label, entry.companion, entry.transactions)
                for entry in reversed(self._undo)]

    def snapshot_after(self, direction: str, steps: int):
        """The snapshot *steps* moves lead to; None with no step to take."""
        entries = self._undo if direction == 'undo' else self._redo
        return entries[-min(steps, len(entries))].snapshot if entries else None

    def undo(self, current):
        """Return the snapshot to restore, pushing *current* onto the redo stack."""
        if not self._undo:
            return None
        self.moved = True
        entry = self._undo.pop()
        snapshot = entry.snapshot
        entry.snapshot = current
        self._redo.append(entry)
        return snapshot

    def take_back_stages(self, mark: int, current) -> None:
        """DP-8630. The mesh runs since *mark*, last, are steps to redo: the
        mesh from before them is the case's again, and the settings are what
        they were."""
        while (self._undo and self._undo[-1].entry_id > mark
               and self._undo[-1].companion
               and self._undo[-1].companion.get('kind', 'stage') == 'stage'):
            self.undo(current)
        self.moved = False

    def redo(self, current):
        if not self._redo:
            return None
        self.moved = True
        entry = self._redo.pop()
        snapshot = entry.snapshot
        entry.snapshot = current
        self._undo.append(entry)
        return snapshot

    def entries(self) -> dict:
        """What the History panel lists, oldest first.

        ``done`` are the steps taken, oldest first, the last being the one
        Undo would take back; ``undone`` are the steps Redo would re-apply,
        the next one first. ``open`` is how many of each can be taken now,
        and ``away_reason`` says why not all of them (DP-8182).
        """
        reach = {way: self._open_steps(way) for way in ('undo', 'redo')}
        held = (reach['undo'] < len(self._undo)
                or reach['redo'] < len(self._redo))
        return {'done': [entry.describe() for entry in self._undo],
                'undone': [entry.describe() for entry in reversed(self._redo)],
                'open': reach, 'away_reason': STEPS_AWAY if held else ''}

    def companions(self) -> list[dict]:
        """Every companion still reachable by undo or redo."""
        return [entry.companion for entry in (*self._undo, *self._redo)
                if entry.companion]

    def clear(self) -> None:
        self._undo.clear()
        self._redo.clear()
