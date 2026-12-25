"""DP-8474. Faces "Frontal-Delaunay for Quads" cannot mesh.

It works in the face's own two coordinates as if they had one scale. MEASURED
(Gmsh 4.15.2, 34 shapes, 5 to 10 sizes each, whatever the threads, the
recombination and the size options): the longest cell grows with the stretch of
those coordinates, 1.5 sizes for 1, 2 for 2, 3 for 3, and from 4 on it can go
from end to end of the face, 15 to 28 sizes. On a cylinder one is an angle and
the other a length: a radius of 1 is meshed well, one of 0.2 or of 5 is not.
On a ball, a torus and any face with no edge but its own seam Gmsh ends (signal
11), every time. Frontal-Delaunay meshes them all, with quadrangles as well.

So the stretch is measured before a pass, and those faces get Frontal-Delaunay.
"""
from __future__ import annotations

import numpy as np

QUADS, FRONTAL = 8, 6
#: The stretch that is too much, on more than this share of the face. The
#: poles of a ball are 0.08 of it, 0.07 at so few places.
STRETCH, SHARE = 2.5, .04
#: Looked at in so many places each way: 1 to 3 ms a face.
PLACES = 12

#: Model -> the surfaces that have Frontal-Delaunay in its place.
_CHANGED: dict = {}


def forget() -> None:
    _CHANGED.clear()


def ready(gmsh, own) -> None:
    """Before a surface pass. *own*: {surface: the algorithm it was given}."""
    raw = getattr(gmsh, '_t', gmsh)          # only the changes are written down
    chosen = int(raw.option.getNumber('Mesh.Algorithm') or 0)
    model = str(raw.model.getCurrent())
    if chosen != QUADS and QUADS not in own.values() \
            and model not in _CHANGED:
        return
    faces = [int(tag) for _dim, tag in raw.model.getEntities(2)]
    changed = {tag for tag in faces
               if (own.get(tag) or chosen) == QUADS and _unfit(raw, tag)}
    for tag in sorted(_CHANGED.pop(model, set()) - changed):
        if tag in faces:
            gmsh.model.mesh.setAlgorithm(2, tag, own.get(tag, 0))
    for tag in sorted(changed):
        gmsh.model.mesh.setAlgorithm(2, tag, FRONTAL)
    if changed:
        _CHANGED[model] = changed


def _unfit(gmsh, tag) -> bool:
    model = gmsh.model
    if model.getType(2, tag) == 'Plane':
        return False
    if not model.getBoundary([(2, tag)], oriented=False):
        return True
    try:
        low, high = map(np.asarray, model.getParametrizationBounds(2, tag))
        steps = (np.arange(PLACES) + .5) / PLACES
        places = np.stack(np.meshgrid(steps, steps), -1).reshape(-1, 2) \
            * (high - low) + low
        inside = [place for place in places.tolist()
                  if model.isInside(2, tag, place, True)]
        sides = np.asarray(model.getDerivative(2, tag, np.ravel(
            inside or places))).reshape(-1, 2, 3)
    except Exception:                                        # noqa: BLE001
        return False                # read triangles without a geometry
    long, short = np.linalg.svd(sides, compute_uv=False).T
    area = long * short
    return area[long > STRETCH * short].sum() > SHARE * area.sum()


def told(gmsh) -> str | None:
    """What a person has to know of the surfaces that were meshed."""
    raw = getattr(gmsh, '_t', gmsh)
    changed = _CHANGED and _CHANGED.get(str(raw.model.getCurrent()))
    tags = [tag for tag in sorted(changed or ())
            if len(raw.model.mesh.getElementTypes(2, tag))]
    if not tags:
        return None
    from .empty_faces import _names
    return (f'Frontal-Delaunay for Quads is not used on {_names(raw, tags)}, '
            'where Gmsh ends or makes cells many times the size asked for; '
            'Frontal-Delaunay takes its place there')
