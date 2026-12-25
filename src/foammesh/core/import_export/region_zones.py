"""The cell zones ``splitMeshRegions -cellZonesOnly`` needs, from the regions.

DP-538 (MA24-02). MEASURED on S6_two_cubes: two closed cubes 1 m apart, two
Fluid region points, and snappyHexMesh produced exactly what was asked -- one
9,728-cell mesh in two disconnected 4,864-cell pieces -- with no
``cellZones`` file at all. The export then ran ``splitMeshRegions
-cellZonesOnly``, which died on ``Cell 0 ... is not in a cellZone``.

The mesher cannot be asked for those zones in OpenFOAM Foundation 13.
``refinementParameters.C`` reads ``insidePoints`` as a bare ``List<point>``
-- the named ``locationsInMesh`` form is ESI's and is not in
``libsnappyHexMesh.so`` -- so every region snappy keeps is kept unnamed. And
``surfaceZonesInfo.C:66`` reads the zone keys once per *surface*, so when both
cubes are solids of one STL, one surface entry cannot make one zone of each.
The v13 tutorial that splits a snappy mesh (``multiRegion/CHT/heatedDuct``)
leans on exactly that: its unzoned cells are the region it names with
``-defaultRegionName``.

What the export does know is each region's name and the point that seeded it.
Every piece snappy kept holds one of those points, so a cell zone per region is
the connected piece around its point -- the same answer ``regionToCell`` would
give, computed from the mesh files the export is about to hand over, and named
after the region so that the region directories ``splitMeshRegions`` writes
are the ones the rest of the export moves.

Anything that is not that clean case is refused *before* OpenFOAM runs, with
the reason, rather than passed on to fail with a line number.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import numpy as np

from foammesh.core.mesh.zone_names import region_word
from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, read_poly_mesh)
from foammesh.core.quantities import names_text, place_text
from foammesh.support.utils import replace_retrying


class RegionZoneError(RuntimeError):
    """The mesh cannot be split into the authored regions; the text says why."""


#: What the file is called, and what v13 reads it as (``poly_mesh_writer``).
CELL_ZONES = 'cellZones'

#: DP-5751. Where the mesher's own ``cellZones`` waits while the export's
#: completed list is split by; ``restore_cell_zones`` puts it back.
ORIGINAL_CELL_ZONES = CELL_ZONES + '.foammesh-original'

#: DP-7806. Says that the mesh has the split's zones in it now, whether it had
#: zones of its own, and which mesh that was: what puts it right again when
#: the program ends before the split does.
SPLIT_UNDER_WAY = 'foammesh-region-split.json'

#: A file of this module that is still being written.
_PARTIAL = '.foammesh-partial'


def _connected_pieces(cell_count: int, owner, neighbour) -> np.ndarray:
    """A piece id per cell: cells joined through internal faces share one.

    Minimum-label propagation with pointer jumping, in numpy, so a mesh of
    millions of cells needs a handful of passes rather than a Python loop per
    face. After every pass each label is a root (``labels[labels] ==
    labels``), so a face whose two cells still disagree hooks the larger root
    under the smaller and the loop cannot stop until no face disagrees.
    """
    labels = np.arange(cell_count, dtype=np.int64)
    first = np.asarray(owner[:len(neighbour)], dtype=np.int64)
    second = np.asarray(neighbour, dtype=np.int64)
    while True:
        a = labels[first]
        b = labels[second]
        low = np.minimum(a, b)
        hooked = labels.copy()
        np.minimum.at(hooked, a, low)
        np.minimum.at(hooked, b, low)
        while True:
            jumped = hooked[hooked]
            if np.array_equal(jumped, hooked):
                break
            hooked = jumped
        if np.array_equal(hooked, labels):
            break
        labels = hooked
    _roots, pieces = np.unique(labels, return_inverse=True)
    return pieces.astype(np.int64)


def _cell_centres(mesh) -> np.ndarray:
    """The mean of each cell's face centres -- enough to find the nearest."""
    offsets = mesh.face_offsets
    sizes = np.diff(offsets)
    corner = mesh.points[mesh.face_vertices]
    face_centres = np.add.reduceat(corner, offsets[:-1], axis=0) / sizes[:, None]
    cells = mesh.cell_count
    owner = mesh.owner
    neighbour = mesh.neighbour
    totals = np.zeros((cells, 3))
    counts = np.bincount(owner, minlength=cells).astype(float)
    counts += np.bincount(neighbour, minlength=cells)
    for axis in range(3):
        totals[:, axis] = (
            np.bincount(owner, face_centres[:, axis], minlength=cells)
            + np.bincount(neighbour, face_centres[:len(neighbour), axis],
                          minlength=cells))
    return totals / np.maximum(counts, 1.0)[:, None]


#: DP-7740. How many of the nearest cells are asked whether they hold a point.
_NEAR_CELLS = 64

#: How a cell was found for a point (``_cell_at``), best first.
HELD, NEAR, OUTSIDE = 0, 1, 2


def _cell_at(mesh, centres, point) -> tuple[int, float, int]:
    """``(cell, distance, how)``: the cell that holds *point*.

    DP-7740. The nearest centre alone is not the cell a point lies in where
    a coarse cell meets fine ones, so the cells around the point are asked
    first: one holds it when it is behind every one of the cell's faces. A
    point no near cell holds (a ragged surface, a cell with a dent) keeps
    the nearest one. *how* is ``HELD``, ``NEAR``, or ``OUTSIDE`` when the
    point is further from that cell's centre than twice the cell's own
    reach, so that it lies outside the mesh however ragged its surface is.
    """
    point = np.asarray(point, dtype=float)
    distance = np.sqrt(np.sum((centres - point) ** 2, axis=1))
    near = (np.argpartition(distance, _NEAR_CELLS)[:_NEAR_CELLS]
            if distance.size > _NEAR_CELLS else np.arange(distance.size))
    near = near[np.argsort(distance[near], kind='stable')]
    nearest = int(near[0])
    slot = np.full(mesh.cell_count, -1, dtype=np.int64)
    slot[near] = np.arange(near.size)
    holds = np.ones(near.size, dtype=bool)
    reach = 0.0
    for cells, sign in ((np.asarray(mesh.owner), 1.0),
                        (np.asarray(mesh.neighbour), -1.0)):
        for face in np.flatnonzero(slot[cells] >= 0):
            start, end = mesh.face_offsets[face], mesh.face_offsets[face + 1]
            corners = mesh.points[mesh.face_vertices[start:end]]
            middle = corners.mean(axis=0)
            arms = corners - middle
            normal = np.cross(arms, np.roll(arms, -1, axis=0)).sum(axis=0)
            size = float(np.linalg.norm(normal))
            index = int(slot[cells[face]])
            if cells[face] == nearest:
                reach = max(reach, float(np.sqrt(np.sum(
                    (corners - centres[nearest]) ** 2, axis=1)).max()))
            if size > 0.0 and sign * float(
                    (point - middle) @ normal) / size > 1e-9 * (
                        size ** 0.5 + float(np.abs(point).max())):
                holds[index] = False
    held = np.flatnonzero(holds)
    if held.size:
        cell = int(near[held[0]])
        return cell, float(distance[cell]), HELD
    return nearest, float(distance[nearest]), (
        NEAR if distance[nearest] <= 2.0 * reach else OUTSIDE)


def _outside_the_mesh(name, point) -> RegionZoneError:
    """DP-7740. A region point that is nowhere near the mesh names no cells."""
    return RegionZoneError(
        f'the region point of {name} at {_point_text(point)} lies outside '
        f'the mesh, so the export cannot tell which cells are {name}; '
        f'nothing was exported. Put the point inside its region and mesh '
        f'again')


def _where(mesh, cell: int) -> str:
    return _point_text(_cell_centres(mesh)[int(cell)])


def _point_text(point) -> str:
    return place_text(point)


def _point_outside_its_zone(name, point, *, cell_distance, zone_cells,
                            zone_distance) -> str:
    """Why a region's point missed the cell zone carved for it, and the fix.

    DP-6065. MEASURED on run sr9h, snappy CHT tube: every surface was meshed
    at level (0 0), the 10 mm steel wall came out a ragged zone of 1,406
    cells about one cell thick, and the wall's region point fell in an
    unzoned cell beside it. The refusal said only that the region "lies
    outside every cell zone, but a cell zone ... is already called" by its
    name, which told the person nothing they could act on. It now says what
    was measured -- where the point is, how far the nearest cell and the
    nearest cell of the zone are from it, how many cells the zone has -- and
    what to change.
    """
    if zone_cells:
        measured = (
            f'cell zone {name} holds {zone_cells} cells, and the nearest of '
            f'them is {zone_distance:.3g} m from the point, while the cell '
            f'nearest the point ({cell_distance:.3g} m away) belongs to no '
            f'zone')
    else:
        measured = f'cell zone {name} holds no cells'
    return (
        f'The region point of {name} at {_point_text(point)} is not inside '
        f'cell zone {name}, the zone the mesher made for that body: '
        f'{measured}. This usually means the body is only a cell or two '
        f'thick at this mesh size, so its zone is too coarse or too ragged '
        f'to hold the point. Nothing was exported. Refine the surfaces that '
        f'bound {name} (raise their surface refinement level, or choose a '
        f'finer Mesh size) so the body is several cells thick, or move the '
        f'region point of {name} well inside the body, then mesh again.')


def _check_existing(mesh) -> None:
    """Zones the mesher wrote must hold every cell exactly once."""
    cells = mesh.cell_count
    hits = np.zeros(cells, dtype=np.int64)
    for zone in mesh.cell_zones:
        labels = np.asarray(zone.labels, dtype=np.int64)
        labels = labels[(labels >= 0) & (labels < cells)]
        np.add.at(hits, labels, 1)
    unzoned = np.flatnonzero(hits == 0)
    twice = np.flatnonzero(hits > 1)
    names = names_text(zone.name for zone in mesh.cell_zones)
    if unzoned.size:
        raise RegionZoneError(
            f'the mesh has cell zones ({names}) but {unzoned.size} of its '
            f'{cells} cells are in none of them, starting with cell '
            f'{int(unzoned[0])} at {_where(mesh, unzoned[0])}. Splitting the '
            f'mesh into regions by cell zone needs every cell in exactly one '
            f'zone, so nothing was exported; give that part of the domain a '
            f'region point or a cell zone and mesh again')
    if twice.size:
        raise RegionZoneError(
            f'{twice.size} cells are in more than one of the cell zones '
            f'({names}), starting with cell {int(twice[0])} at '
            f'{_where(mesh, twice[0])}. Splitting the mesh into regions by '
            f'cell zone needs every cell in exactly one zone, so nothing was '
            f'exported')


def region_zones(mesh, seeds) -> dict[str, np.ndarray]:
    """``{region name: cell ids}`` for a mesh that carries no cell zones.

    *seeds* is ``[(name, point), ...]`` in Region page order. Refused unless
    the mesh falls into exactly one connected piece per region and each
    region's point lies in a different piece.
    """
    seeds = [(str(name), tuple(float(value) for value in point))
             for name, point in seeds]
    pieces = _connected_pieces(mesh.cell_count, mesh.owner, mesh.neighbour)
    count = int(pieces.max()) + 1 if pieces.size else 0
    names = names_text(name for name, _point in seeds)
    if count != len(seeds):
        raise RegionZoneError(
            f'the mesh carries no cell zones and falls into {count} '
            f'disconnected piece{"" if count == 1 else "s"}, but '
            f'{len(seeds)} regions are defined ({names}). The export names '
            f'each region after the piece around its region point, so it '
            f'needs one piece per region; nothing was exported. Regions that '
            f'touch need a cell zone or an interface to separate them')
    centres = _cell_centres(mesh)
    owners: dict[int, str] = {}
    zones: dict[str, np.ndarray] = {}
    for name, point in seeds:
        nearest, _distance, how = _cell_at(mesh, centres, point)
        if how == OUTSIDE:
            raise _outside_the_mesh(name, point)
        piece = int(pieces[nearest])
        if piece in owners:
            raise RegionZoneError(
                f'the region points of {owners[piece]} and {name} lie in the '
                f'same connected piece of the mesh, so the export cannot tell '
                f'which cells belong to which region; nothing was exported')
        owners[piece] = name
        zones[name] = np.flatnonzero(pieces == piece)
    return zones


def write_cell_zones(poly_mesh: Path, zones: dict[str, np.ndarray], *,
                     file_name: str = CELL_ZONES) -> Path:
    """Write *zones* as the ``cellZoneList`` v13 reads; return the file.

    DP-7806. Written beside its place and put there when it is whole: a write
    that stopped half way was left as the mesh's own zones.
    """
    path = Path(poly_mesh) / file_name
    partial = path.with_name(path.name + _PARTIAL)
    try:
        _write_zone_list(partial, zones, file_name)
        replace_retrying(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return path


def _write_zone_list(path: Path, zones, file_name: str) -> None:
    with path.open('w', encoding='ascii', newline='\n') as stream:
        stream.write(
            'FoamFile\n{\n    format      ascii;\n    class       '
            'cellZoneList;\n    location    "constant/polyMesh";\n'
            '    object      ' + file_name + ';\n}\n'
            '// Generated by FoamMesh from the region points for '
            'splitMeshRegions\n\n')
        stream.write(f'{len(zones)}\n(\n')
        for name, labels in zones.items():
            stream.write(
                f'{name}\n{{\n    type cellZone;\n'
                f'    cellLabels List<label>\n    {len(labels)}\n    (\n')
            stream.write(''.join(f'        {int(label)}\n' for label in labels))
            stream.write('    );\n}\n')
        stream.write(')\n')


def _which_mesh(poly_mesh: Path) -> list:
    """What tells the mesh in the folder from one written after it."""
    try:
        found = (Path(poly_mesh) / 'owner').stat()
    except OSError:
        return []
    return [found.st_size, found.st_mtime_ns]


def set_zones_aside(poly_mesh: Path) -> None:
    """Keep a copy of the mesher's ``cellZones`` for the time of the split.

    DP-7806. ``restore_cell_zones`` puts it back, or :func:`recover_cell_zones`
    when the program ended first. The copy keeps the time the file was
    written, by which the program knows the mesh again.
    """
    poly_mesh = Path(poly_mesh)
    _recover(poly_mesh)
    zones = poly_mesh / CELL_ZONES
    kept = poly_mesh / ORIGINAL_CELL_ZONES
    partial = poly_mesh / (ORIGINAL_CELL_ZONES + _PARTIAL)
    try:
        if zones.is_file():
            shutil.copy2(zones, partial)
            replace_retrying(partial, kept)
        (poly_mesh / SPLIT_UNDER_WAY).write_text(json.dumps({
            'had_zones': kept.is_file(), 'mesh': _which_mesh(poly_mesh)}),
            encoding='utf-8')
    except BaseException:
        partial.unlink(missing_ok=True)
        kept.unlink(missing_ok=True)
        (poly_mesh / SPLIT_UNDER_WAY).unlink(missing_ok=True)
        raise


def zones_for_the_split(poly_mesh: Path, zones) -> Path:
    """Put *zones* in the place of the mesher's, which are kept aside."""
    set_zones_aside(poly_mesh)
    try:
        return write_cell_zones(poly_mesh, zones)
    except BaseException:
        restore_cell_zones(Path(poly_mesh) / CELL_ZONES)
        raise


def _recover(poly_mesh: Path) -> bool:
    """Put right the zones of one mesh whose split never ended."""
    poly_mesh = Path(poly_mesh)
    note = poly_mesh / SPLIT_UNDER_WAY
    left = [poly_mesh / name for name in (
        SPLIT_CELL_ZONES, CELL_ZONES + _PARTIAL, SPLIT_CELL_ZONES + _PARTIAL,
        ORIGINAL_CELL_ZONES + _PARTIAL)]
    if not note.is_file():
        for path in left:
            path.unlink(missing_ok=True)
        return False
    try:
        said = json.loads(note.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        said = {}
    # Another mesh has been made there since: it has its own zones.
    same = said.get('mesh') == _which_mesh(poly_mesh)
    if same and bool(said.get('had_zones')) \
            == (poly_mesh / ORIGINAL_CELL_ZONES).is_file():
        restore_cell_zones(poly_mesh / CELL_ZONES)
    for path in (*left, poly_mesh / ORIGINAL_CELL_ZONES, note):
        path.unlink(missing_ok=True)
    return same


def recover_cell_zones(case_root) -> list[Path]:
    """Give each mesh of the case its own zones back after a split that the
    end of the program cut short (DP-7806). Returns the meshes put right."""
    from foammesh.core.import_export.split_leftovers import mesh_roots

    meshes = (root / 'constant' / 'polyMesh' for root in mesh_roots(case_root))
    return [mesh for mesh in meshes if mesh.is_dir() and _recover(mesh)]


def prepare_region_zones(poly_mesh: Path, seeds) -> Path | None:
    """Make the mesh at *poly_mesh* splittable by cell zone, or say why not.

    Returns the ``cellZones`` file written for the split -- the caller removes
    it afterwards, so the native mesh is left as the mesher wrote it -- or
    ``None`` when the mesher's own zones already cover every cell once, or
    when the mesh is in a form this cannot read (binary): that case is left to
    OpenFOAM, whose refusal the export reports with its cause.
    """
    poly_mesh = Path(poly_mesh)
    _recover(poly_mesh)
    try:
        mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
    except PolyMeshReadError:
        return None
    if mesh.cell_count == 0:
        return None
    if mesh.cell_zones:
        completed = complete_region_zones(mesh, seeds)
        if completed is None:
            return None
    else:
        completed = region_zones(mesh, seeds)
    # The mesher's file is kept aside and put back after the split.
    return zones_for_the_split(poly_mesh, completed)


def restore_cell_zones(path: Path) -> None:
    """Remove a ``cellZones`` written for the split; put the mesher's back."""
    path = Path(path)
    original = path.with_name(ORIGINAL_CELL_ZONES)
    if path.name == CELL_ZONES and original.is_file():
        replace_retrying(original, path)
    else:
        path.unlink(missing_ok=True)
    if path.name == CELL_ZONES:
        path.with_name(SPLIT_UNDER_WAY).unlink(missing_ok=True)


def _zone_of_cell(mesh) -> np.ndarray:
    """The index of the zone each cell is in, ``-1`` for none."""
    owner = np.full(mesh.cell_count, -1, dtype=np.int64)
    for index, zone in enumerate(mesh.cell_zones):
        labels = np.asarray(zone.labels, dtype=np.int64)
        labels = labels[(labels >= 0) & (labels < mesh.cell_count)]
        owner[labels] = index
    return owner


def complete_region_zones(mesh, seeds) -> dict[str, np.ndarray] | None:
    """The mesher's zones completed and named by region, or ``None``.

    DP-5751. MEASURED on the CHT tube (cold core, steel wall, hot annulus)
    after Split interfaces: snappyHexMesh carves the solid as the cell zone
    of the body the interfaces bound (``zone_02_steel_wall_r50to60mm``) --
    the v13 ``heatedDuct`` layout, whose fluid is the unzoned rest -- so the
    export refused it: zones that miss cells. A region whose point lies in a
    zone takes that zone, under the region's name, and each region whose
    point lies outside every zone takes the unzoned piece around it, pieces
    being joined only through faces between unzoned cells. ``None`` when the
    zones already are the regions, each named after its region and covering
    every cell once; anything else this cannot settle is refused, saying why.
    """
    seeds = [(str(name), tuple(float(value) for value in point))
             for name, point in seeds]
    _check_overlaps(mesh)
    zone_of = _zone_of_cell(mesh)
    names = [zone.name for zone in mesh.cell_zones]
    centres = _cell_centres(mesh)
    claimed: dict[int, str] = {}
    loose: list[tuple[str, int]] = []
    for name, point in seeds:
        nearest, _distance, how = _cell_at(mesh, centres, point)
        zone = int(zone_of[nearest])
        # A zone the mesher named after the region is the region's, wherever
        # its point is.
        if how == OUTSIDE and (zone < 0 or names[zone] != name):
            raise _outside_the_mesh(name, point)
        if zone < 0:
            loose.append((name, nearest))
        elif zone in claimed:
            raise RegionZoneError(
                f'the region points of {claimed[zone]} and {name} both lie in '
                f'cell zone {names[zone]}, so the export cannot tell which '
                f'cells belong to which region; nothing was exported')
        else:
            claimed[zone] = name
    if not loose and all(names[zone] == name
                         for zone, name in claimed.items()):
        _check_existing(mesh)
        return None
    zones: dict[str, np.ndarray] = {}
    for index, zone in enumerate(mesh.cell_zones):
        zones[claimed.get(index, zone.name)] = np.flatnonzero(zone_of == index)
    if loose:
        unzoned = zone_of < 0
        internal = len(mesh.neighbour)
        first = np.asarray(mesh.owner[:internal], dtype=np.int64)
        second = np.asarray(mesh.neighbour, dtype=np.int64)
        joined = unzoned[first] & unzoned[second]
        pieces = _connected_pieces(
            mesh.cell_count, first[joined], second[joined])
        owners: dict[int, str] = {}
        for name, cell in loose:
            piece = int(pieces[cell])
            if piece in owners:
                raise RegionZoneError(
                    f'the region points of {owners[piece]} and {name} lie in '
                    f'the same connected piece of the mesh, so the export '
                    f'cannot tell which cells belong to which region; '
                    f'nothing was exported')
            if name in zones:
                point = dict(seeds)[name]
                distances = np.sqrt(np.sum(
                    (centres - np.asarray(point)) ** 2, axis=1))
                own = zones[name]
                raise RegionZoneError(_point_outside_its_zone(
                    name, point, cell_distance=float(distances[cell]),
                    zone_cells=int(own.size),
                    zone_distance=(float(distances[own].min())
                                   if own.size else 0.0)))
            owners[piece] = name
            zones[name] = np.flatnonzero(unzoned & (pieces == piece))
    covered = np.zeros(mesh.cell_count, dtype=bool)
    for labels in zones.values():
        covered[labels] = True
    missing = np.flatnonzero(~covered)
    if missing.size:
        raise RegionZoneError(
            f'{missing.size} of the mesh\'s {mesh.cell_count} cells are in no '
            f'cell zone and hold no region point, starting with cell '
            f'{int(missing[0])} at {_where(mesh, missing[0])}. Splitting the '
            f'mesh into regions by cell zone needs every cell in exactly one '
            f'zone, so nothing was exported; give that part of the domain a '
            f'region point and mesh again')
    return zones


_HASH_SUFFIX = re.compile(r"_[0-9a-f]{8}$")


def _typed_name(zone: str, wanted) -> str:
    """The typed region a zone belongs to, or the zone's own name."""
    if zone in wanted:
        return zone
    # DP-7743. The mesher publishes a name that is no word as the word of it.
    words = {region_word(name): name for name in wanted}
    for held in (zone, _HASH_SUFFIX.sub("", zone)):
        if held in wanted:
            return held
        if held in words:
            return words[held]
    return zone


def require_solid_zones(poly_mesh: Path, names, *, inner=()) -> None:
    """DP-6058. Refuse a Gmsh mesh whose cell zones are not its solids.

    DP-6678. *inner* names the cell zones that lie inside a region (a
    rotating or a porous body): they are no region and are not refused;
    the split counts their cells with the region around them
    (:func:`nest_zones`).

    A Gmsh region is a typed solid and its cell zone is the mesher's,
    published under the region's name, so there is nothing to make: the
    zones must be exactly the regions, each cell in one. A mesh this cannot
    read (binary) is left to ``splitMeshRegions``, whose refusal the export
    reports with its cause.
    """
    try:
        mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
    except PolyMeshReadError:
        return
    if mesh.cell_count == 0:
        return
    wanted = [str(name) for name in names]
    # Live finding D9: Gmsh keeps surface and volume names in one namespace,
    # so a region sharing its name with a patch publishes as ``name_<8 hex>``.
    # That zone still is the typed region; it is matched by the name it was
    # given, not refused as an unknown zone.
    inner = [str(name) for name in inner]
    zones = [_typed_name(zone.name, [*wanted, *inner])
             for zone in mesh.cell_zones]
    missing = [name for name in wanted if name not in zones]
    extra = [name for name in zones if name not in wanted + inner]
    if missing or extra:
        said = []
        if missing:
            said.append('no cell zone for ' + names_text(missing))
        if extra:
            said.append('cell zones ' + names_text(extra)
                        + ' that are no typed region')
        raise RegionZoneError(
            f'the regions are the typed solids ({names_text(wanted)}), but the '
            f'mesh has {" and ".join(said)}. Each solid the mesh holds must '
            f'be typed fluid or solid, or excluded, before it is meshed; '
            f'type them on "How many regions?" and mesh again')
    _check_existing(mesh)


def name_solid_zones(poly_mesh: Path, names, *, inner=()) -> Path | None:
    """DP-6717. Name the mesh's region zones as the regions, for the split.

    Live finding D9 / DP-419: a Gmsh region that shares its name with a
    patch publishes its cell zone as ``<name>_<8 hex>``. ``require_solid_zones``
    accepts that zone as the region, but ``splitMeshRegions -cellZonesOnly``
    names each region mesh, and each interface patch between two, after the
    zone -- MEASURED on ``foammesh_export_live/gmsh_cht`` (zones
    ``E_tank_box_c09af165`` and ``E_rotor_zone_c1d70d5b``, regions
    ``E_tank_box`` and ``E_rotor_zone``): the split wrote
    ``constant/E_tank_box_c09af165/polyMesh`` and the export, looking for
    ``constant/E_tank_box``, refused with "splitMeshRegions produced no
    region meshes".

    When a zone holds a region under such a name, the mesher's ``cellZones``
    is kept aside and one with the regions' names is written for the split;
    the caller puts the mesher's back afterwards (``restore_cell_zones``).
    Zones inside a region (*inner*) keep their names. Returns the file
    written, or ``None`` when every zone already has its region's name or
    the mesh cannot be read here (binary).
    """
    poly_mesh = Path(poly_mesh)
    _recover(poly_mesh)
    try:
        mesh = read_poly_mesh(poly_mesh, layout_expectation='any')
    except PolyMeshReadError:
        return None
    wanted = [str(name) for name in names]
    inner = {str(name) for name in inner}
    renamed = {}
    for zone in mesh.cell_zones:
        if zone.name in inner or zone.name in wanted:
            continue
        typed = _typed_name(zone.name, wanted)
        if typed != zone.name:
            renamed[zone.name] = typed
    if not renamed or not (poly_mesh / CELL_ZONES).is_file():
        return None
    if any(typed in {zone.name for zone in mesh.cell_zones}
           for typed in renamed.values()):
        # Both ``name`` and ``name_<hex>``: not one region's zone renamed.
        return None
    zones = {renamed.get(zone.name, zone.name):
             np.asarray(zone.labels, dtype=np.int64)
             for zone in mesh.cell_zones}
    return zones_for_the_split(poly_mesh, zones)


#: DP-5751. The cell set of every cell outside the mesher's zones, which
#: ``regionToCell`` is held inside when a decomposed mesh is completed.
UNZONED_SET = 'foammesh_unzoned'


def decomposed_region_plan(poly_meshes, seeds):
    """What ``topoSet`` must do to a decomposed mesh, or ``None``.

    DP-5749/DP-5751. The processor meshes are read only to answer, for each
    region point, which zone -- or none -- the cell nearest it lies in; the
    zones themselves are made by OpenFOAM, whose ``regionToCell`` walks
    across processors. Returns ``(zone_names, claimed, loose)``: the mesher's
    zones, ``{zone: region}`` for each zone holding a region point, and the
    ``(region, point)`` of every point outside all zones. ``None`` when the
    zones already are the regions, or the mesh cannot be read here (binary);
    OpenFOAM's split then says whether they fall short.
    """
    seeds = [(str(name), tuple(float(value) for value in point))
             for name, point in seeds]
    best: dict[str, tuple[int, float, str | None]] = {
        name: (OUTSIDE + 1, float('inf'), None) for name, _point in seeds}
    zone_names: list[str] = []
    # DP-6065: per region, the cells of the zone named after it and the
    # nearest of them, for the refusal when its point misses that zone.
    own_cells = {name: 0 for name, _point in seeds}
    own_nearest = {name: float('inf') for name, _point in seeds}
    cells = unzoned = 0
    first = ''
    for poly_mesh in poly_meshes:
        try:
            mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
        except PolyMeshReadError:
            return None
        if mesh.cell_count == 0:
            continue
        for zone in mesh.cell_zones:
            if zone.name not in zone_names:
                zone_names.append(zone.name)
        zone_of = _zone_of_cell(mesh)
        centres = _cell_centres(mesh)
        free = np.flatnonzero(zone_of < 0)
        if free.size and not unzoned:
            first = _point_text(centres[free[0]])
        cells, unzoned = cells + mesh.cell_count, unzoned + free.size
        for name, point in seeds:
            distance = np.sum((centres - np.asarray(point)) ** 2, axis=1)
            nearest, away, how = _cell_at(mesh, centres, point)
            if (how, away) < best[name][:2]:
                index = int(zone_of[nearest])
                best[name] = (how, away,
                              mesh.cell_zones[index].name if index >= 0 else '')
            for index, zone in enumerate(mesh.cell_zones):
                if zone.name != name:
                    continue
                inside = np.flatnonzero(zone_of == index)
                own_cells[name] += int(inside.size)
                if inside.size:
                    own_nearest[name] = min(own_nearest[name],
                                            float(distance[inside].min()))
    claimed: dict[str, str] = {}
    loose: list[tuple[str, tuple]] = []
    for name, point in seeds:
        how, _away, zone = best[name]
        if zone is None:
            return None
        if how == OUTSIDE and zone != name:
            raise _outside_the_mesh(name, point)
        if not zone:
            loose.append((name, point))
        elif zone in claimed:
            raise RegionZoneError(
                f'the region points of {claimed[zone]} and {name} both lie in '
                f'cell zone {zone}, so the export cannot tell which cells '
                f'belong to which region; nothing was exported')
        else:
            claimed[zone] = name
    if unzoned and not loose:
        # DP-8998. No region takes them, and the split stopped at the first.
        raise RegionZoneError(
            f'{unzoned} of the mesh\'s {cells} cells are in no cell zone and '
            f'hold no region point, one of them at {first}. Splitting the '
            f'mesh into regions needs the region of every cell, so nothing '
            f'was exported; give that part of the domain a region point and '
            f'mesh again')
    if not loose and all(zone == name for zone, name in claimed.items()):
        return None
    for name, point in loose:
        if name in zone_names:
            raise RegionZoneError(_point_outside_its_zone(
                name, point, cell_distance=best[name][1],
                zone_cells=own_cells[name],
                zone_distance=(float(np.sqrt(own_nearest[name]))
                               if own_cells[name] else 0.0)))
    return zone_names, claimed, loose


def region_zones_dict(zone_names, claimed, loose) -> str:
    """The ``topoSet`` dictionary that carries out ``decomposed_region_plan``."""
    actions = []
    if loose and zone_names:
        for number, zone in enumerate(zone_names):
            verb = 'new' if number == 0 else 'add'
            actions.append(
                f'    {{ name {UNZONED_SET}; type cellSet; action {verb}; '
                f'source zoneToCell; zone {zone}; }}\n')
        actions.append(
            f'    {{ name {UNZONED_SET}; type cellSet; action invert; }}\n')
    held = f' set {UNZONED_SET};' if zone_names else ''
    for name, point in loose:
        # DP-7740. Every digit: a moved mesh can lie far from the origin.
        where = ' '.join(f'{float(value):.17g}' for value in point)
        actions.append(
            f'    {{ name {name}; type cellSet; action new; '
            f'source regionToCell;{held} insidePoints (({where})); '
            f'nErode 0; }}\n'
            f'    {{ name {name}; type cellZoneSet; action new; '
            f'source setToCellZone; set {name}; }}\n')
    for zone, name in claimed.items():
        if zone == name:
            continue
        actions.append(
            f'    {{ name {name}; type cellSet; action new; '
            f'source zoneToCell; zone {zone}; }}\n'
            f'    {{ name {zone}; type cellZoneSet; action remove; }}\n'
            f'    {{ name {name}; type cellZoneSet; action new; '
            f'source setToCellZone; set {name}; }}\n')
    return ('FoamFile\n{\n    format      ascii;\n    class       '
            'dictionary;\n    object      topoSetDict;\n}\n'
            '// Generated by FoamMesh from the region points for '
            'splitMeshRegions\n\nactions\n(\n' + ''.join(actions) + ');\n')


def _check_overlaps(mesh) -> None:
    """Refuse cells the mesher put in two zones, as ``_check_existing`` does."""
    hits = np.zeros(mesh.cell_count, dtype=np.int64)
    for zone in mesh.cell_zones:
        labels = np.asarray(zone.labels, dtype=np.int64)
        labels = labels[(labels >= 0) & (labels < mesh.cell_count)]
        np.add.at(hits, labels, 1)
    if (hits > 1).any():
        _check_existing(mesh)


# --------------------------------------------------------------------------- #
# A cell zone inside a region (DP-6678)
# --------------------------------------------------------------------------- #

#: The file the region split reads its zones from when a cell zone lies
#: inside a region (``splitMeshRegions -cellZonesFileOnly``). The mesh keeps
#: the mesher's own ``cellZones`` meanwhile, so OpenFOAM itself carries the
#: inner zone, and the face zone around it, into the region it is in.
SPLIT_CELL_ZONES = 'foammeshRegionZones'


def _zone_named(name: str, zones: list[str]) -> str | None:
    """The mesh's zone for *name*: its own name, or the name Gmsh gave it."""
    if name in zones:
        return name
    return next((zone for zone in zones
                 if _HASH_SUFFIX.sub('', zone) == name), None)


def nest_zones(poly_mesh: Path, nested: dict[str, str]) -> Path:
    """Write the zones to split by, each inner zone counted with its region.

    *nested* maps a cell zone to the region around it. ``cellZones`` is read
    as it stands for the split -- the regions, and every other zone the
    mesher made -- and written beside itself as ``SPLIT_CELL_ZONES`` with
    each inner zone's cells added to its region's zone, the regions named as
    the export names them. ``cellZones`` itself is not touched. A piece of a
    decomposed mesh is one mesh here: the zones keep their order, and one
    that holds no cell in this piece is written empty.
    """
    from foammesh.core.mesh.poly_mesh_boundary import _read_zones, _resolve

    poly_mesh = Path(poly_mesh)
    try:
        # DP-8353. Only the zones: the points and faces are not used here.
        mesh_zones = _read_zones(
            _resolve(poly_mesh, layout_expectation='any'), CELL_ZONES)
    except PolyMeshReadError as error:
        raise RegionZoneError(
            'the mesh holds a cell zone inside a region ('
            + names_text(sorted(nested)) + '), and its cell zones could not '
            f'be read to keep that zone in its region ({error}); nothing '
            'was exported') from error
    names = [zone.name for zone in mesh_zones]
    held = names_text(names) or 'none'
    inner: dict[str, str] = {}
    for zone, region in nested.items():
        found = _zone_named(str(zone), names)
        parent = _zone_named(str(region), names)
        if found is None or parent is None or found == parent:
            missing = zone if found is None else region
            raise RegionZoneError(
                f'the cell zone {zone} lies inside the region {region}, but '
                f'the mesh holds no cell zone {missing} to split by (its '
                f'cell zones: {held}); nothing was exported. Mesh the case '
                'again with the body typed Cell zone and its region around '
                'it')
        inner[found] = parent
    # The zones that stay, in the mesh's order, under the names to split by.
    parents = {parent: str(region) for region in nested.values()
               if (parent := _zone_named(str(region), names)) is not None}
    parts = {zone.name: [np.asarray(zone.labels, dtype=np.int64)]
             for zone in mesh_zones if zone.name not in inner}
    for zone in mesh_zones:
        if zone.name in inner:
            parts[inner[zone.name]].append(
                np.asarray(zone.labels, dtype=np.int64))
    zones = {parents.get(name, name): np.unique(np.concatenate(found))
             for name, found in parts.items()}
    return write_cell_zones(poly_mesh, zones, file_name=SPLIT_CELL_ZONES)


def keep_cell_zones(poly_mesh: Path, keep) -> list[str]:
    """Leave the region mesh at *poly_mesh* only the cell zones in *keep*.

    DP-6678. A split that read its zones from ``SPLIT_CELL_ZONES`` carries
    every zone of the mesh it cut into every region: the zone of a body
    inside this region, and the regions' own zones, whole or empty. A
    region needs no zone that is the whole of itself (DP-563), so only the
    zones named here stay, and the file is removed when none does. Returns
    the zones kept; a file this cannot read is left as it is.
    """
    from foammesh.core.mesh.poly_mesh_boundary import _read_zones

    poly_mesh = Path(poly_mesh)
    keep = [str(name) for name in keep]
    try:
        zones = _read_zones(poly_mesh, CELL_ZONES)
    except Exception:  # noqa: BLE001 - binary: OpenFOAM's own file stands
        return keep
    names = [zone.name for zone in zones]
    wanted = {_zone_named(name, names) for name in keep}
    kept = {zone.name: np.asarray(zone.labels, dtype=np.int64)
            for zone in zones if zone.name in wanted and len(zone.labels)}
    if len(kept) == len(zones):
        return list(kept)
    for stale in (CELL_ZONES, CELL_ZONES + '.gz'):
        (poly_mesh / stale).unlink(missing_ok=True)
    if kept:
        write_cell_zones(poly_mesh, kept)
    return list(kept)
