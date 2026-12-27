"""Verified copy primitives for native FoamMesh cases."""
from __future__ import annotations

import os
import shutil
import sqlite3
import time
import uuid
import hashlib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from foammesh.support import long_paths
from foammesh.support.utils import DEFERRED_DELETE_PREFIX, replace_retrying
from .moved_case import settle

#: Never copied, under any option. A lock names a process that does not hold
#: the copy, and a session file names a session that is not this one; carrying
#: either forward produces a case that lies about who has it open.
_LOCK_SIDECAR_ENTRIES = {
    'cache', 'case.lock', 'case.lock.info.json',
    'facade.session.lock', 'facade.session.lock.json', 'facade.session.json',
}

#: The event journal. Dropped from an ordinary "Save As", because that makes a
#: second case whose history is its own; carried when a case is being *moved*
#: rather than duplicated -- relocating a scratch case out of the temporary
#: directory is the same case arriving at its permanent address, and a case
#: that forgets everything it did on the way there has lost real provenance.
_JOURNAL = 'event_journal.sqlite3'
_JOURNAL_ENTRIES = {_JOURNAL, f'{_JOURNAL}-wal', f'{_JOURNAL}-shm'}
_HISTORY_SIDECAR_ENTRIES = _JOURNAL_ENTRIES

#: DP-7214. The autosave journal (``autosave/journal.bin``, Plan 35 CR9) holds
#: the open session's change sets past the last save, and its writer thread
#: appends to it and compacts it (``journal.bin.tmp``, then a rename) while the
#: session is open. It belongs to that session, like the event journal: a
#: duplicate is made from the saved case and starts its own, and copying the
#: file mid-compaction failed the copy (a ``.tmp`` listed, then renamed away
#: before it was read: ``shutil.Error`` on the ERE-5 suite). So it is dropped
#: from a duplicate and carried, like the event journal, only by a move.
_AUTOSAVE_SIDECAR_ENTRIES = {'autosave'}
#: DP-9145. The meshes a debugged step of the mesher wrote on its way. They
#: are large, and the step makes them again.
_DEBUG_SIDECAR_ENTRIES = {'mesher-debug'}
_HISTORY_SIDECAR_ENTRIES = (_HISTORY_SIDECAR_ENTRIES | _AUTOSAVE_SIDECAR_ENTRIES
                            | _DEBUG_SIDECAR_ENTRIES)

#: DP-7970. How often a file that is written to while the case is copied (the
#: log of the open case) is taken again, until the copy is the file.
_TAKEN_AGAIN = 5
#: A file up to this size is copied in one go; a larger one in blocks, with
#: the Cancel asked before each.
_WHOLE_BYTES = 8 * 1024 * 1024

_TRANSIENT_SIDECAR_ENTRIES = _LOCK_SIDECAR_ENTRIES | _HISTORY_SIDECAR_ENTRIES

#: DP-7214. A file a writer is still producing, renamed over its target when
#: done (the autosave journal's compaction). Never part of a copy: it is not
#: yet the case's file, and it can vanish between listing and reading.
_IN_FLIGHT_SUFFIX = '.tmp'


def _excluded(carry_history: bool) -> set:
    return (_LOCK_SIDECAR_ENTRIES if carry_history
            else _TRANSIENT_SIDECAR_ENTRIES)


@dataclass(frozen=True)
class CaseCopyResult:
    source: Path
    destination: Path
    excluded_cache: bool


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _validate_destination(source: Path, destination: Path):
    source_key = os.path.normcase(str(source)).casefold()
    destination_key = os.path.normcase(str(destination)).casefold()
    if source_key == destination_key or destination.is_relative_to(source):
        raise ValueError('destination must not be the source or a child of it')
    if destination.exists():
        raise FileExistsError(f'destination already exists: {destination}')


def _staging_path(destination: Path) -> Path:
    # DP-8163. Short, and without the name of the case: what is copied has a
    # longer path here than where it goes.
    return destination.with_name(f'.foammesh-staging-{uuid.uuid4().hex[:8]}')


def _staging_for(source: Path, destination: Path, excluded: set) -> Path:
    """DP-8163. The staging folder of *destination*, spelt without Windows'
    limit where the files of *source* pass it there though they fit in
    *destination*. ``ValueError`` in plain words when they do not."""
    staging = _staging_path(destination)
    if not long_paths.limited():
        return staging
    longest = 1 + max((
        len(str(item)) for item in (
            item.relative_to(source) for item in source.rglob('*'))
        if not _skipped(item, excluded)), default=0)
    if len(str(destination)) + longest > long_paths.FILE_LIMIT:
        raise ValueError('The case was not copied: '
                         + long_paths.no_room(destination))
    if len(str(staging)) + longest + len('.settling') > long_paths.FOLDER_LIMIT:
        return long_paths.unlimited(staging)
    return staging


def _commit_staging(staging: Path, destination: Path):
    try:
        replace_retrying(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _ensure_no_symlinks(source: Path):
    linked = next((item for item in source.rglob('*') if item.is_symlink()), None)
    if linked is not None:
        raise ValueError(f'case copy refuses symbolic links: {linked}')


class _Copying:
    """DP-7970. One copy as it goes on: *check* is asked before every file
    and every block of a large one, and raises when the copy is cancelled;
    *progress* is told ``(done, total)`` in bytes. Both in the thread that
    copies."""

    def __init__(self, check=None, progress=None, total=0):
        self._check, self._progress = check, progress
        self._done, self._total, self._told = 0, total, 0.0

    def check(self) -> None:
        if self._check is not None:
            self._check()

    def went(self, size: int) -> None:
        self._done += size
        now = time.monotonic()
        if self._progress is None or now - self._told < 0.1:
            return
        self._told = now
        self._progress(min(self._done, self._total), self._total)

    def file(self, source, target):
        """``shutil.copy2``, for ``shutil.copytree`` too."""
        self.check()
        try:
            size = os.stat(source).st_size
        except FileNotFoundError:
            return target               # gone since it was listed
        if size <= _WHOLE_BYTES:
            shutil.copy2(source, target)
            self.went(size)
            return target
        with open(source, 'rb') as origin, open(target, 'wb') as out:
            for block in iter(lambda: origin.read(1024 * 1024), b''):
                self.check()
                out.write(block)
                self.went(len(block))
        shutil.copystat(source, target)
        return target


def _file_digest(path: Path, copying: _Copying | None = None) -> str:
    copying = copying or _Copying()
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            copying.check()
            digest.update(chunk)
    return digest.hexdigest()


#: Sidecars that record where the case's own files live. A case copy that
#: leaves these pointing at the old directory produces a case that opens,
#: looks complete, and fails on the first file it needs -- which is exactly
#: what relocating a scratch case did, because the temporary original is
#: deleted the moment the copy opens.
_REBASED_SUFFIXES = {'.json'}
_REBASE_SIZE_LIMIT = 8 * 1024 * 1024


def _path_spellings(path: Path, raw: str | Path) -> list:
    """Every way an absolute path to ``path`` can be spelled inside a file."""
    spellings = []
    for candidate in (str(path), str(Path(raw))):
        for text in (candidate, candidate.replace(chr(92), '/'),
                     candidate.replace(chr(92), chr(92) * 2)):
            if text and text not in spellings:
                spellings.append(text)
    return spellings


def _other_spellings(text: str, source: Path, destination: Path) -> list:
    """DP-7227. The source folder as *text* spells it, where that is none
    of the spellings the copy was given: (before, after) pairs.

    MEASURED (1.1.18 release pass, 2026-12-19): run inside a packaged
    Windows app, FoamMesh's ``AppData\\Local`` is redirected, and the open
    case's path came back as ``...\\Packages\\<app>\\LocalCache\\Local\\
    FoamMesh\\work\\...`` while its geometry manifest spelt the same folder
    ``...\\AppData\\Local\\FoamMesh\\work\\...``. Nothing matched, so the
    third version of a case kept naming the second one's stored files, and
    Gmsh refused the run: "the stored copy of duct is missing".

    Every absolute path in *text* that ends in the source folder's name is
    taken for the source when it is the same folder on disk, however it is
    spelt, and is rewritten to the destination in the same separators."""
    name = source.name
    if not name or name not in text:
        return []
    pairs, seen = [], set()
    for separator, escaped in (('\\\\', True), ('\\', False), ('/', False)):
        anchor = separator + name
        start = 0
        while True:
            at = text.find(anchor, start)
            if at < 0:
                break
            start = at + len(anchor)
            end = at + len(anchor)
            if end < len(text) and text[end] not in '\\/"\'':
                continue    # a longer name that starts with this one
            head = max(text.rfind('"', 0, at), text.rfind("'", 0, at))
            spelt = text[head + 1:end]
            if spelt in seen or not spelt:
                continue
            seen.add(spelt)
            plain = spelt.replace('\\\\', '\\') if escaped else spelt
            try:
                same = os.path.samefile(plain, source)
            except OSError:
                same = False
            if not same:
                continue
            after = str(destination)
            if separator == '/':
                after = after.replace('\\', '/')
            elif escaped:
                after = after.replace('\\', '\\\\')
            pairs.append((spelt, after))
    return pairs


def _rebase_absolute_paths(source: Path, raw_source, staging: Path,
                           destination: Path, raw_destination):
    """Point the copy's sidecars at the copy instead of at the original.

    The geometry store, the prepared-geometry manifest and the readiness
    record all keep absolute paths to the STL revisions they describe. Copying
    them verbatim makes the new case reference files it does not own -- and
    when the source was a scratch directory that is about to be discarded, it
    references files that no longer exist at all.

    Rewriting is textual and prefix-anchored so that JSON escaping and forward
    or backward slashes are all handled without reformatting the documents.
    """
    replacements = list(zip(_path_spellings(source, raw_source),
                            _path_spellings(destination, raw_destination)))
    rewritten = []
    for item in staging.rglob('*'):
        if (not item.is_file() or item.suffix.lower() not in _REBASED_SUFFIXES
                or item.stat().st_size > _REBASE_SIZE_LIMIT):
            continue
        try:
            text = item.read_text(encoding='utf-8')
        except (UnicodeDecodeError, OSError):
            continue
        updated = text
        for before, after in (replacements
                              + _other_spellings(text, source, destination)):
            if before != after:
                updated = updated.replace(before, after)
        if updated != text:
            item.write_text(updated, encoding='utf-8', newline='')
            rewritten.append(item.relative_to(staging))
    return rewritten


def _undo_of_unlocks(source: Path) -> set:
    """DP-8163. What the undo of an unlock is kept in, relative to *source*.

    It is a second copy of the mesh, the geometry and the checks, for going
    back in the case that was unlocked: a duplicate starts without it, as it
    does without the history. An unlock that has not ended is copied, for the
    copy has to end it too."""
    from foammesh.core.engine.mesh_of_mesher import FILES, ROOT
    from foammesh.core.jobs import unlock_transaction
    found = set()
    for case in (source, *source.glob(f'{ROOT.as_posix()}/*/{FILES}')):
        if unlock_transaction.is_only_an_undo(case):
            found.update(path.relative_to(source).as_posix() for path in (
                unlock_transaction.pending_root(case),
                unlock_transaction.undo_pointer_path(case)))
    return found


def _skipped(relative: Path, excluded: set) -> bool:
    """Whether the copy leaves *relative* out, as ``ignore`` does. An entry
    of *excluded* with a slash is a path from the case folder."""
    parts = relative.parts
    if any(part.startswith(DEFERRED_DELETE_PREFIX) for part in parts):
        return True             # deleted already, and on its way out
    if any('/' in entry and parts[:entry.count('/') + 1]
           == tuple(entry.split('/')) for entry in excluded):
        return True
    if parts[0] in excluded:
        # A whole excluded directory at the root (DP-7214: ``autosave`` of a
        # case whose sidecar is the case itself), not only a file there.
        return True
    if len(parts) >= 2 and parts[0] == 'foammesh' and parts[1] in excluded:
        return True
    return (len(parts) >= 2 and parts[-2] in _AUTOSAVE_SIDECAR_ENTRIES
            and parts[-1].endswith(_IN_FLIGHT_SUFFIX))


def belongs_to_the_session(relative: Path) -> bool:
    """Whether *relative* (a path in a case) is a file of the open session:
    its locks, its journals, its cache. Not part of a copy or an archive,
    wherever the case keeps it: in ``foammesh``, or in the case folder itself
    (DP-7441)."""
    return _skipped(relative, _TRANSIENT_SIDECAR_ENTRIES)


def _files_of(source: Path, excluded: set) -> dict[Path, Path]:
    return {
        item.relative_to(source): item for item in source.rglob('*')
        if item.is_file() and not _skipped(item.relative_to(source), excluded)
    }


def _is_the_file(original: Path, copied: Path, copying: _Copying) -> bool:
    same = (original.stat().st_size == copied.stat().st_size
            and _file_digest(original, copying) == _file_digest(copied, copying))
    copying.went(original.stat().st_size)
    return same


def _verify_copy(source: Path, staging: Path, excluded: set,
                 copying: _Copying | None = None, settled=frozenset()):
    """Raise ``OSError`` unless *staging* holds the files of *source*, byte
    for byte; those *settled* were compared already."""
    copying = copying or _Copying()
    source_files = _files_of(source, excluded)
    copied_files = {item.relative_to(staging): item for item in staging.rglob('*') if item.is_file()}
    if set(source_files) != set(copied_files):
        raise OSError('case copy verification failed: file list differs')
    for relative, original in source_files.items():
        if relative not in settled and not _is_the_file(
                original, copied_files[relative], copying):
            raise OSError(f'case copy verification failed: {relative}')


def _take_again(source: Path, staging: Path, excluded: set,
                copying: _Copying, settled: set) -> bool:
    """DP-7970. The window goes on while its case is copied, and its log is
    written: what differs from *source* now is copied again. *settled* learns
    the files that are the same. Whether nothing differed."""
    files, same = _files_of(source, excluded), True
    for item in [item for item in staging.rglob('*') if item.is_file()]:
        if item.relative_to(staging) not in files:
            item.unlink()
            same = False
    for relative, original in files.items():
        if relative in settled:
            continue
        copied = staging / relative
        try:
            if copied.is_file() and _is_the_file(original, copied, copying):
                settled.add(relative)
                continue
            same = False
            copied.parent.mkdir(parents=True, exist_ok=True)
            copying.file(original, copied)
        except FileNotFoundError:
            same = False            # gone since it was listed
    return same


def copy_journal(original: Path, target: Path) -> None:
    """An event journal, whole as it is at one moment, copied by SQLite.

    DP-8071. The session writes it meanwhile. A plain copy on Windows lets
    nobody write the file it reads, and SQLite then opens the journal for
    reading only: "attempt to write a readonly database".
    """
    try:
        with closing(sqlite3.connect(original, timeout=30)) as journal, \
                closing(sqlite3.connect(target)) as copied:
            journal.backup(copied)
    except sqlite3.DatabaseError:           # not a journal that can be read
        shutil.copyfile(original, target)


def _carry_journal(source: Path, staging: Path) -> None:
    """DP-7970. The event journal of the open case, whole as it is at one
    moment: the session goes on writing it while the case is copied."""
    for folder in ('', 'foammesh'):
        original = source / folder / _JOURNAL
        if not original.is_file():
            continue
        copy_journal(original, staging / folder / _JOURNAL)


def copy_case_directory(source: str | Path, destination: str | Path, *,
                        carry_history: bool = False, check=None,
                        progress=None, committing=None) -> CaseCopyResult:
    """Create a verified portable copy without disposable cache or live locks.

    With ``carry_history`` the event journal travels too. Use it when the case
    is *moving* rather than being duplicated: a scratch case relocating out of
    the temporary directory is the same case reaching its permanent address,
    and it should arrive with the record of how it got there.

    The caller is responsible for checkpointing a live journal first --
    ``EventJournal.checkpoint()`` folds the write-ahead log back into the main
    database, without which the copy can land mid-transaction and read short.

    DP-7970. It may run in a worker thread while the case is open: *check* is
    asked all along and raises to stop the copy, *progress* is told ``(done,
    total)`` in bytes, and *committing* is called before the copy takes its
    name, the last moment it can be stopped. A copy that is stopped or fails
    leaves nothing behind.

    DP-8163. ``ValueError`` in plain words, before anything is written, when
    the paths of the copy would be longer than Windows allows.
    """
    source_path = _resolved(source)
    destination_path = _resolved(destination)
    if not source_path.is_dir():
        raise FileNotFoundError(f'case source does not exist: {source_path}')
    _validate_destination(source_path, destination_path)
    _ensure_no_symlinks(source_path)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    excluded = _excluded(carry_history)
    if not carry_history:
        excluded = excluded | _undo_of_unlocks(source_path)
    from . import project_files
    if project_files.file_of(source_path) is not None:
        # DP-7969. What was exported into the working copy of a project file
        # is that file's, and goes beside it at Close: not into a second case.
        excluded = excluded | {'exports'}
    excluded = excluded | _JOURNAL_ENTRIES          # DP-7970: _carry_journal
    staging = _staging_for(source_path, destination_path, excluded)
    # Every byte is copied once and compared once.
    copying = _Copying(check, progress, progress and 2 * sum(
        item.stat().st_size
        for item in _files_of(source_path, excluded).values()))

    def ignore(directory, names):
        skipped = (excluded.intersection(names)
                   if Path(directory).resolve() == source_path or
                   Path(directory).name == 'foammesh' else set())
        if Path(directory).name in _AUTOSAVE_SIDECAR_ENTRIES:
            skipped = skipped | {name for name in names
                                 if name.endswith(_IN_FLIGHT_SUFFIX)}
        inside = Path(directory).relative_to(source_path)
        return skipped | {name for name in names
                          if name.startswith(DEFERRED_DELETE_PREFIX)
                          or (inside / name).as_posix() in excluded}

    try:
        try:
            shutil.copytree(source_path, staging, ignore=ignore,
                            copy_function=copying.file)
        except shutil.Error as error:
            # DP-8163. Its text is the list of every file, raw.
            failed, _target, reason = error.args[0][0]
            raise OSError(f'{failed} could not be copied: {reason}') from error
        settled = set()
        for _ in range(_TAKEN_AGAIN):
            if _take_again(source_path, staging, excluded, copying, settled):
                break
        else:
            _verify_copy(source_path, staging, excluded, copying, settled)
        if carry_history:
            _carry_journal(source_path, staging)
        # After verification, never before: the check compares the copy with
        # the original byte for byte, and rebasing deliberately changes bytes.
        _rebase_absolute_paths(source_path, source, staging,
                               destination_path, destination)
        copying.check()
        settle(staging, destination_path, roots=(source_path, source))
        if committing is not None:
            committing()
        _commit_staging(staging, destination_path)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return CaseCopyResult(source_path, destination_path, excluded_cache=True)
