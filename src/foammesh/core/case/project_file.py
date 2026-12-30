"""Plan 54 Addendum A (AA1): the ``.foammesh`` project file.

One file per version is what the user saves, sees, opens and keeps. The
tools (OpenFOAM, snappyHexMesh, checkMesh, Gmsh) still need a real folder,
so a project file is unpacked into a hidden *working folder* while it is
open and packed back on Save (Plan 54 section 11.2). This module is that
pack/unpack layer and nothing else: no window door calls it yet (AA2).

The file is a container of **separately encrypted parts** (section 11.4), so
one part is rewritten without the others being read, decrypted or changed::

    offset  size  field
    0       8     magic            b"FOAMMESH"
    8       2     container        2                 uint16, little-endian
    10      2     flags            bit 1 = the geometry came from a .foamcad
                                   bit 2 = a project file (always set)
    12      4     keyId            which content key uint32, little-endian
    16      8     slotsOffset      28                uint64, little-endian
    24      4     slotsLength      64                uint32, little-endian
    28      32    commit slot 0    generation uint64, directoryOffset uint64,
    60      32    commit slot 1    directoryLength uint32, crc32 uint32, 8 zero
    92      ...   part streams and directories, in the order they were written

* **A part** (``state``, ``geometry``, ``mesh``, ``handoff``, ``runs``) is,
  byte for byte, a complete container-1 stream as ``foammesh_file`` writes it: its
  own 28-byte header with its own random nonce prefix, then AES-256-GCM
  chunks of a zip archive of the part's files. A reader that knows a part's
  offset and length reads it exactly as it reads a hand-over ``.foammesh``.
* **A directory** is one more container-1 stream holding
  ``directory.json``: the file's id, its generation, the header fields
  again, and for every part its offset, its length and its own 28-byte
  header. A part's chunks are bound to its header (the chunk tags cover it)
  and the directory binds each header to its name and place, so a part
  moved, swapped, replaced by another file's part or cut short is refused.
* **A commit slot** names the directory of one generation. The slot with
  the higher generation whose CRC holds is the file's state; the other is
  the state before it.

**Save is an append and a commit** (A1: Save stays quick). The rewritten
parts and a new directory are appended at the end of the file and synced
to disk; only then is the slot of the *older* generation overwritten with
the new generation and synced. A part that is not rewritten is neither
read nor written: the new directory names the bytes it already has. So:

* killed while appending, the slots still name the old directory, whose
  bytes were not touched: the file reads as it was saved (the tail is dead
  space, reused by nothing and dropped at the next compaction);
* killed while writing the slot, the slot's CRC fails and the other slot,
  untouched in this save, names the old directory; a whole slot write is
  32 bytes in the file's first sector and is never torn across both slots.

DP-7473. The meshes a case only *keeps* (the mesh of each accepted stage, of
a recovery point, of an undo) belong to the ``state`` part, but each such
folder is a stream of its own, listed under ``kept`` in the directory. A save
of the state appends the ones that are new or changed and names the bytes the
others already have, as it does for a part that is not rewritten. A kept
stream is named again only when its files are certainly those it was packed
from: this process packed or unpacked them and none has changed since, or
they read the same, byte for byte, by the digest in the directory.

The parts left behind by earlier saves are dead space. When it outgrows the
live parts (or after a mesh or geometry repack, which already moved the big
bytes) the file is **compacted**: written whole under ``<name>.writing``,
synced, and renamed over itself, as Save as and the first save are. A
leftover ``.writing`` (a compaction or Save as that was killed) is removed
when the file is next opened or saved.

The content key, its table and its secrecy are those of today's
``.foammesh`` and ``.foamcad`` writers (``support/content_keys``): the key
is never printed, logged or written to the working folder.

**The working folder** is ``<work root>/<id>/<file stem>``; the work root is
passed in (Preferences, A3) and is ``%LOCALAPPDATA%\\FoamMesh\\work`` by
default. ``<work root>/<id>`` also holds ``work.json`` (which file this is)
and ``work.lock``, held for as long as the file is open: a second open of
the same file is refused with the reason, and a working folder whose lock
nobody holds is a *leftover* (a crash, or a close without saving) that the
next start can recover into its file.

**What is never the case** (DP-7456, DP-7457). Windows does not delete a
folder that another program stands in or has a file open in, so a closed
folder can survive, whole or in pieces. A close marks ``work.json`` before it
deletes anything; a marked folder, or one without the settings its file
holds, is no leftover: it is neither offered nor opened, and the file is
unpacked afresh, beside what cannot be deleted when need be. And no save
replaces a file by one that lost its settings, its geometry or, unasked, its
mesh.

**A file changed outside** (DP-7459). ``work.json`` and the open project keep
the *stamp* of the directory the folder was unpacked from or last saved as. A
file with another stamp was written by somebody else (another computer, a
sync or backup program): nothing is saved into it unless the caller asks for
the whole file to be written over.

DP-7470. The work root can be changed, and a caller may name none, so the
lock of a file is also held at one fixed place of the user,
``%LOCALAPPDATA%\\FoamMesh\\work\\<id>``, whatever the work root is.
``place.json`` there names the folders outside it that the file is, or was
left, unpacked in.

Nothing here imports Qt.
"""
from __future__ import annotations

import base64
import collections
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import errno
import filecmp
import hashlib
import io
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import socket
import struct
import threading
import time
import zipfile
import zlib

from filelock import FileLock, Timeout

from foammesh.core.import_export import foammesh_file as container
from foammesh.support import long_paths
from foammesh.support.utils import open_retrying, replace_retrying
from .moved_case import settle

logger = logging.getLogger(__name__)

SUFFIX = container.SUFFIX
MAGIC = container.MAGIC
#: The container number of a project file; a hand-over ``.foammesh`` is 1.
PROJECT_CONTAINER = 2
#: DP-8760. A surface or CAD file from this size on is in the file once, as a
#: stream of its own, however many files of the case are equal to it.
SHARED_MIN_BYTES = 64 * 1024
_SHARED = re.compile(
    r'\.(stl|obj|ply|vtp|vtk|stp|step|igs|iges|brep|brp|geometry)$',
    re.IGNORECASE)
#: What an entry whose content is such a stream has as its comment.
_SHARED_NOTE = re.compile(rb'^same-as:([0-9a-f]{64}):([0-9]+)$')
#: The entry of such a stream.
_SHARED_ENTRY = 'file'
#: A FoamMesh that knows nothing of these streams would unpack an empty file
#: for each. The directory names it a stream under a key nobody has, which it
#: answers with "Open it with a newer FoamMesh".
_SHARED_MARK = 'foammesh/shared-files'
_SHARED_MARK_KEY = 0xFFFF
_SHARED_MARK_BYTES = container.HEADER_BYTES + container.TAG_BYTES
FLAG_FROM_FOAMCAD = container.FLAG_FROM_FOAMCAD
FLAG_PROJECT = 0x0004

PART_STATE = 'state'
PART_GEOMETRY = 'geometry'
PART_MESH = 'mesh'
PART_HANDOFF = 'handoff'
#: DP-7455. What the runs gave: an SU2 case has its mesh there only.
PART_RUNS = 'runs'
#: The parts, in the order they stand in the file (section 11.4).
PARTS = (PART_STATE, PART_GEOMETRY, PART_MESH, PART_HANDOFF, PART_RUNS)

DIRECTORY_ENTRY = 'directory.json'
DIRECTORY_SCHEMA = 'foammesh.project'
DIRECTORY_VERSION = 1

#: Beside the working folder, in ``<work root>/<id>``.
WORK_INFO_FILE = 'work.json'
WORK_LOCK_FILE = 'work.lock'
#: In a case's ``exports``: how the folder starts that a hand-off is written
#: in before it goes into the project file. Not a file of the person's.
HANDOFF_STAGING = '.handoff-'
#: DP-7470. In the user's own place of a file: the folders it is unpacked in.
PLACE_FILE = 'place.json'
#: The name a file is written under until it is complete.
WRITING_SUFFIX = '.writing'

_PROJECT_HEADER = struct.Struct('<8sHHIQI')
assert _PROJECT_HEADER.size == container.HEADER_BYTES
#: One commit slot: generation, directory offset, directory length, crc32.
_SLOT = struct.Struct('<QQII')
SLOT_BYTES = 32
SLOT_COUNT = 2
SLOTS_OFFSET = container.HEADER_BYTES
SLOTS_LENGTH = SLOT_BYTES * SLOT_COUNT
#: Where the first part or directory may stand.
DATA_OFFSET = SLOTS_OFFSET + SLOTS_LENGTH
#: Dead space a save leaves before the file is compacted (A1): more than
#: this after a mesh or geometry repack, or more than the live bytes too.
COMPACT_MIN_DEAD_BYTES = 64 * 1024 * 1024
#: The same after a mesh was repacked or left out, when more than half of the
#: file is dead.
COMPACT_MIN_MESH_BYTES = 1024 * 1024
_COPY_BYTES = 1 << 20
#: A directory larger than this is not a directory (a damaged header).
_MAX_DIRECTORY_BYTES = 16 * 1024 * 1024
#: DP-7595. How many working folders a file remembers.
_MAX_FOLDERS = 50

DAMAGED = ('This .foammesh is damaged or was changed outside FoamMesh, so it '
           'was not opened.')


class ProjectFileError(Exception):
    """A project file that was not written, opened, saved or closed.

    ``code`` is stable for callers and tests; the message is for a person.
    """

    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class PackStopped(ProjectFileError):
    """DP-7230. A save was asked to stop while it read the mesh, because the
    mesh is about to be replaced. The file was left as it was."""

    def __init__(self):
        super().__init__('pack_stopped', (
            'The mesh was not saved: it is being replaced.'))


class MeshKept(ProjectFileError):
    """DP-8142. A save nobody asked for would have left the file without the
    mesh it holds. The file was left as it was."""

    def __init__(self):
        super().__init__('mesh_kept', (
            'The case was not saved: it has no mesh now, and the file keeps '
            'the one it holds.'))


# --------------------------------------------------------------------------- #
# Which file of the working folder belongs to which part
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ProjectLayout:
    """Which files of a working folder go into which part, and which stay.

    Each rule is a regular expression matched against the file's path
    relative to the working folder, with forward slashes. ``unpacked`` is
    asked first (a match is never packed), then ``geometry``, ``mesh``,
    ``handoff`` and ``runs``; everything left is ``state``.
    """

    unpacked: tuple[str, ...]
    geometry: tuple[str, ...]
    mesh: tuple[str, ...]
    handoff: tuple[str, ...]
    runs: tuple[str, ...] = ()
    #: DP-7473. The folders of ``state`` that are streams of their own: each
    #: rule's first group is the folder.
    kept: tuple[str, ...] = ()

    def kept_folder(self, relative: str) -> str | None:
        """The kept folder the state file *relative* lies in, or None."""
        for pattern in self.kept:
            found = re.match(pattern, relative, re.IGNORECASE)
            if found:
                return found.group(1)
        return None

    def part_of(self, relative: str) -> str | None:
        """The part the file *relative* belongs to; None when it stays."""
        text = str(relative).replace('\\', '/')
        for pattern in self.unpacked:
            if re.search(pattern, text, re.IGNORECASE):
                return None
        for part in (PART_GEOMETRY, PART_MESH, PART_HANDOFF, PART_RUNS):
            for pattern in getattr(self, part):
                if re.search(pattern, text, re.IGNORECASE):
                    return part
        return PART_STATE


#: Section 11.4. Locks and session files name a process that will not hold
#: the reopened case; logs, earlier-step checkpoints, the autosave and plain
#: exports stay in the working folder and are not packed.
DEFAULT_LAYOUT = ProjectLayout(
    unpacked=(
        # DP-9540: a debugged step makes its meshes on the way again.
        r'^foammesh/(cache|logs|autosave|mesher-debug)(/|$)',
        # The mesh a publication replaced, kept until it has ended.
        r'^foammesh/runs/[^/]+/publication(/|$)',
        # A case written by the facade alone keeps these at its root, one
        # the window wrote under foammesh/ (DP-6910).
        r'^(foammesh/)?(case\.lock|case\.lock\.info\.json|lease\.json|log\.txt)$',
        r'^(foammesh/)?facade\.session\.(lock|lock\.json|json)$',
        r'^(foammesh/)?event_journal\.sqlite3-(wal|shm)$',
        r'^exports(/|$)',
        r'^processor[0-9]+(/|$)',
        r'^log\.[^/]*$',
        r'(^|/)[^/]*\.foammesh-staging-[^/]*(/|$)',
        # DP-7261: a folder renamed out of the way and still being deleted
        # (support.utils.DEFERRED_DELETE_PREFIX).
        r'(^|/)delete_me_[^/]*(/|$)',
        # DP-7264: a mesh on its way in or out (polyMesh.restoring,
        # .polyMesh.displaced-*, polyMesh.before-gather): a Save that read
        # it held it open, and stored a mesh among the settings.
        r'^constant/\.?polyMesh[.-][^/]*(/|$)',
        # DP-7462: a file still being written, renamed when it is done.
        r'\.tmp$',
    ),
    geometry=(r'^foammesh/geometry/', r'^constant/triSurface/'),
    mesh=(r'^constant/polyMesh/', r'^constant/[^/]+/polyMesh/'),
    # DP-7037: the one earlier hand-off kept after the mesh changed.
    handoff=(r'^foammesh/handoff/', r'^foammesh/handoff_previous/'),
    runs=(r'^foammesh/runs/',),
    # DP-7473: a stage, and the meshes beside the manifest of a recovery
    # point and of an undo (the manifest is written again, the mesh is not).
    kept=(r'^(foammesh/stages/[^/]+/[^/]+)/',
          r'^(foammesh/recovery/[^/]+/[^/]+)/',
          r'^(foammesh/workflow/pending/[^/]+/[^/]+)/',
          # DP-7874: what a mesher made, set aside while another is chosen.
          r'^(foammesh/mesher/[^/]+/files)/'),
)

#: DP-7455. The meshes a Gmsh run leaves in its folder.
_RUN_MESH = re.compile(
    r'^foammesh/runs/(?P<run>[^/]+)/(mesh|surface)\.[^/]+$', re.IGNORECASE)


def _run_was_kept(folder: Path) -> bool:
    """Whether the run's mesh passed its check, or the person kept it."""
    from foammesh.core.engine.mesh_of_mesher import RUN_MARK
    from foammesh.core.gmsh.manifest import (
        ACCEPTED, DISCARDED, MANIFEST_NAME, run_disposition)
    try:
        document = json.loads(
            (folder / MANIFEST_NAME).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(document, dict):
        return False
    mark = document.get(DISCARDED)
    if isinstance(mark, dict) and str(
            mark.get('operation_id') or '').startswith(RUN_MARK):
        # DP-7874. Set aside with its mesher, and back when that one is.
        document = {**document, DISCARDED: None}
    return run_disposition(document) == ACCEPTED


def _runs_with_their_mesh(root: Path) -> set[str]:
    """DP-7455. The runs whose meshes go into the file: the newest one, and
    the newest one that was kept (what the case draws and exports). Of the
    runs before them the records are packed, as for a snappy run."""
    newest = {}
    for path in (root / 'foammesh' / 'runs').glob('*/mesh.*'):
        try:
            newest[path.parent] = max(newest.get(path.parent, 0),
                                      path.stat().st_mtime_ns)
        except OSError:
            continue
    ordered = sorted(newest, key=lambda run: (newest[run], run.name),
                     reverse=True)
    names = {run.name for run in ordered[:1]}
    names.update([run.name for run in ordered if len(ordered) > 1
                  and _run_was_kept(run)][:1])
    return names


def _skipped_folder(layout: ProjectLayout, relative: str) -> bool:
    """Whether every file under the folder *relative* stays unpacked, so the
    walk need not go in (``processor*``, logs, runs, exports)."""
    text = relative.replace('\\', '/') + '/'
    return any(re.search(pattern, text, re.IGNORECASE)
               for pattern in layout.unpacked)


#: DP-8760. What belongs to one prepared revision of the geometry.
_PREPARED = re.compile(r'^foammesh/geometry/[^/]+/(pg-[0-9a-f]{16})(/|$)')
_REVISION = re.compile(rb'pg-[0-9a-f]{16}')
_OF_REVISION = re.compile(r'(^|/)geometry/[^/]+/pg-[0-9a-f]{16}$')
#: ``{path: (size, time, revisions it names)}``
_NAMED: dict[str, tuple] = {}


def _forgotten_revisions(root: Path) -> set[str]:
    """DP-8760. The preparations no record of the case names: not the current
    one, and none that a run, a kept stage, a recovery point, an unlock or a
    report was made from. They stay in the folder, for an Undo, and are not
    packed: the geometry is prepared again from its surfaces when asked."""
    prepared = root / 'foammesh' / 'geometry' / 'prepared'
    try:
        made = {one.name for one in prepared.glob('pg-*')
                if re.fullmatch(r'pg-[0-9a-f]{16}', one.name)}
        current = set(_REVISION.findall(
            (prepared / 'current.json').read_bytes()))
    except OSError:
        return set()                        # nothing says which is in use
    left = made - {one.decode() for one in current}
    if not left:
        return set()
    for folder, folders, files in os.walk(root / 'foammesh'):
        base = Path(folder).relative_to(root).as_posix() + '/'
        folders[:] = [name for name in folders
                      if base + name not in ('foammesh/logs', 'foammesh/cache')
                      and not _OF_REVISION.search(base + name)]
        for name in files:
            if not name.lower().endswith(('.json', '.jsonl')):
                continue
            path = Path(folder) / name
            try:
                stat = path.stat()
                held = _NAMED.get(str(path))
                if held is None or held[:2] != (stat.st_size,
                                                stat.st_mtime_ns):
                    held = (stat.st_size, stat.st_mtime_ns,
                            {one.decode() for one in
                             _REVISION.findall(path.read_bytes())})
                    _NAMED[str(path)] = held
            except OSError:
                return set()                # it may name any of them
            left -= held[2]
            if not left:
                return set()
    return left


def _walk_parts(working: Path, layout: ProjectLayout):
    """``(part, entry name, path)`` of every packed file of *working*."""
    root = Path(working)
    forgotten = _forgotten_revisions(root)
    with_mesh = _runs_with_their_mesh(root)
    for folder, folders, files in os.walk(root):
        base = Path(folder).relative_to(root).as_posix()
        base = '' if base == '.' else base + '/'
        folders[:] = sorted(name for name in folders
                            if not _skipped_folder(layout, base + name)
                            and not (forgotten and name in forgotten
                                     and _PREPARED.match(base + name)))
        for name in sorted(files):
            relative = base + name
            part = layout.part_of(relative)
            if part == PART_RUNS:
                mesh = _RUN_MESH.match(relative)
                if mesh and with_mesh and mesh['run'] not in with_mesh:
                    continue
            if part is not None:
                yield part, relative, Path(folder) / name


def _walked(row) -> tuple:
    """Sorts rows by their name as :func:`_walk_parts` comes to them: the
    files of a folder, then its folders."""
    *folders, name = str(row[0]).split('/')
    return (*((1, folder) for folder in folders), (0, name))


def _files_by_part(working: Path, layout: ProjectLayout) -> dict[str, list]:
    """``{part: [(entry name, path), ...]}`` of the working folder, sorted."""
    found: dict[str, list] = {part: [] for part in PARTS}
    for part, relative, path in _walk_parts(working, layout):
        found[part].append((relative, path))
    return found


def signatures(working, layout: ProjectLayout = None) -> dict[str, tuple]:
    """``{part: ((entry, size, mtime_ns), ...)}`` of the working folder: what
    each part would hold if it were packed now, by name, size and time only
    (no file is read). Two equal signatures mean the part need not be
    packed again."""
    layout = layout or DEFAULT_LAYOUT
    found: dict[str, list] = {part: [] for part in PARTS}
    for part, relative, path in _walk_parts(Path(working), layout):
        try:
            stat = path.stat()
        except OSError:
            continue
        found[part].append((relative, stat.st_size, stat.st_mtime_ns))
    return {part: tuple(rows) for part, rows in found.items()}


# --------------------------------------------------------------------------- #
# One part: a container-1 stream at a place in the file
# --------------------------------------------------------------------------- #

class _Window:
    """*length* bytes of *stream* from *base*, as ``_DecryptedView`` reads
    them: ``seek`` to a place in the part, then ``read``."""

    def __init__(self, stream, base: int, length: int):
        self._stream = stream
        self._base = int(base)
        self._length = int(length)
        self._position = 0

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        start = {io.SEEK_SET: 0, io.SEEK_CUR: self._position,
                 io.SEEK_END: self._length}[whence]
        self._position = max(0, start + offset)
        return self._position

    def read(self, size: int = -1) -> bytes:
        left = max(0, self._length - self._position)
        size = left if size is None or size < 0 else min(size, left)
        self._stream.seek(self._base + self._position)
        data = self._stream.read(size)
        self._position += len(data)
        return data


def _keys(keys) -> dict[int, bytes]:
    return dict(keys) if keys is not None else container._default_keys()


def _copy_file(origin, target, stop, content=None) -> None:
    """Copy *origin* to *target*; *stop* is asked before every block, and
    the hash *content* is told every block."""
    while True:
        if stop is not None and stop():
            raise PackStopped()
        block = origin.read(_COPY_BYTES)
        if not block:
            return
        if content is not None:
            content.update(block)
        target.write(block)


class _SideBySide:
    """DP-8650. The deflate of one archive entry, made by several threads.

    A surface of two million triangles is 660 MB of text, and one thread was
    a minute over it. Each block is deflated by itself, primed with the end of
    the block before it and ended on a whole byte, so the blocks one after
    the other are the one deflate stream every reader knows. An entry of one
    block is written as before."""

    BLOCK = 1 << 20
    #: How far back a deflate stream may refer.
    WINDOW = 1 << 15

    def __init__(self, pool, waiting: int):
        self._pool = pool                   # answers the executor
        self._waiting = waiting
        self._held = bytearray()
        self._before = b''
        self._made = collections.deque()

    @staticmethod
    def _deflate(block: bytes, before: bytes, end: int) -> bytes:
        maker = zlib.compressobj(
            container._COMPRESS_LEVEL, zlib.DEFLATED, -zlib.MAX_WBITS,
            zlib.DEF_MEM_LEVEL, zlib.Z_DEFAULT_STRATEGY,
            *((before,) if before else ()))
        return maker.compress(block) + maker.flush(end)

    def compress(self, data) -> bytes:
        self._held += data
        while len(self._held) > self.BLOCK:
            block = bytes(self._held[:self.BLOCK])
            del self._held[:self.BLOCK]
            self._made.append(self._pool().submit(
                self._deflate, block, self._before, zlib.Z_SYNC_FLUSH))
            self._before = block[-self.WINDOW:]
        out = []
        while self._made and (len(self._made) > self._waiting
                              or self._made[0].done()):
            out.append(self._made.popleft().result())
        return b''.join(out)

    def flush(self) -> bytes:
        out = [one.result() for one in self._made]
        self._made.clear()
        out.append(self._deflate(bytes(self._held), self._before,
                                 zlib.Z_FINISH))
        self._held.clear()
        return b''.join(out)


def _packing_threads() -> int:
    """Half the machine, so the window and a run go on beside a save."""
    return max(1, min(8, (os.cpu_count() or 1) // 2))


class _Shared:
    """DP-8760. The big surface and CAD files of one save, each of which goes
    into the file once: a stream of its own, by what it holds.

    *held* are those the file has. With *origin* the save writes another
    file, and one of *held* that is needed is copied from there as it is."""

    def __init__(self, held: dict, key: bytes, key_id: int, chunk_bytes: int,
                 unchanged: '_Unchanged', origin=None):
        self._held = dict(held)
        self._writing = key, key_id, chunk_bytes
        self._unchanged = unchanged
        self._origin = origin
        self._new: dict[str, PartRecord] = {}
        #: What the stream written last refers to.
        self.referred: tuple = ()

    def add(self, out, name: str, source, stop=None) -> tuple | None:
        """``(content, size)`` of *source* when it is such a file, which is in
        *out* then; None for any other. What is written stands before the
        stream that refers to it."""
        if isinstance(source, (bytes, bytearray)) or not _SHARED.search(name):
            return None
        size = os.stat(source).st_size
        if size < SHARED_MIN_BYTES:
            return None
        content = self._unchanged.content(source, stop)
        if not self.copy(out, content):
            offset, told = out.tell(), _Told()
            header, length, count, plain = _write_stream(
                out, [(_SHARED_ENTRY, source)], *self._writing, stop, told)
            content = told.content          # as it was read just now
            self._new[content] = PartRecord(
                content, offset, length, header, count, plain, _now())
        return content, size

    def copy(self, out, content: str) -> bool:
        """Have the stream *content* in *out*; False when nothing holds it."""
        if content in self._new:
            return True
        record = self._held.get(content)
        if record is None:
            return False
        if self._origin is not None:
            offset = out.tell()
            _copy_range(self._origin, record.offset, record.length, out)
            record = replace(record, offset=offset)
        self._new[content] = record
        return True

    def cut(self, start: int) -> None:
        """What stood at *start* or after it was cut off the file."""
        self._new = {name: record for name, record in self._new.items()
                     if record.offset < start}

    def used(self, records) -> dict:
        """``{content: record}`` of what the streams *records* refer to."""
        return {content: self._new.get(content) or self._held[content]
                for record in records for content in record.files}


class _Told:
    """Stands in for the hash of :func:`_write_stream`: what one file held."""

    content = ''

    def update(self, told: bytes) -> None:
        self.content = told[-32:].hex()


def _write_stream(out, entries, key: bytes, key_id: int, chunk_bytes: int,
                  stop=None, digest=None, shared: '_Shared | None' = None):
    """Write *entries* (``(name, path | bytes)``) at ``out``'s position as
    one container-1 stream. Returns ``(header, length, count, plain)``.
    When *stop* answers True no source file stays open and
    :class:`PackStopped` is raised (DP-7230). *digest* (a hash) is told the
    name and the content of every entry, as :func:`_digest_of` tells it.
    With *shared* a big surface is written before the stream, once, and its
    entry says which it is (DP-8760)."""
    same = {}
    if shared is not None:
        entries = list(entries)
        for name, source in entries:
            found = shared.add(out, name, source, stop)
            if found is not None:
                same[name] = found
        shared.referred = tuple(sorted({one for one, _size in same.values()}))
    prefix = secrets.token_bytes(8)
    header = container._HEADER.pack(
        MAGIC, container.CONTAINER_VERSION, 0, key_id, prefix,
        int(chunk_bytes))
    start = out.tell()
    out.write(header)
    sink = container._EncryptingSink(out, container._cipher(key), header,
                                     prefix, int(chunk_bytes))
    count = 0
    threads, pools = _packing_threads(), []

    def pool():
        if not pools:                       # none for a save of small files
            pools.append(ThreadPoolExecutor(threads, 'foammesh-pack'))
        return pools[0]

    archive = zipfile.ZipFile(sink, 'w', compression=zipfile.ZIP_DEFLATED,
                              compresslevel=container._COMPRESS_LEVEL,
                              allowZip64=True)
    try:
        for name, source in entries:
            held = same.get(name)
            name = container.safe_entry_name(name)
            stamp, exact = (1980, 1, 1, 0, 0, 0), b''
            if not isinstance(source, (bytes, bytearray)):
                stat = os.stat(source)
                stamp = _zip_time(stat.st_mtime)
                exact = _exact_time(stat.st_mtime_ns)
            info = container.entry_info(name, stamp)
            info.extra = exact
            count += 1
            if held is not None:
                info.comment = 'same-as:{}:{}'.format(*held).encode('ascii')
                archive.writestr(info, b'')
                if digest is not None:
                    digest.update(name.encode('utf-8') + b'\0'
                                  + bytes.fromhex(held[0]))
                continue
            content = hashlib.sha256() if digest is not None else None
            with archive.open(info, 'w', force_zip64=True) as target:
                if threads > 1:
                    target._compressor = _SideBySide(pool, 2 * threads)
                if isinstance(source, (bytes, bytearray)):
                    target.write(source)
                else:
                    with open(source, 'rb') as origin:
                        _copy_file(origin, target, stop, content)
            if digest is not None:
                _tell(digest, name, content)
    finally:
        try:
            archive.close()
        finally:
            for one in pools:
                one.shutdown()
    sink.finish()
    return header, out.tell() - start, count, sink.plain_bytes + sum(
        size for _content, size in same.values())


def _tell(digest, name: str, content) -> None:
    digest.update(name.encode('utf-8') + b'\0' + content.digest())


def _digest_of(entries, stop=None) -> str:
    """The digest of what *entries* (``(name, path)``) hold now. *stop* is
    asked as :func:`_copy_file` asks it."""
    digest = hashlib.sha256()
    for name, source in entries:
        content = hashlib.sha256()
        with open(source, 'rb') as origin:
            while block := origin.read(_COPY_BYTES):
                if stop is not None and stop():
                    raise PackStopped()
                content.update(block)
        _tell(digest, container.safe_entry_name(name), content)
    return digest.hexdigest()


#: DP-7473. A file written less than this before it was packed may be written
#: again within the same moment, so its time does not show that it changed.
_SETTLED_NS = 3_000_000_000


class _Unchanged:
    """DP-7473. Which kept folders are still what a stream in the file was
    made from: by name, size, time and file id of every file, as they were
    when this process packed or unpacked them. A hard link has the id of its
    file, so a pack from links (DP-7252) is known as well."""

    def __init__(self):
        self._rows: dict[bytes, tuple] = {}     # by the stream's own header
        self._contents: dict[tuple, str] = {}   # by file id, size and time

    def content(self, source, stop=None) -> str:
        """DP-8760. The sha256 of the file *source*; a file read before is
        not read again."""
        started, stat = time.time_ns(), os.stat(source)
        row = stat.st_ino, stat.st_size, stat.st_mtime_ns
        held = self._contents.get(row)
        if held is None:
            digest = hashlib.sha256()
            with open(source, 'rb') as origin:
                while block := origin.read(_COPY_BYTES):
                    if stop is not None and stop():
                        raise PackStopped()
                    digest.update(block)
            held = digest.hexdigest()
            if stat.st_ino and stat.st_mtime_ns < started - _SETTLED_NS:
                self._contents[row] = held
        return held

    @staticmethod
    def look(entries) -> tuple:
        rows = []
        for name, source in entries:
            stat = os.stat(source)
            rows.append((name, stat.st_size, stat.st_mtime_ns, stat.st_ino))
        return tuple(rows)

    def remember(self, header: bytes, before: tuple, entries,
                 started: int) -> None:
        """*entries* held what the stream *header* holds; *before* is how
        they looked at *started*, before they were read."""
        if (all(row[3] and row[2] < started - _SETTLED_NS for row in before)
                and self.look(entries) == before):
            self._rows[header] = before

    def holds(self, record: 'PartRecord', entries, stop=None) -> bool:
        """Whether the files *entries* are those *record* was made from."""
        started = time.time_ns()
        try:
            rows = self.look(entries)
            if self._rows.get(record.header) == rows:
                return True
            if len(rows) != record.entries or not record.digest \
                    or _digest_of(entries, stop) != record.digest:
                return False
            self.remember(record.header, rows, entries, started)
        except FileNotFoundError:           # DP-7462: listed again to write
            return False
        return True


def _split_kept(entries, layout: ProjectLayout) -> tuple[list, dict]:
    """The files of the state part: those of its own stream, and
    ``{kept folder: [(entry name, path), ...]}``."""
    loose, kept = [], {}
    for name, path in entries:
        folder = layout.kept_folder(name)
        if folder is None:
            loose.append((name, path))
        else:
            kept.setdefault(folder, []).append((name, path))
    return loose, {folder: sorted(kept[folder]) for folder in sorted(kept)}


#: DP-7462. How often a part is listed again when a file of it went away.
_LISTED_AGAIN = 5


def _write_listed(out, entries, listed, write, shared=None):
    """DP-7462. ``write(entries)``. The case is worked on while it is saved:
    when a file of *entries* is gone before it is read, ``listed()`` names the
    files again and they are written afresh. A file the case cannot do
    without is not left out that way; its loss ends the save."""
    start = out.tell()
    for left in reversed(range(_LISTED_AGAIN)):
        try:
            return write(entries)
        except FileNotFoundError:
            now = listed()
            if not left or not now or _needed(entries) - _needed(now):
                raise
            entries = now
            out.seek(start)
            out.truncate()
            if shared is not None:
                shared.cut(start)


def _needed(entries) -> set[str]:
    return {name for name, _path in entries
            if name.rsplit('/', 1)[-1] in _SETTINGS
            or name == 'foammesh/geometry/manifest.json'
            or '/polyMesh/' in name or _RUN_MESH.match(name)}


def _write_part(out, part: str, entries, working: Path, layout: ProjectLayout,
                key: bytes, key_id: int, chunk_bytes: int, stop=None,
                shared=None):
    """:func:`_write_stream` of *entries*, the files of *part* (of the state
    part, those that are in no kept folder)."""
    def listed():
        now = _files_by_part(working, layout)[part]
        return _split_kept(now, layout)[0] if part == PART_STATE else now
    return _write_listed(out, entries, listed, lambda now: _write_stream(
        out, now, key, key_id, chunk_bytes, stop, shared=shared), shared)


def _write_kept(out, folder: str, entries, working: Path,
                layout: ProjectLayout, key: bytes, key_id: int,
                chunk_bytes: int, unchanged: _Unchanged,
                stop=None, shared=None) -> 'PartRecord | None':
    """Write the kept folder *folder* at ``out``'s position; None when all of
    it went away meanwhile (a stage or an undo that is not kept any more)."""
    offset = out.tell()

    def write(now):
        digest, started = hashlib.sha256(), time.time_ns()
        before = unchanged.look(now)
        header, length, count, plain = _write_stream(
            out, now, key, key_id, chunk_bytes, stop, digest=digest,
            shared=shared)
        unchanged.remember(header, before, now, started)
        return PartRecord(folder, out.tell() - length, length, header, count,
                          plain, _now(), digest.hexdigest(),
                          shared.referred if shared is not None else ())

    def listed():
        files = _files_by_part(working, layout)[PART_STATE]
        return _split_kept(files, layout)[1].get(folder)
    try:
        return _write_listed(out, entries, listed, write, shared)
    except FileNotFoundError:
        if listed():
            raise
        out.seek(offset)
        out.truncate()
        if shared is not None:
            shared.cut(offset)
        return None


def _zip_time(seconds: float) -> tuple:
    try:
        moment = time.localtime(seconds)
    except (OverflowError, OSError, ValueError):
        return (1980, 1, 1, 0, 0, 0)
    if moment.tm_year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    return (min(moment.tm_year, 2107), moment.tm_mon, moment.tm_mday,
            moment.tm_hour, moment.tm_min, moment.tm_sec)


#: DP-7455. The NTFS extra field of a zip entry: the exact time of a file.
#: A zip's own time is even seconds of local time, too coarse to say which of
#: two runs, or a run and the mesh published from it, is the newer.
_NTFS_TIME = struct.Struct('<HHIHHQQQ')
_NTFS_EPOCH_100NS = 116444736000000000


def _exact_time(nanoseconds: int) -> bytes:
    ticks = nanoseconds // 100 + _NTFS_EPOCH_100NS
    if not 0 < ticks < 1 << 63:
        return b''
    return _NTFS_TIME.pack(0x000A, 32, 0, 1, 24, ticks, ticks, ticks)


def _time_of(item: zipfile.ZipInfo) -> int:
    """The time of a packed file in nanoseconds since the epoch."""
    at, extra = 0, item.extra
    while at + 4 <= len(extra):
        kind, size = struct.unpack_from('<HH', extra, at)
        if kind == 0x000A and size == 32 and at + 36 <= len(extra):
            ticks = _NTFS_TIME.unpack_from(extra, at)[5]
            return (ticks - _NTFS_EPOCH_100NS) * 100
        at += 4 + size
    return int(time.mktime(tuple(item.date_time) + (0, 0, -1))) * 10**9


class _PartReader:
    """An open part: its zip archive, read through the chunk reader."""

    def __init__(self, stream, offset: int, length: int, keys: dict,
                 expected_header: bytes | None = None, files=None):
        self._source, self._keys, self._files = stream, keys, files or {}
        if length < container.HEADER_BYTES + container.TAG_BYTES:
            raise ProjectFileError('damaged', DAMAGED)
        stream.seek(offset)
        header = stream.read(container.HEADER_BYTES)
        if len(header) != container.HEADER_BYTES or (
                expected_header is not None and header != expected_header):
            raise ProjectFileError('damaged', DAMAGED)
        (magic, version, _flags, key_id, prefix,
         chunk_bytes) = container._HEADER.unpack(header)
        if magic != MAGIC or version != container.CONTAINER_VERSION:
            raise ProjectFileError('damaged', DAMAGED)
        if key_id not in keys:
            raise ProjectFileError(
                'unknown_key',
                f'This file was written with content key {key_id}, which '
                f'this FoamMesh does not have. Open it with a newer '
                f'FoamMesh.')
        if not (container.MIN_CHUNK_BYTES <= chunk_bytes
                <= container.MAX_CHUNK_BYTES):
            raise ProjectFileError('damaged', DAMAGED)
        try:
            self._view = container._DecryptedView(
                _Window(stream, offset, length), container._cipher(keys[key_id]),
                header, prefix, chunk_bytes,
                length - container.HEADER_BYTES)
            self._view.chunk(self._view.chunks - 1)
            self.archive = zipfile.ZipFile(
                io.BufferedReader(self._view, container._READ_BUFFER_BYTES),
                'r')
        except container.FoamMeshFileError as error:
            raise ProjectFileError(error.code, error.message) from error
        except zipfile.BadZipFile as error:
            raise ProjectFileError('damaged', DAMAGED) from error

    def names(self) -> list[str]:
        return [item.filename for item in self.archive.infolist()
                if not item.is_dir()]

    def rows(self) -> list[tuple]:
        """``(name, size, time)`` of every file."""
        return [(item.filename, self._same_as(item)[1], _time_of(item))
                for item in self.archive.infolist() if not item.is_dir()]

    @staticmethod
    def _same_as(item) -> tuple:
        """DP-8760. ``(content, size)`` of an entry; the content is '' for
        one that holds its file itself."""
        found = _SHARED_NOTE.match(item.comment)
        return (found[1].decode(), int(found[2])) if found \
            else ('', item.file_size)

    @contextmanager
    def _opened(self, item):
        """The file of the entry *item*, wherever in the project file it
        stands."""
        content = self._same_as(item)[0]
        if not content:
            with self.archive.open(item, 'r') as source:
                yield source
            return
        record = self._files.get(content)
        if record is None:
            raise ProjectFileError('damaged', DAMAGED)
        reader = _PartReader(self._source, record.offset, record.length,
                             self._keys, record.header)
        try:
            with reader.archive.open(_SHARED_ENTRY, 'r') as source:
                yield source
        except KeyError as error:
            raise ProjectFileError('damaged', DAMAGED) from error
        finally:
            reader.close()

    def read(self, name: str) -> bytes:
        try:
            with self._opened(self.archive.getinfo(name)) as source:
                return source.read()
        except KeyError:
            raise ProjectFileError(
                'missing_entry', f'The file holds no {name}.') from None
        except (zipfile.BadZipFile, container.FoamMeshFileError) as error:
            raise ProjectFileError('damaged', DAMAGED) from error

    def extract_all(self, destination: Path) -> int:
        """Every entry into the folder *destination*; how many were written.
        A name that would leave *destination* is refused."""
        count = 0
        try:
            for item in self.archive.infolist():
                if item.is_dir():
                    continue
                try:
                    inner = container.safe_entry_name(item.filename)
                except container.FoamMeshFileError as error:
                    raise ProjectFileError(error.code, error.message) \
                        from error
                target = destination.joinpath(*inner.split('/'))
                target.parent.mkdir(parents=True, exist_ok=True)
                with self._opened(item) as source, \
                        open(target, 'wb') as output:
                    shutil.copyfileobj(source, output, _COPY_BYTES)
                try:
                    stamp = _time_of(item)
                    os.utime(target, ns=(stamp, stamp))
                except (OverflowError, OSError, ValueError):
                    pass
                count += 1
        except (zipfile.BadZipFile, container.FoamMeshFileError) as error:
            raise ProjectFileError('damaged', DAMAGED) from error
        return count

    def close(self) -> None:
        self.archive.close()


# --------------------------------------------------------------------------- #
# The directory
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PartRecord:
    """Where one part stands in the file, as the directory records it."""

    name: str
    offset: int
    length: int
    header: bytes
    entries: int
    plain_bytes: int
    saved_at: str
    #: Of a kept folder: what its files hold (:func:`_digest_of`).
    digest: str = ''
    #: DP-8760. The streams of single files its entries refer to.
    files: tuple = ()

    def as_document(self) -> dict:
        document = {'offset': self.offset, 'length': self.length,
                    'header': base64.b64encode(self.header).decode('ascii'),
                    'entries': self.entries, 'plain_bytes': self.plain_bytes,
                    'saved_at': self.saved_at}
        if self.digest:
            document['digest'] = self.digest
        if self.files:
            document['files'] = list(self.files)
        return document

    def public(self) -> dict:
        """What a caller may be told: no header bytes."""
        return {'name': self.name, 'offset': self.offset,
                'length': self.length, 'entries': self.entries,
                'plain_bytes': self.plain_bytes, 'saved_at': self.saved_at}


CUT, TORN = 'cut', 'torn'


@dataclass(frozen=True)
class Directory:
    file_id: str
    generation: int
    flags: int
    key_id: int
    parts: dict
    directory_offset: int = 0
    directory_length: int = 0
    #: The file's length when this directory was read or written.
    file_size: int = 0
    #: DP-7473. ``{folder: record}`` of the kept folders of the state part.
    kept: dict = field(default_factory=dict)
    #: DP-7459. Tells this directory from every other one ever written: its
    #: place and the random bytes its stream starts with.
    stamp: str = ''
    #: DP-7595. The working folders the file was saved from, the last one
    #: last: its records may name any of them.
    folders: tuple = ()
    #: DP-7797. Why a later save of the file could not be read and this is
    #: the state before it: ``CUT`` (the file ends too early), ``TORN`` (the
    #: record of that save does not check), or '' for the last save.
    older: str = ''
    #: DP-8760. ``{sha256: record}`` of the files that are in here once.
    files: dict = field(default_factory=dict)

    def folders_of(self) -> list:
        """Every part and every kept folder the file holds."""
        return [*self.parts.values(), *self.kept.values()]

    def streams(self) -> list:
        """Those, and the single files they refer to."""
        return [*self.folders_of(), *self.files.values()]

    def record_of(self, part: str, name: str) -> 'PartRecord | None':
        """Which stream holds the file *name* of *part*."""
        if part == PART_STATE:
            for folder, record in self.kept.items():
                if name.startswith(folder + '/'):
                    return record
        return self.parts.get(part)


def _stamp(generation: int, offset: int, header: bytes) -> str:
    return f'{int(generation)}-{int(offset)}-{header[16:24].hex()}'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(
        timespec='seconds').replace('+00:00', 'Z')


def _read_header(stream, name: str):
    stream.seek(0)
    header = stream.read(container.HEADER_BYTES)
    if len(header) < container.HEADER_BYTES or header[:8] != MAGIC:
        raise ProjectFileError(
            'not_a_foammesh_file',
            f'{name} is not a FoamMesh file (.foammesh).')
    (_magic, version, flags, key_id, offset,
     length) = _PROJECT_HEADER.unpack(header)
    if version == container.CONTAINER_VERSION:
        raise ProjectFileError(
            'not_a_project_file',
            f'{name} is a mesh hand-over for FoamFlow or SU2Flow, not a '
            f'FoamMesh project file, so it was not opened as a case.')
    if version != PROJECT_CONTAINER:
        raise ProjectFileError(
            'unsupported_container',
            f'{name} was written in container version {version}; this '
            f'FoamMesh reads project files of version {PROJECT_CONTAINER}. '
            f'Open it with a newer FoamMesh.')
    return flags, key_id, offset, length


def _pack_slot(generation: int, offset: int, length: int) -> bytes:
    body = _SLOT.pack(int(generation), int(offset), int(length), 0)[:20]
    return (body + struct.pack('<I', zlib.crc32(body) & 0xFFFFFFFF)
            ).ljust(SLOT_BYTES, b'\0')


def _read_slots(stream) -> list[tuple[int, int, int, int]]:
    """``[(generation, directory offset, length, slot index), ...]`` of the
    slots whose CRC holds, newest first."""
    stream.seek(SLOTS_OFFSET)
    raw = stream.read(SLOTS_LENGTH)
    found = []
    for index in range(SLOT_COUNT):
        chunk = raw[index * SLOT_BYTES:index * SLOT_BYTES + _SLOT.size]
        if len(chunk) < _SLOT.size:
            continue
        generation, offset, length, crc = _SLOT.unpack(chunk)
        if generation <= 0 or zlib.crc32(chunk[:20]) & 0xFFFFFFFF != crc:
            continue
        found.append((generation, offset, length, index))
    return sorted(found, reverse=True)


def _torn_generation(stream) -> int:
    """DP-7797. The highest generation a slot that fails its CRC names, or
    0. A slot never written is all zero."""
    stream.seek(SLOTS_OFFSET)
    raw = stream.read(SLOTS_LENGTH)
    torn = [0]
    for index in range(SLOT_COUNT):
        chunk = raw[index * SLOT_BYTES:index * SLOT_BYTES + _SLOT.size]
        if len(chunk) == _SLOT.size and any(chunk) \
                and zlib.crc32(chunk[:20]) & 0xFFFFFFFF != _SLOT.unpack(
                    chunk)[3]:
            torn.append(_SLOT.unpack(chunk)[0])
    return max(torn)


def _read_directory(stream, name: str, keys: dict) -> Directory:
    """The committed directory: the newest commit slot whose CRC holds.

    A slot that fails its CRC was being written when a save was killed; the
    other slot then names the state before that save. A slot whose CRC holds
    names a directory that was synced before the slot was written, so a
    directory that does not read under it is damage, never a crash.

    DP-7458. Except one that lies past the end of the file: FoamMesh up to
    1.1.18 cut it off there when the last flush of a save failed. The older
    slot names what that file was before that save, and is read then.
    DP-7797. So is it for a copy that stopped early; ``older`` says so.
    """
    flags, key_id, slots_offset, slots_length = _read_header(stream, name)
    size = os.fstat(stream.fileno()).st_size
    if key_id not in keys:
        raise ProjectFileError(
            'unknown_key',
            f'{name} was written with content key {key_id}, which this '
            f'FoamMesh does not have. Open it with a newer FoamMesh.')
    if (not flags & FLAG_PROJECT or slots_offset != SLOTS_OFFSET
            or slots_length != SLOTS_LENGTH):
        raise ProjectFileError('damaged', DAMAGED)
    slots = _read_slots(stream)
    if not slots:
        raise ProjectFileError('damaged', DAMAGED)
    whole = [slot for slot in slots if slot[1] + slot[2] <= size]
    generation, offset, length, _index = (whole or slots)[0]
    older = CUT if generation < slots[0][0] else (
        TORN if _torn_generation(stream) > generation else '')
    if (length > _MAX_DIRECTORY_BYTES or offset < DATA_OFFSET
            or offset + length > size):
        raise ProjectFileError('damaged', DAMAGED)
    reader = _PartReader(stream, offset, length, keys)
    try:
        try:
            stream.seek(offset)
            stamp = _stamp(generation, offset,
                           stream.read(container.HEADER_BYTES))
            document = json.loads(reader.read(DIRECTORY_ENTRY).decode('utf-8'))
        except ValueError as error:
            raise ProjectFileError('damaged', DAMAGED) from error
    finally:
        reader.close()
    if (not isinstance(document, dict)
            or document.get('schema') != DIRECTORY_SCHEMA):
        raise ProjectFileError('damaged', DAMAGED)
    if document.get('schemaVersion') != DIRECTORY_VERSION:
        raise ProjectFileError(
            'unsupported_directory',
            f'{name} holds a project directory of version '
            f'{document.get("schemaVersion")}; this FoamMesh reads version '
            f'{DIRECTORY_VERSION}. Open it with a newer FoamMesh.')
    if (document.get('flags') != flags or document.get('key_id') != key_id
            or document.get('directory_offset') != offset
            or document.get('generation') != generation):
        raise ProjectFileError('damaged', DAMAGED)
    parts, kept, files = {}, {}, {}
    taken = [(offset, offset + length)]
    try:
        named = [(parts, part, (document.get('parts') or {}).get(part))
                 for part in PARTS]
        named += [(kept, str(folder), raw)
                  for folder, raw in (document.get('kept') or {}).items()
                  if folder != _SHARED_MARK]
        named += [(files, str(content), raw)
                  for content, raw in (document.get('files') or {}).items()]
        for into, part, raw in named:
            if raw is None:
                continue
            record = PartRecord(
                part, int(raw['offset']), int(raw['length']),
                base64.b64decode(raw['header']), int(raw.get('entries', 0)),
                int(raw.get('plain_bytes', 0)), str(raw.get('saved_at', '')),
                str(raw.get('digest', '')),
                tuple(str(one) for one in raw.get('files') or ()))
            start, end = record.offset, record.offset + record.length
            if (start < DATA_OFFSET or record.length <= 0 or end > size
                    or len(record.header) != container.HEADER_BYTES
                    or any(start < other_end and other_start < end
                           for other_start, other_end in taken)):
                raise ProjectFileError('damaged', DAMAGED)
            taken.append((start, end))
            into[part] = record
        folders = tuple(str(one) for one in document.get('folders') or ())
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ProjectFileError('damaged', DAMAGED) from error
    return Directory(str(document.get('file_id', '')), generation, flags,
                     key_id, parts, offset, length, size, kept, stamp,
                     folders, older, files)


def _copy_range(source, offset: int, length: int, out) -> None:
    """*length* bytes of *source* from *offset* into *out*, as they are."""
    source.seek(offset)
    left = length
    while left > 0:
        block = source.read(min(_COPY_BYTES, left))
        if not block:
            raise ProjectFileError('damaged', DAMAGED)
        out.write(block)
        left -= len(block)


def _crash_point(step: str) -> None:
    """Called between the steps of a save. Does nothing; the kill tests
    replace it to end the process at each step."""


def _open_file(path: Path, mode: str):
    """Every open of a project file for a save goes through here, so a test
    can watch which bytes a save reads and writes."""
    return open(path, mode)


def _said(error: OSError, path: Path) -> str:
    """DP-7475. Why *path* was not written, for a person."""
    if not isinstance(error, PermissionError):
        return str(error.strerror or error)
    if not path.exists():
        return ('another program is using the file, or you may not write in '
                'this folder')
    if _read_only(path):
        return 'the file is read-only'
    return 'another program is using the file, or you may not change it'


def _read_only(path: Path) -> bool:
    return path.is_file() and not os.access(path, os.W_OK)


def _not_written(error: OSError, path: Path,
                 verb: str = 'saved') -> 'ProjectFileError':
    """DP-8019. *path* was not written: why, what there is now, and what a
    person can do about it."""
    full = error.errno == errno.ENOSPC
    if not path.exists():
        what = ('No file was made, and the case is as it was. ' + (
            'Free some space on the drive, or save it on another one.'
            if full else 'Save it in another folder.'))
    else:
        first = ('Take the read-only mark off the file'
                 if isinstance(error, PermissionError) and _read_only(path)
                 else 'Close the other program'
                 if isinstance(error, PermissionError)
                 else 'Free some space on the drive' if full else '')
        what = ('The saved file was left as it was, and your changes are '
                'still in the open case. ' + (
                    f'{first} and save again' if first else 'Save again')
                + ', or use File\u00a0→\u00a0Save case as.')
    return ProjectFileError(
        'not_written',
        f'{path.name} could not be {verb}: {_said(error, path)}. {what}')


def _open_for_saving(path: Path):
    try:
        return open_retrying(path, 'r+b', opener=_open_file)
    except OSError as error:
        raise _not_written(error, path) from error


def _sync(stream) -> None:
    stream.flush()
    os.fsync(stream.fileno())


def _writing_name(path: Path) -> Path:
    path = Path(path)
    return path.with_name(path.name + WRITING_SUFFIX)


def remove_stale_writing(path) -> bool:
    """Remove ``<name>.writing`` beside the project file *path*: what a
    compaction, a first save or a Save as left when it was killed. Whether
    one was removed."""
    stale = _writing_name(Path(path))
    if not stale.is_file():
        return False
    _remove_quietly(stale)
    return not stale.exists()


def _check_rewrite(destination: Path, rewrite, keys: dict, key_id: int):
    if Path(destination).suffix.lower() != SUFFIX:
        raise ProjectFileError(
            'wrong_suffix',
            f'A FoamMesh project file is named <name>{SUFFIX}; '
            f'{Path(destination).name} was not written.')
    if isinstance(rewrite, str):
        rewrite = (rewrite,)
    unknown = set(rewrite) - set(PARTS)
    if unknown:
        raise ProjectFileError(
            'unknown_part', f'There is no part named {sorted(unknown)}.')
    if key_id not in keys:
        raise ProjectFileError(
            'unknown_key', f'No content key has the id {key_id}.')
    return tuple(part for part in PARTS if part in set(rewrite))


def _write_directory(out, directory_fields: dict, records: dict, kept: dict,
                     *, keys: dict, key_id: int,
                     files: dict) -> tuple[int, int, str]:
    """Append the directory at ``out``'s position; ``(offset, length,
    stamp)``."""
    document = dict(directory_fields)
    kept = {name: record.as_document() for name, record in kept.items()}
    if files:                                               # DP-8760
        document['files'] = {content: record.as_document()
                             for content, record in files.items()}
        mark = container._HEADER.pack(
            MAGIC, container.CONTAINER_VERSION, 0, _SHARED_MARK_KEY,
            secrets.token_bytes(8), container.DEFAULT_CHUNK_BYTES)
        kept[_SHARED_MARK] = PartRecord(
            _SHARED_MARK, out.tell(), _SHARED_MARK_BYTES, mark, 0, 0,
            _now()).as_document()
        out.write(mark.ljust(_SHARED_MARK_BYTES, b'\0'))
    offset = out.tell()
    document.update({'schema': DIRECTORY_SCHEMA,
                     'schemaVersion': DIRECTORY_VERSION,
                     'directory_offset': int(offset),
                     'parts': {name: record.as_document()
                               for name, record in records.items()}})
    if kept:
        document['kept'] = kept
    body = (json.dumps(document, indent=2) + '\n').encode('utf-8')
    header, length, _count, _plain = _write_stream(
        out, [(DIRECTORY_ENTRY, body)], keys[key_id], key_id,
        container.DEFAULT_CHUNK_BYTES)
    return offset, length, _stamp(directory_fields['generation'], offset,
                                  header)


def _with_folder(old: 'Directory | None', working: Path | None) -> tuple:
    """The folders of *old*, and *working*, which is saved from now."""
    folders = list(old.folders if old is not None else ())
    if working is not None:
        here = str(Path(working).resolve())
        folders = [one for one in folders if one != here] + [here]
    return tuple(folders[-_MAX_FOLDERS:])


def _assemble(destination: Path, *, working: Path | None, rewrite,
              layout: ProjectLayout, keys: dict, key_id: int, flags: int,
              source: Path | None, file_id: str | None,
              generation: int | None = None,
              chunk_bytes: int = container.DEFAULT_CHUNK_BYTES,
              files=None, unchanged: _Unchanged | None = None,
              committing=None, stop=None) -> Directory:
    """Write the project file *destination* whole, then rename it in (the
    first save, Save as and compaction).

    The parts named in *rewrite* are packed from *working*; every other part
    is copied, as the encrypted bytes it is, from the project file *source*.
    Nothing is left under *destination*'s name unless every byte was written
    and synced; a failure removes the temporary file and leaves whatever
    *destination* was. *files*, *unchanged* and *committing* are those of
    :func:`_append_save`. *stop* is asked before every block that is packed;
    True ends the save with :class:`PackStopped`.
    """
    unchanged = unchanged or _Unchanged()
    destination = Path(destination)
    rewrite = _check_rewrite(destination, rewrite, keys, key_id)
    files = {**(_files_by_part(working, layout) if rewrite else {}),
             **(files or {})}
    old = None
    origin = None
    temporary = _writing_name(destination)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source is not None and Path(source).is_file():
            origin = open_retrying(Path(source), 'rb', opener=_open_file)
            old = _read_directory(origin, Path(source).name, keys)
        records, kept = {}, {}
        copied = {}
        shared = _Shared(old.files if old is not None else {}, keys[key_id],
                         key_id, chunk_bytes, unchanged, origin)
        flags = (int(flags) | FLAG_PROJECT) & 0xFFFF
        if generation is None:
            generation = (old.generation if old is not None else 0) + 1
        with _open_file(temporary, 'wb') as out:
            out.write(_PROJECT_HEADER.pack(MAGIC, PROJECT_CONTAINER, flags,
                                           key_id, SLOTS_OFFSET,
                                           SLOTS_LENGTH))
            out.write(b'\0' * SLOTS_LENGTH)
            for part in PARTS:
                offset = out.tell()
                if part in rewrite:
                    if not files[part]:
                        continue          # a part with no files is left out
                    entries = files[part]
                    if part == PART_STATE:
                        entries, folders = _split_kept(entries, layout)
                    header, length, count, plain = _write_part(
                        out, part, entries, working, layout,
                        keys[key_id], key_id, chunk_bytes, stop, shared)
                    records[part] = PartRecord(
                        part, out.tell() - length, length, header, count,
                        plain, _now(), files=shared.referred)
                    if part != PART_STATE:
                        continue
                    for folder, entries in folders.items():
                        held = old.kept.get(folder) if old is not None \
                            else None
                        if held is not None and unchanged.holds(
                                held, entries, stop):
                            copied[folder] = held
                            continue
                        written = _write_kept(
                            out, folder, entries, working, layout,
                            keys[key_id], key_id, chunk_bytes, unchanged,
                            stop, shared)
                        if written is not None:
                            kept[folder] = written
                elif old is not None and part in old.parts:
                    held = old.parts[part]
                    _copy_range(origin, held.offset, held.length, out)
                    records[part] = replace(held, offset=offset)
                    if part == PART_STATE:
                        copied.update(old.kept)
            for folder, held in copied.items():
                offset = out.tell()
                _copy_range(origin, held.offset, held.length, out)
                kept[folder] = replace(held, offset=offset)
            referring = [*records.values(), *kept.values()]
            if not all(shared.copy(out, content) for record in referring
                       for content in record.files):
                raise ProjectFileError('damaged', DAMAGED)
            singles = shared.used(referring)
            file_id = (file_id or (old.file_id if old is not None else '')
                       or secrets.token_hex(16))
            saved_from = _with_folder(old, working)
            offset, length, stamp = _write_directory(
                out, {'file_id': file_id, 'generation': int(generation),
                      'flags': flags, 'key_id': key_id,
                      'folders': saved_from},
                records, kept, keys=keys, key_id=key_id, files=singles)
            size = out.tell()
            out.seek(SLOTS_OFFSET + (int(generation) % SLOT_COUNT) * SLOT_BYTES)
            out.write(_pack_slot(generation, offset, length))
            _sync(out)
        if origin is not None:
            origin.close()
            origin = None
        if committing is not None:
            committing(stamp)
        _crash_point('assembled')
        replace_retrying(temporary, destination)
    except container.FoamMeshFileError as error:
        _remove_quietly(temporary)
        raise ProjectFileError(error.code, error.message) from error
    except OSError as error:
        _remove_quietly(temporary)
        raise _not_written(error, destination, 'written') from error
    except BaseException:
        _remove_quietly(temporary)
        raise
    finally:
        if origin is not None:
            origin.close()
    return Directory(file_id, int(generation), flags, key_id, records,
                     offset, length, size, kept, stamp,
                     saved_from, files=singles)


_A_MESH = {PART_MESH: re.compile(r'(^|/)polyMesh/points(\.gz)?$'),
           PART_RUNS: re.compile(r'^foammesh/runs/[^/]+/mesh\.[^/]+$')}


def names_a_mesh(part: str, names) -> bool:
    """DP-8142. Whether *names*, the files of *part*, hold a mesh: the points
    of a ``polyMesh``, or the mesh of a Gmsh run."""
    return part in _A_MESH and any(_A_MESH[part].search(name)
                                   for name in names)


def _holds_mesh(stream, parts: dict, keys: dict) -> bool:
    """Whether the written *parts* (records) hold a mesh."""
    for part in _A_MESH:
        record = parts.get(part)
        if record is None:
            continue
        reader = _PartReader(stream, record.offset, record.length, keys,
                             record.header)
        try:
            if names_a_mesh(part, reader.names()):
                return True
        finally:
            reader.close()
    return False


def _append_save(path: Path, *, working: Path, rewrite,
                 layout: ProjectLayout, keys: dict,
                 chunk_bytes: int = container.DEFAULT_CHUNK_BYTES,
                 stop=None, mesh_read=None, files=None,
                 unchanged: _Unchanged | None = None,
                 committing=None, keep_mesh: bool = False) -> Directory:
    """Save *rewrite* into the project file *path* in place: append the
    rewritten parts and a new directory, sync, then commit by writing the
    older commit slot and syncing again.

    The parts not rewritten are neither read nor written. A failure before
    the commit cuts the file back to the length it had (best effort; a kill
    leaves the tail as dead space, which no slot names).

    DP-7230. *stop* is asked before every block that is packed; True ends the
    save with :class:`PackStopped`, a failure before the commit like any
    other. DP-8116: of whichever part. Who replaces the mesh waits for this
    save, and the undo copy of an unlock, in the state part, can be thousands
    of files. *mesh_read* is called as soon as no mesh file is open any more,
    so who waits to replace the mesh does not wait for the rest of the save.

    DP-7252. *files* (``{part: [(entry name, path), ...]}``) are packed for
    those parts instead of what the working folder holds now.

    DP-7458. From the commit slot on nothing is cut off the file before the
    slot names the earlier state again: a drive that fails there may hold
    either slot, and both must find their directory.

    DP-7459. *committing* is told the stamp of the new directory before the
    file names it.

    DP-7473. *unchanged* knows which kept folders are certainly what the
    file holds: those are not written again.

    DP-8142. With *keep_mesh* a file that holds a mesh is not left without
    one: :class:`MeshKept`. What was written decides, not what the folder held
    when it was listed, for the mesh may go while it is read.
    """
    path = Path(path)
    unchanged = unchanged or _Unchanged()
    with _open_for_saving(path) as stream:
        old = _read_directory(stream, path.name, keys)
        rewrite = _check_rewrite(path, rewrite, keys, old.key_id)
        files = {**(_files_by_part(working, layout) if rewrite else {}),
                 **(files or {})}
        start = old.file_size
        committed, slot = False, None
        keep_mesh = (keep_mesh and not {PART_MESH, PART_RUNS}.isdisjoint(
            rewrite) and _holds_mesh(stream, old.parts, keys))
        try:
            stream.seek(start)
            records, kept = {}, dict(old.kept)
            shared = _Shared(old.files, keys[old.key_id], old.key_id,
                             chunk_bytes, unchanged)
            _crash_point('start')
            for part in PARTS:
                if part in rewrite:
                    folders = {}
                    if part == PART_STATE:
                        kept = {}
                        files[part], folders = _split_kept(
                            files[part], layout)
                    if not files[part] and not folders:
                        continue
                    try:
                        header, length, count, plain = _write_part(
                            stream, part, files[part], working, layout,
                            keys[old.key_id], old.key_id, chunk_bytes, stop,
                            shared)
                    finally:
                        if part == PART_MESH and mesh_read is not None:
                            mesh_read()
                    records[part] = PartRecord(
                        part, stream.tell() - length, length, header, count,
                        plain, _now(), files=shared.referred)
                    _crash_point(f'part:{part}')
                    for folder, entries in folders.items():
                        held = old.kept.get(folder)
                        if held is None or not unchanged.holds(
                                held, entries, stop):
                            held = _write_kept(
                                stream, folder, entries, working, layout,
                                keys[old.key_id], old.key_id, chunk_bytes,
                                unchanged, stop, shared)
                            _crash_point('kept')
                            if held is None:
                                continue
                        kept[folder] = held
                elif part in old.parts:
                    records[part] = old.parts[part]
            if mesh_read is not None:
                mesh_read()                 # DP-8116: also with no mesh part
            if keep_mesh:
                end = stream.tell()
                if not _holds_mesh(stream, records, keys):
                    raise MeshKept()
                stream.seek(end)
            singles = shared.used([*records.values(), *kept.values()])
            generation = old.generation + 1
            saved_from = _with_folder(old, working)
            offset, length, stamp = _write_directory(
                stream, {'file_id': old.file_id, 'generation': generation,
                         'flags': old.flags, 'key_id': old.key_id,
                         'folders': saved_from},
                records, kept, keys=keys, key_id=old.key_id, files=singles)
            size = stream.tell()
            _crash_point('directory')
            _sync(stream)
            _crash_point('synced')
            if committing is not None:
                committing(stamp)
            place = SLOTS_OFFSET + (generation % SLOT_COUNT) * SLOT_BYTES
            stream.seek(place)
            slot = stream.read(SLOT_BYTES)
            stream.seek(place)
            stream.write(_pack_slot(generation, offset, length))
            _crash_point('slot')
            _sync(stream)
            committed = True
            _crash_point('committed')
        except BaseException as error:
            as_it_was = not committed
            if not committed:
                try:
                    if slot is not None:
                        stream.seek(place)
                        stream.write(slot)
                        _sync(stream)
                        slot = None
                    stream.truncate(start)
                    _sync(stream)
                except OSError:
                    as_it_was = slot is None
            if isinstance(error, container.FoamMeshFileError):
                raise ProjectFileError(error.code, error.message) from error
            if isinstance(error, OSError) and as_it_was:
                raise _not_written(error, path) from error
            if isinstance(error, OSError):
                raise ProjectFileError(
                    'not_written',
                    f'{path.name} could not be saved: '
                    f'{error.strerror or error}. The drive stopped answering '
                    f'at the end of the save, so the file holds this save or '
                    f'the one before it. Your changes are still in the open '
                    f'case; save again when the drive is back.') from error
            raise
    return Directory(old.file_id, generation, old.flags, old.key_id, records,
                     offset, length, size, kept, stamp,
                     saved_from, files=singles)


def dead_bytes(directory: 'Directory') -> int:
    """Bytes of the file that no part or directory of *directory* uses."""
    live = DATA_OFFSET + directory.directory_length + sum(
        record.length for record in directory.streams())
    if directory.files:
        live += _SHARED_MARK_BYTES
    return max(0, directory.file_size - live)


def _should_compact(directory: 'Directory', rewrote) -> bool:
    dead = dead_bytes(directory)
    if (set(rewrote) & {PART_MESH, PART_RUNS} and dead > COMPACT_MIN_MESH_BYTES
            and dead > directory.file_size - dead):
        # DP-8261. A case saved without its mesh kept the bytes of the mesh:
        # MEASURED, 73.7 MB where the file had 67.4 MB with it.
        return True
    if dead <= COMPACT_MIN_DEAD_BYTES:
        return False
    if set(rewrote) & {PART_MESH, PART_GEOMETRY}:
        return True                       # the big bytes moved already
    return dead > directory.file_size - dead


def _remove_quietly(path: Path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Reading a project file without opening it as a case
# --------------------------------------------------------------------------- #

def is_project_file(path) -> bool:
    """Whether the file at *path* starts as a project file does (a
    hand-over ``.foammesh`` has the same magic and container 1)."""
    try:
        with open_retrying(path, 'rb') as stream:
            header = stream.read(container.HEADER_BYTES)
    except OSError:
        return False
    if len(header) < container.HEADER_BYTES or header[:8] != MAGIC:
        return False
    return _PROJECT_HEADER.unpack(header)[1] == PROJECT_CONTAINER


def _open_for_reading(path: Path):
    try:
        return open_retrying(path, 'rb')
    except OSError as error:
        why = error.strerror or error
        if isinstance(error, PermissionError) and path.is_file():
            why = 'another program is using the file, or you may not read it'
        raise ProjectFileError(
            'unreadable', f'{path} could not be read: {why}.') from error


def describe(path, *, keys=None) -> dict:
    """The parts of the project file at *path*: where each stands and how
    much it holds. Nothing is unpacked."""
    path = Path(path)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, _keys(keys))
    return {'path': str(path), 'file_id': directory.file_id,
            'generation': directory.generation,
            'from_foamcad': bool(directory.flags & FLAG_FROM_FOAMCAD),
            'size': directory.file_size,
            'dead_bytes': dead_bytes(directory),
            'parts': {name: record.public()
                      for name, record in directory.parts.items()},
            'kept': {name: record.public()
                     for name, record in directory.kept.items()}}


def read_part_entry(path, part: str, name: str, *, keys=None) -> bytes:
    """One file of one part, read straight from the project file (FoamFlow
    reads the hand-off part this way; ``window.project`` reads a version's
    saved settings without unpacking the mesh)."""
    path = Path(path)
    keys = _keys(keys)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, keys)
        record = directory.record_of(part, name)
        if record is None:
            raise ProjectFileError(
                'missing_part', f'{path.name} holds no {part} part.')
        reader = _PartReader(stream, record.offset, record.length, keys,
                             record.header, directory.files)
        try:
            return reader.read(name)
        finally:
            reader.close()


def part_names(path, part: str, *, keys=None) -> list[str]:
    """The files one part of the project file at *path* holds."""
    path = Path(path)
    keys = _keys(keys)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, keys)
        records = [directory.parts[part]] if part in directory.parts else []
        if part == PART_STATE:
            records += directory.kept.values()
        names = []
        for record in records:
            reader = _PartReader(stream, record.offset, record.length, keys,
                                 record.header)
            try:
                names += reader.names()
            finally:
                reader.close()
        return names


def verify(path, *, keys=None) -> None:
    """Check every chunk of every part; raises ``damaged`` at the first
    that fails."""
    path = Path(path)
    keys = _keys(keys)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, keys)
        for record in directory.streams():
            reader = _PartReader(stream, record.offset, record.length, keys,
                                 record.header)
            try:
                for index in range(reader._view.chunks):
                    reader._view.chunk(index)
            except container.FoamMeshFileError as error:
                raise ProjectFileError(error.code, error.message) from error
            finally:
                reader.close()


def create(path, folder, *, layout: ProjectLayout = DEFAULT_LAYOUT,
           keys=None, key_id: int | None = None,
           from_foamcad: bool = False, stop=None, committing=None) -> dict:
    """Write the case folder *folder* as the new project file *path* (the
    first Save of a case that has no file yet). *folder* is left as it is
    and no working folder is made. Returns :func:`describe` of the file.

    DP-7970. *stop* is asked while the file is written, and *committing* is
    called before it takes its name: the last moment it can be given up, by
    raising. Nothing is left of a file that was."""
    path = Path(path)
    folder = Path(folder)
    if not folder.is_dir():
        raise ProjectFileError(
            'no_case_folder', f'{folder} is not a folder, so no project '
            f'file was written from it.')
    if path.exists():
        raise ProjectFileError(
            'already_exists',
            f'{path.name} is already there, so it was not written over.')
    keys = _keys(keys)
    key_id = container._default_write_key_id() if key_id is None \
        else int(key_id)
    _assemble(path, working=folder, rewrite=PARTS, layout=layout, keys=keys,
              key_id=key_id,
              flags=FLAG_FROM_FOAMCAD if from_foamcad else 0,
              source=None, file_id=None, stop=stop,
              committing=committing and (lambda _stamp: committing()))
    return describe(path, keys=keys)


# --------------------------------------------------------------------------- #
# The working folder, its lock and what is left of one
# --------------------------------------------------------------------------- #

def default_work_root() -> Path:
    """``%LOCALAPPDATA%\\FoamMesh\\work`` (A3's default)."""
    base = os.environ.get('LOCALAPPDATA') or str(
        Path.home() / 'AppData' / 'Local')
    return Path(base) / 'FoamMesh' / 'work'


def no_working_folder(home, error) -> ProjectFileError:
    """DP-7792. The refusal when the working folder *home* cannot be made:
    one sentence for opening and for a new case, naming the setting."""
    return ProjectFileError(
        'no_working_folder',
        f'The working folder {home} could not be made: '
        f'{str(error.strerror or error).rstrip(".")}. Choose another working '
        f'folder in Settings > Preferences > OpenFOAM runtime.')


def _path_key(path: Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


#: DP-8183. How many letters of a file's name its two folders have. An undo
#: set aside with its mesher has a path of 159 characters in the case, and
#: Windows allows 259: under the default work root of a user with 20 letters
#: 41 are left for ``<id>/<working name>``.
_NAME_LETTERS = 12


def _file_digest(path) -> str:
    return hashlib.sha256(_path_key(path).encode('utf-8')).hexdigest()[:12]


def work_id(path) -> str:
    """The id of the working folder of the project file at *path*: the same
    for the same file however its path is spelled, so a second open finds
    the first one's lock."""
    path = Path(path)
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', path.stem).strip('._') or 'case'
    return f'{stem[:_NAME_LETTERS]}-{_file_digest(path)}'


def work_home(path, work_root=None) -> Path:
    """``<work root>/<id>``: the folder that holds the working folder, its
    ``work.json`` and its lock."""
    root = Path(work_root) if work_root is not None else default_work_root()
    return root / work_id(path)


def _working_name(path: Path) -> str:
    """DP-7474. The name of the working folder of *path*: the start of the
    file's stem. Whole, a long one left no room for the files in the case,
    and Windows drops a space or a dot at the end of a folder's name.
    DP-8183. Nor does it end in a part of the version."""
    name = path.stem[:_NAME_LETTERS]
    if name != path.stem:
        name = re.sub(r'-v?\d*$', '', name)
    return name.rstrip(' .') or 'case'


def _homes_named_before(path, *roots: Path) -> list[Path]:
    """DP-8183. The homes of the file at *path* that have more letters of
    its name: what was left there is still answered for."""
    return [one for root in dict.fromkeys(roots)
            for one in sorted(root.glob(f'*-{_file_digest(path)}'))]


def working_folder_for(path, work_root=None) -> Path:
    """Where the project file at *path* is unpacked: ``<work root>/<id>/
    <start of the file stem>``, an ordinary case folder while the file is
    open."""
    path = Path(path)
    return work_home(path, work_root) / _working_name(path)


@dataclass(frozen=True)
class WorkInfo:
    """What ``work.json`` says about a working folder."""

    home: Path
    working: Path
    project_file: Path
    file_id: str
    generation: int
    opened_at: str
    pid: int
    host: str
    #: DP-7456. The file was closed and this folder was to go with it.
    closed: bool = False
    #: DP-7459. The states of the file this folder belongs to: the one it
    #: was unpacked from or last saved as, and one a save was writing.
    stamps: tuple = ()

    @property
    def project_file_exists(self) -> bool:
        return self.project_file.is_file()

    def as_dict(self) -> dict:
        return {'home': str(self.home), 'working': str(self.working),
                'project_file': str(self.project_file),
                'file_id': self.file_id, 'generation': self.generation,
                'opened_at': self.opened_at, 'pid': self.pid,
                'host': self.host,
                'project_file_exists': self.project_file_exists}


def _write_work_info(home: Path, *, working: Path, project_file: Path,
                     file_id: str, generation: int,
                     opened_at: str | None = None, stamps=(),
                     closed: bool = False) -> None:
    inside = working.is_relative_to(home)
    document = {'working': working.relative_to(home).as_posix() if inside
                else working.name,
                'project_file': str(project_file),
                'file_id': file_id, 'generation': int(generation),
                'opened_at': opened_at or _now(), 'pid': os.getpid(),
                'host': socket.gethostname(),
                'stamps': [stamp for stamp in stamps if stamp],
                'closed': bool(closed)}
    _write_json(home / WORK_INFO_FILE, document)


def _write_json(target: Path, document: dict) -> None:
    temporary = target.with_name(target.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    replace_retrying(temporary, target)


def read_work_info(home) -> WorkInfo | None:
    """``work.json`` of the folder *home*; None when it holds none that can
    be read."""
    home = Path(home)
    try:
        raw = json.loads((home / WORK_INFO_FILE).read_text(encoding='utf-8'))
        return WorkInfo(
            home, home / str(raw['working']), Path(str(raw['project_file'])),
            str(raw.get('file_id', '')), int(raw.get('generation', 0)),
            str(raw.get('opened_at', '')), int(raw.get('pid', 0)),
            str(raw.get('host', '')), bool(raw.get('closed', False)),
            tuple(str(stamp) for stamp in raw.get('stamps') or ()))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _try_lock(home: Path) -> FileLock | None:
    """The lock of *home*, held; None when another holder has it.

    DP-6981: not thread-local. The window opens a file on one worker thread
    and closes it on another; a thread-local lock released there did
    nothing, so ``work.lock`` stayed open and its folder could not go."""
    lock = FileLock(str(home / WORK_LOCK_FILE), thread_local=False)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return None
    return lock


def lock_owner(path, work_root=None) -> dict | None:
    """Who has the project file at *path* open: ``work.json`` as a dict, or
    None when nobody does."""
    for home in dict.fromkeys((work_home(path), work_home(path, work_root))):
        if not home.is_dir():
            continue
        lock = _try_lock(home)
        if lock is None:
            info = _owner(path, home)
            return info.as_dict() if info is not None else {'home': str(home)}
        lock.release()
    return None


def _owner(path, home: Path) -> WorkInfo | None:
    """Who holds the lock of *home*, one of the homes of the file at
    *path*. The file may be unpacked in another one (DP-7470)."""
    for one in (*_recorded_homes(work_home(path)), home):
        info = read_work_info(one)
        if info is not None:
            return info
    return None


def _recorded_homes(place: Path) -> list[Path]:
    """What ``place.json`` of the folder *place* names, the last one the
    file was unpacked in first."""
    try:
        raw = json.loads((place / PLACE_FILE).read_text(encoding='utf-8'))
        return [Path(str(one)) for one in raw['homes']]
    except (OSError, ValueError, TypeError, KeyError):
        return []


class _Place:
    """DP-7470. The user's own place of one project file, the same whatever
    the work root is: the lock that says the file is open, and the record of
    the folders it is unpacked in."""

    def __init__(self, path: Path):
        self.folder = work_home(path)
        self.lock: FileLock | None = None
        #: The folders of earlier sessions that still hold work, or are on a
        #: disk that is not there now.
        self.earlier: list[Path] = []

    def take(self) -> bool:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = _try_lock(self.folder)
        return self.lock is not None

    def home_for(self, path: Path, work_root, leftover: str, keys: dict,
                 given=None) -> Path:
        """The home the file is to be opened in: the one of *work_root*,
        unless work that was left in another one is to be answered for
        first. With ``discard`` that work goes. *given* is the folder of
        :func:`open_project`'s *working*."""
        chosen = work_home(path, work_root)
        info = read_work_info(chosen)
        taken = given is not None or _is_leftover(
            info.working if info is not None
            else chosen / _working_name(path), info, path, keys)
        home, seen = chosen, {_path_key(chosen)}
        for one in (*_recorded_homes(self.folder), self.folder,
                    *_homes_named_before(path, chosen.parent,
                                         self.folder.parent)):
            if _path_key(one) in seen:
                continue
            seen.add(_path_key(one))
            info = read_work_info(one)
            if info is None or not (info.closed or info.working.is_dir()):
                if not one.parent.is_dir():         # its disk is not there
                    self.earlier.append(one)
                continue
            # DP-7456, DP-7457. What is left of a closed case is no work.
            if leftover == LEFTOVER_DISCARD or not _is_leftover(
                    info.working, info, path, keys):
                if one == self.folder:              # its lock is held here
                    _mark_closed(one, info)
                    _remove_swept(one)
                elif not discard_leftover(one):
                    self.earlier.append(one)
            elif home == chosen and not taken:
                home = one
            else:
                self.earlier.append(one)
        return home

    def record(self, home: Path | None) -> None:
        """Write which folders the file is unpacked in: *home* now."""
        homes = [str(one) for one in ([home] if home is not None else [])
                 + self.earlier]
        if homes in ([], [str(self.folder)]):
            _remove_quietly(self.folder / PLACE_FILE)
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        _write_json(self.folder / PLACE_FILE, {'homes': homes})

    def leave(self, home: Path) -> None:
        """The file is closed, or was not opened. What is left of it in
        *home* stays on record; an empty place goes."""
        info = read_work_info(home)
        left = info is not None and (info.closed or info.working.is_dir())
        try:
            self.record(home if left else None)
        except OSError:
            pass                    # the folder is found while the root is
        if self.lock is not None:
            self.lock.release()
        if not left and not self.earlier:
            _remove_quietly(self.folder / WORK_LOCK_FILE)
            try:
                self.folder.rmdir()
            except OSError:
                pass                # work of its own in it, or taken again


def _homes_on_record(*roots: Path):
    """Every folder with a ``work.json`` under *roots*, and those that a
    ``place.json`` there names."""
    seen = set()
    for root in dict.fromkeys(roots):
        try:
            children = sorted(one for one in root.iterdir() if one.is_dir())
        except OSError:
            continue
        for child in children:
            for home in (child, *_recorded_homes(child)):
                if _path_key(home) not in seen:
                    seen.add(_path_key(home))
                    yield home


def _was_moved_away(file: Path) -> bool:
    """Whether *file* is gone from a disk that is there. Of a disk that is
    not there nothing is known."""
    try:
        return bool(file.anchor) and Path(file.anchor).exists() \
            and not file.exists()
    except OSError:
        return False


def _bring_moved_work(path: Path, place: '_Place', work_root,
                      keys: dict) -> None:
    """DP-8921. Work that a crash left is found by the path of its file.
    When that file, or a folder it is in, was renamed or moved since, the
    file opened as it was last saved and nothing was said of the work.

    So the work of a file with this one's id that is not where it was goes
    into the folder of the file at *path*, to be answered for like any other.
    The work of a file that is still there is its own: *path* is a copy of
    it then. Work this file has under its own path comes first."""
    chosen = work_home(path, work_root)
    for own in (chosen, place.folder, *_recorded_homes(place.folder)):
        info = read_work_info(own)
        if info is not None and not info.closed and info.working.is_dir():
            return
    try:
        with _open_for_reading(path) as stream:
            directory = _read_directory(stream, path.name, keys)
    except (OSError, ProjectFileError):
        return                            # the open says what is wrong
    here, found = _path_key(path), []
    for home in _homes_on_record(chosen.parent, place.folder.parent):
        info = read_work_info(home)
        if (info is None or info.closed or not info.file_id
                or info.file_id != directory.file_id
                or _path_key(info.project_file) == here
                or not info.working.is_dir()
                or not info.working.is_relative_to(home)
                or not _was_moved_away(info.project_file)):
            continue
        found.append((directory.stamp in info.stamps, info.opened_at,
                      str(home), info))
    for *_order, info in sorted(found, key=lambda one: one[:3], reverse=True):
        lock = _try_lock(info.home)
        if lock is None:
            continue                      # open in a FoamMesh that is alive
        home = info.home.parent / work_id(path)
        try:
            home.mkdir(parents=True, exist_ok=True)
            working = free_folder(home / _working_name(path))
            working.parent.mkdir(parents=True, exist_ok=True)
            # The record first: it says nothing until the folder is there.
            _write_work_info(home, working=working,
                             project_file=path.resolve(),
                             file_id=info.file_id, generation=info.generation,
                             opened_at=info.opened_at, stamps=info.stamps)
            replace_retrying(info.working, working)
        except OSError as error:
            logger.warning('the work in %s could not be brought to %s: %s',
                           info.home, home, error)
            stale = read_work_info(home)
            if stale is not None and not stale.working.is_dir():
                _remove_quietly(home / WORK_INFO_FILE)
            lock.release()
            continue
        _remove_quietly(info.home / WORK_INFO_FILE)
        lock.release()
        _remove_empty_home(info.home)
        if home not in (chosen, place.folder):
            _write_json(place.folder / PLACE_FILE, {'homes': [
                str(home), *map(str, _recorded_homes(place.folder))]})
        logger.info('the work left of %s is now that of %s',
                    info.project_file, path)
        return


def remove_left(path, work_root=None) -> None:
    """Remove what is left unpacked, anywhere, of a project file at *path*
    that is not there and that nobody has open."""
    place = work_home(path)
    for home in dict.fromkeys((work_home(path, work_root),
                               *_recorded_homes(place), place)):
        if read_work_info(home) is None:
            _remove_tree(home)
        else:
            discard_leftover(home)        # DP-7456: marked while in use


def discard_unwritten(home: Path, path) -> None:
    """DP-8473. Remove the folder *home* of a project file at *path* that was
    not written. A file of it that another program has open keeps its folder:
    that is marked closed, so the next start, or the next case of that name,
    removes it. It stayed for good, as nothing said whose it was. The marked
    rest of an earlier version keeps its own mark."""
    info = read_work_info(home)
    if info is not None and info.closed:
        discard_leftover(home)
        return
    for wait in (0, 0.1, 0.2, 0.4):
        time.sleep(wait)
        _remove_tree(home)
        if not home.exists():
            return
    try:
        _write_work_info(home, working=home, project_file=Path(path),
                         file_id='', generation=0, closed=True)
    except OSError:
        logger.warning('%s could not be removed', home)


def leftover_working_folders(work_root=None) -> list[WorkInfo]:
    """The working folders under *work_root* that nobody holds: left by a
    crash, or by a close that kept the folder. Oldest first.

    Each is offered for recovery at the next start (Plan 35's offer, pointed
    here): ``open_project(info.project_file, leftover='adopt')`` opens the
    folder as it was left, and ``save`` packs it into its file.
    """
    root = Path(work_root) if work_root is not None else default_work_root()
    found = []
    try:
        homes = sorted(child for child in root.iterdir() if child.is_dir())
    except OSError:
        return []
    for home in homes:
        info = read_work_info(home)
        if info is None or not info.working.is_dir():
            continue
        lock = _try_lock(home)
        if lock is None:
            continue                      # open in a FoamMesh that is alive
        if info.closed:
            _remove_closed(home, lock)    # DP-7456: in use when it closed
            continue
        lock.release()
        if not _lacks_the_settings(info.working, info.project_file):
            found.append(info)
    return sorted(found, key=lambda info: (info.opened_at, str(info.home)))


def remove_closed_folders(work_root=None, keep=()) -> None:
    """DP-8493. Remove the working folders under *work_root* that were let go
    but could not be removed then. Those marked closed only: the lock of any
    other is not tried, so a file opened meanwhile is not found in use.
    *keep*: homes to leave alone, of a file about to be opened."""
    root = Path(work_root) if work_root is not None else default_work_root()
    kept = {_path_key(home) for home in keep}
    try:
        homes = [child for child in root.iterdir() if child.is_dir()]
    except OSError:
        return
    for home in homes:
        info = read_work_info(home)
        if info is None or not info.closed or _path_key(home) in kept:
            continue
        lock = _try_lock(home)
        if lock is None:
            continue
        info = read_work_info(home)
        if info is not None and info.closed:
            _remove_closed(home, lock)
        else:
            lock.release()                # taken up again meanwhile


def discard_leftover(home, moved: list | None = None) -> bool:
    """Remove the leftover working folder at *home*; whether it was removed.
    A folder that a live FoamMesh holds is left alone. Where exports in it
    went is added to *moved*."""
    home = Path(home)
    info = read_work_info(home)
    if info is None:
        return False
    lock = _try_lock(home)
    if lock is None:
        return False
    _mark_closed(home, info)
    _remove_closed(home, lock, moved)
    return not home.exists()


def _remove_tree(folder: Path) -> None:
    # DP-8183. A path in it may be longer than Windows allows.
    folder = long_paths.unlimited(folder)
    shutil.rmtree(folder, ignore_errors=True)
    # DP-9690. Everything in it is gone but the folder itself is not: Windows,
    # or a virus scanner, still has it in hand for a moment. A file that is
    # open is not waited for.
    end = time.monotonic() + EMPTY_FOLDER_SECONDS
    while _only_folders(folder) and time.monotonic() < end:
        time.sleep(0.02)
        shutil.rmtree(folder, ignore_errors=True)


#: How long an emptied folder is tried again (DP-9690).
EMPTY_FOLDER_SECONDS = 1.0


def _only_folders(folder) -> bool:
    """Whether *folder* is there and holds no file."""
    return os.path.isdir(folder) and not any(
        files for _root, _folders, files in os.walk(folder))


#: DP-7457. Without these a folder is not a case. A case written by the
#: facade alone keeps them at its root, one of the window under foammesh/.
_SETTINGS = ('configurations.h5', 'project.json')


def _settings_among(names) -> set[str]:
    return {name.rsplit('/', 1)[-1] for name in names
            if name.removeprefix('foammesh/') in _SETTINGS}


def _settings_in(folder: Path) -> set[str]:
    return {name for name in _SETTINGS
            if (folder / 'foammesh' / name).is_file()
            or (folder / name).is_file()}


def _lacks_the_settings(folder: Path, path: Path, keys=None) -> bool:
    """DP-7457. Whether *folder* is only what is left of a case: the project
    file at *path* holds the settings and the folder does not."""
    try:
        held = _settings_among(part_names(path, PART_STATE, keys=keys))
    except ProjectFileError:
        return False                      # nothing to judge it by
    return bool(held - _settings_in(folder))


def _mark_closed(home: Path, info: WorkInfo) -> None:
    """DP-7456. Say in ``work.json`` that its folder is to go, before any of
    it goes: what cannot be deleted now is not taken for a case later."""
    try:
        _write_work_info(home, working=info.working,
                         project_file=info.project_file, file_id=info.file_id,
                         generation=info.generation, stamps=info.stamps,
                         opened_at=info.opened_at, closed=True)
    except OSError:                       # a full disk
        _remove_quietly(home / WORK_INFO_FILE)


def _sweep(home: Path, moved: list | None = None) -> bool:
    """Empty *home* but for ``work.json``, ``place.json`` and the lock, which
    the caller holds; whether nothing else is left. A file another program has open, and
    a folder it stands in, stays. Exports go beside the project file first
    (DP-7969), and are added to *moved*."""
    left = False
    staying = _move_exports_out(home, moved)
    for child in list(home.iterdir()):
        if child.name in (WORK_INFO_FILE, WORK_LOCK_FILE, PLACE_FILE):
            continue
        if staying is not None and child in staying.parents:
            for other in list(child.iterdir()):
                if other == staying:
                    continue
                if other.is_dir():
                    _remove_tree(other)
                else:
                    _remove_quietly(other)
        elif child.is_dir():
            _remove_tree(child)
        else:
            _remove_quietly(child)
        left = left or child.exists()
    return not left


def _move_exports_out(home: Path, moved: list | None) -> Path | None:
    """DP-7969. What was exported into the working copy in *home* is the
    person's, and is not in the project file: move it to the ``exports``
    folder beside that file, under a free name. What was moved is added to
    *moved*. The folder of what could not be moved is answered: it stays, and
    the next sweep of *home* tries again."""
    info = read_work_info(home)
    if info is None or not info.working.is_relative_to(home):
        return None
    folder = info.working / 'exports'
    try:
        children = [child for child in folder.iterdir()
                    if not child.name.startswith(HANDOFF_STAGING)]
    except OSError:
        return None                       # nothing was exported there
    if not children:
        return None
    from . import project as projects
    target = projects.exports_beside(info.project_file)
    whole = info.project_file.parent.is_dir()
    for child in children if whole else ():
        try:
            target.mkdir(parents=True, exist_ok=True)
            kept = _move_beside(child, target)
        except OSError as error:
            whole = False
            logger.warning('%s could not be moved to %s: %s', child, target,
                           error)
            continue
        logger.info('%s was in the working copy of %s and is now %s',
                    child.name, info.project_file.name, kept)
        if moved is not None:
            moved.append(kept)
    if whole:
        return None
    logger.warning('Exported files of %s are kept in %s, because they could '
                   'not be moved to %s.', info.project_file.name, folder,
                   target)
    return folder


def _move_beside(source: Path, folder: Path) -> Path:
    """Move *source* into *folder*, whole or not at all: a name in use gets a
    number, and one that is the same file already is not kept twice."""
    kept, number = folder / source.name, 1
    while kept.exists():
        if _same_file(source, kept):
            _remove_quietly(source)
            return kept
        number += 1
        kept = folder / f'{source.stem}-{number}{source.suffix}'
    try:
        os.rename(source, kept)
        return kept
    except OSError:
        pass                              # another drive, or a file in use
    part = folder / f'{kept.name}.{secrets.token_hex(4)}.part'
    try:
        if source.is_dir():
            shutil.copytree(source, part)
        else:
            shutil.copy2(source, part)
        replace_retrying(part, kept)
    except OSError:
        if part.is_dir():
            _remove_tree(part)
        else:
            _remove_quietly(part)
        raise
    if source.is_dir():
        _remove_tree(source)
    else:
        _remove_quietly(source)
    return kept


def _same_file(one: Path, other: Path) -> bool:
    if not (one.is_file() and other.is_file()):
        return False
    first, second = one.stat(), other.stat()
    return first.st_size == second.st_size and \
        filecmp.cmp(one, other, shallow=False)


def _remove_closed(home: Path, lock: FileLock,
                   moved: list | None = None) -> None:
    """DP-7456. Remove *home*, marked closed, and let its *lock* go. The
    mark goes last, and stays while anything else does."""
    try:
        _remove_swept(home, moved)
    finally:
        lock.release()
    _remove_empty_home(home)


def _remove_swept(home: Path, moved: list | None = None) -> None:
    try:
        if _sweep(home, moved):
            _remove_quietly(home / WORK_INFO_FILE)
    except OSError:
        pass


def _remove_empty_home(home: Path) -> None:
    if not (home / WORK_INFO_FILE).exists():
        _remove_quietly(home / WORK_LOCK_FILE)
        try:
            home.rmdir()
        except OSError:
            pass                          # opened again, or still in use


def free_folder(first: Path) -> Path:
    """*first*, or, where that is in the way and cannot go, a folder of the
    same name in a numbered one beside it."""
    folder, number = first, 1
    while folder.exists():
        number += 1
        folder = first.parent / str(number) / first.name
    return folder


class OpenProject:
    """A project file that is open: its working folder and its lock.

    Made by :func:`open_project`. ``working`` is an ordinary case folder
    that every tool runs in; ``save`` packs parts of it back into the file;
    ``close`` lets the lock go and removes the folder.
    """

    def __init__(self, path: Path, home: Path, working: Path, lock: FileLock,
                 directory: Directory, layout: ProjectLayout, keys: dict,
                 place: _Place, unchanged: _Unchanged, stamps=(),
                 recovered: bool = False):
        self.path = path
        self.home = home
        self.working = working
        self.layout = layout
        self._lock = lock
        self._place = place
        self._directory = directory
        self._keys = keys
        self._unchanged = unchanged
        self._saving = threading.Lock()
        self._closed = False
        #: DP-9139. Why nothing is saved into the file, when it was opened
        #: for reading only; '' when it may be.
        self.reading_only = ''
        #: DP-7969. Where close put what had been exported into the folder.
        self.exports_moved: list[Path] = []
        #: DP-7459. The states of the file this folder belongs to.
        self._stamps = tuple(stamps) or (directory.stamp,)
        #: The working folder is one that was left, not the file's state.
        self._recovered = recovered

    # -- reading -------------------------------------------------------- #
    @property
    def file_id(self) -> str:
        return self._directory.file_id

    @property
    def generation(self) -> int:
        return self._directory.generation

    @property
    def is_open(self) -> bool:
        return not self._closed

    @property
    def notice(self) -> str:
        """DP-7797. What the person has to know before a save: the file
        lacks its last save, and an earlier state was opened. '' when it does
        not, and once the file was saved from here."""
        older = self._directory.older
        if not older or self._recovered:
            return ''
        name = self.path.name
        why = (f'{name} is not whole: its end is missing, as after a copy or '
               'a download that stopped early.' if older == CUT else
               f'{name} is damaged: the record of its last save cannot be '
               'read.')
        record = self._directory.parts.get(PART_STATE)
        try:
            when = ' on ' + datetime.fromisoformat(
                record.saved_at.replace('Z', '+00:00')).astimezone().strftime(
                    '%Y-%m-%d %H:%M')
        except (AttributeError, ValueError):
            when = ''
        return (f'{why} What was saved last is not in it, so it was opened '
                f'as it was saved before that{when}. Look for a whole copy '
                f'of the file before you save: a save writes this earlier '
                f'state into {name}.')

    def parts(self) -> dict:
        """The parts the file holds now: ``{name: {offset, length, ...}}``."""
        return {name: record.public()
                for name, record in self._directory.parts.items()}

    # -- what a save must not do ----------------------------------------- #
    @property
    def read_only(self) -> bool:
        """Whether a save cannot go into the file as it stands: it was
        opened for reading only, or it is marked so."""
        return bool(self.reading_only) or _read_only(self.path)

    def refusal(self, parts=PARTS, *, files=None,
                mesh_may_go: bool = False) -> ProjectFileError | None:
        """Why a save into the open file is not made as it is; None when
        nothing speaks against it. ``changed_outside`` (DP-7459): the file is
        not the one this folder was unpacked from or last saved as.
        ``file_missing`` (DP-8920): the file is not where it was.
        ``would_lose_work`` (DP-7457): the folder lacks what the file holds,
        and nobody removed it here (*mesh_may_go*: the mesh was). *parts* and
        *files* are what the save would write."""
        name = self.path.name
        if self.reading_only:                             # DP-9139
            return ProjectFileError('opened_read_only', self.reading_only,
                                    path=str(self.path))
        if not self.path.is_file():
            if not self._directory.generation:
                return None               # recovered: there was none to save
            time.sleep(0.2)               # a save may be putting it in place
        if not self.path.is_file():
            return ProjectFileError('file_missing', (
                f'{name} is not in {self.path.parent} any more: the file or '
                f'its folder was moved, renamed or deleted while it was open '
                f'here, or its disk is not connected. Nothing was saved. Put '
                f'it back, or use File\u00a0→\u00a0Save case as.'),
                path=str(self.path))
        if _read_only(self.path):       # DP-9541: said before, not after
            return _not_written(PermissionError(), self.path)
        try:
            with _open_for_reading(self.path) as stream:
                directory = _read_directory(stream, name, self._keys)
                held = {part: self._names(stream, directory, part)
                        for part in (PART_STATE, PART_GEOMETRY, PART_MESH,
                                     PART_RUNS) if part in parts}
        except ProjectFileError as error:
            if error.code == 'unreadable':
                return ProjectFileError('not_written', (
                    f'{name} could not be saved. {error.message} The saved '
                    f'file was left as it was, and your changes are still in '
                    f'the open case. Save again when the file can be read, '
                    f'or use File\u00a0→\u00a0Save case as.'))
            return ProjectFileError('changed_outside', (
                f'{name} was changed outside FoamMesh while it was open here, '
                f'and it cannot be read now. Nothing was saved into it.'),
                path=str(self.path), readable=False)
        if directory.stamp not in self._stamps:
            return ProjectFileError('changed_outside', (
                f'{name} was changed outside FoamMesh while it was open here: '
                f'by another computer, or by a program that syncs or restores '
                f'files. Nothing was saved into it, so it still holds that '
                f'change.'), path=str(self.path), readable=True)
        lost = []

        def there(part, name):
            aside = (files or {}).get(part)
            return (self.working / name).is_file() if aside is None \
                else any(name == entry for entry, _path in aside)
        if _settings_among(held.get(PART_STATE, ())) - {
                name for name in _SETTINGS if there(PART_STATE, name)
                or there(PART_STATE, f'foammesh/{name}')}:
            lost.append('the settings')
        manifest = 'foammesh/geometry/manifest.json'
        if manifest in held.get(PART_GEOMETRY, ()) and not there(
                PART_GEOMETRY, manifest):
            lost.append('the geometry')
        if not mesh_may_go and (any(
                entry.endswith('/polyMesh/points')
                and not (self.working / entry).is_file()
                for entry in held.get(PART_MESH, ())) or (
                    any(_RUN_MESH.match(entry)
                        for entry in held.get(PART_RUNS, ()))
                    and not _runs_with_their_mesh(self.working))):
            lost.append('the mesh')
        if not lost:
            return None
        return ProjectFileError('would_lose_work', (
            f'{name} was not saved: {" and ".join(lost)} it holds cannot be '
            f'found in the working folder {self.working} any more, and '
            f'FoamMesh did not remove it. The saved file was left as it '
            f'was.'), path=str(self.path), lost=lost)

    def _names(self, stream, directory: Directory, part: str) -> list[str]:
        record = directory.parts.get(part)
        if record is None:
            return []
        reader = _PartReader(stream, record.offset, record.length, self._keys,
                             record.header)
        try:
            return reader.names()
        finally:
            reader.close()

    def held(self) -> dict[str, tuple]:
        """DP-8170. What the project file holds, as :func:`signatures` says
        it of a folder. No content is read. Nothing for a file that is gone."""
        found: dict[str, list] = {part: [] for part in PARTS}
        if self.path.is_file():
            with _open_for_reading(self.path) as stream:
                directory = _read_directory(stream, self.path.name, self._keys)
                for part, record in [*directory.parts.items(), *(
                        (PART_STATE, one) for one in directory.kept.values())]:
                    reader = _PartReader(stream, record.offset, record.length,
                                         self._keys, record.header)
                    try:
                        found.setdefault(part, []).extend(reader.rows())
                    finally:
                        reader.close()
        return {part: tuple(sorted(rows, key=_walked))
                for part, rows in found.items()}

    def read(self, part: str, name: str) -> bytes:
        """One file of one part, as the project file holds it."""
        return read_part_entry(self.path, part, name, keys=self._keys)

    def _committing(self, stamp: str) -> None:
        """The file is about to name the state *stamp*: a save killed from
        here on leaves a folder that belongs to either."""
        self._stamps = tuple(dict.fromkeys(self._stamps + (stamp,)))
        self._write_info()

    def _write_info(self) -> None:
        _write_work_info(self.home, working=self.working,
                         project_file=self.path,
                         file_id=self._directory.file_id,
                         generation=self._directory.generation,
                         stamps=self._stamps)

    # -- saving --------------------------------------------------------- #
    def save(self, parts=(PART_STATE,), *, destination=None,
             compact=None, stop=None, mesh_read=None, files=None,
             over: bool = False, mesh_may_go: bool = False,
             keep_mesh: bool = False) -> dict:
        """Pack *parts* of the working folder into the file.

        Into the open file, the save is an append and a commit (the module's
        notes): every other part is neither read nor written, and a save
        that fails or is killed leaves the file reading as it was. One save
        runs at a time: a second caller (the background mesh pack and a
        Save) waits for the first.

        *compact* None compacts when the dead space calls for it (after a
        mesh or geometry repack, or when it outgrows the live bytes); True
        always, False never. A compaction that cannot run (the file is held
        open by a reader) leaves the file as the save committed it.

        With *destination*, the whole file is written there as a new file
        (Save as) and this object stays on its own file.

        *stop*, *mesh_read*, *files* and *keep_mesh* are those of
        :func:`_append_save`;
        *stop* is asked while waiting for another save too.

        A save into the open file is refused as :meth:`refusal` says. With
        *over* it is written whole over whatever is there: every part from
        the working folder, nothing kept of the file.
        """
        self._require_open()
        with self._one_save(stop):
            target = Path(destination) if destination is not None \
                else self.path
            own = _path_key(target) == _path_key(self.path)
            if own and (not over or self.reading_only):
                refused = self.refusal(
                    (parts,) if isinstance(parts, str) else parts,
                    files=files, mesh_may_go=mesh_may_go)
                if refused is not None:
                    raise refused
            remove_stale_writing(target)
            if own and over:
                directory = _assemble(
                    self.path, working=self.working, rewrite=PARTS,
                    layout=self.layout, keys=self._keys,
                    key_id=self._directory.key_id,
                    flags=self._directory.flags, source=None,
                    file_id=self._directory.file_id,
                    generation=self._directory.generation + 1,
                    unchanged=self._unchanged, committing=self._committing)
            elif own and self.path.is_file():
                directory = _append_save(
                    self.path, working=self.working, rewrite=parts,
                    layout=self.layout, keys=self._keys, stop=stop,
                    mesh_read=mesh_read, files=files,
                    unchanged=self._unchanged,
                    committing=self._committing, keep_mesh=keep_mesh)
                if compact or (compact is None and _should_compact(
                        directory, _check_rewrite(self.path, parts,
                                                  self._keys,
                                                  directory.key_id))):
                    directory = self._compact(directory)
            else:
                directory = _assemble(
                    target, working=self.working,
                    rewrite=PARTS if not self.path.is_file() and own
                    else parts,
                    layout=self.layout, keys=self._keys,
                    key_id=self._directory.key_id,
                    flags=self._directory.flags,
                    source=self.path if self.path.is_file() else None,
                    file_id=self._directory.file_id if own
                    else secrets.token_hex(16),
                    generation=(self._directory.generation + 1) if own
                    else 1, files=files, unchanged=self._unchanged,
                    committing=self._committing if own else None, stop=stop)
            if own:
                self._saved_as(directory)
            return {name: record.public()
                    for name, record in directory.parts.items()}

    def save_beside(self, destination) -> None:
        """DP-7459. Write the working folder whole as the new file
        *destination*, and nothing into the open one."""
        self._require_open()
        with self._one_save(None):
            _assemble(Path(destination), working=self.working, rewrite=PARTS,
                      layout=self.layout, keys=self._keys,
                      key_id=self._directory.key_id,
                      flags=self._directory.flags, source=None, file_id=None,
                      unchanged=self._unchanged)

    def _saved_as(self, directory: 'Directory') -> None:
        self._directory = directory
        self._stamps = (directory.stamp,)
        self._write_info()

    @contextmanager
    def _one_save(self, stop):
        while not self._saving.acquire(timeout=-1 if stop is None else 0.02):
            if stop():
                raise PackStopped()
        try:
            yield
        finally:
            self._saving.release()

    def _compact(self, directory: 'Directory') -> 'Directory':
        try:
            return _assemble(
                self.path, working=None, rewrite=(), layout=self.layout,
                keys=self._keys, key_id=directory.key_id,
                flags=directory.flags, source=self.path,
                file_id=directory.file_id,
                generation=directory.generation + 1,
                committing=self._committing)
        except ProjectFileError:
            return directory

    def compact(self) -> dict:
        """Write the file afresh without its dead space."""
        self._require_open()
        with self._saving:
            if self.path.is_file():
                with _open_for_reading(self.path) as stream:
                    current = _read_directory(stream, self.path.name,
                                              self._keys)
                if current.stamp in self._stamps:           # DP-7459
                    self._saved_as(self._compact(current))
        return self.parts()

    @property
    def dead_bytes(self) -> int:
        return dead_bytes(self._directory)

    def save_all(self) -> dict:
        """Pack every part (the first save after a recovery, Save as)."""
        return self.save(PARTS, mesh_may_go=True)

    # -- closing -------------------------------------------------------- #
    def close(self, *, remove: bool = True) -> None:
        """Let the lock go. With *remove* (the default) the working folder
        is removed; without, it stays as a leftover that the next start
        offers to recover (a close without saving)."""
        if self._closed:
            return
        with self._saving:
            self._closed = True
            if remove:
                info = read_work_info(self.home)
                if info is not None:
                    _mark_closed(self.home, info)
                _remove_swept(self.home, self.exports_moved)
            if self._lock is not self._place.lock:
                self._lock.release()
                _remove_empty_home(self.home)
            self._place.leave(self.home)

    def _require_open(self) -> None:
        if self._closed:
            raise ProjectFileError(
                'closed', f'{self.path.name} is closed, so nothing was '
                f'saved into it.')

    def __enter__(self) -> 'OpenProject':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


LEFTOVER_REFUSE = 'refuse'
LEFTOVER_ADOPT = 'adopt'
LEFTOVER_DISCARD = 'discard'


def _since(stamp: str) -> str:
    """DP-9208. A stored UTC stamp in the time of the person's own clock:
    ``since 14:05``, with the day when it is not today."""
    try:
        moment = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
    except ValueError:
        return ''
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone()
    day = ''
    if moment.date() != datetime.now().astimezone().date():
        day = f'{moment.day} {moment.strftime("%b")} '
    return f'since {day}{moment.strftime("%H:%M")}'


def _already_open(path: Path, home: Path) -> ProjectFileError:
    info = _owner(path, home)
    who = ''
    details = {'home': str(home)}
    if info is not None:
        where = ('' if info.host == socket.gethostname()
                 else f'on {info.host}')
        said = ', '.join(filter(None, (where, _since(info.opened_at))))
        who = f' ({said})' if said else ''
        details.update(info.as_dict())
    return ProjectFileError(
        'already_open',
        f'{path.name} is already open in FoamMesh{who}, so it was not '
        f'opened a second time. Close it there first.', **details)


def open_project(path, *, work_root=None, leftover: str = LEFTOVER_REFUSE,
                 layout: ProjectLayout = DEFAULT_LAYOUT,
                 keys=None, working=None) -> OpenProject:
    """Open the project file at *path* into its working folder.

    *work_root* is where working folders are kept (A3's preference;
    :func:`default_work_root` when None). The file's lock is taken first: a
    file that is open already is refused with ``already_open`` and the
    reason. A working folder left from before is refused with
    ``leftover_working_folder`` unless *leftover* says what to do with it:
    ``'adopt'`` opens the folder as it was left (recovery), ``'discard'``
    removes it and unpacks the file afresh. *working* is the folder to adopt
    when no ``work.json`` names it (a case written there for a new file).

    DP-7456, DP-7457. Only a folder that is a case is a leftover. What is
    left of a closed one is never refused, adopted or discarded: the file is
    opened as if it were not there.
    """
    path = Path(path).expanduser()
    if leftover not in (LEFTOVER_REFUSE, LEFTOVER_ADOPT, LEFTOVER_DISCARD):
        raise ValueError(f'leftover is refuse, adopt or discard, not {leftover!r}')
    keys = _keys(keys)
    adopting = leftover == LEFTOVER_ADOPT
    if not path.is_file() and not adopting:
        raise ProjectFileError(
            'unreadable', f'{path} is not there, so it was not opened.')
    home = work_home(path, work_root)
    place = _Place(path)
    try:
        if not place.take():
            raise _already_open(path, place.folder)
        if working is None and path.is_file():
            _bring_moved_work(path, place, work_root, keys)
        home = place.home_for(path, work_root, leftover, keys, working)
        home.mkdir(parents=True, exist_ok=True)
        lock = place.lock if _path_key(home) == _path_key(place.folder) \
            else _try_lock(home)
        if lock is None:
            raise _already_open(path, home)
        place.record(home)
    except OSError as error:
        place.leave(home)
        raise no_working_folder(home, error) from error
    except ProjectFileError:
        if place.lock is not None:
            place.leave(home)
        raise
    first = home / _working_name(path)
    given, working = working, first
    try:
        remove_stale_writing(path)
        directory = None
        if path.is_file():
            with _open_for_reading(path) as stream:
                directory = _read_directory(stream, path.name, keys)
        left = read_work_info(home)
        if given is not None and (left is None or left.closed):
            working, left = Path(given), None
        elif left is not None:
            working = left.working
        found = _is_leftover(working, left, path, keys)
        if found and leftover == LEFTOVER_REFUSE:
            raise _left_over(path, home, working, left, directory, keys)
        if not found and adopting and directory is None:
            raise ProjectFileError(
                'nothing_to_recover',
                f'{path.name} is not there and has no working folder left, '
                f'so there is nothing to recover.')
        if not found or leftover == LEFTOVER_DISCARD:
            if left is not None and not left.closed:
                _mark_closed(home, left)
            _sweep(home)
            working, left = free_folder(first), None
        if directory is None:
            # Recovery of a folder whose file is gone: the first save
            # writes every part into a new file.
            directory = Directory(
                (left.file_id if left is not None else '')
                or secrets.token_hex(16), 0, FLAG_PROJECT,
                container._default_write_key_id(), {})
            if directory.key_id not in keys:
                directory = Directory(directory.file_id, 0, FLAG_PROJECT,
                                      max(keys), {})
        unchanged = _Unchanged()
        recovered = working.exists()
        if not recovered:
            _unpack(path, directory, working, keys, unchanged)
        elif adopting:
            settle(working, roots=directory.folders)
        _remove_tree(_unpacking(working))
        # DP-7459. An adopted folder stays the state of the file it was
        # opened from, whoever wrote the file since.
        stamps = left.stamps if left is not None and left.stamps \
            else (directory.stamp,)
        _write_work_info(home, working=working, project_file=path.resolve(),
                         file_id=directory.file_id,
                         generation=directory.generation, stamps=stamps)
    except BaseException as error:
        if lock is not place.lock:
            lock.release()
            _remove_empty_home(home)
        place.leave(home)
        if isinstance(error, OSError):
            if long_paths.was_too_long(error):                  # DP-8163
                raise ProjectFileError(
                    'not_opened', f'{path.name} was not opened: '
                    + long_paths.no_room(working)) from error
            raise ProjectFileError(
                'not_opened',
                f'{path.name} could not be unpacked into {working}: '
                f'{error.strerror or error}.') from error
        raise
    return OpenProject(path.resolve(), home, working, lock, directory,
                       layout, keys, place, unchanged, stamps, recovered)


def _is_leftover(working: Path, left: WorkInfo | None, path: Path,
                 keys: dict) -> bool:
    """Whether *working* is a case somebody left there."""
    if not working.is_dir() or (left is not None and left.closed):
        return False
    if left is None and not any(working.iterdir()):
        return False
    return not _lacks_the_settings(working, path, keys)


def _left_over(path: Path, home: Path, working: Path, left: WorkInfo | None,
               directory: Directory | None, keys: dict) -> ProjectFileError:
    """The refusal that offers *working* for recovery, with what a person
    has to know to choose (DP-7459): whether the file was written by somebody
    else since, and whether the folder lacks a mesh the file holds."""
    newer = left is not None and directory is not None and (
        directory.stamp not in left.stamps if left.stamps
        else (directory.file_id, directory.generation)
        != (left.file_id, left.generation))
    message = (f'{path.name} has a working folder left from an earlier '
               f'session ({working}). Recover it or discard it before the '
               f'file is opened.')
    if newer:
        message += (f' {path.name} was changed after that session, by another '
                    f'computer or program, so the two are not the same case '
                    f'any more.')
    no_mesh = (directory is not None and PART_MESH in directory.parts
               and not any((working / 'constant').glob('**/polyMesh/points')))
    if no_mesh:
        message += ' The folder holds no mesh; the file does.'
    return ProjectFileError(
        'leftover_working_folder', message,
        **{**(left.as_dict() if left is not None
              else {'home': str(home), 'working': str(working)}),
           'file_is_newer': newer, 'folder_has_no_mesh': no_mesh})


def _settle_run_times(staging: Path) -> None:
    """DP-7455. A run folder is as old as its newest file: runs are told
    apart by that."""
    for run in (staging / 'foammesh' / 'runs').glob('*/'):
        stamps = [path.stat().st_mtime_ns
                  for path in run.iterdir() if path.is_file()]
        if stamps:
            os.utime(run, ns=(max(stamps), max(stamps)))


def _unpacking(working: Path) -> Path:
    return working.with_name(working.name + '.unpacking')


def _refuse_no_room(path: Path, names, working: Path) -> None:
    """DP-8183. Unpacked by way of a folder without Windows' limit, a file
    with a longer path would be there and could not be read."""
    longest = max(map(len, names), default=0)
    if (len(str(working)) + 1 + longest > long_paths.FILE_LIMIT
            and long_paths.limited()):
        raise ProjectFileError('not_opened', f'{path.name} was not opened: '
                               + long_paths.no_room(working))


def _unpack(path: Path, directory: Directory, working: Path,
            keys: dict, unchanged: _Unchanged) -> None:
    """Every part of the file into *working*, by way of a staging folder so
    a half-unpacked case is never taken for a whole one. *unchanged* is told
    how the files of the kept folders look (DP-7473)."""
    staging = _unpacking(working)
    if long_paths.limited():
        staging = long_paths.unlimited(staging)
    _remove_tree(staging)
    staging.mkdir(parents=True)
    try:
        with _open_for_reading(path) as stream:
            for record in directory.folders_of():
                reader = _PartReader(stream, record.offset, record.length,
                                     keys, record.header, directory.files)
                try:
                    _refuse_no_room(path, reader.names(), working)
                    reader.extract_all(staging)
                    if record.name in directory.kept:
                        entries = sorted((name, staging / name)
                                         for name in reader.names())
                        unchanged.remember(
                            record.header, unchanged.look(entries), entries,
                            time.time_ns())
                finally:
                    reader.close()
        # DP-7595. The file may have been packed under another name, in
        # another folder or by another user.
        settle(staging, working.resolve(), roots=directory.folders)
        _settle_run_times(staging)
        replace_retrying(staging, working)
    except BaseException:
        _remove_tree(staging)
        raise


def recover(info: WorkInfo, *, work_root=None,
            layout: ProjectLayout = DEFAULT_LAYOUT, keys=None,
            save: bool = True) -> OpenProject:
    """Open the leftover working folder *info* (from
    :func:`leftover_working_folders`) and, with *save*, pack all of it into
    its file. The project comes back open, on the recovered folder."""
    root = work_root if work_root is not None else info.home.parent
    project = open_project(info.project_file, work_root=root,
                           leftover=LEFTOVER_ADOPT, layout=layout, keys=keys)
    if save:
        try:
            project.save_all()
        except BaseException:
            project.close(remove=False)
            raise
    return project


__all__ = [
    'DEFAULT_LAYOUT', 'LEFTOVER_ADOPT', 'LEFTOVER_DISCARD', 'LEFTOVER_REFUSE',
    'OpenProject', 'PackStopped', 'PARTS', 'PART_GEOMETRY', 'PART_HANDOFF', 'PART_MESH',
    'PART_RUNS', 'PART_STATE', 'PROJECT_CONTAINER', 'ProjectFileError', 'ProjectLayout',
    'SUFFIX', 'WorkInfo', 'create', 'default_work_root', 'describe',
    'dead_bytes', 'discard_leftover', 'is_project_file',
    'remove_stale_writing', 'leftover_working_folders',
    'lock_owner', 'open_project', 'part_names', 'read_part_entry',
    'read_work_info', 'recover', 'remove_left', 'signatures', 'verify', 'work_home', 'work_id',
    'working_folder_for',
]
