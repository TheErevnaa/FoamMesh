"""DP-7039 (user, 2026-12-15): Open in FoamFlow / SU2Flow.

The project file (``.foammesh``) is what FoamMesh saves; it is not an export
format. The Export page offers to open it in the solver application its
target reads: FoamFlow for OpenFOAM (snappyHexMesh always, Gmsh when its
target is OpenFOAM), SU2Flow for SU2 (Gmsh only). Both take the file as their
first argument: ``FoamFlow.exe <model>-vN.foammesh``.

FoamFlow is one ``FoamFlow.exe``. SU2Flow (DP-7385) is a folder with
``SU2Flow.cmd`` and ``app\\main.py``, and it registers with Windows how a
``.foammesh`` is opened with it; that command is what is started.

This module finds the program and starts it. Nothing here imports Qt.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys

from foammesh.support import hosting, start_environment

FOAMFLOW = 'foamflow'
SU2FLOW = 'su2flow'


@dataclass(frozen=True)
class FlowApp:
    app_id: str
    name: str
    #: The target solver whose mesh the application reads.
    target: str
    #: The environment variable that names the program, before any search.
    variable: str
    #: The file in the application's folder that starts it.
    program_file: str
    #: The class it registers with Windows for "Open with"; '' for none.
    registered_as: str = ''


APPS = {
    FOAMFLOW: FlowApp(FOAMFLOW, 'FoamFlow', 'openfoam', 'FOAMMESH_FOAMFLOW',
                      'FoamFlow.exe'),
    SU2FLOW: FlowApp(SU2FLOW, 'SU2Flow', 'su2', 'FOAMMESH_SU2FLOW',
                     'SU2Flow.cmd', 'SU2Flow.FoamMesh'),
}

#: What a program may be: an executable, or a script Windows starts.
PROGRAM_SUFFIXES = ('.exe', '.bat', '.cmd') if os.name == 'nt' else ()

#: DP-7389. How long a started program is watched. One that cannot start
#: (a missing package, a broken copy) is gone well within this.
WATCH_SECONDS = 2.5

#: The programs started from here, by process id, until they end.
_started: dict[int, object] = {}


def app_for_target(target_solver: str) -> FlowApp:
    """The application a case meshed for *target_solver* opens in.

    SU2 opens in SU2Flow; OpenFOAM, and a case with no target chosen yet,
    in FoamFlow (snappyHexMesh meshes for OpenFOAM only)."""
    return APPS[SU2FLOW if str(target_solver or '') == 'su2' else FOAMFLOW]


def app_named(app_id: str) -> FlowApp:
    try:
        return APPS[str(app_id)]
    except KeyError:
        raise ValueError('app is foamflow or su2flow') from None


def program_problem(path) -> str:
    """Why *path* cannot be started as the program, or ``''``."""
    text = str(path or '').strip()
    if not text:
        return 'no program was given'
    program = Path(text).expanduser()
    if not program.is_file():
        return f'{program} is not a file'
    if re.fullmatch(r'pythonw?\d*(\.\d+)?\.exe', program.name.lower()):
        return (f'{program.name} is Python itself, not the application; '
                f'choose the .exe or .cmd file in the application\'s folder')
    if _registration_of(program) is not None:
        return ''
    if PROGRAM_SUFFIXES and program.suffix.lower() not in PROGRAM_SUFFIXES:
        return (f'{program.name} is not a program; choose the application\'s '
                f'{" or ".join(PROGRAM_SUFFIXES)} file')
    return ''


def _install_candidates(app: FlowApp) -> list[Path]:
    """Where an installer puts the application, newest convention first."""
    found = []
    for variable in ('LOCALAPPDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)'):
        root = os.environ.get(variable)
        if not root:
            continue
        for folder in (Path(root) / 'Programs' / app.name,
                       Path(root) / 'Erevnaa' / app.name,
                       Path(root) / app.name):
            found.extend(folder / name for name in dict.fromkeys(
                (f'{app.name}.exe', app.program_file)))
    return found


def _registry_value(hive: str, key: str) -> str:
    """The default value of *key* for the current ``user`` or the
    ``machine``; '' when there is none."""
    if sys.platform != 'win32':
        return ''
    import winreg
    root = (winreg.HKEY_CURRENT_USER if hive == 'user'
            else winreg.HKEY_LOCAL_MACHINE)
    try:
        with winreg.OpenKey(root, key) as opened:
            value, kind = winreg.QueryValueEx(opened, '')
    except OSError:
        return ''
    if not isinstance(value, str):
        return ''
    return (winreg.ExpandEnvironmentStrings(value)
            if kind == winreg.REG_EXPAND_SZ else value)


def _registration(app: FlowApp) -> tuple[Path, list[str]] | None:
    """DP-7385. The command Windows opens a ``.foammesh`` with in *app*, as
    ``(program, arguments)``, or None when it is not registered or a file the
    command names is gone. ``program`` is the last file before the ``%1``:
    SU2Flow's ``app\\main.py``, which the Python before it runs."""
    if not app.registered_as:
        return None
    key = rf'Software\Classes\{app.registered_as}\shell\open\command'
    for hive in ('user', 'machine'):
        arguments = [quoted or bare for quoted, bare in re.findall(
            r'"([^"]*)"|(\S+)', _registry_value(hive, key))]
        if '%1' not in arguments[1:]:
            continue
        files = [Path(item) for item in arguments[:arguments.index('%1')]
                 if not item.startswith(('-', '/'))]
        if files and all(item.is_absolute() and item.is_file()
                         for item in files):
            return files[-1], arguments
    return None


def _registration_of(program: Path) -> list[str] | None:
    """The registered command *program* is started with, if it has one."""
    for app in APPS.values():
        found = _registration(app)
        if found is not None and os.path.normcase(found[0]) \
                == os.path.normcase(program):
            return found[1]
    return None


def is_registered(program) -> bool:
    """Whether Windows itself knows *program* (so it need not be kept)."""
    return _registration_of(Path(program)) is not None


def not_found(app: FlowApp) -> str:
    """What is said when there is no program to start. Inside Erevnaa.ai no
    file is asked for (DP-7391), so none is named."""
    if hosting.hosted_in_tab():
        return (f'{app.name} is not part of this Erevnaa.ai yet. Install '
                f'{app.name}, then press Open in {app.name} again.')
    return (f'{app.name} was not found on this computer. Choose its program '
            f'({app.program_file}) and press Open in {app.name} again.')


def find_program(app: FlowApp, remembered: str = '') -> Path | None:
    """The program to start: the one remembered from the last press, the
    one the environment names, the one Windows opens the file with, else an
    installed copy. ``None`` when there is none, and a FoamMesh started by
    itself then asks where it is."""
    for text in (remembered, os.environ.get(app.variable, '')):
        if text and not program_problem(text):
            return Path(text).expanduser()
    registered = _registration(app)
    if registered is not None:
        return registered[0]
    for candidate in _install_candidates(app):
        if candidate.is_file():
            return candidate
    return None


def launch(program, project_file) -> int:
    """Start *program* with *project_file* as its argument, on its own
    (closing FoamMesh leaves it running). Answers its process id.

    It gets the environment FoamMesh was started with, not FoamMesh's own
    (DP-7387), and nothing of the tab FoamMesh may be shown in."""
    program = Path(program)
    file = str(project_file)
    registered = _registration_of(program)
    script = program.suffix.lower() in ('.bat', '.cmd')
    if registered is not None:
        argv = [file if item == '%1' else item for item in registered]
    elif script:
        # DP-7386. /s takes exactly the outer quotes off, whatever the two
        # paths hold; without it cmd takes the first and the last there are.
        argv = (f'"{os.environ.get("COMSPEC", "cmd.exe")}" /d /s /v:off /c '
                f'""{program}" "{file}""')
    else:
        argv = [str(program), file]
    options = {'cwd': str(program.parent), 'stdin': subprocess.DEVNULL,
               'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
               'close_fds': True,
               'env': start_environment.for_another_program(
                   without=hosting.TAB_VARIABLES)}
    if sys.platform == 'win32':
        # A script gets a hidden console, which what it runs shares; with
        # none, a console program it runs opens a black window of its own.
        quiet = script or Path(argv[0]).name.lower() == 'python.exe'
        options['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP | (
            subprocess.CREATE_NO_WINDOW if quiet
            else subprocess.DETACHED_PROCESS)
    else:
        options['start_new_session'] = True
    with start_environment.own_dll_folder_aside():
        process = subprocess.Popen(argv, **options)
    for pid, held in list(_started.items()):
        if held.poll() is not None:
            del _started[pid]
    if hasattr(process, 'wait'):
        _started[process.pid] = process
    return process.pid


def exit_code_at_once(pid: int, seconds: float | None = None) -> int | None:
    """DP-7389. The exit code of the program :func:`launch` started as *pid*
    when it ends within *seconds*; None while it runs. Blocks, so it is
    called off the window's thread."""
    process = _started.get(pid)
    if process is None:
        return None
    try:
        return process.wait(WATCH_SECONDS if seconds is None else seconds)
    except subprocess.TimeoutExpired:
        return None
