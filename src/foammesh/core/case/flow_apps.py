"""DP-7039 (user, 2026-12-15): Open in FoamFlow / SU2Flow.

The project file (``.foammesh``) is what FoamMesh saves; it is not an export
format. The Export page offers to open it in the solver application its
target reads: FoamFlow for OpenFOAM (snappyHexMesh always, Gmsh when its
target is OpenFOAM), SU2Flow for SU2 (Gmsh only). Both take the file as their
first argument: ``FoamFlow.exe <model>-vN.foammesh``.

This module finds the program and starts it. Nothing here imports Qt.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys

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


APPS = {
    FOAMFLOW: FlowApp(FOAMFLOW, 'FoamFlow', 'openfoam', 'FOAMMESH_FOAMFLOW'),
    SU2FLOW: FlowApp(SU2FLOW, 'SU2Flow', 'su2', 'FOAMMESH_SU2FLOW'),
}

#: What a program may be: an executable, or a script Windows starts.
PROGRAM_SUFFIXES = ('.exe', '.bat', '.cmd') if os.name == 'nt' else ()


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
            found.append(folder / f'{app.name}.exe')
    return found


def find_program(app: FlowApp, remembered: str = '') -> Path | None:
    """The program to start: the one remembered from the last press, the
    one the environment names, else an installed copy. ``None`` when there
    is none, and the window then asks where it is."""
    for text in (remembered, os.environ.get(app.variable, '')):
        if text and not program_problem(text):
            return Path(text).expanduser()
    for candidate in _install_candidates(app):
        if candidate.is_file():
            return candidate
    return None


def launch(program, project_file) -> int:
    """Start *program* with *project_file* as its argument, detached from
    FoamMesh (closing FoamMesh leaves it running). Answers its process id."""
    program = Path(program)
    argv = [str(program), str(project_file)]
    if program.suffix.lower() in ('.bat', '.cmd'):
        argv = [os.environ.get('COMSPEC', 'cmd.exe'), '/c', *argv]
    options = {'cwd': str(program.parent), 'stdin': subprocess.DEVNULL,
               'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL,
               'close_fds': True}
    if sys.platform == 'win32':
        options['creationflags'] = (subprocess.DETACHED_PROCESS
                                    | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        options['start_new_session'] = True
    return subprocess.Popen(argv, **options).pid
