"""DP-8034: does the finished mesh hold every body asked for as a cell zone?

A body typed *Cell zone* (a rotating, a porous or a solid one, or just a
named space) is a cell zone of the mesh, or the set-up that acts on it has no
cells to act on. MEASURED (a porous body imported into a duct, 2026-12-24):
snappyHexMesh was asked for the face zone around it alone, the mesh had no
``cellZones`` file, and the run, the check and the export said nothing.

The question is asked of the project, never of the dictionary the mesh was
made from: what was not written there is exactly what would be missed.
"""
from __future__ import annotations

import logging
import math
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

MISSING = 'missing'
EMPTY = 'empty'
#: DP-8086. The zone holds cells, and they are not those in the body.
OTHER = 'other'


def asked(document) -> list[dict]:
    """``{'name', 'zone', 'drawn'}`` of each body typed Cell zone: the word
    its zone is written under, and whether it is a shape drawn in the case."""
    from foammesh.core.mesh.zone_names import (
        cell_zone_names, cell_zone_words)

    def text(value) -> str:
        return str(getattr(value, 'value', value) or '')

    names = [name for name in dict.fromkeys(cell_zone_names(document)) if name]
    words = cell_zone_words(names)
    shapes = {text(row.get('name')): text(row.get('shape'))
              for row in ((document or {}).get('geometry') or {}).values()
              if hasattr(row, 'get') and text(row.get('gType')) == 'volume'
              and text(row.get('cfdType')) == 'cellZone'}
    return [{'name': name, 'zone': words.get(name) or name,
             'drawn': shapes.get(name) not in ('', 'triSurfaceMesh', None)}
            for name in names]


def with_solids(bodies, document, case_path) -> list[dict]:
    """The rows of :func:`asked`, each imported body with ``solids``: what
    its closed surface is read from (``zone_shape.solids``)."""
    from foammesh.core.quality import zone_shape

    try:
        held = zone_shape.solids(document, case_path) if bodies else {}
    except Exception as error:  # noqa: BLE001 - asked for its cells alone
        logger.info('the bodies of the cell zones were not read: %s', error)
        return list(bodies)
    return [{**body, 'solids': held[body['name']]}
            if body['name'] in held and not body['drawn'] else body
            for body in bodies]


def _meshes(case_path) -> list | None:
    """The ``polyMesh`` folders that hold the case's mesh, ``None`` without.

    A mesh made on several cores and not joined yet is in its pieces, beside
    an older whole one (the background mesh, or that of the run before).
    """
    root = Path(case_path)
    whole = root / 'constant' / 'polyMesh'
    pieces = [path / 'constant' / 'polyMesh'
              for path in root.glob('processor[0-9]*')]
    made, cut = _written(whole), [_written(piece) for piece in pieces]
    if pieces and None not in cut and (made is None or min(cut) > made):
        return pieces
    return None if made is None else [whole]


def sizes(case_path) -> dict[str, int] | None:
    """``{cell zone: cells}`` of the case's mesh, or ``None`` without one."""
    meshes = _meshes(case_path)
    if meshes is None:
        return None
    found: dict[str, int] = {}
    for mesh in meshes:
        for name, size in _read(mesh):
            found[name] = found.get(name, 0) + size
    return found


def _written(mesh: Path) -> int | None:
    for name in ('boundary', 'boundary.gz'):
        try:
            return (mesh / name).stat().st_mtime_ns
        except OSError:
            continue
    return None


def _read(mesh: Path) -> tuple:
    for name in ('cellZones', 'cellZones.gz'):
        try:
            stat = (mesh / name).stat()
        except OSError:
            continue
        return _read_once(str(mesh), stat.st_mtime_ns, stat.st_size)
    return ()


@lru_cache(maxsize=64)
def _read_once(mesh: str, _written: int, _bytes: int) -> tuple:
    from foammesh.core.import_export.handoff import read_zones

    return tuple((str(zone['name']), int(zone.get('size') or 0))
                 for zone in read_zones(Path(mesh), 'cellZones'))


def missing(bodies, case_path, *, measure=True) -> list[dict]:
    """The rows of :func:`asked` whose zone the mesh lacks (``why`` is
    ``missing``), holds without a cell (``empty``) or fills with cells that
    are not those in the body (``other``, DP-8086: asked of the rows with
    ``solids``, and measured only with *measure*)."""
    from foammesh.core.import_export.zone_split import resolve_cell_zone

    if not bodies:
        return []
    held = sizes(case_path)
    if held is None:
        return []
    found, filled = [], []
    for body in bodies:
        zone = resolve_cell_zone(body['name'], held, written=body['zone'])
        if zone is None or not held[zone]:
            found.append({**body, 'zone': zone or body['zone'],
                          'why': MISSING if zone is None else EMPTY})
        elif body.get('solids'):
            filled.append({**body, 'zone': zone})
    if filled:
        from foammesh.core.quality import zone_shape

        try:
            other = zone_shape.compare(filled, case_path, _meshes(case_path),
                                       measure=measure)
        except Exception as error:  # noqa: BLE001 - it does hold cells
            logger.warning('the cell zones were not compared with their '
                           'bodies: %s', error)
            other = {}
        found += [{**body, 'why': OTHER, 'shape': other[body['zone']]}
                  for body in filled if body['zone'] in other]
    return found


def message(body: dict) -> str:
    """What the check says of one row of :func:`missing`."""
    if body['why'] == OTHER:
        return (f'{body["name"]} is to be a cell zone, but {_beside(body)}, '
                'so a rotating, porous or solid setting would act on the '
                f'wrong cells. {_size_needed(body)}; Accept anyway keeps the '
                'mesh as it is.')
    if body['why'] == EMPTY:
        what = f'the cell zone {body["zone"]} of the mesh holds no cells'
    else:
        what = f'the mesh holds no cell zone {body["zone"]}'
    return (f'{body["name"]} is to be a cell zone, but {what}, so a rotating, '
            'porous or solid setting for it has no cells to act on. Mesh the '
            'case again. If it stays so, check that the surfaces of '
            f'{body["name"]} are closed, that they are internal faces or an '
            'interface and not walls, and that it lies in the space that is '
            'meshed; Accept anyway keeps the mesh without it.')


def at_point(text, document, case_path) -> str:
    """The body whose zone is filled from the point that *text* says "is not
    inside the mesh" (DP-8129), or ``''``."""
    import re

    from foammesh.core.import_export.zone_split import resolve_cell_zone

    number = r'[-+\d.eE]+'
    said = re.search(rf'Point \(({number}) ({number}) ({number})\) is not '
                     'inside the mesh', text)
    written = Path(case_path) / 'system' / 'snappyHexMeshDict'
    if said is None or not written.is_file():
        return ''
    at = [float(value) for value in said.groups()]
    points = {}
    for found in re.finditer(
            rf'cellZone\s+"?([^\s;"]+)"?;\s*mode\s+insidePoint;\s*'
            rf'insidePoint\s*\(\s*({number})\s+({number})\s+({number})\s*\)',
            written.read_text(encoding='utf-8', errors='replace')):
        points[found[1]] = [float(value) for value in found.groups()[1:]]
    for body in asked(document):
        point = points.get(resolve_cell_zone(
            body['name'], points, written=body['zone']))
        if point is not None and all(
                math.isclose(a, b, rel_tol=1e-5, abs_tol=1e-9)
                for a, b in zip(at, point)):
            return body['name']
    return ''


def _beside(body: dict) -> str:
    """How the cells of the zone differ from the body, in numbers."""
    from foammesh.core.display_unit import format_volume
    from foammesh.core.mesh.presentation import extent_text

    def said(volume, box):
        size = extent_text([b - a for a, b in zip(*box)])
        return format_volume(volume) + (f' ({size})' if size else '')

    shape = body['shape']
    what = (f'the cell zone {body["zone"]} of the mesh is not that body: it '
            f'fills {said(shape["zone"], shape["zone_box"])} and '
            f'{body["name"]} is {said(shape["body"], shape["body_box"])}')
    if shape['outside'] >= shape['missing']:
        return f'{what}, with {format_volume(shape["outside"])} beside it'
    return f'{what}, of which {format_volume(shape["missing"])} is missing'


def _size_needed(body: dict) -> str:
    from foammesh.core.display_unit import short_length

    thick = body['shape'].get('thickness')
    size = f' ({short_length(thick)})' if thick else ''
    return ('Make the cells at its surfaces no larger than the thickness of '
            f'{body["name"]}{size} and mesh the case again. If it stays so, check that the surfaces of '
            f'{body["name"]} are closed and are where the mesh is')


def export_notes(document, case_path, *, measure=True) -> list[str]:
    """What the export says of the imported bodies whose zone is missing or
    is another space; the second without *measure* only where the check has
    measured it (a page asks on the window's thread).

    A shape drawn in the case is left out: its cells are picked at the export
    (or the export refuses, for a sliding zone).
    """
    from foammesh.support.resource_budget import refusals_told

    with refusals_told() as told:
        bodies = missing(with_solids(asked(document), document, case_path),
                         case_path, measure=measure)
    return [f'{body["name"]} is to be a cell zone, but {_beside(body)}. '
            f'{_size_needed(body)}.' if body['why'] == OTHER else
            f'{body["name"]} is to be a cell zone, but the mesh holds no '
            'cells for it, so the exported mesh has no cell zone '
            f'{body["zone"]}. Mesh the case again before you export it.'
            for body in bodies if not body['drawn']] + [
                f'Not checked, too little memory: {refusal}.'
                for refusal in told]
