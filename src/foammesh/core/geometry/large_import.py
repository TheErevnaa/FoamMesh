"""A large STL or CAD file is read, checked and stored in a process of its own (DP-7973).

VTK keeps every thread of its process waiting while it runs, so a worker
thread did not help: MEASURED with two million triangles, the window did not
answer for up to 11.4 s, about thirty times in one import. The worker process
(``foammesh.workers.surface_import``) runs the import there is and makes the
surfaces the window shows of it; those come back as plain arrays.

The same holds for grading a surface that is stored (:func:`diagnosed`), and
for comparing the bodies of a case with each other (:func:`overlapping`).

A file that is not large, and one whose worker could not be started or died,
is imported in this process, as before.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

OPERATION = 'geometry.import_surface'
ASSESS = 'geometry.assess_surface'
COMPARE = 'geometry.overlapping_pairs'
#: About 200,000 triangles in a binary file: below it the longest wait is
#: under half a second.
LARGE_BYTES = 10 << 20
#: DP-8505. The same for a CAD file, which has hundreds of faces when it is
#: this large (906 in 3.6 MB). OpenCASCADE reads it in a process of its own
#: at any size, but the checks, the making of each surface and its text were
#: done here: MEASURED, the window stood still for 0.4 to 2.8 s twelve times.
LARGE_CAD_BYTES = 1 << 20
#: How many imports are kept until the window has shown them.
_KEPT = 1
_ready: dict = {}

_RAISES = {'FileNotFoundError': FileNotFoundError, 'OSError': OSError,
           'PermissionError': PermissionError, 'RuntimeError': RuntimeError}


def import_file(case_path, source, *, budget, unit=None, tessellation=None
                ) -> dict:
    """The entry of *source*, imported into the case's store."""
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.store import name_surfaces

    def here() -> dict:
        return GeometryArtifactStore(case_path).import_file(
            source, budget=budget, unit=unit, tessellation=tessellation)

    source = Path(source)
    from .cad import CAD_SUFFIXES

    suffix = source.suffix.lower()
    try:
        large = (suffix == '.stl' or suffix in CAD_SUFFIXES) \
            and source.stat().st_size >= (
                LARGE_BYTES if suffix == '.stl' else LARGE_CAD_BYTES)
    except OSError:
        large = False
    if not large:
        return here()
    entry = _elsewhere(case_path, source, budget, unit, tessellation)
    if entry is None:
        return here()
    name_surfaces(case_path)        # DP-8217. This process knows no hash yet.
    return entry


def diagnosed(case_path, entry, target_cell_size, engine) -> dict | None:
    """The diagnostics of an entry whose surface is large. None when it is
    not, and when they are to be made in this process."""
    from foammesh.core.jobs import local_worker

    from . import surface_work

    try:
        large = Path(entry['artifact']).stat().st_size >= LARGE_BYTES
    except OSError:
        large = False
    if not large or os.environ.get('FOAMMESH_WORKER'):
        return None
    outcome = local_worker.run_worker_sync(
        ASSESS, {'parameters': {
            'case': str(case_path), 'geometry_id': entry['geometry_id'],
            'target_cell_size': target_cell_size, 'engine': engine}},
        group=str(case_path), cancelled=surface_work.asked())
    if outcome.ok:
        return outcome.payload['diagnostics']
    if outcome.status == local_worker.CANCELLED:
        raise surface_work.SurfaceWorkStopped(
            'the work was cancelled before it was done')
    logger.warning('%s is checked in the window: %s', entry.get('name'),
                   outcome.message)
    return None


def overlapping(artifacts: dict) -> tuple[list, list, list]:
    """``(ids read, pairs that overlap, pairs that could not be compared)`` of
    the bodies in ``{id: file}``.

    DP-8384. A small body beside one of a million triangles: both were read
    in this process, and the window stood still for 3.7 to 4.5 s.
    """
    from foammesh.core.jobs import local_worker

    from . import surface_work

    size = 0
    for artifact in artifacts.values():
        with contextlib.suppress(OSError):
            size += Path(artifact).stat().st_size
    if size < LARGE_BYTES or os.environ.get('FOAMMESH_WORKER'):
        return overlapping_here(artifacts)
    outcome = local_worker.run_worker_sync(
        COMPARE, {'parameters': {'artifacts': {
            identity: str(Path(artifact).absolute())
            for identity, artifact in artifacts.items()}}},
        group='overlap:' + ':'.join(sorted(artifacts)),
        cancelled=surface_work.asked())
    if outcome.ok:
        return (list(outcome.payload['read']),
                [tuple(pair) for pair in outcome.payload['pairs']],
                [tuple(pair) for pair in outcome.payload['unchecked']])
    if outcome.status == local_worker.CANCELLED:
        raise surface_work.SurfaceWorkStopped(
            'the work was cancelled before it was done')
    logger.warning('the bodies are compared in the window: %s',
                   outcome.message)
    return overlapping_here(artifacts)


def overlapping_here(artifacts: dict) -> tuple[list, list, list]:
    """The same, in this process."""
    from .body_overlap import overlapping_pairs
    from .importers import import_surface

    surfaces = {}
    for identity, artifact in artifacts.items():
        try:
            surfaces[identity] = import_surface(artifact).surfaces[0].polydata
        except (OSError, KeyError, TypeError, IndexError, ValueError):
            continue
    unchecked: list = []
    return list(surfaces), overlapping_pairs(surfaces, unchecked), unchecked


def take(entry) -> tuple | None:
    """``(record, arrays)`` of the surfaces of an entry just imported, once."""
    kept = _ready.pop(str(entry.get('geometry_id')), None)
    return kept[1:] if kept and kept[0] == entry.get('fingerprint') else None


def _elsewhere(case_path, source: Path, budget, unit, tessellation
               ) -> dict | None:
    from foammesh.core.jobs import local_worker
    from foammesh.support import temp_folders

    from .diagnostics.budget import Cancelled
    from foammesh.core.geometry import GeometryArtifactStore

    from .cad import CAD_SUFFIXES, worker_client

    store = GeometryArtifactStore(case_path)
    cad = source.suffix.lower() in CAD_SUFFIXES
    cap = worker_client._cap('cad.import', source) if cad else 0
    before = _folders(store)
    out = temp_folders.make('import')
    told = [0]

    def cancelled() -> bool:
        _pass_on(out / 'progress.jsonl', told, budget)
        return budget.cancelled

    try:
        outcome = local_worker.run_worker_sync(
            OPERATION, {'parameters': {
                'case': str(case_path), 'source': str(source), 'unit': unit,
                'tessellation': tessellation, 'out': str(out),
                'policy': budget.policy.value,
                'maximum_seconds': budget.maximum_seconds}},
            group=str(case_path), cap_bytes=cap, cancelled=cancelled)
        if outcome.ok:
            entry = outcome.payload['entry']
            budget.warnings.extend(outcome.payload['warnings'])
            _keep(entry, out)
            return entry
        _drop_unfinished(store, before)
        if outcome.status == local_worker.CANCELLED:
            raise Cancelled('geometry.import cancelled by request')
        if cad and outcome.status == local_worker.FAILED:
            worker_client._raise_for('cad.import', outcome, source.name)
        if outcome.status == local_worker.OVER_BUDGET and not cad:
            raise MemoryError(outcome.message)
        if outcome.status == local_worker.FAILED \
                and outcome.reason == 'worker_error':
            raise _RAISES.get(outcome.error_class, ValueError)(outcome.message)
        logger.warning('%s is imported in the window: %s', source.name,
                       outcome.message)
        return None
    finally:
        shutil.rmtree(out, ignore_errors=True)


def _keep(entry: dict, out: Path) -> None:
    """The surfaces the worker made, for :func:`take`. Without them the
    window reads the stored file."""
    import numpy as np

    try:
        record = json.loads((out / 'surfaces.json').read_text('utf-8'))
        # One file for all of them: a part of 900 faces has thousands.
        data = np.fromfile(out / 'arrays.bin', np.uint8)
        arrays = [data[at:at + size].view(kind).reshape(shape)
                  for at, size, kind, shape in record['arrays']]
    except (OSError, ValueError, KeyError):
        logger.warning('the surfaces of %s are read again',
                       entry.get('name'), exc_info=True)
        return
    while len(_ready) >= _KEPT:
        _ready.pop(next(iter(_ready)))
    _ready[str(entry['geometry_id'])] = (
        entry.get('fingerprint'), record['surfaces'], arrays)


def _pass_on(path: Path, told: list, budget) -> None:
    """The worker's progress, as this process's import reports it."""
    try:
        with open(path, encoding='utf-8') as file:
            lines = file.read().split('\n')[:-1]
    except OSError:
        return
    for line in lines[told[0]:]:
        check, fraction, message = json.loads(line)
        if callable(budget.on_progress):
            budget.on_progress(check, fraction, message)
    told[0] = max(told[0], len(lines))


def _folders(store) -> set:
    try:
        return {item.name for item in store.root.iterdir() if item.is_dir()}
    except OSError:
        return set()


def _drop_unfinished(store, before: set) -> None:
    """Remove the folder of an import that was stopped half-way."""
    held = {str(entry.get('geometry_id')) for entry in store.entries()}
    for name in _folders(store) - before - held:
        if len(name) == 32 and set(name) <= set('0123456789abcdef'):
            shutil.rmtree(store.root / name, ignore_errors=True)
