"""Plan 54 Addendum A (AA2, AA3): the project file that is open.

``project_file`` packs and unpacks one ``.foammesh`` project file. This module
is what the window's doors call on top of it: which file the open case's
working folder belongs to, Save (the parts that changed), the mesh packed
once in the background after a meshing step changed it (A1), Save as, close,
and the leftover working folders offered for recovery at the next start.

Views call these and touch no files themselves (the AF8 gate). Nothing here
imports Qt; the window learns that a background pack ended from the
``done`` callback, which runs on the packing thread.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time

from foammesh.core.project.saved_records import OWN_RECORDS, what_it_says
from foammesh.support import shares
from foammesh.support.utils import (
    on_loop_thread, put_back_retrying, replace_retrying)

from . import mesh_guard
from . import open_note
from . import project_file as pf
from . import sidecar
from .copying import copy_journal

logger = logging.getLogger(__name__)

#: DP-7230. How long Close and a Save that packs the mesh itself wait for a
#: replacement of the mesh that is still going on before they say so.
REPLACEMENT_WAIT_SECONDS = 300.0
#: How long the plain ``with mesh_replacement(...)`` waits on a thread that
#: runs an event loop (the window's): the pack stops at its next block, so
#: this is never reached by a pack, and the window is never held longer.
LOOP_WAIT_SECONDS = 0.25

#: The replacements the running code is inside of. A task and a worker
#: thread (``asyncio.to_thread``) take it along, so a save or a close made
#: inside a replacement never waits for that same replacement.
_inside: ContextVar[tuple] = ContextVar('foammesh_mesh_replacements',
                                        default=())

SUFFIX = pf.SUFFIX
#: The event journal of a case; its write-ahead log is folded back into it
#: before the state part is packed (the ``-wal`` file is not packed).
JOURNAL = Path('foammesh') / 'event_journal.sqlite3'
#: DP-6913. The last FoamMesh hand-off exported from the case, as its
#: entries: the ``handoff`` part of the project file, which FoamFlow reads.
HANDOFF_FOLDER = Path('foammesh') / 'handoff'
#: DP-7037. The one earlier hand-off kept after the mesh changed: in the
#: same part, but outside ``foammesh/handoff/``, so FoamFlow never takes it
#: for the case's mesh (it reads that folder only).
PREVIOUS_HANDOFF_FOLDER = Path('foammesh') / 'handoff_previous'

#: A5 (user, 2026-12-09): cases saved as folders by earlier builds are not
#: opened. One line, as the window and the local API say it.
FOLDER_CASE_REFUSED = (
    '{name} is a case folder saved by an earlier FoamMesh; this FoamMesh '
    'opens .foammesh project files only, so it was not opened.')


def work_root(setting=None) -> Path:
    """The working-folder root: the Preferences value (A3), else
    ``%LOCALAPPDATA%\\FoamMesh\\work``."""
    text = str(setting or '').strip()
    return Path(text).expanduser() if text else pf.default_work_root()


def chosen_work_root(root=None) -> Path:
    """DP-7470. *root*, or the folder set in Preferences for a caller that
    names none (the command line, the local API)."""
    if root is not None:
        return Path(root)
    try:
        from foammesh.settings.app_settings import AppSettings
        return work_root(AppSettings().getWorkFolder())
    except Exception:  # noqa: BLE001 - preferences that cannot be read
        logger.debug('the working folder setting was not read', exc_info=True)
        return pf.default_work_root()


#: DP-7792. How long a share is waited for before its folder is taken as
#: given: one that answers late can still be used.
_SHARE_ANSWERS_IN = 5.0


def work_folder_problem(folder) -> str:
    """DP-7792. Why *folder* cannot be the working folder: it cannot be made,
    or no file can be written into it. '' when it can; it is made then.
    DP-9519. Nor a folder with a network name: no mesh can be made there."""
    from foammesh.core.wsl_paths import share_refusal
    folder = Path(str(folder)).expanduser()
    if share_refusal(folder):
        return share_refusal(folder)
    found = []

    def look() -> None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=folder):
                pass
            found.append('')
        except OSError as error:
            reason = ('it is a file' if folder.is_file()
                      else str(error.strerror or error).rstrip('.'))
            found.append(f'The working folder {folder} cannot be used: '
                         f'{reason}. Choose another one, or leave it empty '
                         f'for the default.')

    if not shares.on_share(folder):
        look()
        return found[0]
    asked = threading.Thread(target=look, name='working-folder', daemon=True)
    asked.start()
    asked.join(_SHARE_ANSWERS_IN)
    return found[0] if found else ''


def _key(path) -> str:
    try:
        return os.path.normcase(str(Path(path).expanduser().resolve()))
    except OSError:
        return os.path.normcase(str(Path(path).expanduser().absolute()))


def is_project_file_path(path) -> bool:
    """Whether *path* names a ``.foammesh`` file (by its name only)."""
    return Path(str(path)).suffix.lower() == SUFFIX


def _checkpoint_journal(working: Path) -> None:
    """Fold the event journal's write-ahead log into the journal file, so
    the packed ``.sqlite3`` alone is the whole history. A busy journal is
    left as it is: the save still runs, with the history as last folded."""
    journal = Path(working) / JOURNAL
    if not journal.is_file():
        # A case written by the facade alone keeps it at its root.
        journal = Path(working) / Path(JOURNAL).name
        if not journal.is_file():
            return
    try:
        connection = sqlite3.connect(str(journal), timeout=2)
        try:
            connection.execute('PRAGMA wal_checkpoint(PASSIVE)')
        finally:
            connection.close()
    except sqlite3.Error:
        logger.debug('the event journal was not checkpointed', exc_info=True)


@contextmanager
def _handoff_in(working, source):
    """The entries of the hand-off *source* as ``foammesh/handoff/`` of the
    case *working*, in place of what was there; their number. The old ones
    come back when the body fails."""
    from foammesh.core.import_export.foammesh_file import FoamMeshFile
    folder = Path(working) / HANDOFF_FOLDER
    old = Path(working) / 'foammesh' / 'cache' / 'handoff.old'  # not packed
    shutil.rmtree(old, ignore_errors=True)
    had = folder.is_dir()
    if had:
        old.parent.mkdir(parents=True, exist_ok=True)
        replace_retrying(folder, old)
    try:
        with FoamMeshFile(source) as handoff:
            entries = len(handoff.extract_tree('', folder))
        yield entries
    except BaseException:
        if had:
            put_back_retrying(old, folder)
        else:
            shutil.rmtree(folder, ignore_errors=True)
        raise
    shutil.rmtree(old, ignore_errors=True)


def _mesh_files(signature) -> tuple:
    """DP-7037. The mesh part's signature without ``polyMesh/sets``: the
    sets a quality check writes (checkMesh -writeSets) leave the mesh the
    export was made of as it was."""
    return tuple(row for row in signature or ()
                 if '/polyMesh/sets/' not in '/' + str(row[0]))


#: The mesh files a Gmsh run leaves in ``foammesh/runs/<run>/``. An SU2
#: case has its mesh there only, never in ``constant/polyMesh``.
_RUN_MESHES = ('mesh.su2', 'mesh.msh')


def _newest_run_mesh(working) -> tuple:
    """DP-7037. ``(name, size, mtime)`` of the newest Gmsh run's mesh file,
    or ``()``: a new run is a new mesh, for the SU2 target too."""
    found = []
    for name in _RUN_MESHES:
        for path in (Path(working) / 'foammesh' / 'runs').glob(f'*/{name}'):
            try:
                stat = path.stat()
            except OSError:
                continue
            found.append((stat.st_mtime_ns, path.parent.name + '/' + name,
                          stat.st_size))
    if not found:
        return ()
    mtime, name, size = max(found)
    return ((name, size, mtime),)


def _run_mesh_in(signature) -> tuple:
    """DP-7455. The newest run mesh a runs part of *signature* holds, as
    :func:`_newest_run_mesh` answers it."""
    rows = _run_meshes_in(signature)
    if not rows:
        return ()
    mtime, name, size = max(rows)
    return ((name, size, mtime),)


def _run_meshes_in(signature) -> list:
    """``(mtime, name, size)`` of each run's mesh in that part."""
    return [(row[2], str(row[0]).removeprefix('foammesh/runs/'), row[1])
            for row in signature or ()
            if str(row[0]).rsplit('/', 1)[-1] in _RUN_MESHES]


def _points_in(signature) -> set:
    """The ``polyMesh/points`` files of the mesh part of *signature*."""
    return {str(row[0]) for row in signature.get(pf.PART_MESH) or ()
            if pf.names_a_mesh(pf.PART_MESH, (str(row[0]),))}


def _has_a_mesh(signature) -> bool:
    return bool(_points_in(signature)
                or _run_meshes_in(signature.get(pf.PART_RUNS)))


def _mesh_was_made(now, held) -> bool:
    """DP-8142. Whether the case *now* (signatures) has a mesh that *held*
    has not. One that an unlock or an Undo only took away is none: packing
    that wrote the person's file without its mesh, and Discard went back to
    a file nobody had saved."""
    files = _mesh_files(now.get(pf.PART_MESH))
    before = _mesh_files(held.get(pf.PART_MESH))
    if files != before and _points_in(now) and (
            set(files) - set(before)
            or not _points_in(held) - _points_in(now)):
        return True
    known = _run_meshes_in(held.get(pf.PART_RUNS))
    return any(run not in known
               for run in _run_meshes_in(now.get(pf.PART_RUNS)))


def _mesh_only_went(now, held) -> bool:
    """DP-8142. Whether *now* lacks a mesh of *held*, be it the one of a
    region, and has no new one."""
    if _mesh_was_made(now, held):
        return False
    return bool(_points_in(held) - _points_in(now)
                or _run_meshes_in(held.get(pf.PART_RUNS))
                and not _run_meshes_in(now.get(pf.PART_RUNS)))


def _mesh_identity(working, signature) -> tuple:
    """DP-7037. What the case's mesh is, to tell whether it changed: the
    mesh part's files and the newest Gmsh run's mesh."""
    return _mesh_files(signature) + _newest_run_mesh(working)


def mesh_mark(case) -> tuple:
    """DP-7255. What the case's mesh is right now, cheap enough to ask on
    every repaint: the names, sizes and times of its ``polyMesh`` files (the
    case's own, each region's and each time folder's) and the newest Gmsh
    run's mesh. Two equal marks are the same mesh of the same case."""
    case = Path(case)
    folders = [case / 'constant' / 'polyMesh']
    try:
        folders += sorted((case / 'constant').glob('*/polyMesh'))
        folders += sorted(entry / 'polyMesh' for entry in case.iterdir()
                          if entry.name[:1].isdigit())
    except OSError:
        pass
    rows = []
    for folder in folders:
        try:
            # The sets of a quality check are a folder here, so not counted
            # (DP-7037): they leave the mesh as it was.
            for entry in sorted(folder.iterdir()):
                if entry.is_file():
                    stat = entry.stat()
                    rows.append((entry.relative_to(case).as_posix(),
                                 stat.st_size, stat.st_mtime_ns))
        except OSError:
            continue
    return (_key(case),) + tuple(rows) + _newest_run_mesh(case)


#: DP-7253. The files whose change is a change of the settings, and of the
#: geometry: what the question at Close speaks of. The rest of those parts
#: (reports, records, prepared surfaces) follows from them.
_SETTINGS_FILES = ('foammesh/configurations.h5', 'configurations.h5')
_GEOMETRY_FILES = ('foammesh/geometry/manifest.json',)
#: DP-7987. What opening and closing a case writes each time: the record of
#: events, the empty file a viewer opens a case by, and the diagnosis of the
#: geometry, made again at every open.
_LOOKING_FILES = ('foammesh/event_journal.sqlite3', 'event_journal.sqlite3',
                  'case.foam', 'foammesh/geometry/readiness.json')
#: The settings of this machine, and which of them opening a case writes.
_MACHINE_FILES = ('foammesh/local.cfg', 'local.cfg')
_MACHINE_KEYS = ('format_version', 'case_full_path', 'parallel_np_carried')

#: What :class:`_Moment` may link instead of copying: large files that are
#: written once and never written again under their name.
_WRITTEN_ONCE = re.compile(
    r'^foammesh/((stages|recovery)/|runs/[^/]+/(mesh|surface)\.[^/]+$|'
    r'workflow/pending/[^/]+/(mesh|quality|geometry|runs)/)',      # DP-8116
    re.IGNORECASE)


#: DP-8116. The sets in the undo copy of an unlock, thousands of them: read
#: where they are. They are never written again and go with the whole copy,
#: which then is not packed; who takes it away stops the pack first.
_READ_IN_PLACE = re.compile(r'^foammesh/workflow/pending/[^/]+/mesh/sets/',
                            re.IGNORECASE)


def _mesh_rows(working) -> tuple:
    """The mesh part's signature without the sets, from its files alone: the
    ``_mesh_files`` of :func:`project_file.signatures` for much less."""
    working = Path(working)
    rows = []
    try:
        folders = [working / 'constant' / 'polyMesh',
                   *(working / 'constant').glob('*/polyMesh')]
        for folder in folders:
            if folder.is_dir():
                rows += [(entry.relative_to(working).as_posix(), stat.st_size,
                          stat.st_mtime_ns)
                         for entry in folder.iterdir() if entry.is_file()
                         for stat in (entry.stat(),)]
    except OSError:
        pass                                        # being replaced right now
    return tuple(sorted(rows))


def _plain_mesh_rows(signature) -> tuple:
    """*signature* of the mesh part as :func:`_mesh_rows` answers it."""
    return tuple(sorted(
        tuple(row) for row in signature or ()
        if '/' not in str(row[0]).rsplit('polyMesh/', 1)[-1]))


@dataclass
class _Moment:
    """DP-7252. The case as it stood at one moment: the settings, the step
    states and the changed geometry, copied aside, and which mesh they
    belong to. A mesh takes minutes to pack; what is edited meanwhile is not
    part of it."""

    folder: Path
    turn: int
    #: When it was taken, in seconds since the epoch.
    at: float
    #: The signature of each part, as :func:`project_file.signatures`.
    signature: dict
    #: ``{part: [(entry name, copy), ...]}``.
    files: dict = field(default_factory=dict)
    #: DP-8142. Whether the person asked for it (a Save), and whether the case
    #: had no mesh when they did, so that the file is to have none either.
    asked: bool = False
    without_mesh: bool = False
    #: DP-9477. How often the mesh of the case had been replaced by then.
    replacements: int = 0

    def keep_mesh(self, working: Path) -> None:
        """DP-9477. Keep the mesh of a Save under second names of its files,
        which takes no time and no room: an unlock or a restore made before
        the pack was over took the mesh away, and what was saved with it."""
        kept = []
        try:
            for name, _size, _mtime in self.signature.get(pf.PART_MESH) or ():
                target = self.folder.joinpath(*name.split('/'))
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(working.joinpath(*name.split('/')), target)
                kept.append((name, target))
        except OSError:                             # no links on this drive
            return
        self.files[pf.PART_MESH] = kept

    def holds_its_mesh(self) -> bool:
        """Whether that mesh is here as it was. A file that was written where
        it stands is another one under both names."""
        kept = self.files.get(pf.PART_MESH)
        if kept is None:
            return False
        try:
            return tuple(
                (name, stat.st_size, stat.st_mtime_ns) for name, path in kept
                for stat in (path.stat(),)) == tuple(
                    tuple(row) for row in self.signature.get(pf.PART_MESH) or ())
        except OSError:
            return False

    def discard(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)

    def instead_of(self, other: '_Moment | None') -> '_Moment':
        """This one, asked for as *other* was."""
        if other is not None:
            self.asked = other.asked
            self.without_mesh = (other.without_mesh
                                 and not _has_a_mesh(self.signature))
        return self


def _set_aside(source: Path, name: str, folder: Path) -> Path:
    target = folder.joinpath(*name.split('/'))
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.name == JOURNAL.name:                 # DP-8071
        source.stat()                               # gone is said, not made
        copy_journal(source, target)
        return target
    # Read under a name of its own. Windows does not replace a file that is
    # open under its name, and who writes the original is not told to wait.
    link = target if _WRITTEN_ONCE.search(name) else target.with_name(
        target.name + '.link')
    try:
        os.link(source, link)
    except FileNotFoundError:
        raise
    except OSError:                                 # no links on this drive
        shutil.copy2(source, target)
        return target
    if link is not target:
        shutil.copy2(link, target)
        link.unlink()
    return target


def _machine_settings(content: bytes) -> dict | None:
    """What a person set in a ``local.cfg``; None when it cannot be read."""
    import yaml
    try:
        settings = yaml.safe_load(content)
    except yaml.YAMLError:
        return None
    if not isinstance(settings, dict):
        return None
    return {key: value for key, value in settings.items()
            if key not in _MACHINE_KEYS and value is not None}


class _LeftToTheCommand(Exception):
    """The mesh is another one, and the command that made it still runs."""


class FileSession:
    """One open project file: its :class:`project_file.OpenProject`, what
    each part held when it was last packed, and the background mesh pack."""

    def __init__(self, project: pf.OpenProject):
        self.project = project
        #: DP-7472. The file under every name it was opened by, as text.
        self.names = {shares.same_text(project.path)}
        if not project.reading_only:                        # DP-9139
            open_note.claim(project.path)
        #: What the window says of the file. Asked of the disk at the open and
        #: with every :meth:`refusal`, not at each repaint.
        self.read_only = project.read_only
        self._packed = pf.signatures(project.working, project.layout)
        #: DP-9497. ``{(record, size, time): what it said}``, read now, while
        #: the folder is as the file holds it.
        self._said: dict = {}
        for name in OWN_RECORDS:
            self._says(f'foammesh/{name}',
                       self._record_row(f'foammesh/{name}'))
        #: DP-7037. The mesh the hand-off in the folder was exported from:
        #: the opened file's mesh, then the mesh of each FoamMesh export.
        self._handoff_mesh = _mesh_identity(
            project.working, self._packed.get(pf.PART_MESH))
        #: Guards the fields below; waited on for a mesh read to end.
        self._state = threading.Condition()
        self._packer: threading.Thread | None = None
        #: The thread whose work is over but for its listeners.
        self._pack_thread: threading.Thread | None = None
        self._pack_error: BaseException | None = None
        self._pack_missed = False
        #: DP-8142. The last pack was left out: it had only lost the mesh.
        self._pack_kept = False
        #: DP-7230. The replacements of the mesh that are going on (they
        #: nest, across threads too), and the threads reading the mesh.
        self._replacing: set = set()
        self._replacements = 0
        self._mesh_readers: dict[int, int] = {}
        #: DP-7265. A pack was asked for while one ran, or while the mesh
        #: was being replaced; who asked is told when it is done.
        self._pack_wanted = False
        self._pack_listeners: list = []
        #: DP-7252. What the next background pack writes beside the mesh,
        #: the one being written, and the order they were taken in.
        self._moment: _Moment | None = None
        self._writing: _Moment | None = None
        self._turn = 0
        self._state_turn = 0
        #: The mesh changed in a command that is still running: its settings
        #: and step states are whole only when that command ends.
        self._mesh_is_new = False
        #: DP-7457. The mesh of the file may be gone from the folder because
        #: somebody removed it here; nobody did when these two are equal.
        self._mesh_known_at = 0
        self._recovered = False
        #: DP-8598. Recovered work: a mesh is packed by a Save alone, until
        #: the first one.
        self._waits_for_save = False
        self._commands = 0
        self._turn_before = 0
        #: DP-8255. The mesh an Undo, a Redo, an unlock or a Restore put back,
        #: as :meth:`_mesh_in_folder` says it.
        self._put_back: tuple | None = None
        #: DP-8325. Whether a pack set the export of an earlier mesh aside,
        #: to be said by the next Save.
        self._saves_whole = False
        self._set_aside = False
        #: The settings packed with the mesh were taken before that.
        self._unsettled = False
        self._saved_at = self._time_in_file()
        #: DP-7459. What of this case another file holds (:meth:`save_beside`).
        self._elsewhere: dict | None = None
        # Left by a FoamMesh that died while it packed.
        shutil.rmtree(self._moments, ignore_errors=True)

    @property
    def _moments(self) -> Path:
        """Beside the working folder, so never packed and gone with it."""
        return self.project.home / 'packing'

    def _time_in_file(self) -> float:
        record = self.project.parts().get(pf.PART_STATE) or {}
        try:
            return datetime.fromisoformat(
                str(record['saved_at']).replace('Z', '+00:00')).timestamp()
        except (KeyError, ValueError):
            return time.time()

    # -- facts ----------------------------------------------------------- #
    @property
    def path(self) -> Path:
        return self.project.path

    @property
    def working(self) -> Path:
        return self.project.working

    @property
    def notice(self) -> str:
        """DP-7797. Why this is an earlier state than the last saved one,
        for the person to read before a save; '' when it is not."""
        return self.project.notice

    @property
    def version(self) -> str:
        """The file's name without ``.foammesh`` (``<model>-vN``)."""
        return self.path.stem

    @property
    def packing(self) -> bool:
        return self._packer is not None

    @property
    def pack_waiting(self) -> bool:
        """DP-7265. Whether a mesh pack was asked for that has not run yet."""
        return self._pack_wanted

    def changed_parts(self) -> tuple[str, ...]:
        """The parts whose files differ from what was last packed."""
        now = pf.signatures(self.working, self.project.layout)
        return tuple(part for part in pf.PARTS
                     if (now.get(part) or ()) != (self._packed.get(part) or ()))

    def _mesh_differs(self, held, now=None) -> bool:
        """Whether the case's mesh is another one than *held* (signatures)
        names: its ``polyMesh`` files, or the newest run's mesh (DP-7455)."""
        if now is None:
            now = pf.signatures(self.working, self.project.layout)
        return ((now.get(pf.PART_MESH) or ()) != (held.get(pf.PART_MESH) or ())
                or _run_mesh_in(now.get(pf.PART_RUNS))
                != _run_mesh_in(held.get(pf.PART_RUNS)))

    @property
    def has_mesh(self) -> bool:
        """Whether the case has a mesh now, in the folder or in a run."""
        return bool(_mesh_rows(self.working)
                    or _newest_run_mesh(self.working))

    @property
    def mesh_taken_away(self) -> bool:
        """DP-8142. The file has the mesh of this case, and the case has
        none any more, or an earlier one that was put back (DP-8255): a
        Discard brings it back."""
        return (self._mesh_went_since(self._packed)
                or _has_a_mesh(self._packed)
                and self._earlier_than(self._packed))

    def _mesh_in_folder(self) -> tuple:
        return _mesh_rows(self.working), _newest_run_mesh(self.working)

    def _stands_put_back(self) -> bool:
        """DP-8255. Whether the mesh of the case is one that was only put
        back: nobody made it now, so only a Save puts it in the file."""
        return (self._put_back is not None
                and self._put_back == self._mesh_in_folder())

    def _earlier_than(self, held) -> bool:
        """Whether another mesh than that of *held* was put back."""
        return self._stands_put_back() and self._put_back != (
            _plain_mesh_rows(held.get(pf.PART_MESH)),
            _run_mesh_in(held.get(pf.PART_RUNS)))

    def _mesh_went_since(self, held) -> bool:
        """Whether the mesh of *held* (signatures) went from the folder and
        no other came. Cheap enough to ask on every repaint."""
        return _mesh_only_went(
            {pf.PART_MESH: _mesh_rows(self.working), pf.PART_RUNS: [
                ('foammesh/runs/' + name, size, mtime)
                for name, size, mtime in _newest_run_mesh(self.working)]},
            {**held, pf.PART_MESH: _plain_mesh_rows(held.get(pf.PART_MESH))})

    @property
    def mesh_packed(self) -> bool:
        """False while a background pack runs or the mesh changed since the
        last one; True when the file holds the mesh the folder holds."""
        if self.packing or self.pack_waiting:
            return False
        return not self._mesh_differs(self._packed)

    def answer(self) -> dict:
        """What Save, Save case and Save as answer (Plan 54 11.6)."""
        return {'path': str(self.path), 'working_folder': str(self.working),
                'mesh_packed': self.mesh_packed}

    def work_recovered(self) -> None:
        """DP-7345, DP-8170. The folder was left by a stopped session: what
        the file holds is asked of the file. The next save packs what
        differs, a part the folder has not any more too; until then the file
        is the last save."""
        try:
            held = self.project.held()
            # A path in a file is written for its folder, so its size is
            # another one there: with the same time it is the same file.
            rows = {row[0]: row for part in
                    pf.signatures(self.working).values() for row in part}
            held = {part: tuple(
                rows[row[0]] if row[0] in rows
                and rows[row[0]][2] == row[2] else row for row in packed)
                for part, packed in held.items()}
        except (pf.ProjectFileError, OSError):
            # Not known: every part counts as another one.
            held = {part: (('', -1, -1),) for part in pf.PARTS}
        with self._state:
            self._packed = held
            self._recovered = self._waits_for_save = True

    # -- a save that is not made as it is (DP-7457, DP-7459) -------------- #
    @property
    def _mesh_may_go(self) -> bool:
        """Whether the mesh was taken away here since it was last packed."""
        return (self._recovered or self._mesh_is_new
                or self._replacements != self._mesh_known_at)

    def refusal(self) -> pf.ProjectFileError | None:
        """Why Save cannot write into the file as it is now, to be asked of
        the person first: :meth:`project_file.OpenProject.refusal`."""
        self.read_only = self.project.read_only
        return self.project.refusal(mesh_may_go=self._mesh_may_go)

    def save_over(self) -> dict:
        """The person's answer to a :meth:`refusal`: the file is written
        whole from this case, whatever it holds now."""
        self.wait_for_pack()
        self.drop_stale_handoff()
        self._pack_whole(over=True)
        return self.answer()

    def save_beside(self, destination) -> Path:
        """The other answer: this case is written whole as the new file
        *destination*, and the open file is left as it is. Its close then
        writes nothing and removes the folder."""
        destination = Path(destination)
        if destination.exists():
            raise pf.ProjectFileError('already_exists', (
                f'{destination.name} is already there, so it was not written '
                f'over.'))
        self.wait_for_pack()
        self._pack_whole(beside=destination)
        return destination

    def kept_elsewhere(self, signature=None) -> None:
        """This case, as it is now, is in another file: it is not unsaved,
        and its close writes nothing."""
        self._elsewhere = signature or pf.signatures(
            self.working, self.project.layout)

    def _pack_whole(self, *, over: bool = False, beside=None) -> None:
        _checkpoint_journal(self.working)
        turn, at = self._next_turn(), time.time()
        replacements = self._replacements
        before = pf.signatures(self.working, self.project.layout)
        with self._reading_mesh(False):
            if beside is not None:
                self.project.save_beside(beside)
                self.kept_elsewhere(before)
                return
            self.project.save(pf.PARTS, over=over)
        self._waits_for_save = False
        self._now_packed(pf.PARTS, before, turn, at, replacements)

    # -- what the file lacks (DP-7253) ------------------------------------ #
    def _coming(self) -> _Moment | None:
        """What a background pack that runs or waits is going to write."""
        with self._state:
            if self._packer is None and not self._pack_wanted:
                return None
            coming = self._moment or self._writing
        # DP-8142. Its mesh went before it was packed: it is not written.
        if (coming is not None and not coming.without_mesh
                and not coming.holds_its_mesh()
                and (self._mesh_went_since(coming.signature)
                     or self._earlier_than({**self._packed,
                                            **coming.signature}))):
            return None
        return coming

    @property
    def saved_at(self) -> float:
        """When the case was as the file holds it (seconds since the epoch):
        the last File → Save or the last finished mesh, whichever is newer. A
        pack in progress counts, for Close waits for it."""
        coming = self._coming()
        return self._saved_at if coming is None else coming.at

    def unsaved(self, *, records: bool = True) -> tuple[str, ...]:
        """What the project file does not hold, so what a Close that does not
        save loses: ``settings``, ``geometry``, ``mesh``. Cheap enough to ask
        on every repaint. *records*: the records a person makes count too
        (DP-9497): bodies built, groups, roles, selections, finished steps."""
        coming = self._coming()
        with self._state:
            held = dict(self._elsewhere or self._packed)
        if coming is not None:
            held.update(coming.signature)
        lacks = []
        for name, part, files in (
                ('settings', pf.PART_STATE, _SETTINGS_FILES),
                ('geometry', pf.PART_GEOMETRY, _GEOMETRY_FILES)):
            packed = {row[0]: tuple(row[1:]) for row in held.get(part) or ()
                      if row[0] in files}
            now = {}
            for relative in files:
                try:
                    stat = (self.working / relative).stat()
                except OSError:
                    continue
                now[relative] = (stat.st_size, stat.st_mtime_ns)
            if now != packed:
                lacks.append(name)
        if records:
            lacks = [name for name in ('settings', 'geometry')
                     if name in {*lacks, *self._records_changed(held)}]
        if (_mesh_rows(self.working) != _plain_mesh_rows(
                held.get(pf.PART_MESH)) or _newest_run_mesh(self.working)
                != _run_mesh_in(held.get(pf.PART_RUNS))):
            lacks.append('mesh')
        return tuple(lacks)

    def _records_changed(self, held) -> set:
        """DP-9497. The parts in which a record a person makes says another
        thing than the one *held* (signatures) names."""
        packed = {row[0]: tuple(row[1:])
                  for row in held.get(pf.PART_STATE) or ()}
        found = set()
        for relative, part in OWN_RECORDS.items():
            name = f'foammesh/{relative}'
            before, now = packed.get(name), self._record_row(name)
            if before != now and part not in found and (
                    self._says(name, before) != self._says(name, now)):
                found.add(part)
        return found

    def _record_row(self, name: str) -> tuple | None:
        try:
            stat = (self.working / name).stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    def _says(self, name: str, row: tuple | None):
        """What the record *name* said when its size and time were *row*. Each
        is read once: from the folder, or from the file when the folder has
        a later one."""
        if row is None:
            return None
        key = (name, *row)
        if key not in self._said:
            try:
                if row == self._record_row(name):
                    content = (self.working / name).read_bytes()
                    if row != self._record_row(name):
                        return key                  # being written right now
                else:
                    content = self.project.read(pf.PART_STATE, name)
            except (pf.ProjectFileError, OSError, KeyError):
                return key                          # another one, then
            self._said[key] = what_it_says(name, content)
        return self._said[key]

    def _only_looked_at(self) -> bool:
        """DP-7987. Whether nothing of the case changed since it was packed
        but what looking at it writes. A file written again as it was is no
        change; what cannot be compared is one."""
        now = pf.signatures(self.working, self.project.layout)
        with self._state:
            packed = dict(self._packed)
        for part in pf.PARTS:
            before = {row[0]: row for row in packed.get(part) or ()}
            after = {row[0]: row for row in now.get(part) or ()}
            for name in sorted({*before, *after}):
                if (before.get(name) == after.get(name)
                        or name in _LOOKING_FILES):
                    continue
                if name not in before or name not in after:
                    return False
                machine = name in _MACHINE_FILES
                if not machine and before[name][1] != after[name][1]:
                    return False
                try:
                    old = self.project.read(part, name)
                    new = (self.working / name).read_bytes()
                except (pf.ProjectFileError, OSError, KeyError):
                    return False
                if old != new and not (
                        machine and _machine_settings(old) is not None
                        and _machine_settings(old) == _machine_settings(new)):
                    return False
        return True

    # -- packing --------------------------------------------------------- #
    def _pack(self, parts) -> dict:
        parts = tuple(part for part in pf.PARTS if part in set(parts))
        if pf.PART_MESH not in parts:
            return self._pack_now(parts)
        with self._reading_mesh(False) as read:
            return self._pack_now(parts, mesh_read=read)

    def _pack_now(self, parts, **reading) -> dict:
        turn, at = self._next_turn(), time.time()
        replacements = self._replacements
        before = pf.signatures(self.working, self.project.layout)
        if pf.PART_STATE in parts:
            _checkpoint_journal(self.working)
            before = pf.signatures(self.working, self.project.layout)
        result = self.project.save(parts, mesh_may_go=self._mesh_may_go,
                                   **reading)
        self._now_packed(parts, before, turn, at, replacements)
        return result

    def _next_turn(self) -> int:
        with self._state:
            self._turn += 1
            return self._turn

    def _now_packed(self, parts, signature, turn, at, replacements) -> None:
        with self._state:
            for part in parts:
                self._packed[part] = signature.get(part)
            if pf.PART_MESH in parts:
                self._mesh_known_at, self._recovered = replacements, False
            self._elsewhere = None
            if pf.PART_STATE in parts:
                self._state_turn, self._saved_at = turn, at

    def _take_moment(self, *, handoff: bool = False) -> _Moment:
        """DP-7252. Copy the settings and step states aside, with the
        geometry (and, for a Save, the hand-off) that changed."""
        _checkpoint_journal(self.working)
        moment = _Moment(self._moments / secrets.token_hex(8),
                         self._next_turn(), time.time(),
                         pf.signatures(self.working, self.project.layout),
                         replacements=self._replacements)
        with self._state:
            # What the file holds, and what a pack that runs leaves there.
            held = [dict(self._packed)]
            if self._writing is not None:
                held.append({**held[0], **self._writing.signature})
        parts = [pf.PART_STATE] + [
            part for part in (pf.PART_GEOMETRY, pf.PART_RUNS,
                              *((pf.PART_HANDOFF,) if handoff else ()))
            if any((moment.signature.get(part) or ())
                   != (one.get(part) or ()) for one in held)]
        try:
            for part in parts:
                rows, moment.files[part] = [], []
                for name, _size, _mtime in moment.signature.get(part) or ():
                    source = self.working.joinpath(*name.split('/'))
                    try:
                        stat = source.stat()
                        copy = source if _READ_IN_PLACE.match(name) \
                            else _set_aside(source, name, moment.folder)
                    except FileNotFoundError:
                        continue                    # gone since it was listed
                    rows.append((name, stat.st_size, stat.st_mtime_ns))
                    moment.files[part].append((name, copy))
                moment.signature[part] = tuple(rows)
        except OSError as error:
            moment.discard()
            raise pf.ProjectFileError('not_written', (
                f'{self.path.name} could not be saved: '
                f'{error.strerror or error}. The saved file was left as it '
                f'was.')) from error
        for part in (pf.PART_GEOMETRY, pf.PART_HANDOFF, pf.PART_RUNS):
            if part not in parts:                   # not in this pack
                moment.signature.pop(part, None)
        return moment

    def _put_moment(self, moment: _Moment, done=None) -> None:
        """Ask for a background pack of *moment* and the mesh it belongs to,
        in place of the one that was waiting."""
        if moment.asked and not self._replacing:
            moment.keep_mesh(self.working)
        with self._state:
            old, self._moment = self._moment, moment
            self._unsettled = False
            self._want_pack(done)
            if self._packer is None and not self._replacing \
                    and self.project.is_open:
                self._start_packer()
        if old is not None:
            old.discard()

    @property
    def mesh_is_new(self) -> bool:
        """DP-7252. Whether the running command changed the mesh, so that
        :meth:`mesh_finished` is to be told when it has ended."""
        return self._mesh_is_new

    def mesh_changed(self) -> None:
        """DP-7252. The running command changed the mesh. Nothing is packed
        yet: its settings and step states are written when it ends."""
        self._mesh_is_new = True

    def command_began(self) -> None:
        """DP-7252. A command of the case runs. One that changes the mesh
        ends with :meth:`mesh_finished` or :meth:`mesh_given_up`."""
        with self._state:
            if not self._commands:
                self._turn_before = self._turn
            self._commands += 1

    def command_ended(self) -> None:
        with self._state:
            self._commands -= 1

    def mesh_given_up(self) -> None:
        """The command that was changing the mesh failed or was stopped, and
        put the mesh before it back. When that one was still to be packed,
        it is packed now, with the settings that made it: not with the ones
        the failed command ran on."""
        self._mesh_is_new = False
        now = pf.signatures(self.working, self.project.layout).get(
            pf.PART_MESH)
        with self._state:
            if self._moment is None or self._pack_wanted:
                return
            # Sizes and times both: two meshes of as many points have files
            # of the same sizes. One put back keeps the times it had.
            if _mesh_files(now) != _mesh_files(
                    self._moment.signature.get(pf.PART_MESH)):
                return
            self._moment.signature[pf.PART_MESH] = now
            self._want_pack()
            if self._packer is None and not self._replacing \
                    and self.project.is_open:
                self._start_packer()

    def mesh_put_back(self) -> None:
        """DP-8255. The command that ends put an earlier mesh back or took
        the mesh away: an Undo, a Redo, an unlock, Restore previous mesh. That
        mesh was packed at once, in place of the one the person had saved, so
        a Discard could not bring theirs back. It is not packed until they
        save; a pack that was on its way for the mesh in the folder is."""
        with self._state:       # before a pack hears of the mesh put back
            left = self._moment or self._writing
            during = (left is not None and left.asked
                      and left.turn > self._turn_before)
        self._put_back = self._mesh_in_folder()
        self.mesh_given_up()
        if during:
            # A Save made while the command ran is of what it left.
            self._put_moment(self._take_moment(handoff=True).instead_of(left))

    def mesh_finished(self) -> bool:
        """DP-7252. The command that changed the mesh has ended: keep its
        settings and step states as they stand now, and pack them with the
        mesh in the background. Called before the next command of the case
        runs, so no later edit is among them. Whether there was a new mesh to
        pack."""
        self._mesh_is_new = False
        if self.project.reading_only or self._waits_for_save or (  # DP-8598
                self._stands_put_back()):       # DP-8255: no new mesh
            self._unsettled = False
            return False
        coming = self._coming()
        held = {**self._packed, **(coming.signature if coming else {})}
        now = pf.signatures(self.working, self.project.layout)
        # DP-8142. Settings packed too early are packed again beside the mesh
        # they belong to, not because that mesh went.
        again, self._unsettled = (
            self._unsettled and _has_a_mesh(now)
            and not _mesh_only_went(now, held)), False
        if again or _mesh_was_made(now, held):
            self._put_moment(self._moment_of_mesh())
            return True
        with self._state:
            left = self._moment
            if left is None or not left.asked or self._pack_wanted:
                return False
        # A Save whose pack was put off until this command ended.
        self._put_moment(self._take_moment(handoff=True).instead_of(left))
        return True

    def keep_records(self) -> bool:
        """DP-8258. Before an unlock: write what a Close would write without
        a question, the steps done and the checks made since the last pack.
        A Discard after the unlock brought the steps back as they were when
        the mesh was packed, with Generate stale. Whether it was written;
        never when a person has something unsaved, for that is theirs to
        discard, nor beside a pack that still runs."""
        with self._state:
            if (self._packer is not None or self._pack_wanted
                    or self._replacing or self._moment is not None):
                return False
            saved_at = self._saved_at
        if (self._elsewhere is not None or self.notice
                or self.unsaved(records=False)
                or self._waits_for_save or self._holds_unanswered_offer()
                or self.refusal() is not None or self._only_looked_at()):
            return False
        self._pack({pf.PART_STATE} | (set(self.changed_parts()) & {
            pf.PART_GEOMETRY, pf.PART_RUNS}))
        with self._state:
            self._saved_at = saved_at       # nobody saved: nothing new of theirs
            self._unsettled = False
        return True

    def pack_mesh(self) -> bool:
        """Pack the mesh now if it changed, with the settings and step states
        the case has now; whether it was packed."""
        if self.project.reading_only or not self._mesh_differs(self._packed):
            return False
        moment = self._moment_of_mesh()
        try:
            self._write(moment, background=False)
        finally:
            moment.discard()
        return True

    def _leaves_no_mesh(self, moment: _Moment) -> bool:
        """DP-8142. Whether *moment* is not to be written: the mesh of the
        case only went (an unlock, an Undo, a run that was stopped), and
        nobody saved the case without it. The file stays as it was saved,
        with its mesh, and a Discard goes back to that."""
        if moment.without_mesh:
            return False
        now = {**self._packed, **moment.signature}
        return (_mesh_only_went(now, self._packed)
                or not moment.asked and not _has_a_mesh(now))

    def _write(self, moment: _Moment, *, background: bool,
               replacements: int | None = None) -> None:
        known_at = self._replacements if replacements is None else replacements
        parts = [part for part in pf.PARTS
                 if part in moment.files and part != pf.PART_MESH]
        if moment.signature.get(pf.PART_MESH) != self._packed.get(
                pf.PART_MESH):
            parts.append(pf.PART_MESH)
        with self._reading_mesh(background) as read:
            if replacements not in (None, self._replacements):
                raise pf.PackStopped()      # another mesh than the moment's
            if self._leaves_no_mesh(moment):
                raise pf.MeshKept()
            self.project.save(
                tuple(parts), files=moment.files, mesh_read=read,
                keep_mesh=not moment.without_mesh,
                stop=self._mesh_is_replaced if background else None,
                mesh_may_go=self._mesh_may_go)
        self._now_packed(parts, moment.signature, moment.turn, moment.at,
                         known_at)

    def _write_waiting(self) -> bool:
        """The packing thread's one round; whether anything was packed."""
        with self._state:
            if self._replacing:
                raise pf.PackStopped()
            moment, self._moment = self._moment, None
            self._writing, replacements = moment, self._replacements
        try:
            if moment is not None and moment.turn < self._state_turn:
                moment.discard()                # a newer save is in the file
                moment = None
            now = pf.signatures(self.working, self.project.layout).get(
                pf.PART_MESH)
            if moment is None and not self._mesh_differs(self._packed):
                return False
            if moment is not None and moment.holds_its_mesh():
                # DP-9477. A Save, whatever became of the mesh since.
                self._write(moment, background=True, replacements=replacements)
                self._mesh_known_at = moment.replacements
                return True
            if moment is not None:
                moment.files.pop(pf.PART_MESH, None)
            if moment is None or _mesh_files(now) != _mesh_files(
                    moment.signature.get(pf.PART_MESH)):
                with self._state:
                    if self._commands:
                        # Its settings and step states are not all written
                        # yet; the end of the command asks again.
                        self._mesh_is_new = True
                        if self._moment is None:
                            self._moment, moment = moment, None
                        raise _LeftToTheCommand()
                if self._stands_put_back():     # DP-8255: nobody saved it
                    raise pf.MeshKept()
                # The mesh is another one by now: so are its settings.
                newer = self._moment_of_mesh().instead_of(moment)
                if moment is not None:
                    moment.discard()
                moment = newer
                with self._state:
                    # Not when a newer one waits, taken at a command's end.
                    self._writing = moment
                    self._unsettled = self._moment is None
            moment.signature[pf.PART_MESH] = now
            self._write(moment, background=True, replacements=replacements)
            return True
        except pf.PackStopped:
            with self._state:                   # packed after the replacement
                if self._moment is None:
                    self._moment, moment = moment, None
            raise
        finally:
            with self._state:
                self._writing = None
            if moment is not None:
                moment.discard()

    def pack_mesh_in_background(self, done=None) -> bool:
        """Start packing the mesh part on a thread of its own when the mesh
        changed since the last pack (A1). *done(error)* is called on that
        thread when it ends (``error`` None on success). Whether a pack was
        started.

        DP-7265. Asked while a pack runs, or while the mesh is replaced,
        nothing is started and the mesh is packed (again) after that:
        :attr:`pack_waiting` says so, and *done* is told then."""
        if self._waits_for_save:                # DP-8598
            return False
        with self._state:
            if self._packer is not None or self._replacing:
                self._want_pack(done)
                return False
        if not self._mesh_differs(self._packed):
            return False
        with self._state:
            self._want_pack(done)
            if self._packer is not None or self._replacing:
                return False
            self._start_packer()
        return True

    def _want_pack(self, done=None) -> None:
        self._pack_wanted = True
        if done is not None:
            self._pack_listeners.append(done)

    def _start_packer(self) -> None:
        """Called with ``_state`` held and no pack running."""
        thread = threading.Thread(target=self._run_packs,
                                  name='foammesh-mesh-pack', daemon=True)
        self._packer = self._pack_thread = thread
        thread.start()

    def _run_packs(self) -> None:
        """The packing thread: pack until nobody asked for another one."""
        while True:
            with self._state:
                self._pack_wanted = False
            error, stopped, missed, kept = None, False, False, False
            try:
                if self._write_waiting():
                    # Not packed again for this alone: who writes the mesh
                    # may go on for minutes. Its end asks for the next pack.
                    missed = self._mesh_moved_on()
            except pf.PackStopped:
                stopped = True
            except pf.MeshKept:
                kept = True
            except _LeftToTheCommand:
                missed = True
            except BaseException as caught:  # noqa: BLE001 - told to done
                # DP-8142. Its files went while they were read: no fault.
                kept = isinstance(caught.__cause__, FileNotFoundError) \
                    and self.mesh_taken_away
                if not kept:
                    error = caught
                    logger.warning('the mesh was not packed into %s: %s',
                                   self.path.name, caught)
            with self._state:
                self._pack_error, self._pack_missed = error, missed
                self._pack_kept = kept
                if stopped:
                    self._pack_wanted = True
                if self._pack_wanted and not self._replacing \
                        and self.project.is_open:
                    continue
                # Wanted still: the replacement starts it when it is over.
                listeners = []
                if not self._pack_wanted or not self.project.is_open:
                    listeners, self._pack_listeners = self._pack_listeners, []
                    self._pack_wanted = False
                self._packer = None
                self._state.notify_all()
            for listener in listeners:
                try:
                    listener(error)
                except Exception:  # noqa: BLE001 - a listener's own fault
                    logger.exception('mesh pack listener failed')
            return

    def _mesh_moved_on(self) -> bool:
        """DP-7265. Whether the mesh changed while it was packed (the sets a
        quality check writes are not a change of the mesh)."""
        now = pf.signatures(self.working, self.project.layout)
        return _mesh_files(now.get(pf.PART_MESH)) != _mesh_files(
            self._packed.get(pf.PART_MESH))

    @property
    def pack_error(self) -> BaseException | None:
        """Why the last background mesh pack failed; None when it did not."""
        return self._pack_error

    def pack_outcome(self) -> str:
        """DP-7265. What the last mesh pack left in the project file:
        ``packed`` (the mesh of the case), ``no_mesh`` (the case had none,
        so neither has the file), ``changed`` (the mesh changed while it was
        packed, so the next save packs it again), ``kept`` (DP-8142: the case
        has none now, and nobody saved it so: the file has the one it had) or
        ``failed`` (what was there before)."""
        if self._pack_error is not None:
            return 'failed'
        if (self._pack_kept or self._pack_missed) and self.mesh_taken_away:
            return 'kept'
        if self._pack_missed:
            return 'changed'
        return 'packed' if (
            self._packed.get(pf.PART_MESH)
            or _run_mesh_in(self._packed.get(pf.PART_RUNS))) else 'no_mesh'

    def wait_for_pack(self, timeout: float | None = None) -> bool:
        """Wait for a background pack in progress; whether none runs now.
        Save, Close and Export call this first (A1)."""
        until = None if timeout is None else time.monotonic() + timeout
        while True:
            thread = self._pack_thread
            if thread is None or thread is threading.current_thread():
                break
            thread.join(None if until is None
                        else max(0.0, until - time.monotonic()))
            if thread.is_alive():
                break
            if self._pack_thread is thread:      # no other took its place
                break
        return not self.packing

    # -- the mesh is replaced (DP-7230) ---------------------------------- #
    def _mesh_is_replaced(self) -> bool:
        return bool(self._replacing)

    @contextmanager
    def _reading_mesh(self, background: bool):
        """The mesh files are open for a pack. A background pack does not
        start while the mesh is replaced; Close and Save wait for that to
        end, unless they are part of it. Yields what to call once the files
        are closed."""
        me = threading.get_ident()
        own = set(_inside.get())
        with self._state:
            if background and self._replacing:
                raise pf.PackStopped()
            if not self._state.wait_for(
                    lambda: self._replacing <= own,
                    0 if on_loop_thread() else REPLACEMENT_WAIT_SECONDS):
                raise pf.ProjectFileError('mesh_busy', (
                    f'The mesh is still being replaced, so it was not saved '
                    f'into {self.path.name}. Wait for the running step to '
                    f'end, then save again.'))
            self._mesh_readers[me] = self._mesh_readers.get(me, 0) + 1
        reading = [True]

        def read():
            with self._state:
                if reading:
                    reading.clear()
                    self._mesh_readers[me] -= 1
                    if not self._mesh_readers[me]:
                        del self._mesh_readers[me]
                    self._state.notify_all()
        try:
            yield read
        finally:
            read()

    def _mesh_is_read(self, me: int) -> bool:
        return any(thread != me for thread in self._mesh_readers)

    def _begin_replacement(self, replacement) -> None:
        with self._state:
            self._replacing.add(replacement)
            self._replacements += 1

    def _wait_until_unread(self, timeout: float | None = None) -> bool:
        me = threading.get_ident()
        with self._state:
            return self._state.wait_for(
                lambda: not self._mesh_is_read(me), timeout)

    def _end_replacement(self, replacement) -> None:
        with self._state:
            self._replacing.discard(replacement)
            self._state.notify_all()
            if not self._replacing:
                if self._pack_wanted and self._packer is None \
                        and self.project.is_open:
                    self._start_packer()

    def store_handoff(self, source) -> dict:
        """DP-6913. Keep the hand-off file *source* (Export → FoamMesh
        file) as this file's ``handoff`` part: its entries replace
        ``foammesh/handoff/`` of the working folder, then that part alone is
        packed. Answers ``{part, entries, path}``. When the part cannot be
        packed the folder goes back to what the file still holds."""
        self.wait_for_pack()
        if not self.holds_the_mesh():           # DP-8325: never beside it
            if not self._saves_whole:
                raise pf.ProjectFileError('mesh_not_saved',
                                          self.mesh_not_saved)
            self.save(include_mesh=True)
        mesh = self._mesh_now()
        with _handoff_in(self.working, source) as entries:
            self._pack((pf.PART_HANDOFF,))
        self._handoff_mesh = mesh
        return {'part': pf.PART_HANDOFF, 'entries': entries,
                'path': str(self.path)}

    def holds_the_mesh(self) -> bool:
        """DP-8325. Whether the file holds the mesh the case has now. After
        an Undo, a Redo, a Restore or a change of mesher it holds the saved
        one until a Save, and an export must not lie beside that."""
        return not (self._mesh_moved_on() or self._earlier_than(self._packed))

    def takes_an_export(self) -> bool:
        """Whether an export would be refused for the mesh in the file; not
        known, so not refused, while a pack is on its way."""
        return (self._saves_whole or self.packing or self.pack_waiting
                or self.holds_the_mesh())

    @contextmanager
    def saving_whole(self):
        """DP-8325. An export that is part of a Save of the whole case (Save
        and Open in FoamFlow on the Export page): the mesh is saved with it,
        and nothing is when the export is refused."""
        self._saves_whole = True
        try:
            yield
        finally:
            self._saves_whole = False

    @property
    def mesh_not_saved(self) -> str:
        return (f'{self.path.name} still holds the mesh it was last saved '
                f'with, not the mesh the case has now. Save the case, then '
                f'export again.')

    def _moment_of_mesh(self) -> _Moment:
        """DP-8325. The moment of a mesh about to be packed. The export of
        the mesh before it lay beside it in the file until the next Save."""
        self._set_aside = self.drop_stale_handoff() or self._set_aside
        return self._take_moment(handoff=True)

    def _mesh_now(self):
        return _mesh_identity(self.working, pf.signatures(
            self.working, self.project.layout).get(pf.PART_MESH))

    @property
    def has_handoff(self) -> bool:
        """Whether the folder holds a FoamMesh hand-off."""
        return (self.working / HANDOFF_FOLDER).is_dir()

    def drop_stale_handoff(self) -> bool:
        """DP-7037 (user, 2026-12-12: drop it, keeping one old copy).
        When the mesh changed since the hand-off was exported, the hand-off
        moves to ``foammesh/handoff_previous/`` in place of the copy kept
        there before (the older ones go), so the next save leaves FoamFlow
        no hand-off of a mesh the case no longer has, and the last one is
        still in the file. Whether it moved."""
        if not self.has_handoff or self._mesh_now() == self._handoff_mesh:
            return False
        previous = self.working / PREVIOUS_HANDOFF_FOLDER
        shutil.rmtree(previous, ignore_errors=True)
        replace_retrying(self.working / HANDOFF_FOLDER, previous)
        logger.info('the FoamMesh export in %s was set aside: the mesh '
                    'changed since it was exported', self.path.name)
        return True

    # -- the doors ------------------------------------------------------- #
    def save(self, *, include_mesh: bool = False) -> dict:
        """File → Save: the state part, and the geometry and hand-off parts
        when they changed. Answers :meth:`answer`, ``parts`` and
        ``without_mesh``: whether the save a pack is going to write has none;
        None when it is written already.

        DP-7252. A mesh that changed is packed together with them, in one
        write: the file never holds these settings beside another mesh. That
        is done in the background (or here, with *include_mesh*: Close, Save
        as), and so is a Save made while a pack runs; until it is done the
        working folder holds what was saved, and a crash offers it for
        recovery.

        A save that would write over somebody else's change, or replace the
        file by less than it holds, is refused (:meth:`refusal`); what the
        person chose is :meth:`save_over` or :meth:`save_beside`."""
        if include_mesh:
            self.wait_for_pack()
        refused = self.refusal()
        if refused is not None:
            raise refused
        dropped = self.drop_stale_handoff() or self._set_aside
        self._set_aside = False
        self._waits_for_save = False
        changed = set(self.changed_parts())
        without = None
        if not include_mesh and (self._mesh_differs(self._packed)
                                 or self.packing or self.pack_waiting):
            moment = self._take_moment(handoff=True)
            moment.asked = True
            # DP-8142. In the middle of a replacement it is only away.
            now = {**self._packed, **moment.signature}
            moment.without_mesh = not self._replacing and (
                not _has_a_mesh(now) or _mesh_only_went(now, self._packed))
            without = moment.without_mesh
            self._put_moment(moment)
            written = self.project.parts()
        else:
            parts = {pf.PART_STATE} | (changed & {
                pf.PART_GEOMETRY, pf.PART_HANDOFF, pf.PART_MESH,
                pf.PART_RUNS})
            written = self._pack(parts)
        answer = self.answer()
        answer['parts'] = written
        answer['handoff_set_aside'] = dropped
        answer['without_mesh'] = without
        return answer

    def save_as(self, destination) -> Path:
        """Save as the next version: this file is saved whole (the mesh
        too, if it was not packed yet), then written afresh as *destination*
        with its own id. This session stays on its own file."""
        destination = Path(destination)
        if destination.exists():
            raise pf.ProjectFileError(
                'already_exists',
                f'{destination.name} is already there, so it was not '
                f'written over.')
        refused = self.refusal()
        if refused is not None and refused.code in (
                'file_missing', 'opened_read_only', 'not_written'):
            self.wait_for_pack()                     # DP-8920, DP-9139
            self.drop_stale_handoff()
            return self.save_beside(destination)
        self.save(include_mesh=True)
        self.project.save((), destination=destination)
        return destination

    def close(self, *, save: bool = True, remove: bool = True) -> None:
        """Close the file. With *save* every changed part is packed first
        (the mesh too). With *remove* the working folder goes; without, it
        stays as a leftover the next start offers to recover (a close that
        chose not to save)."""
        running = self.packing or self.pack_waiting
        self.wait_for_pack()
        # DP-7253. The person was told that the mesh being packed is kept, so
        # when that pack fails the folder stays, whatever they chose.
        failed = self._pack_error if running and not save else None
        remove = remove and failed is None
        # DP-7231. Unsaved changes from a crash that nobody has answered for
        # are only in the working folder: it stays, and is offered again.
        remove = remove and not self._holds_unanswered_offer()
        # DP-7459. Nothing of the person's is to be written: a file changed
        # outside meanwhile stays as it is. DP-7797: so does one that lacks
        # its last save, or the next open would not say so any more. DP-7987:
        # and so does the file of a case that was only looked at.
        if save and not self.unsaved() and (
                self._elsewhere is not None or self.notice
                or self.refusal() is not None or self._only_looked_at()):
            save = False
        saved = False
        try:
            if save:
                self.save(include_mesh=True)
            saved = True
        finally:
            # A pack that failed never removes the folder: it is the only
            # copy of the unsaved work, offered for recovery next time.
            self.project.close(remove=remove and saved)
            if not self.project.reading_only:               # DP-9139
                open_note.release(self.project.path)
            shutil.rmtree(self._moments, ignore_errors=True)
            _forget(self)
        if failed is not None:
            raise failed

    @property
    def exports_moved(self) -> list:
        """DP-7969. Where the close put what had been exported into the
        working folder, which is removed: beside the project file."""
        return list(self.project.exports_moved)

    def let_left_go(self) -> None:
        """DP-7476. Remove the folder a close kept: what it holds is in the
        next version now. One that may hold the only copy of anything
        stays."""
        if (not self.project.is_open and self._pack_error is None
                and not self._holds_unanswered_offer()):
            pf.discard_leftover(self.project.home,
                                self.project.exports_moved)

    def _holds_unanswered_offer(self) -> bool:
        from foammesh.core.project.journal import offer_files
        from foammesh.core.project.typed_file import offered_in
        return any(offer_files(folder) or offered_in(folder) for folder in
                   (self.working, self.working / 'foammesh'))


# --------------------------------------------------------------------------- #
# The open files of this process
# --------------------------------------------------------------------------- #

_lock = threading.RLock()
_by_working: dict[str, FileSession] = {}


def _remember(session: FileSession) -> FileSession:
    with _lock:
        _by_working[_key(session.working)] = session
    return session


def _forget(session: FileSession) -> None:
    with _lock:
        for key, held in list(_by_working.items()):
            if held is session:
                del _by_working[key]


def session_for(path) -> FileSession | None:
    """The open file whose working folder, or whose file, is *path*. Asked on
    the window's thread, so a share is known by its text alone (DP-7472);
    :func:`session_of_file` also knows a file by another name of its share."""
    if not path:
        return None
    key = shares.same_text(path)
    return _held_at(key) or (
        None if shares.on_share(path) else _held_at(_key(path)))


def session_of_file(path) -> FileSession | None:
    """:func:`session_for`, asking a share too for the file it holds by that
    name: not for the window's thread."""
    return session_for(path) or _held_at(_key(path))


def _held_at(key: str) -> FileSession | None:
    with _lock:
        held = _by_working.get(key)
        if held is not None:
            return held
        for session in _by_working.values():
            if key in session.names:
                return session
    return None


#: DP-9231. The name of a case being written before its file is there, by
#: its working folder, which has only the first letters of it.
_staged: dict[str, str] = {}


def case_name(path) -> str:
    """DP-8183. The name of the case at *path*: that of its project file,
    when it has one; its working folder has only the first letters.
    DP-9012. *path* may also be the OpenFOAM case in the working folder."""
    held = session_for(path)
    if held is None and Path(path).name == 'case':
        held = session_for(Path(path).parent)
    if held is not None:
        return held.version
    return _staged.get(shares.same_text(path), Path(path).name)


def file_of(working) -> Path | None:
    """The project file the working folder *working* belongs to."""
    session = session_for(working)
    return None if session is None else session.path


def recent_path(case) -> Path | None:
    """DP-8547. What a list of recent cases names for the case at *case*: its
    project file, the folder of a case that has none, or None for a working
    folder whose file is not open (yet, or any more): it cannot be opened."""
    from .project import is_working_folder
    file = file_of(case)
    if file is not None:
        return file
    return None if is_working_folder(case) else Path(case)


def open_sessions() -> list[FileSession]:
    with _lock:
        return list(_by_working.values())


def next_beside(path) -> Path:
    """DP-7459. The next version's file beside the project file *path*."""
    from . import project as projects
    path = Path(path)
    model, number = projects.parse_version(path.stem) or (path.stem, 1)
    project = projects.project_of_version(path)
    if project is not None:
        return projects.next_version(project, model)
    while True:
        number += 1
        beside = path.with_name(f'{model}-v{number}{path.suffix}')
        if not beside.exists():
            return beside


def _who(held: dict) -> str:
    since = pf._since(held['since'])
    return (f"{held['user'] or 'another user'} on {held['computer']}"
            f"{' ' + since if since else ''}")


def open_elsewhere(path, work_root=None) -> pf.ProjectFileError | None:
    """DP-9139. Who else has the project file *path* open, as the refusal an
    open is answered with; None when nobody does, and when it is this
    Windows user on this PC, which :func:`project_file.open_project`
    refuses itself."""
    if session_of_file(path) is not None \
            or pf.lock_owner(path, chosen_work_root(work_root)) is not None:
        return None
    held = open_note.holder(path)
    if held is None:
        return None
    return pf.ProjectFileError('open_elsewhere', (
        f'{Path(path).name} is open in FoamMesh by {_who(held)}. Two that '
        f'save into one file lose each other\'s work.'), path=str(path),
        **held, can_take_over=not held['same_computer'])


def open_file(path, *, work_root=None, leftover: str = pf.LEFTOVER_REFUSE,
              working=None, read_only: bool = False,
              take_over: bool = False) -> FileSession:
    """Open the project file *path* into its working folder (or answer the
    session already open on it in this process). Refusals are
    ``ProjectFileError`` with the reason: ``already_open`` (another
    FoamMesh), ``leftover_working_folder`` (recover or discard it first),
    ``not_a_project_file`` (a hand-off), ``damaged`` and the rest. *working*
    is that of :func:`project_file.open_project`."""
    held = session_of_file(path)
    if held is not None and held.project.is_open:
        held.names.add(shares.same_text(path))
        return held
    # DP-9139. Asked before the file is unpacked.
    other = open_elsewhere(path, work_root)
    if other is not None and not read_only and not (
            take_over and other.details['can_take_over']):
        raise other
    project = pf.open_project(path, work_root=chosen_work_root(work_root),
                              leftover=leftover, working=working)
    if read_only:
        whose = ('' if other is None else
                 f', because {_who(other.details)} has it open')
        project.reading_only = (
            f'{project.path.name} was opened for reading only{whose}. Nothing '
            f'was saved into it. Use File\u00a0\u2192\u00a0Save case as to '
            f'keep your changes in a file of their own.')
    try:
        # DP-7757. Before what the file holds is looked at: a case written
        # without the window is not a changed one for being completed.
        sidecar.complete(project.working)
    except Exception:  # noqa: BLE001 - the open of the case says what is wrong
        logger.warning('the case in %s keeps its older layout',
                       project.working, exc_info=True)
    session = FileSession(project)
    session.names.add(shares.same_text(path))
    return _remember(session)


def staging_folder(destination, *, work_root=None) -> Path:
    """The working folder a new project file *destination* will have; the
    case is written there first, then packed into the file (Save case, New).
    A leftover there whose file was never written is removed; where another
    program is still in it, the case goes beside it (DP-7456). The folder it
    goes into is made; ``no_working_folder`` is raised when it cannot be
    (DP-7792)."""
    work_root = chosen_work_root(work_root)
    folder = pf.working_folder_for(destination, work_root)
    if not Path(destination).exists() \
            and pf.lock_owner(destination, work_root) is None:
        pf.remove_left(destination, work_root)
        folder = pf.free_folder(folder)
        try:
            folder.parent.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise pf.no_working_folder(folder.parent, error) from error
    _staged[shares.same_text(folder)] = Path(destination).stem
    return folder


def create_file(destination, folder, *, work_root=None,
                from_foamcad: bool = False, stop=None,
                committing=None) -> FileSession:
    """Pack the case folder *folder* (made by :func:`staging_folder`) as the
    new project file *destination*, and open it on that folder: the case
    stays where it is and becomes the file's working folder. *stop* and
    *committing* are those of :func:`project_file.create`."""
    destination = Path(destination)
    folder = Path(folder)
    work_root = chosen_work_root(work_root)
    _checkpoint_journal(folder)
    pf.create(destination, folder, from_foamcad=from_foamcad, stop=stop,
              committing=committing)
    home = pf.work_home(destination, work_root)
    try:
        inside = folder.resolve().relative_to(home.resolve())
    except ValueError:
        # Not in its place: the file opens afresh into its own folder.
        return open_file(destination, work_root=work_root)
    return open_file(destination, work_root=work_root,
                     leftover=pf.LEFTOVER_ADOPT, working=home / inside)


def discard_staging(destination, *, work_root=None) -> None:
    """Remove what :func:`staging_folder` left for a file that was not
    written."""
    if Path(destination).exists():
        return
    work_root = chosen_work_root(work_root)
    home = pf.work_home(destination, work_root)
    if pf.lock_owner(destination, work_root) is None:
        pf.discard_unwritten(home, destination)


def write_new_version(destination, write, *, project=None,
                      work_root=None, stop=None, committing=None) -> Path:
    """DP-6912. Make the version file *destination* from a case that
    ``write(folder)`` writes into its working folder (a copy, an import
    into a copy), record *project* there, pack it and close it again. The
    file is answered; on any failure nothing is left behind."""
    from . import project as projects
    destination = Path(destination)
    if destination.exists():
        raise pf.ProjectFileError(
            'already_exists', f'{destination.name} is already there, so it '
                              f'was not written over.')
    folder = staging_folder(destination, work_root=work_root)
    try:
        write(folder)
        if project is not None:
            projects.record_project(folder, project)
        session = create_file(destination, folder, work_root=work_root,
                              stop=stop, committing=committing)
    except BaseException:
        discard_failed_create(destination, work_root=work_root)
        raise
    session.close(save=False, remove=True)
    return destination


def discard_failed_create(destination, *, work_root=None) -> None:
    """DP-6914. A new version whose file could not be made (File → New):
    its working folder goes, whether or not the file was half made. A file
    that was written stays; it holds the case."""
    held = session_for(destination)
    if held is not None:
        held.close(save=False, remove=True)
        return
    work_root = chosen_work_root(work_root)
    if pf.lock_owner(destination, work_root) is None:
        pf.discard_unwritten(pf.work_home(destination, work_root),
                             destination)


def close_file(working, *, save: bool = True, remove: bool = True) -> bool:
    """Close the open file of *working*; whether there was one."""
    session = session_for(working)
    if session is None:
        return False
    session.close(save=save, remove=remove)
    return True


def store_handoff(working, source) -> dict | None:
    """DP-6913. Keep the hand-off *source* as the ``handoff`` part of the
    project file the case at *working* belongs to; None for an untitled
    case (it has no project file)."""
    session = session_for(working)
    return None if session is None else session.store_handoff(source)


def create_with_handoff(destination, working, source) -> dict:
    """DP-7036. A case folder that has no project file (the command line)
    is packed as the new project file *destination* with the hand-off
    *source* in it. The case stays the folder it is."""
    _checkpoint_journal(Path(working))
    with _handoff_in(working, source) as entries:
        pf.create(destination, working)
    shutil.rmtree(Path(working) / HANDOFF_FOLDER, ignore_errors=True)
    return {'part': pf.PART_HANDOFF, 'entries': entries,
            'path': str(destination)}


def wait_for_pack(path, timeout: float | None = None) -> bool:
    """Wait for the background mesh pack of the case at *path*, if it has
    one (Export waits here); whether none runs now."""
    session = session_for(path)
    return True if session is None else session.wait_for_pack(timeout)


class mesh_replacement:  # noqa: N801 - read as the statement it is
    """DP-7230. The one guard around every delete or swap of a case's mesh.

    The background pack of the project file reads ``constant/polyMesh``, and
    Windows refuses to delete or rename what is open. Inside ::

        async with mesh_replacement(case_path):   # on the event loop
            ...
        with mesh_replacement(case_path):         # on a worker thread
            ...

    no pack has the mesh open and none starts. A pack that was reading is
    stopped at its next block (the file stays as it was) and the mesh is
    packed when the outermost replacement ends, whether it went well, failed
    or was cancelled.

    It is a count, not a lock: it nests, on one thread or across threads,
    and two cases never wait for each other. A case with no project file
    open has nothing to wait for. ``async with`` waits on a worker thread;
    the plain ``with`` waits where it is, and on a thread that runs an event
    loop only for ``LOOP_WAIT_SECONDS``. A Save or Close made inside it goes
    through at once.
    """

    def __init__(self, case_path):
        self._path = case_path
        self._session: FileSession | None = None

    def _begin(self) -> bool:
        """Register; whether a reader must be waited for."""
        session = session_for(self._path)
        if session is None:
            return False
        session._begin_replacement(self)
        self._session = session
        _inside.set(_inside.get() + (self,))
        return not session._wait_until_unread(0)

    def _end(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            _inside.set(tuple(one for one in _inside.get()
                              if one is not self))
            session._end_replacement(self)

    def __enter__(self) -> 'mesh_replacement':
        # DP-7381. The mesh may also be being read ahead for a page.
        reading = mesh_guard.begin_replacing(self._path)
        try:
            if reading and not mesh_guard.stop_reading(
                    self._path, LOOP_WAIT_SECONDS if on_loop_thread()
                    else None):
                logger.warning('the mesh of %s is still being read while it '
                               'is replaced', self._path)
            if self._begin() and not self._session._wait_until_unread(
                    LOOP_WAIT_SECONDS if on_loop_thread() else None):
                logger.warning('the mesh of %s is still being read while it '
                               'is replaced', self._path)
        except BaseException:
            self._leave()
            raise
        return self

    def _leave(self) -> None:
        self._end()
        mesh_guard.end_replacing(self._path)

    def __exit__(self, *_exc) -> None:
        self._leave()

    async def __aenter__(self) -> 'mesh_replacement':
        reading = mesh_guard.begin_replacing(self._path)
        try:
            if reading:
                await asyncio.to_thread(
                    mesh_guard.stop_reading, self._path)
            if self._begin():
                await asyncio.to_thread(self._session._wait_until_unread)
        except BaseException:
            self._leave()
            raise
        return self

    async def __aexit__(self, *_exc) -> None:
        self._leave()


# --------------------------------------------------------------------------- #
# What a door is asked to open
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class OpenTarget:
    """What *path* is, for the Open, Recent and ``--open`` doors.

    ``kind`` is ``project_file``, ``handoff`` (a mesh-only file of an earlier
    build: opened as a new untitled case with its mesh), ``working_folder``
    (of a file open here), ``scratch`` (an untitled case), ``folder_case``
    (refused, A5), ``missing`` or ``other`` (a ``.foammesh`` that cannot be
    read, or a file of another kind). ``refusal`` is the one-line reason a door
    gives when it does not open it.
    """

    kind: str
    path: Path
    refusal: str = ''


def _classify_foammesh(path: Path) -> OpenTarget:
    """DP-7036. What the ``.foammesh`` at *path* is, read from its contents:
    a project file, a mesh-only file, or why it can be neither."""
    if pf.is_project_file(path):
        return OpenTarget('project_file', path)
    from foammesh.core.import_export import foammesh_import
    try:
        described = foammesh_import.describe_handoff(path)
    except foammesh_import.FoamMeshExportError as error:
        return OpenTarget('other', path, {
            'not_a_foammesh_file': (
                f'{path.name} is empty, so it was not opened.'
                if not path.stat().st_size else
                f'{path.name} is not a FoamMesh project. It has the '
                f'.foammesh ending, but another program wrote it or it was '
                f'cut short.'),
            'damaged': (
                f'{path.name} is damaged or was changed outside FoamMesh, so '
                f'it was not opened.'),
        }.get(error.code, error.message))
    if described['target'] != 'openfoam':
        from foammesh.core.import_export.foammesh_export import (
            su2_pipeline_text)
        return OpenTarget('other', path, su2_pipeline_text(path.name))
    return OpenTarget('handoff', path)


def classify_open_target(path) -> OpenTarget:
    path = Path(str(path)).expanduser()
    if is_project_file_path(path):
        if not path.is_file():
            return OpenTarget('missing', path, (
                f'{path} is no longer there. It has been moved, renamed or '
                f'deleted since it was last opened.'))
        return _classify_foammesh(path)
    if session_for(path) is not None:
        return OpenTarget('working_folder', path)
    try:
        from .scratch import is_scratch_case
        if path.is_dir() and is_scratch_case(path):
            return OpenTarget('scratch', path)
    except Exception:  # noqa: BLE001 - not a scratch case, then
        pass
    if path.is_dir():
        return OpenTarget('folder_case', path,
                          FOLDER_CASE_REFUSED.format(name=path.name))
    if not path.exists():
        return OpenTarget('missing', path, (
            f'{path} is no longer there. It has been moved, renamed or '
            f'deleted since it was last opened.'))
    return OpenTarget('other', path, (
        f'{path.name} is not a FoamMesh project file (.foammesh), so it was '
        f'not opened.'))


# --------------------------------------------------------------------------- #
# Leftover working folders (Plan 35's recovery, pointed here)
# --------------------------------------------------------------------------- #

def leftovers(work_root=None) -> list[pf.WorkInfo]:
    """The working folders nobody holds: a crash, or a close that did not
    save. Offered for recovery at start."""
    return pf.leftover_working_folders(chosen_work_root(work_root))


def remove_closed_folders(opening=None, *, work_root=None) -> None:
    """DP-8493. The housekeeping of a start: working folders marked closed go.
    The one of *opening*, the file the window is started on, is left to its
    opening."""
    root = chosen_work_root(work_root)
    keep = [] if opening is None else [pf.work_home(opening),
                                       pf.work_home(opening, root)]
    pf.remove_closed_folders(root, keep)


def recover(info: pf.WorkInfo, *, work_root=None) -> FileSession:
    """Open the leftover *info* as it was left and pack it whole into its
    file; the file stays open on it."""
    project = pf.recover(info, work_root=work_root)
    return _remember(FileSession(project))


def discard_leftover(info: pf.WorkInfo) -> bool:
    return pf.discard_leftover(info.home)


__all__ = [
    'FOLDER_CASE_REFUSED', 'FileSession', 'OpenTarget', 'SUFFIX',
    'classify_open_target', 'close_file', 'create_file',
    'create_with_handoff', 'discard_leftover',
    'discard_staging', 'file_of', 'is_project_file_path', 'leftovers',
    'mesh_replacement', 'open_file', 'open_sessions', 'recover',
    'session_for', 'session_of_file', 'staging_folder', 'wait_for_pack', 'work_root',
]
