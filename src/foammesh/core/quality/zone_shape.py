"""DP-8086: is the cell zone of a body the space of that body?

MEASURED on snappyHexMesh (a porous plate of 1 mm in a duct, cells of 2.1 mm,
2026-12-24): the cell zone ``plate`` held all 202,648 cells of the duct. The
check asked only whether the zone has cells and said Good, and the export and
the hand-off passed it on, so the whole duct would have been porous.

The cells of the zone are compared with the cells centred in the body, by
volume. What the mesh does not hold of a body (the part beyond the wall of a
duct) is not asked for, and neither are cells that belong to another zone (a
body in the body). A mesh of cells about as large as the body is thick is not
exact, so a zone is another space only when more than half of the body's
volume lies in it beside the body, or is missing from it.
"""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger(__name__)

#: The share of the body that may be missing, or be there beside it.
SHARE = .5
#: What was measured, for a page that asks again: never measured there.
_KNOWN: dict = {}
_KEPT = 32


def solids(document, case_path) -> dict:
    """``{body name: (((file, solids or None), ...), ...)}``: what the closed
    surface of each imported body typed Cell zone is read from. The first
    that closes is it: the body's own surfaces, then with the interfaces it
    is a side of (its own are closed where the pair lies on them twice)."""
    from foammesh.core.geometry.body_regions import _bounding_solids
    from foammesh.core.geometry.store import GeometryArtifactStore

    def text(value) -> str:
        return str(getattr(value, 'value', value) or '')

    rows = (document or {}).get('geometry') or {}
    bodies = {key: row for key, row in rows.items() if hasattr(row, 'get')
              and text(row.get('gType')) == 'volume'
              and text(row.get('cfdType')) == 'cellZone'
              and text(row.get('shape')) in ('', 'triSurfaceMesh')}
    if not bodies:
        return {}
    entries = {str(entry.get('geometry_id')): entry
               for entry in GeometryArtifactStore(case_path).entries()}
    alone = dict(document, surfaceRelations={})
    found = {}
    for key, row in bodies.items():
        for asked in (alone, document):
            held = tuple(sorted(
                (path, None if names is None else tuple(sorted(names)))
                for path, names in _bounding_solids(
                    asked, key, entries).items()))
            ways = found.setdefault(text(row.get('name')), ())
            if held and held not in ways:
                found[text(row.get('name'))] = (*ways, held)
    return found


def compare(bodies, case_path, meshes, *, measure=True) -> dict[str, dict]:
    """``{zone: {'body', 'zone', 'outside', 'missing', 'body_box',
    'zone_box', 'thickness'}}`` of the zones that are not their body.

    *bodies* are ``{'zone', 'solids'}`` and *meshes* the ``polyMesh`` folders
    that together hold the mesh. Volumes are in cubic metres, boxes ``(low,
    high)``. Without *measure* only what was measured before is answered.
    """
    from foammesh.core.mesh import transform_record

    bodies = [body for body in bodies if body.get('solids')]
    if not bodies:
        return {}
    frame = transform_record.load(case_path)
    key = (tuple(_stamp(mesh) for mesh in meshes), frame.tobytes(), tuple(
        (body['zone'], body['solids'], tuple(
            _time(path) for way in body['solids'] for path, _names in way))
        for body in bodies))
    if key not in _KNOWN and measure:
        found = _measure(bodies, meshes, frame)
        if found is None:
            return {}
        while len(_KNOWN) >= _KEPT:
            _KNOWN.pop(next(iter(_KNOWN)))
        _KNOWN[key] = found
    return _KNOWN.get(key, {})


def _time(path):
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _stamp(mesh) -> tuple:
    return (str(mesh), *(
        _time(path) for name in ('points', 'owner', 'cellZones')
        for path in (Path(mesh) / name, Path(mesh) / f'{name}.gz')))


def _measure(bodies, meshes, frame) -> dict | None:
    import numpy as np

    from foammesh.core.geometry import zone_cells
    from foammesh.core.geometry.body_regions import _skin
    from foammesh.core.geometry.clear_point import wall_of
    from foammesh.core.quality.thin_regions import memory_needed
    from foammesh.openfoam.case_builder import _closes
    from foammesh.support.resource_budget import memory_refusal

    shapes = []
    for body in bodies:
        for way in body['solids']:
            triangles, corners = _skin(dict(way))
            if not triangles or not _closes(triangles, corners):
                continue
            shapes.append(SimpleNamespace(
                zone=body['zone'], skin=(triangles, corners),
                surface=wall_of(triangles, corners)[0],
                whole=zone_cells.volume(triangles, corners),
                held=0.0, inside=0.0, both=0.0, low=[], high=[]))
            break
    if not shapes:
        return {}
    refusal = memory_refusal('comparing the cell zones with their bodies',
                             max(map(memory_needed, meshes)))
    if refusal is not None:
        logger.info('the cell zones were not compared: %s', refusal)
        return None
    edges = [_add(mesh, shapes, frame) for mesh in meshes]
    low = np.min([edge[0] for edge in edges], axis=0)
    high = np.max([edge[1] for edge in edges], axis=0)
    found = {}
    for shape in shapes:
        box = shape.surface.GetBounds()
        first, last = np.array(box[0::2]), np.array(box[1::2])
        # A body thinner than the cells has no cell centred in it.
        size = max(shape.inside, shape.whole if (
            (first >= low) & (last <= high)).all() else 0.0)
        outside, missing = (shape.held - shape.both,
                            shape.inside - shape.both)
        if not shape.held or (outside <= SHARE * size
                              and missing <= SHARE * shape.inside):
            continue
        found[shape.zone] = {
            'body': shape.whole, 'zone': shape.held, 'outside': outside,
            'missing': missing,
            'body_box': (tuple(map(float, first)), tuple(map(float, last))),
            'zone_box': (tuple(map(float, np.min(shape.low, axis=0))),
                         tuple(map(float, np.max(shape.high, axis=0)))),
            'thickness': zone_cells.thickness(*shape.skin)}
    return found


def _add(mesh, shapes, frame) -> tuple:
    """Add the cells of one ``polyMesh`` to *shapes*; its corners."""
    import numpy as np

    from foammesh.core.export.source_mesh import _poly_mesh_volumes
    from foammesh.core.geometry import zone_cells
    from foammesh.core.mesh.poly_mesh_boundary import (
        _read_labels, _read_zones)
    from foammesh.core.quality.thin_regions import _cell_centres

    mesh = Path(mesh)
    owner = _read_labels(mesh, 'owner')
    neighbour = _read_labels(mesh, 'neighbour')
    cells = 1 + int(max(owner.max(initial=-1), neighbour.max(initial=-1)))
    centres, points, corners, offsets, _faces = _cell_centres(
        mesh, owner, neighbour, cells, frame)
    points = np.asarray(points)
    volumes = np.abs(_poly_mesh_volumes(SimpleNamespace(
        cell_count=cells, points=points, face_vertices=corners,
        face_offsets=offsets, internal_face_count=neighbour.size,
        face_count=owner.size, owner=owner, neighbour=neighbour)))
    zones = {zone.name: zone.labels for zone in _read_zones(mesh, 'cellZones')}
    others = np.zeros(cells, dtype=np.int32)
    for labels in zones.values():
        others[labels] += 1
    for shape in shapes:
        held = np.zeros(cells, dtype=bool)
        held[zones.get(shape.zone, [])] = True
        box = shape.surface.GetBounds()
        near = np.flatnonzero(
            (held | (others == 0))
            & (centres >= box[0::2]).all(axis=1)
            & (centres <= box[1::2]).all(axis=1))
        within = np.zeros(cells, dtype=bool)
        within[near[zone_cells.inside(shape.surface, centres[near])]] = True
        shape.held += float(volumes[held].sum())
        shape.inside += float(volumes[within].sum())
        shape.both += float(volumes[within & held].sum())
        if held.any():
            # Of the cells' middles: enough to show where the zone reaches.
            shape.low.append(centres[held].min(axis=0))
            shape.high.append(centres[held].max(axis=0))
    return points.min(axis=0), points.max(axis=0)
