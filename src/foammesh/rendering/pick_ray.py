"""The ray under a pixel of the scene, and what it meets (DP-7635, DP-7636).

A pick has a reach in pixels. In perspective a pixel is longer the farther it
is: :meth:`PickRay.pixel` gives its length anywhere along the ray. What a clip
took off the screen is left out by :meth:`PickRay.kept`.
"""
from __future__ import annotations

import numpy as np


class PickRay:
    """The ray through the display point *x*, *y*, near to far, in the
    coordinates of what is drawn *moved* from its own place."""

    def __init__(self, renderer, x: float, y: float, moved=(0.0, 0.0, 0.0)):
        near, beside_near = (self._world(renderer, x + i, y, 0.0) - moved
                             for i in (0.0, 1.0))
        far, beside_far = (self._world(renderer, x + i, y, 1.0) - moved
                           for i in (0.0, 1.0))
        self.near, self.far = near, far
        self.moved = moved
        self._pixels = (float(np.linalg.norm(beside_near - near)),
                        float(np.linalg.norm(beside_far - far)))
        #: The part of the ray that may be hit.
        self.first, self.last = 0.0, 1.0

    @staticmethod
    def _world(renderer, x, y, depth) -> np.ndarray:
        renderer.SetDisplayPoint(float(x), float(y), depth)
        renderer.DisplayToWorld()
        point = renderer.GetWorldPoint()
        return np.array([point[i] / (point[3] or 1.0) for i in range(3)])

    def at(self, t):
        """The point at *t*: 0 on the near plane, 1 on the far one."""
        return self.near + np.multiply.outer(t, self.far - self.near)

    def pixel(self, t):
        """The length of one pixel at *t* (straight in depth in any view)."""
        return self._pixels[0] + (self._pixels[1] - self._pixels[0]) * t

    def pixels_deep(self, t, pixels: float) -> float:
        """The step in *t* that is as long as *pixels* at *t*."""
        return pixels * self.pixel(t) / (
            float(np.linalg.norm(self.far - self.near)) or 1.0)

    def kept(self, planes) -> bool:
        """Shorten the ray to the kept side of clip *planes* (``a x + b y +
        c z + d >= 0``); whether anything is left of it."""
        for plane in planes:
            start, end = (float(v) for v in plane.distance(
                np.array([self.near, self.far])))
            if start < 0.0 and end < 0.0:
                self.last = -1.0
            elif start < 0.0 or end < 0.0:
                t = start / (start - end)
                if start < 0.0:
                    self.first = max(self.first, t)
                else:
                    self.last = min(self.last, t)
        return self.first < self.last

    def meet(self, locator):
        """``(t, point, cell)`` of the first face the ray meets, or None."""
        from vtkmodules.vtkCommonCore import mutable

        if self.first >= self.last:
            return None
        # With no reach at all, rounding lets the ray through some faces.
        reach = 0.01 * self.pixel(self.first)
        t, point, pcoords = mutable(0.0), [0.0] * 3, [0.0] * 3
        sub, cell = mutable(0), mutable(0)
        if not locator.IntersectWithLine(
                self.at(self.first), self.at(self.last), reach, t, point,
                pcoords, sub, cell):
            return None
        return (self.first + float(t) * (self.last - self.first),
                tuple(point), int(cell))

    def meet_line(self, locator, data, pixels: float):
        """``(t, point, cell)`` of the line drawn within *pixels* of the ray's
        pixel: the closest one there, the nearer to the eye of two alike."""
        from vtkmodules.vtkCommonCore import vtkIdList

        if self.first >= self.last:
            return None
        reach = pixels * max(self.pixel(self.first), self.pixel(self.last))
        found = vtkIdList()
        start, end = self.at(self.first), self.at(self.last)
        locator.FindCellsAlongLine(start, end, reach, found)
        cells = [found.GetId(i) for i in range(found.GetNumberOfIds())]
        if not cells:
            return None
        a, b, of = [], [], []
        ids = vtkIdList()
        for cell in cells:
            data.GetCellPoints(cell, ids)
            corners = [data.GetPoint(ids.GetId(i))
                       for i in range(ids.GetNumberOfIds())]
            for one, two in zip(corners, corners[1:]):
                a.append(one)
                b.append(two)
                of.append(cell)
        if not of:
            return None
        t, points, away = self._closest(np.array(a), np.array(b))
        away = away / self.pixel(t)
        near = np.nonzero(away <= pixels)[0]
        if not len(near):
            return None
        near = near[away[near] <= away[near].min() + 1.0]
        best = near[np.argmin(t[near])]
        return float(t[best]), tuple(points[best]), int(of[best])

    def _closest(self, a, b) -> tuple:
        """Where the ray passes each segment ``a``-``b`` closest: its *t*, the
        point of the segment and the distance between them."""
        start, end = self.at(self.first), self.at(self.last)
        u, v, w = end - start, b - a, start - a
        uu, vv, uv = u @ u, np.einsum('ij,ij->i', v, v), v @ u
        uw, vw = w @ u, np.einsum('ij,ij->i', v, w)
        det = uu * vv - uv * uv
        with np.errstate(divide='ignore', invalid='ignore'):
            s = np.where(det > 1e-12 * uu * vv,
                         np.clip((uv * vw - vv * uw) / det, 0.0, 1.0), 0.0)
            on = np.where(vv > 0.0, np.clip((uv * s + vw) / vv, 0.0, 1.0),
                          0.0)
        s = np.clip((uv * on - uw) / uu, 0.0, 1.0)
        points = a + on[:, None] * v
        away = np.linalg.norm(start + s[:, None] * u - points, axis=1)
        return self.first + s * (self.last - self.first), points, away
