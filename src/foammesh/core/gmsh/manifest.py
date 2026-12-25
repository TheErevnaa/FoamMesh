"""Run manifest: what was asked for, what was run, and what came back.

A run directory is immutable once written. The manifest is the record that
makes a mesh traceable to the exact job, runner and profile that produced it,
and it carries the requested-against-achieved ledger rather than a summary of
it, so a later reader can see what the mesher actually did.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import time

MANIFEST_NAME = 'run-manifest.json'
SCHEMA_VERSION = 1


class ManifestError(ValueError):
    pass


def utc_now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


#: Where a run records the processor layout it actually ran with.
MESH_LAYOUT_KEY = 'mesh_layout'


def parallel_record_of_job(job) -> dict:
    """``{'threads': n, 'reproducible': bool}``: how many threads the job
    asks for and whether it is the single-thread repeatable mode.

    Plan 48 ST (DP-4605). Gmsh 4.15.2 meshes differently from run to run with
    more than one thread, so two runs of one model that differ in element
    count are explained by this note: a run that says ``reproducible: true``
    ran on one thread and repeats; one that says false may not.
    """
    parallel = ((job or {}).get('intent') or {}).get('parallel') or {}
    try:
        threads = max(1, int(parallel.get('threads') or 1))
    except (TypeError, ValueError):
        threads = 1
    record = {'threads': threads,
              'reproducible': bool(parallel.get('reproducible'))}
    if parallel.get('retriedFromThreads'):
        record['retried_from_threads'] = int(parallel['retriedFromThreads'])
    return record


def mesh_layout_of_job(job) -> dict:
    """The ``{'cores', 'decomposed'}`` this run will mesh with.

    Plan 32 UX-13 / DP-229. The rank count a run resolved lived only in the
    job payload it was launched from, so anything downstream that needed to
    know whether ``processor*`` directories exist had to read a per-project
    settings dialog instead -- a different store, answering a different
    question, and never updated by a run. Recording it on the run makes the
    honest answer readable after the fact.

    A job with no allocation at all -- which is every Gmsh job, because Gmsh
    meshes in one process -- ran serially, and one rank is what that means.
    """
    allocation = (job or {}).get('allocation')
    ranks = 1
    if isinstance(allocation, dict):
        try:
            ranks = int(allocation.get('effective_ranks') or 1)
        except (TypeError, ValueError):
            ranks = 1
    ranks = max(1, ranks)
    return {'cores': ranks, 'decomposed': ranks > 1}


@dataclass(frozen=True)
class RunLayout:
    """Where one run keeps its inputs and outputs."""

    root: Path

    @property
    def job(self) -> Path:
        return self.root / 'job.json'

    @property
    def result(self) -> Path:
        return self.root / 'result.json'

    @property
    def progress(self) -> Path:
        return self.root / 'progress.jsonl'

    @property
    def log(self) -> Path:
        return self.root / 'runner.log'

    @property
    def mesh(self) -> Path:
        return self.root / 'mesh.msh'

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST_NAME

    @property
    def su2(self) -> Path:
        return self.root / 'mesh.su2'

    @property
    def surface(self) -> Path:
        """DP-133. The surface pass of a 3D run, kept so it can be looked at.

        Deliberately not one of :meth:`outputs`. Those are the formats the
        user asked to export, they are checked for round-trip identity and
        they are what the Export page offers; this is a byproduct the
        viewport can draw, and putting it in that list would offer it as a
        format to export to.
        """
        return self.root / 'surface.msh'

    @property
    def reference(self) -> Path:
        """DP-8559. The CAD of a model built here, for the deviation tool."""
        from .run_reference import NAME

        return self.root / NAME

    def outputs(self, formats=('msh',)) -> dict:
        names = {'msh': self.mesh, 'su2': self.su2,
                 'med': self.root / 'mesh.med',
                 'cgns': self.root / 'mesh.cgns', 'vtk': self.root / 'mesh.vtk'}
        return {key: names[key] for key in formats if key in names}


def _artifact_rows(layout: RunLayout, formats) -> list[dict]:
    """The files this run was asked to produce, named in host paths.

    Plan 30 WP-07 (F-08). ``mesh.su2`` was written by the runner and then
    existed only as a file nobody had recorded: the manifest listed the ``.msh``
    by hash and said nothing about the SU2 file, so the Export page could not
    know it was there and re-derived a different one through the VTK writer.
    The job's own ``output`` block is the list of what was asked for, and it is
    kept here in the run's own namespace rather than the runtime's -- a WSL
    path in a manifest a Windows GUI reads is not a path.
    """
    return [{'format': key, 'name': path.name, 'path': str(path),
             'exists': path.is_file()}
            for key, path in layout.outputs(tuple(formats)).items()]


def _refresh_artifacts(layout: RunLayout, rows) -> list[dict]:
    """Re-state each recorded artifact against what is actually on disk."""
    refreshed = []
    for row in rows or ():
        entry = dict(row)
        path = Path(entry.get('path') or '')
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        entry['exists'] = exists
        if exists:
            entry['bytes'] = path.stat().st_size
            entry['sha256'] = sha256_of(path)
        refreshed.append(entry)
    return refreshed


@dataclass
class RunManifest:
    run_id: str
    layout: RunLayout
    document: dict = field(default_factory=dict)

    def write(self) -> Path:
        """Persist atomically; a half-written manifest is worse than none."""
        target = self.layout.manifest
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix('.json.tmp')
        temporary.write_text(
            json.dumps(self.document, indent=2, sort_keys=True) + '\n',
            encoding='utf-8')
        # DP-6721. The window reads this file while the run rewrites it.
        from foammesh.support.utils import replace_retrying

        replace_retrying(temporary, target)
        return target

    @classmethod
    def read(cls, root: Path) -> 'RunManifest':
        layout = RunLayout(Path(root))
        if not layout.manifest.is_file():
            raise ManifestError(f'no run manifest in {root}')
        return cls(Path(root).name, layout,
                   json.loads(layout.manifest.read_text(encoding='utf-8')))


class RunBuilder:
    """Create a run directory and record its lifecycle."""

    def __init__(self, case_path: str | Path):
        self.case_path = Path(case_path)

    def root(self, run_id: str) -> Path:
        return self.case_path / 'foammesh' / 'runs' / run_id

    def create(self, run_id: str, *, job: dict, profile=None,
               runner_path: Path | None = None,
               engine_id: str = 'gmsh') -> RunManifest:
        """Open a run directory and its manifest.

        Plan 30 F-15. ``engine_id`` was the string ``'gmsh'`` because this was
        the only engine that recorded a run at all; a snappy pipeline left
        nothing here, so the Runs list had to filter to Gmsh and the two
        engines could not be shown side by side. It is a parameter now, and
        the caller says which engine's run this is.
        """
        layout = RunLayout(self.root(run_id))
        if layout.root.exists():
            raise ManifestError(f'run {run_id} already exists')
        layout.root.mkdir(parents=True)
        layout.job.write_text(
            json.dumps(job, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        document = {
            'schema_version': SCHEMA_VERSION,
            'run_id': run_id,
            'engine_id': str(engine_id or 'gmsh'),
            'created_at': utc_now(),
            'status': 'created',
            'job_digest': job.get('job_digest', ''),
            'job_sha256': sha256_of(layout.job),
            'runner_sha256': sha256_of(runner_path) if runner_path else '',
            'profile': profile.to_dict() if profile is not None else {},
            'warnings': list(job.get('intent', {}).get('warnings', ())),
            'artifacts': _artifact_rows(
                layout, tuple((job.get('output') or {}).keys())),
            MESH_LAYOUT_KEY: mesh_layout_of_job(job),
            'parallel': parallel_record_of_job(job),
        }
        manifest = RunManifest(run_id, layout, document)
        manifest.write()
        return manifest

    @staticmethod
    def record_launch(manifest: RunManifest, command) -> RunManifest:
        manifest.document.update({
            'status': 'running',
            'launched_at': utc_now(),
            'command': command.to_dict() if hasattr(command, 'to_dict')
            else {'argv': list(command)},
        })
        manifest.write()
        return manifest

    @staticmethod
    def record_job(manifest: RunManifest, payload: dict) -> RunManifest:
        """Keep the id of the job that ran this run (not written here).

        DP-2857. ``run_mesh`` answered the job that ran a Gmsh run and the
        manifest never kept it, so the run row (``GET jobs/{run id}``, the
        Runs listing) said ``job_id: null``. The caller writes the manifest
        next, with the result.
        """
        payload = payload or {}
        job_id = payload.get('job_id') or (payload.get('job') or {}).get('job_id')
        if job_id:
            manifest.document['job_id'] = str(job_id)
        return manifest

    @staticmethod
    def record_result(manifest: RunManifest, result: dict, *,
                      exit_code: int | None = None) -> RunManifest:
        """Fold the runner's own result into the manifest, verbatim.

        The ledger is kept whole rather than summarised: a reader who wants to
        know whether a control took effect should not have to trust a summary
        written by the thing being audited.
        """
        statistics = dict(result.get('statistics') or {})
        if manifest.layout.job.is_file():
            # The job as it ran: a crash retry rewrites it at one thread.
            try:
                manifest.document['parallel'] = parallel_record_of_job(
                    json.loads(manifest.layout.job.read_text(
                        encoding='utf-8')))
            except (OSError, ValueError):
                pass
        manifest.document.update({
            'status': result.get('status', 'failed'),
            'finished_at': result.get('finished_at') or utc_now(),
            'exit_code': exit_code,
            'error': result.get('error', ''),
            'statistics': statistics,
            'controls': list(result.get('controls') or ()),
            'control_mismatches': list(result.get('controlMismatches') or ()),
            'unresolved_scopes': list(result.get('unresolvedScopes') or ()),
            'runner_warnings': list(result.get('warnings') or ()),
            # DP-549. Each authored interface pair and what the mesh holds
            # where it points, at the top of the receipt beside the warnings,
            # so "did my pair take effect" is one lookup rather than a search
            # through the statistics.
            'interface_pairs': list(
                (statistics.get('interfacePairs') or {}).get('pairs') or ()),
        })
        manifest.document['meshed_by'] = _meshed_by(statistics)
        # Plan 48 FIX3 (DP-4406). What the engine measured about itself
        # (the peak resident set), kept where `results.run_cost` reads it.
        resources = result.get('resources')
        if isinstance(resources, dict) and resources:
            manifest.document['resources'] = dict(resources)
        if manifest.layout.mesh.is_file():
            manifest.document['mesh_sha256'] = sha256_of(manifest.layout.mesh)
        # DP-133. The surface pass, recorded in its own key rather than as an
        # `artifacts` row. Everything that reads that list reads it as the
        # formats this run can hand on -- the Export page offers them, the
        # publisher and the census read them, `latest_artifact` hands them to
        # callers outside this package -- and the surface pass is none of
        # those. It is a byproduct the viewport can draw, so it is recorded
        # where something looking for it will find it and nothing looking for
        # an export will trip over it.
        surface = manifest.layout.surface
        if surface.is_file():
            manifest.document['surface_artifact'] = {
                'name': surface.name, 'path': str(surface),
                'bytes': surface.stat().st_size}
        rows = manifest.document.get('artifacts')
        if not rows:
            # An older run, or one created before the artifact list existed.
            rows = _artifact_rows(manifest.layout, ('msh', 'su2'))
            rows = [row for row in rows if row['exists']]
        manifest.document['artifacts'] = _refresh_artifacts(
            manifest.layout, rows)
        manifest.write()
        return manifest

    @staticmethod
    def combine_peaks(peaks) -> dict | None:
        """One run's peak from its jobs' peaks: the largest measured one.

        A snappy run is several utilities one after another (blockMesh,
        surfaceFeatures, snappyHexMesh, ...); the run's peak is the highest
        any of them reached. With none measured the first reason stands.
        """
        rows = [dict(item) for item in peaks or () if isinstance(item, dict) and item]
        measured = [row for row in rows if (row.get('peak_rss_bytes') or 0) > 0]
        if measured:
            best = dict(max(measured, key=lambda row: row['peak_rss_bytes']))
            best['jobs_measured'] = len(measured)
            best['jobs'] = len(rows)
            return best
        return rows[0] if rows else None

    @staticmethod
    def record_executions(manifest: RunManifest, executions) -> RunManifest:
        """Fold the peak memory of the jobs a run ran (``execution.to_payload()``
        dicts, each carrying ``job.peak_memory``) into the manifest."""
        peaks = [((item or {}).get('job') or {}).get('peak_memory')
                 for item in executions or ()]
        return RunBuilder.record_peak_memory(
            manifest, RunBuilder.combine_peaks(peaks))

    @staticmethod
    def record_peak_memory(manifest: RunManifest, peak: dict | None) -> RunManifest:
        """Keep the peak memory the WSL wrapper measured for this run.

        Plan 48 PM (DP-4603, DP-4406). ``peak`` is ``JobResult.peak_memory``:
        ``{'peak_rss_bytes', 'measure', 'source'}`` or
        ``{'measure': 'unavailable', 'reason'}``. It is always kept whole under
        ``wrapper_resources``. It becomes ``resources`` -- the key
        ``results.run_cost`` reads -- only when the run has no measure of its
        own: the Gmsh runner records its own VmHWM there and that stays the
        Gmsh source (the wrapper's figure includes the Python startup of the
        runner and is kept beside it for comparison), so Gmsh is never
        double-counted. A native launch or an old distro is recorded as
        unavailable with its reason, never as a number.
        """
        if not isinstance(peak, dict) or not peak:
            return manifest
        manifest.document['wrapper_resources'] = dict(peak)
        own = manifest.document.get('resources')
        if not (isinstance(own, dict) and own.get('peak_rss_bytes')):
            manifest.document['resources'] = dict(peak)
        manifest.write()
        return manifest

    @staticmethod
    def record_quality_verdict(manifest: RunManifest, verdict) -> RunManifest:
        manifest.document['quality_verdict'] = (
            verdict.to_dict() if hasattr(verdict, 'to_dict') else dict(verdict))
        manifest.write()
        return manifest

    @staticmethod
    def record_quality_report(manifest: RunManifest,
                              document: dict) -> RunManifest:
        """Keep this run's own copy of the report its gate wrote.

        Plan 31 CP-05 item 2. The gate report is filed once per *case*, so
        every run overwrote the last one and there was no way to ask what an
        earlier candidate had been judged on -- which is how inspecting an
        accepted mesh came to be served a later candidate's report and the
        waiver granted against it. The copy is small (one verdict and its five
        evidence keys) and it is what :mod:`core.quality.binding` reads.
        """
        manifest.document['quality_report'] = dict(document or {})
        manifest.write()
        return manifest

    @staticmethod
    def record_publication_started(manifest: RunManifest,
                                   destination) -> RunManifest:
        """Say, before the mesh moves, that this run is publishing.

        Plan 31 CP-05 item 7. Publication ends with one of three records --
        published, skipped, failed -- and every one of them is written *after*
        the work. A process killed between the swap and the record therefore
        left a manifest saying ``succeeded`` with no publication key at all,
        which is byte-for-byte the manifest of a run that deliberately
        published nothing: MEASURED on a reconstructed run, the reopened case
        described it as "accepted -- native Gmsh mesh", the same sentence a
        complete SU2-route run gets. Writing the intent first is what makes
        the interruption knowable afterwards; nothing else on disk records it.
        """
        manifest.document['publication'] = {
            'status': 'in_progress',
            'started_at': utc_now(),
            'attempted_destination': str(destination),
        }
        manifest.document['status'] = 'publishing'
        manifest.write()
        return manifest

    @staticmethod
    def record_publication(manifest: RunManifest, payload: dict) -> RunManifest:
        manifest.document['publication'] = dict(payload)
        # DP-6471. A skipped publication published nothing: the run stays
        # `succeeded` (it finished and wrote its mesh file), and the
        # publication record says `skipped` and why. MEASURED: a recombined
        # 2D run with no polyMesh read `run_status: published`.
        manifest.document['status'] = (
            'succeeded' if str(payload.get('status') or '') == 'skipped'
            else 'published')
        manifest.write()
        return manifest

    @staticmethod
    def record_publication_failure(manifest: RunManifest, reason: str) -> RunManifest:
        manifest.document['publication'] = {'status': 'failed', 'reason': reason}
        manifest.document['status'] = 'publication_failed'
        manifest.write()
        return manifest

    @staticmethod
    def earlier_publication(manifest: RunManifest) -> dict:
        """The record of the publication this run already has, or ``{}``.

        Asked before the run publishes again (DP-7366).
        """
        publication = manifest.document.get('publication')
        if (str(manifest.document.get('status') or '') != 'published'
                or not isinstance(publication, dict)):
            return {}
        return {key: value for key, value in publication.items()
                if key != 'refused_again'}

    @staticmethod
    def record_publication_refused(manifest: RunManifest, reason: str,
                                   earlier: dict, case_path) -> str:
        """Record a refused publication; the reason to say about it.

        DP-7366. *earlier* is what :meth:`earlier_publication` answered before
        the attempt. While its mesh is still in the case the run stays
        published: it is the run the case's mesh came from, and marking it
        failed left the exports with no accepted run. The refusal goes beside
        that record, as ``refused_again``. In every other case the
        publication failed, and is recorded so.
        """
        reason = str(reason).strip()
        if not (earlier and published_mesh_is(
                {'publication': earlier}, case_path, names=_MESH_FILES)):
            RunBuilder.record_publication_failure(manifest, reason)
            return reason
        if _STILL_THERE not in reason:
            reason += ('' if reason.endswith('.') else '.') + _STILL_THERE
        manifest.document['publication'] = {
            **earlier, 'refused_again': {'at': utc_now(), 'reason': reason}}
        manifest.document['status'] = 'published'
        manifest.write()
        return reason

    @staticmethod
    def record_published_mesh_rewritten(manifest: RunManifest,
                                        case_path) -> RunManifest:
        """Take the checksums again after FoamMesh rewrote the files of the
        case's mesh and left the mesh itself as it was: coupling, and
        (DP-7500) the in-place ASCII/binary conversion.

        DP-7366. Without it :func:`published_mesh_is` took a coupled mesh for
        another run's.
        """
        export = (manifest.document.get('publication') or {}).get('export')
        checksums = (export or {}).get('checksums')
        if not isinstance(checksums, dict):
            return manifest
        mesh = Path(case_path) / 'constant' / 'polyMesh'
        for name in checksums:
            path = poly_mesh_file(mesh, name)
            if path is not None:
                checksums[name] = sha256_of(path)
        manifest.write()
        return manifest

    @staticmethod
    def record_cancelled(manifest: RunManifest, reason: str = '') -> RunManifest:
        """The user stopped this run; say so rather than calling it a failure.

        Plan 31 CP-05 item 7. A cancelled job writes no ``result.json``, so
        the pipeline read the runner's absence and recorded
        ``status: failed`` with "the Gmsh runner produced no result file" --
        MEASURED: on disk, a cancellation and a WSL distribution that failed
        to start are the same record, and the Runs list has no way to tell a
        user which of the two happened.
        """
        manifest.document.update({
            'status': 'cancelled',
            'finished_at': manifest.document.get('finished_at') or utc_now(),
            'error': str(reason or 'the run was cancelled'),
        })
        manifest.write()
        return manifest


def run_artifacts(document, fmt: str = '') -> tuple[dict, ...]:
    """The artifact rows a manifest document carries, optionally one format."""
    rows = [dict(row) for row in (document or {}).get('artifacts') or ()
            if isinstance(row, dict)]
    if fmt:
        rows = [row for row in rows if row.get('format') == fmt]
    return tuple(rows)


def run_surface_artifact(document) -> dict | None:
    """The surface pass a run recorded, if that file is still on disk.

    DP-133. Re-checked rather than trusted: the record is an absolute path
    from the machine the run happened on, and a run directory that has been
    copied, moved or cleaned out would otherwise be reported as holding a
    mesh nobody could open.
    """
    record = (document or {}).get('surface_artifact')
    if not isinstance(record, dict):
        return None
    path = Path(str(record.get('path') or ''))
    if not path.is_file():
        return None
    return {**record, 'path': str(path)}


def latest_artifact(case_path: str | Path, fmt: str) -> dict | None:
    """The newest run's artifact of one format, if that file is still there.

    Plan 30 WP-07 (F-08). This is how a caller outside the Gmsh package finds
    the mesh Gmsh actually wrote, instead of deriving a second one of its own.
    """
    root = Path(case_path) / 'foammesh' / 'runs'
    if not root.is_dir():
        return None
    runs = sorted((item for item in root.iterdir()
                   if (item / MANIFEST_NAME).is_file()),
                  key=lambda item: item.stat().st_mtime, reverse=True)
    for item in runs:
        try:
            document = json.loads(
                (item / MANIFEST_NAME).read_text(encoding='utf-8'))
        except ValueError:
            continue
        for row in run_artifacts(document, fmt):
            path = Path(row.get('path') or '')
            if path.is_file():
                return {**row, 'run_id': document.get('run_id', item.name),
                        'run_path': str(item)}
    return None


# -- what state a stored run is in (Plan 31 CP-05, items 5 and 7) ----------- #
#
# Every field read below was checked against the 42 real manifests under
# `test_cases/gmsh` before it was relied on (the DP-12 lesson: a manifest key
# can be dead for the repository's whole history). Populated there:
# `status` (42), `quality_verdict` (34), `publication` (33), `mesh_sha256`
# (34), `artifacts` rows with `sha256`/`bytes` (20 of 28 rows -- the eight
# without are runs that never finished). `quality_override` is written by
# `_record_quality_override` when a human keeps a mesh the gate refused.

#: The run was stopped by the user.
CANCELLED = 'cancelled'
#: The run stopped before it recorded a result -- the process is gone and no
#: `finished_at` was ever written.
INCOMPLETE = 'incomplete'
#: The run failed.
FAILED = 'failed'
#: A mesh was built and refused, with no human override.
REJECTED = 'rejected'
#: Publication began and never recorded an outcome.
PUBLICATION_INTERRUPTED = 'publication_interrupted'
#: DP-7643. A step was unlocked after the run: its mesh is not the case's.
DISCARDED = 'discarded'
#: A mesh was built and kept: the gate passed, or a human overrode it.
ACCEPTED = 'accepted'

#: Dispositions whose artifacts an export or a snapshot may be built from.
EXPORTABLE = (ACCEPTED,)


def run_disposition(document) -> str:
    """One word for what a stored run's manifest says happened to it.

    The order matters: an interrupted publication is reported as such even
    though the quality gate had already passed, because "the gate accepted it"
    and "the mesh reached the case" are different claims and only the first
    one is true. A publication that recorded a *failure* is the same two
    claims with the second one answered no, which is why it is read here and
    not left to the gate verdict beneath it.
    """
    document = document or {}
    status = str(document.get('status') or '')
    if status == CANCELLED:
        return CANCELLED
    publication = document.get('publication')
    publication_status = (str(publication.get('status') or '')
                          if isinstance(publication, dict) else '')
    if publication_status in ('in_progress', 'interrupted'):
        return PUBLICATION_INTERRUPTED
    if status in ('created', 'running', 'publishing') or not document.get(
            'finished_at'):
        # Read after the fact -- from a reopened case, or from a Runs list --
        # there is no process left to be waiting for.
        return INCOMPLETE
    # CP-05 item 4. `record_publication_failure` writes both of these, and a
    # gate verdict of `accepted` sits underneath them either way: the gate
    # ran before the publication was attempted. MEASURED: a run whose
    # publication failed reported `accepted` here, and the acceptance page
    # printed the completed badge over a mesh that never reached the case.
    if status in ('failed', 'publication_failed') or (
            publication_status == 'failed'):
        return FAILED
    if document.get('discarded'):
        return DISCARDED
    verdict = document.get('quality_verdict')
    if isinstance(verdict, dict) and not verdict.get('accepted'):
        if not document.get('quality_override'):
            return REJECTED
    return ACCEPTED


def reconcile_interrupted_publications(case_path: str | Path) -> tuple[str, ...]:
    """Settle any publication left mid-flight, and say which runs those were.

    Plan 31 CP-05 item 7. ``record_publication_started`` writes the intent
    before the mesh moves; if the process comes back, the run whose intent was
    never answered is still marked ``in_progress`` and would otherwise read as
    a publication still in progress with no process behind it. On reopen it is
    settled to ``interrupted``, which is what it is: the quality gate accepted
    this run, and whether its mesh reached ``constant/polyMesh`` is not
    recorded either way.

    Nothing on the case is touched. Deciding on the user's behalf whether the
    mesh in the case root belongs to this run is exactly the guess that made
    the state unreadable in the first place; the run is re-run or re-accepted
    by someone who can see it.
    """
    settled = []
    for root, document in run_documents(case_path):
        publication = document.get('publication')
        if not isinstance(publication, dict):
            continue
        if str(publication.get('status') or '') != 'in_progress':
            continue
        publication = dict(publication)
        publication.update({
            'status': 'interrupted',
            'reconciled_at': utc_now(),
            'reason': ('this run was publishing its mesh when the application '
                       'stopped, so whether constant/polyMesh is this run\'s '
                       'mesh was never recorded'),
        })
        document['publication'] = publication
        document['status'] = 'interrupted'
        document['finished_at'] = document.get('finished_at') or utc_now()
        try:
            manifest = RunManifest.read(root)
        except (ManifestError, ValueError, OSError):
            continue
        manifest.document.update(document)
        try:
            manifest.write()
        except OSError:
            continue
        settled.append(str(document.get('run_id') or root.name))
    return tuple(settled)


def run_documents(case_path: str | Path) -> tuple[tuple[Path, dict], ...]:
    """Every readable run manifest in this case, newest first.

    Newest by directory modification time, which is what
    :func:`latest_artifact` has always ordered by; a run directory is written
    once and then only appended to.
    """
    root = Path(case_path) / 'foammesh' / 'runs'
    if not root.is_dir():
        return ()
    found = []
    for item in sorted((entry for entry in root.iterdir()
                        if (entry / MANIFEST_NAME).is_file()),
                       key=lambda entry: entry.stat().st_mtime, reverse=True):
        try:
            document = json.loads(
                (item / MANIFEST_NAME).read_text(encoding='utf-8'))
        except ValueError:
            continue
        if isinstance(document, dict):
            found.append((item, document))
    return tuple(found)


def _mark_run(root: Path, document: dict) -> None:
    """Write a run's manifest, and leave the run as old as it was: the
    newest run is told by the time of its folder."""
    stat = root.stat()
    RunManifest(root.name, RunLayout(root), document).write()
    os.utime(root, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def discard_runs(case_path: str | Path, operation_id: str, *,
                 after=None) -> list[str]:
    """DP-7643. An unlock took the case's mesh away: no run made before it
    holds that mesh any more, though its files may still be there.

    Without this the next page change drew the newest run's own file again,
    as the accepted mesh. The unlock is named, so its undo finds its runs.

    *after* names the runs there were at one point, and every run that is not
    among them is marked, no other (DP-7872): those an undo puts the mesh
    before them back over. By name, as a clock may be set back.
    """
    marked = []
    for root, document in run_documents(case_path):
        if after is not None and root.name in after:
            continue
        if document.get('discarded') or not (
                after is not None or any(root.glob('mesh.*')) or any(root.glob('surface.*'))):
            continue
        document['discarded'] = {'operation_id': str(operation_id),
                                 'at': utc_now()}
        _mark_run(root, document)
        marked.append(root.name)
    return marked


def restore_runs(case_path: str | Path, operation_id: str) -> list[str]:
    """DP-7643. The undo of :func:`discard_runs`."""
    restored = []
    for root, document in run_documents(case_path):
        mark = document.get('discarded')
        if (isinstance(mark, dict)
                and mark.get('operation_id') == str(operation_id)):
            del document['discarded']
            _mark_run(root, document)
            restored.append(root.name)
    return restored


def run_of_case_mesh(case_path: str | Path, runs=None
                     ) -> tuple[Path, dict] | None:
    """The run whose published mesh ``constant/polyMesh`` holds, if one's.

    DP-7832. By the files the run recorded, each read once. A mesh that was
    moved, turned or scaled since has other points and is still that run's.
    *runs* asks about those only.
    """
    mesh, digests = Path(case_path) / 'constant' / 'polyMesh', {}

    def same(document, names) -> bool:
        export = (document.get('publication') or {}).get('export')
        recorded = (export or {}).get('checksums')
        if not isinstance(recorded, dict):
            return False
        for name in names:
            if name not in digests:
                path = poly_mesh_file(mesh, name)
                digests[name] = sha256_of(path) if path is not None else ''
            if not digests[name] or recorded.get(name) != digests[name]:
                return False
        return True

    runs = run_documents(case_path) if runs is None else runs
    for names in (_MESH_FILES, tuple(
            name for name in _MESH_FILES if name != 'points')):
        for root, document in runs:
            if same(document, names):
                return root, document
    return None


def boundaries_without_faces(case_path: str | Path,
                             document: dict | None = None) -> list[str]:
    """The boundaries asked for that the mesh of the case has no face of, as
    the Gmsh run that made it recorded them (DP-8190).

    The run knows which surface each face lies on; the names of the patches
    alone do not say why one is missing. *document* is the manifest of the
    run whose own file is the mesh; without it the newest run with the face
    owners of ``constant/polyMesh`` is asked, since a patch may have been
    renamed or the mesh moved after the run.
    """
    def lost(_root, found) -> list[str]:
        groups = (found.get('statistics') or {}).get('groups') or {}
        return [str(name) for name
                in groups.get('boundariesWithoutFaces') or ()]

    return _told_by_its_run(case_path, lost, document) or []


def _told_by_its_run(case_path, told, document=None):
    """What ``told(run folder, manifest)`` says of the run that made the mesh
    of the case; *document* as in :func:`boundaries_without_faces`."""
    documents = run_documents(case_path)
    if document is not None:
        root = next((root for root, found in documents
                     if found.get('run_id') == document.get('run_id')), None)
        return told(root, document)
    owner = poly_mesh_file(Path(case_path) / 'constant' / 'polyMesh', 'owner')
    if owner is None or not any(told(*row) for row in documents):
        return None
    digest = sha256_of(owner)
    return next(
        (told(root, found) for root, found in documents
         if (((found.get('publication') or {}).get('export') or {}).get(
             'checksums') or {}).get('owner') == digest), None)


def lacks_outer_domain(case_path: str | Path,
                       document: dict | None = None) -> bool:
    """DP-8364. Whether the Gmsh run that made the mesh was asked for an
    outer domain and its mesh has no far-field boundary: it is the inside of
    the model. *document* as in :func:`boundaries_without_faces`."""
    def told(root, found) -> bool:
        statistics = found.get('statistics') or {}
        groups = (statistics.get('groups') or {}).get('boundaryGroupNames')
        if root is None or groups is None:
            return False                         # nothing meshed to judge
        far = (statistics.get('farfield') or {}).get('patches') or ()
        if set(far) & set(groups):
            return False
        try:
            intent = json.loads(RunLayout(root).job.read_text(
                encoding='utf-8')).get('intent') or {}
        except (OSError, ValueError):
            return False
        return bool((intent.get('farfield') or {}).get('enabled'))

    return bool(_told_by_its_run(case_path, told, document))


def size_too_large(case_path: str | Path,
                   document: dict | None = None) -> str:
    """DP-9015. What to set where the run that made the mesh was started
    with a size too large for the model (`core/mesh/region_room.of_model`);
    '' where not. *document* as in :func:`boundaries_without_faces`."""
    from foammesh.core.mesh.region_room import of_model

    def told(root, found) -> str:
        if root is None:
            return ''
        try:
            intent = json.loads(RunLayout(root).job.read_text(
                encoding='utf-8')).get('intent') or {}
            return of_model(found.get('statistics') or {}, intent)
        except (OSError, ValueError, TypeError):
            return ''

    return _told_by_its_run(case_path, told, document) or ''


def follow_restored_mesh(case_path: str | Path, recovery_id: str
                         ) -> tuple[Path, dict] | None:
    """The run of the mesh a restore put back is the case's run again.

    DP-7832. The numbers shown and the files exported are those of the newest
    kept run, which was the replaced mesh's. The run that replaced this mesh
    (its publication names the recovery point) and those after its own are
    marked as an unlock marks them: not the mesh of the case. Their files stay
    and a run can still be accepted. Returns the run, or ``None`` when no run
    of this case made the mesh.
    """
    runs = run_documents(case_path)
    newer = next((index + 1 for index, (_root, document) in enumerate(runs)
                  if (document.get('publication') or {}).get(
                      'recovery_id') == str(recovery_id)), 0)
    # A run published twice replaced its own mesh: then it is that one.
    found = (run_of_case_mesh(case_path, runs[newer:])
             or run_of_case_mesh(case_path, runs[:newer]))
    if found is not None:
        newer = runs.index(found)
    for root, document in runs[:newer]:
        if not document.get('discarded'):
            document['discarded'] = {'operation_id': f'restore-{recovery_id}',
                                     'at': utc_now()}
            _mark_run(root, document)
    if found is not None and found[1].pop('discarded', None):
        _mark_run(*found)
    return found


def accepted_artifact(case_path: str | Path, fmt: str) -> dict | None:
    """The artifact of *fmt* belonging to the newest run that was kept.

    Plan 31 CP-05 item 5. :func:`latest_artifact` answers a different
    question -- "which run wrote one most recently" -- and MEASURED with an
    accepted run A followed by a rejected candidate B, that is what the SU2
    exporter consumed: the file it handed the user came out of B, the mesh the
    quality gate had just refused. An export is built from the result the user
    accepted, so a rejected, cancelled, failed or unfinished run is passed
    over here whatever it left in its own directory.

    DP-5916. Only the newest kept run is asked: when it has no file of *fmt*
    (a snappyHexMesh run kept after a Gmsh run, or a ``mesh.msh`` that is
    gone) the answer is ``None``, never an older run's file, which would
    pass an earlier mesh off as the current one.
    """
    for root, document in run_documents(case_path):
        if run_disposition(document) not in EXPORTABLE:
            continue
        for row in run_artifacts(document, fmt):
            path = Path(row.get('path') or '')
            if path.is_file():
                return {**row, 'run_id': document.get('run_id', root.name),
                        'run_path': str(root), 'run_manifest': document}
        return None
    return None


def recorded_mesh_layout(document) -> dict | None:
    """The processor layout a run recorded, or ``None`` if it recorded none.

    ``None`` says the record is absent -- a case meshed by a build that did
    not write one -- and never that the run was serial. The two have to stay
    distinguishable: a caller that read a missing record as serial would be
    guessing on the user's behalf about where the mesh is.
    """
    layout = (document or {}).get(MESH_LAYOUT_KEY)
    if not isinstance(layout, dict):
        return None
    try:
        cores = int(layout.get('cores') or 0)
    except (TypeError, ValueError):
        return None
    if cores < 1:
        return None
    return {'cores': cores, 'decomposed': bool(layout.get('decomposed'))}


def _layout_from_job_file(root) -> dict | None:
    """The layout of a run recorded before the manifest carried one.

    ``job.json`` is written beside the manifest when the run directory is
    opened, and a snappy job has always carried its allocation there, so a
    case meshed by the previous build is still readable rather than being
    pushed onto a fallback it does not need.
    """
    try:
        job = json.loads(
            (Path(root) / 'job.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(job, dict) or 'allocation' not in job:
        return None
    return mesh_layout_of_job(job)


def accepted_run_layout(case_path: str | Path) -> dict | None:
    """The processor layout of the newest run the user kept, or ``None``.

    Plan 32 UX-13 / DP-229. An export is built from the result the user
    accepted -- that is what :func:`accepted_artifact` is for -- so the layout
    it has to reproduce is the one that run used, not whatever a settings
    dialog was last left holding. MEASURED: a serial native mesh failed its
    first export because the per-project Parallel Environment dialog still
    said two, and the export went looking for a ``processor0`` the run had
    never created.

    ``None`` is returned when the newest kept run records no layout, which is
    what a case meshed by an older build looks like; the caller then keeps
    whatever behaviour it had before. Older runs are not consulted, because
    the mesh being exported belongs to the newest kept one.
    """
    for root, document in run_documents(case_path):
        if run_disposition(document) not in EXPORTABLE:
            continue
        layout = recorded_mesh_layout(document)
        if layout is None:
            layout = _layout_from_job_file(root)
        if layout is None:
            return None
        return {**layout,
                'run_id': str(document.get('run_id') or root.name),
                'run_path': str(root)}
    return None


def accepted_run_engine(case_path: str | Path) -> dict | None:
    """The engine of the newest run the user kept, or ``None`` for no run.

    DP-5753. The mesh being exported belongs to the newest kept run, the
    question :func:`accepted_run_layout` asks about its layout; this asks
    which engine made it, so an export only one engine produces (SU2, Gmsh
    only) can refuse the other's mesh. A manifest with no ``engine_id`` was
    written before snappy recorded runs at all (Plan 30 F-15), so it is a
    Gmsh run's.
    """
    for root, document in run_documents(case_path):
        if run_disposition(document) not in EXPORTABLE:
            continue
        return {'engine_id': str(document.get('engine_id') or 'gmsh'),
                'run_id': str(document.get('run_id') or root.name),
                'run_path': str(root)}
    return None


def artifact_provenance_error(row) -> str:
    """Why *row*'s file is not the artifact the run recorded, or ``''``.

    The recorded ``sha256`` and ``bytes`` are what make a copy a copy of *that
    mesh* rather than of whatever now sits at the same path. A run directory
    is not read-only to the world: it is an ordinary folder in the user's case,
    and a file replaced or truncated there would otherwise be exported under
    the accepted run's name.
    """
    row = dict(row or {})
    path = Path(row.get('path') or '')
    name = path.name or str(row.get('name') or 'the artifact')
    if not path.is_file():
        return (f'the run recorded {name} but the file is no longer there; '
                're-run the mesher or export from the case')
    recorded = str(row.get('sha256') or '')
    if not recorded:
        return (f'the run recorded no content hash for {name}, so the file '
                'on disk cannot be shown to be the one it produced')
    size = int(row.get('bytes') or 0)
    if size and path.stat().st_size != size:
        return (f'{name} is {path.stat().st_size} bytes and the run recorded '
                f'{size}; the file has changed since it was written')
    # DP-8821. The export list asks at every look, and the file can be
    # gigabytes: it is read again only when it was written.
    from foammesh.core.import_export.case_mesh import file_digest
    if file_digest(path) != recorded:
        return (f'{name} no longer matches the hash the run recorded; the '
                'file has been replaced since it was written')
    return ''


#: The polyMesh files that are the mesh itself. A patch renamed or retyped in
#: ``boundary`` leaves the cells of the run that made them.
_MESH_FILES = ('points', 'faces', 'owner', 'neighbour')

_STILL_THERE = ' The mesh this run published before is still in the case.'


def poly_mesh_file(mesh: Path, name) -> Path | None:
    """One file of a polyMesh, as it stands: plain, or compressed."""
    for candidate in (Path(mesh) / str(name), Path(mesh) / f'{name}.gz'):
        if candidate.is_file():
            return candidate
    return None


def published_mesh_is(document, case_path: str | Path, *,
                      names=()) -> bool:
    """Whether this case's ``constant/polyMesh`` is still this run's.

    The publication record carries a ``checksums`` map of the five polyMesh
    files it wrote -- VERIFIED against the live mesh of
    ``test_cases/gmsh/duct_stl``, where all five still match the run that
    published them. A later run publishing over the top changes them, which is
    exactly the case a snapshot of the earlier run has to notice.

    *names* asks about those files only.
    """
    publication = (document or {}).get('publication')
    if not isinstance(publication, dict):
        return False
    checksums = ((publication.get('export') or {}).get('checksums')
                 if isinstance(publication.get('export'), dict) else None)
    if not isinstance(checksums, dict) or not checksums:
        return False
    if names:
        if not all(checksums.get(name) for name in names):
            return False
        checksums = {name: checksums[name] for name in names}
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    for name, expected in checksums.items():
        candidate = poly_mesh_file(mesh, name)
        if candidate is None or sha256_of(candidate) != str(expected):
            return False
    return True


def unpublished_reason(case_path: str | Path) -> str:
    """Why the newest kept Gmsh run put no OpenFOAM mesh in the case, or ``''``.

    DP-7580. Only of a run meant for OpenFOAM: one for SU2 publishes none by
    design, and its refusals say so themselves.
    """
    try:
        row = accepted_artifact(case_path, 'msh')
    except (OSError, ValueError):
        return ''
    publication = ((row or {}).get('run_manifest') or {}).get(
        'publication') or {}
    return (str(publication.get('reason') or '').strip()
            if publication.get('openfoam_wanted') else '')


def list_runs(case_path: str | Path) -> tuple[dict, ...]:
    """Every run of the case, oldest first by the time each one recorded.

    DP-7269. It was the order of the folder names, and run ids are random, so
    a caller that took the last row for the newest run took any run. A run
    with no readable time comes first: it is never taken for the newest.
    """
    root = Path(case_path) / 'foammesh' / 'runs'
    if not root.is_dir():
        return ()
    runs = []
    for item in sorted(root.iterdir()):
        manifest_path = item / MANIFEST_NAME
        if not manifest_path.is_file():
            continue
        try:
            document = json.loads(manifest_path.read_text(encoding='utf-8'))
        except ValueError:
            runs.append({'run_id': item.name, 'status': 'unreadable',
                         'disposition': INCOMPLETE})
            continue
        # The recorded status is left exactly as written; the disposition is
        # the reading of it, and it is what a reopened case shows. Without it
        # a run interrupted mid-publication is listed as `publishing` forever
        # and every reader has to know what that means.
        runs.append(dict(document, disposition=run_disposition(document)))
    # The times are whole seconds; the sort keeps folder order for a tie.
    return tuple(sorted(runs, key=lambda row: (
        str(row.get('created_at') or row.get('started_at')
            or row.get('finished_at') or ''),
        str(row.get('finished_at') or ''))))


def metres_per_file_unit(path) -> float:
    """Metres in one coordinate unit of the mesh file at *path*.

    DP-7364. A run writes its ``mesh.msh`` in the unit chosen on the Export
    page and records it (``statistics.unitScaling``). Its other files (the
    surface pass, the hidden copy) answer 1.0. DP-7401: a file saved from
    the Export page, wherever it is now, says its unit itself; one that says
    nothing answers 1.0.
    """
    layout = RunLayout(Path(path).parent)
    if Path(path).name == layout.mesh.name:
        try:
            document = json.loads(layout.manifest.read_text(encoding='utf-8'))
            value = float(
                document['statistics']['unitScaling']['unitsPerMetre'])
        except (OSError, ValueError, TypeError, KeyError):
            value = 0.0
        if value > 0.0:
            return 1.0 / value
    return mesh_unit().metres_per_unit(path)


def mesh_unit():
    """``mesh_unit_v1`` of the Gmsh resources, one reading of the unit for
    the application, the session and the runner (DP-7401)."""
    from foammesh.support import resource_module

    return resource_module.load('foammesh._mesh_unit',
                                'gmsh/mesh_unit_v1.py')


def su2_rules():
    """``su2_rules_v1`` of the Gmsh resources: what an SU2 file cannot hold,
    in the words the run is refused with (DP-8892)."""
    from foammesh.support import resource_module

    return resource_module.load('foammesh._su2_rules',
                                'gmsh/su2_rules_v1.py')


def su2_check():
    """``su2_check_v1`` of the Gmsh resources, the check of a written file."""
    from foammesh.support import resource_module

    return resource_module.load('foammesh._su2_check',
                                'gmsh/su2_check_v1.py')


def _meshed_by(statistics: dict) -> dict:
    """Which algorithm actually produced this mesh.

    Plan 31 FC-B. ``Mesh.AlgorithmSwitchOnFailure`` is on by default in Gmsh,
    so a surface the chosen algorithm cannot mesh is meshed by a different one
    and the option still reads back as the algorithm that failed. The runner
    reads the algorithm out of Gmsh's own log per surface; this lifts it to the
    top of the manifest, where a reader asking "what made this mesh" looks,
    because a silent fallback is the case worth surfacing.
    """
    record = dict((statistics.get('algorithms') or {}))
    if not record:
        # An older run, or one that failed before it meshed anything.
        return {'observed': False, 'requested': '', 'used': [],
                'switched': [], 'fellBack': False, 'pipeline': False}
    return {
        'observed': bool(record.get('observed')),
        'requested': record.get('requestedName') or record.get('requested', ''),
        'used': list(record.get('used') or ()),
        'switched': list(record.get('switched') or ()),
        'fellBack': bool(record.get('switched')),
        # True when the chosen algorithm meshes through other algorithms by
        # design -- quasi-structured quad does -- so a reader can tell "used
        # names differ from the one requested because that is how it works"
        # from "used names differ because the one requested failed".
        'pipeline': bool(record.get('pipeline')),
        'bySurface': dict(record.get('bySurface') or {}),
    }
