"""Which region a body that is a cell zone lies in, read from the geometry.

DP-7809. A porous, rotating or sliding zone made on the Geometry step names no
region: its surface is an internal face, or an interface to ``surrounding``.
In a case of several regions the export has to know which one the zone stays
in. Points inside the zone are asked which region's body holds them; the
bodies are matched to the regions as :mod:`body_regions` does. The answer may
be open (a region with no body of its own, the zone partly outside them all):
then the mesh says which region is around the zone
(``inner_zones.touched_regions``).
"""
from __future__ import annotations

from dataclasses import dataclass

from foammesh.db import surface_intent as model

#: Points along each side of a zone's box. The outermost lie a sixteenth of
#: the side in, so a zone that only touches a wall is not in what is behind.
_ALONG = 8


@dataclass(frozen=True)
class Place:
    """Where a zone lies among the bodies of the regions."""
    #: The regions whose bodies hold part of the zone, in the case's order.
    inside: tuple[str, ...] = ()
    #: Every point of the zone is in one of them.
    whole: bool = False
    #: The regions whose bodies hold none of it.
    clear: tuple[str, ...] = ()

    @property
    def region(self) -> str:
        """The region the zone lies in, ``''`` when that is not settled."""
        return self.inside[0] if self.whole and len(self.inside) == 1 else ''


def _grid(low, high) -> list[tuple]:
    steps = [(index + .5) / _ALONG for index in range(_ALONG)]
    x, y, z = ([a + (b - a) * step for step in steps]
               for a, b in zip(low, high))
    return [(p, q, r) for p in x for q in y for r in z]


def _drawn(row):
    """``(low corner, high corner, holds)`` of the box, sphere or cylinder
    *row* draws, *holds* telling of a point whether the shape holds it."""
    def point(name):
        value = row.get(name) or {}
        return [float(value[axis]) for axis in 'xyz']

    shape = model._text(row.get('shape'))
    if shape in ('hex', 'hex6'):
        low, high = point('point1'), point('point2')
        return low, high, lambda spot: all(
            a < value < b for a, value, b in zip(low, spot, high))
    if shape not in ('sphere', 'cylinder'):
        return None
    first, radius = point('point1'), float(row.get('radius'))
    last = point('point2') if shape == 'cylinder' else first
    along = [b - a for a, b in zip(first, last)]
    square = sum(value * value for value in along)

    def holds(spot) -> bool:
        off = [a - b for a, b in zip(spot, first)]
        share = (sum(a * b for a, b in zip(off, along)) / square
                 if square else 0.0)
        away = sum((a - share * b) ** 2 for a, b in zip(off, along))
        return 0.0 <= share <= 1.0 and away < radius ** 2

    return ([min(pair) - radius for pair in zip(first, last)],
            [max(pair) + radius for pair in zip(first, last)], holds)


def _polydata(triangles, coordinates):
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    points, cells = vtkPoints(), vtkCellArray()
    for spot in coordinates:
        points.InsertNextPoint(*spot)
    for triangle in triangles:
        cells.InsertNextCell(3)
        for node in triangle:
            cells.InsertCellPoint(node)
    surface = vtkPolyData()
    surface.SetPoints(points)
    surface.SetPolys(cells)
    return surface


def bodies_of_regions(document, case_path=None) -> dict[str, str]:
    """``{volume key: region}`` for every body that is a region."""
    from .body_regions import body_regions

    rows = document.get('geometry') or {}
    volumes = [str(key) for key, row in model._sorted_items(rows)
               if isinstance(row, dict)
               and model._text(row.get('gType')) == 'volume']
    bodies = body_regions(document, case_path, volumes=volumes)
    # The point of a region may lie in a zone that is inside its body: the
    # body is the region then, and the zone is not.
    solid = {region for key, region in bodies.items()
             if model._text(rows[key].get('cfdType')) != 'cellZone'}
    return {key: region for key, region in bodies.items()
            if model._text(rows[key].get('cfdType')) != 'cellZone'
            or region not in solid}


def zones_of_spaces(document, case_path, joined) -> dict[str, str]:
    """``{volume key: region}`` of the zone bodies that share the space of
    one region with other bodies.

    DP-8998. The end solid of a duct is a zone and opens to the solid beside
    it: the two are one region, wherever in them its point stands. By the
    point alone the zone was the whole region, or lay in none. *joined* are
    the sets of bodies that are one space of the mesh
    (``SnappyMeshingEngine.joined_bodies``).
    """
    if not joined:
        return {}
    rows = document.get('geometry') or {}
    bodies = bodies_of_regions(document, case_path)
    found = {}
    for space in joined:
        held = {bodies[key] for key in space if key in bodies}
        if len(held) == 1:
            found.update((key, *held) for key in space if model._text(
                (rows.get(key) or {}).get('cfdType')) == 'cellZone')
    return found


def zones_and_places(document, case_path=None) -> dict[str, Place]:
    """``{volume key: Place}`` of every body that is a cell zone in a region.

    Unlike ``zone_bodies.zone_interfaces`` this holds the zones no interface
    names, too. Empty for a case of one region.
    """
    from .body_overlap import _inside
    from .body_regions import _bounding_solids, _skin
    from .zone_bodies import has_zone_volume, zone_bodies

    document = document if isinstance(document, dict) else {}
    regions = model.mesh_region_names(document)
    if len(regions) < 2 or not has_zone_volume(document):
        return {}
    rows = document.get('geometry') or {}
    bodies = bodies_of_regions(document, case_path)
    zones = zone_bodies(document, case_path, bodies=bodies)
    if not zones:
        return {}
    entries = {}
    if case_path is not None:
        from .store import GeometryArtifactStore

        try:
            entries = {str(entry.get('geometry_id')): entry
                       for entry in GeometryArtifactStore(case_path).entries()}
        except Exception:  # noqa: BLE001 - the mesh is asked then
            entries = {}

    def body(key):
        """``(low, high, which of these points it holds)`` of a body."""
        try:
            shape = _drawn(rows[key])
        except (KeyError, TypeError, ValueError):
            return None
        if shape is not None:
            low, high, holds = shape
            return low, high, lambda points: [holds(spot) for spot in points]
        solids = _bounding_solids(document, key, entries)
        triangles, coordinates = _skin(solids) if solids else ([], [])
        if not triangles:
            return None
        surface = _polydata(triangles, coordinates)
        box = surface.GetBounds()
        return box[::2], box[1::2], lambda points: _inside(surface, points)

    held = []
    for key, region in bodies.items():
        shape = body(key)
        if shape is not None:
            low, high, holds = shape
            # The smallest first: a body inside another's hull is its own.
            size = sum((b - a) ** 2 for a, b in zip(low, high))
            held.append((size, region, holds))
    held.sort(key=lambda item: item[0])
    known = {region for _size, region, _holds in held}
    found = {}
    for key in zones:
        shape = body(key)
        points = []
        if shape is not None:
            low, high, holds = shape
            points = _grid(low, high)
            points = [spot for spot, inside in zip(points, holds(points))
                      if inside]
        said = [''] * len(points)
        for _size, region, holds in held if points else ():
            for index, inside in enumerate(holds(points)):
                if inside and not said[index]:
                    said[index] = region
        found[str(key)] = Place(
            inside=tuple(name for name in regions if name in said),
            whole=bool(points) and '' not in said,
            clear=tuple(name for name in regions if points
                        and name in known and name not in said))
    return found
