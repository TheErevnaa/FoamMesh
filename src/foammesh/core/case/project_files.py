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

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import threading

from . import project_file as pf

logger = logging.getLogger(__name__)

SUFFIX = pf.SUFFIX
#: The event journal of a case; its write-ahead log is folded back into it
#: before the state part is packed (the ``-wal`` file is not packed).
JOURNAL = Path('foammesh') / 'event_journal.sqlite3'
#: DP-6913. The last FoamMesh hand-off exported from the case, as its
#: entries: the ``handoff`` part of the project file, which FoamFlow reads.
HANDOFF_FOLDER = Path('foammesh') / 'handoff'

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


class FileSession:
    """One open project file: its :class:`project_file.OpenProject`, what
    each part held when it was last packed, and the background mesh pack."""

    def __init__(self, project: pf.OpenProject):
        self.project = project
        self._packed = pf.signatures(project.working, project.layout)
        self._state = threading.Lock()
        self._packer: threading.Thread | None = None
        self._pack_error: BaseException | None = None

    # -- facts ----------------------------------------------------------- #
    @property
    def path(self) -> Path:
        return self.project.path

    @property
    def working(self) -> Path:
        return self.project.working

    @property
    def version(self) -> str:
        """The file's name without ``.foammesh`` (``<model>-vN``)."""
        return self.path.stem

    @property
    def packing(self) -> bool:
        packer = self._packer
        return packer is not None and packer.is_alive()

    def changed_parts(self) -> tuple[str, ...]:
        """The parts whose files differ from what was last packed."""
        now = pf.signatures(self.working, self.project.layout)
        return tuple(part for part in pf.PARTS
                     if now.get(part) != self._packed.get(part))

    @property
    def mesh_packed(self) -> bool:
        """False while a background pack runs or the mesh changed since the
        last one; True when the file holds the mesh the folder holds."""
        if self.packing:
            return False
        return pf.PART_MESH not in self.changed_parts()

    def answer(self) -> dict:
        """What Save, Save case and Save as answer (Plan 54 11.6)."""
        return {'path': str(self.path), 'working_folder': str(self.working),
                'mesh_packed': self.mesh_packed}

    # -- packing --------------------------------------------------------- #
    def _pack(self, parts) -> dict:
        parts = tuple(part for part in pf.PARTS if part in set(parts))
        before = pf.signatures(self.working, self.project.layout)
        if pf.PART_STATE in parts:
            _checkpoint_journal(self.working)
            before = pf.signatures(self.working, self.project.layout)
        result = self.project.save(parts)
        with self._state:
            for part in parts:
                self._packed[part] = before.get(part)
        return result

    def pack_mesh(self) -> bool:
        """Pack the mesh part now if it changed; whether it was packed."""
        if pf.PART_MESH not in self.changed_parts():
            return False
        self._pack((pf.PART_MESH,))
        return True

    def pack_mesh_in_background(self, done=None) -> bool:
        """Start packing the mesh part on a thread of its own when the mesh
        changed since the last pack (A1). *done(error)* is called on that
        thread when it ends (``error`` None on success). Whether a pack was
        started."""
        with self._state:
            if self._packer is not None and self._packer.is_alive():
                return False
        if pf.PART_MESH not in self.changed_parts():
            return False

        def run():
            error = None
            try:
                self.pack_mesh()
            except BaseException as caught:  # noqa: BLE001 - told to done
                error = caught
                logger.warning('the mesh was not packed into %s: %s',
                               self.path.name, caught)
            self._pack_error = error
            if done is not None:
                try:
                    done(error)
                except Exception:  # noqa: BLE001 - a listener's own fault
                    logger.exception('mesh pack listener failed')

        thread = threading.Thread(target=run, name='foammesh-mesh-pack',
                                  daemon=True)
        with self._state:
            self._packer = thread
        thread.start()
        return True

    def wait_for_pack(self, timeout: float | None = None) -> bool:
        """Wait for a background pack in progress; whether none runs now.
        Save, Close and Export call this first (A1)."""
        packer = self._packer
        if packer is not None and packer is not threading.current_thread():
            packer.join(timeout)
        return not self.packing

    def store_handoff(self, source) -> dict:
        """DP-6913. Keep the hand-off file *source* (Export → FoamMesh
        file) as this file's ``handoff`` part: its entries replace
        ``foammesh/handoff/`` of the working folder, then that part alone is
        packed. Answers ``{part, entries, path}``."""
        from foammesh.core.import_export.foammesh_file import FoamMeshFile
        self.wait_for_pack()
        folder = self.working / HANDOFF_FOLDER
        fresh = folder.with_name(folder.name + '.new')
        shutil.rmtree(fresh, ignore_errors=True)
        try:
            with FoamMeshFile(source) as handoff:
                written = handoff.extract_tree('', fresh)
            shutil.rmtree(folder, ignore_errors=True)
            os.replace(fresh, folder)
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
        self._pack((pf.PART_HANDOFF,))
        return {'part': pf.PART_HANDOFF, 'entries': len(written),
                'path': str(self.path)}

    # -- the doors ------------------------------------------------------- #
    def save(self, *, include_mesh: bool = False) -> dict:
        """File → Save: the state part, and the geometry and hand-off parts
        when they changed. A mesh that changed is packed in the background
        (or here, with *include_mesh*: Close, Save as). Waits for a pack in
        progress first. Answers :meth:`answer` and ``parts``."""
        self.wait_for_pack()
        changed = set(self.changed_parts())
        parts = {pf.PART_STATE} | (changed & {pf.PART_GEOMETRY,
                                              pf.PART_HANDOFF})
        if include_mesh and pf.PART_MESH in changed:
            parts.add(pf.PART_MESH)
        written = self._pack(parts)
        if not include_mesh and pf.PART_MESH in changed:
            self.pack_mesh_in_background()
        answer = self.answer()
        answer['parts'] = written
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
        self.save(include_mesh=True)
        self.project.save((), destination=destination)
        return destination

    def close(self, *, save: bool = True, remove: bool = True) -> None:
        """Close the file. With *save* every changed part is packed first
        (the mesh too). With *remove* the working folder goes; without, it
        stays as a leftover the next start offers to recover (a close that
        chose not to save)."""
        self.wait_for_pack()
        saved = False
        try:
            if save:
                self.save(include_mesh=True)
            saved = True
        finally:
            # A pack that failed never removes the folder: it is the only
            # copy of the unsaved work, offered for recovery next time.
            self.project.close(remove=remove and saved)
            _forget(self)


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
    """The open file whose working folder, or whose file, is *path*."""
    if not path:
        return None
    key = _key(path)
    with _lock:
        held = _by_working.get(key)
        if held is not None:
            return held
        for session in _by_working.values():
            if _key(session.path) == key:
                return session
    return None


def file_of(working) -> Path | None:
    """The project file the working folder *working* belongs to."""
    session = session_for(working)
    return None if session is None else session.path


def open_sessions() -> list[FileSession]:
    with _lock:
        return list(_by_working.values())


def open_file(path, *, work_root=None, leftover: str = pf.LEFTOVER_REFUSE
              ) -> FileSession:
    """Open the project file *path* into its working folder (or answer the
    session already open on it in this process). Refusals are
    ``ProjectFileError`` with the reason: ``already_open`` (another
    FoamMesh), ``leftover_working_folder`` (recover or discard it first),
    ``not_a_project_file`` (a hand-off), ``damaged`` and the rest."""
    held = session_for(path)
    if held is not None and held.project.is_open:
        return held
    project = pf.open_project(path, work_root=work_root, leftover=leftover)
    return _remember(FileSession(project))


def staging_folder(destination, *, work_root=None) -> Path:
    """The working folder a new project file *destination* will have; the
    case is written there first, then packed into the file (Save case, New).
    A leftover there whose file was never written is removed."""
    folder = pf.working_folder_for(destination, work_root)
    if folder.exists() and not Path(destination).exists():
        held = pf.lock_owner(destination, work_root)
        if held is None:
            shutil.rmtree(folder.parent, ignore_errors=True)
    return folder


def create_file(destination, folder, *, work_root=None,
                from_foamcad: bool = False) -> FileSession:
    """Pack the case folder *folder* (made by :func:`staging_folder`) as the
    new project file *destination*, and open it on that folder: the case
    stays where it is and becomes the file's working folder."""
    destination = Path(destination)
    folder = Path(folder)
    _checkpoint_journal(folder)
    pf.create(destination, folder, from_foamcad=from_foamcad)
    if _key(folder) != _key(pf.working_folder_for(destination, work_root)):
        # Not in its place: the file opens afresh into its own folder.
        return open_file(destination, work_root=work_root)
    return open_file(destination, work_root=work_root,
                     leftover=pf.LEFTOVER_ADOPT)


def discard_staging(destination, *, work_root=None) -> None:
    """Remove what :func:`staging_folder` left for a file that was not
    written."""
    if Path(destination).exists():
        return
    home = pf.work_home(destination, work_root)
    if pf.lock_owner(destination, work_root) is None:
        shutil.rmtree(home, ignore_errors=True)


def write_new_version(destination, write, *, project=None,
                      work_root=None) -> Path:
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
        session = create_file(destination, folder, work_root=work_root)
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
    if pf.lock_owner(destination, work_root) is None:
        shutil.rmtree(pf.work_home(destination, work_root), ignore_errors=True)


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


def wait_for_pack(path, timeout: float | None = None) -> bool:
    """Wait for the background mesh pack of the case at *path*, if it has
    one (Export waits here); whether none runs now."""
    session = session_for(path)
    return True if session is None else session.wait_for_pack(timeout)


# --------------------------------------------------------------------------- #
# What a door is asked to open
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class OpenTarget:
    """What *path* is, for the Open, Recent and ``--open`` doors.

    ``kind`` is ``project_file``, ``handoff`` (a FoamFlow/SU2Flow hand-off,
    imported with the mesh-import door), ``working_folder`` (of a file open
    here), ``scratch`` (an untitled case), ``folder_case`` (refused, A5),
    ``missing`` or ``other``. ``refusal`` is the one-line reason a door
    gives when it does not open it.
    """

    kind: str
    path: Path
    refusal: str = ''


#: DP-6970. Why a hand-off is not opened as a project, and where it goes.
HANDOFF_REFUSED = (
    '{name} is a mesh hand-off for FoamFlow or SU2Flow, not a FoamMesh '
    'project. To bring its mesh into a case, open or create the case, then '
    'choose File → Import → Mesh… and the row "FoamMesh hand-off '
    '(.foammesh)" in Load mesh.')


def classify_open_target(path) -> OpenTarget:
    path = Path(str(path)).expanduser()
    if is_project_file_path(path):
        if not path.is_file():
            return OpenTarget('missing', path, (
                f'{path} is no longer there. It has been moved, renamed or '
                f'deleted since it was last opened.'))
        if pf.is_project_file(path):
            return OpenTarget('project_file', path)
        # DP-6970. The sentence names the control that exists: File →
        # Import → Mesh… (the Load mesh list), row "FoamMesh hand-off
        # (.foammesh)". It said "Import FoamMesh hand-off", which is no
        # control's name.
        return OpenTarget('handoff', path, HANDOFF_REFUSED.format(
            name=path.name))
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
    return pf.leftover_working_folders(work_root)


def recover(info: pf.WorkInfo, *, work_root=None) -> FileSession:
    """Open the leftover *info* as it was left and pack it whole into its
    file; the file stays open on it."""
    project = pf.recover(info, work_root=work_root)
    return _remember(FileSession(project))


def discard_leftover(info: pf.WorkInfo) -> bool:
    return pf.discard_leftover(info.home)


__all__ = [
    'FOLDER_CASE_REFUSED', 'HANDOFF_REFUSED', 'FileSession', 'OpenTarget', 'SUFFIX',
    'classify_open_target', 'close_file', 'create_file', 'discard_leftover',
    'discard_staging', 'file_of', 'is_project_file_path', 'leftovers',
    'open_file', 'open_sessions', 'recover', 'session_for', 'staging_folder',
    'wait_for_pack', 'work_root',
]
