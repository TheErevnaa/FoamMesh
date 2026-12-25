"""Find an OpenFOAM 13 + Gmsh runtime among the WSL distributions on this host.

A user who already has WSL with OpenFOAM 13 and Gmsh should not have to know
that FoamMesh expected a distribution called ``OpenFOAM13Runtime`` and a user
called ``foamuser``. This looks for them instead.

The order is the one the product ships with. The configured distribution and
user are tried first (out of the box, ``OpenFOAM13Runtime`` as ``foamuser``).
Every other distribution is then tried as ``foamuser`` first, and as its own
default user after that. The first one that has both an OpenFOAM 13 bashrc and
an importable ``gmsh`` wins; failing that, the first one with OpenFOAM 13 alone.

Plan 56: a distribution that carries another program's marker file
(``/etc/erevnaa-runtime.json``) is prepared for this, so it is tried before all
of them, as the user the marker names. It must still pass the same probe.

Nothing here is started on the GUI thread: each probe starts a distribution,
which can take 20 s when WSL is cold.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import subprocess
import shlex
from typing import Callable, Iterable, Sequence

from foammesh.core import solver_environment
from foammesh.core.jobs.wsl_wrapper import HWLOC_WITHOUT_PCI

PREFERRED_USER = 'foamuser'

#: Where OpenFOAM Foundation 13 puts its bashrc: the Ubuntu package, then a
#: source build in the user's home.
BASHRC_CANDIDATES = (
    '/opt/openfoam13/etc/bashrc',
    '$HOME/OpenFOAM/OpenFOAM-13/etc/bashrc',
)

#: Distributions that are WSL plumbing, not places a user installs OpenFOAM.
_IGNORED_PREFIXES = ('docker-desktop', 'rancher-desktop', 'podman-machine')

#: Where the size-field tool is looked for, in order: the copy FoamMesh puts in
#: the distribution user's home (``core/sizing/tool_setup.py``), then a
#: developer's own build.
SIZEFIELD_USER_BINARY = '$HOME/.local/share/foammesh/sizefield/foammesh-sizefield'
SIZEFIELD_BINARY = '/opt/foammesh/bin/foammesh-sizefield'
SIZEFIELD_CANDIDATES = (SIZEFIELD_USER_BINARY, SIZEFIELD_BINARY)

_PROBE_SCRIPT = (
    'echo "user=$(id -un)"; echo "home=$HOME"; '
    'for f in ' + ' '.join(f'"{path}"' for path in BASHRC_CANDIDATES) + '; do '
    '[ -f "$f" ] && { echo "bashrc=$f"; break; }; done; '
    'python3 -c "import gmsh; print(\'gmsh=\' + str(getattr(gmsh, \'__version__\', '
    'None) or gmsh.GMSH_API_VERSION))" 2>/dev/null; '
    # Plan 41 GN25e: the automatic size-field tool, first copy that starts.
    # DP-1442: an isolated MPI singleton (no orted) under a watchdog.
    'export OMPI_MCA_ess_singleton_isolated=1 OMPI_MCA_btl=self '
    'OMPI_MCA_plm=isolated; ' + HWLOC_WITHOUT_PCI + '; '      # DP-8417
    'for p in ' + ' '.join(f'"{path}"' for path in SIZEFIELD_CANDIDATES)
    + '; do [ -x "$p" ] || continue; '
    'v=$(timeout -k 5 30 "$p" --version 2>/dev/null | head -n 1); '
    '[ -n "$v" ] && { echo "sizefield=$v"; echo "sizefield_path=$p"; break; }; '
    'done; '
    '[ -r ' + solver_environment.MARKER_PATH + ' ] && '
    'echo "marker=$(head -c 4096 ' + solver_environment.MARKER_PATH
    + ' | tr -d "\\r\\n")"; true'
)

Runner = Callable[[Sequence[str], float], 'tuple[int, bytes]']


@dataclass(frozen=True)
class DetectedRuntime:
    distribution: str
    user: str
    bashrc: str = ''
    gmsh_version: str = ''
    #: First line of ``foammesh-sizefield --version``; empty when it is missing
    #: or does not start (for example libp4est/libsc absent).
    sizefield_version: str = ''
    #: Where that copy is (``sizefield_version`` came from running it).
    sizefield_path: str = ''
    #: Plan 56. The program whose marker file the distribution carries.
    owner: str = ''

    @property
    def has_openfoam(self) -> bool:
        return bool(self.bashrc)

    @property
    def has_gmsh(self) -> bool:
        return bool(self.gmsh_version)

    @property
    def has_sizefield(self) -> bool:
        return bool(self.sizefield_version)

    def describe(self) -> str:
        parts = ['OpenFOAM 13' if self.has_openfoam else 'no OpenFOAM 13',
                 f'Gmsh {self.gmsh_version}' if self.has_gmsh else 'no Gmsh',
                 self.sizefield_version if self.has_sizefield
                 else 'no size-field tool']
        text = f'{self.distribution} as {self.user}: ' + ', '.join(parts)
        if self.owner:
            text += f' (looked after by {self.owner})'
        return text


def _run(argv: Sequence[str], timeout: float) -> tuple[int, bytes]:
    environment = dict(os.environ, WSL_UTF8='1')
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    # Plan 50 IP22 (DP-6404): the reads after a timeout's kill are bounded,
    # so a WSL relay holding the pipes cannot hold the worker.
    from foammesh.support.wsl_executor import run_bounded
    try:
        completed = run_bounded(argv, timeout=timeout, env=environment,
                                creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return -1, b''
    return completed.returncode, completed.stdout


def _text(output: bytes) -> str:
    # wsl.exe answers in UTF-16 unless WSL_UTF8 is honoured; a NUL between
    # every character is the sign.
    if b'\x00' in output:
        try:
            return output.decode('utf-16-le')
        except UnicodeDecodeError:
            return output.replace(b'\x00', b'').decode('utf-8', 'replace')
    return output.decode('utf-8', 'replace')


def list_distributions(*, wsl: str = 'wsl.exe', runner: Runner = _run,
                       timeout: float = 30.0) -> list[str]:
    code, output = runner((wsl, '--list', '--quiet'), timeout)
    if code != 0:
        return []
    names = []
    for line in _text(output).splitlines():
        name = line.strip().lstrip('﻿').strip()
        if name and not name.lower().startswith(_IGNORED_PREFIXES):
            names.append(name)
    return names


def read_marker(distribution: str, *, wsl: str = 'wsl.exe',
                runner: Runner = _run, timeout: float = 60.0
                ) -> 'solver_environment.Marker | None':
    """Plan 56. The marker file of *distribution*, or None. Reads only."""
    code, output = runner(
        (wsl, '--distribution', distribution, '--exec', 'head', '-c', '4096',
         solver_environment.MARKER_PATH), timeout)
    marker = solver_environment.parse_marker(_text(output)) if code == 0 \
        else None
    solver_environment.note_marker(distribution, marker)
    return marker


def probe(distribution: str, user: str | None, *, wsl: str = 'wsl.exe',
          runner: Runner = _run, timeout: float = 60.0, bashrc: str = ''
          ) -> DetectedRuntime | None:
    """What *distribution* has when entered as *user* (its default if None).

    *bashrc* is looked for before the usual places."""
    argv = [wsl, '--distribution', distribution]
    if user:
        argv += ['--user', user]
    script = _PROBE_SCRIPT
    if bashrc:
        named = shlex.quote(bashrc)
        script = f'[ -f {named} ] && echo bashrc={named}; ' + script
    argv += ['--exec', 'bash', '-c', script]
    code, output = runner(tuple(argv), timeout)
    values = {}
    for line in _text(output).splitlines():
        key, separator, value = line.strip().partition('=')
        if separator and key not in values:
            values[key] = value.strip()
    if code != 0 or not values.get('user'):
        return None   # no such user, or the distribution would not start
    bashrc = values.get('bashrc', '')
    home = values.get('home', '')
    if bashrc.startswith('$HOME') and home:
        bashrc = home + bashrc[len('$HOME'):]
    owner = solver_environment.note_marker(distribution, values.get('marker'))
    return DetectedRuntime(distribution, values['user'], bashrc,
                           values.get('gmsh', ''), values.get('sizefield', ''),
                           values.get('sizefield_path', ''), owner)


def sizefield_refusal(runtime: DetectedRuntime | None) -> str:
    """Why the automatic size field cannot run on *runtime*, or '' if it can.

    The text says what was measured (the probe of ``--version``), not a guess.
    """
    if runtime is None:
        return ('The automatic size field needs the WSL runtime, and none was '
                'found on this host.')
    if runtime.has_sizefield:
        return ''
    return (f'The automatic size field is unavailable: running '
            f'{SIZEFIELD_USER_BINARY} --version (and {SIZEFIELD_BINARY}) in '
            f'{runtime.distribution} as {runtime.user} printed nothing, so '
            f'the tool is not there or does not start. '
            + (solver_environment.change_refusal(runtime.distribution)
               or 'Use "Set up automatic sizing" on the Automatic sizing card '
                  'to copy it from FoamMesh.'))


def candidates(configured_distribution: str, configured_user: str,
               distributions: Iterable[str]) -> list[tuple[str, str | None]]:
    """The (distribution, user) pairs to try, in order; None = default user."""
    order: list[tuple[str, str | None]] = []

    def add(pair):
        if pair[0] and pair not in order:
            order.append(pair)

    add((configured_distribution, configured_user or PREFERRED_USER))
    listed = list(distributions)
    # The configured distribution keeps its place at the head of the list.
    if configured_distribution in listed:
        listed.remove(configured_distribution)
        listed.insert(0, configured_distribution)
    for distribution in listed:
        add((distribution, PREFERRED_USER))
        add((distribution, None))
    return order


def detect(configured_distribution: str = 'OpenFOAM13Runtime',
           configured_user: str = PREFERRED_USER, *, wsl: str = 'wsl.exe',
           runner: Runner = _run, timeout: float = 60.0
           ) -> DetectedRuntime | None:
    """The best OpenFOAM 13 runtime on this host, or None if there is none."""
    if os.name != 'nt' and runner is _run:
        return None
    distributions = list_distributions(wsl=wsl, runner=runner)
    if not distributions:
        return None
    # Plan 56. With one distribution there is nothing to prefer, and its own
    # probe reads the marker.
    marked = set()

    def to_try():
        # One machine at a time: reading a marker starts a stopped machine,
        # so the search ends at the first marked one that passes.
        for distribution in distributions if len(distributions) > 1 else ():
            marker = read_marker(distribution, wsl=wsl, runner=runner,
                                 timeout=timeout)
            if marker is not None:
                marked.add(distribution)
                yield (distribution, marker.user or PREFERRED_USER,
                       marker.bashrc)
                yield distribution, None, marker.bashrc
        for distribution, user in candidates(
                configured_distribution, configured_user, distributions):
            if distribution not in marked:
                yield distribution, user, ''

    fallback = None
    for distribution, user, bashrc in to_try():
        if distribution not in distributions:
            continue
        found = probe(distribution, user, wsl=wsl, runner=runner,
                      timeout=timeout, bashrc=bashrc)
        if found is None or not found.has_openfoam:
            continue
        if found.has_gmsh:
            return found
        if fallback is None:
            fallback = found
    return fallback
