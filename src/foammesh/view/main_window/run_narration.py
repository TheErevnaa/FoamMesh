"""What a mesh run is doing, said without naming a processor directory.

Plan 31 CP-07 item 6, second half. Everything a user needed to answer "is this
running in parallel, on how many workers, where is the log, and what happened
when I cancelled it" was already in the run payload -- ``allocation`` carries
the rank count and the backend, every execution carries its ``log_path``, and
the cancel operation reports how many jobs it stopped. None of it reached the
screen. The status strip said ``Run snappy-2026-09-05 completed.`` whether the
run had used one worker or thirty-two, and a cancelled run said nothing at all
beyond the button greying out.

The only place the split was visible was on disk, as ``processor0/``,
``processor1/`` ... -- which is exactly the internal a user should not have to
learn to know whether their four cores were used.

These functions are deliberately free of Qt so the sentences can be tested as
sentences. They never invent a number: a payload that does not say how many
workers ran produces a sentence that does not claim one.
"""
from __future__ import annotations

from pathlib import Path

#: Backends that mean "more than this machine's own process". A run on one
#: rank is serial however it was launched, so the rank count decides first.
_DISTRIBUTED = frozenset({'openfoam-mpi', 'mpi', 'slurm'})


def worker_count(allocation) -> int:
    """How many workers a run had, or 0 when the payload does not say.

    Zero is not one. A run whose allocation never reached the payload is a
    run we cannot describe, and saying "1 worker" there would be a claim
    about the machine made up by the view.
    """
    if not isinstance(allocation, dict):
        return 0
    for key in ('effective_ranks', 'ranks', 'cpu_ranks'):
        value = allocation.get(key)
        if isinstance(value, bool):
            continue
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            return count
    return 0


def is_parallel(allocation) -> bool:
    """Whether this run really is split across workers."""
    return worker_count(allocation) > 1


def describe_workers(allocation) -> str:
    """The clause that says serial or parallel, and on how many workers.

    Empty when the payload does not say, so a caller can join it to a
    sentence without producing "on 0 workers".
    """
    count = worker_count(allocation)
    if count <= 0:
        return ''
    if count == 1:
        return 'on a single worker'
    backend = str((allocation or {}).get('backend_id') or '')
    where = ' across this machine' if backend in _DISTRIBUTED else ''
    return f'in parallel on {count} workers{where}'


def describe_start(allocation) -> str:
    """What to say while a run is under way."""
    clause = describe_workers(allocation)
    if not clause:
        return 'Meshing.'
    return f'Meshing {clause}.'


def newest_log(payload) -> str:
    """The log of the last execution that has one, as a plain path.

    The last one is the interesting one: a run that failed failed there, and
    a run that finished ended there. Executions without a log are skipped
    rather than reported as an empty path.
    """
    if not isinstance(payload, dict):
        return ''
    for execution in reversed(list(payload.get('executions') or ())):
        if not isinstance(execution, dict):
            continue
        log = str(execution.get('log_path') or '').strip()
        if log:
            return log
    log = str(payload.get('log') or '').strip()
    return log


def cell_limit_warnings(payload) -> list[str]:
    """The sentences saying snappyHexMesh stopped refining at a cell limit.

    DP-6483. A stage run carries one (``cell_limit_warning``), a whole run
    one per stage that met the limit (``cell_limit_warnings``).
    """
    payload = payload if isinstance(payload, dict) else {}
    found: list[str] = []
    for item in (payload.get('cell_limit_warning'),
                 *(payload.get('cell_limit_warnings') or ())):
        text = str(item or '').strip()
        if text and text not in found:
            found.append(text)
    return found


def region_warnings(payload) -> list[str]:
    """What the launch and the run said about the region points.

    DP-8077. A point that was moved, one inside a body, a mesh of a few
    cells: a stage run and a whole run carry them under the same key.
    """
    payload = payload if isinstance(payload, dict) else {}
    found: list[str] = []
    for item in payload.get('region_warnings') or ():
        text = str(item or '').strip()
        if text and text not in found and not _moved_seed(text):
            found.append(text)
    from foammesh.core.engine.surface_capabilities import interfaces_said_once
    return interfaces_said_once(found)


def _moved_seed(text: str) -> bool:
    """DP-9187. A seed that was on a face and is written off it: done, so
    there is nothing to warn a person of."""
    return 'seed lies on a face' in text and 'it is written' in text


def moved_seed_lines(payload) -> list[str]:
    """DP-9187. The Console lines of the seeds that were moved."""
    payload = payload if isinstance(payload, dict) else {}
    return [f'Regions: {str(item).strip()}' for item in
            dict.fromkeys(payload.get('region_warnings') or ())
            if _moved_seed(str(item))]


def refinement_notes(payload) -> list[str]:
    """DP-8118. The Console lines of what a run found unrefined. No warning:
    a wall may be left at the background cells on purpose. DP-8134: and of
    layer shares written as lengths."""
    payload = payload if isinstance(payload, dict) else {}
    return ([f'Refinement: {text}' for text in
             payload.get('refinement_notes') or () if str(text).strip()]
            + [f'Layers: {text}' for text in
               payload.get('layer_notes') or () if str(text).strip()])


def layer_warning_lines(payload) -> list[str]:
    """DP-8200. The Console lines of what a run says of the layers it grew.
    The box and the line of the run leave them to the mesh check, which judges
    the layers with the mesh."""
    payload = payload if isinstance(payload, dict) else {}
    return [f'Layers: {str(text).strip()}' for text in
            payload.get('layer_warnings') or () if str(text).strip()]


def missing_lines(payload) -> list[str]:
    """DP-8181, DP-8374. What was asked for and is not in the mesh of this
    run, first what makes it another mesh than the one asked for."""
    from foammesh.core.quality.asked_for import said_of_run

    return said_of_run(payload)


def show_run_verdict(window, payload) -> None:
    """DP-8374. The verdict on the mesh of a run that ended, on the strip and
    the Mesh quality tab.

    A Gmsh run answers with the verdict on its elements. Where the mesh was
    checked at its end, the verdict of the case is shown instead, as the
    Quality step shows it: a mesh without its inlet read Good here and Poor
    there.
    """
    payload = payload if isinstance(payload, dict) else {}
    verdict = payload.get('quality_verdict')
    show = getattr(window, 'showMeshVerdict', None)
    if not verdict or not callable(show):
        return
    check = payload.get('check_mesh')
    check = check if isinstance(check, dict) else {}
    refresh = getattr(window, 'refreshMeshVerdictSoon', None)
    if check.get('ran') and callable(refresh):
        refresh()
        if not getattr(window, '_outputTabSelectedByUser', True):
            window.showQualityReport()
        return
    # Plan 31 CP-05 item 4. It carries the run it is about, so accepting it
    # does not have to mesh again to find one.
    verdict = dict(verdict, run_id=str(payload.get('run_id') or ''))
    if check.get('asked_for'):
        from foammesh.core.gmsh.quality import gate_verdict_dict
        verdict = gate_verdict_dict(
            dict(verdict, asked_for=check['asked_for']))
    show(verdict)


def warning_lines(payload) -> list[str]:
    """The Console lines of a run's warnings, one for each, whole."""
    return ([f'Regions: {text}' for text in region_warnings(payload)]
            + [f'Refinement: {text}' for text in cell_limit_warnings(payload)])


def describe_result(payload, *, failed: bool = False) -> str:
    """One sentence for a run that has stopped, whichever way it stopped."""
    payload = payload if isinstance(payload, dict) else {}
    allocation = payload.get('allocation')
    clause = describe_workers(allocation)
    # DP-6494. The run id ("gmsh-1a2b...") is the case's internal name for
    # the run folder; the user never named it and the status line does not
    # show it. The Console and the run log still carry it.
    named = 'The run'
    if failed:
        node = str(payload.get('failed_node') or '').strip()
        at = f' at {node}' if node else ''
        tail = f', {clause}' if clause else ''
        return f'{named} failed{at}{tail}.'
    tail = f' {clause}' if clause else ''
    if warning_lines(payload):
        # DP-6483. The warning sentence is long; the status line says there
        # is one and the caller writes it, whole, to the Console.
        # DP-8077. So are the ones about the region points.
        return (f'{named} finished with a warning, having meshed{tail}. '
                'See the Console.')
    return f'{named} finished, having meshed{tail}.'


def describe_cancellation(payload, allocation=None) -> str:
    """What a cancelled run left behind, in the terms the user asked in.

    The plan's acceptance for a cancelled parallel run is that no worker of
    that job survives it and no partial reconstruction is accepted. Both are
    true of this product -- the job manager kills the process group, and the
    mesh state is published only after the last node succeeds -- but neither
    was ever said, so a user watching a parallel run stop had no way to know
    whether half a mesh had just been adopted as the case mesh.
    """
    payload = payload if isinstance(payload, dict) else {}
    stopped = payload.get('cancelled')
    try:
        stopped = int(stopped)
    except (TypeError, ValueError):
        stopped = 0
    clause = describe_workers(allocation)
    if payload.get('pipeline_committing'):
        # DP-5743: the new mesh is already replacing the case mesh.
        # DP-8457. Also when a copy of it, kept beside it, was stopped.
        return ('Too late to cancel: the new mesh is already replacing the '
                'case mesh, so the run finishes.')
    if stopped <= 0:
        return 'Nothing was running, so nothing was stopped.'
    what = 'job' if stopped == 1 else 'jobs'
    where = f' running {clause}' if clause else ''
    return (f'Cancelled: {stopped} {what}{where} stopped. '
            'The case mesh is unchanged — a run only becomes the case mesh '
            'when it finishes.')


def log_label(log: str) -> str:
    """The button text for a log, naming the file rather than the path."""
    name = Path(log).name if log else ''
    return f'Show log ({name})' if name else 'Show log'
