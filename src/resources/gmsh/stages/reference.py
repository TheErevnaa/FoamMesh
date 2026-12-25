"""DP-8548. The fine CAD surface a mesh is measured against.

Its elements are sized by the curvature, so many round a circle. Towards the
tip of a cone the circles shrink to nothing, and with them the elements, for
as long as the smallest size lets them: every halving of the radius costs as
much as the one before, and where Frontal-Delaunay gives up Gmsh turns to
MeshAdapt. MEASURED (Gmsh 4.15.2, 200 mm high): not made in 4 minutes on a
radius of 50 mm, and in 27 s on 20 mm with a smallest size of 1 mm.

An element of size ``h`` on a radius ``r`` lies ``h * h / (8 * r)`` off the
surface. So near such a tip the size goes with the root of the distance and not
with the distance: the surface is then as far off there as at the wide end,
and the number of its elements has an end.

DP-8570. It is made with sizes of its own, not with those of the person's mesh.
MEASURED on a cylinder of 20 mm: a smallest size of 5 mm put the surface 34
times as far off, a size factor of 3 16 times.

DP-8549. Gmsh writes a face to a BREP where no volume stands on it, and else
the volume, and only what OpenCASCADE made. The volumes made with grown layers
are not: MEASURED on a cone, its 1,403 bytes became the 192 of an empty file,
and of two bodies the one without layers alone was left. So the CAD is written
before the layers are grown (:func:`write`), and :func:`shape` says later
whether the model still has the faces it had then.
"""
from __future__ import annotations

import math
from contextlib import contextmanager

import numpy as np

LEAST, SWITCH = 'Mesh.MeshSizeMin', 'Mesh.AlgorithmSwitchOnFailure'
#: What the surface is made with, whatever the person's mesh is made with.
#: Algorithm 6: Frontal-Delaunay. MeshAdapt, which Automatic takes for a curved
#: surface, never ends at a tip.
OWN = {'Mesh.Algorithm': 6, 'Mesh.ElementOrder': 1, 'Mesh.MeshSizeFactor': 1,
       'Mesh.RecombineAll': 0, 'Mesh.SubdivisionAlgorithm': 0,
       'Mesh.MeshSizeExtendFromBoundary': 1, 'Mesh.MeshOnlyVisible': 0,
       'Mesh.MeshOnlyEmpty': 0}
#: The most triangles: MEASURED, 35,000 are made in a second.
MOST = 400_000
#: Places along each parameter where a surface is read for :func:`smallest`.
READ = 12
#: Surfaces that may end in a point of no radius do so on an edge of none.
ROUND = ('Plane', 'Cylinder', 'Sphere', 'Torus')


def write(gmsh, path) -> bool:
    """Write the CAD of the current model to the BREP *path*; ``False``, and
    nothing written, where that would not be all of the model."""
    model = gmsh.model
    if not model.occ.getEntities(2) or any(
            set(model.getEntities(dim)) - set(model.occ.getEntities(dim))
            for dim in (2, 3)):
        return False
    said = gmsh.option.getNumber('General.Verbosity')
    gmsh.option.setNumber('General.Verbosity', min(said, 2))
    try:
        gmsh.write(path)
    finally:
        gmsh.option.setNumber('General.Verbosity', said)
    return True


def shape(gmsh) -> tuple:
    """What tells the CAD faces of the model from others, and its volumes."""
    occ = gmsh.model.occ
    return tuple(gmsh.model.getEntities(3)), tuple(
        (tag, occ.getMass(2, tag), *occ.getCenterOfMass(2, tag))
        for _dim, tag in occ.getEntities(2))


def pointed(gmsh) -> list:
    """``(surfaces and curves there, tip, how far they reach)`` of every point
    a surface narrows to with a radius that goes to nothing."""
    model, found = gmsh.model, []
    for _dim, tag in model.getEntities(2):
        if model.getType(2, tag) in ROUND:
            continue
        around = [int(curve) for _dim, curve
                  in model.getBoundary([(2, tag)], False, False)]
        for curve in {abs(item) for item in around}:
            if model.getType(1, curve) != 'Unknown':
                continue
            ends = {int(point) for _dim, point
                    in model.getBoundary([(1, curve)], False, False)}
            for point in ends:
                tip = model.getValue(0, point, [])
                reach = _reach(model, tag, tip)
                if reach:
                    found.append((tag, {abs(item) for item in around},
                                  tuple(tip), reach))
    return found


def _reach(model, tag, tip) -> float:
    """How far a surface goes from its point *tip*; 0 where it is round there,
    like the pole of a sphere: the curvature then does not grow with ever
    smaller distances."""
    (low_u, low_v), (high_u, high_v) = model.getParametrizationBounds(2, tag)
    lines = [[(low_u + (high_u - low_u) * along, low_v + (high_v - low_v) * at)
              for at in (.001, .01, .5, .99, .999)] for along in (.3, .6)]
    lines += [[(low_u + (high_u - low_u) * at, low_v + (high_v - low_v) * along)
               for at in (.001, .01, .5, .99, .999)] for along in (.3, .6)]
    far, narrow = 0., False
    for line in lines:
        uv = [x for pair in line for x in pair]
        flat = model.getValue(2, tag, uv)
        away = [math.dist(flat[3 * k:3 * k + 3], tip) for k in range(5)]
        bent = list(model.getCurvature(2, tag, uv))
        far = max(far, *away)
        for near, next_ in ((0, 1), (4, 3)):
            narrow = narrow or (
                away[near] < away[next_] < away[2] and bent[next_] > 0
                and bent[near] / bent[next_] > .5 * away[next_] / away[near]
                and away[next_] > 5 * away[near])
    return far if narrow else 0.


def sizes(tips):
    """The size callback: *lc*, made larger towards the *tips*."""
    on = {}
    for surface, curves, tip, reach in tips:
        for key in ((2, surface), *((1, curve) for curve in curves)):
            on.setdefault(key, []).append((tip, reach))

    def size(dim, tag, x, y, z, lc):
        for tip, reach in on.get((dim, tag), ()):
            away = math.dist((x, y, z), tip)
            if away < reach:
                lc *= math.sqrt(reach / max(away, 1e-6 * reach))
        return lc

    return size


def smallest(gmsh, per_circle, most, size) -> float:
    """The smallest size that keeps the surface at :data:`MOST` triangles; 0
    where the curvature alone asks for fewer."""
    model, areas, wanted = gmsh.model, [], []
    steps = (np.arange(READ) + .5) / READ
    for _dim, tag in model.getEntities(2):
        if model.getType(2, tag) == 'Plane':
            continue
        try:
            low, high = map(np.asarray, model.getParametrizationBounds(2, tag))
            uv = np.stack(np.meshgrid(steps, steps), -1).reshape(-1, 2)
            uv = (low + uv * (high - low)).ravel()
            bent = np.abs(model.getCurvature(2, tag, uv))
            by = np.reshape(model.getDerivative(2, tag, uv), (-1, 2, 3))
            part = np.linalg.norm(np.cross(by[:, 0], by[:, 1]), axis=1)
            part *= model.occ.getMass(2, tag) / part.sum()
            places = np.reshape(model.getValue(2, tag, uv), (-1, 3))
        except Exception:                                    # noqa: BLE001
            continue                    # one that cannot be read
        round_ = 2 * math.pi / (per_circle * np.maximum(bent, 1e-300))
        areas.append(part)
        wanted.append([size(2, tag, *place, float(lc)) for place, lc
                       in zip(places, np.minimum(round_, most))])
    if not areas:
        return 0.
    areas, wanted = np.concatenate(areas), np.concatenate(wanted)

    def count(least):
        return float((areas / np.maximum(wanted, least) ** 2).sum()) * 4 / 3**.5

    if not count(0.) > MOST:
        return 0.
    low, high = float(wanted.min()), float(most)
    for _step in range(40):
        middle = math.sqrt(low * high)
        low, high = (middle, high) if count(middle) > MOST else (low, middle)
    return high


@contextmanager
def fine(gmsh, per_circle):
    """The sizes of the reference surface, for the model that is current; those
    of the person after. No coarser than their smallest size makes it."""
    option, saved = gmsh.option, {}

    def put(name, value):
        saved[name] = option.getNumber(name)
        option.setNumber(name, value)

    box = gmsh.model.getBoundingBox(-1, -1)
    most = (math.dist(box[:3], box[3:]) or 1.) / 20.
    theirs, tips = option.getNumber(LEAST), pointed(gmsh)
    size = sizes(tips)
    least = smallest(gmsh, per_circle, most, size)
    try:
        for name, value in OWN.items():
            put(name, value)
        put('Mesh.MeshSizeMax', most)
        put('Mesh.MeshSizeFromCurvature', per_circle)
        put(LEAST, min(least, theirs) if theirs > 0 else least)
        if tips:
            put(SWITCH, 0)
            gmsh.model.mesh.setSizeCallback(size)
        yield
    finally:
        for name, value in saved.items():
            option.setNumber(name, value)
