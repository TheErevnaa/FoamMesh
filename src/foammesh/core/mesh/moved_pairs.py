"""The periodic pairs of a mesh that is scaled, moved or turned.

DP-7741. ``transformPoints`` moves the points of a mesh and nothing else. The
distance of a translated pair and the axis, centre and angle of a turned one
stand in the mesh's ``boundary`` file (a ``cyclic`` patch), in the record of
the pairs the export joins, and in the project, and they are numbers of the
mesh before. OpenFOAM stops on a pair whose sides do not meet under them.
The boundary file is written anew with the points; what is read from the
other two is carried through the case's frame record (``transform_record``)
where it is read, since the geometry they belong to did not move.
"""
from __future__ import annotations

import gzip
import re
from pathlib import Path

import numpy as np

from foammesh.support.foam_word import WORD

from .transform_record import is_identity, moved_point

#: How far the move of a turn may be from a turn, before it is not one.
_SHAPE = 1e-9
_NUMBER = r'[-+0-9.eE]+'
_VECTOR = rf'\(\s*({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})\s*\)'


def turn(axis, degrees) -> np.ndarray:
    """The matrix of a turn by *degrees* about *axis* through the origin."""
    axis = np.asarray(axis, dtype=float)
    length = float(np.linalg.norm(axis))
    if not length:
        return np.eye(3)
    x, y, z = axis / length
    cross = np.array([[0, -z, y], [z, 0, -x], [-y, x, 0]])
    angle = np.radians(float(degrees))
    return (np.eye(3) + np.sin(angle) * cross
            + (1.0 - np.cos(angle)) * cross @ cross)


def stays_a_turn(matrix, axis, degrees=None) -> bool:
    """Is the turn about *axis* still a turn in a mesh moved by *matrix*?

    It is after a move, a turn and an even scale, and after a scale along
    the axis alone. Two sides a turn apart are not after any other.
    """
    linear = np.asarray(matrix, dtype=float)[:3, :3]
    about = turn(axis, 37.0 if degrees is None else degrees)
    seen = linear @ about @ np.linalg.inv(linear)
    return bool(np.allclose(seen @ seen.T, np.eye(3), atol=_SHAPE))


def moved_shift(matrix, shift) -> list[float]:
    """The distance *shift* between two sides, after *matrix*."""
    return [float(v) + 0.0 for v in np.asarray(matrix, dtype=float)[:3, :3]
            @ np.asarray(shift, dtype=float)]


def moved_axis(matrix, axis) -> list[float]:
    axis = np.asarray(matrix, dtype=float)[:3, :3] @ np.asarray(
        axis, dtype=float)
    length = float(np.linalg.norm(axis))
    return [float(v) + 0.0 for v in (axis / length if length else axis)]


def _mirrors(matrix) -> bool:
    return bool(np.linalg.det(np.asarray(matrix, dtype=float)[:3, :3]) < 0.0)


def moved_pair(matrix, record: dict) -> dict:
    """*record* with the transform of its pair as it is after *matrix*.

    Both spellings are read: a vector under one key (``separation``,
    ``translation``, ``rotationAxis``, ``rotationCentre``) and one under
    three (``translationX`` ...), and the angle as ``rotationAngle`` or
    ``rotationAngleDegrees``. Every other key is kept as it is.
    """
    result = dict(record)
    if is_identity(matrix):
        return result
    kind = str(getattr(record.get('transform'), 'value',
                       record.get('transform')) or '')
    # Only the numbers the pair is joined by: a row keeps the others at the
    # values they were left with, and those say nothing about the mesh.
    vectors = {'separation': moved_shift, 'translation': moved_shift,
               'rotationAxis': moved_axis, 'rotationCentre': moved_point}
    for key, move in vectors.items():
        if key.startswith('rotation') != kind.startswith('rotat'):
            continue
        if record.get(key) is not None:
            result[key] = [float(v) for v in move(matrix, record[key])]
        parts = [key + axis for axis in 'XYZ']
        if any(record.get(part) is not None for part in parts):
            for part, value in zip(parts, move(
                    matrix, [float(record.get(p) or 0.0) for p in parts])):
                result[part] = float(value)
    if kind.startswith('rotat') and _mirrors(matrix):
        for key in ('rotationAngle', 'rotationAngleDegrees'):
            if record.get(key) is not None:
                result[key] = 0.0 - float(record[key])
    return result


# --------------------------------------------------------------------------- #
# The mesh's own boundary file
# --------------------------------------------------------------------------- #

def _read(poly_mesh) -> tuple[Path, str] | None:
    for name, opening in (('boundary', open), ('boundary.gz', gzip.open)):
        path = Path(poly_mesh) / name
        if path.is_file():
            with opening(path, 'rb') as stream:
                return path, stream.read().decode('latin-1')
    return None


def boundary_text(poly_mesh) -> str:
    """The boundary file of a mesh as it stands, ``''`` where there is none."""
    found = _read(poly_mesh)
    return found[1] if found else ''


def _entries(text: str):
    """The patch entries of a boundary file: ``(name, start, end)``."""
    for match in re.finditer(rf'({WORD})\s*\{{([^{{}}]*)\}}', text):
        if match.group(1) != 'FoamFile':
            yield match.group(1), match.start(2), match.end(2)


def patch_faces(poly_mesh) -> dict[str, int]:
    """``{patch: number of faces}`` of a mesh, by its boundary file."""
    text = boundary_text(poly_mesh)
    found = {}
    for name, start, end in _entries(text):
        count = re.search(r'\bnFaces\s+(\d+)\s*;', text[start:end])
        if count:
            found[name] = int(count.group(1))
    return found


def _vector(entry: str, key: str):
    found = re.search(rf'\b{key}\s+{_VECTOR}\s*;', entry)
    return [float(v) for v in found.groups()] if found else None


def _number(entry: str, key: str):
    found = re.search(rf'\b{key}\s+({_NUMBER})\s*;', entry)
    return float(found.group(1)) if found else None


def moved_boundary_text(text: str, matrix) -> str:
    """The boundary file *text* with every pair's transform after *matrix*."""
    pieces, at = [], 0
    for _name, start, end in _entries(text):
        entry = text[start:end]
        for key, move in (('separation', moved_shift),
                          ('separationVector', moved_shift),
                          ('rotationAxis', moved_axis),
                          ('rotationCentre', moved_point)):
            value = _vector(entry, key)
            if value is not None:
                moved = ' '.join(f'{float(v):.17g}'
                                 for v in move(matrix, value))
                entry = re.sub(rf'(\b{key}\s+){_VECTOR}',
                               lambda found: f'{found.group(1)}({moved})',
                               entry, count=1)
        angle = _number(entry, 'rotationAngle')
        if angle is not None and _mirrors(matrix):
            entry = re.sub(rf'(\brotationAngle\s+){_NUMBER}', lambda found:
                           f'{found.group(1)}{0.0 - angle:.17g}', entry,
                           count=1)
        pieces += [text[at:start], entry]
        at = end
    return ''.join((*pieces, text[at:]))


def move_boundary(poly_mesh, matrix) -> bool:
    """Write the pairs of the mesh in *poly_mesh* as they are after *matrix*;
    whether anything had to be written."""
    found = _read(poly_mesh)
    if found is None or is_identity(matrix):
        return False
    path, text = found
    moved = moved_boundary_text(text, matrix)
    if moved == text:
        return False
    data = moved.encode('latin-1')
    path.write_bytes(gzip.compress(data) if path.suffix == '.gz' else data)
    return True


def turn_faces(poly_mesh, matrix) -> bool:
    """Turn every face of a mirrored mesh; whether that was needed.

    DP-9287. A face points from its owner to its neighbour by the order of
    its points, and the mirror image of that order points the other way, so
    every cell was inside out. The first point stays the first, by which the
    two sides of a periodic pair know each other. Written as text whatever
    the file was: each file of a mesh names its own format.
    """
    if not _mirrors(matrix):
        return False
    from foammesh.support.utils import replace_retrying

    from . import poly_mesh_topology as topology

    poly_mesh = Path(poly_mesh)
    head = topology._head(poly_mesh, 'faces')
    flat, offsets = topology._faces(poly_mesh, head, topology._Widths(), {})
    offsets = np.asarray(offsets, dtype=np.int64)
    sizes = np.diff(offsets)
    first = np.repeat(offsets[:-1], sizes)
    place = np.arange(len(flat), dtype=np.int64)
    turned = np.asarray(flat)[np.where(
        place == first, place, first + np.repeat(offsets[1:], sizes) - place)]
    new = head.path.with_name('faces.turned')
    with new.open('w', encoding='ascii', newline='\n') as stream:
        stream.write(
            'FoamFile\n{\n    format      ascii;\n    class       faceList;\n'
            '    location    "constant/polyMesh";\n    object      faces;\n}\n\n'
            f'{len(sizes)}\n(\n')
        for start in range(0, len(sizes), 1 << 16):
            part = sizes[start:start + (1 << 16)].tolist()
            text = ''.join(f'{size}(' + ' '.join(['%d'] * size) + ')\n'
                           for size in part)
            stream.write(text % tuple(
                turned[offsets[start]:offsets[start + len(part)]].tolist()))
        stream.write(')\n')
    replace_retrying(new, poly_mesh / 'faces')
    if head.path.suffix == '.gz':
        head.path.unlink()
    return True


def turned_pairs(case_path) -> list[tuple[str, list, float | None]]:
    """``[(name, axis, degrees)]`` of every pair of the current mesh whose
    sides are a turn apart: made in the mesh, or left for the export."""
    result, seen = [], set()
    found = _read(Path(case_path) / 'constant' / 'polyMesh')
    for name, start, end in _entries(found[1]) if found else ():
        entry = found[1][start:end]
        axis = _vector(entry, 'rotationAxis')
        kind = re.search(r'\b(?:transformType|transform)\s+(\w+)\s*;', entry)
        if axis is None or (kind and kind.group(1) != 'rotational'):
            continue
        other = re.search(r'\bneighbourPatch\s+([^\s;]+)\s*;', entry)
        sides = frozenset((name, other.group(1) if other else name))
        if sides not in seen:
            seen.add(sides)
            result.append((' / '.join(sorted(sides)), axis,
                           _number(entry, 'rotationAngle')))
    try:
        from foammesh.core.import_export.couplings import recorded_couplings
        recorded = recorded_couplings(case_path)
    except Exception:  # noqa: BLE001 - the export says why it cannot be read
        recorded = []
    for item in recorded:
        sides = frozenset((str(item.get('owner_patch')),
                           str(item.get('neighbour_patch'))))
        if (str(item.get('transform') or '') == 'rotational'
                and item.get('rotationAxis') and sides not in seen):
            seen.add(sides)
            result.append((str(item.get('name') or 'pair'),
                           list(item['rotationAxis']),
                           item.get('rotationAngle')))
    return result


def refusal(case_path, request) -> str:
    """Why *request* cannot be done to a mesh with its pairs, or ``''``."""
    from .transform_record import request_matrix

    if request.operation != 'scale' or len(
            {abs(float(v)) for v in request.vector}) == 1:
        return ''
    matrix = request_matrix(request)
    bent = [(name, axis) for name, axis, degrees in turned_pairs(case_path)
            if not stays_a_turn(matrix, axis, degrees)]
    if not bent:
        return ''
    names = ', '.join(name for name, _axis in bent)
    axis = ' '.join(f'{float(v):g}' for v in bent[0][1])
    return (
        f'The two sides of the periodic pair {names} are a turn about the '
        f'axis ({axis}) apart. A scale that is not the same in every '
        'direction leaves two sides that no turn carries onto each other, '
        'so the pair would be lost. Scale by one factor in all three '
        'directions, or along that axis only.'
        if len(bent) == 1 else
        f'The two sides of each of the periodic pairs {names} are a turn '
        'apart. A scale that is not the same in every direction leaves sides '
        'that no turn carries onto each other, so the pairs would be lost. '
        'Scale by one factor in all three directions, or along the axis of '
        'the pairs only.')
