#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""What the imported surfaces are: domains, bodies, voids -- or nothing at all.

Plan 31 CP-04 (closure C31-06). The shell classifier that Plan 30 WP-06a wrote
lives beside the Gmsh runner and only ever ran *inside* a Gmsh job, in WSL,
after the user had pressed Mesh. Three consequences were measured on this
worktree before this module existed:

* a preparation built from an open surface -- one that cannot bound a volume
  at all -- succeeded silently. ``_ensure_prepared_geometry`` materialises a
  revision with ``{'decision': 'as_is'}`` and never reads a readiness report,
  so the acknowledgement that ``geometry.preparation.decide`` demands for
  risky geometry was never asked for on the automatic route both engines take;
* the only thing the user was told about a multi-shell import was the
  ``small_fragments`` line, "N disconnected shell(s)", which does not say
  whether those shells become N domains, one domain with N-1 voids, or a
  refusal;
* the two engines then disagreed about it. Gmsh refuses an open shell by name
  in the runner; snappyHexMesh writes its dictionaries and meshes whatever the
  seed happens to reach.

This module runs the *same* classifier on the host, before either engine is
launched, so both get one answer and the user is given it in words. It is
deliberately a thin adapter: the geometry is decided in
``src/resources/gmsh/shell_topology.py`` and nothing is reimplemented here.
"""
from __future__ import annotations

import struct
from pathlib import Path

from foammesh.core.geometry import surface_work
from foammesh.core.quantities import agreeing, count_text
from foammesh.support import resource_module

#: Version of the report this module writes, independent of the classifier's
#: own ``calculation_version``.
SCHEMA_VERSION = 1

#: Suffixes this module can classify. CAD is not among them on purpose: a CAD
#: solid states its own closed shells and Gmsh imports it natively, so there
#: is nothing to infer from a triangulation.
TESSELLATED_SUFFIXES = ('.stl', '.obj')


class DomainTopologyError(ValueError):
    """The geometry cannot yield a domain, and the message names the shell."""


def _classifier():
    """The runner's shell classifier, loaded from the resource tree.

    One implementation for both engines: importing it rather than restating
    it is the whole point, since a second copy is how the host and the runner
    would come to disagree about the same file.
    """
    return resource_module.load('foammesh._shell_topology',
                                'gmsh/shell_topology.py')


# --------------------------------------------------------------------------- #
# Reading triangles the way ``gmsh.merge`` + ``removeDuplicateNodes`` do
# --------------------------------------------------------------------------- #

class _Welder:
    """Vertex welding on rounded coordinates, as the runner's Gmsh does."""

    def __init__(self):
        self.nodes: dict = {}
        self.coordinates: dict = {}

    def __call__(self, point) -> int:
        key = tuple(round(float(value), 9) + 0.0 for value in point)
        if key not in self.nodes:
            self.nodes[key] = len(self.nodes) + 1
            self.coordinates[self.nodes[key]] = key
        return self.nodes[key]


def _read_ascii_stl(text, welder, surfaces, triangles, sources, path):
    tag = None
    corners: list = []
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        keyword = words[0].lower()                              # DP-9503
        if keyword == 'solid':
            tag = len(surfaces) + 1
            surfaces.append(tag)
            triangles[tag] = []
            sources[tag] = str(path)
        elif keyword == 'vertex' and tag is not None:
            corners.append(welder(words[1:4]))
        elif keyword == 'endfacet' and tag is not None:
            if len(corners) == 3:
                triangles[tag].append(tuple(corners))
            corners = []


def _read_binary_stl(data, welder, surfaces, triangles, sources, path):
    """A binary STL is one unnamed solid: its shells come from connectivity.

    CP-04 step 6 asks for binary STL to be verified rather than assumed. The
    format carries no solid names at all, so every triangle lands on one
    surface and ``group_by_connectivity`` does the splitting -- which is the
    same answer an ASCII file with one ``solid`` block gets.

    DP-421. An empty ASCII STL reaches here: a ``solid``/``endsolid`` pair
    with no facets between them does not put the word ``facet`` in the first
    2048 bytes, so the sniff above sends it down the binary branch, where it
    is too short to hold the 80-byte header and the facet count and used to
    raise ``struct.error`` out of the reader. An import holding no triangles
    is a measurement the callers already state in words, so it returns empty.

    Only for a file that says ``solid``, though. A short file that says
    nothing of the kind is junk, and a reader that swallowed it would report
    an empty tessellation where the callers need to hear `unreadable` -- the
    difference between "this model has no faces" and "this is not a model".
    """
    if len(data) < 84:
        if data[:5].lower() == b'solid':
            return
        raise ValueError(
            f'{path} is {len(data)} bytes, too short to be a binary STL and '
            f'not an ASCII one either')
    count = struct.unpack('<I', data[80:84])[0]
    tag = len(surfaces) + 1
    surfaces.append(tag)
    triangles[tag] = []
    sources[tag] = str(path)
    offset = 84
    for _index in range(count):
        if offset + 50 > len(data):
            break
        values = struct.unpack('<12fH', data[offset:offset + 50])
        corners = [welder(values[3:6]), welder(values[6:9]),
                   welder(values[9:12])]
        triangles[tag].append(tuple(corners))
        offset += 50


def _read_obj(text, welder, surfaces, triangles, sources, path):
    """``g``/``o`` groups are surfaces; a file with none is one surface."""
    local: list = []
    tag = None
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        keyword = words[0]
        if keyword == 'v':
            local.append(welder(words[1:4]))
        elif keyword in ('g', 'o'):
            tag = len(surfaces) + 1
            surfaces.append(tag)
            triangles[tag] = []
            sources[tag] = str(path)
        elif keyword == 'f':
            if tag is None:
                tag = len(surfaces) + 1
                surfaces.append(tag)
                triangles[tag] = []
                sources[tag] = str(path)
            indices = []
            for token in words[1:]:
                first = token.split('/')[0]
                value = int(first)
                indices.append(local[value - 1] if value > 0
                               else local[len(local) + value])
            for corner in range(1, len(indices) - 1):
                triangles[tag].append(
                    (indices[0], indices[corner], indices[corner + 1]))
    for tag in list(triangles):
        if not triangles[tag]:
            surfaces.remove(tag)
            del triangles[tag]
            sources.pop(tag, None)


def _split_into_components(surfaces, triangles, sources):
    """One surface per connected patch of triangles.

    MEASURED, and the reason this exists: the classifier groups *surfaces*
    into shells and never splits one, because inside a Gmsh job
    ``classifySurfaces`` has already cut the merged triangulation up before it
    is asked. A file format that declares no surfaces at all -- a binary STL,
    which has nowhere to put a name -- therefore arrives as a single surface,
    and two disconnected cubes in one binary STL were classified as 1 shell /
    1 domain against the 2 shells / 2 domains the identical ASCII file gives.
    Splitting on shared edges here is what ``classifySurfaces`` plus the
    classifier's own regrouping amount to, so both readings agree.
    """
    out_surfaces: list = []
    out_triangles: dict = {}
    out_sources: dict = {}
    for tag in surfaces:
        owned = triangles.get(tag, ())
        if not owned:
            continue
        parent = {}

        def find(node):
            while parent[node] != node:
                parent[node] = parent[parent[node]]
                node = parent[node]
            return node

        for triangle in owned:
            for node in triangle:
                parent.setdefault(node, node)
            first = find(triangle[0])
            for node in triangle[1:]:
                parent[find(node)] = first
        buckets: dict = {}
        for triangle in owned:
            buckets.setdefault(find(triangle[0]), []).append(triangle)
        # Sorted so the numbering does not depend on dictionary order.
        for _key, group in sorted(buckets.items()):
            fresh = len(out_surfaces) + 1
            out_surfaces.append(fresh)
            out_triangles[fresh] = group
            out_sources[fresh] = sources.get(tag, '')
    return out_surfaces, out_triangles, out_sources


def read_tessellation(paths, *, labels=None, owners=None):
    """``(surfaces, triangles, coordinates, sources)`` for the classifier.

    ASCII and binary STL and OBJ, welded exactly as the runner welds them, so
    a one-file and a two-file form of the same geometry are asked the same
    question on the host as they are in the job.

    *labels* renames a path for the purpose of naming shells. Shell names are
    taken from the source file's stem, and the file the host classifies is the
    stored artifact -- ``...\\geometry\\<uuid>\\rev1.stl``. MEASURED without
    this: importing ``open_box.stl`` and asking why it will not mesh answered
    "shell 'rev1' ... is not closed", naming an internal revision file the
    user has never seen instead of the geometry they picked.

    *owners* names the body each file's surfaces belong to: one name for the
    file, or a list with one name per surface in the file's order (DP-7693).
    """
    labels = {str(key): str(value) for key, value in (labels or {}).items()}
    welder = _Welder()
    surfaces: list = []
    triangles: dict = {}
    sources: dict = {}
    for item in paths:
        surface_work.check()
        path = Path(item)
        data = path.read_bytes()
        suffix = path.suffix.lower()
        named = labels.get(str(path), str(path))
        already = len(surfaces)
        if suffix == '.obj':
            _read_obj(data.decode('utf-8', 'replace'), welder, surfaces,
                      triangles, sources, named)
        elif data[:5].lower() == b'solid' and b'facet' in data[:2048].lower():
            _read_ascii_stl(data.decode('ascii', 'replace'), welder, surfaces,
                            triangles, sources, named)
        else:
            _read_binary_stl(data, welder, surfaces, triangles, sources, named)
        owner = (owners or {}).get(str(item))
        for position, tag in enumerate(surfaces[already:] if owner else ()):
            sources[tag] = (owner if isinstance(owner, str)
                            else owner[position])
    surfaces, triangles, sources = _split_into_components(
        surfaces, triangles, sources)
    return surfaces, triangles, welder.coordinates, sources


# --------------------------------------------------------------------------- #
# Regions that share a face (DP-860)
# --------------------------------------------------------------------------- #

def _sub(left, right):
    return (left[0] - right[0], left[1] - right[1], left[2] - right[2])


def _crossed(left, right):
    return (left[1] * right[2] - left[2] * right[1],
            left[2] * right[0] - left[0] * right[2],
            left[0] * right[1] - left[1] * right[0])


def _dotted(left, right):
    return left[0] * right[0] + left[1] * right[1] + left[2] * right[2]


def _edge_key(first, second):
    return (first, second) if first <= second else (second, first)


def _oriented_volume(triangles, coordinates) -> float:
    total = 0.0
    for first, second, third in triangles:
        total += _dotted(coordinates[first],
                         _crossed(coordinates[second], coordinates[third]))
    return total / 6.0


def _is_flat(triangles, volume, coordinates, accuracy) -> bool:
    """Whether a closed surface of this *volume* has nothing inside it."""
    nodes = {node for triangle in triangles for node in triangle}
    spans = [max(values) - min(values)
             for values in zip(*(coordinates[node] for node in nodes))]
    return abs(volume) <= accuracy * max(spans) ** 2


def shared_face_regions(triangles, coordinates, *, touching=False):
    """The closed regions a surface with shared faces bounds, or ``None``.

    DP-860. A multi-region STL -- a CHT jacket around a pipe, two ducts one
    inside the other, two chambers either side of a baffle -- carries the
    face the regions share either once or once per region. Either way the
    edges on that face are used by more than two triangles, the connected
    surface is one component, and the closure test (every edge used by
    exactly two triangles) refused all four committed fixtures as "not
    closed" although snappyHexMesh, forced past the gate, meshed each into
    exactly the regions detection proposed.

    The question is not whether the union closes but whether every region it
    bounds does. This answers it the way a volume mesher reads the surface:
    a coincident copy of a triangle is one face, and around every edge the
    faces are ordered by angle, so the space on one side of a face continues,
    across each of its edges, onto the angularly next face. Walking that
    relation partitions the two sides of every face into cells, and each cell
    comes back as its own shell -- closed by construction, every edge used
    exactly twice.

    Two bodies can also touch without the same triangles: a large face and
    the two smaller ones of its neighbours, or one face cut along the other
    diagonal. About an edge they have in common the two faces are at the same
    angle. With *touching* the winding says which is which: each looks out of
    its own body at the other, with nothing between them, and each stays the
    wall of its own body only.

    ``None`` unless the answer is two or more bounded regions: an edge used
    by one triangle (a hole or a free fin), a face with the same region on
    both sides (a fin), two faces at the same angle about an edge (folded
    sheets; with *touching*, those that are not two bodies), a degenerate
    face, or a surface that bounds one region only.
    Each of those is left to the ordinary refusal, which names it in the
    terms it was measured in. Genuinely open surfaces are therefore still
    refused.

    Returns ``(regions, shared)``: one triangle list per bounded region, its
    faces not shared with another region listed first (the classifier takes
    its containment reference point from the first triangle, and a point on a
    shared face lies on both regions), and the number of faces shared.
    """
    import math

    faces, seen = [], set()
    for triangle in triangles:
        key = tuple(sorted(triangle))
        if len(set(key)) < 3 or key in seen:
            if len(set(key)) < 3:
                return None
            continue
        seen.add(key)
        faces.append(tuple(triangle))
    if len(faces) < 4:
        return None

    around: dict = {}
    for index, face in enumerate(faces):
        for corner in range(3):
            key = _edge_key(face[corner], face[(corner + 1) % 3])
            around.setdefault(key, []).append(index)
    if any(len(users) < 2 for users in around.values()):
        return None
    if all(len(users) == 2 for users in around.values()):
        return None

    normals = []
    for face in faces:
        one, two, three = (coordinates[node] for node in face)
        normal = _crossed(_sub(two, one), _sub(three, one))
        if _dotted(normal, normal) <= 0.0:
            return None
        normals.append(normal)

    # Sides: 2*i is the side the normal points to, 2*i + 1 the other.
    parent = list(range(2 * len(faces)))

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def side(index, sign):
        return 2 * index + (0 if sign > 0 else 1)

    # A corner is as exact as the seven digits of an STL.
    accuracy = 1e-9 + 2.0 ** -23 * max(
        abs(value) for face in faces for node in face
        for value in coordinates[node])
    laid: set = set()  # faces that lie on a face of another body
    for (first, second), users in around.items():
        start, end = coordinates[first], coordinates[second]
        axis = _sub(end, start)
        length = math.sqrt(_dotted(axis, axis))
        if length <= 0.0:
            return None
        axis = tuple(value / length for value in axis)
        spokes = []
        for index in users:
            third = next(node for node in faces[index]
                         if node != first and node != second)
            offset = _sub(coordinates[third], start)
            along = _dotted(offset, axis)
            spoke = tuple(offset[k] - along * axis[k] for k in range(3))
            if _dotted(spoke, spoke) <= 0.0:
                return None
            turn = _dotted(normals[index], _crossed(axis, spoke))
            spokes.append((index, spoke, 1 if turn > 0.0 else -1))
        reference = spokes[0][1]
        scale = math.sqrt(_dotted(reference, reference))
        across = _crossed(axis, reference)
        ordered = sorted(
            (math.atan2(_dotted(spoke, across) / scale,
                        _dotted(spoke, reference) / scale), index, sense)
            for index, spoke, sense in spokes)
        reaches = {index: math.sqrt(_dotted(spoke, spoke))
                   for index, spoke, _sense in spokes} if touching else {}
        count = len(ordered)

        def beside(position):
            """Whether this face lies on the one before it, going round."""
            (one, first_index, _), (two, last_index, _) = (
                ordered[position - 1], ordered[position])
            gap = abs(math.remainder(two - one, 2.0 * math.pi))
            if gap < 1e-9:
                return True
            if not touching:
                return False
            thin = min(length, reaches[first_index], reaches[last_index])
            return (ordered[position - 1][2] != ordered[position][2]
                    and gap < min(1e-3, 8.0 * accuracy / thin))

        pairs = [position for position in range(count) if beside(position)]
        if pairs and not touching:
            return None
        for position in pairs:
            before, after = ordered[position - 1], ordered[position]
            if (position - 1) % count in pairs or before[2] == after[2]:
                return None
            # The one that looks up the turn comes first: its body is below.
            if after[2] > 0:
                ordered[position - 1], ordered[position] = after, before
            laid.update((before[1], after[1]))
        for position, (_angle, index, sense) in enumerate(ordered):
            for sign in (1, -1):
                heading = sense * sign
                _next_angle, neighbour, neighbour_sense = ordered[
                    (position + heading) % count]
                parent[find(side(index, sign))] = find(
                    side(neighbour, -heading * neighbour_sense))

    cells: dict = {}
    for index in range(len(faces)):
        for sign in (1, -1):
            root = find(side(index, sign))
            cells.setdefault(root, []).append((index, sign))
    for members in cells.values():
        if len({index for index, _sign in members}) != len(members):
            return None  # a fin: one region on both sides of a face

    def outward(index, sign):
        # The region lies on side `sign`; its outward normal is the other.
        first, second, third = faces[index]
        return (first, second, third) if sign < 0 else (first, third, second)

    bounded, unbounded, between = [], [], []
    for members in cells.values():
        oriented = [outward(index, sign) for index, sign in members]
        volume = _oriented_volume(oriented, coordinates)
        if laid and _is_flat(oriented, volume, coordinates, accuracy):
            between.append(members)  # nothing, between two bodies that touch
        else:
            (bounded if volume > 0.0 else unbounded).append(members)
    if len(unbounded) != 1 or len(bounded) < 2:
        return None
    # A sheet folded back on itself has faces at one angle too. What is read
    # as its inside is not a region.
    if any(index in laid and sign < 0 for members in unbounded + between
           for index, sign in members):
        return None
    if any(index in laid and sign > 0 for members in bounded
           for index, sign in members):
        return None

    envelope = {index: sign for index, sign in unbounded[0]}
    senses = set(envelope.values())
    # How the file itself is wound, read off the faces nothing else shares:
    # every one outward (+1 on the outside), every one inward, or mixed.
    flip_all = senses == {-1}
    mixed = len(senses) > 1
    uses: dict = {}
    for members in bounded:
        for index, _sign in members:
            uses[index] = uses.get(index, 0) + 1
    regions = []
    for members in bounded:
        own, shared = [], []
        for index, sign in members:
            if index in envelope and mixed:
                face = faces[index]  # the file's winding, disagreements kept
            else:
                face = outward(index, sign)
                if flip_all:
                    face = (face[0], face[2], face[1])
            (own if uses[index] == 1 and index in envelope
             and index not in laid else shared).append(face)
        regions.append(own + shared)
    return regions, sum(1 for used in uses.values() if used > 1)


def _separate_shared_face_regions(surfaces, triangles, coordinates, sources):
    """Each shared-face component split into its regions, one source apiece.

    Each region is given a source of its own -- ``<file> (region N)`` -- so
    the classifier's conjugate-assembly split (DP-456, one source one body)
    reads them apart and holds each to its own closure proof, and the shell
    names it derives stay the file's stem.
    """
    out_surfaces: list = []
    out_triangles: dict = {}
    out_sources: dict = {}
    split: list = []

    def keep(tag):
        fresh = len(out_surfaces) + 1
        out_surfaces.append(fresh)
        out_triangles[fresh] = list(triangles.get(tag, ()))
        out_sources[fresh] = sources.get(tag, '')

    for group in _open_surface_groups(surfaces, triangles):
        bodies = _files_that_close(group, triangles, coordinates, sources)
        if bodies is not None:
            sheets, owners = bodies
            for tag in group:
                if tag not in sheets:
                    keep(tag)
            for tag, (first, second) in sorted(sheets.items()):
                for owner, turn in ((first, 1), (second, -1)):
                    keep(tag)
                    out_sources[out_surfaces[-1]] = owners[owner]
                    out_triangles[out_surfaces[-1]] = [
                        face[::turn] for face in triangles.get(tag, ())]
            continue
        owned = [face for tag in group for face in triangles.get(tag, ())]
        found = shared_face_regions(owned, coordinates)
        if found is None and _classifier().split_conjugate_assembly(
                tuple(group), triangles, sources) is None:
            # DP-8185. Not the walls of bodies that close one by one: some
            # have a wall cut out for an interface, and touch another body.
            found = shared_face_regions(owned, coordinates, touching=True)
        if found is None:
            for tag in group:
                keep(tag)
            continue
        regions, shared = found
        origin = '+'.join(dict.fromkeys(sources.get(tag, '') for tag in group))
        split.append({'source': origin, 'regions': len(regions),
                      'shared_faces': shared})
        for number, region in enumerate(regions, start=1):
            fresh = len(out_surfaces) + 1
            out_surfaces.append(fresh)
            out_triangles[fresh] = region
            out_sources[fresh] = f'{origin} (region {number})'
    return out_surfaces, out_triangles, out_sources, split


def _files_that_close(group, triangles, coordinates, sources):
    """The bodies of *group* where each is a file of its own, or ``None``.

    DP-8191. Bodies that touch, each in its own file with a name for every
    wall, are not regions of one surface: they are read as the same bodies
    are when the files hold no names. So are those whose common wall is cut
    out into a file of its own, as the Gmsh run reads them
    (``plan_interface_sheets``).

    Returns ``({sheet: (body, body)}, {tag: file})``: the first body has the
    sheet as it is wound, the second turned round.
    """
    topology = _classifier()
    owners = {tag: str(sources.get(tag) or '') for tag in group}
    if not all(owners.values()) or len(set(owners.values())) < 2:
        return None
    held = {tag: triangles.get(tag, ()) for tag in group}
    sheets = topology.plan_interface_sheets(held, owners, coordinates)
    bodies: dict = {}
    for tag in group:
        if tag not in sheets:
            bodies.setdefault(owners[tag], []).extend(held[tag])
            continue
        for body in sheets[tag]:
            bodies.setdefault(owners[body], []).extend(held[tag])
    if len(bodies) < 2 or any(topology.free_edges(faces)
                              for faces in bodies.values()):
        return None
    return sheets, owners


def _open_surface_groups(surfaces, triangles):
    """The surfaces to read together for shared faces, in surface order.

    DP-5750. Split interfaces (DP-421) moves each face two bodies share into a
    file of its own, so no file of the split assembly closes by itself: every
    body has lost a wall and every interface is a sheet. MEASURED: a CHT tube
    of three closed bodies, three volumes before the split, was refused after
    it as "not closed: 176 edges belong to more than two triangles". A surface
    that is not closed on its own is therefore read together with every other
    such surface it meets along an edge; a closed surface stays alone.
    """
    def edges(tag):
        counts: dict = {}
        for face in triangles.get(tag, ()):
            for corner in range(3):
                key = _edge_key(face[corner], face[(corner + 1) % 3])
                counts[key] = counts.get(key, 0) + 1
        return counts

    counted = {tag: edges(tag) for tag in surfaces}
    open_tags = [tag for tag in surfaces
                 if any(uses != 2 for uses in counted[tag].values())]
    parent = {tag: tag for tag in open_tags}

    def find(tag):
        while parent[tag] != tag:
            parent[tag] = parent[parent[tag]]
            tag = parent[tag]
        return tag

    first_owner: dict = {}
    for tag in open_tags:
        for key in counted[tag]:
            other = first_owner.setdefault(key, tag)
            if other != tag:
                parent[find(tag)] = find(other)
    groups: dict = {}
    for tag in surfaces:
        root = find(tag) if tag in parent else ('closed', tag)
        groups.setdefault(root, []).append(tag)
    return list(groups.values())


# --------------------------------------------------------------------------- #
# A closed surface given once per body
# --------------------------------------------------------------------------- #

def _read_repeated_surfaces_once(surfaces, triangles, sources):
    """Each closed surface that is given more than once, kept once.

    A body that fills a cavity of another -- a rotating zone inside a tank --
    arrives with the surface between them twice: once as the cavity of the
    outer body, once as the skin of the inner one. The two shells are the
    same triangles, so neither lies inside the other and the nesting cannot
    be decided (MEASURED on a tank with a cylindrical rotor zone: "cannot
    decide whether shell 'rotor#2' lies inside shell 'rotor#3': the two
    surfaces touch or intersect"). It is the closed form of the face two
    regions share (DP-860): one surface, written once per region.

    Two surfaces are the same only when every triangle of one is a triangle
    of the other, on the welded nodes, whichever way each is wound; a
    surface that merely touches another is left to the classifier. Returns
    ``(surfaces, triangles, sources, kept, repeated)``: *kept* is the tags
    that stand for more than one copy, *repeated* one ``{'source',
    'copies'}`` record for each of them.
    """
    def signature(tag):
        owned = triangles.get(tag, ())
        return len(owned), sum(sum(face) for face in owned)

    def faces(tag):
        return {tuple(sorted(face)) for face in triangles.get(tag, ())}

    def closed(tag):
        counts: dict = {}
        for face in triangles.get(tag, ()):
            for corner in range(3):
                key = _edge_key(face[corner], face[(corner + 1) % 3])
                counts[key] = counts.get(key, 0) + 1
        return bool(counts) and all(uses == 2 for uses in counts.values())

    alike: dict = {}
    for tag in surfaces:
        alike.setdefault(signature(tag), []).append(tag)
    copies: dict = {}
    dropped = set()
    for group in alike.values():
        if len(group) < 2 or not triangles.get(group[0]):
            continue
        read = {tag: faces(tag) for tag in group}
        for position, first in enumerate(group):
            if first in dropped or not closed(first):
                continue
            for other in group[position + 1:]:
                if other not in dropped and read[other] == read[first]:
                    dropped.add(other)
                    copies.setdefault(first, [first]).append(other)
    if not dropped:
        return surfaces, triangles, sources, set(), []
    repeated = [{'source': '+'.join(dict.fromkeys(
        str(sources.get(tag, '')) for tag in tags)), 'copies': len(tags)}
        for tags in copies.values()]
    kept = [tag for tag in surfaces if tag not in dropped]
    return (kept, {tag: triangles[tag] for tag in kept},
            {tag: sources.get(tag, '') for tag in kept}, set(copies),
            repeated)


# --------------------------------------------------------------------------- #
# One closed surface in one file (DP-7973)
# --------------------------------------------------------------------------- #

#: Values handled at a time, so that a thread at work on a large surface lets
#: the window have its turn.
_PIECE = 1 << 18


def _stl_facets(path):
    """The triangles of an STL that is one surface, ``(n, 3, 3)``, or None."""
    import numpy as np

    from foammesh.core.sizing.staging import _read_one_solid

    path = Path(path)
    if path.suffix.lower() != '.stl':
        return None
    with path.open('rb') as file:
        head = file.read(2048)
    if head[:5].lower() == b'solid' and b'facet' in head.lower():
        solids = _read_one_solid(path)
        return solids[0][1] if solids else None
    if len(head) < 84:
        return None
    count = min(struct.unpack('<I', head[80:84])[0],
                (path.stat().st_size - 84) // 50)
    if count < 1:
        return None
    record = np.dtype([('n', '<f4', 3), ('v', '<f4', (3, 3)), ('a', '<u2')])
    return np.fromfile(path, dtype=record, count=count,
                       offset=84)['v'].astype(float)


def _same_rows(rows):
    """``(first, number)`` of equal rows of three floats: where each distinct
    row stands first, and the number of its row for every row. None when two
    different rows could not be told apart."""
    import numpy as np

    bits = np.ascontiguousarray(rows).view(np.uint64)
    mixed = np.zeros(len(bits), dtype=np.uint64)
    for column, odd in enumerate((0x9E3779B97F4A7C15, 0xC2B2AE3D27D4EB4F,
                                  0x165667B19E3779F9)):
        part = bits[:, column] * np.uint64(odd)
        mixed = (mixed ^ (part ^ (part >> np.uint64(29)))) * np.uint64(
            0xBF58476D1CE4E5B9)
        mixed ^= mixed >> np.uint64(31)
    _, first, number = np.unique(mixed, return_index=True,
                                 return_inverse=True)
    number = number.reshape(-1)
    if not np.array_equal(bits[first[number]], bits):
        return None
    return first, number


def _one_plain_shell(topology, path, label):
    """The shell of a file that is one closed surface wound one way, or None.

    DP-7973. The readers and the classifier work triangle by triangle in
    Python, and took 57 s and several gigabytes for one closed surface of two
    million triangles. That most common file is measured here with arrays and
    gives the same record, number for number (the welding rounds as `_Welder`
    does and the volume is summed in the same order). Any other file -- several
    pieces, a hole, a face two regions share, a facet turned round -- answers
    None and is read as before.
    """
    import numpy as np
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    facets = _stl_facets(path)
    if facets is None or not np.isfinite(facets).all():
        return None
    found = _same_rows(facets.reshape(-1, 3))
    if found is None:
        return None
    first, number = found
    written = facets.reshape(-1, 3)[first].reshape(-1)
    del facets
    rounded = np.empty(len(written))
    for start in range(0, len(written), _PIECE):
        surface_work.check()
        rounded[start:start + _PIECE] = [
            round(value, 9) + 0.0
            for value in written[start:start + _PIECE].tolist()]
    found = _same_rows(rounded.reshape(-1, 3))
    if found is None:
        return None
    first, welded = found
    nodes = rounded.reshape(-1, 3)[first]
    faces = welded[number].reshape(-1, 3)
    size = len(nodes)

    start, end = faces.reshape(-1), np.roll(faces, -1, axis=1).reshape(-1)
    if (start == end).any():
        return None
    key = np.minimum(start, end) * np.int64(size) + np.maximum(start, end)
    order = np.argsort(key, kind='stable')
    key, forward = key[order], (start < end)[order]
    if (len(key) % 2 or (key[0::2] != key[1::2]).any()
            or (key[1:-1:2] == key[2::2]).any()
            or (forward[0::2] == forward[1::2]).any()):
        return None
    pieces, _ = connected_components(coo_matrix(
        (np.ones(len(start), dtype=np.int8), (start, end)),
        shape=(size, size)), directed=False)
    if pieces != 1:
        return None

    one, two, three = (nodes[faces[:, corner]] for corner in range(3))
    across = (two[:, 1] * three[:, 2] - two[:, 2] * three[:, 1],
              two[:, 2] * three[:, 0] - two[:, 0] * three[:, 2],
              two[:, 0] * three[:, 1] - two[:, 1] * three[:, 0])
    volume = float(np.cumsum(
        one[:, 0] * across[0] + one[:, 1] * across[1]
        + one[:, 2] * across[2])[-1]) / 6.0
    corners = nodes[faces[0]].tolist()
    names, labels = topology._shell_names([(1,)], {1: label})
    return topology.Shell(
        name=names[0], source=labels[0], surfaces=(1,), closed=True,
        free_edge_count=0,
        box=tuple(nodes.min(axis=0).tolist() + nodes.max(axis=0).tolist()),
        volume=volume, triangle_count=len(faces),
        reference_point=tuple(sum(corner[axis] for corner in corners) / 3.0
                              for axis in range(3)))


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #

def _role_label(role: str) -> str:
    return {'fluid': 'domain', 'solid': 'body', 'void': 'void'}.get(role, role)


def _resolved_alone(topology, shell):
    """What ``resolve_topology`` makes of one closed shell on its own."""
    topology.nest_shells([shell], {}, {})
    warnings, domain = topology.apply_roles([shell])
    return topology.Topology(
        shells=(shell,), volumes=tuple(topology.plan_volumes([shell])),
        domain=domain, warnings=warnings)


def _resolved(topology, report, surfaces, triangles, coordinates, sources,
              roles, seed):
    """The volumes these surfaces make, or None with the refusal in *report*."""
    # DP-860. A face two regions share is not a hole in either of them.
    surfaces, triangles, sources, shared = _separate_shared_face_regions(
        surfaces, triangles, coordinates, sources)
    if shared:
        report['shared_face_regions'] = shared
    # A closed surface given once per body is one shell, and a body.
    surfaces, triangles, sources, twice, repeated = (
        _read_repeated_surfaces_once(surfaces, triangles, sources))
    if repeated:
        report['repeated_surfaces'] = repeated
    try:
        resolved = topology.resolve_topology(
            surfaces, triangles, coordinates, sources=sources, roles=roles,
            seed=seed)
        # The second copy says a body fills the cavity: where the nesting
        # alone would read the shell as a void, it is that body.
        bodies = {shell.name: topology.SOLID for shell in resolved.shells
                  if twice.intersection(shell.surfaces)
                  and shell.role == topology.VOID
                  and shell.role_source == 'nesting'}
        if bodies:
            resolved = topology.resolve_topology(
                surfaces, triangles, coordinates, sources=sources,
                roles={**bodies, **dict(roles or {})}, seed=seed)
    except topology.ShellTopologyError as error:
        # The classifier refuses before it can name every shell, so measure
        # what can still be said: which shells are closed and which are not.
        shells, _owned = topology.build_shells(
            surfaces, triangles, coordinates, sources)
        report['shells'] = [
            {'name': shell.name, 'source': shell.source,
             'closed': shell.closed, 'freeEdges': shell.free_edge_count,
             'role': None, 'meaning': 'unresolved',
             'triangles': shell.triangle_count,
             'enclosedVolume': shell.volume,
             'orientation': shell.orientation,
             'boundingBox': list(shell.box)}
            for shell in shells]
        report['refusal'] = str(error)
        return None
    return resolved


def classify_files(paths, *, roles=None, seed=None, labels=None) -> dict:
    """What these tessellated files are, said in one record.

    Never raises for a geometry it can read: a refusal is data here
    (``bounds_domain`` false plus a ``refusal`` naming the shell), because the
    caller decides whether that stops a run or merely warns.
    """
    paths = [str(item) for item in paths]
    topology = _classifier()
    plain = None
    if len(paths) == 1 and not roles and seed is None:
        named = str(Path(paths[0]))
        plain = _one_plain_shell(
            topology, paths[0], str((labels or {}).get(named, named)))
    if plain is None:
        surfaces, triangles, coordinates, sources = read_tessellation(
            paths, labels=labels)
        count = sum(len(item) for item in triangles.values())
    else:
        surfaces, count = [1], plain.triangle_count
    report = {
        'schema_version': SCHEMA_VERSION,
        'sources': paths,
        'representation': 'tessellation',
        'surfaces': len(surfaces),
        'triangles': count,
        'shells': [],
        'domains': [],
        'bodies': [],
        'voids': [],
        'volumes': 0,
        # DP-53. Where the count came from, so a reader can tell "none"
        # from "not measured". The seed is `unknown` because a report that
        # returns early -- no triangles, or a shell topology that refuses --
        # never counted anything.
        'volumes_source': 'unknown',
        'void_count': 0,
        'bounds_domain': False,
        'refusal': None,
        'warnings': [],
        'calculation_version': topology.CALCULATION_VERSION,
    }
    if not surfaces:
        report['refusal'] = (
            'the import produced no triangles, so there is no surface to '
            'bound a domain')
        return report
    if plain is not None:
        resolved = _resolved_alone(topology, plain)
    else:
        resolved = _resolved(topology, report, surfaces, triangles,
                             coordinates, sources, roles, seed)
        if resolved is None:
            return report

    for shell in resolved.shells:
        record = shell.to_dict()
        record['meaning'] = _role_label(shell.role)
        record['freeEdges'] = shell.free_edge_count
        report['shells'].append(record)
        bucket = {'fluid': 'domains', 'solid': 'bodies',
                  'void': 'voids'}[shell.role]
        report[bucket].append(shell.name)
    report['volumes'] = len(resolved.volumes)
    report['volumes_source'] = 'shell_topology'
    report['void_count'] = sum(len(plan.voids) for plan in resolved.volumes)
    report['domain'] = resolved.domain or None
    report['warnings'] = list(resolved.warnings)
    report['bounds_domain'] = bool(resolved.volumes)
    return report


def summary_sentence(report: dict) -> str:
    """One line the user can read, whichever of the three cases they have."""
    if report.get('refusal'):
        return report['refusal']
    if report.get('representation') == 'cad':
        # DP-52. A CAD import has no surfaces and no shell roles, so the
        # tessellated sentence rendered it as "0 surface(s) resolve to 0
        # domain(s)" -- which reads as a measurement and is not one. What
        # OCCT did find is the solids, so that is what gets said.
        solids = [str(name) for name in (report.get('solids') or ())]
        if report.get('volumes_source') != 'cad_regions':
            return ('the CAD import has not been read for solids yet, so the '
                    'number of volumes in it is not known')
        named = ', '.join(solids[:4])
        tail = f': {named}' if named else ''
        return (count_text(report.get('volumes', 0), 'solid')
                + ' imported from CAD' + tail)
    domains = report.get('domains') or []
    bodies = report.get('bodies') or []
    voids = report.get('voids') or []
    parts = [count_text(len(domains), 'domain')]
    if bodies:
        parts.append(count_text(len(bodies), 'declared body', 'declared bodies'))
    if voids:
        parts.append(count_text(len(voids), 'void'))
    named = ', '.join(str(item) for item in domains[:4])
    tail = f': {named}' if named else ''
    surfaces = report.get('surfaces', 0)
    return (count_text(surfaces, 'surface')
            + agreeing(surfaces, ' resolves to ', ' resolve to ')
            + ', '.join(parts) + tail)


def entry_path(entry) -> str:
    """The file a geometry entry actually stands for.

    ``artifact`` is the stored copy the engines are handed -- the same file
    the runner merges -- so it, and not the path the user originally picked,
    is what gets classified and what a cache of that classification is keyed
    on. Reading a different key in the two places is how every case in one
    run came to share a single cached answer.
    """
    return str((entry.get('artifact') or entry.get('path')
                or entry.get('source_file') or '') if entry else '')


def _tessellated(paths) -> list:
    return [item for item in paths
            if Path(item).suffix.lower() in TESSELLATED_SUFFIXES]


def classify_entries(entries) -> dict:
    """Classify the tessellated artifacts of ``store.source.entries()``.

    A CAD entry contributes ``representation: cad`` and is *not* classified
    here: OCCT already knows how many closed solids the file holds, and a
    tessellation of it would answer a question about the tessellation.
    """
    paths, cad, labels, solids = [], [], {}, []
    counted = False
    for entry in entries or ():
        path = entry_path(entry)
        if entry and entry.get('cad_artifact') and not entry.get(
                'cad_superseded_by'):
            # DP-859. A STEP import stores two files: `cad_artifact`, the
            # solid model Gmsh is handed, and `artifact`, a tessellation for
            # the viewport. Reading only `artifact` classified the CAD entry
            # as a triangulated surface -- the opposite of this function's
            # own contract -- and a two-solid STEP, whose shared face is
            # tessellated once per solid, was refused as "not closed" before
            # Gmsh was asked. MEASURED on `jacketed_pipe.step`: 180
            # non-manifold edges, refused; forced past the gate it meshed to
            # two cell zones and checkMesh OK. A wrapped or split entry keeps
            # the STEP for provenance only and is judged as the surface it
            # became (`store.is_cad_entry`).
            path = str(entry['cad_artifact'])
        if not path:
            continue
        if Path(path).suffix.lower() not in TESSELLATED_SUFFIXES:
            # DP-52. The CAD import already explored the solids and wrote one
            # region per solid onto the entry; that is the answer, and reading
            # it costs nothing. An entry with no `regions` key is an import
            # that never recorded them, which is different from a file with
            # no solids -- so it is not counted at all rather than counted
            # as zero.
            regions = entry.get('regions')
            if isinstance(regions, list):
                counted = True
                for index, region in enumerate(regions):
                    name = ''
                    if isinstance(region, dict):
                        # DP-900. A body OCCT found no solid in -- a lone
                        # planar face, an open shell -- is recorded as a
                        # region for its patches but bounds no volume. An
                        # import that never asked carries no `solid` key
                        # and is still counted, as before.
                        if region.get('solid') is False:
                            continue
                        name = str(region.get('name') or '').strip()
                    solids.append(name or f'solid {index + 1}')
        if Path(path).suffix.lower() in TESSELLATED_SUFFIXES:
            paths.append(str(path))
            # Name the shell after the geometry the user imported, not after
            # the revision file the artifact store wrote it to.
            display = str((entry.get('name') or '')).strip()
            if display:
                labels[str(path)] = f'{display}{Path(path).suffix.lower()}'
        else:
            cad.append(str(path))
    if not paths:
        return {
            'schema_version': SCHEMA_VERSION,
            'sources': cad,
            'representation': 'cad' if cad else 'none',
            'shells': [], 'domains': [], 'bodies': [], 'voids': [],
            'volumes': len(solids), 'void_count': 0,
            'volumes_source': 'cad_regions' if counted else 'unknown',
            'solids': list(solids),
            # DP-73. A CAD import states its own solids, and this is that
            # statement read back rather than the fact of the import. The
            # line here was `bool(cad)` -- true whenever a CAD entry existed
            # at all -- so a STEP whose import walked the file and recorded
            # no solid passed the gate written to catch exactly that, and was
            # refused later by the mesher in the mesher's words.
            #
            # An entry with no `regions` key at all is a different fact: that
            # import never recorded them, which is not the same as a file
            # with no solids, and refusing there would refuse on a question
            # nobody asked. `counted` is what separates the two.
            'bounds_domain': bool(solids) if counted else bool(cad),
            'refusal': (None if solids or not counted else
                        'the CAD import resolved no solid, so the file holds '
                        'no volume to mesh'),
            'warnings': [],
        }
    report = classify_files(paths, labels=labels)
    report['sources'] = list(paths)
    if cad:
        report['representation'] = 'mixed'
        # A mixed case is counted by both routes, so neither number is the
        # whole answer; the solids are carried alongside rather than added.
        report['solids'] = list(solids)
        report['warnings'] = list(report['warnings']) + [
            'the case mixes CAD and tessellated sources; only the '
            'tessellated sources are classified here']
        report['sources'] = list(report['sources']) + cad
    return report


#: DP-8230. Past this many triangles the mesher, which asks the same question
#: before it meshes anything, is left to answer it: it does not hold the window.
APART_TRIANGLES = 200_000

#: The last answers of :func:`walls_apart_refusal`: it is asked on every run.
_APART: dict = {}


def walls_apart_refusal(entries, report: dict) -> str | None:
    """Why two of the imported bodies would be meshed apart, or ``None``.

    DP-8230. Two bodies whose common wall is drawn with other facets on a
    curve cannot be given one wall between them on the Gmsh route. The
    calculation is the runner's (``common_walls``); *report* is
    :func:`classify_entries` of the same *entries*.
    """
    if (len(report.get('shells') or ()) < 2
            or report.get('triangles', 0) > APART_TRIANGLES):
        return None
    walls = resource_module.load('foammesh._common_walls',
                                 'gmsh/common_walls.py')
    paths, labels = [], {}
    for entry in entries or ():
        path = entry_path(entry)
        if (path and Path(path).suffix.lower() in TESSELLATED_SUFFIXES
                and not (entry.get('cad_artifact')
                         and not entry.get('cad_superseded_by'))):
            paths.append(str(path))
            name = str(entry.get('name') or '').strip()
            if name:
                labels[str(path)] = name + Path(path).suffix.lower()
    try:
        key = tuple((path, labels.get(path), Path(path).stat().st_mtime_ns,
                     Path(path).stat().st_size) for path in paths)
        if key not in _APART:
            answer = _apart_refusal(walls, paths, labels)
            _APART.clear()
            _APART[key] = answer
        return _APART[key]
    except (OSError, ValueError, struct.error):
        return None


def _apart_refusal(walls, paths, labels) -> str | None:
    _surfaces, triangles, coordinates, sources = read_tessellation(
        paths, labels=labels)
    if not coordinates:
        return None
    tolerance = walls.model_tolerance(coordinates.values())
    within = _classifier().BodiesWithin(triangles, dict(coordinates),
                                             sources)
    joined = walls.join_common_walls(coordinates, triangles, tolerance,
                                     max(coordinates), within)
    if joined is not None:
        if joined['triangles'] is None:
            apart = joined['surfaces'][:1]
        else:
            triangles.update(joined['triangles'])
            coordinates.update({node: point for node, (point, _tag)
                                in joined['created'].items()})
            apart = walls.walls_apart(coordinates, triangles, tolerance,
                                      within=within)
    else:
        apart = walls.walls_apart(coordinates, triangles, tolerance,
                                  within=within)
    if not apart:
        return _pass_through_refusal(within, coordinates, sources)
    first, second = (Path(str(sources.get(tag))).stem for tag in apart[0])
    if first == second:
        return walls.apart_words(f"A wall of '{first}'", 'another wall of it')
    return walls.apart_words(f"A wall of '{first}'", f"a wall of '{second}'")


def _pass_through_refusal(within, coordinates, sources) -> str | None:
    """Why two closed bodies that cut into each other cannot be meshed.

    DP-8410. MEASURED on a hall and a block through its floor, one STL each:
    accepted, both meshed over each other, and called good.
    """
    import numpy as np

    from .body_overlap import pass_through

    bodies = []
    for size, faces, _box, tags in within.all():
        if size:
            corners = np.array([[coordinates[node] for node in face]
                                for face in faces], dtype=float)
            bodies.append((corners if size > 0.0 else corners[:, ::-1],
                           Path(str(sources.get(min(tags)))).stem))
    for index, (one, first) in enumerate(bodies):
        for other, second in bodies[index + 1:]:
            if pass_through(one, other):
                names = (f"Two bodies of '{first}'" if first == second
                         else f"'{first}' and '{second}'")
                return (
                    f'{names} cut into each other: each has a part outside '
                    'the other, and Gmsh cannot cut closed STL bodies out of '
                    'each other there. Shorten the one so that it ends on '
                    'the wall of the other or lies inside it, or import the '
                    'bodies as one STEP of solids.')
    return None


def require_domain(report: dict) -> None:
    """Raise unless these surfaces can bound a domain."""
    if report.get('bounds_domain'):
        return
    reason = report.get('refusal') or (
        'the imported surfaces cannot bound a volume, so there is no domain '
        'to mesh')
    raise DomainTopologyError(reason)
