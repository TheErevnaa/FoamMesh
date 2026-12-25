"""The mesh of a case belongs to the mesher that made it (DP-7874).

Each mesher keeps its own steps, but a case has one mesh, one set of quality
results and one list of runs. A change of the mesher left them where they
were: back on Gmsh after a snappyHexMesh run, the steps and the verdict were
those of the Gmsh mesh, while the window drew, and Export wrote, the
snappyHexMesh one, and SU2, MSH and CGNS were not available.

So a change of the mesher sets the results of the old one aside, under
``foammesh/mesher/<mesher>/``, and brings back what the new one made before::

    foammesh/mesher/current.json        whose results are in the case
    foammesh/mesher/<mesher>/files/     its results, at their own places
    foammesh/mesher/<mesher>/kept.json  written last: all of it is there

It is done by renaming, so it costs neither time nor space, and every step
can be taken again after a crash. A mesher whose steps say done, but whose
mesh is not there, has its mesh steps to do again.

An external mesh is no mesher's: it stays in the case.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import yaml

from foammesh.support import long_paths
from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

ROOT = Path('foammesh') / 'mesher'
CURRENT = 'current.json'
KEPT = 'kept.json'
FILES = 'files'
SETTINGS = 'settings.yaml'
#: What says that a run is set aside with its mesher, in its manifest.
RUN_MARK = 'mesher-'

#: What a mesher's run leaves in the case beside its run folders. The kept
#: stages stay: each names the stage it is of, and Undo reads them.
RESULTS = (
    'constant/polyMesh',
    'foammesh/quality',
    'foammesh/surface_intent',
    'foammesh/recovery',
    'foammesh/workflow/pending',
    'foammesh/workflow/undo.json',
    'foammesh/mesh-state.json',
    'foammesh/mesh-stage.json',
    'foammesh/mesh-behind.json',
    'foammesh/earlier-mesh.json',
    'foammesh/pipeline-resume.json',
    'foammesh/pending-gather.json',
    'foammesh/decomposition.json',
)
#: The record of the mesh in ``project.json``.
_MESH_RECORD = ('workflow', 'mesh_origin', 'artifact_state',
                'mesh_fingerprint', 'authored_workflow_suspended')
#: What its ``provenance`` says of the mesh, beside the project it is in.
_MESH_PROVENANCE = ('generated_by', 'adopted_by', 'last_mesh_mutation',
                    'mesh_transform')


def mesher_folder(case_path, engine_id: str) -> Path:
    return Path(case_path) / ROOT / engine_id


def mesher_in_place(case_path) -> str:
    """The mesher whose results the case holds; '' when nothing says so."""
    document = _read(Path(case_path) / ROOT / CURRENT)
    return str(document.get('engine_id') or '')


def set_aside(case_path) -> tuple[str, ...]:
    """The meshers whose results are set aside in the case."""
    root = Path(case_path) / ROOT
    if not root.is_dir():
        return ()
    return tuple(sorted(item.name for item in root.iterdir()
                        if (item / KEPT).is_file()))


def follow(case_path, engine_id: str, *, before: str = '',
           settings: dict | None = None, geometry: str = '') -> dict | None:
    """Give the case the results of *engine_id*; None when it has them.

    *before* is the mesher the case had when nothing recorded one, and
    *settings* and *geometry* are what the case was set to with it. Returns
    ``{'moved', 'settings', 'geometry'}``: whether anything in the case
    changed, and what the results brought back were made with. Call it on a
    worker thread, or on the event loop when no run and no pack goes on.
    """
    case = Path(case_path)
    before = mesher_in_place(case) or before
    own = mesher_folder(case, engine_id)
    if before == engine_id and not own.exists():
        return None
    from foammesh.core.case.project_files import mesh_replacement
    found: dict = {'moved': False, 'settings': None, 'geometry': ''}
    with mesh_replacement(case):
        if _is_external(case):
            _forget(own)
            _record_current(case, engine_id)
            found['moved'] = _to_do_again(case, engine_id)
            return found
        try:
            if before and before != engine_id:
                found['moved'] = _leave(case, before, settings, geometry)
        except OSError:
            # A file of the mesh is in use. The mesh stays, and the steps of
            # the new mesher say that it is not theirs.
            logger.warning('the results of %s could not be set aside', before,
                           exc_info=True)
            _put_back(case, before)
            _forget(own)
            _record_current(case, engine_id)
            _to_do_again(case, engine_id)
            found['moved'] = True
            return found
        if own.exists():
            kept = _read(own / KEPT)
            _put_back(case, engine_id)
            found.update(moved=True, geometry=str(kept.get('geometry') or ''),
                         settings=kept.get('settings'))
        elif _to_do_again(case, engine_id):
            found['moved'] = True
        if found['moved'] or (case / ROOT / CURRENT).is_file():
            _record_current(case, engine_id)
    return found


# -- leaving and coming back ---------------------------------------------- #

def _results(case: Path) -> list[str]:
    return [name for name in RESULTS if (case / name).exists()] + sorted(
        item.name for item in case.glob('processor[0-9]*') if item.is_dir())


def no_room(case_path, engine_id: str) -> str:
    """DP-8183. Why the results of *engine_id* cannot be set aside in the
    case, in plain words; '' when they can. A file renamed to a longer path
    than Windows allows is there and cannot be read: no Save after it."""
    if not long_paths.limited():
        return ''
    case = Path(case_path)
    files = mesher_folder(case, engine_id) / FILES
    longest = max((len(os.path.join(folder, one)) - len(str(case))
                   for name in _results(case)
                   for folder, _folders, held in os.walk(case / name)
                   for one in held), default=0)
    if len(str(files)) + longest <= long_paths.FILE_LIMIT:
        return ''
    return long_paths.no_room(case)


def _leave(case: Path, engine_id: str, settings, geometry: str) -> bool:
    """Set the results of *engine_id* aside; whether it had any."""
    from foammesh.core.gmsh.manifest import run_documents, _mark_run
    from foammesh.support.utils import rename_retrying
    names = _results(case)
    runs = [(root, document) for root, document in run_documents(case)
            if not document.get('discarded')]
    folder = mesher_folder(case, engine_id)
    if not names and not runs:
        return folder.exists()
    refused = no_room(case, engine_id)
    if refused:
        raise OSError(refused)                                  # DP-8183
    folder.mkdir(parents=True, exist_ok=True)
    record = _mesh_record(case)
    for name in names:
        target = folder / FILES / name
        target.parent.mkdir(parents=True, exist_ok=True)
        rename_retrying(case / name, target)
    for root, document in runs:
        document['discarded'] = {'operation_id': RUN_MARK + engine_id}
        _mark_run(root, document)
    _write(folder / KEPT, {
        'engine_id': engine_id, 'record': record, 'geometry': geometry,
        'settings': None if settings is None
        else yaml.dump(settings, Dumper=getattr(yaml, 'CDumper', yaml.Dumper)),
    })
    _record_current(case, '')
    return True


def _put_back(case: Path, engine_id: str) -> None:
    """The results of *engine_id* are those of the case again."""
    from foammesh.core.gmsh.manifest import restore_runs
    from foammesh.support.utils import rename_retrying
    folder = mesher_folder(case, engine_id)
    files = folder / FILES
    for name in (*RESULTS, *sorted(
            item.name for item in files.glob('processor[0-9]*'))):
        if not (files / name).exists() or (case / name).exists():
            continue
        (case / name).parent.mkdir(parents=True, exist_ok=True)
        rename_retrying(files / name, case / name)
    restore_runs(case, RUN_MARK + engine_id)
    record = _read(folder / KEPT).get('record')
    if isinstance(record, dict):
        _write_mesh_record(case, record)
    _forget(folder)


def _forget(folder: Path) -> None:
    from foammesh.support.utils import discard_tree
    if folder.exists():
        # Without the record first: what is left of it is never put back.
        (folder / KEPT).unlink(missing_ok=True)
        discard_tree(folder)


# -- the steps of a mesher whose mesh is not there ------------------------- #

def _to_do_again(case: Path, engine_id: str) -> bool:
    """The mesh steps *engine_id* has done are to be done again; whether
    there were any."""
    from foammesh.core.workflow.task_state_store import (
        EngineTaskStateStore, _PUBLISHED_STATES)
    from .registry import ENGINE_REGISTRY
    if engine_id not in ENGINE_REGISTRY.ids():
        return False
    descriptor = ENGINE_REGISTRY.get(engine_id).workflow_descriptor()
    store = EngineTaskStateStore(case, descriptor)
    if not store.path.is_file():
        return False
    graph = store.load()
    first = next((task.task_id for task in descriptor.ordered_tasks()
                  if task.run_gated and task.engine_stage
                  and graph.state(task.task_id) in _PUBLISHED_STATES), None)
    if first is None:
        return False
    if first in store.locked_steps(graph):
        store.unlock(first, operation_id=RUN_MARK + engine_id)
    else:
        graph.invalidate(first, include_self=True)
        store.save(graph)
    return True


# -- small helpers --------------------------------------------------------- #

def _metadata(case: Path):
    from foammesh.core.case.model import (
        CaseMetadataError, load_case_metadata)
    try:
        return load_case_metadata(case)
    except CaseMetadataError:
        return None


def _is_external(case: Path) -> bool:
    from foammesh.core.case.model import WorkflowMode
    metadata = _metadata(case)
    return (metadata is not None
            and metadata.workflow is WorkflowMode.MESH_EXTERNAL)


def _mesh_record(case: Path) -> dict | None:
    metadata = _metadata(case)
    if metadata is None:
        return None
    document = metadata.to_dict()
    record = {name: document.get(name) for name in _MESH_RECORD}
    provenance = document.get('provenance') or {}
    record['provenance'] = {name: provenance[name]
                            for name in _MESH_PROVENANCE
                            if name in provenance}
    return record


def _write_mesh_record(case: Path, record: dict) -> None:
    from foammesh.core.case.model import CaseMetadata, save_case_metadata
    metadata = _metadata(case)
    if metadata is None:
        return
    document = {**metadata.to_dict(),
                **{name: record.get(name) for name in _MESH_RECORD}}
    provenance = {
        **{name: value
           for name, value in (document.get('provenance') or {}).items()
           if name not in _MESH_PROVENANCE},
        **(record.get('provenance') or {})}
    save_case_metadata(case, CaseMetadata.from_dict(
        {**document, 'provenance': provenance}))


def _record_current(case: Path, engine_id: str) -> None:
    _write(case / ROOT / CURRENT, {'engine_id': engine_id})


def _read(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    with open(temporary, 'w', encoding='utf-8') as stream:
        stream.write(json.dumps(document, indent=2, sort_keys=True) + '\n')
        stream.flush()
        os.fsync(stream.fileno())
    replace_retrying(temporary, path)


__all__ = ['RESULTS', 'ROOT', 'RUN_MARK', 'follow', 'mesher_folder',
           'mesher_in_place', 'set_aside']
