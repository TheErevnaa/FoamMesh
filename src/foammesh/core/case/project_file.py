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

* **A part** (``state``, ``geometry``, ``mesh``, ``handoff``) is, byte for
  byte, a complete container-1 stream as ``foammesh_file`` writes it: its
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

Nothing here imports Qt.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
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

SUFFIX = container.SUFFIX
MAGIC = container.MAGIC
#: The container number of a project file; a hand-over ``.foammesh`` is 1.
PROJECT_CONTAINER = 2
FLAG_FROM_FOAMCAD = container.FLAG_FROM_FOAMCAD
FLAG_PROJECT = 0x0004

PART_STATE = 'state'
PART_GEOMETRY = 'geometry'
PART_MESH = 'mesh'
PART_HANDOFF = 'handoff'
#: The parts, in the order they stand in the file (section 11.4).
PARTS = (PART_STATE, PART_GEOMETRY, PART_MESH, PART_HANDOFF)

DIRECTORY_ENTRY = 'directory.json'
DIRECTORY_SCHEMA = 'foammesh.project'
DIRECTORY_VERSION = 1

#: Beside the working folder, in ``<work root>/<id>``.
WORK_INFO_FILE = 'work.json'
WORK_LOCK_FILE = 'work.lock'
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
_COPY_BYTES = 1 << 20
#: A directory larger than this is not a directory (a damaged header).
_MAX_DIRECTORY_BYTES = 16 * 1024 * 1024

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


# --------------------------------------------------------------------------- #
# Which file of the working folder belongs to which part
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class ProjectLayout:
    """Which files of a working folder go into which part, and which stay.

    Each rule is a regular expression matched against the file's path
    relative to the working folder, with forward slashes. ``unpacked`` is
    asked first (a match is never packed), then ``geometry``, ``mesh`` and
    ``handoff``; everything left is ``state``.
    """

    unpacked: tuple[str, ...]
    geometry: tuple[str, ...]
    mesh: tuple[str, ...]
    handoff: tuple[str, ...]

    def part_of(self, relative: str) -> str | None:
        """The part the file *relative* belongs to; None when it stays."""
        text = str(relative).replace('\\', '/')
        for pattern in self.unpacked:
            if re.search(pattern, text, re.IGNORECASE):
                return None
        for part in (PART_GEOMETRY, PART_MESH, PART_HANDOFF):
            for pattern in getattr(self, part):
                if re.search(pattern, text, re.IGNORECASE):
                    return part
        return PART_STATE


#: Section 11.4. Locks and session files name a process that will not hold
#: the reopened case; logs, run folders, earlier-step checkpoints, the
#: autosave and plain exports stay in the working folder and are not packed.
DEFAULT_LAYOUT = ProjectLayout(
    unpacked=(
        r'^foammesh/(cache|logs|runs|autosave)(/|$)',
        # A case written by the facade alone keeps these at its root, one
        # the window wrote under foammesh/ (DP-6910).
        r'^(foammesh/)?(case\.lock|case\.lock\.info\.json|lease\.json|log\.txt)$',
        r'^(foammesh/)?facade\.session\.(lock|lock\.json|json)$',
        r'^(foammesh/)?event_journal\.sqlite3-(wal|shm)$',
        r'^exports(/|$)',
        r'^processor[0-9]+(/|$)',
        r'^log\.[^/]*$',
        r'(^|/)[^/]*\.foammesh-staging-[^/]*(/|$)',
    ),
    geometry=(r'^foammesh/geometry/', r'^constant/triSurface/'),
    mesh=(r'^constant/polyMesh/', r'^constant/[^/]+/polyMesh/'),
    # DP-7037: the one earlier hand-off kept after the mesh changed.
    handoff=(r'^foammesh/handoff/', r'^foammesh/handoff_previous/'),
)


def _skipped_folder(layout: ProjectLayout, relative: str) -> bool:
    """Whether every file under the folder *relative* stays unpacked, so the
    walk need not go in (``processor*``, logs, runs, exports)."""
    text = relative.replace('\\', '/') + '/'
    return any(re.search(pattern, text, re.IGNORECASE)
               for pattern in layout.unpacked)


def _walk_parts(working: Path, layout: ProjectLayout):
    """``(part, entry name, path)`` of every packed file of *working*."""
    root = Path(working)
    for folder, folders, files in os.walk(root):
        base = Path(folder).relative_to(root).as_posix()
        base = '' if base == '.' else base + '/'
        folders[:] = sorted(name for name in folders
                            if not _skipped_folder(layout, base + name))
        for name in sorted(files):
            relative = base + name
            part = layout.part_of(relative)
            if part is not None:
                yield part, relative, Path(folder) / name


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


def _write_stream(out, entries, key: bytes, key_id: int, chunk_bytes: int):
    """Write *entries* (``(name, path | bytes)``) at ``out``'s position as
    one container-1 stream. Returns ``(header, length, count, plain)``."""
    prefix = secrets.token_bytes(8)
    header = container._HEADER.pack(
        MAGIC, container.CONTAINER_VERSION, 0, key_id, prefix,
        int(chunk_bytes))
    start = out.tell()
    out.write(header)
    sink = container._EncryptingSink(out, container._cipher(key), header,
                                     prefix, int(chunk_bytes))
    count = 0
    archive = zipfile.ZipFile(sink, 'w', compression=zipfile.ZIP_DEFLATED,
                              compresslevel=container._COMPRESS_LEVEL,
                              allowZip64=True)
    try:
        for name, source in entries:
            name = container.safe_entry_name(name)
            stamp = (1980, 1, 1, 0, 0, 0)
            if not isinstance(source, (bytes, bytearray)):
                stamp = _zip_time(os.stat(source).st_mtime)
            info = zipfile.ZipInfo(name, date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            with archive.open(info, 'w', force_zip64=True) as target:
                if isinstance(source, (bytes, bytearray)):
                    target.write(source)
                else:
                    with open(source, 'rb') as origin:
                        shutil.copyfileobj(origin, target, _COPY_BYTES)
            count += 1
    finally:
        archive.close()
    sink.finish()
    return header, out.tell() - start, count, sink.plain_bytes


def _zip_time(seconds: float) -> tuple:
    try:
        moment = time.localtime(seconds)
    except (OverflowError, OSError, ValueError):
        return (1980, 1, 1, 0, 0, 0)
    if moment.tm_year < 1980:
        return (1980, 1, 1, 0, 0, 0)
    return (min(moment.tm_year, 2107), moment.tm_mon, moment.tm_mday,
            moment.tm_hour, moment.tm_min, moment.tm_sec)


class _PartReader:
    """An open part: its zip archive, read through the chunk reader."""

    def __init__(self, stream, offset: int, length: int, keys: dict,
                 expected_header: bytes | None = None):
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

    def read(self, name: str) -> bytes:
        try:
            return self.archive.read(name)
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
                with self.archive.open(item, 'r') as source, \
                        open(target, 'wb') as output:
                    shutil.copyfileobj(source, output, _COPY_BYTES)
                try:
                    stamp = time.mktime(tuple(item.date_time) + (0, 0, -1))
                    os.utime(target, (stamp, stamp))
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

    def as_document(self) -> dict:
        return {'offset': self.offset, 'length': self.length,
                'header': base64.b64encode(self.header).decode('ascii'),
                'entries': self.entries, 'plain_bytes': self.plain_bytes,
                'saved_at': self.saved_at}

    def public(self) -> dict:
        """What a caller may be told: no header bytes."""
        return {'name': self.name, 'offset': self.offset,
                'length': self.length, 'entries': self.entries,
                'plain_bytes': self.plain_bytes, 'saved_at': self.saved_at}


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


def _read_directory(stream, name: str, keys: dict) -> Directory:
    """The committed directory: the newest commit slot whose CRC holds.

    A slot that fails its CRC was being written when a save was killed; the
    other slot then names the state before that save. A slot whose CRC holds
    names a directory that was synced before the slot was written, so a
    directory that does not read under it is damage, never a crash.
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
    generation, offset, length, _index = slots[0]
    if (length > _MAX_DIRECTORY_BYTES or offset < DATA_OFFSET
            or offset + length > size):
        raise ProjectFileError('damaged', DAMAGED)
    reader = _PartReader(stream, offset, length, keys)
    try:
        try:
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
    parts = {}
    taken = [(offset, offset + length)]
    try:
        for part in PARTS:
            raw = (document.get('parts') or {}).get(part)
            if raw is None:
                continue
            record = PartRecord(
                part, int(raw['offset']), int(raw['length']),
                base64.b64decode(raw['header']), int(raw.get('entries', 0)),
                int(raw.get('plain_bytes', 0)), str(raw.get('saved_at', '')))
            start, end = record.offset, record.offset + record.length
            if (start < DATA_OFFSET or record.length <= 0 or end > size
                    or len(record.header) != container.HEADER_BYTES
                    or any(start < other_end and other_start < end
                           for other_start, other_end in taken)):
                raise ProjectFileError('damaged', DAMAGED)
            taken.append((start, end))
            parts[part] = record
    except (KeyError, TypeError, ValueError) as error:
        raise ProjectFileError('damaged', DAMAGED) from error
    return Directory(str(document.get('file_id', '')), generation, flags,
                     key_id, parts, offset, length, size)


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


def _write_directory(out, directory_fields: dict, records: dict, *,
                     keys: dict, key_id: int) -> tuple[int, int]:
    """Append the directory at ``out``'s position; ``(offset, length)``."""
    offset = out.tell()
    document = dict(directory_fields)
    document.update({'schema': DIRECTORY_SCHEMA,
                     'schemaVersion': DIRECTORY_VERSION,
                     'directory_offset': int(offset),
                     'parts': {name: record.as_document()
                               for name, record in records.items()}})
    body = (json.dumps(document, indent=2) + '\n').encode('utf-8')
    _header, length, _count, _plain = _write_stream(
        out, [(DIRECTORY_ENTRY, body)], keys[key_id], key_id,
        container.DEFAULT_CHUNK_BYTES)
    return offset, length


def _assemble(destination: Path, *, working: Path | None, rewrite,
              layout: ProjectLayout, keys: dict, key_id: int, flags: int,
              source: Path | None, file_id: str | None,
              generation: int | None = None,
              chunk_bytes: int = container.DEFAULT_CHUNK_BYTES) -> Directory:
    """Write the project file *destination* whole, then rename it in (the
    first save, Save as and compaction).

    The parts named in *rewrite* are packed from *working*; every other part
    is copied, as the encrypted bytes it is, from the project file *source*.
    Nothing is left under *destination*'s name unless every byte was written
    and synced; a failure removes the temporary file and leaves whatever
    *destination* was.
    """
    destination = Path(destination)
    rewrite = _check_rewrite(destination, rewrite, keys, key_id)
    files = _files_by_part(working, layout) if rewrite else {}
    old = None
    origin = None
    temporary = _writing_name(destination)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source is not None and Path(source).is_file():
            origin = _open_file(Path(source), 'rb')
            old = _read_directory(origin, Path(source).name, keys)
        records = {}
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
                    header, length, count, plain = _write_stream(
                        out, files[part], keys[key_id], key_id, chunk_bytes)
                    records[part] = PartRecord(part, offset, length, header,
                                               count, plain, _now())
                elif old is not None and part in old.parts:
                    kept = old.parts[part]
                    _copy_range(origin, kept.offset, kept.length, out)
                    records[part] = PartRecord(
                        part, offset, kept.length, kept.header, kept.entries,
                        kept.plain_bytes, kept.saved_at)
            file_id = (file_id or (old.file_id if old is not None else '')
                       or secrets.token_hex(16))
            offset, length = _write_directory(
                out, {'file_id': file_id, 'generation': int(generation),
                      'flags': flags, 'key_id': key_id},
                records, keys=keys, key_id=key_id)
            size = out.tell()
            out.seek(SLOTS_OFFSET + (int(generation) % SLOT_COUNT) * SLOT_BYTES)
            out.write(_pack_slot(generation, offset, length))
            _sync(out)
        if origin is not None:
            origin.close()
            origin = None
        _crash_point('assembled')
        os.replace(temporary, destination)
    except container.FoamMeshFileError as error:
        _remove_quietly(temporary)
        raise ProjectFileError(error.code, error.message) from error
    except OSError as error:
        _remove_quietly(temporary)
        raise ProjectFileError(
            'not_written',
            f'{destination.name} could not be written: '
            f'{error.strerror or error}. The saved file was left as it '
            f'was.') from error
    except BaseException:
        _remove_quietly(temporary)
        raise
    finally:
        if origin is not None:
            origin.close()
    return Directory(file_id, int(generation), flags, key_id, records,
                     offset, length, size)


def _append_save(path: Path, *, working: Path, rewrite,
                 layout: ProjectLayout, keys: dict,
                 chunk_bytes: int = container.DEFAULT_CHUNK_BYTES
                 ) -> Directory:
    """Save *rewrite* into the project file *path* in place: append the
    rewritten parts and a new directory, sync, then commit by writing the
    older commit slot and syncing again.

    The parts not rewritten are neither read nor written. A failure before
    the commit cuts the file back to the length it had (best effort; a kill
    leaves the tail as dead space, which no slot names).
    """
    path = Path(path)
    with _open_file(path, 'r+b') as stream:
        old = _read_directory(stream, path.name, keys)
        rewrite = _check_rewrite(path, rewrite, keys, old.key_id)
        files = _files_by_part(working, layout) if rewrite else {}
        start = old.file_size
        committed = False
        try:
            stream.seek(start)
            records = {}
            _crash_point('start')
            for part in PARTS:
                if part in rewrite:
                    if not files[part]:
                        continue
                    offset = stream.tell()
                    header, length, count, plain = _write_stream(
                        stream, files[part], keys[old.key_id], old.key_id,
                        chunk_bytes)
                    records[part] = PartRecord(part, offset, length, header,
                                               count, plain, _now())
                    _crash_point(f'part:{part}')
                elif part in old.parts:
                    records[part] = old.parts[part]
            generation = old.generation + 1
            offset, length = _write_directory(
                stream, {'file_id': old.file_id, 'generation': generation,
                         'flags': old.flags, 'key_id': old.key_id},
                records, keys=keys, key_id=old.key_id)
            size = stream.tell()
            _crash_point('directory')
            _sync(stream)
            _crash_point('synced')
            stream.seek(SLOTS_OFFSET + (generation % SLOT_COUNT) * SLOT_BYTES)
            stream.write(_pack_slot(generation, offset, length))
            _crash_point('slot')
            _sync(stream)
            committed = True
            _crash_point('committed')
        except BaseException as error:
            if not committed:
                try:
                    stream.truncate(start)
                    _sync(stream)
                except OSError:
                    pass
            if isinstance(error, container.FoamMeshFileError):
                raise ProjectFileError(error.code, error.message) from error
            if isinstance(error, OSError):
                raise ProjectFileError(
                    'not_written',
                    f'{path.name} could not be saved: '
                    f'{error.strerror or error}. The saved file was left as '
                    f'it was.') from error
            raise
    return Directory(old.file_id, generation, old.flags, old.key_id, records,
                     offset, length, size)


def dead_bytes(directory: 'Directory') -> int:
    """Bytes of the file that no part or directory of *directory* uses."""
    live = DATA_OFFSET + directory.directory_length + sum(
        record.length for record in directory.parts.values())
    return max(0, directory.file_size - live)


def _should_compact(directory: 'Directory', rewrote) -> bool:
    dead = dead_bytes(directory)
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
        with open(path, 'rb') as stream:
            header = stream.read(container.HEADER_BYTES)
    except OSError:
        return False
    if len(header) < container.HEADER_BYTES or header[:8] != MAGIC:
        return False
    return _PROJECT_HEADER.unpack(header)[1] == PROJECT_CONTAINER


def _open_for_reading(path: Path):
    try:
        return open(path, 'rb')
    except OSError as error:
        raise ProjectFileError(
            'unreadable',
            f'{path} could not be read: {error.strerror or error}.') \
            from error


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
                      for name, record in directory.parts.items()}}


def read_part_entry(path, part: str, name: str, *, keys=None) -> bytes:
    """One file of one part, read straight from the project file (FoamFlow
    reads the hand-off part this way; ``window.project`` reads a version's
    saved settings without unpacking the mesh)."""
    path = Path(path)
    keys = _keys(keys)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, keys)
        record = directory.parts.get(part)
        if record is None:
            raise ProjectFileError(
                'missing_part', f'{path.name} holds no {part} part.')
        reader = _PartReader(stream, record.offset, record.length, keys,
                             record.header)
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
        record = directory.parts.get(part)
        if record is None:
            return []
        reader = _PartReader(stream, record.offset, record.length, keys,
                             record.header)
        try:
            return reader.names()
        finally:
            reader.close()


def verify(path, *, keys=None) -> None:
    """Check every chunk of every part; raises ``damaged`` at the first
    that fails."""
    path = Path(path)
    keys = _keys(keys)
    with _open_for_reading(path) as stream:
        directory = _read_directory(stream, path.name, keys)
        for record in directory.parts.values():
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
           from_foamcad: bool = False) -> dict:
    """Write the case folder *folder* as the new project file *path* (the
    first Save of a case that has no file yet). *folder* is left as it is
    and no working folder is made. Returns :func:`describe` of the file."""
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
              source=None, file_id=None)
    return describe(path, keys=keys)


# --------------------------------------------------------------------------- #
# The working folder, its lock and what is left of one
# --------------------------------------------------------------------------- #

def default_work_root() -> Path:
    """``%LOCALAPPDATA%\\FoamMesh\\work`` (A3's default)."""
    base = os.environ.get('LOCALAPPDATA') or str(
        Path.home() / 'AppData' / 'Local')
    return Path(base) / 'FoamMesh' / 'work'


def _path_key(path: Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def work_id(path) -> str:
    """The id of the working folder of the project file at *path*: the same
    for the same file however its path is spelled, so a second open finds
    the first one's lock."""
    path = Path(path)
    digest = hashlib.sha256(_path_key(path).encode('utf-8')).hexdigest()[:12]
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', path.stem).strip('._') or 'case'
    return f'{stem[:40]}-{digest}'


def work_home(path, work_root=None) -> Path:
    """``<work root>/<id>``: the folder that holds the working folder, its
    ``work.json`` and its lock."""
    root = Path(work_root) if work_root is not None else default_work_root()
    return root / work_id(path)


def working_folder_for(path, work_root=None) -> Path:
    """Where the project file at *path* is unpacked: ``<work root>/<id>/
    <file stem>``, an ordinary case folder while the file is open."""
    path = Path(path)
    return work_home(path, work_root) / (path.stem or 'case')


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
                     opened_at: str | None = None) -> None:
    document = {'working': working.name, 'project_file': str(project_file),
                'file_id': file_id, 'generation': int(generation),
                'opened_at': opened_at or _now(), 'pid': os.getpid(),
                'host': socket.gethostname()}
    target = home / WORK_INFO_FILE
    temporary = home / (WORK_INFO_FILE + '.tmp')
    with open(temporary, 'w', encoding='utf-8', newline='\n') as output:
        json.dump(document, output, indent=2, sort_keys=True)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, target)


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
            str(raw.get('host', '')))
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
    home = work_home(path, work_root)
    if not home.is_dir():
        return None
    lock = _try_lock(home)
    if lock is not None:
        lock.release()
        return None
    info = read_work_info(home)
    return info.as_dict() if info is not None else {'home': str(home)}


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
        lock.release()
        found.append(info)
    return sorted(found, key=lambda info: (info.opened_at, str(info.home)))


def discard_leftover(home) -> bool:
    """Remove the leftover working folder at *home*; whether it was removed.
    A folder that a live FoamMesh holds is left alone."""
    home = Path(home)
    if read_work_info(home) is None:
        return False
    lock = _try_lock(home)
    if lock is None:
        return False
    lock.release()
    _remove_tree(home)
    return not home.exists()


def _remove_tree(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


class OpenProject:
    """A project file that is open: its working folder and its lock.

    Made by :func:`open_project`. ``working`` is an ordinary case folder
    that every tool runs in; ``save`` packs parts of it back into the file;
    ``close`` lets the lock go and removes the folder.
    """

    def __init__(self, path: Path, home: Path, working: Path, lock: FileLock,
                 directory: Directory, layout: ProjectLayout, keys: dict):
        self.path = path
        self.home = home
        self.working = working
        self.layout = layout
        self._lock = lock
        self._directory = directory
        self._keys = keys
        self._saving = threading.Lock()
        self._closed = False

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

    def parts(self) -> dict:
        """The parts the file holds now: ``{name: {offset, length, ...}}``."""
        return {name: record.public()
                for name, record in self._directory.parts.items()}

    # -- saving --------------------------------------------------------- #
    def save(self, parts=(PART_STATE,), *, destination=None,
             compact=None) -> dict:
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
        """
        self._require_open()
        with self._saving:
            target = Path(destination) if destination is not None                 else self.path
            own = _path_key(target) == _path_key(self.path)
            remove_stale_writing(target)
            if own and self.path.is_file():
                directory = _append_save(
                    self.path, working=self.working, rewrite=parts,
                    layout=self.layout, keys=self._keys)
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
                    else 1)
            if own:
                self._directory = directory
                _write_work_info(self.home, working=self.working,
                                 project_file=self.path,
                                 file_id=directory.file_id,
                                 generation=directory.generation)
            return {name: record.public()
                    for name, record in directory.parts.items()}

    def _compact(self, directory: 'Directory') -> 'Directory':
        try:
            return _assemble(
                self.path, working=None, rewrite=(), layout=self.layout,
                keys=self._keys, key_id=directory.key_id,
                flags=directory.flags, source=self.path,
                file_id=directory.file_id,
                generation=directory.generation + 1)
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
                self._directory = self._compact(current)
        return self.parts()

    @property
    def dead_bytes(self) -> int:
        return dead_bytes(self._directory)

    def save_all(self) -> dict:
        """Pack every part (the first save after a recovery, Save as)."""
        return self.save(PARTS)

    # -- closing -------------------------------------------------------- #
    def close(self, *, remove: bool = True) -> None:
        """Let the lock go. With *remove* (the default) the working folder
        is removed; without, it stays as a leftover that the next start
        offers to recover (a close without saving)."""
        if self._closed:
            return
        with self._saving:
            self._closed = True
            try:
                self._lock.release()
            finally:
                if remove:
                    _remove_tree(self.home)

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


def _already_open(path: Path, home: Path) -> ProjectFileError:
    info = read_work_info(home)
    who = ''
    details = {'home': str(home)}
    if info is not None:
        who = (f' (process {info.pid} on {info.host}, since '
               f'{info.opened_at})')
        details.update(info.as_dict())
    return ProjectFileError(
        'already_open',
        f'{path.name} is already open in FoamMesh{who}, so it was not '
        f'opened a second time. Close it there first.', **details)


def open_project(path, *, work_root=None, leftover: str = LEFTOVER_REFUSE,
                 layout: ProjectLayout = DEFAULT_LAYOUT,
                 keys=None) -> OpenProject:
    """Open the project file at *path* into its working folder.

    *work_root* is where working folders are kept (A3's preference;
    :func:`default_work_root` when None). The file's lock is taken first: a
    file that is open already is refused with ``already_open`` and the
    reason. A working folder left from before is refused with
    ``leftover_working_folder`` unless *leftover* says what to do with it:
    ``'adopt'`` opens the folder as it was left (recovery), ``'discard'``
    removes it and unpacks the file afresh.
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
    working = home / (path.stem or 'case')
    had_working = working.exists()
    try:
        home.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ProjectFileError(
            'no_working_folder',
            f'The working folder {home} could not be made: '
            f'{error.strerror or error}.') from error
    lock = _try_lock(home)
    if lock is None:
        raise _already_open(path, home)
    try:
        remove_stale_writing(path)
        directory = None
        if path.is_file():
            with _open_for_reading(path) as stream:
                directory = _read_directory(stream, path.name, keys)
        left = read_work_info(home)
        if working.exists() and (left is not None or any(working.iterdir())):
            if leftover == LEFTOVER_REFUSE:
                raise ProjectFileError(
                    'leftover_working_folder',
                    f'{path.name} has a working folder left from an '
                    f'earlier session ({working}). Recover it or discard '
                    f'it before the file is opened.',
                    **(left.as_dict() if left is not None
                       else {'home': str(home), 'working': str(working)}))
            if leftover == LEFTOVER_DISCARD:
                _remove_tree(working)
        elif adopting and directory is None:
            raise ProjectFileError(
                'nothing_to_recover',
                f'{path.name} is not there and has no working folder left, '
                f'so there is nothing to recover.')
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
        if not working.exists():
            _unpack(path, directory, working, keys)
        _remove_tree(working.with_name(working.name + '.unpacking'))
        _write_work_info(home, working=working, project_file=path.resolve(),
                         file_id=directory.file_id,
                         generation=directory.generation)
    except BaseException as error:
        lock.release()
        if not had_working and not working.exists():
            # Nothing of the user's is in a folder this call made.
            _remove_tree(home)
        if isinstance(error, OSError):
            raise ProjectFileError(
                'not_opened',
                f'{path.name} could not be unpacked into {working}: '
                f'{error.strerror or error}.') from error
        raise
    return OpenProject(path.resolve(), home, working, lock, directory,
                       layout, keys)


def _unpack(path: Path, directory: Directory, working: Path,
            keys: dict) -> None:
    """Every part of the file into *working*, by way of a staging folder so
    a half-unpacked case is never taken for a whole one."""
    staging = working.with_name(working.name + '.unpacking')
    _remove_tree(staging)
    staging.mkdir(parents=True)
    try:
        with _open_for_reading(path) as stream:
            for record in directory.parts.values():
                reader = _PartReader(stream, record.offset, record.length,
                                     keys, record.header)
                try:
                    reader.extract_all(staging)
                finally:
                    reader.close()
        os.replace(staging, working)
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
    'OpenProject', 'PARTS', 'PART_GEOMETRY', 'PART_HANDOFF', 'PART_MESH',
    'PART_STATE', 'PROJECT_CONTAINER', 'ProjectFileError', 'ProjectLayout',
    'SUFFIX', 'WorkInfo', 'create', 'default_work_root', 'describe',
    'dead_bytes', 'discard_leftover', 'is_project_file',
    'remove_stale_writing', 'leftover_working_folders',
    'lock_owner', 'open_project', 'part_names', 'read_part_entry',
    'read_work_info', 'recover', 'signatures', 'verify', 'work_home', 'work_id',
    'working_folder_for',
]
