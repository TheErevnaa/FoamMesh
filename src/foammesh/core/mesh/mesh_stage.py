"""Which steps of the snappy route have run on the case's mesh (DP-7807).

MEASURED (a pipe with two layers asked for, 2026-12-23): Stop during
castellation left the background block in the case, and ending the program
during snapping left the unsnapped staircase. checkMesh finds nothing wrong
with either, so both were rated "Good. The mesh is ready to use." and were
exported as the finished mesh.

``foammesh/mesh-stage.json`` keeps, for the case's mesh and the few before
it, the steps that made it, whether a person ran the last of them by itself
and whether it is the end of a Run to end. A mesh is found again by the sizes of
the files that hold its faces. One edited since is still the last one
recorded, unless the case's own record says that it was imported or made by
Gmsh.

:func:`missing_steps` compares them with what the project asks for:

* layers, when a surface has a layer count and Layers is not skipped;
* snapping, when layers are wanted or were grown, and else unless a person
  ran castellation by itself;
* castellation, when the project has surfaces to cut out of the block.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

NOTE = 'foammesh/mesh-stage.json'
STEPS = ('blockMesh', 'castellation', 'snap', 'layers')
#: What each step is called where its mesh is named.
STEP_NAMES = {'blockMesh': 'Base grid', 'castellation': 'Castellation',
              'snap': 'Snap', 'layers': 'Layers'}
#: DP-8733. The other parts of a run, in the words of the window.
_RUN_NAMES = {
    **STEP_NAMES, 'surfaceFeatures': 'Feature edges',
    'snappyHexMesh': 'Snappy', 'checkMesh': 'Mesh check',
    'decomposePar': 'Splitting the mesh for the parallel run',
    'reconstructPar': 'Joining the parts of the parallel mesh',
    'reconstructSnap': 'Joining the parts of the parallel mesh',
    'createNonConformalCouples': 'Joining the interfaces'}
#: The words a person reads for each step.
STEP_WORDS = {'castellation': 'castellation', 'snap': 'snapping',
              'layers': 'boundary layers'}
#: What every sentence about such a mesh starts with.
NOT_FINISHED = 'The mesh is not finished'
#: ``generated_by`` of a mesh the snappy route did not make here.
_ELSEWHERE = ('gmsh:', 'canonical:', 'reconstructPar:parallel')
#: How many meshes are remembered: a restored earlier mesh is one of them.
_KEPT = 8


def step_name(stage) -> str:
    """DP-8733. *stage*, a part of a run, as the window names it.

    A run numbers the parts it does more than once
    (``createNonConformalCouples1``). A name it does not know stays.
    """
    text = str(stage or '')
    return _RUN_NAMES.get(text) or _RUN_NAMES.get(
        text.rstrip('0123456789'), text)


def _signature(case_path) -> dict:
    """The sizes of the files that say which cells the mesh has, or ``{}``
    without a mesh. A renamed patch and a moved mesh leave them as they are."""
    folder = Path(case_path) / 'constant' / 'polyMesh'
    sizes = {}
    for name in ('faces', 'owner', 'neighbour'):
        for candidate in (folder / name, folder / f'{name}.gz'):
            try:
                sizes[candidate.name] = candidate.stat().st_size
                break
            except OSError:
                continue
        else:
            return {}
    return sizes


def _document(case_path) -> dict:
    try:
        document = json.loads(
            (Path(case_path) / NOTE).read_text(encoding='utf-8'))
        return {'meshes': [dict(entry) for entry in document['meshes']],
                'running': dict(document.get('running') or {})}
    except (OSError, ValueError, KeyError, TypeError):
        return {'meshes': [], 'running': {}}


def _save(case_path, document: dict) -> None:
    """Never raises: a run does not fail over its note."""
    path = Path(case_path) / NOTE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        staging.write_text(json.dumps(document, indent=2), encoding='utf-8')
        replace_retrying(staging, path)
    except OSError:
        logger.warning('could not record which step made the mesh',
                       exc_info=True)


def _maker(case_path) -> str:
    """``generated_by`` of the case's own record, or ``'import'``."""
    from foammesh.core.case import WorkflowMode, load_case_metadata

    try:
        metadata = load_case_metadata(case_path)
        if metadata.workflow is WorkflowMode.MESH_EXTERNAL:
            return 'import'
        return str((metadata.provenance or {}).get('generated_by') or '')
    except (OSError, ValueError, KeyError, TypeError):
        return ''


def made_elsewhere(case_path) -> bool:
    """Whether the case's record says that its mesh was imported or made by
    Gmsh."""
    maker = _maker(case_path)
    return maker == 'import' or maker.startswith(_ELSEWHERE)


def read(case_path) -> dict | None:
    """``{steps, chosen, finished}`` of the case's mesh, or ``None`` when
    nothing is known about it."""
    document = _document(case_path)
    if not document['meshes'] and not document['running']:
        return None
    signature = _signature(case_path)
    if not signature:
        return None
    for entry in document['meshes']:
        if entry.get('files') == signature:
            return entry
    running = document['running']
    if running.get('files') == signature:
        return None         # a mesh nothing is known about, still in place
    maker = _maker(case_path)
    if running and running.get('maker') == maker:
        # The program ended after the step wrote its mesh, before it said so.
        return {'steps': list(running.get('steps') or ()), 'chosen': False,
                'finished': False}
    if (not document['meshes'] or maker == 'import'
            or maker.startswith(_ELSEWHERE)):
        return None
    return document['meshes'][0]


def regions_cut(case_path) -> bool:
    """DP-8148. Whether the case holds a mesh of its regions: more than the
    background grid they are cut out of."""
    if not _signature(case_path):
        return False
    entry = read(case_path)
    return entry is None or list(entry['steps']) != ['blockMesh']


def maker_step(case_path) -> str:
    """DP-7896. The step of this project that wrote the mesh now in the case,
    or ``''``. For a case whose own record names no mesh yet: a mesh changed
    since by something else is not claimed."""
    document = _document(case_path)
    signature = _signature(case_path)
    if not signature or _maker(case_path):
        return ''
    running = document['running']
    if any(entry.get('files') == signature for entry in document['meshes']) \
            or (running and not running.get('maker')
                and running.get('files') != signature):
        return str(((read(case_path) or {}).get('steps') or [''])[-1])
    return ''


def steps_after(before: dict | None, step: str) -> list[str]:
    """The steps of a mesh *step* makes from the one *before* is about.

    When nothing is known of that one, every earlier step is taken to have
    run: nothing says that it did not.
    """
    earlier = STEPS[:STEPS.index(step)]
    if before is not None:
        earlier = [name for name in earlier if name in before['steps']]
    return [*earlier, step]


def begin(case_path, step: str, *, steps=None) -> None:
    """*step* is about to write the case's mesh. *steps*: the steps of the
    mesh it reads, with itself, when that is not the case's mesh."""
    if step in STEPS:
        steps = list(steps or steps_after(read(case_path), step))
        document = _document(case_path)
        document['running'] = {'steps': steps, 'maker': _maker(case_path),
                               'files': _signature(case_path)}
        _save(case_path, document)


def abandon(case_path) -> None:
    """The step that had begun failed, and the mesh is the one before it."""
    document = _document(case_path)
    if document['running']:
        document['running'] = {}
        _save(case_path, document)


def settle(case_path) -> dict | None:
    """What :func:`read` finds after a run that did not finish, written down
    before the case's own record changes."""
    entry = read(case_path)
    if entry is not None:
        _write(case_path, entry['steps'], bool(entry.get('chosen')),
               bool(entry.get('finished')), entry.get('at'),
               entry.get('layers_asked'))
    return entry


def _layers_asked(case_path) -> bool | None:
    """DP-8974. Whether the run that has just ended was asked for layers on
    any surface, from the dictionary it read; ``None`` without one."""
    try:
        text = (Path(case_path) / 'system' / 'snappyHexMeshDict').read_text(
            encoding='utf-8', errors='replace')
    except OSError:
        return None
    return re.search(r'\bnSurfaceLayers\s+0*[1-9]', text) is not None


def _write(case_path, steps, chosen: bool, finished: bool, at=None,
           layers_asked: bool | None = None) -> None:
    """*at*: when the mesh was made; ``None``: just now."""
    signature = _signature(case_path)
    if not signature:
        return
    entry = {'steps': list(steps), 'chosen': chosen, 'finished': finished,
             'files': signature,
             'at': str(at or datetime.now(timezone.utc).isoformat())}
    if layers_asked is not None:
        entry['layers_asked'] = bool(layers_asked)
    kept = [old for old in _document(case_path)['meshes']
            if old.get('files') != signature]
    _save(case_path, {'meshes': [entry, *kept][:_KEPT], 'running': {}})


def mark(case_path, step: str, *, chosen: bool = False) -> None:
    """*step*, which had begun, has written the case's mesh. *chosen*: a
    person ran it by itself."""
    if step == 'snappyHexMesh':                 # the three phases in one go
        finish(case_path)
    elif step in STEPS:
        steps = _document(case_path)['running'].get('steps') or ()
        if step not in steps:
            steps = steps_after(None, step)
        _write(case_path, steps, bool(chosen), False, layers_asked=(
            _layers_asked(case_path) if step == 'layers' else None))


def put_back(case_path, step: str, made_at=None) -> None:
    """The copy kept of *step*'s mesh is the case's mesh again. *made_at*:
    when the copy was made, for a mesh that is not among those remembered.
    DP-8056: the line above the picture gave the time a mesh was put back as
    the time it was made."""
    signature = _signature(case_path)
    known = next((entry for entry in _document(case_path)['meshes']
                  if entry.get('files') == signature
                  and (entry.get('steps') or [''])[-1] == step), None)
    if known is not None:
        _write(case_path, known['steps'], bool(known.get('chosen')),
               bool(known.get('finished')), known.get('at') or made_at,
               known.get('layers_asked'))
    elif step == 'snappyHexMesh':
        finish(case_path, made_at=made_at)
    elif step in STEPS:
        _write(case_path, steps_after(None, step), False, False, made_at)


def put_back_entry(case_path, entry: dict | None) -> None:
    """The mesh *entry* (from :func:`read`) is about is the case's mesh
    again (DP-7958)."""
    if entry:
        _write(case_path, entry.get('steps') or (),
               bool(entry.get('chosen')), bool(entry.get('finished')),
               entry.get('at'), entry.get('layers_asked'))


def finish(case_path, *, layers: bool | None = None, made_at=None) -> None:
    """A Run to end has made the case's mesh: nothing is missing. *layers*:
    whether it did that step (DP-7974); ``None`` asks the project."""
    if layers is None:
        layers = not _layers_skipped(case_path)
    _write(case_path, STEPS if layers else STEPS[:-1], False, True, made_at,
           None if made_at else _layers_asked(case_path))


def _layers_skipped(case_path) -> bool:
    from foammesh.core.engine.registry import ENGINE_REGISTRY

    return ENGINE_REGISTRY.get('snappy').layers_skipped(case_path)


def _layers_set(db, case_path) -> bool:
    """Whether a surface is given layers."""
    from foammesh.core.engine.registry import ENGINE_REGISTRY

    return any(int(count or 0) > 0 for count in ENGINE_REGISTRY.get(
        'snappy').requested_layer_counts(db, case_path).values())


def _layers_wanted(db, case_path) -> bool:
    """Whether a surface is given layers and Layers is not skipped."""
    return not _layers_skipped(case_path) and _layers_set(db, case_path)


#: DP-7974. Said of a mesh without the layers that are set.
LAYERS_LEFT_OUT = (
    'Boundary layers are set but not in this mesh, because the Layers step '
    'is skipped. Run the Layers step to grow them.')


def left_out_note(case_path, db) -> str:
    """What there is to say when the person skipped layers that are set, and
    the case's mesh has none; else ``''``."""
    try:
        entry = read(case_path)
        if (entry is None or 'castellation' not in entry['steps']
                or 'layers' in entry['steps']
                or not _layers_skipped(case_path)
                or not _layers_set(db, case_path)):
            return ''
        return LAYERS_LEFT_OUT
    except Exception:  # noqa: BLE001 - never stops a check or a run
        logger.warning('the layers left out were not looked up',
                       exc_info=True)
        return ''


def missing_steps(case_path, db) -> list[str]:
    """The steps asked for that have not run on the case's mesh, in order."""
    try:
        entry = read(case_path)
        if entry is None or entry.get('finished'):
            return []
        done = entry['steps']
        if 'castellation' not in done and not db.getElements('geometry'):
            return []                           # the base grid is the mesh
        layers = 'layers' in done or _layers_wanted(db, case_path)
        snap = layers or not (entry.get('chosen') and 'castellation' in done)
        wanted = ['castellation', *(['snap'] if snap else []),
                  *(['layers'] if layers else [])]
        return [name for name in wanted if name not in done]
    except Exception:  # noqa: BLE001 - never stops a check or an export
        logger.warning('the steps of the mesh were not compared with the '
                       'project', exc_info=True)
        return []


def steps_text(steps) -> str:
    """``snapping and boundary layers have not run``."""
    words = [STEP_WORDS.get(name, name) for name in steps]
    listed = (words[0] if len(words) == 1 else
              f'{", ".join(words[:-1])} and {words[-1]}')
    many = len(words) > 1 or words == [STEP_WORDS['layers']]
    return f'{listed} {"have" if many else "has"} not run'


def export_note(case_path, db) -> str:
    """What an export of the case's mesh has to say, or ``''``."""
    steps = missing_steps(case_path, db)
    return f'{NOT_FINISHED}: {steps_text(steps)}.' if steps else ''


def say_left_out(result, note) -> None:
    """DP-7974. Put :func:`left_out_note` in the verdict on *result*."""
    if note:
        from foammesh.core.quality.checkmesh_parser import _verdict

        result.left_out = str(note)
        result.verdict = _verdict(result)


#: The finding a check of such a mesh files, for the level and Accept anyway.
_FINDING = 'mesh not finished: '


def judge(result, steps) -> None:
    """File the *steps* that have not run on the mesh *result* is about, as
    ``core/quality/asked_for`` files a boundary that is missing."""
    if not steps or result.incomplete:
        return
    text = steps_text(steps)
    result.unfinished = {'steps': list(steps), 'line': text}
    result.blocking_findings.insert(0, _FINDING + text)
    result.runnable = False
    result.severity = 'fail'
    result.recommendations.insert(
        0, f'{text[:1].upper()}{text[1:]} on this mesh. Run to end finishes '
        'it; Accept anyway keeps it as it is.')
    from foammesh.core.quality.checkmesh_parser import _verdict

    result.verdict = _verdict(result)


def is_finding(text) -> bool:
    return str(text or '').startswith(_FINDING)
