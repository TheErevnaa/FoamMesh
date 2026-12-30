"""Persisted engine task state beneath ``foammesh/workflow/``.

An engine branch that rebuilds its :class:`EngineWorkflowGraph` stateless on
every refresh persists, loads and advances nothing, so every task past the
first stays locked forever and "reopen on the same visible stage" is
unimplemented.  This store is that persistence seam.

State lives in a versioned JSON file inside the case, not in the SimpleDB
configuration: task progress is derived runtime state tied to artifacts, and
putting it in configuration would publish it through the AF2 field registry as
if it were an editable engineering field (which gate 10 forbids).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import time

from foammesh.core.engine.contracts import (
    TaskCardinality, TaskState, WorkflowDescriptor,
)
from foammesh.support.utils import unlink_retrying

from .dynamic import COMPLETABLE, EngineWorkflowGraph


#: DP-5727. The window walk wg_roles lost an Accept to ``[WinError 5] Access
#: is denied`` swapping ``gmsh-tasks.json.tmp`` over ``gmsh-tasks.json``: the
#: window reads the task state on other threads, and on Windows a file open
#: for reading cannot be replaced for that instant. The hold is short, so the
#: swap is retried for up to about two seconds before the denial is raised.
_REPLACE_ATTEMPTS = 12
_REPLACE_BACKOFF_SECONDS = 0.03


def _replace_retrying(source: Path, destination: Path, *,
                      sleep=time.sleep) -> None:
    """``os.replace``, retried briefly while Windows refuses the swap."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            sleep(_REPLACE_BACKOFF_SECONDS * (attempt + 1))


#: v2 adds a per-task ``evidence`` map beside ``tasks``.
SCHEMA_VERSION = 2

#: v1 is read without a reset. It carries ``tasks`` in exactly the shape v2
#: uses and simply has no evidence, so it upgrades on the next save. Treating
#: the bump as a migration would discard every in-flight case's progress for a
#: field that was purely additive -- a reset users would experience as data
#: loss and that buys nothing.
SUPPORTED_SCHEMA_VERSIONS = (1, 2)

#: States a recorder leaves alone: the task already carries a result, so
#: recording again would either fail or overwrite evidence with weaker evidence.
#:
#: R184. ``SKIPPED`` is in this set and is the one member for which that
#: reasoning inverts. The "result" it records is *that nothing ran*, so a run
#: arriving afterwards is not weaker evidence over stronger -- it is the only
#: evidence there is. MEASURED on the live tee: Boundary Layers was proceeded
#: past unconfigured, a layer group was then added and ``addLayers`` ran to
#: completion (1,392 -> 3,316 cells, 2.7 layers on the wall), and the run was
#: filed as ``already recorded`` against the skip. So a skipped task is settled
#: against everything except a run that directly performed it; see
#: ``performed`` on :meth:`_record`.
_SETTLED = frozenset({
    TaskState.PASSED, TaskState.WARNING, TaskState.SKIPPED,
    TaskState.COMPLETED, TaskState.WAIVED,
})

#: Plan 37 UF5. The evidence kinds that publish a mesh result. A check's
#: verdict judges a mesh; it does not make one, so it locks nothing.
PUBLISHING_EVIDENCE = frozenset({'stage', 'atomic_run'})
PUBLICATION_SCHEMA_VERSION = 1

#: Plan 43 LY9 (the completion lock, plan section 2). The steps before the
#: engine's own tasks. They are not engine tasks, but Proceed locks them
#: like any other and unlocking Geometry resets everything after it, so they
#: are steps of the lock's order. Plan 54 R5 removed `setup.mesh_setup`:
#: Mesh setup is no longer a step and nothing locks it. An old case's
#: recorded lock on it is outside the order and is ignored (decision 12
#: asks such a case for its route from the engine id, not from this lock).
SETUP_STEPS = ('setup.geometry', 'setup.preparation')
SETUP_TITLES = {'setup.geometry': 'Geometry',
                'setup.preparation': 'Preparation'}
GEOMETRY_STEP = SETUP_STEPS[0]
COMPLETION_SCHEMA_VERSION = 1
#: A task holds its published result while it is in one of these. SKIPPED
#: is the record that nothing ran, so there is nothing of it to lock.
_PUBLISHED_STATES = _SETTLED - {TaskState.SKIPPED}


def run_gated_task_ids(descriptor: WorkflowDescriptor) -> frozenset[str]:
    """Tasks this engine only lets a recorded run accept.

    Declared on the task rather than listed here, so an engine cannot gain a
    compute stage that a manual Update can mark passed.
    """
    return frozenset(task.task_id for task in descriptor.ordered_tasks()
                     if task.run_gated)


class TaskStateError(ValueError):
    pass


@dataclass(frozen=True)
class TaskStateLoadResult:
    """A loaded graph, and why it is not the one on disk if it is not.

    ``load`` returned only a graph, so a reset was indistinguishable from a
    clean read and could not be explained to anyone. Since a reset silently
    discards accepted stages that a user can see disappear, the reason has to
    travel with the graph as far as the GUI, CLI and API.
    """

    graph: EngineWorkflowGraph
    reset_reason: str = ''
    prior: dict = field(default_factory=dict)
    current: dict = field(default_factory=dict)
    #: What the document was refused for, in the loader's own words, when the
    #: refusal was about something inside it. DP-241, left standing: the
    #: reason code says a file was inconsistent and cannot say with what, so
    #: the one contradiction that caused a reset was named in an exception
    #: nobody catches and shown to nobody. Empty for the resets that are about
    #: the file as a whole -- an older schema, a changed workflow -- which
    #: have no task pair behind them.
    detail: str = ''

    @property
    def was_reset(self) -> bool:
        return bool(self.reset_reason)

    def notice(self) -> dict | None:
        """What a surface shows the user, or ``None`` when nothing happened."""
        if not self.was_reset:
            return None
        message = _RESET_MESSAGES.get(
            self.reset_reason, 'Saved workflow progress could not be read '
                               'and has been reset.')
        if self.detail:
            message = f'{message} ({self.detail})'
        return {
            'reason': self.reset_reason,
            'message': message,
            'detail': self.detail,
            'prior': dict(self.prior),
            'current': dict(self.current),
        }


#: Why a reset happened, in words a user can act on. Kept distinct rather than
#: collapsed into "the workflow changed", because the remedies differ: an older
#: build wrote the file, versus the workflow itself was redefined.
_RESET_MESSAGES = {
    'schema_version': (
        'Saved workflow progress was written by a different version of '
        'FoamMesh and has been reset. Meshes and reports are untouched.'),
    'workflow_version': (
        'The meshing workflow advanced to a new version, so saved task '
        'progress has been reset. Meshes and reports are untouched.'),
    'workflow_digest': (
        'The meshing workflow changed, so saved task progress has been reset. '
        'Meshes and reports are untouched.'),
    'unreadable': (
        'Saved workflow progress could not be read and has been reset. '
        'Meshes and reports are untouched.'),
    'inconsistent_state': (
        'Saved workflow progress was inconsistent with the current workflow '
        'and has been reset. Meshes and reports are untouched.'),
}


class EngineTaskStateStore:
    """Load, transition, and atomically persist one engine's task states."""

    def __init__(self, case_path: str | Path, descriptor: WorkflowDescriptor):
        self.descriptor = descriptor
        self.path = (Path(case_path) / 'foammesh' / 'workflow' /
                     f'{descriptor.engine_id}-tasks.json')

    # -- persistence ------------------------------------------------------- #

    def load(self) -> EngineWorkflowGraph:
        """The graph alone, for callers that do not surface the reset."""
        return self.load_result().graph

    def load_result(self) -> TaskStateLoadResult:
        """Load, and say why the file on disk was not used if it was not.

        The checks run **schema first**. ``load`` compared only the digest and
        returned immediately on a mismatch, so a file written by an older build
        could never reach a schema check placed after it -- and ``SCHEMA_VERSION``
        was written by ``save`` and read nowhere at all.
        """
        current = self._contract()
        fresh = EngineWorkflowGraph(self.descriptor)
        if not self.path.is_file():
            return TaskStateLoadResult(fresh, current=current)
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return TaskStateLoadResult(fresh, 'unreadable', current=current)
        if not isinstance(document, dict):
            return TaskStateLoadResult(fresh, 'unreadable', current=current)

        prior = {
            'schema_version': document.get('schema_version'),
            'workflow_version': document.get('workflow_version'),
            'workflow_digest': document.get('workflow_digest'),
        }
        if prior['schema_version'] not in SUPPORTED_SCHEMA_VERSIONS:
            return TaskStateLoadResult(fresh, 'schema_version', prior, current)
        if (prior['workflow_version'] is not None
                and prior['workflow_version'] != self.descriptor.version):
            return TaskStateLoadResult(
                fresh, 'workflow_version', prior, current)
        # A descriptor change invalidates persisted states: stale task IDs or
        # reordered dependencies must not resurrect acceptance.
        if prior['workflow_digest'] != self.descriptor.digest:
            return TaskStateLoadResult(fresh, 'workflow_digest', prior, current)
        try:
            fresh.load(document)
        except (KeyError, ValueError) as error:
            return TaskStateLoadResult(
                EngineWorkflowGraph(self.descriptor), 'inconsistent_state',
                prior, current, str(error))
        return TaskStateLoadResult(fresh, prior=prior, current=current)

    def _contract(self) -> dict:
        return {
            'schema_version': SCHEMA_VERSION,
            'workflow_version': self.descriptor.version,
            'workflow_digest': self.descriptor.digest,
        }

    def evidence(self) -> dict:
        """Per-task evidence, in a map parallel to the task states.

        Deliberately *beside* ``tasks`` rather than nested inside it:
        ``EngineWorkflowGraph.load`` reads ``tasks`` as ``{id: state-string}``
        and calls ``TaskState(value)`` on each, so nesting a record there would
        make every v2 file unreadable by the graph that owns the states.
        """
        if not self.path.is_file():
            return {}
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        stored = document.get('evidence')
        return dict(stored) if isinstance(stored, dict) else {}

    def left_out(self) -> frozenset:
        """The steps last recorded as skipped, or stale since they were.

        DP-8012. Unlock, a new mesh and an Undo past a run mark a skipped
        step stale with the rest. That nothing ran there was then forgotten,
        and the next run recorded a step nobody used as passed.
        """
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
            states = document.get('tasks') or {}
            known = [task for task in document.get('left_out') or ()
                     if states.get(task) == TaskState.STALE.value]
            return frozenset(known) | {
                task for task, state in states.items()
                if state == TaskState.SKIPPED.value}
        except (OSError, ValueError, AttributeError, TypeError):
            return frozenset()

    def ask_again(self, task_ids) -> None:
        """DP-8012. The person set these steps again since they left them
        out: the next run does them."""
        graph = self.load_result().graph
        graph.ask_for(task_ids)
        self.save(graph, left_out=self.left_out() - set(task_ids))

    def read_old_skip(self, task_id: str) -> None:
        """DP-7974. *task_id* is set, and a document that does not say whose
        its skip was may have it from a check: the next run does the step."""
        try:
            document = json.loads(self.path.read_text(encoding='utf-8'))
            old = ('skipped_by_person' not in document
                   and document['tasks'].get(task_id)
                   == TaskState.SKIPPED.value)
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            return
        if old:
            self.ask_again((task_id,))

    def save(self, graph: EngineWorkflowGraph, *,
             evidence: dict | None = None, left_out=None) -> dict:
        retained = self.evidence()
        left_out = self.left_out() if left_out is None else left_out
        for task_id, record in dict(evidence or {}).items():
            retained[task_id] = dict(record)
        # Evidence for a task that no longer holds a result is not evidence.
        live = {
            task_id: record for task_id, record in retained.items()
            if task_id in graph._state and graph.state(task_id) in _SETTLED}
        document = dict(graph.to_dict(), schema_version=SCHEMA_VERSION,
                        evidence=live)
        left_out = sorted(task for task in left_out if task in graph._state
                          and graph.state(task) is TaskState.STALE)
        if left_out:
            document['left_out'] = left_out
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix('.json.tmp')
        # Plan 35 CR9: the bytes are on disk before the rename publishes them,
        # so a crash leaves the old file or the new one, never an empty one.
        with open(temporary, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(document, indent=2, sort_keys=True) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        _replace_retrying(temporary, self.path)
        return document

    # -- transitions ------------------------------------------------------- #

    def apply(self, task_id: str, transition: str) -> dict:
        """Apply one named §5.17 transition and persist the result."""
        loaded = self.load_result()
        graph = loaded.graph
        self.descriptor.task(task_id)  # raises for unknown IDs
        if transition == 'accept':
            if self.descriptor.task(task_id).run_gated:
                raise TaskStateError(
                    f'{task_id} is accepted by a successful run result, '
                    'not a manual update')
            state = graph.state(task_id).value
            if state not in ('configured',):
                graph.configure(task_id)
            change = graph.finish(task_id)
        elif transition == 'configure':
            change = graph.configure(task_id)
        elif transition == 'skip':
            change = graph.skip(task_id)
        elif transition == 'revert':
            change = graph.revert_and_edit(task_id)
        elif transition == 'fail':
            graph.configure(task_id)
            graph.start(task_id)
            change = graph.fail(task_id)
        else:
            raise TaskStateError(f'unknown task transition: {transition}')
        document = self.save(graph)
        return {'transition': change.to_dict(), 'tasks': document['tasks'],
                'workflow_reset_notice': loaded.notice()}

    def record_stage_success(self, task_id: str, *,
                             warning: bool = False, reasons=()) -> dict:
        """Advance exactly the one task a stage run performed.

        Plan 23 §8.4. A stage is evidence for itself and nothing else: a
        successful ``snap`` says nothing about whether layers were added, and
        with a gate now sitting between them, advancing the chain would pass a
        gate on the strength of the run it is supposed to judge.
        """
        self.descriptor.task(task_id)
        return self._record(
            [task_id], warning=warning, evidence={'kind': 'stage'},
            reasons=reasons)

    def stage_chain(self, task_id: str) -> list[str]:
        """The tasks a successful run of ``task_id``'s stage physically implies.

        A stage cannot succeed unless the stages before it ran and the
        manual configuration they consumed existed, so those are part of the
        evidence. The walk follows ``depends_on`` only through tasks that
        carry an engine stage and stops at every check task (run-gated,
        stage-less): a check is a gate, and a stage running behind it is not
        proof the gate was judged. The gate is left to block, and the caller
        reports it. Manual tasks are included only when reached along a
        stage path, so a readiness confirmation that hangs off a gate is
        never accepted by implication.
        """
        self.descriptor.task(task_id)
        wanted: set[str] = set()
        pending = [task_id]
        while pending:
            current = pending.pop()
            if current in wanted:
                continue
            task = self.descriptor.task(current)
            is_root = current == task_id
            is_check = task.run_gated and not task.engine_stage
            if is_check and not is_root:
                continue
            wanted.add(current)
            # DP-35. The walk used to continue only through tasks that carry an
            # engine stage, which stops one hop into a manual task. That fits
            # snappy, where each stage's manual inputs hang directly off a
            # stage. It does not fit gmsh, which runs once behind a chain of
            # seven manual tasks: `stage_chain('gmsh.compute')` came back as
            # `['gmsh.periodic', 'gmsh.compute']`, periodic was locked too, and
            # so a mesh that was built, checked and published advanced nothing
            # at all. Configuration a run consumed is part of what the run
            # proves however many of them are stacked; a check is still a gate
            # and still ends the walk, so no gate is crossed by implication.
            pending.extend(task.depends_on)
        return [task.task_id for task in self.descriptor.ordered_tasks()
                if task.task_id in wanted]

    def stale_checks_below(self, task_ids, *, not_run=()) -> list[str]:
        """Mark stale every judged check that sits below a task just rerun.

        Plan 37 UF3 DP-1038. A check's evidence is a report on one mesh. A
        rerun replaces that mesh, and the recorder keeps a settled task as
        "already recorded" unless the run performed it -- which a check never
        is -- so Geometry fidelity, Resolution adequacy and the summary kept
        reading done, beside the old mesh's verdict, under a mesh they had
        never measured. MEASURED in the user's report: Run to end after an
        edit left every check green.

        Only checks that hold a result and are descendants of a task named
        here are touched; the invalidation carries on below each of them, so
        what was judged through the check is re-judged too. Called before the
        run is recorded, so the recorder then stops at the first stale gate
        and the gate is run again, the way it is after a first run. Returns
        the tasks that went stale.

        ``not_run`` names the run's own checks it did not carry out this
        time (DP-7580): checkMesh reads an OpenFOAM mesh, and a run that
        published none left the verdict on the mesh before it reading passed.
        """
        performed = set(task_ids)
        if not performed:
            return []
        loaded = self.load_result()
        graph = loaded.graph
        below: set[str] = set()
        for task_id in performed:
            try:
                below.update(self.descriptor.descendants(task_id))
            except (KeyError, LookupError, ValueError):
                continue
        changed: list[str] = []
        for task in self.descriptor.ordered_tasks():
            is_check = (task.run_gated and not task.engine_stage
                        or task.task_id in not_run)
            if (not is_check or task.task_id not in below
                    or task.task_id in performed
                    or graph.state(task.task_id) not in _SETTLED):
                continue
            for stale in graph.invalidate(task.task_id, include_self=True):
                if stale not in changed:
                    changed.append(stale)
        if changed:
            self.save(graph)
        return changed

    def stale_stages_from(self, task_id: str) -> list[str]:
        """Mark stale every mesh stage from *task_id* on that holds a result.

        DP-7833. A Run to end makes them all again: the results of the run
        before it are not those of the stages this run has yet to reach.
        """
        order = [task.task_id for task in self.descriptor.ordered_tasks()
                 if task.engine_stage]
        graph = self.load_result().graph
        held = [item for item in order[order.index(task_id):]
                if graph.state(item) in _PUBLISHED_STATES]
        for item in held:
            graph._state[item] = TaskState.STALE
        if held:
            self.save(graph)
        return held

    def mark_out_of_date(self, task_id: str) -> None:
        """DP-8630. *task_id* made the mesh of the case with other settings:
        a step before it that is done again does not make it one not run."""
        graph = self.load_result().graph
        if graph.state(task_id) is not TaskState.STALE:
            graph._state[task_id] = TaskState.STALE
            self.save(graph)

    def take_back_check(self, task_id: str) -> list[str]:
        """DP-8911. *task_id* was run again and gave no verdict: what it held
        of a check before, and what was judged through it, no longer stand."""
        graph = self.load_result().graph
        if graph.state(task_id) not in _SETTLED:
            return []
        changed = list(graph.invalidate(task_id, include_self=True))
        self.save(graph)
        return changed

    def settled_tasks(self, *, skipped: bool = True) -> set[str]:
        """The tasks that hold a result, those passed over among them."""
        states = _SETTLED if skipped else _PUBLISHED_STATES
        graph = self.load_result().graph
        return {task.task_id for task in self.descriptor.ordered_tasks()
                if graph.state(task.task_id) in states}

    def stale_after(self, task_id: str) -> list[str]:
        """Mark stale what the mesh stages after *task_id* left (DP-7958).

        For a mesh that ends at *task_id*: the steps after it, and the checks
        of their results, speak of a mesh that is not in the case.
        """
        order = [task.task_id for task in self.descriptor.ordered_tasks()
                 if task.engine_stage]
        graph = self.load_result().graph
        marked: list[str] = []
        for item in order[order.index(task_id) + 1:]:
            if graph.state(item) in _PUBLISHED_STATES:
                marked += graph.invalidate(item, include_self=True)
        if marked:
            self.save(graph)
        return marked

    def open_from(self, task_id: str | None = None) -> list[str]:
        """DP-9524. Mark stale what the mesh stages from *task_id* on (all of
        them for None or one that is no stage) left, and all judged of it: the
        mesh of the case is about to be another one."""
        order = [task.task_id for task in self.descriptor.ordered_tasks()
                 if task.engine_stage]
        graph = self.load_result().graph
        marked: list[str] = []
        for item in order[order.index(task_id) if task_id in order else 0:]:
            if graph.state(item) in _PUBLISHED_STATES:
                marked += graph.invalidate(item, include_self=True)
        if marked:
            self.save(graph)
        return marked

    def restore_step(self, tasks_text, completion_text, *,
                     reopened: str | None = None,
                     left_with: str | None = None) -> list[str]:
        """Put the task states and the finish locks back (undo and redo of a step).

        UXD7 (DP-1381). The publication records are not touched: a step's
        acceptance does not write them, and they describe meshes on disk.

        ``reopened`` names a step whose acceptance is being undone. Every
        result that held a state when this is called is not wiped with the
        older document: it is marked stale, so the outline says it was made
        before the step was reopened and needs re-running, and its mesh and
        reports stay where they are. Returns the tasks marked.

        DP-8317. ``left_with`` is the document on the other side of the step.
        While it is the one on disk nothing but the step has happened, and
        what it is taken back to is still true. Otherwise a mesh was made or
        went out of date in between, which the older document knows nothing
        of. That is asked of every task and not of the descendants of the
        step only: nothing depends on a side branch (``gmsh.geometry``), and
        the mesh was called accepted from its Undo on.
        """
        on_disk, _publications = self.document_texts()
        left_out = self.left_out()
        current = self.load_result().graph
        own_skips = current.skipped_by_person()
        moved_on = left_with is None or left_with != on_disk
        # The step itself goes back to what it was, and with it the optional
        # steps before it that its acceptance passed over.
        own = {reopened} if reopened else set()
        pending = list(own)
        while pending:
            try:
                parents = self.descriptor.task(pending.pop()).depends_on
            except (KeyError, LookupError, ValueError):
                break                           # a setup step is not a task
            fresh = [name for name in parents if name not in own
                     and not self.descriptor.task(name).engine_stage]
            own.update(fresh)
            pending += fresh
        held = [task.task_id for task in self.descriptor.ordered_tasks()
                if task.task_id not in own and current.state(task.task_id)
                in _SETTLED | {TaskState.STALE}] if moved_on else []
        old = [task.task_id for task in self.descriptor.ordered_tasks()
               if task.engine_stage and current.state(task.task_id)
               is TaskState.STALE] if moved_on else []
        if tasks_text is None:
            unlink_retrying(self.path)                         # DP-8041
        else:
            _write_text_durably(self.path, tasks_text)
        self.restore_completion(completion_text)
        marked: list[str] = []
        if held or old:
            graph = self.load_result().graph
            for task_id in held:
                if graph.state(task_id) not in _SETTLED | {TaskState.STALE}:
                    graph._state[task_id] = TaskState.STALE
                    marked.append(task_id)
            for task_id in old:
                # Out of date now, and done in the document: of another mesh.
                if graph.state(task_id) in _SETTLED:
                    marked += [name for name in graph.invalidate(task_id)
                               if name not in marked]
            if marked:
                graph._own_skips |= own_skips & set(marked)
                self.save(graph, left_out=left_out | self.left_out())
        return marked

    def record_stage_chain_success(self, task_id: str, *,
                                   warning: bool = False,
                                   reasons=()) -> dict:
        """Advance a stage task together with the chain its success proves.

        Used by ``workflow.run_stage``, which the legacy step pages call:
        a user who ran snap from the Snap page never visited the tree, so
        this is the only place the tree can learn that the base grid,
        surface features and castellation preceded it. Gates are not
        crossed; see :meth:`stage_chain`.
        """
        chain = self.stage_chain(task_id)
        # A warning belongs to the stage that raised it; the stages it proves
        # ran before it are recorded as the plain passes they were.
        #
        # ``performed`` is the same distinction applied to skips: this run
        # performed exactly one stage and merely implies the rest, so a stage
        # the user deliberately skipped is not un-skipped because the stage
        # after it succeeded. Layers on the record of a mesh that has none is
        # the mirror image of R184 and no better.
        return self._record(
            chain, warning=warning, warning_for={task_id},
            performed={task_id}, reasons=reasons,
            evidence={'kind': 'stage', 'stage_task': task_id})

    def record_atomic_run_success(self, task_ids, *,
                                  warning: bool = False,
                                  waived=(), configured=None,
                                  warning_for=None, reasons=(),
                                  evidenced=()) -> dict:
        """Advance the tasks one atomic engine run actually performed.

        Some engines do several tasks in one invocation -- ``mesh.gmsh.run``
        computes, publishes and checks in a single process -- so the caller
        names what its run covered. It is still bounded: a task the run did not
        perform is not advanced because it happened to declare a stage.

        ``waived`` names the tasks whose own gate failed and which a human
        accepted anyway. R119/R158: without it, a run published through
        **Accept anyway** recorded ``PASSED`` on the very task whose gate had
        just refused the mesh, so the outline painted the plain ``COMPLETED``
        tick over a recorded override and the ``WAIVED`` glyph the app already
        defines was never drawn for the one case it exists for.

        ``configured`` names the optional tasks this run's configuration asked
        for (DP-228). The graph cannot answer that question: a page save that
        was refused as locked leaves its task READY, and DP-35 grades a READY
        optional task as unused. The job the runner consumed can answer it, so
        that is what the caller reads and hands here. ``None`` says the
        caller does not know (DP-8012).

        ``warning_for`` names the tasks the run's warning is about (DP-817).
        It defaults to every task the run performed, which is right only when
        the warning really is about all of them: a checkMesh verdict judges
        the finished mesh and belongs to the QA task, not to the surface
        features, castellation, snap and layers stages that ran before it.
        """
        performed = set(task_ids)
        known = {task.task_id for task in self.descriptor.ordered_tasks()}
        # A configuration naming a task this engine does not have is dropped
        # rather than raised: it is derived from a job document, and a job that
        # named one must not take down a run that produced a mesh.
        if configured is not None:
            configured = frozenset(configured) & known
        unknown = sorted(performed - known)
        if unknown:
            raise TaskStateError(
                f'atomic run claims tasks this engine does not have: {unknown}')
        # DP-35. The run's own tasks, plus the configuration each of them
        # physically consumed. Naming only the covered tasks was correct about
        # what ran and useless in practice on an engine that runs once: the
        # first of them sat behind seven manual tasks nothing else accepts, so
        # the recorder was blocked at its first step and a mesh that had been
        # built, checked and published moved the outline not at all. `performed`
        # keeps the distinction that matters -- these three were done, the rest
        # are implied -- so an optional step nobody used is still recorded as
        # unused rather than as a pass.
        wanted: set[str] = set()
        for task_id in performed:
            wanted.update(self.stage_chain(task_id))
        ordered = [task.task_id for task in self.descriptor.ordered_tasks()
                   if task.task_id in wanted]
        return self._record(
            ordered, warning=warning,
            warning_for=(performed if warning_for is None
                         else set(warning_for) & performed),
            performed=performed, evidence={'kind': 'atomic_run'},
            reasons=reasons,
            configured=configured, waived=frozenset(waived),
            evidenced=frozenset(evidenced) & performed)

    def settle_run_confirmations(self, performed) -> dict:
        """Settle the plain confirmations of the rows a whole run went through.

        DP-6664 (user, 2026-12-05). A finished whole-pipeline run settles
        what Proceed on those rows settles. `stage_chain` keeps a readiness
        confirmation out of a run's own record, and the outline's rows fold
        it in (Plan 32: Reference readiness rides the Domain & regions row
        on snappy and the Sizing row on Gmsh), so after an API run, or the
        window's own Finish all steps, the row read unfinished and the
        gates behind the confirmation stayed locked: Snap fidelity, Layers
        and Quality on snappy, the native fidelity on Gmsh.

        A plain confirmation is a task with no engine stage that is not run
        gated, ordered before the last stage the run ``performed``. Proceed
        accepts one (`StepManager._settleTask`), and skips an optional one
        nobody configured. Only READY, CONFIGURED and STALE tasks are
        touched: a task already settled, still locked, or reopened for
        editing is left as it is. Returns ``{'accepted', 'skipped',
        'tasks'}``.

        DP-8003. Unlock, and an Undo past a run, leave the confirmation
        STALE; Proceed settles it from there, and a whole run made its mesh
        from the present inputs. Left out, Regions, Refinement, Layers and
        Quality stayed "Stale" after a run that ended well. The same holds
        for an optional check Proceed left out (Native mesh fidelity on
        Gmsh): it is left out again, or Generate stays "to be done again"
        under the mesh it just made. One somebody ran stays STALE, for its
        reading is of the older mesh; the outline does not wait for it.
        """
        ordered = list(self.descriptor.ordered_tasks())
        position = {task.task_id: index for index, task in enumerate(ordered)}
        staged = [position[task_id] for task_id in performed
                  if task_id in position
                  and self.descriptor.task(task_id).engine_stage]
        accepted: list[str] = []
        skipped: list[str] = []
        if not staged:
            return {'accepted': accepted, 'skipped': skipped,
                    'tasks': self.snapshot()['tasks']}
        last = max(staged)
        graph = self.load_result().graph
        left_out = self.left_out()
        changed = False
        for task in ordered[:last]:
            state = graph.state(task.task_id)
            if task.engine_stage or task.run_gated and not (
                    task.cardinality is TaskCardinality.OPTIONAL
                    and state is TaskState.STALE
                    and task.task_id in left_out):
                continue
            if state not in (TaskState.READY, TaskState.CONFIGURED,
                             TaskState.STALE):
                continue
            optional = task.cardinality is TaskCardinality.OPTIONAL
            try:
                if optional and (state is TaskState.READY
                                 or state is TaskState.STALE
                                 and task.task_id in left_out):  # DP-8012
                    graph.skip(task.task_id, by_person=False)
                    skipped.append(task.task_id)
                else:
                    if state is not TaskState.CONFIGURED:
                        graph.configure(task.task_id)
                    graph.finish(task.task_id)
                    accepted.append(task.task_id)
            except ValueError:
                continue
            changed = True
        tasks = (self.save(graph)['tasks'] if changed
                 else self.snapshot()['tasks'])
        return {'accepted': accepted, 'skipped': skipped, 'tasks': tasks}

    def record_check_result(self, task_id: str, *, evidence: dict,
                            warning: bool = False) -> dict:
        """Record one stage-less report task from a validated report.

        The only way a run-gated task with no ``engine_stage`` can be accepted:
        a manual ``accept`` is refused, and the stage recorders never reach it.
        ``evidence`` carries the report fingerprints the caller already
        validated, so what advanced the task is recoverable afterwards.
        """
        task = self.descriptor.task(task_id)
        if task.engine_stage:
            raise TaskStateError(
                f'{task_id} is an engine stage; use record_stage_success')
        if not evidence:
            raise TaskStateError(
                f'{task_id} cannot be completed without report evidence')
        return self._record([task_id], warning=warning,
                            evidence={'kind': 'check', **dict(evidence)},
                            complete=True)

    def _record(self, task_ids, *, warning: bool, evidence: dict,
                complete: bool = False, warning_for=None, performed=None,
                configured=None, waived=frozenset(),
                reasons=(), evidenced=frozenset()) -> dict:
        """Advance the named tasks, stopping cleanly and keeping what advanced.

        The previous recorder raised into a caller that swallowed the exception
        *and* discarded the graph, because it saved only after the loop. A run
        that hit an unmet prerequisite therefore advanced nothing at all and
        said nothing about it. Here the first task that cannot advance ends the
        run, and everything before it is persisted with a stated reason.

        ``performed`` names the tasks this run actually carried out, as opposed
        to the ones it merely implies ran. It defaults to all of them, which is
        true of every caller but the chain recorder. Its only effect is on
        ``SKIPPED``: a skip says nothing ran, so a run that performed the task
        replaces it, while a run that only implies it leaves the skip standing.

        ``configured`` names the optional tasks whose configuration this run
        consumed, read back from the job the runner was given. An optional task
        in it was used however the graph reads, so it is recorded as the pass
        it was rather than as the skip DP-35 writes for a task nobody
        configured. It is not the same claim as ``performed``: a warning still
        belongs to the stage that raised it, so a task named here and nowhere
        else is recorded PASSED and not WARNING.

        DP-817. A task this run performed that already holds a run result
        (PASSED or WARNING) has that result replaced by this run's. It used to
        be filed as ``already recorded``, so a WARNING outlived every clean
        rerun of the stage that raised it and the outline kept a warning
        nothing on disk could explain. A task the run merely implies keeps
        its result: nothing about it was measured again.

        ``reasons`` are the warning texts, kept in the evidence of each task
        this run leaves at WARNING so the page can say what the warning was.
        """
        reasons = [str(text) for text in (reasons or ()) if str(text).strip()]
        performed = set(task_ids) if performed is None else set(performed)
        # DP-8012. A stale optional step was used or not as the run says, and
        # when the run does not say, as it was before it went stale.
        left_out = self.left_out()
        told = configured is not None
        configured = frozenset(configured or ())
        loaded = self.load_result()
        graph = loaded.graph
        advanced: list[str] = []
        warned: set[str] = set()
        skipped: list[dict] = []
        blocked: dict | None = None

        for task_id in task_ids:
            task = self.descriptor.task(task_id)
            state = graph.state(task_id)
            warns = warning and (warning_for is None or task_id in warning_for)
            rerun = (state in {TaskState.PASSED, TaskState.WARNING}
                     and task_id in performed and task_id not in waived
                     and not complete
                     and not (state is TaskState.PASSED and not warns))
            if rerun:
                graph.restate(task_id, warning=warns)
                advanced.append(task_id)
                if warns:
                    warned.add(task_id)
                continue
            # A waived task is never "already recorded": the previous run left
            # it PASSED, which is exactly the record R119/R158 says is wrong.
            # Nor is a skipped task this run performed (R184): the skip is the
            # record that nothing ran, and something just did.
            ran_after_skip = (state is TaskState.SKIPPED
                              and (task_id in performed
                                   or task_id in configured))
            if state in _SETTLED and task_id not in waived and not ran_after_skip:
                skipped.append({'task_id': task_id, 'reason': 'already recorded',
                                'state': state.value})
                continue
            # DP-228. "Unused" is a fact about the configuration the run
            # consumed, not about the graph. MEASURED on the
            # `workflow-ux-20260915` audit: the Boundary layers page was saved
            # with three layers, the save was refused as locked by
            # prerequisites and reported as `Settings saved`, the run grew
            # 7,914 prisms, and this graded the task SKIPPED because it was
            # still READY. A task whose settings the run consumed was used,
            # whatever the page save left behind.
            unused = (task_id not in configured
                      and (state in {TaskState.READY, TaskState.LOCKED}
                           or state is TaskState.STALE
                           and (told or task_id in left_out)))
            if task.cardinality is TaskCardinality.REPEATABLE and unused:
                # An unconfigured repeatable task was explicitly not used.
                graph.skip(task_id, by_person=False)
                advanced.append(task_id)
                continue
            if (task.cardinality is TaskCardinality.OPTIONAL and unused
                    and task_id not in performed):
                # DP-35. The same rule, for the same reason. An optional task
                # the run did not perform and nobody configured was not done,
                # and recording it as PASSED would write "Boundary Layers:
                # passed" onto every mesh that has no boundary layers -- a
                # worse record than the LOCKED it replaces, not a better one.
                # An optional task the user *did* configure is CONFIGURED here,
                # so it falls through and is recorded as the pass it was.
                try:
                    graph.skip(task_id, by_person=False)
                except ValueError as error:     # DP-8012: behind a check
                    blocked = {'task_id': task_id, 'reason': str(error),
                               'state': state.value}
                    break
                advanced.append(task_id)
                continue
            try:
                if task_id in waived:
                    # R119/R158. The gate refused and a human overrode it, so
                    # the run is recorded as what it was: a failure somebody
                    # decided to ship. Driven through FAILED rather than
                    # jumping to WAIVED, because `waive` refuses any other
                    # origin -- a waiver over a pass is not a decision.
                    if state in _SETTLED:
                        graph.revert_and_edit(task_id)
                    if state is not TaskState.CONFIGURED:
                        graph.configure(task_id)
                    graph.start(task_id)
                    graph.fail(task_id)
                    graph.waive(task_id)
                elif complete or task_id in evidenced:
                    # R180. `complete` refuses to run from EDITING, and a
                    # check task reaches EDITING the moment anyone presses
                    # Revert and edit on it. From there it is a dead end: a
                    # run-gated task refuses `accept`, and the run that should
                    # settle it rewrote its report and was then blocked here
                    # -- silently, because `_record` reports a block in its
                    # return value and every caller looked only at the state.
                    # MEASURED on tee_snappy_v2: snappy.fidelity_snap sat at
                    # `editing` with no recorded evidence and a current
                    # report on disk, so Layers, QA, Fidelity, Resolution,
                    # Summary and Export were all locked behind a gate that
                    # had in fact been run. Settings entered against a task a
                    # run must judge are CONFIGURED (R134), which is exactly
                    # the state `complete` accepts, so that is the step taken
                    # before it.
                    if state not in COMPLETABLE:
                        graph.configure(task_id)
                    graph.complete(task_id, verdict=str(
                        evidence.get('verdict') or ''))
                else:
                    if state is not TaskState.CONFIGURED:
                        graph.configure(task_id)
                    graph.finish(task_id, warning=warns)
                    if warns:
                        warned.add(task_id)
            except ValueError as error:
                blocked = {'task_id': task_id, 'reason': str(error),
                           'state': state.value}
                break
            advanced.append(task_id)

        waiting = []
        if evidence.get('kind') in PUBLISHING_EVIDENCE:
            # DP-8990. A step the run did behind a check that is not judged
            # yet: the mesh was made from it, and it waits to be recorded.
            behind = ([] if blocked is None else
                      task_ids[task_ids.index(blocked['task_id']):])
            waiting = [task_id for task_id in behind if task_id in performed
                       and self.descriptor.task(task_id).engine_stage
                       not in (None, '', 'checkMesh')]
            for task_id in waiting:
                if graph.state(task_id) in (TaskState.STALE,
                                            TaskState.CONFIGURED):
                    # What it was out of date with is made anew.
                    graph._state[task_id] = TaskState.LOCKED
        document = self.save(graph, evidence={
            task_id: (dict(evidence, warnings=list(reasons))
                      if task_id in warned and reasons else dict(evidence))
            for task_id in advanced})
        if evidence.get('kind') in PUBLISHING_EVIDENCE:
            # Plan 37 UF5 DP-1040. What a run consumed is published, and a
            # published task's mesh inputs are locked until it is unlocked.
            # Everything the run implies counts, not only what it advanced: a
            # manually accepted Gmsh sizing page is "already recorded" here,
            # and the mesh was still built from it. Nothing past a block ran.
            reached = list(task_ids)
            if blocked is not None and blocked['task_id'] in reached:
                reached = reached[:reached.index(blocked['task_id'])]
            self._publish(graph, reached, evidence)
            self._keep_waiting(waiting, performed)
        return {'tasks': document['tasks'], 'advanced': advanced,
                'skipped': skipped, 'blocked': blocked,
                'evidence': dict(evidence),
                'stored_evidence': document['evidence'],
                'workflow_reset_notice': loaded.notice()}

    def snapshot(self) -> dict:
        loaded = self.load_result()
        graph = loaded.graph
        return dict(graph.to_dict(), schema_version=SCHEMA_VERSION,
                    next_runnable=graph.next_runnable(),
                    evidence=self.evidence(),
                    locked=self.locked_tasks(graph),
                    completion_locked=self.completion_locked_steps(graph),
                    locked_steps=self.locked_steps(graph),
                    publications=self.lock_state(graph),
                    workflow_reset_notice=loaded.notice())

    # -- publications and the step lock (Plan 37 UF5) --------------------- #

    @property
    def publications_path(self) -> Path:
        return self.path.with_name(
            f'{self.descriptor.engine_id}-publications.json')

    def publications(self) -> dict:
        """The revisioned publication manifest (empty when never written).

        A case meshed before UF5 has none: its results are of unknown
        provenance, nothing is locked, and nothing is invented for it.
        """
        empty = {'schema_version': PUBLICATION_SCHEMA_VERSION,
                 'engine_id': self.descriptor.engine_id,
                 'revision': 0, 'publications': {}}
        try:
            document = json.loads(self.publications_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return empty
        except (OSError, ValueError):
            return dict(empty, unreadable=True)
        if not isinstance(document, dict) or not isinstance(
                document.get('publications'), dict):
            return dict(empty, unreadable=True)
        return document

    def _write_publications(self, document: dict) -> dict:
        _write_json_durably(self.publications_path, document)
        return document

    def _publish(self, graph: EngineWorkflowGraph, task_ids, evidence: dict) -> dict:
        document = self.publications()
        known = {task.task_id for task in self.descriptor.ordered_tasks()}
        mesh = mesh_identity(self.path.parents[2])
        stamp = _now()
        revision = int(document.get('revision') or 0) + 1
        changed = False
        for task_id in task_ids:
            if task_id not in known or graph.state(task_id) not in _PUBLISHED_STATES:
                continue
            document['publications'][task_id] = {
                'active': True, 'revision': revision, 'published_at': stamp,
                'evidence_kind': str(evidence.get('kind') or ''),
                'stage_task': evidence.get('stage_task'),
                'state': graph.state(task_id).value,
                'mesh_revision': mesh}
            changed = True
        if not changed:
            return document
        document['revision'] = revision
        document['schema_version'] = PUBLICATION_SCHEMA_VERSION
        document['engine_id'] = self.descriptor.engine_id
        return self._write_publications(document)

    def _keep_waiting(self, waiting, performed) -> None:
        """DP-8990. Note the steps a run did that are not recorded yet. A
        run of an earlier step made a mesh without the later ones."""
        document = self.publications()
        kept = document.get('waiting') or []
        gone = set(performed).union(
            *(self.descriptor.descendants(task_id) for task_id in performed))
        now = [task_id for task_id in kept if task_id not in gone]
        now += [task_id for task_id in waiting if task_id not in now]
        if now != kept and not document.get('unreadable'):
            document['waiting'] = now
            self._write_publications(document)

    def waiting_tasks(self) -> frozenset:
        """DP-8990. The steps the mesh was made with that no record has yet:
        a check before them was not judged when the run ended."""
        return frozenset(self.publications().get('waiting') or ())

    def held_tasks(self, graph: EngineWorkflowGraph | None = None
                   ) -> list[str]:
        """DP-8990. Of :meth:`waiting_tasks`, those that still wait, over
        steps that stand. A run holds what they set as it does the recorded
        ones. The window shows such a step shut, waiting for the check."""
        waiting = self.waiting_tasks()
        if not waiting:
            return []
        graph = graph or self.load()
        stages = [task.task_id for task in self.descriptor.ordered_tasks()
                  if task.engine_stage]
        return [task_id for task_id in stages if task_id in waiting
                and graph.state(task_id) is TaskState.LOCKED
                and all(graph.state(before) in _PUBLISHED_STATES
                        for before in stages[:stages.index(task_id)])]

    def locked_tasks(self, graph: EngineWorkflowGraph | None = None) -> list[str]:
        """The tasks whose mesh inputs are locked, in outline order.

        Locked means an *active* publication and a graph state that still
        holds the published result. The publication manifest is the
        authority (PASSED alone is not: a manual accept publishes nothing),
        and the graph is the revision check: any path that staled or reopened
        the task -- a configure, a reset, an unlock of a predecessor walked
        along the dependency edges -- has already moved it out of the
        published states, so its lock went with it.

        Plan 43 LY9. A task the user finished with Proceed is locked too (the
        completion lock): it is in this list for as long as the state it was
        finished in holds, whether or not a run published it.
        """
        have_completion = self.completion_path.is_file()
        if not have_completion and not self.publications_path.is_file():
            return []
        graph = graph or self.load()
        active = set(self.completion_locked_tasks(graph))
        if self.publications_path.is_file():
            active |= {task_id for task_id, record in
                       self.publications()['publications'].items()
                       if isinstance(record, dict) and record.get('active')
                       and task_id in graph._state
                       and graph.state(task_id) in _PUBLISHED_STATES}
            # DP-8640. The run locked the page of a task it left unused.
            active |= self._drawn_on(active, graph)
        return [task.task_id for task in self.descriptor.ordered_tasks()
                if task.task_id in active]

    def _drawn_on(self, locked, graph) -> set[str]:
        """DP-8640. The settled tasks drawn on the page of a step in
        *locked*. The page is shut as one, and the store left them open:
        "Sizing is not locked" beside a Sizing page that took no typing."""
        from .step_tabs import PAGE_STEPS
        pages = PAGE_STEPS.get(self.descriptor.engine_id) or {}
        return {task_id for task_id, page in pages.items()
                if page in locked and task_id in graph._state
                and graph.state(task_id) in _SETTLED}

    def _page_out_of_date(self, step_id: str, graph) -> bool:
        from .step_tabs import PAGE_STEPS
        pages = PAGE_STEPS.get(self.descriptor.engine_id) or {}
        return any(page == step_id and task_id in graph._state
                   and graph.state(task_id) is TaskState.STALE
                   for task_id, page in pages.items())

    def page_step(self, step_id: str, locked=None) -> str:
        """DP-8640. The step whose lock holds *step_id*: the one of the page
        that draws it while that is locked, else *step_id* itself."""
        from .step_tabs import PAGE_STEPS
        page = (PAGE_STEPS.get(self.descriptor.engine_id) or {}).get(step_id)
        if page is None:
            return step_id
        return page if page in (
            self.locked_steps() if locked is None else locked) else step_id

    # -- Plan 43 LY9: the completion lock --------------------------------- #

    @property
    def completion_path(self) -> Path:
        """One file for the case: the setup steps belong to no engine."""
        return self.path.with_name('completion-locks.json')

    def completion_document(self) -> dict:
        empty = {'schema_version': COMPLETION_SCHEMA_VERSION, 'revision': 0,
                 'locked': {}}
        try:
            document = json.loads(self.completion_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return empty
        except (OSError, ValueError):
            return dict(empty, unreadable=True)
        if not isinstance(document, dict) or not isinstance(
                document.get('locked'), dict):
            return dict(empty, unreadable=True)
        return document

    def step_order(self) -> list[str]:
        """Every step the lock orders: the setup steps, then the tasks."""
        return [*SETUP_STEPS,
                *(task.task_id for task in self.descriptor.ordered_tasks())]

    def step_title(self, step_id: str) -> str:
        if step_id in SETUP_TITLES:
            return SETUP_TITLES[step_id]
        return self.descriptor.task(step_id).title

    def tab_title(self, step_id: str) -> str:
        """DP-8092. The tab a sentence names for the step."""
        if step_id in SETUP_TITLES:
            return SETUP_TITLES[step_id]
        from .step_tabs import tab_title
        return tab_title(self.descriptor, step_id)

    def _require_step(self, step_id: str) -> None:
        if step_id in SETUP_TITLES:
            return
        self.descriptor.task(step_id)       # raises for an unknown id

    def completion_locked_steps(self, graph: EngineWorkflowGraph | None = None
                                ) -> list[str]:
        """The steps Proceed has locked and whose finished state still holds.

        A setup step has no state of its own to check; it stays locked until
        it is unlocked, or (DP-8759) while a task drawn on its page is out of
        date: Preparation was ticked, and Sizing waited for it. A task also drops out of the list the moment the
        graph moves it out of a settled state (a reset, an edit that was
        allowed through before the lock existed), so the list never claims a
        lock over a step that is not done.
        """
        recorded = self.completion_document()['locked']
        if not recorded:
            return []
        graph = graph or self.load()
        found = {step_id for step_id in recorded
                 if (step_id in SETUP_TITLES
                     and not self._page_out_of_date(step_id, graph)) or (
                     step_id in graph._state
                     and graph.state(step_id) in _SETTLED)}
        found |= self._drawn_on(found, graph)
        return [step_id for step_id in self.step_order() if step_id in found]

    def completion_locked_tasks(self, graph: EngineWorkflowGraph | None = None
                                ) -> list[str]:
        return [step for step in self.completion_locked_steps(graph)
                if step not in SETUP_TITLES]

    def locked_steps(self, graph: EngineWorkflowGraph | None = None) -> list[str]:
        """Every locked step in the lock's order, setup steps included."""
        graph = graph or self.load()
        tasks = set(self.locked_tasks(graph))
        setup = set(self.completion_locked_steps(graph)) & set(SETUP_STEPS)
        return [step for step in self.step_order()
                if step in tasks or step in setup]

    def is_step_locked(self, step_id: str) -> bool:
        return step_id in self.locked_steps() or step_id in self.held_tasks()

    def lock_completed(self, step_id: str) -> dict:
        """Proceed locks the step: it is finished and protected (section 2).

        A task has to be in a settled state (accepted, passed, skipped,
        completed or waived): there is nothing to protect on a step that is
        not done, and a lock over one would make it impossible to finish.
        """
        self._require_step(step_id)
        loaded = self.load_result()
        graph = loaded.graph
        if step_id not in SETUP_TITLES and graph.state(step_id) not in _SETTLED:
            raise TaskStateError(
                f'{self.tab_title(step_id)} is not done, so it cannot be '
                'locked')
        document = self.completion_document()
        document.pop('unreadable', None)
        # The steps before it are what it was finished on, so they are
        # protected with it: the locked steps are always a run from the
        # start, never a locked step with an open one behind it.
        order = self.step_order()
        wanted = [step for step in order[:order.index(step_id) + 1]
                  if step in SETUP_TITLES or graph.state(step) in _SETTLED]
        added = [step for step in wanted if step not in document['locked']]
        if added:
            revision = int(document.get('revision') or 0) + 1
            for step in added:
                document['locked'][step] = {'locked_at': _now(),
                                            'revision': revision}
            document['revision'] = revision
            document['schema_version'] = COMPLETION_SCHEMA_VERSION
            _write_json_durably(self.completion_path, document)
        return {'step_id': step_id, 'locked': self.locked_steps(graph),
                'revision': document['revision']}

    def completion_text(self):
        try:
            return self.completion_path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None

    def restore_completion(self, text) -> None:
        """Put the completion document back byte for byte (undo, rollback)."""
        if text is None:
            unlink_retrying(self.completion_path)              # DP-8041
            return
        _write_text_durably(self.completion_path, text)

    def lock_state(self, graph: EngineWorkflowGraph | None = None) -> dict:
        if not self.publications_path.is_file():
            return {}
        graph = graph or self.load()
        locked = set(self.locked_tasks(graph))
        result = {}
        for task_id, record in self.publications()['publications'].items():
            if isinstance(record, dict):
                result[task_id] = dict(record, locked=task_id in locked)
        return result

    def is_locked(self, task_id: str) -> bool:
        return task_id in self.locked_tasks()

    def published_locked_tasks(self, graph: EngineWorkflowGraph | None = None
                               ) -> list[str]:
        """DP-7085. The locked tasks whose result some run published (the
        mesh on disk was made from them). A task in :meth:`locked_tasks` and
        not here is locked only because Proceed finished it.

        DP-8822. A task drawn on the page of such a step is locked by the same
        run: "it was finished with Proceed" was said where nobody had."""
        if not self.publications_path.is_file():
            return []
        graph = graph or self.load()
        found = [task_id for task_id, record in
                 self.publications()['publications'].items()
                 if isinstance(record, dict) and record.get('active')
                 and task_id in graph._state
                 and graph.state(task_id) in _PUBLISHED_STATES]
        finished = self.completion_locked_tasks(graph)
        return found + sorted(self._drawn_on(found, graph).difference(
            found, finished))

    def unlock_scope(self, step_id: str) -> list[str]:
        """The step and every step that has to be done again after it.

        Plan 43 LY9. A step finished with Proceed carries every step after
        it in the lock's order, whether or not the dependency edges reach
        them: the mesh that exists must match the settings of every locked
        step, so reopening one reopens the rest. A step that is locked only
        because a run published it keeps the earlier scope, the dependency
        edges (Plan 37 UF5).

        DP-8640. A task drawn on another step's page opens with that page.
        """
        self._require_step(step_id)
        step_id = self.page_step(step_id)
        recorded = self.completion_document()['locked']
        if step_id not in recorded and step_id not in SETUP_TITLES:
            return [step_id, *self.descriptor.descendants(step_id)]
        order = self.step_order()
        later = order[order.index(step_id) + 1:]
        if step_id in SETUP_TITLES:
            return [step_id, *later]
        return [step_id, *later]

    def unlock(self, task_id: str, *, operation_id: str) -> dict:
        """Reopen a locked step and discard the results that depend on it.

        The step and everything after it go back to not done: a task goes
        STALE (its values are kept; the ribbon reads that as not done), its
        publication is deactivated -- kept rather than deleted, so the
        historical record stays addressable -- and its completion lock is
        removed. Unlocking Geometry starts every later step over, as for new
        geometry: the task states are reset, not marked out of date.
        """
        loaded = self.load_result()
        graph = loaded.graph
        locked = [*self.locked_steps(graph), *self.held_tasks(graph)]
        if task_id not in locked:
            raise TaskStateError(f'{task_id} is not locked')
        task_id = self.page_step(task_id, locked)
        scope = self.unlock_scope(task_id)
        resets = task_id == GEOMETRY_STEP
        if resets:
            invalidated = [step for step in scope if step in graph._state
                           and graph.state(step) is not TaskState.LOCKED]
            graph = EngineWorkflowGraph(self.descriptor)
        else:
            invalidated = []
            for step in scope:
                if step in graph._state:
                    invalidated.extend(
                        item for item in graph.invalidate(step, include_self=True)
                        if item not in invalidated)
        document = self.save(graph)
        cleared = self._clear_completion(scope)
        publications = self.publications()
        revision = int(publications.get('revision') or 0) + 1
        deactivated = []
        for scoped in scope:
            record = publications['publications'].get(scoped)
            if isinstance(record, dict) and record.get('active'):
                record['active'] = False
                record['deactivated_by'] = operation_id
                record['deactivated_revision'] = revision
                deactivated.append(scoped)
        publications['revision'] = revision
        if publications.get('waiting'):                         # DP-8990
            publications['waiting'] = [
                step for step in publications['waiting'] if step not in scope]
        publications.pop('unreadable', None)
        self._write_publications(publications)
        return {'task_id': task_id, 'scope': scope,
                'invalidated': list(invalidated), 'deactivated': deactivated,
                'completion_cleared': cleared, 'resets_values': resets,
                'tasks': document['tasks'],
                'publication_revision': revision}

    def _clear_completion(self, scope) -> list[str]:
        document = self.completion_document()
        recorded = document['locked']
        cleared = [step for step in scope if step in recorded]
        if not cleared:
            return []
        for step in cleared:
            del recorded[step]
        document.pop('unreadable', None)
        document['revision'] = int(document.get('revision') or 0) + 1
        _write_json_durably(self.completion_path, document)
        return cleared

    def document_texts(self) -> tuple:
        """The task-state and publication files as they are on disk."""
        texts = []
        for path in (self.path, self.publications_path):
            try:
                texts.append(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                texts.append(None)
        return texts[0], texts[1]

    def open_after_mesh_of(self, task_id: str) -> None:
        """DP-9026. The mesh in the case ends at *task_id*: no run locks a
        later step any more. What is done stays done, and what was finished
        with Proceed stays locked."""
        document = self.publications()
        later = self.descriptor.descendants(task_id)
        active = [record for step, record in document['publications'].items()
                  if step in later and isinstance(record, dict)
                  and record.get('active')]
        if not active:
            return
        for record in active:
            record['active'] = False
        document['revision'] = int(document.get('revision') or 0) + 1
        self._write_publications(document)

    def restore_documents(self, tasks_text, publications_text) -> None:
        """Put both files back byte for byte (undo and rollback)."""
        for path, text in ((self.path, tasks_text),
                           (self.publications_path, publications_text)):
            if text is None:
                unlink_retrying(path)                          # DP-8041
                continue
            _write_text_durably(path, text)


def step_documents(case_path) -> dict:
    """``{mesher: {'tasks', 'publications'}}``: the step states of a case, as
    they are on disk (DP-7958)."""
    found: dict = {}
    for path in sorted((Path(case_path) / 'foammesh' / 'workflow').glob(
            '*-tasks.json')):
        beside = path.with_name(
            path.name[:-len('-tasks.json')] + '-publications.json')
        found[path.name[:-len('-tasks.json')]] = {
            'tasks': path.read_text(encoding='utf-8'),
            'publications': (beside.read_text(encoding='utf-8')
                             if beside.is_file() else None)}
    return found


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _write_text_durably(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    _replace_retrying(temporary, path)


def _write_json_durably(path: Path, document: dict) -> None:
    _write_text_durably(path, json.dumps(document, indent=2, sort_keys=True) + '\n')


MESH_FILES = ('points', 'faces', 'owner', 'neighbour', 'boundary')


def mesh_identity(case_path):
    """A cheap identity of ``constant/polyMesh``: names, sizes and mtimes.

    Not a content hash: it names *which* mesh a publication was made on, so
    a later reader can tell it was replaced, without reading gigabytes.
    """
    import hashlib
    root = Path(case_path) / 'constant' / 'polyMesh'
    parts = []
    for name in MESH_FILES:
        for candidate in (root / name, root / f'{name}.gz'):
            try:
                stat = candidate.stat()
            except OSError:
                continue
            parts.append(f'{candidate.name}:{stat.st_size}:{stat.st_mtime_ns}')
    if not parts:
        return None
    return hashlib.sha1('|'.join(parts).encode('utf-8')).hexdigest()[:16]
