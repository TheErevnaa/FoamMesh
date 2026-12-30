"""AF4 desktop facade client — the GUI's single write path.

The GUI is an in-process facade client (§9): view models query field IDs and
submit facade commands instead of touching ``ProjectState`` or ``Configurations``
directly. This client wraps the shared ``FoamMeshFacade`` already attached to
the desktop's live case session (``app._attachFacadeSession``), so GUI edits go
through the very same command dispatcher, revision domains, history, and event
stream as REST/CLI edits — no shadow state (§4.1).

Every GUI edit is submitted as a *local human GUI command*, the highest
authority in the supersession order (§4.6). This module imports no Qt.
"""
from __future__ import annotations

import asyncio
import re
import time
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import partial

from foammesh.core.facade import (
    Actor, ActorKind, CaseNotFoundError, Command, CommandSource,
    FIELD_REGISTRY, OperationResult)
from foammesh.core.project import Event
from foammesh.core.facade.errors import FacadeError
from foammesh.core.facade.field_adapters import read_value
from foammesh.support import lifecycle
from foammesh.support.late_answer import give
from foammesh.view import closed_case


def _holders_elsewhere(result, error) -> list[dict]:
    """D06-S1. The holders on other computers a refusal names, wherever the
    operation puts them: its details, its job, or the last job of a run."""
    from foammesh.core.jobs.case_lease import on_other_computers

    if error is not None:
        payload = getattr(error, 'details', None)
    elif getattr(result, 'status', '') == 'failed':
        payload = getattr(result, 'payload', None)
    else:
        return []
    payload = payload if isinstance(payload, dict) else {}
    found = [payload.get('holders')]
    jobs = [payload.get('job'), *(
        (item or {}).get('job') for item in
        (payload.get('executions') or ())[-1:] if isinstance(item, dict))]
    found += [(job.get('exit') or {}).get('holders') for job in jobs
              if isinstance(job, dict)]
    return next(filter(None, (
        on_other_computers(holders) for holders in found
        if isinstance(holders, (list, tuple)))), [])


class NoOpenCaseError(RuntimeError):
    """A facade command was requested with no case attached to the desktop."""

    #: DP-9031. Read by `late_answer.give`, which knows no view class.
    no_case_is_open = True


class DesktopFacadeClient:
    """Thin async client that GUI pages use in place of ``app.db``/``app.state``."""

    def __init__(self, facade, session_provider: Callable, *, actor_id: str = 'local-user'):
        self._facade = facade
        self._session_provider = session_provider
        self._actor = Actor(actor_id, ActorKind.HUMAN)
        #: Plan 35 CR6. Called (never awaited) for every write the window
        #: sends: the WSL health monitor probes on the next user action.
        self.on_action: Callable | None = None
        #: Plan 35 CR6. ``async (operation, result, offer) -> action | None``:
        #: asked when a meshing run fails in a way that may be retried
        #: (transport, out of memory). The window installs a prompt; without
        #: one nothing is ever retried.
        self.retry_prompt: Callable | None = None
        #: D06-S1. ``async (holders) -> bool``: asked when an operation was
        #: refused because another computer holds the case.
        self.takeover_prompt: Callable | None = None

    # -- identity ---------------------------------------------------------- #

    @property
    def facade(self):
        return self._facade

    def session(self):
        session = self._session_provider()
        if session is None:
            raise NoOpenCaseError('no case is open in the desktop session')
        return session

    @property
    def case_id(self) -> str:
        return self.session().case_id

    def has_case(self) -> bool:
        # DP-361. Asked through `session()` rather than the provider behind it,
        # so that anything substituting a session -- a test double, a wrapper
        # that lends one out -- is answered by the same call the guarded code
        # would have made. The two must never be able to disagree.
        try:
            self.session()
        except NoOpenCaseError:
            return False
        return True

    @property
    def case_path(self):
        return self.session().case_path

    @property
    def storage_path(self):
        return self.session().storage_path

    @property
    def case_root(self):
        path = self.case_path
        return path if (path / 'constant').is_dir() else path / 'case'

    def geometry_refusal(self, operation: str) -> str:
        """DP-8656. Why *operation* would be refused on the geometry because
        its page is locked, in the operation's own words; '' when it is not.

        For a command that asks something first. The operation is asked again
        when it runs, so what cannot be told here is left to it."""
        from foammesh.core.facade.domain_operations import TaskLockedError
        from foammesh.core.facade.facade import refuse_locked_items
        try:
            refuse_locked_items(self.session(), 'geometry',
                                operation=operation)
        except TaskLockedError as error:
            return str(error)
        except (NoOpenCaseError, OSError, ValueError):
            return ''
        return ''

    def removal_refusal(self, collection_id: str, keys) -> str:
        """DP-9081. The sentence a locked step would refuse the removal of
        these rows with, or ''. Asked before "Remove?" is: the question was
        answered Yes and then nothing was removed. The removal is tried on a
        working copy, which is dropped."""
        from foammesh.core.facade.domain_operations import TaskLockedError
        from foammesh.core.facade.facade import refuse_locked_edit

        from .workflow_controls.lock_refusal import (
            finished_only, locked_sentence, locked_titles)
        try:
            session = self.session()
            adapter = self._facade.entities[collection_id]
            data = session.state.checkout()
            for key in keys:
                data.removeElement(adapter.storage_path, str(key))
            refuse_locked_edit(session, data)
        except TaskLockedError as error:
            titles = locked_titles(error)
            if titles is None:
                return str(error)
            return locked_sentence(titles, finished_only(error))
        except (NoOpenCaseError, AttributeError, KeyError, LookupError,
                OSError, ValueError):
            return ''                   # the operation is asked again anyway
        return ''

    # -- commands ---------------------------------------------------------- #

    def _is_query(self, operation: str) -> bool:
        kind_of = getattr(self._facade, 'operation_kind', None)
        try:
            kind = kind_of(operation) if kind_of is not None else None
        except Exception:                                    # noqa: BLE001
            return False
        return getattr(kind, 'value', str(kind)) == 'query'

    def _command(self, operation: str, parameters: dict, *, scope: str = 'case',
                 expected_revision: int | None = None) -> Command:
        # Only application-scoped settings commands omit the case id; case and
        # presentation commands both target the attached desktop case session.
        case_id = '' if scope == 'application' else self.case_id
        # DP-551. Every GUI command is built here, so this is the one place
        # that knows what the window last asked for when a process dies.
        # Reads are left out: a page repaint asks dozens of them, and what a
        # post-mortem needs is the last thing the user set in motion.
        if not self._is_query(operation):
            lifecycle.note_operation(operation)
            if self.on_action is not None:
                try:
                    self.on_action()
                except Exception:                            # noqa: BLE001
                    pass
        return Command(operation, case_id, parameters, self._actor, CommandSource.GUI,
                       scope=scope, expected_revision=expected_revision)

    # DP-6973. Every command built above is executed through one of these two,
    # which tell the lifecycle record the operation is running until it
    # answers. A session that dies then names only an unfinished operation
    # (the banner said "during workflow.run_pipeline" for a run long done).

    def _running_token(self, command: Command):
        operation = getattr(command, 'operation', None)
        if not operation or self._is_query(operation):
            return None
        return lifecycle.begin_running(operation)

    async def _execute(self, command: Command) -> OperationResult:
        if getattr(command, 'operation', '') in ('history.undo',
                                                 'history.redo'):
            await _steps_written(self)
        token = self._running_token(command)
        of_case = getattr(command, 'scope', 'case') == 'case'
        asked = self._session_provider() if of_case else None
        try:
            # DP-8104. What was begun in a case that is closed by now writes
            # nothing into the next one.
            if (of_case and closed_case.left()
                    and not self._is_query(command.operation)):
                raise CaseNotFoundError('the case this was asked for was '
                                        'closed')
            return await self._facade.execute(command)
        finally:
            lifecycle.end_running(token)
            if asked is not None and await closed_case.was_closed(
                    asked, self._session_provider):
                closed_case.note()

    def moving(self):
        """The block in which the open case is opened again at its new place
        (Save case as): what was begun in it goes on there (DP-8104)."""
        return closed_case.moving(self._session_provider)

    def _execute_sync(self, command: Command) -> OperationResult:
        token = self._running_token(command)
        try:
            return self._facade.execute_sync(command)
        finally:
            lifecycle.end_running(token)

    async def apply_fields(self, patch: dict, *, expected_revision: int | None = None
                           ) -> OperationResult:
        """Submit a batch configuration edit as one human GUI command."""
        command = self._command('configuration.patch', {'patch': patch},
                                 expected_revision=expected_revision)
        return await self._execute(command)

    async def dry_run(self, patch: dict) -> OperationResult:
        return await self._execute(self._command('configuration.dry_run', {'patch': patch}))

    def checkout(self, path: str = ''):
        """Return an editable working copy of the case configuration.

        This is a detached copy (a read); it becomes a state change only when
        handed back to :meth:`commit_working_copy`, which commits it through the
        facade command dispatcher.
        """
        return self.session().state.checkout(path)

    def view(self, path: str = ''):
        """Return a read-only look at the case configuration, copying nothing.

        Plan 50 IP11 (DP-6341). :meth:`checkout` deep-copies the document
        twice; a read that never writes takes this instead. Every write
        through it raises ``ReadOnlyViewError``. It is a live read: use it
        within one synchronous stretch, never across an ``await``.
        """
        return self.session().state.view(path)

    async def commit_working_copy(self, working_copy, *, action: str,
                                  reason: str | None = None, target: str | None = None,
                                  since: int | None = None) -> OperationResult:
        """Commit an edited working copy (from :meth:`checkout`) via the facade.

        With *since*, a :meth:`history_mark`, this commit and the steps taken
        after the mark are one step of the history (DP-7864).
        """
        from foammesh.db import file_db
        # DP-8505. The journal holds the text of every new surface, and it is
        # written on this thread: 2.8 s for a part of 906 faces.
        new = file_db.shapesToWrite(
            (getattr(working_copy, '_files', None) or {}).get('geometry', {})
            .values())
        if new:
            await asyncio.to_thread(
                lambda: [file_db.shapeText(surface) for surface in new])
        parameters = {'working_copy': working_copy, 'action': action,
                      'reason': reason, 'target': target}
        if since is not None:
            parameters['since'] = since
        return await self._execute(self._command(
            'configuration.commit_working_copy', parameters))

    def fold_history(self, transactions, label: str, task_id: str = '') -> tuple:
        """Make the last steps, if these are theirs, one step (DP-8333)."""
        session = self.session()
        folded = session.state.fold_own(transactions, label, task_id)
        if folded:
            # The menu may have read the name of the last write by now.
            session.state.bus.publish(Event.PROJECT_UNSAVED)
        return folded

    def history_mark(self) -> int:
        """Where the undo history stands now."""
        return self.session().state.history_mark()

    async def cancel_active_job(self) -> OperationResult | None:
        """Cancel the newest tracked case job through the semantic cancel path."""
        active = self.session().jobs.active_job_ids
        if not active:
            return None
        return await self.run('job.cancel', {'job_id': active[-1]})

    async def cancel_all_jobs(self) -> None:
        """Stop the run of this case, between two of its programs as well."""
        await self.cancel_active_jobs()

    def history_status(self) -> dict:
        state = self.session().state
        undo, redo = state.can_undo(), state.can_redo()
        return {
            'can_undo': undo, 'can_redo': redo,
            # A step that cannot be taken is not offered by its name.
            'undo_label': state.undo_label() if undo else '',
            'redo_label': state.redo_label() if redo else '',
            'undo_reason': state.history.away_reason('undo'),
            'redo_reason': state.history.away_reason('redo'),
        }

    def steps_after(self, when: float) -> list[str]:
        """What the steps taken after the time *when* are called."""
        return self.session().state.history.labels_after(when)

    async def presentation(self, operation: str, parameters: dict | None = None) -> OperationResult:
        return await self._execute(
            self._command(operation, parameters or {}, scope='presentation'))

    async def undo(self) -> OperationResult:
        return await self._execute(self._command('history.undo', {}))

    async def redo(self) -> OperationResult:
        return await self._execute(self._command('history.redo', {}))

    # -- synchronous path for Qt sync slots (dialog accept) ----------------- #

    def commit_working_copy_sync(self, working_copy, *, action: str,
                                 reason: str | None = None, target: str | None = None
                                 ) -> OperationResult:
        """Commit a working copy from a slot whose *return* is the decision.

        C31-12 left exactly one caller: ``QDialog.accept``. A dialog closes
        itself by returning from ``accept()``, and it must stay open when the
        commit is refused, so the answer has to be in hand before the method
        returns. Everything else that committed a working copy now schedules
        the write through :func:`submit`.

        ``undo_sync``/``redo_sync`` used to live beside this and are gone:
        Undo and Redo are ordinary scheduled writes now, so nothing was left
        that had to skip the queue to record a history move.
        """
        return self._execute_sync(self._command(
            'configuration.commit_working_copy',
            {'working_copy': working_copy, 'action': action,
             'reason': reason, 'target': target}))

    def run_sync(self, operation: str, parameters: dict | None = None) -> OperationResult:
        """Submit a registered *write* from a synchronous Qt slot.

        Reads belong on :meth:`query`: this path looks at the files of the
        case before and after the write (``case_files``), and a read has
        nothing to look for.
        """
        return self._execute_sync(self._command(operation, parameters or {}))

    def query(self, operation: str, parameters: dict | None = None) -> OperationResult:
        """Read through the facade from a synchronous Qt slot (Plan 30 WP-08).

        Only an operation the registry calls a *query* is allowed here, and
        the registry decides that from what the operation declares rather than
        from a list someone has to remember to update (F-09). A write reaching
        the GUI's synchronous path skips the serialized command queue, so
        refusing one here is the point of the method, not a formality.

        The files of the case are not looked at, because a query writes none.
        """
        kind = self._facade.operation_kind(operation)
        if getattr(kind, 'value', str(kind)) != 'query':
            raise RuntimeError(
                f'{operation} is a {getattr(kind, "value", kind)}, not a query: '
                'use run_sync() or the asynchronous run().')
        return self._execute_sync(self._command(operation, parameters or {}))

    async def query_async(self, operation: str,
                          parameters: dict | None = None) -> OperationResult:
        """A read whose handler awaits -- a check run in a worker (Plan 35 CR2).

        Same rule as :meth:`query`: only a query. It is awaited on the loop,
        so the window keeps drawing while the worker measures.
        """
        kind = self._facade.operation_kind(operation)
        if getattr(kind, 'value', str(kind)) != 'query':
            raise RuntimeError(
                f'{operation} is a {getattr(kind, "value", kind)}, not a query: '
                'use the asynchronous run().')
        return await self._execute(
            self._command(operation, parameters or {}))

    def region_answers_ready(self, name: str = 'seeds') -> bool:
        """Whether :meth:`query` answers this now: where the region points
        are ('seeds'), or a point for a new one ('suggest'). When not, a
        large geometry is to be measured, and :meth:`query_async` waits for
        it with the window free (DP-8091)."""
        from foammesh.core.facade import region_answers

        return region_answers.ready(self._facade.case(self.case_id), name)

    async def cancel_active_jobs(self) -> OperationResult:
        """Stop whatever this case is running, from any progress surface.

        The surfaces that show progress do not know a job id -- the run they
        are showing was started as one facade command -- so Cancel asks the
        facade to stop the case's jobs rather than one named job (F-09).
        """
        return await self._execute(
            self._command('job.cancel_active', {}))

    async def run(self, operation: str, parameters: dict | None = None) -> OperationResult:
        """Submit a registered operation that may have an async handler.

        ``mesh.engine.probe``/``self_test``/``select``
        are async facade handlers; routing them through :meth:`run_sync`
        raises ``RuntimeError`` by design.
        """
        result = await self._execute_or_take_over(operation, parameters or {})
        return await self._offer_retry(operation, parameters or {}, result)

    async def _execute_or_take_over(self, operation: str, parameters: dict
                                    ) -> OperationResult:
        """D06-S1. An operation refused because another computer holds the
        case is asked about once, and run again when the case is taken over.
        """
        result = error = None
        try:
            result = await self._execute(self._command(operation, parameters))
        except FacadeError as refusal:
            error = refusal
        holders = (_holders_elsewhere(result, error)
                   if self.takeover_prompt is not None else ())
        if holders and await self.takeover_prompt(holders):
            await self._execute(self._command('case.take_over', {}))
            return await self._execute(self._command(operation, parameters))
        if error is not None:
            raise error
        return result

    async def write_down(self, patch: dict) -> OperationResult:
        """DP-8657. A run writes the cores it takes into the case: a change
        of the settings that nobody made, so no step of the history."""
        command = self._command('configuration.patch', {'patch': patch})
        return await self._execute(replace(
            command, actor=Actor('foammesh-run', ActorKind.SYSTEM),
            source=CommandSource.SYSTEM))

    #: The runs a failure may offer [Retry] for (Plan 35 CR6).
    RETRYABLE_OPERATIONS = frozenset({
        'workflow.run_stage', 'workflow.run_pipeline', 'mesh.gmsh.run'})

    async def _offer_retry(self, operation: str, parameters: dict,
                           result: OperationResult) -> OperationResult:
        """Plan 35 CR6. Ask once whether a retryable failure is run again.

        The failed attempt's snapshot is already restored by the executor, so
        the retry starts where the failed one did. The retry carries
        ``retry_attempt`` and so offers nothing itself: a run is retried at
        most once. Whatever the user chose, the result returned is the last
        attempt's, and the usual failure reporting reads it.
        """
        prompt = self.retry_prompt
        if prompt is None or operation not in self.RETRYABLE_OPERATIONS:
            return result
        if getattr(result, 'status', '') != 'failed':
            return result
        offer = (getattr(result, 'payload', None) or {}).get('retry')
        if not isinstance(offer, dict) or not offer.get('actions'):
            return result
        from foammesh.core.jobs.retry import retry_parameters
        try:
            action = await prompt(operation, result, offer)
        except Exception:                                   # noqa: BLE001
            return result
        if not action:
            return result
        retried = retry_parameters(parameters, action, offer)
        return await self._execute(self._command(operation, retried))

    # -- queries ----------------------------------------------------------- #

    def snapshot(self) -> dict:
        return self._facade.snapshot(self.case_id)

    def configuration(self) -> dict:
        return self.session().configuration()

    def gmsh_page_options(self) -> tuple:
        """``({option: value}, why not)`` of the Gmsh page controls."""
        from foammesh.core.gmsh import next_run_options
        return next_run_options.read(self.session())

    def descriptor(self, field_id: str):
        return FIELD_REGISTRY.get(field_id)

    def field_value(self, field_id: str):
        return self.field_values((field_id,))[field_id]

    def field_values(self, field_ids) -> dict:
        """Plan 50 (DP-6341). Each value is read through the read-only view;
        building the whole configuration took 5 s on the GUI thread after a
        500-surface import (a 1 MB document dumped and parsed) to read a
        page's few fields. A path the view cannot answer with one value
        falls back to the configuration, as before."""
        values, missed = {}, []
        try:
            view = self.view()
        except Exception:                                   # noqa: BLE001
            view = None
        for field_id in field_ids:
            path = FIELD_REGISTRY.get(field_id).storage_path
            try:
                value = view.getValue(path)
            except Exception:                               # noqa: BLE001
                missed.append(field_id)
                continue
            if isinstance(value, (dict, list)):
                missed.append(field_id)
                continue
            values[field_id] = value
        if missed:
            configuration = self.configuration()
            for field_id in missed:
                values[field_id] = read_value(
                    configuration, FIELD_REGISTRY.get(field_id).storage_path)
        return {field_id: values[field_id] for field_id in field_ids}

    def locked_fields(self, field_ids) -> dict:
        """DP-8959. ``{field id: step}`` of those a locked step holds."""
        from foammesh.core.facade.facade import locked_fields
        return locked_fields(self.session(), field_ids)

    def revisions(self) -> dict:
        return self.session().revisions.to_dict()

    # -- dirty-form claims + events ---------------------------------------- #

    def claim(self, field_ids):
        """Claim fields for the local human. External actors editing them get a
        conflict; the human's own subsequent apply (same actor) is allowed.
        Returns a lease whose ``claim_id`` releases exactly this claim."""
        return self.session().field_claims.claim(field_ids, actor_id=self._actor.id)

    def release(self, claim_id: str | None = None):
        if claim_id is not None:
            self.session().field_claims.release(claim_id)
        else:
            self.session().field_claims.release(actor_id=self._actor.id)

    def subscribe(self, event, callback):
        """Subscribe a view to facade/project events for external-refresh UX."""
        return self.session().state.bus.subscribe(event, callback)


def query(client, operation: str, parameters: dict | None = None) -> OperationResult:
    """Read through whatever facade client a page was handed.

    Pages take their client by injection and the tests hand them doubles, so
    this prefers :meth:`DesktopFacadeClient.query` and falls back to the older
    ``run_sync`` when the object it is given has never heard of it. One place
    knows about the fallback; the pages just read.
    """
    reader = getattr(client, 'query', None)
    if reader is None:
        return client.run_sync(operation, parameters or {})
    return reader(operation, parameters or {})


def shows_undone(client) -> bool:
    """DP-8254. Whether the case stands where an Undo or a Redo put it.

    A page that is drawn then writes nothing of its own: the write would be a
    new step on top, so that Undo came back to it for ever, and Redo would be
    gone. The next change to the case ends this.
    """
    try:
        return bool(client.session().state.history.moved)
    except Exception:  # noqa: BLE001 - no case open, or no history to ask
        return False


def keeps_still(client) -> bool:
    """DP-8999. Whether the program makes no proposal of its own now: the
    case stands where an Undo, a Redo or a Restore put it."""
    if shows_undone(client):
        return True
    try:
        return bool(client.session().state.history.restored)
    except Exception:  # noqa: BLE001 - no case open, or no history to ask
        return False


def patch_refusal(client, patch: dict) -> str:
    """DP-7925. Why ``configuration.patch`` would refuse *patch* now; ''.

    For a press that says at once what it wrote: the write itself answers
    only later, and the button said "Wrote ..." of one a lock refused.
    """
    from foammesh.core.facade.errors import FacadeError
    try:
        query(client, 'configuration.dry_run', {'patch': patch})
    except FacadeError as error:
        return str(error)
    except Exception:                                        # noqa: BLE001
        return ''           # no way to ask: the write answers for itself
    return ''


async def query_async(client, operation: str,
                      parameters: dict | None = None) -> OperationResult:
    """:func:`query` for a read that runs in a worker (Plan 35 CR2).

    A client with ``query_async`` awaits it on the loop; a test double that
    only answers synchronously is called in a thread, as the caller did
    before.
    """
    import asyncio

    reader = getattr(client, 'query_async', None)
    if reader is not None:
        return await reader(operation, parameters or {})
    return await asyncio.to_thread(query, client, operation, parameters)


class FailedResult:
    """A facade refusal shaped like an ``OperationResult`` (C31-12).

    Facade errors arrive as exceptions. A continuation that runs after a
    scheduled write must be handed *something*, and handing it the exception
    would make every caller write the same two branches, so a refusal is
    normalized into the three attributes a result already carries.
    """

    def __init__(self, error):
        self.status = 'failed'
        self.message = str(error)
        self.payload = dict(getattr(error, 'details', None) or {})
        self.error = error


class OneStep:
    """What one press writes, however many writes it takes: one step of Undo.

    DP-8333. A group is stored, then its faces are bound to it, then the
    task is marked as edited: each was a step of the history. Every
    :func:`submit` sent while the step is open, or from the answer to one of
    it, belongs to it. It ends with the last answer.
    """

    def __init__(self, client, label: str):
        self._client, self._label = client, label
        self._transactions, self._task, self._waiting = set(), '', 1
        _OPEN_STEPS.add(self)

    @property
    def open(self) -> bool:
        return self._waiting > 0

    def of(self, client) -> bool:
        return self._client is client or getattr(
            self._client, 'facade', self) is getattr(client, 'facade', None)

    def sent(self) -> None:
        self._waiting += 1

    def done(self) -> None:
        self._waiting -= 1
        if not self.open:
            _OPEN_STEPS.discard(self)

    def cancelled(self, task) -> None:
        if task.cancelled():
            self.done()

    def answered(self, operation: str, parameters, then, result) -> None:
        try:
            self.took(operation, parameters or {}, result)
            if then is not None:
                then(result)
        finally:
            self.done()

    def took(self, operation: str, parameters: dict, result) -> None:
        """*result* is the answer to a write of this step."""
        if getattr(result, 'status', '') != 'accepted':
            return
        payload = getattr(result, 'payload', None)
        written = payload.get('transaction_id') if isinstance(
            payload, dict) else None
        if operation == 'mesh.workflow.task_transition':
            self._task = str(parameters.get('task_id') or '')
        elif written:
            self._transactions.add(written)
        else:
            return
        fold = getattr(self._client, 'fold_history', None)
        if fold is not None and self._transactions:
            try:
                self._transactions.update(
                    fold(self._transactions, self._label, self._task))
            except NoOpenCaseError:
                pass                        # the case was closed meanwhile


_STEP: ContextVar = ContextVar('foammesh_one_step', default=None)

#: DP-8422. The steps whose writes are not all answered.
_OPEN_STEPS: weakref.WeakSet = weakref.WeakSet()
#: Seconds an Undo waits for them at the most.
STEP_WAIT = 60.0


async def _steps_written(client) -> None:
    """Wait until each press made before now is written whole (DP-8422).

    OK of a group on a part of 210 faces takes seconds. An Undo in that time
    took the row away, the faces then came in as a step of their own, and Redo
    was gone.
    """
    own = _STEP.get()
    under_way = [step for step in list(_OPEN_STEPS)
                 if step is not own and step.of(client)]
    until = time.monotonic() + STEP_WAIT
    while (any(step.open for step in under_way)
           and time.monotonic() < until):
        await asyncio.sleep(0.02)


@contextmanager
def one_step(client, label: str):
    """What is submitted in here, and from its answers, is one step."""
    outer = _STEP.get()
    if outer is not None and outer.open:
        yield outer
        return
    step = OneStep(client, label)
    token = _STEP.set(step)
    try:
        yield step
    finally:
        _STEP.reset(token)
        step.done()


@contextmanager
def in_open_step(client):
    """What is submitted in here is part of the step that is being written
    for *client*, if there is one (DP-8429)."""
    step = _STEP.get() or next((
        step for step in _OPEN_STEPS if step.open and step.of(client)), None)
    token = _STEP.set(step)
    try:
        yield step
    finally:
        _STEP.reset(token)


def one_press(client, operation: str):
    """The row of a table that *operation* writes, what is bound to it and
    the mark on its step: one step, called by what was done to the row."""
    from foammesh.core.facade.facade import row_action
    collection, _, verb = operation.rpartition('.')
    return one_step(client, row_action(
        'edit' if verb == 'patch' else verb, collection))


def one_edit(client, page: str):
    """DP-8432. The settings a person stores on *page* and the mark on its
    step are one step, called by the setting, or by how many of which page."""
    def said(label: str) -> str:
        return f'{label} of {page}' if page and re.fullmatch(
            r'edit \d+ settings', label) else label
    return one_step(client, said)


def submit(client, operation: str, parameters: dict | None = None, *,
           then=None, on_error=None):
    """Send a facade *write* from a synchronous Qt slot without freezing it.

    C31-12. The GUI made its writes with :meth:`DesktopFacadeClient.run_sync`,
    which runs the handler on the Qt thread and then walks the case directory
    to re-baseline the external-change fingerprint. Everything the window is
    doing -- a progress dialog, the viewport, the Cancel button of a meshing
    run already in flight -- stops for the whole of it.

    Most of those calls sit in slots that cannot become ``async``: they are
    reached from ``clicked``, from a page's ``refresh()``, or from a navigation
    callback whose return value is used. So the write is *scheduled* on the
    running loop instead, and whatever used to follow it is passed as ``then``
    and runs when the write is done -- the same order, off the GUI thread.

    Returns the ``asyncio.Task`` when the write was scheduled, and ``None``
    when it already ran synchronously. It runs synchronously in exactly two
    cases, both of which have no loop to schedule onto:

    * the client is a test double that implements only ``run_sync``;
    * no event loop is running (bare page construction, early startup).

    ``then(result)`` receives the ``OperationResult``, or a :class:`FailedResult`
    when the facade refused and no ``on_error`` was given. ``on_error(error)``,
    when given, receives the exception instead.
    """
    import asyncio

    step = _STEP.get()
    if step is not None and not step.open:
        step = None
    if step is not None:
        step.sent()
        then = partial(step.answered, operation, parameters, then)
        if on_error is not None:
            on_error = partial(step.answered, operation, parameters, on_error)

    def failed(error):
        if on_error is not None:
            on_error(error)
        elif then is not None:
            then(FailedResult(error))

    def run_blocking():
        # The one remaining synchronous write in the view layer. It is reached
        # only with no loop to schedule onto, where "blocking the GUI thread"
        # is not a thing that can happen.
        blocking = getattr(client, 'run_sync', None)
        if blocking is None:
            # Raised, not swallowed: a client that can neither schedule nor
            # run a write has dropped it, and a dropped write that reports
            # "refused" reads to the caller like a facade decision.
            raise AttributeError(
                f'{type(client).__name__} offers neither run() nor run_sync(),'
                f' so {operation} cannot be submitted')
        try:
            result = blocking(operation, parameters or {})
        except Exception as error:                           # noqa: BLE001
            failed(error)
            return None
        if then is not None:
            then(result)
        return None

    runner = getattr(client, 'run', None)
    if runner is None:
        return run_blocking()

    async def call():
        # DP-34, MEASURED. The outcome is handed back through `call_soon`
        # rather than called from here, and the distance matters more than it
        # looks. `then` is view code: on a refusal it opens a modal warning,
        # and a modal dialog runs a nested Qt event loop. Called from inside
        # this coroutine, that nested loop asks the running loop to step other
        # tasks while *this* task is still on the stack, and Python refuses --
        # "Cannot enter into task <foammesh-command-scheduler> ... while
        # another task is being executed". The step it refused was the command
        # scheduler's, which then never ran again: every subsequent write in
        # that session waited forever on a future nothing would set, with the
        # window still answering and no error anywhere. Seen in the `t3`
        # campaign leg, which stalled for 78 minutes after one refused edit.
        #
        # A `call_soon` callback runs from the loop with no task current, so
        # the same dialog can spin the same nested loop harmlessly. The order
        # callers depend on is unchanged -- one loop iteration later, still
        # after the write, still before anything queued behind it.
        loop = asyncio.get_running_loop()
        try:
            result = await runner(operation, parameters or {})
        except Exception as error:                           # noqa: BLE001
            if on_error is not None:                         # DP-8081
                loop.call_soon(give, on_error, error)
            elif then is not None:
                loop.call_soon(give, then, FailedResult(error))
            return
        if then is not None:
            loop.call_soon(give, then, result)

    # DP-79, MEASURED. This asked `ensure_future` to raise `RuntimeError` and
    # took that as "no loop". It does not: on Python 3.11
    # `asyncio.get_event_loop()` still *creates* a loop for the main thread on
    # demand, so `ensure_future` happily returned a pending Task attached to a
    # loop that was never going to run, and the write -- with everything the
    # caller passed as `then` -- was dropped in silence. A page refreshed
    # before the qasync loop starts drew nothing and reported nothing: the
    # readiness table measured 0 rows with an empty banner, which is neither
    # the report nor the refusal. The running loop is what decides, so ask for
    # it by name.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return run_blocking()
    task = loop.create_task(call())
    if step is not None:
        task.add_done_callback(step.cancelled)
    return task
