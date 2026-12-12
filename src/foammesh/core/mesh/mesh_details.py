"""What FoamMesh measures on an exported mesh for the solver application.

``plans/FOAMCAD_HANDOFF_2_FOAMMESH_SIDE.md`` R13. The export for FoamFlow
carries, beside the mesh, the numbers a solver set-up needs from it: each
patch's area, normal and centre, each region's volume and bounding box, the
cell sizes, each zone's size and place. They are measured here from the
polyMesh as it was exported, so they describe exactly what the solver
application opens.

Two levels, by what the machine's memory allows (there is no cell limit):

* **The boundary level** reads the boundary faces and their points only
  (:func:`read_poly_mesh_boundary`). It gives the patch details, the
  bounding box, and the region's volume and centre -- the volume of a closed
  boundary is the sum over its faces, with no cell read.
* **The cell level** reads the whole mesh and adds the cell sizes and the
  details of every cell zone and face zone. It runs when its estimated
  memory fits what is free; when it does not, the result says so and holds
  the boundary level alone.

Faces are measured in blocks with numpy, never one at a time. A face is cut
into triangles about the mean of its points, as OpenFOAM does, so a warped
face is measured the way the solver will measure it.

Nothing here imports Qt, VTK, PyFoam or Gmsh.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, read_counts, read_poly_mesh, read_poly_mesh_boundary)

#: Faces measured at a time: the temporaries are a few hundred bytes a face.
BLOCK_FACES = 500_000

#: A patch is planar when no point of it is further from its plane than this
#: fraction of the patch's own diagonal ...
PLANAR_OWN_FRACTION = 1e-4
#: ... or than this fraction of the largest coordinate, which is what a
#: points file written at OpenFOAM's default six digits can show at all.
PLANAR_PRECISION_FRACTION = 2e-6
#: Below this share of its area a patch's summed area vector is no direction:
#: a closed wall has none.
_DIRECTION_SHARE = 1e-6
#: A patch has an axis when this share of its area faces along one line, one
#: way or the other: the front and back of a 2D mesh held in one patch.
_AXIS_SHARE = 0.9999

#: Bytes of peak the cell level needs, per unit of mesh.
#:
#: DP-6669, MEASURED 2026-12-08 (``plans/evidence/dp6669``): the peak
#: private bytes ``measure(..., cell_level='always')`` adds, on blockMesh hex
#: boxes of 0.10, 0.20, 1.33, 3.03, 5.27 and 8.00 M cells (5.27 M binary,
#: ASCII and gzipped) and the 1.27 M-cell snappy mesh R14_snapshot_big. The
#: peak is the face blocks' temporaries (:data:`BLOCK_FACES` faces cut into
#: triangles: about 680 MB once a mesh has a whole block, 1,360 bytes a face
#: of the block for four points a face) plus about 75 bytes a face of the
#: whole mesh, points and cells included; 0.98 GB at 1.33 M cells, 1.87 GB
#: at 5.27 M, 2.49 GB at 8.00 M. The file's format does not move it: plain
#: files are mapped, and a ``.gz`` is decompressed and let go before the
#: blocks run (5.27 M: 1.87 GB binary, ASCII and gzipped alike). The
#: factors below ask 1.65 to 1.86 times every measurement (the 1,000-cell
#: box's figure is the imports' own peak, 4 MB of working set): ``block`` is per
#: face of one block and allows six points a face; ``file`` keeps one
#: decompressed copy in hand. The factors these replace (``file`` 6,
#: ``faces`` 184, ``points`` 48, ``cells`` 64, the reader's own) asked 3.8
#: to 5.2 times the peak at 5.27 M cells, so a mesh that fitted was not
#: read whole, and half of it at 0.1 M cells, where the block was not
#: counted at all.
CELL_LEVEL_FACTORS = {'file': 0.5, 'block': 2048.0, 'faces': 96.0,
                      'points': 24.0, 'cells': 24.0,
                      'fixed': 64 * 1024 * 1024}


class MeshDetailsError(ValueError):
    """The mesh could not be measured; ``reason`` is a stable code."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


# --------------------------------------------------------------------------- #
# Faces, a block at a time
# --------------------------------------------------------------------------- #

class _Block:
    """Faces ``[first, last)`` of a face list, cut into triangles."""

    __slots__ = ('count', 'starts', 'points', 'area_vectors', 'areas',
                 'centres', 'volumes', 'moments')

    def __init__(self, points, vertices, offsets, first: int, last: int,
                 origin, *, volumes: bool = False, ids=None):
        if ids is None:
            low = int(offsets[first])
            used = vertices[low:int(offsets[last])]
            sizes = np.diff(offsets[first:last + 1])
            starts = offsets[first:last] - low
        else:
            sizes = offsets[ids + 1] - offsets[ids]
            starts = np.cumsum(sizes) - sizes
            used = vertices[np.repeat(offsets[ids] - starts, sizes)
                            + np.arange(int(sizes.sum()), dtype=np.int64)]
        if sizes.size and int(sizes.min()) < 1:
            raise MeshDetailsError(
                'empty_face', 'The mesh has a face with no points.')
        self.count = int(sizes.size)
        self.starts = starts
        here = points[used] - origin
        self.points = here
        if not self.count:
            self.area_vectors = np.zeros((0, 3))
            self.areas = np.zeros(0)
            self.centres = np.zeros((0, 3))
            self.volumes = np.zeros(0)
            self.moments = np.zeros((0, 3))
            return
        following = np.arange(1, here.shape[0] + 1, dtype=np.int64)
        following[starts + sizes - 1] = starts
        after = here[following]
        mean = np.add.reduceat(here, starts, axis=0) / sizes[:, None]
        apex = np.repeat(mean, sizes, axis=0)
        triangles = 0.5 * np.cross(here - apex, after - apex)
        self.area_vectors = np.add.reduceat(triangles, starts, axis=0)
        self.areas = np.linalg.norm(self.area_vectors, axis=1)
        weights = np.linalg.norm(triangles, axis=1)
        total = np.add.reduceat(weights, starts)
        weighted = np.add.reduceat(
            weights[:, None] * (apex + here + after) / 3.0, starts, axis=0)
        flat = total <= 0.0
        self.centres = np.where(
            flat[:, None], mean, weighted / np.where(flat, 1.0, total)[:, None])
        if volumes:
            # Each triangle and the origin make a tetrahedron; over a closed
            # surface their signed volumes sum to the volume inside it, and
            # their first moments to the volume's.
            signed = np.einsum('ij,ij->i', apex, np.cross(here, after)) / 6.0
            self.volumes = np.add.reduceat(signed, starts)
            self.moments = np.add.reduceat(
                signed[:, None] * (apex + here + after) / 4.0, starts, axis=0)
        else:
            self.volumes = self.moments = None


def _blocks(first: int, last: int):
    for start in range(first, last, BLOCK_FACES):
        yield start, min(start + BLOCK_FACES, last)


def _box(low, high) -> dict | None:
    if low is None:
        return None
    return {'min': [float(value) for value in low],
            'max': [float(value) for value in high]}


def _grow(box, values):
    if not len(values):
        return box
    low, high = values.min(axis=0), values.max(axis=0)
    if box is None:
        return [low, high]
    return [np.minimum(box[0], low), np.maximum(box[1], high)]


def _vector(values) -> list[float]:
    return [float(value) for value in values]


# --------------------------------------------------------------------------- #
# The boundary level
# --------------------------------------------------------------------------- #

def _patch_details(mesh, patch, origin, scale: float) -> tuple[dict, float,
                                                               np.ndarray]:
    """One patch's record, its share of the volume and of the first moment."""
    first = patch.start_face - mesh.face_base
    last = first + patch.n_faces
    area = 0.0
    vector = np.zeros(3)
    weighted = np.zeros(3)
    volume = 0.0
    moment = np.zeros(3)
    spread = np.zeros((3, 3))
    box = None
    for low, high in _blocks(first, last):
        block = _Block(mesh.points, mesh.face_vertices, mesh.face_offsets,
                       low, high, origin, volumes=True)
        area += float(block.areas.sum())
        vector += block.area_vectors.sum(axis=0)
        facing = block.areas > 0.0
        spread += np.einsum(
            'ij,ik->jk', block.area_vectors[facing],
            block.area_vectors[facing] / block.areas[facing][:, None])
        weighted += (block.areas[:, None] * block.centres).sum(axis=0)
        volume += float(block.volumes.sum())
        moment += block.moments.sum(axis=0)
        box = _grow(box, block.points)
    record = {'faces': int(patch.n_faces), 'area': area, 'normal': None,
              'axis': None, 'centre': None, 'planar': False,
              'planarDeviation': None, 'boundingBox': None}
    if not patch.n_faces or area <= 0.0:
        return record, volume, moment
    centre = weighted / area
    record['centre'] = _vector(centre + origin)
    record['boundingBox'] = _box(box[0] + origin, box[1] + origin)
    share, directions = np.linalg.eigh(spread)
    if share[-1] >= _AXIS_SHARE * area:
        axis = directions[:, -1]
        if axis[int(np.abs(axis).argmax())] < 0.0:
            axis = -axis
        record['axis'] = _vector(axis)
    length = float(np.linalg.norm(vector))
    if length > _DIRECTION_SHARE * area:
        normal = vector / length
        record['normal'] = _vector(normal)
        if length >= 0.99 * area:
            deviation = 0.0
            for low, high in _blocks(first, last):
                low_at = int(mesh.face_offsets[low])
                used = mesh.face_vertices[low_at:int(mesh.face_offsets[high])]
                distance = np.abs((mesh.points[used] - origin - centre)
                                  @ normal)
                deviation = max(deviation, float(distance.max(initial=0.0)))
            diagonal = float(np.linalg.norm(box[1] - box[0]))
            record['planarDeviation'] = deviation
            record['planar'] = bool(deviation <= max(
                PLANAR_OWN_FRACTION * diagonal,
                PLANAR_PRECISION_FRACTION * scale))
    return record, volume, moment


def _boundary_level(mesh) -> dict:
    points = mesh.points
    if not len(points):
        raise MeshDetailsError('no_boundary', 'The mesh has no boundary.')
    low, high = points.min(axis=0), points.max(axis=0)
    origin = 0.5 * (low + high)
    scale = float(max(np.abs(low).max(), np.abs(high).max()))
    patches = {}
    volume = 0.0
    moment = np.zeros(3)
    for patch in mesh.patches:
        record, share, first_moment = _patch_details(mesh, patch, origin,
                                                     scale)
        patches[patch.name] = record
        volume += share
        moment += first_moment
    return {
        'boundingBox': _box(low, high),
        'volume': volume,
        'centre': _vector(moment / volume + origin) if volume > 0.0 else None,
        'patches': patches,
    }


# --------------------------------------------------------------------------- #
# The cell level
# --------------------------------------------------------------------------- #

def _cell_level(mesh) -> dict:
    cells = mesh.cell_count
    faces = mesh.face_count
    internal = mesh.internal_face_count
    points = mesh.points
    low, high = points.min(axis=0), points.max(axis=0)
    origin = 0.5 * (low + high)
    volumes = np.zeros(cells)
    moments = np.zeros((cells, 3))
    for first, last in _blocks(0, faces):
        block = _Block(points, mesh.face_vertices, mesh.face_offsets, first,
                       last, origin, volumes=True)
        owner = mesh.owner[first:last]
        volumes += np.bincount(owner, weights=block.volumes, minlength=cells)
        for axis in range(3):
            moments[:, axis] += np.bincount(
                owner, weights=block.moments[:, axis], minlength=cells)
        inside = min(last, internal) - first
        if inside > 0:
            neighbour = mesh.neighbour[first:first + inside]
            volumes -= np.bincount(neighbour, weights=block.volumes[:inside],
                                   minlength=cells)
            for axis in range(3):
                moments[:, axis] -= np.bincount(
                    neighbour, weights=block.moments[:inside, axis],
                    minlength=cells)
    positive = volumes > 0.0
    sizes = np.cbrt(volumes[positive])
    cell_size = None
    if sizes.size:
        cell_size = {'smallest': float(sizes.min()),
                     'largest': float(sizes.max()),
                     'typical': float(np.median(sizes))}
    del sizes
    face_sizes = np.diff(mesh.face_offsets)

    cell_zones = {}
    for zone in mesh.cell_zones:
        labels = np.asarray(zone.labels, dtype=np.int64)
        labels = labels[(labels >= 0) & (labels < cells)]
        record = {'cells': int(labels.size), 'volume': 0.0, 'centre': None,
                  'boundingBox': None}
        if labels.size:
            volume = float(volumes[labels].sum())
            record['volume'] = volume
            if volume > 0.0:
                record['centre'] = _vector(
                    moments[labels].sum(axis=0) / volume + origin)
            member = np.zeros(cells, dtype=bool)
            member[labels] = True
            touching = member[mesh.owner]
            touching[:internal] |= member[mesh.neighbour]
            used = np.zeros(len(points), dtype=bool)
            used[mesh.face_vertices[np.repeat(touching, face_sizes)]] = True
            inside = points[used]
            record['boundingBox'] = _box(inside.min(axis=0),
                                         inside.max(axis=0))
        cell_zones[zone.name] = record

    face_zones = {}
    for zone in mesh.face_zones:
        labels = np.asarray(zone.labels, dtype=np.int64)
        labels = labels[(labels >= 0) & (labels < faces)]
        record = {'faces': int(labels.size), 'area': 0.0, 'centre': None,
                  'boundingBox': None}
        area = 0.0
        weighted = np.zeros(3)
        box = None
        for first, last in _blocks(0, int(labels.size)):
            block = _Block(points, mesh.face_vertices, mesh.face_offsets, 0, 0,
                           origin, ids=labels[first:last])
            area += float(block.areas.sum())
            weighted += (block.areas[:, None] * block.centres).sum(axis=0)
            box = _grow(box, block.points)
        record['area'] = area
        if area > 0.0:
            record['centre'] = _vector(weighted / area + origin)
        if box is not None:
            record['boundingBox'] = _box(box[0] + origin, box[1] + origin)
        face_zones[zone.name] = record

    return {
        'cellSize': cell_size,
        'cellsWithoutVolume': int(cells - int(positive.sum())),
        'cellZones': cell_zones,
        'faceZones': face_zones,
    }


# --------------------------------------------------------------------------- #
# Is a surface of the mesh turned about an axis?  (Plan 55, R14)
# --------------------------------------------------------------------------- #

#: A flat face of a round surface is off the true normal by at most half the
#: angle it spans. This much more, in degrees, is still the meshing.
REVOLUTION_SLACK_DEG = 5.0
#: A face whose normal is within 60 degrees of square to the axis is on the
#: side of the surface; the others are its ends.
_SIDE_NORMAL = 0.5


def revolution(points, vertices, offsets, ids, origin, axis) -> dict:
    """How far the faces *ids* are from a surface of revolution about the
    line through *origin* along *axis*.

    * ``offShare``: the share of the area whose normal has a part along the
      turn (tangential) larger than a flat face of a round surface can have.
      A box round the axis has most of its area there.
    * ``offset``: how far the axis of the side faces is from the line, in
      metres, the larger of the two ends (``None`` when the faces go less
      than half way round, or there are no side faces). Where a round
      surface is off centre by ``d`` its radius is ``r + d cos(angle)``, so
      the offset is the first harmonic of the radius.
    * ``radius`` (mean, of the side) and ``maxRadius`` (of every point).
    """
    origin = np.asarray(origin, dtype=float)
    axis = np.asarray(axis, dtype=float)
    axis = axis / np.linalg.norm(axis)
    ids = np.asarray(ids, dtype=np.int64)
    off = total = largest = 0.0
    side = []
    for first, last in _blocks(0, int(ids.size)):
        block = _Block(points, vertices, offsets, 0, 0, origin,
                       ids=ids[first:last])
        areas = block.areas
        good = areas > 0.0
        along = block.centres @ axis
        radial = block.centres - along[:, None] * axis
        radius = np.linalg.norm(radial, axis=1)
        good &= radius > 0.0
        outward = radial / np.where(radius > 0.0, radius, 1.0)[:, None]
        turn = np.cross(axis, outward)
        normal = block.area_vectors / np.where(areas > 0.0, areas,
                                               1.0)[:, None]
        # Half the angle each face spans, seen from the axis.
        sizes = np.diff(np.append(block.starts, len(block.points)))
        own = np.repeat(np.arange(block.count), sizes)
        x = np.einsum('ij,ij->i', block.points, outward[own])
        y = np.einsum('ij,ij->i', block.points, turn[own])
        half = np.maximum.reduceat(np.abs(np.arctan2(y, x)), block.starts)
        allowed = np.sin(np.minimum(
            half + np.radians(REVOLUTION_SLACK_DEG), 0.5 * np.pi))
        tangential = np.abs(np.einsum('ij,ij->i', normal, turn))
        total += float(areas[good].sum())
        off += float(areas[good & (tangential > allowed)].sum())
        away = block.points - (block.points @ axis)[:, None] * axis
        largest = max(largest, float(np.linalg.norm(away, axis=1).max(
            initial=0.0)))
        use = good & (np.abs(normal @ axis) < _SIDE_NORMAL)
        side.append(np.column_stack([outward[use], radius[use], along[use],
                                     areas[use]]))
    side = np.concatenate(side) if side else np.zeros((0, 6))
    record = {'faces': int(ids.size), 'area': total,
              'offShare': off / total if total > 0.0 else None,
              'radius': None, 'maxRadius': largest, 'offset': None}
    if not len(side):
        return record
    weight = side[:, 5]
    radius, along = side[:, 3], side[:, 4]
    mean = float((weight * radius).sum() / weight.sum())
    record['radius'] = mean
    first_axis = side[0, :3]
    second_axis = np.cross(axis, first_axis)
    cosine, sine = side[:, :3] @ first_axis, side[:, :3] @ second_axis
    angles = np.sort(np.arctan2(sine, cosine))
    gap = np.diff(np.append(angles, angles[0] + 2.0 * np.pi)).max()
    if gap > np.pi or len(side) < 8:
        return record
    low, high = float(along.min()), float(along.max())
    reach = 0.5 * (high - low)
    place = ((along - 0.5 * (low + high)) / reach if reach > 1e-9 * mean
             else np.zeros(len(side)))
    terms = [np.ones(len(side)), cosine, sine]
    if reach > 1e-9 * mean:
        terms += [place, place * cosine, place * sine]
    root = np.sqrt(weight)
    found, *_rest = np.linalg.lstsq(np.column_stack(terms) * root[:, None],
                                    radius * root, rcond=1e-9)
    ends = [found[1:3]]
    if len(terms) == 6:
        ends = [found[1:3] + found[4:6], found[1:3] - found[4:6]]
    record['offset'] = max(float(np.linalg.norm(end)) for end in ends)
    return record


def _about(result, about, boundary, mesh) -> None:
    """The :func:`revolution` of each surface *about* asks for."""
    for wanted in about or ():
        ids = None
        if wanted['kind'] == 'patch':
            patch = next((patch for patch in boundary.patches
                          if patch.name == wanted['name']), None)
            if patch is not None and patch.n_faces:
                first = patch.start_face - boundary.face_base
                ids = np.arange(first, first + patch.n_faces)
            source = boundary
        elif mesh is not None:
            zone = next((zone for zone in mesh.face_zones
                         if zone.name == wanted['name']), None)
            if zone is not None:
                ids = np.asarray(zone.labels, dtype=np.int64)
                ids = ids[(ids >= 0) & (ids < mesh.face_count)]
            source = mesh
        if ids is not None and len(ids):
            result['about'][wanted['key']] = revolution(
                source.points, source.face_vertices, source.face_offsets,
                ids, wanted['origin'], wanted['axis'])


def cell_level_bytes(counts) -> int:
    """Peak memory the cell level needs for a mesh with these header counts."""
    factors = CELL_LEVEL_FACTORS
    files = sum(int(value) for value in (counts.file_bytes or {}).values())
    cells = counts.cells if counts.cells is not None else counts.faces // 3
    return int(factors['fixed'] + factors['file'] * files
               + factors['block'] * min(int(counts.faces), BLOCK_FACES)
               + factors['faces'] * counts.faces
               + factors['points'] * counts.points
               + factors['cells'] * cells)


def _free_bytes() -> int:
    from foammesh.support import resource_budget

    return resource_budget.free_ram(resource_budget.quick_snapshot())


def _megabytes(value: int) -> str:
    return f'{value / (1024 * 1024):,.0f} MB'


# --------------------------------------------------------------------------- #
# The measurement
# --------------------------------------------------------------------------- #

def measure(poly_mesh, *, cell_level: str = 'auto',
            free_bytes: int | None = None, about=()) -> dict:
    """The details of the polyMesh folder *poly_mesh*.

    ``cell_level`` is ``'auto'`` (read the whole mesh when its estimated
    memory fits what is free), ``'always'`` or ``'never'``. *free_bytes*
    replaces the measured free memory, for tests.

    *about* lists the surfaces to hold against an axis, each ``{'key',
    'kind': 'patch' | 'faceZone', 'name', 'origin', 'axis'}``; what
    :func:`revolution` found is in ``about`` by key. A face zone needs the
    cell level.

    Never raises for a mesh it cannot read: the result then has
    ``level: 'none'`` and says why in ``notes``, so an export is not lost to
    its own description.
    """
    poly_mesh = Path(poly_mesh)
    result = {'level': 'none', 'counts': None, 'boundingBox': None,
              'volume': None, 'centre': None, 'patches': {},
              'cellSize': None, 'cellZones': {}, 'faceZones': {},
              'about': {}, 'notes': []}
    try:
        counts = read_counts(poly_mesh)
    except (PolyMeshReadError, OSError) as error:
        result['notes'].append(f'The mesh was not measured: {error}')
        return result
    result['counts'] = {'points': int(counts.points),
                        'faces': int(counts.faces),
                        'internalFaces': int(counts.internal_faces),
                        'cells': (int(counts.cells)
                                  if counts.cells is not None else None)}

    whole = False
    if cell_level == 'always':
        whole = True
    elif cell_level == 'auto':
        needed = cell_level_bytes(counts)
        free = _free_bytes() if free_bytes is None else int(free_bytes)
        whole = needed <= free
        if not whole:
            result['notes'].append(
                f'Cell sizes and zone details were not measured: reading '
                f'the whole mesh needs about {_megabytes(needed)} of memory '
                f'and {_megabytes(free)} is free.')
    else:
        result['notes'].append(
            'Cell sizes and zone details were not asked for.')

    try:
        if whole:
            mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
            boundary = _whole_as_boundary(mesh)
        else:
            mesh = None
            boundary = read_poly_mesh_boundary(poly_mesh,
                                               layout_expectation='any')
        result.update(_boundary_level(boundary))
        result['level'] = 'boundary'
        _about(result, about, boundary, mesh)
        if mesh is not None:
            del boundary
            result.update(_cell_level(mesh))
            result['counts']['cells'] = int(mesh.cell_count)
            result['level'] = 'cells'
    except (PolyMeshReadError, MeshDetailsError, MemoryError,
            OSError) as error:
        reason = ('the machine ran out of memory'
                  if isinstance(error, MemoryError) else str(error))
        result['notes'].append(
            ('Cell sizes and zone details were not measured: '
             if result['level'] == 'boundary'
             else 'The mesh was not measured: ') + reason)
    return result


class _WholeBoundary:
    """A full :class:`PolyMesh` seen as the boundary reader's result."""

    def __init__(self, mesh):
        self.points = mesh.points
        self.face_vertices = mesh.face_vertices
        self.face_offsets = mesh.face_offsets
        self.patches = mesh.patches
        self.face_base = 0


def _whole_as_boundary(mesh) -> _WholeBoundary:
    return _WholeBoundary(mesh)
