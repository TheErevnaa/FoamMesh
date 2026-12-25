"""Is a region seed in the fluid? Asked fast enough to answer while it moves.

DP-818. A snappy region is a seed point, and snappy keeps the connected space
that contains it. MEASURED on ``annulus.stl`` (radii 0.06 and 0.1, z 0 to
0.5): a fluid seed typed as (0, 0, 0) sits in the empty core, the run meshed
the core instead of the annular gap, and nothing on screen had said the point
was in the hole.

``validate_fluid_seed`` answers the same question at launch, but it builds a
distance function and an enclosure filter for every point it is asked about,
which is too slow to call on each step of a drag. This builds both once per
geometry and then answers each point with one ray cast and one distance
evaluation.

The rules follow the launch gate so the two cannot disagree about an ordinary
case. A point is *inside* when the assembled surface encloses it, or when any
single closed component does -- the second reading is what keeps the inner
region of a nested multiregion case inside (DP-391's ``jacketed_pipe``, where
the assembly counts two crossings and calls the point outside). A shell inside
another one in the same file is such a component too (DP-8119). A point within
a hair of the surface is *on_surface*. A surface whose regions share a face
(DP-924's ``jacketed_pipe.stl``: fluid and jacket in one file, the inner wall
used by both) is read as the regions it bounds, each shell closed on its own,
as the host classifier reads it (DP-860). A surface with open edges has no
inside, so when neither the assembly, nor any component, nor any shared-face
region is closed the answer is *unknown*, and nothing is claimed.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

INSIDE = 'inside'
OUTSIDE = 'outside'
ON_SURFACE = 'on_surface'
UNKNOWN = 'unknown'

VERDICTS = (INSIDE, OUTSIDE, ON_SURFACE, UNKNOWN)


#: DP-924: the largest surface read as shared-face regions. The reading is
#: pure Python over every triangle; past this the seed is left unknown.
SHARED_FACE_TRIANGLE_CAP = 200_000


def _open_edge_count(polydata, *, non_manifold: bool = True) -> int:
    """Boundary plus non-manifold edges: zero for a watertight surface."""
    from vtkmodules.vtkFiltersCore import vtkFeatureEdges

    edges = vtkFeatureEdges()
    edges.SetInputData(polydata)
    edges.BoundaryEdgesOn()
    edges.SetNonManifoldEdges(bool(non_manifold))
    edges.FeatureEdgesOff()
    edges.ManifoldEdgesOff()
    edges.Update()
    return int(edges.GetOutput().GetNumberOfCells())


def _shared_face_shells(cleaned) -> list:
    """DP-924: the closed shells a surface with shared faces bounds, or [].

    A multiregion STL such as ``jacketed_pipe.stl`` carries the wall the
    fluid and the jacket share in one file, so its edges there are used by
    four triangles and no single surface closes. DP-860 taught the host
    classifier to read it as the regions it bounds
    (`domain_topology.shared_face_regions`: each region's shell closes on its
    own); the seed is judged against those same shells, so a point in the
    fluid or the jacket is inside. A surface with a boundary edge -- a real
    hole -- is not tried.
    """
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkCommonCore import vtkPoints
    from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

    from foammesh.core.geometry.domain_topology import shared_face_regions

    count = cleaned.GetNumberOfCells()
    if not 4 <= count <= SHARED_FACE_TRIANGLE_CAP:
        return []
    if _open_edge_count(cleaned, non_manifold=False):
        return []
    polys = cleaned.GetPolys()
    if polys is None or polys.GetNumberOfCells() != count:
        return []
    offsets = vtk_to_numpy(polys.GetOffsetsArray())
    if offsets.size != count + 1 or (offsets[1:] - offsets[:-1] != 3).any():
        return []
    triangles = vtk_to_numpy(polys.GetConnectivityArray()).reshape(-1, 3)
    coordinates = [tuple(point) for point in
                   vtk_to_numpy(cleaned.GetPoints().GetData()).tolist()]
    found = shared_face_regions([tuple(face) for face in triangles.tolist()],
                                coordinates, touching=True)
    if not found:
        return []
    shells = []
    for region in found[0]:
        cells = vtkCellArray()
        for face in region:
            cells.InsertNextCell(3, face)
        shell = vtkPolyData()
        points = vtkPoints()
        points.DeepCopy(cleaned.GetPoints())
        shell.SetPoints(points)
        shell.SetPolys(cells)
        shells.append(shell)
    return shells


def _cleaned(polydata):
    """Triangles with coincident points merged, so a split STL closes up."""
    from vtkmodules.vtkFiltersCore import vtkCleanPolyData, vtkTriangleFilter

    triangles = vtkTriangleFilter()
    triangles.SetInputData(polydata)
    clean = vtkCleanPolyData()
    clean.SetInputConnection(triangles.GetOutputPort())
    clean.Update()
    return clean.GetOutput()


def _assembled(surfaces: Sequence):
    from vtkmodules.vtkFiltersCore import vtkAppendPolyData

    if len(surfaces) == 1:
        return _cleaned(surfaces[0])
    append = vtkAppendPolyData()
    for surface in surfaces:
        append.AddInputData(surface)
    append.Update()
    return _cleaned(append.GetOutput())


class _OnWall:
    """DP-8152. For a large surface, of the distance to it only whether it is
    within *tolerance*: MEASURED with a million triangles, 0.05 s to make and
    not the 0.45 s of the distance itself."""

    def __init__(self, surface, tolerance):
        from vtkmodules.vtkCommonDataModel import (
            vtkGenericCell, vtkStaticCellLocator)

        from foammesh.core.geometry.facets import facets_only

        self._locator, self._cell = vtkStaticCellLocator(), vtkGenericCell()
        self._locator.SetDataSet(facets_only(surface))
        self._locator.BuildLocator()
        self._tolerance = tolerance

    def EvaluateFunction(self, point) -> float:
        from vtkmodules.vtkCommonCore import mutable

        distance2 = mutable(0.0)
        found = self._locator.FindClosestPointWithinRadius(
            point, self._tolerance, [0.0, 0.0, 0.0], self._cell, mutable(0),
            mutable(0), distance2)
        return math.sqrt(float(distance2)) if found else math.inf


def _holds(bounds, point) -> bool:
    return all(bounds[2 * axis] <= point[axis] <= bounds[2 * axis + 1]
               for axis in range(3))


class _Pieces:
    """The connected pieces of a cleaned surface, found on the first question.

    DP-8119. Shells one inside the other are one surface with an even number
    of walls round the inner space, so counting walls calls it outside. Only
    a piece whose bounds hold the point is cut out and tested, once.
    """

    def __init__(self, surface, tolerance):
        self._surface, self._tolerance = surface, tolerance
        self._found, self._testers, self._points = None, {}, None

    def found(self) -> tuple:
        """The points, ``[(bounds, triangles)]`` and, of the pieces that are
        large, ``{number: shells}``, for another process (DP-8152)."""
        from .seed_work import LARGE_TRIANGLES

        if self._found is None:
            self._find()
        return self._points, self._found, {
            index: [shell for _made, shell in self._tester(index)]
            for index, (_bounds, triangles) in enumerate(self._found)
            if len(triangles) >= LARGE_TRIANGLES}

    def know(self, points, found, shells) -> None:
        self._points, self._found = points, list(found)
        self._testers = {
            index: [_tester(shell, self._tolerance) for shell in held]
            for index, held in shells.items()}

    def _find(self):
        import numpy as np
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkFiltersCore import vtkPolyDataConnectivityFilter

        self._found = []
        connected = vtkPolyDataConnectivityFilter()
        connected.SetInputData(self._surface)
        connected.SetExtractionModeToAllRegions()
        connected.ColorRegionsOn()
        connected.Update()
        coloured = connected.GetOutput()
        polys = coloured.GetPolys()
        # One piece alone has been judged as the whole surface.
        if (connected.GetNumberOfExtractedRegions() < 2 or polys is None
                or not polys.GetNumberOfCells()):
            return
        corners = vtk_to_numpy(polys.GetConnectivityArray()).reshape(-1, 3)
        colours = vtk_to_numpy(
            coloured.GetPointData().GetArray('RegionId'))[corners[:, 0]]
        order = np.argsort(colours, kind='stable')
        starts = np.flatnonzero(np.diff(colours[order], prepend=-1))
        self._points = coloured.GetPoints()
        places = vtk_to_numpy(self._points.GetData())[corners[order]]
        low = np.minimum.reduceat(places.min(axis=1), starts, axis=0)
        high = np.maximum.reduceat(places.max(axis=1), starts, axis=0)
        self._found = [
            (tuple(np.stack([a, b], axis=1).ravel().tolist()), triangles)
            for a, b, triangles in zip(
                low, high, np.split(corners[order], starts[1:]))]

    def _tester(self, index):
        if index not in self._testers:
            import numpy as np
            from vtkmodules.util.numpy_support import numpy_to_vtkIdTypeArray
            from vtkmodules.vtkCommonDataModel import vtkCellArray, vtkPolyData

            triangles = self._found[index][1]
            cells = vtkCellArray()
            cells.SetData(3, numpy_to_vtkIdTypeArray(
                np.ascontiguousarray(triangles, dtype=np.int64).ravel(),
                deep=True))
            piece = vtkPolyData()
            piece.SetPoints(self._points)
            piece.SetPolys(cells)
            piece = _cleaned(piece)
            shells = ([piece] if _open_edge_count(piece) == 0
                      else _shared_face_shells(piece))
            self._testers[index] = [
                _tester(shell, self._tolerance) for shell in shells]
        return self._testers[index]

    def enclose(self, point) -> bool:
        if not _holds(self._surface.GetBounds(), point):
            return False
        if self._found is None:
            self._find()
        return any(tester.IsInsideSurface(*point)
                   for index, (bounds, _triangles) in enumerate(self._found)
                   if _holds(bounds, point)
                   for tester, _shell in self._tester(index))


def _tester(surface, tolerance):
    """``(tester, surface)``: the tester keeps its own locator over the
    surface; holding the surface as well keeps it alive for as long."""
    from vtkmodules.vtkFiltersModeling import vtkSelectEnclosedPoints

    tester = vtkSelectEnclosedPoints()
    tester.SetTolerance(tolerance)
    tester.Initialize(surface)
    return tester, surface


def probe_seed(assembled, parts, point) -> dict:
    """`validate_fluid_seed` of *point*, for bodies inside one another too.

    DP-8119: the one reading behind the check of a point, the suggestion and
    the launch, and the same as `SeedClassifier`'s in the window. *assembled*
    is every surface of the case, *parts* are its files, or a function giving
    them: they are read only when the assembly does not enclose the point.
    """
    from .sizing import validate_fluid_seed

    probe = validate_fluid_seed(assembled, point)
    point = tuple(float(value) for value in point)
    if (probe['valid'] or probe['on_surface']
            or not _holds(assembled.GetBounds(), point)):
        return probe
    parts = list(parts() if callable(parts) else parts)
    inside, whole = False, None
    for part in parts if len(parts) > 1 else ():
        if not part.GetNumberOfCells() or not _holds(part.GetBounds(), point):
            continue
        one = validate_fluid_seed(part, point)
        if one['on_surface']:
            return one
        if one['valid'] and not inside:
            if _open_edge_count(_cleaned(part)):
                # A patch of a closed assembly has no inside of its own; a
                # body with a small hole is still taken as one.
                if whole is None:
                    whole = _open_edge_count(_cleaned(assembled)) == 0
                if whole:
                    continue
            inside = True
    if not inside and SeedClassifier(
            parts or [assembled]).classify(point) != INSIDE:
        return probe
    return dict(probe, valid=True, inside=True, reason='')


class SeedClassifier:
    """Answer inside / outside / on_surface / unknown for any point, cheaply.

    *components* is one surface per closed part the user thinks of as a
    solid -- an imported file, a modelled volume. Several patches of one
    part are passed already appended; the assembly of every component is
    built here.
    """

    def __init__(self, components: Iterable):
        surfaces = [surface for surface in components
                    if surface is not None and surface.GetNumberOfCells() > 0]
        self._testers = []
        self._distance = None
        self._tolerance = 0.0
        if not surfaces:
            return

        assembled = _assembled(surfaces)
        bounds = assembled.GetBounds()
        diagonal = math.sqrt(sum((bounds[axis * 2 + 1] - bounds[axis * 2]) ** 2
                                 for axis in range(3)))
        # The launch gate's tolerance, so "on the surface" means the same
        # distance here as it does when the run is refused for it.
        self._tolerance = max(1e-12, diagonal * 1e-8)

        closed, unclosed = [], []
        if _open_edge_count(assembled) == 0:
            closed.append(assembled)
        else:
            unclosed.append(assembled)
        if len(surfaces) > 1:
            for surface in surfaces:
                cleaned = _cleaned(surface)
                if not cleaned.GetNumberOfCells():
                    continue
                if _open_edge_count(cleaned) == 0:
                    closed.append(cleaned)
                else:
                    unclosed.append(cleaned)
        # DP-924: a surface whose regions share a face closes region by
        # region; each region's shell is judged like any closed component.
        for surface in unclosed:
            closed.extend(_shared_face_shells(surface))

        self._judge_by(assembled, closed)

    @classmethod
    def of(cls, assembled, closed, tolerance, pieces=None) -> 'SeedClassifier':
        """DP-8152. The classifier whose surfaces another process found, and
        its *pieces*, as :meth:`_Pieces.found` tells them."""
        made = cls(())
        made._tolerance = float(tolerance)
        made._judge_by(assembled, closed,
                       lambda surface: _OnWall(surface, made._tolerance))
        if pieces is not None:
            made._pieces.know(*pieces)
        return made

    def _judge_by(self, assembled, closed, distance=None) -> None:
        from foammesh.core.geometry.facets import distance_to

        self._testers = [_tester(surface, self._tolerance)
                         for surface in closed]
        self._pieces = _Pieces(assembled, self._tolerance)

        self._distance = (distance or distance_to)(assembled)
        self._assembled = assembled

    @property
    def tolerance(self) -> float:
        return self._tolerance

    @property
    def pieces(self) -> _Pieces:
        return self._pieces

    def surfaces(self) -> tuple:
        """The surfaces points are judged by, the assembly first, and which
        of them are closed, by their numbers."""
        if self._distance is None:
            return (), []
        held, closed = [self._assembled], []
        for _tester, surface in self._testers:
            if surface is not self._assembled:
                held.append(surface)
            closed.append(len(held) - 1 if surface is not self._assembled
                          else 0)
        return tuple(held), closed

    def ready(self) -> 'SeedClassifier':
        """This, with its first answer given: that one takes the longest."""
        if self._distance is not None:
            low = self._assembled.GetBounds()
            self.classify([low[0], low[2], low[4]])
        return self

    @property
    def judges(self) -> bool:
        """Whether any closed surface was found to judge a point against."""
        return bool(self._testers)

    def classify(self, point) -> str:
        """One of :data:`VERDICTS` for *point* (three coordinates)."""
        try:
            x, y, z = (float(value) for value in point)
        except (TypeError, ValueError):
            return UNKNOWN
        if not all(math.isfinite(value) for value in (x, y, z)):
            return UNKNOWN
        if self._distance is None:
            return UNKNOWN
        if abs(float(self._distance.EvaluateFunction((x, y, z)))) \
                <= self._tolerance:
            return ON_SURFACE
        for tester, _surface in self._testers:
            if tester.IsInsideSurface(x, y, z):
                return INSIDE
        if self._pieces.enclose((x, y, z)):
            return INSIDE
        return OUTSIDE if self._testers else UNKNOWN


def seed_components(surfaces, geometries=None, *, bounding_hex6=None,
                    relations=None, known=None):
    """The closed parts a seed is judged against, with a cache key.

    Plan 36 RP5. The one surface choice shared by the viewport's classifier
    (``GeometryManager._seedComponents``) and the headless fluid-space field,
    so both judge the same parts. *surfaces* maps a geometry id to its
    polydata; *geometries* maps a geometry id to its db element (anything
    with ``value(key)``), and may be empty for a bare list of surfaces.

    Surfaces are grouped by the volume they belong to, so a modelled solid or
    an imported file counts as one part. Left out: the bounding box (its
    inside is the whole domain, not the fluid), open planes, disks and plates,
    and unless nothing else is left the refinement-only surfaces and the
    drawn shapes nobody said to be a boundary (DP-8321).

    DP-6110. *relations* are the ``surfaceRelations`` rows. A conformal
    interface is one surface both its regions are bounded by, but its tree
    row hangs off one volume only: MEASURED live on the CHT tubes, the
    ``pipe_solid`` group held just its two end annuli, never closed, and its
    seed -- inside the pipe wall -- was called "outside the geometry". A
    shared surface is now a member of both regions' groups.

    Returns ``(components, key)``: one polydata per part, in group order, and
    a tuple that changes whenever a chosen surface is added, removed or
    modified. DP-8152: with that tuple as *known* nothing is put together for
    it again, and the parts are ``None``.
    """
    from foammesh.db.configurations_schema import CFDType, Shape
    from foammesh.db.surface_intent import drawn_wall

    open_shapes = (Shape.PLANE.value, Shape.DISK.value, Shape.PLATE.value)
    geometries = geometries or {}

    def value(element, key):
        if element is None:
            return None
        try:
            return element.value(key)
        except (KeyError, LookupError, TypeError, AttributeError):
            return None

    shared = _shared_regions(relations, value)
    groups, refinement = {}, {}
    for gId, data in surfaces.items():
        if data is None or data.GetNumberOfCells() <= 0:
            continue
        geometry = geometries.get(gId)
        parentId = value(geometry, 'volume')
        parent = geometries.get(parentId) if parentId is not None else None
        if bounding_hex6 is not None and str(parentId) == str(bounding_hex6):
            continue
        if (value(geometry, 'shape') in open_shapes
                or value(parent, 'shape') in open_shapes):
            continue
        group = str(parentId) if parentId is not None else str(gId)
        none = CFDType.NONE.value
        # DP-6110. A volume typed None is how every imported body starts,
        # not a refinement shape: only a modelled primitive (box, cylinder,
        # sphere) typed None is one. Reading the parent's type for an
        # imported body dropped the whole of ``pipe_solid`` from the CHT
        # tubes as soon as the cut made its neighbours cell zones.
        primitive = value(parent, 'shape') not in (
            None, Shape.TRI_SURFACE_MESH.value)
        # DP-8321. A drawn shape counts as the mesher has it: a wall when it
        # was said to be a boundary, and otherwise no part of the geometry.
        if primitive:
            counts = drawn_wall(
                {'gType': 'surface', **{key: value(geometry, key) for key in (
                    'shape', 'surfaceRole', 'intentState', 'intentOrigin')}},
                {key: value(parent, key) for key in ('shape', 'cfdType')})
        else:
            counts = value(geometry, 'cfdType') != none
        target = groups if counts else refinement
        target.setdefault(group, []).append((str(gId), data))
        for other in shared.get(str(gId), ()):
            if other != group and other in geometries:
                target.setdefault(other, []).append((str(gId), data))
    chosen = groups or refinement
    key = tuple(sorted(
        (group, gId, id(data), int(data.GetMTime()))
        for group, members in chosen.items() for gId, data in members))
    if key == known:
        return None, key
    components = []
    for group in sorted(chosen):
        members = [data for _gId, data in chosen[group]]
        if len(members) == 1:
            components.append(members[0])
            continue
        from vtkmodules.vtkFiltersCore import vtkAppendPolyData
        append = vtkAppendPolyData()
        for data in members:
            append.AddInputData(data)
        append.Update()
        components.append(append.GetOutput())
    return components, key


def _shared_regions(relations, value) -> dict:
    """Surface key -> the volume keys a shared interface surface bounds."""
    from foammesh.db.surface_intent import region_key

    rows = relations.values() if isinstance(relations, dict) else (
        relations or ())
    shared: dict = {}
    for row in rows:
        read = (row.get if isinstance(row, dict)
                else lambda key, row=row: value(row, key))
        flag = read('sharedSurface')
        if not (flag is True or str(flag).strip().lower() in ('true', '1')):
            continue
        surface = read('ownerSurface')
        if surface is None:
            continue
        for side in ('ownerRegion', 'neighbourRegion'):
            volume = region_key(read(side))
            if volume is not None:
                shared.setdefault(str(surface), set()).add(str(volume))
    return shared
