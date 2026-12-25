"""Safe native OpenFOAM polyMesh replacement/import."""
from __future__ import annotations

import gzip
import shutil
import zlib
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from foammesh.core.case import (
    CaseMetadata, CaseMetadataError, MeshOrigin, classify_case,
    copy_case_directory, fingerprint_poly_mesh, load_case_metadata,
    record_artifact_event, save_case_metadata,
)
from foammesh.core.case.mesh_guard import replaces_case_mesh
from foammesh.core.mesh import MeshRecoveryPoint, MeshRecoveryService
from foammesh.core.quality.layer_report import put_layer_record
from foammesh.core.quantities import names_text
from foammesh.support.utils import put_back_retrying, replace_retrying


@dataclass(frozen=True)
class NativeMeshImportResult:
    source_case: Path
    target_case: Path
    fingerprint: str
    recovery: MeshRecoveryPoint | None
    #: What the person should know of the mesh that was taken.
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {'source_case': str(self.source_case), 'target_case': str(self.target_case),
                'fingerprint': self.fingerprint,
                'recovery_id': self.recovery.recovery_id if self.recovery else None}


#: What :class:`PolyMeshReadError` says of files no solver could use either.
#: Its other reasons (an encoding this program does not know, a mesh larger
#: than the free memory) say nothing against the mesh, which is imported.
_DAMAGED = frozenset({
    'not_a_foam_file', 'malformed_list', 'malformed_boundary',
    'inconsistent_mesh'})


def mesh_damage(poly_mesh: str | Path) -> str:
    """Why the mesh in *poly_mesh* cannot be used, or ``''``.

    DP-7427. Every list is read, not only the headers: a ``faces`` file cut
    off half way has a good header.
    """
    from foammesh.core.mesh.poly_mesh_boundary import (
        PolyMeshReadError, read_counts, read_poly_mesh)
    from foammesh.core.mesh.poly_mesh_topology import (
        TopologyBudget, read_memory_estimate)
    try:
        counts = read_counts(poly_mesh)
        TopologyBudget().check_memory(read_memory_estimate(
            counts.points, counts.faces, counts.internal_faces,
            [(size, counts.formats.get(name) == 'binary')
             for name, size in counts.file_bytes.items()]),
            path=Path(poly_mesh))
        read_poly_mesh(poly_mesh, layout_expectation='any')
    except PolyMeshReadError as error:
        return str(error) if error.reason in _DAMAGED else ''
    except (EOFError, gzip.BadGzipFile, zlib.error) as error:
        return f'a compressed file cannot be unpacked: {error}'
    except (UnicodeDecodeError, MemoryError):
        return ''
    return ''


def _whole(poly_mesh: Path) -> bool:
    from foammesh.core.case.model import is_whole_poly_mesh
    return poly_mesh.is_dir() and is_whole_poly_mesh(poly_mesh)


def _time_meshes(source: Path) -> list[Path]:
    """The time folders of *source* that hold a whole mesh, oldest first.

    A mesh that moves writes its points alone into a time folder; that is no
    mesh of its own.
    """
    found = []
    for folder in source.iterdir() if source.is_dir() else ():
        try:
            time = float(folder.name)
        except ValueError:
            continue
        if _whole(folder / 'polyMesh'):
            found.append((time, folder))
    return [folder for _time, folder in sorted(found)]


def find_source_mesh(source_case: str | Path) -> tuple[Path | None, str]:
    """``(polyMesh folder, what to say of the choice)`` for a chosen folder.

    The folder is a case, or one that holds a ``polyMesh`` itself: the
    ``constant/<region>`` of a case with regions, or one time of a case.

    DP-7825. A mesher that does not overwrite leaves its result in a time
    folder and the mesh it began with in ``constant``: the newest is taken,
    as OpenFOAM itself does, and the choice is said.
    """
    source = Path(source_case).resolve()
    own = classify_case(source).poly_mesh_path
    times = _time_meshes(source)
    if times:
        newest = times[-1]
        others = [folder.name for folder in times[:-1]]
        if own is not None:
            others.insert(0, 'constant')
        if not others:
            return newest / 'polyMesh', ''
        return newest / 'polyMesh', (
            f'{source.name} holds a mesh in {", ".join(others)} and in the '
            f'time folder {newest.name}. The newest, {newest.name}, was '
            'imported. To import another one, choose its folder instead of '
            'the case.')
    if own is None:
        for folder in (source / 'polyMesh', source):
            if _whole(folder):
                return folder, ''
    return own, ''


def _no_mesh(source: Path) -> str:
    """Why *source* cannot be imported, with the way on (DP-7826)."""
    regions = sorted(
        folder.name for folder in (source / 'constant').iterdir()
        if _whole(folder / 'polyMesh')) if (
            source / 'constant').is_dir() else []
    if regions:
        return (
            f'{source.name} is a case with regions: it has no mesh in '
            f'constant/polyMesh, and one for each of {names_text(regions)}. '
            'They are imported one at a time: choose the folder '
            f'constant/{regions[0]} of the case.')
    return 'source case has no complete constant/polyMesh'


def refuse_damaged_mesh(source_case: str | Path) -> None:
    """Raise ``ValueError`` when the mesh of *source_case* is damaged."""
    poly_mesh, _said = find_source_mesh(source_case)
    damage = mesh_damage(poly_mesh) if poly_mesh is not None else ''
    if damage:
        raise ValueError(
            f'the mesh was not imported, because its files are damaged: '
            f'{damage}. Nothing in this case has changed.')


class NativeMeshImportService:
    """Copy a source polyMesh into a target case without corrupting either case."""

    def __init__(self, recovery: MeshRecoveryService | None = None):
        self._recovery = recovery or MeshRecoveryService()

    def import_into_copy(self, source_case: str | Path, current_case: str | Path,
                         destination: str | Path, *,
                         source_read: bool = False, check=None, progress=None,
                         committing=None) -> NativeMeshImportResult:
        """§13.1 copy choice: import into a copy of the open case, leaving it untouched.

        *check*, *progress* and *committing* are those of
        :func:`copy_case_directory`; *committing* is called at the end."""
        if not source_read:
            refuse_damaged_mesh(source_case)
        copied = copy_case_directory(current_case, destination, check=check,
                                     progress=progress)
        try:
            result = self.import_from_case(source_case, copied.destination,
                                           source_read=True)
            if committing is not None:
                committing()
            return result
        except Exception:
            shutil.rmtree(copied.destination, ignore_errors=True)
            raise

    @replaces_case_mesh(lambda self, source, target, *_a, **_k: target)
    def import_from_case(self, source_case: str | Path, target_case: str | Path,
                         *, source_read: bool = False,
                         source_file: str = '') -> NativeMeshImportResult:
        """``source_read``: :func:`refuse_damaged_mesh` was asked already.
        ``source_file``: the file *source_case* was unpacked from."""
        source = Path(source_case).resolve()
        target = Path(target_case).resolve()
        source_mesh, said = find_source_mesh(source)
        if source_mesh is None:
            raise ValueError(_no_mesh(source))
        if source == target:
            raise ValueError('source and target cases must be different')
        if not source_read:
            refuse_damaged_mesh(source)

        target_mesh = target / 'constant' / 'polyMesh'
        target_mesh.parent.mkdir(parents=True, exist_ok=True)
        before = fingerprint_poly_mesh(target_mesh).digest if target_mesh.is_dir() else None
        recovery = self._recovery.snapshot(target, operation='native_mesh_import') if target_mesh.is_dir() else None
        staging = target_mesh.with_name(f'.polyMesh.import-{uuid4().hex}')
        displaced = target_mesh.with_name(f'.polyMesh.displaced-{uuid4().hex}')
        try:
            shutil.copytree(source_mesh, staging, copy_function=shutil.copy2)
            fingerprint = fingerprint_poly_mesh(staging)
            if target_mesh.exists():
                replace_retrying(target_mesh, displaced)
            replace_retrying(staging, target_mesh)
            provenance = {'source_case': str(source), 'importer': 'native_polyMesh'}
            if source_mesh != source / 'constant' / 'polyMesh':
                provenance['source_mesh'] = str(source_mesh)
            try:
                previous = load_case_metadata(target)
            except CaseMetadataError:
                metadata = CaseMetadata.external_mesh(
                    fingerprint, origin=MeshOrigin.IMPORTED, provenance=provenance)
            else:
                metadata = previous.with_external_mesh(
                    fingerprint, origin=MeshOrigin.IMPORTED, provenance=provenance)
            save_case_metadata(target, metadata)
            if recovery is not None:
                # DP-7830. Restore previous mesh reads available points only.
                self._recovery.mark_available(recovery)
            # DP-7832. The layers of the replaced mesh are none of this one's.
            put_layer_record(target, None)
            record_artifact_event(
                target, operation='import:native_polyMesh', status='applied',
                command=('native_polyMesh_import', str(source)),
                before_fingerprint=before, after_fingerprint=fingerprint.digest,
                recovery_id=recovery.recovery_id if recovery else None,
                recovery_status='available' if recovery else 'not_required',
                details={'source_file': str(source_file)} if source_file
                else {'source_case': str(source)})
            shutil.rmtree(displaced, ignore_errors=True)
            return NativeMeshImportResult(
                source, target, fingerprint.digest, recovery,
                (said,) if said else ())
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            if displaced.exists():
                put_back_retrying(displaced, target_mesh)
            elif recovery is not None:
                self._recovery.restore(target, recovery)
            raise
