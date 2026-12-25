"""DP-7964. Patches of an imported triangulation that Gmsh can parametrise well.

Gmsh maps every patch of an STL to a flat disk and meshes it there. A patch
that is not a disk (a pipe wall is a tube) it cuts by the number of triangles,
along whatever facet edges are nearest. MEASURED on Gmsh 4.15.2, a cylinder in
millimetres: the cut ran round the rim and left single facets of the end faces
as patches of their own, four triangles of 0.0011 to 0.015 m where the size
is 0.057 m, and the cells on them failed checkMesh. A diffuser's pipe, one
long patch, came out with triangles from one end of the pipe to the other.

Here a patch is a region the sharp edges enclose, and it is cut by planes:
until it is a disk, and until it is not much longer than it is wide. The cut
adds points on the facets it crosses, so the surface stays where it was.

:func:`round_patches` is plain arithmetic; :func:`classify` puts its answer
into the Gmsh model in place of ``classifySurfaces`` and ``createGeometry``.
"""
from __future__ import annotations

import math

import numpy as np

#: A curved patch longer than this many times its width is cut across. The
#: figures are the spreads along the patch's own axes, so a round patch is 1.
LONGEST = 1.8
#: A curved disk with less than this share of a flat disk's boundary for its
#: area is a nearly closed shell (a hemisphere has 0.5), and is cut open.
LEAST_OPEN = 0.3
#: A patch this thin against its length is flat, whatever its outline.
FLAT = 1e-4
#: A cut nearer to the end of a facet edge than this share of it, or to the
#: corner of another patch than this share of the patch, goes through that
#: point: two ends side by side would leave an edge far under the mesh size.
NEAR_POINT = 0.15
NEAR_CORNER = 0.15
#: A turn (degrees) that ends a curve.
CURVE_TURN = 60.0
#: How often one region may be cut before it is given up.
MOST_CUTS = 60
#: DP-7964. The shape under which a surface triangle spoils the cells on it:
#: Gmsh's ``eta``, its area against the squares of its sides, 1 when they are
#: equal. MEASURED at the proposed sizes: patches with triangles of 0.05 to
#: 0.21 gave cells checkMesh refuses, and ones of 0.3 and more did not.
POOR_TRIANGLE = 0.25


class CannotCut(ValueError):
    """The triangulation has a region the planes do not cut into disks."""


def _edge(one, other):
    return (one, other) if one < other else (other, one)


def _edges(triangle):
    a, b, c = triangle
    return _edge(a, b), _edge(b, c), _edge(c, a)


def _components(ids, triangles, closed=()):
    """Split triangle *ids* where they meet along no edge outside *closed*."""
    first, parent = {}, {item: item for item in ids}

    def root(item):
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    for item in ids:
        for edge in _edges(triangles[item]):
            if edge in closed:
                continue
            other = first.setdefault(edge, item)
            if other != item:
                parent[root(item)] = root(other)
    parts: dict = {}
    for item in ids:
        parts.setdefault(root(item), []).append(item)
    return list(parts.values())


def _is_disk(triples):
    """One boundary loop and nothing else: Euler characteristic 1."""
    edges = {edge for triple in triples for edge in _edges(triple)}
    nodes = {node for triple in triples for node in triple}
    return len(nodes) - len(edges) + len(triples) == 1


class _Cutter:

    def __init__(self, points, faces, angle):
        self.points = [tuple(map(float, point)) for point in points]
        self.triangles, self.source = [], []
        for name, triples in faces.items():
            self.triangles.extend(tuple(map(int, item)) for item in triples)
            self.source.extend([name] * len(triples))
        self.around: dict = {}
        for item, triple in enumerate(self.triangles):
            for edge in _edges(triple):
                self.around.setdefault(edge, set()).add(item)
        self.patches = self._regions(math.cos(math.radians(angle)))
        self.patch_of, self.flat = {}, {}
        for number, ids in enumerate(self.patches):
            self._own(number, ids)

    def _own(self, number, ids):
        for item in ids:
            self.patch_of[item] = number

    def _regions(self, least):
        """The regions the sharp edges enclose, each of one imported face."""
        points = np.array(self.points)[np.array(self.triangles)]
        normals = np.cross(points[:, 1] - points[:, 0],
                           points[:, 2] - points[:, 0])
        normals /= np.maximum(np.linalg.norm(normals, axis=1), 1e-300)[:, None]
        sharp = set()
        for edge, items in self.around.items():
            if len(items) != 2:
                sharp.add(edge)
                continue
            one, other = items
            if (self.source[one] != self.source[other]
                    or float(normals[one] @ normals[other]) < least):
                sharp.add(edge)
        return _components(range(len(self.triangles)), self.triangles, sharp)

    # -- what a patch is like ---------------------------------------------- #

    def _shape(self, ids):
        """``(centre, spreads, axes, area)``, the longest axis last."""
        points = np.array([[self.points[node] for node in self.triangles[item]]
                           for item in ids])
        area = 0.5 * np.linalg.norm(
            np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0]),
            axis=1)
        total = float(area.sum())
        share = area / total if total > 0 else np.full(len(ids), 1 / len(ids))
        centre = (share[:, None] * points.mean(axis=1)).sum(axis=0)
        off = points - centre
        spread, axes = np.linalg.eigh(
            np.einsum('i,ijk,ijl->kl', share / 3.0, off, off))
        return centre, np.sqrt(np.maximum(spread, 0.0)), axes, total

    def _boundary(self, ids):
        """The edges of a patch where another one (or nothing) begins."""
        inside = set(ids)
        return [edge for item in ids for edge in _edges(self.triangles[item])
                if len(self.around[edge]) != 2
                or not self.around[edge] <= inside]

    def _length(self, edges):
        ends = np.array([[self.points[one], self.points[other]]
                         for one, other in edges])
        return float(np.linalg.norm(ends[:, 0] - ends[:, 1], axis=1).sum())

    def _corners(self, ids):
        """The points of a patch's boundary where three or more curves meet."""
        met: dict = {}
        for edge in set(self._boundary(ids)):
            sides = frozenset(self.patch_of[item]
                              for item in self.around[edge])
            for node in edge:
                met.setdefault(node, set()).add(sides)
        return [node for node, sides in met.items() if len(sides) > 1]

    # -- cutting ------------------------------------------------------------ #

    def _heights(self, ids, centre, normal, corners):
        """How far each node of a patch lies above the plane; 0 is on it."""
        nodes = sorted({node for item in ids for node in self.triangles[item]})
        height = dict(zip(nodes, (
            (np.array([self.points[node] for node in nodes]) - centre)
            @ normal).tolist()))
        reach = max(height.values()) - min(height.values())
        near = min((height[node] for node in corners), key=abs, default=None)
        if near is not None and abs(near) < NEAR_CORNER * reach:
            height = {node: value - near for node, value in height.items()}
        for node in corners:
            if abs(height[node]) < NEAR_CORNER * reach / 3.0:
                height[node] = 0.0
        slack = 1e-9 * reach
        for node, value in height.items():
            if abs(value) <= slack:
                height[node] = 0.0
        held = set(corners)
        for item in ids:
            for one, other in _edges(self.triangles[item]):
                low, high = height[one], height[other]
                if low * high < 0:
                    share = low / (low - high)
                    node = (one if share < NEAR_POINT else
                            other if share > 1 - NEAR_POINT else None)
                    if node is not None and node not in held:
                        height[node] = 0.0
        return height

    @staticmethod
    def _sides(ids, triangles, height, original):
        """The part under the plane and the part above it."""
        low, high = [], []
        for item in ids:
            values = [height[node] for node in triangles[item]]
            side = min(values) + max(values)
            if min(values) == max(values) == 0.0:
                side = sum(original.get(node, 0.0) for node in triangles[item])
            (high if side > 0 else low).append(item)
        return low, high

    def _trial(self, ids, height):
        """``(pieces that are no disk, pieces)`` a cut would leave.

        Counted on a copy of the patch that is really cut, since a triangle
        the plane crosses belongs to both sides.
        """
        triangles = {item: self.triangles[item] for item in ids}
        height, made, number = dict(height), {}, len(self.points)
        for item in list(ids):
            stack = [item]
            while stack:
                here = stack.pop()
                a, b, c = triangles[here]
                for one, other, last in ((a, b, c), (b, c, a), (c, a, b)):
                    if height[one] * height[other] < 0:
                        edge = _edge(one, other)
                        if edge not in made:
                            made[edge] = number + len(made)
                            height[made[edge]] = 0.0
                        extra = ('new', len(triangles))
                        triangles[here] = (one, made[edge], last)
                        triangles[extra] = (made[edge], other, last)
                        stack += [here, extra]
                        break
        low, high = self._sides(list(triangles), triangles, height, {})
        if not low or not high:
            return None
        pieces = [part for side in (low, high)
                  for part in _components(side, triangles)]
        return (sum(not _is_disk([triangles[item] for item in part])
                    for part in pieces), len(pieces))

    def _cut(self, number, height):
        """Cut patch *number*; its pieces, the first under the old number."""
        ids, original = self.patches[number], dict(height)
        while True:
            # Splitting makes edges of its own, and some of those cross too.
            crossed = dict.fromkeys(
                edge for item in ids for edge in _edges(self.triangles[item])
                if height[edge[0]] * height[edge[1]] < 0)
            if not crossed:
                break
            for edge in crossed:
                one, other = edge
                share = height[one] / (height[one] - height[other])
                start, end = self.points[one], self.points[other]
                self.points.append(tuple(
                    start[axis] + share * (end[axis] - start[axis])
                    for axis in range(3)))
                height[len(self.points) - 1] = 0.0
                self._split(edge, len(self.points) - 1)
        low, high = self._sides(ids, self.triangles, height, original)
        pieces = [part for side in (low, high)
                  for part in _components(side, self.triangles)]
        self.patches[number] = pieces[0]
        self._own(number, pieces[0])
        numbers = [number]
        for piece in pieces[1:]:
            self.patches.append(piece)
            self._own(len(self.patches) - 1, piece)
            numbers.append(len(self.patches) - 1)
        return numbers

    def _split(self, edge, middle):
        """Put *middle* on *edge*, in every triangle that has the edge."""
        for item in list(self.around.pop(edge)):
            a, b, c = self.triangles[item]
            while _edge(a, b) != edge:
                a, b, c = b, c, a
            self.around[_edge(b, c)].discard(item)
            extra = len(self.triangles)
            self.triangles[item] = (a, middle, c)
            self.triangles.append((middle, b, c))
            self.source.append(self.source[item])
            owner = self.patch_of[item]
            self.patch_of[extra] = owner
            self.patches[owner].append(extra)
            for new, triple in ((item, (a, middle, c)), (extra, (middle, b, c))):
                for side in _edges(triple):
                    self.around.setdefault(side, set()).add(new)

    def run(self):
        waiting = [(number, 0) for number in range(len(self.patches))]
        while waiting:
            number, cuts = waiting.pop()
            ids = self.patches[number]
            disk = _is_disk([self.triangles[item] for item in ids])
            centre, spread, axes, area = self._shape(ids)
            flat = self.flat[number] = bool(spread[0] <= FLAT * spread[2])
            long = spread[2] > LONGEST * spread[1]
            if disk and (flat or not long and self._length(
                    self._boundary(ids)) ** 2
                    >= LEAST_OPEN * 4.0 * math.pi * area):
                continue
            if cuts >= MOST_CUTS:
                raise CannotCut('a region of the surface is still no disk '
                                f'after {cuts} cuts')
            corners = self._corners(ids)
            best = None
            across = (2,) if long and not flat else (2, 1, 0)
            for axis in across:
                height = self._heights(ids, centre, axes[:, axis], corners)
                found = self._trial(ids, height)
                if found is not None and (best is None or found < best[0]):
                    best = (found, height)
            if best is None:
                raise CannotCut('no plane divides a region of the surface')
            waiting += [(piece, cuts + 1)
                        for piece in self._cut(number, best[1])]
        return self


def round_patches(points, faces, angle):
    """Cut *faces* ``{name: [node triple]}`` into patches fit to mesh.

    *angle* (degrees) is the turn between two facets that is an edge of the
    model. Returns ``(points, triangles, source, patches, around, flat)``:
    the points with those the cuts added, every triangle with the face it
    came from, the triangle numbers of each patch, the triangles of each
    edge, and whether each patch is flat. Raises :class:`CannotCut` where the
    planes do not manage it.
    """
    done = _Cutter(points, faces, angle).run()
    return (done.points, done.triangles, done.source, done.patches,
            done.around, [done.flat[number] for number
                          in range(len(done.patches))])


def patch_curves(points, triangles, patches, around, turn=CURVE_TURN):
    """The curves between *patches*: ``[(node chain, patch numbers)]``.

    A curve runs from corner to corner: where other patches begin, or where
    it turns by more than *turn* degrees. A closed one without a corner
    begins and ends at one of its nodes.
    """
    owner = {item: number for number, ids in enumerate(patches)
             for item in ids}
    groups: dict = {}
    for edge, items in around.items():
        if len(items) == 2 and len({owner[item] for item in items}) == 1:
            continue
        groups.setdefault(tuple(sorted(owner[item] for item in items)),
                          []).append(edge)
    met: dict = {}
    for sides, edges in groups.items():
        for edge in edges:
            for node in edge:
                met.setdefault(node, []).append(sides)
    corners = {node for node, sides in met.items()
               if len(sides) != 2 or sides[0] != sides[1]}
    least = math.cos(math.radians(turn))
    curves = []
    for sides, edges in groups.items():
        links: dict = {}
        for one, other in edges:
            links.setdefault(one, []).append(other)
            links.setdefault(other, []).append(one)
        ends = set(corners & set(links))
        for node, others in links.items():
            if node in ends:
                continue
            here = np.array(points[node])
            before = here - np.array(points[others[0]])
            after = np.array(points[others[1]]) - here
            size = np.linalg.norm(before) * np.linalg.norm(after)
            if size > 0 and float(before @ after) < least * size:
                ends.add(node)
        used = set()
        for start in [*sorted(ends), *sorted(links)]:
            for onward in links[start]:
                if _edge(start, onward) in used or (
                        start not in ends and len(used) == len(edges)):
                    continue
                chain, before, here = [start, onward], start, onward
                used.add(_edge(start, onward))
                while here not in ends and here != start:
                    before, here = here, next(
                        node for node in links[here] if node != before)
                    chain.append(here)
                    used.add(_edge(before, here))
                curves.append((chain, tuple(sorted(set(sides)))))
    return curves


def poor_triangles(gmsh, surfaces) -> dict:
    """``{surface: triangles under :data:`POOR_TRIANGLE`}`` of *surfaces*."""
    poor = {}
    for tag in surfaces:
        try:
            elements, _nodes = gmsh.model.mesh.getElementsByType(2, int(tag))
            if not len(elements):
                continue
            shapes = gmsh.model.mesh.getElementQualities(elements, 'eta')
        except Exception:                                    # noqa: BLE001
            continue
        count = sum(1 for shape in shapes if shape < POOR_TRIANGLE)
        if count:
            poor[int(tag)] = count
    return poor


def remeshed_facets(gmsh) -> list:
    """The surfaces made of read-in triangles that Gmsh meshes itself.

    DP-8002. A mesh opened as it is has no parametrisation, and keeps its
    triangles.
    """
    found = []
    for _dim, tag in gmsh.model.getEntities(2):
        try:
            if gmsh.model.getType(2, tag) != 'Discrete surface':
                continue
            nodes = gmsh.model.mesh.getNodes(2, tag, True)[1]
            places = gmsh.model.getParametrization(2, tag, nodes[:6])
            # MEASURED (4.15.2): (-1, -1) for every point without one.
            if len(set(places)) > 1:
                found.append(int(tag))
        except Exception:                                    # noqa: BLE001
            continue
    return found


def first_number(gmsh) -> int:
    """The first number of the entities :func:`classify` makes.

    DP-8002. A power of ten above every number ``classifySurfaces`` could give
    the same surface, so a surface numbered on one set of patches is not
    another one on the other. Read before either has run.
    """
    highest = max((int(tag) for _dim, tag in gmsh.model.getEntities()),
                  default=0)
    triangles = sum(len(gmsh.model.mesh.getElementsByType(2, tag)[0])
                    for _dim, tag in gmsh.model.getEntities(2))
    first = 1000
    while first <= 2 * (highest + triangles):
        first *= 10
    return first


#: The rows of a job that name entities by number, and the section and page
#: they are on, as the window titles them (DP-7989).
NUMBERED_ROWS = (
    ('entityControls', 'under Entity controls on the Structure'),
    ('structure', 'under Transfinite and blocks on the Structure'),
    ('nativeFields', 'under Gmsh size fields on the Sizing'),
    ('pointSizes', 'under Size at points on the Sizing'))


def _numbers(row):
    if 'tag' in row:
        return [int(row['tag'])]
    return [int(tag) for tags in (row.get('tags') or (),
                                  *(tags for _name, tags
                                    in row.get('lists') or ()))
            for tag in tags]


def numbered_rows(job) -> dict:
    """``{what names entities of the model by number: the numbers}``.

    DP-8002. Other patches have other numbers, so a job with one of these is
    not meshed again on other patches: the row would land on another face.
    """
    found = {}
    intent = job.get('intent') or {}
    for key, page in NUMBERED_ROWS:
        for row in intent.get(key) or ():
            numbers = _numbers(row) if row.get('enabled', True) else ()
            if numbers:
                found[f'the row {str(row.get("name") or "")!r} {page} page'
                      ] = numbers
    if job.get('geometry_build'):
        found['the Geometry builder'] = []
    return found


def rows_text(names, most=3) -> str:
    """``numbered_rows`` (or its names) as the subject of a sentence."""
    names = list(names)
    shown = names[:most]
    if len(names) > most:
        shown.append(f'{len(names) - most} more')
    return (', '.join(shown[:-1]) + ' and ' if shown[1:] else '') + shown[-1]


#: The types of Gmsh that are quadrangles: of 4, 8, 9, 16 and 12 nodes.
_QUADRANGLES = (3, 16, 10, 36, 39)


def keep_borders(gmsh, angle) -> int:
    """Put a curve where two surfaces meet by *angle* degrees or less.

    DP-8968. To be called before ``classifySurfaces``, which reads the angles
    alone and makes one patch of the two, but ends a patch at any line that
    is there. MEASURED on half a pipe drawn as the solids wall and slot,
    which meet at the crown: the mesh had no slot. ``classifySurfaces`` takes
    the curve away again. Returns the number of lines.
    """
    surfaces = gmsh.model.getEntities(2)
    if len(surfaces) < 2:
        return 0
    tags, coordinates, _ = gmsh.model.mesh.getNodes()
    tags = np.asarray(tags, dtype=np.int64)
    order = np.argsort(tags)
    tags = tags[order]
    points = np.asarray(coordinates, dtype=float).reshape(-1, 3)[order]
    edges, normals, owners = [], [], []
    for _dim, surface in surfaces:
        for kind, items, nodes in zip(
                *gmsh.model.mesh.getElements(2, surface)):
            corners = 4 if int(kind) in _QUADRANGLES else 3
            nodes = np.searchsorted(tags, np.asarray(
                nodes, dtype=np.int64)).reshape(len(items), -1)[:, :corners]
            ends = np.stack([nodes, np.roll(nodes, -1, axis=1)], axis=2)
            at = points[nodes[:, :3]]
            normal = np.cross(at[:, 1] - at[:, 0], at[:, 2] - at[:, 0])
            normal /= np.maximum(
                np.linalg.norm(normal, axis=1), 1e-300)[:, None]
            edges.append(ends.reshape(-1, 2))
            normals.append(np.repeat(normal, corners, axis=0))
            owners.append(np.full(len(edges[-1]), int(surface)))
    if not edges:
        return 0
    edges, normals = np.sort(np.concatenate(edges), axis=1), np.concatenate(
        normals)
    owners = np.concatenate(owners)
    key = edges[:, 0] * len(tags) + edges[:, 1]
    place = np.argsort(key, kind='stable')
    ordered = key[place]
    first = np.flatnonzero(np.r_[True, ordered[1:] != ordered[:-1]])
    pairs = first[np.diff(np.r_[first, len(ordered)]) == 2]
    one, other = place[pairs], place[pairs + 1]
    smooth = (owners[one] != owners[other]) & (
        np.einsum('ij,ij->i', normals[one], normals[other])
        >= math.cos(math.radians(angle)) - 1e-9)
    one = one[smooth]
    if len(one):
        lines = [np.asarray(nodes, dtype=np.int64).reshape(
            len(items), -1)[:, :2] for _kind, items, nodes
            in zip(*gmsh.model.mesh.getElements(1)) if len(items)]
        if lines:
            drawn = np.sort(np.searchsorted(
                tags, np.concatenate(lines)), axis=1)
            one = one[~np.isin(
                key[one], drawn[:, 0] * len(tags) + drawn[:, 1])]
    if len(one):
        gmsh.model.mesh.addElementsByType(
            gmsh.model.addDiscreteEntity(1), 1, [],
            tags[edges[one]].reshape(-1))
    return len(one)


def classify(gmsh, angle):
    """Rebuild the discrete surfaces of the model as round patches.

    In place of ``classifySurfaces`` and ``createGeometry``. Returns
    ``({imported surface: [its triangles, cut where the patches are]}, [the
    new surfaces that are curved])``, the triangles as node triples; the new
    surfaces have numbers of their own.
    """
    tags, coordinates, _ = gmsh.model.mesh.getNodes()
    tags = [int(tag) for tag in tags]
    index = {tag: place for place, tag in enumerate(tags)}
    faces = {}
    for _dim, surface in gmsh.model.getEntities(2):
        _items, nodes = gmsh.model.mesh.getElementsByType(2, surface)
        flat = [index[int(node)] for node in nodes]
        faces[int(surface)] = [tuple(flat[start:start + 3])
                               for start in range(0, len(flat) - 2, 3)]
    points, triangles, source, patches, around, flat = round_patches(
        np.asarray(coordinates, dtype=float).reshape(-1, 3), faces, angle)
    curves = patch_curves(points, triangles, patches, around)
    top = max(tags, default=0)
    tags += range(top + 1, top + 1 + len(points) - len(tags))
    first = first_number(gmsh)
    gmsh.model.mesh.clear()
    for dim in (2, 1, 0):
        gone = gmsh.model.getEntities(dim)
        gmsh.model.removeEntities(gone)
        # The next synchronize puts them back unless they go here as well.
        gmsh.model.geo.remove(gone)
    ends, bounds = {}, {}
    for number, (chain, sides) in enumerate(curves):
        for node in (chain[0], chain[-1]):
            if node not in ends:
                ends[node] = gmsh.model.addDiscreteEntity(
                    0, first + len(ends))
                gmsh.model.mesh.addNodes(0, ends[node], [tags[node]],
                                         points[node])
                gmsh.model.mesh.addElementsByType(ends[node], 15, [],
                                                  [tags[node]])
        curve = gmsh.model.addDiscreteEntity(
            1, first + number, [ends[chain[0]], ends[chain[-1]]])
        for side in sides:
            bounds.setdefault(side, []).append(curve)
        between = chain[1:-1]
        gmsh.model.mesh.addNodes(
            1, curve, [tags[node] for node in between],
            [value for node in between for value in points[node]])
        gmsh.model.mesh.addElementsByType(
            curve, 1, [], [tags[node] for pair in zip(chain, chain[1:])
                           for node in pair])
    placed = {node for chain, _sides in curves for node in chain}
    curved = []
    for number, ids in enumerate(patches):
        surface = gmsh.model.addDiscreteEntity(
            2, first + number, bounds.get(number, []))
        if not flat[number]:
            curved.append(int(surface))
        inside = sorted({node for item in ids for node in triangles[item]}
                        - placed)
        placed.update(inside)
        gmsh.model.mesh.addNodes(
            2, surface, [tags[node] for node in inside],
            [value for node in inside for value in points[node]])
        gmsh.model.mesh.addElementsByType(
            surface, 2, [], [tags[node] for item in ids
                             for node in triangles[item]])
    # Joins the entities to one another. Without it a boundary layer on them
    # fails: "Could not find extruded node".
    gmsh.model.mesh.createTopology(False, True)
    gmsh.model.mesh.createGeometry()
    cut: dict = {}
    for triple, face in zip(triangles, source):
        cut.setdefault(face, []).append(tuple(tags[node] for node in triple))
    return cut, curved
