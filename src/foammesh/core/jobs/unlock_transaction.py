"""Unlock a step and undo the unlock (Plan 37 UF5, DP-1041/DP-1042).

Unlocking a step reopens it and every step after it. Plan 43 LY9 (the
completion lock): the mesh and the quality results are deleted from the case,
so the mesh that exists always matches the locked settings and cannot be out
of date; the later steps keep their values and go back to not done. The copy
this transaction keeps is what makes that safe. Undo -- **Restore previous
mesh and settings** -- puts the settings, the task states, the publication
record, the completion locks, the quality results and the mesh back together,
and stays available until a new mesher run has made its mesh.

Neither can be one filesystem transaction, so both are written as an
explicit, durable two-phase operation under ``foammesh/workflow/pending``::

    pending/<operation id>/
        manifest.json      state: prepared -> committed (unlock)
                                  restoring -> gone     (undo)
        settings.yaml      the authored settings at unlock
        tasks.json         the task-state file at unlock (absent = none)
        publications.json  the publication record at unlock (absent = none)
        completion.json    the completion locks at unlock (absent = none)
        region_places.json what was known of the regions' points
        mesh-stage.json    which steps made the mesh, at unlock
        active-stage.json  which kept stage the mesh is a copy of, at unlock
        proposals.json     whose the settings are, a person's or the size
                           field's, at unlock
        mesh/              an independent copy of constant/polyMesh
        runs/              the mesh files of the run that made the mesh, moved
                           here when they are the only mesh the case has
        quality/           an independent copy of foammesh/quality
        geometry/          a copy of foammesh/geometry (the imported, repaired
                           and prepared surfaces; the big files are links,
                           see WRITTEN_ONCE)
        surfaces/          the project's in-memory geometry surfaces, as the
                           caller's ``capture_surfaces`` wrote them
        pipeline-resume.json  where a stopped Run to end could carry on from
                           (absent = none)

Plan 50 CX2 (DP-6203). The committed unlock also clears the decomposition,
as a stage reset (DP-1230) and a stage replay (UF20) do: the processor
folders, the pending-gather marker, the decomposition record and the
pipeline-resume record. The processor folders are not copied for undo; the
caller gathers a complete pending result into the case root first, so the
root mesh this transaction copies is the mesh the run made, and the next
parallel run decomposes it again.

``foammesh/workflow/undo.json`` names the committed operation that undo
restores. There is at most one: a new unlock replaces it only after its own
operation is durable. :func:`recover` finishes or rolls back whatever a crash
left half-done, and runs before any unlock, undo or mesher run.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import case_lease
from .run_records import _write_durably
from foammesh.core.workflow.task_state_store import GEOMETRY_STEP

logger = logging.getLogger(__name__)

PENDING_DIR = ('foammesh', 'workflow', 'pending')
UNDO_POINTER = ('foammesh', 'workflow', 'undo.json')
PREPARED = 'prepared'
COMMITTED = 'committed'
RESTORING = 'restoring'
SCHEMA_VERSION = 1
#: Free space kept in reserve beyond the copy itself.
DISK_RESERVE_BYTES = 64 * 1024 * 1024
#: DP-7261. The pauses between the tries of a delete Windows refuses.
REMOVE_RETRY_SECONDS = (0.1, 0.25, 0.5, 1.0)
RESULTS_HELD = ('the mesh of the step that was unlocked could not be deleted '
                'because a file in it is in use. Close the program that has '
                'it open, then run the step again')
UNLOCK_OPERATION = 'mesh.workflow.unlock'
#: DP-7597. The step no result comes from: it writes the mesh out.
EXPORT_TASK = 'common.export'
#: Plan 50 CX2. Where a stopped Run to end could carry on from; cleared by an
#: unlock, put back by its undo.
PIPELINE_RESUME = ('foammesh', 'pipeline-resume.json')
UNDO_OPERATION = 'mesh.workflow.undo_unlock'


class UnlockError(RuntimeError):
    """An unlock or undo that changed nothing, and why."""

    def __init__(self, message: str, *, code: str = 'unlock_refused',
                 details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


# --------------------------------------------------------------------------- #
# Paths and small helpers
# --------------------------------------------------------------------------- #

def pending_root(case_path) -> Path:
    return Path(case_path).joinpath(*PENDING_DIR)


def undo_pointer_path(case_path) -> Path:
    return Path(case_path).joinpath(*UNDO_POINTER)


#: DP-8845. The surfaces and solids of ``foammesh/geometry`` under their last
#: names. Each is made beside its place and put there whole, or
#: ``support.utils.own_file`` is called before it is written where it stands,
#: so the undo copy is the same file under a second name. Every other file (a
#: record, or one still being made) is copied.
WRITTEN_ONCE = re.compile(
    r'^(?:[^/]+/rev\d+|prepared/pg-[^/]+/sources/[^/]+)'
    r'\.(?:stl|obj|brep|brp|step|stp|iges|igs)$')


def _geometry_cost(case_path) -> int:
    """DP-8845. The bytes a copy of the geometry adds to the disk."""
    from foammesh.support.utils import drive_has_links
    root = _geometry_dir(case_path)
    return tree_bytes(
        root, linked=WRITTEN_ONCE if drive_has_links(case_path) else None)


def _drop_undo(case_path, operation_id) -> None:
    """DP-8116. An undo copy nobody goes back to: out of ``pending/`` at once
    and deleted on a thread of its own. It holds the mesh and every set a
    check wrote, thousands of files for a mesh in thousands of pieces."""
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.support.utils import set_aside_and_delete
    folder = pending_root(case_path) / str(operation_id)
    with mesh_replacement(case_path):       # a save may be reading its sets
        if not set_aside_and_delete(folder, pending_root(case_path).parent):
            _remove(folder)


def _mesh_dir(case_path) -> Path:
    return Path(case_path) / 'constant' / 'polyMesh'


def _strips_path(case_path, engine_id: str) -> Path:
    """DP-7872. The counts beside the steps, of the mesh each of them wrote."""
    from foammesh.core.mesh import stage_strip
    return stage_strip.path_of(case_path, engine_id)


def _geometry_dir(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'geometry'


def _quality_dir(case_path) -> Path:
    return Path(case_path) / 'foammesh' / 'quality'


def has_quality_results(case_path) -> bool:
    """Whether the quality folder holds results of a mesh.

    DP-8027. Preparation keeps its own copy of the geometry there, before
    there is any mesh; that copy is made again when it is missing and is no
    result.
    """
    quality = _quality_dir(case_path)
    geometry_copy = quality / 'geometry' / 'validation'
    for folder, names, files in os.walk(quality):
        if files:
            return True
        names[:] = [name for name in names
                    if Path(folder) / name != geometry_copy]
    return False


def remove_results(case_path) -> dict:
    """Delete the mesh and the quality results of the case (Plan 43 LY9).

    Idempotent: what is not there is not an error. Returns what was removed;
    :func:`results_left` names what is still there.
    """
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.support.utils import remove_whole_tree
    removed = {'mesh': False, 'quality': False}
    # DP-7230. The project file's background pack may be reading the mesh.
    with mesh_replacement(case_path):
        for key, folder, there in (
                ('mesh', _mesh_dir(case_path), _mesh_dir(case_path).exists()),
                ('quality', _quality_dir(case_path),
                 has_quality_results(case_path))):
            if there:
                removed[key] = remove_whole_tree(folder)
    return removed


def results_left(case_path) -> list[str]:
    """DP-7261. The results an unlock deletes that are still in the case (a
    file in them was in use), relative to the case."""
    from foammesh.support.utils import holds_something
    case_path = Path(case_path)
    return [folder.relative_to(case_path).as_posix()
            for folder, there in (
                (_mesh_dir(case_path), holds_something(_mesh_dir(case_path))),
                (_quality_dir(case_path), has_quality_results(case_path)))
            if there]


def _run_mesh(case_path, store, scope) -> dict | None:
    """DP-7643. The mesh of a case that has it in its run's folder only (one
    for SU2 has no ``constant/polyMesh``): ``{'run', 'files', 'taken'}``.

    *taken* is False when the step that made it stays done: the steps after
    it are run again on this file, so it is kept.
    """
    from foammesh.core.run_result import ACCEPTED, POLY_MESH, case_results
    kept = next((handle for handle in case_results(case_path)
                 if handle.verdict == ACCEPTED), None)
    if kept is None or kept.artifact_format == POLY_MESH:
        return None
    root = Path(kept.artifact_path).parent
    files = {path.name: path.stat().st_size
             for path in sorted(root.glob('mesh.*')) if path.is_file()}
    if not files or root.parent != Path(case_path) / 'foammesh' / 'runs':
        return None
    made_by = {task.task_id for task in store.descriptor.ordered_tasks()
               if any(item.relative_path.startswith('foammesh/runs/')
                      for item in task.artifacts)}
    return {'run': root.name, 'files': files,
            'taken': bool(made_by.intersection(scope))}


def _run_mesh_bytes(run_mesh) -> int:
    return sum((run_mesh or {}).get('files', {}).values())


def _take_run_mesh(case_path: Path, folder: Path, manifest: dict) -> list[str]:
    """DP-7643. Take the run's mesh out of the case, into the undo *folder*
    (a rename, so it costs no space). Idempotent; what a program has open is
    named, relative to the case, and stays until the next try."""
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.core.gmsh.manifest import discard_runs
    from foammesh.support.utils import rename_retrying
    discard_runs(case_path, manifest['operation_id'])
    run_mesh = manifest.get('run_mesh') or {}
    if not run_mesh.get('taken'):
        return []
    left = []
    source = case_path / 'foammesh' / 'runs' / run_mesh['run']
    target = folder / 'runs' / run_mesh['run']
    with mesh_replacement(case_path):
        for name in run_mesh['files']:
            if not (source / name).is_file():
                continue
            try:
                target.mkdir(parents=True, exist_ok=True)
                stat = source.stat()
                rename_retrying(source / name, target / name)
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            except OSError:
                logger.warning('the mesh of run %s is in use', source.name,
                               exc_info=True)
                left.append((source / name).relative_to(case_path).as_posix())
    return left


#: The folder of a mesh that holds what a check marked in it.
SETS = 'sets'


def _take_sets(case_path: Path, folder: Path, manifest: dict) -> None:
    """DP-8116. Take the sets of the unlocked mesh into its undo copy, by one
    rename: there can be one for each of thousands of loose pieces, and a copy
    of them took most of an unlock. Only once the unlock is committed, and
    idempotent, so :func:`recover` finishes it. A folder Windows will not
    rename is copied; sets that cannot be read are lost with the mesh, and a
    mesh check writes them again."""
    from foammesh.support.utils import rename_retrying
    source, target = _mesh_dir(case_path) / SETS, folder / 'mesh' / SETS
    if (not manifest.get('sets_apart') or not source.is_dir()
            or target.exists()):        # copied whole before
        return
    try:
        target.parent.mkdir(exist_ok=True)
        rename_retrying(source, target, seconds=0)
    except OSError:
        logger.warning('the sets of the mesh are in use, so they are copied',
                       exc_info=True)
        copy = folder / 'sets-copy'
        try:
            _copy_tree(source, copy)
            rename_retrying(copy, target)
        except (OSError, shutil.Error):
            logger.warning('the undo keeps no sets', exc_info=True)


def _remove_unlocked(case_path: Path, folder: Path, manifest: dict) -> dict:
    """Take away the mesh and the quality results the unlock in *folder* has
    a copy of; its sets go into that copy."""
    from foammesh.core.case.project_files import mesh_replacement
    with mesh_replacement(case_path):
        _take_sets(case_path, folder, manifest)
        return remove_results(case_path)


def _run_names(case_path) -> list[str]:
    try:
        return sorted(entry.name for entry in
                      (Path(case_path) / 'foammesh' / 'runs').iterdir())
    except OSError:
        return []


def _set_aside_later_runs(case_path: Path, folder: Path,
                          manifest: dict) -> None:
    """DP-7872. A run made since the unlock was drawn and exported on after
    the mesh before it was put back. The unlock wrote down the runs there
    were; a copy kept without them leaves every run as it is."""
    from foammesh.core.gmsh.manifest import discard_runs
    before = manifest.get('runs_before')
    if isinstance(before, list) and (
            (folder / 'mesh').is_dir() or (folder / 'runs').is_dir()):
        discard_runs(case_path, f'undo-{manifest["operation_id"]}',
                     after=before)


def _restore_run_mesh(case_path: Path, folder: Path, manifest: dict) -> bool:
    """DP-7643. Put back what :func:`_take_run_mesh` took; idempotent."""
    from foammesh.core.gmsh.manifest import restore_runs
    from foammesh.support.utils import rename_retrying
    run_mesh = manifest.get('run_mesh') or {}
    for name in run_mesh.get('files') or ():
        saved = folder / 'runs' / run_mesh['run'] / name
        if not saved.is_file():
            continue
        target = case_path / 'foammesh' / 'runs' / run_mesh['run']
        target.mkdir(parents=True, exist_ok=True)
        stat = target.stat()
        _remove(target / name)
        rename_retrying(saved, target / name)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    restore_runs(case_path, manifest['operation_id'])
    return bool(run_mesh.get('taken'))


def _run_mesh_is_whole(case_path: Path, folder: Path, record: dict) -> bool:
    run_mesh = record.get('run_mesh') or {}
    if not run_mesh.get('taken'):
        return True
    places = (folder / 'runs' / run_mesh['run'],
              case_path / 'foammesh' / 'runs' / run_mesh['run'])
    return all(any((place / name).is_file()
                   and (place / name).stat().st_size == size
                   for place in places)
               for name, size in run_mesh['files'].items())


def _is_unlocked_mesh(case_path, folder: Path) -> bool:
    """DP-7261. Whether the case still holds the mesh the unlock in *folder*
    copied (what is left of it), and not one that came after it."""
    mesh = _mesh_dir(case_path)
    for base in ('points', 'faces', 'owner', 'neighbour'):
        for name in (base, base + '.gz'):
            try:
                live = (mesh / name).stat()
            except OSError:
                continue
            try:
                kept = (folder / 'mesh' / name).stat()
            except OSError:
                return False
            if (live.st_size, live.st_mtime_ns) != (
                    kept.st_size, kept.st_mtime_ns):
                return False
    return True


def results_still_held(case_path) -> list[str]:
    """DP-7261. The committed unlocks whose results are still to be deleted:
    no mesher run may start from, or over, a mesh whose steps are open."""
    root = pending_root(case_path)
    if not root.is_dir():
        return []
    pointer = _read_json(undo_pointer_path(case_path))
    current = pointer.get('operation_id') if isinstance(pointer, dict) else None
    held = []
    for folder in root.iterdir():
        manifest = _read_json(folder / 'manifest.json')
        if (isinstance(manifest, dict) and manifest.get('state') == COMMITTED
                and manifest.get('results_removed') is False
                and folder.name == current):
            held.append(folder.name)
    return held


def is_only_an_undo(case_path) -> bool:
    """DP-8163. Whether nothing but Undo needs what the unlocks of the case
    keep: each has ended, its results are gone, and it left no mesh of a run
    in the case (:func:`kept_run_mesh`)."""
    root = pending_root(case_path)
    for folder in root.iterdir() if root.is_dir() else ():
        manifest = _read_json(folder / 'manifest.json')
        if (not isinstance(manifest, dict)
                or manifest.get('state') != COMMITTED
                or manifest.get('results_removed') is False
                or not (manifest.get('run_mesh') or {'taken': True}
                        ).get('taken')):
            return False
    return True


def kept_run_mesh(case_path) -> bool:
    """DP-8033. Whether the last unlock left the mesh of a run in its folder
    (``keeps_mesh`` of the preview), and it is still there."""
    pointer = _read_json(undo_pointer_path(case_path))
    operation = pointer.get('operation_id') if isinstance(pointer, dict) else None
    manifest = _read_json(pending_root(case_path) / str(operation)
                          / 'manifest.json') if operation else None
    run_mesh = manifest.get('run_mesh') if isinstance(manifest, dict) else None
    if not run_mesh or run_mesh.get('taken'):
        return False
    root = Path(case_path) / 'foammesh' / 'runs' / str(run_mesh['run'])
    return any((root / name).is_file() for name in run_mesh['files'])


def clear_decomposition(case_path) -> dict:
    """Clear the decomposition an unlock supersedes (Plan 50 CX2, DP-6203).

    The processor folders, the pending-gather marker and the decomposition
    record (:func:`run_records.discard_decomposition`, which never raises),
    and the pipeline-resume record. Returns ``{'removed', 'held'}``; *held*
    names a processor folder Windows did not let go of yet, which nothing
    describes any more and the next run or unlock removes.
    """
    from .run_records import discard_decomposition
    outcome = discard_decomposition(case_path)
    try:
        Path(case_path).joinpath(*PIPELINE_RESUME).unlink(missing_ok=True)
    except OSError:
        logger.warning('could not remove the pipeline-resume record',
                       exc_info=True)
    return outcome


#: Plan 50 CX2 (review follow-up). Where an unlock sets aside a complete
#: decomposition it could not gather, inside its own undo folder.
SET_ASIDE = 'decomposition'


def _decomposition_items(case_path: Path) -> list[Path]:
    from .run_records import DECOMPOSITION_RECORD, PENDING_GATHER
    items = sorted(case_path.glob('processor[0-9]*'))
    for parts in (PENDING_GATHER, DECOMPOSITION_RECORD):
        item = case_path.joinpath(*parts)
        if item.exists():
            items.append(item)
    return items


def set_aside_decomposition(case_path, folder: Path) -> dict:
    """Move the decomposition into the undo *folder* instead of deleting it.

    Plan 50 CX2 (review follow-up, DP-6204). When the gather of a complete
    set failed, that set is the published result of its stage and the case
    root still holds the mesh before it: the undo copy is of that root. The
    set leaves the case like any decomposition an unlock supersedes, but by
    rename on the same volume into ``<folder>/decomposition`` -- an undo
    moves it back, so the case it restores matches the task states it
    restores. A rename Windows refuses falls back to
    :func:`clear_decomposition` for what is left; ``kept`` then is False.
    The pipeline-resume record is cleared as by any unlock (the undo copy
    holds it). Returns ``{'removed', 'held', 'set_aside', 'kept'}``.
    """
    from foammesh.support.utils import rename_retrying
    case_path = Path(case_path)
    destination = Path(folder) / SET_ASIDE
    moved, kept = [], True
    try:
        destination.mkdir(parents=True, exist_ok=True)
        for item in _decomposition_items(case_path):
            relative = item.relative_to(case_path)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            rename_retrying(item, target)
            moved.append(relative.as_posix())
    except OSError:
        logger.warning('could not set the decomposition aside for undo; it is '
                       'cleared instead', exc_info=True)
        kept = False
    outcome = clear_decomposition(case_path)
    return dict(outcome, set_aside=[name for name in moved
                                    if name.startswith('processor')],
                kept=kept)


def _restore_decomposition(case_path: Path, folder: Path, manifest: dict) -> bool:
    """Move a set-aside decomposition back; idempotent (Plan 50 CX2).

    A processor folder in the case that is not one of the set aside is not
    what the restored task states describe and is discarded (nothing runs
    while the case is held exclusively); one of the set already moved back
    by an interrupted undo is kept.
    """
    source = folder / SET_ASIDE
    if not source.is_dir():
        return False
    from foammesh.support.utils import discard_tree, rename_retrying
    names = set((manifest.get('decomposition') or {}).get('set_aside') or ())
    names.update(item.name for item in source.glob('processor[0-9]*'))
    for item in case_path.glob('processor[0-9]*'):
        if item.name not in names:
            discard_tree(item)
    moves = []
    for item in sorted(source.iterdir()):
        if item.is_dir() and not item.name.startswith('processor'):
            moves.extend((entry, case_path / item.name / entry.name)
                         for entry in sorted(item.iterdir()))
        else:
            moves.append((item, case_path / item.name))
    for item, target in moves:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            _remove(target)
        rename_retrying(item, target)
    _remove(source)
    return True


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _write_text(path: Path, text: str) -> None:
    from foammesh.support.utils import replace_retrying
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    replace_retrying(temporary, path)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def tree_files(root: Path, *, skip: str | None = None) -> dict:
    """``{relative posix path: (bytes, sha256)}`` for every file under *root*,
    without those in its folder *skip*."""
    files = {}
    if not root.is_dir():
        return files
    for path in _below(root, skip):
        if path.is_file():
            files[path.relative_to(root).as_posix()] = (
                path.stat().st_size, _sha256(path))
    return files


def _below(root: Path, skip: str | None) -> list[Path]:
    return sorted(path for entry in root.iterdir() if entry.name != skip
                  for path in (entry, *(entry.rglob('*') if entry.is_dir()
                                        else ())))


def tree_bytes(root: Path, *, linked: re.Pattern | None = None) -> int:
    """DP-8116. As the folders list them: no file is asked by itself, for
    the question of an unlock is drawn on the window's thread. The files
    whose path below *root* is *linked* are not counted."""
    total, folders = 0, [root]
    while folders:
        try:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    elif entry.is_file() and not (
                            linked and linked.match(Path(
                                entry.path).relative_to(root).as_posix())):
                        total += entry.stat().st_size
        except (FileNotFoundError, NotADirectoryError):
            continue
    return total


def _copy_tree(source: Path, destination: Path, *,
               skip: str | None = None,
               linked: re.Pattern | None = None) -> None:
    """An independent copy -- never a hard link (a later stage or a patch
    rename rewrites mesh files in place) -- without its folder *skip*. Only
    the files *linked* names are links (DP-8845)."""
    from foammesh.support.utils import link_or_copy
    if destination.exists():
        shutil.rmtree(destination)

    def copy(one, other):
        name = Path(one).relative_to(source).as_posix()
        if linked and linked.match(name):
            link_or_copy(one, other)
            return other
        return shutil.copy2(one, other)

    shutil.copytree(
        source, destination, copy_function=copy,
        ignore=lambda folder, _names: (
            {skip} if skip and Path(folder) == source else set()))


def _copy_tree_hashing(source: Path, destination: Path, *,
                       skip: str | None = None,
                       linked: re.Pattern | None = None) -> dict:
    """:func:`_copy_tree` and :func:`tree_files` of the copy in one read.

    DP-1203. The undo copy was written and then read back whole to hash it,
    so every unlock read the mesh twice. Each file is hashed as it is copied
    instead; the result is what ``tree_files(destination)`` returns. The
    folder *skip* of *source* is not copied; the files *linked* names are
    links (DP-8845).
    """
    from foammesh.support.utils import link_or_copy
    if destination.exists():
        shutil.rmtree(destination)
    files = {}
    for path in _below(source, skip):
        relative = path.relative_to(source)
        target = destination / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if not path.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if linked and linked.match(relative.as_posix()):
            link_or_copy(path, target)
            files[relative.as_posix()] = (
                target.stat().st_size, _sha256(target))
            continue
        digest = hashlib.sha256()
        size = 0
        with open(path, 'rb') as reader, open(target, 'xb') as writer:
            for block in iter(lambda: reader.read(1 << 20), b''):
                writer.write(block)
                digest.update(block)
                size += len(block)
        shutil.copystat(path, target)
        files[relative.as_posix()] = (size, digest.hexdigest())
    destination.mkdir(parents=True, exist_ok=True)
    return files


def _remove(path: Path) -> bool:
    """Delete *path*, trying again for a moment; whether it is gone
    (DP-7261). A thread that runs an event loop is not kept waiting."""
    from foammesh.support.utils import on_loop_thread
    pauses = () if on_loop_thread() else REMOVE_RETRY_SECONDS
    for pause in (*pauses, None):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            return True
        except FileNotFoundError:
            return not path.exists()
        except OSError:
            if pause is None:
                logger.exception('could not remove %s', path)
                return False
        time.sleep(pause)
    return not path.exists()


def _made(case_path) -> dict | None:
    """What the case says made its mesh, for the undo to say again."""
    from foammesh.core.case import load_case_metadata
    try:
        return dict(load_case_metadata(case_path).provenance or {})
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _undo_record(case_path) -> dict | None:
    pointer = _read_json(undo_pointer_path(case_path))
    if not isinstance(pointer, dict) or not pointer.get('operation_id'):
        return None
    folder = pending_root(case_path) / str(pointer['operation_id'])
    manifest = _read_json(folder / 'manifest.json')
    if not isinstance(manifest, dict) or manifest.get('state') not in (
            COMMITTED, RESTORING):
        return None
    return dict(manifest, folder=str(folder))


def undo_available(case_path) -> dict | None:
    """What undo would restore, or ``None``."""
    record = _undo_record(case_path)
    if record is None:
        return None
    return {key: record.get(key) for key in (
        'operation_id', 'task_id', 'title', 'scope', 'titles', 'committed_at',
        'engine_id', 'mesh_bytes')}


# --------------------------------------------------------------------------- #
# Preview (what the confirmation names)
# --------------------------------------------------------------------------- #

def keeps_results(store, task_id: str, case_path=None) -> bool:
    """DP-7597. Whether unlocking *task_id* discards nothing: only Export
    reopens, and the mesh does not depend on it.

    DP-9026. Nor does the mesh of *case_path* where it was made before any of
    the steps that reopen: the base grid, once Refinement is opened."""
    scope = store.unlock_scope(task_id)
    return scope == [EXPORT_TASK] or (
        case_path is not None and _made_before(case_path, scope))


def _made_before(case_path, scope) -> bool:
    from . import stage_snapshots
    kept = stage_snapshots.live_kept_stage(case_path)
    stages = set(stage_snapshots.STAGE_TASKS.values())
    return bool(
        kept and stages.intersection(scope)
        and stage_snapshots.STAGE_TASKS.get(kept[1]) not in scope
        # A parallel run may have left a later mesh in its parts.
        and not any(Path(case_path).glob('processor[0-9]*')))


def _nothing_to_unlock(store, task_id: str) -> str:
    """DP-7168. Why there is no lock to take off. The page of a step that
    waits for an earlier one says "Locked" too, and Unlock said it was not."""
    from foammesh.core.engine.contracts import TaskState
    from foammesh.core.workflow.step_tabs import blocker_names

    title = store.tab_title(task_id)
    graph = store.load()
    if task_id in graph._state and graph.state(task_id) is TaskState.LOCKED:
        waits = blocker_names(store.descriptor, task_id,
                              graph.blocking_prerequisites(task_id))
        if waits:
            return (f'{title} has nothing to unlock: it opens once {waits} '
                    'is finished')
    return f'{title} is not locked'


def preview_unlock(case_path, store, task_id: str) -> dict:
    """The tasks, the artifacts and the disk cost of unlocking *task_id*."""
    descriptor = store.descriptor
    store.step_title(task_id)
    locked = [*store.locked_steps(), *store.held_tasks()]
    task_id = store.page_step(task_id, locked)                  # DP-8640
    scope = store.unlock_scope(task_id)
    lock_state = store.lock_state()
    if keeps_results(store, task_id, case_path):
        return {
            'task_id': task_id, 'title': store.tab_title(task_id),
            'locked': task_id in locked, 'scope': scope,
            'titles': [store.tab_title(item) for item in scope],
            'deletes_mesh': False, 'deletes_quality': False,
            'keeps_mesh': scope != [EXPORT_TASK],               # DP-9026
            'deletes_decomposition': [], 'resets_values': False,
            'completion_locked': [item for item in scope
                                  if item in store.completion_locked_steps()],
            'published': [item for item in scope
                          if (lock_state.get(item) or {}).get('locked')],
            'artifacts': [], 'disk_cost_bytes': 0, 'free_bytes': None,
            'fits': True, 'reserve_bytes': 0, 'replaces_undo': None,
            'publication_revision': int(
                store.publications().get('revision') or 0),
            'replay': None, 'stale_exports': [], 'external_exports': [],
        }
    mesh = _mesh_dir(case_path)
    mesh_bytes = tree_bytes(mesh)
    quality = _quality_dir(case_path)
    quality_bytes = tree_bytes(quality)
    checked = has_quality_results(case_path)                    # DP-8027
    geometry_bytes = _geometry_cost(case_path)
    artifacts = []
    if mesh.is_dir():
        artifacts.append({'path': 'constant/polyMesh', 'bytes': mesh_bytes,
                          'becomes': 'deleted; a copy is kept so undo '
                                     'restores it'})
    run_mesh = _run_mesh(case_path, store, scope)
    if run_mesh and run_mesh['taken']:
        artifacts += [{'path': f'foammesh/runs/{run_mesh["run"]}/{name}',
                       'bytes': size,
                       'becomes': 'deleted; it is set aside so undo '
                                  'restores it'}
                      for name, size in run_mesh['files'].items()]
    if checked:
        artifacts.append({'path': 'foammesh/quality', 'bytes': quality_bytes,
                          'becomes': 'deleted; a copy is kept so undo '
                                     'restores it'})
    processors = sorted(path for path in Path(case_path).glob('processor[0-9]*')
                        if path.is_dir())
    if processors:
        # Plan 50 CX2. The decomposition goes with the mesh it was split
        # from; it is not copied (a complete pending result is gathered into
        # the case root first, and that copy is what undo restores).
        artifacts.append({
            'path': (processors[0].name if len(processors) == 1 else
                     f'processor0..{len(processors) - 1} '
                     f'({len(processors)} folders)'),
            'bytes': sum(tree_bytes(path) for path in processors),
            'becomes': 'deleted; not copied — undo restores the case-root '
                       'mesh, and the next parallel run splits it again'})
    if tree_bytes(_geometry_dir(case_path)):
        artifacts.append({'path': 'foammesh/geometry', 'bytes': geometry_bytes,
                          'becomes': 'kept as it is; a copy is kept so undo '
                                     'restores it after geometry edits'})
    try:
        free = shutil.disk_usage(Path(case_path)).free
    except OSError:
        free = None
    existing = undo_available(case_path)
    reserve = _reserve_bytes()
    exported = _exports_of_live_mesh(case_path)
    return {
        'task_id': task_id,
        'title': store.tab_title(task_id),
        'locked': task_id in locked,
        'scope': scope,
        'titles': [store.tab_title(item) for item in scope],
        'deletes_mesh': mesh.is_dir() or bool(run_mesh
                                              and run_mesh['taken']),
        # DP-7643. Set when the mesh is a run's own file and stays there.
        'keeps_mesh': bool(run_mesh and not run_mesh['taken']
                           and not mesh.is_dir()),
        'deletes_quality': checked,
        'deletes_decomposition': [path.name for path in processors],
        'resets_values': task_id == GEOMETRY_STEP,
        'completion_locked': [item for item in scope
                              if item in store.completion_locked_steps()],
        'published': [item for item in scope
                      if (lock_state.get(item) or {}).get('locked')],
        'artifacts': artifacts,
        'disk_cost_bytes': mesh_bytes + quality_bytes + geometry_bytes,
        'free_bytes': free,
        'fits': free is None or free >= (mesh_bytes + quality_bytes
                                         + geometry_bytes + reserve),
        'reserve_bytes': reserve,
        'replaces_undo': existing,
        'publication_revision': int(store.publications().get('revision') or 0),
        'replay': replay_point(case_path, store, scope),
        'stale_exports': [item for item in exported if item.get('case_managed')],
        'external_exports': [item for item in exported
                             if not item.get('case_managed')],
    }


def _reserve_bytes() -> int:
    from . import stage_snapshots
    return max(DISK_RESERVE_BYTES, stage_snapshots.load_policy().reserve_bytes)


def _exports_of_live_mesh(case_path) -> list[dict]:
    from . import export_provenance
    try:
        return export_provenance.of_live_mesh(case_path)
    except (OSError, ValueError):
        return []


def replay_point(case_path, store, scope) -> dict | None:
    """Which kept stage snapshot re-running the unlocked stages starts from.

    Plan 37 UF5. The first mesh stage in *scope* is the first one re-run; the
    stages before it keep their published results, so their newest kept
    snapshot is where it starts. ``None`` for an engine with no stages to
    replay (Gmsh keeps its generated mesh in its run folder instead).
    """
    from . import stage_snapshots

    by_task = {task: stage for stage, task in stage_snapshots.STAGE_TASKS.items()
               if stage != 'snappyHexMesh'}
    order = [task.task_id for task in store.descriptor.ordered_tasks()]
    first = next((by_task[task] for task in order
                  if task in scope and task in by_task), None)
    if first is None:
        return None
    valid = [stage for stage, task in stage_snapshots.STAGE_TASKS.items()
             if task not in scope]
    plan = stage_snapshots.plan_replay(case_path, first, valid_stages=valid)
    source = plan['restore']
    if source is not None:
        source = dict(source, path=str(stage_snapshots.stages_root(case_path)
                                       / source['revision'] / source['stage']))
    return {'stage': first, 'from': source, 'regenerate': plan['regenerate']}


def settings_changes(db, settings_text: str) -> list[str]:
    """The settings leaves undo would put back (edits made since unlock)."""
    import yaml

    from foammesh.support.simple_db.simple_db import _diffLeaves
    captured = db.validateData(yaml.full_load(settings_text), fillWithDefault=True)
    return sorted(str(leaf) for leaf in _diffLeaves(db._schema, db._content, captured))


def _geometry_changed(case_path, folder: Path) -> bool:
    """DP-8846. Whether the geometry of the case is another than the one
    the undo puts back: moved, repaired, brought in or taken out since."""
    kept = folder / 'geometry'
    return kept.is_dir() and _read_json(
        kept / 'manifest.json') != _read_json(
            _geometry_dir(case_path) / 'manifest.json')


def preview_undo(case_path, db) -> dict:
    record = _undo_record(case_path)
    if record is None:
        raise UnlockError('there is no unlock to undo', code='undo_unavailable')
    folder = Path(record['folder'])
    text = (folder / 'settings.yaml').read_text(encoding='utf-8')
    return dict(undo_available(case_path),
                discarded_settings=settings_changes(db, text),
                restores_mesh=((folder / 'mesh').is_dir()
                               or bool((record.get('run_mesh') or {})
                                       .get('taken'))),
                restores_geometry=(folder / 'geometry').is_dir(),
                geometry_changed=_geometry_changed(case_path, folder),
                restores_decomposition=(folder / SET_ASIDE).is_dir())


# --------------------------------------------------------------------------- #
# Unlock
# --------------------------------------------------------------------------- #

def _preflight(case_path, operation: str, recovery=None) -> None:
    """Resolve earlier runs of the case, or refuse saying what holds it.

    Plan 50 CX3. DP-6206: this only looked (``RecoveryGate.check``), so a
    run the gate could close on the spot -- its writer gone, a restore that
    succeeds now -- refused every unlock until a mesher run resolved it.
    The caller holds the case exclusively, so no run of this case is active
    and the gate resolves here as it does before a mesher run. DP-6205:
    what is still held is named, with the act that clears it.
    """
    from .run_records import RecoveryGate
    verdict = RecoveryGate(case_path, recovery=recovery).resolve()
    if verdict.blocked:
        raise UnlockError(
            f'{operation} was not started: an earlier run of this case is '
            f'not resolved yet. {verdict.advice()}'.strip(), code='case_busy',
            details={'records': [record.get('run_id') for record in verdict.records],
                     'held': verdict.held(), 'actions': verdict.actions(),
                     'read_only': verdict.read_only,
                     'messages': list(verdict.messages)})


def unlock(case_path, store, task_id: str, *, settings_text: str,
           expected_revision: int | None = None, recovery=None,
           disk_usage=shutil.disk_usage, capture_surfaces=None,
           keep_decomposition: bool = False,
           region_places: dict | None = None) -> dict:
    """Reopen *task_id* and its dependants, keeping one complete undo.

    Refuses -- changing nothing -- when the task is not locked, the
    publication record moved since the confirmation was drawn, the case is
    held by a run or a check, an earlier run is unresolved, or the undo copy
    would not fit on disk.

    ``capture_surfaces(directory)`` writes the project's in-memory geometry
    surfaces (which live in the configuration, not on disk) for undo.

    ``keep_decomposition``: the processor folders hold a complete result
    that could not be gathered (Plan 50 CX2); they are moved into the undo
    folder rather than deleted (:func:`set_aside_decomposition`).

    ``region_places``: what is known of the regions' points, which stand in
    the settings (DP-8240).
    """
    case_path = Path(case_path)
    with _exclusive(case_path, UNLOCK_OPERATION):
        recover(case_path, store)
        _preflight(case_path, UNLOCK_OPERATION, recovery)
        descriptor = store.descriptor
        store.step_title(task_id)
        if not store.is_step_locked(task_id):
            raise UnlockError(_nothing_to_unlock(store, task_id),
                              code='not_locked', details={'task_id': task_id})
        task_id = store.page_step(task_id)                      # DP-8640
        revision = int(store.publications().get('revision') or 0)
        if expected_revision is not None and int(expected_revision) != revision:
            raise UnlockError(
                'the published results changed since this was confirmed',
                code='revision_conflict',
                details={'expected': int(expected_revision), 'actual': revision})
        if keeps_results(store, task_id, case_path):
            # Nothing is taken away, so there is nothing to keep an undo of,
            # and the undo of an earlier unlock stays.
            result = store.unlock(task_id, operation_id=uuid4().hex)
            return dict(result, operation_id=None,
                        undo=undo_available(case_path), staled_exports=[],
                        removed={'mesh': False, 'quality': False}, held=[],
                        decomposition=None,
                        results_kept=True)
        mesh = _mesh_dir(case_path)
        mesh_bytes = tree_bytes(mesh)
        quality = _quality_dir(case_path)
        quality_bytes = tree_bytes(quality)
        geometry = _geometry_dir(case_path)
        geometry_bytes = _geometry_cost(case_path)
        try:
            free = disk_usage(case_path).free
        except OSError:
            free = None
        required = mesh_bytes + quality_bytes + geometry_bytes + _reserve_bytes()
        if free is not None and free < required:
            raise UnlockError(
                'not enough free disk space to keep the previous mesh for undo',
                code='insufficient_disk',
                details={'required_bytes': required, 'free_bytes': free})

        # DP-8163. Short: the paths of a whole case go under it.
        operation_id = uuid4().hex[:12]
        folder = pending_root(case_path) / operation_id
        scope = store.unlock_scope(task_id)
        run_mesh = _run_mesh(case_path, store, scope)
        if run_mesh and run_mesh['taken']:
            mesh_bytes += _run_mesh_bytes(run_mesh)
        manifest = {
            'schema_version': SCHEMA_VERSION, 'operation': UNLOCK_OPERATION,
            'operation_id': operation_id, 'state': PREPARED,
            'engine_id': descriptor.engine_id, 'task_id': task_id,
            'title': store.tab_title(task_id), 'scope': scope,
            'titles': [store.tab_title(item) for item in scope],
            'runs_before': _run_names(case_path),
            'created_at': _now(), 'publication_revision': revision,
            'mesh_bytes': mesh_bytes, 'geometry_bytes': geometry_bytes,
            'quality_bytes': quality_bytes, 'results_removed': False,
            'keep_decomposition': bool(keep_decomposition),
            'run_mesh': run_mesh,
            'sets_apart': (mesh / SETS).is_dir(),
        }
        try:
            folder.mkdir(parents=True)
            tasks_text, publications_text = store.document_texts()
            _write_text(folder / 'settings.yaml', settings_text)
            for name, text in (('tasks.json', tasks_text),
                               ('publications.json', publications_text)):
                if text is not None:
                    _write_text(folder / name, text)
            completion_text = store.completion_text()
            if completion_text is not None:
                _write_text(folder / 'completion.json', completion_text)
            from foammesh.core.sizing.proposals import (
                ProposalStore, proposals_path)
            _write_text(folder / 'proposals.json', json.dumps(
                ProposalStore.load(proposals_path(case_path)).to_dict()))
            if region_places is not None:
                _write_text(folder / 'region_places.json',
                            json.dumps(region_places))
            strips = _strips_path(case_path, descriptor.engine_id)
            if strips.is_file():
                _write_text(folder / 'strips.json',
                            strips.read_text(encoding='utf-8'))
            for name, source in _records_of_mesh(case_path).items():
                if source.is_file():
                    _write_text(folder / name,
                                source.read_text(encoding='utf-8'))
            # DP-8935. And all that its steps were made from.
            from . import stage_inputs
            stage_inputs.keep(case_path, folder.parent, folder.name, 'layers')
            manifest.update(records_kept=True, made=_made(case_path))
            if quality.is_dir():
                manifest['quality_files'] = {
                    name: list(value) for name, value in
                    _copy_tree_hashing(quality, folder / 'quality').items()}
            if mesh.is_dir():
                manifest['mesh_files'] = {
                    name: list(value) for name, value in
                    _copy_tree_hashing(mesh, folder / 'mesh',
                                       skip=SETS).items()}
            if geometry.is_dir():
                manifest['geometry_files'] = {
                    name: list(value) for name, value in
                    _copy_tree_hashing(geometry, folder / 'geometry',
                                       linked=WRITTEN_ONCE).items()}
            if capture_surfaces is not None:
                capture_surfaces(folder / 'surfaces')
                manifest['surfaces'] = True
            resume = case_path.joinpath(*PIPELINE_RESUME)
            if resume.is_file():
                _write_text(folder / 'pipeline-resume.json',
                            resume.read_text(encoding='utf-8'))
            # The manifest is written last: a folder without one is a copy
            # that never became an operation, and recovery deletes it.
            _write_durably(folder / 'manifest.json', manifest)
        except (OSError, ValueError) as error:
            _remove(folder)
            from foammesh.support import long_paths
            if isinstance(error, OSError) and long_paths.was_too_long(error):
                error = OSError(long_paths.no_room(case_path))
            raise UnlockError(f'the undo copy could not be written: {error}',
                              code='undo_not_durable') from error

        # The exports of the mesh this unlock discards are marked stale in
        # their provenance record -- the exported files are never touched.
        # Read before the store moves, so a crash below leaves them unmarked
        # rather than marked for an unlock that never happened.
        from . import export_provenance
        result = store.unlock(task_id, operation_id=operation_id)
        try:
            staled = export_provenance.mark_stale(
                case_path, reason=f'unlocked {store.tab_title(task_id)}',
                operation_id=operation_id)
        except (OSError, ValueError):
            staled = []
        manifest.update(state=COMMITTED, committed_at=_now(),
                        invalidated=list(result['invalidated']),
                        deactivated=list(result['deactivated']),
                        staled_exports=[item['destination'] for item in staled])
        _write_durably(folder / 'manifest.json', manifest)
        _adopt(case_path, operation_id)
        # Plan 43 LY9. The copy is durable and the unlock is committed: only
        # now are the mesh and the quality results taken away. A crash before
        # this line is finished by `recover` (the manifest says they are
        # still to go).
        run_mesh_left = _take_run_mesh(case_path, folder, manifest)
        removed = _remove_unlocked(case_path, folder, manifest)
        if run_mesh and run_mesh['taken'] and not run_mesh_left:
            removed['mesh'] = True
        held = results_left(case_path) + run_mesh_left
        decomposition = _supersede_decomposition(case_path, folder, manifest)
        # DP-7261. True only when they are really gone; `recover` tries again
        # at the next open and before the next run.
        manifest.update(results_removed=not held, decomposition=decomposition)
        _write_durably(folder / 'manifest.json', manifest)
        return dict(result, operation_id=operation_id,
                    undo=undo_available(case_path), staled_exports=staled,
                    removed=removed, held=held, decomposition=decomposition)


def _supersede_decomposition(case_path: Path, folder: Path,
                              manifest: dict) -> dict:
    if manifest.get('keep_decomposition'):
        return set_aside_decomposition(case_path, folder)
    return clear_decomposition(case_path)


def _adopt(case_path: Path, operation_id: str) -> None:
    """Make *operation_id* the one undo, then drop the one it replaces."""
    previous = _read_json(undo_pointer_path(case_path))
    _write_durably(undo_pointer_path(case_path),
                   {'operation_id': operation_id, 'adopted_at': _now()})
    if isinstance(previous, dict) and previous.get('operation_id') not in (
            None, operation_id):
        _drop_undo(case_path, previous['operation_id'])


@contextlib.contextmanager
def _exclusive(case_path: Path, operation: str):
    """The case, exclusively, now -- a running mesher or check refuses."""
    try:
        with case_lease.hold(case_path, case_lease.EXCLUSIVE, operation):
            yield
    except case_lease.CaseBusyError as busy:
        raise UnlockError(str(busy), code='case_busy',
                          details={'holders': list(busy.holders)}) from None


# --------------------------------------------------------------------------- #
# Undo
# --------------------------------------------------------------------------- #

def undo(case_path, store, *, restore_settings, recovery=None,
         restore_surfaces=None) -> dict:
    """Restore the settings, task states, publications and mesh of the undo.

    ``restore_settings(text)`` puts the captured settings back through the
    project state (one recorded change). The mesh is swapped in from the
    verified copy; the copy is checked against its hashes first, so a
    damaged undo refuses instead of restoring a damaged mesh. The geometry
    tree is restored the same way, and ``restore_surfaces(directory)`` puts
    the captured in-memory surfaces back before the settings that name them.
    """
    case_path = Path(case_path)
    with _exclusive(case_path, UNDO_OPERATION):
        resumed = recover(case_path, store, restore_settings=restore_settings,
                          restore_surfaces=restore_surfaces)['resumed']
        record = _undo_record(case_path)
        if record is None:
            if resumed:
                # An interrupted undo was the undo asked for: it is finished.
                return {'operation_id': resumed[-1], 'task_id': None,
                        'restored_mesh': True, 'resumed': True,
                        'locked': store.locked_tasks()}
            raise UnlockError('there is no unlock to undo', code='undo_unavailable')
        _preflight(case_path, UNDO_OPERATION, recovery)
        folder = Path(record['folder'])
        for key, name in (('mesh_files', 'mesh'), ('geometry_files', 'geometry'),
                          ('quality_files', 'quality')):
            expected = record.get(key)
            if expected is None:
                continue
            # DP-8116. The sets came by a rename: nothing was copied that
            # could be damaged, and there can be thousands of them.
            apart = name == 'mesh' and record.get('sets_apart')
            actual = {item: list(value) for item, value in tree_files(
                folder / name, skip=SETS if apart else None).items()}
            if actual != expected:
                raise UnlockError(f'the saved {name} for undo is damaged; '
                                  'nothing was restored', code='undo_damaged',
                                  details={'copy': name})
        if not _run_mesh_is_whole(case_path, folder, record):
            raise UnlockError('the saved mesh for undo is damaged; nothing '
                              'was restored', code='undo_damaged',
                              details={'copy': 'runs'})
        manifest = {key: value for key, value in record.items() if key != 'folder'}
        manifest.update(state=RESTORING, restoring_at=_now())
        _write_durably(folder / 'manifest.json', manifest)
        return _finish_undo(case_path, store, folder, manifest, restore_settings,
                            restore_surfaces)


def _swap_in(saved: Path, target: Path, *, moved: str | None = None,
             linked: re.Pattern | None = None) -> bool:
    """Replace *target* with a fresh copy of *saved* (staged, then renamed).
    The folder *moved* of *saved* is renamed into it, not copied (DP-8210)."""
    from foammesh.support.utils import rename_retrying, replace_retrying
    if not saved.is_dir():
        return False
    staging = target.with_name(target.name + '.undo-staging')
    _copy_tree(saved, staging, skip=moved, linked=linked)
    if moved is not None and (saved / moved).is_dir():
        try:
            rename_retrying(saved / moved, staging / moved)
        except OSError:
            logger.warning('%s is in use, so it is copied', moved,
                           exc_info=True)
            _copy_tree(saved / moved, staging / moved)
    retired = target.with_name(target.name + '.undo-retired')
    _remove(retired)
    if target.exists():
        replace_retrying(target, retired)
    replace_retrying(staging, target)
    _remove(retired)
    return True


def _sets_back_in_copy(case_path: Path, folder: Path) -> None:
    """DP-8210. An undo that was cut short had already moved the sets out of
    its copy. They are in the mesh it was putting together, or in the case."""
    from foammesh.support.utils import rename_retrying
    kept, mesh = folder / 'mesh' / SETS, _mesh_dir(case_path)
    if kept.exists() or not kept.parent.is_dir():
        return
    staged = mesh.with_name(mesh.name + '.undo-staging') / SETS
    if staged.is_dir():
        rename_retrying(staged, kept)
    elif (mesh / SETS).is_dir() and _is_unlocked_mesh(case_path, folder):
        rename_retrying(mesh / SETS, kept)


def _finish_undo(case_path: Path, store, folder: Path, manifest: dict,
                 restore_settings, restore_surfaces=None) -> dict:
    """Idempotent: a crash anywhere in here is finished by :func:`recover`."""
    try:
        return _put_back(case_path, store, folder, manifest, restore_settings,
                         restore_surfaces)
    except PermissionError as error:
        # DP-7261. The copy is kept: the next undo finishes it.
        raise UnlockError(
            'the previous mesh and settings are not back yet, because a file '
            'of the case is in use. Close the program that has it open, then '
            'restore them again', code='undo_held', details={
                'file': Path(str(error.filename or '')).name}) from error


def _records_of_mesh(case_path) -> dict:
    """``{name in the undo folder: file of the case}``: which steps made the
    mesh of the case, and which kept stage it is a copy of (DP-8596)."""
    from foammesh.core.mesh import mesh_stage
    from . import stage_inputs, stage_snapshots
    return {'mesh-stage.json': Path(case_path) / mesh_stage.NOTE,
            **{path.name: Path(case_path) / path for path in (  # DP-8935
                stage_inputs.LAST_RUN, stage_inputs.BUILT)},
            'active-stage.json':
                stage_snapshots.stages_root(case_path) / 'active.json'}


def _put_records_back(case_path: Path, folder: Path, manifest: dict) -> None:
    """DP-8596. What a run stopped since the unlock wrote about its own mesh
    goes: the case spoke of the base grid over the finished mesh, and its
    processor cases would have been gathered over it."""
    from . import stage_inputs, stage_snapshots
    if not manifest.get('records_kept'):
        return                          # a copy made before they were kept
    if not (folder / SET_ASIDE).is_dir():
        clear_decomposition(case_path)
    for parts in (('foammesh', 'mesh-behind.json'),
                  ('foammesh', 'earlier-mesh.json')):
        case_path.joinpath(*parts).unlink(missing_ok=True)
    for name, target in _records_of_mesh(case_path).items():
        if (folder / name).is_file():
            _write_text(target, (folder / name).read_text(encoding='utf-8'))
        else:
            target.unlink(missing_ok=True)
    kept = stage_snapshots.live_kept_stage(case_path)
    if kept is not None:                # and the level fields of that stage
        stage_snapshots.adopt_restored(case_path, kept[1], kept[0])
    stage_inputs.put_back(case_path, folder.parent, folder.name, 'layers')


def _put_back(case_path: Path, store, folder: Path, manifest: dict,
              restore_settings, restore_surfaces=None) -> dict:
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.support.utils import unlink_retrying
    with mesh_replacement(case_path):                          # DP-7264
        _set_aside_later_runs(case_path, folder, manifest)
        _sets_back_in_copy(case_path, folder)
        restored_mesh = _swap_in(folder / 'mesh', _mesh_dir(case_path),
                                 moved=SETS)
        restored_mesh |= _restore_run_mesh(case_path, folder, manifest)
    restored_geometry = _swap_in(folder / 'geometry', _geometry_dir(case_path),
                                 linked=WRITTEN_ONCE)
    restored_quality = _swap_in(folder / 'quality', _quality_dir(case_path))
    if restored_mesh:
        _put_records_back(case_path, folder, manifest)
    restored_decomposition = _restore_decomposition(case_path, folder, manifest)
    resume = folder / 'pipeline-resume.json'
    restored_resume = resume.is_file()
    if restored_resume:
        _write_text(case_path.joinpath(*PIPELINE_RESUME),
                    resume.read_text(encoding='utf-8'))
    if restore_surfaces is not None and (folder / 'surfaces').is_dir():
        restore_surfaces(folder / 'surfaces')
    settings_text = (folder / 'settings.yaml').read_text(encoding='utf-8')
    restore_settings(settings_text)
    tasks = folder / 'tasks.json'
    publications = folder / 'publications.json'
    store.restore_documents(
        tasks.read_text(encoding='utf-8') if tasks.is_file() else None,
        publications.read_text(encoding='utf-8') if publications.is_file() else None)
    completion = folder / 'completion.json'
    store.restore_completion(
        completion.read_text(encoding='utf-8') if completion.is_file() else None)
    strips = folder / 'strips.json'
    if not restored_mesh:
        pass                            # the counts are of the mesh there is
    elif strips.is_file():
        _write_text(_strips_path(case_path, manifest['engine_id']),
                    strips.read_text(encoding='utf-8'))
    else:
        unlink_retrying(                                       # DP-8041
            _strips_path(case_path, manifest['engine_id']))
    from . import export_provenance
    try:
        export_provenance.unmark(case_path, manifest['operation_id'])
    except (OSError, ValueError):
        pass
    _drop_undo(case_path, folder.name)
    _remove(undo_pointer_path(case_path))
    return {'operation_id': manifest['operation_id'],
            'task_id': manifest.get('task_id'),
            'restored_mesh': restored_mesh,
            'restored_geometry': restored_geometry,
            'restored_quality': restored_quality,
            'restored_resume': restored_resume,
            'restored_decomposition': restored_decomposition,
            'made': manifest.get('made') if restored_mesh else None,
            'locked': store.locked_tasks()}


def proposals_at_unlock(case_path) -> dict | None:
    """DP-8093. The rows of the size proposals beside the settings the undo
    puts back; ``None`` for a copy made before they were kept."""
    pointer = _read_json(undo_pointer_path(case_path)) or {}
    kept = (pending_root(case_path) / str(pointer.get('operation_id') or '-')
            / 'proposals.json')
    if not kept.is_file():
        return None
    from foammesh.core.sizing.proposals import ProposalStore
    return {target: entry.to_dict() for target, entry in
            ProposalStore.load(kept).entries.items()}


def region_places_at_unlock(case_path) -> dict | None:
    """DP-8240. What was known of the points of the regions the undo puts
    back; ``None`` for a copy made before it was kept."""
    pointer = _read_json(undo_pointer_path(case_path)) or {}
    notes = _read_json(
        pending_root(case_path) / str(pointer.get('operation_id') or '-')
        / 'region_places.json')
    return notes if isinstance(notes, dict) else None


#: DP-8596. The runs going on whose end decides about the undo copy of their
#: case: ``{case: [runs, why it is to go or None]}``.
_HELD: dict[str, list] = {}
_HELD_LOCK = threading.Lock()


def _held_key(case_path) -> str:
    return os.path.normcase(os.path.abspath(case_path))


def hold_undo(case_path) -> None:
    """DP-8596. A run of several programs begins. One of them can end well
    and the run be stopped after it: the undo copy stays until
    :func:`release_undo` says how the run ended."""
    with _HELD_LOCK:
        _HELD.setdefault(_held_key(case_path), [0, None])[0] += 1


def release_undo(case_path, *, accepted: bool) -> None:
    """The run ended. The copy goes with an *accepted* one that made a mesh;
    after any other it is what brings the previous mesh back."""
    key = _held_key(case_path)
    with _HELD_LOCK:
        held = _HELD.get(key)
        if held is None:
            return
        held[0] -= 1
        if held[0] > 0:
            return
        del _HELD[key]
    if accepted and held[1]:
        consume_undo(case_path, reason=held[1])


def consume_undo(case_path, *, reason: str) -> str | None:
    """A mesher run made its mesh: the undo no longer describes a state the
    user can go back to. A refused, a stopped and a failed run never get
    here (DP-8596); one that is part of a larger run waits for its end."""
    with _HELD_LOCK:
        held = _HELD.get(_held_key(case_path))
        if held is not None:
            held[1] = reason
            return None
    pointer = _read_json(undo_pointer_path(case_path))
    if not isinstance(pointer, dict) or not pointer.get('operation_id'):
        return None
    operation_id = str(pointer['operation_id'])
    # The copy first: a crash in between leaves a pointer to nothing, not a
    # copy nothing names, which `recover` would adopt again.
    _drop_undo(case_path, operation_id)
    _remove(undo_pointer_path(case_path))
    logger.info('undo %s consumed by %s', operation_id, reason)
    return operation_id


# --------------------------------------------------------------------------- #
# Restart recovery
# --------------------------------------------------------------------------- #

def recover(case_path, store=None, *, restore_settings=None,
            restore_surfaces=None) -> dict:
    """Finish or roll back what a crash left under ``pending/``.

    *store* is the task-state store of one engine, or a resolver
    ``engine_id -> store`` (case-open recovery passes one, so an unlock made
    on the other engine's branch is rolled back into its own files).

    * no manifest -- the copy never became an operation: deleted.
    * ``prepared`` -- the unlock may have half-applied: the task-state and
      publication files are put back as captured, and the folder deleted.
    * ``committed`` and not the current undo -- a crash between committing
      and naming it: the newest is adopted, older ones deleted.
    * ``restoring`` -- an undo was interrupted: finished when the caller can
      restore settings, otherwise left for the next caller that can.
    """
    case_path = Path(case_path)
    root = pending_root(case_path)
    from foammesh.support.utils import sweep_deferred_deletes
    sweep_deferred_deletes(root.parent)                        # DP-8116
    report = {'rolled_back': [], 'adopted': [], 'removed': [], 'resumed': [],
              'waiting': []}
    store_for = _store_resolver(store)
    if not root.is_dir():
        return report
    pointer = _read_json(undo_pointer_path(case_path))
    current = pointer.get('operation_id') if isinstance(pointer, dict) else None
    committed = []
    for folder in sorted(item for item in root.iterdir() if item.is_dir()):
        manifest = _read_json(folder / 'manifest.json')
        if not isinstance(manifest, dict):
            _remove(folder)
            report['removed'].append(folder.name)
            continue
        state = manifest.get('state')
        target = store_for(manifest.get('engine_id'))
        if state == PREPARED:
            if target is None:
                report['waiting'].append(folder.name)
                continue
            tasks = folder / 'tasks.json'
            publications = folder / 'publications.json'
            target.restore_documents(
                tasks.read_text(encoding='utf-8') if tasks.is_file() else None,
                publications.read_text(encoding='utf-8')
                if publications.is_file() else None)
            completion = folder / 'completion.json'
            target.restore_completion(
                completion.read_text(encoding='utf-8')
                if completion.is_file() else None)
            _remove(folder)
            report['rolled_back'].append(folder.name)
        elif state == RESTORING:
            if restore_settings is None or target is None:
                report['waiting'].append(folder.name)
                continue
            _finish_undo(case_path, target, folder, manifest, restore_settings,
                         restore_surfaces)
            report['resumed'].append(folder.name)
        elif state == COMMITTED and folder.name != current:
            committed.append((str(manifest.get('committed_at') or ''), folder.name))
        if (state == COMMITTED and manifest.get('results_removed') is False
                and (folder.name == current or not current)):
            # Plan 43 LY9. A crash between the commit and the deletion: the
            # steps are unlocked, so the mesh has to go with them.
            # DP-7261: or a file was in use then, and it may still be.
            # A mesh that came since (an import) is not the one to delete.
            run_mesh_left = _take_run_mesh(case_path, folder, manifest)
            if _is_unlocked_mesh(case_path, folder):
                _remove_unlocked(case_path, folder, manifest)
            if manifest.get('decomposition') is None:
                manifest['decomposition'] = _supersede_decomposition(
                    case_path, folder, manifest)
            manifest['results_removed'] = not run_mesh_left and not (
                _is_unlocked_mesh(case_path, folder)
                and results_left(case_path))
            _write_durably(folder / 'manifest.json', manifest)
    if committed:
        current_manifest = _read_json(root / str(current) / 'manifest.json') if current else None
        current_at = str((current_manifest or {}).get('committed_at') or '')
        for stamp, name in sorted(committed):
            if stamp > current_at:
                _adopt(case_path, name)
                report['adopted'].append(name)
                current_at = stamp
            else:
                _remove(root / name)
                report['removed'].append(name)
    return report


def _store_resolver(store):
    """``engine id -> store or None`` from a store, a resolver or nothing.

    A pending operation is rolled back into the task-state files of the
    engine it was made on, never into whichever engine is configured now.
    """
    if store is None:
        return lambda _engine_id: None
    if callable(store) and not hasattr(store, 'descriptor'):
        def resolve(engine_id):
            try:
                return store(engine_id) if engine_id else None
            except Exception:  # noqa: BLE001 - an unknown engine rolls nothing
                return None
        return resolve
    return lambda engine_id: (
        store if store.descriptor.engine_id == engine_id else None)


def engine_store(case_path, engine_id):
    """The task-state store of *engine_id* in *case_path* (``None`` if unknown)."""
    from foammesh.core.engine.registry import ENGINE_REGISTRY
    from foammesh.core.workflow.task_state_store import EngineTaskStateStore
    try:
        descriptor = ENGINE_REGISTRY.get(str(engine_id)).workflow_descriptor()
    except Exception:  # noqa: BLE001
        return None
    return EngineTaskStateStore(case_path, descriptor)


def recover_at_open(case_path, *, restore_settings=None) -> dict:
    """Case-open recovery (Plan 37 UF5 DP-1062).

    Rolls back every PREPARED unlock into the task-state files of the engine
    it was made on, adopts a committed-but-unnamed undo, and -- when
    *restore_settings* is given -- finishes an interrupted undo. Held under
    the exclusive case lease; a case some other flow holds is left to the
    executor's own gate (``report['busy']``). Whatever is still pending
    afterwards is in ``report['waiting']`` and refuses mesher runs.
    """
    case_path = Path(case_path)
    report = {'rolled_back': [], 'adopted': [], 'removed': [], 'resumed': [],
              'waiting': [], 'busy': False}
    if not pending_root(case_path).is_dir():
        return report
    try:
        with case_lease.hold(case_path, case_lease.EXCLUSIVE,
                             'mesh.workflow.recover'):
            report.update(recover(
                case_path, lambda engine_id: engine_store(case_path, engine_id),
                restore_settings=restore_settings))
    except case_lease.CaseBusyError:
        report['busy'] = True
    return report


def blocking_recovery(case_path) -> list[str]:
    """Pending operations a mesher run must not start over."""
    root = pending_root(case_path)
    if not root.is_dir():
        return []
    waiting = []
    for folder in root.iterdir():
        manifest = _read_json(folder / 'manifest.json')
        if isinstance(manifest, dict) and manifest.get('state') in (PREPARED, RESTORING):
            waiting.append(folder.name)
    return waiting
