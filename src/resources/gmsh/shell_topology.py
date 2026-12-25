#!/usr/bin/env python3
"""Closed-shell topology for a tessellated import (Plan 30 WP-06a, F-38).

The runner used to hand every classified surface of a tessellated import to
one ``addVolume`` call: the largest shell became the outer boundary and every
other shell became a void inside it. Three consequences were measured:

* two separate closed bodies produced one volume with the second cut out of
  the first, and the mesher ended in ``no volume elements``;
* one file holding several shells was never split at all, because the grouping
  ran only when more than one file was given, so a two-cube STL was a single
  surface loop of both cubes;
* a body sitting outside the largest shell became a hole in nothing.

Everything here is deliberately free of Gmsh. It takes triangles and node
coordinates, and it answers three questions with plain geometry, so the
classification can be tested without a Gmsh runtime and behaves the same
whichever way the geometry arrived:

* **connectivity** -- which surfaces form one shell (they share a triangle
  edge), which is a property of the triangulation and not of the file layout,
  so a one-file and a two-file form of the same geometry classify alike;
* **closure** -- a shell is closed when every edge is used by exactly two
  triangles. An open shell cannot bound a volume and is refused by name;
* **containment** -- bounding box first, then a ray cast from a point on the
  inner shell through the outer one. A parity that is not unanimous across
  independent ray directions is *undecided*, and undecided is refused rather
  than guessed.

Roles decide what each shell becomes. The defaults alternate with nesting
depth, which is the answer for the ordinary cases: an outermost shell is a
meshed volume, a shell directly inside it is a void in that volume, a shell
inside the void is a volume again. ``fluid`` and ``solid`` both mesh; the
difference is only that ``solid`` names a body the user declared rather than
one the nesting implied. Every direct child of a shell is a hole in that
shell's volume whatever its own role, so two volumes never claim the same
region.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

# DP-199. The rules for writing a count live next door, so that the runner and
# this module spell a plural the same way. This module is also loaded straight
# from its file by the host (``core.geometry.domain_topology``), and a loader
# that names a file does not put its directory on the path, so the import is
# guarded the way the runner guards its own.
try:
    from quantities import agreeing, count_text, names_text
except ImportError:  # pragma: no cover - exercised only by the module loader
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from quantities import agreeing, count_text, names_text

CALCULATION_VERSION = 'gmsh.shellTopology.v1'

#: A shell that meshes as the domain.
FLUID = 'fluid'
#: A shell that meshes as a body in its own right, and is still a hole in
#: whatever encloses it.
SOLID = 'solid'
#: A shell that is a hole and nothing else.
VOID = 'void'

ROLES = (FLUID, SOLID, VOID)

#: Directions for the containment ray cast. Deliberately not axis-aligned and
#: mutually far apart: an axis-aligned ray is coplanar with half the triangles
#: of an axis-aligned box, which is exactly the case these fixtures are.
RAY_DIRECTIONS = (
    (0.5773502691896258, 0.5773502691896258, 0.5773502691896258),
    (-0.4629100498862757, 0.8017837257372732, 0.37796447300922725),
    (0.7071067811865476, -0.3162277660168379, 0.6324555320336759),
    (-0.2672612419124244, -0.5345224838248488, 0.8017837257372732),
    (0.8944271909999159, 0.4472135954999579, -0.0),
    (0.24253562503633297, -0.9701425001453319, -0.0),
    (-0.6666666666666666, 0.3333333333333333, -0.6666666666666666),
)

#: How many independent ray directions must agree before containment is a fact.
REQUIRED_VOTES = 3


class ShellTopologyError(RuntimeError):
    """The shells cannot be resolved into volumes, and the reason names one."""


# --------------------------------------------------------------------------- #
# Small vector helpers
# --------------------------------------------------------------------------- #

def _subtract(left, right):
    return (left[0] - right[0], left[1] - right[1], left[2] - right[2])


def _cross(left, right):
    return (left[1] * right[2] - left[2] * right[1],
            left[2] * right[0] - left[0] * right[2],
            left[0] * right[1] - left[1] * right[0])


def _dot(left, right):
    return left[0] * right[0] + left[1] * right[1] + left[2] * right[2]


# --------------------------------------------------------------------------- #
# Triangulation facts
# --------------------------------------------------------------------------- #

def edge_use_census(triangles):
    """How many triangles use each edge.

    DP-368. Split out of :func:`free_edges` so a refusal can say which way an
    edge failed instead of naming the one it did not measure.
    """
    counts: dict = {}
    for triangle in triangles:
        for index in range(3):
            first, second = triangle[index], triangle[(index + 1) % 3]
            key = (first, second) if first <= second else (second, first)
            counts[key] = counts.get(key, 0) + 1
    return counts


def free_edges(triangles):
    """Edges used by other than exactly two triangles.

    An empty result is the definition of a closed shell used throughout this
    module: every edge shared by two faces, no boundary and no fin.
    """
    counts = edge_use_census(triangles)
    return tuple(sorted(edge for edge, used in counts.items() if used != 2))


def closure_census(triangles) -> tuple:
    """``(with_one_triangle, with_more_than_two)`` for this triangulation.

    DP-368. The two ways an edge stops bounding a volume, counted apart. The
    first is a hole and fills; the second is a fin or a doubled sheet and is
    removed. Naming one when the other is what is there sends the reader to a
    repair that cannot change the number.
    """
    counts = edge_use_census(triangles)
    boundary = sum(1 for used in counts.values() if used < 2)
    shared = sum(1 for used in counts.values() if used > 2)
    return boundary, shared


def winding_disagreements(triangles):
    """Shared edges that both their triangles traverse the same way.

    Two triangles that agree on which side is out traverse the edge between
    them in opposite directions; when they traverse it the same way, one of
    them is wound inside-out relative to the other. The count is zero for a
    consistently wound triangulation whichever way round it is wound, so it
    is independent of :func:`signed_volume`, which reads the global sign.

    DP-400. This was measured nowhere, and a shell that failed it was read as
    though it had passed. The runner records one winding per shell -- ``1`` if
    :func:`signed_volume` is positive and ``-1`` if it is not -- and the
    boundary layer grows along the surface normals that sign describes. A
    shell whose facets disagree has no single answer for that sign, so some of
    its layers grow into the fluid and the rest into the solid.

    MEASURED on ``heated_duct.stl``: 44 triangles, every edge shared by
    exactly two, enclosing +0.0004275 m3 -- closed and outward by every
    reading the module took. Eight of its 66 edges are traversed the same way
    twice, and the 14 triangles of its z = 0 cap are wound inside-out, so the
    shell has no downward-facing area at all. Its three layers grew up into
    the solid instead of down into the fluid, which put 342 faces into the
    published mesh with both their cells on the same side, and checkMesh read
    those as 342 open cells. The enclosed volume is blind to it because the
    inverted cap lies in z = 0, where its contribution to the divergence
    integral is zero whichever way it faces.
    """
    directions: dict = {}
    for triangle in triangles:
        for index in range(3):
            first, second = triangle[index], triangle[(index + 1) % 3]
            key = (first, second) if first <= second else (second, first)
            directions.setdefault(key, []).append(first == key[0])
    return sum(1 for used in directions.values()
               if len(used) == 2 and used[0] == used[1])


def bounding_box(triangles, coordinates):
    low = [float('inf')] * 3
    high = [float('-inf')] * 3
    for triangle in triangles:
        for node in triangle:
            point = coordinates[node]
            for axis in range(3):
                low[axis] = min(low[axis], point[axis])
                high[axis] = max(high[axis], point[axis])
    return tuple(low) + tuple(high)


def signed_volume(triangles, coordinates):
    """Enclosed volume by the divergence theorem; negative means inward normals.

    The magnitude orders the nesting tree and the sign records the orientation,
    which is worth saying out loud in the manifest even though Gmsh reorients a
    discrete surface itself when it bounds a volume.
    """
    total = 0.0
    for first, second, third in triangles:
        one, two, three = (coordinates[first], coordinates[second],
                           coordinates[third])
        total += _dot(one, _cross(two, three))
    return total / 6.0


def group_by_connectivity(surfaces, triangles):
    """Partition surfaces into shells: two surfaces sharing an edge are one.

    Connectivity is read off the welded triangulation rather than off the
    classified curves, so the answer does not depend on how many files the
    triangles arrived in -- which is the whole point of the fix.
    """
    parent = {tag: tag for tag in surfaces}

    def find(tag):
        while parent[tag] != tag:
            parent[tag] = parent[parent[tag]]
            tag = parent[tag]
        return tag

    owners: dict = {}
    for tag in surfaces:
        for triangle in triangles.get(tag, ()):
            for index in range(3):
                first, second = triangle[index], triangle[(index + 1) % 3]
                key = (first, second) if first <= second else (second, first)
                owners.setdefault(key, set()).add(tag)
    for shared in owners.values():
        ordered = sorted(shared)
        for other in ordered[1:]:
            parent[find(other)] = find(ordered[0])

    groups: dict = {}
    for tag in surfaces:
        groups.setdefault(find(tag), []).append(tag)
    return [tuple(sorted(members)) for members in groups.values()]


def _every_part_closes(split, triangles):
    """The proof that a candidate split is bodies rather than damage."""
    if len(split) < 2:
        return False
    for part in split:
        owned = [triangle for tag in part
                 for triangle in triangles.get(tag, ())]
        if not owned or free_edges(owned):
            return False
    return True


def _split_by_source(members, triangles, sources):
    """One file, one body: the reading the fixtures were authored in."""
    if not sources:
        return None
    parts: dict = {}
    for tag in members:
        origin = sources.get(tag)
        if not origin:
            return None
        parts.setdefault(str(origin), []).append(tag)
    return tuple(sorted(tuple(sorted(group)) for group in parts.values()))


def _split_by_welds(members, triangles):
    """Walk the group again, crossing only edges used by exactly two."""
    counts = edge_use_census(
        [triangle for tag in members for triangle in triangles.get(tag, ())])
    parent = {tag: tag for tag in members}

    def find(tag):
        while parent[tag] != tag:
            parent[tag] = parent[parent[tag]]
            tag = parent[tag]
        return tag

    welds: dict = {}
    for tag in members:
        for triangle in triangles.get(tag, ()):
            for index in range(3):
                first, second = triangle[index], triangle[(index + 1) % 3]
                key = (first, second) if first <= second else (second, first)
                if counts[key] != 2:
                    continue
                welds.setdefault(key, set()).add(tag)
    for shared in welds.values():
        ordered = sorted(shared)
        for other in ordered[1:]:
            parent[find(other)] = find(ordered[0])

    parts: dict = {}
    for tag in members:
        parts.setdefault(find(tag), []).append(tag)
    return tuple(sorted(tuple(sorted(group)) for group in parts.values()))


def _apart(members, triangles):
    """The closed shells *members* fall into, or *members* as one."""
    parts = _split_by_welds(members, triangles) if len(members) > 1 else ()
    if len(parts) > 1 and all(not free_edges(
            [face for tag in part for face in triangles.get(tag, ())])
            for part in parts):
        return parts
    return (tuple(members),)


def split_conjugate_assembly(members, triangles, sources=None, bodies=None):
    """Bodies meeting face to face, told apart from one damaged shell.

    DP-456. :func:`group_by_connectivity` unions two surfaces that share an
    edge, which is right for a skin arriving in several files and wrong for a
    conformal assembly: the two bodies of `baffled_chamber` each carry their
    own copy of the 0.09 m interface rectangle, so its four boundary edges and
    its diagonal are each used by four triangles -- two from the upstream
    body, two from the downstream one. The union made the pair a single
    "shell", :func:`_not_closed` measured five edges belonging to more than
    two triangles, and the run was refused by name with a repair that cannot
    change the number: nothing is duplicated within either body, and removing
    the interface would remove the thing the fixture exists to carry.

    MEASURED on that fixture: upstream is 180 triangles and closed on its own,
    downstream is 12 and closed on its own, and appended they are exactly the
    192 of `baffled_chamber.stl` with a census of ``{4: 5}``.

    Two readings are offered, and neither is trusted on its own. The first is
    the one the fixtures are authored in: one file, one body. The second walks
    the group's own triangulation again, crossing only edges used by *exactly*
    two triangles -- the welds -- and never the edges where sheets meet; it is
    what answers for two bodies that arrived in a single file.

    Both are held to the same proof: two or more parts, every one of them
    closed on its own. That is what separates an assembly from damage, and
    anything failing it falls through to the refusal unchanged, so a fin, a
    doubled sheet and a hole are still refused in the terms they were measured
    in.

    MEASURED, and the reason the weld walk is not enough by itself: by the
    time the runner asks, `classifySurfaces` has already cut each body into
    many surfaces, and the interface patch is one of them. Every edge on that
    patch's rim is used by four triangles -- its own two bodies' copies and
    the two walls they meet -- so the weld walk cannot reach it from the body
    it belongs to, strands it as a part of its own, and the proof fails on a
    correct assembly. The source reading places it, because the patch came out
    of the same file as the body.

    DP-8447. The bodies of one file have no source to tell them apart, so
    *bodies* says of a surface which closed body of the import it is of
    (:func:`body_of_each`). MEASURED on two boxes side by side in one STL of
    two solids: refused as one shell that does not close.

    Returns the parts, or ``None`` when this group is not an assembly.
    """
    if len(members) < 2:
        return None
    owned = [triangle for tag in members for triangle in triangles.get(tag, ())]
    if not owned or not free_edges(owned):
        return None

    for candidate in (_split_by_source(members, triangles, sources),
                      _split_by_source(members, triangles, bodies),
                      _split_by_welds(members, triangles)):
        if candidate and _every_part_closes(candidate, triangles):
            return candidate
    return None


def _open_rim(triples) -> dict:
    """``{edge: (from, to)}`` for each edge one triangle of *triples* uses."""
    uses: dict = {}
    directed: dict = {}
    for triple in triples:
        for index in range(3):
            one, other = int(triple[index]), int(triple[(index + 1) % 3])
            edge = (min(one, other), max(one, other))
            uses[edge] = uses.get(edge, 0) + 1
            directed[edge] = (one, other)
    return {edge: directed[edge] for edge, used in uses.items() if used == 1}


def _closing_sheets(left, sheets, rims, used=()) -> dict | None:
    """``{sheet: turn}`` of the *sheets* that close an open rim, or None."""
    if not left:
        return dict(used)
    taken = {sheet for sheet, _turn in used}
    choices = min(([sheet for sheet in sheets
                    if edge in rims[sheet] and sheet not in taken]
                   for edge in left), key=len)
    for sheet in choices:
        common = left.keys() & rims[sheet].keys()
        turns = {1 if rims[sheet][edge] == left[edge][::-1] else -1
                 for edge in common}
        if len(turns) != 1:
            continue
        turn = turns.pop()
        rest = {edge: way for edge, way in left.items() if edge not in common}
        rest.update((edge, way[::turn]) for edge, way in rims[sheet].items()
                    if edge not in common)
        found = _closing_sheets(rest, sheets, rims, (*used, (sheet, turn)))
        if found is not None:
            return found
    return None


def _sheets_that_meet(rims, triangles, coordinates) -> dict:
    """:func:`plan_interface_sheets` where the faces of a body meet.

    DP-8191. A body that touches a second one beside a third has lost two
    walls with an edge in common. That edge is on the rim of both faces and
    not of the body, so neither rim is found on it whole. The faces are the
    smallest pieces with which every other piece closes, each used by two of
    them, once as it is wound and once reversed, with neither inside out.
    """
    pieces = sorted((tag for tag, rim in rims.items() if rim),
                    key=lambda tag: (len(triangles[tag]), tag))
    sizes = {tag: signed_volume(triangles[tag], coordinates)
             for tag in pieces}
    for count in range(1, len(pieces) - 1):
        sheets = pieces[:count]
        owners: dict = {sheet: {} for sheet in sheets}
        wound = 0.0
        for body in pieces[count:]:
            closing = _closing_sheets(rims[body], sheets, rims)
            if closing is None or any(turn in owners[sheet]
                                      for sheet, turn in closing.items()):
                break
            for sheet, turn in closing.items():
                owners[sheet][turn] = body
            volume = sizes[body] + sum(turn * sizes[sheet]
                                       for sheet, turn in closing.items())
            wound = wound or volume
            if volume * wound <= 0.0:
                break
        else:
            if all(len(held) == 2 for held in owners.values()):
                return {sheet: (held[1], held[-1])
                        for sheet, held in owners.items()}
    return {}


def plan_interface_sheets(triangles: dict, groups: dict | None = None,
                          coordinates=None, barred=frozenset()) -> dict:
    """Which imported sheets are the face two imported bodies share.

    DP-6056. The Split tab hands an assembly over in the other form from
    the runner's ``plan_shared_faces``: each body open where it meets the
    other, and
    the face between them once, in a file of its own. A sheet whose open rim
    is an open rim of exactly two other surfaces, wound against one of them
    and along the other, is that pair's shared face: it closes the first in
    its own winding and the second reversed.

    By the rims alone the relation is symmetric: a box open on one side and
    the square that closes it have the same rim, so each reads as the
    other's face. The face is the smaller of the two, so surfaces are tried
    as faces fewest triangles first, and one taken as a body is not tried.

    A pairing is kept only when it closes both bodies -- every open edge of
    each is on a face paired with it -- so a body with a hole somewhere else
    is still refused for that hole rather than hidden behind its face.

    The runner asks it of the imported surfaces before it classifies them,
    and the host's solid detection (``core.mesh.cad_solids``) of the regions
    of a tessellated entry, so both read the same assembly as the same
    bodies. *triangles* maps any tag to node-id triples, nodes welded.

    *groups* maps a tag to the body it came from (the runner's imported
    file). DP-6060: a body imported as several named solids is several
    surfaces, none of which holds the whole rim of the face it meets -- the
    tube's core is its two end caps, each with one of the face's two
    circles -- so the rims are then measured per body, and a body is named
    in the answer by its lowest tag.

    DP-8191. *coordinates* settles which of three pieces with one rim is the
    face. MEASURED on a duct in a duct whose walls are four squares: the two
    end caps of the core are fewer triangles than the wall between the ducts
    and were read as the face, so the outer body held the core as well. Read
    so, one of the two bodies is inside out; that face is *barred*, and the
    question asked again.

    Returns ``{sheet: (first, second)}``, the first being the body the sheet
    is wound outward from.
    """
    if groups:
        members: dict = {}
        for tag in triangles:
            members.setdefault(groups.get(tag, ('tag', tag)), []).append(tag)
        if any(len(tags) > 1 for tags in members.values()):
            merged = {min(tags): [triple for tag in sorted(tags)
                                  for triple in triangles[tag]]
                      for tags in members.values()}
            found = plan_interface_sheets(merged, coordinates=coordinates)
            answer = {}
            for sheet, owners in found.items():
                key = groups.get(sheet, ('tag', sheet))
                for tag in members[key]:
                    answer[tag] = owners
            return answer
    rims = {tag: _open_rim(triples) for tag, triples in triangles.items()}
    pairs: dict = {}
    bodies: set = set()
    for sheet in sorted(rims, key=lambda tag: (len(triangles[tag]), tag)):
        rim = rims[sheet]
        if not rim or sheet in bodies or sheet in barred:
            continue
        holders = [tag for tag in sorted(rims)
                   if tag != sheet and tag not in pairs
                   and rim.keys() <= rims[tag].keys()]
        if len(holders) != 2:
            continue

        def against(tag):
            return all(rims[tag][edge] == (rim[edge][1], rim[edge][0])
                       for edge in rim)

        def along(tag):
            return all(rims[tag][edge] == rim[edge] for edge in rim)

        first, second = holders
        if against(second) and along(first):
            first, second = second, first
        elif not (against(first) and along(second)):
            continue
        pairs[sheet] = (first, second)
        bodies.update((first, second))
    covered: dict = {}
    for sheet, owners in pairs.items():
        for owner in owners:
            covered.setdefault(owner, set()).update(rims[sheet])
    closed = {owner for owner, edges in covered.items()
              if owner not in pairs and edges == set(rims[owner])}
    found = {sheet: owners for sheet, owners in pairs.items()
             if set(owners) <= closed}
    if coordinates is None:
        return found
    if any(rim and tag not in found and tag not in closed
           for tag, rim in rims.items()):
        return _sheets_that_meet(rims, triangles, coordinates) or found
    volumes: dict = {}
    for sheet, owners in found.items():
        size = signed_volume(triangles[sheet], coordinates)
        for owner, turn in zip(owners, (1.0, -1.0)):
            if owner not in volumes:
                volumes[owner] = signed_volume(triangles[owner], coordinates)
            volumes[owner] += turn * size
    for sheet, (first, second) in found.items():
        if volumes[first] * volumes[second] < 0.0:
            return plan_interface_sheets(triangles, coordinates=coordinates,
                                         barred=barred | {sheet})
    return found


# --------------------------------------------------------------------------- #
# Containment
# --------------------------------------------------------------------------- #

def _cast(point, direction, triangles, coordinates, length_scale):
    """Parity of crossings along one ray, or ``None`` when the ray is unsafe.

    A ray that grazes an edge or a vertex counts a crossing once or twice
    depending on floating-point luck, so such a ray is discarded rather than
    trusted. The caller tries another direction.
    """
    edge_tolerance = 1e-9
    distance_tolerance = 1e-9 * length_scale
    crossings = 0
    for first, second, third in triangles:
        origin_vertex = coordinates[first]
        edge_one = _subtract(coordinates[second], origin_vertex)
        edge_two = _subtract(coordinates[third], origin_vertex)
        helper = _cross(direction, edge_two)
        determinant = _dot(edge_one, helper)
        if -1e-14 < determinant < 1e-14:
            # The ray is parallel to this triangle's plane. With a direction
            # that is not axis-aligned this is a miss, not a crossing.
            continue
        inverse = 1.0 / determinant
        offset = _subtract(point, origin_vertex)
        u = _dot(offset, helper) * inverse
        if u < -edge_tolerance or u > 1.0 + edge_tolerance:
            continue
        second_helper = _cross(offset, edge_one)
        v = _dot(direction, second_helper) * inverse
        if v < -edge_tolerance or u + v > 1.0 + edge_tolerance:
            continue
        distance = _dot(edge_two, second_helper) * inverse
        if distance < -distance_tolerance:
            continue
        on_edge = (abs(u) < edge_tolerance or abs(v) < edge_tolerance
                   or abs(u + v - 1.0) < edge_tolerance)
        if on_edge or abs(distance) < distance_tolerance:
            return None
        crossings += 1
    return bool(crossings % 2)


def point_in_shell(point, triangles, coordinates, box=None, length_scale=1.0):
    """``True`` inside, ``False`` outside, ``None`` when it cannot be decided.

    ``None`` is a real answer: it is what the caller turns into a refusal, so
    a geometry the classifier cannot read never silently meshes as something
    else.
    """
    if box is None:
        box = bounding_box(triangles, coordinates)
    margin = 1e-9 * length_scale
    for axis in range(3):
        if point[axis] < box[axis] - margin or point[axis] > box[axis + 3] + margin:
            return False
    votes = []
    for direction in RAY_DIRECTIONS:
        parity = _cast(point, direction, triangles, coordinates, length_scale)
        if parity is None:
            continue
        votes.append(parity)
        if len(votes) >= REQUIRED_VOTES:
            break
    if len(votes) < REQUIRED_VOTES:
        return None
    if all(votes):
        return True
    if not any(votes):
        return False
    return None


def _box_within(inner, outer, margin):
    for axis in range(3):
        if inner[axis] < outer[axis] - margin:
            return False
        if inner[axis + 3] > outer[axis + 3] + margin:
            return False
    return True


# --------------------------------------------------------------------------- #
# A body that stands on the wall of the body around it
# --------------------------------------------------------------------------- #

#: How many triangles of a body are asked whether another one goes round them.
ASKED = 12


def _parts(faces):
    """The faces ``[(tag, triangle)]`` in groups joined by the edges that two
    of them use."""
    held: dict = {}
    for at, (_tag, face) in enumerate(faces):
        for index in range(3):
            edge = face[index], face[(index + 1) % 3]
            held.setdefault(tuple(sorted(edge)), []).append(at)
    parent = list(range(len(faces)))

    def find(at):
        while parent[at] != at:
            parent[at] = parent[parent[at]]
            at = parent[at]
        return at

    for users in held.values():
        if len(users) == 2:
            parent[find(users[1])] = find(users[0])
    groups: dict = {}
    for at, face in enumerate(faces):
        groups.setdefault(find(at), []).append(face)
    return list(groups.values())


def _closes(faces) -> bool:
    rim: dict = {}
    for _tag, face in faces:
        for index in range(3):
            first, second = face[index], face[(index + 1) % 3]
            key, step = (((first, second), 1) if first < second
                         else ((second, first), -1))
            rim[key] = rim.get(key, 0) + step
    return not any(rim.values())


def _closed_bodies(triangles, files) -> list:
    """The closed bodies of the import as ``[(tag, triangle)]`` each: of a
    file, else of each solid in it, else the file as a whole."""
    by_file: dict = {}
    for tag in sorted(triangles):
        by_file.setdefault(str((files or {}).get(tag, tag)), []).append(tag)
    bodies = []
    for tags in by_file.values():
        solids = [[(tag, face) for face in triangles[tag]] for tag in tags]
        whole = [face for solid in solids for face in solid]
        for split in (_parts(whole),
                      [part for solid in solids for part in _parts(solid)],
                      solids,
                      [[whole[at] for at in run] for run in
                       closed_runs([face for _tag, face in whole])]
                      or [whole], [whole]):
            if all(map(_closes, split)):
                bodies.extend(split)
                break
    return bodies


def closed_runs(faces) -> list:
    """The indices of *faces* body by body, or ``[]``.

    DP-8448. Two bodies that share whole edges, equal boxes side by side, use
    those edges four times, and no walk over the edges tells whose is whose.
    A file draws one body after the other, so a body ends where all that was
    drawn since the last one closes: each edge used once each way. ``[]``
    when that leaves a rest, for one body, for a triangle drawn twice in a
    body, and for the same body drawn twice.
    """
    runs, start, rim, whole, drawn = [], 0, {}, set(), set()
    for at, face in enumerate(faces):
        key = tuple(sorted(face))
        if key in drawn:
            return []
        drawn.add(key)
        for index in range(3):
            edge = face[index], face[(index + 1) % 3]
            if edge in rim or edge in whole:
                return []
            if rim.pop(edge[::-1], None):
                whole.update((edge, edge[::-1]))
            else:
                rim[edge] = True
        if not rim:
            runs.append((frozenset(drawn), range(start, at + 1)))
            start, whole, drawn = at + 1, set(), set()
    if rim or len({faces for faces, _run in runs}) != len(runs):
        return []
    return [run for _faces, run in runs] if len(runs) > 1 else []


def body_of_each(bodies) -> dict:
    """``{surface: body}`` of :meth:`BodiesWithin.all`, for the surfaces that
    are of one body only."""
    found: dict = {}
    for at, (_size, _faces, _box, tags) in enumerate(bodies):
        for tag in tags:
            found.setdefault(tag, []).append(f'body {at + 1}')
    return {tag: held[0] for tag, held in found.items() if len(held) == 1}


def bodies_of_a_solid(faces) -> list:
    """The closed bodies one solid of an STL draws, or ``[]`` for one."""
    parts = _parts([(0, face) for face in faces])
    if len(parts) > 1 and all(map(_closes, parts)):
        return [[face for _tag, face in part] for part in parts]
    return [[faces[at] for at in run] for run in closed_runs(faces)]


class BodiesWithin:
    """Whether a body of one surface lies in a body of another (DP-8410).

    A wall of one that lies on a wall of the other and faces the same way is
    a wall both have only then: the end faces of a bar and of the sleeve round
    it lie in one plane too. Asked a little way in from the faces of the
    smaller body, so that one whose round wall has other facets is within as
    well. Nothing is read before the first question.
    """

    def __init__(self, triangles, coordinates, files=None):
        self.triangles, self.coordinates = dict(triangles), coordinates
        self.files = files
        self.bodies, self.known = None, {}

    def all(self) -> list:
        """``[(volume, triangles, box, tags)]`` of the closed bodies."""
        if self.bodies is None:
            self.bodies = []
            for body in _closed_bodies(self.triangles, self.files):
                faces = [face for _tag, face in body]
                self.bodies.append((
                    signed_volume(faces, self.coordinates), faces,
                    bounding_box(faces, self.coordinates),
                    {tag for tag, _face in body}))
        return self.bodies

    def __call__(self, one, two) -> bool:
        self.all()
        return any(self._within(first, second)
                   for first, body in enumerate(self.bodies) if one in body[3]
                   for second, other in enumerate(self.bodies)
                   if first != second and two in other[3])

    def _within(self, first, second):
        inner, outer = sorted((first, second),
                              key=lambda at: abs(self.bodies[at][0]))
        if (inner, outer) not in self.known:
            self.known[inner, outer] = self._asked(self.bodies[inner],
                                                   self.bodies[outer])
        return self.known[inner, outer]

    def _asked(self, inner, outer) -> bool:
        size, faces, box, _tags = inner
        scale = math.dist(box[:3], box[3:]) or 1.0
        reach = max(math.dist(outer[2][:3], outer[2][3:]), scale)
        answers = set()
        for face in faces[::max(1, len(faces) // ASKED)]:
            a, b, c = (self.coordinates[node] for node in face)
            normal = _cross(_subtract(b, a), _subtract(c, a))
            length = math.sqrt(_dot(normal, normal))
            if not length:
                continue
            turn = (-1.0 if size > 0.0 else 1.0) / length
            step = 0.02 * scale
            for _halved in range(6):
                point = tuple((a[axis] + b[axis] + c[axis]) / 3.0
                              + step * turn * normal[axis]
                              for axis in range(3))
                if point_in_shell(point, faces, self.coordinates, box=box,
                                  length_scale=scale):
                    answers.add(point_in_shell(
                        point, outer[1], self.coordinates, box=outer[2],
                        length_scale=reach))
                    break
                step *= 0.5
        return True in answers and False not in answers


def _turned(face):
    """A triangle from its smallest node on, its winding kept."""
    at = face.index(min(face))
    return face[at:] + face[:at]


def cut_out_flush_bodies(triangles, coordinates, files=None) -> dict | None:
    """Give the walls a body stands on, from the inside, to that body alone.

    DP-8410. A bed from wall to wall of a hall, or a block on its floor, is
    drawn closed, and so is the hall: the two draw the area it stands on both,
    facing the same way. The two walls crossed each other and the mesher
    refused them. What is meshed around the body is the hall without it, which
    is bounded by the rest of the hall's walls and by the body's other faces
    from their other side.

    *triangles* is ``{tag: [(a, b, c)]}`` where the common area is drawn alike
    (:mod:`common_walls`), *files* the file of each tag. Returns ``None``
    where no body stands on another's wall, or a dict:

    ``triangles``
        ``{tag: [(a, b, c)]}`` of the surfaces that lost some;
    ``between``
        ``{(tag, tag): [(a, b, c)]}``: the faces of the inner body, in its
        winding, that bound the space around it as well, which is of the body
        with the second tag;
    ``flush``
        ``{(tag, (tag, ...)): [(a, b, c)]}``: the area stood on, of the body
        with the first tag, that the surfaces of the others were on too;
    ``bodies``
        the tags of every body something was cut out of.
    """
    tags_of: dict = {}
    for tag in triangles:
        for face in triangles[tag]:
            tags_of.setdefault(_turned(tuple(face)), set()).add(tag)
    if not any(len(tags) > 1 for tags in tags_of.values()):
        return None
    bodies = []
    for faces in _closed_bodies(triangles, files):
        size = signed_volume([face for _tag, face in faces], coordinates)
        if size > 0.0:
            bodies.append((size, {_turned(tuple(face)): tag
                                  for tag, face in faces}))
    bodies = [held for _size, held in sorted(
        bodies, key=lambda item: item[0])]              # the smallest first
    holders: dict = {}
    for at, held in enumerate(bodies):
        for face in held:
            holders.setdefault(face, []).append(at)
    touching: dict = {}
    for face, held in holders.items():
        for one in held:
            for other in (*held, *holders.get(_turned(face[::-1]), ())):
                if one != other:
                    touching.setdefault(one, set()).add(other)

    def group(start):
        found, todo = {start}, [start]
        while todo:
            for other in touching.get(todo.pop(), ()):
                if other not in found:
                    found.add(other)
                    todo.append(other)
        return found

    def goes_round(outer, inner):
        around = bodies[outer]
        box = bounding_box(list(around), coordinates)
        scale = max(box[axis + 3] - box[axis] for axis in range(3)) or 1.0
        own = [face for face in bodies[inner] if face not in around
               and _turned(face[::-1]) not in around]
        answers = set()
        for face in own[::max(1, len(own) // ASKED)]:
            centre = tuple(sum(coordinates[node][axis] for node in face) / 3.0
                           for axis in range(3))
            answers.add(point_in_shell(centre, list(around), coordinates,
                                       box=box, length_scale=scale))
        return answers == {True}

    parent = {}
    for at in sorted(touching):
        parent[at] = next((outer for outer in sorted(group(at)) if outer > at
                           and goes_round(outer, at)), None)
    cut = {parent[at] for held in holders.values() for at in held[:-1]
           if parent.get(at) in held}
    if not cut:
        return None
    gone, between, flush = set(), {}, {}
    for face, held in holders.items():
        inner = held[0]
        if not all(parent[one] == other for one, other in zip(held, held[1:])
                   ) or (len(held) > 1 and not set(held[1:]) <= cut):
            continue                # not one inside the other: left as drawn
        tag = bodies[inner][face]
        around = parent.get(held[-1])
        met = holders.get(_turned(face[::-1]))
        if len(held) > 1:
            gone.update((bodies[at][face], face) for at in held[1:])
        if around in cut and not met:
            outer = bodies[around]
            between.setdefault((tag, min(outer.values())), []).append(face)
            gone.add((tag, face))
        elif len(held) > 1 and not met:
            flush.setdefault((tag, tuple(sorted(
                {bodies[at][face] for at in held[1:]}))), []).append(face)
            gone.add((tag, face))
    lost = {tag for tag, _face in gone}
    return {'triangles': {tag: [tuple(face) for face in triangles[tag]
                                if (tag, _turned(tuple(face))) not in gone]
                          for tag in lost},
            'between': between, 'flush': flush,
            'bodies': [frozenset(bodies[at].values()) for at in sorted(cut)]}


# --------------------------------------------------------------------------- #
# Shells and the volumes they make
# --------------------------------------------------------------------------- #

@dataclass
class Shell:
    """One closed (or refused) shell of a tessellated import."""

    name: str
    source: str
    surfaces: tuple
    closed: bool
    free_edge_count: int
    box: tuple
    volume: float
    triangle_count: int
    reference_point: tuple
    #: DP-368. :attr:`free_edge_count` split by which way the edge failed:
    #: used by one triangle, and used by more than two. They sum to it.
    open_edge_count: int = 0
    shared_edge_count: int = 0
    #: DP-400. Shared edges both of whose triangles traverse them the same
    #: way. Nonzero means the shell is wound two ways at once, and the one
    #: winding the runner records for it is a fiction for some of its faces.
    disagreeing_edge_count: int = 0
    parent: str = ''
    depth: int = 0
    role: str = FLUID
    role_source: str = 'nesting'
    volume_tag: int = 0

    @property
    def orientation(self) -> str:
        return 'outward' if self.volume >= 0.0 else 'inward'

    def to_dict(self) -> dict:
        return {
            'name': self.name,
            'source': self.source,
            'closed': self.closed,
            'parent': self.parent or None,
            'role': self.role,
            'roleSource': self.role_source,
            'volume': self.volume_tag or None,
            'depth': self.depth,
            'surfaces': list(self.surfaces),
            'orientation': self.orientation,
            'windingDisagreements': self.disagreeing_edge_count,
            'enclosedVolume': self.volume,
            'triangles': self.triangle_count,
            'boundingBox': list(self.box),
        }


@dataclass
class VolumePlan:
    """One volume to build: an outer shell and the shells that hole it."""

    name: str
    role: str
    outer: tuple
    voids: tuple = ()
    void_names: tuple = ()


@dataclass
class Topology:
    shells: tuple = ()
    volumes: tuple = ()
    domain: str = ''
    warnings: tuple = ()
    calculation_version: str = field(default=CALCULATION_VERSION)

    def shell(self, name):
        for item in self.shells:
            if item.name == name:
                return item
        raise KeyError(name)

    def to_list(self) -> list:
        return [item.to_dict() for item in self.shells]


def _shell_names(groups, sources):
    """Stable names: the source stem, numbered when one file holds several."""
    labels = []
    for surfaces in groups:
        owned = sorted({str(sources.get(tag) or '') for tag in surfaces})
        stems = []
        for item in owned:
            if not item:
                continue
            stem = item.replace('\\', '/').rsplit('/', 1)[-1]
            stems.append(stem.rsplit('.', 1)[0] if '.' in stem else stem)
        labels.append(('+'.join(stems) or 'shell',
                       '+'.join(item for item in owned if item)))
    counts: dict = {}
    for label, _source in labels:
        counts[label] = counts.get(label, 0) + 1
    seen: dict = {}
    names = []
    for label, _source in labels:
        if counts[label] == 1:
            names.append(label)
            continue
        seen[label] = seen.get(label, 0) + 1
        names.append(f'{label}#{seen[label]}')
    return names, [source for _label, source in labels]


def build_shells(surfaces, triangles, coordinates, sources=None, bodies=None):
    """Split the triangulation into shells and measure each one."""
    sources = dict(sources or {})
    surfaces = [tag for tag in surfaces]
    groups = group_by_connectivity(surfaces, triangles)
    # DP-456. A conformal assembly arrives here as one group; put it back.
    groups = [part for members in groups
              for part in (split_conjugate_assembly(members, triangles,
                                                    sources, bodies)
                           or (tuple(members),))]
    # DP-8410. What a bed from wall to wall leaves of a hall is two shells,
    # and the bed between them made the three one group.
    groups = [piece for part in groups for piece in _apart(part, triangles)]

    measured = []
    for members in groups:
        owned = [triangle for tag in members for triangle in triangles.get(tag, ())]
        if not owned:
            continue
        box = bounding_box(owned, coordinates)
        span = max(box[axis + 3] - box[axis] for axis in range(3)) or 1.0
        loose = free_edges(owned)
        census = closure_census(owned)
        first = owned[0]
        centre = tuple(
            sum(coordinates[node][axis] for node in first) / 3.0
            for axis in range(3))
        measured.append({
            'surfaces': members, 'triangles': owned, 'box': box, 'span': span,
            'free': loose, 'volume': signed_volume(owned, coordinates),
            'reference': centre, 'census': census,
            'disagreements': winding_disagreements(owned),
        })

    # Largest first, then by corner, so the numbering does not depend on the
    # order Gmsh happened to hand back its surfaces.
    measured.sort(key=lambda item: (-abs(item['volume']), item['box']))
    names, labels = _shell_names([item['surfaces'] for item in measured],
                                 sources)
    shells = []
    for index, item in enumerate(measured):
        shells.append(Shell(
            name=names[index], source=labels[index],
            surfaces=item['surfaces'], closed=not item['free'],
            free_edge_count=len(item['free']), box=item['box'],
            volume=item['volume'], triangle_count=len(item['triangles']),
            reference_point=item['reference'],
            open_edge_count=item['census'][0],
            shared_edge_count=item['census'][1],
            disagreeing_edge_count=item['disagreements']))
    return shells, {name: item['triangles']
                    for name, item in zip(names, measured)}


def _not_closed(shell) -> str:
    """Why this shell bounds no volume, in the terms it was measured in.

    DP-368. The sentence this replaces said every one of the edges belonged
    to one triangle instead of two. On `annulus_shell` -- 512 triangles, the
    inner r=0.06 wall drawn once for each of the two volumes that share it --
    all 168 of them belong to *four*, and none to one, so the count was right
    and the cause was the opposite of what was measured. The repair it then
    asked for, filling the surface, cannot change a number that no hole
    contributes to; what removes those 168 is dropping the 84 duplicated
    triangles, which is a different button on a different tab.

    This is DP-366's finding in the second place it is spelled: the readiness
    page graded the same geometry on boundary edges alone and called its
    surface closed. That one is now a census, and so is this one.
    """
    holes, shared = shell.open_edge_count, shell.shared_edge_count
    if holes and shared:
        census = (f'{count_text(holes, "edge")} '
                  f'{agreeing(holes, "belongs", "belong")} to one triangle '
                  f'and {count_text(shared, "edge")} to more than two, '
                  'instead of two each')
    elif shared:
        census = (f'{count_text(shared, "edge")} '
                  f'{agreeing(shared, "belongs", "belong")} to more than two '
                  'triangles instead of two')
    elif holes:
        census = (f'{count_text(holes, "edge")} '
                  f'{agreeing(holes, "belongs", "belong")} to one triangle '
                  'instead of two')
    else:  # A closed shell never reaches here; say so rather than nothing.
        census = (f'{count_text(shell.free_edge_count, "edge")} '
                  f'{agreeing(shell.free_edge_count, "is", "are")} not shared '
                  'by exactly two triangles')
    repair = ('Fill the holes' if holes and not shared else
              'Remove the duplicated and folded triangles'
              if shared and not holes else 'Repair the surface')
    return (f'shell {shell.name!r} from {shell.source or "the import"} is not '
            f'closed: {census}, so it cannot bound a volume. {repair} on the '
            'Repair tab, or remove the surface from the geometry.')


def _not_wound(shell) -> str:
    """Why this shell has no single winding, and which button repairs it.

    DP-400. The refusal is here rather than at the boundary layer because the
    reading the layer needs is taken here: the runner records one winding for
    the whole shell from the sign of its enclosed volume, and every later
    answer that names a normal -- the manifest's ``orientation``, the void
    side of a hole, the direction ``extrudeBoundaryLayer`` follows -- is built
    on it. A shell wound two ways at once makes that one answer wrong for some
    of its faces, and the run cannot say which without asking the question
    that has just been asked.
    """
    disagreements = shell.disagreeing_edge_count
    return (f'shell {shell.name!r} from {shell.source or "the import"} is '
            f'closed but wound two ways at once: '
            f'{count_text(disagreements, "edge")} shared by two triangles '
            f'{agreeing(disagreements, "is", "are")} traversed the same way '
            'by both of them, so some of its faces point out of the solid and '
            'the rest point into it. One winding is recorded for the whole '
            'shell and the boundary layer follows it, so the layer would grow '
            'into the solid wherever the two disagree. Run "Point every '
            'triangle the same way" on the Repair tab, which settles this '
            'without changing the geometry, or remove the surface.')


#: CHT1. How many more of the inner shell's own triangles are asked when
#: its first one lies on the outer shell.
REFERENCE_CANDIDATES = 12


def _triangle_key(triangle, coordinates, tolerance):
    return tuple(sorted(tuple(round(value / tolerance)
                              for value in coordinates[node])
                        for node in triangle))


def _contained(inner, outer, owned_triangles, coordinates, scale):
    """Whether *inner* lies in *outer*: ``True``, ``False`` or ``None``.

    CHT1. The question was put at one point, the centre of the inner shell's
    first triangle. A conformal assembly -- the hot fluid, the pipe wall and
    the cold fluid of a conjugate case, one closed STL each -- shares its
    walls, and that first triangle lay on the r = 10 mm wall both the hot
    fluid and the pipe are bounded by: the point was on the pipe's surface,
    no ray could be trusted, and three shells that nest perfectly well were
    refused as touching. When the first point cannot be decided, the centres
    of up to `REFERENCE_CANDIDATES` of the inner shell's triangles that are
    not also the outer shell's are asked; every one that is decided must
    agree, and one that disagrees means the two surfaces cross.
    """
    target = owned_triangles[outer.name]
    verdict = point_in_shell(inner.reference_point, target, coordinates,
                             box=outer.box, length_scale=scale)
    if verdict is not None:
        return verdict
    tolerance = 1e-9 * scale
    shared = {_triangle_key(triangle, coordinates, tolerance)
              for triangle in target}
    own = [triangle for triangle in owned_triangles.get(inner.name, ())
           if _triangle_key(triangle, coordinates, tolerance) not in shared]
    if not own:
        return None
    step = max(1, len(own) // REFERENCE_CANDIDATES)
    verdicts = set()
    for triangle in own[::step][:REFERENCE_CANDIDATES]:
        centre = tuple(sum(coordinates[node][axis] for node in triangle) / 3.0
                       for axis in range(3))
        answer = point_in_shell(centre, target, coordinates, box=outer.box,
                                length_scale=scale)
        if answer is not None:
            verdicts.add(answer)
    if len(verdicts) != 1:
        return None
    return verdicts.pop()


def nest_shells(shells, owned_triangles, coordinates):
    """Set ``parent`` and ``depth`` from containment, refusing what it cannot read."""
    for shell in shells:
        if not shell.closed:
            raise ShellTopologyError(_not_closed(shell))
        if shell.disagreeing_edge_count:
            raise ShellTopologyError(_not_wound(shell))

    containers: dict = {shell.name: [] for shell in shells}
    for inner in shells:
        for outer in shells:
            if inner is outer:
                continue
            scale = max(outer.box[axis + 3] - outer.box[axis]
                        for axis in range(3)) or 1.0
            if not _box_within(inner.box, outer.box, 1e-9 * scale):
                continue
            verdict = _contained(inner, outer, owned_triangles, coordinates,
                                 scale)
            if verdict is None:
                raise ShellTopologyError(
                    f'cannot decide whether shell {inner.name!r} from '
                    f'{inner.source or "the import"} lies inside shell '
                    f'{outer.name!r} from {outer.source or "the import"}: the '
                    'two surfaces touch or intersect. Where they touch, draw '
                    'the wall they share with the same triangles in both, or '
                    'import the bodies as solids of one STEP file; where they '
                    'cut into each other, move them apart.')
            if verdict:
                containers[inner.name].append(outer)

    by_name = {shell.name: shell for shell in shells}
    for shell in shells:
        enclosing = containers[shell.name]
        shell.depth = len(enclosing)
        if enclosing:
            innermost = min(enclosing, key=lambda item: abs(item.volume))
            shell.parent = innermost.name
        else:
            shell.parent = ''
    # A parent must itself be one level shallower; anything else means the
    # shells interleave rather than nest, and guessing a tree from that is how
    # a body becomes a hole in nothing.
    for shell in shells:
        if shell.parent and by_name[shell.parent].depth != shell.depth - 1:
            raise ShellTopologyError(
                f'shell {shell.name!r} from {shell.source or "the import"} '
                'does not nest: it is enclosed by shells that do not enclose '
                'one another. Separate the bodies, or supply them as one '
                'closed shell each.')
    return shells


def _own_shells(shells, name) -> list:
    """The shells of the source file *name* with no other of its shells
    around them (a file of several is numbered ``name#1``, ``name#2``)."""
    own = {shell.name: shell for shell in shells
           if shell.name == name or shell.name.startswith(f'{name}#')}
    by_name = {shell.name: shell for shell in shells}

    def enclosed(shell):
        while shell.parent:
            if shell.parent in own:
                return True
            shell = by_name[shell.parent]
        return False
    return [shell for shell in own.values() if not enclosed(shell)]


def _nesting_roles(shells, zones=()):
    """The role each shell has by where it lies, outermost first.

    DP-8034. A body that is a cell zone (*zones*: its shells) is meshed, so
    what lies in it is a hole, as in the fluid around it. MEASURED: with the
    roles alternating by depth alone the rotor inside a zone was meshed as a
    volume of its own.
    """
    roles: dict = {}
    for shell in sorted(shells, key=lambda item: item.depth):
        hole = roles.get(shell.parent) == FLUID and shell.name not in zones
        roles[shell.name] = VOID if hole else FLUID
    return roles


def apply_roles(shells, roles=None, seed=None, owned_triangles=None,
                coordinates=None, zones=()):
    """Give every shell a role, and say where the role came from.

    Without any job input the roles alternate with depth, which reproduces the
    behaviour a single closed shell always had. A seed names the domain, and a
    declared role overrules both. *zones* names the source files that are a
    cell zone of the volume around them: every outermost shell of one is.
    """
    warnings = []
    zones = {str(name): _own_shells(shells, str(name)) for name in zones or ()}
    held = {shell.name for own in zones.values() for shell in own}
    nested = _nesting_roles(shells, held)
    for shell in shells:
        shell.role = nested[shell.name]
        shell.role_source = 'nesting'

    domain = ''
    if seed is not None:
        candidates = []
        for shell in shells:
            scale = max(shell.box[axis + 3] - shell.box[axis]
                        for axis in range(3)) or 1.0
            verdict = point_in_shell(
                tuple(float(value) for value in seed),
                owned_triangles[shell.name], coordinates, box=shell.box,
                length_scale=scale)
            if verdict is None:
                raise ShellTopologyError(
                    f'cannot decide whether the seed point {tuple(seed)!r} '
                    f'lies inside shell {shell.name!r} from '
                    f'{shell.source or "the import"}: the point sits on the '
                    'surface. Move the seed into open space.')
            if verdict:
                candidates.append(shell)
        if not candidates:
            raise ShellTopologyError(
                f'the seed point {tuple(seed)!r} is outside every shell of '
                'the geometry, so it names no volume to mesh.')
        innermost = min(candidates, key=lambda item: abs(item.volume))
        domain = innermost.name
        if innermost.role != FLUID:
            innermost.role = FLUID
        innermost.role_source = 'seed'

    for name, role in dict(roles or {}).items():
        role = str(role).strip().lower()
        if role not in ROLES:
            raise ShellTopologyError(
                f'shell role {role!r} for {name!r} is not one of '
                + ', '.join(ROLES))
        if zones.get(name):
            for shell in zones[name]:
                shell.role = role
                shell.role_source = 'declared'
            continue
        named = ([shell for shell in shells if shell.name == name]
                 or _own_shells(shells, name))
        for shell in named:
            shell.role = role
            shell.role_source = 'declared'
        if not named:
            warnings.append(
                f'shellRoles names {name!r}, which is not a shell of this '
                'geometry; the shells are '
                + names_text(repr(item.name) for item in shells))
    return tuple(warnings), domain


def plan_volumes(shells):
    """One volume per shell that is not purely a void, holed by its children."""
    children: dict = {shell.name: [] for shell in shells}
    for shell in shells:
        if shell.parent:
            children[shell.parent].append(shell)
    plans = []
    for shell in shells:
        if shell.role == VOID:
            continue
        inner = sorted(children[shell.name], key=lambda item: item.name)
        plans.append(VolumePlan(
            name=shell.name, role=shell.role, outer=tuple(shell.surfaces),
            voids=tuple(tuple(item.surfaces) for item in inner),
            void_names=tuple(item.name for item in inner)))
    if not plans:
        raise ShellTopologyError(
            'every shell of the geometry is declared a void, so there is '
            'nothing to mesh')
    return plans


def resolve_topology(surfaces, triangles, coordinates, sources=None,
                     roles=None, seed=None, zones=(),
                     bodies=None) -> Topology:
    """Shells, their nesting, their roles, and the volumes to build.

    ``triangles`` maps a surface tag to its oriented node triples and
    ``coordinates`` maps a node to its position; both are exactly what a
    discrete Gmsh model holds after ``classifySurfaces``/``createGeometry``,
    and both are equally easy to read straight out of an STL, which is how the
    classification is tested without a Gmsh runtime.
    """
    shells, owned = build_shells(surfaces, triangles, coordinates, sources,
                                 bodies)
    if not shells:
        raise ShellTopologyError(
            'the tessellated import produced no triangles to classify')
    nest_shells(shells, owned, coordinates)
    warnings, domain = apply_roles(shells, roles, seed, owned, coordinates,
                                   zones)
    plans = plan_volumes(shells)
    return Topology(shells=tuple(shells), volumes=tuple(plans), domain=domain,
                    warnings=warnings)
