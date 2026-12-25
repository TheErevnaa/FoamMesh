"""The level that the volume refinements give at the walls.

DP-8229. The cell at a wall was read from the surface levels alone. A wall
refined by a volume had smaller cells than that, so its layers, given as
shares of the cell and written as lengths, came out too thick.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import logging

logger = logging.getLogger(__name__)

#: Points looked at on one wall.
SAMPLES = 400
#: From this many triangles on, reading them takes longer than a window may
#: be held for: DP-8223, a sphere of a million triangles held it for 13 s.
LARGE = 20_000


class Skin:
    """The triangles of one surface or body, and what is worked out of them
    once however many walls and volumes ask."""

    def __init__(self, triangles):
        self._given = triangles

    @property
    def triangles(self):
        import numpy as np

        if callable(self._given):
            self._given = self._given()
        return np.asarray(() if self._given is None else self._given,
                          dtype=float).reshape(-1, 3, 3)

    def _once(self, name, work):
        if name not in self.__dict__:
            self.__dict__[name] = work()
        return self.__dict__[name]

    def solids(self):
        """The closed solids of it; none where it does not close."""
        from foammesh.core.sizing.mesh_estimate import _solids

        return self._once('_solids', lambda: _solids(
            [self.triangles] if len(self.triangles) else []))

    def samples(self):
        import numpy as np

        from foammesh.core.sizing.mesh_estimate import _on_triangles

        return self._once('_samples', lambda: _on_triangles(
            self.triangles, SAMPLES, np.random.default_rng(8229))[:2])

    def extent(self) -> float:
        import numpy as np

        return self._once('_extent', lambda: float(np.ptp(
            self.triangles.reshape(-1, 3), axis=0).max()))

    def surface(self):
        def made():
            import numpy as np
            from vtkmodules.util.numpy_support import (
                numpy_to_vtk, numpy_to_vtkIdTypeArray)
            from vtkmodules.vtkCommonCore import vtkPoints
            from vtkmodules.vtkCommonDataModel import (
                vtkCellArray, vtkPolyData)

            count = len(self.triangles)
            points, cells, data = vtkPoints(), vtkCellArray(), vtkPolyData()
            points.SetData(numpy_to_vtk(np.ascontiguousarray(
                self.triangles.reshape(-1, 3)), deep=True))
            cells.SetCells(count, numpy_to_vtkIdTypeArray(np.column_stack((
                np.full(count, 3), np.arange(3 * count).reshape(-1, 3))
            ).astype(np.int64).ravel(), deep=True))
            data.SetPoints(points)
            data.SetPolys(cells)
            return data
        return self._once('_surface', made)


def _skin(given, made: dict):
    if isinstance(given, Skin):
        return given
    return made.setdefault(id(given), Skin(given))


@dataclass
class Wall:
    triangles: object               # (n, 3, 3), or a Skin
    #: The closed surface of the body it bounds, or None.
    body: object = None
    #: Is the mesh on both sides of it?
    both: bool = False


@dataclass
class Volume:
    mode: str                       # inside, outside or distance
    bands: list                     # [[distance, level], ...]
    triangles: object
    #: The cells across a span, of the modes that follow one.
    across: int = 0


def _level(volume, skin, points):
    """The level *volume* gives a cell at each of *points*, 0 for none."""
    import numpy as np

    from foammesh.core.geometry.clear_point import _distances
    from foammesh.core.sizing.mesh_estimate import _inside

    found = np.zeros(len(points), dtype=int)
    if volume.mode == 'distance':
        away = _distances(skin.surface(), points)
        # The nearest band that reaches the point counts, the highest first.
        for distance, level in reversed(volume.bands):
            found[away <= distance] = level
        return found
    if skin.solids():
        held = _inside(points, skin.solids()).any(axis=1)
        found[held == (volume.mode == 'inside')] = volume.bands[0][1]
    return found


def levels(walls: dict, volumes, base: float, seeds=()) -> dict:
    """``{wall: the level the volumes give over at least half of its area}``.

    The cells beside the wall count, on the side that is meshed: the one that
    holds a point of a region. *base* is the cell of the background grid.
    """
    import numpy as np

    from foammesh.core.sizing.mesh_estimate import _inside

    if not volumes:
        return {}
    seeds, made = np.asarray(seeds, dtype=float).reshape(-1, 3), {}
    names, points, normals = [], [], []
    for name, wall in walls.items():
        at, normal = _skin(wall.triangles, made).samples()
        if len(at):
            names.append(name)
            points.append(at)
            normals.append(normal)
    if not names:
        return {}
    # Every wall at once: each volume is searched through one time.
    ends = np.cumsum([len(at) for at in points])
    points, normals = np.concatenate(points), np.concatenate(normals)
    top = np.zeros((2, len(points)), dtype=int)
    for volume in volumes:
        step = base / 2 ** (max(level for _d, level in volume.bands) + 1)
        found = _level(volume, _skin(volume.triangles, made), np.concatenate(
            (points + step * normals, points - step * normals)))
        np.maximum(top, found.reshape(2, -1), out=top)
    result = {}
    for name, start, end in zip(names, (0, *ends), ends):
        own, wall = top[:, start:end], walls[name]
        if not own.any():
            continue
        if wall.body is not None and len(seeds) and not wall.both:
            body = _skin(wall.body, made)
            if body.solids():
                kept = _inside(seeds, body.solids()).any(axis=1)
                near = min(base / 8, body.extent() * 1e-3) * normals[start:end]
                inner = _inside(np.concatenate(
                    (points[start:end] + near, points[start:end] - near)),
                    body.solids()).any(axis=1).reshape(2, -1)
                own = np.where(np.isin(inner, kept), own, 0)
        level = int(np.sort(own.max(axis=0))[(end - start) // 2])
        if level:
            result[name] = level
    return result


# -- kept until the geometry, the refinements or the region points change ---- #

_KNOWN: OrderedDict = OrderedDict()
_KEPT = 8
_BEGUN: set = set()


class NotKnownYet(Exception):
    """It takes long to work out, and the caller does not wait."""


@dataclass
class Question:
    """What the levels are made of; *key* says all of it."""
    key: tuple
    walls: dict
    volumes: list
    base: float
    seeds: list
    triangles: int

    def is_known(self) -> bool:
        return self.key in _KNOWN

    def is_large(self) -> bool:
        return self.triangles >= LARGE

    def begin(self) -> None:
        """Work it out in a thread, once however often it is asked."""
        import threading

        if self.is_known() or self.key in _BEGUN:
            return
        _BEGUN.add(self.key)

        def work():
            try:
                self.answer()
            except Exception:  # noqa: BLE001 - whoever waits for it says so
                logger.warning('the levels at the walls were not read',
                               exc_info=True)
            finally:
                _BEGUN.discard(self.key)
        threading.Thread(target=work, name='wall-levels', daemon=True).start()

    def answer(self, wait: bool = True) -> dict:
        found = _KNOWN.get(self.key)
        if found is None:
            if not wait and self.is_large():
                raise NotKnownYet
            found = levels(self.walls, self.volumes, self.base, self.seeds)
            _KNOWN[self.key] = found
            while len(_KNOWN) > _KEPT:
                _KNOWN.popitem(last=False)
        return dict(found)
