"""The ``.foammesh`` container: one encrypted file holding a mesh hand-over.

FoamMesh's export for the Erevnaa solver applications is a single file, not a
folder (user, 2026-12-06; ``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R16).
This module is the file format alone: writing an archive of named entries
into the container and reading them back. What goes into the archive (the
manifest, the mesh, the quality records) is ``foammesh_export``'s business.

The format, complete enough to write another reader from::

    offset  size  field
    0       8     magic        b"FOAMMESH"
    8       2     container    1                   uint16, little-endian
    10      2     flags        bit 0 = has a setup block
                               bit 1 = the geometry came from a .foamcad
    12      4     keyId        which content key   uint32, little-endian
    16      8     noncePrefix  random per file
    24      4     chunkSize    plaintext bytes in every chunk but the last
                               uint32, little-endian (4 MiB as written)
    28      ...   chunks

* **The plaintext** is a zip archive (deflate, ZIP64 when needed) written as
  a stream, so its entries carry data descriptors.
* **Each chunk** is ``AES-256-GCM(plaintext piece)`` followed by its 16-byte
  tag. Every chunk but the last holds exactly ``chunkSize`` plaintext bytes;
  the last holds 0 to ``chunkSize``. There is always at least one chunk.
* **Nonce** of chunk *i* (counted from 0): ``noncePrefix`` followed by *i* as
  a uint32, **big**-endian. 12 bytes.
* **Associated data** of chunk *i*: the 28 header bytes, then *i* as a
  uint32 big-endian, then one byte that is 1 for the last chunk and 0
  otherwise.

So a changed byte anywhere, in the header or in a chunk, fails that chunk's
tag; chunks moved or swapped fail because their number is in the nonce; and
a file cut short fails because the chunk that is now last was not written as
the last one. A reader opens any chunk on its own, which is what lets a mesh
of any size be read without holding it in memory.

Nothing here imports Qt, PyFoam or Gmsh.
"""
from __future__ import annotations

from collections import OrderedDict
import io
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import struct
import zipfile

from foammesh.support.utils import replace_retrying

MAGIC = b'FOAMMESH'
CONTAINER_VERSION = 1
SUFFIX = '.foammesh'

#: The key table's name for this kind of file.
KEY_KIND = 'foammesh'

FLAG_HAS_SETUP = 0x0001
FLAG_FROM_FOAMCAD = 0x0002

_HEADER = struct.Struct('<8sHHI8sI')
HEADER_BYTES = _HEADER.size          # 28
TAG_BYTES = 16
DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
#: A reader refuses a header that asks for chunks outside this range, so a
#: damaged header cannot make it allocate without bound.
MIN_CHUNK_BYTES = 1024
MAX_CHUNK_BYTES = 64 * 1024 * 1024
_MAX_CHUNKS = 1 << 32

#: Deflate level of the inner archive: mesh text shrinks several times over
#: at any level, and the lower levels write far faster on a large mesh.
_COMPRESS_LEVEL = 3
_COPY_BYTES = 1 << 20
#: Decrypted chunks a reader keeps: the zip directory and the entry in hand.
_CACHED_CHUNKS = 4
_READ_BUFFER_BYTES = 64 * 1024

DAMAGED = ('This .foammesh is damaged or was changed outside FoamMesh, so it '
           'was not opened.')


class FoamMeshFileError(Exception):
    """A ``.foammesh`` that cannot be written or was refused on reading.

    ``code`` is stable for callers and tests; the message is for a person.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _default_keys() -> dict[int, bytes]:
    from foammesh.support.content_keys import content_keys

    return content_keys(KEY_KIND)


def _default_write_key_id() -> int:
    from foammesh.support.content_keys import write_key_id

    return write_key_id(KEY_KIND)


def _cipher(key: bytes):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(key)


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + struct.pack('>I', index)


def _associated(header: bytes, index: int, last: bool) -> bytes:
    return header + struct.pack('>IB', index, 1 if last else 0)


def safe_entry_name(name: str) -> str:
    """*name* as an archive entry, or a refusal: no way out of the archive."""
    text = str(name).replace('\\', '/')
    parts = PurePosixPath(text).parts
    if (not text or text.startswith('/') or ':' in text
            or any(part in ('..', '.') for part in parts)):
        raise FoamMeshFileError(
            'unsafe_entry_name',
            f'The entry name {name!r} is not a plain relative path, so it '
            f'was refused.')
    return '/'.join(parts)


def entry_info(name: str, date_time=(1980, 1, 1, 0, 0, 0)
               ) -> zipfile.ZipInfo:
    """The entry *name* of the inner archive, packed at its level.

    DP-8650. An archive's own level is not used for an entry that is given as
    a ``ZipInfo``: every file was packed at level 6, three times slower."""
    info = zipfile.ZipInfo(name, date_time=date_time)
    info.compress_type = zipfile.ZIP_DEFLATED
    # Python 3.13 gave the attribute a public name.
    setattr(info, 'compress_level' if hasattr(info, 'compress_level')
            else '_compresslevel', _COMPRESS_LEVEL)
    info.external_attr = 0o644 << 16
    return info


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

class _EncryptingSink:
    """What the zip writer writes into: plaintext in, encrypted chunks out.

    It has no ``tell`` and no ``seek``, so :mod:`zipfile` writes a stream.
    A chunk is sent only once more data has arrived after it, because the
    last chunk is marked as the last when the sink is closed.
    """

    def __init__(self, stream, cipher, header: bytes, prefix: bytes,
                 chunk_bytes: int):
        self._stream = stream
        self._cipher = cipher
        self._header = header
        self._prefix = prefix
        self._chunk = chunk_bytes
        self._buffer = bytearray()
        self._index = 0
        self.plain_bytes = 0

    def write(self, data) -> int:
        view = bytes(data)
        self._buffer += view
        self.plain_bytes += len(view)
        while len(self._buffer) > self._chunk:
            self._send(bytes(self._buffer[:self._chunk]), last=False)
            del self._buffer[:self._chunk]
        return len(view)

    def flush(self) -> None:
        """Nothing to do: a part-filled chunk waits for the rest or the end."""

    def _send(self, piece: bytes, *, last: bool) -> None:
        if self._index >= _MAX_CHUNKS:
            raise FoamMeshFileError(
                'too_large', 'The mesh is larger than a .foammesh can hold '
                'at this chunk size.')
        self._stream.write(self._cipher.encrypt(
            _nonce(self._prefix, self._index), piece,
            _associated(self._header, self._index, last)))
        self._index += 1

    def finish(self) -> None:
        self._send(bytes(self._buffer), last=True)
        self._buffer.clear()


class FoamMeshFileWriter:
    """Write named entries into a new ``.foammesh``.

    Used as a context manager. The file appears under its own name only when
    every entry was written; an error leaves no file and no part of one.
    """

    def __init__(self, path, *, flags: int = 0, keys=None, key_id=None,
                 chunk_bytes: int = DEFAULT_CHUNK_BYTES):
        self.path = Path(path)
        keys = dict(keys) if keys is not None else _default_keys()
        key_id = _default_write_key_id() if key_id is None else int(key_id)
        if key_id not in keys:
            raise FoamMeshFileError(
                'unknown_key', f'No content key has the id {key_id}.')
        if not MIN_CHUNK_BYTES <= int(chunk_bytes) <= MAX_CHUNK_BYTES:
            raise FoamMeshFileError(
                'bad_chunk_size', f'A chunk of {chunk_bytes} bytes is outside '
                f'{MIN_CHUNK_BYTES} to {MAX_CHUNK_BYTES}.')
        self.key_id = key_id
        self.flags = int(flags) & 0xFFFF
        self._names: list[str] = []
        self._temporary = self.path.with_name(self.path.name + '.writing')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        prefix = secrets.token_bytes(8)
        header = _HEADER.pack(MAGIC, CONTAINER_VERSION, self.flags, key_id,
                              prefix, int(chunk_bytes))
        self._stream = open(self._temporary, 'wb')
        try:
            self._stream.write(header)
            self._sink = _EncryptingSink(self._stream, _cipher(keys[key_id]),
                                         header, prefix, int(chunk_bytes))
            self._zip = zipfile.ZipFile(
                self._sink, 'w', compression=zipfile.ZIP_DEFLATED,
                compresslevel=_COMPRESS_LEVEL, allowZip64=True)
        except BaseException:
            self._abandon()
            raise
        self._open = True

    # -- entries -------------------------------------------------------- #
    def _entry(self, name: str) -> zipfile.ZipInfo:
        name = safe_entry_name(name)
        if name in self._names:
            raise FoamMeshFileError(
                'duplicate_entry', f'The entry {name} was written twice.')
        self._names.append(name)
        return entry_info(name)

    def add_bytes(self, name: str, data: bytes) -> None:
        info = self._entry(name)
        with self._zip.open(info, 'w', force_zip64=True) as target:
            target.write(data)

    def add_json(self, name: str, document) -> None:
        self.add_bytes(name, (json.dumps(document, indent=2, sort_keys=False)
                              + '\n').encode('utf-8'))

    def add_file(self, name: str, source, *, check=None) -> None:
        """Copy the file at *source* in, a block at a time.

        DP-7747. *check* is called before each block; what it raises ends
        the writing.
        """
        info = self._entry(name)
        with open(source, 'rb') as origin, \
                self._zip.open(info, 'w', force_zip64=True) as target:
            if check is None:
                shutil.copyfileobj(origin, target, _COPY_BYTES)
                return
            while True:
                check()
                block = origin.read(_COPY_BYTES)
                if not block:
                    return
                target.write(block)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._names)

    # -- finishing ------------------------------------------------------ #
    def close(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            self._zip.close()
            self._sink.finish()
            self._stream.flush()
            os.fsync(self._stream.fileno())
            self._stream.close()
            replace_retrying(self._temporary, self.path)
        except BaseException:
            self._abandon()
            raise

    def _abandon(self) -> None:
        self._open = False
        try:
            self._stream.close()
        finally:
            try:
                self._temporary.unlink()
            except OSError:
                pass

    def __enter__(self) -> 'FoamMeshFileWriter':
        return self

    def __exit__(self, kind, _value, _trace) -> None:
        if kind is None:
            self.close()
        else:
            self._abandon()


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #

class _DecryptedView(io.RawIOBase):
    """The plaintext as a seekable, read-only stream, a chunk at a time."""

    def __init__(self, stream, cipher, header: bytes, prefix: bytes,
                 chunk_bytes: int, body_bytes: int):
        super().__init__()
        self._stream = stream
        self._cipher = cipher
        self._header = header
        self._prefix = prefix
        self._chunk = chunk_bytes
        stored = chunk_bytes + TAG_BYTES
        full, rest = divmod(body_bytes, stored)
        if rest == 0 and full == 0:
            raise FoamMeshFileError('damaged', DAMAGED)
        if 0 < rest < TAG_BYTES:
            raise FoamMeshFileError('damaged', DAMAGED)
        self.chunks = full + (1 if rest else 0)
        self._last_plain = (rest - TAG_BYTES) if rest else chunk_bytes
        self.length = (self.chunks - 1) * chunk_bytes + self._last_plain
        self._stored = stored
        self._position = 0
        self._cache: OrderedDict[int, bytes] = OrderedDict()

    def chunk(self, index: int) -> bytes:
        found = self._cache.get(index)
        if found is not None:
            self._cache.move_to_end(index)
            return found
        last = index == self.chunks - 1
        size = (self._last_plain if last else self._chunk) + TAG_BYTES
        self._stream.seek(HEADER_BYTES + index * self._stored)
        data = self._stream.read(size)
        try:
            if len(data) != size:
                raise ValueError('short read')
            plain = self._cipher.decrypt(
                _nonce(self._prefix, index), data,
                _associated(self._header, index, last))
        except Exception as error:  # noqa: BLE001 - InvalidTag and short reads
            raise FoamMeshFileError('damaged', DAMAGED) from error
        self._cache[index] = plain
        while len(self._cache) > _CACHED_CHUNKS:
            self._cache.popitem(last=False)
        return plain

    # -- io.RawIOBase ---------------------------------------------------- #
    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position,
                io.SEEK_END: self.length}[whence]
        self._position = max(0, base + offset)
        return self._position

    def readinto(self, target) -> int:
        if self._position >= self.length:
            return 0
        index, inside = divmod(self._position, self._chunk)
        piece = self.chunk(index)[inside:inside + len(target)]
        target[:len(piece)] = piece
        self._position += len(piece)
        return len(piece)


class FoamMeshFile:
    """An open ``.foammesh``: its entries by name.

    Opening checks the header and the last chunk, so a file with the wrong
    start or a cut-off end is refused at once. Every chunk read later is
    checked as it is read; :meth:`verify` checks all of them.
    """

    def __init__(self, path, *, keys=None):
        self.path = Path(path)
        keys = dict(keys) if keys is not None else _default_keys()
        try:
            self._stream = open(self.path, 'rb')
        except OSError as error:
            raise FoamMeshFileError(
                'unreadable', f'{self.path} could not be read: '
                f'{error.strerror or error}.') from error
        try:
            header = self._stream.read(HEADER_BYTES)
            if len(header) < HEADER_BYTES or header[:8] != MAGIC:
                raise FoamMeshFileError(
                    'not_a_foammesh_file',
                    f'{self.path.name} is not a FoamMesh file (.foammesh).')
            (_magic, version, self.flags, self.key_id, prefix,
             chunk_bytes) = _HEADER.unpack(header)
            if version != CONTAINER_VERSION:
                raise FoamMeshFileError(
                    'unsupported_container',
                    f'{self.path.name} was written in container version '
                    f'{version}; this FoamMesh reads version '
                    f'{CONTAINER_VERSION}. Open it with a newer FoamMesh.')
            if self.key_id not in keys:
                raise FoamMeshFileError(
                    'unknown_key',
                    f'{self.path.name} was written with content key '
                    f'{self.key_id}, which this FoamMesh does not have. '
                    f'Open it with a newer FoamMesh.')
            if not MIN_CHUNK_BYTES <= chunk_bytes <= MAX_CHUNK_BYTES:
                raise FoamMeshFileError('damaged', DAMAGED)
            body = os.fstat(self._stream.fileno()).st_size - HEADER_BYTES
            self._view = _DecryptedView(
                self._stream, _cipher(keys[self.key_id]), header, prefix,
                chunk_bytes, body)
            self._view.chunk(self._view.chunks - 1)
            try:
                # The view answers a read with what is left of one chunk,
                # as a raw stream may; the zip reader takes a short read
                # for the end of the file. The buffer reads on to the
                # length asked for.
                self._zip = zipfile.ZipFile(
                    io.BufferedReader(self._view, _READ_BUFFER_BYTES), 'r')
            except zipfile.BadZipFile as error:
                raise FoamMeshFileError('damaged', DAMAGED) from error
        except BaseException:
            self._stream.close()
            raise
        self.chunk_bytes = chunk_bytes

    # -- what the header says ------------------------------------------- #
    @property
    def has_setup(self) -> bool:
        return bool(self.flags & FLAG_HAS_SETUP)

    @property
    def from_foamcad(self) -> bool:
        return bool(self.flags & FLAG_FROM_FOAMCAD)

    # -- entries -------------------------------------------------------- #
    def names(self) -> list[str]:
        return [item.filename for item in self._zip.infolist()
                if not item.is_dir()]

    def __contains__(self, name: str) -> bool:
        return name in self._zip.NameToInfo

    def size(self, name: str) -> int:
        return self._info(name).file_size

    def _info(self, name: str) -> zipfile.ZipInfo:
        try:
            return self._zip.getinfo(name)
        except KeyError:
            raise FoamMeshFileError(
                'missing_entry', f'{self.path.name} holds no {name}.') \
                from None

    def open(self, name: str):
        """A readable stream of the entry *name*."""
        return self._zip.open(self._info(name), 'r')

    def read(self, name: str) -> bytes:
        try:
            with self.open(name) as source:
                return source.read()
        except zipfile.BadZipFile as error:
            raise FoamMeshFileError('damaged', DAMAGED) from error

    def read_json(self, name: str):
        try:
            return json.loads(self.read(name).decode('utf-8'))
        except ValueError as error:
            raise FoamMeshFileError(
                'damaged', f'{name} in {self.path.name} is not valid JSON.') \
                from error

    def extract(self, name: str, destination) -> Path:
        """Write the entry *name* to the file *destination*, block by block."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.open(name) as source, open(destination, 'wb') as target:
                shutil.copyfileobj(source, target, _COPY_BYTES)
        except zipfile.BadZipFile as error:
            raise FoamMeshFileError('damaged', DAMAGED) from error
        return destination

    def extract_tree(self, prefix: str, destination) -> list[Path]:
        """Every entry under *prefix* into the folder *destination*.

        ``prefix`` is taken off each name, so ``openfoam/constant/...`` under
        the prefix ``openfoam/`` lands as ``<destination>/constant/...``. A
        name that would leave *destination* is refused, whatever the archive
        says.
        """
        prefix = prefix if not prefix or prefix.endswith('/') else prefix + '/'
        root = Path(destination)
        written = []
        for name in self.names():
            if not name.startswith(prefix):
                continue
            inner = safe_entry_name(name[len(prefix):])
            written.append(self.extract(name, root.joinpath(*inner.split('/'))))
        return written

    def verify(self) -> None:
        """Check every chunk's tag; raises ``damaged`` at the first bad one."""
        for index in range(self._view.chunks):
            self._view.chunk(index)

    # -- closing -------------------------------------------------------- #
    def close(self) -> None:
        try:
            self._zip.close()
        finally:
            self._stream.close()

    def __enter__(self) -> 'FoamMeshFile':
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def is_foammesh_file(path) -> bool:
    """Whether the file at *path* starts as a ``.foammesh`` does."""
    try:
        with open(path, 'rb') as stream:
            return stream.read(len(MAGIC)) == MAGIC
    except OSError:
        return False
