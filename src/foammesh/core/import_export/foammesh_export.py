"""Pack an exported mesh into one ``.foammesh``, and unpack it again.

``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R16. The export for the Erevnaa
solver applications is a single encrypted file. This module fills the
container (:mod:`foammesh_file`) from an OpenFOAM case that the authored
export has just written, and reads such a file back into a case folder.

What a ``.foammesh`` with an OpenFOAM mesh holds::

    handoff.json                              the version 2 manifest (R15)
    provenance.json                           who made the mesh, and from what
    quality/checkMesh.json                    when the mesh was checked
    quality/layers.json                       when there are boundary layers
    openfoam/constant/regionProperties        with more than one region
    openfoam/constant/[<region>/]polyMesh/…   points, faces, owner, neighbour,
                                              boundary, cellZones, faceZones,
                                              pointZones

The manifest is written first, so a reader has it after one chunk. One file
holds one mesh. The version 1 sidecar of the folder export
(``constant/foammesh_handoff.json``) is not packed: the manifest replaces it.

A mesh whose final check failed is not packed at all. The folder export
writes its sidecar and then refuses; a single hand-over file that looks like
a good export and is not would be worse than none.

Nothing here imports Qt, PyFoam or Gmsh.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path

from foammesh.core.import_export import foammesh_file as container
from foammesh.core.import_export import handoff as v1
from foammesh.core.import_export import handoff_v2 as v2

#: The file's extension, and the name the export lists and history know it by.
SUFFIX = '.foammesh'
ENTRY_ID = 'foammesh'

PROVENANCE_ENTRY = 'provenance.json'
CHECK_MESH_ENTRY = 'quality/checkMesh.json'
LAYERS_ENTRY = 'quality/layers.json'

#: The polyMesh files a ``.foammesh`` carries, in the order they are packed.
MESH_ENTRIES = ('boundary', 'points', 'faces', 'owner', 'neighbour',
                'cellZones', 'faceZones', 'pointZones')

_HASH_BYTES = 1 << 20


class FoamMeshExportError(Exception):
    """A ``.foammesh`` that was not written, or not unpacked.

    ``code`` is stable for callers and tests; ``failures`` holds the final
    check's failures when that is why.
    """

    def __init__(self, code: str, message: str, failures=()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.failures = list(failures)


@dataclass(frozen=True)
class FoamMeshExport:
    """One ``.foammesh`` written."""

    path: Path
    document: dict = field(default_factory=dict)
    entries: tuple = ()
    total_bytes: int = 0

    def summary(self) -> dict:
        """What an export result names: the file, its manifest, its verdict."""
        validation = self.document.get('validation') or {}
        details = self.document.get('meshDetails') or {}
        return {
            'path': self.path.name,
            'bytes': int(self.total_bytes),
            'schema': v2.SCHEMA_ID,
            'schemaVersion': v2.SCHEMA_VERSION,
            'target': self.document.get('target', ''),
            'route': self.document.get('route', ''),
            'status': validation.get('status', ''),
            'warnings': list(validation.get('warnings') or ()),
            'detailLevel': details.get('level', 'none'),
            'notes': list(details.get('notes') or ()) + [
                note for region in self.document.get('regions') or ()
                for note in region.get('notes') or ()],
            'hasSetup': v2.has_setup(self.document.get('setup')),
        }


def _provenance(document: dict, source_case, foamcad) -> dict:
    run = None
    if source_case is not None:
        try:
            from foammesh.core.gmsh.manifest import accepted_run_engine

            kept = accepted_run_engine(source_case)
        except Exception:  # noqa: BLE001 - provenance never loses an export
            kept = None
        if kept:
            run = {'engine': kept.get('engine_id', ''),
                   'runId': kept.get('run_id', '')}
    producer = document.get('producer') or {}
    return {
        'application': producer.get('application', 'FoamMesh'),
        'version': producer.get('version', ''),
        'exportedAt': producer.get('exportedAt', ''),
        'route': document.get('route', ''),
        'target': document.get('target', ''),
        'run': run,
        'meshRevision': (document.get('mesh') or {}).get('revision', ''),
        # Filled when the geometry came from a .foamcad: the file's name,
        # revision and checksum (R16). Never a path on this machine.
        'foamcad': dict(foamcad) if foamcad else None,
    }


def foamcad_origin(db) -> dict | None:
    """The record of the ``.foamcad`` the case's geometry came from.

    A FoamCAD load keeps the model it loaded in the project's set-up data
    (``setupData/document``, ``model``). This is that record as the export
    carries it: the file's name, the model's name and revision, and the
    file's SHA-256. Never a path on this machine. ``None`` for a case that
    was not made from a FoamCAD model.
    """
    import json
    import re

    section = (v1.project_document(db) or {}).get('setupData')
    raw = section.get('document') if isinstance(section, dict) else None
    if not raw:
        return None
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    model = stored.get('model') if isinstance(stored, dict) else None
    if not isinstance(model, dict) or not model.get('document'):
        return None
    name = re.split(r'[\\/]', str(model.get('file') or ''))[-1]
    return {'file': name or str(model['document']),
            'document': str(model['document']),
            'revision': model.get('revision'),
            'sha256': model.get('sha256') or None}


def _mesh_files(case_root: Path) -> list[tuple[str, Path]]:
    """``(path relative to the case root, file)`` of everything packed."""
    found: list[tuple[str, Path]] = []
    properties = case_root / 'constant' / 'regionProperties'
    if properties.is_file():
        found.append((properties.relative_to(case_root).as_posix(),
                      properties))
    for _name, poly_mesh, _kind in v1.mesh_regions(case_root):
        for item in MESH_ENTRIES:
            for candidate in (poly_mesh / item, poly_mesh / (item + '.gz')):
                if candidate.is_file():
                    found.append((candidate.relative_to(case_root).as_posix(),
                                  candidate))
                    break
    return found


def pack_openfoam_case(case_root, destination, *, source_case=None, db=None,
                       couplings=None, route: str = '',
                       setup: dict | None = None,
                       check_mesh: dict | None = None,
                       layers: dict | None = None, foamcad: dict | None = None,
                       cell_level: str = 'auto',
                       free_bytes: int | None = None,
                       chunk_bytes: int = container.DEFAULT_CHUNK_BYTES
                       ) -> FoamMeshExport:
    """Write the exported OpenFOAM case at *case_root* as *destination*.

    *case_root* is a finished authored export; nothing in it is changed.
    *source_case*, *db*, *couplings* and *route* mean what they mean to
    :func:`handoff.build_openfoam_document`. *setup* is the case's set-up
    data, *check_mesh* and *layers* the quality records of this mesh, and
    *foamcad* the record of the ``.foamcad`` the geometry came from.

    Raises :class:`FoamMeshExportError` ``verification_failed`` and writes
    nothing when the exported mesh does not carry what was authored.
    """
    case_root = Path(case_root)
    destination = Path(destination)
    document = v2.build_openfoam_document(
        case_root, source_case=source_case, db=db, couplings=couplings,
        route=route, setup=setup, check_mesh=check_mesh, layers=layers,
        cell_level=cell_level, free_bytes=free_bytes)
    failures = (document.get('validation') or {}).get('failures') or []
    if failures:
        raise FoamMeshExportError(
            'verification_failed',
            'The exported mesh does not carry what was authored, so no '
            '.foammesh was written: '
            + '; '.join(item.get('message', '') for item in failures),
            failures)
    problems = v2.schema_problems(document)
    if problems:
        raise FoamMeshExportError(
            'manifest_invalid',
            'The manifest FoamMesh built does not match its own schema, so '
            'no .foammesh was written: ' + '; '.join(problems[:5]))

    flags = 0
    if v2.has_setup(document.get('setup')):
        flags |= container.FLAG_HAS_SETUP
    if foamcad:
        flags |= container.FLAG_FROM_FOAMCAD
    try:
        with container.FoamMeshFileWriter(destination, flags=flags,
                                          chunk_bytes=chunk_bytes) as writer:
            writer.add_json(v2.MANIFEST_ENTRY, document)
            writer.add_json(PROVENANCE_ENTRY,
                            _provenance(document, source_case, foamcad))
            if check_mesh is not None:
                writer.add_json(CHECK_MESH_ENTRY, check_mesh)
            if layers:
                writer.add_json(LAYERS_ENTRY, layers)
            for relative, path in _mesh_files(case_root):
                writer.add_file(f'{v2.OPENFOAM_ROOT}/{relative}', path)
            entries = writer.names
        # Read back what was written before it is called an export.
        with container.FoamMeshFile(destination) as written:
            written.verify()
    except container.FoamMeshFileError as error:
        _remove(destination)
        raise FoamMeshExportError(error.code, error.message) from error
    except OSError as error:
        _remove(destination)
        raise FoamMeshExportError(
            'not_written', f'{destination.name} could not be written: '
            f'{error.strerror or error}.') from error
    return FoamMeshExport(destination, document, tuple(entries),
                          destination.stat().st_size)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Reading a .foammesh back
# --------------------------------------------------------------------------- #

def _checked_manifest(archive: container.FoamMeshFile) -> dict:
    document = archive.read_json(v2.MANIFEST_ENTRY)
    if not isinstance(document, dict) \
            or document.get('schema') != v2.SCHEMA_ID:
        raise FoamMeshExportError(
            'manifest_invalid',
            f'{archive.path.name} holds no FoamMesh manifest.')
    version = document.get('schemaVersion')
    if version != v2.SCHEMA_VERSION:
        raise FoamMeshExportError(
            'unsupported_manifest',
            f'{archive.path.name} holds manifest version {version}; this '
            f'FoamMesh reads version {v2.SCHEMA_VERSION}. Open it with a '
            f'newer FoamMesh.')
    return document


def read_manifest(path) -> dict:
    """The manifest of the ``.foammesh`` at *path*."""
    try:
        with container.FoamMeshFile(path) as archive:
            return _checked_manifest(archive)
    except container.FoamMeshFileError as error:
        raise FoamMeshExportError(error.code, error.message) from error


def _sha256(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, 'rb') as stream:
        while True:
            block = stream.read(_HASH_BYTES)
            if not block:
                break
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def unpack_openfoam(path, destination) -> dict:
    """Unpack the OpenFOAM mesh of the ``.foammesh`` at *path*.

    The case is written under the folder *destination* (``constant/…``),
    which must not hold a ``constant`` folder yet. Every mesh file is checked
    against the manifest's checksum once it is on disk. Returns the manifest.
    """
    destination = Path(destination)
    if (destination / 'constant').exists():
        raise FoamMeshExportError(
            'destination_not_empty',
            f'{destination} already holds a constant folder, so the mesh '
            f'was not unpacked into it.')
    try:
        with container.FoamMeshFile(path) as archive:
            document = _checked_manifest(archive)
            if document.get('target') != 'openfoam':
                raise FoamMeshExportError(
                    'not_an_openfoam_mesh',
                    f'{archive.path.name} holds an SU2 mesh, not an '
                    f'OpenFOAM mesh.')
            archive.extract_tree(v2.OPENFOAM_ROOT, destination)
    except container.FoamMeshFileError as error:
        raise FoamMeshExportError(error.code, error.message) from error
    for relative, record in ((document.get('mesh') or {}).get('files')
                             or {}).items():
        # The manifest is read from a file anyone can write: its paths are
        # held to the unpacked case as the archive's own names are.
        try:
            relative = container.safe_entry_name(relative)
        except container.FoamMeshFileError as error:
            raise FoamMeshExportError(error.code, error.message) from error
        target = destination.joinpath(*relative.split('/'))
        found = _sha256(target) if target.is_file() else ('', -1)
        if found != (record.get('sha256'), record.get('bytes')):
            raise FoamMeshExportError(
                'mesh_changed',
                f'{relative} in {Path(path).name} is not the file its '
                f'manifest describes, so the mesh was not accepted.')
    return document
