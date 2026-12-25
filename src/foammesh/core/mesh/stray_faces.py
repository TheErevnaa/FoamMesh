"""DP-8948: faces of one region that lie on a boundary of another region.

MEASURED (a tube in a shell, two regions of snappyHexMesh, 2026-12-25): the
end caps of the two bodies lie in one plane and meet at the rim of the tube.
Three faces of the shell there were given the tube's caps, so the shell's
region came out of the split with ``tube_in`` (2 faces) and ``tube_out`` (1).
A solver would have treated them as an inlet and an outlet of the shell.

A face is a stray where all of this holds:

* its boundary was asked for as an external boundary of one body, that body
  is a region of the mesh, and that region holds faces of the boundary;
* the face is in another region, whose own body is known as well;
* no face of any other region lies on it. Two regions that share a wall have
  a face each, at the same place, and both are meant.

So interfaces, baffles, jump surfaces, periodic pairs, a boundary of a body
that is not meshed and one whose body is not known are never strays.

A stray goes to the boundary of its own region that is in the same plane and
shares an edge with it. Without one it stays where it is, and that is said.
"""
from __future__ import annotations

from dataclasses import dataclass
import gzip
import logging
from pathlib import Path
import re

from foammesh.core.quantities import count_text, names_text

logger = logging.getLogger(__name__)

#: The least cosine between a stray and the neighbour it goes to.
SAME_PLANE = 0.95
#: Two faces are at one place when their centres are nearer than this share
#: of the size of the face.
SAME_PLACE = 1e-3


@dataclass(frozen=True)
class Owned:
    """Whose each boundary is: ``{patch: region}`` of the boundaries that
    belong to the body of one region alone."""

    patches: dict

    @property
    def regions(self) -> set:
        return set(self.patches.values())


@dataclass(frozen=True)
class Stray:
    """The faces of *region* on *patch*, a boundary of *owner*; *targets* are
    the patches they belong to, ``''`` where no neighbour says it."""

    region: str
    patch: str
    owner: str
    faces: tuple
    targets: tuple

    @property
    def kept(self) -> int:
        return sum(not target for target in self.targets)


def owned_boundaries(document, case_path) -> Owned | None:
    """Whose boundary each patch of the case is, ``None`` with one region.

    *document* is the project document with its surface intent assessed
    (``handoff.project_document``).
    """
    from foammesh.core.geometry.zone_regions import bodies_of_regions
    from foammesh.core.quality.patch_identity import read_case_identity
    from foammesh.db import surface_intent as model

    if len(model.mesh_region_names(document)) < 2:
        return None
    identity = read_case_identity(case_path)
    if identity is None:
        return None
    region_of = bodies_of_regions(document, case_path)
    if len(set(region_of.values())) < 2:
        return None
    rows = {model._text(row.get('patchUuid')): (key, row)
            for key, row in (document.get('geometry') or {}).items()
            if model._is_surface(row) and model._text(row.get('patchUuid'))}
    found: dict[str, set] = {}
    for item in identity.entries:
        key, row = rows.get(item.patch_uuid or '', (None, None))
        region = '' if row is None else region_of.get(
            model._text(row.get('volume')), '')
        if region and (model._text(row.get('surfaceRole')) != model.EXTERNAL
                       or model.relations_of(document, key)):
            region = ''
        found.setdefault(item.solver_name, set()).add(region)
    owned = {name: next(iter(regions)) for name, regions in found.items()
             if len(regions) == 1 and '' not in regions}
    return Owned(owned) if len(set(owned.values())) > 1 else None


def _suspects(owned: Owned, patches, region_of) -> dict:
    """``{(patch, region): face indices}``: the faces of a boundary that are
    in a region other than its own, where its own region holds some too.

    *patches* are ``(name, first, last)``; *region_of* names the region of
    each face, ``''`` where it is not known.
    """
    import numpy as np

    # A split mesh has a table for each region: one name, several runs.
    runs: dict[str, list] = {}
    for name, first, last in patches:
        if name in owned.patches and last > first:
            runs.setdefault(name, []).append(np.arange(first, last))
    found = {}
    for name, held in runs.items():
        held, own = np.concatenate(held), owned.patches[name]
        here = region_of[held]
        if not (here == own).any():
            continue
        for region in sorted(owned.regions - {own}):
            faces = held[here == region]
            if faces.size:
                found[name, region] = faces
    return found


def find(owned: Owned, points, flat, offsets, patches, region_of) -> list:
    """The strays among the boundary faces ``flat[offsets[i]:offsets[i+1]]``.

    *points* are read at the vertices in *flat*; see :func:`_suspects`.
    Every region's faces are given together, or those that share a place
    cannot be told from strays.
    """
    import numpy as np
    from scipy.spatial import cKDTree

    suspects = _suspects(owned, patches, region_of)
    if not suspects:
        return []

    def ring(face):
        return flat[offsets[face]:offsets[face + 1]]

    def area(face):
        spots = points[ring(face)]
        return np.cross(spots, np.roll(spots, -1, axis=0)).sum(axis=0) / 2

    sizes = np.diff(offsets)
    of_vertex = np.repeat(np.arange(sizes.size), sizes)
    centres = np.stack([np.bincount(
        of_vertex, weights=points[flat, axis], minlength=sizes.size)
        for axis in range(3)], axis=1) / np.maximum(sizes, 1)[:, None]
    patch_of = np.full(sizes.size, -1, dtype=np.int64)
    for index, (_name, first, last) in enumerate(patches):
        patch_of[first:last] = index

    strays = []
    for (name, region), faces in suspects.items():
        # Any region: a wall between two regions has a face on either side.
        others = np.flatnonzero(region_of != region)
        near = cKDTree(centres[others]).query(centres[faces])[0]
        reach = SAME_PLACE * np.sqrt([np.linalg.norm(area(face))
                                      for face in faces])
        faces = faces[near > reach]
        if not faces.size:
            continue
        mine = [index for index, (patch, _first, _last) in enumerate(patches)
                if owned.patches.get(patch) == region]
        candidates = np.flatnonzero(
            np.isin(patch_of, mine) & (region_of == region))
        corners = np.unique(np.concatenate([ring(face) for face in faces]))
        touching = np.bincount(of_vertex, weights=np.isin(flat, corners),
                               minlength=sizes.size)
        edges: dict[tuple, list] = {}
        for face in candidates[touching[candidates] >= 2]:
            nodes = ring(face)
            for edge in zip(nodes, np.roll(nodes, -1)):
                edges.setdefault(tuple(sorted(map(int, edge))), []).append(
                    int(face))
        # A stray behind another one follows it, so the ones placed count as
        # neighbours of the rest.
        placed: dict[int, str] = {}
        while True:
            found = {int(face): target for face in faces
                     if int(face) not in placed
                     and (target := _neighbour(face, ring, area, points, edges,
                                               patch_of, patches))}
            if not found:
                break
            placed.update(found)
            for face, target in found.items():
                patch_of[face] = next(index for index, (patch, *_run)
                                      in enumerate(patches) if patch == target
                                      and index in mine)
                nodes = ring(face)
                for edge in zip(nodes, np.roll(nodes, -1)):
                    edges.setdefault(tuple(sorted(map(int, edge))),
                                     []).append(face)
        targets = tuple(placed.get(int(face), '') for face in faces)
        strays.append(Stray(region, name, owned.patches[name],
                            tuple(map(int, faces)), targets))
    return strays


def _neighbour(face, ring, area, points, edges, patch_of, patches) -> str:
    """The patch beside *face* in its plane, by the length they share."""
    import numpy as np

    own = area(face)
    shared: dict[str, float] = {}
    nodes = ring(face)
    for edge in zip(nodes, np.roll(nodes, -1)):
        for other in edges.get(tuple(sorted(map(int, edge))), ()):
            if other == face:
                continue
            beside = area(other)
            scale = np.linalg.norm(own) * np.linalg.norm(beside)
            if scale and np.dot(own, beside) >= SAME_PLANE * scale:
                patch = patches[patch_of[other]][0]
                shared[patch] = shared.get(patch, 0.) + float(
                    np.linalg.norm(points[edge[0]] - points[edge[1]]))
    ranked = sorted(shared, key=shared.get, reverse=True)
    if not ranked or len(ranked) > 1 and \
            shared[ranked[1]] > .999 * shared[ranked[0]]:
        return ''                       # none, or two that say it alike
    return ranked[0]


def kept_text(region: str, patch: str, owner: str, faces: int) -> str:
    """What is said of the strays that stay."""
    one = faces == 1
    return (f'Region {region} holds {count_text(faces, "face")} of {patch}, '
            f'a boundary of region {owner}, and no boundary of {region} lies '
            f'beside {"it" if one else "them"} in the same plane to give '
            f'{"it" if one else "them"} to. A solver would treat '
            f'{"it" if one else "them"} as {patch} in {region}')


def in_the_split(meshes: dict, owned: Owned | None) -> list[str]:
    """Give each stray of the split region *meshes* (``{region: polyMesh}``)
    to its neighbour, on disk; the sentences on those that stay."""
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import (
        _read_boundary, read_poly_mesh_boundary)

    if owned is None:
        return []
    tables = {region: _read_boundary(Path(mesh))
              for region, mesh in meshes.items()}
    # The names alone say whether there is anything to look at.
    if not any(patch.n_faces and region in owned.regions
               and owned.patches.get(patch.name, region) != region
               for region, table in tables.items() for patch in table):
        return []
    points, flat, offsets, patches, region_of, firsts = [], [], [0], [], [], {}
    nodes = faces = 0
    for region, mesh in meshes.items():
        read = read_poly_mesh_boundary(mesh, layout_expectation='any')
        firsts[region] = faces, read.face_base
        points.append(read.points)
        flat.append(read.face_vertices + nodes)
        offsets.extend(read.face_offsets[1:] + offsets[-1])
        for patch in read.patches:
            first = patch.start_face - read.face_base + faces
            patches.append((patch.name, first, first + patch.n_faces))
        nodes += len(read.points)
        count = len(read.face_offsets) - 1
        region_of += [region] * count
        faces += count
    strays = find(owned, np.concatenate(points), np.concatenate(flat),
                  np.asarray(offsets), patches, np.asarray(region_of))
    said, moves = [], {}
    for stray in strays:
        first, base = firsts[stray.region]
        moves.setdefault(stray.region, {}).update(
            (face - first + base, target)
            for face, target in zip(stray.faces, stray.targets) if target)
        if stray.kept:
            said.append(kept_text(stray.region, stray.patch, stray.owner,
                                  stray.kept) + '.')
    for region, given in moves.items():
        if given:
            try:
                give(Path(meshes[region]), given)
            except (OSError, ValueError, IndexError) as error:
                # The mesh is as it was: `give` replaces nothing until all
                # its files are written.
                logger.warning('stray faces of region %s stay: %s', region,
                               error)
                said += [f'Region {stray.region} holds '
                         f'{count_text(len(stray.faces) - stray.kept, "face")}'
                         f' of {stray.patch}, a boundary of region '
                         f'{stray.owner}, which could not be given to '
                         f'{stray.region}: its mesh files could not be '
                         f'written again.'
                         for stray in strays if stray.region == region
                         and stray.kept < len(stray.faces)]
                continue
            logger.info('%s of region %s went to its own boundaries: %s',
                        count_text(len(given), 'face'), region,
                        names_text(sorted(set(given.values()))))
    return said


# -- the files ---------------------------------------------------------------- #

def _open(path: Path, mode: str, packed: bool | None = None):
    packed = path.suffix == '.gz' if packed is None else packed
    return (gzip.open if packed else open)(
        path, mode, encoding='latin-1', newline='\n' if 'w' in mode else None)


def _member(mesh: Path, name: str) -> Path:
    path = mesh / name
    return path if path.is_file() else mesh / f'{name}.gz'


def _head(path: Path) -> tuple[str, int]:
    """The class and the number of entries of a list file (0: not one with
    an entry on each line)."""
    kind, header = '', True
    with _open(path, 'rt') as stream:
        for _line, text in zip(range(60), stream):
            word = re.match(r'\s*class\s+(\S+?);', text)
            kind = word[1] if word else kind
            if header:
                header = '}' not in text
            elif size := re.match(r'\s*(\d+)\s*$', text):
                return kind, int(size[1])
    return kind, 0


def _reordered(path: Path, made: Path, base: int, order) -> None:
    """Write the list *path* to *made* with the entries after *base* in
    *order* (each the entry, counted from *base*, that comes there)."""
    of_faces = path.name.startswith('faces')
    with _open(path, 'rt') as source, \
            _open(made, 'wt', path.suffix == '.gz') as target:
        for text in source:                       # the header, to its list
            target.write(text)
            if text.strip() == '(':
                break
        entry, depth, opened, seen, held = '', 0, False, 0, []
        for text in source:
            if text.strip() == ')' and not entry.strip():
                break
            entry += text
            depth += text.count('(') - text.count(')')
            opened = opened or '(' in text
            if depth or not entry.strip() or of_faces and not opened:
                continue                # a face of many corners, over lines
            if seen < base:
                target.write(entry)
            else:
                held.append(entry)
            entry, opened, seen = '', False, seen + 1
        else:
            raise ValueError(f'{path.name} has no end')
        if len(held) != len(order):
            raise ValueError(f'{path.name} does not hold {len(order)} '
                             'boundary faces')
        target.writelines(held[index] for index in order)
        target.write(entry + text)
        target.writelines(source)


def give(mesh: Path, moves: dict) -> None:
    """Move the faces of an ASCII polyMesh to other patches of it.

    *moves* is ``{face: patch}``. A patch is a run of faces, so the boundary
    faces change places, in every file that lists them. The files are
    replaced when all of them are written.
    """
    import numpy as np

    from foammesh.core.mesh.poly_mesh_boundary import _read_boundary
    from foammesh.support.foam_word import named_dictionaries
    from foammesh.support.utils import replace_retrying

    table = sorted(_read_boundary(mesh), key=lambda patch: patch.start_face)
    base = min(patch.start_face for patch in table)
    total = max(patch.end_face for patch in table)
    runs = {patch.name: [face for face in range(
        patch.start_face, patch.end_face) if face not in moves]
        for patch in table}
    for face, name in sorted(moves.items()):
        runs[name].append(face)
    order = np.asarray([face for run in runs.values() for face in run]) - base
    if not np.array_equal(np.sort(order), np.arange(total - base)):
        raise ValueError('the boundaries are not one run of faces each')
    placed = np.arange(total)
    placed[base + order] = np.arange(base, total)
    first, where = {}, base
    for name, run in runs.items():
        first[name], where = where, where + len(run)

    lists = [path for path in sorted(mesh.iterdir()) if path.is_file()
             and not path.name.startswith(('boundary', 'cell', 'point'))
             and _head(path) in (('labelList', total), ('faceList', total))]
    if not {'faces', 'owner'} <= {path.name.removesuffix('.gz')
                                  for path in lists}:
        raise ValueError('faces or owner is not a plain list')
    texts = {}
    zones = _member(mesh, 'faceZones')
    if zones.is_file():
        with _open(zones, 'rt') as stream:
            texts[zones] = re.sub(
                r'(faceLabels[^(;]*\(\s*)(\d[\d\s]*?)(\s*\))',
                lambda found: found[1] + '\n'.join(
                    str(placed[int(label)]) for label in found[2].split())
                + found[3], stream.read())
    path = _member(mesh, 'boundary')
    with _open(path, 'rt') as stream:
        words = stream.read()
    at = words.index('(', words.index('}'))
    pieces = [words[:at]]
    for name, _begins, opens, closes in named_dictionaries(words, at):
        body = re.sub(r'(\bnFaces\s+)\d+', rf'\g<1>{len(runs[name])}',
                      words[opens:closes])
        pieces += [words[at:opens], re.sub(
            r'(\bstartFace\s+)\d+', rf'\g<1>{first[name]}', body)]
        at = closes
    texts[path] = ''.join(pieces) + words[at:]

    made = {listed: listed.with_name(listed.name + '.foammesh-strays')
            for listed in (*lists, *texts)}
    try:
        for listed in lists:
            _reordered(listed, made[listed], base, order)
        for listed, text in texts.items():
            with _open(made[listed], 'wt', listed.suffix == '.gz') as stream:
                stream.write(text)
        for listed, new in made.items():
            replace_retrying(new, listed)
    finally:
        for new in made.values():
            new.unlink(missing_ok=True)


__all__ = ['Owned', 'Stray', 'find', 'give', 'in_the_split', 'kept_text',
           'owned_boundaries']
