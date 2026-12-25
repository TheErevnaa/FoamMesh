"""Which surfaces of a solid made a cell zone lie inside the mesh.

DP-8944, DP-8943. Rotating or porous zone made every surface of the solid an
internal face. On the only solid of a case no wall was left, and the
background block was published as the mesh; on the middle solid of a duct the
duct lost its walls there. A surface lies inside the mesh where another body
that is meshed is on its other side; the others keep what they are.

Read from the triangles the case holds. DP-8960: the surface two solids share
is a row of one of them; the skin of each holds it (``bounding_surfaces``).
Where the solid or a body near it is not closed, a surface that touches no
other body and lies in none stays a wall.
"""
from __future__ import annotations

from foammesh.db import surface_intent as model

#: How far off a surface its two sides are asked for, as shares of the size
#: of the solid: close for a thin neighbour, wider for one drawn with facets
#: of its own.
_OFF = (1e-5, 1e-3)
#: Points asked for on all the surfaces of the solid, and the least on one.
_POINTS = 6000
_LEAST = 24
#: The share of the points of a surface that says something about it.
_SHARE = .01
#: How far off a surface a neighbour drawn with facets of its own is looked
#: for, and the share of its points that may meet none.
_FAR = 1e-2
_BARE = .05


def surfaces_of(document, volume_key) -> list[str]:
    """The surface rows of the volume *volume_key*; of no volume for ''."""
    return [str(key) for key, row in model._sorted_items(
        (document or {}).get('geometry') or {})
        if isinstance(row, dict) and model._text(row.get('gType')) == 'surface'
        and model._text(row.get('volume')) == str(volume_key)]


def _interface_sides(document, volume_key) -> dict[str, tuple]:
    """``{surface key: (relation, the region on its other side)}`` of the
    solid's sides of its interfaces: a surface two solids share is a side of
    each (DP-8960)."""
    document = document or {}
    rows = document.get('geometry') or {}
    reference, found = model.region_ref(volume_key), {}
    for relation in (document.get('surfaceRelations') or {}).values():
        if not hasattr(relation, 'get') or model._text(
                relation.get('kind')) not in model.INTERFACE_ROLES:
            continue
        ends = {}
        for side in ('owner', 'neighbour'):
            ends[side] = model._text(relation.get(f'{side}Region'))
            if not ends[side] and not model._flag(
                    relation.get('sharedSurface')):
                # Paired by hand with no region named: the surface's own body.
                ends[side] = model.region_ref(model._text((rows.get(
                    model._text(relation.get(f'{side}Surface'))) or {}).get(
                        'volume')))
        for side, other in (('owner', 'neighbour'), ('neighbour', 'owner')):
            surface = model._text(relation.get(f'{side}Surface'))
            if ends[side] == reference and surface in rows:
                found[surface] = relation, ends[other]
    return found


def interfaces_of(document, volume_key) -> dict[str, dict]:
    """``{surface key: relation}`` of its interfaces with other bodies."""
    return {surface: relation for surface, (relation, other)
            in _interface_sides(document, volume_key).items()
            if model.region_key(other) not in (None, str(volume_key))}


def bounding_surfaces(document, volume_key) -> list[str]:
    """The surfaces that close the solid: its own, and those of its
    interfaces that are a row of the other solid."""
    own = surfaces_of(document, volume_key)
    if not str(volume_key):
        return own
    return own + [key for key in _interface_sides(document, volume_key)
                  if key not in own]


def _volumes_with_surfaces(document) -> list[str]:
    return list(dict.fromkeys(
        model._text(row.get('volume')) for row in (
            (document or {}).get('geometry') or {}).values()
        if isinstance(row, dict)
        and model._text(row.get('gType')) == 'surface'))


def _closed(triangles):
    """*triangles* as a closed polydata, or ``None`` when it has a gap."""
    import numpy as np

    from .clear_point import wall_of

    corners = triangles.reshape(-1, 3)
    low = corners.min(axis=0)
    step = float(np.linalg.norm(corners.max(axis=0) - low)) * 1e-6
    if not step > 0:
        return None
    places, first, index = np.unique(
        np.round((corners - low) / step), axis=0, return_index=True,
        return_inverse=True)
    faces = index.reshape(-1, 3)
    faces = faces[(faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2])
                  & (faces[:, 2] != faces[:, 0])]
    edges = np.sort(np.concatenate(
        [faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1)
    _edge, count = np.unique(edges, axis=0, return_counts=True)
    if not len(count) or (count % 2).any():
        return None
    return wall_of(faces.tolist(), corners[first].tolist())[0]


def _spots(triangles, count):
    """``(points, unit normals)`` spread over *triangles* by their area."""
    import numpy as np

    one, two = (triangles[:, end] - triangles[:, 0] for end in (1, 2))
    normals = np.cross(one, two)
    size = np.linalg.norm(normals, axis=1)
    if not size.sum() > 0:
        return np.zeros((0, 3)), np.zeros((0, 3))
    draw = np.random.default_rng(0)     # the same points each time
    chosen = draw.choice(len(size), count, p=size / size.sum())
    u, v = draw.random(count), draw.random(count)
    over = u + v > 1
    u[over], v[over] = 1 - u[over], 1 - v[over]
    return (triangles[chosen, 0] + u[:, None] * one[chosen]
            + v[:, None] * two[chosen]), (
                normals[chosen] / size[chosen][:, None])


def walls_of_zone(document, triangles, volume_key, *, around=False,
                  points=(), shapes=None, walls_shared=False) -> set[str]:
    """The surfaces of the solid *volume_key* that are walls of the mesh.

    *triangles* gives the ``(n, 3, 3)`` triangles of a surface row, in
    metres, or ``None``; *shapes* holds those of the drawn volume rows that
    hold a space of the mesh. *around* says
    that the space outside every body is meshed; so do the *points* of the
    regions, when one of them lies there. Where the solid stands inside
    another body and against its wall, the wall is that body's; with
    *walls_shared* the solid's own surface there is a wall too.
    """
    import numpy as np

    from .zone_cells import inside

    document = document if isinstance(document, dict) else {}
    key = str(volume_key)
    own, unread = {}, False
    for surface in bounding_surfaces(document, key):
        found = triangles(surface)
        if found is None or not len(found):
            unread = True
            continue
        own[surface] = np.asarray(found, dtype=float).reshape(-1, 3, 3)
    if around or not own:
        return set()
    every = np.concatenate(list(own.values()))
    skin = None if unread else _closed(every)
    low, high = every.min(axis=(0, 1)), every.max(axis=(0, 1))
    size = float(np.linalg.norm(high - low))
    points = [tuple(float(value) for value in point) for point in points]
    # What an interface of the solid is, it stays: never a wall.
    joined = set(interfaces_of(document, key)) if key else set()

    bodies = {}
    for name, row in (document.get('geometry') or {}).items():
        if not isinstance(row, dict) or str(name) == key:
            continue
        if model._text(row.get('gType')) == 'volume':
            drawn = (shapes or {}).get(str(name))
            if drawn is not None:
                bodies.setdefault(str(name), []).append(drawn)
    for body in _volumes_with_surfaces(document):
        # Loose surfaces close around the space together or not at all.
        for name in bounding_surfaces(document, body) if body != key else ():
            found = triangles(name)
            if found is not None and len(found):
                bodies.setdefault(body, []).append(
                    np.asarray(found, dtype=float).reshape(-1, 3, 3))
    if skin is None:
        return _touching_nothing(own, bodies, points) - joined
    held = np.zeros(len(points), dtype=bool)
    if points:
        held |= inside(skin, points)
    reached = bool(held.any()) or not points
    near = []
    for parts in bodies.values():
        part = np.concatenate(parts)
        room = _OFF[-1] * size
        meets = ((part.min(axis=(0, 1)) <= high + room)
                 & (part.max(axis=(0, 1)) >= low - room)).all()
        if not meets and held.all():
            continue
        closed = _closed(part)
        if closed is None:
            if meets or not held.all():
                return _touching_nothing(own, bodies, points) - joined
            continue
        if points:
            held |= inside(closed, points)
        if meets:
            near.append(closed)
    if not held.all():
        return set()                # the space outside the bodies is meshed

    area = {name: float(np.linalg.norm(np.cross(
        part[:, 1] - part[:, 0], part[:, 2] - part[:, 0]), axis=1).sum())
        for name, part in own.items()}
    total = sum(area.values()) or 1.0
    walls = set()
    for name, part in own.items():
        if name in joined:
            continue
        count = max(_LEAST, int(_POINTS * area[name] / total))
        spots, normals = _spots(part, count)
        shared = np.zeros(len(spots), dtype=bool)
        inner = np.zeros(len(spots), dtype=bool)
        for off in _OFF if near else ():
            sides = [spots + sign * off * size * normals for sign in (1, -1)]
            within = [inside(skin, side) for side in sides]
            for body in near:
                holds = [inside(body, side) for side in sides]
                for end in (0, 1):
                    shared |= holds[end] & ~within[end] & within[1 - end]
                    inner |= holds[end] & within[end]
        if shared.sum() > _SHARE * len(spots):
            continue
        if inner.sum() > _SHARE * len(spots) and not walls_shared:
            continue
        walls.add(name)
    if len(walls) == len(own) and not reached:
        return set()                # off the mesh: the run says so by name
    return walls


def _touching_nothing(own, bodies, points) -> set[str]:
    """DP-8960. The surfaces of *own* that touch no other body and lie in
    none, for a solid whose inside, or that of a body near it, cannot be told.

    Every surface was taken to lie inside, and the solid lost its outer walls
    without a word. A body that is not closed holds what is well inside its
    box. A region point outside every box says that the space round the
    bodies is meshed: no surface is a wall then, and none of a flat sheet,
    which holds no space.
    """
    import numpy as np

    from .touching_walls import OFF_SHARE, share_off
    from .zone_cells import inside

    parts = [np.concatenate(found) for found in bodies.values()]
    every = np.concatenate(list(own.values()))
    boxes = [(part.min(axis=(0, 1)), part.max(axis=(0, 1)))
             for part in (every, *parts)]
    if any(not any((low <= point).all() and (point <= high).all()
                   for low, high in boxes) for point in points):
        return set()
    size = float(np.linalg.norm(boxes[0][1] - boxes[0][0]))
    if (boxes[0][1] - boxes[0][0]).min() <= size * 1e-6:
        return set()
    walls = set()
    for name, part in own.items():
        spots, _normals = _spots(part, _LEAST * 4)
        for (low, high), body in zip(boxes[1:], parts):
            if share_off(part, body) < 1 - OFF_SHARE:
                break
            closed = _closed(body)
            within = (inside(closed, spots) if closed is not None else
                      ((spots > low + _FAR * size)
                       & (spots < high - _FAR * size)).all(axis=1))
            if np.asarray(within).mean() > .5:
                break
        else:
            walls.add(name)
    return walls


def contacts_of_zone(document, triangles, volume_key, faces, *,
                     outside=False, shapes=None) -> tuple[set, list, list]:
    """DP-8943. What lies on the internal *faces* of the solid *volume_key*.

    snappyHexMesh is given the surfaces of each solid. The wall of a
    neighbour that lies on an internal face stands in the way of the mesh, so
    it is left out. ``(left out, in part, open)``: the surfaces of the
    neighbours that lie wholly on the *faces*; those that do only in part;
    and, where a wall is left out, the *faces* that reach past every
    neighbour. *outside* says that the
    space outside the bodies is meshed. Nothing is said of a solid or a
    neighbour that is not closed.
    """
    import numpy as np

    from .touching_walls import OFF_SHARE, share_off
    from .zone_cells import inside

    key, faces = str(volume_key), {str(face) for face in faces}
    parts = {}
    for body in _volumes_with_surfaces(document):
        for name in bounding_surfaces(document, body):
            found = triangles(name)
            if found is not None and len(found):
                parts.setdefault(body, {})[name] = np.asarray(
                    found, float).reshape(-1, 3, 3)
    own = parts.pop(key, {})
    faces &= set(own)
    if not faces:
        return set(), [], []
    every = np.concatenate(list(own.values()))
    skin = _closed(every)
    if skin is None:
        return set(), [], []
    low, high = every.min(axis=(0, 1)), every.max(axis=(0, 1))
    size = float(np.linalg.norm(high - low))
    room = _FAR * size
    near = {}
    for name, body in [*((name, np.concatenate(list(rows.values())))
                         for name, rows in parts.items()),
                       *(shapes or {}).items()]:
        if ((body.min(axis=(0, 1)) <= high + room)
                & (body.max(axis=(0, 1)) >= low - room)).all():
            near[name] = _closed(body)
            if near[name] is None:
                return set(), [], []
    beside, past = set(), []
    for face in sorted(faces):
        spots, normals = _spots(own[face], _LEAST * 20)
        met = np.zeros(len(spots), dtype=bool)
        for off in (*_OFF, _FAR):
            sides = [spots + sign * off * size * normals for sign in (1, -1)]
            within = [inside(skin, side) for side in sides]
            for name, body in near.items():
                holds = [inside(body, side) for side in sides]
                for end in (0, 1):
                    out = holds[end] & ~within[end] & within[1 - end]
                    met |= holds[end]
                    if off != _FAR and (out & ~holds[1 - end]).sum() \
                            > _SHARE * len(spots):
                        beside.add(name)
        if not outside and (~met).sum() > _BARE * len(spots):
            past.append(face)
    kept = np.concatenate([own[face] for face in sorted(faces)])
    left, partly = set(), []
    for name in sorted(beside & set(parts)):
        for wall, part in parts[name].items():
            if wall in own:                     # one surface of both
                continue
            if ((part.min(axis=(0, 1)) > high + room)
                    | (part.max(axis=(0, 1)) < low - room)).any():
                continue
            off = share_off(part, kept)
            if off <= OFF_SHARE:
                left.add(wall)
            elif off < 1 - OFF_SHARE:
                partly.append(wall)
    # Where no wall is left out the neighbours' walls still hold the mesh: a
    # solid that reaches out of a duct is a zone only as far as the duct goes.
    return left, partly, past if left else []


def _drawn_walls(document) -> dict:
    """``{volume key: triangles}`` of the drawn shapes that hold a space of
    the mesh: the bounding box, and a shape a person made a boundary."""
    from foammesh.openfoam.case_builder import CaseBuilder

    geometry = document.get('geometry') or {}
    bounding = model._text((document.get('baseGrid') or {}).get(
        'boundingHex6'))
    found = {}
    for key, row in geometry.items():
        if (not isinstance(row, dict)
                or model._text(row.get('gType')) != 'volume'
                or model._text(row.get('shape')) not in (
                    'hex', 'hex6', 'cylinder', 'sphere')
                or model._text(row.get('cfdType')) == 'cellZone'):
            continue
        if str(key) != bounding and not any(
                model._text(geometry[name].get('surfaceRole'))
                == model.EXTERNAL
                and model._text(geometry[name].get('intentOrigin'))
                in model.STATED_ORIGINS
                for name in surfaces_of(document, key)):
            continue
        shape = CaseBuilder.drawn_shape_triangles({
            'shape': model._text(row.get('shape')),
            **{field: [float((row.get(field) or {})[axis]) for axis in 'xyz']
               for field in ('point1', 'point2')},
            'radius': float(row.get('radius') or 0),
            'bore': float(row.get('innerRadius') or 0)})
        if shape is not None:
            found[str(key)] = shape
    return found


def _reader(db, document):
    """The triangles of a surface row of the case *db* holds."""
    from .touching_walls import triangles_of

    rows = document.get('geometry') or {}
    read = getattr(db, 'geometryPolyData', None)

    def triangles(surface):
        path = model._text((rows.get(surface) or {}).get('path'))
        try:
            return triangles_of(read(path)) if path and read else None
        except KeyError:
            return None

    return triangles


def zone_contacts(db, document, volume_key, faces) -> tuple[set, list, list]:
    """:func:`contacts_of_zone` of the case *db* holds, on the route that
    meshes the space round the points of the regions."""
    from foammesh.core.mesh import farfield_spec

    from .zone_cells import inside

    triangles, drawn = _reader(db, document), _drawn_walls(document)
    points = [[float(row['point'][axis]) for axis in 'xyz'] for row in (
        document.get('region') or {}).values()]
    outside = farfield_spec.read(db).enabled
    if points and not outside:
        import numpy as np

        held = np.zeros(len(points), dtype=bool)
        bodies = {str(row.get('volume') or '') for row in (
            document.get('geometry') or {}).values() if model._is_surface(row)}
        skins = list(drawn.values())
        for body in bodies:
            own = [part for part in map(
                triangles, bounding_surfaces(document, body)) if part is not None
                and len(part)]
            if own:
                skins.append(np.concatenate(own))
        for part in skins:
            closed = _closed(np.asarray(part, float).reshape(-1, 3, 3))
            if closed is not None:
                held |= inside(closed, points)
        outside = not held.all()
    return contacts_of_zone(document, triangles, volume_key, faces,
                            outside=outside, shapes=drawn)


def not_in_one(db, document, joined, point, spaces) -> list:
    """The *spaces* (each with its ``seed``) that are not in the bodies of
    one of *joined* together with *point*."""
    import numpy as np

    from .zone_cells import inside

    triangles = _reader(db, document)
    asked = [point, *(space.seed for space in spaces)]
    apart = np.ones(len(spaces), dtype=bool)
    for bodies in joined:
        held = np.zeros(len(asked), dtype=bool)
        for body in bodies:
            closed = _closed(np.concatenate([
                np.asarray(triangles(key), float).reshape(-1, 3, 3)
                for key in bounding_surfaces(document, body)]))
            if closed is not None:
                held |= inside(closed, asked)
        if held[0]:
            apart &= ~held[1:]
    return [space for space, kept in zip(spaces, apart) if kept]


def outlines_of(db, document, joined, seeds) -> dict[str, tuple]:
    """``{seed: (names of the bodies, low, high)}`` of the *seeds* (``(name,
    point)``) that lie in one of *joined*, the bodies that are one space.

    DP-8960. Cells go through a body with an internal face or an interface,
    and round a cell zone, so its region was not held to it: one that ran out
    into the background block passed. It is held to the outline of all the
    bodies, if its own have a wall: with none they stand free in the space
    round them.
    """
    import numpy as np

    from foammesh.core.quantities import names_text

    from .zone_cells import inside

    triangles = _reader(db, document)
    rows = document.get('geometry') or {}
    shapes = {}
    for body in _volumes_with_surfaces(document) if joined and seeds else ():
        found = [triangles(key) for key in bounding_surfaces(document, body)]
        found = [np.asarray(part, float).reshape(-1, 3, 3)
                 for part in found if part is not None and len(part)]
        if found:
            shapes[body] = np.concatenate(found)
    if not shapes:
        return {}
    every = np.concatenate(list(shapes.values()))
    low, high = every.min(axis=(0, 1)), every.max(axis=(0, 1))
    outlines = {}
    for bodies in joined:
        bodies = [body for body in shapes if body in bodies]
        if not any(model._text(rows[key].get('surfaceRole')) == model.EXTERNAL
                   for body in bodies for key in surfaces_of(document, body)):
            continue
        held = np.zeros(len(seeds), dtype=bool)
        for body in bodies:
            closed = _closed(shapes[body])
            if closed is not None:
                held |= inside(closed, [point for _name, point in seeds])
        names = names_text(model._text((rows.get(body) or {}).get('name'))
                           or body for body in bodies)
        outlines.update({
            str(name): (names, low.tolist(), high.tolist())
            for (name, _point), within in zip(seeds, held) if within})
    return outlines


def outer_walls(db, document, volume_key, *, seeded=True) -> set[str]:
    """:func:`walls_of_zone` of the case *db* holds. *seeded* says that the
    mesh is the space round the points of the regions (snappyHexMesh), and
    not the solids themselves."""
    from foammesh.core.mesh import farfield_spec

    triangles = _reader(db, document)
    try:
        points = [[float(row['point'][axis]) for axis in 'xyz'] for row in (
            document.get('region') or {}).values()] if seeded else []
        return walls_of_zone(
            document, triangles, volume_key,
            around=farfield_spec.read(db).enabled, points=points,
            shapes=_drawn_walls(document), walls_shared=not seeded)
    except (KeyError, TypeError, ValueError):
        return set()                # a row nothing can be read of


__all__ = ('bounding_surfaces', 'contacts_of_zone', 'interfaces_of',
           'not_in_one', 'outer_walls', 'outlines_of', 'surfaces_of',
           'walls_of_zone', 'zone_contacts')
