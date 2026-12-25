"""DP-7595. The records of a case name the case they lie in.

The geometry store, the prepared geometry, the readiness document, the run
records, the checks, the size field and the histories keep absolute paths,
and every reader takes them as they are. A project file is unpacked into a
folder whose name depends on the file's own place, so a file that was renamed,
moved, copied, sent to another computer or opened by another user named a
folder that is not there: "the stored copy of ... is missing", and no mesh.

So whoever puts a case in a place calls :func:`settle` on it. The folders the
records were written in are found in the records themselves, which is what lets
a file of an earlier version open whole as well, and one whose parts were
saved in different places. What lies outside the case (the file a geometry was
imported from, an export) is left as it is.

Nothing here imports Qt.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3

from foammesh.support.utils import replace_retrying

logger = logging.getLogger(__name__)

#: The histories: large, and of use to a reader only.
_JOURNAL = 'event_journal.sqlite3'
_SIDECARS = ('foammesh', '.foammesh')
#: What only this case, or a copy of it, holds: a file under an id.
_ID = re.compile(r'[0-9a-f]{12}')
_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
_ABSOLUTE = re.compile(r'(?:[A-Za-z]:)?[\\/]')
_SEPARATOR = re.compile(r'[\\/]+')
#: What may follow the case folder where a path of it stands in a text.
_AFTER = r'(?=[\\/"\'\s;:,)\]]|$)'


def _linux(path: str) -> str:
    """*path* as the Linux tools are given it; '' when it has no drive."""
    windows = PureWindowsPath(path)
    if len(windows.drive) != 2:
        return ''
    return '/'.join(('/mnt', windows.drive[0].lower(), *windows.parts[1:]))


def _windows(path: str) -> str:
    """The Windows path a ``/mnt/c/...`` one stands for, or *path*."""
    found = re.match(r'/mnt/([a-z])/(.+)$', path)
    if found is None:
        return path
    return f'{found[1].upper()}:\\' + found[2].replace('/', '\\')


def _root_of(text: str, folder: Path, known: dict) -> str:
    """The case folder the path *text* was written for, or ''. It is taken
    for one when what follows it, a file under an id in the case's own
    ``foammesh``, is in *folder*."""
    marks = list(_SEPARATOR.finditer(text))
    for at, mark in enumerate(marks[:-1]):
        end = marks[at + 1].start()
        if at == 0 or text[mark.end():end] not in _SIDECARS:
            continue
        rest = _SEPARATOR.split(text[mark.end():])
        if not _ID.search('/'.join(rest)):
            continue
        root = text[:mark.start()]
        if root not in known:
            if not folder.joinpath(*rest).exists():
                continue
            known[root] = True
        return root
    return ''


def _roots(texts, folder: Path) -> set[str]:
    known: dict = {}
    named = {token for text in texts for token in _STRING.findall(text)
             if 'foammesh' in token and _ID.search(token)}
    for token in named:
        try:
            value = json.loads(token)
        except ValueError:
            continue
        if _ABSOLUTE.match(value):
            _root_of(value, folder, known)
    return {_windows(root) for root in known}


def _same(one: str, other: str) -> bool:
    return os.path.normcase(one) == os.path.normcase(other)


class _Rewriter:
    """Puts *place* where a text names one of *roots*, in the spelling the
    text uses."""

    def __init__(self, roots, place: str):
        pairs = {}
        for root in roots:
            for before, after in (
                    (root, place),
                    (root.replace('\\', '/'), place.replace('\\', '/')),
                    (_linux(root), _linux(place) or place)):
                if before and before != after:
                    pairs[before] = after
        self._pairs = pairs
        self._pattern = re.compile('(?:' + '|'.join(
            re.escape(before) for before in
            sorted(pairs, key=len, reverse=True)) + ')' + _AFTER) \
            if pairs else None

    def __call__(self, text: str) -> str:
        """*text*, a JSON document, with its layout kept."""
        if self._pattern is None:
            return text

        def token(found):
            raw = found[0]
            if '/' not in raw and '\\' not in raw:
                return raw
            try:
                value = json.loads(raw)
            except ValueError:
                return raw
            changed = self._pattern.sub(
                lambda path: self._pairs[path[0]], value)
            if changed == value:
                return raw
            return json.dumps(changed, ensure_ascii=raw.isascii())
        return _STRING.sub(token, text)


def _read(path: Path) -> str | None:
    try:
        return path.read_bytes().decode('utf-8')
    except (OSError, UnicodeDecodeError):
        return None


def _write(path: Path, text: str) -> None:
    """The file keeps its time: it says when the record was made."""
    before = path.stat()
    temporary = path.with_name(path.name + '.settling')
    temporary.write_bytes(text.encode('utf-8'))
    os.utime(temporary, ns=(before.st_atime_ns, before.st_mtime_ns))
    replace_retrying(temporary, path)


def _held(text: str) -> list:
    """How the manifest of an undo lists a file with *text*."""
    raw = text.encode('utf-8')
    return [len(raw), hashlib.sha256(raw).hexdigest()]


def _keep_the_undos(rewritten: dict) -> None:
    """DP-8183. An undo lists the size and the checksum of what it kept. The
    files settled in it were damaged by that, and nothing was restored.
    *rewritten* is ``{file: (text before, text now)}``. A file that was not
    what its manifest says stays damaged."""
    undos: dict = {}
    for item, texts in rewritten.items():
        for folder in item.parents:
            if folder.parent.parts[-2:] == ('workflow', 'pending'):
                undos.setdefault(folder, {})[
                    item.relative_to(folder).parts] = texts
                break
    for folder, texts in undos.items():
        manifest = folder / 'manifest.json'
        try:
            document = json.loads(_read(manifest) or '')
        except ValueError:
            continue
        found = False
        for (kept, *rest), (before, now) in texts.items():
            files = document.get(f'{kept}_files')
            name = '/'.join(rest)
            if isinstance(files, dict) and files.get(name) == _held(before):
                files[name] = _held(now)
                found = True
        if found:
            _write(manifest, json.dumps(document, indent=2, sort_keys=True))


def _settle_journal(path: Path, rewrite: _Rewriter) -> bool:
    """The event history, which the History page reads its paths from."""
    try:
        with closing(sqlite3.connect(path, timeout=5)) as connection:
            with connection:
                rows = connection.execute(
                    'SELECT sequence, event_json FROM facade_events')
                changed = [(after, sequence) for sequence, text in rows
                           if (after := rewrite(text)) != text]
                connection.executemany(
                    'UPDATE facade_events SET event_json = ? '
                    'WHERE sequence = ?', changed)
            if changed:
                connection.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        return bool(changed)
    except sqlite3.Error as error:
        logger.warning('the event history %s keeps the paths it has: %s',
                       path, error)
        return False


def settle(folder, place=None, *, roots=()) -> list[Path]:
    """Make the records of the case in *folder* name *place*, where the case
    is or is about to be put (*folder* itself when None). *roots* are folders
    known to be the ones it was in, beside those its records tell. Answers
    the files that were changed; a case that is where it was has none."""
    folder = Path(folder)
    place = str(place if place is not None else folder.resolve())
    documents = {}
    for item in folder.rglob('*.json'):
        text = _read(item)
        if text is not None:
            documents[item] = text
    found = _roots(documents.values(), folder) | {str(root) for root in roots}
    found = {root for root in found if not _same(root, place)}
    if not found:
        return []
    rewrite = _Rewriter(found, place)
    changed, rewritten = [], {}
    for item, text in documents.items():
        after = rewrite(text)
        if after != text:
            _write(item, after)
            changed.append(item)
            rewritten[item] = (text, after)
    _keep_the_undos(rewritten)
    for item in folder.rglob(_JOURNAL):
        if _settle_journal(item, rewrite):
            changed.append(item)
    return changed


__all__ = ['settle']
