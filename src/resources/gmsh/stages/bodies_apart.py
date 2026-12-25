"""The bodies of a model Build solid made or added to stay apart (DP-8501).

Imported solids are cut into each other where they meet, before any build
step. What is built afterwards is left as it was made, so MEASURED, Gmsh
4.15.2, a box built a quarter into another one, or into the box of an STL or a
STEP file, gave two meshes in one place, 2.0 m3 where there is 1.75, called
good. Gmsh says nothing of it: each body is a volume of its own.

Two such bodies that only touch have a wall each (DP-8502). Without layers
that is two meshes side by side; with layers the two stacks start from the
same edges, and the run stopped after the whole mesh was made.
"""
from __future__ import annotations

import math

from .common import LayerPlanRefusal, MeshFailure

#: How deep two solids go into each other to be told, as a part of the size of
#: the smaller: less is the tolerance their faces were drawn with.
DEEP = 1e-4
#: How many places of a body are asked for, about, and how far inside the wall
#: they lie, as a part of the size of the body.
ASKED, INWARD = 400, 1e-3
#: Places along one side of a face, its edges nearly included.
_ALONG = [1e-3, *(n / 11 for n in range(1, 11)), 1 - 1e-3]


def _boxes_meet(one, two, room=0.0) -> bool:
    return all(one[k] - room <= two[k + 3] and two[k] - room <= one[k + 3]
               for k in range(3))


def _size(box) -> float:
    return math.dist(box[:3], box[3:])


def _winding(points, corners):
    """How often the triangles *corners* go round each of *points*."""
    import numpy as np

    found = np.zeros(len(points))
    for start in range(0, len(corners), 20000):
        some = corners[start:start + 20000]
        for at, point in enumerate(points):
            a, b, c = (some[:, k] - point for k in range(3))
            la, lb, lc = (np.linalg.norm(one, axis=1) for one in (a, b, c))
            found[at] += np.arctan2(
                np.einsum('ij,ij->i', a, np.cross(b, c)),
                la * lb * lc + np.einsum('ij,ij->i', a, b) * lc
                + np.einsum('ij,ij->i', b, c) * la
                + np.einsum('ij,ij->i', c, a) * lb).sum() / (2 * math.pi)
    return found


class _Unknown(ValueError):
    """A body whose walls cannot be read before the mesh (DP-8513): one made
    with Gmsh's own layer extrusion."""


class _Body:
    """One volume: whether places are in it, and places just inside it."""

    def __init__(self, run, tag, shaped):
        self.run, self.tag, self.shaped = run, int(tag), shaped
        self.model = run.gmsh.model
        self.box = self.model.getBoundingBox(3, self.tag)
        self.faces = run._faces_of(self.tag)
        self._corners = None

    def corners(self):
        """The triangles of the walls of a body OpenCASCADE does not have."""
        import numpy as np

        if self._corners is not None:
            return self._corners
        model, found, bare = self.model, [], []
        for face in self.faces:
            rows = []
            for kind, _ids, nodes in zip(
                    *model.mesh.getElements(2, face)):
                many = {2: 3, 3: 4}.get(int(kind))
                if many:
                    quads = np.asarray(nodes, dtype=np.int64).reshape(-1, many)
                    rows.append(quads[:, :3])
                    if many == 4:
                        rows.append(quads[:, [0, 2, 3]])
            if rows:
                found.append(np.vstack(rows))
            else:
                bare.append(face)
        parts = []
        if found:
            tags, places, _p = model.mesh.getNodes()
            order = np.argsort(tags)
            rows = np.vstack(found)
            at = order[np.searchsorted(tags, rows, sorter=order)]
            parts.append(np.asarray(places).reshape(-1, 3)[at])
        if bare:
            facets, places = self.run.facets_of_built_in_model()
            whole = model.getBoundingBox(-1, -1)
            for face in bare:
                rows = facets.get(int(face))
                if not rows:
                    raise _Unknown(f'surface {face} has no triangles')
                parts.append(np.asarray(
                    [[places[node] for node in row] for row in rows])
                    * _size(whole) + np.asarray(whole[:3]))
        self._corners = np.vstack(parts)
        return self._corners

    def holds(self, points) -> list:
        if self.shaped:
            return [bool(self.model.isInside(3, self.tag, list(point)))
                    for point in points]
        return list(abs(_winding(points, self.corners())) > .5)

    def places(self, box) -> list:
        """Places just inside the walls that lie in *box*."""
        step, found = INWARD * _size(self.box), []
        walls = list(self._on_walls(box))
        for point, normal in walls[::max(1, len(walls) // ASKED)]:
            for way in (step, -step):
                found.append(tuple(
                    p + way * n for p, n in zip(point, normal)))
        return [point for point, inside in zip(found, self.holds(found))
                if inside] if found else []

    def _on_walls(self, box):
        import numpy as np

        model, near = self.model, INWARD * _size(self.box)

        def there(point):
            return all(box[k] - near <= point[k] <= box[k + 3] + near
                       for k in range(3))
        if not self.shaped:
            corners = self.corners()
            normal = np.cross(corners[:, 1] - corners[:, 0],
                              corners[:, 2] - corners[:, 0])
            size = np.linalg.norm(normal, axis=1)
            kept = (size > 0) & (corners.min(axis=1) <= np.add(
                box[3:], near)).all(axis=1) & (corners.max(axis=1) >= np.add(
                    box[:3], -near)).all(axis=1)
            corners, normal = corners[kept], normal[kept] / size[kept][:, None]
            # few triangles, many places on each
            side = min(12, max(2, int(math.sqrt(
                8 * ASKED / max(1, len(corners))))))
            along = np.linspace(1e-3, 1 - 2e-3, side)
            step = max(1, len(corners) // ASKED)
            for (a, b, c), way in zip(corners[::step], normal[::step]):
                for u in along:
                    for v in along:
                        if u + v < 1:
                            point = a + u * (b - a) + v * (c - a)
                            if there(point):
                                yield point, way
            return
        for face in self.faces:
            if not _boxes_meet(model.getBoundingBox(2, face), box, near):
                continue
            low, high = model.getParametrizationBounds(2, face)
            pairs = [low[0] + u * (high[0] - low[0]) if k == 0
                     else low[1] + v * (high[1] - low[1])
                     for u in _ALONG for v in _ALONG for k in range(2)]
            points = model.getValue(2, face, pairs)
            normals = model.getNormal(face, pairs)
            for at in range(0, len(pairs), 2):
                point = points[3 * at // 2:3 * at // 2 + 3]
                if there(point) and model.isInside(
                        2, face, pairs[at:at + 2], True):
                    yield point, normals[3 * at // 2:3 * at // 2 + 3]


class BodiesApartStage:

    def body_words(self, tag) -> str:
        """What a person knows volume *tag* by: an imported body by its name
        on the page, not by the one in its file."""
        identity = next((known for known, record in self.entity_tags.items()
                         if record.get('kind') == 'volume'
                         and int(tag) in record['tags']), None)
        return ((self._body_label(identity) if identity else '')
                or self.region_name(tag) or f'V{int(tag)}')

    def _both_words(self, one, two) -> str:
        names = [self.body_words(body.tag) for body in (one, two)]
        if names[0] == names[1]:            # two parts of one body
            names = [f'{name} (V{body.tag})'
                     for name, body in zip(names, (one, two))]
        return ' and '.join(names)

    def _imported_volumes(self) -> set:
        return {int(tag) for record in self.entity_tags.values()
                if record.get('kind') == 'volume' for tag in record['tags']}

    def _built_pairs(self, imported_too=False) -> list:
        """The bodies without a wall in common, two by two, at least one of
        them built. The imported ones were cut into each other on import."""
        gmsh = self.gmsh
        tags = [int(tag) for _dim, tag in gmsh.model.getEntities(3)]
        if len(tags) < 2 or not hasattr(gmsh.model, 'occ'):
            return []
        shapes = {int(tag) for _dim, tag in gmsh.model.occ.getEntities(3)}
        imported = set() if imported_too else self._imported_volumes()
        bodies = [_Body(self, tag, tag in shapes) for tag in tags]
        return [(one, two) for at, one in enumerate(bodies)
                for two in bodies[at + 1:]
                if not {one.tag, two.tag} <= imported
                and _boxes_meet(one.box, two.box) and not one.faces & two.faces]

    def _fill_one_space(self, one, two) -> bool:
        """Whether the two bodies have a part in common."""
        occ = self.gmsh.model.occ
        if one.shaped and two.shaped:
            copies = made = ()
            try:
                copies = occ.copy([(3, one.tag), (3, two.tag)])
                made, _map = occ.intersect(copies[:1], copies[1:])
                copies = ()
                room = DEEP * min(_size(one.box), _size(two.box))
                boxes = [occ.getBoundingBox(*part) for part in made
                         if part[0] == 3 and occ.getMass(*part) > 0]
                return any(min(box[k + 3] - box[k] for k in range(3)) > room
                           for box in boxes)
            except Exception:                            # noqa: BLE001
                pass            # asked place by place
            finally:
                left = [*copies, *made]
                if left:
                    occ.remove(left, recursive=True)
        shared = [max(one.box[k], two.box[k]) for k in range(3)] + [
            min(one.box[k], two.box[k]) for k in range(3, 6)]
        return any(any(other.holds(places)) for body, other in (
            (one, two), (two, one)) for places in (body.places(shared),)
            if places)

    def refuse_shared_space(self) -> None:
        """Stop before a mesh with cells on top of each other (DP-8501)."""
        if not getattr(self, 'geometry_built', False) \
                or getattr(self, 'layer_columns', None):
            return
        for one, two in self._built_pairs():
            try:
                if not self._fill_one_space(one, two):
                    continue
            except _Unknown:
                said = (f'whether {self._both_words(one, two)} overlap could '
                        'not be checked before the mesh: look at it')
                if said not in self.warnings:
                    self.warnings.append(said)
                continue
            names = self._both_words(one, two)
            raise MeshFailure(
                f'{names} fill the same space, so there would be two meshes '
                'on top of each other there. ' + (
                    'In Build solid, join them with Union, cut one out of '
                    'the other with Difference, or use Fragment to keep both '
                    'with one mesh.' if one.shaped and two.shaped else
                    self._no_boolean(one, two)
                    + 'Move or resize the built body so that the two do not '
                      'overlap.'))

    @staticmethod
    def _no_boolean(one, two) -> str:
        """Why no Boolean step can mend it."""
        return ('Only OpenCASCADE solids can be cut into each other, not an '
                'imported surface mesh (STL, OBJ, PLY) or a solid of the '
                'built-in kernel: use STEP, IGES or BREP and the '
                'OpenCASCADE kernel to do that. ')

    def refuse_layers_from_one_edge(self, selected) -> None:
        """DP-8502. Stop where the layers of a body start from an edge that a
        body touching it has as well: MEASURED, also when that one gets none.

        Bodies that a step joined have that edge together. MEASURED: what
        stands out of a duct, cut with Fragment, has the edges of the opening
        in common with it, and its layers grow. Two boxes joined along one
        edge, or at a corner, had 99 and 18 folded cells; with layers on one
        of the two there were none. DP-8507: imported ones, of one file or of
        two, had as many.
        """
        chosen = {int(tag) for tag in selected}
        self._rims_of = {}
        for one, two in self._built_pairs(imported_too=True):
            if self._layers_part_at_a_join(one, two, chosen):
                names = self._both_words(one, two)
                raise LayerPlanRefusal(
                    f'{names} are joined only along an edge or at a corner, '
                    'and boundary layers on the walls of both would run into '
                    'each other there. Grow the layers on the walls of one of '
                    'the two only, move one so that they stand apart or have '
                    'a wall in common, or turn boundary layers off.')
            room = 1e-6 * min(_size(one.box), _size(two.box))
            if not (self._edges_meet(one.faces & chosen, two.faces, room)
                    or self._edges_meet(one.faces, two.faces & chosen, room)):
                continue
            names = self._both_words(one, two)
            both = one.shaped and two.shaped
            if both and not self._walls_meet(one, two):
                raise LayerPlanRefusal(
                    f'{names} touch only along an edge or at a corner, and a '
                    'boundary layer there would run into the other body. Move '
                    'one so that they stand apart or have a wall in common, '
                    'or join them with Fragment in Build solid and grow '
                    'the layers on the walls of one of the two only, or turn '
                    'boundary layers off.')
            raise LayerPlanRefusal(
                f'{names} touch, and each has a wall of its own there, so '
                'a boundary layer would start from edges that both have and '
                'run into the other body. ' + (
                    'In Build solid, use Fragment on the two to give them '
                    'one shared wall' if both else
                    self._no_boolean(one, two) + 'Otherwise move the two apart')
                + ', or turn boundary layers off.')

    def _layers_part_at_a_join(self, one, two, chosen) -> bool:
        """Whether layers of both start at an edge or a corner the two have
        in common, from walls that no wall between them connects there."""
        model = self.gmsh.model
        curves, points = self._rims(one.faces), self._rims(two.faces)
        shared = curves[0] & points[0], curves[1] & points[1]

        def walls(curve):
            return {int(face) for face in model.getAdjacencies(1, curve)[0]
                    if len(model.getAdjacencies(2, int(face))[0]) == 1}

        def of_both(faces):
            faces = faces & chosen
            return faces & one.faces and faces & two.faces
        if any(len(walls(curve)) > 2 and of_both(walls(curve))
               for curve in shared[0]):
            return True
        for point in shared[1]:
            fans = []
            for curve in model.getAdjacencies(0, point)[0]:
                there = walls(int(curve))
                for some in [there] if len(there) == 2 else [
                        {wall} for wall in there]:
                    near = [fan for fan in fans if fan & some]
                    fans = [fan for fan in fans if not fan & some]
                    fans.append(some.union(*near))
            held = [fan & chosen for fan in fans if fan & chosen]
            if any(fan & one.faces and other & two.faces
                   for at, fan in enumerate(held)
                   for number, other in enumerate(held) if number != at):
                return True
        return False

    def _walls_meet(self, one, two) -> bool:
        """Whether two solids that touch do so on a part of a wall: Fragment
        makes it one wall of both."""
        occ = self.gmsh.model.occ
        copies = made = ()
        try:
            first = occ.copy([(2, tag) for tag in sorted(one.faces)])
            copies = first
            second = occ.copy([(2, tag) for tag in sorted(two.faces)])
            copies = [*first, *second]
            made, _map = occ.intersect(first, second)
            copies = ()
            room = (DEEP * min(_size(one.box), _size(two.box))) ** 2
            return any(dim == 2 and occ.getMass(dim, tag) > room
                       for dim, tag in made)
        except Exception:                                # noqa: BLE001
            return True
        finally:
            left = [*copies, *made]
            if left:
                occ.remove(left, recursive=True)

    def _rims(self, faces) -> tuple:
        """The curves round *faces*, and the points at their ends."""
        model, asked = self.gmsh.model, frozenset(faces)
        kept = self.__dict__.setdefault('_rims_of', {})     # many bodies
        if asked in kept:
            return kept[asked]
        curves = {abs(int(tag)) for face in faces for _dim, tag in
                  model.getBoundary([(2, face)], combined=False,
                                    oriented=False)}
        kept[asked] = curves, {
            abs(int(tag)) for curve in curves for dim, tag in
            model.getBoundary([(1, curve)], combined=False, oriented=False)}
        return kept[asked]

    def _edges_meet(self, first, second, room) -> bool:
        """Whether an edge or a corner of *first* lies on another one of
        *second*. One that both have is no such place."""
        import numpy as np

        if not first or not second:
            return False
        kept = self.__dict__.setdefault('_rims_of', {})

        def box(dim, tag):
            if (dim, tag) not in kept:
                kept[dim, tag] = self.gmsh.model.getBoundingBox(dim, tag)
            return kept[dim, tag]
        for dim, some, others in zip(
                (1, 0), self._rims(first), self._rims(second)):
            few, many = sorted((
                [box(dim, tag) for tag in tags - both]
                for both in (some & others,) for tags in (some, others)),
                key=len)
            many = np.reshape(many, (-1, 6))
            if any((np.linalg.norm(many - one, axis=1) <= 4 * room).any()
                   for one in few):
                return True
        return False
