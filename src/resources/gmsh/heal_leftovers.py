"""The old faces and edges Gmsh leaves beside a body it healed (DP-9441).

MEASURED (Gmsh 4.15.2): ``occ.healShapes`` of named bodies puts new faces in
the body and leaves every old one loose in the model: a sound box had 12
surfaces instead of 6. It numbers all surfaces again, so an old one is known
by its shape and not by its number.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager


def _near(a, b) -> bool:
    size = max(map(abs, a + b)) or 1.
    return all(abs(x - y) <= 1e-9 * size for x, y in zip(a, b))


def _shape(occ, item) -> tuple:
    """Where an entity is, and how large it is. A face that a repair turned
    over has a negative area (DP-9450)."""
    return (tuple(occ.getBoundingBox(*item)),
            (*occ.getCenterOfMass(*item), abs(occ.getMass(*item))))


def _matches(shape, others):
    return next((n for n, other in enumerate(others) if all(
        _near(a, b) for a, b in zip(shape, other))), None)


def _bounding(gmsh, dim) -> set:
    """The entities of *dim* that bound one of the next dimension."""
    model, found = gmsh.model, set()
    for _dim, tag in model.occ.getEntities(dim + 1):
        loops = (model.occ.getSurfaceLoops if dim == 2
                 else model.occ.getCurveLoops)(tag)[1]
        # one that only lies inside is the user's own, and is no old face
        inside = {t for d, t in model.mesh.getEmbedded(dim + 1, tag)
                  if d == dim}
        found |= {abs(int(t)) for loop in loops for t in loop} - inside
    return found


def _loose(gmsh, dim, bounding=None) -> list:
    used = _bounding(gmsh, dim) if bounding is None else bounding
    return [(int(d), int(t)) for d, t in gmsh.model.occ.getEntities(dim)
            if int(t) not in used]


@contextmanager
def taken_away(gmsh, selection):
    """Heal *selection* inside this; its old faces and edges are gone after.

    What was loose before stays, and so does everything when the healing did
    not give a body back for each one: the faces are then all there is.
    """
    raw = vars(gmsh).get('_t', gmsh)                    # past the log
    occ = raw.model.occ
    occ.synchronize()
    top = max((int(d) for d, _t in selection), default=0)
    count, old = len(occ.getEntities(top)), {}
    for dim in range(min(top, 3) - 1, 0, -1):
        bounding = _bounding(raw, dim)
        old[dim] = ([_shape(occ, (dim, t)) for t in sorted(bounding)],
                    [_shape(occ, i) for i in _loose(raw, dim, bounding)])
    yield
    occ.synchronize()
    if len(occ.getEntities(top)) < count:
        return
    for dim, (faces, loose) in old.items():
        left, bounding = [], _bounding(raw, dim)
        edges = dim == 2 and {
            int(c) for t in bounding for loop in occ.getCurveLoops(t)[1]
            for c in loop}
        # of two in one place, the one on the edges of the body is the old one
        for item in sorted(_loose(raw, dim, bounding), key=lambda i: bool(
                edges) and any(int(c) in edges for loop in occ.getCurveLoops(
                    i[1])[1] for c in loop)):
            shape = _shape(occ, item)
            own = _matches(shape, loose)
            if own is not None:
                loose.pop(own)
            elif _matches(shape, faces) is not None:
                left.append(item)
        if left:
            gmsh.model.occ.remove(left, recursive=True)
            occ.synchronize()


# -- what the healed bodies are joined to ------------------------------------ #

def _place(occ, item) -> tuple:
    """:func:`_shape`, of a point too."""
    return _shape(occ, item) if item[0] else (
        tuple(occ.getBoundingBox(*item)),)


def nearest(occ, place, others) -> tuple:
    """The one of *others* in, or nearest to, *place*."""
    place = [v for part in place for v in part]
    return min(others, key=lambda other: sum(
        abs(a - b) for a, b in zip(place, (
            v for part in _place(occ, other) for v in part))))


def _faces_of(gmsh) -> dict:
    """``{solid: its faces}``."""
    return {int(tag): {abs(int(t)) for t in
                       gmsh.model.getAdjacencies(3, tag)[1]}
            for _dim, tag in gmsh.model.occ.getEntities(3)}


def _embedded(gmsh, faces) -> set:
    """What lies in the solids of *faces* and in their faces."""
    inside = gmsh.model.mesh.getEmbedded
    return {(int(d), int(t)) for solid, around in faces.items()
            for at in ((3, solid), *((2, face) for face in around))
            for d, t in inside(*at)}


def joints(gmsh) -> tuple:
    """How the solids of the model hold together: how many there are, how
    many share a wall and how large the walls are, and what lies in them."""
    occ, faces = gmsh.model.occ, _faces_of(gmsh)
    sides = {}
    for solid, around in faces.items():
        for face in around:
            sides.setdefault(face, []).append(solid)
    walls = {face: tuple(sorted(of)) for face, of in sides.items()
             if len(of) > 1}
    inside = _embedded(gmsh, faces)
    return (len(faces), len(set(walls.values())), sum(
        occ.getMass(2, t) for t in walls), *(
            part for dim in range(3) for part in (
                sum(d == dim for d, _t in inside),
                sum(occ.getMass(d, t) for d, t in inside if d == dim)
                if dim else 0)))


def same_joints(before, after) -> bool:
    """A repair may move a wall by its tolerance, and no more."""
    return all(abs(a - b) <= 1e-3 * abs(a) for a, b in zip(before, after))


def _poles_of(gmsh, face) -> set:
    """The lines of no length around *face*: 1.2e-12 m at the tip of a cone
    1 m high (measured), so one is told by the size of its face (DP-9448)."""
    occ = gmsh.model.occ
    around = {abs(int(c)) for c in gmsh.model.getAdjacencies(2, face)[1]}
    least = around and 1e-9 * abs(occ.getMass(2, face)) ** .5
    return {curve for curve in around if occ.getMass(1, curve) < least}


def with_poles(gmsh, selection) -> list:
    """The solids of *selection* with a face that closes in a point, as a
    ball's does and a cone's: it has a line of no length there."""
    faces = _faces_of(gmsh)
    return [(dim, tag) for dim, tag in selection if dim == 3 and any(
        _poles_of(gmsh, face) for face in faces.get(tag, ()))]


def _made_again(gmsh, body) -> None:
    """The solid *body* made once more of the faces it has.

    MEASURED (DP-9445, Gmsh 4.15.2): every healing takes the lines of no
    length off a face, and no mesh can be made of a ball or a cone without
    them. Making the solid again puts them back; nothing else does.
    """
    occ, tag = gmsh.model.occ, body[1]
    with taken_away(gmsh, [body]):
        shells = [[abs(int(face)) for face in shell]
                  for shell in occ.getSurfaceLoops(tag)[1]]
        occ.remove([body])
        occ.addVolume([occ.addSurfaceLoop(shell) for shell in shells], tag)


def heal(gmsh, selection, repairs) -> list:
    """Heal *selection* and join it again to what it was joined to.

    MEASURED (DP-9442, DP-9444, Gmsh 4.15.2): the healed body gets a wall of
    its own where it shared one, and a sheet, line or point in it lies loose.
    A fragment of these bodies and of what lay in them joins them as before.
    Only they take part: a body that merely touches is left as it is.
    """
    raw = vars(gmsh).get('_t', gmsh)                    # past the log
    occ = raw.model.occ
    occ.synchronize()
    solids = {tag for dim, tag in selection if dim == 3}
    faces = _faces_of(raw) if solids else {}
    own = {tag: faces[tag] for tag in solids if tag in faces}
    within = {tag: _embedded(raw, {tag: around})
              for tag, around in own.items()}
    # each body that shares a wall with a healed one, or holds something
    joined = [_place(occ, (3, tag)) for tag, around in faces.items()
              if within.get(tag) or any(
                  around & walls for other, walls in own.items()
                  if other != tag)
              or tag in own and any(around & walls for other, walls
                                    in faces.items() if other != tag)]
    inside = [(dim, _place(occ, (dim, tag)))
              for dim, tag in sorted(set().union(*within.values()))]
    poled = [_place(occ, item) for item in with_poles(raw, selection)]
    with taken_away(gmsh, selection):
        out = gmsh.model.occ.healShapes(selection, *repairs)
    healed = occ.getEntities(3) if poled else ()
    bare = {nearest(occ, at, healed) for at in poled} if healed else set()
    for body in sorted(bare - set(with_poles(raw, bare))):
        _made_again(gmsh, body)
    closed(gmsh, repairs[0])
    if not joined:
        return list(out)
    left = occ.getEntities(3)
    if not left:
        return list(out)
    bodies = list(dict.fromkeys(nearest(occ, at, left) for at in joined))
    tools = [
        item for dim in (2, 1, 0) for item in occ.getEntities(dim)
        if not len(raw.model.getAdjacencies(*item)[0])
        and _matches(_place(occ, item), [
            place for of, place in inside if of == dim]) is not None]
    if len(bodies) + len(tools) < 2:
        return list(out)
    made = gmsh.model.occ.fragment(bodies, tools)[0]
    occ.synchronize()
    return list(made)


# -- what a repair of the whole import takes away ---------------------------- #

#: Faces that never close in a point.
PLAIN_FACES = ('Plane', 'Cylinder', 'Torus')


def poles(gmsh) -> int:
    """How many lines of no length the faces of the model have."""
    return len(set().union(*(
        _poles_of(gmsh, tag) for _dim, tag in gmsh.model.getEntities(2))))


def measures(gmsh) -> tuple:
    """The poles of the model, and the volume and the area it has."""
    occ = gmsh.model.occ
    return (poles(gmsh), *(sum(occ.getMass(*item) for item
                               in gmsh.model.getEntities(dim))
                           for dim in (3, 2)))


def same_shape(before, after) -> bool:
    """Whether a repair kept the poles, and the volume and the area but for
    the small part it is there to change."""
    return after[0] >= before[0] and all(
        abs(new - old) <= 1e-3 * old
        for old, new in zip(before[1:], after[1:]))


def _made_anew(gmsh, tags, sewing=False) -> dict:
    """Make the solids *tags* once more of the faces they have; returns
    ``{old face: new face}`` for the faces that were replaced by it. A wall
    of two solids is replaced once, for both."""
    raw = vars(gmsh).get('_t', gmsh)                    # past the log
    occ, new = raw.model.occ, {}
    occ.synchronize()
    for tag in tags:
        around = _faces_of(raw)[tag]
        places = {face: _place(occ, (2, face)) for face in around}
        shells = [[new.get(abs(int(face)), abs(int(face))) for face in shell]
                  for shell in occ.getSurfaceLoops(tag)[1]]
        with taken_away(gmsh, [(3, tag)]):
            gmsh.model.occ.remove([(3, tag)])
            gmsh.model.occ.addVolume([
                gmsh.model.occ.addSurfaceLoop(
                    shell, sewing=sewing and len(shell) > 1)
                for shell in shells], tag)
        now = _faces_of(raw)[tag]
        fresh = [(2, face) for face in sorted(now - set(around))
                 if face not in new.values()]
        for face in sorted(around - now - set(new)):
            if fresh:
                made = nearest(occ, places[face], fresh)
                fresh.remove(made)
                new[face] = made[1]
    return new


def poles_back(gmsh) -> dict:
    """Make every solid with a face that may close in a point again.

    DP-9448. No repair of the importer may be on: Gmsh repairs what it makes
    with them too.
    """
    raw = vars(gmsh).get('_t', gmsh)
    raw.model.occ.synchronize()
    return _made_anew(gmsh, [
        tag for tag, around in sorted(_faces_of(raw).items())
        if any(raw.model.getType(2, face) not in PLAIN_FACES
               for face in around)])


def torn(gmsh) -> list:
    """The solids whose faces do not hold together: a line that is there for
    one face only, once. The seam of a cylinder is there twice."""
    occ, found = gmsh.model.occ, []
    for tag, around in sorted(_faces_of(gmsh).items()):
        times = Counter(abs(int(curve)) for face in around for loop
                        in occ.getCurveLoops(face)[1] for curve in loop)
        ends = set().union(*(_poles_of(gmsh, face) for face in around))
        if any(count == 1 and curve not in ends
               for curve, count in times.items()):
            found.append(tag)
    return found


def closed(gmsh, tolerance) -> dict:
    """Sew the faces of every torn solid together again, and of every one
    with a face turned over.

    MEASURED (DP-9450, Gmsh 4.15.2): "Fix small edges" takes a short edge out
    of the faces at its ends and leaves the face between them as it was. The
    faces then have edges of their own, and no volume mesh can be made. Sewn
    once more, each shell on its own, the body holds together and has the
    volume the repair gave it. The bore of a pipe is turned over by it: the
    area of that face is negative and the volume too large.
    """
    raw = vars(gmsh).get('_t', gmsh)
    raw.model.occ.synchronize()
    tags = sorted({*torn(raw), *(
        tag for tag, around in _faces_of(raw).items()
        if any(raw.model.occ.getMass(2, face) < 0 for face in around))})
    if not tags:
        return {}
    held = raw.option.getNumber('Geometry.Tolerance')
    raw.option.setNumber('Geometry.Tolerance', max(held, tolerance))
    try:
        return _made_anew(gmsh, tags, sewing=True)
    finally:
        raw.option.setNumber('Geometry.Tolerance', held)


# -- a repair taken back for one body ---------------------------------------- #

def bodies(gmsh) -> list:
    """``(tag, place, area)`` of each solid."""
    occ = gmsh.model.occ
    return [(tag, _place(occ, (3, tag)),
             sum(occ.getMass(2, face) for face in around))
            for tag, around in sorted(_faces_of(gmsh).items())]


def was(body, plain):
    """Which of the bodies *plain*, read without a repair, *body* was."""
    box = body[1][0]
    size = max(abs(b - a) for a, b in zip(box[:3], box[3:]))
    near = [(gap, n) for n, one in enumerate(plain) for gap in [max(
        abs(a - b) for a, b in zip(box, one[1][0]))] if gap <= 1e-2 * size]
    # of two in one box (a ball in a ball) the one as large
    return min(near, key=lambda item: abs(
        abs(plain[item[1]][1][1][-1]) - abs(body[1][1][-1])))[1] \
        if near else None


def sound(body, before) -> bool:
    """Whether a repair left the volume and the area of a body as they were,
    but for the small part it is there to change."""
    return all(abs(new - old) <= 1e-3 * abs(old) for new, old in (
        (body[1][1][-1], before[1][1][-1]), (body[2], before[2])))


def spoiled(gmsh, before) -> list:
    """``(tag, the body it was)`` of each solid that a repair left open or of
    another size than it is in *before*, the bodies without a repair."""
    is_open, found = set(torn(gmsh)), []
    for body in bodies(gmsh):
        at = was(body, before)
        if at is not None and (
                body[0] in is_open or not sound(body, before[at])):
            found.append((body[0], before[at]))
    return found


def put_in_place(gmsh, tag, path) -> tuple:
    """Take the solid *tag* out and the one of the file *path* in; returns
    its tag and ``{old face: new face}``."""
    occ, new = gmsh.model.occ, {}
    around = _faces_of(gmsh)[tag]
    places = {face: _place(occ, (2, face)) for face in around}
    # the faces of a neighbour stay
    occ.remove([(3, tag)], recursive=True)
    (made,) = [t for d, t in occ.importShapes(str(path)) if d == 3]
    occ.synchronize()
    fresh = [(2, face) for face in sorted(_faces_of(gmsh)[made])]
    for face in sorted(around):
        if fresh:
            at = nearest(occ, places[face], fresh)
            fresh.remove(at)
            new[face] = at[1]
    return made, new
