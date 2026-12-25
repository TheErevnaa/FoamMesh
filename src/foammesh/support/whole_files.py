"""A file a person asked for is there whole, or not at all.

DP-7971. Gmsh, VTK, ffmpeg and FoamMesh itself wrote straight into the file
the person named. A Cancel, a crash, an error or a full disk on the way left
that file cut, and the older one of that name was gone with the first byte.

Everything is now written in a folder of its own beside the target, under the
name it will have, and moved into place when it is whole. Until then nothing
of the person's is touched. The folder is on the disk of the target, so the
move copies nothing, and it is taken away whatever happens.
"""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from pathlib import Path
import shutil
import time
import uuid

from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

#: The folder's name is short: it is added to a path that may be long.
PREFIX = '.fm-part-'
#: Where the older files stand while several new ones are moved into place.
_BEFORE = '.before'
#: How much of a file is looked through for its own name.
_HEAD = 1 << 16
#: A folder nothing was written in for this long was left by a program that
#: was ended while it wrote.
LEFT_BEHIND_SECONDS = 3600.0
#: How long a program that was just stopped may take to let go of its file.
LET_GO_SECONDS = 5.0


class NotReplaced(PermissionError):
    """The target may not be written; it is as it was. ``str`` says why."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ''


#: The parts being written, by their folder.
_open: dict = {}


def part_of(path) -> 'Part | None':
    """The part that *path* is being written for, or None."""
    return _open.get(str(Path(path).parent))


class Part:
    """What is being written for *target*, until :meth:`place`."""

    #: DP-8124. How many files another thread still has to write here. While
    #: there are any, the end of the block neither places nor discards.
    writers = 0

    def __init__(self, target):
        target = Path(target)
        if target.is_symlink():
            target = Path(os.path.realpath(target))
        self.target = target
        #: DP-8755. The folders made for the target, the innermost first.
        self._made = [folder for folder in target.parents
                      if not folder.exists()]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _take_away_left_behind(target.parent)
            self.folder = target.parent / (PREFIX + uuid.uuid4().hex[:8])
            self.folder.mkdir()
        except PermissionError as error:
            raise NotReplaced(f'Nothing can be written in {target.parent}: '
                              'the folder may not be changed. Choose another '
                              'folder.') from error
        #: Where to write: the name of the target, in the folder.
        self.path = self.folder / target.name
        _open[str(self.folder)] = self

    def __enter__(self) -> 'Part':
        return self

    def __exit__(self, kind=None, *_error) -> None:
        if kind is not None or not self.writers:
            self.discard()

    def written_later(self) -> None:
        """A file here is written by another thread, after the block: that
        thread calls :meth:`finish` once it is whole, or :meth:`discard`."""
        self.writers += 1

    def finish(self) -> None:
        """One of the files written later is whole; the last one places all."""
        self.writers -= 1
        if not self.writers:
            try:
                self.place()
            finally:
                self.discard()

    def discard(self) -> None:
        """Take the folder away, and what is still in it."""
        _open.pop(str(self.folder), None)
        if any((self.folder / _BEFORE).glob('*')):
            logger.error('An older file could not be put back; it is in %s',
                         self.folder / _BEFORE)
            return
        deadline = time.monotonic() + LET_GO_SECONDS
        while self.folder.exists():
            shutil.rmtree(self.folder, ignore_errors=True)
            if not self.folder.exists():
                break
            if time.monotonic() > deadline:
                logger.warning('%s could not be removed', self.folder)
                return
            time.sleep(0.1)
        for folder in self._made:
            try:
                folder.rmdir()
            except OSError:              # the file is in it
                break

    def place(self) -> list[Path]:
        """Move every file written into its place: all of them, or none.
        Nothing after :meth:`discard`, nor while a file is written later."""
        if self.writers or not self.folder.exists():
            return []
        new = sorted(item for item in self.folder.iterdir()
                     if item.name != _BEFORE)
        if len(new) == 1:                 # one step: never a moment without
            final = self.target.parent / new[0].name
            self._move(new[0], final, final)
            return [final]
        placed, aside = [], []
        try:
            for item in new:
                final = self.target.parent / item.name
                if os.path.lexists(final):
                    kept = self.folder / _BEFORE / item.name
                    kept.parent.mkdir(exist_ok=True)
                    self._move(final, kept, final)
                    aside.append((kept, final))
                self._move(item, final, final)
                placed.append(final)
        except BaseException:
            for kept, final in aside:     # DP-8011: the older ones first
                replace_retrying(kept, final)
            for final in set(placed).difference(final for _, final in aside):
                final.unlink(missing_ok=True)
            raise
        if aside:
            shutil.rmtree(self.folder / _BEFORE, ignore_errors=True)
        return placed

    @staticmethod
    def _move(source: Path, destination: Path, final: Path) -> None:
        if final.is_dir() and not final.is_symlink():
            raise NotReplaced(f'{final} is a folder; it was not replaced.')
        try:
            replace_retrying(source, destination)
        except PermissionError as error:
            raise NotReplaced(
                f'{final} could not be replaced: it is open in another '
                'program or may not be changed. It is as it was before.'
            ) from error

    def unasked(self, asked) -> list[Path]:
        """What was written beside the files *asked* for, and stands in the
        place of a file that is there already."""
        names = {Path(path).name for path in asked}
        return [item for item in sorted(self.folder.iterdir())
                if item.name not in names and item.name != _BEFORE
                and os.path.lexists(self.target.parent / item.name)]

    def name_inside(self, files, translate=None) -> None:
        """A file that names itself, or one beside it, in its first lines
        gets the name it will have: Gmsh heads an Abaqus and an LS-DYNA file
        with its own path, and ``.geo_unrolled`` merges the ``.xao`` beside
        it by its full path."""
        for path in map(Path, files):
            with path.open('rb') as stream:
                head = stream.read(_HEAD)
                try:
                    told = self.named(head.decode('utf-8', 'surrogateescape'),
                                      translate).encode(
                                          'utf-8', 'surrogateescape')
                except UnicodeError:
                    continue
                if told == head:
                    continue
                renamed = path.with_name(path.name + '.named')
                with renamed.open('wb') as out:
                    out.write(told)
                    shutil.copyfileobj(stream, out, 1 << 22)
            replace_retrying(renamed, path)

    def named(self, value, translate=None):
        """*value* (an answer that names the files written) with the names
        they have once they are in place. *translate* gives the name a path
        has in the runtime."""
        inside, outside = str(self.folder), str(self.target.parent)
        pairs = [(inside, outside),
                 (inside.replace('\\', '/'), outside.replace('\\', '/'))]
        if translate is not None:
            pairs.append((str(translate(self.folder)),
                          str(translate(self.target.parent))))

        def told(item):
            if isinstance(item, str):
                for part, whole in pairs:
                    item = item.replace(part, whole.rstrip('/\\')
                                        if len(whole) > 1 else '')
                return item
            if isinstance(item, dict):
                return {key: told(entry) for key, entry in item.items()}
            if isinstance(item, (list, tuple)):
                return type(item)(told(entry) for entry in item)
            return item

        return told(value)


@contextmanager
def whole(target):
    """``with whole(path) as part:`` write ``part.path``; what stands there
    when the block ends goes into place, and nothing does when it raises.
    A picture that ``label_pass.deferred_writes`` holds back is put in place
    by the thread that writes it."""
    with Part(target) as part:
        yield part
        part.place()


def write_text(target, text: str, *, encoding: str = 'utf-8',
               newline: str | None = None) -> Path:
    with whole(target) as part:
        part.path.write_text(text, encoding=encoding, newline=newline)
    return part.target


def full_disk(folder) -> bool:
    """Whether the disk of *folder* has no room left. A writer that does not
    look for the error leaves a cut file on such a disk and says nothing."""
    try:
        return shutil.disk_usage(folder).free < 65536
    except OSError:
        return False


def _take_away_left_behind(parent: Path) -> None:
    try:
        found = [item for item in os.scandir(parent)
                 if item.name.startswith(PREFIX) and item.is_dir()]
    except OSError:
        return
    for item in found:
        folder = Path(item.path)
        try:
            if any((folder / _BEFORE).glob('*')):
                continue                       # the person's older files
            newest = max(entry.stat().st_mtime
                         for entry in (folder, *folder.iterdir()))
        except OSError:
            continue
        if time.time() - newest > LEFT_BEHIND_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)
