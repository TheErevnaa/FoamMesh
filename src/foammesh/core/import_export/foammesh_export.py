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
            # R13: whether the exported mesh was checked, and the verdict.
            'checkMesh': _check_line(details.get('checkMesh')),
        }


def _check_line(check) -> dict | None:
    if not isinstance(check, dict):
        return None
    line = {key: check.get(key) for key in (
        'source', 'reason', 'meshOk', 'failedChecks', 'maxNonOrthogonality',
        'maxSkewness', 'maxAspectRatio')}
    # DP-6678. meshOk is about the plain checks; what only an extra check
    # (-allGeometry, -allTopology) found is named beside it.
    line['extraChecksFailed'] = list(dict.fromkeys(
        str(item.get('check')) for item in check.get('extraChecksFailed')
        or () if isinstance(item, dict) and item.get('check')))
    return line


def _provenance(document: dict, source_case, foamcad,
                extra: dict | None = None) -> dict:
    """``provenance.json``: who made the mesh, from what, and how.

    *extra* holds what only the running application can read (the sizing
    summary from the project); everything else is read from the case.
    """
    from foammesh.core.import_export import foammesh_records as records

    extra = dict(extra or {})
    run = None
    if source_case is not None:
        try:
            run = records.run_record(source_case) or None
        except Exception:  # noqa: BLE001 - provenance never loses an export
            run = None
    producer = document.get('producer') or {}
    try:
        case_id = records.case_id(source_case)
        geometry = records.source_geometry(source_case)
    except Exception:  # noqa: BLE001
        case_id, geometry = None, []
    return {
        # The FoamMesh case this mesh came from, so FoamFlow can tell a
        # re-export of the same case from a new one (part 3, G8).
        'caseId': case_id,
        'settingsFingerprint': (run or {}).get('settingsFingerprint'),
        'sizing': extra.get('sizing'),
        # The unit each geometry was drawn in and its scale to metres.
        'sourceGeometry': geometry,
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
                       layer_record: dict | None = None,
                       provenance: dict | None = None,
                       cell_level: str = 'auto',
                       free_bytes: int | None = None,
                       chunk_bytes: int = container.DEFAULT_CHUNK_BYTES,
                       mesh_layout: dict | None = None,
                       extrusion=(), check=None) -> FoamMeshExport:
    """Write the exported OpenFOAM case at *case_root* as *destination*.

    *case_root* is a finished authored export; nothing in it is changed.
    *source_case*, *db*, *couplings* and *route* mean what they mean to
    :func:`handoff.build_openfoam_document`. *setup* is the case's set-up
    data, *check_mesh* (:func:`foammesh_records.check_summary`) and *layers*
    (``{region: {patch: record}}``) the quality records of this mesh, with
    *layer_record* the whole ``quality/layers.json`` document, *foamcad* the
    record of the ``.foamcad`` the geometry came from, and *provenance* what
    ``provenance.json`` takes from the project (``{'sizing': ...}``).
    *check* (DP-7747) is called while the mesh is packed; what it raises
    stops the export, and no file is left.

    Raises :class:`FoamMeshExportError` ``verification_failed`` and writes
    nothing when the exported mesh does not carry what was authored.
    """
    case_root = Path(case_root)
    destination = Path(destination)
    document = v2.build_openfoam_document(
        case_root, source_case=source_case, db=db, couplings=couplings,
        route=route, setup=setup, check_mesh=check_mesh, layers=layers,
        cell_level=cell_level, free_bytes=free_bytes,
        mesh_layout=mesh_layout, extrusion=extrusion)
    failures = (document.get('validation') or {}).get('failures') or []
    if failures:
        raise FoamMeshExportError(
            'verification_failed',
            'The exported mesh does not carry what was authored, so no '
            '.foammesh was written: '
            + '; '.join(item.get('message', '') for item in failures),
            failures)
    v1.note_stopped_check(                                      # DP-8911
        document, (check_mesh or {}).get('stopped'))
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
                            _provenance(document, source_case, foamcad,
                                        provenance))
            if check_mesh is not None:
                writer.add_json(CHECK_MESH_ENTRY, check_mesh)
            if layers:
                writer.add_json(LAYERS_ENTRY, dict(layer_record,
                                                   byPatch=layers)
                                if layer_record else layers)
            for relative, path in _mesh_files(case_root):
                writer.add_file(f'{v2.OPENFOAM_ROOT}/{relative}', path,
                                check=check)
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


def su2_document(su2_path, *, source_case=None, db=None,
                 setup: dict | None = None,
                 check_mesh: dict | None = None) -> dict:
    """The version 2 manifest of the exported SU2 file at *su2_path*.

    The version 1 document is the sidecar the SU2 export wrote beside the
    file (``<stem>.foammesh_handoff.json``: markers with their source
    surfaces and purposes, the periodic pairs with their transform, the
    final check). Version 2 adds what the OpenFOAM side adds (R15): the
    marker geometry, the mesh's counts, box, volume and cell sizes, the
    ``setup`` block, the region's type and inside point from the project
    when the mesh is one region (an SU2 file is one zone), and the export
    block. ``mesh.root`` is ``su2``.
    """
    import json

    from foammesh.core.mesh import su2_details

    su2_path = Path(su2_path)
    sidecar = su2_path.with_name(su2_path.stem + v1.SU2_SIDECAR_SUFFIX)
    try:
        document = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise FoamMeshExportError(
            'manifest_invalid', f'the SU2 export wrote no readable hand-off '
            f'record beside {su2_path.name}: {error}') from error
    regions = v1._region_records(db) if db is not None else {}
    # DP-7741. The set-up data and the inside point go with the mesh, as they
    # do in an OpenFOAM file. (The run's own .su2 is a mesh that never moved.)
    matrix = v2._mesh_frame(source_case)
    if setup is None and db is not None:
        setup = v2.setup_from_project(db, matrix)
    if matrix is not None:
        inside = v1.inside_points(source_case, regions)
        regions = {name: {**record, 'insidePoint': list(
            inside.get(name) or ()) or record.get('insidePoint')}
                   for name, record in regions.items()}
    details = {region['name']: su2_details.measure(su2_path)
               for region in document.get('regions') or ()}
    upgraded = v2.upgrade(document, details=details, setup=setup,
                          check_mesh=check_mesh, root=v2.SU2_ROOT,
                          regions=regions)
    # DP-6975. An SU2 pair is measured, not judged by its coupling.
    v2.verify_su2_relations(upgraded, su2_path)
    if len(upgraded['regions']) == 1 and len(regions) == 1:
        # One zone, one region: its type is the project's region's.
        record = next(iter(regions.values())) or {}
        kind = str(record.get('type') or '')
        region = upgraded['regions'][0]
        if region.get('fluidSolid') == 'unknown' and kind in ('fluid',
                                                               'solid'):
            region['fluidSolid'] = kind
            region['id'] = region.get('id') or record.get('id')
    return upgraded


def pack_su2(su2_path, destination, *, source_case=None, db=None,
             setup: dict | None = None, check_mesh: dict | None = None,
             foamcad: dict | None = None, provenance: dict | None = None,
             chunk_bytes: int = container.DEFAULT_CHUNK_BYTES,
             check=None) -> FoamMeshExport:
    """Write the exported SU2 file at *su2_path* as *destination* (R16).

    One mesh per file: ``handoff.json`` (target ``su2``), ``provenance.json``,
    ``quality/checkMesh.json`` when a check is given, and
    ``su2/<name>.su2``. Refused, with nothing written, when the SU2 export's
    final check failed or the manifest does not match its schema. *check*
    (DP-7843) is called while the mesh is packed; what it raises ends it.
    """
    from foammesh.core.import_export import foammesh_records as records

    su2_path = Path(su2_path)
    destination = Path(destination)
    if check_mesh is None and source_case is not None:
        check_mesh = records.su2_check(source_case, su2_path)
    document = su2_document(su2_path, source_case=source_case, db=db,
                            setup=setup, check_mesh=check_mesh)
    failures = (document.get('validation') or {}).get('failures') or []
    if failures:
        raise FoamMeshExportError(
            'verification_failed',
            'The exported SU2 mesh does not carry what was authored, so no '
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
                            _provenance(document, source_case, foamcad,
                                        provenance))
            if check_mesh is not None:
                writer.add_json(CHECK_MESH_ENTRY, check_mesh)
            writer.add_file(f'{v2.SU2_ROOT}/{su2_path.name}', su2_path,
                            check=check)
            entries = writer.names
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


def su2_pipeline_text(name: str) -> str:
    """Why the file *name*, which holds an SU2 mesh only, is refused, and the
    program that opens it. One text wherever it is refused (DP-6911, user,
    2026-12-30)."""
    return (f'{name} was saved in the SU2 pipeline, so it can be opened only '
            f'in SU2Flow. FoamMesh and FoamFlow cannot load it: an SU2 mesh '
            f'is not turned into an OpenFOAM mesh.')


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
                    su2_pipeline_text(archive.path.name))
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


def unpack_su2(path, destination) -> tuple[dict, Path]:
    """Unpack the SU2 mesh of the ``.foammesh`` at *path* into the folder
    *destination*. Returns the manifest and the ``.su2`` written; the file
    is checked against the manifest's checksum, as an OpenFOAM mesh is."""
    destination = Path(destination)
    try:
        with container.FoamMeshFile(path) as archive:
            document = _checked_manifest(archive)
            if document.get('target') != 'su2':
                raise FoamMeshExportError(
                    'not_an_su2_mesh',
                    f'{archive.path.name} holds an OpenFOAM mesh, not an '
                    f'SU2 mesh.')
            archive.extract_tree(v2.SU2_ROOT, destination)
    except container.FoamMeshFileError as error:
        raise FoamMeshExportError(error.code, error.message) from error
    files = (document.get('mesh') or {}).get('files') or {}
    written = None
    for relative, record in files.items():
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
        written = target
    if written is None:
        raise FoamMeshExportError(
            'manifest_invalid', f'{Path(path).name} names no SU2 file.')
    return document, written
