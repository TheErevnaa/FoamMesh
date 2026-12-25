#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""ProjectState: the single mutation entry point for a FoamMesh project.

It wraps the existing ``SimpleDB``-based configuration (``checkout`` / ``commit``
/ ``toYaml`` / ``validateData``) and layers on the engine guarantees:

* every commit is recorded as a :class:`Transaction` and published on the bus,
* a pre-change snapshot is captured so the change can be undone/redone,
* suggested changes arrive as :class:`Proposal` objects and only touch the
  state when accepted.

Usage mirrors the current GUI pattern, just routed through the state object::

    data = state.checkout()
    data.setValue('.../level', 4)
    state.commit(data, action='set surface refinement', target='body_wall',
                 source=Source.GUI, reason='curvature')

The wrapped db is duck-typed; it must provide ``checkout``, ``commit``,
``snapshot`` and ``restore`` (the ``Configurations`` class does). OpenFOAM
dictionaries are generated from this state by the openfoam writers — they are
outputs, never edited directly.
"""
from __future__ import annotations

from contextlib import nullcontext
from typing import Callable, NamedTuple

from .events import EventBus, Event
from .history import History
from .proposals import Proposal, ProposalStatus
from .transactions import Transaction, TransactionLog, Source, TxStatus


class StageStepError(RuntimeError):
    """The next step moves more than the settings, which only the facade can do."""

    def __init__(self, label: str):
        super().__init__(f'{label!r} is a step that also moves the mesh, the '
                         'geometry or the task state; it is undone '
                         'with what it restores')
        self.label = label


class ProjectState:
    def __init__(self, db, *, bus: EventBus | None = None,
                 history: History | None = None,
                 log: TransactionLog | None = None):
        self._db = db
        self.bus = bus or EventBus()
        self.history = history or History()
        self.log = log or TransactionLog()
        self._proposals: dict[str, Proposal] = {}
        #: DP-6676. ``follower(db)`` after a commit has landed in the db and
        #: before it is recorded (:meth:`follow_commits`).
        self._commit_followers: list = []
        #: DP-8093. The records kept beside the settings, by name
        #: (:meth:`keep_with_steps`).
        self._beside: dict[str, _Kept] = {}

    # ----- reads / checkout ------------------------------------------------
    @property
    def db(self):
        return self._db

    def checkout(self, path: str = ''):
        """Return an editable copy to mutate before committing."""
        return self._db.checkout(path)

    def view(self, path: str = ''):
        """Return a read-only, uncopied look at the document (Plan 50 IP11)."""
        return self._db.view(path)

    def changing(self):
        """Hold the document and its history still, or change both as one step.

        DP-7232. A copy written in another thread takes the document, the
        surfaces and the history under this, so they are of one moment. It
        does nothing for a db that has no such lock.
        """
        hold = getattr(self._db, 'changing', None)
        return hold() if callable(hold) else nullcontext()

    # ----- the single write path ------------------------------------------
    def commit(self, data, *, action: str, source: Source = Source.GUI,
               target: str | None = None, reason: str = '',
               proposal_id: str | None = None,
               step: bool = True) -> Transaction:
        """Write *data* as one step of the history.

        DP-8657. With *step* False it is written and told, and is no step:
        what a run notes of itself. Undo and Redo stand where they stood.
        DP-8999: nor is a step what only says where the window stands. It
        came by itself after a Redo, and the rest of the Redo was gone."""
        with self.changing():
            moves = getattr(data, 'movesOnlyThePlace', None)
            step = step and not (moves is not None and moves())
            snapshot = self._snapshot()
            self._db.commit(data)
            for follower in tuple(self._commit_followers):
                follower(self._db)
            tx = Transaction(
                action=action, source=source, target=target, reason=reason,
                proposal_id=proposal_id, status=TxStatus.APPLIED)
            if step:
                self.log.append(tx)
                self.history.record(snapshot, action,
                                    transactions=(tx.tx_id,))
        told = {} if step else {'step': False}
        self.bus.publish(Event.TRANSACTION_APPLIED, transaction=tx, **told)
        return tx

    def follow_commits(self, follower):
        """Call ``follower(db)`` inside every commit; returns how to stop.

        DP-6676. A value that is counted from another (a refinement level a
        FoamCAD model filled, counted from the base cell) is written with the
        change that moved it: the follower runs once the commit is in the db
        and before the step is recorded, and what it commits into the db is
        part of the same step, so one Undo takes both back. It is the same
        for every way a change arrives, because this is the one write path.
        A follower must not raise.
        """
        self._commit_followers.append(follower)

        def stop():
            try:
                self._commit_followers.remove(follower)
            except ValueError:
                pass

        return stop

    def keep_with_steps(self, name, read, put_back, *, to_save=None,
                        opened=None, recovered=None) -> None:
        """DP-8093. A record in the case that says whose the settings are goes
        back and forward with them: every step keeps ``read()``, and what it
        kept goes to ``put_back`` with its settings, before anyone hears of
        the step.

        DP-8139. A save writes ``to_save()`` (else ``read()``) under *name*
        with the settings. ``opened`` is given what the file of a case just
        opened holds, and ``recovered`` what stood beside the work of a
        session that stopped, once that work is restored."""
        self._beside[name] = _Kept(read, put_back, to_save or read, opened,
                                   recovered)
        self._db.readBeside = self.beside

    def beside(self) -> dict | None:
        """What the case holds beside the settings now, by name (DP-8139)."""
        found = {name: kept.to_save() for name, kept in self._beside.items()}
        return {name: rows for name, rows in found.items()
                if rows is not None} or None

    def opened_beside(self) -> None:
        """The records saved with the settings of the case just opened go to
        who keeps them, once: a project may be attached again."""
        saved, self._db.loadedBeside = (
            getattr(self._db, 'loadedBeside', None), None)
        for name, kept in self._beside.items():
            # Nothing at all is said by the file of a case just made.
            rows = {} if saved == {} else (saved or {}).get(name)
            if rows is not None and kept.opened is not None:
                kept.opened(rows)

    def recovered_beside(self, records) -> None:
        """The settings of a stopped session are in; *records* stood beside
        them, oldest first."""
        for name, kept in self._beside.items():
            rows = [record[name] for record in records if name in record]
            if rows and kept.recovered is not None:
                kept.recovered(rows)

    def replace_document(self, content, *, action: str,
                         source: Source = Source.SYSTEM,
                         then=None) -> Transaction:
        """Replace the whole document as one recorded, undoable change.

        Plan 35 CR9: restoring unsaved changes after a crash is an ordinary
        change set, so it is undoable and itself journalled. ``then()`` runs
        once the document is in, before anyone hears of the change.
        """
        with self.changing():
            snapshot = self._snapshot()
            self._db.restore(content)
            if then is not None:
                then()
            tx = self.log.append(Transaction(
                action=action, source=source, status=TxStatus.APPLIED))
            self.history.record(snapshot, action, transactions=(tx.tx_id,))
        self.bus.publish(Event.TRANSACTION_APPLIED, transaction=tx)
        return tx

    def record_stage(self, label: str, companion: dict, *,
                     source: Source = Source.SYSTEM) -> Transaction:
        """Put a mesh stage run in the one history (UXD7).

        The settings do not change, but the run is a step Undo can take back:
        the entry holds the settings as they stand with *companion*, the mesh
        actions for each direction, so one Undo returns the previous stage and
        the settings it was made from together.
        """
        # Not published as TRANSACTION_APPLIED: nothing authored changed, so
        # the authored revision, the change sets and the autosave journal
        # stay as they were.
        tx = self.log.append(Transaction(
            action=label, source=source, status=TxStatus.APPLIED))
        self.history.record(self._snapshot(), label, companion, (tx.tx_id,))
        return tx

    def history_mark(self) -> int:
        return self.history.mark()

    def take_back(self, mark: int) -> bool:
        """Put the settings back as they stood at *mark* (DP-7692).

        For an operation that failed half way: what it committed is taken out
        of the document and of the history, so Undo is the last real step.
        """
        if self.history_mark() == mark:
            return False
        self.history.squash_since(
            mark, self._snapshot(), self.history.undo_label(), None)
        self.undo()
        self.history.drop_undone()
        return True

    def record_step(self, label: str, companion: dict, mark: int, *,
                    source: Source = Source.SYSTEM) -> Transaction:
        """Put an operation that moved more than the settings in the history.

        *mark* is :meth:`history_mark` taken before it ran; any settings the
        operation committed on the way fold into this one step (UXD7).
        """
        tx = self.log.append(Transaction(
            action=label, source=source, status=TxStatus.APPLIED))
        self.history.squash_since(mark, self._snapshot(), label, companion,
                                  (tx.tx_id,))
        return tx

    def fold_since(self, mark: int, label: str) -> bool:
        """Make the steps taken since *mark* one step called *label*.

        DP-7864. OK in a dialog that moves a body and renames it runs two
        operations and is one action. Steps that moved the geometry keep what
        puts it back; a mesh stage in between is never folded.
        """
        with self.changing():
            taken = self.history.steps_since(mark)
            moved = [entry.companion for entry in taken if entry.companion]
            if len(taken) < 2 or any(
                    companion.get('kind') != 'geometry' for companion in moved):
                return False
            companion = None if not moved else {
                **moved[0], 'undo': moved[0]['undo'], 'redo': moved[-1]['redo']}
            self.history.squash_since(mark, None, label, companion)
        return True

    def fold_own(self, transactions, label: str, task_id: str = '') -> tuple:
        """Make the last steps one step called *label*, as far as they are
        made of *transactions* or are the edit of the step *task_id*. *label*
        may be asked for with the name the first of them has.

        DP-8333. One press writes a group, then the faces of it, then that
        its step was edited. What anybody else changed in between or since
        ends the row, and stays a step of its own. Returns the transactions
        of the one step, none when there was nothing to fold.
        """
        own = set(transactions)

        def of_the_press(entry, last: bool) -> bool:
            companion = entry.companion or {}
            if companion and (companion.get('kind') != 'task'
                              or companion.get('task_id') != task_id):
                return False
            # The edit of the step says no transaction to who asked for it.
            return bool(entry.transactions) and (
                own.issuperset(entry.transactions)
                or bool(companion) and last)

        with self.changing():
            mark, taken = self.history.last_steps(of_the_press)
            if not taken:
                return ()
            if callable(label):
                label = label(taken[0].label)
            if len(taken) == 1:
                if taken[0].label == label:
                    return ()
                taken[0].label = label
                return taken[0].transactions
            tasks = [entry.companion for entry in taken if entry.companion]
            companion = None if not tasks else {
                **tasks[0], 'redo': tasks[-1]['redo']}
            self.history.squash_since(mark, None, label, companion)
        return tuple(tx_id for entry in taken for tx_id in entry.transactions)

    # ----- undo / redo -----------------------------------------------------
    def can_undo(self) -> bool:
        return self.history.can_undo()

    def can_redo(self) -> bool:
        return self.history.can_redo()

    def undo_label(self) -> str:
        return self.history.undo_label()

    def redo_label(self) -> str:
        return self.history.redo_label()

    def undo(self, *, stage_applied: bool = False) -> Transaction | None:
        """Undo the newest step.

        A mesh stage step also moves the mesh on disk, which only the facade
        can do; it passes ``stage_applied=True`` once it has. Anyone else
        reaching such a step is refused rather than leave the settings and
        the mesh disagreeing.
        """
        if self.history.undo_companion() and not stage_applied:
            raise StageStepError(self.history.undo_label())
        label = self.history.undo_label()
        with self.changing():
            snap = self.history.undo(self._snapshot())
            if snap is None:
                return None
            self._restore(snap)
            tx = self.log.append(Transaction(
                action=f'undo {label}'.strip(), source=Source.SYSTEM, status=TxStatus.REVERTED))
        self.bus.publish(Event.UNDONE, transaction=tx)
        return tx

    def redo(self, *, stage_applied: bool = False) -> Transaction | None:
        if self.history.redo_companion() and not stage_applied:
            raise StageStepError(self.history.redo_label())
        label = self.history.redo_label()
        with self.changing():
            snap = self.history.redo(self._snapshot())
            if snap is None:
                return None
            self._restore(snap)
            tx = self.log.append(Transaction(
                action=f'redo {label}'.strip(), source=Source.SYSTEM, status=TxStatus.APPLIED))
        self.bus.publish(Event.REDONE, transaction=tx)
        return tx

    # ----- proposals (suggested changes) ----------------------------------
    def propose(self, proposal: Proposal) -> Proposal:
        self._proposals[proposal.proposal_id] = proposal
        self.bus.publish(Event.PROPOSAL_CREATED, proposal=proposal)
        return proposal

    def proposals(self) -> list[Proposal]:
        return list(self._proposals.values())

    def get_proposal(self, proposal_id: str) -> Proposal | None:
        return self._proposals.get(proposal_id)

    def accept(self, proposal_id: str, apply_fn) -> list[Transaction]:
        """Apply a proposal. *apply_fn(state, proposal)* performs the real
        commits (each with its proposal_id set) and returns them.
        """
        proposal = self._proposals[proposal_id]
        txs = apply_fn(self, proposal) or []
        proposal.status = ProposalStatus.ACCEPTED
        self.bus.publish(Event.PROPOSAL_ACCEPTED, proposal=proposal, transactions=txs)
        return txs

    def reject(self, proposal_id: str) -> Proposal:
        proposal = self._proposals[proposal_id]
        proposal.status = ProposalStatus.REJECTED
        self.bus.publish(Event.PROPOSAL_REJECTED, proposal=proposal)
        return proposal

    # ----- persistence hooks (wired into file_db by the project layer) -----
    def dump_history(self) -> list[dict]:
        return self.log.to_list()

    def load_history(self, items: list[dict]) -> None:
        self.log = TransactionLog.from_list(items)

    def dump_proposals(self) -> list[dict]:
        return [p.to_dict() for p in self._proposals.values()]

    def load_proposals(self, items: list[dict]) -> None:
        from .proposals import Proposal
        read = [Proposal.from_dict(d) for d in (items or [])]
        self._proposals = {p.proposal_id: p for p in read}

    # ----- snapshot helpers ------------------------------------------------
    def _snapshot(self):
        # DP-72. This used to be ``self._db.toYaml()``, and undo parsed the
        # text back and re-validated it. Nobody ever read the text: a snapshot
        # goes to `History`, which holds it opaquely, and comes back only to
        # `_restore`. MEASURED on the reference fixture -- 4.832 ms to
        # serialise against 0.112 ms to copy, and that dump was ~80% of the
        # facade's owner-loop budget on every committed change.
        #
        # DP-6108. The document names each surface's polydata by key, and the
        # polydata lives beside it in the db's file store, which the document
        # copy does not hold. A commit that dropped a surface's polydata (the
        # conformal pair empties the walls it cuts) was undone into rows naming
        # polydata that was gone: the scene refresh died on ``None.GetBounds``
        # and the viewport went blank, MEASURED live 2026-10-31. The store is
        # copied one level down; the VTK objects are shared, as ``checkout``
        # shares them, because an edit replaces a polydata and never mutates it.
        files = getattr(self._db, '_files', None)
        if files is None and not self._beside:
            return self._db.snapshot()
        return _Snapshot(self._db.snapshot(),
                         None if files is None else
                         {group: dict(entries)
                          for group, entries in files.items()},
                         {name: kept.read()
                          for name, kept in self._beside.items()})

    def settings_after(self, direction: str, steps: int):
        """DP-7980. The settings an Undo or Redo of *steps* would restore, to
        read with ``getValue``; None with no step to take."""
        snapshot = self.history.snapshot_after(direction, steps)
        if snapshot is None:
            return None
        return _Settings(snapshot.document if isinstance(snapshot, _Snapshot)
                         else snapshot)

    def _restore(self, snapshot) -> None:
        # In-session snapshots always use the current exact schema, so there
        # is nothing to re-validate: this content was valid when it was taken
        # and copying does not change it.
        if isinstance(snapshot, _Snapshot):
            self._db.restore(snapshot.document)
            if snapshot.files is not None:
                self._db._files = {
                    group: dict(entries)
                    for group, entries in snapshot.files.items()}
            for name, rows in (snapshot.beside or {}).items():
                if rows is not None:
                    self._beside[name].put_back(rows)
            return
        self._db.restore(snapshot)


class _Kept(NamedTuple):
    """How a record beside the settings is read and given back."""
    read: Callable
    put_back: Callable
    to_save: Callable
    opened: Callable | None
    recovered: Callable | None


class _Settings:
    """The values of one snapshot, by path."""

    def __init__(self, document):
        self._document = document

    def getValue(self, path):
        value = self._document
        for key in path.split('/'):
            value = value[key]
        return value


class _Snapshot:
    """An undo step's document with the geometry polydata it names (DP-6108)
    and the records kept beside the settings (DP-8093)."""

    __slots__ = ('document', 'files', 'beside')

    def __init__(self, document, files, beside=None):
        self.document = document
        self.files = files
        self.beside = beside
