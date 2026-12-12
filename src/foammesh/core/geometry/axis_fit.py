"""The axis a set of surfaces is round about (Plan 55 S6, DP-6668).

A person who adds a rotating part picks the surfaces of its hub, its shroud or
its interface, and the centre and axis come from their triangles.

A surface is round about a line when turning it about that line slides it in
itself: at every point the speed of the turn, ``w x p + u``, has no part along
the normal. That is linear in ``(w, u)``, so the turn that comes closest is
the smallest eigenvector of a 6 x 6 matrix (``u`` is eliminated first). It
finds the axis of a cylinder, a cone, a ring, a torus or any mix of them
without being told which it is. A flat surface gives its normal, and its own
centre stands in for the centre nothing else says.
"""
from __future__ import annotations

import numpy as np

#: How far from round still counts: the part along the normal, as a fraction
#: of the speed of the turn (RMS). A cylinder of 8 flat sides has 0.22, a
#: square bar 0.5.
NOT_ROUND = 0.3
#: When the second best turn is nearly as good (this many times the best, or
#: below the floor), there is no one axis.
NO_ONE_AXIS, SAME = 0.02, 1.5
#: A direction in which the normals have less than this share has none.
_FLAT = 1e-6


class AxisFitError(ValueError):
    """There is no axis to give. ``code`` is stable."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def triangles_of(polydata) -> np.ndarray:
    """``(n, 3, 3)`` corners of the triangles of a vtkPolyData."""
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkFiltersCore import vtkTriangleFilter

    cut = vtkTriangleFilter()
    cut.SetInputData(polydata)
    cut.PassLinesOff()
    cut.PassVertsOff()
    cut.Update()
    flat = cut.GetOutput()
    if not flat.GetNumberOfPolys():
        return np.zeros((0, 3, 3))
    points = vtk_to_numpy(flat.GetPoints().GetData()).astype(float)
    cells = vtk_to_numpy(flat.GetPolys().GetConnectivityArray())
    return points[cells.reshape(-1, 3)]


def fit(triangles) -> dict:
    """``{'origin', 'axis', 'radius'}`` of the surfaces' common axis.

    The origin is on the axis, half way along the surfaces; the axis points
    along its largest component's positive side; the radius is the furthest
    corner's. Raises :class:`AxisFitError`.
    """
    triangles = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    edges = np.cross(triangles[:, 1] - triangles[:, 0],
                     triangles[:, 2] - triangles[:, 0])
    size = np.linalg.norm(edges, axis=1)
    keep = size > 0.0
    if not keep.any():
        raise AxisFitError('no_triangles',
                           'These surfaces have no triangles to measure.')
    triangles, normals = triangles[keep], edges[keep] / size[keep, None]
    weight = size[keep] / size[keep].sum()
    middle = weight @ triangles.mean(axis=1)
    # The middles of the three sides stand for the triangle: that is exact
    # for what is summed here, so a flat side of a faceted cylinder counts as
    # the whole side and how it was cut into triangles does not tilt the axis.
    local = (0.5 * (triangles + np.roll(triangles, 1, axis=1))
             ).reshape(-1, 3) - middle
    normals = np.repeat(normals, 3, axis=0)
    weight = np.repeat(weight / 3.0, 3)
    reach = float(np.sqrt(weight @ (local ** 2).sum(axis=1)))
    local = local / reach
    moment = np.cross(local, normals)
    turn = (moment * weight[:, None]).T @ moment
    mixed = (moment * weight[:, None]).T @ normals
    slide = (normals * weight[:, None]).T @ normals
    shares, directions = np.linalg.eigh(slide)
    flat = shares[1] < _FLAT
    inverse = directions @ np.diag(
        [1.0 / share if share > _FLAT else 0.0 for share in shares]
    ) @ directions.T
    errors, turns = np.linalg.eigh(turn - mixed @ inverse @ mixed.T)
    errors = np.sqrt(np.maximum(errors, 0.0))
    # No normal has a part along the axis of a cylinder, however few sides or
    # however short it is, and a flat surface has no other normal than it.
    straight = shares[0] < _FLAT
    if flat:
        axis = directions[:, 2]
    elif straight:
        axis = directions[:, 0]
    else:
        axis = turns[:, 0]
    slip = -(inverse @ mixed.T @ axis)
    speed = np.cross(axis, local) + slip
    along = (speed * normals).sum(axis=1)
    if np.sqrt(weight @ along ** 2) > NOT_ROUND * np.sqrt(
            weight @ (speed ** 2).sum(axis=1)):
        raise AxisFitError(
            'not_round', 'These surfaces are not round about one axis. Pick '
            'surfaces that are, such as a hub, a shroud or an interface.')
    if not (flat or straight) and errors[1] < max(NO_ONE_AXIS,
                                                  SAME * errors[0]):
        raise AxisFitError(
            'no_one_axis', 'These surfaces are round about more than one '
            'axis (a sphere). Pick a surface that has one, or type the axis.')
    # w x (p - o) is the turn, so u = -w x o and o = w x u. A flat surface
    # turns in itself about any point of it: its own centre stands.
    offset = np.zeros(3) if flat else np.cross(axis, slip)
    axis = axis * np.sign(axis[np.argmax(np.abs(axis))])
    origin = middle + reach * offset
    corners = triangles.reshape(-1, 3) - origin
    along = corners @ axis
    origin = origin + 0.5 * (along.min() + along.max()) * axis
    away = np.linalg.norm(corners - along[:, None] * axis, axis=1)
    axis = np.where(np.abs(axis) < 1e-6, 0.0, axis)
    return {'origin': [float(value) for value in origin],
            'axis': [float(value) for value in axis / np.linalg.norm(axis)],
            'radius': float(away.max())}


__all__ = ('AxisFitError', 'fit', 'triangles_of')
