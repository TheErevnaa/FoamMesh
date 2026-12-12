"""Where FoamMesh finds OpenFOAM and Gmsh, and how many cores Auto may take.

Plan 56. One application setting, the same key names as FoamFlow's. It belongs
to this machine, never to a case. There are three ways to set it: Settings >
Preferences, the ``application.solver_environment.*`` operations, and the
``FOAMMESH_*`` variables below, which are read once when FoamMesh starts.

Order of precedence, strongest first: a change made for this session only, a
variable, the stored setting, the platform's default. A variable and a session
change are never written to the stored settings.

When ``FOAMMESH_ENVIRONMENT_MANAGED_BY`` names the program that looks after the
environment, or the WSL machine carries that program's marker file, FoamMesh
uses the machine and never changes it (:func:`change_refusal`).

No Qt, and nothing here starts WSL.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import PurePosixPath
import threading
from typing import Mapping

logger = logging.getLogger(__name__)

KEYS = ('exec_mode', 'wsl_mode', 'wsl_distro', 'wsl_user', 'bashrc', 'gmsh',
        'max_cores')
EXEC_MODES = ('wsl', 'native')
WSL_MODES = ('auto', 'existing')

#: What each key reads at start.
VARIABLES = {
    'exec_mode': 'FOAMMESH_EXEC_MODE',
    'wsl_distro': 'FOAMMESH_WSL_DISTRO',
    'wsl_user': 'FOAMMESH_WSL_USER',
    'bashrc': 'FOAMMESH_OPENFOAM_BASHRC',
    'max_cores': 'FOAMMESH_MAX_CORES',
}
MANAGED_BY_VARIABLE = 'FOAMMESH_ENVIRONMENT_MANAGED_BY'

DEFAULT_DISTRO = 'OpenFOAM13Runtime'
DEFAULT_USER = 'foamuser'
DEFAULT_BASHRC = '/opt/openfoam13/etc/bashrc'
DEFAULT_PYTHON = 'python3'

#: The file a program that looks after a WSL machine leaves in it.
MARKER_PATH = '/etc/erevnaa-runtime.json'

#: Why a value was refused (FoamFlow's three codes, then the two FoamMesh
#: needs for a value of the right type that cannot be used).
UNKNOWN_FIELD = 'unknown_field'
NOT_A_CHOICE = 'not_a_choice'
WRONG_TYPE = 'wrong_type'
NOT_USABLE = 'not_usable'
CONFLICT = 'conflict'


@dataclass(frozen=True)
class Refusal:
    key: str
    code: str
    text: str

    def to_dict(self) -> dict:
        return {'key': self.key, 'code': self.code, 'text': self.text}


class Refused(ValueError):
    """A change that cannot be made; ``refusals`` says why, key by key."""

    def __init__(self, refusals):
        self.refusals = tuple(refusals)
        super().__init__(' '.join(item.text for item in self.refusals))


def default_exec_mode() -> str:
    return 'wsl' if os.name == 'nt' else 'native'


# --------------------------------------------------------------------------- #
# Checking one value
# --------------------------------------------------------------------------- #

def _plain_text(key: str, value) -> 'str | Refusal':
    if value is None:
        return ''
    if not isinstance(value, str):
        return Refusal(key, WRONG_TYPE, f'{key} is text.')
    text = value.strip()
    if any(ord(character) < 32 for character in text):
        return Refusal(key, NOT_USABLE,
                       f'{key} holds a character that cannot be used.')
    return text


def check_value(key: str, value) -> 'tuple[object, Refusal | None]':
    """``(clean value, None)`` or ``(None, why it is refused)``.

    Empty (``None`` or ``''``) clears a key: the default, or what is found.
    """
    if key not in KEYS:
        return None, Refusal(str(key), UNKNOWN_FIELD,
                             f'{key} is not part of the solver environment. '
                             f'The fields are: {", ".join(KEYS)}.')
    if key == 'max_cores':
        if value is None or value == '':
            return None, None
        if isinstance(value, bool) or not isinstance(value, int):
            return None, Refusal(key, WRONG_TYPE,
                                 'max_cores is a whole number, or empty.')
        if value < 1:
            return None, Refusal(key, NOT_USABLE,
                                 'max_cores is 1 or more, or empty.')
        return int(value), None
    text = _plain_text(key, value)
    if isinstance(text, Refusal):
        return None, text
    if key == 'exec_mode':
        text = text.lower()
        if not text:
            return '', None
        if text == 'container':
            return None, Refusal(key, NOT_A_CHOICE, (
                'FoamMesh does not run meshers in a container. Use WSL on '
                'Windows, or native on Linux.'))
        if text not in EXEC_MODES:
            return None, Refusal(key, NOT_A_CHOICE, (
                f'exec_mode is one of: {", ".join(EXEC_MODES)}.'))
        if text != default_exec_mode():
            return None, Refusal(key, NOT_A_CHOICE, (
                'On Windows FoamMesh runs OpenFOAM and Gmsh in WSL; native '
                'is for Linux.' if os.name == 'nt' else
                'WSL is for Windows; on Linux FoamMesh runs OpenFOAM and '
                'Gmsh natively.'))
        return text, None
    if key == 'wsl_mode':
        text = text.lower()
        if text and text not in WSL_MODES:
            return None, Refusal(key, NOT_A_CHOICE, (
                f'wsl_mode is one of: {", ".join(WSL_MODES)}.'))
        return text, None
    if key == 'bashrc' and text and not PurePosixPath(text).is_absolute():
        return None, Refusal(key, NOT_USABLE, (
            "bashrc is the full Linux path of OpenFOAM's etc/bashrc, such as "
            f'{DEFAULT_BASHRC}.'))
    if key == 'gmsh' and text:
        usable = (PurePosixPath(text).is_absolute() if '/' in text
                  else '\\' not in text and not any(
                      character.isspace() for character in text))
        if not usable:
            return None, Refusal(key, NOT_USABLE, (
                'gmsh is the Python that imports Gmsh: a command name such as '
                f'{DEFAULT_PYTHON}, or a full Linux path.'))
    return text, None


# --------------------------------------------------------------------------- #
# The session: what the variables said at start, and changes not stored
# --------------------------------------------------------------------------- #

@dataclass
class _Session:
    variables: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    managed_by: str = ''
    problems: tuple = ()
    #: WSL machine name -> the owner its marker names ('' = looked, none).
    markers: dict = field(default_factory=dict)


_session: _Session | None = None
_lock = threading.RLock()


def start(environment: Mapping[str, str] | None = None) -> None:
    """Read the variables. Called once by the first use; tests call it too."""
    global _session
    env = os.environ if environment is None else environment
    found = _Session()
    problems = []
    for key, name in VARIABLES.items():
        raw = str(env.get(name) or '').strip()
        if not raw:
            continue
        value: object = raw
        if key == 'max_cores':
            try:
                value = int(raw)
            except ValueError:
                value = raw
        value, refusal = check_value(key, value)
        if refusal is not None:
            text = f'{name}={raw} is ignored. {refusal.text}'
            problems.append(Refusal(key, refusal.code, text))
            logger.warning(text)
        else:
            found.variables[key] = value
    if 'wsl_distro' in found.variables:
        found.variables['wsl_mode'] = 'existing'
    host = ' '.join(str(env.get(MANAGED_BY_VARIABLE) or '').split())
    found.managed_by = ''.join(
        character for character in host if character.isprintable())[:80]
    found.problems = tuple(problems)
    with _lock:
        _session = found


def _now() -> _Session:
    with _lock:
        if _session is None:
            start()
        return _session


def managed_by() -> str:
    """The program that looks after the environment, or ''."""
    return _now().managed_by


def problems() -> tuple:
    return _now().problems


def change_session(values: Mapping) -> None:
    """Use these (checked) values until FoamMesh closes; never stored."""
    with _lock:
        _now().changes.update(values)


def set_by(key: str) -> str:
    """What fixed *key* for this session: the host, a variable, or ''.

    While a host looks after the environment everything that says where it is
    belongs to the host. The core limit stays the person's unless the host
    gave one.
    """
    session = _now()
    if session.managed_by and (key != 'max_cores' or key in session.variables):
        return session.managed_by
    if key in session.variables:
        name = VARIABLES.get(key) or VARIABLES['wsl_distro']
        return name
    return ''


def fixed_keys() -> dict:
    """``{key: who set it}`` for every key this session does not let go of."""
    return {key: set_by(key) for key in KEYS if set_by(key)}


# --------------------------------------------------------------------------- #
# The values
# --------------------------------------------------------------------------- #

def _settings(settings=None):
    if settings is not None:
        return settings
    from foammesh.settings.app_settings import appSettings
    return appSettings


def stored(settings=None) -> dict:
    """The stored keys that hold a value (an embedder's stub may have none)."""
    settings = _settings(settings)
    reader = getattr(settings, 'getSolverEnvironment', None)
    try:
        if callable(reader):
            found = dict(reader())
        else:
            runtime = settings.getOpenFoamRuntime()
            found = {key: runtime.get(key)
                     for key in ('wsl_distro', 'wsl_user', 'bashrc')}
    except Exception:                                       # noqa: BLE001
        return {}
    clean = {}
    for key, value in found.items():
        if key not in KEYS or value in (None, ''):
            continue
        value, refusal = check_value(key, value)
        # A value this build cannot use (a file from another system) is left
        # out, so the default answers instead of a run that cannot start.
        if refusal is None and value not in (None, ''):
            clean[key] = value
    return clean


def values(settings=None, held: Mapping | None = None) -> dict:
    """Every key as it counts now. Empty: the default, or what is found."""
    session = _now()
    held = dict(stored(settings) if held is None else held)
    given = {**session.variables, **session.changes}
    if ('wsl_distro' in given
            and given['wsl_distro'] != (held.get('wsl_distro')
                                        or DEFAULT_DISTRO)):
        # Another machine: its user and bashrc are not the stored one's.
        held.pop('wsl_user', None)
        held.pop('bashrc', None)
    merged = {**held, **given}
    result = {key: merged.get(key) or '' for key in KEYS}
    result['exec_mode'] = result['exec_mode'] or default_exec_mode()
    result['wsl_mode'] = result['wsl_mode'] or 'auto'
    result['max_cores'] = merged.get('max_cores') or None
    return result


def explicit(settings=None) -> bool:
    """Whether anybody set the new setting: a variable, a session change, or a
    stored key older versions do not have. Without one the command line keeps
    its own defaults, as before."""
    session = _now()
    if session.variables or session.changes:
        return True
    held = stored(settings)
    return any(key in held for key in ('exec_mode', 'wsl_mode', 'gmsh'))


@dataclass(frozen=True)
class InUse:
    """The environment a run starts in."""

    kind: str
    distribution: str
    user: str
    bashrc: str
    gmsh_python: str
    #: Native only: whether each OpenFOAM call sources ``bashrc`` first.
    sources_bashrc: bool = True

    def place(self) -> str:
        if self.kind == 'native':
            return 'this machine'
        return f'{self.distribution} as {self.user}'

    def to_dict(self) -> dict:
        return {'kind': self.kind, 'distribution': self.distribution,
                'user': self.user, 'bashrc': self.bashrc,
                'gmsh_python': self.gmsh_python}


def resolve(given: Mapping | None = None, settings=None) -> InUse:
    """The defaults put in: what *given* (else the current values) means."""
    given = values(settings) if given is None else given
    native = given.get('exec_mode') == 'native'
    return InUse(
        kind='native' if native else 'wsl',
        distribution='' if native else given.get('wsl_distro')
        or DEFAULT_DISTRO,
        user='' if native else given.get('wsl_user') or DEFAULT_USER,
        bashrc=given.get('bashrc') or DEFAULT_BASHRC,
        gmsh_python=given.get('gmsh') or DEFAULT_PYTHON,
        sources_bashrc=not native or bool(given.get('bashrc')))


def openfoam_profile(in_use: InUse, profile_id: str = ''):
    """The launch profile every OpenFOAM call goes through."""
    from foammesh.core.openfoam_runtime import OpenFoamLaunchProfile
    if in_use.kind == 'native':
        return OpenFoamLaunchProfile(
            'native-path-openfoam', 'native', bashrc=in_use.bashrc,
            source_native=in_use.sources_bashrc,
            expected_project='OpenFOAM', expected_version='13')
    return OpenFoamLaunchProfile(
        profile_id or 'wsl-ubuntu22-openfoam-13', 'wsl',
        distribution=in_use.distribution, user=in_use.user,
        bashrc=in_use.bashrc, expected_project='OpenFOAM',
        expected_version='13')


def gmsh_profile(in_use: InUse):
    """The launch profile Gmsh goes through, with the same overrides."""
    from foammesh.core.gmsh.launch_profiles import profile_for
    return profile_for(in_use.distribution, in_use.user, in_use.gmsh_python,
                       kind=in_use.kind)


# --------------------------------------------------------------------------- #
# A change asked for
# --------------------------------------------------------------------------- #

def check_change(given: Mapping, settings=None
                 ) -> 'tuple[dict, dict, list[Refusal]]':
    """``(clean, after, refusals)`` for the keys in *given*.

    *clean* holds the given keys (with ``wsl_mode: existing`` added when only
    a machine was named); *after* every key as it would be. A key that is not
    given keeps its value.
    """
    clean, refusals = {}, []
    for key, value in dict(given or {}).items():
        checked, refusal = check_value(key, value)
        if refusal is not None:
            refusals.append(refusal)
        else:
            clean[key] = checked
    if refusals:
        return clean, {}, refusals
    before = values(settings)
    if clean.get('wsl_distro') and 'wsl_mode' not in clean \
            and clean['wsl_distro'] != before['wsl_distro']:
        clean['wsl_mode'] = 'existing'
    if clean.get('wsl_distro') and clean['wsl_distro'] != before['wsl_distro']:
        # Another machine: its user and bashrc are not the old one's.
        clean.setdefault('wsl_user', '')
        clean.setdefault('bashrc', '')
    after = {**before, **clean}
    after['exec_mode'] = after['exec_mode'] or default_exec_mode()
    after['wsl_mode'] = after['wsl_mode'] or 'auto'
    if after['wsl_mode'] == 'existing' and not after['wsl_distro'] \
            and after['exec_mode'] == 'wsl':
        refusals.append(Refusal('wsl_distro', CONFLICT, (
            'wsl_mode existing needs wsl_distro: the name of the WSL machine '
            'to use.')))
    if clean.get('wsl_mode') == 'auto' and clean.get('wsl_distro') \
            and clean['wsl_distro'] != before['wsl_distro']:
        refusals.append(Refusal('wsl_distro', CONFLICT, (
            'In auto FoamMesh finds the WSL machine itself. Leave wsl_distro '
            'out, or use wsl_mode existing.')))
    if returns_to_auto(before, after) and managed_by():
        refusals.append(Refusal('wsl_mode', CONFLICT, (
            f'{managed_by()} looks after the environment, so FoamMesh does '
            'not search for another WSL machine.')))
    return clean, after, refusals


def returns_to_auto(before: Mapping, after: Mapping) -> bool:
    """Whether the change asks FoamMesh to find the machine again."""
    return (after.get('exec_mode') == 'wsl'
            and before.get('wsl_mode') == 'existing'
            and after.get('wsl_mode') == 'auto')


def change(given: Mapping, settings=None) -> dict:
    """Make a checked change. ``{stored, session_only, search}``.

    A key this session holds fixed, or any environment key while a host looks
    after it, changes for the session only; the others are stored.
    """
    settings = _settings(settings)
    before = values(settings)
    clean, after, refusals = check_change(given, settings)
    if refusals:
        raise Refused(refusals)
    search = returns_to_auto(before, after)
    if search:
        # The machine is found again, so the one named before is forgotten.
        clean.update(wsl_distro='', wsl_user='', bashrc='')
    session_only = {key: value for key, value in clean.items() if set_by(key)}
    kept = {key: value for key, value in clean.items()
            if key not in session_only}
    if session_only:
        change_session(session_only)
    if kept:
        settings.updateSolverEnvironment(kept)
    return {'stored': sorted(kept), 'session_only': sorted(session_only),
            'search': search}


def may_search(settings=None) -> bool:
    """Whether FoamMesh may look through WSL for a machine by itself."""
    now = values(settings)
    return (not managed_by() and now['exec_mode'] == 'wsl'
            and now['wsl_mode'] == 'auto')


# --------------------------------------------------------------------------- #
# Who looks after a WSL machine
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Marker:
    owner: str
    version: int = 1
    name: str = ''
    user: str = ''
    bashrc: str = ''


def parse_marker(text) -> Marker | None:
    """The marker file's content, or ``None`` when it is not one."""
    try:
        found = json.loads(str(text or '')[:4096])
    except ValueError:
        return None
    if not isinstance(found, dict):
        return None
    owner = found.get('owner')
    version = found.get('version')
    if not isinstance(owner, str) or not owner.strip() \
            or isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        return None

    def text_of(key):
        value = found.get(key)
        value = value.strip() if isinstance(value, str) else ''
        return value if value.isprintable() else ''

    bashrc = text_of('bashrc')
    return Marker(' '.join(owner.split())[:80], version, text_of('name'),
                  text_of('user'),
                  bashrc if bashrc.startswith('/') else '')


def note_marker(distribution: str, marker: 'Marker | str | None') -> str:
    """Remember who looks after *distribution*; returns the owner or ''."""
    if not isinstance(marker, Marker):
        marker = parse_marker(marker)
    owner = marker.owner if marker is not None else ''
    with _lock:
        _now().markers[str(distribution or '').lower()] = owner
    return owner


def marker_read(distribution: str) -> bool:
    """Whether this session has looked for the marker in *distribution*."""
    return str(distribution or '').lower() in _now().markers


def keeper(distribution: str = '') -> str:
    """The program that looks after *distribution* ('' is this Linux
    machine itself), or ''."""
    session = _now()
    return (session.managed_by
            or session.markers.get(str(distribution or '').lower(), ''))


def current_keeper(settings=None) -> str:
    """Who looks after the environment in use, or ''."""
    return keeper(resolve(settings=settings).distribution)


def where_to_repair(owner: str) -> str:
    return f'{owner} › Settings › Apps › Engineering environment'


def missing_text(owner: str) -> str:
    """Said where FoamMesh would otherwise offer to put something in."""
    return (f'Missing in the environment {owner} looks after. Open '
            f'{where_to_repair(owner)} and choose Repair.')


def change_refusal(distribution: str = '') -> str:
    """Why FoamMesh may not change *distribution*, or '' when it may."""
    owner = keeper(distribution)
    return missing_text(owner) if owner else ''


# --------------------------------------------------------------------------- #
# Cores and memory
# --------------------------------------------------------------------------- #

def core_limit(settings=None) -> 'tuple[int | None, str]':
    """``(the most cores Auto may take, who set it)``; ``(None, '')``: none."""
    limit = values(settings)['max_cores']
    if not limit:
        return None, ''
    return int(limit), set_by('max_cores') or 'Preferences'


def core_limit_text(settings=None) -> str:
    """``Set by Erevnaa.AI: 8``, or ''."""
    limit, who = core_limit(settings)
    return f'Set by {who}: {limit}' if limit else ''


def memory_limit_place() -> str:
    """Where WSL's memory limit is set, as the end of a sentence."""
    owner = current_keeper()
    if owner:
        return f'That limit is set in {where_to_repair(owner)}.'
    return ('That limit is set in WSL: memory= under [wsl2] in '
            '%USERPROFILE%\\.wslconfig.')
