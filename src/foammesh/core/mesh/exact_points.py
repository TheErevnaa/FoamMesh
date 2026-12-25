"""The full-precision coordinates of points shown rounded (DP-7494).

The scene holds a mesh's points in single precision, whatever the file holds:
4 km from the origin that is a quarter of a millimetre, more than a layer cell
is thick. What is measured on screen is looked up here in the polyMesh.

No Qt and no VTK. Reading the points of a large mesh takes seconds: call
:class:`ExactPoints` off the GUI thread.
"""
from __future__ import annotations

from pathlib import Path
from threading import Lock

import numpy as np

from foammesh.core.export.source_mesh import source_points
from foammesh.core.mesh.poly_mesh_boundary import (
    PolyMeshReadError, read_points)

#: Points looked through at a time.
_CHUNK = 4_000_000


def resolution(shown) -> float:
    """The step between neighbouring coordinates at the points *shown*."""
    shown = np.asarray(shown)
    if not shown.size:
        return 0.0
    return float(np.spacing(np.float32(np.abs(shown).max())))


class ExactPoints:
    """The points one drawn mesh was read from.

    *volumes* are the point arrays of its volumes on screen, which name the
    polyMesh of each region; *folders* are the polyMesh folders to look in
    when no volume is drawn. The files are read at the first question and
    held for the next.
    """

    def __init__(self, case, volumes=(), folders=()):
        self._case, self._volumes, self._folders = case, volumes, folders
        self._meshes = None
        self._reading = Lock()

    def _read(self) -> list:
        found = [exact[1] for exact in (
            source_points(self._case, held) for held in self._volumes)
            if exact is not None]
        if found:
            return found
        for folder in self._folders:
            try:
                points = read_points(Path(folder))
            except (OSError, PolyMeshReadError):
                continue
            if points is not None:
                found.append(points)
        return found

    def of(self, shown) -> np.ndarray | None:
        """What the points *shown* are in the mesh, or None when a point is
        none of the mesh's, or could be one of several places in it."""
        with self._reading:
            if self._meshes is None:
                self._meshes = self._read()
                self._volumes = ()
        shown = np.asarray(shown, dtype=np.float32).reshape(-1, 3)
        for points in self._meshes:
            exact = _look_up(points, shown)
            if exact is not None:
                return exact
        return None


def _look_up(points, shown) -> np.ndarray | None:
    step = 2 * np.spacing(np.abs(shown))
    low, high = (shown - step).min(axis=0), (shown + step).max(axis=0)
    near = []
    for start in range(0, len(points), _CHUNK):
        part = points[start:start + _CHUNK]
        near.append(part[((part >= low) & (part <= high)).all(axis=1)])
    near = np.concatenate(near) if near else np.empty((0, 3))
    rounded = near.astype(np.float32)
    found = np.empty((len(shown), 3))
    for at, point in enumerate(shown):
        same = (rounded == point).all(axis=1)
        if not same.any():
            # A reader may round a last digit the other way.
            same = (np.abs(near - point) <= step[at]).all(axis=1)
        places = np.unique(near[same], axis=0)
        if len(places) != 1:
            return None
        found[at] = places[0]
    return found
