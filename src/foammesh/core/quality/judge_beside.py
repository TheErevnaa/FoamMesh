"""The mesh of a large geometry is judged beside the window (DP-8381).

When a run ends the check compares the mesh with what was asked for: which
body holds which region point, and where the space is narrow. For that the
stored surfaces are read and measured. VTK keeps every thread of its process
waiting while it reads: MEASURED with a surface of a million triangles, the
worker thread of the check held the window three times for 3 to 4 s. Of a
large geometry the whole judgement is made in a process of its own.

A geometry that is not large, and one whose process could not be started or
died, is judged in this process, as before.
"""
from __future__ import annotations

import dataclasses
import logging
import os
import pickle
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

OPERATION = 'quality.judge_beside'
ASKED, FOUND = 'asked.pickle', 'found.pickle'


def judge(context: dict, parsed) -> bool:
    """Judge *parsed* by *context* in a process of its own. Whether it did;
    else *parsed* is as it was and the caller judges it."""
    if context.get('zones_only') or os.environ.get('FOAMMESH_WORKER') \
            or not dataclasses.is_dataclass(parsed):
        return False                    # no surface is read, or this is it
    from foammesh.core.facade import region_answers
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.jobs import local_worker
    from foammesh.support import temp_folders

    if region_answers._large(
            GeometryArtifactStore(context['case_path'])) is None:
        return False
    folder = None
    try:
        folder = temp_folders.make('judge')
        there = dict(context, case_path=Path(context['case_path']).absolute())
        (folder / ASKED).write_bytes(pickle.dumps((there, parsed)))
        outcome = local_worker.run_worker_sync(
            OPERATION, {'parameters': {'folder': str(folder)}},
            group=f'judge:{folder}')
        if outcome.ok:
            found = pickle.loads((folder / FOUND).read_bytes())
            for field in dataclasses.fields(parsed):
                setattr(parsed, field.name, getattr(found, field.name))
            return True
        said = outcome.message
    except Exception as error:  # noqa: BLE001 - judged in this process then
        said = error
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
    logger.warning('the mesh is judged in the window: %s', said)
    return False


def run(args: dict) -> dict:
    """In the worker process: the same judgement, on the same files."""
    from foammesh.core.facade.domain_operations import DomainOperations

    folder = Path(args['parameters']['folder'])
    context, parsed = pickle.loads((folder / ASKED).read_bytes())
    DomainOperations._judge_here(context, parsed)
    (folder / FOUND).write_bytes(pickle.dumps(parsed))
    return {}
