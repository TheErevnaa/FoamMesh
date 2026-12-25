"""O5: feature edges by dihedral angle on the prepared STLs.

Plan 41 section 4.8.1. Not part of the lifted Gmsh code: this is FoamMesh's
own extraction with the angle the card shows. The angle is the project's
feature angle (``core/facade/feature_angle.py``): degrees of turn from flat,
so an edge is a feature when its two faces' normals differ by at least it.
``includedAngle`` for surfaceFeatures is ``180 - angle`` (``included_angle``).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class FeatureEdges:
    #: (n, 2, 3) end points.
    segments: np.ndarray
    #: (n,) turn from flat in degrees (boundary edges report 180).
    angles: np.ndarray
    #: DP-7532. (m, 2) ``(edge, triangle)``: the triangles beside each edge.
    sides: np.ndarray | None = None

    def __len__(self) -> int:
        return int(len(self.angles))

    def midpoints(self) -> np.ndarray:
        if not len(self):
            return np.zeros((0, 3))
        return self.segments.mean(axis=1)

    def lengths(self) -> np.ndarray:
        if not len(self):
            return np.zeros(0)
        return np.linalg.norm(self.segments[:, 1] - self.segments[:, 0], axis=1)


def unique_rows(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``(first row of each kind, kind of every row)``: ``np.unique`` of the
    rows, a column at a time. Sorting whole rows holds every other thread up
    for seconds."""
    kind = np.zeros(len(rows), dtype=np.int64)
    for column in rows.T:
        values, at = np.unique(column, return_inverse=True)
        kind, first, at = np.unique(
            kind * max(len(values), 1) + at.reshape(-1),
            return_index=True, return_inverse=True)
        kind = at.reshape(-1)
    return first, kind


def _weld(triangles: np.ndarray, tolerance: float):
    flat = triangles.reshape(-1, 3)
    scale = max(float(np.ptp(flat, axis=0).max()), 1e-30)
    quantum = tolerance * scale
    keys = np.round(flat / quantum).astype(np.int64)
    first, inverse = unique_rows(keys)
    return flat[first], inverse.reshape(-1, 3)


def feature_edges(triangles, angle: float, *, include_boundary=False,
                  tolerance: float = 1e-9) -> FeatureEdges:
    """Edges whose two faces turn by at least *angle* degrees."""
    triangles = np.asarray(triangles, dtype=float).reshape(-1, 3, 3)
    if not len(triangles):
        return FeatureEdges(np.zeros((0, 2, 3)), np.zeros(0))
    points, faces = _weld(triangles, tolerance)
    normals = np.cross(points[faces[:, 1]] - points[faces[:, 0]],
                       points[faces[:, 2]] - points[faces[:, 0]])
    length = np.linalg.norm(normals, axis=1)
    normals = normals / np.where(length > 0, length, 1.0)[:, None]
    pairs = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]],
                            faces[:, [2, 0]]])
    owner = np.tile(np.arange(len(faces)), 3)
    low, high = pairs.min(axis=1), pairs.max(axis=1)
    order = np.lexsort((high, low))
    low, high, owner = low[order], high[order], owner[order]
    same = (low[1:] == low[:-1]) & (high[1:] == high[:-1])
    starts = np.nonzero(np.concatenate([[True], ~same]))[0]
    counts = np.diff(np.concatenate([starts, [len(low)]]))
    turns = np.full(len(starts), 180.0)
    pair = counts == 2
    first = starts[pair]
    turns[pair] = np.degrees(np.arccos(np.clip(np.einsum(
        'ij,ij->i', normals[owner[first]], normals[owner[first + 1]]),
        -1.0, 1.0)))
    keep = np.where(pair, turns >= angle, include_boundary | (counts > 2))
    if not keep.any():
        return FeatureEdges(np.zeros((0, 2, 3)), np.zeros(0),
                            np.zeros((0, 2), dtype=np.int64))
    picked = starts[keep]
    number = np.full(len(starts), -1, dtype=np.int64)
    number[keep] = np.arange(len(picked))
    beside = np.repeat(number, counts)
    held = beside >= 0
    return FeatureEdges(
        np.stack([points[low[picked]], points[high[picked]]], axis=1),
        turns[keep], np.column_stack([beside[held], owner[held]]))


def surface_edges(surfaces, angle: float) -> tuple[dict, int]:
    """``({surface name: its feature edges}, edges in all)`` as surfaceFeatures
    extracts them. ``surfaces`` is ``[(name, source file, triangles)]``.

    DP-7532. surfaceFeatures reads a whole surface file, so an edge where two
    named faces of the file meet is a feature edge like one inside a face. The
    faces used to be looked at one at a time, and a box imported as six faces
    had no edge at all. Such an edge belongs to both faces. The open edges of
    a file are feature edges too.
    """
    files: dict = {}
    for name, source, triangles in surfaces:
        files.setdefault(source or name, []).append((name, triangles))
    found, total = {}, 0
    for members in files.values():
        edges = feature_edges(
            np.concatenate([np.asarray(t, dtype=float).reshape(-1, 3, 3)
                            for _name, t in members]),
            angle, include_boundary=True)
        total += len(edges)
        face = np.repeat(np.arange(len(members)),
                         [len(t) for _name, t in members])
        for index, (name, _triangles) in enumerate(members):
            mine = (np.zeros(0, dtype=np.int64) if not len(edges) else
                    np.unique(edges.sides[face[edges.sides[:, 1]] == index, 0]))
            found[name] = FeatureEdges(edges.segments[mine],
                                       edges.angles[mine])
    return found, total


def sharpest_corner(surfaces, length: float, outside=False) -> float:
    """The smallest angle two walls enclose on the fluid side, in degrees.

    DP-7552. ``surfaces`` is ``[(layers grow on it, triangles)]``; a corner
    with a face that grows none is no corner for them. The fluid is inside
    each closed body, and outside a body that lies within another one or, with
    ``outside``, in an outer domain that is not among the surfaces. Corners
    count from *length* of edge on, so a stray facet is not one; 180 is a
    model without a corner.
    """
    _ends, angles, corner, lengths, _sizes = _wall_edges(surfaces, outside)
    order = np.argsort(np.where(corner, angles, 360.0))
    reached = np.cumsum(lengths[order]) >= length
    if not reached.any():
        return 180.0
    found = order[np.argmax(reached)]
    return float(min(180.0, angles[found])) if corner[found] else 180.0


def sharpest_tip(surfaces, length: float, outside=False) -> float:
    """The smallest angle of a body's edge that ends on a wall, in degrees.

    DP-7847. The trailing edge of a wing that stands on a wall: the layers of
    the wall go round the edge, and the sharper it is the further the nodes at
    its foot move along it. ``surfaces``, ``length`` and ``outside`` are those
    of ``sharpest_corner``; layers grow on the body and on the wall. 180 is a
    model without such an edge.
    """
    ends, angles, corner, lengths, _sizes = _wall_edges(surfaces, outside)
    if not corner.any() or corner.all():
        return 180.0
    _, node = unique_rows(ends.reshape(-1, 3))
    node = node.reshape(-1, 2)
    stands = ~corner & np.isin(node, node[corner]).any(axis=1)
    for angle in np.sort(angles[stands]):
        if lengths[~corner & (angles <= angle + 1.0)].sum() >= length:
            return float(min(180.0, angle))
    return 180.0


#: DP-7915. checkMesh fails a face whose skewness is over this.
MOST_SKEW = 4.0

#: DP-7915. From an edge of this many degrees on, no layer is too thin.
BLUNT_EDGE = 75.0

#: DP-7915. How far a cell centre lies from the edge its wall triangle stands
#: on, in wall sizes. MEASURED 0.22 to 0.48 round wedges at two mesh sizes.
CENTRE_SHARE = 0.6


def least_first_layer(surfaces, length: float, outside=False) -> tuple:
    """``(height, angle)``: the thinnest first layer the sharp edges allow.

    DP-7915. Where two walls with layers meet at an edge of *a* degrees that
    stands out into the fluid, their columns share the faces on the plane that
    halves it. The line between the two cell centres passes such a face at the
    cells' width *c* from the edge, however thin the layer: its skewness is
    ``c sin(a) / height + cos^2(a/2)``, and at most ``2.5 / tan(a/2) +
    cos^2(a/2)`` as the height goes to nothing. MEASURED 9.1 at 30 degrees,
    5.2 at 45 and 4.3 at 60, against 9.3, 6.0 and 4.3 plus the last term; over
    ``MOST_SKEW`` checkMesh fails the mesh. ``surfaces`` holds the wall size
    of each surface with layers, 0 for one without; edges count from *length*
    on. ``(0, 180)`` is a model without such an edge.
    """
    _ends, angles, corner, lengths, sizes = _wall_edges(surfaces, outside)
    sharp = ~corner & (angles < BLUNT_EDGE)
    if lengths[sharp].sum() < length or not sharp.any():
        return 0.0, 180.0
    angles, lengths = angles[sharp], lengths[sharp]
    turn = np.radians(angles)
    heights = CENTRE_SHARE * sizes[sharp] * np.sin(turn) \
        / (MOST_SKEW - np.cos(turn / 2) ** 2)
    order = np.argsort(-heights, kind='stable')
    found = order[np.argmax(np.cumsum(lengths[order]) >= length)]
    return float(heights[found]), float(angles[found])


def _wall_edges(surfaces, outside=False):
    """``(end points, angle, the fluid is within the angle, length, size)`` of
    the edges where two faces with layers meet, as ``sharpest_corner`` takes
    them; the size is the larger of the two in *surfaces*.

    The angle is the one the fluid fills at a corner, and the one the body
    fills at an edge that stands out into the fluid.
    """
    none = (np.zeros((0, 2, 3)), np.zeros(0), np.zeros(0, dtype=bool),
            np.zeros(0), np.zeros(0))
    parts = [(wall, np.asarray(t, dtype=float).reshape(-1, 3, 3))
             for wall, t in surfaces]
    parts = [(wall, t) for wall, t in parts if len(t)]
    if not parts:
        return none
    triangles = np.concatenate([t for _wall, t in parts])
    sizes = np.repeat([float(wall) for wall, _t in parts],
                      [len(t) for _wall, t in parts])
    walls = sizes > 0
    edges = feature_edges(triangles, 1.0)
    order = np.argsort(edges.sides[:, 0], kind='stable') if len(edges) else []
    sides = edges.sides[order] if len(edges) else np.zeros((0, 2), dtype=int)
    # The two triangles of each edge; one where three faces meet is no corner.
    counts = np.bincount(sides[:, 0], minlength=len(edges))
    starts = np.cumsum(counts) - counts
    two = np.nonzero(counts == 2)[0]
    if not len(two):
        return none
    one, other = sides[starts[two], 1], sides[starts[two] + 1, 1]
    keep = walls[one] & walls[other]
    two, one, other = two[keep], one[keep], other[keep]
    if not len(two):
        return none
    normals = np.cross(triangles[:, 1] - triangles[:, 0],
                       triangles[:, 2] - triangles[:, 0])
    middle = edges.midpoints()[two]
    # How far the other triangle lies behind the plane of the first.
    behind = np.einsum('ij,ij->i', normals[one],
                       triangles[other].mean(axis=1) - middle) < 0
    outward = _fluid_inside(triangles, normals, outside)[one]
    return (edges.segments[two], 180.0 - edges.angles[two],
            behind == outward, edges.lengths()[two],
            np.maximum(sizes[one], sizes[other]))


def _fluid_inside(triangles, normals, outside=False) -> np.ndarray:
    """Per triangle, whether its normal points away from the fluid."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    points, faces = _weld(triangles, 1e-9)
    links = np.concatenate([faces[:, [0, 1]], faces[:, [1, 2]]])
    _count, group = connected_components(coo_matrix(
        (np.ones(len(links)), (links[:, 0], links[:, 1])),
        shape=(len(points), len(points))), directed=False)
    body = group[faces[:, 0]]
    volume = np.bincount(body, np.einsum(
        'ij,ij->i', normals, triangles.mean(axis=1) - points.mean(axis=0)))
    low = np.full((len(volume), 3), np.inf)
    high = np.full((len(volume), 3), -np.inf)
    np.minimum.at(low, group, points)
    np.maximum.at(high, group, points)
    within = np.array([bool(outside or np.any(np.all(low < a, axis=1)
                                   & np.all(high > b, axis=1)))
                       for a, b in zip(low, high)])
    return ((volume > 0) != within)[body]
