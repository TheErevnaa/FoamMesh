"""The Section tool's cut of the model of the Gmsh session (DP-8594).

That model is no part of the case: its own view draws it, by the Drawing
options, as a dozen props that are made anew with every change. The view keeps
the :class:`ModelCut` in force and puts everything it draws through it.
"""
from __future__ import annotations

import numpy as np
from vtkmodules.vtkCommonDataModel import vtkPlane, vtkPolyData

from foammesh.core.section.pieces import Combine, region_value
from foammesh.rendering import combine_clip

#: How far from the plane of a slice a point or a label is still on it, as a
#: part of the model's diagonal.
ON_PLANE = 1e-3


def _plane(origin, normal) -> vtkPlane:
    plane = vtkPlane()
    plane.SetOrigin(*origin)
    plane.SetNormal(*normal)
    return plane


class ModelCut:
    """A clip by *planes* (``vtkPlane``; the side of the normal stays) that
    *combine*, or a slice by each of them. *size* is the model's diagonal."""

    def __init__(self, clip: bool, planes, combine=Combine.COMMON,
                 size: float = 1.0):
        self.clip = bool(clip)
        self.combine = Combine(combine) if len(planes) > 1 else Combine.COMMON
        self.reach = ON_PLANE * size
        self._origins = np.array([p.GetOrigin() for p in planes], float)
        normals = np.array([p.GetNormal() for p in planes], float)
        self._normals = normals / np.linalg.norm(normals, axis=1)[:, None]

    def planes(self) -> list:
        return [_plane(o, n) for o, n in zip(self._origins, self._normals)]

    def key(self) -> tuple:
        return (self.clip, self.combine, self._origins.tobytes(),
                self._normals.tobytes())

    def kept(self, points, moved=(0.0, 0.0, 0.0)) -> np.ndarray:
        """Per point of a model drawn *moved*: is it still in the picture."""
        points = np.atleast_2d(np.asarray(points, float)) + moved
        away = np.array([(points - o) @ n
                         for o, n in zip(self._origins, self._normals)])
        if not self.clip:
            return (np.abs(away) <= self.reach).any(axis=0)
        return region_value(away, self.combine) >= -1e-9 * self.reach

    def apply(self, data, moved=(0.0, 0.0, 0.0)):
        """What is left of *data*, which is drawn *moved* from its place."""
        from vtkmodules.vtkCommonExecutionModel import vtkTrivialProducer
        from vtkmodules.vtkFiltersCore import vtkAppendPolyData, vtkCutter
        from vtkmodules.vtkFiltersGeometry import vtkGeometryFilter

        if not data.GetNumberOfCells():
            return data
        if data.IsA('vtkPolyData'):
            # The colours alone: of points, lines and faces together VTK's
            # filters mix the rest up.
            bare = vtkPolyData()
            bare.CopyStructure(data)
            colours = data.GetCellData().GetScalars()
            if colours is not None:
                bare.GetCellData().SetScalars(colours)
            source = vtkTrivialProducer()
            source.SetOutput(bare)
        else:                                # a picked entity: a loose grid
            source = vtkGeometryFilter()
            source.SetInputData(data)
        planes = [_plane(o - moved, n)
                  for o, n in zip(self._origins, self._normals)]
        if self.clip:
            last = self._clipped(planes, source)
        else:
            last = vtkAppendPolyData()
            for plane in planes:
                cutter = vtkCutter()
                cutter.SetCutFunction(plane)
                cutter.SetInputConnection(source.GetOutputPort())
                last.AddInputConnection(cutter.GetOutputPort())
        last.Update()
        left = vtkPolyData()
        left.ShallowCopy(last.GetOutput())
        return left

    def _clipped(self, planes, source):
        from foammesh.rendering.actor_info import CutMode

        class Smooth:
            """A model has no cells to keep whole."""
            _cutMode = CutMode.SMOOTH
            _clipFilter = staticmethod(_clipFilter)

        held = combine_clip.options()
        try:
            combine_clip.set_options(self.combine)
            stages = combine_clip.stages(Smooth, planes, source)
        finally:
            combine_clip.set_options(held.combine, held.rule)
        if stages is not None:
            return stages.output
        for plane in planes:
            clip = _clipFilter(plane)
            clip.SetInputConnection(source.GetOutputPort())
            source = clip
        return source

    def rays(self, ray) -> list:
        """The parts of a pick *ray* (in the model's own place) that meet
        what a clip left."""
        import copy

        if self.combine is Combine.COMMON:
            return [ray] if ray.kept(self._sides(ray, 1.0)) else []
        parts = []
        way = -1.0 if self.combine is Combine.REMOVE_COMMON else 1.0
        for side in self._sides(ray, way):
            part = copy.copy(ray)
            if part.kept([side]):
                parts.append(part)
        return parts

    def _sides(self, ray, way) -> list:
        from foammesh.core.gmsh.session_display import ClipPlane

        return [ClipPlane(*(way * n), way * -float(n @ (o - ray.moved)))
                for o, n in zip(self._origins, self._normals)]

    def crossings(self, ray) -> list:
        """``(t, point)`` where a pick *ray* goes through a slice's planes."""
        found = []
        for side in self._sides(ray, 1.0):
            start, end = (float(v) for v in side.distance(
                np.array([ray.near, ray.far])))
            if start * end <= 0.0 and start != end:
                t = start / (start - end)
                if ray.first <= t <= ray.last:
                    found.append((t, ray.at(t)))
        return sorted(found, key=lambda hit: hit[0])

    def along(self, ray, pixels: float) -> list:
        """The parts of a pick *ray* within *pixels* of a slice's plane, for
        one that is looked at from its edge."""
        import copy
        from dataclasses import replace

        parts, way = [], ray.far - ray.near
        for side, origin in zip(self._sides(ray, 1.0), self._origins):
            t = float(np.clip((origin - ray.moved - ray.near) @ way
                              / (way @ way), 0.0, 1.0))
            reach, part = pixels * ray.pixel(t), copy.copy(ray)
            if part.kept([replace(side, d=side.d + reach),
                          replace(side, a=-side.a, b=-side.b, c=-side.c,
                                  d=reach - side.d)]):
                parts.append((part, side))
        return parts


def _clipFilter(function):
    from vtkmodules.vtkFiltersCore import vtkClipPolyData

    clip = vtkClipPolyData()
    clip.SetClipFunction(function)
    clip.InsideOutOff()
    return clip
