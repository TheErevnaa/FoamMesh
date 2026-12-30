#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Feature lines that go with the patches they lie on (DP-9574, DP-9575).

The lines of the whole boundary were one actor: those of a hidden patch stayed
in the empty space, and Explode left them behind. Each patch now has its own.
A line between two patches is in both, so it is there with either.
"""
from __future__ import annotations

import numpy as np
from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
from vtkmodules.vtkCommonCore import mutable
from vtkmodules.vtkCommonDataModel import (
    vtkCellArray, vtkPolyData, vtkStaticCellLocator)
from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

from foammesh.rendering.boundary_feature_edges import _surface


def _points(data) -> np.ndarray:
    points = data.GetPoints()
    if points is None or not points.GetNumberOfPoints():
        return np.zeros((0, 3))
    return vtk_to_numpy(points.GetData()).astype(float)


def _pairs(cells) -> np.ndarray:
    """The point ids of each step along *cells*, closed for polygons."""
    offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
    ids = vtk_to_numpy(cells.GetConnectivityArray()).astype(np.int64)
    if not len(ids):
        return np.zeros((0, 2), dtype=np.int64)
    after = np.arange(1, len(ids) + 1)
    used = offsets[1:] > offsets[:-1]
    after[offsets[1:][used] - 1] = offsets[:-1][used]
    return np.stack([ids, ids[after]], axis=1)


def _segments(lines) -> np.ndarray:
    """The point ids of each step along the open *lines*."""
    cells = lines.GetLines()
    pairs = _pairs(cells)
    offsets = vtk_to_numpy(cells.GetOffsetsArray()).astype(np.int64)
    keep = np.ones(len(pairs), dtype=bool)
    ends = offsets[1:][offsets[1:] > offsets[:-1]] - 1
    keep[ends] = False
    return pairs[keep]


def _data(points, pairs):
    if not len(pairs):
        return None
    used, inverse = np.unique(pairs, return_inverse=True)
    data, places = vtkPolyData(), points[used]
    from vtkmodules.vtkCommonCore import vtkPoints
    held = vtkPoints()
    held.SetData(numpy_to_vtk(places, deep=True))
    lines = vtkCellArray()
    lines.SetData(
        numpy_to_vtk(np.arange(0, 2 * len(pairs) + 1, 2, dtype=np.int64),
                     deep=True),
        numpy_to_vtk(inverse.reshape(-1).astype(np.int64), deep=True))
    data.SetPoints(held)
    data.SetLines(lines)
    return data


def split_edges(edges, data_sets) -> list:
    """The part of *edges* that is an edge of each patch, or None. They are
    edges of the patches' own faces: the same points to the last digit."""
    lines, pairs = _points(edges), _segments(edges)
    surfaces = [_surface(data) for data in data_sets]
    places = [_points(one) if one is not None else np.zeros((0, 3))
              for one in surfaces]
    _, number = np.unique(np.concatenate([lines, *places]), axis=0,
                          return_inverse=True)
    number = number.reshape(-1)
    count = int(number.max()) + 1 if len(number) else 1

    def named(pairs, start):
        ids = np.sort(number[pairs + start], axis=1)
        return ids[:, 0] * count + ids[:, 1]

    wanted, start, found = named(pairs, 0), len(lines), []
    for surface, place in zip(surfaces, places):
        own = (named(_pairs(surface.GetPolys()), start)
               if surface is not None else np.zeros(0, dtype=np.int64))
        found.append(_data(lines, pairs[np.isin(wanted, own)]))
        start += len(place)
    return found


def split_lines(lines, data_sets) -> list:
    """The part of *lines* that lies on each patch, or None. The lines are
    of the geometry: each step is with the patches nearest to its middle."""
    points, pairs = _points(lines), _segments(lines)
    surfaces = [_surface(data) for data in data_sets]
    live = [i for i, one in enumerate(surfaces) if one is not None]
    if not live or not len(pairs):
        return [None] * len(surfaces)
    middle = points[pairs].mean(axis=1)
    length = np.linalg.norm(points[pairs[:, 1]] - points[pairs[:, 0]], axis=1)
    boxes = np.array([surfaces[i].GetBounds() for i in live])
    low, high = boxes[:, ::2], boxes[:, 1::2]
    size = float(np.linalg.norm(high.max(axis=0) - low.min(axis=0)))
    outside = np.maximum(np.maximum(low[None] - middle[:, None],
                                    middle[:, None] - high[None]), 0.0)
    least = np.linalg.norm(outside, axis=2)
    locators = {}

    def distance(row, column) -> float:
        locator = locators.get(column)
        if locator is None:
            locator = locators[column] = vtkStaticCellLocator()
            locator.SetDataSet(surfaces[live[column]])
            locator.BuildLocator()
        near, cell = [0.0, 0.0, 0.0], mutable(0)
        sub, square = mutable(0), mutable(0.0)
        locator.FindClosestPoint(middle[row], near, cell, sub, square)
        return float(square) ** .5

    of = [[] for _ in surfaces]
    for row in range(len(pairs)):
        slack = max(1e-6 * size, .05 * length[row])
        best, seen = np.inf, []
        for column in np.argsort(least[row]):
            if least[row, column] > best + slack:
                break
            value = distance(row, column)
            seen.append((value, column))
            best = min(best, value)
        for value, column in seen:
            if value <= best + slack:
                of[live[column]].append(row)
    return [_data(points, pairs[rows]) if rows else None for rows in of]


def actor_like(actor, data):
    """An actor of *data* that is drawn as *actor* is."""
    mapper = vtkPolyDataMapper()
    mapper.ShallowCopy(actor.GetMapper())
    mapper.SetInputData(data)
    copy = vtkActor()
    copy.SetMapper(mapper)
    copy.SetObjectName(actor.GetObjectName())
    copy.GetProperty().DeepCopy(actor.GetProperty())
    copy.SetPickable(actor.GetPickable())
    return copy


class PatchLines:
    """Line actors, each shown and placed as the patch it belongs to.

    ``rows`` are ``(actor, key, patch)``; ``shown(key, patch)`` says whether
    the lines of a patch are drawn now."""

    def __init__(self, rows, shown):
        self._rows, self._shown, self._links = list(rows), shown, []
        for patch in {id(row[2]): row[2] for row in self._rows}.values():
            changed = getattr(patch, 'appearanceChanged', None)
            if changed is not None:
                changed.connect(self.follow)
                self._links.append(changed)
        self.follow()

    def actors(self) -> list:
        return [row[0] for row in self._rows]

    def follow(self, *_ignored) -> None:
        for actor, key, patch in self._rows:
            actor.SetVisibility(bool(self._shown(key, patch)))
            prop = getattr(patch, 'actor', None)
            if callable(prop):
                actor.SetPosition(*prop().GetPosition())

    def close(self) -> None:
        links, self._links, self._rows = self._links, [], []
        for changed in links:
            try:
                changed.disconnect(self.follow)
            except (RuntimeError, TypeError):
                pass
