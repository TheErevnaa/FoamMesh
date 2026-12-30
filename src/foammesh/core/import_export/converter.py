"""Staged, capability-gated OpenFOAM mesh-converter adapters.

Converters write ``constant/polyMesh`` into their working directory.  This
service therefore treats them as recoverable mesh mutations: it snapshots a
current mesh, runs an argv-only command, validates the resulting polyMesh, and
only then commits external-mesh provenance.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import shutil
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from foammesh.core.case import (
    CaseMetadata, CaseMetadataError, MeshOrigin, classify_case,
    fingerprint_poly_mesh, load_case_metadata, record_artifact_event,
    save_case_metadata,
)
from foammesh.core.case.mesh_guard import first_case, replaces_case_mesh
from foammesh.core.jobs import (
    JobManager, JobRequest, JobResult, JobStatus, pipeline_cancel)
from foammesh.core.mesh import MeshRecoveryPoint, MeshRecoveryService
from foammesh.core.quality.layer_report import put_layer_record
from foammesh.core.quantities import names_text
from foammesh.support.utils import put_back_retrying, replace_retrying

from . import gmsh_mesh


class ConverterFormat(str, Enum):
    FLUENT = 'fluent'
    GMSH = 'gmsh'
    GAMBIT = 'gambit'
    IDEAS_UNV = 'ideas_unv'
    ANSYS = 'ansys'
    CFX4 = 'cfx4'
    STAR_CD = 'star_cd'
    PLOT3D = 'plot3d'

    @property
    def spec(self):
        from foammesh.core.format_registry import converter_spec
        return converter_spec(self.value)

    @property
    def utility_name(self) -> str:
        return self.spec.capability.removeprefix('utility:')

    @property
    def label(self) -> str:
        return self.spec.display_name

    @property
    def extensions(self) -> tuple[str, ...]:
        return self.spec.extensions

    def file_filter(self) -> str:
        patterns = ' '.join(f'*{extension}' for extension in self.extensions)
        return f'{self.label} ({patterns})'


#: The utility for the files of pro-STAR 4; star3ToFoam reads those of 3.
_STAR4 = 'star4ToFoam'
#: The utility for a Fluent file with polyhedra; fluentMeshToFoam knows
#: tetrahedra, hexahedra, pyramids and wedges alone.
_FLUENT_3D = 'fluent3DMeshToFoam'


def _has_polyhedra(source: Path) -> bool:
    """Whether a Fluent file has polyhedral cells (type 7).

    A section of cells of one type names it; one of several types (0) lists
    the type of every cell after its opening line.
    """
    try:
        state = source.stat()
    except OSError:
        return False
    return _polyhedra_in(source, state.st_size, state.st_mtime_ns)


@lru_cache(maxsize=16)
def _polyhedra_in(source: Path, _size: int, _changed: int) -> bool:
    title = re.compile(rb'\s*\(\s*12\s*\(([^()]*)\)(.*)', re.S)
    listed = False
    with source.open('rb') as lines:
        for line in lines:
            if listed:
                if b'7' in line.split(b')')[0].replace(b'(', b' ').split():
                    return True
                listed = b')' not in line
            elif b'(12' in line or b'( 12' in line:
                found = title.match(line)
                words = found.group(1).split() if found else []
                if len(words) < 5 or words[0] == b'0':
                    continue                # the count of all the cells
                if int(words[4], 16) == 7:
                    return True
                if int(words[4], 16) == 0:
                    rest = found.group(2)
                    if b'7' in rest.split(b')')[0].replace(b'(', b' ').split():
                        return True
                    listed = b')' not in rest
    return False


def _star_files(source: Path) -> list[Path]:
    """The files of one STAR-CD mesh: they share a name."""
    return [item for item in sorted(source.parent.glob('*'))
            if item.stem == source.stem and item.is_file()
            and item.suffix.lower() in ('.vrt', '.cel', '.bnd', '.cpl')]


@dataclass(frozen=True)
class ConverterRequest:
    format: ConverterFormat
    source: Path
    #: The unit the lengths in the file are in; the mesh is made in metres.
    unit: str = 'm'

    def validate(self):
        from .mesh_file_size import UNITS
        if self.unit not in UNITS:
            raise ValueError(
                f'the unit of a mesh file is one of: {", ".join(UNITS)}')
        if not self.source.is_file():
            raise FileNotFoundError(f'converter source does not exist: {self.source}')
        if self.source.suffix.lower() not in self.format.extensions:
            allowed = ', '.join(self.format.extensions)
            raise ValueError(f'{self.format.label} requires one of: {allowed}')

    @property
    def utility_name(self) -> str:
        """The utility for this file: pro-STAR 4 files have one of their own,
        and so have Fluent files with polyhedra."""
        if self._is_star4():
            return _STAR4
        if (self.format is ConverterFormat.FLUENT
                and _has_polyhedra(self.source)):
            return _FLUENT_3D
        return self.format.utility_name

    def _is_star4(self) -> bool:
        """DP-8895. star3ToFoam called a pro-STAR 4 file damaged. Its files
        begin with a line that says what they are."""
        if self.format is not ConverterFormat.STAR_CD:
            return False
        for item in _star_files(self.source):
            with item.open('rb') as start:
                if start.read(8) == b'PROSTAR_':
                    return True
        return False

    def argv(self, utility: str) -> tuple[str, ...]:
        if not utility:
            raise ValueError(f'{self.utility_name} is not available')
        self.validate()
        return utility, str(self.source)


@dataclass(frozen=True)
class ConverterImportResult:
    request: ConverterRequest
    target_case: Path
    job: JobResult
    recovery: MeshRecoveryPoint | None
    restored: bool
    fingerprint: str | None = None
    #: Why nothing came in: the utility's own reason, or what it left behind.
    validation_error: str | None = None
    #: What of the file is not in the mesh that came in.
    warnings: tuple[str, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.job.status is JobStatus.DONE and not self.restored and self.fingerprint is not None

    def to_dict(self) -> dict:
        return {
            'format': self.request.format.value,
            'unit': self.request.unit,
            'source': str(self.request.source),
            'target_case': str(self.target_case),
            'job': self.job.to_dict(),
            'recovery_id': self.recovery.recovery_id if self.recovery else None,
            'restored': self.restored,
            'fingerprint': self.fingerprint,
            'validation_error': self.validation_error,
        }


#: The Load mesh row that runs ``mesh.import.foammesh`` (Plan 54 AA3).
FOAMMESH_HANDOFF_ENTRY = 'foammesh'


@dataclass(frozen=True)
class MeshImportEntry:
    """Chooser row: every format stays visible with a truthful reason (§13.4)."""
    entry_id: str
    label: str
    available: bool
    reason: str = ''
    file_filter: str = ''
    maturity: str = 'stable'
    provider: str = ''

    def to_dict(self) -> dict:
        return {'entry_id': self.entry_id, 'label': self.label,
                'available': self.available, 'reason': self.reason,
                'file_filter': self.file_filter, 'maturity': self.maturity,
                'provider': self.provider}


def extract_converter_warnings(output: str, *, limit: int = 8) -> tuple[str, ...]:
    """Surface converter warning lines (v13 notes ASCII/conversion limitations)."""
    warnings = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered.startswith(('--> foam warning', 'warning', 'foam warning')) or ' warning:' in lowered:
            warnings.append(stripped)
    deduplicated = list(dict.fromkeys(warnings))
    if len(deduplicated) > limit:
        return tuple(deduplicated[:limit] + [f'... and {len(deduplicated) - limit} more warnings (see log)'])
    return tuple(deduplicated)


class ConverterImportService:
    """Import a neutral mesh using a discovered OpenFOAM converter utility."""

    def __init__(self, utilities: dict[str, str] | None = None,
                 jobs: JobManager | None = None, recovery: MeshRecoveryService | None = None,
                 *, launcher=None):
        self._utilities = dict(utilities or {})
        self._jobs = jobs or JobManager()
        self._recovery = recovery or MeshRecoveryService()
        self._launcher = launcher

    def available_formats(self) -> tuple[ConverterFormat, ...]:
        return tuple(fmt for fmt in ConverterFormat if self._utilities.get(fmt.utility_name))

    def import_entries(self) -> tuple[MeshImportEntry, ...]:
        """Native import plus every converter, disabled with a reason when absent."""
        from foammesh.core.format_registry import (
            FOAMMESH_IMPORT_FORMAT_ID, format_spec)
        native = format_spec('mesh.native.import')
        handoff = format_spec(FOAMMESH_IMPORT_FORMAT_ID)   # DP-6667
        entries = [MeshImportEntry(
            'native', native.display_name, True, maturity=native.maturity.value,
            provider=native.provider),
            # Plan 54 AA3. A FoamMesh hand-off (Export → FoamMesh file)
            # brought back as the case's mesh, beside the native import:
            # mesh.import.foammesh.
            MeshImportEntry(
                FOAMMESH_HANDOFF_ENTRY, handoff.display_name, True,
                file_filter='FoamMesh hand-off (*.foammesh)',
                maturity=handoff.maturity.value, provider=handoff.provider)]
        for fmt in ConverterFormat:
            available = bool(self._utilities.get(fmt.utility_name))
            spec = fmt.spec
            entries.append(MeshImportEntry(
                fmt.value, fmt.label, available,
                '' if available else
                f'{fmt.utility_name} was not found in the configured OpenFOAM environment',
                fmt.file_filter(), spec.maturity.value, spec.provider))
        return tuple(entries)

    async def import_file(self, target_case: str | Path, request: ConverterRequest) -> ConverterImportResult:
        target = Path(target_case).resolve()
        if not target.is_dir():
            raise FileNotFoundError(f'target case does not exist: {target}')
        request = replace(request, source=Path(request.source).resolve())
        # One Cancel for all of it, also between two programs.
        token = pipeline_cancel.start(target)
        try:
            return await self._import(target, request, token)
        finally:
            pipeline_cancel.finish(token)

    async def _import(self, target, request, token) -> ConverterImportResult:
        # The first look at the file is off the window's thread, and is kept.
        utility = self._utilities.get(
            await asyncio.to_thread(lambda: request.utility_name))
        semantic = request.argv(request.utility_name)[1:]
        # The files can be large, and the window runs this coroutine: only
        # the start of a program and the wait for it stay on its thread.
        written = (await asyncio.to_thread(gmsh_mesh.msh_format, request.source)
                   if request.format is ConverterFormat.GMSH else None)
        profile = None
        if written is not None and not written.readable:
            profile = gmsh_mesh.gmsh_profile()
            if profile is None:
                raise ValueError(gmsh_mesh.no_gmsh(
                    request.source.name, written))
        mesh, recovery, before, staging = await asyncio.to_thread(
            self._make_ready, target, request)
        come, argv = _Come(), ()
        try:
            token.check()
            if profile is not None:
                launch = await asyncio.to_thread(
                    gmsh_mesh.launch, profile, request.source, staging)
                job = await self._run(target, request, staging, launch.argv,
                                      launch.cleanup_argv, log='-format')
                said = gmsh_mesh.answer(staging)
                if job.status is not JobStatus.DONE or said.get('error'):
                    reason = (None if job.status is JobStatus.CANCELLED else
                              gmsh_mesh.refusal(request.source.name, written,
                                                said, job, profile.place))
                    return await asyncio.to_thread(
                        self._refuse, target, request, mesh, recovery, before,
                        staging, job, launch.argv, reason)
                come = _Come(shared=tuple(said.get('shared') or ()))
            source = staging / 'gmsh.msh' if profile else request.source
            staged, come = await asyncio.to_thread(
                _staged_source, request, staging, source, come)
            semantic = staged or semantic
            if self._launcher is not None:
                launch = self._launcher(
                    request.utility_name, semantic, cwd=staging)
                argv = launch.argv
                cleanup_argv = launch.cleanup_argv
            else:
                argv = (request.argv(utility or '')[0], *semantic)
                cleanup_argv = ()
            token.check()
        except pipeline_cancel.PipelineCancelled:
            return await asyncio.to_thread(
                self._refuse, target, request, mesh, recovery, before, staging,
                _cancelled(request), argv, None)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        job = await self._run(target, request, staging, argv, cleanup_argv)
        if job.status is not JobStatus.DONE:
            return await asyncio.to_thread(
                self._refuse, target, request, mesh, recovery, before, staging,
                job, argv, await asyncio.to_thread(
                    _utility_reason, request, job))
        return await asyncio.to_thread(
            self._take_in, target, request, mesh, recovery, before, staging,
            job, argv, come, token)

    async def _run(self, target, request, staging, argv, cleanup_argv, *,
                   log='') -> JobResult:
        name = request.format.value
        return await self._jobs.run(JobRequest(
            name=f'import {name}', argv=argv, cwd=staging, mutation=True,
            log_path=target / 'foammesh' / 'logs' / f'import-{name}{log}.log',
            cleanup_argv=cleanup_argv))

    def _make_ready(self, target, request):
        mesh = target / 'constant' / 'polyMesh'
        had_mesh = classify_case(target).has_mesh
        before = fingerprint_poly_mesh(mesh).digest if had_mesh else None
        recovery = self._recovery.snapshot(target, operation=f'converter:{request.format.value}') if had_mesh else None
        staging = target / f'.foammesh-converter-{uuid4().hex}'
        (staging / 'constant').mkdir(parents=True)
        # DP-7695. No OpenFOAM utility starts without a controlDict.
        from foammesh.core.gmsh.export_service import write_case_files
        try:
            write_case_files(staging)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return mesh, recovery, before, staging

    def _refuse(self, target, request, mesh, recovery, before, staging, job,
                argv, reason) -> ConverterImportResult:
        # A program that was stopped holds its files for a moment more.
        for _attempt in range(20):
            shutil.rmtree(staging, ignore_errors=True)
            if not staging.exists():
                break
            time.sleep(0.25)
        # A well-behaved converter only touched staging; restore anyway so
        # a faulty wrapper or utility cannot leak a target-case mutation.
        self._rollback(target, mesh, recovery)
        record_artifact_event(
            target, operation=f'import:{request.format.value}', status=job.status.value,
            command=argv, before_fingerprint=before, after_fingerprint=before,
            recovery_id=recovery.recovery_id if recovery else None,
            recovery_status='restored' if recovery else 'not_required',
            details={'source_file': str(request.source)})
        return ConverterImportResult(
            request, target, job, recovery, recovery is not None,
            validation_error=reason)

    def _take_in(self, target, request, mesh, recovery, before, staging, job,
                 argv, come, token) -> ConverterImportResult:
        try:
            self._out_of_its_region(staging)
            classification = classify_case(staging)
            if classification.poly_mesh_path is None:
                raise ValueError(
                    _utility_reason(request, job, ended=True)
                    or 'converter completed without a complete constant/polyMesh')
            staged_mesh = classification.poly_mesh_path
            from .handoff import _cell_count
            if _cell_count(staged_mesh) == 0:
                # gambitToFoam and ansysToFoam end well on a file that is
                # not theirs, with a mesh of nothing.
                raise ValueError(
                    f'{request.utility_name} found no cells in '
                    f'{request.source.name}; is it a file of the format '
                    f'{request.format.label}?')
            _to_metres(staged_mesh, request)
            outside = _solid_default_patches(staged_mesh, request.source.name)
            fingerprint = fingerprint_poly_mesh(staged_mesh)
            token.commit()                          # no Cancel from here on
            self._promote_mesh(mesh, staged_mesh)
            provenance = {
                'source_file': str(request.source),
                'source_sha256': _sha256(request.source),
                'converter': request.utility_name,
                'converter_format': request.format.value,
                'source_unit': request.unit,
            }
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
        except pipeline_cancel.PipelineCancelled:
            return self._refuse(target, request, mesh, recovery, before,
                                staging, _cancelled(request), argv, None)
        except (OSError, ValueError) as error:
            shutil.rmtree(staging, ignore_errors=True)
            self._rollback(target, mesh, recovery)
            record_artifact_event(
                target, operation=f'import:{request.format.value}', status='validation_failed',
                command=argv, before_fingerprint=before, after_fingerprint=before,
                recovery_id=recovery.recovery_id if recovery else None,
                recovery_status='restored' if recovery else 'not_required',
                details={'source_file': str(request.source), 'error': str(error)})
            return ConverterImportResult(
                request, target, job, recovery, recovery is not None,
                validation_error=str(error))
        shutil.rmtree(staging, ignore_errors=True)
        record_artifact_event(
            target, operation=f'import:{request.format.value}', status='applied',
            command=argv, before_fingerprint=before, after_fingerprint=fingerprint.digest,
            recovery_id=recovery.recovery_id if recovery else None,
            recovery_status='available' if recovery else 'not_required',
            details={'source_file': str(request.source),
                     'source_unit': request.unit})
        return ConverterImportResult(
            request, target, job, recovery, False, fingerprint.digest,
            warnings=(*_unit_read(request), *outside, *_names_left_out(
                request, target / 'constant' / 'polyMesh', come)))

    @staticmethod
    def _out_of_its_region(staging: Path) -> None:
        """fluent3DMeshToFoam writes a region of its own; the mesh is put
        where the other converters leave theirs, still in *staging*."""
        region = staging / 'constant' / 'region0' / 'polyMesh'
        whole = staging / 'constant' / 'polyMesh'
        if region.is_dir() and not whole.exists():
            replace_retrying(region, whole)

    @staticmethod
    @replaces_case_mesh(lambda target_mesh, _staged: target_mesh.parents[1])
    def _promote_mesh(target_mesh: Path, staged_mesh: Path) -> None:
        target_mesh.parent.mkdir(parents=True, exist_ok=True)
        displaced = target_mesh.with_name(f'.polyMesh-displaced-{uuid4().hex}')
        moved_old = False
        try:
            if target_mesh.exists():
                replace_retrying(target_mesh, displaced)
                moved_old = True
            replace_retrying(staged_mesh, target_mesh)
        except Exception:
            if moved_old and displaced.exists() and not target_mesh.exists():
                put_back_retrying(displaced, target_mesh)
            raise
        finally:
            if target_mesh.exists():       # DP-8011: else it is the only mesh
                shutil.rmtree(displaced, ignore_errors=True)

    @replaces_case_mesh(first_case)
    def _rollback(self, target: Path, mesh: Path, recovery: MeshRecoveryPoint | None):
        if recovery is not None:
            self._recovery.restore(target, recovery)
        elif mesh.exists():
            shutil.rmtree(mesh, ignore_errors=True)


def _to_metres(poly_mesh: Path, request: ConverterRequest) -> None:
    """Make metres of the lengths of the file, before the mesh is taken in."""
    if request.unit == 'm':
        return
    from foammesh.core.export.poly_mesh_writer import _write_points
    from foammesh.core.mesh.poly_mesh_boundary import read_points

    from .mesh_file_size import UNITS
    try:
        points = read_points(poly_mesh) * UNITS[request.unit]
    except MemoryError:
        raise ValueError(
            'There is not enough memory to change the unit of this mesh. '
            'Load it in m and use Mesh\u00a0\u2192\u00a0Scale.') from None
    (poly_mesh / 'points.gz').unlink(missing_ok=True)
    _write_points(poly_mesh / 'points', points)


def _unit_read(request: ConverterRequest) -> tuple[str, ...]:
    """The help of star4ToFoam says that it makes metres of millimetres; the
    one of OpenFOAM 13 leaves every length as it is, whatever it is told."""
    return () if request.unit != 'm' or request.utility_name != _STAR4 else (
        f'The lengths in {request.source.name} were taken as metres. A '
        'pro-STAR 4 file is often in millimetres: if this one is, use '
        'Mesh\u00a0\u2192\u00a0Scale with 0.001.',)


def _cancelled(request: ConverterRequest) -> JobResult:
    """The answer to a Cancel that came while no program ran."""
    return JobResult('', f'import {request.format.value}', JobStatus.CANCELLED,
                     None, '', None, error='operation was cancelled')


@dataclass(frozen=True)
class _Come:
    """What was changed in the copy the utility was given of the file."""

    #: The names of the file that OpenFOAM cannot write, with what they are now.
    renamed: dict = field(default_factory=dict)
    #: The groups that lost members to another group.
    shared: tuple[str, ...] = ()


#: What OpenFOAM says of a line that is not what it has to be.
_NOT_THE_FORMAT = ('bad stream', 'token type', 'IStringStream', 'premature')


def _utility_reason(request: ConverterRequest, job, *, ended=False
                    ) -> str | None:
    """What the utility said was wrong with the file, or ``None``.

    DP-7939. A utility that crashes on a damaged file says nothing of it, and
    the person read only the code it ended with.
    """
    from foammesh.core.run_result import CRASH_WORDS, crash_of, failure_cause

    if job.status in (JobStatus.CANCELLED, JobStatus.TIMED_OUT):
        return None
    output = str(getattr(job, 'output', '') or '')
    if ended and 'FATAL' not in output:
        return None
    utility, name = request.utility_name, request.source.name
    kind, words = '', ''
    if 'FOAM FATAL' not in output:
        kind, words = crash_of(output)
        if not kind:
            kind = str((getattr(job, 'exit', None) or {}).get('kind') or '')
            words = CRASH_WORDS.get(kind, '')
    if words:
        advice = (
            'Close other programs or give WSL more memory.' if kind == 'oom'
            else f'The file is probably damaged, cut short or not of the '
                 f'format {request.format.label}. Write it again and load '
                 'the new one.')
        return f'{utility} {words} while it read {name}. {advice}'
    # The copy in the import's own folder has a name of its own.
    cause = re.sub(r'\bmesh\.\w+', lambda _found: name, failure_cause(output)[0])
    if request.format is ConverterFormat.GMSH and 'No cells read' in cause:
        try:
            held = gmsh_mesh.no_cells_for_openfoam(request.source)
        except (OSError, ValueError):
            held = {}
        if held:
            return gmsh_mesh.refusal(name, None, held, job)
    if cause:
        damaged = any(item in cause for item in _NOT_THE_FORMAT)
        return (f'{utility} could not read the file: {cause}'
                + ('\nThe file is probably damaged or cut short.'
                   if damaged else ''))
    if kind in ('', 'exit') and job.status is JobStatus.FAILED and output:
        return (f'{utility} stopped while it read {name} and gave no reason '
                f'({getattr(job, "error", None)}). The file is probably '
                f'damaged, cut short or not of the format '
                f'{request.format.label}.')
    return None


#: Group blocks of a Universal file that ideasUnvToFoam passes over, though
#: they are laid out as the 2467 it reads. Gmsh writes 2477.
_UNV_SAME_AS_2467 = (b'2435', b'2477')
#: The others that name groups, with the members a line of theirs holds.
_UNV_GROUPS = {b'2452': 2, b'2467': 2, b'2435': 2, b'2477': 2,
               b'2417': 4, b'2429': 4, b'2430': 4, b'2432': 4}


def _unv_blocks(source: Path):
    """Every line of a Universal file with the kind of block it opens.

    Yields ``(line, kind)``: *kind* is the block's number on the line that
    holds it, and ``None`` on every other line.
    """
    inside = opening = False
    with source.open('rb') as lines:
        for line in lines:
            word = line.strip()
            if word == b'-1':
                inside = opening = not inside
                yield line, None
            else:
                yield line, word if opening else None
                opening = False


#: The blocks of a Universal file that ideasUnvToFoam reads; it passes over
#: the others, whole or not.
_UNV_READ = {b'781': 'points', b'2411': 'points', b'2412': 'cells',
             **dict.fromkeys((b'2452', b'2467', *_UNV_SAME_AS_2467),
                             'groups')}


def _whole_unv(source: Path) -> None:
    """Refuse a Universal file that ends inside one of its blocks.

    DP-7939. The utility crashes on one without a word on the file.
    """
    inside, block = False, b''
    for line, kind in _unv_blocks(source):
        if line.strip() == b'-1':
            inside, block = not inside, b''
        elif kind is not None:
            block = kind
    if inside and block in _UNV_READ:
        raise ValueError(
            f'{source.name} is cut short: it ends in the middle of its '
            f'{_UNV_READ[block]}. Write the file again and load the new one.')


def _source_names(fmt: ConverterFormat, source: Path) -> list[str]:
    """The names the file gives to its surfaces and volumes, in its order."""
    names: list[bytes] = []
    if fmt is ConverterFormat.IDEAS_UNV:
        across, skip, named = 0, 0, False
        for line, kind in _unv_blocks(source):
            if line.strip() == b'-1' or kind is not None:
                across, skip, named = _UNV_GROUPS.get(kind, 0), 0, False
            elif named:
                names.append(line)
                named = False
            elif skip:
                skip -= 1
            elif across:
                members = int(line.split()[-1])
                skip, named = -(-members // across), True
    elif fmt is ConverterFormat.GMSH:
        with source.open('rb') as lines:
            for line in lines:
                if line.startswith((b'$Nodes', b'$EndPhysicalNames')):
                    break
                if line.startswith(b'$PhysicalNames'):
                    next(lines, None)
                elif line.count(b'"') >= 2 and line.split()[0] in (b'2', b'3'):
                    names.append(line.split(b'"')[1])
    elif fmt is ConverterFormat.GAMBIT:
        with source.open('rb') as lines:
            for line in lines:
                if line.split()[:2] == [b'BOUNDARY', b'CONDITIONS']:
                    names.extend(next(lines, b'').split()[:1])
                elif line.split()[:2] == [b'ELEMENT', b'GROUP']:
                    next(lines, None)
                    names.append(next(lines, b''))
    elif fmt is ConverterFormat.FLUENT:
        import re
        title = re.compile(rb'\s*\((?:39|45)\s*\(\s*\d+\s+([\w-]+)\s+([^\s()]+)')
        cells = []
        with source.open('rb') as lines:
            for found in filter(None, map(title.match, lines)):
                kind, name = found.groups()
                if kind in (b'fluid', b'solid'):
                    cells.append(name)
                elif kind != b'interior':
                    names.append(name)
        # One volume is the whole mesh, and needs no zone.
        names += cells if len(cells) > 1 else []
    return list(dict.fromkeys(
        name.decode('utf-8', 'replace').strip() for name in names
        if name.strip()))


def _one_cell_thick(mesh, patch) -> bool:
    """Whether *patch* is the front and back of a mesh of one layer of cells
    (or the four sides of one row), the only place of the type ``empty``."""
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import face_area_vectors

    faces = np.arange(patch.start_face, patch.start_face + patch.n_faces)
    cells = int(mesh.owner.max()) + 1
    if len(mesh.neighbour):
        cells = max(cells, int(mesh.neighbour.max()) + 1)
    each = np.bincount(mesh.owner[faces], minlength=cells)
    if each.min() != each.max() or each[0] not in (2, 4):
        return False
    area = np.abs(face_area_vectors(mesh, faces))
    size = np.linalg.norm(area, axis=1)
    if not size.all() or (area.max(axis=1) < 0.999 * size).any():
        return False
    return len(np.unique(area.argmax(axis=1))) == each[0] // 2


def _solid_default_patches(poly_mesh: Path, source_name: str
                           ) -> tuple[str, ...]:
    """DP-7820. Make the outside faces without a name a wall, and say so.

    Some converters give them the type ``empty``, which takes a direction out
    of a solver's equations. It is right in a mesh of one layer of cells and
    kept there; elsewhere a solver refuses the mesh or solves less than it.
    """
    from foammesh.core.mesh.poly_mesh_boundary import read_poly_mesh

    from .handoff import read_boundary

    named = [item['name'] for item in read_boundary(poly_mesh)
             if item['name'].startswith('default')
             and item.get('type') == 'empty' and int(item.get('nFaces') or 0)]
    if not named:
        return ()
    said = []
    try:
        mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
    except MemoryError:
        return (f'The patch {named[0]} is of type empty. The mesh is too '
                'large to check here whether that is right for it.',)
    boundary = poly_mesh / 'boundary'
    text = boundary.read_text(encoding='utf-8')
    for patch in mesh.patches:
        if patch.name not in named or _one_cell_thick(mesh, patch):
            continue
        text = re.sub(
            r'(^\s*%s\s*\{[^{}]*?\btype\s+)empty\s*;' % re.escape(patch.name),
            r'\1wall;', text, count=1, flags=re.M)
        said.append(
            f'{patch.n_faces:,} outside faces of {source_name} belong to no '
            f'named surface. They are the patch {patch.name}, of type wall.')
    boundary.write_text(text, encoding='utf-8', newline='\n')
    return tuple(said)


def _names_left_out(request: ConverterRequest, mesh: Path,
                    come: _Come = _Come()) -> tuple[str, ...]:
    """A sentence on the names of the file that the mesh does not have."""
    from .handoff import read_boundary, read_zones

    name = request.source.name
    try:
        wanted = _source_names(request.format, request.source)
    except (OSError, ValueError, IndexError):
        return (f'The names of the surfaces and volumes in {name} could not '
                'be read, so they could not be compared with the patches and '
                'zones of the mesh.',)
    made = {item['name'] for item in read_boundary(mesh)}
    for kind in ('cellZones', 'faceZones'):
        made.update(item['name'] for item in read_zones(mesh, kind))
    said, lost, changed = [], [], []
    for item in wanted:
        if item in made:
            continue
        # What OpenFOAM leaves of a name with signs it cannot write.
        plain = next((name for name in (
            come.renamed.get(item), re.sub(r'[\s"\'/;{}]', '', item),
            gmsh_mesh.plain_name(item)) if name in made), None)
        if plain:
            changed.append(f'{item} is now {plain}')
        elif item not in come.shared:
            lost.append(item)
    if lost:
        said.append(
            f'{name} has names that {request.utility_name} did not '
            f'bring in as a patch or a zone: {names_text(lost)}.')
    if changed:
        said.append('OpenFOAM cannot write some names of the file as they '
                    f'are: {names_text(changed)}.')
    if come.shared:
        said.append(
            f'Parts of {name} are in more than one group, and a mesh in '
            'OpenFOAM keeps each part in one: the smallest. These groups '
            f'have fewer parts, or none: {names_text(come.shared)}.')
    return tuple(said)


def _staged_source(request: ConverterRequest, staging: Path, source: Path,
                   come: _Come) -> tuple[tuple | None, _Come]:
    """The arguments for a file the utility cannot take as it was chosen.

    ``None`` for one it can. What it is given instead lies in *staging*, and
    *source* is there already where Gmsh wrote the file again.
    """
    if request.format is ConverterFormat.GMSH:
        if gmsh_mesh.msh_format(source) is not None:
            renamed = gmsh_mesh.with_plain_names(source, staging / 'mesh.msh')
            if renamed is not None:
                if source.parent == staging:
                    source.unlink()
                return ('mesh.msh',), replace(come, renamed=renamed)
        if source.parent == staging:
            return (source.name,), come
    elif request.format is ConverterFormat.IDEAS_UNV:
        _whole_unv(source)
    return _staged_copy(request, staging), come


def _staged_copy(request: ConverterRequest, staging: Path) -> tuple | None:
    from foammesh.core.wsl_paths import is_unsafe

    source, fmt = request.source, request.format
    if fmt is ConverterFormat.STAR_CD:
        # Both utilities take the name the files share, without an ending.
        for item in _star_files(source):
            shutil.copyfile(item, staging / f'mesh{item.suffix.lower()}')
        # star4ToFoam leaves the solid cells out unless it is asked. For its
        # scale see _unit_read.
        return (('mesh', '-solids', '-ascii', '-scale', '1')
                if request.utility_name == _STAR4 else ('mesh',))
    if (fmt is ConverterFormat.IDEAS_UNV
            and any(kind in _UNV_SAME_AS_2467
                    for _line, kind in _unv_blocks(source))):
        with (staging / 'mesh.unv').open('wb') as copy:
            for line, kind in _unv_blocks(source):
                copy.write(line if kind not in _UNV_SAME_AS_2467
                           else line.replace(kind, b'2467'))
        return ('mesh.unv',)
    # fluentMeshToFoam leaves the volumes of the file out unless it is asked;
    # fluent3DMeshToFoam always writes them.
    arguments = (_plot3d_arguments(source) if fmt is ConverterFormat.PLOT3D
                 else ('-writeZones',) if (fmt is ConverterFormat.FLUENT
                                         and request.utility_name != _FLUENT_3D)
                 else ())
    if is_unsafe(source.name):
        plain = f'mesh{source.suffix.lower()}'
        shutil.copyfile(source, staging / plain)
        return (plain, *arguments)
    return (str(source), *arguments) if arguments else None


def _plot3d_arguments(source: Path) -> tuple[str, ...]:
    """Whether the file names its number of blocks, and holds blanking.

    plot3dToFoam reads several blocks with blanking unless it is told
    otherwise, and the file does not say which it is: the count of its
    numbers does. A file that fits no layout is left to the utility.
    """
    with source.open(encoding='ascii', errors='replace') as text:
        words = (word for line in text for word in line.split())
        head = []
        for word in words:
            head.append(word)
            if len(head) >= 4 + 3 * 1000:
                break
        total = len(head) + sum(1 for _word in words)
    for single in (False, True):
        start = 0 if single else 1
        try:
            blocks = 1 if single else int(head[0])
            sizes = [int(item) for item in head[start:start + 3 * blocks]]
        except (ValueError, IndexError):
            continue
        if blocks < 1 or len(sizes) != 3 * blocks or min(sizes) < 1:
            continue
        points = sum(sizes[at] * sizes[at + 1] * sizes[at + 2]
                     for at in range(0, len(sizes), 3))
        for blank, each in ((True, 4), (False, 3)):
            if total == start + len(sizes) + each * points:
                return (*(('-singleBlock',) if single else ()),
                        *(() if blank else ('-noBlank',)))
    return ()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()
