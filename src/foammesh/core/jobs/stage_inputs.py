"""What a kept stage was made from and says of its run, beside its mesh.

DP-8935. Undo put an older mesh and its settings back, and the records of the
runs went on naming the newer ones: ``stage-runs.json`` made the next step
refuse to start ("Castellation is out of date"), the feature edges and the
staged surfaces stayed those of the newer run, and ``last-run.json`` named
its settings. They are kept with each stage and put back with it.

Two different questions, so two parts:

* what the *next* step reads and is checked against -- the runs recorded, the
  staged surfaces with their feature edges, and the dictionaries, all as they
  stood when the stage was kept. One revision holds several stages, and they
  differ: its base grid was made with the edges of the run before. Put back
  whenever a person goes to that stage (:func:`put_back`), kept in
  ``<revision>/<stage>.inputs``;
* what is said of the mesh *in the case* -- the settings of the last run and
  the surfaces it was built from. They always go with the mesh
  (:func:`put_mesh_records_back`).
"""
from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path

from foammesh.support.utils import link_or_copy, replace_retrying

logger = logging.getLogger(__name__)

RUNS = Path('foammesh') / 'dictionaries' / 'stage-runs.json'
LAST_RUN = Path('foammesh') / 'dictionaries' / 'last-run.json'
BUILT = Path('foammesh') / 'surface_intent' / 'built.json'
SURFACES = Path('constant') / 'triSurface'
STAGED = '.foammesh-surfaces.json'
EDGES_OF = '.surfaceFeatures.provenance.json'
SYSTEM = 'system'
WRITTEN = 'foammesh-dictionaries-manifest.json'
#: Of a mesh, not of what one is made from.
_CHECK = 'checkMesh'
#: The steps of the route that are recorded one by one, in order.
STEPS = ('blockMesh', 'surfaceFeatures', 'castellation', 'snap', 'layers')


def _read(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding='utf-8')
    except (OSError, ValueError):
        return None


def _write(path: Path, text: str | None) -> None:
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.back.tmp')
    temporary.write_text(text, encoding='utf-8')
    replace_retrying(temporary, path)


def _staged(root: Path) -> set[str]:
    return {str(item.get('file')) for item
            in _read(root / STAGED).get('surfaces') or ()}


def _take(path: Path, target: Path, staged: set[str]) -> None:
    """The surfaces of the part, which can be big, are linked: they are never
    written where they stand, as edges are."""
    (link_or_copy if path.name in staged else shutil.copy2)(path, target)


def _is_of_edges(name: str) -> bool:
    return name == EDGES_OF or name.endswith(('.eMesh', '.eMesh.gz'))


def _surface_files(root: Path) -> dict[str, Path]:
    """The files of ``constant/triSurface`` the app and surfaceFeatures wrote.
    One a person put there is neither kept nor removed."""
    staged = _staged(root)
    return {path.relative_to(root).as_posix(): path
            for path in (sorted(root.rglob('*')) if root.is_dir() else ())
            if path.is_file() and (
                path.name == STAGED or path.name in staged
                or _is_of_edges(path.name))}


def _folder(stages: Path, revision: str, stage: str) -> Path:
    return stages / revision / f'{stage}.inputs'


def keep(case_path, stages: Path, revision: str, stage: str) -> None:
    """Keep what *stage*, which has just run, was made from. A stage kept
    without it is only checked less, so this never fails a run."""
    case, target = Path(case_path), _folder(stages, revision, stage)
    staging = target.with_name(f'.{target.name}.tmp')
    shutil.rmtree(staging, ignore_errors=True)
    try:
        runs = _read(case / RUNS).get('stages') or {}
        (staging / SYSTEM).mkdir(parents=True)
        (staging / RUNS.name).write_text(json.dumps(
            {name: run for name, run in runs.items() if name != _CHECK}),
            encoding='utf-8')
        written = _read(case / SYSTEM / WRITTEN)
        dictionaries = [case / SYSTEM / name for name in (WRITTEN, *(
            str(item.get('name')) for item in written.get('files') or ()))]
        files = _surface_files(case / SURFACES)
        # And the shapes the dictionaries name (a tube, a cut-off piece).
        for path in dictionaries[1:]:
            for name in re.findall(r'"([^"/\\]+\.stl)"', _text(path) or ''):
                if (case / SURFACES / name).is_file():
                    files.setdefault(name, case / SURFACES / name)
        staged = _staged(case / SURFACES)
        for name, path in files.items():
            held = staging / SURFACES.name / name
            held.parent.mkdir(parents=True, exist_ok=True)
            _take(path, held, staged)
        for path in dictionaries:
            if path.is_file():
                shutil.copy2(path, staging / SYSTEM / path.name)
        shutil.rmtree(target, ignore_errors=True)
        replace_retrying(staging, target)
    except (OSError, ValueError):
        logger.warning('what %s/%s was made from was not kept', revision,
                       stage, exc_info=True)
        shutil.rmtree(staging, ignore_errors=True)


def put_back(case_path, stages: Path, revision: str, stage: str) -> None:
    """*stage* of *revision* is what the next step starts from again."""
    case, held = Path(case_path), _folder(stages, revision, stage)
    if not (held / RUNS.name).is_file():
        return
    try:
        root, source = case / SURFACES, held / SURFACES.name
        kept = {path.relative_to(source).as_posix(): path
                for path in source.rglob('*') if path.is_file()}
        for name, path in _surface_files(root).items():
            if name not in kept:
                path.unlink(missing_ok=True)
        staged = _staged(source)
        for name, path in kept.items():
            target = root / name
            if target.is_file() and target.samefile(path):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f'{target.name}.back.tmp')
            temporary.unlink(missing_ok=True)
            _take(path, temporary, staged)
            replace_retrying(temporary, target)
        for path in (held / SYSTEM).iterdir():
            if path.name != WRITTEN:
                _write(case / SYSTEM / path.name,
                       path.read_text(encoding='utf-8'))
        written = _read(held / SYSTEM / WRITTEN)
        if written:
            for item in written.get('files') or ():     # the case may have moved
                item['path'] = str(case / SYSTEM / str(item.get('name')))
            _write(case / SYSTEM / WRITTEN, json.dumps(
                written, indent=2, sort_keys=True) + '\n')
        # Last: a file that could not be put back leaves the runs as they
        # are, and the next step refuses rather than read the wrong one.
        runs = _read(held / RUNS.name)
        document = _read(case / RUNS) or {'schema_version': 1}
        recorded = {name: entry for name, entry
                    in (document.get('stages') or {}).items()
                    if name == _CHECK}
        document['stages'] = {**recorded, **runs}
        _write(case / RUNS, json.dumps(
            document, indent=2, sort_keys=True) + '\n')
    except (OSError, ValueError):
        logger.warning('what %s/%s was made from was not put back', revision,
                       stage, exc_info=True)


# -- of the mesh in the case ---------------------------------------------- #

def mesh_records(case_path, stages: Path, revision: str, stage: str) -> dict:
    """What the case says of the mesh of *stage*, for its documents: nothing
    of a run whose settings are not those *stage* was made with."""
    case = Path(case_path)
    own = _read(_folder(stages, revision, stage) / RUNS.name).get(stage) or {}
    last = _text(case / LAST_RUN)
    try:
        told = json.loads(last or '{}').get('configuration_sha256')
    except (ValueError, AttributeError):
        told = None
    if not told or told != own.get('configuration_sha256'):
        return {}
    return {'last_run': last, 'built': _text(case / BUILT)}


def put_mesh_records_back(case_path, records: dict) -> None:
    for name, path in (('last_run', LAST_RUN), ('built', BUILT)):
        try:
            _write(Path(case_path) / path, records.get(name))
        except OSError:
            logger.warning('%s still speaks of the replaced mesh', path.name,
                           exc_info=True)


def texts(case_path) -> dict:
    """The records as they stand, for a mesh that is in no kept stage."""
    return {path.as_posix(): _text(Path(case_path) / path)
            for path in (RUNS, LAST_RUN, BUILT)}


def put_texts_back(case_path, found: dict) -> None:
    """The runs only while the feature edges are those of that mesh: they are
    not in its copy, and the next step would read the newer ones."""
    runs = found.get(RUNS.as_posix())
    try:
        then = json.loads(runs or '{}').get('stages') or {}
    except (ValueError, AttributeError):
        then = {}
    now = _read(Path(case_path) / RUNS).get('stages') or {}
    same = then.get('surfaceFeatures') == now.get('surfaceFeatures')
    for path in (*((RUNS,) if then and same else ()), LAST_RUN, BUILT):
        if path.as_posix() in found:
            _write(Path(case_path) / path, found[path.as_posix()])
