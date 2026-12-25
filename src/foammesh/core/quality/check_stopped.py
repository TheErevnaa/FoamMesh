"""What a checkMesh that did not end well says about the mesh (DP-8911).

MEASURED: checkMesh ended with ``FOAM FATAL ERROR: Symmetry plane 'sym' is not
planar``. No report was filed, so the verdict of the Gmsh element limits, or
an older report, stood for the mesh: Good, ready to use.

checkMesh opens the mesh first, then reads its own settings, then checks. An
error while the mesh is opened is the mesh's: a solver opens it the same way.
Any other end leaves the mesh not checked, and says why.
"""
from __future__ import annotations

import re

#: How the finding of a mesh that does not open begins.
CANNOT_OPEN = 'OpenFOAM cannot open this mesh: '
NO_VERDICT = 'checkMesh ended before it said whether the mesh is OK'

_OPENING = re.compile(r'^Create (?:poly)?mesh\b.*\bfor time\b', re.I | re.M)
#: What checkMesh prints once the mesh is open.
_OPENED = re.compile(
    r'^\s*(?:Enabling|Disabling|Reconstructing|Mesh stats|Time =)', re.M)
#: A folder up to the case, which is nobody's business in a message.
_CASE_FOLDER = re.compile(
    r'''[^\s"'(]*[/\\](?=(?:constant|system|processors?\d+)[/\\])''')
_FILE = re.compile(r'^file: (\S+)(?: (?:from|at) line (\d+))?')


def is_cannot_open(finding) -> bool:
    return str(finding or '').startswith(CANNOT_OPEN)


def read(result, log: str) -> None:
    """Put what ended *log* before a verdict on *result*."""
    from foammesh.core.run_result import crash_of, failure_cause

    fatal = None
    for fatal in re.finditer(r'FOAM FATAL (?:IO )?ERROR', log, re.I):
        pass
    if fatal is None:
        words = crash_of(log)[1]
        if words or log.strip():
            # No reason given, and no verdict either.
            result.stopped = f'checkMesh {words}' if words else NO_VERDICT
        return
    whole = _CASE_FOLDER.sub('', failure_cause(log)[0])
    cause = _in_one_line(whole)
    before = log[:fatal.start()]
    opening = None
    for opening in _OPENING.finditer(before):
        pass
    if (opening is None or _OPENED.search(before, opening.end())
            or 'system/' in whole):
        result.stopped = f'checkMesh stopped with an OpenFOAM error: {cause}'
        return
    result.stopped = CANNOT_OPEN + cause
    result.incomplete = False
    result.mesh_ok = False
    result.blocking_findings.append(result.stopped)


def settle(result, why: str) -> None:
    """The program that made *result* did not end well, because of *why*.

    A mesh that was found unusable stays so. Nothing else it had printed is a
    verdict.
    """
    if not result.incomplete and result.runnable is False:
        return
    result.incomplete, result.severity = True, 'incomplete'
    result.mesh_ok = result.runnable = None
    if result.stopped in ('', NO_VERDICT):
        why = _CASE_FOLDER.sub('', ' '.join(str(why or '').split()))
        result.stopped = 'checkMesh did not finish' + (
            f': {why.rstrip(".")}' if why else '')
    from .checkmesh_parser import _verdict

    result.verdict = _verdict(result)


def settle_job(result, job) -> None:
    """:func:`settle`, from the job of a checkMesh that is not DONE."""
    settle(result, why_of(job))


def why_of(job) -> str:
    """Why *job* did not end well, as far as the job itself knows."""
    from foammesh.core.run_result import outside_failure

    status = str(getattr(job.status, 'value', job.status))
    decoded = getattr(job, 'exit', None) or {}
    if status != 'timed_out':
        known = outside_failure({
            'exit': decoded, 'error': job.error,
            'error_category': getattr(job.error_category, 'value',
                                      job.error_category)})
        if known or decoded.get('kind') not in (None, '', 'ok', 'exit'):
            return known or str(decoded.get('reason') or job.error or '')
    return str(job.error or '')


def log_of(job) -> str:
    """The whole log of *job*, also where its output was cut."""
    output = str(getattr(job, 'output', '') or '')
    path = getattr(job, 'log_path', None)
    if path and (not output or getattr(job, 'output_truncated', False)):
        try:
            with open(path, encoding='utf-8', errors='replace') as stream:
                return stream.read()
        except OSError:
            pass
    return output


def _in_one_line(cause: str) -> str:
    """OpenFOAM's own error line, with the file it was reading."""
    lines = [line.strip() for line in cause.splitlines() if line.strip()]
    said = lines[0].rstrip('.:') if lines else 'no reason given'
    for line in lines[1:]:
        found = _FILE.match(line)
        if found and found.group(1) not in said:
            where = found.group(1).rstrip('.')
            at = found.group(2)
            said += f' ({where}' + (f', line {at})' if at and at != '0'
                                    else ')')
    return said


__all__ = ['CANNOT_OPEN', 'is_cannot_open', 'log_of', 'read', 'settle',
           'settle_job', 'why_of']
