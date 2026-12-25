"""DP-7757. The ``foammesh`` folder of a case made without the window.

``foammesh serve`` and the command line wrote a case's settings into the case
folder itself and no ``foammesh/project.json``. The window opens only a case
that has that file, so it refused every one of them, and the project files
exported from them, with "has no project.json".

New cases are written as the window writes them. A case that is there already
is completed when it is opened: FoamMesh's own files move from the case folder
into ``foammesh`` and the missing ``project.json`` is written. Nothing else in
the case is touched.
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock

from foammesh.support.utils import replace_retrying
from .model import (
    CASE_METADATA_FILE, SETTINGS_FILE, SIDECAR_DIRECTORY, CaseMetadata,
    holds_settings, save_case_metadata)

#: The lock a session without the window holds (``core.facade.session``).
SESSION_LOCK = 'facade.session.lock'

#: What such a case keeps in the case folder itself, in the order it moves.
#: The settings go last: until they have moved, the case is still the case
#: folder's, and a move that was cut short is taken up at the next open.
_FILES = (
    'event_journal.sqlite3-wal', 'event_journal.sqlite3-shm',
    'event_journal.sqlite3', 'facade.session.json', 'foammesh_history.json',
    'foammesh_proposals.json', 'local.cfg', 'local.cfg.unreadable',
)


def settings_folder(case_path) -> Path | None:
    """The folder that holds the case's settings, or None for no case."""
    case = Path(case_path)
    for folder in (case / SIDECAR_DIRECTORY, case):
        if holds_settings(folder):
            return folder
    return None


def storage_folder(case_path) -> Path:
    """Where the case's settings are, or are to be written. A settings file
    that cannot be read still says where: it is refused by name, and never
    passed over for a new one."""
    case = Path(case_path)
    return settings_folder(case) or next(
        (folder for folder in (case / SIDECAR_DIRECTORY, case)
         if (folder / SETTINGS_FILE).is_file()), case / SIDECAR_DIRECTORY)


def is_incomplete(case_path) -> bool:
    """Whether the folder holds a case's settings, and holds them in the case
    folder itself or has no ``project.json``. A mesh run writes that file into
    a case that could not be completed when it was opened."""
    case = Path(case_path)
    folder = settings_folder(case)
    return folder == case or (folder is not None and not _recorded(case))


def _recorded(case: Path) -> bool:
    return (case / SIDECAR_DIRECTORY / CASE_METADATA_FILE).exists()


def complete(case_path) -> bool:
    """Give an incomplete case the folder the window opens. False when there
    was nothing to do.

    Raises ``filelock.Timeout`` when another program has the case open,
    ``OSError`` when its files cannot be moved (the case then still opens
    where it is without the window), and what the open itself would raise for
    settings this FoamMesh cannot read: nothing has been touched then.
    """
    case = Path(case_path)
    if not is_incomplete(case):
        return False
    from .open_check import check_settings
    check_settings(settings_folder(case))
    if settings_folder(case) == case:
        with _nobody_in(case):
            _move_in(case, case / SIDECAR_DIRECTORY)
    if not _recorded(case):
        write_metadata(case)
    return True


def write_metadata(case_path, case_id: str | None = None) -> None:
    """Write ``project.json`` with the id the case is known by already.

    The mesh in the case, if any, is given no origin: the open looks for the
    run that made it (``adopt_unrecorded_workflow_mesh``), and without that
    proof it is shown as an external mesh.
    """
    if case_id is None:
        from foammesh.core.import_export.foammesh_records import case_id as known
        case_id = known(case_path)
    try:
        metadata = CaseMetadata(case_id=str(uuid.UUID(case_id)))
    except (ValueError, TypeError, AttributeError):
        metadata = CaseMetadata()
    save_case_metadata(case_path, metadata)


@contextmanager
def _nobody_in(case: Path):
    lock = FileLock(case / SESSION_LOCK, thread_local=False)
    lock.acquire(timeout=0)
    try:
        yield
    finally:
        lock.release()
        for name in (SESSION_LOCK, SESSION_LOCK + '.json'):
            try:
                (case / name).unlink(missing_ok=True)
            except OSError:
                pass


def _move_in(case: Path, sidecar: Path) -> None:
    sidecar.mkdir(exist_ok=True)
    unsaved = sorted(f'autosave/{path.name}'
                     for path in (case / 'autosave').glob('*.bin'))
    if (case / 'autosave/saved/index.json').is_file():
        # DP-8580. The records of the last save (DP-8156) are the settings'
        # too: left behind, a close without saving had nothing to go back to.
        unsaved.append('autosave/saved')
    for name in (*_FILES, *unsaved, SETTINGS_FILE):
        source, target = case / name, sidecar / name
        if not source.exists():
            continue
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            # Of no session of this case: it kept its own in the case folder.
            replace_retrying(target, _free_name(target))
        replace_retrying(source, target)
    try:
        (case / 'autosave').rmdir()
    except OSError:
        pass


def _free_name(path: Path) -> Path:
    number = 1
    while True:
        free = path.with_name(f'{path.name}.earlier-{number}')
        if not free.exists():
            return free
        number += 1


__all__ = ['complete', 'is_incomplete', 'settings_folder', 'storage_folder',
           'write_metadata']
