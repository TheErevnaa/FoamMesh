"""Load the accepted run's mesh into the resident Gmsh session (Plan 42 SG15A).

The guided Generate runs through the facade, so the resident session holds no
mesh when the Export page opens and the Gmsh writers had nothing to read.  With
the Accepted-run source chosen, the run's own ``mesh.msh`` is opened in the
session; the writers then carry the mesh the user just made, and the formats
that mesh cannot be written in are greyed with their reasons.

No Qt in here: the panel runs :func:`load` on a worker thread.
"""
from __future__ import annotations

import calendar
import time
from dataclasses import dataclass
from pathlib import Path


#: The CAD files a mesh can be measured against.
CAD_SUFFIXES = ('.step', '.stp', '.iges', '.igs', '.brep')


class RunMeshRefused(Exception):
    """The accepted run has no mesh the session can open; the sentence."""


@dataclass(frozen=True)
class RunMesh:
    run_id: str
    path: Path
    mtime_ns: int
    finished_at: str = ''

    @property
    def key(self) -> tuple:
        return (self.run_id, str(self.path), self.mtime_ns)


def mesh_changed_refusal(case_path) -> str:
    """DP-7500. Why the run's mesh must not be handed out as the mesh of the
    case, or ``''`` while it is that mesh."""
    from foammesh.core.import_export.case_mesh import changed_note, changed_run

    run = changed_run(case_path)
    if run is None:
        return ''
    note = changed_note(run.get('run_id', ''))
    return (f'{note[0].upper()}{note[1:]}, and the Gmsh session can only open '
            'the mesh as the run made it. Export MSH, MED, UNV or CGNS with '
            'the export form, which writes the mesh in the case; or restore '
            'the mesh the run made, or mesh again.')


def accepted_mesh(case_path, *, changed_too: bool = False) -> RunMesh:
    """The ``mesh.msh`` of the accepted run, checked; else a plain refusal.

    *changed_too* answers also when the mesh in the case was changed after
    the run (DP-7500): for a tool that works on the run's mesh, never for an
    export.
    """
    from .manifest import accepted_artifact

    if case_path is None:
        raise RunMeshRefused('open a project first; there is no run to load.')
    try:
        row = accepted_artifact(Path(case_path), 'msh')
    except Exception:                                    # noqa: BLE001
        row = None
    if not row:
        raise RunMeshRefused(
            'There is no accepted Gmsh run with a mesh.msh to load.')
    path = Path(row['path'])
    run_id = str(row.get('run_id') or path.parent.name)
    try:
        size = path.stat().st_size
    except OSError:
        raise RunMeshRefused(
            f'The mesh of run {run_id} is missing ({path}); run the mesh '
            'again.') from None
    if size == 0:
        raise RunMeshRefused(
            f'The mesh of run {run_id} is empty ({path}); run the mesh '
            'again.')
    try:
        with open(path, 'rb') as handle:
            head = handle.read(16)
    except OSError as error:
        raise RunMeshRefused(
            f'The mesh of run {run_id} cannot be read: {error}.') from None
    if not head.startswith(b'$MeshFormat'):
        raise RunMeshRefused(
            f'The mesh of run {run_id} ({path.name}) is not a Gmsh .msh '
            'file; run the mesh again.')
    if not changed_too:
        refusal = mesh_changed_refusal(case_path)
        if refusal:
            raise RunMeshRefused(refusal)
    record_provenance(Path(case_path), path, row)
    return RunMesh(run_id, path, path.stat().st_mtime_ns, str(
        (row.get('run_manifest') or {}).get('finished_at') or ''))


def newer(controller, run: RunMesh) -> bool:
    """DP-8981. Whether *run* finished after the mesh in the session was made:
    the mesh of the case is then the run's, not the one of a step by step."""
    made = getattr(getattr(controller, 'session', None), 'meshed_at', None)
    if made is None or run.key == getattr(controller, '_loadedRunMeshKey',
                                          None):
        return False
    try:
        finished = calendar.timegm(time.strptime(run.finished_at,
                                                 '%Y-%m-%dT%H:%M:%SZ'))
    except ValueError:
        return False
    return finished > made


def older_note(controller) -> str:
    """DP-8981. That the session kept an older mesh than the newest run's, or
    ``''``."""
    try:
        run = accepted_mesh(getattr(controller, 'case_path', None),
                            changed_too=True)
    except RunMeshRefused:
        return ''
    return (f'This is the mesh in the Gmsh session, older than the mesh of '
            f'run {run.run_id}.') if newer(controller, run) else ''


def _cad_file(job, run_path, case_path) -> str | None:
    """DP-7374. The CAD file on this machine that the run's mesh was made
    from, or None.

    The job names it as the run's own runtime sees it. None too when that one
    file is not the whole surface of the mesh: several files, a tessellation
    or a generated farfield. DP-8559. A model with Build solid steps is not
    the file it began with: the CAD its run kept, or None.
    """
    import json

    from . import run_reference
    from .launch_profiles import GmshLaunchProfile

    if job.get('geometry_build'):
        kept = Path(run_path) / run_reference.NAME
        return str(kept) if kept.is_file() else None
    sources = [str(item) for item in job.get('geometry') or ()]
    intent = job.get('intent') or {}
    if (len(sources) != 1
            or not sources[0].lower().endswith(CAD_SUFFIXES)
            or (intent.get('farfield') or {}).get('enabled')):
        return None
    source = sources[0]
    try:
        held = dict(json.loads((Path(run_path) / 'run-manifest.json')
                               .read_text(encoding='utf-8'))['profile'])
        profile = GmshLaunchProfile(
            held['profile_id'], held['distribution'],
            kind=held.get('kind') or 'wsl')
        source = profile.host_path(source, case_path)
    except (OSError, ValueError, TypeError, KeyError):
        pass                       # a job with no profile names host paths
    return source if Path(source).is_file() else None


def record_provenance(case_path, mesh_path, row=None) -> bool:
    """Plan 48 GM12 (DP-4359, DP-4358, DP-4360): keep how the run's mesh was
    made, keyed by the mesh file, so the viewport tools read the layers the run
    asked for instead of "unavailable".

    The request comes from the run's own ``job.json``. Once per mesh file: a
    record that is already there is left alone. Never raises (a missing job
    only means less is recorded). Returns whether a record was written.
    """
    import json

    from foammesh.core import provenance

    from .layer_targets import requested_walls

    case_path, mesh_path = Path(case_path), Path(mesh_path)
    roots = [case_path]
    if mesh_path.parent != case_path:
        roots.append(mesh_path.parent)
    try:
        if provenance.find(roots, mesh_path).found:
            return False
        job = {}
        run_path = (row or {}).get('run_path') or str(mesh_path.parent)
        try:
            job = json.loads((Path(run_path) / 'job.json').read_text(
                encoding='utf-8'))
        except (OSError, ValueError):
            job = {}
        intent = job.get('intent') or {}
        layers = intent.get('layers') or {}
        requested = None
        if layers.get('enabled') and layers.get('patches'):
            requested = {str(name): int(layers.get('layerCount') or 0)
                         for name in requested_walls(job)}
        cad = _cad_file(job, run_path, case_path)
        for root in roots:
            provenance.record_mesh(
                root, mesh_path, route='gmsh', settings=intent or None,
                requested_layers=requested, cad_reference=cad)
        return True
    except Exception:                                    # noqa: BLE001
        return False


def loaded(controller) -> tuple | None:
    """The key of the run mesh this controller's session holds, or None.

    DP-8922. None too once that mesh was changed in the session: refined, or
    a part of it deleted, it is not the mesh of the run any more.
    """
    key = getattr(controller, '_loadedRunMeshKey', None)
    return None if edited(controller) else key


def edited(controller) -> tuple | None:
    """DP-8922. The key of the run mesh that was loaded and then changed."""
    key = getattr(controller, '_loadedRunMeshKey', None)
    mark = getattr(controller, '_loadedRunMeshMark', None)
    if key is None or mark is None or mark == _mark(controller):
        return None
    return key


def edited_note(controller) -> str:
    """What a file of a changed run mesh is, or ``''``."""
    key = edited(controller)
    return key and (f'The mesh of run {key[0]} was changed in the Gmsh '
                    'session after it was loaded, so this is not the mesh of '
                    'the run.') or ''


def _mark(controller) -> tuple:
    session = getattr(controller, 'session', None)
    return id(session), getattr(session, 'edits', 0)


def held(controller) -> str:
    """What the session holds, in words; empty when it holds nothing."""
    session = getattr(controller, 'session', None)
    if session is None or not session.alive:
        return ''
    try:
        facts = session.export_facts()
    except Exception:                                    # noqa: BLE001
        return 'a model of unknown content'
    nodes = int(facts.get('nodes') or 0)
    entities = int(facts.get('entities') or 0)
    if not nodes and not entities:
        return ''
    opened = list(getattr(controller, '_opened', None) or ())
    if loaded(controller):
        what = f'the mesh of run {loaded(controller)[0]}'
    elif edited(controller):
        what = (f'the mesh of run {edited(controller)[0]}, changed since it '
                'was loaded')
    elif opened:
        what = f'the model opened from {Path(opened[-1]).name}'
    else:
        what = 'a model'
    return (f'{what} ({nodes:,} nodes, {entities:,} entities)')


def needs_load(controller, run: RunMesh) -> bool:
    """False when the session already holds exactly this run's mesh."""
    if loaded(controller) != run.key:
        return True
    return not held(controller)


def question(controller, run: RunMesh) -> str:
    """The sentence of the confirm dialog, or empty when nothing is replaced."""
    now = held(controller)
    if not now:
        return ''
    return (f'The Gmsh session holds {now}. Loading the mesh of the accepted '
            f'run {run.run_id} ({run.path.name}) replaces it. Replace it?')


def load(controller, run: RunMesh, progress=None) -> dict:
    """Open the run's mesh in the session, replacing its model.

    Raises :class:`RunMeshRefused` with a plain sentence when Gmsh refuses it.
    """
    from .import_formats import ImportRefusal

    def say(text, fraction):
        if progress is not None:
            progress(text, fraction)

    say(f'Reading the mesh of run {run.run_id}', 0.1)
    try:
        result = controller.open_run_mesh(str(run.path))
    except ImportRefusal as error:
        raise RunMeshRefused(str(error)) from error
    except Exception as error:                           # noqa: BLE001
        raise RunMeshRefused(
            f'Gmsh could not open the mesh of run {run.run_id}: '
            f'{str(error).strip().splitlines()[-1] if str(error).strip() else type(error).__name__}.'
        ) from error
    controller._loadedRunMeshMark = _mark(controller)
    controller._loadedRunMeshKey = run.key
    say('Mesh loaded into the Gmsh session', 1.0)
    return result
