"""What one meshing run produced, and which artifact the viewport must draw.

F-37. The Gmsh quality gate returns *before* the publication step, so a
refused run never writes ``constant/polyMesh``. R210 then made both finishers
draw whenever a quality verdict existed, and the only thing they knew how to
draw was the case root -- which, after an earlier accepted run, still holds
that earlier mesh. The user was shown one mesh under another mesh's verdict,
with nothing on screen saying so.

The fix is an identity, not a flag. A run hands back a handle: which run, which
engine, which file on disk, a fingerprint of that file, the verdict, and the
one directory the polyMesh loader may be pointed at for *this* run. When there
is no such directory the handle says so, and the viewport says "no mesh for
this run" rather than keeping a picture that belongs to a different run.

Deliberately pure: no Qt, no VTK, no facade. The rules about which artifact
belongs to which run are the part worth testing, and they are all here.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

#: The run's mesh was accepted and published to the case root.
ACCEPTED = 'accepted'
#: The run built a mesh and the quality gate refused it.
REFUSED = 'refused'
#: The run built a mesh, and the run did not end as an acceptance. Section
#: 4.2's own state name. CP-05 item 4: the gate verdict is recorded before
#: publication, so a run whose gate passed and whose publication was then
#: cancelled or failed had `quality_verdict.accepted: true` on a manifest that
#: says `publication_failed` -- and read back as `accepted`, which is the
#: completed badge on a run that did not complete.
CANDIDATE = 'candidate'
#: The run produced no mesh at all.
NOTHING = 'none'

_DISPOSITION = {
    ACCEPTED: 'accepted',
    CANDIDATE: 'candidate, this run did not finish',
    REFUSED: 'candidate, refused on quality',
    NOTHING: 'no mesh for this run',
}

#: DP-8140. Of the mesh one step made: no check has accepted that one.
_STEP_FINISHED = 'step finished'

#: DP-7868. Instead of the last one, for a run whose first stages are kept.
_KEPT = 'stopped, the stages it finished are kept'



def _finished_at(payload: dict) -> str:
    """When the run finished, from what its result already carries."""
    for source in (payload, payload.get('job'), payload.get('run_manifest'),
                   payload.get('mesh_state')):
        if isinstance(source, dict) and source.get('finished_at'):
            return str(source['finished_at'])
    jobs = payload.get('jobs')
    if isinstance(jobs, list) and jobs and isinstance(jobs[-1], dict):
        return str(jobs[-1].get('finished_at') or '')
    return ''


def _when_text(stamp: str) -> str:
    """``at 13:00`` today, ``at 13:00 on 2 Jan 2026`` another day, in
    local time; ``''`` when *stamp* cannot be read."""
    from datetime import datetime

    try:
        moment = datetime.fromisoformat(str(stamp).strip().replace(
            'Z', '+00:00'))
    except ValueError:
        return ''
    local = moment.astimezone()
    text = f'at {local:%H:%M}'
    if local.date() != datetime.now().astimezone().date():
        text += f' on {local.day} {local:%b %Y}'
    return text

# -- artifact identity (Plan 31 section 4.2, CP-02) ------------------------- #
#
# C31-03. A result used to be identified by "whatever is at
# ``constant/polyMesh`` right now". MEASURED in the tier-1 sweep: four of ten
# Gmsh runs were refused on quality, every one of those cases holds the run's
# ``mesh.msh``, and none of them holds a ``constant/polyMesh`` at all -- so
# every reader downstream concluded there was no mesh. Since CP-01 an
# *accepted* run with no solver target is in the same position: nothing asked
# for a polyMesh, so none was published, and the artifact of that run is
# permanently the ``.msh``.
#
# A result is therefore named by the run that made it and the format its
# artifact is in, and the viewport dispatches on that format.

#: An OpenFOAM ``constant/polyMesh``, opened through a case root.
POLY_MESH = 'openfoam.polymesh'
#: A native Gmsh ``.msh``, opened directly.
GMSH_MSH = 'gmsh.msh'
#: DP-133. The surface pass of a three-dimensional Gmsh run: the same file
#: format, read the other way. It is a separate format rather than a flag on
#: :data:`GMSH_MSH` because the reader has to be *told* -- a surface mesh
#: arriving where a volume was expected is the silent failure
#: ``read_msh_scene`` refuses by default, and one identity that sometimes
#: means a volume and sometimes a surface would hand that refusal back.
GMSH_SURFACE_MSH = 'gmsh.surface.msh'
#: Formats the viewport has a reader for.
READABLE_FORMATS = (POLY_MESH, GMSH_MSH, GMSH_SURFACE_MSH)

#: The artifact the mesher itself wrote.
NATIVE = 'native'
#: Something made from the native artifact so it could be drawn.
DERIVATIVE = 'visualization-derivative'
#: Something made from the native artifact for a solver.
EXPORTED = 'exported'

#: Verdict -> the section-4.2 state name. The verdicts are what the run
#: reports; the states are what the contract calls them.
_STATE = {
    ACCEPTED: 'accepted',
    CANDIDATE: 'candidate',
    REFUSED: 'rejected candidate',
    NOTHING: 'failed without mesh',
}

#: How each format names itself in the line above the picture.
_FORMAT_LABEL = {
    POLY_MESH: 'polyMesh',
    GMSH_MSH: 'native Gmsh mesh',
    GMSH_SURFACE_MSH: 'surface pass, before the volume pass',
}

#: Where a run keeps a polyMesh a viewer could open, relative to its own
#: directory. Each entry is a *case* root, so ``<entry>/constant/polyMesh`` is
#: what has to exist -- that is the shape ``vtkPOpenFOAMReader`` reads.
_RUN_CASE_ROOTS = ('candidate', 'publication', '.')


def _verdict_for(status: str, built: bool) -> str:
    """The verdict a run reporting this *status* has.

    ``accepted`` is the only status that yields :data:`ACCEPTED`, and
    ``candidate`` is available to a caller that knows a mesh was built but
    that the run did not end in an acceptance.
    """
    token = str(status or '').strip().lower()
    if token == 'accepted':
        return ACCEPTED
    if not built:
        return NOTHING
    return CANDIDATE if token == 'candidate' else REFUSED


def fingerprint_of(path) -> str:
    """``size:mtime`` for a file, or the aggregate of a directory's files.

    Cheap on purpose. This is asked after every run, on artifacts that reach
    gigabytes; a hash of the mesh would cost more than the draw it guards.
    What it has to do is distinguish "the file this run wrote" from "the file
    the previous run wrote", and size plus modification time does that.
    """
    target = Path(path)
    try:
        if target.is_file():
            stat = target.stat()
            return f'{stat.st_size}:{int(stat.st_mtime)}'
        if target.is_dir():
            size = 0
            newest = 0
            for entry in sorted(target.iterdir()):
                if not entry.is_file():
                    continue
                stat = entry.stat()
                size += stat.st_size
                newest = max(newest, int(stat.st_mtime))
            if not size:
                return ''
            return f'{size}:{newest}'
    except OSError:
        return ''
    return ''


def failure_payload(*, task: str, reason: str, log='',
                    built: bool = False) -> dict:
    """The one shape a failed run reports, whichever engine ran it.

    Plan 30 F-03. The two orchestrators failed differently: snappy's payload
    named a ``failed_node``, Gmsh's named a ``reason``, and each finisher read
    only its own -- so a Gmsh failure shown by snappy's finisher, or the other
    way round, said nothing at all. ``built`` is the R205 discriminator: a
    mesh that was measured and refused is not a run that never happened, and
    the two need different words.

    :func:`RunResultHandle.from_payload` is the reader of this shape.
    """
    return {
        'task': str(task or ''),
        'reason': str(reason or ''),
        'log': str(log or ''),
        'built': bool(built),
    }


#: How much of a log's end is read for its cause. A failing utility says why
#: in its last lines; a 4 MiB stage log is not read whole to find them.
_CAUSE_TAIL_BYTES = 256 * 1024
#: OpenFOAM's header for the message it dies with, in either form.
_FOAM_FATAL = re.compile(r'FOAM FATAL (?:IO )?ERROR', re.IGNORECASE)
#: The lines OpenFOAM prints after the message: where in its source it was.
_FOAM_TRAILER = ('From ', 'in file', 'FOAM exiting', 'FOAM aborting',
                 'FOAM parallel run')
#: What every process of a parallel run puts before its lines.
_RANK = re.compile(r'^\[\d+\] ?')
#: A line that says something went wrong, in the words tools use for it --
#: Gmsh's ``Error   : ...``, Python's ``Traceback`` and ``...Error:``, a shell's
#: ``command not found``.
_ERROR_LINE = re.compile(
    r'(?:error|fatal|exception|traceback|abort(?:ed|ing)?|not found|'
    r'segmentation fault|killed)\b', re.IGNORECASE)
#: DP-7667. The start banner of every OpenFOAM program: a trap is set, nothing
#: was caught. It holds the word *exception*, and stood as the cause of runs
#: that ended without a word of their own.
_START_BANNER = re.compile(
    r'^\s*sigFpe\s*:\s*(?:Enabling|Disabling)?\s*floating point exception '
    r'trapping\b', re.IGNORECASE)
#: How many error lines make a cause, and how many make its details.
_CAUSE_LINES = 3
_DETAIL_LINES = 40
#: DP-7927. What a program leaves behind that the system stopped: the stack
#: trace OpenFOAM prints of itself, the shell's word, mpirun's and the C++
#: library's. A program out of memory ends by an exception or a kill.
_CRASHES = (
    ('oom', re.compile(r"std::bad_alloc|(?:^|\s)Killed(?:\s|$)"
                       r'|exited on signal 9\b|\bout of memory\b', re.I)),
    ('abort', re.compile(
        r"terminate called after throwing an instance of '([^']+)'")),
    ('segfault', re.compile(r'Foam::sigSegv::sigHandler|Segmentation fault'
                            r'|exited on signal 11\b')),
    ('fpe', re.compile(r'Foam::sigFpe::sigHandler|^\s*Floating point '
                       r'exception|exited on signal 8\b')),
)
#: How each reads after "it".
CRASH_WORDS = {
    'oom': 'ran out of memory',
    'abort': 'stopped on an error it does not explain',
    'segfault': 'crashed (segmentation fault)',
    'fpe': 'stopped at a floating-point error',
}
_CRASH_ADVICE = {
    'oom': 'Ask for a coarser mesh, close other programs or give WSL more '
           'memory.',
    'fpe': 'A division by zero is the usual reason: look for an edge, a face '
           'or a setting of this step with the size zero.',
}
_CRASH_ADVICE['abort'] = _CRASH_ADVICE['segfault'] = (
    'Run it again. If it stops at the same place, check the mesh, the '
    'geometry and the settings of this step.')


def crash_of(text: str) -> tuple[str, str]:
    """``(kind, words)`` of a program that crashed, or ``('', '')``.

    *words* say how it ended, to stand after the program's name.
    """
    text = str(text or '')
    for kind, pattern in _CRASHES:
        for line in text.splitlines():
            found = pattern.search(line)
            if found and not _START_BANNER.match(line):
                named = (found.group(1) if kind == 'abort' else '')
                return kind, CRASH_WORDS[kind] + (
                    f' ({named})' if named else '')
    return '', ''


def crash_sentence(kind: str, words: str = '') -> str:
    """How a program ended that crashed, and what to try; ``''`` if not."""
    if kind not in CRASH_WORDS:
        return ''
    return f'it {words or CRASH_WORDS[kind]}. {_CRASH_ADVICE[kind]}'


#: What Gmsh prints as it starts on a surface, and on the volume.
_GMSH_MESHES = re.compile(r'Meshing (?:surface \d+ \([^)]*\)|3D)')


def packing_crash(text: str, returncode=None) -> str:
    """DP-8916. What to change when Gmsh crashed in one surface algorithm.

    MEASURED (Gmsh 4.15.2, plain boxes): Packing of parallelograms ends Gmsh
    with signal 11 on every one, whatever the size and the threads, so "Run
    it again" is no help. Gmsh's log names the algorithm at each surface.
    """
    if exit_signal(returncode) not in (6, 11):
        return ''
    at = _GMSH_MESHES.findall(str(text or ''))
    if at and 'initial mesh only' in at[-1].lower():
        # DP-9075. MEASURED on a ring: signal 11 at every thread count.
        return ('Gmsh crashed as it meshed a surface with the algorithm '
                'Initial mesh only. Choose another surface algorithm, such as '
                'Frontal-Delaunay.')
    if not at or 'packing of parallelograms' not in at[-1].lower():
        return ''
    return ('Gmsh crashed as it meshed a surface with the algorithm Packing '
            'of parallelograms, and it does so again on the same shape. '
            'Choose another surface algorithm, such as Frontal-Delaunay.')


def fatal_or_crash(text: str) -> str:
    """The cause where the program or the system named one, else ``''``."""
    if _FOAM_FATAL.search(str(text or '')) or crash_of(text)[0]:
        return failure_cause(text)[0]
    return ''


def failure_cause(text: str) -> tuple[str, str]:
    """``(cause, details)`` for a failed run, read from its output.

    DP-506 (MA-02). A snappy stage that exited 1 reached the user as "The
    stage could not run." while its log held the one sentence that says what
    to change -- OpenFOAM's ``FOAM FATAL ERROR`` block naming the unknown
    region and listing the valid ones. That block is the cause when there is
    one: its message lines are the gist, the whole block is the details.
    Otherwise the last lines that say *error* are the cause, and the log's
    tail is the details. The cause is empty when no line says what went
    wrong; nothing is made up to fill it.

    DP-7927. A program that crashed prints where it was, ``#0
    Foam::error::printStack``, and that line says *error* too. The cause is
    then how it ended, in words, with what to try.
    """
    lines = [line.rstrip() for line in str(text or '').splitlines()]
    start = None
    for index, line in enumerate(lines):
        if _FOAM_FATAL.search(line):
            start = index
    if start is not None:
        block = []
        for line in lines[start:]:
            block.append(line)
            if _RANK.sub('', line).strip().startswith(_FOAM_TRAILER[2:]):
                break
        header = _FOAM_FATAL.split(lines[start], maxsplit=1)[-1]
        message = [header.strip(' :')] if header.strip(' :') else []
        for line in block[1:]:
            stripped = _RANK.sub('', line).strip()
            if stripped.startswith(_FOAM_TRAILER):
                break
            if stripped:
                message.append(stripped)
        details = '\n'.join(block).strip('\n')
        return '\n'.join(message) or details, details
    meaningful = [line for line in lines if line.strip()]
    crash = crash_sentence(*crash_of(text))
    if crash:
        # Gmsh's own word on what went wrong stands before the end it met.
        said = [line.strip() for line in meaningful
                if re.match(r'\s*Error\s+:', line)]
        return ('\n'.join([*said[-_CAUSE_LINES:], crash]),
                '\n'.join(meaningful[-_DETAIL_LINES:]))
    errors = [line.strip() for line in meaningful if _ERROR_LINE.search(line)
              and not _START_BANNER.match(line)]
    if not errors:
        return '', '\n'.join(meaningful[-_DETAIL_LINES:])
    return ('\n'.join(errors[-_CAUSE_LINES:]),
            '\n'.join(meaningful[-_DETAIL_LINES:]))


_PROGRESS_FAILED = re.compile(r'^FOAMMESH_PROGRESS (\{.*"kind":"failed".*\})\s*$')


def progress_failure_message(text: str) -> str:
    """The message of the last ``failed`` progress record in *text*, or ``''``.

    DP-6074. A Gmsh runner that refuses a job says why in a ``kind: failed``
    progress record (and ``result.json``); the job reported only
    ``process exited with code 1``, so the one sentence that says what to
    change reached the run's log and nothing else.
    """
    import json
    message = ''
    for line in str(text or '').splitlines():
        found = _PROGRESS_FAILED.match(line.strip())
        if found is None:
            continue
        try:
            message = str(json.loads(found.group(1)).get('message') or '')
        except ValueError:
            continue
    return message.strip()


def read_progress_failure(log) -> str:
    """:func:`progress_failure_message` of the log at *log*; ``''`` if unreadable."""
    if not log:
        return ''
    try:
        with Path(log).open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - _CAUSE_TAIL_BYTES))
            raw = stream.read()
    except (OSError, ValueError):
        return ''
    return progress_failure_message(raw.decode('utf-8', errors='replace'))


def read_failure_cause(log) -> tuple[str, str]:
    """:func:`failure_cause` of the log at *log*; ``('', '')`` if unreadable."""
    if not log:
        return '', ''
    try:
        path = Path(log)
        with path.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - _CAUSE_TAIL_BYTES))
            raw = stream.read()
    except (OSError, ValueError):
        return '', ''
    return failure_cause(raw.decode('utf-8', errors='replace'))


#: Plan 35 CR5 step 3. Signal numbers worth naming, by their POSIX names.
SIGNAL_NAMES = {1: 'SIGHUP', 2: 'SIGINT', 4: 'SIGILL', 6: 'SIGABRT',
                7: 'SIGBUS', 8: 'SIGFPE', 9: 'SIGKILL', 11: 'SIGSEGV',
                13: 'SIGPIPE', 15: 'SIGTERM'}


def outside_failure(job) -> str:
    """Why a run ended for a reason outside the mesher, or ``''``.

    DP-7667. *job* is the ``job`` of an execution payload. A WSL that does not
    answer, a connection lost on the way and a program that never started are
    known to the job; a log read for the cause, or a missing result file, says
    something else about the same run. Both engines ask this first.
    """
    job = job if isinstance(job, Mapping) else {}
    decoded = job.get('exit')
    decoded = decoded if isinstance(decoded, Mapping) else {}
    kind = str(decoded.get('kind') or job.get('error_category') or '')
    reason = str(decoded.get('reason') or job.get('error') or '').strip()
    if kind == 'launch':
        return (reason if reason.startswith('could not be started')
                else f'could not be started: {reason}').rstrip(': ')
    if kind != 'transport':
        return ''
    reason = reason.removeprefix('transport-error:').strip().rstrip('.')
    name = str(decoded.get('distribution') or '')
    if 'WSL' not in reason:
        reason = ('the connection to ' + ('WSL' if name else 'the program')
                  + ' was lost' + (f' ({reason})' if reason else ''))
    if 'WSL' not in reason:
        return reason
    if name and name not in reason:
        reason = f'{reason} (distribution {name})'
    return (f'{reason}. Check that WSL starts'
            + (f' with "wsl -d {name}"' if name else '') + ', then run again')


def exit_signal(returncode) -> int:
    """The signal a return code reports, or 0.

    Both conventions: a shell (which is what runs every mesher inside WSL)
    reports a signal death as 128 + N, Python's ``subprocess`` as -N. 128
    exactly is not a signal.
    """
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return 0
    number = -code if code < 0 else (code - 128 if code > 128 else 0)
    return number if 0 < number <= 64 else 0


def wsl_memory_limit(config_path=None) -> str:
    """The ``memory`` value of ``%USERPROFILE%\\.wslconfig``, or ``''``."""
    import os
    path = Path(config_path) if config_path else (
        Path(os.environ.get('USERPROFILE') or Path.home()) / '.wslconfig')
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    section = ''
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip().lower()
        elif section == 'wsl2' and '=' in line:
            key, value = (part.strip() for part in line.split('=', 1))
            if key.lower() == 'memory':
                return value
    return ''


@dataclass(frozen=True)
class ExitDecoding:
    """How a mesher ended, in words, with what the user can do about it."""

    kind: str
    reason: str
    signal: str = ''
    actions: tuple[str, ...] = ()
    hint: str = ''

    def to_dict(self) -> dict:
        return {'kind': self.kind, 'reason': self.reason, 'signal': self.signal,
                'actions': list(self.actions), 'hint': self.hint}


def decode_exit(returncode, *, transport_lost: bool = False, log_tail: str = '',
                wslconfig=None) -> ExitDecoding:
    """Plan 35 CR5 step 3: one decoder for both engines.

    *transport_lost* means the WSL relay ended without the wrapper's
    ``FOAMMESH_EXIT`` acknowledgement: ``wsl.exe``'s own code (1, or
    ``0xffffffff``) is then not the mesher's, and saying "exited with code 1"
    would be a guess dressed as a fact.
    """
    if transport_lost:
        return ExitDecoding(
            'transport', 'the connection to WSL was lost', actions=('retry',))
    try:
        code = int(returncode)
    except (TypeError, ValueError):
        return ExitDecoding('unknown', 'ended without a return code',
                            actions=('retry',))
    if code == 0:
        return ExitDecoding('ok', '')
    number = exit_signal(code)
    name = SIGNAL_NAMES.get(number, f'signal {number}' if number else '')
    if number == 11:
        return ExitDecoding('segfault', 'crashed (segmentation fault)', name,
                            ('retry',))
    if number == 6:
        cause = failure_cause(log_tail)[0] if log_tail else ''
        reason = 'aborted' + (f': {cause}' if cause else '')
        return ExitDecoding('abort', reason, name, ('retry',))
    if number == 8:
        return ExitDecoding('fpe', 'floating-point error', name, ('retry',))
    if number == 9:
        from foammesh.core import solver_environment       # Plan 56
        memory = wsl_memory_limit(wslconfig)
        owner = solver_environment.current_keeper()
        raise_it = (
            f'Raise WSL memory in {solver_environment.where_to_repair(owner)}; '
            'or ask for a coarser mesh.' if owner else
            'Raise WSL memory: set memory= under [wsl2] in '
            '%USERPROFILE%\\.wslconfig, then restart WSL; or ask for a '
            'coarser mesh.')
        limit = (f'the WSL memory limit is {memory} (.wslconfig)' if memory
                 else 'WSL has its default memory limit (no memory= in .wslconfig)')
        return ExitDecoding(
            'oom', f'killed, most likely out of memory in WSL; {limit}', name,
            ('retry', 'raise_wsl_memory'), raise_it)
    if number:
        return ExitDecoding('signal', f'killed by {name}', name, ('retry',))
    return ExitDecoding('exit', f'exited with code {code}', actions=('retry',))


def drawable_root(run_root) -> str:
    """The case root under ``run_root`` the polyMesh loader can open, or ''.

    A refused Gmsh run leaves ``mesh.msh`` and nothing else: the publisher is
    what turns an ``.msh`` into a polyMesh and it never ran. Nothing in the
    render path reads Gmsh's format, so unless some step has staged a polyMesh
    inside the run directory there is nothing to draw -- which is a fact to
    report, not one to paper over with the previous mesh.
    """
    root = Path(run_root)
    for name in _RUN_CASE_ROOTS:
        candidate = (root if name == '.' else root / name)
        if (candidate / 'constant' / 'polyMesh').is_dir():
            return str(candidate)
    return ''


def _content_id(payload: dict) -> str:
    """The run's own content identity for its mesh, if it computed one.

    The Gmsh run manifest records ``mesh_sha256`` -- a real digest of the
    ``.msh`` -- which is what section 4.2 asks acceptance and export to bind
    to. A second-resolution modification time is not a publication identity;
    the cheap fingerprint is only the fallback for a run that recorded none.
    """
    manifest = payload.get('run_manifest') or {}
    return str(manifest.get('mesh_sha256') or payload.get('mesh_sha256') or '')


def _surface_path(payload: dict, run_path) -> str:
    """Where this run left its surface pass, or '' -- DP-133.

    The run's own manifest records it. The fallback to the run directory is
    for a run that finished before that key existed and whose `surface.msh`
    is nonetheless sitting there; it is a re-read of a file the run wrote,
    not a guess at one it might have.

    Either way the file is checked. A recorded path is an absolute path from
    the machine the run happened on, and a run directory that has since been
    moved or cleaned out must read as "no surface pass" rather than as one
    the viewport will fail to open.
    """
    record = (payload.get('run_manifest') or {}).get('surface_artifact') or {}
    candidate = str(record.get('path') or '')
    if not candidate and run_path:
        candidate = str(Path(run_path) / 'surface.msh')
    if candidate and Path(candidate).is_file():
        return candidate
    return ''


def _meshes_a_section(run_path) -> bool:
    """Whether the run's job asked for a 2D or axisymmetric section.

    DP-6482. The run's own job is asked, not the file: a volume run whose
    file holds only faces is a failure the viewport says out loud (DP-133),
    and only a run that asked for a section is read as one. No job, or one
    that cannot be read, is not a section.
    """
    import json

    if not run_path:
        return False
    try:
        job = json.loads((Path(run_path) / 'job.json').read_text(
            encoding='utf-8'))
    except (OSError, ValueError):
        return False
    intent = job.get('intent') if isinstance(job, dict) else None
    dimensionality = (intent.get('dimensionality')
                      if isinstance(intent, dict) else None)
    return bool(isinstance(dimensionality, dict)
                and dimensionality.get('planar'))


def _cell_count(payload: dict) -> int:
    """How many cells the *run* reported, before anything was drawn."""
    manifest = payload.get('run_manifest') or {}
    statistics = (manifest.get('statistics') or {}).get('mesh') or {}
    for value in (statistics.get('cells'),
                  ((payload.get('quality_report') or {}).get('result')
                   or {}).get('cells')):
        try:
            count = int(value)
        except (TypeError, ValueError):
            continue
        if count > 0:
            return count
    return 0


@dataclass(frozen=True)
class RunResultHandle:
    """One run's identity and the artifact that belongs to it."""

    run_id: str = ''
    engine: str = ''
    artifact_path: str = ''
    fingerprint: str = ''
    verdict: str = NOTHING
    cell_count: int = 0
    #: Case root for the polyMesh loader. Empty for a native artifact, which
    #: is opened by path rather than through a case.
    case_root: str = ''
    #: Which reader opens :attr:`artifact_path` -- one of
    #: :data:`READABLE_FORMATS`.
    artifact_format: str = ''
    #: Native, visualization derivative or exported (section 4.2).
    artifact_role: str = NATIVE
    #: Content identity where the run computed one (the manifest's
    #: ``mesh_sha256``). The cheap fingerprint stands in when it did not.
    content_id: str = ''
    #: Set when this handle is a deliberate re-selection of an earlier result
    #: rather than the result of the run that just finished.
    label: str = ''
    #: DP-133. The surface pass this run kept, if it kept one. Carried on the
    #: handle rather than looked for at the moment of asking, because by then
    #: the only thing that knows which run directory to look in is the handle.
    #: Empty for a section, for a run that wrote none, and for snappy, which
    #: shows its stages as it goes and has never needed this.
    surface_path: str = ''
    #: DP-6482. The run meshed a 2D or axisymmetric section, so its native
    #: file holds faces and no volume, and those faces are its cells. Read
    #: from the run's own job, the same field the run's census reads.
    section: bool = False
    #: DP-6490. When the run finished (ISO 8601, as its job or manifest
    #: records it), so the line can name the run by when it ran rather than
    #: by its id. Empty when the record does not say.
    finished_at: str = ''
    #: DP-7130. What the automatic check after publication said, when it
    #: found the mesh not runnable. ``accepted`` is the Gmsh element gate's
    #: verdict; a checkMesh that then refused the published polyMesh is a
    #: second, separate verdict, and the line above the picture used to keep
    #: only the first ("accepted" over a mesh checkMesh had called NOT
    #: runnable). Empty when no check ran or the check passed.
    check_note: str = ''
    #: DP-7133. Why a run that left no mesh left none, in the run's own words
    #: (its payload ``reason``). The line above the picture and the status
    #: strip said only "no mesh for this run", while the reason was in a run
    #: line the console cut off. Empty for a run that built a mesh.
    reason: str = ''
    #: DP-7868. The run ended early and kept the stages it had finished.
    kept: bool = False
    #: DP-8008. An imported mesh: no run made it, and none was accepted.
    imported: bool = False

    # -- producing side ---------------------------------------------------- #

    @staticmethod
    def identity_payload(*, run_id: str, engine: str, artifact,
                         run_path='') -> dict:
        """The identity fields an operation puts on its result payload.

        Written before the quality gate can refuse the run, because a refused
        run is exactly the one whose artifact the viewport has to name.
        """
        return {
            'engine': str(engine),
            'run_id': str(run_id),
            'run_path': str(run_path or ''),
            'artifact_path': str(artifact or ''),
            'artifact_fingerprint': fingerprint_of(artifact) if artifact
            else '',
        }

    # -- consuming side ---------------------------------------------------- #

    @classmethod
    def from_payload(cls, payload, *, status: str, case_path,
                     engine: str = '') -> 'RunResultHandle':
        """Read one run's handle off the payload its operation returned."""
        payload = dict(payload or {})
        # DP-6490. When the run finished, so the card can name it in words.
        finished_at = _finished_at(payload)
        case = Path(case_path)
        mesh_state = payload.get('mesh_state') or {}
        engine_id = str(payload.get('engine') or mesh_state.get('engine_id')
                        or engine or '')
        run_id = str(payload.get('run_id') or mesh_state.get('run_id') or '')
        built = (bool(payload.get('quality_verdict'))
                 or bool(payload.get('built')))
        verdict = _verdict_for(str(status), built)
        gate = payload.get('quality_verdict')
        if (verdict == REFUSED and isinstance(gate, dict)
                and gate.get('accepted') is True):
            # DP-7220. A run whose gate passed and that failed after it (a
            # publication or a census refusal) was not refused on quality:
            # the line said "candidate, refused on quality" while the Mesh
            # quality strip said "pass". It is a candidate that did not
            # finish, and its reason says why.
            verdict = CANDIDATE
        run_path = payload.get('run_path') or (
            case / 'foammesh' / 'runs' / run_id if run_id else '')
        # DP-133. Read before the branches below and given to every one of
        # them, because a run that left a surface pass left it whichever way
        # the run ended -- and the run whose volume pass failed outright is
        # the one for which it is worth the most.
        surface = _surface_path(payload, run_path)

        root_mesh = case / 'constant' / 'polyMesh'
        if verdict == NOTHING:
            return cls(run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
                       cell_count=_cell_count(payload),
                       surface_path=surface,
                       reason=_failure_reason(payload),
                       kept=payload.get('earlier_mesh') != 'kept' and bool(
                           payload.get('kept_stages')
                           or payload.get('kept_mesh_pending')))
        # DP-7196. A run that built a mesh and still ended failed says why:
        # a refused publication (a folded periodic pair, DP-7131) left the
        # run line reading only "candidate" over the cells.
        reason = (_failure_reason(payload)
                  if str(status).strip().lower() == 'failed' else '')
        if engine_id != 'gmsh':
            # snappyHexMesh meshes the case in place: its candidate *is* the
            # root mesh, refused or not, because it has already overwritten
            # whatever was there.
            #
            # The case root is named without checking for
            # `constant/polyMesh`: a multi-region mesh is in
            # `constant/<region>/polyMesh` and a time-directory mesh is
            # somewhere else again, and the loader already refuses a case
            # with no mesh anywhere (`PolyMeshLoader.hasMesh`). Guessing
            # here would take a region mesh off the screen to fix a Gmsh
            # defect that has nothing to do with it.
            return cls(
                run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
                artifact_path=str(root_mesh),
                fingerprint=(str(mesh_state.get('fingerprint') or '')
                             or fingerprint_of(root_mesh)),
                cell_count=_cell_count(payload),
                case_root=str(case), artifact_format=POLY_MESH,
                surface_path=surface)

        # A Gmsh run. C31-03: the polyMesh at the case root is claimed only
        # when *this* run's publication record says this run wrote it. An
        # accepted run that published nothing -- which since CP-01 is every
        # run with no solver target -- owns its `.msh` and not the root, and
        # so does a refused candidate. Substituting the root here is how a
        # previous run's cells came to be shown under this run's verdict.
        published = _published_case_root(payload, case)
        if published:
            return cls(
                run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
                artifact_path=str(Path(published) / 'constant' / 'polyMesh'),
                fingerprint=fingerprint_of(
                    Path(published) / 'constant' / 'polyMesh'),
                cell_count=_cell_count(payload),
                case_root=str(published), artifact_format=POLY_MESH,
                content_id=_content_id(payload), surface_path=surface,
                reason=reason,
                check_note=_check_note(payload))

        artifact = payload.get('artifact_path') or (
            str(Path(run_path) / 'mesh.msh') if run_path else '')
        # The mesher's own file is the result. The viewport reads it directly
        # (`core.mesh.msh_scene`), so a refused candidate is drawn from its
        # own run directory and is never published to the accepted case root
        # merely to be rendered.
        if artifact and Path(artifact).is_file():
            return cls(
                run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
                artifact_path=str(artifact),
                fingerprint=str(payload.get('artifact_fingerprint') or ''),
                cell_count=_cell_count(payload), case_root='',
                artifact_format=GMSH_MSH, content_id=_content_id(payload),
                surface_path=surface, section=_meshes_a_section(run_path),
                reason=reason)
        # No native file to read -- but a step may have staged a polyMesh
        # inside the run directory. That is a labelled derivative *under the
        # run*, not a publication.
        staged = drawable_root(run_path) if run_path else ''
        if staged:
            return cls(
                run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
                artifact_path=str(Path(staged) / 'constant' / 'polyMesh'),
                fingerprint=str(payload.get('artifact_fingerprint') or ''),
                cell_count=_cell_count(payload), case_root=str(staged),
                artifact_format=POLY_MESH, artifact_role=DERIVATIVE,
                content_id=_content_id(payload), surface_path=surface,
                reason=reason)
        return cls(
            run_id=run_id, engine=engine_id, verdict=verdict,
                finished_at=finished_at,
            artifact_path=str(artifact or ''),
            fingerprint=str(payload.get('artifact_fingerprint') or ''),
            cell_count=_cell_count(payload), case_root='',
            artifact_format=GMSH_MSH if artifact else '',
            content_id=_content_id(payload), surface_path=surface,
            section=_meshes_a_section(run_path) if artifact else False,
            reason=reason)

    # -- what the viewport asks it ----------------------------------------- #

    @property
    def produced_a_mesh(self) -> bool:
        return self.verdict in (ACCEPTED, CANDIDATE, REFUSED)

    @property
    def state(self) -> str:
        """The section-4.2 state name for this result."""
        return _STATE.get(self.verdict, self.verdict)

    @property
    def artifact_id(self) -> str:
        """What headers, counters, overlays and selection are bound to.

        Run plus format plus content: two runs of the same case differ, and so
        do the native mesh and the polyMesh published from it, which is the
        distinction an overlay computed on one must not cross onto the other.
        """
        if not self.artifact_path:
            return ''
        return '#'.join((self.run_id or self.engine or 'run',
                         self.artifact_format or 'unknown',
                         self.content_id or self.fingerprint or ''))

    @property
    def drawable(self) -> bool:
        """Whether the viewport has a reader for this run's own artifact."""
        if self.artifact_format == POLY_MESH:
            return bool(self.case_root)
        if self.artifact_format in (GMSH_MSH, GMSH_SURFACE_MSH):
            return (bool(self.artifact_path)
                    and Path(self.artifact_path).is_file())
        return False

    def surface_result(self) -> 'RunResultHandle | None':
        """This run's surface pass as a result in its own right, or ``None``.

        DP-133. A separate handle rather than a second path on this one,
        because everything downstream of a handle -- the reader that opens
        it, the sentence above the picture, the identity the overlay and the
        selection are bound to -- has to change together when the user asks
        for the surface instead of the volume. Two artifacts of one run are
        two results; treating them as one result with a flag is how a
        selection computed on the volume ends up drawn over the surface.

        The cell count is dropped rather than carried over: it counts the
        volume's cells, and this mesh has none. No ``label`` either: the
        format already names itself in the sentence, and a label would say
        the same words twice.
        """
        if not self.surface_path:
            return None
        return RunResultHandle(
            run_id=self.run_id, engine=self.engine,
            artifact_path=self.surface_path,
            fingerprint=fingerprint_of(self.surface_path),
            verdict=self.verdict, cell_count=0, case_root='',
            artifact_format=GMSH_SURFACE_MSH, artifact_role=NATIVE,
            finished_at=self.finished_at)

    def run_name(self) -> str:
        """DP-6490. The run in words: what meshed it and when it finished.

        MEASURED live (Plan 50, w-diag): the card read "19,317 cells /
        1ec51716d8d243fca3206c4a50d5d8ea · accepted · polyMesh". An id is
        for the log and the records; a person tells runs apart by what ran
        and when. Empty for a mesh no run of ours made.
        """
        if not (self.run_id or self.engine):
            return ''
        # DP-6490: the mesher's name as a person knows it, from the one rule
        # (DP-226).
        from foammesh.core.naming import EXACT_NAMES
        engine = EXACT_NAMES.get(str(self.engine).lower(), self.engine)
        name = f'Meshed with {engine}' if engine else 'Meshed in FoamMesh'
        if self.verdict == NOTHING:
            # DP-7104. A run that made no mesh did not mesh: "Meshed with
            # Gmsh at 00:39 · no mesh for this run" said both.
            name = f'{engine} run' if engine else 'FoamMesh run'
        when = _when_text(self.finished_at)
        return f'{name} {when}' if when else name

    def describe(self) -> str:
        """The line the viewport header shows above the picture."""
        disposition = (_KEPT if self.kept else
                       _DISPOSITION.get(self.verdict, self.verdict))
        if (self.label and self.engine == 'snappy' and not self.run_id
                and self.verdict == ACCEPTED):
            disposition = _STEP_FINISHED
        name = self.run_name()
        # DP-6490. A labelled mesh no run claims is not given the word "run".
        if self.imported:
            when = _when_text(self.finished_at)
            parts = [f'{self.label} {when}' if when else self.label]
        elif self.label:
            parts = [self.label] + ([name] if name else []) + [disposition]
        else:
            parts = [name or 'run', disposition]
        if not self.produced_a_mesh:
            if self.reason:
                parts.append(first_sentence(self.reason))
            return ' · '.join(parts)
        if self.check_note:
            parts.append(self.check_note)
        if self.reason:
            # DP-7196. Built, then refused for a reason that is not quality.
            parts.append(first_sentence(self.reason))
        if self.cell_count:
            parts.append(f'{self.cell_count:,} cells')
        if self.drawable and self.artifact_format in _FORMAT_LABEL:
            parts.append(_FORMAT_LABEL[self.artifact_format])
        if not self.drawable:
            # Said out loud, because the alternative the user would otherwise
            # assume -- that the cells on screen are this run's -- is the
            # thing F-37 was.
            parts.append('not drawn: this run left no artifact to read')
        return ' · '.join(parts)


def _failure_reason(payload: dict) -> str:
    """DP-7133. The reason a run gave for leaving no mesh, or ``''``."""
    for key in ('reason', 'error'):
        text = str(payload.get(key) or '').strip()
        if text:
            return text
    return ''


#: DP-7133. How long the reason may run on the one-line header.
_REASON_CHARS = 240


def first_sentence(text: str) -> str:
    """The first sentence of *text*, cut at a word if it runs past the line."""
    text = ' '.join(str(text or '').split())
    match = re.search(r'(?<=[.!?])\s', text)
    if match:
        text = text[:match.start()]
    if len(text) > _REASON_CHARS:
        text = text[:_REASON_CHARS].rsplit(' ', 1)[0] + ' …'
    return text


def _check_note(payload: dict) -> str:
    """DP-7130. The run's own check, when it found the mesh Poor or unusable.

    DP-7375. In the word the strip uses. A run recorded without a level is
    named only when its check failed.
    """
    from foammesh.core.quality.level import POOR, UNUSABLE, level_word

    check = payload.get('check_mesh')
    if not isinstance(check, dict) or not check.get('ran'):
        return ''
    if (check.get('mesh_ok') is not False and not check.get('stopped')
            and str(check.get('severity') or '') != 'blocking'
            and str(check.get('level') or '') not in (POOR, UNUSABLE)):
        return ''
    if check.get('check') == 'quality.su2_readiness':
        return 'SU2 readiness check: not ready'
    if check.get('stopped') and check.get('level') != UNUSABLE:
        return 'the mesh check did not finish'                  # DP-8911
    if not check.get('level'):
        return 'checkMesh: failed'
    if check['level'] not in (POOR, UNUSABLE):
        return ''
    return f"mesh check: {level_word(check['level'])}"


def _published_case_root(payload: dict, case: Path) -> str:
    """The case root this run published to, or '' if it published nothing.

    The run's own publication record is the only evidence accepted. A record
    that says ``skipped`` or ``failed`` published nothing, and an absent
    record is not evidence of a publication either: since CP-01 a run with no
    solver target skips publication and still finishes accepted, so "accepted"
    on its own says nothing about ``constant/polyMesh``.
    """
    publication = payload.get('publication')
    if not isinstance(publication, dict):
        return ''
    if str(publication.get('status') or '') in ('skipped', 'failed'):
        return ''
    destination = str(publication.get('destination') or '')
    if not destination:
        return ''
    path = Path(destination)
    if path.name == 'polyMesh' and path.parent.name == 'constant':
        return str(path.parent.parent)
    return str(case)


# -- reopening a case (CP-02 item 7) ---------------------------------------- #
#
# Everything above answers "what did the run that just finished produce". A
# case opened tomorrow asks the same question with no payload to read it off,
# and the old answer -- draw ``constant/polyMesh`` if one is there -- is the
# same substitution in a different place: it cannot name the run, and on a
# native Gmsh case it finds nothing at all while the run's ``.msh`` sits in
# the run directory.
#
# The durable record is each run's own ``run-manifest.json``. MEASURED across
# the fourteen manifests under ``test_cases/gmsh``: every one carries
# ``run_id``, ``engine_id``, ``mesh_sha256``, ``finished_at``,
# ``statistics.mesh.cells``, a ``quality_verdict`` and a ``publication``
# document -- and finned_tube's run gmsh-7f84fde4b0c3454e carries
# ``accepted: false``, ``publication.status: failed``, no
# ``constant/polyMesh`` and a 141,486-cell ``mesh.msh``. That case is exactly
# the one this section has to be able to reopen.
#
# Read as plain JSON rather than through ``core.gmsh.manifest``, to keep this
# module free of the engine packages.

#: The file each run writes describing itself.
RUN_MANIFEST = 'run-manifest.json'


def _read_manifest(run_root: Path) -> dict:
    import json

    try:
        document = json.loads(
            (run_root / RUN_MANIFEST).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def _reopened_publication(case: Path, document: dict) -> dict:
    """The run's publication record, re-checked against the case on disk.

    The recorded destination is an absolute path from the machine the run
    happened on; a case that has since been copied, moved, or had its mesh
    deleted would otherwise be reported as publishing to a directory that is
    not there. So the record is honoured only when this case really holds a
    ``constant/polyMesh`` now, and it names *this* case root when it does.
    """
    publication = document.get('publication')
    if not isinstance(publication, dict):
        return {}
    if not (case / 'constant' / 'polyMesh').is_dir():
        return {}
    return dict(publication, destination=str(case / 'constant' / 'polyMesh'))


def case_holds_another_mesh(case_path, document) -> bool:
    """DP-7872. Whether the case's polyMesh cannot be this run's.

    Only by what is recorded, never by the times of files or the clock: a
    copy, an unpacked file, a FAT disk or a clock set back changes those and
    not the mesh. A run that left no polyMesh in the case has none that is
    there now. One an earlier mesh was put back over is marked by the restore
    (``discarded``), which :func:`case_results` reads.
    """
    publication = (document or {}).get('publication')
    if not isinstance(publication, dict) or not publication.get(
            'no_case_mesh'):
        return False
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    return any((mesh / name).is_file() for name in ('points', 'points.gz'))


def verdict_for_disposition(disposition: str, *, built: bool) -> str:
    """The verdict for one of ``core.gmsh.manifest``'s dispositions.

    Only ``accepted`` is an acceptance and only ``rejected`` is a refusal on
    quality. Everything else -- failed, cancelled, incomplete, a publication
    interrupted mid-flight -- is a mesh that exists and is not the accepted
    result, which is what section 4.2 calls a *candidate*. Written as a
    default rather than a table so that a disposition the manifest module
    grows later reads as a candidate, never as an acceptance: the safe
    direction for a word this module has not been taught yet.
    """
    if not built:
        return NOTHING
    token = str(disposition or '').strip().lower()
    if token == 'accepted':
        return ACCEPTED
    if token == 'rejected':
        return REFUSED
    return CANDIDATE


def _run_status(document: dict) -> str:
    """How a stored run ended, in :meth:`RunResultHandle.from_payload` terms.

    Read, not re-derived. ``core.gmsh.manifest.run_disposition`` is the one
    place that decides what a stored manifest says happened to its run, and it
    weighs three fields this module used to weigh two of: the lifecycle
    status, the publication record beneath it, and the gate verdict.

    CP-05 item 4 is where those disagree. The Gmsh pipeline records the gate
    verdict and *then* publishes, so a run whose publication was cancelled or
    failed carries ``accepted: true`` under a status that is not an ending.
    MEASURED again after CP-05b added ``record_publication_started``: a run
    killed mid-publish and then reconciled to ``interrupted`` still read back
    as ``gmsh-a - accepted - 1 cells - native Gmsh mesh``, because this
    module kept its own list of unfinished statuses and neither ``publishing``
    nor ``interrupted`` was on it. Two vocabularies for one question is how
    that gap opened; there is now one.

    Imported inside the function on purpose. This module is deliberately pure
    -- no Qt, no VTK, no facade -- and reads run manifests as plain JSON, so
    the engine package is a dependency of this one function and not of the
    module.
    """
    from foammesh.core.gmsh.manifest import run_disposition

    verdict = verdict_for_disposition(run_disposition(document), built=True)
    if verdict == ACCEPTED:
        return 'accepted'
    return 'refused' if verdict == REFUSED else 'candidate'


def _handle_from_manifest(case: Path, run_root: Path,
                          document: dict) -> RunResultHandle:
    """One stored run, as the handle the viewport would have been given."""
    payload = {
        'engine': str(document.get('engine_id') or ''),
        'run_id': str(document.get('run_id') or run_root.name),
        'run_path': str(run_root),
        'artifact_path': str(run_root / 'mesh.msh'),
        'artifact_fingerprint': fingerprint_of(run_root / 'mesh.msh'),
        'publication': _reopened_publication(case, document),
        'quality_verdict': document.get('quality_verdict') or {},
        'run_manifest': document,
    }
    return RunResultHandle.from_payload(
        payload, status=_run_status(document),
        case_path=case, engine=str(document.get('engine_id') or ''))


def _any_mesh_in(case: Path) -> bool:
    """Whether the case holds an OpenFOAM mesh of any kind: its own, one of a
    region or a time, or one still split among the processors."""
    return any((folder / name).is_file()
               for pattern in ('constant/polyMesh', 'constant/*/polyMesh',
                               '[0-9]*/polyMesh',
                               'processor[0-9]*/constant/polyMesh',
                               'processor[0-9]*/constant/*/polyMesh',
                               'processor[0-9]*/[0-9]*/polyMesh')
               for folder in case.glob(pattern)
               for name in ('faces', 'faces.gz', 'points', 'points.gz'))


def case_results(case_path) -> list:
    """Every run whose mesh this case still holds, newest first.

    DP-8079. snappyHexMesh writes the case's own mesh and leaves none with
    its run, so no such run is listed once an unlock has taken the mesh: the
    case was opened under "Meshed with snappyHexMesh at 10:08 · accepted".
    """
    case = Path(case_path)
    runs = case / 'foammesh' / 'runs'
    try:
        entries = sorted(runs.iterdir())
    except OSError:
        return []
    found = []
    for run_root in entries:
        if not run_root.is_dir():
            continue
        document = _read_manifest(run_root)
        # DP-7643. A step was unlocked since: not a mesh of the case.
        if not document or document.get('discarded'):
            continue
        stamp = str(document.get('finished_at')
                    or document.get('launched_at')
                    or document.get('created_at') or '')
        found.append((stamp, run_root.name,
                      _handle_from_manifest(case, run_root, document)))
    found.sort(key=lambda row: (row[0], row[1]), reverse=True)
    handles = [handle for _stamp, _name, handle in found]
    if (any(_meshed_in_place(handle) for handle in handles)
            and not _any_mesh_in(case)):
        handles = [item for item in handles if not _meshed_in_place(item)]
    return handles


def _meshed_in_place(handle) -> bool:
    return handle.engine != 'gmsh' and handle.artifact_format == POLY_MESH


def accepted_result(case_path, *, exclude_run: str = ''):
    """The run the case root's mesh belongs to, or ``None``.

    The separate accepted-result pointer of section 4.2: the newest run that
    was accepted *and* published. A rejected candidate never becomes this,
    whatever it left behind in its own directory. An imported mesh is in its
    place when the case holds one (DP-8008).
    """
    imported = imported_result(case_path)
    if imported is not None:
        return imported
    if _unfinished_mesh(case_path) is not None:
        return None
    for handle in case_results(case_path):
        if exclude_run and handle.run_id == exclude_run:
            continue
        if _replaced(case_path, handle):
            continue
        if handle.verdict == ACCEPTED and handle.artifact_format == POLY_MESH:
            return handle
    return None


def _replaced(case_path, handle) -> bool:
    return case_holds_another_mesh(case_path, _read_manifest(
        Path(case_path) / 'foammesh' / 'runs' / handle.run_id))


def _unfinished_mesh(case_path) -> dict | None:
    """The record of the case's mesh when a step of the snappy route wrote it
    and no Run to end did, else ``None``.

    DP-7868. A run's publication is honoured whenever the case has a
    polyMesh, so the Snap mesh kept from a cancelled run was named as the
    finished run before it, "accepted".
    """
    from foammesh.core.mesh import mesh_stage

    entry = mesh_stage.read(case_path)
    return entry if entry and entry.get('steps') and not entry.get(
        'finished') else None


def unfinished_result(case_path):
    """The mesh a step of the snappy route left in the case, named by that
    step, or ``None`` when a whole run or something else made the mesh."""
    from foammesh.core.mesh.mesh_stage import STEP_NAMES

    entry = _unfinished_mesh(case_path)
    if entry is None:
        return None
    step = str(entry['steps'][-1])
    name = STEP_NAMES.get(step, step)
    if not _kept_from_stopped_run(case_path, step):
        return stage_result(case_path, name,
                            finished_at=str(entry.get('at') or ''))
    return stage_result(case_path, KEPT_FROM_STOPPED.format(name),
                        finished_at=str(entry.get('at') or ''),
                        finished=False)


#: The name of the stage a stopped or failed Run to end kept.
KEPT_FROM_STOPPED = '{0}, kept from the stopped run'


def _kept_from_stopped_run(case_path, step: str) -> bool:
    """Whether *step* is the last one a Run to end kept that did not finish."""
    try:
        kept = json.loads((Path(case_path) / 'foammesh'
                           / 'pipeline-resume.json').read_text(
                               encoding='utf-8'))['kept']
        if str(kept[-1]['stage']) != step:
            return False
        # DP-8630. An earlier mesh that ends at the same step, put back.
        from foammesh.core.jobs import stage_snapshots
        live = stage_snapshots.live_kept_stage(case_path)
        return live is None or live[1] != step or live[0] == str(
            kept[-1].get('revision') or live[0])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return False


def imported_result(case_path):
    """DP-8008. The mesh of the case when it was imported, named by its file,
    or ``None``.

    A run's publication is honoured whenever the case has a polyMesh, so a
    mesh imported over a finished run was named as that run's, "accepted".
    The import wrote down the mesh it brought, so this holds as well after a
    restore, an undo, a change of mesher and in another copy of the case.
    """
    from foammesh.core.case import (
        ArtifactHistoryStore, MeshOrigin, fingerprint_poly_mesh,
        load_case_metadata)
    from foammesh.core.case.artifact_history import import_of_mesh

    case = Path(case_path)
    mesh = case / 'constant' / 'polyMesh'
    if not mesh.is_dir() or not ArtifactHistoryStore(case).path.is_file():
        return None
    try:
        found = fingerprint_poly_mesh(mesh)
    except (OSError, ValueError):
        return None
    try:
        record = load_case_metadata(case)
        if (record.mesh_origin is MeshOrigin.GENERATED
                and record.mesh_fingerprint == found):
            return None                 # a run made the same mesh since
    except (OSError, ValueError):
        pass
    entry = import_of_mesh(case, found.digest)
    if entry is None:
        return None
    return RunResultHandle(
        verdict=ACCEPTED, case_root=str(case), artifact_path=str(mesh),
        fingerprint=fingerprint_of(mesh), artifact_format=POLY_MESH,
        label=_import_label(entry.details), finished_at=entry.timestamp,
        imported=True)


def _import_label(details: dict) -> str:
    """``Imported from duct.msh``; a case folder by its own name."""
    source = str(details.get('source_file') or details.get('source_case')
                 or '').replace('\\', '/').rstrip('/')
    parts = [part for part in source.split('/') if part]
    while len(parts) > 1 and parts[-1] in ('polyMesh', 'constant'):
        parts.pop()
    unit = str(details.get('source_unit') or 'm')
    read = '' if unit == 'm' else f', read in {unit}'
    return f'Imported from {parts[-1]}{read}' if parts else 'Imported mesh'


def unclaimed_case_mesh(case_path):
    """The mesh a case holds that no run of ours claims, or ``None``.

    An imported case, or one meshed before any of this existed. It is a real
    result and has to be drawable, but it is labelled as what it is rather
    than attributed to a run that did not make it.
    """
    case = Path(case_path)
    if not (case / 'constant' / 'polyMesh').is_dir():
        return None
    return RunResultHandle(
        verdict=ACCEPTED, case_root=str(case),
        artifact_path=str(case / 'constant' / 'polyMesh'),
        fingerprint=fingerprint_of(case / 'constant' / 'polyMesh'),
        artifact_format=POLY_MESH, label='mesh already in this case')


def stage_result(case_path, label: str, *, finished_at: str = '',
                 finished: bool = True) -> RunResultHandle:
    """The mesh a snappyHexMesh stage left in the case, named by *label*.

    DP-7599. A stage writes the case's own mesh and no run record, so the
    line above the picture went on naming the last run: "no mesh for this
    run - the run was cancelled" over the mesh a stage had just finished.
    *finished* is False for the stage kept from a run that was stopped.
    """
    mesh = Path(case_path) / 'constant' / 'polyMesh'
    return RunResultHandle(
        engine='snappy', verdict=ACCEPTED if finished else CANDIDATE,
        case_root=str(case_path), artifact_path=str(mesh),
        fingerprint=fingerprint_of(mesh), artifact_format=POLY_MESH,
        label=label, finished_at=finished_at)


def kept_result(case_path, *, exclude_run: str = '',
                root_mesh_stale: bool = False):
    """DP-8591. The mesh the case still has after a run that made none, or
    ``None``: never one a check refused, which is no mesh of the case."""
    if root_mesh_stale and imported_result(case_path) is None:
        unclaimed = unclaimed_case_mesh(case_path)
        if unclaimed is not None:
            return unclaimed
    found = (accepted_result(case_path, exclude_run=exclude_run)
             or unfinished_result(case_path))
    if found is not None:
        return found
    # A finished run that wrote only Gmsh's own file (SU2, or no target).
    for handle in case_results(case_path):
        if (handle.run_id != exclude_run and handle.verdict == ACCEPTED
                and handle.drawable):
            if _replaced(case_path, handle):
                break
            return handle
    return unclaimed_case_mesh(case_path)


def result_on_open(case_path, *, root_mesh_stale=False):
    """What to draw when a case is opened, named by the run that made it.

    The published mesh when the case has one; otherwise the newest run that
    left a readable native artifact -- which is the whole of a native Gmsh
    case with no solver target, and the whole of a case whose last run was
    refused. ``None`` when the case holds neither, and *that* is when the
    viewport is right to be empty.

    DP-794. ``root_mesh_stale`` says the case's ``constant/polyMesh`` is no
    longer the mesh any run of ours wrote (its content fingerprint differs
    from the authored provenance). A run's publication record cannot tell
    that -- it is honoured whenever *a* polyMesh is there -- so such a mesh
    is drawn on its own account, and never swapped for a run's native file,
    which holds the old mesh.
    """
    imported = imported_result(case_path)
    if imported is not None:
        return imported
    if root_mesh_stale:
        unclaimed = unclaimed_case_mesh(case_path)
        if unclaimed is not None:
            return unclaimed
    unfinished = unfinished_result(case_path)
    if unfinished is not None and unfinished.drawable:
        return unfinished
    accepted = accepted_result(case_path)
    if accepted is not None and accepted.drawable:
        return accepted
    for handle in case_results(case_path):
        if handle.drawable:
            if _replaced(case_path, handle):
                break
            return handle
    return unclaimed_case_mesh(case_path)
