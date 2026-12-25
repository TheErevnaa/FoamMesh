"""Whether the case still holds the mesh its last kept Gmsh run wrote.

DP-7500. A Gmsh run leaves its own ``mesh.msh`` (and ``mesh.su2``) in its run
folder and publishes ``constant/polyMesh``. Scale, Translate, Rotate, the mesh
repairs, Restore and an import change the polyMesh only. The MSH, MED, UNV and
CGNS exports read the run's file, so after any of them they handed over the
mesh as it was before, without a word. They ask here first.
"""
from __future__ import annotations

from pathlib import Path

#: The polyMesh files that hold the cells. ``boundary`` is held by its names:
#: a patch type is written in none of the single-file formats.
_CELL_FILES = ('points', 'faces', 'owner', 'neighbour')

_DIGESTS: dict = {}


def file_digest(path: Path) -> str:
    """The sha256 of *path*, hashed again only when the file was written.

    The export list asks on every refresh, and the files can be gigabytes.
    """
    from foammesh.core.gmsh.manifest import sha256_of

    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in _DIGESTS:
        if len(_DIGESTS) > 64:
            _DIGESTS.clear()
        _DIGESTS[key] = sha256_of(path)
    return _DIGESTS[key]


def _names(patches) -> list[str]:
    return sorted(str(patch.get('name')) for patch in patches or ()
                  if patch.get('nFaces'))


def mesh_changed_after(case_path, document) -> bool:
    """Whether ``constant/polyMesh`` is another mesh than *document*'s run.

    *document* is the manifest of the newest kept Gmsh run. A case without a
    polyMesh holds the run's own file and nothing else. A run that published
    no polyMesh (an SU2 target, a second-order mesh) recorded no checksums,
    and a polyMesh beside it is an earlier mesh of the case, unless the case
    says it was imported or meshed by snappyHexMesh since that run. A run
    that recorded it left no polyMesh takes any other one for a later mesh.
    """
    from foammesh.core.gmsh.manifest import poly_mesh_file
    from foammesh.core.import_export.handoff import read_boundary
    from foammesh.core.import_export.service import (
        _poly_mesh_producer, _route_engine)

    case = Path(case_path)
    poly_mesh = case / 'constant' / 'polyMesh'
    if poly_mesh_file(poly_mesh, 'points') is None:
        return False
    export = dict((dict(document or {}).get('publication') or {}).get(
        'export') or {})
    checksums = dict(export.get('checksums') or {})
    if not all(checksums.get(name) for name in _CELL_FILES):
        if (dict(document or {}).get('publication') or {}).get(
                'no_case_mesh'):
            # DP-7580. The run left no polyMesh in the case, so this one was
            # restored or came in after it.
            return True
        producer = _poly_mesh_producer(case)
        return (producer == 'external' or _route_engine(producer) == 'snappy'
                ) and _recorded_since(case, document)
    try:
        for name in _CELL_FILES:
            path = poly_mesh_file(poly_mesh, name)
            if path is None or file_digest(path) != str(checksums[name]):
                return True
        boundary = poly_mesh_file(poly_mesh, 'boundary')
        if (boundary is None or not checksums.get('boundary')
                or file_digest(boundary) == str(checksums['boundary'])):
            return False
        return _names(read_boundary(poly_mesh)) != _names(
            export.get('patches'))
    except OSError:
        return False


def _recorded_since(case: Path, document) -> bool:
    """Whether the case recorded its polyMesh after the run finished."""
    from datetime import datetime

    from foammesh.core.case.model import CaseMetadataError, load_case_metadata

    try:
        recorded = datetime.fromisoformat(
            load_case_metadata(case).updated_at.replace('Z', '+00:00'))
        finished = datetime.fromisoformat(
            str(dict(document or {}).get('finished_at')).replace(
                'Z', '+00:00'))
        return recorded >= finished
    except (CaseMetadataError, TypeError, ValueError):
        return False


def su2_mesh_beside_an_earlier_one(case_path) -> str:
    """The refusal of a tool that changes ``constant/polyMesh`` in a case
    whose mesh is the SU2 file of its newest run, or ``''``.

    The polyMesh there is an earlier mesh, which no export of the case reads:
    Scale said it had scaled the mesh, and the exported mesh was not.
    """
    from foammesh.core.gmsh.manifest import accepted_artifact, poly_mesh_file

    case = Path(case_path)
    if poly_mesh_file(case / 'constant' / 'polyMesh', 'points') is None:
        return ''
    try:
        row = accepted_artifact(case, 'su2')
    except Exception:                                        # noqa: BLE001
        return ''
    document = dict((row or {}).get('run_manifest') or {})
    if row is None or dict(dict(document.get('publication') or {}).get(
            'export') or {}).get('checksums') or mesh_changed_after(
                case, document):
        return ''
    return (f'The mesh of this case is the SU2 mesh of Gmsh run '
            f'{row.get("run_id", "")}. This tool changes an OpenFOAM mesh, '
            'and the one in constant/polyMesh is from before that run and is '
            'not exported. Change the geometry instead, and mesh again.')


def changed_run(case_path) -> dict | None:
    """The newest kept Gmsh run when the case no longer holds its mesh.

    ``{'run_id', 'run_manifest', ...}`` of that run's ``mesh.msh``, or
    ``None``: no such run, or its mesh is still the mesh of the case.
    """
    from foammesh.core.gmsh.manifest import accepted_artifact

    try:
        row = accepted_artifact(Path(case_path), 'msh')
    except Exception:                                        # noqa: BLE001
        return None
    if row is None or not mesh_changed_after(
            case_path, row.get('run_manifest')):
        return None
    return row


def record_files_rewritten(case_path) -> None:
    """The same mesh in other files (the in-place ASCII/binary conversion):
    the newest kept run is told what they are now. Ask
    :func:`changed_run` before the files are rewritten."""
    from foammesh.core.gmsh.manifest import (
        RunBuilder, RunManifest, accepted_run_engine)

    newest = accepted_run_engine(case_path)
    if newest is not None:
        RunBuilder.record_published_mesh_rewritten(
            RunManifest.read(Path(newest['run_path'])), case_path)


def changed_note(run_id) -> str:
    """The first sentence of an export's note, and of a refusal."""
    return (f'the mesh in the case was changed after Gmsh run {run_id} '
            'made it')


def msh_file_format(path) -> tuple | None:
    """``(version, binary)`` of a ``.msh``, which the person chose for the
    run's file; ``None`` when it cannot be read."""
    try:
        with Path(path).open('rb') as stream:
            head = stream.read(200)
        if head.startswith((b'$NOD', b'$NOE')):
            return 1.0, False
        words = head.split(b'$MeshFormat', 1)[1].split()
        return float(words[0]), words[1] == b'1'
    except (OSError, IndexError, ValueError, TypeError):
        return None


def region_cells(case_path, artifact):
    """``({region name: cell labels}, [names lost])`` of the mesh in the case.

    The run's ``.msh`` names its volumes. The polyMesh keeps those names as
    cell zones, or, for a mesh of one region, not at all: that region is then
    every cell. A name neither can give is reported, not guessed.
    """
    from foammesh.core.import_export.service import _poly_mesh_producer
    from foammesh.core.mesh.poly_mesh_boundary import _read_zones

    case = Path(case_path)
    zones = {zone.name: zone.labels
             for zone in _read_zones(case / 'constant' / 'polyMesh',
                                     'cellZones') if len(zone.labels)}
    if _poly_mesh_producer(case) == 'external':
        # Not the run's mesh at all, so its regions say nothing of this one.
        return zones, []
    publication = dict((dict(artifact or {}).get('run_manifest') or {}).get(
        'publication') or {})
    regions = [str(name) for name in publication.get('regions') or ()]
    if len(regions) == 1 and not zones:
        return {regions[0]: None}, []
    return zones, [name for name in regions if name not in zones]
