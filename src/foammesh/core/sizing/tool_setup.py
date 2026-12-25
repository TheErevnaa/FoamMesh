"""Put ``foammesh-sizefield`` into the user's OpenFOAM 13 WSL distribution.

Plan 41 GN25e (rework). The tool is a small self-contained Linux binary shipped
with FoamMesh (``src/resources/sizefield/linux-x86_64``; p4est and libsc are
linked into it). It is not part of a distribution image and nothing is
downloaded: on the user's say-so (the "Set up automatic sizing" action) the
app copies the shipped file into the distribution it already uses for
OpenFOAM, under the user's home (no root, no sudo):

    ``$HOME/.local/share/foammesh/sizefield/foammesh-sizefield``

The copy is checked by SHA-256 and by running ``--version``. A copy that is
not the shipped one (an older FoamMesh) is refused as stale until the action
copies it again. ``/opt/foammesh/bin/foammesh-sizefield`` (a developer's own
build) is looked at second, so a machine that already has it keeps working.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

from foammesh.core import solver_environment
from foammesh.core.jobs.wsl_wrapper import HWLOC_WITHOUT_PCI
from foammesh.core.openfoam_runtime.detect import _run, _text

#: The tool as the app ships it, relative to ``src/resources``.
BUNDLE_RELATIVE = 'sizefield/linux-x86_64/foammesh-sizefield'
TOOL_NAME = 'foammesh-sizefield'
TOOL_MAJOR = 1
VERSION_PREFIX = f'{TOOL_NAME} {TOOL_MAJOR}.'

#: Under the distribution user's home (no root needed).
USER_DIRECTORY = '.local/share/foammesh/sizefield'
USER_PATH = f'$HOME/{USER_DIRECTORY}/{TOOL_NAME}'
#: A developer's own build; looked at after the user copy.
LEGACY_PATH = f'/opt/foammesh/bin/{TOOL_NAME}'
RECORD_NAME = 'installed.json'

#: The refusal text. The card shows the action when it sees this one.
SETUP_ACTION = 'Set up automatic sizing'
_NOT_THERE = (
    'Automatic sizing needs the size-field tool in the OpenFOAM 13 runtime, '
    'and it is not there yet. ')
MISSING_TOOL = (
    _NOT_THERE + 'Use "' + SETUP_ACTION + '" to copy it from '
    'FoamMesh (about 1 MB, into your home folder in the runtime; nothing is '
    'downloaded and nothing needs administrator rights).')

#: DP-1442. The tool is single-process but p4est/libsc call ``MPI_Init``. Run as
#: a bare singleton, OpenMPI 4.x starts ``orted`` helper processes that were seen
#: spinning at 100 % CPU and wedging the distribution. An *isolated* singleton
#: starts none (``ess_singleton_isolated``), and the shared-memory/network
#: transports are not needed for one rank (``btl=self``).
#:
#: DP-8417. ``MPI_Init`` has hwloc look at the machine, and that opens the X
#: displays (DP-7562). MEASURED with a display that does not answer: all runs
#: stood in ``connect`` at 0 s of processor time, with a session folder of
#: their own too; without the graphics components each took 0.3 s.
SINGLETON_ENV = (
    'export OMPI_MCA_ess_singleton_isolated=1 OMPI_MCA_btl=self '
    'OMPI_MCA_plm=isolated OMPI_MCA_rmaps_base_oversubscribe=1; '
    + HWLOC_WITHOUT_PCI + '; ')
#: DP-8900. A run has the Stage time limit, which the app keeps; the watchdog
#: ends a tool the app could not, this many seconds later. 0 is no limit.
RUN_TIMEOUT_SECONDS = 0
AFTER_THE_LIMIT_SECONDS = 30
#: The grace before SIGKILL. ``timeout`` makes the tool a process-group leader
#: and signals the whole group, so a helper it started cannot outlive it.
VERSION_TIMEOUT_SECONDS = 30
KILL_GRACE_SECONDS = 5
WATCHDOG = f'timeout -k {KILL_GRACE_SECONDS} '

#: ``bash -c`` script: the first copy that starts. ``$@`` are the tool's own
#: arguments. Used by ``field_runner.build_argv``.
RUN_SCRIPT = (
    SINGLETON_ENV
    + f'for p in "{USER_PATH}" "{LEGACY_PATH}"; do '
    f'[ -x "$p" ] && exec {WATCHDOG}"${{FOAMMESH_SIZEFIELD_TIMEOUT:-{RUN_TIMEOUT_SECONDS}}}" "$p" "$@"; done; '
    f'echo "{TOOL_NAME}: not found" >&2; exit 127')


def run_script(limit: float | None = None) -> str:
    """:data:`RUN_SCRIPT` for a run of at most *limit* seconds; ``None`` or
    0 is no limit. In the script: Windows' environment stays in Windows."""
    if not limit or limit <= 0:
        return RUN_SCRIPT
    return ('FOAMMESH_SIZEFIELD_TIMEOUT='
            f'{math.ceil(limit) + AFTER_THE_LIMIT_SECONDS}; {RUN_SCRIPT}')


#: ``--version`` under the same environment and a short watchdog.
VERSION_COMMAND = f'{WATCHDOG}{VERSION_TIMEOUT_SECONDS} "$p" --version 2>/dev/null'

_STATUS_SCRIPT = (
    SINGLETON_ENV
    + '[ -r ' + solver_environment.MARKER_PATH + ' ] && '
    'echo "marker=$(head -c 4096 ' + solver_environment.MARKER_PATH
    + ' | tr -d "\\r\\n")"; '
    + 'for tag in user legacy; do '
    f'if [ "$tag" = user ]; then p="{USER_PATH}"; else p="{LEGACY_PATH}"; fi; '
    'if [ -f "$p" ]; then '
    'echo "$tag.path=$p"; '
    'echo "$tag.sha=$(sha256sum "$p" | cut -d" " -f1)"; '
    'echo "$tag.version=$(' + VERSION_COMMAND + ' | head -n 1)"; fi; done; '
    'echo "user.name=$(id -un)"; true')

#: ``$1`` is the shipped file as the distribution sees it.
_COPY_SCRIPT = (
    # DP-7109. ``2>&1`` after the script caught only its last command, so a
    # failing ``cp`` or ``mkdir`` under ``set -e`` left the card with "exit
    # code 1" and nothing else (lane Z3, ERE-5). Every line's error is kept.
    'exec 2>&1; '
    + SINGLETON_ENV
    + 'set -e; umask 022; '
    f'D="$HOME/{USER_DIRECTORY}"; mkdir -p "$D"; '
    f'cp -f "$1" "$D/{TOOL_NAME}.new"; chmod 755 "$D/{TOOL_NAME}.new"; '
    f'mv -f "$D/{TOOL_NAME}.new" "$D/{TOOL_NAME}"; '
    f'printf \'{{"sha256": "%s", "version": "%s", "path": "%s"}}\\n\' '
    f'"$(sha256sum "$D/{TOOL_NAME}" | cut -d" " -f1)" '
    f'"$({WATCHDOG}{VERSION_TIMEOUT_SECONDS} "$D/{TOOL_NAME}" --version | head -n 1)" "$D/{TOOL_NAME}" '
    f'> "$D/{RECORD_NAME}"; '
    f'echo "done=$D/{TOOL_NAME}"')


class ToolSetupError(RuntimeError):
    pass


class LookedAfterError(ToolSetupError):
    """Plan 56. Another program looks after the machine."""


def missing_text(distribution: str | None = None) -> str:
    """:data:`MISSING_TOOL`, or who to ask when another program looks after
    the machine (the one in use when none is named)."""
    owner = (solver_environment.current_keeper() if distribution is None
             else solver_environment.keeper(distribution))
    return (_NOT_THERE + solver_environment.missing_text(owner) if owner
            else MISSING_TOOL)


def _copy_again(distribution: str) -> str:
    return (solver_environment.change_refusal(distribution)
            or 'Use "' + SETUP_ACTION + '" to copy it again.')


def _refuse_looked_after(profile) -> None:
    refusal = solver_environment.change_refusal(
        str(getattr(profile, 'distribution', '') or ''))
    if refusal:
        raise LookedAfterError(refusal)


def bundle_path() -> Path:
    from resources import resource
    return resource.file(BUNDLE_RELATIVE)


def file_sha256(path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def bundle_sha256(path=None) -> str:
    return file_sha256(path or bundle_path())


def _wsl(profile, script: str, *arguments: str) -> tuple:
    return (*profile._wsl_prefix(), 'bash', '-c', script, '_', *arguments)


def _values(output: bytes) -> dict:
    found = {}
    for line in _text(output).splitlines():
        key, separator, value = line.strip().partition('=')
        if separator:
            found.setdefault(key, value.strip())
    return found


def _usable(version: str) -> bool:
    return version.startswith(VERSION_PREFIX)


def status(profile, *, runner=_run, timeout: float = 60.0,
           expected_sha: str | None = None) -> dict:
    """Where the tool is in *profile*'s distribution, and whether it is usable.

    ``state``: ``ok`` (a usable copy: the shipped one, or the developer's),
    ``stale`` (the user copy is not the shipped file), ``broken`` (a copy is
    there and does not start), ``missing``, or ``unreachable`` (the
    distribution would not answer).
    """
    expected = expected_sha if expected_sha is not None else bundle_sha256()
    code, output = runner(_wsl(profile, _STATUS_SCRIPT), timeout)
    values = _values(output)
    distribution = str(getattr(profile, 'distribution', '') or '')
    if code == 0 and values.get('user.name'):
        solver_environment.note_marker(distribution, values.get('marker'))
    result = {'distribution': distribution,
              'user': values.get('user.name', ''), 'bundle_sha256': expected,
              'path': '', 'version': '', 'sha256': '', 'source': '',
              'state': 'missing', 'message': missing_text(distribution),
              'looked_after_by': solver_environment.keeper(distribution)}
    if code != 0 or not values.get('user.name'):
        result.update(state='unreachable', message=(
            'The OpenFOAM 13 runtime did not answer, so the size-field tool '
            'could not be looked for.'))
        return result
    user_version = values.get('user.version', '')
    if 'user.path' in values:
        result.update(path=values['user.path'], sha256=values.get('user.sha', ''),
                      version=user_version, source='user')
        if _usable(user_version) and result['sha256'] == expected:
            result.update(state='ok', message='')
            return result
    legacy_version = values.get('legacy.version', '')
    if 'legacy.path' in values and _usable(legacy_version):
        result.update(path=values['legacy.path'], sha256=values.get('legacy.sha', ''),
                      version=legacy_version, source='legacy', state='ok',
                      message='')
        return result
    if 'user.path' in values:
        if _usable(user_version):
            result.update(state='stale', message=(
                'The size-field tool in the runtime is not the one this '
                'FoamMesh ships. ' + _copy_again(distribution)))
        else:
            result.update(state='broken', message=(
                f'The size-field tool at {values["user.path"]} does not start '
                f'in {result["distribution"]}. '
                + _copy_again(distribution)))
    return result


def set_up(profile, *, runner=_run, timeout: float = 120.0,
           bundle=None) -> dict:
    """Copy the shipped tool into the runtime and check it; never silent.

    Returns the new ``status``; raises :class:`ToolSetupError` with the
    measured reason when the copy or the check fails. Nothing is installed
    and nothing is downloaded: it is one ``cp`` of a file FoamMesh ships.
    """
    _refuse_looked_after(profile)
    source = Path(bundle) if bundle is not None else bundle_path()
    if not source.is_file():
        raise ToolSetupError(
            f'This FoamMesh does not contain the size-field tool ({source}).')
    expected = file_sha256(source)
    before = status(profile, runner=runner, timeout=timeout,
                    expected_sha=expected)
    if before['state'] == 'unreachable':
        raise ToolSetupError(before['message'])
    if before['state'] == 'ok' and before['source'] == 'user':
        return before
    _refuse_looked_after(profile)       # the status read its marker
    code, output = runner(_wsl(profile, _COPY_SCRIPT,
                               profile.translate_host_path(source)), timeout)
    if code != 0 or 'done=' not in _text(output):
        raise ToolSetupError(
            'Copying the size-field tool into the runtime failed: '
            + (_text(output).strip()[-400:] or f'exit code {code}')
            + f' (copying {profile.translate_host_path(source)})')
    after = status(profile, runner=runner, timeout=timeout,
                   expected_sha=expected)
    if after['state'] != 'ok' or after['source'] != 'user':
        raise ToolSetupError(
            'The copied size-field tool did not pass its check: '
            + (after['message'] or f'it printed {after["version"]!r}'))
    after['copied'] = True
    return after


def record(status_payload: dict) -> str:
    """The one line the card shows after a successful set-up."""
    return (f'{status_payload["version"]} is in '
            f'{status_payload["distribution"]} at {status_payload["path"]}.')

