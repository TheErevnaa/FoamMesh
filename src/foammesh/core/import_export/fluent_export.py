"""Capability-gated Fluent mesh export via ``foamMeshToFluent`` (§13.3)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from foammesh.core.case import classify_case, record_artifact_event
from foammesh.core.jobs import (
    JobManager, JobRequest, JobResult, JobStatus, pipeline_cancel)
from foammesh.support import long_paths
from foammesh.support.utils import move_retrying, rename_retrying


@dataclass(frozen=True)
class FluentExportRun:
    job: JobResult
    output: Path | None
    total_bytes: int = 0
    warnings: tuple[str, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.job.status is JobStatus.DONE and self.output is not None

    def to_dict(self) -> dict:
        return {'job': self.job.to_dict(),
                'output': str(self.output) if self.output else None,
                'total_bytes': self.total_bytes, 'warnings': list(self.warnings)}


def _move_out(output: Path, destination: Path) -> Path:
    """The finished file under the name it was asked for, whole or not."""
    part = long_paths.beside(destination, 'part', suffix='.msh')
    try:
        move_retrying(output, part)
        if destination.exists():
            raise FileExistsError(
                f'export destination already exists: {destination}')
        rename_retrying(part, destination)
    finally:
        part.unlink(missing_ok=True)
    return destination


class FluentMeshExportService:
    """Write ``fluentInterface/<case>.msh`` with the target's own converter.

    DP-8188. The converter knows no other place, and a case with a project
    file is worked on in a hidden folder that Close removes: with a
    *destination* the finished file is moved there.
    """

    def __init__(self, jobs: JobManager | None = None, *,
                 utility: str = 'foamMeshToFluent', launcher=None):
        self._jobs = jobs or JobManager()
        self._utility = utility
        self._launcher = launcher

    async def run(self, case_path: str | Path, *, on_line=None,
                  kinds=None, purposes=None, destination=None,
                  timeout: float | None = None) -> FluentExportRun:
        """*kinds* is ``{cell zone: 'fluid' or 'solid'}`` (DP-7845),
        *purposes* ``{patch: purpose}`` (DP-9219)."""
        if not self._utility:
            raise ValueError('foamMeshToFluent is not available')
        case = Path(case_path).resolve()
        if classify_case(case).poly_mesh_path is None:
            raise ValueError('no complete constant/polyMesh was found to export')
        expected = Path('fluentInterface') / f'{case.name}.msh'
        if self._launcher is not None:
            launch = self._launcher('foamMeshToFluent', (), cwd=case)
            command = launch.argv
            cleanup_argv = launch.cleanup_argv
        else:
            command = (self._utility,)
            cleanup_argv = ()
        run = pipeline_cancel.current(case)                          # DP-7935
        job_request = JobRequest(
            name='foamMeshToFluent', argv=command, cwd=case, mutation=False,
            log_path=case / 'foammesh' / 'logs' / 'foamMeshToFluent.log',
            timeout=timeout, expected_outputs=(expected,),
            cleanup_argv=cleanup_argv,
            **({} if run is None else {'cancelled': lambda: run.cancelled}))
        job = (await self._jobs.run(job_request) if on_line is None else
               await self._jobs.run(job_request, on_line=on_line))
        pipeline_cancel.program_stopped(job, case)                   # DP-8458
        if job.status is not JobStatus.DONE:
            record_artifact_event(
                case, operation='export:fluent', status=job.status.value,
                command=command, details={'expected_output': str(case / expected)})
            return FluentExportRun(job, None)
        output = case / expected
        from foammesh.core.import_export.fluent_zones import (
            FluentZonesError, pair_notes, write_boundary_types,
            write_cell_zones)
        try:
            await asyncio.to_thread(write_boundary_types, output, purposes)
            said = await asyncio.to_thread(
                write_cell_zones, output, classify_case(case).poly_mesh_path,
                kinds)
        except (OSError, ValueError, FluentZonesError) as error:
            said = [f'The cell zones of the mesh are not in the Fluent file, '
                    f'which has one volume: {error}.']
        try:
            said = [*said, *pair_notes(classify_case(case).poly_mesh_path)]
        except (OSError, ValueError):
            pass            # the patches are named by the general line
        if destination is not None:
            output = await asyncio.to_thread(
                _move_out, output, Path(destination).absolute())
        total = output.stat().st_size
        warnings = tuple(job.warnings) + tuple(said) + (
            'Fluent conversion has documented limitations for zones and boundary '
            'semantics; verify the imported mesh in the target tool.',)
        record_artifact_event(
            case, operation='export:fluent', status='applied', command=command,
            details={'destination': str(output), 'total_bytes': total,
                     'warnings': list(warnings)})
        return FluentExportRun(job, output, total, warnings)
