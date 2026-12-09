"""Startup-argument handling that does not depend on Qt initialization."""
from __future__ import annotations

from pathlib import Path
from collections.abc import Sequence

#: ``FoamMesh.exe --import "<file>"``: open the window and load this FoamCAD
#: model (``.foamcad``) into it. FoamCAD starts FoamMesh this way, and so does
#: Windows' "Open with".
IMPORT_FLAG = '--import'


def _split_import(arguments: Sequence[str]) -> tuple[str | None, list[str]]:
    """The ``--import`` value (None when the option is absent) and the rest.

    Both ``--import <file>`` and ``--import=<file>`` are read. Raises
    ``ValueError`` when the option has no file after it.
    """
    value: str | None = None
    rest: list[str] = []
    items = list(arguments)
    index = 0
    while index < len(items):
        item = items[index]
        name, equals, inline = item.partition('=')
        if name != IMPORT_FLAG:
            rest.append(item)
            index += 1
            continue
        if equals:
            found = inline
        elif index + 1 < len(items) and not items[index + 1].startswith('--'):
            index += 1
            found = items[index]
        else:
            found = ''
        if not found.strip():
            raise ValueError(f'{IMPORT_FLAG} needs the path of a FoamCAD '
                             'model (.foamcad)')
        if value is None:
            value = found
        index += 1
    return value, rest


def startup_import_path(arguments: Sequence[str]) -> Path | None:
    """Return the FoamCAD model ``--import`` names, as an absolute path.

    None when the option is not there. The path is made absolute here, against
    the directory this process was started in, because it may be handed to a
    FoamMesh window that is already running somewhere else. Raises
    ``ValueError`` when ``--import`` has no file after it.
    """
    value, _rest = _split_import(arguments)
    if value is None:
        return None
    return Path(value).expanduser().absolute()


def without_import(arguments: Sequence[str]) -> list[str]:
    """*arguments* with ``--import`` and its file taken out.

    An ``--import`` that is missing its file is taken out too; what was wrong
    with it is :func:`startup_import_path`'s to say.
    """
    try:
        return _split_import(arguments)[1]
    except ValueError:
        return [item for item in arguments
                if item.partition('=')[0] != IMPORT_FLAG]


def startup_case_path(arguments: Sequence[str]) -> Path | None:
    """Return the optional positional case directory passed to FoamMesh.

    Qt and deployment wrappers may add their own switches.  FoamMesh accepts a
    case only as the first positional argument, so a leading option never gets
    mistaken for a path and an invalid request remains recoverable in the main
    window after it is visible.  ``--import`` and its file are FoamMesh's own
    and are stepped over: the file is a model to load, never the case.
    """
    arguments = without_import(arguments)
    if not arguments or arguments[0].startswith('-'):
        return None
    return Path(arguments[0]).expanduser()


#: DP-6970. A FoamMesh file: the project a double-click opens (the installer
#: registers ``FoamMesh.exe "%1"`` for it), or a mesh hand-off.
PROJECT_FILE_SUFFIX = '.foammesh'


def startup_foammesh_file(arguments: Sequence[str]) -> Path | None:
    """The ``.foammesh`` file a start was given as its case, made absolute.

    A double-click on a ``.foammesh`` starts ``FoamMesh.exe "<file>"``; the
    file is the positional :func:`startup_case_path` reads. Absolute against
    this process's directory, because it may be handed to a FoamMesh window
    that is already running (DP-6970). None for any other start.
    """
    path = startup_case_path(arguments)
    if path is None or path.suffix.lower() != PROJECT_FILE_SUFFIX:
        return None
    return path.absolute()
