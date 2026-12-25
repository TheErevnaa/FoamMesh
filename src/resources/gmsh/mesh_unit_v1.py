"""The length unit of the mesh files FoamMesh writes for a person.

Used by the session, the batch runner and the application itself, so it needs
the standard library only.

MEASURED (Gmsh 4.15.2). ``Mesh.ScalingFactor`` scales the nodes of a file and
nothing else:

* DP-7403: the transform of a periodic pair stays as the model has it, in
  every ``.msh`` version (and in 3.0 it is left so, ``metre_transforms``). A program that applies it puts the second face in
  the wrong place, and Gmsh itself moves the nodes of that face by it when it
  reads MSH 4.
* DP-7402: the PLY2 and CELUM writers ignore the option.

DP-7401. An ``.msh`` file has no unit, so one in another unit than the metre
says so in a ``$Comments`` section at its end. The MSH format has that section
for remarks, and every reader passes over it.
"""
from __future__ import annotations

import mmap
import os
import re
import struct
import time

_NOTE = b'FoamMesh: one length unit of this file is %s m'
_SAID = re.compile(re.escape(_NOTE).replace(b'%s', rb'([0-9.eE+-]+)'))
_SECTION = b'$Periodic'
#: The moved distances in a 4 x 4 transform written row by row.
_DISTANCES = (3, 7, 11)


def replace_retrying(source, target, seconds=4.0):
    """DP-8011. ``os.replace``, tried again for a moment: a file on a Windows
    drive that FoamMesh, a virus scanner or the indexer has open is refused
    here as well (measured: ``PermissionError`` until it is let go)."""
    until = time.monotonic() + seconds
    while True:
        try:
            return os.replace(source, target)
        except PermissionError:
            if time.monotonic() > until:
                raise
            time.sleep(0.1)


def write_named(gmsh, path):
    """DP-8280. ``gmsh.write``. These formats hold the path they are given,
    which is in a temporary folder: from inside it that is the name alone."""
    folder, name = os.path.split(path)
    if not folder or not name.lower().endswith(
            ('.inp', '.key', '.geo_unrolled')):
        return gmsh.write(path)
    before = os.getcwd()
    os.chdir(folder)
    try:
        return gmsh.write(name)
    finally:
        os.chdir(before)


def metres_per_unit(path) -> float:
    """What a ``.msh`` file says of its own unit; 1.0 when it says nothing."""
    if os.path.splitext(str(path))[1].lower() != '.msh':
        return 1.0
    try:
        with open(path, 'rb') as stream:
            stream.seek(max(0, os.path.getsize(path) - 256))
            said = _SAID.findall(stream.read())
        value = float(said[-1]) if said else 1.0
    except (OSError, ValueError):
        return 1.0
    return value if value > 0.0 else 1.0


def metre_transforms(path) -> bool:
    """Whether the transforms of the file stay in metres: version 3.0.

    Gmsh applies no transform of such a file to its nodes, and once it has
    read one it cannot set another: the points of the model have no place.
    """
    with open(path, 'rb') as stream:
        words = (stream.readline() + stream.readline()).split()
    return words[:1] == [b'$MeshFormat'] and 3.0 <= float(words[1]) < 4.0


def finish_msh(path, factor: float = 1.0, metres: float = 1.0) -> None:
    """Complete an ``.msh`` just written with its nodes scaled by *factor*.

    *metres* is the metres in one unit of the file, written into it.
    """
    if factor != 1.0 and not metre_transforms(path):
        _scale_transforms(path, factor)
    # Gmsh keeps the remarks of a file it read and writes them again, so a
    # file with an earlier unit in it gets its own after that one.
    if metres != metres_per_unit(path):
        with open(path, 'ab') as stream:
            stream.write(b'$Comments\n%s\n$EndComments\n'
                         % (_NOTE % repr(float(metres)).encode()))


def without_unit(remarks) -> list:
    """The lines of a ``$Comments`` section but the one with the unit."""
    return [line for line in remarks if not _SAID.search(line.encode())]


def written_files(path) -> list:
    """The file at *path* and those of its partitions, as Gmsh names them."""
    folder = os.path.dirname(str(path)) or '.'
    stem, suffix = os.path.splitext(os.path.basename(str(path)))
    part = re.compile(re.escape(stem) + r'(_\d+)?' + re.escape(suffix))
    return [os.path.join(folder, name) for name in sorted(os.listdir(folder))
            if part.fullmatch(name)]


def _scale_transforms(path, factor: float) -> None:
    with open(path, 'r+b') as stream:
        first = stream.readline().strip()
        words = stream.readline().split() if first == b'$MeshFormat' else []
        version = float(words[0]) if words else 1.0
        binary = len(words) > 1 and words[1] == b'1'
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as text:
            at = text.rfind(b'\n' + _SECTION)
        if at < 0:
            return
        stream.seek(at + 1)
        stream.readline()
        start = stream.tell()
        tail = stream.read()
        # Gmsh writes this section as text in a binary file older than 4.1.
        tail = (_binary_section(tail, factor) if binary and version >= 4.1
                else _text_section(tail, factor, version))
        stream.seek(start)
        stream.write(tail)
        stream.truncate()


def _binary_section(tail: bytes, factor: float) -> bytes:
    held = bytearray(tail)
    links, at = struct.unpack_from('<Q', held, 0)[0], 8
    for _link in range(links):
        at += 12                              # the entity, its tag, its master
        count = struct.unpack_from('<Q', held, at)[0]
        at += 8
        if count == 16:
            for place in _DISTANCES:
                value = struct.unpack_from('<d', held, at + 8 * place)[0]
                struct.pack_into('<d', held, at + 8 * place, value * factor)
        at += 8 * count
        at += 8 + 16 * struct.unpack_from('<Q', held, at)[0]
    return bytes(held)


def _text_section(tail: bytes, factor: float, version: float) -> bytes:
    lines = tail.split(b'\n')
    links, at = int(lines[0]), 1
    for _link in range(links):
        at += 1                               # the entity, its tag, its master
        words = lines[at].split()
        if version >= 4.1 or words[:1] == [b'Affine']:
            if len(words) == 17:
                for place in _DISTANCES:
                    words[place + 1] = b'%.16g' % (
                        float(words[place + 1]) * factor)
                lines[at] = b' '.join(words) + (
                    b'\r' if lines[at].endswith(b'\r') else b'')
            at += 1
        at += 1 + int(lines[at])
    return b'\n'.join(lines)


def scale_surface_file(path, factor: float) -> None:
    """DP-7402. Bring a PLY2 or CELUM file just written to the file unit."""
    suffix = os.path.splitext(str(path))[1].lower()
    if factor == 1.0 or suffix not in ('.ply2', '.celum'):
        return
    # The nodes of a CELUM file are in ``_s``: number, place, normal, the two
    # curvatures (one over a length) and their directions.
    name = str(path) + ('_s' if suffix == '.celum' else '')
    lengths, inverse = ((1, 2, 3), (7, 8)) if suffix == '.celum' else (
        (0, 1, 2), ())
    with open(name, 'rb') as stream:
        lines = stream.read().split(b'\n')
    left = int(lines[0].split()[0])
    at = 1 if suffix == '.celum' else 2       # PLY2 counts its faces as well
    while left:
        words = lines[at].split()
        if words:
            for place in lengths:
                words[place] = b'%.16g' % (float(words[place]) * factor)
            for place in inverse:
                words[place] = b'%.16g' % (float(words[place]) / factor)
            lines[at] = b' '.join(words)
            left -= 1
        at += 1
    with open(name + '.part', 'wb') as stream:
        stream.write(b'\n'.join(lines))
    replace_retrying(name + '.part', name)
