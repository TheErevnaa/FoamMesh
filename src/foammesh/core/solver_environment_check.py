"""Look at a solver environment without using or storing it (Plan 56).

Preferences > Validate and ``application.solver_environment.validate`` ask the
same question: are the OpenFOAM utilities and Gmsh there, in the machine these
values name? Both answer from :func:`validate`. It starts WSL, so it runs off
the GUI thread (``support/wsl_executor.run_wsl``).
"""
from __future__ import annotations

from typing import Mapping

from foammesh.core import solver_environment

_OPENFOAM = 'OpenFOAM 13'


def _known_machines() -> 'list[str] | None':
    """The installed WSL machines (this starts none), or None: not known."""
    from foammesh.core.openfoam_runtime import detect
    return detect.list_distributions() or None


def _openfoam(in_use) -> dict:
    from foammesh.core.shell.capabilities import (
        OPENFOAM_UTILITIES, CapabilityRegistry)
    registry = CapabilityRegistry(
        profiles=(solver_environment.openfoam_profile(in_use),))
    health = registry.runtime_diagnostics()['profiles'][0]
    found = {name: path for name, path in health['utilities'].items() if path}
    # A runtime that could not be asked says nothing about its utilities.
    missing = (sorted(set(OPENFOAM_UTILITIES) - set(found))
               if health['version'] and not health['transient'] else [])
    return {'available': health['available'], 'version': health['version'],
            'bashrc': in_use.bashrc if in_use.sources_bashrc else '',
            'missing': missing, 'reason': health['reason'],
            'utilities': found}


def _gmsh(in_use) -> dict:
    from foammesh.core.gmsh.runtime import GmshRuntimeProbe
    profile = solver_environment.gmsh_profile(in_use)
    report = GmshRuntimeProbe().look_once(profile)
    return {'available': report.available, 'version': report.version,
            'minimum_version': profile.minimum_version,
            'python': profile.python, 'category': report.category.value,
            'reason': report.reason}


def _problem(tool: str, in_use, reason: str) -> dict:
    """One sentence a person can act on: what is missing, where and why."""
    where = in_use.place()
    reason = ' '.join(str(reason or '').replace('\x00', '').split())
    text = (f'{tool} missing in {where}.' if in_use.kind == 'wsl'
            else f'{tool} missing on {where}.')
    if reason:
        text += f' {reason[0].upper()}{reason[1:]}'
        if text[-1] not in '.!?':
            text += '.'
    remedy = solver_environment.change_refusal(in_use.distribution)
    if remedy and remedy not in text:
        text += f' {remedy}'
    return {'tool': tool, 'text': text}


def validate(given: Mapping | None = None, settings=None) -> dict:
    """What *given* (put over the current values) would find. Stores nothing.

    Raises :class:`solver_environment.Refused` for a value that cannot be
    used at all.
    """
    _clean, after, refusals = solver_environment.check_change(
        given or {}, settings)
    if refusals:
        raise solver_environment.Refused(refusals)
    in_use = solver_environment.resolve(after)
    machines = _known_machines() if in_use.kind == 'wsl' else None
    if machines is not None and in_use.distribution.lower() not in {
            name.lower() for name in machines}:
        reason = (f'There is no WSL machine named {in_use.distribution}. '
                  f'Installed: {", ".join(machines)}.')
        openfoam = {'available': False, 'version': '',
                    'bashrc': in_use.bashrc, 'missing': [],
                    'reason': reason, 'utilities': {}}
        profile = solver_environment.gmsh_profile(in_use)
        gmsh = {'available': False, 'version': '',
                'minimum_version': profile.minimum_version,
                'python': profile.python, 'category': 'distro_missing',
                'reason': reason}
        problems = [{'tool': 'WSL', 'text': reason}]
    else:
        openfoam = _openfoam(in_use)
        gmsh = _gmsh(in_use)
        problems = []
        if not openfoam['available']:
            problems.append(_problem(_OPENFOAM, in_use, openfoam['reason']))
        if not gmsh['available']:
            problems.append(_problem('Gmsh', in_use, gmsh['reason']))
    return {
        'ok': bool(openfoam['available'] and gmsh['available']),
        'values': after,
        'in_use': in_use.to_dict(),
        'managed_by': solver_environment.managed_by(),
        'looked_after_by': solver_environment.keeper(in_use.distribution),
        'openfoam': openfoam,
        'gmsh': gmsh,
        'problems': problems,
    }


def describe(found: Mapping) -> str:
    """The answer of :func:`validate` as Preferences shows it."""
    if found['ok']:
        openfoam, gmsh = found['openfoam'], found['gmsh']
        in_use = found['in_use']
        where = ('this machine' if in_use['kind'] == 'native' else
                 f'{in_use["distribution"]} as {in_use["user"]}')
        return (f'{where}: OpenFOAM {openfoam["version"]} with its '
                f'{len(openfoam["utilities"])} utilities, '
                f'Gmsh {gmsh["version"]}. Ready.')
    return '\n'.join(item['text'] for item in found['problems'])


async def find_and_store(settings) -> bool:
    """Look through WSL for the machine ``auto`` uses, and remember it.

    For a process with no window; the window has its own start-up search
    (``App.detectOpenFoamRuntime``), which stores the same three keys.
    """
    if not solver_environment.may_search(settings):
        return False
    from foammesh.core.openfoam_runtime.detect import detect
    from foammesh.support import wsl_executor
    found = await wsl_executor.run_wsl(
        detect, solver_environment.DEFAULT_DISTRO,
        solver_environment.DEFAULT_USER)
    if found is None:
        return False
    settings.updateSolverEnvironment({
        'wsl_distro': found.distribution, 'wsl_user': found.user,
        'bashrc': found.bashrc})
    return True
