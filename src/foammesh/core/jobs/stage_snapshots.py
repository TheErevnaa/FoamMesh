"""Immutable per-stage snappy mesh snapshots (Plan 37 UF5).

Each snappy phase reads the mesh the previous one left in ``constant/polyMesh``
and overwrites it, so a case holds one mesh and nothing else. This module
keeps what every stage produced: an independent copy, taken when the stage is
published, hashed, verified and never written again.

Layout::

    foammesh/stages/
        r0001/
            revision.json         {revision, inherits: {stage: revision}}
            blockMesh/            one published stage, laid out as a case:
                manifest.json     input, settings fingerprint, engine, runtime,
                                  decomposition, every file with size + sha256
                case.foam         (empty; lets a reader open the folder)
                constant/polyMesh/...   all mesh files: zones, sets,
                                        cellLevel, pointLevel, level0Edge
                0/cellLevel ...   the level fields, when snappy wrote them there
            castellation/ ...
        r0002/ ...                a re-run stage starts a new revision that
                                  inherits the stages before it
        active.json               which snapshot the live mesh is a copy of
        skipped.json              snapshots admission declined, and why
        .<stage>.partial-<id>     an interrupted copy; removed on recovery

Revisions. A stage is written into the newest revision unless that revision
already holds it (or a stage after it). Then a new revision is started that
*inherits* the earlier stages by reference, so an edited Snap sits beside the
Castellation it was replayed from without copying it twice. ``blockMesh``
builds from nothing and so starts a revision of its own.

Copies are real copies (``open``/``write``, never ``os.link``): a later stage
and a patch rename rewrite mesh files in place, and a hard link would carry
that write into the "immutable" copy. Copy and verify run in whatever thread
calls :func:`capture` -- the facade calls it through ``asyncio.to_thread`` --
and check a cancel event every :data:`CHUNK_BYTES`, so a cancel takes effect
within one chunk.

Publication order, and what a crash at each boundary leaves:

1. copy into ``.<stage>.partial-<id>``  -> partial folder; recovery removes it
2. verify the copy against the source   -> same
3. write ``manifest.json`` in the copy  -> same
4. rename the copy to ``<stage>``       -> a complete snapshot; ``active.json``
                                           lags, so the next replay copies it
                                           back in rather than trusting the
                                           live mesh
5. write ``active.json``                -> done

Gmsh has no stages to replay: its run folder already keeps the generated mesh
as the historical result, and nothing here is written for it.

Read API for "Compare stages" (UF11)
------------------------------------
``list_revisions(case)``
    ``[{revision, stages: [own stage names], inherits: {stage: revision}}]``
    oldest first.
``list_stages(case, revision=None)``
    the stages a revision resolves to (own + inherited), newest revision when
    *revision* is ``None``: ``[{stage, revision, path, mesh_path, bytes,
    captured_at, input, digest}]`` in stage order.
``stage_mesh_path(case, stage, revision=None)``
    ``<snapshot>/constant/polyMesh`` (the folder above it opens as a case), or
    ``None`` when that stage has no snapshot.
``supersede(case, stage)``
    the stage ran again: its copy and those of the later stages are no input
    any more (``superseded.json``); they stay for the history.
    ``put-back.json`` names an older revision that was put back (DP-8935).
``read_manifest(case, stage, revision=None)`` / ``verify(case, stage, revision)``
    the manifest, and a re-hash of the copy against it.

Admission (``AdmissionPolicy``). A case quota and a free-space reserve, both
application settings (``stage_snapshot_quota_bytes``,
``disk_free_reserve_bytes`` in the user's settings file) with defaults. The
quota counts retained stages, the live mesh, the undo copy and copies in
flight. A snapshot is nonessential -- replay can regenerate any stage from the
nearest earlier one -- so one that does not fit is skipped and the replay
consequence is recorded in ``skipped.json``; the essential protections (the
unlock undo copy, a stage's input copy) are refused instead, with a typed
reason.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from foammesh.support.utils import replace_retrying

from . import stage_inputs

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
STAGES_DIR = ('foammesh', 'stages')
#: The mesh stages, in the order each reads the one before it.
STAGE_ORDER = ('blockMesh', 'castellation', 'snap', 'layers')
#: Which stage's output each stage consumes. ``snappyHexMesh`` is the
#: all-in-one run: it starts from the base grid like Castellation does.
PREDECESSOR = {'castellation': 'blockMesh', 'snappyHexMesh': 'blockMesh',
               'snap': 'castellation', 'layers': 'snap'}
STAGE_TASKS = {'blockMesh': 'snappy.base_grid',
               'castellation': 'snappy.castellation',
               'snappyHexMesh': 'snappy.castellation',
               'snap': 'snappy.snap', 'layers': 'snappy.layers'}
#: The level fields snappy may leave beside the mesh instead of in it.
LEVEL_FIELDS = ('cellLevel', 'pointLevel', 'level0Edge')
#: DP-7800. The size of a level 0 cell, by which relative layer sizes count.
#: snappyHexMesh on several cores writes it in the case root only, where no
#: gather reads it; without it the next stage takes the shortest edge of the
#: snapped mesh for it, and layers came out five times too thin.
LEVEL0_EDGE = 'level0Edge'
CHUNK_BYTES = 1024 * 1024

GIB = 1024 ** 3
DEFAULT_QUOTA_BYTES = 20 * GIB
DEFAULT_RESERVE_BYTES = 1 * GIB
QUOTA_SETTING = 'stage_snapshot_quota_bytes'
RESERVE_SETTING = 'disk_free_reserve_bytes'


class SnapshotError(RuntimeError):
    """A snapshot could not be taken, read or restored; ``code`` says why."""

    def __init__(self, message: str, *, code: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


class SnapshotCancelled(SnapshotError):
    def __init__(self, message: str = 'the stage snapshot was cancelled'):
        super().__init__(message, code='cancelled')


class DiskAdmissionError(SnapshotError):
    """An essential protection copy does not fit (quota or free space)."""


# -- cancellation --------------------------------------------------------- #

_CANCEL_LOCK = threading.Lock()
_CANCEL_EVENTS: dict[str, set] = {}


def _case_key(case_path) -> str:
    return os.path.normcase(str(Path(case_path).resolve()))


def cancel_token(case_path) -> threading.Event:
    """A fresh cancel event registered for *case_path* (see :func:`cancel_all`)."""
    event = threading.Event()
    with _CANCEL_LOCK:
        _CANCEL_EVENTS.setdefault(_case_key(case_path), set()).add(event)
    return event


def release_token(case_path, event) -> None:
    with _CANCEL_LOCK:
        events = _CANCEL_EVENTS.get(_case_key(case_path))
        if events is not None:
            events.discard(event)
            if not events:
                _CANCEL_EVENTS.pop(_case_key(case_path), None)


def cancel_all(case_path) -> int:
    """Cancel every snapshot copy running for *case_path*; how many."""
    with _CANCEL_LOCK:
        events = list(_CANCEL_EVENTS.get(_case_key(case_path), ()))
    for event in events:
        event.set()
    return len(events)


# -- small helpers -------------------------------------------------------- #

def stages_root(case_path) -> Path:
    return Path(case_path).joinpath(*STAGES_DIR)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, document) -> None:
    """Durable: temp file, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as handle:
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    # DP-7252. The pack of the project file looks at every file for a moment,
    # and Windows replaces none that is open.
    from foammesh.core.mesh.recovery import _replace_with_retry
    _replace_with_retry(temporary, path)


def _check(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise SnapshotCancelled()


def _hash_file(path: Path, cancel=None) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        while True:
            _check(cancel)
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _copy_hashing(source: Path, target: Path, cancel=None) -> tuple[int, str]:
    """Copy *source* to a new, independent *target*; ``(bytes, sha256)``."""
    digest = hashlib.sha256()
    size = 0
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(source, 'rb') as reader, open(target, 'xb') as writer:
        while True:
            _check(cancel)
            chunk = reader.read(CHUNK_BYTES)
            if not chunk:
                break
            writer.write(chunk)
            digest.update(chunk)
            size += len(chunk)
        writer.flush()
        os.fsync(writer.fileno())
    shutil.copystat(source, target)
    return size, digest.hexdigest()


def _remove(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    except OSError:
        logger.exception('could not remove %s', path)


def _tree_bytes(root: Path) -> int:
    if not root.is_dir():
        return 0
    total = 0
    for path in root.rglob('*'):
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def files_digest(files: dict) -> str:
    """One hash naming a whole snapshot: its sorted ``path:sha256`` list."""
    text = '|'.join(f'{name}:{files[name][1]}' for name in sorted(files))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _live_identity(case_path):
    from foammesh.core.workflow.task_state_store import mesh_identity
    return mesh_identity(case_path)


# -- what a stage produced ------------------------------------------------ #

def mesh_sources(case_path) -> dict[str, Path]:
    """``{case-relative posix path: file}`` for everything a stage produced."""
    case = Path(case_path)
    sources = {}
    mesh = case / 'constant' / 'polyMesh'
    if mesh.is_dir():
        for path in sorted(mesh.rglob('*')):
            if path.is_file():
                sources[path.relative_to(case).as_posix()] = path
    zero = case / '0'
    for name in LEVEL_FIELDS:
        for candidate in (zero / name, zero / f'{name}.gz'):
            if candidate.is_file():
                sources[candidate.relative_to(case).as_posix()] = candidate
    return sources


def decomposition_state(case_path) -> dict:
    processors = sorted(path.name for path in Path(case_path).glob('processor*')
                        if path.is_dir())
    return {'processors': len(processors), 'decomposed': bool(processors),
            'reconstructed': (Path(case_path) / 'constant' / 'polyMesh'
                              / 'owner').exists()
            or (Path(case_path) / 'constant' / 'polyMesh'
                / 'owner.gz').exists()}


_RAM_LIMIT = re.compile(rb'(?m)^\s*maxGlobalCells\s[^;]*;')


def settings_fingerprint(case_path, stage: str) -> str:
    """The dictionaries the stage ran from, hashed (``''`` when absent).

    DP-7807. Without the cell limit: it is written from the RAM free at the
    moment, so a run that was stopped never carried on from its castellation.
    A limit the person changes makes the step out of date by itself.
    """
    system = Path(case_path) / 'system'
    names = ('blockMeshDict',)
    if stage != 'blockMesh':
        names = ('snappyHexMeshDict',)
        # DP-7716. meshQualityDict belongs to the check, which may write it on
        # a finished mesh, unless the mesher's dictionary includes it.
        mesher = system / names[0]
        if mesher.is_file() and b'meshQualityDict' in mesher.read_bytes():
            names += ('meshQualityDict',)
    digest = hashlib.sha256()
    found = False
    for name in names:
        path = system / name
        if path.is_file():
            found = True
            digest.update(name.encode('utf-8'))
            digest.update(_RAM_LIMIT.sub(b'', path.read_bytes()))
    return digest.hexdigest() if found else ''


def _level0_edge_file(folder: Path) -> Path | None:
    return next((path for path in (folder / LEVEL0_EDGE,
                                   folder / f'{LEVEL0_EDGE}.gz')
                 if path.is_file()), None)


def carry_level0_edge(replaced, gathered) -> bool:
    """DP-7800. Bring ``level0Edge`` along when a gather replaces a mesh.

    *replaced* is the folder that was in the case root while the stage ran
    on several cores, *gathered* the one ``reconstructPar`` wrote.
    """
    replaced, gathered = Path(replaced), Path(gathered)
    source = _level0_edge_file(replaced)
    if (source is None or not gathered.is_dir()
            or _level0_edge_file(gathered) is not None):
        return False
    shutil.copyfile(source, gathered / source.name)
    return True


def ensure_level0_edge(case_path) -> bool:
    """DP-7800. Give a refined case mesh its ``level0Edge`` when it has none.

    For a mesh gathered before the file was carried along. The size is the
    shortest edge of the base grid it was made from, which is what
    snappyHexMesh itself takes when it starts on that grid. ``True`` when the
    file was written.
    """
    case = Path(case_path)
    mesh = case / 'constant' / 'polyMesh'
    if (_level0_edge_file(mesh) is not None
            or not any((mesh / name).is_file()
                       for name in ('cellLevel', 'cellLevel.gz'))):
        return False
    revision = (active(case) or {}).get('revision')
    base = ((revision and stage_mesh_path(case, 'blockMesh', revision))
            or stage_mesh_path(case, 'blockMesh'))
    if base is None:
        return False
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_poly_mesh)
    try:
        grid = read_poly_mesh(base, layout_expectation='any')
    except (OSError, ValueError, PolyMeshReadError):
        logger.warning('the base grid of %s could not be read', case,
                       exc_info=True)
        return False
    points = np.asarray(grid.points, dtype=float)
    corners = np.asarray(grid.face_vertices)
    offsets = np.asarray(grid.face_offsets)
    following = np.arange(1, len(corners) + 1)
    following[offsets[1:] - 1] = offsets[:-1]
    lengths = np.linalg.norm(points[corners[following]] - points[corners],
                             axis=1)
    lengths = lengths[lengths > 0]
    if not lengths.size:
        return False
    (mesh / LEVEL0_EDGE).write_text(
        'FoamFile\n{\n    version     2.0;\n    format      ascii;\n'
        '    class       uniformDimensionedScalarField;\n'
        '    location    "constant/polyMesh";\n'
        f'    object      {LEVEL0_EDGE};\n}}\n\n'
        'dimensions      [0 1 0 0 0 0 0];\n'
        f'value           {float(lengths.min()):.12g};\n',
        encoding='ascii', newline='\n')
    return True


# -- revisions ------------------------------------------------------------ #

def _revision_dirs(case_path) -> list[Path]:
    root = stages_root(case_path)
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir()
                  if path.is_dir() and path.name.startswith('r')
                  and path.name[1:].isdigit())


def _own_stages(folder: Path) -> list[str]:
    return [path.name for path in sorted(folder.iterdir())
            if path.is_dir() and not path.name.startswith('.')
            and (path / 'manifest.json').is_file()] if folder.is_dir() else []


def _revision_record(folder: Path) -> dict:
    record = _read_json(folder / 'revision.json')
    if not isinstance(record, dict):
        record = {}
    return {'revision': folder.name,
            'inherits': dict(record.get('inherits') or {}),
            'created_at': record.get('created_at')}


def _stage_rank(stage: str) -> int:
    if stage == 'snappyHexMesh':
        return STAGE_ORDER.index('castellation')
    return STAGE_ORDER.index(stage) if stage in STAGE_ORDER else len(STAGE_ORDER)


#: DP-8891. Kept steps whose step has run again since, for a case whose
#: ``superseded.json`` could not be written (a full disk).
_SUPERSEDED: dict[str, set] = {}
#: DP-8935. The same for ``put-back.json``.
_PUT_BACK: dict[str, dict] = {}


def _superseded(case_path) -> set[tuple[str, str]]:
    """``(revision, stage)`` of the copies that are of a run before."""
    document = _read_json(stages_root(case_path) / 'superseded.json')
    pairs = {(str(item[0]), str(item[1])) for item in document
             if isinstance(item, list) and len(item) == 2} \
        if isinstance(document, list) else set()
    return pairs | _SUPERSEDED.get(_case_key(case_path), set())


def _set_superseded(case_path, pairs) -> None:
    pairs = {(revision, stage) for revision, stage in pairs
             if (stages_root(case_path) / revision / stage).is_dir()}
    try:
        _write_json(stages_root(case_path) / 'superseded.json',
                    sorted(list(pair) for pair in pairs))
        _SUPERSEDED.pop(_case_key(case_path), None)
    except OSError:
        logger.warning('the replaced stage copies were not recorded',
                       exc_info=True)
        _SUPERSEDED[_case_key(case_path)] = pairs


def supersede(case_path, stage: str) -> None:
    """DP-8891. *stage* has run again: its kept copy, and those of the steps
    after it, are no longer what the next step starts from.

    Until its new copy is there nothing is. When that copy was skipped (no
    space, a cancel, an error of the disk) the one of the run before was put
    back for the next step, which meshed on it without a word. The old copies
    stay for the history (:func:`restore` makes one the current one again).
    """
    rank = _stage_rank(stage)
    old = {(holder, name) for name, holder in resolve(case_path).items()
           if _stage_rank(name) >= rank}
    if old:
        _set_superseded(case_path, _superseded(case_path) | old)


def _newest(case_path) -> str:
    return next((path.name for path in reversed(_revision_dirs(case_path))
                 if _own_stages(path)), '')


def _put_back_revision(case_path) -> str | None:
    """DP-8935. The older revision that was put back; ``None`` when none
    was, or when a step has been kept since."""
    record = _PUT_BACK.get(_case_key(case_path)) or _read_json(
        stages_root(case_path) / 'put-back.json')
    if (not isinstance(record, dict)
            or record.get('newest') != _newest(case_path)):
        return None
    revision = str(record.get('revision') or '')
    folder = stages_root(case_path) / revision
    return revision if revision and folder.is_dir() else None


def _follow(case_path, stage: str, revision: str) -> None:
    """DP-8935. The next step starts from this copy, not from a newer one of
    the same step: the newest was put back in its place."""
    newest = _newest(case_path)
    now = _put_back_revision(case_path) or newest
    if resolve(case_path, now).get(stage) == revision:
        return
    if resolve(case_path, newest).get(stage) == revision:
        revision = newest
    _set_put_back(case_path, revision)


#: Set while :func:`inputs_unchanged` holds; a worker thread sees it too.
_INPUTS_STAY = ContextVar('stage_inputs_stay', default=False)


@contextmanager
def inputs_unchanged(case_path):
    """DP-8935. A mesh the app itself puts back: after a stopped run the next
    step goes on from what that run kept, not from the finished mesh."""
    before = _put_back_revision(case_path)
    stays = _INPUTS_STAY.set(True)
    try:
        yield
    finally:
        _INPUTS_STAY.reset(stays)
        if _put_back_revision(case_path) != before:
            _set_put_back(case_path, before or _newest(case_path))


def _set_put_back(case_path, revision: str) -> None:
    record = {'revision': revision, 'newest': _newest(case_path)}
    try:
        _write_json(stages_root(case_path) / 'put-back.json', record)
        _PUT_BACK.pop(_case_key(case_path), None)
    except OSError:
        logger.warning('the stage put back was not recorded', exc_info=True)
        _PUT_BACK[_case_key(case_path)] = record


def _is_current_again(case_path, stage: str, revision: str, *,
                      inputs_stay: bool = False) -> None:
    """That copy is the mesh of the case: it, and what it was made from,
    stand again (DP-8891), with what is recorded of their runs (DP-8935).

    ``inputs_stay``: a run puts in place the mesh it starts from, or the app
    takes a stopped run back. The settings, the dictionaries and the feature
    edges of the case are then newer than that mesh, and right."""
    _follow(case_path, stage, revision)
    pairs = _superseded(case_path)
    rank = _stage_rank(stage)
    back = {(holder, name)
            for name, holder in resolve(case_path, revision).items()
            if _stage_rank(name) <= rank}
    if pairs & back:
        _set_superseded(case_path, pairs - back)
    if not inputs_stay and not _INPUTS_STAY.get():
        stage_inputs.put_back(case_path, stages_root(case_path), revision,
                              stage)
    documents = _read_json(stages_root(case_path) / revision
                           / f'{stage}.documents.json')
    if isinstance(documents, dict) and documents.get('records'):
        stage_inputs.put_mesh_records_back(case_path, documents['records'])


def resolve(case_path, revision: str | None = None) -> dict[str, str]:
    """``{stage: revision holding it}`` for *revision* (newest by default).

    Without *revision*: what the next step may start from, so an older one
    that was put back (:func:`_follow`), and not a copy of a step that has
    run again since (:func:`supersede`)."""
    folders = [path for path in _revision_dirs(case_path) if _own_stages(path)]
    if not folders:
        return {}
    chosen = revision or _put_back_revision(case_path)
    folder = (stages_root(case_path) / chosen) if chosen else folders[-1]
    if not folder.is_dir():
        return {}
    record = _revision_record(folder)
    resolved = {stage: holder for stage, holder in record['inherits'].items()
                if (stages_root(case_path) / holder / stage
                    / 'manifest.json').is_file()}
    for stage in _own_stages(folder):
        resolved[stage] = folder.name
    if revision is None:
        old = _superseded(case_path)
        resolved = {stage: holder for stage, holder in resolved.items()
                    if (holder, stage) not in old}
    return resolved


def _ancestors(stage: str) -> list[str]:
    chain = []
    current = PREDECESSOR.get(stage)
    while current:
        chain.append(current)
        current = PREDECESSOR.get(current)
    return chain


def _target_revision(case_path, stage: str) -> tuple[Path, bool, dict]:
    """``(folder, is_new, inherits)`` for a capture of *stage*."""
    all_dirs = _revision_dirs(case_path)
    populated = [path for path in all_dirs if _own_stages(path)]
    number = int(all_dirs[-1].name[1:]) + 1 if all_dirs else 1
    new = stages_root(case_path) / f'r{number:04d}'
    if not populated:
        return new, True, {}
    current = populated[-1]
    resolved = resolve(case_path)
    if stage == 'blockMesh':
        return new, True, {}
    rank = _stage_rank(stage)
    # A revision that holds a superseded copy is of the run before (DP-8891).
    occupied = (stage in resolved
                or resolved != resolve(case_path, current.name)
                or any(_stage_rank(other) >= rank for other in resolved
                       if other != 'blockMesh'))
    if not occupied:
        return current, False, {}
    inherits = {name: resolved[name] for name in _ancestors(stage)
                if name in resolved}
    return new, True, inherits


# -- admission ------------------------------------------------------------ #

@dataclass(frozen=True)
class AdmissionPolicy:
    quota_bytes: int = DEFAULT_QUOTA_BYTES
    reserve_bytes: int = DEFAULT_RESERVE_BYTES

    def to_dict(self) -> dict:
        return {'quota_bytes': self.quota_bytes,
                'reserve_bytes': self.reserve_bytes}


class _SettingKey:
    """Quacks like ``SettingKey``: the application store reads ``.value``."""

    def __init__(self, value: str):
        self.value = value


def load_policy() -> AdmissionPolicy:
    """The user's quota and reserve, or the defaults when unset/unreadable."""
    try:
        from foammesh.settings.app_settings import AppSettings
        settings = AppSettings()
        quota = settings._get(_SettingKey(QUOTA_SETTING), DEFAULT_QUOTA_BYTES)
        reserve = settings._get(_SettingKey(RESERVE_SETTING),
                                DEFAULT_RESERVE_BYTES)
        return AdmissionPolicy(max(0, int(quota)), max(0, int(reserve)))
    except Exception:                                       # noqa: BLE001
        logger.debug('snapshot admission settings unreadable', exc_info=True)
        return AdmissionPolicy()


def save_policy(policy: AdmissionPolicy) -> AdmissionPolicy:
    from foammesh.settings.app_settings import AppSettings
    settings = AppSettings()
    settings._set(_SettingKey(QUOTA_SETTING), int(policy.quota_bytes))
    settings._set(_SettingKey(RESERVE_SETTING), int(policy.reserve_bytes))
    return policy


def case_usage(case_path) -> dict:
    """What the quota counts, in bytes."""
    case = Path(case_path)
    root = stages_root(case)
    retained = pending = 0
    for folder in _revision_dirs(case):
        for child in folder.iterdir():
            if child.name.endswith('.inputs'):      # links, and edges
                continue
            size = _tree_bytes(child) if child.is_dir() else 0
            if child.name.startswith('.') and '.partial-' in child.name:
                pending += size
            else:
                retained += size
    active = _tree_bytes(case / 'constant' / 'polyMesh')
    undo = _tree_bytes(case / 'foammesh' / 'workflow' / 'pending')
    inputs = _tree_bytes(case / 'foammesh' / 'mesh-snapshots')
    usage = {'retained_stages': retained, 'active_mesh': active,
             'undo': undo, 'stage_inputs': inputs, 'pending_copies': pending}
    usage['total'] = sum(usage.values())
    usage['root'] = str(root)
    return usage


def admit(case_path, incoming_bytes: int, *, policy: AdmissionPolicy | None = None,
          disk_usage=None, essential: bool = False) -> dict:
    """Whether *incoming_bytes* more may be written for this case.

    ``essential`` copies (undo, a stage's input) are not held to the quota --
    refusing them would refuse the operation they protect -- only to the
    free-space reserve.
    """
    policy = policy or load_policy()
    usage = case_usage(case_path)
    disk_usage = disk_usage or shutil.disk_usage
    try:
        free = disk_usage(Path(case_path)).free
    except OSError:
        free = None
    result = {'admitted': True, 'reason': '', 'incoming_bytes': int(incoming_bytes),
              'free_bytes': free, 'usage': usage, 'policy': policy.to_dict()}
    if free is not None and free - incoming_bytes < policy.reserve_bytes:
        result.update(admitted=False, reason='free_space',
                      required_bytes=int(incoming_bytes) + policy.reserve_bytes)
    elif not essential and usage['total'] + incoming_bytes > policy.quota_bytes:
        result.update(admitted=False, reason='quota',
                      required_bytes=usage['total'] + int(incoming_bytes))
    return result


def require_admission(case_path, incoming_bytes: int, *, what: str,
                      policy: AdmissionPolicy | None = None,
                      disk_usage=None) -> dict:
    """:func:`admit` for an essential copy; raises :class:`DiskAdmissionError`."""
    verdict = admit(case_path, incoming_bytes, policy=policy,
                    disk_usage=disk_usage, essential=True)
    if not verdict['admitted']:
        raise DiskAdmissionError(
            f'not enough free disk space to keep {what}; free some space or '
            f'lower the reserve in the settings',
            code='insufficient_disk',
            details={key: verdict.get(key) for key in (
                'reason', 'required_bytes', 'free_bytes', 'policy')})
    return verdict


def step_name(stage) -> str:
    """DP-8733. *stage* as the window names it."""
    from foammesh.core.mesh.mesh_stage import step_name as named
    return named(stage)


def skipped(case_path) -> list[dict]:
    document = _read_json(stages_root(case_path) / 'skipped.json')
    return list(document) if isinstance(document, list) else []


def _record_skip(case_path, entry: dict) -> None:
    entries = skipped(case_path)
    entries.append(entry)
    _write_json(stages_root(case_path) / 'skipped.json', entries[-200:])


def _skip_consequence(case_path, stage: str) -> str:
    after = {'blockMesh': 'castellation', 'castellation': 'snap',
             'snap': 'layers'}.get(stage)
    if after is None:
        return (f'the {step_name(stage)} mesh is only the current one; it is not '
                'available to compare once a later run replaces it')
    nearest = next((name for name in _ancestors(stage)
                    if name in resolve(case_path)), None)
    source = (f'the kept {step_name(nearest)} mesh' if nearest
              else 'the start')
    return (f'running {step_name(after)} again first makes the '
            f'{step_name(stage)} mesh again from {source}, '
            'which takes as long as running it did')


# -- capture -------------------------------------------------------------- #

def recover(case_path) -> list[str]:
    """Finish what a crash interrupted; the names removed or put back.

    Interrupted snapshot copies are removed. An interrupted :func:`restore`
    is rolled back: when the live mesh was moved aside and its replacement
    never moved in, the moved-aside mesh goes back (``active.json`` was not
    written, so the next replay restores again).
    """
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.support.utils import replace_retrying
    removed = []
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    retired = mesh.with_name('polyMesh.replay-retired')
    staging = mesh.with_name('polyMesh.replay-staging')
    if retired.is_dir() and not mesh.exists():
        with mesh_replacement(case_path):                      # DP-7264
            replace_retrying(retired, mesh)
        removed.append('constant/polyMesh (put back)')
    for leftover in (retired, staging):
        if leftover.exists():
            _remove(leftover)
            removed.append(f'constant/{leftover.name}')
    for folder in _revision_dirs(case_path):
        for child in list(folder.iterdir()):
            if child.name.startswith('.') and '.partial-' in child.name:
                _remove(child)
                removed.append(f'{folder.name}/{child.name}')
    return removed


def capture(case_path, stage: str, *, engine_id: str = 'snappy',
            runtime: dict | None = None, policy: AdmissionPolicy | None = None,
            disk_usage=None, cancel=None, fault=None,
            clock=time.monotonic) -> dict:
    """Keep what *stage* just produced; the manifest, or why it was skipped.

    ``fault(point)`` is called at each publication boundary (``copied``,
    ``verified``, ``manifest``, ``published``, ``active``) -- a test hook for
    crash injection. Cancelling raises :class:`SnapshotCancelled` and leaves
    nothing behind.
    """
    case = Path(case_path)
    recover(case)
    sources = mesh_sources(case)
    decomposition = decomposition_state(case)
    base = {'stage': stage, 'engine_id': engine_id,
            'task_id': STAGE_TASKS.get(stage), 'at': _now()}
    if not any(name.startswith('constant/polyMesh/') for name in sources):
        return dict(base, captured=False, skipped=True, reason='no_mesh')
    supersede(case, stage)
    if not decomposition['reconstructed']:
        entry = dict(base, reason='decomposed',
                     consequence='captured when the mesh is reconstructed')
        _record_skip(case, entry)
        return dict(entry, captured=False, skipped=True)
    incoming = sum(path.stat().st_size for path in sources.values())
    verdict = admit(case, incoming, policy=policy, disk_usage=disk_usage)
    if not verdict['admitted']:
        entry = dict(base, reason=verdict['reason'], bytes=incoming,
                     consequence=_skip_consequence(case, stage))
        _record_skip(case, entry)
        return dict(entry, captured=False, skipped=True, admission=verdict)
    folder, is_new, inherits = _target_revision(case, stage)
    resolved_before = resolve(case)
    predecessor = PREDECESSOR.get(stage)
    input_ref = None
    if predecessor and predecessor in (inherits or resolved_before):
        holder = (inherits or resolved_before)[predecessor]
        manifest = read_manifest(case, predecessor, holder)
        input_ref = {'stage': predecessor, 'revision': holder,
                     'digest': (manifest or {}).get('digest')}
    if is_new:
        folder.mkdir(parents=True, exist_ok=True)
        _write_json(folder / 'revision.json', {
            'schema_version': SCHEMA_VERSION, 'revision': folder.name,
            'inherits': inherits, 'created_at': _now()})
    target = folder / stage
    if target.exists():
        raise SnapshotError(f'{folder.name}/{stage} is already kept and is '
                            'never rewritten', code='snapshot_exists')
    staging = folder / f'.{stage}.partial-{uuid.uuid4().hex[:12]}'
    started = clock()
    try:
        files = {}
        for name, path in sources.items():
            size, digest = _copy_hashing(path, staging / name, cancel)
            files[name] = [size, digest]
        if fault:
            fault('copied')
        copied = clock()
        for name, (size, digest) in files.items():
            if _hash_file(staging / name, cancel) != digest:
                raise SnapshotError(f'the copy of {name} does not match the mesh',
                                    code='verify_failed', details={'file': name})
        if fault:
            fault('verified')
        verified = clock()
        manifest = {
            'schema_version': SCHEMA_VERSION, 'revision': folder.name,
            'stage': stage, 'task_id': STAGE_TASKS.get(stage),
            'engine_id': engine_id, 'runtime': dict(runtime or {}),
            'input': input_ref,
            'settings_fingerprint': settings_fingerprint(case, stage),
            'decomposition': decomposition,
            'files': files, 'bytes': incoming, 'digest': files_digest(files),
            'mesh_identity': _live_identity(case),
            'captured_at': _now(),
            'copy_seconds': round(copied - started, 3),
            'verify_seconds': round(verified - copied, 3),
        }
        _write_json(staging / 'manifest.json', manifest)
        (staging / 'case.foam').write_bytes(b'')
        if fault:
            fault('manifest')
        replace_retrying(staging, target)
    except BaseException:
        _remove(staging)
        raise
    stage_inputs.keep(case, stages_root(case), folder.name, stage)
    if fault:
        fault('published')
    _write_json(stages_root(case) / 'active.json', {
        'revision': folder.name, 'stage': stage, 'digest': manifest['digest'],
        'mesh_identity': manifest['mesh_identity'], 'at': _now()})
    if fault:
        fault('active')
    try:
        pruned = prune(case)
    except Exception:  # noqa: BLE001 - pruning never fails a capture
        logger.exception('could not prune superseded stage snapshots')
        pruned = []
    return dict(manifest, captured=True, skipped=False, path=str(target),
                pruned=pruned)


#: Plan 50 IP17 (DP-6303). A stage kept as the processor cases a parallel run
#: left, not gathered: the case files ``reconstructPar -case <snapshot>``
#: needs beside them, so the snapshot folder can be gathered where it lies.
DECOMPOSED = 'decomposed'
_GATHER_CASE_FILES = ('system/controlDict', 'system/decomposeParDict')


def _owner_cells(poly_mesh: Path) -> int | None:
    """``nCells`` from the note OpenFOAM writes in ``owner`` (header only)."""
    import re
    for name in ('owner', 'owner.gz'):
        path = poly_mesh / name
        if not path.is_file():
            continue
        try:
            if name.endswith('.gz'):
                import gzip
                with gzip.open(path, 'rt', encoding='utf-8',
                               errors='replace') as handle:
                    head = handle.read(4096)
            else:
                with path.open(encoding='utf-8', errors='replace') as handle:
                    head = handle.read(4096)
        except OSError:
            return None
        found = re.search(r'nCells\s*:\s*(\d+)', head)
        return int(found.group(1)) if found else None
    return None


def decomposed_sources(case_path, ranks: int) -> dict[str, Path]:
    """What a parallel stage produced, as the processor cases hold it.

    ``{case-relative posix path: file}``: every ``processor<N>/constant/
    polyMesh`` file and level field, the two dictionaries a gather reads, and
    the size of a level 0 cell, which is in the case root alone (DP-7800).
    Empty when a rank is missing its mesh.
    """
    case = Path(case_path)
    sources: dict[str, Path] = {}
    for rank in range(int(ranks)):
        processor = case / f'processor{rank}'
        mesh = processor / 'constant' / 'polyMesh'
        if not (mesh / 'boundary').is_file() and not (
                mesh / 'boundary.gz').is_file():
            return {}
        for path in sorted(mesh.rglob('*')):
            if path.is_file():
                sources[path.relative_to(case).as_posix()] = path
        for name in LEVEL_FIELDS:
            for candidate in (processor / '0' / name,
                              processor / '0' / f'{name}.gz'):
                if candidate.is_file():
                    sources[candidate.relative_to(case).as_posix()] = candidate
    for name in _GATHER_CASE_FILES:
        path = case / name
        if path.is_file():
            sources[name] = path
    # DP-7800. Beside the folder the gather writes; :func:`adopt_gathered`
    # puts it in.
    level0 = _level0_edge_file(case / 'constant' / 'polyMesh')
    if level0 is not None:
        sources[f'constant/{level0.name}'] = level0
    return sources


def is_decomposed(case_path, stage: str, revision: str | None = None) -> bool:
    """Whether that kept stage is still the processor cases (not gathered)."""
    manifest = read_manifest(case_path, stage, revision)
    return bool(manifest and manifest.get('layout') == DECOMPOSED)


def capture_decomposed(case_path, stage: str, *, ranks: int,
                       engine_id: str = 'snappy', runtime: dict | None = None,
                       policy: AdmissionPolicy | None = None, disk_usage=None,
                       cancel=None, clock=time.monotonic) -> dict:
    """Keep a parallel stage as its processor cases, without gathering it.

    Plan 50 IP17 (DP-6303). A parallel Run to end used to gather after
    Castellation and after Snap only so each could be kept, which cost two
    ``reconstructPar`` runs on every run. The processor meshes are copied
    instead -- the same bytes a gather would write, give or take the
    processor patches -- and gathered only when something reads the stage
    (:func:`gather_if_needed`). ``active.json`` is not written: the case root
    is not this stage's result.
    """
    case = Path(case_path)
    recover(case)
    base = {'stage': stage, 'engine_id': engine_id,
            'task_id': STAGE_TASKS.get(stage), 'at': _now(),
            'layout': DECOMPOSED}
    sources = decomposed_sources(case, ranks)
    if not sources:
        return dict(base, captured=False, skipped=True, reason='no_mesh')
    supersede(case, stage)
    cells = 0
    for rank in range(int(ranks)):
        counted = _owner_cells(case / f'processor{rank}' / 'constant'
                               / 'polyMesh')
        if counted is None:
            cells = None
            break
        cells += counted
    incoming = sum(path.stat().st_size for path in sources.values())
    verdict = admit(case, incoming, policy=policy, disk_usage=disk_usage)
    if not verdict['admitted']:
        entry = dict(base, reason=verdict['reason'], bytes=incoming,
                     consequence=_skip_consequence(case, stage))
        _record_skip(case, entry)
        return dict(entry, captured=False, skipped=True, admission=verdict)
    folder, is_new, inherits = _target_revision(case, stage)
    resolved_before = resolve(case)
    predecessor = PREDECESSOR.get(stage)
    input_ref = None
    if predecessor and predecessor in (inherits or resolved_before):
        holder = (inherits or resolved_before)[predecessor]
        manifest = read_manifest(case, predecessor, holder)
        input_ref = {'stage': predecessor, 'revision': holder,
                     'digest': (manifest or {}).get('digest')}
    if is_new:
        folder.mkdir(parents=True, exist_ok=True)
        _write_json(folder / 'revision.json', {
            'schema_version': SCHEMA_VERSION, 'revision': folder.name,
            'inherits': inherits, 'created_at': _now()})
    target = folder / stage
    if target.exists():
        raise SnapshotError(f'{folder.name}/{stage} is already kept and is '
                            'never rewritten', code='snapshot_exists')
    staging = folder / f'.{stage}.partial-{uuid.uuid4().hex[:12]}'
    started = clock()
    try:
        files = {}
        for name, path in sources.items():
            size, digest = _copy_hashing(path, staging / name, cancel)
            files[name] = [size, digest]
        copied = clock()
        (staging / 'constant').mkdir(parents=True, exist_ok=True)
        manifest = {
            'schema_version': SCHEMA_VERSION, 'revision': folder.name,
            'stage': stage, 'task_id': STAGE_TASKS.get(stage),
            'engine_id': engine_id, 'runtime': dict(runtime or {}),
            'input': input_ref,
            'settings_fingerprint': settings_fingerprint(case, stage),
            'decomposition': decomposition_state(case),
            'layout': DECOMPOSED, 'ranks': int(ranks), 'cells': cells,
            'files': files, 'bytes': incoming, 'digest': files_digest(files),
            'mesh_identity': None,
            'captured_at': _now(),
            'copy_seconds': round(copied - started, 3),
            # Hashed while copied; the copy is not read back a second time.
            'verify_seconds': 0.0,
        }
        _write_json(staging / 'manifest.json', manifest)
        (staging / 'case.foam').write_bytes(b'')
        replace_retrying(staging, target)
    except BaseException:
        _remove(staging)
        raise
    stage_inputs.keep(case, stages_root(case), folder.name, stage)
    try:
        pruned = prune(case)
    except Exception:  # noqa: BLE001 - pruning never fails a capture
        logger.exception('could not prune superseded stage snapshots')
        pruned = []
    return dict(manifest, captured=True, skipped=False, path=str(target),
                pruned=pruned)


def adopt_gathered(case_path, stage: str, revision: str) -> dict:
    """Make a decomposed snapshot the gathered one ``reconstructPar`` wrote.

    Plan 50 IP17 (DP-6303). Called once ``reconstructPar -constant -case
    <snapshot>`` has written ``constant/polyMesh`` in the snapshot folder. The
    gathered mesh must hold every cell the processor cases did; then it is
    hashed into a new manifest (written atomically) and the processor copies
    go. On a refusal the gathered files go instead and the snapshot stays
    decomposed. Returns the new manifest.
    """
    case = Path(case_path)
    folder = stages_root(case) / revision / stage
    manifest = read_manifest(case, stage, revision)
    if manifest is None:
        raise SnapshotError(f'the kept {step_name(stage)} mesh is missing',
                            code='snapshot_missing')
    if manifest.get('layout') != DECOMPOSED:
        return manifest
    mesh = folder / 'constant' / 'polyMesh'
    gathered = _owner_cells(mesh) if mesh.is_dir() else None
    expected = manifest.get('cells')
    if (not mesh.is_dir() or not ((mesh / 'owner').is_file()
                                  or (mesh / 'owner.gz').is_file())
            or (expected is not None and gathered is not None
                and int(gathered) != int(expected))):
        _remove(mesh)
        raise SnapshotError(
            f'the joined {step_name(stage)} mesh does not hold the '
            f'{expected} cells of its parts', code='gather_incomplete',
            details={'gathered_cells': gathered, 'processor_cells': expected})
    from foammesh.core.mesh.mesh_preview import cut_mesh_sentence
    cut = cut_mesh_sentence(mesh)                              # DP-8877
    if cut:
        _remove(mesh)
        raise SnapshotError(cut, code='gather_incomplete')
    carry_level0_edge(folder / 'constant', mesh)               # DP-7800
    files = {}
    sources = {path.relative_to(folder).as_posix(): path
               for path in sorted(mesh.rglob('*')) if path.is_file()}
    zero = folder / '0'
    for name in LEVEL_FIELDS:
        for candidate in (zero / name, zero / f'{name}.gz'):
            if candidate.is_file():
                sources[candidate.relative_to(folder).as_posix()] = candidate
    for name, path in sources.items():
        files[name] = [path.stat().st_size, _hash_file(path)]
    adopted = dict(manifest, layout='reconstructed', files=files,
                   bytes=sum(size for size, _digest in files.values()),
                   digest=files_digest(files),
                   decomposed_digest=manifest.get('digest'),
                   gathered_at=_now())
    partial = folder / 'manifest.json.partial'
    _write_json(partial, adopted)
    replace_retrying(partial, folder / 'manifest.json')
    for processor in sorted(folder.glob('processor[0-9]*')):
        _remove(processor)
    level0 = _level0_edge_file(folder / 'constant')
    if level0 is not None:
        _remove(level0)
    return adopted


#: Plan 50 IP17. ``{case key: async gatherer(stage, revision)}``: who gathers
#: a decomposed kept stage for this case (the facade, which runs OpenFOAM).
_GATHERERS: dict[str, object] = {}


def register_gatherer(case_path, gatherer) -> None:
    """Name the coroutine function that gathers a kept stage of this case."""
    if gatherer is None:
        _GATHERERS.pop(_case_key(case_path), None)
    else:
        _GATHERERS[_case_key(case_path)] = gatherer


async def gather_if_needed(case_path, stage: str,
                           revision: str | None = None) -> bool:
    """Gather that kept stage first if it is still decomposed (IP17).

    ``True`` when a gather ran. Raises :class:`SnapshotError`
    (``not_gathered``) when it is decomposed and nothing in this process can
    gather it, and whatever the gatherer raises when the gather fails.
    """
    holder = revision or resolve(case_path).get(stage)
    if not holder or not is_decomposed(case_path, stage, holder):
        return False
    gatherer = _GATHERERS.get(_case_key(case_path))
    if gatherer is None:
        raise SnapshotError(
            f'the kept {step_name(stage)} mesh is still in parts, one for '
            'each core, and cannot be joined here', code='not_gathered',
            details={'stage': stage, 'revision': holder})
    await gatherer(stage, holder)
    return True


#: How many superseded copies of a stage :func:`prune` leaves (DP-1204):
#: the one the newest copy replaced, so a re-run can be compared with it.
SUPERSEDED_KEPT = 1


_PINS: dict[str, frozenset] = {}


def set_pins(case_path, pairs) -> None:
    """Keep these ``(revision, stage)`` snapshots while the history names them.

    UXD7. Undo of a stage run goes back to the snapshot the run replaced, and
    redo to the one it made; :func:`prune` must not remove either while the
    undo history can still reach it. The facade replaces the whole set
    whenever the history changes, so an entry that falls off it is released.
    """
    key = _case_key(case_path)
    pairs = frozenset((str(revision), str(stage)) for revision, stage in pairs)
    if pairs:
        _PINS[key] = pairs
    else:
        _PINS.pop(key, None)


def _referenced(case_path) -> set[tuple[str, str]]:
    """Every ``(revision, stage)`` something still reads.

    The newest revision's whole resolution (the stages a replay restores
    from), every revision's ``inherits`` (a kept stage's input), and
    ``active.json`` (the snapshot the live mesh is a copy of).
    """
    case = Path(case_path)
    keep = {(holder, stage) for stage, holder in resolve(case).items()}
    keep.update(_PINS.get(_case_key(case), ()))
    for folder in _revision_dirs(case):
        keep.update((holder, stage) for stage, holder in
                    _revision_record(folder)['inherits'].items())
    record = active(case)
    if record and record.get('revision') and record.get('stage'):
        keep.add((str(record['revision']), str(record['stage'])))
    # Plan 50 IP16 (DP-6300). A recovery point that reads a kept stage
    # instead of copying it holds that stage for as long as it is kept.
    try:
        from foammesh.core.mesh.recovery import MeshRecoveryService
        keep.update(MeshRecoveryService().referenced_stages(case))
    except OSError:
        logger.debug('recovery references unreadable', exc_info=True)
    # DP-8630. The finished mesh a run is at work over.
    earlier = _read_json(case / 'foammesh' / 'earlier-mesh.json')
    if isinstance(earlier, dict) and earlier.get('stage'):
        keep.add((str(earlier.get('revision')), str(earlier['stage'])))
    return keep


def prune(case_path) -> list[str]:
    """Remove superseded snapshots; ``['rNNNN/<stage>', ...]`` removed.

    DP-1204. Every re-run started a revision and nothing was ever removed, so
    a case grew by a whole mesh per edit until the quota began skipping the
    stages a replay needs. Conservative: a stage folder goes only when more
    than :data:`SUPERSEDED_KEPT` *newer* revisions hold the same stage
    themselves -- the newest copy and the one it replaced stay, so "Compare
    stages" can still show a stage as it was before its last re-run (UF11) --
    and nothing references it (:func:`_referenced`: the newest revision's
    stages, any ``inherits``, the live mesh's ``active.json``). An older revision left with no stage of its
    own, that nothing inherits from, goes too; the newest revision folder is
    never removed, so revision numbers keep counting up. The unlock undo
    keeps its own copy of the mesh, never a snapshot, so it is not affected.
    """
    case = Path(case_path)
    folders = _revision_dirs(case)
    if len(folders) < 2:
        return []
    keep = _referenced(case)
    newer_holds: dict[str, int] = {}
    removed = []
    for folder in reversed(folders):
        own = _own_stages(folder)
        for stage in own:
            if (newer_holds.get(stage, 0) > SUPERSEDED_KEPT
                    and (folder.name, stage) not in keep):
                _remove(folder / stage)
                if not (folder / stage).exists():
                    removed.append(f'{folder.name}/{stage}')
                    (folder / f'{stage}.documents.json').unlink(missing_ok=True)
                    (folder / f'{stage}.strips.json').unlink(missing_ok=True)
                    _remove(folder / f'{stage}.check')          # DP-7975
                    _remove(folder / f'{stage}.inputs')         # DP-8935
        for stage in own:
            newer_holds[stage] = newer_holds.get(stage, 0) + 1
    inherited_from = {holder for holder, _stage in keep}
    for folder in folders[:-1]:
        if (not _own_stages(folder) and folder.name not in inherited_from
                and not any(path.name.startswith('.')
                            for path in folder.iterdir())):
            _remove(folder)
    return removed


# -- reading (UF11) ------------------------------------------------------- #

def read_manifest(case_path, stage: str, revision: str | None = None) -> dict | None:
    holder = revision or resolve(case_path).get(stage)
    if not holder:
        return None
    manifest = _read_json(stages_root(case_path) / holder / stage / 'manifest.json')
    return manifest if isinstance(manifest, dict) else None


def list_revisions(case_path) -> list[dict]:
    revisions = []
    for folder in _revision_dirs(case_path):
        own = _own_stages(folder)
        if not own:
            continue
        record = _revision_record(folder)
        revisions.append({'revision': folder.name, 'stages': own,
                          'inherits': record['inherits'],
                          'created_at': record['created_at']})
    return revisions


def list_stages(case_path, revision: str | None = None) -> list[dict]:
    resolved = resolve(case_path, revision)
    listed = []
    for stage in sorted(resolved, key=_stage_rank):
        holder = resolved[stage]
        folder = stages_root(case_path) / holder / stage
        manifest = read_manifest(case_path, stage, holder) or {}
        listed.append({'stage': stage, 'revision': holder, 'path': str(folder),
                       'mesh_path': str(folder / 'constant' / 'polyMesh'),
                       'layout': manifest.get('layout') or 'reconstructed',
                       'bytes': manifest.get('bytes'),
                       'captured_at': manifest.get('captured_at'),
                       'input': manifest.get('input'),
                       'digest': manifest.get('digest')})
    return listed


def stage_mesh_path(case_path, stage: str, revision: str | None = None) -> Path | None:
    holder = revision if revision and (
        stages_root(case_path) / revision / stage).is_dir() else (
        resolve(case_path, revision).get(stage))
    if not holder:
        return None
    path = stages_root(case_path) / holder / stage / 'constant' / 'polyMesh'
    return path if path.is_dir() else None


def verify(case_path, stage: str, revision: str | None = None, *,
           cancel=None) -> dict:
    """Re-hash a snapshot against its manifest."""
    holder = revision or resolve(case_path).get(stage)
    manifest = read_manifest(case_path, stage, holder)
    if manifest is None:
        return {'ok': False, 'missing': True, 'stage': stage, 'revision': holder}
    folder = stages_root(case_path) / holder / stage
    mismatched, missing = [], []
    for name, (size, digest) in manifest['files'].items():
        path = folder / name
        if not path.is_file():
            missing.append(name)
        elif path.stat().st_size != size or _hash_file(path, cancel) != digest:
            mismatched.append(name)
    return {'ok': not (mismatched or missing), 'stage': stage,
            'revision': holder, 'mismatched': mismatched, 'missing': missing}


def active(case_path) -> dict | None:
    document = _read_json(stages_root(case_path) / 'active.json')
    return document if isinstance(document, dict) else None


def mark_no_mesh(case_path) -> None:
    """DP-7918. The case has no mesh; the snapshots stay, for the history."""
    _write_json(stages_root(case_path) / 'active.json',
                {'no_mesh': True, 'at': _now()})


def put_back_active(case_path, record: dict | None, *,
                    inputs_stay: bool = False) -> None:
    """DP-7958. The mesh *record* spoke of is the case's again."""
    path = stages_root(case_path) / 'active.json'
    if record and (record.get('no_mesh') or read_manifest(
            case_path, str(record.get('stage')),
            str(record.get('revision'))) is not None):
        _write_json(path, record)
        if record.get('revision') and record.get('stage'):
            _is_current_again(case_path, str(record['stage']),
                              str(record['revision']),
                              inputs_stay=inputs_stay)
    else:
        path.unlink(missing_ok=True)


def adopt_restored(case_path, stage: str, revision: str) -> None:
    """DP-7958. *Restore previous mesh* has put a kept stage in the case.

    The level fields beside its mesh and ``active.json`` follow, as they do
    when :func:`restore` puts it there: the next run went on taking the case's
    mesh for the replaced one, and its Undo came back to that.
    """
    case = Path(case_path)
    manifest = read_manifest(case, stage, revision)
    if manifest is None:
        put_back_active(case, None)
        return
    _put_back_level_fields(case, stages_root(case) / revision / stage,
                           manifest)
    _write_json(stages_root(case) / 'active.json', {
        'revision': revision, 'stage': stage, 'digest': manifest['digest'],
        'mesh_identity': _live_identity(case), 'at': _now(),
        'restored': True})
    _is_current_again(case, stage, revision)


def made_at(case_path, stage: str, revision: str) -> str:
    """When the kept mesh of *stage* was made; '' when that is not known."""
    return str((read_manifest(case_path, stage, revision) or {}).get(
        'captured_at') or '')


def _put_back_level_fields(case: Path, folder: Path, manifest: dict,
                           cancel=None) -> None:
    zero = case / '0'
    for name in LEVEL_FIELDS:
        for candidate in (zero / name, zero / f'{name}.gz'):
            if candidate.is_file():
                candidate.unlink()
    for name in manifest['files']:
        if name.startswith('0/'):
            _copy_hashing(folder / name, case / name, cancel)


def settle_active(case_path) -> None:
    """As a run starts: is the mesh ``active.json`` names still there?

    DP-7918. An unlock and a reset of the base grid delete the mesh and leave
    the record, so the Undo of the next run brought the deleted mesh back into
    a case whose geometry had changed. A mesh that was imported or made by
    Gmsh since then is not the snapshot's either.

    DP-7968. Once, before anything of the run has moved the mesh: asked before
    each program of it, the gather had the mesh aside, and Undo of the stage
    it gathered took the mesh of the case away.
    """
    from foammesh.core.mesh import mesh_stage, parked_mesh
    parked_mesh.put_back(case_path)
    record = active(case_path)
    if not record:
        return
    if not _live_identity(case_path):
        if not record.get('no_mesh'):
            mark_no_mesh(case_path)
    elif record.get('no_mesh') or mesh_stage.made_elsewhere(case_path):
        (stages_root(case_path) / 'active.json').unlink(missing_ok=True)


def base_grid_is_live(case_path) -> bool:
    """Plan 50 IP1 (DP-6224). Whether ``constant/polyMesh`` is the base grid.

    Read from this case's own records -- ``active.json`` and the snappy
    publications -- by :func:`foammesh.core.mesh.presentation.base_grid_on_screen`;
    see there for the rule. Cheap: five ``stat`` calls and two small files.
    Any failure answers ``False`` (the mesh is drawn as every other stage's).
    """
    from foammesh.core.mesh.presentation import base_grid_on_screen
    try:
        case = Path(case_path)
        live = _live_identity(case)
        if not live:
            return False
        document = _read_json(
            case / 'foammesh' / 'workflow' / 'snappy-publications.json')
        publications = (document.get('publications')
                        if isinstance(document, dict) else None)
        return base_grid_on_screen(live, active(case), publications)
    except Exception:                                       # noqa: BLE001
        logger.debug('base grid not decided for %s', case_path, exc_info=True)
        return False


def live_kept_stage(case_path) -> tuple[str, str] | None:
    """``(revision, stage)`` of the kept snapshot the live mesh is a copy of.

    Plan 50 IP16 (DP-6300). Read from ``active.json`` and the cheap mesh
    identity (names, sizes, mtimes): a write to the live mesh since the copy
    -- a patch rename, a transform -- answers ``None``. A snapshot whose mesh
    is not gathered (kept decomposed) answers ``None`` too.
    """
    record = active(case_path)
    if not record or not record.get('stage') or not record.get('revision'):
        return None
    stage, revision = str(record['stage']), str(record['revision'])
    if not live_mesh_is(case_path, stage, revision):
        return None
    manifest = read_manifest(case_path, stage, revision)
    if (manifest is None or manifest.get('digest') != record.get('digest')
            or stage_mesh_path(case_path, stage, revision) is None):
        return None
    return revision, stage


def live_mesh_is(case_path, stage: str, revision: str) -> bool:
    """Whether the live mesh is still the copy of that snapshot (cheap)."""
    record = active(case_path)
    return bool(record and record.get('stage') == stage
                and record.get('revision') == revision
                and record.get('mesh_identity')
                and record.get('mesh_identity') == _live_identity(case_path))


# -- replay --------------------------------------------------------------- #

def plan_replay(case_path, stage: str, *, valid_stages=None) -> dict:
    """Where *stage* must start from, so it never runs on its own output.

    ``valid_stages`` are the stages whose published result still stands (the
    workflow graph knows; an edited stage is not valid). Returns
    ``{stage, input, restore: {stage, revision} | None, regenerate: [...],
    live_is_input: bool}``: restore that snapshot, then run ``regenerate`` in
    order, then *stage*. ``blockMesh`` needs nothing.
    """
    predecessor = PREDECESSOR.get(stage)
    plan = {'stage': stage, 'input': predecessor, 'restore': None,
            'regenerate': [], 'live_is_input': False}
    if predecessor is None:
        return plan
    valid = None if valid_stages is None else set(valid_stages)
    resolved = resolve(case_path)
    chain = [predecessor, *_ancestors(predecessor)]
    regenerate = []
    for name in chain:
        holder = resolved.get(name)
        if holder and (valid is None or name in valid):
            plan['restore'] = {'stage': name, 'revision': holder}
            plan['live_is_input'] = (name == predecessor
                                     and live_mesh_is(case_path, name, holder))
            break
        regenerate.insert(0, name)
    plan['regenerate'] = regenerate
    return plan


def restore(case_path, stage: str, revision: str, *, cancel=None,
            policy: AdmissionPolicy | None = None,
            disk_usage=None, fault=None, inputs_stay: bool = False) -> dict:
    """Make the live mesh an exact copy of a kept snapshot (verified first).

    ``fault('retired')`` fires after the live mesh is moved aside and before
    the copy moves in -- the one boundary :func:`recover` must roll back.
    """
    case = Path(case_path)
    if is_decomposed(case, stage, revision):
        # Plan 50 IP17. Gathered first, by :func:`gather_if_needed`.
        raise SnapshotError(
            f'the kept {step_name(stage)} mesh is still in parts, one for '
            'each core; they are joined before it is put back', code='not_gathered',
            details={'stage': stage, 'revision': revision})
    checked = verify(case, stage, revision, cancel=cancel)
    if not checked['ok']:
        raise SnapshotError(f'the kept {step_name(stage)} mesh is damaged',
                            code='snapshot_damaged', details=checked)
    manifest = read_manifest(case, stage, revision)
    require_admission(case, int(manifest.get('bytes') or 0),
                      what=f'the {step_name(stage)} mesh this step starts from',
                      policy=policy, disk_usage=disk_usage)
    folder = stages_root(case) / revision / stage
    mesh = case / 'constant' / 'polyMesh'
    staging = mesh.with_name('polyMesh.replay-staging')
    _remove(staging)
    try:
        for name in manifest['files']:
            if name.startswith('constant/polyMesh/'):
                _copy_hashing(folder / name,
                              staging / name[len('constant/polyMesh/'):], cancel)
    except BaseException:
        _remove(staging)
        raise
    retired = mesh.with_name('polyMesh.replay-retired')
    _remove(retired)
    from foammesh.core.case.project_files import mesh_replacement
    from foammesh.support.utils import replace_retrying
    with mesh_replacement(case):                               # DP-7264
        if mesh.exists():
            replace_retrying(mesh, retired)
        if fault:
            fault('retired')
        try:
            replace_retrying(staging, mesh)
        except OSError:
            if retired.is_dir() and not mesh.exists():
                replace_retrying(retired, mesh)
            raise
    _remove(retired)
    _put_back_level_fields(case, folder, manifest, cancel)
    _write_json(stages_root(case) / 'active.json', {
        'revision': revision, 'stage': stage, 'digest': manifest['digest'],
        'mesh_identity': _live_identity(case), 'at': _now(),
        'restored': True})
    _is_current_again(case, stage, revision, inputs_stay=inputs_stay)
    return {'stage': stage, 'revision': revision, 'bytes': manifest['bytes']}
