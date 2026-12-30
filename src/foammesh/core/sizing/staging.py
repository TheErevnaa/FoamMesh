"""Stage the prepared geometry as one STL per named surface for the tool.

Plan 41 section 12.2 S2. The shared pipeline is not changed: this reads what
Preparation published (``prepared-geometry.json`` and its ``sources/`` folder)
and writes copies under ``foammesh/sizing/staged/``. A multi-solid ASCII STL
is split at its ``solid`` blocks, one file per solid, named by the solid. A
source with a single solid is named by its group (patch) name when the source
has exactly one group, otherwise by the source's display name.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
import threading

import numpy as np

_SAFE = re.compile(r'[^A-Za-z0-9_.-]+')


class StagingError(ValueError):
    pass


def _safe(name) -> str:
    name = str(name).strip()
    word = _SAFE.sub('_', name).strip('_') or 'surface'
    if name.isascii():
        return word
    # DP-7434. Two names in other letters must not become the same word.
    return f'{word}_{hashlib.sha256(name.encode()).hexdigest()[:8]}'


def _is_binary(raw: bytes) -> bool:
    if len(raw) < 84:
        return False
    count = struct.unpack('<I', raw[80:84])[0]
    return 84 + 50 * count == len(raw)


#: DP-7840. Text is read and written this much at a time, so that a thread at
#: work on a large surface lets the window have its turn.
_BLOCK = 1 << 18
_FACETS = 2000


def _read_one_solid(path) -> list | None:
    """*path* as ``read_stl_solids`` gives it, when it is an ASCII STL of one
    solid and every facet is written in the usual order; None otherwise."""
    from foammesh.core.geometry.surface_work import check
    name, found, rest, ended = None, [], b'', False
    with open(path, 'rb') as file:
        while not ended:
            read = file.read(_BLOCK)
            check()
            block, ended = rest + read, not read
            if name is None:
                head, line, block = block.partition(b'\n')
                words = head.decode('utf-8', 'replace').split()
                if not line or not words or words[0].lower() != 'solid':
                    return None
                name = ' '.join(words[1:]) or Path(path).stem
            at = block.rfind(b'endfacet') + 8
            if at < 8:
                if len(block) > _BLOCK:
                    return None
                rest = block
                continue
            words, rest = block[:at].split(), block[at:]
            count = len(words) // 21
            if len(words) != 21 * count or any(
                    words[at::21] != [word] * count for at, word in (
                        (0, b'facet'), (1, b'normal'), (7, b'vertex'),
                        (11, b'vertex'), (15, b'vertex'), (20, b'endfacet'))):
                return None
            try:
                found.append(np.array([
                    [float(word) for word in words[at::21]]
                    for at in (8, 9, 10, 12, 13, 14, 16, 17, 18)]).T)
            except ValueError:
                return None
    if not found or not rest.split()[:1] in ([], [b'endsolid']) \
            or len(rest.strip().splitlines()) > 1:
        return None
    return [(name, np.concatenate(found).reshape(-1, 3, 3))]


def read_stl_solids(path) -> list[tuple[str, np.ndarray]]:
    """``[(solid name, triangles (n, 3, 3))]`` of an ASCII or binary STL."""
    one = _read_one_solid(path)
    if one:
        return one
    raw = Path(path).read_bytes()
    if _is_binary(raw):
        count = struct.unpack('<I', raw[80:84])[0]
        record = np.dtype([('n', '<f4', 3), ('v', '<f4', (3, 3)),
                           ('a', '<u2')])
        data = np.frombuffer(raw, dtype=record, count=count, offset=84)
        return [(Path(path).stem, data['v'].astype(float))]
    solids: list[tuple[str, list]] = []
    current = None
    vertices: list = []
    for line in raw.decode('utf-8', 'replace').splitlines():
        words = line.split()
        if not words:
            continue
        # DP-9503. The words of the format may be written in capitals.
        keyword = words[0].lower()
        if keyword == 'solid':
            current = (' '.join(words[1:]) or Path(path).stem, [])
            solids.append(current)
        elif keyword == 'vertex' and current is not None:
            vertices.append([float(item) for item in words[1:4]])
            if len(vertices) == 3:
                current[1].append(vertices)
                vertices = []
    result = [(name, np.array(tris, dtype=float).reshape(-1, 3, 3))
              for name, tris in solids if tris]
    if not result:
        raise StagingError(f'{path} holds no triangles')
    return result


#: DP-8215. One Compute and the preview after it asked for the triangles of a
#: surface nine times, at 5 s for a million of them. They are kept until the
#: file changes: this much of them, and while a piece of work reads, all.
KEPT_BYTES = 256 << 20
_kept: OrderedDict = OrderedDict()
_kept_lock = threading.Lock()
_reading = 0


def staged_solids(path) -> list[tuple[str, np.ndarray]]:
    """``read_stl_solids`` of a staged surface, which is read once. The
    arrays cannot be written to."""
    name = os.path.abspath(path)
    stat = os.stat(name)
    stamp = stat.st_size, stat.st_mtime_ns
    with _kept_lock:
        held = _kept.get(name)
        if held is not None and held[0] == stamp:
            _kept.move_to_end(name)
            return list(held[1])
    solids = read_stl_solids(path)
    for _solid, triangles in solids:
        triangles.setflags(write=False)
    with _kept_lock:
        _kept[name] = stamp, tuple(solids)
        _kept.move_to_end(name)
        _drop_what_is_too_much()
    return solids


def _drop_what_is_too_much() -> None:
    size = sum(triangles.nbytes for _stamp, solids in _kept.values()
               for _solid, triangles in solids)
    while size > KEPT_BYTES and not _reading:
        _name, (_stamp, solids) = _kept.popitem(last=False)
        size -= sum(triangles.nbytes for _solid, triangles in solids)


@contextmanager
def kept_while_read():
    """Round one piece of work: no surface is read twice in it."""
    global _reading
    with _kept_lock:
        _reading += 1
    try:
        yield
    finally:
        with _kept_lock:
            _reading -= 1
            _drop_what_is_too_much()


def forget(case_path) -> None:
    """The triangles kept of a case that closes."""
    under = os.path.join(os.path.abspath(case_path), '')
    with _kept_lock:
        for name in [name for name in _kept if name.startswith(under)]:
            del _kept[name]


def write_stl(path, name: str, triangles: np.ndarray) -> None:
    from foammesh.core.geometry.exact_points import digits
    number = digits(triangles)                                  # DP-9467
    facet = ('facet normal %.9g %.9g %.9g\n outer loop\n'
             + 3 * f'  vertex {number} {number} {number}\n'
             + ' endloop\nendfacet\n')
    with open(path, 'w', encoding='utf-8') as file:
        file.write(f'solid {name}\n')
        for start in range(0, len(triangles), _FACETS):
            tri = np.asarray(triangles[start:start + _FACETS], dtype=float)
            normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            length = np.linalg.norm(normal, axis=1)
            normal /= np.where(length > 0, length, 1.0)[:, None]
            file.write(facet * len(tri) % tuple(np.concatenate(
                [normal, tri.reshape(-1, 9)], axis=1).ravel().tolist()))
        file.write(f'endsolid {name}\n')


@dataclass(frozen=True)
class StagedSurface:
    name: str
    path: Path
    triangles: int
    #: DP-7532. The prepared file the surface was cut from: surfaceFeatures
    #: reads that whole file, not the surface alone.
    source: str = ''

    def to_dict(self) -> dict:
        return {'name': self.name, 'path': str(self.path),
                'triangles': self.triangles, 'source': self.source}


def _unique(name: str, taken: set) -> str:
    candidate, number = name, 2
    while candidate in taken:
        candidate = f'{name}_{number}'
        number += 1
    taken.add(candidate)
    return candidate


def stage_sources(sources, out_dir) -> list[StagedSurface]:
    """Stage ``[(display name, stl path)]`` as one STL per named surface."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    taken: set = set()
    staged = []
    for display, path in sources:
        solids = read_stl_solids(path)
        for solid, triangles in solids:
            label = display if len(solids) == 1 else solid
            name = _unique(_safe(label), taken)
            target = out_dir / f'{name}.stl'
            write_stl(target, name, triangles)
            staged.append(StagedSurface(
                name, target, int(len(triangles)), Path(path).name))
    if not staged:
        raise StagingError('there is no surface to size')
    return staged


def _published(case_path) -> tuple[list, str]:
    """``([(name, stl, its groups)], prepared fingerprint)``."""
    root = Path(case_path) / 'foammesh' / 'geometry' / 'prepared'
    try:
        current = json.loads((root / 'current.json').read_text('utf-8'))
        revision = root / current['revision_id']
        manifest = json.loads(
            (revision / 'prepared-geometry.json').read_text('utf-8'))
        groups = json.loads(
            (revision / 'group-manifest.json').read_text('utf-8'))
    except (OSError, KeyError, ValueError) as error:
        raise StagingError(
            'no prepared geometry is published to size') from error
    from foammesh.core.gmsh.execution import only_the_seed
    if only_the_seed(case_path, [
            revision / 'sources' / str(record.get('prepared_name'))
            for record in manifest.get('sources', ())]):
        # DP-8044. Its surfaces are not those of the model.
        raise StagingError(
            'the size field needs an imported geometry, and this model was '
            'made with Build solid: set its sizes on the Sizing step')
    held: dict = {}
    for group in groups.get('groups', ()):
        held.setdefault(group.get('geometry_id'), []).append(group)
    sources = []
    for record in manifest.get('sources', ()):
        prepared = record.get('surface_prepared_name') or record.get(
            'prepared_name')
        path = revision / 'sources' / str(prepared)
        if path.suffix.lower() != '.stl' or not path.is_file():
            continue
        own = held.get(record.get('geometry_id')) or []
        display = (
            own[0].get('display_name') or own[0].get('solver_name')
        ) if len(own) == 1 else (
            record.get('display_name') or record.get('geometry_id'))
        sources.append((display, path, own))
    return sources, str(current.get('prepared_fingerprint')
                        or manifest.get('prepared_fingerprint') or '')


#: DP-7973. Prepared surfaces larger than this, together, are read in a
#: worker only: two million triangles held the window for 23.9 s.
LARGE_BYTES = 8 << 20


def prepared_surfaces(case_path) -> tuple[str, int]:
    """``(signature, bytes)`` of the prepared surfaces, without reading them.

    The signature is of the names and checksums Preparation recorded: equal
    ones are staged as the same surfaces. Empty when one has no checksum.
    """
    sources, _fingerprint = prepared_sources(case_path)
    root = Path(case_path) / 'foammesh' / 'geometry' / 'prepared'
    try:
        current = json.loads((root / 'current.json').read_text('utf-8'))
        records = json.loads((root / current['revision_id']
                              / 'prepared-geometry.json').read_text('utf-8')
                             ).get('sources', ())
        checksums = {}
        for record in records:
            checksums[record.get('prepared_name')] = record.get('sha256')
            if record.get('surface_prepared_name'):
                checksums[record['surface_prepared_name']] = record.get(
                    'surface_sha256')
        size = sum(path.stat().st_size for _name, path in sources)
    except (OSError, KeyError, ValueError) as error:
        raise StagingError(
            'no prepared geometry is published to size') from error
    named = [[str(name), path.name, checksums.get(path.name)]
             for name, path in sources]
    if not all(item[2] for item in named):
        return '', size
    return hashlib.sha256(json.dumps(named).encode()).hexdigest(), size


def staged_groups(case_path) -> dict:
    """``{name a surface is staged under: the prepared group it is part of}``.

    DP-7990. The solids of two files are both called ``face0``, and the
    second is staged as ``face0_2``. Which boundary that is cannot be read
    from its name, so it is worked out as :func:`stage_sources` names it.
    Empty while nothing is prepared.
    """
    try:
        sources, _fingerprint = _published(case_path)
    except StagingError:
        return {}
    taken: set = set()
    found = {}
    for display, _path, groups in sources:
        solids = [(ref['original_name'], group) for group in groups
                  for ref in group.get('source_refs') or ()
                  if ref.get('original_name')]
        if len(solids) < 2:
            solids = [(display, group) for group in groups[:1]] \
                or [(display, None)]
        for solid, group in solids:
            name = _unique(_safe(solid), taken)
            if group is not None:
                found[name] = group
    return found


def prepared_sources(case_path) -> tuple[list, str]:
    """``([(name, stl)], prepared fingerprint)`` of the published revision."""
    published, fingerprint = _published(case_path)
    sources = [(display, path) for display, path, _groups in published]
    if not sources:
        raise StagingError('the prepared geometry has no STL surface to size')
    return sources, fingerprint


def geometry_digest(staged) -> str:
    """Digest of the staged surfaces: the Reuse key's geometry half."""
    digest = hashlib.sha256()
    for item in sorted(staged, key=lambda s: s.name):
        digest.update(item.name.encode())
        digest.update(Path(item.path).read_bytes())
    return digest.hexdigest()
