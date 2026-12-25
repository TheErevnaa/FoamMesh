"""Plan 53: a case saved into its project folder.

A *project folder* is a folder that already stands for the user's project.
FoamMesh keeps its cases there as versions. Since Plan 54 Addendum A each
version is one encrypted project file (``core.case.project_file``), opened
into a hidden working folder while it is worked on::

    <project>/
      Pusher_Drone.foamcad
      FoamMesh/
        Pusher_Drone-v1.foammesh
        Pusher_Drone-v2.foammesh
        exports/                  (Export's default place, A4)

Found, in this order (``project_of_case``):

1. the case is a version: its file is ``<project>/FoamMesh/<version>.foammesh``
   (or it is the working folder of such a file, open here);
2. the case's metadata names one (``provenance['project_folder']``) and its
   file lies in that folder;
3. the case was loaded from a ``.foamcad``: the folder it is in, or that
   folder's parent when it is named ``FoamCAD`` (user, 2026-12-09, C2a),
   again only when the case's file, if it has one, lies in it.

A project file that names a project it does not lie in is a copy a person put
elsewhere (DP-8442). It is a project of its own: the folder it is in, so its
versions belong beside it, ``<its folder>/FoamMesh/<model>-vN``.

A plain STEP/STL import has none; its first save asks for a location only,
and that location becomes the project folder (C3a) -- unless the program that
started FoamMesh named one (Plan 57, :func:`set_host_project`): then every
case that has no project of its own belongs to that folder.
"""

from __future__ import annotations

from datetime import datetime
import os
import re
from pathlib import Path

#: The folder inside a project that holds FoamMesh's versions.
PROJECT_SUBFOLDER = 'FoamMesh'
#: A version is a project file with this suffix (Plan 54 Addendum A).
VERSION_SUFFIX = '.foammesh'
#: Inside ``FoamMesh/``: where Export offers to write (A4).
EXPORTS_SUBFOLDER = 'exports'
#: The folder name FoamCAD's files may sit in, beside ``FoamMesh``.
FOAMCAD_SUBFOLDER = 'FoamCAD'
#: The metadata provenance key that records a case's project folder.
PROVENANCE_KEY = 'project_folder'
#: The ``.foamcad`` a case was loaded from: absolute, and relative to the
#: project folder.
FOAMCAD_KEY = 'project_foamcad'
FOAMCAD_RELATIVE_KEY = 'project_foamcad_relative'

_VERSION = re.compile(r'^(?P<model>.+)-v(?P<number>[0-9]+)$', re.IGNORECASE)
_FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def model_name(text: str | None) -> str:
    """*text* made safe as the model part of a version folder name."""
    name = _FORBIDDEN.sub('_', str(text or '')).strip(' .')
    return name or 'case'


def project_from_foamcad(path: str | Path) -> Path:
    """The project folder of a ``.foamcad`` at *path* (C2a)."""
    folder = Path(path).expanduser().resolve().parent
    if folder.name.lower() == FOAMCAD_SUBFOLDER.lower() and folder.parent != folder:
        return folder.parent
    return folder


#: Plan 57. The project folder the program that started FoamMesh works in,
#: for this run only; None when FoamMesh was started on its own.
_host_project: Path | None = None


def set_host_project(path: str | Path | None) -> Path | None:
    """Take *path* as the project folder of this run (``--project-folder``,
    or ``application.project_folder``); what was taken. None lets it go."""
    global _host_project
    _host_project = None if path in (None, '') else project_root(
        Path(path).expanduser().resolve())
    return _host_project


def host_project() -> Path | None:
    return _host_project


def project_root(folder: str | Path) -> Path:
    """The project *folder* stands for (DP-7019).

    A folder that is itself a project's ``FoamMesh`` folder -- it has that
    name and holds version files -- stands for the project above it, so its
    next version is not written to ``<project>/FoamMesh/FoamMesh``. A project
    that only happens to be called FoamMesh holds no version files itself.
    """
    folder = Path(folder)
    if folder.name.lower() != PROJECT_SUBFOLDER.lower() \
            or folder.parent == folder:
        return folder
    try:
        inside = any(_version_name(child) is not None
                     for child in folder.iterdir())
    except OSError:
        return folder
    return folder.parent if inside else folder


def versions_folder(project: str | Path) -> Path:
    return project_root(project) / PROJECT_SUBFOLDER


def parse_version(name: str) -> tuple[str, int] | None:
    """``('Pusher_Drone', 2)`` for ``Pusher_Drone-v2``; None otherwise."""
    match = _VERSION.match(str(name))
    if match is None:
        return None
    return match.group('model'), int(match.group('number'))


def _version_name(path: Path) -> str | None:
    """``<model>-vN`` of a version file ``<model>-vN.foammesh``; None for
    anything else (a folder from an earlier build, another file)."""
    path = Path(path)
    if path.suffix.lower() != VERSION_SUFFIX:
        return None
    return path.stem if parse_version(path.stem) is not None else None


def versions(project: str | Path, model: str | None = None) -> list[Path]:
    """The version files in *project*, by model then number.

    With *model*, only that model's (compared without case, as Windows does).
    """
    root = versions_folder(project)
    try:
        children = [child for child in root.iterdir() if child.is_file()]
    except OSError:
        return []
    found = []
    wanted = None if model is None else model_name(model).lower()
    for child in children:
        name = _version_name(child)
        if name is None:
            continue
        parsed = parse_version(name)
        if wanted is not None and parsed[0].lower() != wanted:
            continue
        found.append((parsed[0].lower(), parsed[1], child))
    return [path for _model, _number, path in sorted(found)]


def _numbers_taken(project: str | Path, model: str) -> list[int]:
    """Every ``-vN`` of *model* in ``FoamMesh/``, files and folders alike,
    so no number is given out twice. A version file put in the project folder
    itself counts too: its next version is not another v1 (DP-8442)."""
    root = versions_folder(project)
    wanted = model.lower()
    numbers = []
    children = []
    for folder in (root, root.parent):
        try:
            children += [child for child in folder.iterdir() if folder == root
                         or child.suffix.lower() == VERSION_SUFFIX]
        except OSError:
            continue
    for child in children:
        stem = child.stem if child.suffix.lower() == VERSION_SUFFIX \
            else child.name
        parsed = parse_version(stem)
        if parsed is not None and parsed[0].lower() == wanted:
            numbers.append(parsed[1])
    return numbers


def next_version(project: str | Path, model: str | None) -> Path:
    """The file the next version of *model* goes to (C1a, on files):
    ``<project>/FoamMesh/<model>-vN.foammesh``.

    One past the highest ``-vN`` already used for the model, so a deleted
    version's number is never given out again, and never a name that is
    there (a hand-made ``Pusher_Drone-v3`` of any kind is stepped over).
    """
    name = model_name(model)
    numbers = _numbers_taken(project, name)
    number = (max(numbers) if numbers else 0) + 1
    root = versions_folder(project)
    while ((root / f'{name}-v{number}{VERSION_SUFFIX}').exists()
           or (root / f'{name}-v{number}').exists()):
        number += 1
    return root / f'{name}-v{number}{VERSION_SUFFIX}'


def exports_folder(case: str | Path | None) -> Path | None:
    """Where Export offers to write for the open case (A4): the folder
    ``exports/<file name>`` beside its project file, so
    ``<project>/FoamMesh/exports/<version>`` for a version. None for a case
    that has no project file."""
    version = version_file(case)
    return None if version is None else exports_beside(version)


def exports_beside(project_file: str | Path) -> Path:
    """The exports folder of the project file *project_file*."""
    path = Path(project_file)
    return path.parent / EXPORTS_SUBFOLDER / path.stem


def person_folder(case: str | Path | None, fallback=None) -> Path | None:
    """DP-7969. Where a file the person asks for is offered and, with no
    place named, written: never in a folder FoamMesh deletes.

    A case with a project file is worked on in a hidden copy that Close
    removes: its files go to its exports folder (``exports_folder``). An
    untitled case is a temporary folder: they go to the exports folder of the
    project it belongs to, else to *fallback* (a folder, or what answers
    one). A case that is a folder of the person's own keeps them in its
    ``exports``."""
    from .scratch import is_scratch_case, suggested_name

    def otherwise():
        folder = fallback() if callable(fallback) else fallback
        return Path(folder) if folder else None

    if not case:
        return otherwise()
    folder = exports_folder(case)
    if folder is not None:
        return folder
    if not is_scratch_case(case):
        return Path(case) / EXPORTS_SUBFOLDER
    project = project_of_case(case)
    if project is not None:
        return (versions_folder(project) / EXPORTS_SUBFOLDER
                / model_name(suggested_name(case)))
    return otherwise()


def save_start(case: str | Path | None, start: str = '',
               fallback: str | Path | None = None) -> str:
    """DP-7969. Where a save dialog opens that was given *start*: a file
    name alone, or a place in a folder Close deletes, becomes that name in
    the person's folder. Any other place is kept."""
    from .scratch import is_scratch_case
    given = Path(start) if start else Path()
    if given.is_absolute():
        goes = case and (version_file(case) is not None
                         or is_scratch_case(case))
        if not goes or not (given == Path(case)
                            or Path(case) in given.parents):
            return start
        if given == Path(case):
            given = Path()
    folder = person_folder(case, fallback) if case else None
    if folder is None:
        return given.name if given.is_absolute() else start
    return str(folder / given.name)


def lend_folder(folder: str | Path) -> list[Path]:
    """Make *folder* for a dialog to open in; the folders made, for
    :func:`take_back` when nothing was put there."""
    made, folder = [], Path(folder)
    while not folder.exists() and folder.parent != folder:
        made.append(folder)
        folder = folder.parent
    try:
        if made:
            made[0].mkdir(parents=True, exist_ok=True)
    except OSError:
        take_back(made)
        return []
    return made


def take_back(made: list[Path]) -> None:
    """Remove the folders of :func:`lend_folder` that are still empty."""
    for folder in made:
        try:
            folder.rmdir()
        except OSError:
            return


def make_exports_folder(case: str | Path | None,
                        destination: str | Path) -> bool:
    """Make the exports folder of *case* when *destination* is to be written
    in it and it is not there yet (DP-7069); whether it was made. Kept here,
    not in the window, so no view writes the file system (AF8 gate)."""
    folder = exports_folder(case)
    if folder is None or Path(destination).parent not in (
            folder, folder.parent):
        return False
    folder = Path(destination).parent           # DP-8172: also the one above
    if folder.is_dir():
        return False
    folder.mkdir(parents=True, exist_ok=True)
    return True


def make_version_folder(destination: str | Path) -> Path:
    """Create the empty version folder *destination* (and its parents).

    Raises ``OSError`` when it cannot be made or already exists. Kept here,
    not in the window, so no view writes the file system (AF8 gate). Since
    Plan 54 Addendum A a version is a file; this makes the folder a file's
    case is written into before it is packed.
    """
    destination = Path(destination)
    destination.mkdir(parents=True)
    return destination


def discard_empty_version(destination: str | Path) -> bool:
    """Remove *destination* if it is still an empty folder; whether it was.

    A version folder made for a case that was then not created is not left
    behind to push the next number on.
    """
    try:
        Path(destination).rmdir()
    except OSError:
        return False
    return True


def version_file(case: str | Path | None) -> Path | None:
    """The version file of *case*: *case* itself when it is a ``.foammesh``
    file, the file whose working folder *case* is when one is open here,
    else None."""
    if not case:
        return None
    path = Path(case)
    if path.suffix.lower() == VERSION_SUFFIX:
        return path
    from . import project_files
    return project_files.file_of(path)


#: The folder a project file's working folder is in: ``project_file.work_id``.
_WORK_HOME = re.compile(r'.-[0-9a-f]{12}$')


def is_working_folder(case: str | Path) -> bool:
    """DP-8547. Whether *case* is where a project file is unpacked while it is
    open, or is being made; by its name alone."""
    path = Path(case)
    return (path.suffix.lower() != VERSION_SUFFIX
            and _WORK_HOME.search(path.parent.name) is not None)


def project_of_version(case: str | Path) -> Path | None:
    """``<project>`` when *case* is ``<project>/FoamMesh/<model>-vN.foammesh``
    or the working folder of such a file."""
    path = version_file(case)
    if path is None or _version_name(path) is None:
        return None
    if path.parent.name.lower() != PROJECT_SUBFOLDER.lower():
        return None
    return path.parent.parent


def _recorded(case: Path) -> Path | None:
    from .model import CaseMetadataError, load_case_metadata
    try:
        metadata = load_case_metadata(case)
    except (CaseMetadataError, OSError, ValueError):
        return None
    value = (metadata.provenance or {}).get(PROVENANCE_KEY)
    return Path(value) if value else None


def _foamcad_source(case: Path) -> str:
    """The ``.foamcad`` path the geometry store says the case came from."""
    try:
        from foammesh.core.geometry import GeometryArtifactStore
        entries = GeometryArtifactStore(case).entries()
    except Exception:  # noqa: BLE001 - a store that cannot be read names none
        return ''
    for entry in entries:
        source = str((entry.get('provenance') or {}).get('file') or '')
        if source.lower().endswith('.foamcad'):
            return source
    return ''


def _from_foamcad(case: Path) -> Path | None:
    source = _foamcad_source(case)
    return project_from_foamcad(source) if source else None


def project_of_case(case: str | Path | None) -> Path | None:
    """The project folder of the case at *case*, or None (module docstring)."""
    if not case:
        return None
    path = Path(case)
    own = project_of_version(path)
    if own is not None:
        return own
    named = _recorded(path) or _from_foamcad(path)
    file = version_file(path) if named is not None else None
    if file is not None and not _lies_in(file, named):
        return project_root(file.parent)
    return named or _host_project


def _lies_in(file: Path, project: Path) -> bool:
    """Whether the project file *file* is somewhere in *project*."""
    try:
        return Path(project).resolve() in Path(file).resolve().parents
    except (OSError, RuntimeError):
        return False


def model_of_case(case: str | Path, fallback: str = '') -> str:
    """The model part of the next version's name for the case at *case*.

    A version gives its own model; a case loaded from a ``.foamcad`` gives
    the file's stem; otherwise *fallback* (the scratch case's suggested
    name).
    """
    path = Path(case)
    version = version_file(path)
    named = parse_version(version.stem) if version is not None else None
    if named is not None:
        return named[0]
    source = _foamcad_source(path)
    if source:
        return model_name(Path(source).stem)
    return model_name(fallback)


def unusable_reason(project: str | Path) -> str | None:
    """Why a version cannot be written in *project*; None when it can."""
    path = Path(project)
    if not path.is_dir():
        return f'The project folder {path} does not exist.'
    target = versions_folder(path)
    probe = target if target.is_dir() else path
    if not os.access(probe, os.W_OK):
        return f'The project folder {probe} cannot be written.'
    return None


def foamcad_of_case(case: str | Path) -> Path | None:
    """The ``.foamcad`` the case was loaded from, if one is known.

    The path recorded relative to the project folder is tried first, so a
    project folder moved or copied whole still finds its file; then the
    absolute path; then the geometry store's provenance.
    """
    path = Path(case)
    from .model import CaseMetadataError, load_case_metadata
    try:
        provenance = load_case_metadata(path).provenance or {}
    except (CaseMetadataError, OSError, ValueError):
        provenance = {}
    project = project_of_case(path)
    relative = provenance.get(FOAMCAD_RELATIVE_KEY)
    if relative and project is not None and (project / relative).is_file():
        return project / relative
    absolute = provenance.get(FOAMCAD_KEY)
    if absolute and Path(absolute).is_file():
        return Path(absolute)
    source = _foamcad_source(path)
    return Path(source) if source else None


def record_project(case: str | Path, project: str | Path) -> bool:
    """Write *project* into the case's metadata; whether it was written.

    The ``.foamcad`` the case came from, when there is one, is written too:
    absolute, and relative to the project folder when it lies inside it
    (Plan 54 reloads the geometry from it after a project moves).
    """
    from .model import CaseMetadataError, load_case_metadata, save_case_metadata
    try:
        metadata = load_case_metadata(case)
    except (CaseMetadataError, OSError, ValueError):
        return False
    provenance = dict(metadata.provenance or {})
    root = project_root(Path(project).resolve())
    provenance[PROVENANCE_KEY] = str(root)
    source = provenance.get(FOAMCAD_KEY) or _foamcad_source(Path(case))
    if source:
        source = Path(source).resolve()
        provenance[FOAMCAD_KEY] = str(source)
        try:
            provenance[FOAMCAD_RELATIVE_KEY] = source.relative_to(root).as_posix()
        except ValueError:
            provenance.pop(FOAMCAD_RELATIVE_KEY, None)
    if provenance == dict(metadata.provenance or {}):
        return True
    save_case_metadata(case, metadata.evolve(provenance=provenance))
    return True


def route_of_version(path: str | Path) -> dict:
    """``{engine_id, target_solver}`` a version file was saved with, read
    from its state part without opening it (``None`` each when unreadable)."""
    from . import route as case_route
    from . import project_file as pf
    from foammesh.db.configurations import FILE_NAME
    for name in (FILE_NAME, f'foammesh/{FILE_NAME}'):
        try:
            data = pf.read_part_entry(path, pf.PART_STATE, name)
        except Exception:  # noqa: BLE001 - a version list is not an open
            continue
        return case_route.of_configuration_bytes(data)
    return {'engine_id': None, 'target_solver': None}


def describe(case: str | Path | None) -> dict:
    """The project facts of a case, as the local API answers them.

    Each version is an object (``name``, ``path``, ``model``, ``number``) so
    that more facts per version can be added without changing the answer's
    shape. Plan 54 R1 adds the mesher and the target each version was saved
    with, ``engine_id`` and ``target_solver`` (read from its saved settings;
    ``None`` for a file that holds none). Plan 54 Addendum A: a version is
    a ``.foammesh`` file; ``path`` is the file and ``name`` its
    ``<model>-vN``. ``version`` is the open version's name.
    """
    project = project_of_case(case)
    if project is None:
        return {'project': None, 'version': None, 'versions': []}
    own = version_file(case) if project_of_version(case) is not None \
        else None
    rows = []
    for path in versions(project):
        model, number = parse_version(path.stem)
        rows.append({'name': path.stem, 'path': str(path), 'model': model,
                     'number': number, **route_of_version(path)})
    return {'project': str(project),
            'version': own.stem if own is not None else None,
            'versions': rows}


# --------------------------------------------------------------------------- #
# Plan 57. The cases the Get started box lists
# --------------------------------------------------------------------------- #

def _same(path: str | Path) -> str:
    """*path* as the lists compare it. Never asks the disk: a recent case
    may lie on a share that is gone."""
    return os.path.normcase(os.path.abspath(str(path)))


def cases_in(project: str | Path) -> list[dict]:
    """The version files of *project* as ``{path, name, when}`` (*when* is
    the file's time): the model saved last first, its newest version first.
    Reads the disk, so the box asks on a worker thread."""
    models: dict[str, list] = {}
    for path in reversed(versions(project)):        # newest version first
        try:
            when = path.stat().st_mtime
        except OSError:
            continue
        models.setdefault(parse_version(path.stem)[0].lower(), []).append(
            {'path': str(path), 'name': path.stem, 'when': when})
    groups = sorted(models.values(), reverse=True,
                    key=lambda rows: max(row['when'] for row in rows))
    return [row for rows in groups for row in rows]


def recent_cases(recents, listed=()) -> list[dict]:
    """The recent cases (``AppSettings.getRecentCases``) in the same form,
    the one opened last first, without those already in *listed*."""
    taken = {_same(row['path']) for row in listed}
    rows = []
    for record in recents or ():
        path = str(record['path'])
        if _same(path) in taken:
            continue
        taken.add(_same(path))
        try:
            when = datetime.fromisoformat(str(
                record.get('last_opened')).replace('Z', '+00:00')).timestamp()
        except ValueError:
            when = None
        name = Path(path)
        rows.append({'path': path, 'when': when, 'name':
                     name.stem if name.suffix.lower() == VERSION_SUFFIX
                     else str(record.get('display_name') or name.name)})
    return rows
