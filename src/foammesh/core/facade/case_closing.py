"""DP-7756. Closing a case in which something may still be running.

A case that was closed during a mesh run was let go at once. The run went on
with nobody left to watch or cancel it, wrote its mesh into the closed case,
and the next session on the case was refused as busy. The window asks there:
cancel the operation, or keep the case open. Here the caller says which:
without a word the case stays open and the refusal names what runs, and with
``cancel_run`` the run is stopped and waited for before the case is closed.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .errors import CaseNotFoundError, PreconditionFailedError

logger = logging.getLogger(__name__)

#: How long a command that is no mesh run (a changed setting) is waited for.
SHORT_WAIT_SECONDS = 2.0
#: How long a cancelled run may take to end, as in the window.
STOP_SECONDS = 60.0
#: How often a run that has started another program is cancelled again.
ASK_AGAIN_SECONDS = 2.0
_TICK = 0.05


def running(session) -> dict | None:
    """What runs in the case of *session*: ``{operation, job_ids}``."""
    from foammesh.core.jobs import pipeline_cancel
    if not (session.scheduler.busy
            or pipeline_cancel.run_active(session.jobs, session.case_path)):
        return None
    return {'operation': session.running_operation,
            'job_ids': list(session.jobs.active_job_ids)}


async def close_case(facade, case_id: str, *, save: bool = True,
                     cancel_run: bool = False) -> None:
    """Close the case once nothing runs in it any more."""
    session = facade.case(case_id)
    if not cancel_run:
        await _ended(facade, session, SHORT_WAIT_SECONDS, unless_a_run=True)
        found = running(session)
        if found is not None:
            what = found['operation'] or 'a case operation'
            raise PreconditionFailedError(
                f'{what} is still running, so the case was not closed. Wait '
                f'for it, cancel it, or close with cancel_run to stop it '
                f'first.', details={'error': 'run_active', **found})
    elif running(session) is not None:
        await _stop(facade, session)
    await facade.domain.checks_make_way(session)                # DP-8984
    if await asyncio.to_thread(_stop_checks, str(session.case_path)):
        await _ended(facade, session, SHORT_WAIT_SECONDS)
    _still_open(facade, session)
    facade.close_case(case_id, save=save)


async def close_all(facade, *, hurry=lambda: False) -> None:
    """DP-7759. Let every case go before the program that serves them ends.

    What runs is stopped. A project file whose work is saved leaves no working
    folder behind. Work that is not saved is neither saved nor discarded: it
    is kept, and the next open says so. With *hurry* true nothing more is
    waited for.
    """
    for session in list(facade._cases.values()):             # noqa: SLF001
        stopping = asyncio.ensure_future(_quiet(facade, session))
        while not stopping.done() and not hurry():
            await asyncio.wait((stopping,), timeout=0.1)
        if not stopping.done():
            stopping.cancel()
        await asyncio.gather(stopping, return_exceptions=True)
        if facade._cases.get(session.case_id) is session:    # noqa: SLF001
            let_go(facade, session)


async def _quiet(facade, session) -> None:
    try:
        if running(session) is not None:
            await _stop(facade, session)
        await facade.domain.checks_make_way(session)            # DP-8984
        await asyncio.to_thread(_stop_checks, str(session.case_path))
    except (CaseNotFoundError, PreconditionFailedError) as error:
        logger.warning('%s: %s', session.case_path, error)


def let_go(facade, session) -> None:
    """Close the case and keep what is not saved."""
    from foammesh.core.case import project_files
    file = project_files.session_for(session.case_path)
    unsaved = bool(session.autosave is not None and session.autosave.unsaved)
    where = session.case_path if file is None else file.path
    try:
        unsaved = unsaved or running(session) is not None or bool(
            file is not None and file.unsaved())
        facade.detach(session.case_id, save=False, close_file=False,
                      keep_unsaved=True)
        if file is not None:
            file.close(save=False, remove=not unsaved)
    except Exception:  # noqa: BLE001 - the other cases are closed all the same
        logger.exception('%s was not closed in order', where)
        return
    if unsaved:
        logger.warning('%s has unsaved work. It is kept: open it again with '
                       'leftover "recover" or "discard".', where)


def _still_open(facade, session) -> None:
    """Another client may have closed the case while this one waited."""
    if facade.case(session.case_id) is not session:
        raise CaseNotFoundError('the case was closed', details={
            'case_id': session.case_id})


async def _ended(facade, session, seconds: float, *,
                 unless_a_run: bool = False) -> bool:
    from foammesh.core.jobs import pipeline_cancel
    for _turn in range(int(seconds / _TICK)):
        _still_open(facade, session)
        if running(session) is None:
            return True
        if unless_a_run and pipeline_cancel.run_active(
                session.jobs, session.case_path):
            return False
        await asyncio.sleep(_TICK)
    return running(session) is None


async def _stop(facade, session) -> None:
    """Cancel what runs, let go what waits for it, and see it end."""
    from .commands import Actor, ActorKind, Command, CommandSource
    command = Command('job.cancel_active', session.case_id, {},
                      Actor('foammesh-close', ActorKind.SYSTEM),
                      CommandSource.SYSTEM)
    for _turn in range(int(STOP_SECONDS / ASK_AGAIN_SECONDS)):
        session.scheduler.drop_waiting(lambda: CaseNotFoundError(
            'the case was closed before this command began',
            details={'case_id': session.case_id}))
        if not session.jobs.has_cancelling_job:
            # A run past its last safe stop may have started one more program
            # (the check of the new mesh).
            await facade.execute(command)
        if await _ended(facade, session, ASK_AGAIN_SECONDS):
            await asyncio.sleep(_TICK)      # who waited for it is answered
            if running(session) is None:
                return
    raise PreconditionFailedError(
        'The run was cancelled and has not ended yet, so the case is still '
        'open. Close it again in a moment.',
        details={'error': 'run_active', **(running(session) or {})})


def _stop_checks(case_path: str) -> int:
    """The checks beside the command queue, which only read the case. Killing
    a worker takes a moment: not for the serving thread."""
    from foammesh.core.geometry import surface_work
    from foammesh.core.jobs import local_worker, session_actions
    surface_work.stop(case_path, SHORT_WAIT_SECONDS)         # DP-7973
    return (local_worker.cancel_all(case_path)
            + session_actions.cancel_all(Path(case_path)))
