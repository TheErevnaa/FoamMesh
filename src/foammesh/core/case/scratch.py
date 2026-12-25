"""Cases that exist before the user has decided where they live.

Every door into FoamMesh used to demand a directory first. ``New`` insisted on
an *empty* one, ``Open`` rejected anything that was not already a case, and
geometry import is gated on an open, writable, locked case at five independent
layers -- so a user holding a STEP file and a folder full of CAD could not get
through any of them. The folder they had was refused by New for not being
empty and by Open for not being a case.

A scratch case is a real case in every respect -- sidecar, skeleton, lock,
journal -- that happens to live in a temporary directory. The workflow runs
against it normally, and the question "where does this go" is deferred to the
moment it starts to matter, which is when something is produced worth keeping.

**Scratch-ness is location, not a flag.** A case is scratch exactly while it
sits under :func:`scratch_root`, so relocating it out makes it permanent with
nothing to unset -- and no way for a stale marker to leave a case in the user's
own directory claiming to be disposable.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

from foammesh.support import shares
from foammesh.support.utils import replace_retrying

#: Sits under the system temp directory, in one named place rather than
#: scattered ``tmpXXXX`` siblings, so a user who goes looking can tell what
#: these are and delete them.
SCRATCH_DIRNAME = 'foammesh-scratch'

#: How long a folder with nothing in it, or a case the person discarded, stays.
STALE_AFTER_SECONDS = 7 * 24 * 60 * 60

#: In a case the person discarded. DP-7471: only such a case is swept; any
#: other waits in the Get started box until the person decides.
DISCARDED_FILE = 'discarded'


def scratch_root() -> Path:
    return Path(tempfile.gettempdir()) / SCRATCH_DIRNAME


def create_scratch_dir(name: str = 'untitled') -> Path:
    """An empty directory for a new scratch case.

    Named for what it holds rather than randomly, so the temp folder reads as
    a list of cases; the random suffix only keeps two of the same name apart.
    """
    root = scratch_root()
    root.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f'{_slug(name)}-', dir=root))


def is_scratch_case(path: str | Path | None) -> bool:
    """Whether *path* is a case that has not been given a home yet."""
    if path is None:
        return False
    try:
        # DP-7477. By its text on a share, which may not answer for a while.
        candidate = Path(shares.full_path(path))
        root = Path(shares.full_path(scratch_root()))
    except (OSError, TypeError, ValueError):
        # This is asked on every window-title refresh and of anything a caller
        # happens to be holding. Something that is not a path is not a scratch
        # case; it is not a reason to take the title bar down.
        return False
    return candidate == root or root in candidate.parents


def suggested_name(path: str | Path | None) -> str:
    """A starting point for the Save-as name, taken from the scratch folder.

    ``wing-3f9a2c`` was created from ``wing.step``, so offering ``wing`` beats
    offering ``untitled`` -- the user already told us what this is by importing
    it.
    """
    if path is None:
        return 'case'
    stem = Path(path).name
    head = stem.rsplit('-', 1)[0] if '-' in stem else stem
    return head or 'case'


def discard_scratch_case(path: str | Path) -> bool:
    """Delete a scratch case once its contents have been saved elsewhere.

    **Refuses anything outside the scratch root.** This is called with a path
    that came from an open project, moments after a copy, and a bug upstream
    would otherwise point a recursive delete at the user's own directory. The
    check costs nothing and bounds the blast radius to the temporary folder.
    """
    if not is_scratch_case(path):
        return False
    target = Path(path).expanduser().resolve()
    if target == scratch_root().resolve():
        return False
    shutil.rmtree(target, ignore_errors=True)
    if target.exists():     # another program has a file of it open
        mark_discarded(target)
    return not target.exists()


def mark_discarded(path: str | Path) -> None:
    """The person let the untitled case at *path* go: it is not listed any
    more and is deleted by a later start. Opening it again takes that back."""
    if is_scratch_case(path):
        try:
            (Path(path) / DISCARDED_FILE).touch()
        except OSError:
            pass


def take_up(path: str | Path) -> None:
    """The untitled case at *path* is open again, so it is not discarded."""
    try:
        (Path(path) / DISCARDED_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def _files(folder: Path):
    """The files under *folder* but its lock files, as directory entries."""
    pending = [str(folder)]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif not entry.name.startswith('case.lock'):
                        yield entry
        except OSError:
            continue


def untitled_cases() -> list[dict]:
    """The untitled cases a program that ended left behind, as the Get
    started box lists cases: ``{path, name, when}``, the one worked on last
    first. *when* is the time of its newest file: work deep in a case does
    not change the time of its folder. A case that a FoamMesh has open, or
    that was discarded, is left out. Reads the disk: ask on a worker."""
    from foammesh.db.configurations import FILE_NAME
    try:
        folders = [entry for entry in scratch_root().iterdir()
                   if entry.is_dir()]
    except OSError:
        return []
    rows = []
    for folder in folders:
        if (not (folder / 'foammesh' / FILE_NAME).is_file()
                or (folder / DISCARDED_FILE).exists() or _is_locked(folder)):
            continue
        when = 0.0
        for entry in _files(folder):
            try:
                when = max(when, entry.stat().st_mtime)
            except OSError:
                continue
        rows.append({'path': str(folder), 'name': suggested_name(folder),
                     'when': when})
    return sorted(rows, key=lambda row: row['when'], reverse=True)


def prune_stale(*, older_than: float = STALE_AFTER_SECONDS,
                keep: str | Path | None = None) -> list[Path]:
    """Delete the folders with nothing in them and the cases the person
    discarded, returning what was removed.

    DP-7471. A case with work in it is never deleted here, however old: it
    was left by a program that ended, and nobody asked the person yet.
    A locked case is left alone: a lock means another FoamMesh has it open, and
    deleting a case out from under a running process is a far worse failure
    than leaving a directory in temp.
    """
    root = scratch_root()
    if not root.is_dir():
        return []
    protected = None
    if keep is not None:
        try:
            protected = Path(keep).expanduser().resolve()
        except OSError:
            protected = None

    removed: list[Path] = []
    cutoff = time.time() - older_than
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        try:
            if protected is not None and entry.resolve() == protected:
                continue
            discarded = entry / DISCARDED_FILE
            if discarded.exists():
                if discarded.stat().st_mtime > cutoff:
                    continue
            elif (entry.stat().st_mtime > cutoff
                    or next(_files(entry), None) is not None):
                continue
            if _is_locked(entry):
                continue
            shutil.rmtree(entry)
        except OSError:
            # Housekeeping never fails a launch. A directory that will not
            # delete is left for the next run or for the operating system.
            continue
        removed.append(entry)
    return removed


def _is_locked(case_path: Path) -> bool:
    lock = case_path / 'foammesh' / 'case.lock'
    if not lock.exists():
        return False
    try:
        # On Windows an open lock file cannot be renamed; on POSIX this
        # succeeds and is undone immediately. Either way nothing is destroyed.
        probe = lock.with_name('case.lock.prune-probe')
        os.replace(lock, probe)
        replace_retrying(probe, lock)
    except OSError:
        return True
    return False


def _slug(name: str) -> str:
    cleaned = ''.join(
        character if character.isalnum() or character in '-_' else '-'
        for character in str(name).strip())
    return cleaned.strip('-').lower() or 'untitled'
