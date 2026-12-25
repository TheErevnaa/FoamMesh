"""The zones a mesh is split into regions by when zones lie inside a region.

DP-7809. MEASURED on OpenFOAM 13, a duct on a plate with a porous block across
the whole duct: snappyHexMesh gave the duct's own zone only to the air behind
the block, left the air before it in no zone, as it leaves the plate, and the
two touch. Neither the connected piece around a region point nor the mesher's
zone is the region there. So here:

* cells in no zone are one piece only where no face zone lies between them;
* a zone the mesher made of a region's body is that region's;
* a piece with no region point goes with the region the zone beside it lies in.

The mesh may be in several pieces (``processorN``); their cells are joined over
the processor patches, and every piece gets the same list of zones.
"""
from __future__ import annotations

from pathlib import Path
import re

import numpy as np

from foammesh.core.import_export.region_zones import (
    OUTSIDE, RegionZoneError, _cell_at, _cell_centres, _check_overlaps,
    _connected_pieces, _outside_the_mesh, _point_outside_its_zone,
    _point_text)
from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, _read_zones, read_poly_mesh)

_PROCESSOR_PATCH = re.compile(r'procBoundary(\d+)to(\d+)$')


def zone_names_of(poly_meshes) -> list[str] | None:
    """The cell zones the mesh in *poly_meshes* holds, ``None`` when they
    cannot be read here (binary)."""
    names: dict[str, None] = {}
    for poly_mesh in poly_meshes:
        try:
            names.update((zone.name, None)
                         for zone in _read_zones(Path(poly_mesh), 'cellZones'))
        except Exception:  # noqa: BLE001 - asked of OpenFOAM instead
            return None
    return list(names)


class _Graph:
    """The cells of a mesh, whole or in pieces, and the faces between them."""

    def __init__(self, poly_meshes, seeds=(), *, over=()):
        self.starts = [0]
        self.names: list[str] = []
        self.best = [(OUTSIDE + 1, float('inf'), -1) for _seed in seeds]
        zones, first, second, zoned = [], [], [], []
        halves: dict[tuple, tuple] = {}
        for poly_mesh in poly_meshes:
            mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
            start = self.starts[-1]
            self.starts.append(start + mesh.cell_count)
            zones.append(self._zones(mesh, over))
            owner = np.asarray(mesh.owner, dtype=np.int64)
            internal = len(mesh.neighbour)
            in_zone = np.zeros(len(owner), dtype=bool)
            for zone in mesh.face_zones:
                in_zone[np.asarray(zone.labels, dtype=np.int64)] = True
            first.append(owner[:internal] + start)
            second.append(np.asarray(mesh.neighbour, dtype=np.int64) + start)
            zoned.append(in_zone[:internal])
            for patch in mesh.patches:
                sides = _PROCESSOR_PATCH.match(patch.name)
                if sides:
                    faces = slice(patch.start_face, patch.end_face)
                    halves[int(sides[1]), int(sides[2])] = (
                        owner[faces] + start, in_zone[faces])
            if seeds and mesh.cell_count:
                centres = _cell_centres(mesh)
                for index, (_name, point) in enumerate(seeds):
                    cell, away, how = _cell_at(mesh, centres, point)
                    if (how, away) < self.best[index][:2]:
                        self.best[index] = (how, away, cell + start)
        for (one, other), (cells, marked) in halves.items():
            across = halves.get((other, one))
            if one < other and across and len(across[0]) == len(cells):
                first.append(cells)
                second.append(across[0])
                zoned.append(marked | across[1])
        self.zone_of = np.concatenate(zones)
        self.first = np.concatenate(first)
        self.second = np.concatenate(second)
        self.zoned = np.concatenate(zoned)

    def _zones(self, mesh, over) -> np.ndarray:
        """The zone of each cell; one in *over* before the one around it."""
        if not over:
            _check_overlaps(mesh)
        for zone in mesh.cell_zones:
            if zone.name not in self.names:
                self.names.append(zone.name)
        order = sorted(range(len(mesh.cell_zones)),
                       key=lambda index: mesh.cell_zones[index].name in over)
        zone_of = np.full(mesh.cell_count, -1, dtype=np.int64)
        for index in order:
            zone = mesh.cell_zones[index]
            zone_of[np.asarray(zone.labels, dtype=np.int64)] = (
                self.names.index(zone.name))
        return zone_of

    def touching(self, groups, *, faces=None) -> set[tuple[int, int]]:
        """The pairs of *groups* (a number per cell, -1 for none) that share
        a face, both ways round."""
        one, other = groups[self.first], groups[self.second]
        meet = (one >= 0) & (other >= 0) & (one != other)
        if faces is not None:
            meet &= faces
        pairs = np.unique(np.stack([one[meet], other[meet]], axis=1), axis=0)
        return {pair for a, b in pairs.tolist() for pair in ((a, b), (b, a))}


def touched_regions(poly_meshes, inner) -> dict[str, tuple[str, ...]]:
    """``{cell zone: the regions whose cells it touches}`` for *inner*.

    Read from the zones as they stand for the split. A zone that touches only
    other such zones (a rotor in a porous ring) lies where they do.
    """
    inner = [str(zone) for zone in inner]
    try:
        graph = _Graph(poly_meshes, over=inner)
    except PolyMeshReadError:
        return {}
    touches: dict[str, set] = {zone: set() for zone in inner}
    for one, other in graph.touching(graph.zone_of):
        if graph.names[one] in touches:
            touches[graph.names[one]].add(graph.names[other])
    found = {}
    for zone in touches:
        seen, reached = {zone}, touches[zone] - {zone}
        while reached and reached <= set(touches):
            seen |= reached
            reached = set().union(*(touches[name] for name in reached)) - seen
        found[zone] = tuple(sorted(reached - set(touches)))
    return found


def zones_by_region(poly_meshes, seeds, inner, bodies=None) -> list | None:
    """``[{zone: cell labels}]`` for each of *poly_meshes*: the regions, then
    every other zone of the mesh, or a refusal that says why not.

    *seeds* are ``(region, point)``, *inner* is ``{cell zone: the regions it
    may lie in}`` and *bodies* ``{cell zone: region}`` for the zones made of a
    region's own body. ``None`` for a mesh this cannot read (binary).
    """
    seeds = [(str(name), tuple(float(value) for value in point))
             for name, point in seeds]
    regions = [name for name, _point in seeds]
    try:
        graph = _Graph(poly_meshes, seeds)
    except PolyMeshReadError:
        return None
    zone_of, names = graph.zone_of, graph.names
    region_of = np.full(zone_of.size, -1, dtype=np.int64)
    claimed: dict[int, str] = {}
    loose: list[tuple[int, int]] = []
    for index, (name, point) in enumerate(seeds):
        how, away, cell = graph.best[index]
        zone = int(zone_of[cell]) if cell >= 0 else -1
        if (zone >= 0 and how < OUTSIDE
                and name in inner.get(names[zone], ())):
            # The zone lies in this region; its other cells are found below.
            inner = {**inner, names[zone]: (name,)}
            continue
        if how >= OUTSIDE and (zone < 0 or names[zone] != name):
            raise _outside_the_mesh(name, point)
        if zone >= 0:
            if zone in claimed:
                raise RegionZoneError(
                    f'the region points of {claimed[zone]} and {name} both '
                    f'lie in cell zone {names[zone]}, so the export cannot '
                    f'tell which cells belong to which region; nothing was '
                    f'exported')
            claimed[zone] = name
            region_of[zone_of == zone] = index
        elif (name in names and name not in inner
              and (bodies or {}).get(name) != name):
            raise RegionZoneError(_missed(poly_meshes, name, point, away))
        else:
            loose.append((index, cell))
    for zone, name in enumerate(names):
        region = (bodies or {}).get(name)
        if zone not in claimed and name not in inner and region in regions:
            claimed[zone] = region
            region_of[zone_of == zone] = regions.index(region)

    unzoned = zone_of < 0
    free = unzoned[graph.first] & unzoned[graph.second]
    joined = free & ~graph.zoned
    pieces = _connected_pieces(
        zone_of.size, graph.first[joined], graph.second[joined])
    held: dict[int, int] = {}
    for index, cell in loose:
        piece = int(pieces[cell])
        if piece in held:
            raise RegionZoneError(
                f'the region points of {regions[held[piece]]} and '
                f'{regions[index]} lie in the same connected piece of the '
                f'mesh, so the export cannot tell which cells belong to '
                f'which region; nothing was exported')
        held[piece] = index
        region_of[unzoned & (pieces == piece)] = index
    _give_the_rest(graph, region_of, pieces, free, inner, regions)

    missing = np.flatnonzero((region_of < 0) & unzoned)
    if missing.size:
        raise RegionZoneError(
            f'{missing.size} of the mesh\'s {zone_of.size} cells are in no '
            f'cell zone and hold no region point, and the cells around them '
            f'do not tell their region, starting at '
            f'{_centre(poly_meshes, graph.starts, int(missing[0]))}. '
            f'Splitting the mesh into regions needs the region of every '
            f'cell, so nothing was exported; give that part of the domain a '
            f'region point and mesh again')
    others = [zone for zone in range(len(names)) if zone not in claimed]
    return [{**{name: np.flatnonzero(region_of[start:end] == index)
                for index, name in enumerate(regions)},
             **{names[zone]: np.flatnonzero(zone_of[start:end] == zone)
                for zone in others}}
            for start, end in zip(graph.starts, graph.starts[1:])]


def _give_the_rest(graph, region_of, pieces, free, inner, regions) -> None:
    """Give each piece without a region point the region its cells lie in.

    First over a zone inside a region: what is beside the zone is that region
    (the air before and behind a porous block). Then by the one region that is
    behind a face zone, among cells in no zone, and then among all.
    """
    names, count = graph.names, len(graph.names)
    inside = {zone: {regions.index(name) for name in inner[label]
                     if name in regions}
              for zone, label in enumerate(names) if label in inner}
    unzoned = graph.zone_of < 0
    # One number per zone, then one per piece of the cells in no zone.
    groups = np.where(unzoned, pieces + count, graph.zone_of)
    beside: dict[int, set] = {}
    for one, other in graph.touching(groups):
        beside.setdefault(one, set()).add(other)
    near: dict[int, set] = {}
    for one, other in graph.touching(groups, faces=free):
        near.setdefault(one, set()).add(other)
    spots = np.unique(groups, return_index=True)
    region = {int(group): int(region_of[cell])
              for group, cell in zip(*spots) if region_of[cell] >= 0}
    rest = {int(group) for group in spots[0]
            if group >= count and int(group) not in region}

    def lies_in(zone) -> set:
        may = inside[zone]
        if len(may) == 1:
            return may
        found = {region[group] for group in beside.get(zone, ())
                 if group in region} & may
        return found if len(found) == 1 else set()

    def around(group, table) -> set:
        return {region[other] for other in table.get(group, ())
                if other in region}

    ways = (lambda group: set().union(set(), *(
                lies_in(zone) for zone in beside.get(group, ())
                if zone in inside)),
            lambda group: around(group, near),
            lambda group: around(group, beside))
    given = {}
    while rest:
        for way in ways:
            found = {group: next(iter(answer)) for group in rest
                     if len(answer := way(group)) == 1}
            if found:
                break
        else:
            break
        given.update(found)
        region.update(found)
        rest -= set(found)
    if given:
        table = np.full(int(groups.max()) + 1, -1, dtype=np.int64)
        table[list(given)] = list(given.values())
        fill = table[groups] >= 0
        region_of[fill] = table[groups][fill]


def _missed(poly_meshes, name, point, away) -> str:
    """The refusal of a region whose point is beside its own zone."""
    cells, nearest = 0, float('inf')
    for poly_mesh in poly_meshes:
        mesh = read_poly_mesh(Path(poly_mesh), layout_expectation='any')
        for zone in mesh.cell_zones:
            if zone.name == name and len(zone.labels):
                centres = _cell_centres(mesh)[np.asarray(zone.labels)]
                cells += len(centres)
                nearest = min(nearest, float(np.sqrt(np.sum(
                    (centres - np.asarray(point)) ** 2, axis=1)).min()))
    return _point_outside_its_zone(
        name, point, cell_distance=float(away), zone_cells=cells,
        zone_distance=nearest)


def _centre(poly_meshes, starts, cell: int) -> str:
    """Where *cell* lies."""
    index = int(np.searchsorted(starts, cell, side='right')) - 1
    mesh = read_poly_mesh(
        Path(poly_meshes[index]), layout_expectation='any')
    return _point_text(_cell_centres(mesh)[cell - starts[index]])
