#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Where two bodies meet, cut away from the skin they are wrapped in.

DP-421 and DP-422. A conformal assembly arrives as one closed surface per
body, and each body's surface is two different things at once: the part of it
the body shares with its neighbour, which is an *interface*, and the part it
shares with nothing, which is the model's own outer *wall*. snappyHexMesh
cannot be told that. ``refinementSurfaces.C:143-204`` reads exactly four keys
inside a ``regions`` sub-dictionary -- ``level``, ``gapLevelIncrement``,
``perpendicularAngle``, ``patchInfo`` -- and ``surfaceZonesInfo.C:66`` calls
the zone keys "Global zone names per surface", so one surface entry cannot be
a cell zone on part of itself and a patch on the rest.

v13's own answer is to split the geometry instead, and
``multiRegion/CHT/heatedDuct`` writes it out: ``heatedDuct.stl`` is the
assembly's outer skin and carries no zone keys at all, while
``fluidToMetal.stl`` and ``metalToHeater.stl`` are the interfaces, one
surface each, each carrying ``faceZone``/``cellZone``/``mode insidePoint``.
This module performs that split on the triangulation the user imported, so
the writer has the three surfaces v13 wants instead of the two the fixture
holds.

The reading is the same one :mod:`shell_topology` uses for DP-456: a triangle
of an interface is drawn twice, once by each body, from the *same welded
nodes*, the two copies differing only in the direction they are walked. Two
bodies sharing a face is therefore the one case where a node triple carries
triangles from two different shells, and that is what is measured here --
geometry, not tolerance. Nothing is moved, nothing is re-welded, and a body
that touches nothing comes back whole.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from pathlib import Path

from foammesh.core.quantities import count_text

from .domain_topology import _classifier, read_tessellation
from .importers.stl_importer import _SOLID_LINE

#: Version of the record :func:`split_assembly` writes.
SCHEMA_VERSION = 1

#: Joins two shell names into the name their interface takes. Snake case,
#: because every other name this product writes into a dictionary is, and an
#: OpenFOAM zone name is a word either way.
INTERFACE_JOIN = '_to_'


class InterfaceSplitError(ValueError):
    """The assembly cannot be split, and the message says which shell."""


def bodies_by_file(geometry: Mapping) -> dict:
    """``{geometry id: [{'volume', 'name', 'patches'}]}`` of a project tree.

    DP-7693. A body is a volume of the tree with its surfaces: one file can
    hold several, and two of them that touch share a wall as two files do.
    The rows of a read-only view are mappings and no dicts.
    """
    found: dict = {}
    for row in (geometry or {}).values():
        if not isinstance(row, Mapping) or str(row.get('gType')) != 'surface':
            continue
        key = str(row.get('volume') or '')
        volume = (geometry or {}).get(key)
        if row.get('geometryId') and isinstance(volume, Mapping):
            body = found.setdefault(str(row['geometryId']), {}).setdefault(
                key, {'volume': key, 'name': str(volume.get('name') or ''),
                      'patches': []})
            body['patches'].append(str(row.get('patchUuid') or ''))
    return {name: list(bodies.values()) for name, bodies in found.items()}


def interface_name(first: str, second: str) -> str:
    """The name the interface between two shells takes.

    Sorted, so the same pair of bodies yields the same name whichever order
    the import happened to hand them over in -- a zone name that depends on
    file order is a zone name that changes under a re-import.
    """
    low, high = sorted((str(first), str(second)))
    return f'{low}{INTERFACE_JOIN}{high}'


def _unordered(triple) -> tuple:
    return tuple(sorted(int(node) for node in triple))


def shared_triangles(owned: dict) -> dict:
    """``{(shell, shell): {node triple: [triangle per shell]}}``.

    *owned* is :func:`shell_topology.build_shells`'s second return value,
    ``{shell name: [triangles]}``. A triple carried by two different shells is
    a face those two bodies share; a triple carried twice by one shell is not
    an interface at all but a body folded onto itself, and is left alone here
    so that the readiness check still gets to refuse it in its own words.
    """
    holders: dict = {}
    for name, triangles in (owned or {}).items():
        for triangle in triangles:
            holders.setdefault(_unordered(triangle), {})[name] = triangle
    pairs: dict = {}
    for key, by_shell in holders.items():
        if len(by_shell) < 2:
            continue
        names = sorted(by_shell)
        for index, first in enumerate(names):
            for second in names[index + 1:]:
                pairs.setdefault((first, second), {})[key] = (
                    by_shell[first], by_shell[second])
    return pairs


def split_owned(owned: dict, leave=None) -> tuple:
    """``(externals, interfaces)`` for an assembly's shells.

    *externals* is ``{shell: [triangles]}`` with every shared face removed,
    and *interfaces* is ``{interface name: {'between': (a, b),
    'triangles': [...]}}`` holding one copy of each shared face -- the copy
    the alphabetically first body drew, so the winding that survives is a
    body's own and not an arbitrary one. A pair in *leave* is not cut.
    """
    pairs = {pair: faces for pair, faces in shared_triangles(owned).items()
             if pair not in (leave or ())}
    removed: dict = {}
    interfaces: dict = {}
    for (first, second), faces in sorted(pairs.items()):
        name = interface_name(first, second)
        interfaces[name] = {
            'between': (first, second),
            'triangles': [faces[key][0] for key in sorted(faces)],
        }
        for key in faces:
            removed.setdefault(first, set()).add(key)
            removed.setdefault(second, set()).add(key)
    externals = {}
    for name, triangles in (owned or {}).items():
        gone = removed.get(name, ())
        externals[name] = [triangle for triangle in triangles
                           if _unordered(triangle) not in gone]
    return externals, interfaces


# --------------------------------------------------------------------------- #
# A point strictly inside a shell, which is what ``mode insidePoint`` wants
# --------------------------------------------------------------------------- #

def _normal(triangle, coordinates):
    a, b, c = (coordinates[node] for node in triangle)
    u = tuple(b[axis] - a[axis] for axis in range(3))
    v = tuple(c[axis] - a[axis] for axis in range(3))
    normal = (u[1] * v[2] - u[2] * v[1],
              u[2] * v[0] - u[0] * v[2],
              u[0] * v[1] - u[1] * v[0])
    length = math.sqrt(sum(value * value for value in normal))
    if length <= 0.0:
        return (0.0, 0.0, 0.0), 0.0
    return tuple(value / length for value in normal), length / 2.0


#: Ray directions the parity test walks, in order. None of them is axis
#: aligned and no two are parallel, because the one way a parity count goes
#: wrong is a ray that grazes an edge or a vertex -- and a box's centre lies
#: on the diagonal its two front triangles share, which an axis-aligned ray
#: hits twice and reads as outside.
_RAYS = (
    (0.5628, 0.6390, 0.5245),
    (-0.7311, 0.4409, 0.5203),
    (0.3313, -0.5621, 0.7584),
)


def _cast(point, direction, triangles, coordinates):
    """``(crossings, grazed)`` for one ray, by Moller-Trumbore.

    *grazed* is set when a hit lands within a whisker of an edge or of the
    origin, which is when the count cannot be trusted; the caller then tries
    another direction rather than returning a number it knows is arbitrary.
    """
    count, grazed = 0, False
    for triangle in triangles:
        a, b, c = (coordinates[node] for node in triangle)
        edge1 = tuple(b[axis] - a[axis] for axis in range(3))
        edge2 = tuple(c[axis] - a[axis] for axis in range(3))
        pvec = (direction[1] * edge2[2] - direction[2] * edge2[1],
                direction[2] * edge2[0] - direction[0] * edge2[2],
                direction[0] * edge2[1] - direction[1] * edge2[0])
        det = sum(edge1[axis] * pvec[axis] for axis in range(3))
        if abs(det) < 1e-18:
            continue
        inv = 1.0 / det
        tvec = tuple(point[axis] - a[axis] for axis in range(3))
        u = inv * sum(tvec[axis] * pvec[axis] for axis in range(3))
        qvec = (tvec[1] * edge1[2] - tvec[2] * edge1[1],
                tvec[2] * edge1[0] - tvec[0] * edge1[2],
                tvec[0] * edge1[1] - tvec[1] * edge1[0])
        v = inv * sum(direction[axis] * qvec[axis] for axis in range(3))
        w = 1.0 - u - v
        if u < -1e-9 or v < -1e-9 or w < -1e-9:
            continue
        distance = inv * sum(edge2[axis] * qvec[axis] for axis in range(3))
        if distance <= 1e-12:
            continue
        if min(u, v, w) < 1e-7:
            grazed = True
        count += 1
    return count, grazed


def _crossings(point, triangles, coordinates) -> int:
    """How many faces a ray from *point* passes through. Odd means inside."""
    count = 0
    for direction in _RAYS:
        count, grazed = _cast(point, direction, triangles, coordinates)
        if not grazed:
            return count
    return count


def inside(point, triangles, coordinates) -> bool:
    """Is *point* inside the closed surface *triangles* bounds?"""
    return _crossings(point, triangles, coordinates) % 2 == 1


def interior_point(triangles, coordinates, *, volume=None):
    """A point strictly inside a closed shell, or ``None``.

    ``mode insidePoint`` names the side of an interface the cell zone is on
    (``surfaceZonesInfo.C:70-82``), so this has to be a point the *region*
    holds and not merely one near it. The bounding-box centre answers for a
    convex body and is tried first because it is the point a reader would
    expect to see written down; anything else steps inward from a face, by a
    quarter of that face's own size so the step scales with the model.

    *volume* is the shell's signed volume, whose sign says which way the
    normals point; without it both directions are tried, which costs a second
    parity test and never guesses.
    """
    triangles = list(triangles)
    if not triangles:
        return None
    candidates = []
    box_low = [min(coordinates[node][axis]
                   for triangle in triangles for node in triangle)
               for axis in range(3)]
    box_high = [max(coordinates[node][axis]
                    for triangle in triangles for node in triangle)
                for axis in range(3)]
    candidates.append(tuple((box_low[axis] + box_high[axis]) / 2.0
                            for axis in range(3)))
    signs = (-1.0, 1.0) if volume is None else (
        (-1.0,) if float(volume) >= 0.0 else (1.0,))
    # Largest faces first: the step inward from a big face is the one least
    # likely to land back outside through a neighbouring wall.
    ranked = sorted(triangles,
                    key=lambda item: -_normal(item, coordinates)[1])
    # DP-7692. A smaller step finds the inside of a wall thinner than its
    # faces are wide, as a jacket's is.
    for share in (0.25, 0.02, 0.002):
        for triangle in ranked[:64]:
            normal, area = _normal(triangle, coordinates)
            if area <= 0.0:
                continue
            centre = tuple(
                sum(coordinates[node][axis] for node in triangle) / 3.0
                for axis in range(3))
            step = share * math.sqrt(area)
            for sign in signs:
                candidates.append(tuple(
                    centre[axis] + sign * step * normal[axis]
                    for axis in range(3)))
    for candidate in candidates:
        if inside(candidate, triangles, coordinates):
            return candidate
    # DP-8958. A wall far thinner than that: halfway to its other side.
    from foammesh.core.geometry.clear_point import inside_point, wall_of
    found = inside_point(wall_of(triangles, coordinates)[0])
    if found is not None and inside(found[0], triangles, coordinates):
        return found[0]
    return None


# --------------------------------------------------------------------------- #
# Writing the pieces back out
# --------------------------------------------------------------------------- #

def _vertex_line(coordinates) -> str:
    from .exact_points import digits
    if isinstance(coordinates, dict):
        coordinates = list(coordinates.values())
    return '      vertex ' + ' '.join([digits(coordinates)] * 3)  # DP-9467


def write_stl(path, name, triangles, coordinates) -> str:
    """One ASCII STL holding one named solid, with computed facet normals.

    ASCII on purpose: these files are generated, small beside the import they
    came from, and a reader who wants to know what the split produced can open
    one. The solid name is the name the dictionary will use, so the file and
    the ``refinementSurfaces`` entry cannot drift apart.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'solid {name}']
    vertex = _vertex_line(coordinates)
    for triangle in triangles:
        normal, _area = _normal(triangle, coordinates)
        lines.append('  facet normal {0:.9g} {1:.9g} {2:.9g}'.format(*normal))
        lines.append('    outer loop')
        for node in triangle:
            lines.append(vertex % tuple(coordinates[node]))
        lines.append('    endloop')
        lines.append('  endfacet')
    lines.append(f'endsolid {name}')
    path.write_text('\n'.join(lines) + '\n', encoding='ascii')
    return str(path)


def write_solids_stl(path, solids, coordinates) -> str:
    """One ASCII STL holding several named solids, in the order given.

    *solids* is ``[(name, triangles)]``. DP-6060: a body imported as several
    named solids keeps them through the cut, so each block is written under
    the name it arrived with and the file reads back as the same surfaces.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    vertex = _vertex_line(coordinates)
    for name, triangles in solids:
        lines.append(f'solid {name}')
        for triangle in triangles:
            normal, _area = _normal(triangle, coordinates)
            lines.append('  facet normal {0:.9g} {1:.9g} {2:.9g}'.format(*normal))
            lines.append('    outer loop')
            for node in triangle:
                lines.append(vertex % tuple(coordinates[node]))
            lines.append('    endloop')
            lines.append('  endfacet')
        lines.append(f'endsolid {name}')
    path.write_text('\n'.join(lines) + '\n', encoding='ascii')
    return str(path)


def _weld_key(point) -> tuple:
    # The key ``domain_topology._Welder`` welds on, so a triangle read here
    # and the same triangle read by the classifier land on the same corners.
    return tuple(round(float(value), 9) + 0.0 for value in point)


def source_solids(path) -> list:
    """``[(name, {corner triple})]`` for the named solids of an ASCII STL.

    Empty for a file with fewer than two solids, or one that is not ASCII
    STL: there is then nothing to keep apart and the body is one surface.
    A nameless block is ``solid_<index>`` and a repeated name is suffixed,
    as :func:`stl_importer.solid_names` reads them, so the names here are
    the names the import gave the surfaces.
    """
    path = Path(path)
    if path.suffix.lower() != '.stl':
        return []
    data = path.read_bytes()
    if not (data[:5].lower() == b'solid' and b'facet' in data[:2048].lower()):
        return []
    solids: list = []
    seen: dict = {}
    corners: list = []
    for line in data.decode('ascii', 'replace').splitlines():
        words = line.split()
        if not words:
            continue
        keyword = words[0].lower()                              # DP-9503
        if keyword == 'solid':
            name = (_SOLID_LINE.match(line).group(1).strip()
                    or f'solid_{len(solids) + 1}')
            if name in seen:
                seen[name] += 1
                name = f'{name}_{seen[name]}'
            seen.setdefault(name, 1)
            solids.append((name, set()))
        elif keyword == 'vertex' and solids:
            corners.append(_weld_key(words[1:4]))
        elif keyword == 'endfacet' and solids:
            if len(corners) == 3:
                solids[-1][1].add(tuple(sorted(corners)))
            corners = []
    return solids if len(solids) >= 2 else []


#: How far a coordinate moves when it is held in single precision, as a share
#: of itself, and the rounding of the two corners `_weld_key` compares.
_SINGLE = 2.0 ** -24
_WELD = 2e-9


def _joined_corners(triangles, coordinates, sources) -> tuple:
    """``(triangles, moved)`` with corners two files write alike made one.

    DP-7564. A file the import had to rewrite, and every binary STL, holds its
    points in single precision: MEASURED, 0.4000000059604645 beside another
    body's 0.4, so the two shared no corner and the cut found no interface.
    Two corners of different files that differ by no more than that rounding
    are one corner. A corner with a second one so near is left alone.
    *moved* is ``{corner as written: corner it became}``.
    """
    held: dict = {}
    for tag, owned in triangles.items():
        for triangle in owned:
            for node in triangle:
                held.setdefault(node, set()).add(sources.get(tag))
    if len({source for names in held.values() for source in names}) < 2:
        return triangles, {}
    import numpy as np
    from scipy.spatial import cKDTree

    nodes = sorted(held)
    points = np.array([coordinates[node] for node in nodes], dtype=float)
    size = np.abs(points)
    reach = _SINGLE * float(size.max(initial=0.0)) + _WELD
    _distance, near = cKDTree(points).query(
        points, k=min(3, len(nodes)), p=np.inf, distance_upper_bound=reach)
    partner = {}
    for position, row in enumerate(near):
        others = [int(other) for other in row
                  if other < len(nodes) and other != position
                  and (np.abs(points[other] - points[position]) <= _SINGLE
                       * np.maximum(size[other], size[position])
                       + _WELD).all()]
        if len(others) == 1:
            partner[position] = others[0]
    into, moved = {}, {}
    for position, other in partner.items():
        first, second = nodes[position], nodes[other]
        if partner.get(other) != position or held[first] & held[second]:
            continue
        # The shorter number is the one a person wrote.
        kept, gone = sorted((first, second), key=lambda node: (
            len(repr(coordinates[node])), node))
        into[gone] = kept
        moved[coordinates[gone]] = coordinates[kept]
    if not into:
        return triangles, {}
    return {tag: [tuple(into.get(node, node) for node in triangle)
                  for triangle in owned]
            for tag, owned in triangles.items()}, moved


def _kept_solids(solids, kept, coordinates, moved=None) -> tuple:
    """``(blocks, counts)``: the kept triangles grouped by source solid.

    *blocks* is ``[(name, triangles)]`` in file order with the emptied solids
    left out; *counts* is ``[{'name', 'triangles'}]`` for every source solid,
    an emptied one at zero, so the caller can drop the surface it named.
    """
    owner = {}
    for position, (_name, triples) in enumerate(solids):
        for triple in triples:
            if moved:
                triple = tuple(sorted(moved.get(corner, corner)
                                      for corner in triple))
            owner.setdefault(triple, position)
    grouped: dict = {}
    for triangle in kept:
        key = tuple(sorted(coordinates[node] for node in triangle))
        grouped.setdefault(owner.get(key), []).append(triangle)
    if None in grouped:
        # A kept face no source solid drew cannot be named, so the solids
        # cannot be trusted to account for the body; the caller writes it
        # as one surface, which is what it was before DP-6060.
        return None, None
    blocks = [(name, grouped[position])
              for position, (name, _triples) in enumerate(solids)
              if grouped.get(position)]
    counts = [{'name': name, 'triangles': len(grouped.get(position, ()))}
              for position, (name, _triples) in enumerate(solids)]
    return blocks, counts


# --------------------------------------------------------------------------- #
# The record
# --------------------------------------------------------------------------- #

def _by_body(paths, surfaces, triangles, sources, bodies) -> dict:
    """``{label: [triangles]}`` for the bodies the caller says there are.

    DP-7692, DP-7693. A body is not a shell and not a file: one with a cavity
    is two shells, and one file can hold several bodies that touch.
    """
    given = {label: [] for item in paths
             for label, _solids in bodies.get(str(item), ())}
    for tag in surfaces:
        given.setdefault(str(sources.get(tag)), []).extend(
            triangles.get(tag, ()))
    return {label: owned for label, owned in given.items() if owned}


def _solid_owners(path, listed) -> list:
    """The body each solid of the file belongs to, in the file's order."""
    owner = {str(solid): label for label, solids in listed
             for solid in solids or ()}
    return [owner.get(name, listed[0][0])
            for name, _triples in source_solids(path)]


def _open_bodies(names, owned) -> dict:
    """``{body: reason}`` for those of *names* that are not closed."""
    topology = _classifier()
    found = {}
    for name in names:
        # Four walls may meet in an edge of a closed body; one or three not.
        loose = sum(used % 2 for used in topology.edge_use_census(
            owned.get(name, ())).values())
        if loose:
            found[name] = (
                f'{name} is not closed ({count_text(loose, "open edge")}), '
                'so FoamMesh cannot tell what is inside it')
    return found


def faces_drawn_twice(paths) -> bool:
    """Whether any two triangles of *paths* lie on one another.

    The quick look before the bodies are read one by one: without a pair of
    these no two bodies share a wall.
    """
    import numpy
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    from .validation.surface import read_polydata

    middles = []
    for path in paths:
        faces = vtkTriangleFilter()
        faces.SetInputData(read_polydata(path))
        faces.Update()
        surface = faces.GetOutput()
        if not surface.GetNumberOfCells():
            continue
        points = vtk_to_numpy(surface.GetPoints().GetData()).astype(float)
        corners = vtk_to_numpy(
            surface.GetPolys().GetConnectivityArray()).reshape(-1, 3)
        middles.append(points[corners].mean(axis=1))
    if not middles:
        return False
    middles = numpy.concatenate(middles)
    step = max(float(numpy.ptp(middles, axis=0).max()), 1e-300) * 1e-6
    cells = numpy.round(middles / step).astype(numpy.int64)
    return len(numpy.unique(cells, axis=0)) < len(cells)


def walls_between(paths, bodies, points) -> list:
    """``[(body, body, faces)]`` that share a wall with a point in each.

    DP-7693. *bodies* is as :func:`split_assembly` takes it. Two regions that
    meet at such a wall are meshed apart, and nothing couples them.
    """
    owners = {str(path): (_solid_owners(path, listed) if len(listed) > 1
                          else listed[0][0])
              for path, listed in bodies.items()}
    surfaces, triangles, coordinates, sources = read_tessellation(
        paths, owners=owners)
    triangles, _moved = _joined_corners(triangles, coordinates, sources)
    owned = _by_body(paths, surfaces, triangles, sources, bodies)
    shared = shared_triangles(owned)
    unsure = _open_bodies({name for pair in shared for name in pair}, owned)
    seeded = {name for name in {name for pair in shared for name in pair}
              if name not in unsure and any(
                  inside(point, owned[name], coordinates) for point in points)}
    return [(*pair, len(faces)) for pair, faces in shared.items()
            if set(pair) <= seeded]


def _one_per_file(paths, bodies, externals, interfaces) -> list:
    """The skins of *externals* joined into one per file, in file order.

    A file whose every face is shared keeps no skin. It takes one of its
    interfaces as its own (``host``), so that its body still has a surface.
    """
    skins = {item['name']: item for item in externals}
    joined = []
    for path in paths:
        labels = [label for label, _solids in bodies[str(path)]]
        parts = [skins[label] for label in labels if label in skins]
        if not parts:
            continue
        entry = {'source': str(path), 'name': labels[0],
                 'triangles': sum(item['triangles'] for item in parts),
                 'removed': sum(item['removed'] for item in parts)}
        counts = {}
        for item in parts:
            for solid in item.get('solids') or ():
                counts[solid['name']] = (counts.get(solid['name'], 0)
                                         + solid['triangles'])
        if counts:
            entry['solids'] = [{'name': name, 'triangles': count}
                               for name, count in counts.items()]
        if entry['triangles']:
            blocks = [block for item in parts for block in item['blocks']]
            order = {name: index for index, name in enumerate(counts)}
            entry['blocks'] = sorted(
                blocks, key=lambda block: order.get(block[0], len(order)))
        joined.append(entry)
    emptied = [item for item in joined if not item['triangles']]

    def mine(item):
        labels = {label for label, _solids in bodies[item['source']]}
        return [pair for pair in interfaces if labels & set(pair['between'])]

    for item in sorted(emptied, key=lambda entry: len(mine(entry))):
        free = [pair for pair in mine(item) if not pair.get('host')]
        if not free:
            raise InterfaceSplitError(
                f'every face of {item["name"]} is shared, and no interface is '
                'left to stand for it. Are two of the bodies the same one, '
                'brought in twice?')
        free[0]['host'] = item['source']
        labels = {label for label, _solids in bodies[item['source']]}
        if free[0]['between'][0] not in labels:
            # The zone the interface carves is the body it now stands for.
            free[0]['sides'].reverse()
            free[0]['insideShell'] = free[0]['sides'][0]['shell']
            free[0]['inside'] = free[0]['sides'][0]['inside']
    return joined


def split_assembly(paths, *, labels=None, directory=None,
                   bodies=None, within='') -> dict:
    """Read an assembly and say what its interfaces and its outer skin are.

    Never raises for a geometry it can read. An import with no shared face is
    not an error and not an assembly: it comes back with no interfaces and
    every shell whole, which is the answer for the single-region models that
    are most of the catalogue.

    With *directory*, each piece is also written out as an STL beside it and
    the record carries the paths; without it the record is a measurement and
    nothing is written, which is what a readiness check wants.

    *bodies*, ``{path: [(label, solids or None)]}``, says which bodies each
    file holds and by which of its solids; ``externals`` is then one skin per
    file. Without it every closed shell counts as a body. *within* is the
    reason two bodies of one file are not cut from each other, if they are not.
    """
    topology = _classifier()
    owners = {str(path): (_solid_owners(path, listed) if len(listed) > 1
                          else listed[0][0])
              for path, listed in (bodies or {}).items()}
    surfaces, triangles, coordinates, sources = read_tessellation(
        paths, labels=labels, owners=owners)
    triangles, moved = _joined_corners(triangles, coordinates, sources)
    record = {
        'schema_version': SCHEMA_VERSION,
        'sources': [str(item) for item in paths],
        'shells': [],
        'interfaces': [],
        'externals': [],
        'warnings': [],
        'is_assembly': False,
        'not_cut': [],
    }
    if not surfaces:
        record['warnings'].append(
            'the import produced no triangles, so there is nothing to split')
        return record

    # Shells are named after their source's stem (``shell_topology``), so
    # that is the key a shell finds the file it came from by.
    by_label = {}
    for item in paths:
        label = str((labels or {}).get(str(item), str(item)))
        stem = label.replace('\\', '/').rsplit('/', 1)[-1]
        by_label[stem.rsplit('.', 1)[0] if '.' in stem else stem] = item
    if bodies:
        owned = _by_body(paths, surfaces, triangles, sources, bodies)
        record['shells'] = list(owned)
        volumes = {}
        by_label = {label: path for path, listed in bodies.items()
                    for label, _solids in listed}
        pairs = list(shared_triangles(owned))
        unsure = _open_bodies({name for pair in pairs for name in pair}, owned)
        left = {}
        for pair in pairs:
            reasons = [unsure[name] for name in pair if name in unsure]
            if within and by_label[pair[0]] == by_label[pair[1]]:
                reasons = [within]
            if reasons:
                left[pair] = reasons[0]
                record['not_cut'].append(
                    {'between': list(pair), 'reason': reasons[0]})
                record['warnings'].append(
                    f'{" and ".join(pair)} share faces but were not joined: '
                    f'{reasons[0]}')
        externals, interfaces = split_owned(owned, leave=left)
    else:
        shells, owned = topology.build_shells(
            surfaces, triangles, coordinates, sources)
        record['shells'] = [shell.name for shell in shells]
        volumes = {shell.name: shell.volume for shell in shells}
        externals, interfaces = split_owned(owned)
    record['is_assembly'] = bool(interfaces)

    for name in sorted(interfaces):
        item = interfaces[name]
        first, second = item['between']
        entry = {
            'name': name,
            'between': [first, second],
            'triangles': len(item['triangles']),
            'inside': None,
            'insideShell': None,
        }
        # Both bodies are the interface's regions, and each gets a point
        # strictly inside it. Which body is "enclosed" is not measured:
        # comparing volumes picked the steel pipe for BOTH of a hot fluid /
        # pipe / cold fluid stack's interfaces (the pipe is the smallest
        # body), and named the other side only as "surrounding". The first
        # body is the one whose zone the interface carves (``insideShell``);
        # the record names the second as its partner.
        entry['sides'] = []
        for label in (first, second):
            point = interior_point(owned.get(label, ()), coordinates,
                                   volume=volumes.get(label))
            entry['sides'].append(
                {'shell': label, 'inside': list(point) if point else None})
            if point is None:
                record['warnings'].append(
                    f'no point strictly inside {label!r} could be found, so '
                    f'its side of {name!r} has no seed and must be given '
                    'one by hand')
        entry['insideShell'] = first
        entry['inside'] = entry['sides'][0]['inside']
        if directory is not None:
            entry['path'] = write_stl(
                Path(directory) / f'{name}.stl', name,
                item['triangles'], coordinates)
        record['interfaces'].append(entry)

    for name in sorted(externals):
        kept = externals[name]
        entry = {
            'name': name,
            'triangles': len(kept),
            'removed': len(owned.get(name, ())) - len(kept),
        }
        blocks = counts = None
        source = by_label.get(name)
        solids = source_solids(source) if source is not None else []
        if bodies and solids:
            own = dict(bodies[source]).get(name)
            solids = [item for item in solids if not own or item[0] in own]
        if solids and (kept or bodies):
            blocks, counts = _kept_solids(solids, kept, coordinates, moved)
        if counts is not None:
            entry['solids'] = counts
        if bodies:
            entry['blocks'] = (blocks or [(name, kept)]) if kept else []
        elif not kept:
            record['warnings'].append(
                f'every face of {name!r} is shared with another body, so it '
                'has no outer wall of its own')
        elif directory is not None and blocks:
            entry['path'] = write_solids_stl(
                Path(directory) / f'{name}.stl', blocks, coordinates)
        elif directory is not None:
            entry['path'] = write_stl(
                Path(directory) / f'{name}.stl', name, kept, coordinates)
        record['externals'].append(entry)
    if bodies:
        record['externals'] = _one_per_file(
            paths, {str(path): listed for path, listed in bodies.items()},
            record['externals'], record['interfaces'])
        for entry in record['externals']:
            blocks = entry.pop('blocks', None)
            if directory is not None and blocks:
                entry['path'] = write_solids_stl(
                    Path(directory) / f'{entry["name"]}.stl', blocks,
                    coordinates)
    return record


def summary_sentence(record: dict) -> str:
    """One line for the user, whichever of the two cases they have."""
    interfaces = record.get('interfaces') or []
    if not interfaces:
        return (count_text(len(record.get('shells') or ()), 'body', 'bodies')
                + ' and no shared face, so there is no interface to split out')
    named = ', '.join(str(item['name']) for item in interfaces[:4])
    faces = sum(int(item.get('triangles') or 0) for item in interfaces)
    return (count_text(len(interfaces), 'conformal interface')
            + f' carrying {count_text(faces, "face")}, cut away from '
            + count_text(len(record.get('externals') or ()), 'outer wall')
            + f': {named}')
