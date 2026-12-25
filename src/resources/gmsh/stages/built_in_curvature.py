"""Sizes from curvature on the faces of the built-in kernel (DP-8469).

Gmsh works the curvature of such a face out with difference steps too small
for the arithmetic. MEASURED (4.15.2): on the side of a cylinder of radius
0.5, where it is 2 everywhere, it reads 0, 1.4 or 2.5 from one place to the
next, and up to 9 on a ball of that radius. The sizes were as wrong, and the
spacing along an edge of such a face, worked out to 1e-9, never settled: a
cone, a ball, a cylinder of eight arcs or 20 cells round a circle did not end
the edges in 90 s. A coarser ``Mesh.LcIntegrationPrecision`` ends them, on
sizes that are still noise.

So the curvature is read off the shape here, and each size asked for by
curvature is given through Gmsh's size callback; its own option is 0 for that
pass. Models without such a face are left to Gmsh.
"""
from __future__ import annotations

import math
from contextlib import contextmanager

import numpy as np

OPTION = 'Mesh.MeshSizeFromCurvature'
#: What Gmsh reads the curvature of right, or never asks for it.
FLAT_FACES = ('Plane',)
EXACT_CURVES = ('Line', 'Circle', 'Ellipse')
NOT_SHAPED = ('discrete', 'layer', 'unknown', 'compound', 'partition')
#: Difference step and places read, as parts of the parameter range.
STEP, ACROSS, ALONG = 1e-3, 9, 64
#: Turning less than this over its whole length, a shape is straight.
STRAIGHT = 1e-3


def _shaped(kind) -> bool:
    return not any(word in kind.lower() for word in NOT_SHAPED)


def needed(gmsh) -> bool:
    """Whether the model has a face or an edge of the built-in kernel that
    Gmsh reads the curvature of wrongly."""
    model = gmsh.model
    for dim, right in ((2, FLAT_FACES), (1, EXACT_CURVES)):
        shapes = None
        for _dim, tag in model.getEntities(dim):
            kind = model.getType(dim, tag)
            if kind in right or not _shaped(kind):
                continue
            if shapes is None:
                shapes = {int(one) for _d, one in model.occ.getEntities(dim)}
            if int(tag) not in shapes:
                return True
    return False


def _range(model, dim, tag):
    low, high = model.getParametrizationBounds(dim, tag)
    return np.asarray(low, float), np.asarray(high, float)


def _face(model, tag):
    """``(places, curvature there)`` on a face: the larger principal one."""
    low, high = _range(model, 2, tag)
    step = STEP * (high - low)
    at = (np.arange(ACROSS) + .5) / ACROSS
    u, v = (low[i] + (high[i] - low[i]) * grid.ravel()
            for i, grid in enumerate(np.meshgrid(at, at, indexing='ij')))
    moves = [(a, b) for a in (-1, 0, 1) for b in (-1, 0, 1)]
    asked = np.stack([np.stack([u + a * step[0], v + b * step[1]], 1)
                      for a, b in moves])
    x = dict(zip(moves, np.asarray(
        model.getValue(2, tag, asked.ravel())).reshape(9, -1, 3)))
    xu = (x[1, 0] - x[-1, 0]) / (2 * step[0])
    xv = (x[0, 1] - x[0, -1]) / (2 * step[1])
    xuu = (x[1, 0] - 2 * x[0, 0] + x[-1, 0]) / step[0] ** 2
    xvv = (x[0, 1] - 2 * x[0, 0] + x[0, -1]) / step[1] ** 2
    xuv = (x[1, 1] - x[1, -1] - x[-1, 1] + x[-1, -1]) / (4 * step[0] * step[1])

    def dot(a, b):
        return np.einsum('ij,ij->i', a, b)

    normal = np.cross(xu, xv)
    area = np.linalg.norm(normal, axis=1)
    e, f, g = dot(xu, xu), dot(xu, xv), dot(xv, xv)
    good = area > 1e-6 * np.maximum(e + g, 1e-300)
    area = np.where(good, area, 1.)
    normal = normal / area[:, None]
    ee, ff, gg = dot(xuu, normal), dot(xuv, normal), dot(xvv, normal)
    gauss = (ee * gg - ff * ff) / area ** 2
    mean = (ee * g - 2 * ff * f + gg * e) / (2 * area ** 2)
    most = np.abs(mean) + np.sqrt(np.maximum(mean ** 2 - gauss, 0.))
    return x[0, 0][good], most[good]


def _curve(model, tag):
    """The same along an edge, in order."""
    low, high = _range(model, 1, tag)
    step = float(STEP * (high[0] - low[0]))
    t = np.linspace(low[0] + step, high[0] - step, ALONG + 1)
    before, here, after = np.asarray(model.getValue(1, tag, np.concatenate(
        [t - step, t, t + step]))).reshape(3, -1, 3)
    first, second = (after - before) / 2, after - 2 * here + before
    speed = np.linalg.norm(first, axis=1)
    good = speed > 1e-6 * max(float(speed.max(initial=0.)), 1e-300)
    speed = np.where(good, speed, 1.)
    turn = np.linalg.norm(np.cross(first, second), axis=1) / speed ** 3
    return here, np.where(good, turn, 0.)


class _Reading:
    """The curvature at any place of one face or edge."""

    def __init__(self, places, turn, line=False):
        extent = float(np.linalg.norm(np.ptp(places, axis=0))) \
            if len(places) else 0.
        turn = np.where(turn * extent < STRAIGHT, 0., turn)
        self.places, self.turn, self.line = places, turn, line
        most = float(turn.max(initial=0.))
        #: The same all over: a cylinder, a ball, an arc.
        self.even = most if most == 0. or \
            most - float(turn.min()) <= .02 * most else None
        self.near = (extent / (4 * ACROSS)) ** 2

    def __call__(self, place) -> float:
        if self.even is not None:
            return self.even
        if self.line:
            start, along = self.places[:-1], np.diff(self.places, axis=0)
            part = np.clip(np.einsum('ij,ij->i', place - start, along)
                           / np.maximum(np.einsum('ij,ij->i', along, along),
                                        1e-300), 0., 1.)
            away = start + part[:, None] * along - place
            at = int(np.argmin(np.einsum('ij,ij->i', away, away)))
            return float(self.turn[at] + part[at]
                         * (self.turn[at + 1] - self.turn[at]))
        away = self.places - place
        # Without a jump: the spacing along an edge has to settle.
        weight = 1. / (np.einsum('ij,ij->i', away, away) + self.near) ** 2
        return float(weight @ self.turn / weight.sum())


def read(gmsh) -> dict:
    """``{(dimension, tag): reading}`` of everything that is not straight. On
    an edge the largest of its own and that of the faces it lies on, as Gmsh
    does it."""
    model, faces, found = gmsh.model, {}, {}
    for _dim, tag in model.getEntities(2):
        kind = model.getType(2, tag)
        if kind in FLAT_FACES or not _shaped(kind):
            continue
        try:
            faces[int(tag)] = _Reading(*_face(model, tag))
        except Exception:                                    # noqa: BLE001
            continue            # a face with no shape of its own
    for _dim, tag in model.getEntities(1):
        if not _shaped(model.getType(1, tag)):
            continue
        try:
            places, turn = _curve(model, tag)
        except Exception:                                    # noqa: BLE001
            continue
        own = _Reading(places, turn, line=True).turn
        for face in model.getAdjacencies(1, tag)[0]:
            if int(face) in faces:
                own = np.maximum(own, [faces[int(face)](place)
                                       for place in places])
        found[1, int(tag)] = _Reading(places, own, line=True)
    found.update(((2, tag), reading) for tag, reading in faces.items())
    return {key: reading for key, reading in found.items()
            if reading.even != 0.}


@contextmanager
def sized(gmsh):
    """Round a pass of Gmsh's mesher: the curvature sizes are the ones asked
    for where Gmsh reads the curvature wrongly."""
    gmsh = getattr(gmsh, '_t', gmsh)        # no line of the session's script
    if hasattr(gmsh, '_call'):
        yield               # the app's copy: the session sees to its passes
        return
    option = gmsh.option
    around = option.getNumber(OPTION)
    readings = read(gmsh) if around > 0 and needed(gmsh) else None
    if readings is None:
        yield
        return
    least = option.getNumber('Mesh.MeshSizeMin')
    sizes = {key: max(2 * math.pi / (around * reading.even), least)
             for key, reading in readings.items() if reading.even}

    def size(dim, tag, x, y, z, lc):
        known = sizes.get((dim, tag))
        if known is None:
            reading = readings.get((dim, tag))
            turn = reading((x, y, z)) if reading else 0.
            if turn <= 0.:
                return lc
            known = max(2 * math.pi / (around * turn), least)
        return known if known < lc else lc

    option.setNumber(OPTION, 0)
    gmsh.model.mesh.setSizeCallback(size)
    try:
        yield
    finally:
        try:
            gmsh.model.mesh.removeSizeCallback()
            option.setNumber(OPTION, around)
        except Exception:                                    # noqa: BLE001
            pass                # Gmsh is gone; why, is what the pass says
