"""DP-7984: the boundaries that bound only a space left out on purpose.

An exclude point in a body says that its space is not to be meshed. The
surface of that body then has no faces in the mesh, and that is what was
asked for: no missing boundary, and no layers that failed to grow.

It holds only for a surface that touches no kept space. Both sides of the
surface are looked at, and the space of a point is named by the closed bodies
that go round it. Where that cannot be told (an open or branching surface, a
surface nobody excluded the space of) the boundary is not in the answer, and
its absence stays a finding.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

#: Triangles of a boundary whose two sides are looked at.
SAMPLES = 24
#: How far beside the surface a side is looked at, of the model's size: next
#: to it, and across a gap no mesh of the model would resolve.
BESIDE = (1e-5, 1e-3)


def on_zone_faces(case_path) -> set:
    """DP-8943. The patch ids of the walls that lie on the faces of a cell
    zone, as the surface files of the mesh were written: the mesh goes
    through there, so they have no faces in it."""
    try:
        written = json.loads((
            Path(case_path) / 'constant' / 'triSurface'
            / '.foammesh-surfaces.json').read_text(encoding='utf-8'))
        return {str(group.get('patch_uuid')) for item in written['surfaces']
                if item.get('left_out') for group in item['groups']}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return set()


def on_an_outer_side(case_path) -> set:
    """DP-9111. The patch ids of the surfaces that lie wholly on a side of
    the outer domain which stands on the model: the base of a building on the
    ground. The mesh ends there, so they have no faces in it."""
    from foammesh.openfoam.case_builder import group_manifest_path

    try:
        planes = json.loads(group_manifest_path(case_path).read_text(
            encoding='utf-8')).get('sides_on_the_model') or ()
    except (OSError, ValueError, AttributeError):
        return set()
    if not planes:
        return set()
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.moves import _corners, numbers_by_patch
    from vtkmodules.util.numpy_support import vtk_to_numpy

    store = GeometryArtifactStore(case_path)
    found = set()
    for entry in store.entries():
        polydata = store._polydata(entry)
        if polydata is None or not polydata.GetNumberOfCells():
            continue
        triangles, places = _corners(polydata)
        size = float(np.linalg.norm(np.ptp(places, axis=0)))
        tags = polydata.GetCellData().GetArray('cadFaceId')
        rows = numbers_by_patch(entry, polydata) or (
            {str(entry['patch_uuid']): ()} if entry.get('patch_uuid') else {})
        for uuid, numbers in rows.items():
            held = triangles
            if tags is not None and numbers:
                held = triangles[np.isin(vtk_to_numpy(tags), sorted(numbers))]
            elif len(rows) > 1:
                continue
            corners = places[held].reshape(-1, 3)
            if len(corners) and any(
                    np.abs(corners[:, axis] - value).max() <= 1e-5 * size
                    for axis, value in planes):
                found.add(uuid)
    return found


_OUTSIDE = re.compile(r'\boutsidePoints?\b')


class _Shells:
    """The triangles of the whole model, by the closed bodies they make."""

    def __init__(self, entries, read):
        from foammesh.core.geometry.moves import _corners, numbers_by_patch
        from scipy.sparse import coo_matrix
        from scipy.sparse.csgraph import connected_components
        from vtkmodules.util.numpy_support import numpy_to_vtk, vtk_to_numpy
        from vtkmodules.vtkCommonCore import vtkPoints
        from vtkmodules.vtkCommonDataModel import (vtkPolyData,
                                                   vtkStaticPointLocator)

        corners, points, start = [], [], 0
        #: ``{patch uuid: the triangles of the boundary}``
        self.of_patch = {}
        count = 0
        for entry in entries:
            polydata = read(entry)
            if polydata is None or not polydata.GetNumberOfCells():
                continue
            triangles, places = _corners(polydata)
            tags = polydata.GetCellData().GetArray('cadFaceId')
            by_patch = numbers_by_patch(entry, polydata)
            for uuid, numbers in by_patch.items():
                if tags is not None and numbers:
                    held = np.flatnonzero(np.isin(
                        vtk_to_numpy(tags), sorted(numbers)))
                elif len(by_patch) == 1:
                    held = np.arange(len(triangles))
                else:
                    continue
                self.of_patch[uuid] = held + count
            if not by_patch and entry.get('patch_uuid'):
                self.of_patch[str(entry['patch_uuid'])] = np.arange(
                    len(triangles)) + count
            corners.append(triangles + start)
            points.append(places)
            start += len(places)
            count += len(triangles)
        self.size = 0.0
        self.closed, self.open = [], []
        self.torn = set()
        if not count:
            return
        stacked = np.vstack(points)
        self.size = float(np.linalg.norm(np.ptp(stacked, axis=0)))
        triangles = np.vstack(corners)
        self.corners = stacked[triangles]
        # One id for the points of one place, whichever file they are in.
        held, cloud = vtkPoints(), vtkPolyData()
        held.SetDataTypeToDouble()
        held.SetData(numpy_to_vtk(stacked, deep=True))
        cloud.SetPoints(held)
        locator = vtkStaticPointLocator()
        locator.SetDataSet(cloud)
        locator.BuildLocator()
        ids = np.empty(len(stacked), np.int64)
        locator.MergePoints(1e-6 * self.size, ids)
        triangles = ids[triangles]
        # Corners that fell together leave a line, which is no opening.
        real = ((triangles[:, 0] != triangles[:, 1])
                & (triangles[:, 1] != triangles[:, 2])
                & (triangles[:, 2] != triangles[:, 0]))
        edges = np.sort(np.vstack([triangles[real][:, pair] for pair in (
            [0, 1], [1, 2], [2, 0])]), axis=1)
        labels = connected_components(coo_matrix(
            (np.ones(len(edges), np.int8), (edges[:, 0], edges[:, 1])),
            shape=(len(stacked), len(stacked))), directed=False)[1]
        self.shell = labels[triangles[:, 0]]
        found, uses = np.unique(edges, axis=0, return_counts=True)
        #: The bodies with an opening, or with three walls on one edge.
        self.torn = set(labels[found[uses != 2]].ravel().tolist())
        for number in np.unique(self.shell).tolist():
            held = self.corners[self.shell == number]
            self.closed.append((number, held, held.min(axis=(0, 1)),
                                held.max(axis=(0, 1))))
        self.open = [row for row in self.closed if row[0] in self.torn]
        self.closed = [row for row in self.closed if row[0] not in self.torn]

    def space(self, points) -> list:
        """The space of each point: the closed bodies that go round it."""
        spaces = [set() for _point in points]
        for number, corners, low, high in self.closed:
            for index, point in enumerate(points):
                if ((low < point) & (point < high)).all() \
                        and _winds_round(corners, point):
                    spaces[index].add(number)
        return [frozenset(space) for space in spaces]

    def beside_an_open_surface(self, point) -> bool:
        return any(((low <= point) & (point <= high)).all()
                   for _number, _corners, low, high in self.open)

    def sides(self, held):
        """Points on both sides of the triangles *held*."""
        corners = self.corners[held]
        normals = np.cross(corners[:, 1] - corners[:, 0],
                           corners[:, 2] - corners[:, 0])
        area = np.linalg.norm(normals, axis=1)
        chosen = np.flatnonzero(area > 0)
        # The largest triangles, and others spread over the whole surface.
        largest = chosen[np.argsort(-area[chosen], kind='stable')]
        chosen = np.unique(np.r_[largest[:SAMPLES // 2], chosen[np.linspace(
            0, len(chosen) - 1, min(len(chosen), SAMPLES // 2)).astype(int)]]
            if len(chosen) else chosen)
        centre = corners[chosen].mean(axis=1)
        step = normals[chosen] / area[chosen, None] * self.size
        return np.vstack([centre + sign * share * step
                          for share in BESIDE for sign in (1.0, -1.0)])


def _winds_round(corners, point) -> bool:
    total = 0.0
    for start in range(0, len(corners), 200_000):
        a, b, c = np.moveaxis(corners[start:start + 200_000] - point, 1, 0)
        la, lb, lc = (np.linalg.norm(v, axis=1) for v in (a, b, c))
        total += 2.0 * np.arctan2(
            np.einsum('ij,ij->i', a, np.cross(b, c)),
            la * lb * lc + np.einsum('ij,ij->i', a, b) * lc
            + np.einsum('ij,ij->i', b, c) * la
            + np.einsum('ij,ij->i', c, a) * lb).sum()
    return abs(total) > 2.0 * np.pi


def boundaries(entries, read, wanted, *, seeds, excludes,
               keeps_unseeded: bool) -> set:
    """Which of the patch uuids *wanted* bound only a space left out.

    *entries* are the geometry store's, *read* gives the polydata of one.
    *seeds* and *excludes* are points. *keeps_unseeded* is whether the mesher
    keeps every space without an exclude point; otherwise it keeps the spaces
    of the seeds alone.
    """
    wanted = [str(uuid) for uuid in wanted if uuid]
    excludes = [np.asarray(point, float) for point in excludes]
    seeds = [np.asarray(point, float) for point in seeds]
    if not wanted or not excludes:
        return set()
    shells = _Shells(entries, read)
    excludes = [point for point in excludes
                if not shells.beside_an_open_surface(point)]
    kept = set(shells.space(seeds))
    # A seed keeps its own space, whatever else is said of it.
    left = set(shells.space(excludes)) - kept
    out = set()
    for uuid in wanted if left else ():
        held = shells.of_patch.get(uuid)
        if held is None or not len(held) \
                or shells.torn.intersection(shells.shell[held].tolist()):
            continue
        beside = set(shells.space(shells.sides(held)))
        if not beside & left or beside & kept:
            continue
        if keeps_unseeded and beside - left:
            continue
        out.add(uuid)
    return out


def bodies_holding(case_path, seeds) -> set:
    """The geometry ids of the bodies that go round a point of *seeds*."""
    from foammesh.core.geometry import GeometryArtifactStore
    from foammesh.core.geometry.moves import encloses

    store = GeometryArtifactStore(case_path)
    held = set()
    for entry in store.entries() if seeds else ():
        polydata = store._polydata(entry)
        if polydata is not None and polydata.GetNumberOfCells() \
                and any(encloses([(polydata, None)], seeds)):
            held.add(str(entry.get('geometry_id') or ''))
    return held


def patches(case_path, asked, *, seeds, excludes) -> set:
    """The solver names of the boundaries *asked* (``patch``, ``patch_uuid``)
    that bound only a space left out. Read on a worker."""
    from foammesh.core.geometry import GeometryArtifactStore

    if not excludes:
        return set()
    store = GeometryArtifactStore(case_path)
    try:
        written = _OUTSIDE.search(
            (Path(case_path) / 'system' / 'snappyHexMeshDict').read_text(
                encoding='utf-8', errors='replace')) is not None
    except OSError:
        written = False
    names = {str(row.get('patch_uuid') or ''): row['patch'] for row in asked}
    found = boundaries(
        store.entries(), store._polydata, names, seeds=seeds,
        excludes=excludes, keeps_unseeded=written or not seeds)
    return {names[uuid] for uuid in found}
