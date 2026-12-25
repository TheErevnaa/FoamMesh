"""DP-7400. The rest of the plane a flat imported sheet stands in.

A fan or a baffle that stands on some of the walls of a volume leaves the
boundary layer nothing to close on: its edge ends on a wall the layer carve
replaces. Cut the volume along the rest of the sheet's plane as well and it
falls into two parts, with the sheet on the face between them, and the layers
grow up to that face from both sides. The CAD route makes the cut with an OCC
fragment (``RolesStage.section_rest``); this finds the same face for a volume
that came as triangles.

:func:`section_rest` answers with plain triangles, or ``None`` where the plane
does not leave one simple face: a sheet that is not flat, does not reach a
wall or reaches them all the way round, a plane that also runs along a wall or
through a body inside the volume. The caller then goes on as if it had not
asked. It takes plain node tables; :func:`join_sheets` is the Gmsh side.
"""
from __future__ import annotations

import math

from sheet_imprint import imprint_model


#: The turn (radians) that ends a curve when a sheet was completed. Gmsh ends
#: one only past the angle it is given, 90 degrees elsewhere, so the edge round
#: a plate on the floor came as one curve bent at its corners, and the layers
#: close only on straight ones (MEASURED, Gmsh 4.15.2).
SEAM_CURVE_ANGLE = math.radians(60.0)


#: The smallest turn (radians) of a sheet's edge that is a corner of it, and no
#: step of a round edge.
RIM_CORNER = math.radians(45.0)


def _sub(left, right):
    return tuple(a - b for a, b in zip(left, right))


def _dot(left, right):
    return sum(a * b for a, b in zip(left, right))


def _cross(left, right):
    return (left[1] * right[2] - left[2] * right[1],
            left[2] * right[0] - left[0] * right[2],
            left[0] * right[1] - left[1] * right[0])


def _unit(vector):
    length = math.sqrt(_dot(vector, vector))
    return tuple(value / length for value in vector) if length > 0 else None


def _flat_distance(point, start, end):
    along = (end[0] - start[0], end[1] - start[1])
    square = along[0] ** 2 + along[1] ** 2
    share = 0.0 if square <= 0 else max(0.0, min(1.0, (
        (point[0] - start[0]) * along[0]
        + (point[1] - start[1]) * along[1]) / square))
    return math.hypot(point[0] - start[0] - share * along[0],
                      point[1] - start[1] - share * along[1])


def _signed(first, second, third):
    """Twice the area of a triangle in the plane, positive anticlockwise."""
    return ((second[0] - first[0]) * (third[1] - first[1])
            - (second[1] - first[1]) * (third[0] - first[0]))


def _loop_area(points):
    return 0.5 * sum(a[0] * b[1] - b[0] * a[1] for a, b
                     in zip(points, points[1:] + points[:1]))


def _holds(loop, point):
    """Is *point* inside the closed polygon *loop*?"""
    inside = False
    for a, b in zip(loop, loop[1:] + loop[:1]):
        if (a[1] > point[1]) != (b[1] > point[1]) and point[0] < (
                (b[0] - a[0]) * (point[1] - a[1]) / (b[1] - a[1]) + a[0]):
            inside = not inside
    return inside


def _chains(segments):
    """Join *segments* end to end: ``[(points, closed)]``, or ``None`` where
    more than two of them meet."""
    links: dict = {}
    for first, second in segments:
        links.setdefault(first, []).append(second)
        links.setdefault(second, []).append(first)
    if any(len(others) > 2 for others in links.values()):
        return None
    chains, seen = [], set()
    starts = [point for point, others in links.items() if len(others) == 1]
    for start in [*starts, *links]:
        if start in seen:
            continue
        chain, before, here = [start], None, start
        seen.add(start)
        while True:
            onward = [other for other in links[here] if other != before]
            if not onward or onward[0] == start:
                break
            before, here = here, onward[0]
            chain.append(here)
            seen.add(here)
        chains.append((chain, len(links[start]) == 2))
    return chains


def _section(walls, height, tolerance):
    """The segments in which the plane cuts the *walls*, or ``None``.

    A point is a wall node lying in the plane, or the pair of nodes of a wall
    edge crossing it.
    """
    segments, lying = set(), {}
    for triangle in walls:
        heights = [height[node] for node in triangle]
        zero = [node for node, value in zip(triangle, heights)
                if abs(value) <= tolerance]
        if len(zero) == 3:
            return None                 # the plane runs along this wall
        if len(zero) == 2:
            side = next(value for value in heights if abs(value) > tolerance)
            lying.setdefault(tuple(sorted(zero)), []).append(side > 0)
            continue
        cut = [tuple(sorted((triangle[k], triangle[(k + 1) % 3])))
               for k in range(3)
               if abs(heights[k]) > tolerance
               and abs(heights[(k + 1) % 3]) > tolerance
               and (heights[k] > 0) != (heights[(k + 1) % 3] > 0)]
        points = [(node,) for node in zero] + cut
        if len(points) == 2:
            segments.add(tuple(sorted(points)))
    for edge, sides in lying.items():
        if len(sides) != 2:
            return None
        if sides[0] != sides[1]:        # the wall crosses the plane there
            segments.add(((edge[0],), (edge[1],)))
    return segments


def _clip(loop, at, least):
    """Triangles of the simple polygon *loop*, taking the best ear each time;
    ``None`` when it runs out of ears."""
    loop = list(loop)
    triangles = []
    while len(loop) > 3:
        best = None
        for index, node in enumerate(loop):
            before, after = loop[index - 1], loop[(index + 1) % len(loop)]
            a, b, c = at[before], at[node], at[after]
            area = _signed(a, b, c)
            if area <= least:
                continue
            if any(_signed(a, b, at[other]) >= -least
                   and _signed(b, c, at[other]) >= -least
                   and _signed(c, a, at[other]) >= -least
                   for other in loop if other not in (before, node, after)):
                continue
            longest = max(math.dist(a, b), math.dist(b, c), math.dist(c, a))
            quality = area / longest ** 2
            if best is None or quality > best[0]:
                best = (quality, index, (before, node, after))
        if best is None:
            return None
        triangles.append(best[2])
        del loop[best[1]]
    if _signed(*(at[node] for node in loop)) <= least:
        return None
    return [*triangles, tuple(loop)]


def section_rest(coordinates, walls, sheet, tolerance, next_node):
    """The rest of the section of *walls* in the plane of *sheet*.

    *coordinates* is ``{node: (x, y, z)}``; *walls* and *sheet* are lists of
    ``(a, b, c)``. Answers ``(triangles, {new node: point})``, new nodes
    numbered from ``next_node + 1``, or ``None``. The triangles use the
    sheet's own nodes along its free edge, so the two meet edge to edge.
    """
    normal = (0.0, 0.0, 0.0)
    for a, b, c in sheet:
        part = _cross(_sub(coordinates[b], coordinates[a]),
                      _sub(coordinates[c], coordinates[a]))
        # Wound either way round, a flat sheet has one normal.
        sign = -1.0 if _dot(part, normal) < 0 else 1.0
        normal = tuple(n + sign * p for n, p in zip(normal, part))
    normal = _unit(normal)
    if normal is None:
        return None
    own = {node for triangle in sheet for node in triangle}
    origin = coordinates[min(own)]
    if any(abs(_dot(_sub(coordinates[node], origin), normal)) > tolerance
           for node in own):
        return None
    axis = min(range(3), key=lambda k: abs(normal[k]))
    first = _unit(_cross(normal, tuple(float(k == axis) for k in range(3))))
    second = _cross(normal, first)

    def flat(point):
        away = _sub(point, origin)
        return (_dot(away, first), _dot(away, second))

    height = {node: _dot(_sub(coordinates[node], origin), normal)
              for node in {node for triangle in walls for node in triangle}}
    segments = _section(walls, height, tolerance)
    loops = _chains(segments) if segments else None
    if not loops or any(not closed for _chain, closed in loops):
        return None

    def crossing(point):
        if len(point) == 1:
            return coordinates[point[0]]
        a, b = point
        share = height[a] / (height[a] - height[b])
        return tuple(p + share * (q - p) for p, q
                     in zip(coordinates[a], coordinates[b]))

    # The loop round the sheet, and no other loop within it.
    at = {('s', node): flat(coordinates[node]) for node in own}
    outlines = []
    for chain, _closed in loops:
        for point in chain:
            at[('w', point)] = flat(crossing(point))
        outlines.append([('w', point) for point in chain])
    middle = max(sheet, key=lambda t: abs(_signed(*(at[('s', n)] for n in t))))
    middle = tuple(sum(at[('s', node)][k] for node in middle) / 3.0
                   for k in range(2))
    around = [loop for loop in outlines
              if _holds([at[p] for p in loop], middle)]
    if not around:
        return None
    loop = min(around, key=lambda l: abs(_loop_area([at[p] for p in l])))
    ring = [at[point] for point in loop]
    if any(_holds(ring, at[other[0]]) for other in outlines
           if other is not loop):
        return None
    if _loop_area(ring) < 0:
        loop.reverse()

    # The sheet's outline, in the part on the walls and the part clear of them.
    uses: dict = {}
    for a, b, c in sheet:
        for edge in ((a, b), (b, c), (c, a)):
            uses.setdefault(tuple(sorted(edge)), []).append(edge)
    rim = [(('s', a), ('s', b)) for (a, b), used in uses.items()
           if len(used) == 1]
    sides = list(zip(loop, loop[1:] + loop[:1]))
    near = 4.0 * tolerance

    def off(point, edges):
        return min((_flat_distance(point, at[a], at[b]) for a, b in edges),
                   default=math.inf)

    def halfway(a, b):
        return tuple((p + q) / 2.0 for p, q in zip(at[a], at[b]))

    held = [edge for edge in rim if off(halfway(*edge), sides) <= near]
    free = [edge for edge in rim if edge not in held]
    if not held or not free:
        return None
    paths = _chains(free)
    if paths is None or any(closed for _chain, closed in paths):
        return None

    # The points where the free edge meets the walls become points of the loop.
    ends = [end for chain, _closed in paths for end in (chain[0], chain[-1])]
    if len(set(ends)) != len(ends):
        return None
    for end in ends:
        places = [(_flat_distance(at[end], at[a], at[b]), index)
                  for index, (a, b) in enumerate(zip(loop, loop[1:] + loop[:1]))]
        distance, index = min(places)
        if distance > near:
            return None
        for other in (index, (index + 1) % len(loop)):
            if math.dist(at[loop[other]], at[end]) <= near:
                if loop[other][0] == 's':
                    return None
                loop[other] = end
                break
        else:
            loop.insert(index + 1, end)

    # What the sheet leaves of the loop, closed along its free edge.
    start = loop.index(ends[0])
    loop = loop[start:] + loop[:start]
    arcs = []
    for point in [*loop, loop[0]]:
        if arcs:
            arcs[-1].append(point)
        if point in ends:
            arcs.append([point])
    left = [arc for arc in arcs[:-1]
            if off(halfway(*max(zip(arc, arc[1:]), key=lambda pair: math.dist(
                at[pair[0]], at[pair[1]]))), held) > near]
    # An arc ends where a free edge starts, and the other way round.
    along = {}
    for chain, _closed in paths:
        along[chain[0]], along[chain[-1]] = chain, chain[::-1]
    from_point = {arc[0]: arc for arc in left}
    if len(from_point) != len(paths):
        return None
    polygons = []
    while from_point:
        begin = next(iter(from_point))
        polygon, here = [], begin
        while here in from_point:
            arc = from_point.pop(here)
            back = along.get(arc[-1])
            if back is None:
                return None
            polygon += arc[:-1] + back[:-1]
            here = back[-1]
        if here != begin:
            return None
        polygons.append(polygon)
    whole = _loop_area([at[point] for point in loop])
    covered = sum(abs(_signed(*(at[('s', node)] for node in triangle))) / 2.0
                  for triangle in sheet)
    rest = [_loop_area([at[point] for point in polygon])
            for polygon in polygons]
    if min(rest) <= 0 or abs(sum(rest) + covered - whole) > 1e-6 * whole:
        return None

    number, created = {}, {}

    def named(point):
        if point[0] == 's':
            return point[1]
        if point not in number:
            next_number = next_node + len(created) + 1
            number[point] = next_number
            created[next_number] = crossing(point[1])
        return number[point]

    triangles = []
    for polygon in polygons:
        cut = _clip(polygon, at, 1e-12 * whole)
        if cut is None:
            return None
        triangles.extend(tuple(named(point) for point in triangle)
                         for triangle in cut)
    return triangles, created


def complete_sheets(gmsh, sheet_tags, tolerance) -> dict:
    """Add the rest of its plane to each discrete surface in *sheet_tags*.

    Returns ``{new surface: sheet}``. A plane that another sheet, or a face
    added for one, reaches is left alone: the two would cross.
    """
    sheet_tags = sorted({int(tag) for tag in sheet_tags})
    tags, flat, _parametric = gmsh.model.mesh.getNodes()
    coordinates = {int(tag): tuple(float(value) for value
                                   in flat[3 * index:3 * index + 3])
                   for index, tag in enumerate(tags)}
    owned = {int(tag): _triangles_of(gmsh, tag)
             for _dim, tag in gmsh.model.getEntities(2)}
    walls = [triangle for tag, rows in owned.items()
             if tag not in sheet_tags for triangle in rows]
    added = {}
    for sheet in sheet_tags:
        found = section_rest(coordinates, walls, owned.get(sheet) or [],
                             tolerance, max(coordinates))
        if found is None:
            continue
        triangles, created = found
        origin = coordinates[owned[sheet][0][0]]
        normal = _unit(_cross(*(_sub(
            {**coordinates, **created}[node],
            {**coordinates, **created}[triangles[0][0]])
            for node in triangles[0][1:])))
        if any(min(heights) <= tolerance and max(heights) >= -tolerance
               for tag in [*sheet_tags, *added] if tag != sheet
               for heights in ([_dot(_sub(coordinates[node], origin), normal)
                                for triangle in owned[tag]
                                for node in triangle],)):
            continue
        coordinates.update(created)
        rest = int(gmsh.model.addDiscreteEntity(2))
        gmsh.model.mesh.addNodes(
            2, rest, sorted(created),
            [value for node in sorted(created) for value in created[node]])
        gmsh.model.mesh.addElementsByType(
            rest, 2, [], [node for triangle in triangles
                          for node in triangle])
        owned[rest] = triangles
        added[rest] = sheet
    return added


def _triangles_of(gmsh, tag) -> list:
    types, _elements, nodes = gmsh.model.mesh.getElements(2, int(tag))
    rows = []
    for element_type, node_tags in zip(types, nodes):
        if int(element_type) == 2:
            values = [int(value) for value in node_tags]
            rows.extend(tuple(values[start:start + 3])
                        for start in range(0, len(values) - 2, 3))
    return rows


def _mark_seams(gmsh, rests) -> None:
    """Draw the line between each sheet and the rest of its plane.

    The two are flat together, and the classification cuts by angle: MEASURED
    (Gmsh 4.15.2), it made them one surface, and a baffle on half a duct came
    out across all of it. A line element on an edge keeps it.
    """
    def edges(tag):
        return {tuple(sorted((triangle[k], triangle[(k + 1) % 3])))
                for triangle in _triangles_of(gmsh, tag) for k in range(3)}

    for rest, sheet in sorted(rests.items()):
        seam = sorted(edges(rest) & edges(sheet))
        if seam:
            line = gmsh.model.addDiscreteEntity(1)
            gmsh.model.mesh.addElementsByType(
                int(line), 1, [], [node for edge in seam for node in edge])


def rim_curve_angle(gmsh, sheet_tags) -> float:
    """The turn at which the classification has to end a curve, for the
    sheets to keep their corners.

    DP-8923. Gmsh ends a curve only past the angle it is given, and 90 degrees
    is not past 90: the edge of a square plate clear of the walls came as one
    closed curve, was divided anew without its corners, and the plate lost
    them. MEASURED (Gmsh 4.15.2): points or lines put on the corners change
    nothing, an angle of 89 degrees keeps all four. So it is taken just below
    the smallest corner the edge of a sheet has, and is left at 90 without.
    """
    smallest = math.pi / 2
    nodes, flat, _ = gmsh.model.mesh.getNodes()
    place = {int(node): 3 * k for k, node in enumerate(nodes)}
    for tag in sheet_tags:
        uses: dict = {}
        for triangle in _triangles_of(gmsh, tag):
            for k in range(3):
                edge = tuple(sorted((triangle[k], triangle[(k + 1) % 3])))
                uses[edge] = uses.get(edge, 0) + 1
        beside: dict = {}
        for (one, other), used in uses.items():
            if used == 1:
                beside.setdefault(one, []).append(other)
                beside.setdefault(other, []).append(one)
        for node, ends in beside.items():
            if len(ends) != 2:
                continue
            here, one, other = (
                [float(value) for value in flat[place[n]:place[n] + 3]]
                for n in (node, *ends))
            into, out = _unit(_sub(here, one)), _unit(_sub(other, here))
            if into is None or out is None:
                continue
            turn = math.acos(max(-1.0, min(1.0, _dot(into, out))))
            if turn > RIM_CORNER - 1e-3:
                smallest = min(smallest, turn - math.radians(0.5))
    return smallest


def join_sheets(gmsh, sheet_tags, tolerance, complete):
    """Imprint the sheets on the walls, with the rest of their planes first
    when *complete*. Returns ``(summary, {rest: sheet})``."""
    rests = complete_sheets(gmsh, sheet_tags, tolerance) if complete else {}
    summary = imprint_model(gmsh, sorted([*sheet_tags, *rests]), tolerance)
    _mark_seams(gmsh, rests)
    return summary, rests


__all__ = ('SEAM_CURVE_ANGLE', 'complete_sheets', 'join_sheets',
           'rim_curve_angle', 'section_rest')
