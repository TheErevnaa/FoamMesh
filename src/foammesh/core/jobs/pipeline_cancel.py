"""The one Cancel, for the parts of a Gmsh Run to end no job owns (DP-5743).

A Gmsh Run to end is one operation: prepare the geometry, write the job, run
Gmsh (a job), publish the mesh, check it (a job). Only the two jobs were
reachable from the footer's Cancel. MEASURED on the ef_save window walk
(2026-10-24): Cancel pressed while the mesh was being published answered
"Nothing was running, so nothing was stopped." and the run went on to finish.

A run holds a :class:`PipelineToken` for its case. Cancel sets it, and the run
checks it between its steps, up to the moment the new mesh replaces the case
mesh. From that moment the run is committing: a Cancel then can no longer
leave the case mesh as it was, so it is refused and says why.

DP-7519. The token is also what says that a run is active: from its start to
its end, between its programs as well (:func:`run_active`). Tokens nest: the
window holds one for everything a press of Run to end does, and the run
command it sends holds its own inside it, cancelled with it.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

_lock = threading.Lock()
#: The runs of each case, the outermost first.
_active: dict[str, list['PipelineToken']] = {}
_observers: list = []


class PipelineCancelled(Exception):
    """The user's Cancel reached a run between two of its steps."""


def _key(case_path) -> str:
    return str(Path(case_path).resolve()).lower()


class PipelineToken:
    """One running pipeline: cancelled, committing, or neither."""

    def __init__(self, case_path):
        self.case_path = Path(case_path)
        self.cancelled = False
        self.committing = False
        #: DP-8457. A Cancel came, in time to stop this run or not: whatever
        #: it was to be followed by is not started.
        self.stop_asked = False
        #: DP-7519. The case is being closed: the run ends without a box.
        self.quiet = False
        #: DP-8947. The run is past where it asks what to carry on from: what
        #: the case notes of a run that is going is this one's.
        self.notes = False

    def check(self) -> None:
        """Raise :class:`PipelineCancelled` if the user has cancelled."""
        if self.cancelled:
            raise PipelineCancelled('the run was cancelled before it finished')

    def commit(self) -> None:
        """The case mesh is about to change: no Cancel stops the run now.

        Raises :class:`PipelineCancelled` instead when a Cancel came first.
        """
        with _lock:
            if self.cancelled:
                raise PipelineCancelled(
                    'the run was cancelled before it finished')
            self.committing = True

    def settle(self) -> None:
        """The run has answered. What is left is showing it: a Cancel has
        nothing to stop, and an earlier one stops nothing after it."""
        with _lock:
            self.cancelled = False
            self.committing = True


def start(case_path) -> PipelineToken:
    token = PipelineToken(case_path)
    with _lock:
        held = _active.setdefault(_key(case_path), [])
        if held:
            # A run inside one that was cancelled does not start.
            token.cancelled = held[-1].cancelled
            token.quiet = held[-1].quiet
        held.append(token)
    _notify()
    return token


def finish(token: PipelineToken) -> None:
    with _lock:
        key = _key(token.case_path)
        held = _active.get(key, [])
        if token not in held:
            return
        held.remove(token)
        if not held:
            del _active[key]
    _notify()


def current(case_path) -> PipelineToken | None:
    with _lock:
        held = _active.get(_key(case_path))
        return held[-1] if held else None


def noting(case_path) -> bool:
    """DP-8947. Whether a run of this program writes where it could be
    carried on from. The run that is about to carry on does not yet."""
    with _lock:
        return any(token.notes for token in _active.get(_key(case_path), ()))


def run_active(jobs, case_path) -> bool:
    """DP-7519. Whether a program of the case runs, or a run that is between
    two of its programs."""
    if tuple(getattr(jobs, 'active_job_ids', ()) or ()):
        return True
    return case_path is not None and current(case_path) is not None


def subscribe(callback):
    """Hear every run begin and end; returns the undo."""
    _observers.append(callback)

    def forget():
        if callback in _observers:
            _observers.remove(callback)
    return forget


def _notify() -> None:
    for callback in tuple(_observers):
        try:
            callback()
        except Exception:       # noqa: BLE001 - a display never ends a run
            logger.exception('a run observer failed')


def set_quiet(case_path, quiet: bool) -> None:
    """Whether the runs of the case end without their boxes."""
    with _lock:
        for token in _active.get(_key(case_path), ()):
            token.quiet = quiet


def program_stopped(job, case_path) -> None:
    """DP-8458. A person who stops the program a run waits for has cancelled
    the run: its own Cancel, the task list and the job's id say the same."""
    from .job import JobStatus
    if job.status is JobStatus.CANCELLED:
        cancel_all(case_path)


def cancel_all(case_path) -> dict:
    """Cancel this case's pipeline: ``{'stopped': n, 'committing': n}``."""
    with _lock:
        held = _active.get(_key(case_path))
        if not held:
            return {'stopped': 0, 'committing': 0}
        for token in held:
            token.stop_asked = True
        if any(token.committing for token in held):
            return {'stopped': 0, 'committing': 1}
        for token in held:
            token.cancelled = True
        return {'stopped': 1, 'committing': 0}
